# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_days, getdate, today

from erpnext.accounts.doctype.loyalty_point_adjustment.test_loyalty_point_adjustment import make_lot
from erpnext.accounts.doctype.loyalty_program.customer_overview import get_customer_loyalty
from erpnext.accounts.doctype.loyalty_program.test_loyalty_program import make_loyalty_program
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.tests.utils import ERPNextTestSuite

CUSTOMER = "Test Loyalty Customer"


class TestCustomerLoyaltyOverview(ERPNextTestSuite):
	def test_shows_balance_tier_progress_and_expiry_schedule(self):
		program = make_loyalty_program(
			loyalty_program_name="_Test Overview Loyalty",
			loyalty_program_type="Multiple Tier Program",
			expiry_duration=365,
			collection_rules=[
				{"tier_name": "Silver", "collection_factor": 100, "min_spent": 0},
				{"tier_name": "Gold", "collection_factor": 100, "min_spent": 15000},
			],
		).insert()
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", program.name)
		create_sales_invoice(customer=CUSTOMER, qty=10, rate=1000)
		make_lot(200, add_days(today(), 10), loyalty_program=program.name)

		overview = next(d for d in get_customer_loyalty(CUSTOMER) if d["loyalty_program"] == program.name)

		self.assertEqual(overview["points"], 300)
		self.assertEqual(overview["value"], 300)
		self.assertEqual(overview["tier"], "Silver")
		self.assertEqual((overview["next_tier"], overview["amount_to_next_tier"]), ("Gold", 5000))
		self.assertEqual(
			overview["expiry_schedule"],
			[
				{"expiry_date": getdate(add_days(today(), 10)), "points": 200},
				{"expiry_date": getdate(add_days(today(), 365)), "points": 100},
			],
		)
