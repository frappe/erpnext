from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, today

from erpnext.accounts.utils import repost_gle_for_stock_vouchers
from erpnext.controllers.stock_controller import create_repost_item_valuation_entry
from erpnext.stock import get_warehouse_account_map
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.stock.ledger_balance import fold_corrections, get_balance, get_correction_value
from erpnext.stock.stock_ledger import get_valuation_rate
from erpnext.tests.utils import ERPNextTestSuite, get_query_texts

WAREHOUSE = "_Test Warehouse - _TC"
CANCEL_FIELDS = ("is_cancelled", "modified", "modified_by")
PERPETUAL_COMPANY = "_Test Company with perpetual inventory"
PERPETUAL_WAREHOUSE = "Stores - TCP1"


def get_ledger_rows(item_code):
	rows = frappe.db.get_all(
		"Stock Ledger Entry", filters={"item_code": item_code}, fields=["*"], order_by="name"
	)
	return {row.name: row for row in rows}


def get_corrections(item_code):
	return frappe.get_all(
		"Stock Ledger Entry",
		filters={"item_code": item_code, "correction_of": ("is", "set"), "is_cancelled": 0},
		fields=["correction_of", "voucher_no", "actual_qty", "stock_value_difference", "outgoing_rate"],
	)


def get_effective_value(voucher_no, item_code):
	return flt(get_sum(voucher_no, item_code, "stock_value_difference"), 2)


def get_effective_qty(voucher_no, item_code):
	return flt(get_sum(voucher_no, item_code, "actual_qty"))


def get_sum(voucher_no, item_code, fieldname):
	return frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_no": voucher_no, "item_code": item_code, "is_cancelled": 0},
		fields=[{"SUM": fieldname, "as": "total"}],
	)[0].total


def get_gl_rows(voucher_no):
	rows = frappe.get_all(
		"GL Entry",
		filters={"voucher_no": voucher_no, "is_cancelled": 0},
		fields=["name", "account", "debit", "credit", "posting_date"],
	)
	return {row.name: row for row in rows}


def get_gl_net(rows, account):
	return flt(sum(row.debit - row.credit for row in rows.values() if row.account == account), 2)


def get_state(balance):
	return (flt(balance.qty), flt(balance.value, 2), flt(balance.rate, 6))


class TestLedgerCorrections(ERPNextTestSuite):
	def post(self, item_code, days, qty, rate=None):
		kwargs = {"target": WAREHOUSE, "basic_rate": rate} if qty > 0 else {"source": WAREHOUSE}
		return make_stock_entry(
			item_code=item_code,
			qty=abs(qty),
			posting_date=add_days(today(), days),
			posting_time="10:00:00",
			**kwargs,
		).name

	def assert_old_rows_unchanged(self, before, after, cancelled=()):
		for name, row in before.items():
			current = dict(after[name])
			expected = dict(row)
			if name in cancelled:
				for field in CANCEL_FIELDS:
					current.pop(field), expected.pop(field)

			self.assertEqual(current, expected, name)

	def assert_balances_follow_ledger(self, item_code):
		self.assertEqual(
			get_state(get_balance(item_code, WAREHOUSE)),
			get_state(get_balance(item_code, WAREHOUSE, from_ledger=True)),
		)

	def test_correction_lookups_force_the_correction_index(self):
		if frappe.db.db_type != "mariadb":
			return

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			fold_corrections([frappe._dict(name="SLE-NONE")])
			get_correction_value("SLE-NONE")

		lookups = [q for q in get_query_texts(queries) if "`correction_of`" in q]
		self.assertEqual(len(lookups), 2)
		for query in lookups:
			self.assertIn("FORCE INDEX (`correction_of_index`)", query)

	def test_back_dated_fifo_receipt_appends_corrections_and_changes_no_entry(self):
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		self.post(item_code, -10, 10, 100)
		first_issue = self.post(item_code, -5, -6)
		self.post(item_code, -4, 5, 300)
		second_issue = self.post(item_code, -3, -6)
		before = get_ledger_rows(item_code)
		self.assertEqual(get_effective_value(second_issue, item_code), -1000)

		self.post(item_code, -7, 5, 200)

		after = get_ledger_rows(item_code)
		self.assert_old_rows_unchanged(before, after)
		self.assertEqual(len(after) - len(before), 2)
		corrections = get_corrections(item_code)
		self.assertEqual([row.voucher_no for row in corrections], [second_issue])
		self.assertEqual(flt(corrections[0].stock_value_difference, 2), 200)
		self.assertEqual(get_effective_value(first_issue, item_code), -600)
		self.assertEqual(get_effective_value(second_issue, item_code), -800)
		self.assertEqual(get_state(get_balance(item_code, WAREHOUSE)), (8, 2100, 262.5))
		self.assert_balances_follow_ledger(item_code)

	def test_back_dated_moving_average_receipt_corrects_later_issues(self):
		item_code = make_item(properties={"valuation_method": "Moving Average"}).name
		self.post(item_code, -10, 10, 100)
		first_issue = self.post(item_code, -5, -5)
		self.post(item_code, -4, 10, 130)
		second_issue = self.post(item_code, -3, -5)
		before = get_ledger_rows(item_code)

		self.post(item_code, -7, 5, 160)

		self.assert_old_rows_unchanged(before, get_ledger_rows(item_code))
		corrections = {row.voucher_no: row for row in get_corrections(item_code)}
		self.assertEqual(set(corrections), {first_issue, second_issue})
		self.assertEqual(flt(corrections[first_issue].stock_value_difference, 2), -100)
		self.assertEqual(get_effective_value(first_issue, item_code), -600)
		self.assertEqual(get_effective_value(second_issue, item_code), -625)
		self.assertEqual(get_state(get_balance(item_code, WAREHOUSE)), (15, 1875, 125))
		self.assert_balances_follow_ledger(item_code)

	def test_back_dated_receipt_corrects_reconciliation_quantity_change(self):
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		self.post(item_code, -10, 10, 100)
		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=WAREHOUSE,
			qty=8,
			rate=110,
			posting_date=add_days(today(), -5),
			posting_time="10:00:00",
		).name
		self.assertEqual(get_effective_qty(reco, item_code), -2)
		before = get_ledger_rows(item_code)

		self.post(item_code, -7, 5, 100)

		self.assert_old_rows_unchanged(before, get_ledger_rows(item_code))
		corrections = get_corrections(item_code)
		self.assertEqual([(row.voucher_no, row.actual_qty) for row in corrections], [(reco, -5)])
		self.assertEqual(get_effective_qty(reco, item_code), -7)
		self.assertEqual(get_effective_value(reco, item_code), -620)
		self.assertEqual(get_state(get_balance(item_code, WAREHOUSE)), (8, 880, 110))
		self.assert_balances_follow_ledger(item_code)

	def test_cancel_marks_correction_rows_cancelled(self):
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		self.post(item_code, -10, 10, 100)
		self.post(item_code, -4, 5, 300)
		issue = self.post(item_code, -3, -12)
		self.post(item_code, -7, 5, 200)
		self.assertEqual(get_effective_value(issue, item_code), -1400)
		before = get_ledger_rows(item_code)
		voucher_rows = {name for name, row in before.items() if row.voucher_no == issue}
		self.assertEqual(len(voucher_rows), 2)

		frappe.get_doc("Stock Entry", issue).cancel()

		after = get_ledger_rows(item_code)
		self.assert_old_rows_unchanged(before, after, cancelled=voucher_rows)
		self.assertTrue(all(after[name].is_cancelled for name in voucher_rows))
		self.assertEqual(get_state(get_balance(item_code, WAREHOUSE)), (20, 3500, 175))
		self.assert_balances_follow_ledger(item_code)

	def test_back_dated_receipt_posts_gl_differences_and_deletes_no_gl_entry(self):
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		post = {"item_code": item_code, "company": PERPETUAL_COMPANY, "posting_time": "10:00:00"}
		make_stock_entry(
			**post, target=PERPETUAL_WAREHOUSE, qty=10, basic_rate=100, posting_date=add_days(today(), -10)
		)
		issue = make_stock_entry(
			**post, source=PERPETUAL_WAREHOUSE, qty=5, posting_date=add_days(today(), -5)
		)
		stock_account = get_warehouse_account_map(PERPETUAL_COMPANY)[PERPETUAL_WAREHOUSE].account
		before = get_gl_rows(issue.name)
		self.assertEqual(get_gl_net(before, stock_account), -500)

		make_stock_entry(
			**post, target=PERPETUAL_WAREHOUSE, qty=10, basic_rate=40, posting_date=add_days(today(), -12)
		)

		after = get_gl_rows(issue.name)
		self.assertEqual({name: after[name] for name in before}, before)
		added = [row for name, row in after.items() if name not in before]
		self.assertEqual(len(added), 2)
		self.assertEqual({str(row.posting_date) for row in added}, {str(issue.posting_date)})
		self.assertEqual(get_gl_net(after, stock_account), -200)
		self.assertEqual(flt(sum(row.debit - row.credit for row in after.values()), 2), 0)

		repost_gle_for_stock_vouchers([(issue.doctype, issue.name)], issue.posting_date, PERPETUAL_COMPANY)
		self.assertEqual(get_gl_rows(issue.name), after)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_invoice_rate_corrects_the_receipt_without_changing_its_entry(self):
		item_code = make_item(properties={"valuation_method": "FIFO"}).name
		receipt = make_purchase_receipt(item_code=item_code, warehouse=WAREHOUSE, qty=10, rate=50)
		before = get_ledger_rows(item_code)

		invoice = make_purchase_invoice(receipt.name)
		invoice.items[0].rate = 60
		invoice.submit()

		self.assert_old_rows_unchanged(before, get_ledger_rows(item_code))
		corrections = get_corrections(item_code)
		self.assertEqual([row.voucher_no for row in corrections], [receipt.name])
		self.assertEqual(get_effective_value(receipt.name, item_code), 600)
		self.assert_balances_follow_ledger(item_code)

	def test_correction_of_a_legacy_batch_entry_counts_in_the_batch_rate(self):
		item_code = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "SLC-LEG-.###"}
		).name
		receipt = self.post(item_code, -10, 10, 100)
		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": receipt, "is_cancelled": 0},
			["name", "serial_and_batch_bundle"],
			as_dict=True,
		)
		batch_no = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": sle.serial_and_batch_bundle}, "batch_no"
		)
		self.assertTrue(frappe.db.get_value("Batch", batch_no, "use_batchwise_valuation"))
		frappe.db.set_value(
			"Serial and Batch Entry", {"parent": sle.serial_and_batch_bundle}, "is_cancelled", 1
		)
		frappe.db.set_value(
			"Stock Ledger Entry",
			sle.name,
			{"serial_and_batch_bundle": None, "batch_no": batch_no, "stock_value_difference": 800},
		)

		create_repost_item_valuation_entry(
			{
				"based_on": "Item and Warehouse",
				"item_code": item_code,
				"warehouse": WAREHOUSE,
				"posting_date": add_days(today(), -10),
				"posting_time": "00:00:00",
			}
		)

		self.assertEqual(
			[(row.correction_of, flt(row.stock_value_difference, 2)) for row in get_corrections(item_code)],
			[(sle.name, 200)],
		)
		self.assertEqual(
			frappe.db.get_value("Stock Ledger Entry", {"correction_of": sle.name}, "batch_no"), batch_no
		)
		self.assertEqual(
			get_valuation_rate(item_code, WAREHOUSE, "Stock Entry", None, batch_no=batch_no), 100
		)
