# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Loyalty program helpers for Sales Invoice."""

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate

from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
	get_open_lots,
	make_entry,
	make_reverse_loyalty_point_entries,
)
from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
	get_loyalty_program_details_with_points,
	is_loyalty_program_enabled,
)

NO_EXPIRY_DATE = "9999-12-31"


class LoyaltyService:
	def __init__(self, doc):
		self.doc = doc

	def make_loyalty_point_entry(self) -> None:
		doc = self.doc
		returned_amount = self._get_returned_amount()
		current_amount = flt(doc.grand_total) - cint(doc.loyalty_amount)
		eligible_amount = current_amount - returned_amount
		lp_details = get_loyalty_program_details_with_points(
			doc.customer,
			company=doc.company,
			current_transaction_amount=current_amount,
			loyalty_program=doc.loyalty_program,
			expiry_date=doc.posting_date,
			include_expired_entry=True,
		)
		if (
			lp_details
			# points of another company's program can never be redeemed
			and lp_details.company == doc.company
			and getdate(lp_details.from_date) <= getdate(doc.posting_date)
			and (not lp_details.to_date or getdate(lp_details.to_date) >= getdate(doc.posting_date))
		):
			collection_factor = lp_details.collection_factor if lp_details.collection_factor else 1.0
			points_earned = cint(eligible_amount / collection_factor)

			make_entry(
				{
					"company": doc.company,
					"loyalty_program": lp_details.loyalty_program,
					"loyalty_program_tier": lp_details.tier_name,
					"customer": doc.customer,
					"entry_type": "Earn",
					"voucher_type": doc.doctype,
					"voucher_no": doc.name,
					"loyalty_points": points_earned,
					"purchase_amount": eligible_amount,
					"amount": flt(points_earned * lp_details.conversion_factor),
					"earn_rate": collection_factor,
					"expiry_date": add_days(doc.posting_date, lp_details.expiry_duration)
					if lp_details.expiry_duration
					else NO_EXPIRY_DATE,
					"posting_date": doc.posting_date,
				}
			)
			self._set_loyalty_program_tier()

	def set_loyalty_program(self) -> None:
		"""The customer has no company, so the invoice is the first point where the auto opt-in program can be picked."""
		if not is_loyalty_program_enabled():
			return

		doc = self.doc
		programs = get_loyalty_programs(doc.customer, company=doc.company)
		if len(programs) != 1:
			return

		doc.loyalty_program = programs[0]
		if not frappe.db.get_value("Customer", doc.customer, "loyalty_program"):
			frappe.db.set_value("Customer", doc.customer, "loyalty_program", programs[0])

	def reverse_loyalty_point_entries(self) -> None:
		doc = self.doc
		earned_entries = frappe.get_all(
			"Loyalty Point Entry",
			filters={
				"voucher_type": doc.doctype,
				"voucher_no": doc.name,
				"loyalty_points": (">", 0),
				"is_cancelled": 0,
			},
			pluck="name",
		)

		if earned_entries:
			redeemed_by = frappe.get_all(
				"Loyalty Point Entry",
				filters={"redeem_against": ("in", earned_entries), "is_cancelled": 0},
				pluck="voucher_no",
			)
			if redeemed_by:
				frappe.throw(
					_(
						"{0} cannot be cancelled since the Loyalty Points earned has been redeemed. "
						"First cancel the {1} No {2}"
					).format(doc.doctype, doc.doctype, ", ".join(redeemed_by))
				)

		if make_reverse_loyalty_point_entries(doc.doctype, doc.name):
			self._set_loyalty_program_tier()

	def is_return_of_invoice(self) -> bool:
		return bool(self.doc.is_return and self.doc.return_against)

	def set_return_points(self) -> None:
		doc = self.doc
		redeemed = self._get_original_points("Redeem")
		if not redeemed and not doc.redeem_loyalty_points:
			return

		original = frappe.db.get_value(
			doc.doctype,
			doc.return_against,
			[
				"grand_total",
				"loyalty_points",
				"loyalty_amount",
				"loyalty_redemption_account",
				"loyalty_redemption_cost_center",
			],
			as_dict=True,
		)
		returned_share = min(abs(flt(doc.grand_total)) / flt(original.grand_total), 1) if redeemed else 0
		points = cint(flt(-redeemed * returned_share, 0))

		doc.redeem_loyalty_points = cint(bool(points))
		doc.loyalty_points = -points
		doc.loyalty_amount = (
			flt(-points * original.loyalty_amount / original.loyalty_points, doc.precision("loyalty_amount"))
			if points
			else 0
		)
		doc.loyalty_redemption_account = original.loyalty_redemption_account
		doc.loyalty_redemption_cost_center = original.loyalty_redemption_cost_center
		# the money to refund is the total less the points given back
		doc.calculate_taxes_and_totals()

	def _get_original_points(self, entry_type: str) -> int:
		rows = frappe.get_all(
			"Loyalty Point Entry",
			filters={
				"voucher_type": self.doc.doctype,
				"voucher_no": self.doc.return_against,
				"entry_type": entry_type,
				"is_cancelled": 0,
			},
			pluck="loyalty_points",
		)
		return sum(rows)

	def apply_loyalty_points(self) -> None:
		doc = self.doc
		lots = get_open_lots(doc.customer, doc.loyalty_program, doc.company, doc.posting_date)
		conversion_factor = flt(
			frappe.get_cached_value("Loyalty Program", doc.loyalty_program, "conversion_factor")
		)

		points_to_redeem = doc.loyalty_points
		for lot in lots:
			if (lot.voucher_type, lot.voucher_no) == (doc.doctype, doc.name):
				continue

			redeemed_points = min(lot.available_points, points_to_redeem)
			make_entry(
				{
					"company": doc.company,
					"loyalty_program": doc.loyalty_program,
					"loyalty_program_tier": lot.loyalty_program_tier,
					"customer": doc.customer,
					"entry_type": "Redeem",
					"voucher_type": doc.doctype,
					"voucher_no": doc.name,
					"redeem_against": lot.name,
					"loyalty_points": -1 * redeemed_points,
					# a redemption is not spend, so it must not move the customer's tier
					"purchase_amount": 0,
					"amount": flt(-1 * redeemed_points * conversion_factor),
					"expiry_date": lot.expiry_date,
					"posting_date": doc.posting_date,
				}
			)
			points_to_redeem -= redeemed_points
			if points_to_redeem < 1:
				break

		if points_to_redeem >= 1:
			frappe.throw(_("You don't have enough Loyalty Points to redeem"))

	def _set_loyalty_program_tier(self) -> None:
		doc = self.doc
		lp_details = get_loyalty_program_details_with_points(
			doc.customer,
			company=doc.company,
			loyalty_program=doc.loyalty_program,
			include_expired_entry=True,
		)
		customer = frappe.get_doc("Customer", doc.customer)
		customer.db_set("loyalty_program_tier", lp_details.tier_name)

	def _get_returned_amount(self) -> float:
		from frappe.query_builder.functions import Sum

		doc = frappe.qb.DocType(self.doc.doctype)
		returned_amount = (
			frappe.qb.from_(doc)
			.select(Sum(doc.grand_total))
			.where((doc.docstatus == 1) & (doc.is_return == 1) & (doc.return_against == self.doc.name))
		).run()

		return abs(returned_amount[0][0]) if returned_amount[0][0] else 0


def get_loyalty_programs(customer: str, company: str | None = None) -> list:
	"""Return applicable loyalty programs for the customer."""
	from erpnext.selling.doctype.customer.customer import get_loyalty_programs as _get

	customer_doc = frappe.get_doc("Customer", customer)
	if customer_doc.loyalty_program:
		return [customer_doc.loyalty_program]

	lp_details = _get(customer_doc, company=company)

	return lp_details


@frappe.whitelist(methods=["POST"])
def set_loyalty_program(customer: str, loyalty_program: str) -> None:
	if frappe.has_permission("Customer", "write", customer):
		customer_doc = frappe.get_doc("Customer", customer)
		customer_doc.loyalty_program = loyalty_program
		customer_doc.save()
