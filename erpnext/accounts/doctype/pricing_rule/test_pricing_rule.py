# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from erpnext.accounts.doctype.pricing_rule.pricing_rule import (
	remove_pricing_rule_for_item,
	reset_pricing_rule_details,
)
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

	def test_mixed_item_rule_refresh_covers_variants_of_a_listed_template(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_pricing_rule
		from erpnext.controllers.item_variant import create_variant

		template = "_Test Variant Item"
		variant = create_variant(template, {"Test Size": "Small"}).insert(ignore_if_duplicate=True).name
		item = make_item("Mixed Variant Companion", {"is_stock_item": 0}).name
		mixed_rule = make_item_pricing_rule(
			items=[{"item_code": template}, {"item_code": item}],
			mixed_conditions=1,
			min_qty=2,
			discount_percentage=5,
		)
		order = frappe.get_doc(
			doctype="Sales Order", company="_Test Company", currency="INR", transaction_date=today()
		)
		for code in (item, variant):
			order.append(
				"items",
				{
					"name": code,
					"item_code": code,
					"uom": frappe.get_cached_value("Item", code, "stock_uom"),
					"qty": 2,
					"stock_qty": 2,
					"price_list_rate": 100,
				},
			)

		def reprice(row):
			args = order.as_dict()
			args["items"] = [{**row.as_dict(), "child_docname": row.name}]
			return apply_pricing_rule(args, doc=order.as_dict())

		selected, sibling = order.items
		details = {row.name: row for row in reprice(selected)}
		self.assertEqual(frappe.parse_json(details[sibling.name].pricing_rules), [mixed_rule.name])
		self.assertEqual(details[sibling.name].discount_percentage, 5)

		# The mixed rule should trigger a refresh even when another rule wins for the edited variant.
		variant_rule = make_item_pricing_rule(variant, has_priority=1, priority="2", discount_percentage=10)
		details = {row.name: row for row in reprice(sibling)}
		self.assertEqual(frappe.parse_json(details[sibling.name].pricing_rules), [variant_rule.name])
		self.assertEqual(frappe.parse_json(details[selected.name].pricing_rules), [mixed_rule.name])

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

	def test_validate_applied_rule_only_checks_the_row(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		pricing_rule = make_pricing_rule(
			selling=1, margin_type="Percentage", margin_rate_or_amount=10, discount_percentage=5
		)
		pricing_rule.validate_applied_rule = 1
		pricing_rule.save()

		# the rule would price the row at 1,045, so a lower typed rate still gives it
		si = make_invoice_with_rate(1000)
		self.assertEqual(si.items[0].rate, 1000)
		self.assertFalse(si.items[0].margin_rate_or_amount)
		self.assertFalse(has_unapplied_rule_warning())

		si = make_invoice_with_rate(1100)
		self.assertTrue(has_unapplied_rule_warning())
		# fetching the rules again, as the form does on a qty change, keeps the typed margin
		self.assertNotIn("margin_type", get_pricing_details_for_row(si, si.items[0]))

		pricing_rule.update(
			{"rate_or_discount": "Rate", "rate": 700, "discount_percentage": 0, "margin_type": None}
		)
		pricing_rule.save()
		make_invoice_with_rate(1000)
		self.assertTrue(has_unapplied_rule_warning())

		make_invoice_with_rate(600)
		self.assertFalse(has_unapplied_rule_warning())

	def test_validate_applied_rate_rule_in_rule_uom(self):
		frappe.delete_doc_if_exists("Pricing Rule", "_Test Pricing Rule")
		item = make_item(
			"_Test Validate Rule Box Item",
			{"item_group": "_Test Item Group", "uoms": [{"uom": "Box", "conversion_factor": 10}]},
		)
		# a Box rate set on the parent group also holds for an item in a child group
		pricing_rule = frappe.new_doc("Pricing Rule")
		pricing_rule.update(
			{
				"title": "_Test Pricing Rule",
				"company": "_Test Company",
				"apply_on": "Item Group",
				"selling": 1,
				"currency": "INR",
				"rate_or_discount": "Rate",
				"rate": 700,
				"validate_applied_rule": 1,
			}
		)
		pricing_rule.append("item_groups", {"item_group": "All Item Groups", "uom": "Box"})
		pricing_rule.insert()

		make_invoice_with_rate(800, item_code=item.name, uom="Box", conversion_factor=10)
		self.assertTrue(has_unapplied_rule_warning())

		make_invoice_with_rate(700, item_code=item.name, uom="Box", conversion_factor=10)
		self.assertFalse(has_unapplied_rule_warning())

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

	def test_mixed_group_discount_keeps_each_sales_order_rows_own_rules(self):
		group = "_Test Item Group Desktops"
		items = [
			make_item(code, {"is_stock_item": 0, "item_group": group}).name
			for code in ("PR Mixed Stack A", "PR Mixed Stack B")
		]
		for item in items:
			make_item_price(item, "_Test Price List", 109)
		shared_fields = {
			"apply_multiple_pricing_rules": 1,
			"has_priority": 1,
			"discount_percentage": 5,
		}
		mixed_rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=group,
			mixed_conditions=1,
			min_amt=1000,
			max_amt=8500,
			priority="1",
			**shared_fields,
		).name
		item_rule = make_item_pricing_rule(
			items[0], min_qty=10, max_qty=20, apply_discount_on_rate=1, priority="2", **shared_fields
		).name
		order = make_sales_order(
			do_not_save=True,
			selling_price_list="_Test Price List",
			item_list=[{"item_code": item, "qty": qty} for item, qty in zip(items, (10, 1), strict=True)],
		)
		first, second = order.items
		first.name, second.name = "row-1", "row-2"
		order.process_item_selection(first.idx)
		order.process_item_selection(second.idx)
		self.assertEqual(first.discount_percentage, 9.75)
		self.assertEqual(second.discount_percentage, 5)
		self.assertEqual(frappe.parse_json(second.pricing_rules), [mixed_rule])

		first.qty = first.stock_qty = 11
		args = {
			"doctype": order.doctype,
			"company": order.company,
			"customer": order.customer,
			"currency": order.currency,
			"price_list": order.selling_price_list,
			"price_list_currency": order.currency,
			"plc_conversion_rate": 1,
			"conversion_rate": 1,
			"transaction_date": order.transaction_date,
			"items": [{**first.as_dict(), "child_docname": first.name}],
		}
		priced = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertFalse(priced[0].get("apply_rule_on_other_items"))
		self.assertAlmostEqual(priced[0].discount_percentage, 9.75)
		self.assertEqual(frappe.parse_json(priced[0].pricing_rules), [mixed_rule, item_rule])

		order.insert()
		self.assertEqual(first.discount_percentage, 9.75)
		self.assertEqual(first.rate, 98.37)
		self.assertEqual(second.discount_percentage, 5)
		self.assertEqual(second.rate, 103.55)
		self.assertEqual(frappe.parse_json(second.pricing_rules), [mixed_rule])

		first.qty = first.stock_qty = 8
		previous_rules = first.pricing_rules
		reset = remove_pricing_rule_for_item(
			previous_rules, first.as_dict(), first.item_code, first.price_list_rate
		)
		self.assertFalse(reset.get("applied_on_items"))
		first.update(reset)
		args["items"] = [
			{**first.as_dict(), "child_docname": first.name, "previous_pricing_rules": previous_rules}
		]
		priced = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertEqual([row.name for row in priced], [first.name, second.name])
		self.assertEqual(priced[1].discount_percentage, 0)
		self.assertEqual(priced[1].rate, 109)
		self.assertTrue(priced[1].pricing_rule_removed)

		# A contributes to the mixed total even when only its exclusive rule wins.
		second.update(priced[1])
		exclusive = frappe.get_doc("Pricing Rule", item_rule)
		exclusive.update(
			{
				"apply_multiple_pricing_rules": 0,
				"apply_discount_on_rate": 0,
				"has_priority": 0,
				"priority": None,
			}
		)
		exclusive.save()
		first.qty = first.stock_qty = 10
		args["items"] = [{**first.as_dict(), "child_docname": first.name}]
		priced = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertEqual([row.name for row in priced], [first.name, second.name])
		self.assertEqual(frappe.parse_json(priced[0].pricing_rules), [item_rule])
		self.assertEqual(frappe.parse_json(priced[1].pricing_rules), [mixed_rule])
		self.assertEqual(priced[1].discount_percentage, 5)

		# Replacing A removes its contribution even though only B had the mixed rule.
		first.update(priced[0])
		second.update(priced[1])
		replacement = make_item("PR Mixed Stack Replacement", {"is_stock_item": 0}).name
		make_item_price(replacement, "_Test Price List", 109)
		first.item_code = replacement
		order.process_item_selection(first.idx, reset_item_details=True)
		self.assertFalse(frappe.parse_json(second.pricing_rules or "[]"))
		self.assertEqual(second.discount_percentage, 0)
		self.assertEqual(second.rate, 109)

	def test_removing_a_paid_row_reprices_the_surviving_mixed_group(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_pricing_rule

		order = make_mixed_pricing_order("PR Remove Mixed Row")
		first, second = order.items
		rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=first.item_group,
			mixed_conditions=1,
			min_qty=2,
			discount_percentage=5,
		)
		order.process_item_selection(first.idx)
		self.assertEqual(frappe.parse_json(second.pricing_rules), [rule.name])
		self.assertEqual(second.rate, 95)

		order.remove(first)
		args = order.as_dict()
		args["items"] = []
		args.price_list = order.selling_price_list
		[update] = apply_pricing_rule(args, doc=order.as_dict(), reprice_applied_mixed_rules=True)
		self.assertEqual(update.name, second.name)
		self.assertFalse(update.pricing_rules)
		self.assertEqual(update.rate, 100)

	@ERPNextTestSuite.change_settings("Selling Settings", {"fallback_to_default_price_list": 0})
	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_insert_price_list_rate_if_missing": 0})
	def test_missing_coupon_replacement_price_does_not_block_selected_row(self):
		order = make_mixed_pricing_order("PR Missing Sibling Price")
		first, second = order.items
		mixed_rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=first.item_group,
			mixed_conditions=1,
			min_qty=2,
			discount_percentage=5,
		)
		coupon_rule = make_item_pricing_rule(
			second.item_code, rate_or_discount="Rate", rate=40, coupon_code_based=1
		)
		frappe.get_doc(
			"Item Price", {"item_code": second.item_code, "price_list": order.selling_price_list}
		).delete()
		# The draft still has the fixed rate, but the coupon has been removed.
		second.update(
			{"price_list_rate": 40, "rate": 40, "pricing_rules": frappe.as_json([coupon_rule.name])}
		)
		args = order.as_dict()
		args.price_list = order.selling_price_list
		args["items"] = [{**first.as_dict(), "child_docname": first.name}]

		[update] = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertEqual(update.name, first.name)
		self.assertEqual(frappe.parse_json(update.pricing_rules), [mixed_rule.name])
		self.assertTrue(any("Set an Item Price" in msg["message"] for msg in frappe.get_message_log()))
		sibling_args = {**args, "items": [{**second.as_dict(), "child_docname": second.name}]}
		with self.assertRaises(frappe.ValidationError):
			apply_price_list(sibling_args, doc=order.as_dict())

		make_item_price(second.item_code, order.selling_price_list, 100)
		updates = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertEqual([row.name for row in updates], [first.name, second.name])
		self.assertEqual(updates[1].price_list_rate, 100)
		self.assertEqual(frappe.parse_json(updates[1].pricing_rules), [mixed_rule.name])

	def test_sibling_rule_conflict_does_not_block_selected_row(self):
		from erpnext.accounts.doctype.pricing_rule.utils import MultiplePricingRuleConflict

		order = make_mixed_pricing_order("PR Sibling Conflict")
		first, second = order.items
		mixed_rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=first.item_group,
			mixed_conditions=1,
			min_qty=2,
			discount_percentage=5,
		)
		conflicting_rules = [
			make_item_pricing_rule(second.item_code, discount_percentage=discount) for discount in (10, 15)
		]
		args = order.as_dict()
		args.price_list = order.selling_price_list
		args["items"] = [{**first.as_dict(), "child_docname": first.name}]
		frappe.clear_messages()
		[update] = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertEqual(update.name, first.name)
		self.assertEqual(frappe.parse_json(update.pricing_rules), [mixed_rule.name])
		messages = frappe.get_message_log()
		self.assertTrue(
			any(
				msg.get("indicator") == "orange"
				and all(rule.name in msg.message for rule in conflicting_rules)
				for msg in messages
			)
		)
		self.assertFalse(any(msg.get("raise_exception") for msg in messages))

		args["items"] = [{**second.as_dict(), "child_docname": second.name}]
		with self.assertRaises(MultiplePricingRuleConflict):
			apply_price_list(args, doc=order.as_dict())

	def test_deleted_mixed_gift_row_reports_only_enforced_gift_rules(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import remove_pricing_rules

		order = make_mixed_pricing_order("PR Delete Mixed Gift")
		first, second = order.items
		gift = make_item("PR Delete Mixed Gift Free", {"is_stock_item": 0}).name
		gift_rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=first.item_group,
			mixed_conditions=1,
			min_qty=2,
			price_or_product_discount="Product",
			free_item=gift,
			free_qty=1,
		)
		selected_rule = make_item_pricing_rule(first.item_code, discount_percentage=5)
		order.process_item_selection(first.idx)
		self.assertEqual(frappe.parse_json(first.pricing_rules), [selected_rule.name])
		self.assertEqual(frappe.parse_json(second.pricing_rules), [gift_rule.name])
		self.assertEqual(
			[(row.item_code, row.pricing_rules) for row in order.items if row.is_free_item],
			[(gift, gift_rule.name)],
		)

		order.remove(second)
		removed_row = {
			field: second.get(field) for field in ("item_code", "pricing_rules", "parenttype", "parent")
		}
		[removed] = remove_pricing_rules([removed_row])
		self.assertEqual(removed.removed_free_item_rules, [gift_rule.name])
		self.assertFalse(removed.removed_same_item_gift_rules)
		gift_rule.dont_enforce_free_item_qty = 1
		gift_rule.save()
		[removed] = remove_pricing_rules([removed_row])
		self.assertFalse(removed.removed_free_item_rules)
		same_item_gift = make_item_pricing_rule(
			second.item_code, price_or_product_discount="Product", same_item=1, free_qty=1
		)
		removed_row["pricing_rules"] = frappe.as_json([gift_rule.name, same_item_gift.name])
		[removed] = remove_pricing_rules([removed_row])
		self.assertEqual(removed.removed_free_item_rules, [same_item_gift.name])
		self.assertEqual(removed.removed_same_item_gift_rules, [same_item_gift.name])

	def test_item_selection_refreshes_sibling_stock_uom_rate_and_gross_profit(self):
		from frappe.handler import run_doc_method

		from erpnext.selling.doctype.quotation.test_quotation import make_quotation

		order = make_mixed_pricing_order("PR Mixed Sibling Rates")
		group = order.items[0].item_group
		for min_qty, max_qty, discount in ((3, 3, 10), (4, 0, 100)):
			make_item_pricing_rule(
				apply_on="Item Group",
				item_group=group,
				mixed_conditions=1,
				min_qty=min_qty,
				max_qty=max_qty,
				discount_percentage=discount,
			)
		quotation = make_quotation(
			do_not_save=True,
			selling_price_list=order.selling_price_list,
			item_list=[
				{
					field: row.get(field)
					for field in (
						"name",
						"item_code",
						"item_group",
						"qty",
						"uom",
						"stock_uom",
						"stock_qty",
						"conversion_factor",
						"price_list_rate",
						"rate",
					)
				}
				for row in order.items
			],
		)
		quotation.conversion_rate = quotation.plc_conversion_rate = 1
		quotation.price_list_currency = quotation.currency
		for doc in (order, quotation):
			selected, sibling = doc.items
			sibling.conversion_factor = sibling.stock_qty = 2
			sibling.valuation_rate = 20
			sibling.stock_uom_rate = 50
			sibling.gross_profit = 60
			for qty, expected_rate, expected_profit in ((1, 90, 50), (2, 0, -40)):
				with self.subTest(doctype=doc.doctype, qty=qty):
					selected.qty = qty
					with patch.dict(frappe.response, {"docs": []}):
						run_doc_method(
							"process_item_selection",
							docs=frappe.as_json(doc),
							args={"item_idx": selected.idx},
						)
						[doc] = frappe.response.docs
					selected, sibling = doc.items
					self.assertEqual(sibling.rate, expected_rate)
					self.assertEqual(sibling.stock_uom_rate, expected_rate / 2)
					self.assertEqual(sibling.gross_profit, expected_profit)

	def test_item_selection_requires_read_access_to_reprice_a_sibling(self):
		from frappe.handler import run_doc_method
		from frappe.share import add as share_document

		from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_pricing_rule

		order = make_mixed_pricing_order("PR Sibling Item Permission")
		selected, sibling = order.items
		gift = make_item("PR Sibling Item Permission Gift", {"is_stock_item": 0}).name
		selected_rule = make_item_pricing_rule(selected.item_code, discount_percentage=5)
		mixed_fields = {
			"apply_on": "Item Group",
			"item_group": sibling.item_group,
			"mixed_conditions": 1,
			"min_qty": 2,
			"apply_multiple_pricing_rules": 1,
			"has_priority": 1,
		}
		make_item_pricing_rule(discount_percentage=10, priority="1", **mixed_fields)
		gift_rule = make_item_pricing_rule(
			price_or_product_discount="Product", free_item=gift, free_qty=1, priority="2", **mixed_fields
		)
		make_item_pricing_rule(
			sibling.item_code,
			price_or_product_discount="Product",
			free_item=gift,
			free_qty=1,
			condition='po_no == "Exclusive Gift"',
		)
		order_with_gift = frappe.get_doc(order.as_dict())
		order_with_gift.process_item_selection(selected.idx)
		self.assertEqual([row.item_code for row in order_with_gift.items if row.is_free_item], [gift])
		user = frappe.get_doc(
			doctype="User",
			email="pr-sibling-item-permission@example.com",
			first_name="Sales User",
			send_welcome_email=0,
			roles=[{"role": "Sales User"}],
		).insert()
		frappe.get_doc(
			doctype="User Permission",
			user=user.name,
			allow="Item",
			for_value=selected.item_code,
			applicable_for="Item",
		).insert()

		for can_read_sibling, can_read_gift in ((False, False), (True, False), (True, True)):
			if can_read_sibling and not can_read_gift:
				share_document("Item", sibling.item_code, user=user.name, read=1)
			if can_read_gift:
				share_document("Item", gift, user=user.name, read=1)
			with (
				self.subTest(can_read_sibling=can_read_sibling, can_read_gift=can_read_gift),
				self.set_user(user.name),
			):
				self.assertEqual(frappe.has_permission("Item", doc=sibling.item_code), can_read_sibling)
				self.assertEqual(frappe.has_permission("Item", doc=gift), can_read_gift)
				with patch.dict(frappe.response, {"docs": []}):
					run_doc_method(
						"process_item_selection",
						docs=frappe.as_json(order),
						args={"item_idx": selected.idx},
					)
					[updated] = frappe.response.docs
				self.assertEqual(frappe.parse_json(updated.items[0].pricing_rules), [selected_rule.name])
				self.assertEqual(updated.items[1].rate, 90 if can_read_sibling else 100)
				self.assertEqual(
					[row.item_code for row in updated.items if row.is_free_item],
					[gift] if can_read_gift else [],
				)

				if can_read_sibling and not can_read_gift:
					with patch.dict(frappe.response, {"docs": []}):
						run_doc_method(
							"process_item_selection",
							docs=frappe.as_json(order_with_gift),
							args={"item_idx": selected.idx},
						)
						[existing] = frappe.response.docs
					self.assertIn(gift_rule.name, frappe.parse_json(existing.items[1].pricing_rules))
					self.assertEqual([row.item_code for row in existing.items if row.is_free_item], [gift])

					updated.po_no = "Exclusive Gift"
					updated.ignore_pricing_rule = 0
					updated.process_item_selection(selected.idx)
					self.assertEqual(updated.items[1].rate, 90)
					self.assertFalse(any(row.is_free_item for row in updated.items))

				legacy_args = order.as_dict()
				legacy_args.price_list = order.selling_price_list
				legacy_args["items"] = [{**selected.as_dict(), "child_docname": selected.name}]
				legacy_updates = apply_pricing_rule(
					legacy_args, doc=order.as_dict(), reprice_applied_mixed_rules=True
				)
				price_list_updates = apply_price_list(legacy_args, doc=order.as_dict())["children"]
				for updates in (legacy_updates, price_list_updates):
					self.assertEqual(
						[row.name for row in updates],
						[selected.name, sibling.name] if can_read_sibling else [selected.name],
					)
					if can_read_sibling:
						self.assertEqual(updates[1].priced_item_code, sibling.item_code)
						self.assertEqual(updates[1].discount_percentage, 10)
						self.assertEqual(
							[row["item_code"] for row in updates[1].free_item_data],
							[gift] if can_read_gift else [],
						)

	def test_price_list_uses_the_refreshed_price_for_mixed_rule_totals(self):
		order = make_mixed_pricing_order("PR Mixed Packing Price")
		selected, sibling = order.items
		frappe.get_doc(
			doctype="Item Price",
			item_code=selected.item_code,
			price_list=order.selling_price_list,
			price_list_rate=60,
			packing_unit=2,
			valid_from=order.transaction_date,
		).insert()
		rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=selected.item_group,
			mixed_conditions=1,
			min_amt=250,
			discount_percentage=5,
		)
		selected.qty = selected.stock_qty = 3
		order.process_item_selection(selected.idx)
		self.assertEqual(frappe.parse_json(sibling.pricing_rules), [rule.name])

		for qty, rate, expected_rules in ((2, 60, []), (3, 100, [rule.name])):
			with self.subTest(qty=qty):
				selected.qty = selected.stock_qty = qty
				args = order.as_dict()
				args.price_list = order.selling_price_list
				args["items"] = [{**selected.as_dict(), "child_docname": selected.name}]
				previous_rate = selected.price_list_rate
				updates = apply_price_list(args, doc=order)["children"]
				self.assertEqual(selected.price_list_rate, previous_rate)
				self.assertEqual([row.name for row in updates], [selected.name, sibling.name])
				self.assertEqual(updates[0].price_list_rate, rate)
				for row, details in zip(order.items, updates, strict=True):
					self.assertEqual(frappe.parse_json(details.pricing_rules or "[]"), expected_rules)
					row.pricing_rules = details.pricing_rules
				selected.price_list_rate = rate

	def test_full_price_list_refresh_prices_all_rows_before_evaluating_mixed_rules(self):
		order = make_mixed_pricing_order("PR Full Mixed Price Refresh")
		rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=order.items[0].item_group,
			mixed_conditions=1,
			min_amt=310,
			discount_percentage=5,
		)
		for row in order.items:
			row.qty = row.stock_qty = 2
		order.process_item_selection(order.items[0].idx)
		for row, price in zip(order.items, (60, 80), strict=True):
			self.assertEqual(frappe.parse_json(row.pricing_rules), [rule.name])
			frappe.get_doc(
				doctype="Item Price",
				item_code=row.item_code,
				price_list=order.selling_price_list,
				price_list_rate=price,
				packing_unit=2,
				valid_from=order.transaction_date,
			).insert()

		for as_doc in (False, True):
			with self.subTest(as_doc=as_doc):
				args = order.as_dict()
				args.price_list = order.selling_price_list
				args["items"] = [{**row.as_dict(), "child_docname": row.name} for row in order.items]
				doc = order if as_doc else frappe.as_json(order)
				result = apply_price_list(args, as_doc=as_doc, doc=doc)
				children = result["items"] if as_doc else result["children"]
				self.assertEqual([row["price_list_rate"] for row in children], [60, 80])
				self.assertFalse(any(row.get("pricing_rules") for row in children))
				self.assertEqual([row.price_list_rate for row in order.items], [100, 100])
				self.assertEqual(
					[frappe.parse_json(row.pricing_rules) for row in order.items], [[rule.name], [rule.name]]
				)

	def test_item_selection_revokes_the_same_item_gift_for_only_the_affected_item(self):
		order = make_mixed_pricing_order("PR Revoked Same Item Gift")
		first, second = order.items
		gift_rule = make_item_pricing_rule(
			first.item_code, price_or_product_discount="Product", same_item=1, free_qty=1, priority="1"
		)
		gift_rule.append("items", {"item_code": second.item_code})
		gift_rule.save()
		trigger = make_item("PR Revoke Gift Trigger", {"is_stock_item": 0}).name
		make_item_price(trigger, order.selling_price_list, 100)
		mixed = make_item_pricing_rule(
			first.item_code, mixed_conditions=1, min_qty=4, discount_percentage=10, priority="2"
		)
		mixed.append("items", {"item_code": trigger})
		mixed.save()

		order.process_item_selection(first.idx)
		order.process_item_selection(second.idx)
		self.assertEqual(
			{row.item_code for row in order.items if row.is_free_item}, {first.item_code, second.item_code}
		)
		selected = order.append("items", {"name": "trigger-row", "item_code": trigger, "qty": 3})
		order.process_item_selection(selected.idx)
		self.assertEqual(frappe.parse_json(first.pricing_rules), [mixed.name])
		self.assertEqual(frappe.parse_json(second.pricing_rules), [gift_rule.name])
		self.assertEqual([row.item_code for row in order.items if row.is_free_item], [second.item_code])

	def test_item_selection_preserves_the_quantity_of_an_existing_optional_sibling_gift(self):
		order = make_mixed_pricing_order("PR Optional Sibling Gift")
		selected, sibling = order.items
		gift = make_item("PR Optional Sibling Gift Free", {"is_stock_item": 0}).name
		stack = {"apply_multiple_pricing_rules": 1, "has_priority": 1}
		gift_rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=sibling.item_group,
			mixed_conditions=1,
			min_qty=2,
			price_or_product_discount="Product",
			free_item=gift,
			free_qty=1,
			dont_enforce_free_item_qty=1,
			priority="1",
			**stack,
		)
		discount_rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=sibling.item_group,
			mixed_conditions=1,
			min_qty=3,
			discount_percentage=10,
			priority="2",
			**stack,
		)
		selected_rule = make_item_pricing_rule(selected.item_code, discount_percentage=5)
		order.process_item_selection(selected.idx)
		self.assertEqual(frappe.parse_json(selected.pricing_rules), [selected_rule.name])
		self.assertEqual(frappe.parse_json(sibling.pricing_rules), [gift_rule.name])
		[gift_row] = [row for row in order.items if row.is_free_item]
		self.assertEqual(gift_row.qty, 1)

		gift_row.qty = 3
		selected.qty = selected.stock_qty = 2
		args = order.as_dict()
		args.price_list = order.selling_price_list
		args["items"] = [{**selected.as_dict(), "child_docname": selected.name}]
		selected_update, sibling_update = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertFalse(selected_update.get("optional_gift_rules"))
		self.assertEqual(sibling_update.optional_gift_rules, [gift_rule.name])
		self.assertEqual(sibling_update.retained_optional_gift_rules, [gift_rule.name])
		self.assertEqual(sibling_update.free_item_data[0]["qty"], 1)
		order.process_item_selection(selected.idx)
		self.assertEqual(frappe.parse_json(sibling.pricing_rules), [gift_rule.name, discount_rule.name])
		self.assertEqual(sibling.rate, 90)
		self.assertEqual([row.qty for row in order.items if row.is_free_item], [3])

		order.remove(gift_row)
		selected.qty = 1
		order.process_item_selection(selected.idx)
		self.assertEqual(frappe.parse_json(sibling.pricing_rules), [gift_rule.name])
		self.assertFalse(any(row.is_free_item for row in order.items))

		gift_rule.dont_enforce_free_item_qty = 0
		gift_rule.save()
		selected.qty = 2
		order.process_item_selection(selected.idx)
		self.assertEqual(frappe.parse_json(sibling.pricing_rules), [gift_rule.name, discount_rule.name])
		self.assertEqual([row.qty for row in order.items if row.is_free_item], [1])

	def test_selected_optional_gift_keeps_edited_quantity_and_deletion(self):
		order = make_mixed_pricing_order("PR Optional Selected Gift")
		selected = order.items[0]
		gift = make_item("PR Optional Selected Gift Free", {"is_stock_item": 0}).name
		rule = make_item_pricing_rule(
			selected.item_code,
			price_or_product_discount="Product",
			free_item=gift,
			free_qty=1,
			dont_enforce_free_item_qty=1,
		)
		order.process_item_selection(selected.idx)
		[gift_row] = [row for row in order.items if row.is_free_item]
		self.assertEqual(gift_row.qty, 1)

		gift_row.qty = 3
		order.process_item_selection(selected.idx, reset_item_details=True)
		self.assertEqual(gift_row.qty, 3)
		order.remove(gift_row)
		order.process_item_selection(selected.idx, reset_item_details=True)
		self.assertEqual(frappe.parse_json(selected.pricing_rules), [rule.name])
		self.assertFalse(any(row.is_free_item for row in order.items))

		args = order.as_dict()
		args.price_list = order.selling_price_list
		args["items"] = [
			{**selected.as_dict(), "previous_pricing_rules": selected.pricing_rules, "pricing_rules": ""}
		]
		[update] = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertEqual(update.optional_gift_rules, [rule.name])
		self.assertEqual(update.retained_optional_gift_rules, [rule.name])
		self.assertEqual(update.free_item_data[0]["qty"], 1)

	def test_same_item_gift_follows_a_replacement_item(self):
		for optional, existing_gift, shared_gift in (
			(True, True, False),
			(True, False, False),
			(True, True, True),
			(False, True, False),
			(False, True, True),
		):
			with self.subTest(optional=optional, existing_gift=existing_gift, shared_gift=shared_gift):
				order = make_mixed_pricing_order(
					f"PR Same Item Gift {optional} {existing_gift} {shared_gift}"
				)
				selected, replacement = order.items
				old_item, new_item = selected.item_code, replacement.item_code
				order.remove(replacement)
				rule = make_item_pricing_rule(
					old_item,
					price_or_product_discount="Product",
					same_item=1,
					free_qty=1,
					dont_enforce_free_item_qty=optional,
				)
				rule.append("items", {"item_code": new_item})
				rule.save()
				order.process_item_selection(selected.idx)
				[gift] = [row for row in order.items if row.is_free_item]
				self.assertEqual(gift.item_code, old_item)
				if not existing_gift:
					order.remove(gift)
					order.process_item_selection(
						selected.idx, reset_item_details=True, previous_item_code=old_item
					)
					self.assertFalse(any(row.is_free_item for row in order.items))
				if shared_gift:
					order.append("items", {**selected.as_dict(), "name": "other-qualifying-row"})
					gift.qty = 3

				selected.item_code = new_item
				previous_item_code = old_item if not existing_gift or shared_gift or not optional else None
				order.process_item_selection(
					selected.idx, reset_item_details=True, previous_item_code=previous_item_code
				)
				self.assertEqual(frappe.parse_json(selected.pricing_rules), [rule.name])
				expected_gifts = [(old_item, 3), (new_item, 1)] if shared_gift else [(new_item, 1)]
				self.assertEqual(
					[(row.item_code, row.qty) for row in order.items if row.is_free_item], expected_gifts
				)
				if optional and shared_gift:
					new_gift = next(
						row for row in order.items if row.is_free_item and row.item_code == new_item
					)
					order.remove(new_gift)
					order.process_item_selection(selected.idx, reset_item_details=True)
					self.assertEqual([row.item_code for row in order.items if row.is_free_item], [old_item])

	@ERPNextTestSuite.change_settings("Selling Settings", {"maintain_same_sales_rate": 1})
	def test_sibling_cross_item_discount_applies_only_to_its_targets(self):
		from erpnext.selling.doctype.quotation.test_quotation import make_quotation

		order = make_mixed_pricing_order("PR Sibling Cross Item")
		selected, sibling = order.items
		target = make_item(
			"PR Sibling Cross Item Target", {"is_stock_item": 0, "item_group": sibling.item_group}
		)
		quotation = make_quotation(item_code=target.name, qty=1, do_not_submit=True)
		locked = order.append(
			"items",
			{
				"name": "locked-target",
				"item_code": target.name,
				"item_group": sibling.item_group,
				"qty": 1,
				"stock_qty": 1,
				"uom": target.stock_uom,
				"conversion_factor": 1,
				"price_list_rate": 100,
				"quotation_item": quotation.items[0].name,
			},
		)
		stack = {"apply_multiple_pricing_rules": 1, "has_priority": 1}
		mixed_rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=sibling.item_group,
			mixed_conditions=1,
			min_qty=3,
			discount_percentage=5,
			priority="1",
			**stack,
		)
		cross_item_rule = make_item_pricing_rule(
			sibling.item_code,
			apply_rule_on_other="Item Code",
			other_item_code=target.name,
			discount_percentage=10,
			priority="2",
			**stack,
		)
		sibling.pricing_rules = frappe.as_json([cross_item_rule.name])
		args = order.as_dict()
		args.price_list = order.selling_price_list
		args["items"] = [{**selected.as_dict(), "child_docname": selected.name}]

		selected_update, sibling_update = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertEqual([selected_update.name, sibling_update.name], [selected.name, sibling.name])
		self.assertFalse(selected_update.get("apply_rule_on_other_items"))
		self.assertFalse(sibling_update.get("apply_rule_on_other_items"))
		self.assertEqual(frappe.parse_json(sibling_update.pricing_rules), [mixed_rule.name])
		self.assertEqual(sibling_update.discount_percentage, 5)
		args["items"] = [{**sibling.as_dict(), "child_docname": sibling.name}]
		[direct_update, *_] = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertEqual(direct_update.name, sibling.name)
		self.assertEqual(frappe.parse_json(direct_update.apply_rule_on_other_items), [locked.item_code])
		self.assertEqual(direct_update.rate_lock_source_fields, ["quotation_item"])

		reset = remove_pricing_rule_for_item(
			frappe.as_json([cross_item_rule.name]),
			sibling.as_dict(),
			sibling.item_code,
			sibling.price_list_rate,
			doc=order.as_dict(),
		)
		self.assertEqual(reset.applied_on_items, locked.item_code)
		self.assertEqual(reset.rate_lock_source_fields, ["quotation_item"])

		order.process_item_selection(selected.idx)
		self.assertEqual(frappe.parse_json(sibling.pricing_rules), [mixed_rule.name])
		self.assertEqual(sibling.discount_percentage, 5)
		self.assertEqual(sibling.rate, 95)

	def test_mixed_pricing_selects_each_unlocked_siblings_own_rules(self):
		order = make_mixed_pricing_order("PR Own Cross Item Pricing")
		selected, sibling = order.items
		target_item = make_item(
			"PR Own Cross Item Target", {"is_stock_item": 0, "item_group": sibling.item_group}
		)
		target = order.append("items", {**sibling.as_dict(), "name": "target", "item_code": target_item.name})
		mixed = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=sibling.item_group,
			mixed_conditions=1,
			min_qty=3,
			discount_percentage=5,
		)
		cross = make_item_pricing_rule(
			sibling.item_code,
			apply_rule_on_other="Item Code",
			other_item_code=target.item_code,
			discount_percentage=10,
		)
		own = make_item_pricing_rule(target.item_code, discount_percentage=20, has_priority=1, priority="2")
		args = order.as_dict()
		args.price_list = order.selling_price_list
		args["items"] = [{**selected.as_dict(), "child_docname": selected.name}]

		_, sibling_update, target_update = apply_price_list(args, doc=order.as_dict())["children"]
		for update, rule, discount in ((sibling_update, mixed, 5), (target_update, own, 20)):
			self.assertEqual(frappe.parse_json(update.pricing_rules), [rule.name])
			self.assertEqual(update.discount_percentage, discount)
			self.assertFalse(update.get("apply_rule_on_other_items"))

		order.process_item_selection(selected.idx)
		self.assertEqual((sibling.rate, target.rate), (95, 80))
		own.disable = 1
		own.save()
		_, target_update = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertEqual(target_update.name, target.name)
		self.assertEqual(frappe.parse_json(target_update.pricing_rules), [cross.name])
		self.assertEqual(target_update.discount_percentage, 10)
		self.assertFalse(target_update.get("apply_rule_on_other_items"))

	@ERPNextTestSuite.change_settings("Selling Settings", {"maintain_same_sales_rate": 1})
	def test_mixed_pricing_does_not_change_sibling_linked_to_unreadable_source(self):
		from erpnext.selling.doctype.quotation.test_quotation import make_quotation
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		order = make_mixed_pricing_order("PR Locked Mixed Sibling")
		first, second = order.items
		rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=first.item_group,
			mixed_conditions=1,
			min_qty=2,
			discount_percentage=5,
		)
		quotation = make_quotation(item_code=second.item_code, qty=1, do_not_submit=True)
		second.quotation_item = quotation.items[0].name
		args = order.as_dict()
		args.price_list = order.selling_price_list
		args["items"] = [{**first.as_dict(), "child_docname": first.name}]

		with patch(
			"erpnext.stock.get_item_details.has_source_doc_permission", return_value=False
		) as can_read:
			source_ctx = frappe._dict(doctype=order.doctype, child_docname=second.name)
			self.assertIsNone(get_rate_locked_source_row(source_ctx, order))
			can_read.assert_called_once_with("Quotation", quotation.name, frappe.session.user)
			[update] = apply_price_list(args, doc=order.as_dict())["children"]
		self.assertEqual(update.name, first.name)
		self.assertEqual(frappe.parse_json(update.pricing_rules), [rule.name])

	def test_mixed_group_reprices_distinct_items_with_batched_rule_lookups(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_pricing_rule

		group = "_Test Item Group Desktops"
		item_codes = [
			make_item(f"PR Mixed Batch {i}", {"is_stock_item": 0, "item_group": group}).name
			for i in range(24)
		]
		stack = {"apply_multiple_pricing_rules": 1, "has_priority": 1}
		mixed_rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=group,
			mixed_conditions=1,
			min_qty=len(item_codes) + 1,
			discount_percentage=5,
			priority="1",
			**stack,
		).name
		item_rule = make_item_pricing_rule(
			item_codes[-1], uom="Nos", discount_percentage=5, apply_discount_on_rate=1, priority="2", **stack
		).name
		invoice = frappe.get_doc(
			doctype="Sales Invoice",
			company="_Test Company",
			currency="INR",
			posting_date=today(),
			items=[
				{
					"name": f"row-{i}",
					"item_code": code,
					"item_group": group,
					"uom": "Nos",
					"qty": 1,
					"stock_qty": 1,
					"price_list_rate": 100,
				}
				for i, code in enumerate(item_codes)
			],
		)
		edited = invoice.items[0]
		invoice.items[-1].pricing_rules = frappe.as_json([item_rule])

		def reprice():
			args = {
				"doctype": invoice.doctype,
				"company": invoice.company,
				"currency": invoice.currency,
				"transaction_date": invoice.posting_date,
				"items": [{**edited.as_dict(), "child_docname": edited.name}],
			}
			with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
				priced = apply_pricing_rule(args, doc=invoice.as_dict())
			queries = [
				str(call.args[0]) for call in sql.call_args_list if "order by coalesce" in str(call.args[0])
			]
			self.assertEqual(sum("tabPricing Rule Item Code" in query for query in queries), 2)
			self.assertEqual(sum("tabPricing Rule Item Group" in query for query in queries), 2)
			return priced

		edited.qty = edited.stock_qty = 2
		priced = reprice()
		self.assertEqual([row.name for row in priced], [row.name for row in invoice.items])
		self.assertEqual([row.discount_percentage for row in priced[:-1]], [5] * (len(item_codes) - 1))
		self.assertAlmostEqual(priced[-1].discount_percentage, 9.75)
		self.assertEqual(frappe.parse_json(priced[-1].pricing_rules), [mixed_rule, item_rule])
		for row, details in zip(invoice.items, priced, strict=True):
			row.pricing_rules = details.pricing_rules

		edited.qty = edited.stock_qty = 3
		self.assertEqual([row.name for row in reprice()], [edited.name])

	def test_repricing_a_mixed_group_returns_all_revoked_gift_rules(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_pricing_rule

		group = "_Test Item Group Desktops"
		item = make_item("PR Stacked Gift Item", {"is_stock_item": 0, "item_group": group}).name
		rules = []
		for i in (1, 2):
			gift = make_item(f"PR Stacked Gift {i}", {"is_stock_item": 0}).name
			rules.append(
				make_item_pricing_rule(
					apply_on="Item Group",
					item_group=group,
					mixed_conditions=1,
					min_qty=3,
					price_or_product_discount="Product",
					free_item=gift,
					free_qty=1,
					apply_multiple_pricing_rules=1,
					has_priority=1,
					priority=str(i),
				).name
			)
		invoice = frappe.get_doc(
			doctype="Sales Invoice",
			company="_Test Company",
			currency="INR",
			posting_date=today(),
			items=[
				{
					"name": f"row-{i}",
					"item_code": item,
					"item_group": group,
					"qty": 1,
					"stock_qty": 1,
					"price_list_rate": 100,
					"pricing_rules": frappe.as_json(rules),
				}
				for i in range(2)
			],
		)
		edited, sibling = invoice.items
		priced = apply_pricing_rule(
			{
				"doctype": invoice.doctype,
				"company": invoice.company,
				"currency": invoice.currency,
				"transaction_date": invoice.posting_date,
				"items": [{**edited.as_dict(), "child_docname": edited.name}],
			},
			doc=invoice.as_dict(),
		)
		self.assertEqual([row.name for row in priced], [edited.name, sibling.name])
		self.assertEqual(priced[1].removed_free_item_rules, rules)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"fetch_valuation_rate_for_internal_transaction": 1}
	)
	def test_item_selection_preserves_internal_valuation_when_a_mixed_rate_rule_starts_applying(self):
		group = "_Test Item Group Desktops"
		items = [
			make_item(code, {"is_stock_item": 0, "item_group": group}).name
			for code in ("PR Mixed Internal A", "PR Mixed Internal B")
		]
		for item in items:
			make_item_price(item, "_Test Price List", 100)
		mixed_rule = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=group,
			mixed_conditions=1,
			min_qty=3,
			rate_or_discount="Rate",
			rate=70,
		).name
		order = make_sales_order(
			do_not_save=True,
			selling_price_list="_Test Price List",
			item_list=[{"item_code": items[0], "qty": 2}],
		)
		order.is_internal_customer = 1
		first = order.items[0]
		first.name = "row-1"
		with patch("erpnext.utilities.transaction_base._get_incoming_rate", return_value=40) as get_rate:
			order.process_item_selection(first.idx)
			self.assertFalse(frappe.parse_json(first.pricing_rules))
			first.rate = 0
			get_rate.reset_mock()
			second = order.append("items", {"name": "row-2", "item_code": items[1], "qty": 1})
			order.process_item_selection(second.idx)
			self.assertEqual([call.kwargs["args"].item_code for call in get_rate.call_args_list], [items[1]])

		self.assertEqual(frappe.parse_json(first.pricing_rules), [mixed_rule])
		self.assertEqual(first.price_list_rate, 70)
		self.assertEqual(first.rate, 0)
		self.assertEqual(first.stock_uom_rate, 0)
		self.assertEqual(second.rate, 40)

	def test_mixed_product_rule_does_not_copy_stacked_price_discounts(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_pricing_rule

		group = "_Test Item Group Desktops"
		first, second, gift = (
			make_item(code, {"is_stock_item": 0, "item_group": group}).name
			for code in ("PR Mixed Product A", "PR Mixed Product B", "PR Mixed Product Gift")
		)
		for item in (first, second):
			make_item_price(item, "_Test Price List", 109)
		stack = {"apply_multiple_pricing_rules": 1, "has_priority": 1, "discount_percentage": 5}
		product = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=group,
			mixed_conditions=1,
			min_qty=2,
			price_or_product_discount="Product",
			free_item=gift,
			free_qty=1,
			priority="1",
			**stack,
		).name
		shared = make_item_pricing_rule(
			apply_on="Item Group",
			item_group=group,
			mixed_conditions=1,
			min_amt=1000,
			priority="2",
			**stack,
		).name
		specific = make_item_pricing_rule(
			first,
			min_qty=10,
			apply_discount_on_rate=1,
			priority="3",
			**stack,
		).name
		order = make_sales_order(
			do_not_save=True,
			selling_price_list="_Test Price List",
			item_list=[
				{"item_code": code, "item_group": group, "qty": qty, "stock_qty": qty, "price_list_rate": 109}
				for code, qty in ((first, 11), (second, 1))
			],
		)
		row_a, row_b = order.items
		row_a.name, row_b.name = "row-1", "row-2"
		args = dict(
			doctype=order.doctype,
			company=order.company,
			customer=order.customer,
			currency=order.currency,
			price_list=order.selling_price_list,
			transaction_date=order.transaction_date,
			items=[{**row_a.as_dict(), "child_docname": row_a.name}],
		)
		priced_a, priced_b = apply_pricing_rule(args, doc=order.as_dict())
		self.assertFalse(priced_a.get("apply_rule_on_other_items"))
		self.assertFalse(priced_b.get("apply_rule_on_other_items"))
		self.assertAlmostEqual(priced_a.discount_percentage, 9.75)
		self.assertEqual(priced_b.discount_percentage, 5)
		self.assertEqual(frappe.parse_json(priced_a.pricing_rules), [product, shared, specific])
		self.assertEqual(frappe.parse_json(priced_b.pricing_rules), [product, shared])
		self.assertEqual(priced_b.free_item_data[0]["item_code"], gift)

		replacement = make_item("PR Mixed Product Replacement", {"is_stock_item": 0}).name
		make_item_price(replacement, "_Test Price List", 109)
		order.process_item_selection(row_a.idx)
		order.process_item_selection(row_b.idx)
		self.assertEqual([row.item_code for row in order.items if row.is_free_item], [gift])

		row_b.item_code = replacement
		order.process_item_selection(row_b.idx, reset_item_details=True)
		self.assertEqual([row.item_code for row in order.items if row.is_free_item], [gift])
		row_b.item_code = second
		order.process_item_selection(row_b.idx, reset_item_details=True)

		row_a.item_code = replacement
		order.process_item_selection(row_a.idx, reset_item_details=True)
		self.assertFalse(any(row.is_free_item for row in order.items))
		order.insert()
		self.assertFalse(any(row.is_free_item for row in order.reload().items))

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


def make_invoice_with_rate(rate, **args):
	si = create_sales_invoice(do_not_save=True, **args)
	si.items[0].price_list_rate = 1000
	si.items[0].rate = rate
	si.payment_schedule = []
	frappe.clear_messages()
	si.insert(ignore_permissions=True)
	return si


def has_unapplied_rule_warning():
	return any("user has not applied the rule" in log["message"] for log in frappe.get_message_log())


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


def make_mixed_pricing_order(name):
	group = "_Test Item Group Desktops"
	rows = []
	for idx in (1, 2):
		item = make_item(f"{name} {idx}", {"is_stock_item": 0, "item_group": group})
		make_item_price(item.name, "_Test Price List", 100)
		rows.append(
			{
				"name": f"row-{idx}",
				"item_code": item.name,
				"item_group": group,
				"qty": 1,
				"stock_qty": 1,
				"uom": item.stock_uom,
				"stock_uom": item.stock_uom,
				"conversion_factor": 1,
				"price_list_rate": 100,
				"rate": 100,
			}
		)
	order = make_sales_order(do_not_save=True, selling_price_list="_Test Price List", item_list=rows)
	order.conversion_rate = order.plc_conversion_rate = 1
	order.price_list_currency = order.currency
	return order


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
