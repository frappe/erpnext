# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt


import gzip
from unittest.mock import MagicMock, call, patch

import frappe
from frappe.utils import add_days, add_to_date, flt, get_datetime, now, nowdate, today

from erpnext.accounts import utils as accounts_utils
from erpnext.accounts.doctype.accounting_period.accounting_period import ClosedAccountingPeriod
from erpnext.accounts.doctype.accounting_period.test_accounting_period import create_accounting_period
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.utils import repost_gle_for_stock_vouchers
from erpnext.controllers.stock_controller import create_item_wise_repost_entries
from erpnext.stock import stock_ledger
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import (
	REPOSTING_JOB_ID_PREFIX,
	enqueue_reposting_entry,
	execute_reposting_entry,
	in_configured_timeslot,
	mark_covered_transaction_reposts,
	notify_error_to_stock_managers,
	repost,
	run_parallel_reposting,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_ledger_entry.stock_ledger_entry import StockFreezeError
from erpnext.stock.stock_ledger import update_entries_after
from erpnext.stock.tests.test_utils import StockTestMixin
from erpnext.stock.utils import PendingRepostingError, get_combine_datetime
from erpnext.tests.utils import ERPNextTestSuite


class TestRepostItemValuation(ERPNextTestSuite, StockTestMixin):
	def test_repost_time_slot(self):
		repost_settings = frappe.get_doc("Stock Reposting Settings")

		positive_cases = [
			{"limit_reposting_timeslot": 0},
			{
				"limit_reposting_timeslot": 1,
				"start_time": "18:00:00",
				"end_time": "09:00:00",
				"current_time": "20:00:00",
			},
			{
				"limit_reposting_timeslot": 1,
				"start_time": "09:00:00",
				"end_time": "18:00:00",
				"current_time": "12:00:00",
			},
			{
				"limit_reposting_timeslot": 1,
				"start_time": "23:00:00",
				"end_time": "09:00:00",
				"current_time": "2:00:00",
			},
		]

		for case in positive_cases:
			repost_settings.update(case)
			self.assertTrue(
				in_configured_timeslot(repost_settings, case.get("current_time")),
				msg=f"Exepcted true from : {case}",
			)

		negative_cases = [
			{
				"limit_reposting_timeslot": 1,
				"start_time": "18:00:00",
				"end_time": "09:00:00",
				"current_time": "09:01:00",
			},
			{
				"limit_reposting_timeslot": 1,
				"start_time": "09:00:00",
				"end_time": "18:00:00",
				"current_time": "19:00:00",
			},
			{
				"limit_reposting_timeslot": 1,
				"start_time": "23:00:00",
				"end_time": "09:00:00",
				"current_time": "22:00:00",
			},
		]

		for case in negative_cases:
			repost_settings.update(case)
			self.assertFalse(
				in_configured_timeslot(repost_settings, case.get("current_time")),
				msg=f"Exepcted false from : {case}",
			)

	def make_queued_item_repost(
		self, item_code, posting_date, warehouse="_Test Warehouse - _TC", company="_Test Company"
	):
		repost = frappe.new_doc("Repost Item Valuation")
		repost.update(
			{
				"based_on": "Item and Warehouse",
				"item_code": item_code,
				"warehouse": warehouse,
				"company": company,
				"posting_date": posting_date,
				"posting_time": "00:00:00",
			}
		)
		repost.flags.dont_run_in_test = True
		repost.submit()
		return repost

	def test_later_repost_is_skipped_only_after_a_completed_repost(self):
		from erpnext.stock.doctype.repost_item_valuation import repost_item_valuation as riv_module

		for repost_status, later_repost_status in (
			("Failed", "Queued"),
			("In Progress", "Queued"),
			("Completed", "Skipped"),
		):
			with self.subTest(repost_status=repost_status):
				item_code = make_item(properties={"is_stock_item": 1}).name
				running = self.make_queued_item_repost(item_code, add_days(today(), -10))
				later = self.make_queued_item_repost(item_code, add_days(today(), -5))

				with patch.object(
					riv_module, "repost", side_effect=lambda doc, status=repost_status: doc.set_status(status)
				):
					riv_module._execute_reposting_entry(running.name)

				self.assertEqual(
					frappe.db.get_value("Repost Item Valuation", later.name, "status"), later_repost_status
				)

	def test_accounting_ledger_repost_that_cannot_be_queued_is_logged(self):
		from erpnext.stock.doctype.repost_item_valuation import repost_item_valuation as riv_module

		item_code = make_item(properties={"is_stock_item": 1}).name
		repost = self.make_queued_item_repost(item_code, add_days(today(), -5))

		with patch.object(
			riv_module.RepostItemValuation, "submit", side_effect=frappe.ValidationError("Books are closed")
		):
			riv_module.make_reposting_for_accounting_ledgers(
				[("Stock Entry", "Steel Sheet Receipt")], repost.company, repost
			)

		errors = frappe.get_all(
			"Error Log",
			filters={"reference_doctype": repost.doctype, "reference_name": repost.name},
			pluck="error",
		)
		self.assertEqual(len(errors), 1)
		self.assertIn("Stock Entry Steel Sheet Receipt: Books are closed", errors[0])

	def test_repost_queued_after_start_is_not_skipped(self):
		item_code = make_item(properties={"is_stock_item": 1}).name
		running = self.make_queued_item_repost(item_code, add_days(today(), -18))
		running.flags.repost_started_at = add_to_date(now(), seconds=-60)
		queued_during_run = self.make_queued_item_repost(item_code, add_days(today(), -8))

		running.deduplicate_similar_repost()

		self.assertEqual(
			frappe.db.get_value("Repost Item Valuation", queued_during_run.name, "status"), "Queued"
		)

	def test_resumed_repost_keeps_its_first_start_time(self):
		item_code = make_item(properties={"is_stock_item": 1}).name
		running = self.make_queued_item_repost(item_code, add_days(today(), -18))
		running.flags.repost_started_at = add_to_date(now(), seconds=-60)
		stock_ledger.update_args_in_repost_item_valuation(running, 0, [], set())
		queued_during_run = self.make_queued_item_repost(item_code, add_days(today(), -8))

		running.flags.repost_started_at = None
		repost(running)
		running.deduplicate_similar_repost()

		self.assertEqual(
			frappe.db.get_value("Repost Item Valuation", queued_during_run.name, "status"), "Queued"
		)

	def test_resumed_repost_keeps_the_recreated_ledger(self):
		args = {
			"item_code": make_item().name,
			"rate": 100,
			"posting_date": add_days(today(), -1),
			"posting_time": "10:00:00",
		}
		receipt = make_stock_entry(target="_Test Warehouse - _TC", qty=20, **args)
		make_stock_entry(target="_Test Warehouse - _TC", qty=5, **args)

		riv = self.make_recreate_repost(receipt)
		riv.flags.dont_run_in_test = True
		riv.submit()

		repost_gl_entries = (
			"erpnext.stock.doctype.repost_item_valuation.repost_item_valuation.repost_gl_entries"
		)
		with patch(repost_gl_entries, side_effect=frappe.QueryTimeoutError):
			self.assertRaises(frappe.QueryTimeoutError, repost, riv)

		riv.reload()
		repost(riv)

		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry", {"voucher_no": receipt.name, "is_cancelled": 0}, "qty_after_transaction"
			),
			20,
		)

	def test_cancelling_a_recreated_entry_reverses_its_latest_cost(self):
		item_code = make_item(properties={"valuation_method": "Moving Average"}).name
		warehouse = "_Test Warehouse - _TC"

		def make_entry(days, **args):
			return make_stock_entry(item_code=item_code, posting_date=add_days(today(), days), **args)

		make_entry(-4, target=warehouse, qty=10, rate=100)
		issue = make_entry(-2, source=warehouse, qty=2)
		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			make_entry(-3, target=warehouse, qty=10, rate=300)

		self.make_recreate_repost(issue).submit()
		receipt = make_entry(-1, target=warehouse, qty=1, rate=200)
		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			issue.reload()
			issue.cancel()

		self.assertEqual(
			frappe.db.get_value("Stock Ledger Entry", {"voucher_no": receipt.name}, "stock_value"), 4200
		)

	def test_return_keeps_its_rate_after_its_receipt_is_recreated(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		make_purchase_receipt(item_code=item_code, qty=1, rate=100, posting_date=add_days(today(), -3))
		receipt = make_purchase_receipt(
			item_code=item_code, qty=1, rate=150, posting_date=add_days(today(), -2)
		)
		purchase_return = make_return_doc("Purchase Receipt", receipt.name).submit()

		self.make_recreate_repost(receipt).submit()

		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry", {"voucher_no": purchase_return.name}, "stock_value_difference"
			),
			-150,
		)

	def make_recreate_repost(self, voucher):
		return frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Transaction",
			voucher_type=voucher.doctype,
			voucher_no=voucher.name,
			posting_date=voucher.posting_date,
			posting_time=voucher.posting_time,
			company=voucher.company,
			recreate_stock_ledgers=1,
		)

	def test_dependant_repost_keeps_requests_queued_after_start(self):
		item_code = make_item(properties={"is_stock_item": 1}).name
		running = self.make_queued_item_repost(item_code, add_days(today(), -18))
		running.flags.repost_started_at = add_to_date(now(), seconds=-60)
		fg_item = make_item(properties={"is_stock_item": 1}).name
		queued_during_run = self.make_queued_item_repost(fg_item, add_days(today(), -8))

		stock_ledger.skip_reposts_covered_by_dependant_repost(
			running,
			{(fg_item, "_Test Warehouse - _TC"): get_combine_datetime(add_days(today(), -10), "00:00:00")},
		)

		self.assertEqual(
			frappe.db.get_value("Repost Item Valuation", queued_during_run.name, "status"), "Queued"
		)

	def test_restart_only_failed_reposts(self):
		item_code = make_item(properties={"is_stock_item": 1}).name
		repost = self.make_queued_item_repost(item_code, add_days(today(), -5))
		repost.db_set("status", "Completed")
		self.assertRaises(frappe.ValidationError, repost.restart_reposting)

		repost.db_set("status", "Failed")
		repost.restart_reposting()
		self.assertEqual(frappe.db.get_value("Repost Item Valuation", repost.name, "status"), "Queued")

	def test_restart_checks_the_saved_status(self):
		item_code = make_item(properties={"is_stock_item": 1}).name
		repost = self.make_queued_item_repost(item_code, add_days(today(), -5))
		repost.db_set({"status": "Completed", "current_index": 1})
		repost.status = "Failed"

		self.assertRaises(frappe.ValidationError, repost.restart_reposting)
		self.assertEqual(
			frappe.db.get_value("Repost Item Valuation", repost.name, ["status", "current_index"]),
			("Completed", 1),
		)

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", {"item_based_reposting": 0})
	@patch.dict(frappe.flags, {"dont_execute_stock_reposts": True})
	def test_repost_uses_allow_zero_rate(self):
		item_code = make_item(properties={"is_stock_item": 1, "allow_negative_stock": 1}).name
		warehouse = "Stores - TCP1"
		receipt = make_stock_entry(
			item_code=item_code, to_warehouse=warehouse, qty=10, rate=100, posting_date=add_days(today(), -20)
		)
		make_stock_entry(
			item_code=item_code, from_warehouse=warehouse, qty=5, posting_date=add_days(today(), -10)
		)
		receipt.cancel()

		repost_doc = frappe.get_last_doc(
			"Repost Item Valuation", filters={"voucher_no": receipt.name, "status": "Queued"}
		)
		repost_doc.db_set("allow_zero_rate", 1)
		repost(repost_doc)

		self.assertEqual(frappe.db.get_value("Repost Item Valuation", repost_doc.name, "status"), "Completed")

	def test_repost_refused_inside_stock_freeze(self):
		fields = ["stock_frozen_upto", "stock_frozen_upto_days", "stock_auth_role"]
		original = {field: frappe.db.get_single_value("Stock Settings", field) for field in fields}
		self.addCleanup(frappe.db.set_single_value, "Stock Settings", original)
		frappe.db.set_single_value(
			"Stock Settings", {"stock_frozen_upto": add_days(today(), -12), "stock_auth_role": ""}
		)

		posting_date = add_days(today(), -20)
		self.assertRaisesRegex(
			StockFreezeError, "Stock Settings", self.make_queued_item_repost, "_Test Item", posting_date
		)

		frappe.db.set_single_value("Stock Settings", {"stock_frozen_upto": None, "stock_frozen_upto_days": 7})
		self.assertRaisesRegex(
			StockFreezeError,
			"or more days old",
			self.make_queued_item_repost,
			"_Test Item",
			posting_date,
		)

	@patch.dict(frappe.flags, {"dont_execute_stock_reposts": True})
	def test_backdated_entry_refused_when_later_voucher_in_closed_period(self):
		warehouse = "Stores - TCP1"
		item_code = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		make_stock_entry(
			item_code=item_code, to_warehouse=warehouse, qty=10, rate=100, posting_date=add_days(today(), -20)
		)
		make_stock_entry(
			item_code=item_code, from_warehouse=warehouse, qty=4, posting_date=add_days(today(), -5)
		)
		period = create_accounting_period(
			company="_Test Company with perpetual inventory",
			start_date=add_days(today(), -8),
			end_date=add_days(today(), -2),
			period_name=frappe.generate_hash(length=10),
		)
		period.closed_documents = []
		period.append("closed_documents", {"document_type": "Stock Entry", "closed": 1})
		period.insert()

		self.assertRaises(
			ClosedAccountingPeriod,
			make_stock_entry,
			item_code=item_code,
			to_warehouse=warehouse,
			qty=10,
			rate=50,
			posting_date=add_days(today(), -15),
		)

	def test_clear_old_logs(self):
		# create 10 logs
		for i in range(1, 20):
			repost_doc = frappe.get_doc(
				doctype="Repost Item Valuation",
				item_code="_Test Item",
				warehouse="_Test Warehouse - _TC",
				based_on="Item and Warehouse",
				posting_date=nowdate(),
				status="Skipped",
				posting_time="00:01:00",
			).insert(ignore_permissions=True)

			repost_doc.load_from_db()
			repost_doc.creation = add_days(now(), days=-i * 10)
			repost_doc.db_update_all()

		repost_doc.add_comment("Comment", "test comment")
		frappe.new_doc(
			"File",
			file_name="test_clear_old_logs.txt",
			content="test",
			attached_to_doctype=repost_doc.doctype,
			attached_to_name=repost_doc.name,
		).insert(ignore_permissions=True)

		logs = frappe.get_all("Repost Item Valuation", filters={"status": "Skipped"})
		self.assertGreater(len(logs), 10)

		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import RepostItemValuation

		RepostItemValuation.clear_old_logs(days=1)

		logs = frappe.get_all("Repost Item Valuation", filters={"status": "Skipped"})
		self.assertEqual(len(logs), 0)

		orphan_reference = {"reference_doctype": repost_doc.doctype, "reference_name": repost_doc.name}
		self.assertFalse(frappe.get_all("Comment", filters=orphan_reference))
		self.assertFalse(
			frappe.get_all(
				"File",
				filters={"attached_to_doctype": repost_doc.doctype, "attached_to_name": repost_doc.name},
			)
		)

	def test_create_item_wise_repost_item_valuation_entries(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			get_multiple_items=True,
		)

		rivs = create_item_wise_repost_entries(pr.doctype, pr.name)
		self.assertGreaterEqual(len(rivs), 2)
		self.assertIn("_Test Item", [d.item_code for d in rivs])

		for riv in rivs:
			self.assertEqual(riv.company, "_Test Company with perpetual inventory")
			self.assertEqual(riv.warehouse, "Stores - TCP1")

	def test_deduplication(self):
		def _assert_status(doc, status):
			doc.load_from_db()
			self.assertEqual(doc.status, status)

		riv_args = frappe._dict(
			doctype="Repost Item Valuation",
			item_code="_Test Item",
			warehouse="_Test Warehouse - _TC",
			based_on="Item and Warehouse",
			posting_date="2021-01-02",
			posting_time="00:01:00",
		)

		# new repost without any duplicates
		riv1 = frappe.get_doc(riv_args)
		riv1.flags.dont_run_in_test = True
		riv1.submit()
		_assert_status(riv1, "Queued")

		# newer than existing duplicate - riv1
		riv2 = frappe.get_doc(riv_args.update({"posting_date": "2021-01-03"}))
		riv2.flags.dont_run_in_test = True
		riv2.submit()
		riv1.deduplicate_similar_repost()
		_assert_status(riv2, "Skipped")

		# older than exisitng duplicate - riv1
		riv3 = frappe.get_doc(riv_args.update({"posting_date": "2021-01-01"}))
		riv3.flags.dont_run_in_test = True
		riv3.submit()
		riv3.deduplicate_similar_repost()
		_assert_status(riv3, "Queued")
		_assert_status(riv1, "Skipped")

		# unrelated reposts, shouldn't do anything to others.
		riv4 = frappe.get_doc(riv_args.update({"warehouse": "Stores - _TC"}))
		riv4.flags.dont_run_in_test = True
		riv4.submit()
		riv4.deduplicate_similar_repost()
		_assert_status(riv4, "Queued")
		_assert_status(riv3, "Queued")

		# to avoid breaking other tests accidentaly
		riv4.set_status("Skipped")
		riv3.set_status("Skipped")

	def _make_queued_transaction_riv(self, voucher):
		riv = frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Transaction",
			voucher_type=voucher.doctype,
			voucher_no=voucher.name,
			posting_date=voucher.posting_date,
			posting_time="00:00:00",
		)
		riv.flags.dont_run_in_test = True
		riv.submit()
		return riv

	def test_skip_transaction_repost_covered_by_dependent(self):
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"

		covered_pr = make_purchase_receipt(
			company=company, warehouse=warehouse, item_code="_Test Item", qty=5
		)
		other_pr = make_purchase_receipt(
			company=company, warehouse=warehouse, item_code="_Test Item 2", qty=5
		)

		covered_riv = self._make_queued_transaction_riv(covered_pr)
		other_riv = self._make_queued_transaction_riv(other_pr)

		earlier_date = add_days(covered_pr.posting_date, -1)
		source = frappe._dict(name="__test_source_riv__", posting_date=earlier_date, posting_time="00:00:00")
		coverage = {("_Test Item", warehouse): get_combine_datetime(earlier_date, "00:00:00")}
		affected = {("Purchase Receipt", covered_pr.name), ("Purchase Receipt", other_pr.name)}

		mark_covered_transaction_reposts(source, coverage, affected)

		covered_riv.reload()
		other_riv.reload()
		self.assertEqual(covered_riv.status, "Skipped")
		self.assertEqual(other_riv.status, "Queued")

		other_riv.db_set("status", "Skipped")

	def _make_dependent_repack(self, company, consumed_items, source_wh, fg_item, fg_wh, qty, posting_date):
		se = frappe.new_doc("Stock Entry")
		se.stock_entry_type = "Repack"
		se.company = company
		se.set_posting_time = 1
		se.posting_date = posting_date
		for item_code in consumed_items:
			se.append("items", {"item_code": item_code, "s_warehouse": source_wh, "qty": qty})
		se.append("items", {"item_code": fg_item, "t_warehouse": fg_wh, "qty": qty, "is_finished_item": 1})
		se.insert()
		se.submit()
		return se

	@patch.dict(frappe.flags, {"dont_execute_stock_reposts": True})
	def test_backdated_manufacture_repost_skips_redundant_dependent(self):
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import (
			execute_reposting_entry,
		)

		frappe.db.set_single_value("Stock Reposting Settings", "item_based_reposting", 1)

		company = "_Test Company with perpetual inventory"
		source_wh = "Stores - TCP1"
		fg_wh = "Finished Goods - TCP1"

		item_a = make_item(properties={"valuation_method": "FIFO"}).name
		item_b = make_item(properties={"valuation_method": "FIFO"}).name
		item_c = make_item(properties={"valuation_method": "FIFO"}).name

		def _day(days):
			return add_days(nowdate(), days)

		make_stock_entry(
			item_code=item_a, to_warehouse=source_wh, qty=10, rate=100, posting_date=_day(2), company=company
		)
		make_stock_entry(
			item_code=item_b, to_warehouse=source_wh, qty=10, rate=100, posting_date=_day(3), company=company
		)
		self._make_dependent_repack(company, [item_a, item_b], source_wh, item_c, fg_wh, 5, _day(10))

		make_stock_entry(
			item_code=item_a, to_warehouse=source_wh, qty=10, rate=200, posting_date=_day(1), company=company
		)
		make_stock_entry(
			item_code=item_b, to_warehouse=source_wh, qty=10, rate=200, posting_date=_day(1), company=company
		)
		self._make_dependent_repack(company, [item_a, item_b], source_wh, item_c, fg_wh, 5, _day(5))

		rivs = frappe.get_all(
			"Repost Item Valuation",
			filters={
				"docstatus": 1,
				"based_on": "Item and Warehouse",
				"status": "Queued",
				"item_code": ("in", [item_a, item_b, item_c]),
			},
			fields=["name", "item_code", "warehouse"],
			order_by="posting_date asc, posting_time asc, creation asc",
		)
		self.assertTrue(
			any(r.item_code == item_c and r.warehouse == fg_wh for r in rivs),
			msg="Expected a queued repost for the finished good",
		)

		for r in rivs:
			execute_reposting_entry(r.name)

		fg_repost_status = frappe.db.get_value(
			"Repost Item Valuation",
			{"based_on": "Item and Warehouse", "item_code": item_c, "warehouse": fg_wh, "docstatus": 1},
			"status",
		)
		self.assertEqual(fg_repost_status, "Skipped")

	def test_stock_freeze_validation(self):
		today = nowdate()

		riv = frappe.get_doc(
			doctype="Repost Item Valuation",
			item_code="_Test Item",
			warehouse="_Test Warehouse - _TC",
			based_on="Item and Warehouse",
			posting_date=today,
			posting_time="00:01:00",
		)
		riv.flags.dont_run_in_test = True  # keep it queued
		riv.submit()

		stock_settings = frappe.get_doc("Stock Settings")
		stock_settings.stock_frozen_upto = today

		self.assertRaises(PendingRepostingError, stock_settings.save)

		riv.set_status("Skipped")

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", {"item_based_reposting": 0})
	@patch.dict(frappe.flags, {"dont_execute_stock_reposts": True})
	def test_prevention_of_cancelled_transaction_riv(self):
		item = make_item()
		warehouse = "_Test Warehouse - _TC"
		old = make_stock_entry(item_code=item.name, to_warehouse=warehouse, qty=2, rate=5)
		_new = make_stock_entry(item_code=item.name, to_warehouse=warehouse, qty=5, rate=10)

		old.cancel()

		riv = frappe.get_last_doc(
			"Repost Item Valuation", {"voucher_type": old.doctype, "voucher_no": old.name}
		)
		self.assertRaises(frappe.ValidationError, riv.cancel)

		riv.db_set("status", "Skipped")
		riv.reload()
		riv.cancel()  # it should cancel now

	def test_queue_progress_serialization(self):
		# Make sure set/tuple -> list behaviour is retained.
		self.assertEqual(
			[["a", "b"], ["c", "d"]],
			sorted(frappe.parse_json(frappe.as_json(set([("a", "b"), ("c", "d")])))),
		)

	def test_recoverable_error_requeues_instead_of_failing(self):
		# A recoverable DB error (e.g. Postgres deadlock -> QueryDeadlockError) must re-queue the
		# repost as "In Progress"; a non-recoverable error still fails. Regression: the old check
		# string-matched MariaDB's "Deadlock found" and missed Postgres deadlocks ("deadlock detected").
		from unittest.mock import patch

		from frappe.exceptions import QueryDeadlockError

		from erpnext.stock.doctype.repost_item_valuation import repost_item_valuation as riv

		def status_after(error):
			doc = frappe.new_doc("Repost Item Valuation")
			doc.name = "test-recoverable-riv"
			doc.set_status = doc.log_error = doc.db_set = MagicMock()
			captured = {}
			with (
				patch.object(frappe.db, "MAX_WRITES_PER_TRANSACTION", frappe.db.MAX_WRITES_PER_TRANSACTION),
				patch.object(frappe, "in_test", False),
				patch.object(frappe.db, "exists", return_value=True),
				patch.object(frappe.db, "commit"),
				patch.object(frappe.db, "rollback"),
				patch.object(frappe.db, "set_value", side_effect=lambda *a, **k: captured.update(a[2])),
				patch.object(riv, "repost_sl_entries", side_effect=error),
				patch.object(frappe, "get_cached_value", return_value=None),
			):
				riv.repost(doc)
			return captured.get("status")

		self.assertEqual(status_after(QueryDeadlockError("deadlock detected")), "In Progress")
		self.assertEqual(status_after(ValueError("boom")), "Failed")

	@patch.object(accounts_utils, "GL_REPOSTING_CHUNK", 1)
	def test_gl_repost_progress(self):
		vouchers = []
		company = "_Test Company with perpetual inventory"
		posting_date = today()

		for _ in range(3):
			se = make_stock_entry(company=company, qty=1, rate=2, target="Stores - TCP1")
			vouchers.append((se.doctype, se.name))

		doc = self.make_queued_item_repost(se.items[0].item_code, posting_date, "Stores - TCP1", company)
		doc.db_set = MagicMock(wraps=doc.db_set)

		repost_gle_for_stock_vouchers(stock_vouchers=vouchers, posting_date=posting_date, repost_doc=doc)
		self.assertIn(call("gl_reposting_index", 1), doc.db_set.mock_calls)
		doc.db_set.reset_mock()

		doc.gl_reposting_index = 1
		repost_gle_for_stock_vouchers(stock_vouchers=vouchers, posting_date=posting_date, repost_doc=doc)

		self.assertNotIn(call("gl_reposting_index", 1), doc.db_set.mock_calls)

	@patch.object(accounts_utils, "GL_REPOSTING_CHUNK", 1)
	def test_resumed_gl_repost_keeps_its_voucher_list(self):
		company = "_Test Company with perpetual inventory"
		item_code = self.make_item().name
		receipts = [
			make_stock_entry(item_code=item_code, company=company, qty=1, rate=10, target="Stores - TCP1")
			for _ in range(3)
		]
		vouchers = [(receipt.doctype, receipt.name) for receipt in receipts]
		repost = self.make_queued_item_repost(item_code, today(), "Stores - TCP1", company)

		get_voucherwise_gl_entries = accounts_utils.get_voucherwise_gl_entries
		chunks = []

		def stop_after_first_chunk(*args, **kwargs):
			chunks.append(args)
			if len(chunks) > 1:
				raise frappe.QueryTimeoutError
			return get_voucherwise_gl_entries(*args, **kwargs)

		with patch.object(accounts_utils, "get_voucherwise_gl_entries", side_effect=stop_after_first_chunk):
			self.assertRaises(
				frappe.QueryTimeoutError,
				repost_gle_for_stock_vouchers,
				vouchers,
				today(),
				company,
				repost_doc=repost,
			)

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			receipts[0].cancel()

		frappe.db.delete("GL Entry", {"voucher_type": "Stock Entry", "voucher_no": receipts[1].name})

		repost.reload()
		self.assertEqual(repost.gl_reposting_index, 1)
		repost_gle_for_stock_vouchers(vouchers, today(), company, repost_doc=repost)

		self.assertTrue(
			frappe.db.exists("GL Entry", {"voucher_type": "Stock Entry", "voucher_no": receipts[1].name})
		)

	def test_gl_repost_leaves_a_cancelled_voucher_alone(self):
		company = "_Test Company with perpetual inventory"
		stock_entry = make_stock_entry(company=company, qty=1, rate=2, target="Stores - TCP1")
		stock_entry.cancel()
		gl_entries = frappe.get_all("GL Entry", filters={"voucher_no": stock_entry.name}, pluck="name")

		repost_gle_for_stock_vouchers(
			stock_vouchers=[(stock_entry.doctype, stock_entry.name)], posting_date=today(), company=company
		)

		self.assertTrue(gl_entries)
		self.assertEqual(
			sorted(frappe.get_all("GL Entry", filters={"voucher_no": stock_entry.name}, pluck="name")),
			sorted(gl_entries),
		)

	@patch.object(accounts_utils, "GL_REPOSTING_CHUNK", 2)
	def test_gl_complete_gl_reposting(self):
		item = self.make_item().name

		company = "_Test Company with perpetual inventory"

		for _ in range(10):
			make_stock_entry(item=item, company=company, qty=1, rate=10, target="Stores - TCP1")

		# consume
		consumption = make_stock_entry(item=item, company=company, qty=1, source="Stores - TCP1")

		self.assertGLEs(
			consumption,
			[{"credit": 10, "debit": 0}],
			gle_filters={"account": "Stock In Hand - TCP1"},
		)

		# backdated receipt
		backdated_receipt = make_stock_entry(
			item=item,
			company=company,
			qty=1,
			rate=50,
			target="Stores - TCP1",
			posting_date=add_to_date(today(), days=-1),
		)
		self.assertGLEs(
			backdated_receipt,
			[{"credit": 0, "debit": 50}],
			gle_filters={"account": "Stock In Hand - TCP1"},
		)

		# check that original consumption GLe is updated
		self.assertGLEs(
			consumption,
			[{"credit": 50, "debit": 0}],
			gle_filters={"account": "Stock In Hand - TCP1"},
		)

	@patch.object(accounts_utils, "GL_REPOSTING_CHUNK", 2)
	def test_duplicate_ple_on_repost(self):
		rate = 100
		item = self.make_item()
		item.valuation_rate = 90
		item.allow_negative_stock = 1
		item.save()

		company = "_Test Company with perpetual inventory"

		# consume non-existing stock
		sinv = create_sales_invoice(
			company=company,
			posting_date=today(),
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			warehouse="Stores - TCP1",
			update_stock=1,
			currency="INR",
			item_code=item.name,
			cost_center="Main - TCP1",
			qty=1,
			rate=rate,
		)

		# backdated receipt triggers repost
		make_stock_entry(
			item=item.name,
			company=company,
			qty=5,
			rate=rate,
			target="Stores - TCP1",
			posting_date=add_to_date(today(), days=-1),
		)

		ple_entries = frappe.db.get_list(
			"Payment Ledger Entry",
			filters={"voucher_type": sinv.doctype, "voucher_no": sinv.name, "delinked": 0},
		)

		# assert successful deduplication on PLE
		self.assertEqual(len(ple_entries), 1)

		# outstanding should not be affected
		sinv.reload()
		self.assertEqual(sinv.outstanding_amount, 100)

	def test_account_freeze_validation(self):
		today = nowdate()

		riv = frappe.get_doc(
			doctype="Repost Item Valuation",
			item_code="_Test Item",
			company="_Test Company",
			warehouse="_Test Warehouse - _TC",
			based_on="Item and Warehouse",
			posting_date=today,
			posting_time="00:01:00",
		)
		riv.flags.dont_run_in_test = True  # keep it queued

		company = frappe.get_doc("Company", "_Test Company")
		company.accounts_frozen_till_date = today
		company.role_allowed_for_frozen_entries = ""
		company.save()

		self.assertRaisesRegex(frappe.ValidationError, "Accounts Frozen Till Date", riv.save)

		company.accounts_frozen_till_date = ""
		company.save()

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", {"item_based_reposting": 0})
	def test_create_repost_entry_for_cancelled_document(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			get_multiple_items=True,
		)

		self.assertEqual(pr.docstatus, 1)
		self.assertFalse(frappe.db.exists("Repost Item Valuation", {"voucher_no": pr.name}))

		pr.load_from_db()

		pr.cancel()
		self.assertEqual(pr.docstatus, 2)
		self.assertTrue(frappe.db.exists("Repost Item Valuation", {"voucher_no": pr.name}))

	def test_repost_item_valuation_for_closing_stock_balance(self):
		from erpnext.stock.doctype.stock_closing_entry.stock_closing_entry import (
			prepare_closing_stock_balance,
		)

		doc = frappe.new_doc("Stock Closing Entry")
		doc.company = "_Test Company"
		doc.from_date = today()
		doc.to_date = today()
		doc.submit()

		prepare_closing_stock_balance(doc.name)

		doc.load_from_db()
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(doc.status, "Completed")

		riv = frappe.new_doc("Repost Item Valuation")
		riv.update(
			{
				"item_code": "_Test Item",
				"warehouse": "_Test Warehouse - _TC",
				"based_on": "Item and Warehouse",
				"posting_date": today(),
				"posting_time": "00:01:00",
			}
		)

		riv.save()
		self.assertFalse(riv.get_closing_stock_balance())
		doc.cancel()

	def test_recalculate_valuation_rate_for_purchase_receipt(self):
		item = self.make_item().name

		# receive item at rate 100
		pr = make_purchase_receipt(item_code=item, qty=1, rate=100)
		self.assertSLEs(pr, [{"incoming_rate": 100}])

		# change the rate from 100 to 150
		pr.load_from_db()
		pr.items[0].db_set(
			{
				"base_net_amount": 150,
				"net_rate": 150,
			}
		)

		# repost with recalculate valuation rate
		riv = frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Transaction",
			voucher_type=pr.doctype,
			voucher_no=pr.name,
			recalculate_valuation_rate=1,
			posting_date=pr.posting_date,
			posting_time=pr.posting_time,
		)
		riv.submit()

		# incoming rate after reposting should be 150
		self.assertSLEs(pr, [{"incoming_rate": 150}])

	def test_recalculate_valuation_rate_not_allowed_for_stock_entry(self):
		item = self.make_item().name
		receipt = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=1, rate=100)
		transfer = make_stock_entry(
			item_code=item, source="_Test Warehouse - _TC", target="_Test Warehouse 1 - _TC", qty=1
		)

		for entry in (receipt, transfer):
			riv = frappe.get_doc(
				doctype="Repost Item Valuation",
				based_on="Transaction",
				voucher_type=entry.doctype,
				voucher_no=entry.name,
				recalculate_valuation_rate=1,
				posting_date=entry.posting_date,
				posting_time=entry.posting_time,
			)
			with self.subTest(purpose=entry.purpose):
				self.assertRaises(frappe.ValidationError, riv.save)

	def test_recalculate_valuation_rate_skips_later_vouchers(self):
		item = self.make_item(properties={"valuation_method": "Moving Average"}).name
		receipt = make_purchase_receipt(item_code=item, qty=10, rate=100, posting_date=add_days(today(), -2))
		transfer = make_stock_entry(
			item_code=item,
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			qty=4,
			posting_date=add_days(today(), -1),
			do_not_submit=True,
		)
		transfer.append(
			"additional_costs",
			{"expense_account": "Stock Adjustment - _TC", "description": "freight", "amount": 40},
		)
		transfer.submit()

		frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Transaction",
			voucher_type=receipt.doctype,
			voucher_no=receipt.name,
			recalculate_valuation_rate=1,
			posting_date=receipt.posting_date,
			posting_time=receipt.posting_time,
		).submit()

		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": transfer.name, "actual_qty": ("<", 0), "is_cancelled": 0},
				["outgoing_rate", "stock_value_difference"],
			),
			(0, -400),
		)

	def test_repost_clears_stale_outgoing_rate_on_stock_entry(self):
		for valuation_method, transfer_value in (("Moving Average", 800), ("FIFO", 1200)):
			with self.subTest(valuation_method=valuation_method):
				item = self.make_item(properties={"valuation_method": valuation_method}).name
				make_stock_entry(
					item_code=item,
					target="_Test Warehouse - _TC",
					qty=10,
					rate=100,
					posting_date=add_days(today(), -3),
				)
				transfer = make_stock_entry(
					item_code=item,
					source="_Test Warehouse - _TC",
					target="_Test Warehouse 1 - _TC",
					qty=4,
					posting_date=add_days(today(), -1),
				)
				outward = {"voucher_no": transfer.name, "actual_qty": ("<", 0), "is_cancelled": 0}
				frappe.db.set_value("Stock Ledger Entry", outward, "outgoing_rate", 100)

				make_stock_entry(
					item_code=item,
					target="_Test Warehouse - _TC",
					qty=10,
					rate=300,
					posting_date=add_days(today(), -4),
				)

				self.assertSLEs(
					transfer,
					[
						{"warehouse": "_Test Warehouse - _TC", "stock_value_difference": -transfer_value},
						{"warehouse": "_Test Warehouse 1 - _TC", "stock_value_difference": transfer_value},
					],
				)
				self.assertEqual(frappe.db.get_value("Stock Ledger Entry", outward, "outgoing_rate"), 0)

	def test_repost_clears_stale_outgoing_rate_on_sales_rows(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		makers = {
			"Delivery Note": create_delivery_note,
			"Sales Invoice": lambda **args: create_sales_invoice(update_stock=1, **args),
		}
		for doctype, make_voucher in makers.items():
			for valuation_method, outflow_value in (("Moving Average", 800), ("FIFO", 1200)):
				with self.subTest(doctype=doctype, valuation_method=valuation_method):
					item = self.make_item(properties={"valuation_method": valuation_method}).name
					make_stock_entry(
						item_code=item,
						target="_Test Warehouse - _TC",
						qty=10,
						rate=100,
						posting_date=add_days(today(), -3),
					)
					voucher = make_voucher(
						item_code=item,
						qty=4,
						warehouse="_Test Warehouse - _TC",
						posting_date=add_days(today(), -1),
					)
					outward = {"voucher_no": voucher.name, "is_cancelled": 0}
					frappe.db.set_value("Stock Ledger Entry", outward, "outgoing_rate", 100)

					make_stock_entry(
						item_code=item,
						target="_Test Warehouse - _TC",
						qty=10,
						rate=300,
						posting_date=add_days(today(), -4),
					)

					self.assertEqual(
						frappe.db.get_value(
							"Stock Ledger Entry", outward, ["outgoing_rate", "stock_value_difference"]
						),
						(0, -outflow_value),
					)

	def test_repost_clears_stale_outgoing_rate_on_subcontracting_receipt(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.test_subcontracting_receipt import (
			make_fg_receipt,
			make_subcontracted_fg_item,
		)

		receipt = make_fg_receipt(make_subcontracted_fg_item("FIFO"), rm_rate=100)
		consumed = {
			"voucher_no": receipt.name,
			"item_code": receipt.supplied_items[0].rm_item_code,
			"is_cancelled": 0,
		}
		frappe.db.set_value("Stock Ledger Entry", consumed, "outgoing_rate", 100)

		make_stock_entry(
			item_code=consumed["item_code"],
			target=receipt.supplier_warehouse,
			qty=5,
			rate=300,
			posting_date=add_days(today(), -1),
		)

		self.assertEqual(
			frappe.db.get_value("Stock Ledger Entry", consumed, ["outgoing_rate", "stock_value_difference"]),
			(0, -1500),
		)
		# 5 at 300 consumed plus service rate 30
		self.assertEqual(
			frappe.db.get_value("Subcontracting Receipt Item", receipt.items[0].name, "rate"), 330
		)

	def test_recalculate_stock_entry_additional_cost_updates_all_incoming_rows(self):
		from erpnext.stock.stock_ledger import update_entries_after

		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")
		warehouse = "Stores - TCP1"
		items = [
			self.make_item(f"_Test Repost Addl Cost {x}", {"is_stock_item": 1}).name for x in ("A", "B", "C")
		]

		for item_code in items:
			make_stock_entry(item_code=item_code, target=warehouse, company=company, qty=100, rate=10)

		transfer = make_stock_entry(company=company, purpose="Material Transfer", do_not_save=True)
		transfer.from_warehouse = warehouse
		transfer.to_warehouse = warehouse
		transfer.items = []
		for item_code in items:
			transfer.append(
				"items",
				{
					"item_code": item_code,
					"qty": 100,
					"s_warehouse": warehouse,
					"t_warehouse": warehouse,
					"uom": "Nos",
					"conversion_factor": 1,
				},
			)
		transfer.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - TCP1",
				"description": "freight",
				"amount": 100,
			},
		)
		transfer.insert()
		transfer.submit()

		first_row = transfer.items[0]
		frappe.db.set_value("Stock Entry Detail", first_row.name, "basic_rate", first_row.basic_rate + 1)
		update_entries_after.recalculate_amounts_in_stock_entry(MagicMock(), transfer.name, first_row.name)

		transfer.load_from_db()
		detail_additional_cost = sum(row.additional_cost for row in transfer.items)
		net_added_to_stock = sum(row.amount - row.basic_amount for row in transfer.items)

		self.assertEqual(flt(detail_additional_cost, 2), flt(transfer.total_additional_costs, 2))
		self.assertEqual(flt(net_added_to_stock, 2), flt(transfer.total_additional_costs, 2))

	def test_repost_recalculates_transfer_with_additional_cost_once(self):
		from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry

		item = self.make_item(properties={"valuation_method": "Moving Average"}).name
		source, target = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
		make_stock_entry(item_code=item, target=source, qty=10, rate=100, posting_date=add_days(today(), -2))

		transfer = make_stock_entry(company="_Test Company", purpose="Material Transfer", do_not_save=True)
		transfer.items = []
		for _ in range(5):
			transfer.append(
				"items",
				{
					"item_code": item,
					"qty": 1,
					"s_warehouse": source,
					"t_warehouse": target,
					"uom": "Nos",
					"conversion_factor": 1,
				},
			)
		transfer.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - _TC",
				"description": "freight",
				"amount": 50,
			},
		)
		transfer.insert()
		transfer.submit()

		with patch.object(
			StockEntry,
			"calculate_rate_and_amount",
			autospec=True,
			side_effect=StockEntry.calculate_rate_and_amount,
		) as calculate:
			make_stock_entry(
				item_code=item, target=source, qty=10, rate=200, posting_date=add_days(today(), -1)
			)

		transfer_calls = [c for c in calculate.call_args_list if c.args[0].name == transfer.name]
		self.assertEqual(len(transfer_calls), 1)

		transfer.load_from_db()
		self.assertEqual([row.valuation_rate for row in transfer.items], [160] * 5)
		self.assertSLEs(transfer, [{"incoming_rate": 160}] * 5, sle_filters={"warehouse": target})

	def test_repost_multi_line_moving_average_return(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		item = self.make_item(properties={"valuation_method": "Moving Average"}).name
		warehouse = "_Test Warehouse - _TC"

		make_purchase_receipt(item_code=item, qty=100, rate=100, warehouse=warehouse)

		pr = make_purchase_receipt(item_code=item, qty=400, rate=200, warehouse=warehouse, do_not_submit=1)
		for qty in (100, 300, 100):
			pr.append(
				"items",
				{
					"item_code": item,
					"warehouse": warehouse,
					"qty": qty,
					"received_qty": qty,
					"rate": 200,
					"uom": pr.items[0].uom,
					"conversion_factor": 1.0,
				},
			)
		pr.save()
		pr.submit()

		return_pr = make_return_doc(pr.doctype, pr.name)
		return_pr.save()
		return_pr.submit()

		expected_sles = [
			{"outgoing_rate": 190.0, "valuation_rate": 190.0, "qty_after_transaction": 600.0},
			{"outgoing_rate": 190.0, "valuation_rate": 190.0, "qty_after_transaction": 500.0},
			{"outgoing_rate": 190.0, "valuation_rate": 190.0, "qty_after_transaction": 200.0},
			{"outgoing_rate": 190.0, "valuation_rate": 190.0, "qty_after_transaction": 100.0},
		]

		for _ in range(2):
			riv = frappe.get_doc(
				doctype="Repost Item Valuation",
				based_on="Transaction",
				voucher_type=pr.doctype,
				voucher_no=pr.name,
				posting_date=pr.posting_date,
				posting_time=pr.posting_time,
			)
			riv.submit()

			self.assertSLEs(return_pr, expected_sles)

	def test_skip_later_repost_covered_by_manufacture_dependant(self):
		"""A finished good reposted as a dependant of its raw material makes a later
		repost queued for the same finished good and warehouse redundant."""
		rm = self.make_item(properties={"valuation_method": "FIFO"}).name
		fg = self.make_item(properties={"valuation_method": "FIFO"}).name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(
			item_code=rm, target=warehouse, qty=100, rate=100, posting_date=add_days(today(), -10)
		)

		manufacture = make_stock_entry(
			item_code=rm,
			source=warehouse,
			qty=10,
			purpose="Manufacture",
			posting_date=add_days(today(), -5),
			do_not_save=True,
		)
		manufacture.append(
			"items",
			{
				"item_code": fg,
				"t_warehouse": warehouse,
				"qty": 1,
				"transfer_qty": 1,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1.0,
				"is_finished_item": 1,
			},
		)
		manufacture.save()
		manufacture.submit()

		# a repost queued for the finished good, dated after the manufacture entry
		later_riv = frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Item and Warehouse",
			item_code=fg,
			warehouse=warehouse,
			posting_date=today(),
			posting_time="00:00:01",
		)
		later_riv.flags.dont_run_in_test = True
		later_riv.submit()
		self.assertEqual(later_riv.status, "Queued")

		# reposting the raw material walks the finished good forward as a dependant
		rm_riv = frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Item and Warehouse",
			item_code=rm,
			warehouse=warehouse,
			posting_date=add_days(today(), -10),
			posting_time="00:00:01",
		)
		rm_riv.submit()

		later_riv.load_from_db()
		self.assertEqual(later_riv.status, "Skipped")

	@ERPNextTestSuite.change_settings(
		"Stock Reposting Settings", {"item_based_reposting": 1, "enable_parallel_reposting": 1}
	)
	def test_repost_covering_earlier_date_is_not_skipped(self):
		"""A repost for the finished good that starts before the manufacture entry still
		has work to do, so it must survive."""
		rm = self.make_item(properties={"valuation_method": "FIFO"}).name
		fg = self.make_item(properties={"valuation_method": "FIFO"}).name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(
			item_code=rm, target=warehouse, qty=100, rate=100, posting_date=add_days(today(), -10)
		)
		make_stock_entry(item_code=fg, target=warehouse, qty=5, rate=50, posting_date=add_days(today(), -9))

		manufacture = make_stock_entry(
			item_code=rm,
			source=warehouse,
			qty=10,
			purpose="Manufacture",
			posting_date=add_days(today(), -5),
			do_not_save=True,
		)
		manufacture.append(
			"items",
			{
				"item_code": fg,
				"t_warehouse": warehouse,
				"qty": 1,
				"transfer_qty": 1,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1.0,
				"is_finished_item": 1,
			},
		)
		manufacture.save()
		manufacture.submit()

		earlier_riv = frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Item and Warehouse",
			item_code=fg,
			warehouse=warehouse,
			posting_date=add_days(today(), -9),
			posting_time="00:00:01",
		)
		earlier_riv.flags.dont_run_in_test = True
		earlier_riv.submit()

		rm_riv = frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Item and Warehouse",
			item_code=rm,
			warehouse=warehouse,
			posting_date=add_days(today(), -10),
			posting_time="00:00:01",
		)
		rm_riv.submit()

		earlier_riv.load_from_db()
		self.assertEqual(earlier_riv.status, "Queued")
		earlier_riv.set_status("Skipped")

	def test_repost_covers_every_entry_once_across_batches(self):
		"""Full rows are fetched REPOST_SLE_BATCH_SIZE at a time, and the prefetched
		window is dropped whenever a dependant repost re-sorts the queue. Every active
		entry must still be reposted exactly once, in posting order."""
		rm = self.make_item(properties={"valuation_method": "FIFO"}).name
		fg = self.make_item(properties={"valuation_method": "FIFO"}).name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(
			item_code=rm, target=warehouse, qty=100, rate=100, posting_date=add_days(today(), -10)
		)
		for day, rate in ((-9, 110), (-8, 120), (-7, 130)):
			make_stock_entry(
				item_code=rm, target=warehouse, qty=10, rate=rate, posting_date=add_days(today(), day)
			)

		manufacture = make_stock_entry(
			item_code=rm,
			source=warehouse,
			qty=10,
			purpose="Manufacture",
			posting_date=add_days(today(), -6),
			do_not_save=True,
		)
		manufacture.append(
			"items",
			{
				"item_code": fg,
				"t_warehouse": warehouse,
				"qty": 1,
				"transfer_qty": 1,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1.0,
				"is_finished_item": 1,
			},
		)
		manufacture.save()
		manufacture.submit()

		# the finished good is pulled in as a dependant while the raw material is being
		# reposted, so the queue grows and is re-sorted part way through
		for day in (-5, -4, -3):
			make_stock_entry(
				item_code=fg, target=warehouse, qty=2, rate=200, posting_date=add_days(today(), day)
			)

		reposted = []
		fetched_batches = []
		original_repost = update_entries_after.repost_stock_ledger_entry
		original_fetch = stock_ledger.get_sle_entries_by_names

		def record_repost(self, sle):
			reposted.append(sle.name)
			return original_repost(self, sle)

		def record_fetch(names):
			fetched_batches.append(len(names))
			return original_fetch(names)

		batch_size = 2
		with (
			patch.object(stock_ledger, "REPOST_SLE_BATCH_SIZE", batch_size),
			patch.object(update_entries_after, "repost_stock_ledger_entry", record_repost),
			patch.object(stock_ledger, "get_sle_entries_by_names", record_fetch),
		):
			riv = frappe.get_doc(
				doctype="Repost Item Valuation",
				based_on="Item and Warehouse",
				item_code=rm,
				warehouse=warehouse,
				posting_date=add_days(today(), -10),
				posting_time="00:00:00",
			)
			riv.submit()

		active_sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"item_code": ("in", [rm, fg]), "warehouse": warehouse, "is_cancelled": 0},
			fields=["name", "posting_datetime", "creation"],
		)
		self.assertGreater(len(active_sles), batch_size)

		# every active entry was reposted, and none of them twice
		self.assertEqual(sorted(reposted), sorted(row.name for row in active_sles))
		self.assertEqual(len(reposted), len(set(reposted)))

		# and they were reposted in posting order, across the batch boundaries and the
		# flush that the dependant discovery triggers
		posting_order = {
			row.name: (get_datetime(row.posting_datetime), get_datetime(row.creation)) for row in active_sles
		}
		reposted_order = [posting_order[name] for name in reposted]
		self.assertEqual(reposted_order, sorted(reposted_order))

		# the rows really were fetched a batch at a time, never the whole queue at once
		self.assertGreater(len(fetched_batches), 1)
		self.assertLessEqual(max(fetched_batches), batch_size)

	def make_two_material_manufacture(self, warehouse):
		rm1, rm2, fg = (
			self.make_item(properties={"valuation_method": "Moving Average"}).name for _ in range(3)
		)
		for rm in (rm1, rm2):
			make_stock_entry(
				item_code=rm, target=warehouse, qty=10, rate=100, posting_date=add_days(today(), -10)
			)

		manufacture = make_stock_entry(
			item_code=rm1,
			source=warehouse,
			qty=5,
			purpose="Manufacture",
			posting_date=add_days(today(), -6),
			do_not_save=True,
		)
		manufacture.append("items", {"item_code": rm2, "s_warehouse": warehouse, "qty": 5})
		manufacture.append(
			"items", {"item_code": fg, "t_warehouse": warehouse, "qty": 1, "is_finished_item": 1}
		)
		manufacture.submit()

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			make_stock_entry(
				item_code=rm1, target=warehouse, qty=10, rate=200, posting_date=add_days(today(), -8)
			)
			make_stock_entry(
				item_code=rm2, target=warehouse, qty=10, rate=300, posting_date=add_days(today(), -7)
			)

		return rm1, rm2, fg

	def test_pending_item_wh_is_reposted_in_the_same_pass(self):
		warehouse = "_Test Warehouse - _TC"
		rm1, rm2, fg = self.make_two_material_manufacture(warehouse)

		reposted = []
		original_repost = update_entries_after.repost_stock_ledger_entry

		def record_repost(self, sle):
			reposted.append(sle.name)
			return original_repost(self, sle)

		pending = frappe._dict(
			item_code=rm2,
			warehouse=warehouse,
			posting_datetime=get_combine_datetime(add_days(today(), -7), "00:00:00"),
		)
		with patch.object(update_entries_after, "repost_stock_ledger_entry", record_repost):
			update_entries_after(
				{
					"item_code": rm1,
					"warehouse": warehouse,
					"posting_date": add_days(today(), -8),
					"posting_time": "00:00:00",
					"pending_item_wh": [pending],
				}
			)

		fg_sle = frappe.get_value(
			"Stock Ledger Entry", {"item_code": fg, "is_cancelled": 0}, ["name", "stock_value"], as_dict=True
		)
		self.assertEqual(reposted.count(fg_sle.name), 1)
		self.assertEqual(fg_sle.stock_value, (3000 / 20) * 5 + (4000 / 20) * 5)

	def test_started_pending_item_wh_is_kept_for_resume(self):
		warehouse = "_Test Warehouse - _TC"
		rm1, rm2, _fg = self.make_two_material_manufacture(warehouse)

		kept_for_resume = []
		original_repost = update_entries_after.repost_stock_ledger_entry

		def record_repost(self, sle):
			if sle.item_code == rm1:
				kept_for_resume.append((rm2, warehouse) in self.item_wh_wise_last_posted_sle)
			return original_repost(self, sle)

		# rm2's walk starts at -9, but its first entry after that is at -7, after rm1's -8 receipt
		pending = frappe._dict(
			item_code=rm2,
			warehouse=warehouse,
			posting_datetime=get_combine_datetime(add_days(today(), -9), "00:00:00"),
		)
		with patch.object(update_entries_after, "repost_stock_ledger_entry", record_repost):
			update_entries_after(
				{
					"item_code": rm1,
					"warehouse": warehouse,
					"posting_date": add_days(today(), -8),
					"posting_time": "00:00:00",
					"pending_item_wh": [pending],
				}
			)

		self.assertTrue(kept_for_resume[0])

	def test_queued_item_reposts_are_merged_into_one_pass(self):
		warehouse = "_Test Warehouse - _TC"
		rm1, rm2, fg = self.make_two_material_manufacture(warehouse)

		rivs = [
			self.make_queued_item_repost(rm1, add_days(today(), -8)),
			self.make_queued_item_repost(rm2, add_days(today(), -7)),
		]

		reposted = []
		original_repost = update_entries_after.repost_stock_ledger_entry

		def record_repost(self, sle):
			reposted.append(sle.name)
			return original_repost(self, sle)

		with patch.object(update_entries_after, "repost_stock_ledger_entry", record_repost):
			execute_reposting_entry(rivs[0].name)

		self.assertEqual(
			[frappe.db.get_value("Repost Item Valuation", riv.name, "status") for riv in rivs],
			["Completed", "Skipped"],
		)
		fg_sle = frappe.get_value(
			"Stock Ledger Entry", {"item_code": fg, "is_cancelled": 0}, ["name", "stock_value"], as_dict=True
		)
		self.assertEqual(reposted.count(fg_sle.name), 1)
		self.assertEqual(fg_sle.stock_value, (3000 / 20) * 5 + (4000 / 20) * 5)

	def test_transfer_target_queued_before_the_transfer_is_reposted_once(self):
		source, target = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
		item = self.make_item(properties={"valuation_method": "Moving Average"}).name
		make_stock_entry(item_code=item, target=source, qty=10, rate=100, posting_date=add_days(today(), -10))
		make_stock_entry(
			item_code=item, source=source, target=target, qty=5, posting_date=add_days(today(), -6)
		)
		make_stock_entry(item_code=item, source=target, qty=2, posting_date=add_days(today(), -3))

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			make_stock_entry(
				item_code=item, target=source, qty=10, rate=200, posting_date=add_days(today(), -8)
			)

		rivs = [
			self.make_queued_item_repost(item, add_days(today(), -8), source),
			self.make_queued_item_repost(item, add_days(today(), -7), target),
		]

		reposted = []
		original_repost = update_entries_after.repost_stock_ledger_entry

		def record_repost(self, sle):
			reposted.append(sle.name)
			return original_repost(self, sle)

		with patch.object(update_entries_after, "repost_stock_ledger_entry", record_repost):
			execute_reposting_entry(rivs[0].name)

		self.assertEqual(
			[frappe.db.get_value("Repost Item Valuation", riv.name, "status") for riv in rivs],
			["Completed", "Skipped"],
		)
		target_sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"item_code": item, "warehouse": target, "is_cancelled": 0},
			fields=["name", "stock_value"],
			order_by="posting_datetime",
		)
		self.assertEqual(sorted(reposted.count(sle.name) for sle in target_sles), [1, 1])
		self.assertEqual([sle.stock_value for sle in target_sles], [5 * 150, 3 * 150])

	def test_earlier_repost_of_same_item_wh_is_not_merged(self):
		warehouse = "_Test Warehouse - _TC"
		rm1, _rm2, _fg = self.make_two_material_manufacture(warehouse)
		later = self.make_queued_item_repost(rm1, add_days(today(), -6))
		earlier = self.make_queued_item_repost(rm1, add_days(today(), -8))

		execute_reposting_entry(later.name)

		self.assertEqual(frappe.db.get_value("Repost Item Valuation", earlier.name, "status"), "Queued")

	def test_queued_item_reposts_are_not_merged_after_a_merged_repost_fails(self):
		warehouse = "_Test Warehouse - _TC"
		rm1, rm2, fg = self.make_two_material_manufacture(warehouse)
		failed = self.make_queued_item_repost(fg, add_days(today(), -9))
		failed.db_set(
			{
				"status": "Failed",
				"items_to_be_repost": frappe.as_json([{"item_code": fg}, {"item_code": rm1}]),
			}
		)
		rivs = [
			self.make_queued_item_repost(rm1, add_days(today(), -8)),
			self.make_queued_item_repost(rm2, add_days(today(), -7)),
		]

		execute_reposting_entry(rivs[0].name)

		self.assertEqual(
			[frappe.db.get_value("Repost Item Valuation", riv.name, "status") for riv in rivs],
			["Completed", "Queued"],
		)

	def test_remove_attached_file(self):
		item_code = make_item("_Test Remove Attached File Item", properties={"is_stock_item": 1})

		make_purchase_receipt(
			item_code=item_code.name,
			qty=1,
			rate=100,
		)

		pr1 = make_purchase_receipt(
			item_code=item_code.name,
			qty=1,
			rate=100,
			posting_date=add_days(today(), days=-1),
		)

		if docname := frappe.db.exists("Repost Item Valuation", {"voucher_no": pr1.name}):
			self.assertFalse(
				frappe.db.get_value(
					"File",
					{"attached_to_doctype": "Repost Item Valuation", "attached_to_name": docname},
					"name",
				)
			)
		else:
			repost_entries = create_item_wise_repost_entries(pr1.doctype, pr1.name)
			for entry in repost_entries:
				self.assertFalse(
					frappe.db.get_value(
						"File",
						{"attached_to_doctype": "Repost Item Valuation", "attached_to_name": entry.name},
						"name",
					)
				)

	def test_missing_or_corrupt_reposting_data_file_fails_loudly(self):
		from erpnext.stock.stock_ledger import get_reposting_data

		self.assertRaises(
			frappe.ValidationError, get_reposting_data, "/files/non-existent-repost-data.json.gz"
		)

		riv = frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Item and Warehouse",
				"company": "_Test Company",
				"item_code": "_Test Item",
				"warehouse": "_Test Warehouse - _TC",
				"posting_date": today(),
			}
		).insert(ignore_permissions=True)

		for index, content in enumerate(("not gzip content", gzip.compress(b"not json"))):
			attached = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": f"corrupt_repost_data_{index}.json.gz",
					"content": content,
					"attached_to_doctype": riv.doctype,
					"attached_to_name": riv.name,
					"attached_to_field": "reposting_data_file",
				}
			).insert(ignore_permissions=True)

			with self.assertRaisesRegex(frappe.ValidationError, "is corrupted"):
				get_reposting_data(attached.file_url)

	def test_clear_attachment_skips_referenced_data_file(self):
		riv = frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Item and Warehouse",
				"company": "_Test Company",
				"item_code": "_Test Item",
				"warehouse": "_Test Warehouse - _TC",
				"posting_date": today(),
			}
		).insert(ignore_permissions=True)

		attached = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "repost_data.json.gz",
				"content": "test",
				"attached_to_doctype": riv.doctype,
				"attached_to_name": riv.name,
				"attached_to_field": "reposting_data_file",
			}
		).insert(ignore_permissions=True)
		riv.db_set("reposting_data_file", attached.file_url)

		riv.clear_attachment()

		self.assertFalse(frappe.db.exists("File", attached.name))
		self.assertIsNone(frappe.db.get_value("Repost Item Valuation", riv.name, "reposting_data_file"))

	def test_rolled_back_checkpoint_keeps_the_saved_reposting_data(self):
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import remove_attached_file
		from erpnext.stock.stock_ledger import get_reposting_data

		item_code = make_item(properties={"is_stock_item": 1}).name
		repost = self.make_queued_item_repost(item_code, add_days(today(), -5))
		item_wh = (item_code, "_Test Warehouse - _TC")

		def save_checkpoint(vouchers, resume_from):
			stock_ledger.update_args_in_repost_item_valuation(
				repost, 0, [], set(vouchers), {item_wh: {"posting_datetime": resume_from}}
			)

		def get_saved_resume_point():
			repost.reload()
			data = get_reposting_data(repost.reposting_data_file)
			return data.item_wh_wise_last_posted_sle[str(item_wh)]["posting_datetime"]

		save_checkpoint([("Stock Entry", "Steel Sheet Receipt")], "2026-01-01 00:00:00")
		frappe.db.savepoint("checkpoint")
		save_checkpoint([("Stock Entry", "Steel Sheet Issue")], "2026-02-01 00:00:00")
		frappe.db.rollback(save_point="checkpoint")

		self.assertEqual(get_saved_resume_point(), "2026-01-01 00:00:00")
		self.assertEqual(
			get_reposting_data(repost.reposting_data_file).repost_affected_transaction,
			[["Stock Entry", "Steel Sheet Receipt"]],
		)

		save_checkpoint([("Stock Entry", "Steel Sheet Issue")], "2026-03-01 00:00:00")

		self.assertEqual(get_saved_resume_point(), "2026-03-01 00:00:00")
		data_files = {
			"attached_to_doctype": repost.doctype,
			"attached_to_name": repost.name,
			"attached_to_field": "reposting_data_file",
		}
		self.assertEqual(frappe.db.count("File", data_files), 2)

		user_file = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "repost-notes.txt",
				"attached_to_doctype": repost.doctype,
				"attached_to_name": repost.name,
				"content": "Steel Sheet count checked",
				"is_private": 1,
			}
		).insert()

		remove_attached_file(repost.name)
		self.assertEqual(frappe.db.count("File", data_files), 0)
		self.assertTrue(frappe.db.exists("File", user_file.name))

	@ERPNextTestSuite.change_settings(
		"Stock Reposting Settings",
		{"item_based_reposting": 1, "enable_parallel_reposting": 1, "no_of_parallel_reposting": 2},
	)
	def test_parallel_reposting_excludes_items_with_active_jobs(self):
		module = "erpnext.stock.doctype.repost_item_valuation.repost_item_valuation"
		entries = [
			frappe._dict(
				name="RIV-1",
				based_on="Item and Warehouse",
				item_code="ITEM-A",
				repost_only_accounting_ledgers=0,
			),
			frappe._dict(
				name="RIV-2",
				based_on="Item and Warehouse",
				item_code="ITEM-A",
				repost_only_accounting_ledgers=0,
			),
			frappe._dict(
				name="RIV-3", based_on="Transaction", item_code=None, repost_only_accounting_ledgers=0
			),
			frappe._dict(
				name="RIV-4",
				based_on="Item and Warehouse",
				item_code="ITEM-B",
				repost_only_accounting_ledgers=0,
			),
			frappe._dict(
				name="RIV-5",
				based_on="Item and Warehouse",
				item_code="ITEM-C",
				repost_only_accounting_ledgers=0,
			),
		]

		with (
			patch(f"{module}.get_repost_item_valuation_entries", return_value=entries) as entries_mock,
			patch(f"{module}.get_entries_with_active_jobs", return_value={"RIV-1"}),
			patch(f"{module}.get_items_with_active_reposting", return_value={"ITEM-A"}),
			patch(f"{module}.execute_reposting_entry") as execute_mock,
			patch(f"{module}.enqueue_reposting_entry") as enqueue_mock,
		):
			run_parallel_reposting()

		entries_mock.assert_called_once_with(limit=200)
		execute_mock.assert_called_once_with("RIV-3")
		enqueue_mock.assert_called_once_with("RIV-4")

	def test_reposting_entry_continues_with_next_batch(self):
		module = "erpnext.stock.doctype.repost_item_valuation.repost_item_valuation"

		with (
			patch(f"{module}._execute_reposting_entry", side_effect=Exception("boom")),
			patch(f"{module}.enqueue_parallel_reposting") as chain_mock,
		):
			self.assertRaises(Exception, execute_reposting_entry, "RIV-X", continue_reposting=True)

		chain_mock.assert_called_once()

		with (
			patch(f"{module}._execute_reposting_entry"),
			patch(f"{module}.enqueue_parallel_reposting") as chain_mock,
		):
			execute_reposting_entry("RIV-X")

		chain_mock.assert_not_called()

	def test_enqueue_reposting_entry_is_deduplicated(self):
		with patch("frappe.enqueue") as enqueue_mock:
			enqueue_reposting_entry("RIV-X")

		kwargs = enqueue_mock.call_args.kwargs
		self.assertEqual(kwargs["job_id"], f"{REPOSTING_JOB_ID_PREFIX}RIV-X")
		self.assertTrue(kwargs["deduplicate"])
		self.assertTrue(kwargs["continue_reposting"])

	def test_reposting_error_email_is_sent_to_user_email(self):
		from frappe.core.doctype.user.test_user import test_user

		doc = frappe._dict(doctype="Repost Item Valuation", name="RIV-X")
		with (
			self.change_settings(
				"Stock Reposting Settings", {"notify_reposting_error_to_role": "Stock Manager"}
			),
			test_user(roles=["Stock Manager"], generated_id=True) as user,
			patch("frappe.sendmail") as sendmail,
		):
			notify_error_to_stock_managers(doc, "traceback")

		recipients = sendmail.call_args.kwargs["recipients"]
		self.assertIn(user.email, recipients)
		self.assertNotIn(user.name, recipients)
