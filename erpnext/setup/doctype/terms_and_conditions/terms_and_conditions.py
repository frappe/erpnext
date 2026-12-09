# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
from frappe import _, throw
from frappe.model import get_permitted_fields
from frappe.model.document import Document
from frappe.utils import cint
from frappe.utils.data import make_filter_tuple
from frappe.utils.jinja import safe_render_flags

from erpnext.utilities.message_template import get_message_environment, validate_message_template


class TermsandConditions(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		buying: DF.Check
		copy_attachments_to_transaction: DF.Check
		disabled: DF.Check
		selling: DF.Check
		terms: DF.TextEditor | None
		title: DF.Data
	# end: auto-generated types

	def validate(self):
		validate_terms_globals(self.terms)
		if not cint(self.disabled) and not any(
			cint(self.get(module)) for module in ("buying", "selling", "hr")
		):
			throw(_("At least one of the Applicable Modules should be selected"))


@frappe.whitelist()
def get_terms_and_conditions(template_name, doc):
	if isinstance(doc, str):
		doc = json.loads(doc)

	tnc = frappe.get_cached_doc("Terms and Conditions", template_name)
	tnc.check_permission()
	validate_terms_and_conditions(template_name, get_terms_module(doc))

	if not tnc.terms:
		return

	if ".__" in tnc.terms:
		throw(_("Illegal template"))

	with safe_render_flags():
		return get_terms_environment(tnc.modified_by).from_string(tnc.terms).render(doc)


def get_terms_environment(author):
	# Terms may also list records that both their author and the reader can see.
	jenv = get_message_environment()

	def get_list(doctype, filters=None, fields=None, order_by=None, limit_page_length=20):
		return get_terms_list(author, doctype, filters, fields, order_by, limit_page_length)

	jenv.globals["frappe"].update(get_list=get_list, db=dict(get_list=get_list))
	return jenv


def validate_terms_globals(terms):
	validate_message_template(terms, _("Terms and Conditions"), get_terms_environment(None))


def get_terms_list(author, doctype, filters=None, fields=None, order_by=None, limit_page_length=20):
	"""Read simple fields and records permitted to both the template editor and the caller."""
	author = author or "Guest"
	frappe.has_permission(doctype, "read", user=author, throw=True)
	frappe.has_permission(doctype, "read", throw=True)
	permitted_fields = set(get_permitted_fields(doctype, user=author, permission_type="read")) & set(
		get_permitted_fields(doctype, permission_type="read")
	)
	# A privileged renderer must not unmask a field for a less privileged editor.
	meta = frappe.get_meta(doctype)
	permitted_fields -= {df.fieldname for df in meta.fields if df.get("mask")}
	permitted_fields -= {df.fieldname for df in meta.fields if df.fieldtype == "Password"}
	fields = fields or ["name"]
	if isinstance(fields, str):
		fields = [fields]
	if not isinstance(filters, dict | type(None)):
		throw(_("Terms and Conditions queries require dictionary filters"), frappe.PermissionError)
	if fields == ["*"]:
		fields = sorted(permitted_fields)
	query_fields = set(fields) | set(filters or {})
	if order_by:
		for clause in order_by.split(","):
			parts = clause.strip().split()
			if len(parts) not in (1, 2) or (len(parts) == 2 and parts[1].lower() not in ("asc", "desc")):
				throw(_("Invalid Terms and Conditions query order"), frappe.PermissionError)
			query_fields.add(parts[0])
	if not query_fields.issubset(permitted_fields):
		throw(_("Not permitted to query these fields in Terms and Conditions"), frappe.PermissionError)
	if editor_reads_all_records(doctype, author):
		return frappe.get_list(
			doctype, fields=fields, filters=filters, order_by=order_by, limit_page_length=limit_page_length
		)

	# v15 list queries are SQL strings, so scope the caller's query to the editor's records by name.
	author_names = frappe.get_list(
		doctype, fields=["name"], filters=filters, user=author, order_by="", limit_page_length=0, pluck="name"
	)
	if not author_names:
		return []
	query_filters = [make_filter_tuple(doctype, key, value) for key, value in (filters or {}).items()]
	query_filters.append([doctype, "name", "in", author_names])
	return frappe.get_list(
		doctype,
		fields=fields,
		filters=query_filters,
		order_by=order_by,
		limit_page_length=limit_page_length,
	)


def editor_reads_all_records(doctype, author):
	"""Return True when the editor's read access to the doctype has no record-level restriction."""
	from frappe.desk.reportview import build_match_conditions

	role_permissions = frappe.permissions.get_role_permissions(frappe.get_meta(doctype), user=author)
	if not (role_permissions.get("read") or role_permissions.get("select")):
		return False

	return not build_match_conditions(doctype, user=author)


def validate_terms_and_conditions(template_name, module=None):
	if not template_name:
		return
	tnc = frappe.get_cached_doc("Terms and Conditions", template_name)
	if cint(tnc.disabled):
		throw(_("Terms and Conditions {0} is disabled").format(frappe.bold(template_name)))
	if module and not cint(tnc.get(module)):
		throw(
			_("Terms and Conditions {0} is not applicable to {1}").format(
				frappe.bold(template_name), _("Selling") if module == "selling" else _("Buying")
			)
		)


def get_default_terms(company, module):
	"""The company's default template for the module, if it is enabled, applicable and readable."""
	tc_name = frappe.get_cached_value("Company", company, f"default_{module}_terms")
	if not tc_name:
		return

	disabled, applicable = frappe.get_cached_value("Terms and Conditions", tc_name, ["disabled", module])
	if (
		not cint(disabled)
		and cint(applicable)
		and frappe.has_permission("Terms and Conditions", "read", tc_name)
	):
		return tc_name


def set_terms(doc, method=None):
	"""Render the terms of the template, and of the company default on insert, as the form does."""
	if doc.is_new() and not doc.tc_name and not doc.terms:
		doc.tc_name = get_default_terms(doc.company, get_terms_module(doc))

	# the form cannot render a template its user may not read either, and keeps the terms
	if doc.tc_name and frappe.has_permission("Terms and Conditions", "read", doc.tc_name):
		clear_stale_terms(doc)
		doc.set_missing_terms()


def clear_stale_terms(doc):
	"""Clear terms of the previous template when only the template changed, so the new one renders."""
	before_save = doc.get_doc_before_save()
	if doc.get("tc_name") and before_save and before_save.tc_name != doc.tc_name:
		if before_save.terms == doc.terms:
			doc.terms = None


def clear_inapplicable_terms(doc):
	"""Clear a template mapped from the other side, and the terms rendered from it."""
	module = get_terms_module(doc)
	tc_name = doc.get("tc_name")
	if module and tc_name and not cint(frappe.get_cached_value("Terms and Conditions", tc_name, module)):
		doc.tc_name = None
		doc.terms = None


def get_terms_module(doc):
	doctype = doc.get("doctype")
	if doctype in (
		"Quotation",
		"Sales Order",
		"Delivery Note",
		"Sales Invoice",
		"POS Invoice",
		"POS Profile",
	):
		return "selling"
	if doctype in (
		"Supplier Quotation",
		"Purchase Order",
		"Purchase Receipt",
		"Purchase Invoice",
		"Request for Quotation",
		"Material Request",
	):
		return "buying"
	if doctype == "Blanket Order":
		return "selling" if doc.get("blanket_order_type") == "Selling" else "buying"
