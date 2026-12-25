# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from typing import Any

import frappe
from frappe import _, bold, scrub
from frappe.custom.doctype.property_setter.property_setter import delete_property_setter
from frappe.model.base_document import BaseDocument
from frappe.model.document import Document
from frappe.utils.caching import request_cache

# Invoices move stock only when Update Stock is checked
STOCK_UPDATE_OPTIONAL_DOCTYPES = ("Sales Invoice Item", "Purchase Invoice Item")

IGNORED_DIMENSION_DOCTYPES = (
	"Serial and Batch Bundle",
	"Serial and Batch Entry",
	"Pick List Item",
	"Maintenance Visit Purpose",
)


class DoNotChangeError(frappe.ValidationError):
	pass


class CanNotBeChildDoc(frappe.ValidationError):
	pass


class CanNotBeDefaultDimension(frappe.ValidationError):
	pass


class InventoryDimension(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		apply_to_all_doctypes: DF.Check
		condition: DF.Code | None
		dimension_name: DF.Data
		document_type: DF.Link | None
		fetch_from_parent: DF.Literal[None]
		istable: DF.Check
		mandatory_depends_on_backend: DF.SmallText | None
		reference_document: DF.Link
		reqd: DF.Check
		source_fieldname: DF.Data | None
		target_fieldname: DF.Data | None
		type_of_transaction: DF.Literal["", "Inward", "Outward", "Both"]
		validate_negative_stock: DF.Check
	# end: auto-generated types

	def onload(self):
		if not self.is_new() and frappe.db.has_column("Stock Ledger Entry", self.target_fieldname):
			self.set_onload("has_stock_ledger", self.has_stock_ledger())

	def has_stock_ledger(self) -> str:
		if not self.target_fieldname:
			return

		return frappe.get_all(
			"Stock Ledger Entry", filters={self.target_fieldname: ("is", "set"), "is_cancelled": 0}, limit=1
		)

	def validate(self):
		self.validate_reference_document()
		self.validate_fetch_from_parent()
		self.validate_conditions()

	def validate_conditions(self):
		"""Conditions run through `frappe.safe_eval`, so each must compile as one complete expression."""
		conditions_in_use = (
			("condition", not self.apply_to_all_doctypes),
			("mandatory_depends_on_backend", not self.reqd),
		)
		for fieldname, is_used in conditions_in_use:
			condition = (self.get(fieldname) or "").strip()
			if not is_used or not condition:
				continue

			# safe_eval reads the stored value, and a leading space fails there
			self.set(fieldname, condition)
			try:
				compile(condition, fieldname, "eval")
			except SyntaxError as error:
				frappe.throw(
					_("{0}: Invalid python code. {1}").format(_(self.meta.get_label(fieldname)), error.msg),
					title=_("Syntax Error"),
				)

	def validate_fetch_from_parent(self):
		if not self.fetch_from_parent:
			return

		if self.apply_to_all_doctypes:
			allowed = {self.reference_document}
		elif self.document_type and self.istable:
			allowed = {
				field.value for field in get_parent_fields(self.document_type, self.reference_document)
			}
		else:
			allowed = set()

		if self.fetch_from_parent not in allowed:
			frappe.throw(
				_("Fetch Value From {0} is not a {1} field of the parent document").format(
					bold(self.fetch_from_parent), bold(self.reference_document)
				)
			)

	def before_save(self):
		self.do_not_update_document()
		self.reset_value()
		self.set_source_and_target_fieldname()
		self.validate_fieldname_conflicts()
		self.set_type_of_transaction()

	def set_type_of_transaction(self):
		if self.apply_to_all_doctypes:
			self.type_of_transaction = "Both"

	def do_not_update_document(self):
		if self.is_new() or not self.has_stock_ledger():
			return

		old_doc = self._doc_before_save
		allow_to_edit_fields = [
			"fetch_from_parent",
			"type_of_transaction",
			"condition",
			"mandatory_depends_on_backend",
			"validate_negative_stock",
		]

		for field in frappe.get_meta("Inventory Dimension").fields:
			if field.fieldname not in allow_to_edit_fields and old_doc.get(field.fieldname) != self.get(
				field.fieldname
			):
				frappe.throw(
					_(
						"The user can not change value of the field {0} because stock transactions exists against the dimension {1}."
					).format(bold(_(field.label)), bold(self.name)),
					DoNotChangeError,
				)

	def on_trash(self):
		if self.has_stock_ledger():
			frappe.throw(
				_("Inventory Dimension {0} cannot be deleted as stock transactions exist against it").format(
					bold(self.name)
				),
				DoNotChangeError,
			)

		self.delete_custom_fields()

	def delete_custom_fields(self):
		document_fieldnames = [
			self.source_fieldname,
			f"to_{self.source_fieldname}",
			f"from_{self.source_fieldname}",
			f"rejected_{self.source_fieldname}",
		]

		for doctype in self.get_dimension_doctypes():
			for field in frappe.get_all(
				"Custom Field", filters={"dt": doctype, "fieldname": ("in", document_fieldnames)}
			):
				delete_dimension_custom_field(field.name)

		for doctype in ("Stock Ledger Entry", "Stock Closing Balance"):
			for field in frappe.get_all(
				"Custom Field", filters={"dt": doctype, "fieldname": self.target_fieldname}
			):
				delete_dimension_custom_field(field.name)

		frappe.msgprint(_("Deleted custom fields related to the dimension {0}").format(self.name))

	def get_dimension_doctypes(self):
		if not self.apply_to_all_doctypes:
			return [self.document_type]

		return [row[0] for row in get_inventory_documents()]

	def reset_value(self):
		if self.apply_to_all_doctypes:
			self.type_of_transaction = ""

			self.istable = 0
			for field in ["document_type", "condition"]:
				self.set(field, None)

	def validate_reference_document(self):
		if frappe.get_cached_value("DocType", self.reference_document, "istable") == 1:
			frappe.throw(
				_("The reference document {0} can not be child table.").format(self.reference_document),
				CanNotBeChildDoc,
			)

		if self.reference_document in ["Batch", "Serial No", "Warehouse", "Item"]:
			frappe.throw(
				_("The reference document {0} can not be an Inventory Dimension.").format(
					self.reference_document
				),
				CanNotBeDefaultDimension,
			)

	def set_source_and_target_fieldname(self) -> None:
		if not self.source_fieldname:
			self.source_fieldname = scrub(self.dimension_name)

		if not self.target_fieldname:
			self.target_fieldname = scrub(self.dimension_name)

	def validate_fieldname_conflicts(self):
		fields_by_doctype = {
			"Stock Ledger Entry": [self.target_fieldname],
			"Stock Closing Balance": [self.target_fieldname],
		}

		for doctype in self.get_dimension_doctypes():
			if doctype in IGNORED_DIMENSION_DOCTYPES:
				continue

			fieldnames = fields_by_doctype.setdefault(doctype, [])
			fieldnames.append(self.source_fieldname)

			if doctype in ("Sales Invoice Item", "Delivery Note Item", "Stock Entry Detail"):
				fieldnames.append(f"to_{self.source_fieldname}")
			elif doctype in ("Purchase Invoice Item", "Purchase Receipt Item"):
				fieldnames.extend((f"from_{self.source_fieldname}", f"rejected_{self.source_fieldname}"))

		incompatible_fields = []
		for doctype, fieldnames in fields_by_doctype.items():
			meta = frappe.get_meta(doctype, cached=False)
			for fieldname in fieldnames:
				field = meta.get_field(fieldname)
				if not field:
					continue
				if field.fieldtype != "Link" or field.options != self.reference_document:
					incompatible_fields.append(f"{doctype}.{fieldname} ({field.fieldtype})")

		if incompatible_fields:
			frappe.throw(
				_(
					"Cannot create inventory dimension fields because incompatible fields already "
					"exist: {0}. Choose a different dimension name."
				).format(", ".join(incompatible_fields)),
				title=_("Fieldname Conflict"),
			)

	def on_update(self):
		self.add_custom_fields()

	@staticmethod
	def get_insert_after_fieldname(doctype):
		return frappe.get_all(
			"DocField",
			fields=["fieldname"],
			filters={"parent": doctype},
			order_by="idx desc",
			limit=1,
		)[0].fieldname

	def get_dimension_fields(self, doctype=None):
		if not doctype:
			doctype = self.document_type

		label_start_with = ""
		if doctype in ["Purchase Invoice Item", "Purchase Receipt Item"]:
			label_start_with = "Target"
		elif doctype in ["Sales Invoice Item", "Delivery Note Item", "Stock Entry Detail"]:
			label_start_with = "Source"

		label = self.dimension_name
		# nosemgrep: python.lang.correctness.useless-comparison.no-strings-as-booleans -- label_start_with is a variable
		if label_start_with:
			label = f"{label_start_with} {self.dimension_name}"

		dimension_fields = [
			dict(
				fieldname="inventory_dimension",
				fieldtype="Section Break",
				insert_after=self.get_insert_after_fieldname(doctype),
				label=_("Inventory Dimension"),
				collapsible=1,
				depends_on="eval:parent.update_stock" if doctype in STOCK_UPDATE_OPTIONAL_DOCTYPES else "",
			),
			dict(
				fieldname=self.source_fieldname,
				fieldtype="Link",
				insert_after="inventory_dimension",
				options=self.reference_document,
				label=_(label),
				depends_on="eval:doc.s_warehouse" if doctype == "Stock Entry Detail" else "",
				search_index=1,
			),
		]

		if doctype in ["Purchase Invoice Item", "Purchase Receipt Item"]:
			dimension_fields.append(
				dict(
					fieldname="rejected_" + self.source_fieldname,
					fieldtype="Link",
					insert_after=self.source_fieldname,
					options=self.reference_document,
					label=_("Rejected " + self.dimension_name),
					search_index=1,
				)
			)

		return dimension_fields

	def add_custom_fields(self):
		custom_fields = {}

		dimension_fields = []
		if self.apply_to_all_doctypes:
			for doctype in get_inventory_documents():
				dimension_fields = self.get_dimension_fields(doctype[0])
				self.add_transfer_field(doctype[0], dimension_fields)
				custom_fields.setdefault(doctype[0], dimension_fields)
		else:
			dimension_fields = self.get_dimension_fields()

			self.add_transfer_field(self.document_type, dimension_fields)
			custom_fields.setdefault(self.document_type, dimension_fields)

		for dt in ["Stock Ledger Entry", "Stock Closing Balance"]:
			if (
				dimension_fields
				and not frappe.db.get_value("Custom Field", {"dt": dt, "fieldname": self.target_fieldname})
				and not field_exists(dt, self.target_fieldname)
			):
				dimension_field = dimension_fields[1].copy()
				dimension_field["fieldname"] = self.target_fieldname
				custom_fields[dt] = dimension_field

		filter_custom_fields = {}
		if custom_fields:
			for doctype, fields in custom_fields.items():
				if doctype in IGNORED_DIMENSION_DOCTYPES:
					continue

				if isinstance(fields, dict):
					fields = [fields]

				for field in fields:
					if not field_exists(doctype, field["fieldname"]):
						filter_custom_fields.setdefault(doctype, []).append(field)

		create_dimension_custom_fields(filter_custom_fields)

	def add_transfer_field(self, doctype, dimension_fields):
		if doctype not in [
			"Stock Entry Detail",
			"Sales Invoice Item",
			"Delivery Note Item",
			"Purchase Invoice Item",
			"Purchase Receipt Item",
		]:
			return

		fieldname_start_with = "to"
		label_start_with = "Target"
		display_depends_on = ""

		if doctype in ["Purchase Invoice Item", "Purchase Receipt Item"]:
			fieldname_start_with = "from"
			label_start_with = "Source"
			display_depends_on = "eval:parent.is_internal_supplier == 1"
		elif doctype != "Stock Entry Detail":
			display_depends_on = "eval:parent.is_internal_customer == 1"
		elif doctype == "Stock Entry Detail":
			display_depends_on = "eval:doc.t_warehouse"

		fieldname = f"{fieldname_start_with}_{self.source_fieldname}"
		label = f"{label_start_with} {self.dimension_name}"

		if field_exists(doctype, fieldname):
			return

		dimension_fields.extend(
			[
				dict(
					fieldname="inventory_dimension_col_break",
					fieldtype="Column Break",
					insert_after=self.source_fieldname,
				),
				dict(
					fieldname=fieldname,
					fieldtype="Link",
					insert_after="inventory_dimension_col_break",
					options=self.reference_document,
					label=label,
					depends_on=display_depends_on,
				),
			]
		)


def field_exists(doctype, fieldname) -> str | None:
	return frappe.db.get_value("DocField", {"parent": doctype, "fieldname": fieldname}, "name")


@frappe.whitelist()
def get_inventory_documents(
	doctype: Any | None = None,
	txt: str | None = None,
	searchfield: str | None = None,
	start: int | None = None,
	page_len: int | None = None,
	filters: dict | None = None,
):
	and_filters = [["DocField", "parent", "not in", ["Batch", "Serial No", "Item Price"]]]
	or_filters = [
		["DocField", "options", "in", ["Batch", "Serial No"]],
		["DocField", "parent", "in", ["Putaway Rule"]],
	]

	if txt:
		and_filters.append(["DocField", "parent", "like", f"%{txt}%"])

	return frappe.get_all(
		"DocField",
		fields=["parent"],
		filters=and_filters,
		or_filters=or_filters,
		start=start,
		page_length=page_len,
		as_list=1,
		distinct=True,
	)


def get_evaluated_inventory_dimension(doc, sl_dict, parent_doc=None):
	dimensions = get_document_wise_inventory_dimensions(doc.doctype)
	filter_dimensions = []
	for row in dimensions:
		if row.type_of_transaction and row.type_of_transaction != "Both":
			if (
				row.type_of_transaction == "Inward"
				if doc.docstatus == 1
				else row.type_of_transaction != "Inward"
			) and sl_dict.actual_qty < 0:
				continue
			elif (
				row.type_of_transaction == "Outward"
				if doc.docstatus == 1
				else row.type_of_transaction != "Outward"
			) and sl_dict.actual_qty > 0:
				continue

		if row.condition and not frappe.safe_eval(row.condition, get_condition_values(doc, parent_doc)):
			continue

		filter_dimensions.append(row)

	return filter_dimensions


def get_condition_values(doc, parent_doc=None):
	values = {"doc": get_field_values(doc)}
	if parent_doc:
		values["parent"] = get_field_values(parent_doc)

	return values


def get_field_values(doc):
	if isinstance(doc, BaseDocument):
		return frappe._dict(doc.get_valid_dict(sanitize=False, ignore_virtual=True), doctype=doc.doctype)

	return frappe._dict(doc)


@request_cache
def get_document_wise_inventory_dimensions(doctype) -> dict:
	return frappe.get_all(
		"Inventory Dimension",
		fields=[
			"name",
			"source_fieldname",
			"condition",
			"target_fieldname",
			"type_of_transaction",
			"fetch_from_parent",
		],
		or_filters={"document_type": doctype, "apply_to_all_doctypes": 1},
	)


# rows of these doctypes need the source field only when this holds
MANDATORY_SOURCE_CONDITIONS = {
	"Stock Entry Detail": "doc.s_warehouse",
	"Purchase Receipt Item": "doc.qty",
	"Purchase Invoice Item": "doc.qty",
	"Subcontracting Receipt Supplied Item": "doc.reference_name",
	"Packed Item": "doc.parent_detail_docname and parent.doctype in ('Delivery Note', 'Sales Invoice', 'POS Invoice')",
}

# internal transfer field prefix and the condition under which it shows
TRANSFER_DIMENSION_FIELDS = {
	"Stock Entry Detail": ("to_", "doc.t_warehouse"),
	"Delivery Note Item": ("to_", "parent.is_internal_customer == 1"),
	"Sales Invoice Item": ("to_", "parent.is_internal_customer == 1"),
	"Purchase Receipt Item": ("from_", "parent.is_internal_supplier == 1"),
	"Purchase Invoice Item": ("from_", "parent.is_internal_supplier == 1"),
}


@request_cache
def get_mandatory_inventory_dimensions(doctype) -> list:
	"""Return the mandatory or conditionally mandatory dimensions of the child `doctype`."""
	dimensions = frappe.get_all(
		"Inventory Dimension",
		fields=["name", "source_fieldname", "reqd", "mandatory_depends_on_backend"],
		or_filters={"document_type": doctype, "apply_to_all_doctypes": 1},
	)

	return [d for d in dimensions if d.reqd or (d.mandatory_depends_on_backend or "").strip()]


def get_mandatory_dimension_fields(doctype, dimension) -> list:
	"""Return (fieldname, condition) pairs a row of `doctype` must fill. A `None` condition means always."""
	fieldname = dimension.source_fieldname
	backend_condition = None if dimension.reqd else dimension.mandatory_depends_on_backend.strip()
	condition = join_conditions(MANDATORY_SOURCE_CONDITIONS.get(doctype), backend_condition)
	fields = [(fieldname, condition)]

	if doctype in ("Purchase Receipt Item", "Purchase Invoice Item"):
		fields.append((f"rejected_{fieldname}", join_conditions("doc.rejected_qty > 0", backend_condition)))

	if transfer_field := TRANSFER_DIMENSION_FIELDS.get(doctype):
		prefix, display_condition = transfer_field
		fields.append((prefix + fieldname, join_conditions(display_condition, backend_condition)))

	return fields


def join_conditions(*conditions) -> str | None:
	return " and ".join(f"({condition})" for condition in conditions if condition) or None


def set_transit_dimensions(source_row, target_row):
	"""Map the transit dimension of an internal transfer: the sender's target is the receiver's source."""
	to_receiver = target_row.doctype in ("Purchase Receipt Item", "Purchase Invoice Item")
	source_prefix, target_prefix = ("to_", "from_") if to_receiver else ("from_", "to_")
	for dimension in get_inventory_dimensions():
		fieldname = dimension.source_fieldname
		value = source_row.get(source_prefix + fieldname) or source_row.get(fieldname)
		if value and target_row.meta.has_field(target_prefix + fieldname):
			target_row.set(target_prefix + fieldname, value)


@frappe.whitelist()
@request_cache
def get_inventory_dimensions():
	return frappe.get_all(
		"Inventory Dimension",
		fields=[
			"target_fieldname as fieldname",
			"source_fieldname",
			"reference_document as doctype",
			"validate_negative_stock",
			"name as dimension_name",
		],
		order_by="creation",  # pg-ok: dropped under distinct on PG — config-list iteration order only, not data
		distinct=True,
	)


@frappe.whitelist()
def delete_dimension(dimension: str):
	doc = frappe.get_doc("Inventory Dimension", dimension)
	doc.delete()


@frappe.whitelist()
def get_parent_fields(child_doctype: str, dimension_name: str):
	frappe.has_permission("Inventory Dimension", "read", throw=True)

	parent_doctypes = frappe.get_all("DocField", fields=["parent"], filters={"options": child_doctype})

	fields = []

	fields.extend(
		frappe.get_all(
			"DocField",
			fields=["fieldname as value", "label"],
			filters={"options": dimension_name, "parent": ("in", [d.parent for d in parent_doctypes])},
		)
	)

	fields.extend(
		frappe.get_all(
			"Custom Field",
			fields=["fieldname as value", "label"],
			filters={"options": dimension_name, "dt": ("in", [d.parent for d in parent_doctypes])},
		)
	)

	return fields


def create_dimension_custom_fields(custom_fields):
	frappe.flags.in_create_custom_fields = True
	try:
		for doctype, fields in custom_fields.items():
			for df in fields:
				save_dimension_custom_field(doctype, df)
	finally:
		frappe.flags.in_create_custom_fields = False

	for doctype in custom_fields:
		frappe.clear_cache(doctype=doctype)
		frappe.db.updatedb(doctype)


def save_dimension_custom_field(doctype, df):
	name = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": df["fieldname"]})
	if name:
		custom_field = frappe.get_doc("Custom Field", name)
		original_values = custom_field.as_dict()
		custom_field.update(df)
		if custom_field.as_dict() == original_values:
			return
	else:
		custom_field = frappe.get_doc(
			{
				"doctype": "Custom Field",
				"dt": doctype,
				"permlevel": 0,
				"fieldtype": "Data",
				"hidden": 0,
				"is_system_generated": 1,
				**df,
			}
		)

	custom_field.flags.ignore_permissions = True
	custom_field.save()


def delete_dimension_custom_field(name):
	field = frappe.db.get_value("Custom Field", name, ["dt", "fieldname"], as_dict=True)
	frappe.delete_doc("Custom Field", name, ignore_permissions=True, ignore_on_trash=True)
	delete_property_setter(field.dt, field_name=field.fieldname)
	remove_field_from_doctype_layouts(field.dt, field.fieldname)
	frappe.clear_cache(doctype=field.dt)


def remove_field_from_doctype_layouts(doctype, fieldname):
	for layout in frappe.get_all("DocType Layout", filters={"document_type": doctype}, pluck="name"):
		layout_doc = frappe.get_doc("DocType Layout", layout)
		rows = [row for row in layout_doc.fields if row.fieldname == fieldname]
		if rows:
			layout_doc.remove(rows[0])
			layout_doc.flags.ignore_permissions = True
			layout_doc.save()
