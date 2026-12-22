import json
import random
from unittest.mock import patch

import frappe
from frappe.query_builder.functions import Sum
from frappe.utils import add_days, getdate, now_datetime, today

from erpnext.stock import stock_ledger
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost
from erpnext.stock.doctype.serial_and_batch_bundle.services.future_transactions import (
	BundleFutureTransactions,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import (
	EmptyStockReconciliationItemsError,
)
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.stock.ledger_balance import get_balance, get_point
from erpnext.stock.ledger_running import get_last_periods, get_openings_from_periods
from erpnext.stock.period_balance.fill import (
	enqueue_period_balance_fill,
	fill_period_balances,
	verify_period_balances,
)
from erpnext.stock.period_balance.item_balance import get_stored_periods
from erpnext.stock.period_balance.qty_shift import PeriodQtyShift
from erpnext.stock.stock_ledger import FutureQtyShift, NegativeStockError, get_next_stock_reco
from erpnext.stock.tests.test_utils import get_ledger_entries, get_ledger_entry
from erpnext.tests.utils import ERPNextTestSuite

WAREHOUSE = "_Test Warehouse - _TC"
OTHER_WAREHOUSE = "_Test Warehouse 1 - _TC"
PERPETUAL_WAREHOUSE = "Stores - TCP1"
PERIOD_ON = {
	"period_balance_fill_started_on": now_datetime(),
	"period_balance_filled_on": now_datetime(),
}
PERIOD_OFF = {
	"period_balance_fill_started_on": None,
	"period_balance_filled_on": None,
	"period_balance_fill_cursor": None,
}
NEGATIVE_STOCK_OFF = {"allow_negative_stock": 0}


def get_year():
	return getdate(today()).year - 1


def get_date(month, day):
	return f"{get_year()}-{month:02d}-{day:02d}"


def get_period(item_code, month, warehouse=WAREHOUSE):
	return frappe.db.get_value(
		"Stock Period Balance",
		{
			"item_code": item_code,
			"warehouse": warehouse,
			"batch_no": "",
			"inventory_dimension_key": "",
			"period_start": get_date(month, 1),
		},
		["closing_qty", "min_qty", "closing_value", "closing_stock_queue", "min_qty_before_reconciliation"],
		as_dict=True,
	)


def get_ledger(item_code):
	fields = ["warehouse", "posting_date", "qty_after_transaction", "stock_value", "stock_value_difference"]
	entries = get_ledger_entries(
		{"item_code": item_code, "is_cancelled": 0}, fields, order_by="warehouse, posting_datetime, creation"
	)
	return [tuple(entry.values()) for entry in entries]


def make_random_ops(rng, count):
	ops = []
	for index in range(count):
		kind = rng.choice(("R", "R", "I", "I", "T", "SR", "C"))
		ops.append((kind, rng.randint(1, 8), rng.choice((80, 100, 150, 220)), index, rng.randint(0, 59)))
	return ops


def post_op(op, item_code, docs, warehouse=WAREHOUSE, company=None):
	kind, qty, rate, index, day = op
	common = {
		"item_code": item_code,
		"posting_date": add_days(get_date(10, 1), day),
		"posting_time": "10:00:00",
	}
	if company:
		common["company"] = company
	if kind == "R":
		return make_stock_entry(target=warehouse, qty=qty, rate=rate, **common)
	if kind == "I":
		return make_stock_entry(source=warehouse, qty=qty, **common)
	if kind == "T":
		return make_stock_entry(source=warehouse, target=OTHER_WAREHOUSE, qty=qty, **common)
	if kind == "SR":
		try:
			return create_stock_reconciliation(warehouse=warehouse, qty=qty * 2, rate=rate, **common)
		except EmptyStockReconciliationItemsError:
			return None
	active = [doc for doc in docs.values() if doc and doc.docstatus == 1 and doc.doctype == "Stock Entry"]
	if active:
		rng = random.Random(index)
		rng.choice(active).cancel()


def make_batch_item():
	item_code = make_item(
		properties={"has_batch_no": 1, "create_new_batch": 0, "valuation_method": "FIFO"}
	).name
	batches = [
		frappe.get_doc({"doctype": "Batch", "item": item_code, "batch_id": f"{item_code}-{index}"})
		.insert()
		.name
		for index in range(2)
	]
	return item_code, batches


def post_batch_op(op, item_code, batches, docs):
	kind, qty, rate, index, day = op
	common = {
		"item_code": item_code,
		"batch_no": batches[index % 2],
		"posting_date": add_days(get_date(10, 1), day),
		"posting_time": "10:00:00",
	}
	if kind == "SR":
		return create_stock_reconciliation(
			warehouse=WAREHOUSE, qty=qty, rate=rate, reconcile_all_serial_batch=index % 3 == 0, **common
		)
	if kind in ("I", "T"):
		return make_stock_entry(source=WAREHOUSE, qty=qty, **common)

	return (
		post_op(op, item_code, docs)
		if kind == "C"
		else make_stock_entry(target=WAREHOUSE, qty=qty, rate=rate, **common)
	)


class TestPeriodBalance(ERPNextTestSuite):
	def post(self, month, day, item_code, warehouse=WAREHOUSE, **kwargs):
		return make_stock_entry(
			item_code=item_code,
			posting_date=get_date(month, day),
			posting_time="10:00:00",
			**kwargs,
		)

	def make_worked_example(self, warehouse=WAREHOUSE, **kwargs):
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		docs = frappe._dict(
			oct_receipt=self.post(10, 10, item_code, target=warehouse, qty=10, basic_rate=100, **kwargs),
			oct_issue=self.post(10, 20, item_code, source=warehouse, qty=6, **kwargs),
			nov_receipt=self.post(11, 5, item_code, target=warehouse, qty=10, basic_rate=120, **kwargs),
			nov_issue=self.post(11, 15, item_code, source=warehouse, qty=8, **kwargs),
			dec_issue=self.post(12, 2, item_code, source=warehouse, qty=5, **kwargs),
		)
		return item_code, docs

	@ERPNextTestSuite.change_settings("Stock Settings", NEGATIVE_STOCK_OFF)
	@ERPNextTestSuite.change_settings("Stock Reposting Settings", PERIOD_ON)
	def test_back_dated_issue_names_the_first_entry_that_goes_negative(self):
		item_code, docs = self.make_worked_example()

		frappe.db.savepoint("back_dated_issue")
		with self.assertRaises(NegativeStockError) as error:
			self.post(10, 25, item_code, source=WAREHOUSE, qty=3)
		frappe.db.rollback(save_point="back_dated_issue")

		self.assertIn(docs.dec_issue.name, str(error.exception))
		self.assertTrue(str(error.exception).startswith("2.0 units"))
		self.assertEqual(verify_period_balances(item_code), [])

	@ERPNextTestSuite.change_settings("Stock Settings", NEGATIVE_STOCK_OFF)
	def test_negative_stock_message_is_the_same_with_and_without_period_balances(self):
		messages = []
		for settings in (PERIOD_OFF, PERIOD_ON):
			with self.change_settings("Stock Reposting Settings", settings):
				item_code, docs = self.make_worked_example()
				with self.assertRaises(NegativeStockError) as error:
					self.post(10, 25, item_code, source=WAREHOUSE, qty=3)
				messages.append(str(error.exception).replace(item_code, "").replace(docs.dec_issue.name, ""))

		self.assertEqual(messages[0], messages[1])

	@ERPNextTestSuite.change_settings("Stock Settings", NEGATIVE_STOCK_OFF)
	@ERPNextTestSuite.change_settings("Stock Reposting Settings", PERIOD_ON)
	def test_worked_example_keeps_period_balances_through_back_dated_receipt_and_repost(self):
		import erpnext.stock.doctype.repost_item_valuation.repost_item_valuation as riv_module

		company = {
			"company": "_Test Company with perpetual inventory",
			"expense_account": "Stock Adjustment - TCP1",
		}
		item_code, docs = self.make_worked_example(PERPETUAL_WAREHOUSE, **company)
		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			receipt = self.post(
				10, 25, item_code, target=PERPETUAL_WAREHOUSE, qty=5, basic_rate=90, **company
			)

		self.assertEqual(
			[
				(row.closing_qty, row.min_qty)
				for row in [get_period(item_code, month, PERPETUAL_WAREHOUSE) for month in (10, 11, 12)]
			],
			[(9, 4), (11, 11), (6, 6)],
		)
		self.assertEqual(get_period(item_code, 10, PERPETUAL_WAREHOUSE).closing_value, 850)

		current_issue = self.post(12, 10, item_code, source=PERPETUAL_WAREHOUSE, qty=2, **company)
		with patch.object(riv_module, "repost_gl_entries") as repost_gl_entries:
			for name in frappe.get_all(
				"Repost Item Valuation", {"item_code": item_code, "status": "Queued"}, pluck="name"
			):
				repost(frappe.get_doc("Repost Item Valuation", name))

		bin = frappe.db.get_value(
			"Bin",
			{"item_code": item_code, "warehouse": PERPETUAL_WAREHOUSE},
			["actual_qty", "stock_value"],
			as_dict=True,
		)
		self.assertEqual((bin.actual_qty, bin.stock_value), (4, 480))
		last_queue = get_ledger_entry({"voucher_no": current_issue.name, "is_cancelled": 0}).stock_queue
		self.assertEqual(json.loads(last_queue), [[4, 120]])
		december, november = (get_period(item_code, month, PERPETUAL_WAREHOUSE) for month in (12, 11))
		self.assertEqual(december.closing_value, 480)
		self.assertEqual(november.closing_value, 1290)
		self.assertEqual(json.loads(november.closing_stock_queue), [[1, 90], [10, 120]])
		self.assertEqual(
			sorted(name for _, name in repost_gl_entries.call_args.args[1]),
			sorted([receipt.name, docs.nov_issue.name, docs.dec_issue.name, current_issue.name]),
		)
		self.assertEqual(verify_period_balances(item_code), [])

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", PERIOD_ON)
	def test_next_reconciliation_lookup_skips_months_without_reconciliation(self):
		item_code = make_item().name
		self.post(10, 3, item_code, target=WAREHOUSE, qty=10, basic_rate=10)
		for month in (11, 12):
			self.post(month, 5, item_code, source=WAREHOUSE, qty=1)
		reconciliation = create_stock_reconciliation(
			item_code=item_code,
			warehouse=WAREHOUSE,
			qty=4,
			rate=10,
			posting_date=get_date(12, 20),
			posting_time="10:00:00",
		)

		kwargs = frappe._dict(
			item_code=item_code,
			warehouse=WAREHOUSE,
			posting_date=get_date(10, 4),
			posting_time="10:00:00",
			creation=now_datetime(),
			voucher_no="new",
		)
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			next_reco = get_next_stock_reco(kwargs)

		self.assertEqual(next_reco[0].voucher_no, reconciliation.name)
		ledger_reads = [call for call in queries.call_args_list if "`tabStock Ledger Entry`" in str(call)]
		self.assertEqual(len(ledger_reads), 2)
		self.assertEqual(get_period(item_code, 12).min_qty_before_reconciliation, 8)

	def test_verify_finds_no_difference_after_random_postings(self):
		for seed in range(4):
			rng = random.Random(seed)
			ops = make_random_ops(rng, 14)
			rng.shuffle(ops)
			item_code = make_item(
				properties={"valuation_method": rng.choice(("FIFO", "Moving Average"))}
			).name
			with (
				self.change_settings("Stock Settings", {"allow_negative_stock": 1}),
				self.change_settings("Stock Reposting Settings", PERIOD_ON),
			):
				docs = {}
				for op in ops:
					docs[op[3]] = post_op(op, item_code, docs)

			self.assertEqual(verify_period_balances(item_code), [], f"seed {seed}")

	def test_negative_stock_check_matches_ledger_check_for_fuzz_scenarios(self):
		later_entry_refusals = 0
		for seed in range(4):
			outcomes = []
			for settings in (PERIOD_OFF, PERIOD_ON):
				rng = random.Random(seed)
				ops = make_random_ops(rng, 16)
				rng.shuffle(ops)
				ops.insert(0, ("R", 30, 100, -1, 0))
				item_code = make_item(properties={"valuation_method": "FIFO"}).name
				with (
					self.change_settings("Stock Settings", NEGATIVE_STOCK_OFF),
					self.change_settings("Stock Reposting Settings", settings),
				):
					outcomes.append(self.post_and_collect_outcomes(ops, item_code))
					outcomes[-1].append(get_ledger(item_code))

			self.assertEqual(outcomes[0], outcomes[1], f"seed {seed}")
			later_entry_refusals += sum(" on " in outcome for outcome in outcomes[0][:-1])

		self.assertTrue(later_entry_refusals)

	def post_and_collect_outcomes(self, ops, item_code):
		docs, outcomes = {}, []
		for op in ops:
			frappe.db.savepoint("period_fuzz")
			try:
				docs[op[3]] = post_op(op, item_code, docs)
				outcomes.append("ok")
			except NegativeStockError as error:
				frappe.db.rollback(save_point="period_fuzz")
				frappe.local.message_log = []
				outcomes.append(str(error).replace(item_code, "ITEM").split(" for ")[0])

		return [outcome for outcome in outcomes if outcome]

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 1})
	@ERPNextTestSuite.change_settings("Stock Reposting Settings", PERIOD_ON)
	def test_batch_period_balances_match_bundle_totals(self):
		item_code, batches = make_batch_item()
		for month, day, batch_no, qty in ((11, 3, 0, 10), (12, 1, 1, 6), (10, 5, 1, 4), (11, 20, 0, -3)):
			kwargs = {"target": WAREHOUSE, "basic_rate": 50 + day} if qty > 0 else {"source": WAREHOUSE}
			self.post(month, day, item_code, qty=abs(qty), batch_no=batches[batch_no], **kwargs)
		issue = self.post(12, 15, item_code, source=WAREHOUSE, qty=2, batch_no=batches[1])
		issue.cancel()

		self.assertEqual(verify_period_balances(item_code), [])
		entry = frappe.qb.DocType("Serial and Batch Entry")
		for batch_no in batches:
			total = (
				frappe.qb.from_(entry)
				.select(Sum(entry.qty))
				.where((entry.batch_no == batch_no) & (entry.docstatus == 1) & (entry.is_cancelled == 0))
				.run()[0][0]
			)
			closing = frappe.get_all(
				"Stock Period Balance",
				filters={"batch_no": batch_no, "warehouse": WAREHOUSE},
				pluck="closing_qty",
				order_by="period_start desc",
				limit=1,
			)[0]
			self.assertEqual(closing, total)

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", PERIOD_ON)
	def test_back_dated_batch_receipt_shift_stops_at_a_later_reconciliation_of_its_batch(self):
		item_code, (batch_a, batch_b) = make_batch_item()
		for batch_no in (batch_a, batch_b):
			self.post(10, 10, item_code, target=WAREHOUSE, qty=10, basic_rate=100, batch_no=batch_no)
		self.reconcile(11, 5, item_code, batch_b, 4)
		self.post(11, 15, item_code, source=WAREHOUSE, qty=4, batch_no=batch_b)
		self.post(11, 25, item_code, source=WAREHOUSE, qty=1, batch_no=batch_a)
		reconciliation = self.reconcile(12, 5, item_code, batch_a, 3)
		self.post(12, 20, item_code, target=WAREHOUSE, qty=1, basic_rate=100, batch_no=batch_b)

		shifts = []
		with (
			patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}),
			patch.object(stock_ledger, "get_qty_shift", side_effect=get_shift_with_ledger_walk(shifts)),
			patch.object(FutureQtyShift, "PAGE_SIZE", 2),
			patch.object(BundleFutureTransactions, "check_future_entries_exists"),
		):
			self.post(10, 15, item_code, target=WAREHOUSE, qty=5, basic_rate=90, batch_no=batch_a)

		(walk, shift), *_ = shifts
		self.assertIsInstance(shift, PeriodQtyShift)
		self.assertEqual(get_shift_result(shift), get_shift_result(walk))
		self.assertEqual(get_shift_result(shift), (reconciliation.name, None, True))
		self.assertEqual(verify_period_balances(item_code), [])

	def test_batch_negative_stock_check_matches_ledger_check_for_fuzz_scenarios(self):
		for seed in range(3):
			outcomes = []
			for settings in (PERIOD_OFF, PERIOD_ON):
				rng = random.Random(seed)
				ops = make_random_ops(rng, 14)
				rng.shuffle(ops)
				ops[:0] = [("R", 20, 100, -2, 0), ("R", 20, 100, -1, 0)]
				item_code, batches = make_batch_item()
				with (
					self.change_settings("Stock Settings", NEGATIVE_STOCK_OFF),
					self.change_settings("Stock Reposting Settings", settings),
				):
					outcomes.append(self.post_and_collect_batch_outcomes(ops, item_code, batches))
					outcomes[-1].append(get_ledger(item_code))

				if settings == PERIOD_ON:
					self.assertEqual(verify_period_balances(item_code), [], f"seed {seed}")

			self.assertEqual(outcomes[0], outcomes[1], f"seed {seed}")

	def post_and_collect_batch_outcomes(self, ops, item_code, batches):
		docs, outcomes = {}, []
		for op in ops:
			frappe.db.savepoint("batch_period_fuzz")
			try:
				docs[op[3]] = post_batch_op(op, item_code, batches, docs)
				outcomes.append("ok")
			except frappe.ValidationError as error:
				frappe.db.rollback(save_point="batch_period_fuzz")
				frappe.local.message_log = []
				message = str(error).replace(batches[0], "BATCH-0").replace(batches[1], "BATCH-1")
				message = message.replace(item_code, "ITEM")
				outcomes.append(f"{type(error).__name__}: {message.split(' for ')[0]}")

		return outcomes

	def reconcile(self, month, day, item_code, batch_no, qty):
		return create_stock_reconciliation(
			item_code=item_code,
			warehouse=WAREHOUSE,
			batch_no=batch_no,
			qty=qty,
			rate=100,
			reconcile_all_serial_batch=0,
			posting_date=get_date(month, day),
			posting_time="10:00:00",
		)

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", PERIOD_ON)
	def test_batch_min_qty_counts_a_serial_receipt_once_per_bundle(self):
		item_code = make_item(
			properties={
				"has_serial_no": 1,
				"serial_no_series": "TPB-SB-.####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TPB-SBB-.####",
			}
		).name
		make_stock_entry(item_code=item_code, target=WAREHOUSE, qty=2, basic_rate=100)

		min_qty = frappe.get_all(
			"Stock Period Balance",
			filters={"item_code": item_code, "warehouse": WAREHOUSE, "batch_no": ("!=", "")},
			pluck="min_qty",
		)
		self.assertEqual(min_qty, [2])
		self.assertEqual(verify_period_balances(item_code), [])

	@ERPNextTestSuite.change_settings("Stock Settings", NEGATIVE_STOCK_OFF)
	@ERPNextTestSuite.change_settings("Stock Reposting Settings", PERIOD_ON)
	def test_dimension_period_balances_match_ledger_and_check_negative_stock(self):
		from erpnext.stock.doctype.stock_ledger_entry.stock_ledger_entry import (
			InventoryDimensionNegativeStockError,
		)

		dimension = self.get_negative_stock_dimension()
		item_code = make_item().name
		plants = [self.make_plant(index) for index in range(2)]

		def post(month, day, plant, qty):
			entry = make_stock_entry(
				item_code=item_code,
				qty=abs(qty),
				posting_date=get_date(month, day),
				posting_time="10:00:00",
				do_not_submit=True,
				**({"target": WAREHOUSE, "basic_rate": 10} if qty > 0 else {"source": WAREHOUSE}),
			)
			fieldname = dimension.source_fieldname
			entry.items[0].set(f"to_{fieldname}" if qty > 0 else fieldname, plant)
			entry.submit()
			return entry

		post(10, 5, plants[0], 5)
		post(11, 5, plants[1], 7)
		post(12, 5, plants[0], -2)
		post(10, 20, plants[1], 1)
		frappe.db.savepoint("dimension_check")
		with self.assertRaises(InventoryDimensionNegativeStockError):
			post(11, 10, plants[0], -4)
		frappe.db.rollback(save_point="dimension_check")

		post(11, 10, plants[0], -3)
		self.assertEqual(verify_period_balances(item_code), [])
		closing = frappe.get_all(
			"Stock Period Balance",
			filters={"item_code": item_code, "warehouse": WAREHOUSE, "inventory_dimension_key": ("!=", "")},
			fields=["inventory_dimension_key", "closing_qty"],
			order_by="period_start",
		)
		latest = {row.inventory_dimension_key: row.closing_qty for row in closing}
		self.assertEqual(sorted(latest.values()), [0, 8])

	@ERPNextTestSuite.change_settings("Stock Settings", NEGATIVE_STOCK_OFF)
	@ERPNextTestSuite.change_settings("Stock Reposting Settings", PERIOD_ON)
	def test_batch_and_dimension_rows_do_not_add_to_item_warehouse_balance(self):
		fieldname = self.get_negative_stock_dimension().source_fieldname
		item_code = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 0, "valuation_method": "FIFO"}
		).name
		batches = [
			frappe.get_doc({"doctype": "Batch", "item": item_code, "batch_id": f"{item_code}-{index}"})
			.insert()
			.name
			for index in range(2)
		]
		plant = self.make_plant(0)
		for month, batch_no, qty, plant_of_row in ((10, 0, 10, plant), (10, 1, 5, None), (11, 0, -4, plant)):
			kwargs = {"target": WAREHOUSE, "basic_rate": 100} if qty > 0 else {"source": WAREHOUSE}
			entry = self.post(
				month, 5, item_code, qty=abs(qty), batch_no=batches[batch_no], do_not_submit=True, **kwargs
			)
			entry.items[0].set(f"to_{fieldname}" if qty > 0 else fieldname, plant_of_row)
			entry.submit()
		self.post(12, 5, item_code, target=WAREHOUSE, qty=3, basic_rate=100, batch_no=batches[1])

		rows = frappe.get_all(
			"Stock Period Balance",
			filters={"item_code": item_code, "warehouse": WAREHOUSE},
			fields=["batch_no", "inventory_dimension_key", "period_start", "closing_qty"],
			order_by="period_start",
		)
		kinds = {(row.batch_no, bool(row.inventory_dimension_key)) for row in rows}
		self.assertEqual(kinds, {("", False), (batches[0], False), (batches[1], False), ("", True)})
		totals = [row.closing_qty for row in rows if not row.batch_no and not row.inventory_dimension_key]
		self.assertEqual(totals, [15, 11, 14])
		self.assertEqual([row.closing_qty for row in get_stored_periods(item_code, WAREHOUSE)], totals)

		point = get_point(get_date(12, 31))
		self.assertEqual(get_balance(item_code, WAREHOUSE, point, from_ledger=True).qty, 14)
		self.assertEqual(
			get_openings_from_periods([(item_code, WAREHOUSE)], point)[(item_code, WAREHOUSE)].qty, 14
		)
		self.assertEqual(
			get_last_periods([(item_code, WAREHOUSE)], get_date(12, 1))[(item_code, WAREHOUSE)].closing_qty,
			11,
		)
		self.assertEqual(verify_period_balances(item_code), [])

	def get_negative_stock_dimension(self):
		dimension = frappe.get_doc("Inventory Dimension", "ID-Plant")
		dimension.db_set("validate_negative_stock", 1)
		frappe.clear_cache(doctype="Inventory Dimension")
		self.addCleanup(frappe.clear_cache, doctype="Inventory Dimension")
		return dimension

	def make_plant(self, index):
		name = f"Period Plant {index}"
		if not frappe.db.exists("Plant", name):
			frappe.get_doc({"doctype": "Plant", "plant_name": name}).insert()
		return name

	def test_fill_job_builds_periods_and_marks_them_filled(self):
		item_code, _docs = self.make_worked_example()
		with self.change_settings("Stock Reposting Settings", PERIOD_OFF):
			with patch.object(frappe, "enqueue") as enqueue:
				enqueue_period_balance_fill()
			self.assertEqual(
				enqueue.call_args.args[0], "erpnext.stock.period_balance.fill.fill_period_balances"
			)

			fill_period_balances(batch_size=1)
			self.assertEqual(verify_period_balances(item_code), [])
			self.assertEqual(get_period(item_code, 12).closing_qty, 1)
			self.assertTrue(
				frappe.db.get_single_value("Stock Reposting Settings", "period_balance_filled_on")
			)

			with patch.object(frappe, "enqueue") as enqueue:
				enqueue_period_balance_fill()
			self.assertFalse(enqueue.called)


def get_shift_with_ledger_walk(shifts):
	original = stock_ledger.get_qty_shift

	def get_shift(args, qty_shift):
		walk = FutureQtyShift(frappe._dict(args), qty_shift)
		walk.run()
		shifts.append((walk, original(args, qty_shift)))
		return shifts[-1][1]

	return get_shift


def get_shift_result(shift):
	first_negative = shift.first_negative[0].voucher_no if shift.first_negative else None
	return (shift.reco.voucher_no if shift.reco else None, first_negative, shift.has_later_entries)
