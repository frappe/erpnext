# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import frappe

from erpnext.accounts.doctype.shipping_rule.shipping_rule import (
	FromGreaterThanToError,
	ManyBlankToValuesError,
	OverlappingConditionError,
)
from erpnext.controllers.taxes_and_totals import calculate_taxes_and_totals
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.tests.utils import ERPNextTestSuite


class TestShippingRule(ERPNextTestSuite):
	def setUp(self):
		self.load_test_records("Shipping Rule")

	def test_account_company_on_insert(self):
		for rule_type in ("Selling", "Buying"):
			with self.subTest(shipping_rule_type=rule_type):
				shipping_rule = frappe.copy_doc(self.globalTestRecords["Shipping Rule"][0])
				shipping_rule.label = f"{rule_type} Delivery"
				shipping_rule.shipping_rule_type = rule_type
				shipping_rule.company = "_Test Company 1"
				shipping_rule.cost_center = None
				with self.assertRaisesRegex(frappe.ValidationError, "does not belong to Company"):
					shipping_rule.insert()

	def test_account_company_on_update(self):
		shipping_rule = create_shipping_rule("Selling", "Standard Delivery")
		shipping_rule.company = "_Test Company 1"
		shipping_rule.cost_center = None
		with self.assertRaisesRegex(frappe.ValidationError, "does not belong to Company"):
			shipping_rule.save()

		shipping_rule.reload()
		shipping_rule.company = "_Test Company 1"
		shipping_rule.account = "_Test Account Shipping Charges - _TC1"
		shipping_rule.cost_center = None
		shipping_rule.save()
		shipping_rule.reload()
		self.assertEqual(shipping_rule.company, "_Test Company 1")
		self.assertEqual(shipping_rule.account, "_Test Account Shipping Charges - _TC1")

		shipping_rule.account = "_Test Account Shipping Charges - _TC"
		with self.assertRaisesRegex(frappe.ValidationError, "does not belong to Company"):
			shipping_rule.save()

	def test_from_greater_than_to(self):
		shipping_rule = frappe.copy_doc(self.globalTestRecords["Shipping Rule"][0])
		shipping_rule.name = self.globalTestRecords["Shipping Rule"][0].get("name")
		shipping_rule.get("conditions")[0].from_value = 101
		self.assertRaises(FromGreaterThanToError, shipping_rule.insert)

	def test_many_zero_to_values(self):
		shipping_rule = frappe.copy_doc(self.globalTestRecords["Shipping Rule"][0])
		shipping_rule.name = self.globalTestRecords["Shipping Rule"][0].get("name")
		shipping_rule.get("conditions")[0].to_value = 0
		self.assertRaises(ManyBlankToValuesError, shipping_rule.insert)

	def test_overlapping_conditions(self):
		for range_a, range_b in [
			((50, 150), (0, 100)),
			((50, 150), (100, 200)),
			((50, 150), (75, 125)),
			((50, 150), (25, 175)),
			((50, 150), (50, 150)),
		]:
			shipping_rule = frappe.copy_doc(self.globalTestRecords["Shipping Rule"][0])
			shipping_rule.name = self.globalTestRecords["Shipping Rule"][0].get("name")
			shipping_rule.get("conditions")[0].from_value = range_a[0]
			shipping_rule.get("conditions")[0].to_value = range_a[1]
			shipping_rule.get("conditions")[1].from_value = range_b[0]
			shipping_rule.get("conditions")[1].to_value = range_b[1]
			self.assertRaises(OverlappingConditionError, shipping_rule.insert)

	def test_net_total_band_before_grand_total_discount(self):
		"""120 before the discount is in the 100 band, 98 after it would be in the 50 band."""
		so = make_sales_order(qty=1, rate=120, do_not_save=True)
		so.set("taxes", [])
		so.shipping_rule = create_shipping_rule("Selling", "_Test Shipping Rule - Discount").name
		calculate_taxes_and_totals(so)

		so.apply_discount_on = "Grand Total"
		so.additional_discount_percentage = 10
		for _ in range(2):
			calculate_taxes_and_totals(so)
			self.assertEqual(so.taxes[0].tax_amount, 100)
			self.assertEqual(so.discount_amount, 22)
			self.assertEqual(so.grand_total, 198)

	def test_net_total_band_before_grand_total_discount_in_foreign_currency(self):
		"""111.10 at 0.9001 is 100.00 in company currency, the top of the 50 band."""
		so = make_sales_order(
			qty=1, rate=111.10, currency="USD", customer="_Test Customer USD", do_not_save=True
		)
		so.conversion_rate = so.plc_conversion_rate = 0.9001
		so.set("taxes", [])
		so.shipping_rule = create_shipping_rule("Selling", "_Test Shipping Rule - Discount").name
		calculate_taxes_and_totals(so)

		so.apply_discount_on = "Grand Total"
		so.additional_discount_percentage = 10
		for _ in range(2):
			calculate_taxes_and_totals(so)
			self.assertEqual(so.taxes[0].base_tax_amount, 50)

	def test_charge_on_shipping_account_is_kept(self):
		shipping_rule = create_shipping_rule("Selling", "_Test Shipping Rule - Discount")
		freight = {
			"charge_type": "Actual",
			"account_head": shipping_rule.account,
			"cost_center": shipping_rule.cost_center,
			"description": "Freight",
			"tax_amount": 50,
		}
		for shipping_first in (False, True):
			with self.subTest(shipping_first=shipping_first):
				so = make_sales_order(qty=1, rate=120, do_not_save=True)
				so.set("taxes", [])
				so.shipping_rule = shipping_rule.name
				if shipping_first:
					calculate_taxes_and_totals(so)

				so.append("taxes", freight)
				calculate_taxes_and_totals(so)
				self.assertEqual(sorted(tax.tax_amount for tax in so.taxes), [50, 100])
				self.assertEqual(so.total_taxes_and_charges, 150)

	def test_shipping_charge_cannot_be_taxed(self):
		for shipping_first in (False, True):
			with self.subTest(shipping_first=shipping_first):
				so = make_sales_order(qty=1, rate=120, do_not_save=True)
				so.set("taxes", [])
				so.shipping_rule = create_shipping_rule("Selling", "_Test Shipping Rule - Discount").name
				if shipping_first:
					calculate_taxes_and_totals(so)

				so.append("taxes", {"charge_type": "On Net Total", "rate": 10})
				so.append("taxes", {"charge_type": "On Previous Row Total", "row_id": "1", "rate": 5})
				for tax in so.taxes:
					tax.description = tax.description or "Tax"
					tax.account_head = tax.account_head or "_Test Account Education Cess - _TC"

				if shipping_first:
					with self.assertRaisesRegex(frappe.ValidationError, "cannot be charged on the shipping"):
						so.insert()
				else:
					so.insert()
					self.assertTrue(so.taxes[-1].set_by_shipping_rule)

	def test_switching_shipping_rule_replaces_its_row(self):
		rule_a = create_shipping_rule("Selling", "_Test Shipping Rule - Discount")
		for label, account in (
			("_Test Shipping Rule - Same Account", rule_a.account),
			("_Test Shipping Rule - Other Account", "_Test Account Customs Duty - _TC"),
		):
			with self.subTest(label=label):
				rule_b = frappe.copy_doc(rule_a)
				rule_b.label = label
				rule_b.account = account
				rule_b.insert()

				so = make_sales_order(qty=1, rate=120, do_not_save=True)
				so.set("taxes", [])
				so.shipping_rule = rule_a.name
				so.insert()

				so.shipping_rule = rule_b.name
				so.save()

				self.assertEqual(len(so.taxes), 1)
				self.assertEqual(so.taxes[0].account_head, account)
				self.assertEqual(so.taxes[0].description, label)
				self.assertEqual(so.taxes[0].tax_amount, 100)

	def test_clearing_shipping_rule_removes_its_row(self):
		so = make_sales_order(qty=1, rate=120, do_not_save=True)
		so.set("taxes", [])
		so.append("taxes", {"charge_type": "On Net Total", "rate": 10})
		so.shipping_rule = create_shipping_rule("Selling", "_Test Shipping Rule - Discount").name
		calculate_taxes_and_totals(so)

		so.append("taxes", {"charge_type": "Actual", "tax_amount": 50})
		so.append("taxes", {"charge_type": "On Previous Row Amount", "row_id": "3", "rate": 10})
		for tax in so.taxes:
			tax.description = tax.description or "Tax"
			tax.account_head = tax.account_head or "_Test Account Education Cess - _TC"

		so.shipping_rule = ""
		calculate_taxes_and_totals(so)

		self.assertFalse([tax for tax in so.taxes if tax.set_by_shipping_rule])
		self.assertEqual(
			[tax.charge_type for tax in so.taxes], ["On Net Total", "Actual", "On Previous Row Amount"]
		)
		self.assertEqual(so.taxes[2].row_id, "2")
		self.assertEqual(so.taxes[2].tax_amount, 5)

	def test_blank_to_value_row_applies_only_from_its_from_value(self):
		shipping_rule = frappe.new_doc("Shipping Rule")
		shipping_rule.append("conditions", {"from_value": 500, "to_value": 0, "shipping_amount": 20})
		shipping_rule.append("conditions", {"from_value": 0, "to_value": 499, "shipping_amount": 50})

		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(100), 50)
		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(499), 50)
		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(500), 20)
		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(600), 20)

	def test_blank_to_value_row_takes_the_gap_above_the_row_below(self):
		"""0-499 and 500+ charge 499.50 like 500, in either row order."""
		rows = [
			{"from_value": 0, "to_value": 499, "shipping_amount": 50},
			{"from_value": 500, "to_value": 0, "shipping_amount": 20},
		]
		for ordered_rows in (rows, rows[::-1]):
			shipping_rule = frappe.new_doc("Shipping Rule")
			for row in ordered_rows:
				shipping_rule.append("conditions", row)

			self.assertEqual(shipping_rule.get_shipping_amount_from_rules(499), 50)
			self.assertEqual(shipping_rule.get_shipping_amount_from_rules(499.50), 20)

	def test_blank_to_value_row_takes_every_gap_between_rows(self):
		"""150 falls between 0-100 and 200-300, below the 500+ row: it is charged like 500."""
		shipping_rule = frappe.new_doc("Shipping Rule")
		shipping_rule.append("conditions", {"from_value": 0, "to_value": 100, "shipping_amount": 50})
		shipping_rule.append("conditions", {"from_value": 200, "to_value": 300, "shipping_amount": 30})
		shipping_rule.append("conditions", {"from_value": 500, "to_value": 0, "shipping_amount": 20})

		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(150), 20)
		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(400), 20)
		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(250), 30)
		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(-10), 0)

	def test_blank_to_value_row_alone_starts_at_its_from_value(self):
		shipping_rule = frappe.new_doc("Shipping Rule")
		shipping_rule.append("conditions", {"from_value": 500, "to_value": 0, "shipping_amount": 20})

		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(100), 0)
		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(500), 20)

	def test_saving_keeps_the_charge_at_a_shared_endpoint(self):
		"""100 is in both rows; the first row is used, also after the rule is saved."""
		shipping_rule = make_shipping_rule(
			"_Test Shipping Rule - Shared Endpoint",
			[(100, 200, 50), (0, 100, 20)],
		)
		shipping_rule.reload()

		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(100), 50)
		self.assertEqual(shipping_rule.get_shipping_amount_from_rules(99), 20)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_net_weight_is_rounded_before_matching_rows(self):
		"""0.7 + 0.1 kg add up to 0.7999..., which must still reach the row from 0.8 kg."""
		shipping_rule = make_shipping_rule("_Test Shipping Rule - Weight", [(0.8, 0, 20)], "Net Weight")
		so = make_sales_order(qty=1, rate=100, do_not_save=True)
		so.append("items", so.items[0].as_dict().copy())
		so.items[0].weight_per_unit = 0.7
		so.items[1].weight_per_unit = 0.1
		so.set("taxes", [])
		so.shipping_rule = shipping_rule.name
		so.save()

		self.assertNotEqual(so.items[0].total_weight + so.items[1].total_weight, 0.8)
		shipping = [d for d in so.taxes if d.set_by_shipping_rule]
		self.assertEqual(len(shipping), 1)
		self.assertEqual(shipping[0].tax_amount, 20)
		self.assertEqual(shipping[0].account_head, "_Test Account Shipping Charges - _TC")


def create_shipping_rule(shipping_rule_type, shipping_rule_name):
	if frappe.db.exists("Shipping Rule", shipping_rule_name):
		return frappe.get_doc("Shipping Rule", shipping_rule_name)

	sr = frappe.new_doc("Shipping Rule")
	sr.account = "_Test Account Shipping Charges - _TC"
	sr.calculate_based_on = "Net Total"
	sr.company = "_Test Company"
	sr.cost_center = "_Test Cost Center - _TC"
	sr.label = shipping_rule_name
	sr.name = shipping_rule_name
	sr.shipping_rule_type = shipping_rule_type

	sr.append(
		"conditions",
		{
			"doctype": "Shipping Rule Condition",
			"from_value": 0,
			"parentfield": "conditions",
			"shipping_amount": 50.0,
			"to_value": 100,
		},
	)
	sr.append(
		"conditions",
		{
			"doctype": "Shipping Rule Condition",
			"from_value": 101,
			"parentfield": "conditions",
			"shipping_amount": 100.0,
			"to_value": 200,
		},
	)
	sr.append(
		"conditions",
		{
			"doctype": "Shipping Rule Condition",
			"from_value": 201,
			"parentfield": "conditions",
			"shipping_amount": 200.0,
			"to_value": 2000,
		},
	)
	sr.insert(ignore_permissions=True)

	return sr


def make_shipping_rule(name, conditions, calculate_based_on="Net Total"):
	"""A selling rule with (from_value, to_value, shipping_amount) rows, in the given order."""
	if frappe.db.exists("Shipping Rule", name):
		frappe.delete_doc("Shipping Rule", name, force=True)

	sr = frappe.new_doc("Shipping Rule")
	sr.update(
		{
			"name": name,
			"label": name,
			"shipping_rule_type": "Selling",
			"calculate_based_on": calculate_based_on,
			"company": "_Test Company",
			"account": "_Test Account Shipping Charges - _TC",
			"cost_center": "_Test Cost Center - _TC",
		}
	)
	for from_value, to_value, shipping_amount in conditions:
		sr.append(
			"conditions",
			{"from_value": from_value, "to_value": to_value, "shipping_amount": shipping_amount},
		)
	return sr.insert(ignore_permissions=True)
