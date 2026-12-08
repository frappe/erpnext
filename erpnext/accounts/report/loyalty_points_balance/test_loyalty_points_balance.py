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
from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import make_expiry_entries
from erpnext.accounts.report.loyalty_points_balance.loyalty_points_balance import execute
from erpnext.tests.utils import ERPNextTestSuite


class TestLoyaltyPointsBalance(ERPNextTestSuite):
	def setUp(self):
		make_adjustment_program()
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", PROGRAM)

	def test_available_points_equal_the_balance_on_the_date(self):
		make_lot(40, add_days(today(), -20), posting_date=add_days(today(), -60))
		make_lot(100, add_days(today(), 100), posting_date=add_days(today(), -50))
		make_adjustment(
			posting_date=add_days(today(), -40), points=[{"loyalty_points": -5, "reason": "Mistake"}]
		)
		redeem_points(10)

		for date in (add_days(today(), -30), today()):
			self.assertEqual(self.get_row(date).available, get_balance(date))

		make_expiry_entries()
		row = self.get_row(today())
		self.assertEqual(
			(row.earned, row.redeemed, row.adjusted, row.expired, row.available), (9, -10, 135, -35, 99)
		)
		self.assertEqual(row.tier, "Bronze")

	def get_row(self, date):
		rows = execute({"company": "_Test Company", "loyalty_program": PROGRAM, "date": date})[1]
		self.assertEqual(len(rows), 1)
		return rows[0]
