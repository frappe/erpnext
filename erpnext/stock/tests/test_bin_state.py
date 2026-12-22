import json
from contextlib import nullcontext
from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, get_datetime, now_datetime, today

from erpnext.accounts.utils import get_fiscal_year
from erpnext.stock import bin_state
from erpnext.stock.bin_state import fill_bin_state
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.ledger_balance import get_balance, get_point_after, get_running_entry
from erpnext.stock.period_balance.fill import verify_period_balances
from erpnext.stock.report.stock_valuation_comparison.stock_valuation_comparison import (
	SHOW_ALL_DIFFERENCES,
	execute,
	make_adjustment_entry,
)
from erpnext.tests.utils import ERPNextTestSuite, get_query_texts

WAREHOUSE = "_Test Warehouse - _TC"
OTHER_WAREHOUSE = "_Test Warehouse 1 - _TC"
PERIOD_ON = {
	"period_balance_fill_started_on": now_datetime(),
	"period_balance_filled_on": now_datetime(),
}
PREVIOUS_ENTRY_QUERY = "`is_cancelled`=0 AND (`posting_datetime`<"
FUTURE_ENTRY_QUERY = "COUNT(`name`) `total_row`"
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
		],
		as_dict=True,
	)


def get_last_entry(item_code, warehouse=WAREHOUSE):
	last = frappe.get_all(
		"Stock Ledger Entry",
		filters={
			"item_code": item_code,
			"warehouse": warehouse,
			"is_cancelled": 0,
			"correction_of": ("is", "not set"),
		},
		fields=["name", "item_code", "warehouse", "posting_datetime", "creation"],
		order_by="posting_datetime desc, creation desc, name desc",
		limit=1,
	)[0]
	balance = get_balance(item_code, warehouse, get_point_after(last), from_ledger=True)
	entry = get_running_entry(balance, {"posting_datetime": last.posting_datetime})
	entry.valuation_rate = flt(entry.valuation_rate, 9)
	return entry


def get_posting_datetime(doc):
	return get_datetime(f"{doc.posting_date} {doc.posting_time}")


def ledger_path():
	return patch.object(bin_state, "get_valid_states", return_value={})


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

	def test_back_dated_posting_keeps_the_last_posting_time_and_queues_a_repost(self):
		item_code = self.make_fifo_item()
		latest = get_bin(item_code).last_posting_datetime

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			make_purchase_receipt(
				item_code=item_code, warehouse=WAREHOUSE, qty=2, rate=70, posting_date=add_days(today(), -12)
			)

		state = get_bin(item_code)
		self.assertEqual(state.last_posting_datetime, latest)
		self.assertEqual((state.actual_qty, state.stock_value), (6, 340))
		self.assertEqual(json.loads(state.stock_queue), [[4, 50], [2, 70]])
		self.assertEqual(
			bin_state.get_item_warehouses_with_open_repost({(item_code, WAREHOUSE)}), {(item_code, WAREHOUSE)}
		)

	def test_open_repost_check_runs_one_query_when_no_repost_is_open(self):
		item_code = self.make_fifo_item()
		riv = frappe.qb.DocType("Repost Item Valuation")
		frappe.qb.update(riv).set(riv.status, "Completed").where(
			riv.status.isin(bin_state.OPEN_REPOST_STATUSES)
		).run()

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			open_reposts = bin_state.get_item_warehouses_with_open_repost({(item_code, WAREHOUSE)})

		self.assertEqual(open_reposts, set())
		self.assertEqual(len(get_query_texts(queries)), 1)

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			make_stock_entry(
				item_code=item_code,
				target=WAREHOUSE,
				qty=1,
				basic_rate=60,
				posting_date=add_days(today(), -12),
			)

		self.assertEqual(
			bin_state.get_item_warehouses_with_open_repost(
				{(item_code, WAREHOUSE), (item_code, OTHER_WAREHOUSE)}
			),
			{(item_code, WAREHOUSE)},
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
			with ledger_path():
				post_current_dated(from_ledger)

			from_bin = self.make_fifo_item(method)
			post_current_dated(from_bin)

			self.assertEqual(get_ledger(from_bin), get_ledger(from_ledger))
			self.assertBinMatchesLastEntry(from_bin)

	def test_bin_state_posting_skips_ledger_lookups(self):
		lookups = (PREVIOUS_ENTRY_QUERY, FUTURE_ENTRY_QUERY, RATE_PREVIOUS_ENTRY_QUERY)
		for path, expected in ((ledger_path, True), (nullcontext, False)):
			item_code = self.make_fifo_item()
			with path(), patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
				create_delivery_note(item_code=item_code, warehouse=WAREHOUSE, qty=1, rate=500)

			ledger_queries = [q for q in get_query_texts(queries) if "`tabStock Ledger Entry`" in q]
			for lookup in lookups:
				self.assertEqual(any(lookup in q for q in ledger_queries), expected, lookup)

	def test_delivery_note_rate_from_bin_state_matches_ledger(self):
		rates = []
		for path in (ledger_path, nullcontext):
			item_code = self.make_fifo_item()
			make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=2, basic_rate=80.37)
			with path():
				note = create_delivery_note(item_code=item_code, warehouse=WAREHOUSE, qty=5, rate=500)
			rates.append(note.items[0].incoming_rate)

		self.assertEqual(rates[0], rates[1])
		self.assertAlmostEqual(rates[0], (4 * 50 + 80.37) / 5, places=3)

	def test_bulk_posting_reads_and_writes_bin_state(self):
		from_ledger = self.make_fifo_item()
		with ledger_path():
			post_current_dated(from_ledger)

		from_bin = self.make_fifo_item()
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			post_current_dated(from_bin)

		self.assertEqual(get_ledger(from_bin), get_ledger(from_ledger))
		self.assertBinMatchesLastEntry(from_bin)
		self.assertFalse([q for q in get_query_texts(queries) if PREVIOUS_ENTRY_QUERY in q])

	def test_posting_during_pending_repost_matches_ledger_posting(self):
		results = []
		for path in (ledger_path, nullcontext):
			item_code = self.make_fifo_item()
			make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=2, basic_rate=80)
			with path():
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

	def test_batch_item_posts_from_the_ledger(self):
		item_code = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BSTATE-.#####"}
		).name
		make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=4, basic_rate=50)

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			make_stock_entry(item_code=item_code, source=WAREHOUSE, qty=1)

		self.assertTrue([q for q in get_query_texts(queries) if PREVIOUS_ENTRY_QUERY in q])
		self.assertBinMatchesLastEntry(item_code)

	def test_fill_job_fills_unfilled_bins_and_resumes(self):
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

	def test_fill_sets_the_ledger_rate_of_a_bin_whose_qty_and_value_match(self):
		item_code, other = self.make_fifo_item(), self.make_fifo_item()
		make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=3, basic_rate=100.003)
		unfilled = {"stock_queue": None, "last_posting_datetime": None}
		bin_filter = {"item_code": item_code, "warehouse": WAREHOUSE}
		rate = frappe.db.get_value("Bin", bin_filter, "valuation_rate")
		frappe.db.set_value("Bin", bin_filter, {**unfilled, "valuation_rate": rate + 0.000004})
		frappe.db.set_value(
			"Bin", {"item_code": other, "warehouse": WAREHOUSE}, {**unfilled, "stock_value": 201}
		)

		fill_bin_state()

		state, last = self.assertBinMatchesLastEntry(item_code)
		self.assertEqual(state.last_posting_datetime, last.posting_datetime)
		self.assertIsNone(get_bin(other).last_posting_datetime)

	def test_unfilled_bin_posts_from_the_ledger_and_fills_its_state(self):
		item_code = self.make_fifo_item()
		frappe.db.set_value(
			"Bin",
			{"item_code": item_code, "warehouse": WAREHOUSE},
			{"stock_queue": None, "last_posting_datetime": None},
		)

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			create_delivery_note(item_code=item_code, warehouse=WAREHOUSE, qty=1, rate=500)

		self.assertTrue([q for q in get_query_texts(queries) if PREVIOUS_ENTRY_QUERY in q])
		state, last = self.assertBinMatchesLastEntry(item_code)
		self.assertEqual(state.last_posting_datetime, last.posting_datetime)
		self.assertEqual(json.loads(state.stock_queue), [[3, 50]])

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", PERIOD_ON)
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
