import re
from difflib import get_close_matches

import frappe
from frappe import _, bold
from frappe.model import default_fields
from frappe.model.naming import NamingSeries, has_custom_parser

DATE_PARTS = ("YY", "MM", "DD", "YYYY", "JJJ", "WW", "timestamp")
ALLOWED_CHARACTER = re.compile(r"[\w\- /.#{}]", re.UNICODE)
FIELD_PART = re.compile(r"^\{([^{}]+)\}$")
FIELD_ALIASES = {"item_code": "item", "item": "item_code"}
SERIES_FIELDS = {
	"serial_no_series": ("Serial No", "SN-"),
	"batch_number_series": ("Batch", "BATCH-"),
}


def validate_item_series(item):
	for fieldname, (target_doctype, sample_prefix) in SERIES_FIELDS.items():
		series = (item.get(fieldname) or "").strip()
		item.set(fieldname, series or None)
		if series:
			ItemSeries(item, fieldname, target_doctype, sample_prefix).validate()


class ItemSeries:
	def __init__(self, item, fieldname, target_doctype, sample_prefix):
		self.item = item
		self.fieldname = fieldname
		self.target_doctype = target_doctype
		self.sample_prefix = sample_prefix
		self.series = item.get(fieldname)
		self.parts = [part for part in self.series.split(".") if part]
		self.problems = []

	def validate(self):
		self.check_characters()
		self.check_number_parts()
		self.check_field_parts()
		if not self.problems:
			self.check_prefix()

		if self.problems:
			self.throw()

	def check_characters(self):
		invalid = sorted({char for char in self.series if not ALLOWED_CHARACTER.match(char)})
		if invalid:
			self.problems.append(
				_("It contains {0}, which cannot be used. Use only letters, numbers, spaces and {1}.").format(
					", ".join(bold(char) for char in invalid), bold("- / . # { }")
				)
			)

	def check_number_parts(self):
		number_parts = re.findall(r"#+", self.series)
		joined = [part for part in self.parts if "#" in part and part.strip("#")]
		if joined:
			self.problems.append(
				_(
					"The running number {0} must be separated from the text next to it by a dot (.). Write it as {1}."
				).format(bold(re.search(r"#+", joined[0]).group()), bold(self.split_joined_number_parts()))
			)

		if len(number_parts) > 1:
			self.problems.append(
				_(
					"It has more than one running number ({0}), but only the first one is used. Keep only one."
				).format(", ".join(bold(part) for part in number_parts))
			)

	def split_joined_number_parts(self):
		parts = []
		for part in self.parts:
			parts.extend(piece for piece in re.split(r"(#+)", part) if piece)

		return ".".join(parts)

	def check_field_parts(self):
		for part in self.parts:
			if "{" not in part and "}" not in part:
				continue

			if part.count("{") != part.count("}"):
				self.problems.append(_("{0} is missing an opening {{ or a closing }}.").format(bold(part)))
				continue

			if not FIELD_PART.match(part):
				self.problems.append(
					_(
						"{0} must be on its own between dots, otherwise it is left blank. Write it as {1}."
					).format(bold(part), bold(self.split_joined_field_part(part)))
				)

			for fieldname in re.findall(r"\{([^{}]+)\}", part):
				self.check_field_exists(fieldname.strip())

	@staticmethod
	def split_joined_field_part(part):
		pieces = re.split(r"(\{[^{}]+\})", part)
		return ".".join(piece for piece in pieces if piece)

	def check_field_exists(self, fieldname):
		meta = frappe.get_meta(self.target_doctype)
		if meta.has_field(fieldname) or fieldname in default_fields:
			return

		message = _("{0} is not a field of {1}, so it would be left blank.").format(
			bold("{" + fieldname + "}"), _(self.target_doctype)
		)
		if suggestion := self.suggest_field(meta, fieldname):
			message += " " + _("Did you mean {0}?").format(bold("{" + suggestion + "}"))

		self.problems.append(message)

	@staticmethod
	def suggest_field(meta, fieldname):
		if meta.has_field(FIELD_ALIASES.get(fieldname)):
			return FIELD_ALIASES[fieldname]

		matches = get_close_matches(fieldname, meta.get_valid_columns(), n=1)
		return matches[0] if matches else None

	def check_prefix(self):
		parts = [part for part in NamingSeries(self.series).series.split(".") if part]
		number_index = next(index for index, part in enumerate(parts) if part.startswith("#"))
		if any(self.is_meaningful(part) for part in parts[:number_index]):
			return

		number = parts[number_index]
		self.problems.append(
			_(
				"There are no letters or numbers before the running number, so every {0} would look like {1} for every item. Add a prefix before it, for example {2}."
			).format(
				_(self.target_doctype),
				bold("".join(parts[:number_index]) + "1".zfill(len(number))),
				bold(f"{self.sample_prefix}.{number}"),
			)
		)

	@staticmethod
	def is_meaningful(part):
		return (
			part in DATE_PARTS
			or part.startswith("{")
			or bool(has_custom_parser(part))
			or any(char.isalnum() for char in part)
		)

	def throw(self):
		label = _(self.item.meta.get_label(self.fieldname))
		section, tab = get_field_location(self.item.meta, self.fieldname)
		message = _("Please correct {0} in the {1} section of the {2} tab. {3} has these problems:").format(
			bold(label), bold(_(section)), bold(_(tab)), bold(self.series)
		)
		message += "<ul>" + "".join(f"<li>{problem}</li>" for problem in self.problems) + "</ul>"

		frappe.throw(message, title=_("Invalid {0}").format(label))


def get_field_location(meta, fieldname):
	section = tab = ""
	for df in meta.fields:
		if df.fieldtype == "Tab Break":
			tab, section = df.label, ""
		elif df.fieldtype == "Section Break":
			section = df.label or section
		elif df.fieldname == fieldname:
			break

	return section, tab
