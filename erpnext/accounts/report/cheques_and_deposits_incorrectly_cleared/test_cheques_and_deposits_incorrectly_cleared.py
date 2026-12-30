# Copyright (c) 2024, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import add_days, nowdate

from erpnext.accounts.doctype.account.test_account import create_account
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry
from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.report.cheques_and_deposits_incorrectly_cleared.cheques_and_deposits_incorrectly_cleared import (
	execute,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestChequesAndDepositsIncorrectlyCleared(ERPNextTestSuite):
	def test_report_executes_with_case_amount(self):
		# Exercises the Payment Entry branch whose amount column uses a db-aware CASE expression
		# (previously a MySQL-only IF()). IF() does not compile on postgres, so running the report
		# query guards the portability fix on both databases.
		company = frappe.db.get_value("Company", {}, "name")
		account = frappe.db.get_value(
			"Account", {"account_type": "Bank", "company": company, "is_group": 0}, "name"
		)
		columns, data = execute(frappe._dict({"account": account, "report_date": nowdate()}))
		self.assertTrue(columns)
		self.assertIsInstance(data, list)

	def test_payment_entry_direction_follows_bank_side(self):
		report_date = add_days(nowdate(), -2)
		transfer_in = self.make_cleared_payment("Internal Transfer", "Cash - _TC", "_Test Bank - _TC", 2000)
		paid_out = self.make_cleared_payment("Pay", "_Test Bank - _TC", "Creditors - _TC", 300)

		rows = self.get_rows(report_date)

		self.assertEqual((rows[transfer_in].debit, rows[transfer_in].credit), (2000, 0))
		self.assertEqual((rows[paid_out].debit, rows[paid_out].credit), (0, 300))

	def test_paid_purchase_invoice_is_listed(self):
		invoice = make_purchase_invoice(is_paid=1, cash_bank_account="_Test Bank - _TC", qty=1, rate=400)
		invoice.db_set("clearance_date", add_days(nowdate(), -5))

		row = self.get_rows(add_days(nowdate(), -2)).get(invoice.name)

		self.assertIsNotNone(row)
		self.assertEqual((row.payment_document, row.debit, row.credit), ("Purchase Invoice", 0, 400))

	def test_paid_purchase_invoice_amount_in_bank_currency(self):
		invoice = make_purchase_invoice(
			is_paid=1,
			cash_bank_account="_Test Bank - _TC",
			supplier="_Test Supplier USD",
			credit_to="_Test Payable USD - _TC",
			currency="USD",
			conversion_rate=80,
			qty=1,
			rate=100,
		)
		invoice.db_set("clearance_date", add_days(nowdate(), -5))

		row = self.get_rows(add_days(nowdate(), -2)).get(invoice.name)

		self.assertEqual((row.debit, row.credit), (0, 8000))

	def test_paid_purchase_return_is_listed_as_debit(self):
		invoice = make_purchase_invoice(is_paid=1, cash_bank_account="_Test Bank - _TC", qty=1, rate=400)
		purchase_return = make_debit_note(invoice.name).submit()
		purchase_return.db_set("clearance_date", add_days(nowdate(), -5))

		row = self.get_rows(add_days(nowdate(), -2)).get(purchase_return.name)

		self.assertEqual((row.debit, row.credit), (400, 0))

	def test_report_rejects_an_account_the_picker_does_not_offer(self):
		disabled_bank = create_account(
			account_name="_Test Disabled Bank",
			parent_account="Bank Accounts - _TC",
			account_type="Bank",
			company="_Test Company",
		)
		frappe.db.set_value("Account", disabled_bank, "disabled", 1)

		for account in ("Debtors - _TC", "Bank Accounts - _TC", disabled_bank, "_Test Bank - _TC1"):
			with self.subTest(account=account):
				filters = frappe._dict(company="_Test Company", account=account, report_date=nowdate())
				self.assertRaises(frappe.ValidationError, execute, filters)

	def test_report_accepts_a_cash_account(self):
		filters = frappe._dict(company="_Test Company", account="Cash - _TC", report_date=nowdate())
		self.assertIsInstance(execute(filters)[1], list)

	def make_cleared_payment(self, payment_type: str, paid_from: str, paid_to: str, amount: float) -> str:
		if payment_type == "Internal Transfer":
			payment = self.make_internal_transfer(paid_from, paid_to, amount)
		else:
			payment = create_payment_entry(
				payment_type=payment_type, paid_from=paid_from, paid_to=paid_to, paid_amount=amount
			)
		payment.submit()
		payment.db_set("clearance_date", add_days(nowdate(), -5))
		return payment.name

	def make_internal_transfer(self, paid_from: str, paid_to: str, amount: float):
		return frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"company": "_Test Company",
				"payment_type": "Internal Transfer",
				"paid_from": paid_from,
				"paid_to": paid_to,
				"paid_amount": amount,
				"received_amount": amount,
				"reference_no": "Test001",
				"reference_date": nowdate(),
			}
		).insert()

	def get_rows(self, report_date: str) -> dict:
		filters = frappe._dict(company="_Test Company", account="_Test Bank - _TC", report_date=report_date)
		return {row.payment_entry: row for row in execute(filters)[1]}
