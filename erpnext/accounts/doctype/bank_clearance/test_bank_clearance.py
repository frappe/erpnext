# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import json

import frappe
from frappe.utils import add_months, getdate

from erpnext.accounts.doctype.mode_of_payment.test_mode_of_payment import (
	set_default_account_for_mode_of_payment,
)
from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.tests.utils import ERPNextTestSuite, if_lending_app_installed, if_lending_app_not_installed


class TestBankClearance(ERPNextTestSuite):
	def setUp(self):
		frappe.clear_cache()
		make_bank_account()
		add_transactions()

	# Basic test case to test if bank clearance tool doesn't break
	# Detailed test can be added later
	@if_lending_app_not_installed
	def test_bank_clearance(self):
		bank_clearance = frappe.get_doc("Bank Clearance")
		bank_clearance.account = "_Test Bank Clearance - _TC"
		bank_clearance.from_date = add_months(getdate(), -1)
		bank_clearance.to_date = getdate()
		bank_clearance.get_payment_entries()
		self.assertEqual(len(bank_clearance.payment_entries), 1)

	def test_bank_clearance_needs_access_to_the_account(self):
		user = make_user_restricted_to_company("_Test Company 1")
		bank_clearance = frappe.get_doc("Bank Clearance")
		bank_clearance.account = "_Test Bank Clearance - _TC"
		bank_clearance.from_date = add_months(getdate(), -1)
		bank_clearance.to_date = getdate()

		frappe.set_user(user)
		try:
			self.assertRaises(frappe.PermissionError, bank_clearance.get_payment_entries)
		finally:
			frappe.set_user("Administrator")

		self.assertEqual(bank_clearance.payment_entries, [])

	@if_lending_app_installed
	def test_bank_clearance_with_loan(self):
		from lending.loan_management.doctype.loan.test_loan import (
			create_loan,
			create_loan_accounts,
			create_loan_product,
			create_repayment_entry,
			make_loan_disbursement_entry,
		)

		def create_loan_masters():
			create_loan_product(
				"Clearance Loan",
				"Clearance Loan",
				2000000,
				13.5,
				25,
				0,
				5,
				"Cash",
				"_Test Bank Clearance - _TC",
				"_Test Bank Clearance - _TC",
				"Loan Account - _TC",
				"Interest Income Account - _TC",
				"Penalty Income Account - _TC",
			)

		def make_loan():
			loan = create_loan(
				"_Test Customer",
				"Clearance Loan",
				280000,
				"Repay Over Number of Periods",
				20,
				applicant_type="Customer",
			)
			loan.submit()
			make_loan_disbursement_entry(loan.name, loan.loan_amount, disbursement_date=getdate())
			repayment_entry = create_repayment_entry(loan.name, "_Test Customer", getdate(), loan.loan_amount)
			repayment_entry.save()
			repayment_entry.submit()

		create_loan_accounts()
		create_loan_masters()
		make_loan()

		bank_clearance = frappe.get_doc("Bank Clearance")
		bank_clearance.account = "_Test Bank Clearance - _TC"
		bank_clearance.from_date = add_months(getdate(), -1)
		bank_clearance.to_date = getdate()
		bank_clearance.get_payment_entries()
		self.assertEqual(len(bank_clearance.payment_entries), 3)

	def test_bank_clearance_rejects_account_of_another_bank_account(self):
		bank_account = make_company_bank_account("_Test Bank Clearance Other")

		bank_clearance = frappe.get_doc("Bank Clearance")
		bank_clearance.bank_account = bank_account
		bank_clearance.account = "_Test Bank Clearance - _TC"
		bank_clearance.from_date = add_months(getdate(), -1)
		bank_clearance.to_date = getdate()

		self.assertRaises(frappe.ValidationError, bank_clearance.get_payment_entries)
		self.assertEqual(bank_clearance.payment_entries, [])

	def test_bank_clearance_with_bank_account_of_the_account(self):
		bank_account = make_company_bank_account("_Test Bank Clearance Own")

		bank_clearance = frappe.get_doc("Bank Clearance")
		bank_clearance.bank_account = bank_account
		bank_clearance.account = frappe.db.get_value("Bank Account", bank_account, "account")
		bank_clearance.from_date = add_months(getdate(), -1)
		bank_clearance.to_date = getdate()
		bank_clearance.get_payment_entries()

		self.assertEqual(bank_clearance.payment_entries, [])

	def test_update_clearance_date_on_si(self):
		sales_invoice = make_pos_sales_invoice()

		date = getdate()
		bank_clearance = frappe.get_doc("Bank Clearance")
		bank_clearance.account = "_Test Bank Clearance - _TC"
		bank_clearance.from_date = add_months(date, -1)
		bank_clearance.to_date = date
		bank_clearance.include_pos_transactions = 1
		bank_clearance.get_payment_entries()

		self.assertNotEqual(len(bank_clearance.payment_entries), 0)
		for payment in bank_clearance.payment_entries:
			if payment.payment_entry == sales_invoice.name:
				payment.clearance_date = date

		bank_clearance.update_clearance_date()

		si_clearance_date = frappe.db.get_value(
			"Sales Invoice Payment",
			{"parent": sales_invoice.name, "account": bank_clearance.account},
			"clearance_date",
		)

		self.assertEqual(si_clearance_date, date)

		version = frappe.get_last_doc(
			"Version", filters={"ref_doctype": sales_invoice.doctype, "docname": sales_invoice.name}
		)
		self.assertEqual(json.loads(version.data)["updater_reference"]["doctype"], "Bank Clearance")


def make_bank_account():
	if not frappe.db.get_value("Account", "_Test Bank Clearance - _TC"):
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_type": "Bank",
				"account_name": "_Test Bank Clearance",
				"company": "_Test Company",
				"parent_account": "Bank Accounts - _TC",
			}
		).insert()


def make_company_bank_account(account_name):
	account = frappe.get_doc(
		{
			"doctype": "Account",
			"account_type": "Bank",
			"account_name": f"{account_name} {frappe.generate_hash(length=6)}",
			"company": "_Test Company",
			"parent_account": "Bank Accounts - _TC",
		}
	).insert()
	frappe.get_doc({"doctype": "Bank", "bank_name": "_Test Clearance Bank"}).insert(ignore_if_duplicate=True)
	return (
		frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": account.account_name,
				"bank": "_Test Clearance Bank",
				"is_company_account": 1,
				"company": "_Test Company",
				"account": account.name,
			}
		)
		.insert()
		.name
	)


def add_transactions():
	make_payment_entry()


def make_payment_entry():
	pi = make_purchase_invoice(
		supplier="_Test Supplier",
		supplier_warehouse="_Test Warehouse - _TC",
		expense_account="Cost of Goods Sold - _TC",
		uom="Nos",
		qty=1,
		rate=690,
	)
	pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Bank Clearance - _TC")
	pe.reference_no = "Conrad Oct 18"
	pe.reference_date = "2018-10-24"
	pe.insert()
	pe.submit()


def make_pos_sales_invoice():
	mode_of_payment = frappe.get_doc({"doctype": "Mode of Payment", "name": "Cash"})

	if not frappe.db.get_value("Mode of Payment Account", {"company": "_Test Company", "parent": "Cash"}):
		mode_of_payment.append(
			"accounts", {"company": "_Test Company", "default_account": "_Test Bank Clearance - _TC"}
		)
		mode_of_payment.save()

	mode_of_payment = frappe.get_doc("Mode of Payment", "Wire Transfer")

	set_default_account_for_mode_of_payment(mode_of_payment, "_Test Company", "_Test Bank Clearance - _TC")

	si = create_sales_invoice(
		customer="_Test Customer", item="_Test Item", is_pos=1, qty=1, rate=1000, do_not_save=1
	)
	si.set("payments", [])
	si.append("payments", {"mode_of_payment": "Wire Transfer", "amount": 1000})
	si.insert()
	si.submit()

	return si


def make_user_restricted_to_company(company):
	user = "test_bank_clearance@example.com"
	if not frappe.db.exists("User", user):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": user,
				"first_name": "Bank Clearance",
				"roles": [{"role": "Accounts User"}],
			}
		).insert()
	frappe.permissions.add_user_permission("Company", company, user)
	return user
