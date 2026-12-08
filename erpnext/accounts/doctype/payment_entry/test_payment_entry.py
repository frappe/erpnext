# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt


from itertools import product

import frappe
from frappe import qb
from frappe.desk.notifications import get_open_count
from frappe.utils import add_days, flt, getdate, nowdate
from freezegun import freeze_time

from erpnext.accounts.default_accounts import (
	ADVANCE_PAID,
	ADVANCE_RECEIVED,
	BANK_CHARGES,
	EXCHANGE_GAIN,
	EXCHANGE_GAIN_LOSS,
	EXCHANGE_LOSS,
	PAYMENT_DISCOUNT,
	ROUND_OFF,
	get_default_account,
	set_default_account,
)
from erpnext.accounts.doctype.account.test_account import create_account
from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import get_linked_payments
from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
from erpnext.accounts.doctype.payment_entry.payment_entry import (
	get_early_payment_discount_loss,
	get_outstanding_reference_documents,
	get_party_details,
	get_payment_entry,
	get_reference_details,
)
from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import (
	make_purchase_invoice,
	make_purchase_invoice_against_cost_center,
)
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import (
	create_sales_invoice,
	create_sales_invoice_against_cost_center,
)
from erpnext.accounts.party import get_party_account, get_party_accounts_with_advances
from erpnext.accounts.report.bank_reconciliation_statement.bank_reconciliation_statement import (
	execute as bank_reconciliation_statement,
)
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.setup.doctype.employee.test_employee import make_employee
from erpnext.tests.permission_test_utils import as_user, make_bank_account, make_fenced_user
from erpnext.tests.utils import ERPNextTestSuite


class TestPaymentEntry(ERPNextTestSuite):
	def test_dashboard_shows_linked_exchange_gain_loss_journal(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		payment_entry = create_payment_entry(save=True)
		journal_entry = make_journal_entry("_Test Bank - _TC", "_Test Cash - _TC", 100, save=False)
		journal_entry.accounts[0].reference_type = payment_entry.doctype
		journal_entry.accounts[0].reference_name = payment_entry.name
		journal_entry.insert()

		dashboard = get_open_count(payment_entry.doctype, payment_entry.name)
		linked_counts = {
			link["doctype"]: link["count"] for link in dashboard["count"]["external_links_found"]
		}

		self.assertEqual(linked_counts["Journal Entry"], 1)

	def test_payment_creation_excludes_disabled_bank_default(self):
		bank_account = frappe.get_doc(
			"Bank Account", make_bank_account("_Test Payment Bank Default", "_Test Company", "HDFC - _TC")
		)
		bank_account.disabled = 0
		bank_account.is_default = 1
		bank_account.save()

		for make_document in (create_sales_invoice, make_sales_order):
			doc = make_document()
			with self.subTest(doctype=doc.doctype):
				bank_account.db_set("disabled", 0)
				self.assertEqual(
					get_payment_entry(doc.doctype, doc.name, bank_account="_Test Bank - _TC").bank_account,
					bank_account.name,
				)
				# Preserve is_default to reproduce disabled accounts saved before the fix.
				bank_account.db_set("disabled", 1)
				self.assertIsNone(
					get_payment_entry(doc.doctype, doc.name, bank_account="_Test Bank - _TC").bank_account
				)

	def get_journals_for(self, voucher_type: str, voucher_no: str) -> list:
		journals = []
		if voucher_type and voucher_no:
			journals = frappe.db.get_all(
				"Journal Entry Account",
				filters={"reference_type": voucher_type, "reference_name": voucher_no, "docstatus": 1},
				fields=["parent"],
			)
		return journals

	def test_payment_entry_against_order(self):
		so = make_sales_order()
		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Cash - _TC")
		pe.paid_from = "Debtors - _TC"
		pe.insert()
		pe.submit()

		self.assertEqual(pe.paid_to_account_type, "Cash")

		expected_gle = dict(
			(d[0], d) for d in [["Debtors - _TC", 0, 1000, pe.name], ["_Test Cash - _TC", 1000.0, 0, None]]
		)

		self.validate_gl_entries(pe.name, expected_gle)

		so_advance_paid = frappe.db.get_value("Sales Order", so.name, "advance_paid")
		self.assertEqual(so_advance_paid, 1000)

		pe.cancel()

		so_advance_paid = frappe.db.get_value("Sales Order", so.name, "advance_paid")
		self.assertEqual(so_advance_paid, 0)

	def test_payment_against_sales_order_usd_to_inr(self):
		so = make_sales_order(
			customer="_Test Customer USD", currency="USD", qty=1, rate=100, do_not_submit=True
		)
		so.conversion_rate = 50
		so.submit()
		pe = get_payment_entry("Sales Order", so.name)
		pe.source_exchange_rate = 55
		pe.received_amount = 5500
		pe.insert()
		pe.submit()

		# there should be no difference amount
		pe.reload()
		self.assertEqual(pe.difference_amount, 0)
		self.assertEqual(pe.deductions, [])

		expected_gle = dict(
			(d[0], d)
			for d in [["_Test Receivable USD - _TC", 0, 5500, pe.name], [pe.paid_to, 5500.0, 0, None]]
		)

		self.validate_gl_entries(pe.name, expected_gle)

		so_advance_paid = frappe.db.get_value("Sales Order", so.name, "advance_paid")
		self.assertEqual(so_advance_paid, 100)

		pe.cancel()

		so_advance_paid = frappe.db.get_value("Sales Order", so.name, "advance_paid")
		self.assertEqual(so_advance_paid, 0)

	def test_payment_entry_for_blocked_supplier_invoice(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.hold_type = "Invoices"
		supplier.save()

		self.assertRaises(frappe.ValidationError, make_purchase_invoice)

		supplier.on_hold = 0
		supplier.save()

	def test_payment_entry_for_blocked_supplier_payments(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.hold_type = "Payments"
		supplier.save()

		pi = make_purchase_invoice()

		self.assertRaises(
			frappe.ValidationError,
			get_payment_entry,
			dt="Purchase Invoice",
			dn=pi.name,
			bank_account="_Test Bank - _TC",
		)

		supplier.on_hold = 0
		supplier.save()

	def test_payment_entry_for_supplier_released_today(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.hold_type = "Payments"
		supplier.release_date = nowdate()
		supplier.save()

		pi = make_purchase_invoice()

		pe = get_payment_entry(dt="Purchase Invoice", dn=pi.name, bank_account="_Test Bank - _TC")
		self.assertEqual(pe.party, supplier.name)

		supplier.on_hold = 0
		supplier.save()

	def test_payment_entry_for_blocked_supplier_payments_past_date(self):
		# this test is meant to fail only if something fails in the try block
		with self.assertRaises(Exception):
			try:
				supplier = frappe.get_doc("Supplier", "_Test Supplier")
				supplier.on_hold = 1
				supplier.hold_type = "Payments"
				supplier.release_date = "2018-03-01"
				supplier.save()

				pi = make_purchase_invoice()

				get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Bank - _TC")

				supplier.on_hold = 0
				supplier.save()
			except Exception:
				pass
			else:
				raise Exception

	def test_outstanding_invoices_listed_after_supplier_release_date(self):
		pi = make_purchase_invoice()
		supplier = frappe.get_doc("Supplier", pi.supplier)
		supplier.update({"on_hold": 1, "hold_type": "All", "release_date": add_days(nowdate(), -3)})
		supplier.save()

		references = get_outstanding_reference_documents(
			{
				"posting_date": nowdate(),
				"company": pi.company,
				"party_type": "Supplier",
				"payment_type": "Pay",
				"party": pi.supplier,
				"party_account": pi.credit_to,
				"get_outstanding_invoices": True,
			}
		)

		self.assertIn(pi.name, [row.voucher_no for row in references])

	def test_payment_entry_against_si_usd_to_usd(self):
		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)
		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank USD - _TC")
		pe.reference_no = "1"
		pe.reference_date = "2016-01-01"
		pe.source_exchange_rate = 50
		pe.insert()
		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["_Test Receivable USD - _TC", 0, 5000, si.name],
				["_Test Bank USD - _TC", 5000.0, 0, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

		outstanding_amount = flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"))
		self.assertEqual(outstanding_amount, 0)

		pe.cancel()

		outstanding_amount = flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"))
		self.assertEqual(outstanding_amount, 100)

	def test_reference_outstanding_amount_on_advance_pull(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice

		so = make_sales_order(qty=1, rate=1000)
		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Cash - _TC")
		pe.paid_amount = pe.received_amount = 500
		pe.references[0].allocated_amount = 500
		pe.insert()
		pe.submit()

		so.reload()
		self.assertEqual(so.advance_paid, 500)

		si = make_sales_invoice(so.name)
		si.allocate_advances_automatically = 1
		si.save()
		self.assertEqual(si.get("advances")[0].allocated_amount, 500)
		self.assertEqual(si.get("advances")[0].reference_name, pe.name)
		si.submit()

		pe.load_from_db()
		self.assertEqual(pe.references[0].reference_name, si.name)
		self.assertEqual(pe.references[0].outstanding_amount, si.outstanding_amount)

	def test_payment_entry_against_pi(self):
		pi = make_purchase_invoice(
			supplier="_Test Supplier USD",
			debit_to="_Test Payable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)
		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Bank USD - _TC")
		pe.reference_no = "1"
		pe.reference_date = "2016-01-01"
		pe.source_exchange_rate = 50
		pe.insert()
		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["_Test Payable USD - _TC", 12500, 0, pi.name],
				["_Test Bank USD - _TC", 0, 12500, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

		outstanding_amount = flt(frappe.db.get_value("Sales Invoice", pi.name, "outstanding_amount"))
		self.assertEqual(outstanding_amount, 0)

	def test_pay_multiple_purchase_invoices_in_one_entry(self):
		pi1 = make_purchase_invoice()  # outstanding 250
		pi2 = make_purchase_invoice()  # outstanding 250

		pe = get_payment_entry("Purchase Invoice", pi1.name, bank_account="_Test Cash - _TC")
		pe.append(
			"references",
			{
				"reference_doctype": "Purchase Invoice",
				"reference_name": pi2.name,
				"total_amount": pi2.grand_total,
				"outstanding_amount": pi2.outstanding_amount,
				"allocated_amount": pi2.outstanding_amount,
			},
		)
		pe.paid_amount = pe.received_amount = (
			pe.references[0].allocated_amount + pe.references[1].allocated_amount
		)
		pe.insert()
		pe.submit()

		self.assertEqual(pe.total_allocated_amount, 500)
		self.assertEqual(frappe.db.get_value("Purchase Invoice", pi1.name, "outstanding_amount"), 0)
		self.assertEqual(frappe.db.get_value("Purchase Invoice", pi2.name, "outstanding_amount"), 0)

	def test_foreign_unallocated_amount_precision(self):
		for create_invoice, party in (
			(
				create_sales_invoice,
				{"customer": "_Test Customer USD", "debit_to": "_Test Receivable USD - _TC"},
			),
			(
				make_purchase_invoice,
				{"supplier": "_Test Supplier USD", "credit_to": "_Test Payable USD - _TC"},
			),
		):
			invoice = create_invoice(currency="USD", conversion_rate=83.33, qty=1, rate=100, **party)
			for deduction, account in (
				(0, None),
				(1, "Write Off - _TC"),
				(1, "Round Off - _TC"),
				(-1, "Round Off - _TC"),
			):
				with self.subTest(doctype=invoice.doctype, deduction=deduction, account=account):
					payment = get_payment_entry(
						invoice.doctype, invoice.name, bank_account="_Test Cash - _TC"
					)
					payment.references[0].allocated_amount = 33.33
					if payment.payment_type == "Receive":
						payment.source_exchange_rate, payment.target_exchange_rate = 83.33, 1
						payment.paid_amount, payment.received_amount = 100, 8333
						expected_unallocated = flt(66.67 + deduction / 83.33, 2)
					else:
						payment.source_exchange_rate, payment.target_exchange_rate = 1, 83.33
						payment.paid_amount, payment.received_amount = 8333, 100
						expected_unallocated = flt(66.67 - deduction / 83.33, 2)
					if deduction:
						payment.append(
							"deductions",
							{"account": account, "cost_center": "Main - _TC", "amount": deduction},
						)
					payment.submit()
					self.assertEqual(payment.unallocated_amount, expected_unallocated)
					self.assertEqual(payment.reload().unallocated_amount, expected_unallocated)
					self.assertEqual(invoice.reload().outstanding_amount, 66.67)
					gl_entries = frappe.get_all(
						"GL Entry",
						filters={
							"voucher_type": payment.doctype,
							"voucher_no": payment.name,
							"is_cancelled": 0,
						},
						fields=[
							"account",
							"debit",
							"credit",
							"debit_in_account_currency",
							"credit_in_account_currency",
							"debit_in_transaction_currency",
							"credit_in_transaction_currency",
						],
					)
					self.assertEqual(flt(sum(row.debit - row.credit for row in gl_entries), 2), 0)
					self.assertEqual(
						flt(
							sum(
								row.debit_in_transaction_currency - row.credit_in_transaction_currency
								for row in gl_entries
							),
							2,
						),
						0,
					)
					self.assertCountEqual(
						[
							row.debit_in_account_currency or row.credit_in_account_currency
							for row in gl_entries
							if row.account == payment.party_account
						],
						[33.33, expected_unallocated],
					)
					payment.cancel()
					self.assertEqual(invoice.reload().outstanding_amount, 100)

	def test_reconcile_rounded_foreign_advance(self):
		for create_invoice, party in (
			(
				create_sales_invoice,
				{"customer": "_Test Customer USD", "debit_to": "_Test Receivable USD - _TC"},
			),
			(
				make_purchase_invoice,
				{"supplier": "_Test Supplier USD", "credit_to": "_Test Payable USD - _TC"},
			),
		):
			for deduction in (0.5, 0.4, 0.3, 0):
				for allocation_method in ("Payment Reconciliation", "Invoice Advances"):
					with self.subTest(party=party, deduction=deduction, allocation_method=allocation_method):
						invoice = create_invoice(
							currency="USD", conversion_rate=80, qty=1, rate=200, do_not_submit=True, **party
						)
						payment = get_payment_entry(
							invoice.doctype, invoice.name, bank_account="_Test Cash - _TC"
						)
						payment.set("references", [])
						if payment.payment_type == "Receive":
							payment.source_exchange_rate, payment.target_exchange_rate = 80, 1
							payment.paid_amount, payment.received_amount = 100, 8000
						else:
							payment.source_exchange_rate, payment.target_exchange_rate = 1, 80
							payment.paid_amount, payment.received_amount = 8000, 100
						if deduction:
							payment.append(
								"deductions",
								{
									"account": "Write Off - _TC",
									"cost_center": "Main - _TC",
									"amount": deduction if payment.payment_type == "Receive" else -deduction,
								},
							)
						if allocation_method == "Payment Reconciliation":
							excess_payment = frappe.copy_doc(payment)
						payment.submit()
						expected_unallocated = flt(100 + deduction / 80, 2)
						self.assertEqual(payment.unallocated_amount, expected_unallocated)

						if allocation_method == "Invoice Advances":
							invoice.set_advances()
							for advance in invoice.advances:
								advance.allocated_amount = (
									expected_unallocated if advance.reference_name == payment.name else 0
								)
							invoice.submit()
						else:
							invoice.submit()
							excess_payment.append(
								"references",
								{
									"reference_doctype": invoice.doctype,
									"reference_name": invoice.name,
									"allocated_amount": flt(expected_unallocated + 0.01, 2),
								},
							)
							excess_payment.insert()
							self.assertNotEqual(excess_payment.difference_amount, 0)

							reconciliation = frappe.new_doc("Payment Reconciliation")
							reconciliation.update(
								{
									"company": payment.company,
									"party_type": payment.party_type,
									"party": payment.party,
									"receivable_payable_account": payment.party_account,
								},
							)
							for amount in (50, flt(expected_unallocated - 50, 2)):
								reconciliation.get_unreconciled_entries()
								reconciliation.allocate_entries(
									frappe._dict(
										invoices=[
											row.as_dict()
											for row in reconciliation.invoices
											if row.invoice_number == invoice.name
										],
										payments=[
											row.as_dict()
											for row in reconciliation.payments
											if row.reference_name == payment.name
										],
									)
								)
								self.assertEqual(len(reconciliation.allocation), 1)
								reconciliation.allocation[0].allocated_amount = amount
								reconciliation.reconcile()

						self.assertEqual(payment.reload().unallocated_amount, 0)
						self.assertEqual(
							invoice.reload().outstanding_amount, flt(200 - expected_unallocated, 2)
						)
						gl_entries = frappe.get_all(
							"GL Entry",
							filters={
								"voucher_type": payment.doctype,
								"voucher_no": payment.name,
								"is_cancelled": 0,
							},
							fields=["account", "debit", "credit"],
						)
						self.assertEqual(flt(sum(row.debit - row.credit for row in gl_entries), 2), 0)
						self.assertEqual(
							flt(
								sum(
									row.debit - row.credit
									for row in gl_entries
									if row.account == "Round Off - _TC"
								),
								2,
							),
							flt(
								((expected_unallocated - 100) * 80 - deduction)
								* (1 if payment.payment_type == "Receive" else -1),
								2,
							),
						)
						invoice.cancel()
						self.assertEqual(payment.reload().unallocated_amount, expected_unallocated)
						payment.cancel()

	@ERPNextTestSuite.change_settings(
		"System Settings",
		{"currency_precision": "", "number_format": "#,###.##", "use_number_format_from_currency": 1},
	)
	def test_unallocated_amount_uses_party_currency_precision(self):
		currency = frappe.get_doc("Currency", "USD")
		for number_format, amount, rate in (("#,###.###", 10.001, 83.33), ("#,###", 13, 0.0067)):
			currency.number_format = number_format
			currency.save()
			for payment_type in ("Receive", "Pay"):
				with self.subTest(number_format=number_format, payment_type=payment_type):
					payment = create_payment_entry(
						payment_type=payment_type,
						party_type="Customer" if payment_type == "Receive" else "Supplier",
						party="_Test Customer USD" if payment_type == "Receive" else "_Test Supplier USD",
						paid_from="_Test Receivable USD - _TC"
						if payment_type == "Receive"
						else "_Test Cash - _TC",
						paid_to="_Test Cash - _TC"
						if payment_type == "Receive"
						else "_Test Payable USD - _TC",
					)
					if payment_type == "Receive":
						payment.source_exchange_rate, payment.target_exchange_rate = rate, 1
						payment.paid_amount, payment.received_amount = amount, flt(amount * rate, 2)
					else:
						payment.source_exchange_rate, payment.target_exchange_rate = 1, rate
						payment.paid_amount, payment.received_amount = flt(amount * rate, 2), amount
					payment.submit()
					self.assertEqual(payment.reload().unallocated_amount, amount)
					gl_entries = frappe.get_all(
						"GL Entry",
						filters={"voucher_type": payment.doctype, "voucher_no": payment.name},
						fields=[
							"account",
							"debit",
							"credit",
							"debit_in_account_currency",
							"credit_in_account_currency",
						],
					)
					self.assertEqual(flt(sum(row.debit - row.credit for row in gl_entries), 2), 0)
					self.assertEqual(
						[
							row.debit_in_account_currency or row.credit_in_account_currency
							for row in gl_entries
							if row.account == payment.party_account
						],
						[amount],
					)
					self.assertEqual(
						abs(
							sum(
								frappe.get_all(
									"Payment Ledger Entry",
									filters={
										"voucher_type": payment.doctype,
										"voucher_no": payment.name,
										"delinked": 0,
									},
									pluck="amount_in_account_currency",
								)
							)
						),
						amount,
					)
					payment.cancel()
					self.assertFalse(
						frappe.db.exists(
							"Payment Ledger Entry",
							{"voucher_type": payment.doctype, "voucher_no": payment.name, "delinked": 0},
						)
					)

	def test_unallocated_amount_on_overpaid_purchase_payment(self):
		pi = make_purchase_invoice()  # outstanding 250

		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Cash - _TC")
		pe.paid_amount = pe.references[0].allocated_amount + 200  # overpay -> 200 advance
		pe.received_amount = pe.paid_amount
		pe.insert()
		pe.submit()

		self.assertEqual(pe.docstatus, 1)
		self.assertEqual(pe.unallocated_amount, 200)

		# end-to-end: submitting posts a balanced GL for the full paid amount (250
		# settling the invoice + 200 advance)
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": pe.name, "is_cancelled": 0},
			fields=["debit", "credit"],
		)
		self.assertTrue(gl_entries, "Submitted payment produced no GL entries")
		self.assertEqual(flt(sum(e.debit for e in gl_entries)), flt(sum(e.credit for e in gl_entries)))
		self.assertEqual(flt(sum(e.debit for e in gl_entries)), 450)

	def test_overallocation_against_purchase_invoice_throws(self):
		pi = make_purchase_invoice()  # outstanding 250

		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Cash - _TC")
		pe.references[0].allocated_amount += 100  # 350 > 250 outstanding
		pe.paid_amount = pe.received_amount = pe.references[0].allocated_amount
		self.assertRaises(frappe.ValidationError, pe.insert)

	def test_allocation_equal_to_outstanding_at_precision_is_allowed(self):
		pe = frappe.new_doc("Payment Entry")
		pe.payment_type = "Pay"
		pe.party_type = "Employee"
		pe.append(
			"references",
			{
				"reference_doctype": "Employee Advance",
				"reference_name": "_Test Precision Boundary",
				"outstanding_amount": 259.99999039999966,
				"allocated_amount": 260.0,
			},
		)
		pe.validate_allocated_amount()

	def test_payment_against_sales_invoice_to_check_status(self):
		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)

		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank USD - _TC")
		pe.reference_no = "1"
		pe.reference_date = "2016-01-01"
		pe.source_exchange_rate = 50
		pe.insert()
		pe.submit()

		outstanding_amount, status = frappe.db.get_value(
			"Sales Invoice", si.name, ["outstanding_amount", "status"]
		)
		self.assertEqual(flt(outstanding_amount), 0)
		self.assertEqual(status, "Paid")

		pe.cancel()

		outstanding_amount, status = frappe.db.get_value(
			"Sales Invoice", si.name, ["outstanding_amount", "status"]
		)
		self.assertEqual(flt(outstanding_amount), 100)
		self.assertEqual(status, "Unpaid")

	def test_payment_entry_against_payment_terms(self):
		si = create_sales_invoice(do_not_save=1, qty=1, rate=200)
		create_payment_terms_template()
		si.payment_terms_template = "Test Receivable Template"

		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Service Tax",
				"rate": 18,
			},
		)
		si.save()

		si.submit()

		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")
		pe.submit()
		si.load_from_db()

		self.assertEqual(pe.references[0].payment_term, "Basic Amount Receivable")
		self.assertEqual(pe.references[1].payment_term, "Tax Receivable")
		self.assertEqual(si.payment_schedule[0].paid_amount, 200.0)
		self.assertEqual(si.payment_schedule[1].paid_amount, 36.0)

	def test_small_payment_term_balance_is_payable(self):
		create_payment_term("Full Amount")
		if not frappe.db.exists("Payment Terms Template", "Test Single Term Template"):
			frappe.get_doc(
				{
					"doctype": "Payment Terms Template",
					"template_name": "Test Single Term Template",
					"allocate_payment_based_on_payment_terms": 1,
					"terms": [
						{
							"payment_term": "Full Amount",
							"invoice_portion": 100,
							"credit_days_based_on": "Day(s) after invoice date",
							"credit_days": 30,
						}
					],
				}
			).insert()

		si = create_sales_invoice(rate=100.10, do_not_save=1)
		si.disable_rounded_total = 1
		si.payment_terms_template = "Test Single Term Template"
		si.submit()

		pe = get_payment_entry("Sales Invoice", si.name, party_amount=100, bank_account="_Test Cash - _TC")
		pe.submit()
		self.assertEqual(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"), 0.1)

		outstanding = get_outstanding_reference_documents(
			{
				"posting_date": nowdate(),
				"company": si.company,
				"party_type": "Customer",
				"payment_type": "Receive",
				"party": si.customer,
				"party_account": si.debit_to,
				"get_outstanding_invoices": True,
			}
		)
		self.assertIn(
			(si.name, "Full Amount", 0.1),
			[(row.voucher_no, row.payment_term, flt(row.outstanding_amount, 2)) for row in outstanding],
		)

		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")
		pe.submit()
		self.assertEqual(pe.references[0].allocated_amount, 0.1)
		self.assertEqual(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"), 0)

	def test_payment_schedule_records_only_applied_discounts(self):
		create_payment_terms_template_with_discount()
		create_payment_term("Remaining Balance")
		set_default_account("_Test Company", PAYMENT_DISCOUNT, "Write Off - _TC")
		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 0)
		template = frappe.copy_doc(frappe.get_doc("Payment Terms Template", "Test Discount Template"))
		template.template_name = "_Test Instalment Discount Template"
		template.terms[0].invoice_portion = 50
		template.terms[0].discount_validity = 5
		template.append(
			"terms",
			{
				"payment_term": "Remaining Balance",
				"invoice_portion": 50,
				"credit_days_based_on": "Day(s) after invoice date",
				"credit_days": 30,
			},
		)
		template.insert()

		for discount_type in ("Percentage", "Amount"):
			template.terms[0].discount_type = discount_type
			template.terms[0].discount = 10 if discount_type == "Percentage" else 100
			template.save()
			for make_invoice in (create_sales_invoice, make_purchase_invoice):
				for timing in ("late", "early", "without_discount"):
					with self.subTest(
						discount_type=discount_type, invoice=make_invoice.__name__, timing=timing
					):
						invoice = make_invoice(qty=1, rate=1000, do_not_save=True)
						invoice.payment_terms_template = template.name
						invoice.submit()
						payment = get_payment_entry(
							invoice.doctype,
							invoice.name,
							bank_account="_Test Cash - _TC",
							reference_date=add_days(nowdate(), 6) if timing == "late" else nowdate(),
						)
						payment.references = payment.references[:1]
						payment.references[0].allocated_amount = 250 if timing == "early" else 500
						payment.paid_amount = payment.received_amount = 150 if timing == "early" else 500
						if timing == "without_discount":
							payment.set("deductions", [])
						payment.submit()
						invoice.reload()
						self.assertEqual(invoice.payment_schedule[0].paid_amount, payment.paid_amount)
						self.assertEqual(
							invoice.payment_schedule[0].discounted_amount, 100 if timing == "early" else 0
						)
						self.assertEqual(
							invoice.payment_schedule[0].outstanding, 250 if timing == "early" else 0
						)

						remaining = get_payment_entry(
							invoice.doctype,
							invoice.name,
							bank_account="_Test Cash - _TC",
							reference_date=payment.reference_date,
						)
						self.assertEqual(
							[row.allocated_amount for row in remaining.references],
							[250, 500] if timing == "early" else [500],
						)
						self.assertEqual(remaining.paid_amount, 750 if timing == "early" else 500)
						self.assertFalse(remaining.deductions)
						remaining.submit()
						self.assertEqual(invoice.reload().outstanding_amount, 0)
						self.assertEqual(
							invoice.payment_schedule[0].paid_amount, 400 if timing == "early" else 500
						)
						self.assertEqual(
							invoice.payment_schedule[0].discounted_amount, 100 if timing == "early" else 0
						)

						payment.reload().cancel()
						self.assertEqual(
							invoice.reload().payment_schedule[0].paid_amount, 250 if timing == "early" else 0
						)
						self.assertEqual(invoice.payment_schedule[0].discounted_amount, 0)
						remaining.reload().cancel()
						invoice.reload()
						self.assertEqual(invoice.outstanding_amount, 1000)
						for term in invoice.payment_schedule:
							self.assertEqual(term.paid_amount, 0)
							self.assertEqual(term.discounted_amount, 0)
							self.assertEqual(term.outstanding, 500)
							self.assertEqual(term.base_outstanding, 500)

		invoice = create_sales_invoice(qty=1, rate=1000, do_not_save=True)
		invoice.payment_terms_template = "Test Discount Template"
		invoice.submit()
		request = make_payment_request(
			dt=invoice.doctype, dn=invoice.name, submit_doc=True, return_doc=True, mute_email=True
		)
		payment = get_payment_entry(invoice.doctype, invoice.name, bank_account="_Test Cash - _TC")
		payment.references[0].allocated_amount = 1
		payment.append("references", frappe.copy_doc(payment.references[0]))
		payment.references[1].idx = 2
		payment.references[1].payment_request = None
		payment.references[1].allocated_amount = 999
		payment.submit()
		self.assertEqual([row.payment_term_discount for row in payment.reload().references], [1, 99])
		self.assertEqual(invoice.reload().payment_schedule[0].paid_amount, 900)
		payment.cancel()
		self.assertEqual(invoice.reload().payment_schedule[0].paid_amount, 0)
		self.assertEqual(request.reload().outstanding_amount, 1000)

	def test_payment_entry_against_payment_terms_with_discount_on_pi(self):
		pi = make_purchase_invoice(do_not_save=1)
		create_payment_terms_template_with_discount()
		pi.payment_terms_template = "Test Discount Template"

		set_default_account(pi.company, PAYMENT_DISCOUNT, "Write Off - _TC")

		pi.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Service Tax",
				"rate": 18,
			},
		)
		pi.save()
		pi.submit()

		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 1)
		pe_with_tax_loss = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Cash - _TC")

		self.assertEqual(pe_with_tax_loss.references[0].payment_term, "30 Credit Days with 10% Discount")
		self.assertEqual(pe_with_tax_loss.payment_type, "Pay")
		self.assertEqual(pe_with_tax_loss.references[0].allocated_amount, 295.0)
		self.assertEqual(pe_with_tax_loss.paid_amount, 265.5)
		self.assertEqual(pe_with_tax_loss.difference_amount, 0)
		self.assertEqual(pe_with_tax_loss.deductions[0].amount, -25.0)  # Loss on Income
		self.assertEqual(pe_with_tax_loss.deductions[1].amount, -4.5)  # Loss on Tax
		self.assertEqual(pe_with_tax_loss.deductions[1].account, "_Test Account Service Tax - _TC")

		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 0)
		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Cash - _TC")

		self.assertEqual(pe.references[0].payment_term, "30 Credit Days with 10% Discount")
		self.assertEqual(pe.payment_type, "Pay")
		self.assertEqual(pe.references[0].allocated_amount, 295.0)
		self.assertEqual(pe.paid_amount, 265.5)
		self.assertEqual(pe.deductions[0].amount, -29.5)
		self.assertEqual(pe.difference_amount, 0)

	def test_payment_entry_against_payment_terms_with_discount(self):
		si = create_sales_invoice(do_not_save=1, qty=1, rate=200)
		create_payment_terms_template_with_discount()
		si.payment_terms_template = "Test Discount Template"

		set_default_account(si.company, PAYMENT_DISCOUNT, "Write Off - _TC")

		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Service Tax",
				"rate": 18,
			},
		)
		si.save()
		si.submit()

		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 1)
		pe_with_tax_loss = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")

		self.assertEqual(pe_with_tax_loss.references[0].payment_term, "30 Credit Days with 10% Discount")
		self.assertEqual(pe_with_tax_loss.references[0].allocated_amount, 236.0)
		self.assertEqual(pe_with_tax_loss.paid_amount, 212.4)
		self.assertEqual(pe_with_tax_loss.deductions[0].amount, 20.0)  # Loss on Income
		self.assertEqual(pe_with_tax_loss.deductions[1].amount, 3.6)  # Loss on Tax
		self.assertEqual(pe_with_tax_loss.deductions[1].account, "_Test Account Service Tax - _TC")

		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 0)
		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")

		self.assertEqual(pe.references[0].allocated_amount, 236.0)
		self.assertEqual(pe.paid_amount, 212.4)
		self.assertEqual(pe.deductions[0].amount, 23.6)

		pe.submit()
		si.load_from_db()

		self.assertEqual(pe.references[0].payment_term, "30 Credit Days with 10% Discount")
		self.assertEqual(si.payment_schedule[0].payment_amount, 236.0)
		self.assertEqual(si.payment_schedule[0].paid_amount, 212.40)
		self.assertEqual(si.payment_schedule[0].outstanding, 0)
		self.assertEqual(si.payment_schedule[0].discounted_amount, 23.6)

	def test_early_payment_discount_loss_without_payment_entry(self):
		si = create_sales_invoice(do_not_save=1, qty=1, rate=200)
		create_payment_terms_template_with_discount()
		si.payment_terms_template = "Test Discount Template"

		set_default_account(si.company, PAYMENT_DISCOUNT, "Write Off - _TC")

		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Service Tax",
				"rate": 18,
			},
		)
		si.save()

		valid_discounts = [{"type": "Percentage", "discount": 10}]
		rows, base_total_discount_loss = get_early_payment_discount_loss(
			si, valid_discounts, "Receive", si.company, "_Test Cost Center - _TC"
		)

		self.assertEqual(
			rows,
			[
				{"account": "Write Off - _TC", "cost_center": "_Test Cost Center - _TC", "amount": 20.0},
				{
					"account": "_Test Account Service Tax - _TC",
					"cost_center": "_Test Cost Center - _TC",
					"amount": 3.6,
				},
			],
		)
		self.assertEqual(base_total_discount_loss, 23.6)

		rows, base_total_discount_loss = get_early_payment_discount_loss(
			si, valid_discounts, "Pay", si.company
		)
		company_cost_center = frappe.get_cached_value("Company", si.company, "cost_center")
		self.assertEqual([row["amount"] for row in rows], [-20.0, -3.6])
		self.assertEqual([row["cost_center"] for row in rows], [company_cost_center] * 2)
		self.assertEqual(base_total_discount_loss, 23.6)

	def test_payment_entry_against_payment_terms_with_discount_amount(self):
		si = create_sales_invoice(do_not_save=1, qty=1, rate=200)

		si.payment_terms_template = "Test Discount Amount Template"
		create_payment_terms_template_with_discount(
			name="30 Credit Days with Rs.50 Discount",
			discount_type="Amount",
			discount=50,
			template_name="Test Discount Amount Template",
		)
		set_default_account(si.company, PAYMENT_DISCOUNT, "Write Off - _TC")

		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Service Tax",
				"rate": 18,
			},
		)
		si.save()
		si.submit()

		# Set reference date past discount cut off date
		pe_1 = get_payment_entry(
			"Sales Invoice",
			si.name,
			bank_account="_Test Cash - _TC",
			reference_date=frappe.utils.add_days(si.posting_date, 2),
		)
		self.assertEqual(pe_1.paid_amount, 236.0)  # discount not applied

		# Test if tax loss is booked on enabling configuration
		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 1)
		pe_with_tax_loss = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")
		self.assertEqual(pe_with_tax_loss.deductions[0].amount, 42.37)  # Loss on Income
		self.assertEqual(pe_with_tax_loss.deductions[1].amount, 7.63)  # Loss on Tax
		self.assertEqual(pe_with_tax_loss.deductions[1].account, "_Test Account Service Tax - _TC")

		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 0)
		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")
		self.assertEqual(pe.references[0].allocated_amount, 236.0)
		self.assertEqual(pe.paid_amount, 186)
		self.assertEqual(pe.deductions[0].amount, 50.0)

		pe.submit()
		si.load_from_db()

		self.assertEqual(si.payment_schedule[0].payment_amount, 236.0)
		self.assertEqual(si.payment_schedule[0].paid_amount, 186)
		self.assertEqual(si.payment_schedule[0].outstanding, 0)
		self.assertEqual(si.payment_schedule[0].discounted_amount, 50)

	def _create_two_tax_invoice_with_discount(self, discount, round_off_account="Round Off - _TC"):
		"""Create a taxed Sales Invoice with an amount discount that leaves a rounding remainder."""
		si = create_sales_invoice(do_not_save=1, qty=1, rate=100)
		template_name = f"Test Discount Amount {discount} Rounding Template"
		create_payment_terms_template_with_discount(
			name=f"30 Credit Days with Rs.{discount} Discount",
			discount_type="Amount",
			discount=discount,
			template_name=template_name,
		)
		si.payment_terms_template = template_name
		set_default_account(si.company, PAYMENT_DISCOUNT, "Write Off - _TC")
		set_default_account(si.company, ROUND_OFF, round_off_account)

		for account_head, description in (
			("_Test Account VAT - _TC", "VAT"),
			("_Test Account Customs Duty - _TC", "Customs Duty"),
		):
			si.append(
				"taxes",
				{
					"charge_type": "On Net Total",
					"account_head": account_head,
					"cost_center": "_Test Cost Center - _TC",
					"description": description,
					"rate": 5,
				},
			)
		si.save()
		si.submit()
		return si

	@ERPNextTestSuite.change_settings("Accounts Settings", {"book_tax_discount_loss": 1})
	def test_payment_entry_against_discount_amount_with_tax_loss_rounding(self):
		si = self._create_two_tax_invoice_with_discount(10)

		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")
		self.assertEqual(pe.difference_amount, 0.0)
		self.assertEqual(pe.deductions[-1].account, "Round Off - _TC")
		self.assertEqual(pe.deductions[-1].amount, 0.01)

		pe.submit()
		self.assertEqual(pe.docstatus, 1)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"book_tax_discount_loss": 1})
	def test_payment_entry_against_discount_amount_with_tax_loss_negative_rounding(self):
		si = self._create_two_tax_invoice_with_discount(1)

		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")
		self.assertEqual(pe.difference_amount, 0.0)
		self.assertEqual(pe.deductions[-1].account, "Round Off - _TC")
		self.assertEqual(pe.deductions[-1].amount, -0.01)

		pe.submit()
		self.assertEqual(pe.docstatus, 1)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"book_tax_discount_loss": 1})
	def test_payment_entry_against_discount_amount_with_tax_loss_missing_round_off_account(self):
		si = self._create_two_tax_invoice_with_discount(10, round_off_account="")
		try:
			self.assertRaisesRegex(
				frappe.ValidationError,
				"Round Off Account",
				get_payment_entry,
				"Sales Invoice",
				si.name,
				bank_account="_Test Cash - _TC",
			)
		finally:
			set_default_account(si.company, ROUND_OFF, "Round Off - _TC")

	def test_early_payment_discount_on_usd_purchase_invoice_from_usd_bank(self):
		pi = make_purchase_invoice(
			supplier="_Test Supplier USD",
			credit_to="_Test Payable USD - _TC",
			currency="USD",
			conversion_rate=80,
			qty=1,
			rate=100,
			do_not_save=1,
		)
		create_payment_terms_template_with_discount()
		pi.payment_terms_template = "Test Discount Template"
		set_default_account(pi.company, PAYMENT_DISCOUNT, "Write Off - _TC")
		pi.save()
		pi.submit()

		set_usd_inr_rate(80)
		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Bank USD - _TC")
		self.assertEqual(pe.paid_amount, 90)
		self.assertEqual(pe.received_amount, 90)
		self.assertEqual(pe.deductions[0].amount, -800)
		self.assertEqual(pe.difference_amount, 0)

	def test_early_payment_discount_at_payment_exchange_rate(self):
		create_payment_terms_template_with_discount()
		set_default_account("_Test Company", PAYMENT_DISCOUNT, "Write Off - _TC")

		# invoice at 80, paid into an INR bank at 83 and at an unchanged 80
		for payment_rate, bank_amount in ((83, 7470), (80, 7200)):
			with self.subTest(payment_rate=payment_rate):
				set_usd_inr_rate(payment_rate)
				si = create_sales_invoice(
					customer="_Test Customer USD",
					debit_to="_Test Receivable USD - _TC",
					currency="USD",
					conversion_rate=80,
					do_not_save=1,
				)
				si.payment_terms_template = "Test Discount Template"
				si.save()
				si.submit()

				pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank - _TC")
				pe.reference_no = si.name
				pe.reference_date = nowdate()
				self.assertEqual(pe.paid_amount, 90)
				self.assertEqual(pe.received_amount, bank_amount)
				self.assertEqual([row.amount for row in pe.deductions], [payment_rate * 10])

				pe.submit()
				self.assertEqual(pe.difference_amount, 0)
				self.validate_gl_entries(
					pe.name,
					{
						"_Test Receivable USD - _TC": [
							"_Test Receivable USD - _TC",
							0,
							payment_rate * 100,
							si.name,
						],
						"_Test Bank - _TC": ["_Test Bank - _TC", bank_amount, 0, None],
						"Write Off - _TC": ["Write Off - _TC", payment_rate * 10, 0, None],
					},
				)

	def test_early_payment_discount_on_usd_sales_order(self):
		so = make_sales_order(customer="_Test Customer USD", currency="USD", qty=1, rate=100, do_not_save=1)
		so.conversion_rate = 80
		create_payment_terms_template_with_discount()
		so.payment_terms_template = "Test Discount Template"
		so.save()
		so.submit()

		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Bank USD - _TC")
		self.assertEqual(pe.paid_amount, 90)
		self.assertEqual(pe.received_amount, 90)

		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Bank - _TC")
		self.assertEqual(pe.paid_amount, 90)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{
			"allow_multi_currency_invoices_against_single_party_account": 1,
			"book_tax_discount_loss": 1,
		},
	)
	def test_payment_entry_multicurrency_si_with_base_currency_accounting_early_payment_discount(
		self,
	):
		"""
		1. Multi-currency SI with single currency accounting (company currency)
		2. PE with early payment discount
		3. Test if Paid Amount is calculated in company currency
		4. Test if deductions are calculated in company currency

		SI is in USD to document agreed amounts that are in USD, but the accounting is in base currency.
		"""
		si = create_sales_invoice(
			customer="_Test Customer",
			currency="USD",
			conversion_rate=50,
			do_not_save=1,
		)
		create_payment_terms_template_with_discount()
		si.payment_terms_template = "Test Discount Template"

		set_default_account(si.company, PAYMENT_DISCOUNT, "Write Off - _TC")
		si.save()
		si.submit()

		pe = get_payment_entry(
			"Sales Invoice",
			si.name,
			bank_account="_Test Bank - _TC",
		)
		pe.reference_no = si.name
		pe.reference_date = nowdate()

		# Early payment discount loss on income
		self.assertEqual(pe.paid_amount, 4500.0)  # Amount in company currency
		self.assertEqual(pe.received_amount, 4500.0)
		self.assertEqual(pe.deductions[0].amount, 500.0)
		self.assertEqual(pe.deductions[0].account, "Write Off - _TC")
		self.assertEqual(pe.difference_amount, 0.0)

		pe.insert()
		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["Debtors - _TC", 0, 5000, si.name],
				["_Test Bank - _TC", 4500, 0, None],
				["Write Off - _TC", 500.0, 0, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

		outstanding_amount = flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"))
		self.assertEqual(outstanding_amount, 0)

	def test_payment_entry_multicurrency_accounting_si_with_early_payment_discount(self):
		"""
		1. Multi-currency SI with multi-currency accounting
		2. PE with early payment discount and also exchange loss
		3. Test if Paid Amount is calculated in transaction currency
		4. Test if deductions are calculated in base/company currency
		5. Test if exchange loss is reflected in difference
		"""
		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
			do_not_save=1,
		)
		create_payment_terms_template_with_discount()
		si.payment_terms_template = "Test Discount Template"

		set_default_account(si.company, PAYMENT_DISCOUNT, "Write Off - _TC")
		si.save()
		si.submit()

		set_usd_inr_rate(50)
		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank - _TC", bank_amount=4700)
		pe.reference_no = si.name
		pe.reference_date = nowdate()

		# Early payment discount loss on income
		self.assertEqual(pe.paid_amount, 90.0)
		self.assertEqual(pe.received_amount, 4200.0)  # 5000 - 500 (discount) - 300 (exchange loss)
		self.assertEqual(pe.deductions[0].amount, 500.0)
		self.assertEqual(pe.deductions[0].account, "Write Off - _TC")

		# Exchange loss
		self.assertEqual(pe.deductions[-1].amount, 300.0)
		pe.deductions[-1].account = "_Test Exchange Gain/Loss - _TC"
		pe.deductions[-1].cost_center = "_Test Cost Center - _TC"

		pe.insert()
		pe.submit()

		self.assertEqual(pe.difference_amount, 0.0)

		expected_gle = dict(
			(d[0], d)
			for d in [
				["_Test Receivable USD - _TC", 0, 5000, si.name],
				["_Test Bank - _TC", 4200, 0, None],
				["Write Off - _TC", 500.0, 0, None],
				["_Test Exchange Gain/Loss - _TC", 300.0, 0, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

		outstanding_amount = flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"))
		self.assertEqual(outstanding_amount, 0)

	def test_payment_against_purchase_invoice_to_check_status(self):
		pi = make_purchase_invoice(
			supplier="_Test Supplier USD",
			debit_to="_Test Payable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)

		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Bank USD - _TC")
		pe.reference_no = "1"
		pe.reference_date = "2016-01-01"
		pe.source_exchange_rate = 50
		pe.insert()
		pe.submit()

		self.assertEqual(pe.paid_from_account_type, "Bank")

		outstanding_amount, status = frappe.db.get_value(
			"Purchase Invoice", pi.name, ["outstanding_amount", "status"]
		)
		self.assertEqual(flt(outstanding_amount), 0)
		self.assertEqual(status, "Paid")

		pe.cancel()

		outstanding_amount, status = frappe.db.get_value(
			"Purchase Invoice", pi.name, ["outstanding_amount", "status"]
		)
		self.assertEqual(flt(outstanding_amount), 250)
		self.assertEqual(status, "Unpaid")

	def test_payment_entry_against_si_usd_to_inr(self):
		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)
		pe = get_payment_entry(
			"Sales Invoice", si.name, party_amount=20, bank_account="_Test Bank - _TC", bank_amount=900
		)
		pe.source_exchange_rate = 50
		pe.set_amounts()
		pe.reference_no = "1"
		pe.reference_date = "2016-01-01"

		self.assertEqual(pe.deductions[0].amount, 100)
		pe.deductions[0].account = "_Test Exchange Gain/Loss - _TC"
		pe.deductions[0].cost_center = "_Test Cost Center - _TC"

		pe.insert()
		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["_Test Receivable USD - _TC", 0, 1000, si.name],
				["_Test Bank - _TC", 900, 0, None],
				["_Test Exchange Gain/Loss - _TC", 100.0, 0, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

		outstanding_amount = flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"))
		self.assertEqual(outstanding_amount, 80)

	def test_payment_entry_against_si_usd_to_usd_with_deduction_in_base_currency(self):
		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
			do_not_save=1,
		)

		si.plc_conversion_rate = 50
		si.save()
		si.submit()

		pe = get_payment_entry(
			"Sales Invoice", si.name, party_amount=20, bank_account="_Test Bank USD - _TC", bank_amount=900
		)

		pe.source_exchange_rate = 45.263
		pe.target_exchange_rate = 45.263
		pe.reference_no = "1"
		pe.reference_date = "2016-01-01"
		pe.save()

		self.assertEqual(flt(pe.difference_amount, 2), 0.0)
		self.assertEqual(flt(pe.unallocated_amount, 2), 0.0)

		# the exchange gain/loss amount is captured in reference table and a separate Journal will be submitted for them
		# payment entry will not be generating difference amount
		self.assertEqual(flt(pe.references[0].exchange_gain_loss, 2), -94.74)

	def test_payment_entry_retrieves_last_exchange_rate(self):
		from erpnext.setup.doctype.currency_exchange.test_currency_exchange import save_new_records

		self.load_test_records("Currency Exchange")
		save_new_records(self.globalTestRecords["Currency Exchange"])

		pe = frappe.new_doc("Payment Entry")
		pe.payment_type = "Pay"
		pe.company = "_Test Company"
		pe.posting_date = "2016-01-10"
		pe.paid_from = "_Test Bank USD - _TC"
		pe.paid_to = "_Test Bank - _TC"
		pe.paid_amount = 100
		pe.received_amount = 100
		pe.reference_no = "3"
		pe.reference_date = "2016-01-10"
		pe.party_type = "Supplier"
		pe.party = "_Test Supplier USD"

		pe.setup_party_account_field()
		pe.set_missing_values()
		pe.set_exchange_rate()
		pe.set_amounts()

		self.assertEqual(pe.source_exchange_rate, 65.1, f"{pe.source_exchange_rate} is not equal to {65.1}")

	def test_internal_transfer_usd_to_inr(self):
		pe = frappe.new_doc("Payment Entry")
		pe.payment_type = "Internal Transfer"
		pe.company = "_Test Company"
		pe.paid_from = "_Test Bank USD - _TC"
		pe.paid_to = "_Test Bank - _TC"
		pe.paid_amount = 100
		pe.source_exchange_rate = 50
		pe.received_amount = 4500
		pe.reference_no = "2"
		pe.reference_date = nowdate()

		pe.setup_party_account_field()
		pe.set_missing_values()
		pe.set_exchange_rate()
		pe.set_amounts()

		self.assertEqual(pe.deductions[0].amount, 500)
		pe.deductions[0].account = "_Test Exchange Gain/Loss - _TC"
		pe.deductions[0].cost_center = "_Test Cost Center - _TC"

		pe.insert()
		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["_Test Bank USD - _TC", 0, 5000, None],
				["_Test Bank - _TC", 4500, 0, None],
				["_Test Exchange Gain/Loss - _TC", 500.0, 0, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

	def test_internal_transfer_sets_bank_accounts(self):
		frappe.get_doc({"doctype": "Bank", "bank_name": "_Test IT Bank"}).insert(ignore_if_duplicate=True)
		bank_accounts = {}
		for gl_account in ("_Test Bank - _TC", "_Test Bank USD - _TC"):
			bank_accounts[gl_account] = (
				frappe.db.get_value("Bank Account", {"account": gl_account})
				or frappe.get_doc(
					{
						"doctype": "Bank Account",
						"account_name": gl_account,
						"bank": "_Test IT Bank",
						"account": gl_account,
					}
				)
				.insert()
				.name
			)
			frappe.db.set_value("Bank Account", bank_accounts[gl_account], "disabled", 0)

		pe = frappe.new_doc("Payment Entry")
		pe.payment_type = "Internal Transfer"
		pe.company = "_Test Company"
		pe.paid_from = "_Test Bank USD - _TC"
		pe.paid_to = "_Test Bank - _TC"
		pe.paid_amount = 100
		pe.source_exchange_rate = 50
		pe.received_amount = 5000
		pe.reference_no = "3"
		pe.reference_date = nowdate()
		pe.insert()

		self.assertEqual(pe.paid_from_bank_account, bank_accounts["_Test Bank USD - _TC"])
		self.assertEqual(pe.paid_to_bank_account, bank_accounts["_Test Bank - _TC"])

		# switching away from Internal Transfer clears them
		pe.payment_type = "Pay"
		pe.set_internal_transfer_bank_accounts()
		self.assertIsNone(pe.paid_from_bank_account)
		self.assertIsNone(pe.paid_to_bank_account)

	def test_internal_transfer_rejects_same_account(self):
		pe = frappe.new_doc("Payment Entry")
		pe.payment_type = "Internal Transfer"
		pe.company = "_Test Company"
		pe.paid_from = "_Test Bank - _TC"
		pe.paid_to = "_Test Bank - _TC"
		pe.paid_amount = 100
		pe.received_amount = 100
		pe.reference_no = "same-account-transfer"
		pe.reference_date = nowdate()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Paid From and Paid To accounts must be different",
			pe.insert,
		)

	def test_bank_charges_deduction(self):
		bank_charges_account = create_account(
			parent_account="Indirect Expenses - _TC",
			account_name="_Test Bank Charges",
			company="_Test Company",
		)
		set_default_account("_Test Company", BANK_CHARGES, bank_charges_account)

		pe = frappe.new_doc("Payment Entry")
		pe.payment_type = "Internal Transfer"
		pe.company = "_Test Company"
		pe.paid_from = "_Test Bank - _TC"
		pe.paid_to = "_Test Cash - _TC"
		pe.paid_amount = 1000
		pe.received_amount = 990
		pe.reference_no = "4"
		pe.reference_date = nowdate()

		pe.setup_party_account_field()
		pe.set_missing_values()
		pe.set_exchange_rate()
		pe.set_amounts()

		self.assertEqual(pe.deductions[0].account, bank_charges_account)
		self.assertEqual(pe.deductions[0].amount, 10)
		pe.deductions[0].cost_center = "_Test Cost Center - _TC"

		pe.insert()
		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["_Test Bank - _TC", 0, 1000, None],
				["_Test Cash - _TC", 990, 0, None],
				[bank_charges_account, 10, 0, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

	def test_cross_currency_transfer_ignores_bank_charges_account(self):
		exchange_gain_loss_account = get_default_account("_Test Company", EXCHANGE_GAIN_LOSS)
		bank_charges_account = create_account(
			parent_account="Indirect Expenses - _TC",
			account_name="_Test Bank Charges",
			company="_Test Company",
		)
		set_default_account("_Test Company", BANK_CHARGES, bank_charges_account)

		pe = frappe.new_doc("Payment Entry")
		pe.payment_type = "Internal Transfer"
		pe.company = "_Test Company"
		pe.paid_from = "_Test Bank USD - _TC"
		pe.paid_to = "_Test Bank - _TC"
		pe.paid_amount = 100
		pe.source_exchange_rate = 50
		pe.received_amount = 4500
		pe.reference_no = "5"
		pe.reference_date = nowdate()

		pe.setup_party_account_field()
		pe.set_missing_values()
		pe.set_exchange_rate()
		pe.set_amounts()

		self.assertEqual(pe.deductions[0].account, exchange_gain_loss_account)
		self.assertEqual(pe.deductions[0].amount, 500)
		pe.deductions[0].cost_center = "_Test Cost Center - _TC"

		pe.insert()
		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["_Test Bank USD - _TC", 0, 5000, None],
				["_Test Bank - _TC", 4500, 0, None],
				[exchange_gain_loss_account, 500.0, 0, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

	def test_cross_currency_transfer_splits_bank_charge_and_exchange_gain_loss(self):
		exchange_gain_loss_account = get_default_account("_Test Company", EXCHANGE_GAIN_LOSS)
		bank_charges_account = create_account(
			parent_account="Indirect Expenses - _TC",
			account_name="_Test Bank Charges",
			company="_Test Company",
		)

		pe = frappe.new_doc("Payment Entry")
		pe.payment_type = "Internal Transfer"
		pe.company = "_Test Company"
		pe.paid_from = "_Test Bank USD - _TC"
		pe.paid_to = "_Test Bank - _TC"
		pe.paid_amount = 100
		pe.source_exchange_rate = 50
		pe.received_amount = 4500
		pe.reference_no = "6"
		pe.reference_date = nowdate()
		pe.append(
			"deductions",
			{
				"account": bank_charges_account,
				"cost_center": "_Test Cost Center - _TC",
				"amount": 100,
			},
		)

		pe.setup_party_account_field()
		pe.set_missing_values()
		pe.set_exchange_rate()
		pe.set_amounts()

		deductions = {d.account: d for d in pe.deductions}
		self.assertEqual(deductions[bank_charges_account].amount, 100)
		self.assertEqual(deductions[exchange_gain_loss_account].amount, 400)
		self.assertTrue(deductions[exchange_gain_loss_account].is_exchange_gain_loss)
		self.assertEqual(pe.difference_amount, 0)

		for d in pe.deductions:
			d.cost_center = "_Test Cost Center - _TC"

		pe.insert()
		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["_Test Bank USD - _TC", 0, 5000, None],
				["_Test Bank - _TC", 4500, 0, None],
				[exchange_gain_loss_account, 400.0, 0, None],
				[bank_charges_account, 100.0, 0, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

	def test_pay_supplier_against_net_negative_references(self):
		pi = make_purchase_invoice(qty=1, rate=100)
		debit_note = make_purchase_invoice(qty=-3, rate=100, is_return=1, do_not_save=1)
		debit_note.update_outstanding_for_self = 1
		debit_note.submit()

		pe = create_payment_entry(paid_amount=200)
		for reference_name, allocated_amount in ((pi.name, 100), (debit_note.name, -300)):
			pe.append(
				"references",
				{
					"reference_doctype": "Purchase Invoice",
					"reference_name": reference_name,
					"allocated_amount": allocated_amount,
				},
			)

		# the supplier owes 200 net, so this is a receipt
		self.assertRaisesRegex(frappe.ValidationError, "net negative outstanding", pe.save)

	def test_payment_against_negative_sales_invoice(self):
		si1 = create_sales_invoice()

		# create full payment entry against si1
		pe2 = get_payment_entry("Sales Invoice", si1.name, bank_account="_Test Cash - _TC")
		pe2.insert()
		pe2.submit()

		# create return entry against si1
		cr_note = create_sales_invoice(is_return=1, return_against=si1.name, qty=-1)
		si1_outstanding = frappe.db.get_value("Sales Invoice", si1.name, "outstanding_amount")

		# create JE(credit note) manually against si1 and cr_note
		je = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": si1.company,
				"voucher_type": "Credit Note",
				"posting_date": nowdate(),
			}
		)
		je.append(
			"accounts",
			{
				"account": si1.debit_to,
				"party_type": "Customer",
				"party": si1.customer,
				"debit": 0,
				"credit": 100,
				"debit_in_account_currency": 0,
				"credit_in_account_currency": 100,
				"reference_type": si1.doctype,
				"reference_name": si1.name,
				"cost_center": si1.items[0].cost_center,
			},
		)
		je.append(
			"accounts",
			{
				"account": cr_note.debit_to,
				"party_type": "Customer",
				"party": cr_note.customer,
				"debit": 100,
				"credit": 0,
				"debit_in_account_currency": 100,
				"credit_in_account_currency": 0,
				"reference_type": cr_note.doctype,
				"reference_name": cr_note.name,
				"cost_center": cr_note.items[0].cost_center,
			},
		)
		je.save().submit()

		si1_outstanding = frappe.db.get_value("Sales Invoice", si1.name, "outstanding_amount")
		self.assertEqual(si1_outstanding, -100)

		# pay more than outstanding against si1
		pe3 = get_payment_entry("Sales Invoice", si1.name, bank_account="_Test Cash - _TC")

		# pay negative outstanding against si1
		pe3.paid_to = "Debtors - _TC"
		pe3.paid_amount = pe3.received_amount = 100

		pe3.insert()
		pe3.submit()

		expected_gle = dict(
			(d[0], d) for d in [["Debtors - _TC", 100, 0, si1.name], ["_Test Cash - _TC", 0, 100, None]]
		)

		self.validate_gl_entries(pe3.name, expected_gle)

		outstanding_amount = flt(frappe.db.get_value("Sales Invoice", si1.name, "outstanding_amount"))
		self.assertEqual(outstanding_amount, 0)

		pe3.cancel()

		outstanding_amount = flt(frappe.db.get_value("Sales Invoice", si1.name, "outstanding_amount"))
		self.assertEqual(outstanding_amount, -100)

	def validate_gl_entries(self, voucher_no, expected_gle):
		gl_entries = self.get_gle(voucher_no)

		self.assertTrue(gl_entries)

		for gle in gl_entries:
			self.assertEqual(expected_gle[gle.account][0], gle.account)
			self.assertEqual(expected_gle[gle.account][1], gle.debit)
			self.assertEqual(expected_gle[gle.account][2], gle.credit)
			self.assertEqual(expected_gle[gle.account][3], gle.against_voucher)

	def get_gle(self, voucher_no):
		return frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Payment Entry", "voucher_no": voucher_no},
			fields=["account", "debit", "credit", "against_voucher"],
			order_by="account asc",
		)

	def test_payment_entry_write_off_difference(self):
		si = create_sales_invoice()
		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")
		pe.reference_no = "1"
		pe.reference_date = "2016-01-01"
		pe.received_amount = pe.paid_amount = 110
		pe.insert()

		self.assertEqual(pe.unallocated_amount, 10)

		pe.received_amount = pe.paid_amount = 95
		pe.append(
			"deductions",
			{"account": "_Test Write Off - _TC", "cost_center": "_Test Cost Center - _TC", "amount": 5},
		)
		pe.save()

		self.assertEqual(pe.unallocated_amount, 0)
		self.assertEqual(pe.difference_amount, 0)

		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["Debtors - _TC", 0, 100, si.name],
				["_Test Cash - _TC", 95, 0, None],
				["_Test Write Off - _TC", 5, 0, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

	def test_reallocation_with_deductions(self):
		for make_invoice in (create_sales_invoice, make_purchase_invoice):
			for currency, total, party_amount, deduction, exchange_difference in (
				("INR", 1000, 950, 50, 0),
				("INR", 1000, 1050, -50, 0),
				("USD", 100, 99, 83, 0),
				("USD", 100, 101, -83, 0),
				("USD", 100, 100, 0, 50),
				("USD", 100, 99, 83, 10),
				("USD", 100, 49, 83, 10),
			):
				with self.subTest(
					invoice=make_invoice.__name__,
					currency=currency,
					party_amount=party_amount,
					deduction=deduction,
					exchange_difference=exchange_difference,
				):
					invoice = make_invoice(qty=1, rate=total, currency=currency, do_not_save=True)
					if currency == "USD":
						invoice.conversion_rate = 83
						if invoice.doctype == "Sales Invoice":
							invoice.customer = "_Test Customer USD"
							invoice.debit_to = "_Test Receivable USD - _TC"
						else:
							invoice.supplier = "_Test Supplier USD"
							invoice.credit_to = "_Test Payable USD - _TC"
					invoice.insert().submit()

					payment = get_payment_entry(
						invoice.doctype, invoice.name, bank_account="_Test Cash - _TC"
					)
					if payment.payment_type == "Receive":
						payment.paid_amount = party_amount
						payment.source_exchange_rate = invoice.conversion_rate
						payment.received_amount = party_amount * invoice.conversion_rate - exchange_difference
					else:
						payment.received_amount = party_amount
						payment.target_exchange_rate = invoice.conversion_rate
						payment.paid_amount = party_amount * invoice.conversion_rate + exchange_difference
					if deduction:
						payment.append(
							"deductions",
							{
								"account": "_Test Write Off - _TC",
								"cost_center": "_Test Cost Center - _TC",
								"amount": deduction * (1 if payment.payment_type == "Receive" else -1),
							},
						)
					payment.set_amounts()
					expected_allocation = 50 if party_amount == 49 else total
					for paid_amount_change in (False, True):
						payment.references[0].allocated_amount = 0
						payment.allocate_amount_to_references(party_amount, paid_amount_change, True)
						self.assertEqual(payment.references[0].allocated_amount, expected_allocation)
						payment.save()
						self.assertEqual(payment.unallocated_amount, 0)
						self.assertEqual(payment.difference_amount, 0)
					payment.submit()
					self.assertEqual(invoice.reload().outstanding_amount, total - expected_allocation)
					entries = self.get_gle(payment.name)
					self.assertEqual(sum(row.debit - row.credit for row in entries), 0)
					self.assertEqual(
						sum(row.debit + row.credit for row in entries if row.against_voucher == invoice.name),
						expected_allocation * invoice.conversion_rate,
					)
					payment.cancel()
					self.assertEqual(invoice.reload().outstanding_amount, total)
					invoice.cancel()

	def test_payment_entry_exchange_gain_loss(self):
		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)
		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank USD - _TC")
		pe.reference_no = "1"
		pe.reference_date = "2016-01-01"
		pe.source_exchange_rate = 55
		pe.save()

		self.assertEqual(pe.unallocated_amount, 0)
		self.assertEqual(pe.difference_amount, 0)
		self.assertEqual(pe.references[0].exchange_gain_loss, 500)
		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["_Test Receivable USD - _TC", 0, 5500, si.name],
				["_Test Bank USD - _TC", 5500, 0, None],
			]
		)

		self.validate_gl_entries(pe.name, expected_gle)

		# Exchange gain/loss should have been posted through a journal
		exc_je_for_si = self.get_journals_for(si.doctype, si.name)
		exc_je_for_pe = self.get_journals_for(pe.doctype, pe.name)

		self.assertEqual(exc_je_for_si, exc_je_for_pe)
		outstanding_amount = flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"))
		self.assertEqual(outstanding_amount, 0)

	def test_journal_payment_uses_booked_exchange_rate(self):
		settings = frappe.get_doc("Accounts Settings")
		settings.allow_stale = 1
		settings.save()
		exchange = frappe.new_doc("Currency Exchange")
		exchange.update(
			{
				"date": "2019-04-01",
				"from_currency": "USD",
				"to_currency": "INR",
				"exchange_rate": 85,
				"for_buying": 1,
				"for_selling": 1,
			}
		)
		exchange.insert()

		for party_type, account, counter_account in (
			("Customer", "_Test Receivable USD - _TC", "Sales - _TC"),
			("Supplier", "_Test Payable USD - _TC", "Cost of Goods Sold - _TC"),
		):
			party = f"_Test {party_type} USD"
			party_side = "debit" if party_type == "Customer" else "credit"
			counter_side = "credit" if party_type == "Customer" else "debit"
			journal = frappe.get_doc(
				{
					"doctype": "Journal Entry",
					"company": "_Test Company",
					"posting_date": "2019-04-01",
					"multi_currency": 1,
					"accounts": [
						{
							"account": account,
							"party_type": party_type,
							"party": party,
							"exchange_rate": rate,
							party_side + "_in_account_currency": amount,
						}
						for amount, rate in ((40, 65), (60, 90))
					],
				}
			)
			journal.append(
				"accounts",
				{
					"account": counter_account,
					counter_side + "_in_account_currency": 8000,
					"cost_center": "Main - _TC",
				},
			)
			journal.submit()
			other_journal = frappe.copy_doc(journal)
			for row in other_journal.accounts[:2]:
				row.exchange_rate = 85
			other_journal.accounts[2].set(counter_side + "_in_account_currency", 8500)
			other_journal.submit()

			details = get_reference_details("Journal Entry", journal.name, "USD", party_type, party, account)
			self.assertEqual(details.exchange_rate, 80)
			outstanding = get_outstanding_reference_documents(
				{
					"company": journal.company,
					"party_type": party_type,
					"party": party,
					"party_account": account,
					"get_outstanding_invoices": True,
				}
			)
			self.assertEqual(
				next(row for row in outstanding if row.voucher_no == journal.name).exchange_rate, 80
			)

			for payment_rate, amount in ((80, 100), (90, 100), (90, 40), (70, 40)):
				with self.subTest(party_type=party_type, payment_rate=payment_rate, amount=amount):
					payment = frappe.get_doc(
						{
							"doctype": "Payment Entry",
							"company": journal.company,
							"posting_date": "2019-04-15",
							"payment_type": "Receive" if party_type == "Customer" else "Pay",
							"party_type": party_type,
							"party": party,
							"paid_from": account if party_type == "Customer" else "_Test Bank USD - _TC",
							"paid_to": "_Test Bank USD - _TC" if party_type == "Customer" else account,
							"paid_amount": amount,
							"received_amount": amount,
							"source_exchange_rate": payment_rate,
							"target_exchange_rate": payment_rate,
							"reference_no": "JE-SETTLEMENT",
							"reference_date": "2019-04-15",
							"references": [
								{
									"reference_doctype": "Journal Entry",
									"reference_name": other_journal.name,
									"allocated_amount": amount,
								}
							],
						}
					).insert()
					self.assertNotEqual(payment.references[0].exchange_gain_loss, 0)
					# Changing a saved draft's reference must refresh its booked rate.
					payment.references[0].reference_name = journal.name
					payment.submit()
					self.assertEqual(payment.references[0].exchange_rate, 80)
					self.assertEqual(payment.references[0].exchange_gain_loss, (payment_rate - 80) * amount)
					journals = self.get_journals_for(payment.doctype, payment.name)
					self.assertEqual(bool(journals), payment_rate != 80)
					entries = frappe.get_all(
						"GL Entry",
						filters={
							"voucher_no": [
								"in",
								[journal.name, payment.name, *(row.parent for row in journals)],
							],
							"account": account,
							"party_type": party_type,
							"party": party,
							"is_cancelled": 0,
						},
						fields=["debit", "credit", "debit_in_account_currency", "credit_in_account_currency"],
					)
					balance = (100 - amount) * (1 if party_type == "Customer" else -1)
					self.assertEqual(sum(row.debit - row.credit for row in entries), balance * 80)
					self.assertEqual(
						sum(
							row.debit_in_account_currency - row.credit_in_account_currency for row in entries
						),
						balance,
					)
					self.assertEqual(
						get_reference_details(
							"Journal Entry", journal.name, "USD", party_type, party
						).outstanding_amount,
						100 - amount,
					)
					payment.cancel()
					self.assertEqual(
						get_reference_details(
							"Journal Entry", journal.name, "USD", party_type, party
						).outstanding_amount,
						100,
					)
					for row in journals:
						self.assertEqual(frappe.db.get_value("Journal Entry", row.parent, "docstatus"), 2)

	def test_journal_reference_rate_requires_read_permission(self):
		journal = make_journal_entry("_Test Receivable USD - _TC", "Sales - _TC", 8000, save=False)
		journal.accounts[0].update(
			{
				"party_type": "Customer",
				"party": "_Test Customer USD",
				"debit_in_account_currency": 100,
				"exchange_rate": 80,
			}
		)
		journal.submit()
		args = {
			"company": journal.company,
			"party_type": "Customer",
			"party": "_Test Customer USD",
			"party_account": "_Test Receivable USD - _TC",
			"get_outstanding_invoices": True,
		}
		user = make_fenced_user("journal-rate@example.com", ["Accounts User"])
		with as_user(user):
			outstanding = get_outstanding_reference_documents(args)
			self.assertEqual(
				next(row for row in outstanding if row.voucher_no == journal.name).exchange_rate, 80
			)

		make_fenced_user(user, ["Sales User"])
		with as_user(user):
			self.assertTrue(frappe.has_permission("Customer", "read", "_Test Customer USD"))
			self.assertFalse(frappe.has_permission("Journal Entry", "read", journal.name))
			self.assertRaises(frappe.PermissionError, get_outstanding_reference_documents, args)

	def test_outstanding_documents_need_payment_entry_and_voucher_read(self):
		si = create_sales_invoice(qty=1, rate=1000)
		readable_si = create_sales_invoice(qty=1, rate=500)
		args = {
			"company": "_Test Company",
			"party_type": "Customer",
			"party": "_Test Customer",
			"party_account": "Debtors - _TC",
			"get_outstanding_invoices": True,
			"get_orders_to_be_billed": True,
		}

		user = make_fenced_user("outstanding-docs@example.com", ["Stock User"])
		with as_user(user):
			self.assertTrue(frappe.has_permission("Customer", "read", "_Test Customer"))
			self.assertRaises(frappe.PermissionError, get_outstanding_reference_documents, args)

		make_fenced_user(user, ["Accounts User"], [("Sales Invoice", readable_si.name)])
		with as_user(user):
			vouchers = {d.voucher_no for d in get_outstanding_reference_documents(args)}
			self.assertIn(readable_si.name, vouchers)
			self.assertNotIn(si.name, vouchers)

	def test_outstanding_documents_filtered_by_voucher(self):
		si = create_sales_invoice(qty=1, rate=100)
		pe = get_payment_entry(si.doctype, si.name, bank_account="_Test Bank - _TC")
		pe.reference_no, pe.reference_date = "1", nowdate()
		pe.paid_amount = pe.received_amount = 60
		pe.references[0].allocated_amount = 60
		pe.submit()
		credit_note = create_sales_invoice(qty=-1, rate=100, is_return=1)

		args = {
			"company": si.company,
			"party_type": "Customer",
			"party": si.customer,
			"party_account": si.debit_to,
			"get_outstanding_invoices": True,
			"voucher_type": "Sales Invoice",
		}
		references = get_outstanding_reference_documents({**args, "voucher_no": si.name})
		self.assertEqual([(r.voucher_no, r.outstanding_amount) for r in references], [(si.name, 40)])

		references = get_outstanding_reference_documents({**args, "voucher_no": credit_note.name})
		self.assertEqual([r.voucher_no for r in references], [credit_note.name])

	def test_exchange_gain_loss_split_accounts(self):
		gain_account = create_account(
			account_name="_Test Exchange Gain",
			parent_account="Indirect Expenses - _TC",
			company="_Test Company",
		)
		loss_account = create_account(
			account_name="_Test Exchange Loss",
			parent_account="Indirect Expenses - _TC",
			company="_Test Company",
		)
		set_default_account("_Test Company", EXCHANGE_GAIN, gain_account)
		set_default_account("_Test Company", EXCHANGE_LOSS, loss_account)

		si_gain = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)
		pe_gain = get_payment_entry("Sales Invoice", si_gain.name, bank_account="_Test Bank USD - _TC")
		pe_gain.reference_no = "1"
		pe_gain.reference_date = "2016-01-01"
		pe_gain.source_exchange_rate = 55
		pe_gain.save()
		self.assertEqual(pe_gain.references[0].exchange_gain_loss, 500)
		pe_gain.submit()

		self.assertEqual(self.get_gain_loss_journal_account(pe_gain.name), gain_account)

		si_loss = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=55,
		)
		pe_loss = get_payment_entry("Sales Invoice", si_loss.name, bank_account="_Test Bank USD - _TC")
		pe_loss.reference_no = "2"
		pe_loss.reference_date = "2016-01-01"
		pe_loss.source_exchange_rate = 50
		pe_loss.save()
		self.assertEqual(pe_loss.references[0].exchange_gain_loss, -500)
		pe_loss.submit()

		self.assertEqual(self.get_gain_loss_journal_account(pe_loss.name), loss_account)

	def get_gain_loss_journal_account(self, payment_entry_name: str) -> str | None:
		return frappe.db.get_value(
			"Journal Entry Account",
			{"reference_type": "Payment Entry", "reference_name": payment_entry_name, "docstatus": 1},
			"account",
		)

	def test_payment_entry_against_sales_invoice_with_cost_centre(self):
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center

		cost_center = "_Test Cost Center for BS Account - _TC"
		create_cost_center(cost_center_name="_Test Cost Center for BS Account", company="_Test Company")

		si = create_sales_invoice_against_cost_center(cost_center=cost_center, debit_to="Debtors - _TC")

		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank - _TC")
		self.assertEqual(pe.cost_center, si.cost_center)

		pe.reference_no = "112211-1"
		pe.reference_date = nowdate()
		pe.paid_to = "_Test Bank - _TC"
		pe.paid_amount = si.grand_total
		pe.insert()
		pe.submit()

		expected_values = {
			"_Test Bank - _TC": {"cost_center": cost_center},
			"Debtors - _TC": {"cost_center": cost_center},
		}

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Payment Entry", "voucher_no": pe.name},
			fields=[
				"account",
				"cost_center",
				"account_currency",
				"debit",
				"credit",
				"debit_in_account_currency",
				"credit_in_account_currency",
			],
			order_by="account asc",
		)

		self.assertTrue(gl_entries)

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account]["cost_center"], gle.cost_center)

	def test_payment_entry_against_purchase_invoice_with_cost_center(self):
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center

		cost_center = "_Test Cost Center for BS Account - _TC"
		create_cost_center(cost_center_name="_Test Cost Center for BS Account", company="_Test Company")

		pi = make_purchase_invoice_against_cost_center(cost_center=cost_center, credit_to="Creditors - _TC")

		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Bank - _TC")
		self.assertEqual(pe.cost_center, pi.cost_center)

		pe.reference_no = "112222-1"
		pe.reference_date = nowdate()
		pe.paid_from = "_Test Bank - _TC"
		pe.paid_amount = pi.grand_total
		pe.insert()
		pe.submit()

		expected_values = {
			"_Test Bank - _TC": {"cost_center": cost_center},
			"Creditors - _TC": {"cost_center": cost_center},
		}

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Payment Entry", "voucher_no": pe.name},
			fields=[
				"account",
				"cost_center",
				"account_currency",
				"debit",
				"credit",
				"debit_in_account_currency",
				"credit_in_account_currency",
			],
			order_by="account asc",
		)

		self.assertTrue(gl_entries)

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account]["cost_center"], gle.cost_center)

	def test_payment_entry_account_and_party_balance_with_cost_center(self):
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center
		from erpnext.accounts.utils import get_balance_on

		cost_center = "_Test Cost Center for BS Account - _TC"
		create_cost_center(cost_center_name="_Test Cost Center for BS Account", company="_Test Company")

		si = create_sales_invoice_against_cost_center(cost_center=cost_center, debit_to="Debtors - _TC")

		account_balance = get_balance_on(account="_Test Bank - _TC", cost_center=si.cost_center)
		party_balance = get_balance_on(party_type="Customer", party=si.customer, cost_center=si.cost_center)
		party_account_balance = get_balance_on(si.debit_to, cost_center=si.cost_center)

		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "112211-1"
		pe.reference_date = nowdate()
		pe.paid_to = "_Test Bank - _TC"
		pe.paid_amount = si.grand_total
		pe.insert()
		pe.submit()

		expected_account_balance = account_balance + si.grand_total
		expected_party_balance = party_balance - si.grand_total
		expected_party_account_balance = party_account_balance - si.grand_total

		account_balance = get_balance_on(account=pe.paid_to, cost_center=pe.cost_center)
		party_balance = get_balance_on(party_type="Customer", party=pe.party, cost_center=pe.cost_center)
		party_account_balance = get_balance_on(account=pe.paid_from, cost_center=pe.cost_center)

		self.assertEqual(pe.cost_center, si.cost_center)
		self.assertEqual(flt(expected_account_balance), account_balance)
		self.assertEqual(flt(expected_party_balance), party_balance)
		self.assertEqual(flt(expected_party_account_balance, 2), flt(party_account_balance, 2))

	def test_gl_of_multi_currency_payment_transaction(self):
		from erpnext.setup.doctype.currency_exchange.test_currency_exchange import save_new_records

		self.load_test_records("Currency Exchange")
		save_new_records(self.globalTestRecords["Currency Exchange"])
		paid_from = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="_Test Cash USD",
			company="_Test Company",
			account_type="Cash",
			account_currency="USD",
		)
		payment_entry = create_payment_entry(
			party="_Test Supplier USD",
			paid_from=paid_from,
			paid_to="_Test Payable USD - _TC",
			paid_amount=100,
			save=True,
		)
		payment_entry.source_exchange_rate = 84.4
		payment_entry.target_exchange_rate = 84.4
		payment_entry.save()
		payment_entry = payment_entry.submit()
		gle = qb.DocType("GL Entry")
		gl_entries = (
			qb.from_(gle)
			.select(
				gle.account,
				gle.debit,
				gle.credit,
				gle.debit_in_account_currency,
				gle.credit_in_account_currency,
				gle.debit_in_transaction_currency,
				gle.credit_in_transaction_currency,
				gle.transaction_currency,
				gle.transaction_exchange_rate,
			)
			.orderby(gle.account)
			.where(gle.voucher_no == payment_entry.name)
			.run()
		)
		# transaction currency/rate come from the paid-from USD account (company currency is INR)
		expected_gl_entries = (
			(paid_from, 0.0, 8440.0, 0.0, 100.0, 0.0, 100.0, "USD", 84.4),
			("_Test Payable USD - _TC", 8440.0, 0.0, 100.0, 0.0, 100.0, 0.0, "USD", 84.4),
		)
		self.assertEqual(gl_entries, expected_gl_entries)

	def test_multi_currency_payment_entry_with_taxes(self):
		payment_entry = create_payment_entry(
			party="_Test Supplier USD", paid_to="_Test Payable USD - _TC", save=True
		)
		payment_entry.append(
			"taxes",
			{
				"account_head": "_Test Account Service Tax - _TC",
				"charge_type": "Actual",
				"tax_amount": 10,
				"add_deduct_tax": "Add",
				"description": "Test",
			},
		)

		payment_entry.save()
		self.assertEqual(payment_entry.base_total_taxes_and_charges, 10)
		self.assertEqual(
			flt(payment_entry.total_taxes_and_charges, 2), flt(10 / payment_entry.target_exchange_rate, 2)
		)

	def test_gl_of_multi_currency_payment_with_taxes(self):
		frappe.db.set_single_value("Accounts Settings", "merge_similar_account_heads", 1)
		payment_entry = create_payment_entry(
			party="_Test Supplier USD", paid_to="_Test Payable USD - _TC", save=True
		)
		payment_entry.append(
			"taxes",
			{
				"account_head": "_Test Account Service Tax - _TC",
				"charge_type": "Actual",
				"tax_amount": 100,
				"add_deduct_tax": "Add",
				"description": "Test",
			},
		)
		payment_entry.target_exchange_rate = 80
		payment_entry.received_amount = 12.5
		payment_entry = payment_entry.submit()
		gle = qb.DocType("GL Entry")
		gl_entries = (
			qb.from_(gle)
			.select(
				gle.account,
				gle.debit,
				gle.credit,
				gle.debit_in_account_currency,
				gle.credit_in_account_currency,
			)
			.orderby(gle.account)
			.where(gle.voucher_no == payment_entry.name)
			.run()
		)

		expected_gl_entries = (
			("_Test Account Service Tax - _TC", 100.0, 0.0, 100.0, 0.0),
			("_Test Bank - _TC", 0.0, 1100.0, 0.0, 1100.0),
			("_Test Payable USD - _TC", 1000.0, 0.0, 12.5, 0),
		)

		self.assertEqual(gl_entries, expected_gl_entries)

	def test_payment_entry_with_inclusive_tax(self):
		# inclusive tax built server-side: base_tax_amount is None until apply_taxes()
		payment_entry = create_payment_entry(paid_amount=1180)
		payment_entry.append(
			"taxes",
			{
				"account_head": "_Test Account Service Tax - _TC",
				"charge_type": "On Paid Amount",
				"rate": 18,
				"included_in_paid_amount": 1,
				"add_deduct_tax": "Add",
				"description": "Service Tax",
			},
		)
		payment_entry.save()
		payment_entry.submit()

		# 1180 incl 18% => 1000 base + 180 tax
		self.assertEqual(flt(payment_entry.total_taxes_and_charges, 2), 180.0)
		self.assertEqual(flt(payment_entry.unallocated_amount, 2), 1000.0)

	def test_inclusive_tax_in_one_validation(self):
		def make_receipt(paid_amount):
			payment_entry = create_payment_entry(
				payment_type="Receive",
				party_type="Customer",
				party="_Test Customer",
				paid_from="Debtors - _TC",
				paid_to="_Test Bank - _TC",
				paid_amount=paid_amount,
			)
			payment_entry.append(
				"taxes",
				{
					"account_head": "_Test Account Service Tax - _TC",
					"charge_type": "On Paid Amount",
					"rate": 10,
					"included_in_paid_amount": 1,
					"add_deduct_tax": "Add",
					"description": "Service Tax",
					"cost_center": "_Test Cost Center - _TC",
				},
			)
			return payment_entry

		# inserted as submitted: one validation pass
		submitted = make_receipt(1100)
		submitted.docstatus = 1
		submitted.insert()

		# saved, then the amount changed and submitted in one call
		edited = make_receipt(2200)
		edited.save()
		edited.paid_amount = edited.received_amount = 3300
		edited.submit()

		for payment_entry, party_amount, tax_amount in ((submitted, 1000, 100), (edited, 3000, 300)):
			self.assertEqual(payment_entry.unallocated_amount, party_amount)
			self.validate_gl_entries(
				payment_entry.name,
				{
					"_Test Bank - _TC": ["_Test Bank - _TC", party_amount + tax_amount, 0, None],
					"Debtors - _TC": ["Debtors - _TC", 0, party_amount, None],
					"_Test Account Service Tax - _TC": [
						"_Test Account Service Tax - _TC",
						0,
						tax_amount,
						None,
					],
				},
			)

	def test_payment_amounts_after_tax_use_bank_currency(self):
		for payment_type, (bank_currency, exchange_rate), tax_type in product(
			("Receive", "Pay"), (("INR", 1), ("USD", 80)), ("Add", "Deduct", "Inclusive", "None")
		):
			with self.subTest(payment_type=payment_type, currency=bank_currency, tax_type=tax_type):
				bank = "_Test Bank USD - _TC" if bank_currency == "USD" else "_Test Bank - _TC"
				is_receipt = payment_type == "Receive"
				payment = create_payment_entry(
					payment_type=payment_type,
					party_type="Customer" if is_receipt else "Supplier",
					party="_Test Customer" if is_receipt else "_Test Supplier",
					paid_from="Debtors - _TC" if is_receipt else bank,
					paid_to=bank if is_receipt else "Creditors - _TC",
					paid_amount=8000 if is_receipt else 8000 / exchange_rate,
				)
				payment.source_exchange_rate = 1 if is_receipt else exchange_rate
				payment.target_exchange_rate = exchange_rate if is_receipt else 1
				payment.received_amount = 8000 / exchange_rate if is_receipt else 8000
				if tax_type != "None":
					payment.append(
						"taxes",
						{
							"account_head": "_Test Account Service Tax - _TC",
							"charge_type": "On Paid Amount",
							"rate": 10,
							"add_deduct_tax": "Deduct" if tax_type == "Deduct" else "Add",
							"included_in_paid_amount": tax_type == "Inclusive",
							"description": "Service Tax",
						},
					)
				payment.submit()
				base_amount = {"Add": 8800, "Deduct": 7200}.get(tax_type, 8000)
				amount_field = "received_amount_after_tax" if is_receipt else "paid_amount_after_tax"
				self.assertEqual(payment.get(amount_field), base_amount / exchange_rate)
				self.assertEqual(payment.get("base_" + amount_field), base_amount)
				entries = frappe.get_all(
					"GL Entry",
					filters={"voucher_no": payment.name, "account": bank, "is_cancelled": 0},
					fields=["debit", "credit", "debit_in_account_currency", "credit_in_account_currency"],
				)
				self.assertEqual(abs(sum(row.debit - row.credit for row in entries)), base_amount)
				self.assertEqual(
					abs(
						sum(row.debit_in_account_currency - row.credit_in_account_currency for row in entries)
					),
					base_amount / exchange_rate,
				)
				transaction = (
					frappe.get_doc(
						{
							"doctype": "Bank Transaction",
							"date": nowdate(),
							"bank_account": make_bank_account(
								f"_Test Payment Tax Bank {bank_currency}", payment.company, bank
							),
							"currency": bank_currency,
							"deposit" if is_receipt else "withdrawal": base_amount / exchange_rate,
						}
					)
					.insert()
					.submit()
				)
				matches = get_linked_payments(
					transaction.name, ["payment_entry", "exact_match"], nowdate(), nowdate()
				)
				self.assertIn(payment.name, [row.name for row in matches])
				report = bank_reconciliation_statement(
					frappe._dict(company=payment.company, account=bank, report_date=nowdate())
				)[1]
				row = next(row for row in report if row.get("payment_entry") == payment.name)
				self.assertEqual(row.debit if is_receipt else row.credit, base_amount / exchange_rate)
				transaction.cancel()
				payment.cancel()

	def test_purchase_invoice_hold_release_dates(self):
		for release_date, blocked in (
			(None, True),
			(add_days(nowdate(), 1), True),
			(nowdate(), False),
			(add_days(nowdate(), -1), False),
		):
			with freeze_time(add_days(nowdate(), -2)):
				invoice = make_purchase_invoice()
				payment = get_payment_entry(invoice.doctype, invoice.name, bank_account="_Test Cash - _TC")
				invoice.block_invoice(release_date=release_date)
			with self.subTest(release_date=release_date, operation="listing"):
				outstanding = get_outstanding_reference_documents(
					{
						"company": invoice.company,
						"party_type": "Supplier",
						"party": invoice.supplier,
						"party_account": invoice.credit_to,
						"vouchers": [frappe._dict(voucher_type=invoice.doctype, voucher_no=invoice.name)],
					}
				)
				self.assertEqual(bool(outstanding), not blocked)
			with self.subTest(release_date=release_date, operation="payment"):
				payment.posting_date = nowdate()
				if blocked:
					with self.assertRaisesRegex(frappe.ValidationError, "is on hold"):
						payment.insert()
				else:
					payment.submit()
					self.assertEqual(invoice.reload().outstanding_amount, 0)
					payment.cancel()
					self.assertEqual(invoice.reload().outstanding_amount, invoice.grand_total)
			invoice.unblock_invoice()
			invoice.cancel()

	def test_payment_entry_against_onhold_purchase_invoice(self):
		pi = make_purchase_invoice()

		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Bank USD - _TC")
		pe.reference_no = "1"
		pe.reference_date = "2016-01-01"

		# block invoice after creating payment entry
		# since `get_payment_entry` will not attach blocked invoice to payment
		pi.block_invoice()
		with self.assertRaises(frappe.ValidationError) as err:
			pe.save()

		self.assertIn("is on hold", str(err.exception).lower())

	def test_payment_entry_for_employee(self):
		employee = make_employee("test_payment_entry@salary.com", company="_Test Company")
		create_payment_entry(party_type="Employee", party=employee, save=True)

	def test_shareholder_payment_with_equity_account(self):
		shareholder = frappe.get_doc(
			doctype="Shareholder", title="_Test Shareholder Equity", company="_Test Company"
		).insert()
		account = create_account(
			account_name="_Test Shareholder Equity",
			account_type="Equity",
			parent_account=frappe.get_value(
				"Account", {"company": "_Test Company", "root_type": "Equity", "is_group": 1}, "name"
			),
			company="_Test Company",
		)
		for payment_type in ("Receive", "Pay"):
			with self.subTest(payment_type=payment_type):
				payment = create_payment_entry(
					payment_type=payment_type,
					party_type="Shareholder",
					party=shareholder.name,
					paid_from=account if payment_type == "Receive" else "_Test Cash - _TC",
					paid_to=account if payment_type == "Pay" else "_Test Cash - _TC",
					save=True,
					submit=True,
				)
				self.assertTrue(
					frappe.db.exists("GL Entry", {"voucher_no": payment.name, "account": account})
				)

	def test_duplicate_payment_entry_allocate_amount(self):
		si = create_sales_invoice()

		pe_draft = get_payment_entry("Sales Invoice", si.name)
		pe_draft.insert()

		pe = get_payment_entry("Sales Invoice", si.name)
		pe.submit()

		self.assertRaises(frappe.ValidationError, pe_draft.submit)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_payment_term_allocation_currency_rounding(self):
		template = frappe.new_doc("Payment Terms Template")
		template.template_name = "_Test Three Instalments"
		template.allocate_payment_based_on_payment_terms = 1
		for idx, portion in enumerate((33.33, 33.33, 33.34), 1):
			term = f"_Test Instalment {idx}"
			create_payment_term(term)
			template.append(
				"terms",
				{
					"payment_term": term,
					"invoice_portion": portion,
					"credit_days_based_on": "Day(s) after invoice date",
					"credit_days": idx,
				},
			)
		template.insert()

		for make_invoice in (create_sales_invoice, make_purchase_invoice):
			invoice = make_invoice(qty=1, rate=1000, currency="USD", conversion_rate=83.335, do_not_save=True)
			invoice.payment_terms_template = template.name
			invoice.submit()
			with self.subTest(doctype=invoice.doctype):
				self.assertEqual(invoice.party_account_currency, "INR")
				self.assertEqual(invoice.outstanding_amount, 83335)
				payment = get_payment_entry(invoice.doctype, invoice.name, bank_account="_Test Cash - _TC")
				payment.save()
				self.assertEqual(
					[row.allocated_amount for row in payment.references], [27775.56, 27775.56, 27783.88]
				)
				self.assertEqual(payment.total_allocated_amount, invoice.outstanding_amount)
				self.assertEqual(payment.unallocated_amount, 0)

				payment.references[-1].allocated_amount += 0.01
				payment.paid_amount = payment.received_amount = 83335.01
				with self.assertRaisesRegex(frappe.ValidationError, "Allocated Amount cannot be greater"):
					payment.save()
				payment.reload().submit()
				self.assertEqual(invoice.reload().outstanding_amount, 0)
				self.assertEqual([row.outstanding for row in invoice.payment_schedule], [0, 0, 0])
				payment.cancel()
				self.assertEqual(invoice.reload().outstanding_amount, 83335)
				self.assertEqual([row.outstanding for row in invoice.payment_schedule], [333.3, 333.3, 333.4])

				partial_payment = get_payment_entry(
					invoice.doctype, invoice.name, bank_account="_Test Cash - _TC"
				)
				partial_payment.set("references", partial_payment.references[:1])
				partial_payment.paid_amount = partial_payment.received_amount = 27775.56
				partial_payment.submit()
				self.assertEqual(invoice.reload().outstanding_amount, 55559.44)

				payment = get_payment_entry(invoice.doctype, invoice.name, bank_account="_Test Cash - _TC")
				payment.submit()
				self.assertEqual(len(payment.references), 2)
				self.assertEqual(payment.total_allocated_amount, 55559.44)
				self.assertEqual(payment.unallocated_amount, 0)
				self.assertEqual(invoice.reload().outstanding_amount, 0)
				self.assertEqual([row.outstanding for row in invoice.payment_schedule], [0, 0, 0])
				payment.cancel()
				partial_payment.cancel()
				self.assertEqual(invoice.reload().outstanding_amount, 83335)

	def test_total_allocation_across_reference_rows(self):
		invoice = create_sales_invoice(qty=1, rate=100)
		payment_request = make_payment_request(
			dt=invoice.doctype, dn=invoice.name, submit_doc=True, return_doc=True, mute_email=True
		)
		payment = get_payment_entry(invoice.doctype, invoice.name)
		self.assertEqual(payment.references[0].payment_request, payment_request.name)
		payment.append("references", frappe.copy_doc(payment.references[0]))
		payment.references[1].payment_request = None
		payment.paid_amount = payment.received_amount = 200

		with self.assertRaisesRegex(frappe.ValidationError, "Allocated Amount cannot be greater"):
			payment.submit()
		self.assertEqual(invoice.reload().outstanding_amount, 100)

		payment.references[0].allocated_amount = 40
		payment.references[1].allocated_amount = 60
		payment.paid_amount = payment.received_amount = 100
		payment.submit()
		self.assertEqual(invoice.reload().outstanding_amount, 0)
		payment.cancel()
		self.assertEqual(invoice.reload().outstanding_amount, 100)

		create_payment_terms_template()
		invoice = create_sales_invoice(qty=1, rate=118, do_not_save=True)
		invoice.payment_terms_template = "Test Receivable Template"
		invoice.submit()
		payment = get_payment_entry(invoice.doctype, invoice.name)
		payment.references[0].allocated_amount = 80
		payment.references[1].allocated_amount = -10
		payment.paid_amount = payment.received_amount = 70
		with self.assertRaisesRegex(frappe.ValidationError, "Allocated Amount cannot be greater"):
			payment.submit()
		self.assertEqual(invoice.reload().outstanding_amount, 118)
		self.assertEqual([row.paid_amount for row in invoice.payment_schedule], [0, 0])

		journal = make_journal_entry("_Test Cash - _TC", invoice.debit_to, 80, save=False)
		journal.accounts[1].update(
			{
				"party_type": "Customer",
				"party": invoice.customer,
				"reference_type": invoice.doctype,
				"reference_name": invoice.name,
			}
		)
		journal.submit()
		self.assertEqual(invoice.reload().outstanding_amount, 38)

		payment = get_payment_entry(invoice.doctype, invoice.name)
		self.assertEqual(len(payment.references), 2)
		payment.references[0].allocated_amount = 30
		payment.references[1].allocated_amount = 18
		payment.paid_amount = payment.received_amount = 48
		# the journal has already cleared 80 from the schedule, so the first term has only 20 left
		with self.assertRaisesRegex(frappe.ValidationError, "is greater than outstanding amount:20"):
			payment.submit()

		payment.references[0].allocated_amount = 20
		payment.paid_amount = payment.received_amount = 38
		payment.submit()
		self.assertEqual(invoice.reload().outstanding_amount, 0)
		payment.cancel()
		self.assertEqual(invoice.reload().outstanding_amount, 38)

	def test_duplicate_payment_entry_partial_allocate_amount(self):
		si = create_sales_invoice()

		pe_draft = get_payment_entry("Sales Invoice", si.name)
		pe_draft.insert()

		pe = get_payment_entry("Sales Invoice", si.name)
		pe.received_amount = si.total / 2
		pe.references[0].allocated_amount = si.total / 2
		pe.submit()

		self.assertRaises(frappe.ValidationError, pe_draft.submit)

	def test_details_update_on_reference_table(self):
		so = make_sales_order(
			customer="_Test Customer USD", currency="USD", qty=1, rate=100, do_not_submit=True
		)
		so.conversion_rate = 50
		so.submit()
		pe = get_payment_entry("Sales Order", so.name)
		pe.references.clear()
		pe.paid_from = "Debtors - _TC"
		pe.paid_from_account_currency = "INR"
		pe.source_exchange_rate = 50
		pe.save()

		ref_details = get_reference_details(
			so.doctype, so.name, pe.paid_from_account_currency, "Customer", so.customer
		)
		expected_response = {
			"account": get_party_account("Customer", so.customer, so.company),
			"account_type": None,  # only applies for Reverse Payment Entry
			"payment_type": None,  # only applies for Reverse Payment Entry
			"total_amount": 5000.0,
			"outstanding_amount": 5000.0,
			"exchange_rate": 1.0,
			"posting_date": getdate(so.transaction_date),
			"due_date": None,
			"bill_no": None,
		}
		self.assertDictEqual(ref_details, expected_response)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{
			"unlink_payment_on_cancellation_of_invoice": 1,
			"delete_linked_ledger_entries": 1,
			"allow_multi_currency_invoices_against_single_party_account": 1,
		},
	)
	def test_overallocation_validation_on_payment_terms(self):
		"""
		Validate Allocation on Payment Entry based on Payment Schedule. Upon overallocation, validation error must be thrown.

		"""
		customer = create_customer()
		create_payment_terms_template()

		# Validate allocation on base/company currency
		si1 = create_sales_invoice(do_not_save=1, qty=1, rate=200)
		si1.payment_terms_template = "Test Receivable Template"
		si1.save().submit()

		si1.reload()
		pe = get_payment_entry(si1.doctype, si1.name).save()
		# Allocated amount should be according to the payment schedule
		for idx, schedule in enumerate(si1.payment_schedule):
			with self.subTest(idx=idx):
				self.assertEqual(flt(schedule.payment_amount), flt(pe.references[idx].allocated_amount))
		pe.save()

		# Overallocation validation should trigger
		pe.paid_amount = 400
		pe.references[0].allocated_amount = 200
		pe.references[1].allocated_amount = 200
		self.assertRaises(frappe.ValidationError, pe.save)
		pe.delete()
		si1.cancel()
		si1.delete()

		# Validate allocation on foreign currency
		si2 = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=80,
			do_not_save=1,
		)
		si2.payment_terms_template = "Test Receivable Template"
		si2.save().submit()

		si2.reload()
		pe = get_payment_entry(si2.doctype, si2.name).save()
		# Allocated amount should be according to the payment schedule
		for idx, schedule in enumerate(si2.payment_schedule):
			with self.subTest(idx=idx):
				self.assertEqual(flt(schedule.payment_amount), flt(pe.references[idx].allocated_amount))
		pe.save()

		# Overallocation validation should trigger
		pe.paid_amount = 200
		pe.references[0].allocated_amount = 100
		pe.references[1].allocated_amount = 100
		self.assertRaises(frappe.ValidationError, pe.save)
		pe.delete()
		si2.cancel()
		si2.delete()

		# Validate allocation in base/company currency on a foreign currency document
		# when invoice is made is foreign currency, but posted to base/company currency debtors account
		si3 = create_sales_invoice(
			customer=customer,
			currency="USD",
			conversion_rate=80,
			do_not_save=1,
		)
		si3.payment_terms_template = "Test Receivable Template"
		si3.save().submit()

		si3.reload()
		pe = get_payment_entry(si3.doctype, si3.name).save()
		# Allocated amount should be equal to payment term outstanding
		self.assertEqual(len(pe.references), 2)
		for idx, ref in enumerate(pe.references):
			with self.subTest(idx=idx):
				self.assertEqual(ref.payment_term_outstanding, ref.allocated_amount)
		pe.save()

		# Overallocation validation should trigger
		pe.paid_amount = 16000
		pe.references[0].allocated_amount = 8000
		pe.references[1].allocated_amount = 8000
		self.assertRaises(frappe.ValidationError, pe.save)
		pe.delete()
		si3.cancel()
		si3.delete()

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{
			"unlink_payment_on_cancellation_of_invoice": 1,
			"delete_linked_ledger_entries": 1,
			"allow_multi_currency_invoices_against_single_party_account": 1,
		},
	)
	def test_overallocation_validation_shouldnt_misfire(self):
		"""
		Overallocation validation shouldn't fire for Template without "Allocate Payment based on Payment Terms" enabled

		"""
		create_customer()
		create_payment_terms_template()

		template = frappe.get_doc("Payment Terms Template", "Test Receivable Template")
		template.allocate_payment_based_on_payment_terms = 0
		template.save()

		# Validate allocation on base/company currency
		si = create_sales_invoice(do_not_save=1, qty=1, rate=200)
		si.payment_terms_template = "Test Receivable Template"
		si.save().submit()

		si.reload()
		pe = get_payment_entry(si.doctype, si.name).save()
		# There will no term based allocation
		self.assertEqual(len(pe.references), 1)
		self.assertEqual(pe.references[0].payment_term, None)
		self.assertEqual(flt(pe.references[0].allocated_amount), flt(si.grand_total))
		pe.save()

		# specify a term
		pe.references[0].payment_term = template.terms[0].payment_term
		# no validation error should be thrown
		pe.save()

		pe.paid_amount = si.grand_total + 1
		pe.references[0].allocated_amount = si.grand_total + 1
		self.assertRaises(frappe.ValidationError, pe.save)

		template = frappe.get_doc("Payment Terms Template", "Test Receivable Template")
		template.allocate_payment_based_on_payment_terms = 1
		template.save()

	def test_allocation_validation_for_sales_order(self):
		so = make_sales_order(do_not_save=True)
		so.items[0].rate = 99.55
		so.save().submit()
		self.assertGreater(so.rounded_total, 0.0)
		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Cash - _TC")
		pe.paid_from = "Debtors - _TC"
		pe.paid_amount = 45.55
		pe.references[0].allocated_amount = 45.55
		pe.save().submit()
		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Cash - _TC")
		pe.paid_from = "Debtors - _TC"
		# No validation error should be thrown here.
		pe.save().submit()

		so.reload()
		self.assertEqual(so.advance_paid, so.rounded_total)

	def test_outstanding_invoices_api(self):
		"""
		Test if `get_outstanding_reference_documents` fetches invoices in the right order.
		"""
		customer = create_customer("Max Mustermann", "INR")
		create_payment_terms_template()

		# SI has an earlier due date and SI2 has a later due date
		si = create_sales_invoice(qty=1, rate=100, customer=customer, posting_date=add_days(nowdate(), -4))
		si2 = create_sales_invoice(do_not_save=1, qty=1, rate=100, customer=customer)
		si2.payment_terms_template = "Test Receivable Template"
		si2.submit()

		args = {
			"posting_date": nowdate(),
			"company": "_Test Company",
			"party_type": "Customer",
			"payment_type": "Pay",
			"party": customer,
			"party_account": "Debtors - _TC",
		}
		args.update(
			{
				"get_outstanding_invoices": True,
				"from_posting_date": add_days(nowdate(), -4),
				"to_posting_date": add_days(nowdate(), 2),
			}
		)
		references = get_outstanding_reference_documents(args)

		self.assertEqual(len(references), 3)
		self.assertEqual(references[0].voucher_no, si.name)
		self.assertEqual(references[1].voucher_no, si2.name)
		self.assertEqual(references[2].voucher_no, si2.name)
		self.assertEqual(references[1].payment_term, "Basic Amount Receivable")
		self.assertEqual(references[2].payment_term, "Tax Receivable")

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_negative_outstanding_invoice_currency_multicurrency(self):
		"""
		A foreign-currency invoice whose party account is in company currency should report its
		negative outstanding amount in the account's currency, not the invoice's own currency.
		"""
		party_account_currency = frappe.db.get_value("Account", "Debtors - _TC", "account_currency")

		credit_note = create_sales_invoice(
			customer="_Test Customer",
			currency="USD",
			conversion_rate=50,
			qty=-1,
			is_return=1,
		)

		outstanding_amount = flt(frappe.db.get_value("Sales Invoice", credit_note.name, "outstanding_amount"))
		self.assertLess(outstanding_amount, 0)

		args = {
			"posting_date": nowdate(),
			"company": "_Test Company",
			"party_type": "Customer",
			"party": "_Test Customer",
			"party_account": "Debtors - _TC",
			"get_outstanding_invoices": True,
		}
		references = get_outstanding_reference_documents(args)

		reference = next(r for r in references if r.voucher_no == credit_note.name)
		self.assertEqual(reference.currency, party_account_currency)
		self.assertEqual(
			reference.invoice_amount, credit_note.base_rounded_total or credit_note.base_grand_total
		)

	def test_receive_payment_from_payable_party_type(self):
		"""
		Checks GL entries generated while receiving payments from a Payable Party Type.
		"""
		pe = create_payment_entry(
			party_type="Supplier",
			party="_Test Supplier",
			payment_type="Receive",
			paid_from="Creditors - _TC",
			paid_to="_Test Cash - _TC",
			save=True,
			submit=True,
		)
		self.voucher_no = pe.name
		self.expected_gle = [
			{"account": "Creditors - _TC", "debit": 0.0, "credit": 1000.0},
			{"account": "_Test Cash - _TC", "debit": 1000.0, "credit": 0.0},
		]
		self.check_gl_entries()

	def test_payment_against_partial_return_invoice(self):
		"""
		Checks GL entries generated for partial return invoice payments.
		"""
		si = create_sales_invoice(qty=10, rate=10, customer="_Test Customer")
		credit_note = create_sales_invoice(
			qty=-4, rate=10, customer="_Test Customer", is_return=1, return_against=si.name
		)
		pe = create_payment_entry(
			party_type="Customer",
			party="_Test Customer",
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
		)
		pe.set(
			"references",
			[
				{
					"reference_doctype": "Sales Invoice",
					"reference_name": si.name,
					"due_date": si.get("due_date"),
					"total_amount": si.grand_total,
					"outstanding_amount": si.outstanding_amount,
					"allocated_amount": si.outstanding_amount,
				},
				{
					"reference_doctype": "Sales Invoice",
					"reference_name": credit_note.name,
					"due_date": credit_note.get("due_date"),
					"total_amount": credit_note.grand_total,
					"outstanding_amount": credit_note.outstanding_amount,
					"allocated_amount": credit_note.outstanding_amount,
				},
			],
		)
		pe.save()
		pe.submit()
		self.assertEqual(pe.total_allocated_amount, 60)
		self.assertEqual(pe.unallocated_amount, 940)
		self.voucher_no = pe.name
		self.expected_gle = [
			{"account": "Debtors - _TC", "debit": 40.0, "credit": 0.0},
			{"account": "Debtors - _TC", "debit": 0.0, "credit": 940.0},
			{"account": "Debtors - _TC", "debit": 0.0, "credit": 100.0},
			{"account": "_Test Cash - _TC", "debit": 1000.0, "credit": 0.0},
		]
		self.check_gl_entries()

	def test_ledger_entries_for_advance_as_liability(self):
		company = "_Test Company"

		advance_account = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Advances Received",
			company=company,
			account_type="Advance Received",
		)

		frappe.db.set_value(
			"Company",
			company,
			{
				"book_advance_received_in_separate_party_account": 1,
				"book_advance_paid_in_separate_party_account": 1,
			},
		)
		set_default_account(company, ADVANCE_RECEIVED, advance_account)
		# Advance Payment
		pe = create_payment_entry(
			party_type="Customer",
			party="_Test Customer",
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
		)
		pe.save()  # use save() to trigger set_liability_account()
		pe.submit()

		# Normal Invoice
		si = create_sales_invoice(qty=10, rate=100, customer="_Test Customer")

		pre_reconciliation_gle = [
			{"account": advance_account, "debit": 0.0, "credit": 1000.0},
			{"account": "_Test Cash - _TC", "debit": 1000.0, "credit": 0.0},
		]
		pre_reconciliation_ple = [
			{
				"account": advance_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": -1000.0,
			}
		]

		self.voucher_no = pe.name
		self.expected_gle = pre_reconciliation_gle
		self.expected_ple = pre_reconciliation_ple
		self.check_gl_entries()
		self.check_pl_entries()

		# Partially reconcile advance against invoice
		pr = frappe.get_doc("Payment Reconciliation")
		pr.company = company
		pr.party_type = "Customer"
		pr.party = "_Test Customer"
		pr.receivable_payable_account = si.debit_to
		pr.default_advance_account = advance_account
		pr.payment_name = pe.name
		pr.invoice_name = si.name
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)

		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.allocation[0].allocated_amount = 400
		pr.reconcile()

		# assert General and Payment Ledger entries post partial reconciliation
		self.expected_gle = [
			{"account": si.debit_to, "debit": 0.0, "credit": 400.0},
			{"account": advance_account, "debit": 400.0, "credit": 0.0},
			{"account": advance_account, "debit": 0.0, "credit": 1000.0},
			{"account": "_Test Cash - _TC", "debit": 1000.0, "credit": 0.0},
		]
		self.expected_ple = [
			{
				"account": advance_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": -1000.0,
			},
			{
				"account": si.debit_to,
				"voucher_no": pe.name,
				"against_voucher_no": si.name,
				"amount": -400.0,
			},
			{
				"account": advance_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": 400.0,
			},
		]
		self.check_gl_entries()
		self.check_pl_entries()

		# Unreconcile
		(
			frappe.get_doc(
				{
					"doctype": "Unreconcile Payment",
					"company": company,
					"voucher_type": pe.doctype,
					"voucher_no": pe.name,
					"allocations": [{"reference_doctype": si.doctype, "reference_name": si.name}],
				}
			)
			.save()
			.submit()
		)

		self.voucher_no = pe.name
		self.expected_gle = pre_reconciliation_gle
		self.expected_ple = pre_reconciliation_ple
		self.check_gl_entries()
		self.check_pl_entries()

	def test_advance_as_liability_against_order(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as _make_purchase_invoice,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		company = "_Test Company"

		advance_account = create_account(
			parent_account="Current Assets - _TC",
			account_name="Advances Paid",
			company=company,
			account_type="Advance Paid",
		)

		frappe.db.set_value(
			"Company",
			company,
			{
				"book_advance_received_in_separate_party_account": 1,
				"book_advance_paid_in_separate_party_account": 1,
			},
		)
		set_default_account(company, ADVANCE_PAID, advance_account)

		po = create_purchase_order(supplier="_Test Supplier")
		pe = get_payment_entry("Purchase Order", po.name, bank_account="Cash - _TC")
		pe.save().submit()

		pre_reconciliation_gle = [
			{"account": "Cash - _TC", "debit": 0.0, "credit": 5000.0},
			{"account": advance_account, "debit": 5000.0, "credit": 0.0},
		]

		self.voucher_no = pe.name
		self.expected_gle = pre_reconciliation_gle
		self.check_gl_entries()

		# Make Purchase Invoice against the order
		pi = _make_purchase_invoice(po.name)
		pi.append(
			"advances",
			{
				"reference_type": pe.doctype,
				"reference_name": pe.name,
				"reference_row": pe.references[0].name,
				"advance_amount": 5000,
				"allocated_amount": 5000,
			},
		)
		pi.save().submit()

		# # assert General and Payment Ledger entries post partial reconciliation
		self.expected_gle = [
			{"account": pi.credit_to, "debit": 5000.0, "credit": 0.0},
			{"account": "Cash - _TC", "debit": 0.0, "credit": 5000.0},
			{"account": advance_account, "debit": 5000.0, "credit": 0.0},
			{"account": advance_account, "debit": 0.0, "credit": 5000.0},
		]

		self.voucher_no = pe.name
		self.check_gl_entries()

	def test_payment_entry_merges_gl_entries_with_same_account_head(self):
		"""
		Test that Payment Entry merges GL entries with same account head
		when 'Merge Similar Account Heads' setting is enabled.
		"""
		frappe.db.set_single_value("Accounts Settings", "merge_similar_account_heads", 1)

		pe = create_payment_entry(
			party_type="Supplier",
			party="_Test Supplier",
			paid_from="_Test Bank - _TC",
			paid_to="Creditors - _TC",
		)

		pe.append(
			"deductions",
			{
				"account": "Write Off - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"amount": 50,
			},
		)

		pe.append(
			"deductions",
			{
				"account": "Write Off - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"amount": 30,
			},
		)

		pe.save()
		pe.submit()

		gl_entries = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pe.name, "account": "Write Off - _TC", "is_cancelled": 0},
			fields=["debit", "credit"],
		)

		self.assertEqual(len(gl_entries), 1)
		self.assertEqual(gl_entries[0].debit, 80)

	def test_payment_entry_does_not_merge_gl_entries_when_setting_disabled(self):
		"""
		Test that Payment Entry does NOT merge GL entries
		when 'Merge Similar Account Heads' is disabled.
		"""

		frappe.db.set_single_value("Accounts Settings", "merge_similar_account_heads", 0)

		pe = create_payment_entry(
			party_type="Supplier",
			party="_Test Supplier",
			paid_from="_Test Bank - _TC",
			paid_to="Creditors - _TC",
		)

		pe.append(
			"deductions",
			{
				"account": "Write Off - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"amount": 50,
			},
		)

		pe.append(
			"deductions",
			{
				"account": "Write Off - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"amount": 30,
			},
		)

		pe.save()
		pe.submit()

		gl_entries = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pe.name, "account": "Write Off - _TC", "is_cancelled": 0},
			fields=["debit", "credit"],
		)

		self.assertEqual(len(gl_entries), 2)

		frappe.db.set_single_value("Accounts Settings", "merge_similar_account_heads", 1)

	def check_pl_entries(self):
		ple = frappe.qb.DocType("Payment Ledger Entry")
		pl_entries = (
			frappe.qb.from_(ple)
			.select(ple.account, ple.voucher_no, ple.against_voucher_no, ple.amount)
			.where((ple.voucher_no == self.voucher_no) & (ple.delinked == 0))
			.orderby(ple.creation)
		).run(as_dict=True)
		for row in range(len(self.expected_ple)):
			for field in ["account", "voucher_no", "against_voucher_no", "amount"]:
				self.assertEqual(self.expected_ple[row][field], pl_entries[row][field])

	def check_gl_entries(self):
		gle = frappe.qb.DocType("GL Entry")
		gl_entries = (
			frappe.qb.from_(gle)
			.select(
				gle.account,
				gle.debit,
				gle.credit,
			)
			.where((gle.voucher_no == self.voucher_no) & (gle.is_cancelled == 0))
			.orderby(gle.account, gle.debit, gle.credit, order=frappe.qb.desc)
		).run(as_dict=True)
		# MariaDB and Postgres collate `account` differently, so the DB ordering isn't portable;
		# sort both sides identically before the positional comparison.
		fields = ["account", "debit", "credit"]

		def _key(row):
			return tuple(str(row[f]) for f in fields)

		gl_entries = sorted(gl_entries, key=_key)
		expected_gle = sorted(self.expected_gle, key=_key)
		for row in range(len(expected_gle)):
			for field in fields:
				self.assertEqual(expected_gle[row][field], gl_entries[row][field])

	def test_reverse_payment_reconciliation(self):
		customer = create_customer(frappe.generate_hash(length=10), "INR")
		pe = create_payment_entry(
			party_type="Customer",
			party=customer,
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
		)
		pe.submit()

		reverse_pe = create_payment_entry(
			party_type="Customer",
			party=customer,
			payment_type="Pay",
			paid_from="_Test Cash - _TC",
			paid_to="Debtors - _TC",
		)
		reverse_pe.submit()

		pr = frappe.get_doc("Payment Reconciliation")
		pr.company = "_Test Company"
		pr.party_type = "Customer"
		pr.party = customer
		pr.receivable_payable_account = "Debtors - _TC"
		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)

		self.assertEqual(reverse_pe.name, pr.invoices[0].invoice_number)
		self.assertEqual(pe.name, pr.payments[0].reference_name)

		invoices = [x.as_dict() for x in pr.invoices]
		payments = [pr.payments[0].as_dict()]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()
		self.assertEqual(len(pr.invoices), 0)
		self.assertEqual(len(pr.payments), 0)

	def test_advance_reverse_payment_reconciliation(self):
		company = "_Test Company"
		customer = create_customer(frappe.generate_hash(length=10), "INR")
		advance_account = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Advances Received",
			company=company,
			account_type="Advance Received",
		)

		frappe.db.set_value(
			"Company",
			company,
			{
				"book_advance_received_in_separate_party_account": 1,
				"book_advance_paid_in_separate_party_account": 1,
			},
		)
		set_default_account(company, ADVANCE_RECEIVED, advance_account)
		# Reverse Payment(essentially an Invoice)
		reverse_pe = create_payment_entry(
			party_type="Customer",
			party=customer,
			payment_type="Pay",
			paid_from="_Test Cash - _TC",
			paid_to=advance_account,
		)
		reverse_pe.save()  # use save() to trigger set_liability_account()
		reverse_pe.submit()

		# Advance Payment
		pe = create_payment_entry(
			party_type="Customer",
			party=customer,
			payment_type="Receive",
			paid_from=advance_account,
			paid_to="_Test Cash - _TC",
		)
		pe.save()  # use save() to trigger set_liability_account()
		pe.submit()

		# Partially reconcile advance against invoice
		pr = frappe.get_doc("Payment Reconciliation")
		pr.company = company
		pr.party_type = "Customer"
		pr.party = customer
		pr.receivable_payable_account = "Debtors - _TC"
		pr.default_advance_account = advance_account
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)

		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.allocation[0].allocated_amount = 400
		pr.reconcile()

		# assert General and Payment Ledger entries post partial reconciliation
		self.expected_gle = [
			{"account": advance_account, "debit": 400.0, "credit": 0.0},
			{"account": advance_account, "debit": 0.0, "credit": 1000.0},
			{"account": advance_account, "debit": 0.0, "credit": 400.0},
			{"account": "_Test Cash - _TC", "debit": 1000.0, "credit": 0.0},
		]
		self.expected_ple = [
			{
				"account": advance_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": -1000.0,
			},
			{
				"account": advance_account,
				"voucher_no": pe.name,
				"against_voucher_no": reverse_pe.name,
				"amount": -400.0,
			},
			{
				"account": advance_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": 400.0,
			},
		]
		self.voucher_no = pe.name
		self.check_gl_entries()
		self.check_pl_entries()

		# Unreconcile
		(
			frappe.get_doc(
				{
					"doctype": "Unreconcile Payment",
					"company": company,
					"voucher_type": pe.doctype,
					"voucher_no": pe.name,
					"allocations": [
						{"reference_doctype": reverse_pe.doctype, "reference_name": reverse_pe.name}
					],
				}
			)
			.save()
			.submit()
		)

		# assert General and Payment Ledger entries post unreconciliation
		self.expected_gle = [
			{"account": advance_account, "debit": 0.0, "credit": 1000.0},
			{"account": "_Test Cash - _TC", "debit": 1000.0, "credit": 0.0},
		]
		self.expected_ple = [
			{
				"account": advance_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": -1000.0,
			},
		]
		self.voucher_no = pe.name
		self.check_gl_entries()
		self.check_pl_entries()

	def test_opening_flag_for_advance_as_liability(self):
		company = "_Test Company"

		advance_account = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Advances Received",
			company=company,
			account_type="Advance Received",
		)

		# Enable Advance in separate party account
		frappe.db.set_value(
			"Company",
			company,
			{
				"book_advance_received_in_separate_party_account": 1,
				"book_advance_paid_in_separate_party_account": 1,
			},
		)
		set_default_account(company, ADVANCE_RECEIVED, advance_account)
		# Advance Payment
		adv = create_payment_entry(
			party_type="Customer",
			party="_Test Customer",
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
		)
		adv.is_opening = "Yes"
		adv.save()  # use save() to trigger set_liability_account()
		adv.submit()

		gl_with_opening_set = frappe.db.get_all(
			"GL Entry", filters={"voucher_no": adv.name, "is_opening": "Yes"}
		)
		# 'Is Opening' can be 'Yes' for Advances in separate party account
		self.assertNotEqual(gl_with_opening_set, [])

		# Disable Advance in separate party account
		frappe.db.set_value(
			"Company",
			company,
			{
				"book_advance_received_in_separate_party_account": 0,
				"book_advance_paid_in_separate_party_account": 0,
			},
		)
		set_default_account(company, ADVANCE_RECEIVED, None)
		payment = create_payment_entry(
			party_type="Customer",
			party="_Test Customer",
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
		)
		payment.is_opening = "Yes"
		payment.save()
		payment.submit()
		gl_with_opening_set = frappe.db.get_all(
			"GL Entry", filters={"voucher_no": payment.name, "is_opening": "Yes"}
		)
		# 'Is Opening' should always be 'No' for normal advance payments
		self.assertEqual(gl_with_opening_set, [])

	def test_advance_received_in_separate_account_only(self):
		advance_received = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Customer Advances",
			company="_Test Company",
			account_type="Advance Received",
		)
		frappe.db.set_value(
			"Company",
			"_Test Company",
			{
				"book_advance_received_in_separate_party_account": 1,
				"book_advance_paid_in_separate_party_account": 0,
				"default_advance_received_account": advance_received,
				"default_advance_paid_account": None,
			},
		)

		receipt = create_payment_entry(
			party_type="Customer",
			party="_Test Customer",
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
			save=True,
		)
		self.assertEqual(receipt.paid_from, advance_received)
		self.assertTrue(receipt.book_advance_payments_in_separate_party_account)

		# No paid account is set, so this would throw if the received flag leaked to suppliers.
		payment = create_payment_entry(save=True)
		self.assertEqual(payment.paid_to, "Creditors - _TC")
		self.assertFalse(payment.book_advance_payments_in_separate_party_account)

		# Submitted on insert, so set_liability_account() only sets the flag.
		direct_receipt = create_payment_entry(
			party_type="Customer",
			party="_Test Customer",
			payment_type="Receive",
			paid_from=advance_received,
			paid_to="_Test Cash - _TC",
		)
		direct_receipt.submit()
		self.assertTrue(direct_receipt.book_advance_payments_in_separate_party_account)

		direct_payment = create_payment_entry()
		direct_payment.submit()
		self.assertFalse(direct_payment.book_advance_payments_in_separate_party_account)

	def test_advance_paid_in_separate_account_only(self):
		advance_paid = create_account(
			parent_account="Current Assets - _TC",
			account_name="Supplier Advances",
			company="_Test Company",
			account_type="Advance Paid",
		)
		frappe.db.set_value(
			"Company",
			"_Test Company",
			{
				"book_advance_received_in_separate_party_account": 0,
				"book_advance_paid_in_separate_party_account": 1,
				"default_advance_received_account": None,
				"default_advance_paid_account": advance_paid,
			},
		)

		payment = create_payment_entry(save=True)
		self.assertEqual(payment.paid_to, advance_paid)
		self.assertTrue(payment.book_advance_payments_in_separate_party_account)

		receipt = create_payment_entry(
			party_type="Customer",
			party="_Test Customer",
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
			save=True,
		)
		self.assertEqual(receipt.paid_from, "Debtors - _TC")
		self.assertFalse(receipt.book_advance_payments_in_separate_party_account)

	def test_separate_account_advance_found_after_advance_account_removed(self):
		self.check_advance_found_after_advance_account_changes(replacement=None)

	def test_separate_account_advance_found_after_advance_account_changed(self):
		replacement = create_account(
			parent_account="Current Assets - _TC",
			account_name="Newer Supplier Advances",
			company="_Test Company",
			account_type="Advance Paid",
		)
		self.check_advance_found_after_advance_account_changes(replacement=replacement)

	def check_advance_found_after_advance_account_changes(self, replacement: str | None):
		advance_paid = create_account(
			parent_account="Current Assets - _TC",
			account_name="Supplier Advances",
			company="_Test Company",
			account_type="Advance Paid",
		)
		frappe.db.set_value(
			"Company",
			"_Test Company",
			{"book_advance_paid_in_separate_party_account": 1, "default_advance_paid_account": advance_paid},
		)
		advance = create_payment_entry(save=True, submit=True)
		self.assertEqual(advance.paid_to, advance_paid)

		company = frappe.get_doc("Company", "_Test Company")
		company.default_advance_paid_account = replacement
		company.save()
		self.assertEqual(
			get_party_account("Supplier", "_Test Supplier", "_Test Company", include_advance=True),
			["Creditors - _TC", replacement] if replacement else ["Creditors - _TC"],
		)

		pi = make_purchase_invoice(do_not_save=True)
		advances = [d.reference_name for d in pi.get_advance_entries()]
		self.assertIn(advance.name, advances)

		pi.save().submit()
		pr = frappe.get_doc(
			{
				"doctype": "Payment Reconciliation",
				"company": "_Test Company",
				"party_type": "Supplier",
				"party": "_Test Supplier",
				"receivable_payable_account": "Creditors - _TC",
				# As the form fills it in: the Company's current advance account.
				"default_advance_account": replacement,
			}
		)
		pr.get_unreconciled_entries()
		payments = [p.as_dict() for p in pr.payments if p.reference_name == advance.name]
		invoices = [i.as_dict() for i in pr.invoices if i.invoice_number == pi.name]
		self.assertTrue(payments)
		self.assertTrue(invoices)
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		allocated = min(advance.unallocated_amount, pi.outstanding_amount)
		pi.reload()
		advance.reload()
		self.assertEqual(pi.outstanding_amount, flt(pi.grand_total - allocated))
		self.assertEqual(advance.unallocated_amount, flt(advance.paid_amount - allocated))

		self.assertIn(
			advance_paid, get_party_accounts_with_advances("Supplier", "_Test Supplier", "_Test Company")
		)

	def test_earlier_advance_accounts_need_read_permission(self):
		advance_paid = create_account(
			parent_account="Current Assets - _TC",
			account_name="Restricted Supplier Advances",
			company="_Test Company",
			account_type="Advance Paid",
		)
		frappe.db.set_value(
			"Company",
			"_Test Company",
			{"book_advance_paid_in_separate_party_account": 1, "default_advance_paid_account": advance_paid},
		)
		create_payment_entry(save=True, submit=True)
		company = frappe.get_doc("Company", "_Test Company")
		company.default_advance_paid_account = None
		company.save()

		user = "test_advance_account_permission@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": user,
					"first_name": "Advance",
					"roles": [{"role": "Accounts User"}],
				}
			).insert()
		frappe.permissions.add_user_permission("Account", "Creditors - _TC", user)
		pr = frappe.get_doc(
			{
				"doctype": "Payment Reconciliation",
				"company": "_Test Company",
				"party_type": "Supplier",
				"party": "_Test Supplier",
				"receivable_payable_account": "Creditors - _TC",
			}
		)

		frappe.set_user(user)
		try:
			with self.assertRaises(frappe.PermissionError):
				get_party_accounts_with_advances("Supplier", "_Test Supplier", "_Test Company")
			with self.assertRaises(frappe.PermissionError):
				pr.get_unreconciled_entries()
			pr.default_advance_account = advance_paid
			with self.assertRaises(frappe.PermissionError):
				pr.get_unreconciled_entries()
		finally:
			frappe.set_user("Administrator")

	def test_both_sides_on_book_each_advance_in_its_own_account(self):
		advance_received = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Both Sides Advance Received",
			company="_Test Company",
			account_type="Advance Received",
		)
		company = frappe.get_doc("Company", "_Test Company")
		company.update(
			{
				"book_advance_received_in_separate_party_account": 1,
				"book_advance_paid_in_separate_party_account": 1,
				"default_advance_received_account": advance_received,
				"default_advance_paid_account": None,
			}
		)
		company.save()

		received = create_payment_entry(
			payment_type="Receive",
			party_type="Customer",
			party="_Test Customer",
			paid_from="Debtors - _TC",
			paid_to="_Test Bank - _TC",
			save=True,
		)
		self.assertEqual(received.paid_from, advance_received)
		self.assertTrue(received.book_advance_payments_in_separate_party_account)

		# Paid side is on with no advance account anywhere: refuse rather than book it as a normal payment.
		with self.assertRaisesRegex(frappe.ValidationError, "Default Advance Paid Account"):
			create_payment_entry(save=True)

		advance_paid = create_account(
			parent_account="Current Assets - _TC",
			account_name="Both Sides Advance Paid",
			company="_Test Company",
			account_type="Advance Paid",
		)
		company.default_advance_paid_account = advance_paid
		company.save()
		paid = create_payment_entry(save=True)
		self.assertEqual(paid.paid_to, advance_paid)
		self.assertTrue(paid.book_advance_payments_in_separate_party_account)

		# Each account is checked against its own side.
		company.default_advance_paid_account = advance_received
		with self.assertRaisesRegex(frappe.ValidationError, "invalid"):
			company.save()

	def test_party_details_give_the_form_the_flag_of_its_side(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_party_details

		frappe.db.set_value(
			"Company",
			"_Test Company",
			{
				"book_advance_received_in_separate_party_account": 1,
				"book_advance_paid_in_separate_party_account": 0,
			},
		)
		flag = "book_advance_payments_in_separate_party_account"
		for party_type, party, expected in (
			("Customer", "_Test Customer", True),
			("Supplier", "_Test Supplier", False),
			("Employee", make_employee("party_details_flag@example.com", company="_Test Company"), False),
		):
			details = get_party_details("_Test Company", party_type, party, nowdate())
			self.assertEqual(details[flag], expected, party_type)

	def test_draft_leaves_advance_account_when_its_side_is_turned_off(self):
		advance_received = self.set_advance_received_account("Draft Advance Received")
		draft = self.create_customer_receipt(save=True)
		self.assertEqual(draft.paid_from, advance_received)

		frappe.db.set_value("Company", "_Test Company", "book_advance_received_in_separate_party_account", 0)
		draft.save()
		self.assertFalse(draft.book_advance_payments_in_separate_party_account)
		self.assertEqual(draft.paid_from, "Debtors - _TC")

	def test_invoice_payment_submitted_on_insert_is_a_normal_payment(self):
		self.set_advance_received_account("Insert Advance Received")
		si = create_sales_invoice()
		payment = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")
		payment.reference_no = "Test001"
		payment.reference_date = nowdate()
		payment.submit()
		self.assertFalse(payment.book_advance_payments_in_separate_party_account)
		self.assertEqual(payment.paid_from, "Debtors - _TC")
		si.reload()
		self.assertEqual(si.outstanding_amount, 0)

	def test_flag_and_party_account_must_agree_on_submit(self):
		advance_received = self.set_advance_received_account("Mismatch Advance Received")
		advance = self.create_customer_receipt(save=True)
		advance.paid_from = "Debtors - _TC"
		with self.assertRaisesRegex(frappe.ValidationError, "regular account"):
			advance.submit()

		frappe.db.set_value("Company", "_Test Company", "book_advance_received_in_separate_party_account", 0)
		normal = self.create_customer_receipt(save=True)
		self.assertEqual(normal.paid_from, "Debtors - _TC")
		normal.paid_from = advance_received
		with self.assertRaisesRegex(frappe.ValidationError, "is an advance account"):
			normal.submit()

	def test_payment_can_be_booked_as_normal_while_its_side_is_on(self):
		self.set_advance_received_account("Choice Advance Received")
		receipt = self.create_customer_receipt()
		receipt.override_advance_account_booking = 1
		receipt.book_advance_payments_in_separate_party_account = 0
		receipt.save().submit()
		self.assertFalse(receipt.book_advance_payments_in_separate_party_account)
		self.assertEqual(receipt.paid_from, "Debtors - _TC")
		self.assertTrue(
			frappe.db.exists(
				"GL Entry", {"voucher_no": receipt.name, "account": "Debtors - _TC", "is_cancelled": 0}
			)
		)

	def test_supplier_payment_can_be_booked_as_normal_while_its_side_is_on(self):
		advance_paid = create_account(
			parent_account="Current Assets - _TC",
			account_name="Choice Advance Paid",
			company="_Test Company",
			account_type="Advance Paid",
		)
		frappe.db.set_value(
			"Company",
			"_Test Company",
			{"book_advance_paid_in_separate_party_account": 1, "default_advance_paid_account": advance_paid},
		)
		default = create_payment_entry(
			party_type="Supplier",
			party="_Test Supplier",
			payment_type="Pay",
			paid_from="_Test Cash - _TC",
			paid_to="Creditors - _TC",
			save=True,
		)
		self.assertTrue(default.book_advance_payments_in_separate_party_account)
		self.assertEqual(default.paid_to, advance_paid)

		payment = create_payment_entry(
			party_type="Supplier",
			party="_Test Supplier",
			payment_type="Pay",
			paid_from="_Test Cash - _TC",
			paid_to=advance_paid,
		)
		payment.override_advance_account_booking = 1
		payment.book_advance_payments_in_separate_party_account = 0
		payment.save().submit()
		self.assertFalse(payment.book_advance_payments_in_separate_party_account)
		self.assertEqual(payment.paid_to, "Creditors - _TC")

	def test_payment_can_be_booked_separately_while_its_side_is_off(self):
		advance_received = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Customer Own Advances",
			company="_Test Company",
			account_type="Advance Received",
		)
		customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": "_Test Advance Choice Customer",
				"customer_group": "_Test Customer Group",
				"territory": "_Test Territory",
				"accounts": [{"company": "_Test Company", "advance_account": advance_received}],
			}
		).insert()
		frappe.db.set_value("Company", "_Test Company", "book_advance_received_in_separate_party_account", 0)

		receipt = create_payment_entry(
			party_type="Customer",
			party=customer.name,
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
		)
		receipt.override_advance_account_booking = 1
		receipt.book_advance_payments_in_separate_party_account = 1
		receipt.save().submit()
		self.assertTrue(receipt.book_advance_payments_in_separate_party_account)
		self.assertEqual(receipt.paid_from, advance_received)

	def test_side_off_payment_can_use_the_company_advance_account(self):
		advance_received = self.set_advance_received_account("Kept Advance Received")
		company = frappe.get_doc("Company", "_Test Company")
		company.book_advance_received_in_separate_party_account = 0
		company.save()
		self.assertEqual(company.default_advance_received_account, advance_received)

		receipt = self.create_customer_receipt()
		receipt.override_advance_account_booking = 1
		receipt.book_advance_payments_in_separate_party_account = 1
		receipt.save().submit()
		self.assertTrue(receipt.book_advance_payments_in_separate_party_account)
		self.assertEqual(receipt.paid_from, advance_received)

	def test_api_payment_follows_the_company_setting_while_its_side_is_off(self):
		frappe.db.set_value("Company", "_Test Company", "book_advance_received_in_separate_party_account", 0)
		receipt = self.create_customer_receipt()
		receipt.book_advance_payments_in_separate_party_account = 1
		receipt.save()
		self.assertFalse(receipt.book_advance_payments_in_separate_party_account)
		self.assertEqual(receipt.paid_from, "Debtors - _TC")

	def test_choosing_the_separate_account_needs_an_advance_account(self):
		frappe.db.set_value(
			"Company",
			"_Test Company",
			{"book_advance_received_in_separate_party_account": 0, "default_advance_received_account": None},
		)
		receipt = self.create_customer_receipt()
		receipt.override_advance_account_booking = 1
		receipt.book_advance_payments_in_separate_party_account = 1
		with self.assertRaisesRegex(frappe.ValidationError, "Please set default"):
			receipt.save()

	def test_invoice_payment_cannot_be_chosen_as_an_advance(self):
		self.set_advance_received_account("Invoice Choice Advance Received")
		si = create_sales_invoice()
		payment = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Cash - _TC")
		payment.reference_no = "Test001"
		payment.reference_date = nowdate()
		payment.override_advance_account_booking = 1
		payment.book_advance_payments_in_separate_party_account = 1
		with self.assertRaisesRegex(frappe.ValidationError, "booked in the party account"):
			payment.save()

	def test_advance_account_posts_payment_ledger_on_its_side(self):
		advance_received = self.set_advance_received_account("Ledger Side Advance Received")
		receipt = self.create_customer_receipt(save=True, submit=True)
		self.assertEqual(receipt.paid_from, advance_received)
		self.assertEqual(
			frappe.db.get_value(
				"Payment Ledger Entry",
				{"voucher_no": receipt.name, "delinked": 0},
				["account", "account_type"],
			),
			(advance_received, "Receivable"),
		)

	def test_party_advance_account_must_have_the_advance_type(self):
		customer = frappe.get_doc("Customer", "_Test Customer")
		customer.append("accounts", {"company": "_Test Company", "advance_account": "Debtors - _TC"})
		with self.assertRaisesRegex(frappe.ValidationError, "must be of type Advance Received"):
			customer.save()

	def test_company_advance_account_must_have_the_advance_type(self):
		receivable_liability = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Untyped Advance Received",
			company="_Test Company",
			account_type="Receivable",
		)
		company = frappe.get_doc("Company", "_Test Company")
		company.default_advance_received_account = receivable_liability
		with self.assertRaises(frappe.ValidationError):
			company.save()

	def test_order_payment_opens_with_the_company_setting(self):
		advance_account = self.set_advance_received_account("Order Advance Received")
		so = make_sales_order()
		payment = get_payment_entry("Sales Order", so.name, bank_account="_Test Cash - _TC")
		self.assertTrue(payment.book_advance_payments_in_separate_party_account)
		self.assertEqual(payment.paid_from, advance_account)

	def test_choice_applies_to_customers_and_suppliers_only(self):
		employee = make_employee("advance_choice@example.com", company="_Test Company")
		payment = create_payment_entry(party_type="Employee", party=employee, paid_to="Creditors - _TC")
		payment.override_advance_account_booking = 1
		payment.book_advance_payments_in_separate_party_account = 1
		payment.validate()
		self.assertFalse(payment.override_advance_account_booking)
		self.assertFalse(payment.book_advance_payments_in_separate_party_account)

	def test_amended_advance_keeps_its_advance_booking(self):
		advance_received = self.set_advance_received_account("Amended Advance Received")
		customer = create_customer(frappe.generate_hash(length=10), "INR")
		receipt = create_payment_entry(
			party_type="Customer",
			party=customer,
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
			paid_amount=300,
		)
		receipt.save().submit()
		invoice = create_sales_invoice(customer=customer, qty=1, rate=300)

		pr = frappe.get_doc("Payment Reconciliation")
		pr.update(
			{
				"company": "_Test Company",
				"party_type": "Customer",
				"party": customer,
				"receivable_payable_account": "Debtors - _TC",
				"default_advance_account": advance_received,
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
		receipt.reload()
		self.assertTrue(receipt.references)

		# The side is off by now; an amendment still books what the cancelled payment booked.
		frappe.db.set_value("Company", "_Test Company", "book_advance_received_in_separate_party_account", 0)
		receipt.cancel()
		amended = frappe.copy_doc(receipt)
		amended.amended_from = receipt.name
		amended.docstatus = 0
		amended.insert().submit()

		self.assertTrue(amended.book_advance_payments_in_separate_party_account)
		self.assertEqual(amended.paid_from, advance_received)
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 0)
		gl = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": amended.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		)
		self.assertEqual(
			sorted((r.account, r.debit, r.credit) for r in gl),
			sorted(
				[
					("Debtors - _TC", 0.0, 300.0),
					("_Test Cash - _TC", 300.0, 0.0),
					(advance_received, 0.0, 300.0),
					(advance_received, 300.0, 0.0),
				]
			),
		)

	def test_amended_advance_keeps_its_booking_after_the_advance_account_is_cleared(self):
		advance_received = self.set_advance_received_account("Cleared Advance Received")
		customer = create_customer(frappe.generate_hash(length=10), "INR")
		receipt = create_payment_entry(
			party_type="Customer",
			party=customer,
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
			paid_amount=250,
		)
		receipt.save().submit()
		invoice = create_sales_invoice(customer=customer, qty=1, rate=250)

		pr = frappe.get_doc("Payment Reconciliation")
		pr.update(
			{
				"company": "_Test Company",
				"party_type": "Customer",
				"party": customer,
				"receivable_payable_account": "Debtors - _TC",
				"default_advance_account": advance_received,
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

		# The invoice row is checked against the regular account, not the Company's current advance account.
		company = frappe.get_doc("Company", "_Test Company")
		company.book_advance_received_in_separate_party_account = 0
		company.default_advance_received_account = None
		company.save()
		receipt.reload()
		receipt.cancel()
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 250)

		amended = frappe.copy_doc(receipt)
		amended.amended_from = receipt.name
		amended.docstatus = 0
		amended.insert().submit()

		self.assertTrue(amended.book_advance_payments_in_separate_party_account)
		self.assertEqual(amended.paid_from, advance_received)
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 0)

	def set_advance_received_account(self, account_name: str) -> str:
		account = create_account(
			parent_account="Current Liabilities - _TC",
			account_name=account_name,
			company="_Test Company",
			account_type="Advance Received",
		)
		frappe.db.set_value(
			"Company",
			"_Test Company",
			{
				"book_advance_received_in_separate_party_account": 1,
				"default_advance_received_account": account,
			},
		)
		return account

	def create_customer_receipt(self, **args):
		return create_payment_entry(
			party_type="Customer",
			party="_Test Customer",
			payment_type="Receive",
			paid_from="Debtors - _TC",
			paid_to="_Test Cash - _TC",
			**args,
		)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"delete_linked_ledger_entries": 1})
	def test_delete_linked_exchange_gain_loss_journal(self):
		from erpnext.accounts.doctype.account.test_account import create_account
		from erpnext.accounts.doctype.opening_invoice_creation_tool.test_opening_invoice_creation_tool import (
			make_customer,
		)

		debtors = create_account(
			account_name="Debtors USD",
			parent_account="Accounts Receivable - _TC",
			company="_Test Company",
			account_currency="USD",
			account_type="Receivable",
		)

		# create a customer
		customer = make_customer(customer="_Test Party USD")
		cust_doc = frappe.get_doc("Customer", customer)
		cust_doc.default_currency = "USD"
		test_account_details = {
			"company": "_Test Company",
			"account": debtors,
		}
		cust_doc.append("accounts", test_account_details)
		cust_doc.save()

		# create a sales invoice
		si = create_sales_invoice(
			customer=customer,
			currency="USD",
			conversion_rate=83.970000000,
			debit_to=debtors,
			do_not_save=1,
		)
		si.party_account_currency = "USD"
		si.save()
		si.submit()

		# create a payment entry for the invoice
		pe = get_payment_entry("Sales Invoice", si.name)
		pe.reference_no = "1"
		pe.reference_date = frappe.utils.nowdate()
		pe.paid_amount = 100
		pe.source_exchange_rate = 90
		pe.append(
			"deductions",
			{
				"account": "_Test Exchange Gain/Loss - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"amount": 2710,
			},
		)
		pe.save()
		pe.submit()

		# check creation of journal entry
		jv = frappe.get_all(
			"Journal Entry Account",
			{"reference_type": pe.doctype, "reference_name": pe.name, "docstatus": 1},
			pluck="parent",
		)
		self.assertTrue(jv)

		# check cancellation of payment entry and journal entry
		pe.cancel()
		self.assertEqual(pe.docstatus, 2)
		self.assertEqual(frappe.db.get_value("Journal Entry", {"name": jv[0]}, "docstatus"), 2)

		# check deletion of payment entry and journal entry
		pe.delete()
		self.assertRaises(frappe.DoesNotExistError, frappe.get_doc, pe.doctype, pe.name)
		self.assertRaises(frappe.DoesNotExistError, frappe.get_doc, "Journal Entry", jv[0])

	def test_outstanding_orders_split_by_payment_terms(self):
		create_payment_terms_template()

		so = make_sales_order(do_not_save=1, qty=1, rate=200)
		so.payment_terms_template = "Test Receivable Template"
		so.save().submit()

		args = {
			"posting_date": nowdate(),
			"company": so.company,
			"party_type": "Customer",
			"payment_type": "Receive",
			"party": so.customer,
			"party_account": "Debtors - _TC",
			"get_orders_to_be_billed": True,
		}

		references = get_outstanding_reference_documents(args)

		self.assertEqual(len(references), 2)
		self.assertEqual(references[0].voucher_no, so.name)
		self.assertEqual(references[1].voucher_no, so.name)
		self.assertEqual(references[0].payment_term, "Basic Amount Receivable")
		self.assertEqual(references[1].payment_term, "Tax Receivable")

	def test_outstanding_orders_no_split_when_allocate_disabled(self):
		create_payment_terms_template()

		template = frappe.get_doc("Payment Terms Template", "Test Receivable Template")
		template.allocate_payment_based_on_payment_terms = 0
		template.save()

		so = make_sales_order(do_not_save=1, qty=1, rate=200)
		so.payment_terms_template = "Test Receivable Template"
		so.save().submit()

		args = {
			"posting_date": nowdate(),
			"company": so.company,
			"party_type": "Customer",
			"payment_type": "Receive",
			"party": so.customer,
			"party_account": "Debtors - _TC",
			"get_orders_to_be_billed": True,
		}

		references = get_outstanding_reference_documents(args)

		self.assertEqual(len(references), 1)
		self.assertIsNone(references[0].payment_term)

		template.allocate_payment_based_on_payment_terms = 1
		template.save()

	def test_outstanding_multicurrency_sales_order_split(self):
		create_payment_terms_template()

		so = make_sales_order(
			customer="_Test Customer USD",
			currency="USD",
			qty=1,
			rate=100,
			do_not_submit=True,
		)
		so.payment_terms_template = "Test Receivable Template"
		so.conversion_rate = 50
		so.save().submit()

		args = {
			"posting_date": nowdate(),
			"company": so.company,
			"party_type": "Customer",
			"payment_type": "Receive",
			"party": so.customer,
			"party_account": "Debtors - _TC",
			"get_orders_to_be_billed": True,
		}

		references = get_outstanding_reference_documents(args)

		# Should split without throwing currency errors
		self.assertEqual(len(references), 2)
		for ref in references:
			self.assertEqual(ref.voucher_no, so.name)
			self.assertIsNotNone(ref.payment_term)

	def test_project_name_in_exchange_gain_loss_entry(self):
		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
			do_not_submit=True,
		)
		from erpnext.projects.doctype.project.test_project import make_project

		si.project = make_project({"project_name": "_Test Project for Exchange Gain Loss Entry"}).name

		si.submit()

		pe = get_payment_entry("Sales Invoice", si.name)

		pe.source_exchange_rate = 100

		pe.insert()
		pe.submit()

		rows = frappe.get_all(
			"Journal Entry Account",
			or_filters=[{"reference_name": pe.name}, {"reference_name": si.name}],
			fields=["project"],
		)
		self.assertEqual(len(rows), 2)

		self.assertEqual(rows[0].project, si.project)
		self.assertEqual(rows[1].project, si.project)


def create_payment_entry(**args):
	payment_entry = frappe.new_doc("Payment Entry")
	payment_entry.company = args.get("company") or "_Test Company"
	payment_entry.payment_type = args.get("payment_type") or "Pay"
	payment_entry.party_type = args.get("party_type") or "Supplier"
	payment_entry.party = args.get("party") or "_Test Supplier"
	payment_entry.paid_from = args.get("paid_from") or "_Test Bank - _TC"
	payment_entry.paid_to = args.get("paid_to") or "Creditors - _TC"
	payment_entry.paid_amount = args.get("paid_amount") or 1000

	payment_entry.setup_party_account_field()
	payment_entry.set_missing_values()
	payment_entry.set_exchange_rate()
	payment_entry.received_amount = payment_entry.paid_amount / payment_entry.target_exchange_rate
	payment_entry.reference_no = "Test001"
	payment_entry.reference_date = nowdate()

	get_party_details(
		payment_entry.company, payment_entry.party_type, payment_entry.party, payment_entry.posting_date
	)

	if args.get("save"):
		payment_entry.save()
		if args.get("submit"):
			payment_entry.submit()

	return payment_entry


def create_payment_terms_template():
	create_payment_term("Basic Amount Receivable")
	create_payment_term("Tax Receivable")

	if not frappe.db.exists("Payment Terms Template", "Test Receivable Template"):
		frappe.get_doc(
			{
				"doctype": "Payment Terms Template",
				"template_name": "Test Receivable Template",
				"allocate_payment_based_on_payment_terms": 1,
				"terms": [
					{
						"doctype": "Payment Terms Template Detail",
						"payment_term": "Basic Amount Receivable",
						"invoice_portion": 84.746,
						"credit_days_based_on": "Day(s) after invoice date",
						"credit_days": 1,
					},
					{
						"doctype": "Payment Terms Template Detail",
						"payment_term": "Tax Receivable",
						"invoice_portion": 15.254,
						"credit_days_based_on": "Day(s) after invoice date",
						"credit_days": 2,
					},
				],
			}
		).insert()


def create_payment_terms_template_with_discount(
	name=None, discount_type=None, discount=None, template_name=None
):
	"""
	Create a Payment Terms Template with %  or amount discount.
	"""
	create_payment_term(name or "30 Credit Days with 10% Discount")
	template_name = template_name or "Test Discount Template"

	if not frappe.db.exists("Payment Terms Template", template_name):
		frappe.get_doc(
			{
				"doctype": "Payment Terms Template",
				"template_name": template_name,
				"allocate_payment_based_on_payment_terms": 1,
				"terms": [
					{
						"doctype": "Payment Terms Template Detail",
						"payment_term": name or "30 Credit Days with 10% Discount",
						"invoice_portion": 100,
						"credit_days_based_on": "Day(s) after invoice date",
						"credit_days": 2,
						"discount_type": discount_type or "Percentage",
						"discount": discount or 10,
						"discount_validity_based_on": "Day(s) after invoice date",
						"discount_validity": 1,
					}
				],
			}
		).insert()


def set_usd_inr_rate(rate):
	frappe.db.set_value(
		"Currency Exchange",
		{"date": nowdate(), "from_currency": "USD", "to_currency": "INR"},
		"exchange_rate",
		rate,
	)


def create_payment_term(name):
	if not frappe.db.exists("Payment Term", name):
		frappe.get_doc({"doctype": "Payment Term", "payment_term_name": name}).insert()


def create_customer(name="_Test Customer 2 USD", currency="USD"):
	customer = None
	if frappe.db.exists("Customer", name):
		customer = name
	else:
		customer = frappe.new_doc("Customer")
		customer.customer_name = name
		customer.default_currency = currency
		customer.type = "Individual"
		customer.save()
		customer = customer.name
	return customer


class TestPaymentEntryValidation(ERPNextTestSuite):
	"""Field-level validations invoked on the document directly, covering branches the
	integration suite above doesn't reach (no GL / reconciliation setup needed)."""

	def make_pe(self, **fields):
		doc = frappe.new_doc("Payment Entry")
		doc.update(fields)
		return doc

	def test_payment_type_must_be_a_known_value(self):
		self.assertRaises(frappe.ValidationError, self.make_pe(payment_type="Foo").validate_payment_type)
		self.make_pe(payment_type="Receive").validate_payment_type()  # valid value passes

	def test_nonexistent_party_is_rejected(self):
		doc = self.make_pe(party_type="Customer", party="__No Such Customer__")
		self.assertRaises(frappe.ValidationError, doc.validate_party_details)

	def test_unregistered_party_type_is_rejected(self):
		doc = self.make_pe(party_type="User", party="Administrator")
		self.assertRaises(frappe.ValidationError, doc.validate_party_details)

	def test_party_account_type_must_match(self):
		for payment_type in ("Receive", "Pay"):
			with self.subTest(payment_type=payment_type):
				doc = self.make_pe(
					payment_type=payment_type,
					party_type="Customer",
					party="_Test Customer",
					paid_from="Creditors - _TC",
					paid_to="Creditors - _TC",
				)
				doc.setup_party_account_field()
				self.assertRaises(frappe.ValidationError, doc.validate_party_details)

	def test_registered_party_with_matching_account_is_accepted(self):
		doc = self.make_pe(
			payment_type="Receive",
			party_type="Customer",
			party="_Test Customer",
			paid_from="Debtors - _TC",
		)
		doc.setup_party_account_field()
		doc.validate_party_details()

	def test_custom_party_details_use_name_without_a_title_field(self):
		frappe.get_doc(doctype="Party Type", party_type="Sales Partner", account_type="Receivable").insert()
		party = "_Test Sales Partner India - 1"
		details = get_party_details("_Test Company", "Sales Partner", party, nowdate())
		self.assertEqual(details["party_name"], party)
		self.assertEqual(details["party_account"], "Debtors - _TC")

	def test_party_details_use_configured_title_field(self):
		customer = frappe.get_doc("Customer", "_Test Customer")
		customer.customer_name = "Customer display title"
		customer.save()
		details = get_party_details("_Test Company", "Customer", customer.name, nowdate())
		self.assertEqual(details["party_name"], "Customer display title")

	def test_amount_and_exchange_rate_fields_are_mandatory(self):
		# every field but target_exchange_rate is set, so that missing one raises
		doc = self.make_pe(
			paid_amount=100, received_amount=100, source_exchange_rate=1, target_exchange_rate=0
		)
		self.assertRaises(frappe.ValidationError, doc.validate_mandatory)

	def test_received_amount_cannot_exceed_paid_in_same_currency(self):
		doc = self.make_pe(
			paid_from_account_currency="INR",
			paid_to_account_currency="INR",
			paid_amount=100,
			received_amount=150,
		)
		self.assertRaises(frappe.ValidationError, doc.validate_received_amount)
		# received <= paid is fine
		doc.received_amount = 50
		doc.validate_received_amount()

	def test_duplicate_reference_rows_are_rejected(self):
		doc = self.make_pe()
		for _ in range(2):
			doc.append(
				"references",
				{"reference_doctype": "Sales Invoice", "reference_name": "SI-X", "allocated_amount": 100},
			)
		self.assertRaises(frappe.ValidationError, doc.validate_duplicate_entry)

	def test_receive_from_customer_against_negative_outstanding_is_rejected(self):
		doc = self.make_pe(party_type="Customer", payment_type="Receive")
		doc.append(
			"references",
			{"reference_doctype": "Sales Invoice", "reference_name": "SI-Y", "allocated_amount": -100},
		)
		self.assertRaises(frappe.ValidationError, doc.validate_payment_type_with_outstanding)

	def test_bank_transaction_requires_a_reference_number(self):
		doc = self.make_pe(payment_type="Pay", paid_from="_Test Bank - _TC")
		self.assertRaises(frappe.ValidationError, doc.validate_transaction_reference)
		# supplying the reference details clears the requirement
		doc.reference_no = "TXN-1"
		doc.reference_date = "2026-06-15"
		doc.validate_transaction_reference()
