# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_days, getdate, today

from erpnext.accounts.doctype.loyalty_point_adjustment.test_loyalty_point_adjustment import (
	CUSTOMER,
	PROGRAM,
	make_adjustment_program,
	make_lot,
	redeem_points,
)
from erpnext.accounts.report.expiring_points.expiring_points import execute
from erpnext.tests.utils import ERPNextTestSuite


class TestExpiringPoints(ERPNextTestSuite):
	def setUp(self):
		make_adjustment_program()
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", PROGRAM)

	def test_lots_show_the_points_left_in_the_date_range(self):
		make_lot(20, add_days(today(), 5))
		make_lot(50, add_days(today(), 10))
		make_lot(70, add_days(today(), 60))
		# uses up the first lot and 10 points of the second one
		redeem_points(30)

		rows = execute(
			{
				"company": "_Test Company",
				"loyalty_program": PROGRAM,
				"from_date": today(),
				"to_date": add_days(today(), 30),
			}
		)[1]

		self.assertEqual(
			[(d.expiry_date, d.points_left, d.value) for d in rows],
			[(getdate(add_days(today(), 10)), 40, 40)],
		)
