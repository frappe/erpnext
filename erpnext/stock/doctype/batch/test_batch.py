# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
from unittest.mock import patch

import frappe
from frappe.exceptions import ValidationError
from frappe.utils import cint, flt, nowtime
from frappe.utils.data import add_to_date, getdate

from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.stock.doctype.batch.batch import get_batch_qty, make_batch
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
	BatchNegativeStockError,
)
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.get_item_details import get_item_details
from erpnext.stock.serial_batch_bundle import SerialBatchCreation
from erpnext.stock.serial_batch_bundle.availability.serial_nos import get_available_serial_nos
from erpnext.tests.permission_test_utils import as_user, make_fenced_user
from erpnext.tests.utils import ERPNextTestSuite


class TestBatch(ERPNextTestSuite):
	def test_item_has_batch_enabled(self):
		self.assertRaises(
			ValidationError,
			frappe.get_doc({"doctype": "Batch", "name": "_test Batch", "item": "_Test Item"}).save,
		)

	@classmethod
	def make_batch_item(cls, item_name=None):
		from erpnext.stock.doctype.item.test_item import make_item

		if not frappe.db.exists("Item", item_name):
			return make_item(item_name, dict(has_batch_no=1, create_new_batch=1, is_stock_item=1))

		return frappe.get_doc("Item", item_name)

	def test_purchase_receipt(self, batch_qty=100):
		"""Test automated batch creation from Purchase Receipt"""
		self.make_batch_item("ITEM-BATCH-1")

		receipt = frappe.get_doc(
			doctype="Purchase Receipt",
			supplier="_Test Supplier",
			company="_Test Company",
			items=[dict(item_code="ITEM-BATCH-1", qty=batch_qty, rate=10, warehouse="Stores - _TC")],
		).insert()
		receipt.submit()

		receipt.load_from_db()
		self.assertTrue(receipt.items[0].serial_and_batch_bundle)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		self.assertEqual(get_batch_qty(batch_no, receipt.items[0].warehouse), batch_qty)

		return receipt

	def test_batch_stock_levels(self, batch_qty=100):
		"""Test automated batch creation from Purchase Receipt"""
		self.make_batch_item("ITEM-BATCH-1")

		receipt = frappe.get_doc(
			doctype="Purchase Receipt",
			supplier="_Test Supplier",
			company="_Test Company",
			items=[dict(item_code="ITEM-BATCH-1", qty=10, rate=10, warehouse="Stores - _TC")],
		).insert()
		receipt.submit()

		receipt.load_from_db()
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		bundle_id = (
			SerialBatchCreation(
				{
					"item_code": "ITEM-BATCH-1",
					"warehouse": "_Test Warehouse - _TC",
					"actual_qty": 20,
					"voucher_type": "Purchase Receipt",
					"batches": frappe._dict({batch_no: 20}),
					"type_of_transaction": "Inward",
					"company": receipt.company,
					"do_not_submit": 1,
				}
			)
			.make_serial_and_batch_bundle()
			.name
		)

		receipt2 = frappe.get_doc(
			doctype="Purchase Receipt",
			supplier="_Test Supplier",
			company="_Test Company",
			items=[
				dict(
					item_code="ITEM-BATCH-1",
					qty=20,
					rate=10,
					warehouse="_Test Warehouse - _TC",
					serial_and_batch_bundle=bundle_id,
				)
			],
		).insert()
		receipt2.submit()

		receipt.load_from_db()
		receipt2.load_from_db()

		self.assertTrue(receipt.items[0].serial_and_batch_bundle)
		self.assertTrue(receipt2.items[0].serial_and_batch_bundle)

		batchwise_qty = frappe._dict({})
		for r in [receipt, receipt2]:
			batch_no = get_batch_from_bundle(r.items[0].serial_and_batch_bundle)
			key = (batch_no, r.items[0].warehouse)
			batchwise_qty[key] = r.items[0].qty

		batches = get_batch_qty(batch_no)
		for d in batches:
			self.assertEqual(d.qty, batchwise_qty[(d.batch_no, d.warehouse)])

	def test_batch_qty_on_pos_creation(self):
		from erpnext.accounts.doctype.pos_closing_entry.test_pos_closing_entry import (
			init_user_and_profile,
		)
		from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
		from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_batch_item_with_batch,
		)
		from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos

		invoice_type = frappe.db.get_single_value("POS Settings", "invoice_type")
		session_user = frappe.session.user

		try:
			# Set invoice type to POS Invoice
			frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")

			# Create batch item
			create_batch_item_with_batch("_Test BATCH ITEM", "TestBatch-RS 02")

			# Create stock entry
			se = make_stock_entry(
				target="_Test Warehouse - _TC",
				item_code="_Test BATCH ITEM",
				qty=30,
				basic_rate=100,
			)

			se.reload()

			batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

			# Create opening entry
			session_user = frappe.session.user
			test_user, pos_profile = init_user_and_profile()
			create_opening_entry(pos_profile, test_user.name)

			# POS Invoice 1, for the batch without bundle
			pos_inv1 = create_pos_invoice(item="_Test BATCH ITEM", rate=300, qty=15, do_not_save=1)
			pos_inv1.append(
				"payments",
				{"mode_of_payment": "Cash", "amount": 4500},
			)
			pos_inv1.items[0].batch_no = batch_no
			pos_inv1.save()
			pos_inv1.submit()
			pos_inv1.reload()

			# Get auto batch nos after pos invoice
			batches = get_auto_batch_nos(
				frappe._dict(
					{
						"item_code": "_Test BATCH ITEM",
						"warehouse": "_Test Warehouse - _TC",
						"for_stock_levels": True,
						"ignore_reserved_stock": True,
					}
				)
			)

			# Check batch qty after pos invoice
			row = _find_batch_row(batches, batch_no, "_Test Warehouse - _TC")
			self.assertIsNotNone(row)
			self.assertEqual(row.qty, 30)

		finally:
			# Set invoice type to Sales Invoice
			frappe.db.set_single_value("POS Settings", "invoice_type", invoice_type)
			# Set user to session user
			frappe.set_user(session_user)

	def test_pos_reserved_batch_qty_of_other_warehouse_is_ignored(self):
		from erpnext.accounts.doctype.pos_closing_entry.test_pos_closing_entry import (
			init_user_and_profile,
		)
		from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
		from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_batch_item_with_batch,
		)

		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")
		item_code = "_Test POS Batch Warehouse Item"
		batch_no = create_batch_item_with_batch(item_code, "TestBatch-POS-WH 01")
		for warehouse, qty in (("_Test Warehouse 1 - _TC", 3), ("_Test Warehouse - _TC", 7)):
			make_stock_entry(
				target=warehouse,
				item_code=item_code,
				qty=qty,
				basic_rate=100,
				batch_no=batch_no,
				use_serial_batch_fields=1,
			)

		session_user = frappe.session.user
		test_user, pos_profile = init_user_and_profile()
		create_opening_entry(pos_profile, test_user.name)
		pos_inv = create_pos_invoice(
			item=item_code, rate=300, qty=2, warehouse="_Test Warehouse - _TC", do_not_save=1
		)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "amount": 600})
		pos_inv.items[0].use_serial_batch_fields = 1
		pos_inv.items[0].batch_no = batch_no
		pos_inv.submit()
		frappe.set_user(session_user)

		batches = get_batch_qty(
			item_code=item_code, warehouse="_Test Warehouse 1 - _TC", consider_negative_batches=1
		)
		self.assertEqual(
			[(d.batch_no, d.warehouse, d.qty) for d in batches], [(batch_no, "_Test Warehouse 1 - _TC", 3)]
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_pos_reserved_bundle_qty_of_other_batch_is_ignored(self):
		from erpnext.accounts.doctype.pos_closing_entry.test_pos_closing_entry import (
			init_user_and_profile,
		)
		from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
		from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_batch_item_with_batch,
		)

		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")
		item_code = "_Test POS Batch Bundle Item"
		batch_1 = create_batch_item_with_batch(item_code, "TestBatch-POS-SABB 01")
		batch_2 = create_batch_item_with_batch(item_code, "TestBatch-POS-SABB 02")
		for batch_no in (batch_1, batch_2):
			make_stock_entry(
				target="_Test Warehouse - _TC",
				item_code=item_code,
				qty=5,
				basic_rate=100,
				batch_no=batch_no,
				use_serial_batch_fields=1,
			)

		session_user = frappe.session.user
		test_user, pos_profile = init_user_and_profile()
		create_opening_entry(pos_profile, test_user.name)
		pos_inv = create_pos_invoice(item=item_code, rate=300, qty=2, do_not_save=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "amount": 600})
		pos_inv.items[0].batch_no = batch_2
		pos_inv.submit()
		frappe.set_user(session_user)

		batches = get_batch_qty(batch_no=batch_1, item_code=item_code, consider_negative_batches=1)
		self.assertEqual([(d.batch_no, d.qty) for d in batches], [(batch_1, 5)])

	def test_expired_batch_of_serial_item_can_be_transferred(self):
		item_code = make_item(
			"_Test Expired Serial Batch Item",
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-EXP-SB-.#####",
				"has_serial_no": 1,
				"serial_no_series": "TEST-EXP-SN-.#####",
			},
		).name
		receipt = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", batch_no, "expiry_date", add_to_date(getdate(), days=-1))

		transfer = make_stock_entry(
			item_code=item_code,
			batch_no=batch_no,
			qty=2,
			from_warehouse="_Test Warehouse - _TC",
			to_warehouse="_Test Warehouse 1 - _TC",
		)
		self.assertEqual(
			get_serial_nos_from_bundle(transfer.items[0].serial_and_batch_bundle),
			get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle),
		)

	def test_stock_entry_incoming(self):
		"""Test batch creation via Stock Entry (Work Order)"""

		self.make_batch_item("ITEM-BATCH-1")

		stock_entry = frappe.get_doc(
			doctype="Stock Entry",
			purpose="Material Receipt",
			company="_Test Company",
			items=[
				dict(
					item_code="ITEM-BATCH-1",
					qty=90,
					t_warehouse="_Test Warehouse - _TC",
					cost_center="Main - _TC",
					rate=10,
				)
			],
		)

		stock_entry.set_stock_entry_type()
		stock_entry.insert()
		stock_entry.submit()

		stock_entry.load_from_db()

		bundle = stock_entry.items[0].serial_and_batch_bundle
		self.assertTrue(bundle)
		self.assertEqual(get_batch_qty(get_batch_from_bundle(bundle), stock_entry.items[0].t_warehouse), 90)

	def test_delivery_note(self):
		"""Test automatic batch selection for outgoing items"""
		batch_qty = 15
		receipt = self.test_purchase_receipt(batch_qty)
		item_code = "ITEM-BATCH-1"

		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		bundle_id = (
			SerialBatchCreation(
				{
					"item_code": item_code,
					"warehouse": receipt.items[0].warehouse,
					"actual_qty": batch_qty,
					"voucher_type": "Stock Entry",
					"batches": frappe._dict({batch_no: batch_qty}),
					"type_of_transaction": "Outward",
					"company": receipt.company,
					"do_not_submit": 1,
				}
			)
			.make_serial_and_batch_bundle()
			.name
		)

		delivery_note = frappe.get_doc(
			doctype="Delivery Note",
			customer="_Test Customer",
			company=receipt.company,
			items=[
				dict(
					item_code=item_code,
					qty=batch_qty,
					rate=10,
					warehouse=receipt.items[0].warehouse,
					serial_and_batch_bundle=bundle_id,
				)
			],
		).insert()
		delivery_note.submit()

		receipt.load_from_db()
		delivery_note.load_from_db()

		# shipped from FEFO batch
		self.assertEqual(
			get_batch_from_bundle(delivery_note.items[0].serial_and_batch_bundle),
			batch_no,
		)

	def make_delivery_note_with_bundle(self, receipt, batch_no, qty):
		bundle_id = (
			SerialBatchCreation(
				{
					"item_code": receipt.items[0].item_code,
					"warehouse": receipt.items[0].warehouse,
					"actual_qty": qty,
					"voucher_type": "Delivery Note",
					"batches": frappe._dict({batch_no: qty}),
					"type_of_transaction": "Outward",
					"company": receipt.company,
					"do_not_submit": 1,
				}
			)
			.make_serial_and_batch_bundle()
			.name
		)

		return frappe.get_doc(
			doctype="Delivery Note",
			customer="_Test Customer",
			company=receipt.company,
			items=[
				dict(
					item_code=receipt.items[0].item_code,
					qty=qty,
					rate=10,
					warehouse=receipt.items[0].warehouse,
					serial_and_batch_bundle=bundle_id,
				)
			],
		)

	def test_expired_batch_in_bundle_cannot_be_delivered(self):
		from erpnext.exceptions import BatchExpiredError

		receipt = self.test_purchase_receipt(10)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", batch_no, "expiry_date", add_to_date(getdate(), days=-5))

		delivery_note = self.make_delivery_note_with_bundle(receipt, batch_no, 2)
		self.assertRaises(BatchExpiredError, delivery_note.insert)

	def test_disabled_batch_cannot_be_delivered(self):
		receipt = self.test_purchase_receipt(10)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", batch_no, "disabled", 1)

		delivery_note = self.make_delivery_note_with_bundle(receipt, batch_no, 2)
		self.assertRaises(frappe.ValidationError, delivery_note.insert)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_invoice_of_delivery_note_with_batch_expired_after_delivery_is_submitted(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_invoice

		receipt = self.test_purchase_receipt(10)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		delivery_note = frappe.get_doc(
			doctype="Delivery Note",
			customer="_Test Customer",
			company=receipt.company,
			items=[
				dict(
					item_code=receipt.items[0].item_code,
					qty=3,
					rate=10,
					warehouse=receipt.items[0].warehouse,
					batch_no=batch_no,
					use_serial_batch_fields=1,
				)
			],
		).insert()
		delivery_note.submit()
		frappe.db.set_value("Batch", batch_no, "expiry_date", add_to_date(getdate(), days=-1))

		sales_invoice = make_sales_invoice(delivery_note.name)
		sales_invoice.insert()
		sales_invoice.submit()
		self.assertEqual(sales_invoice.items[0].batch_no, batch_no)

	def test_backdated_delivery_picks_a_batch_that_expired_after_its_posting_date(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BEXPD-.#####"}
		).name
		receipt = make_stock_entry(
			item_code=item,
			target="_Test Warehouse - _TC",
			qty=5,
			basic_rate=10,
			posting_date=add_to_date(getdate(), days=-10),
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", batch_no, "expiry_date", add_to_date(getdate(), days=-2))

		delivery_note = create_delivery_note(
			item_code=item, qty=2, posting_date=add_to_date(getdate(), days=-5)
		)
		self.assertEqual(get_batch_from_bundle(delivery_note.items[0].serial_and_batch_bundle), batch_no)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_backdated_delivery_picks_serials_of_a_batch_that_expired_after_its_posting_date(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BEXPS-.#####",
				"has_serial_no": 1,
				"serial_no_series": "SEXPS-.#####",
			}
		).name
		receipt = make_stock_entry(
			item_code=item,
			target="_Test Warehouse - _TC",
			qty=5,
			basic_rate=10,
			posting_date=add_to_date(getdate(), days=-10),
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", batch_no, "expiry_date", add_to_date(getdate(), days=-2))

		delivery_note = create_delivery_note(
			item_code=item,
			qty=2,
			posting_date=add_to_date(getdate(), days=-5),
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)
		self.assertEqual(len(get_serial_nos_from_bundle(delivery_note.items[0].serial_and_batch_bundle)), 2)

	def test_auto_picked_serials_skip_a_batch_expired_before_the_posting_date(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BEXPA-.#####",
				"has_serial_no": 1,
				"serial_no_series": "SEXPA-.#####",
			}
		).name
		batches = []
		# the second batch has no expiry date, which must not count as expired
		for expiry in (-7, None):
			receipt = make_stock_entry(
				item_code=item,
				target="_Test Warehouse - _TC",
				qty=2,
				basic_rate=10,
				posting_date=add_to_date(getdate(), days=-10),
			)
			batches.append(get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle))
			if expiry:
				frappe.db.set_value("Batch", batches[-1], "expiry_date", add_to_date(getdate(), days=expiry))

		delivery_note = create_delivery_note(
			item_code=item, qty=2, posting_date=add_to_date(getdate(), days=-5)
		)
		self.assertEqual(get_batch_from_bundle(delivery_note.items[0].serial_and_batch_bundle), batches[1])

		# only the auto pick leaves them out: a stock reconciliation or the selector still lists them
		serials = get_available_serial_nos(
			frappe._dict(item_code=item, warehouse="_Test Warehouse - _TC", has_batch_no=1)
		)
		self.assertIn(batches[0], [row.batch_no for row in serials])

	def test_backdated_delivery_skips_a_batch_used_up_after_its_posting_date(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		for expiry in (None, -2):
			with self.subTest(expiry=expiry):
				item = make_item(
					properties={
						"has_batch_no": 1,
						"create_new_batch": 1,
						"batch_number_series": "BUSED-.#####",
					}
				).name
				batches = []
				for _ in range(2):
					receipt = make_stock_entry(
						item_code=item,
						target="_Test Warehouse - _TC",
						qty=5,
						basic_rate=10,
						posting_date=add_to_date(getdate(), days=-10),
					)
					batches.append(get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle))
				if expiry:
					frappe.db.set_value(
						"Batch", batches[0], "expiry_date", add_to_date(getdate(), days=expiry)
					)

				make_stock_entry(
					item_code=item,
					source="_Test Warehouse - _TC",
					qty=5,
					batch_no=batches[0],
					purpose="Material Issue",
					posting_date=add_to_date(getdate(), days=-3),
				)
				delivery_note = create_delivery_note(
					item_code=item, qty=2, posting_date=add_to_date(getdate(), days=-5)
				)
				self.assertEqual(
					get_batch_from_bundle(delivery_note.items[0].serial_and_batch_bundle), batches[1]
				)

	def test_backdated_delivery_takes_only_what_is_left_in_a_batch_after_its_posting_date(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.serial_batch_bundle import get_batch_nos
		from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos

		item = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BLEFT-.#####"}
		).name
		batches = []
		for _ in range(2):
			receipt = make_stock_entry(
				item_code=item,
				target="_Test Warehouse - _TC",
				qty=5,
				basic_rate=10,
				posting_date=add_to_date(getdate(), days=-10),
			)
			batches.append(get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle))
		frappe.db.set_value("Batch", batches[0], "expiry_date", add_to_date(getdate(), days=-2))

		make_stock_entry(
			item_code=item,
			source="_Test Warehouse - _TC",
			qty=4,
			batch_no=batches[0],
			purpose="Material Issue",
			posting_date=add_to_date(getdate(), days=-3),
		)
		posting_date = add_to_date(getdate(), days=-5)
		auto_picked = get_auto_batch_nos(
			frappe._dict(
				item_code=item,
				warehouse="_Test Warehouse - _TC",
				posting_date=posting_date,
				posting_time=nowtime(),
			)
		)
		self.assertEqual({row.batch_no: row.qty for row in auto_picked}, {batches[0]: 1, batches[1]: 5})
		# stock levels are not capped by the later entries
		self.assertEqual(
			get_batch_qty(
				batches[0],
				"_Test Warehouse - _TC",
				posting_date=posting_date,
				posting_time=nowtime(),
				for_stock_levels=True,
			),
			5,
		)

		delivery_note = create_delivery_note(item_code=item, qty=2, posting_date=posting_date)
		picked = get_batch_nos(delivery_note.items[0].serial_and_batch_bundle)
		self.assertEqual(
			{batch_no: abs(row.qty) for batch_no, row in picked.items()}, {batches[0]: 1, batches[1]: 1}
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_resized_material_issue_keeps_serials_of_an_expired_batch(self):
		item = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BEXPR-.#####",
				"has_serial_no": 1,
				"serial_no_series": "SEXPR-.#####",
			}
		).name
		receipt = make_stock_entry(
			item_code=item,
			target="_Test Warehouse - _TC",
			qty=3,
			basic_rate=10,
			posting_date=add_to_date(getdate(), days=-10),
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", batch_no, "expiry_date", add_to_date(getdate(), days=-3))

		serial_no = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)[0]
		issue = make_stock_entry(
			item_code=item,
			source="_Test Warehouse - _TC",
			qty=1,
			purpose="Material Issue",
			serial_no=[serial_no],
			do_not_submit=True,
		)
		issue.items[0].qty = issue.items[0].transfer_qty = 2
		issue.submit()
		self.assertEqual(len(get_serial_nos_from_bundle(issue.items[0].serial_and_batch_bundle)), 2)

	def test_disabled_batch_cannot_be_issued(self):
		receipt = self.test_purchase_receipt(10)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", batch_no, "disabled", 1)

		self.assertRaises(
			frappe.ValidationError,
			make_stock_entry,
			item_code=receipt.items[0].item_code,
			source=receipt.items[0].warehouse,
			qty=2,
			batch_no=batch_no,
			purpose="Material Issue",
		)

	def test_expired_packed_item_batch_cannot_be_delivered(self):
		from erpnext.exceptions import BatchExpiredError
		from erpnext.stock.services.serial_batch_validation_service import SerialBatchValidationService

		receipt = self.test_purchase_receipt(10)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", batch_no, "expiry_date", add_to_date(getdate(), days=-5))

		delivery_note = self.make_delivery_note_with_bundle(receipt, batch_no, 2)
		delivery_note.posting_date = getdate()
		row = delivery_note.items[0]
		delivery_note.append(
			"packed_items",
			{
				"item_code": row.item_code,
				"warehouse": row.warehouse,
				"qty": 2,
				"serial_and_batch_bundle": row.serial_and_batch_bundle,
			},
		)
		row.serial_and_batch_bundle = None

		self.assertRaises(
			BatchExpiredError, SerialBatchValidationService(delivery_note).validate_outward_bundle_batches
		)

	def test_batch_stock_endpoints_need_batch_access(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.stock.doctype.batch.batch import get_batches_by_oldest, get_pos_reserved_batch_qty

		portal_user = create_user("test_batch_portal@example.com", "Customer")
		sales_user = create_user("test_batch_sales@example.com", "Sales User")
		kwargs = {"item_code": "ITEM-BATCH-1", "warehouse": "_Test Warehouse - _TC"}

		frappe.set_user(portal_user.name)
		try:
			self.assertRaises(frappe.PermissionError, get_batch_qty, **kwargs)
			self.assertRaises(frappe.PermissionError, get_batches_by_oldest, **kwargs)
			self.assertRaises(frappe.PermissionError, get_pos_reserved_batch_qty, kwargs)

			frappe.set_user(sales_user.name)
			get_batch_qty(**kwargs)
		finally:
			frappe.set_user("Administrator")

	def test_batch_qty_respects_warehouse_user_permissions(self):
		item = make_item(properties={"has_batch_no": 1, "create_new_batch": 1})
		batch = frappe.get_doc(doctype="Batch", item=item.name).insert()
		make_stock_entry(item_code=item.name, batch_no=batch.name, qty=3, target="Stores - _TC", rate=100)
		make_stock_entry(
			item_code=item.name, batch_no=batch.name, qty=7, target="Finished Goods - _TC", rate=100
		)
		user = make_fenced_user(
			f"batch-warehouse-{frappe.generate_hash(length=8)}@example.com",
			["Stock User"],
			[("Warehouse", "Stores - _TC")],
		)

		with as_user(user):
			with self.assertRaises(frappe.PermissionError):
				get_batch_qty(batch_no=batch.name, warehouse="Finished Goods - _TC")
			self.assertEqual(get_batch_qty(batch_no=batch.name, warehouse="Stores - _TC"), 3)
			self.assertEqual(
				[(row.batch_no, row.warehouse, row.qty) for row in get_batch_qty(item_code=item.name)],
				[(batch.name, "Stores - _TC", 3)],
			)
			batch.recalculate_batch_qty()
			self.assertEqual(batch.reload().batch_qty, 10)

	def test_batch_negative_stock_error(self):
		"""Test automatic batch selection for outgoing items"""
		receipt = self.test_purchase_receipt(100)

		receipt.load_from_db()
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		sn_doc = SerialBatchCreation(
			{
				"item_code": "ITEM-BATCH-1",
				"warehouse": receipt.items[0].warehouse,
				"voucher_type": "Delivery Note",
				"qty": 5000,
				"avg_rate": 10,
				"batches": frappe._dict({batch_no: 5000}),
				"type_of_transaction": "Outward",
				"company": receipt.company,
			}
		)

		self.assertRaises(BatchNegativeStockError, sn_doc.make_serial_and_batch_bundle)

	def test_stock_entry_outgoing(self):
		"""Test automatic batch selection for outgoing stock entry"""

		batch_qty = 16
		receipt = self.test_purchase_receipt(batch_qty)
		item_code = "ITEM-BATCH-1"

		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		bundle_id = (
			SerialBatchCreation(
				{
					"item_code": item_code,
					"warehouse": receipt.items[0].warehouse,
					"actual_qty": batch_qty,
					"voucher_type": "Stock Entry",
					"batches": frappe._dict({batch_no: batch_qty}),
					"type_of_transaction": "Outward",
					"company": receipt.company,
					"do_not_submit": 1,
				}
			)
			.make_serial_and_batch_bundle()
			.name
		)

		stock_entry = frappe.get_doc(
			doctype="Stock Entry",
			purpose="Material Issue",
			company=receipt.company,
			items=[
				dict(
					item_code=item_code,
					qty=batch_qty,
					s_warehouse=receipt.items[0].warehouse,
					serial_and_batch_bundle=bundle_id,
				)
			],
		)

		stock_entry.set_stock_entry_type()
		stock_entry.insert()
		stock_entry.submit()
		stock_entry.load_from_db()

		self.assertEqual(
			get_batch_from_bundle(stock_entry.items[0].serial_and_batch_bundle),
			get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle),
		)

	def test_batch_split(self):
		"""Test batch splitting"""
		receipt = self.test_purchase_receipt()
		from erpnext.stock.doctype.batch.batch import split_batch

		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		new_batch = split_batch(batch_no, "ITEM-BATCH-1", receipt.items[0].warehouse, 22)

		self.assertEqual(get_batch_qty(batch_no, receipt.items[0].warehouse), 78)
		self.assertEqual(get_batch_qty(new_batch, receipt.items[0].warehouse), 22)

	def test_split_batch_keeps_source_dates_and_parent(self):
		from erpnext.stock.doctype.batch.batch import split_batch

		receipt = self.test_purchase_receipt()
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		frappe.db.set_value(
			"Batch",
			batch_no,
			{
				"manufacturing_date": add_to_date(getdate(), days=-60),
				"expiry_date": add_to_date(getdate(), days=5),
			},
		)

		new_batch = split_batch(batch_no, "ITEM-BATCH-1", receipt.items[0].warehouse, 4)

		fields = ["manufacturing_date", "expiry_date"]
		self.assertEqual(
			frappe.db.get_value("Batch", new_batch, fields), frappe.db.get_value("Batch", batch_no, fields)
		)
		self.assertEqual(frappe.db.get_value("Batch", new_batch, "parent_batch"), batch_no)

	def make_serial_and_batch_stock(self, qty):
		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TSBS-.#####",
				"has_serial_no": 1,
				"serial_no_series": "TSSS-.#####",
			}
		).name
		se = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=qty, basic_rate=100)
		return item_code, se.items[0].serial_and_batch_bundle

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_existing_serial_no": 0})
	def test_split_batch_moves_the_serial_nos_of_a_serial_and_batch_item(self):
		from erpnext.stock.doctype.batch.batch import split_batch

		warehouse = "_Test Warehouse - _TC"
		item_code, bundle = self.make_serial_and_batch_stock(qty=4)
		batch_no = get_batch_from_bundle(bundle)

		new_batch = split_batch(batch_no, item_code, warehouse, 2)

		serial_nos = frappe.get_all(
			"Serial No", filters={"item_code": item_code}, fields=["batch_no", "warehouse", "status"]
		)
		self.assertEqual(len(serial_nos), 4)
		self.assertTrue(all(row.warehouse == warehouse and row.status == "Active" for row in serial_nos))
		self.assertEqual(sorted(row.batch_no for row in serial_nos), sorted([batch_no] * 2 + [new_batch] * 2))
		self.assertEqual(get_batch_qty(new_batch, warehouse), 2)

		# the moved serial nos can be split again
		third_batch = split_batch(new_batch, item_code, warehouse, 1)
		self.assertEqual(get_batch_qty(new_batch, warehouse), 1)
		self.assertEqual(get_batch_qty(third_batch, warehouse), 1)
		self.assertEqual(
			frappe.db.count(
				"Serial No", {"item_code": item_code, "warehouse": warehouse, "status": "Active"}
			),
			4,
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_existing_serial_no": 0})
	def test_split_batch_of_returned_serial_nos(self):
		from erpnext.stock.doctype.batch.batch import split_batch
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		warehouse = "_Test Warehouse - _TC"
		item_code, bundle = self.make_serial_and_batch_stock(qty=2)
		batch_no = get_batch_from_bundle(bundle)
		delivery_note = create_delivery_note(
			item_code=item_code,
			qty=2,
			rate=200,
			warehouse=warehouse,
			serial_no=get_serial_nos_from_bundle(bundle),
			batch_no=batch_no,
		)
		make_sales_return(delivery_note.name).submit()

		new_batch = split_batch(batch_no, item_code, warehouse, 1)

		self.assertEqual(get_batch_qty(new_batch, warehouse), 1)
		self.assertEqual(frappe.db.get_value("Serial No", {"batch_no": new_batch}, "status"), "Active")

	def test_get_batch_qty(self):
		"""Test getting batch quantities by batch_numbers, item_code or warehouse"""
		self.make_batch_item("ITEM-BATCH-2")
		self.make_new_batch_and_entry("ITEM-BATCH-2", "batch a", "_Test Warehouse - _TC")
		self.make_new_batch_and_entry("ITEM-BATCH-2", "batch b", "_Test Warehouse - _TC")

		batch_a = frappe.db.get_value("Batch", {"item": "ITEM-BATCH-2", "batch_id": "batch a"}, "name")
		batch_b = frappe.db.get_value("Batch", {"item": "ITEM-BATCH-2", "batch_id": "batch b"}, "name")
		self.assertCountEqual(
			get_batch_qty(item_code="ITEM-BATCH-2", warehouse="_Test Warehouse - _TC"),
			[
				{
					"batch_no": batch_a,
					"qty": 90.0,
					"warehouse": "_Test Warehouse - _TC",
					"expiry_date": None,
				},
				{
					"batch_no": batch_b,
					"qty": 90.0,
					"warehouse": "_Test Warehouse - _TC",
					"expiry_date": None,
				},
			],
		)

		self.assertEqual(get_batch_qty(batch_a, "_Test Warehouse - _TC"), 90)

	def test_get_batch_no_search_returns_batches(self):
		"""The batch-number picker must run on every engine.

		Both query builders group by Stock Ledger Entry / Serial-and-Batch-Entry
		columns while selecting un-aggregated Batch-master columns; PostgreSQL only
		accepts that when the Batch primary key is in the GROUP BY, so the picker
		errors there without it.
		"""
		from erpnext.controllers.queries import (
			get_batch_no,
			get_batches_from_serial_and_batch_bundle,
			get_batches_from_stock_ledger_entries,
		)

		self.make_batch_item("ITEM-BATCH-PICKER")
		self.make_new_batch_and_entry("ITEM-BATCH-PICKER", "batch picker a", "_Test Warehouse - _TC")
		self.make_new_batch_and_entry("ITEM-BATCH-PICKER", "batch picker b", "_Test Warehouse - _TC")

		searchfields = frappe.get_meta("Batch").get_search_fields()
		filters = {"item_code": "ITEM-BATCH-PICKER", "warehouse": "_Test Warehouse - _TC"}

		# Exercise both query builders directly so each GROUP BY is covered regardless
		# of which path holds the data: PostgreSQL validates the GROUP BY even when no
		# rows match, so a missing Batch primary key raises GroupingError here.
		get_batches_from_stock_ledger_entries(searchfields, "", filters)
		get_batches_from_serial_and_batch_bundle(searchfields, "", filters)

		result = get_batch_no(
			doctype="Batch",
			txt="",
			searchfield="name",
			start=0,
			page_len=20,
			filters=filters,
		)
		returned = {row[0] for row in result}
		expected = frappe.get_all("Batch", filters={"item": "ITEM-BATCH-PICKER"}, pluck="name")
		self.assertEqual(returned, set(expected))

		# These batches have no manufacturing/expiry date. MariaDB CONCAT('MFG-', NULL)
		# is NULL, but Postgres CONCAT drops the NULL and would surface a bare "MFG-"/
		# "EXP-"; the null-guarded select must keep both engines free of that artifact.
		flat = [value for row in result for value in row]
		self.assertNotIn("MFG-", flat)
		self.assertNotIn("EXP-", flat)

	def test_ignore_reserved_qty(self):
		from erpnext.selling.doctype.sales_order.mapper import create_pick_list
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		batch_item_name = "Reserve Batch Item"
		batch_id = "Reserve Batch 1"
		# Create Batch Item
		self.make_batch_item(batch_item_name)
		# Create Batch and Material Receipt Entry with qty 90
		self.make_new_batch_and_entry(batch_item_name, batch_id, "_Test Warehouse - _TC")

		# Enable Stock Reservation
		frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 1)

		# Create Sales Order with qty 50
		sales_order = make_sales_order(
			item_code=batch_item_name, warehouse="_Test Warehouse - _TC", qty=50, rate=20
		)

		# Create Pick List for the Sales Order
		pl = create_pick_list(sales_order.name)
		pl.submit()
		# Create Stock Reservation Entries
		pl.create_stock_reservation_entries(notify=False)

		batch = frappe.get_doc("Batch", {"item": batch_item_name, "batch_id": batch_id})
		# Recalculate Batch Qty
		batch.recalculate_batch_qty()
		batch.reload()
		# Case: Ignore Reserved Qty
		self.assertEqual(batch.batch_qty, 90)

	def test_total_batch_qty(self):
		self.make_batch_item("ITEM-BATCH-3")
		existing_batch_qty = flt(
			frappe.db.get_value("Batch", {"item": "ITEM-BATCH-3", "batch_id": "B100"}, "batch_qty")
		)
		stock_entry = self.make_new_batch_and_entry("ITEM-BATCH-3", "B100", "_Test Warehouse - _TC")

		current_batch_qty = flt(
			frappe.db.get_value("Batch", {"item": "ITEM-BATCH-3", "batch_id": "B100"}, "batch_qty")
		)
		self.assertEqual(current_batch_qty, existing_batch_qty + 90)

		stock_entry.cancel()
		current_batch_qty = flt(
			frappe.db.get_value("Batch", {"item": "ITEM-BATCH-3", "batch_id": "B100"}, "batch_qty")
		)
		self.assertEqual(current_batch_qty, existing_batch_qty)

	@classmethod
	def make_new_batch_and_entry(cls, item_name, batch_name, warehouse):
		"""Make a new stock entry for given target warehouse and batch name of item"""

		batch_id = frappe.db.get_value("Batch", {"item": item_name, "batch_id": batch_name}, "name")
		if not batch_id:
			batch = frappe.get_doc(doctype="Batch", item=item_name, batch_id=batch_name).insert(
				ignore_permissions=True
			)
			batch_id = batch.name

		sn_doc = SerialBatchCreation(
			{
				"item_code": item_name,
				"warehouse": warehouse,
				"voucher_type": "Stock Entry",
				"qty": 90,
				"avg_rate": 10,
				"batches": frappe._dict({batch_id: 90}),
				"type_of_transaction": "Inward",
				"company": "_Test Company",
				"do_not_submit": 1,
			}
		).make_serial_and_batch_bundle()

		stock_entry = frappe.get_doc(
			doctype="Stock Entry",
			purpose="Material Receipt",
			company="_Test Company",
			items=[
				dict(
					item_code=item_name,
					qty=90,
					serial_and_batch_bundle=sn_doc.name,
					t_warehouse=warehouse,
					cost_center="Main - _TC",
					rate=10,
					allow_zero_valuation_rate=1,
				)
			],
		)

		stock_entry.set_stock_entry_type()
		stock_entry.insert()
		stock_entry.submit()

		return stock_entry

	def test_batch_name_with_naming_series(self):
		stock_settings = frappe.get_single("Stock Settings")
		use_naming_series = cint(stock_settings.use_naming_series)

		if not use_naming_series:
			frappe.set_value("Stock Settings", "Stock Settings", "use_naming_series", 1)

		batch = self.make_new_batch("_Test Stock Item For Batch Test1")
		batch_name = batch.batch_id

		self.assertTrue(batch_name.startswith("BATCH-"))

		batch.delete()
		batch = self.make_new_batch("_Test Stock Item For Batch Test2")

		self.assertEqual(batch_name, batch.batch_id)

		# reset Stock Settings
		if not use_naming_series:
			frappe.set_value("Stock Settings", "Stock Settings", "use_naming_series", 0)

	def test_naming_series_prefix_is_not_rendered_as_jinja(self):
		from frappe.model.naming import InvalidNamingSeriesError

		stock_settings = frappe.get_single("Stock Settings")
		use_naming_series = cint(stock_settings.use_naming_series)
		original_prefix = stock_settings.naming_series_prefix

		frappe.set_value("Stock Settings", "Stock Settings", "use_naming_series", 1)
		frappe.set_value("Stock Settings", "Stock Settings", "naming_series_prefix", "{{ 7*7 }}")

		try:
			self.assertRaises(
				InvalidNamingSeriesError, self.make_new_batch, "_Test Stock Item For Batch SSTI"
			)
		finally:
			frappe.set_value("Stock Settings", "Stock Settings", "naming_series_prefix", original_prefix)
			frappe.set_value("Stock Settings", "Stock Settings", "use_naming_series", use_naming_series)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"use_naming_series": 1, "naming_series_prefix": "batch-.{item}.-"}
	)
	def test_naming_series_prefix_with_fieldname(self):
		batch = self.make_new_batch("_Test Stock Item For Batch Fieldname")
		self.assertTrue(batch.batch_id.startswith("BATCH-_Test Stock Item For Batch Fieldname-"))

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"use_naming_series": 1, "naming_series_prefix": "batch-.{item}.-"}
	)
	def test_naming_series_prefix_with_fieldname_reverts_on_delete(self):
		batch = self.make_new_batch("_Test Stock Item For Batch Fieldname Revert")
		batch.delete()

		new_batch = self.make_new_batch("_Test Stock Item For Batch Fieldname Revert")
		self.assertEqual(new_batch.batch_id, batch.batch_id)

	def make_new_batch(self, item_name=None, batch_id=None, do_not_insert=0):
		batch = frappe.new_doc("Batch")
		item = self.make_batch_item(item_name)
		batch.item = item.name

		if batch_id:
			batch.batch_id = batch_id

		if not do_not_insert:
			batch.insert()

		return batch

	def test_batch_wise_item_price(self):
		if not frappe.db.get_value("Item", "_Test Batch Price Item"):
			frappe.get_doc(
				{
					"doctype": "Item",
					"is_stock_item": 1,
					"item_code": "_Test Batch Price Item",
					"item_group": "Products",
					"has_batch_no": 1,
					"create_new_batch": 1,
				}
			).insert(ignore_permissions=True)

		batch1 = create_batch("_Test Batch Price Item", 200, 1)
		batch2 = create_batch("_Test Batch Price Item", 300, 1)
		batch3 = create_batch("_Test Batch Price Item", 400, 0)

		company = "_Test Company with perpetual inventory"
		currency = frappe.get_cached_value("Company", company, "default_currency")

		ctx = frappe._dict(
			{
				"item_code": "_Test Batch Price Item",
				"company": company,
				"price_list": "_Test Price List",
				"currency": currency,
				"doctype": "Sales Invoice",
				"conversion_rate": 1,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"customer": "_Test Customer",
				"name": None,
				"qty": 1,
			}
		)

		# test price for batch1
		ctx.update({"batch_no": batch1})
		details = get_item_details(ctx)
		self.assertEqual(details.get("price_list_rate"), 200)

		# test price for batch2
		ctx.update({"batch_no": batch2})
		details = get_item_details(ctx)
		self.assertEqual(details.get("price_list_rate"), 300)

		# test price for batch3
		ctx.update({"batch_no": batch3})
		details = get_item_details(ctx)
		self.assertEqual(details.get("price_list_rate"), 400)

	def test_basic_batch_wise_valuation(self, batch_qty=100):
		item_code = "_TestBatchWiseVal"
		warehouse = "_Test Warehouse - _TC"
		self.make_batch_item(item_code)

		rates = [42, 420]

		batches = {}
		for rate in rates:
			se = make_stock_entry(item_code=item_code, qty=10, rate=rate, target=warehouse)
			batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
			batches[batch_no] = rate

		LOW, HIGH = list(batches.keys())

		# consume things out of order
		consumption_plan = [
			(HIGH, 1),
			(LOW, 2),
			(HIGH, 2),
			(HIGH, 4),
			(LOW, 6),
		]

		stock_value = sum(rates) * 10
		qty_after_transaction = 20
		for batch, qty in consumption_plan:
			# consume out of order
			se = make_stock_entry(item_code=item_code, source=warehouse, qty=qty, batch_no=batch)

			sle = frappe.get_last_doc("Stock Ledger Entry", {"is_cancelled": 0, "voucher_no": se.name})

			stock_value_difference = (
				sle.actual_qty * batches[get_batch_from_bundle(sle.serial_and_batch_bundle)]
			)
			self.assertAlmostEqual(sle.stock_value_difference, stock_value_difference)

			stock_value += stock_value_difference
			self.assertAlmostEqual(sle.stock_value, stock_value)

			qty_after_transaction += sle.actual_qty
			self.assertAlmostEqual(sle.qty_after_transaction, qty_after_transaction)
			self.assertAlmostEqual(sle.valuation_rate, stock_value / qty_after_transaction)

			self.assertEqual(json.loads(sle.stock_queue), [])  # queues don't apply on batched items

	def test_update_batch_properties(self):
		item_code = "_TestBatchWiseVal"
		self.make_batch_item(item_code)

		se = make_stock_entry(item_code=item_code, qty=100, rate=10, target="_Test Warehouse - _TC")
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		batch = frappe.get_doc("Batch", batch_no)

		expiry_date = add_to_date(batch.manufacturing_date, days=30)

		batch.expiry_date = expiry_date
		batch.save()

		batch.reload()

		self.assertEqual(getdate(batch.expiry_date), getdate(expiry_date))

	def test_auto_created_batch_reads_item_values_from_cache(self):
		item_code = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BCACHE-.###"}
		).name
		make_batch(frappe._dict(item=item_code))

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			batch_no = make_batch(frappe._dict(item=item_code))

		item_queries = [call for call in queries.call_args_list if "`tabItem`" in str(call.args[0])]
		self.assertEqual(item_queries, [])
		self.assertEqual(frappe.db.get_value("Batch", batch_no, "item"), item_code)

	def test_auto_created_batch_expiry_counts_from_receipt_date(self):
		item_code = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"has_expiry_date": 1,
				"shelf_life_in_days": 10,
				"batch_number_series": "BEXPRD-.###",
			}
		).name
		posting_date = add_to_date(getdate(), days=-30)

		receipt = make_purchase_receipt(item_code=item_code, qty=5, posting_date=posting_date)

		batch = frappe.db.get_value(
			"Batch",
			get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle),
			["manufacturing_date", "expiry_date"],
			as_dict=True,
		)
		self.assertEqual(batch.manufacturing_date, posting_date)
		self.assertEqual(batch.expiry_date, add_to_date(posting_date, days=10))

	def test_batch_with_only_expiry_date_cannot_expire_before_manufacturing(self):
		item_code = make_item(properties={"has_batch_no": 1, "has_expiry_date": 1}).name
		batch = frappe.get_doc(
			{
				"doctype": "Batch",
				"batch_id": frappe.generate_hash(length=10),
				"item": item_code,
				"expiry_date": add_to_date(getdate(), days=-10),
			}
		)

		self.assertRaises(frappe.exceptions.InvalidDates, batch.insert)

	def test_autocreation_of_batches(self):
		"""
		Test if auto created Serial No excludes existing serial numbers
		"""
		item_code = make_item(
			properties={
				"has_batch_no": 1,
				"batch_number_series": "BATCHEXISTING.###",
				"create_new_batch": 1,
			}
		).name

		manually_created_batch = self.make_new_batch(item_code, batch_id="BATCHEXISTING001").name

		pr_1 = make_purchase_receipt(item_code=item_code, qty=1, batch_no=manually_created_batch)
		pr_2 = make_purchase_receipt(item_code=item_code, qty=1)

		pr_1.load_from_db()
		pr_2.load_from_db()

		self.assertNotEqual(
			get_batch_from_bundle(pr_1.items[0].serial_and_batch_bundle),
			get_batch_from_bundle(pr_2.items[0].serial_and_batch_bundle),
		)

		self.assertEqual(
			"BATCHEXISTING002",
			frappe.db.get_value(
				"Batch", get_batch_from_bundle(pr_2.items[0].serial_and_batch_bundle), "batch_id"
			),
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_pos_reserved_batch_with_bundle_is_counted_once(self):
		from erpnext.accounts.doctype.pos_closing_entry.test_pos_closing_entry import (
			init_user_and_profile,
		)
		from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
		from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_batch_item_with_batch,
		)

		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")
		item_code = "_Test POS Batch Bundle Once Item"
		batch_no = create_batch_item_with_batch(item_code, "TestBatch-POS-Once 01")
		make_stock_entry(
			target="_Test Warehouse - _TC",
			item_code=item_code,
			qty=7,
			basic_rate=100,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)

		session_user = frappe.session.user
		test_user, pos_profile = init_user_and_profile()
		create_opening_entry(pos_profile, test_user.name)
		pos_inv = create_pos_invoice(
			item=item_code, rate=300, qty=2, warehouse="_Test Warehouse - _TC", do_not_save=1
		)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "amount": 600})
		pos_inv.items[0].batch_no = batch_no
		pos_inv.submit()
		frappe.set_user(session_user)
		self.assertTrue(pos_inv.items[0].serial_and_batch_bundle)

		batches = get_batch_qty(
			item_code=item_code, warehouse="_Test Warehouse - _TC", consider_negative_batches=1
		)
		self.assertEqual([(d.batch_no, d.qty) for d in batches], [(batch_no, 5)])

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_pos_reservation_of_expired_batch_is_skipped(self):
		from erpnext.accounts.doctype.pos_closing_entry.test_pos_closing_entry import (
			init_user_and_profile,
		)
		from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
		from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_batch_item_with_batch,
		)

		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")
		item_code = "_Test POS Expired Batch Item"
		batch_no = create_batch_item_with_batch(item_code, "TestBatch-POS-Expired 01")
		make_stock_entry(
			target="_Test Warehouse - _TC",
			item_code=item_code,
			qty=5,
			basic_rate=100,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)

		session_user = frappe.session.user
		test_user, pos_profile = init_user_and_profile()
		create_opening_entry(pos_profile, test_user.name)
		pos_inv = create_pos_invoice(
			item=item_code, rate=300, qty=2, warehouse="_Test Warehouse - _TC", do_not_save=1
		)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "amount": 600})
		pos_inv.items[0].batch_no = batch_no
		pos_inv.submit()
		frappe.set_user(session_user)

		frappe.db.set_value("Batch", batch_no, "expiry_date", add_to_date(getdate(), days=-1))

		batches = get_batch_qty(
			item_code=item_code, warehouse="_Test Warehouse - _TC", consider_negative_batches=1
		)
		self.assertEqual(batches, [])


def create_batch(item_code, rate, create_item_price_for_batch):
	pi = make_purchase_invoice(
		company="_Test Company",
		warehouse="Stores - _TC",
		cost_center="Main - _TC",
		update_stock=1,
		expense_account="_Test Account Cost for Goods Sold - _TC",
		item_code=item_code,
	)

	batch = frappe.db.get_value("Batch", {"item": item_code, "reference_name": pi.name})

	if not create_item_price_for_batch:
		create_price_list_for_batch(item_code, None, rate)
	else:
		create_price_list_for_batch(item_code, batch, rate)

	return batch


def create_price_list_for_batch(item_code, batch, rate):
	frappe.get_doc(
		{
			"doctype": "Item Price",
			"item_code": "_Test Batch Price Item",
			"price_list": "_Test Price List",
			"batch_no": batch,
			"price_list_rate": rate,
		}
	).insert()


def _find_batch_row(batches, batch_no, warehouse):
	return next((b for b in batches if b.batch_no == batch_no and b.warehouse == warehouse), None)


def make_new_batch(**args):
	args = frappe._dict(args)

	if frappe.db.exists("Batch", args.batch_id):
		batch = frappe.get_doc("Batch", args.batch_id)
	else:
		batch = frappe.get_doc(
			{
				"doctype": "Batch",
				"batch_id": args.batch_id,
				"item": args.item_code,
				"manufacturing_date": args.manufacturing_date,
				"expiry_date": args.expiry_date,
			}
		)

		if args.expiry_date:
			batch.expiry_date = args.expiry_date

		batch.insert()

	return batch
