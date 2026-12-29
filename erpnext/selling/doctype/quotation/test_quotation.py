# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
from unittest.mock import patch

import frappe
from frappe.tests import change_settings
from frappe.utils import add_days, add_months, flt, getdate, nowdate

from erpnext.controllers.accounts_controller import InvalidQtyError, update_child_qty_rate
from erpnext.crm.doctype.opportunity.test_opportunity import make_opportunity
from erpnext.selling.doctype.quotation.mapper import make_revision, make_sales_invoice, make_sales_order
from erpnext.selling.doctype.quotation.quotation import get_open_count
from erpnext.setup.doctype.currency_exchange.test_currency_exchange import (
	patched_requests_get,
	test_exchange_values,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestQuotation(ERPNextTestSuite):
	def setUp(self):
		self.load_test_records("Quotation")
		self.lost_reason = "_Test Quotation Lost Reason"
		if not frappe.db.exists("Quotation Lost Reason", self.lost_reason):
			frappe.get_doc(
				{"doctype": "Quotation Lost Reason", "order_lost_reason": self.lost_reason}
			).insert()

	def test_update_child_quotation_add_item(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item_1 = frappe.get_doc("Item", "_Test Item")
		item_2 = make_item("_Test Item 1")

		item_list = [
			{"item_code": item_1.item_code, "warehouse": "", "qty": 10, "rate": 300},
			{"item_code": item_2.item_code, "warehouse": "", "qty": 5, "rate": 400},
		]

		qo = make_quotation(item_list=item_list)
		first_item = qo.get("items")[0]
		second_item = qo.get("items")[1]
		trans_item = json.dumps(
			[
				{
					"item_code": first_item.item_code,
					"rate": first_item.rate,
					"qty": 11,
					"docname": first_item.name,
				},
				{
					"item_code": second_item.item_code,
					"rate": second_item.rate,
					"qty": second_item.qty,
					"docname": second_item.name,
					"description": "test",
				},
				{"item_code": "_Test Item 2", "rate": 100, "qty": 7},
			]
		)

		update_child_qty_rate("Quotation", trans_item, qo.name)
		qo.reload()
		self.assertEqual(qo.get("items")[0].qty, 11)
		self.assertEqual(qo.get("items")[-1].rate, 100)
		self.assertEqual(qo.get("items")[1].description, "test")

	def test_update_items_keeps_price_list_rate_on_new_row(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item_code = make_item("_Test Update Items Priced Item").name
		qo = make_quotation()
		existing_row = qo.items[0]
		trans_items = [
			{
				"item_code": existing_row.item_code,
				"rate": existing_row.rate,
				"qty": existing_row.qty,
				"docname": existing_row.name,
			},
			{"item_code": item_code, "rate": 900, "price_list_rate": 1000, "qty": 1},
		]

		update_child_qty_rate("Quotation", json.dumps(trans_items), qo.name)

		new_row = qo.reload().items[-1]
		self.assertEqual(new_row.price_list_rate, 1000)
		self.assertEqual(new_row.discount_amount, 100)

	def test_update_items_keeps_zero_rate_on_priced_row(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item_code = make_item("_Test Update Items Priced Item").name
		qo = make_quotation()
		existing_row = qo.items[0]
		trans_items = [
			{
				"item_code": existing_row.item_code,
				"rate": existing_row.rate,
				"qty": existing_row.qty,
				"docname": existing_row.name,
			},
			{"item_code": item_code, "rate": 0, "price_list_rate": 1000, "qty": 1},
		]

		update_child_qty_rate("Quotation", json.dumps(trans_items), qo.name)

		new_row = qo.reload().items[-1]
		self.assertEqual(new_row.rate, 0)
		self.assertEqual(new_row.discount_amount, 1000)

	def test_disallow_due_date_before_transaction_date(self):
		qo = make_quotation(qty=3, do_not_submit=1)
		qo.payment_schedule[0].due_date = add_days(qo.transaction_date, -2)
		self.assertRaises(frappe.ValidationError, qo.save)

	def test_update_child_rate_change(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item_1 = frappe.get_doc("Item", "_Test Item")
		item_2 = make_item("_Test Item 1")

		item_list = [
			{"item_code": item_1.item_code, "warehouse": "_Test Warehouse - _TC", "qty": 10, "rate": 300},
			{"item_code": item_2.item_code, "warehouse": "_Test Warehouse - _TC", "qty": 5, "rate": 400},
		]

		qo = make_quotation(item_list=item_list)
		so = make_sales_order(qo.name, args={"filtered_children": [qo.items[0].name]})
		so.delivery_date = nowdate()
		so.submit()
		qo.reload()
		trans_item = json.dumps(
			[
				{
					"item_code": qo.items[0].item_code,
					"rate": 5000,
					"qty": qo.items[0].qty,
					"docname": qo.items[0].name,
				},
				{
					"item_code": qo.items[1].item_code,
					"rate": qo.items[1].rate,
					"qty": qo.items[1].qty,
					"docname": qo.items[1].name,
				},
			]
		)
		self.assertRaises(frappe.ValidationError, update_child_qty_rate, "Quotation", trans_item, qo.name)
		trans_item = json.dumps(
			[
				{
					"item_code": qo.items[0].item_code,
					"rate": qo.items[0].rate,
					"qty": qo.items[0].qty,
					"docname": qo.items[0].name,
				},
				{
					"item_code": qo.items[1].item_code,
					"rate": 50,
					"qty": qo.items[1].qty,
					"docname": qo.items[1].name,
				},
			]
		)
		update_child_qty_rate("Quotation", trans_item, qo.name)
		qo.reload()
		self.assertEqual(qo.items[1].rate, 50)

	def test_update_child_removing_item(self):
		qo = make_quotation(qty=10)
		sales_order = make_sales_order(qo.name)
		sales_order.delivery_date = nowdate()

		trans_item = json.dumps(
			[
				{
					"item_code": qo.items[0].item_code,
					"rate": qo.items[0].rate,
					"qty": qo.items[0].qty,
					"docname": qo.items[0].name,
				},
				{"item_code": "_Test Item 2", "rate": 100, "qty": 7},
			]
		)

		update_child_qty_rate("Quotation", trans_item, qo.name)
		sales_order.submit()
		qo.reload()
		self.assertEqual(qo.status, "Partially Ordered")

		trans_item = json.dumps([{"item_code": "_Test Item 2", "rate": 100, "qty": 7}])

		# check if items having a sales order can be removed
		self.assertRaises(frappe.ValidationError, update_child_qty_rate, "Quotation", trans_item, qo.name)

		trans_item = json.dumps(
			[
				{
					"item_code": qo.items[0].item_code,
					"rate": qo.items[0].rate,
					"qty": qo.items[0].qty,
					"docname": qo.items[0].name,
				}
			]
		)

		# remove item with no sales order
		update_child_qty_rate("Quotation", trans_item, qo.name)
		qo.reload()
		self.assertEqual(len(qo.get("items")), 1)

	def test_update_child_qty_with_uom_conversion_factor(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 5}])
		quotation = make_quotation(item_code=item.item_code, qty=6, uom="Box", do_not_submit=1)
		quotation.submit()

		sales_order = make_sales_order(quotation.name)
		sales_order.delivery_date = nowdate()
		sales_order.items[0].qty = 2
		sales_order.save()
		sales_order.submit()

		quotation.reload()
		self.assertEqual(quotation.items[0].ordered_qty, 10)

		def update_qty(qty, conversion_factor=None):
			item = quotation.items[0]
			trans_items = json.dumps(
				[
					{
						"item_code": item.item_code,
						"description": item.description,
						"rate": item.rate,
						"qty": qty,
						"uom": item.uom,
						"conversion_factor": conversion_factor or item.conversion_factor,
						"docname": item.name,
					}
				]
			)
			update_child_qty_rate("Quotation", trans_items, quotation.name)

		update_qty(5, conversion_factor=2)
		quotation.reload()
		self.assertEqual(quotation.items[0].conversion_factor, 2)
		self.assertEqual(quotation.items[0].stock_qty, 10)

		self.assertRaises(frappe.ValidationError, update_qty, 4)

	def test_quotation_qty(self):
		qo = make_quotation(qty=0, do_not_save=True)
		with self.assertRaises(InvalidQtyError):
			qo.save()

		# No error with qty=1
		qo.items[0].qty = 1
		qo.save()
		self.assertEqual(qo.items[0].qty, 1)

	def test_quotation_zero_qty_cannot_be_forced_by_the_client(self):
		qo = make_quotation(qty=0, do_not_save=True)
		qo.has_unit_price_items = 1

		self.assertRaises(InvalidQtyError, qo.save)

	def test_quotation_zero_qty(self):
		"""
		Test if Quote with zero qty (Unit Price Item) is conditionally allowed.
		"""
		qo = make_quotation(qty=0, do_not_save=True)
		with change_settings("Selling Settings", {"allow_zero_qty_in_quotation": 1}):
			qo.save()
			self.assertEqual(qo.items[0].qty, 0)

	def test_make_quotation_without_terms(self):
		quotation = make_quotation(do_not_save=1)
		self.assertFalse(quotation.get("payment_schedule"))

		quotation.insert()

		self.assertTrue(quotation.payment_schedule)

	def test_terms_attachments_are_copied_to_quotation(self):
		terms = make_terms_and_conditions(copy_attachments_to_transaction=True)
		first_attachment = make_file_attachment(
			"Terms and Conditions",
			terms.name,
			content="First terms attachment",
		)

		quotation = make_quotation(do_not_save=1)
		quotation.tc_name = terms.name
		quotation.insert()

		self.assertEqual(get_attachment_urls("Quotation", quotation.name), {first_attachment.file_url})

		second_attachment = make_file_attachment(
			"Terms and Conditions",
			terms.name,
			content="Second terms attachment",
		)
		quotation.valid_till = add_days(getdate(quotation.valid_till), 1)
		quotation.save()

		quotation_attachments = get_attachment_urls("Quotation", quotation.name)
		self.assertEqual(quotation_attachments, {first_attachment.file_url})
		self.assertNotIn(second_attachment.file_url, quotation_attachments)

		new_terms = make_terms_and_conditions(copy_attachments_to_transaction=True)
		new_terms_attachment = make_file_attachment(
			"Terms and Conditions",
			new_terms.name,
			content="Attachment from updated terms",
		)
		quotation.tc_name = new_terms.name
		quotation.valid_till = add_days(getdate(quotation.valid_till), 1)
		quotation.save()

		self.assertEqual(
			get_attachment_urls("Quotation", quotation.name),
			{first_attachment.file_url, new_terms_attachment.file_url},
		)

	def test_terms_attachments_are_not_copied_when_disabled(self):
		terms = make_terms_and_conditions(copy_attachments_to_transaction=False)
		make_file_attachment(
			"Terms and Conditions",
			terms.name,
			content="Terms attachment should stay on the template",
		)

		quotation = make_quotation(do_not_save=1)
		quotation.tc_name = terms.name
		quotation.insert()

		self.assertFalse(get_attachment_urls("Quotation", quotation.name))

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"automatically_fetch_payment_terms": 1},
	)
	def test_make_sales_order_terms_copied(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order

		quotation = frappe.copy_doc(self.globalTestRecords["Quotation"][0])
		quotation.transaction_date = nowdate()
		quotation.valid_till = add_months(quotation.transaction_date, 1)
		quotation.insert()
		quotation.submit()

		sales_order = make_sales_order(quotation.name)

		self.assertTrue(sales_order.get("payment_schedule"))

	def test_do_not_add_ordered_items_in_new_sales_order(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item("_Test Item for Quotation for SO", {"is_stock_item": 1})

		quotation = make_quotation(qty=5, do_not_submit=True)
		quotation.append(
			"items",
			{
				"item_code": item.name,
				"qty": 5,
				"rate": 100,
				"conversion_factor": 1,
				"uom": item.stock_uom,
				"warehouse": "_Test Warehouse - _TC",
				"stock_uom": item.stock_uom,
			},
		)
		quotation.submit()

		sales_order = make_sales_order(quotation.name)
		sales_order.delivery_date = nowdate()
		self.assertEqual(len(sales_order.items), 2)
		sales_order.remove(sales_order.items[1])
		sales_order.submit()

		sales_order = make_sales_order(quotation.name)
		self.assertEqual(len(sales_order.items), 1)
		self.assertEqual(sales_order.items[0].item_code, item.name)
		self.assertEqual(sales_order.items[0].qty, 5.0)

	def test_gross_profit(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.get_item_details import insert_item_price

		item_doc = make_item("_Test Item for Gross Profit", {"is_stock_item": 1})
		item_code = item_doc.name
		make_stock_entry(item_code=item_code, qty=10, rate=100, target="_Test Warehouse - _TC")

		selling_price_list = frappe.get_all("Price List", filters={"selling": 1}, limit=1)[0].name
		frappe.db.set_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing", 1)
		insert_item_price(
			frappe._dict(
				{
					"item_code": item_code,
					"price_list": selling_price_list,
					"price_list_rate": 300,
					"rate": 300,
					"conversion_factor": 1,
					"discount_amount": 0.0,
					"currency": frappe.db.get_value("Price List", selling_price_list, "currency"),
					"uom": item_doc.stock_uom,
				}
			)
		)

		quotation = make_quotation(
			item_code=item_code, qty=1, rate=300, selling_price_list=selling_price_list
		)
		self.assertEqual(quotation.items[0].valuation_rate, 100)
		self.assertEqual(quotation.items[0].gross_profit, 200)
		frappe.db.set_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing", 0)

	def test_maintain_rate_in_sales_cycle_is_enforced(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order

		maintain_rate = frappe.db.get_single_value("Selling Settings", "maintain_same_sales_rate")
		frappe.db.set_single_value("Selling Settings", "maintain_same_sales_rate", 1)

		quotation = frappe.copy_doc(self.globalTestRecords["Quotation"][0])
		quotation.transaction_date = nowdate()
		quotation.valid_till = add_months(quotation.transaction_date, 1)
		quotation.insert()
		quotation.submit()

		sales_order = make_sales_order(quotation.name)
		sales_order.items[0].rate = 1
		self.assertRaises(frappe.ValidationError, sales_order.save)

		frappe.db.set_single_value("Selling Settings", "maintain_same_sales_rate", maintain_rate)

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"maintain_same_sales_rate": 1, "maintain_same_rate_action": "Stop"}
	)
	def test_maintain_rate_from_quotation_for_internal_customer(self):
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer

		customer = create_internal_customer(represents_company="_Test Company")
		quotation = make_quotation(party_name=customer, rate=100)
		sales_order = make_sales_order(quotation.name)
		sales_order.delivery_date = add_days(nowdate(), 1)
		sales_order.items[0].rate = 150

		self.assertRaisesRegex(frappe.ValidationError, "Rate must be same as Quotation", sales_order.insert)

	def test_make_sales_order_with_different_currency(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order

		quotation = frappe.copy_doc(self.globalTestRecords["Quotation"][0])
		quotation.transaction_date = nowdate()
		quotation.valid_till = add_months(quotation.transaction_date, 1)
		quotation.insert()
		quotation.submit()

		sales_order = make_sales_order(quotation.name)
		sales_order.currency = "USD"
		sales_order.conversion_rate = 20.0
		sales_order.naming_series = "_T-Quotation-"
		sales_order.transaction_date = nowdate()
		sales_order.delivery_date = nowdate()
		sales_order.insert()

		self.assertEqual(sales_order.currency, "USD")
		self.assertNotEqual(sales_order.currency, quotation.currency)

	def test_sales_order_update_items_refreshes_quotation_ordered_qty(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item1 = make_item().item_code
		item2 = make_item().item_code
		warehouse = "_Test Warehouse - _TC"
		quotation = make_quotation(
			item_list=[
				{"item_code": item1, "qty": 10, "rate": 100, "warehouse": warehouse},
				{"item_code": item2, "qty": 4, "rate": 100, "warehouse": warehouse},
			]
		)

		so = make_sales_order(quotation.name)
		so.delivery_date = nowdate()
		so.insert()
		so.submit()

		quotation.reload()
		self.assertEqual(quotation.status, "Ordered")
		self.assertEqual(quotation.items[0].ordered_qty, 10)
		self.assertEqual(quotation.items[1].ordered_qty, 4)

		# Update Items on the SO: shrink the first row, drop the second
		trans_items = json.dumps(
			[{"item_code": item1, "qty": 4, "rate": so.items[0].rate, "docname": so.items[0].name}]
		)
		update_child_qty_rate("Sales Order", trans_items, so.name)

		quotation.reload()
		self.assertEqual(quotation.items[0].ordered_qty, 4)
		self.assertEqual(quotation.items[1].ordered_qty, 0)
		self.assertEqual(quotation.status, "Partially Ordered")

		# Cancelling the trimmed SO must release everything back to Open
		so.reload()
		so.cancel()
		quotation.reload()
		self.assertEqual(quotation.items[0].ordered_qty, 0)
		self.assertEqual(quotation.items[1].ordered_qty, 0)
		self.assertEqual(quotation.status, "Open")

	@ERPNextTestSuite.change_settings("Stock Settings", {"over_delivery_receipt_allowance": 0})
	def test_sales_order_qty_can_exceed_quotation_qty(self):
		quotation = make_quotation(qty=10)
		so = make_sales_order(quotation.name)
		so.delivery_date = nowdate()
		so.items[0].qty = 15
		so.insert()
		self.assertTrue(has_over_order_warning())

		frappe.clear_messages()
		so.submit()
		self.assertFalse(has_over_order_warning())

		quotation.reload()
		self.assertEqual(quotation.items[0].ordered_qty, 15)
		self.assertEqual(quotation.status, "Ordered")

		trans_items = json.dumps(
			[
				{
					"item_code": so.items[0].item_code,
					"qty": 16,
					"rate": so.items[0].rate,
					"docname": so.items[0].name,
				}
			]
		)
		update_child_qty_rate("Sales Order", trans_items, so.name)
		self.assertTrue(has_over_order_warning())

	def test_get_items_rejects_quotation_with_mismatched_header(self):
		quotation_a = make_quotation(party_name="_Test Customer", qty=1)
		sales_order = make_sales_order(quotation_a.name)

		# A different customer cannot be merged into a target that already has rows
		quotation_b = make_quotation(party_name="_Test Customer 1", qty=1)
		self.assertRaises(frappe.ValidationError, make_sales_order, quotation_b.name, sales_order)

		# The same customer still merges into the existing target
		quotation_c = make_quotation(party_name="_Test Customer", qty=2)
		merged = make_sales_order(quotation_c.name, sales_order)
		self.assertEqual(len(merged.items), 2)

	def test_quotation_update_items_recomputes_status(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item1 = make_item().item_code
		item2 = make_item().item_code
		warehouse = "_Test Warehouse - _TC"
		quotation = make_quotation(
			item_list=[
				{"item_code": item1, "qty": 2, "rate": 100, "warehouse": warehouse},
				{"item_code": item2, "qty": 2, "rate": 100, "warehouse": warehouse},
			]
		)

		so = make_sales_order(quotation.name, args={"filtered_children": [quotation.items[0].name]})
		so.delivery_date = nowdate()
		so.insert()
		so.submit()

		quotation.reload()
		self.assertEqual(quotation.status, "Partially Ordered")

		# Dropping the un-ordered row makes the quotation fully ordered; status must follow
		row = quotation.items[0]
		trans_items = json.dumps(
			[{"item_code": row.item_code, "qty": row.qty, "rate": row.rate, "docname": row.name}]
		)
		update_child_qty_rate("Quotation", trans_items, quotation.name)

		quotation.reload()
		self.assertEqual(quotation.status, "Ordered")

		# An Ordered quotation refuses further Update Items, even from the API
		row = quotation.items[0]
		raised = json.dumps([{"item_code": row.item_code, "qty": 5, "rate": row.rate, "docname": row.name}])
		self.assertRaises(frappe.ValidationError, update_child_qty_rate, "Quotation", raised, quotation.name)

	def test_unordered_alternative_set_keeps_quotation_partially_ordered(self):
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "_Test Warehouse - _TC"
		simple = make_item(properties={"is_stock_item": 1}).item_code
		main = make_item(properties={"is_stock_item": 1}).item_code
		alt = make_item(properties={"is_stock_item": 1}).item_code
		quotation = make_quotation(
			item_list=[
				{"item_code": simple, "qty": 1, "rate": 100, "warehouse": warehouse},
				{"item_code": main, "qty": 1, "rate": 100, "warehouse": warehouse},
				{"item_code": alt, "qty": 1, "rate": 100, "is_alternative": True, "warehouse": warehouse},
			]
		)

		frappe.flags.args = frappe._dict(selected_items=[quotation.items[0]])
		so = make_sales_order(quotation.name)
		frappe.flags.args = frappe._dict()
		so.delivery_date = add_days(so.transaction_date, 10)
		so.insert()
		so.submit()

		self.assertEqual(len(so.items), 1)
		self.assertEqual(so.items[0].item_code, simple)
		quotation.reload()
		self.assertEqual(quotation.status, "Partially Ordered")

	def test_make_sales_order(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order

		quotation = frappe.copy_doc(self.globalTestRecords["Quotation"][0])
		quotation.transaction_date = nowdate()
		quotation.valid_till = add_months(quotation.transaction_date, 1)
		quotation.insert()

		self.assertRaises(frappe.ValidationError, make_sales_order, quotation.name)
		quotation.submit()

		sales_order = make_sales_order(quotation.name)

		self.assertEqual(sales_order.doctype, "Sales Order")
		self.assertEqual(len(sales_order.get("items")), 1)
		self.assertEqual(sales_order.get("items")[0].doctype, "Sales Order Item")
		self.assertEqual(sales_order.get("items")[0].prevdoc_docname, quotation.name)
		self.assertEqual(sales_order.customer, "_Test Customer")

		sales_order.naming_series = "_T-Quotation-"
		sales_order.transaction_date = nowdate()
		sales_order.delivery_date = nowdate()
		sales_order.insert()

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{
			"add_taxes_from_item_tax_template": 0,
			"add_taxes_from_taxes_and_charges_template": 0,
			"automatically_fetch_payment_terms": 1,
		},
	)
	def test_make_sales_order_with_terms(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order

		quotation = frappe.copy_doc(self.globalTestRecords["Quotation"][0])
		quotation.transaction_date = nowdate()
		quotation.valid_till = add_months(quotation.transaction_date, 1)
		quotation.update({"payment_terms_template": "_Test Payment Term Template"})
		quotation.insert()

		self.assertRaises(frappe.ValidationError, make_sales_order, quotation.name)
		quotation.save()
		quotation.submit()

		self.assertEqual(quotation.payment_schedule[0].payment_amount, 500.00)
		self.assertEqual(quotation.payment_schedule[0].due_date, quotation.transaction_date)
		self.assertEqual(quotation.payment_schedule[1].payment_amount, 500.00)
		self.assertEqual(quotation.payment_schedule[1].due_date, add_days(quotation.transaction_date, 30))

		sales_order = make_sales_order(quotation.name)

		self.assertEqual(sales_order.doctype, "Sales Order")
		self.assertEqual(len(sales_order.get("items")), 1)
		self.assertEqual(sales_order.get("items")[0].doctype, "Sales Order Item")
		self.assertEqual(sales_order.get("items")[0].prevdoc_docname, quotation.name)
		self.assertEqual(sales_order.customer, "_Test Customer")

		sales_order.naming_series = "_T-Quotation-"
		sales_order.transaction_date = nowdate()
		sales_order.delivery_date = nowdate()
		sales_order.insert()

		# Remove any unknown taxes if applied
		sales_order.set("taxes", [])
		sales_order.save()

		self.assertEqual(sales_order.payment_schedule[0].payment_amount, 500.00)
		self.assertEqual(
			getdate(sales_order.payment_schedule[0].due_date), getdate(quotation.transaction_date)
		)
		self.assertEqual(sales_order.payment_schedule[1].payment_amount, 500.00)
		self.assertEqual(
			getdate(sales_order.payment_schedule[1].due_date),
			getdate(add_days(quotation.transaction_date, 30)),
		)

	def test_valid_till_before_transaction_date(self):
		quotation = frappe.copy_doc(self.globalTestRecords["Quotation"][0])
		quotation.valid_till = add_days(quotation.transaction_date, -1)
		self.assertRaises(frappe.ValidationError, quotation.validate)

	@ERPNextTestSuite.change_settings("CRM Settings", {"default_valid_till": "30"})
	def test_default_validity_days_set_on_server(self):
		quotation = make_quotation(do_not_submit=1)
		self.assertEqual(getdate(quotation.valid_till), getdate(add_days(quotation.transaction_date, 30)))

	def test_so_from_expired_quotation(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order

		frappe.db.set_single_value("Selling Settings", "allow_sales_order_creation_for_expired_quotation", 0)

		quotation = frappe.copy_doc(self.globalTestRecords["Quotation"][0])
		quotation.valid_till = add_days(nowdate(), -1)
		quotation.insert()
		quotation.submit()

		self.assertRaises(frappe.ValidationError, make_sales_order, quotation.name)

		frappe.db.set_single_value("Selling Settings", "allow_sales_order_creation_for_expired_quotation", 1)

		make_sales_order(quotation.name)

	def test_revision_names_follow_the_original(self):
		quotation = make_quotation()

		first_revision = make_revision(quotation.name)
		first_revision.insert()
		first_revision.submit()
		second_revision = make_revision(first_revision.name).insert()

		self.assertEqual(first_revision.name, f"{quotation.name}-R1")
		self.assertEqual(second_revision.name, f"{quotation.name}-R2")
		self.assertEqual(second_revision.revision_of, quotation.name)

		third_revision = make_revision(quotation.name).insert()

		self.assertEqual(third_revision.name, f"{quotation.name}-R3")

	def test_every_version_lists_the_other_versions(self):
		quotation = make_quotation()
		first_revision = make_revision(quotation.name)
		first_revision.insert()
		first_revision.submit()
		second_revision = make_revision(first_revision.name).insert()

		counts = get_open_count("Quotation", first_revision.name, ["Quotation", "Sales Order"])

		versions = next(
			link for link in counts["count"]["internal_links_found"] if link["doctype"] == "Quotation"
		)
		self.assertCountEqual(versions["names"], [quotation.name, second_revision.name])

	def test_revision_copies_items_and_clears_validity(self):
		opportunity = make_opportunity(with_items=1)
		quotation = make_quotation(rate=250, do_not_save=1)
		quotation.valid_till = add_days(nowdate(), 10)
		quotation.items[0].prevdoc_doctype = "Opportunity"
		quotation.items[0].prevdoc_docname = opportunity.name
		quotation.insert()
		quotation.submit()

		revision = make_revision(quotation.name).insert()

		self.assertIsNone(revision.valid_till)
		self.assertEqual(revision.items[0].rate, 250)
		self.assertEqual(revision.items[0].prevdoc_docname, opportunity.name)

	def test_latest_revision_is_flagged(self):
		quotation = make_quotation()
		self.assertEqual(quotation.is_latest_revision, 0)

		first_revision = make_revision(quotation.name)
		first_revision.insert()
		first_revision.submit()
		second_revision = make_revision(first_revision.name)
		second_revision.insert()
		second_revision.submit()

		self.assertEqual(self.get_latest_revision_flags(quotation), [0, 0, 1])

		second_revision.cancel()

		self.assertEqual(self.get_latest_revision_flags(quotation), [0, 1, 0])
		# cancelling the active version reactivates the latest remaining one
		self.assertEqual(frappe.db.get_value("Quotation", first_revision.name, "is_active"), 1)
		self.assertEqual(frappe.db.get_value("Quotation", quotation.name, "is_active"), 0)

	def get_latest_revision_flags(self, quotation):
		return [
			frappe.db.get_value("Quotation", name, "is_latest_revision")
			for name in (quotation.name, f"{quotation.name}-R1", f"{quotation.name}-R2")
		]

	def test_submitting_a_revision_deactivates_other_versions(self):
		quotation = make_quotation()
		first_revision = make_revision(quotation.name)
		first_revision.insert()
		first_revision.submit()
		self.assertEqual(frappe.db.get_value("Quotation", quotation.name, "is_active"), 0)

		second_revision = make_revision(first_revision.name)
		second_revision.insert()
		second_revision.submit()

		self.assertEqual(frappe.db.get_value("Quotation", first_revision.name, "is_active"), 0)
		self.assertEqual(frappe.db.get_value("Quotation", second_revision.name, "is_active"), 1)

	def test_manually_activating_a_version_deactivates_the_others(self):
		quotation = make_quotation()
		revision = make_revision(quotation.name)
		revision.insert()
		revision.submit()
		self.assertEqual(frappe.db.get_value("Quotation", quotation.name, "is_active"), 0)

		original = frappe.get_doc("Quotation", quotation.name)
		original.is_active = 1
		original.save()

		# exactly one version stays active, even when the original is the one reactivated
		self.assertEqual(frappe.db.get_value("Quotation", quotation.name, "is_active"), 1)
		self.assertEqual(frappe.db.get_value("Quotation", revision.name, "is_active"), 0)

	def test_declare_lost_requires_a_reason_without_changing_the_quotation(self):
		quotation = make_quotation()
		quotation.append("lost_reasons", {"lost_reason": self.lost_reason})
		quotation.save()
		previous_status = quotation.status
		previous_reason_names = [row.name for row in quotation.lost_reasons]

		with self.assertRaises(frappe.ValidationError):
			quotation.declare_enquiry_lost([], [], "New detailed reason")

		quotation.reload()
		self.assertEqual(quotation.status, previous_status)
		self.assertEqual(quotation.is_active, 1)
		self.assertFalse(quotation.order_lost_reason)
		self.assertEqual([row.name for row in quotation.lost_reasons], previous_reason_names)
		self.assertEqual([row.lost_reason for row in quotation.lost_reasons], [self.lost_reason])
		self.assertFalse(quotation.competitors)

	def test_declare_lost_with_a_reason(self):
		quotation = make_quotation()

		quotation.declare_enquiry_lost([{"lost_reason": self.lost_reason}], [], "Too expensive")

		quotation.reload()
		self.assertEqual(quotation.status, "Lost")
		self.assertEqual(quotation.is_active, 1)
		self.assertEqual(quotation.order_lost_reason, "Too expensive")
		self.assertEqual([row.lost_reason for row in quotation.lost_reasons], [self.lost_reason])

	def test_cancel_clears_lost_reasons(self):
		quotation = make_quotation()
		quotation.declare_enquiry_lost([{"lost_reason": self.lost_reason}], [], "Too expensive")

		quotation.reload().cancel()

		self.assertFalse(quotation.reload().lost_reasons)

	def test_setting_a_revision_as_lost_sets_other_versions_as_lost(self):
		quotation = make_quotation()
		revision = make_revision(quotation.name)
		revision.insert()
		revision.submit()

		revision.declare_enquiry_lost([{"lost_reason": self.lost_reason}], [])

		self.assertEqual(frappe.db.get_value("Quotation", quotation.name, "status"), "Lost")

	def test_version_cannot_be_set_as_lost_when_another_version_is_ordered(self):
		quotation = make_quotation()
		revision = make_revision(quotation.name)
		revision.insert()
		revision.submit()
		sales_order = make_sales_order(revision.name)
		sales_order.delivery_date = nowdate()
		sales_order.insert()
		sales_order.submit()
		quotation.reload()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Cannot set as Lost as Sales Order is made",
			quotation.declare_enquiry_lost,
			[],
			[],
		)

	def test_opportunity_is_lost_when_an_older_version_is_set_as_lost(self):
		opportunity = make_opportunity(with_items=1)
		quotation = make_quotation(do_not_save=1)
		quotation.items[0].prevdoc_doctype = "Opportunity"
		quotation.items[0].prevdoc_docname = opportunity.name
		quotation.insert()
		quotation.submit()
		revision = make_revision(quotation.name)
		revision.insert()
		revision.submit()
		quotation.reload()

		quotation.declare_enquiry_lost([{"lost_reason": self.lost_reason}], [])

		self.assertEqual(frappe.db.get_value("Opportunity", opportunity.name, "status"), "Lost")

	def test_draft_revision_cannot_be_submitted_after_the_quotation_is_lost(self):
		quotation = make_quotation()
		revision = make_revision(quotation.name).insert()
		quotation.declare_enquiry_lost([{"lost_reason": self.lost_reason}], [])

		self.assertRaises(frappe.ValidationError, revision.submit)

	def test_revision_keeps_the_party_and_company_of_the_original(self):
		quotation = make_quotation()
		revision = make_revision(quotation.name)
		revision.company = "_Test Company 1"

		self.assertRaisesRegex(frappe.ValidationError, "same company", revision.insert)

		revision = make_revision(quotation.name)
		revision.update(
			{"party_name": "_Test Customer 1", "customer_address": None, "shipping_address_name": None}
		)

		self.assertRaisesRegex(frappe.ValidationError, "same Customer", revision.insert)

	def test_revision_of_a_lead_quotation_can_move_to_its_customer(self):
		from erpnext.crm.doctype.lead.mapper import make_customer
		from erpnext.crm.doctype.lead.test_lead import make_lead

		lead = make_lead()
		customer = make_customer(lead.name).insert(ignore_permissions=True)
		quotation = make_quotation(do_not_save=1)
		quotation.quotation_to = "Lead"
		quotation.party_name = lead.name
		quotation.insert()
		quotation.submit()

		unrelated_revision = make_revision(quotation.name)
		unrelated_revision.update({"quotation_to": "Customer", "party_name": "_Test Customer"})
		self.assertRaisesRegex(frappe.ValidationError, "same Lead", unrelated_revision.insert)

		revision = make_revision(quotation.name)
		revision.update({"quotation_to": "Customer", "party_name": customer.name})
		revision.insert()

	def test_an_older_version_can_be_set_as_lost(self):
		quotation = make_quotation()
		revision = make_revision(quotation.name)
		revision.insert()
		revision.submit()
		quotation.reload()
		self.assertTrue(quotation.has_versions_to_set_as_lost)

		quotation.declare_enquiry_lost([{"lost_reason": self.lost_reason}], [])

		self.assertEqual(
			frappe.db.get_value("Quotation", quotation.name, ["status", "is_active"]), ("Lost", 1)
		)
		self.assertEqual(
			frappe.db.get_value("Quotation", revision.name, ["status", "is_active"]), ("Lost", 0)
		)
		self.assertFalse(quotation.has_versions_to_set_as_lost)

	def test_latest_version_is_ordered_by_transaction_date(self):
		quotation = make_quotation()
		first_revision = make_revision(quotation.name)
		first_revision.transaction_date = add_days(quotation.transaction_date, 2)
		first_revision.insert()
		second_revision = make_revision(quotation.name)
		second_revision.transaction_date = add_days(quotation.transaction_date, 1)
		second_revision.insert()

		second_revision.submit()
		first_revision.submit()

		self.assertTrue(first_revision.is_latest_version)
		self.assertFalse(second_revision.is_latest_version)

	def test_older_revision_cannot_be_submitted_after_a_newer_one(self):
		quotation = make_quotation()
		first_revision = make_revision(quotation.name).insert()
		second_revision = make_revision(quotation.name).insert()
		second_revision.submit()

		self.assertRaises(frappe.ValidationError, first_revision.submit)

	def test_revision_cannot_be_dated_before_the_latest_version(self):
		quotation = make_quotation()
		revision = make_revision(quotation.name)
		revision.transaction_date = add_days(quotation.transaction_date, -1)

		self.assertRaises(frappe.ValidationError, revision.insert)

	def test_is_active_is_locked_on_a_lost_quotation(self):
		quotation = make_quotation()
		quotation.declare_enquiry_lost([{"lost_reason": self.lost_reason}], [])
		quotation.reload()
		quotation.is_active = 0

		self.assertRaises(frappe.ValidationError, quotation.save)

	def test_lost_quotation_cannot_be_revised(self):
		quotation = make_quotation()
		quotation.declare_enquiry_lost([{"lost_reason": self.lost_reason}], [])

		self.assertRaises(frappe.ValidationError, make_revision, quotation.name)

	def test_draft_quotation_cannot_be_revised(self):
		quotation = make_quotation(do_not_submit=1)

		self.assertRaises(frappe.ValidationError, make_revision, quotation.name)

	def test_partially_ordered_quotation_cannot_be_revised(self):
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "_Test Warehouse - _TC"
		item1 = make_item().item_code
		item2 = make_item().item_code
		quotation = make_quotation(
			item_list=[
				{"item_code": item1, "qty": 2, "rate": 100, "warehouse": warehouse},
				{"item_code": item2, "qty": 2, "rate": 100, "warehouse": warehouse},
			]
		)

		so = make_sales_order(quotation.name, args={"filtered_children": [quotation.items[0].name]})
		so.delivery_date = nowdate()
		so.insert()
		so.submit()

		quotation.reload()
		self.assertEqual(quotation.status, "Partially Ordered")
		self.assertRaises(frappe.ValidationError, make_revision, quotation.name)

	def test_inactive_quotation_cannot_be_ordered_or_invoiced(self):
		quotation = make_quotation()
		quotation.is_active = 0
		quotation.save()

		self.assertRaises(frappe.ValidationError, make_sales_order, quotation.name)
		self.assertRaises(frappe.ValidationError, make_sales_invoice, quotation.name)

	def test_lost_or_expired_quotation_cannot_be_invoiced(self):
		lost = make_quotation()
		lost.declare_enquiry_lost([{"lost_reason": self.lost_reason}], [])
		self.assertRaises(frappe.ValidationError, make_sales_invoice, lost.name)

		expired = make_quotation(do_not_submit=1)
		expired.transaction_date = add_days(nowdate(), -10)
		expired.valid_till = add_days(nowdate(), -5)
		expired.submit()
		self.assertRaises(frappe.ValidationError, make_sales_invoice, expired.name)

	def test_sales_order_cannot_be_submitted_against_a_lost_quotation(self):
		quotation = make_quotation()
		sales_order = make_sales_order(quotation.name)
		sales_order.delivery_date = nowdate()
		sales_order.insert()

		quotation.declare_enquiry_lost([{"lost_reason": self.lost_reason}], [])

		self.assertRaisesRegex(frappe.ValidationError, "is Lost", sales_order.submit)

	def test_sales_order_cannot_be_submitted_against_an_inactive_quotation(self):
		quotation = make_quotation()
		sales_order = make_sales_order(quotation.name)
		sales_order.delivery_date = nowdate()
		sales_order.insert()

		quotation.is_active = 0
		quotation.save()

		self.assertRaises(frappe.ValidationError, sales_order.submit)

	def test_deactivating_a_quotation_reopens_its_opportunity(self):
		opportunity = make_opportunity(with_items=0)
		quotation = make_quotation(do_not_save=1)
		quotation.opportunity = opportunity.name
		quotation.insert()
		quotation.submit()

		quotation.is_active = 0
		quotation.save()

		self.assertEqual(frappe.db.get_value("Opportunity", opportunity.name, "status"), "Open")

	def test_inactive_quotation_is_not_an_active_offer(self):
		opportunity = make_opportunity(with_items=1)
		quotation = make_quotation(do_not_save=1)
		quotation.items[0].prevdoc_doctype = "Opportunity"
		quotation.items[0].prevdoc_docname = opportunity.name
		quotation.insert()
		quotation.submit()
		opportunity.reload()
		self.assertTrue(opportunity.has_active_quotation())

		quotation.is_active = 0
		quotation.save()

		self.assertFalse(opportunity.has_active_quotation())

	def test_create_quotation_with_margin(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order
		from erpnext.selling.doctype.sales_order.mapper import (
			make_delivery_note,
			make_sales_invoice,
		)

		rate_with_margin = flt((1500 * 18.75) / 100 + 1500)

		quotation = frappe.copy_doc(self.globalTestRecords["Quotation"][0])

		quotation.items[0].price_list_rate = 1500
		quotation.items[0].margin_type = "Percentage"
		quotation.items[0].margin_rate_or_amount = 18.75
		# set rate to zero, so that it is recalculated on save
		quotation.items[0].rate = 0

		quotation.transaction_date = nowdate()
		quotation.valid_till = add_months(quotation.transaction_date, 1)
		quotation.insert()

		self.assertEqual(quotation.get("items")[0].rate, rate_with_margin)
		self.assertRaises(frappe.ValidationError, make_sales_order, quotation.name)
		quotation.submit()

		sales_order = make_sales_order(quotation.name)
		sales_order.naming_series = "_T-Quotation-"
		sales_order.transaction_date = "2016-01-01"
		sales_order.delivery_date = "2016-01-02"

		sales_order.insert()

		self.assertEqual(quotation.get("items")[0].rate, rate_with_margin)

		sales_order.submit()

		dn = make_delivery_note(sales_order.name)
		self.assertEqual(quotation.get("items")[0].rate, rate_with_margin)
		dn.save()

		si = make_sales_invoice(sales_order.name)
		self.assertEqual(quotation.get("items")[0].rate, rate_with_margin)
		si.save()

	def test_create_two_quotations(self):
		from erpnext.stock.doctype.item.test_item import make_item

		first_item = make_item("_Test Laptop", {"is_stock_item": 1})

		second_item = make_item("_Test CPU", {"is_stock_item": 1})

		qo_item1 = [
			{
				"item_code": first_item.item_code,
				"warehouse": "",
				"qty": 2,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			}
		]

		qo_item2 = [
			{
				"item_code": second_item.item_code,
				"warehouse": "_Test Warehouse - _TC",
				"qty": 2,
				"rate": 300,
				"conversion_factor": 1.0,
			}
		]

		first_qo = make_quotation(item_list=qo_item1, do_not_submit=True)
		first_qo.submit()
		sec_qo = make_quotation(item_list=qo_item2, do_not_submit=True)
		sec_qo.submit()

	def test_quotation_expiry(self):
		from erpnext.selling.doctype.quotation.quotation import set_expired_status

		quotation_item = [{"item_code": "_Test Item", "warehouse": "", "qty": 1, "rate": 500}]

		yesterday = add_days(nowdate(), -1)
		expired_quotation = make_quotation(
			item_list=quotation_item, transaction_date=yesterday, do_not_submit=True
		)
		expired_quotation.valid_till = yesterday
		expired_quotation.save()
		expired_quotation.submit()
		set_expired_status()
		expired_quotation.reload()
		self.assertEqual(expired_quotation.status, "Expired")

	def test_product_bundle_mapping_on_creating_so(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.selling.doctype.quotation.mapper import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		make_item("_Test Product Bundle", {"is_stock_item": 0})
		make_item("_Test Bundle Item 1", {"is_stock_item": 1})
		make_item("_Test Bundle Item 2", {"is_stock_item": 1})

		make_product_bundle("_Test Product Bundle", ["_Test Bundle Item 1", "_Test Bundle Item 2"])

		quotation = make_quotation(item_code="_Test Product Bundle", qty=1, rate=100)
		sales_order = make_sales_order(quotation.name)

		quotation_item = [
			quotation.items[0].item_code,
			quotation.items[0].rate,
			quotation.items[0].qty,
			quotation.items[0].amount,
		]
		so_item = [
			sales_order.items[0].item_code,
			sales_order.items[0].rate,
			sales_order.items[0].qty,
			sales_order.items[0].amount,
		]

		self.assertEqual(quotation_item, so_item)

		quotation_packed_items = [
			[
				quotation.packed_items[0].parent_item,
				quotation.packed_items[0].item_code,
				quotation.packed_items[0].qty,
			],
			[
				quotation.packed_items[1].parent_item,
				quotation.packed_items[1].item_code,
				quotation.packed_items[1].qty,
			],
		]
		so_packed_items = [
			[
				sales_order.packed_items[0].parent_item,
				sales_order.packed_items[0].item_code,
				sales_order.packed_items[0].qty,
			],
			[
				sales_order.packed_items[1].parent_item,
				sales_order.packed_items[1].item_code,
				sales_order.packed_items[1].qty,
			],
		]

		self.assertEqual(quotation_packed_items, so_packed_items)

	def test_quotation_update_items_rebuilds_bundle_packed_items(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.item.test_item import make_item

		make_item("_Test Product Bundle", {"is_stock_item": 0})
		make_item("_Test Bundle Item 1", {"is_stock_item": 1})
		make_item("_Test Bundle Item 2", {"is_stock_item": 1})
		make_product_bundle("_Test Product Bundle", ["_Test Bundle Item 1", "_Test Bundle Item 2"])

		quotation = make_quotation(item_code="_Test Product Bundle", qty=1, rate=100)
		before = {pi.item_code: pi.qty for pi in quotation.packed_items}
		self.assertTrue(before)

		row = quotation.items[0]
		trans_items = json.dumps(
			[{"item_code": row.item_code, "qty": 3, "rate": row.rate, "docname": row.name}]
		)
		update_child_qty_rate("Quotation", trans_items, quotation.name)

		quotation.reload()
		after = {pi.item_code: pi.qty for pi in quotation.packed_items}
		self.assertEqual(after, {code: qty * 3 for code, qty in before.items()})

	def test_product_bundle_price_calculation_when_calculate_bundle_price_is_unchecked(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.item.test_item import make_item

		make_item("_Test Product Bundle", {"is_stock_item": 0})
		bundle_item1 = make_item("_Test Bundle Item 1", {"is_stock_item": 1})
		bundle_item2 = make_item("_Test Bundle Item 2", {"is_stock_item": 1})

		make_product_bundle("_Test Product Bundle", ["_Test Bundle Item 1", "_Test Bundle Item 2"])

		bundle_item1.valuation_rate = 100
		bundle_item1.save()

		bundle_item2.valuation_rate = 200
		bundle_item2.save()

		quotation = make_quotation(item_code="_Test Product Bundle", qty=2, rate=100)
		self.assertEqual(quotation.items[0].amount, 200)

	def test_product_bundle_price_calculation_when_calculate_bundle_price_is_checked(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.item.test_item import make_item

		make_item("_Test Product Bundle", {"is_stock_item": 0})
		make_item("_Test Bundle Item 1", {"is_stock_item": 1})
		make_item("_Test Bundle Item 2", {"is_stock_item": 1})

		make_product_bundle("_Test Product Bundle", ["_Test Bundle Item 1", "_Test Bundle Item 2"])

		enable_calculate_bundle_price()

		quotation = make_quotation(item_code="_Test Product Bundle", qty=2, rate=100, do_not_submit=1)
		quotation.packed_items[0].rate = 100
		quotation.packed_items[1].rate = 200
		quotation.save()

		self.assertEqual(quotation.items[0].amount, 600)
		self.assertEqual(quotation.items[0].rate, 300)

		enable_calculate_bundle_price(enable=0)

	def test_product_bundle_price_calculation_for_multiple_product_bundles_when_calculate_bundle_price_is_checked(
		self,
	):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.item.test_item import make_item

		make_item("_Test Product Bundle 1", {"is_stock_item": 0})
		make_item("_Test Product Bundle 2", {"is_stock_item": 0})
		make_item("_Test Bundle Item 1", {"is_stock_item": 1})
		make_item("_Test Bundle Item 2", {"is_stock_item": 1})
		make_item("_Test Bundle Item 3", {"is_stock_item": 1})

		make_product_bundle("_Test Product Bundle 1", ["_Test Bundle Item 1", "_Test Bundle Item 2"])
		make_product_bundle("_Test Product Bundle 2", ["_Test Bundle Item 2", "_Test Bundle Item 3"])

		enable_calculate_bundle_price()

		item_list = [
			{
				"item_code": "_Test Product Bundle 1",
				"warehouse": "",
				"qty": 1,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			},
			{
				"item_code": "_Test Product Bundle 2",
				"warehouse": "",
				"qty": 1,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			},
		]

		quotation = make_quotation(item_list=item_list, do_not_submit=1)
		quotation.packed_items[0].rate = 100
		quotation.packed_items[1].rate = 200
		quotation.packed_items[2].rate = 200
		quotation.packed_items[3].rate = 300
		quotation.save()

		expected_values = [300, 500]

		for item in quotation.items:
			self.assertEqual(item.amount, expected_values[item.idx - 1])

		enable_calculate_bundle_price(enable=0)

	def test_packed_items_indices_are_reset_when_product_bundle_is_deleted_from_items_table(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.item.test_item import make_item

		make_item("_Test Product Bundle 1", {"is_stock_item": 0})
		make_item("_Test Product Bundle 2", {"is_stock_item": 0})
		make_item("_Test Product Bundle 3", {"is_stock_item": 0})
		make_item("_Test Bundle Item 1", {"is_stock_item": 1})
		make_item("_Test Bundle Item 2", {"is_stock_item": 1})
		make_item("_Test Bundle Item 3", {"is_stock_item": 1})

		make_product_bundle("_Test Product Bundle 1", ["_Test Bundle Item 1", "_Test Bundle Item 2"])
		make_product_bundle("_Test Product Bundle 2", ["_Test Bundle Item 2", "_Test Bundle Item 3"])
		make_product_bundle("_Test Product Bundle 3", ["_Test Bundle Item 3", "_Test Bundle Item 1"])

		item_list = [
			{
				"item_code": "_Test Product Bundle 1",
				"warehouse": "",
				"qty": 1,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			},
			{
				"item_code": "_Test Product Bundle 2",
				"warehouse": "",
				"qty": 1,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			},
			{
				"item_code": "_Test Product Bundle 3",
				"warehouse": "",
				"qty": 1,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			},
		]

		quotation = make_quotation(item_list=item_list, do_not_submit=1)
		del quotation.items[1]
		quotation.save()

		for id, item in enumerate(quotation.packed_items):
			expected_index = id + 1
			self.assertEqual(item.idx, expected_index)

	def test_alternative_items_with_stock_items(self):
		"""
		Check if taxes & totals considers only non-alternative items with:
		- One set of non-alternative & alternative items [first 3 rows]
		- One simple stock item
		"""
		from erpnext.stock.doctype.item.test_item import make_item

		item_list = []
		stock_items = {
			"_Test Simple Item 1": 100,
			"_Test Alt 1": 120,
			"_Test Alt 2": 110,
			"_Test Simple Item 2": 200,
		}

		for item, rate in stock_items.items():
			make_item(item, {"is_stock_item": 1})
			item_list.append(
				{
					"item_code": item,
					"qty": 1,
					"rate": rate,
					"is_alternative": bool("Alt" in item),
				}
			)

		quotation = make_quotation(item_list=item_list, do_not_submit=1)
		quotation.append(
			"taxes",
			{
				"account_head": "_Test Account VAT - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT",
				"doctype": "Sales Taxes and Charges",
				"rate": 10,
			},
		)
		quotation.submit()

		self.assertEqual(quotation.net_total, 300)
		self.assertEqual(quotation.grand_total, 330)

	def test_alternative_items_with_service_items(self):
		"""
		Check if taxes & totals considers only non-alternative items with:
		- One set of non-alternative & alternative service items [first 3 rows]
		- One simple non-alternative service item
		All having the same item code and unique item name/description due to
		dynamic services
		"""
		from erpnext.stock.doctype.item.test_item import make_item

		item_list = []
		service_items = {
			"Tiling with Standard Tiles": 100,
			"Alt Tiling with Durable Tiles": 150,
			"Alt Tiling with Premium Tiles": 180,
			"False Ceiling with Material #234": 190,
		}

		make_item("_Test Dynamic Service Item", {"is_stock_item": 0})

		for name, rate in service_items.items():
			item_list.append(
				{
					"item_code": "_Test Dynamic Service Item",
					"item_name": name,
					"description": name,
					"qty": 1,
					"rate": rate,
					"is_alternative": bool("Alt" in name),
				}
			)

		quotation = make_quotation(item_list=item_list, do_not_submit=1)
		quotation.append(
			"taxes",
			{
				"account_head": "_Test Account VAT - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT",
				"doctype": "Sales Taxes and Charges",
				"rate": 10,
				"included_in_print_rate": 1,
			},
		)
		quotation.submit()

		self.assertEqual(round(quotation.items[1].net_rate, 2), 136.36)
		self.assertEqual(round(quotation.items[1].amount, 2), 150)

		self.assertEqual(round(quotation.items[2].net_rate, 2), 163.64)
		self.assertEqual(round(quotation.items[2].amount, 2), 180)

		self.assertEqual(round(quotation.net_total, 2), 263.64)
		self.assertEqual(round(quotation.total_taxes_and_charges, 2), 26.36)
		self.assertEqual(quotation.grand_total, 290)

	def test_amount_calculation_for_alternative_items(self):
		"""Make sure that the amount is calculated correctly for alternative items when the qty is changed."""
		from erpnext.stock.doctype.item.test_item import make_item

		item_list = []
		stock_items = {
			"_Test Simple Item 1": 100,
			"_Test Alt 1": 120,
		}

		for item, rate in stock_items.items():
			make_item(item, {"is_stock_item": 0})
			item_list.append(
				{
					"item_code": item,
					"qty": 1,
					"rate": rate,
					"is_alternative": "Alt" in item,
				}
			)

		quotation = make_quotation(item_list=item_list, do_not_submit=1)

		self.assertEqual(quotation.items[1].amount, 120)

		quotation.items[1].qty = 2
		quotation.save()

		self.assertEqual(quotation.items[1].amount, 240)

	def test_alternative_items_sales_order_mapping_with_stock_items(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		frappe.flags.args = frappe._dict()
		item_list = []
		stock_items = {
			"_Test Simple Item 1": 100,
			"_Test Alt 1": 120,
			"_Test Alt 2": 110,
			"_Test Simple Item 2": 200,
		}

		for item, rate in stock_items.items():
			make_item(item, {"is_stock_item": 1})
			item_list.append(
				{
					"item_code": item,
					"qty": 1,
					"rate": rate,
					"is_alternative": bool("Alt" in item),
					"warehouse": "_Test Warehouse - _TC",
				}
			)

		quotation = make_quotation(item_list=item_list)

		frappe.flags.args.selected_items = [quotation.items[2]]
		sales_order = make_sales_order(quotation.name)
		sales_order.delivery_date = add_days(sales_order.transaction_date, 10)
		sales_order.save()

		self.assertEqual(sales_order.items[0].item_code, "_Test Alt 2")
		self.assertEqual(sales_order.items[1].item_code, "_Test Simple Item 2")
		self.assertEqual(sales_order.net_total, 310)

		sales_order.submit()
		quotation.reload()
		self.assertEqual(quotation.status, "Ordered")

	def test_uom_validation(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = "_Test Item FOR UOM Validation"
		make_item(item, {"is_stock_item": 1})

		quotation = make_quotation(item_code=item, qty=1, rate=100, do_not_submit=1)
		quotation.items[0].uom = "_Test UOM"
		quotation.items[0].conversion_factor = 2.23
		self.assertRaises(frappe.ValidationError, quotation.save)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"add_taxes_from_item_tax_template": 1, "add_taxes_from_taxes_and_charges_template": 0},
	)
	def test_item_tax_template_for_quotation(self):
		from erpnext.stock.doctype.item.test_item import make_item

		if not frappe.db.exists("Account", {"account_name": "_Test Vat", "company": "_Test Company"}):
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "_Test Vat",
					"company": "_Test Company",
					"account_type": "Tax",
					"root_type": "Asset",
					"is_group": 0,
					"parent_account": "Tax Assets - _TC",
					"tax_rate": 10,
				}
			).insert()

		if not frappe.db.exists("Item Tax Template", "Vat Template - _TC"):
			frappe.get_doc(
				{
					"doctype": "Item Tax Template",
					"name": "Vat Template",
					"title": "Vat Template",
					"company": "_Test Company",
					"taxes": [
						{
							"tax_type": "_Test Vat - _TC",
							"tax_rate": 5,
						}
					],
				}
			).insert()

		item_doc = make_item("_Test Item Tax Template QTN", {"is_stock_item": 1})
		if not frappe.db.exists(
			"Item Tax", {"parent": item_doc.name, "item_tax_template": "Vat Template - _TC"}
		):
			item_doc.append("taxes", {"item_tax_template": "Vat Template - _TC"})
			item_doc.save()

		quotation = make_quotation(item_code="_Test Item Tax Template QTN", qty=1, rate=100, do_not_submit=1)

		self.assertTrue(quotation.taxes)
		for row in quotation.taxes:
			self.assertEqual(row.account_head, "_Test Vat - _TC")
			self.assertAlmostEqual(row.base_tax_amount, quotation.total * 5 / 100)

		item_doc.taxes = []
		item_doc.save()

	def test_grand_total_and_rounded_total_values(self):
		quotation = make_quotation(qty=6, rate=12.3, do_not_submit=1)

		self.assertEqual(quotation.grand_total, 73.8)
		self.assertEqual(quotation.rounding_adjustment, 0.2)
		self.assertEqual(quotation.rounded_total, 74)

		quotation.disable_rounded_total = 1
		quotation.save()

		self.assertEqual(quotation.grand_total, 73.8)
		self.assertEqual(quotation.rounding_adjustment, 0)
		self.assertEqual(quotation.rounded_total, 0)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_zero_qty_in_quotation": 1})
	def test_so_from_zero_qty_quotation(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		quotation = make_quotation(qty=0, do_not_save=1)
		quotation.append("items", {"item_code": "_Test Item 2", "qty": 10, "rate": 100})
		quotation.submit()

		sales_order = make_sales_order(quotation.name)
		sales_order.delivery_date = nowdate()
		self.assertEqual(sales_order.items[0].qty, 0)
		self.assertEqual(sales_order.items[1].qty, 10)

		sales_order.items[0].qty = 10
		sales_order.items[1].qty = 5
		sales_order.submit()

		quotation.reload()
		self.assertEqual(quotation.status, "Partially Ordered")

		sales_order_2 = make_sales_order(quotation.name)
		sales_order_2.delivery_date = nowdate()
		self.assertEqual(sales_order_2.items[0].qty, 0)
		self.assertEqual(sales_order_2.items[1].qty, 5)

		del sales_order_2.items[0]
		sales_order_2.submit()

		quotation.reload()
		self.assertEqual(quotation.status, "Ordered")

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_duplicate_items_in_quotation(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		# item code same but description different
		quotation = make_quotation(qty=10, rate=100, do_not_submit=1)

		# duplicate items
		for qty in [1, 1, 2, 3]:
			quotation.append("items", {"item_code": "_Test Item", "qty": qty, "rate": 100})

		quotation.append("items", {"item_code": "_Test Item 2", "qty": 5, "rate": 100})

		quotation.submit()

		sales_order = make_sales_order(quotation.name)
		sales_order.delivery_date = nowdate()

		self.assertEqual(len(sales_order.items), 6)
		self.assertEqual(sales_order.items[0].qty, 10)
		self.assertEqual(sales_order.items[-1].qty, 5)

		# Row 1: 10, Row 4: 1, Row 5: 1
		sales_order.items[0].qty = 10
		sales_order.items[3].qty = 1
		sales_order.items[4].qty = 1
		sales_order.submit()

		quotation.reload()
		self.assertEqual(quotation.status, "Partially Ordered")

		sales_order_2 = make_sales_order(quotation.name)
		sales_order_2.delivery_date = nowdate()
		self.assertEqual(len(sales_order_2.items), 2)
		self.assertEqual(sales_order_2.items[0].qty, 1)
		self.assertEqual(sales_order_2.items[1].qty, 2)

		self.assertEqual(sales_order_2.items[0].quotation_item, quotation.items[3].name)
		self.assertEqual(sales_order_2.items[1].quotation_item, quotation.items[4].name)

		sales_order_2.submit()
		quotation.reload()
		self.assertEqual(quotation.status, "Ordered")

	@ERPNextTestSuite.change_settings("Accounts Settings", {"allow_pegged_currencies_exchange_rates": True})
	@patch("requests.get", side_effect=patched_requests_get)
	def test_make_quotation_qar_to_inr(self, mock_get):
		# QAR is pegged to USD, so the USD to INR rate is fetched and divided by the peg
		quotation = make_quotation(
			currency="QAR",
			transaction_date="2016-01-15",
		)

		usd_to_inr = flt(test_exchange_values["2016-01-15"])
		self.assertEqual(quotation.conversion_rate, usd_to_inr / 3.64)

	@ERPNextTestSuite.change_settings("Stock Settings", {"over_delivery_receipt_allowance": 0})
	def test_sales_orders_together_can_exceed_quotation_qty(self):
		quotation = make_quotation(qty=5)
		so1 = make_sales_order(quotation.name)
		so2 = make_sales_order(quotation.name)
		so1.delivery_date = nowdate()
		so2.delivery_date = nowdate()

		so1.submit()
		so2.save()
		self.assertTrue(has_over_order_warning())

		so2.submit()
		quotation.reload()
		self.assertEqual(quotation.items[0].ordered_qty, 10)
		self.assertEqual(quotation.status, "Ordered")

	def test_quotation_status(self):
		quotation = make_quotation()

		so1 = make_sales_order(quotation.name)
		so1.delivery_date = nowdate()
		so1.submit()
		quotation.reload()
		self.assertEqual(quotation.status, "Ordered")
		so1.cancel()

		quotation.reload()
		self.assertEqual(quotation.status, "Open")

		so2 = make_sales_order(quotation.name)
		so2.delivery_date = nowdate()
		so2.items[0].qty = 1
		so2.submit()
		quotation.reload()
		self.assertEqual(quotation.status, "Partially Ordered")

		so2.cancel()

		quotation.reload()
		self.assertEqual(quotation.status, "Open")

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"automatically_fetch_payment_terms": 1},
	)
	def test_make_sales_order_with_payment_terms(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order

		template = frappe.get_doc(
			{
				"doctype": "Payment Terms Template",
				"template_name": "_Test Payment Terms Template for Quotation",
				"terms": [
					{
						"doctype": "Payment Terms Template Detail",
						"invoice_portion": 50.00,
						"credit_days_based_on": "Day(s) after invoice date",
						"credit_days": 0,
					},
					{
						"doctype": "Payment Terms Template Detail",
						"invoice_portion": 50.00,
						"credit_days_based_on": "Day(s) after invoice date",
						"credit_days": 10,
					},
				],
			}
		).save()

		quotation = make_quotation(qty=10, rate=1000, do_not_submit=1)
		quotation.transaction_date = add_days(nowdate(), -2)
		quotation.valid_till = add_days(nowdate(), 10)
		quotation.update({"payment_terms_template": template.name, "payment_schedule": []})
		quotation.save()
		quotation.submit()

		self.assertEqual(quotation.payment_schedule[0].payment_amount, 5000)
		self.assertEqual(quotation.payment_schedule[1].payment_amount, 5000)
		self.assertEqual(quotation.payment_schedule[0].due_date, quotation.transaction_date)
		self.assertEqual(quotation.payment_schedule[1].due_date, add_days(quotation.transaction_date, 10))

		sales_order = make_sales_order(quotation.name)
		sales_order.transaction_date = nowdate()
		sales_order.delivery_date = nowdate()
		sales_order.save()

		self.assertEqual(sales_order.payment_schedule[0].due_date, sales_order.transaction_date)
		self.assertEqual(sales_order.payment_schedule[1].due_date, add_days(sales_order.transaction_date, 10))
		self.assertEqual(sales_order.payment_schedule[0].payment_amount, 5000)
		self.assertEqual(sales_order.payment_schedule[1].payment_amount, 5000)


def enable_calculate_bundle_price(enable=1):
	selling_settings = frappe.get_doc("Selling Settings")
	selling_settings.editable_bundle_item_rates = enable
	selling_settings.save()


def get_quotation_dict(party_name=None, item_code=None):
	if not party_name:
		party_name = "_Test Customer"
	if not item_code:
		item_code = "_Test Item"

	return {
		"doctype": "Quotation",
		"party_name": party_name,
		"items": [{"item_code": item_code, "qty": 1, "rate": 100}],
	}


def make_terms_and_conditions(copy_attachments_to_transaction=False):
	return frappe.get_doc(
		{
			"doctype": "Terms and Conditions",
			"title": f"_Test Terms and Conditions {frappe.generate_hash(length=8)}",
			"selling": 1,
			"terms": "Test terms",
			"copy_attachments_to_transaction": 1 if copy_attachments_to_transaction else 0,
		}
	).insert()


def make_file_attachment(doctype, docname, content):
	return frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"terms-attachment-{frappe.generate_hash(length=8)}.txt",
			"attached_to_doctype": doctype,
			"attached_to_name": docname,
			"content": content,
		}
	).insert()


def get_attachment_urls(doctype, docname):
	return {
		file.file_url
		for file in frappe.get_all(
			"File",
			filters={"attached_to_doctype": doctype, "attached_to_name": docname},
			fields=["file_url"],
		)
		if file.file_url
	}


def make_quotation(**args):
	qo = frappe.new_doc("Quotation")
	args = frappe._dict(args)
	if args.transaction_date:
		qo.transaction_date = args.transaction_date

	qo.company = args.company or "_Test Company"
	qo.party_name = args.party_name or "_Test Customer"
	qo.currency = args.currency or "INR"
	if args.selling_price_list:
		qo.selling_price_list = args.selling_price_list

	if "warehouse" not in args:
		args.warehouse = "_Test Warehouse - _TC"

	if args.item_list:
		for item in args.item_list:
			qo.append("items", item)

	else:
		qo.append(
			"items",
			{
				"item_code": args.item or args.item_code or "_Test Item",
				"warehouse": args.warehouse,
				"qty": args.qty if args.qty is not None else 10,
				"uom": args.uom or None,
				"rate": args.rate or 100,
			},
		)

	if not args.do_not_save:
		qo.insert()
		if not args.do_not_submit:
			qo.submit()

	return qo


def has_over_order_warning():
	return any("exceeds the quantity in" in log["message"] for log in frappe.get_message_log())
