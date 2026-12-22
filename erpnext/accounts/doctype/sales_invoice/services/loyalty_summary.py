# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, today

from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
	NO_EXPIRY_DATE,
	get_unused_lots,
)
from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
	get_amount_payable_by_points,
	get_loyalty_details,
	get_loyalty_program_details_with_points,
	get_points_held_by_orders,
	get_whole_points,
	is_loyalty_program_enabled,
)
from erpnext.accounts.doctype.sales_invoice.services.loyalty import (
	LoyaltyService,
	get_earning_program,
	get_loyalty_programs,
	get_spend,
)


@frappe.whitelist()
def get_loyalty_summary(doc: str | dict) -> dict:
	"""Return the points to show on a draft sale, or on a draft or submitted return."""
	doc = frappe._dict(frappe.parse_json(doc))
	if doc.doctype not in ("Sales Invoice", "POS Invoice"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	frappe.has_permission(doc.doctype, "read", throw=True)
	if not doc.customer:
		return {}

	frappe.has_permission("Customer", doc=doc.customer, throw=True)
	if cint(doc.is_return):
		return get_return_summary(doc)

	return {} if cint(doc.docstatus) else get_sale_summary(doc)


def get_return_summary(doc) -> dict:
	if not doc.return_against or cint(doc.docstatus) == 2:
		return {}

	frappe.has_permission(doc.doctype, "read", doc=doc.return_against, throw=True)
	service = LoyaltyService(doc)
	if cint(doc.docstatus):
		points = service.get_reversed_points()
	else:
		points = service.get_points_a_return_reverses()

	if not points:
		return {}

	taken_back, restored, restored_amount = points
	# the refund is in the currency of the invoice, points are valued in company currency
	restored_amount = flt(restored_amount) / flt(doc.conversion_rate or 1)
	return {
		"taken_back": taken_back,
		"restored": restored,
		"refund": abs(flt(doc.rounded_total or doc.grand_total)) - restored_amount,
	}


def get_loyalty_print_details(doc) -> dict | None:
	"""Return the points of a submitted sale or return, for its print."""
	if doc.docstatus != 1:
		return

	rows = frappe.get_all(
		"Loyalty Point Entry",
		filters={"voucher_type": doc.doctype, "voucher_no": doc.name, "is_cancelled": 0},
		fields=["entry_type", "loyalty_program", "loyalty_points"],
	)
	if not rows:
		return

	points = {}
	for row in rows:
		points[row.entry_type] = points.get(row.entry_type, 0) + row.loyalty_points

	program = rows[0].loyalty_program
	balance = get_loyalty_details(doc.customer, program, company=doc.company)
	lots = get_unused_lots(
		from_date=today(), customer=doc.customer, loyalty_program=program, company=doc.company
	)
	expiring = get_next_expiry(lots, cint(balance.get("loyalty_points")))

	if doc.is_return:
		lines = [
			(_("Points Taken Back"), -points.get("Earn Reversal", 0)),
			(_("Points Restored"), points.get("Redeem Reversal", 0)),
		]
	else:
		lines = [
			(_("Points Earned"), points.get("Earn", 0)),
			(_("Points Redeemed"), -points.get("Redeem", 0)),
		]

	return {
		"lines": [*lines, (_("Points Balance"), cint(balance.get("loyalty_points")))],
		"expiry_date": expiring.get("expiry_date"),
	}


def get_sale_summary(doc) -> dict:
	program = doc.loyalty_program or get_only_program(doc.customer, doc.company)
	if not (program and is_loyalty_program_enabled()):
		return {}

	program = frappe.get_cached_doc("Loyalty Program", program)
	if program.company != doc.company:
		return {}

	posting_date = doc.posting_date or today()
	lots = get_unused_lots(
		from_date=posting_date,
		posted_until=posting_date,
		customer=doc.customer,
		loyalty_program=program.name,
		company=doc.company,
	)
	balance = get_loyalty_details(doc.customer, program.name, posting_date, doc.company)
	# the same limit as get_redeemable_points, read without locks
	points = cint(max(min(flt(balance.get("loyalty_points")), sum(lot.points_left for lot in lots)), 0))
	max_points = get_max_points(doc, points, flt(program.conversion_factor))
	tier = get_loyalty_program_details_with_points(
		doc.customer, program.name, company=doc.company, include_expired_entry=True
	).tier_name

	return {
		"points": points,
		"value": flt(points * flt(program.conversion_factor)),
		"tier": tier,
		"max_points": max_points,
		"max_amount": flt(max_points * flt(program.conversion_factor)),
		"conversion_factor": program.conversion_factor,
		"points_to_earn": get_points_to_earn(doc, program.name, posting_date),
		**get_next_expiry(lots, points),
	}


def get_only_program(customer: str, company: str) -> str | None:
	programs = get_loyalty_programs(customer, company=company)
	return programs[0] if len(programs) == 1 else None


def get_next_expiry(lots: list, points: int) -> dict:
	expiring = [lot for lot in lots if getdate(lot.expiry_date) != getdate(NO_EXPIRY_DATE)]
	if not (expiring and points):
		return {}

	expiry_date = expiring[0].expiry_date
	expiring_points = sum(lot.points_left for lot in expiring if lot.expiry_date == expiry_date)
	return {"expiry_date": expiry_date, "expiring_points": min(cint(expiring_points), points)}


def get_max_points(doc, points: int, conversion_factor: float) -> int:
	if conversion_factor <= 0:
		return 0

	own_orders = {row.get("sales_order") for row in doc.get("items") or [] if row.get("sales_order")}
	free_points = points - get_points_held_by_orders(doc.customer, doc.company, own_orders)
	payable = get_amount_payable_by_points(doc)
	return max(min(free_points, get_whole_points(payable, conversion_factor)), 0)


def get_points_to_earn(doc, loyalty_program: str, posting_date) -> int:
	# a new sale gets its program only when it is saved
	if not LoyaltyService(frappe._dict(doc, loyalty_program=loyalty_program)).earns_points():
		return 0

	spend = get_spend(doc)
	lp_details = get_earning_program(doc.customer, doc.company, loyalty_program, posting_date, spend)
	if not lp_details:
		return 0

	return max(get_whole_points(spend, lp_details.collection_factor or 1.0), 0)
