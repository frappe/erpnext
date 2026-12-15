# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_closing_entry.stock_closing_entry import prepare_closing_stock_balance
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.stock.report.stock_ageing.stock_ageing import FIFOSlots, execute
from erpnext.tests.utils import ERPNextTestSuite

COMPANY = "_Test Company"
WAREHOUSE = "_Test Warehouse - _TC"
OTHER_WAREHOUSE = "Stores - _TC"
STATE_FIELDS = ("fifo_queue", "total_qty", "qty_after_transaction", "has_serial_no", "has_batch_no")


class TestStockAgeingClosingBalance(ERPNextTestSuite):
	def make_closing(self, days=-10):
		closing = frappe.new_doc("Stock Closing Entry")
		closing.company = COMPANY
		closing.to_date = add_days(today(), days)
		with patch("erpnext.stock.doctype.stock_closing_entry.stock_closing_entry.enqueue"):
			closing.submit()

		prepare_closing_stock_balance(closing.name)
		self.assertEqual(closing.reload().status, "Completed")
		return closing

	def receive(self, item, qty, rate, days, **kwargs):
		return make_stock_entry(
			item_code=item,
			target=kwargs.pop("warehouse", WAREHOUSE),
			qty=qty,
			rate=rate,
			posting_date=add_days(today(), days),
			**kwargs,
		)

	def issue(self, item, qty, days, **kwargs):
		return make_stock_entry(
			item_code=item,
			source=kwargs.pop("warehouse", WAREHOUSE),
			qty=qty,
			posting_date=add_days(today(), days),
			**kwargs,
		)

	def get_slots(self, item, **filters):
		fifo_slots = FIFOSlots(frappe._dict(company=COMPANY, to_date=today(), item_code=item, **filters))
		slots = fifo_slots.generate()
		return fifo_slots, {
			key: {fieldname: item_dict.get(fieldname) for fieldname in STATE_FIELDS}
			for key, item_dict in slots.items()
		}

	def assert_same_as_full_ledger(self, item, closing, **filters):
		from_closing, slots = self.get_slots(item, **filters)
		from_ledger, expected = self.get_slots(item, ignore_closing_balance=1, **filters)

		self.assertEqual(from_closing.closing_entry.name, closing.name)
		self.assertIsNone(from_ledger.closing_entry)
		self.assertTrue(expected)
		self.assertEqual(slots, expected)
		return slots

	def get_closing_state(self, closing, item, warehouse=WAREHOUSE):
		return frappe.db.get_value(
			"Stock Closing Balance",
			{
				"stock_closing_entry": closing.name,
				"item_code": item,
				"warehouse": warehouse,
				"batch_no": ("is", "not set"),
				"inventory_dimension_key": ("is", "not set"),
			},
			"fifo_queue",
		)

	def test_fifo_item_continues_from_closing(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		self.receive(item, 10, 100, -60)
		self.receive(item, 10, 120, -50)
		self.issue(item, 12, -40)
		closing = self.make_closing()
		self.issue(item, 3, -5)
		self.receive(item, 7, 150, -3)

		slots = self.assert_same_as_full_ledger(item, closing)

		self.assertEqual([slot[0] for slot in slots[item]["fifo_queue"]], [5, 7])

	def test_only_entries_after_closing_are_read(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		self.receive(item, 10, 100, -60)
		self.make_closing()
		self.receive(item, 5, 100, -3)

		fifo_slots = FIFOSlots(frappe._dict(company=COMPANY, to_date=today(), item_code=item))
		fifo_slots._load_closing_balance()
		entries = fifo_slots._get_stock_ledger_query().run(as_dict=True)

		self.assertEqual([entry.actual_qty for entry in entries], [5])

	def test_report_without_entries_after_closing(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		self.receive(item, 10, 100, -60)
		self.issue(item, 4, -40)
		closing = self.make_closing()

		slots = self.assert_same_as_full_ledger(item, closing)

		self.assertEqual(slots[item]["total_qty"], 6)

	def test_lifo_item_continues_from_closing(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "LIFO"}).name
		self.receive(item, 10, 100, -60)
		self.receive(item, 10, 120, -50)
		self.issue(item, 4, -40)
		closing = self.make_closing()
		self.issue(item, 8, -5)

		slots = self.assert_same_as_full_ledger(item, closing)

		self.assertEqual([slot[0] for slot in slots[item]["fifo_queue"]], [8])

	def test_moving_average_item_continues_from_closing(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		self.receive(item, 10, 100, -60)
		self.receive(item, 10, 130, -50)
		self.issue(item, 5, -40)
		closing = self.make_closing()
		self.receive(item, 5, 190, -5)
		self.issue(item, 6, -3)

		self.assert_same_as_full_ledger(item, closing)

	def test_stock_reconciliation_after_closing(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		self.receive(item, 10, 100, -60)
		self.receive(item, 10, 120, -50)
		closing = self.make_closing()
		create_stock_reconciliation(
			item_code=item, warehouse=WAREHOUSE, qty=14, rate=110, posting_date=add_days(today(), -5)
		)
		create_stock_reconciliation(
			item_code=item, warehouse=WAREHOUSE, qty=17, rate=110, posting_date=add_days(today(), -3)
		)

		slots = self.assert_same_as_full_ledger(item, closing)

		self.assertEqual(slots[item]["total_qty"], 17)

	def test_batch_item_continues_from_closing(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SACB-.#####",
			}
		).name
		first = self.receive(item, 10, 100, -60)
		second = self.receive(item, 10, 140, -50)
		first_batch, second_batch = (
			frappe.db.get_value(
				"Serial and Batch Entry", {"parent": doc.items[0].serial_and_batch_bundle}, "batch_no"
			)
			for doc in (first, second)
		)
		self.issue(item, 10, -40, batch_no=first_batch)
		closing = self.make_closing()
		self.issue(item, 4, -6, batch_no=second_batch)
		self.receive(item, 3, 100, -4, batch_no=first_batch)

		slots = self.assert_same_as_full_ledger(item, closing)

		self.assertEqual(slots[item]["total_qty"], 9)
		self.assertTrue(json.loads(self.get_closing_state(closing, item))["batch_dates"])

	def test_serial_item_is_read_from_its_first_entry(self):
		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SACB-SN-.#####"}
		).name
		self.receive(item, 3, 100, -60)
		closing = self.make_closing()
		self.receive(item, 2, 100, -5)

		slots = self.assert_same_as_full_ledger(item, closing)

		self.assertEqual(slots[item]["total_qty"], 5)
		self.assertEqual(len(slots[item]["fifo_queue"]), 5)
		self.assertIsNone(self.get_closing_state(closing, item))

	def test_warehouse_wise_stock_and_warehouse_filter(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		self.receive(item, 10, 100, -60)
		self.receive(item, 8, 100, -55, warehouse=OTHER_WAREHOUSE)
		closing = self.make_closing()
		self.issue(item, 4, -5)
		self.issue(item, 2, -4, warehouse=OTHER_WAREHOUSE)

		slots = self.assert_same_as_full_ledger(item, closing, show_warehouse_wise_stock=1)
		self.assertEqual(slots[(item, WAREHOUSE)]["total_qty"], 6)
		self.assertEqual(slots[(item, OTHER_WAREHOUSE)]["total_qty"], 6)

		filtered = self.assert_same_as_full_ledger(item, closing, warehouse=OTHER_WAREHOUSE)
		self.assertEqual(filtered[item]["total_qty"], 6)

	def test_later_closing_continues_from_earlier_closing(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		self.receive(item, 10, 100, -60)
		self.make_closing(-30)
		self.issue(item, 4, -20)
		self.receive(item, 5, 100, -15)
		closing = self.make_closing(-10)
		self.issue(item, 3, -5)

		slots = self.assert_same_as_full_ledger(item, closing)

		self.assertEqual([slot[0] for slot in slots[item]["fifo_queue"]], [3, 5])

	def test_closing_without_report_state_is_not_used(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		self.receive(item, 10, 100, -60)
		closing = self.make_closing()
		self.issue(item, 4, -5)
		frappe.db.set_value(
			"Stock Closing Balance",
			{"stock_closing_entry": closing.name, "item_code": item},
			"fifo_queue",
			json.dumps([[10, add_days(today(), -60)]]),
		)

		from_closing, slots = self.get_slots(item)
		expected = self.get_slots(item, ignore_closing_balance=1)[1]

		self.assertIsNone(from_closing.closing_entry)
		self.assertEqual(slots, expected)
		self.assertEqual(slots[item]["total_qty"], 6)

	def test_report_rows_match_full_ledger(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		self.receive(item, 10, 100, -100)
		self.receive(item, 10, 120, -50)
		self.make_closing()
		self.issue(item, 4, -5)

		filters = {"company": COMPANY, "to_date": today(), "item_code": item, "range": "30, 60, 90"}
		rows = execute(frappe._dict(filters))[1]
		expected = execute(frappe._dict(filters, ignore_closing_balance=1))[1]

		self.assertEqual(rows, expected)
		self.assertEqual(len(rows), 1)

	def make_user_restricted_to(self, warehouse):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		user = create_user("stock-ageing-closing@example.com", "Stock User")
		add_user_permission("Warehouse", warehouse, user.name)
		return user.name

	def make_item_in_two_warehouses(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		self.receive(item, 10, 100, -60)
		self.receive(item, 8, 100, -55, warehouse=OTHER_WAREHOUSE)
		return item

	def test_closing_stock_of_other_warehouses_is_not_shown_to_restricted_user(self):
		item = self.make_item_in_two_warehouses()
		closing = self.make_closing()
		self.issue(item, 2, -4, warehouse=OTHER_WAREHOUSE)

		with self.set_user(self.make_user_restricted_to(OTHER_WAREHOUSE)):
			slots = self.assert_same_as_full_ledger(item, closing, show_warehouse_wise_stock=1)

		self.assertEqual(list(slots), [(item, OTHER_WAREHOUSE)])
		self.assertEqual(slots[(item, OTHER_WAREHOUSE)]["total_qty"], 6)

	def test_closing_by_restricted_user_keeps_stock_of_all_warehouses(self):
		item = self.make_item_in_two_warehouses()
		user = self.make_user_restricted_to(OTHER_WAREHOUSE)
		closing = frappe.new_doc("Stock Closing Entry")
		closing.company = COMPANY
		closing.to_date = add_days(today(), -10)
		with patch("erpnext.stock.doctype.stock_closing_entry.stock_closing_entry.enqueue"):
			closing.submit()

		with self.set_user(user):
			prepare_closing_stock_balance(closing.name)

		for warehouse, qty in ((WAREHOUSE, 10), (OTHER_WAREHOUSE, 8)):
			state = json.loads(self.get_closing_state(closing, item, warehouse))
			self.assertEqual(state["total_qty"], qty)
