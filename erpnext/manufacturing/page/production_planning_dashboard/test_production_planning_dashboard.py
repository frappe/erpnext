import frappe
from frappe.utils import getdate

from erpnext.manufacturing.page.production_planning_dashboard.production_planning_dashboard import (
	get_dashboard,
	split_by_day,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestProductionPlanningDashboard(ERPNextTestSuite):
	def test_operation_over_midnight_splits_hours_by_overlap(self):
		days = [getdate("2026-01-05"), getdate("2026-01-06"), getdate("2026-01-07")]
		operation = frappe._dict(
			planned_start_time="2026-01-05 20:00:00",
			planned_end_time="2026-01-06 08:00:00",
			time_in_mins=360,
		)

		self.assertEqual(split_by_day(operation, days), [(days[0], 2), (days[1], 4)])

	def test_operation_outside_horizon_adds_no_hours(self):
		operation = frappe._dict(
			planned_start_time="2026-01-09 10:00:00",
			planned_end_time="2026-01-09 10:00:00",
			time_in_mins=60,
		)

		self.assertEqual(split_by_day(operation, [getdate("2026-01-05")]), [])

	def test_rejects_unknown_horizon(self):
		self.assertRaises(frappe.ValidationError, get_dashboard, "_Test Company", 10)
