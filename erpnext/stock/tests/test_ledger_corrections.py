import frappe
from frappe.utils import add_days, flt, today

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.stock.ledger_balance import get_balance
from erpnext.tests.utils import ERPNextTestSuite

WAREHOUSE = "_Test Warehouse - _TC"
CANCEL_FIELDS = ("is_cancelled", "modified", "modified_by")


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
