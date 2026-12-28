# Copyright (c) 2024, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_closing_entry.stock_closing_entry import prepare_closing_stock_balance
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.report.stock_balance.stock_balance import execute as stock_balance
from erpnext.tests.utils import ERPNextTestSuite

COMPANY = "_Test Company"
WAREHOUSE = "_Test Warehouse - _TC"


class TestStockClosingBalance(ERPNextTestSuite):
	def make_closing(self, to_date):
		with patch("erpnext.stock.doctype.stock_closing_entry.stock_closing_entry.enqueue"):
			entry = frappe.get_doc(
				doctype="Stock Closing Entry", company=COMPANY, from_date=to_date, to_date=to_date
			).submit()

		prepare_closing_stock_balance(entry.name)
		return entry.name

	def get_closing_row(self, closing, item):
		return frappe.db.get_value(
			"Stock Closing Balance",
			{"stock_closing_entry": closing, "item_code": item, "batch_no": ("is", "not set")},
			["actual_qty", "stock_value", "valuation_rate", "fifo_queue"],
			as_dict=True,
		)

	def test_closing_stores_stock_value_and_valuation_rate(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		for qty, rate in ((10, 100), (8, 135)):
			make_stock_entry(
				item_code=item, target=WAREHOUSE, qty=qty, rate=rate, posting_date=add_days(today(), -20)
			)

		closing = self.make_closing(add_days(today(), -10))
		row = self.get_closing_row(closing, item)

		self.assertEqual(row.stock_value, 2080)
		self.assertAlmostEqual(row.valuation_rate, 2080 / 18, 2)

		filters = frappe._dict(
			company=COMPANY, from_date=add_days(today(), -5), to_date=today(), item_code=[item]
		)
		report_row = stock_balance(filters)[1][0]
		self.assertAlmostEqual(report_row["val_rate"], 2080 / 18, 2)

	def make_fifo_item_with_stock(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		for qty, rate, days in ((10, 100, -60), (10, 110, -50), (10, 120, -40)):
			make_stock_entry(
				item_code=item, target=WAREHOUSE, qty=qty, rate=rate, posting_date=add_days(today(), days)
			)
		make_stock_entry(item_code=item, source=WAREHOUSE, qty=12, posting_date=add_days(today(), -35))

		return item

	def get_closing_state(self, closing, item):
		return json.loads(self.get_closing_row(closing, item).fifo_queue)

	def test_fifo_queue_consumes_lots_in_order(self):
		item = self.make_fifo_item_with_stock()

		state = self.get_closing_state(self.make_closing(add_days(today(), -30)), item)

		self.assertEqual(
			state["fifo_queue"], [[8, add_days(today(), -50), 880], [10, add_days(today(), -40), 1200]]
		)
		self.assertEqual(state["total_qty"], 18)
		self.assertEqual(state["qty_after_transaction"], 18)

	def test_fifo_queue_is_carried_forward_from_previous_closing(self):
		item = self.make_fifo_item_with_stock()
		self.make_closing(add_days(today(), -30))
		make_stock_entry(item_code=item, source=WAREHOUSE, qty=9, posting_date=add_days(today(), -20))

		state = self.get_closing_state(self.make_closing(add_days(today(), -10)), item)

		self.assertEqual(state["fifo_queue"], [[9, add_days(today(), -40), 1080]])

	def test_previous_closing_without_fifo_queue_is_rebuilt_from_ledger(self):
		item = self.make_fifo_item_with_stock()
		previous = self.make_closing(add_days(today(), -30))
		frappe.db.set_value(
			"Stock Closing Balance", {"stock_closing_entry": previous, "item_code": item}, "fifo_queue", None
		)
		make_stock_entry(item_code=item, source=WAREHOUSE, qty=9, posting_date=add_days(today(), -20))

		state = self.get_closing_state(self.make_closing(add_days(today(), -10)), item)

		self.assertEqual(state["fifo_queue"], [[9, add_days(today(), -40), 1080]])

	def test_patch_resets_fifo_queue_built_by_old_loop(self):
		from erpnext.patches.v16_0.reset_fifo_queue_in_stock_closing_balance import execute

		row = frappe.get_doc(
			doctype="Stock Closing Balance",
			item_code="_Test Item",
			warehouse=WAREHOUSE,
			actual_qty=8,
			fifo_queue='[[10, "2026-01-21"]]',
		)
		row.db_insert()

		execute()
		self.assertIsNone(frappe.db.get_value("Stock Closing Balance", row.name, "fifo_queue"))
