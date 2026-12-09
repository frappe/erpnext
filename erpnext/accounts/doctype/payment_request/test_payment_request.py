# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import json
import re
import unittest
from itertools import product
from unittest.mock import patch

import frappe
from frappe.handler import execute_cmd
from frappe.query_builder.functions import Sum
from frappe.utils import add_days, cint, nowdate, set_request

from erpnext.accounts.doctype.account.test_account import create_account
from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_details
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_terms_template
from erpnext.accounts.doctype.payment_request.payment_request import (
	get_print_format_list,
	make_payment_request,
)
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.buying.doctype.purchase_order.purchase_order import (
	make_purchase_invoice as make_purchase_invoice_from_order,
)
from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.setup.utils import get_exchange_rate
from erpnext.tests.permission_test_utils import as_user, make_fenced_user
from erpnext.tests.utils import ERPNextTestSuite

PAYMENT_URL = "https://example.com/payment"

payment_gateways = [
	{"doctype": "Payment Gateway", "gateway": "_Test Gateway"},
	{"doctype": "Payment Gateway", "gateway": "_Test Gateway Phone"},
	{"doctype": "Payment Gateway", "gateway": "_Test Gateway Other"},
]

payment_method = [
	{
		"doctype": "Payment Gateway Account",
		"is_default": 1,
		"payment_gateway": "_Test Gateway",
		"payment_account": "_Test Bank - _TC",
		"currency": "INR",
		"company": "_Test Company",
	},
	{
		"doctype": "Payment Gateway Account",
		"payment_gateway": "_Test Gateway",
		"payment_account": "_Test Bank USD - _TC",
		"currency": "USD",
		"company": "_Test Company",
	},
	{
		"doctype": "Payment Gateway Account",
		"payment_gateway": "_Test Gateway Other",
		"payment_account": "_Test Bank USD - _TC",
		"payment_channel": "Other",
		"currency": "USD",
		"company": "_Test Company",
	},
	{
		"doctype": "Payment Gateway Account",
		"payment_gateway": "_Test Gateway Phone",
		"payment_account": "_Test Bank USD - _TC",
		"payment_channel": "Phone",
		"currency": "USD",
		"company": "_Test Company",
	},
]


class TestPaymentRequest(ERPNextTestSuite):
	def setUp(self):
		if frappe.db.table_exists("Payment Gateway"):
			for payment_gateway in payment_gateways:
				if not frappe.db.get_value("Payment Gateway", payment_gateway["gateway"], "name"):
					frappe.get_doc(payment_gateway).insert(ignore_permissions=True)

			for method in payment_method:
				if not frappe.db.get_value(
					"Payment Gateway Account",
					{
						"payment_gateway": method["payment_gateway"],
						"currency": method["currency"],
						"company": method["company"],
					},
					"name",
				):
					frappe.get_doc(method).insert(ignore_permissions=True)

		send_email = patch(
			"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.send_email",
			return_value=None,
		)
		self.send_email = send_email.start()
		self.addCleanup(send_email.stop)
		get_payment_url = patch(
			# this also shadows one (1) call to _get_payment_gateway_controller
			"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.get_payment_url",
			return_value=PAYMENT_URL,
		)
		self.get_payment_url = get_payment_url.start()
		self.addCleanup(get_payment_url.stop)
		_get_payment_gateway_controller = patch(
			"erpnext.accounts.doctype.payment_request.payment_request._get_payment_gateway_controller",
		)
		self._get_payment_gateway_controller = _get_payment_gateway_controller.start()
		self.addCleanup(_get_payment_gateway_controller.stop)

	def test_portal_customer_payment_permissions(self):
		order = make_sales_order()
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": "payment-portal-customer@example.com",
				"first_name": "Portal Customer",
				"user_type": "Website User",
				"send_welcome_email": 0,
				"roles": [{"role": "Customer"}],
			}
		).insert()
		customer = frappe.get_doc("Customer", order.customer)
		customer.append("portal_users", {"user": user.name})
		customer.save()
		cmd = "erpnext.accounts.doctype.payment_request.payment_request.make_payment_request"
		self.addCleanup(setattr, frappe.local, "request", None)
		self.addCleanup(setattr, frappe.local, "response", frappe._dict())

		with self.set_user(user.name):
			self.assertFalse(frappe.has_permission("Payment Request", "create"))
			self.assertFalse(order.has_permission("read"))
			for method in ("GET", "POST"):
				set_request(method=method, path=f"/api/method/{cmd}")
				frappe.local.form_dict = frappe._dict(
					dt="Sales Order",
					dn=order.name,
					submit_doc="1",
					order_type="Shopping Cart",
					grand_total=1,
					recipient_id="another-customer@example.com",
					party="_Test Customer 1",
					payment_gateway_account="_Test Gateway - USD - _TC",
					ref_doc={"doctype": "Sales Order", "name": "other-order"},
				)
				if method == "GET":
					self.assertRaises(frappe.PermissionError, execute_cmd, cmd)
				else:
					execute_cmd(cmd)

		self.assertEqual(frappe.local.response.get("type"), "redirect")
		self.assertEqual(frappe.local.response.get("location"), PAYMENT_URL)
		request = frappe.get_doc("Payment Request", {"reference_name": order.name})
		self.assertEqual(request.docstatus, 1)
		self.assertEqual(request.grand_total, order.grand_total)
		self.assertEqual(request.party, order.customer)
		self.assertEqual(request.email_to, order.owner)
		self.assertEqual(request.currency, order.currency)
		self.assertTrue(request.make_sales_invoice)
		self.assertNotEqual(request.payment_gateway_account, "_Test Gateway - USD - _TC")

		cancelled_order = make_sales_order()
		cancelled_order.cancel()
		for payer, reference in (
			(user.name, make_sales_order(customer="_Test Customer 1")),
			(user.name, make_sales_order(do_not_submit=True)),
			(user.name, cancelled_order),
			(user.name, create_purchase_order()),
			("Guest", order),
		):
			with self.subTest(payer=payer, reference=reference.name), self.set_user(payer):
				self.assertRaises(
					frappe.PermissionError,
					make_payment_request,
					dt=reference.doctype,
					dn=reference.name,
					order_type="Shopping Cart",
					submit_doc=1,
				)

		with self.set_user(user.name):
			self.assertRaises(frappe.PermissionError, make_payment_request, dt=order.doctype, dn=order.name)
		request.cancel()
		order.reload().cancel()

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_payment_request_linkings(self):
		so_inr = make_sales_order(currency="INR", do_not_save=True)
		so_inr.disable_rounded_total = 1
		so_inr.save()

		pr = make_payment_request(
			dt="Sales Order",
			dn=so_inr.name,
			recipient_id="saurabh@erpnext.com",
			payment_gateway_account="_Test Gateway - INR - _TC",
		)

		self.assertEqual(pr.reference_doctype, "Sales Order")
		self.assertEqual(pr.reference_name, so_inr.name)
		self.assertEqual(pr.currency, "INR")

		pr_doc = frappe.get_doc("Payment Request", pr.name)
		pr_doc.message = "{{ frappe.db.get_value('User', 'Administrator', 'name') }}"
		self.assertRaisesRegex(frappe.ValidationError, "cannot be used in", pr_doc.save)
		pr_doc.message = (
			"{{ doc.items[0].get_formatted('rate', namespace(doctype='Sales Invoice', name='x', "
			"parenttype='Sales Invoice', parent='x', get={'parenttype': 'Sales Invoice', 'parent': 'x'}.get)) }}"
		)
		with patch.object(frappe.db, "get_value", wraps=frappe.db.get_value) as get_value:
			pr_doc.get_message()
		self.assertNotIn(("Sales Invoice", "x", "currency"), [c.args[:3] for c in get_value.call_args_list])

		conversion_rate = get_exchange_rate("USD", "INR")

		si_usd = create_sales_invoice(currency="USD", conversion_rate=conversion_rate)
		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si_usd.name,
			recipient_id="saurabh@erpnext.com",
			payment_gateway_account="_Test Gateway - USD - _TC",
		)

		self.assertEqual(pr.reference_doctype, "Sales Invoice")
		self.assertEqual(pr.reference_name, si_usd.name)
		self.assertEqual(pr.currency, "USD")

	def test_payment_channels(self):
		so = make_sales_order(currency="USD")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			payment_gateway_account="_Test Gateway Other - USD - _TC",
			submit_doc=True,
			return_doc=True,
		)
		self.assertEqual(pr.payment_channel, "Other")
		self.assertEqual(pr.mute_email, True)

		self.assertEqual(pr.payment_url, PAYMENT_URL)
		self.assertEqual(self.send_email.call_count, 0)
		self.assertEqual(self._get_payment_gateway_controller.call_count, 1)
		pr.cancel()

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			payment_gateway_account="_Test Gateway - USD - _TC",  # email channel
			submit_doc=False,
			return_doc=True,
		)
		pr.flags.mute_email = True  # but temporarily prohibit sending
		pr.submit()
		pr.reload()
		self.assertEqual(pr.payment_channel, "Email")
		self.assertEqual(pr.mute_email, False)

		self.assertEqual(pr.payment_url, PAYMENT_URL)
		self.assertEqual(self.send_email.call_count, 0)  # hence: no increment
		self.assertEqual(self._get_payment_gateway_controller.call_count, 2)
		pr.cancel()

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			payment_gateway_account="_Test Gateway Phone - USD - _TC",
			submit_doc=True,
			return_doc=True,
		)
		pr.reload()

		self.assertEqual(pr.payment_channel, "Phone")
		self.assertEqual(pr.mute_email, True)

		self.assertIsNone(pr.payment_url)
		self.assertEqual(self.send_email.call_count, 0)  # no increment on phone channel
		self.assertEqual(self._get_payment_gateway_controller.call_count, 3)
		pr.cancel()

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			payment_gateway_account="_Test Gateway - USD - _TC",  # email channel
			submit_doc=True,
			return_doc=True,
		)
		pr.reload()

		self.assertEqual(pr.payment_channel, "Email")
		self.assertEqual(pr.mute_email, False)

		self.assertEqual(pr.payment_url, PAYMENT_URL)
		self.assertEqual(self.send_email.call_count, 1)  # increment on normal email channel
		self.assertEqual(self._get_payment_gateway_controller.call_count, 4)
		pr.cancel()

		so = make_sales_order(currency="USD", do_not_save=True)
		# no-op; for optical consistency with how a webshop SO would look like
		so.order_type = "Shopping Cart"
		so.save()
		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			payment_gateway_account="_Test Gateway - USD - _TC",  # email channel
			make_sales_invoice=True,
			mute_email=True,
			submit_doc=True,
			return_doc=True,
		)
		pr.reload()

		self.assertEqual(pr.payment_channel, "Email")
		self.assertEqual(pr.mute_email, True)

		self.assertEqual(pr.payment_url, PAYMENT_URL)
		self.assertEqual(self.send_email.call_count, 1)  # no increment on shopping cart
		self.assertEqual(self._get_payment_gateway_controller.call_count, 5)
		pr.cancel()

	def test_payment_entry_against_purchase_invoice(self):
		si_usd = make_purchase_invoice(
			supplier="_Test Supplier USD",
			debit_to="_Test Payable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)

		pr = make_payment_request(
			dt="Purchase Invoice",
			dn=si_usd.name,
			party_type="Supplier",
			party="_Test Supplier USD",
			recipient_id="user@example.com",
			mute_email=1,
			payment_gateway_account="_Test Gateway - USD - _TC",
			submit_doc=1,
			return_doc=1,
		)

		pr.create_payment_entry()
		pr.load_from_db()

		self.assertEqual(pr.status, "Paid")

	def test_multiple_payment_entry_against_purchase_invoice(self):
		purchase_invoice = make_purchase_invoice(
			supplier="_Test Supplier USD",
			debit_to="_Test Payable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)

		pr = make_payment_request(
			dt="Purchase Invoice",
			party_type="Supplier",
			party="_Test Supplier USD",
			dn=purchase_invoice.name,
			recipient_id="user@example.com",
			mute_email=1,
			payment_gateway_account="_Test Gateway - USD - _TC",
			return_doc=1,
		)

		pr.grand_total = pr.grand_total / 2

		pr.submit()
		pr.create_payment_entry()

		purchase_invoice.load_from_db()
		self.assertEqual(purchase_invoice.status, "Partly Paid")

		pr = make_payment_request(
			dt="Purchase Invoice",
			party_type="Supplier",
			party="_Test Supplier USD",
			dn=purchase_invoice.name,
			recipient_id="user@example.com",
			mute_email=1,
			payment_gateway_account="_Test Gateway - USD - _TC",
			return_doc=1,
		)

		pr.save()
		pr.submit()
		pr.create_payment_entry()

		purchase_invoice.load_from_db()
		self.assertEqual(purchase_invoice.status, "Paid")

	def test_payment_entry(self):
		frappe.db.set_value(
			"Company", "_Test Company", "exchange_gain_loss_account", "_Test Exchange Gain/Loss - _TC"
		)
		frappe.db.set_value("Company", "_Test Company", "write_off_account", "_Test Write Off - _TC")
		frappe.db.set_value("Company", "_Test Company", "cost_center", "_Test Cost Center - _TC")

		so_inr = make_sales_order(currency="INR")
		pr = make_payment_request(
			dt="Sales Order",
			dn=so_inr.name,
			recipient_id="saurabh@erpnext.com",
			mute_email=1,
			payment_gateway_account="_Test Gateway - INR - _TC",
			submit_doc=1,
			return_doc=1,
		)
		pe = pr.set_as_paid()

		so_inr = frappe.get_doc("Sales Order", so_inr.name)

		self.assertEqual(so_inr.advance_paid, 1000)

		si_usd = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)

		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si_usd.name,
			recipient_id="saurabh@erpnext.com",
			mute_email=1,
			payment_gateway_account="_Test Gateway - USD - _TC",
			submit_doc=1,
			return_doc=1,
		)

		pe = pr.create_payment_entry(submit=False)
		pe.source_exchange_rate = 50
		pe.target_exchange_rate = 50
		pe.set_amounts()
		pe.insert(ignore_permissions=True)
		pe.submit()

		expected_gle = dict(
			(d[0], d)
			for d in [
				["_Test Receivable USD - _TC", 0, 5000, si_usd.name],
				[pr.payment_account, 5000.0, 0, None],
			]
		)

		gl_entries = frappe.db.sql(
			"""select account, debit, credit, against_voucher
			from `tabGL Entry` where voucher_type='Payment Entry' and voucher_no=%s
			order by account asc""",
			pe.name,
			as_dict=1,
		)

		self.assertTrue(gl_entries)

		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gle[gle.account][0], gle.account)
			self.assertEqual(expected_gle[gle.account][1], gle.debit)
			self.assertEqual(expected_gle[gle.account][2], gle.credit)
			self.assertEqual(expected_gle[gle.account][3], gle.against_voucher)

	def test_status(self):
		si_usd = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)

		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si_usd.name,
			recipient_id="saurabh@erpnext.com",
			mute_email=1,
			payment_gateway_account="_Test Gateway - USD - _TC",
			submit_doc=1,
			return_doc=1,
		)

		pe = pr.create_payment_entry()
		pr.load_from_db()

		self.assertEqual(pr.status, "Paid")

		pe.cancel()
		pr.load_from_db()

		self.assertEqual(pr.status, "Requested")

	def test_multiple_payment_entries_against_sales_order(self):
		# Make Sales Order, grand_total = 1000
		so = make_sales_order()

		# Payment Request amount = 200
		pr1 = make_payment_request(
			dt="Sales Order", dn=so.name, recipient_id="nabin@erpnext.com", return_doc=1
		)
		pr1.grand_total = 200
		pr1.submit()

		# Make a 2nd Payment Request
		pr2 = make_payment_request(
			dt="Sales Order", dn=so.name, recipient_id="nabin@erpnext.com", return_doc=1
		)

		self.assertEqual(pr2.grand_total, 800)

		# Try to make Payment Request more than SO amount, should give validation
		pr2.grand_total = 900
		self.assertRaises(frappe.ValidationError, pr2.save)

	def test_conversion_on_foreign_currency_accounts(self):
		po_doc = create_purchase_order(supplier="_Test Supplier USD", currency="USD", do_not_submit=1)
		po_doc.conversion_rate = 80
		po_doc.items[0].qty = 1
		po_doc.items[0].rate = 10
		po_doc.save().submit()

		pr = make_payment_request(dt=po_doc.doctype, dn=po_doc.name, recipient_id="nabin@erpnext.com")
		pr = frappe.get_doc(pr).save().submit()

		pe = pr.create_payment_entry(submit=False)
		pe.target_exchange_rate = 80
		pe.paid_amount = 800
		pe.set_amounts()
		pe.insert(ignore_permissions=True)
		pe.submit()
		self.assertEqual(pe.base_paid_amount, 800)
		self.assertEqual(pe.paid_amount, 800)
		self.assertEqual(pe.base_received_amount, 800)
		self.assertEqual(pe.received_amount, 10)

	def test_payment_entry_from_request_uses_bank_account_currency(self):
		invoice = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=get_exchange_rate("USD", "INR"),
			qty=1,
			rate=200,
		)
		payment_request = make_payment_request(
			dt="Sales Invoice",
			dn=invoice.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

		payment_entry = payment_request.create_payment_entry(submit=False)
		self.assertEqual(payment_entry.paid_amount, 200)
		self.assertEqual(payment_entry.received_amount, invoice.base_grand_total)
		self.assertEqual(payment_entry.base_paid_amount, invoice.base_grand_total)
		self.assertEqual(payment_entry.base_received_amount, invoice.base_grand_total)

		payment_entry.submit()
		self.assertEqual(invoice.reload().outstanding_amount, 0)
		self.assertEqual(payment_request.reload().status, "Paid")

		payment_entry.cancel()
		self.assertEqual(invoice.reload().outstanding_amount, invoice.grand_total)
		self.assertEqual(payment_request.reload().outstanding_amount, payment_request.grand_total)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_payment_request_preserves_requested_amount_after_exchange_rate_change(self):
		invoice = create_sales_invoice(
			customer="_Test Customer",
			debit_to="Debtors - _TC",
			currency="USD",
			conversion_rate=80,
			qty=1,
			rate=10,
		)
		payment_request = make_payment_request(
			dt="Sales Invoice",
			dn=invoice.name,
			recipient_id="saurabh@erpnext.com",
			mute_email=1,
			payment_gateway_account="_Test Gateway - USD - _TC",
			submit_doc=1,
			return_doc=1,
		)

		self.assertEqual(payment_request.grand_total, 10)
		self.assertEqual(payment_request.outstanding_amount, 800)
		self.assertEqual(payment_request.party_account_currency, "INR")

		frappe.db.delete(
			"Currency Exchange",
			{"date": nowdate(), "from_currency": "USD", "to_currency": "INR"},
		)
		frappe.get_doc(
			{
				"doctype": "Currency Exchange",
				"date": nowdate(),
				"from_currency": "USD",
				"to_currency": "INR",
				"exchange_rate": 100,
				"for_buying": 1,
				"for_selling": 1,
			}
		).insert()

		payment_entry = payment_request.create_payment_entry(submit=False)
		self.assertEqual(payment_entry.paid_amount, 800)
		self.assertEqual(payment_entry.received_amount, 10)

		payment_entry.submit()
		self.assertEqual(invoice.reload().outstanding_amount, 0)
		self.assertEqual(payment_request.reload().status, "Paid")
		self.assertEqual(payment_entry.reload().received_amount, 10)
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Payment Entry", "voucher_no": payment_entry.name},
			fields=["debit", "credit"],
		)
		self.assertAlmostEqual(sum(row.debit - row.credit for row in gl_entries), 0, places=2)

		payment_entry.cancel()
		self.assertEqual(invoice.reload().outstanding_amount, 800)
		self.assertEqual(payment_request.reload().outstanding_amount, 800)

	def test_multiple_payment_if_partially_paid_for_same_currency(self):
		so = make_sales_order(currency="INR", qty=1, rate=1000)

		self.assertEqual(so.advance_payment_status, "Not Requested")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

		self.assertEqual(pr.grand_total, 1000)
		self.assertEqual(pr.outstanding_amount, pr.grand_total)
		self.assertEqual(pr.party_account_currency, pr.currency)  # INR
		self.assertEqual(pr.status, "Requested")

		so.load_from_db()
		self.assertEqual(so.advance_payment_status, "Requested")

		# to make partial payment
		pe = pr.create_payment_entry(submit=False)
		pe.paid_amount = 200
		pe.references[0].allocated_amount = 200
		pe.submit()

		self.assertEqual(pe.references[0].payment_request, pr.name)

		so.load_from_db()
		self.assertEqual(so.advance_payment_status, "Partially Paid")

		pr.load_from_db()
		self.assertEqual(pr.status, "Partially Paid")
		self.assertEqual(pr.outstanding_amount, 800)
		self.assertEqual(pr.grand_total, 1000)

		self.assertRaisesRegex(
			frappe.exceptions.ValidationError,
			re.compile(r"Payment Request is already created"),
			make_payment_request,
			dt="Sales Order",
			dn=so.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)
		# complete payment
		pe = pr.create_payment_entry()

		self.assertEqual(pe.paid_amount, 800)  # paid amount set from pr's outstanding amount
		self.assertEqual(pe.references[0].allocated_amount, 800)
		self.assertEqual(pe.references[0].outstanding_amount, 0)  # Also for orders it will zero
		self.assertEqual(pe.references[0].payment_request, pr.name)

		so.load_from_db()
		self.assertEqual(so.advance_payment_status, "Fully Paid")

		pr.load_from_db()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.outstanding_amount, 0)
		self.assertEqual(pr.grand_total, 1000)

		# creating a more payment Request must not allowed
		self.assertRaisesRegex(
			frappe.exceptions.ValidationError,
			re.compile(r"Payment Entry is already created"),
			make_payment_request,
			dt="Sales Order",
			dn=so.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_multiple_payment_if_partially_paid_for_multi_currency(self):
		pi = make_purchase_invoice(currency="USD", conversion_rate=50, qty=1, rate=100, do_not_save=1)
		pi.credit_to = "Creditors - _TC"
		pi.submit()

		pr = make_payment_request(
			dt="Purchase Invoice",
			dn=pi.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

		# 100 USD -> 5000 INR
		self.assertEqual(pr.grand_total, 100)
		self.assertEqual(pr.outstanding_amount, 5000)
		self.assertEqual(pr.currency, "USD")
		self.assertEqual(pr.party_account_currency, "INR")
		self.assertEqual(pr.status, "Initiated")

		self.assertRaisesRegex(
			frappe.exceptions.ValidationError,
			re.compile(r"Payment Request is already created"),
			make_payment_request,
			dt="Purchase Invoice",
			dn=pi.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

		# to make partial payment
		pe = pr.create_payment_entry(submit=False)
		pe.paid_amount = 2000
		pe.references[0].allocated_amount = 2000
		pe.submit()

		self.assertEqual(pe.references[0].payment_request, pr.name)

		pr.load_from_db()
		self.assertEqual(pr.status, "Partially Paid")
		self.assertEqual(pr.outstanding_amount, 3000)
		self.assertEqual(pr.grand_total, 100)

		# complete payment
		pe = pr.create_payment_entry()
		self.assertEqual(pe.paid_amount, 3000)  # paid amount set from pr's outstanding amount
		self.assertEqual(pe.references[0].allocated_amount, 3000)
		self.assertEqual(pe.references[0].outstanding_amount, 0)  # for Invoices it will zero
		self.assertEqual(pe.references[0].payment_request, pr.name)

		pr.load_from_db()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.outstanding_amount, 0)
		self.assertEqual(pr.grand_total, 100)

		# creating a more payment Request must not allowed
		self.assertRaisesRegex(
			frappe.exceptions.ValidationError,
			re.compile(r"Payment Entry is already created"),
			make_payment_request,
			dt="Purchase Invoice",
			dn=pi.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

	def test_single_payment_with_payment_term_for_same_currency(self):
		create_payment_terms_template()

		po = create_purchase_order(do_not_save=1, currency="INR", qty=1, rate=20000)
		po.payment_terms_template = "Test Receivable Template"  # 84.746 and 15.254
		po.save()
		po.submit()

		self.assertEqual(po.advance_payment_status, "Not Initiated")

		pr = make_payment_request(
			dt="Purchase Order",
			dn=po.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

		self.assertEqual(pr.grand_total, 20000)
		self.assertEqual(pr.outstanding_amount, pr.grand_total)
		self.assertEqual(pr.party_account_currency, pr.currency)  # INR
		self.assertEqual(pr.status, "Initiated")

		po.load_from_db()
		self.assertEqual(po.advance_payment_status, "Initiated")

		pe = pr.create_payment_entry()

		self.assertEqual(len(pe.references), 2)
		self.assertEqual(pe.paid_amount, 20000)

		# check 1st payment term
		self.assertEqual(pe.references[0].allocated_amount, 16949.2)
		self.assertEqual(pe.references[0].payment_request, pr.name)

		# check 2nd payment term
		self.assertEqual(pe.references[1].allocated_amount, 3050.8)
		self.assertEqual(pe.references[1].payment_request, pr.name)

		po.load_from_db()
		self.assertEqual(po.advance_payment_status, "Fully Paid")

		pr.load_from_db()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.outstanding_amount, 0)
		self.assertEqual(pr.grand_total, 20000)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_single_payment_with_payment_term_for_multi_currency(self):
		create_payment_terms_template()

		si = create_sales_invoice(
			do_not_save=1, currency="USD", debit_to="Debtors - _TC", qty=1, rate=200, conversion_rate=50
		)
		si.payment_terms_template = "Test Receivable Template"  # 84.746 and 15.254
		si.save()
		si.submit()

		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

		# 200 USD -> 10000 INR
		self.assertEqual(pr.grand_total, 200)
		self.assertEqual(pr.outstanding_amount, 10000)
		self.assertEqual(pr.currency, "USD")
		self.assertEqual(pr.party_account_currency, "INR")
		self.assertEqual(pr.status, "Requested")

		pe = pr.create_payment_entry()
		self.assertEqual(len(pe.references), 2)
		self.assertEqual(pe.paid_amount, 10000)

		# check 1st payment term
		# convert it via dollar and conversion_rate
		self.assertEqual(pe.references[0].allocated_amount, 8474.5)  # multi currency conversion
		self.assertEqual(pe.references[0].payment_request, pr.name)

		# check 2nd payment term
		self.assertEqual(pe.references[1].allocated_amount, 1525.5)  # multi currency conversion
		self.assertEqual(pe.references[1].payment_request, pr.name)

		pr.load_from_db()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.outstanding_amount, 0)
		self.assertEqual(pr.grand_total, 200)

	def test_payment_cancel_process(self):
		so = make_sales_order(currency="INR", qty=1, rate=1000)
		self.assertEqual(so.advance_payment_status, "Not Requested")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

		self.assertEqual(pr.status, "Requested")
		self.assertEqual(pr.grand_total, 1000)
		self.assertEqual(pr.outstanding_amount, pr.grand_total)

		so.load_from_db()
		self.assertEqual(so.advance_payment_status, "Requested")

		pe = pr.create_payment_entry(submit=False)
		pe.paid_amount = 800
		pe.references[0].allocated_amount = 800
		pe.submit()

		self.assertEqual(pe.references[0].payment_request, pr.name)

		so.load_from_db()
		self.assertEqual(so.advance_payment_status, "Partially Paid")

		pr.load_from_db()
		self.assertEqual(pr.status, "Partially Paid")
		self.assertEqual(pr.outstanding_amount, 200)
		self.assertEqual(pr.grand_total, 1000)

		# cancelling PE
		pe.cancel()

		pr.load_from_db()
		self.assertEqual(pr.status, "Requested")
		self.assertEqual(pr.outstanding_amount, 1000)
		self.assertEqual(pr.grand_total, 1000)

		so.load_from_db()
		self.assertEqual(so.advance_payment_status, "Requested")

	def test_payment_cancel_process_multi_currency(self):
		frappe.db.set_single_value(
			"Accounts Settings", "allow_multi_currency_invoices_against_single_party_account", 1
		)

		po = create_purchase_order(
			company="_Test Company",
			supplier="_Test Supplier",
			currency="USD",
			qty=1,
			rate=100,
			do_not_save=True,
		)
		po.conversion_rate = 80.0
		po.price_list_currency = "USD"
		po.plc_conversion_rate = 80.0
		po.save()
		po.submit()

		pr = make_payment_request(
			dt="Purchase Order",
			dn=po.name,
			recipient_id="supplier@example.com",
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

		self.assertEqual(pr.status, "Initiated")
		self.assertEqual(pr.grand_total, 100)
		self.assertEqual(pr.outstanding_amount, po.base_grand_total)

		pe = pr.create_payment_entry(submit=False)
		pe.submit()

		pr.load_from_db()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.outstanding_amount, 0)

		pe.cancel()

		pr.load_from_db()
		self.assertEqual(pr.status, "Initiated")
		self.assertEqual(pr.outstanding_amount, po.base_grand_total)

	def test_payment_cancel_process_multi_currency_sales_order(self):
		frappe.db.set_single_value(
			"Accounts Settings", "allow_multi_currency_invoices_against_single_party_account", 1
		)

		so = make_sales_order(currency="USD", qty=1, rate=100, do_not_save=True)
		so.conversion_rate = 80.0
		so.save()
		so.submit()

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="customer@example.com",
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)

		self.assertEqual(pr.status, "Requested")
		self.assertEqual(pr.grand_total, 100)
		self.assertEqual(pr.outstanding_amount, so.base_grand_total)

		pe = pr.create_payment_entry(submit=False)
		pe.submit()

		pr.load_from_db()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.outstanding_amount, 0)

		pe.cancel()

		pr.load_from_db()
		self.assertEqual(pr.status, "Requested")
		self.assertEqual(pr.outstanding_amount, so.base_grand_total)

	def test_requested_amount_currency_based_precision(self):
		from unittest.mock import patch

		import frappe.model.meta as meta_module

		import erpnext.accounts.doctype.payment_request.payment_request as pr_module

		with (
			patch.object(meta_module, "get_currency_precision", return_value=None),
			patch.object(
				frappe,
				"get_system_settings",
				side_effect=lambda k: (
					1
					if k == "use_number_format_from_currency"
					else frappe.db.get_single_value("System Settings", k)
				),
			),
			patch.object(pr_module, "get_company_currency", return_value="JPY"),
			patch.object(
				frappe,
				"get_value",
				side_effect=lambda dt, dn, fields=None, as_dict=False, **kw: (
					{
						"rounded_total": 100,
						"grand_total": 100,
						"base_rounded_total": 15001,
						"base_grand_total": 15001,
					}
					if dt == "Purchase Order"
					else frappe.db.get_value(dt, dn, fields, as_dict=as_dict, **kw)
				),
			),
		):
			# Dictionary representation as used in update_payment_requests_as_per_pe_references
			doc = frappe._dict(
				currency="USD",
				party_account_currency="JPY",
				company="_Test Company",
				reference_doctype="Purchase Order",
				reference_name="DUMMY-PO",
				grand_total=20,
			)

			# 20 / 100 * 15001 = 3000.20, which in JPY (0 decimal places) must round to 3000.0
			amount = pr_module.get_requested_amount_in_party_account_currency(doc)
			self.assertEqual(amount, 3000.0)

	def test_partial_paid_invoice_with_payment_request(self):
		si = create_sales_invoice(currency="INR", qty=1, rate=5000)
		si.save()
		si.submit()

		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "PAYEE0002"
		pe.reference_date = frappe.utils.nowdate()
		pe.paid_amount = 2500
		pe.references[0].allocated_amount = 2500
		pe.save()
		pe.submit()

		si.load_from_db()
		pr = make_payment_request(dt="Sales Invoice", dn=si.name, mute_email=1)

		self.assertEqual(pr.grand_total, si.outstanding_amount)

	def test_partial_paid_invoice_with_more_payment_entry(self):
		pi = make_purchase_invoice(currency="INR", qty=1, rate=500)
		pi.submit()
		pi_1 = make_purchase_invoice(currency="INR", qty=1, rate=300)
		pi_1.submit()

		pr = make_payment_request(dt="Purchase Invoice", dn=pi.name, mute_email=1, submit_doc=0, return_doc=1)
		pr.grand_total = 200
		pr.submit()
		pr.create_payment_entry()
		pr_1 = make_payment_request(
			dt="Purchase Invoice", dn=pi.name, mute_email=1, submit_doc=0, return_doc=1
		)
		pr_1.grand_total = 200
		pr_1.submit()
		pr_1.create_payment_entry()

		pe = get_payment_entry(dt="Purchase Invoice", dn=pi.name)
		pe.paid_amount = 200
		pe.references[0].reference_doctype = pi.doctype
		pe.references[0].reference_name = pi.name
		pe.references[0].grand_total = pi.grand_total
		pe.references[0].outstanding_amount = pi.outstanding_amount
		pe.references[0].allocated_amount = 100
		pe.append(
			"references",
			{
				"reference_doctype": pi_1.doctype,
				"reference_name": pi_1.name,
				"grand_total": pi_1.grand_total,
				"outstanding_amount": pi_1.outstanding_amount,
				"allocated_amount": 100,
			},
		)

		pr_2 = make_payment_request(dt="Purchase Invoice", dn=pi.name, mute_email=1)
		pi.load_from_db()
		self.assertEqual(pr_2.grand_total, pi.outstanding_amount)

	def test_payment_entry_reference_details_fetched_from_invoice(self):
		pi = make_purchase_invoice(currency="INR", qty=1, rate=94500)
		pi.submit()

		pr = make_payment_request(dt="Purchase Invoice", dn=pi.name, mute_email=1, submit_doc=0, return_doc=1)
		pr.grand_total = 94000
		pr.submit()

		pe = pr.create_payment_entry(submit=False)

		self.assertEqual(pe.references[0].reference_name, pi.name)
		self.assertEqual(pe.references[0].total_amount, pi.grand_total)
		self.assertEqual(pe.references[0].outstanding_amount, pi.outstanding_amount)
		self.assertEqual(pe.references[0].allocated_amount, 94000)
		self.assertEqual(pe.paid_amount, 94000)

	def test_consider_journal_entry_and_return_invoice(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		si = create_sales_invoice(currency="INR", qty=5, rate=500)

		je = make_journal_entry("_Test Cash - _TC", "Debtors - _TC", 500, save=False)
		je.accounts[1].party_type = "Customer"
		je.accounts[1].party = si.customer
		je.accounts[1].reference_type = "Sales Invoice"
		je.accounts[1].reference_name = si.name
		je.accounts[1].credit_in_account_currency = 500
		je.submit()

		pe = get_payment_entry("Sales Invoice", si.name)
		pe.paid_amount = 500
		pe.references[0].allocated_amount = 500
		pe.save()
		pe.submit()

		cr_note = create_sales_invoice(qty=-1, rate=500, is_return=1, return_against=si.name, do_not_save=1)
		cr_note.update_outstanding_for_self = 0
		cr_note.save()
		cr_note.submit()

		si.load_from_db()
		pr = make_payment_request(dt="Sales Invoice", dn=si.name, mute_email=1)
		self.assertEqual(pr.grand_total, si.outstanding_amount)

	def test_partial_paid_invoice_with_submitted_payment_entry(self):
		pi = make_purchase_invoice(currency="INR", qty=1, rate=5000)
		pi.save()
		pi.submit()

		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "PURINV0001"
		pe.reference_date = frappe.utils.nowdate()
		pe.paid_amount = 2500
		pe.references[0].allocated_amount = 2500
		pe.save()
		pe.submit()
		pe.cancel()

		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "PURINV0002"
		pe.reference_date = frappe.utils.nowdate()
		pe.paid_amount = 2500
		pe.references[0].allocated_amount = 2500
		pe.save()
		pe.submit()

		pi.load_from_db()
		pr = make_payment_request(dt="Purchase Invoice", dn=pi.name, mute_email=1)
		self.assertEqual(pr.grand_total, pi.outstanding_amount)

	def test_payment_request_on_unreconcile(self):
		pi = make_purchase_invoice(currency="INR", qty=1, rate=500)
		pi.submit()

		pr = make_payment_request(
			dt=pi.doctype,
			dn=pi.name,
			mute_email=1,
			submit_doc=True,
			return_doc=True,
		)
		self.assertEqual(pr.grand_total, pi.outstanding_amount)

		pe = pr.create_payment_entry()
		unreconcile = frappe.get_doc(
			{
				"doctype": "Unreconcile Payment",
				"company": pe.company,
				"voucher_type": pe.doctype,
				"voucher_no": pe.name,
			}
		)
		unreconcile.add_references()
		unreconcile.submit()

		pi.load_from_db()
		pr.load_from_db()

		self.assertEqual(pr.grand_total, pi.outstanding_amount)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"unlink_payment_on_cancellation_of_invoice": 1})
	def test_unlink_advance_request_reverses_separate_account(self):
		company = frappe.get_doc("Company", "_Test Company")
		company.book_advance_payments_in_separate_party_account = 1
		company.default_advance_received_account = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Customer Advance Request",
			company=company.name,
			account_type="Receivable",
		)
		company.default_advance_paid_account = create_account(
			parent_account="Current Assets - _TC",
			account_name="Supplier Advance Request",
			company=company.name,
			account_type="Payable",
		)
		company.save()

		for order_type, qty, cancel_invoice in product(
			("Sales Order", "Purchase Order"), (1, 2), (False, True)
		):
			with self.subTest(order_type=order_type, qty=qty, cancel_invoice=cancel_invoice):
				order = (make_sales_order if order_type == "Sales Order" else create_purchase_order)(
					qty=2, rate=50
				)
				request = make_payment_request(
					dt=order.doctype, dn=order.name, submit_doc=True, return_doc=True, mute_email=True
				)
				payment = request.create_payment_entry()
				invoice = (
					make_sales_invoice if order_type == "Sales Order" else make_purchase_invoice_from_order
				)(order.name)
				invoice.items[0].qty = qty
				invoice.allocate_advances_automatically = 1
				invoice.insert().submit()

				if cancel_invoice:
					invoice.cancel()
				else:
					frappe.get_doc(
						{
							"doctype": "Unreconcile Payment",
							"company": company.name,
							"voucher_type": payment.doctype,
							"voucher_no": payment.name,
							"allocations": [
								{"reference_doctype": invoice.doctype, "reference_name": invoice.name}
							],
						}
					).insert().submit()
					self.assertEqual(invoice.reload().outstanding_amount, qty * 50)

				self.assertEqual((request.reload().status, request.outstanding_amount), ("Paid", 0))
				self.assertEqual(payment.reload().total_allocated_amount, 100)
				self.assertEqual(payment.unallocated_amount, 0)
				party_account = invoice.debit_to if order_type == "Sales Order" else invoice.credit_to
				for ledger in ("GL Entry", "Payment Ledger Entry"):
					table = frappe.qb.DocType(ledger)
					amount = table.debit - table.credit if ledger == "GL Entry" else table.amount
					balance = (
						frappe.qb.from_(table)
						.select(Sum(amount))
						.where(table.voucher_type == payment.doctype)
						.where(table.voucher_no == payment.name)
						.where(table.account == party_account)
					).run()[0][0]
					self.assertEqual(balance, 0, ledger)

				if not cancel_invoice:
					invoice.cancel()
				payment.cancel()
				self.assertEqual(request.reload().outstanding_amount, 100)

	def test_payment_request_grand_total_from_selected_schedules(self):
		po = create_purchase_order(do_not_save=1, currency="INR", qty=1, rate=100)
		po.payment_schedule = []

		po.append("payment_schedule", {"due_date": nowdate(), "payment_amount": 30})
		po.append("payment_schedule", {"due_date": add_days(nowdate(), 1), "payment_amount": 30})
		po.append("payment_schedule", {"due_date": add_days(nowdate(), 2), "payment_amount": 40})

		po.save()
		po.submit()

		schedules = json.dumps(
			[
				{
					"payment_term": row.payment_term,
					"name": row.name,
					"due_date": row.due_date,
					"payment_amount": row.payment_amount,
					"description": row.description,
				}
				for row in [po.payment_schedule[0], po.payment_schedule[2]]
			]
		)
		pr = make_payment_request(
			dt="Purchase Order",
			dn=po.name,
			mute_email=1,
			submit_doc=False,
			return_doc=True,
			schedules=schedules,
		)

		pr.submit()

		self.assertEqual(pr.grand_total, 70)
		self.assertEqual(len(pr.payment_reference), 2)

	def test_draft_pr_reuse_merges_payment_references(self):
		from frappe.utils import add_days, nowdate

		po = create_purchase_order(do_not_save=1, currency="INR", qty=1, rate=100)
		po.payment_schedule = []
		po.append("payment_schedule", {"due_date": nowdate(), "payment_amount": 50})
		po.append("payment_schedule", {"due_date": add_days(nowdate(), 1), "payment_amount": 50})
		po.save()
		po.submit()
		schedules = json.dumps(
			[
				{
					"payment_term": row.payment_term,
					"name": row.name,
					"due_date": row.due_date,
					"payment_amount": row.payment_amount,
					"description": row.description,
				}
				for row in [po.payment_schedule[0]]
			]
		)
		pr = make_payment_request(
			dt="Purchase Order",
			dn=po.name,
			mute_email=1,
			submit_doc=False,
			return_doc=True,
			schedules=schedules,
		)

		pr.save()
		schedules = json.dumps(
			[
				{
					"payment_term": row.payment_term,
					"name": row.name,
					"due_date": row.due_date,
					"payment_amount": row.payment_amount,
					"description": row.description,
				}
				for row in [po.payment_schedule[1]]
			]
		)
		# call make_payment_request again → reuse draft
		pr_reused = make_payment_request(
			dt="Purchase Order",
			dn=po.name,
			mute_email=1,
			submit_doc=False,
			return_doc=True,
			schedules=schedules,
		)

		self.assertEqual(pr.name, pr_reused.name)
		self.assertEqual(pr_reused.grand_total, 100)
		self.assertEqual(len(pr_reused.payment_reference), 2)

	def test_schedule_pr_not_allowed_if_payment_entry_exists(self):
		po = create_purchase_order(do_not_save=1, currency="INR", qty=1, rate=100)
		po.payment_schedule = []
		row = po.append("payment_schedule", {"due_date": nowdate(), "payment_amount": 100})
		po.save()
		po.submit()

		# create PE first
		pr = make_payment_request(dt="Purchase Order", dn=po.name, mute_email=1, submit_doc=1, return_doc=1)
		pr.create_payment_entry()

		schedules = json.dumps(
			[
				{
					"name": row.name,
					"payment_term": row.payment_term,
					"due_date": row.due_date,
					"payment_amount": row.payment_amount,
					"description": row.description,
				}
			]
		)

		with self.assertRaises(frappe.ValidationError):
			make_payment_request(
				dt="Purchase Order",
				dn=po.name,
				mute_email=1,
				submit_doc=False,
				return_doc=True,
				schedules=schedules,
			)

	def test_payment_request_company_must_match_reference_company(self):
		po = create_purchase_order()

		pr = frappe.new_doc("Payment Request")
		pr.update(
			{
				"payment_request_type": "Outward",
				"company": "_Test Company 1",
				"reference_doctype": "Purchase Order",
				"reference_name": po.name,
				"party_type": "Supplier",
				"party": po.supplier,
				"currency": po.currency,
				"grand_total": po.grand_total,
			}
		)

		self.assertRaisesRegex(
			frappe.exceptions.ValidationError,
			re.compile(r"does not match the company"),
			pr.insert,
		)

	def test_payment_request_requires_read_permission_on_reference(self):
		po = create_purchase_order()

		accounts_user = "accounts-user@example.com"
		if not frappe.db.exists("User", accounts_user):
			user = frappe.new_doc("User")
			user.email = accounts_user
			user.first_name = "Accounts"
			user.send_welcome_email = 0
			user.add_roles("Accounts User")

		pr = frappe.new_doc("Payment Request")
		pr.update(
			{
				"payment_request_type": "Outward",
				"company": po.company,
				"reference_doctype": "Purchase Order",
				"reference_name": po.name,
				"party_type": "Supplier",
				"party": po.supplier,
				"currency": po.currency,
				"grand_total": po.grand_total,
			}
		)

		with self.set_user(accounts_user):
			self.assertRaises(frappe.PermissionError, pr.insert)

	def test_payment_request_reference_doctype_must_be_allowed(self):
		todo = frappe.get_doc({"doctype": "ToDo", "description": "_Test Payment Request Reference"}).insert()

		pr = frappe.new_doc("Payment Request")
		pr.update(
			{
				"company": "_Test Company",
				"reference_doctype": "ToDo",
				"reference_name": todo.name,
				"grand_total": 100,
			}
		)

		self.assertRaisesRegex(
			frappe.exceptions.ValidationError,
			re.compile(r"Payment Requests cannot be created against"),
			pr.insert,
		)

	def test_payment_request_print_format_must_match_reference(self):
		print_format = frappe.get_doc(
			{
				"doctype": "Print Format",
				"name": "_Test Sales Invoice Print Format",
				"doc_type": "Sales Invoice",
				"module": "Accounts",
				"standard": "No",
				"custom_format": 1,
				"print_format_type": "Jinja",
				"html": "{{ doc.name }}",
			}
		).insert()
		po = create_purchase_order()

		pr = frappe.new_doc("Payment Request")
		pr.update(
			{
				"payment_request_type": "Outward",
				"company": po.company,
				"reference_doctype": "Purchase Order",
				"reference_name": po.name,
				"party_type": "Supplier",
				"party": po.supplier,
				"currency": po.currency,
				"grand_total": po.grand_total,
				"print_format": print_format.name,
			}
		)

		self.assertRaisesRegex(
			frappe.exceptions.ValidationError,
			re.compile(r"is not valid for"),
			pr.insert,
		)

	def test_resend_payment_email_uses_saved_values(self):
		so = make_sales_order()
		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="customer@example.com",
			mute_email=1,
			payment_gateway_account="_Test Gateway - INR - _TC",
			submit_doc=1,
			return_doc=1,
		)

		pr.email_to = "someone-else@example.com"
		pr.resend_payment_email()

		self.send_email.assert_called_once()
		self.assertEqual(pr.email_to, "customer@example.com")

	def test_schedule_payment_request_counts_existing_payment_requests(self):
		si = create_sales_invoice(qty=1, rate=1000)
		make_payment_request(dt="Sales Invoice", dn=si.name, mute_email=1, submit_doc=1, return_doc=1)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Total Payment Request amount cannot be greater than",
			make_payment_request,
			dt="Sales Invoice",
			dn=si.name,
			mute_email=1,
			submit_doc=1,
			schedules=get_payment_schedules_json(si),
		)

	def test_schedule_payment_request_counts_credit_note(self):
		si = create_sales_invoice(qty=1, rate=1000)
		credit_note = create_sales_invoice(
			qty=-1, rate=400, is_return=1, return_against=si.name, do_not_save=1
		)
		credit_note.update_outstanding_for_self = 0
		credit_note.submit()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Total Payment Request amount cannot be greater than",
			make_payment_request,
			dt="Sales Invoice",
			dn=si.name,
			mute_email=1,
			submit_doc=1,
			schedules=get_payment_schedules_json(si),
		)

	def test_gateway_payment_authorization_books_payment(self):
		si = create_sales_invoice(qty=1, rate=1000)
		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
			payment_gateway_account="_Test Gateway - INR - _TC",
		)

		pr.run_method("on_payment_authorized", "Pending")
		pr.reload()
		self.assertEqual(pr.status, "Requested")

		pr.run_method("on_payment_authorized", "Completed")
		pr.reload()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.outstanding_amount, 0)
		self.assertEqual(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"), 0)

	def test_gateway_payment_authorization_as_guest_books_payment(self):
		si = create_sales_invoice(qty=1, rate=1000)
		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
			payment_gateway_account="_Test Gateway - INR - _TC",
		)

		so = make_sales_order(qty=1, rate=1000)
		order_pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
			make_sales_invoice=1,
			payment_gateway_account="_Test Gateway - INR - _TC",
		)

		with self.set_user("Guest"):
			for name in (pr.name, order_pr.name):
				frappe.get_doc("Payment Request", name).run_method("on_payment_authorized", "Completed")
				self.assertEqual(frappe.session.user, "Guest")

		self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "status"), "Paid")
		self.assertEqual(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"), 0)
		self.assertEqual(frappe.db.get_value("Payment Request", order_pr.name, "status"), "Paid")
		self.assertTrue(frappe.db.exists("Sales Invoice Item", {"sales_order": so.name, "docstatus": 1}))

	def test_repeated_gateway_payment_authorization_is_ignored(self):
		si = create_sales_invoice(qty=1, rate=1000)
		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
			payment_gateway_account="_Test Gateway - INR - _TC",
		)

		pr.run_method("on_payment_authorized", "Completed")
		pr.reload()
		pr.run_method("on_payment_authorized", "Completed")

		self.assertEqual(
			frappe.db.count("Payment Entry Reference", {"payment_request": pr.name, "docstatus": 1}),
			1,
		)

	def test_make_payment_request_checks_submit_and_cancel_permission(self):
		si = create_sales_invoice(qty=1, rate=1000)
		so = make_sales_order(qty=1, rate=1000)
		existing_pr = make_payment_request(
			dt="Sales Order", dn=so.name, mute_email=1, submit_doc=1, return_doc=1
		)

		with self.set_user(get_accounts_user()):
			self.assertRaises(
				frappe.PermissionError,
				make_payment_request,
				dt="Sales Invoice",
				dn=si.name,
				mute_email=1,
				submit_doc=1,
			)
			self.assertRaises(
				frappe.PermissionError,
				make_payment_request,
				dt="Sales Order",
				dn=so.name,
				submit_doc=1,
				order_type="Shopping Cart",
			)

		self.assertEqual(frappe.db.get_value("Payment Request", existing_pr.name, "status"), "Requested")

	def test_print_format_list_follows_print_format_permissions(self):
		print_format = frappe.get_doc(
			{
				"doctype": "Print Format",
				"name": "_Test Payment Request Print Format",
				"doc_type": "Sales Invoice",
				"standard": "No",
				"custom_format": 1,
				"print_format_type": "Jinja",
				"html": "<p>{{ doc.name }}</p>",
			}
		).insert()
		# Accounts User has no Print Format role of its own, only select through Desk User
		accounts_user = make_fenced_user("_test_pr_print_format_user@example.com", ["Accounts User"])
		portal_user = make_portal_user("_test_pr_print_format_portal_user@example.com", "_Test Customer")

		with as_user(accounts_user):
			print_formats = get_print_format_list("Sales Invoice")["print_format"]
		self.assertEqual(print_formats[0], "Standard")
		self.assertIn(print_format.name, print_formats)

		for user in (portal_user, "Guest"):
			with self.subTest(user=user), as_user(user):
				self.assertRaises(frappe.PermissionError, get_print_format_list, "Sales Invoice")

	def test_loyalty_points_in_payment_request(self):
		customer = frappe.db.get_value("Customer", {"customer_name": "Test Loyalty Customer"})
		frappe.db.set_value("Customer", customer, "loyalty_program", "Test Single Loyalty")
		create_sales_invoice(customer=customer, qty=1, rate=10000)
		points = cint(
			get_loyalty_details(customer, "Test Single Loyalty", company="_Test Company").get(
				"loyalty_points"
			)
		)
		rate = points + 1000

		normal_order = make_sales_order(customer=customer, qty=1, rate=rate)
		first_cart_order = make_shopping_cart_order(customer, rate)
		second_cart_order = make_shopping_cart_order(customer, rate)
		order_without_program = make_shopping_cart_order("_Test Customer", rate)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"only for Shopping Cart orders",
			make_payment_request,
			dt="Sales Order",
			dn=normal_order.name,
			loyalty_points=10,
			mute_email=1,
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"is not enrolled in a Loyalty Program",
			make_payment_request,
			dt="Sales Order",
			dn=order_without_program.name,
			loyalty_points=10,
			mute_email=1,
		)
		with self.set_user(get_accounts_user()):
			self.assertRaises(
				frappe.PermissionError,
				make_payment_request,
				dt="Sales Order",
				dn=first_cart_order.name,
				loyalty_points=10,
				mute_email=1,
			)

		pr = make_payment_request(
			dt="Sales Order",
			dn=first_cart_order.name,
			loyalty_points=points,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
		)
		self.assertEqual(pr.grand_total, 1000)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Only 0 Loyalty Points",
			make_payment_request,
			dt="Sales Order",
			dn=second_cart_order.name,
			loyalty_points=1,
			mute_email=1,
		)

	def test_payment_request_party_follows_reference(self):
		si = create_sales_invoice(qty=1, rate=1000)
		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si.name,
			party_type="Customer",
			party="_Test Customer 1",
			party_name="_Test Customer 1",
			make_sales_invoice=1,
			mute_email=1,
			return_doc=1,
		)

		self.assertEqual(pr.party, si.customer)
		self.assertEqual(pr.party_name, si.customer_name)
		self.assertFalse(pr.make_sales_invoice)

		pr.party = "_Test Customer 1"
		self.assertRaisesRegex(frappe.ValidationError, "is not the Customer of", pr.save)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"is not valid for Sales Invoice",
			make_payment_request,
			dt="Sales Invoice",
			dn=create_sales_invoice(qty=1, rate=1000).name,
			party_type="Supplier",
			mute_email=1,
			submit_doc=1,
		)

	def test_schedule_payment_request_for_last_term_of_rounded_up_schedule(self):
		so = submit_with_payment_terms(make_sales_order(qty=1, rate=99.99, do_not_save=1), [50, 50])
		self.assertEqual([row.payment_amount for row in so.payment_schedule], [50, 50])

		payment_requests = [
			make_payment_request(
				dt="Sales Order",
				dn=so.name,
				mute_email=1,
				submit_doc=1,
				return_doc=1,
				schedules=get_payment_schedules_json(so, [row]),
			)
			for row in so.payment_schedule
		]
		self.assertEqual([pr.grand_total for pr in payment_requests], [50, 49.99])

		for pr in payment_requests:
			pr.create_payment_entry()
			self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "status"), "Paid")
		self.assertEqual(frappe.db.get_value("Sales Order", so.name, "advance_paid"), 99.99)

	def test_schedule_payment_request_for_all_terms_of_rounded_up_schedule(self):
		si = submit_with_payment_terms(
			create_sales_invoice(qty=1, rate=1, do_not_save=1), [16.67, 16.67, 16.67, 16.67, 16.66, 16.66]
		)
		self.assertEqual(sum(row.payment_amount for row in si.payment_schedule), 1.02)

		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
			schedules=get_payment_schedules_json(si),
		)
		self.assertEqual((pr.grand_total, pr.payment_reference[-1].amount), (1, 0.15))

		pr.create_payment_entry()
		self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "status"), "Paid")
		self.assertEqual(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"), 0)

	def test_schedule_rounding_difference_does_not_allow_requesting_more(self):
		so = submit_with_payment_terms(make_sales_order(qty=1, rate=99.99, do_not_save=1), [50, 50])
		make_payment_request(dt="Sales Order", dn=so.name, mute_email=1, submit_doc=1, return_doc=1)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Total Payment Request amount cannot be greater than",
			make_payment_request,
			dt="Sales Order",
			dn=so.name,
			mute_email=1,
			submit_doc=1,
			schedules=get_payment_schedules_json(so, so.payment_schedule[:1]),
		)


def get_payment_schedules_json(doc, rows=None):
	return json.dumps(
		[
			{
				"name": row.name,
				"payment_term": row.payment_term,
				"due_date": str(row.due_date),
				"payment_amount": row.payment_amount,
				"description": row.description,
			}
			for row in rows or doc.payment_schedule
		]
	)


def submit_with_payment_terms(doc, portions):
	doc.payment_terms_template = create_split_payment_terms_template(portions)
	doc.disable_rounded_total = 1
	doc.payment_schedule = []
	doc.save()
	doc.submit()
	return doc


def create_split_payment_terms_template(portions):
	template_name = "_Test Split Terms " + " ".join(str(portion) for portion in portions)
	if not frappe.db.exists("Payment Terms Template", template_name):
		frappe.get_doc(
			{
				"doctype": "Payment Terms Template",
				"template_name": template_name,
				"terms": [
					{
						"invoice_portion": portion,
						"due_date_based_on": "Day(s) after invoice date",
						"credit_days": index,
					}
					for index, portion in enumerate(portions)
				],
			}
		).insert()
	return template_name


def get_accounts_user():
	accounts_user = "accounts-user@example.com"
	if not frappe.db.exists("User", accounts_user):
		user = frappe.new_doc("User")
		user.email = accounts_user
		user.first_name = "Accounts"
		user.send_welcome_email = 0
		user.add_roles("Accounts User")

	return accounts_user


def make_shopping_cart_order(customer, rate=1000):
	so = make_sales_order(customer=customer, qty=1, rate=rate, do_not_save=True)
	so.order_type = "Shopping Cart"
	so.save()
	so.submit()
	return so


def make_portal_user(email, customer):
	user = make_fenced_user(email, ["Customer"])
	customer_doc = frappe.get_doc("Customer", customer)
	customer_doc.append("portal_users", {"user": user})
	customer_doc.save()
	return user
