# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe

from erpnext.tests.utils import ERPNextTestSuite


class TestItemLeadTime(ERPNextTestSuite):
	def test_scheduler_capacity_does_not_reapply_daily_yield(self):
		from erpnext.manufacturing.scheduling.plan_adapter import get_daily_capacity

		lead_time = frappe._dict(capacity_per_day=87, daily_yield=90, no_of_shift=1)
		self.assertEqual(get_daily_capacity(lead_time, None), 87)

	def make_lead_time(self, item_code, **kwargs):
		return frappe.get_doc({"doctype": "Item Lead Time", "item_code": item_code, **kwargs}).insert()

	def test_mrp_capacity_follows_renamed_item(self):
		from erpnext.manufacturing.report.material_requirements_planning_report.material_requirements_planning_report import (
			get_item_lead_times,
		)
		from erpnext.stock.doctype.item.test_item import make_item

		item_code = make_item(properties={"is_stock_item": 1}).name
		self.make_lead_time(item_code, capacity_per_day=40)
		new_item_code = frappe.rename_doc("Item", item_code, f"{item_code}-RENAMED")

		self.assertEqual(get_item_lead_times([new_item_code])[new_item_code].capacity_per_day, 40)

	def test_lead_time_is_renamed_with_its_item(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item_code = make_item(properties={"is_stock_item": 1}).name
		self.make_lead_time(item_code)
		new_item_code = frappe.rename_doc("Item", item_code, f"{item_code}-RENAMED")

		self.assertEqual(frappe.db.get_value("Item Lead Time", {"item_code": new_item_code}), new_item_code)
		make_item(item_code, {"is_stock_item": 1})
		self.assertEqual(self.make_lead_time(item_code).name, item_code)

	def test_capacity_is_computed_and_negative_times_refused(self):
		from erpnext.stock.doctype.item.test_item import make_item

		lead_time = self.make_lead_time(
			make_item(properties={"is_stock_item": 1}).name,
			shift_time_in_hours=8,
			no_of_workstations=1,
			no_of_shift=1,
			manufacturing_time_in_mins=5,
			daily_yield=90,
		)
		self.assertEqual(
			(lead_time.total_workstation_time, lead_time.no_of_units_produced, lead_time.capacity_per_day),
			(8, 96, 87),
		)

		lead_time.purchase_time = -5
		self.assertRaises(frappe.NonNegativeError, lead_time.save)

	def test_capacity_uses_unrounded_units_and_clears_with_inputs(self):
		from erpnext.stock.doctype.item.test_item import make_item

		lead_time = self.make_lead_time(
			make_item(properties={"is_stock_item": 1}).name,
			shift_time_in_hours=8,
			no_of_workstations=1,
			no_of_shift=1,
			manufacturing_time_in_mins=11,
			daily_yield=90,
		)
		self.assertEqual((lead_time.no_of_units_produced, lead_time.capacity_per_day), (43, 40))

		lead_time.no_of_workstations = 0
		lead_time.save()
		self.assertEqual(
			(lead_time.total_workstation_time, lead_time.no_of_units_produced, lead_time.capacity_per_day),
			(0, 0, 0),
		)

	def test_merging_items_with_lead_times_is_refused_cleanly(self):
		from erpnext.stock.doctype.item.test_item import make_item

		source, target = (make_item(properties={"is_stock_item": 1}).name for _i in range(2))
		for item_code in (source, target):
			self.make_lead_time(item_code, capacity_per_day=10)

		self.assertRaises(frappe.ValidationError, frappe.rename_doc, "Item", source, target, merge=True)

	def test_manufacturing_roles_can_access_lead_times(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		manager = create_user("test_lead_time_manager@example.com", "Manufacturing Manager")
		user = create_user("test_lead_time_user@example.com", "Manufacturing User")

		self.assertTrue(frappe.has_permission("Item Lead Time", "write", user=manager.name))
		self.assertTrue(frappe.has_permission("Item Lead Time", "read", user=user.name))
		self.assertFalse(frappe.has_permission("Item Lead Time", "write", user=user.name))

	def test_purchase_lead_days_follow_the_supplier(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.item_lead_time.item_lead_time import get_purchase_lead_days

		item_code = make_item(properties={"is_stock_item": 1}).name
		item_without_lead_time = make_item(properties={"is_stock_item": 1}).name
		self.make_lead_time(
			item_code,
			purchase_time=3,
			buffer_time=1,
			supplier_lead_times=[{"supplier": "_Test Supplier", "purchase_time": 10, "buffer_time": 1}],
		)

		self.assertEqual(
			get_purchase_lead_days(
				[
					(item_code, None),
					(item_code, "_Test Supplier"),
					(item_code, "_Test Supplier 1"),
					(item_without_lead_time, None),
				]
			),
			{
				(item_code, None): 4,
				(item_code, "_Test Supplier"): 11,
				(item_code, "_Test Supplier 1"): 4,
				(item_without_lead_time, None): 0,
			},
		)

	def test_purchase_order_row_is_required_by_the_supplier_lead_time(self):
		from frappe.utils import add_days, getdate, nowdate

		from erpnext.buying.doctype.purchase_order.test_purchase_order import (
			get_purchase_order_item_details,
		)
		from erpnext.stock.doctype.item.test_item import make_item

		item_code = make_item(properties={"is_stock_item": 1, "is_purchase_item": 1}).name
		self.make_lead_time(
			item_code,
			purchase_time=3,
			supplier_lead_times=[{"supplier": "_Test Supplier", "purchase_time": 10, "buffer_time": 1}],
		)

		details = get_purchase_order_item_details(item_code)
		self.assertEqual(getdate(details.schedule_date), getdate(add_days(nowdate(), 11)))
