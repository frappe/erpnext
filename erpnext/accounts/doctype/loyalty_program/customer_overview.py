# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.core.doctype.user_permission.user_permission import get_user_permissions
from frappe.permissions import get_allowed_docs_for_doctype
from frappe.utils import cint, flt, getdate, today

from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
	NO_EXPIRY_DATE,
	get_unused_lots,
)
from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_details, get_tier


@frappe.whitelist()
def get_customer_loyalty(customer: str) -> list[dict]:
	"""Return the balance, tier and expiry schedule of each program the customer is in or has points in."""
	frappe.has_permission("Customer", doc=customer, throw=True)
	# the points follow the invoices, as in the dashboard of the form
	if not frappe.has_permission("Sales Invoice", "read"):
		return []

	allowed_companies = get_allowed_docs_for_doctype(
		get_user_permissions().get("Company", []), "Sales Invoice"
	)
	return [
		get_program_overview(customer, program)
		for program in get_programs(customer)
		if not allowed_companies or program.company in allowed_companies
	]


def get_programs(customer: str) -> list:
	names = set(
		frappe.get_all(
			"Loyalty Point Entry",
			filters={"customer": customer, "is_cancelled": 0},
			distinct=True,
			pluck="loyalty_program",
		)
	)
	names.add(frappe.db.get_value("Customer", customer, "loyalty_program"))
	return [frappe.get_cached_doc("Loyalty Program", name) for name in sorted(filter(None, names))]


def get_program_overview(customer: str, program) -> dict:
	balance = get_loyalty_details(customer, program.name, company=program.company)
	points = cint(balance.get("loyalty_points"))

	return {
		"loyalty_program": program.name,
		"company": program.company,
		"currency": frappe.get_cached_value("Company", program.company, "default_currency"),
		"points": points,
		"value": flt(points * flt(program.conversion_factor)),
		"expiry_schedule": get_expiry_schedule(customer, program),
		**get_tier_progress(customer, program),
	}


def get_tier_progress(customer: str, program) -> dict:
	if not program.collection_rules:
		return {}

	spent = get_loyalty_details(customer, program.name, company=program.company, include_expired_entry=True)
	total_spent = flt(spent.get("total_spent"))
	progress = {"tier": get_tier(program.collection_rules, total_spent).tier_name}

	higher = sorted(
		(rule for rule in program.collection_rules if flt(rule.min_spent) > total_spent),
		key=lambda rule: flt(rule.min_spent),
	)
	if higher:
		progress.update(
			next_tier=higher[0].tier_name, amount_to_next_tier=flt(higher[0].min_spent) - total_spent
		)

	return progress


def get_expiry_schedule(customer: str, program) -> list[dict]:
	schedule = {}
	for lot in get_unused_lots(
		from_date=today(), customer=customer, loyalty_program=program.name, company=program.company
	):
		if getdate(lot.expiry_date) != getdate(NO_EXPIRY_DATE):
			schedule[lot.expiry_date] = schedule.get(lot.expiry_date, 0) + cint(lot.points_left)

	return [{"expiry_date": date, "points": points} for date, points in sorted(schedule.items())]
