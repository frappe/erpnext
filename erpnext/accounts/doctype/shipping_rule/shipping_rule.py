# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

# For license information, please see license.txt


import frappe
from frappe import _, msgprint, throw
from frappe.model.document import Document
from frappe.utils import cint, flt, fmt_money

import erpnext


class OverlappingConditionError(frappe.ValidationError):
	pass


class FromGreaterThanToError(frappe.ValidationError):
	pass


class ManyBlankToValuesError(frappe.ValidationError):
	pass


class ShippingRule(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.shipping_rule_condition.shipping_rule_condition import (
			ShippingRuleCondition,
		)
		from erpnext.accounts.doctype.shipping_rule_country.shipping_rule_country import ShippingRuleCountry

		account: DF.Link
		calculate_based_on: DF.Literal["Fixed", "Net Total", "Net Weight"]
		company: DF.Link
		conditions: DF.Table[ShippingRuleCondition]
		cost_center: DF.Link | None
		countries: DF.Table[ShippingRuleCountry]
		disabled: DF.Check
		label: DF.Data
		project: DF.Link | None
		shipping_amount: DF.Currency
		shipping_rule_type: DF.Literal["Selling", "Buying"]
	# end: auto-generated types

	def validate(self):
		self.validate_account_company()
		self.validate_from_to_values()
		self.sort_shipping_rule_conditions()
		self.validate_overlapping_shipping_rule_conditions()

	def validate_account_company(self):
		if not self.company or not self.account:
			return

		if frappe.get_cached_value("Account", self.account, "company") != self.company:
			throw(
				_("Shipping Account {0} does not belong to Company {1}").format(
					frappe.bold(self.account), frappe.bold(self.company)
				),
				title=_("Invalid Shipping Account"),
			)

	def validate_from_to_values(self):
		if self.calculate_based_on == "Fixed":
			if self.conditions:
				self.set("conditions", [])
			return

		zero_to_values = []

		for d in self.get("conditions"):
			self.round_floats_in(d)

			# values cannot be negative
			self.validate_value("from_value", ">=", 0.0, d)
			self.validate_value("to_value", ">=", 0.0, d)

			if not d.to_value:
				zero_to_values.append(d)
			elif d.from_value >= d.to_value:
				throw(
					_("From value must be less than to value in row {0}").format(d.idx),
					FromGreaterThanToError,
				)

		# check if more than two or more rows has To Value = 0
		if len(zero_to_values) >= 2:
			throw(
				_('There can only be one Shipping Rule Condition with 0 or blank value for "To Value"'),
				ManyBlankToValuesError,
			)

	def apply(self, doc):
		"""Apply shipping rule on given doc. Called from accounts controller"""

		shipping_amount = 0.0
		by_value = False

		if doc.get_shipping_address():
			# validate country only if there is address
			self.validate_countries(doc)

		if self.calculate_based_on == "Net Total":
			value = self.get_net_total(doc)
			by_value = True

		elif self.calculate_based_on == "Net Weight":
			value = flt(doc.total_net_weight, doc.precision("total_net_weight"))
			by_value = True

		elif self.calculate_based_on == "Fixed":
			shipping_amount = self.shipping_amount

		# shipping amount by value, apply conditions
		if by_value:
			shipping_amount = self.get_shipping_amount_from_rules(value)

		# convert to order currency
		if doc.currency != doc.company_currency:
			shipping_amount = flt(shipping_amount / doc.conversion_rate, 2)

		self.add_shipping_rule_to_tax_table(doc, shipping_amount)

	def get_net_total(self, doc):
		"""Net total before a Grand Total discount, which depends on the shipping charge itself."""
		if (
			doc.apply_discount_on != "Grand Total"
			or not doc.discount_amount
			or doc.get("is_cash_or_non_trade_discount")
		):
			return doc.base_net_total

		# rounded per item, as base_net_amount was, so the total does not drift with the discount
		base_net_total = sum(
			flt(
				(item.net_amount + flt(item.distributed_discount_amount)) * doc.conversion_rate,
				item.precision("base_net_amount"),
			)
			for item in doc.items
			if not item.get("is_alternative")
		)
		return flt(base_net_total, doc.precision("base_net_total"))

	def get_shipping_amount_from_rules(self, value):
		value = flt(value)
		conditions = self.get("conditions")
		# rows with a To Value come first, so the row order never changes the charge
		for condition in conditions:
			if condition.to_value and flt(condition.from_value) <= value <= flt(condition.to_value):
				return condition.shipping_amount

		for condition in conditions:
			if not condition.to_value and (
				value >= flt(condition.from_value) or value > self.get_band_below(condition)
			):
				return condition.shipping_amount

		return 0.0

	def get_band_below(self, open_condition):
		"""Top of the highest band below a row with no To Value.

		The open row also takes amounts in the gap above that band, so 0-499 and 500+ charge
		499.50 as 500. With no band below, it starts at its own From Value.
		"""
		from_value = flt(open_condition.from_value)
		tops = [
			flt(d.to_value) for d in self.get("conditions") if d.to_value and flt(d.to_value) <= from_value
		]
		return max(tops) if tops else from_value

	def validate_countries(self, doc):
		# validate applicable countries
		if self.countries:
			shipping_country = doc.get_shipping_address().get("country")
			if not shipping_country:
				frappe.throw(
					_("Shipping Address does not have country, which is required for this Shipping Rule")
				)
			if shipping_country not in [d.country for d in self.countries]:
				frappe.throw(
					_("Shipping rule not applicable for country {0} in Shipping Address").format(
						shipping_country
					)
				)

	def add_shipping_rule_to_tax_table(self, doc, shipping_amount):
		shipping_charge = {
			"charge_type": "Actual",
			"account_head": self.account,
			"cost_center": self.cost_center,
			"set_by_shipping_rule": 1,
		}
		if self.shipping_rule_type == "Selling":
			# check if not applied on purchase
			if doc.meta.get_field("taxes").options != "Sales Taxes and Charges":
				frappe.throw(_("Shipping rule only applicable for Selling"))
			shipping_charge["doctype"] = "Sales Taxes and Charges"
		else:
			# check if not applied on sales
			if doc.meta.get_field("taxes").options != "Purchase Taxes and Charges":
				frappe.throw(_("Shipping rule only applicable for Buying"))

			shipping_charge["doctype"] = "Purchase Taxes and Charges"
			shipping_charge["category"] = (
				"Valuation and Total" if doc.get_stock_items() or doc.get_asset_items() else "Total"
			)
			shipping_charge["add_deduct_tax"] = "Add"

		existing_shipping_charge = doc.get("taxes", filters={"set_by_shipping_rule": 1})
		if existing_shipping_charge:
			# take the last record found
			self.update_shipping_row(existing_shipping_charge[-1])
			existing_shipping_charge[-1].tax_amount = shipping_amount
		else:
			shipping_charge["tax_amount"] = shipping_amount
			shipping_charge["description"] = self.label
			doc.append("taxes", shipping_charge)

	def update_shipping_row(self, row):
		# the row follows the rule, also when the rule is switched
		row.account_head = self.account
		row.description = self.label
		if self.cost_center:
			row.cost_center = self.cost_center

	def sort_shipping_rule_conditions(self):
		"""Sort Shipping Rule Conditions based on increasing From Value"""
		self.conditions = sorted(self.conditions, key=lambda d: flt(d.from_value))
		for i, d in enumerate(self.conditions):
			d.idx = i + 1

	def validate_overlapping_shipping_rule_conditions(self):
		def overlap_exists_between(num_range1, num_range2):
			"""
			num_range1 and num_range2 are two ranges
			ranges are represented as a tuple e.g. range 100 to 300 is represented as (100, 300)
			if condition num_range1 = 100 to 300
			then condition num_range2 can only be like 50 to 99 or 301 to 400
			hence, non-overlapping condition = (x1 <= x2 < y1 <= y2) or (y1 <= y2 < x1 <= x2)
			"""
			(x1, x2), (y1, y2) = num_range1, num_range2
			separate = (x1 <= x2 <= y1 <= y2) or (y1 <= y2 <= x1 <= x2)
			return not separate

		overlaps = []
		for i in range(0, len(self.conditions)):
			for j in range(i + 1, len(self.conditions)):
				d1, d2 = self.conditions[i], self.conditions[j]
				if d1.as_dict() != d2.as_dict():
					# in our case, to_value can be zero, hence pass the from_value if so
					range_a = (d1.from_value, d1.to_value or d1.from_value)
					range_b = (d2.from_value, d2.to_value or d2.from_value)
					if overlap_exists_between(range_a, range_b):
						overlaps.append([d1, d2])

		if overlaps:
			company_currency = erpnext.get_company_currency(self.company)
			msgprint(_("Overlapping conditions found between:"))
			messages = []
			for d1, d2 in overlaps:
				messages.append(
					f"{d1.from_value}-{d1.to_value} = {fmt_money(d1.shipping_amount, currency=company_currency)} "
					+ _("and")
					+ f" {d2.from_value}-{d2.to_value} = {fmt_money(d2.shipping_amount, currency=company_currency)}"
				)

			msgprint("\n".join(messages), raise_exception=OverlappingConditionError)


def validate_untaxed_shipping_charge(doc):
	taxes = doc.get("taxes")
	for shipping_row in doc.get("taxes", {"set_by_shipping_rule": 1}):
		for tax in taxes[shipping_row.idx :]:
			if is_charged_on_row(tax, shipping_row.idx):
				frappe.throw(
					_(
						"Row #{0}: tax cannot be charged on the shipping charge in row #{1}. Select the Taxes and Charges Template again to add the shipping charge after the taxes, or add shipping as a service item to charge tax on it."
					).format(tax.idx, shipping_row.idx),
					title=_("Shipping Charge Taxed"),
				)


def is_charged_on_row(tax, row):
	if tax.charge_type == "On Previous Row Total":
		return cint(tax.row_id) >= row

	return tax.charge_type == "On Previous Row Amount" and cint(tax.row_id) == row


def remove_shipping_charges(doc):
	shipping_rows = doc.get("taxes", {"set_by_shipping_rule": 1})
	for row in shipping_rows:
		position = doc.get("taxes").index(row) + 1
		doc.remove(row)
		for tax in doc.get("taxes"):
			if shifts_with_removed_row(tax, position):
				tax.row_id = str(cint(tax.row_id) - 1)

	return bool(shipping_rows)


def shifts_with_removed_row(tax, position):
	# a running total up to the removed row is the total up to the row above it
	if tax.charge_type == "On Previous Row Total":
		return cint(tax.row_id) >= position

	return tax.charge_type == "On Previous Row Amount" and cint(tax.row_id) > position
