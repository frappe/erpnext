# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
from frappe.tests import change_settings
from frappe.utils import add_days, flt, getdate, nowdate
from frappe.utils.data import today

from erpnext.accounts.default_accounts import ADVANCE_PAID
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.party import get_due_date_from_template
from erpnext.buying.doctype.purchase_order.mapper import (
	make_inter_company_sales_order,
	make_purchase_receipt,
)
from erpnext.buying.doctype.purchase_order.mapper import (
	make_purchase_invoice as make_pi_from_po,
)
from erpnext.buying.doctype.purchase_order.purchase_order import item_last_purchase_rate
from erpnext.controllers.accounts_controller import InvalidQtyError, update_child_qty_rate
from erpnext.manufacturing.doctype.blanket_order.test_blanket_order import make_blanket_order
from erpnext.stock.doctype.item.item import get_last_purchase_details, make_item_price
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.material_request.mapper import make_purchase_order
from erpnext.stock.doctype.material_request.test_material_request import make_material_request
from erpnext.stock.doctype.purchase_receipt.mapper import (
	make_purchase_invoice as make_pi_from_pr,
)
from erpnext.tests.assertions import assert_raises_with_savepoint
from erpnext.tests.utils import ERPNextTestSuite


class TestPurchaseOrder(ERPNextTestSuite):
	def test_group_warehouse_order_is_received_in_a_leaf(self):
		group = "_Test Warehouse Group - _TC"
		child = "_Test Warehouse Group-C1 - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		ordered_qty = lambda warehouse: flt(  # noqa: E731
			frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "ordered_qty")
		)

		po = create_purchase_order(item_code=item, qty=5, warehouse=group)
		self.assertEqual(po.items[0].warehouse, group)
		self.assertEqual(ordered_qty(group), 5)

		# a bill that moves no stock is not held back by the group
		pi = make_pi_from_po(po.name)
		pi.insert()
		pi.update_stock = 1
		self.assertRaisesRegex(frappe.ValidationError, "is a group warehouse", pi.save)

		# only the order takes a group: the receipt is refused until a leaf is chosen
		pr = make_purchase_receipt(po.name)
		self.assertRaisesRegex(frappe.ValidationError, "is a group warehouse", pr.save)

		pr.items[0].warehouse = child
		pr.submit()
		self.assertEqual(ordered_qty(group), 0)
		self.assertEqual(ordered_qty(child), 0)

	def test_group_warehouse_is_refused_for_a_subcontracted_order(self):
		po = create_purchase_order(
			item_code="_Test Non Stock Item",
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
			warehouse="_Test Warehouse Group - _TC",
			do_not_save=True,
		)
		self.assertRaisesRegex(frappe.ValidationError, "is a group warehouse", po.insert)

	def test_service_qty_and_finished_good_qty_stay_in_step(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.subcontracting.doctype.subcontracting_bom.test_subcontracting_bom import (
			create_subcontracting_bom,
		)

		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[make_item(properties={"is_stock_item": 1}).name])
		service_item = make_item(properties={"is_stock_item": 0}).name
		create_subcontracting_bom(
			finished_good=fg_item, finished_good_bom=bom.name, service_item=service_item, service_item_qty=2
		)
		po = create_purchase_order(
			item_code=service_item,
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
			do_not_save=True,
		)
		po.items[0].update({"fg_item": fg_item, "fg_item_qty": 10, "qty": None})
		po.insert()
		self.assertEqual(po.items[0].qty, 20)

		for row, expected in (
			({"fg_item_qty": 12}, (12, 24)),
			({"qty": 30}, (15, 30)),
			({"fg_item_qty": 7, "qty": 10}, (7, 10)),
		):
			with self.subTest(row=row):
				po.items[0].update(row)
				po.save()
				self.assertEqual((po.items[0].fg_item_qty, po.items[0].qty), expected)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	def test_purchase_order_qty(self):
		po = create_purchase_order(qty=1, do_not_save=True)

		# NonNegativeError with qty=-1
		po.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": -1,
				"rate": 10,
			},
		)
		self.assertRaises(frappe.NonNegativeError, po.save)

		# InvalidQtyError with qty=0
		po.items[1].qty = 0
		self.assertRaises(InvalidQtyError, po.save)

		# No error with qty=1
		po.items[1].qty = 1
		po.save()
		self.assertEqual(po.items[1].qty, 1)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_negative_rates_for_items": 0})
	def test_purchase_order_negative_grand_total_blocked_without_setting(self):
		po = create_purchase_order(qty=1, rate=100, do_not_save=True)
		po.append("items", {"item_code": "_Test Item 2", "qty": 1, "rate": -150, "schedule_date": nowdate()})
		self.assertRaises(frappe.ValidationError, po.save)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_negative_rates_for_items": 1})
	def test_purchase_order_negative_grand_total_allowed_with_setting(self):
		"""Use a negative rate to represent a credit while order quantities remain positive."""
		po = create_purchase_order(qty=1, rate=100, do_not_save=True)
		po.append("items", {"item_code": "_Test Item 2", "qty": 1, "rate": -150, "schedule_date": nowdate()})
		po.save()
		po.submit()
		self.assertEqual(po.docstatus, 1)
		self.assertTrue(po.base_grand_total < 0)

	def test_purchase_order_zero_qty_cannot_be_forced_by_the_client(self):
		po = create_purchase_order(qty=0, do_not_save=True)
		po.has_unit_price_items = 1

		self.assertRaises(InvalidQtyError, po.save)

	def test_purchase_order_zero_qty(self):
		po = create_purchase_order(qty=0, do_not_save=True)

		with change_settings("Buying Settings", {"allow_zero_qty_in_purchase_order": 1}):
			po.save()
			self.assertEqual(po.items[0].qty, 0)

	def test_make_purchase_receipt(self):
		po = create_purchase_order(do_not_submit=True)
		self.assertRaises(frappe.ValidationError, make_purchase_receipt, po.name)
		po.submit()

		pr = create_pr_against_po(po.name)
		self.assertEqual(len(pr.get("items")), 1)

	def test_ordered_qty(self):
		existing_ordered_qty = get_ordered_qty()

		po = create_purchase_order(do_not_submit=True)
		self.assertRaises(frappe.ValidationError, make_purchase_receipt, po.name)

		po.submit()
		self.assertEqual(get_ordered_qty(), existing_ordered_qty + 10)

		create_pr_against_po(po.name)
		self.assertEqual(get_ordered_qty(), existing_ordered_qty + 6)

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 4)

		frappe.db.set_value("Item", "_Test Item", "over_delivery_receipt_allowance", 50)

		pr = create_pr_against_po(po.name, received_qty=8)
		self.assertEqual(get_ordered_qty(), existing_ordered_qty)

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 12)

		pr.cancel()
		self.assertEqual(get_ordered_qty(), existing_ordered_qty + 6)

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 4)

	def test_make_purchase_receipt_respects_over_receipt_allowance(self):
		"""make_purchase_receipt must include fully-received PO lines when
		over_delivery_receipt_allowance permits further receipt.

		Regression test for #55246: the mapper dropped rows once
		received_qty >= qty, ignoring the configured tolerance.
		"""
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt

		# 50% tolerance — 10 ordered allows up to 15 received
		frappe.db.set_value("Item", "_Test Item", "over_delivery_receipt_allowance", 50)
		try:
			po = create_purchase_order()
			create_pr_against_po(po.name, received_qty=10)

			po.load_from_db()
			self.assertEqual(po.get("items")[0].received_qty, 10)

			# onload must flag pending receivable qty so the UI keeps the
			# "Create > Purchase Receipt" button visible even at per_received = 100
			po.run_method("onload")
			self.assertTrue(
				po.get_onload("has_pending_receivable_qty"),
				"onload should flag pending receivable qty while tolerance is available",
			)

			# Re-mapping the same PO must yield a PR with the row present
			# and qty pre-filled to the remaining tolerance (15 - 10 = 5)
			pr = make_purchase_receipt(po.name)
			self.assertEqual(
				len(pr.get("items")), 1, "Fully-received row dropped despite available tolerance"
			)
			self.assertEqual(pr.get("items")[0].item_code, "_Test Item")
			self.assertEqual(pr.get("items")[0].qty, 5)
			self.assertEqual(pr.get("items")[0].purchase_order_item, po.get("items")[0].name)

			# Tolerance exhausted → row must be filtered out as before
			create_pr_against_po(po.name, received_qty=5)
			po.load_from_db()
			self.assertEqual(po.get("items")[0].received_qty, 15)

			po.run_method("onload")
			self.assertFalse(
				po.get_onload("has_pending_receivable_qty"),
				"onload should clear pending receivable flag once tolerance is exhausted",
			)

			pr_empty = make_purchase_receipt(po.name)
			self.assertEqual(
				len(pr_empty.get("items")), 0, "Row should be dropped once tolerance is exhausted"
			)
		finally:
			frappe.db.set_value("Item", "_Test Item", "over_delivery_receipt_allowance", 0)

	def test_over_receipt_keeps_whole_number_uom_qty(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt

		item = make_item(
			"_Test Over Receipt Whole Item",
			{"is_stock_item": 1, "stock_uom": "_Test UOM", "over_delivery_receipt_allowance": 50},
		).name
		po = create_purchase_order(item_code=item, qty=3)
		create_pr_against_po(po.name, received_qty=3)

		po.load_from_db()
		self.assertTrue(po.has_pending_receivable_qty())
		pr = make_purchase_receipt(po.name)
		self.assertEqual([row.qty for row in pr.items], [1])
		pr.submit()

		po.load_from_db()
		self.assertFalse(po.has_pending_receivable_qty())
		self.assertEqual(len(make_purchase_receipt(po.name).items), 0)

	def test_over_receipt_fractional_allowance_exhausted_for_whole_number_uom(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt

		item = make_item(
			"_Test Over Receipt Whole Item 10",
			{"is_stock_item": 1, "stock_uom": "_Test UOM", "over_delivery_receipt_allowance": 10},
		).name
		po = create_purchase_order(item_code=item, qty=3)
		create_pr_against_po(po.name, received_qty=3)

		po.load_from_db()
		self.assertFalse(po.has_pending_receivable_qty())
		self.assertEqual(len(make_purchase_receipt(po.name).items), 0)

	def test_ordered_qty_against_pi_with_update_stock(self):
		existing_ordered_qty = get_ordered_qty()
		po = create_purchase_order()

		self.assertEqual(get_ordered_qty(), existing_ordered_qty + 10)

		frappe.db.set_value("Item", "_Test Item", "over_delivery_receipt_allowance", 50)
		frappe.db.set_value("Item", "_Test Item", "over_billing_allowance", 20)

		pi = make_pi_from_po(po.name)
		pi.update_stock = 1
		pi.items[0].qty = 12
		pi.insert()
		pi.submit()

		self.assertEqual(get_ordered_qty(), existing_ordered_qty)

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 12)

		pi.cancel()
		self.assertEqual(get_ordered_qty(), existing_ordered_qty + 10)

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 0)

		frappe.db.set_value("Item", "_Test Item", "over_delivery_receipt_allowance", 0)
		frappe.db.set_value("Item", "_Test Item", "over_billing_allowance", 0)
		frappe.db.set_single_value("Accounts Settings", "over_billing_allowance", 0)

	def test_stock_qty_is_editable_in_update_items_only_with_the_setting(self):
		po = create_purchase_order()
		for enabled in (0, 1):
			with self.change_settings(
				"Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": enabled}
			):
				po.run_method("onload")
				self.assertEqual(po.get_onload("can_edit_stock_qty"), enabled)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": 1})
	def test_update_items_keeps_stock_qty_when_conversion_factor_follows_qty(self):
		po = make_purchase_order_for_weighed_item()
		update_qty_and_conversion_factor(po, 174.6, 0.051546392)

		self.assertEqual(po.items[0].qty, 174.6)
		self.assertEqual(po.items[0].conversion_factor, 0.051546392)
		self.assertEqual(po.items[0].stock_qty, 9)
		self.assertEqual(po.items[0].amount, 34920)
		self.assertEqual(get_ordered_qty(po.items[0].item_code), 9)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": 1})
	def test_update_items_keeps_stock_qty_of_a_partly_received_row(self):
		po = make_purchase_order_for_weighed_item()
		receive_weighed_item(po, 39.6, 0.050505051)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"less than received quantity",
			update_qty_and_conversion_factor,
			po,
			39,
			0.230769231,
		)

		update_qty_and_conversion_factor(po, 174.6, 0.051546392)
		self.assertEqual(po.items[0].stock_qty, 9)

		receive_weighed_item(po, 135, 0.051851852)
		po.reload()
		self.assertEqual(po.per_received, 100)
		self.assertEqual(get_ordered_qty(po.items[0].item_code), 0)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": 0})
	def test_update_items_keeps_conversion_factor_of_a_partly_received_row_without_the_setting(self):
		po = make_purchase_order_for_weighed_item()
		receive_weighed_item(po, 39.6, 0.050505051)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Cannot change the UOM or conversion factor",
			update_qty_and_conversion_factor,
			po,
			174.6,
			0.051546392,
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": 1})
	def test_orders_for_parts_of_a_material_request_add_up_to_its_stock_qty(self):
		item = make_item_with_fractional_box()
		mr = make_material_request(item_code=item, qty=3, uom="Box", conversion_factor=0.666666667)
		self.assert_orders_for_parts_add_up(mr.items[0], lambda: make_purchase_order(mr.name))

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": 1})
	def test_receipts_for_parts_of_a_material_request_add_up_to_its_stock_qty(self):
		mr = receive_material_request_in_parts()
		self.assertEqual(
			mr.items[0].received_qty, flt(mr.items[0].stock_qty, mr.precision("stock_qty", "items"))
		)
		self.assertEqual(mr.per_received, 100)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": 0})
	def test_receipts_for_parts_of_a_material_request_add_up_to_its_unrounded_stock_qty(self):
		mr = receive_material_request_in_parts()
		self.assertEqual(mr.items[0].received_qty, mr.items[0].stock_qty)
		self.assertEqual(mr.per_received, 100)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": 0})
	def test_receipt_of_a_material_request_in_a_whole_number_uom_completes_it(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 0.3333}],
			}
		).name
		mr = make_material_request(item_code=item, qty=3, uom="Box", conversion_factor=0.3333)
		po = make_purchase_order(mr.name)
		po.supplier = "_Test Supplier"
		po.submit()
		make_purchase_receipt(po.name).submit()

		mr.reload()
		self.assertEqual(mr.items[0].received_qty, mr.items[0].stock_qty)
		self.assertEqual(mr.per_received, 100)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": 1})
	def test_orders_for_parts_of_a_supplier_quotation_add_up_to_its_stock_qty(self):
		from erpnext.buying.doctype.supplier_quotation.mapper import (
			make_purchase_order as make_po_from_sq,
		)

		item = make_item_with_fractional_box()
		sq = frappe.get_doc(
			{
				"doctype": "Supplier Quotation",
				"supplier": "_Test Supplier",
				"company": "_Test Company",
				"items": [
					{
						"item_code": item,
						"qty": 3,
						"uom": "Box",
						"rate": 100,
						"warehouse": "_Test Warehouse - _TC",
					}
				],
			}
		).insert()
		sq.submit()

		def make_order():
			po = make_po_from_sq(sq.name)
			po.schedule_date = add_days(nowdate(), 1)
			return po

		self.assert_orders_for_parts_add_up(sq.items[0], make_order, over_order_fails=False)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"allow_to_edit_stock_uom_qty_for_purchase": 1, "allow_to_edit_stock_uom_qty_for_sales": 1},
	)
	def test_orders_for_parts_of_a_sales_order_add_up_to_its_stock_qty(self):
		so = make_sales_order_for_fractional_box()
		self.assert_orders_for_parts_add_up(so.items[0], lambda: make_po_for_sales_order_row(so.items[0]))

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"allow_to_edit_stock_uom_qty_for_purchase": 1, "allow_to_edit_stock_uom_qty_for_sales": 1},
	)
	def test_removing_rows_ordered_for_a_sales_order_row_clears_its_ordered_qty(self):
		so = make_sales_order_for_fractional_box()
		po = make_po_for_sales_order_row(so.items[0])
		po.items[0].qty = 1
		po.append("items", {**po.items[0].as_dict(), "name": None, "idx": None})
		po.append(
			"items",
			{"item_code": "_Test Item", "qty": 1, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
		)
		po.submit()
		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "ordered_qty"), 1.33)

		unlinked_row = po.items[2]
		trans_item = json.dumps(
			[{"item_code": unlinked_row.item_code, "qty": 1, "rate": 100, "docname": unlinked_row.name}]
		)
		update_child_qty_rate("Purchase Order", trans_item, po.name)

		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "ordered_qty"), 0)

	def assert_orders_for_parts_add_up(self, source_row, make_order, over_order_fails=True):
		"""Orders of 1 + 1 + 1 Box for a 3 Box source row add up to its stock qty; over-ordering fails unless allowed."""
		from erpnext.controllers.status_updater import OverAllowanceError

		frappe.db.set_single_value("Buying Settings", "over_order_allowance", 0)
		frappe.db.set_single_value("Stock Settings", "over_delivery_receipt_allowance", 0)

		def order(qty):
			po = make_order()
			po.supplier = "_Test Supplier"
			po.items[0].qty = qty
			return po

		order(1).submit()
		order(1).submit()
		if over_order_fails:
			with assert_raises_with_savepoint(self, OverAllowanceError):
				order(2).submit()
		order(1).submit()

		self.assertEqual(
			frappe.db.get_value(source_row.doctype, source_row.name, "ordered_qty"),
			flt(source_row.stock_qty, source_row.precision("stock_qty")),
		)

	def test_over_order_allowance_against_material_request(self) -> None:
		"""Over Order Allowance in Buying Settings must govern PO qty vs MR qty independently
		from Over Delivery/Receipt Allowance which governs receipt/delivery against a PO."""
		mr = make_material_request(qty=100)
		po = make_purchase_order(mr.name)
		po.supplier = "_Test Supplier"
		po.items[0].qty = 110  # 10% over the MR qty

		# Without any allowance, submitting should raise an OverAllowanceError
		from erpnext.controllers.status_updater import OverAllowanceError

		frappe.db.set_single_value("Buying Settings", "over_order_allowance", 0)
		frappe.db.set_single_value("Stock Settings", "over_delivery_receipt_allowance", 0)
		self.assertRaises(OverAllowanceError, po.submit)

		# Granting 10% in Over Order Allowance (Buying Settings) must allow the submit
		frappe.db.set_single_value("Buying Settings", "over_order_allowance", 10)
		po.reload()
		po.items[0].qty = 110
		po.submit()
		self.assertEqual(po.docstatus, 1)
		po.cancel()

		# Over Delivery/Receipt Allowance must remain independent — changing it must not
		# affect the MR → PO validation when Over Order Allowance is 0.
		frappe.db.set_single_value("Buying Settings", "over_order_allowance", 0)
		frappe.db.set_single_value("Stock Settings", "over_delivery_receipt_allowance", 50)

		mr2 = make_material_request(qty=100)
		po2 = make_purchase_order(mr2.name)
		po2.supplier = "_Test Supplier"
		po2.items[0].qty = 110
		self.assertRaises(OverAllowanceError, po2.submit)

		# Stock over-delivery role must not bypass over-ordering against Material Request.
		with self.change_settings(
			"Stock Settings", {"role_allowed_to_over_deliver_receive": "Stock Manager"}
		):
			test_user = frappe.get_doc("User", "test@example.com")
			test_user.add_roles("Stock Manager")

			mr3 = make_material_request(qty=100)
			po3 = make_purchase_order(mr3.name)
			po3.supplier = "_Test Supplier"
			po3.items[0].qty = 110
			with self.set_user("test@example.com"):
				po3.flags.ignore_permissions = True
				self.assertRaises(OverAllowanceError, po3.submit)

		# cleanup
		frappe.db.set_single_value("Buying Settings", "over_order_allowance", 0)
		frappe.db.set_single_value("Stock Settings", "over_delivery_receipt_allowance", 0)

	def test_update_remove_child_linked_to_mr(self):
		"""Test impact on linked PO and MR on deleting/updating row."""
		mr = make_material_request(qty=10)
		po = make_purchase_order(mr.name)
		po.supplier = "_Test Supplier"
		po.save()
		po.submit()

		first_item_of_po = po.get("items")[0]
		existing_ordered_qty = get_ordered_qty()  # 10
		existing_requested_qty = get_requested_qty()  # 0

		# decrease ordered qty by 3 (10 -> 7) and add item
		trans_item = json.dumps(
			[
				{
					"item_code": first_item_of_po.item_code,
					"rate": first_item_of_po.rate,
					"qty": 7,
					"docname": first_item_of_po.name,
				},
				{"item_code": "_Test Item 2", "rate": 200, "qty": 2},
			]
		)
		update_child_qty_rate("Purchase Order", trans_item, po.name)
		mr.reload()

		# requested qty increases as ordered qty decreases
		self.assertEqual(get_requested_qty(), existing_requested_qty + 3)  # 3
		self.assertEqual(mr.items[0].ordered_qty, 7)

		self.assertEqual(get_ordered_qty(), existing_ordered_qty - 3)  # 7

		# delete first item linked to Material Request
		trans_item = json.dumps([{"item_code": "_Test Item 2", "rate": 200, "qty": 2}])
		update_child_qty_rate("Purchase Order", trans_item, po.name)
		mr.reload()

		# requested qty increases as ordered qty is 0 (deleted row)
		self.assertEqual(get_requested_qty(), existing_requested_qty + 10)  # 10
		self.assertEqual(mr.items[0].ordered_qty, 0)

		# ordered qty decreases as ordered qty is 0 (deleted row)
		self.assertEqual(get_ordered_qty(), existing_ordered_qty - 10)  # 0

	def test_update_child(self):
		mr = make_material_request(qty=10)
		po = make_purchase_order(mr.name)
		po.supplier = "_Test Supplier"
		po.items[0].qty = 4
		po.save()
		po.submit()

		create_pr_against_po(po.name)

		make_pi_from_po(po.name)

		existing_ordered_qty = get_ordered_qty()
		existing_requested_qty = get_requested_qty()

		trans_item = json.dumps(
			[{"item_code": "_Test Item", "rate": 200, "qty": 7, "docname": po.items[0].name}]
		)
		update_child_qty_rate("Purchase Order", trans_item, po.name)

		mr.reload()
		self.assertEqual(mr.items[0].ordered_qty, 7)
		self.assertEqual(mr.per_ordered, 70)
		self.assertEqual(get_requested_qty(), existing_requested_qty - 3)

		po.reload()
		self.assertEqual(po.get("items")[0].rate, 200)
		self.assertEqual(po.get("items")[0].qty, 7)
		self.assertEqual(po.get("items")[0].amount, 1400)
		self.assertEqual(get_ordered_qty(), existing_ordered_qty + 3)

	def test_update_child_keeps_description_markup_safe(self):
		po = create_purchase_order()
		trans_item = json.dumps(
			[
				{
					"item_code": po.items[0].item_code,
					"rate": po.items[0].rate,
					"qty": po.items[0].qty,
					"docname": po.items[0].name,
					"description": '<p>Bolts</p><img src="x" onerror="alert(1)"><script>alert(2)</script>',
				}
			]
		)
		update_child_qty_rate("Purchase Order", trans_item, po.name)

		description = frappe.db.get_value("Purchase Order Item", po.items[0].name, "description")
		self.assertIn("<p>Bolts</p>", description)
		self.assertNotIn("onerror", description)
		self.assertNotIn("<script", description)

	def test_update_child_qty_with_conversion_factor_after_receipt(self):
		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 5}])
		purchase_order = create_purchase_order(item_code=item.item_code, qty=6, do_not_save=True)
		purchase_order.items[0].uom = "Box"
		purchase_order.items[0].conversion_factor = 5
		purchase_order.save()
		purchase_order.submit()
		create_pr_against_po(purchase_order.name, 2)

		row = purchase_order.items[0]
		trans_items = json.dumps(
			[
				{
					"item_code": row.item_code,
					"rate": row.rate,
					"qty": 4,
					"uom": row.uom,
					"conversion_factor": 2,
					"docname": row.name,
				}
			]
		)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Cannot set quantity less than received quantity",
			update_child_qty_rate,
			"Purchase Order",
			trans_items,
			purchase_order.name,
		)

	def test_update_child_uom_after_receipt_is_refused(self):
		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}])
		purchase_order = create_purchase_order(item_code=item.item_code, qty=10, do_not_save=True)
		purchase_order.items[0].uom = "Box"
		purchase_order.items[0].conversion_factor = 12
		purchase_order.save()
		purchase_order.submit()
		create_pr_against_po(purchase_order.name, 5)

		row = purchase_order.items[0]
		trans_items = json.dumps(
			[
				{
					"item_code": row.item_code,
					"rate": 100,
					"qty": 120,
					"uom": item.stock_uom,
					"conversion_factor": 1,
					"docname": row.name,
				}
			]
		)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Cannot change the UOM or conversion factor",
			update_child_qty_rate,
			"Purchase Order",
			trans_items,
			purchase_order.name,
		)

	def test_update_child_adding_new_item(self):
		po = create_purchase_order(do_not_save=1)
		po.items[0].qty = 4
		po.save()
		po.submit()
		make_pr_against_po(po.name, 2)

		po.load_from_db()
		existing_ordered_qty = get_ordered_qty()
		existing_ordered_qty_in_new_warehouse = get_ordered_qty(warehouse="_Test Warehouse 2 - _TC")
		first_item_of_po = po.get("items")[0]

		trans_item = json.dumps(
			[
				{
					"item_code": first_item_of_po.item_code,
					"rate": first_item_of_po.rate,
					"qty": first_item_of_po.qty,
					"docname": first_item_of_po.name,
				},
				{"item_code": "_Test Item", "rate": 200, "qty": 7, "warehouse": "_Test Warehouse 2 - _TC"},
			]
		)
		update_child_qty_rate("Purchase Order", trans_item, po.name)

		po.reload()
		self.assertEqual(len(po.get("items")), 2)
		self.assertEqual(po.get("items")[-1].warehouse, "_Test Warehouse 2 - _TC")
		self.assertEqual(po.status, "To Receive and Bill")
		# ordered qty should increase on row addition, in the warehouse passed for the new row
		self.assertEqual(get_ordered_qty(), existing_ordered_qty)
		self.assertEqual(
			get_ordered_qty(warehouse="_Test Warehouse 2 - _TC"),
			existing_ordered_qty_in_new_warehouse + 7,
		)

	def test_update_child_adding_new_item_without_any_default_warehouse(self):
		stock_item = make_item("_Test PO Item Without Default Warehouse", {"is_stock_item": 1}).name
		service_item = make_item("_Test PO Item Non Stock", {"is_stock_item": 0}).name

		po = create_purchase_order(do_not_save=1)
		po.save()
		po.submit()
		first_item_of_po = po.get("items")[0]

		frappe.db.set_value("Company", po.company, "default_warehouse", None)

		def get_trans_items(item_code):
			return json.dumps(
				[
					{
						"item_code": first_item_of_po.item_code,
						"rate": first_item_of_po.rate,
						"qty": first_item_of_po.qty,
						"docname": first_item_of_po.name,
					},
					{"item_code": item_code, "rate": 200, "qty": 7},
				]
			)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Cannot find a default warehouse",
			update_child_qty_rate,
			"Purchase Order",
			get_trans_items(stock_item),
			po.name,
		)

		update_child_qty_rate("Purchase Order", get_trans_items(service_item), po.name)

		po.reload()
		self.assertEqual(po.get("items")[-1].item_code, service_item)
		self.assertFalse(po.get("items")[-1].warehouse)

	def test_update_child_removing_item(self):
		po = create_purchase_order(do_not_save=1)
		po.items[0].qty = 4
		po.save()
		po.submit()
		make_pr_against_po(po.name, 2)

		po.reload()
		first_item_of_po = po.get("items")[0]
		existing_ordered_qty = get_ordered_qty()
		# add an item
		trans_item = json.dumps(
			[
				{
					"item_code": first_item_of_po.item_code,
					"rate": first_item_of_po.rate,
					"qty": first_item_of_po.qty,
					"docname": first_item_of_po.name,
				},
				{"item_code": "_Test Item", "rate": 200, "qty": 7},
			]
		)
		update_child_qty_rate("Purchase Order", trans_item, po.name)

		po.reload()

		# ordered qty should increase on row addition
		self.assertEqual(get_ordered_qty(), existing_ordered_qty + 7)

		# check if can remove received item
		trans_item = json.dumps(
			[{"item_code": "_Test Item", "rate": 200, "qty": 7, "docname": po.get("items")[1].name}]
		)
		self.assertRaises(
			frappe.ValidationError, update_child_qty_rate, "Purchase Order", trans_item, po.name
		)

		first_item_of_po = po.get("items")[0]
		trans_item = json.dumps(
			[
				{
					"item_code": first_item_of_po.item_code,
					"rate": first_item_of_po.rate,
					"qty": first_item_of_po.qty,
					"docname": first_item_of_po.name,
				}
			]
		)
		update_child_qty_rate("Purchase Order", trans_item, po.name)

		po.reload()
		self.assertEqual(len(po.get("items")), 1)
		self.assertEqual(po.status, "To Receive and Bill")

		# ordered qty should decrease (back to initial) on row deletion
		self.assertEqual(get_ordered_qty(), existing_ordered_qty)

	def test_update_child_cannot_remove_returned_item(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		po = create_purchase_order(do_not_save=1)
		po.append(
			"items",
			{
				"item_code": "_Test Item Home Desktop 100",
				"qty": 1,
				"rate": 100,
				"warehouse": po.items[0].warehouse,
				"schedule_date": po.schedule_date,
			},
		)
		po.submit()
		pr = make_purchase_receipt(po.name)
		pr.submit()
		purchase_return = make_return_doc("Purchase Receipt", pr.name)
		purchase_return.items = purchase_return.items[1:]
		purchase_return.submit()

		kept_row = po.items[0]
		trans_item = json.dumps(
			[
				{
					"item_code": kept_row.item_code,
					"rate": kept_row.rate,
					"qty": kept_row.qty,
					"docname": kept_row.name,
				}
			]
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"already been received",
			update_child_qty_rate,
			"Purchase Order",
			trans_item,
			po.name,
		)

	def test_discount_amount_partial_purchase_receipt(self):
		po = create_purchase_order(qty=4, rate=100, do_not_save=1)
		po.apply_discount_on = "Grand Total"
		po.discount_amount = 120
		po.save()
		po.submit()

		self.assertEqual(po.grand_total, 280)

		pr1 = make_purchase_receipt(po.name)
		pr1.items[0].qty = 3
		pr1.save()
		pr1.submit()

		self.assertEqual(pr1.discount_amount, 120)
		self.assertEqual(pr1.grand_total, 180)

		pr2 = make_purchase_receipt(po.name)
		pr2.save()
		pr2.submit()

		self.assertEqual(pr2.discount_amount, 0)
		self.assertEqual(pr2.grand_total, 100)

	def test_update_child_perm(self):
		po = create_purchase_order(item_code="_Test Item", qty=4)

		user = "test@example.com"
		test_user = frappe.get_doc("User", user)
		test_user.add_roles("Accounts User")

		with self.set_user(user):
			# update qty
			trans_item = json.dumps(
				[{"item_code": "_Test Item", "rate": 200, "qty": 7, "docname": po.items[0].name}]
			)
			self.assertRaises(
				frappe.ValidationError, update_child_qty_rate, "Purchase Order", trans_item, po.name
			)

			# add new item
			trans_item = json.dumps([{"item_code": "_Test Item", "rate": 100, "qty": 2}])
			self.assertRaises(
				frappe.ValidationError, update_child_qty_rate, "Purchase Order", trans_item, po.name
			)

	def test_update_child_with_tax_template(self):
		"""
		Test Action: Create a PO with one item having its tax account head already in the PO.
		Add the same item + new item with tax template via Update Items.
		Expected result: First Item's tax row is updated. New tax row is added for second Item.
		"""
		if not frappe.db.exists("Item", "Test Item with Tax"):
			make_item(
				"Test Item with Tax",
				{
					"is_stock_item": 1,
				},
			)

		if not frappe.db.exists("Item Tax Template", {"title": "Test Update Items Template"}):
			frappe.get_doc(
				{
					"doctype": "Item Tax Template",
					"title": "Test Update Items Template",
					"company": "_Test Company",
					"taxes": [
						{
							"tax_type": "_Test Account Service Tax - _TC",
							"tax_rate": 10,
						}
					],
				}
			).insert()

		new_item_with_tax = frappe.get_doc("Item", "Test Item with Tax")

		if not frappe.db.exists(
			"Item Tax",
			{"item_tax_template": "Test Update Items Template - _TC", "parent": "Test Item with Tax"},
		):
			new_item_with_tax.append(
				"taxes", {"item_tax_template": "Test Update Items Template - _TC", "valid_from": nowdate()}
			)
			new_item_with_tax.save()

		tax_template = "_Test Account Excise Duty @ 10 - _TC"
		item = "_Test Item Home Desktop 100"
		if not frappe.db.exists("Item Tax", {"parent": item, "item_tax_template": tax_template}):
			item_doc = frappe.get_doc("Item", item)
			item_doc.append("taxes", {"item_tax_template": tax_template, "valid_from": nowdate()})
			item_doc.save()
		else:
			# update valid from
			frappe.db.set_value(
				"Item Tax", {"parent": item, "item_tax_template": tax_template}, "valid_from", nowdate()
			)

		po = create_purchase_order(item_code=item, qty=1, do_not_save=1)

		po.append(
			"taxes",
			{
				"account_head": "_Test Account Excise Duty - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Excise Duty",
				"doctype": "Purchase Taxes and Charges",
				"rate": 10,
			},
		)
		po.insert()
		po.submit()

		self.assertEqual(po.taxes[0].tax_amount, 50)
		self.assertEqual(po.taxes[0].total, 550)

		items = json.dumps(
			[
				{"item_code": item, "rate": 500, "qty": 1, "docname": po.items[0].name},
				{
					"item_code": item,
					"rate": 100,
					"qty": 1,
				},  # added item whose tax account head already exists in PO
				{
					"item_code": new_item_with_tax.name,
					"rate": 100,
					"qty": 1,
				},  # added item whose tax account head  is missing in PO
			]
		)
		update_child_qty_rate("Purchase Order", items, po.name)

		po.reload()
		self.assertEqual(po.taxes[0].tax_amount, 70)
		self.assertEqual(po.taxes[0].total, 770)
		self.assertEqual(po.taxes[1].account_head, "_Test Account Service Tax - _TC")
		self.assertEqual(po.taxes[1].tax_amount, 70)
		self.assertEqual(po.taxes[1].total, 840)

		# teardown
		frappe.db.set_value(
			"Item Tax", {"parent": item, "item_tax_template": tax_template}, "valid_from", None
		)
		po.cancel()
		po.delete()
		new_item_with_tax.delete()
		frappe.get_doc("Item Tax Template", "Test Update Items Template - _TC").delete()

	@ERPNextTestSuite.change_settings("Buying Settings", {"disable_last_purchase_rate": 1})
	def test_update_items_keeps_last_purchase_rate_when_disabled(self):
		item = make_item("_Test Update Items Last Purchase Rate", {"is_stock_item": 1}).name
		po = create_purchase_order(item_code=item, rate=77)

		trans_item = json.dumps([{"item_code": item, "rate": 55, "qty": 10, "docname": po.items[0].name}])
		update_child_qty_rate("Purchase Order", trans_item, po.name)

		self.assertEqual(frappe.db.get_value("Item", item, "last_purchase_rate"), 0)

	def test_item_last_purchase_rate_in_row_uom(self):
		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}]).name
		frappe.db.set_value("Item", item, "last_purchase_rate", 10)

		po = create_purchase_order(item_code=item, do_not_save=True)
		po.items[0].uom = "Box"
		po.items[0].conversion_factor = 12
		po.get_last_purchase_rate()

		self.assertEqual(po.items[0].rate, 120)
		self.assertEqual(item_last_purchase_rate(po.name, 1, item, 12), 120)

	def test_last_purchase_rate_follows_row_uom_change(self):
		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}]).name
		create_purchase_order(item_code=item, rate=10)

		po = create_purchase_order(item_code=item, do_not_save=True)
		po.items[0].last_purchase_rate = 10
		po.items[0].uom = "Box"
		po.items[0].conversion_factor = 12
		po.insert()

		self.assertEqual(po.items[0].last_purchase_rate, 120)

	def test_last_purchase_rate_follows_update_items_uom_change(self):
		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}]).name
		create_purchase_order(item_code=item, rate=10)
		po = create_purchase_order(item_code=item, rate=10)

		trans_item = json.dumps(
			[
				{
					"docname": po.items[0].name,
					"item_code": item,
					"qty": 1,
					"rate": 120,
					"uom": "Box",
					"conversion_factor": 12,
				}
			]
		)
		update_child_qty_rate("Purchase Order", trans_item, po.name)
		po.reload()

		self.assertEqual(po.items[0].last_purchase_rate, 120)

	def test_last_purchase_details_carry_discount_amount(self):
		item = make_item("_Test Last Purchase Discount Amount", {"is_stock_item": 1}).name
		make_fully_discounted_purchase_order(item)

		details = get_last_purchase_details(item)

		self.assertEqual(details.price_list_rate, 39)
		self.assertEqual(details.discount_amount, 39)
		self.assertEqual(details.rate, 0)

	def test_last_purchase_discount_amount_leaves_out_its_margin(self):
		item = make_item("_Test Last Purchase Discount Amount", {"is_stock_item": 1}).name
		po = create_purchase_order(item_code=item, do_not_save=True)
		po.items[0].update(
			{
				"price_list_rate": 39,
				"margin_type": "Amount",
				"margin_rate_or_amount": 10,
				"discount_amount": 49,
				"rate": 0,
			}
		)
		po.submit()

		self.assertEqual(get_last_purchase_details(item).discount_amount, 39)

	def test_last_purchase_rate_from_a_newer_purchase_invoice(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		item = make_item("_Test Last Purchase Rate From Invoice", {"is_stock_item": 1}).name
		create_purchase_order(
			item_code=item,
			rate=100,
			transaction_date=add_days(nowdate(), -10),
			schedule_date=add_days(nowdate(), 1),
		)
		for days, rate in ((-1, 150), (-5, 120)):
			invoice = make_purchase_invoice(
				item_code=item, rate=rate, posting_date=add_days(nowdate(), days), do_not_save=True
			)
			invoice.set_posting_time = 1
			invoice.submit()

		self.assertEqual(frappe.db.get_value("Item", item, "last_purchase_rate"), 150)

	def test_update_rate_as_per_last_purchase_carries_discount_amount(self):
		item = make_item("_Test Last Purchase Discount Amount", {"is_stock_item": 1}).name
		make_fully_discounted_purchase_order(item)

		po = create_purchase_order(item_code=item, rate=50, do_not_save=True)
		po.get_last_purchase_rate()
		po.save()

		self.assertEqual(po.items[0].discount_amount, 39)
		self.assertEqual(po.items[0].rate, 0)

	def test_update_rate_as_per_last_purchase_clears_the_row_margin(self):
		item = make_item("_Test Last Purchase Discount Amount", {"is_stock_item": 1}).name
		make_fully_discounted_purchase_order(item)

		po = create_purchase_order(item_code=item, do_not_save=True)
		po.items[0].update({"price_list_rate": 39, "rate": 50})
		po.save()
		self.assertEqual(po.items[0].margin_rate_or_amount, 11)

		po.get_last_purchase_rate()
		po.save()

		self.assertFalse(po.items[0].margin_rate_or_amount)
		self.assertEqual(po.items[0].rate, 0)

	def test_rate_pricing_rule_drops_last_purchase_discount_amount(self):
		from erpnext.accounts.doctype.pricing_rule.test_pricing_rule import make_pricing_rule

		item = make_item("_Test Last Purchase Discount Amount", {"is_stock_item": 1}).name
		make_fully_discounted_purchase_order(item)
		make_item_price(item, "Standard Buying", 0)
		make_pricing_rule(item_code=item, buying=1, rate_or_discount="Rate", rate=50)

		details = get_purchase_order_item_details(item)

		self.assertEqual(details.price_list_rate, 50)
		self.assertEqual(details.discount_amount, 0)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 0})
	def test_same_item_from_different_material_requests(self):
		po = make_purchase_order(make_material_request(qty=5).name)
		po = make_purchase_order(make_material_request(qty=5).name, target_doc=po)
		po.supplier = "_Test Supplier"
		po.insert()

		self.assertEqual(len({row.material_request for row in po.items}), 2)

	def test_update_qty(self):
		po = create_purchase_order()

		pr = make_pr_against_po(po.name, 2)

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 2)

		# Check received_qty after making PI from PR without update_stock checked
		pi1 = make_pi_from_pr(pr.name)
		pi1.get("items")[0].qty = 2
		pi1.insert()
		pi1.submit()

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 2)

		# Check received_qty after making PI from PO with update_stock checked
		pi2 = make_pi_from_po(po.name)
		pi2.set("update_stock", 1)
		pi2.get("items")[0].qty = 3
		pi2.insert()
		pi2.submit()

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 5)

		# Check received_qty after making PR from PO
		pr = make_pr_against_po(po.name, 1)

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 6)

	def test_return_against_purchase_order(self):
		po = create_purchase_order()

		pr = make_pr_against_po(po.name, 6)

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 6)

		pi2 = make_pi_from_po(po.name)
		pi2.set("update_stock", 1)
		pi2.get("items")[0].qty = 3
		pi2.insert()
		pi2.submit()

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 9)

		# Make return purchase receipt, purchase invoice and check quantity
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import (
			make_purchase_invoice as make_purchase_invoice_return,
		)
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			make_purchase_receipt as make_purchase_receipt_return,
		)

		pr1 = make_purchase_receipt_return(is_return=1, return_against=pr.name, qty=-3, do_not_submit=True)
		pr1.items[0].purchase_order = po.name
		pr1.items[0].purchase_order_item = po.items[0].name
		pr1.submit()

		pi1 = make_purchase_invoice_return(
			is_return=1, return_against=pi2.name, qty=-1, update_stock=1, do_not_submit=True
		)
		pi1.items[0].purchase_order = po.name
		pi1.items[0].po_detail = po.items[0].name
		pi1.submit()

		po.load_from_db()
		self.assertEqual(po.get("items")[0].received_qty, 5)

	def test_purchase_order_invoice_receipt_workflow(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_purchase_receipt

		po = create_purchase_order()
		pi = make_pi_from_po(po.name)

		pi.submit()

		pr = make_purchase_receipt(pi.name)
		pr.submit()

		pi.load_from_db()

		self.assertEqual(pi.per_received, 100.00)
		self.assertEqual(pi.items[0].qty, pi.items[0].received_qty)

		po.load_from_db()

		self.assertEqual(po.per_received, 100.00)
		self.assertEqual(po.per_billed, 100.00)

		pr.cancel()

		pi.load_from_db()
		pi.cancel()

		po.load_from_db()
		po.cancel()

	def test_make_purchase_invoice(self):
		po = create_purchase_order(do_not_submit=True)

		self.assertRaises(frappe.ValidationError, make_pi_from_po, po.name)

		po.submit()
		pi = make_pi_from_po(po.name)

		self.assertEqual(pi.doctype, "Purchase Invoice")
		self.assertEqual(len(pi.get("items", [])), 1)

	def test_purchase_order_on_hold(self):
		po = create_purchase_order(item_code="_Test Product Bundle Item")
		po.db_set("status", "On Hold")
		pi = make_pi_from_po(po.name)
		pr = make_purchase_receipt(po.name)
		self.assertRaises(frappe.ValidationError, pr.submit)
		self.assertRaises(frappe.ValidationError, pi.submit)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"automatically_fetch_payment_terms": 1})
	def test_make_purchase_invoice_with_terms(self):
		po = create_purchase_order(do_not_save=True)
		po.update({"payment_terms_template": "_Test Payment Term Template"})

		po.save()

		self.assertRaises(frappe.ValidationError, make_pi_from_po, po.name)

		po.submit()

		self.assertEqual(po.payment_schedule[0].payment_amount, 2500.0)
		self.assertEqual(getdate(po.payment_schedule[0].due_date), getdate(po.transaction_date))
		self.assertEqual(po.payment_schedule[1].payment_amount, 2500.0)
		self.assertEqual(getdate(po.payment_schedule[1].due_date), add_days(getdate(po.transaction_date), 30))
		pi = make_pi_from_po(po.name)
		pi.save()

		self.assertEqual(pi.doctype, "Purchase Invoice")
		self.assertEqual(len(pi.get("items", [])), 1)

		self.assertEqual(pi.payment_schedule[0].payment_amount, 2500.0)
		self.assertEqual(getdate(pi.payment_schedule[0].due_date), getdate(po.transaction_date))
		self.assertEqual(pi.payment_schedule[1].payment_amount, 2500.0)
		self.assertEqual(getdate(pi.payment_schedule[1].due_date), add_days(getdate(po.transaction_date), 30))

	def test_warehouse_company_validation(self):
		from erpnext.stock.utils import InvalidWarehouseCompany

		po = create_purchase_order(company="_Test Company 1", do_not_save=True)
		self.assertRaises(InvalidWarehouseCompany, po.insert)

	def test_uom_integer_validation(self):
		from erpnext.utilities.transaction_base import UOMMustBeIntegerError

		po = create_purchase_order(qty=3.4, do_not_save=True)
		self.assertRaises(UOMMustBeIntegerError, po.insert)

	def test_disabled_uom_cannot_be_used_by_purchase_order(self):
		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 1}])
		frappe.db.set_value("UOM", "Box", "enabled", 0)
		po = create_purchase_order(item_code=item.name, do_not_save=True)
		po.items[0].uom = "Box"
		po.items[0].conversion_factor = 1

		self.assertRaises(frappe.ValidationError, po.insert)

	def test_subcontracting_finished_good_qty_must_be_whole_number(self):
		from erpnext.utilities.transaction_base import UOMMustBeIntegerError

		po = create_purchase_order(
			rm_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 1,
					"rate": 100,
					"fg_item": "Subcontracted Item SA1",
					"fg_item_qty": 2.5,
				}
			],
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
			do_not_save=True,
		)

		self.assertRaises(UOMMustBeIntegerError, po.insert)

	def test_min_order_qty_with_uom_conversion_dust(self):
		item_doc = make_item(properties={"min_order_qty": 2000, "stock_uom": "Kg"})
		item_doc.append("uoms", {"uom": "Litre", "conversion_factor": 0.6})
		item_doc.save()
		item = item_doc.name

		precision = frappe.get_precision("Purchase Order Item", "stock_qty")
		po = create_purchase_order(item_code=item, qty=flt(2000 / 0.6, precision), do_not_save=1)
		po.items[0].uom = "Litre"
		po.items[0].conversion_factor = 0.6
		po.insert()

		below_minimum = create_purchase_order(item_code=item, qty=3000, do_not_save=1)
		below_minimum.items[0].uom = "Litre"
		below_minimum.items[0].conversion_factor = 0.6
		self.assertRaises(frappe.ValidationError, below_minimum.insert)

	def test_marginal_min_order_qty_overage_toast(self):
		frappe.db.set_default("float_precision", "3")

		item_doc = make_item(properties={"min_order_qty": 50000, "stock_uom": "_Test UOM 1"})
		item_doc.append("uoms", {"uom": "Pound", "conversion_factor": 453.592292197})
		item_doc.save()
		item = item_doc.name

		def insert_po(qty):
			po = create_purchase_order(item_code=item, qty=qty, do_not_save=1)
			po.items[0].uom = "Pound"
			po.items[0].conversion_factor = 453.592292197
			frappe.clear_messages()
			po.insert()
			return any("minimum order qty" in d.get("message", "") for d in frappe.get_message_log())

		self.assertTrue(insert_po(110.232))
		self.assertFalse(insert_po(150))

	def test_uom_integer_check_tolerates_conversion_dust(self):
		from erpnext.utilities.transaction_base import UOMMustBeIntegerError

		item_doc = make_item(properties={"stock_uom": "Nos"})
		item_doc.append("uoms", {"uom": "Kg", "conversion_factor": 0.6})
		item_doc.save()
		item = item_doc.name

		precision = frappe.get_precision("Purchase Order Item", "stock_qty")
		po = create_purchase_order(item_code=item, qty=flt(2000 / 0.6, precision), do_not_save=1)
		po.items[0].uom = "Kg"
		po.items[0].conversion_factor = 0.6
		po.insert()

		fractional = create_purchase_order(item_code=item, qty=3333.9, do_not_save=1)
		fractional.items[0].uom = "Kg"
		fractional.items[0].conversion_factor = 0.6
		self.assertRaises(UOMMustBeIntegerError, fractional.insert)

	def test_whole_number_stock_qty_and_ordered_qty_drop_conversion_dust(self):
		item_doc = make_item(properties={"stock_uom": "Nos"})
		item_doc.append("uoms", {"uom": "Kg", "conversion_factor": 0.333333333})
		item_doc.save()
		item = item_doc.name

		po = create_purchase_order(item_code=item, qty=300, do_not_save=1)
		po.items[0].uom = "Kg"
		po.items[0].conversion_factor = 0.333333333
		po.insert()
		po.submit()

		self.assertEqual(po.items[0].stock_qty, 100)
		self.assertEqual(get_ordered_qty(item_code=item), 100)

		create_pr_against_po(po.name, received_qty=150)
		self.assertEqual(get_ordered_qty(item_code=item), 50)

	def test_ordered_qty_rounds_each_open_order_for_whole_number_item(self):
		item_doc = make_item(properties={"stock_uom": "Nos"})
		item_doc.append("uoms", {"uom": "Kg", "conversion_factor": 0.6})
		item_doc.save()
		item = item_doc.name

		precision = frappe.get_precision("Purchase Order Item", "stock_qty")
		for _i in range(3):
			po = create_purchase_order(item_code=item, qty=flt(2000 / 0.6, precision), do_not_save=1)
			po.items[0].uom = "Kg"
			po.items[0].conversion_factor = 0.6
			po.insert()
			po.submit()
			self.assertEqual(po.items[0].stock_qty, 2000)

		self.assertEqual(get_ordered_qty(item_code=item), 6000)

	def test_ordered_qty_for_closing_po(self):
		bin = frappe.get_all(
			"Bin",
			filters={"item_code": "_Test Item", "warehouse": "_Test Warehouse - _TC"},
			fields=["ordered_qty"],
		)

		existing_ordered_qty = bin[0].ordered_qty if bin else 0.0

		po = create_purchase_order(item_code="_Test Item", qty=1)

		self.assertEqual(
			get_ordered_qty(item_code="_Test Item", warehouse="_Test Warehouse - _TC"),
			existing_ordered_qty + 1,
		)

		po.update_status("Closed")

		self.assertEqual(
			get_ordered_qty(item_code="_Test Item", warehouse="_Test Warehouse - _TC"), existing_ordered_qty
		)

	def test_group_same_items(self):
		frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 1)
		frappe.get_doc(
			{
				"doctype": "Purchase Order",
				"company": "_Test Company",
				"supplier": "_Test Supplier",
				"is_subcontracted": 0,
				"schedule_date": add_days(nowdate(), 1),
				"currency": frappe.get_cached_value("Company", "_Test Company", "default_currency"),
				"conversion_factor": 1,
				"items": get_same_items(),
				"group_same_items": 1,
			}
		).insert(ignore_permissions=True)

	def test_make_po_without_terms(self):
		po = create_purchase_order(do_not_save=1)

		self.assertFalse(po.get("payment_schedule"))

		po.insert()

		self.assertTrue(po.get("payment_schedule"))

	def test_po_for_blocked_supplier_all(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.save()

		self.assertEqual(supplier.hold_type, "All")
		self.assertRaises(frappe.ValidationError, create_purchase_order)

		supplier.on_hold = 0
		supplier.save()

	def test_po_for_blocked_supplier_invoices(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.hold_type = "Invoices"
		supplier.save()

		self.assertRaises(frappe.ValidationError, create_purchase_order)

		supplier.on_hold = 0
		supplier.save()

	def test_po_for_blocked_supplier_payments(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.hold_type = "Payments"
		supplier.save()

		po = create_purchase_order()

		self.assertRaises(
			frappe.ValidationError,
			get_payment_entry,
			dt="Purchase Order",
			dn=po.name,
			bank_account="_Test Bank - _TC",
		)

		supplier.on_hold = 0
		supplier.save()

	def test_po_for_supplier_released_today(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.release_date = nowdate()
		supplier.hold_type = "Payments"
		supplier.save()

		po = create_purchase_order()

		pe = get_payment_entry(dt="Purchase Order", dn=po.name, bank_account="_Test Bank - _TC")
		self.assertEqual(pe.party, supplier.name)

		supplier.on_hold = 0
		supplier.save()

	def test_po_for_blocked_supplier_payments_past_date(self):
		# this test is meant to fail only if something fails in the try block
		with self.assertRaises(Exception):
			try:
				supplier = frappe.get_doc("Supplier", "_Test Supplier")
				supplier.on_hold = 1
				supplier.hold_type = "Payments"
				supplier.release_date = "2018-03-01"
				supplier.save()

				po = create_purchase_order()
				get_payment_entry("Purchase Order", po.name, bank_account="_Test Bank - _TC")

				supplier.on_hold = 0
				supplier.save()
			except Exception:
				pass
			else:
				raise Exception

	def test_default_payment_terms(self):
		due_date = get_due_date_from_template("_Test Payment Term Template 1", "2023-02-03", None).strftime(
			"%Y-%m-%d"
		)
		self.assertEqual(due_date, "2023-03-31")

	@ERPNextTestSuite.change_settings("Accounts Settings", {"automatically_fetch_payment_terms": 0})
	def test_terms_are_not_copied_if_automatically_fetch_payment_terms_is_unchecked(self):
		po = create_purchase_order(do_not_save=1)
		po.payment_terms_template = "_Test Payment Term Template"
		po.save()
		po.submit()

		frappe.db.set_value("Company", "_Test Company", "payment_terms", "_Test Payment Term Template 1")
		pi = make_pi_from_po(po.name)
		pi.save()

		self.assertEqual(pi.get("payment_terms_template"), "_Test Payment Term Template 1")
		frappe.db.set_value("Company", "_Test Company", "payment_terms", "")

	def test_terms_copied(self):
		po = create_purchase_order(do_not_save=1)
		po.payment_terms_template = "_Test Payment Term Template"
		po.insert()
		po.submit()
		self.assertTrue(po.get("payment_schedule"))

		pi = make_pi_from_po(po.name)
		pi.insert()
		self.assertTrue(pi.get("payment_schedule"))

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"unlink_advance_payment_on_cancelation_of_order": 1}
	)
	def test_advance_payment_entry_unlink_against_purchase_order(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		po_doc = create_purchase_order()

		pe = get_payment_entry("Purchase Order", po_doc.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = po_doc.currency
		pe.paid_to_account_currency = po_doc.currency
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 1
		pe.paid_amount = po_doc.grand_total
		pe.save(ignore_permissions=True)
		pe.submit()

		po_doc = frappe.get_doc("Purchase Order", po_doc.name)
		self.assertEqual(po_doc.advance_paid, po_doc.grand_total)
		po_doc.cancel()

		po_doc.reload()
		self.assertEqual(po_doc.advance_paid, 0)
		self.assertEqual(po_doc.advance_payment_status, "Not Initiated")

		pe_doc = frappe.get_doc("Payment Entry", pe.name)
		pe_doc.cancel()

	def create_account(self, account_name, company, currency, parent):
		if not frappe.db.get_value("Account", filters={"account_name": account_name, "company": company}):
			account = frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": account_name,
					"parent_account": parent,
					"company": company,
					"account_currency": currency,
					"is_group": 0,
					"account_type": "Payable",
				}
			).insert()
		else:
			account = frappe.get_doc("Account", {"account_name": account_name, "company": company})

		return account

	def test_advance_payment_with_separate_party_account_enabled(self):
		"""
		Test "Advance Paid" on Purchase Order, when "Book Advance Payments in Separate Party Account" is enabled and
		the payment entry linked to the Order is allocated to Purchase Invoice.
		"""
		frappe.flags.is_reverse_depr_entry = False
		supplier = "_Test Supplier"
		company = "_Test Company"

		# Setup default 'Advance Paid' account
		account = self.create_account("Advance Paid", company, "INR", "Application of Funds (Assets) - _TC")
		company_doc = frappe.get_doc("Company", company)
		company_doc.book_advance_payments_in_separate_party_account = True
		company_doc.set_default_account(ADVANCE_PAID, account.name)
		company_doc.save()

		po_doc = create_purchase_order(supplier=supplier)

		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		pe = get_payment_entry("Purchase Order", po_doc.name)
		pe.save().submit()

		po_doc.reload()
		self.assertEqual(po_doc.advance_paid, 5000)

		company_doc.book_advance_payments_in_separate_party_account = False
		company_doc.save()

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"unlink_advance_payment_on_cancelation_of_order": 1}
	)
	def test_advance_paid_upon_payment_entry_cancellation(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		frappe.flags.is_reverse_depr_entry = False
		supplier = "_Test Supplier USD"
		company = "_Test Company"

		# Setup default USD payable account for Supplier
		account = self.create_account("Creditors USD", company, "USD", "Accounts Payable - _TC")
		supplier_doc = frappe.get_doc("Supplier", supplier)
		if not [x for x in supplier_doc.accounts if x.company == company]:
			supplier_doc.append("accounts", {"company": company, "account": account.name})
			supplier_doc.save()

		po_doc = create_purchase_order(supplier=supplier, currency="USD", do_not_submit=1)
		po_doc.conversion_rate = 80
		po_doc.submit()

		pe = get_payment_entry("Purchase Order", po_doc.name)
		pe.mode_of_payment = "Cash"
		pe.paid_from = "Cash - _TC"
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 80
		pe.paid_amount = po_doc.base_grand_total
		pe.save(ignore_permissions=True)
		pe.submit()

		po_doc.reload()
		self.assertEqual(po_doc.advance_paid, po_doc.grand_total)
		self.assertEqual(po_doc.party_account_currency, "USD")

		pe_doc = frappe.get_doc("Payment Entry", pe.name)
		pe_doc.cancel()

		po_doc.reload()
		self.assertEqual(po_doc.advance_paid, 0)
		self.assertEqual(po_doc.party_account_currency, "USD")

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	def test_schedule_date(self):
		po = create_purchase_order(do_not_submit=True)
		po.schedule_date = None
		po.append(
			"items",
			{"item_code": "_Test Item", "qty": 1, "rate": 100, "schedule_date": add_days(nowdate(), 5)},
		)
		po.save()
		self.assertEqual(po.schedule_date, getdate(add_days(nowdate(), 1)))

		po.items[0].schedule_date = add_days(nowdate(), 2)
		po.save()
		self.assertEqual(po.schedule_date, getdate(add_days(nowdate(), 2)))

		# Test mixed string, date object, and blank string across rows
		po.items[0].schedule_date = getdate(add_days(nowdate(), 4))
		po.items[1].schedule_date = add_days(nowdate(), 3)
		po.append(
			"items",
			{"item_code": "_Test Item", "qty": 1, "rate": 100, "schedule_date": ""},
		)
		po.save()
		self.assertEqual(po.schedule_date, getdate(add_days(nowdate(), 3)))
		self.assertEqual(getdate(po.items[2].schedule_date), getdate(add_days(nowdate(), 3)))

	def test_po_optional_blanket_order(self):
		"""
		Expected result: Blanket order Ordered Quantity should only be affected on Purchase Order with against_blanket_order = 1.
		Second Purchase Order should not add on to Blanket Orders Ordered Quantity.
		"""

		make_blanket_order(blanket_order_type="Purchasing", quantity=10, rate=10)

		po = create_purchase_order(item_code="_Test Item", qty=5, against_blanket_order=1)
		po_doc = frappe.get_doc("Purchase Order", po.get("name"))
		# To test if the PO has a Blanket Order
		self.assertTrue(po_doc.items[0].blanket_order)

		po = create_purchase_order(item_code="_Test Item", qty=5, against_blanket_order=0)
		po_doc = frappe.get_doc("Purchase Order", po.get("name"))
		# To test if the PO does NOT have a Blanket Order
		self.assertEqual(po_doc.items[0].blanket_order, None)

	def test_blanket_order_on_po_close_and_open(self):
		# Step - 1: Create Blanket Order
		bo = make_blanket_order(blanket_order_type="Purchasing", quantity=10, rate=10)

		# Step - 2: Create Purchase Order
		po = create_purchase_order(
			item_code="_Test Item", qty=5, against_blanket_order=1, against_blanket=bo.name
		)

		bo.load_from_db()
		self.assertEqual(bo.items[0].ordered_qty, 5)

		# Step - 3: Close Purchase Order
		po.update_status("Closed")

		bo.load_from_db()
		self.assertEqual(bo.items[0].ordered_qty, 0)

		# Step - 4: Re-Open Purchase Order
		po.update_status("Re-open")

		bo.load_from_db()
		self.assertEqual(bo.items[0].ordered_qty, 5)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"automatically_fetch_payment_terms": 1})
	def test_payment_terms_are_fetched_when_creating_purchase_invoice(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import (
			create_payment_terms_template,
		)
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.selling.doctype.sales_order.test_sales_order import (
			compare_payment_schedules,
		)

		po = create_purchase_order(qty=10, rate=100, do_not_save=1)
		create_payment_terms_template()
		po.payment_terms_template = "Test Receivable Template"
		po.submit()

		pi = make_purchase_invoice(qty=10, rate=100, do_not_save=1)
		pi.items[0].purchase_order = po.name
		pi.items[0].po_detail = po.items[0].name
		pi.insert()

		# self.assertEqual(po.payment_terms_template, pi.payment_terms_template)
		compare_payment_schedules(self, po, pi)

	@ERPNextTestSuite.change_settings("Selling Settings", {"maintain_same_sales_rate": 1})
	@ERPNextTestSuite.change_settings("Buying Settings", {"maintain_same_rate": 1})
	def test_internal_transfer_flow(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import (
			make_inter_company_purchase_invoice,
		)
		from erpnext.selling.doctype.sales_order.mapper import (
			make_delivery_note,
			make_sales_invoice,
		)
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		prepare_data_for_internal_transfer()
		supplier = "_Test Internal Supplier 2"

		mr = make_material_request(
			qty=2,
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
		)

		po = create_purchase_order(
			company="_Test Company with perpetual inventory",
			supplier=supplier,
			warehouse="Stores - TCP1",
			from_warehouse="_Test Transfer From - TCP1",
			qty=2,
			rate=1,
			material_request=mr.name,
			material_request_item=mr.items[0].name,
		)

		so = make_inter_company_sales_order(po.name)
		so.items[0].delivery_date = today()
		self.assertEqual(so.items[0].warehouse, "_Test Transfer From - TCP1")
		self.assertTrue(so.items[0].purchase_order)
		self.assertTrue(so.items[0].purchase_order_item)
		so.submit()

		dn = make_delivery_note(so.name)
		dn.items[0].target_warehouse = "_Test Transfer Transit - TCP1"
		self.assertEqual(dn.items[0].warehouse, "_Test Transfer From - TCP1")
		self.assertTrue(dn.items[0].purchase_order)
		self.assertTrue(dn.items[0].purchase_order_item)

		self.assertEqual(po.items[0].name, dn.items[0].purchase_order_item)
		dn.submit()

		pr = make_inter_company_purchase_receipt(dn.name)
		self.assertEqual(pr.items[0].warehouse, "Stores - TCP1")
		self.assertTrue(pr.items[0].purchase_order)
		self.assertTrue(pr.items[0].purchase_order_item)
		self.assertEqual(po.items[0].name, pr.items[0].purchase_order_item)
		pr.submit()

		si = make_sales_invoice(so.name)
		self.assertEqual(si.items[0].warehouse, "_Test Transfer From - TCP1")
		self.assertTrue(si.items[0].purchase_order)
		self.assertTrue(si.items[0].purchase_order_item)
		si.submit()

		pi = make_inter_company_purchase_invoice(si.name)
		self.assertTrue(pi.items[0].purchase_order)
		self.assertTrue(pi.items[0].po_detail)
		pi.submit()
		mr.reload()

		po.load_from_db()
		self.assertEqual(po.status, "Completed")
		self.assertEqual(mr.status, "Received")

	def test_variant_item_po(self):
		po = create_purchase_order(item_code="_Test Variant Item", qty=1, rate=100, do_not_save=1)

		self.assertRaises(frappe.ValidationError, po.save)

	def test_update_items_for_subcontracting_purchase_order(self):
		from erpnext.controllers.tests.test_subcontracting_controller import (
			get_subcontracting_order,
		)

		def update_items(po, qty):
			trans_items = [po.items[0].as_dict().update({"docname": po.items[0].name})]
			trans_items[0]["qty"] = qty
			trans_items[0]["fg_item_qty"] = qty
			trans_items = json.dumps(trans_items, default=str)

			return update_child_qty_rate(
				po.doctype,
				trans_items,
				po.name,
			)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 7",
				"qty": 10,
				"rate": 100,
				"fg_item": "Subcontracted Item SA7",
				"fg_item_qty": 10,
			},
		]
		po = create_purchase_order(
			rm_items=service_items,
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
		)

		update_items(po, qty=20)
		po.reload()

		# Test - 1: Items should be updated as there is no Subcontracting Order against PO
		self.assertEqual(po.items[0].qty, 20)
		self.assertEqual(po.items[0].fg_item_qty, 20)

		sco = get_subcontracting_order(po_name=po.name, warehouse="_Test Warehouse - _TC")

		# Test - 2: ValidationError should be raised as there is Subcontracting Order against PO
		self.assertRaises(frappe.ValidationError, update_items, po=po, qty=30)

		sco.reload()
		sco.cancel()
		po.reload()

		update_items(po, qty=30)
		po.reload()

		# Test - 3: Items should be updated as the Subcontracting Order is cancelled
		self.assertEqual(po.items[0].qty, 30)
		self.assertEqual(po.items[0].fg_item_qty, 30)

	def test_update_items_adds_variant_fg_item_without_bom(self):
		from erpnext.subcontracting.doctype.subcontracting_order.test_subcontracting_order import (
			make_subcontracted_variant,
		)

		variant, _ = make_subcontracted_variant()
		po = create_purchase_order(
			rm_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 7",
					"qty": 10,
					"rate": 100,
					"fg_item": "Subcontracted Item SA7",
					"fg_item_qty": 10,
				},
			],
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
		)
		trans_items = [
			{
				"docname": po.items[0].name,
				"item_code": po.items[0].item_code,
				"qty": 10,
				"rate": 100,
				"fg_item_qty": 10,
			},
			{
				"item_code": "Subcontracted Service Item 7",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 5,
				"rate": 100,
				"fg_item": variant.name,
				"fg_item_qty": 5,
			},
		]

		update_child_qty_rate(po.doctype, json.dumps(trans_items), po.name)

		po.reload()
		self.assertEqual(po.items[1].fg_item, variant.name)

	def test_new_sc_flow(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order

		po = create_po_for_sc_testing()
		sco = make_subcontracting_order(po.name)

		sco.items[0].qty = 5
		sco.items.pop(1)
		sco.items[1].qty = 25
		sco.save()
		sco.submit()

		# Test - 1: Quantity of Service Items should change based on change in Quantity of its corresponding Finished Goods Item
		self.assertEqual(sco.service_items[0].qty, 5)

		# Test - 2: Subcontracted Quantity for the PO Items of each line item should be updated accordingly
		po.reload()
		self.assertEqual(po.items[0].subcontracted_qty, 5)
		self.assertEqual(po.items[1].subcontracted_qty, 0)
		self.assertEqual(po.items[2].subcontracted_qty, 12.5)

		# Test - 3: Amount for both FG Item and its Service Item should be updated correctly based on change in Quantity
		self.assertEqual(sco.items[0].amount, 2000)
		self.assertEqual(sco.service_items[0].amount, 500)

		# Test - 4: Service Items should be removed if its corresponding Finished Good line item is deleted
		self.assertEqual(len(sco.service_items), 2)

		# Test - 5: Service Item quantity calculation should be based upon conversion factor calculated from its corresponding PO Item
		self.assertEqual(sco.service_items[1].qty, 12.5)

		sco = make_subcontracting_order(po.name)

		sco.items[0].qty = 6

		# Test - 6: Saving document should not be allowed if Quantity exceeds available Subcontracting Quantity of any Purchase Order Item
		self.assertRaises(frappe.ValidationError, sco.save)

		sco.items[0].qty = 5
		sco.items.pop()
		sco.items.pop()
		sco.save()
		sco.submit()

		sco = make_subcontracting_order(po.name)

		# Test - 7: Since line item 1 is now fully subcontracted, new SCO should by default only have the remaining 2 line items
		self.assertEqual(len(sco.items), 2)

		sco.items.pop(0)
		sco.save()
		sco.submit()

		# Test - 8: Subcontracted Quantity for each PO Item should be subtracted if SCO gets cancelled
		po.reload()
		self.assertEqual(po.items[2].subcontracted_qty, 25)
		sco.cancel()
		po.reload()
		self.assertEqual(po.items[2].subcontracted_qty, 12.5)

		sco = make_subcontracting_order(po.name)
		sco.save()
		sco.submit()

		# Test - 8: Since this PO is now fully subcontracted, creating a new SCO from it should throw error
		self.assertRaises(frappe.ValidationError, make_subcontracting_order, po.name)

	@ERPNextTestSuite.change_settings("Buying Settings", {"auto_create_subcontracting_order": 1})
	def test_auto_create_subcontracting_order(self):
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 7",
				"qty": 10,
				"rate": 100,
				"fg_item": "Subcontracted Item SA7",
				"fg_item_qty": 10,
			},
		]
		po = create_purchase_order(
			rm_items=service_items,
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
		)

		self.assertTrue(frappe.db.get_value("Subcontracting Order", {"purchase_order": po.name}))

	def test_purchase_order_advance_payment_status(self):
		frappe.flags.is_reverse_depr_entry = False
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry
		from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request

		po = create_purchase_order()
		self.assertEqual(frappe.db.get_value(po.doctype, po.name, "advance_payment_status"), "Not Initiated")

		pr = make_payment_request(
			dt=po.doctype, dn=po.name, submit_doc=True, return_doc=True, payment_request_type="Outward"
		)

		po.reload()
		self.assertEqual(frappe.db.get_value(po.doctype, po.name, "advance_payment_status"), "Initiated")

		pe = get_payment_entry(po.doctype, po.name).save().submit()

		pr.reload()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(frappe.db.get_value(po.doctype, po.name, "advance_payment_status"), "Fully Paid")

		pe.reload()
		pe.cancel()
		self.assertEqual(frappe.db.get_value(po.doctype, po.name, "advance_payment_status"), "Initiated")

		pr.reload()
		pr.cancel()
		self.assertEqual(frappe.db.get_value(po.doctype, po.name, "advance_payment_status"), "Not Initiated")

	def test_po_billed_amount_against_return_entry(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note

		# Create a Purchase Order and Fully Bill it
		po = create_purchase_order()
		pi = make_pi_from_po(po.name)
		pi.insert()
		pi.submit()

		# Debit Note - 50% Qty & enable updating PO billed amount
		pi_return = make_debit_note(pi.name)
		pi_return.items[0].qty = -5
		pi_return.update_billed_amount_in_purchase_order = 1
		pi_return.submit()

		# Check if the billed amount reduced
		po.reload()
		self.assertEqual(po.per_billed, 50)

		pi_return.reload()
		pi_return.cancel()

		# Debit Note - 50% Qty & disable updating PO billed amount
		pi_return = make_debit_note(pi.name)
		pi_return.items[0].qty = -5
		pi_return.update_billed_amount_in_purchase_order = 0
		pi_return.submit()

		# Check if the billed amount stayed the same
		po.reload()
		self.assertEqual(po.per_billed, 100)

	def test_billed_qty_after_debit_note_in_stock_uom(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note
		from erpnext.stock.doctype.purchase_receipt.services.billing_status import (
			get_invoiced_qty_against_po_items,
		)

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 4}])
		po = create_purchase_order(item_code=item.name, qty=2, do_not_save=True)
		po.items[0].update({"uom": "Box", "conversion_factor": 4})
		po.submit()
		pi = make_pi_from_po(po.name)
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.update_billed_amount_in_purchase_order = 1
		debit_note.items[0].update({"uom": item.stock_uom, "conversion_factor": 1, "qty": -2})
		debit_note.submit()

		self.assertEqual(make_pi_from_po(po.name).items[0].qty, 0.5)
		self.assertEqual(get_invoiced_qty_against_po_items([po.items[0].name])[po.items[0].name], 1.5)

	def test_fully_billed_row_with_recurring_conversion_factor_is_not_billed_again(self):
		item = make_item(
			properties={"stock_uom": "Kg"}, uoms=[{"uom": "Box", "conversion_factor": 0.333333333}]
		)
		po = create_purchase_order(item_code=item.name, qty=15, do_not_save=True)
		po.items[0].update({"uom": "Box", "conversion_factor": 0.333333333})
		po.append(
			"items",
			{
				"item_code": make_item().name,
				"qty": 1,
				"rate": 100,
				"warehouse": po.items[0].warehouse,
				"schedule_date": po.items[0].schedule_date,
			},
		)
		po.submit()
		pi = make_pi_from_po(po.name)
		pi.remove(pi.items[1])
		pi.submit()

		self.assertEqual([row.po_detail for row in make_pi_from_po(po.name).items], [po.items[1].name])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_qty_overbilling_after_debit_note_in_stock_uom(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 4}])
		po = create_purchase_order(item_code=item.name, qty=2, do_not_save=True)
		po.items[0].update({"uom": "Box", "conversion_factor": 4})
		po.submit()
		pi = make_pi_from_po(po.name)
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.update_billed_amount_in_purchase_order = 1
		debit_note.items[0].update({"uom": item.stock_uom, "conversion_factor": 1, "qty": -2})
		debit_note.submit()

		pi = make_pi_from_po(po.name)
		pi.items[0].qty = 2
		self.assertRaises(frappe.ValidationError, pi.submit)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"set_landed_cost_based_on_purchase_invoice_rate": 1, "allow_multiple_items": 1}
	)
	def test_qty_billing_split_across_rows_in_another_conversion_factor(self):
		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 6}])
		po = create_purchase_order(item_code=item.name, qty=1, do_not_save=True)
		po.items[0].update({"uom": "Box", "conversion_factor": 6})
		po.submit()

		pi = make_pi_from_po(po.name)
		pi.items[0].update({"qty": 1, "conversion_factor": 1})
		for _ in range(5):
			pi.append("items", pi.items[0].as_dict(no_default_fields=True))
		pi.submit()

		po.reload()
		self.assertEqual(po.per_billed, 100)

	def test_returned_qty_from_invoice_return_ignores_receipts(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note

		po = create_purchase_order(qty=2)
		pr = make_purchase_receipt(po.name)
		pr.items[0].update({"qty": 1, "received_qty": 1})
		pr.submit()

		pi = make_pi_from_po(po.name)
		pi.update_stock = 1
		pi.items[0].update({"qty": 1, "received_qty": 1})
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.submit()

		po.reload()
		self.assertEqual(po.items[0].returned_qty, 1)

	def test_order_neutral_debit_note_stays_out_of_later_billing(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note

		po = create_purchase_order(qty=10, rate=100)
		pi = make_pi_from_po(po.name)
		pi.items[0].qty = 6
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -2
		debit_note.update_billed_amount_in_purchase_order = 0
		debit_note.submit()

		pi = make_pi_from_po(po.name)
		self.assertEqual(pi.items[0].qty, 4)
		pi.submit()

		po.reload()
		self.assertEqual(po.items[0].billed_amt, 1000)
		self.assertEqual(po.per_billed, 100)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_per_billed_by_qty_when_landed_cost_follows_invoice_rate(self):
		po = create_purchase_order(qty=100, rate=50)
		pi = make_pi_from_po(po.name)
		pi.items[0].qty = 25
		pi.items[0].rate = 200
		pi.submit()

		po.reload()
		self.assertEqual(po.per_billed, 25)
		self.assertEqual(po.status, "To Receive and Bill")

		pi.reload()
		pi.cancel()
		po.reload()
		self.assertEqual(po.per_billed, 0)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_over_billing_by_qty_when_landed_cost_follows_invoice_rate(self):
		po = create_purchase_order(qty=100, rate=50)
		for qty in (25, 75):
			pi = make_pi_from_po(po.name)
			pi.items[0].qty = qty
			pi.items[0].rate = 200
			pi.submit()

		po.reload()
		self.assertEqual(po.per_billed, 100)

		extra_invoice = frappe.copy_doc(pi)
		extra_invoice.items[0].qty = 100
		self.assertRaisesRegex(frappe.ValidationError, "Cannot overbill", extra_invoice.submit)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 1,
		},
	)
	def test_qty_over_billing_holds_with_bill_for_rejected(self):
		po = create_purchase_order(qty=100, rate=50)
		pi = make_pi_from_po(po.name)
		pi.submit()

		self.assertRaisesRegex(frappe.ValidationError, "Cannot overbill", frappe.copy_doc(pi).submit)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_non_updating_debit_note_gives_no_order_billing_room(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note

		po = create_purchase_order(qty=100, rate=50)
		pi = make_pi_from_po(po.name)
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -20
		debit_note.update_billed_amount_in_purchase_order = 0
		debit_note.submit()

		extra_invoice = frappe.copy_doc(pi)
		extra_invoice.items[0].qty = 20
		self.assertRaisesRegex(frappe.ValidationError, "Cannot overbill", extra_invoice.submit)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_zero_qty_in_purchase_order": 1})
	def test_receive_zero_qty_purchase_order(self):
		"""
		Test the flow of a Unit Price PO and PR creation against it until completion.
		Flow:
		PO Qty 0 -> Receive +5 -> Receive +5 -> Update PO Qty +10 -> PO is 100% received
		"""
		po = create_purchase_order(qty=0)
		pr = make_purchase_receipt(po.name)

		self.assertEqual(pr.items[0].qty, 0)
		pr.items[0].qty = 5
		pr.submit()

		po.reload()
		self.assertEqual(po.items[0].received_qty, 5)
		self.assertFalse(po.per_received)
		self.assertEqual(po.status, "To Receive and Bill")

		# Update PO Item Qty to 10 after receipt of items
		first_item_of_po = po.items[0]
		trans_item = json.dumps(
			[
				{
					"item_code": first_item_of_po.item_code,
					"rate": first_item_of_po.rate,
					"qty": 10,
					"docname": first_item_of_po.name,
				}
			]
		)
		update_child_qty_rate("Purchase Order", trans_item, po.name)

		# Test: PR can be made against PO as long PO qty is 0 OR PO qty > received qty
		pr2 = make_purchase_receipt(po.name)

		po.reload()
		self.assertEqual(po.items[0].qty, 10)
		self.assertEqual(pr2.items[0].qty, 5)

		pr2.submit()

		# PO should be updated to 100% received
		po.reload()
		self.assertEqual(po.items[0].qty, 10)
		self.assertEqual(po.items[0].received_qty, 10)
		self.assertEqual(po.per_received, 100.0)
		self.assertEqual(po.status, "To Bill")

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_zero_qty_in_purchase_order": 1})
	def test_bill_zero_qty_purchase_order(self):
		po = create_purchase_order(qty=0)

		self.assertEqual(po.grand_total, 0)
		self.assertFalse(po.per_billed)
		self.assertEqual(po.items[0].qty, 0)
		self.assertEqual(po.items[0].rate, 500)

		pi = make_pi_from_po(po.name)
		self.assertEqual(pi.items[0].qty, 0)
		self.assertEqual(pi.items[0].rate, 500)

		pi.items[0].qty = 5
		pi.submit()

		self.assertEqual(pi.grand_total, 2500)

		po.reload()
		self.assertEqual(po.items[0].amount, 0)
		self.assertEqual(po.items[0].billed_amt, 2500)
		# PO still has qty 0, so billed % should be unset
		self.assertFalse(po.per_billed)
		self.assertEqual(po.status, "To Receive and Bill")

	@ERPNextTestSuite.change_settings("Buying Settings", {"maintain_same_rate": 0})
	def test_purchase_invoice_creation_with_partial_qty(self):
		po = create_purchase_order(qty=100, rate=10)

		pi = make_pi_from_po(po.name)
		pi.items[0].qty = 42
		pi.items[0].rate = 7.5
		pi.submit()

		pi = make_pi_from_po(po.name)
		self.assertEqual(pi.items[0].qty, 58)
		self.assertEqual(pi.items[0].rate, 10)
		pi.items[0].qty = 8
		pi.items[0].rate = 5
		pi.submit()

		pi = make_pi_from_po(po.name)
		self.assertEqual(pi.items[0].qty, 50)

	def test_multiple_advances_against_purchase_order_are_allocated_across_partial_purchase_invoices(self):
		frappe.flags.is_reverse_depr_entry = False
		# step - 1: create PO
		po = create_purchase_order(qty=10, rate=10)

		# step - 2: create first partial advance payment
		pe1 = get_payment_entry("Purchase Order", po.name, bank_account="_Test Bank - _TC")
		pe1.reference_no = "1"
		pe1.reference_date = nowdate()
		pe1.paid_amount = 50
		pe1.references[0].allocated_amount = 50
		pe1.save(ignore_permissions=True).submit()

		# check first advance paid against PO
		po.reload()
		self.assertEqual(po.advance_paid, 50)

		# step - 3: create first PI for partial qty and allocate first advance
		pi_1 = make_pi_from_po(po.name)
		pi_1.update_stock = 1
		pi_1.allocate_advances_automatically = 1
		pi_1.items[0].qty = 5
		pi_1.save(ignore_permissions=True).submit()

		# step - 4: create second advance payment for remaining
		pe2 = get_payment_entry("Purchase Order", po.name, bank_account="_Test Bank - _TC")
		pe2.reference_no = "2"
		pe2.reference_date = nowdate()
		pe2.paid_amount = 50
		pe2.references[0].allocated_amount = 50
		pe2.save(ignore_permissions=True).submit()

		# check second advance paid against PO
		po.reload()
		self.assertEqual(po.advance_paid, 100)

		# step - 5: create second PI for remaining qty and allocate second advance
		pi_2 = make_pi_from_po(po.name)
		pi_2.update_stock = 1
		pi_2.allocate_advances_automatically = 1
		pi_2.save(ignore_permissions=True).submit()

		# check PO and PI status
		po.reload()
		pi_1.reload()
		pi_2.reload()
		self.assertEqual(pi_1.status, "Paid")
		self.assertEqual(pi_2.status, "Paid")
		self.assertEqual(po.status, "Completed")

	@ERPNextTestSuite.change_settings("Buying Settings", {"maintain_same_rate": 0})
	def test_purchase_order_over_billing_missing_item(self):
		item1 = make_item(
			"_Test Item for Overbilling",
		).name

		item2 = make_item(
			"_Test Item for Overbilling 2",
		).name

		po = create_purchase_order(qty=10, rate=1000, item_code=item1, do_not_save=1)
		po.append("items", {"item_code": item2, "qty": 5, "rate": 20, "warehouse": "_Test Warehouse - _TC"})
		po.taxes = []
		po.insert()
		po.submit()

		pi1 = make_pi_from_po(po.name)
		pi1.items[0].qty = 8
		pi1.items[0].rate = 1250
		pi1.remove(pi1.items[1])
		pi1.insert()
		pi1.submit()

		self.assertEqual(pi1.grand_total, 10000.0)
		self.assertEqual(len(pi1.items), 1)

		pi2 = make_pi_from_po(po.name)
		self.assertEqual(len(pi2.items), 2)

	def test_get_item_details_propagates_drop_ship_flag_to_po(self):
		"""`get_item_details` should propagate the Item master's
		`delivered_by_supplier` flag to Purchase Orders, not only to Sales
		Orders/Invoices, so that POs can be created as drop-ship directly
		(via the standard item lookup the form uses) without going through
		the Sales Order → Purchase Order mapping pipeline.
		"""
		item = make_item("_Test Drop Ship From Master", {"is_stock_item": 1, "delivered_by_supplier": 1})

		details = get_purchase_order_item_details(item.item_code)
		self.assertEqual(details.get("delivered_by_supplier"), 1)

	def test_drop_ship_po_allows_non_company_shipping_address_without_so(self):
		"""A PO with a drop-ship item should save with a non-company shipping
		address even when there is no linked Sales Order.
		Regression test for https://github.com/frappe/erpnext/issues/51629.
		"""
		from erpnext.crm.doctype.prospect.test_prospect import make_address

		item = make_item("_Test Drop Ship Direct PO", {"is_stock_item": 1, "delivered_by_supplier": 1})

		customer_shipping = make_address(
			address_title="Drop Ship Direct PO", address_type="Shipping", address_line1="1"
		)
		customer_shipping.append("links", {"link_doctype": "Customer", "link_name": "_Test Customer"})
		customer_shipping.save()

		po = create_purchase_order(item=item.item_code, qty=1, do_not_save=True)
		# In the UI, `get_item_details` propagates the master flag to the row when
		# the item is added; here we simulate that step explicitly.
		po.items[0].delivered_by_supplier = 1
		po.items[0].warehouse = ""
		po.shipping_address = customer_shipping.name
		po.save()

		self.assertEqual(po.items[0].delivered_by_supplier, 1)
		self.assertFalse(po.items[0].warehouse)
		self.assertEqual(po.shipping_address, customer_shipping.name)

	def test_drop_ship_flag_overridable_per_po_line(self):
		"""The drop-ship default from the Item master should be overridable
		on individual PO lines (e.g. ordering a normally drop-shipped item
		into the own warehouse for samples or stock).
		"""
		item = make_item("_Test Drop Ship Override", {"is_stock_item": 1, "delivered_by_supplier": 1})

		po = create_purchase_order(item=item.item_code, qty=1, do_not_save=True)
		po.items[0].delivered_by_supplier = 0
		po.save()

		self.assertEqual(po.items[0].delivered_by_supplier, 0)
		self.assertEqual(po.items[0].warehouse, "_Test Warehouse - _TC")

	def test_remove_unlinked_item_from_mixed_po_does_not_crash(self):
		"""In a PO that mixes SO-linked and freely-added items, removing an
		item that has no `sales_order_item` via Update Items must not crash
		on the missing reference.
		"""
		po = create_purchase_order(do_not_submit=True)
		# Force the SO codepath without needing a real linked Sales Order:
		po.items[0].sales_order = "DUMMY-SO"

		po.update_ordered_qty_in_so_for_removed_items([frappe._dict({"sales_order_item": None, "qty": 1})])

	def test_cancelling_drop_ship_po_resets_sales_order_delivery(self):
		from erpnext.selling.doctype.sales_order.mapper import make_purchase_order as make_po_from_so
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item = make_item("_Test Drop Ship Cancel Item", {"is_stock_item": 1, "delivered_by_supplier": 1})
		so_item = {
			"item_code": item.name,
			"warehouse": "",
			"qty": 2,
			"rate": 400,
			"delivered_by_supplier": 1,
			"supplier": "_Test Supplier",
		}
		so = make_sales_order(item_list=[so_item])
		po = make_po_from_so(so.name, selected_items=[so_item])[0]
		po.submit()
		po.update_dropship_received_qty([{"name": po.items[0].name, "qty_change": 2}])
		self.assertEqual(frappe.db.get_value("Sales Order", so.name, "per_delivered"), 100)

		po.reload()
		po.cancel()

		self.assertEqual(frappe.db.get_value("Sales Order", so.name, "per_delivered"), 0)
		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "delivered_qty"), 0)

	def test_drop_ship_delivery_blocked_for_closed_row(self):
		from erpnext.controllers.item_close import update_closed_status
		from erpnext.selling.doctype.sales_order.mapper import make_purchase_order as make_po_from_so
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item = make_item("_Test Drop Ship Closed Row Item", {"is_stock_item": 1, "delivered_by_supplier": 1})
		so_item = {
			"item_code": item.name,
			"warehouse": "",
			"qty": 2,
			"rate": 400,
			"delivered_by_supplier": 1,
			"supplier": "_Test Supplier",
		}
		so = make_sales_order(item_list=[so_item])
		po = make_po_from_so(so.name, selected_items=[so_item])[0]
		po.submit()
		update_closed_status("Purchase Order", po.name, [po.items[0].name], 1)

		po.reload()
		self.assertRaises(
			frappe.ValidationError,
			po.update_dropship_received_qty,
			[{"name": po.items[0].name, "qty_change": 2}],
		)

	def test_cancelling_subcontracted_po_keeps_material_request_ordered_qty_in_fg(self):
		from erpnext.stock.doctype.material_request.test_material_request import make_material_request

		material_request = make_material_request(
			item_code="Subcontracted Item SA1", qty=10, material_request_type="Subcontracting"
		)

		def make_subcontracted_po():
			po = create_purchase_order(
				rm_items=[
					{
						"warehouse": "_Test Warehouse - _TC",
						"item_code": "Subcontracted Service Item 1",
						"qty": 20,
						"rate": 100,
						"fg_item": "Subcontracted Item SA1",
						"fg_item_qty": 5,
					}
				],
				is_subcontracted=1,
				supplier_warehouse="_Test Warehouse 1 - _TC",
				do_not_save=True,
			)
			po.items[0].material_request = material_request.name
			po.items[0].material_request_item = material_request.items[0].name
			po.insert()
			po.submit()
			return po

		make_subcontracted_po()
		frappe.get_doc("Purchase Order", make_subcontracted_po().name).cancel()

		self.assertEqual(
			frappe.db.get_value("Material Request Item", material_request.items[0].name, "ordered_qty"), 5
		)

	def test_material_request_ordered_qty_adds_up_each_subcontracted_purchase_order_row(self):
		from erpnext.stock.doctype.material_request.test_material_request import make_material_request

		material_request = make_material_request(
			item_code="Subcontracted Item SA1", qty=20, material_request_type="Subcontracting"
		)
		regular_po = create_purchase_order(item_code="Subcontracted Item SA1", qty=5, do_not_save=True)
		subcontracted_po = create_purchase_order(
			rm_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 20,
					"rate": 100,
					"fg_item": "Subcontracted Item SA1",
					"fg_item_qty": 10,
				}
			],
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
			do_not_save=True,
		)
		for po in (regular_po, subcontracted_po):
			po.items[0].material_request = material_request.name
			po.items[0].material_request_item = material_request.items[0].name
			po.insert()
			po.submit()

		def ordered_qty():
			return frappe.db.get_value("Material Request Item", material_request.items[0].name, "ordered_qty")

		self.assertEqual(ordered_qty(), 15)

		subcontracted_po.cancel()
		self.assertEqual(ordered_qty(), 5)

	def test_internal_sales_order_links_back_to_purchase_order(self):
		po = make_internal_purchase_order()

		so = make_inter_company_sales_order(po.name)
		so.items[0].delivery_date = today()
		so.submit()

		self.assertEqual(
			frappe.db.get_value("Purchase Order", po.name, "inter_company_order_reference"), so.name
		)

	def test_row_linked_by_internal_sales_order_cannot_be_deleted(self):
		po = make_internal_purchase_order(do_not_submit=True)
		po.append("items", {**po.items[0].as_dict(), "name": None, "idx": None})
		po.submit()

		so = make_inter_company_sales_order(po.name)
		so.items = [row for row in so.items if row.purchase_order_item == po.items[0].name]
		so.items[0].delivery_date = today()
		so.submit()

		kept_row = po.items[1]
		trans_item = json.dumps(
			[
				{
					"docname": kept_row.name,
					"item_code": kept_row.item_code,
					"qty": kept_row.qty,
					"rate": kept_row.rate,
				}
			]
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"already ordered on Sales Order",
			update_child_qty_rate,
			"Purchase Order",
			trans_item,
			po.name,
		)

	def test_internal_sales_order_drops_buying_only_terms(self):
		frappe.get_doc(
			doctype="Terms and Conditions", title="_Test Buy Only Terms", buying=1, selling=0, terms="FOB"
		).insert()
		po = make_internal_purchase_order(do_not_submit=True)
		po.tc_name = "_Test Buy Only Terms"
		po.submit()

		so = make_inter_company_sales_order(po.name)
		so.items[0].delivery_date = today()
		so.insert()

		self.assertFalse(so.tc_name)
		self.assertFalse(so.terms)

	def test_internal_sales_order_maps_only_open_unordered_rows_of_submitted_po(self):
		draft_po = make_internal_purchase_order(do_not_submit=True)
		self.assertRaises(frappe.ValidationError, make_inter_company_sales_order, draft_po.name)

		closed_po = make_internal_purchase_order()
		closed_po.items[0].db_set("closed", 1)
		self.assertRaises(frappe.ValidationError, make_inter_company_sales_order, closed_po.name)

		po = make_internal_purchase_order()
		so = make_inter_company_sales_order(po.name)
		so.items[0].delivery_date = today()
		so.submit()
		self.assertRaisesRegex(
			frappe.ValidationError, "fully ordered", make_inter_company_sales_order, po.name
		)

	def test_second_partial_internal_order_links_to_its_own_source(self):
		from erpnext.selling.doctype.sales_order.mapper import make_inter_company_purchase_order
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		po = make_internal_purchase_order()
		so = make_sales_order(
			company=po.company,
			customer="_Test Internal Customer 2",
			warehouse="_Test Transfer From - TCP1",
			selling_price_list=po.buying_price_list,
			qty=2,
			rate=1,
		)

		for source, make_order in (
			(po, make_inter_company_sales_order),
			(so, make_inter_company_purchase_order),
		):
			for _ in range(2):
				order = make_order(source.name)
				order.items[0].qty = 1
				order.items[0].delivery_date = order.items[0].schedule_date = today()
				order.submit()
				self.assertEqual(order.inter_company_order_reference, source.name)

	def test_cancelling_one_partial_internal_order_keeps_source_linked_to_the_other(self):
		from erpnext.selling.doctype.sales_order.mapper import make_inter_company_purchase_order
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		po = make_internal_purchase_order()
		so = make_sales_order(
			company=po.company,
			customer="_Test Internal Customer 2",
			warehouse="_Test Transfer From - TCP1",
			selling_price_list=po.buying_price_list,
			qty=2,
			rate=1,
		)

		for source, make_order in (
			(po, make_inter_company_sales_order),
			(so, make_inter_company_purchase_order),
		):
			orders = []
			for _ in range(2):
				order = make_order(source.name)
				order.items[0].qty = 1
				order.items[0].delivery_date = order.items[0].schedule_date = today()
				order.submit()
				orders.append(order)

			orders[0].cancel()
			self.assertEqual(source.get_db_value("inter_company_order_reference"), orders[1].name)

			order = make_order(source.name)
			order.items[0].delivery_date = order.items[0].schedule_date = today()
			order.submit()
			order.cancel()
			self.assertEqual(source.get_db_value("inter_company_order_reference"), orders[1].name)

			orders[1].cancel()
			self.assertFalse(source.get_db_value("inter_company_order_reference"))

	def test_no_internal_sales_order_from_purchase_order_made_from_one(self):
		from erpnext.selling.doctype.sales_order.mapper import make_inter_company_purchase_order
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		so = make_sales_order(
			company="_Test Company with perpetual inventory",
			customer="_Test Internal Customer 2",
			warehouse="_Test Transfer From - TCP1",
			qty=2,
			rate=1,
		)
		po = make_inter_company_purchase_order(so.name)
		po.items[0].schedule_date = today()
		po.submit()

		self.assertRaisesRegex(
			frappe.ValidationError, "was created from", make_inter_company_sales_order, po.name
		)

	def test_no_internal_purchase_order_from_sales_order_made_from_drop_ship_po(self):
		from erpnext.selling.doctype.sales_order.mapper import make_inter_company_purchase_order
		from erpnext.selling.doctype.sales_order.mapper import make_purchase_order as make_po_from_so
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		customer_so = make_sales_order(
			company="_Test Company with perpetual inventory", warehouse="Stores - TCP1", qty=2, rate=1
		)
		po = make_po_from_so(
			customer_so.name,
			selected_items=[{"name": customer_so.items[0].name, "supplier": "_Test Internal Supplier 2"}],
		)[0]
		po.items[0].from_warehouse = "_Test Transfer From - TCP1"
		po.submit()

		so = make_inter_company_sales_order(po.name)
		so.items[0].delivery_date = today()
		so.submit()

		self.assertRaisesRegex(
			frappe.ValidationError, "was created from", make_inter_company_purchase_order, so.name
		)

	def test_repeat_internal_order_converts_ordered_qty_to_source_uom(self):
		from erpnext.selling.doctype.sales_order.mapper import make_inter_company_purchase_order
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		po = make_internal_purchase_order(do_not_submit=True)
		po.items[0].qty = 20
		po.submit()
		so = make_sales_order(
			company=po.company,
			customer="_Test Internal Customer 2",
			warehouse="_Test Transfer From - TCP1",
			selling_price_list=po.buying_price_list,
			qty=20,
			rate=1,
		)

		for source, make_order in (
			(po, make_inter_company_sales_order),
			(so, make_inter_company_purchase_order),
		):
			order = make_order(source.name)
			order.items[0].update({"qty": 1, "uom": "_Test UOM 1", "conversion_factor": 10})
			order.items[0].delivery_date = order.items[0].schedule_date = today()
			order.submit()

			order = make_order(source.name)
			self.assertEqual(order.items[0].qty, 10)
			order.items[0].delivery_date = order.items[0].schedule_date = today()
			order.submit()

			self.assertRaisesRegex(frappe.ValidationError, "fully ordered", make_order, source.name)

	def test_received_items_reads_only_the_order_link_column(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.accounts.doctype.sales_invoice.mapper import get_received_items

		po = make_internal_purchase_order()
		so = make_inter_company_sales_order(po.name)
		so.items[0].delivery_date = today()
		so.submit()

		with self.set_user(create_user("received_items_buyer@example.com", "Purchase User").name):
			self.assertEqual(
				get_received_items(po.name, "Sales Order", "purchase_order_item"), {po.items[0].name: 2}
			)
			self.assertRaises(
				frappe.PermissionError, get_received_items, po.name, "Sales Order", "gross_profit"
			)

	def test_update_status_accepts_only_hold_close_and_reopen_on_submitted_po(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import update_status

		po = create_purchase_order()
		self.assertRaises(frappe.ValidationError, update_status, "Delivered", po.name)
		self.assertRaises(
			frappe.ValidationError, update_status, "Closed", create_purchase_order(do_not_submit=True).name
		)

		update_status("On Hold", po.name)
		self.assertEqual(frappe.db.get_value("Purchase Order", po.name, "status"), "On Hold")

	def test_subcontracting_order_takes_warehouse_from_its_own_po_row(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order

		po = create_subcontracted_po()
		sco = make_subcontracting_order(po.name)
		sco.items.pop(1)
		sco.save()
		sco.submit()

		sco = make_subcontracting_order(po.name)
		self.assertEqual(
			[(row.item_code, row.warehouse) for row in sco.items],
			[("Subcontracted Item SA2", "_Test Warehouse 2 - _TC")],
		)

	def test_subcontracting_order_skips_closed_rows_and_closed_pos(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order
		from erpnext.buying.doctype.purchase_order.purchase_order import update_status

		po = create_subcontracted_po()
		po.items[1].db_set("closed", 1)

		sco = make_subcontracting_order(po.name)
		self.assertEqual([row.item_code for row in sco.items], ["Subcontracted Item SA1"])

		update_status("Closed", po.name)
		self.assertRaises(frappe.ValidationError, sco.save)

	def test_subcontracting_order_qty_is_limited_in_po_uom(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order

		service_item = frappe.get_doc("Item", "Subcontracted Service Item 1")
		service_item.append("uoms", {"uom": "Box", "conversion_factor": 12})
		service_item.save()

		po = create_subcontracted_po(
			[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 10,
					"uom": "Box",
					"conversion_factor": 12,
					"rate": 100,
					"fg_item": "Subcontracted Item SA1",
					"fg_item_qty": 10,
				}
			]
		)
		sco = make_subcontracting_order(po.name)
		sco.items[0].qty = 100

		self.assertRaises(frappe.ValidationError, sco.save)

	def test_drop_ship_delivered_qty_is_converted_to_sales_order_uom(self):
		from erpnext.selling.doctype.sales_order.mapper import make_purchase_order as make_po_from_so
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item = make_item(
			"_Test Drop Ship Box Item",
			{"is_stock_item": 1, "delivered_by_supplier": 1},
			uoms=[{"uom": "Box", "conversion_factor": 12}],
		)
		so_item = {
			"item_code": item.name,
			"warehouse": "",
			"qty": 2,
			"uom": "Box",
			"conversion_factor": 12,
			"rate": 1200,
			"delivered_by_supplier": 1,
			"supplier": "_Test Supplier",
		}
		so = make_sales_order(item_list=[so_item])
		po = make_po_from_so(so.name, selected_items=[so_item])[0]
		po.items[0].uom = item.stock_uom
		po.items[0].conversion_factor = 1
		po.items[0].qty = 24
		po.submit()
		po.update_dropship_received_qty([{"name": po.items[0].name, "qty_change": 12}])

		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "delivered_qty"), 1)
		self.assertEqual(frappe.db.get_value("Sales Order", so.name, "per_delivered"), 50)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"allow_zero_qty_in_purchase_order": 1, "maintain_same_rate": 0}
	)
	def test_purchase_invoice_mapper_skips_billed_qty(self):
		unit_price_po = create_purchase_order(qty=0)
		pi = make_pi_from_po(unit_price_po.name)
		pi.items[0].qty = 5
		pi.submit()
		self.assertEqual(make_pi_from_po(unit_price_po.name).items[0].qty, 0)

		po = create_purchase_order(qty=10, rate=100)
		pi = make_pi_from_po(po.name)
		pi.items[0].rate = 90
		pi.submit()
		self.assertEqual([row.qty for row in make_pi_from_po(po.name).items], [0])

	@ERPNextTestSuite.change_settings("Buying Settings", {"maintain_same_rate": 0})
	def test_full_qty_billed_below_amount_is_mapped_with_zero_qty(self):
		po = create_purchase_order(qty=1, rate=1000)
		pi = make_pi_from_po(po.name)
		pi.items[0].rate = 400
		pi.submit()

		pi = make_pi_from_po(po.name)
		self.assertEqual([row.qty for row in pi.items], [0])
		self.assertEqual(len(make_pi_from_po(po.name, target_doc=pi).items), 1)

		pi.items[0].qty = 1
		pi.items[0].rate = 600
		pi.submit()

		po.reload()
		self.assertEqual(po.per_billed, 100)
		self.assertFalse(make_pi_from_po(po.name).items)

	def test_update_items_refused_on_closed_and_on_hold_po(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import update_status

		for status in ("Closed", "On Hold"):
			po = create_purchase_order(qty=10)
			update_status(status, po.name)
			trans_items = json.dumps(
				[{"item_code": po.items[0].item_code, "rate": 120, "qty": 25, "docname": po.items[0].name}]
			)

			self.assertRaises(
				frappe.ValidationError, update_child_qty_rate, "Purchase Order", trans_items, po.name
			)

	def test_return_receipt_submitted_as_built_updates_po_returned_qty(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		po = create_purchase_order(qty=10)
		pr = make_pr_against_po(po.name, 10)
		purchase_return = make_return_doc("Purchase Receipt", pr.name)
		purchase_return.items[0].qty = purchase_return.items[0].received_qty = -3
		purchase_return.insert()
		purchase_return.submit()

		self.assertEqual(frappe.db.get_value("Purchase Order Item", po.items[0].name, "returned_qty"), 3)

	def test_supplier_from_first_item_default_found(self):
		item_group = frappe.get_doc(
			{
				"doctype": "Item Group",
				"item_group_name": "_Test Default Supplier Group",
				"parent_item_group": "All Item Groups",
				"item_group_defaults": [{"company": "_Test Company", "default_supplier": "_Test Supplier 1"}],
			}
		).insert()
		item_with_default = make_item(
			"_Test Item With Default Supplier",
			{"item_defaults": [{"company": "_Test Company", "default_supplier": "_Test Supplier"}]},
		)
		item_from_group = make_item(
			"_Test Item With Group Default Supplier",
			{"item_group": item_group.name, "item_defaults": [{"company": "_Test Company"}]},
		)

		po = frappe.new_doc("Purchase Order")
		po.company = "_Test Company"
		po.append("items", {"item_code": item_with_default.name})
		po.append("items", {"item_code": item_from_group.name})
		po.set_supplier_from_item_default()

		self.assertEqual(po.supplier, "_Test Supplier")

	def test_deleting_rows_with_update_items_refreshes_their_other_bins(self):
		"""Deleting a row refreshes the requested qty of its Material Request's warehouse and the
		reserved qty of a bundle row's components."""
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.material_request.test_material_request import make_material_request

		def bin_qty(item_code, warehouse, field):
			return frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, field)

		def keep_only_second_row(doc):
			row = doc.items[1]
			trans_item = [
				{
					"docname": row.name,
					"item_code": row.item_code,
					"qty": row.qty,
					"rate": row.rate,
					"conversion_factor": row.conversion_factor,
				}
			]
			update_child_qty_rate(doc.doctype, json.dumps(trans_item), doc.name)

		item_code, other_item = (make_item(properties={"is_stock_item": 1}).name for _ in range(2))
		mr = make_material_request(item_code=item_code, qty=10, warehouse="_Test Warehouse 1 - _TC")
		po = make_purchase_order(mr.name)
		po.supplier = "_Test Supplier"
		po.items[0].warehouse = "_Test Warehouse - _TC"
		po.append(
			"items",
			dict(
				po.items[0].as_dict(),
				name=None,
				item_code=other_item,
				material_request=None,
				material_request_item=None,
			),
		)
		po.submit()
		keep_only_second_row(po)
		self.assertEqual(bin_qty(item_code, "_Test Warehouse 1 - _TC", "indented_qty"), 10)

		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [item_code], 2)
		so = make_sales_order(item_code=bundle, qty=5, do_not_submit=True)
		so.append("items", dict(so.items[0].as_dict(), name=None, item_code=other_item))
		so.submit()
		keep_only_second_row(so)
		self.assertEqual(bin_qty(item_code, "_Test Warehouse - _TC", "reserved_qty"), 0)


def create_po_for_sc_testing():
	service_items = [
		{
			"warehouse": "_Test Warehouse - _TC",
			"item_code": "Subcontracted Service Item 1",
			"qty": 10,
			"rate": 100,
			"fg_item": "Subcontracted Item SA1",
			"fg_item_qty": 10,
		},
		{
			"warehouse": "_Test Warehouse - _TC",
			"item_code": "Subcontracted Service Item 2",
			"qty": 20,
			"rate": 25,
			"fg_item": "Subcontracted Item SA2",
			"fg_item_qty": 15,
		},
		{
			"warehouse": "_Test Warehouse - _TC",
			"item_code": "Subcontracted Service Item 3",
			"qty": 25,
			"rate": 10,
			"fg_item": "Subcontracted Item SA3",
			"fg_item_qty": 50,
		},
	]

	return create_purchase_order(
		rm_items=service_items,
		is_subcontracted=1,
		supplier_warehouse="_Test Warehouse 1 - _TC",
	)


def create_subcontracted_po(rm_items=None, **args):
	return create_purchase_order(
		rm_items=rm_items
		or [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 100,
				"fg_item": "Subcontracted Item SA1",
				"fg_item_qty": 10,
			},
			{
				"warehouse": "_Test Warehouse 2 - _TC",
				"item_code": "Subcontracted Service Item 2",
				"qty": 20,
				"rate": 25,
				"fg_item": "Subcontracted Item SA2",
				"fg_item_qty": 15,
			},
		],
		is_subcontracted=1,
		supplier_warehouse="_Test Warehouse 1 - _TC",
		**args,
	)


def prepare_data_for_internal_transfer():
	from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

	company = "_Test Company with perpetual inventory"

	make_purchase_receipt(company=company, warehouse="_Test Transfer From - TCP1", qty=2, rate=100)


def make_internal_purchase_order(**args):
	prepare_data_for_internal_transfer()
	return create_purchase_order(
		company="_Test Company with perpetual inventory",
		supplier="_Test Internal Supplier 2",
		warehouse="Stores - TCP1",
		from_warehouse="_Test Transfer From - TCP1",
		qty=2,
		rate=1,
		**args,
	)


def make_pr_against_po(po, received_qty=0):
	pr = make_purchase_receipt(po)
	pr.get("items")[0].qty = received_qty or 5
	pr.insert()
	pr.submit()
	return pr


def get_same_items():
	return [
		{
			"item_code": "_Test FG Item",
			"warehouse": "_Test Warehouse - _TC",
			"qty": 1,
			"rate": 500,
			"schedule_date": add_days(nowdate(), 1),
		},
		{
			"item_code": "_Test FG Item",
			"warehouse": "_Test Warehouse - _TC",
			"qty": 4,
			"rate": 500,
			"schedule_date": add_days(nowdate(), 1),
		},
	]


def get_purchase_order_item_details(item_code):
	from erpnext.stock.get_item_details import get_item_details

	ctx = frappe._dict(
		{
			"item_code": item_code,
			"doctype": "Purchase Order",
			"company": "_Test Company",
			"supplier": "_Test Supplier",
			"transaction_date": nowdate(),
			"currency": "INR",
			"conversion_rate": 1.0,
			"buying_price_list": "Standard Buying",
			"price_list_currency": "INR",
			"plc_conversion_rate": 1.0,
			"qty": 1,
		}
	)
	return get_item_details(ctx, frappe.new_doc("Purchase Order"))


def make_fully_discounted_purchase_order(item_code):
	po = create_purchase_order(item_code=item_code, do_not_save=True)
	po.items[0].update({"price_list_rate": 39, "discount_amount": 39, "rate": 0})
	po.submit()


def create_purchase_order(**args):
	po = frappe.new_doc("Purchase Order")
	args = frappe._dict(args)
	if args.transaction_date:
		po.transaction_date = args.transaction_date

	po.schedule_date = add_days(nowdate(), 1)
	po.company = args.company or "_Test Company"
	po.supplier = args.supplier or "_Test Supplier"
	po.is_subcontracted = args.is_subcontracted or 0
	po.currency = args.currency or frappe.get_cached_value("Company", po.company, "default_currency")
	po.conversion_factor = args.conversion_factor or 1
	po.supplier_warehouse = args.supplier_warehouse or None

	if args.rm_items:
		for row in args.rm_items:
			po.append("items", row)
	else:
		po.append(
			"items",
			{
				"item_code": args.item or args.item_code or "_Test Item",
				"warehouse": args.warehouse or "_Test Warehouse - _TC",
				"from_warehouse": args.from_warehouse,
				"qty": args.qty if args.qty is not None else 10,
				"rate": args.rate or 500,
				"schedule_date": add_days(nowdate(), 1),
				"include_exploded_items": args.get("include_exploded_items", 1),
				"against_blanket_order": args.against_blanket_order,
				"against_blanket": args.against_blanket,
				"material_request": args.material_request,
				"material_request_item": args.material_request_item,
			},
		)

	if not args.do_not_save:
		po.set_missing_values()
		po.insert()
		if not args.do_not_submit:
			po.submit()

	return po


def create_pr_against_po(po, received_qty=4):
	pr = make_purchase_receipt(po)
	pr.get("items")[0].qty = received_qty
	pr.insert()
	pr.submit()
	return pr


def get_ordered_qty(item_code="_Test Item", warehouse="_Test Warehouse - _TC"):
	return flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "ordered_qty"))


def get_requested_qty(item_code="_Test Item", warehouse="_Test Warehouse - _TC"):
	return flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "indented_qty"))


def make_sales_order_for_fractional_box():
	"""Sales Order for 3 of a 2/3 Kg Box UOM that allows fractions, so orders can map the rest of it."""
	from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

	if not frappe.db.exists("UOM", "_Test Fractional Box"):
		frappe.get_doc({"doctype": "UOM", "uom_name": "_Test Fractional Box"}).insert()
	item = make_item_with_fractional_box("_Test Fractional Box")
	return make_sales_order(item_code=item, qty=3, uom="_Test Fractional Box")


def make_po_for_sales_order_row(sales_order_row):
	from erpnext.selling.doctype.sales_order.mapper import make_purchase_order as make_po_from_so

	selected_items = [{"name": sales_order_row.name, "supplier": "_Test Supplier"}]
	return make_po_from_so(sales_order_row.parent, selected_items=selected_items)[0]


def receive_material_request_in_parts():
	"""Material Request for 3 fractional Boxes, ordered at once and received one Box at a time."""
	item = make_item_with_fractional_box()
	mr = make_material_request(item_code=item, qty=3, uom="Box", conversion_factor=0.666666667)
	po = make_purchase_order(mr.name)
	po.supplier = "_Test Supplier"
	po.submit()

	for _ in range(3):
		pr = make_purchase_receipt(po.name)
		pr.items[0].qty = pr.items[0].received_qty = 1
		pr.submit()

	mr.reload()
	return mr


def make_purchase_order_for_weighed_item():
	item = make_item(
		properties={
			"is_stock_item": 1,
			"stock_uom": "Nos",
			"uoms": [{"uom": "Kg", "conversion_factor": 0.050505051}],
		}
	).name
	po = create_purchase_order(item_code=item, qty=178.2, rate=200, do_not_save=True)
	po.items[0].uom = "Kg"
	po.items[0].conversion_factor = 0.050505051
	po.insert()
	return po.submit()


def receive_weighed_item(po, qty, conversion_factor):
	receipt = make_purchase_receipt(po.name)
	receipt.items[0].update({"qty": qty, "received_qty": qty, "conversion_factor": conversion_factor})
	return receipt.insert().submit()


def update_qty_and_conversion_factor(po, qty, conversion_factor):
	row = po.items[0]
	trans_item = {
		"docname": row.name,
		"item_code": row.item_code,
		"uom": row.uom,
		"qty": qty,
		"rate": row.rate,
		"conversion_factor": conversion_factor,
	}
	update_child_qty_rate("Purchase Order", json.dumps([trans_item]), po.name)
	po.reload()


def make_item_with_fractional_box(uom="Box"):
	"""Stock item in Kg whose ``uom`` is 2/3 Kg, so the stock qty of ordered ``uom`` is rounded."""
	return make_item(
		properties={
			"is_stock_item": 1,
			"stock_uom": "Kg",
			"uoms": [{"uom": uom, "conversion_factor": 0.666666667}],
		}
	).name
