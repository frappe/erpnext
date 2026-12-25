# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from unittest.mock import patch

import frappe
from frappe.utils import add_days, cint, cstr, flt, get_datetime, getdate, nowtime, today
from pypika import functions as fn

import erpnext
import erpnext.controllers
import erpnext.controllers.status_updater
from erpnext.accounts.default_accounts import (
	ASSET_RECEIVED_BUT_NOT_BILLED,
	EXCHANGE_GAIN_LOSS,
	INVENTORY,
	PROVISIONAL,
	STOCK_ADJUSTMENT,
	STOCK_RECEIVED_BUT_NOT_BILLED,
	get_default_account,
	set_default_account,
)
from erpnext.accounts.doctype.account.test_account import get_inventory_account
from erpnext.buying.doctype.supplier.test_supplier import create_supplier
from erpnext.controllers.accounts_controller import InvalidQtyError
from erpnext.controllers.buying_controller import QtyMismatchError
from erpnext.controllers.sales_and_purchase_return import StockOverReturnError
from erpnext.stock import get_warehouse_account_map
from erpnext.stock.doctype.item.test_item import create_item, make_item, make_uom_conversion_factor
from erpnext.stock.doctype.material_request.mapper import make_purchase_order
from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
	SerialNoDuplicateError,
	SerialNoExistsInFutureTransactionError,
)
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
	get_serial_numbers_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse, get_warehouse
from erpnext.stock.get_item_details import get_conversion_factor
from erpnext.tests.assertions import assert_raises_with_savepoint
from erpnext.tests.utils import ERPNextTestSuite, get_query_texts


class TestPurchaseReceipt(ERPNextTestSuite):
	def setUp(self):
		# Database rollback does not reset the perpetual-inventory cache.
		self.addCleanup(setattr, frappe.local, "enable_perpetual_inventory", {})
		frappe.local.future_sle = {}
		self.load_test_records("Purchase Receipt")

	def test_bin_lock_includes_parent_warehouses(self):
		receipt = frappe.get_doc(
			{
				"doctype": "Purchase Receipt",
				"set_warehouse": "_Test Warehouse - _TC",
				"supplier_warehouse": "_Test Warehouse 1 - _TC",
				"items": [{"item_code": "_Test Item"}],
				"supplied_items": [{"rm_item_code": "_Test Item Home Desktop 100"}],
			}
		)

		self.assertEqual(
			receipt.get_item_warehouses(),
			{
				(item_code, warehouse)
				for item_code in ("_Test Item", "_Test Item Home Desktop 100")
				for warehouse in ("_Test Warehouse - _TC", "_Test Warehouse 1 - _TC")
			},
		)

	def test_purchase_receipt_skips_validation(self):
		"""
		Test that validation is skipped when over delivery receipt allowance is reduced after PO submission
		and PR can be submitted with higher qty than MR.
		"""
		item = create_item("Test item for validation")
		mr = frappe.new_doc("Material Request")
		mr.material_request_type = "Purchase"
		mr.company = "_Test Company"
		mr.price_list = "_Test Price List"
		mr.append(
			"items",
			{
				"item_code": item.name,
				"item_name": item.item_name,
				"item_group": item.item_group,
				"schedule_date": add_days(today(), 1),
				"qty": 100,
				"uom": item.stock_uom,
			},
		)
		mr.insert()
		mr.submit()
		frappe.db.set_single_value("Buying Settings", "over_order_allowance", 200)
		po = make_purchase_order(mr.name)
		po.supplier = "_Test Supplier"
		po.items[0].qty = 300
		po.save()
		po.submit()
		frappe.db.set_single_value("Buying Settings", "over_order_allowance", 0)
		pr = make_purchase_receipt(qty=300, item_code=item.name, do_not_save=True)
		pr.save()
		pr.submit()

	def test_purchase_receipt_qty(self):
		pr = make_purchase_receipt(qty=0, rejected_qty=0, do_not_save=True)
		with self.assertRaises(InvalidQtyError):
			pr.save()

		# No error with qty=1
		pr.items[0].qty = 1
		pr.save()
		self.assertEqual(pr.items[0].qty, 1)

		# No error with rejected_qty=1
		pr.items[0].rejected_warehouse = "_Test Rejected Warehouse - _TC"
		pr.items[0].rejected_qty = 1
		pr.items[0].qty = 0
		pr.save()
		self.assertEqual(pr.items[0].rejected_qty, 1)

	def test_purchase_receipt_received_qty(self):
		"""
		1. Test if received qty is validated against accepted + rejected
		2. Test if received qty is auto set on save
		"""
		pr = make_purchase_receipt(
			qty=1, rejected_qty=1, received_qty=3, item_code="_Test Item Home Desktop 200", do_not_save=True
		)
		self.assertRaises(QtyMismatchError, pr.save)

		pr.items[0].received_qty = 0
		pr.save()
		self.assertEqual(pr.items[0].received_qty, 2)

		# teardown
		pr.delete()

	def test_reverse_purchase_receipt_sle(self):
		pr = make_purchase_receipt(qty=0.5, item_code="_Test Item Home Desktop 200")

		sl_entry = frappe.db.get_all(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			["actual_qty"],
		)

		self.assertEqual(len(sl_entry), 1)
		self.assertEqual(sl_entry[0].actual_qty, 0.5)

		pr.cancel()

		sl_entry_cancelled = frappe.db.get_all(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			["actual_qty"],
			order_by="creation",
		)

		self.assertEqual(len(sl_entry_cancelled), 2)
		self.assertEqual(sl_entry_cancelled[1].actual_qty, -0.5)

	def test_make_purchase_invoice(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_term

		create_payment_term("_Test Payment Term 1 for Purchase Invoice")
		create_payment_term("_Test Payment Term 2 for Purchase Invoice")

		if not frappe.db.exists(
			"Payment Terms Template", "_Test Payment Terms Template For Purchase Invoice"
		):
			frappe.get_doc(
				{
					"doctype": "Payment Terms Template",
					"template_name": "_Test Payment Terms Template For Purchase Invoice",
					"allocate_payment_based_on_payment_terms": 1,
					"terms": [
						{
							"doctype": "Payment Terms Template Detail",
							"payment_term": "_Test Payment Term 1 for Purchase Invoice",
							"invoice_portion": 50.00,
							"credit_days_based_on": "Day(s) after invoice date",
							"credit_days": 00,
						},
						{
							"doctype": "Payment Terms Template Detail",
							"payment_term": "_Test Payment Term 2 for Purchase Invoice",
							"invoice_portion": 50.00,
							"credit_days_based_on": "Day(s) after invoice date",
							"credit_days": 30,
						},
					],
				}
			).insert()

		template = frappe.db.get_value(
			"Payment Terms Template", "_Test Payment Terms Template For Purchase Invoice"
		)
		frappe.db.set_value("Supplier", "_Test Supplier", "payment_terms", template)

		pr = make_purchase_receipt(do_not_save=True)
		self.assertRaises(frappe.ValidationError, make_purchase_invoice, pr.name)
		pr.submit()

		pi = make_purchase_invoice(pr.name)

		self.assertEqual(pi.doctype, "Purchase Invoice")
		self.assertEqual(len(pi.get("items")), len(pr.get("items")))

		# test maintaining same rate throughout purchade cycle
		pi.get("items")[0].rate = 200
		self.assertRaises(frappe.ValidationError, frappe.get_doc(pi).submit)

		# test if payment terms are fetched and set in PI
		self.assertEqual(pi.payment_terms_template, template)
		self.assertEqual(pi.payment_schedule[0].payment_amount, flt(pi.grand_total) / 2)
		self.assertEqual(pi.payment_schedule[0].invoice_portion, 50)
		self.assertEqual(pi.payment_schedule[1].payment_amount, flt(pi.grand_total) / 2)
		self.assertEqual(pi.payment_schedule[1].invoice_portion, 50)

	def test_make_purchase_invoice_with_dict_target(self):
		from frappe.model.mapper import map_docs

		pr = make_purchase_receipt()
		target = frappe.new_doc("Purchase Invoice").as_dict()

		pi = map_docs(
			method="erpnext.stock.doctype.purchase_receipt.mapper.make_purchase_invoice",
			source_names=[pr.name],
			target_doc=target,
		)

		self.assertEqual(pi.doctype, "Purchase Invoice")
		self.assertEqual(len(pi.items), len(pr.items))

	def test_purchase_receipt_no_gl_entry(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		existing_bin_qty, existing_bin_stock_value = frappe.db.get_value(
			"Bin",
			{"item_code": "_Test Item", "warehouse": "_Test Warehouse - _TC"},
			["actual_qty", "stock_value"],
		)

		if existing_bin_qty < 0:
			make_stock_entry(
				item_code="_Test Item", target="_Test Warehouse - _TC", qty=abs(existing_bin_qty)
			)

		existing_bin_qty, existing_bin_stock_value = frappe.db.get_value(
			"Bin",
			{"item_code": "_Test Item", "warehouse": "_Test Warehouse - _TC"},
			["actual_qty", "stock_value"],
		)

		pr = make_purchase_receipt()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"item_code": "_Test Item",
				"warehouse": "_Test Warehouse - _TC",
			},
			"stock_value_difference",
		)

		self.assertEqual(stock_value_difference, 250)

		current_bin_stock_value = frappe.db.get_value(
			"Bin", {"item_code": "_Test Item", "warehouse": "_Test Warehouse - _TC"}, "stock_value"
		)
		self.assertEqual(current_bin_stock_value, existing_bin_stock_value + 250)

		self.assertFalse(get_gl_entries("Purchase Receipt", pr.name))

		pr.cancel()

	def test_batched_serial_no_purchase(self):
		item = frappe.db.exists("Item", {"item_name": "Batched Serialized Item"})
		if not item:
			item = create_item("Batched Serialized Item")
			item.has_batch_no = 1
			item.create_new_batch = 1
			item.has_serial_no = 1
			item.batch_number_series = "BS-BATCH-.##"
			item.serial_no_series = "BS-.####"
			item.save()
		else:
			item = frappe.get_doc("Item", {"item_name": "Batched Serialized Item"})

		pr = make_purchase_receipt(item_code=item.name, qty=5, rate=500)

		self.assertTrue(frappe.db.get_value("Batch", {"item": item.name, "reference_name": pr.name}))

		pr.load_from_db()
		pr.cancel()

	def test_duplicate_serial_nos(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = frappe.db.exists("Item", {"item_name": "Test Serialized Item 123"})
		if not item:
			item = create_item("Test Serialized Item 123")
			item.has_serial_no = 1
			item.serial_no_series = "TSI123-.####"
			item.save()
		else:
			item = frappe.get_doc("Item", {"item_name": "Test Serialized Item 123"})

		# First make purchase receipt
		pr = make_purchase_receipt(item_code=item.name, qty=2, rate=500)
		pr.load_from_db()

		bundle_id = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "item_code": item.name},
			"serial_and_batch_bundle",
		)

		serial_nos = get_serial_nos_from_bundle(bundle_id)

		self.assertEqual(get_serial_nos_from_bundle(pr.items[0].serial_and_batch_bundle), serial_nos)

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item.item_code,
					"warehouse": "_Test Warehouse 2 - _TC1",
					"company": "_Test Company 1",
					"qty": 2,
					"voucher_type": "Purchase Receipt",
					"serial_nos": serial_nos,
					"posting_date": today(),
					"posting_time": nowtime(),
					"do_not_save": True,
				}
			)
		)

		self.assertRaises(SerialNoDuplicateError, bundle_id.make_serial_and_batch_bundle)

		# Then made delivery note to remove the serial nos from stock
		dn = create_delivery_note(item_code=item.name, qty=2, rate=1500, serial_no=serial_nos)
		dn.load_from_db()
		self.assertEqual(get_serial_nos_from_bundle(dn.items[0].serial_and_batch_bundle), serial_nos)

		posting_date = add_days(today(), -3)

		# Try to receive same serial nos again in the same company with backdated.
		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item.item_code,
					"warehouse": "_Test Warehouse - _TC",
					"company": "_Test Company",
					"qty": 2,
					"rate": 500,
					"voucher_type": "Purchase Receipt",
					"serial_nos": serial_nos,
					"posting_date": posting_date,
					"posting_time": nowtime(),
					"do_not_save": True,
				}
			)
		)

		self.assertRaises(SerialNoExistsInFutureTransactionError, bundle_id.make_serial_and_batch_bundle)

		# Try to receive same serial nos with different company with backdated.
		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item.item_code,
					"warehouse": "_Test Warehouse 2 - _TC1",
					"company": "_Test Company 1",
					"qty": 2,
					"rate": 500,
					"voucher_type": "Purchase Receipt",
					"serial_nos": serial_nos,
					"posting_date": posting_date,
					"posting_time": nowtime(),
					"do_not_save": True,
				}
			)
		)

		self.assertRaises(SerialNoExistsInFutureTransactionError, bundle_id.make_serial_and_batch_bundle)

		# Receive the same serial nos after the delivery note posting date and time
		make_purchase_receipt(item_code=item.name, qty=2, rate=500, serial_no=serial_nos)

		# Raise the error for backdated deliver note entry cancel
		# self.assertRaises(SerialNoExistsInFutureTransactionError, dn.cancel)

	def test_gl_entries_read_stock_value_differences_in_one_query(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			item_code=make_item(properties={"is_stock_item": 1}).name,
			qty=5,
			rate=100,
			do_not_save=True,
		)
		for rate in (110, 120, 130, 140):
			pr.append(
				"items", {**pr.items[0].as_dict(), "name": None, "item_code": make_item().name, "rate": rate}
			)
		pr.insert()

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			pr.submit()

		stock_value_reads = [
			query
			for query in get_query_texts(queries)
			if "SUM(`stock_value_difference`)" in query and "`voucher_detail_no`" in query
		]
		self.assertEqual(len(stock_value_reads), 1)

		stock_in_hand = get_inventory_account(pr.company, "Stores - TCP1")
		debit = frappe.db.get_value(
			"GL Entry",
			{"voucher_no": pr.name, "account": stock_in_hand, "is_cancelled": 0},
			[{"SUM": "debit"}],
		)
		self.assertEqual(flt(debit), 5 * (100 + 110 + 120 + 130 + 140))

	def test_purchase_receipt_gl_entry(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			get_multiple_items=True,
			get_taxes_and_charges=True,
		)

		self.assertEqual(cint(erpnext.is_perpetual_inventory_enabled(pr.company)), 1)

		gl_entries = get_gl_entries("Purchase Receipt", pr.name)

		self.assertTrue(gl_entries)

		stock_in_hand_account = get_inventory_account(pr.company, pr.items[0].warehouse)
		fixed_asset_account = get_inventory_account(pr.company, pr.items[1].warehouse)

		if stock_in_hand_account == fixed_asset_account:
			expected_values = {
				stock_in_hand_account: [750.0, 0.0],
				"Stock Received But Not Billed - TCP1": [0.0, 500.0],
				"_Test Account Shipping Charges - TCP1": [0.0, 100.0],
				"_Test Account Customs Duty - TCP1": [0.0, 150.0],
			}
		else:
			expected_values = {
				stock_in_hand_account: [375.0, 0.0],
				fixed_asset_account: [375.0, 0.0],
				"Stock Received But Not Billed - TCP1": [0.0, 500.0],
				"_Test Account Shipping Charges - TCP1": [0.0, 250.0],
			}
		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account][0], gle.debit)
			self.assertEqual(expected_values[gle.account][1], gle.credit)

		pr.cancel()
		self.assertTrue(get_gl_entries("Purchase Receipt", pr.name))

	def test_serial_no_warehouse(self):
		pr = make_purchase_receipt(item_code="_Test Serialized Item With Series", qty=1)
		pr_row_1_serial_no = get_serial_nos_from_bundle(pr.get("items")[0].serial_and_batch_bundle)[0]

		self.assertEqual(
			frappe.db.get_value("Serial No", pr_row_1_serial_no, "warehouse"), pr.get("items")[0].warehouse
		)

		pr.cancel()
		self.assertFalse(frappe.db.get_value("Serial No", pr_row_1_serial_no, "warehouse"))

	def test_rejected_warehouse_filter(self):
		pr = frappe.copy_doc(self.globalTestRecords["Purchase Receipt"][0])
		pr.get("items")[0].item_code = "_Test Serialized Item With Series"
		pr.get("items")[0].qty = 3
		pr.get("items")[0].rejected_qty = 2
		pr.get("items")[0].received_qty = 5
		pr.get("items")[0].rejected_warehouse = pr.get("items")[0].warehouse
		self.assertRaises(frappe.ValidationError, pr.save)

	def test_same_serial_no_in_accepted_and_rejected_warehouse(self):
		item_code = make_item("_Test Serial Item Accepted And Rejected", {"has_serial_no": 1}).name
		pr = make_purchase_receipt(
			item_code=item_code,
			qty=1,
			rejected_qty=1,
			rejected_warehouse="_Test Rejected Warehouse - _TC",
			do_not_submit=1,
		)
		pr.items[0].use_serial_batch_fields = 1
		pr.items[0].serial_no = "SN-ACC-REJ-0001"
		pr.items[0].rejected_serial_no = "SN-ACC-REJ-0001"
		pr.save()

		self.assertRaises(SerialNoDuplicateError, pr.submit)

	def test_rejected_serial_no(self):
		pr = frappe.copy_doc(self.globalTestRecords["Purchase Receipt"][0])
		pr.get("items")[0].item_code = "_Test Serialized Item With Series"
		pr.get("items")[0].qty = 3
		pr.get("items")[0].rejected_qty = 2
		pr.get("items")[0].received_qty = 5
		pr.get("items")[0].rejected_warehouse = "_Test Rejected Warehouse - _TC"
		pr.insert()
		pr.submit()
		pr.load_from_db()

		accepted_serial_nos = get_serial_nos_from_bundle(pr.get("items")[0].serial_and_batch_bundle)
		self.assertEqual(len(accepted_serial_nos), 3)
		for serial_no in accepted_serial_nos:
			self.assertEqual(
				frappe.db.get_value("Serial No", serial_no, "warehouse"), pr.get("items")[0].warehouse
			)

		rejected_serial_nos = get_serial_nos_from_bundle(pr.get("items")[0].rejected_serial_and_batch_bundle)
		self.assertEqual(len(rejected_serial_nos), 2)
		for serial_no in rejected_serial_nos:
			self.assertEqual(
				frappe.db.get_value("Serial No", serial_no, "warehouse"),
				pr.get("items")[0].rejected_warehouse,
			)

		pr.cancel()

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_returns_of_parts_of_a_receipt_add_up_to_its_received_stock_qty(self):
		"""Returns of parts of a row whose stock qty rounds unevenly can return all of it."""
		pr, _last_return = self.return_receipt_in_parts()

		pr.reload()
		self.assertEqual(pr.items[0].returned_qty, pr.items[0].received_stock_qty)
		self.assertEqual(pr.per_returned, 100)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_returns_of_parts_of_a_receipt_take_back_only_its_stock_qty(self):
		"""Returns of parts of a row take back no more stock than the row put in, and cancelling the last
		one puts back what it took."""
		pr, last_return = self.return_receipt_in_parts()
		stock_bin = {"item_code": pr.items[0].item_code, "warehouse": pr.items[0].warehouse}
		self.assertEqual(frappe.db.get_value("Bin", stock_bin, "actual_qty"), 0)

		last_return.cancel()
		self.assertEqual(frappe.db.get_value("Bin", stock_bin, "actual_qty"), 1.0)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_last_return_of_parts_of_a_receipt_takes_back_what_is_left(self):
		"""The return of the rest of a row takes back all the stock left, even when its own stock qty
		rounds below it."""
		pr, _last_return = self.return_receipt_in_parts(0.3344)
		stock_bin = {"item_code": pr.items[0].item_code, "warehouse": pr.items[0].warehouse}
		self.assertEqual(frappe.db.get_value("Bin", stock_bin, "actual_qty"), 0)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_return_in_another_uom_takes_back_only_its_stock_qty(self):
		"""A return of part of a row in another UOM than the row is not the return of its rest."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		item = self.make_item_for_returns_of_parts(0.3356)
		pr = make_purchase_receipt(item_code=item, qty=2.01, rate=100)

		pr_return = make_return_doc("Purchase Receipt", pr.name)
		pr_return.items[0].update({"qty": -3, "received_qty": -3, "uom": "Box", "conversion_factor": 0.3356})
		pr_return.submit()

		stock_bin = {"item_code": item, "warehouse": pr.items[0].warehouse}
		self.assertEqual(frappe.db.get_value("Bin", stock_bin, "actual_qty"), 1.0)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"bill_for_rejected_quantity_in_purchase_invoice": 0}
	)
	def test_returned_qty_is_counted_in_the_receipt_row_uom(self):
		"""A return of 10 Nos of a row bought as 10 Box of 10 Nos returns 1 Box, leaving 9 Box to invoice."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.purchase_receipt.services.billing_status import get_item_wise_returned_qty

		item = make_item(
			"_Test Item Returned In Stock UOM",
			{"stock_uom": "Nos", "uoms": [{"uom": "Box", "conversion_factor": 10}]},
		).name
		pr = make_purchase_receipt(item_code=item, qty=10, uom="Box", conversion_factor=10, rate=100)

		pr_return = make_return_doc("Purchase Receipt", pr.name)
		pr_return.items[0].update({"qty": -10, "received_qty": -10, "uom": "Nos", "conversion_factor": 1})
		pr_return.submit()

		self.assertEqual(get_item_wise_returned_qty([pr.items[0].name]), {pr.items[0].name: 1})
		self.assertEqual(make_purchase_invoice(pr.name).items[0].qty, 9)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"bill_for_rejected_quantity_in_purchase_invoice": 0}
	)
	def test_full_return_in_another_uom_leaves_nothing_to_invoice(self):
		"""0.3 Kg returned of 3 Box of 0.1 Kg is all 3 Box, not 2.9999999999999996."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		item = make_item(
			"_Test Item Fully Returned In Stock UOM",
			{"stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": 0.1}]},
		).name
		pr = make_purchase_receipt(item_code=item, qty=3, uom="Box", conversion_factor=0.1, rate=100)

		pr_return = make_return_doc("Purchase Receipt", pr.name)
		pr_return.items[0].update({"qty": -0.3, "received_qty": -0.3, "uom": "Kg", "conversion_factor": 1})
		pr_return.submit()

		self.assertRaises(frappe.ValidationError, make_purchase_invoice, pr.name)

	def test_debit_notes_on_a_return_in_another_uom_count_in_the_receipt_row_uom(self):
		"""1 Box returned as 10 Nos: 5 Nos invoiced on the return leaves 0.5 Box for a debit note on the invoice."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.purchase_receipt.services.billing_status import (
			get_billed_qty_amount_against_purchase_receipt,
		)

		item = make_item(
			"_Test Item Debit Noted In Stock UOM",
			{"stock_uom": "Nos", "uoms": [{"uom": "Box", "conversion_factor": 10}]},
		).name
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 0)
		pr = make_purchase_receipt(item_code=item, qty=10, uom="Box", conversion_factor=10, rate=100)
		pi = make_purchase_invoice(pr.name)
		pi.submit()

		pr_return = make_return_doc("Purchase Receipt", pr.name)
		pr_return.items[0].update({"qty": -10, "received_qty": -10, "uom": "Nos", "conversion_factor": 1})
		pr_return.submit()

		return_invoice = make_purchase_invoice(pr_return.name)
		return_invoice.items[0].qty = -5
		return_invoice.submit()

		debit_note = make_return_doc("Purchase Invoice", pi.name)
		debit_note.update_stock = 0
		debit_note.items[0].qty = -0.5
		debit_note.submit()

		billed = get_billed_qty_amount_against_purchase_receipt([pr.items[0].name])
		self.assertEqual(billed[pr.items[0].name]["qty"], 9.5)

	def test_debit_notes_leave_no_float_residue_in_billed_qty(self):
		"""0.2 Box invoiced and fully debited, with 0.3 Box returned and 0.1 invoiced on it, bills exactly 0."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.purchase_receipt.services.billing_status import (
			get_billed_qty_amount_against_purchase_receipt,
		)

		item = make_item(
			"_Test Item Debit Noted In Fractional Box",
			{"stock_uom": "Nos", "uoms": [{"uom": "Box", "conversion_factor": 10}]},
		).name
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 0)
		pr = make_purchase_receipt(item_code=item, qty=1, uom="Box", conversion_factor=10, rate=100)
		pi = make_purchase_invoice(pr.name)
		pi.items[0].qty = 0.2
		pi.submit()

		pr_return = make_return_doc("Purchase Receipt", pr.name)
		pr_return.items[0].update({"qty": -3, "received_qty": -3, "uom": "Nos", "conversion_factor": 1})
		pr_return.submit()

		return_invoice = make_purchase_invoice(pr_return.name)
		return_invoice.items[0].qty = -1
		return_invoice.submit()

		debit_note = make_return_doc("Purchase Invoice", pi.name)
		debit_note.update_stock = 0
		debit_note.items[0].qty = -0.2
		debit_note.submit()

		billed = get_billed_qty_amount_against_purchase_receipt([pr.items[0].name])
		self.assertEqual(billed[pr.items[0].name]["qty"], 0)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_debit_notes_keep_a_billed_qty_below_qty_precision(self):
		"""999 Nos returned of 1 Box of 1000 Nos, with the invoice fully debited, still bills 0.001 Box."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.purchase_receipt.services.billing_status import (
			get_billed_qty_amount_against_purchase_receipt,
		)

		item = make_item(
			"_Test Item Debit Noted After A Near Full Return",
			{"stock_uom": "Nos", "uoms": [{"uom": "Box", "conversion_factor": 1000}]},
		).name
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 0)
		pr = make_purchase_receipt(item_code=item, qty=1, uom="Box", conversion_factor=1000, rate=1000)
		pi = make_purchase_invoice(pr.name)
		pi.submit()

		pr_return = make_return_doc("Purchase Receipt", pr.name)
		pr_return.items[0].update({"qty": -999, "received_qty": -999, "uom": "Nos", "conversion_factor": 1})
		pr_return.submit()

		debit_note = make_return_doc("Purchase Invoice", pi.name)
		debit_note.update_stock = 0
		debit_note.items[0].qty = -1
		debit_note.submit()

		billed = get_billed_qty_amount_against_purchase_receipt([pr.items[0].name])
		self.assertAlmostEqual(billed[pr.items[0].name]["qty"], 0.001, places=9)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_rows_of_one_return_of_parts_of_a_receipt_take_back_only_its_stock_qty(self):
		"""Rows of one return of parts of a row share what the row put in (1.01 Kg and 1.00 Kg of 2.01 Kg),
		and cancelling the return puts back what it took."""
		pr = self.receive_for_returns_of_parts(0.3356, 6)
		pr_return = self.return_receipt_rows(pr, [-3, -3])
		self.assertEqual(self.get_returns_of_parts_bin_qty(pr), 0)

		pr_return.cancel()
		self.assertEqual(self.get_returns_of_parts_bin_qty(pr), 2.01)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_rows_of_one_return_of_parts_of_a_receipt_take_what_is_left_in_turn(self):
		"""Of 7 Box at 0.004 Kg (0.03 Kg), rows of 3, 3 and 1 Box take 0.01 Kg, the 0.02 Kg left once the
		rest of the row rounds to nothing, and nothing."""
		pr = self.receive_for_returns_of_parts(0.004, 7)
		pr_return = self.return_receipt_rows(pr, [-3, -3, -1])

		posted_qty = [
			frappe.db.get_value("Stock Ledger Entry", {"voucher_detail_no": d.name}, "actual_qty") or 0
			for d in pr_return.items
		]
		self.assertEqual(posted_qty, [-0.01, -0.02, 0])
		self.assertEqual(self.get_returns_of_parts_bin_qty(pr), 0)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_return_takes_back_nothing_once_returns_took_all_its_receipt_row_put_in(self):
		"""Returns of 1 Box of 3 Box at 0.006 Kg take 0.01 Kg each of 0.02 Kg, so the last one takes nothing,
		and cancelling it puts nothing back."""
		pr = self.receive_for_returns_of_parts(0.006, 3)
		for _ in range(3):
			pr_return = self.return_receipt_rows(pr, [-1])
		self.assertEqual(self.get_returns_of_parts_bin_qty(pr), 0)

		pr_return.cancel()
		self.assertEqual(self.get_returns_of_parts_bin_qty(pr), 0)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_return_that_took_nothing_counts_among_the_returns_of_its_receipt_row(self):
		"""Of 4 Box at 0.006 Kg (0.02 Kg), a return of 2 Box after one of 1 + 1 Box takes nothing. Once the
		first is cancelled, a return of the other 2 Box takes the 0.02 Kg left."""
		pr = self.receive_for_returns_of_parts(0.006, 4)
		first_return = self.return_receipt_rows(pr, [-1, -1])
		self.return_receipt_rows(pr, [-2])
		first_return.cancel()

		self.return_receipt_rows(pr, [-2])
		self.assertEqual(self.get_returns_of_parts_bin_qty(pr), 0)

	def receive_for_returns_of_parts(self, conversion_factor, qty):
		"""Receipt of qty Box of an item kept in Kg."""
		item = self.make_item_for_returns_of_parts(conversion_factor)
		return make_purchase_receipt(
			item_code=item, qty=qty, uom="Box", conversion_factor=conversion_factor, rate=100
		)

	def return_receipt_rows(self, pr, qtys):
		"""Submit a return of the receipt's row as rows of the given qtys."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		pr_return = make_return_doc("Purchase Receipt", pr.name)
		row = pr_return.items[0].as_dict(no_default_fields=True)
		pr_return.items = []
		for qty in qtys:
			pr_return.append("items", row | {"qty": qty, "received_qty": qty})
		pr_return.submit()
		return pr_return

	def get_returns_of_parts_bin_qty(self, pr):
		stock_bin = {"item_code": pr.items[0].item_code, "warehouse": pr.items[0].warehouse}
		return frappe.db.get_value("Bin", stock_bin, "actual_qty")

	def return_receipt_in_parts(self, conversion_factor=0.3356):
		"""Receipt of 6 Box, returned as two parts of 3 Box, whose stock qty rounds unevenly: at 0.3356 Kg
		the parts round up (1.01 Kg each of 2.01 Kg), at 0.3344 Kg they round down (1.00 Kg each of 2.01 Kg)."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		item = self.make_item_for_returns_of_parts(conversion_factor)
		pr = make_purchase_receipt(
			item_code=item, qty=6, uom="Box", conversion_factor=conversion_factor, rate=100
		)

		first_return = make_return_doc("Purchase Receipt", pr.name)
		first_return.items[0].update({"qty": -3, "received_qty": -3})
		first_return.submit()
		last_return = make_return_doc("Purchase Receipt", pr.name)
		last_return.submit()
		return pr, last_return

	def make_item_for_returns_of_parts(self, conversion_factor):
		"""Item kept in Kg and bought in Box."""
		return make_item(
			"_Test Item For Returns Of Parts",
			{"stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": conversion_factor}]},
		).name

	def test_purchase_return_partial(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)

		return_pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			is_return=1,
			return_against=pr.name,
			qty=-2,
			do_not_submit=1,
		)
		return_pr.items[0].purchase_receipt_item = pr.items[0].name
		return_pr.submit()

		# check sle
		outgoing_rate = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": return_pr.name},
			"outgoing_rate",
		)

		self.assertEqual(outgoing_rate, 50)

		# check gl entries for return
		gl_entries = get_gl_entries("Purchase Receipt", return_pr.name)

		self.assertTrue(gl_entries)
		stock_in_hand_account = get_inventory_account(return_pr.company)

		expected_values = {
			stock_in_hand_account: [0.0, 100.0],
			"Stock Received But Not Billed - TCP1": [100.0, 0.0],
		}

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account][0], gle.debit)
			self.assertEqual(expected_values[gle.account][1], gle.credit)

		# hack because new_doc isn't considering is_return portion of status_updater
		returned = frappe.get_doc("Purchase Receipt", return_pr.name)
		returned.update_prevdoc_status()
		pr.load_from_db()

		# Check if Original PR updated
		self.assertEqual(pr.items[0].returned_qty, 2)
		self.assertEqual(pr.per_returned, 40)
		self.assertEqual(returned.status, "Return")

		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		return_pr_2 = make_return_doc("Purchase Receipt", pr.name)

		# Check if unreturned amount is mapped in 2nd return
		self.assertEqual(return_pr_2.items[0].qty, -3)

		# Make PI against unreturned amount
		with self.change_settings("Buying Settings", {"bill_for_rejected_quantity_in_purchase_invoice": 0}):
			pi = make_purchase_invoice(pr.name)
			pi.submit()

		self.assertEqual(pi.items[0].qty, 3)

		pr.load_from_db()
		# PR should be completed on billing all unreturned amount
		self.assertEqual(pr.items[0].billed_amt, 150)
		self.assertEqual(pr.per_billed, 100)
		self.assertEqual(pr.status, "Completed")

		pi.load_from_db()
		pi.cancel()

		pr.load_from_db()
		self.assertEqual(pr.per_billed, 0)

	def test_purchase_return_full(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)

		return_pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			is_return=1,
			return_against=pr.name,
			qty=-5,
			do_not_submit=1,
		)
		return_pr.items[0].purchase_receipt_item = pr.items[0].name
		return_pr.submit()

		# hack because new_doc isn't considering is_return portion of status_updater
		returned = frappe.get_doc("Purchase Receipt", return_pr.name)
		returned.update_prevdoc_status()
		pr.load_from_db()

		# Check if Original PR updated
		self.assertEqual(pr.items[0].returned_qty, 5)
		self.assertEqual(pr.per_returned, 100)
		self.assertEqual(pr.status, "Return Issued")

		return_pr.cancel()
		pr.load_from_db()
		pr.cancel()

	def test_purchase_return_for_rejected_qty(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import get_warehouse

		rejected_warehouse = "_Test Rejected Warehouse - TCP1"
		if not frappe.db.exists("Warehouse", rejected_warehouse):
			get_warehouse(
				company="_Test Company with perpetual inventory",
				abbr=" - TCP1",
				warehouse_name="_Test Rejected Warehouse",
			).name

		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			qty=2,
			rejected_qty=2,
			rejected_warehouse=rejected_warehouse,
		)

		return_pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			is_return=1,
			return_against=pr.name,
			qty=-2,
			rejected_qty=-2,
			rejected_warehouse=rejected_warehouse,
		)

		actual_qty = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": return_pr.name,
				"warehouse": return_pr.items[0].rejected_warehouse,
			},
			"actual_qty",
		)

		self.assertEqual(actual_qty, -2)

		return_pr.cancel()
		pr.load_from_db()
		pr.cancel()

	def test_return_cannot_return_rejected_qty_when_none_was_rejected(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		pr = make_purchase_receipt(qty=5)

		return_pr = make_return_doc("Purchase Receipt", pr.name)
		return_pr.items[0].qty = -3
		return_pr.items[0].rejected_qty = -2
		return_pr.items[0].received_qty = -5
		return_pr.items[0].rejected_warehouse = "_Test Warehouse 1 - _TC"

		self.assertRaises(StockOverReturnError, return_pr.save)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"bill_for_rejected_quantity_in_purchase_invoice": 1}
	)
	def test_per_billed_for_fully_rejected_receipt(self):
		from erpnext.stock.doctype.purchase_receipt.services.billing_status import (
			update_billing_percentage,
		)

		# Fully rejected receipt: accepted qty 0, whole qty in rejected warehouse
		pr = make_purchase_receipt(
			received_qty=10,
			qty=0,
			rejected_qty=10,
			rate=9.5,
			rejected_warehouse="_Test Warehouse 1 - _TC",
			do_not_save=True,
		)
		pr.items[0].warehouse = ""
		pr.submit()

		# Bill the rejected qty (10 x 9.5) directly against the receipt item
		pr.items[0].db_set("billed_amt", 95)
		update_billing_percentage(pr)

		pr.load_from_db()
		# Billing the rejected qty must not push per_billed above 100
		self.assertEqual(pr.per_billed, 100)
		self.assertEqual(pr.status, "Completed")

	def test_purchase_receipt_for_rejected_gle_without_accepted_warehouse(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import get_warehouse

		rejected_warehouse = "_Test Rejected Warehouse - TCP1"
		if not frappe.db.exists("Warehouse", rejected_warehouse):
			get_warehouse(
				company="_Test Company with perpetual inventory",
				abbr=" - TCP1",
				warehouse_name="_Test Rejected Warehouse",
			).name

		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			received_qty=2,
			rejected_qty=2,
			rejected_warehouse=rejected_warehouse,
			do_not_save=True,
		)

		pr.items[0].qty = 0.0
		pr.items[0].warehouse = ""
		pr.submit()

		actual_qty = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"warehouse": pr.items[0].rejected_warehouse,
				"is_cancelled": 0,
			},
			"actual_qty",
		)

		self.assertEqual(actual_qty, 2)
		self.assertFalse(pr.items[0].warehouse)
		pr.cancel()

	def test_purchase_return_for_serialized_items(self):
		def _check_serial_no_values(serial_no, field_values):
			serial_no = frappe.get_doc("Serial No", serial_no)
			for field, value in field_values.items():
				self.assertEqual(cstr(serial_no.get(field)), value)

		pr = make_purchase_receipt(item_code="_Test Serialized Item With Series", qty=1)

		serial_no = get_serial_nos_from_bundle(pr.get("items")[0].serial_and_batch_bundle)[0]

		_check_serial_no_values(serial_no, {"warehouse": "_Test Warehouse - _TC"})

		return_pr = make_purchase_receipt(
			item_code="_Test Serialized Item With Series",
			qty=-1,
			is_return=1,
			return_against=pr.name,
			serial_no=[serial_no],
		)

		_check_serial_no_values(
			serial_no,
			{"warehouse": ""},
		)

		return_pr.cancel()
		pr.reload()
		pr.cancel()

	def test_return_rows_against_same_row_pick_different_serial_nos(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		pr = make_purchase_receipt(item_code="_Test Serialized Item With Series", qty=2)

		return_pr = make_return_doc("Purchase Receipt", pr.name)
		return_pr.items[0].qty = return_pr.items[0].received_qty = -1
		return_pr.append("items", {**return_pr.items[0].as_dict(), "name": None, "idx": None})
		return_pr.submit()

		returned = [get_serial_nos_from_bundle(row.serial_and_batch_bundle) for row in return_pr.items]
		self.assertCountEqual(
			returned[0] + returned[1], get_serial_nos_from_bundle(pr.items[0].serial_and_batch_bundle)
		)

	def test_return_rows_against_same_row_pick_the_remaining_batch_qty(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		item_code = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		batches = [
			frappe.get_doc(
				{"doctype": "Batch", "item": item_code, "batch_id": frappe.generate_hash(length=10)}
			)
			.insert()
			.name
			for _ in range(2)
		]

		pr = make_purchase_receipt(item_code=item_code, qty=10, do_not_submit=True)
		pr.items[0].use_serial_batch_fields = 0
		pr.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_code,
					"warehouse": pr.items[0].warehouse,
					"qty": 10,
					"batches": {batches[0]: 5, batches[1]: 5},
					"voucher_type": "Purchase Receipt",
					"do_not_submit": True,
					"posting_date": pr.posting_date,
					"posting_time": pr.posting_time,
				}
			)
		).name
		pr.submit()

		return_pr = make_return_doc("Purchase Receipt", pr.name)
		return_pr.items[0].qty = return_pr.items[0].received_qty = -3
		return_pr.append("items", {**return_pr.items[0].as_dict(), "name": None, "idx": None})
		return_pr.items[1].qty = return_pr.items[1].received_qty = -7
		return_pr.submit()

		returned = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": ["in", [row.serial_and_batch_bundle for row in return_pr.items]]},
			fields=["batch_no", {"SUM": "qty", "as": "qty"}],
			group_by="batch_no",
		)
		self.assertEqual({row.batch_no: row.qty for row in returned}, {batches[0]: -5, batches[1]: -5})

	def test_purchase_return_for_multi_uom(self):
		item_code = "_Test Purchase Return For Multi-UOM"
		if not frappe.db.exists("Item", item_code):
			item = make_item(item_code, {"stock_uom": "Box"})
			row = item.append("uoms", {"uom": "Unit", "conversion_factor": 0.1})
			row.db_update()

		pr = make_purchase_receipt(item_code=item_code, qty=1, uom="Box", conversion_factor=1.0)
		return_pr = make_purchase_receipt(
			item_code=item_code,
			qty=-10,
			uom="Unit",
			stock_uom="Box",
			conversion_factor=0.1,
			is_return=1,
			return_against=pr.name,
		)

		self.assertEqual(abs(return_pr.items[0].stock_qty), 1.0)

		return_pr.cancel()
		pr.load_from_db()
		pr.cancel()

	def test_closed_purchase_receipt(self):
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import (
			update_purchase_receipt_status,
		)

		item = make_item()

		pr = make_purchase_receipt(item_code=item.name)

		update_purchase_receipt_status(pr.name, "Closed")
		self.assertEqual(frappe.db.get_value("Purchase Receipt", pr.name, "status"), "Closed")

	def test_purchase_return_against_closed_purchase_order(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt as make_pr_from_po
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		po = create_purchase_order(qty=2, rate=100)

		receipts = []
		for _ in range(2):
			pr = make_pr_from_po(po.name)
			pr.items[0].qty = pr.items[0].received_qty = 1
			pr.submit()
			receipts.append(pr)

		first_return = make_return_doc("Purchase Receipt", receipts[0].name)
		first_return.submit()

		po.reload()
		po.update_status("Closed")

		# a return against a closed Purchase Order should still go through,
		# the same way a Delivery Note return does against a closed Sales Order
		second_return = make_return_doc("Purchase Receipt", receipts[1].name)
		second_return.submit()

		self.assertEqual(second_return.docstatus, 1)
		self.assertEqual(frappe.db.get_value("Purchase Order", po.name, "status"), "Closed")

		# cancelling the return runs the same check on the closed order
		second_return.cancel()

		# a regular receipt against the closed order must still be blocked
		blocked_pr = make_pr_from_po(po.name)
		self.assertRaisesRegex(frappe.InvalidStatusError, "Closed", blocked_pr.save)

	def test_pr_billing_status(self):
		"""Flow:
		1. PO -> PR1 -> PI
		2. PO -> PI
		3. PO -> PR2.
		"""
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_purchase_invoice_from_po,
		)
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		frappe.flags.print_test_messages = False
		# Qty: 10, Rate: 500
		po = create_purchase_order()

		pr1 = make_purchase_receipt(po.name)
		pr1.posting_date = today()
		pr1.posting_time = "10:00"
		pr1.get("items")[0].received_qty = 2
		pr1.get("items")[0].qty = 2
		pr1.submit()

		pi1 = make_purchase_invoice(pr1.name)
		pi1.submit()

		pr1.load_from_db()
		self.assertEqual(pr1.per_billed, 100)

		pi2 = make_purchase_invoice_from_po(po.name)
		pi2.get("items")[0].qty = 4
		pi2.submit()

		frappe.flags.print_test_messages = True
		pr2 = make_purchase_receipt(po.name)
		pr2.posting_date = today()
		pr2.posting_time = "08:00"
		pr2.get("items")[0].received_qty = 5
		pr2.get("items")[0].qty = 5
		pr2.submit()

		pr1.load_from_db()
		self.assertEqual(pr1.get("items")[0].billed_amt, 1000)
		self.assertEqual(pr1.per_billed, 100)
		self.assertEqual(pr1.status, "Completed")

		pr2.load_from_db()
		self.assertEqual(pr2.get("items")[0].billed_amt, 2000)
		self.assertEqual(pr2.per_billed, 80)
		self.assertEqual(pr2.status, "Partly Billed")

		pr2.cancel()
		pi2.reload()
		pi2.cancel()
		pi1.reload()
		pi1.cancel()
		pr1.reload()
		pr1.cancel()
		po.reload()
		po.cancel()

	def test_pr_billing_status_for_po_invoice_across_multiple_receipts(self):
		"""When a Purchase Invoice is raised directly from a PO and the invoiced qty
		spans more than one Purchase Receipt, the billed amount must be split between
		the receipts (FIFO), not duplicated. A receipt with no amount left to consume
		must not show as fully billed / Completed.

		Flow:
		1. PO (Qty: 10, Rate: 500) -> PI for Qty 5 (Amount 2500)
		2. PO -> PR1 (Qty 3) -> gets 1500 billed (fully billed)
		3. PO -> PR2 (Qty 3) -> gets the remaining 1000 billed (partly billed)
		"""
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_purchase_invoice_from_po,
		)
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		# Qty: 10, Rate: 500
		po = create_purchase_order()

		pi = make_purchase_invoice_from_po(po.name)
		pi.get("items")[0].qty = 5
		pi.submit()

		pr1 = make_purchase_receipt(po.name)
		pr1.posting_date = today()
		pr1.posting_time = "08:00"
		pr1.get("items")[0].received_qty = 3
		pr1.get("items")[0].qty = 3
		pr1.submit()

		pr2 = make_purchase_receipt(po.name)
		pr2.posting_date = today()
		pr2.posting_time = "10:00"
		pr2.get("items")[0].received_qty = 3
		pr2.get("items")[0].qty = 3
		pr2.submit()

		# PR1 consumes 3 * 500 = 1500 out of the 2500 invoiced -> fully billed.
		pr1.load_from_db()
		self.assertEqual(pr1.get("items")[0].billed_amt, 1500)
		self.assertEqual(pr1.per_billed, 100)
		self.assertEqual(pr1.status, "Completed")

		# PR2 must only get the remaining 1000 (not 1500 again) -> partly billed.
		pr2.load_from_db()
		self.assertEqual(pr2.get("items")[0].billed_amt, 1000)
		self.assertEqual(flt(pr2.per_billed, 2), 66.67)
		self.assertEqual(pr2.status, "Partly Billed")

		from erpnext.patches.v16_0 import recalculate_purchase_receipt_billing_status

		purchase_order_item = po.items[0].name
		with patch.object(
			recalculate_purchase_receipt_billing_status,
			"get_candidate_purchase_order_items",
			return_value=[purchase_order_item],
		):
			self.assertEqual(
				recalculate_purchase_receipt_billing_status.get_affected_purchase_order_items(), []
			)

			frappe.db.set_value(
				"Purchase Receipt Item",
				pr2.items[0].name,
				"billed_amt",
				1500,
				update_modified=False,
			)
			frappe.db.set_value(
				"Purchase Receipt",
				pr2.name,
				{"per_billed": 100, "status": "Completed"},
				update_modified=False,
			)

			self.assertEqual(
				recalculate_purchase_receipt_billing_status.get_affected_purchase_order_items(),
				[purchase_order_item],
			)
			recalculate_purchase_receipt_billing_status.execute()
			self.assertEqual(
				recalculate_purchase_receipt_billing_status.get_affected_purchase_order_items(), []
			)

		pr2.load_from_db()
		self.assertEqual(pr2.get("items")[0].billed_amt, 1000)
		self.assertEqual(flt(pr2.per_billed, 2), 66.67)
		self.assertEqual(pr2.status, "Partly Billed")

	def test_billing_repair_patch_skips_invoice_created_receipts(self):
		"""A Purchase Receipt created from a Purchase Invoice keeps billed_amt = amount
		by definition. When such a receipt coexists with a receipt made directly from
		the PO, the stored total can exceed the PO-invoiced amount, but the repair
		patch must leave those PO Items alone instead of stripping the invoice-created
		receipt.

		Flow:
		1. PO (Qty: 10, Rate: 500) -> PI for Qty 5 (Amount 2500)
		2. PO -> PR1 (Qty 5, direct) -> absorbs the full 2500 (fully billed)
		3. PI -> PR2 (Qty 5, created from the invoice) -> billed 2500 via invoice link
		"""
		from erpnext.accounts.doctype.purchase_invoice.mapper import (
			make_purchase_receipt as make_purchase_receipt_from_pi,
		)
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_purchase_invoice_from_po,
		)
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		po = create_purchase_order()

		pi = make_purchase_invoice_from_po(po.name)
		pi.get("items")[0].qty = 5
		pi.submit()

		pr_direct = make_purchase_receipt(po.name)
		pr_direct.get("items")[0].received_qty = 5
		pr_direct.get("items")[0].qty = 5
		pr_direct.submit()

		pr_direct.load_from_db()
		self.assertEqual(pr_direct.get("items")[0].billed_amt, 2500)
		self.assertEqual(pr_direct.per_billed, 100)

		pr_from_invoice = make_purchase_receipt_from_pi(pi.name)
		pr_from_invoice.submit()

		pr_from_invoice.load_from_db()
		self.assertEqual(pr_from_invoice.get("items")[0].billed_amt, 2500)
		self.assertEqual(pr_from_invoice.per_billed, 100)

		from erpnext.patches.v16_0 import recalculate_purchase_receipt_billing_status

		purchase_order_item = po.items[0].name
		with patch.object(
			recalculate_purchase_receipt_billing_status,
			"get_candidate_purchase_order_items",
			return_value=[purchase_order_item],
		):
			self.assertEqual(
				recalculate_purchase_receipt_billing_status.get_affected_purchase_order_items(), []
			)
			recalculate_purchase_receipt_billing_status.execute()

		pr_direct.load_from_db()
		self.assertEqual(pr_direct.get("items")[0].billed_amt, 2500)
		pr_from_invoice.load_from_db()
		self.assertEqual(pr_from_invoice.get("items")[0].billed_amt, 2500)
		self.assertEqual(pr_from_invoice.status, "Completed")

	def test_pr_billing_status_with_mixed_direct_and_po_invoice(self):
		"""A receipt with partial direct billing consumes PO-invoiced amount through
		the amount-capped branch. The consumed qty must shrink along with the amount,
		otherwise the next receipt divides by a stale qty and is under-billed. The
		repair patch must also recalculate values stored before the fix.

		Flow:
		1. PO (Qty: 10, Rate: 500) -> PI for Qty 5 (Amount 2500)
		2. PO -> PR1 (Qty 3), then a direct PI for 500 against PR1
		3. PO -> PR2 (Qty 3) -> reallocation must leave both receipts fully billed
		4. Seed the old under-billed values -> the repair patch must restore them
		"""
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_purchase_invoice_from_po,
		)
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		# Qty: 10, Rate: 500
		po = create_purchase_order()

		pi = make_purchase_invoice_from_po(po.name)
		pi.get("items")[0].qty = 5
		pi.submit()

		pr1 = make_purchase_receipt(po.name)
		pr1.get("items")[0].received_qty = 3
		pr1.get("items")[0].qty = 3
		pr1.submit()

		direct_pi = make_purchase_invoice(pr1.name)
		direct_pi.get("items")[0].qty = 1
		direct_pi.submit()

		pr2 = make_purchase_receipt(po.name)
		pr2.get("items")[0].received_qty = 3
		pr2.get("items")[0].qty = 3
		pr2.submit()

		# PR1: 500 direct + 1000 from the PO invoice (2 qty worth) -> fully billed.
		pr1.load_from_db()
		self.assertEqual(pr1.get("items")[0].billed_amt, 1500)
		self.assertEqual(pr1.per_billed, 100)
		self.assertEqual(pr1.status, "Completed")

		# PR2 gets the remaining 1500 (3 qty worth), not 1500 * 3/5 = 900.
		pr2.load_from_db()
		self.assertEqual(pr2.get("items")[0].billed_amt, 1500)
		self.assertEqual(pr2.per_billed, 100)
		self.assertEqual(pr2.status, "Completed")

		from erpnext.patches.v16_0 import recalculate_mixed_purchase_receipt_billing_status

		purchase_order_item = po.items[0].name
		frappe.db.set_value(
			"Purchase Receipt Item",
			pr2.items[0].name,
			"billed_amt",
			900,
			update_modified=False,
		)
		frappe.db.set_value(
			"Purchase Receipt",
			pr2.name,
			{"per_billed": 60, "status": "Partly Billed"},
			update_modified=False,
		)

		with patch.object(
			recalculate_mixed_purchase_receipt_billing_status,
			"get_candidate_purchase_order_items",
			return_value=[purchase_order_item],
		):
			recalculate_mixed_purchase_receipt_billing_status.execute()

			pr2.load_from_db()
			modified_after_repair = pr2.modified
			recalculate_mixed_purchase_receipt_billing_status.execute()
			pr2.load_from_db()
			self.assertEqual(pr2.modified, modified_after_repair)

		self.assertEqual(pr2.get("items")[0].billed_amt, 1500)
		self.assertEqual(pr2.per_billed, 100)
		self.assertEqual(pr2.status, "Completed")

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 1, "maintain_same_rate_action": "Stop"}
	)
	def test_maintain_same_rate_for_inter_company_supplier(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_internal_supplier
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_receipt_from_order,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		supplier = create_internal_supplier("_Test Sister Supplier", "_Test Company 1", "_Test Company")
		po = create_purchase_order(supplier=supplier, rate=100)
		pr = frappe.get_doc(make_receipt_from_order(po.name))
		pr.items[0].rate = 150

		self.assertRaisesRegex(frappe.ValidationError, "Rate must be same as Purchase Order", pr.insert)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 1, "maintain_same_rate_action": "Stop"}
	)
	def test_maintain_same_rate_error_hides_rate_of_unreadable_order(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_receipt_from_order,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		po = create_purchase_order(rate=100)
		pr = frappe.get_doc(make_receipt_from_order(po.name))
		pr.items[0].rate = 150

		self.assertRaisesRegex(frappe.ValidationError, r"\(150.0 / 100.0\)", pr.insert)
		with (
			patch(
				"erpnext.utilities.transaction_base.has_source_doc_permission", return_value=False
			) as has_permission,
			self.assertRaises(frappe.ValidationError) as error,
		):
			pr.insert()
		has_permission.assert_called_with("Purchase Order", po.name, frappe.session.user)
		self.assertIn(f"Rate must be same as Purchase Order: {po.name}", str(error.exception))
		self.assertNotIn(" / ", str(error.exception))

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_per_billed_by_qty_when_landed_cost_follows_invoice_rate(self):
		pr = make_purchase_receipt(qty=100, rate=50)
		pi = make_purchase_invoice(pr.name)
		pi.items[0].qty = 25
		pi.items[0].rate = 200
		pi.submit()

		pr.reload()
		self.assertEqual(pr.per_billed, 25)
		self.assertEqual(pr.status, "Partly Billed")

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_po_invoice_qty_spread_fifo_when_landed_cost_follows_invoice_rate(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		po = create_purchase_order(qty=100, rate=50)
		receipts = make_receipts_against_order(po.name, ((60, "08:00"), (40, "10:00")))
		make_invoice_against_order(po.name, qty=70, rate=40)

		for pr in receipts:
			pr.reload()

		self.assertEqual(receipts[0].per_billed, 100)
		self.assertEqual(receipts[1].per_billed, 25)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_fully_returned_receipt_skipped_in_po_invoice_split(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		po = create_purchase_order(qty=100, rate=50)
		receipts = make_receipts_against_order(po.name, ((60, "08:00"), (40, "10:00")))
		purchase_return = make_purchase_return(receipts[0].name)
		purchase_return.set_posting_time = 1
		purchase_return.posting_time = "12:00"
		purchase_return.submit()
		make_invoice_against_order(po.name, qty=40, rate=50)

		for pr in receipts:
			pr.reload()

		self.assertEqual(receipts[0].per_billed, 0)
		self.assertEqual(receipts[1].per_billed, 100)

	def test_receipt_progress_after_return_in_stock_uom(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt as make_receipt
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}])
		po = create_purchase_order(item_code=item.name, qty=1, do_not_save=True)
		po.items[0].update({"uom": "Box", "conversion_factor": 12})
		po.submit()

		pr = make_receipt(po.name)
		pr.submit()
		pr_return = make_purchase_return(pr.name)
		pr_return.items[0].update(
			{"uom": item.stock_uom, "conversion_factor": 1, "qty": -6, "received_qty": -6}
		)
		pr_return.submit()

		po.reload()
		self.assertEqual(po.items[0].received_qty, 0.5)
		self.assertEqual(po.items[0].returned_qty, 0.5)

	def test_receipt_progress_with_another_conversion_factor(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt as make_receipt
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}])
		po = create_purchase_order(item_code=item.name, qty=1, do_not_save=True)
		po.items[0].update({"uom": "Box", "conversion_factor": 12})
		po.submit()

		pr = make_receipt(po.name)
		pr.items[0].conversion_factor = 10
		pr.submit()

		po.reload()
		self.assertAlmostEqual(po.items[0].received_qty, 10 / 12)
		self.assertAlmostEqual(po.per_received, 83.33, places=2)

		pr.cancel()
		po.reload()
		self.assertEqual(po.items[0].received_qty, 0)

	@ERPNextTestSuite.change_settings("Buying Settings", {"maintain_same_rate": 1})
	def test_receipt_in_another_uom_than_its_order(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_receipt_from_order,
		)

		po = make_order_in_boxes(qty=2, rate=1200)
		self.assertRaisesRegex(
			frappe.ValidationError, "Rate must be same", make_receipt_in_stock_uom, po.name, 1, 90
		)

		make_receipt_in_stock_uom(po.name, 1, 100)
		pr = make_receipt_from_order(po.name)
		self.assertEqual(
			[(row.qty, row.uom, row.rate) for row in pr.items], [(23, pr.items[0].stock_uom, 100)]
		)

		pr.submit()
		po.reload()
		self.assertEqual(po.per_received, 100)

		po = make_order_in_boxes(qty=2, rate=1200)
		self.assertRaises(
			erpnext.controllers.status_updater.OverAllowanceError,
			make_receipt_in_stock_uom,
			po.name,
			25,
			100,
		)

	def test_order_mapped_twice_counts_rows_in_another_uom(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_receipt_from_order,
		)

		po = make_order_in_boxes(qty=2, rate=1200)
		pr = make_receipt_from_order(po.name)
		pr.items[0].update(
			{"uom": pr.items[0].stock_uom, "conversion_factor": 1, "qty": 4, "rejected_qty": 1}
		)

		pr = make_receipt_from_order(po.name, pr.as_json())
		self.assertEqual([row.qty for row in pr.items], [4, 19])
		self.assertEqual(len(make_receipt_from_order(po.name, pr.as_json()).items), 2)

	def test_order_invoice_split_over_receipts_in_another_uom(self):
		for landed_cost_by_invoice_rate in (0, 1):
			with (
				self.subTest(landed_cost_by_invoice_rate=landed_cost_by_invoice_rate),
				self.change_settings(
					"Buying Settings",
					{
						"maintain_same_rate": 0,
						"set_landed_cost_based_on_purchase_invoice_rate": landed_cost_by_invoice_rate,
					},
				),
			):
				po = make_order_in_boxes(qty=2, rate=1200)
				receipts = [
					make_receipt_in_stock_uom(po.name, qty, 100, posting_time)
					for qty, posting_time in ((6, "08:00"), (18, "10:00"))
				]
				make_invoice_against_order(po.name, qty=1, rate=1200)

				per_billed = [
					frappe.db.get_value("Purchase Receipt", pr.name, "per_billed") for pr in receipts
				]
				self.assertEqual([flt(value, 2) for value in per_billed], [100, 33.33])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"set_landed_cost_based_on_purchase_invoice_rate": 0}
	)
	def test_order_invoice_bills_receipts_with_a_rounded_rate_in_full(self):
		for order_rate, receipt_rate in ((10, 0.83), (20, 1.67)):
			with self.subTest(order_rate=order_rate):
				po = make_order_in_boxes(qty=2, rate=order_rate)
				receipts = [
					make_receipt_in_stock_uom(po.name, 12, receipt_rate, posting_time)
					for posting_time in ("08:00", "10:00")
				]
				make_invoice_against_order(po.name, qty=2, rate=order_rate)

				for pr in receipts:
					self.assertEqual(frappe.db.get_value("Purchase Receipt", pr.name, "per_billed"), 100)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"set_landed_cost_based_on_purchase_invoice_rate": 0}
	)
	def test_receipt_invoice_with_a_rounded_rate_bills_the_order_in_full(self):
		for order_rate, receipt_rate in ((10, 0.83), (20, 1.67)):
			with self.subTest(order_rate=order_rate):
				po = make_order_in_boxes(qty=2, rate=order_rate)
				for posting_time in ("08:00", "10:00"):
					pr = make_receipt_in_stock_uom(po.name, 12, receipt_rate, posting_time)
					make_purchase_invoice(pr.name).submit()

				po.reload()
				self.assertEqual((po.per_billed, po.items[0].billed_amt), (100, order_rate * 2))

		po = make_order_in_boxes(qty=2, rate=0.07)
		pr = make_receipt_in_stock_uom(po.name, 24, 0.01)
		self.assertRaises(
			erpnext.controllers.status_updater.OverAllowanceError, make_purchase_invoice(pr.name).submit
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"set_landed_cost_based_on_purchase_invoice_rate": 0}
	)
	def test_order_invoice_bills_part_of_a_receipt_with_a_low_rate(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12000}])
		po = create_purchase_order(item_code=item.name, qty=2, rate=120, do_not_save=True)
		po.items[0].update({"uom": "Box", "conversion_factor": 12000})
		po.submit()
		pr = make_receipt_in_stock_uom(po.name, 24000, 0.01)
		make_invoice_against_order(po.name, qty=1, rate=120)

		self.assertEqual(frappe.db.get_value("Purchase Receipt", pr.name, "per_billed"), 50)

	def test_over_receipt_allowance_left_after_a_receipt_in_another_uom(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_receipt_from_order,
		)

		po = make_order_in_boxes(qty=2, rate=1200)
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 1)
		frappe.db.set_value("Item", po.items[0].item_code, "over_delivery_receipt_allowance", 50)
		make_receipt_in_stock_uom(po.name, 25, 100)

		pr = make_receipt_from_order(po.name)
		self.assertEqual([(row.qty, row.uom) for row in pr.items], [(11, pr.items[0].stock_uom)])

	def test_order_invoice_received_in_another_uom(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import (
			make_purchase_receipt as make_receipt_from_invoice,
		)

		po = make_order_in_boxes(qty=2, rate=1200)
		pi = make_invoice_against_order(po.name, qty=2, rate=1200)
		pr = make_receipt_from_invoice(pi.name)
		pr.items[0].update({"uom": pr.items[0].stock_uom, "conversion_factor": 1, "qty": 5, "rate": 100})
		pr.items[0].received_qty = 5
		pr.submit()

		pr = make_receipt_from_invoice(pi.name)
		self.assertEqual([(row.qty, row.uom) for row in pr.items], [(19, pr.items[0].stock_uom)])

		pr.submit()
		for doc in (po, pi):
			doc.reload()
			self.assertEqual(doc.per_received, 100)

	def test_only_a_receipt_can_be_invoiced_in_another_uom_than_the_order(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_invoice_from_order,
		)

		po = make_order_in_boxes(qty=2, rate=1200)
		pi = make_invoice_from_order(po.name)
		pi.items[0].update({"uom": pi.items[0].stock_uom, "conversion_factor": 1, "qty": 24, "rate": 100})
		self.assertRaisesRegex(frappe.ValidationError, "must be equal to 'Box'", pi.insert)

		pr = make_receipt_in_stock_uom(po.name, 24, 100)
		make_purchase_invoice(pr.name).submit()
		po.reload()
		self.assertEqual(po.per_billed, 100)

	def test_return_allowed_when_purchase_order_required(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		pr = make_purchase_receipt(qty=4, rate=50)

		with self.change_settings("Buying Settings", {"po_required": "Yes"}):
			pr_return = make_purchase_return(pr.name)
			pr_return.items[0].qty = -1
			pr_return.items[0].received_qty = -1
			pr_return.submit()

		self.assertEqual(pr_return.docstatus, 1)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_fully_returned_row_left_out_of_qty_billing(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		pr = make_purchase_receipt(qty=10, rate=50, do_not_save=True)
		pr.append("items", pr.items[0].as_dict(no_default_fields=True))
		pr.submit()
		returned_row, invoiced_row = pr.items

		pr_return = make_purchase_return(pr.name)
		pr_return.set(
			"items", [row for row in pr_return.items if row.purchase_receipt_item == returned_row.name]
		)
		pr_return.submit()

		pi = make_purchase_invoice(pr.name)
		pi.set("items", [row for row in pi.items if row.pr_detail == invoiced_row.name])
		pi.submit()

		pr.reload()
		self.assertEqual(pr.per_billed, 100)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 0,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_non_updating_debit_note_kept_out_of_amount_billing(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note

		pr = make_purchase_receipt(qty=10, rate=100)
		pi = make_purchase_invoice(pr.name)
		pi.items[0].qty = 6
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -2
		debit_note.update_billed_amount_in_purchase_receipt = 0
		debit_note.submit()

		pi = make_purchase_invoice(pr.name)
		pi.items[0].qty = 5
		self.assertRaisesRegex(frappe.ValidationError, "Cannot overbill", pi.submit)

		pi = make_purchase_invoice(pr.name)
		pi.items[0].qty = 4
		pi.submit()

		pr.reload()
		self.assertEqual(pr.per_billed, 100)

		pi.reload()
		pi.cancel()
		pr.reload()
		self.assertEqual(pr.per_billed, 60)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 0,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_billing_repair_patch_leaves_out_receipt_neutral_debit_notes(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note
		from erpnext.patches.v16_0 import (
			recalculate_purchase_receipt_billing_without_receipt_neutral_debit_notes as repair_patch,
		)

		pr = make_purchase_receipt(qty=10, rate=100)
		# mapped now: once the receipt is fully invoiced, it has nothing left to map
		extra_invoice = make_purchase_invoice(pr.name)
		extra_invoice.items[0].qty = 2
		pi = make_purchase_invoice(pr.name)
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -2
		debit_note.update_billed_amount_in_purchase_receipt = 0
		debit_note.submit()

		# the old rule counted the debit note, so it let 2 more units through
		with self.change_settings("Accounts Settings", {"over_billing_allowance": 20}):
			extra_invoice.submit()

		frappe.db.set_value("Purchase Receipt Item", pr.items[0].name, "billed_amt", 1000)

		repair_patch.execute()

		pr.reload()
		self.assertEqual(pr.items[0].billed_amt, 1200)
		self.assertEqual(pr.per_billed, 100)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 0,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_billing_repair_patch_recalculates_order_billed_receipts(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_purchase_invoice_from_po,
		)
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_purchase_receipt_from_po,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.patches.v16_0 import (
			recalculate_purchase_receipt_billing_without_receipt_neutral_debit_notes as repair_patch,
		)

		po = create_purchase_order(qty=10, rate=100)
		pr = make_purchase_receipt_from_po(po.name)
		pr.submit()

		pi = make_purchase_invoice_from_po(po.name)
		pi.items[0].qty = 6
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -2
		debit_note.update_billed_amount_in_purchase_receipt = 0
		debit_note.submit()

		pi = make_purchase_invoice_from_po(po.name)
		pi.items[0].qty = 2
		pi.submit()

		# as stored by the old rule, which counted the debit note
		frappe.db.set_value("Purchase Receipt Item", pr.items[0].name, "billed_amt", 600)
		frappe.db.set_value("Purchase Receipt", pr.name, "per_billed", 60)

		repair_patch.execute()

		pr.reload()
		self.assertEqual(pr.items[0].billed_amt, 800)
		self.assertEqual(pr.per_billed, 80)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_zero_rate_receipt_billed_by_qty(self):
		pr = make_purchase_receipt(item_code="_Test Non Stock Item", qty=10, rate=0)
		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate = 5
		pi.submit()

		pr.reload()
		self.assertEqual(pr.per_billed, 100)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_non_updating_debit_note_kept_out_of_qty_billing(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note

		pr = make_purchase_receipt(qty=100, rate=50)
		pi = make_purchase_invoice(pr.name)
		pi.items[0].qty = 50
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -20
		debit_note.update_billed_amount_in_purchase_receipt = 0
		debit_note.submit()

		pi = make_purchase_invoice(pr.name)
		pi.items[0].qty = 50
		pi.submit()

		pr.reload()
		self.assertEqual(pr.per_billed, 100)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_receipt_neutral_debit_note_stays_out_of_later_billing(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note

		pr = make_purchase_receipt(qty=10, rate=100)
		pi = make_purchase_invoice(pr.name)
		pi.items[0].qty = 6
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -2
		debit_note.update_billed_amount_in_purchase_receipt = 0
		debit_note.submit()

		pi = make_purchase_invoice(pr.name)
		self.assertEqual(pi.items[0].qty, 4)
		pi.submit()

		pr.reload()
		self.assertEqual(pr.per_billed, 100)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_rate_debit_note_lowers_landed_cost(self):
		pr, pi = make_invoiced_receipt(invoice_rate=120)
		make_debit_note_against_invoice(pi.name, qty=-6, rate=10.5)

		pr.reload()
		self.assertEqual(get_amount_differences([pr]), [57])
		self.assertEqual(pr.per_billed, 100)
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry", {"voucher_no": pr.name, "is_cancelled": 0}, "stock_value_difference"
			),
			657,
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_rate_debit_note_on_part_of_invoiced_qty(self):
		pr, pi = make_invoiced_receipt(invoice_rate=120)
		make_debit_note_against_invoice(pi.name, qty=-2, rate=10.5)

		self.assertEqual(get_amount_differences([pr]), [99])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 0}
	)
	def test_rate_debit_note_leaves_receipt_cost_without_invoice_rate_landed_cost(self):
		pr, pi = make_invoiced_receipt(invoice_rate=100)
		make_debit_note_against_invoice(pi.name, qty=-6, rate=10.5)

		self.assertEqual(get_amount_differences([pr]), [0])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_debit_note_for_returned_goods_keeps_landed_cost(self):
		pr, pi = make_invoiced_receipt(invoice_rate=120)
		make_receipt_return(pr.name, qty=2)
		make_debit_note_against_invoice(pi.name, qty=-2, rate=120)

		self.assertEqual(get_amount_differences([pr]), [120])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_receipt_return_after_debit_note_keeps_landed_cost(self):
		pr, pi = make_invoiced_receipt(invoice_rate=120)
		make_debit_note_against_invoice(pi.name, qty=-2, rate=120)
		make_receipt_return(pr.name, qty=2)

		self.assertEqual(get_amount_differences([pr]), [120])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_debit_note_of_receipt_return_leaves_rate_debit_note_a_rate_change(self):
		pr, pi = make_invoiced_receipt(invoice_rate=120)
		receipt_return = make_receipt_return(pr.name, qty=2)
		make_debit_note_against_invoice(pi.name, qty=-4, rate=10.5)

		return_debit_note = make_purchase_invoice(receipt_return.name)
		return_debit_note.items[0].rate = 120
		return_debit_note.submit()

		self.assertEqual(get_amount_differences([pr]), [78])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_receipt_return_row_without_reference_skips_other_debit_notes(self):
		from erpnext.stock.doctype.purchase_receipt.services.billing_status import (
			get_returned_receipts_with_invoice_debit_notes,
		)

		_, pi = make_invoiced_receipt(invoice_rate=120)
		debit_note = make_debit_note_against_invoice(pi.name, qty=-6, rate=10.5)
		frappe.db.set_value("Purchase Invoice Item", debit_note.items[0].name, "pr_detail", "")

		receipt_return = make_receipt_return(make_purchase_receipt(qty=6, rate=100).name, qty=2)
		frappe.db.set_value(
			"Purchase Receipt Item", receipt_return.items[0].name, "purchase_receipt_item", ""
		)

		self.assertEqual(get_returned_receipts_with_invoice_debit_notes([receipt_return.name]), [])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_landed_cost_takes_order_invoices_oldest_first(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		po = create_purchase_order(qty=100, rate=50)
		receipts = make_receipts_against_order(po.name, ((60, "08:00"), (40, "10:00")))

		make_invoice_against_order(po.name, qty=60, rate=70)
		self.assertEqual(get_amount_differences(receipts), [1200, 0])

		make_invoice_against_order(po.name, qty=40, rate=55)
		self.assertEqual(get_amount_differences(receipts), [1200, 200])

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"allow_multiple_items": 1,
		},
	)
	def test_landed_cost_takes_invoice_rows_in_order(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_purchase_invoice_from_po,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		po = create_purchase_order(qty=100, rate=50)
		receipts = make_receipts_against_order(po.name, ((60, "08:00"), (40, "10:00")))

		pi = make_purchase_invoice_from_po(po.name)
		pi.append("items", pi.items[0].as_dict(no_default_fields=True))
		pi.items[0].qty = 60
		pi.items[0].rate = 70
		pi.items[1].qty = 40
		pi.items[1].rate = 55
		pi.submit()

		self.assertEqual(get_amount_differences(receipts), [1200, 200])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_non_updating_order_debit_note_kept_out_of_invoice_split(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_purchase_invoice_from_po,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.doctype.purchase_receipt.services.billing_status import update_billing_percentage

		po = create_purchase_order(qty=100, rate=50)
		(pr,) = make_receipts_against_order(po.name, ((100, "08:00"),))
		pi = make_purchase_invoice_from_po(po.name)
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -20
		debit_note.update_billed_amount_in_purchase_receipt = 0
		debit_note.submit()

		update_billing_percentage(frappe.get_doc("Purchase Receipt", pr.name))
		pr.reload()
		self.assertEqual(pr.per_billed, 100)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_unlinked_order_debit_note_takes_back_newest_invoice_qty(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_purchase_invoice_from_po,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		po = create_purchase_order(qty=100, rate=50)
		receipts = make_receipts_against_order(po.name, ((60, "08:00"), (40, "10:00")))
		pi = make_purchase_invoice_from_po(po.name)
		pi.submit()

		debit_note = frappe.copy_doc(pi)
		debit_note.is_return = 1
		debit_note.items[0].qty = -40
		debit_note.submit()

		for pr in receipts:
			pr.reload()

		self.assertEqual([pr.per_billed for pr in receipts], [100, 0])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_unlinked_order_debit_note_takes_back_its_own_value(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_purchase_invoice_from_po,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		po = create_purchase_order(qty=100, rate=50)
		receipts = make_receipts_against_order(po.name, ((100, "08:00"),))
		pi = make_purchase_invoice_from_po(po.name)
		pi.submit()

		debit_note = frappe.copy_doc(pi)
		debit_note.is_return = 1
		debit_note.items[0].qty = -20
		debit_note.items[0].rate = 60
		debit_note.submit()

		self.assertEqual(get_amount_differences(receipts), [-250])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_landed_cost_refreshed_on_receipt_whose_share_moved(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		po = create_purchase_order(qty=100, rate=50)
		receipts = make_receipts_against_order(po.name, ((60, "08:00"), (40, "10:00")))

		pi = make_purchase_invoice(receipts[0].name)
		pi.items[0].qty = 1
		pi.submit()
		make_invoice_against_order(po.name, qty=69, rate=40)

		second_row = receipts[1].items[0].name
		self.assertEqual(frappe.db.get_value("Purchase Receipt Item", second_row, "billed_amt"), 0)
		self.assertEqual(
			frappe.db.get_value(
				"Purchase Receipt Item", second_row, "amount_difference_with_purchase_invoice"
			),
			-400,
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_invoice_refresh_leaves_unchanged_receipt_alone(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		po = create_purchase_order(qty=100, rate=50)
		receipts = make_receipts_against_order(po.name, ((60, "08:00"), (40, "10:00")))
		untouched_modified = frappe.db.get_value("Purchase Receipt", receipts[1].name, "modified")

		make_invoice_against_order(po.name, qty=60, rate=50)

		self.assertEqual(frappe.db.get_value("Purchase Receipt", receipts[0].name, "per_billed"), 100)
		self.assertEqual(
			frappe.db.get_value("Purchase Receipt", receipts[1].name, "modified"), untouched_modified
		)

	def test_serial_no_against_purchase_receipt(self):
		item_code = "Test Manual Created Serial No"
		if not frappe.db.exists("Item", item_code):
			make_item(item_code, dict(has_serial_no=1))

		serial_no = ["12903812901"]
		if not frappe.db.exists("Serial No", {"item_code": item_code, "serial_no": serial_no[0]}):
			frappe.get_doc(
				{
					"doctype": "Serial No",
					"item_code": item_code,
					"serial_no": serial_no[0],
					"company": "_Test Company",
				}
			).insert()

		pr_doc = make_purchase_receipt(
			item_code=item_code, qty=1, serial_no="\n".join(serial_no), use_serial_batch_fields=1
		)
		pr_doc.load_from_db()

		bundle_id = pr_doc.items[0].serial_and_batch_bundle
		self.assertEqual(serial_no[0], get_serial_numbers_from_bundle(bundle_id)[0])

		voucher_no = frappe.db.get_value("Serial and Batch Bundle", bundle_id, "voucher_no")

		self.assertEqual(voucher_no, pr_doc.name)
		pr_doc.cancel()

		# check for the auto created serial nos
		item_code = "Test Auto Created Serial No"
		if not frappe.db.exists("Item", item_code):
			make_item(item_code, dict(has_serial_no=1, serial_no_series="KLJL.###"))

		new_pr_doc = make_purchase_receipt(item_code=item_code, qty=1)
		new_pr_doc.load_from_db()

		bundle_id = new_pr_doc.items[0].serial_and_batch_bundle
		serial_no = get_serial_numbers_from_bundle(bundle_id)[0]
		self.assertTrue(serial_no)

		voucher_no = frappe.db.get_value("Serial and Batch Bundle", bundle_id, "voucher_no")

		self.assertEqual(voucher_no, new_pr_doc.name)

		new_pr_doc.cancel()

	def test_auto_asset_creation(self):
		asset_item = "Test Asset Item"

		if not frappe.db.exists("Item", asset_item):
			asset_category = frappe.get_all("Asset Category")

			if asset_category:
				asset_category = asset_category[0].name

			if not asset_category:
				doc = frappe.get_doc(
					{
						"doctype": "Asset Category",
						"asset_category_name": "Test Asset Category",
						"depreciation_method": "Straight Line",
						"total_number_of_depreciations": 12,
						"frequency_of_depreciation": 1,
						"accounts": [
							{
								"company_name": "_Test Company",
								"fixed_asset_account": "_Test Fixed Asset - _TC",
								"accumulated_depreciation_account": "_Test Accumulated Depreciations - _TC",
								"depreciation_expense_account": "_Test Depreciations - _TC",
							}
						],
					}
				).insert()

				asset_category = doc.name

			item_data = make_item(
				asset_item,
				{
					"is_stock_item": 0,
					"stock_uom": "Box",
					"is_fixed_asset": 1,
					"auto_create_assets": 1,
					"asset_category": asset_category,
					"asset_naming_series": "ABC.###",
				},
			)
			asset_item = item_data.item_code

		pr = make_purchase_receipt(item_code=asset_item, qty=3)
		assets = frappe.db.get_all("Asset", filters={"purchase_receipt": pr.name})

		self.assertEqual(len(assets), 3)

		location = frappe.db.get_value("Asset", assets[0].name, "location")
		self.assertEqual(location, "Test Location")

		pr.cancel()

	@ERPNextTestSuite.change_settings("Buying Settings", {"set_valuation_rate_for_rejected_materials": 1})
	def test_rejected_qty_of_fixed_asset_item_with_rejected_materials_valued(self):
		from erpnext.assets.doctype.asset.test_asset import create_fixed_asset_item

		asset_item = create_fixed_asset_item().name
		pr = make_purchase_receipt(item_code=asset_item, qty=2, rejected_qty=1, rate=100)

		gl_entries = get_gl_entries("Purchase Receipt", pr.name)
		self.assertEqual(sum(entry.debit for entry in gl_entries), 200)
		self.assertEqual(sum(entry.credit for entry in gl_entries), 200)

	def test_purchase_return_with_submitted_asset(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		pr = make_purchase_receipt(item_code="Test Asset Item", qty=1)

		asset = frappe.get_doc("Asset", {"purchase_receipt": pr.name})
		asset.available_for_use_date = frappe.utils.nowdate()
		asset.net_purchase_amount = 50.0
		asset.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 10,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 3,
				"frequency_of_depreciation": 1,
			},
		)
		asset.submit()

		pr_return = make_purchase_return(pr.name)
		self.assertRaises(frappe.exceptions.ValidationError, pr_return.submit)

		asset.load_from_db()
		asset.cancel()

		pr_return.submit()

		pr_return.cancel()
		pr.load_from_db()
		pr.cancel()

	def test_purchase_receipt_cost_center(self):
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center

		cost_center = "_Test Cost Center for BS Account - TCP1"
		create_cost_center(
			cost_center_name="_Test Cost Center for BS Account",
			company="_Test Company with perpetual inventory",
		)

		pr = make_purchase_receipt(
			cost_center=cost_center,
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)

		stock_in_hand_account = get_inventory_account(pr.company, pr.get("items")[0].warehouse)
		gl_entries = get_gl_entries("Purchase Receipt", pr.name)

		self.assertTrue(gl_entries)

		expected_values = {
			"Stock Received But Not Billed - TCP1": {"cost_center": cost_center},
			stock_in_hand_account: {"cost_center": cost_center},
		}
		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_values[gle.account]["cost_center"], gle.cost_center)

		pr.cancel()

	def test_purchase_receipt_cost_center_with_balance_sheet_account(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)

		stock_in_hand_account = get_inventory_account(pr.company, pr.get("items")[0].warehouse)
		gl_entries = get_gl_entries("Purchase Receipt", pr.name)

		self.assertTrue(gl_entries)
		cost_center = pr.get("items")[0].cost_center

		expected_values = {
			"Stock Received But Not Billed - TCP1": {"cost_center": cost_center},
			stock_in_hand_account: {"cost_center": cost_center},
		}
		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_values[gle.account]["cost_center"], gle.cost_center)

		pr.cancel()

	def test_make_purchase_invoice_from_pr_for_returned_qty(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import (
			create_pr_against_po,
			create_purchase_order,
		)

		frappe.db.set_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", 0)

		po = create_purchase_order()
		pr = create_pr_against_po(po.name)

		pr1 = make_purchase_receipt(qty=-1, is_return=1, return_against=pr.name, do_not_submit=True)
		pr1.items[0].purchase_order = po.name
		pr1.items[0].purchase_order_item = po.items[0].name
		pr1.items[0].purchase_receipt_item = pr.items[0].name
		pr1.submit()

		pi1 = make_purchase_invoice(pr.name)
		self.assertEqual(pi1.items[0].qty, 3)

		pr1.cancel()
		pr.reload()
		pr.cancel()
		po.reload()
		po.cancel()

	def test_make_purchase_invoice_from_pr_with_returned_qty_duplicate_items(self):
		frappe.db.set_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", 0)
		pr1 = make_purchase_receipt(qty=8, do_not_submit=True)
		pr1.append(
			"items",
			{
				"item_code": "_Test Item",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"received_qty": 1,
				"rate": 100,
				"conversion_factor": 1.0,
			},
		)
		pr1.submit()

		pi1 = make_purchase_invoice(pr1.name)
		pi1.items[0].qty = 4
		pi1.items.pop(1)
		pi1.save()
		pi1.submit()

		pr2 = make_purchase_receipt(qty=-2, is_return=1, return_against=pr1.name, do_not_submit=True)
		pr2.items[0].purchase_receipt_item = pr1.items[0].name
		pr2.submit()

		pi2 = make_purchase_invoice(pr1.name)
		self.assertEqual(pi2.items[0].qty, 2)
		self.assertEqual(pi2.items[1].qty, 1)

		pr2.cancel()
		pi1.cancel()
		pr1.reload()
		pr1.cancel()

	def test_stock_transfer_from_purchase_receipt(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		pr1 = make_purchase_receipt(
			warehouse="Stores - TCP1", company="_Test Company with perpetual inventory"
		)

		dn1 = create_delivery_note(
			item_code=pr1.items[0].item_code,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=5,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
		)

		pr = make_inter_company_purchase_receipt(dn1.name)
		pr.items[0].from_warehouse = "Work In Progress - TCP1"
		pr.items[0].warehouse = "Stores - TCP1"
		pr.submit()

		gl_entries = get_gl_entries("Purchase Receipt", pr.name)
		sl_entries = get_sl_entries("Purchase Receipt", pr.name)

		self.assertFalse(gl_entries)

		expected_sle = {"Work In Progress - TCP1": -5, "Stores - TCP1": 5}

		for sle in sl_entries:
			self.assertEqual(expected_sle[sle.warehouse], sle.actual_qty)

	def test_internal_transfer_fifo_matches_transit_rate_after_repost(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		company = "_Test Company with perpetual inventory"
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		with self.change_settings("Stock Settings", allow_internal_transfer_at_arms_length_price=1):
			make_stock_entry(item_code=item, target="Work In Progress - TCP1", qty=75, basic_rate=0.61)
			make_stock_entry(item_code=item, target="Work In Progress - TCP1", qty=2500, basic_rate=0.85)
			make_stock_entry(item_code=item, target="Stores - TCP1", qty=375, basic_rate=0.7636)
			dn = create_delivery_note(
				item_code=item,
				company=company,
				customer="_Test Internal Customer 2",
				cost_center="Main - TCP1",
				expense_account="Cost of Goods Sold - TCP1",
				qty=375,
				rate=0.89,
				warehouse="Stores - TCP1",
				target_warehouse="Work In Progress - TCP1",
			)
			pr = make_inter_company_purchase_receipt(dn.name)
			pr.items[0].from_warehouse = "Work In Progress - TCP1"
			pr.items[0].warehouse = "Finished Goods - TCP1"
			pr.submit()

			for run in range(3):
				if run:
					repost = frappe.get_doc(
						{
							"doctype": "Repost Item Valuation",
							"based_on": "Transaction",
							"voucher_type": "Delivery Note",
							"voucher_no": dn.name,
							"posting_date": dn.posting_date,
							"posting_time": dn.posting_time,
							"company": company,
						}
					)
					repost.submit()
					self.assertEqual(repost.status, "Completed")

				ledger = frappe.get_all(
					"Stock Ledger Entry",
					filters={"item_code": item, "voucher_no": ("in", [dn.name, pr.name]), "is_cancelled": 0},
					fields=["voucher_type", "warehouse", "stock_value_difference", "stock_queue"],
				)
				self.assertEqual(
					{(row.voucher_type, row.warehouse): row.stock_value_difference for row in ledger},
					{
						("Delivery Note", "Stores - TCP1"): -286.35,
						("Delivery Note", "Work In Progress - TCP1"): 286.35,
						("Purchase Receipt", "Work In Progress - TCP1"): -286.35,
						("Purchase Receipt", "Finished Goods - TCP1"): 286.35,
					},
				)
				transit = next(
					row
					for row in ledger
					if row.voucher_type == "Purchase Receipt" and row.warehouse == "Work In Progress - TCP1"
				)
				self.assertEqual(frappe.parse_json(transit.stock_queue), [[75.0, 0.61], [2500.0, 0.85]])
				self.assertFalse(get_gl_entries("Purchase Receipt", pr.name, skip_cancelled=True))

	def test_internal_transfer_on_half_cent_moves_no_value(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		make_stock_entry(item_code=item, target="Stores - TCP1", qty=2, basic_rate=10.005)

		dn = create_delivery_note(
			item_code=item,
			company="_Test Company with perpetual inventory",
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=1,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
		)
		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].from_warehouse = "Work In Progress - TCP1"
		pr.items[0].warehouse = "Finished Goods - TCP1"
		pr.submit()

		ledger = {
			(row.voucher_type, row.warehouse): row.stock_value_difference
			for row in frappe.get_all(
				"Stock Ledger Entry",
				filters={"item_code": item, "voucher_no": ("in", [dn.name, pr.name]), "is_cancelled": 0},
				fields=["voucher_type", "warehouse", "stock_value_difference"],
			)
		}
		self.assertEqual(
			ledger,
			{
				("Delivery Note", "Stores - TCP1"): -10.01,
				("Delivery Note", "Work In Progress - TCP1"): 10.01,
				("Purchase Receipt", "Work In Progress - TCP1"): -10.01,
				("Purchase Receipt", "Finished Goods - TCP1"): 10.01,
			},
		)

	def test_internal_transfer_receipt_cannot_be_posted_before_delivery(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item,
			target="Stores - TCP1",
			qty=7,
			basic_rate=13.37,
			posting_date=add_days(today(), -3),
		)
		dn = create_delivery_note(
			item_code=item,
			company="_Test Company with perpetual inventory",
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=3,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			posting_date=add_days(today(), -1),
			posting_time="10:30:00",
		)
		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = "Finished Goods - TCP1"
		pr.update({"set_posting_time": 1, "posting_date": dn.posting_date, "posting_time": "10:29:59"})
		self.assertRaisesRegex(frappe.ValidationError, "cannot be before", pr.save)

		# received at the same time as the delivery
		pr.posting_time = "10:30:00"
		pr.submit()
		self.assertEqual(pr.items[0].valuation_rate, 13.37)

	def test_get_items_from_internal_delivery_note(self):
		from frappe.model.mapper import map_docs

		from erpnext.controllers.queries import get_delivery_notes_to_be_received
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		pr1 = make_purchase_receipt(warehouse="Stores - TCP1", company=company)

		dn = create_delivery_note(
			item_code=pr1.items[0].item_code,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=5,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
		)

		# 1. Test get_delivery_notes_to_be_received query finds the submitted internal Delivery Note
		results = get_delivery_notes_to_be_received(
			doctype="Delivery Note",
			txt="",
			searchfield="name",
			start=0,
			page_len=20,
			filters={"company": company},
			as_dict=True,
		)
		matching_dns = [d.name for d in results if d.name == dn.name]
		self.assertTrue(matching_dns, f"Delivery Note {dn.name} was not returned by query")

		# 2. Test mapping items from Delivery Note to Purchase Receipt
		target_pr = make_inter_company_purchase_receipt(dn.name)
		self.assertEqual(len(target_pr.items), 1)
		self.assertEqual(target_pr.inter_company_reference, dn.name)
		self.assertEqual(target_pr.items[0].qty, 5)
		self.assertEqual(target_pr.items[0].delivery_note_item, dn.items[0].name)
		self.assertEqual(target_pr.items[0].from_warehouse, "Work In Progress - TCP1")

		# the Get Items From dialog maps through map_docs and always sends args
		dialog_pr = map_docs(
			"erpnext.stock.doctype.delivery_note.mapper.make_inter_company_purchase_receipt",
			frappe.as_json([dn.name]),
			frappe.as_json({"doctype": "Purchase Receipt", "company": company}),
			frappe.as_json({"supplier": target_pr.supplier, "filtered_children": []}),
		)
		self.assertEqual([d.delivery_note_item for d in dialog_pr.items], [dn.items[0].name])

		# 3. Test deduplication / idempotency when called on target_doc with already mapped rows
		target_pr_updated = make_inter_company_purchase_receipt(dn.name, target_pr)
		self.assertEqual(len(target_pr_updated.items), 1, "Duplicate items were appended when re-mapping")

		# rejected qty is received as well, so re-mapping must not add it again
		target_pr.items[0].qty = 3
		target_pr.items[0].rejected_qty = 2
		target_pr_updated = make_inter_company_purchase_receipt(dn.name, target_pr)
		self.assertEqual(len(target_pr_updated.items), 1, "Rejected qty was mapped again")

		# the draft row may be in another uom, so compare in stock units
		target_pr.items[0].update({"qty": 1, "rejected_qty": 0, "conversion_factor": 5})
		target_pr_updated = make_inter_company_purchase_receipt(dn.name, target_pr)
		self.assertEqual(len(target_pr_updated.items), 1, "Qty in another uom was mapped again")

		# 4. Test the search can be narrowed to the Delivery Note already linked to the Purchase Receipt
		results = get_delivery_notes_to_be_received(
			"Delivery Note", "", "name", 0, 20, {"company": company, "delivery_note": dn.name}, as_dict=True
		)
		self.assertEqual([d.name for d in results], [dn.name])

		# 5. Test rejection of multiple delivery notes
		target_pr.inter_company_reference = "OTHER-DN-00001"
		self.assertRaises(frappe.ValidationError, make_inter_company_purchase_receipt, dn.name, target_pr)

		dn.cancel()
		pr1.cancel()

	def test_stock_user_can_save_purchase_receipt(self):
		from erpnext.buying.test_utils import create_user_with_roles

		user = create_user_with_roles("pr-stock-user@example.com", "Stock User").name
		with self.set_user(user):
			pr = make_purchase_receipt(do_not_submit=True)

		self.assertTrue(pr.name)

	def test_purchase_user_can_submit_receipt_of_an_item_that_auto_creates_batches(self):
		from erpnext.buying.test_utils import create_user_with_roles

		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PUAB-.#####",
			}
		).name
		user = create_user_with_roles("pr-purchase-user@example.com", "Purchase User").name
		with self.set_user(user):
			pr = make_purchase_receipt(item_code=item, qty=1)

		self.assertTrue(get_batch_from_bundle(pr.items[0].serial_and_batch_bundle))

	def test_warehouse_restricted_user_gets_items_from_internal_delivery_note(self):
		from frappe.permissions import add_user_permission

		from erpnext.buying.test_utils import create_user_with_roles
		from erpnext.controllers.queries import get_delivery_notes_to_be_received
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		company = "_Test Company with perpetual inventory"
		pr = make_purchase_receipt(warehouse="Stores - TCP1", company=company)
		dn = create_delivery_note(
			item_code=pr.items[0].item_code,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=5,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
		)

		receiver = create_user_with_roles("internal-receiver@example.com", "Purchase User").name
		add_user_permission("Warehouse", "Work In Progress - TCP1", receiver)
		add_user_permission("Company", company, receiver)
		outsider = create_user_with_roles("internal-outsider@example.com", "Purchase User").name
		add_user_permission("Warehouse", "Finished Goods - TCP1", outsider)

		def search():
			results = get_delivery_notes_to_be_received(
				"Delivery Note", "", "name", 0, 20, {"company": company}, as_dict=True
			)
			return [d.name for d in results]

		# the receiver cannot read the DN (source warehouse restricted) but can receive into its target
		with self.set_user(receiver):
			self.assertFalse(frappe.has_permission("Delivery Note", "read", dn))
			self.assertIn(dn.name, search())
			receipt = make_inter_company_purchase_receipt(dn.name)
			self.assertEqual(receipt.inter_company_reference, dn.name)
			self.assertEqual(receipt.items[0].delivery_note_item, dn.items[0].name)

		with self.set_user(outsider):
			self.assertNotIn(dn.name, search())
			self.assertRaises(frappe.PermissionError, make_inter_company_purchase_receipt, dn.name)

		# the mapped receipt's internal supplier must be allowed too
		other_supplier_user = create_user_with_roles(
			"internal-other-supplier@example.com", "Purchase User"
		).name
		add_user_permission("Supplier", "_Test Supplier", other_supplier_user)
		with self.set_user(other_supplier_user):
			self.assertNotIn(dn.name, search())
			self.assertRaises(frappe.PermissionError, make_inter_company_purchase_receipt, dn.name)

		# a DN that also sends rows to a warehouse the receiver is not allowed is not offered
		other_item = make_item(properties={"is_stock_item": 1}).name
		make_purchase_receipt(item_code=dn.items[0].item_code, warehouse="Stores - TCP1", company=company)
		make_purchase_receipt(item_code=other_item, warehouse="Stores - TCP1", company=company)
		mixed_dn = create_delivery_note(
			item_code=dn.items[0].item_code,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=2,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			do_not_submit=True,
		)
		other_row = frappe.copy_doc(mixed_dn.items[0])
		other_row.update({"item_code": other_item, "target_warehouse": "Finished Goods - TCP1"})
		mixed_dn.append("items", other_row)
		mixed_dn.submit()

		with self.set_user(receiver):
			self.assertNotIn(mixed_dn.name, search())
			self.assertRaises(frappe.PermissionError, make_inter_company_purchase_receipt, mixed_dn.name)
			self.assertRaises(
				frappe.PermissionError,
				get_delivery_notes_to_be_received,
				"Delivery Note",
				"",
				"name",
				0,
				20,
				{"company": "_Test Company"},
			)

		# strict user permissions must not reject the search for its empty warehouse fields
		with self.change_settings("System Settings", {"apply_strict_user_permissions": 1}):
			with self.set_user(receiver):
				self.assertIn(dn.name, search())

	def test_internal_receipt_in_another_uom_marks_delivery_note_received(self):
		from erpnext.controllers.queries import get_delivery_notes_to_be_received
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		company = "_Test Company with perpetual inventory"
		frappe.get_doc({"doctype": "UOM", "uom_name": "_Test Box"}).insert(ignore_if_duplicate=True)
		box = [{"uom": "_Test Box", "conversion_factor": 5}]
		item = make_item(properties={"is_stock_item": 1}, uoms=box).name
		component = make_item(properties={"is_stock_item": 1}, uoms=box).name
		bundle_item = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle_item, [component], qty=2)
		for item_code in (item, component):
			make_purchase_receipt(item_code=item_code, warehouse="Stores - TCP1", company=company, qty=10)

		def receive_in_boxes(item_code, qty, boxes):
			dn = create_delivery_note(
				item_code=item_code,
				company=company,
				customer="_Test Internal Customer 2",
				cost_center="Main - TCP1",
				expense_account="Cost of Goods Sold - TCP1",
				qty=qty,
				rate=500,
				warehouse="Stores - TCP1",
				target_warehouse="Work In Progress - TCP1",
			)
			receipt = make_inter_company_purchase_receipt(dn.name)
			receipt.items[0].update(
				{"uom": "_Test Box", "conversion_factor": 5, "qty": boxes, "warehouse": "Stores - TCP1"}
			)
			receipt.submit()
			return dn

		item_dn = receive_in_boxes(item, 5, 1)
		bundle_dn = receive_in_boxes(bundle_item, 5, 2)

		self.assertEqual(frappe.db.get_value("Delivery Note Item", item_dn.items[0].name, "received_qty"), 5)
		self.assertEqual(
			frappe.db.get_value("Packed Item", bundle_dn.packed_items[0].name, "received_qty"), 10
		)

		results = get_delivery_notes_to_be_received(
			"Delivery Note", "", "name", 0, 50, {"company": company}, as_dict=True
		)
		self.assertNotIn(item_dn.name, [d.name for d in results])
		self.assertNotIn(bundle_dn.name, [d.name for d in results])

	def test_internal_delivery_note_search_skips_received_bundles(self):
		from erpnext.controllers.queries import get_delivery_notes_to_be_received
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.delivery_note.mapper import (
			make_inter_company_purchase_receipt,
			make_sales_return,
		)
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		company = "_Test Company with perpetual inventory"
		component = make_item(properties={"is_stock_item": 1}).name
		bundle_item = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle_item, [component], qty=2)
		make_purchase_receipt(item_code=component, warehouse="Stores - TCP1", company=company, qty=20)

		def make_bundle_dn():
			return create_delivery_note(
				item_code=bundle_item,
				company=company,
				customer="_Test Internal Customer 2",
				cost_center="Main - TCP1",
				expense_account="Cost of Goods Sold - TCP1",
				qty=3,
				rate=500,
				warehouse="Stores - TCP1",
				target_warehouse="Work In Progress - TCP1",
			)

		def search():
			results = get_delivery_notes_to_be_received(
				"Delivery Note", "", "name", 0, 50, {"company": company}, as_dict=True
			)
			return [d.name for d in results]

		received_dn = make_bundle_dn()
		self.assertIn(received_dn.name, search())
		receipt = make_inter_company_purchase_receipt(received_dn.name)
		receipt.items[0].warehouse = "Stores - TCP1"
		receipt.submit()
		self.assertNotIn(received_dn.name, search())

		returned_dn = make_bundle_dn()
		sales_return = make_sales_return(returned_dn.name).insert()
		# reload so the return's status updater sees is_return
		frappe.get_doc("Delivery Note", sales_return.name).submit()
		self.assertNotIn(returned_dn.name, search())

	def test_valuation_spreads_over_the_stock_qty_the_ledger_posts(self):
		frappe.get_doc({"doctype": "UOM", "uom_name": "_Test Lb"}).insert(ignore_if_duplicate=True)
		item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "Kg"},
			uoms=[{"uom": "_Test Lb", "conversion_factor": 0.4536}],
		).name
		pr = make_purchase_receipt(
			item_code=item,
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			qty=7,
			rate=12.34,
			do_not_save=True,
		)
		pr.items[0].update({"uom": "_Test Lb", "conversion_factor": 0.4536, "cost_center": "Main - TCP1"})
		pr.submit()

		stock_value = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": pr.name, "is_cancelled": 0}, "stock_value_difference"
		)
		self.assertEqual(stock_value, pr.items[0].base_net_amount)

	def test_inter_company_purchase_receipt_does_not_inherit_party_fields(self):
		"""
		Party-derived fields on DN (from Customer) must not leak into the mapped PR.
		"""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		dn = create_delivery_note(
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=1,
			rate=100,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			do_not_submit=True,
		)
		# Stamp customer-side party fields onto the DN
		dn.tax_category = "_Test Tax Category 2"
		dn.language = "ar"
		dn.submit()

		pr = make_inter_company_purchase_receipt(dn.name)

		supplier = frappe.get_doc("Supplier", "_Test Internal Supplier 2")
		self.assertEqual(pr.tax_category or None, supplier.tax_category or None)
		self.assertEqual(pr.language or None, supplier.language or None)

	def test_inter_company_purchase_receipt_drops_selling_only_terms(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		frappe.get_doc(
			doctype="Terms and Conditions", title="_Test Sell Only Terms", selling=1, buying=0, terms="Net 30"
		).insert()
		dn = create_delivery_note(
			company="_Test Company with perpetual inventory",
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=1,
			rate=100,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			do_not_submit=True,
		)
		dn.tc_name = "_Test Sell Only Terms"
		dn.submit()

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].from_warehouse = "Work In Progress - TCP1"
		pr.items[0].warehouse = "Stores - TCP1"
		pr.insert()

		self.assertFalse(pr.tc_name)
		self.assertFalse(pr.terms)

	def test_purchase_invoice_from_internal_receipt_links_its_sales_invoice(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import setup_accounts
		from erpnext.stock.doctype.delivery_note.mapper import (
			make_inter_company_purchase_receipt,
			make_sales_invoice,
		)
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		setup_accounts()
		company = "_Test Company with perpetual inventory"
		receipt = make_purchase_receipt(warehouse="Stores - TCP1", company=company, qty=5)
		dn = create_delivery_note(
			item_code=receipt.items[0].item_code,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=5,
			rate=100,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
		)
		si = make_sales_invoice(dn.name)
		si.submit()

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].update({"from_warehouse": "Work In Progress - TCP1", "warehouse": "Stores - TCP1"})
		pr.submit()

		pi = make_purchase_invoice(pr.name)
		pi.submit()

		self.assertEqual(pi.inter_company_invoice_reference, si.name)
		self.assertEqual(pi.items[0].sales_invoice_item, si.items[0].name)
		self.assertEqual(frappe.db.get_value("Purchase Receipt", pr.name, "per_billed"), 100)

	def test_inter_company_receipt_keeps_delivered_batches(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		dn = make_inter_company_delivery_note(stock=[(5, 100)])
		batch_no = get_batch_from_bundle(dn.items[0].serial_and_batch_bundle)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].update(
			{
				"warehouse": "Stores - _TC",
				"rejected_warehouse": create_warehouse("_Test Rejected", company="_Test Company"),
				"qty": 3,
				"rejected_qty": 2,
				"received_qty": 5,
			}
		)
		pr.insert()
		# the package follows a later change of the rejected warehouse and qty
		rejected_warehouse = create_warehouse("_Test Rejected Two", company="_Test Company")
		pr.items[0].update({"rejected_warehouse": rejected_warehouse, "qty": 2, "rejected_qty": 3})
		pr.save()
		pr.submit()

		for bundle, warehouse, qty in (
			(pr.items[0].serial_and_batch_bundle, "Stores - _TC", 2),
			(pr.items[0].rejected_serial_and_batch_bundle, rejected_warehouse, 3),
		):
			package = frappe.get_doc("Serial and Batch Bundle", bundle)
			self.assertEqual((package.warehouse, package.company), (warehouse, "_Test Company"))
			self.assertEqual([(d.batch_no, d.qty) for d in package.entries], [(batch_no, qty)])

	def test_inter_company_receipt_values_delivered_batches_at_receipt_rate(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		dn = make_inter_company_delivery_note(stock=[(3, 100), (2, 120)])
		delivered = frappe.get_doc("Serial and Batch Bundle", dn.items[0].serial_and_batch_bundle)
		self.assertEqual(len(delivered.entries), 2)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = "_Test Warehouse - _TC"
		pr.insert()
		# the package follows a later change of the accepted warehouse
		pr.items[0].warehouse = "Stores - _TC"
		pr.save()
		pr.submit()

		package = frappe.get_doc("Serial and Batch Bundle", pr.items[0].serial_and_batch_bundle)
		self.assertEqual((package.warehouse, package.company), ("Stores - _TC", "_Test Company"))
		self.assertEqual(
			sorted((d.batch_no, d.qty) for d in package.entries),
			sorted((d.batch_no, abs(d.qty)) for d in delivered.entries),
		)
		self.assertEqual({d.incoming_rate for d in package.entries}, {500})

		sle = frappe.get_value(
			"Stock Ledger Entry",
			{"voucher_no": pr.name, "is_cancelled": 0},
			["warehouse", "actual_qty", "stock_value_difference"],
			as_dict=True,
		)
		self.assertEqual(
			(sle.warehouse, sle.actual_qty, sle.stock_value_difference), ("Stores - _TC", 5, 2500)
		)

	def test_inter_company_receipt_keeps_picked_batches_when_warehouse_changes(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		dn = make_inter_company_delivery_note(stock=[(3, 100), (2, 120)])
		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = "_Test Warehouse - _TC"
		pr.insert()
		# a partial receipt picks 1 of the first batch and all of the second
		package = frappe.get_doc("Serial and Batch Bundle", pr.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Serial and Batch Entry", package.entries[0].name, "qty", 1)
		picked = [(package.entries[0].batch_no, 1), (package.entries[1].batch_no, package.entries[1].qty)]

		pr.items[0].update({"warehouse": "Stores - _TC", "qty": 3, "received_qty": 3})
		pr.save()

		package = frappe.get_doc("Serial and Batch Bundle", pr.items[0].serial_and_batch_bundle)
		self.assertEqual(package.warehouse, "Stores - _TC")
		self.assertEqual([(d.batch_no, d.qty) for d in package.entries], picked)

	def test_lcv_for_internal_transfer(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		item_code = make_item(
			"Test Item For LCV in Internal Transfer",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_naming_series": "TEST-SBATCH.###"},
		).name

		pr1 = make_purchase_receipt(
			item_code=item_code,
			qty=10,
			rate=100,
			warehouse="Stores - TCP1",
			company="_Test Company with perpetual inventory",
		)

		dn1 = create_delivery_note(
			item_code=pr1.items[0].item_code,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
		)

		pr = make_inter_company_purchase_receipt(dn1.name)
		pr.items[0].from_warehouse = "Work In Progress - TCP1"
		pr.items[0].warehouse = "Stores - TCP1"
		pr.submit()

		sle_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			fields=["serial_and_batch_bundle", "actual_qty"],
		)
		self.assertEqual(len(sle_entries), 2)

		inward_sabb = frappe.get_all(
			"Serial and Batch Bundle",
			filters={
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"total_qty": (">", 0),
				"docstatus": 1,
			},
			pluck="name",
		)
		self.assertEqual(len(inward_sabb), 1)

		original_cost = frappe.db.get_value("Serial and Batch Bundle", inward_sabb[0], "total_amount")

		make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=100,
			distribute_charges_based_on="Qty",
			expense_account="Expenses Included In Valuation - TCP1",
		)

		sle_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "is_cancelled": 0},
			fields=["serial_and_batch_bundle", "actual_qty"],
		)
		self.assertEqual(len(sle_entries), 2)

		new_inward_sabb = frappe.get_all(
			"Serial and Batch Bundle",
			filters={
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"total_qty": (">", 0),
				"docstatus": 1,
			},
			pluck="name",
		)
		self.assertEqual(len(new_inward_sabb), 1)

		new_cost = frappe.db.get_value("Serial and Batch Bundle", new_inward_sabb[0], "total_amount")
		self.assertEqual(new_cost, original_cost + 100)

		self.assertEqual(new_inward_sabb[0], inward_sabb[0])

	def test_stock_transfer_from_purchase_receipt_with_valuation(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.get_item_details import _get_valuation_rate
		from erpnext.stock.utils import get_stock_balance

		frappe.db.set_value("Account", "_Test Account Stock In Hand - TCP1", "account_type", "Stock")
		create_warehouse(
			"_Test Warehouse for Valuation",
			company="_Test Company with perpetual inventory",
			properties={"account": "_Test Account Stock In Hand - TCP1"},
		)

		pr1 = make_purchase_receipt(
			warehouse="Stores - TCP1",
			company="_Test Company with perpetual inventory",
		)

		if (
			_get_valuation_rate(
				pr1.items[0].item_code, "_Test Company with perpetual inventory", warehouse="Stores - TCP1"
			)
			!= 50
		):
			balance = get_stock_balance(item_code=pr1.items[0].item_code, warehouse="Stores - TCP1")
			create_stock_reconciliation(
				item_code=pr1.items[0].item_code,
				company="_Test Company with perpetual inventory",
				warehouse="Stores - TCP1",
				qty=balance,
				rate=50,
				do_not_save=True,
			)

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		dn1 = create_delivery_note(
			item_code=pr1.items[0].item_code,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=5,
			rate=50,
			warehouse="Stores - TCP1",
			target_warehouse="_Test Warehouse for Valuation - TCP1",
		)

		pr = make_inter_company_purchase_receipt(dn1.name)
		pr.items[0].from_warehouse = "_Test Warehouse for Valuation - TCP1"
		pr.items[0].warehouse = "Stores - TCP1"

		pr.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Shipping Charges - TCP1",
				"category": "Valuation and Total",
				"cost_center": "Main - TCP1",
				"description": "Test",
				"rate": 9,
			},
		)

		pr.submit()

		gl_entries = get_gl_entries("Purchase Receipt", pr.name)
		sl_entries = get_sl_entries("Purchase Receipt", pr.name)

		expected_gle = [
			["Stock In Hand - TCP1", 250.0, 0.0],
			["Cost of Goods Sold - TCP1", 22.5, 0.0],
			["_Test Account Stock In Hand - TCP1", 0.0, 250.0],
			["_Test Account Shipping Charges - TCP1", 0.0, 22.5],
		]

		expected_sle = {"_Test Warehouse for Valuation - TCP1": -5, "Stores - TCP1": 5}

		for sle in sl_entries:
			self.assertEqual(expected_sle[sle.warehouse], sle.actual_qty)

		# MariaDB and Postgres collate `account` differently, so the DB ordering isn't portable;
		# sort both sides identically (by the compared values) before the positional check.
		gl_entries = sorted(gl_entries, key=lambda g: (g.account, g.debit, g.credit))
		expected_gle = sorted(expected_gle, key=lambda e: (e[0], e[1], e[2]))
		for i, gle in enumerate(gl_entries):
			self.assertEqual(gle.account, expected_gle[i][0])
			self.assertEqual(gle.debit, expected_gle[i][1])
			self.assertEqual(gle.credit, expected_gle[i][2])

		pr.cancel()

	def test_item_valuation_with_deduct_valuation_and_total_tax(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			qty=5,
			rate=100,
			do_not_save=1,
		)

		pr.append(
			"taxes",
			{
				"charge_type": "Actual",
				"add_deduct_tax": "Deduct",
				"account_head": "_Test Account Shipping Charges - TCP1",
				"category": "Valuation and Total",
				"cost_center": "Main - TCP1",
				"description": "Valuation Discount",
				"tax_amount": 20,
			},
		)

		pr.insert()

		self.assertAlmostEqual(pr.items[0].item_tax_amount, -20.0, places=2)
		self.assertAlmostEqual(pr.items[0].valuation_rate, 96.0, places=2)

		pr.delete()

		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			qty=5,
			rate=100,
			do_not_save=1,
		)

		pr.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"add_deduct_tax": "Deduct",
				"account_head": "_Test Account Shipping Charges - TCP1",
				"category": "Valuation and Total",
				"cost_center": "Main - TCP1",
				"description": "Valuation Discount",
				"rate": 10,
			},
		)

		pr.insert()

		self.assertAlmostEqual(pr.items[0].item_tax_amount, -50.0, places=2)
		self.assertAlmostEqual(pr.items[0].valuation_rate, 90.0, places=2)

		pr.delete()

	def test_deduct_valuation_tax_on_net_total_for_multiple_items(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			qty=10,
			rate=100,
			do_not_save=1,
		)
		for _ in range(2):
			pr.append("items", {**pr.items[0].as_dict(), "name": None, "idx": None})

		pr.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"add_deduct_tax": "Deduct",
				"account_head": "_Test Account Shipping Charges - TCP1",
				"category": "Valuation and Total",
				"cost_center": "Main - TCP1",
				"description": "Valuation Discount",
				"rate": 10,
			},
		)
		pr.insert()

		for item in pr.items:
			self.assertEqual(item.item_tax_amount, -100)
			self.assertEqual(item.valuation_rate, 90)

	def test_item_valuation_with_quantity_based_charge(self):
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		stock_account = get_warehouse_account_map(company)[warehouse]["account"]
		items = [make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name for i in range(2)]
		service_item = make_item(properties={"is_stock_item": 0}).name

		for doctype in ("Purchase Receipt", "Purchase Invoice"):
			for add_deduct_tax, quantities, conversion_rate, include_service in (
				("Add", (10, 10), 1, False),
				("Deduct", (5, 15), 1, False),
				("Add", (10, 10), 80, False),
				("Add", (10, 10), 1, True),
			):
				with self.subTest(
					doctype=doctype,
					add_deduct_tax=add_deduct_tax,
					conversion_rate=conversion_rate,
					include_service=include_service,
				):
					doc = frappe.get_doc(
						{
							"doctype": doctype,
							"company": company,
							"supplier": "_Test Supplier",
							"currency": "INR" if conversion_rate == 1 else "USD",
							"conversion_rate": conversion_rate,
							"items": [
								{
									"item_code": item_code,
									"qty": qty,
									"rate": rate,
									"warehouse": warehouse,
									"cost_center": "Main - TCP1",
									"expense_account": "Cost of Goods Sold - TCP1",
								}
								for item_code, qty, rate in zip(items, quantities, (100, 900), strict=True)
							],
							"taxes": [
								{
									"charge_type": "On Item Quantity",
									"add_deduct_tax": add_deduct_tax,
									"account_head": "_Test Account Shipping Charges - TCP1",
									"category": "Valuation and Total",
									"cost_center": "Main - TCP1",
									"description": "Handling per kilogram",
									"rate": 5,
								}
							],
						}
					)
					if include_service:
						doc.append(
							"items",
							{
								"item_code": service_item,
								"qty": 10,
								"rate": 500,
								"cost_center": "Main - TCP1",
								"expense_account": "Cost of Goods Sold - TCP1",
							},
						)
						doc.append(
							"taxes",
							{
								"charge_type": "Actual",
								"account_head": "_Test Account Customs Duty - TCP1",
								"category": "Valuation and Total",
								"cost_center": "Main - TCP1",
								"description": "Freight",
								"tax_amount": 60,
								"allocate_full_amount_to_stock_items": 0,
							},
						)
					if doctype == "Purchase Invoice":
						doc.update_stock = 1
						if conversion_rate != 1:
							doc.credit_to = "_Test Payable USD - TCP1"
					doc.insert()
					doc.submit()
					doc = frappe.get_doc(doc.doctype, doc.name)

					for row in doc.items[:2]:
						item_tax_amount = (
							row.qty * 5 * conversion_rate * (-1 if add_deduct_tax == "Deduct" else 1)
						)
						if include_service:
							item_tax_amount += 4 if row.idx == 1 else 36
						self.assertEqual(row.item_tax_amount, item_tax_amount)
						self.assertEqual(
							row.valuation_rate, (row.base_net_amount + item_tax_amount) / row.qty
						)
						self.assertEqual(
							frappe.db.get_value(
								"Stock Ledger Entry",
								{"voucher_detail_no": row.name, "is_cancelled": 0},
								"stock_value_difference",
							),
							row.base_net_amount + item_tax_amount,
						)
					gl_entries = get_gl_entries(doc.doctype, doc.name, skip_cancelled=True)
					self.assertEqual(
						sum(d.debit - d.credit for d in gl_entries if d.account == stock_account),
						10140 if include_service else doc.base_grand_total,
					)
					self.assertEqual(sum(d.debit - d.credit for d in gl_entries), 0)
					if include_service:
						self.assertEqual(doc.items[2].valuation_rate, 0)
						self.assertEqual(doc.items[2].item_tax_amount, 0)
						self.assertEqual(
							doc.get_capitalized_valuation_tax(),
							{doc.taxes[0].name: 100, doc.taxes[1].name: 40},
						)

					# Revaluation of a saved receipt must retain the same per-item allocation.
					item_tax_amounts = [row.item_tax_amount for row in doc.items]
					doc.update_valuation_rate()
					self.assertEqual([row.item_tax_amount for row in doc.items], item_tax_amounts)
					doc.cancel()
					for item_code in items:
						self.assertEqual(
							frappe.db.get_value(
								"Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"
							),
							0,
						)

	def test_valuation_tax_distribution_with_non_stock_item(self):
		"""When "Allocate Full Amount to Stock Items" is unchecked, a "Valuation and Total"
		actual charge is distributed across all items by net amount, but only stock/asset items
		can carry valuation. For a document with 2 stock items + 1 service item (each net 100)
		and a 30 valuation charge, each item's share is 10; only the two stock items capitalize
		their share (20 total), so the non-stock item's 10 share must not be capitalized onto the
		stock items."""
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"

		stock_item1 = make_item(properties={"is_stock_item": 1}).name
		stock_item2 = make_item(properties={"is_stock_item": 1}).name
		service_item = make_item(properties={"is_stock_item": 0}).name

		pr = frappe.new_doc("Purchase Receipt")
		pr.company = company
		pr.supplier = "_Test Supplier"
		pr.currency = "INR"
		# Order matters: stock, service, stock (service item in the middle)
		for code in (stock_item1, service_item, stock_item2):
			pr.append(
				"items",
				{
					"item_code": code,
					"qty": 1,
					"rate": 100,
					"warehouse": warehouse,
					"cost_center": "Main - TCP1",
					"expense_account": "Cost of Goods Sold - TCP1",
				},
			)

		pr.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "_Test Account Shipping Charges - TCP1",
				"category": "Valuation and Total",
				"cost_center": "Main - TCP1",
				"description": "Valuation Tax",
				"tax_amount": 30,
				# Spread across all items (incl. non-stock); do not allocate full amount to stock items
				"allocate_full_amount_to_stock_items": 0,
			},
		)

		pr.insert()

		# 30 tax / 300 net = 10 per item. The two stock items capitalize 10 each; the service
		# item's 10 share is excluded from valuation (not dumped onto the stock items).
		self.assertAlmostEqual(pr.items[0].item_tax_amount, 10.0, places=2)
		self.assertAlmostEqual(pr.items[1].item_tax_amount, 0.0, places=2)
		self.assertAlmostEqual(pr.items[2].item_tax_amount, 10.0, places=2)
		self.assertAlmostEqual(pr.items[0].valuation_rate, 110.0, places=2)
		self.assertAlmostEqual(pr.items[2].valuation_rate, 110.0, places=2)

		pr.submit()

		gl_entries = get_gl_entries("Purchase Receipt", pr.name, skip_cancelled=True, as_dict=True)
		gl_map = {row.account: row for row in gl_entries}

		warehouse_account = get_warehouse_account_map(company)
		stock_account = warehouse_account[warehouse]["account"]

		# Stock asset = 200 (goods) + 20 (stock items' share of the valuation tax)
		self.assertAlmostEqual(gl_map[stock_account].debit, 220.0, places=2)
		self.assertAlmostEqual(gl_map["Stock Received But Not Billed - TCP1"].credit, 200.0, places=2)
		# Only the stock items' share (20) is capitalized; the service item's 10 is excluded
		self.assertAlmostEqual(gl_map["_Test Account Shipping Charges - TCP1"].credit, 20.0, places=2)

	def test_full_actual_charge_capitalized_on_stock_items_only(self):
		"""When "Allocate Full Amount to Stock Items" is checked (the default), an actual
		valuation charge such as Freight is fully capitalized onto stock/asset items only. For a
		document with 2 stock items + 1 service item (each net 100) and a 30 freight charge, the
		charge is distributed over the 200 stock net only: 15 per stock item, and the entire 30
		is capitalized (nothing is lost to the non-stock item)."""
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"

		stock_item1 = make_item(properties={"is_stock_item": 1}).name
		stock_item2 = make_item(properties={"is_stock_item": 1}).name
		service_item = make_item(properties={"is_stock_item": 0}).name

		pr = frappe.new_doc("Purchase Receipt")
		pr.company = company
		pr.supplier = "_Test Supplier"
		pr.currency = "INR"
		# Order matters: stock, service, stock (service item in the middle)
		for code in (stock_item1, service_item, stock_item2):
			pr.append(
				"items",
				{
					"item_code": code,
					"qty": 1,
					"rate": 100,
					"warehouse": warehouse,
					"cost_center": "Main - TCP1",
					"expense_account": "Cost of Goods Sold - TCP1",
				},
			)

		pr.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "_Test Account Shipping Charges - TCP1",
				"category": "Valuation and Total",
				"cost_center": "Main - TCP1",
				"description": "Freight",
				"tax_amount": 30,
				# Default behavior: allocate the full amount to stock/asset items only
				"allocate_full_amount_to_stock_items": 1,
			},
		)

		pr.insert()

		# 30 freight / 200 stock net = 15 per stock item. The service item carries nothing.
		self.assertAlmostEqual(pr.items[0].item_tax_amount, 15.0, places=2)
		self.assertAlmostEqual(pr.items[1].item_tax_amount, 0.0, places=2)
		self.assertAlmostEqual(pr.items[2].item_tax_amount, 15.0, places=2)
		self.assertAlmostEqual(pr.items[0].valuation_rate, 115.0, places=2)
		self.assertAlmostEqual(pr.items[2].valuation_rate, 115.0, places=2)

		pr.submit()

		gl_entries = get_gl_entries("Purchase Receipt", pr.name, skip_cancelled=True, as_dict=True)
		gl_map = {row.account: row for row in gl_entries}

		warehouse_account = get_warehouse_account_map(company)
		stock_account = warehouse_account[warehouse]["account"]

		# Stock asset = 200 (goods) + 30 (the entire freight charge)
		self.assertAlmostEqual(gl_map[stock_account].debit, 230.0, places=2)
		self.assertAlmostEqual(gl_map["Stock Received But Not Billed - TCP1"].credit, 200.0, places=2)
		# The whole freight charge (30) is capitalized
		self.assertAlmostEqual(gl_map["_Test Account Shipping Charges - TCP1"].credit, 30.0, places=2)

	def test_actual_charge_distribution_with_both_allocation_modes(self):
		"""Both allocation modes can coexist on the same document, and each item's share from
		each charge adds up. For 2 stock items + 1 service item (each net 100):
		- a 30 charge with the flag unchecked spreads over all 3 items (10 each); the service
		  item's 10 is not capitalized, so each stock item keeps 10.
		- a 20 charge with the flag checked spreads over the 2 stock items only (10 each).
		So each stock item carries 10 + 10 = 20, and the service item carries nothing."""
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"

		stock_item1 = make_item(properties={"is_stock_item": 1}).name
		stock_item2 = make_item(properties={"is_stock_item": 1}).name
		service_item = make_item(properties={"is_stock_item": 0}).name

		pr = frappe.new_doc("Purchase Receipt")
		pr.company = company
		pr.supplier = "_Test Supplier"
		pr.currency = "INR"
		# Order matters: stock, service, stock (service item in the middle)
		for code in (stock_item1, service_item, stock_item2):
			pr.append(
				"items",
				{
					"item_code": code,
					"qty": 1,
					"rate": 100,
					"warehouse": warehouse,
					"cost_center": "Main - TCP1",
					"expense_account": "Cost of Goods Sold - TCP1",
				},
			)

		# Spread across all items (service share dropped)
		pr.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "_Test Account Shipping Charges - TCP1",
				"category": "Valuation and Total",
				"cost_center": "Main - TCP1",
				"description": "Valuation Tax",
				"tax_amount": 30,
				"allocate_full_amount_to_stock_items": 0,
			},
		)
		# Allocate the full amount to stock items only
		pr.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "_Test Account Customs Duty - TCP1",
				"category": "Valuation and Total",
				"cost_center": "Main - TCP1",
				"description": "Freight",
				"tax_amount": 20,
				"allocate_full_amount_to_stock_items": 1,
			},
		)

		pr.insert()

		# Each stock item: 10 (all-items charge) + 10 (stock-only charge) = 20
		self.assertAlmostEqual(pr.items[0].item_tax_amount, 20.0, places=2)
		self.assertAlmostEqual(pr.items[1].item_tax_amount, 0.0, places=2)
		self.assertAlmostEqual(pr.items[2].item_tax_amount, 20.0, places=2)
		self.assertAlmostEqual(pr.items[0].valuation_rate, 120.0, places=2)
		self.assertAlmostEqual(pr.items[2].valuation_rate, 120.0, places=2)

		pr.submit()

		gl_entries = get_gl_entries("Purchase Receipt", pr.name, skip_cancelled=True, as_dict=True)
		gl_map = {row.account: row for row in gl_entries}

		warehouse_account = get_warehouse_account_map(company)
		stock_account = warehouse_account[warehouse]["account"]

		# Stock asset = 200 (goods) + 20 (stock share of the spread charge) + 20 (the full freight)
		self.assertAlmostEqual(gl_map[stock_account].debit, 240.0, places=2)
		self.assertAlmostEqual(gl_map["Stock Received But Not Billed - TCP1"].credit, 200.0, places=2)
		# Only the stock items' 20 share of the spread charge is capitalized (service 10 excluded)
		self.assertAlmostEqual(gl_map["_Test Account Shipping Charges - TCP1"].credit, 20.0, places=2)
		# The whole freight charge (20) is capitalized
		self.assertAlmostEqual(gl_map["_Test Account Customs Duty - TCP1"].credit, 20.0, places=2)

	def test_po_to_pi_and_po_to_pr_worflow_full(self):
		"""Test following behaviour:
		- Create PO
		- Create PI from PO and submit
		- Create PR from PO and submit
		"""
		from erpnext.buying.doctype.purchase_order import mapper as purchase_order
		from erpnext.buying.doctype.purchase_order import test_purchase_order

		po = test_purchase_order.create_purchase_order()

		pi = purchase_order.make_purchase_invoice(po.name)
		pi.submit()

		pr = purchase_order.make_purchase_receipt(po.name)
		pr.submit()

		pr.load_from_db()

		self.assertEqual(pr.status, "Completed")
		self.assertEqual(pr.per_billed, 100)

	def test_po_to_pi_and_po_to_pr_worflow_partial(self):
		"""Test following behaviour:
		- Create PO
		- Create partial PI from PO and submit
		- Create PR from PO and submit
		"""
		from erpnext.buying.doctype.purchase_order import mapper as purchase_order
		from erpnext.buying.doctype.purchase_order import test_purchase_order

		po = test_purchase_order.create_purchase_order()

		pi = purchase_order.make_purchase_invoice(po.name)
		pi.items[0].qty /= 2  # roughly 50%, ^ this function only creates PI with 1 item.
		pi.submit()

		pr = purchase_order.make_purchase_receipt(po.name)
		pr.save()
		# per_billed is only updated after submission.
		self.assertEqual(flt(pr.per_billed), 0)

		pr.submit()

		pi.load_from_db()
		pr.load_from_db()

		self.assertEqual(pr.status, "Partly Billed")
		self.assertAlmostEqual(pr.per_billed, 50.0, places=2)

	def test_receipt_must_match_its_linked_purchase_invoice(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import (
			make_purchase_receipt as make_purchase_receipt_from_invoice,
		)
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		item = make_item(properties={"is_stock_item": 1})
		other_item = make_item(properties={"is_stock_item": 1})
		pi = make_purchase_invoice(item_code=item.name, qty=2)

		pr = make_purchase_receipt_from_invoice(pi.name)
		pr.supplier = "_Test Supplier 1"
		self.assertRaisesRegex(
			frappe.ValidationError, "Supplier must be equal to", pr.validate_with_previous_doc
		)

		pr = make_purchase_receipt_from_invoice(pi.name)
		pr.items[0].item_code = other_item.name
		self.assertRaisesRegex(
			frappe.ValidationError, "Item Code must be equal to", pr.validate_with_previous_doc
		)

		make_purchase_receipt_from_invoice(pi.name).submit()
		self.assertEqual(frappe.db.get_value("Purchase Invoice", pi.name, "per_received"), 100)

	def test_receipt_in_another_uom_is_counted_in_the_invoice_uom(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import (
			make_purchase_receipt as make_purchase_receipt_from_invoice,
		)
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		item = make_item(properties={"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 12}]})
		pi = make_purchase_invoice(item_code=item.name, qty=2, do_not_save=True)
		pi.items[0].update({"uom": "Box", "conversion_factor": 12})
		pi.submit()

		draft = make_purchase_receipt_from_invoice(pi.name)
		# a rejected unit counts as received
		draft.items[0].update(
			{"uom": item.stock_uom, "conversion_factor": 1, "qty": 4, "rejected_qty": 1, "received_qty": 5}
		)
		draft = make_purchase_receipt_from_invoice(pi.name, draft)
		# 19 Nos do not fit in a Box of 12
		self.assertEqual(
			[(row.qty, row.uom) for row in draft.items], [(4, item.stock_uom), (19, item.stock_uom)]
		)

		for qty, received_qty, per_received in ((6, 0.5, 25), (18, 2, 100)):
			pr = make_purchase_receipt_from_invoice(pi.name)
			pr.items[0].update(
				{"uom": item.stock_uom, "conversion_factor": 1, "qty": qty, "received_qty": qty}
			)
			pr.submit()

			pi.reload()
			self.assertEqual((pi.items[0].received_qty, pi.per_received), (received_qty, per_received))

	def test_fully_rejected_receipt_row_is_kept_when_its_invoice_is_mapped_again(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import (
			make_purchase_receipt as make_purchase_receipt_from_invoice,
		)
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		pi = make_purchase_invoice(item_code=make_item(properties={"is_stock_item": 1}).name, qty=10)
		draft = make_purchase_receipt_from_invoice(pi.name)
		draft.items[0].update({"qty": 0, "rejected_qty": 4, "received_qty": 4})
		draft = make_purchase_receipt_from_invoice(pi.name, draft)
		self.assertEqual([(row.qty, row.rejected_qty) for row in draft.items], [(0, 4), (6, 0)])

	def test_invoice_in_a_small_uom_is_mapped_once_into_a_saved_receipt(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import (
			make_purchase_receipt as make_purchase_receipt_from_invoice,
		)
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		ounce = {"uom": "Ounce", "conversion_factor": 0.0283495}
		item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg", "uoms": [ounce]})
		pi = make_purchase_invoice(item_code=item.name, qty=10, do_not_save=True)
		pi.items[0].update(ounce)
		pi.submit()

		# saving rounds the stock qty of the row
		draft = make_purchase_receipt_from_invoice(pi.name).save()
		draft = make_purchase_receipt_from_invoice(pi.name, draft)
		self.assertEqual([(row.qty, row.uom) for row in draft.items], [(10, "Ounce")])

	def test_duplicated_receipt_drops_its_purchase_invoice(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import (
			make_purchase_receipt as make_purchase_receipt_from_invoice,
		)
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		pi = make_purchase_invoice(item_code=make_item(properties={"is_stock_item": 1}).name, qty=2)
		pr = make_purchase_receipt_from_invoice(pi.name).submit()

		duplicate = frappe.copy_doc(pr, ignore_no_copy=False)
		duplicate.supplier = "_Test Supplier 1"
		duplicate.submit()
		self.assertFalse(duplicate.items[0].purchase_invoice)

		return_pr = make_return_doc("Purchase Receipt", pr.name).submit()
		self.assertEqual(return_pr.items[0].purchase_invoice, pi.name)

		# receipts duplicated earlier kept the invoice
		duplicate.items[0].db_set("purchase_invoice", pi.name)
		return_pr = make_return_doc("Purchase Receipt", duplicate.name).submit()
		self.assertEqual(return_pr.items[0].purchase_invoice, pi.name)

	def test_purchase_receipt_with_exchange_rate_difference(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import (
			make_purchase_receipt as create_purchase_receipt,
		)
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import (
			make_purchase_invoice as create_purchase_invoice,
		)
		from erpnext.accounts.party import add_party_account

		add_party_account(
			"Supplier",
			"_Test Supplier USD",
			"_Test Company with perpetual inventory",
			"_Test Payable USD - TCP1",
		)

		pi = create_purchase_invoice(
			company="_Test Company with perpetual inventory",
			cost_center="Main - TCP1",
			warehouse="Stores - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
			currency="USD",
			conversion_rate=70,
			supplier="_Test Supplier USD",
		)

		pr = create_purchase_receipt(pi.name)
		pr.conversion_rate = 80
		pr.items[0].purchase_invoice = pi.name
		pr.items[0].purchase_invoice_item = pi.items[0].name

		pr.save()
		pr.submit()

		# Get exchnage gain and loss account
		exchange_gain_loss_account = get_default_account(pr.company, EXCHANGE_GAIN_LOSS)

		# fetching the latest GL Entry with exchange gain and loss account account
		amount = frappe.db.get_value(
			"GL Entry", {"account": exchange_gain_loss_account, "voucher_no": pr.name}, "credit"
		)
		discrepancy_caused_by_exchange_rate_diff = abs(
			pi.items[0].base_net_amount - pr.items[0].base_net_amount
		)

		self.assertEqual(discrepancy_caused_by_exchange_rate_diff, amount)

	@ERPNextTestSuite.change_settings("Buying Settings", {"use_transaction_date_exchange_rate": 1})
	def test_transaction_date_exchange_rate_applies_only_when_mapping_from_purchase_order(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import (
			make_purchase_receipt as make_purchase_receipt_from_invoice,
		)
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_purchase_invoice_from_order,
		)
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_purchase_receipt_from_order,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		frappe.db.delete("Currency Exchange", {"date": today(), "from_currency": "USD", "to_currency": "INR"})
		frappe.get_doc(
			{
				"doctype": "Currency Exchange",
				"date": today(),
				"from_currency": "USD",
				"to_currency": "INR",
				"exchange_rate": 83,
				"for_buying": 1,
			}
		).insert()

		po = create_purchase_order(supplier="_Test Supplier USD", currency="USD", do_not_save=1)
		po.conversion_rate = 70
		po.insert()
		po.submit()

		pr = make_purchase_receipt_from_order(po.name)
		self.assertTrue(pr.use_transaction_date_exchange_rate)
		self.assertEqual(pr.conversion_rate, 83)

		pr.conversion_rate = 80
		pr.set_missing_values()
		self.assertEqual(pr.conversion_rate, 80)

		pi = make_purchase_invoice_from_order(po.name)
		pi.conversion_rate = 75
		pi.credit_to = "_Test Payable USD - _TC"
		pi.submit()

		pr = make_purchase_receipt_from_invoice(pi.name)
		self.assertFalse(pr.use_transaction_date_exchange_rate)
		self.assertEqual(pr.conversion_rate, 75)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"automatically_fetch_payment_terms": 1})
	def test_payment_terms_are_fetched_when_creating_purchase_invoice(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import (
			create_payment_terms_template,
		)
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.buying.doctype.purchase_order.test_purchase_order import (
			create_purchase_order,
			make_pr_against_po,
		)
		from erpnext.selling.doctype.sales_order.test_sales_order import (
			compare_payment_schedules,
		)

		po = create_purchase_order(qty=10, rate=100, do_not_save=1)
		create_payment_terms_template()
		po.payment_terms_template = "Test Receivable Template"
		po.submit()

		pr = make_pr_against_po(po.name, received_qty=10)

		pi = make_purchase_invoice(qty=10, rate=100, do_not_save=1)
		pi.items[0].purchase_receipt = pr.name
		pi.items[0].pr_detail = pr.items[0].name
		pi.items[0].purchase_order = po.name
		pi.items[0].po_detail = po.items[0].name
		pi.insert()

		# self.assertEqual(po.payment_terms_template, pi.payment_terms_template)
		compare_payment_schedules(self, po, pi)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 1})
	def test_neg_to_positive(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item_code = "_TestNegToPosItem"
		warehouse = "Stores - TCP1"
		company = "_Test Company with perpetual inventory"
		account = "Stock Received But Not Billed - TCP1"

		make_item(item_code)
		se = make_stock_entry(item_code=item_code, from_warehouse=warehouse, qty=50, do_not_save=True, rate=0)
		se.items[0].allow_zero_valuation_rate = 1
		se.save()
		se.submit()

		pr = make_purchase_receipt(
			qty=50,
			rate=1,
			item_code=item_code,
			warehouse=warehouse,
			get_taxes_and_charges=True,
			company=company,
		)
		gles = get_gl_entries(pr.doctype, pr.name)

		for gle in gles:
			if gle.account == account:
				self.assertEqual(gle.credit, 50)

	def test_backdated_transaction_for_internal_transfer(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		from_warehouse = "_Test Transfer From - TCP1"
		to_warehouse = "_Test Transfer To - TCP1"
		item_doc = create_item("Test Internal Transfer Item")

		target_warehouse = "_Test Transfer Transit - TCP1"

		make_purchase_receipt(
			item_code=item_doc.name,
			company=company,
			posting_date=add_days(today(), -1),
			warehouse=from_warehouse,
			qty=1,
			rate=100,
		)

		dn1 = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=1,
			rate=500,
			warehouse=from_warehouse,
			target_warehouse=target_warehouse,
		)

		self.assertEqual(dn1.items[0].rate, 100)

		pr1 = make_inter_company_purchase_receipt(dn1.name)
		pr1.items[0].warehouse = to_warehouse
		self.assertEqual(pr1.items[0].rate, 100)
		pr1.submit()

		self.assertEqual(pr1.is_internal_supplier, 1)

		# Backdated purchase receipt entry, the valuation rate should be updated for DN1 and PR1
		make_purchase_receipt(
			item_code=item_doc.name,
			company=company,
			posting_date=add_days(today(), -2),
			warehouse=from_warehouse,
			qty=1,
			rate=200,
		)

		dn_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Delivery Note", "voucher_no": dn1.name, "warehouse": target_warehouse},
			"stock_value_difference",
		)

		self.assertEqual(abs(dn_value), 200.00)

		pr_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr1.name, "warehouse": to_warehouse},
			"stock_value_difference",
		)

		self.assertEqual(abs(pr_value), 200.00)
		pr1.load_from_db()

		self.assertEqual(pr1.items[0].valuation_rate, 200)
		self.assertEqual(pr1.items[0].rate, 100)

		Gl = frappe.qb.DocType("GL Entry")

		query = (
			frappe.qb.from_(Gl)
			.select(
				(fn.Sum(Gl.debit) - fn.Sum(Gl.credit)).as_("value"),
			)
			.where((Gl.voucher_type == pr1.doctype) & (Gl.voucher_no == pr1.name))
		).run(as_dict=True)

		self.assertEqual(query[0].value, 0)

	def test_backdated_transaction_for_internal_transfer_in_trasit_warehouse_for_purchase_receipt(
		self,
	):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		from_warehouse = "_Test Transfer From - TCP1"
		to_warehouse = "_Test Transfer To - TCP1"
		item_doc = create_item("Test Internal Transfer Item")

		target_warehouse = "_Test Transfer Transit - TCP1"

		make_purchase_receipt(
			item_code=item_doc.name,
			company=company,
			posting_date=add_days(today(), -1),
			warehouse=from_warehouse,
			qty=1,
			rate=100,
		)

		# Keep stock in advance and make sure that systen won't pick this stock while reposting backdated transaction
		for i in range(1, 4):
			make_purchase_receipt(
				item_code=item_doc.name,
				company=company,
				posting_date=add_days(today(), -1 * i),
				warehouse=target_warehouse,
				qty=1,
				rate=320 * i,
			)

		dn1 = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=1,
			rate=500,
			warehouse=from_warehouse,
			target_warehouse=target_warehouse,
		)

		self.assertEqual(dn1.items[0].rate, 100)

		pr1 = make_inter_company_purchase_receipt(dn1.name)
		pr1.items[0].warehouse = to_warehouse
		self.assertEqual(pr1.items[0].rate, 100)
		pr1.submit()

		stk_ledger = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr1.name, "warehouse": target_warehouse},
			["stock_value_difference", "outgoing_rate"],
			as_dict=True,
		)

		self.assertEqual(abs(stk_ledger.stock_value_difference), 100)
		self.assertEqual(stk_ledger.outgoing_rate, 100)

		# Backdated purchase receipt entry, the valuation rate should be updated for DN1 and PR1
		make_purchase_receipt(
			item_code=item_doc.name,
			company=company,
			posting_date=add_days(today(), -2),
			warehouse=from_warehouse,
			qty=1,
			rate=200,
		)

		dn_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Delivery Note", "voucher_no": dn1.name, "warehouse": target_warehouse},
			"stock_value_difference",
		)

		self.assertEqual(abs(dn_value), 200.00)

		pr_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr1.name, "warehouse": to_warehouse},
			"stock_value_difference",
		)

		self.assertEqual(abs(pr_value), 200.00)
		pr1.load_from_db()

		self.assertEqual(pr1.items[0].valuation_rate, 200)
		self.assertEqual(pr1.items[0].rate, 100)

		Gl = frappe.qb.DocType("GL Entry")

		query = (
			frappe.qb.from_(Gl)
			.select(
				(fn.Sum(Gl.debit) - fn.Sum(Gl.credit)).as_("value"),
			)
			.where((Gl.voucher_type == pr1.doctype) & (Gl.voucher_no == pr1.name))
		).run(as_dict=True)

		self.assertEqual(query[0].value, 0)

	@ERPNextTestSuite.change_settings("Buying Settings", {"set_valuation_rate_for_rejected_materials": 0})
	def test_internal_transfer_pr_rejected_qty_leaves_in_transit_warehouse(self):
		"""Rejected material of an internal transfer leaves the in-transit warehouse along with the
		accepted material, and is booked into the rejected warehouse, whatever Buying Settings says
		about valuing rejected material."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		item_doc = create_item("Test Rejected Internal Transfer Item")

		make_purchase_receipt(
			item_code=item_doc.name,
			company=company,
			warehouse=from_warehouse,
			qty=10,
			rate=100,
		)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].qty = 7
		pr.items[0].rejected_qty = 3
		pr.items[0].received_qty = 10
		pr.items[0].rejected_warehouse = rejected_warehouse
		pr.submit()

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "stock_value_difference"],
		)

		stock_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		stock_value = {d.warehouse: d.stock_value_difference for d in sl_entries}

		self.assertEqual(stock_qty[transit_warehouse], -10)
		self.assertEqual(stock_qty[to_warehouse], 7)
		self.assertEqual(stock_qty[rejected_warehouse], 3)

		self.assertEqual(stock_value[transit_warehouse], -1000)
		self.assertEqual(stock_value[to_warehouse], 700)
		self.assertEqual(stock_value[rejected_warehouse], 300)

		gl_entries = get_gl_entries("Purchase Receipt", pr.name, skip_cancelled=True)
		booked_value = {d.account: flt(d.debit) - flt(d.credit) for d in gl_entries}

		self.assertEqual(sum(booked_value.values()), 0)
		self.assertEqual(booked_value[get_inventory_account(company, transit_warehouse)], -1000)
		self.assertEqual(booked_value[get_inventory_account(company, to_warehouse)], 700)
		self.assertEqual(booked_value[get_inventory_account(company, rejected_warehouse)], 300)

	def test_internal_transfer_rejected_qty_takes_the_delivered_stock_qty_out_of_transit(self):
		"""Accepted and rejected qty that round up on their own still take only the delivered stock
		qty out of the in-transit warehouse."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		dn, transit_warehouse = make_internal_delivery_of_fractional_boxes()
		company = dn.company

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].update(
			{
				"warehouse": create_warehouse("_Test Transfer To", company=company),
				"qty": 3,
				"rejected_qty": 3,
				"received_qty": 6,
				"rejected_warehouse": create_warehouse("_Test Transfer Rejected", company=company),
			}
		)
		pr.submit()

		sle_filters = {"warehouse": transit_warehouse, "is_cancelled": 0}
		delivered_qty = frappe.db.get_value(
			"Stock Ledger Entry", {**sle_filters, "voucher_no": dn.name}, "actual_qty"
		)
		received_qty = frappe.db.get_value(
			"Stock Ledger Entry", {**sle_filters, "voucher_no": pr.name}, "actual_qty"
		)
		self.assertEqual(received_qty, -delivered_qty)

	def test_internal_transfer_that_rejects_material_into_transit(self):
		"""Material rejected back into the in-transit warehouse stays there, so the receipt and its
		return book transit with the net stock value that moved through it."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		dn, transit_warehouse = make_internal_delivery_of_fractional_boxes()
		company = dn.company

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].update(
			{
				"warehouse": create_warehouse("_Test Transfer To", company=company),
				"qty": 4,
				"rejected_qty": 2,
				"received_qty": 6,
				"rejected_warehouse": transit_warehouse,
			}
		)
		pr.submit()
		purchase_return = make_purchase_return(pr.name)
		purchase_return.submit()

		for voucher in (pr, purchase_return):
			booked_value = {}
			for entry in get_gl_entries("Purchase Receipt", voucher.name, skip_cancelled=True):
				booked_value.setdefault(entry.account, 0)
				booked_value[entry.account] += flt(entry.debit) - flt(entry.credit)

			stock_value = {}
			for entry in frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": voucher.name, "is_cancelled": 0},
				fields=["warehouse", "stock_value_difference"],
			):
				account = get_inventory_account(company, entry.warehouse)
				stock_value.setdefault(account, 0)
				stock_value[account] += flt(entry.stock_value_difference)

			self.assertEqual(
				{account: flt(value, 2) for account, value in booked_value.items()},
				{account: flt(value, 2) for account, value in stock_value.items()},
			)

	def test_internal_transfer_rejected_batch_takes_the_delivered_stock_qty_out_of_transit(self):
		"""The in-transit package of a batch item holds the stock qty the receipt, and its return, move
		in or out of transit, also when the accepted and rejected qty round up on their own."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		company = "_Test Company with perpetual inventory"
		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Kg",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BT-RFB-.####",
			},
			uoms=[{"uom": "Box", "conversion_factor": 0.3356}],
		).name

		receipt = make_purchase_receipt(
			item_code=item, company=company, warehouse=from_warehouse, qty=10, rate=100, uom="Kg"
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=6,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			batch_no=batch_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		dn.items[0].update({"uom": "Box", "conversion_factor": 0.3356})
		dn.submit()

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].update(
			{
				"warehouse": create_warehouse("_Test Transfer To", company=company),
				"qty": 3,
				"rejected_qty": 3,
				"received_qty": 6,
				"rejected_warehouse": create_warehouse("_Test Transfer Rejected", company=company),
			}
		)
		pr.submit()
		purchase_return = make_purchase_return(pr.name)
		purchase_return.submit()

		for voucher_no in (pr.name, purchase_return.name):
			transit_entry = frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": voucher_no, "warehouse": transit_warehouse, "is_cancelled": 0},
				["actual_qty", "serial_and_batch_bundle"],
				as_dict=True,
			)
			self.assertEqual(
				frappe.db.get_value(
					"Serial and Batch Bundle", transit_entry.serial_and_batch_bundle, "total_qty"
				),
				transit_entry.actual_qty,
			)

	def test_internal_transfer_partial_receipts_take_only_the_delivered_stock_qty_out_of_transit(self):
		"""Partial receipts whose stock qty rounds up take no more out of the in-transit warehouse
		than the delivery put there, and cancelling them puts back what they took."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		dn, transit_warehouse = make_internal_delivery_of_fractional_boxes()
		transit_bin = {"item_code": dn.items[0].item_code, "warehouse": transit_warehouse}
		delivered_qty = frappe.db.get_value("Bin", transit_bin, "actual_qty")

		receipts = []
		for _ in range(2):
			pr = make_inter_company_purchase_receipt(dn.name)
			pr.items[0].update(
				{"warehouse": create_warehouse("_Test Transfer To", company=dn.company), "qty": 3}
			)
			pr.submit()
			receipts.append(pr)

		self.assertEqual(frappe.db.get_value("Bin", transit_bin, "actual_qty"), 0)

		for pr in receipts:
			pr.cancel()

		self.assertEqual(frappe.db.get_value("Bin", transit_bin, "actual_qty"), delivered_qty)

	def test_internal_transfer_receipt_after_a_return_takes_what_the_return_put_back(self):
		"""A return of a partial receipt puts its stock qty back in transit, so the next receipt can
		take it again."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		dn, transit_warehouse = make_internal_delivery_of_fractional_boxes()
		to_warehouse = create_warehouse("_Test Transfer To", company=dn.company)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].update({"warehouse": to_warehouse, "qty": 3})
		pr.submit()
		make_return_doc("Purchase Receipt", pr.name).submit()

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.set_posting_time = 0
		pr.items[0].update({"warehouse": to_warehouse, "qty": 3})
		pr.submit()

		sle_filters = {"voucher_no": pr.name, "warehouse": transit_warehouse, "is_cancelled": 0}
		self.assertEqual(frappe.db.get_value("Stock Ledger Entry", sle_filters, "actual_qty"), -1.01)

	def test_internal_transfer_returns_put_back_only_what_the_receipts_took(self):
		"""Returns of partial receipts put back what each receipt took out of transit, not their own
		rounded stock qty."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		dn, transit_warehouse = make_internal_delivery_of_fractional_boxes()
		transit_bin = {"item_code": dn.items[0].item_code, "warehouse": transit_warehouse}
		delivered_qty = frappe.db.get_value("Bin", transit_bin, "actual_qty")

		receipts = []
		for _ in range(2):
			pr = make_inter_company_purchase_receipt(dn.name)
			pr.items[0].update(
				{"warehouse": create_warehouse("_Test Transfer To", company=dn.company), "qty": 3}
			)
			pr.submit()
			receipts.append(pr)

		for pr in receipts:
			make_return_doc("Purchase Receipt", pr.name).submit()

		self.assertEqual(frappe.db.get_value("Bin", transit_bin, "actual_qty"), delivered_qty)

	@ERPNextTestSuite.change_settings("Stock Settings", {"over_delivery_receipt_allowance": 50})
	def test_internal_transfer_over_receipt_takes_its_own_stock_qty_out_of_transit(self):
		"""Over-received stock did not come from the delivery, so it is not capped to what is in transit."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.stock_ledger import NegativeStockError

		dn, _ = make_internal_delivery_of_fractional_boxes()
		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].update({"warehouse": create_warehouse("_Test Transfer To", company=dn.company), "qty": 7})

		self.assertRaises(NegativeStockError, pr.submit)

	def test_internal_transfer_rejected_qty_for_serial_item(self):
		"""Rejected serial numbers leave the in-transit warehouse and stay out of the package of
		accepted material."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		item_doc = make_item(
			"_Test Serial Item For Rejected Transfer",
			{"has_serial_no": 1, "serial_no_series": "SN-SIFRT-.####"},
		)

		receipt = make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)
		serial_nos = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			serial_no=serial_nos,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].qty = 7
		pr.items[0].rejected_qty = 3
		pr.items[0].received_qty = 10
		pr.items[0].rejected_warehouse = rejected_warehouse
		pr.items[0].rejected_serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_doc.name,
					"warehouse": rejected_warehouse,
					"qty": 3,
					"serial_nos": serial_nos[7:],
					"voucher_type": "Purchase Receipt",
					"type_of_transaction": "Inward",
					"is_rejected": 1,
					"do_not_submit": True,
					"posting_date": pr.posting_date,
					"posting_time": pr.posting_time,
				}
			)
		).name
		pr.save()
		pr.submit()
		pr.reload()

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "serial_and_batch_bundle"],
		)

		stock_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		self.assertEqual(stock_qty[transit_warehouse], -10)
		self.assertEqual(stock_qty[to_warehouse], 7)
		self.assertEqual(stock_qty[rejected_warehouse], 3)

		package = {d.warehouse: d.serial_and_batch_bundle for d in sl_entries}
		self.assertEqual(sorted(get_serial_nos_from_bundle(package[transit_warehouse])), sorted(serial_nos))
		self.assertEqual(sorted(get_serial_nos_from_bundle(package[to_warehouse])), sorted(serial_nos[:7]))
		self.assertEqual(
			sorted(get_serial_nos_from_bundle(package[rejected_warehouse])), sorted(serial_nos[7:])
		)

		pr.cancel()

		self.assertEqual(
			frappe.db.get_value(
				"Bin", {"warehouse": transit_warehouse, "item_code": item_doc.name}, "actual_qty"
			),
			10,
		)
		self.assertEqual(
			frappe.get_all(
				"Serial No",
				filters={"name": ("in", serial_nos), "warehouse": transit_warehouse},
				pluck="name",
				order_by="name",
			),
			sorted(serial_nos),
		)

	def test_internal_transfer_rejected_serial_numbers_typed_in_the_serial_field(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		company = "_Test Company with perpetual inventory"
		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)
		item_code = make_item(
			"_Test Typed Serial Item For Rejected Transfer",
			{"has_serial_no": 1, "serial_no_series": "SN-TSIFRT-.####"},
		).name

		receipt = make_purchase_receipt(
			item_code=item_code, company=company, warehouse=from_warehouse, qty=4, rate=100
		)
		serial_nos = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		rejected_numbers = []
		for serial_no in serial_nos[3:]:
			frappe.db.set_value("Serial No", serial_no, "serial_no", f"{serial_no}-Typed")
			rejected_numbers.append(f"{serial_no}-Typed")

		dn = create_delivery_note(
			item_code=item_code,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=4,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			serial_no=serial_nos,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].update(
			{
				"warehouse": to_warehouse,
				"qty": 3,
				"rejected_qty": 1,
				"received_qty": 4,
				"rejected_warehouse": rejected_warehouse,
				"use_serial_batch_fields": 1,
				"rejected_serial_no": "\n".join(rejected_numbers),
			}
		)
		pr.save()

		self.assertCountEqual(get_serial_nos_from_bundle(pr.items[0].serial_and_batch_bundle), serial_nos[:3])

	def test_internal_transfer_rejected_qty_for_batch_item(self):
		"""A batch item rejected on an internal transfer leaves the in-transit warehouse with the
		accepted material, and the outgoing package holds both."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		item_doc = make_item(
			"_Test Batch Item For Rejected Transfer",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIFRT-.####"},
		)

		receipt = make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			batch_no=batch_no,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].qty = 7
		pr.items[0].rejected_qty = 3
		pr.items[0].received_qty = 10
		pr.items[0].rejected_warehouse = rejected_warehouse
		pr.items[0].rejected_serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_doc.name,
					"warehouse": rejected_warehouse,
					"qty": 3,
					"batches": frappe._dict({batch_no: 3}),
					"voucher_type": "Purchase Receipt",
					"type_of_transaction": "Inward",
					"is_rejected": 1,
					"do_not_submit": True,
					"posting_date": pr.posting_date,
					"posting_time": pr.posting_time,
				}
			)
		).name
		pr.save()
		pr.submit()

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "serial_and_batch_bundle"],
		)

		stock_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		self.assertEqual(stock_qty[transit_warehouse], -10)
		self.assertEqual(stock_qty[to_warehouse], 7)
		self.assertEqual(stock_qty[rejected_warehouse], 3)

		package = {d.warehouse: d.serial_and_batch_bundle for d in sl_entries}
		self.assertEqual(
			frappe.db.get_value("Serial and Batch Bundle", package[transit_warehouse], "total_qty"), -10
		)

		booked_value = {
			d.account: flt(d.debit) - flt(d.credit)
			for d in get_gl_entries("Purchase Receipt", pr.name, skip_cancelled=True)
		}
		self.assertEqual(sum(booked_value.values()), 0)
		self.assertEqual(booked_value[get_inventory_account(company, transit_warehouse)], -1000)
		self.assertEqual(booked_value[get_inventory_account(company, to_warehouse)], 700)
		self.assertEqual(booked_value[get_inventory_account(company, rejected_warehouse)], 300)

		pr.cancel()
		self.assertEqual(
			frappe.db.get_value(
				"Bin", {"warehouse": transit_warehouse, "item_code": item_doc.name}, "actual_qty"
			),
			10,
		)

	def test_internal_transfer_rejects_part_of_a_delivered_batch_package(self):
		"""Rejected material of a delivery that moved several batches leaves transit with the accepted
		material, and the rejected warehouse gets the delivered batches the row does not accept."""
		item_code, batches, delivery_note = make_internal_delivery_of_two_batches()
		pr = make_internal_receipt(delivery_note, accepted_qty=3, rejected_qty=1)
		pr.submit()

		self.assertEqual(
			get_stock_qty_by_warehouse(pr.name),
			{"Work In Progress - TCP1": -4, "Finished Goods - TCP1": 3, "_Test Warehouse 1 - TCP1": 1},
		)
		self.assertEqual(
			get_batch_qty_by_warehouse(pr.name),
			{
				"Work In Progress - TCP1": {batches[0]: -2, batches[1]: -2},
				"Finished Goods - TCP1": {batches[0]: 2, batches[1]: 1},
				"_Test Warehouse 1 - TCP1": {batches[1]: 1},
			},
		)

	def test_internal_transfer_rejection_added_after_save_takes_delivered_batches(self):
		"""A saved receipt of a delivery with several batches that later rejects part of it takes the
		received qty out of transit."""
		item_code, batches, delivery_note = make_internal_delivery_of_two_batches()
		pr = make_internal_receipt(delivery_note, accepted_qty=4, rejected_qty=0)
		pr.save()
		pr.items[0].update({"qty": 1, "rejected_qty": 3, "received_qty": 4})
		pr.save()
		pr.submit()

		self.assertEqual(
			get_batch_qty_by_warehouse(pr.name),
			{
				"Work In Progress - TCP1": {batches[0]: -2, batches[1]: -2},
				"Finished Goods - TCP1": {batches[0]: 1},
				"_Test Warehouse 1 - TCP1": {batches[0]: 1, batches[1]: 2},
			},
		)

	def test_internal_partial_receipts_of_a_delivered_batch_package(self):
		"""Partial receipts of a delivery that moved several batches each take only the batches still in
		transit."""
		item_code, batches, delivery_note = make_internal_delivery_of_two_batches()
		first_receipt = make_internal_receipt(delivery_note, accepted_qty=3, rejected_qty=0)
		first_receipt.submit()
		second_receipt = make_internal_receipt(delivery_note, accepted_qty=1, rejected_qty=0)
		second_receipt.submit()

		self.assertEqual(
			get_batch_qty_by_warehouse(first_receipt.name)["Finished Goods - TCP1"],
			{batches[0]: 2, batches[1]: 1},
		)
		self.assertEqual(
			get_batch_qty_by_warehouse(second_receipt.name)["Finished Goods - TCP1"], {batches[1]: 1}
		)

	def test_internal_transfer_of_batch_item_bought_in_another_uom(self):
		"""The package of the in-transit warehouse is sized in stock UOM, which is what the row is
		validated against."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)

		item_doc = make_item(
			"_Test Box Batch Item For Transfer",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BOXT-.####"},
		)
		make_uom_conversion_factor("Box", "Nos", 12)

		receipt = make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=12, rate=100
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=12,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			batch_no=batch_no,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].uom = "Box"
		pr.items[0].conversion_factor = 12
		pr.items[0].qty = 1
		pr.items[0].received_qty = 1
		pr.submit()

		self.assertEqual(pr.items[0].stock_qty, 12)

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty"],
		)

		stock_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		self.assertEqual(stock_qty[transit_warehouse], -12)
		self.assertEqual(stock_qty[to_warehouse], 12)

	def test_rejected_package_of_a_transfer_bought_in_another_uom(self):
		"""The package of rejected material is sized in stock UOM, like every other package."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		item_doc = make_item(
			"_Test Box Batch Item For Rejection",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BOXR-.####"},
		)
		make_uom_conversion_factor("Box", "Nos", 12)

		receipt = make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=24, rate=100
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=24,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			batch_no=batch_no,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].rejected_warehouse = rejected_warehouse
		pr.items[0].uom = "Box"
		pr.items[0].conversion_factor = 12
		pr.items[0].qty = 1
		pr.items[0].rejected_qty = 1
		pr.items[0].received_qty = 2
		pr.submit()
		pr.reload()

		self.assertEqual(
			frappe.db.get_value(
				"Serial and Batch Bundle", pr.items[0].rejected_serial_and_batch_bundle, "total_qty"
			),
			12,
		)

		moved_qty = {
			d.warehouse: d.actual_qty
			for d in frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": pr.name, "is_cancelled": 0},
				fields=["warehouse", "actual_qty"],
			)
		}
		self.assertEqual(moved_qty[transit_warehouse], -24)
		self.assertEqual(moved_qty[to_warehouse], 12)
		self.assertEqual(moved_qty[rejected_warehouse], 12)

	def test_rejected_batch_of_a_transfer_bought_in_another_uom_keeps_its_value(self):
		"""Rejected material is valued per stock unit at the rate it had in transit. The row's
		sales_incoming_rate is per purchase UOM, so a row in Box must not value each Nos at it."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		item_doc = make_item(
			"_Test Box Batch Item For Rejected Value",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BOXV-.####"},
			uoms=[{"uom": "Box", "conversion_factor": 10}],
		)

		receipt = make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=50, rate=7
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=30,
			rate=7,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			batch_no=batch_no,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].rejected_warehouse = rejected_warehouse
		pr.items[0].uom = "Box"
		pr.items[0].conversion_factor = 10
		pr.items[0].qty = 2
		pr.items[0].rejected_qty = 1
		pr.items[0].received_qty = 3
		pr.submit()
		pr.reload()

		self.assertEqual(
			get_stock_value_by_warehouse(pr.name),
			{transit_warehouse: -210, to_warehouse: 140, rejected_warehouse: 70},
		)
		self.assertEqual(
			frappe.db.get_value(
				"Serial and Batch Bundle", pr.items[0].rejected_serial_and_batch_bundle, "total_amount"
			),
			70,
		)
		self.assertFalse(
			frappe.db.exists(
				"GL Entry",
				{"voucher_no": pr.name, "account": "Cost of Goods Sold - TCP1", "is_cancelled": 0},
			)
		)

		# a repost reads the rate from the database, without the row
		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company, charges=120)

		self.assertEqual(get_stock_value_by_warehouse(pr.name)[rejected_warehouse], 70)

	def test_landed_cost_voucher_on_a_receipt_with_rejected_batch_material(self):
		"""A landed cost voucher rebuilds the entries of the receipt; the package of the in-transit
		warehouse has to be reused, or the batch is counted twice."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		item_doc = make_item(
			"_Test Batch Item For LCV Transfer",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIFLT-.####"},
		)

		receipt = make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			batch_no=batch_no,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].qty = 7
		pr.items[0].rejected_qty = 3
		pr.items[0].received_qty = 10
		pr.items[0].rejected_warehouse = rejected_warehouse
		pr.items[0].rejected_serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_doc.name,
					"warehouse": rejected_warehouse,
					"qty": 3,
					"batches": frappe._dict({batch_no: 3}),
					"voucher_type": "Purchase Receipt",
					"type_of_transaction": "Inward",
					"is_rejected": 1,
					"do_not_submit": True,
					"posting_date": pr.posting_date,
					"posting_time": pr.posting_time,
				}
			)
		).name
		pr.save()
		pr.submit()

		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company, charges=120)

		self.assertEqual(frappe.db.get_value("Batch", batch_no, "batch_qty"), 10)

		packages = frappe.get_all(
			"Serial and Batch Bundle",
			filters={
				"voucher_no": pr.name,
				"warehouse": transit_warehouse,
				"docstatus": 1,
				"is_cancelled": 0,
			},
			pluck="total_qty",
		)

		self.assertEqual(packages, [-10])

	def test_landed_cost_voucher_leaves_the_rejected_material_of_a_transfer_alone(self):
		"""A charge is spread over the material the receipt accepted; what was rejected keeps the
		value it arrived in transit with."""
		item_doc = make_item(
			"_Test Batch Item For Charged Transfer",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIFCT-.####"},
		)
		self.assert_rejected_material_of_a_charged_transfer_keeps_its_value(item_doc.name, has_batch=True)

	def test_landed_cost_voucher_leaves_the_rejected_material_of_a_plain_transfer_alone(self):
		"""Same as above for an item without batches, valued outside a bundle."""
		item_code = make_item(properties={"is_stock_item": 1}).name
		self.assert_rejected_material_of_a_charged_transfer_keeps_its_value(item_code)

	def assert_rejected_material_of_a_charged_transfer_keeps_its_value(self, item_code, has_batch=False):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		receipt = make_purchase_receipt(
			item_code=item_code, company=company, warehouse=from_warehouse, qty=10, rate=100
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle) if has_batch else None

		dn = create_delivery_note(
			item_code=item_code,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			batch_no=batch_no,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].qty = 7
		pr.items[0].rejected_qty = 3
		pr.items[0].received_qty = 10
		pr.items[0].rejected_warehouse = rejected_warehouse
		pr.submit()

		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company, charges=120)

		moved_value = {
			d.warehouse: flt(d.stock_value_difference)
			for d in frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": pr.name, "is_cancelled": 0},
				fields=["warehouse", "stock_value_difference"],
			)
		}

		self.assertEqual(moved_value[transit_warehouse], -1000)
		self.assertEqual(moved_value[to_warehouse], 820)
		self.assertEqual(moved_value[rejected_warehouse], 300)

		booked = {}
		for entry in frappe.get_all(
			"GL Entry",
			filters={"voucher_no": pr.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		):
			booked.setdefault(entry.account, 0)
			booked[entry.account] += flt(entry.debit) - flt(entry.credit)

		self.assertEqual(flt(sum(booked.values()), 2), 0)
		self.assertNotIn("Cost of Goods Sold - TCP1", booked)

	def test_return_of_a_fully_rejected_receipt(self):
		"""A receipt that rejected every unit can be sent back."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		company = "_Test Company with perpetual inventory"
		rejected_warehouse = create_warehouse("_Test Fully Rejected Return", company=company)
		item = make_item("_Test Item For A Fully Rejected Receipt").name

		pr = make_purchase_receipt(
			company=company,
			item_code=item,
			warehouse="Stores - TCP1",
			qty=0,
			rejected_qty=10,
			received_qty=10,
			rate=100,
			rejected_warehouse=rejected_warehouse,
			do_not_save=True,
		)
		pr.submit()

		returned = make_return_doc("Purchase Receipt", pr.name)
		returned.submit()

		self.assertEqual(returned.items[0].qty, 0)
		self.assertEqual(returned.items[0].rejected_qty, -10)

		moved_qty = {
			d.warehouse: d.actual_qty
			for d in frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": returned.name, "is_cancelled": 0},
				fields=["warehouse", "actual_qty"],
			)
		}
		self.assertEqual(moved_qty, {rejected_warehouse: -10})

	def test_return_of_only_rejected_qty_of_a_batch_item(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		item = make_item(
			"_Test PR Batch Item For Rejected Only Return",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRORR-.#####",
			},
		).name
		pr = make_purchase_receipt(item_code=item, qty=3, rejected_qty=2, rate=100)

		returned = make_purchase_return(pr.name)
		returned.items[0].update({"qty": 0, "rejected_qty": -1, "received_qty": -1})
		returned.submit()

		self.assertFalse(returned.items[0].serial_and_batch_bundle)
		self.assertEqual(
			frappe.db.get_value(
				"Serial and Batch Bundle", returned.items[0].rejected_serial_and_batch_bundle, "total_qty"
			),
			-1,
		)

	def test_return_of_rejected_qty_bought_in_another_uom(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRRUOM-.#####",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			},
		).name
		pr = make_purchase_receipt(
			item_code=item,
			qty=5,
			rejected_qty=1,
			uom="Box",
			conversion_factor=10,
			rate=100,
		)

		returned = make_purchase_return(pr.name)
		returned.submit()

		self.assertEqual(
			frappe.db.get_value(
				"Serial and Batch Bundle", returned.items[0].rejected_serial_and_batch_bundle, "total_qty"
			),
			-10,
		)

	def test_return_from_rejected_warehouse_bought_in_another_uom(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return_against_rejected_warehouse,
		)

		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRWUOM-.#####",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			},
		).name
		pr = make_purchase_receipt(
			item_code=item, qty=5, rejected_qty=1, uom="Box", conversion_factor=10, rate=100
		)

		returned = make_purchase_return_against_rejected_warehouse(pr.name)
		returned.submit()

		self.assertEqual(
			frappe.db.get_value(
				"Serial and Batch Bundle", returned.items[0].serial_and_batch_bundle, "total_qty"
			),
			-10,
		)

	def test_return_reverses_only_the_actual_valuation_charge_it_carried(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return,
			make_purchase_return_against_rejected_warehouse,
		)

		company = "_Test Company with perpetual inventory"
		rejected_warehouse = get_warehouse(
			company=company, abbr="TCP1", warehouse_name="_Test Rejected Warehouse"
		).name
		pr = make_purchase_receipt(
			company=company,
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			qty=3,
			rejected_qty=2,
			rejected_warehouse=rejected_warehouse,
			rate=100,
			do_not_submit=True,
		)
		pr.append(
			"taxes",
			{
				"category": "Valuation",
				"charge_type": "Actual",
				"account_head": "Expenses Included In Valuation - TCP1",
				"description": "Freight",
				"tax_amount": 30,
			},
		)
		pr.submit()

		# the receipt put the whole charge on the accepted stock
		rejected_return = make_purchase_return_against_rejected_warehouse(pr.name)
		rejected_return.submit()
		self.assertEqual(rejected_return.taxes[0].tax_amount, 0)

		partial_return = make_purchase_return(pr.name)
		partial_return.items[0].update({"qty": -1, "received_qty": -1})
		partial_return.submit()
		self.assertEqual(partial_return.taxes[0].tax_amount, -10)
		self.assertFalse(
			frappe.db.exists(
				"GL Entry",
				{
					"voucher_no": partial_return.name,
					"account": "Cost of Goods Sold - TCP1",
					"is_cancelled": 0,
				},
			)
		)

	def test_return_of_a_fully_rejected_batch_receipt(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		item = make_item(
			"_Test PR Batch Item For Fully Rejected Return",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TFRBR-.#####",
			},
		).name
		pr = make_purchase_receipt(
			item_code=item, qty=0, rejected_qty=2, received_qty=2, rate=100, do_not_save=True
		)
		pr.submit()

		returned = make_purchase_return(pr.name)
		returned.items[0].update({"rejected_qty": -1, "received_qty": -1})
		returned.submit()

		self.assertEqual(
			frappe.db.get_value(
				"Serial and Batch Bundle", returned.items[0].rejected_serial_and_batch_bundle, "total_qty"
			),
			-1,
		)

	def test_return_of_a_transfer_that_rejected_batch_material(self):
		"""Returning the whole receipt puts the accepted and the rejected material back into the
		in-transit warehouse, and leaves the batch qty where it started."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		item_doc = make_item(
			"_Test Batch Item For Returned Transfer",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIFRET-.####"},
		)

		receipt = make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			batch_no=batch_no,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].qty = 7
		pr.items[0].rejected_qty = 3
		pr.items[0].received_qty = 10
		pr.items[0].rejected_warehouse = rejected_warehouse
		pr.items[0].rejected_serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_doc.name,
					"warehouse": rejected_warehouse,
					"qty": 3,
					"batches": frappe._dict({batch_no: 3}),
					"voucher_type": "Purchase Receipt",
					"type_of_transaction": "Inward",
					"is_rejected": 1,
					"do_not_submit": True,
					"posting_date": pr.posting_date,
					"posting_time": pr.posting_time,
				}
			)
		).name
		pr.save()
		pr.submit()

		self.assertEqual(frappe.db.get_value("Batch", batch_no, "batch_qty"), 10)

		pr_return = make_purchase_return(pr.name)
		pr_return.save()
		pr_return.submit()

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pr_return.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "serial_and_batch_bundle"],
		)

		stock_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		self.assertEqual(stock_qty[transit_warehouse], 10)
		self.assertEqual(stock_qty[to_warehouse], -7)
		self.assertEqual(stock_qty[rejected_warehouse], -3)

		package = {d.warehouse: d.serial_and_batch_bundle for d in sl_entries}
		self.assertEqual(
			frappe.db.get_value("Serial and Batch Bundle", package[transit_warehouse], "total_qty"), 10
		)

		self.assertEqual(frappe.db.get_value("Batch", batch_no, "batch_qty"), 10)

	def test_rejecting_serial_numbers_after_the_package_was_built(self):
		"""Rejecting material after the row already has a package tops that package up, so it still
		covers everything that left the in-transit warehouse."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		item_doc = make_item(
			"_Test Serial Item For Topped Up Package",
			{"has_serial_no": 1, "serial_no_series": "SN-SIFTUP-.####"},
		)

		receipt = make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)
		serial_nos = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
			serial_no=serial_nos,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].qty = 4
		pr.items[0].rejected_qty = 6
		pr.items[0].received_qty = 10
		pr.items[0].rejected_warehouse = rejected_warehouse

		# the desk fills the package of the row with the accepted serial numbers alone
		pr.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_doc.name,
					"warehouse": transit_warehouse,
					"qty": -4,
					"serial_nos": serial_nos[:4],
					"voucher_type": "Purchase Receipt",
					"type_of_transaction": "Outward",
					"do_not_submit": True,
					"posting_date": pr.posting_date,
					"posting_time": pr.posting_time,
				}
			)
		).name
		pr.items[0].rejected_serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_doc.name,
					"warehouse": rejected_warehouse,
					"qty": 6,
					"serial_nos": serial_nos[4:],
					"voucher_type": "Purchase Receipt",
					"type_of_transaction": "Inward",
					"is_rejected": 1,
					"do_not_submit": True,
					"posting_date": pr.posting_date,
					"posting_time": pr.posting_time,
				}
			)
		).name
		pr.save()
		pr.submit()

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "serial_and_batch_bundle"],
		)

		stock_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		self.assertEqual(stock_qty[transit_warehouse], -10)
		self.assertEqual(stock_qty[to_warehouse], 4)
		self.assertEqual(stock_qty[rejected_warehouse], 6)

		package = {d.warehouse: d.serial_and_batch_bundle for d in sl_entries}
		self.assertEqual(sorted(get_serial_nos_from_bundle(package[transit_warehouse])), sorted(serial_nos))
		self.assertEqual(sorted(get_serial_nos_from_bundle(package[to_warehouse])), sorted(serial_nos[:4]))

	def test_internal_transfer_with_every_unit_rejected(self):
		"""A receipt that rejects everything still empties the in-transit warehouse, and its entry
		balances."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		item_doc = create_item("Test All Rejected Internal Transfer Item")

		make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].qty = 0
		pr.items[0].rejected_qty = 10
		pr.items[0].received_qty = 10
		pr.items[0].rejected_warehouse = rejected_warehouse
		pr.submit()

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "stock_value_difference"],
		)

		stock_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		self.assertEqual(stock_qty[transit_warehouse], -10)
		self.assertEqual(stock_qty[rejected_warehouse], 10)
		self.assertNotIn(to_warehouse, stock_qty)

		stock_value = {d.warehouse: d.stock_value_difference for d in sl_entries}
		self.assertEqual(stock_value[transit_warehouse], -1000)
		self.assertEqual(stock_value[rejected_warehouse], 1000)

		gl_entries = get_gl_entries("Purchase Receipt", pr.name, skip_cancelled=True)
		booked_value = {d.account: flt(d.debit) - flt(d.credit) for d in gl_entries}

		self.assertEqual(sum(booked_value.values()), 0)
		self.assertEqual(booked_value[get_inventory_account(company, transit_warehouse)], -1000)
		self.assertEqual(booked_value[get_inventory_account(company, rejected_warehouse)], 1000)

	def test_return_from_the_rejected_warehouse_of_an_internal_transfer(self):
		"""Returning rejected material of an internal transfer puts its value back into the
		in-transit warehouse instead of writing it off."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Transfer Rejected", company=company)

		item_doc = create_item("Test Rejected Return Internal Transfer Item")

		make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
		)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.items[0].qty = 0
		pr.items[0].rejected_qty = 10
		pr.items[0].received_qty = 10
		pr.items[0].rejected_warehouse = rejected_warehouse
		pr.submit()

		pr_return = make_return_doc("Purchase Receipt", pr.name, return_against_rejected_qty=True)
		pr_return.save()
		pr_return.submit()

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pr_return.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "stock_value_difference"],
		)

		stock_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		stock_value = {d.warehouse: d.stock_value_difference for d in sl_entries}

		self.assertEqual(stock_qty[transit_warehouse], 10)
		self.assertEqual(stock_qty[rejected_warehouse], -10)
		self.assertEqual(stock_value[transit_warehouse], 1000)
		self.assertEqual(stock_value[rejected_warehouse], -1000)

		booked_value = {
			d.account: flt(d.debit) - flt(d.credit)
			for d in get_gl_entries("Purchase Receipt", pr_return.name, skip_cancelled=True)
		}

		self.assertEqual(sum(booked_value.values()), 0)
		self.assertEqual(booked_value[get_inventory_account(company, transit_warehouse)], 1000)
		self.assertEqual(booked_value[get_inventory_account(company, rejected_warehouse)], -1000)

	def test_internal_transfer_package_holds_the_rounded_stock_qty(self):
		"""The accepted package of an internal receipt with a UOM holds the stock qty its ledger entry posts."""
		item_doc = make_item(
			"_Test Batch Item For Rounded Transfer Package",
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BT-BIFRTP-.####",
				"stock_uom": "Kg",
				"uoms": [{"uom": "Box", "conversion_factor": 0.3356}],
			},
		)
		pr, warehouses, *_ = self.make_transfer_receipt(item_doc, 4, 2)
		pr.items[0].uom = "Box"
		pr.items[0].conversion_factor = 0.3356
		pr.submit()

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": pr.name, "warehouse": warehouses.accepted, "is_cancelled": 0},
			["actual_qty", "serial_and_batch_bundle"],
			as_dict=True,
		)
		self.assertEqual(
			frappe.db.get_value("Serial and Batch Bundle", sle.serial_and_batch_bundle, "total_qty"),
			sle.actual_qty,
		)

	def make_transfer_receipt(self, item_doc, qty, rejected, uom=None, conversion_factor=None):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		company = "_Test Company with perpetual inventory"
		wh = frappe._dict(
			source=create_warehouse("_Test Transfer From", company=company),
			transit=create_warehouse("_Test Transfer Transit", company=company),
			accepted=create_warehouse("_Test Transfer To", company=company),
			rejected=create_warehouse("_Test Transfer Rejected", company=company),
		)
		seed = make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=wh.source, qty=qty + rejected, rate=100
		)
		batch_no = (
			get_batch_from_bundle(seed.items[0].serial_and_batch_bundle) if item_doc.has_batch_no else None
		)
		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=qty + rejected,
			rate=100,
			warehouse=wh.source,
			target_warehouse=wh.transit,
			batch_no=batch_no,
			use_serial_batch_fields=bool(uom),
			do_not_submit=bool(uom),
		)
		if uom:
			dn.items[0].update({"uom": uom, "conversion_factor": conversion_factor})
			dn.submit()

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = wh.accepted
		pr.items[0].qty = qty
		pr.items[0].rejected_qty = rejected
		pr.items[0].received_qty = qty + rejected
		pr.items[0].rejected_warehouse = wh.rejected
		return pr, wh, company, batch_no

	def test_return_of_only_the_rejected_batch_of_an_internal_transfer(self):
		"""A return of only the rejected qty of an internal batch receipt puts it back in transit."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		item_doc = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BT-RORB-.####",
				"stock_uom": "Kg",
			},
			uoms=[{"uom": "Box", "conversion_factor": 0.5}],
		)
		pr, warehouses, *_ = self.make_transfer_receipt(item_doc, 3, 3, uom="Box", conversion_factor=0.5)
		pr.submit()

		pr_return = make_return_doc("Purchase Receipt", pr.name)
		pr_return.items[0].update({"qty": 0, "rejected_qty": -3, "received_qty": -3})
		pr_return.submit()

		stock_qty = {d.warehouse: d.actual_qty for d in get_sl_entries("Purchase Receipt", pr_return.name)}
		self.assertEqual(stock_qty, {warehouses.transit: 1.5, warehouses.rejected: -1.5})
		self.assertEqual(
			get_stock_value_by_warehouse(pr_return.name), {warehouses.transit: 150, warehouses.rejected: -150}
		)

	def test_internal_pr_with_rejected_stock_qty_rounding_to_zero(self):
		"""A rejected qty that rounds to 0 in the stock UOM posts no rejected stock, and can be returned."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		for tag, properties in (
			("Plain", {}),
			("Batch", {"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIRZ-.####"}),
		):
			with self.subTest(tag):
				item_doc = make_item(
					f"_Test {tag} Item For Zero Rejected Stock Qty",
					{"stock_uom": "Kg", "uoms": [{"uom": "Gram", "conversion_factor": 0.001}], **properties},
				)
				pr, warehouses, *_ = self.make_transfer_receipt(
					item_doc, 999, 1, uom="Gram", conversion_factor=0.001
				)
				pr.submit()

				self.assertFalse(pr.items[0].rejected_serial_and_batch_bundle)
				self.assertFalse(
					frappe.db.exists(
						"Stock Ledger Entry", {"voucher_no": pr.name, "warehouse": warehouses.rejected}
					)
				)

				make_return_doc("Purchase Receipt", pr.name).submit()

	def test_removing_the_rejection_moves_the_package_back(self):
		"""A row that no longer rejects anything carries the package of the in-transit warehouse
		again, which is the entry it belongs to."""
		item_doc = make_item(
			"_Test Batch Item For Removed Rejection",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIFRR-.####"},
		)

		pr, warehouses, company, batch_no = self.make_transfer_receipt(item_doc, 7, 3)
		pr.items[0].rejected_serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_doc.name,
					"warehouse": warehouses.rejected,
					"qty": 3,
					"batches": frappe._dict({batch_no: 3}),
					"voucher_type": "Purchase Receipt",
					"type_of_transaction": "Inward",
					"is_rejected": 1,
					"do_not_submit": True,
					"posting_date": pr.posting_date,
					"posting_time": pr.posting_time,
				}
			)
		).name
		pr.save()

		self.assertEqual(
			frappe.db.get_value("Serial and Batch Bundle", pr.items[0].serial_and_batch_bundle, "warehouse"),
			warehouses.accepted,
		)

		pr.items[0].qty = 10
		pr.items[0].rejected_qty = 0
		pr.items[0].rejected_serial_and_batch_bundle = None
		pr.items[0].received_qty = 10
		pr.save()

		self.assertEqual(
			frappe.db.get_value("Serial and Batch Bundle", pr.items[0].serial_and_batch_bundle, "warehouse"),
			warehouses.transit,
		)

		pr.submit()

		stock_qty = {
			d.warehouse: d.actual_qty
			for d in frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": pr.name, "is_cancelled": 0},
				fields=["warehouse", "actual_qty"],
			)
		}

		self.assertEqual(stock_qty[warehouses.transit], -10)
		self.assertEqual(stock_qty[warehouses.accepted], 10)

	def test_rejected_package_is_built_for_a_transfer_that_rejects_batch_material(self):
		"""A receipt of an internal transfer builds no package for rejected material on its own, so
		the row gets one from the material that was delivered into the in-transit warehouse."""
		item_doc = make_item(
			"_Test Batch Item For Built Rejection",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIFBR-.####"},
		)

		pr, warehouses, company, batch_no = self.make_transfer_receipt(item_doc, 7, 3)
		pr.save()

		self.assertTrue(pr.items[0].rejected_serial_and_batch_bundle)
		self.assertEqual(
			frappe.db.get_value(
				"Serial and Batch Bundle",
				pr.items[0].rejected_serial_and_batch_bundle,
				["warehouse", "total_qty", "is_rejected"],
				as_dict=True,
			),
			frappe._dict({"warehouse": warehouses.rejected, "total_qty": 3, "is_rejected": 1}),
		)

		pr.submit()

		stock_qty = {
			d.warehouse: d.actual_qty
			for d in frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": pr.name, "is_cancelled": 0},
				fields=["warehouse", "actual_qty"],
			)
		}

		self.assertEqual(stock_qty[warehouses.transit], -10)
		self.assertEqual(stock_qty[warehouses.accepted], 7)
		self.assertEqual(stock_qty[warehouses.rejected], 3)
		self.assertEqual(frappe.db.get_value("Batch", batch_no, "batch_qty"), 10)

	def test_internal_transfer_pr_incoming_sle_anchored_to_dn_rate(self):
		"""Internal-transfer PR's inward SLE must use DN.incoming_rate even when
		PR.item.valuation_rate was wrong at submit, so divisional_loss does not
		leak to COGS."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.stock_ledger import update_entries_after

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Transfer To", company=company)
		item_doc = create_item("Test Internal Drift Item")

		make_purchase_receipt(
			item_code=item_doc.name,
			company=company,
			posting_date=add_days(today(), -1),
			warehouse=from_warehouse,
			qty=10,
			rate=100,
		)

		dn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=1,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=transit_warehouse,
		)
		self.assertEqual(flt(dn.items[0].incoming_rate), 100.0)

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = to_warehouse
		pr.submit()

		# Simulate the failure path
		frappe.db.set_value(
			"Purchase Receipt Item",
			pr.items[0].name,
			{"sales_incoming_rate": 0, "valuation_rate": 80},
		)
		inward_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"warehouse": to_warehouse,
				"is_cancelled": 0,
			},
			["name", "item_code", "warehouse", "posting_date", "posting_time", "creation"],
			as_dict=True,
		)
		frappe.db.set_value(
			"Stock Ledger Entry",
			inward_sle.name,
			{"incoming_rate": 80, "stock_value_difference": 80},
		)

		update_entries_after(
			{
				"item_code": inward_sle.item_code,
				"warehouse": inward_sle.warehouse,
				"posting_date": inward_sle.posting_date,
				"posting_time": inward_sle.posting_time,
				"sle_id": inward_sle.name,
				"creation": inward_sle.creation,
			}
		)

		refreshed = frappe.db.get_value(
			"Stock Ledger Entry",
			inward_sle.name,
			["incoming_rate", "stock_value_difference"],
			as_dict=True,
		)
		self.assertEqual(flt(refreshed.incoming_rate), 100.0)
		self.assertEqual(flt(refreshed.stock_value_difference), 100.0)

	def test_backdated_transaction_for_internal_transfer_in_trasit_warehouse_for_purchase_invoice(
		self,
	):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import (
			make_purchase_invoice as make_purchase_invoice_for_si,
		)
		from erpnext.accounts.doctype.sales_invoice.mapper import (
			make_inter_company_purchase_invoice,
		)
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		from_warehouse = "_Test Transfer From - TCP1"
		to_warehouse = "_Test Transfer To - TCP1"
		item_doc = create_item("Test Internal Transfer Item")

		target_warehouse = "_Test Transfer Transit - TCP1"

		make_purchase_invoice_for_si(
			item_code=item_doc.name,
			company=company,
			posting_date=add_days(today(), -1),
			warehouse=from_warehouse,
			qty=1,
			update_stock=1,
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			rate=100,
		)

		# Keep stock in advance and make sure that systen won't pick this stock while reposting backdated transaction
		for i in range(1, 4):
			make_purchase_invoice_for_si(
				item_code=item_doc.name,
				company=company,
				posting_date=add_days(today(), -1 * i),
				warehouse=target_warehouse,
				update_stock=1,
				qty=1,
				expense_account="Cost of Goods Sold - TCP1",
				cost_center="Main - TCP1",
				rate=320 * i,
			)

		si1 = create_sales_invoice(
			item_code=item_doc.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			income_account="Sales - TCP1",
			qty=1,
			rate=500,
			update_stock=1,
			warehouse=from_warehouse,
			target_warehouse=target_warehouse,
		)

		self.assertEqual(si1.items[0].rate, 100)

		pi1 = make_inter_company_purchase_invoice(si1.name)
		pi1.items[0].warehouse = to_warehouse
		self.assertEqual(pi1.items[0].rate, 100)
		pi1.update_stock = 1
		pi1.save()
		pi1.submit()

		stk_ledger = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": pi1.doctype, "voucher_no": pi1.name, "warehouse": target_warehouse},
			["stock_value_difference", "outgoing_rate"],
			as_dict=True,
		)

		self.assertEqual(abs(stk_ledger.stock_value_difference), 100)
		self.assertEqual(stk_ledger.outgoing_rate, 100)

		# Backdated purchase receipt entry, the valuation rate should be updated for si1 and pi1
		make_purchase_receipt(
			item_code=item_doc.name,
			company=company,
			posting_date=add_days(today(), -2),
			warehouse=from_warehouse,
			qty=1,
			rate=200,
		)

		si_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": si1.doctype, "voucher_no": si1.name, "warehouse": target_warehouse},
			"stock_value_difference",
		)

		self.assertEqual(abs(si_value), 200.00)

		pi_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": pi1.doctype, "voucher_no": pi1.name, "warehouse": to_warehouse},
			"stock_value_difference",
		)

		self.assertEqual(abs(pi_value), 200.00)
		pi1.load_from_db()

		self.assertEqual(pi1.items[0].valuation_rate, 200)
		self.assertEqual(pi1.items[0].rate, 100)

		Gl = frappe.qb.DocType("GL Entry")

		query = (
			frappe.qb.from_(Gl)
			.select(
				(fn.Sum(Gl.debit) - fn.Sum(Gl.credit)).as_("value"),
			)
			.where((Gl.voucher_type == pi1.doctype) & (Gl.voucher_no == pi1.name))
		).run(as_dict=True)

		self.assertEqual(query[0].value, 0)

	def test_batch_expiry_for_purchase_receipt(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		item = make_item(
			"_Test Batch Item For Return Check",
			{
				"is_purchase_item": 1,
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBIRC.#####",
			},
		)

		pi = make_purchase_receipt(
			qty=1,
			item_code=item.name,
			update_stock=True,
		)

		pi.load_from_db()
		batch_no = get_batch_from_bundle(pi.items[0].serial_and_batch_bundle)
		self.assertTrue(batch_no)

		frappe.db.set_value("Batch", batch_no, "expiry_date", add_days(today(), -1))

		return_pi = make_return_doc(pi.doctype, pi.name)
		return_pi.save().submit()

		self.assertEqual(return_pi.docstatus, 1)

	def test_disable_last_purchase_rate(self):
		from erpnext.stock.get_item_details import get_item_details

		item = make_item(
			"_Test Disable Last Purchase Rate",
			{"is_purchase_item": 1, "is_stock_item": 1},
		)

		frappe.db.set_single_value("Buying Settings", "disable_last_purchase_rate", 1)

		pr = make_purchase_receipt(
			qty=1,
			rate=100,
			item_code=item.name,
		)

		ctx = frappe._dict(pr.items[0].as_dict())
		ctx.update(
			{
				"supplier": pr.supplier,
				"doctype": pr.doctype,
				"conversion_rate": pr.conversion_rate,
				"currency": pr.currency,
				"company": pr.company,
				"posting_date": pr.posting_date,
				"posting_time": pr.posting_time,
			}
		)

		res = get_item_details(ctx)
		self.assertEqual(res.get("last_purchase_rate"), 0)

		frappe.db.set_single_value("Buying Settings", "disable_last_purchase_rate", 0)

		pr = make_purchase_receipt(
			qty=1,
			rate=100,
			item_code=item.name,
		)

		res = get_item_details(ctx)
		self.assertEqual(res.get("last_purchase_rate"), 100)

	def test_validate_received_qty_for_internal_pr(self):
		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"
		from_warehouse = "_Test Transfer From - TCP1"
		target_warehouse = "_Test Transfer Transit - TCP1"
		to_warehouse = "_Test Transfer To - TCP1"

		# Step 1: Create Item
		item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100})

		# Step 2: Create Stock Entry (Material Receipt)
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		make_stock_entry(
			purpose="Material Receipt",
			item_code=item.name,
			qty=20,
			company=company,
			to_warehouse=from_warehouse,
			posting_date=add_days(today(), -3),
		)

		# Step 3: Create Delivery Note with Internal Customer
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		dn = create_delivery_note(
			item_code=item.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=target_warehouse,
		)

		# Step 4: Create Internal Purchase Receipt
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.set_posting_time = 1
		pr.posting_date = today()
		pr.items[0].qty = 15
		pr.items[0].from_warehouse = target_warehouse
		pr.items[0].warehouse = to_warehouse
		pr.items[0].rejected_warehouse = from_warehouse
		pr.save()

		self.assertRaises(frappe.ValidationError, pr.submit)

		# Step 5: Test Over Receipt Allowance
		frappe.db.set_single_value("Stock Settings", "over_delivery_receipt_allowance", 50)

		make_stock_entry(
			purpose="Material Transfer",
			item_code=item.name,
			qty=5,
			company=company,
			from_warehouse=from_warehouse,
			to_warehouse=target_warehouse,
			posting_date=add_days(pr.posting_date, -1),
		)

		pr.reload()
		pr.submit()

		frappe.db.set_single_value("Stock Settings", "over_delivery_receipt_allowance", 0)

	def test_internal_pr_gl_entries(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"
		from_warehouse = "_Test Transfer From - TCP1"
		target_warehouse = "_Test Transfer Transit - TCP1"
		to_warehouse = "_Test Transfer To - TCP1"

		item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100})
		make_stock_entry(
			purpose="Material Receipt",
			item_code=item.name,
			qty=10,
			company=company,
			to_warehouse=from_warehouse,
			posting_date=add_days(today(), -3),
		)

		# Step - 1: Create Delivery Note with Internal Customer
		dn = create_delivery_note(
			item_code=item.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=target_warehouse,
			posting_date=add_days(today(), -2),
		)

		# Step - 2: Create Internal Purchase Receipt
		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].qty = 10
		pr.items[0].from_warehouse = target_warehouse
		pr.items[0].warehouse = to_warehouse
		pr.items[0].rejected_warehouse = from_warehouse
		pr.save()
		pr.submit()

		# Step - 3: Create back-date Stock Reconciliation [After DN and Before PR]
		create_stock_reconciliation(
			item_code=item.name,
			warehouse=target_warehouse,
			qty=10,
			rate=50,
			company=company,
			posting_date=add_days(today(), -1),
		)

		warehouse_account = get_warehouse_account_map(company)
		stock_account_value = frappe.db.get_value(
			"GL Entry",
			{
				"account": warehouse_account[target_warehouse]["account"],
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"is_cancelled": 0,
			},
			fieldname=["credit"],
		)
		stock_diff = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"is_cancelled": 0,
			},
			fieldname=[{"SUM": "stock_value_difference"}],
		)

		# Value of Stock Account should be equal to the sum of Stock Value Difference
		self.assertEqual(stock_account_value, stock_diff)

	def test_internal_pr_reference(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100})
		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"
		from_warehouse = "_Test Transfer From - TCP1"
		target_warehouse = "_Test Transfer Transit - TCP1"
		to_warehouse = "_Test Transfer To - TCP1"

		# Step 2: Create Stock Entry (Material Receipt)
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		make_stock_entry(
			purpose="Material Receipt",
			item_code=item.name,
			qty=15,
			company=company,
			to_warehouse=from_warehouse,
		)

		# Step 3: Create Delivery Note with Internal Customer
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		dn = create_delivery_note(
			item_code=item.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=target_warehouse,
		)

		# Step 4: Create Internal Purchase Receipt
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.inter_company_reference = dn.name
		pr.items[0].qty = 10
		pr.items[0].from_warehouse = target_warehouse
		pr.items[0].warehouse = to_warehouse
		pr.items[0].rejected_warehouse = from_warehouse
		pr.save()

		delivery_note_item = pr.items[0].delivery_note_item
		pr.items[0].delivery_note_item = ""

		self.assertRaises(frappe.ValidationError, pr.save)

		pr.load_from_db()
		pr.items[0].delivery_note_item = delivery_note_item
		pr.save()

	def test_purchase_return_valuation_with_rejected_qty(self):
		item_code = "_Test Item Return Valuation"
		create_item(item_code)

		warehouse = create_warehouse("_Test Warehouse Return Valuation")
		rejected_warehouse = create_warehouse("_Test Rejected Warehouse Return Valuation")

		# Step 1: Create Purchase Receipt with valuation rate 100
		make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=10,
			rate=100,
			rejected_qty=2,
			rejected_warehouse=rejected_warehouse,
		)

		# Step 2: Create One more Purchase Receipt with valuation rate 200
		pr = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=10,
			rate=200,
			rejected_qty=2,
			rejected_warehouse=rejected_warehouse,
		)

		# Step 3: Create Purchase Return for 2 qty
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		pr_return = make_purchase_return(pr.name)
		pr_return.items[0].qty = 2 * -1
		pr_return.items[0].received_qty = 2 * -1
		pr_return.items[0].rejected_qty = 0
		pr_return.items[0].rejected_warehouse = ""
		pr_return.save()
		pr_return.submit()

		data = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pr_return.name, "docstatus": 1},
			fields=[{"SUM": "stock_value_difference", "as": "stock_value_difference"}],
		)[0]

		self.assertEqual(abs(data["stock_value_difference"]), 400.00)

	def test_return_from_rejected_warehouse(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return_against_rejected_warehouse,
		)

		item_code = "_Test Item Return from Rejected Warehouse"
		create_item(item_code)

		warehouse = create_warehouse("_Test Warehouse Return Qty Warehouse")
		rejected_warehouse = create_warehouse("_Test Rejected Warehouse Return Qty Warehouse")

		# Step 1: Create Purchase Receipt with valuation rate 100
		pr = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=10,
			rate=100,
			rejected_qty=2,
			rejected_warehouse=rejected_warehouse,
			do_not_save=1,
		)

		pr.append(
			"items",
			{"item_code": item_code, "qty": 2, "rate": 100, "warehouse": warehouse, "rejected_qty": 0},
		)
		pr.save()
		pr.submit()
		self.assertEqual(len(pr.items), 2)

		pr_return = make_purchase_return_against_rejected_warehouse(pr.name)
		self.assertEqual(len(pr_return.items), 1)
		self.assertEqual(pr_return.items[0].warehouse, rejected_warehouse)
		self.assertEqual(pr_return.items[0].qty, 2.0 * -1)
		self.assertEqual(pr_return.items[0].rejected_qty, 0.0)
		self.assertEqual(pr_return.items[0].rejected_warehouse, "")

	def test_purchase_receipt_with_backdated_landed_cost_voucher(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = "_Test Purchase Item With Landed Cost"
		create_item(item_code)

		warehouse = create_warehouse("_Test Purchase Warehouse With Landed Cost")
		warehouse1 = create_warehouse("_Test Purchase Warehouse With Landed Cost 1")
		warehouse2 = create_warehouse("_Test Purchase Warehouse With Landed Cost 2")
		warehouse3 = create_warehouse("_Test Purchase Warehouse With Landed Cost 3")

		pr = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			posting_date=add_days(today(), -10),
			posting_time="10:59:59",
			qty=100,
			rate=275.00,
		)

		pr_return = make_return_doc("Purchase Receipt", pr.name)
		pr_return.posting_date = add_days(today(), -9)
		pr_return.items[0].qty = 2 * -1
		pr_return.items[0].received_qty = 2 * -1
		pr_return.submit()

		ste1 = make_stock_entry(
			purpose="Material Transfer",
			posting_date=add_days(today(), -8),
			source=warehouse,
			target=warehouse1,
			item_code=item_code,
			qty=20,
			company=pr.company,
		)

		ste1.reload()
		self.assertEqual(ste1.items[0].valuation_rate, 275.00)

		ste2 = make_stock_entry(
			purpose="Material Transfer",
			posting_date=add_days(today(), -7),
			source=warehouse,
			target=warehouse2,
			item_code=item_code,
			qty=20,
			company=pr.company,
		)

		ste2.reload()
		self.assertEqual(ste2.items[0].valuation_rate, 275.00)

		ste3 = make_stock_entry(
			purpose="Material Transfer",
			posting_date=add_days(today(), -6),
			source=warehouse,
			target=warehouse3,
			item_code=item_code,
			qty=20,
			company=pr.company,
		)

		ste3.reload()
		self.assertEqual(ste3.items[0].valuation_rate, 275.00)

		ste4 = make_stock_entry(
			purpose="Material Transfer",
			posting_date=add_days(today(), -5),
			source=warehouse1,
			target=warehouse,
			item_code=item_code,
			qty=20,
			company=pr.company,
		)

		ste4.reload()
		self.assertEqual(ste4.items[0].valuation_rate, 275.00)

		ste5 = make_stock_entry(
			purpose="Material Transfer",
			posting_date=add_days(today(), -4),
			source=warehouse,
			target=warehouse1,
			item_code=item_code,
			qty=20,
			company=pr.company,
		)

		ste5.reload()
		self.assertEqual(ste5.items[0].valuation_rate, 275.00)

		ste6 = make_stock_entry(
			purpose="Material Transfer",
			posting_date=add_days(today(), -3),
			source=warehouse1,
			target=warehouse,
			item_code=item_code,
			qty=20,
			company=pr.company,
		)

		ste6.reload()
		self.assertEqual(ste6.items[0].valuation_rate, 275.00)

		ste7 = make_stock_entry(
			purpose="Material Transfer",
			posting_date=add_days(today(), -3),
			source=warehouse,
			target=warehouse1,
			item_code=item_code,
			qty=20,
			company=pr.company,
		)

		ste7.reload()
		self.assertEqual(ste7.items[0].valuation_rate, 275.00)

		available_qty = frappe.db.get_value(
			"Bin",
			{"item_code": item_code, "warehouse": warehouse},
			"actual_qty",
		)

		new_pr = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=100,
			rate=500,
		)

		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company, charges=2500 * -1)

		pr.reload()
		valuation_rate = pr.items[0].valuation_rate

		ste1.reload()
		self.assertEqual(ste1.items[0].valuation_rate, valuation_rate)

		ste2.reload()
		self.assertEqual(ste2.items[0].valuation_rate, valuation_rate)

		ste3.reload()
		self.assertEqual(ste3.items[0].valuation_rate, valuation_rate)

		ste4.reload()
		self.assertEqual(ste4.items[0].valuation_rate, valuation_rate)

		ste5.reload()
		self.assertEqual(ste5.items[0].valuation_rate, valuation_rate)

		ste6.reload()
		self.assertEqual(ste6.items[0].valuation_rate, valuation_rate)

		ste7.reload()
		self.assertEqual(ste7.items[0].valuation_rate, valuation_rate)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": new_pr.name, "is_cancelled": 0},
			["stock_value", "qty_after_transaction"],
			as_dict=1,
		)

		stock_value = flt(available_qty * valuation_rate) + 50000
		total_stock_qty = available_qty + 100

		self.assertEqual(sle.stock_value, stock_value)
		self.assertEqual(sle.qty_after_transaction, total_stock_qty)

		make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			posting_date=add_days(today(), -12),
			qty=100,
			rate=500,
		)

		total_stock_qty += 100

		qty_after_transaction = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": new_pr.name, "is_cancelled": 0},
			["qty_after_transaction"],
		)

		self.assertEqual(qty_after_transaction, total_stock_qty)

	def test_purchase_receipt_provisional_accounting(self):
		# Step - 1: Create Supplier with Default Currency as USD
		from erpnext.buying.doctype.supplier.test_supplier import create_supplier

		supplier = create_supplier(default_currency="USD")

		# Step - 2: Setup Company for Provisional Accounting
		from erpnext.accounts.doctype.account.test_account import create_account

		provisional_account = create_account(
			account_name="Provision Account",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)
		company = frappe.get_doc("Company", "_Test Company")
		company.enable_provisional_accounting_for_non_stock_items = 1
		company.set_default_account(PROVISIONAL, provisional_account)
		company.save()

		# Step - 3: Create Non-Stock Item
		item = make_item(properties={"is_stock_item": 0})

		# Step - 4: Create Purchase Receipt
		pr = make_purchase_receipt(
			qty=2,
			item_code=item.name,
			company=company.name,
			supplier=supplier.name,
			currency=supplier.default_currency,
		)

		# Test - 1: Total and Base Total should not be the same as the currency is different
		self.assertNotEqual(flt(pr.total, 2), flt(pr.base_total, 2))
		self.assertEqual(flt(pr.total * pr.conversion_rate, 2), flt(pr.base_total, 2))

		# Test - 2: Sum of Debit or Credit should be equal to Purchase Receipt Base Total
		amount = frappe.db.get_value("GL Entry", {"docstatus": 1, "voucher_no": pr.name}, [{"SUM": "debit"}])
		expected_amount = pr.base_total
		self.assertEqual(amount, expected_amount)

		company.enable_provisional_accounting_for_non_stock_items = 0
		company.save()

	def test_purchase_return_status_with_debit_note(self):
		pr = make_purchase_receipt(rejected_qty=10, received_qty=10, rate=100, do_not_save=1)
		pr.items[0].qty = 0
		pr.items[0].stock_qty = 0
		pr.submit()

		return_pr = make_purchase_receipt(
			is_return=1,
			return_against=pr.name,
			qty=0,
			rejected_qty=10 * -1,
			received_qty=10 * -1,
			do_not_save=1,
		)
		return_pr.items[0].qty = 0.0
		return_pr.items[0].stock_qty = 0.0
		return_pr.submit()

		self.assertEqual(return_pr.status, "Return")

		pi = make_purchase_invoice(return_pr.name)
		pi.submit()

		return_pr.reload()
		self.assertEqual(return_pr.status, "Completed")

	def test_purchase_return_with_zero_rate(self):
		company = "_Test Company with perpetual inventory"

		# Step - 1: Create Item
		item, warehouse = (
			make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name,
			"Stores - TCP1",
		)

		# Step - 2: Create Stock Entry (Material Receipt)
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		se = make_stock_entry(
			purpose="Material Receipt",
			item_code=item,
			qty=100,
			basic_rate=100,
			to_warehouse=warehouse,
			company=company,
		)

		# Step - 3: Create Purchase Receipt
		pr = make_purchase_receipt(
			item_code=item,
			qty=5,
			rate=0,
			warehouse=warehouse,
			company=company,
		)

		# Step - 4: Create Purchase Return
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		pr_return = make_return_doc("Purchase Receipt", pr.name)
		pr_return.save()
		pr_return.submit()

		sl_entries = get_sl_entries(pr_return.doctype, pr_return.name)
		gl_entries = get_gl_entries(pr_return.doctype, pr_return.name)

		# Test - 1: SLE Stock Value Difference should be equal to Qty * Average Rate
		average_rate = ((se.items[0].qty * se.items[0].basic_rate) + (pr.items[0].qty * pr.items[0].rate)) / (
			se.items[0].qty + pr.items[0].qty
		)
		expected_stock_value_difference = pr_return.items[0].qty * average_rate
		self.assertEqual(
			flt(sl_entries[0].stock_value_difference, 2), flt(expected_stock_value_difference, 2)
		)

		# Test - 2: GL Entries should be created for Stock Value Difference
		self.assertEqual(len(gl_entries), 2)

		# Test - 3: SLE Stock Value Difference should be equal to Debit or Credit of GL Entries.
		for entry in gl_entries:
			self.assertEqual(abs(entry.debit + entry.credit), abs(sl_entries[0].stock_value_difference))

	def non_internal_transfer_purchase_receipt(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		pr_doc = make_purchase_receipt(do_not_submit=True)
		warehouse = create_warehouse("Internal Transfer Warehouse", pr_doc.company)
		pr_doc.items[0].db_set("target_warehouse", "warehouse")

		pr_doc.reload()

		self.assertEqual(pr_doc.items[0].from_warehouse, warehouse.name)

		pr_doc.save()
		pr_doc.reload()
		self.assertFalse(pr_doc.items[0].from_warehouse)

	def test_use_serial_batch_fields_for_serial_nos(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		frappe.db.set_single_value(
			"Stock Settings", "do_not_update_serial_batch_on_creation_of_auto_bundle", 0
		)

		item_code = make_item(
			"_Test Use Serial Fields Item Serial Item",
			properties={"has_serial_no": 1, "serial_no_series": "SNU-TSFISI-.#####"},
		).name

		serial_nos = [
			"SNU-TSFISI-000011",
			"SNU-TSFISI-000012",
			"SNU-TSFISI-000013",
			"SNU-TSFISI-000014",
			"SNU-TSFISI-000015",
		]

		pr = make_purchase_receipt(
			item_code=item_code,
			qty=5,
			serial_no="\n".join(serial_nos),
			use_serial_batch_fields=1,
			rate=100,
		)

		self.assertEqual(pr.items[0].use_serial_batch_fields, 1)
		self.assertTrue(pr.items[0].serial_no)
		self.assertTrue(pr.items[0].serial_and_batch_bundle)

		sbb_doc = frappe.get_doc("Serial and Batch Bundle", pr.items[0].serial_and_batch_bundle)

		for row in sbb_doc.entries:
			self.assertIn(frappe.db.get_value("Serial No", row.serial_no, "serial_no"), serial_nos)

		serial_nos.remove("SNU-TSFISI-000015")

		sr = create_stock_reconciliation(
			item_code=item_code,
			serial_no="\n".join(serial_nos),
			qty=4,
			warehouse=pr.items[0].warehouse,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		sr.reload()

		serial_nos = get_serial_nos(sr.items[0].current_serial_no)
		self.assertEqual(len(serial_nos), 5)
		self.assertEqual(sr.items[0].current_qty, 5)

		new_serial_nos = get_serial_nos(sr.items[0].serial_no)
		self.assertEqual(len(new_serial_nos), 4)
		self.assertEqual(sr.items[0].qty, 4)
		self.assertEqual(sr.items[0].use_serial_batch_fields, 1)
		self.assertFalse(sr.items[0].current_serial_and_batch_bundle)
		self.assertFalse(sr.items[0].serial_and_batch_bundle)
		self.assertTrue(sr.items[0].current_serial_no)
		sr.submit()

		sr.reload()
		self.assertTrue(sr.items[0].current_serial_and_batch_bundle)
		self.assertTrue(sr.items[0].serial_and_batch_bundle)

		serial_no_status = frappe.db.get_value(
			"Serial No", {"item_code": item_code, "serial_no": "SNU-TSFISI-000015"}, "status"
		)

		self.assertNotEqual(serial_no_status, "Active")

		dn = create_delivery_note(
			item_code=item_code,
			qty=4,
			serial_no="\n".join(new_serial_nos),
			use_serial_batch_fields=1,
		)

		self.assertTrue(dn.items[0].serial_and_batch_bundle)
		self.assertEqual(dn.items[0].qty, 4)
		doc = frappe.get_doc("Serial and Batch Bundle", dn.items[0].serial_and_batch_bundle)
		for row in doc.entries:
			self.assertIn(frappe.db.get_value("Serial No", row.serial_no, "serial_no"), new_serial_nos)

		for sn in new_serial_nos:
			serial_no_status = frappe.db.get_value(
				"Serial No", {"item_code": item_code, "serial_no": sn}, "status"
			)
			self.assertNotEqual(serial_no_status, "Active")

		frappe.db.set_single_value(
			"Stock Settings", "do_not_update_serial_batch_on_creation_of_auto_bundle", 1
		)

	def test_sle_qty_after_transaction(self):
		item = make_item(
			"_Test Item Qty After Transaction",
			properties={"is_stock_item": 1, "valuation_method": "FIFO"},
		).name

		posting_date = today()
		posting_time = nowtime()

		def make_receipt_of_three_rows():
			pr = make_purchase_receipt(
				item_code=item,
				qty=1,
				rate=100,
				posting_date=posting_date,
				posting_time=posting_time,
				do_not_save=1,
			)

			for _i in range(2):
				pr.append(
					"items",
					{
						"item_code": item,
						"qty": 1,
						"rate": 100,
						"warehouse": pr.items[0].warehouse,
						"cost_center": pr.items[0].cost_center,
						"expense_account": pr.items[0].expense_account,
						"uom": pr.items[0].uom,
						"stock_uom": pr.items[0].stock_uom,
						"conversion_factor": pr.items[0].conversion_factor,
					},
				)

			self.assertEqual(len(pr.items), 3)
			pr.save()
			pr.submit()

			return frappe.get_all(
				"Stock Ledger Entry",
				fields=["qty_after_transaction", "creation", "posting_datetime"],
				filters={"voucher_no": pr.name, "is_cancelled": 0},
				order_by="creation",
			)

		for index, d in enumerate(make_receipt_of_three_rows()):
			self.assertEqual(d.qty_after_transaction, 1 + index)

		for index, d in enumerate(make_receipt_of_three_rows()):
			self.assertEqual(d.qty_after_transaction, 4 + index)

	def test_auto_set_batch_based_on_bundle(self):
		item_code = make_item(
			"_Test Auto Set Batch Based on Bundle",
			properties={
				"has_batch_no": 1,
				"batch_number_series": "BATCH-BNU-TASBBB-.#####",
				"create_new_batch": 1,
			},
		).name

		frappe.db.set_single_value(
			"Stock Settings", "do_not_update_serial_batch_on_creation_of_auto_bundle", 0
		)

		pr = make_purchase_receipt(
			item_code=item_code,
			qty=5,
			rate=100,
		)

		self.assertTrue(pr.items[0].batch_no)
		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)
		self.assertEqual(pr.items[0].batch_no, batch_no)

		frappe.db.set_single_value(
			"Stock Settings", "do_not_update_serial_batch_on_creation_of_auto_bundle", 1
		)

	def test_pr_billed_amount_against_return_entry(self):
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_invoice as make_pi_from_pr,
		)

		# Create a Purchase Receipt and Fully Bill it
		pr = make_purchase_receipt(qty=10)
		pi = make_pi_from_pr(pr.name)
		pi.insert()
		pi.submit()

		# Debit Note - 50% Qty & enable updating PR billed amount
		pi_return = make_debit_note(pi.name)
		pi_return.items[0].qty = -5
		pi_return.update_billed_amount_in_purchase_receipt = 1
		pi_return.submit()

		# Check if the billed amount reduced
		pr.reload()
		self.assertEqual(pr.per_billed, 50)

		pi_return.reload()
		pi_return.cancel()

		# Debit Note - 50% Qty & disable updating PR billed amount
		pi_return = make_debit_note(pi.name)
		pi_return.items[0].qty = -5
		pi_return.update_billed_amount_in_purchase_receipt = 0
		pi_return.submit()

		# Check if the billed amount stayed the same
		pr.reload()
		self.assertEqual(pr.per_billed, 100)

	def test_valuation_taxes_lcv_repost_after_billing(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)

		old_perpetual_inventory = erpnext.is_perpetual_inventory_enabled("_Test Company")
		frappe.local.enable_perpetual_inventory["_Test Company"] = 1
		old_inventory_account = get_default_account("_Test Company", INVENTORY)
		set_default_account(
			"_Test Company", STOCK_RECEIVED_BUT_NOT_BILLED, "Stock Received But Not Billed - _TC"
		)
		set_default_account("_Test Company", INVENTORY, "Stock In Hand - _TC")

		pr = make_purchase_receipt(qty=10, rate=1000, do_not_submit=1)
		pr.append(
			"taxes",
			{
				"category": "Valuation and Total",
				"charge_type": "Actual",
				"account_head": "Freight and Forwarding Charges - _TC",
				"tax_amount": 2000,
				"description": "Test",
			},
		)
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		pi.submit()
		make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=2000,
			distribute_charges_based_on="Qty",
			expense_account="Expenses Included In Valuation - _TC",
		)

		gl_entries = get_gl_entries("Purchase Receipt", pr.name, skip_cancelled=True, as_dict=False)
		warehouse_account = get_warehouse_account_map("_Test Company")
		expected_gle = (
			("Stock Received But Not Billed - _TC", 0.0, 10000.0, "Main - _TC"),
			("Freight and Forwarding Charges - _TC", 0.0, 2000.0, "Main - _TC"),
			("Expenses Included In Valuation - _TC", 0.0, 2000.0, "Main - _TC"),
			(warehouse_account[pr.items[0].warehouse]["account"], 14000.0, 0.0, "Main - _TC"),
		)
		self.assertCountEqual(expected_gle, gl_entries)
		frappe.local.enable_perpetual_inventory["_Test Company"] = old_perpetual_inventory
		set_default_account("_Test Company", INVENTORY, old_inventory_account)

	def test_purchase_receipt_with_use_serial_batch_field_for_rejected_qty(self):
		batch_item = make_item(
			"_Test Purchase Receipt Batch Item For Rejected Qty",
			properties={"has_batch_no": 1, "create_new_batch": 1, "is_stock_item": 1},
		).name

		serial_item = make_item(
			"_Test Purchase Receipt Serial Item for Rejected Qty",
			properties={"has_serial_no": 1, "is_stock_item": 1},
		).name

		rej_warehouse = create_warehouse("_Test Purchase Warehouse For Rejected Qty")

		batch_no = "BATCH-BNU-TPRBI-0001"
		serial_nos = ["SNU-TPRSI-0001", "SNU-TPRSI-0002", "SNU-TPRSI-0003"]

		if not frappe.db.exists("Batch", {"item": batch_item, "batch_id": batch_no}):
			frappe.get_doc(
				{
					"doctype": "Batch",
					"batch_id": batch_no,
					"item": batch_item,
				}
			).insert()
		batch_no = frappe.db.get_value("Batch", {"item": batch_item, "batch_id": batch_no}, "name")

		for serial_no in serial_nos:
			if not frappe.db.exists("Serial No", serial_no):
				frappe.get_doc(
					{
						"doctype": "Serial No",
						"item_code": serial_item,
						"serial_no": serial_no,
						"company": "_Test Company",
					}
				).insert()

		pr = make_purchase_receipt(
			item_code=batch_item,
			received_qty=10,
			qty=8,
			rejected_qty=2,
			rejected_warehouse=rej_warehouse,
			use_serial_batch_fields=1,
			batch_no=batch_no,
			rate=100,
			do_not_submit=1,
		)

		pr.append(
			"items",
			{
				"item_code": serial_item,
				"qty": 2,
				"rate": 100,
				"base_rate": 100,
				"item_name": serial_item,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"rejected_qty": 1,
				"warehouse": pr.items[0].warehouse,
				"rejected_warehouse": rej_warehouse,
				"use_serial_batch_fields": 1,
				"serial_no": "\n".join(serial_nos[:2]),
				"rejected_serial_no": serial_nos[2],
			},
		)

		pr.save()
		pr.submit()

		pr.reload()

		for row in pr.items:
			self.assertTrue(row.serial_and_batch_bundle)
			self.assertTrue(row.rejected_serial_and_batch_bundle)

			if row.item_code == batch_item:
				self.assertEqual(row.batch_no, batch_no)
			else:
				self.assertEqual(row.serial_no, "\n".join(serial_nos[:2]))
				self.assertEqual(row.rejected_serial_no, serial_nos[2])

	def test_internal_transfer_with_serial_batch_items_and_their_valuation(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		batch_item_doc = make_item(
			"_Test Batch Item For Stock Transfer",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIFST-.####"},
		)

		serial_item_doc = make_item(
			"_Test Serial No Item For Stock Transfer",
			{"has_serial_no": 1, "serial_no_series": "BT-BIFST-.####"},
		)

		inward_entry = make_purchase_receipt(
			item_code=batch_item_doc.name,
			qty=10,
			rate=150,
			warehouse="Stores - TCP1",
			company="_Test Company with perpetual inventory",
			use_serial_batch_fields=1,
			do_not_submit=1,
		)

		inward_entry.append(
			"items",
			{
				"item_code": serial_item_doc.name,
				"qty": 15,
				"rate": 250,
				"item_name": serial_item_doc.item_name,
				"conversion_factor": 1.0,
				"uom": serial_item_doc.stock_uom,
				"stock_uom": serial_item_doc.stock_uom,
				"warehouse": "Stores - TCP1",
				"use_serial_batch_fields": 1,
			},
		)

		inward_entry.submit()
		inward_entry.reload()

		for row in inward_entry.items:
			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_dn = create_delivery_note(
			item_code=inward_entry.items[0].item_code,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			batch_no=get_batch_from_bundle(inward_entry.items[0].serial_and_batch_bundle),
			use_serial_batch_fields=1,
			do_not_submit=1,
		)

		inter_transfer_dn.append(
			"items",
			{
				"item_code": serial_item_doc.name,
				"qty": 15,
				"rate": 350,
				"item_name": serial_item_doc.item_name,
				"conversion_factor": 1.0,
				"uom": serial_item_doc.stock_uom,
				"stock_uom": serial_item_doc.stock_uom,
				"warehouse": "Stores - TCP1",
				"target_warehouse": "Work In Progress - TCP1",
				"serial_no": "\n".join(
					get_serial_numbers_from_bundle(inward_entry.items[1].serial_and_batch_bundle)
				),
				"use_serial_batch_fields": 1,
			},
		)

		inter_transfer_dn.submit()
		inter_transfer_dn.reload()
		for row in inter_transfer_dn.items:
			if row.item_code == batch_item_doc.name:
				self.assertEqual(row.rate, 150.0)
			else:
				self.assertEqual(row.rate, 250.0)

			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_pr = make_inter_company_purchase_receipt(inter_transfer_dn.name)
		for row in inter_transfer_pr.items:
			row.from_warehouse = "Work In Progress - TCP1"
			row.warehouse = "Stores - TCP1"
		inter_transfer_pr.submit()

		for row in inter_transfer_pr.items:
			if row.item_code == batch_item_doc.name:
				self.assertEqual(row.rate, 150.0)
			else:
				self.assertEqual(row.rate, 250.0)

			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_pr_return = make_return_doc("Purchase Receipt", inter_transfer_pr.name)

		inter_transfer_pr_return.submit()
		inter_transfer_pr_return.reload()
		for row in inter_transfer_pr_return.items:
			self.assertTrue(row.serial_and_batch_bundle)
			if row.item_code == serial_item_doc.name:
				self.assertEqual(row.rate, 250.0)
				serial_nos = get_serial_nos_from_bundle(row.serial_and_batch_bundle)
				for sn in serial_nos:
					serial_no_details = frappe.db.get_value(
						"Serial No", sn, ["status", "warehouse"], as_dict=1
					)
					self.assertEqual(serial_no_details.status, "Active")
					self.assertEqual(serial_no_details.warehouse, "Work In Progress - TCP1")

		inter_transfer_dn_return = make_return_doc("Delivery Note", inter_transfer_dn.name)
		inter_transfer_dn_return.posting_date = today()
		inter_transfer_dn_return.posting_time = nowtime()
		for row in inter_transfer_dn_return.items:
			row.target_warehouse = "Work In Progress - TCP1"

		inter_transfer_dn_return.submit()
		inter_transfer_dn_return.reload()

		for row in inter_transfer_dn_return.items:
			self.assertTrue(row.serial_and_batch_bundle)

	def test_internal_transfer_with_serial_batch_items_without_use_serial_batch_fields(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 0)

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		batch_item_doc = make_item(
			"_Test Batch Item For Stock Transfer USE SERIAL BATCH FIELDS",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "USBF-BT-BIFST-.####"},
		)

		serial_item_doc = make_item(
			"_Test Serial No Item For Stock Transfer USE SERIAL BATCH FIELDS",
			{"has_serial_no": 1, "serial_no_series": "USBF-BT-BIFST-.####"},
		)

		inward_entry = make_purchase_receipt(
			item_code=batch_item_doc.name,
			qty=10,
			rate=150,
			warehouse="Stores - TCP1",
			company="_Test Company with perpetual inventory",
			use_serial_batch_fields=0,
			do_not_submit=1,
		)

		inward_entry.append(
			"items",
			{
				"item_code": serial_item_doc.name,
				"qty": 15,
				"rate": 250,
				"item_name": serial_item_doc.item_name,
				"conversion_factor": 1.0,
				"uom": serial_item_doc.stock_uom,
				"stock_uom": serial_item_doc.stock_uom,
				"warehouse": "Stores - TCP1",
				"use_serial_batch_fields": 0,
			},
		)

		inward_entry.submit()
		inward_entry.reload()

		for row in inward_entry.items:
			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_dn = create_delivery_note(
			item_code=inward_entry.items[0].item_code,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			batch_no=get_batch_from_bundle(inward_entry.items[0].serial_and_batch_bundle),
			use_serial_batch_fields=0,
			do_not_submit=1,
		)

		inter_transfer_dn.append(
			"items",
			{
				"item_code": serial_item_doc.name,
				"qty": 15,
				"rate": 350,
				"item_name": serial_item_doc.item_name,
				"conversion_factor": 1.0,
				"uom": serial_item_doc.stock_uom,
				"stock_uom": serial_item_doc.stock_uom,
				"warehouse": "Stores - TCP1",
				"target_warehouse": "Work In Progress - TCP1",
				"serial_no": "\n".join(
					get_serial_numbers_from_bundle(inward_entry.items[1].serial_and_batch_bundle)
				),
				"use_serial_batch_fields": 0,
			},
		)

		inter_transfer_dn.submit()
		inter_transfer_dn.reload()
		for row in inter_transfer_dn.items:
			if row.item_code == batch_item_doc.name:
				self.assertEqual(row.rate, 150.0)
			else:
				self.assertEqual(row.rate, 250.0)

			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_pr = make_inter_company_purchase_receipt(inter_transfer_dn.name)
		for row in inter_transfer_pr.items:
			row.from_warehouse = "Work In Progress - TCP1"
			row.warehouse = "Stores - TCP1"
		inter_transfer_pr.submit()

		for row in inter_transfer_pr.items:
			if row.item_code == batch_item_doc.name:
				self.assertEqual(row.rate, 150.0)
			else:
				self.assertEqual(row.rate, 250.0)

			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_pr_return = make_return_doc("Purchase Receipt", inter_transfer_pr.name)

		inter_transfer_pr_return.submit()
		inter_transfer_pr_return.reload()
		for row in inter_transfer_pr_return.items:
			self.assertTrue(row.serial_and_batch_bundle)
			if row.item_code == serial_item_doc.name:
				self.assertEqual(row.rate, 250.0)
				serial_nos = get_serial_nos_from_bundle(row.serial_and_batch_bundle)
				for sn in serial_nos:
					serial_no_details = frappe.db.get_value(
						"Serial No", sn, ["status", "warehouse"], as_dict=1
					)
					self.assertEqual(serial_no_details.status, "Active")
					self.assertEqual(serial_no_details.warehouse, "Work In Progress - TCP1")

		inter_transfer_dn_return = make_return_doc("Delivery Note", inter_transfer_dn.name)
		inter_transfer_dn_return.posting_date = today()
		inter_transfer_dn_return.posting_time = nowtime()
		for row in inter_transfer_dn_return.items:
			row.target_warehouse = "Work In Progress - TCP1"

		inter_transfer_dn_return.submit()
		inter_transfer_dn_return.reload()

		for row in inter_transfer_dn_return.items:
			self.assertTrue(row.serial_and_batch_bundle)

		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 1)

	def test_purchase_receipt_bill_for_rejected_quantity_in_purchase_invoice(self):
		item_code = make_item(
			"_Test Purchase Receipt Bill For Rejected Quantity",
			properties={"is_stock_item": 1},
		).name

		pr = make_purchase_receipt(item_code=item_code, qty=5, rate=100)

		return_pr = make_purchase_receipt(
			item_code=item_code,
			is_return=1,
			return_against=pr.name,
			qty=-2,
			do_not_submit=1,
		)
		return_pr.items[0].purchase_receipt_item = pr.items[0].name
		return_pr.submit()
		old_value = frappe.db.get_single_value(
			"Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"
		)

		frappe.db.set_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", 0)
		pi = make_purchase_invoice(pr.name)
		self.assertEqual(pi.items[0].qty, 3)

		frappe.db.set_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", 1)
		pi = make_purchase_invoice(pr.name)
		pi.submit()
		self.assertEqual(pi.items[0].qty, 5)

		frappe.db.set_single_value(
			"Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", old_value
		)

	def test_zero_valuation_rate_for_batched_item(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = make_item(
			"_Test Zero Valuation Rate For the Batch Item",
			{
				"is_purchase_item": 1,
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TZVRFORBATCH.#####",
				"valuation_rate": 200,
			},
		)

		pi = make_purchase_receipt(
			qty=10,
			rate=0,
			item_code=item.name,
		)

		pi.reload()
		batch_no = get_batch_from_bundle(pi.items[0].serial_and_batch_bundle)

		se = make_stock_entry(
			purpose="Material Issue",
			item_code=item.name,
			source=pi.items[0].warehouse,
			qty=10,
			batch_no=batch_no,
			use_serial_batch_fields=0,
		)

		se.submit()

		se.reload()

		self.assertEqual(se.items[0].valuation_rate, 0)
		self.assertEqual(se.items[0].basic_rate, 0)

		sabb_doc = frappe.get_doc("Serial and Batch Bundle", se.items[0].serial_and_batch_bundle)
		for row in sabb_doc.entries:
			self.assertEqual(row.incoming_rate, 0)

	def test_purchase_return_from_accepted_and_rejected_warehouse(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return,
		)

		item = make_item(
			"_Test PR Item With Return From Accepted and Rejected WH",
			{
				"is_purchase_item": 1,
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SD-TZVRFORBATCH.#####",
				"valuation_rate": 200,
			},
		)

		pr = make_purchase_receipt(
			qty=10,
			rejected_qty=5,
			rate=100,
			item_code=item.name,
		)

		pr.reload()
		self.assertTrue(pr.items[0].serial_and_batch_bundle)
		self.assertTrue(pr.items[0].rejected_serial_and_batch_bundle)

		return_pr = make_purchase_return(pr.name)
		return_pr.submit()

		return_pr.reload()
		self.assertTrue(return_pr.items[0].serial_and_batch_bundle)
		self.assertTrue(return_pr.items[0].rejected_serial_and_batch_bundle)

		self.assertEqual(
			return_pr.items[0].qty,
			frappe.db.get_value(
				"Serial and Batch Bundle", return_pr.items[0].serial_and_batch_bundle, "total_qty"
			),
		)

		self.assertEqual(
			return_pr.items[0].rejected_qty,
			frappe.db.get_value(
				"Serial and Batch Bundle", return_pr.items[0].rejected_serial_and_batch_bundle, "total_qty"
			),
		)

	def test_manufacturing_and_expiry_date_for_batch(self):
		item = make_item(
			"_Test Manufacturing and Expiry Date For Batch",
			{
				"is_purchase_item": 1,
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "B-MEBATCH.#####",
				"has_expiry_date": 1,
				"shelf_life_in_days": 5,
			},
		)

		pr = make_purchase_receipt(
			qty=10,
			rate=100,
			item_code=item.name,
			posting_date=today(),
		)

		pr.reload()
		self.assertTrue(pr.items[0].serial_and_batch_bundle)

		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)
		batch = frappe.get_doc("Batch", batch_no)
		self.assertEqual(batch.manufacturing_date, getdate(today()))
		self.assertEqual(batch.expiry_date, getdate(add_days(today(), 5)))

	def test_purchase_return_from_rejected_warehouse(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return_against_rejected_warehouse,
		)

		item_code = "_Test Item Return from Rejected Warehouse 11"
		create_item(item_code)

		warehouse = create_warehouse("_Test Warehouse Return Qty Warehouse 11")
		rejected_warehouse = create_warehouse("_Test Rejected Warehouse Return Qty Warehouse 11")

		# Step 1: Create Purchase Receipt with valuation rate 100
		pr = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=24,
			rate=100,
			rejected_qty=31,
			rejected_warehouse=rejected_warehouse,
		)

		pr_return = make_purchase_return_against_rejected_warehouse(pr.name)
		pr_return.save()
		pr_return.submit()

		self.assertEqual(pr_return.items[0].warehouse, rejected_warehouse)
		self.assertEqual(pr_return.items[0].qty, 31 * -1)
		self.assertEqual(pr_return.items[0].rejected_qty, 0.0)
		self.assertEqual(pr_return.items[0].rejected_warehouse, "")

	def test_tax_account_heads_on_lcv_and_item_repost(self):
		"""
		PO -> PR -> PI
		PR -> LCV
		Backdated `Repost Item valuation` should not merge tax account heads into stock_rbnb, with or without LCV
		"""
		from erpnext.accounts.doctype.account.test_account import create_account
		from erpnext.buying.doctype.purchase_order.test_purchase_order import (
			create_purchase_order,
			make_pr_against_po,
		)
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice

		stock_rbnb = "Stock Received But Not Billed - TCP1"
		stock_in_hand = "Stock In Hand - TCP1"
		test_cc = "Main - TCP1"
		test_company = "_Test Company with perpetual inventory"
		creditors = "Creditors - TCP1"
		lcv_expense_account = "Expenses Included In Valuation - TCP1"

		packaging_charges_account = create_account(
			account_name="Packaging Charges",
			parent_account="Indirect Expenses - TCP1",
			company=test_company,
			account_type="Tax",
		)

		po = create_purchase_order(
			company=test_company, warehouse="Stores - TCP1", qty=10, rate=100, do_not_save=1
		)
		po.taxes = []
		po.append(
			"taxes",
			{
				"category": "Valuation and Total",
				"account_head": packaging_charges_account,
				"cost_center": test_cc,
				"description": "Test",
				"add_deduct_tax": "Add",
				"charge_type": "Actual",
				"tax_amount": 250,
			},
		)
		po.save().submit()

		pr = make_pr_against_po(po.name, received_qty=10)
		expected_pr_gles = [
			{"account": stock_rbnb, "debit": 0.0, "credit": 1000.0, "cost_center": test_cc},
			{"account": stock_in_hand, "debit": 1250.0, "credit": 0.0, "cost_center": test_cc},
			{"account": packaging_charges_account, "debit": 0.0, "credit": 250.0, "cost_center": test_cc},
		]
		self.assertEqual(expected_pr_gles, get_gl_entries(pr.doctype, pr.name, skip_cancelled=True))

		# Make PI against Purchase Receipt
		pi = make_purchase_invoice(pr.name).save().submit()
		pi_gl_entries = get_gl_entries(pi.doctype, pi.name, skip_cancelled=True)
		expected_pi_gles = [
			{"account": stock_rbnb, "debit": 1000.0, "credit": 0.0, "cost_center": test_cc},
			{"account": packaging_charges_account, "debit": 250.0, "credit": 0.0, "cost_center": test_cc},
			{"account": creditors, "debit": 0.0, "credit": 1250.0, "cost_center": None},
		]
		self.assertEqual(expected_pi_gles, pi_gl_entries)

		self.repost_from_day_before(pr)
		self.assertEqual(expected_pr_gles, get_gl_entries(pr.doctype, pr.name, skip_cancelled=True))

		self.create_lcv(pr.doctype, pr.name, test_company, lcv_expense_account)
		expected_pr_gles_after_lcv = [
			{"account": stock_rbnb, "debit": 0.0, "credit": 1000.0, "cost_center": test_cc},
			{"account": stock_in_hand, "debit": 1300.0, "credit": 0.0, "cost_center": test_cc},
			{"account": packaging_charges_account, "debit": 0.0, "credit": 250.0, "cost_center": test_cc},
			{"account": lcv_expense_account, "debit": 0.0, "credit": 50.0, "cost_center": test_cc},
		]
		self.assertEqual(expected_pr_gles_after_lcv, get_gl_entries(pr.doctype, pr.name, skip_cancelled=True))

		self.repost_from_day_before(pr)
		self.assertEqual(expected_pr_gles_after_lcv, get_gl_entries(pr.doctype, pr.name, skip_cancelled=True))

	def repost_from_day_before(self, doc):
		frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Item and Warehouse",
				"item_code": doc.items[0].item_code,
				"warehouse": doc.items[0].warehouse,
				"posting_date": add_days(doc.posting_date, -1),
				"posting_time": "00:00:00",
				"company": doc.company,
				"allow_negative_stock": 1,
				"via_landed_cost_voucher": 0,
				"allow_zero_rate": 0,
			}
		).save().submit()

	def create_lcv(self, receipt_document_type, receipt_document, company, expense_account, charges=50):
		ref_doc = frappe.get_doc(receipt_document_type, receipt_document)

		lcv = frappe.new_doc("Landed Cost Voucher")
		lcv.company = company
		lcv.distribute_charges_based_on = "Qty"
		lcv.set(
			"purchase_receipts",
			[
				{
					"receipt_document_type": receipt_document_type,
					"receipt_document": receipt_document,
					"supplier": ref_doc.supplier,
					"posting_date": ref_doc.posting_date,
					"grand_total": ref_doc.base_grand_total,
				}
			],
		)

		lcv.set(
			"taxes",
			[
				{
					"description": "Testing",
					"expense_account": expense_account,
					"amount": charges,
				}
			],
		)
		lcv.save().submit()
		return lcv

	def test_do_not_use_batchwise_valuation_rate(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item_code = "Test Item for Do Not Use Batchwise Valuation"
		make_item(
			item_code,
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TIDNBV-.#####",
				"valuation_method": "Moving Average",
			},
		)

		# 1st pr for 100 rate
		pr = make_purchase_receipt(
			item_code=item_code,
			qty=1,
			rate=100,
			posting_date=add_days(today(), -2),
		)

		make_purchase_receipt(
			item_code=item_code,
			qty=1,
			rate=200,
			posting_date=add_days(today(), -1),
		)

		dn = create_delivery_note(
			item_code=item_code,
			qty=1,
			rate=300,
			posting_date=today(),
			use_serial_batch_fields=1,
			batch_no=get_batch_from_bundle(pr.items[0].serial_and_batch_bundle),
		)
		dn.reload()
		bundle = dn.items[0].serial_and_batch_bundle

		valuation_rate = frappe.db.get_value("Serial and Batch Bundle", bundle, "avg_rate")
		self.assertEqual(valuation_rate, 100.0)

		doc = frappe.get_doc("Stock Settings")
		doc.do_not_use_batchwise_valuation = 1
		doc.flags.ignore_validate = True
		doc.save()

		pr.repost_future_sle_and_gle(force=True)

		valuation_rate = frappe.db.get_value("Serial and Batch Bundle", bundle, "avg_rate")
		self.assertEqual(valuation_rate, 150)

		doc = frappe.get_doc("Stock Settings")
		doc.do_not_use_batchwise_valuation = 0
		doc.flags.ignore_validate = True
		doc.save()

	def test_status_mapping(self):
		item_code = "item_for_status"
		create_item(item_code)
		create_item("item_for_status")
		warehouse = create_warehouse("Stores")
		supplier = "Test Supplier"
		create_supplier(supplier_name=supplier)
		pr = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=1,
			rate=0,
		)
		self.assertEqual(pr.grand_total, 0.0)
		self.assertEqual(pr.status, "Completed")

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_internal_transfer_for_batch_items_with_cancel(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		batch_item_doc = make_item(
			"_Test Batch Item For Stock Transfer Cancel Case",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "USBF-BT-CANBIFST-.####"},
		)

		serial_item_doc = make_item(
			"_Test Serial No Item For Stock Transfer Cancel Case",
			{"has_serial_no": 1, "serial_no_series": "USBF-BT-CANBIFST-.####"},
		)

		inward_entry = make_purchase_receipt(
			item_code=batch_item_doc.name,
			qty=10,
			rate=150,
			warehouse="Stores - TCP1",
			company="_Test Company with perpetual inventory",
			use_serial_batch_fields=0,
			do_not_submit=1,
		)

		inward_entry.append(
			"items",
			{
				"item_code": serial_item_doc.name,
				"qty": 15,
				"rate": 250,
				"item_name": serial_item_doc.item_name,
				"conversion_factor": 1.0,
				"uom": serial_item_doc.stock_uom,
				"stock_uom": serial_item_doc.stock_uom,
				"warehouse": "Stores - TCP1",
				"use_serial_batch_fields": 0,
			},
		)

		inward_entry.submit()
		inward_entry.reload()

		for row in inward_entry.items:
			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_dn = create_delivery_note(
			item_code=inward_entry.items[0].item_code,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			batch_no=get_batch_from_bundle(inward_entry.items[0].serial_and_batch_bundle),
			use_serial_batch_fields=0,
			do_not_submit=1,
		)

		inter_transfer_dn.append(
			"items",
			{
				"item_code": serial_item_doc.name,
				"qty": 15,
				"rate": 350,
				"item_name": serial_item_doc.item_name,
				"conversion_factor": 1.0,
				"uom": serial_item_doc.stock_uom,
				"stock_uom": serial_item_doc.stock_uom,
				"warehouse": "Stores - TCP1",
				"target_warehouse": "Work In Progress - TCP1",
				"serial_no": "\n".join(
					get_serial_numbers_from_bundle(inward_entry.items[1].serial_and_batch_bundle)
				),
				"use_serial_batch_fields": 0,
			},
		)

		inter_transfer_dn.submit()
		inter_transfer_dn.reload()
		for row in inter_transfer_dn.items:
			if row.item_code == batch_item_doc.name:
				self.assertEqual(row.rate, 150.0)
			else:
				self.assertEqual(row.rate, 250.0)

			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_pr = make_inter_company_purchase_receipt(inter_transfer_dn.name)
		for row in inter_transfer_pr.items:
			row.from_warehouse = "Work In Progress - TCP1"
			row.warehouse = "Stores - TCP1"
		inter_transfer_pr.submit()

		for row in inter_transfer_pr.items:
			if row.item_code == batch_item_doc.name:
				self.assertEqual(row.rate, 150.0)
			else:
				self.assertEqual(row.rate, 250.0)

			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_pr.cancel()
		inter_transfer_dn.cancel()

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 0},
	)
	def test_internal_transfer_for_batch_items_with_cancel_use_serial_batch_fields(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"

		batch_item_doc = make_item(
			"_Test Batch Item For Stock Transfer Cancel Case 11",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "USBF11-BT-CANBIFST-.####"},
		)

		serial_item_doc = make_item(
			"_Test Serial No Item For Stock Transfer Cancel Case 11",
			{"has_serial_no": 1, "serial_no_series": "USBF11-BT-CANBIFST-.####"},
		)

		inward_entry = make_purchase_receipt(
			item_code=batch_item_doc.name,
			qty=10,
			rate=150,
			warehouse="Stores - TCP1",
			company="_Test Company with perpetual inventory",
			use_serial_batch_fields=1,
			do_not_submit=1,
		)

		inward_entry.append(
			"items",
			{
				"item_code": serial_item_doc.name,
				"qty": 15,
				"rate": 250,
				"item_name": serial_item_doc.item_name,
				"conversion_factor": 1.0,
				"uom": serial_item_doc.stock_uom,
				"stock_uom": serial_item_doc.stock_uom,
				"warehouse": "Stores - TCP1",
				"use_serial_batch_fields": 1,
			},
		)

		inward_entry.submit()
		inward_entry.reload()

		for row in inward_entry.items:
			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_dn = create_delivery_note(
			item_code=inward_entry.items[0].item_code,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			batch_no=get_batch_from_bundle(inward_entry.items[0].serial_and_batch_bundle),
			use_serial_batch_fields=1,
			do_not_submit=1,
		)

		inter_transfer_dn.append(
			"items",
			{
				"item_code": serial_item_doc.name,
				"qty": 15,
				"rate": 350,
				"item_name": serial_item_doc.item_name,
				"conversion_factor": 1.0,
				"uom": serial_item_doc.stock_uom,
				"stock_uom": serial_item_doc.stock_uom,
				"warehouse": "Stores - TCP1",
				"target_warehouse": "Work In Progress - TCP1",
				"serial_no": "\n".join(
					get_serial_numbers_from_bundle(inward_entry.items[1].serial_and_batch_bundle)
				),
				"use_serial_batch_fields": 1,
			},
		)

		inter_transfer_dn.submit()
		inter_transfer_dn.reload()
		for row in inter_transfer_dn.items:
			if row.item_code == batch_item_doc.name:
				self.assertEqual(row.rate, 150.0)
			else:
				self.assertEqual(row.rate, 250.0)

			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_pr = make_inter_company_purchase_receipt(inter_transfer_dn.name)
		for row in inter_transfer_pr.items:
			row.from_warehouse = "Work In Progress - TCP1"
			row.warehouse = "Stores - TCP1"
		inter_transfer_pr.submit()

		for row in inter_transfer_pr.items:
			if row.item_code == batch_item_doc.name:
				self.assertEqual(row.rate, 150.0)
			else:
				self.assertEqual(row.rate, 250.0)

			self.assertTrue(row.serial_and_batch_bundle)

		inter_transfer_pr.cancel()
		inter_transfer_dn.cancel()

	def test_sles_with_same_posting_datetime_and_creation(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry
		from erpnext.stock.report.stock_balance.stock_balance import execute

		item_code = "Test Item for SLE with same posting datetime and creation"
		create_item(item_code)

		pr = make_purchase_receipt(
			item_code=item_code,
			qty=10,
			rate=100,
			posting_date="2023-11-06",
			posting_time="00:00:00",
		)

		sr = make_stock_entry(
			item_code=item_code,
			source=pr.items[0].warehouse,
			qty=10,
			posting_date="2023-11-07",
			posting_time="14:28:0.330404",
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": sr.doctype, "voucher_no": sr.name, "item_code": sr.items[0].item_code},
			"name",
		)

		sle_doc = frappe.get_doc("Stock Ledger Entry", sle)
		sle_doc.db_set("creation", "2023-11-07 14:28:01.208930")

		sle_doc.reload()
		self.assertEqual(get_datetime(sle_doc.creation), get_datetime("2023-11-07 14:28:01.208930"))

		sr = make_stock_entry(
			item_code=item_code,
			target=pr.items[0].warehouse,
			qty=50,
			posting_date="2023-11-07",
			posting_time="14:28:0.920825",
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": sr.doctype, "voucher_no": sr.name, "item_code": sr.items[0].item_code},
			"name",
		)

		sle_doc = frappe.get_doc("Stock Ledger Entry", sle)
		sle_doc.db_set("creation", "2023-11-07 14:28:01.044561")

		sle_doc.reload()
		self.assertEqual(get_datetime(sle_doc.creation), get_datetime("2023-11-07 14:28:01.044561"))

		pr.repost_future_sle_and_gle(force=True)

		columns, data = execute(
			filters=frappe._dict(
				{"item_code": [item_code], "warehouse": [pr.items[0].warehouse], "company": pr.company}
			)
		)

		self.assertEqual(data[0].get("bal_qty"), 50.0)

	def test_same_stock_and_transaction_uom_conversion_factor(self):
		item_code = "Test Item for Same Stock and Transaction UOM Conversion Factor"
		create_item(item_code)

		pr = make_purchase_receipt(
			item_code=item_code,
			qty=10,
			rate=100,
			stock_uom="Nos",
			transaction_uom="Nos",
			conversion_factor=10,
		)

		self.assertEqual(pr.items[0].conversion_factor, 1.0)

	def test_conversion_factor_via_shared_target_uom(self):
		transaction_uom = "_Test PR 3 Kg Bag"
		stock_uom = "_Test PR 25 Kg Bag"
		make_uom_conversion_factor(transaction_uom, "Kg", 3)
		make_uom_conversion_factor(stock_uom, "Kg", 25)
		item = make_item("Test Item for Shared Target UOM", {"stock_uom": stock_uom})

		conversion_factor = get_conversion_factor(item.name, transaction_uom).get("conversion_factor")
		pr = make_purchase_receipt(
			item_code=item.name,
			qty=10,
			uom=transaction_uom,
			stock_uom=stock_uom,
			conversion_factor=conversion_factor,
		)

		self.assertEqual(conversion_factor, 0.12)
		self.assertEqual(pr.items[0].stock_qty, 1.2)
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": pr.doctype, "voucher_no": pr.name, "voucher_detail_no": pr.items[0].name},
				"actual_qty",
			),
			1.2,
		)

	def test_purchase_receipt_return_valuation_without_use_serial_batch_field(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		batch_item = make_item(
			"_Test Purchase Receipt Return Valuation Batch Item",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"is_stock_item": 1,
				"batch_number_series": "BRTN-TPRBI-.#####",
			},
		).name

		serial_item = make_item(
			"_Test Purchase Receipt Return Valuation Serial Item",
			properties={"has_serial_no": 1, "is_stock_item": 1, "serial_no_series": "SRTN-TPRSI-.#####"},
		).name

		rej_warehouse = create_warehouse("_Test Purchase Warehouse For Rejected Qty")

		pr = make_purchase_receipt(
			item_code=batch_item,
			received_qty=10,
			qty=8,
			rejected_qty=2,
			rejected_warehouse=rej_warehouse,
			rate=300,
			do_not_submit=1,
			use_serial_batch_fields=0,
		)

		pr.append(
			"items",
			{
				"item_code": serial_item,
				"qty": 2,
				"rate": 100,
				"base_rate": 100,
				"item_name": serial_item,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"rejected_qty": 1,
				"warehouse": pr.items[0].warehouse,
				"use_serial_batch_fields": 0,
				"rejected_warehouse": rej_warehouse,
			},
		)

		pr.save()
		pr.submit()
		pr.reload()

		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)
		rejected_batch_no = get_batch_from_bundle(pr.items[0].rejected_serial_and_batch_bundle)

		self.assertEqual(batch_no, rejected_batch_no)

		return_entry = make_purchase_return(pr.name)

		return_entry.save()
		return_entry.submit()
		return_entry.reload()

		for row in return_entry.items:
			if row.item_code == batch_item:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					pluck="incoming_rate",
				)

				for incoming_rate in bundle_data:
					self.assertEqual(incoming_rate, 300.00)
			else:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					pluck="incoming_rate",
				)

				for incoming_rate in bundle_data:
					self.assertEqual(incoming_rate, 100.00)

		for row in return_entry.items:
			if row.item_code == batch_item:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.rejected_serial_and_batch_bundle},
					pluck="incoming_rate",
				)

				for incoming_rate in bundle_data:
					self.assertEqual(incoming_rate, 0)
			else:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.rejected_serial_and_batch_bundle},
					pluck="incoming_rate",
				)

				for incoming_rate in bundle_data:
					self.assertEqual(incoming_rate, 0)

	def test_purchase_receipt_return_valuation_with_use_serial_batch_field(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		batch_item = make_item(
			"_Test Purchase Receipt Return Valuation With Batch Item",
			properties={"has_batch_no": 1, "create_new_batch": 1, "is_stock_item": 1},
		).name

		serial_item = make_item(
			"_Test Purchase Receipt Return Valuation With Serial Item",
			properties={"has_serial_no": 1, "is_stock_item": 1},
		).name

		rej_warehouse = create_warehouse("_Test Purchase Warehouse For Rejected Qty")

		batch_no = "BATCH-RTN-BNU-TPRBI-0001"
		serial_nos = ["SNU-RTN-TPRSI-0001", "SNU-RTN-TPRSI-0002", "SNU-RTN-TPRSI-0003"]

		if not frappe.db.exists("Batch", {"item": batch_item, "batch_id": batch_no}):
			frappe.get_doc(
				{
					"doctype": "Batch",
					"batch_id": batch_no,
					"item": batch_item,
				}
			).insert()
		batch_no = frappe.db.get_value("Batch", {"item": batch_item, "batch_id": batch_no}, "name")

		for serial_no in serial_nos:
			if not frappe.db.exists("Serial No", serial_no):
				frappe.get_doc(
					{
						"doctype": "Serial No",
						"item_code": serial_item,
						"serial_no": serial_no,
						"company": "_Test Company",
					}
				).insert()

		pr = make_purchase_receipt(
			item_code=batch_item,
			received_qty=10,
			qty=8,
			rejected_qty=2,
			rejected_warehouse=rej_warehouse,
			batch_no=batch_no,
			use_serial_batch_fields=1,
			rate=300,
			do_not_submit=1,
		)

		pr.append(
			"items",
			{
				"item_code": serial_item,
				"qty": 2,
				"rate": 100,
				"base_rate": 100,
				"item_name": serial_item,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"rejected_qty": 1,
				"warehouse": pr.items[0].warehouse,
				"use_serial_batch_fields": 1,
				"rejected_warehouse": rej_warehouse,
				"serial_no": "\n".join(serial_nos[:2]),
				"rejected_serial_no": serial_nos[2],
			},
		)

		pr.save()
		pr.submit()
		pr.reload()

		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)
		rejected_batch_no = get_batch_from_bundle(pr.items[0].rejected_serial_and_batch_bundle)

		self.assertEqual(batch_no, rejected_batch_no)

		return_entry = make_purchase_return(pr.name)

		return_entry.save()
		return_entry.submit()
		return_entry.reload()

		for row in return_entry.items:
			if row.item_code == batch_item:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					pluck="incoming_rate",
				)

				for incoming_rate in bundle_data:
					self.assertEqual(incoming_rate, 300.00)
			else:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					pluck="incoming_rate",
				)

				for incoming_rate in bundle_data:
					self.assertEqual(incoming_rate, 100.00)

		for row in return_entry.items:
			if row.item_code == batch_item:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.rejected_serial_and_batch_bundle},
					pluck="incoming_rate",
				)

				for incoming_rate in bundle_data:
					self.assertEqual(incoming_rate, 0)
			else:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.rejected_serial_and_batch_bundle},
					pluck="incoming_rate",
				)

				for incoming_rate in bundle_data:
					self.assertEqual(incoming_rate, 0)

	def test_purchase_return_partial_debit_note(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)

		return_pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			is_return=1,
			return_against=pr.name,
			qty=-2,
			do_not_submit=1,
		)
		return_pr.items[0].purchase_receipt_item = pr.items[0].name
		return_pr.submit()

		# because new_doc isn't considering is_return portion of status_updater
		returned = frappe.get_doc("Purchase Receipt", return_pr.name)
		returned.update_prevdoc_status()
		pr.load_from_db()

		# Check if Original PR updated
		self.assertEqual(pr.items[0].returned_qty, 2)
		self.assertEqual(pr.per_returned, 40)

		# Create first partial debit_note
		pi_1 = make_purchase_invoice(return_pr.name)
		pi_1.items[0].qty = -1
		pi_1.submit()

		# Check if the first partial debit billing percentage got updated
		return_pr.reload()
		self.assertEqual(return_pr.per_billed, 50)
		self.assertEqual(return_pr.status, "Partly Billed")

		# Create second partial debit_note to complete the debit note
		pi_2 = make_purchase_invoice(return_pr.name)
		pi_2.items[0].qty = -1
		pi_2.submit()

		# Check if the second partial debit note billing percentage got updated
		return_pr.reload()
		self.assertEqual(return_pr.per_billed, 100)
		self.assertEqual(return_pr.status, "Completed")

	def test_do_not_allow_to_inward_same_serial_no_multiple_times(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		frappe.db.set_single_value("Stock Settings", "allow_existing_serial_no", 0)

		item_code = make_item(
			"Test Do Not Allow INWD Item 123", {"has_serial_no": 1, "serial_no_series": "SN-TDAISN-.#####"}
		).name

		pr = make_purchase_receipt(item_code=item_code, qty=1, rate=100, use_serial_batch_fields=1)
		serial_no = get_serial_nos_from_bundle(pr.items[0].serial_and_batch_bundle)[0]

		status = frappe.db.get_value("Serial No", serial_no, "status")
		self.assertEqual(status, "Active")

		make_stock_entry(
			item_code=item_code,
			source=pr.items[0].warehouse,
			qty=1,
			serial_no=frappe.db.get_value("Serial No", serial_no, "serial_no"),
			use_serial_batch_fields=1,
		)

		status = frappe.db.get_value("Serial No", serial_no, "status")
		self.assertNotEqual(status, "Active")

		pr = make_purchase_receipt(
			item_code=item_code, qty=1, rate=100, use_serial_batch_fields=1, do_not_submit=1
		)
		pr.items[0].serial_no = frappe.db.get_value("Serial No", serial_no, "serial_no")
		pr.save()

		self.assertRaises(frappe.exceptions.ValidationError, pr.submit)

		frappe.db.set_single_value("Stock Settings", "allow_existing_serial_no", 1)

	def test_seral_no_return_validation(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return,
		)

		sn_item_code = make_item(
			"Test Serial No for Validation", {"has_serial_no": 1, "serial_no_series": "SN-TSNFVAL-.#####"}
		).name

		pr1 = make_purchase_receipt(item_code=sn_item_code, qty=5, rate=100, use_serial_batch_fields=1)
		pr1_serial_nos = get_serial_numbers_from_bundle(pr1.items[0].serial_and_batch_bundle)

		serial_no_pr = make_purchase_receipt(
			item_code=sn_item_code, qty=5, rate=100, use_serial_batch_fields=1
		)
		serial_no_pr_serial_nos = get_serial_numbers_from_bundle(
			serial_no_pr.items[0].serial_and_batch_bundle
		)

		sn_return = make_purchase_return(serial_no_pr.name)
		sn_return.items[0].qty = -1
		sn_return.items[0].received_qty = -1
		sn_return.items[0].serial_no = pr1_serial_nos[0]
		sn_return.items[0].use_serial_batch_fields = 1
		sn_return.save()
		self.assertRaises(frappe.ValidationError, sn_return.submit)

		sn_return = make_purchase_return(serial_no_pr.name)
		sn_return.items[0].qty = -1
		sn_return.items[0].received_qty = -1
		sn_return.items[0].serial_no = serial_no_pr_serial_nos[0]
		sn_return.save()
		sn_return.submit()

	def test_batch_no_return_validation(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return,
		)

		batch_item_code = make_item(
			"Test Batch No for Validation",
			{"has_batch_no": 1, "batch_number_series": "BT-TSNFVAL-.#####", "create_new_batch": 1},
		).name

		pr1 = make_purchase_receipt(item_code=batch_item_code, qty=5, rate=100, use_serial_batch_fields=1)
		batch_no = get_batch_from_bundle(pr1.items[0].serial_and_batch_bundle)

		batch_no_pr = make_purchase_receipt(
			item_code=batch_item_code, qty=5, rate=100, use_serial_batch_fields=1
		)
		original_batch_no = get_batch_from_bundle(batch_no_pr.items[0].serial_and_batch_bundle)

		batch_return = make_purchase_return(batch_no_pr.name)
		batch_return.items[0].qty = -1
		batch_return.items[0].received_qty = -1
		batch_return.items[0].batch_no = batch_no
		batch_return.items[0].use_serial_batch_fields = 1
		batch_return.save()
		self.assertRaises(frappe.ValidationError, batch_return.submit)

		batch_return = make_purchase_return(batch_no_pr.name)
		batch_return.items[0].qty = -1
		batch_return.items[0].received_qty = -1
		batch_return.items[0].batch_no = original_batch_no
		batch_return.save()
		batch_return.submit()

	def test_return_of_a_disabled_batch(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		item = make_item(
			"_Test PR Disabled Batch Return Item",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TPDBR-.#####",
			},
		).name
		pr = make_purchase_receipt(item_code=item, qty=10, rate=100)
		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", batch_no, "disabled", 1)

		pr_return = make_purchase_return(pr.name)
		pr_return.items[0].update({"qty": -4, "received_qty": -4})
		pr_return.submit()

		bundle = pr_return.items[0].serial_and_batch_bundle
		self.assertEqual(get_batch_from_bundle(bundle), batch_no)
		self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", bundle, "total_qty"), -4)

	def test_pr_status_based_on_invoices_with_update_stock(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as _make_purchase_invoice,
		)
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as _make_purchase_receipt,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import (
			create_purchase_order,
		)

		item_code = "Test Item for PR Status Based on Invoices"
		create_item(item_code)

		po = create_purchase_order(item_code=item_code, qty=10)
		pi = _make_purchase_invoice(po.name)
		pi.update_stock = 1
		pi.items[0].qty = 5
		pi.submit()

		po.reload()
		self.assertEqual(po.per_billed, 50)

		pr = _make_purchase_receipt(po.name)
		self.assertEqual(pr.items[0].qty, 5)
		pr.submit()
		pr.reload()
		self.assertEqual(pr.status, "To Bill")

	def test_recreate_stock_ledgers(self):
		item_code = "Test Item for Recreate Stock Ledgers"
		create_item(item_code)

		pr = make_purchase_receipt(item_code=item_code, qty=10, rate=100)
		pr.submit()

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": pr.doctype, "voucher_no": pr.name},
			pluck="name",
		)

		self.assertTrue(sles)

		for row in sles:
			frappe.db.delete("Stock Ledger Entry", {"name": row})

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": pr.doctype, "voucher_no": pr.name},
			pluck="name",
		)

		self.assertFalse(sles)

		frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Transaction",
				"voucher_type": pr.doctype,
				"voucher_no": pr.name,
				"posting_date": pr.posting_date,
				"posting_time": pr.posting_time,
				"company": pr.company,
				"recreate_stock_ledgers": 1,
			}
		).submit()

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": pr.doctype, "voucher_no": pr.name},
			pluck="name",
		)

		self.assertTrue(sles)

	def test_validate_recreate_stock_ledgers_for_sn_item(self):
		item_code = "Test SN Item for Recreate Stock Ledgers"
		make_item(item_code, {"has_serial_no": 1, "serial_no_series": "SN-TRSLR-.#####"})

		pr = make_purchase_receipt(item_code=item_code, qty=10, rate=100)
		pr.submit()

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": pr.doctype, "voucher_no": pr.name},
			pluck="name",
		)

		self.assertTrue(sles)

		repost_doc = frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Transaction",
				"voucher_type": pr.doctype,
				"voucher_no": pr.name,
				"posting_date": pr.posting_date,
				"posting_time": pr.posting_time,
				"company": pr.company,
				"recreate_stock_ledgers": 1,
			}
		)

		self.assertRaises(frappe.ValidationError, repost_doc.save)

	def test_validate_recreate_stock_ledgers_for_batch_item_without_stock_ledger_entries(self):
		item_code = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-TRSLR-.#####"}
		).name
		pr = make_purchase_receipt(item_code=item_code, qty=10, rate=100)
		frappe.db.delete("Stock Ledger Entry", {"voucher_type": pr.doctype, "voucher_no": pr.name})

		repost_doc = frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Transaction",
				"voucher_type": pr.doctype,
				"voucher_no": pr.name,
				"posting_date": pr.posting_date,
				"posting_time": pr.posting_time,
				"company": pr.company,
				"recreate_stock_ledgers": 1,
			}
		)

		self.assertRaises(frappe.ValidationError, repost_doc.save)

	def test_internal_pr_qty_change_only_single_batch(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		def get_sabb_qty(sabb):
			return frappe.get_value("Serial and Batch Bundle", sabb, "total_qty")

		item = make_item("Item with only Batch", {"has_batch_no": 1})
		item.create_new_batch = 1
		item.save()

		make_purchase_receipt(
			item_code=item.item_code,
			qty=10,
			rate=100,
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
		)

		dn = create_delivery_note(
			item_code=item.item_code,
			qty=10,
			rate=100,
			company="_Test Company with perpetual inventory",
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
		)
		pr = make_inter_company_purchase_receipt(dn.name)

		pr.items[0].warehouse = "Stores - TCP1"
		pr.items[0].qty = 8
		pr.save()

		# Test 1 - Check if SABB qty is changed on first save
		self.assertEqual(abs(get_sabb_qty(pr.items[0].serial_and_batch_bundle)), 8)

		pr.items[0].qty = 6
		pr.items[0].received_qty = 6
		pr.save()

		# Test 2 - Check if SABB qty is changed when saved again
		self.assertEqual(abs(get_sabb_qty(pr.items[0].serial_and_batch_bundle)), 6)

		pr.items[0].qty = 12
		pr.items[0].received_qty = 12

		# Test 3 - OverAllowanceError should be thrown as qty is greater than qty in DN
		self.assertRaises(erpnext.controllers.status_updater.OverAllowanceError, pr.submit)

	def test_internal_pr_of_batch_item_takes_the_value_that_leaves_transit(self):
		"""A batch item received from transit in another UOM is valued at the stock qty that moved."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		company = "_Test Company with perpetual inventory"
		item = make_item(
			"_Test Kg Batch Item For Transit Value",
			{
				"stock_uom": "Kg",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BT-KGTV-.####",
				"uoms": [{"uom": "Kg", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 0.3356}],
			},
		).name
		make_purchase_receipt(
			item_code=item,
			company=company,
			warehouse="Stores - TCP1",
			qty=20,
			rate=100,
			uom="Kg",
			posting_date=add_days(today(), -2),
		)
		dn = create_delivery_note(
			item_code=item,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=4,
			rate=100,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			posting_date=add_days(today(), -1),
			do_not_submit=True,
		)
		dn.items[0].update({"uom": "Box", "conversion_factor": 0.3356})
		dn.submit()

		# received after the delivery, so no repost revalues it
		pr = make_inter_company_purchase_receipt(dn.name)
		pr.update({"set_posting_time": 1, "posting_date": today(), "posting_time": nowtime()})
		pr.items[0].warehouse = "Finished Goods - TCP1"
		pr.submit()

		stock_value = dict(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": pr.name, "is_cancelled": 0},
				fields=["warehouse", "stock_value_difference"],
				as_list=True,
			)
		)
		self.assertEqual(stock_value["Finished Goods - TCP1"], -stock_value["Work In Progress - TCP1"])
		self.assertFalse(get_gl_entries("Purchase Receipt", pr.name))

	def test_landed_cost_keeps_what_internal_pr_took_out_of_transit(self):
		"""A Landed Cost Voucher posts an internal receipt again with the qty it took out of transit."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		company = "_Test Company with perpetual inventory"
		transit = "Work In Progress - TCP1"
		item = make_item(
			"_Test Kg Item For Landed Cost On Transit",
			{
				"stock_uom": "Kg",
				"uoms": [{"uom": "Kg", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 0.3356}],
			},
		).name
		make_purchase_receipt(
			item_code=item,
			company=company,
			warehouse="Stores - TCP1",
			qty=20,
			rate=100,
			uom="Kg",
			posting_date=add_days(today(), -2),
		)
		dn = create_delivery_note(
			item_code=item,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=6,
			rate=100,
			warehouse="Stores - TCP1",
			target_warehouse=transit,
			posting_date=add_days(today(), -1),
			do_not_submit=True,
		)
		dn.items[0].update({"uom": "Box", "conversion_factor": 0.3356})
		dn.submit()

		receipts = []
		for _ in range(2):
			pr = make_inter_company_purchase_receipt(dn.name)
			pr.items[0].update({"qty": 3, "received_qty": 3, "warehouse": "Finished Goods - TCP1"})
			pr.submit()
			receipts.append(pr)

		make_return_doc("Purchase Receipt", receipts[0].name).submit()
		create_landed_cost_voucher("Purchase Receipt", receipts[1].name, company)

		taken_qty = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": receipts[1].name, "warehouse": transit, "is_cancelled": 0},
			"actual_qty",
		)
		self.assertEqual(taken_qty, -1.0)

	def test_landed_cost_keeps_internal_pr_that_rejects_into_transit(self):
		"""A Landed Cost Voucher posts again what an internal receipt that rejects into transit moved."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		dn, transit_warehouse = make_internal_delivery_of_fractional_boxes()
		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].update(
			{
				"warehouse": create_warehouse("_Test Transfer To", company=dn.company),
				"qty": 4,
				"rejected_qty": 2,
				"received_qty": 6,
				"rejected_warehouse": transit_warehouse,
			}
		)
		pr.submit()
		create_landed_cost_voucher("Purchase Receipt", pr.name, dn.company)

		transit_qty = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pr.name, "warehouse": transit_warehouse, "is_cancelled": 0},
			pluck="actual_qty",
			order_by="actual_qty",
		)
		self.assertEqual(transit_qty, [-2.01, 0.67])

	def test_internal_pr_qty_change_in_another_uom(self):
		"""Changing the qty of a draft internal receipt resizes its package in stock UOM."""
		item = make_item(
			"_Test Box Batch Item For Qty Change",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BOXQ-.####"},
		)
		make_uom_conversion_factor("Box", "Nos", 12)

		pr, *_ = self.make_transfer_receipt(item, 24, 0)
		pr.items[0].update({"uom": "Box", "conversion_factor": 12, "qty": 2, "received_qty": 2})
		pr.save()

		pr.items[0].update({"qty": 1, "received_qty": 1})
		pr.save()

		total_qty = frappe.db.get_value(
			"Serial and Batch Bundle", pr.items[0].serial_and_batch_bundle, "total_qty"
		)
		self.assertEqual(abs(total_qty), 12)

	def test_internal_pr_uom_change_resizes_package(self):
		"""Changing only the UOM of a draft internal receipt resizes its package."""
		item = make_item(
			"_Test Box Batch Item For UOM Change",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BOXU-.####"},
		)
		make_uom_conversion_factor("Box", "Nos", 12)

		pr, *_ = self.make_transfer_receipt(item, 24, 0)
		pr.items[0].update({"uom": "Box", "conversion_factor": 12, "qty": 2, "received_qty": 2})
		pr.save()

		pr.items[0].update({"uom": "Nos", "conversion_factor": 1})
		pr.save()

		total_qty = frappe.db.get_value(
			"Serial and Batch Bundle", pr.items[0].serial_and_batch_bundle, "total_qty"
		)
		self.assertEqual(abs(total_qty), 2)

	def test_internal_pr_rejected_qty_change_resizes_rejected_package(self):
		"""Changing the rejected qty of a draft internal receipt resizes its rejected package."""
		item = make_item(
			"_Test Batch Item For Rejected Qty Change",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIRQC-.####"},
		)

		pr, *_ = self.make_transfer_receipt(item, 1, 2)
		pr.save()

		pr.items[0].update({"rejected_qty": 1, "received_qty": 2})
		pr.save()

		total_qty = frappe.db.get_value(
			"Serial and Batch Bundle", pr.items[0].rejected_serial_and_batch_bundle, "total_qty"
		)
		self.assertEqual(abs(total_qty), 1)

	def test_internal_pr_rejected_qty_cleared_removes_rejected_package(self):
		"""Setting the rejected qty of a draft internal receipt to 0 removes its rejected package."""
		item = make_item(
			"_Test Batch Item For Rejected Qty Cleared",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIRQX-.####"},
		)

		pr, *_ = self.make_transfer_receipt(item, 1, 2)
		pr.save()
		package = pr.items[0].rejected_serial_and_batch_bundle
		self.assertTrue(package)

		pr.items[0].update({"rejected_qty": 0, "received_qty": 1})
		pr.save()

		self.assertFalse(pr.items[0].rejected_serial_and_batch_bundle)
		self.assertFalse(frappe.db.exists("Serial and Batch Bundle", package))

	def test_internal_pr_accepted_qty_cleared_removes_accepted_package(self):
		"""Rejecting all of a draft internal receipt removes its accepted package."""
		item = make_item(
			"_Test Batch Item For Accepted Qty Cleared",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIAQX-.####"},
		)

		pr, *_ = self.make_transfer_receipt(item, 1, 2)
		pr.save()
		package = pr.items[0].serial_and_batch_bundle
		self.assertTrue(package)

		pr.items[0].update({"qty": 0, "rejected_qty": 3})
		pr.save()

		self.assertFalse(pr.items[0].serial_and_batch_bundle)
		self.assertFalse(frappe.db.exists("Serial and Batch Bundle", package))

	def test_valuation_rate_for_rejected_materials(self):
		item = make_item("Test Item with Rej Material Valuation", {"is_stock_item": 1})
		company = "_Test Company with perpetual inventory"

		warehouse = create_warehouse(
			"_Test In-ward Warehouse",
			company="_Test Company with perpetual inventory",
		)

		rej_warehouse = create_warehouse(
			"_Test Warehouse - Rejected Material",
			company="_Test Company with perpetual inventory",
		)

		frappe.db.set_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", 1)

		frappe.db.set_single_value("Buying Settings", "set_valuation_rate_for_rejected_materials", 1)

		pr = make_purchase_receipt(
			item_code=item.name,
			qty=10,
			rate=100,
			company=company,
			warehouse=warehouse,
			rejected_qty=5,
			rejected_warehouse=rej_warehouse,
		)

		stock_received_but_not_billed_account = get_default_account(company, STOCK_RECEIVED_BUT_NOT_BILLED)

		rejected_item_cost = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"warehouse": rej_warehouse,
			},
			"stock_value_difference",
		)

		self.assertEqual(rejected_item_cost, 500)

		srbnb_cost = frappe.db.get_value(
			"GL Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"account": stock_received_but_not_billed_account,
			},
			"credit",
		)

		self.assertEqual(srbnb_cost, 1500)

		frappe.db.set_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", 0)

		frappe.db.set_single_value("Buying Settings", "set_valuation_rate_for_rejected_materials", 0)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{"bill_for_rejected_quantity_in_purchase_invoice": 1, "set_valuation_rate_for_rejected_materials": 1},
	)
	def test_valuation_rate_for_rejected_materials_with_serial_no(self):
		item = make_item(
			"Test Serial Item with Rej Material Valuation",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SNU-TSIRMV-.#####"},
		)
		company = "_Test Company with perpetual inventory"

		warehouse = create_warehouse(
			"_Test In-ward Warehouse",
			company="_Test Company with perpetual inventory",
		)

		rej_warehouse = create_warehouse(
			"_Test Warehouse - Rejected Material",
			company="_Test Company with perpetual inventory",
		)

		pr = make_purchase_receipt(
			item_code=item.name,
			qty=10,
			rate=100,
			company=company,
			warehouse=warehouse,
			rejected_qty=5,
			rejected_warehouse=rej_warehouse,
		)

		stock_received_but_not_billed_account = get_default_account(company, STOCK_RECEIVED_BUT_NOT_BILLED)

		rejected_item_cost = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"warehouse": rej_warehouse,
			},
			"stock_value_difference",
		)

		self.assertEqual(rejected_item_cost, 500)

		srbnb_cost = frappe.db.get_value(
			"GL Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"account": stock_received_but_not_billed_account,
			},
			"credit",
		)

		self.assertEqual(srbnb_cost, 1500)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{"bill_for_rejected_quantity_in_purchase_invoice": 1, "set_valuation_rate_for_rejected_materials": 1},
	)
	def test_valuation_rate_for_rejected_materials_without_accepted_materials(self):
		item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "Nos"},
			uoms=[{"uom": "Box", "conversion_factor": 2}],
		)
		company = "_Test Company with perpetual inventory"
		rej_warehouse = create_warehouse("_Test Warehouse - Rejected Material", company=company)
		stock_account = get_inventory_account(company, rej_warehouse)
		accrual_account = get_default_account(company, STOCK_RECEIVED_BUT_NOT_BILLED)

		for currency, exchange_rate, uom, conversion_factor in (
			("INR", 1, "Nos", 1),
			("USD", 83, "Nos", 1),
			("USD", 83, "Box", 2),
		):
			with self.subTest(currency=currency, uom=uom):
				pr = make_purchase_receipt(
					item_code=item.name,
					qty=0,
					rejected_qty=5,
					received_qty=5,
					rate=10,
					currency=currency,
					conversion_rate=exchange_rate,
					uom=uom,
					stock_uom="Nos",
					conversion_factor=conversion_factor,
					company=company,
					warehouse="Stores - TCP1",
					rejected_warehouse=rej_warehouse,
				)
				self.assertEqual(pr.items[0].base_net_rate, 10 * exchange_rate)
				self.assertEqual(pr.items[0].valuation_rate, 10 * exchange_rate / conversion_factor)
				stock_value = 50 * exchange_rate
				self.assertEqual(
					[
						(row.warehouse, row.actual_qty, row.stock_value_difference)
						for row in get_sl_entries(pr.doctype, pr.name)
					],
					[(rej_warehouse, 5 * conversion_factor, stock_value)],
				)
				self.assertEqual(
					sorted(
						(row.account, row.debit, row.credit) for row in get_gl_entries(pr.doctype, pr.name)
					),
					sorted([(stock_account, stock_value, 0), (accrual_account, 0, stock_value)]),
				)

				pr.cancel()
				self.assertFalse(get_gl_entries(pr.doctype, pr.name, skip_cancelled=True))
				self.assertEqual(
					frappe.db.get_value(
						"Bin",
						{"item_code": item.name, "warehouse": rej_warehouse},
						["actual_qty", "stock_value"],
					),
					(0, 0),
				)

	def test_no_valuation_rate_for_rejected_materials(self):
		item = make_item("Test Item with Rej Material No Valuation", {"is_stock_item": 1})
		company = "_Test Company with perpetual inventory"

		warehouse = create_warehouse(
			"_Test In-ward Warehouse",
			company="_Test Company with perpetual inventory",
		)

		rej_warehouse = create_warehouse(
			"_Test Warehouse - Rejected Material",
			company="_Test Company with perpetual inventory",
		)

		frappe.db.set_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", 0)

		frappe.db.set_single_value("Buying Settings", "set_valuation_rate_for_rejected_materials", 0)

		pr = make_purchase_receipt(
			item_code=item.name,
			qty=10,
			rate=100,
			company=company,
			warehouse=warehouse,
			rejected_qty=5,
			rejected_warehouse=rej_warehouse,
		)

		stock_received_but_not_billed_account = get_default_account(company, STOCK_RECEIVED_BUT_NOT_BILLED)

		rejected_item_cost = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"warehouse": rej_warehouse,
			},
			"stock_value_difference",
		)

		self.assertEqual(rejected_item_cost, 0.0)

		srbnb_cost = frappe.db.get_value(
			"GL Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"account": stock_received_but_not_billed_account,
			},
			"credit",
		)

		self.assertEqual(srbnb_cost, 1000)

	def test_purchase_expense_account(self):
		frappe.db.set_single_value("Accounts Settings", "book_stock_expense_gl_entries", 1)
		item = "Test Item with Purchase Expense Account"
		make_item(item, {"is_stock_item": 1})
		company = "_Test Company with perpetual inventory"

		expense_account = "_Test Account Purchase Expense - TCP1"
		expense_contra_account = "_Test Account Purchase Contra Expense - TCP1"
		if not frappe.db.exists("Account", expense_account):
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "_Test Account Purchase Expense",
					"parent_account": "Stock Expenses - TCP1",
					"company": company,
					"is_group": 0,
					"root_type": "Expense",
				}
			).insert()

		if not frappe.db.exists("Account", expense_contra_account):
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "_Test Account Purchase Contra Expense",
					"parent_account": "Stock Expenses - TCP1",
					"company": company,
					"is_group": 0,
					"root_type": "Expense",
				}
			).insert()

		item_doc = frappe.get_doc("Item", item)
		item_doc.append(
			"item_defaults",
			{
				"company": company,
				"default_warehouse": "Stores - TCP1",
				"purchase_expense_account": expense_account,
				"purchase_expense_contra_account": expense_contra_account,
			},
		)

		item_doc.save()

		pr = make_purchase_receipt(
			item_code=item,
			qty=10,
			rate=100,
			company=company,
			warehouse="Stores - TCP1",
		)

		gl_entries = get_gl_entries(pr.doctype, pr.name)
		accounts = [d.account for d in gl_entries]
		self.assertIn(expense_account, accounts)
		self.assertIn(expense_contra_account, accounts)

		for row in gl_entries:
			if row.account == expense_account:
				self.assertEqual(row.debit, 1000)
			if row.account == expense_contra_account:
				self.assertEqual(row.credit, 1000)

	def test_repost_gl_entries(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = "Test Item for Repost GL Entries"
		make_item(item, {"is_stock_item": 1})
		company = "_Test Company with perpetual inventory"

		account = "Reposting Adjustment - TCP1"
		if not frappe.db.exists("Account", account):
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "Reposting Adjustment",
					"parent_account": "Stock Expenses - TCP1",
					"company": company,
					"is_group": 0,
					"account_type": "Expense Account",
				}
			).insert()

		se = make_stock_entry(
			item_code=item,
			qty=10,
			rate=100,
			company=company,
			target="Stores - TCP1",
		)

		gl_entries = get_gl_entries(se.doctype, se.name)
		for row in gl_entries:
			self.assertIn(row.account, ["Stock In Hand - TCP1", "Stock Adjustment - TCP1"])

		se.items[0].db_set("expense_account", account)
		se.reload()

		repost_doc = frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Transaction",
				"voucher_type": se.doctype,
				"voucher_no": se.name,
				"posting_date": se.posting_date,
				"posting_time": se.posting_time,
				"company": se.company,
				"repost_only_accounting_ledgers": 1,
			}
		)

		repost_doc.submit()

		gl_entries = get_gl_entries(se.doctype, se.name)
		for row in gl_entries:
			self.assertIn(row.account, ["Stock In Hand - TCP1", account])

	def test_lcv_for_repack_entry(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		for item in [
			"Potatoes Raw Material Item",
			"Fries Finished Goods Item",
		]:
			create_item(item)

		pr = make_purchase_receipt(
			item_code="Potatoes Raw Material Item",
			warehouse="_Test Warehouse - _TC",
			qty=100,
			rate=50,
		)

		wh1 = create_warehouse("WH A1", company=pr.company)
		wh2 = create_warehouse("WH A2", company=pr.company)

		ste = make_stock_entry(
			purpose="Repack",
			source="_Test Warehouse - _TC",
			item_code="Potatoes Raw Material Item",
			qty=100,
			company=pr.company,
			do_not_save=1,
		)

		ste.append(
			"items",
			{
				"item_code": "Fries Finished Goods Item",
				"qty": 50,
				"t_warehouse": wh1,
			},
		)

		ste.append(
			"items",
			{
				"item_code": "Fries Finished Goods Item",
				"qty": 50,
				"t_warehouse": wh2,
			},
		)

		ste.insert()
		ste.submit()
		ste.reload()

		for row in ste.items:
			if row.t_warehouse:
				self.assertEqual(row.valuation_rate, 50)

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": ste.doctype, "voucher_no": ste.name, "actual_qty": (">", 0)},
			pluck="stock_value_difference",
		)

		self.assertEqual(sles, [2500.0, 2500.0])

		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company, charges=2000 * -1)

		ste.reload()

		for row in ste.items:
			if row.t_warehouse:
				self.assertEqual(row.valuation_rate, 30)

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": ste.doctype, "voucher_no": ste.name, "actual_qty": (">", 0)},
			pluck="stock_value_difference",
		)

		self.assertEqual(sles, [1500.0, 1500.0])

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_multiple_transactions_with_same_posting_datetime(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.stock_ledger import NegativeStockError

		item_code = make_item(
			"Test Item for Multiple Txn with Same Posting Datetime", {"is_stock_item": 1}
		).name

		pr = make_purchase_receipt(
			item_code=item_code,
			qty=100,
			rate=100,
			posting_date=today(),
			posting_time="10:00:00",
		)

		create_delivery_note(
			item_code=item_code,
			qty=100,
			rate=100,
			posting_date=today(),
			posting_time="10:00:00",
		)

		make_purchase_receipt(
			item_code=item_code,
			qty=150,
			rate=100,
			posting_date=today(),
			posting_time="10:00:00",
		)

		self.assertRaises(NegativeStockError, pr.cancel)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"maintain_same_rate": 0,
			"allow_multiple_items": 1,
		},
	)
	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 100})
	def test_set_lcv_from_pi_created_against_po(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_pi_against_po,
		)
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_pr_against_po,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item_code = create_item("Test Item for LCV from PI against PO").name

		po = create_purchase_order(item_code=item_code, qty=10, rate=400)
		pr = make_pr_against_po(po.name)
		pr.items[0].qty = 5
		item = frappe.copy_doc(pr.items[0])
		item.qty = 2
		pr.append("items", item)

		item = frappe.copy_doc(pr.items[0])
		item.qty = 3
		pr.append("items", item)
		pr.submit()

		pi = make_pi_against_po(po.name)
		pi.items[0].rate = 500
		pi.submit()

		pr.reload()
		for row in pr.items:
			self.assertTrue(row.amount_difference_with_purchase_invoice)
			amt_diff = 5000 * (row.qty / 10) - row.amount
			self.assertEqual(row.amount_difference_with_purchase_invoice, amt_diff)

	def test_purchase_return_with_and_without_return_against_rejected_qty(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return as _make_purchase_return,
		)
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return_against_rejected_warehouse,
		)

		item_code = create_item("Test Item for PR against Rejected Qty").name
		warehouse = "_Test Warehouse - _TC"

		rejected_wh = "_Test Rejected Warehouse - _TC"

		pr = make_purchase_receipt(
			item_code=item_code,
			qty=10,
			rejected_qty=5,
			rate=100,
			warehouse=warehouse,
			rejected_warehouse=rejected_wh,
		)

		# Purchase Return against rejected qty partially
		return_entry = make_purchase_return_against_rejected_warehouse(pr.name)
		return_entry.items[0].qty = -2
		return_entry.items[0].received_qty = -2
		return_entry.save()
		return_entry.submit()
		pr.reload()

		# Purchase Return against rejected qty partially
		return_entry = _make_purchase_return(pr.name)

		self.assertEqual(return_entry.items[0].qty, -10)
		self.assertEqual(return_entry.items[0].rejected_qty, -3)  # 5-2=3

		return_entry.items[0].qty = -8
		return_entry.items[0].stock_qty = -8
		return_entry.items[0].received_qty = -11

		return_entry.save()
		return_entry.submit()

		pr.reload()

		# Purchase Return against rejected qty partially
		return_entry = _make_purchase_return(pr.name)

		self.assertEqual(return_entry.items[0].qty, -2)
		self.assertEqual(return_entry.items[0].rejected_qty, 0)  # 3-3=0

	def test_rejected_warehouse_return_after_accepted_return(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return,
			make_purchase_return_against_rejected_warehouse,
		)

		pr = make_purchase_receipt(
			qty=5,
			rejected_qty=5,
			warehouse="_Test Warehouse - _TC",
			rejected_warehouse="_Test Rejected Warehouse - _TC",
		)

		accepted_return = make_purchase_return(pr.name)
		accepted_return.items[0].rejected_qty = 0
		accepted_return.submit()

		rejected_return = make_purchase_return_against_rejected_warehouse(pr.name)
		over_return = make_purchase_return_against_rejected_warehouse(pr.name)
		rejected_return.submit()

		over_return.items[0].qty = -1
		over_return.items[0].received_qty = -1
		self.assertRaises(StockOverReturnError, over_return.save)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	@ERPNextTestSuite.change_settings("Buying Settings", {"set_valuation_rate_for_rejected_materials": 1})
	def test_rejected_warehouse_return_takes_back_the_rejected_stock_value(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return_against_rejected_warehouse,
		)

		company = "_Test Company with perpetual inventory"
		item = make_item(
			"_Test Item Rejected In Rounded Boxes",
			{"stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": 0.3356}]},
		).name
		pr = make_purchase_receipt(
			company=company,
			item_code=item,
			warehouse="Stores - TCP1",
			rejected_warehouse=create_warehouse("_Test Warehouse - Rejected Material", company=company),
			qty=4,
			rejected_qty=2,
			rate=100,
			do_not_save=1,
		)
		pr.items[0].uom = "Box"
		pr.items[0].conversion_factor = 0.3356
		pr.append(
			"taxes",
			{
				"account_head": "_Test Account Customs Duty - TCP1",
				"add_deduct_tax": "Add",
				"category": "Valuation",
				"charge_type": "On Net Total",
				"cost_center": "Main - TCP1",
				"description": "Freight",
				"rate": 10,
			},
		)
		pr.submit()

		rejected_return = make_purchase_return_against_rejected_warehouse(pr.name)
		rejected_return.submit()

		srbnb_account = get_default_account(company, STOCK_RECEIVED_BUT_NOT_BILLED)
		srbnb_debit = frappe.db.get_value(
			"GL Entry",
			{"voucher_no": rejected_return.name, "account": srbnb_account, "is_cancelled": 0},
			"debit",
		)

		# 0.67 Kg rejected at 100 per 0.3356 Kg, as the receipt credited it
		self.assertEqual(srbnb_debit, 199.64)

	def test_rejected_qty_return_after_accepted_qty_return(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		pr = make_purchase_receipt(
			qty=5,
			rejected_qty=5,
			warehouse="_Test Warehouse - _TC",
			rejected_warehouse="_Test Rejected Warehouse - _TC",
		)

		accepted_return = make_purchase_return(pr.name)
		accepted_return.items[0].rejected_qty = 0
		accepted_return.submit()

		rejected_return = make_purchase_return(pr.name)
		self.assertEqual(rejected_return.items[0].qty, 0)
		self.assertEqual(rejected_return.items[0].rejected_qty, -5)
		rejected_return.submit()

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	def test_rejected_warehouse_return_rows_share_the_rejected_qty(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return_against_rejected_warehouse,
		)

		pr = make_purchase_receipt(
			qty=5,
			rejected_qty=5,
			warehouse="_Test Warehouse - _TC",
			rejected_warehouse="_Test Rejected Warehouse - _TC",
		)

		return_doc = make_purchase_return_against_rejected_warehouse(pr.name)
		return_doc.items[0].qty = -3
		return_doc.items[0].received_qty = -3
		return_doc.append("items", return_doc.items[0].as_dict(no_default_fields=True))

		self.assertRaises(StockOverReturnError, return_doc.insert)

	def test_do_not_use_batchwise_valuation_with_fifo(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = make_item(
			"Test Item Do Not Use Batchwise Valuation with FIFO",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "BN-TESTDNUBVWF-.#####",
				"valuation_method": "FIFO",
			},
		).name

		doc = frappe.new_doc("Batch")
		doc.update(
			{
				"batch_id": "BN-TESTDNUBVWF-00001",
				"item": item_code,
			}
		).insert()

		doc.db_set("use_batchwise_valuation", 0)
		doc.reload()

		self.assertEqual(doc.use_batchwise_valuation, 0)
		first_batch = doc.name

		doc = frappe.new_doc("Batch")
		doc.update(
			{
				"batch_id": "BN-TESTDNUBVWF-00002",
				"item": item_code,
			}
		).insert()

		self.assertEqual(doc.use_batchwise_valuation, 1)

		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(
			item_code=item_code,
			qty=10,
			rate=100,
			target=warehouse,
			batch_no=first_batch,
			use_serial_batch_fields=1,
		)

		se1 = make_stock_entry(
			item_code=item_code,
			qty=10,
			rate=200,
			target=warehouse,
			batch_no=first_batch,
			use_serial_batch_fields=1,
		)

		stock_queue = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"is_cancelled": 0,
				"voucher_type": "Stock Entry",
				"voucher_no": se1.name,
			},
			"stock_queue",
		)

		stock_queue = frappe.parse_json(stock_queue)

		self.assertEqual(stock_queue, [[10, 100.0], [10, 200.0]])

		se2 = make_stock_entry(
			item_code=item_code,
			qty=10,
			rate=2,
			target=warehouse,
			batch_no=doc.name,
			use_serial_batch_fields=1,
		)

		stock_queue = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"is_cancelled": 0,
				"voucher_type": "Stock Entry",
				"voucher_no": se2.name,
			},
			"stock_queue",
		)

		stock_queue = frappe.parse_json(stock_queue)
		self.assertEqual(stock_queue, [[10, 100.0], [10, 200.0]])

		se3 = make_stock_entry(
			item_code=item_code,
			qty=20,
			source=warehouse,
			batch_no=first_batch,
			use_serial_batch_fields=1,
		)

		ste_details = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"is_cancelled": 0,
				"voucher_type": "Stock Entry",
				"voucher_no": se3.name,
			},
			["stock_queue", "stock_value_difference"],
			as_dict=1,
		)

		stock_queue = frappe.parse_json(ste_details.stock_queue)
		self.assertEqual(stock_queue, [])
		self.assertEqual(ste_details.stock_value_difference, 3000 * -1)

		se4 = make_stock_entry(
			item_code=item_code,
			qty=20,
			rate=0,
			target=warehouse,
			batch_no=first_batch,
			use_serial_batch_fields=1,
			do_not_submit=1,
		)

		se4.items[0].basic_rate = 0.0
		se4.items[0].allow_zero_valuation_rate = 1
		se4.submit()

		stock_queue = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"is_cancelled": 0,
				"voucher_type": "Stock Entry",
				"voucher_no": se4.name,
			},
			"stock_queue",
		)

		self.assertEqual(frappe.parse_json(stock_queue), [[20, 0.0]])

	def test_purchase_return_valuation_for_batchwise_valuation_batch(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item_code = make_item(
			"Test Purchase Return Batchwise Valn Item",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "BN-TPRBWV-.#####",
			},
		).name

		batch_no = "BN-TPRBWV-00001"
		batch = frappe.new_doc("Batch").update({"batch_id": batch_no, "item": item_code}).insert()
		self.assertEqual(batch.use_batchwise_valuation, 1)
		batch_no = batch.name

		warehouse = "_Test Warehouse - _TC"
		pr = make_purchase_receipt(
			item_code=item_code,
			qty=100,
			rate=1000,
			warehouse=warehouse,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)
		make_purchase_receipt(
			item_code=item_code,
			qty=100,
			rate=400,
			warehouse=warehouse,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)
		create_delivery_note(
			item_code=item_code,
			qty=100,
			warehouse=warehouse,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)

		return_pr = make_return_doc("Purchase Receipt", pr.name)
		return_pr.submit()

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": return_pr.name, "is_cancelled": 0},
			["stock_value_difference", "qty_after_transaction", "stock_value", "serial_and_batch_bundle"],
			as_dict=True,
		)
		self.assertEqual(flt(sle.qty_after_transaction), 0.0)
		self.assertEqual(flt(sle.stock_value_difference, 2), -70000.0)
		self.assertEqual(flt(sle.stock_value, 2), 0.0)

		rate = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": sle.serial_and_batch_bundle}, "incoming_rate"
		)
		self.assertEqual(flt(rate, 2), 700.0)

	def test_negative_stock_error_for_purchase_return(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = make_item(
			"Test Negative Stock for Purchase Return Item",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TNSFPRI.#####"},
		).name

		pr = make_purchase_receipt(
			item_code=item_code,
			posting_date=add_days(today(), -3),
			qty=10,
			rate=100,
			warehouse="_Test Warehouse - _TC",
		)

		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)

		make_purchase_receipt(
			item_code=item_code,
			posting_date=add_days(today(), -4),
			qty=10,
			rate=100,
			warehouse="_Test Warehouse - _TC",
		)

		make_stock_entry(
			item_code=item_code,
			qty=10,
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)

		return_pr = make_return_doc("Purchase Receipt", pr.name)
		self.assertRaises(frappe.ValidationError, return_pr.submit)

	def test_internal_purchase_receipt_incoming_rate_with_lcv(self):
		"""
		To test inter branch transaction incoming rate calculation with lcv after item reposting
		"""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		customer = "_Test Internal Customer 2"
		company = "_Test Company with perpetual inventory"
		item_doc = create_item("_Test Internal PR LCV Item")
		lcv_expense_account = "Expenses Included In Valuation - TCP1"

		from_warehouse = "_Test Transfer From - TCP1"
		to_warehouse = "_Test Transfer Transit - TCP1"

		# inward qty for internal transactions
		make_purchase_receipt(
			item_code=item_doc.item_code,
			qty=5,
			rate=100,
			company="_Test Company with perpetual inventory",
			warehouse=from_warehouse,
		)

		idn = create_delivery_note(
			item_code=item_doc.name,
			company=company,
			customer=customer,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=5,
			rate=100,
			warehouse=from_warehouse,
			target_warehouse=to_warehouse,
		)
		self.assertEqual(idn.items[0].rate, 100)

		ipr = make_inter_company_purchase_receipt(idn.name)
		ipr.items[0].warehouse = from_warehouse
		self.assertEqual(ipr.items[0].rate, 100)
		ipr.submit()

		self.create_lcv(ipr.doctype, ipr.name, company, lcv_expense_account, charges=100)
		ipr.reload()

		self.assertEqual(ipr.items[0].landed_cost_voucher_amount, 100)
		self.assertEqual(ipr.items[0].valuation_rate, 120)

		# repost the receipt and check the stock ledger values
		repost_doc = frappe.new_doc("Repost Item Valuation")
		repost_doc.update(
			{
				"based_on": "Transaction",
				"voucher_type": ipr.doctype,
				"voucher_no": ipr.name,
				"posting_date": ipr.posting_date,
				"posting_time": ipr.posting_time,
				"company": ipr.company,
				"allow_negative_stock": 1,
				"via_landed_cost_voucher": 0,
				"allow_zero_rate": 0,
			}
		)
		repost_doc.save()
		repost_doc.submit()

		stk_ledger = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": ipr.name, "warehouse": from_warehouse},
			["incoming_rate", "stock_value_difference"],
			as_dict=True,
		)

		# check the incoming rate and stock value change
		self.assertEqual(stk_ledger.incoming_rate, 120)
		self.assertEqual(stk_ledger.stock_value_difference, 600)

	def test_negative_stock_error_for_purchase_return_when_stock_exists_in_future_date(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry
		from erpnext.stock.stock_ledger import NegativeStockError

		item_code = make_item(
			"Test Negative Stock for Purchase Return with Future Stock Item",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TNSPFPRI.#####",
			},
		).name

		make_purchase_receipt(
			item_code=item_code,
			posting_date=add_days(today(), -4),
			qty=100,
			rate=100,
			warehouse="_Test Warehouse - _TC",
		)

		pr1 = make_purchase_receipt(
			item_code=item_code,
			posting_date=add_days(today(), -3),
			qty=100,
			rate=100,
			warehouse="_Test Warehouse - _TC",
		)

		batch1 = get_batch_from_bundle(pr1.items[0].serial_and_batch_bundle)

		pr2 = make_purchase_receipt(
			item_code=item_code,
			posting_date=add_days(today(), -2),
			qty=100,
			rate=100,
			warehouse="_Test Warehouse - _TC",
		)

		batch2 = get_batch_from_bundle(pr2.items[0].serial_and_batch_bundle)

		make_stock_entry(
			item_code=item_code,
			qty=100,
			posting_date=add_days(today(), -1),
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			batch_no=batch1,
			use_serial_batch_fields=1,
		)

		make_stock_entry(
			item_code=item_code,
			qty=100,
			posting_date=add_days(today(), -1),
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			batch_no=batch2,
			use_serial_batch_fields=1,
		)

		make_stock_entry(
			item_code=item_code,
			qty=100,
			posting_date=today(),
			source="_Test Warehouse 1 - _TC",
			target="_Test Warehouse - _TC",
			batch_no=batch1,
			use_serial_batch_fields=1,
		)

		make_purchase_entry = make_return_doc("Purchase Receipt", pr1.name)
		make_purchase_entry.set_posting_time = 1
		make_purchase_entry.posting_date = pr1.posting_date
		self.assertRaises(NegativeStockError, make_purchase_entry.submit)

	def test_purchase_return_from_different_warehouse(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = make_item(
			"Test Purchase Return From Different Warehouse Item",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TPRFDWU.#####",
			},
		).name

		pr1 = make_purchase_receipt(
			item_code=item_code,
			posting_date=add_days(today(), -4),
			qty=100,
			rate=100,
			warehouse="_Test Warehouse - _TC",
		)

		batch1 = get_batch_from_bundle(pr1.items[0].serial_and_batch_bundle)

		make_stock_entry(
			item_code=item_code,
			qty=100,
			posting_date=add_days(today(), -1),
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			batch_no=batch1,
			use_serial_batch_fields=1,
		)

		make_purchase_entry = make_return_doc("Purchase Receipt", pr1.name)
		make_purchase_entry.items[0].warehouse = "_Test Warehouse 1 - _TC"
		make_purchase_entry.submit()
		make_purchase_entry.reload()

		sabb = frappe.get_doc("Serial and Batch Bundle", make_purchase_entry.items[0].serial_and_batch_bundle)
		for row in sabb.entries:
			self.assertEqual(row.warehouse, "_Test Warehouse 1 - _TC")
			self.assertEqual(row.incoming_rate, 100)

	def test_different_exchange_rate_in_pr_and_pi(self):
		from erpnext.accounts.doctype.account.test_account import create_account

		original_value = frappe.db.get_single_value(
			"Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate"
		)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 1)

		party_account = create_account(
			account_name="USD Party Account Creditors",
			parent_account="Accounts Payable - TCP1",
			account_type="Payable",
			company="_Test Company with perpetual inventory",
			account_currency="USD",
		)

		supplier = create_supplier(
			supplier_name="_Test USD Supplier New 1", default_currency="USD", party_account=party_account
		).name
		item_code = make_item("Test Item for Different Exchange Rate", {"is_stock_item": 1}).name

		pr = make_purchase_receipt(
			item_code=item_code,
			qty=1,
			currency="USD",
			conversion_rate=80,
			rate=100,
			company="_Test Company with perpetual inventory",
			warehouse=frappe.get_value(
				"Warehouse", {"company": "_Test Company with perpetual inventory"}, "name"
			),
			supplier=supplier,
		)

		self.assertEqual(pr.currency, "USD")
		self.assertEqual(pr.conversion_rate, 80)

		gl_entries = get_gl_entries(pr.doctype, pr.name)
		self.assertEqual(len(gl_entries), 2)
		for row in gl_entries:
			amount = row.credit or row.debit
			self.assertEqual(amount, 8000.0)

		pi = make_purchase_invoice(pr.name)
		pi.conversion_rate = 90
		pi.currency = "USD"

		pi.save()
		pi.submit()

		gl_entries = get_gl_entries(pi.doctype, pi.name)
		self.assertEqual(len(gl_entries), 2)

		accounts = ["USD Party Account Creditors - TCP1", "Stock Received But Not Billed - TCP1"]
		for row in gl_entries:
			amount = row.credit or row.debit
			self.assertEqual(amount, 9000.0)
			self.assertIn(row.account, accounts)

		frappe.db.set_single_value(
			"Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", original_value
		)

	def test_purchase_receipt_gl_entries_for_asset_item(self):
		from erpnext.assets.doctype.asset.test_asset import create_fixed_asset_item

		# Create a Company without Stock Accounts Linked.
		company = frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": "Asset Company",
				"country": "India",
				"default_currency": "INR",
			}
		).insert()

		stock_accounts = (
			company.get_default_account(INVENTORY),
			company.get_default_account(STOCK_ADJUSTMENT),
			company.get_default_account(STOCK_RECEIVED_BUT_NOT_BILLED),
		)

		company.set_default_account(STOCK_ADJUSTMENT, "")
		company.set_default_account(STOCK_RECEIVED_BUT_NOT_BILLED, "")
		company.update({"stock_in_hand_account": ""}).save()

		for account in stock_accounts:
			frappe.db.delete("Account", account)

		asset_category = create_asset_category_for_pr_test()
		asset_item = create_fixed_asset_item(
			item_code="Test Fixed Asset Item for PR GL Test", asset_category=asset_category.name
		)
		arnb_account = get_default_account(company.name, ASSET_RECEIVED_BUT_NOT_BILLED)

		# Purchase Receipt should be able to create even without any stock accounts linked to company
		pr = make_purchase_receipt(
			item_code=asset_item.name, warehouse="Stores - AC", qty=1, rate=10000, company=company.name
		)

		gl_entries = get_gl_entries("Purchase Receipt", pr.name)

		self.assertTrue(gl_entries)
		gl_accounts = [d.account for d in gl_entries]

		# The fixed asset account set on the item row must be debited
		asset_expense_account = pr.items[0].expense_account
		self.assertIn(asset_expense_account, gl_accounts)

		# Asset Received But Not Billed must be credited
		self.assertIn(arnb_account, gl_accounts)

		# No Stock-type account should appear — the inventory account map is not
		# needed and must not be consulted for an asset-only receipt
		for entry in gl_entries:
			account_type = frappe.db.get_value("Account", entry.account, "account_type")
			self.assertNotEqual(account_type, "Stock")

	def test_purchase_receipt_gl_entries_with_mixed_asset_and_stock_items(self):
		from erpnext.assets.doctype.asset.test_asset import create_fixed_asset_item

		company = frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": "Asset Company",
				"country": "India",
				"default_currency": "INR",
			}
		).insert()

		asset_category = create_asset_category_for_pr_test()
		asset_item = create_fixed_asset_item(
			item_code="Test Fixed Asset Item for PR GL Test", asset_category=asset_category.name
		)
		arnb_account = get_default_account(company.name, ASSET_RECEIVED_BUT_NOT_BILLED)

		pr = make_purchase_receipt(
			item_code=asset_item.name,
			qty=1,
			rate=10000,
			warehouse="Stores - AC",
			do_not_save=True,
			company=company.name,
		)
		pr.append(
			"items",
			{
				"item_code": "_Test Item",
				"warehouse": "Stores - AC",
				"qty": 5,
				"received_qty": 5,
				"rejected_qty": 0,
				"rate": 50,
				"uom": "_Test UOM",
				"stock_uom": "_Test UOM",
				"conversion_factor": 1.0,
				"cost_center": frappe.get_cached_value("Company", pr.company, "cost_center"),
			},
		)
		pr.insert()
		pr.submit()

		gl_entries = get_gl_entries("Purchase Receipt", pr.name)
		self.assertTrue(gl_entries)

		gl_accounts = [d.account for d in gl_entries]
		self.assertIn(arnb_account, gl_accounts)

		# The fixed asset account set on the item row must be debited
		asset_expense_account = pr.items[0].expense_account
		self.assertIn(asset_expense_account, gl_accounts)

		# Asset Received But Not Billed must be credited
		self.assertIn(asset_category.accounts[0].fixed_asset_account, gl_accounts)

		# Stock Accounts should be used for Stock Items
		self.assertIn(company.get_default_account(STOCK_RECEIVED_BUT_NOT_BILLED), gl_accounts)
		self.assertIn(company.get_default_account(INVENTORY), gl_accounts)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"set_landed_cost_based_on_purchase_invoice_rate": 1, "maintain_same_rate": 0}
	)
	def test_srbnb_with_inclusive_tax_and_rate_change_in_pi(self):
		"""
		When 'Set Landed Cost Based on PI Rate' is enabled and PI has an inclusive tax:
		  - PR: qty=2, rate=1000 INR → base_net_amount=2000
		  - PI: rate changed to 2000, 5% tax included in basic rate
		      → PI base_net_amount = 2 * 2000 / 1.05 ≈ 3809.52

		The system must use PI's base_net_amount (not amount=4000) so that
		SRBNB credit on PR = 3809.52, not 4000.
		"""
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		cost_center = "Main - TCP1"

		item_code = make_item(
			"Test Item for SRBNB Inclusive Tax Rate Change",
			{"is_stock_item": 1},
		).name

		pr = make_purchase_receipt(
			item_code=item_code,
			qty=2,
			rate=1000,
			company=company,
			warehouse=warehouse,
			cost_center=cost_center,
		)

		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate = 2000
		pi.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account VAT - TCP1",
				"category": "Total",
				"add_deduct_tax": "Add",
				"included_in_print_rate": 1,
				"rate": 5,
				"description": "Test Inclusive Tax",
				"cost_center": cost_center,
			},
		)
		pi.save()
		pi.submit()

		pr.reload()

		# PI base_net_amount = qty * (rate / (1 + tax_rate/100)) = 2 * (2000 / 1.05)
		pi_base_net_amount = flt(2 * 2000 / 1.05, 2)
		pr_base_net_amount = flt(pr.items[0].amount, 2)  # 2 * 1000 = 2000
		expected_diff = flt(pi_base_net_amount - pr_base_net_amount, 2)

		self.assertAlmostEqual(pr.items[0].amount_difference_with_purchase_invoice, expected_diff, places=2)

		# Total SRBNB credit = PR base_net_amount + amount_difference = PI base_net_amount
		srbnb_account = "Stock Received But Not Billed - TCP1"
		gl_entries = get_gl_entries("Purchase Receipt", pr.name, skip_cancelled=True)
		srbnb_credit = sum(flt(row.credit) for row in gl_entries if row.account == srbnb_account)
		self.assertAlmostEqual(srbnb_credit, pi_base_net_amount, places=2)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"set_landed_cost_based_on_purchase_invoice_rate": 1, "maintain_same_rate": 0}
	)
	def test_srbnb_with_inclusive_tax_and_exchange_rate_change_in_pi(self):
		"""
		When 'Set Landed Cost Based on PI Rate' is enabled, PI has an inclusive tax, and only
		the exchange rate changes on the PI (rate stays the same):
		  - PR: qty=2, rate=100 USD, conversion_rate=70 → base_net_amount=14000 INR
		  - PI: same rate=100 USD, conversion_rate changed to 90, 5% tax included in basic rate
		      → PI base_net_amount = 2 * (100 / 1.05) * 90 ≈ 17142.86 INR

		The system must use PI's base_net_amount (not amount = 2*100*90 = 18000) so that
		SRBNB credit on PR = 17142.86, not 18000.
		"""
		from erpnext.accounts.doctype.account.test_account import create_account

		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		cost_center = "Main - TCP1"

		party_account = create_account(
			account_name="USD Payable For SRBNB Exchange Rate Test",
			parent_account="Accounts Payable - TCP1",
			account_type="Payable",
			company=company,
			account_currency="USD",
		)

		supplier = create_supplier(
			supplier_name="_Test USD Supplier for SRBNB Exchange Rate",
			default_currency="USD",
			party_account=party_account,
		).name

		item_code = make_item(
			"Test Item for SRBNB Inclusive Tax Exchange Rate Change",
			{"is_stock_item": 1},
		).name

		pr = make_purchase_receipt(
			item_code=item_code,
			qty=2,
			rate=100,
			currency="USD",
			conversion_rate=70,
			company=company,
			warehouse=warehouse,
			supplier=supplier,
		)

		pi = make_purchase_invoice(pr.name)
		pi.conversion_rate = 90
		pi.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account VAT - TCP1",
				"category": "Total",
				"add_deduct_tax": "Add",
				"included_in_print_rate": 1,
				"rate": 5,
				"description": "Test Inclusive Tax",
				"cost_center": cost_center,
			},
		)
		pi.save()
		pi.submit()

		pr.reload()

		# PI base_net_amount = qty * (rate / (1 + tax_rate/100)) * new_conversion_rate
		#                    = 2 * (100 / 1.05) * 90 ≈ 17142.86 INR
		# PR base_net_amount = qty * rate * pr_conversion_rate = 2 * 100 * 70 = 14000 INR
		tax_amount_pr = (200 - flt(200 / 1.05, 2)) * 90

		pi_base_net_amount = flt(2 * 100 * 90) - flt(tax_amount_pr)
		pr_base_net_amount = flt(2 * 100 * 70)
		expected_diff = flt(pi_base_net_amount - pr_base_net_amount)

		self.assertAlmostEqual(pr.items[0].amount_difference_with_purchase_invoice, expected_diff, places=2)

		# Total SRBNB credit = PR base_net_amount + amount_difference = PI base_net_amount
		srbnb_account = "Stock Received But Not Billed - TCP1"
		gl_entries = get_gl_entries("Purchase Receipt", pr.name, skip_cancelled=True)
		srbnb_credit = sum(flt(row.credit) for row in gl_entries if row.account == srbnb_account)
		self.assertAlmostEqual(srbnb_credit, pi_base_net_amount, places=2)

	def test_get_already_received_qty(self):
		"""get_already_received_qty sums prior submitted PR Item qty against the same PO line,
		excluding the current PR — covers the converted SUM with `parent != self.name`."""
		from erpnext.buying.doctype.purchase_order.test_purchase_order import (
			create_purchase_order,
			make_pr_against_po,
		)

		po = create_purchase_order(qty=10)
		po_detail = po.items[0].name

		make_pr_against_po(po.name, 4)  # PR1 receives 4
		pr2 = make_pr_against_po(po.name, 2)  # PR2 receives 2

		# already received against this PO line, excluding pr2 itself, is pr1's 4
		self.assertEqual(pr2.get_already_received_qty(po.name, po_detail), 4.0)

	def test_cancel_blocked_by_submitted_invoice_rolls_back(self):
		"""A submitted Purchase Invoice must block cancelling its Purchase Receipt. Frappe's backlink
		check rejects the cancel only after on_cancel has run stock, GL, and status work, so the whole
		transaction has to roll back: the receipt stays submitted with no leaked ledger entries."""
		pr = make_purchase_receipt()
		pi = make_purchase_invoice(pr.name)
		pi.insert()
		pi.submit()

		pr.reload()
		status_before = pr.status
		sle_before = frappe.db.count("Stock Ledger Entry", {"voucher_no": pr.name})
		gle_before = frappe.db.count("GL Entry", {"voucher_no": pr.name})

		with assert_raises_with_savepoint(self, frappe.LinkExistsError) as cm:
			pr.cancel()
		self.assertIn(pi.name, str(cm.exception))

		pr.reload()
		self.assertEqual(pr.docstatus, 1)
		self.assertEqual(pr.status, status_before)
		self.assertEqual(frappe.db.count("Stock Ledger Entry", {"voucher_no": pr.name}), sle_before)
		self.assertEqual(frappe.db.count("GL Entry", {"voucher_no": pr.name}), gle_before)

	def test_purchase_return_rate_on_repost_ignores_the_rejected_warehouse(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		item = make_item(properties={"valuation_method": "FIFO"}).name
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		rejected_warehouse = create_warehouse("_Test Rejected Return Warehouse", company=company)

		pr = make_purchase_receipt(
			item_code=item,
			qty=6,
			rejected_qty=1,
			rate=394,
			company=company,
			warehouse=warehouse,
			rejected_warehouse=rejected_warehouse,
			posting_date=add_days(today(), -3),
		)
		pr_return = make_return_doc("Purchase Receipt", pr.name)
		pr_return.items[0].qty = pr_return.items[0].received_qty = -5
		pr_return.items[0].rejected_qty = 0
		pr_return.set_posting_time = 1
		pr_return.posting_date = add_days(today(), -1)
		pr_return.submit()

		make_stock_entry(
			item_code=item,
			target=warehouse,
			qty=3,
			rate=100,
			company=company,
			posting_date=add_days(today(), -4),
		)

		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": pr_return.name, "is_cancelled": 0},
				"stock_value_difference",
			),
			-1970,
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"set_valuation_rate_for_rejected_materials": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
		},
	)
	def test_unvalued_rejected_material_stays_unvalued_on_repost(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		item = make_item(properties={"valuation_method": "FIFO"}).name
		company = "_Test Company with perpetual inventory"
		rejected_warehouse = create_warehouse("_Test Unvalued Rejected Warehouse", company=company)
		pr = make_purchase_receipt(
			item_code=item,
			qty=8,
			rejected_qty=2,
			rate=41,
			company=company,
			warehouse="Stores - TCP1",
			rejected_warehouse=rejected_warehouse,
			posting_date=add_days(today(), -2),
		)

		make_stock_entry(
			item_code=item,
			target=rejected_warehouse,
			qty=5,
			rate=100,
			company=company,
			posting_date=add_days(today(), -3),
		)

		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": pr.name, "warehouse": rejected_warehouse, "is_cancelled": 0},
				"stock_value_difference",
			),
			0,
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"bill_for_rejected_quantity_in_purchase_invoice": 0}
	)
	def test_rejected_returns_do_not_lower_billed_percentage(self):
		receipt = self.make_receipt_with_rejected_qty()
		self.submit_receipt_return(receipt, 2, from_rejected_warehouse=True)

		invoice = make_purchase_invoice(receipt.name)
		invoice.items[0].qty = 6
		invoice.submit()
		self.assertEqual(frappe.db.get_value("Purchase Receipt", receipt.name, "per_billed"), 75)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"bill_for_rejected_quantity_in_purchase_invoice": 0}
	)
	def test_invoice_after_return_subtracts_only_accepted_returns(self):
		receipt = self.make_receipt_with_rejected_qty()
		self.submit_receipt_return(receipt, 3)
		invoice = make_purchase_invoice(receipt.name)
		self.assertEqual((invoice.items[0].qty, invoice.items[0].rejected_qty), (5, 0))

		receipt_with_rejected_return = self.make_receipt_with_rejected_qty()
		self.submit_receipt_return(receipt_with_rejected_return, 1, from_rejected_warehouse=True)
		self.assertEqual(make_purchase_invoice(receipt_with_rejected_return.name).items[0].qty, 8)

	def submit_receipt_return(self, receipt, qty, from_rejected_warehouse=False, posting_time=None):
		from erpnext.stock.doctype.purchase_receipt.mapper import (
			make_purchase_return,
			make_purchase_return_against_rejected_warehouse,
		)

		make_return = (
			make_purchase_return_against_rejected_warehouse
			if from_rejected_warehouse
			else make_purchase_return
		)
		receipt_return = make_return(receipt.name)
		receipt_return.items[0].update({"qty": -qty, "received_qty": -qty, "rejected_qty": 0})
		if posting_time:
			receipt_return.update({"set_posting_time": 1, "posting_time": posting_time})
		receipt_return.insert()
		frappe.get_doc("Purchase Receipt", receipt_return.name).submit()

	def make_receipt_with_rejected_qty(self):
		return make_purchase_receipt(
			qty=8, rejected_qty=2, rejected_warehouse="_Test Rejected Warehouse - _TC", rate=100
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"bill_for_rejected_quantity_in_purchase_invoice": 0}
	)
	def test_po_invoice_split_over_receipts_nets_their_returns(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		purchase_order = create_purchase_order(qty=10, rate=100)
		first, second = make_receipts_against_order(purchase_order.name, ((6, "08:00"), (4, "10:00")))
		self.submit_receipt_return(first, 2, posting_time="09:00")
		make_invoice_against_order(purchase_order.name, qty=8, rate=100)

		self.assertEqual(
			[frappe.db.get_value("Purchase Receipt", pr.name, "per_billed") for pr in (first, second)],
			[100, 100],
		)

	def get_provisional_balance(self, *voucher_nos):
		gle = frappe.qb.DocType("GL Entry")
		balance = (
			frappe.qb.from_(gle)
			.select(fn.Sum(gle.debit - gle.credit))
			.where(
				(gle.account == "Provision Account - _TC")
				& (gle.voucher_no.isin(voucher_nos))
				& (gle.is_cancelled == 0)
			)
		).run()[0][0]
		return flt(balance)

	def test_invoice_repost_replaces_legacy_receipt_owned_provisional_reversal(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import (
			setup_provisional_accounting,
			toggle_provisional_accounting_setting,
		)
		from erpnext.accounts.doctype.repost_accounting_ledger.repost_accounting_ledger import (
			_repost_vouchers,
		)
		from erpnext.accounts.utils import _delete_accounting_ledger_entries

		setup_provisional_accounting()
		self.addCleanup(toggle_provisional_accounting_setting)
		receipt = make_purchase_receipt(item_code="_Test Non Stock Item", qty=5, rate=200)
		invoice = make_purchase_invoice(receipt.name)
		invoice.submit()
		gle = frappe.qb.DocType("GL Entry")
		(
			frappe.qb.update(gle)
			.set(gle.voucher_type, "Purchase Receipt")
			.set(gle.voucher_no, receipt.name)
			.where(
				(gle.voucher_no == invoice.name)
				& ((gle.account == "Provision Account - _TC") | (gle.against == "Provision Account - _TC"))
			)
		).run()
		self.assertEqual(self.get_provisional_balance(receipt.name, invoice.name), 0)

		invoice.reload()
		_delete_accounting_ledger_entries(invoice.doctype, invoice.name)
		_repost_vouchers(invoice, 1)

		self.assertEqual(self.get_provisional_balance(receipt.name, invoice.name), 0)

	def test_receipt_repost_keeps_invoice_provisional_reversal(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import (
			setup_provisional_accounting,
			toggle_provisional_accounting_setting,
		)
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		setup_provisional_accounting()
		self.addCleanup(toggle_provisional_accounting_setting)

		receipt = make_purchase_receipt(item_code="_Test Item", qty=10, rate=100, do_not_submit=1)
		receipt.append(
			"items",
			{**receipt.items[0].as_dict(), "name": None, "item_code": "_Test Non Stock Item", "qty": 5},
		)
		receipt.items[1].update({"received_qty": 5, "stock_qty": 5, "rate": 200})
		receipt.save()
		receipt.submit()

		invoice = make_purchase_invoice(receipt.name)
		invoice.submit()
		create_landed_cost_voucher("Purchase Receipt", receipt.name, receipt.company, charges=50)

		self.assertEqual(self.get_provisional_balance(receipt.name, invoice.name), 0)

		invoice.reload()
		invoice.cancel()
		self.assertEqual(self.get_provisional_balance(receipt.name, invoice.name), -1000)

	def make_provisional_purchase_order(self, **row):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import (
			setup_provisional_accounting,
			toggle_provisional_accounting_setting,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		setup_provisional_accounting()
		self.addCleanup(toggle_provisional_accounting_setting)
		purchase_order = create_purchase_order(
			item_code="_Test Non Stock Item", qty=10, rate=200, do_not_save=True
		)
		purchase_order.items[0].update(row)
		purchase_order.submit()
		return purchase_order

	def test_order_invoice_skips_receipt_qty_billed_directly(self):
		purchase_order = self.make_provisional_purchase_order()
		(receipt,) = make_receipts_against_order(purchase_order.name, ((6, "08:00"),))
		invoice = make_purchase_invoice(receipt.name)
		invoice.submit()

		order_invoice = make_invoice_against_order(purchase_order.name, qty=4, rate=200)
		self.assertEqual(self.get_provisional_balance(receipt.name, invoice.name, order_invoice.name), 0)

	def test_order_invoice_with_a_receipt_row_reverses_the_provision_once(self):
		purchase_order = self.make_provisional_purchase_order()
		receipt = self.make_receipt_at_rate(purchase_order.name, 10, 100, "08:00")
		invoice = make_purchase_invoice(receipt.name)
		invoice.items[0].qty = 4
		order_row = invoice.items[0].as_dict(no_default_fields=True)
		order_row.update({"qty": 6, "purchase_receipt": None, "pr_detail": None})
		invoice.append("items", order_row)
		invoice.submit()

		self.assertEqual(self.get_provisional_balance(receipt.name, invoice.name), 0)

	def test_order_invoices_reverse_receipt_provisional_entries(self):
		purchase_order = self.make_provisional_purchase_order()
		receipts = make_receipts_against_order(purchase_order.name, ((6, "08:00"), (4, "10:00")))
		vouchers = [pr.name for pr in receipts]

		for qty, balance in ((7, -600), (3, 0)):
			vouchers.append(make_invoice_against_order(purchase_order.name, qty=qty, rate=200).name)
			self.assertEqual(self.get_provisional_balance(*vouchers), balance)

	def test_order_invoice_reverses_the_provision_left_after_a_return_in_stock_uom(self):
		purchase_order = self.make_provisional_purchase_order(uom="Box", conversion_factor=12, rate=240)
		(receipt,) = make_receipts_against_order(purchase_order.name, ((10, "00:01"),))
		receipt_return = submit_return_in_stock_uom(receipt, qty=12, rate=20)
		invoice = make_invoice_against_order(purchase_order.name, qty=9, rate=240)

		self.assertEqual(self.get_provisional_balance(receipt.name, receipt_return.name, invoice.name), 0)

	def test_debit_note_in_stock_uom_restores_the_provision_of_its_qty(self):
		for invoice_from_receipt in (True, False):
			with self.subTest(invoice_from_receipt=invoice_from_receipt):
				purchase_order = self.make_provisional_purchase_order(
					uom="Box", conversion_factor=12, rate=240
				)
				(receipt,) = make_receipts_against_order(purchase_order.name, ((10, "08:00"),))
				if invoice_from_receipt:
					invoice = make_purchase_invoice(receipt.name)
					invoice.submit()
				else:
					invoice = make_invoice_against_order(purchase_order.name, qty=10, rate=240)
				debit_note = submit_return_in_stock_uom(invoice, qty=12, rate=20)

				self.assertEqual(
					self.get_provisional_balance(receipt.name, invoice.name, debit_note.name), -240
				)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_debit_note_in_stock_uom_unbills_only_its_qty(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}])
		purchase_order = create_purchase_order(item_code=item.name, qty=2, rate=1200, do_not_save=True)
		purchase_order.items[0].update({"uom": "Box", "conversion_factor": 12})
		purchase_order.submit()
		(receipt,) = make_receipts_against_order(purchase_order.name, ((2, "08:00"),))
		invoice = make_invoice_against_order(purchase_order.name, qty=2, rate=1200)
		submit_return_in_stock_uom(invoice, qty=6, rate=100)

		self.assertEqual(frappe.db.get_value("Purchase Receipt", receipt.name, "per_billed"), 75)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_order_invoice_with_another_box_size_bills_the_boxes_of_its_receipt(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_invoice as make_order_invoice
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_receipt_from_order,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}])
		purchase_order = create_purchase_order(item_code=item.name, qty=2, rate=1200, do_not_save=True)
		purchase_order.items[0].update({"uom": "Box", "conversion_factor": 12})
		purchase_order.submit()
		receipt = make_receipt_from_order(purchase_order.name)
		receipt.items[0].conversion_factor = 10
		receipt.submit()
		invoice = make_order_invoice(purchase_order.name)
		invoice.items[0].conversion_factor = 10
		invoice.submit()

		self.assertEqual(frappe.db.get_value("Purchase Receipt", receipt.name, "per_billed"), 100)
		self.assertEqual(get_amount_differences([receipt]), [0])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_order_invoice_debited_in_parts_of_a_box_leaves_no_qty(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 3}])
		purchase_order = create_purchase_order(item_code=item.name, qty=3, rate=120, do_not_save=True)
		purchase_order.items[0].update({"uom": "Box", "conversion_factor": 3})
		purchase_order.submit()
		receipts = make_receipts_against_order(purchase_order.name, ((1, "08:00"), (2, "10:00")))
		invoice = make_invoice_against_order(purchase_order.name, qty=1, rate=120)
		for _debit_note in range(3):
			submit_return_in_stock_uom(invoice, qty=1, rate=30)
		make_invoice_against_order(purchase_order.name, qty=2, rate=120)

		self.assertEqual(get_amount_differences(receipts), [15, 30])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"bill_for_rejected_quantity_in_purchase_invoice": 0}
	)
	def test_debit_note_in_stock_uom_keeps_the_qty_left_to_invoice(self):
		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}])
		receipt = make_purchase_receipt(
			item_code=item.name, qty=10, uom="Box", conversion_factor=12, rate=1200
		)
		invoice = make_purchase_invoice(receipt.name)
		invoice.items[0].qty = 5
		invoice.submit()
		submit_return_in_stock_uom(receipt, qty=12, rate=100)
		submit_return_in_stock_uom(invoice, qty=12, rate=100)

		self.assertEqual(make_purchase_invoice(receipt.name).items[0].qty, 5)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"set_landed_cost_based_on_purchase_invoice_rate": 0}
	)
	def test_order_invoice_split_is_rounded_to_the_receipt_amounts(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"})
		purchase_order = create_purchase_order(item_code=item.name, qty=2, rate=0.83)
		receipts = make_receipts_against_order(purchase_order.name, ((1.4, "08:00"), (0.6, "10:00")))
		make_invoice_against_order(purchase_order.name, qty=2, rate=0.83)

		self.assertEqual(
			[frappe.db.get_value("Purchase Receipt Item", pr.items[0].name, "billed_amt") for pr in receipts],
			[1.16, 0.5],
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"set_landed_cost_based_on_purchase_invoice_rate": 0,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_order_invoice_bills_in_full_a_receipt_with_half_a_cent_left_by_a_return(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"})
		purchase_order = create_purchase_order(item_code=item.name, qty=2, rate=33.33)
		receipts = make_receipts_against_order(purchase_order.name, ((1, "00:01"), (1, "00:02")))
		make_receipt_return(receipts[0].name, qty=0.5)  # 16.665 is left to bill
		make_invoice_against_order(purchase_order.name, qty=1, rate=33.33)

		self.assertEqual(frappe.db.get_value("Purchase Receipt", receipts[0].name, "per_billed"), 100)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"set_landed_cost_based_on_purchase_invoice_rate": 0,
			"bill_for_rejected_quantity_in_purchase_invoice": 1,
		},
	)
	def test_order_invoice_bills_the_rejected_qty_of_its_receipts(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_receipt_from_order,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		purchase_order = create_purchase_order(qty=4, rate=100)
		receipts = []
		for qty, rejected_qty, posting_time in ((1, 1, "08:00"), (2, 0, "10:00")):
			receipt = make_receipt_from_order(purchase_order.name)
			receipt.update({"set_posting_time": 1, "posting_time": posting_time})
			receipt.items[0].update(
				{
					"qty": qty,
					"rejected_qty": rejected_qty,
					"received_qty": qty + rejected_qty,
					"rejected_warehouse": "_Test Rejected Warehouse - _TC",
				}
			)
			receipt.submit()
			receipts.append(receipt)
		make_invoice_against_order(purchase_order.name, qty=4, rate=100)

		self.assertEqual(
			[frappe.db.get_value("Purchase Receipt", pr.name, "per_billed") for pr in receipts], [100, 100]
		)

	def test_order_invoices_reverse_provisional_entries_of_a_receipt_in_another_uom(self):
		purchase_order = self.make_provisional_purchase_order(uom="Box", conversion_factor=12)
		vouchers = [make_receipt_in_stock_uom(purchase_order.name, 120, flt(200 / 12, 2)).name]
		booked = -self.get_provisional_balance(*vouchers)

		for qty, open_share in ((7, 0.3), (3, 0)):
			vouchers.append(make_invoice_against_order(purchase_order.name, qty=qty, rate=200).name)
			self.assertAlmostEqual(self.get_provisional_balance(*vouchers), -booked * open_share, delta=0.01)

	@ERPNextTestSuite.change_settings("Buying Settings", {"set_valuation_rate_for_rejected_materials": 1})
	def test_rejected_material_is_valued_without_the_valuation_charges(self):
		company = "_Test Company with perpetual inventory"
		receipt = make_purchase_receipt(
			company=company,
			warehouse=create_warehouse("_Test In-ward Warehouse", company=company),
			rejected_warehouse=create_warehouse("_Test Warehouse - Rejected Material", company=company),
			qty=8,
			rejected_qty=2,
			rate=100,
			do_not_save=1,
		)
		receipt.append(
			"taxes",
			{
				"account_head": "_Test Account Customs Duty - TCP1",
				"add_deduct_tax": "Add",
				"category": "Valuation",
				"charge_type": "Actual",
				"cost_center": "Main - TCP1",
				"description": "Freight",
				"tax_amount": 100,
			},
		)
		receipt.insert()
		receipt.submit()

		stock_value = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": receipt.name, "is_cancelled": 0},
			pluck="stock_value_difference",
		)
		srbnb_account = get_default_account(company, STOCK_RECEIVED_BUT_NOT_BILLED)
		srbnb_credit = frappe.db.get_value(
			"GL Entry",
			{"voucher_no": receipt.name, "account": srbnb_account, "is_cancelled": 0},
			[{"SUM": "credit"}],
		)

		self.assertEqual(sorted(stock_value), [200, 900])
		self.assertEqual(srbnb_credit, 1000)

	@ERPNextTestSuite.change_settings("Buying Settings", {"set_valuation_rate_for_rejected_materials": 1})
	def test_valuation_charge_on_receipt_with_only_rejected_qty(self):
		company = "_Test Company with perpetual inventory"
		rejected_warehouse = create_warehouse("_Test Warehouse - Rejected Material", company=company)
		receipt = make_purchase_receipt(
			company=company,
			warehouse=create_warehouse("_Test In-ward Warehouse", company=company),
			rejected_warehouse=rejected_warehouse,
			qty=0,
			rejected_qty=2,
			rate=100,
			do_not_save=1,
		)
		receipt.append(
			"taxes",
			{
				"account_head": "Expenses Included In Valuation - TCP1",
				"add_deduct_tax": "Add",
				"category": "Valuation",
				"charge_type": "Actual",
				"cost_center": "Main - TCP1",
				"description": "Freight",
				"tax_amount": 10,
			},
		)
		receipt.insert()
		receipt.submit()

		stock_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": receipt.name, "warehouse": rejected_warehouse, "is_cancelled": 0},
			"stock_value_difference",
		)
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": receipt.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		)
		srbnb_account = get_default_account(company, STOCK_RECEIVED_BUT_NOT_BILLED)
		credits = {d.account: d.credit for d in gl_entries if d.credit}

		self.assertEqual(stock_value, 210)
		self.assertEqual(sum(d.debit for d in gl_entries), 210)
		self.assertEqual(credits, {srbnb_account: 200, "Expenses Included In Valuation - TCP1": 10})

	@ERPNextTestSuite.change_settings("Buying Settings", {"set_valuation_rate_for_rejected_materials": 1})
	def test_return_of_rejected_qty_leaves_out_the_accepted_valuation_charge(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		company = "_Test Company with perpetual inventory"
		receipt = make_purchase_receipt(
			company=company,
			warehouse=create_warehouse("_Test In-ward Warehouse", company=company),
			rejected_warehouse=create_warehouse("_Test Warehouse - Rejected Material", company=company),
			qty=3,
			rejected_qty=2,
			rate=100,
			do_not_save=1,
		)
		add_valuation_freight(receipt, 40)
		receipt.insert()
		receipt.submit()

		return_receipt = make_return_doc("Purchase Receipt", receipt.name)
		return_receipt.items[0].qty = 0
		return_receipt.items[0].received_qty = -2
		return_receipt.items[0].rejected_qty = -2
		return_receipt.submit()

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": return_receipt.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		)
		srbnb_account = get_default_account(company, STOCK_RECEIVED_BUT_NOT_BILLED)
		debits = {d.account: d.debit for d in gl_entries if d.debit}

		self.assertEqual(return_receipt.items[0].item_tax_amount, 0)
		self.assertEqual(debits, {srbnb_account: 200})
		self.assertEqual(sum(d.credit for d in gl_entries), 200)

	@ERPNextTestSuite.change_settings("Buying Settings", {"set_valuation_rate_for_rejected_materials": 1})
	def test_return_of_rejected_only_row_leaves_out_the_charge_of_other_rows(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		company = "_Test Company with perpetual inventory"
		receipt = make_purchase_receipt(
			company=company,
			warehouse=create_warehouse("_Test In-ward Warehouse", company=company),
			qty=3,
			rate=100,
			do_not_save=1,
		)
		receipt.append("items", receipt.items[0].as_dict(no_default_fields=True)).update(
			{
				"qty": 0,
				"received_qty": 2,
				"rejected_qty": 2,
				"rejected_warehouse": create_warehouse(
					"_Test Warehouse - Rejected Material", company=company
				),
			}
		)
		add_valuation_freight(receipt, 40)
		receipt.insert()
		receipt.submit()

		return_receipt = make_return_doc("Purchase Receipt", receipt.name)
		return_receipt.remove(return_receipt.items[0])
		return_receipt.submit()

		srbnb_account = get_default_account(company, STOCK_RECEIVED_BUT_NOT_BILLED)
		debits = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": return_receipt.name, "is_cancelled": 0, "debit": [">", 0]},
			fields=["account", "debit"],
		)

		self.assertEqual(return_receipt.items[0].item_tax_amount, 0)
		self.assertEqual({d.account: d.debit for d in debits}, {srbnb_account: 200})

	def test_valuation_charge_remainder_skips_rows_without_a_share(self):
		receipt = make_purchase_receipt(qty=1, rate=100, do_not_save=1)
		receipt.append("items", receipt.items[0].as_dict(no_default_fields=True))
		receipt.append("items", receipt.items[0].as_dict(no_default_fields=True)).update(
			{"rate": 0, "price_list_rate": 0, "is_free_item": 1}
		)
		receipt.append(
			"taxes",
			{
				"account_head": "_Test Account Shipping Charges - _TC",
				"add_deduct_tax": "Add",
				"category": "Valuation",
				"charge_type": "Actual",
				"cost_center": "Main - _TC",
				"description": "Freight",
				"tax_amount": 0.05,
			},
		)
		receipt.insert()

		self.assertEqual([d.item_tax_amount for d in receipt.items], [0.02, 0.03, 0])

	def test_landed_cost_of_returned_goods_is_not_posted_to_srbnb(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		company = "_Test Company with perpetual inventory"
		receipt = make_purchase_receipt(
			company=company,
			warehouse=create_warehouse("_Test In-ward Warehouse", company=company),
			qty=10,
			rate=100,
		)
		create_landed_cost_voucher("Purchase Receipt", receipt.name, company, charges=100)

		receipt_return = make_purchase_return(receipt.name)
		receipt_return.items[0].update({"qty": -4, "received_qty": -4})
		receipt_return.insert()
		frappe.get_doc("Purchase Receipt", receipt_return.name).submit()

		srbnb_account = get_default_account(company, STOCK_RECEIVED_BUT_NOT_BILLED)
		srbnb_debit = frappe.db.get_value(
			"GL Entry",
			{"voucher_no": receipt_return.name, "account": srbnb_account, "is_cancelled": 0},
			[{"SUM": "debit"}],
		)
		self.assertEqual(srbnb_debit, 400)

	def test_assets_bought_in_a_purchase_uom_carry_the_full_value(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		asset_item = make_item(
			"Test Asset Item Bought In Packs",
			{
				"is_stock_item": 0,
				"stock_uom": "Nos",
				"is_fixed_asset": 1,
				"auto_create_assets": 1,
				"asset_category": frappe.db.get_value("Item", "Test Asset Item", "asset_category"),
				"asset_naming_series": "ABC.###",
				"uoms": [{"uom": "Box", "conversion_factor": 4}],
			},
		).name

		receipt = make_purchase_receipt(
			item_code=asset_item, qty=1, rate=40000, uom="Box", stock_uom="Nos", conversion_factor=4
		)

		self.assertEqual(
			frappe.get_all("Asset", filters={"purchase_receipt": receipt.name}, pluck="net_purchase_amount"),
			[40000],
		)

		create_landed_cost_voucher("Purchase Receipt", receipt.name, receipt.company, charges=400)
		self.assertEqual(
			frappe.get_all("Asset", filters={"purchase_receipt": receipt.name}, pluck="net_purchase_amount"),
			[40400],
		)

	def test_inter_company_delivery_note_maps_the_kept_qty_of_a_submitted_receipt(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_inter_company_delivery_note

		receipt = make_purchase_receipt(qty=5, rate=100)
		self.submit_receipt_return(receipt, 2)
		draft_receipt = make_purchase_receipt(qty=3, rate=100, do_not_submit=1)

		with (
			patch("erpnext.accounts.doctype.sales_invoice.mapper.validate_inter_company_transaction"),
			patch(
				"erpnext.accounts.doctype.sales_invoice.mapper.get_inter_company_details",
				return_value=frappe._dict(company="_Test Company", party="_Test Customer"),
			),
		):
			delivery_note = make_inter_company_delivery_note(receipt.name)
			self.assertEqual([row.qty for row in delivery_note.items], [3])
			self.assertRaises(frappe.ValidationError, make_inter_company_delivery_note, draft_receipt.name)

			boxed_receipt = make_purchase_receipt(qty=5, rate=100, uom="_Test UOM 1", conversion_factor=4)
			self.submit_receipt_return(boxed_receipt, 1)
			delivery_note = make_inter_company_delivery_note(boxed_receipt.name)
			self.assertEqual([row.qty for row in delivery_note.items], [4])

			rejected_receipt = self.make_receipt_with_rejected_qty()
			self.submit_receipt_return(rejected_receipt, 2, from_rejected_warehouse=True)
			delivery_note = make_inter_company_delivery_note(rejected_receipt.name)
			self.assertEqual([row.qty for row in delivery_note.items], [8])

	def test_closed_receipt_cannot_be_invoiced(self):
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import update_purchase_receipt_status

		draft_receipt = make_purchase_receipt(qty=1, do_not_submit=1)
		self.assertRaises(
			frappe.ValidationError, update_purchase_receipt_status, draft_receipt.name, "Closed"
		)

		receipt = make_purchase_receipt(qty=4, rate=100)
		invoice = make_purchase_invoice(receipt.name)
		update_purchase_receipt_status(receipt.name, "Closed")

		self.assertRaises(frappe.ValidationError, make_purchase_invoice, receipt.name)
		self.assertRaises(frappe.ValidationError, invoice.insert)

	def test_partial_asset_return_needs_the_extra_draft_assets_removed(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		receipt = make_purchase_receipt(item_code="Test Asset Item", qty=2, rate=50000)
		receipt_return = make_purchase_return(receipt.name)
		receipt_return.items[0].update({"qty": -1, "received_qty": -1})
		self.assertRaises(frappe.ValidationError, receipt_return.insert)

		draft_asset = frappe.get_all("Asset", filters={"purchase_receipt": receipt.name}, pluck="name")[0]
		frappe.delete_doc("Asset", draft_asset)
		receipt_return.insert()
		receipt_return.submit()

	def test_order_credit_note_restores_the_provision(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		purchase_order = self.make_provisional_purchase_order()
		receipt = self.make_receipt_at_rate(purchase_order.name, 10, 200, "08:00")
		invoice = make_invoice_against_order(purchase_order.name, qty=10, rate=200)
		credit_note = make_return_doc("Purchase Invoice", invoice.name)
		credit_note.submit()

		self.assertEqual(
			self.get_provisional_balance(receipt.name, invoice.name, credit_note.name),
			self.get_provisional_balance(receipt.name),
		)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 200})
	def test_order_invoice_clears_the_provision_of_returned_receipts(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		purchase_order = self.make_provisional_purchase_order()
		first = self.make_receipt_at_rate(purchase_order.name, 6, 100, "08:00")
		receipt_return = make_return_doc("Purchase Receipt", first.name)
		receipt_return.update({"set_posting_time": 1, "posting_time": "09:00"})
		receipt_return.items[0].update({"qty": -2, "received_qty": -2})
		receipt_return.submit()
		second = self.make_receipt_at_rate(purchase_order.name, 4, 200, "10:00")

		invoice = make_invoice_against_order(purchase_order.name, qty=8, rate=200)

		self.assertEqual(
			self.get_provisional_balance(first.name, receipt_return.name, second.name, invoice.name), 0
		)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 200})
	def test_order_invoice_after_a_cancelled_one_reverses_only_the_open_provision(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		purchase_order = self.make_provisional_purchase_order()
		vouchers = self.bill_order_again_after_cancelling_its_first_invoice(purchase_order.name, (100, 200))
		self.assertEqual(self.get_provisional_balance(*vouchers), 0)

		credit_note = make_return_doc("Purchase Invoice", vouchers[-1])
		credit_note.submit()

		self.assertEqual(self.get_provisional_balance(*vouchers, credit_note.name), -600)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 200})
	def test_order_invoice_after_a_cancelled_one_clears_the_whole_open_provision(self):
		purchase_order = self.make_provisional_purchase_order()
		vouchers = self.bill_order_again_after_cancelling_its_first_invoice(purchase_order.name, (200, 100))

		self.assertEqual(self.get_provisional_balance(*vouchers), 0)

	def bill_order_again_after_cancelling_its_first_invoice(self, purchase_order, rates):
		vouchers = [
			self.make_receipt_at_rate(purchase_order, 6, rates[0], "08:00").name,
			self.make_receipt_at_rate(purchase_order, 4, rates[1], "10:00").name,
		]
		first = make_invoice_against_order(purchase_order, qty=6, rate=200)
		vouchers.append(make_invoice_against_order(purchase_order, qty=4, rate=200).name)
		frappe.get_doc("Purchase Invoice", first.name).cancel()
		vouchers.append(make_invoice_against_order(purchase_order, qty=6, rate=200).name)

		return vouchers

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 200})
	def test_order_invoices_submitted_out_of_order_clear_the_provision(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_invoice_from_order,
		)

		purchase_order = self.make_provisional_purchase_order()
		vouchers = [
			self.make_receipt_at_rate(purchase_order.name, 6, 100, "08:00").name,
			self.make_receipt_at_rate(purchase_order.name, 4, 200, "10:00").name,
		]
		drafts = []
		for qty in (3, 7):
			invoice = make_invoice_from_order(purchase_order.name)
			invoice.items[0].update({"qty": qty, "rate": 200})
			drafts.append(invoice.insert())

		for invoice in reversed(drafts):
			invoice.submit()
			vouchers.append(invoice.name)

		self.assertEqual(self.get_provisional_balance(*vouchers), 0)

	def test_non_stock_receipt_in_closed_period_can_be_cancelled(self):
		from erpnext.accounts.doctype.payment_reconciliation.test_payment_reconciliation import (
			make_period_closing_voucher,
		)
		from erpnext.accounts.utils import get_fiscal_year

		closed_date = add_days(get_fiscal_year(today(), company="_Test Company")[1], -1)
		make_period_closing_voucher(
			company="_Test Company", cost_center="Main - _TC", posting_date=closed_date
		)
		item = make_item("_Test Non Stock Closed Period Item", {"is_stock_item": 0}).name

		with self.change_settings("Stock Reposting Settings", item_based_reposting=0):
			receipt = make_purchase_receipt(item_code=item, posting_date=closed_date)
			receipt.cancel()

		self.assertEqual(receipt.docstatus, 2)
		self.assertFalse(frappe.db.exists("Repost Item Valuation", {"voucher_no": receipt.name}))

	def test_stock_receipt_cancel_still_queues_voucher_repost(self):
		with self.change_settings("Stock Reposting Settings", item_based_reposting=0):
			receipt = make_purchase_receipt(qty=1, rate=100)
			receipt.cancel()

		self.assertTrue(frappe.db.exists("Repost Item Valuation", {"voucher_no": receipt.name}))

	def test_received_stock_qty_set_on_first_save_without_received_qty(self):
		item = make_item(
			properties={
				"stock_uom": "_Test UOM",
				"uoms": [
					{"uom": "_Test UOM", "conversion_factor": 1},
					{"uom": "_Test UOM 1", "conversion_factor": 12},
				],
			}
		)
		receipt = make_purchase_receipt(
			item_code=item.name,
			qty=2,
			rejected_qty=1,
			uom="_Test UOM 1",
			conversion_factor=12,
			do_not_save=True,
		)
		receipt.items[0].received_qty = 0
		receipt.insert()

		self.assertEqual(receipt.items[0].received_qty, 3)
		self.assertEqual(receipt.items[0].received_stock_qty, 36)

	def test_previous_row_valuation_charge_follows_each_item_tax(self):
		receipt = self.make_receipt_with_previous_row_charge()

		self.assertEqual([d.item_tax_amount for d in receipt.items], [0, 50])
		self.assertEqual([d.valuation_rate for d in receipt.items], [100, 105])

	def test_previous_row_charge_keeps_split_of_older_receipts(self):
		receipt = self.make_receipt_with_previous_row_charge()
		charge = receipt.taxes[1]

		receipt.reload()
		receipt.update_valuation_rate(reset_outgoing_rate=False)
		self.assertEqual([d.item_tax_amount for d in receipt.items], [0, 50])

		# a receipt valued before the flag existed was split by net amount
		charge.db_set("allocate_by_item_wise_tax", 0)
		receipt.reload()
		receipt.update_valuation_rate(reset_outgoing_rate=False)
		self.assertEqual([d.item_tax_amount for d in receipt.items], [25, 25])
		self.assertEqual(receipt.get_capitalized_valuation_tax()[charge.name], 50)

	def test_return_values_previous_row_charge_as_its_receipt(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		receipt = self.make_receipt_with_previous_row_charge()
		receipt.submit()
		receipt.taxes[1].db_set("allocate_by_item_wise_tax", 0)

		return_receipt = make_purchase_return(receipt.name)
		return_receipt.insert()
		self.assertEqual([d.item_tax_amount for d in return_receipt.items], [-25, -25])

	def test_charge_added_on_return_follows_each_item_tax(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		receipt = self.make_receipt_with_previous_row_charge(with_charge=False)
		receipt.submit()

		return_receipt = make_purchase_return(receipt.name)
		return_receipt.append("taxes", self.get_previous_row_charge())
		return_receipt.insert()
		self.assertEqual([d.item_tax_amount for d in return_receipt.items], [0, -50])

	def test_previous_row_charge_that_totals_zero_spreads_nothing(self):
		frappe.local.enable_perpetual_inventory["_Test Company"] = 1
		set_default_account(
			"_Test Company", STOCK_RECEIVED_BUT_NOT_BILLED, "Stock Received But Not Billed - _TC"
		)
		set_default_account("_Test Company", INVENTORY, "Stock In Hand - _TC")
		receipt = self.make_receipt_with_previous_row_charge(tax_rates=(10, -10), second_is_stock=0)
		receipt.submit()

		self.assertEqual(receipt.taxes[1].base_tax_amount, 0)
		self.assertEqual(receipt.items[0].item_tax_amount, 0)
		gl_entries = get_gl_entries("Purchase Receipt", receipt.name)
		self.assertEqual(sum(d.debit for d in gl_entries), 1000)
		self.assertEqual(sum(d.credit for d in gl_entries), 1000)

	def make_receipt_with_previous_row_charge(self, tax_rates=(0, None), second_is_stock=1, with_charge=True):
		"""Two items at 1000 under a 10% tax, each at its Item Tax Template rate (None: no template),
		and a 50% Previous Row valuation charge on that tax."""
		items = [
			make_item("_Test Excise Exempt Item", {"is_stock_item": 1}).name,
			make_item(
				"_Test Excise Taxed Item" if second_is_stock else "_Test Excise Non Stock Item",
				{"is_stock_item": second_is_stock},
			).name,
		]

		receipt = make_purchase_receipt(item_code=items[0], qty=10, rate=100, do_not_save=True)
		row = receipt.items[0]
		receipt.append(
			"items",
			{"item_code": items[1], "qty": 10, "rate": 100, "warehouse": row.warehouse, "uom": row.uom},
		)
		for item, rate in zip(receipt.items, tax_rates, strict=True):
			if rate is not None:
				item.item_tax_template = self.get_excise_tax_template(rate)

		receipt.append(
			"taxes",
			{
				"category": "Total",
				"charge_type": "On Net Total",
				"account_head": "_Test Account Excise Duty - _TC",
				"description": "Excise",
				"rate": 10,
			},
		)
		if with_charge:
			receipt.append("taxes", self.get_previous_row_charge())

		return receipt.insert()

	def get_excise_tax_template(self, rate):
		title = f"_Test Excise Rate {rate}"
		if not frappe.db.exists("Item Tax Template", f"{title} - _TC"):
			frappe.get_doc(
				{
					"doctype": "Item Tax Template",
					"title": title,
					"company": "_Test Company",
					"taxes": [{"tax_type": "_Test Account Excise Duty - _TC", "tax_rate": rate}],
				}
			).insert()

		return f"{title} - _TC"

	def get_previous_row_charge(self):
		return {
			"category": "Valuation and Total",
			"charge_type": "On Previous Row Amount",
			"row_id": 1,
			"account_head": "_Test Account Shipping Charges - _TC",
			"cost_center": "Main - _TC",
			"description": "Freight on excise",
			"rate": 50,
		}

	def make_receipt_at_rate(self, purchase_order, qty, rate, posting_time):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_receipt_from_order,
		)

		receipt = make_receipt_from_order(purchase_order)
		receipt.set_posting_time = 1
		receipt.posting_time = posting_time
		receipt.items[0].update({"received_qty": qty, "qty": qty, "rate": rate})
		receipt.submit()
		return receipt

	def make_receipt_from_usd_invoice(self, receipt_conversion_rate, receipt_row=None):
		"""Receipt at another exchange rate from a USD invoice of 3 @ 10.33 at 85.37."""
		from erpnext.accounts.doctype.purchase_invoice.mapper import make_purchase_receipt as make_receipt
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		pi = make_purchase_invoice(
			company="_Test Company with perpetual inventory",
			supplier="_Test Supplier USD",
			currency="USD",
			conversion_rate=85.37,
			qty=3,
			rate=10.33,
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="Stock Received But Not Billed - TCP1",
			item_code=make_item(
				properties={"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 3}]}
			).name,
			do_not_save=True,
		)
		pi.credit_to = "_Test Payable USD - TCP1"
		pi.submit()

		pr = frappe.get_doc(make_receipt(pi.name))
		pr.conversion_rate = receipt_conversion_rate
		pr.items[0].update(receipt_row or {})
		pr.submit()
		return pr

	def test_receipt_from_invoice_at_another_rate_books_matching_account_currency_amounts(self):
		"""The exchange difference rows of a receipt made from a foreign currency invoice book the same
		amounts in an account in the company currency."""
		pr = self.make_receipt_from_usd_invoice(83.11)

		gl_entries = frappe.get_all(
			"GL Entry",
			{"voucher_no": pr.name, "is_cancelled": 0},
			["account", "debit", "credit", "debit_in_account_currency", "credit_in_account_currency"],
		)
		gain_loss_account = get_default_account(pr.company, EXCHANGE_GAIN_LOSS)
		self.assertEqual({entry.account: entry.debit for entry in gl_entries}.get(gain_loss_account), 70.04)

		for entry in gl_entries:
			self.assertEqual(entry.debit, entry.debit_in_account_currency)
			self.assertEqual(entry.credit, entry.credit_in_account_currency)

	def test_receipt_in_another_uom_than_its_invoice_books_exchange_difference(self):
		pr = self.make_receipt_from_usd_invoice(
			83.11, {"uom": "Box", "conversion_factor": 3, "qty": 1, "received_qty": 1, "rate": 30.99}
		)

		gain_loss_account = get_default_account(pr.company, EXCHANGE_GAIN_LOSS)
		difference = frappe.db.get_value(
			"GL Entry", {"voucher_no": pr.name, "account": gain_loss_account, "is_cancelled": 0}, "debit"
		)
		self.assertEqual(difference, 70.04)

	def test_moving_average_purchase_return_leaves_no_negative_stock_value(self):
		"""A purchase return at a rate above the moving average takes out at most what is in stock."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item_code = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		make_stock_entry(item_code=item_code, qty=10, rate=100, to_warehouse="Stores - TCP1")
		pr = make_purchase_receipt(
			item_code=item_code,
			qty=10,
			rate=300,
			warehouse="Stores - TCP1",
			company="_Test Company with perpetual inventory",
		)
		make_stock_entry(item_code=item_code, qty=15, from_warehouse="Stores - TCP1")

		purchase_return = make_return_doc("Purchase Receipt", pr.name)
		purchase_return.items[0].qty = -4
		purchase_return.items[0].received_qty = -4
		purchase_return.submit()

		stock_value, valuation_rate = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": purchase_return.name, "is_cancelled": 0},
			["stock_value", "valuation_rate"],
		)
		self.assertEqual(stock_value, 0)
		self.assertEqual(valuation_rate, 0)

		gl_entries = get_gl_entries("Purchase Receipt", purchase_return.name, skip_cancelled=True)
		self.assertEqual(
			{gle.account: (gle.debit, gle.credit) for gle in gl_entries},
			{
				"Stock In Hand - TCP1": (0, 1000),
				"Stock Received But Not Billed - TCP1": (1200, 0),
				"Cost of Goods Sold - TCP1": (0, 200),
			},
		)

	def test_internal_receipt_return_takes_back_the_lot_it_received(self):
		"""A return of an internal receipt with no delivery row link still takes back the lot it received."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		company = "_Test Company with perpetual inventory"
		item_code = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		make_stock_entry(item_code=item_code, qty=3, rate=100, to_warehouse="Stores - TCP1", company=company)
		make_stock_entry(
			item_code=item_code, qty=10, rate=300, to_warehouse="Finished Goods - TCP1", company=company
		)
		dn = create_delivery_note(
			item_code=item_code,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=3,
			rate=100,
			warehouse="Stores - TCP1",
			target_warehouse="Goods In Transit - TCP1",
		)
		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = "Finished Goods - TCP1"
		pr.submit()

		purchase_return = make_return_doc("Purchase Receipt", pr.name)
		# as on a return made before the delivery row link was copied onto it
		purchase_return.items[0].delivery_note_item = None
		purchase_return.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": purchase_return.name, "warehouse": "Finished Goods - TCP1", "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, -300)
		self.assertFalse(
			frappe.db.exists(
				"GL Entry", {"voucher_no": purchase_return.name, "account": "Cost of Goods Sold - TCP1"}
			)
		)

	def test_return_of_receipt_from_invoice_at_another_rate_reverses_exchange_difference(self):
		self.assert_return_reverses_exchange_difference()

	def test_return_in_another_uom_reverses_exchange_difference(self):
		self.assert_return_reverses_exchange_difference(
			{"uom": "Box", "conversion_factor": 3, "qty": -1, "received_qty": -1, "rate": 30.99}
		)

	def assert_return_reverses_exchange_difference(self, return_row=None):
		"""Full return of a receipt made at 83.11 from a USD invoice at 85.37 reverses its 70.04."""
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

		pr = self.make_receipt_from_usd_invoice(83.11)
		pr_return = make_purchase_return(pr.name)
		pr_return.items[0].update(return_row or {})
		pr_return.submit()

		gain_loss_account = get_default_account(pr.company, EXCHANGE_GAIN_LOSS)
		reversed_amount = frappe.db.get_value(
			"GL Entry",
			{"voucher_no": pr_return.name, "account": gain_loss_account, "is_cancelled": 0},
			"credit",
		)
		self.assertEqual(reversed_amount, 70.04)

	def test_landed_cost_on_internal_receipt_stays_out_of_transit(self):
		"""The transit leg of an internal receipt gives back what the delivery put in transit; the
		landed cost goes only to the stock received."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		company = "_Test Company with perpetual inventory"
		transit_warehouse = "Goods In Transit - TCP1"
		item_code = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		make_stock_entry(item_code=item_code, qty=6, rate=100, to_warehouse="Stores - TCP1", company=company)
		for _ in range(2):
			dn = create_delivery_note(
				item_code=item_code,
				company=company,
				customer="_Test Internal Customer 2",
				cost_center="Main - TCP1",
				expense_account="Cost of Goods Sold - TCP1",
				qty=3,
				rate=100,
				warehouse="Stores - TCP1",
				target_warehouse=transit_warehouse,
			)
		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = "Finished Goods - TCP1"
		pr.submit()

		make_landed_cost_voucher(
			company=company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=30,
			distribute_charges_based_on="Qty",
			expense_account="Expenses Included In Valuation - TCP1",
		)

		bin_value = {
			warehouse: frappe.db.get_value(
				"Bin", {"item_code": item_code, "warehouse": warehouse}, "stock_value"
			)
			for warehouse in (transit_warehouse, "Finished Goods - TCP1")
		}
		self.assertEqual(bin_value, {transit_warehouse: 300, "Finished Goods - TCP1": 330})
		self.assertFalse(
			frappe.db.exists(
				"GL Entry",
				{"voucher_no": pr.name, "account": "Cost of Goods Sold - TCP1", "is_cancelled": 0},
			)
		)

	def test_internal_receipt_keeps_the_cost_of_each_serial_no(self):
		"""Serial Nos that leave in one internal delivery row keep their own cost in the receiving warehouse."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		item = make_item(properties={"has_serial_no": 1, "serial_no_series": "SN-ITC-.#####"}).name
		lots = [get_serial_nos_from_bundle(bundle) for bundle in receive_lots(item, (101, 133))]
		dn = make_internal_delivery_of_lots(item, {"serial_nos": [lots[0][0], *lots[1]]})

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = "Finished Goods - TCP1"
		pr.submit()

		self.assertEqual(
			get_stock_value_by_warehouse(pr.name),
			{"Work In Progress - TCP1": -367.0, "Finished Goods - TCP1": 367.0},
		)
		self.assertEqual(
			get_package_rates(pr.name, "Finished Goods - TCP1"),
			{lots[0][0]: 101.0, lots[1][0]: 133.0, lots[1][1]: 133.0},
		)

	def test_internal_receipt_keeps_the_cost_of_each_batch(self):
		"""Batches that leave in one internal delivery row keep their own cost in the receiving warehouse."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		item = make_item(properties={"has_batch_no": 1, "create_new_batch": 1}).name
		batches = [get_batch_from_bundle(bundle) for bundle in receive_lots(item, (101, 133))]
		dn = make_internal_delivery_of_lots(item, {"batches": {batches[0]: 1, batches[1]: 2}})

		pr = make_inter_company_purchase_receipt(dn.name)
		pr.items[0].warehouse = "Finished Goods - TCP1"
		pr.submit()

		self.assertEqual(
			get_stock_value_by_warehouse(pr.name),
			{"Work In Progress - TCP1": -367.0, "Finished Goods - TCP1": 367.0},
		)
		self.assertEqual(
			get_package_rates(pr.name, "Finished Goods - TCP1"), {batches[0]: 101.0, batches[1]: 133.0}
		)

	def test_second_internal_receipt_of_a_batch_takes_the_rest_of_transit(self):
		"""A second internal receipt of a batch item takes what the first one left in transit."""
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = make_item(properties={"has_batch_no": 1, "create_new_batch": 1}).name
		dn = create_delivery_note(
			item_code=item,
			company="_Test Company with perpetual inventory",
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=2,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			batch_no=get_batch_from_bundle(receive_lots(item, (101,))[0]),
			use_serial_batch_fields=1,
		)

		for qty in (1, 1):
			pr = make_inter_company_purchase_receipt(dn.name)
			pr.items[0].update({"warehouse": "Finished Goods - TCP1", "qty": qty})
			pr.submit()

		transit = {"item_code": item, "warehouse": "Work In Progress - TCP1"}
		self.assertEqual(frappe.db.get_value("Bin", transit, ["actual_qty", "stock_value"]), (0.0, 0.0))


def create_asset_category_for_pr_test():
	category_name = "Test Asset Category for PR"

	asset_category = frappe.get_doc(
		{
			"doctype": "Asset Category",
			"asset_category_name": category_name,
			"enable_cwip_accounting": 0,
			"depreciation_method": "Straight Line",
			"total_number_of_depreciations": 12,
			"frequency_of_depreciation": 1,
			"accounts": [
				{
					"company_name": "Asset Company",
					"fixed_asset_account": "Electronic Equipment - AC",
				}
			],
		}
	).insert()
	return asset_category


def get_sl_entries(voucher_type, voucher_no):
	return frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_type": voucher_type, "voucher_no": voucher_no},
		fields=["actual_qty", "warehouse", "stock_value_difference"],
		order_by="posting_time desc",
	)


def get_stock_value_by_warehouse(voucher_no):
	return {
		d.warehouse: flt(d.stock_value_difference, 2)
		for d in frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": voucher_no, "is_cancelled": 0},
			fields=["warehouse", "stock_value_difference"],
		)
	}


def get_gl_entries(voucher_type, voucher_no, skip_cancelled=False, as_dict=True):
	gl = frappe.qb.DocType("GL Entry")
	gl_query = (
		frappe.qb.from_(gl)
		.select(
			gl.account,
			gl.debit,
			gl.credit,
			gl.cost_center,
		)
		.where((gl.voucher_type == voucher_type) & (gl.voucher_no == voucher_no))
		.orderby(gl.account, order=frappe.qb.desc)
	)
	if skip_cancelled:
		gl_query = gl_query.where(gl.is_cancelled == 0)
	else:
		gl_query = gl_query.select(gl.is_cancelled)
	return gl_query.run(as_dict=as_dict)


def get_taxes(**args):
	args = frappe._dict(args)

	return [
		{
			"account_head": "_Test Account Shipping Charges - TCP1",
			"add_deduct_tax": "Add",
			"category": "Valuation and Total",
			"charge_type": "Actual",
			"cost_center": args.cost_center or "Main - TCP1",
			"description": "Shipping Charges",
			"doctype": "Purchase Taxes and Charges",
			"parentfield": "taxes",
			"rate": 100.0,
			"tax_amount": 100.0,
		},
		{
			"account_head": "_Test Account VAT - TCP1",
			"add_deduct_tax": "Add",
			"category": "Total",
			"charge_type": "Actual",
			"cost_center": args.cost_center or "Main - TCP1",
			"description": "VAT",
			"doctype": "Purchase Taxes and Charges",
			"parentfield": "taxes",
			"rate": 120.0,
			"tax_amount": 120.0,
		},
		{
			"account_head": "_Test Account Customs Duty - TCP1",
			"add_deduct_tax": "Add",
			"category": "Valuation",
			"charge_type": "Actual",
			"cost_center": args.cost_center or "Main - TCP1",
			"description": "Customs Duty",
			"doctype": "Purchase Taxes and Charges",
			"parentfield": "taxes",
			"rate": 150.0,
			"tax_amount": 150.0,
		},
	]


def get_items(**args):
	args = frappe._dict(args)
	return [
		{
			"base_amount": 250.0,
			"conversion_factor": 1.0,
			"description": "_Test Item",
			"doctype": "Purchase Receipt Item",
			"item_code": "_Test Item",
			"item_name": "_Test Item",
			"parentfield": "items",
			"qty": 5.0,
			"rate": 50.0,
			"received_qty": 5.0,
			"rejected_qty": 0.0,
			"stock_uom": "_Test UOM",
			"uom": "_Test UOM",
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"cost_center": args.cost_center or "Main - _TC",
		},
		{
			"base_amount": 250.0,
			"conversion_factor": 1.0,
			"description": "_Test Item Home Desktop 100",
			"doctype": "Purchase Receipt Item",
			"item_code": "_Test Item Home Desktop 100",
			"item_name": "_Test Item Home Desktop 100",
			"parentfield": "items",
			"qty": 5.0,
			"rate": 50.0,
			"received_qty": 5.0,
			"rejected_qty": 0.0,
			"stock_uom": "_Test UOM",
			"uom": "_Test UOM",
			"warehouse": args.warehouse or "_Test Warehouse 1 - _TC",
			"cost_center": args.cost_center or "Main - _TC",
		},
	]


def make_receipts_against_order(purchase_order: str, receipts: tuple) -> list:
	from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt as make_receipt_from_order

	receipt_docs = []
	for qty, posting_time in receipts:
		pr = make_receipt_from_order(purchase_order)
		pr.set_posting_time = 1
		pr.posting_time = posting_time
		pr.items[0].received_qty = qty
		pr.items[0].qty = qty
		pr.submit()
		receipt_docs.append(pr)

	return receipt_docs


def submit_return_in_stock_uom(doc, qty: float, rate: float):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return_doc = make_return_doc(doc.doctype, doc.name)
	return_doc.items[0].update(
		{
			"uom": return_doc.items[0].stock_uom,
			"conversion_factor": 1,
			"qty": -qty,
			"received_qty": -qty,
			"rate": rate,
			"price_list_rate": 0,
		}
	)
	if doc.doctype == "Purchase Invoice":
		return_doc.update_billed_amount_in_purchase_receipt = 1
	return_doc.submit()
	return return_doc


def make_order_in_boxes(qty: float, rate: float):
	from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

	item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}])
	purchase_order = create_purchase_order(item_code=item.name, qty=qty, rate=rate, do_not_save=True)
	purchase_order.items[0].update({"uom": "Box", "conversion_factor": 12})
	purchase_order.submit()
	return purchase_order


def make_receipt_in_stock_uom(purchase_order: str, qty: float, rate: float, posting_time: str = "08:00"):
	from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt as make_receipt_from_order

	pr = make_receipt_from_order(purchase_order)
	pr.set_posting_time = 1
	pr.posting_time = posting_time
	pr.items[0].update(
		{
			"uom": pr.items[0].stock_uom,
			"conversion_factor": 1,
			"qty": qty,
			"received_qty": qty,
			"rate": rate,
			"price_list_rate": 0,
		}
	)
	pr.submit()
	return pr


def get_amount_differences(receipts: list) -> list:
	return [
		frappe.db.get_value(
			"Purchase Receipt Item", pr.items[0].name, "amount_difference_with_purchase_invoice"
		)
		for pr in receipts
	]


def make_invoiced_receipt(invoice_rate: float):
	pr = make_purchase_receipt(qty=6, rate=100)
	pi = make_purchase_invoice(pr.name)
	pi.items[0].rate = invoice_rate
	pi.submit()

	return pr, pi


def make_debit_note_against_invoice(purchase_invoice: str, qty: float, rate: float):
	from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note

	debit_note = make_debit_note(purchase_invoice)
	debit_note.items[0].qty = qty
	debit_note.items[0].rate = rate
	debit_note.submit()

	return debit_note


def make_receipt_return(purchase_receipt: str, qty: float):
	from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return

	receipt_return = make_purchase_return(purchase_receipt)
	receipt_return.items[0].qty = -qty
	receipt_return.items[0].received_qty = -qty
	receipt_return.submit()

	return receipt_return


def make_invoice_against_order(purchase_order: str, qty: float, rate: float):
	from erpnext.buying.doctype.purchase_order.mapper import make_purchase_invoice as make_invoice_from_order

	pi = make_invoice_from_order(purchase_order)
	pi.items[0].qty = qty
	pi.items[0].rate = rate
	pi.submit()

	return pi


def add_valuation_freight(doc, amount):
	doc.append(
		"taxes",
		{
			"account_head": "Expenses Included In Valuation - TCP1",
			"add_deduct_tax": "Add",
			"category": "Valuation",
			"charge_type": "Actual",
			"cost_center": "Main - TCP1",
			"description": "Freight",
			"tax_amount": amount,
		},
	)


def make_internal_delivery_of_fractional_boxes():
	"""Internal Delivery Note of 6 Box at 0.3356 Kg into an in-transit warehouse, so its stock qty (2.01 Kg)
	is less than the rounded stock qty of two halves (1.01 Kg each)."""
	from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

	company = "_Test Company with perpetual inventory"
	from_warehouse = create_warehouse("_Test Transfer From", company=company)
	transit_warehouse = create_warehouse("_Test Transfer Transit", company=company)
	item = make_item(
		properties={"is_stock_item": 1, "stock_uom": "Kg"},
		uoms=[{"uom": "Box", "conversion_factor": 0.3356}],
	).name

	make_purchase_receipt(
		item_code=item, company=company, warehouse=from_warehouse, qty=10, rate=100, uom="Kg"
	)

	dn = create_delivery_note(
		item_code=item,
		company=company,
		customer="_Test Internal Customer 2",
		cost_center="Main - TCP1",
		expense_account="Cost of Goods Sold - TCP1",
		qty=6,
		warehouse=from_warehouse,
		target_warehouse=transit_warehouse,
		do_not_submit=True,
	)
	dn.items[0].update({"uom": "Box", "conversion_factor": 0.3356})
	dn.submit()
	return dn, transit_warehouse


def receive_lots(item_code, rates):
	"""Receive 2 units of the item into Stores - TCP1 at each rate; returns the package of each receipt."""
	return [
		make_purchase_receipt(
			item_code=item_code,
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			qty=2,
			rate=rate,
			posting_date=add_days(today(), -2),
		)
		.items[0]
		.serial_and_batch_bundle
		for rate in rates
	]


def make_internal_delivery_of_lots(item_code, lots, doctype="Delivery Note"):
	"""Internal delivery of the given serial nos or batches in one row from Stores to Work In Progress."""
	company = "_Test Company with perpetual inventory"
	qty = len(lots.get("serial_nos") or []) or sum(lots["batches"].values())
	package = make_serial_batch_bundle(
		{
			"item_code": item_code,
			"warehouse": "Stores - TCP1",
			"company": company,
			"qty": -qty,
			"voucher_type": doctype,
			"serial_nos": lots.get("serial_nos"),
			"batches": frappe._dict({batch: -qty for batch, qty in (lots.get("batches") or {}).items()}),
			"type_of_transaction": "Outward",
			"do_not_submit": True,
		}
	).name

	doc = frappe.new_doc(doctype)
	doc.update({"company": company, "customer": "_Test Internal Customer 2", "currency": "INR"})
	if doctype == "Sales Invoice":
		doc.update({"update_stock": 1, "debit_to": "Debtors - TCP1"})

	doc.append(
		"items",
		{
			"item_code": item_code,
			"qty": qty,
			"rate": 500,
			"warehouse": "Stores - TCP1",
			"target_warehouse": "Work In Progress - TCP1",
			"serial_and_batch_bundle": package,
			"cost_center": "Main - TCP1",
			"expense_account": "Cost of Goods Sold - TCP1",
			"income_account": "Sales - TCP1",
		},
	)
	doc.submit()
	return doc


def make_internal_delivery_of_two_batches():
	"""Internal delivery of 2 units each of two batches into Work In Progress - TCP1."""
	item_code = make_item(
		properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-ITB-.####"}
	).name
	batches = [get_batch_from_bundle(package) for package in receive_lots(item_code, [100, 200])]
	delivery_note = make_internal_delivery_of_lots(item_code, {"batches": {batches[0]: 2, batches[1]: 2}})
	return item_code, batches, delivery_note


def make_internal_receipt(delivery_note, accepted_qty, rejected_qty):
	"""Receipt of the delivery into Finished Goods - TCP1, rejecting into _Test Warehouse 1 - TCP1."""
	from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

	pr = make_inter_company_purchase_receipt(delivery_note.name)
	pr.items[0].update(
		{
			"warehouse": "Finished Goods - TCP1",
			"qty": accepted_qty,
			"rejected_qty": rejected_qty,
			"received_qty": accepted_qty + rejected_qty,
			"rejected_warehouse": create_warehouse("_Test Warehouse 1", company=pr.company),
		}
	)
	return pr


def get_stock_qty_by_warehouse(voucher_no):
	return dict(
		frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": voucher_no, "is_cancelled": 0},
			fields=["warehouse", "actual_qty"],
			as_list=True,
		)
	)


def get_batch_qty_by_warehouse(voucher_no):
	"""Batch qty of each stock ledger entry of the voucher, by warehouse."""
	sle = frappe.qb.DocType("Stock Ledger Entry")
	entry = frappe.qb.DocType("Serial and Batch Entry")
	data = (
		frappe.qb.from_(sle)
		.inner_join(entry)
		.on(entry.parent == sle.serial_and_batch_bundle)
		.select(sle.warehouse, entry.batch_no, fn.Sum(entry.qty))
		.where((sle.voucher_no == voucher_no) & (sle.is_cancelled == 0))
		.groupby(sle.warehouse, entry.batch_no)
		.run()
	)

	batch_qty = {}
	for warehouse, batch_no, qty in data:
		batch_qty.setdefault(warehouse, {})[batch_no] = qty

	return batch_qty


def get_package_rates(voucher_no, warehouse):
	"""Rate of each serial no or batch in the package of the voucher's entry into the warehouse."""
	package = frappe.db.get_value(
		"Stock Ledger Entry",
		{"voucher_no": voucher_no, "warehouse": warehouse, "is_cancelled": 0},
		"serial_and_batch_bundle",
	)
	return {
		entry.serial_no or entry.batch_no: entry.incoming_rate
		for entry in frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": package},
			fields=["serial_no", "batch_no", "incoming_rate"],
		)
	}


def make_purchase_receipt(**args):
	frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 1)
	pr = frappe.new_doc("Purchase Receipt")
	args = frappe._dict(args)
	pr.posting_date = args.posting_date or today()
	if args.posting_time:
		pr.posting_time = args.posting_time
	if args.posting_date or args.posting_time:
		pr.set_posting_time = 1
	pr.company = args.company or "_Test Company"
	pr.supplier = args.supplier or "_Test Supplier"
	pr.is_subcontracted = args.is_subcontracted or 0
	pr.supplier_warehouse = args.supplier_warehouse or "_Test Warehouse 1 - _TC"
	pr.currency = args.currency or "INR"
	pr.is_return = args.is_return
	pr.return_against = args.return_against
	pr.apply_putaway_rule = args.apply_putaway_rule

	if args.get("conversion_rate") is not None:
		pr.conversion_rate = args.conversion_rate

	qty = args.qty if args.qty is not None else 5
	rejected_qty = args.rejected_qty or 0
	received_qty = args.received_qty or flt(rejected_qty) + flt(qty)

	item_code = args.item or args.item_code or "_Test Item"
	uom = args.uom or frappe.db.get_value("Item", item_code, "stock_uom") or "_Test UOM"

	bundle_id = None
	if not args.use_serial_batch_fields and (args.get("batch_no") or args.get("serial_no")):
		batches = {}
		if args.get("batch_no"):
			batches = frappe._dict({args.batch_no: qty})

		serial_nos = args.get("serial_no") or []

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_code,
					"warehouse": args.warehouse or "_Test Warehouse - _TC",
					"qty": qty,
					"batches": batches,
					"voucher_type": "Purchase Receipt",
					"serial_nos": serial_nos,
					"posting_date": args.posting_date or today(),
					"posting_time": args.posting_time,
					"do_not_submit": 1,
				}
			)
		).name

	pr.append(
		"items",
		{
			"item_code": item_code,
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"qty": qty,
			"received_qty": received_qty,
			"rejected_qty": rejected_qty,
			"rejected_warehouse": args.rejected_warehouse or "_Test Rejected Warehouse - _TC"
			if rejected_qty != 0
			else "",
			"rate": args.rate if args.rate is not None else 50,
			"conversion_factor": args.conversion_factor or 1.0,
			"stock_qty": flt(qty) * (flt(args.conversion_factor) or 1.0),
			"serial_and_batch_bundle": bundle_id,
			"stock_uom": args.stock_uom or "_Test UOM",
			"uom": uom,
			"cost_center": args.cost_center or frappe.get_cached_value("Company", pr.company, "cost_center"),
			"asset_location": args.location or "Test Location",
			"use_serial_batch_fields": args.use_serial_batch_fields or 0,
			"serial_no": args.serial_no if args.use_serial_batch_fields else "",
			"batch_no": args.batch_no if args.use_serial_batch_fields else "",
		},
	)

	if args.get_multiple_items:
		pr.items = []

		company_cost_center = frappe.get_cached_value("Company", pr.company, "cost_center")
		cost_center = args.cost_center or company_cost_center

		for item in get_items(warehouse=args.warehouse, cost_center=cost_center):
			pr.append("items", item)

	if args.get_taxes_and_charges:
		for tax in get_taxes():
			pr.append("taxes", tax)

	if not args.do_not_save:
		pr.insert()
		if not args.do_not_submit:
			pr.submit()
		pr.load_from_db()

	return pr


def make_inter_company_delivery_note(stock):
	"""Delivery of a new batch item to _Test Company; stock is the (qty, rate) of each received batch."""
	from erpnext.selling.doctype.customer.test_customer import create_internal_customer
	from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
	from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

	seller = "_Test Company with perpetual inventory"
	customer = create_internal_customer(represents_company="_Test Company")
	allow_party_to_transact_with("Customer", customer, seller)
	allow_party_to_transact_with("Supplier", "_Test Internal Supplier 2", "_Test Company")

	item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1}).name
	for qty, rate in stock:
		make_stock_entry(item_code=item, target="Stores - TCP1", qty=qty, basic_rate=rate, company=seller)

	dn = create_delivery_note(
		item_code=item,
		company=seller,
		customer=customer,
		cost_center="Main - TCP1",
		expense_account="Cost of Goods Sold - TCP1",
		qty=sum(qty for qty, _ in stock),
		rate=500,
		warehouse="Stores - TCP1",
		do_not_submit=True,
	)
	dn.selling_price_list = "_Test Price List"
	dn.submit()
	return dn.reload()


def allow_party_to_transact_with(doctype, party, company):
	doc = frappe.get_doc(doctype, party)
	if company not in [d.company for d in doc.companies]:
		doc.append("companies", {"company": company})
		doc.save()
