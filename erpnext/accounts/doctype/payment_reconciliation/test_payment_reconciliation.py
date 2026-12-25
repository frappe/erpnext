# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt


import frappe
from frappe.query_builder.functions import Sum
from frappe.utils import add_days, add_years, cint, flt, getdate, nowdate, today
from frappe.utils.data import getdate as convert_to_date

from erpnext.accounts.default_accounts import (
	ADVANCE_PAID,
	ADVANCE_RECEIVED,
	EXCHANGE_GAIN,
	EXCHANGE_LOSS,
	PAYMENT_DISCOUNT,
	get_default_account,
	set_default_account,
)
from erpnext.accounts.doctype.account.test_account import create_account
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.party import get_party_account
from erpnext.accounts.utils import get_fiscal_year
from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
from erpnext.controllers.sales_and_purchase_return import make_return_doc
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.setup.doctype.employee.test_employee import make_employee
from erpnext.tests.utils import ERPNextTestSuite


class TestPaymentReconciliation(ERPNextTestSuite):
	def setUp(self):
		self.company = "_Test Company"
		self.debit_to = "Debtors - _TC"
		self.creditors = "Creditors - _TC"
		self.bank = "HDFC - _TC"
		self.cash = "Cash - _TC"
		self.item = "_Test Item"
		self.cost_center = self.main_cc = "Main - _TC"
		self.sub_cc = "Sub - _TC"
		self.customer = "_Test Customer"
		self.advance_receivable_account = "Advance Received - _TC"
		self.advance_payable_account = "Advance Paid - _TC"
		self.income_account = "Sales - _TC"
		self.expense_account = "Cost of Goods Sold - _TC"
		self.warehouse = "_Test Warehouse - _TC"
		self.customer_usd = "_Test Customer USD"
		self.debtors_usd = "_Test Receivable USD - _TC"
		self.creditors_usd = "_Test Payable USD - _TC"

	def test_allocation_cannot_exceed_invoice_balance(self):
		pr = frappe.get_doc("Payment Reconciliation")
		pr.append(
			"invoices",
			{"invoice_type": "Sales Invoice", "invoice_number": "INV-1", "outstanding_amount": 600},
		)
		for amounts in ([600], [1000], [400, 400], [300, 300]):
			with self.subTest(amounts=amounts):
				pr.set("allocation", [])
				for amount in amounts:
					pr.append(
						"allocation",
						{
							"invoice_type": "Sales Invoice",
							"invoice_number": "INV-1",
							"amount": 1000,
							"allocated_amount": amount,
						},
					)
				if sum(amounts) > 600:
					self.assertRaises(frappe.ValidationError, pr.validate_allocation)
				else:
					pr.validate_allocation()

		pr.set("invoices", [])
		self.assertRaises(frappe.ValidationError, pr.validate_allocation)

	@ERPNextTestSuite.change_settings("System Settings", {"currency_precision": 2})
	def test_invoice_allocation_keeps_fractional_amounts_in_running_balance(self):
		pr = frappe.get_doc("Payment Reconciliation")
		pr.append(
			"invoices",
			{"invoice_type": "Sales Invoice", "invoice_number": "INV-1", "outstanding_amount": 100},
		)
		for amount in (25.004, 25.004, 25.004, 25):
			pr.append(
				"allocation",
				{
					"invoice_type": "Sales Invoice",
					"invoice_number": "INV-1",
					"amount": amount,
					"allocated_amount": amount,
				},
			)

		with self.assertRaisesRegex(frappe.ValidationError, "invoice outstanding amount"):
			pr.validate_allocation()

	@ERPNextTestSuite.change_settings("System Settings", {"currency_precision": 2})
	def test_allocation_cannot_exceed_payment_balance(self):
		pr = frappe.get_doc("Payment Reconciliation")
		pr.append(
			"payments",
			{
				"reference_type": "Payment Entry",
				"reference_name": "PE-1",
				"amount": 600,
			},
		)
		pr.append(
			"invoices",
			{
				"invoice_type": "Sales Invoice",
				"invoice_number": "INV-1",
				"outstanding_amount": 5000,
			},
		)
		for amounts in ([600], [1000], [400, 400], [300, 300], [150.004, 150.004, 150.004, 150]):
			with self.subTest(amounts=amounts):
				pr.set("allocation", [])
				for amount in amounts:
					pr.append(
						"allocation",
						{
							"reference_type": "Payment Entry",
							"reference_name": "PE-1",
							"invoice_type": "Sales Invoice",
							"invoice_number": "INV-1",
							"amount": 600,
							"allocated_amount": amount,
						},
					)
				if sum(amounts) > 600:
					self.assertRaises(frappe.ValidationError, pr.validate_allocation)
				else:
					pr.validate_allocation()

	def test_reconcile_advance_with_allocation_precision_override(self):
		from frappe.custom.doctype.property_setter.property_setter import make_property_setter

		self.supplier = "_Test Supplier"
		with self.change_settings("System Settings", {"currency_precision": 3}):
			order = self.create_purchase_order(rate=100)
			payment = get_payment_entry(order.doctype, order.name).save().submit()
			invoices = []
			for rate in (99.999, 10):
				invoice = self.create_purchase_invoice(rate=rate, do_not_save=True)
				invoice.disable_rounded_total = 1
				invoices.append(invoice.save().submit())

		with self.change_settings("System Settings", {"currency_precision": 2}):
			precision_override = make_property_setter(
				"Payment Reconciliation Allocation", "allocated_amount", "precision", 3, "Int"
			)
			try:
				pr = self.create_payment_reconciliation(party_is_customer=False)
				pr.payment_name = payment.name
				pr.get_unreconciled_entries()
				invoice_rows = {row.invoice_number: row.as_dict() for row in pr.invoices}
				pr.allocate_entries(
					{
						"payments": [row.as_dict() for row in pr.payments],
						"invoices": [invoice_rows[invoice.name] for invoice in invoices],
					}
				)
				self.assertEqual([row.allocated_amount for row in pr.allocation], [99.999, 0.001])

				pr.allocation[1].allocated_amount = 0.002
				self.assertRaises(frappe.ValidationError, pr.validate_allocation)
				pr.allocation[1].allocated_amount = 0.001
				pr.reconcile()

				self.assertEqual(
					[(row.reference_name, row.allocated_amount) for row in payment.reload().references],
					[(invoices[0].name, 99.999), (invoices[1].name, 0.001)],
				)
			finally:
				precision_override.delete()

	def test_reconcile_advance_against_invoices_with_finer_precision(self):
		self.supplier = "_Test Supplier"
		with self.change_settings("System Settings", {"currency_precision": 3}):
			order = self.create_purchase_order(rate=100)
			payment = get_payment_entry(order.doctype, order.name).save().submit()
			invoices = []
			for _ in range(4):
				invoice = self.create_purchase_invoice(rate=25.004, do_not_save=True)
				invoice.disable_rounded_total = 1
				invoices.append(invoice.save().submit())

		with self.change_settings("System Settings", {"currency_precision": 2}):
			pr = self.create_payment_reconciliation(party_is_customer=False)
			pr.payment_name = payment.name
			pr.get_unreconciled_entries()
			invoice_rows = {row.invoice_number: row.as_dict() for row in pr.invoices}
			pr.allocate_entries(
				{
					"payments": [row.as_dict() for row in pr.payments],
					"invoices": [invoice_rows[invoice.name] for invoice in invoices],
				}
			)
			pr.reconcile()

			references = payment.reload().references
			self.assertEqual(
				[row.reference_name for row in references], [invoice.name for invoice in invoices]
			)
			self.assertEqual([row.allocated_amount for row in references], [25.004, 25.004, 25.004, 24.988])

	def test_reconcile_advance_rounded_to_allocation_precision(self):
		self.supplier = "_Test Supplier"
		with self.change_settings("System Settings", {"currency_precision": 3}):
			order = self.create_purchase_order(rate=100)
			payment = get_payment_entry(order.doctype, order.name)
			payment.paid_amount = payment.received_amount = 99.999
			payment.references[0].allocated_amount = 99.999
			payment.save().submit()

		with self.change_settings("System Settings", {"currency_precision": 2}):
			invoice = self.create_purchase_invoice(rate=100)
			pr = self.create_payment_reconciliation(party_is_customer=False)
			pr.payment_name = payment.name
			pr.invoice_name = invoice.name
			pr.get_unreconciled_entries()
			pr.allocate_entries(
				{
					"payments": [row.as_dict() for row in pr.payments],
					"invoices": [row.as_dict() for row in pr.invoices],
				}
			)
			self.assertEqual(pr.allocation[0].allocated_amount, 99.999)
			pr.allocation[0].allocated_amount = 100
			pr.reconcile()

			references = payment.reload().references
			self.assertEqual(len(references), 1)
			self.assertEqual(references[0].reference_name, invoice.name)
			self.assertEqual(references[0].allocated_amount, 99.999)

	def test_allocation_and_reconciliation_with_zero_currency_precision(self):
		system_settings = frappe.get_single("System Settings")
		original_precision = system_settings.currency_precision
		system_settings.currency_precision = 0
		system_settings.save()
		frappe.db.set_default("currency_precision", 0)
		frappe.clear_cache()
		try:
			pr = frappe.get_doc("Payment Reconciliation")
			pr.receivable_payable_account = self.debit_to
			pr.append(
				"payments",
				{
					"reference_type": "Payment Entry",
					"reference_name": "PE-ZERO-1",
					"amount": 100.0,
				},
			)
			pr.append(
				"invoices",
				{
					"invoice_type": "Sales Invoice",
					"invoice_number": "INV-ZERO-1",
					"outstanding_amount": 99.40,
				},
			)
			pr.append(
				"invoices",
				{
					"invoice_type": "Sales Invoice",
					"invoice_number": "INV-ZERO-2",
					"outstanding_amount": 1.0,
				},
			)
			pr.allocate_entries(
				{
					"payments": [d.as_dict() for d in pr.payments],
					"invoices": [d.as_dict() for d in pr.invoices],
				}
			)
			self.assertEqual(len(pr.allocation), 2)
			# Reconcile validation must NOT reject the allocation generated by Allocate
			pr.validate_allocation()
		finally:
			system_settings.currency_precision = original_precision
			system_settings.save()
			frappe.db.set_default("currency_precision", original_precision)
			frappe.clear_cache()

	def create_sales_invoice(
		self, qty=1, rate=100, posting_date=None, do_not_save=False, do_not_submit=False
	):
		"""
		Helper function to populate default values in sales invoice
		"""
		if posting_date is None:
			posting_date = nowdate()

		sinv = create_sales_invoice(
			qty=qty,
			rate=rate,
			posting_date=posting_date,
			company=self.company,
			customer=self.customer,
			item_code=self.item,
			item_name=self.item,
			cost_center=self.cost_center,
			warehouse=self.warehouse,
			debit_to=self.debit_to,
			parent_cost_center=self.cost_center,
			update_stock=0,
			currency="INR",
			is_pos=0,
			is_return=0,
			return_against=None,
			income_account=self.income_account,
			expense_account=self.expense_account,
			do_not_save=do_not_save,
			do_not_submit=do_not_submit,
		)
		return sinv

	def create_payment_entry(self, amount=100, posting_date=None, customer=None):
		"""
		Helper function to populate default values in payment entry
		"""
		if posting_date is None:
			posting_date = nowdate()

		payment = create_payment_entry(
			company=self.company,
			payment_type="Receive",
			party_type="Customer",
			party=customer or self.customer,
			paid_from=self.debit_to,
			paid_to=self.bank,
			paid_amount=amount,
		)
		payment.posting_date = posting_date
		return payment

	def create_purchase_invoice(
		self, qty=1, rate=100, posting_date=None, do_not_save=False, do_not_submit=False
	):
		"""
		Helper function to populate default values in sales invoice
		"""
		if posting_date is None:
			posting_date = nowdate()

		pinv = make_purchase_invoice(
			qty=qty,
			rate=rate,
			company=self.company,
			customer=self.supplier,
			item_code=self.item,
			item_name=self.item,
			cost_center=self.cost_center,
			warehouse=self.warehouse,
			debit_to=self.debit_to,
			parent_cost_center=self.cost_center,
			update_stock=0,
			currency="INR",
			is_pos=0,
			is_return=0,
			return_against=None,
			income_account=self.income_account,
			expense_account=self.expense_account,
			do_not_save=do_not_save,
			do_not_submit=do_not_submit,
		)
		return pinv

	def create_purchase_order(
		self, qty=1, rate=100, posting_date=None, do_not_save=False, do_not_submit=False
	):
		"""
		Helper function to populate default values in sales invoice
		"""
		if posting_date is None:
			posting_date = nowdate()

		pord = create_purchase_order(
			qty=qty,
			rate=rate,
			company=self.company,
			customer=self.supplier,
			item_code=self.item,
			item_name=self.item,
			cost_center=self.cost_center,
			warehouse=self.warehouse,
			debit_to=self.debit_to,
			parent_cost_center=self.cost_center,
			update_stock=0,
			currency="INR",
			is_pos=0,
			is_return=0,
			return_against=None,
			income_account=self.income_account,
			expense_account=self.expense_account,
			do_not_save=do_not_save,
			do_not_submit=do_not_submit,
		)
		return pord

	def create_payment_reconciliation(self, party_is_customer=True):
		pr = frappe.new_doc("Payment Reconciliation")
		pr.company = self.company
		pr.party_type = "Customer" if party_is_customer else "Supplier"
		pr.party = self.customer if party_is_customer else self.supplier
		pr.receivable_payable_account = get_party_account(pr.party_type, pr.party, pr.company)
		pr.from_invoice_date = pr.to_invoice_date = pr.from_payment_date = pr.to_payment_date = nowdate()
		return pr

	def create_journal_entry(self, acc1=None, acc2=None, amount=0, posting_date=None, cost_center=None):
		je = frappe.new_doc("Journal Entry")
		je.posting_date = posting_date or nowdate()
		je.company = self.company
		je.user_remark = "test"
		if not cost_center:
			cost_center = self.cost_center
		je.set(
			"accounts",
			[
				{
					"account": acc1,
					"cost_center": cost_center,
					"debit_in_account_currency": amount if amount > 0 else 0,
					"credit_in_account_currency": abs(amount) if amount < 0 else 0,
				},
				{
					"account": acc2,
					"cost_center": cost_center,
					"credit_in_account_currency": amount if amount > 0 else 0,
					"debit_in_account_currency": abs(amount) if amount < 0 else 0,
				},
			],
		)
		return je

	def create_employee_journal_entry(self, account, employee, amount, exchange_rate):
		journal = self.create_journal_entry(account, self.bank, amount)
		journal.multi_currency = exchange_rate != 1
		journal.accounts[0].party_type = "Employee"
		journal.accounts[0].party = employee
		journal.accounts[0].exchange_rate = exchange_rate
		journal.accounts[1].debit_in_account_currency *= exchange_rate
		journal.accounts[1].credit_in_account_currency *= exchange_rate
		return journal

	def setup_split_exchange_accounts(self):
		gain_account = create_account(
			account_name="_Test PR Split Exchange Gain",
			parent_account="Indirect Expenses - _TC",
			company=self.company,
		)
		loss_account = create_account(
			account_name="_Test PR Split Exchange Loss",
			parent_account="Indirect Expenses - _TC",
			company=self.company,
		)
		set_default_account(self.company, EXCHANGE_GAIN, gain_account)
		set_default_account(self.company, EXCHANGE_LOSS, loss_account)
		return gain_account, loss_account

	def create_foreign_currency_sales_invoice(self, conversion_rate):
		si = self.create_sales_invoice(
			qty=1, rate=100, posting_date=nowdate(), do_not_save=True, do_not_submit=True
		)
		si.customer = self.customer_usd
		si.currency = "USD"
		si.conversion_rate = conversion_rate
		si.debit_to = self.debtors_usd
		si.save().submit()
		return si

	def create_foreign_currency_journal_payment(self, debtors_account, exchange_rate):
		je = self.create_journal_entry(self.bank, debtors_account, 100, nowdate())
		je.multi_currency = 1
		je.accounts[0].exchange_rate = 1
		je.accounts[0].credit_in_account_currency = 0
		je.accounts[0].credit = 0
		je.accounts[0].debit_in_account_currency = 100 * exchange_rate
		je.accounts[0].debit = 100 * exchange_rate
		je.accounts[1].party_type = "Customer"
		je.accounts[1].party = self.customer_usd
		je.accounts[1].exchange_rate = exchange_rate
		je.accounts[1].credit_in_account_currency = 100
		je.accounts[1].credit = 100 * exchange_rate
		je.accounts[1].debit_in_account_currency = 0
		je.accounts[1].debit = 0
		je.save()
		je.submit()
		return je

	def create_foreign_currency_payment_entry(self, debtors_account, exchange_rate):
		pe = create_payment_entry(
			company=self.company,
			payment_type="Receive",
			party_type="Customer",
			party=self.customer_usd,
			paid_from=debtors_account,
			paid_to=self.bank,
			paid_amount=100,
		)
		pe.source_exchange_rate = exchange_rate
		pe.received_amount = 100 * exchange_rate
		pe.save().submit()
		return pe

	def test_voucher_outstanding_metadata_comes_from_one_ledger_entry(self):
		"""cost_center and remarks must describe the same Payment Ledger Entry.

		A voucher can post several ledger entries for one party with different cost centers and
		remarks. Aggregating each column on its own can pair one entry's cost center with another's
		remarks -- a row that was never posted -- and because Max() over text is a sort, MariaDB and
		PostgreSQL can pick differently on top of that.
		"""
		from erpnext.accounts.utils import QueryPaymentLedger

		je = frappe.new_doc("Journal Entry")
		je.posting_date = nowdate()
		je.company = self.company
		je.user_remark = "aaa base remark"
		for cost_center, remark, amount in (
			(self.main_cc, "aaa main line", 100),
			(self.sub_cc, "zzz sub line", 50),
		):
			je.append(
				"accounts",
				{
					"account": self.debit_to,
					"party_type": "Customer",
					"party": self.customer,
					"cost_center": cost_center,
					"user_remark": remark,
					"debit_in_account_currency": amount,
				},
			)
		je.append(
			"accounts", {"account": self.cash, "cost_center": self.main_cc, "credit_in_account_currency": 150}
		)
		je.save()
		je.submit()

		posted = {
			(row.cost_center, row.remarks)
			for row in frappe.get_all(
				"Payment Ledger Entry",
				filters={"voucher_no": je.name, "delinked": 0},
				fields=["cost_center", "remarks"],
			)
		}
		self.assertGreater(len(posted), 1, "fixture must post more than one ledger entry to be meaningful")

		ledger = QueryPaymentLedger()
		rows = ledger.get_voucher_outstandings(
			vouchers=[frappe._dict(voucher_type="Journal Entry", voucher_no=je.name)]
		)
		self.assertTrue(rows)

		for row in rows:
			self.assertIn((row.cost_center, row.remarks), posted)

	def test_voucher_outstanding_splits_by_party_account(self):
		"""A voucher posting to two party accounts must report each account separately.

		account is the join key between the amount and outstanding CTEs. Selecting Max(account)
		while grouping without it made that key an aggregate over two different row sets, so the two
		sides could pick different accounts, the join would miss and the outstanding come back NULL.
		It also summed amounts across accounts that need not share a currency.
		"""
		from erpnext.accounts.utils import QueryPaymentLedger

		second_receivable = "_Test Receivable - _TC"
		je = frappe.new_doc("Journal Entry")
		je.posting_date = nowdate()
		je.company = self.company
		je.user_remark = "two receivable accounts"
		for account, amount in ((self.debit_to, 100), (second_receivable, 60)):
			je.append(
				"accounts",
				{
					"account": account,
					"party_type": "Customer",
					"party": self.customer,
					"cost_center": self.main_cc,
					"debit_in_account_currency": amount,
				},
			)
		je.append(
			"accounts", {"account": self.cash, "cost_center": self.main_cc, "credit_in_account_currency": 160}
		)
		je.save()
		je.submit()

		rows = QueryPaymentLedger().get_voucher_outstandings(
			vouchers=[frappe._dict(voucher_type="Journal Entry", voucher_no=je.name)]
		)
		by_account = {row.account: row for row in rows}

		self.assertEqual(set(by_account), {self.debit_to, second_receivable})
		self.assertEqual(flt(by_account[self.debit_to].invoice_amount), 100)
		self.assertEqual(flt(by_account[second_receivable].invoice_amount), 60)
		for row in rows:
			self.assertIsNotNone(row.outstanding)

	def test_invoice_limit_keeps_a_voucher_outstanding_on_one_account(self):
		"""The invoice limit must judge each party account on its own, like the main query.

		A Journal Entry with +100 on one receivable account and -100 on another nets to 0. Netting it
		dropped the voucher before the limit, so its +100 outstanding never showed.
		"""
		from erpnext.accounts.utils import get_outstanding_invoices

		self.customer = (
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": "_Test Invoice Limit Customer",
					"customer_group": "_Test Customer Group",
					"territory": "_Test Territory",
				}
			)
			.insert()
			.name
		)
		second_receivable = "_Test Receivable - _TC"
		sales_invoice = self.create_sales_invoice(qty=1, rate=50)

		je = frappe.new_doc("Journal Entry")
		je.posting_date = nowdate()
		je.company = self.company
		for account, amount_field in (
			(self.debit_to, "debit_in_account_currency"),
			(second_receivable, "credit_in_account_currency"),
		):
			je.append(
				"accounts",
				{
					"account": account,
					"party_type": "Customer",
					"party": self.customer,
					"cost_center": self.main_cc,
					amount_field: 100,
				},
			)
		je.save()
		je.submit()

		invoices = get_outstanding_invoices(
			"Customer", self.customer, [self.debit_to, second_receivable], limit=10
		)
		outstanding = {(row.voucher_no, row.account): row.outstanding_amount for row in invoices}

		self.assertEqual(
			outstanding, {(sales_invoice.name, self.debit_to): 50, (je.name, self.debit_to): 100}
		)

	def test_reconciliation_needs_access_to_the_company(self):
		self.create_sales_invoice(qty=1, rate=300)
		self.create_payment_entry(amount=300).save().submit()
		outsider = make_user_restricted_to_company("pr-outsider@example.com", "_Test Company 1")
		insider = make_user_restricted_to_company("pr-insider@example.com", self.company)

		pr = self.create_payment_reconciliation()
		frappe.set_user(outsider)
		try:
			self.assertRaises(frappe.PermissionError, pr.get_unreconciled_entries)
			self.assertRaises(
				frappe.PermissionError, pr.allocate_entries, frappe._dict(invoices=[], payments=[])
			)
			self.assertRaises(frappe.PermissionError, pr.reconcile)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(pr.get("invoices"), [])

		frappe.set_user(insider)
		try:
			pr.get_unreconciled_entries()
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(len(pr.get("payments")), 1)

	def test_filter_min_max(self):
		# check filter condition minimum and maximum amount
		self.create_sales_invoice(qty=1, rate=300)
		self.create_sales_invoice(qty=1, rate=400)
		self.create_sales_invoice(qty=1, rate=500)
		self.create_payment_entry(amount=300).save().submit()
		self.create_payment_entry(amount=400).save().submit()
		self.create_payment_entry(amount=500).save().submit()

		pr = self.create_payment_reconciliation()
		pr.minimum_invoice_amount = 400
		pr.maximum_invoice_amount = 500
		pr.minimum_payment_amount = 300
		pr.maximum_payment_amount = 600
		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.get("invoices")), 2)
		self.assertEqual(len(pr.get("payments")), 3)

		pr.minimum_invoice_amount = 300
		pr.maximum_invoice_amount = 600
		pr.minimum_payment_amount = 400
		pr.maximum_payment_amount = 500
		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.get("invoices")), 3)
		self.assertEqual(len(pr.get("payments")), 2)

		pr.minimum_invoice_amount = (
			pr.maximum_invoice_amount
		) = pr.minimum_payment_amount = pr.maximum_payment_amount = 0
		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.get("invoices")), 3)
		self.assertEqual(len(pr.get("payments")), 3)

	def test_filter_posting_date(self):
		# check filter condition using transaction date
		date1 = nowdate()
		date2 = add_days(nowdate(), -1)
		amount = 100
		self.create_sales_invoice(qty=1, rate=amount, posting_date=date1)
		si2 = self.create_sales_invoice(
			qty=1, rate=amount, posting_date=date2, do_not_save=True, do_not_submit=True
		)
		si2.set_posting_time = 1
		si2.posting_date = date2
		si2.save().submit()
		self.create_payment_entry(amount=amount, posting_date=date1).save().submit()
		self.create_payment_entry(amount=amount, posting_date=date2).save().submit()

		pr = self.create_payment_reconciliation()
		pr.from_invoice_date = pr.to_invoice_date = date1
		pr.from_payment_date = pr.to_payment_date = date1

		pr.get_unreconciled_entries()
		# assert only si and pe are fetched
		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(len(pr.get("payments")), 1)

		pr.from_invoice_date = date2
		pr.to_invoice_date = date1
		pr.from_payment_date = date2
		pr.to_payment_date = date1

		pr.get_unreconciled_entries()
		# assert only si and pe are fetched
		self.assertEqual(len(pr.get("invoices")), 2)
		self.assertEqual(len(pr.get("payments")), 2)

	def test_filter_posting_date_case2(self):
		"""
		Posting date should not affect outstanding amount calculation
		"""

		from_date = add_days(nowdate(), -30)
		to_date = nowdate()
		self.create_payment_entry(amount=25, posting_date=from_date).submit()
		self.create_sales_invoice(rate=25, qty=1, posting_date=to_date)

		pr = self.create_payment_reconciliation()
		pr.from_invoice_date = pr.from_payment_date = from_date
		pr.to_invoice_date = pr.to_payment_date = to_date
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)

		invoices = [x.as_dict() for x in pr.invoices]
		payments = [x.as_dict() for x in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 0)
		self.assertEqual(len(pr.payments), 0)

		pr.from_invoice_date = pr.from_payment_date = to_date
		pr.to_invoice_date = pr.to_payment_date = to_date

		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 0)

	def test_filter_invoice_limit(self):
		# check filter condition - invoice limit
		transaction_date = nowdate()
		rate = 100
		invoices = []
		payments = []
		for _i in range(5):
			invoices.append(self.create_sales_invoice(qty=1, rate=rate, posting_date=transaction_date))
			pe = self.create_payment_entry(amount=rate, posting_date=transaction_date).save().submit()
			payments.append(pe)

		pr = self.create_payment_reconciliation()
		pr.from_invoice_date = pr.to_invoice_date = transaction_date
		pr.from_payment_date = pr.to_payment_date = transaction_date
		pr.invoice_limit = 2
		pr.payment_limit = 3
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.get("invoices")), 2)
		self.assertEqual(len(pr.get("payments")), 3)

	def test_payment_against_invoice(self):
		si = self.create_sales_invoice(qty=1, rate=200)
		pe = self.create_payment_entry(amount=55).save().submit()
		# second payment entry
		self.create_payment_entry(amount=35).save().submit()

		pr = self.create_payment_reconciliation()

		# reconcile multiple payments against invoice
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Difference amount should not be calculated for base currency accounts
		for row in pr.allocation:
			self.assertEqual(flt(row.get("difference_amount")), 0.0)

		pr.reconcile()

		si.reload()
		self.assertEqual(si.status, "Partly Paid")
		# check PR tool output post reconciliation
		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(pr.get("invoices")[0].get("outstanding_amount"), 110)
		self.assertEqual(pr.get("payments"), [])

		# cancel one PE
		pe.reload()
		pe.cancel()
		pr.get_unreconciled_entries()
		# check PR tool output
		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(len(pr.get("payments")), 0)
		self.assertEqual(pr.get("invoices")[0].get("outstanding_amount"), 165)

	def test_payment_against_journal(self):
		transaction_date = nowdate()

		sales = "Sales - _TC"
		amount = 921
		# debit debtors account to record an invoice
		je = self.create_journal_entry(self.debit_to, sales, amount, transaction_date)
		je.accounts[0].party_type = "Customer"
		je.accounts[0].party = self.customer
		je.save()
		je.submit()

		self.create_payment_entry(amount=amount, posting_date=transaction_date).save().submit()

		pr = self.create_payment_reconciliation()
		pr.minimum_invoice_amount = pr.maximum_invoice_amount = amount
		pr.from_invoice_date = pr.to_invoice_date = transaction_date
		pr.from_payment_date = pr.to_payment_date = transaction_date

		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Difference amount should not be calculated for base currency accounts
		for row in pr.allocation:
			self.assertEqual(flt(row.get("difference_amount")), 0.0)

		pr.reconcile()

		# check PR tool output
		self.assertEqual(len(pr.get("invoices")), 0)
		self.assertEqual(len(pr.get("payments")), 0)

	def test_payment_against_foreign_currency_journal(self):
		transaction_date = nowdate()

		self.supplier = "_Test Supplier USD"
		self.supplier2 = "_Test Another Supplier USD"
		amount = 100
		exc_rate1 = 80
		exc_rate2 = 83

		je = frappe.new_doc("Journal Entry")
		je.posting_date = transaction_date
		je.company = self.company
		je.user_remark = "test"
		je.multi_currency = 1
		je.set(
			"accounts",
			[
				{
					"account": self.creditors_usd,
					"party_type": "Supplier",
					"party": self.supplier,
					"exchange_rate": exc_rate1,
					"cost_center": self.cost_center,
					"credit": amount * exc_rate1,
					"credit_in_account_currency": amount,
				},
				{
					"account": self.creditors_usd,
					"party_type": "Supplier",
					"party": self.supplier2,
					"exchange_rate": exc_rate2,
					"cost_center": self.cost_center,
					"credit": amount * exc_rate2,
					"credit_in_account_currency": amount,
				},
				{
					"account": self.expense_account,
					"cost_center": self.cost_center,
					"debit": (amount * exc_rate1) + (amount * exc_rate2),
					"debit_in_account_currency": (amount * exc_rate1) + (amount * exc_rate2),
				},
			],
		)
		je.save().submit()

		pe = self.create_payment_entry(amount=amount, posting_date=transaction_date)
		pe.payment_type = "Pay"
		pe.party_type = "Supplier"
		pe.party = self.supplier
		pe.paid_to = self.creditors_usd
		pe.paid_from = self.cash
		pe.paid_amount = 8000
		pe.received_amount = 100
		pe.target_exchange_rate = exc_rate1
		pe.paid_to_account_currency = "USD"
		pe.save().submit()

		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.receivable_payable_account = self.creditors_usd
		pr.minimum_invoice_amount = pr.maximum_invoice_amount = amount
		pr.from_invoice_date = pr.to_invoice_date = transaction_date
		pr.from_payment_date = pr.to_payment_date = transaction_date

		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# There should no difference_amount as the Journal and Payment have same exchange rate -  'exc_rate1'
		for row in pr.allocation:
			self.assertEqual(flt(row.get("difference_amount")), 0.0)

		pr.reconcile()

		# check PR tool output
		self.assertEqual(len(pr.get("invoices")), 0)
		self.assertEqual(len(pr.get("payments")), 0)

		journals = frappe.db.get_all(
			"Journal Entry Account",
			filters={"reference_type": je.doctype, "reference_name": je.name, "docstatus": 1},
			fields=["parent"],
		)
		self.assertEqual([], journals)

	def test_journal_against_invoice(self):
		transaction_date = nowdate()
		amount = 100
		si = self.create_sales_invoice(qty=1, rate=amount, posting_date=transaction_date)

		# credit debtors account to record a payment
		je = self.create_journal_entry(self.bank, self.debit_to, amount, transaction_date)
		je.accounts[1].party_type = "Customer"
		je.accounts[1].party = self.customer
		je.save()
		je.submit()

		pr = self.create_payment_reconciliation()

		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Difference amount should not be calculated for base currency accounts
		for row in pr.allocation:
			self.assertEqual(flt(row.get("difference_amount")), 0.0)

		pr.reconcile()

		# assert outstanding
		si.reload()
		self.assertEqual(si.status, "Paid")
		self.assertEqual(si.outstanding_amount, 0)

		# check PR tool output
		self.assertEqual(len(pr.get("invoices")), 0)
		self.assertEqual(len(pr.get("payments")), 0)

	def test_journal_reconciliation_updates_payment_schedule(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_terms_template

		create_payment_terms_template()
		si = self.create_sales_invoice(qty=1, rate=100, do_not_submit=True)
		si.payment_terms_template = "Test Receivable Template"
		si.set("payment_schedule", [])
		si.save().submit()

		je = self.create_journal_entry(self.bank, self.debit_to, 90)
		je.accounts[1].party_type = "Customer"
		je.accounts[1].party = self.customer
		je.save().submit()

		pr = self.create_payment_reconciliation()
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices") if x.invoice_number == si.name]
		payments = [x.as_dict() for x in pr.get("payments") if x.reference_name == je.name]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		# earliest term is cleared first
		si.reload()
		self.assertEqual(si.outstanding_amount, 10)
		self.assertEqual([t.outstanding for t in si.payment_schedule], [0, 10])
		self.assertEqual([t.paid_amount for t in si.payment_schedule], [84.75, 5.25])

		unreconcile = frappe.get_doc(
			{
				"doctype": "Unreconcile Payment",
				"company": self.company,
				"voucher_type": je.doctype,
				"voucher_no": je.name,
			}
		)
		unreconcile.add_references()
		unreconcile.save().submit()

		si.reload()
		self.assertEqual(si.outstanding_amount, 100)
		self.assertEqual([t.outstanding for t in si.payment_schedule], [84.75, 15.25])
		self.assertEqual([t.paid_amount for t in si.payment_schedule], [0, 0])

	def make_invoice_with_terms(self, **kwargs):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_terms_template

		create_payment_terms_template()
		si = self.create_sales_invoice(do_not_submit=True, **kwargs)
		si.payment_terms_template = "Test Receivable Template"
		si.set("payment_schedule", [])
		return si.save().submit()

	def reconcile_invoice_with_journal(self, si):
		pr = self.create_payment_reconciliation()
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices") if x.invoice_number == si.name]
		payments = [x.as_dict() for x in pr.get("payments") if x.reference_type == "Journal Entry"]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

	def assert_schedule_matches_outstanding(self, si):
		si.reload()
		self.assertEqual(
			flt(sum(t.outstanding for t in si.payment_schedule), 2), flt(si.outstanding_amount, 2)
		)

	def test_cancelling_reconciled_journal_restores_payment_schedule(self):
		si = self.make_invoice_with_terms()
		je = self.create_journal_entry(self.bank, self.debit_to, 90)
		je.accounts[1].party_type = "Customer"
		je.accounts[1].party = self.customer
		je.save().submit()
		self.reconcile_invoice_with_journal(si)
		self.assert_schedule_matches_outstanding(si)

		je.reload().cancel()
		si.reload()
		self.assertEqual(si.outstanding_amount, 100)
		self.assertEqual([t.outstanding for t in si.payment_schedule], [84.75, 15.25])

	def test_credit_note_reconciliation_updates_payment_schedule(self):
		si = self.make_invoice_with_terms()
		cn = make_return_doc("Sales Invoice", si.name)
		cn.update_outstanding_for_self = 1
		cn.items[0].rate = 50
		cn.insert().submit()

		pr = self.create_payment_reconciliation()
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices") if x.invoice_number == si.name]
		payments = [x.as_dict() for x in pr.get("payments") if x.reference_name == cn.name]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		self.assert_schedule_matches_outstanding(si)
		self.assertEqual(si.outstanding_amount, 50)

	def assert_schedule_rows_valid(self, si):
		si.reload()
		for term in si.payment_schedule:
			self.assertGreaterEqual(term.outstanding, 0)
			self.assertGreaterEqual(term.paid_amount, 0)
			self.assertGreaterEqual(term.discounted_amount, 0)
			self.assertEqual(
				flt(term.paid_amount + term.discounted_amount + term.outstanding, 2),
				flt(term.payment_amount, 2),
			)

	def test_cancelling_journal_then_term_payment_keeps_schedule_rows_valid(self):
		si = self.make_invoice_with_terms()
		je = self.create_journal_entry(self.bank, self.debit_to, 90)
		je.accounts[1].party_type = "Customer"
		je.accounts[1].party = self.customer
		je.save().submit()
		self.reconcile_invoice_with_journal(si)

		pe = get_payment_entry(si.doctype, si.name)
		pe.save().submit()
		self.assert_schedule_rows_valid(si)

		# the schedule does not know which terms the journal paid, so the split can be approximate here
		je.reload().cancel()
		self.assert_schedule_matches_outstanding(si)
		self.assert_schedule_rows_valid(si)

		pe.reload().cancel()
		self.assert_schedule_rows_valid(si)
		self.assertEqual([t.outstanding for t in si.payment_schedule], [84.75, 15.25])
		self.assertEqual([t.paid_amount for t in si.payment_schedule], [0, 0])

	def make_invoice_with_discounted_second_term(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_term

		for term in ("_Test Term Without Discount", "_Test Term With Discount"):
			create_payment_term(term)
		if not frappe.db.exists("Payment Terms Template", "_Test Template With Discount On Second Term"):
			frappe.get_doc(
				{
					"doctype": "Payment Terms Template",
					"template_name": "_Test Template With Discount On Second Term",
					"allocate_payment_based_on_payment_terms": 1,
					"terms": [
						{
							"payment_term": "_Test Term Without Discount",
							"invoice_portion": 50,
							"due_date_based_on": "Day(s) after invoice date",
							"credit_days": 15,
						},
						{
							"payment_term": "_Test Term With Discount",
							"invoice_portion": 50,
							"due_date_based_on": "Day(s) after invoice date",
							"credit_days": 45,
							"discount_type": "Percentage",
							"discount": 10,
							"discount_validity_based_on": "Day(s) after invoice date",
							"discount_validity": 30,
						},
					],
				}
			).insert()
		set_default_account(self.company, PAYMENT_DISCOUNT, "Write Off - _TC")

		si = self.create_sales_invoice(rate=200, do_not_submit=True)
		si.payment_terms_template = "_Test Template With Discount On Second Term"
		si.set("payment_schedule", [])
		si.save().submit()
		return si

	def test_unreconciling_discounted_payment_restores_payment_schedule(self):
		si = self.make_invoice_with_discounted_second_term()
		pe = get_payment_entry(si.doctype, si.name)
		pe.save().submit()
		si.reload()
		self.assertEqual(si.outstanding_amount, 0)
		self.assertEqual([t.discounted_amount for t in si.payment_schedule], [0, 20])

		unreconcile = frappe.get_doc(
			{
				"doctype": "Unreconcile Payment",
				"company": self.company,
				"voucher_type": pe.doctype,
				"voucher_no": pe.name,
			}
		)
		unreconcile.add_references()
		unreconcile.save().submit()

		self.assert_schedule_matches_outstanding(si)
		self.assert_schedule_rows_valid(si)
		self.assertEqual(si.outstanding_amount, 200)
		self.assertEqual([t.outstanding for t in si.payment_schedule], [100, 100])
		self.assertEqual([t.paid_amount for t in si.payment_schedule], [0, 0])
		self.assertEqual([t.discounted_amount for t in si.payment_schedule], [0, 0])

		# the invoice can be paid in full again
		pe = get_payment_entry(si.doctype, si.name)
		pe.save().submit()
		self.assert_schedule_matches_outstanding(si)
		self.assertEqual(si.outstanding_amount, 0)

	def test_cancelling_journal_then_discounted_term_payment_keeps_schedule_rows_valid(self):
		si = self.make_invoice_with_discounted_second_term()

		je = self.create_journal_entry(self.bank, self.debit_to, 100)
		je.accounts[1].party_type = "Customer"
		je.accounts[1].party = self.customer
		je.save().submit()
		self.reconcile_invoice_with_journal(si)

		# pays the second term with a discount
		pe = get_payment_entry(si.doctype, si.name)
		pe.save().submit()
		self.assert_schedule_rows_valid(si)

		je.reload().cancel()
		self.assert_schedule_matches_outstanding(si)
		self.assert_schedule_rows_valid(si)

		pe.reload().cancel()
		self.assert_schedule_rows_valid(si)
		self.assertEqual([t.outstanding for t in si.payment_schedule], [100, 100])
		self.assertEqual([t.discounted_amount for t in si.payment_schedule], [0, 0])

	def test_journal_reconciliation_after_partial_payment_against_first_term(self):
		si = self.make_invoice_with_terms()
		pe = get_payment_entry(si.doctype, si.name, party_amount=50)
		pe.references = pe.references[:1]
		pe.references[0].allocated_amount = 50
		pe.save().submit()
		self.assert_schedule_matches_outstanding(si)

		je = self.create_journal_entry(self.bank, self.debit_to, 20)
		je.accounts[1].party_type = "Customer"
		je.accounts[1].party = self.customer
		je.save().submit()
		self.reconcile_invoice_with_journal(si)
		self.assert_schedule_matches_outstanding(si)
		self.assertEqual(si.outstanding_amount, 30)

		pe.reload().cancel()
		self.assert_schedule_matches_outstanding(si)
		self.assertEqual(si.outstanding_amount, 80)

	def test_foreign_currency_reconciliation_keeps_base_amounts_of_payment_schedule(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_terms_template

		create_payment_terms_template()
		si = self.create_sales_invoice(do_not_save=True, do_not_submit=True)
		si.customer, si.currency, si.conversion_rate = self.customer_usd, "USD", 80
		si.debit_to = self.debtors_usd
		si.payment_terms_template = "Test Receivable Template"
		si.set("payment_schedule", [])
		si.save().submit()

		schedule_before = [frappe._dict(t.as_dict()) for t in si.payment_schedule]
		je = self.create_journal_entry(self.bank, self.debtors_usd, 100, nowdate())
		je.multi_currency = 1
		je.accounts[0].update({"exchange_rate": 1, "debit_in_account_currency": 7200, "debit": 7200})
		je.accounts[0].update({"credit_in_account_currency": 0, "credit": 0})
		je.accounts[1].update({"party_type": "Customer", "party": self.customer_usd, "exchange_rate": 80})
		je.accounts[1].update({"credit_in_account_currency": 90, "credit": 7200, "debit": 0})
		je.accounts[1].debit_in_account_currency = 0
		je.save().submit()

		pr = self.create_payment_reconciliation()
		pr.party, pr.receivable_payable_account = self.customer_usd, self.debtors_usd
		pr.get_unreconciled_entries()
		pr.allocate_entries(
			frappe._dict(
				{
					"invoices": [x.as_dict() for x in pr.get("invoices")],
					"payments": [x.as_dict() for x in pr.get("payments")],
				}
			)
		)
		pr.reconcile()

		si.reload()
		self.assertEqual(si.outstanding_amount, 10)
		for before, term in zip(schedule_before, si.payment_schedule, strict=True):
			# the company-currency amounts move by the transaction-currency change times the rate
			change = before.outstanding - term.outstanding
			self.assertEqual(flt(before.base_outstanding - term.base_outstanding, 2), flt(change * 80, 2))
			self.assertEqual(flt(term.base_paid_amount, 2), flt(term.paid_amount * 80, 2))

	def test_foreign_currency_journal_reconciliation_updates_payment_schedule(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_terms_template

		self.setup_split_exchange_accounts()
		create_payment_terms_template()
		si = self.create_sales_invoice(do_not_save=True, do_not_submit=True)
		si.customer, si.currency, si.conversion_rate = self.customer_usd, "USD", 80
		si.debit_to = self.debtors_usd
		si.payment_terms_template = "Test Receivable Template"
		si.set("payment_schedule", [])
		si.save().submit()
		self.create_foreign_currency_journal_payment(self.debtors_usd, 85)

		pr = self.create_payment_reconciliation()
		pr.party = self.customer_usd
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()
		pr.allocate_entries(
			frappe._dict(
				{
					"invoices": [x.as_dict() for x in pr.get("invoices")],
					"payments": [x.as_dict() for x in pr.get("payments")],
				}
			)
		)
		pr.reconcile()

		self.assert_schedule_matches_outstanding(si)
		self.assertEqual(si.outstanding_amount, 0)

	def test_negative_debit_or_credit_journal_against_invoice(self):
		transaction_date = nowdate()
		amount = 100
		si = self.create_sales_invoice(qty=1, rate=amount, posting_date=transaction_date)

		# credit debtors account to record a payment
		je = self.create_journal_entry(self.bank, self.debit_to, amount, transaction_date)
		je.accounts[1].party_type = "Customer"
		je.accounts[1].party = self.customer
		je.accounts[1].credit_in_account_currency = 0
		je.accounts[1].debit_in_account_currency = -1 * amount
		je.save()
		je.submit()

		pr = self.create_payment_reconciliation()

		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Difference amount should not be calculated for base currency accounts
		for row in pr.allocation:
			self.assertEqual(flt(row.get("difference_amount")), 0.0)

		pr.reconcile()

		# assert outstanding
		si.reload()
		self.assertEqual(si.status, "Paid")
		self.assertEqual(si.outstanding_amount, 0)

		# check PR tool output
		self.assertEqual(len(pr.get("invoices")), 0)
		self.assertEqual(len(pr.get("payments")), 0)

	def test_employee_journals_use_selected_account_type(self):
		gain_account, loss_account = self.setup_split_exchange_accounts()
		cases = (
			(self.debit_to, 7500, 1, 1, None),
			(self.creditors, -7500, 1, 1, None),
			(self.debtors_usd, 7500, 80, 85, gain_account),
			(self.debtors_usd, 7500, 85, 80, loss_account),
			(self.creditors_usd, -7500, 80, 85, loss_account),
			(self.creditors_usd, -7500, 85, 80, gain_account),
		)

		for index, (account, amount, invoice_rate, payment_rate, difference_account) in enumerate(cases):
			with self.subTest(account=account, invoice_rate=invoice_rate, payment_rate=payment_rate):
				employee = make_employee(
					f"test_payment_reconciliation_employee_{index}@example.com", company=self.company
				)
				invoice = self.create_employee_journal_entry(account, employee, amount, invoice_rate)
				invoice.insert().submit()

				pr = frappe.new_doc("Payment Reconciliation")
				pr.company = self.company
				pr.party_type = "Employee"
				pr.party = employee
				pr.receivable_payable_account = account
				pr.get_unreconciled_entries()
				self.assertEqual(
					[(row.invoice_number, row.outstanding_amount) for row in pr.invoices],
					[(invoice.name, 7500)],
				)
				self.assertFalse(pr.payments)

				settlement = self.create_employee_journal_entry(account, employee, -amount, invoice_rate)
				settlement.accounts[0].reference_type = "Journal Entry"
				settlement.accounts[0].reference_name = invoice.name
				settlement.insert().submit()
				pr.get_unreconciled_entries()
				self.assertFalse(pr.invoices)
				self.assertFalse(pr.payments)

				settlement.cancel()
				pr.get_unreconciled_entries()
				self.assertEqual(pr.invoices[0].outstanding_amount, 7500)
				self.assertFalse(pr.payments)

				payment = self.create_employee_journal_entry(account, employee, -amount / 3, payment_rate)
				payment.insert().submit()
				pr.get_unreconciled_entries()
				self.assertEqual(
					[(row.reference_name, row.amount) for row in pr.payments], [(payment.name, 2500)]
				)
				pr.allocate_entries(
					{
						"invoices": [row.as_dict() for row in pr.invoices],
						"payments": [row.as_dict() for row in pr.payments],
					}
				)
				self.assertEqual(pr.allocation[0].difference_amount, 2500 * (payment_rate - invoice_rate))
				if difference_account:
					self.assertEqual(pr.allocation[0].difference_account, difference_account)
				pr.reconcile()
				self.assertEqual(pr.invoices[0].outstanding_amount, 5000)
				self.assertFalse(pr.payments)
				party_gl_entries = frappe.get_all(
					"GL Entry",
					filters={
						"account": account,
						"party_type": "Employee",
						"party": employee,
						"is_cancelled": 0,
					},
					fields=["debit", "credit"],
				)
				self.assertEqual(
					sum(row.debit - row.credit for row in party_gl_entries),
					(amount - amount / 3) * invoice_rate,
				)
				self.assertEqual(
					frappe.db.get_value(
						"Payment Ledger Entry",
						{"account": account, "party_type": "Employee", "party": employee, "delinked": 0},
						[{"SUM": "amount_in_account_currency"}],
					),
					5000,
				)

				payment.reload().cancel()
				pr.get_unreconciled_entries()
				self.assertEqual(pr.invoices[0].outstanding_amount, 7500)
				self.assertFalse(pr.payments)
				party_gl_entries = frappe.get_all(
					"GL Entry",
					filters={
						"account": account,
						"party_type": "Employee",
						"party": employee,
						"is_cancelled": 0,
					},
					fields=["debit", "credit"],
				)
				self.assertEqual(
					sum(row.debit - row.credit for row in party_gl_entries),
					amount * invoice_rate,
				)

	def test_journal_against_journal(self):
		transaction_date = nowdate()
		sales = "Sales - _TC"
		amount = 100

		# debit debtors account to simulate a invoice
		je1 = self.create_journal_entry(self.debit_to, sales, amount, transaction_date)
		je1.accounts[0].party_type = "Customer"
		je1.accounts[0].party = self.customer
		je1.save()
		je1.submit()

		# credit debtors account to simulate a payment
		je2 = self.create_journal_entry(self.bank, self.debit_to, amount, transaction_date)
		je2.accounts[1].party_type = "Customer"
		je2.accounts[1].party = self.customer
		je2.save()
		je2.submit()

		pr = self.create_payment_reconciliation()

		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Difference amount should not be calculated for base currency accounts
		for row in pr.allocation:
			self.assertEqual(flt(row.get("difference_amount")), 0.0)

		pr.reconcile()

		self.assertEqual(pr.get("invoices"), [])
		self.assertEqual(pr.get("payments"), [])

	def test_cr_note_against_invoice(self):
		transaction_date = nowdate()
		amount = 100

		si = self.create_sales_invoice(qty=1, rate=amount, posting_date=transaction_date)

		cr_note = self.create_sales_invoice(
			qty=-1, rate=amount, posting_date=transaction_date, do_not_save=True, do_not_submit=True
		)
		cr_note.is_return = 1
		cr_note = cr_note.save().submit()

		pr = self.create_payment_reconciliation()

		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Cr Note and Invoice are of the same currency. There shouldn't any difference amount.
		for row in pr.allocation:
			self.assertEqual(flt(row.get("difference_amount")), 0.0)

		pr.reconcile()

		pr.get_unreconciled_entries()
		# check reconciliation tool output
		# reconciled invoice and credit note shouldn't show up in selection
		self.assertEqual(pr.get("invoices"), [])
		self.assertEqual(pr.get("payments"), [])

		# assert outstanding
		si.reload()
		self.assertEqual(si.status, "Paid")
		self.assertEqual(si.outstanding_amount, 0)

	def test_invoice_status_after_cr_note_cancellation(self):
		# This test case is made after the 'always standalone Credit/Debit notes' feature is introduced
		transaction_date = nowdate()
		amount = 100

		si = self.create_sales_invoice(qty=1, rate=amount, posting_date=transaction_date)

		cr_note = self.create_sales_invoice(
			qty=-1, rate=amount, posting_date=transaction_date, do_not_save=True, do_not_submit=True
		)
		cr_note.is_return = 1
		cr_note.return_against = si.name
		cr_note = cr_note.save().submit()

		pr = self.create_payment_reconciliation()

		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		pr.get_unreconciled_entries()
		self.assertEqual(pr.get("invoices"), [])
		self.assertEqual(pr.get("payments"), [])

		journals = frappe.db.get_all(
			"Journal Entry",
			filters={
				"is_system_generated": 1,
				"docstatus": 1,
				"voucher_type": "Credit Note",
				"reference_type": si.doctype,
				"reference_name": si.name,
			},
			pluck="name",
		)
		self.assertEqual(len(journals), 1)

		# assert status and outstanding
		si.reload()
		self.assertEqual(si.status, "Credit Note Issued")
		self.assertEqual(si.outstanding_amount, 0)

		cr_note.reload()
		cr_note.cancel()
		# 'Credit Note' Journal should be auto cancelled
		journals = frappe.db.get_all(
			"Journal Entry",
			filters={
				"is_system_generated": 1,
				"docstatus": 1,
				"voucher_type": "Credit Note",
				"reference_type": si.doctype,
				"reference_name": si.name,
			},
			pluck="name",
		)
		self.assertEqual(len(journals), 0)
		# assert status and outstanding
		si.reload()
		self.assertEqual(si.status, "Unpaid")
		self.assertEqual(si.outstanding_amount, 100)

	def test_cr_note_partial_against_invoice(self):
		transaction_date = nowdate()
		amount = 100
		allocated_amount = 80

		si = self.create_sales_invoice(qty=1, rate=amount, posting_date=transaction_date)

		cr_note = self.create_sales_invoice(
			qty=-1, rate=amount, posting_date=transaction_date, do_not_save=True, do_not_submit=True
		)
		cr_note.is_return = 1
		cr_note = cr_note.save().submit()

		pr = self.create_payment_reconciliation()

		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.allocation[0].allocated_amount = allocated_amount

		# Cr Note and Invoice are of the same currency. There shouldn't any difference amount.
		for row in pr.allocation:
			self.assertEqual(flt(row.get("difference_amount")), 0.0)

		pr.reconcile()

		# assert outstanding
		si.reload()
		self.assertEqual(si.status, "Partly Paid")
		self.assertEqual(si.outstanding_amount, 20)

		pr.get_unreconciled_entries()
		# check reconciliation tool output
		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(len(pr.get("payments")), 1)
		self.assertEqual(pr.get("invoices")[0].outstanding_amount, 20)
		self.assertEqual(pr.get("payments")[0].amount, 20)

	def test_pr_output_foreign_currency_and_amount(self):
		# test for currency and amount invoices and payments
		transaction_date = nowdate()
		# In USD
		amount = 100
		exchange_rate = 80

		si = self.create_sales_invoice(
			qty=1, rate=amount, posting_date=transaction_date, do_not_save=True, do_not_submit=True
		)
		si.customer = self.customer_usd
		si.currency = "USD"
		si.conversion_rate = exchange_rate
		si.debit_to = self.debtors_usd
		si = si.save().submit()

		cr_note = self.create_sales_invoice(
			qty=-1, rate=amount, posting_date=transaction_date, do_not_save=True, do_not_submit=True
		)
		cr_note.customer = self.customer_usd
		cr_note.is_return = 1
		cr_note.currency = "USD"
		cr_note.conversion_rate = exchange_rate
		cr_note.debit_to = self.debtors_usd
		cr_note = cr_note.save().submit()

		pr = self.create_payment_reconciliation()
		pr.party = self.customer_usd
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)

		self.assertEqual(pr.invoices[0].amount, amount)
		self.assertEqual(pr.invoices[0].currency, "USD")
		self.assertEqual(pr.payments[0].amount, amount)
		self.assertEqual(pr.payments[0].currency, "USD")

		cr_note.cancel()

		pay = self.create_payment_entry(
			amount=amount, posting_date=transaction_date, customer=self.customer_usd
		)
		pay.paid_from = self.debtors_usd
		pay.paid_from_account_currency = "USD"
		pay.source_exchange_rate = exchange_rate
		pay.received_amount = exchange_rate * amount
		pay = pay.save().submit()

		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)
		self.assertEqual(pr.payments[0].amount, amount)
		self.assertEqual(pr.payments[0].currency, "USD")

	def test_exchange_gain_for_order_advance_and_unallocated_payment_on_one_invoice(self):
		so = make_sales_order(customer=self.customer_usd, currency="USD", qty=1, rate=200, do_not_save=True)
		so.conversion_rate = 85
		so.save().submit()

		pay = self.create_payment_entry(amount=200, customer=self.customer_usd)
		pay.paid_from = self.debtors_usd
		pay.paid_from_account_currency = "USD"
		pay.source_exchange_rate = 85
		pay.received_amount = 17000
		pay.append(
			"references",
			{"reference_doctype": "Sales Order", "reference_name": so.name, "allocated_amount": 100},
		)
		pay.save().submit()

		si = self.create_sales_invoice(qty=1, rate=200, do_not_save=True, do_not_submit=True)
		si.customer = self.customer_usd
		si.currency = "USD"
		si.conversion_rate = 80
		si.debit_to = self.debtors_usd
		si.save().submit()

		pr = self.create_payment_reconciliation()
		pr.party = self.customer_usd
		pr.receivable_payable_account = self.debtors_usd
		# the order advance first, then the unallocated part of the same payment
		for is_order_advance in (True, False):
			pr.get_unreconciled_entries()
			payments = [p.as_dict() for p in pr.payments if bool(p.reference_row) == is_order_advance]
			invoices = [x.as_dict() for x in pr.invoices if x.invoice_number == si.name]
			pr.allocate_entries(frappe._dict({"payments": payments, "invoices": invoices}))
			pr.reconcile()

		ple = frappe.qb.DocType("Payment Ledger Entry")
		balance = (
			frappe.qb.from_(ple)
			.select(Sum(ple.amount), Sum(ple.amount_in_account_currency))
			.where(
				(ple.delinked == 0)
				& (ple.against_voucher_type == "Sales Invoice")
				& (ple.against_voucher_no == si.name)
			)
		).run()[0]
		self.assertEqual(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"), 0)
		self.assertEqual([flt(x) for x in balance], [0, 0])

	def test_exchange_gain_of_booked_invoice_row_not_rebooked_after_order_advance_reconciliation(self):
		so = make_sales_order(customer=self.customer_usd, currency="USD", qty=1, rate=100, do_not_save=True)
		so.conversion_rate = 85
		so.save().submit()

		invoices = []
		for _i in range(2):
			si = self.create_sales_invoice(qty=1, rate=100, do_not_save=True, do_not_submit=True)
			si.customer = self.customer_usd
			si.currency = "USD"
			si.conversion_rate = 80
			si.debit_to = self.debtors_usd
			invoices.append(si.save().submit().name)

		# the order row comes before the invoice row, whose gain is booked on submit
		pay = self.create_payment_entry(amount=200, customer=self.customer_usd)
		pay.paid_from = self.debtors_usd
		pay.paid_from_account_currency = "USD"
		pay.source_exchange_rate = 85
		pay.received_amount = 17000
		pay.append(
			"references",
			{"reference_doctype": "Sales Order", "reference_name": so.name, "allocated_amount": 100},
		)
		pay.append(
			"references",
			{"reference_doctype": "Sales Invoice", "reference_name": invoices[0], "allocated_amount": 100},
		)
		pay.save().submit()

		pr = self.create_payment_reconciliation()
		pr.party = self.customer_usd
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()
		payments = [p.as_dict() for p in pr.payments if p.reference_row]
		pr.allocate_entries(
			frappe._dict(
				{
					"payments": payments,
					"invoices": [x.as_dict() for x in pr.invoices if x.invoice_number == invoices[1]],
				}
			)
		)
		pr.reconcile()

		pay.reload()
		self.assertEqual(
			[(row.idx, row.reference_name) for row in pay.references],
			[(2, invoices[0]), (3, invoices[1])],
		)
		for invoice in invoices:
			gain_journals = frappe.get_all(
				"Journal Entry",
				filters=[
					["voucher_type", "=", "Exchange Gain Or Loss"],
					["docstatus", "=", 1],
					["Journal Entry Account", "reference_name", "=", invoice],
				],
				pluck="name",
				distinct=True,
			)
			self.assertEqual(len(gain_journals), 1)

	def test_difference_amount_via_journal_entry(self):
		# Make Sale Invoice
		si = self.create_sales_invoice(
			qty=1, rate=100, posting_date=nowdate(), do_not_save=True, do_not_submit=True
		)
		si.customer = self.customer_usd
		si.currency = "USD"
		si.conversion_rate = 85
		si.debit_to = self.debtors_usd
		si.save().submit()

		# Make payment using Journal Entry
		je1 = self.create_journal_entry("HDFC - _TC", self.debtors_usd, 100, nowdate())
		je1.multi_currency = 1
		je1.accounts[0].exchange_rate = 1
		je1.accounts[0].credit_in_account_currency = 0
		je1.accounts[0].credit = 0
		je1.accounts[0].debit_in_account_currency = 8000
		je1.accounts[0].debit = 8000
		je1.accounts[1].party_type = "Customer"
		je1.accounts[1].party = self.customer_usd
		je1.accounts[1].exchange_rate = 80
		je1.accounts[1].credit_in_account_currency = 100
		je1.accounts[1].credit = 8000
		je1.accounts[1].debit_in_account_currency = 0
		je1.accounts[1].debit = 0
		je1.save()
		je1.submit()

		je2 = self.create_journal_entry("HDFC - _TC", self.debtors_usd, 200, nowdate())
		je2.multi_currency = 1
		je2.accounts[0].exchange_rate = 1
		je2.accounts[0].credit_in_account_currency = 0
		je2.accounts[0].credit = 0
		je2.accounts[0].debit_in_account_currency = 16000
		je2.accounts[0].debit = 16000
		je2.accounts[1].party_type = "Customer"
		je2.accounts[1].party = self.customer_usd
		je2.accounts[1].exchange_rate = 80
		je2.accounts[1].credit_in_account_currency = 200
		je1.accounts[1].credit = 16000
		je1.accounts[1].debit_in_account_currency = 0
		je1.accounts[1].debit = 0
		je2.save()
		je2.submit()

		pr = self.create_payment_reconciliation()
		pr.party = self.customer_usd
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 2)

		# Test exact payment allocation
		invoices = [x.as_dict() for x in pr.invoices]
		payments = [pr.payments[0].as_dict()]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertEqual(pr.allocation[0].allocated_amount, 100)
		self.assertEqual(pr.allocation[0].difference_amount, -500)

		# Test partial payment allocation (with excess payment entry)
		pr.set("allocation", [])
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.invoices]
		payments = [pr.payments[1].as_dict()]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.allocation[0].difference_account = "Exchange Gain/Loss - _TC"

		self.assertEqual(pr.allocation[0].allocated_amount, 100)
		self.assertEqual(pr.allocation[0].difference_amount, -500)

		# Check if difference journal entry gets generated for difference amount after reconciliation
		pr.reconcile()
		total_credit_amount = frappe.db.get_all(
			"Journal Entry Account",
			{"account": self.debtors_usd, "docstatus": 1, "reference_name": si.name},
			[{"SUM": "credit", "as": "amount"}],
			group_by="reference_name",
		)[0].amount

		# total credit includes the exchange gain/loss amount
		self.assertEqual(flt(total_credit_amount, 2), 8500)

		jea_parent = frappe.db.get_all(
			"Journal Entry Account",
			filters={"account": self.debtors_usd, "docstatus": 1, "reference_name": si.name, "credit": 500},
			fields=["parent"],
		)[0]
		self.assertEqual(
			frappe.db.get_value("Journal Entry", jea_parent.parent, "voucher_type"), "Exchange Gain Or Loss"
		)

	def test_exchange_gain_loss_split_default_account(self):
		gain_account, loss_account = self.setup_split_exchange_accounts()

		self.create_foreign_currency_sales_invoice(conversion_rate=80)
		self.create_foreign_currency_journal_payment(self.debtors_usd, exchange_rate=85)

		pr = self.create_payment_reconciliation()
		pr.party = self.customer_usd
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()

		invoices = [x.as_dict() for x in pr.invoices]
		payments = [x.as_dict() for x in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertEqual(pr.allocation[0].difference_amount, 500)
		self.assertEqual(pr.allocation[0].difference_account, gain_account)
		pr.reconcile()

		self.create_foreign_currency_sales_invoice(conversion_rate=85)
		self.create_foreign_currency_journal_payment(self.debtors_usd, exchange_rate=80)

		pr = self.create_payment_reconciliation()
		pr.party = self.customer_usd
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()

		invoices = [x.as_dict() for x in pr.invoices]
		payments = [x.as_dict() for x in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertEqual(pr.allocation[0].difference_amount, -500)
		self.assertEqual(pr.allocation[0].difference_account, loss_account)

	def test_payment_reconciliation_difference_account_override(self):
		_, loss_account = self.setup_split_exchange_accounts()
		override_account = create_account(
			account_name="_Test PR Override Exchange Account",
			parent_account="Indirect Expenses - _TC",
			company=self.company,
		)

		for make_payment in (
			self.create_foreign_currency_journal_payment,
			self.create_foreign_currency_payment_entry,
		):
			with self.subTest(payment=make_payment.__name__):
				self.assert_difference_account_override(make_payment, loss_account, override_account)

	def assert_difference_account_override(self, make_payment, loss_account, override_account):
		si = self.create_foreign_currency_sales_invoice(conversion_rate=85)
		make_payment(self.debtors_usd, exchange_rate=80)

		pr = self.create_payment_reconciliation()
		pr.party = self.customer_usd
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()

		invoices = [x.as_dict() for x in pr.invoices]
		payments = [x.as_dict() for x in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Default, computed from the split company fields, is pre-filled onto the row...
		self.assertEqual(pr.allocation[0].difference_amount, -500)
		self.assertEqual(pr.allocation[0].difference_account, loss_account)

		# ...but the user can override it in the "Select Difference Account" dialog before reconciling,
		# and that explicit choice must be what actually gets booked, not the computed default.
		pr.allocation[0].difference_account = override_account
		pr.reconcile()

		jea_parent = frappe.db.get_all(
			"Journal Entry Account",
			filters={"account": self.debtors_usd, "docstatus": 1, "reference_name": si.name, "credit": 500},
			fields=["parent"],
		)[0]
		self.assertEqual(
			frappe.db.get_value("Journal Entry", jea_parent.parent, "voucher_type"), "Exchange Gain Or Loss"
		)

		gain_loss_line_account = frappe.db.get_value(
			"Journal Entry Account",
			{"parent": jea_parent.parent, "account": ["!=", self.debtors_usd]},
			"account",
		)
		self.assertEqual(gain_loss_line_account, override_account)

	def test_difference_amount_via_negative_debit_or_credit_journal_entry(self):
		# Make Sale Invoice
		si = self.create_sales_invoice(
			qty=1, rate=100, posting_date=nowdate(), do_not_save=True, do_not_submit=True
		)
		si.customer = self.customer_usd
		si.currency = "USD"
		si.conversion_rate = 85
		si.debit_to = self.debtors_usd
		si.save().submit()

		# Make payment using Journal Entry
		je1 = self.create_journal_entry("HDFC - _TC", self.debtors_usd, 100, nowdate())
		je1.multi_currency = 1
		je1.accounts[0].exchange_rate = 1
		je1.accounts[0].credit_in_account_currency = -8000
		je1.accounts[0].credit = -8000
		je1.accounts[0].debit_in_account_currency = 0
		je1.accounts[0].debit = 0
		je1.accounts[1].party_type = "Customer"
		je1.accounts[1].party = self.customer_usd
		je1.accounts[1].exchange_rate = 80
		je1.accounts[1].credit_in_account_currency = 100
		je1.accounts[1].credit = 8000
		je1.accounts[1].debit_in_account_currency = 0
		je1.accounts[1].debit = 0
		je1.save()
		je1.submit()

		je2 = self.create_journal_entry("HDFC - _TC", self.debtors_usd, 200, nowdate())
		je2.multi_currency = 1
		je2.accounts[0].exchange_rate = 1
		je2.accounts[0].credit_in_account_currency = -16000
		je2.accounts[0].credit = -16000
		je2.accounts[0].debit_in_account_currency = 0
		je2.accounts[0].debit = 0
		je2.accounts[1].party_type = "Customer"
		je2.accounts[1].party = self.customer_usd
		je2.accounts[1].exchange_rate = 80
		je2.accounts[1].credit_in_account_currency = 200
		je1.accounts[1].credit = 16000
		je1.accounts[1].debit_in_account_currency = 0
		je1.accounts[1].debit = 0
		je2.save()
		je2.submit()

		pr = self.create_payment_reconciliation()
		pr.party = self.customer_usd
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 2)

		# Test exact payment allocation
		invoices = [x.as_dict() for x in pr.invoices]
		payments = [pr.payments[0].as_dict()]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertEqual(pr.allocation[0].allocated_amount, 100)
		self.assertEqual(pr.allocation[0].difference_amount, -500)

		# Test partial payment allocation (with excess payment entry)
		pr.set("allocation", [])
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.invoices]
		payments = [pr.payments[1].as_dict()]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.allocation[0].difference_account = "Exchange Gain/Loss - _TC"

		self.assertEqual(pr.allocation[0].allocated_amount, 100)
		self.assertEqual(pr.allocation[0].difference_amount, -500)

		# Check if difference journal entry gets generated for difference amount after reconciliation
		pr.reconcile()
		total_credit_amount = frappe.db.get_all(
			"Journal Entry Account",
			{"account": self.debtors_usd, "docstatus": 1, "reference_name": si.name},
			[{"SUM": "credit", "as": "amount"}],
			group_by="reference_name",
		)[0].amount

		# total credit includes the exchange gain/loss amount
		self.assertEqual(flt(total_credit_amount, 2), 8500)

		jea_parent = frappe.db.get_all(
			"Journal Entry Account",
			filters={"account": self.debtors_usd, "docstatus": 1, "reference_name": si.name, "credit": 500},
			fields=["parent"],
		)[0]
		self.assertEqual(
			frappe.db.get_value("Journal Entry", jea_parent.parent, "voucher_type"), "Exchange Gain Or Loss"
		)

	def test_difference_amount_via_payment_entry(self):
		# Make Sale Invoice
		si = self.create_sales_invoice(
			qty=1, rate=100, posting_date=nowdate(), do_not_save=True, do_not_submit=True
		)
		si.customer = self.customer_usd
		si.currency = "USD"
		si.conversion_rate = 85
		si.debit_to = self.debtors_usd
		si.save().submit()

		# Make payment using Payment Entry
		pe1 = create_payment_entry(
			company=self.company,
			payment_type="Receive",
			party_type="Customer",
			party=self.customer_usd,
			paid_from=self.debtors_usd,
			paid_to=self.bank,
			paid_amount=100,
		)

		pe1.source_exchange_rate = 80
		pe1.received_amount = 8000
		pe1.save()
		pe1.submit()

		pe2 = create_payment_entry(
			company=self.company,
			payment_type="Receive",
			party_type="Customer",
			party=self.customer_usd,
			paid_from=self.debtors_usd,
			paid_to=self.bank,
			paid_amount=200,
		)

		pe2.source_exchange_rate = 80
		pe2.received_amount = 16000
		pe2.save()
		pe2.submit()

		pr = self.create_payment_reconciliation()
		pr.party = self.customer_usd
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 2)

		invoices = [x.as_dict() for x in pr.invoices]
		payments = [pr.payments[0].as_dict()]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertEqual(pr.allocation[0].allocated_amount, 100)
		self.assertEqual(pr.allocation[0].difference_amount, -500)

		pr.set("allocation", [])
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.invoices]
		payments = [pr.payments[1].as_dict()]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertEqual(pr.allocation[0].allocated_amount, 100)
		self.assertEqual(pr.allocation[0].difference_amount, -500)

	def test_differing_cost_center_on_invoice_and_payment(self):
		"""
		Cost Center filter should not affect outstanding amount calculation
		"""

		si = self.create_sales_invoice(qty=1, rate=100, do_not_submit=True)
		si.cost_center = self.main_cc
		si.submit()
		pr = get_payment_entry(si.doctype, si.name)
		pr.cost_center = self.sub_cc
		pr = pr.save().submit()

		pr = self.create_payment_reconciliation()
		pr.cost_center = self.main_cc

		pr.get_unreconciled_entries()

		# check PR tool output
		self.assertEqual(len(pr.get("invoices")), 0)
		self.assertEqual(len(pr.get("payments")), 0)

	def test_cost_center_filter_on_vouchers(self):
		"""
		Test Cost Center filter is applied on Invoices, Payment Entries and Journals
		"""
		transaction_date = nowdate()
		rate = 100

		# 'Main - PR' Cost Center
		si1 = self.create_sales_invoice(qty=1, rate=rate, posting_date=transaction_date, do_not_submit=True)
		si1.cost_center = self.main_cc
		si1.submit()

		pe1 = self.create_payment_entry(posting_date=transaction_date, amount=rate)
		pe1.cost_center = self.main_cc
		pe1 = pe1.save().submit()

		je1 = self.create_journal_entry(self.bank, self.debit_to, 100, transaction_date)
		je1.accounts[0].cost_center = self.main_cc
		je1.accounts[1].cost_center = self.main_cc
		je1.accounts[1].party_type = "Customer"
		je1.accounts[1].party = self.customer
		je1 = je1.save().submit()

		# 'Sub - PR' Cost Center
		si2 = self.create_sales_invoice(qty=1, rate=rate, posting_date=transaction_date, do_not_submit=True)
		si2.cost_center = self.sub_cc
		si2.submit()

		pe2 = self.create_payment_entry(posting_date=transaction_date, amount=rate)
		pe2.cost_center = self.sub_cc
		pe2 = pe2.save().submit()

		je2 = self.create_journal_entry(self.bank, self.debit_to, 100, transaction_date)
		je2.accounts[0].cost_center = self.sub_cc
		je2.accounts[1].cost_center = self.sub_cc
		je2.accounts[1].party_type = "Customer"
		je2.accounts[1].party = self.customer
		je2 = je2.save().submit()

		pr = self.create_payment_reconciliation()
		pr.cost_center = self.main_cc

		pr.get_unreconciled_entries()

		# check PR tool output
		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(pr.get("invoices")[0].get("invoice_number"), si1.name)
		self.assertEqual(len(pr.get("payments")), 2)
		payment_vouchers = [x.get("reference_name") for x in pr.get("payments")]
		self.assertCountEqual(payment_vouchers, [pe1.name, je1.name])

		# Change cost center
		pr.cost_center = self.sub_cc

		pr.get_unreconciled_entries()

		# check PR tool output
		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(pr.get("invoices")[0].get("invoice_number"), si2.name)
		self.assertEqual(len(pr.get("payments")), 2)
		payment_vouchers = [x.get("reference_name") for x in pr.get("payments")]
		self.assertCountEqual(payment_vouchers, [je2.name, pe2.name])

	def test_user_permission_on_accounting_dimension_filters_vouchers(self):
		test_user = "test@example.com"
		permitted_ccs = ["_Test Cost Center - _TC", "_Test Cost Center 2 - _TC"]
		restricted_cc = "_Test Write Off Cost Center - _TC"
		transaction_date = nowdate()
		rate = 100

		def make_invoice(cost_center):
			si = self.create_sales_invoice(
				qty=1, rate=rate, posting_date=transaction_date, do_not_submit=True
			)
			si.cost_center = cost_center
			for row in si.items:
				row.cost_center = cost_center
			return si.submit()

		def make_payment(cost_center):
			pe = self.create_payment_entry(posting_date=transaction_date, amount=rate)
			pe.cost_center = cost_center
			return pe.save().submit()

		def make_journal(cost_center):
			je = self.create_journal_entry(
				self.bank, self.debit_to, 100, transaction_date, cost_center=cost_center
			)
			je.accounts[1].party_type = "Customer"
			je.accounts[1].party = self.customer
			return je.save().submit()

		# Vouchers tagged with the two permitted cost centers
		si_allowed = make_invoice(permitted_ccs[0])
		pe_allowed = make_payment(permitted_ccs[1])
		je_allowed = make_journal(permitted_ccs[0])

		# Vouchers tagged with the restricted cost center
		si_restricted = make_invoice(restricted_cc)
		pe_restricted = make_payment(restricted_cc)
		je_restricted = make_journal(restricted_cc)

		# Payment entry with a BLANK cost center
		pe_blank = make_payment(None)

		for cc in permitted_ccs:
			frappe.permissions.add_user_permission("Cost Center", cc, test_user)

		# Without strict user permissions
		frappe.db.set_single_value("System Settings", "apply_strict_user_permissions", 0)
		with self.set_user(test_user):
			pr = self.create_payment_reconciliation()
			pr.get_unreconciled_entries()

		invoice_numbers = [x.get("invoice_number") for x in pr.get("invoices")]
		payment_vouchers = [x.get("reference_name") for x in pr.get("payments")]
		self.assertIn(si_allowed.name, invoice_numbers)
		self.assertIn(pe_allowed.name, payment_vouchers)
		self.assertIn(je_allowed.name, payment_vouchers)
		self.assertIn(pe_blank.name, payment_vouchers)
		self.assertNotIn(si_restricted.name, invoice_numbers)
		self.assertNotIn(pe_restricted.name, payment_vouchers)
		self.assertNotIn(je_restricted.name, payment_vouchers)

		# With strict user permissions
		frappe.db.set_single_value("System Settings", "apply_strict_user_permissions", 1)
		with self.set_user(test_user):
			pr = self.create_payment_reconciliation()
			pr.get_unreconciled_entries()

		invoice_numbers = [x.get("invoice_number") for x in pr.get("invoices")]
		payment_vouchers = [x.get("reference_name") for x in pr.get("payments")]
		self.assertIn(si_allowed.name, invoice_numbers)
		self.assertIn(pe_allowed.name, payment_vouchers)
		self.assertIn(je_allowed.name, payment_vouchers)
		self.assertNotIn(pe_blank.name, payment_vouchers)
		self.assertNotIn(si_restricted.name, invoice_numbers)
		self.assertNotIn(pe_restricted.name, payment_vouchers)
		self.assertNotIn(je_restricted.name, payment_vouchers)

		# with restricted dimension as a filter
		with self.set_user(test_user):
			pr = self.create_payment_reconciliation()
			pr.cost_center = restricted_cc
			self.assertRaises(frappe.PermissionError, pr.get_unreconciled_entries)

		for cc in permitted_ccs:
			frappe.permissions.remove_user_permission("Cost Center", cc, test_user)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{
			"allow_multi_currency_invoices_against_single_party_account": 1,
		},
	)
	def test_no_difference_amount_for_base_currency_accounts(self):
		# Make Sale Invoice
		si = self.create_sales_invoice(
			qty=1, rate=1, posting_date=nowdate(), do_not_save=True, do_not_submit=True
		)
		si.customer = self.customer
		si.currency = "USD"
		si.conversion_rate = 85
		si.debit_to = self.debit_to
		si.save().submit()

		# Make payment using Payment Entry
		pe1 = create_payment_entry(
			company=self.company,
			payment_type="Receive",
			party_type="Customer",
			party=self.customer,
			paid_from=self.debit_to,
			paid_to=self.bank,
			paid_amount=100,
		)

		pe1.save()
		pe1.submit()

		pr = self.create_payment_reconciliation()
		pr.party = self.customer
		pr.receivable_payable_account = self.debit_to
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)

		invoices = [x.as_dict() for x in pr.invoices]
		payments = [pr.payments[0].as_dict()]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertEqual(pr.allocation[0].allocated_amount, 85)
		self.assertEqual(pr.allocation[0].difference_amount, 0)

		pr.reconcile()
		si.reload()
		self.assertEqual(si.outstanding_amount, 0)
		# No Exchange Gain/Loss journal should be generated
		exc_gain_loss_journals = frappe.db.get_all(
			"Journal Entry Account",
			filters={"reference_type": si.doctype, "reference_name": si.name, "docstatus": 1},
			fields=["parent"],
		)
		self.assertEqual(exc_gain_loss_journals, [])

	def test_reconciliation_purchase_invoice_against_return(self):
		self.supplier = "_Test Supplier USD"
		pi = self.create_purchase_invoice(qty=5, rate=50, do_not_submit=True)
		pi.supplier = self.supplier
		pi.currency = "USD"
		pi.conversion_rate = 50
		pi.credit_to = self.creditors_usd
		pi.save().submit()

		pi_return = frappe.get_doc(pi.as_dict())
		pi_return.name = None
		pi_return.docstatus = 0
		pi_return.is_return = 1
		pi_return.conversion_rate = 80
		pi_return.items[0].qty = -pi_return.items[0].qty
		pi_return.submit()

		pr = frappe.get_doc("Payment Reconciliation")
		pr.company = self.company
		pr.party_type = "Supplier"
		pr.party = self.supplier
		pr.receivable_payable_account = self.creditors_usd
		pr.from_invoice_date = pr.to_invoice_date = pr.from_payment_date = pr.to_payment_date = nowdate()
		pr.get_unreconciled_entries()

		invoices = []
		payments = []
		for invoice in pr.invoices:
			if invoice.invoice_number == pi.name:
				invoices.append(invoice.as_dict())
				break

		for payment in pr.payments:
			if payment.reference_name == pi_return.name:
				payments.append(payment.as_dict())
				break

		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Should not raise frappe.exceptions.ValidationError: Total Debit must be equal to Total Credit.
		pr.reconcile()

	def test_reconciliation_from_purchase_order_to_multiple_invoices(self):
		"""
		Reconciling advance payment from PO/SO to multiple invoices should not cause overallocation
		"""

		self.supplier = "_Test Supplier"

		pi1 = self.create_purchase_invoice(qty=10, rate=100)
		pi2 = self.create_purchase_invoice(qty=10, rate=100)
		po = self.create_purchase_order(qty=20, rate=100)
		pay = get_payment_entry(po.doctype, po.name)
		# Overpay Puchase Order
		pay.paid_amount = 3000
		pay.save().submit()
		# assert total allocated and unallocated before reconciliation
		self.assertEqual(
			(
				pay.references[0].reference_doctype,
				pay.references[0].reference_name,
				pay.references[0].allocated_amount,
			),
			(po.doctype, po.name, 2000),
		)
		self.assertEqual(pay.total_allocated_amount, 2000)
		self.assertEqual(pay.unallocated_amount, 1000)
		self.assertEqual(pay.difference_amount, 0)

		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 2)
		self.assertEqual(len(pr.payments), 2)

		for x in pr.payments:
			self.assertEqual((x.reference_type, x.reference_name), (pay.doctype, pay.name))

		invoices = [x.as_dict() for x in pr.invoices]
		payments = [x.as_dict() for x in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		# partial allocation on pi1 and full allocate on pi2
		pr.allocation[0].allocated_amount = 100
		pr.reconcile()

		# assert references and total allocated and unallocated amount
		pay.reload()
		self.assertEqual(len(pay.references), 3)
		self.assertEqual(
			(
				pay.references[0].reference_doctype,
				pay.references[0].reference_name,
				pay.references[0].allocated_amount,
			),
			(po.doctype, po.name, 900),
		)
		self.assertEqual(
			(
				pay.references[1].reference_doctype,
				pay.references[1].reference_name,
				pay.references[1].allocated_amount,
			),
			(pi1.doctype, pi1.name, 100),
		)
		self.assertEqual(
			(
				pay.references[2].reference_doctype,
				pay.references[2].reference_name,
				pay.references[2].allocated_amount,
			),
			(pi2.doctype, pi2.name, 1000),
		)
		self.assertEqual(pay.total_allocated_amount, 2000)
		self.assertEqual(pay.unallocated_amount, 1000)
		self.assertEqual(pay.difference_amount, 0)

		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 2)

		invoices = [x.as_dict() for x in pr.invoices]
		payments = [x.as_dict() for x in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		# assert references and total allocated and unallocated amount
		pay.reload()
		self.assertEqual(len(pay.references), 3)
		# PO references should be removed now
		self.assertEqual(
			(
				pay.references[0].reference_doctype,
				pay.references[0].reference_name,
				pay.references[0].allocated_amount,
			),
			(pi1.doctype, pi1.name, 100),
		)
		self.assertEqual(
			(
				pay.references[1].reference_doctype,
				pay.references[1].reference_name,
				pay.references[1].allocated_amount,
			),
			(pi2.doctype, pi2.name, 1000),
		)
		self.assertEqual(
			(
				pay.references[2].reference_doctype,
				pay.references[2].reference_name,
				pay.references[2].allocated_amount,
			),
			(pi1.doctype, pi1.name, 900),
		)
		self.assertEqual(pay.total_allocated_amount, 2000)
		self.assertEqual(pay.unallocated_amount, 1000)
		self.assertEqual(pay.difference_amount, 0)

	def test_split_order_advance_with_fractional_amounts(self):
		from erpnext.accounts.utils import update_reference_in_payment_entry

		self.supplier = "_Test Supplier"
		pi1 = self.create_purchase_invoice(rate=127.54, do_not_save=True)
		pi2 = self.create_purchase_invoice(rate=247.72, do_not_save=True)
		po = self.create_purchase_order(rate=375.26, do_not_save=True)
		for doc in (pi1, pi2, po):
			doc.disable_rounded_total = 1
			doc.save().submit()

		pay = get_payment_entry(po.doctype, po.name).save().submit()

		over_allocation = frappe._dict(
			voucher_detail_no=pay.references[0].name,
			against_voucher_type=pi1.doctype,
			against_voucher=pi1.name,
			allocated_amount=375.27,
		)
		with self.assertRaisesRegex(frappe.ValidationError, "only .* is remaining"):
			update_reference_in_payment_entry(over_allocation, frappe.get_doc(pay.doctype, pay.name))

		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.invoices]
		payments = [x.as_dict() for x in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		self.assertEqual([x.allocated_amount for x in pr.allocation], [127.54, 247.72])
		pr.reconcile()

		pay.reload()
		self.assertEqual(
			[(x.reference_name, x.allocated_amount) for x in pay.references],
			[(pi1.name, 127.54), (pi2.name, 247.72)],
		)

	def test_rounding_of_unallocated_amount(self):
		self.supplier = "_Test Supplier USD"
		pi = self.create_purchase_invoice(qty=1, rate=10, do_not_submit=True)
		pi.supplier = self.supplier
		pi.currency = "USD"
		pi.conversion_rate = 80
		pi.credit_to = self.creditors_usd
		pi.save().submit()

		pe = get_payment_entry(pi.doctype, pi.name)
		pe.target_exchange_rate = 78.726500000
		pe.received_amount = 26.75
		pe.paid_amount = 2105.93
		pe.references = []
		pe.save().submit()

		self.assertEqual(pe.unallocated_amount, 26.75)

		pr = frappe.get_doc("Payment Reconciliation")
		pr.company = self.company
		pr.party_type = "Supplier"
		pr.party = self.supplier
		pr.receivable_payable_account = self.creditors_usd
		pr.from_invoice_date = pr.to_invoice_date = pr.from_payment_date = pr.to_payment_date = nowdate()
		pr.get_unreconciled_entries()

		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Should not raise frappe.exceptions.ValidationError: Payment Entry has been modified after you pulled it. Please pull it again.
		pr.reconcile()

	@ERPNextTestSuite.change_settings("System Settings", {"currency_precision": 2})
	def test_allocate_entries_preserves_running_balance_precision(self):
		pr = frappe.new_doc("Payment Reconciliation")
		pr.company = self.company
		pr.party_type = "Customer"
		pr.party = self.customer
		pr.receivable_payable_account = self.debit_to
		pr.set("invoices", [{"invoice_number": "INV-1"}])
		pr.set("payments", [{"reference_name": "PAY-1"}])

		invoices = [
			{
				"invoice_type": "Sales Invoice",
				"invoice_number": "INV-1",
				"outstanding_amount": 17592.415,
				"currency": "INR",
			},
		]
		payments = [
			{
				"reference_type": "Payment Entry",
				"reference_name": "PAY-1",
				"amount": 18230,
				"currency": "INR",
			}
		]

		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertAlmostEqual(payments[0]["amount"], 637.585)

	@ERPNextTestSuite.change_settings(
		"System Settings", {"currency_precision": "", "use_number_format_from_currency": 1}
	)
	def test_allocate_entries_uses_account_currency_precision_to_exhaust_payment(self):
		account_currency = frappe.get_cached_value("Account", self.debit_to, "account_currency")
		original_number_format = frappe.db.get_value("Currency", account_currency, "number_format")
		frappe.db.set_value("Currency", account_currency, "number_format", "#,###.###")
		self.addCleanup(
			frappe.db.set_value, "Currency", account_currency, "number_format", original_number_format
		)

		pr = frappe.new_doc("Payment Reconciliation")
		pr.company = self.company
		pr.party_type = "Customer"
		pr.party = self.customer
		pr.receivable_payable_account = self.debit_to
		pr.set("invoices", [{"invoice_number": "INV-1"}])
		pr.set("payments", [{"reference_name": "PAY-1"}])

		invoices = [
			{
				"invoice_type": "Sales Invoice",
				"invoice_number": "INV-1",
				"outstanding_amount": 100,
				"currency": account_currency,
			},
			{
				"invoice_type": "Sales Invoice",
				"invoice_number": "INV-2",
				"outstanding_amount": 1,
				"currency": account_currency,
			},
		]
		payments = [
			{
				"reference_type": "Payment Entry",
				"reference_name": "PAY-1",
				"amount": 100.004,
				"currency": account_currency,
			}
		]

		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertEqual(len(pr.allocation), 2)
		self.assertAlmostEqual(pr.allocation[1].allocated_amount, 0.004)

	def test_reverse_payment_against_payment_for_supplier(self):
		"""
		Reconcile a payment against a reverse payment, for a supplier.
		"""
		self.supplier = "_Test Supplier"
		amount = 4000

		pe = self.create_payment_entry(amount=amount)
		pe.party_type = "Supplier"
		pe.party = self.supplier
		pe.payment_type = "Pay"
		pe.paid_from = self.cash
		pe.paid_to = self.creditors
		pe.save().submit()

		reverse_pe = self.create_payment_entry(amount=amount)
		reverse_pe.party_type = "Supplier"
		reverse_pe.party = self.supplier
		reverse_pe.payment_type = "Receive"
		reverse_pe.paid_from = self.creditors
		reverse_pe.paid_to = self.cash
		reverse_pe.save().submit()

		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)
		self.assertEqual(pr.invoices[0].invoice_number, reverse_pe.name)
		self.assertEqual(pr.payments[0].reference_name, pe.name)

		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		pe.reload()
		self.assertEqual(len(pe.references), 1)
		self.assertEqual(pe.references[0].exchange_rate, 1)
		# There should not be any Exc Gain/Loss
		self.assertEqual(pe.references[0].exchange_gain_loss, 0)
		self.assertEqual(pe.references[0].reference_name, reverse_pe.name)

		journals = frappe.db.get_all(
			"Journal Entry",
			filters={
				"voucher_type": "Exchange Gain Or Loss",
				"reference_type": "Payment Entry",
				"reference_name": ("in", [pe.name, reverse_pe.name]),
			},
		)
		# There should be no Exchange Gain/Loss created
		self.assertEqual(journals, [])

	def test_advance_reverse_payment_against_payment_for_supplier(self):
		"""
		Reconcile an Advance payment against reverse payment, for a supplier.
		"""
		frappe.db.set_value("Company", self.company, "book_advance_payments_in_separate_party_account", 1)
		set_default_account(self.company, ADVANCE_PAID, self.advance_payable_account)

		self.supplier = "_Test Supplier"
		amount = 4000

		pe = self.create_payment_entry(amount=amount)
		pe.party_type = "Supplier"
		pe.party = self.supplier
		pe.payment_type = "Pay"
		pe.paid_from = self.cash
		pe.paid_to = self.advance_payable_account
		pe.save().submit()

		reverse_pe = self.create_payment_entry(amount=amount)
		reverse_pe.party_type = "Supplier"
		reverse_pe.party = self.supplier
		reverse_pe.payment_type = "Receive"
		reverse_pe.paid_from = self.advance_payable_account
		reverse_pe.paid_to = self.cash
		reverse_pe.save().submit()

		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.default_advance_account = self.advance_payable_account
		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)
		self.assertEqual(pr.invoices[0].invoice_number, reverse_pe.name)
		self.assertEqual(pr.payments[0].reference_name, pe.name)

		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		pe.reload()
		self.assertEqual(len(pe.references), 1)
		self.assertEqual(pe.references[0].exchange_rate, 1)
		# There should not be any Exc Gain/Loss
		self.assertEqual(pe.references[0].exchange_gain_loss, 0)
		self.assertEqual(pe.references[0].reference_name, reverse_pe.name)

		journals = frappe.db.get_all(
			"Journal Entry",
			filters={
				"voucher_type": "Exchange Gain Or Loss",
				"reference_type": "Payment Entry",
				"reference_name": ("in", [pe.name, reverse_pe.name]),
			},
		)
		# There should be no Exchange Gain/Loss created
		self.assertEqual(journals, [])

		# Assert Ledger Entries
		gl_entries = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pe.name},
			fields=["account", "voucher_no", "against_voucher", "debit", "credit"],
			order_by="account, against_voucher, debit",
		)
		expected_gle = [
			{
				"account": self.advance_payable_account,
				"voucher_no": pe.name,
				"against_voucher": pe.name,
				"debit": 0.0,
				"credit": amount,
			},
			{
				"account": self.advance_payable_account,
				"voucher_no": pe.name,
				"against_voucher": pe.name,
				"debit": amount,
				"credit": 0.0,
			},
			{
				"account": self.advance_payable_account,
				"voucher_no": pe.name,
				"against_voucher": reverse_pe.name,
				"debit": amount,
				"credit": 0.0,
			},
			{
				"account": "Cash - _TC",
				"voucher_no": pe.name,
				"against_voucher": None,
				"debit": 0.0,
				"credit": amount,
			},
		]
		self.assertEqual(gl_entries, expected_gle)
		pl_entries = frappe.db.get_all(
			"Payment Ledger Entry",
			filters={"voucher_no": pe.name},
			fields=["account", "voucher_no", "against_voucher_no", "amount"],
			order_by="account, against_voucher_no, amount",
		)
		expected_ple = [
			{
				"account": self.advance_payable_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": -amount,
			},
			{
				"account": self.advance_payable_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": amount,
			},
			{
				"account": self.advance_payable_account,
				"voucher_no": pe.name,
				"against_voucher_no": reverse_pe.name,
				"amount": -amount,
			},
		]
		self.assertEqual(pl_entries, expected_ple)

	def test_advance_payment_reconciliation_date(self):
		frappe.db.set_value(
			"Company",
			self.company,
			{
				"book_advance_payments_in_separate_party_account": 1,
				"reconciliation_takes_effect_on": "Advance Payment Date",
			},
		)
		set_default_account(self.company, ADVANCE_PAID, self.advance_payable_account)

		self.supplier = "_Test Supplier"
		amount = 1500

		pe = self.create_payment_entry(amount=amount)
		pe.posting_date = add_days(nowdate(), -1)
		pe.party_type = "Supplier"
		pe.party = self.supplier
		pe.payment_type = "Pay"
		pe.paid_from = self.cash
		pe.paid_to = self.advance_payable_account
		pe.save().submit()

		pi = self.create_purchase_invoice(qty=10, rate=100)
		self.assertNotEqual(pe.posting_date, pi.posting_date)

		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.default_advance_account = self.advance_payable_account
		pr.from_payment_date = pe.posting_date
		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)
		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		# Assert Ledger Entries
		gl_entries = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pe.name, "is_cancelled": 0, "posting_date": pe.posting_date},
		)
		self.assertEqual(len(gl_entries), 4)
		pl_entries = frappe.db.get_all(
			"Payment Ledger Entry",
			filters={"voucher_no": pe.name, "delinked": 0, "posting_date": pe.posting_date},
		)
		self.assertEqual(len(pl_entries), 3)

	def test_advance_payment_reconciliation_date_for_older_date(self):
		old_settings = frappe.db.get_value(
			"Company",
			self.company,
			[
				"reconciliation_takes_effect_on",
				"book_advance_payments_in_separate_party_account",
			],
			as_dict=True,
		)
		old_advance_paid_account = get_default_account(self.company, ADVANCE_PAID)
		frappe.db.set_value(
			"Company",
			self.company,
			{
				"book_advance_payments_in_separate_party_account": 1,
				"reconciliation_takes_effect_on": "Oldest Of Invoice Or Advance",
			},
		)
		set_default_account(self.company, ADVANCE_PAID, self.advance_payable_account)

		self.supplier = "_Test Supplier"

		pi1 = self.create_purchase_invoice(qty=10, rate=100)
		po = self.create_purchase_order(qty=10, rate=100)

		pay = get_payment_entry(po.doctype, po.name)
		pay.paid_amount = 1000
		pay.save().submit()

		pr = frappe.new_doc("Payment Reconciliation")
		pr.company = self.company
		pr.party_type = "Supplier"
		pr.party = self.supplier
		pr.receivable_payable_account = get_party_account(pr.party_type, pr.party, pr.company)
		pr.default_advance_account = self.advance_payable_account
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.invoices]
		payments = [x.as_dict() for x in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.allocation[0].allocated_amount = 100
		pr.reconcile()

		pay.reload()
		self.assertEqual(getdate(pay.references[0].reconcile_effect_on), getdate(pi1.posting_date))

		# test setting of date if not available
		frappe.db.set_value("Payment Entry Reference", pay.references[1].name, "reconcile_effect_on", None)
		pay.reload()
		pay.cancel()

		pay.reload()
		pi1.reload()
		po.reload()

		self.assertEqual(getdate(pay.references[0].reconcile_effect_on), getdate(pi1.posting_date))
		pi1.cancel()
		po.cancel()

		frappe.db.set_value("Company", self.company, old_settings)
		set_default_account(self.company, ADVANCE_PAID, old_advance_paid_account)

	def test_advance_payment_reconciliation_against_journal_for_customer(self):
		frappe.db.set_value(
			"Company",
			self.company,
			{
				"book_advance_payments_in_separate_party_account": 1,
				"reconciliation_takes_effect_on": "Oldest Of Invoice Or Advance",
			},
		)
		set_default_account(self.company, ADVANCE_RECEIVED, self.advance_receivable_account)
		amount = 200.0
		je = self.create_journal_entry(self.debit_to, self.bank, amount)
		je.accounts[0].cost_center = self.main_cc
		je.accounts[0].party_type = "Customer"
		je.accounts[0].party = self.customer
		je.accounts[1].cost_center = self.main_cc
		je = je.save().submit()

		pe = self.create_payment_entry(amount=amount).save().submit()

		pr = self.create_payment_reconciliation()
		pr.default_advance_account = self.advance_receivable_account
		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)
		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		# Assert Ledger Entries
		gl_entries = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pe.name, "is_cancelled": 0},
		)
		self.assertEqual(len(gl_entries), 4)
		pl_entries = frappe.db.get_all(
			"Payment Ledger Entry",
			filters={"voucher_no": pe.name, "delinked": 0},
		)
		self.assertEqual(len(pl_entries), 3)

		gl_entries = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pe.name, "is_cancelled": 0},
			fields=["account", "voucher_no", "against_voucher", "debit", "credit"],
			order_by="account, against_voucher, debit",
		)
		expected_gle = [
			{
				"account": self.advance_receivable_account,
				"voucher_no": pe.name,
				"against_voucher": pe.name,
				"debit": 0.0,
				"credit": amount,
			},
			{
				"account": self.advance_receivable_account,
				"voucher_no": pe.name,
				"against_voucher": pe.name,
				"debit": amount,
				"credit": 0.0,
			},
			{
				"account": self.debit_to,
				"voucher_no": pe.name,
				"against_voucher": je.name,
				"debit": 0.0,
				"credit": amount,
			},
			{
				"account": self.bank,
				"voucher_no": pe.name,
				"against_voucher": None,
				"debit": amount,
				"credit": 0.0,
			},
		]
		self.assertEqual(gl_entries, expected_gle)

		pl_entries = frappe.db.get_all(
			"Payment Ledger Entry",
			filters={"voucher_no": pe.name},
			fields=["account", "voucher_no", "against_voucher_no", "amount"],
			order_by="account, against_voucher_no, amount",
		)
		expected_ple = [
			{
				"account": self.advance_receivable_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": -amount,
			},
			{
				"account": self.advance_receivable_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": amount,
			},
			{
				"account": self.debit_to,
				"voucher_no": pe.name,
				"against_voucher_no": je.name,
				"amount": -amount,
			},
		]
		self.assertEqual(pl_entries, expected_ple)

	def test_advance_payment_reconciliation_against_journal_for_supplier(self):
		self.supplier = "_Test Supplier"
		frappe.db.set_value(
			"Company",
			self.company,
			{
				"book_advance_payments_in_separate_party_account": 1,
				"reconciliation_takes_effect_on": "Oldest Of Invoice Or Advance",
			},
		)
		set_default_account(self.company, ADVANCE_PAID, self.advance_payable_account)
		amount = 200.0
		je = self.create_journal_entry(self.creditors, self.bank, -amount)
		je.accounts[0].cost_center = self.main_cc
		je.accounts[0].party_type = "Supplier"
		je.accounts[0].party = self.supplier
		je.accounts[1].cost_center = self.main_cc
		je = je.save().submit()

		pe = self.create_payment_entry(amount=amount)
		pe.payment_type = "Pay"
		pe.party_type = "Supplier"
		pe.paid_from = self.bank
		pe.paid_to = self.creditors
		pe.party = self.supplier
		pe.save().submit()

		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.default_advance_account = self.advance_payable_account
		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)
		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		# Assert Ledger Entries
		gl_entries = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pe.name, "is_cancelled": 0},
		)
		self.assertEqual(len(gl_entries), 4)
		pl_entries = frappe.db.get_all(
			"Payment Ledger Entry",
			filters={"voucher_no": pe.name, "delinked": 0},
		)
		self.assertEqual(len(pl_entries), 3)

		gl_entries = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pe.name, "is_cancelled": 0},
			fields=["account", "voucher_no", "against_voucher", "debit", "credit"],
			order_by="account, against_voucher, debit",
		)
		expected_gle = [
			{
				"account": self.advance_payable_account,
				"voucher_no": pe.name,
				"against_voucher": pe.name,
				"debit": 0.0,
				"credit": amount,
			},
			{
				"account": self.advance_payable_account,
				"voucher_no": pe.name,
				"against_voucher": pe.name,
				"debit": amount,
				"credit": 0.0,
			},
			{
				"account": self.creditors,
				"voucher_no": pe.name,
				"against_voucher": je.name,
				"debit": amount,
				"credit": 0.0,
			},
			{
				"account": self.bank,
				"voucher_no": pe.name,
				"against_voucher": None,
				"debit": 0.0,
				"credit": amount,
			},
		]
		self.assertEqual(gl_entries, expected_gle)

		pl_entries = frappe.db.get_all(
			"Payment Ledger Entry",
			filters={"voucher_no": pe.name},
			fields=["account", "voucher_no", "against_voucher_no", "amount"],
			order_by="account, against_voucher_no, amount",
		)
		expected_ple = [
			{
				"account": self.advance_payable_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": -amount,
			},
			{
				"account": self.advance_payable_account,
				"voucher_no": pe.name,
				"against_voucher_no": pe.name,
				"amount": amount,
			},
			{
				"account": self.creditors,
				"voucher_no": pe.name,
				"against_voucher_no": je.name,
				"amount": -amount,
			},
		]
		self.assertEqual(pl_entries, expected_ple)

	def test_cr_note_payment_limit_filter(self):
		transaction_date = nowdate()
		amount = 100

		for _ in range(6):
			self.create_sales_invoice(qty=1, rate=amount, posting_date=transaction_date)
			cr_note = self.create_sales_invoice(
				qty=-1, rate=amount, posting_date=transaction_date, do_not_save=True, do_not_submit=True
			)
			cr_note.is_return = 1
			cr_note = cr_note.save().submit()

		pr = self.create_payment_reconciliation()

		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 6)
		self.assertEqual(len(pr.payments), 6)
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		pr.get_unreconciled_entries()
		self.assertEqual(pr.get("invoices"), [])
		self.assertEqual(pr.get("payments"), [])

		self.create_sales_invoice(qty=1, rate=amount, posting_date=transaction_date)
		cr_note = self.create_sales_invoice(
			qty=-1, rate=amount, posting_date=transaction_date, do_not_save=True, do_not_submit=True
		)
		cr_note.is_return = 1
		cr_note = cr_note.save().submit()

		# Limit should not affect in fetching the unallocated cr_note
		pr.invoice_limit = 5
		pr.payment_limit = 5
		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)

	def test_reconciliation_on_closed_period_payment(self):
		# create backdated fiscal year
		first_fy_start_date = frappe.db.get_value(
			"Fiscal Year", {"disabled": 0}, [{"MIN": "year_start_date"}]
		)
		prev_fy_start_date = add_years(first_fy_start_date, -1)
		prev_fy_end_date = add_days(first_fy_start_date, -1)
		create_fiscal_year(
			company=self.company, year_start_date=prev_fy_start_date, year_end_date=prev_fy_end_date
		)

		# make journal entry for previous year
		je_1 = frappe.new_doc("Journal Entry")
		je_1.posting_date = add_days(prev_fy_start_date, 20)
		je_1.company = self.company
		je_1.user_remark = "test"
		je_1.set(
			"accounts",
			[
				{
					"account": self.debit_to,
					"cost_center": self.cost_center,
					"party_type": "Customer",
					"party": self.customer,
					"debit_in_account_currency": 0,
					"credit_in_account_currency": 1000,
				},
				{
					"account": self.bank,
					"cost_center": self.sub_cc,
					"credit_in_account_currency": 0,
					"debit_in_account_currency": 500,
				},
				{
					"account": self.cash,
					"cost_center": self.sub_cc,
					"credit_in_account_currency": 0,
					"debit_in_account_currency": 500,
				},
			],
		)
		je_1.submit()

		# make period closing voucher
		pcv = make_period_closing_voucher(
			company=self.company, cost_center=self.cost_center, posting_date=prev_fy_end_date
		)
		pcv.reload()
		# check if period closing voucher is completed
		self.assertEqual(pcv.gle_processing_status, "Completed")

		# make journal entry for active year
		je_2 = self.create_journal_entry(
			acc1=self.debit_to, acc2=self.income_account, amount=1000, posting_date=today()
		)
		je_2.accounts[0].party_type = "Customer"
		je_2.accounts[0].party = self.customer
		je_2.submit()

		# process reconciliation on closed period payment
		pr = self.create_payment_reconciliation(party_is_customer=True)
		pr.from_invoice_date = pr.to_invoice_date = pr.from_payment_date = pr.to_payment_date = None
		pr.get_unreconciled_entries()
		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()
		je_1.reload()
		je_2.reload()

		# check whether the payment reconciliation is done on the closed period
		self.assertEqual(pr.get("invoices"), [])
		self.assertEqual(pr.get("payments"), [])

	def test_advance_reconciliation_effect_on_same_date(self):
		frappe.db.set_value(
			"Company",
			self.company,
			{
				"book_advance_payments_in_separate_party_account": 1,
				"reconciliation_takes_effect_on": "Reconciliation Date",
			},
		)
		set_default_account(self.company, ADVANCE_RECEIVED, self.advance_receivable_account)
		inv_date = convert_to_date(add_days(nowdate(), -1))
		adv_date = convert_to_date(add_days(nowdate(), -2))

		si = self.create_sales_invoice(posting_date=inv_date, qty=1, rate=200)
		pe = self.create_payment_entry(posting_date=adv_date, amount=80).save().submit()

		pr = self.create_payment_reconciliation()
		pr.from_invoice_date = add_days(nowdate(), -1)
		pr.to_invoice_date = nowdate()
		pr.from_payment_date = add_days(nowdate(), -2)
		pr.to_payment_date = nowdate()
		pr.default_advance_account = self.advance_receivable_account

		# reconcile multiple payments against invoice
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.get("invoices")]
		payments = [x.as_dict() for x in pr.get("payments")]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Difference amount should not be calculated for base currency accounts
		for row in pr.allocation:
			self.assertEqual(flt(row.get("difference_amount")), 0.0)

		pr.reconcile()

		si.reload()
		self.assertEqual(si.status, "Overdue")
		# check PR tool output post reconciliation
		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(pr.get("invoices")[0].get("outstanding_amount"), 120)
		self.assertEqual(pr.get("payments"), [])

		# Assert Ledger Entries
		gl_entries = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pe.name},
			fields=["account", "posting_date", "voucher_no", "against_voucher", "debit", "credit"],
			order_by="account, against_voucher, debit",
		)

		expected_gl = [
			{
				"account": self.advance_receivable_account,
				"posting_date": adv_date,
				"voucher_no": pe.name,
				"against_voucher": pe.name,
				"debit": 0.0,
				"credit": 80.0,
			},
			{
				"account": self.advance_receivable_account,
				"posting_date": convert_to_date(nowdate()),
				"voucher_no": pe.name,
				"against_voucher": pe.name,
				"debit": 80.0,
				"credit": 0.0,
			},
			{
				"account": self.debit_to,
				"posting_date": convert_to_date(nowdate()),
				"voucher_no": pe.name,
				"against_voucher": si.name,
				"debit": 0.0,
				"credit": 80.0,
			},
			{
				"account": self.bank,
				"posting_date": adv_date,
				"voucher_no": pe.name,
				"against_voucher": None,
				"debit": 80.0,
				"credit": 0.0,
			},
		]

		self.assertEqual(expected_gl, gl_entries)

		# cancel PE
		pe.reload()
		pe.cancel()
		pr.get_unreconciled_entries()
		# check PR tool output
		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(len(pr.get("payments")), 0)
		self.assertEqual(pr.get("invoices")[0].get("outstanding_amount"), 200)

	def test_partial_advance_payment_with_closed_fiscal_year(self):
		"""
		Test Advance Payment partial reconciliation before period closing and partial after period closing
		"""
		default_settings = frappe.db.get_value(
			"Company",
			self.company,
			[
				"book_advance_payments_in_separate_party_account",
				"reconciliation_takes_effect_on",
			],
			as_dict=True,
		)
		default_advance_paid_account = get_default_account(self.company, ADVANCE_PAID)
		first_fy_start_date = frappe.db.get_value(
			"Fiscal Year", {"disabled": 0}, [{"MIN": "year_start_date"}]
		)
		prev_fy_start_date = add_years(first_fy_start_date, -1)
		prev_fy_end_date = add_days(first_fy_start_date, -1)

		create_fiscal_year(
			company=self.company, year_start_date=prev_fy_start_date, year_end_date=prev_fy_end_date
		)

		frappe.db.set_value(
			"Company",
			self.company,
			{
				"book_advance_payments_in_separate_party_account": 1,
				"reconciliation_takes_effect_on": "Oldest Of Invoice Or Advance",
			},
		)
		set_default_account(self.company, ADVANCE_PAID, self.advance_payable_account)

		self.supplier = "_Test Supplier"

		# Create advance payment of 1000 (previous FY)
		pe = self.create_payment_entry(amount=1000, posting_date=prev_fy_start_date)
		pe.party_type = "Supplier"
		pe.party = self.supplier
		pe.payment_type = "Pay"
		pe.paid_from = self.cash
		pe.paid_to = self.advance_payable_account
		pe.save().submit()

		# Create purchase invoice of 600 (previous FY)
		pi1 = self.create_purchase_invoice(qty=1, rate=600, do_not_submit=True)
		pi1.posting_date = prev_fy_start_date
		pi1.set_posting_time = 1
		pi1.supplier = self.supplier
		pi1.credit_to = self.creditors
		pi1.save().submit()

		# Reconcile advance payment
		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.party = self.supplier
		pr.receivable_payable_account = self.creditors
		pr.default_advance_account = self.advance_payable_account
		pr.from_invoice_date = pr.to_invoice_date = pi1.posting_date
		pr.from_payment_date = pr.to_payment_date = pe.posting_date
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.invoices if x.invoice_number == pi1.name]
		payments = [x.as_dict() for x in pr.payments if x.reference_name == pe.name]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		# Verify partial reconciliation
		pe.reload()
		pi1.reload()

		self.assertEqual(len(pe.references), 1)
		self.assertEqual(pe.references[0].allocated_amount, 600)
		self.assertEqual(flt(pe.unallocated_amount), 400)

		self.assertEqual(pi1.outstanding_amount, 0)
		self.assertEqual(pi1.status, "Paid")

		# Close accounting period for March (previous FY)
		pcv = make_period_closing_voucher(
			company=self.company, cost_center=self.cost_center, posting_date=prev_fy_end_date
		)
		pcv.reload()
		self.assertEqual(pcv.gle_processing_status, "Completed")

		# Change reconciliation setting to "Reconciliation Date"
		frappe.db.set_value(
			"Company",
			self.company,
			"reconciliation_takes_effect_on",
			"Reconciliation Date",
		)

		# Create new purchase invoice for 400 in new fiscal year
		pi2 = self.create_purchase_invoice(qty=1, rate=400, do_not_submit=True)
		pi2.posting_date = today()
		pi2.set_posting_time = 1
		pi2.supplier = self.supplier
		pi2.currency = "INR"
		pi2.credit_to = self.creditors
		pi2.save()
		pi2.submit()

		# Allocate 600 from advance payment to purchase invoice
		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.party = self.supplier
		pr.receivable_payable_account = self.creditors
		pr.default_advance_account = self.advance_payable_account
		pr.from_invoice_date = pr.to_invoice_date = pi2.posting_date
		pr.from_payment_date = pr.to_payment_date = pe.posting_date
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.invoices if x.invoice_number == pi2.name]
		payments = [x.as_dict() for x in pr.payments if x.reference_name == pe.name]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		pe.reload()
		pi2.reload()

		# Assert advance payment is fully allocated
		self.assertEqual(len(pe.references), 2)
		self.assertEqual(flt(pe.unallocated_amount), 0)

		# Assert new invoice is fully paid
		self.assertEqual(pi2.outstanding_amount, 0)
		self.assertEqual(pi2.status, "Paid")

		# Verify reconciliation dates are correct based on company setting
		self.assertEqual(getdate(pe.references[0].reconcile_effect_on), getdate(pi1.posting_date))
		self.assertEqual(getdate(pe.references[1].reconcile_effect_on), getdate(pi2.posting_date))

		frappe.db.set_value("Company", self.company, default_settings)
		set_default_account(self.company, ADVANCE_PAID, default_advance_paid_account)

	def test_foreign_currency_reverse_payment_entry_against_payment_entry_for_customer(self):
		transaction_date = nowdate()
		customer = self.customer_usd
		amount = 1000
		exchange_rate_at_payment = 100
		exchange_rate_at_reverse_payment = 95

		# Receive amount from customer - 1,00,000
		pe = self.create_payment_entry(amount=amount, posting_date=transaction_date, customer=customer)
		pe.payment_type = "Receive"
		pe.paid_from = self.debtors_usd
		pe.paid_from_account_currency = "USD"
		pe.source_exchange_rate = exchange_rate_at_payment
		pe.paid_amount = amount
		pe.received_amount = exchange_rate_at_payment * amount
		pe.paid_to = self.cash
		pe.paid_to_account_currency = "INR"
		pe = pe.save().submit()

		# Pay amount to customer - 95,000
		reverse_pe = self.create_payment_entry(
			amount=amount, posting_date=transaction_date, customer=customer
		)
		reverse_pe.payment_type = "Pay"
		reverse_pe.paid_from = self.cash
		reverse_pe.paid_from_account_currency = "INR"
		reverse_pe.target_exchange_rate = exchange_rate_at_reverse_payment
		reverse_pe.paid_amount = exchange_rate_at_reverse_payment * amount
		reverse_pe.received_amount = amount
		reverse_pe.paid_to = self.debtors_usd
		reverse_pe.paid_to_account_currency = "USD"
		reverse_pe.save().submit()

		# Reconcile payments
		pr = self.create_payment_reconciliation()
		pr.party = customer
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()
		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(len(pr.get("payments")), 1)
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Check the difference_amount is a gain of 5000
		self.assertEqual(flt(pr.allocation[0].get("difference_amount")), 5000.0)
		pr.reconcile()

	def test_foreign_currency_reverse_payment_entry_against_payment_entry_for_supplier(self):
		transaction_date = nowdate()
		self.supplier = "_Test Supplier USD"
		amount = 1000
		exchange_rate_at_payment = 100
		exchange_rate_at_reverse_payment = 95

		# Pay amount to supplier - 1,00,000
		pe = self.create_payment_entry(amount=amount, posting_date=transaction_date)
		pe.payment_type = "Pay"
		pe.party_type = "Supplier"
		pe.party = self.supplier
		pe.paid_from = self.cash
		pe.paid_from_account_currency = "INR"
		pe.target_exchange_rate = exchange_rate_at_payment
		pe.paid_amount = exchange_rate_at_payment * amount
		pe.received_amount = amount
		pe.paid_to = self.creditors_usd
		pe.paid_to_account_currency = "USD"
		pe.save().submit()

		# Receive amount from supplier - 95,000
		reverse_pe = self.create_payment_entry(amount=amount, posting_date=transaction_date)
		reverse_pe.payment_type = "Receive"
		reverse_pe.party_type = "Supplier"
		reverse_pe.party = self.supplier
		reverse_pe.paid_from = self.creditors_usd
		reverse_pe.paid_from_account_currency = "USD"
		reverse_pe.source_exchange_rate = exchange_rate_at_reverse_payment
		reverse_pe.paid_amount = amount
		reverse_pe.received_amount = exchange_rate_at_reverse_payment * amount
		reverse_pe.paid_to = self.cash
		reverse_pe.paid_to_account_currency = "INR"
		reverse_pe = reverse_pe.save().submit()

		# Reconcile payments
		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.party = self.supplier
		pr.receivable_payable_account = self.creditors_usd
		pr.get_unreconciled_entries()
		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]

		self.assertEqual(len(pr.get("invoices")), 1)
		self.assertEqual(len(pr.get("payments")), 1)
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Check the difference_amount is a loss of 5000
		self.assertEqual(flt(pr.allocation[0].get("difference_amount")), -5000.0)
		pr.reconcile()

	def test_foreign_currency_reverse_payment_entry_gain_for_supplier(self):
		transaction_date = nowdate()
		self.supplier = "_Test Supplier USD"
		amount = 100
		department = frappe.db.get_value("Department", {"company": self.company, "is_group": 0}, "name")

		# Pay USD 100 at an exchange rate of 90.
		pe = self.create_payment_entry(amount=amount, posting_date=transaction_date)
		pe.payment_type = "Pay"
		pe.party_type = "Supplier"
		pe.party = self.supplier
		pe.paid_from = self.cash
		pe.paid_from_account_currency = "INR"
		pe.target_exchange_rate = 90
		pe.paid_amount = 90 * amount
		pe.received_amount = amount
		pe.paid_to = self.creditors_usd
		pe.paid_to_account_currency = "USD"
		pe.department = department
		pe = pe.save().submit()

		# Receive USD 100 from the supplier at an exchange rate of 100.
		reverse_pe = self.create_payment_entry(amount=amount, posting_date=transaction_date)
		reverse_pe.payment_type = "Receive"
		reverse_pe.party_type = "Supplier"
		reverse_pe.party = self.supplier
		reverse_pe.paid_from = self.creditors_usd
		reverse_pe.paid_from_account_currency = "USD"
		reverse_pe.source_exchange_rate = 100
		reverse_pe.paid_amount = amount
		reverse_pe.received_amount = 100 * amount
		reverse_pe.paid_to = self.cash
		reverse_pe.paid_to_account_currency = "INR"
		reverse_pe.department = department
		reverse_pe = reverse_pe.save().submit()

		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.party = self.supplier
		pr.receivable_payable_account = self.creditors_usd
		pr.get_unreconciled_entries()
		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		for row in pr.allocation:
			row.department = department

		self.assertEqual(flt(pr.allocation[0].difference_amount), 1000)
		pr.reconcile()

		gain_loss_journal = frappe.db.get_value(
			"Journal Entry Account",
			{
				"reference_type": reverse_pe.doctype,
				"reference_name": reverse_pe.name,
				"party": self.supplier,
				"docstatus": 1,
			},
			"parent",
		)
		party_row = frappe.db.get_value(
			"Journal Entry Account",
			{"parent": gain_loss_journal, "party": self.supplier},
			["debit", "credit"],
			as_dict=True,
		)
		self.assertEqual(flt(party_row.debit), 1000)
		self.assertEqual(flt(party_row.credit), 0)

		party_gl_entries = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_no": ["in", [pe.name, reverse_pe.name, gain_loss_journal]],
				"account": self.creditors_usd,
				"party": self.supplier,
				"is_cancelled": 0,
			},
			fields=["debit", "credit"],
		)
		self.assertEqual(flt(sum(row.debit - row.credit for row in party_gl_entries)), 0)

	def test_foreign_currency_reverse_payment_entry_at_same_rate_has_no_gain_loss(self):
		amount, rate = 100, 90
		self.supplier = "_Test Supplier USD"
		for is_customer, party, party_account in (
			(False, self.supplier, self.creditors_usd),
			(True, self.customer_usd, self.debtors_usd),
		):
			payment_type = "Receive" if is_customer else "Pay"
			entries = []
			for ptype in (payment_type, "Pay" if payment_type == "Receive" else "Receive"):
				pe = self.create_payment_entry(amount=amount, posting_date=nowdate())
				pe.update(
					{
						"payment_type": ptype,
						"party_type": "Customer" if is_customer else "Supplier",
						"party": party,
						"paid_from": party_account if ptype == "Receive" else self.cash,
						"paid_to": self.cash if ptype == "Receive" else party_account,
						"paid_from_account_currency": "USD" if ptype == "Receive" else "INR",
						"paid_to_account_currency": "INR" if ptype == "Receive" else "USD",
						"source_exchange_rate": rate if ptype == "Receive" else 1,
						"target_exchange_rate": 1 if ptype == "Receive" else rate,
						"paid_amount": amount if ptype == "Receive" else amount * rate,
						"received_amount": amount * rate if ptype == "Receive" else amount,
					}
				)
				entries.append(pe.save().submit())
			payment, reverse_payment = entries

			pr = self.create_payment_reconciliation(party_is_customer=is_customer)
			pr.party = party
			pr.receivable_payable_account = party_account
			pr.get_unreconciled_entries()
			invoices = [row.as_dict() for row in pr.invoices if row.invoice_number == reverse_payment.name]
			payments = [row.as_dict() for row in pr.payments if row.reference_name == payment.name]
			pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
			self.assertEqual(flt(pr.allocation[0].difference_amount), 0)
			pr.reconcile()

			payment.reload()
			reference = next(row for row in payment.references if row.reference_name == reverse_payment.name)
			self.assertEqual(reference.exchange_rate, rate)
			self.assertEqual(reference.exchange_gain_loss, 0)
			self.assertFalse(
				frappe.db.exists(
					"Journal Entry Account",
					{"reference_name": payment.name, "docstatus": 1},
				)
			)

	def test_foreign_currency_reverse_journal_entry_against_journal_entry_for_customer(self):
		transaction_date = nowdate()
		customer = self.customer_usd
		amount = 1000
		exchange_rate_at_payment = 95
		exchange_rate_at_reverse_payment = 100

		# Receive amount from customer - 95,000
		je1 = self.create_journal_entry(self.cash, self.debtors_usd, amount, transaction_date)
		je1.multi_currency = 1
		je1.accounts[0].exchange_rate = 1
		je1.accounts[0].debit_in_account_currency = exchange_rate_at_payment * amount
		je1.accounts[0].debit = exchange_rate_at_payment * amount
		je1.accounts[1].party_type = "Customer"
		je1.accounts[1].party = customer
		je1.accounts[1].exchange_rate = exchange_rate_at_payment
		je1.accounts[1].credit_in_account_currency = amount
		je1.accounts[1].credit = exchange_rate_at_payment * amount
		je1.save()
		je1.submit()

		# Pay amount to customer - 1,00,000
		je2 = self.create_journal_entry(self.debtors_usd, self.cash, amount, transaction_date)
		je2.multi_currency = 1
		je2.accounts[0].party_type = "Customer"
		je2.accounts[0].party = customer
		je2.accounts[0].exchange_rate = exchange_rate_at_reverse_payment
		je2.accounts[0].debit_in_account_currency = amount
		je2.accounts[0].debit = exchange_rate_at_reverse_payment * amount
		je2.accounts[1].exchange_rate = 1
		je2.accounts[1].credit_in_account_currency = exchange_rate_at_reverse_payment * amount
		je2.accounts[1].credit = exchange_rate_at_reverse_payment * amount
		je2.save()
		je2.submit()

		# Reconcile payments
		pr = self.create_payment_reconciliation()
		pr.party = customer
		pr.receivable_payable_account = self.debtors_usd
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)

		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Check the difference_amount is a loss of 5000
		self.assertEqual(flt(pr.allocation[0].difference_amount), -5000.0)
		pr.reconcile()

	def test_foreign_currency_reverse_journal_entry_against_journal_entry_for_supplier(self):
		transaction_date = nowdate()
		self.supplier = "_Test Supplier USD"
		amount = 1000
		exchange_rate_at_payment = 95
		exchange_rate_at_reverse_payment = 100

		# Pay amount to supplier - 95,000
		je1 = self.create_journal_entry(self.creditors_usd, self.cash, amount, transaction_date)
		je1.multi_currency = 1
		je1.accounts[0].party_type = "Supplier"
		je1.accounts[0].party = self.supplier
		je1.accounts[0].exchange_rate = exchange_rate_at_payment
		je1.accounts[0].debit_in_account_currency = amount
		je1.accounts[0].debit = exchange_rate_at_payment * amount
		je1.accounts[1].exchange_rate = 1
		je1.accounts[1].credit = exchange_rate_at_payment * amount
		je1.accounts[1].credit_in_account_currency = exchange_rate_at_payment * amount
		je1.save()
		je1.submit()

		# Receive amount from supplier - 1,00,000
		je2 = self.create_journal_entry(self.cash, self.creditors_usd, amount, transaction_date)
		je2.multi_currency = 1
		je2.accounts[0].exchange_rate = 1
		je2.accounts[0].debit = exchange_rate_at_reverse_payment * amount
		je2.accounts[0].debit_in_account_currency = exchange_rate_at_reverse_payment * amount
		je2.accounts[1].party_type = "Supplier"
		je2.accounts[1].party = self.supplier
		je2.accounts[1].exchange_rate = exchange_rate_at_reverse_payment
		je2.accounts[1].credit_in_account_currency = amount
		je2.accounts[1].credit = exchange_rate_at_reverse_payment * amount
		je2.save()
		je2.submit()

		# Reconcile payments
		pr = self.create_payment_reconciliation()
		pr.party_type = "Supplier"
		pr.party = self.supplier
		pr.receivable_payable_account = self.creditors_usd
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)

		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertEqual(flt(pr.allocation[0].difference_amount), -5000.0)
		pr.reconcile()

		gain_loss_journal = frappe.db.get_value(
			"Journal Entry Account",
			{
				"reference_type": "Journal Entry",
				"reference_name": je2.name,
				"party": self.supplier,
				"docstatus": 1,
			},
			"parent",
		)
		party_row = frappe.db.get_value(
			"Journal Entry Account",
			{"parent": gain_loss_journal, "account": self.creditors_usd, "party": self.supplier},
			["debit", "credit"],
			as_dict=True,
		)
		self.assertEqual(flt(party_row.debit), 5000)
		self.assertEqual(flt(party_row.credit), 0)

		party_gl_entries = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_no": ["in", [je1.name, je2.name, gain_loss_journal]],
				"account": self.creditors_usd,
				"party": self.supplier,
				"is_cancelled": 0,
			},
			fields=["debit", "credit"],
		)
		self.assertEqual(flt(sum(row.debit - row.credit for row in party_gl_entries)), 0)

	def test_foreign_currency_journal_payable_against_journal_gain_loss_for_supplier(self):
		transaction_date = nowdate()
		self.supplier = "_Test Supplier USD"
		amount = 1000
		allocated = 400
		invoice_rate = 83
		settlement_rate = 85

		je1 = self.create_journal_entry(self.cash, self.creditors_usd, amount, transaction_date)
		je1.multi_currency = 1
		je1.accounts[0].exchange_rate = 1
		je1.accounts[0].debit = invoice_rate * amount
		je1.accounts[0].debit_in_account_currency = invoice_rate * amount
		je1.accounts[1].party_type = "Supplier"
		je1.accounts[1].party = self.supplier
		je1.accounts[1].exchange_rate = invoice_rate
		je1.accounts[1].credit_in_account_currency = amount
		je1.accounts[1].credit = invoice_rate * amount
		je1.save()
		je1.submit()

		je2 = self.create_journal_entry(self.creditors_usd, self.cash, allocated, transaction_date)
		je2.multi_currency = 1
		je2.accounts[0].party_type = "Supplier"
		je2.accounts[0].party = self.supplier
		je2.accounts[0].exchange_rate = settlement_rate
		je2.accounts[0].debit_in_account_currency = allocated
		je2.accounts[0].debit = settlement_rate * allocated
		je2.accounts[1].exchange_rate = 1
		je2.accounts[1].credit = settlement_rate * allocated
		je2.accounts[1].credit_in_account_currency = settlement_rate * allocated
		je2.save()
		je2.submit()

		pr = self.create_payment_reconciliation(party_is_customer=False)
		pr.party = self.supplier
		pr.receivable_payable_account = self.creditors_usd
		pr.get_unreconciled_entries()

		self.assertEqual(len(pr.invoices), 1)
		self.assertEqual(len(pr.payments), 1)

		invoices = [invoice.as_dict() for invoice in pr.invoices]
		payments = [payment.as_dict() for payment in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		self.assertEqual(flt(pr.allocation[0].difference_amount), 800.0)
		pr.reconcile()

		gain_loss_journal = frappe.db.get_value(
			"Journal Entry Account",
			{
				"reference_type": "Journal Entry",
				"reference_name": je1.name,
				"party": self.supplier,
				"docstatus": 1,
			},
			"parent",
		)
		party_row = frappe.db.get_value(
			"Journal Entry Account",
			{"parent": gain_loss_journal, "account": self.creditors_usd, "party": self.supplier},
			["debit", "credit"],
			as_dict=True,
		)
		self.assertEqual(flt(party_row.debit), 0)
		self.assertEqual(flt(party_row.credit), 800)

		party_gl_entries = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_no": ["in", [je1.name, je2.name, gain_loss_journal]],
				"account": self.creditors_usd,
				"party": self.supplier,
				"is_cancelled": 0,
			},
			fields=["debit", "credit"],
		)
		outstanding_in_base = (amount - allocated) * invoice_rate
		self.assertEqual(flt(sum(row.credit - row.debit for row in party_gl_entries)), outstanding_in_base)

	def test_cr_note_split_across_invoices_floating_point_precision(self):
		"""Regression: when a credit note is split across multiple invoices, floating-point
		arithmetic (150 - 8.45 - 90.72 = 50.83000000000001) must not cause reconcile() to fail.

		The test environment rounds INR totals to whole rupees (smallest_currency_fraction_value=0),
		so the invoices are created with round-number totals (100, 200, 100) and then partially paid
		down to the decimal outstanding amounts (8.45, 90.72, 72.57) via payment entries.
		"""
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		# Create invoices on different posting dates to control sort-order in Payment Reconciliation
		# (invoices are sorted by posting_date ascending, so si_a is processed first).
		# Processing order 8.45 → 90.72 → 72.57 produces the float chain:
		#   150 - 8.45 = 141.55  →  141.55 - 90.72 = 50.83000000000001
		# The last allocation row will therefore carry allocated_amount = 50.83000000000001.
		si_a = self.create_sales_invoice(qty=1, rate=100, posting_date=add_days(nowdate(), -2))
		si_b = self.create_sales_invoice(qty=1, rate=200, posting_date=add_days(nowdate(), -1))
		si_c = self.create_sales_invoice(qty=1, rate=100, posting_date=nowdate())

		# Partially pay each invoice so the remaining outstanding is a clean decimal value.
		# INR rounds the invoice total to a whole rupee, so we achieve decimal outstandings
		# by subtracting a decimal-valued payment from the integer total:
		#   100 - 91.55 = 8.45
		#   200 - 109.28 = 90.72
		#   100 - 27.43 = 72.57
		for si, partial_paid in ((si_a, 91.55), (si_b, 109.28), (si_c, 27.43)):
			pe = get_payment_entry(si.doctype, si.name)
			pe.paid_amount = partial_paid
			pe.received_amount = partial_paid
			pe.references[0].allocated_amount = partial_paid
			pe.save().submit()

		cr_note = self.create_sales_invoice(
			qty=-1, rate=150, posting_date=nowdate(), do_not_save=True, do_not_submit=True
		)
		cr_note.is_return = 1
		cr_note = cr_note.save().submit()

		pr = self.create_payment_reconciliation()
		# Widen date range so all three invoices (oldest is -2 days) are fetched
		pr.from_invoice_date = add_days(nowdate(), -2)
		pr.to_invoice_date = nowdate()
		pr.from_payment_date = nowdate()
		pr.to_payment_date = nowdate()

		pr.get_unreconciled_entries()
		self.assertEqual(len(pr.invoices), 3)
		self.assertEqual(len(pr.payments), 1)

		invoices = [x.as_dict() for x in pr.invoices]
		payments = [x.as_dict() for x in pr.payments]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))

		# Credit note (150) covers all of si_a (8.45) and si_b (90.72), then partially si_c
		self.assertEqual(len(pr.allocation), 3)
		last_row = pr.allocation[-1]
		# Last allocated amount should be ~50.83 (possibly 50.83000000000001 due to float arithmetic)
		self.assertAlmostEqual(flt(last_row.allocated_amount), 50.83, places=2)

		# reconcile() must not raise "has been modified after you pulled it" due to float imprecision
		pr.reconcile()

		si_a.reload()
		si_b.reload()
		si_c.reload()
		self.assertEqual(si_a.outstanding_amount, 0)
		self.assertEqual(si_b.outstanding_amount, 0)
		# si_c is only partially settled: 72.57 - 50.83 = 21.74
		self.assertAlmostEqual(si_c.outstanding_amount, 21.74, places=2)

	def test_payment_reconciliation_limits_validation(self):
		pr = self.create_payment_reconciliation()

		# Negative invoice limit must raise ValidationError
		pr.invoice_limit = -1
		pr.payment_limit = 10
		with self.assertRaisesRegex(frappe.ValidationError, "Invoice Limit must be a non-negative integer"):
			pr.get_unreconciled_entries()

		# Invalid invoice limit string must raise ValidationError
		pr.invoice_limit = "not-an-int"
		with self.assertRaisesRegex(frappe.ValidationError, "Invoice Limit must be a non-negative integer"):
			pr.get_unreconciled_entries()

		# Negative payment limit must raise ValidationError
		pr.invoice_limit = 10
		pr.payment_limit = -1
		with self.assertRaisesRegex(frappe.ValidationError, "Payment Limit must be a non-negative integer"):
			pr.get_unreconciled_entries()

		# Invalid payment limit string must raise ValidationError
		pr.payment_limit = "not-an-int"
		with self.assertRaisesRegex(frappe.ValidationError, "Payment Limit must be a non-negative integer"):
			pr.get_unreconciled_entries()

		# Zero limit should be accepted without error (fetches all entries)
		pr.invoice_limit = 0
		pr.payment_limit = 0
		pr.get_unreconciled_entries()
		self.assertEqual(pr.invoice_limit, 0)
		self.assertEqual(pr.payment_limit, 0)

		# Valid string integers should be normalized to int
		pr.invoice_limit = "15"
		pr.payment_limit = "25"
		pr.get_unreconciled_entries()
		self.assertEqual(pr.invoice_limit, 15)
		self.assertEqual(pr.payment_limit, 25)


def create_fiscal_year(company, year_start_date, year_end_date):
	fy_docname = frappe.db.exists(
		"Fiscal Year", {"year_start_date": year_start_date, "year_end_date": year_end_date}
	)
	if not fy_docname:
		fy_doc = frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": f"{getdate(year_start_date).year}-{getdate(year_end_date).year}",
				"year_start_date": year_start_date,
				"year_end_date": year_end_date,
				"companies": [{"company": company}],
			}
		).save()
		return fy_doc
	else:
		fy_doc = frappe.get_doc("Fiscal Year", fy_docname)
		if not frappe.db.exists("Fiscal Year Company", {"parent": fy_docname, "company": company}):
			fy_doc.append("companies", {"company": company})
			fy_doc.save()
		return fy_doc


def make_period_closing_voucher(company, cost_center, posting_date=None, submit=True):
	from erpnext.accounts.doctype.account.test_account import create_account

	parent_account = frappe.db.get_value(
		"Account", {"company": company, "account_name": "Current Liabilities", "is_group": 1}, "name"
	)
	surplus_account = create_account(
		account_name="Reserve and Surplus",
		is_group=0,
		company=company,
		root_type="Liability",
		report_type="Balance Sheet",
		account_currency="INR",
		parent_account=parent_account,
		doctype="Account",
	)
	fy = get_fiscal_year(posting_date, company=company)
	pcv = frappe.get_doc(
		{
			"doctype": "Period Closing Voucher",
			"transaction_date": posting_date or today(),
			"period_start_date": fy[1],
			"period_end_date": fy[2],
			"company": company,
			"fiscal_year": fy[0],
			"cost_center": cost_center,
			"closing_account_head": surplus_account,
			"remarks": "test",
		}
	)
	pcv.insert()
	if submit:
		pcv.submit()

	return pcv


def make_user_restricted_to_company(user, company):
	if not frappe.db.exists("User", user):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": user,
				"first_name": user.split("@")[0],
				"roles": [{"role": "Accounts User"}],
			}
		).insert()
	frappe.permissions.add_user_permission("Company", company, user)
	return user
