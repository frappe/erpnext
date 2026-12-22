# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import add_days, getdate, today

from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import get_unused_lots


def execute(filters=None):
	filters = frappe._dict(filters or {})
	if not (filters.company and filters.customer):
		frappe.throw(_("Please select a Company and a Customer."))

	filters.to_date = filters.to_date or today()
	if filters.from_date and getdate(filters.from_date) > getdate(filters.to_date):
		frappe.throw(_("From Date cannot be after To Date."))

	return get_columns(), get_rows(filters)


def get_rows(filters):
	rows = get_entries(filters) + get_expired_points(filters)
	# a stable sort, so rows of the same day keep the order in which they were written
	rows.sort(key=lambda row: (row.loyalty_program, row.posting_date))
	opening_balances = get_opening_balances(filters)

	result = []
	for program in sorted({row.loyalty_program for row in rows} | set(opening_balances)):
		balance = opening_balances.get(program, 0)
		if filters.from_date:
			result.append(
				frappe._dict(
					posting_date=getdate(filters.from_date),
					loyalty_program=program,
					entry_type=_("Opening Balance"),
					balance=balance,
				)
			)

		for row in rows:
			if row.loyalty_program == program:
				balance += row.loyalty_points
				row.balance = balance
				result.append(row)

	return result


def get_entries(filters):
	conditions = {
		"company": filters.company,
		"customer": filters.customer,
		"posting_date": ("between", (filters.from_date or "1900-01-01", filters.to_date)),
		"is_cancelled": 0,
	}
	if filters.loyalty_program:
		conditions["loyalty_program"] = filters.loyalty_program

	return frappe.get_all(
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
		order_by="posting_date asc, creation asc",
	)


def get_expired_points(filters):
	"""Return a row for each lot that has expired but has no Expiry row yet, because the daily job writes it."""
	rows = []
	for lot in get_lots_to_expire(filters):
		posting_date = add_days(lot.expiry_date, 1)
		if not filters.from_date or posting_date >= getdate(filters.from_date):
			rows.append(
				frappe._dict(
					posting_date=posting_date,
					loyalty_program=lot.loyalty_program,
					entry_type="Expiry",
					voucher_type=lot.voucher_type,
					voucher_no=lot.voucher_no,
					loyalty_points=-lot.points_left,
					expiry_date=lot.expiry_date,
				)
			)

	return rows


def get_lots_to_expire(filters, date=None):
	return get_unused_lots(
		to_date=add_days(date or filters.to_date, -1),
		company=filters.company,
		customer=filters.customer,
		loyalty_program=filters.loyalty_program,
	)


def get_opening_balances(filters):
	if not filters.from_date:
		return {}

	entry = frappe.qb.DocType("Loyalty Point Entry")
	query = (
		frappe.qb.from_(entry)
		.select(entry.loyalty_program, Sum(entry.loyalty_points))
		.where(
			(entry.company == filters.company)
			& (entry.customer == filters.customer)
			& (entry.posting_date < filters.from_date)
			& (entry.is_cancelled == 0)
		)
		.groupby(entry.loyalty_program)
	)
	if filters.loyalty_program:
		query = query.where(entry.loyalty_program == filters.loyalty_program)

	balances = dict(query.run())
	for lot in get_lots_to_expire(filters, add_days(filters.from_date, -1)):
		balances[lot.loyalty_program] = balances.get(lot.loyalty_program, 0) - lot.points_left

	return balances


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
