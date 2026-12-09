import json
from unittest import mock
from unittest.mock import patch

import frappe
from frappe.utils import flt

from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.doctype.shipping_rule.test_shipping_rule import create_shipping_rule
from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
from erpnext.controllers.taxes_and_totals import calculate_taxes_and_totals
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.tests.utils import ERPNextTestSuite


def resolve_on_gross(calc, item, tax):
	# base = gross printed line amount
	return flt(item.amount)


def resolve_on_mrp(calc, item, tax):
	# base = MRP, not net
	return flt(item.price_list_rate) * flt(item.qty)


class TestTaxesAndTotals(ERPNextTestSuite):
	def test_remove_pricing_discounts_on_sales_and_purchase(self):
		item = make_item("_Test Shared Discount Item", {"is_stock_item": 0})
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": item.name,
				"price_list": "_Test Price List",
				"price_list_rate": 100,
			}
		).insert()
		rule = frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "_Test Shared Discount",
				"apply_on": "Item Code",
				"items": [{"item_code": item.name}],
				"selling": 1,
				"buying": 1,
				"currency": "INR",
				"rate_or_discount": "Discount Amount",
				"discount_amount": 20,
			}
		).insert()
		for make_order in (make_sales_order, create_purchase_order):
			with self.subTest(make_order=make_order.__name__):
				order = make_order(item_code=item.name, qty=1, do_not_save=True)
				order.set(
					"selling_price_list" if order.doctype == "Sales Order" else "buying_price_list",
					"_Test Price List",
				)
				order.insert()
				self.assertEqual(order.items[0].rate, 80)
				self.assertEqual(frappe.parse_json(order.items[0].pricing_rules), [rule.name])
				order.ignore_pricing_rule = 1
				order.save()
				self.assertEqual(order.items[0].rate, 100)
				self.assertEqual(order.items[0].discount_percentage, 0)
				self.assertEqual(order.items[0].discount_amount, 0)
				self.assertFalse(order.items[0].pricing_rules)

				frappe.db.set_single_value(
					"Selling Settings" if order.doctype == "Sales Order" else "Buying Settings",
					"allow_multiple_items",
					1,
				)
				rule.price_or_product_discount = "Product"
				rule.same_item = 1
				rule.free_qty = 1
				rule.save()
				order.ignore_pricing_rule = 0
				order.save()
				self.assertEqual([row.pricing_rules for row in order.items if row.is_free_item], [rule.name])
				order.append("items", {"item_code": item.name, "qty": 2, "rate": 0, "is_free_item": 1})
				replacement = frappe.copy_doc(rule)
				replacement.same_item = 0
				replacement.free_item = "_Test Item"
				replacement.insert()
				rule.disable = 1
				rule.save()
				order.set_missing_item_details()
				order.save()
				self.assertEqual(
					[row.pricing_rules for row in order.items if row.is_free_item and row.pricing_rules],
					[replacement.name],
				)
				replacement.dont_enforce_free_item_qty = 1
				replacement.save()
				order.ignore_pricing_rule = 1
				order.save()
				self.assertEqual(sum(row.is_free_item for row in order.items), 2)
				order.ignore_pricing_rule = 0
				order.save()
				replacement.dont_enforce_free_item_qty = 0
				replacement.save()
				order.ignore_pricing_rule = 1
				order.save()
				self.assertEqual(
					[(row.item_code, row.qty) for row in order.items if row.is_free_item], [(item.name, 2)]
				)
				replacement.disable = 1
				replacement.save()
				rule.disable = 0
				rule.price_or_product_discount = "Price"
				rule.save()

	@ERPNextTestSuite.change_settings("System Settings", {"currency_precision": 2})
	def test_inclusive_rounding_with_tax_groups_and_alternative_items(self):
		template = frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": "_Test Inclusive Rounding",
				"company": "_Test Company",
				"taxes": [{"tax_type": "_Test Account Service Tax - _TC", "tax_rate": 10}],
			}
		).insert()
		quotation = frappe.get_doc(
			{
				"doctype": "Quotation",
				"company": "_Test Company",
				"currency": "INR",
				"conversion_rate": 1,
				"items": [
					{
						"item_code": "_Test Item",
						"qty": 1,
						"rate": 379,
						"is_alternative": alternative,
						"item_tax_template": template.name if rate == 10 else None,
					}
					for rate, alternative in [(21, 0), (21, 1), (10, 0), (21, 0), (10, 1), (10, 0), (21, 1)]
				],
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": "_Test Account Service Tax - _TC",
						"rate": 21,
						"included_in_print_rate": 1,
					}
				],
			}
		)
		for row_wise, expected in (
			(0, [313.22, 313.22, 344.55, 313.23, 344.55, 344.54, 313.22]),
			(1, [313.22, 313.22, 344.55, 313.22, 344.55, 344.55, 313.22]),
		):
			with (
				self.subTest(round_row_wise_tax=row_wise),
				self.change_settings("Accounts Settings", round_row_wise_tax=row_wise),
			):
				calculate_taxes_and_totals(quotation)
				for field in ("net_amount", "net_rate", "base_net_amount", "base_net_rate"):
					self.assertEqual([item.get(field) for item in quotation.items], expected)
				self.assertEqual(quotation.net_total, 1315.54)
				self.assertEqual(quotation.taxes[0].tax_amount, 200.46)
				self.assertEqual(quotation.taxes[0].total, 1516)
				self.assertEqual(quotation.grand_total, 1516)

	def test_regional_round_off_accounts(self):
		"""
		Regional overrides cannot extend the list in-place — the return
		value must be assigned back to frappe.flags.round_off_applicable_accounts.
		"""
		test_account = "_Test Round Off Account"

		def mock_regional(company, account_list: list, doc=None) -> list:
			# Simulates a regional override
			account_list.extend([test_account])
			return account_list

		so = make_sales_order(do_not_save=True)

		with patch(
			"erpnext.controllers.taxes_and_totals.get_regional_round_off_accounts",
			mock_regional,
		):
			calculate_taxes_and_totals(so)

		self.assertIn(test_account, frappe.flags.round_off_applicable_accounts)

	def test_whole_unit_tax_follows_rounding_method(self):
		account = "_Test Account VAT - _TC"

		for method, expected in (
			("Commercial Rounding", {1125: 113, 25: 3, 1135: 114}),
			("Banker's Rounding", {1125: 112, 25: 2, 1135: 114}),
		):
			for rate, tax_amount in expected.items():
				with (
					self.subTest(method=method, rate=rate),
					self.change_settings("System Settings", rounding_method=method),
					patch(
						"erpnext.controllers.taxes_and_totals.get_regional_round_off_accounts",
						lambda company, account_list, doc=None: [account],
					),
				):
					so = make_sales_order(qty=1, rate=rate, do_not_save=True)
					so.append(
						"taxes",
						{
							"charge_type": "On Net Total",
							"account_head": account,
							"description": "VAT",
							"rate": 10,
						},
					)
					calculate_taxes_and_totals(so)

					tax = so.taxes[0]
					self.assertEqual(tax.tax_amount, tax_amount)
					self.assertEqual(tax.tax_amount_after_discount_amount, tax_amount)
					self.assertEqual(tax.base_tax_amount, tax_amount)
					self.assertEqual(tax.base_tax_amount_after_discount_amount, tax_amount)

	def test_exclusive_custom_charge_on_resolved_base(self):
		"""Added (exclusive) custom charge_type whose base is resolved by the
		`erpnext_taxable_base_resolvers` hook. IPI 10% on the gross product value 1000
		-> tax 100, net 1000, grand 1100."""
		so = make_sales_order(do_not_save=True)
		so.items = []
		so.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 1,
				"rate": 1000,
				"price_list_rate": 1000,
				"warehouse": "_Test Warehouse - _TC",
			},
		)
		so.set("taxes", [])
		so.append(
			"taxes",
			{
				"charge_type": "On Gross Value",
				"account_head": "_Test Account Excise Duty - _TC",
				"description": "IPI 10% on gross product value",
				"rate": 10,
				"cost_center": "_Test Cost Center - _TC",
			},
		)

		real_get_hooks = frappe.get_hooks

		def fake_get_hooks(hook=None, *args, **kwargs):
			if hook == "erpnext_taxable_base_resolvers":
				return {
					"On Gross Value": ["erpnext.controllers.tests.test_taxes_and_totals.resolve_on_gross"]
				}
			return real_get_hooks(hook, *args, **kwargs)

		with mock.patch("frappe.get_hooks", side_effect=fake_get_hooks):
			calculate_taxes_and_totals(so)

		self.assertEqual(so.net_total, 1000.0)
		self.assertEqual(so.taxes[0].tax_amount, 100.0)
		self.assertEqual(so.grand_total, 1100.0)

	def test_inclusive_custom_charge_on_resolved_base(self):
		"""Inclusive custom charge on a resolved base backs out non-compounding
		(tax = rate x resolved base) — a resolved base is fixed, so it never
		compounds. MRP 1200, printed 1000, rate 10%: tax 120, net 880."""
		so = make_sales_order(do_not_save=True)
		so.items = []
		so.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 1,
				"rate": 1000,
				"price_list_rate": 1200,
				"warehouse": "_Test Warehouse - _TC",
			},
		)
		so.set("taxes", [])
		so.append(
			"taxes",
			{
				"charge_type": "On MRP",
				"account_head": "_Test Account VAT - _TC",
				"description": "Tax 10% on MRP, inclusive",
				"rate": 10,
				"included_in_print_rate": 1,
				"cost_center": "_Test Cost Center - _TC",
			},
		)

		real_get_hooks = frappe.get_hooks

		def fake_get_hooks(hook=None, *args, **kwargs):
			if hook == "erpnext_taxable_base_resolvers":
				return {"On MRP": ["erpnext.controllers.tests.test_taxes_and_totals.resolve_on_mrp"]}
			return real_get_hooks(hook, *args, **kwargs)

		with mock.patch("frappe.get_hooks", side_effect=fake_get_hooks):
			calculate_taxes_and_totals(so)

		self.assertEqual(so.taxes[0].tax_amount, 120.0)
		self.assertEqual(so.net_total, 880.0)
		self.assertEqual(so.grand_total, 1000.0)

	def test_base_rounded_total_without_transaction_rounding(self):
		"""Rounding the USD total changes nothing, so the base totals must agree too."""
		so = make_sales_order(do_not_save=True)
		so.currency = "USD"
		so.conversion_rate = 89.7
		so.set("taxes", [])
		so.items[0].qty = 15
		so.append("items", so.items[0].as_dict() | {"name": None, "qty": 155})
		for item in so.items:
			item.rate = item.price_list_rate = 99.07
			item.discount_percentage = item.discount_amount = 0

		calculate_taxes_and_totals(so)

		self.assertEqual(so.grand_total, 16841.9)
		self.assertEqual(so.rounding_adjustment, 0)
		self.assertEqual(so.base_grand_total, 1510718.42)
		self.assertEqual(so.base_rounding_adjustment, 0)
		self.assertEqual(so.base_rounded_total, 1510718.42)

	def test_base_rounded_total_with_transaction_rounding(self):
		"""JPY rounds to whole units; retain its converted balance for settlement."""
		so = make_sales_order(do_not_save=True)
		so.currency = "JPY"
		so.conversion_rate = 0.567
		so.set("taxes", [])
		so.items[0].qty = 1
		so.items[0].rate = so.items[0].price_list_rate = 1701.4
		so.items[0].discount_percentage = so.items[0].discount_amount = 0

		calculate_taxes_and_totals(so)

		self.assertEqual(so.rounded_total, 1701)
		self.assertEqual(so.rounding_adjustment, -0.4)
		self.assertEqual(so.base_grand_total, 964.69)
		self.assertEqual(so.base_rounding_adjustment, -0.22)
		self.assertEqual(so.base_rounded_total, 964.47)
		self.assertEqual(so.base_grand_total + so.base_rounding_adjustment, so.base_rounded_total)

	def test_disabling_rounded_total_resets_base_fields(self):
		"""Disabling rounded total should also clear base rounded values."""
		so = make_sales_order(do_not_save=True)
		so.items[0].qty = 1
		so.items[0].rate = 1000.25
		so.items[0].price_list_rate = 1000.25
		so.items[0].discount_percentage = 0
		so.items[0].discount_amount = 0
		so.set("taxes", [])

		so.disable_rounded_total = 0
		calculate_taxes_and_totals(so)

		self.assertEqual(so.grand_total, 1000.25)
		self.assertEqual(so.rounded_total, 1000.0)
		self.assertEqual(so.rounding_adjustment, -0.25)
		self.assertEqual(so.base_grand_total, 1000.25)
		self.assertEqual(so.base_rounded_total, 1000.0)
		self.assertEqual(so.base_rounding_adjustment, -0.25)

		# User toggles disable_rounded_total after values are already set.
		so.disable_rounded_total = 1

		calculate_taxes_and_totals(so)

		self.assertEqual(so.rounded_total, 0)
		self.assertEqual(so.rounding_adjustment, 0)
		self.assertEqual(so.base_rounded_total, 0)
		self.assertEqual(so.base_rounding_adjustment, 0)

	def test_grand_total_discount_follows_shipping_charge(self):
		"""A lower rate moves the net total from the 100 band to the 50 band."""
		so = self.make_sales_order_with_shipping_rule(rate=150)
		calculate_taxes_and_totals(so)
		so.apply_discount_on = "Grand Total"
		so.additional_discount_percentage = 10
		calculate_taxes_and_totals(so)
		self.assertEqual(so.taxes[0].tax_amount, 100)

		so.items[0].rate = 60
		calculate_taxes_and_totals(so)

		self.assertEqual(so.taxes[0].tax_amount, 50)
		self.assertEqual(so.discount_amount, 11)
		self.assertEqual(so.grand_total, 99)

	def test_grand_total_discount_without_taxes(self):
		so = self.make_sales_order_with_shipping_rule(rate=100)
		so.apply_discount_on = "Grand Total"
		so.discount_amount = 10
		calculate_taxes_and_totals(so)

		self.assertEqual(so.taxes[0].tax_amount, 50)
		self.assertEqual(so.grand_total, 140)

	def test_is_consolidated_in_payload_does_not_skip_item_amounts(self):
		"""Only the POS Invoice Merge Log may skip computing item amounts."""
		so = make_sales_order(qty=3, rate=100, do_not_save=True)
		so.is_consolidated = 1

		calculate_taxes_and_totals(so)

		self.assertEqual(so.items[0].amount, 300)

	def test_inclusive_previous_row_total_below_exclusive_row(self):
		so = make_sales_order(qty=1, rate=1000, do_not_save=True)
		so.set("taxes", [])
		for tax in (
			{"charge_type": "Actual", "tax_amount": 150},
			{"charge_type": "On Net Total", "rate": 10, "included_in_print_rate": 1},
			{"charge_type": "On Previous Row Total", "rate": 5, "row_id": "2", "included_in_print_rate": 1},
		):
			so.append("taxes", {"account_head": "_Test Account VAT - _TC", "description": "Tax", **tax})

		with self.assertRaisesRegex(frappe.ValidationError, "taxes in rows 1 - 2 must also be included"):
			calculate_taxes_and_totals(so)

	def test_tax_rows_sharing_an_account_use_their_own_rate(self):
		account = "_Test Account VAT - _TC"

		def make_invoice(taxes, shipping_rule=None):
			si = frappe.get_doc(
				{
					"doctype": "Sales Invoice",
					"customer": "_Test Customer",
					"company": "_Test Company",
					"currency": "INR",
					"conversion_rate": 1,
					"items": [
						{
							"item_code": "_Test Item",
							"qty": 1,
							"rate": 1000,
							"income_account": "Sales - _TC",
							"expense_account": "Cost of Goods Sold - _TC",
							"cost_center": "_Test Cost Center - _TC",
							"conversion_factor": 1,
						}
					],
					"taxes": [
						{
							"account_head": account,
							"cost_center": "_Test Cost Center - _TC",
							"description": "Tax",
							**tax,
						}
						for tax in taxes
					],
				}
			)
			si.shipping_rule = shipping_rule
			return si

		for label, taxes, expected_amounts, expected_total in (
			(
				"two percentage rows",
				[
					{"charge_type": "On Net Total", "rate": 2},
					{"charge_type": "On Net Total", "rate": 5},
				],
				[20, 50],
				1070,
			),
			(
				"percentage and actual rows",
				[
					{"charge_type": "On Net Total", "rate": 2},
					{"charge_type": "Actual", "tax_amount": 150},
				],
				[20, 150],
				1170,
			),
		):
			with self.subTest(label):
				si = make_invoice(taxes)
				calculate_taxes_and_totals(si)
				self.assertEqual([flt(tax.tax_amount) for tax in si.taxes], expected_amounts)
				self.assertEqual(si.grand_total, expected_total)
				if label == "two percentage rows":
					self.assertNotIn(account, json.loads(si.items[0].item_tax_rate))

		shipping_rule = frappe.get_doc(
			{
				"doctype": "Shipping Rule",
				"label": "_Test Same Account Shipping Rule",
				"shipping_rule_type": "Selling",
				"company": "_Test Company",
				"account": account,
				"cost_center": "_Test Cost Center - _TC",
				"calculate_based_on": "Fixed",
				"shipping_amount": 150,
			}
		).insert(ignore_permissions=True)

		si = make_invoice([{"charge_type": "On Net Total", "rate": 2}], shipping_rule.name)
		calculate_taxes_and_totals(si)
		self.assertEqual([flt(tax.tax_amount) for tax in si.taxes], [20, 150])
		self.assertEqual(si.grand_total, 1170)

	def test_item_tax_template_overrides_rate_for_its_account(self):
		account = "_Test Account VAT - _TC"
		template = frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": "_Test Same Account Template Override",
				"company": "_Test Company",
				"taxes": [{"tax_type": account, "tax_rate": 10}],
			}
		).insert()

		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": "_Test Customer",
				"company": "_Test Company",
				"currency": "INR",
				"conversion_rate": 1,
				"items": [
					{
						"item_code": "_Test Item",
						"qty": 1,
						"rate": 1000,
						"item_tax_template": template.name,
						"income_account": "Sales - _TC",
						"expense_account": "Cost of Goods Sold - _TC",
						"cost_center": "_Test Cost Center - _TC",
						"conversion_factor": 1,
					}
				],
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": account,
						"rate": 2,
						"description": "Tax",
						"cost_center": "_Test Cost Center - _TC",
					}
				],
			}
		)

		calculate_taxes_and_totals(si)

		self.assertEqual(flt(si.taxes[0].tax_amount), 100)
		self.assertEqual(si.grand_total, 1100)

	def test_valuation_tax_rows_sharing_an_account_use_their_own_rate(self):
		account = "_Test Account VAT - _TC"

		def make_invoice(taxes):
			pi = make_purchase_invoice(rate=1000, qty=1, do_not_save=True)
			pi.set("taxes", [])
			for tax in taxes:
				pi.append(
					"taxes",
					{
						"category": "Valuation and Total",
						"charge_type": "On Net Total",
						"account_head": account,
						"description": "Tax",
						"cost_center": "_Test Cost Center - _TC",
						**tax,
					},
				)
			return pi

		pi = make_invoice([{"rate": 2}, {"rate": 5}])
		calculate_taxes_and_totals(pi)
		pi.update_valuation_rate()
		self.assertEqual(pi.items[0].item_tax_amount, 70)

		pi = make_invoice([{"set_by_item_tax_template": 1}])
		calculate_taxes_and_totals(pi)
		pi.update_valuation_rate()
		self.assertEqual(pi.items[0].item_tax_amount, 0)

	def make_sales_order_with_shipping_rule(self, rate):
		so = make_sales_order(qty=1, rate=rate, do_not_save=True)
		so.set("taxes", [])
		so.shipping_rule = create_shipping_rule("Selling", "_Test Shipping Rule - Discount").name
		return so
