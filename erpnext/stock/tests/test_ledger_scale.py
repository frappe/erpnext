from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.tests.test_utils import StockTestMixin
from erpnext.tests.utils import ERPNextTestSuite, get_query_texts

WAREHOUSE = "_Test Warehouse - _TC"


def get_ledger_queries(queries, marker="`tabStock Ledger Entry`"):
	return [query for query in get_query_texts(queries) if marker in query]


class TestLedgerScale(ERPNextTestSuite, StockTestMixin):
	def test_last_transaction_lookup_reads_one_row_from_the_ledger_index(self):
		item = make_item().name
		make_stock_entry(item_code=item, target=WAREHOUSE, qty=1, rate=10)
		latest = make_stock_entry(item_code=item, target=WAREHOUSE, qty=1, rate=10)
		sle = frappe.get_last_doc("Stock Ledger Entry", filters={"voucher_no": latest.name})

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			self.assertEqual(sle.get_last_transaction_datetime(), sle.posting_datetime)

		(query,) = get_ledger_queries(queries)
		self.assertNotIn("MAX(", query.upper())
		self.assertIn("ORDER BY `posting_datetime` DESC LIMIT 1", query)

	def test_locking_future_check_stops_at_the_first_later_entry(self):
		from erpnext.controllers.stock_controller import future_sle_exists

		item = make_item().name
		for _ in range(3):
			make_stock_entry(item_code=item, target=WAREHOUSE, qty=1, rate=10)

		args = frappe._dict(
			voucher_type="Stock Entry",
			voucher_no="_Test Missing Entry",
			posting_date=add_days(today(), -1),
			posting_time="00:00:00",
		)
		sl_entries = [frappe._dict(item_code=item, warehouse=WAREHOUSE)]

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			self.assertTrue(future_sle_exists(args, sl_entries, for_update=True))

		(query,) = (query for query in get_ledger_queries(queries) if "FOR UPDATE" in query)
		self.assertNotIn("COUNT(", query.upper())
		self.assertIn("LIMIT 1 FOR UPDATE", query)

	def test_engine_and_audit_share_the_float_precision_fallback(self):
		from erpnext.stock.stock_ledger import is_negative_with_precision, update_entries_after
		from erpnext.stock.stock_ledger_audit import StockLedgerAudit

		get_default = frappe.db.get_default
		with (
			patch.object(
				frappe.db,
				"get_default",
				side_effect=lambda key, *args, **kwargs: None
				if key == "float_precision"
				else get_default(key, *args, **kwargs),
			),
			patch.object(frappe.db, "get_single_value", return_value=None),
		):
			engine = frappe._dict()
			update_entries_after.set_precision(engine)
			audit = StockLedgerAudit("_Test Company", today())
			shortfall_below_engine_precision = is_negative_with_precision([{"qty_after_transaction": -0.004}])

		self.assertEqual(engine.flt_precision, audit.float_precision)
		self.assertEqual(engine.flt_precision, 3)
		self.assertTrue(shortfall_below_engine_precision)

	def test_moving_average_repost_matches_the_posted_ledger(self):
		from erpnext.controllers.stock_controller import create_repost_item_valuation_entry

		item = make_item(properties={"valuation_method": "Moving Average"}).name
		for days, qty, rate in ((-3, 33, 10), (-2, 20000000, 11.11), (-1, 24, 13)):
			last = make_stock_entry(
				item_code=item, target=WAREHOUSE, qty=qty, rate=rate, posting_date=add_days(today(), days)
			)

		fields = ["stock_value", "valuation_rate", "stock_queue"]
		filters = {"voucher_no": last.name, "is_cancelled": 0}
		posted = frappe.db.get_value("Stock Ledger Entry", filters, fields, as_dict=True)

		create_repost_item_valuation_entry(
			{
				"based_on": "Item and Warehouse",
				"item_code": item,
				"warehouse": WAREHOUSE,
				"posting_date": add_days(today(), -4),
				"posting_time": "00:00:00",
				"company": "_Test Company",
			}
		)

		self.assertEqual(frappe.db.get_value("Stock Ledger Entry", filters, fields, as_dict=True), posted)

	@ERPNextTestSuite.change_settings("Stock Settings", {"bin_lock_wait_in_web_request": 1})
	def test_web_request_stops_waiting_for_a_busy_bin(self):
		import threading

		from erpnext.stock.tests.test_utils import hold_bin_lock
		from erpnext.stock.utils import ItemsBusyError, get_or_make_bin, lock_bins

		if frappe.db.db_type != "mariadb":
			return

		item_warehouse = ("_Test Item", WAREHOUSE)
		if not frappe.db.exists("Bin", {"item_code": item_warehouse[0], "warehouse": item_warehouse[1]}):
			bin_name = get_or_make_bin(*item_warehouse)
			frappe.db.commit()  # nosemgrep
			self.addCleanup(frappe.db.commit)  # nosemgrep
			self.addCleanup(frappe.db.delete, "Bin", bin_name)

		locked = threading.Event()
		thread = threading.Thread(
			target=hold_bin_lock,
			args=(
				frappe.local.site,
				frappe.local.sites_path,
				get_or_make_bin(*item_warehouse),
				frappe.db._conn.thread_id(),
				locked,
			),
		)
		thread.start()
		self.assertTrue(locked.wait(30))

		try:
			with patch.object(frappe.local, "request", object(), create=True):
				self.assertRaises(ItemsBusyError, lock_bins, [item_warehouse])
		finally:
			thread.join()

	def test_to_rename_index_patch_skips_tables_without_the_index(self):
		from erpnext.patches.v17_0 import drop_to_rename_index_from_ledgers as patch_module

		with (
			patch.object(frappe.db, "has_index", return_value=False),
			patch.object(frappe.db, "sql_ddl") as ddl,
		):
			patch_module.execute()

		ddl.assert_not_called()

	def test_to_rename_index_patch_logs_the_statement_after_three_lock_timeouts(self):
		from erpnext.patches.v17_0 import drop_to_rename_index_from_ledgers as patch_module

		with (
			patch.object(frappe.db, "has_index", side_effect=lambda table, index: table == "tabGL Entry"),
			patch.object(frappe.db, "sql_ddl", side_effect=frappe.QueryTimeoutError) as ddl,
			patch.object(frappe.db, "rollback"),
			patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries,
			patch.object(frappe, "log_error") as log_error,
		):
			patch_module.execute()

		self.assertEqual(ddl.call_count, 3)
		self.assertIn("SET SESSION lock_wait_timeout = 10", get_query_texts(queries))
		self.assertIn("DROP INDEX `to_rename`", log_error.call_args.kwargs["message"])

	def test_back_dated_shift_updates_later_entries_by_name_and_stops_at_the_reco(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.stock_ledger import FutureQtyShift

		item = make_item().name
		receipts = [
			make_stock_entry(
				item_code=item, target=WAREHOUSE, qty=1, rate=10, posting_date=add_days(today(), days)
			)
			for days in (-10, -9, -8)
		]
		reco = create_stock_reconciliation(
			item_code=item, warehouse=WAREHOUSE, qty=10, rate=10, posting_date=add_days(today(), -7)
		)
		after_reco = make_stock_entry(
			item_code=item, target=WAREHOUSE, qty=1, rate=10, posting_date=add_days(today(), -6)
		)

		with (
			patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}),
			patch.object(FutureQtyShift, "PAGE_SIZE", 2),
			patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries,
		):
			make_stock_entry(
				item_code=item, target=WAREHOUSE, qty=5, rate=10, posting_date=add_days(today(), -11)
			)

		shifts = [
			query
			for query in get_ledger_queries(queries)
			if "`qty_after_transaction`=`qty_after_transaction`+" in query
		]
		self.assertEqual(len(shifts), 2)
		self.assertTrue(all("`name` IN (" in query for query in shifts))
		self.assertFalse([q for q in get_ledger_queries(queries) if "`qty_after_transaction`<0" in q])

		def get_qty(voucher):
			return frappe.db.get_value(
				"Stock Ledger Entry", {"voucher_no": voucher.name, "is_cancelled": 0}, "qty_after_transaction"
			)

		self.assertEqual([get_qty(doc) for doc in receipts], [6, 7, 8])
		self.assertEqual(get_qty(reco), 10)
		self.assertEqual(get_qty(after_reco), 11)

	def test_back_dated_issue_names_the_first_entry_it_leaves_negative(self):
		from erpnext.stock.stock_ledger import FutureQtyShift, NegativeStockError

		item = make_item().name
		make_stock_entry(item_code=item, target=WAREHOUSE, qty=3, rate=10, posting_date=add_days(today(), -9))
		issues = [
			make_stock_entry(item_code=item, source=WAREHOUSE, qty=1, posting_date=add_days(today(), days))
			for days in (-5, -4, -3)
		]

		with patch.object(FutureQtyShift, "PAGE_SIZE", 2):
			self.assertRaisesRegex(
				NegativeStockError,
				issues[2].name,
				make_stock_entry,
				item_code=item,
				source=WAREHOUSE,
				qty=1,
				posting_date=add_days(today(), -8),
			)

	def test_repost_does_not_rewrite_unchanged_entries(self):
		from erpnext.controllers.stock_controller import create_repost_item_valuation_entry

		item = make_item().name
		for days in (-3, -2, -1):
			make_stock_entry(
				item_code=item, target=WAREHOUSE, qty=1, rate=10, posting_date=add_days(today(), days)
			)

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			create_repost_item_valuation_entry(
				{
					"based_on": "Item and Warehouse",
					"item_code": item,
					"warehouse": WAREHOUSE,
					"posting_date": add_days(today(), -4),
					"posting_time": "00:00:00",
					"company": "_Test Company",
				}
			)

		self.assertFalse(
			[q for q in get_ledger_queries(queries) if q.startswith("UPDATE `tabStock Ledger Entry`")]
		)

	def test_repost_corrects_stale_voucher_rates_of_unchanged_entries(self):
		from erpnext.controllers.stock_controller import create_repost_item_valuation_entry
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = make_item().name
		make_stock_entry(
			item_code=item, target=WAREHOUSE, qty=10, rate=100, posting_date=add_days(today(), -5)
		)
		issue = make_stock_entry(item_code=item, source=WAREHOUSE, qty=2, posting_date=add_days(today(), -3))
		note = create_delivery_note(
			item_code=item, warehouse=WAREHOUSE, qty=1, rate=500, posting_date=add_days(today(), -2)
		)
		frappe.db.set_value("Stock Entry Detail", issue.items[0].name, "basic_rate", 55)
		frappe.db.set_value("Delivery Note Item", note.items[0].name, "incoming_rate", 77)

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			create_repost_item_valuation_entry(
				{
					"based_on": "Item and Warehouse",
					"item_code": item,
					"warehouse": WAREHOUSE,
					"posting_date": add_days(today(), -4),
					"posting_time": "00:00:00",
					"company": "_Test Company",
				}
			)

		self.assertEqual(frappe.db.get_value("Stock Entry Detail", issue.items[0].name, "basic_rate"), 100)
		self.assertEqual(frappe.db.get_value("Delivery Note Item", note.items[0].name, "incoming_rate"), 100)
		self.assertFalse(
			[q for q in get_ledger_queries(queries) if q.startswith("UPDATE `tabStock Ledger Entry`")]
		)
		rate_reads = get_ledger_queries(queries, "`tabStock Entry Detail`")
		self.assertEqual(len([q for q in rate_reads if q.startswith("SELECT") and " IN (" in q]), 1)

	def test_repost_writes_changed_sales_entries_in_one_statement(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost

		item = make_item(properties={"valuation_method": "FIFO"}).name
		make_purchase_receipt(
			item_code=item, warehouse=WAREHOUSE, qty=10, rate=10, posting_date=add_days(today(), -10)
		)
		notes = [
			create_delivery_note(
				item_code=item, warehouse=WAREHOUSE, qty=1, rate=50, posting_date=add_days(today(), days)
			)
			for days in (-5, -4, -3, -2)
		]

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			make_purchase_receipt(
				item_code=item, warehouse=WAREHOUSE, qty=10, rate=20, posting_date=add_days(today(), -12)
			)

		riv = frappe.get_last_doc("Repost Item Valuation")
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			repost(riv)

		updates = [q for q in get_ledger_queries(queries) if q.startswith("UPDATE `tabStock Ledger Entry`")]
		self.assertEqual(len(updates), 1)
		for note in notes:
			self.assertEqual(
				frappe.db.get_value(
					"Stock Ledger Entry",
					{"voucher_no": note.name, "is_cancelled": 0},
					"stock_value_difference",
				),
				-20,
			)
			self.assertEqual(
				frappe.db.get_value("Delivery Note Item", {"parent": note.name}, "incoming_rate"), 20
			)

	def test_repost_queue_reads_later_entries_in_pages(self):
		import erpnext.stock.stock_ledger as stock_ledger

		item = make_item(properties={"valuation_method": "FIFO"}).name
		make_stock_entry(
			item_code=item, target=WAREHOUSE, qty=10, rate=10, posting_date=add_days(today(), -9)
		)
		issues = [
			make_stock_entry(item_code=item, source=WAREHOUSE, qty=1, posting_date=add_days(today(), days))
			for days in (-8, -7, -6, -5, -4)
		]

		largest_page = []
		get_next_page = stock_ledger.LaterEntryPages.get_next_page

		def record_page(pages):
			page = get_next_page(pages)
			largest_page.append(len(page))
			return page

		with (
			patch.object(stock_ledger, "REPOST_QUEUE_PAGE_SIZE", 2),
			patch.object(stock_ledger.LaterEntryPages, "get_next_page", record_page),
		):
			make_stock_entry(
				item_code=item, target=WAREHOUSE, qty=10, rate=20, posting_date=add_days(today(), -10)
			)

		self.assertEqual(max(largest_page), 2)
		self.assertEqual(
			[
				frappe.db.get_value(
					"Stock Ledger Entry",
					{"voucher_no": issue.name, "is_cancelled": 0},
					"stock_value_difference",
				)
				for issue in issues
			],
			[-20] * 5,
		)

	def test_gl_repost_covers_only_vouchers_whose_stock_value_changed(self):
		import erpnext.stock.doctype.repost_item_valuation.repost_item_valuation as riv_module

		warehouse = "Stores - TCP1"
		item = make_item(properties={"valuation_method": "FIFO"}).name

		def post(days, **kwargs):
			return make_stock_entry(
				item_code=item,
				posting_date=add_days(today(), days),
				expense_account="Stock Adjustment - TCP1",
				**kwargs,
			)

		post(-10, target=warehouse, qty=10, rate=10)
		issue = post(-5, source=warehouse, qty=1)
		post(-3, target=warehouse, qty=5, rate=10)
		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			back_dated = post(-12, target=warehouse, qty=10, rate=20)

		riv = frappe.get_last_doc("Repost Item Valuation")
		with patch.object(riv_module, "repost_gl_entries") as repost_gl_entries:
			riv_module.repost(riv)

		vouchers = repost_gl_entries.call_args.args[1]
		self.assertEqual(
			sorted(vouchers), sorted([("Stock Entry", back_dated.name), ("Stock Entry", issue.name)])
		)

	def make_queued_repost(self):
		from erpnext.controllers.stock_controller import create_repost_item_valuation_entry

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			create_repost_item_valuation_entry(
				{
					"based_on": "Item and Warehouse",
					"item_code": make_item().name,
					"warehouse": WAREHOUSE,
					"posting_date": today(),
					"posting_time": "00:00:00",
					"company": "_Test Company",
				}
			)

		return frappe.get_last_doc("Repost Item Valuation")

	def test_repost_checkpoint_saves_affected_vouchers_as_rows(self):
		from erpnext.stock.stock_ledger import (
			get_affected_transactions,
			get_reposting_data,
			update_args_in_repost_item_valuation,
		)

		riv = self.make_queued_repost()
		update_args_in_repost_item_valuation(riv, 0, [], {("Stock Entry", "A")})
		update_args_in_repost_item_valuation(riv, 0, [], {("Stock Entry", "A"), ("Stock Entry", "B")})

		rows = frappe.get_all(
			"Repost Affected Voucher",
			{"repost_item_valuation": riv.name},
			pluck="voucher_no",
			order_by="name",
		)
		self.assertEqual(rows, ["A", "B"])
		self.assertNotIn("repost_affected_transaction", get_reposting_data(riv.reposting_data_file))
		self.assertEqual(
			get_affected_transactions(frappe.get_doc("Repost Item Valuation", riv.name)),
			{("Stock Entry", "A"), ("Stock Entry", "B")},
		)

	def test_repost_with_a_legacy_file_keeps_affected_vouchers_in_the_file(self):
		from erpnext.stock.stock_ledger import (
			get_affected_transactions,
			get_reposting_data,
			update_args_in_repost_item_valuation,
			write_reposting_data_file,
		)

		riv = self.make_queued_repost()
		riv.db_set(
			"reposting_data_file",
			write_reposting_data_file(riv, {"repost_affected_transaction": [["Stock Entry", "A"]]}),
		)

		resumed = frappe.get_doc("Repost Item Valuation", riv.name)
		update_args_in_repost_item_valuation(resumed, 0, [], {("Stock Entry", "A"), ("Stock Entry", "B")})

		self.assertFalse(frappe.db.exists("Repost Affected Voucher", {"repost_item_valuation": riv.name}))
		self.assertEqual(
			sorted(map(tuple, get_reposting_data(resumed.reposting_data_file).repost_affected_transaction)),
			[("Stock Entry", "A"), ("Stock Entry", "B")],
		)
		self.assertEqual(get_affected_transactions(resumed), {("Stock Entry", "A"), ("Stock Entry", "B")})

	def test_affected_voucher_rows_are_cleared_after_the_repost_is_old(self):
		from erpnext.stock.doctype.repost_affected_voucher.repost_affected_voucher import (
			RepostAffectedVoucher,
			save_affected_vouchers,
		)

		riv = self.make_queued_repost()
		save_affected_vouchers(riv.name, [("Stock Entry", "A")])
		riv.db_set({"status": "Completed", "modified": add_days(today(), -31)}, update_modified=False)

		RepostAffectedVoucher.clear_old_logs()

		self.assertFalse(frappe.db.exists("Repost Affected Voucher", {"repost_item_valuation": riv.name}))

	def test_repost_walk_waits_for_another_walk_of_the_item_warehouse(self):
		import threading

		import erpnext.stock.stock_ledger as stock_ledger

		if frappe.db.db_type != "mariadb":
			return

		item = make_item().name
		make_stock_entry(item_code=item, target=WAREHOUSE, qty=1, rate=10, posting_date=add_days(today(), -2))
		locked, release = threading.Event(), threading.Event()
		thread = threading.Thread(
			target=hold_walk_lock,
			args=(
				frappe.local.site,
				frappe.local.sites_path,
				f"stock_walk::{item}::{WAREHOUSE}",
				locked,
				release,
			),
		)
		thread.start()
		self.assertTrue(locked.wait(30))

		try:
			with patch.object(stock_ledger, "REPOST_WALK_LOCK_TIMEOUT", 1):
				self.assertRaises(
					frappe.QueryTimeoutError,
					stock_ledger.update_entries_after,
					{
						"item_code": item,
						"warehouse": WAREHOUSE,
						"posting_date": add_days(today(), -3),
						"posting_time": "00:00:00",
					},
				)
		finally:
			release.set()
			thread.join()

	def get_bin_lock_position(self, doc):
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			doc.submit()

		texts = get_query_texts(queries)
		bin_lock = next(i for i, q in enumerate(texts) if "FROM `tabBin`" in q and "FOR UPDATE" in q)
		parent_update = next(i for i, q in enumerate(texts) if q.startswith(f"UPDATE `tab{doc.doctype}` SET"))
		return bin_lock, parent_update

	def test_plain_delivery_note_locks_bins_after_validate(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = make_item().name
		make_stock_entry(item_code=item, target=WAREHOUSE, qty=5, rate=10)
		note = create_delivery_note(item_code=item, warehouse=WAREHOUSE, qty=1, rate=50, do_not_submit=True)

		bin_lock, parent_update = self.get_bin_lock_position(note)

		self.assertGreater(bin_lock, parent_update)

	def test_batch_delivery_note_locks_bins_before_validate(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "LSB-.#####"}
		).name
		make_stock_entry(item_code=item, target=WAREHOUSE, qty=5, rate=10)
		note = create_delivery_note(item_code=item, warehouse=WAREHOUSE, qty=1, rate=50, do_not_submit=True)

		bin_lock, parent_update = self.get_bin_lock_position(note)

		self.assertLess(bin_lock, parent_update)

	def post_voucher(self, purpose, rows, **kwargs):
		entry = make_stock_entry(
			item_code=rows[0][0], qty=rows[0][1], rate=rows[0][2], purpose=purpose, do_not_save=True, **kwargs
		)
		entry.items = entry.items[:1]
		for item_code, qty, rate in rows[1:]:
			entry.append(
				"items", {**entry.items[0].as_dict(), "name": None, "item_code": item_code, "qty": qty}
			)
			entry.items[-1].update({"basic_rate": rate, "transfer_qty": qty})
		entry.insert()
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			entry.submit()
		return entry, queries

	def post_receipt_and_issue(self):
		fifo = make_item(properties={"valuation_method": "FIFO"}).name
		average = make_item(properties={"valuation_method": "Moving Average"}).name
		queries = self.post_voucher(
			"Material Receipt",
			[(fifo, 7, 10.33), (average, 3, 11.11), (fifo, 5, 13.7)],
			to_warehouse=WAREHOUSE,
		)[1]
		self.post_voucher(
			"Material Issue", [(fifo, 9, 0), (average, 2, 0), (average, 1, 0)], from_warehouse=WAREHOUSE
		)
		ledger = frappe.get_all(
			"Stock Ledger Entry",
			filters={"item_code": ("in", [fifo, average])},
			fields=[
				"actual_qty",
				"incoming_rate",
				"outgoing_rate",
				"valuation_rate",
				"qty_after_transaction",
				"stock_value",
				"stock_value_difference",
				"stock_queue",
			],
			order_by="posting_datetime, creation",
		)
		bins = frappe.get_all(
			"Bin",
			filters={"item_code": ("in", [fifo, average])},
			fields=["actual_qty", "stock_value", "valuation_rate", "projected_qty"],
			order_by="actual_qty",
		)
		return ledger, bins, queries

	def test_bulk_posting_matches_the_row_by_row_ledger(self):
		row_by_row = self.post_receipt_and_issue()

		with self.change_settings("Stock Settings", {"insert_ledger_entries_in_bulk": 1}):
			bulk = self.post_receipt_and_issue()

		self.assertEqual(bulk[0], row_by_row[0])
		self.assertEqual(bulk[1], row_by_row[1])

	def test_bulk_posting_inserts_a_voucher_in_one_statement(self):
		with self.change_settings("Stock Settings", {"insert_ledger_entries_in_bulk": 1}):
			queries = self.post_receipt_and_issue()[2]

		self.assertEqual(len(get_ledger_queries(queries, "INSERT INTO `tabStock Ledger Entry`")), 1)
		self.assertEqual(len(get_ledger_queries(queries, "UPDATE `tabBin` SET")), 2)

	def test_bulk_posting_still_blocks_negative_stock(self):
		item = make_item().name
		self.post_voucher("Material Receipt", [(item, 2, 10)], to_warehouse=WAREHOUSE)

		with self.change_settings("Stock Settings", {"insert_ledger_entries_in_bulk": 1}):
			self.assertRaises(
				frappe.ValidationError,
				self.post_voucher,
				"Material Issue",
				[(item, 1, 0), (item, 2, 0)],
				from_warehouse=WAREHOUSE,
			)

	def test_back_dated_voucher_posts_row_by_row_with_bulk_posting_on(self):
		item = make_item().name
		self.post_voucher("Material Receipt", [(item, 5, 10)], to_warehouse=WAREHOUSE)

		with self.change_settings("Stock Settings", {"insert_ledger_entries_in_bulk": 1}):
			queries = self.post_voucher(
				"Material Receipt",
				[(item, 1, 10), (item, 2, 10)],
				to_warehouse=WAREHOUSE,
				posting_date=add_days(today(), -2),
			)[1]

		self.assertEqual(len(get_ledger_queries(queries, "INSERT INTO `tabStock Ledger Entry`")), 2)


def hold_walk_lock(site, sites_path, key, locked, release):
	frappe.init(site, sites_path=sites_path)
	frappe.connect()
	try:
		with frappe.db.advisory_lock(key):
			locked.set()
			release.wait(30)
	finally:
		frappe.destroy()
