# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_days, getdate, today

from erpnext.accounts.doctype.loyalty_point_adjustment.test_loyalty_point_adjustment import (
	CUSTOMER,
	PROGRAM,
	get_entries,
	make_adjustment_program,
	make_lot,
	redeem_points,
)
from erpnext.accounts.doctype.pos_invoice.pos_invoice import make_sales_return as make_pos_return
from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import POSInvoiceTestMixin, create_pos_invoice
from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from erpnext.accounts.doctype.sales_invoice.services.loyalty_summary import (
	get_loyalty_print_details,
	get_loyalty_summary,
)
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.tests.utils import ERPNextTestSuite


class TestLoyaltySummary(ERPNextTestSuite):
	def setUp(self):
		make_adjustment_program()
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", PROGRAM)

	def test_draft_sale_shows_points_expiry_tier_and_earning(self):
		make_lot(200, add_days(today(), 10))
		make_lot(1050, add_days(today(), 100))
		invoice = create_sales_invoice(customer=CUSTOMER, qty=10, rate=1000, do_not_submit=True)

		summary = get_loyalty_summary(invoice.as_dict())

		self.assertEqual(summary["points"], 1250)
		self.assertEqual(summary["value"], 1250)
		self.assertEqual(summary["expiring_points"], 200)
		self.assertEqual(summary["expiry_date"], getdate(add_days(today(), 10)))
		self.assertEqual(summary["tier"], "Bronze")
		self.assertEqual(summary["max_points"], 1250)
		self.assertEqual(summary["points_to_earn"], 100)

		invoice.submit()
		self.assertEqual(get_entries(invoice)[0].loyalty_points, 100)

	def test_redeem_max_is_the_smaller_of_the_balance_and_the_bill(self):
		make_lot(1250, add_days(today(), 100))
		invoice = create_sales_invoice(customer=CUSTOMER, qty=1, rate=300, do_not_save=True)
		invoice.set_missing_values()
		invoice.calculate_taxes_and_totals()

		summary = get_loyalty_summary(invoice.as_dict())

		self.assertEqual(summary["max_points"], 300)
		invoice.redeem_loyalty_points = 1
		invoice.loyalty_points = summary["max_points"]
		invoice.insert().submit()

	def test_backdated_sale_offers_only_the_points_open_on_its_date(self):
		make_lot(10, add_days(today(), 100), posting_date=add_days(today(), -30))
		redeem_points(10, posting_date=add_days(today(), -20), set_posting_time=1)
		make_lot(20, add_days(today(), 100))
		invoice = create_sales_invoice(
			customer=CUSTOMER,
			qty=1,
			rate=1000,
			posting_date=add_days(today(), -25),
			set_posting_time=1,
			do_not_save=True,
		)
		invoice.set_missing_values()
		invoice.calculate_taxes_and_totals()

		summary = get_loyalty_summary(invoice.as_dict())

		self.assertEqual((summary["points"], summary["max_points"]), (0, 0))

	def test_redeemed_amount_does_not_earn(self):
		make_lot(500, add_days(today(), 100))
		invoice = create_sales_invoice(customer=CUSTOMER, qty=1, rate=1000, do_not_save=True)
		invoice.redeem_loyalty_points = 1
		invoice.loyalty_points = 500
		invoice.insert()

		self.assertEqual(get_loyalty_summary(invoice.as_dict())["points_to_earn"], 5)

	def test_return_shows_the_same_points_before_and_after_submit(self):
		make_lot(50, add_days(today(), 100))
		invoice = create_sales_invoice(customer=CUSTOMER, qty=10, rate=1000, do_not_save=True)
		invoice.redeem_loyalty_points = 1
		invoice.loyalty_points = 50
		invoice.insert().submit()
		expected = {"taken_back": 10, "restored": 5, "refund": 995}

		credit_note = make_sales_return(invoice.name)
		credit_note.items[0].qty = -1
		credit_note.set_missing_values()
		credit_note.calculate_taxes_and_totals()
		self.assertEqual(get_loyalty_summary(credit_note.as_dict()), expected)

		credit_note.insert().submit()
		self.assertEqual(get_loyalty_summary(credit_note.as_dict()), expected)

		credit_note.cancel()
		self.assertEqual(get_loyalty_summary(credit_note.as_dict()), {})

	def test_return_of_an_invoice_without_points_on_it_refunds_only_the_money(self):
		make_lot(50, add_days(today(), 100))
		invoice = create_sales_invoice(customer=CUSTOMER, qty=10, rate=1000, do_not_save=True)
		invoice.redeem_loyalty_points = 1
		invoice.loyalty_points = 50
		invoice.insert().submit()
		frappe.db.set_value("Sales Invoice", invoice.name, "loyalty_points", 0)
		credit_note = make_sales_return(invoice.name)

		summary = get_loyalty_summary(credit_note.as_dict())

		self.assertEqual((summary["restored"], summary["refund"]), (50, 9950))

	def test_print_shows_the_points_of_the_sale(self):
		make_lot(50, add_days(today(), 100))
		invoice = create_sales_invoice(customer=CUSTOMER, qty=1, rate=1000, do_not_save=True)
		invoice.redeem_loyalty_points = 1
		invoice.loyalty_points = 50
		invoice.insert().submit()

		details = get_loyalty_print_details(invoice)

		self.assertEqual([value for label, value in details["lines"]], [9, 50, 9])
		self.assertEqual(details["expiry_date"], getdate(add_days(today(), 365)))
		for print_format in ("Sales Invoice Classic", "Sales Invoice Modern", "Sales Invoice Return"):
			html = frappe.get_print(invoice.doctype, invoice.name, print_format=print_format)
			self.assertIn("Points Redeemed", html, print_format)

	def test_print_of_a_sale_without_points_has_no_loyalty_block(self):
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", None)
		invoice = create_sales_invoice(customer="_Test Customer", qty=1, rate=1000)

		self.assertIsNone(get_loyalty_print_details(invoice))
		html = frappe.get_print(invoice.doctype, invoice.name, print_format="Sales Invoice Classic")
		self.assertNotIn("Points Balance", html)

	def test_submitted_sale_shows_nothing(self):
		invoice = create_sales_invoice(customer=CUSTOMER, qty=1, rate=1000)

		self.assertEqual(get_loyalty_summary(invoice.as_dict()), {})


class TestPOSLoyaltySummary(POSInvoiceTestMixin):
	def setUp(self):
		super().setUp()
		create_opening_entry(self.pos_profile, self.test_user.name)
		make_adjustment_program()
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", PROGRAM)

	def test_pos_return_shows_the_points_it_takes_back(self):
		invoice = make_pos_sale(qty=10, rate=100)
		pos_return = make_pos_return(invoice.name)
		pos_return.items[0].qty = -1
		pos_return.set_missing_values()
		pos_return.calculate_taxes_and_totals()

		self.assertEqual(
			get_loyalty_summary(pos_return.as_dict()), {"taken_back": 1, "restored": 0, "refund": 100}
		)

	def test_pos_print_formats_print_the_points(self):
		make_lot(50, add_days(today(), 100))
		invoice = make_pos_sale(rate=1000)

		for print_format in (
			"POS Invoice",
			"Return POS Invoice",
			"POS Invoice Classic",
			"POS Invoice Bordered",
			"POS Invoice Modern",
			"POS Invoice Modern with Images",
		):
			html = frappe.get_print(invoice.doctype, invoice.name, print_format=print_format)
			self.assertIn("Points Earned", html, print_format)


def make_pos_sale(qty=1, rate=1000):
	invoice = create_pos_invoice(customer=CUSTOMER, qty=qty, rate=rate, do_not_save=True)
	invoice.append("payments", {"mode_of_payment": "Cash", "amount": qty * rate})
	return invoice.insert().submit()
