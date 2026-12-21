# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.query_builder import Case
from frappe.query_builder.functions import Sum
from frappe.utils import cint, flt, today

from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_tier, get_total_spent_by_customer

# Expiry rows are left out: points expire by their date, whether or not the daily job has run
POINT_COLUMNS = {
	"earned": ("Earn",),
	"redeemed": ("Redeem",),
	"reversed": ("Earn Reversal", "Redeem Reversal"),
	"adjusted": ("Adjustment", "Opening"),
}


def execute(filters=None):
	filters = frappe._dict(filters or {})
	filters.date = filters.date or today()
	rows = get_rows(filters)
	set_tiers(rows, filters.company)
	return get_columns(), rows


def get_rows(filters):
	entry = frappe.qb.DocType("Loyalty Point Entry")
	customer = frappe.qb.DocType("Customer")
	expired = Case().when(entry.expiry_date < filters.date, -entry.loyalty_points).else_(0)
	points = [
		Sum(Case().when(entry.entry_type.isin(entry_types), entry.loyalty_points).else_(0)).as_(column)
		for column, entry_types in POINT_COLUMNS.items()
	]

	query = (
		frappe.qb.from_(entry)
		.inner_join(customer)
		.on(customer.name == entry.customer)
		.select(
			entry.customer,
			customer.customer_name,
			entry.loyalty_program,
			*points,
			Sum(expired).as_("expired"),
		)
		.where(
			(entry.company == filters.company)
			& (entry.posting_date <= filters.date)
			& (entry.entry_type != "Expiry")
			& (entry.is_cancelled == 0)
		)
		.groupby(entry.customer, customer.customer_name, entry.loyalty_program)
		.orderby(entry.customer)
		.orderby(entry.loyalty_program)
	)
	for field in ("customer", "loyalty_program"):
		if filters.get(field):
			query = query.where(entry[field] == filters.get(field))

	rows = query.run(as_dict=True)
	for row in rows:
		row.available = cint(sum(flt(row[column]) for column in (*POINT_COLUMNS, "expired")))

	return rows


def set_tiers(rows, company):
	"""Set the tier of today, which the date filter does not change."""
	for program in {row.loyalty_program for row in rows}:
		collection_rules = frappe.get_cached_doc("Loyalty Program", program).collection_rules
		if not collection_rules:
			continue

		total_spent = get_total_spent_by_customer(program, company)
		for row in rows:
			if row.loyalty_program == program:
				row.tier = get_tier(collection_rules, flt(total_spent.get(row.customer))).tier_name


def get_columns():
	def points(fieldname, label):
		return {"fieldname": fieldname, "label": label, "fieldtype": "Int", "width": 110}

	return [
		{
			"fieldname": "customer",
			"label": _("Customer"),
			"fieldtype": "Link",
			"options": "Customer",
			"width": 180,
		},
		{"fieldname": "customer_name", "label": _("Customer Name"), "fieldtype": "Data", "width": 180},
		{
			"fieldname": "loyalty_program",
			"label": _("Loyalty Program"),
			"fieldtype": "Link",
			"options": "Loyalty Program",
			"width": 180,
		},
		points("earned", _("Earned")),
		points("redeemed", _("Redeemed")),
		points("reversed", _("Reversed")),
		points("adjusted", _("Adjusted")),
		points("expired", _("Expired")),
		points("available", _("Available")),
		{"fieldname": "tier", "label": _("Current Tier"), "fieldtype": "Data", "width": 120},
	]
