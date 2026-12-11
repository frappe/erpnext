import frappe

from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation
from erpnext.manufacturing.page.manufacturing_dashboard.manufacturing_dashboard import (
	get_overdue_work_orders,
	get_workstation_capacity,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestManufacturingDashboard(ERPNextTestSuite):
	def test_work_order_past_planned_end_is_overdue(self):
		work_order = make_wo_order_test_record(qty=4)
		work_order.db_set("planned_end_date", "2000-01-01 10:00:00")

		overdue = get_overdue_work_orders("_Test Company")

		self.assertEqual(overdue["rows"][0].name, work_order.name)
		self.assertGreaterEqual(overdue["count"], 1)

	def test_workstation_capacity_adds_enabled_working_hours(self):
		workstation = make_workstation(workstation_name="_Test Dashboard Workstation")
		for start, end, enabled in (
			("08:00:00", "12:00:00", 1),
			("13:00:00", "17:00:00", 1),
			("18:00:00", "20:00:00", 0),
		):
			workstation.append("working_hours", {"start_time": start, "end_time": end, "enabled": enabled})
		workstation.save()

		self.assertEqual(get_workstation_capacity()[workstation.name], 8)
