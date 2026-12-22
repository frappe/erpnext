# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_days, today

from erpnext.accounts.doctype.loyalty_point_adjustment.test_loyalty_point_adjustment import (
	CUSTOMER,
	PROGRAM,
	get_balance,
	make_adjustment,
	make_adjustment_program,
	make_lot,
	redeem_points,
)
from erpnext.accounts.report.loyalty_points_statement.loyalty_points_statement import execute
from erpnext.tests.utils import ERPNextTestSuite


class TestLoyaltyPointsStatement(ERPNextTestSuite):
	def setUp(self):
		make_adjustment_program()
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", PROGRAM)

	def test_rows_are_listed_in_date_order_with_a_running_balance(self):
		make_lot(50, add_days(today(), 100), posting_date=add_days(today(), -2))
		redeem_points(20)
		cancelled = make_adjustment(points=[{"loyalty_points": 7, "reason": "Mistake"}])
		cancelled.cancel()

		rows = execute({"company": "_Test Company", "customer": CUSTOMER, "loyalty_program": PROGRAM})[1]

		self.assertEqual(
			[(d.entry_type, d.loyalty_points, d.balance) for d in rows],
			[("Adjustment", 50, 50), ("Earn", 9, 59), ("Redeem", -20, 39)],
		)
		self.assertEqual(rows[-1].balance, get_balance())

	def test_period_starts_with_the_balance_before_it_and_counts_expired_points(self):
		make_lot(50, add_days(today(), -2), posting_date=add_days(today(), -30))
		make_lot(20, add_days(today(), 100), posting_date=add_days(today(), -20))

		# the daily job has not written the Expiry row yet
		rows = execute(
			{
				"company": "_Test Company",
				"customer": CUSTOMER,
				"loyalty_program": PROGRAM,
				"from_date": add_days(today(), -10),
				"to_date": today(),
			}
		)[1]

		self.assertEqual(
			[(d.entry_type, d.loyalty_points, d.balance) for d in rows],
			[("Opening Balance", None, 70), ("Expiry", -50, 20)],
		)
		self.assertEqual(rows[-1].balance, get_balance())
