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
)
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from erpnext.accounts.doctype.sales_invoice.services.loyalty_summary import get_loyalty_summary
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

	def test_submitted_sale_shows_nothing(self):
		invoice = create_sales_invoice(customer=CUSTOMER, qty=1, rate=1000)

		self.assertEqual(get_loyalty_summary(invoice.as_dict()), {})
