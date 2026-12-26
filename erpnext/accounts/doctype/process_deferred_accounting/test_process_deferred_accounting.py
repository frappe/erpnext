# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate

from erpnext.accounts import deferred_revenue
from erpnext.accounts.deferred_revenue import (
	book_deferred_income_or_expense,
	build_conditions,
	convert_deferred_expense_to_expense,
	convert_deferred_revenue_to_income,
	process_deferred_accounting,
)
from erpnext.accounts.doctype.account.test_account import create_account
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import (
	check_gl_entries,
	create_sales_invoice,
)
from erpnext.accounts.utils import FiscalYearError, get_fiscal_year
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.tests.utils import ERPNextTestSuite


class TestProcessDeferredAccounting(ERPNextTestSuite):
	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Days", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_invoice_submitted_after_its_service_month_is_processed(self):
		"""A later run books an invoice whose service ended before the run's start date"""
		deferred_account = create_account(
			account_name="Deferred Revenue for Late Invoice",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.no_of_months = 12
		item.save()

		si = create_sales_invoice(item=item.name, rate=3100, posting_date="2026-10-31", do_not_submit=True)
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2026-10-01"
		si.items[0].service_end_date = "2026-10-31"
		si.items[0].deferred_revenue_account = deferred_account
		si.save()

		def process_deferred_accounting(start_date, end_date):
			frappe.get_doc(
				doctype="Process Deferred Accounting",
				posting_date=end_date,
				start_date=start_date,
				end_date=end_date,
				type="Income",
				company="_Test Company",
			).submit()

		# October is processed before the invoice is submitted
		process_deferred_accounting("2026-10-01", "2026-10-31")
		si.submit()
		process_deferred_accounting("2026-11-01", "2026-11-30")
		process_deferred_accounting("2026-12-01", "2026-12-31")

		# Booked once, on the last service day
		income = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": si.name, "account": "Sales - _TC", "is_cancelled": 0},
			fields=["posting_date", "credit"],
		)
		self.assertEqual([(str(row.posting_date), row.credit) for row in income], [("2026-10-31", 3100.0)])

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Months", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_failed_invoice_does_not_stop_other_invoices(self):
		"""An invoice that fails to post leaves the next invoice in the run fully booked"""
		deferred_account = create_account(
			account_name="Deferred Revenue for Failed Run",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.no_of_months = 3
		item.save()

		def make_invoice():
			si = create_sales_invoice(
				item=item.name, rate=3000, posting_date="2026-08-01", do_not_submit=True
			)
			si.items[0].enable_deferred_revenue = 1
			si.items[0].service_start_date = "2026-08-01"
			si.items[0].service_end_date = "2026-10-31"
			si.items[0].deferred_revenue_account = deferred_account
			si.save()
			si.submit()
			si.reload()
			return si

		failing, healthy = make_invoice(), make_invoice()
		post_gl_entries = deferred_revenue.make_gl_entries

		def post(doc, *args, **kwargs):
			if doc.name == failing.name:
				frappe.flags.deferred_accounting_error = True
				return False
			return post_gl_entries(doc, *args, **kwargs)

		with (
			patch.dict(frappe.flags, {"deferred_accounting_error": False}),
			patch.object(deferred_revenue, "make_gl_entries", side_effect=post),
		):
			for si in (failing, healthy):
				book_deferred_income_or_expense(si, None, "2026-11-30")

		booked = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": healthy.name, "account": deferred_account, "debit": [">", 0]},
			pluck="posting_date",
			order_by="posting_date",
		)
		self.assertEqual([str(d) for d in booked], ["2026-08-31", "2026-09-30", "2026-10-31"])

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Days", "submit_journal_entries": 1},
	)
	def test_failed_first_posting_keeps_the_run(self):
		"""A posting to a disabled account is undone alone, without the run that made it"""
		deferred_account = create_account(
			account_name="Deferred Revenue for Failed Posting",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)
		income_account = create_account(
			account_name="Income for Failed Posting",
			parent_account="Direct Income - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.no_of_months = 1
		item.save()

		si = create_sales_invoice(item=item.name, rate=3100, posting_date="2026-10-01", do_not_submit=True)
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2026-10-01"
		si.items[0].service_end_date = "2026-10-31"
		si.items[0].income_account = income_account
		si.items[0].deferred_revenue_account = deferred_account
		si.save()
		si.submit()
		si.reload()
		frappe.db.set_value("Account", income_account, "disabled", 1)

		end_date = getdate("2026-10-31")
		pda = frappe.get_doc(
			doctype="Process Deferred Accounting",
			company="_Test Company",
			type="Income",
			posting_date=end_date,
			start_date=getdate("2026-10-01"),
			end_date=end_date,
		).insert()
		for via_journal_entry in (0, 1):
			with (
				self.subTest(via_journal_entry=via_journal_entry),
				self.change_settings(
					"Accounts Settings", {"book_deferred_entries_via_journal_entry": via_journal_entry}
				),
				patch.dict(frappe.flags, {"deferred_accounting_error": False}),
			):
				book_deferred_income_or_expense(si, pda.name, end_date)

				self.assertTrue(frappe.flags.deferred_accounting_error)
				self.assertTrue(frappe.db.exists(pda.doctype, pda.name))
				# The journal entry saves, then fails to submit: the save is undone too
				self.assertFalse(frappe.db.exists("Journal Entry", {"process_deferred_accounting": pda.name}))

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Days", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_period_with_base_amount_rounding_to_zero_is_skipped(self):
		"""Periods worth less than 0.01 INR are skipped, and the last period books the whole amount"""
		expense_account, deferred_account = (
			create_account(
				account_name=account_name,
				parent_account=parent_account,
				company="_Test Company",
				account_currency="USD",
			)
			for account_name, parent_account in (
				("_Test Expense USD for Deferred", "Indirect Expenses - _TC"),
				("_Test Deferred Expense USD", "Current Assets - _TC"),
			)
		)
		item = create_item(
			"_Test Non Stock Item for Deferred Expense", is_stock_item=0, is_purchase_item=True
		)

		# 10 USD at 0.001 is 0.01 INR, over 92 days
		pi = make_purchase_invoice(
			item=item.name,
			qty=1,
			rate=10,
			supplier="_Test Supplier USD",
			currency="USD",
			conversion_rate=0.001,
			expense_account=expense_account,
			posting_date="2026-08-01",
			do_not_save=True,
		)
		pi.set_posting_time = 1
		pi.items[0].enable_deferred_expense = 1
		pi.items[0].service_start_date = "2026-08-01"
		pi.items[0].service_end_date = "2026-10-31"
		pi.items[0].deferred_expense_account = deferred_account
		pi.save()
		pi.submit()
		pi.reload()

		book_deferred_income_or_expense(pi, None, "2026-10-31")

		booked = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": pi.name, "account": deferred_account, "credit": [">", 0]},
			fields=["posting_date", "credit", "credit_in_account_currency"],
		)
		self.assertEqual(
			[(str(row.posting_date), row.credit, row.credit_in_account_currency) for row in booked],
			[("2026-10-31", 0.01, 10.0)],
		)

	def test_creation_of_ledger_entry_on_submit(self):
		"""test creation of gl entries on submission of document"""
		change_acc_settings(acc_frozen_till_date="2023-05-31", book_deferred_entries_based_on="Months")

		deferred_account = create_account(
			account_name="Deferred Revenue for Accounts Frozen",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.deferred_revenue_account = deferred_account
		item.no_of_months = 12
		item.save()

		si = create_sales_invoice(
			item=item.name, rate=3000, update_stock=0, posting_date="2023-07-01", do_not_submit=True
		)
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2023-05-01"
		si.items[0].service_end_date = "2023-07-31"
		si.items[0].deferred_revenue_account = deferred_account
		si.save()
		si.submit()

		original_gle = [
			["Debtors - _TC", 3000.0, 0, "2023-07-01"],
			[deferred_account, 0.0, 3000, "2023-07-01"],
		]

		check_gl_entries(self, si.name, original_gle, "2023-07-01")

		process_deferred_accounting = frappe.get_doc(
			doctype="Process Deferred Accounting",
			posting_date="2023-07-01",
			start_date="2023-05-01",
			end_date="2023-06-30",
			type="Income",
			company="_Test Company",
		)

		process_deferred_accounting.insert()
		process_deferred_accounting.submit()

		expected_gle = [
			["Debtors - _TC", 3000, 0.0, "2023-07-01"],
			[deferred_account, 0.0, 3000, "2023-07-01"],
			["Sales - _TC", 0.0, 1000, "2023-06-30"],
			[deferred_account, 1000, 0.0, "2023-06-30"],
			["Sales - _TC", 0.0, 1000, "2023-06-30"],
			[deferred_account, 1000, 0.0, "2023-06-30"],
		]

		check_gl_entries(self, si.name, expected_gle, "2023-07-01")

		# cancel the process deferred accounting document
		process_deferred_accounting.cancel()

		# check if gl entries are cancelled
		check_gl_entries(self, si.name, original_gle, "2023-07-01")
		change_acc_settings()

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Days", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_run_ending_inside_last_service_month(self):
		"""A run that ends before the service end must not book the days after it"""
		deferred_account, si = make_invoice_processed_in_two_runs_of_june("Deferred Revenue for Run End")

		expected_gle = [
			[deferred_account, 3000.0, 0.0, "2026-04-30"],
			["Sales - _TC", 0.0, 3000.0, "2026-04-30"],
			[deferred_account, 3100.0, 0.0, "2026-05-31"],
			["Sales - _TC", 0.0, 3100.0, "2026-05-31"],
			[deferred_account, 1000.0, 0.0, "2026-06-10"],
			["Sales - _TC", 0.0, 1000.0, "2026-06-10"],
			[deferred_account, 500.0, 0.0, "2026-06-15"],
			["Sales - _TC", 0.0, 500.0, "2026-06-15"],
		]
		check_gl_entries(self, si.name, expected_gle, "2026-04-02")

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Months", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_run_ending_inside_last_service_month_on_months_basis(self):
		"""On the Months basis, 1-10 June is 10/30 of a month, not 10/30 of the remainder"""
		deferred_account, si = make_invoice_processed_in_two_runs_of_june(
			"Deferred Revenue for Months Run End"
		)

		# 2.5 months, 3,040 a month; 15 June books the rest
		expected_gle = [
			[deferred_account, 3040.0, 0.0, "2026-04-30"],
			["Sales - _TC", 0.0, 3040.0, "2026-04-30"],
			[deferred_account, 3040.0, 0.0, "2026-05-31"],
			["Sales - _TC", 0.0, 3040.0, "2026-05-31"],
			[deferred_account, 1013.33, 0.0, "2026-06-10"],
			["Sales - _TC", 0.0, 1013.33, "2026-06-10"],
			[deferred_account, 506.67, 0.0, "2026-06-15"],
			["Sales - _TC", 0.0, 506.67, "2026-06-15"],
		]
		check_gl_entries(self, si.name, expected_gle, "2026-04-02")

	def test_pda_submission_and_cancellation(self):
		pda = frappe.get_doc(
			doctype="Process Deferred Accounting",
			posting_date="2019-01-01",
			start_date="2019-01-01",
			end_date="2019-01-31",
			type="Income",
			company="_Test Company",
		)
		pda.submit()
		pda.cancel()

	def test_account_of_another_company_is_rejected(self):
		for process_type, parent_account in (
			("Income", "Current Liabilities - _TC1"),
			("Expense", "Current Assets - _TC1"),
		):
			with self.subTest(process_type=process_type):
				account = create_deferred_account(process_type, "_Test Company 1", parent_account)
				pda = make_process_deferred_accounting(process_type, "_Test Company", account=account)

				self.assertRaises(frappe.ValidationError, pda.insert)

	def test_date_outside_fiscal_year_is_rejected(self):
		# No Fiscal Year covers 2010
		pda = frappe.get_doc(
			doctype="Process Deferred Accounting",
			posting_date="2019-01-31",
			start_date="2010-12-01",
			end_date="2019-01-31",
			type="Expense",
			company="_Test Company",
		)
		self.assertRaises(FiscalYearError, pda.insert)

	def test_missing_fiscal_year_inside_the_period_is_rejected(self):
		def get_fiscal_year_without_2020(date, *args, **kwargs):
			if getdate(date).year == 2020:
				raise FiscalYearError("No Fiscal Year for 2020")
			return get_fiscal_year(date, *args, **kwargs)

		pda = frappe.get_doc(
			doctype="Process Deferred Accounting",
			posting_date="2021-01-31",
			start_date="2019-12-01",
			end_date="2021-01-31",
			type="Expense",
			company="_Test Company",
		)
		with patch(
			"erpnext.accounts.doctype.process_deferred_accounting.process_deferred_accounting.get_fiscal_year",
			side_effect=get_fiscal_year_without_2020,
		):
			self.assertRaises(FiscalYearError, pda.insert)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"automatically_process_deferred_accounting_entry": 1}
	)
	def test_scheduled_run_continues_after_a_company_fails(self):
		def get_fiscal_year_failing_for_test_company_1(*args, **kwargs):
			if kwargs.get("company") == "_Test Company 1":
				raise FiscalYearError("No Fiscal Year for _Test Company 1")
			return get_fiscal_year(*args, **kwargs)

		existing = set(frappe.get_all("Process Deferred Accounting", pluck="name"))

		# Error Log is stored outside the site database, so check the call instead of the table
		with (
			patch(
				"erpnext.accounts.doctype.process_deferred_accounting.process_deferred_accounting.get_fiscal_year",
				side_effect=get_fiscal_year_failing_for_test_company_1,
			),
			patch("frappe.log_error") as log_error,
		):
			process_deferred_accounting()

		runs = frappe.get_all(
			"Process Deferred Accounting",
			filters={"name": ["not in", existing or [""]], "docstatus": 1},
			fields=["company", "type"],
		)
		self.assertEqual(
			sorted(run.type for run in runs if run.company == "_Test Company"), ["Expense", "Income"]
		)
		self.assertFalse([run for run in runs if run.company == "_Test Company 1"])

		# Both types failed for _Test Company 1 and were logged against it, _Test Company was not
		failed_companies = [
			call.kwargs.get("reference_name")
			for call in log_error.call_args_list
			if call.kwargs.get("reference_doctype") == "Company"
		]
		self.assertEqual(failed_companies.count("_Test Company 1"), 2)
		self.assertNotIn("_Test Company", failed_companies)

	def test_revenue_account_filter_books_only_invoices_of_the_company(self):
		account = create_deferred_account("Income", "_Test Company 1", "Current Liabilities - _TC1")
		si = make_deferred_sales_invoice_for_test_company_1(account)
		pda = make_process_deferred_accounting("Income", "_Test Company").insert()

		conditions = build_conditions("Income", account, "_Test Company")
		convert_deferred_revenue_to_income(pda.name, "2023-05-01", "2023-06-30", conditions)
		self.assertFalse(get_deferred_gl_entries(si.name))

		conditions = build_conditions("Income", account, "_Test Company 1")
		convert_deferred_revenue_to_income(pda.name, "2023-05-01", "2023-06-30", conditions)
		self.assertTrue(get_deferred_gl_entries(si.name))

	def test_expense_account_filter_books_only_invoices_of_the_company(self):
		account = create_deferred_account("Expense", "_Test Company 1", "Current Assets - _TC1")
		pi = make_deferred_purchase_invoice_for_test_company_1(account)
		pda = make_process_deferred_accounting("Expense", "_Test Company").insert()

		conditions = build_conditions("Expense", account, "_Test Company")
		convert_deferred_expense_to_expense(pda.name, "2023-05-01", "2023-06-30", conditions)
		self.assertFalse(get_deferred_gl_entries(pi.name))

		conditions = build_conditions("Expense", account, "_Test Company 1")
		convert_deferred_expense_to_expense(pda.name, "2023-05-01", "2023-06-30", conditions)
		self.assertTrue(get_deferred_gl_entries(pi.name))


def make_invoice_processed_in_two_runs_of_june(account_name):
	"""Invoice of 7,600 for 1 April-15 June 2026, processed up to 10 June and then up to 30 June."""
	deferred_account = create_account(
		account_name=account_name,
		parent_account="Current Liabilities - _TC",
		company="_Test Company",
	)

	item = create_item("_Test Item for Deferred Accounting")
	item.enable_deferred_revenue = 1
	item.no_of_months = 12
	item.save()

	# 76 days at 100 a day
	si = create_sales_invoice(item=item.name, rate=7600, posting_date="2026-04-01", do_not_submit=True)
	si.items[0].enable_deferred_revenue = 1
	si.items[0].service_start_date = "2026-04-01"
	si.items[0].service_end_date = "2026-06-15"
	si.items[0].deferred_revenue_account = deferred_account
	si.save()
	si.submit()

	for start_date, end_date in (("2026-04-01", "2026-06-10"), ("2026-06-11", "2026-06-30")):
		frappe.get_doc(
			doctype="Process Deferred Accounting",
			posting_date=end_date,
			start_date=start_date,
			end_date=end_date,
			type="Income",
			company="_Test Company",
		).submit()

	return deferred_account, si


def create_deferred_account(process_type, company, parent_account):
	return create_account(
		account_name=f"_Test Deferred {process_type} for Company Filter",
		parent_account=parent_account,
		company=company,
	)


def make_process_deferred_accounting(process_type, company, account=None):
	return frappe.get_doc(
		doctype="Process Deferred Accounting",
		posting_date="2023-07-01",
		start_date="2023-05-01",
		end_date="2023-06-30",
		type=process_type,
		company=company,
		account=account,
	)


def make_deferred_sales_invoice_for_test_company_1(deferred_account):
	si = create_sales_invoice(
		company="_Test Company 1",
		debit_to="Debtors - _TC1",
		cost_center="Main - _TC1",
		income_account="Sales - _TC1",
		expense_account="Cost of Goods Sold - _TC1",
		warehouse="Stores - _TC1",
		currency="USD",
		rate=3000,
		posting_date="2023-07-01",
		do_not_submit=True,
	)
	si.items[0].enable_deferred_revenue = 1
	si.items[0].service_start_date = "2023-05-01"
	si.items[0].service_end_date = "2023-07-31"
	si.items[0].deferred_revenue_account = deferred_account
	si.save()
	return si.submit()


def make_deferred_purchase_invoice_for_test_company_1(deferred_account):
	item = create_item("_Test Non Stock Item for Deferred Expense", is_stock_item=0, is_purchase_item=True)
	pi = make_purchase_invoice(
		company="_Test Company 1",
		item=item.name,
		qty=1,
		rate=3000,
		currency="USD",
		cost_center="Main - _TC1",
		expense_account="Cost of Goods Sold - _TC1",
		warehouse="Stores - _TC1",
		do_not_save=True,
	)
	pi.set_posting_time = 1
	pi.posting_date = "2023-07-01"
	pi.items[0].enable_deferred_expense = 1
	pi.items[0].service_start_date = "2023-05-01"
	pi.items[0].service_end_date = "2023-07-31"
	pi.items[0].deferred_expense_account = deferred_account
	pi.save()
	return pi.submit()


def get_deferred_gl_entries(voucher_no):
	return frappe.get_all(
		"GL Entry",
		filters={
			"voucher_no": voucher_no,
			"against_voucher_type": "Process Deferred Accounting",
			"is_cancelled": 0,
		},
		pluck="name",
	)


def change_acc_settings(
	company="_Test Company", acc_frozen_till_date=None, book_deferred_entries_based_on="Days"
):
	acc_settings = frappe.get_doc("Accounts Settings", "Accounts Settings")
	acc_settings.book_deferred_entries_based_on = book_deferred_entries_based_on
	frappe.db.set_value("Company", company, "accounts_frozen_till_date", acc_frozen_till_date)
	acc_settings.save()
