# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from erpnext.accounts.doctype.pricing_rule.pricing_rule import reset_pricing_rule_details
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.controllers.sales_and_purchase_return import make_return_doc
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.get_item_details import apply_price_list, get_item_details
from erpnext.tests.utils import ERPNextTestSuite


class TestPricingRule(ERPNextTestSuite):
	def setUp(self):
		setup_pricing_rule_data()
		self.enterClassContext(self.change_settings("Selling Settings", validate_selling_price=0))

	def test_pricing_rule_for_discount(self):
		from frappe import MandatoryError

		from erpnext.stock.get_item_details import get_item_details

		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule",
			"apply_on": "Item Code",
			"items": [{"item_code": "_Test Item"}],
			"currency": "USD",
			"selling": 1,
			"rate_or_discount": "Discount Percentage",
			"rate": 0,
			"discount_percentage": 10,
			"company": "_Test Company",
		}
		frappe.get_doc(test_record.copy()).insert()

		args = frappe._dict(
			{
				"item_code": "_Test Item",
				"company": "_Test Company",
				"price_list": "_Test Price List",
				"currency": "INR",
				"doctype": "Sales Order",
				"conversion_rate": 1,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"order_type": "Sales",
				"customer": "_Test Customer",
				"name": None,
			}
		)
		details = get_item_details(args)
		self.assertEqual(details.get("discount_percentage"), 10)

		prule = frappe.get_doc(test_record.copy())
		prule.priority = 1
		prule.applicable_for = "Customer"
		prule.title = "_Test Pricing Rule for Customer"
		self.assertRaises(MandatoryError, prule.insert)

		prule.customer = "_Test Customer"
		prule.discount_percentage = 20
		prule.insert()
		details = get_item_details(args)
		self.assertEqual(details.get("discount_percentage"), 20)

		prule = frappe.get_doc(test_record.copy())
		prule.apply_on = "Item Group"
		prule.items = []
		prule.append("item_groups", {"item_group": "All Item Groups"})
		prule.title = "_Test Pricing Rule for Item Group"
		prule.discount_percentage = 15
		prule.insert()

		args.customer = "_Test Customer 1"
		details = get_item_details(args)
		self.assertEqual(details.get("discount_percentage"), 10)

		prule = frappe.get_doc(test_record.copy())
		prule.applicable_for = "Campaign"
		prule.campaign = "_Test Campaign"
		prule.title = "_Test Pricing Rule for Campaign"
		prule.discount_percentage = 5
		prule.priority = 8
		prule.insert()

		args.campaign = "_Test Campaign"
		details = get_item_details(args)
		self.assertEqual(details.get("discount_percentage"), 5)

		frappe.db.set_value(
			"Pricing Rule", {"campaign": "_Test Campaign"}, "priority", None, update_modified=False
		)
		from erpnext.accounts.doctype.pricing_rule.utils import MultiplePricingRuleConflict

		self.assertRaises(MultiplePricingRuleConflict, get_item_details, args)

		args.item_code = "_Test Item 2"
		details = get_item_details(args)
		self.assertEqual(details.get("discount_percentage"), 15)

	def test_campaign_pricing_rule_applies_to_transaction_utm_campaign(self):
		from erpnext.selling.doctype.quotation.test_quotation import make_quotation

		frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "_Test Pricing Rule for UTM Campaign",
				"apply_on": "Item Code",
				"items": [{"item_code": "_Test Item"}],
				"selling": 1,
				"applicable_for": "Campaign",
				"campaign": "_Test Campaign",
				"rate_or_discount": "Discount Percentage",
				"discount_percentage": 10,
				"company": "_Test Company",
			}
		).insert()

		frappe.get_doc(
			{
				"doctype": "Item Price",
				"price_list": "Standard Selling",
				"item_code": "_Test Item",
				"price_list_rate": 100,
			}
		).insert()

		quotation = make_quotation(do_not_save=1)
		quotation.utm_campaign = "_Test Campaign"
		quotation.insert()

		self.assertEqual(quotation.items[0].discount_percentage, 10)

	def test_pricing_rule_for_margin(self):
		from erpnext.stock.get_item_details import get_item_details

		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule",
			"apply_on": "Item Code",
			"items": [
				{
					"item_code": "_Test FG Item 2",
				}
			],
			"selling": 1,
			"currency": "USD",
			"rate_or_discount": "Discount Percentage",
			"rate": 0,
			"margin_type": "Percentage",
			"margin_rate_or_amount": 10,
			"company": "_Test Company",
		}
		frappe.get_doc(test_record.copy()).insert()

		item_price = frappe.get_doc(
			{
				"doctype": "Item Price",
				"price_list": "_Test Price List 2",
				"item_code": "_Test FG Item 2",
				"price_list_rate": 100,
			}
		)

		item_price.insert(ignore_permissions=True)

		args = frappe._dict(
			{
				"item_code": "_Test FG Item 2",
				"company": "_Test Company",
				"price_list": "_Test Price List",
				"currency": "INR",
				"doctype": "Sales Order",
				"conversion_rate": 1,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"order_type": "Sales",
				"customer": "_Test Customer",
				"name": None,
			}
		)
		details = get_item_details(args)
		self.assertEqual(details.get("margin_type"), "Percentage")
		self.assertEqual(details.get("margin_rate_or_amount"), 10)

	def test_mixed_conditions_for_item_group(self):
		for item in ["Mixed Cond Item 1", "Mixed Cond Item 2"]:
			make_item(item, {"item_group": "Products"})
			make_item_price(item, "_Test Price List", 100)

		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule for Item Group",
			"apply_on": "Item Group",
			"item_groups": [
				{
					"item_group": "Products",
				},
				{
					"item_group": "_Test Item Group",
				},
			],
			"selling": 1,
			"mixed_conditions": 1,
			"currency": "USD",
			"rate_or_discount": "Discount Percentage",
			"discount_percentage": 10,
			"applicable_for": "Customer Group",
			"customer_group": "All Customer Groups",
			"company": "_Test Company",
		}
		frappe.get_doc(test_record.copy()).insert()

		args = frappe._dict(
			{
				"item_code": "Mixed Cond Item 1",
				"item_group": "Products",
				"company": "_Test Company",
				"price_list": "_Test Price List",
				"currency": "INR",
				"doctype": "Sales Order",
				"conversion_rate": 1,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"order_type": "Sales",
				"customer": "_Test Customer",
				"customer_group": "_Test Customer Group",
				"name": None,
			}
		)
		details = get_item_details(args)
		self.assertEqual(details.get("discount_percentage"), 10)

	def test_unset_group_condition(self):
		"""
		If args are not set for group condition, then pricing rule should not be applied.
		"""
		from erpnext.stock.get_item_details import get_item_details

		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule",
			"apply_on": "Item Code",
			"items": [{"item_code": "_Test Item"}],
			"currency": "USD",
			"selling": 1,
			"rate_or_discount": "Discount Percentage",
			"rate": 0,
			"discount_percentage": 10,
			"applicable_for": "Territory",
			"territory": "All Territories",
			"company": "_Test Company",
		}
		frappe.get_doc(test_record.copy()).insert()
		args = frappe._dict(
			{
				"item_code": "_Test Item",
				"company": "_Test Company",
				"price_list": "_Test Price List",
				"currency": "INR",
				"doctype": "Sales Order",
				"conversion_rate": 1,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"order_type": "Sales",
				"customer": "_Test Customer",
				"name": None,
			}
		)

		# without territory in customer
		customer = frappe.get_doc("Customer", "_Test Customer")
		territory = customer.territory

		customer.territory = None
		customer.save()

		details = get_item_details(args)
		self.assertEqual(details.get("discount_percentage"), 0)

		customer.territory = territory
		customer.save()

	def test_pricing_rule_for_variants(self):
		from erpnext.stock.get_item_details import get_item_details

		if not frappe.db.exists("Item", "Test Variant PRT"):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": "Test Variant PRT",
					"item_name": "Test Variant PRT",
					"description": "Test Variant PRT",
					"item_group": "_Test Item Group",
					"is_stock_item": 1,
					"variant_of": "_Test Variant Item",
					"default_warehouse": "_Test Warehouse - _TC",
					"stock_uom": "_Test UOM",
					"attributes": [{"attribute": "Test Size", "attribute_value": "Medium"}],
				}
			).insert()

		frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "_Test Pricing Rule 1",
				"apply_on": "Item Code",
				"currency": "USD",
				"items": [
					{
						"item_code": "_Test Variant Item",
					}
				],
				"selling": 1,
				"rate_or_discount": "Discount Percentage",
				"rate": 0,
				"discount_percentage": 7.5,
				"company": "_Test Company",
			}
		).insert()

		args = frappe._dict(
			{
				"item_code": "Test Variant PRT",
				"company": "_Test Company",
				"price_list": "_Test Price List",
				"currency": "INR",
				"doctype": "Sales Order",
				"conversion_rate": 1,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"order_type": "Sales",
				"customer": "_Test Customer",
				"name": None,
			}
		)

		details = get_item_details(args)
		self.assertEqual(details.get("discount_percentage"), 7.5)

		# add a new pricing rule for that item code, it should take priority
		frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "_Test Pricing Rule 2",
				"apply_on": "Item Code",
				"items": [
					{
						"item_code": "Test Variant PRT",
					}
				],
				"currency": "USD",
				"selling": 1,
				"rate_or_discount": "Discount Percentage",
				"rate": 0,
				"discount_percentage": 17.5,
				"priority": 1,
				"company": "_Test Company",
			}
		).insert()

		details = get_item_details(args)
		self.assertEqual(details.get("discount_percentage"), 17.5)

	def test_pricing_rule_with_template_and_its_variant(self):
		if not frappe.db.exists("Item", "Test Variant PRT"):
			variant = frappe.new_doc("Item")
			variant.item_code = "Test Variant PRT"
			variant.item_name = "Test Variant PRT"
			variant.item_group = "_Test Item Group"
			variant.is_stock_item = 1
			variant.variant_of = "_Test Variant Item"
			variant.stock_uom = "_Test UOM"
			variant.append("attributes", {"attribute": "Test Size", "attribute_value": "Medium"})
			variant.insert()

		rule = frappe.new_doc("Pricing Rule")
		rule.title = "_Test Pricing Rule Template Variant"
		rule.apply_on = "Item Code"
		rule.currency = "USD"
		rule.selling = 1
		rule.rate_or_discount = "Discount Percentage"
		rule.discount_percentage = 10
		rule.company = "_Test Company"
		rule.append("items", {"item_code": "_Test Variant Item"})
		rule.append("items", {"item_code": "Test Variant PRT"})

		self.assertRaises(frappe.ValidationError, rule.insert)

	def test_pricing_rule_for_stock_qty(self):
		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"selling": 1,
			"rate_or_discount": "Discount Percentage",
			"rate": 0,
			"min_qty": 5,
			"max_qty": 7,
			"discount_percentage": 17.5,
			"company": "_Test Company",
		}
		frappe.get_doc(test_record.copy()).insert()

		if not frappe.db.get_value("UOM Conversion Detail", {"parent": "_Test Item", "uom": "box"}):
			item = frappe.get_doc("Item", "_Test Item")
			item.append("uoms", {"uom": "Box", "conversion_factor": 5})
			item.save(ignore_permissions=True)

		# With pricing rule
		so = make_sales_order(item_code="_Test Item", qty=1, uom="Box", do_not_submit=True)
		so.items[0].price_list_rate = 100
		so.submit()
		so = frappe.get_doc("Sales Order", so.name)
		self.assertEqual(so.items[0].discount_percentage, 17.5)
		self.assertEqual(so.items[0].rate, 82.5)

		# Without pricing rule
		so = make_sales_order(item_code="_Test Item", qty=2, uom="Box", do_not_submit=True)
		so.items[0].price_list_rate = 100
		so.submit()
		so = frappe.get_doc("Sales Order", so.name)
		self.assertEqual(so.items[0].discount_percentage, 0)
		self.assertEqual(so.items[0].rate, 100)

	def test_pricing_rule_min_qty_with_conversion_factor_float_precision(self):
		item = make_box_item_with_pricing_rule(min_qty=57)

		details = get_box_item_details(item.name)

		self.assertEqual(details.discount_percentage, 10)
		self.assertEqual(details.stock_qty, 57)

	def test_pricing_rule_min_amount_with_conversion_factor_float_precision(self):
		# 0.57 Box at 10000 is 5699.999999999999
		item = make_box_item_with_pricing_rule(min_amt=5700)

		details = get_box_item_details(item.name)

		self.assertEqual(details.discount_percentage, 10)

	def test_pricing_rule_max_qty_in_rule_uom_with_conversion_factor_float_precision(self):
		item = make_box_item_with_pricing_rule(uom="Box", min_qty=0.5, max_qty=0.57)

		details = get_box_item_details(item.name)

		self.assertEqual(details.discount_percentage, 10)

	def test_price_list_applies_min_qty_pricing_rule_with_conversion_factor_float_precision(self):
		item = make_box_item_with_pricing_rule(min_qty=57)

		result = apply_price_list(
			frappe._dict(
				company="_Test Company",
				price_list="_Test Price List",
				currency="INR",
				doctype="Sales Order",
				conversion_rate=1,
				price_list_currency="INR",
				plc_conversion_rate=1,
				customer="_Test Customer",
				transaction_date=today(),
				items=[
					frappe._dict(
						doctype="Sales Order Item",
						item_code=item.name,
						uom="Box",
						conversion_factor=100,
						qty=0.57,
					)
				],
			)
		)

		self.assertEqual(result["children"][0].discount_percentage, 10)

	def test_pricing_rule_with_margin_and_discount(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		make_pricing_rule(
			selling=1, margin_type="Percentage", margin_rate_or_amount=10, discount_percentage=10
		)
		si = create_sales_invoice(do_not_save=True)
		si.items[0].price_list_rate = 1000
		si.payment_schedule = []
		si.insert(ignore_permissions=True)

		item = si.items[0]
		self.assertEqual(item.margin_rate_or_amount, 10)
		self.assertEqual(item.rate_with_margin, 1100)
		self.assertEqual(item.discount_percentage, 10)
		self.assertEqual(item.discount_amount, 110)
		self.assertEqual(item.rate, 990)

	def test_pricing_rule_with_margin_and_discount_amount(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		make_pricing_rule(
			selling=1,
			margin_type="Percentage",
			margin_rate_or_amount=10,
			rate_or_discount="Discount Amount",
			discount_amount=110,
		)
		si = create_sales_invoice(do_not_save=True)
		si.items[0].price_list_rate = 1000
		si.payment_schedule = []
		si.insert(ignore_permissions=True)

		item = si.items[0]
		self.assertEqual(item.margin_rate_or_amount, 10)
		self.assertEqual(item.rate_with_margin, 1100)
		self.assertEqual(item.discount_amount, 110)
		self.assertEqual(item.rate, 990)

	def test_typed_rate_stays_when_no_pricing_rule_is_applied(self):
		# A coupon based rule without its coupon is considered but not applied: the row holds "[]".
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		pricing_rule = make_pricing_rule(selling=1, discount_percentage=10)
		pricing_rule.db_set("coupon_code_based", 1)

		si = create_sales_invoice(do_not_save=True)
		si.items[0].price_list_rate = 100
		si.items[0].rate = 120
		si.payment_schedule = []
		si.insert(ignore_permissions=True)
		self.assertEqual(si.items[0].rate, 120)

		si.save()
		si.submit()
		self.assertEqual(si.items[0].rate, 120)
		self.assertEqual(si.items[0].margin_rate_or_amount, 20)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_pricing_rule_for_product_discount_on_same_item(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"selling": 1,
			"rate_or_discount": "Discount Percentage",
			"rate": 0,
			"min_qty": 0,
			"max_qty": 7,
			"discount_percentage": 17.5,
			"price_or_product_discount": "Product",
			"same_item": 1,
			"free_qty": 1,
			"company": "_Test Company",
		}
		frappe.get_doc(test_record.copy()).insert()

		# With pricing rule
		so = make_sales_order(item_code="_Test Item", qty=1)
		so.load_from_db()
		self.assertEqual(so.items[1].is_free_item, 1)
		self.assertEqual(so.items[1].item_code, "_Test Item")

		# The form drops the free row that a rule reset names.
		details = reset_pricing_rule_details(
			so.items[0].pricing_rules, frappe._dict(), item_code="_Test Item"
		)
		self.assertEqual(details.remove_free_item, "_Test Item")

	def test_pricing_rule_for_product_discount_on_different_item(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"selling": 1,
			"rate_or_discount": "Discount Percentage",
			"rate": 0,
			"min_qty": 0,
			"max_qty": 7,
			"discount_percentage": 17.5,
			"price_or_product_discount": "Product",
			"same_item": 0,
			"free_item": "_Test Item 2",
			"free_qty": 1,
			"company": "_Test Company",
		}
		frappe.get_doc(test_record.copy()).insert()

		# With pricing rule
		so = make_sales_order(item_code="_Test Item", qty=1)
		so.load_from_db()
		self.assertEqual(so.items[1].is_free_item, 1)
		self.assertEqual(so.items[1].item_code, "_Test Item 2")

	def test_dont_enforce_free_item_qty(self):
		# this test is only for testing non-enforcement as all other tests in this file already test with enforcement
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"selling": 1,
			"rate_or_discount": "Discount Percentage",
			"rate": 0,
			"min_qty": 0,
			"max_qty": 7,
			"discount_percentage": 17.5,
			"price_or_product_discount": "Product",
			"same_item": 0,
			"free_item": "_Test Item 2",
			"free_qty": 1,
			"company": "_Test Company",
		}
		pricing_rule = frappe.get_doc(test_record.copy()).insert()

		# With enforcement
		so = make_sales_order(item_code="_Test Item", qty=1, do_not_submit=True)
		self.assertEqual(so.items[1].is_free_item, 1)
		self.assertEqual(so.items[1].item_code, "_Test Item 2")

		# Test 1 : Saving a document with an item with pricing list without it's corresponding free item will cause it the free item to be refetched on save
		so.items.pop(1)
		so.save()
		so.reload()
		self.assertEqual(len(so.items), 2)

		# Without enforcement
		pricing_rule.dont_enforce_free_item_qty = 1
		pricing_rule.save()

		# Test 2 : Deleted free item will not be fetched again on save without enforcement
		so.items.pop(1)
		so.save()
		so.reload()
		self.assertEqual(len(so.items), 1)

	def test_cumulative_pricing_rule(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Cumulative Pricing Rule")
		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Cumulative Pricing Rule",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"is_cumulative": 1,
			"selling": 1,
			"applicable_for": "Customer",
			"customer": "_Test Customer",
			"rate_or_discount": "Discount Percentage",
			"rate": 0,
			"min_amt": 0,
			"max_amt": 10000,
			"discount_percentage": 17.5,
			"price_or_product_discount": "Price",
			"company": "_Test Company",
			"valid_from": frappe.utils.nowdate(),
			"valid_upto": frappe.utils.nowdate(),
		}
		frappe.get_doc(test_record.copy()).insert()

		args = frappe._dict(
			{
				"item_code": "_Test Item",
				"company": "_Test Company",
				"price_list": "_Test Price List",
				"currency": "INR",
				"doctype": "Sales Invoice",
				"conversion_rate": 1,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"order_type": "Sales",
				"customer": "_Test Customer",
				"name": None,
				"transaction_date": frappe.utils.nowdate(),
			}
		)
		details = get_item_details(args)

		self.assertTrue(details)

	def test_condition_filters_item_rule_before_group_rule_selection(self):
		group = frappe.get_doc(doctype="Item Group", item_group_name="_Test Conditional Pricing Group")
		group.insert()
		item = make_item("_Test Conditional Pricing Item", {"item_group": group.name, "is_stock_item": 0})
		group_rule = frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "_Test Conditional Group Rule",
				"company": "_Test Company",
				"selling": 1,
				"apply_on": "Item Group",
				"item_groups": [{"item_group": group.name}],
				"currency": "INR",
				"price_or_product_discount": "Price",
				"rate_or_discount": "Discount Percentage",
				"discount_percentage": 10,
				"apply_multiple_pricing_rules": 1,
				"has_priority": 1,
				"priority": 3,
			}
		).insert()
		item_rule = frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "_Test Conditional Item Rule",
				"company": "_Test Company",
				"selling": 1,
				"apply_on": "Item Code",
				"items": [{"item_code": item.name}],
				"currency": "INR",
				"price_or_product_discount": "Price",
				"rate_or_discount": "Discount Percentage",
				"discount_percentage": 2,
				"condition": "customer == '_Test Customer 1'",
			}
		).insert()

		order = make_sales_order(
			item_code=item.name, customer="_Test Customer", price_list_rate=100, do_not_submit=True
		)
		self.assertEqual(order.items[0].rate, 90)
		self.assertEqual(frappe.parse_json(order.items[0].pricing_rules), [group_rule.name])
		order.items[0].qty = 2
		order.save()
		self.assertEqual(order.items[0].rate, 90)
		self.assertEqual(frappe.parse_json(order.items[0].pricing_rules), [group_rule.name])

		order = make_sales_order(
			item_code=item.name, customer="_Test Customer 1", price_list_rate=100, do_not_submit=True
		)
		self.assertEqual(order.items[0].rate, 98)
		self.assertEqual(frappe.parse_json(order.items[0].pricing_rules), [item_rule.name])

	def test_pricing_rule_for_condition(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")

		make_pricing_rule(
			selling=1,
			margin_type="Percentage",
			condition="customer=='_Test Customer 1' and is_return==0",
			discount_percentage=10,
		)

		# Incorrect Customer and Correct is_return value
		si = create_sales_invoice(do_not_submit=True, customer="_Test Customer 2", is_return=0)
		si.items[0].price_list_rate = 1000
		si.submit()
		item = si.items[0]
		self.assertEqual(item.rate, 100)

		# Correct Customer and Incorrect is_return value
		si = create_sales_invoice(do_not_submit=True, customer="_Test Customer 1", is_return=1, qty=-1)
		si.items[0].price_list_rate = 1000
		si.submit()
		item = si.items[0]
		self.assertEqual(item.rate, 100)

		# Correct Customer and correct is_return value
		si = create_sales_invoice(do_not_submit=True, customer="_Test Customer 1", is_return=0)
		si.items[0].price_list_rate = 1000
		si.submit()
		item = si.items[0]
		self.assertEqual(item.rate, 900)

	def test_multiple_pricing_rules(self):
		make_pricing_rule(
			discount_percentage=20,
			selling=1,
			priority=1,
			apply_multiple_pricing_rules=1,
			title="_Test Pricing Rule 1",
		)
		make_pricing_rule(
			discount_percentage=10,
			selling=1,
			title="_Test Pricing Rule 2",
			priority=2,
			apply_multiple_pricing_rules=1,
		)
		si = create_sales_invoice(do_not_submit=True, customer="_Test Customer 1", qty=1)
		self.assertEqual(si.items[0].discount_percentage, 30)
		si.delete()

		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 1")
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 2")

	def test_multiple_pricing_rules_with_apply_discount_on_discounted_rate(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")

		make_pricing_rule(
			discount_percentage=20,
			selling=1,
			priority=1,
			apply_multiple_pricing_rules=1,
			title="_Test Pricing Rule 1",
		)
		make_pricing_rule(
			discount_percentage=10,
			selling=1,
			priority=2,
			apply_discount_on_rate=1,
			title="_Test Pricing Rule 2",
			apply_multiple_pricing_rules=1,
		)

		si = create_sales_invoice(do_not_submit=True, customer="_Test Customer 1", qty=1)
		self.assertEqual(si.items[0].discount_percentage, 28)
		si.delete()

		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 1")
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 2")

	def test_item_price_with_pricing_rule(self):
		item = make_item("Water Flask")
		make_item_price("Water Flask", "_Test Price List", 100)

		pricing_rule_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Water Flask Rule",
			"apply_on": "Item Code",
			"items": [
				{
					"item_code": "Water Flask",
				}
			],
			"selling": 1,
			"currency": "INR",
			"rate_or_discount": "Rate",
			"rate": 0,
			"margin_type": "Percentage",
			"margin_rate_or_amount": 2,
			"company": "_Test Company",
		}
		rule = frappe.get_doc(pricing_rule_record)
		rule.insert()

		si = create_sales_invoice(do_not_save=True, item_code="Water Flask")
		si.selling_price_list = "_Test Price List"
		si.save()

		# If rate in Rule is 0, give preference to Item Price if it exists
		self.assertEqual(si.items[0].price_list_rate, 100)
		self.assertEqual(si.items[0].margin_rate_or_amount, 2)
		self.assertEqual(si.items[0].rate_with_margin, 102)
		self.assertEqual(si.items[0].rate, 102)

		si.delete()
		rule.delete()
		frappe.get_doc("Item Price", {"item_code": "Water Flask"}).delete()
		item.delete()

	def test_item_price_with_blank_uom_pricing_rule(self):
		properties = {
			"item_code": "Item Blank UOM",
			"stock_uom": "Nos",
			"sales_uom": "Box",
			"uoms": [dict(uom="Box", conversion_factor=10)],
		}
		item = make_item(properties=properties)

		make_item_price("Item Blank UOM", "_Test Price List", 100)

		pricing_rule_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Item Blank UOM Rule",
			"apply_on": "Item Code",
			"items": [
				{
					"item_code": "Item Blank UOM",
				}
			],
			"selling": 1,
			"currency": "INR",
			"rate_or_discount": "Rate",
			"rate": 101,
			"company": "_Test Company",
		}
		rule = frappe.get_doc(pricing_rule_record)
		rule.insert()

		si = create_sales_invoice(
			do_not_save=True, item_code="Item Blank UOM", uom="Box", conversion_factor=10
		)
		si.selling_price_list = "_Test Price List"
		si.save()

		# If UOM is blank consider it as stock UOM and apply pricing_rule on all UOM.
		# rate is 101, Selling UOM is Box that have conversion_factor of 10 so 101 * 10 = 1010
		self.assertEqual(si.items[0].price_list_rate, 1010)
		self.assertEqual(si.items[0].rate, 1010)

		si.delete()

		si = create_sales_invoice(do_not_save=True, item_code="Item Blank UOM", uom="Nos")
		si.selling_price_list = "_Test Price List"
		si.save()

		# UOM is blank so consider it as stock UOM and apply pricing_rule on all UOM.
		# rate is 101, Selling UOM is Nos that have conversion_factor of 1 so 101 * 1 = 101
		self.assertEqual(si.items[0].price_list_rate, 101)
		self.assertEqual(si.items[0].rate, 101)

		si.delete()
		rule.delete()
		frappe.get_doc("Item Price", {"item_code": "Item Blank UOM"}).delete()

		item.delete()

	def test_item_price_with_selling_uom_pricing_rule(self):
		properties = {
			"item_code": "Item UOM other than Stock",
			"stock_uom": "Nos",
			"sales_uom": "Box",
			"uoms": [dict(uom="Box", conversion_factor=10)],
		}
		item = make_item(properties=properties)

		make_item_price("Item UOM other than Stock", "_Test Price List", 100)

		pricing_rule_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Item UOM other than Stock Rule",
			"apply_on": "Item Code",
			"items": [
				{
					"item_code": "Item UOM other than Stock",
					"uom": "Box",
				}
			],
			"selling": 1,
			"currency": "INR",
			"rate_or_discount": "Rate",
			"rate": 101,
			"company": "_Test Company",
		}
		rule = frappe.get_doc(pricing_rule_record)
		rule.insert()

		si = create_sales_invoice(
			do_not_save=True, item_code="Item UOM other than Stock", uom="Box", conversion_factor=10
		)
		si.selling_price_list = "_Test Price List"
		si.save()

		# UOM is Box so apply pricing_rule only on Box UOM.
		# Selling UOM is Box and as both UOM are same no need to multiply by conversion_factor.
		self.assertEqual(si.items[0].price_list_rate, 101)
		self.assertEqual(si.items[0].rate, 101)

		si.delete()

		si = create_sales_invoice(do_not_save=True, item_code="Item UOM other than Stock", uom="Nos")
		si.selling_price_list = "_Test Price List"
		si.save()

		# UOM is Box so pricing_rule won't apply as selling_uom is Nos.
		# As Pricing Rule is not applied price of 100 will be fetched from Item Price List.
		self.assertEqual(si.items[0].price_list_rate, 100)
		self.assertEqual(si.items[0].rate, 100)

		si.delete()
		rule.delete()
		frappe.get_doc("Item Price", {"item_code": "Item UOM other than Stock"}).delete()

		item.delete()

	def test_item_group_price_with_blank_uom_pricing_rule(self):
		group = frappe.get_doc(doctype="Item Group", item_group_name="_Test Pricing Rule Item Group")
		group.save()
		properties = {
			"item_code": "Item with Group Blank UOM",
			"item_group": "_Test Pricing Rule Item Group",
			"stock_uom": "Nos",
			"sales_uom": "Box",
			"uoms": [dict(uom="Box", conversion_factor=10)],
		}
		item = make_item(properties=properties)

		make_item_price("Item with Group Blank UOM", "_Test Price List", 100)

		pricing_rule_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Item with Group Blank UOM Rule",
			"apply_on": "Item Group",
			"item_groups": [
				{
					"item_group": "_Test Pricing Rule Item Group",
				}
			],
			"selling": 1,
			"currency": "INR",
			"rate_or_discount": "Rate",
			"rate": 101,
			"company": "_Test Company",
		}
		rule = frappe.get_doc(pricing_rule_record)
		rule.insert()

		si = create_sales_invoice(
			do_not_save=True, item_code="Item with Group Blank UOM", uom="Box", conversion_factor=10
		)
		si.selling_price_list = "_Test Price List"
		si.save()

		# If UOM is blank consider it as stock UOM and apply pricing_rule on all UOM.
		# rate is 101, Selling UOM is Box that have conversion_factor of 10 so 101 * 10 = 1010
		self.assertEqual(si.items[0].price_list_rate, 1010)
		self.assertEqual(si.items[0].rate, 1010)

		si.delete()

		si = create_sales_invoice(do_not_save=True, item_code="Item with Group Blank UOM", uom="Nos")
		si.selling_price_list = "_Test Price List"
		si.save()

		# UOM is blank so consider it as stock UOM and apply pricing_rule on all UOM.
		# rate is 101, Selling UOM is Nos that have conversion_factor of 1 so 101 * 1 = 101
		self.assertEqual(si.items[0].price_list_rate, 101)
		self.assertEqual(si.items[0].rate, 101)

		si.delete()
		rule.delete()
		frappe.get_doc("Item Price", {"item_code": "Item with Group Blank UOM"}).delete()
		item.delete()
		group.delete()

	def test_item_group_price_with_selling_uom_pricing_rule(self):
		group = frappe.get_doc(doctype="Item Group", item_group_name="_Test Pricing Rule Item Group UOM")
		group.save()
		properties = {
			"item_code": "Item with Group UOM other than Stock",
			"item_group": "_Test Pricing Rule Item Group UOM",
			"stock_uom": "Nos",
			"sales_uom": "Box",
			"uoms": [dict(uom="Box", conversion_factor=10)],
		}
		item = make_item(properties=properties)

		make_item_price("Item with Group UOM other than Stock", "_Test Price List", 100)

		pricing_rule_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Item with Group UOM other than Stock Rule",
			"apply_on": "Item Group",
			"item_groups": [
				{
					"item_group": "_Test Pricing Rule Item Group UOM",
					"uom": "Box",
				}
			],
			"selling": 1,
			"currency": "INR",
			"rate_or_discount": "Rate",
			"rate": 101,
			"company": "_Test Company",
		}
		rule = frappe.get_doc(pricing_rule_record)
		rule.insert()

		si = create_sales_invoice(
			do_not_save=True,
			item_code="Item with Group UOM other than Stock",
			uom="Box",
			conversion_factor=10,
		)
		si.selling_price_list = "_Test Price List"
		si.save()

		# UOM is Box so apply pricing_rule only on Box UOM.
		# Selling UOM is Box and as both UOM are same no need to multiply by conversion_factor.
		self.assertEqual(si.items[0].price_list_rate, 101)
		self.assertEqual(si.items[0].rate, 101)

		si.delete()

		si = create_sales_invoice(
			do_not_save=True, item_code="Item with Group UOM other than Stock", uom="Nos"
		)
		si.selling_price_list = "_Test Price List"
		si.save()

		# UOM is Box so pricing_rule won't apply as selling_uom is Nos.
		# As Pricing Rule is not applied price of 100 will be fetched from Item Price List.
		self.assertEqual(si.items[0].price_list_rate, 100)
		self.assertEqual(si.items[0].rate, 100)

		si.delete()
		rule.delete()
		frappe.get_doc("Item Price", {"item_code": "Item with Group UOM other than Stock"}).delete()
		item.delete()
		group.delete()

	def test_parent_item_group_uom_rate_rule_on_submit(self):
		parent_group = frappe.get_doc(
			doctype="Item Group", item_group_name="_Test Pricing Rule Parent Group UOM", is_group=1
		).insert()
		frappe.get_doc(
			doctype="Item Group",
			item_group_name="_Test Pricing Rule Child Group UOM",
			parent_item_group=parent_group.name,
		).insert()
		make_item(
			"Item with Parent Group UOM Rule",
			{
				"item_group": "_Test Pricing Rule Child Group UOM",
				"stock_uom": "Nos",
				"uoms": [dict(uom="Box", conversion_factor=10)],
			},
		)
		frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "_Test Parent Item Group UOM Rule",
				"apply_on": "Item Group",
				"item_groups": [{"item_group": parent_group.name, "uom": "Box"}],
				"selling": 1,
				"currency": "INR",
				"rate_or_discount": "Rate",
				"rate": 101,
				"company": "_Test Company",
			}
		).insert()

		si = create_sales_invoice(
			item_code="Item with Parent Group UOM Rule", uom="Box", conversion_factor=10, do_not_submit=True
		)
		self.assertEqual(si.items[0].rate, 101)

		si.submit()
		si.reload()
		self.assertEqual(si.items[0].price_list_rate, 101)
		self.assertEqual(si.items[0].rate, 101)

	def test_uom_rate_rule_rows_keep_their_own_uom_on_submit(self):
		for item_code in ("Item with Box UOM Rule Row", "Item with Blank UOM Rule Row"):
			make_item(item_code, {"stock_uom": "Nos", "uoms": [dict(uom="Box", conversion_factor=10)]})

		frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "_Test Box and Blank UOM Rule",
				"apply_on": "Item Code",
				"items": [
					{"item_code": "Item with Box UOM Rule Row", "uom": "Box"},
					{"item_code": "Item with Blank UOM Rule Row"},
				],
				"selling": 1,
				"currency": "INR",
				"rate_or_discount": "Rate",
				"rate": 101,
				"company": "_Test Company",
			}
		).insert()

		si = create_sales_invoice(
			item_code="Item with Box UOM Rule Row", uom="Box", conversion_factor=10, do_not_save=True
		)
		si.append(
			"items",
			{**si.items[0].as_dict(no_default_fields=True), "item_code": "Item with Blank UOM Rule Row"},
		)
		si.insert()
		si.submit()
		si.reload()

		self.assertEqual(si.items[0].rate, 101)
		self.assertEqual(si.items[1].rate, 1010)

	def test_pricing_rule_for_different_currency(self):
		make_item("Test Sanitizer Item")

		pricing_rule_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Sanitizer Rule",
			"apply_on": "Item Code",
			"items": [
				{
					"item_code": "Test Sanitizer Item",
				}
			],
			"selling": 1,
			"currency": "INR",
			"rate_or_discount": "Rate",
			"rate": 0,
			"priority": 2,
			"margin_type": "Percentage",
			"margin_rate_or_amount": 0.0,
			"company": "_Test Company",
		}

		rule = frappe.get_doc(pricing_rule_record)
		rule.rate_or_discount = "Rate"
		rule.rate = 100.0
		rule.insert()

		rule1 = frappe.get_doc(pricing_rule_record)
		rule1.currency = "USD"
		rule1.rate_or_discount = "Rate"
		rule1.rate = 2.0
		rule1.priority = 1
		rule1.insert()

		args = frappe._dict(
			{
				"item_code": "Test Sanitizer Item",
				"company": "_Test Company",
				"price_list": "_Test Price List",
				"currency": "USD",
				"doctype": "Sales Invoice",
				"conversion_rate": 1,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"order_type": "Sales",
				"customer": "_Test Customer",
				"name": None,
				"transaction_date": frappe.utils.nowdate(),
			}
		)

		details = get_item_details(args)
		self.assertEqual(details.price_list_rate, 2.0)

		args = frappe._dict(
			{
				"item_code": "Test Sanitizer Item",
				"company": "_Test Company",
				"price_list": "_Test Price List",
				"currency": "INR",
				"doctype": "Sales Invoice",
				"conversion_rate": 1,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"order_type": "Sales",
				"customer": "_Test Customer",
				"name": None,
				"transaction_date": frappe.utils.nowdate(),
			}
		)

		details = get_item_details(args)
		self.assertEqual(details.price_list_rate, 100.0)

	def test_pricing_rule_for_transaction(self):
		make_item("Water Flask 1")
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		make_pricing_rule(
			selling=1,
			min_qty=5,
			price_or_product_discount="Product",
			apply_on="Transaction",
			free_item="Water Flask 1",
			free_qty=1,
			free_item_rate=10,
		)

		si = create_sales_invoice(qty=5, do_not_submit=True)
		self.assertEqual(len(si.items), 2)
		self.assertEqual(si.items[1].rate, 10)

		si1 = create_sales_invoice(qty=2, do_not_submit=True)
		self.assertEqual(len(si1.items), 1)

		for doc in [si, si1]:
			doc.delete()

	def test_pricing_rule_for_transaction_with_condition(self):
		make_item("PR Transaction Condition")
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		make_pricing_rule(
			selling=1,
			min_qty=0,
			price_or_product_discount="Product",
			apply_on="Transaction",
			free_item="PR Transaction Condition",
			free_qty=1,
			free_item_rate=10,
			condition="customer=='_Test Customer 1'",
		)

		si = create_sales_invoice(qty=5, customer="_Test Customer 1", do_not_submit=True)
		self.assertEqual(len(si.items), 2)
		self.assertEqual(si.items[1].rate, 10)

		si1 = create_sales_invoice(qty=5, customer="_Test Customer 2", do_not_submit=True)
		self.assertEqual(len(si1.items), 1)

		for doc in [si, si1]:
			doc.delete()

	def test_transaction_discount_removed_when_pricing_rule_is_not_applicable(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		pricing_rule = make_pricing_rule(
			selling=1,
			apply_on="Transaction",
			price_or_product_discount="Price",
			discount_percentage=4,
		)

		si = create_sales_invoice(qty=5, rate=100, do_not_submit=True)
		self.assertEqual(si.additional_discount_percentage, 4)
		self.assertEqual(si.discount_amount, 20)

		pricing_rule.valid_from = add_days(si.posting_date, -10)
		pricing_rule.valid_upto = add_days(si.posting_date, -1)
		pricing_rule.save()

		si.reload()
		si.items[0].qty = 6
		frappe.clear_messages()
		si.save()
		self.assertEqual(si.additional_discount_percentage, 0)
		self.assertEqual(si.discount_amount, 0)
		self.assertEqual(si.grand_total, 600)
		self.assertEqual(sum(d.payment_amount for d in si.payment_schedule), si.grand_total)
		self.assertTrue(any(d.get("title") == "Discount Removed" for d in frappe.get_message_log()))

		# discount entered by the user after the rule is no longer applicable is retained
		si.additional_discount_percentage = 2
		si.save()
		si.items[0].qty = 5
		si.save()
		self.assertEqual(si.additional_discount_percentage, 2)
		self.assertEqual(si.discount_amount, 10)

		si.delete()

	def test_payment_schedule_updated_on_transaction_discount_removal(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		pricing_rule = make_pricing_rule(
			selling=1,
			apply_on="Transaction",
			price_or_product_discount="Price",
			discount_percentage=4,
		)

		si = create_sales_invoice(qty=5, rate=100, do_not_save=True)
		si.payment_terms_template = "_Test Payment Term Template"
		si.insert()
		self.assertEqual(si.grand_total, 480)
		self.assertEqual([d.payment_amount for d in si.payment_schedule], [240, 240])

		pricing_rule.valid_from = add_days(si.posting_date, -10)
		pricing_rule.valid_upto = add_days(si.posting_date, -1)
		pricing_rule.save()

		si.reload()
		si.submit()
		self.assertEqual(si.discount_amount, 0)
		self.assertEqual(si.grand_total, 500)
		self.assertEqual([d.payment_amount for d in si.payment_schedule], [250, 250])

		payment_schedule = frappe.get_all(
			"Payment Schedule", filters={"parent": si.name}, pluck="payment_amount", order_by="idx"
		)
		self.assertEqual(payment_schedule, [250, 250])

	def test_manual_transaction_discount_retained_with_expired_pricing_rule(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		pricing_rule = make_pricing_rule(
			selling=1,
			apply_on="Transaction",
			price_or_product_discount="Price",
			discount_percentage=4,
		)
		pricing_rule.valid_from = add_days(today(), -10)
		pricing_rule.valid_upto = add_days(today(), -1)
		pricing_rule.save()

		# manual discount matching the expired rule is not removed
		si = create_sales_invoice(qty=5, rate=100, do_not_submit=True)
		si.additional_discount_percentage = 4
		si.save()
		si.reload()
		si.items[0].qty = 6
		si.save()
		self.assertEqual(si.additional_discount_percentage, 4)
		self.assertEqual(si.grand_total, 576)

		si.submit()
		self.assertEqual(si.additional_discount_percentage, 4)

	def test_coupon_transaction_discount_without_tracking(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		pricing_rule = make_pricing_rule(
			selling=1,
			apply_on="Transaction",
			price_or_product_discount="Price",
			discount_percentage=50,
		)
		pricing_rule.coupon_code_based = 1
		pricing_rule.apply_discount_on = "Grand Total"
		pricing_rule.save()
		coupon = frappe.get_doc(
			{
				"doctype": "Coupon Code",
				"coupon_name": "_Test Legacy Transaction Coupon",
				"coupon_code": "LEGACYTRANSACTION",
				"pricing_rule": pricing_rule.name,
			}
		).insert()

		for discount_percentage, discount_amount in [(50, 0), (0, 100)]:
			pricing_rule.rate_or_discount = (
				"Discount Percentage" if discount_percentage else "Discount Amount"
			)
			pricing_rule.discount_percentage = discount_percentage
			pricing_rule.discount_amount = discount_amount
			pricing_rule.save()

			# An unused coupon must not change a manual discount or its basis.
			si = create_sales_invoice(qty=3, rate=1000, do_not_save=True)
			si.apply_discount_on = "Net Total"
			si.additional_discount_percentage = 20
			si.insert()
			si.reload()
			self.assertEqual(si.additional_discount_percentage, 20)
			self.assertEqual(si.discount_amount, 600)
			self.assertEqual(si.apply_discount_on, "Net Total")

			for manual_discount in [None, 200]:
				with self.subTest(discount_percentage=discount_percentage, manual_discount=manual_discount):
					si = create_sales_invoice(qty=3, rate=1000, do_not_save=True)
					si.coupon_code = coupon.name
					# Reproduce invoices saved before transaction rules were tracked.
					with patch("erpnext.accounts.doctype.pricing_rule.utils.set_transaction_pricing_rules"):
						si.insert()
					si.reload()
					self.assertFalse(si.pricing_rules)
					self.assertEqual(si.discount_amount, 1500 if discount_percentage else 100)

					si.coupon_code = None
					if manual_discount is not None:
						si.additional_discount_percentage = 0
						si.discount_amount = manual_discount
					si.save()
					si.reload()
					self.assertEqual(si.additional_discount_percentage, 0)
					self.assertEqual(si.discount_amount, manual_discount or 0)
					self.assertEqual(si.grand_total, 3000 - (manual_discount or 0))
					self.assertEqual(sum(d.payment_amount for d in si.payment_schedule), si.grand_total)

		# Selecting an inapplicable coupon does not make a manual discount belong to that rule.
		for apply_on in ["Transaction", "Item Code"]:
			pricing_rule.apply_on = apply_on
			pricing_rule.min_qty = 10 if apply_on == "Transaction" else 0
			if apply_on == "Item Code":
				pricing_rule.append("items", {"item_code": "_Test Item 2"})
			pricing_rule.save()
			si = create_sales_invoice(qty=3, rate=1000, do_not_save=True)
			si.coupon_code = coupon.name
			si.apply_discount_on = "Grand Total"
			si.discount_amount = 100
			si.insert()
			si.reload()
			si.coupon_code = None
			si.save()
			si.reload()
			self.assertEqual(si.discount_amount, 100)
			self.assertEqual(si.grand_total, 2900)

	def test_transaction_discount_replaced_by_another_pricing_rule(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		pricing_rule = make_pricing_rule(
			selling=1,
			apply_on="Transaction",
			price_or_product_discount="Price",
			discount_percentage=4,
		)

		si = create_sales_invoice(qty=5, rate=100, do_not_submit=True)
		self.assertEqual(si.additional_discount_percentage, 4)

		pricing_rule.valid_from = add_days(si.posting_date, -10)
		pricing_rule.valid_upto = add_days(si.posting_date, -1)
		pricing_rule.save()

		make_pricing_rule(
			title="_Test Pricing Rule Discount Amount",
			selling=1,
			apply_on="Transaction",
			price_or_product_discount="Price",
			rate_or_discount="Discount Amount",
			discount_amount=30,
		)

		si.reload()
		si.save()
		self.assertEqual(si.additional_discount_percentage, 0)
		self.assertEqual(si.discount_amount, 30)
		self.assertEqual(si.grand_total, 470)

	def test_remove_pricing_rule(self):
		item = make_item("Water Flask")
		make_item_price("Water Flask", "_Test Price List", 100)

		pricing_rule_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Water Flask Rule",
			"apply_on": "Item Code",
			"price_or_product_discount": "Price",
			"items": [
				{
					"item_code": "Water Flask",
				}
			],
			"selling": 1,
			"currency": "INR",
			"rate_or_discount": "Discount Percentage",
			"discount_percentage": 20,
			"company": "_Test Company",
		}
		rule = frappe.get_doc(pricing_rule_record)
		rule.insert()

		si = create_sales_invoice(do_not_save=True, item_code="Water Flask")
		si.selling_price_list = "_Test Price List"
		si.save()

		self.assertEqual(si.items[0].price_list_rate, 100)
		self.assertEqual(si.items[0].discount_percentage, 20)
		self.assertEqual(si.items[0].rate, 80)

		si.ignore_pricing_rule = 1
		si.save()

		self.assertEqual(si.items[0].discount_percentage, 0)
		self.assertEqual(si.items[0].rate, 100)

		si.delete()
		rule.delete()
		frappe.get_doc("Item Price", {"item_code": "Water Flask"}).delete()
		item.delete()

	def test_multiple_pricing_rules_with_min_qty(self):
		make_pricing_rule(
			discount_percentage=20,
			selling=1,
			priority=1,
			min_qty=4,
			apply_multiple_pricing_rules=1,
			title="_Test Pricing Rule with Min Qty - 1",
		)
		make_pricing_rule(
			discount_percentage=10,
			selling=1,
			priority=2,
			min_qty=4,
			apply_multiple_pricing_rules=1,
			title="_Test Pricing Rule with Min Qty - 2",
		)

		si = create_sales_invoice(do_not_submit=True, customer="_Test Customer 1", qty=1)
		item = si.items[0]
		item.stock_qty = 1
		si.save()
		self.assertFalse(item.discount_percentage)
		item.qty = 5
		item.stock_qty = 5
		si.save()
		self.assertEqual(item.discount_percentage, 30)
		si.delete()

		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule with Min Qty - 1")
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule with Min Qty - 2")

	def test_pricing_rule_for_other_items_cond_with_amount(self):
		item = make_item("Water Flask New")
		other_item = make_item("Other Water Flask New")
		make_item_price(item.name, "_Test Price List", 100)
		make_item_price(other_item.name, "_Test Price List", 100)

		pricing_rule_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Water Flask Rule",
			"apply_on": "Item Code",
			"apply_rule_on_other": "Item Code",
			"price_or_product_discount": "Price",
			"rate_or_discount": "Discount Percentage",
			"other_item_code": other_item.name,
			"items": [
				{
					"item_code": item.name,
				}
			],
			"selling": 1,
			"currency": "INR",
			"min_amt": 200,
			"discount_percentage": 10,
			"company": "_Test Company",
		}
		rule = frappe.get_doc(pricing_rule_record)
		rule.insert()

		si = create_sales_invoice(do_not_save=True, item_code=item.name)
		si.append(
			"items",
			{
				"item_code": other_item.name,
				"item_name": other_item.item_name,
				"description": other_item.description,
				"stock_uom": other_item.stock_uom,
				"uom": other_item.stock_uom,
				"cost_center": si.items[0].cost_center,
				"expense_account": si.items[0].expense_account,
				"warehouse": si.items[0].warehouse,
				"conversion_factor": 1,
				"qty": 1,
			},
		)
		si.selling_price_list = "_Test Price List"
		si.save()

		self.assertEqual(si.items[0].discount_percentage, 0)
		self.assertEqual(si.items[1].discount_percentage, 0)

		si.items[0].qty = 2
		si.save()

		self.assertEqual(si.items[0].discount_percentage, 0)
		self.assertEqual(si.items[0].stock_qty, 2)
		self.assertEqual(si.items[0].amount, 200)
		self.assertEqual(si.items[0].price_list_rate, 100)
		self.assertEqual(si.items[1].discount_percentage, 10)

		si.delete()
		rule.delete()

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_pricing_rule_for_product_free_item_rounded_qty_and_recursion(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"selling": 1,
			"rate": 0,
			"min_qty": 3,
			"max_qty": 7,
			"price_or_product_discount": "Product",
			"same_item": 1,
			"free_qty": 1,
			"round_free_qty": 1,
			"is_recursive": 1,
			"recurse_for": 2,
			"company": "_Test Company",
		}
		frappe.get_doc(test_record.copy()).insert()

		# With pricing rule
		so = make_sales_order(item_code="_Test Item", qty=5)
		so.load_from_db()
		self.assertEqual(so.items[1].is_free_item, 1)
		self.assertEqual(so.items[1].item_code, "_Test Item")
		self.assertEqual(so.items[1].qty, 2)

		so = make_sales_order(item_code="_Test Item", qty=7)
		so.load_from_db()
		self.assertEqual(so.items[1].is_free_item, 1)
		self.assertEqual(so.items[1].item_code, "_Test Item")
		self.assertEqual(so.items[1].qty, 3)

		so = make_sales_order(item_code="_Test Item", qty=5, do_not_submit=1)
		so.items[0].qty = 1
		del so.items[-1]
		so.save()
		self.assertEqual(len(so.items), 1)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_pricing_rule_for_product_free_item_round_free_qty(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"selling": 1,
			"rate": 0,
			"min_qty": 100,
			"max_qty": 0,
			"price_or_product_discount": "Product",
			"same_item": 1,
			"free_qty": 10,
			"round_free_qty": 1,
			"is_recursive": 1,
			"recurse_for": 100,
			"company": "_Test Company",
		}
		frappe.get_doc(test_record.copy()).insert()

		# With pricing rule
		so = make_sales_order(item_code="_Test Item", qty=100)
		so.load_from_db()
		self.assertEqual(so.items[1].is_free_item, 1)
		self.assertEqual(so.items[1].item_code, "_Test Item")
		self.assertEqual(so.items[1].qty, 10)

		so = make_sales_order(item_code="_Test Item", qty=150)
		so.load_from_db()
		self.assertEqual(so.items[1].is_free_item, 1)
		self.assertEqual(so.items[1].item_code, "_Test Item")
		self.assertEqual(so.items[1].qty, 10)

	def test_apply_multiple_pricing_rules_for_discount_percentage_and_amount(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 1")
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 2")
		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule 1",
			"name": "_Test Pricing Rule 1",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"selling": 1,
			"price_or_product_discount": "Price",
			"rate_or_discount": "Discount Percentage",
			"discount_percentage": 10,
			"apply_multiple_pricing_rules": 1,
			"company": "_Test Company",
		}

		frappe.get_doc(test_record.copy()).insert()

		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule 2",
			"name": "_Test Pricing Rule 2",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"selling": 1,
			"price_or_product_discount": "Price",
			"rate_or_discount": "Discount Amount",
			"discount_amount": 100,
			"apply_multiple_pricing_rules": 1,
			"company": "_Test Company",
		}

		frappe.get_doc(test_record.copy()).insert()

		so = make_sales_order(item_code="_Test Item", qty=1, price_list_rate=1000, do_not_submit=True)
		self.assertEqual(so.items[0].discount_amount, 200)
		self.assertEqual(so.items[0].rate, 800)

		frappe.delete_doc_if_exists("Sales Order", so.name)
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 1")
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 2")

	def test_priority_of_multiple_pricing_rules(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 1")
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 2")

		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule 1",
			"name": "_Test Pricing Rule 1",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"selling": 1,
			"price_or_product_discount": "Price",
			"rate_or_discount": "Discount Percentage",
			"discount_percentage": 10,
			"has_priority": 1,
			"priority": 1,
			"company": "_Test Company",
		}

		frappe.get_doc(test_record.copy()).insert()

		test_record = {
			"doctype": "Pricing Rule",
			"title": "_Test Pricing Rule 2",
			"name": "_Test Pricing Rule 2",
			"apply_on": "Item Code",
			"currency": "USD",
			"items": [
				{
					"item_code": "_Test Item",
				}
			],
			"selling": 1,
			"price_or_product_discount": "Price",
			"rate_or_discount": "Discount Percentage",
			"discount_percentage": 20,
			"has_priority": 1,
			"priority": 3,
			"company": "_Test Company",
		}

		frappe.get_doc(test_record.copy()).insert()

		so = make_sales_order(item_code="_Test Item", qty=1, price_list_rate=1000, do_not_submit=True)
		self.assertEqual(so.items[0].discount_percentage, 20)
		self.assertEqual(so.items[0].rate, 800)

		frappe.delete_doc_if_exists("Sales Order", so.name)
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 1")
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule 2")

	def test_pricing_rules_with_and_without_apply_multiple(self):
		item = make_item("PR Item 99")

		test_records = [
			{
				"doctype": "Pricing Rule",
				"title": "_Test discount on item group",
				"name": "_Test discount on item group",
				"apply_on": "Item Group",
				"item_groups": [
					{
						"item_group": "Products",
					}
				],
				"selling": 1,
				"price_or_product_discount": "Price",
				"rate_or_discount": "Discount Percentage",
				"discount_percentage": 60,
				"has_priority": 1,
				"company": "_Test Company",
				"apply_multiple_pricing_rules": True,
			},
			{
				"doctype": "Pricing Rule",
				"title": "_Test fixed rate on item code",
				"name": "_Test fixed rate on item code",
				"apply_on": "Item Code",
				"items": [
					{
						"item_code": item.name,
					}
				],
				"selling": 1,
				"price_or_product_discount": "Price",
				"rate_or_discount": "Rate",
				"rate": 25,
				"has_priority": 1,
				"company": "_Test Company",
				"apply_multiple_pricing_rules": False,
			},
		]

		for item_group_priority, item_code_priority in [(2, 4), (4, 2)]:
			item_group_rule = frappe.get_doc(test_records[0].copy())
			item_group_rule.priority = item_group_priority
			item_group_rule.insert()

			item_code_rule = frappe.get_doc(test_records[1].copy())
			item_code_rule.priority = item_code_priority
			item_code_rule.insert()

			si = create_sales_invoice(qty=5, customer="_Test Customer 1", item=item.name, do_not_submit=True)
			si.save()
			self.assertEqual(len(si.pricing_rules), 1)
			# Item Code rule should've applied as it has higher priority
			expected_rule = item_group_rule if item_group_priority > item_code_priority else item_code_rule
			self.assertEqual(si.pricing_rules[0].pricing_rule, expected_rule.name)

			si.delete()
			item_group_rule.delete()
			item_code_rule.delete()

	def test_validation_on_mixed_condition_with_recursion(self):
		pricing_rule = make_pricing_rule(
			discount_percentage=10,
			selling=1,
			priority=2,
			min_qty=4,
			title="_Test Pricing Rule with Min Qty - 2",
		)
		pricing_rule.mixed_conditions = True
		pricing_rule.is_recursive = True
		self.assertRaises(frappe.ValidationError, pricing_rule.save)

	def test_ignore_pricing_rule_for_credit_note(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		pricing_rule = make_pricing_rule(
			discount_percentage=20,
			selling=1,
			buying=1,
			priority=1,
			title="_Test Pricing Rule",
		)

		si = create_sales_invoice(do_not_submit=True, customer="_Test Customer 1", qty=1)
		item = si.items[0]
		si.submit()
		self.assertEqual(item.discount_percentage, 20)
		self.assertEqual(item.rate, 80)

		# change discount on pricing rule
		pricing_rule.discount_percentage = 30
		pricing_rule.save()

		credit_note = make_return_doc(si.doctype, si.name)
		credit_note.save()
		self.assertEqual(credit_note.ignore_pricing_rule, 1)
		self.assertEqual(credit_note.pricing_rules, [])
		self.assertEqual(credit_note.items[0].discount_percentage, 20)
		self.assertEqual(credit_note.items[0].rate, 80)
		self.assertEqual(credit_note.items[0].pricing_rules, None)

		credit_note.delete()
		si.cancel()

	def test_ignore_pricing_rule_for_debit_note(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		pricing_rule = make_pricing_rule(
			discount_percentage=20,
			buying=1,
			priority=1,
			title="_Test Pricing Rule",
		)

		pi = make_purchase_invoice(do_not_submit=True, supplier="_Test Supplier 1", qty=1)
		item = pi.items[0]
		pi.submit()
		self.assertEqual(item.discount_percentage, 20)
		self.assertEqual(item.rate, 40)

		# change discount on pricing rule
		pricing_rule.discount_percentage = 30
		pricing_rule.save()

		# create debit note from purchase invoice
		debit_note = make_return_doc(pi.doctype, pi.name)
		debit_note.save()

		self.assertEqual(debit_note.ignore_pricing_rule, 1)
		self.assertEqual(debit_note.pricing_rules, [])
		self.assertEqual(debit_note.items[0].discount_percentage, 20)
		self.assertEqual(debit_note.items[0].rate, 40)
		self.assertEqual(debit_note.items[0].pricing_rules, None)

		debit_note.delete()
		pi.cancel()

	def test_pricing_rule_query_rejects_unknown_transaction_type(self):
		from erpnext.accounts.doctype.pricing_rule.utils import get_pricing_rules

		pricing_rule = make_pricing_rule(title="_Test Transaction Type Column Rule", selling=1)
		self.addCleanup(frappe.delete_doc_if_exists, "Pricing Rule", pricing_rule.name)

		args = frappe._dict(
			item_code="_Test Item",
			company="_Test Company",
			price_list="_Test Price List",
			qty=1,
			transaction_date=frappe.utils.today(),
			transaction_type="not_a_column",
		)
		self.assertRaises(frappe.ValidationError, get_pricing_rules, args)

	def test_buying_lookup_runs_no_rule_query_when_only_selling_rules_exist(self):
		from erpnext.accounts.doctype.pricing_rule.utils import get_pricing_rules

		frappe.db.set_value("Pricing Rule", {"buying": 1}, "disable", 1)
		make_pricing_rule(title="_Test Selling Only Rule", selling=1, discount_percentage=10)

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			self.assertFalse(get_pricing_rules(get_buying_pricing_args()))

		rule_queries = [d for d in sql.call_args_list if "`tabPricing Rule Item Code`" in str(d.args[0])]
		self.assertEqual(rule_queries, [])

	def test_buying_rule_made_after_a_buying_lookup_applies(self):
		from erpnext.accounts.doctype.pricing_rule.utils import get_pricing_rules

		frappe.db.set_value("Pricing Rule", {"buying": 1}, "disable", 1)
		make_pricing_rule(title="_Test Selling Only Rule", selling=1, discount_percentage=10)
		self.assertFalse(get_pricing_rules(get_buying_pricing_args()))

		make_pricing_rule(title="_Test Buying Rule", buying=1, discount_percentage=5)
		rules = get_pricing_rules(get_buying_pricing_args())

		self.assertEqual([rule.title for rule in rules], ["_Test Buying Rule"])

	def test_saved_pricing_rule_is_rechecked_on_save(self):
		item = make_item("PR Recheck Item", {"is_stock_item": 0}).name
		rule = make_item_pricing_rule(item, min_qty=5, discount_percentage=10)

		si = create_sales_invoice(item_code=item, qty=5, do_not_submit=True)
		self.assertEqual(si.items[0].discount_percentage, 10)

		si.items[0].qty = 1
		frappe.clear_messages()
		si.save()
		self.assertEqual(si.items[0].discount_percentage, 0)
		self.assertEqual(si.items[0].rate, 100)
		self.assertTrue(any(d.get("title") == "Pricing Rule Removed" for d in frappe.get_message_log()))

		si.items[0].qty = 6
		si.save()
		self.assertEqual(si.items[0].discount_percentage, 10)

		rule.disable = 1
		rule.save()
		si.save()
		self.assertEqual(si.items[0].discount_percentage, 0)
		self.assertEqual(si.items[0].rate, 100)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_insert_price_list_rate_if_missing": 0})
	def test_remove_rate_rule_without_item_price(self):
		for has_item_price in (False, True):
			item = make_item(f"_Test Rate Rule Removal {has_item_price}", {"is_stock_item": 0}).name
			rule = make_item_pricing_rule(
				item,
				rate_or_discount="Rate",
				rate=40,
				min_qty=5,
				applicable_for="Customer",
				customer="_Test Customer",
			)
			if has_item_price:
				frappe.get_doc(
					doctype="Item Price", item_code=item, price_list="_Test Price List", price_list_rate=60
				).insert()

			for changed_field in ("customer", "qty"):
				with self.subTest(has_item_price=has_item_price, changed_field=changed_field):
					order = make_sales_order(
						item_code=item, qty=5, selling_price_list="_Test Price List", do_not_submit=True
					)
					self.assertEqual(order.items[0].rate, 40)
					self.assertEqual(frappe.parse_json(order.items[0].pricing_rules), [rule.name])
					self.assertEqual(frappe.db.count("Item Price", {"item_code": item}), int(has_item_price))
					if changed_field == "customer":
						order.customer = "_Test Customer 1"
						order.customer_address = None
						order.shipping_address_name = None
						order.contact_person = None
					else:
						order.items[0].qty = 1

					args = order.as_dict()
					args.price_list = order.selling_price_list
					result = apply_price_list(frappe.as_json(args), doc=frappe.as_json(order))["children"][0]
					self.assertFalse(result.pricing_rules)
					self.assertEqual(result.rate, 60 if has_item_price else 40)
					order.save().reload()
					self.assertFalse(order.items[0].pricing_rules)
					self.assertEqual(order.items[0].rate, 60 if has_item_price else 40)
					order.submit()
					self.assertFalse(order.items[0].pricing_rules)
					order.cancel()

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_insert_price_list_rate_if_missing": 0})
	def test_replace_rate_rule_without_item_price(self):
		item = make_item("_Test Rate Rule Replacement", {"is_stock_item": 0}).name
		make_item_pricing_rule(
			item, rate_or_discount="Rate", rate=40, applicable_for="Customer", customer="_Test Customer"
		)
		replacement = make_item_pricing_rule(
			item,
			discount_percentage=10,
			applicable_for="Customer",
			customer="_Test Customer 1",
		)
		for discount_type in ("Discount Percentage", "Discount Amount"):
			with self.subTest(discount_type=discount_type):
				replacement.rate_or_discount = discount_type
				replacement.discount_amount = 4 if discount_type == "Discount Amount" else 0
				replacement.save()
				order = make_sales_order(item_code=item, qty=1, do_not_submit=True)
				self.assertEqual(order.items[0].rate, 40)
				self.assertFalse(frappe.db.exists("Item Price", {"item_code": item}))
				order.customer = "_Test Customer 1"
				order.customer_address = None
				order.shipping_address_name = None
				order.contact_person = None
				args = order.as_dict()
				args.price_list = order.selling_price_list
				result = apply_price_list(frappe.as_json(args), doc=frappe.as_json(order))["children"][0]
				self.assertEqual(result.price_list_rate, 40)
				self.assertEqual(result.discount_amount, 4)
				order.save().reload()
				self.assertEqual(order.items[0].price_list_rate, 40)
				self.assertEqual(order.items[0].rate, 36)
				self.assertEqual(frappe.parse_json(order.items[0].pricing_rules), [replacement.name])
				order.submit()
				self.assertEqual(order.grand_total, 36)
				order.cancel()

	def test_rate_rule_keeps_manual_discount_on_save(self):
		item = make_item("_Test Rate Rule Manual Discount", {"is_stock_item": 0}).name
		make_item_pricing_rule(item, rate_or_discount="Rate", rate=40)
		order = make_sales_order(item_code=item, qty=1, do_not_submit=True)
		self.assertEqual(order.items[0].rate, 40)

		# the form sends a typed discount as its amount, with the percentage worked out from it
		order.items[0].discount_percentage = 25
		order.items[0].discount_amount = 10
		order.items[0].rate = 30
		order.save().reload()

		self.assertEqual(order.items[0].price_list_rate, 40)
		self.assertEqual(order.items[0].discount_amount, 10)
		self.assertEqual(order.items[0].rate, 30)

	def test_pricing_rule_of_another_item_is_not_applied_on_save(self):
		item = make_item("PR Recheck Item", {"is_stock_item": 0}).name
		other_item = make_item("PR Recheck Other Item", {"is_stock_item": 0}).name
		rule = make_item_pricing_rule(
			other_item, discount_percentage=40, applicable_for="Customer", customer="_Test Customer 1"
		)

		si = create_sales_invoice(item_code=item, do_not_save=True)
		si.items[0].pricing_rules = frappe.as_json([rule.name])
		si.insert()
		self.assertEqual(si.items[0].discount_percentage, 0)
		self.assertEqual(si.items[0].rate, 100)

	def test_unmatched_transaction_rule_keeps_free_item_of_item_rule(self):
		item = make_item("PR Recheck Item", {"is_stock_item": 0}).name
		free_item = make_item("PR Recheck Free Item", {"is_stock_item": 0}).name
		make_item_pricing_rule(
			item, min_qty=2, price_or_product_discount="Product", free_item=free_item, free_qty=1
		)
		make_pricing_rule(
			title="_Test Transaction Rule",
			selling=1,
			apply_on="Transaction",
			min_amt=1000000,
			discount_percentage=10,
		)

		si = create_sales_invoice(item_code=item, qty=2, do_not_submit=True)
		self.assertEqual([d.item_code for d in si.items if d.is_free_item], [free_item])

	def test_free_item_of_unmatched_transaction_rule_is_removed(self):
		item = make_item("PR Recheck Item", {"is_stock_item": 0}).name
		free_item = make_item("PR Recheck Free Item", {"is_stock_item": 0}).name
		item_free_item = make_item("PR Recheck Other Free Item", {"is_stock_item": 0}).name
		make_item_pricing_rule(
			item, min_qty=2, price_or_product_discount="Product", free_item=item_free_item, free_qty=1
		)
		rule = make_pricing_rule(
			title="_Test Transaction Rule",
			selling=1,
			apply_on="Transaction",
			min_amt=1000,
			price_or_product_discount="Product",
			free_item=free_item,
			free_qty=1,
		)

		si = create_sales_invoice(item_code=item, qty=10, rate=100, do_not_submit=True)
		self.assertEqual(sorted(d.item_code for d in si.items if d.is_free_item), [free_item, item_free_item])

		si.items[0].qty = 5
		si.save()
		self.assertEqual([d.item_code for d in si.items if d.is_free_item], [item_free_item])

		si.items[0].qty = 10
		si.save()
		self.assertEqual(sorted(d.item_code for d in si.items if d.is_free_item), [free_item, item_free_item])

		rule.disable = 1
		rule.save()
		si.save()
		self.assertEqual([d.item_code for d in si.items if d.is_free_item], [item_free_item])

	def test_cumulative_pricing_rule_counts_only_the_customers_sales(self):
		item = make_item("PR Cumulative Item", {"is_stock_item": 0}).name
		make_item_pricing_rule(
			item,
			is_cumulative=1,
			min_qty=10,
			discount_percentage=15,
			applicable_for="Customer",
			customer="_Test Customer",
			valid_from=add_days(today(), -30),
			valid_upto=add_days(today(), 30),
		)
		create_sales_invoice(item_code=item, qty=9, customer="_Test Customer 1")

		si = create_sales_invoice(item_code=item, qty=1, do_not_submit=True)
		self.assertEqual(si.items[0].discount_percentage, 0)

		create_sales_invoice(item_code=item, qty=9)
		si = create_sales_invoice(item_code=item, qty=1, do_not_submit=True)
		self.assertEqual(si.items[0].discount_percentage, 15)

	def test_mixed_conditions_does_not_count_free_item(self):
		item = make_item(
			"PR Mixed Item", {"is_stock_item": 0, "item_group": "_Test Item Group Desktops"}
		).name
		free_item = make_item(
			"PR Mixed Free Item", {"is_stock_item": 0, "item_group": "_Test Item Group Desktops"}
		).name
		make_item_pricing_rule(
			apply_on="Item Group",
			item_group="_Test Item Group Desktops",
			mixed_conditions=1,
			min_qty=5,
			price_or_product_discount="Product",
			free_item=free_item,
			free_qty=1,
		)

		si = create_sales_invoice(item_code=item, qty=5, do_not_submit=True)
		self.assertEqual([d.item_code for d in si.items if d.is_free_item], [free_item])

		si.items[0].qty = 4
		si.items[0].stock_qty = 4
		details = get_pricing_details_for_row(si, si.items[0])
		self.assertTrue(details.pricing_rule_removed)
		self.assertEqual(details.remove_free_item, free_item)

	def test_min_amount_rule_applied_on_insert(self):
		item = make_item("PR Min Amount Item", {"is_stock_item": 0}).name
		make_item_price(item, "_Test Price List", 100)
		make_item_pricing_rule(item, min_amt=50, discount_percentage=10)

		si = create_sales_invoice(item_code=item, do_not_save=True)
		si.selling_price_list = "_Test Price List"
		si.items[0].price_list_rate = None
		si.items[0].rate = None
		si.insert()
		self.assertEqual(si.items[0].discount_percentage, 10)
		self.assertEqual(si.items[0].rate, 90)

	def test_coupon_based_transaction_rule_keeps_manual_discount(self):
		rule = make_pricing_rule(
			title="_Test Transaction Rule", selling=1, apply_on="Transaction", discount_percentage=5
		)
		rule.db_set("coupon_code_based", 1)

		si = create_sales_invoice(qty=5, rate=100, do_not_save=True)
		si.additional_discount_percentage = 7
		si.insert()
		self.assertEqual(si.additional_discount_percentage, 7)
		self.assertEqual(si.grand_total, 465)

		coupon = frappe.get_doc(
			{
				"doctype": "Coupon Code",
				"coupon_name": "_Test Transaction Coupon",
				"coupon_code": "TRANSACTION5",
				"pricing_rule": rule.name,
			}
		).insert()
		si.coupon_code = coupon.name
		si.save()
		self.assertEqual(si.additional_discount_percentage, 5)

		si.coupon_code = None
		si.save()
		self.assertEqual(si.additional_discount_percentage, 0)

	def test_transaction_rule_for_another_price_list_is_not_applied(self):
		rule = make_pricing_rule(
			title="_Test Transaction Rule", selling=1, apply_on="Transaction", discount_percentage=10
		)
		rule.db_set("for_price_list", "_Test Price List 2")

		si = create_sales_invoice(qty=5, rate=100, do_not_save=True)
		si.selling_price_list = "_Test Price List"
		si.insert()
		self.assertFalse(si.additional_discount_percentage)
		self.assertEqual(si.grand_total, 500)

		si.selling_price_list = "_Test Price List 2"
		si.save()
		self.assertEqual(si.additional_discount_percentage, 10)
		self.assertEqual(si.grand_total, 450)

	def test_free_qty_with_apply_recursion_over(self):
		item = make_item("PR Recursion Item", {"is_stock_item": 0}).name
		make_item_pricing_rule(
			item,
			min_qty=3,
			price_or_product_discount="Product",
			same_item=1,
			free_qty=1,
			is_recursive=1,
			recurse_for=2,
			apply_recursion_over=3,
			round_free_qty=1,
		)

		for qty, free_qty in ((3, 1), (4, 1), (5, 2), (7, 3)):
			si = create_sales_invoice(item_code=item, qty=qty, do_not_submit=True)
			self.assertEqual(sum(d.qty for d in si.items if d.is_free_item), free_qty)

	def test_free_qty_with_apply_recursion_over_below_min_qty(self):
		item = make_item("PR Recursion Item", {"is_stock_item": 0}).name
		rule = make_item_pricing_rule(
			item,
			min_qty=4,
			price_or_product_discount="Product",
			same_item=1,
			free_qty=1,
			is_recursive=1,
			recurse_for=2,
			apply_recursion_over=2,
			round_free_qty=1,
		)

		for qty, free_qty in ((4, 1), (6, 2), (8, 3)):
			si = create_sales_invoice(item_code=item, qty=qty, do_not_submit=True)
			self.assertEqual(sum(d.qty for d in si.items if d.is_free_item), free_qty)

		rule.db_set({"min_qty": 5, "apply_recursion_over": 1})
		si = create_sales_invoice(item_code=item, qty=5, do_not_submit=True)
		self.assertEqual(sum(d.qty for d in si.items if d.is_free_item), 2)

	def test_mixed_conditions_with_same_item_in_two_rows(self):
		item = make_item(
			"PR Mixed Item", {"is_stock_item": 0, "item_group": "_Test Item Group Desktops"}
		).name
		make_item_pricing_rule(
			apply_on="Item Group",
			item_group="_Test Item Group Desktops",
			mixed_conditions=1,
			min_amt=250,
			discount_percentage=5,
		)

		si = create_sales_invoice(item_code=item, qty=1, do_not_save=True)
		si.append("items", {**si.items[0].as_dict(), "name": None, "idx": 2, "qty": 2})
		si.items[0].name = "row-1"
		si.items[1].name = "row-2"
		for row in si.items:
			row.stock_qty = row.qty
			self.assertEqual(get_pricing_details_for_row(si, row).discount_percentage, 5)

	def test_mixed_conditions_values_unnamed_rows_at_their_own_amount(self):
		from erpnext.accounts.doctype.pricing_rule.utils import get_qty_and_rate_for_mixed_conditions

		rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group="_Test Item Group Desktops",
			mixed_conditions=1,
			min_amt=500,
			discount_percentage=5,
		)
		item_group = "_Test Item Group Desktops"
		doc = frappe._dict(
			items=[
				frappe._dict(item_code="A", item_group=item_group, qty=1, stock_qty=1, price_list_rate=100),
				frappe._dict(item_code="B", item_group=item_group, qty=10, stock_qty=10, price_list_rate=50),
			]
		)
		args = frappe._dict(item_code="A", item_group=item_group, qty=1, stock_qty=1, price_list_rate=100)

		self.assertEqual(get_qty_and_rate_for_mixed_conditions(doc, rule, args)[:2], (11, 600))

	def test_mixed_conditions_uses_each_rows_quantity_without_a_selected_row_id(self):
		from erpnext.accounts.doctype.pricing_rule.utils import _get_cached_mixed_totals

		rule = self._make_mixed_group_rule(min_qty=3)
		group = "_Test Item Group Desktops"
		doc = frappe._dict(
			items=[
				frappe._dict(
					name=f"row-{qty}",
					item_code="A",
					item_group=group,
					qty=qty,
					stock_qty=qty,
					price_list_rate=100,
				)
				for qty in (1, 2)
			]
		)
		args = frappe._dict(item_code="A", item_group=group, qty=1, stock_qty=1, price_list_rate=100)
		cache = {"mixed_totals": {}, "rule_items": {}}
		for pricing_cache in (None, cache):
			self.assertEqual(_get_cached_mixed_totals(doc, rule, args, pricing_cache)[:2], (3, 300))
			self.assertEqual(
				_get_cached_mixed_totals(doc, rule, frappe._dict(args, child_docname="row-2"), pricing_cache)[
					:2
				],
				(2, 200),
			)

	def _make_priced_items(self, *names, item_group="_Test Item Group Desktops", uom=None):
		if uom and not frappe.db.exists("UOM", uom):
			frappe.get_doc({"doctype": "UOM", "uom_name": uom}).insert()
		items = []
		for name in names:
			doc = make_item(name, {"is_stock_item": 0, "item_group": item_group})
			if uom:
				doc.append("uoms", {"uom": uom, "conversion_factor": 10})
				doc.save()
			make_item_price(doc.name, "_Test Price List", 100)
			items.append(doc.name)
		return items

	def _make_mixed_group_rule(self, *, priority="1", **fields):
		return make_item_pricing_rule(
			apply_on="Item Group",
			item_group="_Test Item Group Desktops",
			mixed_conditions=1,
			apply_multiple_pricing_rules=1,
			discount_percentage=5,
			has_priority=1,
			priority=priority,
			**fields,
		)

	def _make_mixed_rule_sales_invoice(self, rows):
		first = rows[0]
		si = create_sales_invoice(item_code=first["item_code"], qty=first.get("qty", 1), do_not_save=True)
		template = si.items[0]
		si.items[0].update({"price_list_rate": first.get("price_list_rate", 100), **first})
		si.items[0].stock_qty = si.items[0].qty * (si.items[0].conversion_factor or 1)
		si.items[0].name = "row-1"

		for idx, spec in enumerate(rows[1:], 2):
			qty = spec.get("qty", 1)
			cf = spec.get("conversion_factor", 1)
			row = si.append(
				"items",
				{
					"stock_uom": "_Test UOM",
					"uom": "_Test UOM",
					"cost_center": template.cost_center,
					"expense_account": template.expense_account,
					"warehouse": template.warehouse,
					"conversion_factor": cf,
					"qty": qty,
					"stock_qty": qty * cf,
					"price_list_rate": 100,
					**spec,
					"item_name": spec["item_code"],
				},
			)
			row.name = f"row-{idx}"

		si.selling_price_list = "_Test Price List"
		return si

	def _draft_pricing_context(self, invoice, **fields):
		return {
			"doctype": invoice.doctype,
			"name": invoice.name,
			"customer": invoice.customer,
			"company": invoice.company,
			"currency": invoice.currency,
			"conversion_rate": invoice.conversion_rate,
			"price_list": invoice.selling_price_list,
			"price_list_currency": invoice.price_list_currency,
			"plc_conversion_rate": invoice.plc_conversion_rate,
			**fields,
		}

	def _apply_pricing_rule_for_row(self, si, row_idx=0):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_pricing_rule

		rows = si.items if row_idx is None else [si.items[row_idx]]
		args = self._draft_pricing_context(
			si,
			items=[{**row.as_dict(), "child_docname": row.name} for row in rows],
			customer_group=si.customer_group,
			transaction_date=si.posting_date,
		)
		return apply_pricing_rule(args, doc=si.as_dict())

	def test_mixed_conditions_reprices_sibling_rows_independently(self):
		item_a, item_b = self._make_priced_items("PR Sibling Item A", "PR Sibling Item B")
		pr_mixed = self._make_mixed_group_rule(min_amt=300)
		pr_item_a = make_item_pricing_rule(
			item_a,
			apply_multiple_pricing_rules=1,
			min_qty=2,
			discount_percentage=10,
			has_priority=1,
			priority="2",
		)

		si = self._make_mixed_rule_sales_invoice(
			[{"item_code": item_a, "qty": 1}, {"item_code": item_b, "qty": 1}]
		)

		out = self._apply_pricing_rule_for_row(si)
		self.assertEqual(len(out), 1)
		self.assertFalse(out[0].get("discount_percentage"))
		self.assertFalse(out[0].get("pricing_rules"))

		si.items[0].qty = si.items[0].stock_qty = 2
		out = self._apply_pricing_rule_for_row(si)
		self.assertEqual(len(out), 2)
		self.assertEqual((out[0].name, out[1].name), ("row-1", "row-2"))
		self.assertEqual(out[0].discount_percentage, 15)
		self.assertIn(pr_mixed.name, out[0].pricing_rules)
		self.assertIn(pr_item_a.name, out[0].pricing_rules)
		self.assertEqual(out[1].discount_percentage, 5)
		self.assertIn(pr_mixed.name, out[1].pricing_rules)
		self.assertNotIn(pr_item_a.name, out[1].pricing_rules)
		self.assertTrue(all(not row.get("apply_rule_on_other_items") for row in out))

		si.items[0].qty = si.items[0].stock_qty = 1
		si.items[0].pricing_rules = f"{pr_mixed.name},{pr_item_a.name}"
		si.items[1].pricing_rules = pr_mixed.name
		out = self._apply_pricing_rule_for_row(si)
		self.assertEqual(len(out), 2)
		self.assertEqual((out[0].discount_percentage, out[0].pricing_rules), (0, ""))
		self.assertEqual((out[1].discount_percentage, out[1].pricing_rules), (0, ""))
		self.assertFalse(out[1].get("applied_on_items"))
		self.assertFalse(out[1].get("apply_on"))

		(item_other,) = self._make_priced_items("PR Sibling Other Item", item_group="All Item Groups")
		si.items[0].update(
			{
				"item_code": item_other,
				"item_group": "All Item Groups",
				"pricing_rules": "",
				"qty": 2,
				"stock_qty": 2,
			}
		)
		si.items[1].pricing_rules = pr_mixed.name
		out = self._apply_pricing_rule_for_row(si)
		self.assertEqual(len(out), 2)
		self.assertEqual((out[1].name, out[1].discount_percentage, out[1].pricing_rules), ("row-2", 0, ""))

		# A disabled mixed rule must still clear the sibling while keeping the selected item's discount.
		pr_mixed.reload()
		pr_mixed.disable = 1
		pr_mixed.save()
		si.items[0].update({"item_code": item_a, "item_group": "_Test Item Group Desktops"})
		si.items[0].pricing_rules = f"{pr_mixed.name},{pr_item_a.name}"
		out = self._apply_pricing_rule_for_row(si)
		self.assertEqual(out[0].discount_percentage, 10)
		self.assertIn(pr_item_a.name, out[0].pricing_rules)
		self.assertNotIn(pr_mixed.name, out[0].pricing_rules)
		self.assertEqual((out[1].discount_percentage, out[1].pricing_rules), (0, ""))

	def test_mixed_conditions_preserves_apply_rule_on_other_for_siblings(self):
		item_a, item_b, item_c_same_group = self._make_priced_items(
			"PR Trigger Item A", "PR Trigger Item B", "PR Target Item C Same"
		)
		(item_d_other_group,) = self._make_priced_items(
			"PR Target Item D Other", item_group="All Item Groups"
		)

		pr_mixed = self._make_mixed_group_rule(min_qty=3)
		rule_other_c = make_item_pricing_rule(
			item_b,
			apply_rule_on_other="Item Code",
			other_item_code=item_c_same_group,
			min_qty=1,
			discount_percentage=20,
			has_priority=1,
			priority="2",
			apply_multiple_pricing_rules=1,
		)
		rule_other_d = make_item_pricing_rule(
			item_b,
			apply_rule_on_other="Item Code",
			other_item_code=item_d_other_group,
			min_qty=1,
			discount_percentage=20,
			has_priority=1,
			priority="3",
			apply_multiple_pricing_rules=1,
		)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 2},
				{"item_code": item_b},
				{"item_code": item_c_same_group},
				{"item_code": item_d_other_group},
			]
		)
		out = self._apply_pricing_rule_for_row(si)
		self.assertGreaterEqual(len(out), 4)

		# Sibling B only gets its own 5% mixed rule, without target rule discount or forwarding
		row_2 = next(d for d in out if d.get("name") == "row-2")
		self.assertEqual(row_2.get("discount_percentage"), 5.0)
		self.assertIn(pr_mixed.name, row_2.get("pricing_rules"))
		self.assertNotIn(rule_other_c.name, row_2.get("pricing_rules") or "")
		self.assertNotIn(rule_other_d.name, row_2.get("pricing_rules") or "")
		self.assertFalse(row_2.get("apply_rule_on_other_items"))

		# Target C in same mixed group retains both its 5% mixed discount and 20% target discount
		row_3 = next(d for d in out if d.get("name") == "row-3")
		self.assertEqual(row_3.get("discount_percentage"), 25.0)
		self.assertIn(pr_mixed.name, row_3.get("pricing_rules"))
		self.assertIn(rule_other_c.name, row_3.get("pricing_rules"))
		self.assertFalse(row_3.get("apply_rule_on_other_items"))

		# Target D in another group receives only its 20% target discount, not B's 5% mixed rule
		row_4 = next(d for d in out if d.get("name") == "row-4")
		self.assertEqual(row_4.get("discount_percentage"), 20.0)
		self.assertIn(rule_other_d.name, row_4.get("pricing_rules"))
		self.assertNotIn(pr_mixed.name, row_4.get("pricing_rules") or "")
		self.assertFalse(row_4.get("apply_rule_on_other_items"))

	def test_mixed_conditions_sibling_and_target_respect_margin_uom_and_validate_rule(self):
		(item_a,) = self._make_priced_items("PR Edge Item A")
		(item_b,) = self._make_priced_items("PR Edge Item B", uom="Box")
		(item_c,) = self._make_priced_items("PR Edge Item C", item_group="All Item Groups", uom="Box")
		(item_d,) = self._make_priced_items("PR Edge Item D", item_group="All Item Groups")

		pr_mixed = self._make_mixed_group_rule(min_qty=3)
		pr_b_own = make_item_pricing_rule(
			item_b,
			rate_or_discount="Rate",
			rate=500,
			margin_type="Percentage",
			margin_rate_or_amount=10,
			uom="Box",
			min_qty=1,
			has_priority=1,
			priority="2",
			apply_multiple_pricing_rules=1,
		)
		pr_b_validate = make_item_pricing_rule(
			item_b,
			discount_percentage=30,
			validate_applied_rule=1,
			min_qty=1,
			has_priority=1,
			priority="2",
			apply_multiple_pricing_rules=1,
		)
		pr_c_rate = make_item_pricing_rule(
			item_b,
			apply_rule_on_other="Item Code",
			rate_or_discount="Rate",
			rate=50,
			other_item_code=item_c,
			min_qty=1,
			has_priority=1,
			priority="3",
			apply_multiple_pricing_rules=1,
		)
		pr_d_validate = make_item_pricing_rule(
			item_b,
			apply_rule_on_other="Item Code",
			discount_percentage=25,
			validate_applied_rule=1,
			other_item_code=item_d,
			min_qty=1,
			has_priority=1,
			priority="4",
			apply_multiple_pricing_rules=1,
		)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 2},
				{"item_code": item_b, "uom": "Box", "conversion_factor": 10, "price_list_rate": 1000},
				{"item_code": item_c, "uom": "Box", "conversion_factor": 10, "price_list_rate": 1000},
				{"item_code": item_d},
			]
		)
		out = self._apply_pricing_rule_for_row(si)

		# Sibling B: Box Rate = 500 (not 5000), Margin = 10% (not 20%), Mixed Discount = 5% (30% validate rule NOT applied)
		row_2 = next(d for d in out if d.get("name") == "row-2")
		self.assertEqual(row_2.get("price_list_rate"), 500.0)
		self.assertEqual(row_2.get("margin_rate_or_amount"), 10.0)
		self.assertEqual(row_2.get("discount_percentage"), 5.0)
		self.assertIn(pr_mixed.name, row_2.get("pricing_rules"))
		self.assertIn(pr_b_own.name, row_2.get("pricing_rules"))
		self.assertIn(pr_b_validate.name, row_2.get("pricing_rules"))

		# Target C (sold in Box, cf=10): stock-unit rate 50 * 10 = 500
		row_3 = next(d for d in out if d.get("name") == "row-3")
		self.assertEqual(row_3.get("price_list_rate"), 500.0)
		self.assertIn(pr_c_rate.name, row_3.get("pricing_rules"))

		# Target D (validate_applied_rule=1): rule recorded, manual discount NOT overwritten
		row_4 = next(d for d in out if d.get("name") == "row-4")
		self.assertEqual(row_4.get("validate_applied_rule"), 1)
		self.assertIn(pr_d_validate.name, row_4.get("pricing_rules"))
		self.assertIsNone(row_4.get("discount_percentage"))

	def test_mixed_conditions_updates_siblings_from_get_item_details_and_apply_price_list(self):
		item_a, item_b = self._make_priced_items("PR AddRow Item A", "PR AddRow Item B")
		(item_other,) = self._make_priced_items("PR AddRow Other", item_group="All Item Groups")
		pr_mixed = self._make_mixed_group_rule(min_qty=3)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 2},
				{"item_code": item_b, "qty": 1, "item_group": None, "price_list_rate": 0, "stock_qty": 0},
			]
		)
		ctx = self._draft_pricing_context(
			si,
			item_code=item_b,
			qty=1,
			child_doctype="Sales Invoice Item",
			child_docname="row-2",
		)
		details = get_item_details(ctx, doc=si.as_json())
		self.assertEqual(details.discount_percentage, 5.0)
		self.assertIn(pr_mixed.name, details.pricing_rules)
		siblings = details.get("mixed_conditions_siblings") or []
		self.assertEqual(len(siblings), 1)
		self.assertEqual(siblings[0].name, "row-1")
		self.assertEqual(siblings[0].discount_percentage, 5.0)
		self.assertIn(pr_mixed.name, siblings[0].pricing_rules)

		# Replace row-2 via get_item_details with an out-of-group item; row-1 must lose its mixed discount
		si.items[0].update(
			{
				"pricing_rules": siblings[0].pricing_rules,
				"discount_percentage": 5.0,
				"discount_amount": 5.0,
			}
		)
		si.items[1].update(
			{
				"item_code": item_other,
				"item_group": "All Item Groups",
				"price_list_rate": 100,
				"stock_qty": 1,
				"pricing_rules": "",
			}
		)
		ctx["item_code"] = item_other
		details = get_item_details(ctx, doc=si.as_json())
		siblings = details.get("mixed_conditions_siblings") or []
		self.assertEqual(len(siblings), 1)
		self.assertEqual(
			(siblings[0].name, siblings[0].discount_percentage, siblings[0].pricing_rules), ("row-1", 0, "")
		)

		# apply_price_list for a single row also reprices changed siblings and ignores unchanged ones
		si2 = self._make_mixed_rule_sales_invoice(
			[{"item_code": item_a, "qty": 2}, {"item_code": item_b, "qty": 1}]
		)
		price_ctx = self._draft_pricing_context(
			si2,
			transaction_date=si2.posting_date,
			items=[{**si2.items[1].as_dict(), "child_docname": "row-2"}],
		)
		res = apply_price_list(price_ctx, doc=si2.as_dict())
		self.assertEqual(len(res["children"]), 2)
		row_1 = next(d for d in res["children"] if d.get("name") == "row-1")
		self.assertEqual(row_1.discount_percentage, 5.0)
		self.assertIn(pr_mixed.name, row_1.pricing_rules)

	def test_mixed_conditions_skips_unchanged_siblings_and_runs_in_single_pass(self):
		items = self._make_priced_items(*(f"PR Bulk Item {i}" for i in range(20)))
		pr_mixed = self._make_mixed_group_rule(min_qty=3)

		si = self._make_mixed_rule_sales_invoice(
			[{"item_code": it, "qty": 2 if i == 0 else 1} for i, it in enumerate(items * 20)]
		)

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			out = self._apply_pricing_rule_for_row(si)

		self.assertLessEqual(len(sql.call_args_list), 20)
		self.assertEqual(len(out), 400)
		for row_out in out:
			self.assertEqual(row_out.discount_percentage, 5.0)
			self.assertIn(pr_mixed.name, row_out.pricing_rules)

		for row, row_out in zip(si.items, out, strict=True):
			row.update(
				{
					"discount_percentage": row_out.discount_percentage,
					"discount_amount": row_out.discount_amount,
					"pricing_rules": row_out.pricing_rules,
				}
			)

		si.items[0].qty = si.items[0].stock_qty = 3
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			out_after = self._apply_pricing_rule_for_row(si)

		self.assertLessEqual(len(sql.call_args_list), 20)
		self.assertEqual(len(out_after), 1)
		self.assertEqual(out_after[0].name, "row-1")
		self.assertEqual(out_after[0].discount_percentage, 5.0)

	def test_mixed_conditions_preserves_locked_source_rate_on_mapped_siblings(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item_a, item_b = self._make_priced_items("PR Locked Item A", "PR Locked Item B")
		pr_mixed = self._make_mixed_group_rule(min_qty=3)

		frappe.flags.dont_fetch_price_list_rate = True
		try:
			so = make_sales_order(item_code=item_a, qty=2, do_not_save=True)
			so.selling_price_list = "_Test Price List"
			so.items[0].price_list_rate = 100
			so.items[0].discount_percentage = 12
			so.items[0].discount_amount = 12
			so.items[0].rate = 88
			so.insert()
			so.submit()
		finally:
			frappe.flags.dont_fetch_price_list_rate = False

		si = make_sales_invoice(so.name)
		si.items[0].name = "mapped-row-1"
		si.append(
			"items",
			{
				"name": "new-row-2",
				"item_code": item_b,
				"qty": 1,
				"uom": si.items[0].uom,
				"stock_uom": si.items[0].stock_uom,
				"conversion_factor": 1,
			},
		)

		ctx = self._draft_pricing_context(
			si,
			item_code=item_b,
			qty=1,
			child_doctype="Sales Invoice Item",
			child_docname="new-row-2",
		)

		with self.change_settings("Selling Settings", maintain_same_sales_rate=1):
			details = get_item_details(ctx, doc=si.as_json())
			self.assertEqual(details.discount_percentage, 5.0)
			self.assertIn(pr_mixed.name, details.pricing_rules)
			self.assertFalse(details.get("mixed_conditions_siblings"))

			# Unsaved mapped sibling without a row name (name=None) must also stay locked.
			si_nameless = make_sales_invoice(so.name)
			si_nameless.items[0].name = None
			si_nameless.append(
				"items",
				{
					"name": "new-row-2",
					"item_code": item_b,
					"qty": 1,
					"uom": si.items[0].uom,
					"stock_uom": si.items[0].stock_uom,
					"conversion_factor": 1,
				},
			)
			details_nameless = get_item_details(ctx, doc=si_nameless.as_json())
			self.assertEqual(details_nameless.discount_percentage, 5.0)
			self.assertFalse(details_nameless.get("mixed_conditions_siblings"))

			# Editing the unmapped row's qty via apply_pricing_rule must not reprice mapped siblings either.
			out = self._apply_pricing_rule_for_row(si, row_idx=1)
			self.assertEqual(len(out), 1)
			self.assertEqual(out[0].name, "new-row-2")
			self.assertEqual(out[0].discount_percentage, 5.0)

		# Control: with maintain_same_sales_rate disabled, the mapped sibling is repriced.
		with self.change_settings("Selling Settings", maintain_same_sales_rate=0):
			details_unlocked = get_item_details(ctx, doc=si.as_json())
			siblings = details_unlocked.get("mixed_conditions_siblings") or []
			self.assertEqual(len(siblings), 1)
			self.assertEqual(siblings[0].name, "mapped-row-1")
			self.assertEqual(siblings[0].discount_percentage, 5.0)
			self.assertIn(pr_mixed.name, siblings[0].pricing_rules)

	def test_mixed_conditions_discovered_when_edited_row_has_exclusive_rule(self):
		item_a, item_b = self._make_priced_items("PR Excl Item A", "PR Excl Item B")
		pr_excl = make_item_pricing_rule(
			item_a,
			apply_multiple_pricing_rules=0,
			min_qty=1,
			discount_percentage=15,
		)
		pr_mixed = self._make_mixed_group_rule(min_qty=3)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 2, "pricing_rules": pr_excl.name},
				{"item_code": item_b, "qty": 1},
			]
		)
		out = self._apply_pricing_rule_for_row(si, row_idx=0)
		self.assertEqual(len(out), 2)
		row_1 = next(d for d in out if d.get("name") == "row-1")
		row_2 = next(d for d in out if d.get("name") == "row-2")
		self.assertEqual(row_1.discount_percentage, 15.0)
		self.assertIn(pr_excl.name, row_1.pricing_rules)
		self.assertEqual(row_2.discount_percentage, 5.0)
		self.assertIn(pr_mixed.name, row_2.pricing_rules)

	def test_mixed_brand_rule_ignores_brandless_rows(self):
		brand = (
			frappe.get_doc({"doctype": "Brand", "brand": "_Test Mixed Brand"})
			.insert(ignore_if_duplicate=True)
			.name
		)
		item_a = make_item("PR Brand Item A", {"is_stock_item": 0, "brand": brand}).name
		item_b = make_item("PR Brand Item B", {"is_stock_item": 0, "brand": brand}).name
		item_plain = make_item("PR Brandless Item", {"is_stock_item": 0}).name
		for it in (item_a, item_b, item_plain):
			make_item_price(it, "_Test Price List", 100)

		pr_brand = make_item_pricing_rule(
			apply_on="Brand",
			brand=brand,
			mixed_conditions=1,
			min_qty=3,
			discount_percentage=10,
		)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 1, "brand": brand},
				{"item_code": item_b, "qty": 1, "brand": brand},
				{"item_code": item_plain, "qty": 5, "brand": None},
			]
		)
		out = self._apply_pricing_rule_for_row(si, row_idx=0)
		for row_out in out:
			self.assertFalse(row_out.get("discount_percentage"))
			self.assertNotIn(pr_brand.name, row_out.get("pricing_rules") or "")

		si.items[1].update({"qty": 2, "stock_qty": 2})
		out = self._apply_pricing_rule_for_row(si, row_idx=1)
		row_1 = next(d for d in out if d.get("name") == "row-1")
		self.assertEqual(row_1.discount_percentage, 10.0)
		self.assertIn(pr_brand.name, row_1.pricing_rules)
		self.assertFalse(any(d.get("name") == "row-3" and d.get("discount_percentage") for d in out))

	def test_mixed_conditions_uses_unsaved_doc_date_for_siblings(self):
		from frappe.utils import add_days

		item_a, item_b = self._make_priced_items("PR Date Item A", "PR Date Item B")
		future_date = add_days(frappe.utils.nowdate(), 10)
		pr_mixed = self._make_mixed_group_rule(min_qty=3, valid_from=future_date, valid_upto=future_date)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 2},
				{"item_code": item_b, "qty": 1},
			]
		)
		si.insert()
		# Move posting_date on the unsaved draft snapshot into the rule's validity window.
		si.posting_date = future_date
		ctx = self._draft_pricing_context(
			si,
			item_code=item_b,
			qty=1,
			child_doctype="Sales Invoice Item",
			child_docname=si.items[1].name,
		)
		details = get_item_details(ctx, doc=si.as_json())
		self.assertEqual(details.discount_percentage, 5.0)
		siblings = details.get("mixed_conditions_siblings") or []
		self.assertEqual(len(siblings), 1)
		self.assertEqual(siblings[0].discount_percentage, 5.0)
		self.assertIn(pr_mixed.name, siblings[0].pricing_rules)

	def test_other_item_rate_rule_preserves_trigger_base_price(self):
		item_a, item_b = self._make_priced_items("PR RateTrig A", "PR RateSib B")
		(item_target,) = self._make_priced_items("PR RateTarg C", item_group="All Item Groups")

		pr_other_rate = make_item_pricing_rule(
			item_a,
			apply_rule_on_other="Item Code",
			other_item_code=item_target,
			rate_or_discount="Rate",
			rate=50,
			apply_multiple_pricing_rules=1,
			min_qty=1,
		)
		pr_mixed = self._make_mixed_group_rule(min_amt=250)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 2},
				{"item_code": item_b, "qty": 1},
				{"item_code": item_target, "qty": 1, "item_group": "All Item Groups"},
			]
		)
		ctx = self._draft_pricing_context(
			si,
			item_code=item_a,
			qty=2,
			child_doctype="Sales Invoice Item",
			child_docname="row-1",
		)
		details = get_item_details(ctx, doc=si.as_json())
		details.name = si.items[0].name
		from_item_selection = [details, *details.get("mixed_conditions_siblings", [])]
		for results in (from_item_selection, self._apply_pricing_rule_for_row(si)):
			by_name = {row.name: row for row in results}
			edited, sibling, target = (by_name[name] for name in ("row-1", "row-2", "row-3"))
			self.assertEqual(edited.price_list_rate, 100)
			self.assertFalse(edited.get("has_pricing_rule_for_rate"))
			self.assertEqual(edited.discount_percentage, 5)
			self.assertEqual(edited.discount_amount, 5)
			self.assertIn(pr_mixed.name, edited.pricing_rules)
			self.assertNotIn(pr_other_rate.name, edited.pricing_rules)
			self.assertEqual(sibling.discount_percentage, 5)
			self.assertIn(pr_mixed.name, sibling.pricing_rules)
			self.assertEqual(target.price_list_rate, 50)
			self.assertIn(pr_other_rate.name, target.pricing_rules)

	def test_process_item_selection_reprices_mixed_siblings_and_totals(self):
		item_a, item_b = self._make_priced_items("PR DeskSel A", "PR DeskSel B")
		pr_mixed = self._make_mixed_group_rule(min_qty=3)

		si = self._make_mixed_rule_sales_invoice([{"item_code": item_a, "qty": 2}])
		si.append("items", {"item_code": item_b, "qty": 1})
		si.process_item_selection(si.items[1].idx, reset_item_details=True)

		self.assertEqual(si.items[0].discount_percentage, 5.0)
		self.assertEqual(si.items[0].rate, 95.0)
		self.assertIn(pr_mixed.name, si.items[0].pricing_rules)
		self.assertEqual(si.items[1].discount_percentage, 5.0)
		self.assertEqual(si.items[1].rate, 95.0)
		self.assertEqual(si.total, 285.0)

	def test_apply_price_list_reuses_resolved_conversion_factor_for_mixed_siblings(self):
		(item_a,) = self._make_priced_items("PR ConvBox A", uom="Box")
		(item_b,) = self._make_priced_items("PR ConvSib B")
		pr_mixed = self._make_mixed_group_rule(min_qty=15)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_b, "qty": 1},
				{"item_code": item_a, "qty": 2, "uom": "Box", "conversion_factor": 1, "stock_qty": 2},
			]
		)
		price_ctx = self._draft_pricing_context(
			si,
			transaction_date=si.posting_date,
			items=[
				{
					"doctype": "Sales Invoice Item",
					"item_code": item_a,
					"qty": 2,
					"uom": "Box",
					"child_docname": "row-2",
				}
			],
		)
		res = apply_price_list(price_ctx, doc=si.as_dict())
		self.assertEqual(len(res["children"]), 2)
		self.assertEqual(res["children"][0].name, "row-2")
		self.assertEqual(res["children"][0].child_docname, "row-2")
		self.assertEqual(res["children"][1].name, "row-1")
		for row in res["children"]:
			self.assertEqual(row.discount_percentage, 5.0)
			self.assertIn(pr_mixed.name, row.pricing_rules)

		price_ctx["items"][0]["name"] = "row-2"
		res_both = apply_price_list(price_ctx, doc=si.as_dict())
		self.assertEqual(len(res_both["children"]), 2)
		self.assertEqual(res_both["children"][0].name, "row-2")

	def test_mixed_sibling_pricing_uses_transaction_price_context(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import _build_row_pricing_args

		header = frappe._dict(doctype="Sales Invoice", customer="Customer A", price_list="Standard Selling")
		row = frappe._dict(
			name="row-2", item_code="Sibling", qty=2, customer="Customer B", price_list="Retail"
		)
		args = _build_row_pricing_args(header, frappe._dict(), row, row.name)

		self.assertEqual(args.customer, header.customer)
		self.assertEqual(args.price_list, header.price_list)
		self.assertEqual((args.child_docname, args.item_code, args.qty), (row.name, row.item_code, row.qty))

	def test_buying_price_lookup_uses_the_supplier_for_purchase_rows(self):
		from erpnext.stock.get_item_details import get_price_list_rate_for

		ctx = frappe._dict(
			doctype="Purchase Invoice Item",
			price_list="Standard Buying",
			customer="_Test Customer",
			supplier="_Test Supplier",
			uom="Nos",
			stock_uom="Nos",
		)
		with patch("erpnext.stock.get_item_details.get_item_price", return_value=[]) as get_price:
			get_price_list_rate_for(ctx, "_Test Item")
		price_context = get_price.call_args.args[0]
		self.assertEqual(price_context.supplier, ctx.supplier)
		self.assertIsNone(price_context.customer)

	def test_apply_price_list_uses_fetched_rate_for_selected_mixed_row(self):
		item_a, item_b = self._make_priced_items("PR Fetched A", "PR Fetched B")
		rule = self._make_mixed_group_rule(min_amt=175)
		si = self._make_mixed_rule_sales_invoice(
			[{"item_code": item_a, "qty": 1, "price_list_rate": 40}, {"item_code": item_b, "qty": 1}]
		)
		ctx = self._draft_pricing_context(
			si,
			transaction_date=si.posting_date,
			items=[si.items[0].as_dict()],
		)
		children = apply_price_list(ctx, doc=si.as_dict())["children"]
		self.assertEqual([row.name for row in children], ["row-1", "row-2"])
		for row in children:
			self.assertEqual(row.discount_percentage, 5)
			self.assertIn(rule.name, row.pricing_rules)

		item_price = frappe.get_value(
			"Item Price", {"item_code": item_a, "price_list": si.selling_price_list}
		)
		frappe.db.set_value("Item Price", item_price, "price_list_rate", 0)
		si.items[0].price_list_rate = ctx["items"][0]["price_list_rate"] = 100
		children = apply_price_list(ctx, doc=si.as_dict())["children"]
		self.assertEqual(children[0].price_list_rate, 0)
		self.assertTrue(all(not row.get("discount_percentage") for row in children))

	def test_mixed_pricing_endpoints_enforce_sibling_warehouse_permissions(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		item_a, item_b = self._make_priced_items("PR Perm Item A", "PR Perm Item B")
		self._make_mixed_group_rule(min_qty=3)
		allowed_warehouse = "Stores - _TC"
		user = make_fenced_user(
			"_test_mixed_wh_perm@example.com",
			["Sales User", "Accounts User"],
			[("Customer", "_Test Customer"), ("Warehouse", allowed_warehouse)],
		)
		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 2, "warehouse": allowed_warehouse},
				{"item_code": item_b, "qty": 1, "warehouse": allowed_warehouse},
			]
		)
		row = si.items[1]

		def fetch_item_details():
			ctx = self._draft_pricing_context(
				si,
				item_code=item_b,
				warehouse=row.warehouse,
				qty=row.qty,
				child_doctype=row.doctype,
				child_docname=row.name,
			)
			return get_item_details(ctx, doc=si.as_json()).get("mixed_conditions_siblings", [])

		def fetch_price_list():
			ctx = self._draft_pricing_context(si, transaction_date=si.posting_date, items=[row.as_dict()])
			return apply_price_list(ctx, doc=si.as_dict())["children"][1:]

		def fetch_pricing_rule():
			return self._apply_pricing_rule_for_row(si, row_idx=1)[1:]

		with as_user(user):
			for endpoint in (fetch_item_details, fetch_pricing_rule, fetch_price_list):
				with self.subTest(endpoint=endpoint.__name__):
					si.items[0].warehouse = allowed_warehouse
					self.assertEqual([row.name for row in endpoint()], ["row-1"])
					si.items[0].warehouse = "_Test Warehouse - _TC"
					self.assertRaises(frappe.PermissionError, endpoint)

	def test_mixed_item_group_uom_rule_discovered_alongside_stackable_brand_rule(self):
		if not frappe.db.exists("UOM", "Box"):
			frappe.get_doc({"doctype": "UOM", "uom_name": "Box"}).insert()
		brand = (
			frappe.get_doc({"doctype": "Brand", "brand": "_Test Mixed Stack Brand"})
			.insert(ignore_if_duplicate=True)
			.name
		)
		item_a = make_item(
			"PR StackBrand A",
			{
				"is_stock_item": 0,
				"item_group": "_Test Item Group Desktops",
				"brand": brand,
				"stock_uom": "Nos",
			},
		).name
		item_b = make_item(
			"PR StackBrand B",
			{"is_stock_item": 0, "item_group": "All Item Groups", "brand": brand, "stock_uom": "Nos"},
		).name
		item_c = make_item(
			"PR StackGroup C",
			{"is_stock_item": 0, "item_group": "_Test Item Group Desktops", "stock_uom": "Nos"},
			uoms=[{"uom": "Box", "conversion_factor": 10}],
		).name
		for it in (item_a, item_b, item_c):
			make_item_price(it, "_Test Price List", 100)

		pr_brand = make_item_pricing_rule(
			apply_on="Brand",
			brand=brand,
			mixed_conditions=1,
			apply_multiple_pricing_rules=1,
			min_qty=1,
			discount_percentage=10,
			has_priority=1,
			priority="1",
		)
		pr_group_box = make_item_pricing_rule(
			apply_on="Item Group",
			item_group="_Test Item Group Desktops",
			mixed_conditions=1,
			uom="Box",
			min_qty=12,
			discount_percentage=20,
			has_priority=1,
			priority="2",
		)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 3, "uom": "Nos", "pricing_rules": pr_brand.name},
				{"item_code": item_b, "qty": 1, "uom": "Nos", "pricing_rules": pr_brand.name},
				{"item_code": item_c, "qty": 1, "uom": "Box", "conversion_factor": 10, "stock_qty": 10},
			]
		)
		out = self._apply_pricing_rule_for_row(si, row_idx=0)
		row_1 = next(d for d in out if d.get("name") == "row-1")
		row_3 = next(d for d in out if d.get("name") == "row-3")
		self.assertEqual(row_1.discount_percentage, 10.0)
		self.assertNotIn(pr_group_box.name, row_1.pricing_rules)
		self.assertEqual(row_3.discount_percentage, 20.0)
		self.assertIn(pr_group_box.name, row_3.pricing_rules)

	def test_mixed_conditions_excludes_other_item_forwarding_when_target_stored(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import reset_pricing_rule_details

		item_a, item_b = self._make_priced_items("PR Switched A", "PR Switched B")
		(item_target,) = self._make_priced_items("PR Switched Target", item_group="All Item Groups")

		pr = make_item_pricing_rule(
			item_a,
			apply_rule_on_other="Item Code",
			other_item_code=item_target,
			min_qty=1,
			discount_percentage=15,
		)
		pr.mixed_conditions = 1
		pr.save()
		# Even with target stored on the rule, switching to Mixed Conditions must disable forwarding.
		self.assertTrue(pr.other_item_code)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 1},
				{"item_code": item_target, "qty": 1, "item_group": "All Item Groups"},
			]
		)
		out = self._apply_pricing_rule_for_row(si, row_idx=0)
		self.assertEqual(len(out), 1)
		self.assertIsNone(out[0].get("apply_rule_on_other_items"))
		self.assertEqual(out[0].discount_percentage, 15.0)

		reset = reset_pricing_rule_details(pr.name, frappe._dict(), item_code=item_a, rate=100)
		self.assertFalse(reset.get("applied_on_items"))
		self.assertFalse(reset.get("apply_on"))

	def test_mixed_conditions_keeps_zero_priced_row_in_cached_totals(self):
		item_a, item_b, item_zero = self._make_priced_items("PR Zero A", "PR Zero B", "PR Zero C")
		pr_mixed = self._make_mixed_group_rule(min_amt=250, min_qty=0)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 1, "price_list_rate": 100},
				{"item_code": item_b, "qty": 1, "price_list_rate": 100, "rate": 100},
				{"item_code": item_zero, "qty": 1, "price_list_rate": 0, "rate": 0},
			]
		)
		out = self._apply_pricing_rule_for_row(si, row_idx=1)
		for row_out in out:
			self.assertFalse(row_out.get("discount_percentage"))
			self.assertNotIn(pr_mixed.name, row_out.get("pricing_rules") or "")

	def test_get_item_details_reprices_mixed_siblings_after_serial_no_lookup(self):
		(item_a,) = self._make_priced_items("PR Serial A")
		item_b = make_item(
			"PR Serial B",
			{"is_stock_item": 1, "has_serial_no": 1, "item_group": "_Test Item Group Desktops"},
		).name
		make_item_price(item_b, "_Test Price List", 100)
		serial_no = (
			frappe.get_doc(
				{
					"doctype": "Serial No",
					"item_code": item_b,
					"serial_no": "SN-PR-MIXED-1",
					"company": "_Test Company",
				}
			)
			.insert()
			.serial_no
		)
		pr_mixed = self._make_mixed_group_rule(min_qty=3)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 2},
				{"item_code": item_b, "qty": 1, "serial_no": serial_no},
			]
		)
		ctx = self._draft_pricing_context(
			si,
			item_code=None,
			serial_no=serial_no,
			qty=1,
			child_doctype="Sales Invoice Item",
			child_docname="row-2",
		)
		details = get_item_details(ctx, doc=si.as_json())
		self.assertEqual(details.discount_percentage, 5.0)
		siblings = details.get("mixed_conditions_siblings") or []
		self.assertEqual(len(siblings), 1)
		self.assertEqual(siblings[0].discount_percentage, 5.0)
		self.assertIn(pr_mixed.name, siblings[0].pricing_rules)

	def test_mixed_conditions_uses_sibling_uom_conversion_factor_for_price_lookup(self):
		from erpnext.accounts.doctype.pricing_rule.utils import (
			_get_cached_mixed_totals,
			get_qty_and_rate_for_mixed_conditions,
		)

		(item_box,) = self._make_priced_items("PR SibUOM Box", uom="Box")
		(item_nos,) = self._make_priced_items("PR SibUOM Nos")
		pr_mixed = self._make_mixed_group_rule(min_amt=500, min_qty=0)

		doc = frappe._dict(
			doctype="Sales Invoice",
			items=[
				frappe._dict(
					name="row-1",
					item_code=item_nos,
					item_group="_Test Item Group Desktops",
					uom="Nos",
					qty=1,
					stock_qty=1,
					conversion_factor=1,
					price_list_rate=100,
				),
				frappe._dict(
					name="row-2",
					item_code=item_box,
					item_group="_Test Item Group Desktops",
					uom="Box",
					qty=1,
					price_list_rate=None,
					rate=None,
				),
			],
		)
		args = frappe._dict(
			doctype="Sales Invoice",
			child_docname="row-1",
			item_code=item_nos,
			item_group="_Test Item Group Desktops",
			stock_uom="Nos",
			uom="Nos",
			conversion_factor=1,
			qty=1,
			stock_qty=1,
			price_list_rate=100,
			price_list="_Test Price List",
			currency="INR",
			company="_Test Company",
			customer="_Test Customer",
			transaction_type="selling",
			selling=1,
		)
		total_qty, total_amt, _items = get_qty_and_rate_for_mixed_conditions(doc, pr_mixed, args)
		self.assertEqual(total_qty, 11.0)
		self.assertEqual(total_amt, 1100.0)

		# Explicit 0 on the sibling skips lookup and keeps total below min_amt.
		doc["items"][1].price_list_rate = 0
		zero_qty, zero_amt, _items = get_qty_and_rate_for_mixed_conditions(doc, pr_mixed, args)
		self.assertEqual(zero_qty, 11.0)
		self.assertEqual(zero_amt, 100.0)
		pricing_cache = {"mixed_totals": {}, "rule_items": {}}
		self.assertEqual(
			_get_cached_mixed_totals(doc, pr_mixed, args, pricing_cache)[:2], (zero_qty, zero_amt)
		)

	def test_mixed_conditions_uses_the_siblings_batch_for_price_lookup(self):
		from erpnext.accounts.doctype.pricing_rule.utils import get_qty_and_rate_for_mixed_conditions

		item = make_item(
			"PR Batch Price",
			{"has_batch_no": 1, "is_stock_item": 1, "item_group": "_Test Item Group Desktops"},
		)
		batch = frappe.get_doc(doctype="Batch", batch_id="PR Mixed Batch", item=item.name).insert()
		make_item_price(item.name, "_Test Price List", 100)
		frappe.get_doc(
			doctype="Item Price",
			item_code=item.name,
			price_list="_Test Price List",
			price_list_rate=150,
			batch_no=batch.name,
		).insert()
		rule = self._make_mixed_group_rule(min_amt=200)
		args = frappe._dict(
			doctype="Sales Invoice",
			child_docname="row-1",
			item_code=item.name,
			item_group=item.item_group,
			qty=1,
			stock_qty=1,
			price_list_rate=100,
			price_list="_Test Price List",
			currency="INR",
			company="_Test Company",
			transaction_type="selling",
		)
		doc = frappe._dict(
			items=[
				frappe._dict(name="row-1", item_code=item.name, item_group=item.item_group),
				frappe._dict(name="row-2", item_code=item.name, item_group=item.item_group, qty=1),
			]
		)
		sibling = doc["items"][1]
		sibling.batch_no = batch.name
		self.assertEqual(get_qty_and_rate_for_mixed_conditions(doc, rule, args)[:2], (2, 250))

		args.batch_no = batch.name
		sibling.batch_no = None
		self.assertEqual(get_qty_and_rate_for_mixed_conditions(doc, rule, args)[:2], (2, 200))

	def test_stock_adapters_preserve_other_rate_rule_when_repricing_skipped(self):
		(item_a,) = self._make_priced_items("PR GuardRate A")
		(item_target,) = self._make_priced_items("PR GuardRate Target", item_group="All Item Groups")

		pr_other_rate = make_item_pricing_rule(
			item_a,
			apply_rule_on_other="Item Code",
			other_item_code=item_target,
			rate_or_discount="Rate",
			rate=50,
			min_qty=1,
		)

		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 1},
				{"item_code": item_target, "qty": 1, "item_group": "All Item Groups"},
			]
		)
		ctx = self._draft_pricing_context(
			si,
			item_code=item_a,
			qty=1,
			child_doctype="Sales Invoice Item",
			child_docname="row-1",
		)
		details = get_item_details(ctx, doc=si.as_json())
		self.assertEqual(details.price_list_rate, 50.0)
		self.assertTrue(details.get("has_pricing_rule_for_rate"))
		self.assertIn(pr_other_rate.name, details.pricing_rules)
		self.assertTrue(details.get("apply_rule_on_other_items"))

		price_ctx = self._draft_pricing_context(
			si,
			transaction_date=si.posting_date,
			items=[{**row.as_dict(), "child_docname": row.name} for row in si.items],
		)
		res = apply_price_list(price_ctx, doc=si.as_dict())
		first = res["children"][0]
		self.assertEqual(first.price_list_rate, 50.0)
		self.assertTrue(first.get("has_pricing_rule_for_rate"))
		self.assertIn(pr_other_rate.name, first.pricing_rules)
		self.assertTrue(first.get("apply_rule_on_other_items"))

	def test_process_item_selection_removes_all_expired_stackable_mixed_free_items(self):
		free_item_1 = make_item("PR Stack Free 1", {"is_stock_item": 0}).name
		free_item_2 = make_item("PR Stack Free 2", {"is_stock_item": 0}).name
		item_a, item_b = self._make_priced_items("PR StackFree A", "PR StackFree B")
		(item_other,) = self._make_priced_items("PR StackFree Other", item_group="All Item Groups")

		mixed_rules = [
			self._make_mixed_group_rule(
				min_qty=3,
				price_or_product_discount="Product",
				free_item=free_item,
				free_qty=1,
				priority=str(priority),
			)
			for priority, free_item in enumerate((free_item_1, free_item_2), 1)
		]
		pr_keep = make_item_pricing_rule(
			item_b, discount_percentage=10, apply_multiple_pricing_rules=1, has_priority=1, priority="3"
		)
		pr_tx = make_pricing_rule(
			selling=1,
			apply_on="Transaction",
			min_qty=2,
			price_or_product_discount="Product",
			free_item=free_item_1,
			free_qty=1,
			apply_multiple_pricing_rules=1,
			has_priority=1,
			priority="4",
		)

		mixed_names = frappe.as_json([rule.name for rule in mixed_rules])
		si = self._make_mixed_rule_sales_invoice(
			[
				{"item_code": item_a, "qty": 1, "pricing_rules": mixed_names},
				{"item_code": item_b, "qty": 2, "pricing_rules": mixed_names},
			]
		)
		for rule in [*mixed_rules, pr_tx]:
			si.append(
				"items",
				{"item_code": rule.free_item, "qty": 1, "is_free_item": 1, "pricing_rules": rule.name},
			)

		si.items[0].item_code = item_other
		si.process_item_selection(si.items[0].idx, reset_item_details=True)

		remaining_free_rules = [row.pricing_rules for row in si.items if row.is_free_item]
		self.assertEqual(remaining_free_rules, [pr_tx.name])
		self.assertIn(pr_keep.name, si.items[1].pricing_rules)
		self.assertEqual(si.items[1].discount_percentage, 10)

	def test_process_item_selection_removes_expired_free_item_without_sibling_updates(self):
		(item_a,) = self._make_priced_items("PR Selected Free A")
		item_other, free_item = self._make_priced_items(
			"PR Selected Free Other", "PR Selected Free Benefit", item_group="All Item Groups"
		)
		si = self._make_mixed_rule_sales_invoice(
			[{"item_code": item_a, "qty": 2}, {"item_code": item_other, "qty": 1}]
		)
		rule = make_item_pricing_rule(
			item_a,
			mixed_conditions=1,
			min_qty=2,
			price_or_product_discount="Product",
			free_item=free_item,
			free_qty=1,
		)
		si.items[0].pricing_rules = rule.name
		si.append("items", {"item_code": free_item, "qty": 1, "is_free_item": 1, "pricing_rules": rule.name})

		si.items[0].item_code = item_other
		details = get_item_details(
			self._draft_pricing_context(
				si,
				item_code=item_other,
				qty=si.items[0].qty,
				child_docname=si.items[0].name,
			),
			doc=si.as_json(),
			reset_item_details=True,
		)
		self.assertFalse(details.get("mixed_conditions_siblings"))
		self.assertEqual(details.removed_free_item_rules, {rule.name: free_item})

		si.process_item_selection(si.items[0].idx, reset_item_details=True)

		self.assertEqual([row.item_code for row in si.items], [item_other, item_other])

	def test_full_pricing_refresh_reports_expired_mixed_free_item(self):
		item_a, item_b = self._make_priced_items("PR Refresh Gift A", "PR Refresh Gift B")
		free_item = make_item("PR Refresh Gift", {"is_stock_item": 0}).name
		si = self._make_mixed_rule_sales_invoice(
			[{"item_code": item_a, "qty": 1}, {"item_code": item_b, "qty": 1}]
		)
		rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group="_Test Item Group Desktops",
			min_qty=3,
			mixed_conditions=1,
			price_or_product_discount="Product",
			free_item=free_item,
			free_qty=1,
		)
		for row in si.items:
			row.pricing_rules = rule.name
		si.append("items", {"item_code": free_item, "qty": 1, "is_free_item": 1, "pricing_rules": rule.name})

		results = self._apply_pricing_rule_for_row(si, row_idx=None)
		for row in results[:2]:
			self.assertFalse(row.pricing_rules)
			self.assertEqual(row.removed_free_item_rules, {rule.name: free_item})

	def test_process_item_selection_removes_only_the_expired_same_item_grant(self):
		item_a, item_b = self._make_priced_items("PR Same Gift A", "PR Same Gift B")
		(item_other,) = self._make_priced_items("PR Same Gift Other", item_group="All Item Groups")
		si = self._make_mixed_rule_sales_invoice(
			[{"item_code": item_a, "qty": 1}, {"item_code": item_b, "qty": 1}]
		)
		rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group="_Test Item Group Desktops",
			price_or_product_discount="Product",
			same_item=1,
			free_qty=1,
		)
		for row in list(si.items):
			row.pricing_rules = rule.name
			si.append(
				"items", {"item_code": row.item_code, "qty": 1, "is_free_item": 1, "pricing_rules": rule.name}
			)

		si.items[0].item_code = item_other
		si.process_item_selection(si.items[0].idx, reset_item_details=True)
		self.assertEqual([row.item_code for row in si.items if row.is_free_item], [item_b])

	def test_recursive_product_rule_on_transaction_is_not_allowed(self):
		free_item = make_item("PR Recheck Free Item", {"is_stock_item": 0}).name
		rule = frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "_Test Transaction Rule",
				"apply_on": "Transaction",
				"selling": 1,
				"company": "_Test Company",
				"currency": "INR",
				"price_or_product_discount": "Product",
				"free_item": free_item,
				"free_qty": 1,
				"is_recursive": 1,
				"recurse_for": 1,
			}
		)
		self.assertRaisesRegex(frappe.ValidationError, "is not supported", rule.insert)

	def test_saved_recursive_product_rule_on_transaction_does_not_break_invoice(self):
		free_item = make_item("PR Recheck Free Item", {"is_stock_item": 0}).name
		rule = make_pricing_rule(
			title="_Test Transaction Rule",
			selling=1,
			apply_on="Transaction",
			price_or_product_discount="Product",
			free_item=free_item,
			free_qty=1,
		)
		rule.db_set({"is_recursive": 1, "recurse_for": 1})

		si = create_sales_invoice(qty=5, rate=100, do_not_submit=True)
		self.assertEqual([(d.item_code, d.qty) for d in si.items if d.is_free_item], [(free_item, 1)])

	def test_remove_pricing_rule_checks_transaction_permission(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import (
			remove_pricing_rule_for_item,
			remove_pricing_rules,
		)

		rule = make_item_pricing_rule("_Test Item", discount_percentage=10)
		user = "pr-no-invoice-access@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc({"doctype": "User", "email": user, "first_name": "No Invoice Access"}).insert()

		item_details = {
			"doctype": "Sales Invoice Item",
			"parenttype": "Sales Invoice",
			"item_code": "_Test Item",
		}
		frappe.set_user(user)
		try:
			self.assertRaises(
				frappe.PermissionError, remove_pricing_rule_for_item, rule.name, frappe.as_json(item_details)
			)
			self.assertRaises(
				frappe.PermissionError, remove_pricing_rules, [{**item_details, "pricing_rules": rule.name}]
			)
		finally:
			frappe.set_user("Administrator")

		details = remove_pricing_rule_for_item(rule.name, frappe.as_json(item_details))
		self.assertTrue(details.pricing_rule_removed)

	def test_saved_pricing_rule_stays_on_submit(self):
		item = make_item("PR Recheck Item", {"is_stock_item": 0}).name
		rule = make_item_pricing_rule(item, discount_percentage=10)

		si = create_sales_invoice(item_code=item, do_not_submit=True)
		self.assertEqual(si.items[0].rate, 90)

		rule.valid_from = add_days(today(), -10)
		rule.valid_upto = add_days(today(), -1)
		rule.save()
		make_item_pricing_rule(item, discount_percentage=20)

		si.reload()
		si.submit()
		self.assertEqual(si.items[0].discount_percentage, 10)
		self.assertEqual(si.items[0].rate, 90)

	def test_pricing_rule_posted_on_a_submitted_invoice_is_rechecked(self):
		item = make_item("PR Recheck Item", {"is_stock_item": 0}).name
		other_item = make_item("PR Recheck Other Item", {"is_stock_item": 0}).name
		rule = make_item_pricing_rule(
			other_item, discount_percentage=40, applicable_for="Customer", customer="_Test Customer 1"
		)

		si = create_sales_invoice(item_code=item, do_not_save=True)
		si.items[0].pricing_rules = frappe.as_json([rule.name])
		si.docstatus = 1
		si.insert()
		self.assertEqual(si.items[0].discount_percentage, 0)
		self.assertEqual(si.items[0].rate, 100)

	def test_pricing_rule_is_rechecked_on_submit_when_the_row_changed(self):
		item = make_item("PR Recheck Item", {"is_stock_item": 0}).name
		make_item_pricing_rule(item, min_qty=5, discount_percentage=10)

		si = create_sales_invoice(item_code=item, qty=5, do_not_submit=True)
		self.assertEqual(si.items[0].discount_percentage, 10)

		si.items[0].qty = 1
		si.submit()
		self.assertEqual(si.items[0].discount_percentage, 0)
		self.assertEqual(si.items[0].rate, 100)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_cumulative_totals_are_read_once_per_document(self):
		from erpnext.accounts.doctype.pricing_rule import utils

		items = [make_item(f"PR Cumulative Item {i}", {"is_stock_item": 0}).name for i in range(3)]
		make_item_pricing_rule(
			items=[{"item_code": item} for item in items],
			is_cumulative=1,
			min_qty=10,
			discount_percentage=15,
			applicable_for="Customer Group",
			customer_group="All Customer Groups",
			valid_from=add_days(today(), -30),
			valid_upto=add_days(today(), 30),
		)
		create_sales_invoice(item_code=items[0], qty=9)
		si = create_sales_invoice(item_code=items[0], qty=1, do_not_save=True)
		for item in items[1:]:
			si.append("items", {**si.items[0].as_dict(), "name": None, "idx": None, "item_code": item})

		frappe.local.request_cache.clear()
		with (
			patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql,
			patch.object(utils, "get_descendants_of", wraps=utils.get_descendants_of) as descendants,
		):
			si.insert()

		cumulative_queries = [d for d in sql.call_args_list if "SUM(" in str(d.args[0]).upper()]
		self.assertEqual(len(cumulative_queries), 1)
		self.assertEqual(descendants.call_count, 1)
		self.assertEqual([d.discount_percentage for d in si.items], [15, 0, 0])

	def test_item_change_drops_margin_of_previous_item_rule(self):
		old_item = make_item("PR Margin Old Item", {"is_stock_item": 0}).name
		new_item = make_item("PR Margin New Item", {"is_stock_item": 0}).name
		make_item_price(old_item, "Standard Selling", 8500)
		make_item_price(new_item, "Standard Selling", 4200)
		make_item_pricing_rule(old_item, margin_type="Percentage", margin_rate_or_amount=20)

		si = make_invoice_with_selected_item(old_item)
		row = si.items[0]
		self.assertEqual(row.rate, 10200)

		row.item_code = new_item
		si.process_item_selection(row.idx, reset_item_details=True)
		self.assertFalse(row.margin_type)
		self.assertEqual(row.margin_rate_or_amount, 0)
		self.assertEqual(row.rate, 4200)

		si.insert()
		self.assertEqual(si.items[0].rate, 4200)

	def test_item_change_keeps_manual_margin_without_rule(self):
		old_item = make_item("PR Margin Old Item", {"is_stock_item": 0}).name
		new_item = make_item("PR Margin New Item", {"is_stock_item": 0}).name
		make_item_price(new_item, "Standard Selling", 4200)

		si = make_invoice_with_selected_item(old_item)
		row = si.items[0]
		row.margin_type = "Percentage"
		row.margin_rate_or_amount = 10
		row.item_code = new_item
		si.process_item_selection(row.idx, reset_item_details=True)
		self.assertEqual(row.margin_type, "Percentage")
		self.assertEqual(row.rate, 4620)

	def test_coupon_rule_applies_when_item_is_added(self):
		item = make_item("PR Coupon Item", {"is_stock_item": 0}).name
		make_item_price(item, "Standard Selling", 4200)
		rule = make_item_pricing_rule(item, discount_percentage=5, coupon_code_based=1)
		coupon = frappe.get_doc(
			{
				"doctype": "Coupon Code",
				"coupon_name": "PR Coupon On Item Add",
				"coupon_code": "PRCOUPONADD",
				"coupon_type": "Promotional",
				"pricing_rule": rule.name,
				"maximum_use": 10,
			}
		).insert()

		si = make_invoice_with_selected_item(item, coupon_code=coupon.name)
		self.assertEqual(si.items[0].discount_percentage, 5)
		self.assertEqual(si.items[0].rate, 3990)

	def test_partner_and_campaign_rules_apply_when_item_is_added(self):
		partner = "_Test Sales Partner India - 1"
		partner_item = make_item("PR Partner Item", {"is_stock_item": 0}).name
		campaign_item = make_item("PR Campaign Item", {"is_stock_item": 0}).name
		make_item_price(partner_item, "Standard Selling", 8500)
		make_item_price(campaign_item, "Standard Selling", 4200)
		make_item_pricing_rule(
			partner_item, discount_percentage=10, applicable_for="Sales Partner", sales_partner=partner
		)
		make_item_pricing_rule(
			campaign_item, discount_percentage=5, applicable_for="Campaign", campaign="_Test Campaign"
		)

		for item, rate in ((partner_item, 7650), (campaign_item, 3990)):
			with self.subTest(item=item):
				si = make_invoice_with_selected_item(
					item, sales_partner=partner, utm_campaign="_Test Campaign"
				)
				self.assertEqual(si.items[0].rate, rate)


def make_pricing_rule(**args):
	args = frappe._dict(args)

	doc = frappe.get_doc(
		{
			"doctype": "Pricing Rule",
			"title": args.title or "_Test Pricing Rule",
			"company": args.company or "_Test Company",
			"apply_on": args.apply_on or "Item Code",
			"applicable_for": args.applicable_for,
			"selling": args.selling or 0,
			"currency": "INR",
			"apply_discount_on_rate": args.apply_discount_on_rate or 0,
			"buying": args.buying or 0,
			"min_qty": args.min_qty or 0.0,
			"max_qty": args.max_qty or 0.0,
			"min_amt": args.min_amt or 0.0,
			"rate_or_discount": args.rate_or_discount or "Discount Percentage",
			"discount_percentage": args.discount_percentage or 0.0,
			"rate": args.rate or 0.0,
			"margin_rate_or_amount": args.margin_rate_or_amount or 0.0,
			"condition": args.condition or "",
			"priority": args.priority or 1,
			"discount_amount": args.discount_amount or 0.0,
			"apply_multiple_pricing_rules": args.apply_multiple_pricing_rules or 0,
			"has_priority": args.has_priority or 0,
			"enforce_free_item_qty": args.dont_enforce_free_item_qty or 0,
		}
	)

	for field in [
		"free_item",
		"free_qty",
		"free_item_rate",
		"priority",
		"margin_type",
		"price_or_product_discount",
	]:
		if args.get(field):
			doc.set(field, args.get(field))

	apply_on = doc.apply_on.replace(" ", "_").lower()
	child_table = {"Item Code": "items", "Item Group": "item_groups", "Brand": "brands"}

	if doc.apply_on != "Transaction":
		doc.append(child_table.get(doc.apply_on), {apply_on: args.get(apply_on) or "_Test Item"})

	doc.insert(ignore_permissions=True)
	if args.get(apply_on) and apply_on != "item_code":
		doc.db_set(apply_on, args.get(apply_on))

	applicable_for = doc.applicable_for.replace(" ", "_").lower()
	if args.get(applicable_for):
		doc.db_set(applicable_for, args.get(applicable_for))

	return doc


def get_buying_pricing_args():
	return frappe._dict(
		item_code="_Test Item",
		company="_Test Company",
		price_list="_Test Price List",
		qty=1,
		transaction_date=today(),
		transaction_type="buying",
	)


def setup_pricing_rule_data():
	if not frappe.db.exists("UTM Campaign", "_Test Campaign"):
		frappe.get_doc(
			{"doctype": "UTM Campaign", "description": "_Test Campaign", "name": "_Test Campaign"}
		).insert()


def make_box_item_with_pricing_rule(**rule_fields):
	"""Item in Nos with a Box of 100, so 0.57 Box is 56.99999999999999 Nos."""
	item = make_item(properties={"stock_uom": "Nos"}, uoms=[{"uom": "Box", "conversion_factor": 100}])
	make_item_price(item.name, "_Test Price List", 100)
	make_item_pricing_rule(item.name, discount_percentage=10, **rule_fields)
	return item


def get_box_item_details(item_code):
	return get_item_details(
		frappe._dict(
			item_code=item_code,
			company="_Test Company",
			price_list="_Test Price List",
			currency="INR",
			doctype="Sales Order",
			conversion_rate=1,
			price_list_currency="INR",
			plc_conversion_rate=1,
			order_type="Sales",
			customer="_Test Customer",
			uom="Box",
			qty=0.57,
		)
	)


def make_item_price(item, price_list_name, item_price):
	frappe.get_doc(
		{
			"doctype": "Item Price",
			"price_list": price_list_name,
			"item_code": item,
			"price_list_rate": item_price,
		}
	).insert(ignore_permissions=True, ignore_mandatory=True)


def make_item_pricing_rule(item_code=None, **fields):
	apply_on = fields.pop("apply_on", "Item Code")
	child_field = frappe.scrub(apply_on)
	child_row = {child_field: fields.pop(child_field, item_code), "uom": fields.pop("uom", None)}
	doc = frappe.get_doc(
		{
			"doctype": "Pricing Rule",
			"title": frappe.generate_hash(length=10),
			"company": "_Test Company",
			"currency": "INR",
			"selling": 1,
			"apply_on": apply_on,
			"price_or_product_discount": "Price",
			"rate_or_discount": "Discount Percentage",
			{"Item Code": "items", "Item Group": "item_groups", "Brand": "brands"}[apply_on]: [child_row],
			**fields,
		}
	)
	return doc.insert()


def get_pricing_details_for_row(doc, row):
	from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_pricing_rule

	args = {
		"doctype": doc.doctype,
		"name": doc.name,
		"company": doc.company,
		"customer": doc.customer,
		"currency": doc.currency,
		"conversion_rate": doc.conversion_rate,
		"price_list": doc.selling_price_list,
		"plc_conversion_rate": 1,
		"transaction_date": doc.posting_date,
		"items": [{**row.as_dict(), "child_docname": row.name}],
	}
	return frappe._dict(apply_pricing_rule(args, doc=doc.as_dict())[0])


def make_invoice_with_selected_item(item_code, **fields):
	"""Add the item to a new invoice the way the form does, through process_item_selection."""
	si = create_sales_invoice(item_code=item_code, do_not_save=True)
	si.update({"selling_price_list": "Standard Selling", **fields})
	si.items = []
	row = si.append("items", {"item_code": item_code, "qty": 1})
	si.process_item_selection(row.idx)
	return si
