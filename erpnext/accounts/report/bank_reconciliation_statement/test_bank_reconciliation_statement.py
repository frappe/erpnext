# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.utils import nowdate

from erpnext.accounts.doctype.account.test_account import create_account
from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry
from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import PurchaseInvoice
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.report.bank_reconciliation_statement.bank_reconciliation_statement import (
	execute,
)
from erpnext.tests.utils import ERPNextTestSuite, if_lending_app_installed


class TestBankReconciliationStatement(ERPNextTestSuite):
	def setUp(self):
		self.bank = create_account(
			account_name="_Test BRS Bank",
			parent_account="Bank Accounts - _TC",
			account_type="Bank",
			company="_Test Company",
		)

	def test_gl_balance_outside_fiscal_year(self):
		from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import (
			get_account_balance,
		)

		opening = make_journal_entry(self.bank, "Cash - _TC", 1000, posting_date="2025-09-01", submit=True)
		self.clear(opening, "2025-09-01")
		withdrawal = make_journal_entry(self.bank, "Cash - _TC", -300, posting_date="2025-09-05", submit=True)
		self.clear(withdrawal, "2025-09-05")

		bank = frappe.get_doc(doctype="Bank", bank_name="_Test BRS Finance Books").insert()
		bank_account = frappe.get_doc(
			doctype="Bank Account",
			account_name="_Test BRS Finance Books",
			bank=bank.name,
			is_company_account=1,
			company="_Test Company",
			account=self.bank,
		).insert()

		fiscal_years = frappe.get_all(
			"Fiscal Year",
			filters={"year_start_date": ["<=", "2025-09-08"], "year_end_date": [">=", "2025-09-08"]},
			pluck="name",
		)
		for fiscal_year in fiscal_years:
			frappe.db.set_value("Fiscal Year", fiscal_year, "disabled", 1)
		frappe.cache.delete_value(["fiscal_years"])
		self.addCleanup(frappe.cache.delete_value, ["fiscal_years"])

		rows = self.get_summary_rows("2025-09-08")

		self.assertEqual(rows["Bank Statement balance as per General Ledger"].debit, 700)
		self.assertEqual(rows["Calculated Bank Statement balance"].debit, 700)
		self.assertEqual(get_account_balance(bank_account.name, "2025-09-08", "_Test Company"), 700)

	def test_finance_books_match_the_ledger_balance(self):
		from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import (
			get_account_balance,
		)
		from erpnext.accounts.report.cheques_and_deposits_incorrectly_cleared.cheques_and_deposits_incorrectly_cleared import (
			build_data,
		)

		frappe.db.set_value("Company", "_Test Company", "default_finance_book", "")
		books = [
			frappe.get_doc(doctype="Finance Book", finance_book_name=name).insert().name
			for name in ("_Test BRS Default Book", "_Test BRS Alternative Book")
		]
		opening = make_journal_entry(self.bank, "Cash - _TC", 1000, posting_date="2025-09-01", submit=True)
		self.clear(opening, "2025-09-01")
		incorrectly_cleared = []
		for book in (None, "", *books):
			for posting_date, amount, clearance_date in (
				("2025-09-05", -10, None),
				("2025-09-10", -5, "2025-09-05"),
			):
				journal = make_journal_entry(
					self.bank, "Cash - _TC", amount, posting_date=posting_date, save=False
				)
				journal.finance_book = book
				journal.submit()
				frappe.db.set_value("Journal Entry", journal.name, "finance_book", book)
				if clearance_date:
					self.clear(journal, clearance_date)
					if not book:
						incorrectly_cleared.append(journal.name)

		bank = frappe.get_doc(doctype="Bank", bank_name="_Test BRS Finance Books").insert()
		bank_account = frappe.get_doc(
			doctype="Bank Account",
			account_name="_Test BRS Finance Books",
			bank=bank.name,
			is_company_account=1,
			company="_Test Company",
			account=self.bank,
		).insert()
		for default_book in ("", books[0]):
			frappe.db.set_value("Company", "_Test Company", "default_finance_book", default_book)
			with self.subTest(default_book=default_book):
				rows = self.get_summary_rows("2025-09-08")
				self.assertEqual(rows["Bank Statement balance as per General Ledger"].debit, 980)
				self.assertEqual(rows["Outstanding Cheques and Deposits to clear"].credit, 20)
				self.assertEqual(rows["Cheques and Deposits incorrectly cleared"].credit, 10)
				self.assertEqual(rows["Calculated Bank Statement balance"].debit, 990)
				self.assertEqual(get_account_balance(bank_account.name, "2025-09-08", "_Test Company"), 990)
				filters = frappe._dict(company="_Test Company", account=self.bank, report_date="2025-09-08")
				self.assertCountEqual([row.payment_entry for row in build_data(filters)], incorrectly_cleared)

	def test_finance_book_filter_includes_selected_book(self):
		from erpnext.accounts.report.cheques_and_deposits_incorrectly_cleared.cheques_and_deposits_incorrectly_cleared import (
			build_data,
		)

		books = [
			frappe.get_doc(doctype="Finance Book", finance_book_name=name).insert().name
			for name in ("_Test BRS Filter Default Book", "_Test BRS Filter Other Book")
		]
		frappe.db.set_value("Company", "_Test Company", "default_finance_book", books[0])
		opening = make_journal_entry(self.bank, "Cash - _TC", 1000, posting_date="2025-09-01", submit=True)
		self.clear(opening, "2025-09-01")

		incorrectly_cleared = {}
		for book in books:
			for posting_date, amount, clearance_date in (
				("2025-09-05", -10, None),
				("2025-09-10", -5, "2025-09-05"),
			):
				journal = make_journal_entry(
					self.bank, "Cash - _TC", amount, posting_date=posting_date, save=False
				)
				journal.finance_book = book
				journal.submit()
				frappe.db.set_value("Journal Entry", journal.name, "finance_book", book)
				if clearance_date:
					self.clear(journal, clearance_date)
					incorrectly_cleared[book] = journal.name

		for book in books:
			with self.subTest(finance_book=book):
				rows = self.get_summary_rows("2025-09-08", finance_book=book)
				self.assertEqual(rows["Bank Statement balance as per General Ledger"].debit, 990)
				self.assertEqual(rows["Outstanding Cheques and Deposits to clear"].credit, 10)
				self.assertEqual(rows["Cheques and Deposits incorrectly cleared"].credit, 5)
				self.assertEqual(rows["Calculated Bank Statement balance"].debit, 995)
				filters = frappe._dict(
					company="_Test Company", account=self.bank, report_date="2025-09-08", finance_book=book
				)
				self.assertEqual(
					[row.payment_entry for row in build_data(filters)], [incorrectly_cleared[book]]
				)

		with self.subTest(finance_book=None):
			rows = self.get_summary_rows("2025-09-08")
			self.assertEqual(rows["Bank Statement balance as per General Ledger"].debit, 1000)
			self.assertEqual(rows["Calculated Bank Statement balance"].debit, 1000)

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
		self.assertTrue(execute(filters)[1])

	def test_vouchers_cleared_before_posting_date_are_signed(self):
		opening = make_journal_entry(self.bank, "Cash - _TC", 10000, posting_date="2025-09-01", submit=True)
		self.clear(opening, "2025-09-01")
		self.clear(self.make_payment("Pay", 1000), "2025-09-05")
		self.clear(self.make_payment("Receive", 500), "2025-09-05")
		self.clear(self.make_paid_purchase_invoice(rate=400), "2025-09-05")

		rows = self.get_summary_rows("2025-09-08")

		self.assertEqual(rows["Cheques and Deposits incorrectly cleared"].credit, 900)
		self.assertEqual(rows["Calculated Bank Statement balance"].debit, 9100)

	def test_foreign_currency_invoices_listed_in_bank_currency(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		opening = make_journal_entry(self.bank, "Cash - _TC", 100000, posting_date="2025-09-01", submit=True)
		self.clear(opening, "2025-09-01")
		self.make_paid_purchase_invoice(
			rate=100, supplier="_Test Supplier USD", currency="USD", conversion_rate=80
		)
		pos_invoice = create_sales_invoice(
			posting_date="2025-09-10",
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=80,
			rate=50,
			do_not_save=True,
		)
		pos_invoice.is_pos = 1
		pos_invoice.set_posting_time = 1
		pos_invoice.append("payments", {"mode_of_payment": self.make_mode_of_payment(), "amount": 50})
		pos_invoice.insert()
		pos_invoice.submit()

		rows = self.get_summary_rows("2025-09-10", include_pos_transactions=1)

		self.assertEqual(rows["Bank Statement balance as per General Ledger"].debit, 96000)
		self.assertEqual(rows["Outstanding Cheques and Deposits to clear"].debit, 4000)
		self.assertEqual(rows["Outstanding Cheques and Deposits to clear"].credit, 8000)
		self.assertEqual(rows["Calculated Bank Statement balance"].debit, 100000)

	def test_invoice_paid_from_bank_in_third_currency(self):
		self.bank = create_account(
			account_name="_Test BRS EUR Bank",
			parent_account="Bank Accounts - _TC",
			account_type="Bank",
			company="_Test Company",
			account_currency="EUR",
		)
		with patch.object(PurchaseInvoice, "validate_cash_bank_account_currency"):
			invoice = self.make_paid_purchase_invoice(
				rate=100, supplier="_Test Supplier USD", currency="USD", conversion_rate=80
			)

		rows = self.get_summary_rows("2025-09-10")

		self.assertEqual(rows[invoice.name].credit, 100)
		self.assertEqual(rows["Bank Statement balance as per General Ledger"].credit, 100)
		self.assertEqual(rows["Calculated Bank Statement balance"].credit, 0)

	def get_summary_rows(self, report_date, **filters):
		filters = frappe._dict(company="_Test Company", account=self.bank, report_date=report_date, **filters)
		return {
			row["payment_entry"]: frappe._dict(row) for row in execute(filters)[1] if row.get("payment_entry")
		}

	def make_payment(self, payment_type, amount):
		is_pay = payment_type == "Pay"
		payment = create_payment_entry(
			payment_type=payment_type,
			party_type="Supplier" if is_pay else "Customer",
			party="_Test Supplier" if is_pay else "_Test Customer",
			paid_from=self.bank if is_pay else "Debtors - _TC",
			paid_to="Creditors - _TC" if is_pay else self.bank,
			paid_amount=amount,
		)
		payment.posting_date = "2025-09-10"
		payment.submit()
		return payment

	def make_paid_purchase_invoice(self, **args):
		invoice = make_purchase_invoice(
			posting_date="2025-09-10", qty=1, is_paid=1, cash_bank_account=self.bank, do_not_save=True, **args
		)
		invoice.set_posting_time = 1
		invoice.insert()
		invoice.paid_amount = invoice.grand_total
		invoice.submit()
		return invoice

	def make_mode_of_payment(self):
		mode_of_payment = frappe.get_doc(
			{
				"doctype": "Mode of Payment",
				"mode_of_payment": "_Test BRS Bank Transfer",
				"type": "Bank",
				"accounts": [{"company": "_Test Company", "default_account": self.bank}],
			}
		)
		return mode_of_payment.insert(ignore_if_duplicate=True).name

	def clear(self, voucher, clearance_date):
		frappe.db.set_value(voucher.doctype, voucher.name, "clearance_date", clearance_date)

	@if_lending_app_installed
	def test_loan_entries_in_bank_reco_statement(self):
		from lending.loan_management.doctype.loan.test_loan import create_loan_accounts

		from erpnext.accounts.doctype.bank_transaction.test_bank_transaction import (
			create_loan_and_repayment,
		)

		create_loan_accounts()

		repayment_entry = create_loan_and_repayment()

		filters = frappe._dict(
			{
				"company": "Test Company",
				"account": "Payment Account - _TC",
				"report_date": "2018-10-30",
			}
		)
		result = execute(filters)

		self.assertEqual(result[1][0].payment_entry, repayment_entry.name)
