import json
from unittest.mock import patch

import frappe
from frappe.model.naming import set_new_name
from frappe.utils import add_to_date, flt, getdate, now_datetime, today

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_serial_nos_from_bundle,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.stock.ledger_balance import (
	LATEST_CREATION,
	LedgerReplay,
	fold_corrections,
	get_balance,
	get_entry_pages,
	get_point,
	get_point_after,
	get_running_balances,
)
from erpnext.stock.period_balance.item_balance import get_stored_periods, rebuild_periods
from erpnext.stock.utils import get_combine_datetime
from erpnext.tests.utils import ERPNextTestSuite

WAREHOUSE = "_Test Warehouse - _TC"
COMPANY = "_Test Company"
PERIOD_ON = {
	"period_balance_fill_started_on": now_datetime(),
	"period_balance_filled_on": now_datetime(),
}
PERIOD_OFF = {
	"period_balance_fill_started_on": None,
	"period_balance_filled_on": None,
	"period_balance_fill_cursor": None,
}
FIFO_LEDGER = (
	("Stock Entry", (10, 1), 10, 100, 1000, 10, 1000, 100, [[10, 100]]),
	("Stock Entry", (10, 2), 5, 120, 600, 15, 1600, 1600 / 15, [[10, 100], [5, 120]]),
	("Stock Entry", (10, 3), -12, 0, -1240, 3, 360, 120, [[3, 120]]),
	("Stock Reconciliation", (10, 4), 0, 0, 520, 8, 880, 110, [[8, 110]]),
	("Stock Entry", (10, 5), -3, 0, -330, 5, 550, 110, [[5, 110]]),
	("Stock Entry", (11, 1), 2, 130, 260, 7, 810, 810 / 7, [[5, 110], [2, 130]]),
	("Stock Entry", (11, 2), -7, 0, -810, 0, 0, 810 / 7, [[0, 810 / 7]]),
)
MOVING_AVERAGE_LEDGER = (
	("Stock Entry", (10, 1), 3, 10, 30, 3, 30, 10, []),
	("Stock Entry", (10, 2), 4, 12, 48, 7, 78, 78 / 7, []),
	("Stock Entry", (10, 3), -2, 0, -22.29, 5, 55.71, 11.142, []),
	("Stock Reconciliation", (10, 4), 0, 0, 4.29, 6, 60, 10, []),
	("Stock Entry", (11, 1), -6, 0, -60, 0, 0, 10, []),
)


def get_date(month, day):
	return f"{getdate(today()).year - 1}-{month:02d}-{day:02d}"


def insert_entry(item_code, row, index, **values):
	voucher_type, (month, day), actual_qty, incoming_rate, difference, qty, value, rate, queue = row
	entry = frappe.get_doc(
		{
			"doctype": "Stock Ledger Entry",
			"item_code": item_code,
			"warehouse": WAREHOUSE,
			"company": COMPANY,
			"posting_date": get_date(month, day),
			"posting_time": "10:00:00",
			"voucher_type": voucher_type,
			"voucher_no": f"LEDGER-BALANCE-{index}",
			"voucher_detail_no": f"LEDGER-BALANCE-ROW-{index}",
			"actual_qty": actual_qty,
			"incoming_rate": incoming_rate,
			"stock_value_difference": difference,
			"qty_after_transaction": qty,
			"stock_value": value,
			"valuation_rate": rate,
			"stock_queue": json.dumps(queue),
			"docstatus": 1,
			**values,
		}
	)
	entry.posting_datetime = get_combine_datetime(entry.posting_date, entry.posting_time)
	entry.creation = entry.modified = add_to_date(now_datetime(), seconds=index)
	set_new_name(entry)
	entry.db_insert()
	return entry


def build_old_ledger(valuation_method, rows):
	item_code = make_item(properties={"valuation_method": valuation_method}).name
	return item_code, [insert_entry(item_code, row, index) for index, row in enumerate(rows)]


def get_comparable(qty, value, rate, queue):
	return (
		flt(qty, 6),
		flt(value, 2),
		flt(rate, 6),
		[[flt(bucket_qty, 6), flt(bucket_rate, 6)] for bucket_qty, bucket_rate in queue],
	)


def get_stored(entry):
	return get_comparable(
		entry.qty_after_transaction, entry.stock_value, entry.valuation_rate, json.loads(entry.stock_queue)
	)


def get_looked_up(balance):
	return get_comparable(balance.qty, balance.value, balance.rate, balance.queue)


def count_replayed_entries():
	return patch.object(LedgerReplay, "apply", autospec=True, side_effect=LedgerReplay.apply)


class TestLedgerBalance(ERPNextTestSuite):
	def assert_lookup_matches_stored(self, item_code, entries):
		for entry in entries:
			balance = get_balance(item_code, WAREHOUSE, get_point_after(entry))
			self.assertEqual(get_looked_up(balance), get_stored(entry), entry.posting_date)

	def test_fifo_lookup_equals_stored_running_values_of_old_ledger(self):
		item_code, entries = build_old_ledger("FIFO", FIFO_LEDGER)
		with self.change_settings("Stock Reposting Settings", PERIOD_OFF):
			self.assert_lookup_matches_stored(item_code, entries)

		with self.change_settings("Stock Reposting Settings", PERIOD_ON):
			rebuild_periods(item_code, WAREHOUSE)
			self.assert_lookup_matches_stored(item_code, entries)

	def test_moving_average_lookup_equals_stored_running_values_of_old_ledger(self):
		item_code, entries = build_old_ledger("Moving Average", MOVING_AVERAGE_LEDGER)
		with self.change_settings("Stock Reposting Settings", PERIOD_OFF):
			self.assert_lookup_matches_stored(item_code, entries)

		with self.change_settings("Stock Reposting Settings", PERIOD_ON):
			rebuild_periods(item_code, WAREHOUSE)
			self.assert_lookup_matches_stored(item_code, entries)

	def test_lookup_before_a_point_excludes_the_point(self):
		item_code, entries = build_old_ledger("FIFO", FIFO_LEDGER)
		with self.change_settings("Stock Reposting Settings", PERIOD_OFF):
			balance = get_balance(
				item_code, WAREHOUSE, get_point(entries[2].posting_datetime, entries[2].creation)
			)

		self.assertEqual(get_looked_up(balance), get_stored(entries[1]))

	def test_lookup_starts_from_period_balance_of_earlier_month(self):
		item_code, entries = build_old_ledger("FIFO", FIFO_LEDGER)
		with self.change_settings("Stock Reposting Settings", PERIOD_ON):
			rebuild_periods(item_code, WAREHOUSE)
			october = get_stored_periods(item_code, WAREHOUSE)[0]
			frappe.db.set_value(
				"Stock Period Balance", october.name, {"closing_qty": 100, "closing_value": 10000}
			)
			balance = get_balance(item_code, WAREHOUSE, get_point_after(entries[5]))

		self.assertEqual(balance.qty, 102)
		self.assertEqual(balance.value, 10000 + 260)

	def test_period_rebuild_uses_sums_and_replay_not_stored_running_values(self):
		item_code, entries = build_old_ledger("FIFO", FIFO_LEDGER)
		for entry in entries:
			entry.db_set(
				{"qty_after_transaction": 0, "stock_value": 0, "valuation_rate": 0, "stock_queue": None},
				update_modified=False,
			)
		entries[3].db_set({"qty_after_transaction": 8, "valuation_rate": 110}, update_modified=False)

		with self.change_settings("Stock Reposting Settings", PERIOD_ON):
			rebuild_periods(item_code, WAREHOUSE)

		october, november = get_stored_periods(item_code, WAREHOUSE)
		self.assertEqual((october.closing_qty, october.closing_value), (5, 550))
		self.assertEqual(json.loads(october.closing_stock_queue), [[5, 110]])
		self.assertEqual((october.min_qty, october.min_qty_before_reconciliation), (3, 3))
		self.assertEqual((november.closing_qty, november.closing_value, november.min_qty), (0, 0, 0))

	def test_corrections_fold_into_their_entry(self):
		item_code, entries = build_old_ledger("FIFO", FIFO_LEDGER[:3])
		receipt = entries[1]
		for index, rate in ((10, 125), (11, 130)):
			insert_entry(
				item_code,
				("Stock Entry", (10, 2), 0, rate, 5 * (rate - 120) - (25 if rate == 130 else 0), 0, 0, 0, []),
				index,
				voucher_no=receipt.voucher_no,
				posting_time=receipt.posting_time,
				correction_of=receipt.name,
				creation=receipt.creation,
				modified=add_to_date(now_datetime(), seconds=index),
			)

		(page,) = list(get_entry_pages(item_code, WAREHOUSE))
		self.assertEqual(len(page), 3)
		self.assertEqual((page[1].stock_value_difference, page[1].incoming_rate), (650, 130))
		self.assertEqual(page[1].stored_values["stock_value_difference"], 600)

		with self.change_settings("Stock Reposting Settings", PERIOD_OFF):
			balance = get_balance(item_code, WAREHOUSE, get_point_after(entries[1]))

		self.assertEqual((balance.qty, balance.value), (15, 1650))
		self.assertEqual(balance.queue, [[10, 100], [5, 130]])

	def test_cancelled_corrections_are_not_folded(self):
		item_code, entries = build_old_ledger("FIFO", FIFO_LEDGER[:1])
		insert_entry(
			item_code,
			("Stock Entry", (10, 1), 0, 110, 100, 0, 0, 0, []),
			5,
			correction_of=entries[0].name,
			is_cancelled=1,
		)

		(page,) = list(get_entry_pages(item_code, WAREHOUSE))
		self.assertEqual((page[0].stock_value_difference, page[0].incoming_rate), (1000, 100))

	def test_running_balances_follow_each_entry(self):
		item_code, entries = build_old_ledger("FIFO", FIFO_LEDGER)
		(page,) = list(get_entry_pages(item_code, WAREHOUSE))
		running = [get_looked_up(balance) for _entry, balance in get_running_balances(fold_corrections(page))]

		self.assertEqual(running, [get_stored(entry) for entry in entries])

	def test_replay_moves_its_own_queue_and_leaves_the_opening_and_results_unchanged(self):
		item_code, entries = build_old_ledger("FIFO", FIFO_LEDGER)
		(page,) = list(get_entry_pages(item_code, WAREHOUSE))
		opening = frappe._dict(qty=2, value=100, rate=50, queue=[[2, 50]], posting_datetime=None)
		LedgerReplay(item_code, WAREHOUSE, opening).apply_all(fold_corrections(page))
		self.assertEqual(opening.queue, [[2, 50]])

		with self.change_settings("Stock Reposting Settings", PERIOD_OFF):
			balance = get_balance(item_code, WAREHOUSE, get_point_after(entries[-2]))
			balance.queue.clear()
			for entry in entries[-2:]:
				balance = get_balance(item_code, WAREHOUSE, get_point_after(entry))
				self.assertEqual(get_looked_up(balance), get_stored(entry))

	def test_current_balance_reads_bin_and_matches_ledger(self):
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		for qty, rate in ((10, 100), (5, 120)):
			make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=qty, basic_rate=rate)
		make_stock_entry(item_code=item_code, source=WAREHOUSE, qty=12)

		current = get_balance(item_code, WAREHOUSE)
		replayed = get_balance(
			item_code, WAREHOUSE, get_point(add_to_date(now_datetime(), days=1), now_datetime())
		)

		self.assertEqual(get_looked_up(current), get_looked_up(replayed))
		self.assertEqual(get_looked_up(current), (3, 360, 120, [[3, 120]]))

	def test_latest_point_reads_bin(self):
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=10, basic_rate=100)
		frappe.db.set_value("Bin", {"item_code": item_code, "warehouse": WAREHOUSE}, "stock_value", 999)

		balance = get_balance(
			item_code, WAREHOUSE, get_point(add_to_date(now_datetime(), days=1), LATEST_CREATION)
		)

		self.assertEqual(balance.value, 999)

	def test_partial_serial_no_reconciliation_moves_its_serial_nos(self):
		item_code = make_item(
			properties={
				"has_serial_no": 1,
				"serial_no_series": "TLB-PSR-.####",
				"use_serial_no_wise_valuation": 0,
				"valuation_method": "FIFO",
			}
		).name
		receipt = make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=3, basic_rate=100)
		serial_nos = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		create_stock_reconciliation(
			item_code=item_code,
			warehouse=WAREHOUSE,
			qty=1,
			rate=120,
			serial_no=serial_nos[:1],
			reconcile_all_serial_batch=0,
		)
		make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=2, basic_rate=130)
		make_stock_entry(item_code=item_code, source=WAREHOUSE, qty=1, serial_no=serial_nos[1:2])

		with self.change_settings("Stock Reposting Settings", PERIOD_OFF):
			replayed = get_balance(item_code, WAREHOUSE, from_ledger=True)
			(page,) = list(get_entry_pages(item_code, WAREHOUSE))
			*_, (_entry, last_running) = get_running_balances(page)

		expected = (4, 480, 120, [[1, 100], [1, 120], [2, 130]])
		self.assertEqual(get_looked_up(get_balance(item_code, WAREHOUSE)), expected)
		self.assertEqual(get_looked_up(replayed), expected)
		self.assertEqual(get_looked_up(last_running), expected)

	def test_current_dated_issue_reads_the_bin_without_replaying_the_month(self):
		items = (
			{"valuation_method": "FIFO"},
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TLB-CDB-.####"},
			{"has_serial_no": 1, "serial_no_series": "TLB-CDS-.####"},
		)
		for properties in items:
			item_code = make_item(properties=properties).name
			for _index in range(3):
				make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=2, basic_rate=100)

			with count_replayed_entries() as replayed:
				make_stock_entry(item_code=item_code, source=WAREHOUSE, qty=1)

			self.assertEqual(replayed.call_count, 0, properties)
			self.assertEqual(
				get_looked_up(get_balance(item_code, WAREHOUSE))[:2],
				get_looked_up(get_balance(item_code, WAREHOUSE, from_ledger=True))[:2],
			)

	def test_point_before_a_later_entry_at_the_last_posting_time_replays_the_ledger(self):
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		posting = {"posting_date": add_to_date(today(), days=-1), "posting_time": "10:00:00"}
		first = make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=10, basic_rate=100, **posting)
		make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=5, basic_rate=120, **posting)
		entry = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": first.name},
			fields=["name", "posting_datetime", "creation"],
		)[0]

		balance = get_balance(item_code, WAREHOUSE, get_point_after(entry))

		self.assertEqual(get_looked_up(balance), (10, 1000, 100, [[10, 100]]))

	def test_back_dated_issue_replays_its_point_once(self):
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		for day in (1, 2, 3):
			make_stock_entry(
				item_code=item_code,
				target=WAREHOUSE,
				qty=10,
				basic_rate=100 + day,
				posting_date=add_to_date(today(), days=day - 10),
				posting_time="10:00:00",
			)

		with (
			self.change_settings("Stock Reposting Settings", PERIOD_OFF),
			patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}),
			count_replayed_entries() as replayed,
		):
			make_stock_entry(
				item_code=item_code,
				source=WAREHOUSE,
				qty=4,
				posting_date=add_to_date(today(), days=-8),
				posting_time="12:00:00",
			)

		self.assertEqual(replayed.call_count, 4)
		self.assertEqual(get_balance(item_code, WAREHOUSE, from_ledger=True).qty, 26)

	def test_kept_replay_is_dropped_when_an_earlier_entry_is_inserted(self):
		item_code, entries = build_old_ledger("FIFO", FIFO_LEDGER[:3])
		with self.change_settings("Stock Reposting Settings", PERIOD_OFF):
			before = get_balance(item_code, WAREHOUSE, get_point_after(entries[2]))
			insert_entry(item_code, ("Stock Entry", (10, 1), 4, 90, 360, 0, 0, 0, []), 9)
			after = get_balance(item_code, WAREHOUSE, get_point_after(entries[2]))

		self.assertEqual(get_looked_up(before), (3, 360, 120, [[3, 120]]))
		self.assertEqual((after.qty, after.value, after.queue), (7, 720, [[2, 90], [5, 120]]))
