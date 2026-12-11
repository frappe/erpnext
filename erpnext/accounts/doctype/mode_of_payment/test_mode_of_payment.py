# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.permissions import add_user_permission
from frappe.tests.utils import FrappeTestCase

from erpnext.accounts.doctype.journal_entry.journal_entry import get_default_bank_cash_account
from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account

COMPANY = "_Test Company"


class TestModeofPayment(FrappeTestCase):
	"""Mode of Payment validates its per-company default accounts (account company
	must match the row, no company twice) and blocks disabling while a POS Profile
	still references it."""

	def setUp(self):
		frappe.set_user("Administrator")

	def make_mop(self, accounts=None, enabled=1):
		doc = frappe.new_doc("Mode of Payment")
		doc.mode_of_payment = f"_Test MoP {frappe.generate_hash(length=6)}"
		doc.type = "General"
		doc.enabled = enabled
		for company, account in accounts or []:
			doc.append("accounts", {"company": company, "default_account": account})
		return doc

	def test_valid_mode_of_payment_saves(self):
		for account in ("_Test Bank - _TC", "Cash - _TC", "Debtors - _TC"):
			with self.subTest(account=account):
				doc = self.make_mop(accounts=[(COMPANY, account)]).insert()
				self.assertTrue(doc.name)

	def test_invalid_default_accounts_are_rejected(self):
		disabled = frappe.db.get_value("Account", "Cash - _TC", "disabled")
		try:
			frappe.db.set_value("Account", "Cash - _TC", "disabled", 1)
			for account, error in (
				("Bank Accounts - _TC", "must be a ledger account"),
				("Sales - _TC", "must be a ledger account"),
				("Creditors - _TC", "must be a ledger account"),
				("Cash - _TC", "is disabled"),
			):
				with self.subTest(account=account):
					doc = self.make_mop(accounts=[(COMPANY, account)])
					with self.assertRaisesRegex(frappe.ValidationError, error):
						doc.insert()
		finally:
			frappe.db.set_value("Account", "Cash - _TC", "disabled", disabled)

	def test_disabled_mode_cannot_be_used_on_transactions(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		mode = self.make_mop(accounts=[(COMPANY, "Cash - _TC")]).insert()
		payment = create_payment_entry()
		payment.mode_of_payment = mode.name
		payment.insert()
		mode.enabled = 0
		mode.save()
		with self.assertRaisesRegex(frappe.ValidationError, "Mode of Payment .* is disabled"):
			payment.submit()

		payment.reload()
		mode.enabled = 1
		mode.save()
		payment.submit()
		self.assertEqual(payment.docstatus, 1)
		mode.enabled = 0
		mode.save()
		payment.cancel()
		self.assertEqual(payment.docstatus, 2)

		invoice = create_sales_invoice()
		request = frappe.get_doc(
			{
				"doctype": "Payment Request",
				"payment_request_type": "Inward",
				"company": invoice.company,
				"reference_doctype": invoice.doctype,
				"reference_name": invoice.name,
				"grand_total": invoice.grand_total,
				"currency": invoice.currency,
				"mode_of_payment": mode.name,
				"mute_email": 1,
			}
		)
		with self.assertRaisesRegex(frappe.ValidationError, "Mode of Payment .* is disabled"):
			request.insert()

		invoice = create_sales_invoice(is_pos=1, do_not_save=True)
		invoice.append("payments", {"mode_of_payment": mode.name, "amount": 100, "account": "Cash - _TC"})
		with self.assertRaisesRegex(frappe.ValidationError, "Mode of Payment .* is disabled"):
			invoice.insert()

	def test_account_of_wrong_company_throws(self):
		other_account = frappe.db.get_value("Account", {"company": "_Test Company 1", "is_group": 0}, "name")
		self.assertTrue(other_account, "need a non-group account in _Test Company 1")
		doc = self.make_mop(accounts=[(COMPANY, other_account)])
		self.assertRaises(frappe.ValidationError, doc.insert)

	def test_repeating_company_throws(self):
		doc = self.make_mop(accounts=[(COMPANY, "Cash - _TC"), (COMPANY, "Debtors - _TC")])
		self.assertRaises(frappe.ValidationError, doc.insert)

	def test_disabling_mode_referenced_by_pos_profile_is_blocked(self):
		from erpnext.accounts.doctype.pos_profile.test_pos_profile import make_pos_profile

		make_pos_profile()  # its payments row references the "Cash" mode of payment
		cash = frappe.get_doc("Mode of Payment", "Cash")
		cash.enabled = 0
		with self.assertRaisesRegex(frappe.ValidationError, "Please remove them to disable this mode"):
			cash.save()
		self.assertEqual(frappe.db.get_value("Mode of Payment", "Cash", "enabled"), 1)

	def test_disabling_unreferenced_mode_succeeds(self):
		doc = self.make_mop(accounts=[(COMPANY, "Cash - _TC")], enabled=0)
		doc.insert()
		self.assertEqual(doc.enabled, 0)

	def test_default_account_lookup_needs_mode_of_payment_access(self):
		mop = self.make_mop(accounts=[(COMPANY, "Cash - _TC")]).insert()

		# both roles can select the company (and Auditor can read accounts) but not the mode of payment
		with self.set_user(self.make_user("mop-desk-user@example.com", "Desk User")):
			with self.assertRaises(frappe.PermissionError):
				get_bank_cash_account(mop.name, COMPANY)

		with self.set_user(self.make_user("mop-auditor@example.com", "Auditor")):
			with self.assertRaises(frappe.PermissionError):
				get_default_bank_cash_account(COMPANY, "Cash", mode_of_payment=mop.name)

		with self.set_user(self.make_user("mop-sales-user@example.com", "Sales User")):
			self.assertEqual(get_bank_cash_account(mop.name, COMPANY), {"account": "Cash - _TC"})

	def test_default_account_lookup_ignores_other_company_rows(self):
		mop = self.make_mop(accounts=[(COMPANY, "Cash - _TC"), ("_Test Company 1", "Cash - _TC1")]).insert()
		user = self.make_user("mop-company-user@example.com", "Accounts User")
		add_user_permission("Company", COMPANY, user)

		with self.set_user(user):
			self.assertEqual(get_bank_cash_account(mop.name, COMPANY), {"account": "Cash - _TC"})
			self.assertEqual(
				get_default_bank_cash_account(COMPANY, "Cash", mode_of_payment=mop.name)["account"],
				"Cash - _TC",
			)

		other_mop = self.make_mop(accounts=[(COMPANY, "Cash - _TC")]).insert()
		add_user_permission("Mode of Payment", other_mop.name, user)

		with self.set_user(user):
			with self.assertRaises(frappe.PermissionError):
				get_bank_cash_account(mop.name, COMPANY)

	def test_default_account_lookup_checks_returned_account(self):
		allowed_mop = self.make_mop(accounts=[(COMPANY, "Cash - _TC")]).insert()
		restricted_mop = self.make_mop(accounts=[(COMPANY, "_Test Bank - _TC")]).insert()
		user = self.make_user("mop-account-user@example.com", "Accounts User")
		add_user_permission("Account", "Cash - _TC", user, applicable_for="Account")

		with self.set_user(user):
			self.assertEqual(get_bank_cash_account(allowed_mop.name, COMPANY), {"account": "Cash - _TC"})
			with self.assertRaises(frappe.PermissionError):
				get_bank_cash_account(restricted_mop.name, COMPANY)

	def make_user(self, email, role=None):
		user = frappe.new_doc("User")
		user.email = email
		user.first_name = email.split("@")[0]
		user.send_welcome_email = 0
		if role:
			user.append("roles", {"role": role})
		return user.insert().name


def set_default_account_for_mode_of_payment(mode_of_payment, company, account):
	mode_of_payment.reload()
	if frappe.db.exists(
		"Mode of Payment Account", {"parent": mode_of_payment.mode_of_payment, "company": company}
	):
		frappe.db.set_value(
			"Mode of Payment Account",
			{"parent": mode_of_payment.mode_of_payment, "company": company},
			"default_account",
			account,
		)
		return

	mode_of_payment.append("accounts", {"company": company, "default_account": account})
	mode_of_payment.save()
