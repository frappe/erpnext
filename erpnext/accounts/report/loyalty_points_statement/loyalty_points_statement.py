# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _


def execute(filters=None):
	filters = frappe._dict(filters or {})
	if not (filters.company and filters.customer):
		frappe.throw(_("Please select a Company and a Customer."))

	return get_columns(), get_rows(filters)


def get_rows(filters):
	conditions = {"company": filters.company, "customer": filters.customer, "is_cancelled": 0}
	if filters.loyalty_program:
		conditions["loyalty_program"] = filters.loyalty_program

	rows = frappe.get_all(
		"Loyalty Point Entry",
		filters=conditions,
		fields=[
			"posting_date",
			"loyalty_program",
			"entry_type",
			"voucher_type",
			"voucher_no",
			"loyalty_points",
			"expiry_date",
			"discretionary_reason",
		],
		order_by="loyalty_program asc, posting_date asc, creation asc",
	)

	balances = {}
	for row in rows:
		balances[row.loyalty_program] = balances.get(row.loyalty_program, 0) + row.loyalty_points
		row.balance = balances[row.loyalty_program]

	return rows


def get_columns():
	def column(fieldname, label, fieldtype, width, options=None):
		return {
			"fieldname": fieldname,
			"label": label,
			"fieldtype": fieldtype,
			"options": options,
			"width": width,
		}

	return [
		column("posting_date", _("Posting Date"), "Date", 110),
		column("loyalty_program", _("Loyalty Program"), "Link", 170, "Loyalty Program"),
		column("entry_type", _("Entry Type"), "Data", 130),
		column("voucher_type", _("Voucher Type"), "Link", 160, "DocType"),
		column("voucher_no", _("Voucher No"), "Dynamic Link", 180, "voucher_type"),
		column("loyalty_points", _("Points"), "Int", 90),
		column("expiry_date", _("Expiry Date"), "Date", 110),
		column("balance", _("Balance"), "Int", 90),
		column("discretionary_reason", _("Reason"), "Data", 180),
	]
