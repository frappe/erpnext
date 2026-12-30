# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe.utils import flt

from erpnext.accounts.default_accounts import ROUND_OFF, set_default_account
from erpnext.accounts.doctype.account_closing_balance.account_closing_balance import (
	set_amount_in_reporting_currency,
)
from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.general_ledger import (
	get_debit_credit_difference,
	get_round_off_account_and_cost_center,
	make_round_off_gle,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestGLEntry(ERPNextTestSuite):
	def test_debit_credit_difference_ignores_float_drift(self):
		gl_map = [
			frappe._dict(debit=debit, credit=credit)
			for debit, credit in [(98765432.12345, 0)] * 1000 + [(0, 98765432.12345)] * 1000
		]
		self.assertEqual(get_debit_credit_difference(gl_map, 5), (0, 0))

	def test_unregistered_party_type_is_rejected_without_a_party(self):
		entry = frappe.get_doc(doctype="GL Entry", account="Debtors - _TC", party_type="User", is_cancelled=0)
		self.assertRaises(frappe.ValidationError, entry.validate_party)

	def test_unregistered_party_type_on_untyped_account_is_rejected(self):
		from erpnext.accounts.doctype.account.test_account import create_account

		account = create_account(
			account_name="_Test Party Type Untyped",
			parent_account=frappe.get_value("Account", "Debtors - _TC", "parent_account"),
			company="_Test Company",
		)
		entry = frappe.get_doc(
			doctype="GL Entry", account=account, party_type="User", party="Administrator", is_cancelled=0
		)
		self.assertRaises(frappe.ValidationError, entry.validate_party)
		entry.is_cancelled = 1
		entry.validate_party()

	@ERPNextTestSuite.change_settings("Accounts Settings", {"enable_immutable_ledger": 1})
	def test_immutable_ledger_can_reverse_historical_unregistered_party(self):
		from erpnext.accounts.doctype.account.test_account import create_account

		account = create_account(
			account_name="_Test Historical Party Type",
			parent_account=frappe.get_value("Account", "Debtors - _TC", "parent_account"),
			company="_Test Company",
		)
		journal = make_journal_entry(account, "_Test Cash - _TC", 10, submit=True)
		entry = frappe.get_value("GL Entry", {"voucher_no": journal.name, "account": account}, "name")
		# Simulate a ledger entry posted before Party Type validation existed.
		frappe.db.set_value("GL Entry", entry, {"party_type": "User", "party": "Administrator"})
		frappe.db.set_value(
			"Journal Entry Account",
			journal.accounts[0].name,
			{"party_type": "User", "party": "Administrator"},
		)
		journal.reload()
		journal.cancel()
		entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": journal.name, "account": account, "is_cancelled": 0},
			fields=["debit", "credit", "party_type", "party"],
		)
		self.assertEqual(len(entries), 2)
		self.assertEqual(sum(row.debit - row.credit for row in entries), 0)
		self.assertTrue(all(row.party_type == "User" and row.party == "Administrator" for row in entries))

	def test_round_off_account_is_required(self):
		set_default_account("_Test Company", ROUND_OFF, None)

		self.assertRaises(
			frappe.ValidationError,
			get_round_off_account_and_cost_center,
			"_Test Company",
			"Journal Entry",
			None,
		)

	def test_invoice_without_round_off_needs_no_round_off_account(self):
		set_default_account("_Test Company", ROUND_OFF, None)

		create_sales_invoice(rate=100)
		make_purchase_invoice(rate=100)

	def test_round_off_entry(self):
		set_default_account("_Test Company", ROUND_OFF, "_Test Write Off - _TC")
		frappe.db.set_value("Company", "_Test Company", "round_off_cost_center", "_Test Cost Center - _TC")

		jv = make_journal_entry(
			"_Test Account Cost for Goods Sold - _TC",
			"_Test Bank - _TC",
			100,
			"_Test Cost Center - _TC",
			submit=False,
		)

		jv.get("accounts")[0].debit = 100.01
		jv.flags.ignore_validate = True
		jv.submit()

		round_off_entry = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_type": "Journal Entry",
				"voucher_no": jv.name,
				"account": "_Test Write Off - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"debit": 0,
				"credit": 0.01,
			},
			pluck="name",
		)

		self.assertTrue(round_off_entry)

	def test_existing_round_off_entry_is_kept_for_one_cent_imbalance(self):
		set_default_account("_Test Company", ROUND_OFF, "_Test Write Off - _TC")
		frappe.db.set_value("Company", "_Test Company", "round_off_cost_center", "_Test Cost Center - _TC")

		round_off_gle = make_gl_map_entry("_Test Write Off - _TC", debit=0.03)
		gl_map = [
			make_gl_map_entry("_Test Account Cost for Goods Sold - _TC", debit=100),
			make_gl_map_entry("_Test Bank - _TC", credit=100.01),
			round_off_gle,
		]

		# total debit - credit = 100.03 - 100.01 = 0.02
		make_round_off_gle(gl_map, 0.02, 0.02, 2)

		self.assertIn(round_off_gle, gl_map)
		self.assertEqual(round_off_gle.debit, 0.01)
		self.assertEqual(round_off_gle.credit, 0)
		self.assertEqual(flt(sum(d.debit - d.credit for d in gl_map), 2), 0)

	def test_round_off_keeps_earlier_entries_on_round_off_account(self):
		set_default_account("_Test Company", ROUND_OFF, "_Test Write Off - _TC")
		frappe.db.set_value("Company", "_Test Company", "round_off_cost_center", "_Test Cost Center - _TC")

		precision_loss_gle = make_gl_map_entry("_Test Write Off - _TC", debit=0.02)
		rounding_adjustment_gle = make_gl_map_entry("_Test Write Off - _TC", debit=0.01)
		gl_map = [
			make_gl_map_entry("_Test Account Cost for Goods Sold - _TC", debit=194.06),
			make_gl_map_entry("_Test Bank - _TC", credit=194.07),
			precision_loss_gle,
			rounding_adjustment_gle,
		]

		make_round_off_gle(gl_map, 0.02, 0.02, 2)

		self.assertEqual(precision_loss_gle.debit, 0.02)
		self.assertEqual(rounding_adjustment_gle.credit, 0.01)
		self.assertEqual(flt(sum(d.debit - d.credit for d in gl_map), 2), 0)

	def test_validate_account_party_type(self):
		jv = make_journal_entry(
			"_Test Account Cost for Goods Sold - _TC",
			"_Test Bank - _TC",
			100,
			"_Test Cost Center - _TC",
			save=False,
			submit=False,
		)

		for row in jv.accounts:
			row.party_type = "Supplier"
			break

		jv.save()
		try:
			jv.submit()
		except Exception as e:
			self.assertEqual(
				str(e),
				"Party Type and Party can only be set for Receivable / Payable account_Test Account Cost for Goods Sold - _TC",
			)

		jv1 = make_journal_entry(
			"_Test Account Cost for Goods Sold - _TC",
			"_Test Bank - _TC",
			100,
			"_Test Cost Center - _TC",
			save=False,
			submit=False,
		)

		for row in jv.accounts:
			row.party_type = "Customer"
			break

		jv1.save()
		try:
			jv1.submit()
		except Exception as e:
			self.assertEqual(
				str(e),
				"Party Type and Party can only be set for Receivable / Payable account_Test Account Cost for Goods Sold - _TC",
			)

	def test_validate_account_party_type_shareholder(self):
		jv = make_journal_entry(
			"Opening Balance Equity - _TC",
			"Cash - _TC",
			100,
			"_Test Cost Center - _TC",
			save=False,
			submit=False,
		)

		for row in jv.accounts:
			row.party_type = "Shareholder"
			break

		jv.save().submit()
		self.assertEqual(1, jv.docstatus)

	def test_no_reporting_currency_conversion_without_reporting_currency(self):
		company = "_Test Company"
		frappe.db.set_value("Company", company, "reporting_currency", None)
		frappe.clear_document_cache("Company", company)
		self.addCleanup(frappe.clear_document_cache, "Company", company)

		je = make_journal_entry(
			"_Test Account Cost for Goods Sold - _TC", "_Test Bank - _TC", 100, submit=True
		)
		exchange_rates = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Journal Entry", "voucher_no": je.name},
			pluck="reporting_currency_exchange_rate",
		)
		self.assertTrue(exchange_rates)
		self.assertFalse(any(exchange_rates))

		closing_entry = frappe._dict(debit=100, credit=0)
		set_amount_in_reporting_currency(closing_entry, company, je.posting_date)
		self.assertEqual(closing_entry, {"debit": 100, "credit": 0})


def make_gl_map_entry(account, debit=0, credit=0):
	return frappe._dict(
		voucher_type="Journal Entry",
		voucher_no="_Test Round Off JV",
		company="_Test Company",
		posting_date="2024-01-01",
		remarks="",
		is_opening="No",
		account=account,
		debit=debit,
		credit=credit,
		debit_in_account_currency=debit,
		credit_in_account_currency=credit,
	)
