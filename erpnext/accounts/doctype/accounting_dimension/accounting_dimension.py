# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import json

import frappe
from frappe import _, scrub
from frappe.custom.doctype.custom_field.custom_field import create_custom_field
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.database.schema import validate_column_name
from frappe.model import core_doctypes_list
from frappe.model.document import Document
from frappe.utils import cint, cstr

from erpnext.accounts.doctype.repost_accounting_ledger.repost_accounting_ledger import (
	get_allowed_types_from_settings,
)

# Document names cannot contain ">", so this cannot collide with a dimension value.
BLANK_ACCOUNTING_DIMENSION = "__blank__>"


class AccountingDimension(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.accounting_dimension_detail.accounting_dimension_detail import (
			AccountingDimensionDetail,
		)

		dimension_defaults: DF.Table[AccountingDimensionDetail]
		disabled: DF.Check
		document_type: DF.Link
		fieldname: DF.Data | None
		label: DF.Data | None
	# end: auto-generated types

	def before_insert(self):
		self.set_fieldname_and_label()

	def validate(self):
		self.validate_fiscal_year_dimension()
		self.validate_doctype()
		validate_column_name(self.fieldname)
		if self.has_value_changed("fieldname"):
			self.validate_fieldname_conflict()
		self.validate_dimension_defaults()

	def validate_doctype(self):
		if self.document_type in (
			*core_doctypes_list,
			"Accounting Dimension",
			"Project",
			"Cost Center",
			"Accounting Dimension Detail",
			"Company",
			"Account",
			"Finance Book",
		):
			msg = _("Not allowed to create accounting dimension for {0}").format(self.document_type)
			frappe.throw(msg)

		meta = frappe.get_meta(self.document_type)
		if meta.istable or meta.issingle:
			frappe.throw(
				_(
					"{0} cannot be used as an accounting dimension as it is not a standalone document type."
				).format(frappe.bold(self.document_type))
			)

		exists = frappe.db.get_value("Accounting Dimension", {"document_type": self.document_type}, ["name"])

		if exists and self.is_new():
			frappe.throw(_("Document Type already used as a dimension"))

		if not self.is_new():
			self.validate_document_type_change()

	def validate_fiscal_year_dimension(self):
		if self.document_type != "Fiscal Year":
			return
		if self.is_new():
			frappe.throw(_("Not allowed to create accounting dimension for {0}").format(self.document_type))
		if not self.disabled:
			frappe.throw(_("Fiscal Year cannot be used as an accounting dimension. Disable this dimension."))

	def validate_document_type_change(self):
		doctype_before_save = frappe.db.get_value("Accounting Dimension", self.name, "document_type")
		if doctype_before_save != self.document_type:
			message = _("Cannot change Reference Document Type.")
			message += _("Please create a new Accounting Dimension if required.")
			frappe.throw(message)

	def validate_fieldname_conflict(self):
		conflicting_doctypes = []
		for doctype in get_doctypes_with_dimensions():
			meta = frappe.get_meta(doctype, cached=False)
			if any(f.fieldname == self.fieldname for f in meta.get("fields")):
				conflicting_doctypes.append(doctype)

		if conflicting_doctypes:
			frappe.msgprint(
				_(
					"Fieldname {0} already exists in the following doctypes: {1}. "
					"A separate dimension field will not be added to these doctypes. "
					"GL Entries will use the value of the existing field as the dimension value."
				).format(
					frappe.bold(self.fieldname),
					", ".join(frappe.bold(d) for d in conflicting_doctypes),
				),
				title=_("Fieldname Conflict"),
				indicator="orange",
			)

	def validate_dimension_defaults(self):
		companies = []
		for default in self.get("dimension_defaults"):
			if default.company not in companies:
				companies.append(default.company)
			else:
				frappe.throw(_("Company {0} is added more than once").format(frappe.bold(default.company)))

	def on_update(self):
		# Field creation reads the dimensions before the framework's post-save cache clear.
		self.clear_cache()
		if frappe.in_test:
			make_dimension_in_accounting_doctypes(doc=self)
		else:
			frappe.enqueue(
				make_dimension_in_accounting_doctypes, doc=self, queue="long", enqueue_after_commit=True
			)
		update_dimension_filter_options()

	def on_trash(self):
		if frappe.in_test:
			delete_accounting_dimension(doc=self)
		else:
			frappe.enqueue(delete_accounting_dimension, doc=self, queue="long", enqueue_after_commit=True)

	def set_fieldname_and_label(self):
		if not self.label:
			self.label = cstr(self.document_type)

		if not self.fieldname:
			self.fieldname = scrub(self.label)


def make_dimension_in_accounting_doctypes(doc, doclist=None):
	if not doclist:
		doclist = get_doctypes_with_dimensions()
	doc_count = len(get_accounting_dimensions())
	count = 0
	repostable_doctypes = get_allowed_types_from_settings(child_doc=True)

	for doctype in doclist:
		if (doc_count + 1) % 2 == 0:
			insert_after_field = "dimension_col_break"
		else:
			insert_after_field = "accounting_dimensions_section"
		df = {
			"fieldname": doc.fieldname,
			"label": doc.label,
			"fieldtype": "Link",
			"options": doc.document_type,
			"insert_after": insert_after_field,
			"owner": "Administrator",
			"allow_on_submit": 1 if doctype in repostable_doctypes else 0,
		}

		meta = frappe.get_meta(doctype, cached=False)
		fieldnames = [d.fieldname for d in meta.get("fields")]

		if df["fieldname"] not in fieldnames:
			if doctype == "Budget":
				add_dimension_to_budget_doctype(df.copy(), doc)
			else:
				create_custom_field(doctype, df, ignore_validate=True)

		count += 1

		frappe.publish_progress(count * 100 / len(doclist), title=_("Creating Dimensions..."))
		frappe.clear_cache(doctype=doctype)


def add_dimension_to_budget_doctype(df, doc):
	df.update(
		{
			"insert_after": "cost_center",
			"depends_on": f"eval:doc.budget_against == '{doc.document_type}'",
		}
	)

	create_custom_field("Budget", df, ignore_validate=True)

	property_setter = frappe.db.exists("Property Setter", "Budget-budget_against-options")

	if property_setter:
		property_setter_doc = frappe.get_doc("Property Setter", "Budget-budget_against-options")
		property_setter_doc.value = property_setter_doc.value + "\n" + doc.document_type
		property_setter_doc.save()

		frappe.clear_cache(doctype="Budget")
	else:
		frappe.get_doc(
			{
				"doctype": "Property Setter",
				"doctype_or_field": "DocField",
				"doc_type": "Budget",
				"field_name": "budget_against",
				"property": "options",
				"property_type": "Text",
				"value": "\nCost Center\nProject\n" + doc.document_type,
			}
		).insert(ignore_permissions=True)


def delete_accounting_dimension(doc):
	doclist = get_doctypes_with_dimensions()

	frappe.db.delete("Custom Field", filters={"fieldname": doc.fieldname, "dt": ["in", doclist]})

	frappe.db.delete("Property Setter", filters={"field_name": doc.fieldname, "doc_type": ["in", doclist]})

	budget_against_property = frappe.get_doc("Property Setter", "Budget-budget_against-options")
	value_list = budget_against_property.value.split("\n")[3:]

	if doc.document_type in value_list:
		value_list.remove(doc.document_type)

	budget_against_property.value = "\nCost Center\nProject\n" + "\n".join(value_list)
	budget_against_property.save()

	for name in frappe.get_all(
		"Accounting Dimension Filter", filters={"accounting_dimension": doc.document_type}, pluck="name"
	):
		frappe.delete_doc("Accounting Dimension Filter", name, ignore_permissions=True)

	update_dimension_filter_options(exclude=doc.document_type)

	for doctype in doclist:
		frappe.clear_cache(doctype=doctype)


def update_dimension_filter_options(exclude=None):
	dimensions = frappe.get_all(
		"Accounting Dimension",
		filters={"document_type": ["!=", exclude]} if exclude else None,
		pluck="document_type",
		order_by="creation",
	)
	options = "\n".join(["", "Cost Center", "Project", *dimensions])

	meta = frappe.get_meta("Accounting Dimension Filter")
	if meta.get_field("accounting_dimension").options == options:
		return

	make_property_setter("Accounting Dimension Filter", "accounting_dimension", "options", options, "Text")


@frappe.whitelist(methods=["POST"])
def disable_dimension(doc: str):
	# toggle_disabling rewrites a Custom Field site-wide, so demand the write that configures dimensions
	frappe.has_permission("Accounting Dimension", "write", throw=True)

	dimension = frappe.parse_json(doc)
	if dimension.get("document_type") == "Fiscal Year" and not cint(dimension.get("disabled")):
		frappe.throw(_("Fiscal Year cannot be used as an accounting dimension. Disable this dimension."))

	if frappe.in_test:
		toggle_disabling(doc=doc)
	else:
		frappe.enqueue(toggle_disabling, doc=doc)


def toggle_disabling(doc):
	doc = frappe.parse_json(doc)

	if doc.get("disabled"):
		df = {"read_only": 1}
	else:
		df = {"read_only": 0}

	doclist = get_doctypes_with_dimensions()

	for doctype in doclist:
		field = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": doc.get("fieldname")})
		if field:
			custom_field = frappe.get_doc("Custom Field", field)
			custom_field.update(df)
			custom_field.save()

		frappe.clear_cache(doctype=doctype)


def get_doctypes_with_dimensions():
	return frappe.get_hooks("accounting_dimension_doctypes")


def get_accounting_dimensions(as_list=True):
	# The database value cache is cleared on document changes and transaction boundaries.
	cache = frappe.db.value_cache["Accounting Dimension"]
	cache_key = ("get_accounting_dimensions",)
	if cache_key not in cache:
		cache[cache_key] = frappe.get_all(
			"Accounting Dimension",
			fields=["label", "fieldname", "disabled", "document_type"],
			filters={"disabled": 0},
		)

	if as_list:
		return [d.fieldname for d in cache[cache_key]]
	else:
		return [d.copy() for d in cache[cache_key]]


def get_checks_for_pl_and_bs_accounts():
	cache = frappe.db.value_cache["Accounting Dimension"]
	detail_cache = frappe.db.value_cache["Accounting Dimension Detail"]
	cache_key = ("get_checks_for_pl_and_bs_accounts",)
	# Both tables must retain the result; changing either invalidates the joined lookup.
	if cache_key in cache and cache[cache_key] is detail_cache.get(cache_key):
		return [d.copy() for d in cache[cache_key]]

	AccountingDimension = frappe.qb.DocType("Accounting Dimension")
	AccountingDimensionDetail = frappe.qb.DocType("Accounting Dimension Detail")

	query = (
		frappe.qb.from_(AccountingDimension)
		.join(AccountingDimensionDetail)
		.on(AccountingDimension.name == AccountingDimensionDetail.parent)
		.select(
			AccountingDimension.label,
			AccountingDimension.disabled,
			AccountingDimension.fieldname,
			AccountingDimensionDetail.default_dimension,
			AccountingDimensionDetail.company,
			AccountingDimensionDetail.mandatory_for_pl,
			AccountingDimensionDetail.mandatory_for_bs,
		)
		.where(AccountingDimension.disabled == 0)
	)

	cache[cache_key] = detail_cache[cache_key] = query.run(as_dict=1)
	return [d.copy() for d in cache[cache_key]]


def get_dimension_with_children(doctype, dimensions):
	if isinstance(dimensions, str):
		dimensions = [dimensions]

	all_dimensions = []

	for dimension in dimensions:
		lft, rgt = frappe.db.get_value(doctype, dimension, ["lft", "rgt"])
		children = frappe.get_all(doctype, filters={"lft": [">=", lft], "rgt": ["<=", rgt]}, order_by="lft")
		all_dimensions += [c.name for c in children]

	return all_dimensions


def get_dimension_filter_values(values, dimension_doctype=None):
	if isinstance(values, str):
		try:
			parsed_values = json.loads(values)
		except json.JSONDecodeError:
			pass
		else:
			if isinstance(parsed_values, list):
				values = parsed_values

	if values is None:
		values = []
	elif not isinstance(values, list | tuple):
		values = [values]

	include_blank = BLANK_ACCOUNTING_DIMENSION in values
	values = [value for value in values if value != BLANK_ACCOUNTING_DIMENSION]

	if values and dimension_doctype and frappe.get_cached_value("DocType", dimension_doctype, "is_tree"):
		values = get_dimension_with_children(dimension_doctype, values)

	return values, include_blank


def get_dimension_filter_condition(field, values, dimension_doctype=None):
	values, include_blank = get_dimension_filter_values(values, dimension_doctype)
	condition = field.isin(values) if values else None

	if include_blank:
		blank_condition = field.isnull() | (field == "")
		condition = condition | blank_condition if condition else blank_condition

	return condition


def get_dimension_filter_sql_condition(fieldname, values, dimension_doctype=None):
	values, include_blank = get_dimension_filter_values(values, dimension_doctype)
	parts = []

	if values:
		parts.append(f"{fieldname} IN ({', '.join(['?'] * len(values))})")

	if include_blank:
		parts.append(f"({fieldname} IS NULL OR {fieldname} = '')")

	return f"({' OR '.join(parts)})" if parts else None, values


def get_dimensions(with_cost_center_and_project: str | bool = False):
	c = frappe.qb.DocType("Accounting Dimension Detail")
	p = frappe.qb.DocType("Accounting Dimension")
	dimension_filters = (
		frappe.qb.from_(p).select(p.label, p.fieldname, p.document_type).where(p.disabled == 0).run(as_dict=1)
	)
	default_dimensions = (
		frappe.qb.from_(c)
		.inner_join(p)
		.on(c.parent == p.name)
		.select(p.fieldname, c.company, c.default_dimension)
		.run(as_dict=1)
	)

	if isinstance(with_cost_center_and_project, str):
		if with_cost_center_and_project.lower().strip() == "true":
			with_cost_center_and_project = True
		else:
			with_cost_center_and_project = False

	if with_cost_center_and_project:
		dimension_filters.extend(
			[
				frappe._dict({"fieldname": "cost_center", "document_type": "Cost Center"}),
				frappe._dict({"fieldname": "project", "document_type": "Project"}),
			]
		)

	default_dimensions_map = {}
	for dimension in default_dimensions:
		default_dimensions_map.setdefault(dimension.company, {})
		default_dimensions_map[dimension.company][dimension.fieldname] = dimension.default_dimension

	return dimension_filters, default_dimensions_map


@frappe.whitelist()
def get_dimensions_for_user(with_cost_center_and_project: str | bool = False):
	"""`get_dimensions` for client scripts, with defaults only for the companies the user can see.

	`override_whitelisted_methods` sends calls to `get_dimensions` here.
	"""
	# raises PermissionError for users without access to Company, such as Website Users
	companies = set(frappe.get_list("Company", pluck="name"))
	dimension_filters, default_dimensions_map = get_dimensions(with_cost_center_and_project)
	return dimension_filters, {
		company: defaults for company, defaults in default_dimensions_map.items() if company in companies
	}


def create_accounting_dimensions_for_doctype(doctype):
	accounting_dimensions = frappe.db.get_all(
		"Accounting Dimension", fields=["fieldname", "label", "document_type", "disabled"]
	)

	if not accounting_dimensions:
		return

	for d in accounting_dimensions:
		field = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": d.fieldname})

		if field:
			continue

		df = {
			"fieldname": d.fieldname,
			"label": d.label,
			"fieldtype": "Link",
			"options": d.document_type,
			"insert_after": "accounting_dimensions_section",
		}

		create_custom_field(doctype, df, ignore_validate=True)

	frappe.clear_cache(doctype=doctype)


def get_dimension_fieldname(dim_doctype: str) -> str:
	"""
	Return the `GL Entry` fieldname for a given dimension.
	"""
	if dim_doctype in ("Cost Center", "Project"):
		return frappe.scrub(dim_doctype)

	return frappe.db.get_value("Accounting Dimension", {"document_type": dim_doctype}, "fieldname")
