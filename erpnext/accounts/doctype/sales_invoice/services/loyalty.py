# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Loyalty program helpers for Sales Invoice."""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
	cancel_expiry_entries,
	get_expiry_date,
	get_live_entries,
	get_open_lots,
	get_redemption_details,
	make_entry,
	make_reverse_loyalty_point_entries,
	settle_points_debt,
	split_over_lots,
	validate_lots_not_used,
)
from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
	get_amount_payable_by_points,
	get_loyalty_amount,
	get_loyalty_program,
	get_loyalty_program_details_with_points,
	get_points_left_in_orders,
	get_whole_points,
	is_loyalty_program_enabled,
	set_customer_tier,
)
from erpnext.accounts.services.payment_schedule import PaymentScheduleService
from erpnext.accounts.utils import get_currency_precision


class LoyaltyService:
	def __init__(self, doc):
		self.doc = doc

	def earns_points(self) -> bool:
		doc = self.doc
		return bool(
			doc.loyalty_program
			and not cint(doc.is_return)
			and not cint(doc.get("dont_create_loyalty_points"))
			# points of an earlier system come in with a Loyalty Point Adjustment
			and doc.get("is_opening") != "Yes"
			and is_loyalty_program_enabled()
		)

	def make_loyalty_point_entry(self) -> None:
		doc = self.doc
		spend = get_spend(doc)
		lp_details = get_earning_program(
			doc.customer, doc.company, doc.loyalty_program, doc.posting_date, spend
		)
		if lp_details:
			collection_factor = lp_details.collection_factor or 1.0
			points_earned = get_whole_points(spend, collection_factor)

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
					"purchase_amount": spend,
					"amount": flt(points_earned * lp_details.conversion_factor),
					"earn_rate": collection_factor,
					"expiry_date": get_expiry_date(doc.posting_date, lp_details.expiry_duration),
					"posting_date": doc.posting_date,
				}
			)
			settle_points_debt(doc.customer, lp_details.loyalty_program, doc.company)
			set_customer_tier(doc.customer, doc.loyalty_program, doc.company)

	def set_loyalty_program(self) -> None:
		"""The customer has no company, so the invoice is the first point where the auto opt-in program can be picked."""
		doc = self.doc
		if doc.get("is_opening") == "Yes" or not is_loyalty_program_enabled():
			return

		programs = get_loyalty_programs(doc.customer, company=doc.company)
		if len(programs) != 1:
			return

		doc.loyalty_program = programs[0]
		if not frappe.db.get_value("Customer", doc.customer, "loyalty_program"):
			frappe.db.set_value("Customer", doc.customer, "loyalty_program", programs[0])

	def reverse_loyalty_point_entries(self) -> None:
		doc = self.doc
		if doc.is_return:
			self._validate_restored_points_not_spent()

		validate_lots_not_used(doc.doctype, doc.name)

		if make_reverse_loyalty_point_entries(doc.doctype, doc.name):
			set_customer_tier(doc.customer, doc.loyalty_program, doc.company)

	def delete_loyalty_point_entry(self) -> None:
		# the old name, kept for apps that call it; rows are reversed now, not deleted
		self.reverse_loyalty_point_entries()

	def set_points_of_orders(self) -> None:
		"""Redeem the points that the Shopping Cart orders of the invoice still hold."""
		doc = self.doc
		orders = {row.sales_order for row in doc.items if row.get("sales_order")}
		points = get_points_left_in_orders(orders, include_drafts=True, exclude_invoice=doc.name)
		if not points:
			return

		loyalty_program = get_loyalty_program(doc)
		conversion_factor = frappe.get_cached_value("Loyalty Program", loyalty_program, "conversion_factor")
		points = min(points, get_whole_points(get_amount_payable_by_points(doc), conversion_factor))
		if points > 0:
			doc.redeem_loyalty_points = 1
			doc.loyalty_points = points
			# advances are allocated next, and they cover only what the points do not
			doc.loyalty_amount = get_loyalty_amount(loyalty_program, points)

	def is_return_of_invoice(self) -> bool:
		return bool(self.doc.is_return and self.doc.return_against)

	def set_return_points(self) -> None:
		doc = self.doc
		# not the customer's program of today: the return reverses what the sale did
		doc.loyalty_program = frappe.db.get_value(doc.doctype, doc.return_against, "loyalty_program")
		redeemed = self._get_redeemed_points()
		if not redeemed and not doc.redeem_loyalty_points:
			return

		original = frappe.db.get_value(
			doc.doctype,
			doc.return_against,
			["loyalty_redemption_account", "loyalty_redemption_cost_center"],
			as_dict=True,
		)
		points = self._get_points_to_reverse(redeemed, "Redeem Reversal") if redeemed else 0

		doc.redeem_loyalty_points = cint(bool(points))
		doc.loyalty_points = -points
		doc.loyalty_amount = (
			flt(-points * self._get_redeem_rate(redeemed), doc.precision("loyalty_amount")) if points else 0
		)
		doc.loyalty_redemption_account = original.loyalty_redemption_account
		doc.loyalty_redemption_cost_center = original.loyalty_redemption_cost_center
		# the money to refund is the total less the points given back
		doc.calculate_taxes_and_totals()
		PaymentScheduleService(doc).set_payment_schedule()

	def get_points_a_return_reverses(self) -> tuple | None:
		"""Return (points taken back, points restored, amount of the restored points) for a draft return."""
		earned = self._get_original_points("Earn")
		redeemed = self._get_redeemed_points()
		if not (earned or redeemed):
			return

		taken_back = self._get_points_to_reverse(earned, "Earn Reversal")
		restored = self._get_points_to_reverse(redeemed, "Redeem Reversal") if redeemed else 0
		amount = flt(restored * self._get_redeem_rate(redeemed), 2) if restored else 0
		return taken_back, restored if self._get_original_points("Redeem") else 0, amount

	def get_reversed_points(self) -> tuple | None:
		"""Return the same figures as above from the rows of a submitted return."""
		rows = self._get_rows_of_returns([self.doc])
		if not rows:
			return

		taken_back = -sum(row.loyalty_points for row in rows if row.entry_type == "Earn Reversal")
		restored = sum(row.loyalty_points for row in rows if row.entry_type == "Redeem Reversal")
		return taken_back, restored, abs(flt(self.doc.loyalty_amount))

	def make_return_entries(self) -> None:
		original_rows = get_live_entries(self.doc.doctype, self.doc.return_against)
		if not original_rows:
			return

		# the return takes back and restores points of these lots, also of an expired one
		cancel_expiry_entries(
			[row.redeem_against or row.name for row in original_rows if row.entry_type != "Expiry"]
		)
		self._make_earn_reversal(original_rows)
		self._make_redeem_reversals(original_rows)
		sale = original_rows[0]
		settle_points_debt(sale.customer, sale.loyalty_program, sale.company)
		set_customer_tier(sale.customer, sale.loyalty_program, sale.company)

	def _make_earn_reversal(self, original_rows: list) -> None:
		doc = self.doc
		earned = next((row for row in original_rows if row.entry_type == "Earn"), None)
		if not earned:
			return

		points = self._get_points_to_reverse(earned.loyalty_points, "Earn Reversal")
		rate = flt(earned.amount) / earned.loyalty_points if earned.loyalty_points else 0
		spend = get_spend(doc)
		for lot, expiry_date, share in self._split_over_lots(earned, points):
			self._make_return_entry(
				earned,
				entry_type="Earn Reversal",
				redeem_against=lot,
				expiry_date=expiry_date,
				loyalty_points=-share,
				purchase_amount=spend,
				amount=flt(-share * rate),
			)
			# the money returned lowers the tier spend once, whatever the number of rows
			spend = 0

	def _split_over_lots(self, earned: dict, points: int) -> list[tuple]:
		redeemed = get_redemption_details(earned.customer, earned.loyalty_program, earned.company)
		# the lot of the returned invoice goes first, also when expired: those points are already gone
		own_points = min(points, max(cint(earned.loyalty_points + flt(redeemed.get(earned.name))), 0))
		parts = [(earned.name, earned.expiry_date, own_points)] if own_points else []
		parts += split_over_lots(
			earned.customer,
			earned.loyalty_program,
			earned.company,
			points - own_points,
			self.doc.posting_date,
			exclude=earned.name,
		)

		# a row is needed even for 0 points, to record the money returned
		return parts or [(earned.name, earned.expiry_date, 0)]

	def _make_redeem_reversals(self, original_rows: list) -> None:
		doc = self.doc
		points = -cint(doc.loyalty_points) if doc.redeem_loyalty_points else 0
		if points <= 0:
			return

		rate = flt(doc.loyalty_amount) / doc.loyalty_points
		restored = self._get_points_restored_by_lot()
		redemptions = [row for row in original_rows if row.entry_type == "Redeem"]
		# give back the points with the most time left first
		for row in sorted(redemptions, key=lambda d: getdate(d.expiry_date), reverse=True):
			share = min(points, -row.loyalty_points - restored.get(row.redeem_against, 0))
			if share <= 0:
				continue

			lot, expiry_date = row.redeem_against, row.expiry_date
			if getdate(expiry_date) < getdate(doc.posting_date):
				# the refund leaves out the points part, so points of an expired lot come back as a new lot
				lot, expiry_date = None, self._get_new_expiry_date(row.loyalty_program)

			self._make_return_entry(
				row,
				entry_type="Redeem Reversal",
				redeem_against=lot,
				expiry_date=expiry_date,
				loyalty_points=share,
				amount=flt(share * rate),
			)
			points -= share

	def _get_new_expiry_date(self, loyalty_program: str):
		expiry_duration = frappe.db.get_value("Loyalty Program", loyalty_program, "expiry_duration")
		return get_expiry_date(self.doc.posting_date, expiry_duration)

	def _make_return_entry(self, original_row: dict, **values) -> None:
		doc = self.doc
		make_entry(
			{
				"company": original_row.company,
				"customer": original_row.customer,
				"loyalty_program": original_row.loyalty_program,
				"loyalty_program_tier": original_row.loyalty_program_tier,
				"earn_rate": original_row.earn_rate,
				"expiry_date": original_row.expiry_date,
				"voucher_type": doc.doctype,
				"voucher_no": doc.name,
				"posting_date": doc.posting_date,
				**values,
			}
		)

	def _get_points_to_reverse(self, points: int, entry_type: str) -> int:
		"""Measure the share over all returns, so that rounding cannot leave a point behind."""
		doc = self.doc
		returns = self._get_other_returns()
		rows = self._get_rows_of_returns(returns)
		with_rows = {row.voucher_no for row in rows}

		# a return without rows of its own is already counted in the rows of the original
		total = flt(frappe.db.get_value(doc.doctype, doc.return_against, "grand_total")) + sum(
			flt(d.grand_total) for d in returns if d.name not in with_rows
		)
		if total <= 0:
			return 0

		returned = abs(flt(doc.grand_total)) + sum(
			abs(flt(d.grand_total)) for d in returns if d.name in with_rows
		)
		if entry_type == "Redeem Reversal":
			reversed_points = sum(-cint(d.loyalty_points) for d in returns)
		else:
			reversed_points = abs(sum(row.loyalty_points for row in rows if row.entry_type == entry_type))
		return max(cint(flt(points * min(returned / total, 1), 0)) - reversed_points, 0)

	def _get_points_restored_by_lot(self) -> dict[str, int]:
		restored = {}
		for row in self._get_rows_of_returns(self._get_other_returns()):
			if row.entry_type == "Redeem Reversal":
				restored[row.redeem_against] = restored.get(row.redeem_against, 0) + row.loyalty_points

		return restored

	def _get_other_returns(self) -> list:
		doc = self.doc
		filters = {"return_against": doc.return_against, "is_return": 1, "docstatus": 1}
		if doc.name:
			filters["name"] = ("!=", doc.name)

		return frappe.get_all(doc.doctype, filters=filters, fields=["name", "grand_total", "loyalty_points"])

	def _get_rows_of_returns(self, returns: list) -> list:
		if not returns:
			return []

		return frappe.get_all(
			"Loyalty Point Entry",
			filters={
				"voucher_type": self.doc.doctype,
				"voucher_no": ("in", [d.name for d in returns]),
				"is_cancelled": 0,
			},
			fields=["voucher_no", "entry_type", "redeem_against", "loyalty_points"],
		)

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

	def _get_redeemed_points(self) -> int:
		redeemed = -self._get_original_points("Redeem")
		if redeemed:
			return redeemed

		# before the ledger kept its rows, a return deleted the Redeem rows and gave the points back
		original = frappe.db.get_value(
			self.doc.doctype,
			self.doc.return_against,
			["redeem_loyalty_points", "loyalty_points"],
			as_dict=True,
		)
		return cint(original.loyalty_points) if original.redeem_loyalty_points else 0

	def _get_redeem_rate(self, redeemed: int) -> float:
		original = frappe.db.get_value(
			self.doc.doctype, self.doc.return_against, ["loyalty_points", "loyalty_amount"], as_dict=True
		)
		# old invoices can have Redeem rows but no points on the invoice
		points = original.loyalty_points or redeemed
		return flt(original.loyalty_amount) / points if points else 0

	def _validate_restored_points_not_spent(self) -> None:
		doc = self.doc
		restored = frappe.get_all(
			"Loyalty Point Entry",
			filters={
				"voucher_type": doc.doctype,
				"voucher_no": doc.name,
				"entry_type": "Redeem Reversal",
				# points that came back as a new lot are checked by validate_lots_not_used
				"redeem_against": ("is", "set"),
				"is_cancelled": 0,
			},
			fields=["redeem_against", "loyalty_points"],
		)
		for row in restored:
			lot_points = frappe.db.get_value(
				"Loyalty Point Entry", {"name": row.redeem_against, "is_cancelled": 0}, "loyalty_points"
			)
			used = frappe.get_all(
				"Loyalty Point Entry",
				filters={
					"redeem_against": row.redeem_against,
					"entry_type": ("!=", "Expiry"),
					"is_cancelled": 0,
				},
				pluck="loyalty_points",
			)
			if cint(lot_points) + sum(used) < row.loyalty_points:
				frappe.throw(
					_(
						"{0} {1} cannot be cancelled since the Loyalty Points it gave back have been redeemed again."
					).format(_(doc.doctype), doc.name)
				)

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


def get_spend(doc) -> float:
	"""Return the total in company currency, less the part paid with points."""
	redeemed_amount = flt(doc.loyalty_amount) if cint(doc.redeem_loyalty_points) else 0
	return flt(flt(doc.base_grand_total) - redeemed_amount, get_currency_precision())


def get_earning_program(customer, company, loyalty_program, posting_date, amount):
	"""Return the program details, with the tier that this amount reaches, if a sale on this date earns points."""
	lp_details = get_loyalty_program_details_with_points(
		customer,
		company=company,
		current_transaction_amount=amount,
		loyalty_program=loyalty_program,
		expiry_date=posting_date,
		include_expired_entry=True,
	)
	if (
		lp_details
		# points of another company's program can never be redeemed
		and lp_details.company == company
		and getdate(lp_details.from_date) <= getdate(posting_date)
		and (not lp_details.to_date or getdate(lp_details.to_date) >= getdate(posting_date))
	):
		return lp_details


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
