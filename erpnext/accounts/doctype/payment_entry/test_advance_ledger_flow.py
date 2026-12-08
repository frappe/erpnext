# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""End-to-end journeys of an advance after it is posted: reconcile, unreconcile, cancel,
amend and report. After every step GL Entry, Payment Ledger Entry, the stored outstanding
of each voucher and the receivable/payable report must agree.
"""

import frappe
from frappe.utils import add_days, flt, today

from erpnext.accounts.doctype.payment_entry.test_advance_booking_flow import (
	COMPANY,
	CREDITORS,
	DEBTORS,
	AdvanceFlowMixin,
)
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.report.account_balance.account_balance import execute as account_balance_report
from erpnext.accounts.report.accounts_payable_summary.accounts_payable_summary import (
	execute as payable_summary_report,
)
from erpnext.accounts.report.accounts_receivable_summary.accounts_receivable_summary import (
	execute as receivable_summary_report,
)
from erpnext.accounts.report.customer_ledger_summary.customer_ledger_summary import (
	execute as customer_ledger_summary,
)
from erpnext.accounts.report.supplier_ledger_summary.supplier_ledger_summary import (
	execute as supplier_ledger_summary,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestAdvanceLedgerFlow(AdvanceFlowMixin, ERPNextTestSuite):
	def test_full_reconcile_then_cancel_the_invoice(self):
		receipt = self.receipt(100)
		receipt.save().submit()
		self.assertLedgersAgree("Customer", self.customer)

		invoice = create_sales_invoice(customer=self.customer, qty=1, rate=100)
		self.reconcile("Customer", self.customer, DEBTORS, invoice.name, receipt.name)
		self.assertOutstanding(invoice, 0)
		self.assertUnallocated(receipt, 0)
		self.assertLedgersAgree("Customer", self.customer)

		with self.change_settings("Accounts Settings", {"unlink_payment_on_cancellation_of_invoice": 1}):
			invoice.reload()
			invoice.cancel()
		self.assertUnallocated(receipt, 100)
		self.assertLedgersAgree("Customer", self.customer)

	def test_partial_reconcile_unreconcile_and_reconcile_again(self):
		receipt = self.receipt(100)
		receipt.save().submit()
		invoice = create_sales_invoice(customer=self.customer, qty=1, rate=60)

		self.reconcile("Customer", self.customer, DEBTORS, invoice.name, receipt.name)
		self.assertOutstanding(invoice, 0)
		self.assertUnallocated(receipt, 40)
		self.assertLedgersAgree("Customer", self.customer)

		unreconcile = frappe.get_doc(
			{
				"doctype": "Unreconcile Payment",
				"company": COMPANY,
				"voucher_type": "Payment Entry",
				"voucher_no": receipt.name,
			}
		)
		unreconcile.add_references()
		unreconcile.save().submit()
		self.assertOutstanding(invoice, 60)
		self.assertUnallocated(receipt, 100)
		self.assertLedgersAgree("Customer", self.customer)

		self.reconcile("Customer", self.customer, DEBTORS, invoice.name, receipt.name)
		self.assertOutstanding(invoice, 0)
		self.assertUnallocated(receipt, 40)
		self.assertLedgersAgree("Customer", self.customer)

	def test_amend_a_reconciled_advance_after_its_side_is_off_and_the_account_cleared(self):
		for party_type in ("Customer", "Supplier"):
			with self.subTest(party_type=party_type):
				self.check_amend_after_the_advance_account_is_cleared(party_type)

	def check_amend_after_the_advance_account_is_cleared(self, party_type: str):
		self.set_company(received=1, paid=1)
		is_customer = party_type == "Customer"
		party = self.customer if is_customer else self.supplier
		advance_account = self.received if is_customer else self.paid
		party_account = DEBTORS if is_customer else CREDITORS

		payment = (self.receipt if is_customer else self.supplier_payment)(200)
		payment.save().submit()
		if is_customer:
			invoice = create_sales_invoice(customer=party, qty=1, rate=150)
		else:
			invoice = make_purchase_invoice(supplier=party, qty=1, rate=150)
		self.reconcile(party_type, party, party_account, invoice.name, payment.name, advance=advance_account)
		self.assertOutstanding(invoice, 0)
		self.assertUnallocated(payment, 50)
		self.assertLedgersAgree(party_type, party)

		# The invoice rows are checked against the regular account, not the Company's current advance account.
		self.set_company(received=0, paid=0, received_account=None, paid_account=None)
		payment.reload()
		payment.cancel()
		self.assertOutstanding(invoice, 150)
		self.assertLedgersAgree(party_type, party)

		amended = frappe.copy_doc(payment)
		amended.update({"amended_from": payment.name, "docstatus": 0})
		amended.insert().submit()
		self.assertBooked(amended, flag=1, account=advance_account)
		self.assertOutstanding(invoice, 0)
		self.assertUnallocated(amended, 50)
		self.assertLedgersAgree(party_type, party)

	def test_reports_after_advances_in_both_accounts_are_applied(self):
		for party_type in ("Customer", "Supplier"):
			with self.subTest(party_type=party_type):
				self.check_reports_after_advances_in_both_accounts_are_applied(party_type)

	def check_reports_after_advances_in_both_accounts_are_applied(self, party_type: str):
		"""100 paid in the party account, 200 in the advance account, both applied to an invoice of 250."""
		self.set_company(received=1, paid=1)
		is_customer = party_type == "Customer"
		party = self.customer if is_customer else self.supplier
		make_payment = self.receipt if is_customer else self.supplier_payment
		make_payment(100, choose=0).save().submit()
		in_advance_account = make_payment(200)
		in_advance_account.save().submit()
		if is_customer:
			create_sales_invoice(customer=party, qty=1, rate=250)
		else:
			make_purchase_invoice(supplier=party, qty=1, rate=250)

		pr = frappe.get_doc("Payment Reconciliation")
		pr.update(
			{
				"company": COMPANY,
				"party_type": party_type,
				"party": party,
				"receivable_payable_account": DEBTORS if is_customer else CREDITORS,
				"default_advance_account": self.received if is_customer else self.paid,
			}
		)
		pr.get_unreconciled_entries()
		pr.allocate_entries(
			frappe._dict(
				{
					"invoices": [x.as_dict() for x in pr.invoices],
					"payments": [x.as_dict() for x in pr.payments],
				}
			)
		)
		pr.reconcile()
		self.assertLedgersAgree(party_type, party)

		# Only the 50 left of the advance is open. The 150 applied is not shown as invoiced.
		self.assertEqual(
			[
				(row.voucher_no, row.invoiced, row.paid, row.outstanding)
				for row in self.report_rows(party_type, party)
			],
			[(in_advance_account.name, 0, 50, -50)],
		)

		summary_report = receivable_summary_report if is_customer else payable_summary_report
		summary = [
			row
			for row in summary_report(self.report_filters(party_type, party))[1]
			if row.get("party") == party
		]
		self.assertEqual(
			[(row.invoiced, row.paid, row.advance, row.outstanding) for row in summary], [(0, 0, 50, -50)]
		)

		# Invoiced and paid count what was invoiced and paid, not the move between the party's accounts.
		ledger_summary = customer_ledger_summary if is_customer else supplier_ledger_summary
		ledger = ledger_summary(
			frappe._dict(
				company=COMPANY, from_date=today(), to_date=today(), party_type=party_type, party=party
			)
		)[1]
		self.assertEqual(
			[(row.invoiced_amount, row.paid_amount, row.closing_balance) for row in ledger], [(250, 300, -50)]
		)

		# The digest's receivables or payables move by the 50 left in the advance account, as the report does.
		advance_account = self.received if is_customer else self.paid
		left = -50 if is_customer else 50
		digest = frappe.new_doc("Email Digest")
		digest.update({"company": COMPANY, "future_to_date": today(), "past_to_date": add_days(today(), -1)})
		balance = digest.get_invoiced_amount() if is_customer else digest.get_payables()
		self.assertEqual(flt(balance["value"] - balance["last_value"], 2), left)

		# Account Balance lists the advance account under its own type.
		rows = account_balance_report(
			{
				"company": COMPANY,
				"report_date": today(),
				"account_type": "Advance Received" if is_customer else "Advance Paid",
			}
		)[1]
		self.assertIn((advance_account, left), [(row["account"], flt(row["balance"], 2)) for row in rows])
