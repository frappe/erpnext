# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe.sessions import get_csrf_token

from erpnext.accounts.doctype.payment_request.payment_request import (
	PORTAL_PAYABLE_DOCTYPES,
	get_amount,
)
from erpnext.controllers.website_list_for_contact import has_website_permission

PORTAL_ORDER_DOCTYPES = (
	"Quotation",
	"Sales Order",
	"Delivery Note",
	"Sales Invoice",
	"Supplier Quotation",
	"Purchase Order",
	"Purchase Invoice",
)


def get_context(context):
	context.no_cache = 1
	context.show_sidebar = True
	context.doc = get_permitted_doc(frappe.form_dict.doctype, frappe.form_dict.name)
	if hasattr(context.doc, "set_indicator"):
		context.doc.set_indicator()

	context.parents = frappe.form_dict.parents
	context.title = frappe.form_dict.name
	context.payment_ref = frappe.db.get_value(
		"Payment Request", {"reference_name": frappe.form_dict.name}, "name"
	)

	default_print_format = frappe.db.get_value(
		"Property Setter",
		dict(property="default_print_format", doc_type=frappe.form_dict.doctype),
		"value",
	)
	if default_print_format:
		context.print_format = default_print_format
	else:
		context.print_format = "Standard"

	if not frappe.has_website_permission(context.doc):
		context.doc.apply_fieldlevel_read_permissions()

	context.available_loyalty_points = 0.0
	if context.doc.get("customer"):
		# check for the loyalty program of the customer
		customer_loyalty_program = frappe.db.get_value("Customer", context.doc.customer, "loyalty_program")

		if customer_loyalty_program:
			from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_details

			# website permission on the order is already checked above; this page only needs
			# the customer's own point balance, so skip the desk-permission wrapper
			loyalty_details = get_loyalty_details(context.doc.customer, customer_loyalty_program)
			context.available_loyalty_points = int(loyalty_details.get("loyalty_points"))

	context.show_pay_button, context.pay_amount = get_payment_details(context.doc)

	context.show_make_pi_button = False
	if context.doc.get("supplier"):
		# show Make Purchase Invoice button based on permission
		context.show_make_pi_button = frappe.has_permission("Purchase Invoice", "create")

	if context.show_pay_button or context.show_make_pi_button:
		context.csrf_token = get_csrf_token()


def get_permitted_doc(doctype, name):
	if doctype not in PORTAL_ORDER_DOCTYPES:
		raise frappe.PermissionError

	doc = frappe.get_doc(doctype, name)
	if not (doc.has_permission("read") or frappe.has_website_permission(doc)):
		# bare error, so the page matches the framework's 403 for a missing record
		raise frappe.PermissionError

	return doc


def get_attachments(dt, dn):
	return frappe.get_all(
		"File",
		fields=["name", "file_name", "file_url", "is_private"],
		filters={"attached_to_name": dn, "attached_to_doctype": dt, "is_private": 0},
	)


def get_payment_details(doc):
	if (
		"payments" not in frappe.get_installed_apps()
		or doc.doctype not in PORTAL_PAYABLE_DOCTYPES
		or doc.docstatus != 1
		or not (
			has_website_permission(doc, "read", frappe.session.user)
			or (frappe.has_permission("Payment Request", "create") and doc.has_permission("read"))
		)
	):
		return False, 0

	amount = get_amount(doc)
	return (True, amount) if amount > 0 else (False, 0)
