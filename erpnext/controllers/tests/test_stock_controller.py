# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.tests.utils import FrappeTestCase, change_settings
from frappe.utils import add_days, today

<<<<<<< HEAD
=======
from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.tests.utils import ERPNextTestSuite
>>>>>>> d2a3b83 (test: group warehouse on packed item rows is rejected)

class TestStockControllerConversions(FrappeTestCase):
	def tearDown(self):
		# FrappeTestCase only rolls back once per class, so undo this test's writes here: a
		# submitted Repost Item Valuation left behind cannot be deleted by the cleanups below.
		frappe.db.rollback()
		if hasattr(frappe.local, "future_sle"):
			frappe.local.future_sle.clear()

	@staticmethod
	def _cancel_and_delete(doctype, name):
		if not frappe.db.exists(doctype, name):
			return
		doc = frappe.get_doc(doctype, name)
		if doc.docstatus == 1:
			doc.cancel()
		frappe.delete_doc(doctype, name, force=1)

<<<<<<< HEAD
=======
class TestStockControllerConversions(ERPNextTestSuite):
	def test_group_warehouse_on_rows_is_rejected(self):
		so = make_sales_order(warehouse="All Warehouses - _TC", do_not_save=True)
		self.assertRaisesRegex(frappe.ValidationError, "Group node warehouse", so.insert)

<<<<<<< HEAD
>>>>>>> 7b28049 (test: group warehouse on transaction rows is rejected)
=======
	def test_group_warehouse_on_packed_items_is_rejected(self):
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [make_item(properties={"is_stock_item": 1}).name])

		so = make_sales_order(item_code=bundle, do_not_submit=True)
		so.packed_items[0].warehouse = "All Warehouses - _TC"
		self.assertRaisesRegex(frappe.ValidationError, "Group node warehouse", so.save)

>>>>>>> d2a3b83 (test: group warehouse on packed item rows is rejected)
	def test_future_sle_exists_detects_later_entries(self):
		# A later SLE for the same item+warehouse must be reported as a future entry, which
		# exercises the GROUP BY query in future_sle_exists on both engines.
		from erpnext.controllers.stock_controller import future_sle_exists
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = make_item("_Test Future SLE Item", {"is_stock_item": 1}).name
		se = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		self.addCleanup(self._cancel_and_delete, "Stock Entry", se.name)

		# Pretend a different voucher posts a day earlier for the same item/warehouse: the existing
		# (later) SLE must be reported as a future entry.
		args = frappe._dict(
			voucher_type="Stock Entry",
			voucher_no="_TEST-NONEXISTENT-SE",
			posting_date=add_days(today(), -1),
			posting_time="00:00:00",
		)
		sl_entries = [frappe._dict(item_code=item, warehouse="_Test Warehouse - _TC")]

		self.assertTrue(future_sle_exists(args, sl_entries))

	def _make_opening_entry(self, item, warehouse):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		opening = make_stock_entry(
			item_code=item,
			target=warehouse,
			qty=100,
			basic_rate=100,
			posting_date=add_days(today(), -5),
			posting_time="01:00:00",
		)
		self.addCleanup(self._cancel_and_delete, "Stock Entry", opening.name)

		return opening

	def _later_sle(self, item, warehouse, opening):
		sle = frappe.get_doc(
			{
				"doctype": "Stock Ledger Entry",
				"item_code": item,
				"warehouse": warehouse,
				"posting_date": today(),
				"posting_time": "12:00:00",
				"voucher_type": "Stock Entry",
				"voucher_no": opening.name,
				"actual_qty": 7,
				"incoming_rate": 100,
				"qty_after_transaction": 107,
				"valuation_rate": 100,
				"stock_value": 10700,
				"company": opening.company,
				"stock_uom": "Nos",
			}
		)
		sle.flags.ignore_permissions = True
		sle.flags.ignore_links = True

		return sle

	def _submit_entry(self, item, warehouse, inject=None):
		from erpnext.stock import stock_ledger
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		original_make_entry = stock_ledger.make_entry
		injected = []

		def make_entry_with_injection(*args, **kwargs):
			if inject is not None and not injected:
				injected.append(True)
				inject.submit()
			return original_make_entry(*args, **kwargs)

		stock_ledger.make_entry = make_entry_with_injection
		try:
			entry = make_stock_entry(
				item_code=item,
				target=warehouse,
				qty=5,
				basic_rate=500,
				posting_date=today(),
				posting_time="06:00:00",
			)
		finally:
			stock_ledger.make_entry = original_make_entry

		self.addCleanup(self._cancel_and_delete, "Stock Entry", entry.name)
		if inject is not None:
			self.assertTrue(injected, "the later SL Entry was not written during the submit")

		return entry

	def _reposts_queued_for(self, item, warehouse, voucher_no):
		names = set(
			frappe.get_all(
				"Repost Item Valuation",
				filters={"docstatus": 1, "item_code": item, "warehouse": warehouse},
				pluck="name",
			)
		) | set(
			frappe.get_all(
				"Repost Item Valuation",
				filters={"docstatus": 1, "voucher_no": voucher_no},
				pluck="name",
			)
		)
		for name in names:
			self.addCleanup(frappe.delete_doc, "Repost Item Valuation", name, force=1)

		return names

	def test_repost_queued_for_entry_backdated_while_its_sl_entries_were_written(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item("_Test Concurrent Backdated Item", {"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"

		opening = self._make_opening_entry(item, warehouse)
		backdated = self._submit_entry(item, warehouse, inject=self._later_sle(item, warehouse, opening))

		self.assertTrue(
			self._reposts_queued_for(item, warehouse, backdated.name),
			"No Repost Item Valuation was queued for an entry that a later SL Entry made backdated",
		)

	def test_repost_queued_against_voucher_when_item_based_reposting_is_off(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item("_Test Voucher Based Repost Item", {"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"

		with change_settings("Stock Reposting Settings", item_based_reposting=0):
			opening = self._make_opening_entry(item, warehouse)
			backdated = self._submit_entry(item, warehouse, inject=self._later_sle(item, warehouse, opening))

			self.assertTrue(
				frappe.get_all(
					"Repost Item Valuation",
					filters={"docstatus": 1, "voucher_no": backdated.name},
					pluck="name",
				),
				"No voucher based Repost Item Valuation was queued",
			)

	def test_no_repost_queued_when_nothing_was_written_after_the_entry(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item("_Test Unconcurrent Item", {"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"

		self._make_opening_entry(item, warehouse)
		entry = self._submit_entry(item, warehouse)

		self.assertFalse(
			self._reposts_queued_for(item, warehouse, entry.name),
			"A Repost Item Valuation was queued for an entry with nothing posted after it",
		)

	def test_stock_uom_rate_uses_the_reset_conversion_factor(self):
		"""A stock UOM row sent with another factor gets factor 1, and its stock UOM rate follows."""
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		dn = create_delivery_note(do_not_save=True)
		dn.items[0].update({"uom": dn.items[0].stock_uom, "conversion_factor": 5, "rate": 100})
		dn.insert()

		self.assertEqual(dn.items[0].conversion_factor, 1)
		self.assertEqual(dn.items[0].stock_uom_rate, 100)
