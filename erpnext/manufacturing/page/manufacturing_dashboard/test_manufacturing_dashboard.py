import frappe
from frappe.utils import flt, nowdate

from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation
from erpnext.manufacturing.page.manufacturing_dashboard.manufacturing_dashboard import (
	get_overdue_work_orders,
	get_production,
	get_workstation_capacity,
)
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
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

	def test_production_adds_finished_good_qty_and_value(self):
		raw_material = make_item(properties={"is_stock_item": 1}).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		before = get_today_production()

		frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Manufacture",
				"company": "_Test Company",
				"items": [
					{"item_code": raw_material, "s_warehouse": "_Test Warehouse - _TC", "qty": 6},
					{
						"item_code": finished_good,
						"t_warehouse": "_Test Warehouse - _TC",
						"qty": 3,
						"is_finished_item": 1,
					},
				],
			}
		).insert().submit()
		after = get_today_production()

		self.assertEqual(flt(after.qty - before.qty), 3)
		self.assertEqual(flt(after.value - before.value), 600)


def get_today_production():
	rows = get_production("_Test Company", nowdate())
	return frappe._dict(qty=sum(flt(row.qty) for row in rows), value=sum(flt(row.value) for row in rows))
