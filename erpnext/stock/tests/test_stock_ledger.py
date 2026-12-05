# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe

from erpnext.tests.utils import ERPNextTestSuite


class TestStockLedgerConversions(ERPNextTestSuite):
	"""Exercises the stock_ledger.py raw-SQL -> query-builder conversions on both engines."""

	def test_set_as_cancel_marks_entries_cancelled(self):
		# set_as_cancel runs an UPDATE (raw SQL -> frappe.qb.update) marking the voucher's SLEs
		# is_cancelled=1. Cancelling a receipt exercises it.
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = make_item("_Test SL Cancel Item", {"is_stock_item": 1}).name
		se = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		self.assertTrue(frappe.db.exists("Stock Ledger Entry", {"voucher_no": se.name, "is_cancelled": 0}))

		se.cancel()

		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"voucher_no": se.name, "is_cancelled": 0}))
		self.assertTrue(frappe.db.exists("Stock Ledger Entry", {"voucher_no": se.name, "is_cancelled": 1}))

	def test_get_valuation_rate_returns_last_sle_rate(self):
		# get_valuation_rate's last-valuation lookup (raw SQL -> frappe.qb) returns the most recent
		# valuation_rate for the item+warehouse.
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.stock_ledger import get_valuation_rate

		item = make_item("_Test SL Valuation Item", {"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=250)

		rate = get_valuation_rate(item, "_Test Warehouse - _TC", "Stock Entry", "_TEST-NO-SUCH-VOUCHER")
		self.assertEqual(rate, 250)

	def test_get_future_sle_with_negative_qty_runs(self):
		# get_future_sle_with_negative_qty (raw SQL -> frappe.qb) must execute on both engines. With no
		# negative future entry it returns an empty result; this guards the converted query's validity.
		from frappe.utils import now_datetime

		from erpnext.stock.stock_ledger import get_future_sle_with_negative_qty

		args = {
			"item_code": "_Test Item",
			"warehouse": "_Test Warehouse - _TC",
			"voucher_no": "_TEST-NO-SUCH-VOUCHER",
			"posting_datetime": now_datetime(),
		}
		self.assertIsInstance(get_future_sle_with_negative_qty(args), list | tuple)


class TestRepostQueue(ERPNextTestSuite):
	def test_entries_pop_in_posting_order_with_ties_in_insertion_order(self):
		from erpnext.stock.stock_ledger import RepostQueue

		def entry(name, posting_datetime, creation="2026-01-01 10:00:00"):
			return frappe._dict(name=name, posting_datetime=posting_datetime, creation=creation)

		queue = RepostQueue([entry("a", "2026-01-02 00:00:01"), entry("b", "2026-01-04 00:00:01")])
		queue.extend(
			[
				entry("c", "2026-01-01 00:00:01"),
				entry("d", "2026-01-02 00:00:01"),
				entry("e", "2026-01-02 00:00:01", creation="2026-01-01 09:00:00"),
			]
		)

		self.assertEqual([row.name for row in queue.peek(2)], ["c", "e"])
		self.assertEqual(len(queue), 5)
		self.assertEqual([queue.popleft().name for _ in range(len(queue))], ["c", "e", "a", "d", "b"])

	def test_repost_fetches_each_entry_once_when_dependants_join_the_queue(self):
		from unittest.mock import patch

		from frappe.utils import add_days, nowdate

		import erpnext.stock.stock_ledger as stock_ledger
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = make_item("_Test Repost Batch Fetch Item", {"is_stock_item": 1}).name
		source, target = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
		make_stock_entry(
			item_code=item, target=source, qty=10, basic_rate=100, posting_date=add_days(nowdate(), -3)
		)
		for days in (-2, -1):
			make_stock_entry(
				item_code=item, source=source, target=target, qty=2, posting_date=add_days(nowdate(), days)
			)

		fetched = []

		def record(names):
			fetched.extend(names)
			return get_sle_entries_by_names(names)

		get_sle_entries_by_names = stock_ledger.get_sle_entries_by_names
		with patch.object(stock_ledger, "get_sle_entries_by_names", side_effect=record):
			stock_ledger.update_entries_after(
				{
					"item_code": item,
					"warehouse": source,
					"posting_date": add_days(nowdate(), -3),
					"posting_time": "00:00:00",
				}
			)

		target_sles = frappe.get_all(
			"Stock Ledger Entry", {"item_code": item, "warehouse": target}, pluck="name"
		)
		self.assertTrue(set(target_sles) <= set(fetched))
		self.assertEqual(len(fetched), len(set(fetched)))

	def test_repost_applies_entry_renamed_after_it_was_queued(self):
		from frappe.utils import add_days, nowdate

		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = make_item("_Test Repost Renamed Entry Item", {"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(
			item_code=item, target=warehouse, qty=10, basic_rate=100, posting_date=add_days(nowdate(), -3)
		)
		later = make_stock_entry(
			item_code=item, source=warehouse, qty=2, posting_date=add_days(nowdate(), -1)
		)
		backdated = make_stock_entry(
			item_code=item, source=warehouse, qty=1, posting_date=add_days(nowdate(), -2)
		)

		repost_after_queue(item, warehouse, lambda: rename_entries_of(backdated.name))

		self.assertEqual(
			frappe.db.get_value("Stock Ledger Entry", {"voucher_no": later.name}, "qty_after_transaction"), 7
		)
		self.assertEqual(
			frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty"), 7
		)

	def test_repost_fails_when_renamed_entry_is_ambiguous(self):
		item, warehouse, issue, _ = make_issue_tied_with_receipt("_Test Repost Ambiguous Rename Item")

		with self.assertRaises(frappe.ValidationError):
			repost_after_queue(item, warehouse, lambda: rename_entries_of(issue.name))

	def test_repost_applies_tied_entry_once_when_queued_voucher_is_deleted(self):
		from unittest.mock import patch

		import erpnext.stock.stock_ledger as stock_ledger

		item, warehouse, issue, receipt = make_issue_tied_with_receipt("_Test Repost Deleted Entry Item")
		receipt_sle = frappe.db.get_value("Stock Ledger Entry", {"voucher_no": receipt.name})
		get_future_entries_to_repost = stock_ledger.update_entries_after.get_future_entries_to_repost

		def receipt_first(walk, kwargs):
			# exact ties keep the fetched order: repost the receipt before the issue is looked up
			return sorted(get_future_entries_to_repost(walk, kwargs), key=lambda row: row.name != receipt_sle)

		with patch.object(stock_ledger.update_entries_after, "get_future_entries_to_repost", receipt_first):
			repost_after_queue(
				item, warehouse, lambda: frappe.db.delete("Stock Ledger Entry", {"voucher_no": issue.name})
			)

		self.assertEqual(
			frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty"), 15
		)


def make_issue_tied_with_receipt(item_name):
	"""Receipt of 10, then an issue of 1 and a receipt of 5 with the same posting datetime and creation."""
	from frappe.utils import add_days, nowdate

	from erpnext.stock.doctype.item.test_item import make_item
	from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

	item = make_item(item_name, {"is_stock_item": 1}).name
	warehouse = "_Test Warehouse - _TC"
	posting = {"posting_date": add_days(nowdate(), -2), "posting_time": "10:00:00"}
	make_stock_entry(
		item_code=item, target=warehouse, qty=10, basic_rate=100, posting_date=add_days(nowdate(), -3)
	)
	issue = make_stock_entry(item_code=item, source=warehouse, qty=1, **posting)
	receipt = make_stock_entry(item_code=item, target=warehouse, qty=5, basic_rate=100, **posting)

	sle = frappe.qb.DocType("Stock Ledger Entry")
	creation = frappe.db.get_value("Stock Ledger Entry", {"voucher_no": issue.name}, "creation")
	frappe.qb.update(sle).set(sle.creation, creation).where(sle.voucher_no == receipt.name).run()
	return item, warehouse, issue, receipt


def rename_entries_of(voucher_no):
	"""Rename the voucher's entries as `rename_gle_sle_docs` does."""
	sle = frappe.qb.DocType("Stock Ledger Entry")
	frappe.qb.update(sle).set(sle.name, frappe.generate_hash(length=10)).where(
		sle.voucher_no == voucher_no
	).run()


def repost_after_queue(item, warehouse, change):
	"""Repost from 3 days back, and run `change` right after the walk has queued its entries."""
	from unittest.mock import patch

	from frappe.utils import add_days, nowdate

	import erpnext.stock.stock_ledger as stock_ledger

	get_future_entries_to_repost = stock_ledger.update_entries_after._get_future_entries_to_repost

	def queue_then_change(walk, item_wh_sles):
		queue = get_future_entries_to_repost(walk, item_wh_sles)
		change()
		return queue

	with patch.object(stock_ledger.update_entries_after, "_get_future_entries_to_repost", queue_then_change):
		stock_ledger.update_entries_after(
			{
				"item_code": item,
				"warehouse": warehouse,
				"posting_date": add_days(nowdate(), -3),
				"posting_time": "00:00:00",
			}
		)
