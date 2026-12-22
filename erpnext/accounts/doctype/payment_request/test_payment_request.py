# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import json
import re
import sys
import types
from itertools import product
from unittest.mock import MagicMock, patch

import frappe
from frappe.core.doctype.user_permission.test_user_permission import create_user
from frappe.query_builder.functions import Sum
from frappe.tests import change_settings
from frappe.utils import add_days, cint, nowdate

from erpnext.accounts.default_accounts import (
	ADVANCE_PAID,
	ADVANCE_RECEIVED,
	EXCHANGE_GAIN_LOSS,
	WRITE_OFF,
	set_default_account,
)
from erpnext.accounts.doctype.account.test_account import create_account
from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_details
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_terms_template
from erpnext.accounts.doctype.payment_request.payment_request import (
	PaymentRequest,
	get_default_message,
	get_payment_account,
	get_request_bank_account,
	get_subscription_details,
	make_payment_request,
)
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.doctype.subscription.test_subscription import (
	create_plan,
	create_subscription,
	make_plans,
)
from erpnext.accounts.utils import create_payment_gateway_account
from erpnext.buying.doctype.purchase_order.mapper import (
	make_purchase_invoice as make_purchase_invoice_from_order,
)
from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.setup.utils import get_exchange_rate
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.tests.permission_test_utils import as_user, make_fenced_user
from erpnext.tests.utils import ERPNextTestSuite

PAYMENT_URL = "https://example.com/payment"
SEND_EMAIL_MOCK = MagicMock(return_value=None)
GET_PAYMENT_URL_MOCK = MagicMock(return_value=PAYMENT_URL)
GET_PAYMENT_GATEWAY_CONTROLLER_MOCK = MagicMock()

payment_gateways = [
	{
		"doctype": "Payment Gateway",
		"gateway": "_Test Gateway",
		"payment_gateway_account": [
			{
				"is_default": 1,
				"payment_account": "_Test Bank - _TC",
				"currency": "INR",
				"company": "_Test Company",
			},
			{
				"payment_account": "_Test Bank USD - _TC",
				"currency": "USD",
				"company": "_Test Company",
			},
		],
	},
	{
		"doctype": "Payment Gateway",
		"gateway": "_Test Gateway Other",
		"payment_gateway_account": [
			{
				"payment_account": "_Test Bank USD - _TC",
				"payment_channel": "Other",
				"currency": "USD",
				"company": "_Test Company",
			}
		],
	},
	{
		"doctype": "Payment Gateway",
		"gateway": "_Test Gateway Phone",
		"payment_gateway_account": [
			{
				"payment_account": "_Test Bank USD - _TC",
				"payment_channel": "Phone",
				"currency": "USD",
				"company": "_Test Company",
			}
		],
	},
]


@patch(
	"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.get_email_problem",
	new=MagicMock(return_value=None),
)
@patch(
	"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.send_email",
	new=SEND_EMAIL_MOCK,
)
@patch(
	"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.get_payment_url",
	new=GET_PAYMENT_URL_MOCK,
)
@patch(
	"erpnext.accounts.doctype.payment_request.payment_request._get_payment_gateway_controller",
	new=GET_PAYMENT_GATEWAY_CONTROLLER_MOCK,
)
class TestPaymentRequest(ERPNextTestSuite):
	def setUp(self):
		if frappe.db.table_exists("Payment Gateway"):
			for payment_gateway in payment_gateways:
				if not frappe.db.get_value("Payment Gateway", payment_gateway["gateway"], "name"):
					frappe.get_doc(payment_gateway).insert(ignore_permissions=True)

		for mock in (SEND_EMAIL_MOCK, GET_PAYMENT_URL_MOCK, GET_PAYMENT_GATEWAY_CONTROLLER_MOCK):
			mock.reset_mock()
		self.send_email = SEND_EMAIL_MOCK
		self.get_payment_url = GET_PAYMENT_URL_MOCK
		self._get_payment_gateway_controller = GET_PAYMENT_GATEWAY_CONTROLLER_MOCK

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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
		)

		self.assertEqual(pr.reference_doctype, "Sales Order")
		self.assertEqual(pr.reference_name, so_inr.name)
		self.assertEqual(pr.currency, "INR")

		conversion_rate = get_exchange_rate("USD", "INR")

		si_usd = create_sales_invoice(currency="USD", conversion_rate=conversion_rate)
		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si_usd.name,
			recipient_id="saurabh@erpnext.com",
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
		)

		self.assertEqual(pr.reference_doctype, "Sales Invoice")
		self.assertEqual(pr.reference_name, si_usd.name)
		self.assertEqual(pr.currency, "USD")

	def test_payment_channels(self):
		so = make_sales_order(currency="USD")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			payment_gateway="_Test Gateway Other",
			payment_account="_Test Bank USD - _TC",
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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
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
			payment_gateway="_Test Gateway Phone",
			payment_account="_Test Bank USD - _TC",
			phone_number="0712345678",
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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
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

	def test_phone_number_sent_as_recipient(self):
		args = {
			"dt": "Sales Order",
			"dn": make_sales_order(currency="USD").name,
			"payment_gateway": "_Test Gateway Phone",
			"payment_account": "_Test Bank USD - _TC",
			"submit_doc": True,
			"return_doc": True,
		}
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Set the Phone Number",
			make_payment_request,
			**args,
			recipient_id="customer@example.com",
		)
		pr = make_payment_request(**args, recipient_id="0712345678")
		self.assertEqual(pr.phone_number, "0712345678")

	def test_failed_gateway_shows_one_warning(self):
		def fail(payment_gateway):
			frappe.throw("Settings not found")

		self._get_payment_gateway_controller.side_effect = fail
		self.addCleanup(setattr, self._get_payment_gateway_controller, "side_effect", None)

		# with the email muted, the error is the only sign that there is no link
		for mute_email, shown in ((False, "The payment email was not sent"), (True, "Settings not found")):
			frappe.clear_messages()
			with patch.object(PaymentRequest, "get_email_problem", return_value="No payment link"):
				pr = make_payment_request(
					dt="Sales Order",
					dn=make_sales_order(currency="USD").name,
					recipient_id="saurabh@erpnext.com",
					payment_gateway="_Test Gateway",
					payment_account="_Test Bank USD - _TC",
					mute_email=mute_email,
					submit_doc=True,
					return_doc=True,
				)
			self.assertEqual(pr.status, "Requested")
			self.assertFalse(pr.payment_url)

			messages = [message.message for message in frappe.get_message_log()]
			self.assertEqual(len(messages), 1, messages)
			self.assertIn(shown, messages[0])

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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
			return_doc=1,
		)

		pr.save()
		pr.submit()
		pr.create_payment_entry()

		purchase_invoice.load_from_db()
		self.assertEqual(purchase_invoice.status, "Paid")

	def test_payment_entry(self):
		set_default_account("_Test Company", EXCHANGE_GAIN_LOSS, "_Test Exchange Gain/Loss - _TC")
		set_default_account("_Test Company", WRITE_OFF, "_Test Write Off - _TC")
		frappe.db.set_value("Company", "_Test Company", "cost_center", "_Test Cost Center - _TC")

		so_inr = make_sales_order(currency="INR")
		pr = make_payment_request(
			dt="Sales Order",
			dn=so_inr.name,
			recipient_id="saurabh@erpnext.com",
			mute_email=1,
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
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

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Payment Entry", "voucher_no": pe.name},
			fields=["account", "debit", "credit", "against_voucher"],
			order_by="account asc",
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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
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

	@change_settings("Accounts Settings", {"unlink_payment_on_cancellation_of_invoice": 1})
	def test_unlink_advance_request_reverses_separate_account(self):
		company = frappe.get_doc("Company", "_Test Company")
		company.book_advance_payments_in_separate_party_account = 1
		company.set_default_account(
			ADVANCE_RECEIVED,
			create_account(
				parent_account="Current Liabilities - _TC",
				account_name="Customer Advance Request",
				company=company.name,
				account_type="Receivable",
			),
		)
		company.set_default_account(
			ADVANCE_PAID,
			create_account(
				parent_account="Current Assets - _TC",
				account_name="Supplier Advance Request",
				company=company.name,
				account_type="Payable",
			),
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

	def make_po_with_schedule(self):
		po = create_purchase_order(do_not_save=1, currency="INR", qty=1, rate=100)
		po.payment_schedule = []
		po.append("payment_schedule", {"due_date": nowdate(), "payment_amount": 30})
		po.append("payment_schedule", {"due_date": add_days(nowdate(), 1), "payment_amount": 70})
		po.save()
		po.submit()
		return po

	def request_for_schedules(self, po, schedules):
		return make_payment_request(
			dt="Purchase Order",
			dn=po.name,
			mute_email=1,
			return_doc=True,
			schedules=json.dumps(schedules),
		)

	def test_schedule_amounts_are_taken_from_the_reference(self):
		po = self.make_po_with_schedule()
		row = po.payment_schedule[0]

		pr = self.request_for_schedules(
			po, [{"name": row.name, "payment_amount": 250000}, {"name": row.name, "payment_amount": 250000}]
		)

		self.assertEqual(pr.grand_total, 30)
		self.assertEqual(
			[(ref.payment_schedule, ref.amount) for ref in pr.payment_reference], [(row.name, 30)]
		)

	def test_schedule_of_another_reference_is_rejected(self):
		po = self.make_po_with_schedule()
		other_po = self.make_po_with_schedule()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"does not belong to",
			self.request_for_schedules,
			po,
			[{"name": other_po.payment_schedule[0].name, "payment_amount": 30}],
		)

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

	def test_submit_doc_needs_submit_permission(self):
		def args():
			return {
				"dt": "Sales Order",
				"dn": make_sales_order(currency="USD").name,
				"payment_gateway": "_Test Gateway Other",
				"payment_account": "_Test Bank USD - _TC",
				"submit_doc": 1,
				"return_doc": 1,
			}

		accounts_user = create_user("test_pr_accounts_user@example.com", "Accounts User", "Sales User")
		with self.set_user(accounts_user.name):
			self.assertRaises(frappe.PermissionError, make_payment_request, **args())

		accounts_manager = create_user(
			"test_pr_accounts_manager@example.com", "Accounts Manager", "Sales User"
		)
		with self.set_user(accounts_manager.name):
			pr = make_payment_request(**args())
		self.assertEqual(pr.docstatus, 1)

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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
			submit_doc=1,
			return_doc=1,
		)

		pr.email_to = "someone-else@example.com"
		pr.resend_payment_email()

		self.send_email.assert_called_once()
		self.assertEqual(pr.email_to, "customer@example.com")

	def test_portal_customer_pays_own_order_with_document_values(self):
		from frappe.handler import execute_cmd
		from frappe.utils import set_request

		so = make_sales_order()
		user = make_portal_user("_test_portal_payer@example.com", so.customer)
		cmd = "erpnext.accounts.doctype.payment_request.payment_request.make_payment_request"
		portal_form = {
			"dn": so.name,
			"dt": "Sales Order",
			"submit_doc": "1",
			"order_type": "Shopping Cart",
			"grand_total": 1,
			"recipient_id": "attacker@example.com",
			"party": "_Test Customer 1",
			"payment_gateway": "_Test Gateway",
			"payment_account": "_Test Bank USD - _TC",
		}

		self.addCleanup(setattr, frappe.local, "request", None)
		self.addCleanup(setattr, frappe.local, "response", frappe._dict())
		with as_user(user):
			set_request(method="GET", path=f"/api/method/{cmd}")
			frappe.local.form_dict = frappe._dict(portal_form)
			self.assertRaises(frappe.PermissionError, execute_cmd, cmd)

			set_request(method="POST", path=f"/api/method/{cmd}")
			frappe.local.form_dict = frappe._dict(portal_form)
			execute_cmd(cmd)

		self.assertEqual(frappe.local.response.get("type"), "redirect")
		self.assertEqual(frappe.local.response.get("location"), PAYMENT_URL)
		pr = frappe.get_doc("Payment Request", {"reference_name": so.name})
		self.assertEqual(pr.docstatus, 1)
		self.assertEqual(pr.grand_total, so.grand_total)
		self.assertEqual(pr.email_to, so.contact_email)
		self.assertEqual(pr.party, so.customer)
		self.assertTrue(pr.make_sales_invoice)
		self.assertEqual(
			(pr.payment_gateway, pr.payment_account),
			frappe.db.get_value(
				"Payment Gateway Account",
				{"parenttype": "Payment Gateway", "company": so.company, "is_default": 1},
				["parent", "payment_account"],
			),
		)

	def test_request_uses_the_company_default_account(self):
		pr = make_payment_request(dt="Sales Order", dn=make_sales_order().name, return_doc=1)
		self.assertEqual((pr.payment_gateway, pr.payment_account), ("_Test Gateway", "_Test Bank - _TC"))
		self.assertFalse(pr.bank_account)

	def test_inward_request_route(self):
		bank_account = get_company_bank_account()
		so = make_sales_order(currency="INR")

		# naming a bank account picks the bank route over the default gateway, and only one route is kept
		pr = make_payment_request(dt="Sales Order", dn=so.name, bank_account=bank_account, return_doc=1)
		self.assertEqual(pr.bank_account, bank_account)
		self.assertFalse(pr.payment_gateway)
		# an account left without its gateway would still be paid into, though the form hides it
		pr.payment_account = "_Test Bank - _TC"
		pr.save()
		self.assertFalse(pr.payment_account)
		pr.update({"payment_gateway": "_Test Gateway", "payment_account": "_Test Bank - _TC"})
		self.assertRaisesRegex(frappe.ValidationError, "not both", pr.save)

		# with a phone gateway as the default, a gateway that pays by link is picked instead
		frappe.db.set_value(
			"Payment Gateway Account",
			{"parenttype": "Payment Gateway", "company": "_Test Company"},
			"is_default",
			0,
		)
		frappe.db.set_value("Payment Gateway Account", {"parent": "_Test Gateway Phone"}, "is_default", 1)
		pr = make_payment_request(dt="Sales Order", dn=make_sales_order(currency="INR").name, return_doc=1)
		self.assertEqual((pr.payment_gateway, pr.payment_account), ("_Test Gateway", "_Test Bank - _TC"))

		# a phone gateway needs the number to prompt, even when named
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Phone Number",
			make_payment_request,
			dt="Sales Order",
			dn=make_sales_order(currency="USD").name,
			payment_gateway="_Test Gateway Phone",
			payment_account="_Test Bank USD - _TC",
		)

		# with only a phone gateway, desk falls back to the bank route and the portal refuses
		frappe.db.set_value(
			"Payment Gateway Account",
			{
				"parenttype": "Payment Gateway",
				"company": "_Test Company",
				"parent": ["!=", "_Test Gateway Phone"],
			},
			"company",
			"_Test Company 1",
		)
		so = make_sales_order(currency="INR")
		pr = make_payment_request(dt="Sales Order", dn=so.name, return_doc=1)
		self.assertFalse(pr.payment_gateway)

		user = make_portal_user("_test_portal_phone_only@example.com", so.customer)
		with as_user(user):
			self.assertRaisesRegex(
				frappe.ValidationError,
				"Online payment isn't available",
				make_payment_request,
				dt="Sales Order",
				dn=so.name,
				order_type="Shopping Cart",
				submit_doc=1,
			)
		self.assertEqual(frappe.db.count("Payment Request", {"reference_name": so.name, "docstatus": 1}), 0)

	def test_outward_request_has_no_gateway(self):
		frappe.db.set_value(
			"Payment Gateway Account",
			{"parent": "_Test Gateway", "is_default": 1},
			"payment_account",
			"_Test Cash - _TC",
		)
		pr = make_payment_request(dt="Purchase Order", dn=create_purchase_order().name, return_doc=1)
		self.assertFalse(pr.payment_gateway or pr.payment_account)

		# older outward requests got the default gateway, which is hidden on the form
		pr.update({"payment_gateway": "_Test Gateway", "payment_account": "_Test Cash - _TC"})
		self.assertNotEqual(pr.create_payment_entry(submit=False).paid_from, "_Test Cash - _TC")
		pr.save()
		self.assertFalse(pr.payment_gateway or pr.payment_account)

		pr.submit()
		self.assertEqual(pr.status, "Initiated")
		self.get_payment_url.assert_not_called()
		self.send_email.assert_not_called()

	def test_request_without_payments_app_fields(self):
		pr = make_payment_request(
			dt="Sales Order",
			dn=make_sales_order().name,
			bank_account=get_company_bank_account(),
			return_doc=1,
		)
		pr.email_to = "customer@example.com"

		# these are custom fields of the payments app
		for fieldname in (
			"payment_gateway",
			"payment_account",
			"payment_channel",
			"payment_url",
			"phone_number",
		):
			pr.__dict__.pop(fieldname)

		pr.validate()
		pr.before_submit()
		pr.send_email_on_submit()
		# without a gateway the customer is emailed the bank details
		self.send_email.assert_called_once()
		self.assertTrue(pr.get_message())

		with patch(
			"erpnext.accounts.doctype.payment_request.payment_request.get_payment_entry"
		) as get_payment_entry:
			get_payment_entry.return_value.references = [MagicMock()]
			pr.create_payment_entry(submit=False)

		self.assertEqual(get_payment_entry.call_args.kwargs["bank_account"], "_Test Bank - _TC")

	def test_gateway_account_creation_keeps_one_default_per_company(self):
		def default_gateways():
			return frappe.get_all(
				"Payment Gateway Account",
				filters={"parenttype": "Payment Gateway", "company": "_Test Company", "is_default": 1},
				pluck="parent",
			)

		# already has an account in this currency, so nothing changes
		create_payment_gateway_account("_Test Gateway", company="_Test Company")
		self.assertEqual(default_gateways(), ["_Test Gateway"])

		# a new account takes over as the default
		create_payment_gateway_account("_Test Gateway Other", company="_Test Company")
		self.assertEqual(default_gateways(), ["_Test Gateway Other"])

	def test_payment_account_query_needs_gateway_read_permission(self):
		def accounts():
			filters = {"payment_gateway": "_Test Gateway", "company": "_Test Company"}
			return sorted(row[0] for row in get_payment_account("Account", "", "name", 0, 20, filters))

		manager = create_user("test_pga_accounts_manager@example.com", "Accounts Manager")
		with self.set_user(manager.name):
			self.assertEqual(accounts(), ["_Test Bank - _TC", "_Test Bank USD - _TC"])

		accounts_user = create_user("test_pga_accounts_user@example.com", "Accounts User")
		with self.set_user(accounts_user.name):
			self.assertRaises(frappe.PermissionError, accounts)

	def test_portal_payment_leaves_staff_draft_untouched(self):
		so = make_sales_order()
		staff_draft = make_payment_request(dt="Sales Order", dn=so.name, return_doc=1)
		staff_draft.grand_total = 1
		staff_draft.save()
		user = make_portal_user("_test_portal_payer@example.com", so.customer)

		with as_user(user):
			paid = make_payment_request(
				dt="Sales Order", dn=so.name, submit_doc=1, order_type="Shopping Cart"
			)

		self.assertNotEqual(paid.name, staff_draft.name)
		self.assertEqual(paid.docstatus, 1)
		self.assertEqual(paid.grand_total, so.grand_total)
		self.assertEqual(
			frappe.db.get_value("Payment Request", staff_draft.name, ["docstatus", "grand_total"]), (0, 1)
		)

	def test_portal_payment_replaces_own_unpaid_payment_request(self):
		so = make_sales_order()
		user = make_portal_user("_test_portal_payer@example.com", so.customer)

		with as_user(user):
			first = make_payment_request(
				dt="Sales Order", dn=so.name, submit_doc=1, order_type="Shopping Cart"
			)
			second = make_payment_request(
				dt="Sales Order", dn=so.name, submit_doc=1, order_type="Shopping Cart"
			)

		self.assertEqual(frappe.db.get_value("Payment Request", first.name, "docstatus"), 2)
		self.assertEqual(second.docstatus, 1)
		self.assertEqual(second.grand_total, so.grand_total)

	def test_portal_payment_does_not_invoice_an_invoice_or_billed_order(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice

		billed_order = make_sales_order()
		make_sales_invoice(billed_order.name).insert().submit()
		invoice = create_sales_invoice()
		user = make_portal_user("_test_portal_payer@example.com", invoice.customer)

		with as_user(user):
			for doctype, docname in (("Sales Order", billed_order.name), ("Sales Invoice", invoice.name)):
				make_payment_request(dt=doctype, dn=docname, submit_doc=1, order_type="Shopping Cart")

		for docname in (billed_order.name, invoice.name):
			self.assertFalse(
				frappe.db.get_value("Payment Request", {"reference_name": docname}, "make_sales_invoice")
			)

		pr = frappe.get_doc("Payment Request", {"reference_name": invoice.name})
		pr.set_as_paid()
		self.assertEqual(frappe.db.get_value("Payment Request", pr.name, "status"), "Paid")

	def test_portal_payment_refused_outside_own_submitted_orders(self):
		own_order = make_sales_order()
		user = make_portal_user("_test_portal_payer@example.com", own_order.customer)
		cancelled_order = make_sales_order()
		cancelled_order.cancel()
		refused = {
			"another customer's order": (user, "Sales Order", make_sales_order(customer="_Test Customer 1")),
			"draft order": (user, "Sales Order", make_sales_order(do_not_submit=True)),
			"cancelled order": (user, "Sales Order", cancelled_order),
			"doctype the portal cannot pay": (user, "Purchase Order", create_purchase_order()),
			"user without a customer": (
				make_fenced_user("_test_no_rights@example.com", []),
				"Sales Order",
				own_order,
			),
			"guest": ("Guest", "Sales Order", own_order),
		}

		for case, (payer, doctype, doc) in refused.items():
			with self.subTest(case), as_user(payer):
				self.assertRaises(
					frappe.PermissionError,
					make_payment_request,
					dt=doctype,
					dn=doc.name,
					submit_doc=1,
					order_type="Shopping Cart",
				)

	def test_desk_payment_request_still_needs_desk_permissions(self):
		so = make_sales_order()
		accounts_user = make_fenced_user("_test_pr_accounts_user@example.com", ["Accounts User"])
		sales_user = make_fenced_user("_test_pr_sales_user@example.com", ["Sales User"])

		with as_user(accounts_user):
			pr = make_payment_request(dt="Sales Order", dn=so.name, return_doc=1)
		self.assertEqual(pr.reference_name, so.name)

		with as_user(sales_user):
			self.assertRaises(frappe.PermissionError, make_payment_request, dt="Sales Order", dn=so.name)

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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
		)

		pr.run_method("on_payment_authorized", "Pending")
		pr.reload()
		self.assertEqual(pr.status, "Requested")

		pr.run_method("on_payment_authorized", "Completed")
		pr.reload()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.outstanding_amount, 0)
		self.assertEqual(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"), 0)

	def test_phone_payment_is_recorded_once(self):
		invoice = create_sales_invoice(qty=1, rate=1000)
		pos_invoice = create_sales_invoice(qty=1, rate=1000)
		# a POS sale already has the payment on the invoice
		frappe.get_doc(
			{
				"doctype": "Sales Invoice Payment",
				"parenttype": "Sales Invoice",
				"parent": pos_invoice.name,
				"parentfield": "payments",
				"type": "Phone",
				"account": "_Test Bank USD - _TC",
			}
		).db_insert()

		for si, outstanding, payments in ((invoice, 0, 1), (pos_invoice, 1000, 0)):
			pr = make_phone_request(si)
			pr.run_method("on_payment_authorized", "Completed")
			self.assertEqual(pr.reload().status, "Paid")
			self.assertEqual(si.reload().outstanding_amount, outstanding)
			self.assertEqual(
				frappe.db.count("Payment Entry Reference", {"payment_request": pr.name, "docstatus": 1}),
				payments,
			)

	def test_resend_payment_prompt(self):
		si = create_sales_invoice(qty=1, rate=1000)
		pr = make_phone_request(si)
		send_prompt = self._get_payment_gateway_controller.return_value.request_for_payment

		# left by a deleted request that had the same number
		old_prompt = make_phone_prompt(pr, 1000)
		old_prompt.db_set({"status": "Completed", "creation": add_days(pr.creation, -1)})

		prompt = make_phone_prompt(pr, 400)
		send_prompt.reset_mock()
		self.assertRaisesRegex(frappe.ValidationError, "last prompt", pr.resend_payment_prompt)
		send_prompt.assert_not_called()

		# declined, so the whole amount is asked again
		prompt.db_set("status", "Failed")
		pr.db_set("phone_number", "0798765432")
		pr.resend_payment_prompt()
		self.assertEqual(send_prompt.call_args.kwargs["request_amount"], 1000)
		self.assertEqual(send_prompt.call_args.kwargs["phone_number"], "0798765432")
		log = frappe.get_last_doc("Comment", {"reference_name": pr.name, "comment_type": "Info"})
		self.assertRegex(log.content, r"sent a payment prompt for .*1,000.* to 0798765432")

		self.assertEqual(send_prompt.call_args.kwargs["sender"], "0798765432")

		# partly paid, so only the rest is asked
		prompt.db_set("status", "Completed")
		pr.resend_payment_prompt()
		self.assertEqual(send_prompt.call_args.kwargs["request_amount"], 600)

		self.assertRaisesRegex(frappe.ValidationError, "not recorded yet", pr.cancel)
		pr.reload()

		# paid in full but not recorded, so it is recorded without asking again
		make_phone_prompt(pr, 600).db_set("status", "Completed")
		send_prompt.reset_mock()
		pr.resend_payment_prompt()
		send_prompt.assert_not_called()
		self.assertEqual(pr.reload().status, "Paid")
		self.assertEqual(si.reload().outstanding_amount, 0)
		self.assertRaisesRegex(frappe.ValidationError, "Only an unpaid", pr.resend_payment_prompt)

		# refunded, so the request can go too
		payment = frappe.db.get_value("Payment Entry Reference", {"payment_request": pr.name}, "parent")
		frappe.get_doc("Payment Entry", payment).cancel()
		pr.reload().cancel()
		self.assertEqual(pr.status, "Cancelled")

	def test_gateway_payment_authorization_as_guest_books_payment(self):
		si = create_sales_invoice(qty=1, rate=1000)
		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
		)

		so = make_sales_order(qty=1, rate=1000)
		order_pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
			make_sales_invoice=1,
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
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
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
		)

		# read before the first confirmation is recorded, as when both arrive together
		second = frappe.get_doc("Payment Request", pr.name)
		pr.run_method("on_payment_authorized", "Completed")
		second.run_method("on_payment_authorized", "Completed")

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

	def test_points_held_by_orders_are_taken_from_the_points_left_in_lots(self):
		customer = make_customer_with_loyalty_points()
		points = cint(
			get_loyalty_details(customer, "Test Single Loyalty", company="_Test Company").get(
				"loyalty_points"
			)
		)
		# a future invoice spends the lots but not today's balance
		later_sale = create_sales_invoice(
			customer=customer,
			qty=1,
			rate=100000,
			posting_date=add_days(nowdate(), 5),
			set_posting_time=1,
			do_not_save=True,
		)
		later_sale.redeem_loyalty_points = 1
		later_sale.loyalty_points = points - 40
		later_sale.insert().submit()

		make_payment_request(
			dt="Sales Order",
			dn=make_shopping_cart_order(customer).name,
			loyalty_points=30,
			mute_email=1,
			submit_doc=1,
		)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Only 10 Loyalty Points .* can be redeemed. Open Shopping Cart orders hold 30 points",
			make_payment_request,
			dt="Sales Order",
			dn=make_shopping_cart_order(customer).name,
			loyalty_points=20,
			mute_email=1,
		)

	def test_later_payment_request_replaces_the_points_on_the_order(self):
		customer = make_customer_with_loyalty_points()
		so = make_shopping_cart_order(customer, 1000)

		def order_loyalty():
			return frappe.db.get_value("Sales Order", so.name, ["loyalty_points", "loyalty_amount"])

		def request(**args):
			return make_payment_request(
				dt="Sales Order", dn=so.name, mute_email=1, submit_doc=1, return_doc=1, **args
			)

		first = request(loyalty_points=50)
		self.assertEqual(order_loyalty(), (50, 50))

		# a request that is not submitted leaves the points of the submitted one
		draft = make_payment_request(dt="Sales Order", dn=so.name, mute_email=1, return_doc=1)
		self.assertEqual(order_loyalty(), (50, 50))

		if not draft.is_new():
			draft.delete()
		first.cancel()
		second = request(loyalty_points=20)
		self.assertEqual(second.grand_total, 980)
		self.assertEqual(order_loyalty(), (20, 20))

		second.cancel()
		third = request()
		self.assertEqual(third.grand_total, 1000)
		self.assertEqual(order_loyalty(), (0, 0))
		self.assertFalse(make_sales_invoice(so.name).redeem_loyalty_points)

	def test_points_on_an_order_in_foreign_currency_are_taken_off_in_its_currency(self):
		customer = make_customer_with_loyalty_points()
		so = make_sales_order(customer=customer, qty=1, rate=100, currency="USD", do_not_save=True)
		so.conversion_rate = 50
		so.order_type = "Shopping Cart"
		so.insert().submit()

		pr = make_payment_request(
			dt="Sales Order", dn=so.name, loyalty_points=50, mute_email=1, submit_doc=1, return_doc=1
		)

		# 50 points are worth 50 INR, which is 1 USD
		self.assertEqual((pr.currency, pr.grand_total), ("USD", 99))

	def test_portal_customer_redeems_points_on_own_order(self):
		customer = make_customer_with_loyalty_points()
		so = make_shopping_cart_order(customer, 1000)
		user = make_portal_user("_test_portal_payer@example.com", customer)
		self.addCleanup(setattr, frappe.local, "response", frappe._dict())

		with as_user(user):
			pr = make_payment_request(
				dt="Sales Order", dn=so.name, submit_doc=1, order_type="Shopping Cart", loyalty_points="50"
			)

		self.assertEqual(pr.grand_total, 950)
		self.assertEqual(
			frappe.db.get_value("Sales Order", so.name, ["loyalty_points", "loyalty_amount"]), (50, 50)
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

	def test_payment_request_never_emails_reference_owner(self):
		from frappe.core.doctype.user.test_user import test_user

		with test_user(roles=["Accounts User"], generated_id=True) as user:
			si = create_sales_invoice(qty=1, rate=1000)
			si.db_set("owner", user.name)
			pr = make_payment_request(
				dt="Sales Invoice", dn=si.name, payment_gateway="_Test Gateway", mute_email=1, return_doc=1
			)
			self.assertFalse(pr.email_to)

			si = create_sales_invoice(qty=1, rate=1000)
			si.db_set({"owner": user.name, "contact_email": "customer@example.com"})
			pr = make_payment_request(
				dt="Sales Invoice", dn=si.name, payment_gateway="_Test Gateway", mute_email=1, return_doc=1
			)
			self.assertEqual(pr.email_to, "customer@example.com")


def make_shopping_cart_order(customer, rate=1000):
	so = make_sales_order(customer=customer, qty=1, rate=rate, do_not_save=True)
	so.order_type = "Shopping Cart"
	so.save()
	so.submit()
	return so


def make_customer_with_loyalty_points():
	customer = frappe.db.get_value("Customer", {"customer_name": "Test Loyalty Customer"})
	frappe.db.set_value("Customer", customer, "loyalty_program", "Test Single Loyalty")
	create_sales_invoice(customer=customer, qty=1, rate=100000)
	return customer


def get_accounts_user():
	accounts_user = "accounts-user@example.com"
	if not frappe.db.exists("User", accounts_user):
		user = frappe.new_doc("User")
		user.email = accounts_user
		user.first_name = "Accounts"
		user.send_welcome_email = 0
		user.add_roles("Accounts User")

	return accounts_user


def make_portal_user(email, customer):
	user = make_fenced_user(email, ["Customer"])
	customer_doc = frappe.get_doc("Customer", customer)
	customer_doc.append("portal_users", {"user": user})
	customer_doc.save()
	return user


def get_payment_schedules_json(doc):
	return json.dumps(
		[
			{
				"name": row.name,
				"payment_term": row.payment_term,
				"due_date": str(row.due_date),
				"payment_amount": row.payment_amount,
				"description": row.description,
			}
			for row in doc.payment_schedule
		]
	)


@patch(
	"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.get_email_problem",
	new=MagicMock(return_value=None),
)
class TestPaymentRequestV2Gateway(ERPNextTestSuite):
	"""Tests for PaymentController v2 gateway integration."""

	def setUp(self):
		"""Set up payment gateway fixtures for flow tests."""
		for payment_gateway in payment_gateways:
			if not frappe.db.get_value("Payment Gateway", payment_gateway["gateway"], "name"):
				frappe.get_doc(payment_gateway).insert(ignore_permissions=True)

	def _mock_payments_modules(self, is_v2_gateway_return_value):
		"""Helper to mock both payments and payments.utils modules.

		Python requires the parent module to be in sys.modules before importing
		a child module. This helper ensures both are mocked properly.
		"""
		mock_payments = MagicMock()
		mock_utils = MagicMock()
		mock_utils.is_v2_gateway = MagicMock(return_value=is_v2_gateway_return_value)
		mock_payments.utils = mock_utils
		return {"payments": mock_payments, "payments.utils": mock_utils}, mock_utils

	def test_is_v2_gateway_delegates_to_payments_util(self):
		"""_is_v2_gateway delegates to payments.utils.is_v2_gateway."""
		from erpnext.accounts.doctype.payment_request.payment_request import _is_v2_gateway

		modules, mock_utils = self._mock_payments_modules(True)

		with patch.dict(sys.modules, modules):
			result = _is_v2_gateway("_Test Gateway")
			self.assertTrue(result)
			mock_utils.is_v2_gateway.assert_called_once_with("_Test Gateway")

	def test_is_v2_gateway_returns_false_when_payments_util_returns_false(self):
		"""_is_v2_gateway returns False when payments.utils.is_v2_gateway returns False."""
		from erpnext.accounts.doctype.payment_request.payment_request import _is_v2_gateway

		modules, _ = self._mock_payments_modules(False)

		with patch.dict(sys.modules, modules):
			result = _is_v2_gateway("_Test Gateway")
			self.assertFalse(result)

	def test_is_v2_gateway_catches_unexpected_exceptions(self):
		"""_is_v2_gateway catches unexpected exceptions and returns False."""
		from erpnext.accounts.doctype.payment_request.payment_request import _is_v2_gateway

		mock_payments = MagicMock()
		mock_utils = MagicMock()
		mock_utils.is_v2_gateway = MagicMock(side_effect=RuntimeError("Unexpected error"))
		mock_payments.utils = mock_utils
		modules = {"payments": mock_payments, "payments.utils": mock_utils}

		with patch.dict(sys.modules, modules):
			# Should not raise, should return False
			result = _is_v2_gateway("_Test Gateway")
			self.assertFalse(result)

	def test_get_tx_data_returns_required_fields(self):
		"""get_tx_data returns all fields required by TxData."""
		so = make_sales_order(currency="INR")

		# Use make_payment_request to properly populate all mandatory fields
		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)

		tx_data = pr.get_tx_data()

		# Verify all required TxData fields are present
		self.assertIn("amount", tx_data)
		self.assertIn("currency", tx_data)
		self.assertIn("reference_doctype", tx_data)
		self.assertIn("reference_docname", tx_data)
		self.assertIn("payer_contact", tx_data)
		self.assertIn("payer_address", tx_data)
		self.assertIn("loyalty_points", tx_data)
		self.assertIn("discount_amount", tx_data)

		# Verify values - amount should come from get_request_amount()
		self.assertEqual(tx_data.amount, pr.get_request_amount())
		self.assertEqual(tx_data.currency, "INR")
		self.assertEqual(tx_data.reference_doctype, "Payment Request")
		self.assertEqual(tx_data.reference_docname, pr.name)

	def test_get_tx_data_uses_request_amount_not_grand_total(self):
		"""get_tx_data should use get_request_amount() to support partial payments."""
		so = make_sales_order(currency="INR", qty=1, rate=1000)

		# Use make_payment_request to properly populate all mandatory fields
		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)

		# Mock get_request_amount to return a partial amount
		with patch.object(pr, "get_request_amount", return_value=500.0):
			tx_data = pr.get_tx_data()
			# Amount should be the partial request amount, not grand_total
			self.assertEqual(tx_data.amount, 500.0)
			self.assertNotEqual(tx_data.amount, pr.grand_total)

	def test_get_party_contact_and_address_returns_whitelisted_fields_only(self):
		"""_get_party_contact_and_address should only return payment-relevant fields."""
		# Create a customer with contact and address to ensure assertions run
		customer = frappe.get_doc("Customer", "_Test Customer")

		# Create or get test contact
		contact_name = f"_Test Contact for {customer.name}"
		if not frappe.db.exists("Contact", contact_name):
			test_contact = frappe.get_doc(
				{
					"doctype": "Contact",
					"first_name": "Test",
					"last_name": "Contact",
					"email_id": "test.contact@example.com",
					"phone": "+1234567890",
				}
			)
			test_contact.insert(ignore_permissions=True)
			contact_name = test_contact.name

		# Create or get test address
		address_name = f"_Test Address for {customer.name}"
		if not frappe.db.exists("Address", {"address_title": address_name}):
			test_address = frappe.get_doc(
				{
					"doctype": "Address",
					"address_title": address_name,
					"address_type": "Billing",
					"address_line1": "123 Test Street",
					"city": "Test City",
					"country": "United States",
				}
			)
			test_address.insert(ignore_permissions=True)
			address_name = test_address.name

		# Link contact and address to customer; a reused contact may not be linked yet
		for doctype, name in (("Contact", contact_name), ("Address", address_name)):
			linked_doc = frappe.get_doc(doctype, name)
			if not linked_doc.has_link("Customer", customer.name):
				linked_doc.append("links", {"link_doctype": "Customer", "link_name": customer.name})
				linked_doc.save(ignore_permissions=True)
			customer.set(f"customer_primary_{doctype.lower()}", linked_doc.name)
		customer.save(ignore_permissions=True)

		pr = frappe.new_doc("Payment Request")
		pr.party_type = "Customer"
		pr.party = customer.name

		contact, address = pr._get_party_contact_and_address()

		# Assertions should always run now that we've ensured contact/address exist
		self.assertTrue(contact, "Contact should be returned")
		allowed_contact_fields = {"first_name", "last_name", "email_id", "email", "phone"}
		self.assertTrue(set(contact.keys()).issubset(allowed_contact_fields))
		# Verify internal/sensitive fields are NOT present
		self.assertNotIn("owner", contact)
		self.assertNotIn("creation", contact)
		self.assertNotIn("modified", contact)
		self.assertNotIn("doctype", contact)

		self.assertTrue(address, "Address should be returned")
		allowed_address_fields = {"address_line1", "address_line2", "city", "state", "pincode", "country"}
		self.assertTrue(set(address.keys()).issubset(allowed_address_fields))
		# Verify internal/sensitive fields are NOT present
		self.assertNotIn("owner", address)
		self.assertNotIn("creation", address)
		self.assertNotIn("modified", address)
		self.assertNotIn("doctype", address)

	def test_get_party_contact_and_address_handles_missing_party(self):
		"""_get_party_contact_and_address returns empty dicts for missing party."""
		pr = frappe.new_doc("Payment Request")
		pr.party_type = None
		pr.party = None

		contact, address = pr._get_party_contact_and_address()

		self.assertEqual(contact, {})
		self.assertEqual(address, {})

	def test_get_party_contact_and_address_handles_deleted_party(self):
		"""_get_party_contact_and_address handles deleted party gracefully."""
		pr = frappe.new_doc("Payment Request")
		pr.party_type = "Customer"
		pr.party = "NonExistentCustomer12345"

		contact, address = pr._get_party_contact_and_address()

		self.assertEqual(contact, {})
		self.assertEqual(address, {})

	def test_v2_gateway_uses_process_v2_gateway(self):
		"""v2 gateways should use _process_v2_gateway flow, not legacy flow."""
		so = make_sales_order(currency="INR")

		with patch(
			"erpnext.accounts.doctype.payment_request.payment_request._is_v2_gateway",
			return_value=True,
		):
			with patch(
				"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest._process_v2_gateway"
			) as mock_process_v2:
				with patch(
					"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.set_payment_request_url"
				) as mock_set_url:
					with patch(
						"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.send_email"
					):
						make_payment_request(
							dt="Sales Order",
							dn=so.name,
							recipient_id="test@example.com",
							payment_gateway="_Test Gateway",
							payment_account="_Test Bank - _TC",
							mute_email=True,
							submit_doc=True,
							return_doc=True,
						)

						# v2 flow should be called
						mock_process_v2.assert_called_once()
						# Legacy flow should NOT be called
						mock_set_url.assert_not_called()

	def test_v1_gateway_uses_legacy_flow(self):
		"""v1 gateways should use set_payment_request_url flow, not v2 flow."""
		so = make_sales_order(currency="INR")

		with patch(
			"erpnext.accounts.doctype.payment_request.payment_request._is_v2_gateway",
			return_value=False,
		):
			with patch(
				"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.set_payment_request_url"
			) as mock_set_url:
				with patch(
					"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest._process_v2_gateway"
				) as mock_process_v2:
					with patch(
						"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.get_payment_url",
						return_value=PAYMENT_URL,
					):
						with patch(
							"erpnext.accounts.doctype.payment_request.payment_request._get_payment_gateway_controller"
						):
							with patch(
								"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.send_email"
							):
								make_payment_request(
									dt="Sales Order",
									dn=so.name,
									recipient_id="test@example.com",
									payment_gateway="_Test Gateway",
									payment_account="_Test Bank - _TC",
									mute_email=True,
									submit_doc=True,
									return_doc=True,
								)

								# Legacy flow should be called
								mock_set_url.assert_called_once()
								# v2 flow should NOT be called
								mock_process_v2.assert_not_called()

	# ============================================================================
	# Codecov Gap Tests
	# ============================================================================

	def test_is_v2_gateway_shows_no_message_without_v2_support(self):
		from erpnext.accounts.doctype.payment_request.payment_request import _is_v2_gateway

		frappe.clear_messages()
		# a payments version without the v2 helper, then no payments app at all
		with patch.dict(sys.modules, {"payments.utils": types.ModuleType("payments.utils")}):
			self.assertFalse(_is_v2_gateway("_Test Gateway"))
		with patch("frappe.get_installed_apps", return_value=["frappe", "erpnext"]):
			self.assertFalse(_is_v2_gateway("_Test Gateway"))

		self.assertFalse(frappe.get_message_log())

	def test_process_v2_gateway_handles_initiate_failure(self):
		"""_process_v2_gateway shows user-friendly error on initiate failure."""
		so = make_sales_order(currency="INR")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)
		# Ensure payment_gateway is set (make_payment_request may not populate it)
		pr.payment_gateway = "_Test Gateway"

		# Mock PaymentController to raise an exception
		mock_controller = MagicMock()
		mock_controller.initiate = MagicMock(side_effect=Exception("Gateway connection failed"))

		with patch("erpnext.accounts.doctype.payment_request.payment_request.payment_app_import_guard"):
			with patch.dict(
				sys.modules,
				{
					"payments": MagicMock(),
					"payments.controllers": MagicMock(PaymentController=mock_controller),
				},
			):
				with self.assertRaises(frappe.ValidationError) as context:
					pr._process_v2_gateway()

				self.assertIn("Failed to initiate payment", str(context.exception))
				self.assertIn("_Test Gateway", str(context.exception))

	def test_process_v2_gateway_handles_none_psl(self):
		"""_process_v2_gateway throws when PaymentController returns None PSL."""
		so = make_sales_order(currency="INR")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)

		# Mock PaymentController.initiate to return (controller, None)
		mock_controller_class = MagicMock()
		mock_controller_class.initiate = MagicMock(return_value=(MagicMock(), None))

		with patch("erpnext.accounts.doctype.payment_request.payment_request.payment_app_import_guard"):
			with patch.dict(
				sys.modules,
				{
					"payments": MagicMock(),
					"payments.controllers": MagicMock(PaymentController=mock_controller_class),
				},
			):
				with self.assertRaises(frappe.ValidationError) as context:
					pr._process_v2_gateway()

				self.assertIn("failed to create a payment session", str(context.exception))

	def test_process_v2_gateway_sets_payment_session_log(self):
		"""_process_v2_gateway sets payment_session_log field when it exists."""
		so = make_sales_order(currency="INR")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)

		# Add payment_session_log attribute to simulate custom field
		pr.payment_session_log = None

		mock_controller_class = MagicMock()
		mock_controller_class.initiate = MagicMock(return_value=(MagicMock(), "PSL-00001"))
		mock_controller_class.get_payment_url = MagicMock(return_value="https://pay.example.com/xyz")

		with patch("erpnext.accounts.doctype.payment_request.payment_request.payment_app_import_guard"):
			with patch.dict(
				sys.modules,
				{
					"payments": MagicMock(),
					"payments.controllers": MagicMock(PaymentController=mock_controller_class),
				},
			):
				pr._process_v2_gateway()

				self.assertEqual(pr.payment_session_log, "PSL-00001")
				self.assertEqual(pr.payment_url, "https://pay.example.com/xyz")

	def test_get_party_contact_and_address_supplier(self):
		"""_get_party_contact_and_address works for Supplier party type."""
		# Get or create test supplier
		supplier_name = "_Test Supplier"
		if not frappe.db.exists("Supplier", supplier_name):
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": supplier_name,
					"supplier_group": "Services",
				}
			).insert(ignore_permissions=True)

		supplier = frappe.get_doc("Supplier", supplier_name)
		original_contact = supplier.supplier_primary_contact
		original_address = supplier.supplier_primary_address

		# Create test contact for supplier (always recreate to ensure known state)
		contact_name = "_Test PR Supplier Contact"
		if frappe.db.exists("Contact", contact_name):
			frappe.delete_doc("Contact", contact_name, force=True)

		test_contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "SupplierTest",
				"last_name": "Contact",
				# Email and phone are set via child tables in Frappe
				"email_ids": [{"email_id": "supplier.test@example.com", "is_primary": 1}],
				"phone_nos": [{"phone": "+9876543210", "is_primary_phone": 1}],
			}
		)
		test_contact.insert(ignore_permissions=True)

		# Create test address for supplier (always recreate to ensure known state)
		address_title = "_Test PR Supplier Address"
		existing_address = frappe.db.get_value("Address", {"address_title": address_title}, "name")
		if existing_address:
			frappe.delete_doc("Address", existing_address, force=True)

		test_address = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": address_title,
				"address_type": "Billing",
				"address_line1": "456 Supplier Street",
				"city": "Supplier City",
				"country": "United States",
			}
		)
		test_address.insert(ignore_permissions=True)

		try:
			# Link contact and address to supplier
			supplier.db_set("supplier_primary_contact", test_contact.name, update_modified=False)
			supplier.db_set("supplier_primary_address", test_address.name, update_modified=False)

			pr = frappe.new_doc("Payment Request")
			pr.party_type = "Supplier"
			pr.party = supplier.name

			contact, address = pr._get_party_contact_and_address()

			self.assertTrue(contact, "Contact should be returned for Supplier")
			self.assertEqual(contact.get("first_name"), "SupplierTest")
			self.assertEqual(contact.get("email_id"), "supplier.test@example.com")

			self.assertTrue(address, "Address should be returned for Supplier")
			self.assertEqual(address.get("address_line1"), "456 Supplier Street")
			self.assertEqual(address.get("city"), "Supplier City")
		finally:
			# Restore original values
			supplier.db_set("supplier_primary_contact", original_contact, update_modified=False)
			supplier.db_set("supplier_primary_address", original_address, update_modified=False)
			frappe.delete_doc("Contact", test_contact.name, force=True)
			frappe.delete_doc("Address", test_address.name, force=True)

	def test_get_party_contact_and_address_unsupported_party_type(self):
		"""_get_party_contact_and_address returns empty dicts for unsupported party types."""
		pr = frappe.new_doc("Payment Request")
		pr.party_type = "Lead"  # Not in field_map (only Customer/Supplier supported)
		pr.party = "some-lead-name"

		# Mock the party lookup to avoid DoesNotExistError for Lead
		with patch.object(frappe, "get_doc", return_value=MagicMock()):
			contact, address = pr._get_party_contact_and_address()

		self.assertEqual(contact, {})
		self.assertEqual(address, {})

	def test_get_party_contact_and_address_deleted_contact(self):
		"""_get_party_contact_and_address handles deleted contact gracefully."""
		customer = frappe.get_doc("Customer", "_Test Customer")

		# Set a nonexistent contact name
		original_contact = customer.customer_primary_contact
		customer.db_set("customer_primary_contact", "NonExistentContact12345", update_modified=False)

		try:
			pr = frappe.new_doc("Payment Request")
			pr.party_type = "Customer"
			pr.party = customer.name

			contact, _address = pr._get_party_contact_and_address()

			# Should return empty dict for contact, not raise
			self.assertEqual(contact, {})
		finally:
			# Restore original contact
			customer.db_set("customer_primary_contact", original_contact, update_modified=False)

	def test_get_party_contact_and_address_deleted_address(self):
		"""_get_party_contact_and_address handles deleted address gracefully."""
		customer = frappe.get_doc("Customer", "_Test Customer")

		# Set a nonexistent address name
		original_address = customer.customer_primary_address
		customer.db_set("customer_primary_address", "NonExistentAddress12345", update_modified=False)

		try:
			pr = frappe.new_doc("Payment Request")
			pr.party_type = "Customer"
			pr.party = customer.name

			_contact, address = pr._get_party_contact_and_address()

			# Should return empty dict for address, not raise
			self.assertEqual(address, {})
		finally:
			# Restore original address
			customer.db_set("customer_primary_address", original_address, update_modified=False)

	# ============================================================================
	# before_submit Flow Gap Tests
	# ============================================================================

	def test_v2_gateway_sends_email_when_not_muted(self):
		"""v2 gateways should send email when mute_email is False."""
		so = make_sales_order(currency="INR")

		with patch(
			"erpnext.accounts.doctype.payment_request.payment_request._is_v2_gateway",
			return_value=True,
		):
			with patch(
				"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest._process_v2_gateway"
			):
				with patch(
					"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.send_email"
				) as mock_send_email:
					with patch(
						"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.make_communication_entry"
					) as mock_make_comm:
						make_payment_request(
							dt="Sales Order",
							dn=so.name,
							recipient_id="test@example.com",
							payment_gateway="_Test Gateway",
							payment_account="_Test Bank - _TC",
							mute_email=False,  # Email should be sent
							submit_doc=True,
							return_doc=True,
						)

						mock_send_email.assert_called_once()
						mock_make_comm.assert_called_once()

	def test_v1_phone_payment_skips_email(self):
		"""Phone payment channel should skip email sending entirely."""
		so = make_sales_order(currency="INR")

		with patch(
			"erpnext.accounts.doctype.payment_request.payment_request._is_v2_gateway",
			return_value=False,
		):
			with patch(
				"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.request_phone_payment"
			) as mock_phone:
				with patch(
					"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.send_email"
				) as mock_send_email:
					with patch(
						"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.make_communication_entry"
					) as mock_make_comm:
						pr = make_payment_request(
							dt="Sales Order",
							dn=so.name,
							recipient_id="test@example.com",
							payment_gateway="_Test Gateway",
							payment_account="_Test Bank - _TC",
							mute_email=False,
							submit_doc=False,
							return_doc=True,
						)
						pr.payment_channel = "Phone"
						pr.phone_number = "0712345678"
						pr.submit()

						# Phone payment should be called
						mock_phone.assert_called_once()
						# Email should NOT be sent for phone payments
						mock_send_email.assert_not_called()
						mock_make_comm.assert_not_called()

	def test_no_payment_gateway_skips_payment_processing(self):
		"""Payment request without gateway should skip all payment processing."""
		so = make_sales_order(currency="INR")

		with patch("erpnext.accounts.doctype.payment_request.payment_request._is_v2_gateway") as mock_is_v2:
			with patch(
				"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest._process_v2_gateway"
			) as mock_v2:
				with patch(
					"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.set_payment_request_url"
				) as mock_v1:
					pr = make_payment_request(
						dt="Sales Order",
						dn=so.name,
						recipient_id="test@example.com",
						mute_email=True,
						submit_doc=False,
						return_doc=True,
					)
					# Clear the payment gateway, the customer pays into the bank account instead
					pr.payment_gateway = None
					pr.bank_account = get_company_bank_account()
					pr.submit()

					# Neither v1 nor v2 flow should be called
					mock_is_v2.assert_not_called()
					mock_v2.assert_not_called()
					mock_v1.assert_not_called()

	def test_outward_payment_request_skips_gateway_processing(self):
		"""Outward payment requests should not trigger v1/v2 gateway flows."""
		po = create_purchase_order()

		with patch("erpnext.accounts.doctype.payment_request.payment_request._is_v2_gateway") as mock_is_v2:
			with patch(
				"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest._process_v2_gateway"
			) as mock_v2:
				with patch(
					"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.set_payment_request_url"
				) as mock_v1:
					pr = make_payment_request(
						dt="Purchase Order",
						dn=po.name,
						recipient_id="test@example.com",
						mute_email=True,
						submit_doc=True,
						return_doc=True,
					)

					# Outward requests should not call gateway processing
					mock_is_v2.assert_not_called()
					mock_v2.assert_not_called()
					mock_v1.assert_not_called()
					self.assertEqual(pr.payment_request_type, "Outward")
					self.assertEqual(pr.status, "Initiated")

	def test_flags_mute_email_suppresses_communication(self):
		"""flags.mute_email should suppress email even when mute_email field is False."""
		so = make_sales_order(currency="INR")

		with patch(
			"erpnext.accounts.doctype.payment_request.payment_request._is_v2_gateway",
			return_value=True,
		):
			with patch(
				"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest._process_v2_gateway"
			):
				with patch(
					"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.send_email"
				) as mock_send_email:
					pr = make_payment_request(
						dt="Sales Order",
						dn=so.name,
						recipient_id="test@example.com",
						payment_gateway="_Test Gateway",
						payment_account="_Test Bank - _TC",
						mute_email=False,  # Field says don't mute
						submit_doc=False,
						return_doc=True,
					)
					pr.flags.mute_email = True  # But flag says mute
					pr.submit()

					# Email should NOT be sent because of flags.mute_email
					mock_send_email.assert_not_called()

	# ============================================================================
	# _get_party_contact_and_address Edge Case Tests
	# ============================================================================

	def test_contact_uses_mobile_no_fallback(self):
		"""Contact with mobile_no but no phone should use mobile_no as fallback."""
		customer = frappe.get_doc("Customer", "_Test Customer")

		# Create contact with only mobile_no (via phone_nos child table)
		contact_name = "_Test Contact Mobile Only"
		if frappe.db.exists("Contact", contact_name):
			frappe.delete_doc("Contact", contact_name, force=True)

		test_contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "Mobile",
				"last_name": "Only",
				"email_id": "mobile.only@example.com",
				# Phone numbers in Frappe are set via the phone_nos child table
				# is_primary_mobile_no sets the mobile_no field, is_primary_phone sets phone
				"phone_nos": [{"phone": "+1999888777", "is_primary_mobile_no": 1}],
			}
		)
		test_contact.insert(ignore_permissions=True)

		original_contact = customer.customer_primary_contact
		customer.db_set("customer_primary_contact", test_contact.name, update_modified=False)

		try:
			pr = frappe.new_doc("Payment Request")
			pr.party_type = "Customer"
			pr.party = customer.name

			contact, _ = pr._get_party_contact_and_address()

			# Should fall back to mobile_no since phone is empty
			self.assertEqual(contact.get("phone"), "+1999888777")
		finally:
			customer.db_set("customer_primary_contact", original_contact, update_modified=False)
			frappe.delete_doc("Contact", test_contact.name, force=True)

	def test_contact_with_no_email_returns_empty_string(self):
		"""Contact without email_id should return empty string, not None."""
		customer = frappe.get_doc("Customer", "_Test Customer")

		# Create contact without email
		contact_name = "_Test Contact No Email"
		if frappe.db.exists("Contact", contact_name):
			frappe.delete_doc("Contact", contact_name, force=True)

		test_contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "No",
				"last_name": "Email",
				"email_id": "",  # No email
				"phone": "+1234567890",
			}
		)
		test_contact.insert(ignore_permissions=True)

		original_contact = customer.customer_primary_contact
		customer.db_set("customer_primary_contact", test_contact.name, update_modified=False)

		try:
			pr = frappe.new_doc("Payment Request")
			pr.party_type = "Customer"
			pr.party = customer.name

			contact, _ = pr._get_party_contact_and_address()

			# Should be empty string, not None
			self.assertEqual(contact.get("email_id"), "")
			self.assertEqual(contact.get("email"), "")
			self.assertIsNotNone(contact.get("email_id"))
		finally:
			customer.db_set("customer_primary_contact", original_contact, update_modified=False)
			frappe.delete_doc("Contact", test_contact.name, force=True)

	def test_address_with_missing_optional_fields(self):
		"""Address missing optional fields should return empty strings."""
		customer = frappe.get_doc("Customer", "_Test Customer")

		# Create minimal address
		address_title = "_Test Minimal Address"
		existing = frappe.db.get_value("Address", {"address_title": address_title}, "name")
		if existing:
			frappe.delete_doc("Address", existing, force=True)

		test_address = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": address_title,
				"address_type": "Billing",
				"address_line1": "123 Main St",
				# No address_line2, state, pincode
				"city": "Test City",
				"country": "United States",
			}
		)
		test_address.insert(ignore_permissions=True)

		original_address = customer.customer_primary_address
		customer.db_set("customer_primary_address", test_address.name, update_modified=False)

		try:
			pr = frappe.new_doc("Payment Request")
			pr.party_type = "Customer"
			pr.party = customer.name

			_, address = pr._get_party_contact_and_address()

			# Optional fields should be empty strings, not None
			self.assertEqual(address.get("address_line2"), "")
			self.assertEqual(address.get("state"), "")
			self.assertEqual(address.get("pincode"), "")
			# Required fields should have values
			self.assertEqual(address.get("address_line1"), "123 Main St")
			self.assertEqual(address.get("city"), "Test City")
		finally:
			customer.db_set("customer_primary_address", original_address, update_modified=False)
			frappe.delete_doc("Address", test_address.name, force=True)

	def test_customer_without_primary_contact(self):
		"""Customer without primary_contact set should return empty contact dict."""
		customer = frappe.get_doc("Customer", "_Test Customer")

		original_contact = customer.customer_primary_contact
		customer.db_set("customer_primary_contact", None, update_modified=False)

		try:
			pr = frappe.new_doc("Payment Request")
			pr.party_type = "Customer"
			pr.party = customer.name

			contact, _ = pr._get_party_contact_and_address()

			self.assertEqual(contact, {})
		finally:
			customer.db_set("customer_primary_contact", original_contact, update_modified=False)

	def test_customer_without_primary_address(self):
		"""Customer without primary_address set should return empty address dict."""
		customer = frappe.get_doc("Customer", "_Test Customer")

		original_address = customer.customer_primary_address
		customer.db_set("customer_primary_address", None, update_modified=False)

		try:
			pr = frappe.new_doc("Payment Request")
			pr.party_type = "Customer"
			pr.party = customer.name

			_, address = pr._get_party_contact_and_address()

			self.assertEqual(address, {})
		finally:
			customer.db_set("customer_primary_address", original_address, update_modified=False)

	# ============================================================================
	# get_tx_data Edge Case Tests
	# ============================================================================

	def test_get_tx_data_multi_currency(self):
		"""get_tx_data handles multi-currency payment requests correctly."""
		# Create USD sales order
		so = make_sales_order(currency="USD", qty=1, rate=100)

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank USD - _TC",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)

		tx_data = pr.get_tx_data()

		self.assertEqual(tx_data.currency, "USD")
		self.assertGreater(tx_data.amount, 0)

	def test_get_tx_data_without_party(self):
		"""get_tx_data returns empty contact/address when party is not set."""
		so = make_sales_order(currency="INR")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)
		# Clear party info
		pr.party_type = None
		pr.party = None

		tx_data = pr.get_tx_data()

		self.assertEqual(tx_data.payer_contact, {})
		self.assertEqual(tx_data.payer_address, {})

	def test_get_tx_data_loyalty_and_discount_are_none(self):
		"""get_tx_data sets loyalty_points and discount_amount to None."""
		so = make_sales_order(currency="INR")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)

		tx_data = pr.get_tx_data()

		# These are explicitly set to None as per current implementation
		self.assertIsNone(tx_data.loyalty_points)
		self.assertIsNone(tx_data.discount_amount)

	# ============================================================================
	# _process_v2_gateway Success Path Tests
	# ============================================================================

	def test_process_v2_gateway_sets_payment_url(self):
		"""_process_v2_gateway sets payment_url from PaymentController."""
		so = make_sales_order(currency="INR")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)

		expected_url = "https://gateway.example.com/pay/session123"
		mock_controller_class = MagicMock()
		mock_controller_class.initiate = MagicMock(return_value=(MagicMock(), "PSL-00001"))
		mock_controller_class.get_payment_url = MagicMock(return_value=expected_url)

		with patch("erpnext.accounts.doctype.payment_request.payment_request.payment_app_import_guard"):
			with patch.dict(
				sys.modules,
				{
					"payments": MagicMock(),
					"payments.controllers": MagicMock(PaymentController=mock_controller_class),
				},
			):
				pr._process_v2_gateway()

				self.assertEqual(pr.payment_url, expected_url)
				mock_controller_class.get_payment_url.assert_called_once_with("PSL-00001")

	def test_process_v2_gateway_logs_error_on_failure(self):
		"""_process_v2_gateway logs error with frappe.log_error on initiate failure."""
		so = make_sales_order(currency="INR")

		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			payment_gateway="_Test Gateway",
			payment_account="_Test Bank - _TC",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)
		# Ensure payment_gateway is set (make_payment_request may not populate it)
		pr.payment_gateway = "_Test Gateway"

		mock_controller_class = MagicMock()
		mock_controller_class.initiate = MagicMock(side_effect=Exception("API timeout"))

		with patch("erpnext.accounts.doctype.payment_request.payment_request.payment_app_import_guard"):
			with patch.dict(
				sys.modules,
				{
					"payments": MagicMock(),
					"payments.controllers": MagicMock(PaymentController=mock_controller_class),
				},
			):
				with patch("frappe.log_error") as mock_log_error:
					with self.assertRaises(frappe.ValidationError):
						pr._process_v2_gateway()

					# Verify error was logged
					mock_log_error.assert_called_once()
					call_kwargs = mock_log_error.call_args
					self.assertIn("Payment Initialization Failed", str(call_kwargs))
					self.assertIn("_Test Gateway", str(call_kwargs))

	def test_payment_request_with_subscription(self):
		make_plans()

		# the plan's gateway is picked over the company default
		gateway = frappe.get_doc("Payment Gateway", "_Test Gateway Other")
		gateway.append(
			"payment_gateway_account",
			{"payment_account": "_Test Bank - _TC", "currency": "INR", "company": "_Test Company"},
		)
		gateway.save()

		subscription_plan = frappe.get_doc("Subscription Plan", "_Test Plan Name")
		subscription_plan.payment_gateway = "_Test Gateway Other"
		subscription_plan.payment_account = "_Test Bank - _TC"
		subscription_plan.save()

		subscription = create_subscription(
			plans=[{"plan": "_Test Plan Name", "qty": 1}],
			start_date=nowdate(),
			generate_invoice_at="Prepaid (bill at period start)",
			submit_invoice=1,
		)
		invoice_name = frappe.get_value(
			"Sales Invoice",
			{
				"subscription": subscription.name,
				"docstatus": 1,
				"is_return": 0,
			},
			"name",
			order_by="from_date asc",
		)

		payment_request = make_payment_request(
			dt="Sales Invoice",
			dn=invoice_name,
			recipient_id="test@example.com",
		)

		self.assertEqual(payment_request.is_a_subscription, 1)
		self.assertEqual(len(payment_request.subscription_plans), 1)
		self.assertEqual(
			(payment_request.payment_gateway, payment_request.payment_account),
			("_Test Gateway Other", "_Test Bank - _TC"),
		)

		subscription_plan = payment_request.subscription_plans[0]
		self.assertEqual(subscription_plan.plan, "_Test Plan Name")
		self.assertEqual(subscription_plan.qty, 1)
		self.assertEqual(payment_request.reference_doctype, "Sales Invoice")
		self.assertEqual(payment_request.reference_name, invoice_name)

	def test_payment_request_without_subscription(self):
		si = create_sales_invoice()
		payment_request = make_payment_request(
			dt="Sales Invoice",
			dn=si.name,
			recipient_id="test@example.com",
		)
		self.assertEqual(payment_request.is_a_subscription, 0)
		self.assertEqual(len(payment_request.subscription_plans), 0)
		self.assertEqual(payment_request.reference_doctype, "Sales Invoice")
		self.assertEqual(payment_request.reference_name, si.name)

	def test_payment_request_with_subscription_for_purchase_invoice(self):
		make_plans()

		subscription_plan = frappe.get_doc("Subscription Plan", "_Test Plan Name")
		subscription_plan.payment_gateway = "_Test Gateway"
		subscription_plan.payment_account = "_Test Bank - _TC"
		subscription_plan.save()

		subscription = create_subscription(
			party_type="Supplier",
			party="_Test Supplier",
			plans=[{"plan": "_Test Plan Name", "qty": 1}],
			start_date=nowdate(),
			generate_invoice_at="Prepaid (bill at period start)",
			submit_invoice=1,
		)
		invoice_name = frappe.get_value(
			"Purchase Invoice",
			{
				"subscription": subscription.name,
				"docstatus": 1,
				"is_return": 0,
			},
			"name",
			order_by="from_date asc",
		)

		payment_request = make_payment_request(
			dt="Purchase Invoice",
			dn=invoice_name,
			party_type="Supplier",
			party="_Test Supplier",
			recipient_id="test@example.com",
		)

		# only a gateway charges the plans, and an outward request has none
		self.assertEqual(payment_request.is_a_subscription, 0)
		self.assertEqual(len(payment_request.subscription_plans), 0)
		self.assertEqual(payment_request.reference_doctype, "Purchase Invoice")
		self.assertEqual(payment_request.reference_name, invoice_name)

	def test_payment_request_without_subscription_for_purchase_invoice(self):
		pi = make_purchase_invoice()
		payment_request = make_payment_request(
			dt="Purchase Invoice",
			dn=pi.name,
			party_type="Supplier",
			party=pi.supplier,
			recipient_id="test@example.com",
		)
		self.assertEqual(payment_request.is_a_subscription, 0)
		self.assertEqual(len(payment_request.subscription_plans), 0)
		self.assertEqual(payment_request.reference_doctype, "Purchase Invoice")
		self.assertEqual(payment_request.reference_name, pi.name)

	def test_get_subscription_details_returns_empty_for_doctype_without_subscription_field(self):
		so = make_sales_order()
		self.assertEqual(get_subscription_details("Sales Order", so.name), [])

	def test_get_subscription_details_requires_read_permission_on_reference(self):
		si = create_sales_invoice()

		restricted_user = "no-roles@example.com"
		if not frappe.db.exists("User", restricted_user):
			user = frappe.new_doc("User")
			user.email = restricted_user
			user.first_name = "No Roles"
			user.send_welcome_email = 0
			user.insert()

		accounts_user = "accounts-user@example.com"
		if not frappe.db.exists("User", accounts_user):
			user = frappe.new_doc("User")
			user.email = accounts_user
			user.first_name = "Accounts"
			user.send_welcome_email = 0
			user.add_roles("Accounts User")

		with self.set_user(restricted_user):
			self.assertRaises(frappe.PermissionError, get_subscription_details, "Sales Invoice", si.name)

		with self.set_user(accounts_user):
			self.assertEqual(get_subscription_details("Sales Invoice", si.name), [])

	def test_get_payment_url_falls_back_to_the_session_users_email(self):
		from frappe.core.doctype.user.test_user import test_user

		so = make_sales_order(currency="INR")
		pr = make_payment_request(
			dt="Sales Order",
			dn=so.name,
			recipient_id="test@example.com",
			payment_gateway_account="_Test Gateway - INR - _TC",
			mute_email=True,
			submit_doc=False,
			return_doc=True,
		)
		pr.email_to = None

		with (
			test_user(roles=["Accounts User"], generated_id=True) as user,
			patch(
				"erpnext.accounts.doctype.payment_request.payment_request._get_payment_gateway_controller"
			) as get_controller,
			self.set_user(user.name),
		):
			pr.get_payment_url()

			payer_email = get_controller.return_value.get_payment_url.call_args.kwargs["payer_email"]
			self.assertEqual(payer_email, user.email)


@patch(
	"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.send_email",
	new=SEND_EMAIL_MOCK,
)
class TestPaymentRequestBankRoute(ERPNextTestSuite):
	def setUp(self):
		SEND_EMAIL_MOCK.reset_mock()
		self.send_email = SEND_EMAIL_MOCK

	def test_bank_route_email_problem_only_warns(self):
		so = make_sales_order(currency="INR")

		# an email problem leaves the request submitted and unsent, and resending says why
		with patch(FIND_OUTGOING_EMAIL_ACCOUNT, return_value=None):
			pr = make_bank_route_request(so)
			pr.submit()
			self.assertEqual(pr.status, "Requested")
			self.send_email.assert_not_called()
			self.assertRaisesRegex(
				frappe.ValidationError, "No outgoing Email Account", pr.resend_payment_email
			)

		with patch(FIND_OUTGOING_EMAIL_ACCOUNT, return_value=MagicMock()):
			pr.resend_payment_email()
			self.send_email.assert_called_once()
			pr.cancel()
			self.send_email.reset_mock()

			# missing bank or email details are just another email problem
			for details in (
				{"bank_account": get_company_bank_account(bank_account_no="")},
				{"email_to": ""},
				{"email_to": "customer@example.com, not-an-email"},
			):
				pr = make_bank_route_request(so, **details)
				pr.submit()
				self.assertEqual(pr.status, "Requested")
				self.send_email.assert_not_called()
				pr.cancel()

			# completing the Bank Account after submit is enough to send it
			bank_account = get_company_bank_account(bank_account_no="")
			pr = make_bank_route_request(so, bank_account=bank_account)
			pr.submit()
			frappe.db.set_value("Bank Account", bank_account, "bank_account_no", "000123456789")
			bank = frappe.db.get_value("Bank Account", bank_account, "bank")
			frappe.db.set_value("Bank", bank, "swift_number", "TESTSWIFT")
			pr.resend_payment_email()
			self.send_email.assert_called_once()
			self.assertIn("000123456789", pr.get_message())
			self.assertIn("TESTSWIFT", pr.get_message())

			# nor is a gateway request emailed without its link
			pr.update({"payment_gateway": "_Test Gateway", "payment_url": None})
			self.assertIn("no payment link", pr.get_email_problem())
			pr.reload()
			pr.cancel()

			# nor can a request be submitted without saying where to pay
			pr = make_bank_route_request(so, bank_account="")
			self.assertRaisesRegex(frappe.ValidationError, "Bank Account the customer pays into", pr.submit)

	def test_bank_account_belongs_to_the_side_being_paid(self):
		so = make_sales_order(currency="INR")
		self.assertRaisesRegex(
			frappe.ValidationError,
			"not a bank account of Company",
			make_bank_route_request,
			so,
			bank_account=make_party_bank_account("Customer", so.customer),
		)

		po = create_purchase_order()
		pr = make_payment_request(dt="Purchase Order", dn=po.name, return_doc=1)
		pr.bank_account = get_company_bank_account()
		self.assertRaisesRegex(frappe.ValidationError, "not a bank account of Supplier", pr.save)

		# the supplier's account the request names is the one the Payment Entry pays into
		pr.reload()
		pr.bank_account = make_party_bank_account("Supplier", po.supplier)
		pr.save()
		pr.submit()
		self.assertEqual(pr.create_payment_entry(submit=False).party_bank_account, pr.bank_account)

	def test_patch_shows_how_to_pay_in_old_messages(self):
		from erpnext.patches.v17_0 import show_how_to_pay_in_old_payment_request_messages as patch_module

		pr = make_bank_route_request(make_sales_order(currency="INR"), mute_email=1)
		# as saved by version 15, and by version 16 after sanitising
		for link in (
			'<a href="{{ payment_url }}">Make Payment</a>',
			'<a href="{{ payment_url }}" rel="noopener noreferrer">{{ _("Make Payment") }}</a>',
		):
			pr.db_set("message", f"<p>Hello</p>{link}<p>Thanks</p>")
			patch_module.execute()
			pr.reload()
			self.assertEqual(pr.message, "<p>Hello</p>{{ bank_details }}<p>Thanks</p>")
			self.assertIn("000123456789", pr.get_message())

		# a gateway account's old default never had a link
		pr.db_set("message", patch_module.MESSAGE_WITHOUT_LINK)
		patch_module.execute()
		pr.reload()
		self.assertIn("000123456789", pr.get_message())

	def test_bank_route_defaults(self):
		so = make_sales_order(currency="INR")
		so.contact_email = "customer@example.com"
		bank_account = get_company_bank_account()
		frappe.db.set_value("Bank Account", bank_account, "is_default", 1)
		args = frappe._dict(payment_request_type="Inward")

		self.assertEqual(get_request_bank_account(args, so, "Customer", so.customer, {}), bank_account)
		# a gateway asks for payment through its own link
		self.assertFalse(get_request_bank_account(args, so, "Customer", so.customer, {"parent": "Gateway"}))

		# the bank details show where the message places them, and only on the bank route
		pr = make_bank_route_request(so)
		self.assertIn("000123456789", pr.get_message())
		self.assertIn(f"quote {so.name} as the payment reference", pr.get_message())
		self.assertNotIn("Make Payment", pr.get_message())

		pr.message = "Pay us"
		self.assertEqual(pr.get_message(), "Pay us")

		pr.message = get_default_message()
		pr.payment_gateway = "_Test Gateway"
		self.assertNotIn("000123456789", pr.get_message())

		pr.message = get_default_message("_Test Gateway")
		pr.payment_url = PAYMENT_URL
		self.assertIn(f'href="{PAYMENT_URL}"', pr.get_message())
		pr.reload()

		# the Payment Entry pays into the request's account
		pr.submit()
		pe = pr.create_payment_entry(submit=False)
		self.assertEqual(pe.paid_to, "_Test Bank - _TC")
		self.assertEqual(pe.bank_account, pr.bank_account)
		self.assertEqual(pe.references[0].payment_request, pr.name)

	def test_invoice_payment_settles_its_order_request(self):
		from frappe.desk.search import search_link

		so = make_sales_order(currency="INR")
		pr = make_bank_route_request(so, mute_email=1)
		pr.submit()
		si = make_sales_invoice(so.name).insert().submit()

		# the invoice's request picker offers the order's request
		rows = search_link(
			"Payment Request",
			"",
			query="erpnext.accounts.doctype.payment_request.payment_request.get_open_payment_requests_query",
			filters={"reference_doctype": si.doctype, "reference_name": si.name, "docstatus": 1},
		)
		self.assertEqual([row["value"] for row in rows], [pr.name])
		self.assertIn(so.name, rows[0]["description"])

		# a refund on the invoice's credit note leaves the request open
		credit_note = make_sales_return(si.name)
		credit_note.items[0].qty = -1
		credit_note.insert().submit()
		pe = make_bank_payment_entry(get_payment_entry("Sales Invoice", credit_note.name))
		self.assertFalse(pe.references[0].payment_request)
		pe.submit()
		self.assertEqual(pr.reload().outstanding_amount, pr.grand_total)

		pe = make_bank_payment_entry(get_payment_entry("Sales Invoice", si.name))
		self.assertEqual(pe.references[0].payment_request, pr.name)
		pe.submit()

		pr.reload()
		self.assertEqual((pr.status, pr.outstanding_amount), ("Paid", 0))
		self.assertEqual(so.reload().advance_payment_status, "Fully Paid")

	def test_amount_paid_on_an_invoice_is_not_requested_again(self):
		so = make_sales_order(currency="INR", qty=10, rate=100)
		pr = make_bank_route_request(so, mute_email=1)
		pr.submit()

		si = make_sales_invoice(so.name)
		si.items[0].qty = 4
		si.insert().submit()
		pe = make_bank_payment_entry(get_payment_entry("Sales Invoice", si.name))
		pe.submit()
		self.assertEqual(pr.reload().outstanding_amount, 600)
		self.assertRaisesRegex(frappe.ValidationError, "already created", make_bank_route_request, so)

		# with the payment and its request cancelled, the whole order can be requested again
		pe.cancel()
		pr.reload().cancel()
		self.assertEqual(make_bank_route_request(so).grand_total, 1000)

	def test_advance_moved_to_an_invoice_is_counted_once(self):
		so = make_sales_order(currency="INR", qty=10, rate=100)
		pr = make_bank_route_request(so, mute_email=1, grand_total=400)
		pr.submit()
		pr.create_payment_entry()

		si = make_sales_invoice(so.name)
		si.items[0].qty = 4
		si.allocate_advances_automatically = 1
		si.insert().submit()
		self.assertEqual(si.reload().outstanding_amount, 0)
		self.assertEqual(make_bank_route_request(so).grand_total, 600)

	def test_invoice_payment_leaves_other_order_requests(self):
		so1, so2, so3 = (make_sales_order(currency="INR") for _ in range(3))
		pr = make_bank_route_request(so1, mute_email=1)
		pr.submit()
		make_bank_route_request(so2, mute_email=1).submit()

		# an invoice from several orders can't tell which request it pays
		si = make_sales_invoice(so2.name, target_doc=make_sales_invoice(so1.name)).insert().submit()
		pe = make_bank_payment_entry(get_payment_entry("Sales Invoice", si.name))
		self.assertFalse([row.payment_request for row in pe.references if row.payment_request])

		# a request of an order the invoice wasn't billed from is refused
		si = make_sales_invoice(so3.name).insert().submit()
		pe = make_bank_payment_entry(get_payment_entry("Sales Invoice", si.name))
		pe.references[0].payment_request = pr.name
		self.assertRaisesRegex(frappe.ValidationError, "is not made against", pe.insert)

	def test_reconciled_payment_settles_invoice_request(self):
		si = create_sales_invoice()
		pr = make_bank_route_request(si, mute_email=1)
		pr.submit()
		pe = make_unallocated_payment(si.customer, si.grand_total)

		reconcile_payments(si.customer)

		pr.reload()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(
			frappe.db.get_value("Payment Entry Reference", {"parent": pe.name}, "payment_request"), pr.name
		)

		# an advance paid before the order's request isn't counted on it
		so = make_sales_order(currency="INR", qty=10, rate=100)
		advance = make_bank_payment_entry(get_payment_entry("Sales Order", so.name, party_amount=400))
		advance.submit()
		pr = make_bank_route_request(so, mute_email=1)
		pr.submit()
		self.assertEqual(pr.grand_total, 600)

		make_sales_invoice(so.name).insert().submit()
		reconcile_payments(so.customer)

		pr.reload()
		self.assertEqual((pr.status, pr.outstanding_amount), ("Requested", 600))


FIND_OUTGOING_EMAIL_ACCOUNT = (
	"erpnext.accounts.doctype.payment_request.payment_request.EmailAccount.find_outgoing"
)


def make_phone_request(ref_doc):
	return make_payment_request(
		dt=ref_doc.doctype,
		dn=ref_doc.name,
		payment_gateway="_Test Gateway Phone",
		payment_account="_Test Bank USD - _TC",
		phone_number="0712345678",
		submit_doc=1,
		return_doc=1,
	)


def make_phone_prompt(payment_request, amount):
	prompt = frappe.new_doc("Integration Request")
	prompt.update(
		{
			"status": "Queued",
			"reference_doctype": payment_request.doctype,
			"reference_docname": payment_request.name,
			"data": json.dumps({"request_amount": amount}),
		}
	)
	return prompt.insert(ignore_permissions=True)


def make_bank_route_request(ref_doc, bank_account=None, **fields):
	pr = make_payment_request(dt=ref_doc.doctype, dn=ref_doc.name, return_doc=1)
	# CI installs payments, whose default gateway would take the request off the bank route
	for field in ("payment_gateway", "payment_account", "payment_channel"):
		pr.set(field, None)

	pr.bank_account = get_company_bank_account() if bank_account is None else bank_account
	pr.email_to = "customer@example.com"
	pr.message = get_default_message()
	pr.update(fields)
	# bank details are fetched on save, as on the form
	return pr.save()


def get_company_bank_account(bank_account_no="000123456789"):
	name = frappe.db.get_value("Bank Account", {"account": "_Test Bank - _TC"})
	if not name:
		bank_account = frappe.new_doc("Bank Account")
		bank_account.update(
			{"account_name": "_Test Bank Route", "bank": make_test_bank(), "account": "_Test Bank - _TC"}
		)
		name = bank_account.insert().name

	frappe.db.set_value(
		"Bank Account",
		name,
		{
			"is_company_account": 1,
			"company": "_Test Company",
			"disabled": 0,
			"bank_account_no": bank_account_no,
		},
	)
	return name


def make_party_bank_account(party_type, party):
	bank_account = frappe.new_doc("Bank Account")
	bank_account.update(
		{
			"account_name": f"_Test {party_type} Bank",
			"bank": make_test_bank(),
			"party_type": party_type,
			"party": party,
		}
	)
	return bank_account.insert().name


def make_test_bank():
	if not frappe.db.exists("Bank", "_Test Bank Route"):
		bank = frappe.new_doc("Bank")
		bank.bank_name = "_Test Bank Route"
		bank.insert()
	return "_Test Bank Route"


def make_bank_payment_entry(pe):
	pe.reference_no = "BANK-REF"
	pe.reference_date = nowdate()
	return pe


def make_unallocated_payment(customer, amount):
	pe = frappe.new_doc("Payment Entry")
	pe.update(
		{
			"payment_type": "Receive",
			"company": "_Test Company",
			"party_type": "Customer",
			"party": customer,
			"paid_from": "Debtors - _TC",
			"paid_to": "_Test Bank - _TC",
			"paid_amount": amount,
			"received_amount": amount,
		}
	)
	return make_bank_payment_entry(pe).insert().submit()


def reconcile_payments(customer):
	tool = frappe.new_doc("Payment Reconciliation")
	tool.update(
		{
			"company": "_Test Company",
			"party_type": "Customer",
			"party": customer,
			"receivable_payable_account": "Debtors - _TC",
		}
	)
	tool.get_unreconciled_entries()
	invoices = [row.as_dict() for row in tool.invoices]
	payments = [row.as_dict() for row in tool.payments]
	tool.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
	tool.reconcile()
