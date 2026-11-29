# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
from frappe.tests.utils import FrappeTestCase, change_settings
from frappe.utils import add_days, today

from erpnext.buying.doctype.request_for_quotation.request_for_quotation import (
	make_supplier_quotation_from_rfq,
)
from erpnext.buying.doctype.request_for_quotation.test_request_for_quotation import (
	make_request_for_quotation,
)
from erpnext.buying.doctype.supplier_quotation.supplier_quotation import (
	make_purchase_order,
	make_quotation,
)
from erpnext.controllers.accounts_controller import InvalidQtyError, update_child_qty_rate


class TestPurchaseOrder(FrappeTestCase):
	def test_whole_number_stock_qty_must_not_be_fractional(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.utilities.transaction_base import UOMMustBeIntegerError

		item = make_item(properties={"stock_uom": "Nos"}, uoms=[{"uom": "Kg", "conversion_factor": 0.5}])
		sq = frappe.get_doc(
			{
				"doctype": "Supplier Quotation",
				"company": "_Test Company",
				"supplier": "_Test Supplier",
				"items": [
					{
						"item_code": item.name,
						"qty": 3,
						"uom": "Kg",
						"conversion_factor": 0.5,
						"rate": 10,
						"warehouse": "_Test Warehouse - _TC",
					}
				],
			}
		)

		self.assertRaises(UOMMustBeIntegerError, sq.insert)

	def test_update_child_supplier_quotation_add_item(self):
		sq = frappe.copy_doc(test_records[0])
		sq.submit()

		trans_item = json.dumps(
			[
				{
					"item_code": sq.items[0].item_code,
					"rate": sq.items[0].rate,
					"qty": 5,
					"docname": sq.items[0].name,
				},
				{
					"item_code": "_Test Item 2",
					"rate": 300,
					"qty": 3,
				},
			]
		)
		update_child_qty_rate("Supplier Quotation", trans_item, sq.name)
		sq.reload()
		self.assertEqual(sq.get("items")[0].qty, 5)
		self.assertEqual(sq.get("items")[1].rate, 300)

	def test_update_supplier_quotation_child_rate(self):
		sq = frappe.copy_doc(test_records[0])
		sq.submit()
		trans_item = json.dumps(
			[
				{
					"item_code": sq.items[0].item_code,
					"rate": 300,
					"qty": sq.items[0].qty,
					"docname": sq.items[0].name,
				},
			]
		)
		update_child_qty_rate("Supplier Quotation", trans_item, sq.name)
		sq.reload()
		self.assertEqual(sq.get("items")[0].rate, 300)
		po = make_purchase_order(sq.name)
		po.schedule_date = add_days(today(), 1)
		po.submit()
		trans_item = json.dumps(
			[
				{
					"item_code": sq.items[0].item_code,
					"rate": 20,
					"qty": sq.items[0].qty,
					"docname": sq.items[0].name,
				},
			]
		)
		self.assertRaises(
			frappe.ValidationError, update_child_qty_rate, "Supplier Quotation", trans_item, sq.name
		)

<<<<<<< HEAD
=======
	@ERPNextTestSuite.change_settings("Buying Settings", {"maintain_same_rate": 1})
	def test_update_purchase_order_rate_same_as_supplier_quotation(self):
		sq = frappe.copy_doc(self.globalTestRecords["Supplier Quotation"][0])
		sq.submit()
		po = make_purchase_order(sq.name)
		po.schedule_date = add_days(today(), 1)
		po.submit()

		row = po.items[0]
		trans_item = json.dumps(
			[{"item_code": row.item_code, "rate": row.rate + 10, "qty": row.qty, "docname": row.name}]
		)
		self.assertRaises(
			frappe.ValidationError, update_child_qty_rate, "Purchase Order", trans_item, po.name
		)

	def test_update_child_qty_with_conversion_factor_after_purchase(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 5}])
		supplier_quotation = frappe.copy_doc(self.globalTestRecords["Supplier Quotation"][0])
		supplier_quotation.items[0].item_code = item.item_code
		supplier_quotation.items[0].qty = 6
		supplier_quotation.items[0].uom = "Box"
		supplier_quotation.items[0].conversion_factor = 5
		supplier_quotation.insert()
		supplier_quotation.submit()

		purchase_order = make_purchase_order(supplier_quotation.name)
		purchase_order.schedule_date = add_days(today(), 1)
		purchase_order.items[0].qty = 2
		purchase_order.save()
		purchase_order.submit()

		def update_qty(qty):
			row = supplier_quotation.items[0]
			trans_items = json.dumps(
				[
					{
						"item_code": row.item_code,
						"rate": row.rate,
						"qty": qty,
						"uom": row.uom,
						"conversion_factor": 2,
						"docname": row.name,
					}
				]
			)
			update_child_qty_rate("Supplier Quotation", trans_items, supplier_quotation.name)

		update_qty(6)
		supplier_quotation.reload()
		self.assertEqual(supplier_quotation.items[0].conversion_factor, 2)
		self.assertEqual(supplier_quotation.items[0].stock_qty, 12)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Cannot reduce quantity than ordered or purchased quantity",
			update_qty,
			4,
		)

	def test_update_items_recomputes_order_status(self):
		sq = frappe.copy_doc(self.globalTestRecords["Supplier Quotation"][0])
		sq.submit()
		self.make_order(sq, 4)
		self.assertEqual(frappe.db.get_value("Supplier Quotation", sq.name, "status"), "Partially Ordered")

		item = sq.items[0]
		trans_items = json.dumps(
			[{"item_code": item.item_code, "rate": item.rate, "qty": 4, "docname": item.name}]
		)
		update_child_qty_rate("Supplier Quotation", trans_items, sq.name)
		self.assertEqual(frappe.db.get_value("Supplier Quotation", sq.name, "status"), "Ordered")

		self.assertRaisesRegex(
			frappe.ValidationError,
			"because it is Ordered",
			update_child_qty_rate,
			"Supplier Quotation",
			trans_items,
			sq.name,
		)

>>>>>>> c4be0a0 (test: Update Items keeps the order rate same as the quotation)
	def test_update_supplier_quotation_child_remove_item(self):
		sq = frappe.copy_doc(test_records[0])
		sq.submit()
		po = make_purchase_order(sq.name)

		trans_item = json.dumps(
			[
				{
					"item_code": sq.items[0].item_code,
					"rate": sq.items[0].rate,
					"qty": sq.items[0].qty,
					"docname": sq.items[0].name,
				},
				{
					"item_code": "_Test Item 2",
					"rate": 300,
					"qty": 3,
				},
			]
		)
		po.get("items")[0].schedule_date = add_days(today(), 1)
		update_child_qty_rate("Supplier Quotation", trans_item, sq.name)
		po.submit()
		sq.reload()

		trans_item = json.dumps(
			[
				{
					"item_code": "_Test Item 2",
					"rate": 300,
					"qty": 3,
				}
			]
		)

		frappe.db.savepoint("before_cancel")
		# check if item having purchase order can be removed
		self.assertRaises(
			frappe.LinkExistsError, update_child_qty_rate, "Supplier Quotation", trans_item, sq.name
		)
		frappe.db.rollback(save_point="before_cancel")

		trans_item = json.dumps(
			[
				{
					"item_code": sq.items[0].item_code,
					"rate": sq.items[0].rate,
					"qty": sq.items[0].qty,
					"docname": sq.items[0].name,
				}
			]
		)

		update_child_qty_rate("Supplier Quotation", trans_item, sq.name)
		sq.reload()
		self.assertEqual(len(sq.get("items")), 1)

	def test_supplier_quotation_qty(self):
		sq = frappe.copy_doc(test_records[0])
		sq.items[0].qty = 0
		with self.assertRaises(InvalidQtyError):
			sq.save()

		# No error with qty=1
		sq.items[0].qty = 1
		sq.save()
		self.assertEqual(sq.items[0].qty, 1)

	def test_supplier_quotation_zero_qty_cannot_be_forced_by_the_client(self):
		sq = frappe.copy_doc(test_records[0])
		sq.items[0].qty = 0
		sq.has_unit_price_items = 1

		with self.assertRaises(InvalidQtyError):
			sq.save()

	def test_make_purchase_order(self):
		sq = frappe.copy_doc(test_records[0]).insert()

		self.assertRaises(frappe.ValidationError, make_purchase_order, sq.name)

		sq = frappe.get_doc("Supplier Quotation", sq.name)
		sq.submit()
		po = make_purchase_order(sq.name)

		self.assertEqual(po.doctype, "Purchase Order")
		self.assertEqual(len(po.get("items")), len(sq.get("items")))

		po.naming_series = "_T-Purchase Order-"

		for doc in po.get("items"):
			if doc.get("item_code"):
				doc.set("schedule_date", add_days(today(), 1))

		po.insert()

	@change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": 1})
	def test_map_purchase_order_qty_in_quoted_uom(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(
			properties={"stock_uom": "Kg"}, uoms=[{"uom": "Box", "conversion_factor": 0.333333333}]
		)
		sq = frappe.copy_doc(test_records[0])
		sq.items[0].update({"item_code": item.name, "qty": 1, "uom": "Box", "conversion_factor": 0.333333333})
		sq.submit()

		po = make_purchase_order(sq.name)
		self.assertEqual(po.items[0].qty, 1)

	def test_quotation_drops_terms_not_applicable_to_selling(self):
		quotation = self.make_quotation_with_terms(selling=0)
		quotation.insert()

		self.assertFalse(quotation.tc_name)
		self.assertFalse(quotation.terms)

	def test_quotation_keeps_terms_applicable_to_selling(self):
		quotation = self.make_quotation_with_terms(selling=1)
		quotation.insert()

		self.assertEqual(quotation.tc_name, "_Test SQ Terms")
		self.assertEqual(quotation.terms, "Delivery in 30 days")

	def make_quotation_with_terms(self, selling):
		frappe.get_doc(
			doctype="Terms and Conditions",
			title="_Test SQ Terms",
			buying=1,
			selling=selling,
			terms="Delivery in 30 days",
		).insert()
		# v15 test cases roll back once per class, so the next test can reuse the title.
		self.addCleanup(frappe.db.rollback)
		sq = frappe.copy_doc(test_records[0])
		sq.tc_name = "_Test SQ Terms"
		sq.terms = "Delivery in 30 days"
		sq.submit()

		quotation = make_quotation(sq.name)
		quotation.party_name = "_Test Customer"
		return quotation

	def test_purchase_order_mapping_replaces_existing_taxes(self):
		tax = {
			"charge_type": "On Net Total",
			"account_head": "_Test Account Excise Duty - _TC",
			"description": "Excise Duty",
			"rate": 10,
			"cost_center": "_Test Cost Center - _TC",
		}
		sq = frappe.copy_doc(test_records[0])
		sq.set("taxes", [tax])
		sq.submit()
		target = frappe.new_doc("Purchase Order", supplier=sq.supplier, company=sq.company)
		target.append("taxes", tax)

		po = make_purchase_order(sq.name, target.as_json())

		self.assertEqual(len(po.taxes), 1)

	@change_settings("Buying Settings", {"allow_zero_qty_in_supplier_quotation": 1})
	def test_map_purchase_order_from_zero_qty_supplier_quotation(self):
		sq = frappe.copy_doc(test_records[0]).insert()
		sq.items[0].qty = 0
		sq.submit()

		po = make_purchase_order(sq.name)
		self.assertEqual(len(po.get("items")), 1)
		self.assertEqual(po.get("items")[0].qty, 0)
		self.assertEqual(po.get("items")[0].item_code, sq.get("items")[0].item_code)

	def test_removing_quoted_rows_resets_rfq_quote_status(self):
		rfq = make_request_for_quotation(do_not_submit=True)
		rfq.append("items", dict(rfq.items[0].as_dict(), name=None, idx=None, item_code="_Test Item 2"))
		rfq.submit()
		supplier = rfq.suppliers[0].supplier
		sq = make_supplier_quotation_from_rfq(rfq.name, for_supplier=supplier)
		sq.submit()
		self.assertEqual(rfq_quote_status(rfq.name, supplier), "Received")

		row = sq.items[0]
		trans_items = json.dumps(
			[{"item_code": row.item_code, "rate": row.rate, "qty": row.qty, "docname": row.name}]
		)
		update_child_qty_rate("Supplier Quotation", trans_items, sq.name)

		self.assertEqual(rfq_quote_status(rfq.name, supplier), "Pending")

	def test_removing_only_rfq_row_resets_rfq_quote_status(self):
		rfq = make_request_for_quotation()
		supplier = rfq.suppliers[0].supplier
		sq = make_supplier_quotation_from_rfq(rfq.name, for_supplier=supplier)
		sq.append("items", {"item_code": "_Test Item 2", "qty": 1, "rate": 100})
		sq.submit()
		self.assertEqual(rfq_quote_status(rfq.name, supplier), "Received")

		row = sq.items[1]
		trans_items = json.dumps(
			[{"item_code": row.item_code, "rate": row.rate, "qty": row.qty, "docname": row.name}]
		)
		update_child_qty_rate("Supplier Quotation", trans_items, sq.name)

		self.assertEqual(rfq_quote_status(rfq.name, supplier), "Pending")


def rfq_quote_status(rfq, supplier):
	return frappe.db.get_value(
		"Request for Quotation Supplier", {"parent": rfq, "supplier": supplier}, "quote_status"
	)


test_records = frappe.get_test_records("Supplier Quotation")
