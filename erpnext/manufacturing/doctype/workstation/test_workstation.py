# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors and Contributors
# See license.txt
import frappe
from frappe.test_runner import make_test_records
from frappe.tests.utils import FrappeTestCase, change_settings
from frappe.utils import get_datetime

from erpnext.manufacturing.doctype.job_card.job_card import make_stock_entry
from erpnext.manufacturing.doctype.operation.test_operation import make_operation
from erpnext.manufacturing.doctype.routing.test_routing import create_routing, setup_bom
from erpnext.manufacturing.doctype.workstation.workstation import (
	NotInWorkingHoursError,
	OverlapError,
	WorkstationHolidayError,
	check_if_within_operating_hours,
	get_raw_materials,
)

test_dependencies = ["Warehouse", "Item"]
test_records = frappe.get_test_records("Workstation")
make_test_records("Workstation")


class TestWorkstation(FrappeTestCase):
	def make_workstation(self, name, *timings):
		doc = frappe.new_doc("Workstation", workstation_name=name)
		for start_time, end_time in timings:
			doc.append("working_hours", {"start_time": start_time, "end_time": end_time})
		return doc

	def test_back_to_back_working_hours_do_not_overlap(self):
		doc = self.make_workstation(
			"_Test Back To Back Shifts", ("08:00:00", "16:00:00"), ("16:00:00", "23:59:59")
		)
		doc.insert()

		# also holds when the touching row is added to an already saved workstation
		doc.append("working_hours", {"start_time": "05:00:00", "end_time": "08:00:00"})
		doc.save()
		self.assertEqual(len(doc.working_hours), 3)

	def test_overlapping_working_hours_raise_error(self):
		for timing in (
			("15:00:00", "20:00:00"),  # partial overlap at the end
			("06:00:00", "09:00:00"),  # partial overlap at the start
			("10:00:00", "12:00:00"),  # enclosed
			("07:00:00", "17:00:00"),  # enclosing
			("08:00:00", "16:00:00"),  # identical
		):
			with self.subTest(timing=timing):
				doc = self.make_workstation("_Test Overlapping Shifts", ("08:00:00", "16:00:00"))
				doc.insert()
				doc.append("working_hours", {"start_time": timing[0], "end_time": timing[1]})
				self.assertRaises(OverlapError, doc.save)
				doc.delete()

	def test_get_raw_materials_without_items(self):
		job_card = frappe.get_doc(
			{
				"doctype": "Job Card",
				"company": "_Test Company",
				"wip_warehouse": "_Test Warehouse 1 - _TC",
			}
		).insert(ignore_mandatory=True)

		self.assertEqual(get_raw_materials([job_card.name]), {})
		with self.assertRaisesRegex(frappe.ValidationError, "This Job Card has no raw materials to transfer"):
			make_stock_entry(job_card.name)

		job_card.reload()
		self.assertFalse(job_card.items)
		self.assertFalse(frappe.db.exists("Stock Entry", {"job_card": job_card.name}))

	def test_get_raw_materials_with_items(self):
		job_card = frappe.get_doc(
			{
				"doctype": "Job Card",
				"company": "_Test Company",
				"wip_warehouse": "_Test Warehouse 1 - _TC",
				"items": [
					{
						"item_code": "_Test Item",
						"source_warehouse": "_Test Warehouse - _TC",
						"required_qty": 5,
						"transferred_qty": 2,
					}
				],
			}
		).insert(ignore_mandatory=True)

		materials = get_raw_materials([job_card.name])

		self.assertEqual(list(materials), [job_card.name])
		self.assertEqual(len(materials[job_card.name]), 1)
		material = materials[job_card.name][0]
		self.assertEqual(material.item_code, "_Test Item")
		self.assertEqual(material.required_qty, 5)
		self.assertEqual(material.transferred_qty, 2)
		self.assertEqual(material.source_warehouse, "_Test Warehouse - _TC")

	def test_new_workstation_gets_default_holiday_list(self):
		frappe.defaults.set_user_default("company", "_Test Company")
		workstation = make_workstation(workstation_name="_Test Workstation Default Holidays")

		self.assertEqual(workstation.holiday_list, "_Test Holiday List")

		cleared = frappe.get_doc(
			{
				"doctype": "Workstation",
				"workstation_name": "_Test Workstation No Holidays",
				"holiday_list": "",
			}
		).insert()
		self.assertFalse(cleared.holiday_list)

	def test_validate_timings(self):
		check_if_within_operating_hours(
			"_Test Workstation 1", "Operation 1", "2013-02-02 11:00:00", "2013-02-02 19:00:00"
		)
		check_if_within_operating_hours(
			"_Test Workstation 1", "Operation 1", "2013-02-02 10:00:00", "2013-02-02 20:00:00"
		)
		self.assertRaises(
			NotInWorkingHoursError,
			check_if_within_operating_hours,
			"_Test Workstation 1",
			"Operation 1",
			"2013-02-02 05:00:00",
			"2013-02-02 20:00:00",
		)
		self.assertRaises(
			NotInWorkingHoursError,
			check_if_within_operating_hours,
			"_Test Workstation 1",
			"Operation 1",
			"2013-02-02 05:00:00",
			"2013-02-02 20:00:00",
		)
		self.assertRaises(
			WorkstationHolidayError,
			check_if_within_operating_hours,
			"_Test Workstation 1",
			"Operation 1",
			"2013-02-01 10:00:00",
			"2013-02-02 20:00:00",
		)

	def test_update_bom_operation_rate(self):
		operations = [
			{
				"operation": "Test Operation A",
				"workstation": "_Test Workstation A",
				"hour_rate_rent": 300,
				"time_in_mins": 60,
			},
			{
				"operation": "Test Operation B",
				"workstation": "_Test Workstation B",
				"hour_rate_rent": 1000,
				"time_in_mins": 60,
			},
		]

		for row in operations:
			make_workstation(row)
			make_operation(row)

		test_routing_operations = [
			{"operation": "Test Operation A", "workstation": "_Test Workstation A", "time_in_mins": 60},
			{"operation": "Test Operation B", "workstation": "_Test Workstation A", "time_in_mins": 30},
		]
		routing_doc = create_routing(routing_name="Routing Test", operations=test_routing_operations)
		bom_doc = setup_bom(item_code="_Testing Item", routing=routing_doc.name, currency="INR")
		w1 = frappe.get_doc("Workstation", "_Test Workstation A")
		# resets values
		w1.hour_rate_rent = 300
		w1.hour_rate_labour = 0
		w1.save()
		bom_doc.update_cost()
		bom_doc.reload()
		self.assertEqual(w1.hour_rate, 300)
		self.assertEqual(bom_doc.operations[0].hour_rate, 300)
		w1.hour_rate_rent = 250
		w1.save()
		# updating after setting new rates in workstations
		bom_doc.update_cost()
		bom_doc.reload()
		self.assertEqual(w1.hour_rate, 250)
		self.assertEqual(bom_doc.operations[0].hour_rate, 250)
		self.assertEqual(bom_doc.operations[1].hour_rate, 250)

		# hour_rate propagation must also refresh operating_cost (hour_rate * time_in_mins / 60)
		# on the Routing's BOM Operation rows; the 30-min op exercises the arithmetic.
		for operation, expected_operating_cost in (("Test Operation A", 250), ("Test Operation B", 125)):
			hour_rate, operating_cost = frappe.db.get_value(
				"BOM Operation",
				{"parent": routing_doc.name, "parenttype": "Routing", "operation": operation},
				["hour_rate", "operating_cost"],
			)
			self.assertEqual(hour_rate, 250)
			self.assertEqual(operating_cost, expected_operating_cost)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 0, "allow_overtime": 0})
	def test_operation_planned_times_span_all_scheduled_slots(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.item.test_item import make_item

		workstation = make_workstation(workstation_name="_Test WS Multi Day")
		workstation.set("working_hours", [])
		workstation.append("working_hours", {"start_time": "08:00:00", "end_time": "12:00:00"})
		workstation.save()

		operation = make_operation(operation="_Test WS Multi Day Op", workstation=workstation.name).name
		fg_item = make_item("_Test WS Multi Day FG", {"is_stock_item": 1}).name
		rm_item = make_item("_Test WS Multi Day RM", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], with_operations=1, do_not_submit=True)
		bom.append(
			"operations",
			{"operation": operation, "workstation": workstation.name, "time_in_mins": 360, "hour_rate": 100},
		)
		bom.submit()

		work_order = make_wo_order_test_record(
			item=fg_item, bom_no=bom.name, qty=1, planned_start_date="2031-03-03 08:00:00", skip_transfer=1
		)
		self.assertEqual(
			frappe.db.get_value(
				"Work Order Operation",
				{"parent": work_order.name},
				["planned_start_time", "planned_end_time"],
				as_dict=True,
			),
			{
				"planned_start_time": get_datetime("2031-03-03 08:00:00"),
				"planned_end_time": get_datetime("2031-03-04 10:00:00"),
			},
		)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 0, "allow_overtime": 0})
	def test_job_card_starts_in_the_next_shift_of_the_same_day(self):
		shifts = [("13:00:00", "17:00:00"), ("08:00:00", "12:00:00")]
		self.assertEqual(
			schedule_one_operation("_Test WS Shift Early", shifts, 60, "2031-03-03 06:00:00"),
			[("2031-03-03 08:00:00", "2031-03-03 09:00:00")],
		)
		self.assertEqual(
			schedule_one_operation("_Test WS Shift Break", shifts, 60, "2031-03-03 12:30:00"),
			[("2031-03-03 13:00:00", "2031-03-03 14:00:00")],
		)
		self.assertEqual(
			schedule_one_operation("_Test WS Shift Order", shifts, 360, "2031-03-03 08:00:00"),
			[("2031-03-03 08:00:00", "2031-03-03 12:00:00"), ("2031-03-03 13:00:00", "2031-03-03 15:00:00")],
		)

	@change_settings(
		"Manufacturing Settings",
		{"disable_capacity_planning": 0, "allow_overtime": 0, "mins_between_operations": 10},
	)
	def test_start_moved_into_a_shift_is_checked_for_overlap(self):
		shifts = [("08:00:00", "17:00:00")]
		self.assertEqual(
			schedule_one_operation("_Test WS Shift Overlap", shifts, 60, "2031-03-05 08:00:00"),
			[("2031-03-05 08:00:00", "2031-03-05 09:00:00")],
		)
		self.assertEqual(
			schedule_one_operation("_Test WS Shift Overlap", shifts, 60, "2031-03-05 06:00:00"),
			[("2031-03-05 09:10:00", "2031-03-05 10:10:00")],
		)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 0, "allow_overtime": 0})
	def test_disabled_working_hours_are_not_used(self):
		shifts = [("08:00:00", "12:00:00"), ("13:00:00", "17:00:00", 0)]
		self.assertEqual(
			schedule_one_operation("_Test WS Disabled Shift", shifts, 360, "2031-03-03 08:00:00"),
			[("2031-03-03 08:00:00", "2031-03-03 12:00:00"), ("2031-03-04 08:00:00", "2031-03-04 10:00:00")],
		)
		self.assertEqual(
			frappe.db.get_value("Workstation", "_Test WS Disabled Shift", "total_working_hours"), 4
		)

	@change_settings(
		"Manufacturing Settings",
		{"disable_capacity_planning": 0, "allow_overtime": 0, "allow_production_on_holidays": 0},
	)
	def test_holidays_are_skipped_without_working_hours_and_with_overtime(self):
		holiday_list = make_test_holiday_list("_Test WS Holiday List", ["2031-03-03"])
		self.assertEqual(
			schedule_one_operation("_Test WS Holiday No Shift", [], 60, "2031-03-03 08:00:00", holiday_list),
			[("2031-03-04 08:00:00", "2031-03-04 09:00:00")],
		)

		frappe.db.set_single_value("Manufacturing Settings", "allow_overtime", 1)
		self.assertEqual(
			schedule_one_operation(
				"_Test WS Holiday Overtime",
				[("08:00:00", "17:00:00")],
				60,
				"2031-03-03 08:00:00",
				holiday_list,
			),
			[("2031-03-04 08:00:00", "2031-03-04 09:00:00")],
		)

	def test_complete_job_books_the_qty_once_on_an_open_card(self):
		from erpnext.setup.doctype.employee.test_employee import make_employee

		job_card = make_scheduled_job_card("_Test WS Complete Job", [], 60, "2031-03-03 08:00:00", qty=10)
		workstation = frappe.get_doc("Workstation", "_Test WS Complete Job")
		other_workstation = make_workstation(workstation_name="_Test WS Complete Job Other")

		first = make_employee("ws-operator-1@example.com", company="_Test Company")
		second = make_employee("ws-operator-2@example.com", company="_Test Company")
		self.assertRaises(
			frappe.ValidationError, other_workstation.start_job, job_card.name, "2031-03-03 10:00:00", first
		)
		workstation.start_job(job_card.name, "2031-03-03 10:00:00", first)
		workstation.start_job(job_card.name, "2031-03-03 10:00:00", second)
		workstation.complete_job(job_card.name, 5, "2031-03-03 11:00:00")

		self.assertEqual(frappe.db.get_value("Job Card", job_card.name, "total_completed_qty"), 5)
		self.assertRaises(
			frappe.ValidationError, workstation.start_job, job_card.name, "2031-03-03 13:00:00", first
		)


def make_workstation(*args, **kwargs):
	args = args if args else kwargs
	if isinstance(args, tuple):
		args = args[0]

	args = frappe._dict(args)

	workstation_name = args.workstation_name or args.workstation
	if not frappe.db.exists("Workstation", workstation_name):
		doc = frappe.get_doc({"doctype": "Workstation", "workstation_name": workstation_name})
		doc.hour_rate_rent = args.get("hour_rate_rent")
		doc.hour_rate_labour = args.get("hour_rate_labour")
		doc.workstation_type = args.get("workstation_type")
		doc.insert()

		return doc

	return frappe.get_doc("Workstation", workstation_name)


def schedule_one_operation(workstation_name, shifts, minutes, planned_start, holiday_list=None):
	job_card = make_scheduled_job_card(workstation_name, shifts, minutes, planned_start, holiday_list)
	return [(str(row.from_time), str(row.to_time)) for row in job_card.scheduled_time_logs]


def make_scheduled_job_card(workstation_name, shifts, minutes, planned_start, holiday_list=None, qty=1):
	from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
	from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
	from erpnext.stock.doctype.item.test_item import make_item

	workstation = frappe.get_doc("Workstation", make_workstation(workstation_name=workstation_name).name)
	workstation.holiday_list = holiday_list
	workstation.set("working_hours", [])
	for shift in shifts:
		workstation.append(
			"working_hours",
			{"start_time": shift[0], "end_time": shift[1], "enabled": shift[2] if len(shift) > 2 else 1},
		)
	workstation.save()

	operation = make_operation(operation=f"{workstation_name} Op", workstation=workstation.name).name
	fg_item = make_item(f"{workstation_name} FG", {"is_stock_item": 1}).name
	rm_item = make_item(f"{workstation_name} RM", {"is_stock_item": 1}).name
	bom = make_bom(item=fg_item, raw_materials=[rm_item], with_operations=1, do_not_submit=True)
	bom.append(
		"operations",
		{"operation": operation, "workstation": workstation.name, "time_in_mins": minutes, "hour_rate": 100},
	)
	bom.submit()

	work_order = make_wo_order_test_record(
		item=fg_item,
		bom_no=bom.name,
		qty=qty,
		planned_start_date=planned_start,
		skip_transfer=1,
		from_wip_warehouse=1,
		source_warehouse="_Test Warehouse - _TC",
	)
	return frappe.get_doc("Job Card", {"work_order": work_order.name})


def make_test_holiday_list(name, dates):
	if not frappe.db.exists("Holiday List", name):
		frappe.get_doc(
			{
				"doctype": "Holiday List",
				"holiday_list_name": name,
				"from_date": "2031-01-01",
				"to_date": "2031-12-31",
				"holidays": [{"holiday_date": date, "description": "Test holiday"} for date in dates],
			}
		).insert()
	return name
