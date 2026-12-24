# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt


from typing import Literal
from unittest.mock import patch

import frappe
from frappe.utils import flt, random_string
from frappe.utils.data import add_to_date, now, today

from erpnext.manufacturing.doctype.job_card.job_card import (
	JobCardCancelError,
	JobCardOverTransferError,
	OperationSequenceError,
	OverlapError,
)
from erpnext.manufacturing.doctype.job_card.mapper import (
	make_corrective_job_card,
	make_material_request,
	make_stock_return_entry,
)
from erpnext.manufacturing.doctype.job_card.mapper import (
	make_stock_entry as make_stock_entry_from_jc,
)
from erpnext.manufacturing.doctype.job_card.timer import (
	JobCardTimer,
	get_job_card_timer,
	get_work_order_job_cards,
)
from erpnext.manufacturing.doctype.work_order.mapper import (
	make_stock_entry as make_stock_entry_for_work_order,
)
from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
from erpnext.manufacturing.doctype.work_order.work_order import (
	WorkOrder,
	close_work_order,
	make_job_card,
	make_work_order,
)
from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.stock.doctype.stock_entry.stock_entry import OperationsNotCompleteError
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite


class TestJobCard(ERPNextTestSuite):
	def setUp(self):
		self.load_test_records("BOM")
		self.make_bom_for_jc_tests()
		self.transfer_material_against: Literal["Work Order", "Job Card"] = "Work Order"
		self.source_warehouse = None
		self._work_order = None

	def make_bom_for_jc_tests(self):
		bom = frappe.copy_doc(self.globalTestRecords["BOM"][2])
		for item in bom.items:
			item.set_rate_of_sub_assembly_item_based_on_bom = 0
		bom.rm_cost_as_per = "Valuation Rate"
		bom.items[0].uom = "_Test UOM 1"
		bom.items[0].conversion_factor = 5
		bom.insert()

	@property
	def work_order(self) -> WorkOrder:
		"""Work Order lazily created for tests."""
		if not self._work_order:
			self._work_order = make_wo_order_test_record(
				item="_Test FG Item 2",
				qty=2,
				transfer_material_against=self.transfer_material_against,
				source_warehouse=self.source_warehouse,
			)
		return self._work_order

	def generate_required_stock(self, work_order: WorkOrder) -> None:
		"""Create twice the stock for all required items in work order."""
		for item in work_order.required_items:
			make_stock_entry(
				item_code=item.item_code,
				target=item.source_warehouse or self.source_warehouse,
				qty=item.required_qty * 2,
				basic_rate=100,
			)

	def make_cutting_job_card_with_inspection(self):
		"""Cutting Job Card of a semi-finished goods Work Order whose operation needs inspection."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation

		raw = create_item("Fabric-Raw")
		cut_fg = create_item("Cut-Fabric-SFG")
		stitch_fg = create_item("Stitched-TShirt-SFG")
		final = create_item("Finished-TShirt")

		row = {"operation": "Cutting", "workstation": "_Test Workstation 1"}

		cutting = make_operation(row)
		stitching = make_operation({"operation": "Stitching", "workstation": "_Test Workstation 1"})
		ironing = make_operation({"operation": "Ironing", "workstation": "_Test Workstation 1"})

		cut_bom = create_semi_fg_bom(cut_fg.name, raw.name, inspection_required=1)
		stitch_bom = create_semi_fg_bom(stitch_fg.name, cut_fg.name, inspection_required=0)
		final_bom = frappe.new_doc(
			"BOM",
			item=final.name,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
			company="_Test Company",
			inspection_required=1,
		)
		final_bom.append("items", {"item_code": raw.name, "qty": 1})
		final_bom.append(
			"operations",
			{
				"operation": cutting.name,
				"workstation": "_Test Workstation 1",
				"bom_no": cut_bom,
				"skip_material_transfer": 1,
				"time_in_mins": 60,
				"quality_inspection_required": 1,
			},
		)
		final_bom.append(
			"operations",
			{
				"operation": stitching.name,
				"workstation": "_Test Workstation 1",
				"bom_no": stitch_bom,
				"skip_material_transfer": 1,
				"time_in_mins": 60,
			},
		)
		final_bom.append(
			"operations",
			{
				"operation": ironing.name,
				"workstation": "_Test Workstation 1",
				"bom_no": final_bom.name,
				"is_final_finished_good": 1,
				"skip_material_transfer": 1,
				"time_in_mins": 60,
			},
		)
		final_bom.append("items", {"item_code": stitch_fg.name, "qty": 1, "operation_row_id": 3})
		final_bom.insert()
		final_bom.submit()
		work_order = make_work_order(final_bom.name, final.name, 1, variant_items=[], use_multi_level_bom=0)
		work_order.company = "_Test Company"
		work_order.wip_warehouse = "Work In Progress - _TC"
		work_order.fg_warehouse = "Finished Goods - _TC"
		work_order.scrap_warehouse = "All Warehouses - _TC"
		work_order.source_warehouse = "Stores - _TC"
		for operation in work_order.operations:
			operation.time_in_mins = 60

		work_order.submit()
		job_card = frappe.get_all("Job Card", filters={"work_order": work_order.name, "operation": "Cutting"})
		job_card_doc = frappe.get_doc("Job Card", job_card[0].name)
		return job_card_doc

	def test_quality_inspection_mandatory_check(self):
		job_card_doc = self.make_cutting_job_card_with_inspection()
		job_card_doc.append(
			"time_logs",
			{
				"from_time": "2024-01-01 08:00:00",
				"to_time": "2024-01-01 09:00:00",
				"time_in_mins": 60,
				"completed_qty": 1,
			},
		)
		self.assertRaises(frappe.ValidationError, job_card_doc.submit)

	def test_semi_finished_good_quality_inspection(self):
		job_card = self.make_cutting_job_card_with_inspection()

		def make_inspection(item_code):
			return frappe.get_doc(
				{
					"doctype": "Quality Inspection",
					"inspection_type": "In Process",
					"reference_type": "Job Card",
					"reference_name": job_card.name,
					"item_code": item_code,
					"sample_size": 1,
					"inspected_by": "Administrator",
					"status": "Accepted",
				}
			).submit()

		production_item_inspection = make_inspection(job_card.production_item)
		self.assertFalse(frappe.db.get_value("Job Card", job_card.name, "quality_inspection"))
		job_card.quality_inspection = production_item_inspection.name
		self.assertRaises(frappe.ValidationError, job_card.validate_inspection)

		inspection = make_inspection(job_card.finished_good)
		self.assertEqual(
			frappe.db.get_value("Job Card", job_card.name, "quality_inspection"), inspection.name
		)

		job_card.reload()
		job_card.append(
			"time_logs",
			{
				"from_time": "2024-01-01 08:00:00",
				"to_time": "2024-01-01 09:00:00",
				"time_in_mins": 60,
				"completed_qty": 1,
			},
		)
		job_card.submit()
		self.assertEqual(job_card.docstatus, 1)

	def test_set_operation_id(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=2, do_not_submit=1)
		operation_row = work_order.operations[0]

		job_card = frappe.new_doc("Job Card")
		job_card.work_order = work_order.name
		job_card.operation = operation_row.operation
		job_card.set_operation_id()
		self.assertEqual(job_card.operation_id, operation_row.name)

		work_order.append(
			"operations",
			{
				"operation": operation_row.operation,
				"workstation": operation_row.workstation,
				"time_in_mins": operation_row.time_in_mins,
				"hour_rate": operation_row.hour_rate,
				"sequence_id": work_order.operations[-1].sequence_id,
			},
		)
		work_order.save()

		job_card = frappe.new_doc("Job Card")
		job_card.work_order = work_order.name
		job_card.operation = operation_row.operation
		self.assertRaises(frappe.ValidationError, job_card.set_operation_id)

		job_card.operation_id = "bogus-row"
		self.assertRaises(frappe.ValidationError, job_card.set_operation_id)

		job_card.operation_id = work_order.operations[-1].name
		job_card.set_operation_id()
		self.assertEqual(job_card.operation_id, work_order.operations[-1].name)

	def test_job_card_with_different_work_station(self):
		job_cards = frappe.get_all(
			"Job Card",
			filters={"work_order": self.work_order.name},
			fields=["operation_id", "workstation", "name", "for_quantity"],
		)

		job_card = job_cards[0]

		if job_card:
			workstation = frappe.db.get_value(
				"Workstation", {"name": ("not in", [job_card.workstation])}, "name"
			)

			if not workstation or job_card.workstation == workstation:
				workstation = make_workstation(workstation_name=random_string(5)).name

			doc = frappe.get_doc("Job Card", job_card.name)
			doc.workstation = workstation
			doc.append(
				"time_logs",
				{
					"from_time": "2009-01-01 12:06:25",
					"to_time": "2009-01-01 12:37:25",
					"time_in_mins": "31.00002",
					"completed_qty": job_card.for_quantity,
				},
			)
			doc.submit()

			completed_qty = frappe.db.get_value(
				"Work Order Operation", job_card.operation_id, "completed_qty"
			)
			self.assertEqual(completed_qty, job_card.for_quantity)

	def test_job_card_cannot_be_submitted_while_on_hold(self):
		# Regression for #55756: a paused (On Hold) job card must not be submittable, otherwise
		# the document gets locked in the On Hold state with Resume/Complete no longer available.
		job_card = frappe.get_all(
			"Job Card",
			filters={"work_order": self.work_order.name},
			fields=["name", "for_quantity"],
		)[0]

		doc = frappe.get_doc("Job Card", job_card.name)
		doc.append(
			"time_logs",
			{
				"from_time": "2024-01-01 08:00:00",
				"to_time": "2024-01-01 09:00:00",
				"time_in_mins": 60,
				"completed_qty": job_card.for_quantity - 1,
			},
		)
		doc.pending_qty = 1
		doc.is_paused = 1
		self.assertRaisesRegex(frappe.ValidationError, "On Hold", doc.submit)

	def test_paused_job_card_is_released_once_all_qty_is_done(self):
		job_card = self.get_first_job_card(self.work_order.name)
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00"})
		job_card.save()

		job_card.pause_job(end_time="2024-03-01 09:00:00")
		job_card.reload()
		self.assertEqual((job_card.is_paused, job_card.status), (1, "On Hold"))

		job_card.time_logs[0].completed_qty = job_card.for_quantity
		job_card.save()
		self.assertEqual((job_card.is_paused, job_card.status), (0, "Work In Progress"))

		job_card.submit()
		self.assertEqual(job_card.status, "Completed")

	def test_closing_bom_work_order_keeps_workstation_problem(self):
		job_card = self.get_first_job_card(self.work_order.name)
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00"})
		job_card.save()
		job_card.pause_job(end_time="2024-03-01 09:00:00")
		frappe.db.set_value("Workstation", job_card.workstation, "status", "Problem")

		close_work_order(self.work_order.name, "Closed")

		self.assertEqual(frappe.db.get_value("Workstation", job_card.workstation, "status"), "Problem")

	def test_removing_all_time_logs_clears_actual_dates(self):
		job_card = self.get_first_job_card(self.work_order.name)
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00", "to_time": "2024-03-01 09:00:00"})
		job_card.save()
		self.assertTrue(job_card.actual_start_date and job_card.actual_end_date)

		job_card.set("time_logs", [])
		job_card.save()
		self.assertEqual((job_card.actual_start_date, job_card.actual_end_date), (None, None))

	def test_work_order_job_card_timers(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		employee = frappe.db.get_all("Employee", {"first_name": "_Test Employee"})[0].name

		def timer_row():
			rows = get_work_order_job_cards(self.work_order.name)
			return next(row for row in rows if row["name"] == job_card.name)

		row = timer_row()
		self.assertEqual(
			(row["timer_action"], row["is_running"], row["elapsed_seconds"]), ("start", False, 0)
		)

		job_card.start_timer(start_time=add_to_date(now(), hours=-1), employees=employee)
		row = timer_row()
		self.assertEqual((row["timer_action"], row["is_running"]), ("pause", True))
		self.assertAlmostEqual(row["elapsed_seconds"], 3600, delta=60)
		self.assertEqual(row["employees"], [employee])

		job_card.reload()
		job_card.pause_job(end_time=now())
		row = timer_row()
		self.assertEqual((row["timer_action"], row["is_running"]), ("resume", False))
		self.assertAlmostEqual(row["elapsed_seconds"], 3600, delta=60)
		self.assertRaises(frappe.ValidationError, job_card.pause_job, end_time=now())

		job_card.reload()
		job_card.resume_job(start_time=now())
		self.assertEqual(get_job_card_timer(job_card.name)["timer_action"], "pause")
		self.assertRaises(frappe.ValidationError, job_card.resume_job, start_time=now())

	def test_no_timer_action_when_work_order_closed_or_stopped(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		self.assertEqual(get_job_card_timer(job_card.name)["timer_action"], "start")

		for status in ("Closed", "Stopped"):
			frappe.db.set_value("Work Order", self.work_order.name, "status", status)
			self.assertIsNone(get_job_card_timer(job_card.name)["timer_action"], status)
			self.assertRaises(frappe.ValidationError, job_card.save)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 200}
	)
	def test_work_order_job_cards_are_paged_and_searched(self):
		work_order = self.work_order.name
		operation = self.work_order.operations[0]
		for _ in range(2):
			make_job_card(
				work_order,
				[{"name": operation.name, "operation": operation.operation, "qty": 1, "pending_qty": 1}],
			)
		oldest, middle, newest = frappe.get_all(
			"Job Card", {"work_order": work_order}, pluck="name", order_by="creation asc, name asc"
		)
		frappe.db.set_value("Job Card", newest, "sequence_id", 1)
		frappe.db.set_value("Job Card", oldest, "sequence_id", 2)
		frappe.db.set_value("Job Card", middle, "sequence_id", 0)
		names = [newest, oldest, middle]

		def page(**kwargs):
			return [row["name"] for row in get_work_order_job_cards(work_order, **kwargs)]

		self.assertEqual(page(start=0, page_length=2), names[:2])
		self.assertEqual(page(start=2, page_length=2), names[2:])
		self.assertEqual(page(start=0, page_length=0), names[:1])

		self.assertEqual(page(page_length=20, txt=names[1]), [names[1]])
		self.assertEqual(page(page_length=20, txt=operation.operation), names)
		self.assertEqual(page(page_length=20, txt="start"), [])

	def test_no_timer_action_for_read_only_user(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		reader = self.make_job_card_test_user("job-card-reader@example.com", "Stock User")
		frappe.share.add("Job Card", job_card.name, reader, read=1)

		self.assertEqual(get_job_card_timer(job_card.name)["timer_action"], "start")
		with self.set_user(reader):
			row = next(
				r for r in get_work_order_job_cards(self.work_order.name) if r["name"] == job_card.name
			)
			self.assertIsNone(row["timer_action"])
			self.assertEqual(row["elapsed_seconds"], 0)

	def make_job_card_test_user(self, email: str, role: str) -> str:
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": email.split("@")[0],
					"send_welcome_email": 0,
					"roles": [{"role": role}],
				}
			).insert()
		return email

	def test_timer_action_follows_last_time_log(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		employees = [row.name for row in frappe.get_all("Employee", limit=2)]
		logs = [
			{"employee": employees[0], "from_time": add_to_date(now(), hours=-2)},
			{
				"employee": employees[-1],
				"from_time": add_to_date(now(), hours=-2),
				"to_time": add_to_date(now(), hours=-1),
				"time_in_mins": 60,
			},
		]
		# bypass overlap validation
		for log in logs:
			job_card.append("time_logs", log).db_insert()
		job_card.db_set("pending_qty", 1)

		row = get_job_card_timer(job_card.name)
		self.assertEqual((row["timer_action"], row["is_running"]), ("start", False))
		self.assertAlmostEqual(row["elapsed_seconds"], 3 * 3600, delta=60)
		self.assertEqual(row["open_log_count"], 1)

	def test_repeated_start_is_refused(self):
		from erpnext.setup.doctype.employee.test_employee import make_employee

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		operator = make_employee("job-card-operator@example.com", company=self.work_order.company)
		helper = make_employee("job-card-helper@example.com", company=self.work_order.company)

		job_card.start_timer(start_time=now(), employees=operator)
		job_card.reload()
		self.assertRaises(frappe.ValidationError, job_card.start_timer, start_time=now(), employees=operator)

		job_card.reload()
		job_card.start_timer(start_time=now(), employees=helper)
		job_card.reload()
		open_logs = sorted(log.employee for log in job_card.time_logs if not log.to_time)
		self.assertEqual(open_logs, sorted([operator, helper]))

	def test_job_card_timer_action_edge_cases(self):
		def timer(**overrides):
			job_card = frappe._dict(
				docstatus=0,
				status="Open",
				for_quantity=2,
				total_completed_qty=0,
				has_time_logs=False,
				logged_minutes=0,
				open_log_starts=[],
				last_log_open=False,
				employees=[],
			)
			job_card.update(overrides)
			return JobCardTimer(job_card)

		closed_cycle = {"has_time_logs": True, "logged_minutes": 60}

		self.assertIsNone(timer(has_pending_transfer=True).get_action())
		self.assertEqual(timer(has_pending_transfer=True, skip_material_transfer=1).get_action(), "start")
		self.assertIsNone(timer(docstatus=1).get_action())
		self.assertIsNone(timer(is_subcontracted=1).get_action())
		self.assertIsNone(timer().as_list_row(can_write=False)["timer_action"])
		self.assertIsNone(timer(work_order_status="Closed").get_action())
		self.assertIsNone(timer(work_order_status="Stopped").get_action())
		self.assertIsNone(timer(total_completed_qty=2).get_action())
		self.assertEqual(timer(**closed_cycle, pending_qty=1).get_action(), "start")
		self.assertEqual(timer(**closed_cycle).get_action(), "pause")
		self.assertEqual(timer(**closed_cycle).get_elapsed_seconds(), 3600)
		earlier_log_open = {"has_time_logs": True, "open_log_starts": [now()], "last_log_open": False}
		self.assertEqual(timer(**earlier_log_open, pending_qty=1).get_action(), "start")
		self.assertFalse(timer(**earlier_log_open).is_running())
		paused_with_open_log = timer(
			has_time_logs=True, open_log_starts=[now()], last_log_open=True, is_paused=1
		)
		self.assertFalse(paused_with_open_log.is_running())
		self.assertEqual(paused_with_open_log.get_action(), "resume")

	def test_job_card_overlap(self):
		wo2 = make_wo_order_test_record(item="_Test FG Item 2", qty=2)

		jc1 = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		jc2 = frappe.get_last_doc("Job Card", {"work_order": wo2.name})

		employee = frappe.db.get_all("Employee", {"first_name": "_Test Employee"})[0].name

		jc1.append(
			"time_logs",
			{
				"from_time": "2021-01-01 00:00:00",
				"to_time": "2021-01-01 08:00:00",
				"completed_qty": 1,
				"employee": employee,
			},
		)
		jc1.save()

		# add a new entry in same time slice
		jc2.append(
			"time_logs",
			{
				"from_time": "2021-01-01 00:01:00",
				"to_time": "2021-01-01 06:00:00",
				"completed_qty": 1,
				"employee": employee,
			},
		)
		self.assertRaises(OverlapError, jc2.save)

	def test_job_card_overlap_with_capacity(self):
		wo2 = make_wo_order_test_record(item="_Test FG Item 2", qty=2)

		workstation = make_workstation(workstation_name=random_string(5)).name
		frappe.db.set_value("Workstation", workstation, "production_capacity", 1)

		jc1 = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		jc2 = frappe.get_last_doc("Job Card", {"work_order": wo2.name})

		jc1.workstation = workstation
		jc1.append(
			"time_logs",
			{"from_time": "2021-01-01 00:00:00", "to_time": "2021-01-01 08:00:00", "completed_qty": 1},
		)
		jc1.save()

		jc2.workstation = workstation

		# add a new entry in same time slice
		jc2.append(
			"time_logs",
			{"from_time": "2021-01-01 00:01:00", "to_time": "2021-01-01 06:00:00", "completed_qty": 1},
		)
		self.assertRaises(OverlapError, jc2.save)

		frappe.db.set_value("Workstation", workstation, "production_capacity", 2)
		jc2.load_from_db()

		jc2.workstation = workstation

		# add a new entry in same time slice
		jc2.append(
			"time_logs",
			{"from_time": "2021-01-01 00:01:00", "to_time": "2021-01-01 06:00:00", "completed_qty": 1},
		)

		jc2.save()
		self.assertTrue(jc2.name)

	def test_time_log_that_crosses_a_log_of_another_job_card_is_an_overlap(self):
		workstation = make_workstation(workstation_name=random_string(5)).name
		jc1 = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		jc1.workstation = workstation
		jc1.append("time_logs", {"from_time": "2021-02-01 10:00:00", "to_time": "2021-02-01 12:00:00"})
		jc1.save()

		wo2 = make_wo_order_test_record(item="_Test FG Item 2", qty=2)

		def log_on_second_card(from_time, to_time):
			jc2 = frappe.get_last_doc("Job Card", {"work_order": wo2.name})
			jc2.workstation = workstation
			jc2.append("time_logs", {"from_time": from_time, "to_time": to_time})
			jc2.save()

		for from_time, to_time in [
			("2021-02-01 09:00:00", "2021-02-01 11:00:00"),
			("2021-02-01 11:00:00", "2021-02-01 13:00:00"),
			("2021-02-01 09:00:00", "2021-02-01 13:00:00"),
			("2021-02-01 10:30:00", "2021-02-01 11:30:00"),
			("2021-02-01 10:00:00", "2021-02-01 12:00:00"),
		]:
			self.assertRaises(OverlapError, log_on_second_card, from_time, to_time)

		log_on_second_card("2021-02-01 12:00:00", "2021-02-01 13:00:00")

	def test_workstation_status_after_material_transfer_and_start(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"
		self.generate_required_stock(self.work_order)
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		job_card.workstation = make_jc_review_workstation()
		job_card.save()

		transfer = make_stock_entry_from_jc(job_card.name)
		transfer.insert()
		transfer.submit()

		job_card.reload()
		self.assertEqual(job_card.status, "Material Transferred")
		self.assertEqual(frappe.db.get_value("Workstation", job_card.workstation, "status"), "Off")

		job_card.start_timer(start_time=now())

		job_card.reload()
		self.assertEqual(job_card.status, "Work In Progress")
		self.assertEqual(frappe.db.get_value("Workstation", job_card.workstation, "status"), "Production")

	def test_job_card_multiple_materials_transfer(self):
		"Test transferring RMs separately against Job Card with multiple RMs."
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)

		job_card_name = frappe.db.get_value("Job Card", {"work_order": self.work_order.name})
		job_card = frappe.get_doc("Job Card", job_card_name)

		transfer_entry_1 = make_stock_entry_from_jc(job_card_name)
		del transfer_entry_1.items[1]  # transfer only 1 of 2 RMs
		transfer_entry_1.insert()
		transfer_entry_1.submit()

		job_card.reload()

		self.assertEqual(transfer_entry_1.fg_completed_qty, 2)
		self.assertEqual(job_card.transferred_qty, 2)

		# transfer second RM
		transfer_entry_2 = make_stock_entry_from_jc(job_card_name)
		self.assertEqual(len(transfer_entry_2.items), 1)
		transfer_entry_2.insert()
		transfer_entry_2.submit()

		# 'For Quantity' here will be 0 since
		# transfer was made for 2 fg qty in first transfer Stock Entry
		self.assertEqual(transfer_entry_2.fg_completed_qty, 0)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"job_card_excess_transfer": 1})
	def test_job_card_excess_material_transfer(self):
		"Test transferring more than required RM against Job Card."
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		self.assertEqual(job_card.status, "Open")

		# fully transfer both RMs
		transfer_entry_1 = make_stock_entry_from_jc(job_card.name)
		transfer_entry_1.insert()
		transfer_entry_1.submit()

		# transfer extra qty of both RM due to previously damaged RM
		transfer_entry_2 = make_stock_entry_from_jc(job_card.name)
		# deliberately change 'For Quantity'
		transfer_entry_2.fg_completed_qty = 1
		transfer_entry_2.items[0].qty = 5
		transfer_entry_2.items[1].qty = 3
		transfer_entry_2.insert()
		transfer_entry_2.submit()

		job_card.reload()
		self.assertGreater(job_card.transferred_qty, job_card.for_quantity)

		# Check if 'For Quantity' is negative
		# as 'transferred_qty' > Qty to Manufacture
		transfer_entry_3 = make_stock_entry_from_jc(job_card.name)
		self.assertEqual(transfer_entry_3.fg_completed_qty, 0)

		job_card.append(
			"time_logs",
			{"from_time": "2021-01-01 00:01:00", "to_time": "2021-01-01 06:00:00", "completed_qty": 2},
		)
		job_card.save()
		job_card.submit()

		# JC is Completed with excess transfer
		self.assertEqual(job_card.status, "Completed")

	def test_transfer_refuses_job_card_item_of_other_job_card(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"
		self.generate_required_stock(self.work_order)
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})

		other_work_order = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=2,
			transfer_material_against="Job Card",
			source_warehouse="Stores - _TC",
		)
		other_job_card = frappe.get_last_doc("Job Card", {"work_order": other_work_order.name})

		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.items[0].job_card_item = other_job_card.items[0].name
		self.assertRaisesRegex(
			frappe.ValidationError,
			f"Job Card Item {other_job_card.items[0].name} does not belong to Job Card {job_card.name}",
			transfer_entry.insert,
		)

		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.submit()
		self.assertEqual(
			frappe.db.get_value("Job Card Item", job_card.items[0].name, "transferred_qty"),
			job_card.items[0].required_qty,
		)

	def test_job_card_actions_blocked_until_material_transfer(self):
		"Start and Complete must wait for the transfer when RMs move against Job Card."
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})

		self.assertRaises(frappe.ValidationError, job_card.start_timer, start_time=now())
		self.assertRaises(frappe.ValidationError, job_card.complete_job_card, qty=2, for_quantity=2)

		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.insert()
		transfer_entry.submit()

		job_card.reload()
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00"})
		job_card.save()
		job_card.complete_job_card(
			qty=2, for_quantity=2, pending_qty=0, process_loss_qty=0, end_time="2024-03-01 09:00:00"
		)

		job_card.reload()
		self.assertEqual(flt(job_card.total_completed_qty), 2)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"job_card_excess_transfer": 0})
	def test_job_card_excess_material_transfer_block(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)

		job_card_name = frappe.db.get_value("Job Card", {"work_order": self.work_order.name})

		# fully transfer both RMs
		transfer_entry_1 = make_stock_entry_from_jc(job_card_name)
		transfer_entry_1.insert()
		transfer_entry_1.submit()

		# transfer extra qty of both RM due to previously damaged RM
		transfer_entry_2 = frappe.copy_doc(transfer_entry_1)
		# deliberately change 'For Quantity'
		transfer_entry_2.fg_completed_qty = 1
		transfer_entry_2.items[0].qty = 5
		transfer_entry_2.items[1].qty = 3

		def save_and_submit():
			transfer_entry_2.insert()
			transfer_entry_2.submit()

		self.assertRaises(JobCardOverTransferError, save_and_submit)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"job_card_excess_transfer": 0})
	def test_job_card_excess_material_transfer_with_no_reference(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)

		job_card_name = frappe.db.get_value("Job Card", {"work_order": self.work_order.name})

		# fully transfer both RMs
		transfer_entry_1 = make_stock_entry_from_jc(job_card_name)
		row = transfer_entry_1.items[0]

		# Add new row without reference of the job card item
		transfer_entry_1.append(
			"items",
			{
				"item_code": row.item_code,
				"item_name": row.item_name,
				"item_group": row.item_group,
				"qty": row.qty,
				"uom": row.uom,
				"conversion_factor": row.conversion_factor,
				"stock_uom": row.stock_uom,
				"basic_rate": row.basic_rate,
				"basic_amount": row.basic_amount,
				"expense_account": row.expense_account,
				"cost_center": row.cost_center,
				"s_warehouse": row.s_warehouse,
				"t_warehouse": row.t_warehouse,
			},
		)

		self.assertRaises(frappe.ValidationError, transfer_entry_1.insert)

	def test_job_card_partial_material_transfer(self):
		"Test partial material transfer against Job Card"
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})

		# partially transfer
		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.fg_completed_qty = 1
		transfer_entry.get_items()
		transfer_entry.insert()
		transfer_entry.submit()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 1)
		self.assertEqual(transfer_entry.items[0].qty, 5)
		self.assertEqual(transfer_entry.items[1].qty, 3)

		# transfer remaining
		transfer_entry_2 = make_stock_entry_from_jc(job_card.name)

		self.assertEqual(transfer_entry_2.fg_completed_qty, 1)
		self.assertEqual(transfer_entry_2.items[0].qty, 5)
		self.assertEqual(transfer_entry_2.items[1].qty, 3)

		transfer_entry_2.insert()
		transfer_entry_2.submit()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 2)

		transfer_entry_2.cancel()
		transfer_entry.cancel()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 0.0)

	def test_return_components_from_draft_job_card(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"
		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.insert()
		transfer_entry.submit()

		return_entry = make_stock_return_entry(job_card.name)
		self.assertEqual(return_entry.fg_completed_qty, 2)
		self.assertEqual(
			sorted((row.item_code, row.qty, row.s_warehouse, row.t_warehouse) for row in return_entry.items),
			sorted(
				(row.item_code, row.qty, row.t_warehouse, row.s_warehouse) for row in transfer_entry.items
			),
		)
		self.assertTrue(all(row.job_card_item for row in return_entry.items))
		return_entry.insert()
		return_entry.submit()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 0)
		self.assertEqual([row.transferred_qty for row in job_card.items], [0, 0])

		self.work_order.reload()
		for row in self.work_order.required_items:
			self.assertEqual((row.transferred_qty, row.returned_qty, row.consumed_qty), (0, 0, 0))

		transfer_again = make_stock_entry_from_jc(job_card.name)
		self.assertEqual(
			sorted((row.item_code, row.qty) for row in transfer_again.items),
			sorted((row.item_code, row.qty) for row in transfer_entry.items),
		)
		transfer_again.insert()
		transfer_again.submit()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 2)

	def test_return_components_within_job_card_transfer(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"
		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.insert()
		transfer_entry.submit()

		return_entry = make_stock_return_entry(job_card.name)
		return_entry.items[0].qty += 1
		self.assertRaisesRegex(frappe.ValidationError, "left unconsumed", return_entry.insert)

		return_entry = make_stock_return_entry(job_card.name)
		return_entry.fg_completed_qty += 1
		self.assertRaisesRegex(frappe.ValidationError, "transferred against Job Card", return_entry.insert)

		return_entry = make_stock_return_entry(job_card.name)
		return_entry.items[0].qty -= 1
		return_entry.fg_completed_qty = 0
		return_entry.insert()
		return_entry.submit()

		job_card.reload()
		returned_item = job_card.get("items", {"item_code": return_entry.items[0].item_code})[0]
		self.assertEqual(returned_item.transferred_qty, 1)

	def test_return_components_finished_good_qty_within_returned_components(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"
		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		make_stock_entry_from_jc(job_card.name).submit()

		def make_partial_return():
			return_entry = make_stock_return_entry(job_card.name)
			return_entry.items = return_entry.items[:1]
			return_entry.items[0].qty -= 1
			return return_entry

		return_entry = make_partial_return()
		self.assertRaisesRegex(frappe.ValidationError, "returned components cover", return_entry.insert)

		return_entry = make_partial_return()
		returned_qty = return_entry.items[0].qty
		return_entry.fg_completed_qty = flt(
			2 * returned_qty / (returned_qty + 1), return_entry.precision("fg_completed_qty")
		)
		return_entry.insert()
		return_entry.submit()

		job_card.reload()
		self.assertAlmostEqual(job_card.transferred_qty, 2 - return_entry.fg_completed_qty, places=6)

	def test_cancel_transfer_after_components_returned(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"
		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.insert()
		transfer_entry.submit()
		for row in transfer_entry.items:
			make_stock_entry(item_code=row.item_code, target=row.t_warehouse, qty=row.qty, basic_rate=100)

		return_entry = make_stock_return_entry(job_card.name)
		return_entry.items[0].qty -= 1
		return_entry.fg_completed_qty = 1
		return_entry.insert()
		return_entry.submit()

		transfer_entry.reload()
		frappe.db.savepoint("cancel_transfer")
		self.assertRaisesRegex(
			frappe.ValidationError, "Cancel its return entries first", transfer_entry.cancel
		)
		frappe.db.rollback(save_point="cancel_transfer")

		return_entry.cancel()
		transfer_entry.reload()
		transfer_entry.cancel()
		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 0)
		self.assertEqual([row.transferred_qty for row in job_card.items], [0, 0])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
			"disable_capacity_planning": 1,
		},
	)
	def test_returned_components_issued_to_another_work_order(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		def make_work_order():
			return make_wo_order_test_record(
				item="_Test FG Item 2",
				qty=2,
				transfer_material_against="Job Card",
				source_warehouse="Stores - _TC",
			)

		first_work_order, second_work_order = make_work_order(), make_work_order()
		for item in first_work_order.required_items:
			make_stock_entry(
				item_code=item.item_code, target="Stores - _TC", qty=item.required_qty, basic_rate=100
			)

		first_job_card = frappe.get_last_doc("Job Card", {"work_order": first_work_order.name})
		make_stock_entry_from_jc(first_job_card.name).submit()
		make_stock_return_entry(first_job_card.name).submit()

		second_job_card = frappe.get_last_doc("Job Card", {"work_order": second_work_order.name})
		transfer_entry = make_stock_entry_from_jc(second_job_card.name)
		transfer_entry.submit()
		second_job_card.reload()
		second_job_card.append(
			"time_logs", {"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 2}
		)
		second_job_card.submit()

		manufacture = frappe.get_doc(make_stock_entry_for_wo(second_work_order.name, "Manufacture", qty=2))
		manufacture.submit()
		self.assertEqual(
			sorted((row.item_code, row.qty) for row in manufacture.items if not row.is_finished_item),
			sorted((row.item_code, row.qty) for row in transfer_entry.items),
		)

		second_work_order.reload()
		self.assertEqual(second_work_order.status, "Completed")
		first_work_order.reload()
		self.assertEqual([row.transferred_qty for row in first_work_order.required_items], [0, 0])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
			"disable_capacity_planning": 1,
		},
	)
	def test_job_card_return_after_work_order_consumed_components(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		work_order = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=2,
			transfer_material_against="Job Card",
			source_warehouse="Stores - _TC",
		)
		for item in work_order.required_items:
			make_stock_entry(
				item_code=item.item_code, target="Stores - _TC", qty=item.required_qty, basic_rate=100
			)

		job_card = frappe.get_last_doc("Job Card", {"work_order": work_order.name})
		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.submit()
		for row in transfer_entry.items:
			make_stock_entry(item_code=row.item_code, target=row.t_warehouse, qty=row.qty, basic_rate=100)

		job_card.reload()
		job_card.append(
			"time_logs", {"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 2}
		)
		job_card.submit()
		frappe.get_doc(make_stock_entry_for_wo(work_order.name, "Manufacture", qty=2)).submit()

		return_entry = make_stock_return_entry(job_card.name)
		self.assertRaisesRegex(frappe.ValidationError, "left unconsumed", return_entry.insert)

	def test_job_card_material_transfer_correctness(self):
		"""
		1. Test if only current Job Card Items are pulled in a Stock Entry against a Job Card
		2. Test impact of changing 'For Qty' in such a Stock Entry
		"""
		create_bom_with_multiple_operations()
		work_order = make_wo_with_transfer_against_jc()

		job_card_name = frappe.db.get_value(
			"Job Card", {"work_order": work_order.name, "operation": "Test Operation A"}
		)
		job_card = frappe.get_doc("Job Card", job_card_name)

		self.assertEqual(len(job_card.items), 1)
		self.assertEqual(job_card.items[0].item_code, "_Test Item")

		# check if right items are mapped in transfer entry
		transfer_entry = make_stock_entry_from_jc(job_card_name)
		transfer_entry.insert()

		self.assertEqual(len(transfer_entry.items), 1)
		self.assertEqual(transfer_entry.items[0].item_code, "_Test Item")
		self.assertEqual(transfer_entry.items[0].qty, 4)

		# change 'For Qty' and check impact on items table
		# no.of items should be the same with qty change
		transfer_entry.fg_completed_qty = 2
		transfer_entry.get_items()

		self.assertEqual(len(transfer_entry.items), 1)
		self.assertEqual(transfer_entry.items[0].item_code, "_Test Item")
		self.assertEqual(transfer_entry.items[0].qty, 2)

	def test_work_order_transferred_qty_with_multiple_job_cards(self):
		create_bom_with_multiple_operations()
		work_order = make_wo_with_transfer_against_jc()
		self.generate_required_stock(work_order)

		job_cards = frappe.get_all(
			"Job Card",
			filters={"work_order": work_order.name},
			pluck="name",
			order_by="sequence_id",
		)
		completed_qty = (4, 3)

		for job_card_name, qty in zip(job_cards, completed_qty, strict=True):
			job_card = frappe.get_doc("Job Card", job_card_name)
			job_card.for_quantity = qty
			job_card.save()

			transfer_entry = make_stock_entry_from_jc(job_card.name)
			transfer_entry.fg_completed_qty = qty
			transfer_entry.get_items()
			transfer_entry.submit()

			job_card.reload()
			job_card.append(
				"time_logs",
				{
					"from_time": now(),
					"to_time": add_to_date(now(), hours=1),
					"completed_qty": qty,
				},
			)
			job_card.submit()

		work_order.reload()
		self.assertEqual(work_order.material_transferred_for_manufacturing, min(completed_qty))

		# Refreshing required items must not replace the Job Card roll-up with the sum
		# of FG quantities from Material Transfer Stock Entries (4 + 3).
		work_order.update_required_items()
		work_order.reload()
		self.assertEqual(work_order.material_transferred_for_manufacturing, min(completed_qty))

	def test_corrective_job_card_requires_operation_details(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})

		with self.assertRaisesRegex(frappe.ValidationError, "Corrective Operation is required"):
			make_corrective_job_card(job_card.name, for_operation=job_card.operation)

		with self.assertRaisesRegex(frappe.ValidationError, "For Operation is required"):
			make_corrective_job_card(job_card.name, operation=job_card.operation)

	def test_corrective_job_card_not_allowed_for_tracked_semi_finished_goods(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		job_card.db_set("track_semi_finished_goods", 1)

		with self.assertRaisesRegex(frappe.ValidationError, "track semi-finished goods"):
			make_corrective_job_card(
				job_card.name,
				operation=job_card.operation,
				for_operation=job_card.operation,
			)

	def test_corrective_job_card_does_not_copy_total_completed_qty(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		job_card.append(
			"time_logs",
			{"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 1},
		)
		job_card.save()
		self.assertEqual(job_card.total_completed_qty, 1)

		corrective_job_card = make_corrective_job_card(
			job_card.name,
			operation=job_card.operation,
			for_operation=job_card.operation,
		)

		self.assertEqual(corrective_job_card.total_completed_qty, 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	def test_corrective_job_card_does_not_autofill_items(self):
		self.transfer_material_against = "Job Card"
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		frappe.db.set_value("BOM", job_card.bom_no, "backflush_based_on", "")
		self.assertTrue(job_card.items)

		corrective_job_card = make_corrective_job_card(
			job_card.name,
			operation=job_card.operation,
			for_operation=job_card.operation,
		)

		self.assertFalse(corrective_job_card.items)
		corrective_job_card.get_required_items()
		self.assertFalse(corrective_job_card.items)
		self.assertEqual(
			corrective_job_card.get_onload("backflush_raw_materials_based_on"),
			"Material Transferred for Manufacture",
		)
		self.assertEqual(corrective_job_card.get_onload("transfer_material_against"), "Job Card")

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_corrective_job_card_uses_bom_backflush_setting(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		frappe.db.set_value(
			"BOM",
			job_card.bom_no,
			"backflush_based_on",
			"Material Transferred for Manufacture",
		)

		corrective_job_card = make_corrective_job_card(
			job_card.name,
			operation=job_card.operation,
			for_operation=job_card.operation,
		)

		self.assertEqual(
			corrective_job_card.get_onload("backflush_raw_materials_based_on"),
			"Material Transferred for Manufacture",
		)

	def test_corrective_job_card_transfer_excluded_from_item_transferred_qty(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_return_entry,
		)

		wo = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=4,
			transfer_material_against="Work Order",
			source_warehouse=self.source_warehouse,
		)
		self.generate_required_stock(wo)

		transfer = frappe.get_doc(
			make_stock_entry_for_wo(wo.name, "Material Transfer for Manufacture", qty=2)
		)
		transfer.fg_completed_qty = 0
		transfer.submit()

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo.name})
		job_card.append(
			"time_logs",
			{"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 4},
		)
		job_card.submit()

		corrective_operation = frappe.get_doc(
			doctype="Operation", is_corrective_operation=1, name=frappe.generate_hash()
		).insert()
		corrective_job_card = make_corrective_job_card(
			job_card.name, operation=corrective_operation.name, for_operation=job_card.operation
		)
		corrective_job_card.for_quantity = 1
		corrective_item = create_item(f"Corrective Item {frappe.generate_hash(length=8)}")
		corrective_source_warehouse = wo.required_items[0].source_warehouse
		make_stock_entry(
			item_code=corrective_item.name,
			target=corrective_source_warehouse,
			qty=1,
			basic_rate=100,
		)
		for row in wo.required_items:
			corrective_job_card.append(
				"items",
				{
					"item_code": row.item_code,
					"source_warehouse": row.source_warehouse,
					"uom": frappe.db.get_value("Item", row.item_code, "stock_uom"),
					"required_qty": flt(row.required_qty) / 4,
				},
			)
		corrective_job_card.append(
			"items",
			{
				"item_code": corrective_item.name,
				"source_warehouse": corrective_source_warehouse,
				"uom": corrective_item.stock_uom,
				"required_qty": 1,
			},
		)
		corrective_job_card.insert()

		corrective_transfer = make_stock_entry_from_jc(corrective_job_card.name)
		corrective_transfer.submit()

		wo.reload()
		self.assertNotIn(corrective_item.name, [row.item_code for row in wo.required_items])
		for row in wo.required_items:
			self.assertEqual(flt(row.transferred_qty), flt(row.required_qty) / 2)

		close_work_order(wo.name, "Closed")
		stock_return = make_stock_return_entry(wo.name)
		stock_return.company = wo.company
		returned_by_item = {
			row.item_code: flt(row.transfer_qty) for row in stock_return.items if row.item_code
		}
		self.assertEqual(returned_by_item[corrective_item.name], 1)
		for row in wo.required_items:
			self.assertGreater(returned_by_item[row.item_code], flt(row.transferred_qty))

		stock_return.submit()
		wo.reload()
		for row in wo.required_items:
			self.assertEqual(flt(row.returned_qty), flt(row.transferred_qty))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
			"overproduction_percentage_for_work_order": 0,
		},
	)
	def test_corrective_job_card_transfer_excluded_from_transferred_qty(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		wo = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=4,
			transfer_material_against="Work Order",
			source_warehouse=self.source_warehouse,
		)
		self.generate_required_stock(wo)

		transfer = frappe.get_doc(
			make_stock_entry_for_wo(wo.name, "Material Transfer for Manufacture", qty=4)
		)
		transfer.submit()

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo.name})
		job_card.append(
			"time_logs",
			{"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 4},
		)
		job_card.submit()

		corrective_operation = frappe.get_doc(
			doctype="Operation", is_corrective_operation=1, name=frappe.generate_hash()
		).insert()
		corrective_job_card = make_corrective_job_card(
			job_card.name, operation=corrective_operation.name, for_operation=job_card.operation
		)
		corrective_job_card.for_quantity = 2
		rm_item = wo.required_items[0]
		corrective_job_card.append(
			"items",
			{
				"item_code": rm_item.item_code,
				"source_warehouse": rm_item.source_warehouse,
				"uom": frappe.db.get_value("Item", rm_item.item_code, "stock_uom"),
				"required_qty": 2,
			},
		)
		corrective_job_card.insert()

		corrective_transfer = make_stock_entry_from_jc(corrective_job_card.name)
		corrective_transfer.submit()

		wo.reload()
		self.assertEqual(wo.material_transferred_for_manufacturing, 4)

		original_qty = sum(row.qty for row in transfer.items if row.item_code == rm_item.item_code)
		manufacture = frappe.get_doc(make_stock_entry_for_wo(wo.name, "Manufacture", qty=4))
		consumed = sum(
			row.qty
			for row in manufacture.items
			if row.item_code == rm_item.item_code and row.s_warehouse and not row.is_finished_item
		)
		self.assertEqual(flt(consumed), flt(original_qty + 2))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 1}
	)
	def test_corrective_costing(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})

		job_card.append(
			"time_logs",
			{"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 2},
		)
		job_card.submit()

		self.work_order.reload()
		original_cost = self.work_order.total_operating_cost

		# Create a corrective operation against it
		corrective_action = frappe.get_doc(
			doctype="Operation", is_corrective_operation=1, name=frappe.generate_hash()
		).insert()

		corrective_job_card = make_corrective_job_card(
			job_card.name, operation=corrective_action.name, for_operation=job_card.operation
		)
		corrective_job_card.hour_rate = 100
		corrective_job_card.insert()
		corrective_job_card.append(
			"time_logs",
			{
				"from_time": add_to_date(now(), hours=2),
				"to_time": add_to_date(now(), hours=2, minutes=30),
				"completed_qty": 2,
			},
		)
		corrective_job_card.submit()

		self.work_order.reload()
		cost_after_correction = self.work_order.total_operating_cost
		self.assertGreater(cost_after_correction, original_cost)

		corrective_job_card.cancel()
		self.work_order.reload()
		cost_after_cancel = self.work_order.total_operating_cost
		self.assertEqual(cost_after_cancel, original_cost)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"add_corrective_operation_cost_in_finished_good_valuation": 1, "disable_capacity_planning": 1},
	)
	def test_corrective_operation_cost_is_rounded(self):
		workstation = make_jc_review_workstation(hour_rate=600)
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-11 08:00:00", 60, job_card.for_quantity))
		job_card.submit()

		corrective_operation = frappe.get_doc(
			doctype="Operation", is_corrective_operation=1, name=frappe.generate_hash()
		).insert()
		for from_time in ("2031-03-11 10:00:00", "2031-03-11 11:00:00"):
			corrective_job_card = make_corrective_job_card(
				job_card.name, operation=corrective_operation.name, for_operation=job_card.operation
			)
			corrective_job_card.hour_rate = 1000
			corrective_job_card.insert()
			corrective_job_card.append(
				"time_logs", jc_review_log(from_time, 7, corrective_job_card.for_quantity)
			)
			corrective_job_card.submit()

		# 233.34 if each card's cost were rounded before adding them up
		self.assertEqual(
			frappe.db.get_value("Work Order", wo.name, ["corrective_operation_cost", "total_operating_cost"]),
			(233.33, 833.33),
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"add_corrective_operation_cost_in_finished_good_valuation": 1, "disable_capacity_planning": 1},
	)
	def test_corrective_job_card_takes_the_rate_of_its_new_workstation(self):
		wo, corrective_job_card = make_jc_review_corrective_job_card_on_new_workstation()
		corrective_job_card.submit()

		self.assertEqual(corrective_job_card.hour_rate, 1500)
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "corrective_operation_cost"), 1500)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"add_corrective_operation_cost_in_finished_good_valuation": 1, "disable_capacity_planning": 1},
	)
	def test_amended_corrective_job_card_keeps_its_manual_rate(self):
		_wo, corrective_job_card = make_jc_review_corrective_job_card_on_new_workstation()
		corrective_job_card.insert()
		corrective_job_card.hour_rate = 1400
		corrective_job_card.submit()
		corrective_job_card.cancel()

		amended = frappe.copy_doc(corrective_job_card)
		amended.amended_from = corrective_job_card.name
		amended.docstatus = 0
		amended.insert()

		self.assertEqual(amended.hour_rate, 1400)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"add_corrective_operation_cost_in_finished_good_valuation": 1, "disable_capacity_planning": 1},
	)
	def test_corrective_job_card_rate_follows_a_workstation_change_after_save(self):
		wo, corrective_job_card = make_jc_review_corrective_job_card_on_new_workstation()
		corrective_job_card.insert()
		corrective_job_card.workstation = frappe.db.get_value(
			"Job Card", corrective_job_card.for_job_card, "workstation"
		)
		corrective_job_card.submit()

		self.assertEqual(corrective_job_card.hour_rate, 600)
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "corrective_operation_cost"), 600)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 1}
	)
	def test_if_corrective_jc_ops_cost_is_added_to_manufacture_stock_entry(self):
		wo = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=10,
			transfer_material_against=self.transfer_material_against,
			source_warehouse=self.source_warehouse,
		)
		self.generate_required_stock(wo)
		job_card = frappe.get_last_doc("Job Card", {"work_order": wo.name})
		job_card.update({"for_quantity": 4})
		job_card.append(
			"time_logs",
			{"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 4},
		)
		job_card.submit()

		corrective_action = frappe.get_doc(
			doctype="Operation", is_corrective_operation=1, name=frappe.generate_hash()
		).insert()

		corrective_job_card = make_corrective_job_card(
			job_card.name, operation=corrective_action.name, for_operation=job_card.operation
		)
		corrective_job_card.hour_rate = 100
		corrective_job_card.insert()
		corrective_job_card.append(
			"time_logs",
			{
				"from_time": add_to_date(now(), hours=2),
				"to_time": add_to_date(now(), hours=2, minutes=30),
				"completed_qty": 4,
			},
		)
		corrective_job_card.submit()
		wo.reload()

		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		stock_entry = make_stock_entry_for_wo(wo.name, "Manufacture", qty=3)
		self.assertEqual(stock_entry.additional_costs[1].amount, 37.5)
		frappe.get_doc(stock_entry).submit()

		from erpnext.manufacturing.doctype.work_order.work_order import make_job_card

		make_job_card(
			wo.name,
			[{"name": wo.operations[0].name, "operation": "_Test Operation 1", "qty": 3, "pending_qty": 3}],
		)
		job_card = frappe.get_last_doc("Job Card", {"work_order": wo.name})
		job_card.update({"for_quantity": 3})
		job_card.append(
			"time_logs",
			{
				"from_time": add_to_date(now(), hours=3),
				"to_time": add_to_date(now(), hours=4),
				"completed_qty": 3,
			},
		)
		job_card.submit()

		corrective_job_card = make_corrective_job_card(
			job_card.name, operation=corrective_action.name, for_operation=job_card.operation
		)
		corrective_job_card.hour_rate = 80
		corrective_job_card.insert()
		corrective_job_card.append(
			"time_logs",
			{
				"from_time": add_to_date(now(), hours=4),
				"to_time": add_to_date(now(), hours=4, minutes=30),
				"completed_qty": 3,
			},
		)
		corrective_job_card.submit()
		wo.reload()

		stock_entry = make_stock_entry_for_wo(wo.name, "Manufacture", qty=4)
		self.assertEqual(stock_entry.additional_costs[1].amount, 52.5)

	def test_job_card_statuses(self):
		def assertStatus(status):
			jc.set_status()
			self.assertEqual(jc.status, status)

		jc = frappe.new_doc("Job Card")
		jc.process_loss_qty = 0
		jc.for_quantity = 2
		jc.transferred_qty = 1
		jc.total_completed_qty = 0
		assertStatus("Open")

		jc.transferred_qty = jc.for_quantity
		assertStatus("Material Transferred")

		jc.append("time_logs", {})
		assertStatus("Work In Progress")

		jc.docstatus = 1
		jc.total_completed_qty = jc.for_quantity
		assertStatus("Completed")

		jc.docstatus = 2
		assertStatus("Cancelled")

	def test_job_card_material_request_and_bom_details(self):
		from erpnext.stock.doctype.material_request.mapper import make_stock_entry

		create_bom_with_multiple_operations()
		work_order = make_wo_with_transfer_against_jc()

		job_card_name = frappe.db.get_value("Job Card", {"work_order": work_order.name}, "name")

		mr = make_material_request(job_card_name)
		mr.schedule_date = today()
		mr.submit()

		ste = make_stock_entry(mr.name)
		self.assertEqual(ste.purpose, "Material Transfer for Manufacture")
		self.assertEqual(ste.work_order, work_order.name)
		self.assertEqual(ste.job_card, job_card_name)
		self.assertEqual(ste.from_bom, 1.0)
		self.assertEqual(ste.bom_no, work_order.bom_no)
		self.assertEqual(ste.fg_completed_qty, frappe.get_value("Job Card", job_card_name, "for_quantity"))

	def test_job_card_material_transfer_via_pick_list(self):
		from erpnext.stock.doctype.material_request.mapper import create_pick_list
		from erpnext.stock.doctype.pick_list.mapper import (
			create_stock_entry as create_stock_entry_from_pick_list,
		)

		create_bom_with_multiple_operations()
		work_order = make_wo_with_transfer_against_jc()

		for item in work_order.required_items:
			make_stock_entry(
				item_code=item.item_code,
				target=item.source_warehouse,
				qty=item.required_qty * 2,
				basic_rate=100,
			)

		job_card_name = frappe.db.get_value("Job Card", {"work_order": work_order.name}, "name")
		job_card = frappe.get_doc("Job Card", job_card_name)

		mr = make_material_request(job_card_name)
		mr.schedule_date = today()
		mr.submit()

		pick_list = create_pick_list(mr.name)
		pick_list.submit()

		ste = frappe.get_doc(create_stock_entry_from_pick_list(pick_list.as_dict()))
		self.assertEqual(ste.purpose, "Material Transfer for Manufacture")
		self.assertEqual(ste.job_card, job_card_name)
		self.assertEqual(ste.work_order, work_order.name)
		self.assertEqual(ste.fg_completed_qty, job_card.for_quantity)
		for row in ste.items:
			self.assertEqual(row.t_warehouse, job_card.wip_warehouse)
			self.assertTrue(row.job_card_item)

		ste.insert()
		ste.submit()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, job_card.for_quantity)

	def test_job_card_proccess_qty_and_completed_qty(self):
		from erpnext.manufacturing.doctype.routing.test_routing import (
			create_routing,
			setup_bom,
			setup_operations,
		)
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		operations = [
			{"operation": "Test Operation A1", "workstation": "Test Workstation A", "time_in_mins": 30},
			{"operation": "Test Operation B1", "workstation": "Test Workstation A", "time_in_mins": 20},
		]

		warehouse = create_warehouse("Test Warehouse 123 for Job Card")

		setup_operations(operations)

		item_code = "Test Job Card Process Qty Item"
		for item in [item_code, item_code + "RM 1", item_code + "RM 2"]:
			if not frappe.db.exists("Item", item):
				make_item(
					item,
					{
						"item_name": item,
						"stock_uom": "Nos",
						"is_stock_item": 1,
					},
				)

		routing_doc = create_routing(routing_name="Testing Route", operations=operations)
		bom_doc = setup_bom(
			item_code=item_code,
			routing=routing_doc.name,
			raw_materials=[item_code + "RM 1", item_code + "RM 2"],
			source_warehouse=warehouse,
		)

		for row in bom_doc.items:
			make_stock_entry(
				item_code=row.item_code,
				target=row.source_warehouse,
				qty=10,
				basic_rate=100,
			)

		wo_doc = make_wo_order_test_record(
			production_item=item_code,
			bom_no=bom_doc.name,
			skip_transfer=1,
			wip_warehouse=warehouse,
			source_warehouse=warehouse,
		)

		for row in routing_doc.operations:
			self.assertEqual(row.sequence_id, row.idx)

		first_job_card = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name, "sequence_id": 1},
			fields=["name"],
			order_by="sequence_id",
			limit=1,
		)[0].name

		jc = frappe.get_doc("Job Card", first_job_card)
		for row in jc.scheduled_time_logs:
			jc.append(
				"time_logs",
				{
					"from_time": row.from_time,
					"to_time": row.to_time,
					"time_in_mins": row.time_in_mins,
				},
			)

		jc.time_logs[0].completed_qty = 8
		jc.pending_qty = 0.0
		jc.save()
		jc.submit()

		self.assertEqual(jc.process_loss_qty, 2)
		self.assertEqual(jc.for_quantity, 10)

		second_job_card = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name, "sequence_id": 2},
			fields=["name"],
			order_by="sequence_id",
			limit=1,
		)[0].name

		jc2 = frappe.get_doc("Job Card", second_job_card)
		for row in jc2.scheduled_time_logs:
			jc2.append(
				"time_logs",
				{
					"from_time": row.from_time,
					"to_time": row.to_time,
					"time_in_mins": row.time_in_mins,
				},
			)
		jc2.time_logs[0].completed_qty = 10

		self.assertRaises(frappe.ValidationError, jc2.save)

		jc2.load_from_db()
		for row in jc2.scheduled_time_logs:
			jc2.append(
				"time_logs",
				{
					"from_time": row.from_time,
					"to_time": row.to_time,
					"time_in_mins": row.time_in_mins,
				},
			)

		jc2.time_logs[0].completed_qty = 8
		jc2.for_quantity = 8
		jc2.save()
		jc2.submit()

		self.assertEqual(jc2.for_quantity, 8)
		self.assertEqual(jc2.process_loss_qty, 0)

		s = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 10))
		s.submit()

		self.assertEqual(s.process_loss_qty, 2)

		wo_doc.reload()
		self.assertEqual([row.completed_qty for row in wo_doc.operations], [8, 8])
		self.assertEqual([row.process_loss_qty for row in wo_doc.operations], [2, 0])

		self.assertEqual(wo_doc.produced_qty, 8)
		self.assertEqual(wo_doc.process_loss_qty, 2)
		self.assertEqual(wo_doc.status, "Completed")

	def make_two_operation_work_order(self, qty=10):
		from erpnext.manufacturing.doctype.routing.test_routing import (
			create_routing,
			setup_bom,
			setup_operations,
		)
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		operations = [
			{"operation": "Test Operation A1", "workstation": "Test Workstation A", "time_in_mins": 30},
			{"operation": "Test Operation B1", "workstation": "Test Workstation A", "time_in_mins": 20},
		]

		warehouse = create_warehouse("Test Warehouse 123 for Job Card")
		setup_operations(operations)

		item_code = "Test Job Card Process Qty Item"
		for item in [item_code, item_code + "RM 1", item_code + "RM 2"]:
			if not frappe.db.exists("Item", item):
				make_item(item, {"item_name": item, "stock_uom": "Nos", "is_stock_item": 1})

		routing_doc = create_routing(routing_name="Testing Route", operations=operations)
		bom_doc = setup_bom(
			item_code=item_code,
			routing=routing_doc.name,
			raw_materials=[item_code + "RM 1", item_code + "RM 2"],
			source_warehouse=warehouse,
		)

		for row in bom_doc.items:
			make_stock_entry(item_code=row.item_code, target=row.source_warehouse, qty=qty, basic_rate=100)

		return make_wo_order_test_record(
			production_item=item_code,
			bom_no=bom_doc.name,
			qty=qty,
			skip_transfer=1,
			wip_warehouse=warehouse,
			source_warehouse=warehouse,
		)

	def test_completion_qty_capped_by_previous_operation(self):
		wo_doc = self.make_two_operation_work_order()
		job_cards = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name},
			fields=["name", "sequence_id"],
			order_by="sequence_id",
		)

		jc1 = frappe.get_doc("Job Card", job_cards[0].name)
		self.assertIsNone(jc1.get_max_completable_qty())

		jc1.append(
			"time_logs",
			{"from_time": now(), "to_time": add_to_date(now(), minutes=30), "completed_qty": 8},
		)
		jc1.save()
		jc1.submit()
		self.assertEqual(jc1.process_loss_qty, 2)

		jc2 = frappe.get_doc("Job Card", job_cards[1].name)
		self.assertEqual(jc2.get_max_completable_qty(), 8)

		jc2.append("time_logs", {"from_time": add_to_date(now(), minutes=40)})
		jc2.save()

		self.assertRaises(
			frappe.ValidationError,
			jc2.complete_job_card,
			qty=10,
			for_quantity=10,
			pending_qty=0,
			process_loss_qty=0,
			end_time=add_to_date(now(), minutes=70),
		)

		self.complete_second_operation_and_finish(wo_doc, jc2.name)

	def test_schedule_block_is_covered_net_of_upstream_process_loss(self):
		from erpnext.manufacturing.scheduling.loaders import filter_covered_schedule_rows

		work_order = self.make_two_operation_work_order(qty=10)
		job_cards = frappe.get_all(
			"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
		)
		for index, (for_quantity, completed_qty) in enumerate(((10, 9), (9, 9))):
			job_card = frappe.get_doc("Job Card", job_cards[index])
			job_card.for_quantity = for_quantity
			job_card.append(
				"time_logs",
				{
					"from_time": add_to_date("2024-03-01 08:00:00", hours=index),
					"to_time": add_to_date("2024-03-01 08:00:00", hours=index, minutes=30),
					"completed_qty": completed_qty,
				},
			)
			job_card.save()
			job_card.submit()

		block = self.make_second_operation_schedule_block(work_order)
		self.assertEqual(filter_covered_schedule_rows([block]), [])

	def test_schedule_block_is_covered_after_total_upstream_process_loss(self):
		from erpnext.manufacturing.scheduling.loaders import filter_covered_schedule_rows

		work_order = self.make_two_operation_work_order(qty=10)
		frappe.delete_doc("Job Card", self.lose_first_operation(work_order))

		block = self.make_second_operation_schedule_block(work_order)
		self.assertEqual(filter_covered_schedule_rows([block]), [])

	def test_schedule_block_is_not_covered_by_job_cards_of_another_work_order(self):
		from erpnext.manufacturing.scheduling.loaders import filter_covered_schedule_rows

		lost_work_order = self.make_two_operation_work_order(qty=10)
		frappe.db.set_value("Job Card", self.lose_first_operation(lost_work_order), "total_time_in_mins", 30)
		pending_work_order = self.make_two_operation_work_order(qty=10)
		frappe.db.delete("Job Card", {"work_order": pending_work_order.name})

		self.make_second_operation_schedule_block(lost_work_order)
		block = self.make_second_operation_schedule_block(pending_work_order)
		self.assertEqual(filter_covered_schedule_rows([block]), [block])

	def lose_first_operation(self, work_order):
		"""Submits the first job card with its full qty lost; returns the second job card."""
		first, second = frappe.get_all(
			"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
		)
		job_card = frappe.get_doc("Job Card", first)
		job_card.append(
			"time_logs",
			{"from_time": "2024-03-01 08:00:00", "to_time": "2024-03-01 08:30:00", "completed_qty": 0},
		)
		job_card.process_loss_qty = work_order.qty
		job_card.save()
		job_card.submit()
		return second

	def make_second_operation_schedule_block(self, work_order):
		work_order.db_set({"production_plan": "Test Loss Plan", "production_plan_item": "Test Loss Plan Row"})
		return frappe._dict(
			production_plan="Test Loss Plan",
			plan_row="Test Loss Plan Row",
			operation=work_order.operations[1].operation,
		)

	def test_upstream_process_loss_in_manufacturing(self):
		for upstream_qty, upstream_output, downstream_qty, downstream_output, manufacture_entries in (
			(100, 95, 95, 95, [(100, 5, 95)]),
			(100, 95, 95, 90, [(50, 10, 40), (50, 0, 50)]),
			(50, 45, 45, 45, [(50, 5, 45)]),
		):
			with self.subTest(
				upstream_qty=upstream_qty, downstream_qty=downstream_qty, output=downstream_output
			):
				work_order = self.make_two_operation_work_order(qty=100)
				job_cards = frappe.get_all(
					"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
				)
				for index, (for_quantity, completed_qty) in enumerate(
					((upstream_qty, upstream_output), (downstream_qty, downstream_output))
				):
					job_card = frappe.get_doc("Job Card", job_cards[index])
					job_card.for_quantity = for_quantity
					job_card.append(
						"time_logs",
						{
							"from_time": add_to_date("2024-03-01 08:00:00", hours=index),
							"to_time": add_to_date("2024-03-01 08:00:00", hours=index, minutes=30),
							"completed_qty": completed_qty,
						},
					)
					job_card.save()
					job_card.submit()

				work_order.reload()
				self.assertEqual(
					[row.status for row in work_order.operations],
					["Completed" if upstream_qty == 100 else "Work in Progress"] * 2,
				)
				self.assertEqual(work_order.show_create_job_card_button(), upstream_qty < 100)
				if upstream_qty == 100:
					# Simulate the stored operation status of an existing work order after upgrading.
					work_order.operations[1].db_set("status", "Work in Progress")
					work_order = frappe.get_doc("Work Order", work_order.name)
					work_order.run_method("onload")
					work_order.expected_delivery_date = add_to_date(today(), days=1)
					work_order.save()
					self.assertEqual(
						str(work_order.reload().expected_delivery_date), add_to_date(today(), days=1)
					)
					self.assertEqual(work_order.operations[1].status, "Work in Progress")

				frappe.get_doc("BOM", work_order.bom_no).db_set("process_loss_percentage", 10)
				entries = []
				for qty, loss, finished_qty in manufacture_entries:
					stock_entry = frappe.get_doc(
						make_stock_entry_for_work_order(work_order.name, "Manufacture", qty)
					)
					stock_entry.submit()
					self.assertEqual(stock_entry.process_loss_qty, loss)
					self.assertEqual(
						sum(row.qty for row in stock_entry.items if row.is_finished_item), finished_qty
					)
					ledger = frappe.db.get_value(
						"Stock Ledger Entry",
						{
							"voucher_no": stock_entry.name,
							"item_code": work_order.production_item,
							"is_cancelled": 0,
						},
						["actual_qty", "stock_value_difference"],
						as_dict=True,
					)
					self.assertEqual(ledger.actual_qty, finished_qty)
					self.assertEqual(ledger.stock_value_difference, qty * 200)
					entries.append(stock_entry)

				if upstream_qty < 100:
					extra_entry = frappe.get_doc(
						make_stock_entry_for_work_order(work_order.name, "Manufacture", 5)
					)
					self.assertRaises(OperationsNotCompleteError, extra_entry.submit)
				else:
					self.assertEqual(work_order.reload().status, "Completed")

				work_order.reload()
				self.assertEqual(work_order.produced_qty, downstream_output)
				self.assertEqual(work_order.process_loss_qty, sum(row[1] for row in manufacture_entries))
				self.assertEqual(
					frappe.db.count("Stock Entry", {"work_order": work_order.name, "docstatus": 1}),
					len(entries),
				)
				for entry in reversed(entries):
					entry.cancel()
				self.assertEqual(work_order.reload().produced_qty, 0)
				self.assertEqual(work_order.process_loss_qty, 0)
				for name in reversed(job_cards):
					frappe.get_doc("Job Card", name).cancel()
				self.assertTrue(all(row.status == "Pending" for row in work_order.reload().operations))

	def test_job_card_input_limited_to_previous_operation_output(self):
		work_order = self.make_two_operation_work_order(qty=100)
		first, second = (
			frappe.get_doc("Job Card", name)
			for name in frappe.get_all(
				"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
			)
		)
		for index, job_card in enumerate((first, second)):
			job_card.append(
				"time_logs",
				{
					"from_time": add_to_date("2024-04-10 08:00:00", hours=index),
					"to_time": add_to_date("2024-04-10 08:00:00", hours=index, minutes=30),
					"completed_qty": 95,
				},
			)
			job_card.save()
			if job_card is first:
				job_card.submit()

		second.time_logs[0].completed_qty = 90
		second.save()
		self.assertEqual(second.process_loss_qty, 10)

		# 5 of it was already lost by the first operation
		second.submit()
		self.assertEqual((second.for_quantity, second.process_loss_qty), (95, 5))

		# A later card without loss can't use the qty already lost.
		make_job_card(
			work_order.name,
			[
				{
					"name": second.operation_id,
					"operation": second.operation,
					"sequence_id": second.sequence_id,
					"qty": 5,
					"pending_qty": 5,
				}
			],
		)
		extra = frappe.get_last_doc("Job Card", {"work_order": work_order.name})
		extra.append(
			"time_logs",
			{
				"from_time": "2024-04-10 10:00:00",
				"to_time": "2024-04-10 10:30:00",
				"completed_qty": 5,
			},
		)
		self.assertRaises(OperationSequenceError, extra.submit)

	def test_job_card_keeps_qty_still_to_come_from_previous_operation(self):
		work_order = self.make_two_operation_work_order(qty=10)
		first, second = (
			frappe.get_doc("Job Card", name)
			for name in frappe.get_all(
				"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
			)
		)
		for index, (job_card, completed_qty) in enumerate(((first, 5), (second, 4))):
			job_card.append(
				"time_logs",
				{
					"from_time": add_to_date("2024-04-10 08:00:00", hours=index),
					"to_time": add_to_date("2024-04-10 08:00:00", hours=index, minutes=30),
					"completed_qty": completed_qty,
				},
			)
		first.pending_qty = 5
		first.save()
		first.submit()

		# the first operation still has 5 to make, so they aren't its loss
		second.save()
		self.assertEqual(second.process_loss_qty, 6)
		self.assertRaises(OperationSequenceError, second.submit)

	def test_max_completable_qty_excludes_process_loss_of_operation(self):
		work_order = self.make_two_operation_work_order(qty=100)
		first, second = (
			frappe.get_doc("Job Card", name)
			for name in frappe.get_all(
				"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
			)
		)
		for index, (job_card, for_quantity, completed_qty) in enumerate(((first, 100, 95), (second, 50, 45))):
			job_card.for_quantity = for_quantity
			job_card.append(
				"time_logs",
				{
					"from_time": add_to_date("2024-04-10 08:00:00", hours=index),
					"to_time": add_to_date("2024-04-10 08:00:00", hours=index, minutes=30),
					"completed_qty": completed_qty,
				},
			)
			job_card.save()
			job_card.submit()

		make_job_card(
			work_order.name,
			[
				{
					"name": second.operation_id,
					"operation": second.operation,
					"sequence_id": second.sequence_id,
					"qty": 50,
					"pending_qty": 50,
				}
			],
		)
		extra = frappe.get_last_doc("Job Card", {"work_order": work_order.name})
		self.assertEqual(extra.get_max_completable_qty(), 45)

	def complete_second_operation_and_finish(self, wo_doc, job_card):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		jc2 = frappe.get_doc("Job Card", job_card)
		jc2.time_logs[0].completed_qty = 7
		jc2.time_logs[0].to_time = add_to_date(now(), minutes=70)
		jc2.for_quantity = 8
		jc2.save()
		self.assertEqual(jc2.process_loss_qty, 1)
		jc2.submit()

		se = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 10))
		se.submit()

		self.assertEqual(se.process_loss_qty, 3)
		fg_qty = sum(d.qty for d in se.items if d.is_finished_item)
		self.assertEqual(flt(fg_qty), 7)

		wo_doc.reload()
		self.assertEqual(wo_doc.produced_qty, 7)
		self.assertEqual(wo_doc.process_loss_qty, 3)
		self.assertEqual(wo_doc.status, "Completed")

	def get_first_job_card(self, work_order):
		return frappe.get_doc(
			"Job Card",
			frappe.get_all(
				"Job Card",
				filters={"work_order": work_order},
				order_by="sequence_id, creation",
				limit=1,
				pluck="name",
			)[0],
		)

	def test_stock_uom_is_set_from_the_produced_item(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=5)

		job_card = self.get_first_job_card(work_order.name)
		item_code = job_card.finished_good or job_card.production_item

		self.assertEqual(job_card.stock_uom, frappe.db.get_value("Item", item_code, "stock_uom"))

	def test_completion_with_end_time_and_no_open_time_log(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=5)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00", "to_time": "2024-03-01 09:00:00"})
		job_card.save()

		job_card.complete_job_card(
			qty=job_card.for_quantity,
			for_quantity=job_card.for_quantity,
			pending_qty=0,
			process_loss_qty=0,
			end_time="2024-03-01 10:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.total_completed_qty), flt(job_card.for_quantity))
		self.assertEqual(flt(job_card.time_logs[-1].completed_qty), flt(job_card.for_quantity))

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"enforce_time_logs": 0})
	def test_completion_with_end_time_and_time_log_without_times(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=5)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {})
		job_card.save()

		job_card.complete_job_card(
			qty=job_card.for_quantity,
			for_quantity=job_card.for_quantity,
			pending_qty=0,
			process_loss_qty=0,
			end_time="2024-03-01 10:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.total_completed_qty), flt(job_card.for_quantity))

	def test_second_completion_with_end_time_keeps_earlier_cycle_qty(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=5)

		job_card = self.get_first_job_card(work_order.name)
		job_card.start_timer(start_time="2032-05-04 08:00:00")
		job_card.reload()
		job_card.complete_job_card(
			qty=2, for_quantity=5, pending_qty=3, process_loss_qty=0, end_time="2032-05-04 09:00:00"
		)
		job_card.reload()

		# no time log is open for the second cycle
		job_card.complete_job_card(
			qty=3, for_quantity=3, pending_qty=0, process_loss_qty=0, end_time="2032-05-04 10:00:00"
		)
		job_card.reload()

		self.assertEqual(flt(job_card.total_completed_qty), 5)
		self.assertEqual(flt(job_card.process_loss_qty), 0)

	def test_completion_qty_reduces_for_quantity_without_process_loss(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=5)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00"})
		job_card.save()

		job_card.complete_job_card(
			qty=3,
			for_quantity=3,
			pending_qty=0,
			process_loss_qty=0,
			end_time="2024-03-01 09:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.for_quantity), 3)
		self.assertEqual(flt(job_card.total_completed_qty), 3)
		self.assertEqual(flt(job_card.process_loss_qty), 0)

	def test_completion_allows_zero_completed_qty(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=5)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00"})
		job_card.save()

		job_card.complete_job_card(
			qty=0,
			for_quantity=5,
			pending_qty=0,
			process_loss_qty=5,
			end_time="2024-03-01 09:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.total_completed_qty), 0)
		self.assertEqual(flt(job_card.process_loss_qty), 5)

		job_card.submit()
		self.assertEqual(job_card.docstatus, 1)

	def test_completion_overwrites_existing_completed_qty_with_zero(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=5)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00", "completed_qty": 5})

		job_card.complete_job_card(
			qty=0,
			for_quantity=5,
			pending_qty=0,
			process_loss_qty=5,
			end_time="2024-03-01 09:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.total_completed_qty), 0)
		self.assertEqual(flt(job_card.process_loss_qty), 5)
		self.assertEqual(flt(job_card.time_logs[0].completed_qty), 0)

		job_card.submit()
		self.assertEqual(job_card.docstatus, 1)

	def complete_overproduction_job_card(self, work_order, completed_qty, pending_qty=0, process_loss_qty=0):
		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00"})
		job_card.save()
		job_card.complete_job_card(
			qty=completed_qty,
			for_quantity=job_card.for_quantity,
			pending_qty=pending_qty,
			process_loss_qty=process_loss_qty,
			end_time="2024-03-01 09:00:00",
		)
		job_card.reload()
		return job_card

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 30}
	)
	def test_completion_within_overproduction_keeps_qty_to_manufacture(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=7)
		job_card = self.complete_overproduction_job_card(work_order, 9.1)
		job_card.submit()

		self.assertEqual(flt(job_card.for_quantity), 7)
		self.assertEqual(flt(job_card.total_completed_qty), 9.1)
		self.assertEqual(flt(job_card.process_loss_qty), 0)
		operation = frappe.get_doc("Work Order Operation", job_card.operation_id)
		self.assertEqual(flt(operation.completed_qty), 9.1)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 30}
	)
	def test_completion_past_overproduction_is_blocked(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=7)

		with self.assertRaisesRegex(frappe.ValidationError, "can be up to <strong>9.1"):
			self.complete_overproduction_job_card(work_order, 9.2)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append(
			"time_logs",
			{"from_time": "2024-03-01 08:00:00", "to_time": "2024-03-01 09:00:00", "completed_qty": 9.2},
		)
		job_card.save()
		with self.assertRaisesRegex(frappe.ValidationError, "must add up to the Qty to Manufacture"):
			job_card.submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 30}
	)
	def test_overproduction_is_blocked_with_pending_qty(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=7)

		with self.assertRaisesRegex(frappe.ValidationError, "must add up to the Qty to Manufacture"):
			self.complete_overproduction_job_card(work_order, 8, pending_qty=1)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 30}
	)
	def test_overproduction_is_blocked_with_process_loss(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=7)

		for completed_qty, process_loss_qty in ((8, 1), (6, 2)):
			with self.assertRaisesRegex(frappe.ValidationError, "no Process Loss Qty"):
				self.complete_overproduction_job_card(
					work_order, completed_qty, process_loss_qty=process_loss_qty
				)

		job_card = self.get_first_job_card(work_order.name)
		self.assertEqual(flt(job_card.total_completed_qty), 0)
		self.assertEqual(flt(job_card.process_loss_qty), 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 0}
	)
	def test_completion_past_qty_to_manufacture_is_blocked_without_overproduction(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=7)

		with self.assertRaisesRegex(frappe.ValidationError, "must add up to the Qty to Manufacture"):
			self.complete_overproduction_job_card(work_order, 8)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 30}
	)
	def test_overproduction_over_two_completion_cycles(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=7)
		job_card = self.complete_overproduction_job_card(work_order, 4, pending_qty=3)

		job_card.complete_job_card(
			qty=5.1, for_quantity=3, pending_qty=0, process_loss_qty=0, end_time="2024-03-01 10:00:00"
		)
		job_card.reload()
		job_card.submit()

		self.assertEqual(flt(job_card.for_quantity), 7)
		self.assertEqual(flt(job_card.total_completed_qty), 9.1)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 30}
	)
	def test_overproduction_is_blocked_for_semi_finished_goods_job_card(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=7)
		work_order.db_set("track_semi_finished_goods", 1)

		with self.assertRaisesRegex(frappe.ValidationError, "must add up to the Qty to Manufacture"):
			self.complete_overproduction_job_card(work_order, 8)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 30}
	)
	def test_overproduction_of_operation_is_capped_across_job_cards(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=7)
		first_job_card = self.complete_overproduction_job_card(work_order, 9.1)
		first_job_card.submit()

		operation = next(row for row in work_order.operations if row.name == first_job_card.operation_id)
		make_job_card(
			work_order.name,
			[{"name": operation.name, "operation": operation.operation, "qty": 2.1, "pending_qty": 2.1}],
		)
		job_card = frappe.get_last_doc(
			"Job Card", {"operation_id": first_job_card.operation_id, "docstatus": 0}
		)
		job_card.append(
			"time_logs",
			{"from_time": "2024-03-02 08:00:00", "to_time": "2024-03-02 09:00:00", "completed_qty": 2.1},
		)
		job_card.save()

		with self.assertRaisesRegex(frappe.ValidationError, "Completed Qty cannot be greater"):
			job_card.submit()

	def submit_operation_job_cards(self, work_order, completed_qtys):
		job_cards = frappe.get_all(
			"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
		)
		for index, completed_qty in enumerate(completed_qtys):
			job_card = frappe.get_doc("Job Card", job_cards[index])
			job_card.append(
				"time_logs",
				{
					"from_time": add_to_date("2024-03-01 08:00:00", hours=index),
					"to_time": add_to_date("2024-03-01 08:00:00", hours=index, minutes=30),
					"completed_qty": completed_qty,
				},
			)
			job_card.save()
			job_card.submit()

	def make_overproduction_manufacture_entry(self, work_order, qty):
		for item in frappe.get_all(
			"Work Order Item", {"parent": work_order.name}, ["item_code", "source_warehouse"]
		):
			make_stock_entry(item_code=item.item_code, target=item.source_warehouse, qty=qty, basic_rate=100)

		return frappe.get_doc(make_stock_entry_for_work_order(work_order.name, "Manufacture", qty))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 50}
	)
	def test_overproduction_flows_through_all_operations(self):
		work_order = self.make_two_operation_work_order(qty=10)
		self.submit_operation_job_cards(work_order, [15, 15])

		work_order.reload()
		self.assertEqual([flt(row.completed_qty) for row in work_order.operations], [15, 15])
		self.assertEqual({row.status for row in work_order.operations}, {"Completed"})

		self.make_overproduction_manufacture_entry(work_order, 15).submit()
		work_order.reload()
		self.assertEqual(flt(work_order.produced_qty), 15)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 50}
	)
	def test_later_operation_cannot_overproduce_past_earlier_operation(self):
		work_order = self.make_two_operation_work_order(qty=10)

		with self.assertRaisesRegex(frappe.ValidationError, "cannot be greater than the completed quantity"):
			self.submit_operation_job_cards(work_order, [10, 15])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 50}
	)
	def test_earlier_operation_overproduction_with_later_operation_at_qty(self):
		work_order = self.make_two_operation_work_order(qty=10)
		self.submit_operation_job_cards(work_order, [15, 10])

		work_order.reload()
		self.assertEqual([flt(row.completed_qty) for row in work_order.operations], [15, 10])
		self.make_overproduction_manufacture_entry(work_order, 10).submit()

	def test_completion_qty_keeps_for_quantity_across_cycles(self):
		work_order = make_wo_order_test_record(item="_Test FG Item 2", qty=5)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {"from_time": "2024-03-02 08:00:00"})
		job_card.save()

		job_card.complete_job_card(
			qty=3,
			for_quantity=5,
			pending_qty=2,
			process_loss_qty=0,
			end_time="2024-03-02 09:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.for_quantity), 5)
		self.assertEqual(flt(job_card.pending_qty), 2)
		self.assertEqual(flt(job_card.process_loss_qty), 0)

		job_card.append("time_logs", {"from_time": "2024-03-02 10:00:00"})
		job_card.save()

		job_card.complete_job_card(
			qty=2,
			for_quantity=2,
			pending_qty=0,
			process_loss_qty=0,
			end_time="2024-03-02 11:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.for_quantity), 5)
		self.assertEqual(flt(job_card.total_completed_qty), 5)
		self.assertEqual(flt(job_card.process_loss_qty), 0)

	def test_completion_keeps_process_loss_across_cycles(self):
		work_order = self.make_two_operation_work_order(qty=10)
		first, second = (
			frappe.get_doc("Job Card", name)
			for name in frappe.get_all(
				"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
			)
		)

		first.append("time_logs", {"from_time": "2024-03-03 08:00:00"})
		first.save()
		first.complete_job_card(
			qty=4,
			for_quantity=10,
			pending_qty=5,
			process_loss_qty=1,
			end_time="2024-03-03 09:00:00",
		)

		first.reload()
		self.assertEqual(flt(first.for_quantity), 10)
		self.assertEqual(flt(first.total_completed_qty), 4)
		self.assertEqual(flt(first.process_loss_qty), 1)
		self.assertEqual(flt(first.pending_qty), 5)

		# The second cycle takes up the pending qty and adds its own loss to the first cycle's.
		first.append("time_logs", {"from_time": "2024-03-03 10:00:00"})
		first.save()
		first.complete_job_card(
			qty=4,
			for_quantity=5,
			pending_qty=0,
			process_loss_qty=1,
			end_time="2024-03-03 11:00:00",
		)

		first.reload()
		self.assertEqual(flt(first.for_quantity), 10)
		self.assertEqual(flt(first.total_completed_qty), 8)
		self.assertEqual(flt(first.process_loss_qty), 2)
		self.assertEqual(flt(first.pending_qty), 0)

		first.submit()
		operation = frappe.db.get_value(
			"Work Order Operation",
			first.operation_id,
			["completed_qty", "process_loss_qty", "pending_qty"],
			as_dict=True,
		)
		self.assertEqual(flt(operation.completed_qty), 8)
		self.assertEqual(flt(operation.process_loss_qty), 2)
		self.assertEqual(flt(operation.pending_qty), 0)

		second.append("time_logs", {"from_time": "2024-03-03 12:00:00"})
		second.save()
		second.complete_job_card(
			qty=8,
			for_quantity=8,
			pending_qty=0,
			process_loss_qty=0,
			end_time="2024-03-03 13:00:00",
		)
		second.reload()
		second.submit()

		# The manufacture entry for the full order qty books the loss and closes the order.
		stock_entry = frappe.get_doc(make_stock_entry_for_work_order(work_order.name, "Manufacture", 10))
		stock_entry.submit()
		self.assertEqual(flt(stock_entry.process_loss_qty), 2)
		self.assertEqual(sum(row.qty for row in stock_entry.items if row.is_finished_item), 8)

		work_order.reload()
		self.assertEqual(flt(work_order.produced_qty), 8)
		self.assertEqual(flt(work_order.process_loss_qty), 2)
		self.assertEqual(work_order.status, "Completed")

	def test_op_cost_calculation(self):
		from erpnext.manufacturing.doctype.routing.test_routing import (
			create_routing,
			setup_bom,
			setup_operations,
		)
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)
		from erpnext.manufacturing.doctype.work_order.work_order import make_job_card
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		make_workstation(workstation_name="Test Workstation Z", hour_rate_rent=240)
		operations = [
			{"operation": "Test Operation A1", "workstation": "Test Workstation Z", "time_in_mins": 30},
		]

		warehouse = create_warehouse("Test Warehouse 123 for Job Card")
		setup_operations(operations)

		item_code = "Test Job Card Process Qty Item"
		for item in [item_code, item_code + "RM 1", item_code + "RM 2"]:
			if not frappe.db.exists("Item", item):
				make_item(
					item,
					{
						"item_name": item,
						"stock_uom": "Nos",
						"is_stock_item": 1,
					},
				)

		routing_doc = create_routing(routing_name="Testing Route", operations=operations)
		bom_doc = setup_bom(
			item_code=item_code,
			routing=routing_doc.name,
			raw_materials=[item_code + "RM 1", item_code + "RM 2"],
			source_warehouse=warehouse,
			currency="INR",
		)

		for row in bom_doc.items:
			make_stock_entry(
				item_code=row.item_code,
				target=row.source_warehouse,
				qty=10,
				basic_rate=100,
			)

		wo_doc = make_wo_order_test_record(
			production_item=item_code,
			bom_no=bom_doc.name,
			qty=10,
			skip_transfer=1,
			wip_warehouse=warehouse,
			source_warehouse=warehouse,
		)

		first_job_card = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name, "sequence_id": 1},
			fields=["name"],
			order_by="sequence_id",
			limit=1,
		)[0].name

		jc = frappe.get_doc("Job Card", first_job_card)
		for _ in jc.scheduled_time_logs:
			jc.append(
				"time_logs",
				{
					"from_time": now(),
					"to_time": add_to_date(now(), minutes=1),
					"completed_qty": 4,
				},
			)
		jc.for_quantity = 4
		jc.save()
		jc.submit()

		s = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 4))
		s.submit()

		self.assertEqual(s.additional_costs[0].amount, 4)

		make_job_card(
			wo_doc.name,
			[
				{
					"name": wo_doc.operations[0].name,
					"operation": "Test Operation A1",
					"qty": 6,
					"pending_qty": 6,
				}
			],
		)

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo_doc.name})
		job_card.append(
			"time_logs",
			{
				"from_time": add_to_date(now(), hours=1),
				"to_time": add_to_date(now(), hours=1, minutes=2),
				"completed_qty": 6,
			},
		)
		job_card.for_quantity = 6
		job_card.save()
		job_card.submit()

		s = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 6))
		self.assertEqual(s.additional_costs[0].amount, 8)

	def test_co_by_product_for_sfg_flow(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation

		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 0)

		def create_bom(raw_material, finished_good, scrap_item, submit=True):
			bom = frappe.new_doc("BOM")
			bom.company = "_Test Company"
			bom.item = finished_good
			bom.quantity = 1
			bom.append("items", {"item_code": raw_material, "qty": 1})
			bom.append(
				"secondary_items",
				{
					"item_code": scrap_item,
					"qty": 1,
					"process_loss_per": 10,
					"cost_allocation_per": 5,
					"valuation_type": "% of Component Cost",
					"secondary_item_type": "Scrap",
				},
			)
			if submit:
				bom.insert()
				bom.submit()

			return bom

		rm1 = create_item("RM 1")
		shared_scrap = create_item("Shared Scrap")
		sfg = create_item("SFG 1")
		sfg_bom = create_bom(rm1.name, sfg.name, shared_scrap.name)

		rm2 = create_item("RM 2")
		fg1 = create_item("FG 1")
		scrap_extra = create_item("Scrap Extra")
		fg_bom = create_bom(rm2.name, fg1.name, shared_scrap.name, submit=False)
		fg_bom.with_operations = 1
		fg_bom.track_semi_finished_goods = 1

		operation1 = {
			"operation": "Test Operation A",
			"workstation": "_Test Workstation A",
			"finished_good": sfg.name,
			"bom_no": sfg_bom.name,
			"finished_good_qty": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
		}
		operation2 = {
			"operation": "Test Operation B",
			"workstation": "_Test Workstation A",
			"finished_good": fg1.name,
			"bom_no": fg_bom.name,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 2,
			"time_in_mins": 60,
		}

		make_workstation(operation1)
		make_operation(operation1)
		make_operation(operation2)

		fg_bom.append("operations", operation1)
		fg_bom.append("operations", operation2)
		fg_bom.append("items", {"item_code": sfg.name, "qty": 1, "uom": "Nos", "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.save()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg1.name,
			qty=10,
			source_warehouse="Stores - _TC",
			fg_warehouse="Finished Goods - _TC",
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)

		work_order.operations[0].time_in_mins = 60
		work_order.operations[1].time_in_mins = 60
		work_order.save()
		work_order.submit()

		job_card = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "Test Operation A"}, "name"
			),
		)
		job_card.append(
			"time_logs",
			{
				"from_time": "2009-01-01 12:06:25",
				"to_time": "2009-01-01 12:37:25",
				"completed_qty": job_card.for_quantity,
			},
		)
		job_card.append(
			"secondary_items",
			{"item_code": scrap_extra.name, "stock_qty": 5, "secondary_item_type": "Co-Product"},
		)
		job_card.submit()

		for row in sfg_bom.items:
			make_stock_entry(
				item_code=row.item_code,
				target="Stores - _TC",
				qty=10,
				basic_rate=100,
			)

		manufacturing_entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		manufacturing_entry.submit()

		self.assertEqual(manufacturing_entry.items[2].item_code, shared_scrap.name)
		self.assertEqual(manufacturing_entry.items[2].qty, 9)
		self.assertEqual(flt(manufacturing_entry.items[2].basic_rate, 3), 5.556)
		self.assertEqual(manufacturing_entry.items[3].item_code, scrap_extra.name)
		self.assertEqual(manufacturing_entry.items[3].secondary_item_type, "Co-Product")
		self.assertEqual(manufacturing_entry.items[3].qty, 5)
		self.assertEqual(manufacturing_entry.items[3].basic_rate, 0)

		job_card = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "Test Operation B"}, "name"
			),
		)
		job_card.append(
			"time_logs",
			{
				"from_time": "2009-02-01 12:06:25",
				"to_time": "2009-02-01 12:37:25",
				"completed_qty": job_card.for_quantity,
			},
		)
		job_card.submit()

		for row in fg_bom.items:
			if row.item_code == sfg.name:
				continue

			make_stock_entry(
				item_code=row.item_code,
				target="Stores - _TC",
				qty=10,
				basic_rate=100,
			)

		manufacturing_entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		manufacturing_entry.submit()

		sfg_row = next(row for row in manufacturing_entry.items if row.item_code == sfg.name)
		self.assertEqual(flt(sfg_row.basic_rate, 3), 95.0)

		self.assertEqual(manufacturing_entry.items[2].item_code, shared_scrap.name)
		self.assertEqual(manufacturing_entry.items[2].qty, 9)
		self.assertEqual(flt(manufacturing_entry.items[2].basic_rate, 3), 5.278)

	def test_semi_fg_produced_qty_across_split_job_cards(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.work_order.mapper import make_job_card
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Split JC RM 1", {"is_stock_item": 1}).name
		fg = make_item("Split JC FG 1", {"is_stock_item": 1}).name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})

		operation = {
			"operation": "Split JC Op A",
			"workstation": "_Test Workstation A",
			"finished_good": fg,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		make_workstation(operation)
		make_operation(operation)
		fg_bom.append("operations", operation)
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=8,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)

		job_card = frappe.get_doc(
			"Job Card", frappe.db.get_value("Job Card", {"work_order": work_order.name}, "name")
		)
		job_card.for_quantity = 5
		job_card.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 5},
		)
		job_card.save()
		job_card.submit()
		frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item()).submit()

		work_order.reload()
		self.assertEqual(flt(work_order.produced_qty), 5)

		make_job_card(
			work_order.name,
			[
				{
					"name": work_order.operations[0].name,
					"operation": "Split JC Op A",
					"qty": 3,
					"pending_qty": 3,
					"skip_material_transfer": 1,
				}
			],
		)

		job_card = frappe.get_doc(
			"Job Card", frappe.db.get_value("Job Card", {"work_order": work_order.name, "docstatus": 0})
		)
		job_card.append(
			"time_logs",
			{
				"from_time": "2024-02-02 08:00:00",
				"to_time": "2024-02-02 09:00:00",
				"completed_qty": job_card.for_quantity,
			},
		)
		job_card.save()
		job_card.submit()
		frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item()).submit()

		work_order.reload()
		self.assertEqual(flt(work_order.produced_qty), 8)
		self.assertEqual(work_order.status, "Completed")
		self.assertEqual(
			flt(frappe.db.get_value("Work Order Operation", work_order.operations[0].name, "completed_qty")),
			8,
		)

	def test_get_items_is_refused_on_record_output_entry(self):
		work_order = self.make_semi_fg_work_order("Record Output Get Items")

		job_card = self.get_semi_fg_job_card(work_order, "Record Output Get Items Op A")
		job_card.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 5},
		)
		job_card.submit()

		entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		self.assertRaises(frappe.ValidationError, entry.get_items)

	def test_semi_fg_secondary_items_across_split_job_cards(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.work_order.mapper import make_job_card
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Split JC Scrap RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		fg = make_item("Split JC Scrap FG", {"is_stock_item": 1}).name
		scrap = make_item("Split JC Scrap", {"is_stock_item": 1, "valuation_rate": 5}).name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})
		fg_bom.append("secondary_items", {"item_code": scrap, "qty": 1, "secondary_item_type": "Scrap"})

		operation = {
			"operation": "Split JC Scrap Op",
			"workstation": "_Test Workstation A",
			"finished_good": fg,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		make_workstation(operation)
		make_operation(operation)
		fg_bom.append("operations", operation)
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=10,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)

		job_card = frappe.get_doc(
			"Job Card", frappe.db.get_value("Job Card", {"work_order": work_order.name}, "name")
		)
		job_card.for_quantity = 5
		job_card.secondary_items[0].stock_qty = 5
		job_card.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 5},
		)
		job_card.save()
		job_card.submit()
		frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item()).submit()

		make_job_card(
			work_order.name,
			[
				{
					"name": work_order.operations[0].name,
					"operation": "Split JC Scrap Op",
					"qty": 5,
					"pending_qty": 5,
					"skip_material_transfer": 1,
				}
			],
		)

		job_card = frappe.get_doc(
			"Job Card", frappe.db.get_value("Job Card", {"work_order": work_order.name, "docstatus": 0})
		)
		job_card.append(
			"time_logs",
			{"from_time": "2024-02-02 08:00:00", "to_time": "2024-02-02 09:00:00", "completed_qty": 5},
		)
		job_card.save()
		job_card.submit()

		stock_entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		scrap_qty = sum(row.qty for row in stock_entry.items if row.item_code == scrap)
		self.assertEqual(scrap_qty, 5)

	def test_batch_split_operation_creates_child_batches(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
			get_batch_from_bundle,
		)

		original_value = frappe.db.get_single_value(
			"Stock Settings", "auto_create_serial_and_batch_bundle_for_outward"
		)
		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 1)
		self.addCleanup(
			frappe.db.set_single_value,
			"Stock Settings",
			"auto_create_serial_and_batch_bundle_for_outward",
			original_value,
		)

		warehouse = "Stores - _TC"
		rm = make_item(
			"Batch Split Rod KG",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BS-ROD-KG-.####",
			},
		).name
		fg = make_item(
			"Batch Split Rod PC",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BS-ROD-PC-.####",
			},
		).name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})

		operation = {
			"operation": "Batch Split Op A",
			"workstation": "_Test Workstation A",
			"finished_good": fg,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
			"batch_split": 1,
			"weight_per_piece": 10,
		}
		make_workstation(operation)
		make_operation(operation)
		fg_bom.append("operations", operation)
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=50,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.save()
		work_order.submit()

		self.assertEqual(work_order.operations[0].batch_split, 1)
		self.assertEqual(flt(work_order.operations[0].weight_per_piece), 10.0)

		source_entry = make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)
		parent_batch = get_batch_from_bundle(source_entry.items[0].serial_and_batch_bundle)

		job_card = frappe.get_doc(
			"Job Card", frappe.db.get_value("Job Card", {"work_order": work_order.name}, "name")
		)
		self.assertEqual(job_card.batch_split, 1)

		job_card.append(
			"time_logs",
			{"from_time": "2024-03-01 08:00:00", "to_time": "2024-03-01 09:00:00", "completed_qty": 50},
		)
		job_card.save()
		job_card.submit()

		manufacture_entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		manufacture_entry.submit()

		rm_row = next(row for row in manufacture_entry.items if row.item_code == rm)
		self.assertEqual(flt(rm_row.transfer_qty), 50.0)

		fg_row = next(row for row in manufacture_entry.items if row.item_code == fg)
		self.assertEqual(flt(fg_row.transfer_qty), 50.0)

		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": fg_row.serial_and_batch_bundle},
			fields=["batch_no", "qty"],
		)

		self.assertEqual(len(entries), 5)
		for entry in entries:
			self.assertEqual(flt(entry.qty), 10.0)
			self.assertTrue(frappe.db.get_value("Batch", entry.batch_no, "batch_id").startswith("BS-ROD-PC-"))
			self.assertEqual(frappe.db.get_value("Batch", entry.batch_no, "parent_batch"), parent_batch)

		manufacture_entry.reload()
		manufacture_entry.cancel()

		for entry in entries:
			self.assertTrue(frappe.db.exists("Batch", entry.batch_no))

		self.assertTrue(frappe.db.exists("Batch", parent_batch))

	def test_semi_fg_pending_qty_is_left_to_another_job_card(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Pending Qty RM 1", {"is_stock_item": 1}).name
		fg = make_item("Pending Qty FG 1", {"is_stock_item": 1}).name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})

		operation = {
			"operation": "Pending Qty Op A",
			"workstation": "_Test Workstation A",
			"finished_good": fg,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}

		make_workstation(operation)
		make_operation(operation)
		fg_bom.append("operations", operation)
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {"from_time": "2024-04-01 08:00:00"})
		job_card.save()

		job_card.complete_job_card(
			qty=2,
			for_quantity=5,
			pending_qty=3,
			process_loss_qty=0,
			end_time="2024-04-01 09:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.for_quantity), 5)
		self.assertEqual(flt(job_card.pending_qty), 3)
		self.assertEqual(flt(job_card.process_loss_qty), 0)

		job_card.submit()
		self.assertEqual(job_card.status, "To Manufacture")

		manufacturing_entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		finished_item = next(row for row in manufacturing_entry.items if row.is_finished_item)
		self.assertEqual(flt(finished_item.qty), 2)
		raw_material = next(row for row in manufacturing_entry.items if row.item_code == rm)
		self.assertEqual(flt(raw_material.qty), 2)
		manufacturing_entry.submit()

		job_card.reload()
		self.assertEqual(flt(job_card.manufactured_qty), 2)
		self.assertEqual(job_card.status, "Completed")

		make_job_card(
			work_order.name,
			[
				{
					"name": work_order.operations[0].name,
					"operation": "Pending Qty Op A",
					"qty": 3,
					"pending_qty": 3,
				}
			],
		)
		follow_up_job_card = frappe.get_last_doc(
			"Job Card", {"work_order": work_order.name, "operation_id": work_order.operations[0].name}
		)
		self.assertEqual(flt(follow_up_job_card.for_quantity), 3)

	def test_semi_fg_process_loss_rolls_up_to_work_order(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Process Loss Rollup RM 1", {"is_stock_item": 1}).name
		fg = make_item("Process Loss Rollup FG 1", {"is_stock_item": 1}).name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})

		operation = {
			"operation": "Process Loss Rollup Op A",
			"workstation": "_Test Workstation A",
			"finished_good": fg,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}

		make_workstation(operation)
		make_operation(operation)
		fg_bom.append("operations", operation)
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=10,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {"from_time": "2024-05-01 08:00:00"})
		job_card.save()

		job_card.complete_job_card(
			qty=8,
			for_quantity=10,
			pending_qty=0,
			process_loss_qty=2,
			end_time="2024-05-01 09:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.process_loss_qty), 2)

		job_card.submit()
		frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item()).submit()

		self.assertEqual(
			flt(
				frappe.db.get_value("Work Order Operation", work_order.operations[0].name, "process_loss_qty")
			),
			2,
		)

		work_order.reload()
		self.assertEqual(flt(work_order.produced_qty), 8)
		self.assertEqual(flt(work_order.process_loss_qty), 2)
		self.assertEqual(work_order.status, "Completed")

	def test_semi_fg_process_loss_of_an_intermediate_operation_rolls_up_to_work_order(self):
		"""Loss booked by an earlier operation shrinks what the final operation can produce,
		so it has to show up on the work order even though the final operation loses nothing."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Intermediate Loss RM 1", {"is_stock_item": 1}).name
		sfg = make_item("Intermediate Loss SFG 1", {"is_stock_item": 1}).name
		fg = make_item("Intermediate Loss FG 1", {"is_stock_item": 1}).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)

		operations = [
			{
				"operation": "Intermediate Loss Op A",
				"finished_good": sfg,
				"bom_no": sfg_bom.name,
				"sequence_id": 1,
			},
			{
				"operation": "Intermediate Loss Op B",
				"finished_good": fg,
				"is_final_finished_good": 1,
				"sequence_id": 2,
			},
		]

		for row in operations:
			row.update(
				{
					"workstation": "_Test Workstation A",
					"finished_good_qty": 1,
					"time_in_mins": 60,
					"source_warehouse": warehouse,
					"fg_warehouse": warehouse,
					"skip_material_transfer": 1,
				}
			)
			make_workstation(row)
			make_operation(row)
			fg_bom.append("operations", row)

		fg_bom.append("items", {"item_code": sfg, "qty": 1, "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=10,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		for row in work_order.operations:
			row.time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)

		def get_job_card(operation):
			return frappe.get_doc(
				"Job Card",
				frappe.db.get_value(
					"Job Card",
					{"work_order": work_order.name, "operation": operation, "docstatus": 0},
					"name",
				),
			)

		jc_a = get_job_card("Intermediate Loss Op A")
		jc_a.append("time_logs", {"from_time": "2024-06-01 08:00:00"})
		jc_a.save()
		jc_a.complete_job_card(
			qty=8, for_quantity=10, pending_qty=0, process_loss_qty=2, end_time="2024-06-01 09:00:00"
		)
		jc_a.reload()
		jc_a.submit()
		frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item()).submit()

		work_order.reload()
		self.assertEqual(flt(work_order.process_loss_qty), 2)

		# Operation A handed over only 8 units, so the final operation works on 8.
		jc_b = get_job_card("Intermediate Loss Op B")
		jc_b.for_quantity = 8
		for row in jc_b.items:
			row.required_qty = 8
		jc_b.append(
			"time_logs",
			{"from_time": "2024-06-02 08:00:00", "to_time": "2024-06-02 09:00:00", "completed_qty": 8},
		)
		jc_b.save()
		jc_b.submit()
		frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item()).submit()

		work_order.reload()
		self.assertEqual(flt(work_order.produced_qty), 8)
		self.assertEqual(flt(work_order.process_loss_qty), 2)
		self.assertEqual(work_order.status, "Completed")

	def test_semi_fg_sequence_needs_previous_operations_manufactured(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm1 = make_item("Sequence Check RM 1", {"is_stock_item": 1}).name
		rm2 = make_item("Sequence Check RM 2", {"is_stock_item": 1}).name
		sfg1 = make_item("Sequence Check SFG 1", {"is_stock_item": 1}).name
		sfg2 = make_item("Sequence Check SFG 2", {"is_stock_item": 1}).name
		fg = make_item("Sequence Check FG 1", {"is_stock_item": 1}).name

		semi_fg_boms = {}
		for semi_fg_item, raw_material in ((sfg1, rm1), (sfg2, rm2)):
			bom = frappe.new_doc("BOM", company="_Test Company", item=semi_fg_item, quantity=1)
			bom.append("items", {"item_code": raw_material, "qty": 1})
			bom.insert()
			bom.submit()
			semi_fg_boms[semi_fg_item] = bom.name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)

		operations = [
			{
				"operation": "Sequence Check Op A",
				"finished_good": sfg1,
				"bom_no": semi_fg_boms[sfg1],
				"sequence_id": 1,
			},
			{
				"operation": "Sequence Check Op B",
				"finished_good": sfg2,
				"bom_no": semi_fg_boms[sfg2],
				"sequence_id": 1,
			},
			{
				"operation": "Sequence Check Op C",
				"finished_good": fg,
				"is_final_finished_good": 1,
				"sequence_id": 2,
			},
		]

		for row in operations:
			row.update(
				{
					"workstation": "_Test Workstation A",
					"finished_good_qty": 1,
					"time_in_mins": 60,
					"source_warehouse": warehouse,
					"fg_warehouse": warehouse,
					"skip_material_transfer": 1,
				}
			)

			make_workstation(row)
			make_operation(row)
			fg_bom.append("operations", row)

		fg_bom.append("items", {"item_code": sfg1, "qty": 1, "operation_row_id": 3})
		fg_bom.append("items", {"item_code": sfg2, "qty": 1, "operation_row_id": 3})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)

		for row in work_order.operations:
			row.time_in_mins = 60

		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm1, target=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item_code=rm2, target=warehouse, qty=10, basic_rate=100)

		def get_job_card(operation):
			return frappe.get_doc(
				"Job Card",
				frappe.db.get_value(
					"Job Card",
					{"work_order": work_order.name, "operation": operation, "docstatus": 0},
					"name",
				),
			)

		def add_time_log(job_card, day, qty):
			job_card.append(
				"time_logs",
				{
					"from_time": f"2024-01-{day} 08:00:00",
					"to_time": f"2024-01-{day} 09:00:00",
					"completed_qty": qty,
				},
			)

		jc_a = get_job_card("Sequence Check Op A")
		jc_a.for_quantity = 3
		add_time_log(jc_a, "01", 3)
		jc_a.submit()

		jc_b = get_job_card("Sequence Check Op B")
		add_time_log(jc_b, "02", jc_b.for_quantity)
		jc_b.submit()
		frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item()).submit()

		jc_c = get_job_card("Sequence Check Op C")
		jc_c.for_quantity = 3
		add_time_log(jc_c, "03", 3)
		self.assertRaises(OperationSequenceError, jc_c.save)

		frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item()).submit()

		jc_c.reload()
		jc_c.for_quantity = 4
		add_time_log(jc_c, "03", 4)
		self.assertRaises(OperationSequenceError, jc_c.save)

		jc_c.reload()
		jc_c.for_quantity = 3
		add_time_log(jc_c, "03", 3)
		jc_c.submit()

		self.assertEqual(jc_c.docstatus, 1)

	def test_unstarted_job_card_saves_before_previous_operations_produce(self):
		"""Allow preparation edits before the prior operation starts."""
		from erpnext.manufacturing.doctype.job_card.job_card import make_time_log
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.setup.doctype.employee.test_employee import make_employee
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Unstarted Prep RM", {"is_stock_item": 1}).name
		fg = make_item("Unstarted Prep FG", {"is_stock_item": 1}).name

		bom = frappe.new_doc("BOM", company="_Test Company", item=fg, quantity=1, with_operations=1)
		bom.append("items", {"item_code": rm, "qty": 1})
		for row in (
			{"operation": "Unstarted Prep Op A", "sequence_id": 1},
			{"operation": "Unstarted Prep Op B", "sequence_id": 2},
		):
			row.update({"workstation": "_Test Workstation A", "time_in_mins": 60})
			make_workstation(row)
			make_operation(row)
			bom.append("operations", row)
		bom.insert()
		bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.save()
		work_order.submit()

		jc_b = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card",
				{"work_order": work_order.name, "operation": "Unstarted Prep Op B", "docstatus": 0},
				"name",
			),
		)

		self.assertFalse(jc_b.time_logs)
		self.assertEqual(jc_b.total_completed_qty, 0)

		jc_b.source_warehouse = "_Test Warehouse - _TC"
		jc_b.save()
		self.assertEqual(jc_b.docstatus, 0)
		self.assertEqual(jc_b.source_warehouse, "_Test Warehouse - _TC")

		# Submit still follows the sequence, also for cards that skip the time log check.
		self.assertRaises(OperationSequenceError, jc_b.submit)
		jc_b.reload()

		employee = make_employee("prep_test@example.com", company="_Test Company")
		self.assertRaises(
			OperationSequenceError,
			make_time_log,
			{
				"job_card_id": jc_b.name,
				"from_time": "2024-01-01 08:00:00",
				"employees": [{"employee": employee}],
			},
		)

		# Start Job adds a time log and saves, so the sequence check runs.
		self.assertRaises(
			OperationSequenceError,
			jc_b.start_timer,
			start_time="2024-01-01 08:00:00",
			employees=[{"employee": employee}],
		)

	def test_semi_fg_batch_auto_pull_on_manufacture(self):
		"""Batch produced by an operation should auto-pull into the next operation's
		semi-finished consumption row (skip-transfer Manufacture entry)."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 0)
		frappe.db.set_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order", 0)
		warehouse = "Stores - _TC"

		rm1 = make_item("Auto Pull RM 1", {"is_stock_item": 1}).name
		rm2 = make_item("Auto Pull RM 2", {"is_stock_item": 1}).name
		fg1 = make_item("Auto Pull FG 1", {"is_stock_item": 1}).name
		sfg = make_item(
			"Auto Pull SFG 1",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "AP-SFG-.#####",
			},
		).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm1, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg1,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm2, "qty": 1})

		operation1 = {
			"operation": "Auto Pull Op A",
			"workstation": "_Test Workstation A",
			"finished_good": sfg,
			"bom_no": sfg_bom.name,
			"finished_good_qty": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		operation2 = {
			"operation": "Auto Pull Op B",
			"workstation": "_Test Workstation A",
			"finished_good": fg1,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 2,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}

		make_workstation(operation1)
		make_operation(operation1)
		make_operation(operation2)

		fg_bom.append("operations", operation1)
		fg_bom.append("operations", operation2)
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "uom": "Nos", "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg1,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.operations[1].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm1, target=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item_code=rm2, target=warehouse, qty=10, basic_rate=100)

		# Operation A -> produces the SFG batch
		jc_a = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "Auto Pull Op A"}, "name"
			),
		)
		jc_a.append(
			"time_logs",
			{
				"from_time": "2024-01-01 08:00:00",
				"to_time": "2024-01-01 09:00:00",
				"completed_qty": jc_a.for_quantity,
			},
		)
		jc_a.submit()
		me_a = frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item())
		me_a.submit()

		me_a.reload()
		sfg_fg_row = next(r for r in me_a.items if r.is_finished_item and r.item_code == sfg)
		self.assertTrue(sfg_fg_row.serial_and_batch_bundle)
		produced_batches = get_batches_from_bundle(sfg_fg_row.serial_and_batch_bundle)

		# Operation B -> consumes the SFG; its batch should be auto-pulled from Operation A
		jc_b = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "Auto Pull Op B"}, "name"
			),
		)
		jc_b.append(
			"time_logs",
			{
				"from_time": "2024-02-01 08:00:00",
				"to_time": "2024-02-01 09:00:00",
				"completed_qty": jc_b.for_quantity,
			},
		)
		jc_b.submit()
		me_b = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())

		sfg_consume_row = next(r for r in me_b.items if r.item_code == sfg and r.s_warehouse)
		self.assertTrue(
			sfg_consume_row.serial_and_batch_bundle,
			"Previous operation's batch was not auto-pulled into the semi-finished consumption row",
		)
		consumed_batches = get_batches_from_bundle(sfg_consume_row.serial_and_batch_bundle)
		self.assertEqual(set(consumed_batches.keys()), set(produced_batches.keys()))

	def test_manufacture_entry_process_loss_not_taken_from_previous_operation(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm1 = make_item("PL Scope RM 1", {"is_stock_item": 1}).name
		rm2 = make_item("PL Scope RM 2", {"is_stock_item": 1}).name
		sfg = make_item("PL Scope SFG 1", {"is_stock_item": 1}).name
		fg1 = make_item("PL Scope FG 1", {"is_stock_item": 1}).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm1, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg1,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		operation1 = {
			"operation": "PL Scope Op A",
			"workstation": "_Test Workstation A",
			"finished_good": sfg,
			"bom_no": sfg_bom.name,
			"finished_good_qty": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		operation2 = {
			"operation": "PL Scope Op B",
			"workstation": "_Test Workstation A",
			"finished_good": fg1,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 2,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		make_workstation(operation1)
		make_operation(operation1)
		make_operation(operation2)
		fg_bom.append("operations", operation1)
		fg_bom.append("operations", operation2)
		fg_bom.append("items", {"item_code": rm2, "qty": 1})
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg1,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
		)

		make_stock_entry(item_code=rm1, target=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item_code=rm2, target=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item_code=sfg, target=warehouse, qty=10, basic_rate=100)

		jc_a = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "PL Scope Op A"}, "name"
			),
		)
		jc_a.append(
			"time_logs",
			{"from_time": "2024-01-01 08:00:00", "to_time": "2024-01-01 09:00:00", "completed_qty": 3},
		)
		jc_a.pending_qty = 0
		jc_a.process_loss_qty = 2
		jc_a.submit()
		me_a = frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item())
		me_a.submit()
		self.assertEqual(flt(me_a.process_loss_qty), 2.0)

		jc_b = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "PL Scope Op B"}, "name"
			),
		)
		jc_b.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 3},
		)
		jc_b.pending_qty = 2
		jc_b.submit()
		me_b = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())

		# operation A's loss must not leak into operation B's entry
		self.assertEqual(flt(me_b.process_loss_qty), 0.0)
		fg_row = next(row for row in me_b.items if row.is_finished_item)
		self.assertEqual(flt(fg_row.qty), 3.0)
		me_b.submit()

	def receive_first_subcontracted_job_card(self, prefix, sfg_properties=None):
		"""A Work Order for 10 whose first operation is split into job cards of 6 (received from the
		subcontractor) and 4 (still a draft)."""
		from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry
		from erpnext.manufacturing.doctype.job_card.mapper import make_subcontracting_po
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			get_mapped_subcontracting_receipt,
		)

		warehouse = "Stores - _TC"
		rm = make_item(f"{prefix} RM", {"is_stock_item": 1}).name
		sfg = make_item(
			f"{prefix} SFG", {"is_stock_item": 1, "is_sub_contracted_item": 1, **(sfg_properties or {})}
		).name
		fg = make_item(f"{prefix} FG", {"is_stock_item": 1}).name
		service = make_item(f"{prefix} Service", {"is_stock_item": 0}).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()
		frappe.get_doc(
			{
				"doctype": "Subcontracting BOM",
				"finished_good": sfg,
				"finished_good_qty": 1,
				"service_item": service,
				"service_item_qty": 1,
				"finished_good_bom": sfg_bom.name,
				"is_active": 1,
			}
		).insert()

		common = {
			"workstation": "_Test Workstation A",
			"finished_good_qty": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		sterilization = {
			**common,
			"operation": f"{prefix} Sterilization",
			"finished_good": sfg,
			"is_subcontracted": 1,
			"bom_no": sfg_bom.name,
			"sequence_id": 1,
			"batch_size": 6,
		}
		packaging = {
			**common,
			"operation": f"{prefix} Packaging",
			"finished_good": fg,
			"is_final_finished_good": 1,
			"sequence_id": 2,
		}
		make_workstation(sterilization)
		make_operation(sterilization)
		make_operation(packaging)
		frappe.db.set_value(
			"Operation",
			sterilization["operation"],
			{"create_job_card_based_on_batch_size": 1, "batch_size": 6},
		)

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("operations", sterilization)
		fg_bom.append("operations", packaging)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=10,
			source_warehouse=warehouse,
			wip_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
		)
		make_stock_entry(item_code=rm, target=warehouse, qty=10, basic_rate=100)

		first, second = frappe.get_all(
			"Job Card",
			filters={"work_order": work_order.name, "operation": sterilization["operation"]},
			order_by="creation",
			pluck="name",
		)
		frappe.get_doc("Job Card", first).submit()

		# receive the first job card's 6 from the subcontractor
		supplier_warehouse = create_warehouse(f"{prefix} Supplier WH", company="_Test Company")
		po = frappe.get_doc(make_subcontracting_po(first))
		po.supplier = "_Test Supplier"
		po.supplier_warehouse = supplier_warehouse
		po.schedule_date = today()
		for item in po.items:
			item.schedule_date = today()
			item.qty = item.fg_item_qty = 6
		po.submit()
		sco = make_subcontracting_order(po.name)
		sco.supplier_warehouse = supplier_warehouse
		sco.submit()
		frappe.get_doc(make_rm_stock_entry(sco.name)).submit()
		get_mapped_subcontracting_receipt(sco.name, items=[{"name": sco.items[0].name, "qty": 6}]).submit()
		return work_order, second, sterilization["operation"], packaging["operation"]

	def test_subcontracted_job_card_received_qty_counts_for_later_operations(self):
		work_order, second, sterilization, packaging = self.receive_first_subcontracted_job_card(
			"Subcontracted Later Op"
		)
		self.assertEqual(
			frappe.db.get_value(
				"Work Order Operation",
				{"parent": work_order.name, "operation": sterilization},
				["completed_qty", "status"],
			),
			(6, "Work in Progress"),
		)

		packaging_job_card = self.get_semi_fg_job_card(work_order, packaging)
		packaging_job_card.for_quantity = 6
		packaging_job_card.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 6},
		)
		packaging_job_card.submit()
		frappe.get_doc(packaging_job_card.make_stock_entry_for_semi_fg_item()).submit()

		# packaging used the 6 received, so the rest of sterilization can still be submitted
		frappe.get_doc("Job Card", second).submit()
		completed_qty = frappe.db.get_value(
			"Work Order Operation",
			{"parent": work_order.name, "operation": sterilization},
			"completed_qty",
		)
		self.assertEqual(completed_qty, 6)

	def test_record_output_picks_batches_received_from_subcontractor(self):
		"""An operation made partly by a subcontractor and partly in-house feeds the next one from both."""
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		frappe.db.set_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order", 0)
		work_order, second, _sterilization, packaging = self.receive_first_subcontracted_job_card(
			"Subcontracted Batch Op",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "SBO-SFG-.#####"},
		)

		in_house = frappe.get_doc("Job Card", second)
		in_house.is_subcontracted = 0
		in_house.append(
			"time_logs",
			{"from_time": "2024-02-01 06:00:00", "to_time": "2024-02-01 07:00:00", "completed_qty": 4},
		)
		in_house.submit()
		frappe.get_doc(in_house.make_stock_entry_for_semi_fg_item()).submit()

		packaging_job_card = self.get_semi_fg_job_card(work_order, packaging)
		packaging_job_card.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 10},
		)
		packaging_job_card.submit()
		output = frappe.get_doc(packaging_job_card.make_stock_entry_for_semi_fg_item())

		consumed = next(row for row in output.items if row.s_warehouse)
		batches = get_batches_from_bundle(consumed.serial_and_batch_bundle)
		self.assertEqual(sorted(abs(qty) for qty in batches.values()), [4, 6])
		output.submit()

	def test_record_output_leaves_batches_blank_when_previous_output_is_short(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			set_previous_operation_serial_batch,
		)

		work_order, _second, _sterilization, _packaging = self.receive_first_subcontracted_job_card(
			"Subcontracted Short Op",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "SSO-SFG-.#####"},
		)
		stock_entry = frappe.new_doc("Stock Entry", company="_Test Company", work_order=work_order.name)
		stock_entry.set_posting_time = 1
		stock_entry.posting_date = today()
		stock_entry.posting_time = "23:59:59"
		for qty, is_picked in ((10, False), (6, True)):
			row = stock_entry.append(
				"items",
				{"item_code": "Subcontracted Short Op SFG", "qty": qty, "s_warehouse": "Stores - _TC"},
			)
			set_previous_operation_serial_batch(stock_entry, row)
			self.assertEqual(bool(row.serial_and_batch_bundle), is_picked)

	def test_batches_that_left_the_warehouse_are_not_picked_for_the_next_operation(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			get_previous_operation_output_sn_batch,
		)

		warehouse = "Stores - _TC"
		sfg = "Subcontracted Moved Op SFG"
		work_order, _second, _sterilization, _packaging = self.receive_first_subcontracted_job_card(
			"Subcontracted Moved Op",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "SMO-SFG-.#####"},
		)
		batch_no = frappe.db.get_value("Batch", {"item": sfg})
		make_stock_entry(item_code=sfg, source=warehouse, qty=2, batch_no=batch_no)

		pool = get_previous_operation_output_sn_batch(work_order.name, sfg, warehouse)
		self.assertEqual(pool.batches, {batch_no: 4})

		frappe.db.set_value("Batch", batch_no, "expiry_date", add_to_date(today(), days=-1))
		pool = get_previous_operation_output_sn_batch(work_order.name, sfg, warehouse)
		self.assertFalse(pool.batches)

	def test_serial_nos_received_again_after_a_return_are_picked_for_the_next_operation(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			get_previous_operation_output_sn_batch,
		)
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			get_mapped_subcontracting_receipt,
		)

		warehouse = "Stores - _TC"
		sfg = "Subcontracted Rework Op SFG"
		work_order, _second, _sterilization, _packaging = self.receive_first_subcontracted_job_card(
			"Subcontracted Rework Op", {"has_serial_no": 1, "serial_no_series": "SRO-SFG-.#####"}
		)
		pool = get_previous_operation_output_sn_batch(work_order.name, sfg, warehouse)
		self.assertEqual(len(pool.serial_nos), 6)

		receipt_item = frappe.get_all(
			"Subcontracting Receipt Item",
			filters={"item_code": sfg},
			fields=["parent", "subcontracting_order", "subcontracting_order_item"],
		)[0]
		make_return_doc("Subcontracting Receipt", receipt_item.parent).submit()
		self.assertFalse(get_previous_operation_output_sn_batch(work_order.name, sfg, warehouse).serial_nos)

		receipt = get_mapped_subcontracting_receipt(
			receipt_item.subcontracting_order,
			items=[{"name": receipt_item.subcontracting_order_item, "qty": 6}],
		)
		receipt.items[0].use_serial_batch_fields = 1
		receipt.items[0].serial_no = "\n".join(
			frappe.get_all("Serial No", filters={"item_code": sfg}, pluck="serial_no")
		)
		receipt.submit()
		picked = get_previous_operation_output_sn_batch(work_order.name, sfg, warehouse).serial_nos
		self.assertCountEqual(picked, pool.serial_nos)

	def test_return_of_stock_received_elsewhere_keeps_the_in_house_batch_for_the_next_operation(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			get_previous_operation_output_sn_batch,
		)

		received_in, made_in = "Stores - _TC", "Finished Goods - _TC"
		sfg = "Subcontracted Elsewhere Op SFG"
		work_order, second, _sterilization, _packaging = self.receive_first_subcontracted_job_card(
			"Subcontracted Elsewhere Op",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "SEO-SFG-.#####"},
		)
		batch_no = frappe.db.get_value("Batch", {"item": sfg})

		in_house = frappe.get_doc("Job Card", second)
		in_house.is_subcontracted = 0
		in_house.target_warehouse = made_in
		in_house.append(
			"time_logs",
			{"from_time": "2024-02-01 06:00:00", "to_time": "2024-02-01 07:00:00", "completed_qty": 4},
		)
		in_house.submit()
		output = frappe.get_doc(in_house.make_stock_entry_for_semi_fg_item())
		finished_row = next(row for row in output.items if row.is_finished_item)
		finished_row.use_serial_batch_fields = 1
		finished_row.batch_no = batch_no
		output.submit()

		make_stock_entry(item_code=sfg, source=received_in, target=made_in, qty=6, batch_no=batch_no)
		receipt = frappe.db.get_value("Subcontracting Receipt Item", {"item_code": sfg}, "parent")
		return_doc = make_return_doc("Subcontracting Receipt", receipt)
		return_doc.items[0].warehouse = made_in
		return_doc.items[0].serial_and_batch_bundle = None
		return_doc.items[0].use_serial_batch_fields = 1
		return_doc.items[0].batch_no = batch_no
		return_doc.submit()

		pool = get_previous_operation_output_sn_batch(work_order.name, sfg, made_in)
		self.assertEqual(pool.batches, {batch_no: 4})

	def test_only_the_final_stage_makes_the_secondary_items_of_the_work_order_bom(self):
		work_order, skins = self.make_stages_without_their_own_bom("Rows")

		job_cards = frappe.get_all(
			"Job Card", filters={"work_order": work_order.name}, pluck="name", order_by="sequence_id"
		)
		secondary_items = [
			[(row.item_code, row.stock_qty) for row in frappe.get_doc("Job Card", name).secondary_items]
			for name in job_cards
		]
		self.assertEqual(secondary_items, [[], [(skins, 1)]])

	def test_final_stage_without_its_own_bom_splits_the_cost_with_its_secondary_items(self):
		work_order, skins = self.make_stages_without_their_own_bom("Cost")

		for hour, operation in ((8, "Pulping"), (9, "Cooking")):
			job_card = self.get_semi_fg_job_card(work_order, f"_Test Stage Scrap Cost {operation}")
			job_card.append(
				"time_logs",
				{
					"from_time": f"2024-03-01 {hour:02}:00:00",
					"to_time": f"2024-03-01 {hour:02}:59:00",
					"completed_qty": 10,
				},
			)
			job_card.submit()
			entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
			entry.submit()

		amounts = {row.item_code: row.basic_amount for row in entry.items if row.t_warehouse}
		consumed = sum(row.basic_amount for row in entry.items if row.s_warehouse)
		self.assertEqual(amounts[skins], flt(consumed * 0.1, 2))
		self.assertEqual(amounts[work_order.production_item] + amounts[skins], consumed)

	def make_stages_without_their_own_bom(self, prefix):
		"""Two stages without a BOM of their own, as BOM Creator makes for a process design; the
		BOM has a Scrap row at 10% of the component cost."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		prefix = f"_Test Stage Scrap {prefix}"
		raw_material, pulp, sauce, skins = (
			make_item(f"{prefix} {name}", {"is_stock_item": 1}).name
			for name in ("Tomato", "Pulp", "Sauce", "Skins")
		)
		bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=sauce,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		for sequence_id, operation, finished_good in ((1, "Pulping", pulp), (2, "Cooking", sauce)):
			row = {
				"operation": f"{prefix} {operation}",
				"workstation": "_Test Workstation A",
				"finished_good": finished_good,
				"finished_good_qty": 1,
				"is_final_finished_good": sequence_id == 2,
				"sequence_id": sequence_id,
				"time_in_mins": 60,
				"source_warehouse": "Stores - _TC",
				"fg_warehouse": "Stores - _TC",
				"skip_material_transfer": 1,
			}
			make_workstation(row)
			make_operation(row)
			bom.append("operations", row)
		bom.append("items", {"item_code": raw_material, "qty": 1, "operation_row_id": 1})
		bom.append("items", {"item_code": pulp, "qty": 1, "operation_row_id": 2})
		bom.append(
			"secondary_items",
			{
				"item_code": skins,
				"qty": 0.1,
				"secondary_item_type": "Scrap",
				"valuation_type": "% of Component Cost",
				"cost_allocation_per": 10,
			},
		)
		bom.insert()
		bom.submit()

		make_stock_entry(item_code=raw_material, target="Stores - _TC", qty=10, basic_rate=100)
		work_order = make_wo_order_test_record(
			item=sauce,
			qty=10,
			bom_no=bom.name,
			source_warehouse="Stores - _TC",
			fg_warehouse="Stores - _TC",
			skip_transfer=1,
		)
		return work_order, skins

	def make_semi_fg_work_order(self, prefix, qty=5):
		"""Two-operation semi FG work order: Op A makes the SFG from RM 1, final Op B
		consumes it. Both operations skip material transfer; stock is pre-seeded."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm1 = make_item(f"{prefix} RM 1", {"is_stock_item": 1}).name
		rm2 = make_item(f"{prefix} RM 2", {"is_stock_item": 1}).name
		sfg = make_item(f"{prefix} SFG 1", {"is_stock_item": 1}).name
		fg1 = make_item(f"{prefix} FG 1", {"is_stock_item": 1}).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm1, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg1,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		operation1 = {
			"operation": f"{prefix} Op A",
			"workstation": "_Test Workstation A",
			"finished_good": sfg,
			"bom_no": sfg_bom.name,
			"finished_good_qty": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		operation2 = {
			"operation": f"{prefix} Op B",
			"workstation": "_Test Workstation A",
			"finished_good": fg1,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 2,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		make_workstation(operation1)
		make_operation(operation1)
		make_operation(operation2)
		fg_bom.append("operations", operation1)
		fg_bom.append("operations", operation2)
		fg_bom.append("items", {"item_code": rm2, "qty": 1})
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg1,
			qty=qty,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
		)

		for item_code in (rm1, rm2, sfg):
			make_stock_entry(item_code=item_code, target=warehouse, qty=10, basic_rate=100)

		return work_order

	def get_semi_fg_job_card(self, work_order, operation):
		return frappe.get_doc(
			"Job Card",
			frappe.db.get_value("Job Card", {"work_order": work_order.name, "operation": operation}, "name"),
		)

	def test_partial_manufacture_entry_then_finish(self):
		work_order = self.make_semi_fg_work_order("PL Partial")

		jc_a = self.get_semi_fg_job_card(work_order, "PL Partial Op A")
		jc_a.append(
			"time_logs",
			{"from_time": "2024-01-01 08:00:00", "to_time": "2024-01-01 09:00:00", "completed_qty": 5},
		)
		jc_a.submit()
		frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item()).submit()

		jc_b = self.get_semi_fg_job_card(work_order, "PL Partial Op B")
		jc_b.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 3},
		)
		jc_b.pending_qty = 0
		jc_b.process_loss_qty = 2
		jc_b.submit()

		# book 1 of the 3 finished units now; the full process loss goes with this first entry,
		# so it accounts for 3 of 5 and its materials are trimmed to the same share
		first = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())
		fg_row = next(row for row in first.items if row.is_finished_item)
		fg_row.qty = 1
		for row in first.items:
			if row.s_warehouse and not row.is_finished_item:
				row.qty = flt(row.qty) * 3 / 5
		first.save()
		first.submit()

		# the follow-up entry must be generated net of the already-booked loss and still submit
		jc_b.reload()
		second = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())
		fg_row = next(row for row in second.items if row.is_finished_item)
		self.assertEqual(flt(fg_row.qty), 2.0)
		self.assertEqual(flt(second.process_loss_qty), 0.0)
		second.submit()

		jc_b.reload()
		self.assertEqual(flt(jc_b.manufactured_qty), 3.0)

		# across both entries, consumption adds up to the job card's requirement of 5, no more
		consumed = frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": ["in", [first.name, second.name]], "s_warehouse": ["is", "set"]},
			fields=["item_code", {"SUM": "qty", "as": "qty"}],
			group_by="item_code",
		)
		self.assertTrue(consumed)
		for row in consumed:
			self.assertEqual(flt(row.qty), 5.0, f"{row.item_code} mis-consumed across partial entries")

	def test_update_after_submit_keeps_manufacture_entry_intact(self):
		work_order = self.make_semi_fg_work_order("PL Update")

		jc_a = self.get_semi_fg_job_card(work_order, "PL Update Op A")
		jc_a.append(
			"time_logs",
			{"from_time": "2024-01-01 08:00:00", "to_time": "2024-01-01 09:00:00", "completed_qty": 3},
		)
		jc_a.pending_qty = 0
		jc_a.process_loss_qty = 2
		jc_a.submit()

		entry = frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item())
		entry.submit()

		if not frappe.db.exists("Print Heading", "_Test SFG Heading"):
			frappe.get_doc({"doctype": "Print Heading", "print_heading": "_Test SFG Heading"}).insert()

		entry.reload()
		entry.select_print_heading = "_Test SFG Heading"
		entry.save()

		entry.reload()
		self.assertEqual(flt(entry.process_loss_qty), 2.0)

	def test_stale_manufacture_draft_cannot_over_produce_without_operation_bom(self):
		work_order = self.make_semi_fg_work_order("PL NoBom")

		jc_a = self.get_semi_fg_job_card(work_order, "PL NoBom Op A")
		jc_a.append(
			"time_logs",
			{"from_time": "2024-01-01 08:00:00", "to_time": "2024-01-01 09:00:00", "completed_qty": 5},
		)
		jc_a.submit()
		frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item()).submit()

		# Op B has no operation BOM, so its entries carry no For Quantity to validate against
		jc_b = self.get_semi_fg_job_card(work_order, "PL NoBom Op B")
		jc_b.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 3},
		)
		jc_b.pending_qty = 0
		jc_b.process_loss_qty = 2
		jc_b.submit()

		draft_one = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())
		draft_two = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())

		draft_one.submit()

		stale = frappe.get_doc("Stock Entry", draft_two.name)
		self.assertRaises(frappe.ValidationError, stale.submit)

	def test_semi_fg_auto_pull_with_uom_conversion(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			set_previous_operation_serial_batch,
		)
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 0)
		frappe.db.set_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order", 0)
		warehouse = "Stores - _TC"

		rm1 = make_item("UOM Pull RM 1", {"is_stock_item": 1}).name
		rm2 = make_item("UOM Pull RM 2", {"is_stock_item": 1}).name
		fg1 = make_item("UOM Pull FG 1", {"is_stock_item": 1}).name
		sfg = make_item(
			"UOM Pull SFG 1",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "UP-SFG-.#####",
				"uoms": [{"uom": "Box", "conversion_factor": 5}],
			},
		).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm1, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg1,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm2, "qty": 1})

		operation1 = {
			"operation": "UOM Pull Op A",
			"workstation": "_Test Workstation A",
			"finished_good": sfg,
			"bom_no": sfg_bom.name,
			"finished_good_qty": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		operation2 = {
			"operation": "UOM Pull Op B",
			"workstation": "_Test Workstation A",
			"finished_good": fg1,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 2,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}

		make_workstation(operation1)
		make_operation(operation1)
		make_operation(operation2)

		fg_bom.append("operations", operation1)
		fg_bom.append("operations", operation2)
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "uom": "Nos", "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg1,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.operations[1].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm1, target=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item_code=sfg, target=warehouse, qty=5, basic_rate=100, posting_date="2024-01-01")

		jc_a = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "UOM Pull Op A"}, "name"
			),
		)
		jc_a.append(
			"time_logs",
			{
				"from_time": "2024-02-01 08:00:00",
				"to_time": "2024-02-01 09:00:00",
				"completed_qty": jc_a.for_quantity,
			},
		)
		jc_a.submit()
		me_a = frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item())
		me_a.submit()
		me_a.reload()

		sfg_fg_row = next(r for r in me_a.items if r.is_finished_item and r.item_code == sfg)
		produced_batches = get_batches_from_bundle(sfg_fg_row.serial_and_batch_bundle)

		se = frappe.new_doc("Stock Entry")
		se.company = "_Test Company"
		se.purpose = "Material Transfer"
		se.work_order = work_order.name
		se.set_stock_entry_type()
		row = se.append(
			"items",
			{
				"item_code": sfg,
				"qty": 1,
				"uom": "Box",
				"conversion_factor": 5,
				"s_warehouse": warehouse,
				"t_warehouse": "_Test Warehouse - _TC",
			},
		)
		set_previous_operation_serial_batch(se, row)

		self.assertTrue(row.serial_and_batch_bundle)
		self.assertEqual(
			abs(frappe.db.get_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "total_qty")),
			5.0,
		)

		se.save()
		se.submit()
		se.reload()

		row = se.items[0]
		consumed_batches = get_batches_from_bundle(row.serial_and_batch_bundle)
		self.assertEqual(set(consumed_batches.keys()), set(produced_batches.keys()))
		self.assertEqual(abs(sum(consumed_batches.values())), 5.0)

	def test_secondary_items_without_sfg(self):
		for row in frappe.get_doc("BOM", self.work_order.bom_no).items:
			make_stock_entry(
				item_code=row.item_code,
				target="_Test Warehouse - _TC",
				qty=10,
				basic_rate=100,
			)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		job_card.append(
			"secondary_items", {"item_code": "_Test Item", "stock_qty": 2, "secondary_item_type": "Scrap"}
		)
		job_card.append(
			"time_logs",
			{
				"from_time": "2009-01-01 12:06:25",
				"to_time": "2009-01-01 12:37:25",
				"completed_qty": job_card.for_quantity,
			},
		)
		job_card.save()
		job_card.submit()

		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		s = frappe.get_doc(make_stock_entry_for_wo(self.work_order.name, "Manufacture"))
		s.submit()

		self.assertEqual(s.items[3].item_code, "_Test Item")
		self.assertEqual(s.items[3].transfer_qty, 2)

		frappe.db.set_value(
			"Stock Entry Detail",
			s.items[3].name,
			{"secondary_item_type": None, "valuation_type": "Valuation Rate"},
		)

		from erpnext.stock.doctype.stock_entry.services.manufacturing import ManufactureStockEntry

		stock_entry = frappe.get_doc({"doctype": "Stock Entry", "work_order": self.work_order.name})
		used_secondary_items = ManufactureStockEntry(stock_entry).get_used_secondary_items()
		self.assertEqual(used_secondary_items[("_Test Item", "Scrap")], 2)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_secondary_items_with_process_loss(self):
		stock_entry = self.make_job_card_scrap_entry(completed_qty=8)
		self.assertEqual(stock_entry.process_loss_qty, 2)
		self.assertEqual([row.qty for row in stock_entry.items if row.item_code == "JC Loss Scrap"], [3])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_secondary_items_with_bom_process_loss(self):
		stock_entry = self.make_job_card_scrap_entry(completed_qty=10, process_loss_percentage=20)
		self.assertEqual(stock_entry.process_loss_qty, 2)
		self.assertEqual([row.qty for row in stock_entry.items if row.item_code == "JC Loss Scrap"], [3])

	def make_job_card_scrap_entry(self, completed_qty, process_loss_percentage=0):
		"""Manufacture entry for 10 after a Job Card records 3 scrap."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("JC Loss Scrap RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		fg = make_item("JC Loss Scrap FG", {"is_stock_item": 1}).name
		scrap = make_item("JC Loss Scrap", {"is_stock_item": 1, "valuation_rate": 5}).name
		operation = {"operation": "JC Loss Scrap Op", "workstation": "JC Loss Scrap WS", "time_in_mins": 60}
		make_workstation(operation)
		make_operation(operation)

		bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=10,
			with_operations=1,
			process_loss_percentage=process_loss_percentage,
		)
		bom.append("items", {"item_code": rm, "qty": 10})
		bom.append("operations", operation)
		bom.insert()
		bom.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=10, basic_rate=100)
		work_order = make_wo_order_test_record(
			item=fg, qty=10, bom_no=bom.name, skip_transfer=1, source_warehouse=warehouse
		)
		job_card = frappe.get_last_doc("Job Card", {"work_order": work_order.name})
		job_card.append(
			"secondary_items", {"item_code": scrap, "stock_qty": 3, "secondary_item_type": "Scrap"}
		)
		job_card.append(
			"time_logs",
			{
				"from_time": "2024-03-01 08:00:00",
				"to_time": "2024-03-01 09:00:00",
				"completed_qty": completed_qty,
			},
		)
		job_card.save()
		job_card.submit()

		return frappe.get_doc(make_stock_entry_for_work_order(work_order.name, "Manufacture", 10))

	def test_partial_manufacture_consumes_completed_share_of_job_card_transfer(self):
		"""A Job Card moves 10 RM and completes 6, so the Manufacture for 6 leaves 4 RM in WIP."""
		from erpnext.stock.utils import get_bin

		work_order, rm = make_partly_completed_job_card_transfer_order("JC Transfer Completed", 1)
		manufacture = frappe.get_doc(make_stock_entry_for_work_order(work_order.name, "Manufacture", 6))
		self.assertEqual(sum(row.transfer_qty for row in manufacture.items if row.item_code == rm), 6)

		manufacture.submit()
		self.assertEqual(get_bin(rm, work_order.wip_warehouse).actual_qty, 4)

	def test_partial_manufacture_consumes_its_share_of_job_card_transfer(self):
		"""The RM is used in two operations, so each Job Card moves its own share of it."""
		work_order, rm = make_partly_completed_job_card_transfer_order("JC Transfer Share", 2)
		manufacture = frappe.get_doc(make_stock_entry_for_work_order(work_order.name, "Manufacture", 6))
		self.assertEqual(sum(row.transfer_qty for row in manufacture.items if row.item_code == rm), 12)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_secondary_items_replace_bom_secondary_items(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{"secondary_item_type": "Scrap"}
		)
		item_code = bom.secondary_items[0].item_code
		self.assertEqual([row.qty for row in stock_entry.items if row.item_code == item_code], [3])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_secondary_items_kept_when_items_are_fetched_again(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{"secondary_item_type": "Scrap"}
		)
		stock_entry.fg_completed_qty = 5
		stock_entry.get_items()
		secondary_item = bom.secondary_items[0]
		self.assertEqual(
			[
				(row.qty, row.stock_uom)
				for row in stock_entry.items
				if row.item_code == secondary_item.item_code
			],
			# 3 * 5 / 10, rounded up for the whole-number UOM
			[(2, secondary_item.stock_uom)],
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "BOM", "overproduction_percentage_for_work_order": 100},
	)
	def test_overproduction_past_job_card_qty_gets_no_job_card_secondary_items(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{"secondary_item_type": "Scrap"}
		)
		stock_entry.submit()
		overproduction = frappe.get_doc(
			make_stock_entry_for_work_order(stock_entry.work_order, "Manufacture", 1)
		)
		item_code = bom.secondary_items[0].item_code
		self.assertFalse([row for row in overproduction.items if row.item_code == item_code])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "BOM", "overproduction_percentage_for_work_order": 100},
	)
	def test_overproduction_gets_only_the_job_card_secondary_items_left(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{"secondary_item_type": "Scrap"}
		)
		stock_entry.fg_completed_qty = 5
		stock_entry.get_items()
		stock_entry.submit()
		# 5 left on the Job Card, 5 past it
		overproduction = frappe.get_doc(
			make_stock_entry_for_work_order(stock_entry.work_order, "Manufacture", 10)
		)
		item_code = bom.secondary_items[0].item_code
		# the Job Card recorded 3 and the first entry booked 2
		self.assertEqual([row.qty for row in overproduction.items if row.item_code == item_code], [1])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_scrap_goes_to_work_order_scrap_warehouse(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{"secondary_item_type": "Scrap"}
		)
		scrap_warehouse = frappe.db.get_value("Work Order", stock_entry.work_order, "scrap_warehouse")
		row = next(row for row in stock_entry.items if row.item_code == bom.secondary_items[0].item_code)
		self.assertTrue(scrap_warehouse)
		self.assertEqual(row.t_warehouse, scrap_warehouse)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_secondary_item_keeps_bom_cost_allocation(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{
				"secondary_item_type": "Co-Product",
				"valuation_type": "% of Component Cost",
				"cost_allocation_per": 20,
			}
		)
		row = next(row for row in stock_entry.items if row.item_code == bom.secondary_items[0].item_code)
		self.assertEqual(row.bom_secondary_item, bom.secondary_items[0].name)
		self.assertEqual(row.basic_amount, 200)

	def test_operation_output_carries_only_its_non_stock_items(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Per Op Service RM", {"is_stock_item": 1, "valuation_rate": 50}).name
		service_a = make_item("Per Op Service A Item", {"is_stock_item": 0, "valuation_rate": 30}).name
		service = make_item("Per Op Service", {"is_stock_item": 0, "valuation_rate": 100}).name
		unassigned = make_item("Per Op Unassigned Service", {"is_stock_item": 0, "valuation_rate": 40}).name
		sfg = make_item("Per Op Service SFG", {"is_stock_item": 1}).name
		fg = make_item("Per Op Service FG", {"is_stock_item": 1}).name
		make_stock_entry(item_code=rm, target=warehouse, qty=20, basic_rate=50)

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		operations = [
			{"operation": "Per Op Service A", "finished_good": sfg, "bom_no": sfg_bom.name, "sequence_id": 1},
			{
				"operation": "Per Op Service B",
				"finished_good": fg,
				"is_final_finished_good": 1,
				"sequence_id": 2,
			},
		]
		for operation in operations:
			operation.update({"workstation": "Per Op Service WS", "finished_good_qty": 1, "time_in_mins": 60})
			make_workstation(operation)
			make_operation(operation)
			fg_bom.append("operations", operation)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "operation_row_id": 2})
		fg_bom.append("items", {"item_code": service_a, "qty": 1, "operation_row_id": 1})
		fg_bom.append("items", {"item_code": service, "qty": 1, "operation_row_id": 2})
		fg_bom.append("items", {"item_code": unassigned, "qty": 1})
		fg_bom.insert()
		fg_bom.submit()
		service_a_amount = next(row.base_amount for row in fg_bom.items if row.item_code == service_a)
		service_amount = sum(
			row.base_amount for row in fg_bom.items if row.item_code in (service, unassigned)
		)

		work_order = make_wo_order_test_record(
			item=fg, qty=10, source_warehouse=warehouse, bom_no=fg_bom.name, skip_transfer=1
		)
		non_stock_costs = []
		for index, operation in enumerate(operations):
			job_card = frappe.get_doc(
				"Job Card",
				frappe.db.get_value(
					"Job Card", {"work_order": work_order.name, "operation": operation["operation"]}, "name"
				),
			)
			job_card.append(
				"time_logs",
				{
					"from_time": f"2024-05-01 0{index}:00:00",
					"to_time": f"2024-05-01 0{index}:30:00",
					"completed_qty": job_card.for_quantity,
				},
			)
			job_card.submit()
			stock_entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
			non_stock_costs.append(
				sum(
					row.amount for row in stock_entry.additional_costs if row.description == "Non stock items"
				)
			)
			stock_entry.submit()

		self.assertEqual(non_stock_costs, [flt(service_a_amount * 10), flt(service_amount * 10)])

	def test_job_card_secondary_item_relinks_when_its_item_changes(self):
		"""A secondary row whose item changes links the BOM row of the new item, not the old one."""
		from erpnext.stock.doctype.item.test_item import make_item

		other_scrap = make_item("JC Relinked Scrap", {"is_stock_item": 1, "valuation_rate": 20}).name
		bom, job_card = make_job_card_with_bom_secondary_items(
			{"secondary_item_type": "Scrap"}, {"item_code": other_scrap, "secondary_item_type": "Scrap"}
		)
		row = job_card.append(
			"secondary_items",
			{"item_code": bom.secondary_items[0].item_code, "stock_qty": 3, "secondary_item_type": "Scrap"},
		)
		job_card.save()
		self.assertEqual(row.bom_secondary_item, bom.secondary_items[0].name)

		row.item_code = other_scrap
		job_card.save()
		self.assertEqual(row.bom_secondary_item, bom.secondary_items[1].name)

	def test_secondary_items_from_multiple_boms_stay_separate(self):
		"""Rows linked to different BOM rows keep their own quantity and valuation mode."""
		from erpnext.stock.doctype.item.test_item import make_item

		secondary_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 50}).name

		bom_links = []
		for cost_allocation_per in (0, 10):
			fg_item = make_item(properties={"is_stock_item": 1}).name
			rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name

			bom_doc = frappe.new_doc("BOM")
			bom_doc.item = fg_item
			bom_doc.quantity = 1
			bom_doc.company = "_Test Company"
			bom_doc.currency = "INR"
			bom_doc.append("items", {"item_code": rm_item, "qty": 1, "rate": 100.0})
			bom_doc.append(
				"secondary_items",
				{
					"item_code": secondary_item,
					"secondary_item_type": "Scrap",
					"qty": 1,
					"cost_allocation_per": cost_allocation_per,
					"valuation_type": "% of Component Cost" if cost_allocation_per else "Valuation Rate",
				},
			)
			bom_doc.save()
			bom_doc.submit()
			bom_links.append(bom_doc.secondary_items[0].name)

		for row in frappe.get_doc("BOM", self.work_order.bom_no).items:
			make_stock_entry(
				item_code=row.item_code,
				target="_Test Warehouse - _TC",
				qty=10,
				basic_rate=100,
			)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		job_card.append(
			"secondary_items",
			{
				"item_code": secondary_item,
				"stock_qty": 2,
				"secondary_item_type": "Scrap",
				"bom_secondary_item": bom_links[0],
			},
		)
		job_card.append(
			"secondary_items",
			{
				"item_code": secondary_item,
				"stock_qty": 3,
				"secondary_item_type": "Scrap",
				"bom_secondary_item": bom_links[1],
			},
		)
		job_card.append(
			"time_logs",
			{
				"from_time": "2009-01-01 12:06:25",
				"to_time": "2009-01-01 12:37:25",
				"completed_qty": job_card.for_quantity,
			},
		)
		job_card.save()
		job_card.submit()

		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		s = frappe.get_doc(make_stock_entry_for_wo(self.work_order.name, "Manufacture"))

		rows = {d.bom_secondary_item: d for d in s.items if d.item_code == secondary_item}
		self.assertEqual(len(rows), 2)
		self.assertEqual(rows[bom_links[0]].qty, 2)
		self.assertEqual(rows[bom_links[0]].valuation_type, "Valuation Rate")
		self.assertEqual(rows[bom_links[1]].qty, 3)
		self.assertEqual(rows[bom_links[1]].valuation_type, "% of Component Cost")

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 100}
	)
	def test_operating_cost_with_overproduction(self):
		from erpnext.manufacturing.doctype.routing.test_routing import (
			create_routing,
			setup_bom,
			setup_operations,
		)
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)
		from erpnext.manufacturing.doctype.work_order.work_order import make_job_card
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		workstation = make_workstation(
			workstation_name="Test Workstation for Overproduction", hour_rate_rent=10, hour_rate_labour=10
		)
		operations = [
			{"operation": "Test Operation 1", "workstation": workstation.name, "time_in_mins": 30},
			{"operation": "Test Operation 2", "workstation": workstation.name, "time_in_mins": 30},
		]
		warehouse = create_warehouse("Test Warehouse for Overproduction")
		setup_operations(operations)

		fg = make_item("Test FG for Overproduction", {"stock_uom": "Nos", "is_stock_item": 1})
		rm = make_item("Test RM for Overproduction", {"stock_uom": "Nos", "is_stock_item": 1})

		routing_doc = create_routing(routing_name="Testing Route", operations=operations)
		bom_doc = setup_bom(
			item_code=fg.name,
			routing=routing_doc.name,
			raw_materials=[rm.name],
			source_warehouse=warehouse,
			currency="INR",
		)

		for row in bom_doc.items:
			make_stock_entry(
				item_code=row.item_code,
				target=row.source_warehouse,
				qty=100,
				basic_rate=100,
			)

		wo_doc = make_wo_order_test_record(
			production_item=fg.name,
			bom_no=bom_doc.name,
			qty=10,
			skip_transfer=1,
			source_warehouse=warehouse,
		)

		first_operation = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name, "sequence_id": 1},
			fields=["name"],
			order_by="sequence_id",
			limit=1,
		)[0].name

		jc = frappe.get_doc("Job Card", first_operation)
		from_time = add_to_date(now(), days=1)
		for _ in jc.scheduled_time_logs:
			jc.append(
				"time_logs",
				{
					"from_time": from_time,
					"to_time": add_to_date(from_time, days=1),
					"completed_qty": 4,
				},
			)
		jc.for_quantity = 4
		jc.save()
		jc.submit()

		second_operation = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name, "sequence_id": 2},
			fields=["name"],
			order_by="sequence_id",
			limit=1,
		)[0].name

		jc = frappe.get_doc("Job Card", second_operation)
		from_time = add_to_date(now(), days=2)
		for _ in jc.scheduled_time_logs:
			jc.append(
				"time_logs",
				{
					"from_time": from_time,
					"to_time": add_to_date(from_time, days=2),
					"completed_qty": 4,
				},
			)
		jc.for_quantity = 4
		jc.save()
		jc.submit()

		s = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 6))  # overproduction
		s.submit()

		self.assertEqual(s.additional_costs[0].amount, 240)
		self.assertEqual(s.additional_costs[1].amount, 240)
		self.assertEqual(s.additional_costs[2].amount, 480)
		self.assertEqual(s.additional_costs[3].amount, 480)

		make_job_card(
			wo_doc.name,
			[
				{
					"name": wo_doc.operations[0].name,
					"operation": "Test Operation 1",
					"qty": 2,
					"pending_qty": 2,
				}
			],
		)

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo_doc.name})
		from_time = add_to_date(now(), days=4)
		job_card.append(
			"time_logs",
			{
				"from_time": from_time,
				"to_time": add_to_date(from_time, days=1),
				"completed_qty": 2,
			},
		)
		job_card.for_quantity = 2
		job_card.save()
		job_card.submit()

		make_job_card(
			wo_doc.name,
			[
				{
					"name": wo_doc.operations[1].name,
					"operation": "Test Operation 2",
					"qty": 2,
					"pending_qty": 2,
				}
			],
		)

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo_doc.name})
		from_time = add_to_date(now(), days=5)
		job_card.append(
			"time_logs",
			{
				"from_time": from_time,
				"to_time": add_to_date(from_time, days=2),
				"completed_qty": 2,
			},
		)
		job_card.for_quantity = 2
		job_card.save()
		job_card.submit()

		s2 = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 1))
		s2.submit()

		self.assertEqual(s2.additional_costs[0].amount, 120)
		self.assertEqual(s2.additional_costs[1].amount, 120)
		self.assertEqual(s2.additional_costs[2].amount, 240)
		self.assertEqual(s2.additional_costs[3].amount, 240)

		make_job_card(
			wo_doc.name,
			[
				{
					"name": wo_doc.operations[0].name,
					"operation": "Test Operation 1",
					"qty": 2,
					"pending_qty": 2,
				}
			],
		)

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo_doc.name})
		from_time = add_to_date(now(), days=7)
		job_card.append(
			"time_logs",
			{
				"from_time": from_time,
				"to_time": add_to_date(from_time, days=1),
				"completed_qty": 2,
			},
		)
		job_card.for_quantity = 2
		job_card.save()
		job_card.submit()

		make_job_card(
			wo_doc.name,
			[
				{
					"name": wo_doc.operations[1].name,
					"operation": "Test Operation 2",
					"qty": 2,
					"pending_qty": 2,
				}
			],
		)

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo_doc.name})
		from_time = add_to_date(now(), days=8)
		job_card.append(
			"time_logs",
			{
				"from_time": from_time,
				"to_time": add_to_date(from_time, days=2),
				"completed_qty": 2,
			},
		)
		job_card.for_quantity = 2
		job_card.save()
		job_card.submit()

		s = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 2))
		s.submit()

		self.assertEqual(s.additional_costs[0].amount, 240)
		self.assertEqual(s.additional_costs[1].amount, 240)
		self.assertEqual(s.additional_costs[2].amount, 480)
		self.assertEqual(s.additional_costs[3].amount, 480)

		s2.cancel()

		s = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 3))
		s.submit()

		self.assertEqual(s.additional_costs[0].amount, 240)
		self.assertEqual(s.additional_costs[1].amount, 240)
		self.assertEqual(s.additional_costs[2].amount, 480)
		self.assertEqual(s.additional_costs[3].amount, 480)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_operating_cost_without_workstation_costs_is_charged_per_unit(self):
		from erpnext.manufacturing.doctype.routing.test_routing import setup_operations
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)
		from erpnext.stock.doctype.item.test_item import make_item

		operation = {
			"operation": "_Test Operation Without Costs",
			"workstation": "_Test Workstation Without Costs",
		}
		setup_operations([operation])
		rm_item = make_item("_Test RM Without Workstation Costs", {"is_stock_item": 1}).name
		fg_item = make_item("_Test FG Without Workstation Costs", {"is_stock_item": 1}).name
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company",
				"quantity": 1,
				"with_operations": 1,
				"items": [{"item_code": rm_item, "qty": 1, "rate": 100}],
				"operations": [dict(operation, time_in_mins=6, hour_rate=600)],
			}
		)
		bom.insert()
		bom.submit()
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=10,
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
		)
		job_card = frappe.get_doc("Job Card", {"work_order": work_order.name})
		from_time = now()
		job_card.append(
			"time_logs",
			{"from_time": from_time, "to_time": add_to_date(from_time, hours=1), "completed_qty": 10},
		)
		job_card.save()
		job_card.submit()

		for qty in (5, 5):
			stock_entry = frappe.get_doc(make_stock_entry_for_wo(work_order.name, "Manufacture", qty))
			stock_entry.submit()
			self.assertEqual(sum(row.amount for row in stock_entry.additional_costs), 300)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_semi_fg_entry_adds_operating_cost_without_workstation_costs(self):
		from erpnext.manufacturing.doctype.routing.test_routing import setup_operations
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		sfg_operation = {
			"operation": "_Test Operation Without Costs",
			"workstation": "_Test Workstation Without Costs",
		}
		final_operation = {
			"operation": "_Test Final Operation Without Costs",
			"workstation": "_Test Workstation Without Costs",
		}
		setup_operations([sfg_operation, final_operation])
		rm_item = make_item("_Test RM Semi FG Without Workstation Costs", {"is_stock_item": 1}).name
		sfg_item = make_item("_Test SFG Without Workstation Costs", {"is_stock_item": 1}).name
		fg_item = make_item("_Test FG Semi FG Without Workstation Costs", {"is_stock_item": 1}).name
		sfg_bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": sfg_item,
				"company": "_Test Company",
				"currency": "INR",
				"quantity": 1,
				"items": [{"item_code": rm_item, "qty": 1, "rate": 100}],
			}
		)
		sfg_bom.insert()
		sfg_bom.submit()
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company",
				"currency": "INR",
				"quantity": 1,
				"with_operations": 1,
				"track_semi_finished_goods": 1,
				"items": [
					{"item_code": rm_item, "qty": 1, "rate": 100, "operation_row_id": 1},
					{"item_code": sfg_item, "qty": 1, "operation_row_id": 2},
				],
				"operations": [
					dict(
						sfg_operation,
						time_in_mins=6,
						hour_rate=600,
						finished_good=sfg_item,
						bom_no=sfg_bom.name,
						finished_good_qty=1,
						sequence_id=1,
					),
					dict(
						final_operation,
						time_in_mins=6,
						hour_rate=300,
						finished_good=fg_item,
						finished_good_qty=1,
						is_final_finished_good=1,
						sequence_id=2,
					),
				],
			}
		)
		bom.insert()
		bom.submit()
		make_stock_entry(item_code=rm_item, target=warehouse, qty=10, basic_rate=100)

		work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=10,
			skip_transfer=1,
			source_warehouse=warehouse,
			wip_warehouse=warehouse,
			fg_warehouse=warehouse,
		)
		operation_id = work_order.operations[0].name
		job_card = frappe.get_doc("Job Card", {"work_order": work_order.name, "operation_id": operation_id})
		job_card.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 10},
		)
		job_card.submit()

		entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		operating_costs = [
			(row.operation_id, row.amount) for row in entry.additional_costs if row.has_operating_cost
		]
		self.assertEqual(operating_costs, [(operation_id, 600)])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_semi_fg_entry_leaves_process_loss_out_of_operating_cost_qty(self):
		from erpnext.manufacturing.doctype.routing.test_routing import setup_operations
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		operation = {
			"operation": "_Test Operation Process Loss Cost",
			"workstation": "_Test Workstation Process Loss Cost",
			"hour_rate_labour": 600,
		}
		setup_operations([operation])
		rm_item = make_item("_Test RM Process Loss Cost", {"is_stock_item": 1}).name
		fg_item = make_item("_Test FG Process Loss Cost", {"is_stock_item": 1}).name
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company",
				"currency": "INR",
				"quantity": 1,
				"with_operations": 1,
				"track_semi_finished_goods": 1,
				"items": [{"item_code": rm_item, "qty": 1, "rate": 100, "operation_row_id": 1}],
				"operations": [
					{
						"operation": operation["operation"],
						"workstation": operation["workstation"],
						"time_in_mins": 60,
						"finished_good": fg_item,
						"finished_good_qty": 1,
						"is_final_finished_good": 1,
						"sequence_id": 1,
						"source_warehouse": warehouse,
						"fg_warehouse": warehouse,
						"skip_material_transfer": 1,
					}
				],
			}
		)
		bom.insert()
		bom.submit()
		make_stock_entry(item_code=rm_item, target=warehouse, qty=10, basic_rate=100)

		work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=6,
			skip_transfer=1,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
		)
		operation_id = work_order.operations[0].name
		first_card = frappe.get_doc("Job Card", {"work_order": work_order.name})
		first_card.for_quantity = 3
		first_card.save()
		make_job_card(
			work_order.name,
			[
				{
					"name": operation_id,
					"operation": operation["operation"],
					"qty": 3,
					"pending_qty": 3,
					"skip_material_transfer": 1,
				}
			],
		)

		# each card makes 2 good units and loses 1
		job_cards = frappe.get_all(
			"Job Card", {"work_order": work_order.name}, pluck="name", order_by="creation"
		)
		for day, name in enumerate(job_cards, start=1):
			job_card = frappe.get_doc("Job Card", name)
			job_card.semi_fg_bom = bom.name
			job_card.append(
				"time_logs",
				{
					"from_time": f"2024-02-0{day} 08:00:00",
					"to_time": f"2024-02-0{day} 09:00:00",
					"completed_qty": 2,
				},
			)
			job_card.process_loss_qty = 1
			job_card.submit()

		# each card ran for an hour, so its 2 good units carry one hour of cost
		for name in job_cards:
			job_card = frappe.get_doc("Job Card", name)
			entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
			entry.submit()
			operating_costs = [
				(row.qty, row.amount) for row in entry.additional_costs if row.has_operating_cost
			]
			self.assertEqual(operating_costs, [(2, flt(job_card.hour_rate, 2))])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"job_card_excess_transfer": 0})
	def test_stock_entry_needs_a_job_card_item_reference(self):
		create_bom_with_multiple_operations()
		work_order = make_wo_with_transfer_against_jc()
		job_card = frappe.db.get_value("Job Card", {"work_order": work_order.name})

		stock_entry = frappe.new_doc("Stock Entry")
		stock_entry.job_card = job_card
		stock_entry.purpose = "Material Transfer for Manufacture"
		stock_entry.append(
			"items",
			{
				"item_code": "_Test Item",
				"s_warehouse": "Stores - _TC",
				"qty": 1,
				"job_card_item": None,
			},
		)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"job card item reference is missing",
			stock_entry.validate_job_card_item,
		)

	def test_stock_entry_finished_good_must_match_the_job_card(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		raw_material = make_item("_Test JC FG Check RM", {"is_stock_item": 1}).name
		finished_good = make_item("_Test JC FG Check FG", {"is_stock_item": 1}).name
		unrelated_item = make_item("_Test JC FG Check Other", {"is_stock_item": 1}).name

		operation = {
			"operation": "_Test JC FG Check Op",
			"workstation": "_Test Workstation A",
			"finished_good": finished_good,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		make_workstation(operation)
		make_operation(operation)

		bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=finished_good,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		bom.append("items", {"item_code": raw_material, "qty": 1, "operation_row_id": 1})
		bom.append("operations", operation)
		bom.insert()
		bom.submit()

		work_order = make_wo_order_test_record(
			item=finished_good,
			qty=1,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.save()
		work_order.submit()

		job_card = frappe.db.get_value("Job Card", {"work_order": work_order.name})
		self.assertEqual(frappe.db.get_value("Job Card", job_card, "finished_good"), finished_good)

		mismatched = frappe.new_doc("Stock Entry")
		mismatched.job_card = job_card
		mismatched.append("items", {"item_code": unrelated_item, "is_finished_item": 1, "qty": 1})
		self.assertRaisesRegex(
			frappe.ValidationError,
			f"Finished Good must be {finished_good}",
			mismatched.validate_job_card_fg_item,
		)

		matching = frappe.new_doc("Stock Entry")
		matching.job_card = job_card
		matching.append("items", {"item_code": finished_good, "is_finished_item": 1, "qty": 1})
		matching.validate_job_card_fg_item()

	def test_lowered_overproduction_allowance_checks_only_job_card_operation(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation

		item = create_item("Lowered Allowance FG").name
		bom = frappe.new_doc("BOM", company="_Test Company", item=item, quantity=1, with_operations=1)
		bom.append("items", {"item_code": "_Test Item", "qty": 1})
		for operation in ("Lowered Allowance Op A", "Lowered Allowance Op B"):
			make_operation(operation=operation, workstation="_Test Workstation 1")
			bom.append(
				"operations",
				{"operation": operation, "workstation": "_Test Workstation 1", "time_in_mins": 1},
			)
		bom.insert()
		bom.submit()

		def complete(job_card, qty, hours):
			job_card.append(
				"time_logs",
				{
					"from_time": add_to_date(now(), hours=hours),
					"to_time": add_to_date(now(), hours=hours + 1),
					"completed_qty": qty,
				},
			)

		with self.change_settings(
			"Manufacturing Settings", {"overproduction_percentage_for_work_order": 100}
		):
			work_order = make_wo_order_test_record(item=item, qty=2, bom_no=bom.name, skip_transfer=1)
			job_card_a = frappe.get_last_doc(
				"Job Card", {"work_order": work_order.name, "operation": "Lowered Allowance Op A"}
			)
			job_card_a.for_quantity = 4
			complete(job_card_a, 4, -4)
			job_card_a.submit()

		with self.change_settings("Manufacturing Settings", {"overproduction_percentage_for_work_order": 0}):
			job_card_b = frappe.get_last_doc(
				"Job Card", {"work_order": work_order.name, "operation": "Lowered Allowance Op B"}
			)
			complete(job_card_b, 2, -2)
			job_card_b.submit()

			operation_a = work_order.operations[0]
			self.assertRaisesRegex(
				frappe.ValidationError,
				"cannot be greater than Qty To Manufacture",
				make_job_card,
				work_order.name,
				[{"name": operation_a.name, "operation": operation_a.operation, "qty": 1, "pending_qty": 1}],
			)

		work_order.reload()
		self.assertEqual([row.status for row in work_order.operations], ["Completed", "Completed"])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_card_for_handed_over_pending_qty_cannot_be_cancelled_after_manufacture(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rm_item = make_jc_review_item()
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": rm_item, "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 6}],
			skip_transfer=1,
		)

		first_card = get_jc_review_job_cards(wo.name)[0]
		first_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 36, 6))
		first_card.pending_qty = 4
		first_card.submit()

		row = frappe.get_doc("Work Order", wo.name).operations[0]
		make_job_card(wo.name, [{"name": row.name, "operation": row.operation, "qty": 4, "pending_qty": 4}])
		second_card = frappe.get_last_doc("Job Card", {"work_order": wo.name, "docstatus": 0})
		second_card.append("time_logs", jc_review_log("2031-03-03 09:00:00", 24, 4))
		second_card.submit()

		frappe.get_doc(make_stock_entry_for_work_order(wo.name, "Manufacture", 10)).submit()

		self.assertRaises(JobCardCancelError, second_card.cancel)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_extra_job_card_is_refused_after_the_operation_is_complete(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 6}],
			skip_transfer=1,
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 60, 10))
		job_card.submit()

		extra_job_card = frappe.get_doc(
			{
				"doctype": "Job Card",
				"work_order": wo.name,
				"operation": operation,
				"operation_id": job_card.operation_id,
				"workstation": workstation,
				"for_quantity": 10,
				"company": wo.company,
				"wip_warehouse": wo.wip_warehouse,
				"posting_date": today(),
			}
		)
		self.assertRaisesRegex(
			frappe.ValidationError, "cannot be greater than Qty To Manufacture", extra_job_card.insert
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_sub_operations_with_two_operators_keep_completed_qty(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		operation = make_jc_review_operation(
			workstation, sub_operations=[{"operation": cutting}, {"operation": welding}]
		)
		rm_item = make_jc_review_item()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": rm_item, "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		)
		first_operator, second_operator = make_jc_review_employee(), make_jc_review_employee()

		job_card = get_jc_review_job_cards(wo.name)[0]
		for idx, sub_operation in enumerate((cutting, welding)):
			start = add_to_date("2031-03-03 08:00:00", hours=idx)
			job_card.append("time_logs", jc_review_log(start, 30, 0, first_operator, operation=sub_operation))
			job_card.append(
				"time_logs", jc_review_log(start, 30, 10, second_operator, operation=sub_operation)
			)
		job_card.save()

		self.assertEqual([row.completed_qty for row in job_card.sub_operations], [10, 10])
		self.assertEqual((job_card.total_completed_qty, job_card.process_loss_qty), (10, 0))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 0, "mins_between_operations": 10}
	)
	def test_workstation_type_card_is_scheduled_on_the_free_workstation(self):
		workstation_type, (busy, free) = make_jc_review_type_workstations(2)
		make_jc_review_scheduled_job_card("2031-03-03 08:00:00", 12, workstation=busy)

		job_card = make_jc_review_scheduled_job_card(
			"2031-03-03 09:00:00", 6, workstation_type=workstation_type
		)
		self.assertEqual(job_card.workstation, free)
		self.assertEqual(
			[(str(row.from_time), str(row.to_time)) for row in job_card.scheduled_time_logs],
			[("2031-03-03 09:00:00", "2031-03-03 10:00:00")],
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 0, "mins_between_operations": 10}
	)
	def test_workstation_type_card_uses_spare_workstation_capacity(self):
		workstation_type, (workstation,) = make_jc_review_type_workstations(1)
		frappe.db.set_value("Workstation", workstation, "production_capacity", 2)
		make_jc_review_scheduled_job_card("2031-03-03 08:00:00", 12, workstation=workstation)

		job_card = make_jc_review_scheduled_job_card(
			"2031-03-03 09:00:00", 6, workstation_type=workstation_type
		)
		self.assertEqual(job_card.workstation, workstation)
		self.assertEqual(
			[(str(row.from_time), str(row.to_time)) for row in job_card.scheduled_time_logs],
			[("2031-03-03 09:00:00", "2031-03-03 10:00:00")],
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 0})
	def test_work_order_planned_end_date_is_the_latest_parallel_operation_end(self):
		long_workstation, short_workstation = make_jc_review_workstation(), make_jc_review_workstation()
		operations = [
			{
				"operation": make_jc_review_operation(workstation),
				"workstation": workstation,
				"time_in_mins": minutes,
				"sequence_id": 1,
			}
			for workstation, minutes in ((long_workstation, 9), (short_workstation, 6))
		]
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			operations,
			skip_transfer=1,
			planned_start_date="2031-05-05 08:00:00",
		)

		self.assertEqual(
			str(frappe.db.get_value("Work Order", wo.name, "planned_end_date")), "2031-05-05 09:30:00"
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_partial_sub_operation_cycles_keep_job_card_qty(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		operation = make_jc_review_operation(
			workstation, sub_operations=[{"operation": cutting}, {"operation": welding}]
		)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		)

		job_card = frappe.get_doc("Job Card", get_jc_review_job_cards(wo.name)[0].name)
		cycles = [
			(cutting, {"for_quantity": 10, "qty": 5, "pending_qty": 5}, (10, 0, 10, 0)),
			(welding, {"for_quantity": 5, "qty": 5}, (10, 5, 5, 0)),
			(cutting, {"for_quantity": 5, "qty": 4, "process_loss_qty": 1}, (10, 5, 4, 1)),
		]
		for idx, (sub_operation, qty, expected) in enumerate(cycles):
			start = add_to_date("2031-03-03 08:00:00", hours=idx)
			job_card.start_timer(start_time=start)
			job_card.complete_job_card(
				end_time=add_to_date(start, minutes=30), sub_operation=sub_operation, **qty
			)
			job_card.reload()
			self.assertEqual(
				(
					job_card.for_quantity,
					job_card.total_completed_qty,
					job_card.pending_qty,
					job_card.process_loss_qty,
				),
				expected,
			)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_sub_operation_completion_with_end_time_needs_open_time_log(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		operation = make_jc_review_operation(
			workstation, sub_operations=[{"operation": cutting}, {"operation": welding}]
		)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		)

		job_card = frappe.get_doc("Job Card", get_jc_review_job_cards(wo.name)[0].name)
		job_card.start_timer(start_time="2031-03-03 08:00:00")
		job_card.complete_job_card(
			end_time="2031-03-03 08:30:00", sub_operation=cutting, for_quantity=10, qty=10
		)
		job_card.reload()

		self.assertRaises(
			frappe.ValidationError,
			job_card.complete_job_card,
			end_time="2031-03-03 09:30:00",
			sub_operation=welding,
			for_quantity=10,
			qty=10,
		)
		self.assertRaises(
			frappe.ValidationError,
			job_card.complete_job_card,
			end_time="2031-03-03 09:30:00",
			for_quantity=10,
			qty=10,
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_loss_of_lagging_sub_operation_does_not_grow_job_card_qty(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		operation = make_jc_review_operation(
			workstation, sub_operations=[{"operation": cutting}, {"operation": welding}]
		)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		)

		job_card = frappe.get_doc("Job Card", get_jc_review_job_cards(wo.name)[0].name)
		cycles = [
			(cutting, {"for_quantity": 10, "qty": 5, "pending_qty": 5}),
			(welding, {"for_quantity": 5, "qty": 4, "process_loss_qty": 1}),
			(cutting, {"for_quantity": 5, "qty": 5}),
			(welding, {"for_quantity": 5, "qty": 5}),
		]
		for idx, (sub_operation, qty) in enumerate(cycles):
			start = add_to_date("2031-03-03 08:00:00", hours=idx)
			job_card.start_timer(start_time=start)
			job_card.complete_job_card(
				end_time=add_to_date(start, minutes=30), sub_operation=sub_operation, **qty
			)
			job_card.reload()

		self.assertEqual(
			(
				job_card.for_quantity,
				job_card.total_completed_qty,
				job_card.pending_qty,
				job_card.process_loss_qty,
			),
			(10, 9, 0, 1),
		)
		self.assertEqual([row.process_loss_qty for row in job_card.sub_operations], [0, 1])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_process_loss_of_first_sub_operation_is_kept_while_next_is_pending(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		operation = make_jc_review_operation(
			workstation, sub_operations=[{"operation": cutting}, {"operation": welding}]
		)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		)

		job_card = frappe.get_doc("Job Card", get_jc_review_job_cards(wo.name)[0].name)
		start = "2031-03-03 08:00:00"
		job_card.start_timer(start_time=start)
		job_card.complete_job_card(
			end_time=add_to_date(start, minutes=30),
			sub_operation=cutting,
			for_quantity=10,
			qty=9,
			process_loss_qty=1,
		)
		job_card.reload()
		self.assertEqual((job_card.total_completed_qty, job_card.process_loss_qty), (0, 1))

		job_card.start_timer(start_time=add_to_date(start, minutes=40))
		job_card.complete_job_card(
			end_time=add_to_date(start, minutes=70), sub_operation=welding, for_quantity=9, qty=9
		)
		job_card.reload()
		self.assertEqual(
			(job_card.for_quantity, job_card.total_completed_qty, job_card.process_loss_qty), (10, 9, 1)
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_complete_job_card_without_end_time_keeps_earlier_cycles(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		operation = make_jc_review_operation(
			workstation, sub_operations=[{"operation": cutting}, {"operation": welding}]
		)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		)

		job_card = frappe.get_doc("Job Card", get_jc_review_job_cards(wo.name)[0].name)
		start = "2031-03-03 08:00:00"
		for idx, (sub_operation, qty) in enumerate(((cutting, 10), (welding, 5))):
			job_card.start_timer(start_time=add_to_date(start, hours=idx))
			job_card.complete_job_card(
				end_time=add_to_date(start, hours=idx, minutes=30),
				sub_operation=sub_operation,
				for_quantity=10,
				qty=qty,
				pending_qty=10 - qty,
			)
			job_card.reload()

		job_card.complete_job_card(sub_operation=welding, qty=5, pending_qty=5)
		job_card.reload()

		self.assertEqual([row.completed_qty for row in job_card.time_logs], [10, 5])
		self.assertEqual([row.completed_qty for row in job_card.sub_operations], [10, 5])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_complete_job_card_without_end_time_with_two_operators(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		operation = make_jc_review_operation(
			workstation, sub_operations=[{"operation": cutting}, {"operation": welding}]
		)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		)
		first_operator, second_operator = make_jc_review_employee(), make_jc_review_employee()

		job_card = frappe.get_doc("Job Card", get_jc_review_job_cards(wo.name)[0].name)
		start = "2031-03-04 08:00:00"
		cycles = ((cutting, 10, [first_operator]), (welding, 5, [first_operator, second_operator]))
		for idx, (sub_operation, qty, operators) in enumerate(cycles):
			job_card.start_timer(
				start_time=add_to_date(start, hours=idx),
				employees=[{"employee": operator} for operator in operators],
			)
			job_card.complete_job_card(
				end_time=add_to_date(start, hours=idx, minutes=30),
				sub_operation=sub_operation,
				for_quantity=10,
				qty=qty,
				pending_qty=10 - qty,
			)
			job_card.reload()

		job_card.complete_job_card(sub_operation=welding, qty=5, pending_qty=5)
		job_card.reload()

		self.assertEqual([row.completed_qty for row in job_card.sub_operations], [10, 5])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_cycle_qty_goes_on_latest_time_log_when_operators_change(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		operation = make_jc_review_operation(
			workstation, sub_operations=[{"operation": cutting}, {"operation": welding}]
		)
		first_operator, second_operator = make_jc_review_employee(), make_jc_review_employee()

		def complete_cycles(cycles, start):
			wo = make_jc_review_work_order(
				make_jc_review_item(),
				[{"item_code": make_jc_review_item(), "qty": 1}],
				[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			)
			job_card = frappe.get_doc("Job Card", get_jc_review_job_cards(wo.name)[0].name)
			for idx, (sub_operation, for_quantity, qty, operators) in enumerate(cycles):
				job_card.start_timer(
					start_time=add_to_date(start, hours=idx),
					employees=[{"employee": operator} for operator in operators],
				)
				job_card.complete_job_card(
					end_time=add_to_date(start, hours=idx, minutes=30),
					sub_operation=sub_operation,
					for_quantity=for_quantity,
					qty=qty,
					pending_qty=for_quantity - qty,
				)
				job_card.reload()
			return job_card

		job_card = complete_cycles(
			(
				(cutting, 10, 5, [second_operator]),
				(welding, 5, 5, [first_operator]),
				(cutting, 5, 5, [second_operator]),
			),
			"2031-03-05 08:00:00",
		)
		self.assertEqual([row.completed_qty for row in job_card.sub_operations], [10, 5])

		job_card = complete_cycles(
			((cutting, 10, 10, [second_operator]), (welding, 10, 5, [first_operator, second_operator])),
			"2031-03-06 08:00:00",
		)
		job_card.complete_job_card(sub_operation=welding, qty=5, pending_qty=5)
		job_card.reload()
		self.assertEqual([row.completed_qty for row in job_card.sub_operations], [10, 5])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_cycle_qty_goes_on_open_time_log_with_backdated_log_after_it(self):
		workstation = make_jc_review_workstation()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[
				{
					"operation": make_jc_review_operation(workstation),
					"workstation": workstation,
					"time_in_mins": 60,
				}
			],
		)
		operator = make_jc_review_employee()

		job_card = frappe.get_doc("Job Card", get_jc_review_job_cards(wo.name)[0].name)
		job_card.start_timer(start_time="2031-03-07 10:00:00", employees=[{"employee": operator}])
		job_card.reload()
		job_card.append("time_logs", jc_review_log("2031-03-07 08:00:00", 60, 2, operator))

		job_card.complete_job_card(end_time="2031-03-07 11:00:00", qty=5, pending_qty=3)
		job_card.reload()

		self.assertEqual(job_card.total_completed_qty, 7)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_operation_cost_uses_each_job_card_workstation_rate(self):
		first_workstation = make_jc_review_workstation(hour_rate=600)
		second_workstation = make_jc_review_workstation(hour_rate=1200)
		operation = make_jc_review_operation(first_workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": first_workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		first_card = get_jc_review_job_cards(wo.name)[0]
		second_card = frappe.copy_doc(first_card)
		first_card.for_quantity = 5
		first_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 60, 5))
		first_card.submit()

		second_card.update({"workstation": second_workstation, "for_quantity": 5})
		second_card.set("time_logs", [jc_review_log("2031-03-03 10:00:00", 60, 5)])
		second_card.set("scheduled_time_logs", [])
		second_card.insert()
		second_card.submit()

		operation_cost = frappe.db.get_value(
			"Work Order Operation", {"parent": wo.name}, "actual_operating_cost"
		)
		self.assertEqual(operation_cost, 1800)

		second_card.cancel()
		operation_cost = frappe.db.get_value(
			"Work Order Operation", {"parent": wo.name}, "actual_operating_cost"
		)
		self.assertEqual(operation_cost, 600)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_operation_cost_of_job_card_without_hour_rate(self):
		workstation = make_jc_review_workstation(hour_rate=600)
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		first_card = get_jc_review_job_cards(wo.name)[0]
		second_card = frappe.copy_doc(first_card)
		first_card.for_quantity = 5
		first_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 60, 5))
		first_card.submit()
		# submitted before Job Cards stored their rate
		first_card.db_set("hour_rate", 0)

		second_card.for_quantity = 5
		second_card.set("time_logs", [jc_review_log("2031-03-03 10:00:00", 60, 5)])
		second_card.set("scheduled_time_logs", [])
		second_card.insert()
		second_card.submit()

		operation_cost = frappe.db.get_value(
			"Work Order Operation", {"parent": wo.name}, "actual_operating_cost"
		)
		self.assertEqual(operation_cost, 1200)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_operation_cost_of_job_card_without_hour_rate_on_alternate_workstation(self):
		workstation = make_jc_review_workstation(hour_rate=600)
		alternate_workstation = make_jc_review_workstation(hour_rate=300)
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		first_card = get_jc_review_job_cards(wo.name)[0]
		second_card = frappe.copy_doc(first_card)
		first_card.update({"workstation": alternate_workstation, "for_quantity": 5})
		first_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 60, 5))
		first_card.submit()
		# submitted before Job Cards stored their rate
		first_card.db_set("hour_rate", 0)

		second_card.for_quantity = 5
		second_card.set("time_logs", [jc_review_log("2031-03-03 10:00:00", 60, 5)])
		second_card.set("scheduled_time_logs", [])
		second_card.insert()
		second_card.submit()

		operation_cost = frappe.db.get_value(
			"Work Order Operation", {"parent": wo.name}, "actual_operating_cost"
		)
		self.assertEqual(operation_cost, 900)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_operation_cost_of_job_card_on_zero_rate_alternate_workstation(self):
		workstation = make_jc_review_workstation(hour_rate=600)
		zero_rate_workstation = make_jc_review_workstation(hour_rate=0)
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		first_card = get_jc_review_job_cards(wo.name)[0]
		second_card = frappe.copy_doc(first_card)
		first_card.for_quantity = 5
		first_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 60, 5))
		first_card.submit()

		second_card.update({"workstation": zero_rate_workstation, "for_quantity": 5})
		second_card.set("time_logs", [jc_review_log("2031-03-03 10:00:00", 60, 5)])
		second_card.set("scheduled_time_logs", [])
		second_card.insert()
		second_card.submit()

		operation_cost = frappe.db.get_value(
			"Work Order Operation", {"parent": wo.name}, "actual_operating_cost"
		)
		self.assertEqual(operation_cost, 600)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_manufacture_entry_needs_a_submitted_job_card(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rm_item, fg_item = make_jc_review_item(), make_jc_review_item()
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		bom = frappe.new_doc(
			"BOM",
			item=fg_item,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
			company="_Test Company",
		)
		bom.append("items", {"item_code": rm_item, "qty": 1, "operation_row_id": 1})
		bom.append(
			"operations",
			{
				"operation": operation,
				"workstation": workstation,
				"is_final_finished_good": 1,
				"skip_material_transfer": 1,
				"time_in_mins": 60,
			},
		)
		bom.insert()
		bom.submit()

		wo = make_work_order(bom.name, fg_item, 5, variant_items=[], use_multi_level_bom=0)
		wo.update(
			{
				"company": "_Test Company",
				"source_warehouse": "_Test Warehouse - _TC",
				"wip_warehouse": "_Test Warehouse 1 - _TC",
				"fg_warehouse": "_Test Warehouse 2 - _TC",
			}
		)
		wo.submit()

		job_card = get_jc_review_job_cards(wo.name)[0]
		self.assertRaisesRegex(
			frappe.ValidationError,
			"before making its Manufacture entry",
			job_card.make_stock_entry_for_semi_fg_item,
			True,
		)
		self.assertFalse(frappe.db.exists("Stock Entry", {"job_card": job_card.name, "docstatus": 1}))

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_workstation_capacity_counts_logs_of_other_employees(self):
		workstation = make_jc_review_workstation(capacity=1)
		operation = make_jc_review_operation(workstation)
		operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		fg_item = make_jc_review_item()
		first_card = get_jc_review_job_cards(
			make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1).name
		)[0]
		second_card = get_jc_review_job_cards(
			make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1).name
		)[0]

		first_card.append(
			"time_logs", jc_review_log("2031-03-03 17:20:00", 60, 10, make_jc_review_employee())
		)
		first_card.submit()

		second_card.append(
			"time_logs", jc_review_log("2031-03-03 17:50:00", 60, 10, make_jc_review_employee())
		)
		self.assertRaises(OverlapError, second_card.save)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_employee_cannot_log_overlapping_time_anywhere(self):
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		fg_item = make_jc_review_item()
		job_cards = []
		for _idx in range(2):
			workstation = make_jc_review_workstation(capacity=2)
			operation = make_jc_review_operation(workstation)
			operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
			wo = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
			job_cards.append(get_jc_review_job_cards(wo.name)[0])

		employee = make_jc_review_employee()
		first_card, second_card = job_cards
		first_card.append("time_logs", jc_review_log("2031-03-04 08:00:00", 60, 10, employee))
		first_card.save()

		second_card.append("time_logs", jc_review_log("2031-03-04 08:30:00", 60, 10, employee))
		self.assertRaisesRegex(OverlapError, "is already working", second_card.save)

		first_card.append("time_logs", jc_review_log("2031-03-04 08:00:00", 60, 0, employee))
		self.assertRaisesRegex(OverlapError, "is already working", first_card.save)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_running_job_keeps_its_workstation_busy(self):
		running_card, second_card = make_jc_review_job_cards(make_jc_review_workstation(capacity=1), 2)

		running_card.start_timer(
			start_time="2031-03-04 08:00:00", employees=[{"employee": make_jc_review_employee()}]
		)
		second_card.append(
			"time_logs", {"from_time": "2031-03-04 08:30:00", "employee": make_jc_review_employee()}
		)
		self.assertRaises(OverlapError, second_card.save)

		second_card.reload()
		second_card.append("time_logs", jc_review_log("2031-03-04 08:30:00", 30, 10))
		self.assertRaises(OverlapError, second_card.save)

		# a qty-only time log takes no workstation time
		second_card.reload()
		second_card.append("time_logs", {"completed_qty": 10})
		second_card.save()

		running_card.reload()
		running_card.complete_job_card(
			qty=10, for_quantity=10, pending_qty=0, process_loss_qty=0, end_time="2031-03-04 09:30:00"
		)
		self.assertEqual(frappe.db.get_value("Job Card", running_card.name, "total_completed_qty"), 10)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_running_job_takes_one_slot_of_its_workstation(self):
		running_card, first_card, second_card = make_jc_review_job_cards(
			make_jc_review_workstation(capacity=2), 3
		)
		running_card.start_timer(
			start_time="2031-03-05 08:00:00", employees=[{"employee": make_jc_review_employee()}]
		)
		first_card.append("time_logs", jc_review_log("2031-03-05 08:00:00", 60))
		first_card.save()

		second_card.append("time_logs", jc_review_log("2031-03-05 08:30:00", 60))
		self.assertRaises(OverlapError, second_card.save)

		second_card.reload()
		second_card.append("time_logs", jc_review_log("2031-03-05 09:00:00", 60))
		second_card.save()

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_two_operators_on_one_job_charge_the_workstation_once(self):
		workstation = make_jc_review_workstation(hour_rate=600, capacity=1)
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-05 08:00:00", 60, 0, make_jc_review_employee()))
		job_card.append("time_logs", jc_review_log("2031-03-05 08:00:00", 60, 10, make_jc_review_employee()))
		job_card.submit()

		self.assertEqual(job_card.total_time_in_mins, 60)
		operation_row = frappe.db.get_value(
			"Work Order Operation",
			{"parent": wo.name},
			["actual_operation_time", "actual_operating_cost"],
			as_dict=True,
		)
		self.assertEqual(
			(operation_row.actual_operation_time, operation_row.actual_operating_cost), (60, 600)
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_timer_actions_without_a_time_use_now(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.start_timer()
		job_card.reload()
		self.assertEqual([bool(log.to_time) for log in job_card.time_logs], [False])

		job_card.pause_job()
		job_card.reload()
		self.assertEqual([bool(log.to_time) for log in job_card.time_logs], [True])
		self.assertRaises(frappe.ValidationError, job_card.start_timer)

		job_card.resume_job()
		job_card.reload()
		self.assertEqual([bool(log.to_time) for log in job_card.time_logs], [True, False])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_inserted_without_items_gets_them(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		raw_material = make_jc_review_item()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = reinsert_jc_review_job_card_without_items(get_jc_review_job_cards(wo.name)[0])

		job_card.reload()
		self.assertEqual(
			[(row.item_code, row.stock_uom, row.item_group) for row in job_card.items],
			[(raw_material, "Nos", "Products")],
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_inserted_for_a_repeated_operation_gets_only_its_row_materials(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		first_material, second_material = make_jc_review_item(), make_jc_review_item()
		operation_row = {"operation": operation, "workstation": workstation, "time_in_mins": 60}
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[
				{"item_code": first_material, "qty": 1, "operation": operation, "operation_row_id": 1},
				{"item_code": second_material, "qty": 1, "operation": operation, "operation_row_id": 2},
			],
			[operation_row, dict(operation_row)],
			transfer_material_against="Job Card",
		)

		job_card = reinsert_jc_review_job_card_without_items(get_jc_review_job_cards(wo.name)[1])

		self.assertEqual(job_card.operation_row_id, 2)
		self.assertEqual([row.item_code for row in job_card.items], [second_material])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_moved_to_another_operation_gets_its_materials(self):
		workstation = make_jc_review_workstation()
		first_operation = make_jc_review_operation(workstation)
		second_operation = make_jc_review_operation(workstation)
		first_material, second_material = make_jc_review_item(), make_jc_review_item()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[
				{"item_code": first_material, "qty": 1, "operation": first_operation, "operation_row_id": 1},
				{
					"item_code": second_material,
					"qty": 1,
					"operation": second_operation,
					"operation_row_id": 2,
				},
			],
			[
				{"operation": first_operation, "workstation": workstation, "time_in_mins": 60},
				{"operation": second_operation, "workstation": workstation, "time_in_mins": 60},
			],
			transfer_material_against="Job Card",
		)
		first_card, second_card = get_jc_review_job_cards(wo.name)
		frappe.delete_doc("Job Card", second_card.name)

		first_card.operation = second_operation
		first_card.operation_id = second_card.operation_id
		first_card.for_quantity = 5
		first_card.save()

		self.assertEqual(first_card.operation_row_id, 2)
		self.assertEqual([row.item_code for row in first_card.items], [second_material])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_pending_qty_cannot_exceed_what_is_left(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-06 08:00:00", 60, 8))
		job_card.pending_qty = 5
		self.assertRaisesRegex(frappe.ValidationError, "cannot be more than", job_card.save)

		job_card.reload()
		job_card.append("time_logs", jc_review_log("2031-03-06 08:00:00", 60, 8))
		job_card.pending_qty = 1
		job_card.save()
		self.assertEqual(job_card.process_loss_qty, 1)

		job_card.pending_qty = -1
		self.assertRaises(frappe.NonNegativeError, job_card.save)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_with_materials_partly_transferred_cannot_be_submitted(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		first_item, second_item = make_jc_review_item(), make_jc_review_item()
		for item_code in (first_item, second_item):
			make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=50, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[
				{"item_code": first_item, "qty": 2, "operation": operation},
				{"item_code": second_item, "qty": 3, "operation": operation},
			],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]

		transfer = make_stock_entry_from_jc(job_card.name)
		transfer.items = [row for row in transfer.items if row.item_code == first_item]
		transfer.submit()

		job_card.reload()
		job_card.append("time_logs", jc_review_log("2031-03-07 08:00:00", 60, 10))
		self.assertRaisesRegex(frappe.ValidationError, "Move the raw materials", job_card.submit)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_with_lowered_required_qty_can_be_submitted_after_its_transfer(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		raw_material = make_jc_review_item()
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 3, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=1,
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.items[0].required_qty = 2
		job_card.save()
		frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()

		job_card.reload()
		job_card.append("time_logs", jc_review_log("2031-03-07 08:00:00", 60, 1))
		job_card.submit()

		self.assertEqual(job_card.docstatus, 1)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_lowered_by_previous_loss_can_be_submitted_after_its_transfer(self):
		workstation = make_jc_review_workstation()
		first_operation = make_jc_review_operation(workstation)
		second_operation = make_jc_review_operation(workstation)
		raw_material = make_jc_review_item()
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=30, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 3, "operation": second_operation}],
			[
				{
					"operation": first_operation,
					"workstation": workstation,
					"time_in_mins": 60,
					"sequence_id": 1,
				},
				{
					"operation": second_operation,
					"workstation": workstation,
					"time_in_mins": 60,
					"sequence_id": 2,
				},
			],
			transfer_material_against="Job Card",
		)
		first, second = get_jc_review_job_cards(wo.name)
		first.append("time_logs", jc_review_log("2031-03-07 08:00:00", 60, 8))
		first.save()
		first.submit()

		transfer = frappe.get_doc(make_stock_entry_from_jc(second.name))
		transfer.fg_completed_qty = 8
		transfer.items[0].qty = 24
		transfer.submit()

		second.reload()
		second.append("time_logs", jc_review_log("2031-03-07 10:00:00", 60, 8))
		second.save()
		second.submit()

		self.assertEqual((second.docstatus, second.for_quantity), (1, 8))

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_with_fractional_material_can_be_submitted_after_full_transfer(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		raw_material = make_jc_review_item(stock_uom="Kg")
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=1,
			bom_quantity=3,
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()

		job_card.reload()
		job_card.append("time_logs", jc_review_log("2031-03-07 08:00:00", 60, 1))
		job_card.submit()

		self.assertEqual(job_card.docstatus, 1)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 3})
	def test_full_transfer_of_a_required_qty_with_more_decimals_than_float_precision(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		raw_material = make_jc_review_item(stock_uom="Kg")
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=2,
			bom_quantity=3,
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()  # 2/3 Kg

		job_card.reload()
		self.assertEqual(job_card.items[0].transferred_qty, 0.667)
		self.assertEqual(job_card.status, "Material Transferred")

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_split_job_cards_with_fractional_material_can_be_submitted_after_full_transfer(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation, create_job_card_based_on_batch_size=1, batch_size=1)
		raw_material = make_jc_review_item(stock_uom="Kg")
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=3,
			bom_quantity=3,
			transfer_material_against="Job Card",
		)
		job_cards = get_jc_review_job_cards(wo.name)
		self.assertEqual(len(job_cards), 3)
		for index, job_card in enumerate(job_cards):
			frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()
			job_card.reload()
			job_card.append("time_logs", jc_review_log(f"2031-03-07 0{index}:00:00", 60, 1))
			job_card.submit()

		self.assertEqual([job_card.docstatus for job_card in job_cards], [1, 1, 1])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_last_split_job_card_transfers_the_rounding_remainder(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation, create_job_card_based_on_batch_size=1, batch_size=1)
		raw_material = make_jc_review_item(stock_uom="Kg")
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=3,
			bom_quantity=3,
			transfer_material_against="Job Card",
		)
		for index, job_card in enumerate(get_jc_review_job_cards(wo.name)):
			frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()
			job_card.reload()
			job_card.append("time_logs", jc_review_log(f"2031-03-07 0{index}:00:00", 60, 1))
			job_card.submit()

		wo.reload()
		self.assertEqual(wo.required_items[0].transferred_qty, 1)
		manufacture = frappe.get_doc(make_stock_entry_for_work_order(wo.name, "Manufacture", 3))
		manufacture.submit()
		self.assertEqual(manufacture.docstatus, 1)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_split_job_card_raised_above_operation_qty_gets_its_full_share(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation, create_job_card_based_on_batch_size=1, batch_size=5)
		raw_material = make_jc_review_item(stock_uom="Kg")

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=10,
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[1]
		job_card.for_quantity = 6
		job_card.items = []
		job_card.get_required_items()

		self.assertEqual(job_card.items[0].required_qty, 6)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_for_quantity_raised_after_transfer_keeps_transferred_items(self):
		job_card = make_jc_review_transferred_job_card()
		item_row = job_card.items[0].name
		job_card.for_quantity = 4
		job_card.save()
		frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()

		job_card.reload()
		self.assertEqual(job_card.items[0].name, item_row)
		self.assertEqual(job_card.items[0].transferred_qty, 8)
		job_card.append("time_logs", jc_review_log("2031-03-09 00:00:00", 60, 4))
		job_card.submit()

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_for_quantity_lowered_after_transfer_keeps_transferred_requirement(self):
		job_card = make_jc_review_transferred_job_card()
		job_card.for_quantity = 1
		job_card.save()
		self.assertEqual(job_card.items[0].required_qty, 4)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_for_quantity_change_drops_untransferred_rows_the_operation_does_not_need(self):
		job_card = make_jc_review_transferred_job_card()
		item_row = job_card.items[0].name
		job_card.append("items", {"item_code": make_jc_review_item(), "required_qty": 5})
		job_card.for_quantity = 4
		job_card.save()

		self.assertEqual([row.name for row in job_card.items], [item_row])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 0, "mins_between_operations": 10}
	)
	def test_pushed_back_operation_is_scheduled_for_its_whole_time(self):
		workstation = make_jc_review_workstation()
		rm_item = make_jc_review_item()

		def make_work_order(minutes_per_unit, planned_start_date):
			return make_jc_review_work_order(
				make_jc_review_item(),
				[{"item_code": rm_item, "qty": 1}],
				[
					{
						"operation": make_jc_review_operation(workstation),
						"workstation": workstation,
						"time_in_mins": minutes,
					}
					for minutes in minutes_per_unit
				],
				planned_start_date=planned_start_date,
			)

		make_work_order([6], "2031-03-03 07:20:00")
		wo = make_work_order([6, 3], "2031-03-03 08:00:00")

		self.assertEqual(
			[
				[(str(row.from_time), str(row.to_time)) for row in job_card.scheduled_time_logs]
				for job_card in get_jc_review_job_cards(wo.name)
			],
			[
				[("2031-03-03 08:30:00", "2031-03-03 09:30:00")],
				[("2031-03-03 09:40:00", "2031-03-03 10:10:00")],
			],
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 0, "mins_between_operations": 10}
	)
	def test_batch_job_cards_are_scheduled_for_their_share_of_the_time(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation, create_job_card_based_on_batch_size=1, batch_size=5)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 30, "batch_size": 5}],
			planned_start_date="2031-03-03 08:00:00",
		)

		job_cards = get_jc_review_job_cards(wo.name)
		self.assertEqual([job_card.time_required for job_card in job_cards], [30, 30])
		self.assertEqual(
			[[(str(row.from_time), str(row.to_time)) for row in jc.scheduled_time_logs] for jc in job_cards],
			[
				[("2031-03-03 08:00:00", "2031-03-03 08:30:00")],
				[("2031-03-03 08:40:00", "2031-03-03 09:10:00")],
			],
		)
		wo.reload()
		self.assertEqual(str(wo.planned_end_date), "2031-03-03 09:10:00")
		self.assertEqual(str(wo.operations[0].planned_start_time), "2031-03-03 08:00:00")

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 0, "mins_between_operations": 10}
	)
	def test_batch_operation_spans_job_cards_scheduled_out_of_order(self):
		workstation = make_jc_review_workstation()
		make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[
				{
					"operation": make_jc_review_operation(workstation),
					"workstation": workstation,
					"time_in_mins": 3,
				}
			],
			planned_start_date="2031-03-03 08:30:00",
		)
		operation = make_jc_review_operation(workstation, create_job_card_based_on_batch_size=1, batch_size=5)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 50, "batch_size": 5}],
			qty=11,
			planned_start_date="2031-03-03 08:00:00",
		)

		# the 10 minute card for the last unit fits before the 08:30 booking
		self.assertEqual(
			[str(job_card.expected_start_date) for job_card in get_jc_review_job_cards(wo.name)],
			["2031-03-03 09:10:00", "2031-03-03 10:10:00", "2031-03-03 08:00:00"],
		)
		wo.reload()
		self.assertEqual(
			(str(wo.operations[0].planned_start_time), str(wo.operations[0].planned_end_time)),
			("2031-03-03 08:00:00", "2031-03-03 11:00:00"),
		)
		self.assertEqual(str(wo.planned_end_date), "2031-03-03 11:00:00")

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"disable_capacity_planning": 0, "mins_between_operations": 10, "allow_overtime": 0},
	)
	def test_float_noise_does_not_book_another_working_hour_slot(self):
		for time_in_mins, qty, start, expected in [
			# 60 / 29 * 29 is 60.00000000000001
			(60, 29, "2031-03-03 11:00:00", [("2031-03-03 11:00:00", "2031-03-03 12:00:00")]),
			# 256.1 - 16.1 - 240 leaves 2.8e-14 minutes
			(
				256.1,
				1,
				"2031-03-03 11:43:54",
				[
					("2031-03-03 11:43:54", "2031-03-03 12:00:00"),
					("2031-03-03 13:00:00", "2031-03-03 17:00:00"),
				],
			),
		]:
			workstation = frappe.get_doc("Workstation", make_jc_review_workstation())
			workstation.append("working_hours", {"start_time": "08:00:00", "end_time": "12:00:00"})
			workstation.append("working_hours", {"start_time": "13:00:00", "end_time": "17:00:00"})
			workstation.save()
			operation = {
				"operation": make_jc_review_operation(workstation.name),
				"workstation": workstation.name,
				"time_in_mins": time_in_mins,
				"fixed_time": 1,
			}
			wo = make_jc_review_work_order(
				make_jc_review_item(),
				[{"item_code": make_jc_review_item(), "qty": 1}],
				[operation],
				qty=qty,
				planned_start_date=start,
			)

			job_card = get_jc_review_job_cards(wo.name)[0]
			self.assertEqual(
				[(str(row.from_time), str(row.to_time)) for row in job_card.scheduled_time_logs], expected
			)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"disable_capacity_planning": 1, "overproduction_percentage_for_work_order": 100},
	)
	def test_split_job_cards_keep_rounded_shares_on_recalculation_and_submit(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation, create_job_card_based_on_batch_size=1, batch_size=1)
		raw_material = make_jc_review_item(stock_uom="Kg")
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 2, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=3,
			bom_quantity=3,
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[1]
		for for_quantity in (2, 1):
			job_card.for_quantity = for_quantity
			job_card.items = []
			job_card.get_required_items()
			job_card.save()

		job_cards = get_jc_review_job_cards(wo.name)
		self.assertEqual(flt(sum(job_card.items[0].required_qty for job_card in job_cards), 3), 2)
		for index, job_card in enumerate(job_cards):
			frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()
			job_card.reload()
			job_card.append("time_logs", jc_review_log(f"2031-03-08 0{index}:00:00", 60, 1))
			job_card.submit()

		self.assertEqual([job_card.docstatus for job_card in job_cards], [1, 1, 1])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_repeated_operation_gets_only_its_own_materials(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		first_item, second_item = make_jc_review_item(), make_jc_review_item()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[
				{"item_code": first_item, "qty": 1, "operation": cutting, "operation_row_id": 1},
				{"item_code": second_item, "qty": 2, "operation": cutting, "operation_row_id": 3},
			],
			[
				{"operation": cutting, "workstation": workstation, "time_in_mins": 60},
				{"operation": welding, "workstation": workstation, "time_in_mins": 60},
				{"operation": cutting, "workstation": workstation, "time_in_mins": 60},
			],
			qty=5,
			transfer_material_against="Job Card",
		)

		items_by_row = {
			job_card.operation_row_id: [(row.item_code, row.required_qty) for row in job_card.items]
			for job_card in get_jc_review_job_cards(wo.name)
		}
		self.assertEqual(items_by_row[1], [(first_item, 5)])
		self.assertEqual(items_by_row[3], [(second_item, 10)])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_earlier_operation_cannot_be_undone_after_the_next_one(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[
				{"operation": cutting, "workstation": workstation, "time_in_mins": 60},
				{"operation": welding, "workstation": workstation, "time_in_mins": 60},
			],
			skip_transfer=1,
		)

		first_card, second_card = get_jc_review_job_cards(wo.name)
		first_card.append("time_logs", jc_review_log("2031-03-08 08:00:00", 60, 10))
		first_card.submit()
		second_card.append("time_logs", jc_review_log("2031-03-08 10:00:00", 60, 10))
		second_card.submit()

		self.assertRaises(OperationSequenceError, first_card.cancel)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_cancelled_or_closed_work_order_discards_its_draft_job_cards(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
		fg_item = make_jc_review_item()

		cancelled = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
		cancelled.cancel()
		closed = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
		close_work_order(closed.name, "Closed")

		for wo in (cancelled, closed):
			job_cards = frappe.get_all(
				"Job Card", filters={"work_order": wo.name}, fields=["docstatus", "status"]
			)
			self.assertEqual([(row.docstatus, row.status) for row in job_cards], [(2, "Cancelled")])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_make_time_log_refuses_submitted_job_card(self):
		from erpnext.manufacturing.doctype.job_card.job_card import make_time_log

		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-09 08:00:00", 60, 10))
		job_card.submit()
		time_logs = frappe.db.count("Job Card Time Log", {"parent": job_card.name})

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Submitted Job Card cannot be processed",
			make_time_log,
			{"job_card_id": job_card.name, "start_time": "2031-03-09 10:00:00"},
		)
		self.assertEqual(frappe.db.count("Job Card Time Log", {"parent": job_card.name}), time_logs)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_make_time_log_validates_time_logs(self):
		from erpnext.manufacturing.doctype.job_card.job_card import make_time_log

		workstation = make_jc_review_workstation(capacity=1)
		operation = make_jc_review_operation(workstation)
		first_card, second_card = (
			get_jc_review_job_cards(
				make_jc_review_work_order(
					make_jc_review_item(),
					[{"item_code": make_jc_review_item(), "qty": 1}],
					[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
					skip_transfer=1,
				).name
			)[0]
			for _ in range(2)
		)
		first_card.append("time_logs", jc_review_log("2031-03-10 08:00:00", 60))
		first_card.save()

		self.assertRaises(
			OverlapError,
			make_time_log,
			{"job_card_id": second_card.name, "start_time": "2031-03-10 08:30:00"},
		)

		make_time_log({"job_card_id": second_card.name, "start_time": "2031-03-10 10:00:00"})
		self.assertRaisesRegex(
			frappe.ValidationError,
			"From time must be less than to time",
			make_time_log,
			{"job_card_id": second_card.name, "complete_time": "2031-03-10 09:30:00"},
		)

		make_time_log(
			{"job_card_id": second_card.name, "complete_time": "2031-03-10 11:00:00", "completed_qty": 1}
		)
		second_card.reload()
		self.assertEqual(second_card.time_logs[0].time_in_mins, 60)
		self.assertEqual(second_card.total_completed_qty, 1)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_lookups_follow_work_order_user_permissions(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		from erpnext.manufacturing.doctype.job_card.job_card import get_job_details, get_operation_details

		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
		fg_item = make_jc_review_item()
		allowed = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
		restricted = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
		restricted_card = get_jc_review_job_cards(restricted.name)[0]
		restricted_card.append("time_logs", jc_review_log("2031-03-10 08:00:00", 60, 0))
		restricted_card.save()

		user = create_user("jc-lookup-restricted@example.com", "Manufacturing User")
		add_user_permission("Work Order", allowed.name, user.name)

		with self.set_user(user.name):
			self.assertEqual(get_job_details(None, None, {"work_order": restricted.name}), [])
			self.assertRaises(frappe.PermissionError, get_operation_details, restricted.name, operation)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_calendar_is_set_filter_on_a_date_field(self):
		from erpnext.manufacturing.doctype.job_card.job_card import get_job_details

		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
		work_order = make_jc_review_work_order(make_jc_review_item(), rows, operations, skip_transfer=1)
		card = get_jc_review_job_cards(work_order.name)[0]
		card.append("time_logs", jc_review_log("2031-03-10 08:00:00", 60, 0))
		card.save()
		card.db_set("expected_start_date", None)

		def calendar_cards(operator):
			filters = [["work_order", "=", work_order.name], ["expected_start_date", "is", operator]]
			return [event["name"] for event in get_job_details(None, None, frappe.as_json(filters))]

		self.assertEqual(calendar_cards("not set"), [card.name])
		self.assertEqual(calendar_cards("set"), [])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_plant_run_inspection_only_for_permitted_draft_job_cards(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		from erpnext.manufacturing.doctype.work_order.services.plant_run.inspection import (
			submit_quality_inspection,
		)

		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
		fg_item = make_jc_review_item()
		allowed = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
		restricted = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)

		submitted_card = get_jc_review_job_cards(allowed.name)[0]
		submitted_card.append("time_logs", jc_review_log("2031-03-11 08:00:00", 60, 10))
		submitted_card.submit()
		self.assertRaisesRegex(
			frappe.ValidationError, "only to a draft Job Card", submit_quality_inspection, submitted_card.name
		)

		user = create_user("jc-inspection-restricted@example.com", "Manufacturing User", "Quality Manager")
		add_user_permission("Work Order", allowed.name, user.name)
		restricted_card = get_jc_review_job_cards(restricted.name)[0]
		with self.set_user(user.name):
			self.assertRaises(frappe.PermissionError, submit_quality_inspection, restricted_card.name)

		self.assertFalse(frappe.db.get_value("Job Card", restricted_card.name, "quality_inspection"))

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_second_material_transfer_maps_only_pending_rows(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		first_item, second_item = make_jc_review_item(), make_jc_review_item()
		for item_code in (first_item, second_item):
			make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=50, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[
				{"item_code": first_item, "qty": 2, "operation": operation},
				{"item_code": second_item, "qty": 3, "operation": operation},
			],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]

		transfer = make_stock_entry_from_jc(job_card.name)
		transfer.items = [row for row in transfer.items if row.item_code == first_item]
		transfer.submit()

		next_transfer = make_stock_entry_from_jc(job_card.name)
		self.assertEqual([(row.item_code, row.qty) for row in next_transfer.items], [(second_item, 30)])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_corrective_job_card_after_process_loss(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rework = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-12 08:00:00", 60, 8))
		job_card.save()
		job_card.submit()
		self.assertEqual(job_card.process_loss_qty, 2)

		corrective = make_corrective_job_card(job_card.name, operation=rework, for_operation=operation)
		corrective.insert()
		self.assertEqual((corrective.process_loss_qty, corrective.pending_qty), (0, 0))

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_submitted_job_card_time_logs_and_pending_qty_are_locked(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-13 08:00:00", 60, 10))
		job_card.submit()

		job_card.time_logs[0].completed_qty = 3
		self.assertRaises(frappe.UpdateAfterSubmitError, job_card.save)

		job_card.reload()
		job_card.pending_qty = 7
		self.assertRaises(frappe.UpdateAfterSubmitError, job_card.save)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_started_without_employee_records_time(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)
		job_card = get_jc_review_job_cards(wo.name)[0]

		job_card.start_timer(start_time="2031-03-14 08:00:00")
		job_card.reload()
		self.assertEqual(len(job_card.time_logs), 1)

		job_card.complete_job_card(qty=10, end_time="2031-03-14 09:00:00")
		job_card.reload()
		self.assertEqual((job_card.total_completed_qty, job_card.total_time_in_mins), (10, 60))

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_material_request_is_capped_at_required_qty(self):
		workstation = make_jc_review_workstation()
		first_operation = make_jc_review_operation(workstation)
		second_operation = make_jc_review_operation(workstation)
		rm_item = make_jc_review_item()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[
				{"item_code": rm_item, "qty": 3, "operation": first_operation},
				{"item_code": rm_item, "qty": 2, "operation": second_operation},
			],
			[
				{"operation": first_operation, "workstation": workstation, "time_in_mins": 60},
				{"operation": second_operation, "workstation": workstation, "time_in_mins": 60},
			],
			transfer_material_against="Job Card",
		)
		first_card = get_jc_review_job_cards(wo.name)[0]

		first_request = make_material_request(first_card.name)
		first_request.schedule_date = today()
		first_request.submit()

		# a fully requested card leaves nothing to prefill
		self.assertFalse(make_material_request(first_card.name).items)

		# the work order still has 20 pending for the second operation
		duplicate = frappe.copy_doc(first_request)
		duplicate.items[0].qty = 20
		self.assertRaises(frappe.ValidationError, duplicate.submit)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_material_request_prefills_only_pending_qty(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		first_item, second_item = make_jc_review_item(), make_jc_review_item()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[
				{"item_code": first_item, "qty": 2, "operation": operation},
				{"item_code": second_item, "qty": 1, "operation": operation},
			],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]

		first_request = make_material_request(job_card.name)
		first_request.schedule_date = today()
		first_request.items = [row for row in first_request.items if row.item_code == first_item]
		first_request.items[0].qty = 5
		first_request.submit()

		second_request = make_material_request(job_card.name)
		self.assertEqual(
			sorted((row.item_code, row.qty) for row in second_request.items),
			sorted([(first_item, 15), (second_item, 10)]),
		)
		second_request.schedule_date = today()
		second_request.submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 1, "job_card_excess_transfer": 1}
	)
	def test_job_card_material_request_is_not_capped_with_excess_transfer(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 2, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]

		for _ in range(2):
			material_request = make_material_request(job_card.name)
			material_request.schedule_date = today()
			material_request.submit()

		self.assertEqual(material_request.docstatus, 1)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 1, "job_card_excess_transfer": 1}
	)
	def test_job_card_material_request_prefills_pending_qty_with_excess_transfer(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 2, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]

		first_request = make_material_request(job_card.name)
		first_request.schedule_date = today()
		first_request.items[0].qty = 5
		first_request.submit()

		second_request = make_material_request(job_card.name)
		self.assertEqual(second_request.items[0].qty, 15)
		second_request.schedule_date = today()
		second_request.submit()

		# nothing pending falls back to the full required qty
		self.assertEqual(make_material_request(job_card.name).items[0].qty, 20)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_material_request_updates_job_card_requested_qty(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rm_item = make_jc_review_item()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": rm_item, "qty": 2, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]

		material_request = make_material_request(job_card.name)
		material_request.schedule_date = today()
		material_request.submit()
		self.assertEqual(frappe.db.get_value("Job Card", job_card.name, "requested_qty"), 10)

		material_request.cancel()
		self.assertEqual(frappe.db.get_value("Job Card", job_card.name, "requested_qty"), 0)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_material_requests_skip_work_order_pending_check(self):
		workstation = make_jc_review_workstation()
		first_operation = make_jc_review_operation(workstation)
		second_operation = make_jc_review_operation(workstation)
		rm_item = make_jc_review_item()
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=50, basic_rate=100)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[
				{"item_code": rm_item, "qty": 3, "operation": first_operation},
				{"item_code": rm_item, "qty": 2, "operation": second_operation},
			],
			[
				{"operation": first_operation, "workstation": workstation, "time_in_mins": 60},
				{"operation": second_operation, "workstation": workstation, "time_in_mins": 60},
			],
			transfer_material_against="Job Card",
		)
		first_card, second_card = get_jc_review_job_cards(wo.name)

		first_request = make_material_request(first_card.name)
		first_request.schedule_date = today()
		first_request.submit()

		transfer = make_stock_entry_from_jc(first_card.name)
		transfer.insert()
		transfer.submit()

		second_request = make_material_request(second_card.name)
		second_request.schedule_date = today()
		second_request.submit()

		self.assertEqual(second_request.docstatus, 1)
		self.assertEqual(
			frappe.get_all("Work Order Item", filters={"parent": wo.name}, pluck="requested_qty"), [0, 0]
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_two_operators_on_one_card_take_one_workstation_slot(self):
		workstation = make_jc_review_workstation(capacity=2)
		operation = make_jc_review_operation(workstation)
		operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		fg_item = make_jc_review_item()
		first_card = get_jc_review_job_cards(
			make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1).name
		)[0]
		second_card = get_jc_review_job_cards(
			make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1).name
		)[0]

		first_card.append("time_logs", jc_review_log("2031-03-15 08:00:00", 60, 0, make_jc_review_employee()))
		first_card.append(
			"time_logs", jc_review_log("2031-03-15 08:00:00", 60, 10, make_jc_review_employee())
		)
		first_card.submit()

		second_card.append(
			"time_logs", jc_review_log("2031-03-15 08:00:00", 60, 10, make_jc_review_employee())
		)
		second_card.save()
		self.assertEqual(len(second_card.time_logs), 1)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_employee_overlap_hides_a_job_card_the_user_cannot_read(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		fg_item = make_jc_review_item()
		cards = []
		for _idx in range(2):
			workstation = make_jc_review_workstation()
			operation = make_jc_review_operation(workstation)
			operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
			wo = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
			cards.append(get_jc_review_job_cards(wo.name)[0])

		allowed_card, restricted_card = cards
		employee = make_jc_review_employee()
		restricted_card.append("time_logs", jc_review_log("2031-03-16 08:00:00", 60, 0, employee))
		restricted_card.save()

		user = create_user("jc-overlap-restricted@example.com", "Manufacturing User")
		add_user_permission("Work Order", allowed_card.work_order, user.name)
		with self.set_user(user.name):
			card = frappe.get_doc("Job Card", allowed_card.name)
			card.append("time_logs", jc_review_log("2031-03-16 08:30:00", 60, 0, employee))
			with self.assertRaises(OverlapError) as error:
				card.save()

		self.assertNotIn(restricted_card.name, str(error.exception))


def create_bom_with_multiple_operations():
	"Create a BOM with multiple operations and Material Transfer against Job Card"
	from erpnext.manufacturing.doctype.operation.test_operation import make_operation

	test_record = frappe.get_test_records("BOM")[2]
	bom_doc = frappe.get_doc(test_record)

	row = {
		"operation": "Test Operation A",
		"workstation": "_Test Workstation A",
		"hour_rate_rent": 300,
		"time_in_mins": 60,
	}
	make_workstation(row)
	make_operation(row)

	bom_doc.append(
		"operations",
		{
			"operation": "Test Operation A",
			"description": "Test Operation A",
			"workstation": "_Test Workstation A",
			"hour_rate": 300,
			"time_in_mins": 60,
			"operating_cost": 100,
		},
	)

	bom_doc.transfer_material_against = "Job Card"
	bom_doc.save()
	bom_doc.submit()

	return bom_doc


def make_wo_with_transfer_against_jc():
	"Create a WO with multiple operations and Material Transfer against Job Card"

	work_order = make_wo_order_test_record(
		item="_Test FG Item 2",
		qty=4,
		transfer_material_against="Job Card",
		source_warehouse="Stores - _TC",
		do_not_submit=True,
	)
	work_order.required_items[0].operation = "Test Operation A"
	work_order.required_items[1].operation = "_Test Operation 1"
	work_order.submit()

	return work_order


def create_semi_fg_bom(semi_fg_item, raw_item, inspection_required):
	bom = frappe.new_doc("BOM")
	bom.company = "Wind Power LLC"
	bom.item = semi_fg_item
	bom.quantity = 1
	bom.inspection_required = inspection_required
	bom.append("items", {"item_code": raw_item, "qty": 1})
	bom.submit()
	return bom.name


class TestJobCardLogic(ERPNextTestSuite):
	"""Field-level validations and pure quantity/capacity helpers, exercised on the
	document directly so they don't need a Work Order / BOM (the integration suite does)."""

	def test_processing_a_submitted_or_cancelled_card_is_blocked(self):
		submitted = frappe.new_doc("Job Card")
		submitted.docstatus = 1
		self.assertRaises(frappe.ValidationError, submitted.validate_docstatus)

		cancelled = frappe.new_doc("Job Card")
		cancelled.docstatus = 2
		self.assertRaises(frappe.ValidationError, cancelled.validate_docstatus)

	def test_complete_job_card_qty_guards(self):
		jc = frappe.new_doc("Job Card")
		jc.for_quantity = 5
		jc.validate_complete_job_card_qty(frappe._dict(pending_qty=3))  # within range -> passes
		self.assertRaises(frappe.ValidationError, jc.validate_complete_job_card_qty, frappe._dict(qty=-1))
		self.assertRaises(
			frappe.ValidationError, jc.validate_complete_job_card_qty, frappe._dict(pending_qty=-1)
		)
		self.assertRaises(
			frappe.ValidationError, jc.validate_complete_job_card_qty, frappe._dict(process_loss_qty=-1)
		)
		self.assertRaises(
			frappe.ValidationError, jc.validate_complete_job_card_qty, frappe._dict(pending_qty=10)
		)

	def test_completed_qty_sums_without_float_noise(self):
		jc = frappe.new_doc("Job Card")
		jc.total_completed_qty = 0.2
		with patch.object(jc, "get_current_operation_data", return_value=[frappe._dict(completed_qty=0.1)]):
			self.assertEqual(jc.get_current_operation_completed_qty(), 0.3)

		jc.update(
			{"for_quantity": 0.8, "total_completed_qty": 0.7, "process_loss_qty": 0.1, "manufactured_qty": 0}
		)
		jc.set_finished_good_status()
		self.assertEqual(jc.status, "To Manufacture")

	def test_qty_in_messages_carries_the_uom(self):
		jc = frappe.new_doc("Job Card")
		jc.stock_uom = "Nos"

		self.assertEqual(jc.get_qty_with_uom(5), "5.0 Nos")
		self.assertEqual(jc.get_qty_with_uom(0), "0.0 Nos")

	def test_completion_qty_split_must_add_up(self):
		jc = frappe.new_doc("Job Card")
		jc.for_quantity = 5

		# 3 completed + 2 pending + 0 lost == 5 to manufacture -> passes
		jc.validate_complete_job_card_qty(
			frappe._dict(for_quantity=5, qty=3, pending_qty=2, process_loss_qty=0)
		)
		jc.validate_complete_job_card_qty(
			frappe._dict(for_quantity=5, qty=0, pending_qty=0, process_loss_qty=5)
		)
		jc.validate_complete_job_card_qty(
			frappe._dict(for_quantity=5, qty=0, pending_qty=5, process_loss_qty=0)
		)

		self.assertRaises(
			frappe.ValidationError,
			jc.validate_complete_job_card_qty,
			frappe._dict(for_quantity=3, qty=3, pending_qty=2, process_loss_qty=0),
		)

	def test_completed_qty_must_reconcile_with_for_quantity(self):
		jc = frappe.new_doc("Job Card")
		jc.for_quantity = 10
		jc.total_completed_qty = 6
		jc.process_loss_qty = 0
		jc.pending_qty = 0
		# 6 + 0 + 0 != 10 -> throws
		self.assertRaises(frappe.ValidationError, jc.validate_completed_qty_matches_for_quantity)
		# completed + loss + pending == for_quantity -> passes
		jc.pending_qty = 4
		jc.validate_completed_qty_matches_for_quantity()

	def test_set_process_loss(self):
		jc = frappe.new_doc("Job Card")
		jc.for_quantity = 10
		jc.total_completed_qty = 6
		jc.pending_qty = 1
		jc.set_process_loss()
		self.assertEqual(jc.process_loss_qty, 3)  # 10 - 6 - 1

		# no loss when nothing completed yet
		nothing_done = frappe.new_doc("Job Card")
		nothing_done.for_quantity = 10
		nothing_done.total_completed_qty = 0
		nothing_done.set_process_loss()
		self.assertEqual(nothing_done.process_loss_qty, 0)

		all_process_loss = frappe.new_doc("Job Card")
		all_process_loss.for_quantity = 10
		all_process_loss.process_loss_qty = 10
		all_process_loss.set_process_loss()
		self.assertEqual(all_process_loss.process_loss_qty, 10)

	def test_zero_completed_qty_is_valid_for_semi_finished_goods(self):
		jc = frappe.new_doc("Job Card")
		jc.docstatus = 1
		jc.track_semi_finished_goods = 1
		jc.process_loss_qty = 5
		jc.validate_semi_finished_goods()

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_employee_with_an_earlier_draft_card_can_log_on_a_shared_workstation(self):
		shared_workstation = make_jc_review_workstation(capacity=2)
		other_workstation = make_jc_review_workstation()
		shared_operation = make_jc_review_operation(shared_workstation)
		other_operation = make_jc_review_operation(other_workstation)
		employee, colleague = make_jc_review_employee(), make_jc_review_employee()

		def make_card(operation, workstation):
			wo = make_jc_review_work_order(
				make_jc_review_item(),
				[{"item_code": make_jc_review_item(), "qty": 1}],
				[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			)
			return get_jc_review_job_cards(wo.name)[0]

		earlier_card = make_card(other_operation, other_workstation)
		earlier_card.append("time_logs", jc_review_log("2031-04-01 08:00:00", 60, 0, employee))
		earlier_card.save()
		colleague_card = make_card(shared_operation, shared_workstation)
		colleague_card.append("time_logs", jc_review_log("2031-04-01 10:00:00", 60, 0, colleague))
		colleague_card.save()

		job_card = make_card(shared_operation, shared_workstation)
		job_card.append("time_logs", jc_review_log("2031-04-01 10:30:00", 60, 0, employee))
		job_card.save()

		self.assertEqual(len(job_card.time_logs), 1)

	def test_capacity_overlap_detection(self):
		jc = frappe.new_doc("Job Card")
		sequential = [
			{"from_time": "2026-01-01 10:00:00", "to_time": "2026-01-01 11:00:00"},
			{"from_time": "2026-01-01 11:00:00", "to_time": "2026-01-01 12:00:00"},
		]
		overlapping = [
			{"from_time": "2026-01-01 10:00:00", "to_time": "2026-01-01 11:00:00"},
			{"from_time": "2026-01-01 10:30:00", "to_time": "2026-01-01 11:30:00"},
		]
		# sequential logs share one capacity slot; overlapping logs need two
		self.assertEqual(len(jc.get_alloted_capacity(sequential)), 1)
		self.assertEqual(len(jc.get_alloted_capacity(overlapping)), 2)
		# capacity 1 overlaps with any log; capacity 2 only when both slots are taken
		self.assertTrue(jc.has_overlap(1, sequential))
		self.assertFalse(jc.has_overlap(2, sequential))
		self.assertTrue(jc.has_overlap(2, overlapping))

	def test_previous_operation_shortfall_from_process_loss_gets_the_right_message(self):
		jc = frappe.new_doc("Job Card")
		jc.operation = "_Test Painting"
		jc.stock_uom = "Nos"
		row = frappe._dict(
			operation="_Test Assembly", manufactured_qty=8, process_loss_qty=2, finished_good=None
		)

		with self.assertRaises(OperationSequenceError) as loss_error:
			jc.validate_previous_operation_manufactured_qty(row, 10)
		self.assertIn("process loss", str(loss_error.exception))

		row.process_loss_qty = 0
		with self.assertRaises(OperationSequenceError) as pending_error:
			jc.validate_previous_operation_manufactured_qty(row, 10)
		self.assertIn("Submit the manufacturing entry", str(pending_error.exception))

		jc.validate_previous_operation_manufactured_qty(row, 8)

	def test_semi_fg_job_card_is_exempt_from_transfer_qty_check(self):
		jc = frappe.new_doc("Job Card")
		jc.track_semi_finished_goods = 1
		jc.skip_material_transfer = 1
		jc.for_quantity = 10
		jc.transferred_qty = 0
		jc.append("items", {"item_code": "_Test Item"})

		jc.validate_transfer_qty()

		# with transfer enabled, a legacy card without an FG item keeps the strict check
		jc.skip_material_transfer = 0
		self.assertRaises(frappe.ValidationError, jc.validate_transfer_qty)

		jc.finished_good = "_Test Item"
		jc.validate_transfer_qty()

		jc.finished_good = None
		jc.track_semi_finished_goods = 0
		self.assertRaises(frappe.ValidationError, jc.validate_transfer_qty)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_material_shortages_list_only_short_raw_materials(self):
		job_card, _first_item, second_item = make_jc_review_shortage_job_card()

		shortages = job_card.get_material_shortages()

		self.assertEqual(len(shortages), 1)
		self.assertEqual(shortages[0]["item_code"], second_item)
		self.assertEqual(shortages[0]["qty_to_move"], 30)
		self.assertEqual(shortages[0]["available_qty"], 10)
		self.assertEqual(shortages[0]["shortage_qty"], 20)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_material_request_for_shortage_asks_only_missing_qty(self):
		job_card, _first_item, second_item = make_jc_review_shortage_job_card()

		frappe.flags.args = frappe._dict(only_shortage=1)
		self.addCleanup(setattr, frappe.flags, "args", None)
		material_request = make_material_request(job_card.name)

		self.assertEqual([(row.item_code, row.qty) for row in material_request.items], [(second_item, 20)])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_submit_without_moving_materials_lists_what_is_left(self):
		job_card, first_item, second_item = make_jc_review_shortage_job_card()
		job_card.append("time_logs", jc_review_log("2031-03-08 08:00:00", 60, 10))

		with self.assertRaises(frappe.ValidationError) as error:
			job_card.submit()

		self.assertIn("Move the raw materials", str(error.exception))
		self.assertIn(first_item, str(error.exception))
		self.assertIn(second_item, str(error.exception))


def make_jc_review_shortage_job_card():
	workstation = make_jc_review_workstation()
	operation = make_jc_review_operation(workstation)
	first_item, second_item = make_jc_review_item(), make_jc_review_item()
	make_stock_entry(item_code=first_item, target="_Test Warehouse - _TC", qty=50, basic_rate=100)
	make_stock_entry(item_code=second_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

	wo = make_jc_review_work_order(
		make_jc_review_item(),
		[
			{"item_code": first_item, "qty": 2, "operation": operation},
			{"item_code": second_item, "qty": 3, "operation": operation},
		],
		[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		transfer_material_against="Job Card",
	)
	return get_jc_review_job_cards(wo.name)[0], first_item, second_item


def make_jc_review_transferred_job_card():
	"""Job Card for 2 of a 4 qty Work Order, with its 4 Kg of raw material transferred."""
	workstation = make_jc_review_workstation()
	operation = make_jc_review_operation(workstation)
	raw_material = make_jc_review_item(stock_uom="Kg")
	make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

	wo = make_jc_review_work_order(
		make_jc_review_item(),
		[{"item_code": raw_material, "qty": 2, "operation": operation}],
		[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		qty=4,
		transfer_material_against="Job Card",
	)
	job_card = get_jc_review_job_cards(wo.name)[0]
	job_card.for_quantity = 2
	job_card.save()
	frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()
	job_card.reload()
	return job_card


def make_jc_review_item(**properties):
	from erpnext.stock.doctype.item.test_item import make_item

	return make_item(properties={"is_stock_item": 1, "valuation_rate": 100, **properties}).name


def make_jc_review_workstation(hour_rate=600, capacity=1):
	workstation = make_workstation(
		workstation_name=f"_Test JC Review Workstation {frappe.generate_hash(length=6)}",
		hour_rate_rent=hour_rate,
	).name
	frappe.db.set_value("Workstation", workstation, "production_capacity", capacity)
	return workstation


def make_jc_review_operation(workstation, **values):
	from erpnext.manufacturing.doctype.operation.test_operation import make_operation

	operation = make_operation(
		operation=f"_Test JC Review Operation {frappe.generate_hash(length=6)}", workstation=workstation
	)
	if values:
		operation.update(values)
		operation.save()
	return operation.name


def make_jc_review_work_order(fg_item, rows, operations, qty=10, bom_quantity=1, **kwargs):
	bom = frappe.get_doc(
		{
			"doctype": "BOM",
			"item": fg_item,
			"company": "_Test Company",
			"currency": "INR",
			"quantity": bom_quantity,
			"rm_cost_as_per": "Valuation Rate",
			"with_operations": 1,
			"items": rows,
			"operations": operations,
		}
	)
	bom.insert()
	bom.submit()

	wo = frappe.get_doc(
		{
			"doctype": "Work Order",
			"production_item": fg_item,
			"bom_no": bom.name,
			"qty": qty,
			"company": "_Test Company",
			"source_warehouse": "_Test Warehouse - _TC",
			"wip_warehouse": "_Test Warehouse 1 - _TC",
			"fg_warehouse": "_Test Warehouse 2 - _TC",
			"planned_start_date": now(),
			**kwargs,
		}
	)
	wo.get_items_and_operations_from_bom()
	wo.insert()
	wo.submit()
	return wo


def make_jc_review_type_workstations(count):
	from erpnext.manufacturing.doctype.workstation_type.test_workstation_type import (
		create_workstation_type,
	)

	workstation_type = create_workstation_type(
		workstation_type=f"_Test JC Review Type {random_string(6)}"
	).name
	workstations = [
		make_workstation(
			workstation_name=f"_Test JC Review Workstation {random_string(6)}",
			workstation_type=workstation_type,
		).name
		for _ in range(count)
	]
	return workstation_type, workstations


def make_jc_review_scheduled_job_card(planned_start, time_in_mins, workstation=None, workstation_type=None):
	operation = {
		"operation": make_jc_review_operation(workstation),
		"workstation": workstation,
		"workstation_type": workstation_type,
		"time_in_mins": time_in_mins,
	}
	wo = make_jc_review_work_order(
		make_jc_review_item(),
		[{"item_code": make_jc_review_item(), "qty": 1}],
		[operation],
		planned_start_date=planned_start,
	)
	return get_jc_review_job_cards(wo.name)[0]


def make_jc_review_corrective_job_card_on_new_workstation():
	"""Return a Work Order and an unsaved corrective card moved from a 600 to a 1,500 per hour workstation."""
	workstation = make_jc_review_workstation(hour_rate=600)
	rework_workstation = make_jc_review_workstation(hour_rate=1500)
	operation = make_jc_review_operation(workstation)
	rework = make_jc_review_operation(rework_workstation, is_corrective_operation=1)
	wo = make_jc_review_work_order(
		make_jc_review_item(),
		[{"item_code": make_jc_review_item(), "qty": 1}],
		[{"operation": operation, "workstation": workstation, "time_in_mins": 6}],
		skip_transfer=1,
	)
	job_card = get_jc_review_job_cards(wo.name)[0]
	job_card.append("time_logs", jc_review_log("2031-03-06 08:00:00", 60, 10))
	job_card.submit()

	corrective_job_card = make_corrective_job_card(job_card.name, operation=rework, for_operation=operation)
	corrective_job_card.workstation = rework_workstation
	corrective_job_card.append("time_logs", jc_review_log("2031-03-06 10:00:00", 60, 10))
	return wo, corrective_job_card


def make_jc_review_employee():
	from erpnext.setup.doctype.employee.test_employee import make_employee

	return make_employee(f"jc-review-{frappe.generate_hash(length=8)}@example.com", company="_Test Company")


def get_jc_review_job_cards(work_order):
	return [
		frappe.get_doc("Job Card", name)
		for name in frappe.get_all(
			"Job Card", filters={"work_order": work_order}, order_by="sequence_id, creation", pluck="name"
		)
	]


def reinsert_jc_review_job_card_without_items(job_card):
	"""Delete a mapped card and insert it again with only the fields an API caller sends."""
	frappe.delete_doc("Job Card", job_card.name)
	fields = (
		"work_order",
		"operation",
		"operation_id",
		"workstation",
		"for_quantity",
		"company",
		"wip_warehouse",
	)
	return frappe.get_doc(
		{"doctype": "Job Card", **{field: job_card.get(field) for field in fields}}
	).insert()


def make_jc_review_job_cards(workstation, count):
	operation = make_jc_review_operation(workstation)
	return [
		get_jc_review_job_cards(
			make_jc_review_work_order(
				make_jc_review_item(),
				[{"item_code": make_jc_review_item(), "qty": 1}],
				[{"operation": operation, "workstation": workstation, "time_in_mins": 6}],
				skip_transfer=1,
			).name
		)[0]
		for _ in range(count)
	]


def jc_review_log(from_time, minutes, completed_qty=0, employee=None, **values):
	return {
		"from_time": from_time,
		"to_time": add_to_date(from_time, minutes=minutes),
		"time_in_mins": minutes,
		"completed_qty": completed_qty,
		"employee": employee,
		**values,
	}


def make_partly_completed_job_card_transfer_order(name, operation_count):
	"""Work Order for 10 FG, 1 RM per FG in each operation; each Job Card moves 10 RM and completes 6."""
	from erpnext.manufacturing.doctype.operation.test_operation import make_operation
	from erpnext.stock.doctype.item.test_item import make_item

	warehouse = "Stores - _TC"
	rm = make_item(f"{name} RM", {"is_stock_item": 1, "valuation_rate": 50}).name
	fg = make_item(f"{name} FG", {"is_stock_item": 1}).name
	bom = frappe.new_doc(
		"BOM",
		company="_Test Company",
		item=fg,
		quantity=1,
		with_operations=1,
		transfer_material_against="Job Card",
		backflush_based_on="Material Transferred for Manufacture",
	)
	for idx in range(1, operation_count + 1):
		operation = {
			"operation": f"{name} Op {idx}",
			"workstation": f"{name} WS {idx}",
			"time_in_mins": 6,
		}
		make_workstation(operation)
		make_operation(operation)
		bom.append("items", {"item_code": rm, "qty": 1, "operation": operation["operation"]})
		bom.append("operations", operation)
	bom.insert()
	bom.submit()

	make_stock_entry(item_code=rm, target=warehouse, qty=10 * operation_count, basic_rate=50)
	work_order = make_wo_order_test_record(
		item=fg, qty=10, bom_no=bom.name, source_warehouse=warehouse, transfer_material_against="Job Card"
	)
	job_cards = frappe.get_all(
		"Job Card", {"work_order": work_order.name}, pluck="name", order_by="sequence_id, creation"
	)
	for hour, job_card_name in enumerate(job_cards, start=8):
		frappe.get_doc(make_stock_entry_from_jc(job_card_name)).submit()
		job_card = frappe.get_doc("Job Card", job_card_name)
		job_card.append(
			"time_logs",
			{
				"from_time": f"2024-06-01 {hour:02d}:00:00",
				"to_time": f"2024-06-01 {hour:02d}:36:00",
				"completed_qty": 6,
			},
		)
		job_card.pending_qty = 4
		job_card.submit()

	return work_order, rm


def make_manufacture_entry_with_job_card_secondary_item(bom_secondary_item):
	"""Manufacture entry for 10 whose Job Card recorded 3 of the BOM secondary item."""
	bom, job_card = make_job_card_with_bom_secondary_items(bom_secondary_item)
	job_card.append(
		"secondary_items",
		{
			"item_code": bom.secondary_items[0].item_code,
			"stock_qty": 3,
			"secondary_item_type": bom_secondary_item["secondary_item_type"],
		},
	)
	job_card.append(
		"time_logs",
		{"from_time": "2024-03-01 08:00:00", "to_time": "2024-03-01 09:00:00", "completed_qty": 10},
	)
	job_card.submit()

	return bom, frappe.get_doc(make_stock_entry_for_work_order(job_card.work_order, "Manufacture", 10))


def make_job_card_with_bom_secondary_items(*bom_secondary_items):
	"""Draft Job Card of a Work Order for 10 whose BOM has the given secondary items, 0.1 each per unit."""
	from erpnext.manufacturing.doctype.operation.test_operation import make_operation
	from erpnext.stock.doctype.item.test_item import make_item

	warehouse = "Stores - _TC"
	rm = make_item("JC Recorded Scrap RM", {"is_stock_item": 1, "valuation_rate": 100}).name
	fg = make_item("JC Recorded Scrap FG", {"is_stock_item": 1}).name
	scrap = make_item("JC Recorded Scrap", {"is_stock_item": 1, "valuation_rate": 5}).name
	operation = {
		"operation": "JC Recorded Scrap Op",
		"workstation": "JC Recorded Scrap WS",
		"time_in_mins": 60,
	}
	make_workstation(operation)
	make_operation(operation)

	bom = frappe.new_doc("BOM", company="_Test Company", item=fg, quantity=1, with_operations=1)
	bom.append("items", {"item_code": rm, "qty": 1})
	bom.append("operations", operation)
	for row in bom_secondary_items:
		bom.append("secondary_items", {"item_code": scrap, "qty": 0.1, **row})
	bom.insert()
	bom.submit()

	make_stock_entry(item_code=rm, target=warehouse, qty=10, basic_rate=100)
	work_order = make_wo_order_test_record(
		item=fg, qty=10, bom_no=bom.name, skip_transfer=1, source_warehouse=warehouse
	)
	return bom, frappe.get_last_doc("Job Card", {"work_order": work_order.name})
