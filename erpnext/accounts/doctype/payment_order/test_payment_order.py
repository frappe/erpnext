# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt


import frappe
from frappe.utils import flt, getdate

from erpnext.accounts.doctype.bank_transaction.test_bank_transaction import (
	create_bank_account,
	create_gl_account,
)
from erpnext.accounts.doctype.payment_entry.payment_entry import (
	get_payment_entry,
	make_payment_order,
)
from erpnext.accounts.doctype.payment_order.payment_order import (
	make_payment_entry,
	make_payment_records,
)
from erpnext.accounts.doctype.payment_request.payment_request import (
	make_payment_order as make_payment_order_from_payment_request,
)
from erpnext.accounts.doctype.payment_request.payment_request import (
	make_payment_request,
)
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.buying.doctype.purchase_order.mapper import make_purchase_invoice as make_pi_from_po
from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
from erpnext.tests.utils import ERPNextTestSuite


class TestPaymentOrder(ERPNextTestSuite):
	def setUp(self):
		# generate and use a uniq hash identifier for 'Bank Account' and it's linked GL 'Account' to avoid validation error
		uniq_identifier = frappe.generate_hash(length=10)
		self.gl_account = create_gl_account("_Test Bank " + uniq_identifier)
		self.bank_account = create_bank_account(
			gl_account=self.gl_account, bank_account_name="Checking Account " + uniq_identifier
		)
		frappe.db.set_value(
			"Bank Account", self.bank_account, {"is_company_account": 1, "company": "_Test Company"}
		)

	def test_payment_order_creation_against_payment_entry(self):
		purchase_invoice = make_purchase_invoice()
		payment_entry = get_payment_entry(
			"Purchase Invoice", purchase_invoice.name, bank_account=self.gl_account
		)
		payment_entry.reference_no = "_Test_Payment_Order"
		payment_entry.reference_date = getdate()
		payment_entry.party_bank_account = self.bank_account
		payment_entry.insert()
		payment_entry.submit()

		doc = create_payment_order_against_payment_entry(payment_entry, "Payment Entry", self.bank_account)
		reference_doc = doc.get("references")[0]
		self.assertEqual(reference_doc.reference_name, payment_entry.name)
		self.assertEqual(reference_doc.reference_doctype, "Payment Entry")
		self.assertEqual(reference_doc.supplier, "_Test Supplier")
		self.assertEqual(reference_doc.amount, 250)
		self.assertEqual(doc.status, "Completed")

	def test_payment_order_from_payment_entry_uses_its_own_naming_series(self):
		payment_entry = self.make_payment_entry()

		payment_order = make_payment_order(payment_entry.name)
		payment_order.company_bank_account = self.bank_account
		payment_order.insert()

		self.assertEqual(payment_order.naming_series, "PMO-")
		self.assertTrue(payment_order.name.startswith("PMO-"))

	def test_payment_order_references_must_be_submitted_and_not_in_another_order(self):
		payment_entry = self.make_payment_entry()
		create_payment_order_against_payment_entry(payment_entry, "Payment Entry", self.bank_account)

		second_order = make_payment_order(payment_entry.name)
		second_order.company_bank_account = self.bank_account
		self.assertRaisesRegex(frappe.ValidationError, "is already in Payment Order", second_order.insert)

		draft_payment_request = self.make_payment_request(submit_doc=0)
		payment_order = make_payment_order_from_payment_request(draft_payment_request.name)
		payment_order.company_bank_account = self.bank_account
		self.assertRaisesRegex(frappe.ValidationError, "must be submitted", payment_order.insert)

	def test_payment_order_accepts_payment_request_without_company(self):
		payment_request = self.make_payment_request()
		payment_request.db_set("company", None)

		payment_order = make_payment_order_from_payment_request(payment_request.name)
		payment_order.company = "_Test Company"
		payment_order.company_bank_account = self.bank_account
		payment_order.insert()
		self.assertEqual(payment_order.references[0].payment_request, payment_request.name)

	def test_payment_entry_order_ignores_payment_request_order_with_same_reference_name(self):
		payment_request = self.make_payment_request()
		request_order = make_payment_order_from_payment_request(payment_request.name)
		request_order.company_bank_account = self.bank_account
		request_order.insert()
		request_order.submit()

		payment_entry = self.make_payment_entry()
		frappe.db.set_value(
			"Payment Order Reference", request_order.references[0].name, "reference_name", payment_entry.name
		)

		payment_order = make_payment_order(payment_entry.name)
		payment_order.company_bank_account = self.bank_account
		payment_order.insert()
		self.assertEqual(payment_order.references[0].reference_name, payment_entry.name)

	def test_payment_order_keeps_payment_request_status(self):
		payment_request = self.make_payment_request()
		payment_entry = payment_request.create_payment_entry(submit=False)
		payment_entry.paid_amount = payment_entry.received_amount = 400
		payment_entry.references[0].allocated_amount = 400
		payment_entry.submit()

		payment_order = make_payment_order_from_payment_request(payment_request.name)
		payment_order.company_bank_account = self.bank_account
		payment_order.insert()
		payment_order.submit()
		self.assertEqual(payment_order.references[0].amount, 600)
		self.assertEqual(
			frappe.db.get_value("Payment Request", payment_request.name, "status"), "Payment Ordered"
		)

		payment_order.cancel()
		self.assertEqual(
			frappe.db.get_value("Payment Request", payment_request.name, "status"), "Partially Paid"
		)

		payment_request.reload()
		payment_request.create_payment_entry()
		paid_order = make_payment_order_from_payment_request(payment_request.name)
		paid_order.company_bank_account = self.bank_account
		self.assertRaisesRegex(frappe.ValidationError, "is already paid", paid_order.insert)

	def test_payment_entry_from_payment_order_updates_payment_request(self):
		payment_request = self.make_payment_request()
		payment_order = self.make_submitted_payment_order(payment_request)

		make_payment_records(payment_order.name, "_Test Supplier")
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Payments are already created",
			make_payment_records,
			payment_order.name,
			"_Test Supplier",
		)

		payment_entry = self.get_order_payment_entry(payment_order)
		self.assertEqual(payment_entry.references[0].payment_request, payment_request.name)
		self.assertEqual(payment_entry.party_bank_account, payment_request.bank_account)
		payment_entry.submit()
		self.assertEqual(
			frappe.db.get_value("Payment Request", payment_request.name, ["status", "outstanding_amount"]),
			("Paid", 0),
		)

		payment_entry.cancel()
		self.assertEqual(
			frappe.db.get_value("Payment Request", payment_request.name, ["status", "outstanding_amount"]),
			("Payment Ordered", 1000),
		)
		self.assertIsNone(
			frappe.db.get_value(
				"Payment Order Reference", {"parent": payment_order.name}, "payment_reference"
			)
		)

		make_payment_records(payment_order.name, "_Test Supplier")
		draft_payment_entry = frappe.db.get_value(
			"Payment Order Reference", {"parent": payment_order.name}, "payment_reference"
		)
		frappe.delete_doc("Payment Entry", draft_payment_entry)
		self.assertIsNone(
			frappe.db.get_value(
				"Payment Order Reference", {"parent": payment_order.name}, "payment_reference"
			)
		)

	def test_payment_order_status_follows_its_submitted_payments(self):
		def status():
			return frappe.db.get_value("Payment Order", payment_order.name, "status")

		cash_request = self.make_payment_request()
		cash_request.db_set("mode_of_payment", "Cash")
		payment_order = make_payment_order_from_payment_request(cash_request.name)
		payment_order = make_payment_order_from_payment_request(
			self.make_payment_request().name, payment_order
		)
		payment_order.company_bank_account = self.bank_account
		payment_order.insert()
		self.assertEqual(status(), "Draft")
		payment_order.submit()
		self.assertEqual(status(), "Pending")

		make_payment_records(payment_order.name, "_Test Supplier", "Cash")
		first_payment = self.get_order_payment_entry(payment_order)
		self.assertEqual(status(), "Pending")
		first_payment.submit()
		self.assertEqual(status(), "Partially Paid")

		make_payment_records(payment_order.name, "_Test Supplier")
		frappe.get_doc("Payment Entry", {"payment_order": payment_order.name, "docstatus": 0}).submit()
		self.assertEqual(status(), "Completed")

		first_payment.reload().cancel()
		self.assertEqual(status(), "Partially Paid")

	def test_payment_made_from_an_order_cannot_be_ordered_again(self):
		payment_order = self.make_submitted_payment_order(self.make_payment_request())
		make_payment_records(payment_order.name, "_Test Supplier")
		payment_entry = self.get_order_payment_entry(payment_order)
		payment_entry.submit()

		second_order = make_payment_order(payment_entry.name)
		second_order.company_bank_account = self.bank_account
		second_order.insert()
		self.assertRaisesRegex(
			frappe.ValidationError, "is already in another Payment Order", second_order.submit
		)

	def test_payment_order_submit_rereads_payment_request_status(self):
		payment_request = self.make_payment_request()
		payment_order = make_payment_order_from_payment_request(payment_request.name)
		payment_order.company_bank_account = self.bank_account
		payment_order.insert()

		frappe.db.set_value("Payment Request", payment_request.name, "status", "Payment Ordered")
		self.assertRaisesRegex(
			frappe.ValidationError, "is already in another Payment Order", payment_order.submit
		)

	def test_payment_order_submit_rereads_payment_entry_order_status(self):
		payment_entry = self.make_payment_entry()
		payment_order = make_payment_order(payment_entry.name)
		payment_order.company_bank_account = self.bank_account
		payment_order.insert()

		frappe.db.set_value("Payment Entry", payment_entry.name, "payment_order_status", "Payment Ordered")
		self.assertRaisesRegex(
			frappe.ValidationError, "is already in another Payment Order", payment_order.submit
		)

	def test_payment_entry_skips_rows_claimed_after_payment_order_was_loaded(self):
		payment_order = self.make_submitted_payment_order(self.make_payment_request())

		loaded_order = frappe.get_doc("Payment Order", payment_order.name)
		make_payment_records(payment_order.name, "_Test Supplier")
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Payments are already created",
			make_payment_entry,
			loaded_order,
			"_Test Supplier",
		)
		self.assertEqual(frappe.db.count("Payment Entry", {"payment_order": payment_order.name}), 1)

	def test_partial_payment_entry_from_payment_order_updates_payment_request(self):
		payment_request = self.make_payment_request()
		payment_order = self.make_submitted_payment_order(payment_request)
		make_payment_records(payment_order.name, "_Test Supplier")

		payment_entry = self.get_order_payment_entry(payment_order)
		payment_entry.references[0].allocated_amount = 400
		payment_entry.paid_amount = payment_entry.received_amount = 400
		payment_entry.submit()
		self.assertEqual(
			frappe.db.get_value("Payment Request", payment_request.name, ["status", "outstanding_amount"]),
			("Partially Paid", 600),
		)
		self.assertEqual(frappe.db.get_value("Payment Order", payment_order.name, "status"), "Partially Paid")

		# the rest is paid from the order
		make_payment_records(payment_order.name, "_Test Supplier")
		rest = frappe.get_doc("Payment Entry", {"payment_order": payment_order.name, "docstatus": 0})
		self.assertEqual(rest.references[0].allocated_amount, 600)
		rest.delete()

		payment_entry.cancel()
		self.assertEqual(
			frappe.db.get_value("Payment Request", payment_request.name, ["status", "outstanding_amount"]),
			("Payment Ordered", 1000),
		)

		# paid through the request itself, the order follows
		payment_request.reload().create_payment_entry()
		self.assertEqual(frappe.db.get_value("Payment Order", payment_order.name, "status"), "Completed")

	def test_payment_entry_for_foreign_currency_supplier_from_company_currency_bank(self):
		payment_entry = self.make_usd_payment_entry()

		self.assertEqual(
			(payment_entry.paid_from_account_currency, payment_entry.received_amount), ("INR", 100)
		)
		self.assertEqual(
			payment_entry.paid_amount,
			flt(100 * payment_entry.target_exchange_rate, payment_entry.precision("paid_amount")),
		)

	def test_payment_entry_for_foreign_currency_supplier_from_foreign_currency_bank(self):
		frappe.db.set_value("Account", self.gl_account, "account_currency", "USD")
		payment_entry = self.make_usd_payment_entry()

		self.assertEqual((payment_entry.paid_amount, payment_entry.received_amount), (100, 100))

	def test_ordered_payment_request_is_left_to_its_payment_order(self):
		# paying the invoice billed from the ordered PO doesn't take the order's request
		purchase_order = create_purchase_order(rate=1000)
		self.make_supplier_bank_account()
		payment_request = make_payment_request(
			dt="Purchase Order", dn=purchase_order.name, mute_email=1, submit_doc=1, return_doc=1
		)
		self.make_submitted_payment_order(payment_request)
		purchase_invoice = make_pi_from_po(purchase_order.name).insert().submit()

		payment_entry = get_payment_entry(
			"Purchase Invoice", purchase_invoice.name, bank_account=self.gl_account
		)
		self.assertFalse(payment_entry.references[0].payment_request)

		# nor does reconciling a payment with the ordered invoice
		payment_request = self.make_payment_request()
		self.make_submitted_payment_order(payment_request)

		payment_entry = frappe.new_doc("Payment Entry")
		payment_entry.update(
			{
				"payment_type": "Pay",
				"company": "_Test Company",
				"party_type": "Supplier",
				"party": "_Test Supplier",
				"paid_from": "Cash - _TC",
				"paid_to": "Creditors - _TC",
				"paid_amount": 1000,
				"received_amount": 1000,
			}
		)
		payment_entry.insert().submit()

		reconciliation = frappe.new_doc("Payment Reconciliation")
		reconciliation.update(
			{
				"company": "_Test Company",
				"party_type": "Supplier",
				"party": "_Test Supplier",
				"receivable_payable_account": "Creditors - _TC",
			}
		)
		reconciliation.get_unreconciled_entries()
		reconciliation.allocate_entries(
			frappe._dict(
				invoices=[
					row.as_dict()
					for row in reconciliation.invoices
					if row.invoice_number == payment_request.reference_name
				],
				payments=[
					row.as_dict()
					for row in reconciliation.payments
					if row.reference_name == payment_entry.name
				],
			)
		)
		reconciliation.reconcile()

		self.assertEqual(
			frappe.db.get_value("Payment Request", payment_request.name, ["status", "outstanding_amount"]),
			("Payment Ordered", 1000),
		)

	def make_usd_payment_entry(self):
		"""Return the submitted Payment Entry that pays a USD 100 invoice booked at 80."""
		purchase_invoice = make_purchase_invoice(
			supplier="_Test Supplier USD",
			credit_to="_Test Payable USD - _TC",
			currency="USD",
			conversion_rate=80,
			qty=1,
			rate=100,
		)
		payment_request = make_payment_request(
			dt="Purchase Invoice",
			dn=purchase_invoice.name,
			party_type="Supplier",
			party="_Test Supplier USD",
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)
		payment_order = make_payment_order_from_payment_request(payment_request.name)
		payment_order.company_bank_account = self.bank_account
		payment_order.references[0].bank_account = self.bank_account
		payment_order.insert()
		payment_order.submit()
		make_payment_records(payment_order.name, "_Test Supplier USD")

		payment_entry = self.get_order_payment_entry(payment_order)
		payment_entry.submit()
		purchase_invoice.reload()
		self.assertEqual(purchase_invoice.outstanding_amount, 0)
		self.assertEqual(
			frappe.db.get_value("Payment Request", payment_request.name, ["status", "outstanding_amount"]),
			("Paid", 0),
		)
		return payment_entry

	def make_submitted_payment_order(self, payment_request):
		payment_order = make_payment_order_from_payment_request(payment_request.name)
		payment_order.company_bank_account = self.bank_account
		payment_order.insert()
		return payment_order.submit()

	def get_order_payment_entry(self, payment_order):
		return frappe.get_doc("Payment Entry", {"payment_order": payment_order.name})

	def make_payment_request(self, submit_doc=1, rate=1000):
		purchase_invoice = make_purchase_invoice(qty=1, rate=rate)
		self.make_supplier_bank_account()
		return make_payment_request(
			dt="Purchase Invoice",
			dn=purchase_invoice.name,
			party_type="Supplier",
			party="_Test Supplier",
			mute_email=1,
			submit_doc=submit_doc,
			return_doc=1,
		)

	def make_supplier_bank_account(self):
		if not frappe.db.exists("Bank Account", {"party_type": "Supplier", "party": "_Test Supplier"}):
			frappe.get_doc(
				{
					"doctype": "Bank Account",
					"account_name": "_Test Supplier Account",
					"bank": "Citi Bank",
					"party_type": "Supplier",
					"party": "_Test Supplier",
					"is_default": 1,
				}
			).insert()

	def make_payment_entry(self):
		purchase_invoice = make_purchase_invoice()
		payment_entry = get_payment_entry(
			"Purchase Invoice", purchase_invoice.name, bank_account=self.gl_account
		)
		payment_entry.reference_no = "_Test_Payment_Order"
		payment_entry.reference_date = getdate()
		payment_entry.party_bank_account = self.bank_account
		payment_entry.insert()
		payment_entry.submit()
		return payment_entry


def create_payment_order_against_payment_entry(ref_doc, order_type, bank_account):
	payment_order = frappe.get_doc(
		doctype="Payment Order",
		company="_Test Company",
		payment_order_type=order_type,
		company_bank_account=bank_account,
	)
	doc = make_payment_order(ref_doc.name, payment_order)
	doc.save()
	doc.submit()
	return doc
