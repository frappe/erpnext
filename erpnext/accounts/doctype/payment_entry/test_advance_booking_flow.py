# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""End-to-end journeys of advance booking: from the account types and the Company settings,
through the Payment Entry box, to invoices, reconciliation and the receivable/payable report.

Each journey checks the steps that must succeed, the steps that must be refused, and that
a refused step posts nothing. After the ledger moves, GL Entry, Payment Ledger Entry, the
stored outstanding and the report must agree.
"""

from collections import defaultdict

import frappe
from frappe.utils import flt, today

import erpnext
from erpnext.accounts.doctype.account.test_account import create_account
from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
from erpnext.accounts.doctype.payment_entry.payment_entry import get_party_details, get_payment_entry
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.party import get_party_account, get_party_accounts_with_advances
from erpnext.accounts.report.accounts_payable.accounts_payable import execute as payable_report
from erpnext.accounts.report.accounts_receivable.accounts_receivable import execute as receivable_report
from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.tests.utils import ERPNextTestSuite

COMPANY = "_Test Company"
DEBTORS = "Debtors - _TC"
CREDITORS = "Creditors - _TC"
CASH = "_Test Cash - _TC"
FLAG = "book_advance_payments_in_separate_party_account"


class AdvanceFlowMixin:
	"""Accounts, parties and checks shared by the advance journeys."""

	def setUp(self):
		self.received = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Flow Advance Received",
			company=COMPANY,
			account_type="Advance Received",
		)
		self.paid = create_account(
			parent_account="Current Assets - _TC",
			account_name="Flow Advance Paid",
			company=COMPANY,
			account_type="Advance Paid",
		)
		# Advances received go to the separate account; advances paid do not.
		self.set_company(received=1, paid=0)
		self.customer = (
			frappe.get_doc(
				{"doctype": "Customer", "customer_name": f"Flow Customer {frappe.generate_hash(length=6)}"}
			)
			.insert()
			.name
		)
		self.supplier = (
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": f"Flow Supplier {frappe.generate_hash(length=6)}",
					"supplier_group": "_Test Supplier Group",
				}
			)
			.insert()
			.name
		)

	def set_company(self, received, paid, received_account="default", paid_account="default"):
		"""Saved through the Company document, so its own checks run as for a user."""
		company = frappe.get_doc("Company", COMPANY)
		company.update(
			{
				"book_advance_received_in_separate_party_account": received,
				"book_advance_paid_in_separate_party_account": paid,
				"default_advance_received_account": self.received
				if received_account == "default"
				else received_account,
				"default_advance_paid_account": self.paid if paid_account == "default" else paid_account,
			}
		)
		company.save()

	def receipt(self, amount, choose=None):
		"""A customer advance as the form sends it: the box from the Company or as the user set it, and
		the account that goes with it."""
		return self.with_choice(
			create_payment_entry(
				party_type="Customer",
				party=self.customer,
				payment_type="Receive",
				paid_from=DEBTORS,
				paid_to=CASH,
				paid_amount=amount,
			),
			choose,
		)

	def supplier_payment(self, amount, choose=None):
		return self.with_choice(
			create_payment_entry(
				party_type="Supplier",
				party=self.supplier,
				payment_type="Pay",
				paid_from=CASH,
				paid_to=CREDITORS,
				paid_amount=amount,
			),
			choose,
		)

	def with_choice(self, payment, choose):
		"""Choosing a party fills in the box from the Company; clicking it swaps the party account."""
		if choose is None:
			payment.set_default_party_account()
			return payment
		payment.set(FLAG, choose)
		if payment.party_type in ("Customer", "Supplier"):
			accounts = get_party_account(payment.party_type, payment.party, COMPANY, include_advance=True)
			account = accounts[1] if choose and len(accounts) > 1 else accounts[0]
			payment.set(payment.party_account_field, account)
		return payment

	def reconcile(self, party_type, party, party_account, invoice, payment, advance=None):
		pr = frappe.get_doc("Payment Reconciliation")
		pr.update(
			{
				"company": COMPANY,
				"party_type": party_type,
				"party": party,
				"receivable_payable_account": party_account,
				# As the form fills it in: the Company's current advance account.
				"default_advance_account": advance,
			}
		)
		pr.get_unreconciled_entries()
		invoices = [x.as_dict() for x in pr.invoices if x.invoice_number == invoice]
		payments = [x.as_dict() for x in pr.payments if x.reference_name == payment]
		self.assertTrue(invoices and payments, "the invoice and the advance must be offered")
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

	@staticmethod
	def allocate_in_full(invoice):
		"""As a user does after removing advance rows: allocate the rest to the invoice."""
		left = invoice.rounded_total or invoice.grand_total
		for row in invoice.advances:
			row.allocated_amount = min(row.advance_amount, left)
			left -= row.allocated_amount

	def report_rows(self, party_type, party):
		report = receivable_report if party_type == "Customer" else payable_report
		return [row for row in report(self.report_filters(party_type, party))[1] if isinstance(row, dict)]

	@staticmethod
	def report_filters(party_type: str, party: str) -> frappe._dict:
		return frappe._dict(
			company=COMPANY,
			party_type=party_type,
			party=[party],
			report_date=today(),
			range="30, 60, 90, 120",
			ageing_based_on="Posting Date",
		)

	# ------------------------------------------------------------ checks

	def assertBooked(self, payment, flag, account):
		self.assertEqual(payment.get(FLAG), flag)
		self.assertEqual(payment.paid_from if payment.payment_type == "Receive" else payment.paid_to, account)

	def assertNothingPosted(self, doc):
		self.assertFalse(doc.name and frappe.db.exists("GL Entry", {"voucher_no": doc.name}))
		self.assertFalse(doc.name and frappe.db.exists("Payment Ledger Entry", {"voucher_no": doc.name}))

	def assertOutstanding(self, invoice, amount):
		self.assertEqual(
			flt(frappe.db.get_value(invoice.doctype, invoice.name, "outstanding_amount")), amount
		)

	def assertUnallocated(self, payment, amount):
		self.assertEqual(
			flt(frappe.db.get_value("Payment Entry", payment.name, "unallocated_amount")), amount
		)

	def assertLedgersAgree(self, party_type: str, party: str):
		"""GL and payment ledger net the same per account, payment ledger rows carry their
		account's side, and the stored outstanding and the report match the payment ledger."""
		side = erpnext.get_party_account_type(party_type)
		sign = 1 if side == "Receivable" else -1
		party_accounts = set(
			frappe.get_all(
				"Account",
				filters={"company": COMPANY, "account_type": ["in", erpnext.get_side_account_types(side)]},
				pluck="name",
			)
		)

		gl_by_account = defaultdict(float)
		for row in frappe.get_all(
			"GL Entry",
			filters={"party_type": party_type, "party": party, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		):
			if row.account in party_accounts:
				gl_by_account[row.account] += sign * (row.debit - row.credit)

		ple = frappe.get_all(
			"Payment Ledger Entry",
			filters={"party_type": party_type, "party": party, "delinked": 0},
			fields=["account", "account_type", "amount", "against_voucher_type", "against_voucher_no"],
		)
		ple_by_account = defaultdict(float)
		by_voucher = defaultdict(float)
		for row in ple:
			self.assertEqual(row.account_type, side, f"payment ledger side of {row.account}")
			ple_by_account[row.account] += row.amount
			by_voucher[(row.against_voucher_type, row.against_voucher_no)] += row.amount

		self.assertEqual(rounded(gl_by_account), rounded(ple_by_account))

		for (voucher_type, voucher_no), amount in by_voucher.items():
			if voucher_type in ("Sales Invoice", "Purchase Invoice"):
				stored = frappe.db.get_value(voucher_type, voucher_no, ["docstatus", "outstanding_amount"])
				if stored[0] == 1:
					self.assertEqual(flt(stored[1], 2), flt(amount, 2), f"outstanding of {voucher_no}")
			elif voucher_type == "Payment Entry":
				if frappe.db.get_value(voucher_type, voucher_no, "docstatus") == 1:
					self.assertEqual(
						flt(open_advance(voucher_no), 2), flt(-amount, 2), f"open advance {voucher_no}"
					)

		reported = sum(flt(row.get("outstanding")) for row in self.report_rows(party_type, party))
		self.assertEqual(flt(reported, 2), flt(sum(ple_by_account.values()), 2), "report outstanding")


def open_advance(payment_entry: str) -> float:
	"""What the payment ledger still holds against the payment: unallocated, or allocated to an order."""
	payment = frappe.get_doc("Payment Entry", payment_entry)
	on_orders = sum(
		row.allocated_amount
		for row in payment.references
		if row.reference_doctype in ("Sales Order", "Purchase Order")
	)
	return payment.unallocated_amount + on_orders


def rounded(balances: dict) -> dict:
	return {account: flt(amount, 2) for account, amount in balances.items() if flt(amount, 2)}


class TestAdvanceBookingFlow(AdvanceFlowMixin, ERPNextTestSuite):
	def test_customer_advance_while_the_received_side_is_on(self):
		self.assertTrue(get_party_details(COMPANY, "Customer", self.customer, today())[FLAG])
		self.assertFalse(get_party_details(COMPANY, "Supplier", self.supplier, today())[FLAG])

		receipt = self.receipt(100)
		receipt.save()
		self.assertBooked(receipt, flag=1, account=self.received)

		# The box says advance account, the user picks the regular one: refused, nothing posted.
		receipt.paid_from = DEBTORS
		with self.assertRaisesRegex(frappe.ValidationError, "must be an account of type Advance Received"):
			receipt.submit()
		self.assertNothingPosted(receipt)

		receipt.reload()
		receipt.submit()
		self.assertLedgersAgree("Customer", self.customer)
		self.assertEqual(
			[(row.party_account, row.outstanding) for row in self.report_rows("Customer", self.customer)],
			[(self.received, -100)],
		)

		# A payment against the invoice cannot be ticked as an advance.
		invoice = create_sales_invoice(customer=self.customer, qty=1, rate=60)
		invoice_payment = self.with_choice(get_payment_entry("Sales Invoice", invoice.name), 1)
		invoice_payment.update({"reference_no": "flow", "reference_date": today()})
		with self.assertRaisesRegex(frappe.ValidationError, "booked in the party account"):
			invoice_payment.insert()
		self.assertOutstanding(invoice, 60)

		self.reconcile("Customer", self.customer, DEBTORS, invoice.name, receipt.name, advance=self.received)
		self.assertOutstanding(invoice, 0)
		self.assertUnallocated(receipt, 40)
		self.assertLedgersAgree("Customer", self.customer)
		self.assertEqual(
			[(row.party_account, row.outstanding) for row in self.report_rows("Customer", self.customer)],
			[(self.received, -40)],
		)

	def test_customer_pays_normally_while_the_received_side_is_on(self):
		advance = self.receipt(70, choose=0)
		advance.save().submit()
		self.assertBooked(advance, flag=0, account=DEBTORS)

		# The box says regular account, the user picks the advance one: refused, nothing posted.
		draft = self.receipt(30, choose=0)
		draft.save()
		draft.paid_from = self.received
		with self.assertRaisesRegex(frappe.ValidationError, "is an advance account"):
			draft.submit()
		self.assertNothingPosted(draft)

		invoice = create_sales_invoice(customer=self.customer, qty=1, rate=70)
		self.reconcile("Customer", self.customer, DEBTORS, invoice.name, advance.name, advance=self.received)
		self.assertOutstanding(invoice, 0)
		self.assertFalse(frappe.db.exists("GL Entry", {"voucher_no": advance.name, "account": self.received}))

		# A payment against an invoice, submitted without a save first, is a normal payment.
		invoice = create_sales_invoice(customer=self.customer, qty=1, rate=50)
		payment = get_payment_entry("Sales Invoice", invoice.name)
		payment.update({"reference_no": "flow", "reference_date": today()})
		payment.submit()
		self.assertBooked(payment, flag=0, account=DEBTORS)
		self.assertOutstanding(invoice, 0)
		self.assertLedgersAgree("Customer", self.customer)

	def test_supplier_advance_while_the_paid_side_is_off(self):
		self.assertFalse(get_party_details(COMPANY, "Supplier", self.supplier, today())[FLAG])

		normal = self.supplier_payment(80)
		normal.save().submit()
		self.assertBooked(normal, flag=0, account=CREDITORS)

		# An API client ticks the box but sends the regular account: refused.
		api = self.supplier_payment(10)
		api.set(FLAG, 1)
		with self.assertRaisesRegex(frappe.ValidationError, "must be an account of type Advance Paid"):
			api.save()

		ticked = self.supplier_payment(60, choose=1)
		ticked.save().submit()
		self.assertBooked(ticked, flag=1, account=self.paid)

		# The supplier's own advance account comes before the Company's.
		own = create_account(
			parent_account="Current Assets - _TC",
			account_name="Flow Supplier Own Advance Paid",
			company=COMPANY,
			account_type="Advance Paid",
		)
		supplier = frappe.get_doc("Supplier", self.supplier)
		supplier.append("accounts", {"company": COMPANY, "advance_account": own})
		supplier.save()
		own_ticked = self.supplier_payment(50, choose=1)
		own_ticked.save().submit()
		self.assertBooked(own_ticked, flag=1, account=own)

		# With no advance account anywhere, the box stays on the regular account: refused.
		supplier.reload()
		supplier.accounts = []
		supplier.save()
		self.set_company(received=1, paid=0, paid_account=None)
		refused = self.supplier_payment(20, choose=1)
		with self.assertRaisesRegex(frappe.ValidationError, "must be an account of type Advance Paid"):
			refused.save()
		self.assertNothingPosted(refused)

		# Both advances, in two advance accounts, are applied to one invoice.
		invoice = make_purchase_invoice(supplier=self.supplier, qty=1, rate=110, do_not_submit=True)
		invoice.set_advances()
		invoice.advances = [
			row for row in invoice.advances if row.reference_name in (ticked.name, own_ticked.name)
		]
		self.assertEqual(len(invoice.advances), 2)
		self.allocate_in_full(invoice)
		invoice.save().submit()
		self.assertOutstanding(invoice, 0)
		self.assertUnallocated(ticked, 0)
		self.assertUnallocated(own_ticked, 0)
		self.assertLedgersAgree("Supplier", self.supplier)

		# The box is for customers and suppliers only.
		employee_payment = create_payment_entry(
			party_type="Employee",
			party=frappe.db.get_value("Employee", {"company": COMPANY}),
			payment_type="Pay",
			paid_from=CASH,
			paid_to=CREDITORS,
			paid_amount=20,
		)
		self.with_choice(employee_payment, 1).save()
		self.assertFalse(employee_payment.get(FLAG))

	def test_order_advance_is_applied_to_its_invoice(self):
		order = make_sales_order(customer=self.customer, qty=1, rate=500)
		advance = get_payment_entry("Sales Order", order.name, bank_account=CASH)
		self.assertBooked(advance, flag=1, account=self.received)
		advance.update({"reference_no": "flow", "reference_date": today()})
		advance.submit()
		self.assertLedgersAgree("Customer", self.customer)

		invoice = make_sales_invoice(order.name)
		invoice.set_advances()
		self.assertEqual([row.reference_name for row in invoice.advances], [advance.name])
		invoice.insert().submit()
		self.assertOutstanding(invoice, flt(invoice.rounded_total or invoice.grand_total) - 500)
		self.assertUnallocated(advance, 0)
		self.assertLedgersAgree("Customer", self.customer)

	def test_settings_changed_after_posting(self):
		kept = self.receipt(90)
		kept.save()
		rechecked = self.receipt(40)
		rechecked.save()
		self.set_company(received=0, paid=0)

		# The Company setting only fills in a new payment: a draft keeps its booking when saved again.
		kept.reload()
		kept.submit()
		self.assertBooked(kept, flag=1, account=self.received)
		rechecked.reload()
		rechecked.save().submit()
		self.assertBooked(rechecked, flag=1, account=self.received)

		# The Company moves to a newer advance account: the advance in the earlier one is still applied.
		newer = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Flow Newer Advance Received",
			company=COMPANY,
			account_type="Advance Received",
		)
		self.set_company(received=1, paid=0, received_account=newer)
		invoice = create_sales_invoice(customer=self.customer, qty=1, rate=50, do_not_submit=True)
		invoice.set_advances()
		invoice.advances = [row for row in invoice.advances if row.reference_name == kept.name]
		self.assertTrue(invoice.advances, "the advance in the earlier account must be offered")
		self.allocate_in_full(invoice)
		invoice.save().submit()
		self.assertOutstanding(invoice, 0)
		self.assertUnallocated(kept, 40)

		# The side is turned off and the advance account cleared: reconciliation still finds it.
		self.set_company(received=0, paid=0, received_account=None)
		invoice = create_sales_invoice(customer=self.customer, qty=1, rate=30)
		self.reconcile("Customer", self.customer, DEBTORS, invoice.name, kept.name)
		self.assertOutstanding(invoice, 0)
		self.assertUnallocated(kept, 10)
		self.assertLedgersAgree("Customer", self.customer)
		self.assertIn(
			(self.received, -10),
			[(row.party_account, row.outstanding) for row in self.report_rows("Customer", self.customer)],
		)

		# A user who cannot read the earlier advance account is refused, not shown a partial list.
		user = "flow_advance_restricted@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "Flow", "roles": [{"role": "Accounts User"}]}
			).insert()
		frappe.permissions.add_user_permission("Account", DEBTORS, user)
		pr = frappe.get_doc(
			{
				"doctype": "Payment Reconciliation",
				"company": COMPANY,
				"party_type": "Customer",
				"party": self.customer,
				"receivable_payable_account": DEBTORS,
			}
		)
		frappe.set_user(user)
		try:
			with self.assertRaises(frappe.PermissionError):
				get_party_accounts_with_advances("Customer", self.customer, COMPANY)
			with self.assertRaises(frappe.PermissionError):
				pr.get_unreconciled_entries()
		finally:
			frappe.set_user("Administrator")

	def test_advance_accounts_are_set_up_by_type(self):
		for name, parent, account_type, root in (
			("Flow Wrong Received", "Current Assets - _TC", "Advance Received", "Liability"),
			("Flow Wrong Paid", "Current Liabilities - _TC", "Advance Paid", "Asset"),
		):
			account = frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": name,
					"parent_account": parent,
					"company": COMPANY,
					"account_type": account_type,
				}
			)
			with self.assertRaisesRegex(frappe.ValidationError, f"must be under {root}"):
				account.insert()

		# Only an account of the advance type of its side can be an advance account.
		for field, account in (
			("default_advance_received_account", DEBTORS),
			("default_advance_paid_account", self.received),
		):
			company = frappe.get_doc("Company", COMPANY)
			company.set(field, account)
			with self.assertRaisesRegex(frappe.ValidationError, "invalid"):
				company.save()
		for doctype, party, account, account_type in (
			("Customer", self.customer, DEBTORS, "Advance Received"),
			("Supplier", self.supplier, self.received, "Advance Paid"),
		):
			doc = frappe.get_doc(doctype, party)
			doc.append("accounts", {"company": COMPANY, "advance_account": account})
			with self.assertRaisesRegex(frappe.ValidationError, f"must be of type {account_type}"):
				doc.save()

		# A journal row on an advance account needs a party of the account's side.
		entry = make_journal_entry(CASH, self.received, 30, save=False)
		with self.assertRaisesRegex(frappe.ValidationError, "Party Type and Party is required"):
			entry.insert()
		entry.accounts[1].update({"party_type": "Supplier", "party": self.supplier})
		with self.assertRaisesRegex(frappe.ValidationError, "have different account types"):
			entry.insert()
		entry.accounts[1].update({"party_type": "Customer", "party": self.customer, "is_advance": "Yes"})
		frappe.clear_messages()
		entry.insert().submit()
		self.assertIn("not recommended", str(frappe.get_message_log()))
		self.assertLedgersAgree("Customer", self.customer)

		# Once posted, the account cannot move to the other side; within its side it can.
		account = frappe.get_doc("Account", self.received)
		account.account_type = "Payable"
		with self.assertRaisesRegex(frappe.ValidationError, "Cannot change"):
			account.save()
		account.reload()
		account.account_type = "Receivable"
		account.save()
		account.account_type = "Advance Received"
		account.save()

		entry.cancel()
		self.assertLedgersAgree("Customer", self.customer)

	def test_upgrade_gives_advance_accounts_their_type(self):
		from erpnext.patches.v17_0.set_advance_account_types import execute

		legacy = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Flow Legacy Advance Received",
			company=COMPANY,
			account_type="Receivable",
		)
		# Before the upgrade an advance account was a Receivable account. The Company now
		# refuses one, so the data of the earlier version is written directly.
		frappe.db.set_value("Company", COMPANY, "default_advance_received_account", legacy)

		execute()
		self.assertEqual(frappe.db.get_value("Account", legacy, "account_type"), "Advance Received")
		self.assertEqual(frappe.db.get_value("Account", DEBTORS, "account_type"), "Receivable")

		self.set_company(received=1, paid=0, received_account=legacy)
		receipt = self.receipt(100)
		receipt.save().submit()
		self.assertBooked(receipt, flag=1, account=legacy)
		invoice = create_sales_invoice(customer=self.customer, qty=1, rate=100)
		self.reconcile("Customer", self.customer, DEBTORS, invoice.name, receipt.name, advance=legacy)
		self.assertOutstanding(invoice, 0)
		self.assertLedgersAgree("Customer", self.customer)

	def test_upgrade_keeps_the_type_of_an_advance_account_with_an_open_invoice(self):
		from erpnext.patches.v17_0.set_advance_account_types import execute

		legacy = self.legacy_advance_account("Flow Legacy Advance With Invoice")
		create_sales_invoice(customer=self.customer, debit_to=legacy, qty=1, rate=100)

		execute()
		self.assertUnlinked(legacy)

	def test_upgrade_retypes_an_advance_account_whose_invoices_are_settled(self):
		from erpnext.patches.v17_0.set_advance_account_types import execute

		legacy = self.legacy_advance_account("Flow Legacy Advance Settled")
		invoice = create_sales_invoice(customer=self.customer, debit_to=legacy, qty=1, rate=100)
		payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=CASH)
		payment.update({"reference_no": "Flow", "reference_date": today()})
		payment.insert().submit()

		execute()
		self.assertEqual(frappe.db.get_value("Account", legacy, "account_type"), "Advance Received")
		self.assertEqual(frappe.db.get_value("Company", COMPANY, "default_advance_received_account"), legacy)
		self.assertOutstanding(invoice, 0)

	def test_upgrade_finds_the_advance_account_of_a_refund(self):
		from erpnext.patches.v17_0.set_advance_account_types import execute

		legacy = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Flow Legacy Advance Refunded",
			company=COMPANY,
			account_type="Receivable",
		)
		refund = create_payment_entry(
			party_type="Customer",
			party=self.customer,
			payment_type="Pay",
			paid_from=CASH,
			paid_to=DEBTORS,
			paid_amount=50,
		)
		refund.submit()
		# An advance refunded before the upgrade: its party account is paid_to.
		frappe.db.set_value("Payment Entry", refund.name, {"paid_to": legacy, FLAG: 1})

		execute()
		self.assertEqual(frappe.db.get_value("Account", legacy, "account_type"), "Advance Received")

	def test_upgrade_keeps_the_type_of_an_advance_account_under_assets(self):
		from erpnext.patches.v17_0.set_advance_account_types import execute

		legacy = self.legacy_advance_account(
			"Flow Legacy Advance Under Assets", parent="Current Assets - _TC"
		)

		execute()
		self.assertUnlinked(legacy)

	def legacy_advance_account(self, account_name, parent="Current Liabilities - _TC"):
		"""A Receivable account that the Company and the customer use for advances, as before the
		upgrade. Both now refuse one, so the data of the earlier version is written directly."""
		account = create_account(
			parent_account=parent, account_name=account_name, company=COMPANY, account_type="Receivable"
		)
		frappe.db.set_value("Company", COMPANY, "default_advance_received_account", account)
		frappe.get_doc(
			{
				"doctype": "Party Account",
				"parenttype": "Customer",
				"parentfield": "accounts",
				"parent": self.customer,
				"company": COMPANY,
				"advance_account": account,
				"idx": 1,
			}
		).db_insert()
		return account

	def assertUnlinked(self, account):
		"""The account keeps its type and is no longer an advance account of the company or the customer,
		so the customer can be saved and its next advance is booked in the party account."""
		self.assertEqual(frappe.db.get_value("Account", account, "account_type"), "Receivable")
		self.assertFalse(frappe.db.get_value("Company", COMPANY, "default_advance_received_account"))
		self.assertFalse(frappe.db.exists("Party Account", {"advance_account": account}))
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{
					"reference_doctype": "Company",
					"reference_name": COMPANY,
					"content": ["like", f"%{account}%"],
				},
			)
		)

		frappe.get_doc("Customer", self.customer).save()
		receipt = self.receipt(100)
		receipt.save().submit()
		self.assertBooked(receipt, flag=0, account=DEBTORS)
