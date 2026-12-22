# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from datetime import date

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import Sum
from frappe.utils import cint, flt, fmt_money, get_link_to_form, getdate, today

from erpnext import get_company_currency
from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import get_open_lots
from erpnext.accounts.utils import get_currency_precision


class LoyaltyProgram(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.loyalty_program_collection.loyalty_program_collection import (
			LoyaltyProgramCollection,
		)

		auto_opt_in: DF.Check
		collection_rules: DF.Table[LoyaltyProgramCollection]
		company: DF.Link
		conversion_factor: DF.Float
		cost_center: DF.Link | None
		customer_group: DF.Link | None
		customer_territory: DF.Link | None
		expense_account: DF.Link | None
		expiry_duration: DF.Int
		from_date: DF.Date
		loyalty_program_name: DF.Data
		loyalty_program_type: DF.Literal["Single Tier Program", "Multiple Tier Program"]
		to_date: DF.Date | None
	# end: auto-generated types

	def onload(self):
		self.set_onload("is_loyalty_program_enabled", is_loyalty_program_enabled())

	def validate(self):
		self.validate_company_change()
		self.validate_redemption_accounts()
		self.validate_dates()
		self.validate_program_type()
		self.validate_factors()
		self.validate_lowest_tier()

	def on_update(self):
		self.update_customer_tiers()

	def update_customer_tiers(self):
		if not self.collection_rules:
			return

		customers = frappe.get_all(
			"Customer", filters={"loyalty_program": self.name}, fields=["name", "loyalty_program_tier"]
		)
		if not customers:
			return

		total_spent = get_total_spent_by_customer(self.name, self.company)
		outdated = {}
		for customer in customers:
			tier = get_tier(self.collection_rules, flt(total_spent.get(customer.name))).tier_name
			if customer.loyalty_program_tier != tier:
				outdated.setdefault(tier, []).append(customer.name)

		for tier, names in outdated.items():
			frappe.db.set_value("Customer", {"name": ["in", names]}, "loyalty_program_tier", tier)

	def validate_company_change(self):
		if self.is_new() or not self.has_value_changed("company"):
			return

		if frappe.db.exists("Loyalty Point Entry", {"loyalty_program": self.name}):
			frappe.throw(
				_("Company cannot be changed because customers already have points in this Loyalty Program.")
			)

	def validate_redemption_accounts(self):
		if self.expense_account and (self.has_value_changed("expense_account") or self.is_new()):
			account = frappe.get_cached_value(
				"Account", self.expense_account, ["company", "is_group", "root_type"], as_dict=True
			)
			if account.company != self.company or account.is_group or account.root_type != "Expense":
				frappe.throw(
					_("Expense Account {0} must be an expense ledger of Company {1}.").format(
						frappe.bold(self.expense_account), frappe.bold(self.company)
					)
				)

		if self.cost_center and (self.has_value_changed("cost_center") or self.is_new()):
			cost_center = frappe.get_cached_value(
				"Cost Center", self.cost_center, ["company", "is_group"], as_dict=True
			)
			if cost_center.company != self.company or cost_center.is_group:
				frappe.throw(
					_("Cost Center {0} must be a non-group cost center of Company {1}.").format(
						frappe.bold(self.cost_center), frappe.bold(self.company)
					)
				)

	def validate_dates(self):
		if self.to_date and getdate(self.to_date) < getdate(self.from_date):
			frappe.throw(_("To Date cannot be before From Date."))

		if self.expiry_duration and self.expiry_duration < 0:
			frappe.throw(_("Expiry Duration cannot be negative. Set it to 0 for points that never expire."))

	def validate_program_type(self):
		if self.loyalty_program_type == "Single Tier Program" and len(self.collection_rules) > 1:
			frappe.throw(_("Please select the Multiple Tier Program type for more than one collection rule."))

	def validate_factors(self):
		# 0 is allowed: points that only count towards a tier have no money value
		if flt(self.conversion_factor) < 0:
			frappe.throw(_("Conversion Factor cannot be negative."))

		for rule in self.collection_rules:
			if flt(rule.collection_factor) <= 0:
				frappe.throw(
					_("Row #{0}: Collection Factor for tier {1} must be greater than 0.").format(
						rule.idx, frappe.bold(rule.tier_name)
					)
				)

	def validate_lowest_tier(self):
		tiers = sorted(self.collection_rules, key=lambda x: flt(x.min_spent))
		if tiers and flt(tiers[0].min_spent) != 0:
			frappe.throw(
				_(
					"The lowest tier must have a minimum spent amount of 0. Customers need to be part of a tier as soon as they are enrolled in the program."
				)
			)


def is_loyalty_program_enabled() -> bool:
	return bool(cint(frappe.db.get_single_value("Accounts Settings", "enable_loyalty_point_program")))


def get_loyalty_details(
	customer, loyalty_program, expiry_date=None, company=None, include_expired_entry=False
):
	if not expiry_date:
		expiry_date = today()

	LoyaltyPointEntry = frappe.qb.DocType("Loyalty Point Entry")

	query = (
		frappe.qb.from_(LoyaltyPointEntry)
		.select(
			Sum(LoyaltyPointEntry.loyalty_points).as_("loyalty_points"),
			Sum(LoyaltyPointEntry.purchase_amount).as_("total_spent"),
		)
		.where(
			(LoyaltyPointEntry.customer == customer)
			& (LoyaltyPointEntry.loyalty_program == loyalty_program)
			& (LoyaltyPointEntry.posting_date <= expiry_date)
			& (LoyaltyPointEntry.is_cancelled == 0)
		)
		.groupby(LoyaltyPointEntry.customer)
	)

	if company:
		query = query.where(LoyaltyPointEntry.company == company)

	if not include_expired_entry:
		query = query.where(LoyaltyPointEntry.expiry_date >= expiry_date)

	loyalty_point_details = query.run(as_dict=True)

	if loyalty_point_details:
		return loyalty_point_details[0]
	else:
		return {"loyalty_points": 0, "total_spent": 0}


@frappe.whitelist()
def get_loyalty_program_details_with_points(
	customer: str,
	loyalty_program: str | None = None,
	expiry_date: str | date | None = None,
	company: str | None = None,
	silent: bool = False,
	include_expired_entry: bool = False,
	current_transaction_amount: int | float = 0,
):
	frappe.has_permission("Customer", doc=customer, throw=True)

	lp_details = get_loyalty_program_details(customer, loyalty_program, company=company, silent=silent)
	loyalty_program = frappe.get_doc("Loyalty Program", loyalty_program)
	loyalty_details = get_loyalty_details(
		customer, loyalty_program.name, expiry_date, company, include_expired_entry
	)
	lp_details.update(loyalty_details)

	if loyalty_program.collection_rules:
		total_spent = flt(lp_details.total_spent) + current_transaction_amount
		rule = get_tier(loyalty_program.collection_rules, total_spent)
		lp_details.tier_name = rule.tier_name
		lp_details.collection_factor = rule.collection_factor

	return lp_details


def get_tier(collection_rules: list, total_spent: float):
	rules = sorted(collection_rules, key=lambda rule: rule.min_spent)
	# the lowest tier holds every customer, also one with a negative spend after returns
	return next((rule for rule in reversed(rules[1:]) if total_spent >= rule.min_spent), rules[0])


def set_customer_tier(customer: str, loyalty_program: str, company: str) -> None:
	# points can also change in a program that the customer has left
	if frappe.db.get_value("Customer", customer, "loyalty_program") != loyalty_program:
		return

	lp_details = get_loyalty_program_details_with_points(
		customer, company=company, loyalty_program=loyalty_program, include_expired_entry=True
	)
	frappe.db.set_value("Customer", customer, "loyalty_program_tier", lp_details.tier_name)


def get_total_spent_by_customer(loyalty_program: str, company: str) -> dict:
	entry = frappe.qb.DocType("Loyalty Point Entry")
	return dict(
		frappe.qb.from_(entry)
		.select(entry.customer, Sum(entry.purchase_amount))
		.where(
			(entry.loyalty_program == loyalty_program)
			& (entry.company == company)
			& (entry.posting_date <= today())
			& (entry.is_cancelled == 0)
		)
		.groupby(entry.customer)
		.run()
	)


@frappe.whitelist()
def get_loyalty_program_details(
	customer: str,
	loyalty_program: str | None = None,
	expiry_date: str | date | None = None,
	company: str | None = None,
	silent: bool = False,
	include_expired_entry: bool = False,
):
	# Same guard as get_loyalty_program_details_with_points above: the customer is what the caller
	# is entitled to, not the programme. A check on Loyalty Program itself would be read-only to
	# System Manager and would deny every role that actually fills in the two calling forms.
	frappe.has_permission("Customer", doc=customer, throw=True)

	lp_details = frappe._dict()

	if not loyalty_program:
		loyalty_program = frappe.db.get_value("Customer", customer, "loyalty_program")

		if not loyalty_program and not silent:
			frappe.throw(_("Customer isn't enrolled in any Loyalty Program"))
		elif silent and not loyalty_program:
			return frappe._dict({"loyalty_programs": None})

	if not company:
		company = frappe.db.get_default("company") or frappe.get_all("Company")[0].name

	loyalty_program = frappe.get_doc("Loyalty Program", loyalty_program)
	lp_details.update({"loyalty_program": loyalty_program.name})
	lp_details.update(loyalty_program.as_dict())
	return lp_details


@frappe.whitelist(allow_website_user=True)
def get_redeemption_factor(loyalty_program: str | None = None, customer: str | None = None):
	if is_portal_user_of_customer(customer):
		# the webshop order page asks for the factor of the user's own customer
		loyalty_program = None
	else:
		validate_desk_access(customer)

	customer_loyalty_program = None
	if not loyalty_program:
		customer_loyalty_program = frappe.db.get_value("Customer", customer, "loyalty_program")
		loyalty_program = customer_loyalty_program
	if loyalty_program:
		return frappe.db.get_value("Loyalty Program", loyalty_program, "conversion_factor")
	else:
		frappe.throw(_("Customer isn't enrolled in any Loyalty Program"))


def is_portal_user_of_customer(customer: str | None) -> bool:
	from erpnext.controllers.website_list_for_contact import get_parents_for_user

	if not customer or "Customer" not in frappe.get_roles():
		return False

	return customer in get_parents_for_user("Customer")


def validate_desk_access(customer: str | None) -> None:
	# both desk call sites send only `loyalty_program`, so the calling form is the boundary
	if not (frappe.has_permission("Sales Invoice") or frappe.has_permission("POS Invoice")):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	if customer:
		frappe.has_permission("Customer", doc=customer, throw=True)


def validate_loyalty_points(ref_doc, points_to_redeem, ignore_permissions=False):
	if points_to_redeem and not is_loyalty_program_enabled():
		frappe.throw(
			_(
				"Loyalty Points cannot be redeemed because the Loyalty Point Program is disabled in {0}."
			).format(get_link_to_form("Accounts Settings", "Accounts Settings"))
		)

	# a Sales Order has no posting date
	posting_date = ref_doc.get("posting_date") or today()

	loyalty_program = get_loyalty_program(ref_doc)

	if points_to_redeem and not loyalty_program:
		frappe.throw(_("Customer {0} is not enrolled in a Loyalty Program").format(ref_doc.customer))

	if (
		loyalty_program
		and frappe.db.get_value("Loyalty Program", loyalty_program, ["company"]) != ref_doc.company
	):
		frappe.throw(_("The Loyalty Program isn't valid for the selected company"))

	if loyalty_program and points_to_redeem:
		if points_to_redeem < 0:
			frappe.throw(_("Loyalty Points to redeem must be greater than 0."))

		# a portal user has no read access on Customer; the caller has checked that the order is theirs
		if not ignore_permissions:
			frappe.has_permission("Customer", doc=ref_doc.customer, throw=True)

		program = frappe.get_cached_doc("Loyalty Program", loyalty_program)
		available_points = get_redeemable_points(
			ref_doc.customer, loyalty_program, ref_doc.company, posting_date
		)
		if points_to_redeem > available_points:
			frappe.throw(_("You don't have enough Loyalty Points to redeem"))

		# a Payment Request checks the other orders of a Sales Order itself
		if ref_doc.doctype != "Sales Order":
			own_orders = {row.sales_order for row in ref_doc.get("items") if row.get("sales_order")}
			validate_points_not_held_by_orders(ref_doc, points_to_redeem, available_points, own_orders)

		loyalty_amount = get_loyalty_amount(loyalty_program, points_to_redeem)
		if loyalty_amount <= 0:
			frappe.throw(
				_(
					"Points of Loyalty Program {0} cannot be redeemed because its Conversion Factor is 0."
				).format(frappe.bold(loyalty_program))
			)

		payable_amount = get_amount_payable_by_points(ref_doc)
		if loyalty_amount > payable_amount:
			frappe.throw(
				_("You can't redeem Loyalty Points worth more than {0}, the amount left to pay.").format(
					fmt_money(payable_amount, currency=get_company_currency(ref_doc.company))
				)
			)

		ref_doc.loyalty_amount = loyalty_amount
		ref_doc.loyalty_points = points_to_redeem

		if ref_doc.doctype == "Sales Invoice":
			ref_doc.loyalty_program = loyalty_program
			if not ref_doc.loyalty_redemption_account:
				ref_doc.loyalty_redemption_account = program.expense_account

			validate_redemption_account_is_set(ref_doc)

			if not ref_doc.loyalty_redemption_cost_center:
				ref_doc.loyalty_redemption_cost_center = program.cost_center

		elif ref_doc.doctype == "Sales Order":
			return loyalty_amount


def validate_redemption_account_is_set(invoice):
	if not invoice.loyalty_redemption_account:
		frappe.throw(
			_("Please set an Expense Account in Loyalty Program {0} to redeem points.").format(
				get_link_to_form("Loyalty Program", invoice.loyalty_program)
			)
		)


def get_loyalty_program(ref_doc):
	return ref_doc.get("loyalty_program") or frappe.db.get_value(
		"Customer", ref_doc.customer, "loyalty_program"
	)


def get_amount_payable_by_points(doc) -> float:
	"""Return what is left to pay in company currency, the currency that points are valued in."""
	conversion_rate = flt(doc.get("conversion_rate")) or 1
	# rounded_total is 0 when rounding is off; an advance or a write-off already settles part of the total
	total = flt(doc.get("base_rounded_total")) or flt(doc.get("base_grand_total"))

	total_advance = flt(doc.get("total_advance"))
	party_account_currency = doc.get("party_account_currency")
	if party_account_currency and party_account_currency != get_company_currency(doc.company):
		total_advance *= conversion_rate

	write_off_amount = flt(doc.get("write_off_amount")) * conversion_rate
	return flt(total - total_advance - write_off_amount, get_currency_precision())


def get_whole_points(amount: float, amount_per_point: float) -> int:
	# flt first: 0.30 / 0.10 is just short of 3
	return cint(flt(flt(amount) / flt(amount_per_point), 6)) if flt(amount_per_point) else 0


def get_loyalty_amount(loyalty_program, points_to_redeem):
	conversion_factor = frappe.get_cached_value("Loyalty Program", loyalty_program, "conversion_factor")
	return flt(points_to_redeem * conversion_factor)


def get_redeemable_points(customer, loyalty_program, company, date) -> float:
	"""Locks the open lots until the transaction ends."""
	balance = get_loyalty_details(customer, loyalty_program, date, company)
	lots = get_open_lots(customer, loyalty_program, company, date)
	# the balance of a past date can hold points that a later invoice has already spent
	return min(flt(balance.get("loyalty_points")), sum(lot.available_points for lot in lots))


def validate_points_not_held_by_orders(ref_doc, points_to_redeem, available_points, own_orders):
	held_points = get_points_held_by_orders(ref_doc.customer, ref_doc.company, own_orders)
	free_points = cint(max(available_points - held_points, 0))
	if points_to_redeem > free_points:
		frappe.throw(
			_(
				"Only {0} Loyalty Points of Customer {1} can be redeemed. Open Shopping Cart orders hold {2} points."
			).format(free_points, ref_doc.customer, held_points)
		)


def get_points_held_by_orders(customer, company, own_orders=None) -> int:
	so = frappe.qb.DocType("Sales Order")
	query = (
		frappe.qb.from_(so)
		.select(so.name)
		.where(
			(so.customer == customer)
			& (so.company == company)
			& (so.order_type == "Shopping Cart")
			& (so.docstatus == 1)
			& (so.per_billed < 100)
			& (so.status != "Closed")
			& (so.loyalty_points > 0)
		)
		.for_update()
	)
	if own_orders:
		query = query.where(so.name.notin(list(own_orders)))

	return get_points_left_in_orders({row[0] for row in query.run()})


def get_points_left_in_orders(
	orders: set[str], include_drafts: bool = False, exclude_invoice: str | None = None
) -> int:
	"""Return the points of the Shopping Cart orders that their invoices have not redeemed."""
	if not orders:
		return 0

	points_left = dict(
		frappe.get_all(
			"Sales Order",
			filters={"name": ("in", orders), "order_type": "Shopping Cart", "loyalty_points": (">", 0)},
			fields=["name", "loyalty_points"],
			as_list=True,
		)
	)
	if not points_left:
		return 0

	invoice = frappe.qb.DocType("Sales Invoice")
	item = frappe.qb.DocType("Sales Invoice Item")
	redemptions = (
		frappe.qb.from_(invoice)
		.inner_join(item)
		.on(item.parent == invoice.name)
		.select(invoice.name, item.sales_order, invoice.loyalty_points)
		.distinct()
		.where(
			item.sales_order.isin(list(points_left))
			& (invoice.docstatus.isin([0, 1] if include_drafts else [1]))
			& (invoice.is_return == 0)
			& (invoice.redeem_loyalty_points == 1)
		)
	)
	if exclude_invoice:
		redemptions = redemptions.where(invoice.name != exclude_invoice)

	for _invoice, order, points in redemptions.run():
		points_left[order] = max(points_left[order] - cint(points), 0)

	return sum(points_left.values())
