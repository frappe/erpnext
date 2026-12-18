import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_to_date, get_datetime, now_datetime, today

from erpnext.accounts.utils import get_fiscal_year
from erpnext.stock.bin_repost_queue import create_queued_reposts, create_reposts_from_bins
from erpnext.stock.bin_state import fill_bin_state
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.period_balance.fill import verify_period_balances
from erpnext.stock.report.stock_valuation_comparison.stock_valuation_comparison import (
	SHOW_ALL_DIFFERENCES,
	execute,
	make_adjustment_entry,
)
from erpnext.tests.utils import ERPNextTestSuite, get_query_texts

WAREHOUSE = "_Test Warehouse - _TC"
OTHER_WAREHOUSE = "_Test Warehouse 1 - _TC"
BIN_STATE_ON = {
	"bin_state_filled_on": now_datetime(),
	"use_bin_state_for_posting": 1,
	"compare_bin_state_with_ledger": 0,
}
PERIOD_ON = {
	"period_balance_fill_started_on": now_datetime(),
	"period_balance_filled_on": now_datetime(),
	"use_period_balance": 1,
}
QUEUE_ON = {"use_bin_repost_queue": 1, "repost_quiet_period_minutes": 0}
QUEUE_MARK_ONLY = {"use_bin_repost_queue": 1, "repost_quiet_period_minutes": 1}
PREVIOUS_ENTRY_QUERY = "ORDER BY `posting_datetime` DESC,`creation` DESC LIMIT 1 FOR UPDATE"
RATE_PREVIOUS_ENTRY_QUERY = "posting_datetime as `timestamp`"


def get_ledger(item_code):
	return [
		tuple(row)
		for row in frappe.get_all(
			"Stock Ledger Entry",
			filters={"item_code": item_code, "is_cancelled": 0},
			fields=[
				"warehouse",
				"actual_qty",
				"qty_after_transaction",
				"incoming_rate",
				"valuation_rate",
				"stock_value",
				"stock_value_difference",
				"stock_queue",
			],
			order_by="warehouse, posting_datetime, creation",
			as_list=True,
		)
	]


def get_bin(item_code, warehouse=WAREHOUSE):
	return frappe.db.get_value(
		"Bin",
		{"item_code": item_code, "warehouse": warehouse},
		[
			"actual_qty",
			"stock_value",
			"valuation_rate",
			"stock_queue",
			"last_posting_datetime",
			"repost_from",
			"repost_requested_on",
		],
		as_dict=True,
	)


def get_last_entry(item_code, warehouse=WAREHOUSE):
	return frappe.get_all(
		"Stock Ledger Entry",
		filters={"item_code": item_code, "warehouse": warehouse, "is_cancelled": 0},
		fields=["qty_after_transaction", "stock_value", "valuation_rate", "stock_queue", "posting_datetime"],
		order_by="posting_datetime desc, creation desc",
		limit=1,
	)[0]


def get_posting_datetime(doc):
	return get_datetime(f"{doc.posting_date} {doc.posting_time}")


def post_current_dated(item_code):
	make_purchase_receipt(item_code=item_code, warehouse=WAREHOUSE, qty=5, rate=101.37)
	make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=3, basic_rate=77.11)
	create_delivery_note(item_code=item_code, warehouse=WAREHOUSE, qty=6, rate=500)
	make_stock_entry(item_code=item_code, source=WAREHOUSE, target=OTHER_WAREHOUSE, qty=1)
	make_purchase_receipt(item_code=item_code, warehouse=WAREHOUSE, qty=2, rate=93.333)
	create_delivery_note(item_code=item_code, warehouse=WAREHOUSE, qty=1, rate=500)


class TestBinState(ERPNextTestSuite):
	def make_fifo_item(self, method="FIFO"):
		item_code = make_item(properties={"valuation_method": method}).name
		for warehouse, qty in ((WAREHOUSE, 4), (OTHER_WAREHOUSE, 1)):
			make_stock_entry(
				item_code=item_code,
				target=warehouse,
				qty=qty,
				basic_rate=50,
				posting_date=add_days(today(), -10),
			)
		return item_code

	def assertBinMatchesLastEntry(self, item_code, warehouse=WAREHOUSE):
		state, last = get_bin(item_code, warehouse), get_last_entry(item_code, warehouse)
		self.assertEqual(
			(state.actual_qty, state.stock_value, state.valuation_rate, state.stock_queue),
			(last.qty_after_transaction, last.stock_value, last.valuation_rate, last.stock_queue),
		)
		return state, last

	def test_current_dated_posting_writes_bin_state(self):
		item_code = self.make_fifo_item()
		make_purchase_receipt(item_code=item_code, warehouse=WAREHOUSE, qty=2, rate=70)

		state, last = self.assertBinMatchesLastEntry(item_code)
		self.assertEqual(state.last_posting_datetime, last.posting_datetime)
		self.assertEqual(json.loads(state.stock_queue), [[4, 50], [2, 70]])

	def test_back_dated_posting_marks_bin_for_the_repost_queue(self):
		item_code = self.make_fifo_item()
		latest = get_bin(item_code).last_posting_datetime

		with self.change_settings("Stock Reposting Settings", QUEUE_MARK_ONLY):
			receipt = make_purchase_receipt(
				item_code=item_code, warehouse=WAREHOUSE, qty=2, rate=70, posting_date=add_days(today(), -12)
			)

			state = get_bin(item_code)
			self.assertEqual(state.last_posting_datetime, latest)
			self.assertEqual((state.actual_qty, state.stock_value), (6, 340))
			self.assertEqual(json.loads(state.stock_queue), [[4, 50], [2, 70]])
			self.assertEqual(get_datetime(state.repost_from), get_posting_datetime(receipt))
			self.assertFalse(
				frappe.db.exists("Repost Item Valuation", {"item_code": item_code, "docstatus": 1})
			)

	def test_bin_state_after_repost_equals_last_entry(self):
		item_code = self.make_fifo_item()
		create_delivery_note(item_code=item_code, warehouse=WAREHOUSE, qty=3, rate=500)
		make_purchase_receipt(
			item_code=item_code, warehouse=WAREHOUSE, qty=2, rate=20, posting_date=add_days(today(), -12)
		)

		state, last = self.assertBinMatchesLastEntry(item_code)
		self.assertEqual(state.last_posting_datetime, last.posting_datetime)
		self.assertEqual(json.loads(state.stock_queue), [[3, 50]])

	def test_bin_state_posting_matches_ledger_posting(self):
		for method in ("FIFO", "LIFO", "Moving Average"):
			from_ledger = self.make_fifo_item(method)
			post_current_dated(from_ledger)

			from_bin = self.make_fifo_item(method)
			with self.change_settings("Stock Reposting Settings", BIN_STATE_ON):
				post_current_dated(from_bin)

			self.assertEqual(get_ledger(from_bin), get_ledger(from_ledger))
			self.assertBinMatchesLastEntry(from_bin)

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", BIN_STATE_ON)
	def test_bin_state_posting_skips_ledger_lookups(self):
		item_code = self.make_fifo_item()
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			create_delivery_note(item_code=item_code, warehouse=WAREHOUSE, qty=1, rate=500)

		ledger_queries = [q for q in get_query_texts(queries) if "`tabStock Ledger Entry`" in q]
		self.assertFalse([q for q in ledger_queries if PREVIOUS_ENTRY_QUERY in q])
		self.assertFalse([q for q in ledger_queries if "`posting_datetime`>=" in q])
		self.assertFalse([q for q in ledger_queries if RATE_PREVIOUS_ENTRY_QUERY in q])

	def test_delivery_note_rate_from_bin_state_matches_ledger(self):
		rates = []
		for settings in ({"use_bin_state_for_posting": 0}, BIN_STATE_ON):
			item_code = self.make_fifo_item()
			make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=2, basic_rate=80.37)
			with self.change_settings("Stock Reposting Settings", settings):
				note = create_delivery_note(item_code=item_code, warehouse=WAREHOUSE, qty=5, rate=500)
			rates.append(note.items[0].incoming_rate)

		self.assertEqual(rates[0], rates[1])
		self.assertAlmostEqual(rates[0], (4 * 50 + 80.37) / 5, places=3)

	@ERPNextTestSuite.change_settings("Stock Settings", {"insert_ledger_entries_in_bulk": 1})
	def test_bulk_posting_reads_and_writes_bin_state(self):
		from_ledger = self.make_fifo_item()
		post_current_dated(from_ledger)

		from_bin = self.make_fifo_item()
		with (
			self.change_settings("Stock Reposting Settings", BIN_STATE_ON),
			patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries,
		):
			post_current_dated(from_bin)

		self.assertEqual(get_ledger(from_bin), get_ledger(from_ledger))
		self.assertBinMatchesLastEntry(from_bin)
		self.assertFalse([q for q in get_query_texts(queries) if PREVIOUS_ENTRY_QUERY in q])

	def test_posting_during_pending_repost_matches_ledger_posting(self):
		results = []
		for settings in ({}, BIN_STATE_ON):
			item_code = self.make_fifo_item()
			make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=2, basic_rate=80)
			with self.change_settings(
				"Stock Reposting Settings", settings or {"use_bin_state_for_posting": 0}
			):
				with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
					make_stock_entry(
						item_code=item_code,
						target=WAREHOUSE,
						qty=3,
						basic_rate=20,
						posting_date=add_days(today(), -11),
					)
				create_delivery_note(item_code=item_code, warehouse=WAREHOUSE, qty=5, rate=500)

			for riv in frappe.get_all("Repost Item Valuation", {"item_code": item_code, "status": "Queued"}):
				repost(frappe.get_doc("Repost Item Valuation", riv.name))

			results.append(get_ledger(item_code))
			self.assertBinMatchesLastEntry(item_code)

		self.assertEqual(results[0], results[1])

	def test_back_dated_entry_after_claim_is_reposted_by_next_run(self):
		item_code = self.make_fifo_item()
		create_delivery_note(item_code=item_code, warehouse=WAREHOUSE, qty=3, rate=500)
		expected = self.make_fifo_item()
		create_delivery_note(item_code=expected, warehouse=WAREHOUSE, qty=3, rate=500)
		for days, rate in ((-11, 30), (-12, 20)):
			make_purchase_receipt(
				item_code=expected,
				warehouse=WAREHOUSE,
				qty=1,
				rate=rate,
				posting_date=add_days(today(), days),
			)

		with self.change_settings("Stock Reposting Settings", QUEUE_MARK_ONLY):
			make_purchase_receipt(
				item_code=item_code, warehouse=WAREHOUSE, qty=1, rate=30, posting_date=add_days(today(), -11)
			)
			with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
				create_reposts_from_bins()

			self.assertFalse(get_bin(item_code).repost_from)
			make_purchase_receipt(
				item_code=item_code, warehouse=WAREHOUSE, qty=1, rate=20, posting_date=add_days(today(), -12)
			)
			self.assertEqual(
				get_datetime(get_bin(item_code).repost_from).date(),
				get_datetime(add_days(today(), -12)).date(),
			)
			create_reposts_from_bins()
			self.assertFalse(get_bin(item_code).repost_from)

		for riv in frappe.get_all("Repost Item Valuation", {"item_code": item_code, "status": "Queued"}):
			repost(frappe.get_doc("Repost Item Valuation", riv.name))

		self.assertEqual(get_ledger(item_code), get_ledger(expected))
		self.assertFalse(get_bin(item_code).repost_from)
		self.assertBinMatchesLastEntry(item_code)

	def test_queue_job_waits_for_the_quiet_period(self):
		item_code = self.make_fifo_item()
		with self.change_settings(
			"Stock Reposting Settings", {"use_bin_repost_queue": 1, "repost_quiet_period_minutes": 30}
		):
			make_purchase_receipt(
				item_code=item_code, warehouse=WAREHOUSE, qty=1, rate=30, posting_date=add_days(today(), -11)
			)
			create_queued_reposts()
			self.assertTrue(get_bin(item_code).repost_from)

			frappe.db.set_value(
				"Bin",
				{"item_code": item_code},
				"repost_requested_on",
				add_to_date(now_datetime(), minutes=-31),
			)
			create_queued_reposts()
			self.assertFalse(get_bin(item_code).repost_from)
			self.assertTrue(
				frappe.db.exists("Repost Item Valuation", {"item_code": item_code, "docstatus": 1})
			)

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", {"use_bin_repost_queue": 0})
	def test_queue_job_does_nothing_with_the_setting_off(self):
		item_code = self.make_fifo_item()
		frappe.db.set_value(
			"Bin",
			{"item_code": item_code},
			{"repost_from": now_datetime(), "repost_requested_on": add_to_date(now_datetime(), hours=-1)},
		)

		create_queued_reposts()

		self.assertTrue(get_bin(item_code).repost_from)
		self.assertFalse(frappe.db.exists("Repost Item Valuation", {"item_code": item_code}))

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", {"use_bin_repost_queue": 0})
	def test_turning_the_queue_off_creates_reposts_for_marked_bins(self):
		item_code = self.make_fifo_item()
		with self.change_settings("Stock Reposting Settings", QUEUE_MARK_ONLY):
			make_purchase_receipt(
				item_code=item_code, warehouse=WAREHOUSE, qty=1, rate=30, posting_date=add_days(today(), -11)
			)
			self.assertTrue(get_bin(item_code).repost_from)

		self.assertFalse(get_bin(item_code).repost_from)
		self.assertEqual(
			frappe.db.get_value("Repost Item Valuation", {"item_code": item_code, "docstatus": 1}, "status"),
			"Completed",
		)
		self.assertBinMatchesLastEntry(item_code)

	def test_cancel_with_the_queue_marks_the_bin(self):
		item_code = self.make_fifo_item()
		receipt = make_purchase_receipt(item_code=item_code, warehouse=WAREHOUSE, qty=1, rate=30)
		with self.change_settings("Stock Reposting Settings", QUEUE_MARK_ONLY):
			receipt.cancel()
			self.assertEqual(get_datetime(get_bin(item_code).repost_from), get_posting_datetime(receipt))
			create_reposts_from_bins()

		self.assertBinMatchesLastEntry(item_code)

	def test_queue_runs_at_once_in_tests_without_a_quiet_period(self):
		item_code, expected = self.make_fifo_item(), self.make_fifo_item()
		for code in (item_code, expected):
			create_delivery_note(item_code=code, warehouse=WAREHOUSE, qty=3, rate=500)

		make_purchase_receipt(
			item_code=expected, warehouse=WAREHOUSE, qty=1, rate=30, posting_date=add_days(today(), -11)
		)
		with self.change_settings("Stock Reposting Settings", QUEUE_ON):
			make_purchase_receipt(
				item_code=item_code, warehouse=WAREHOUSE, qty=1, rate=30, posting_date=add_days(today(), -11)
			)

		self.assertFalse(get_bin(item_code).repost_from)
		self.assertEqual(
			frappe.get_all(
				"Repost Item Valuation", {"item_code": item_code, "docstatus": 1}, pluck="based_on"
			),
			["Item and Warehouse"],
		)
		self.assertEqual(get_ledger(item_code), get_ledger(expected))
		self.assertBinMatchesLastEntry(item_code)

	def test_shadow_compare_logs_only_mismatches(self):
		item_code = self.make_fifo_item()
		receipt = {"item_code": item_code, "warehouse": WAREHOUSE, "qty": 1, "rate": 30}
		settings = {**BIN_STATE_ON, "compare_bin_state_with_ledger": 1}
		with (
			self.change_settings("Stock Reposting Settings", settings),
			patch.object(frappe, "log_error") as log_error,
		):
			make_purchase_receipt(**receipt, posting_date=add_days(today(), -2))
			self.assertFalse(log_error.called)

			frappe.db.set_value("Bin", {"item_code": item_code, "warehouse": WAREHOUSE}, "stock_value", 1)
			make_purchase_receipt(**receipt, posting_date=add_days(today(), -1))

		self.assertEqual(log_error.call_args.kwargs["title"], "Bin state mismatch")

	def test_shadow_compare_reads_a_null_queue(self):
		from erpnext.stock.bin_state import get_comparable_state

		self.assertEqual(get_comparable_state({"stock_queue": "null"}), get_comparable_state({}))

	def test_fill_job_fills_unfilled_bins_and_resumes(self):
		from erpnext.stock import bin_state

		filled, unfilled, other = self.make_fifo_item(), self.make_fifo_item(), self.make_fifo_item()
		frappe.db.set_value("Bin", {"item_code": filled}, "stock_queue", "[[1, 1]]")
		for item_code in (unfilled, other):
			frappe.db.set_value(
				"Bin", {"item_code": item_code}, {"stock_queue": None, "last_posting_datetime": None}
			)

		calls = []
		fill_one_bin = bin_state.fill_one_bin

		def fail_on_second_bin(row):
			if len(calls) == 1:
				raise frappe.ValidationError

			calls.append(row.name)
			fill_one_bin(row)

		with patch.object(bin_state, "fill_one_bin", side_effect=fail_on_second_bin):
			self.assertRaises(frappe.ValidationError, fill_bin_state, 1)

		filled_first = calls.pop()
		with patch.object(bin_state, "fill_one_bin", side_effect=lambda row: calls.append(row.name)):
			fill_bin_state(1)
		self.assertNotIn(filled_first, calls)

		fill_bin_state(1)
		self.assertEqual(get_bin(filled).stock_queue, "[[1, 1]]")
		for item_code in (unfilled, other):
			state, last = self.assertBinMatchesLastEntry(item_code)
			self.assertEqual(state.last_posting_datetime, last.posting_datetime)
		self.assertTrue(frappe.db.get_single_value("Stock Reposting Settings", "bin_state_filled_on"))

	def test_bin_state_posting_needs_filled_bins(self):
		settings = frappe.get_doc("Stock Reposting Settings")
		settings.bin_state_filled_on = None
		settings.use_bin_state_for_posting = 1
		self.assertRaises(frappe.ValidationError, settings.save)

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", {**BIN_STATE_ON, **PERIOD_ON})
	def test_adjustment_entry_resets_a_ledger_that_bin_and_periods_do_not_match(self):
		company = "_Test Company"
		adjustment_date = str(get_fiscal_year(today(), company=company)[1])
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		make_stock_entry(
			item_code=item_code,
			target=WAREHOUSE,
			qty=10,
			rate=100,
			posting_date=add_days(adjustment_date, -60),
		)
		issue = make_stock_entry(
			item_code=item_code, source=WAREHOUSE, qty=4, posting_date=add_days(adjustment_date, -50)
		)
		frappe.db.set_value(
			"Stock Ledger Entry",
			{"voucher_no": issue.name, "is_cancelled": 0},
			{
				"qty_after_transaction": 7,
				"stock_value": 700,
				"stock_value_difference": -300,
				"stock_queue": json.dumps([[7, 100]]),
			},
			update_modified=False,
		)
		differences = [
			row.stock_ledger_entry
			for row in execute(frappe._dict(company=company, item_code=item_code, show=SHOW_ALL_DIFFERENCES))[
				1
			]
		]

		result = make_adjustment_entry(company, differences, adjustment_date, "00:00:00")
		frappe.get_doc("Stock Reconciliation", result["adjustment_entry"]).submit()

		state, last = self.assertBinMatchesLastEntry(item_code)
		self.assertEqual((last.qty_after_transaction, last.stock_value), (6, 600))
		self.assertEqual(verify_period_balances(item_code, WAREHOUSE), [])
