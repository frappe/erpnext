# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt
import datetime
import json

import frappe
from frappe import _, bold
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder import Case, Criterion
from frappe.query_builder.functions import IfNull, Max, Min, Sum
from frappe.utils import (
	add_days,
	add_to_date,
	cint,
	flt,
	get_datetime,
	get_link_to_form,
	get_time,
	getdate,
	time_diff,
	time_diff_in_hours,
	time_diff_in_seconds,
)

from erpnext.manufacturing.doctype.manufacturing_settings.manufacturing_settings import (
	get_mins_between_operations,
)
from erpnext.manufacturing.doctype.work_order.work_order import get_upstream_process_loss
from erpnext.manufacturing.doctype.workstation_type.workstation_type import get_workstations

RUNNING_TIME_LOG_END = datetime.datetime(9999, 12, 31)


class OverlapError(frappe.ValidationError):
	pass


class OperationMismatchError(frappe.ValidationError):
	pass


class OperationSequenceError(frappe.ValidationError):
	pass


class JobCardCancelError(frappe.ValidationError):
	pass


class JobCardOverTransferError(frappe.ValidationError):
	pass


class JobCard(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.manufacturing.doctype.job_card_item.job_card_item import JobCardItem
		from erpnext.manufacturing.doctype.job_card_operation.job_card_operation import JobCardOperation
		from erpnext.manufacturing.doctype.job_card_scheduled_time.job_card_scheduled_time import (
			JobCardScheduledTime,
		)
		from erpnext.manufacturing.doctype.job_card_scrap_item.job_card_scrap_item import JobCardScrapItem
		from erpnext.manufacturing.doctype.job_card_time_log.job_card_time_log import JobCardTimeLog

		actual_end_date: DF.Datetime | None
		actual_start_date: DF.Datetime | None
		amended_from: DF.Link | None
		barcode: DF.Barcode | None
		batch_no: DF.Link | None
		bom_no: DF.Link | None
		company: DF.Link
		current_time: DF.Int
		employee: DF.TableMultiSelect[JobCardTimeLog]
		expected_end_date: DF.Datetime | None
		expected_start_date: DF.Datetime | None
		for_job_card: DF.Link | None
		for_operation: DF.Link | None
		for_quantity: DF.Float
		hour_rate: DF.Currency
		is_corrective_job_card: DF.Check
		item_name: DF.ReadOnly | None
		items: DF.Table[JobCardItem]
		job_started: DF.Check
		naming_series: DF.Literal["PO-JOB.#####"]
		operation: DF.Link
		operation_id: DF.Data | None
		operation_row_number: DF.Literal[None]
		posting_date: DF.Date | None
		process_loss_qty: DF.Float
		production_item: DF.Link | None
		project: DF.Link | None
		quality_inspection: DF.Link | None
		quality_inspection_template: DF.Link | None
		remarks: DF.SmallText | None
		requested_qty: DF.Float
		scheduled_time_logs: DF.Table[JobCardScheduledTime]
		scrap_items: DF.Table[JobCardScrapItem]
		sequence_id: DF.Int
		serial_and_batch_bundle: DF.Link | None
		serial_no: DF.SmallText | None
		started_time: DF.Datetime | None
		status: DF.Literal[
			"Open",
			"Work In Progress",
			"Partially Transferred",
			"Material Transferred",
			"On Hold",
			"Submitted",
			"Cancelled",
			"Completed",
		]
		sub_operations: DF.Table[JobCardOperation]
		time_logs: DF.Table[JobCardTimeLog]
		time_required: DF.Float
		total_completed_qty: DF.Float
		total_time_in_mins: DF.Float
		transferred_qty: DF.Float
		wip_warehouse: DF.Link
		work_order: DF.Link
		workstation: DF.Link
		workstation_type: DF.Link | None
	# end: auto-generated types

	def onload(self):
		excess_transfer = frappe.db.get_single_value("Manufacturing Settings", "job_card_excess_transfer")
		self.set_onload("job_card_excess_transfer", excess_transfer)
		self.set_onload("work_order_closed", self.is_work_order_closed())
		self.set_onload("has_stock_entry", self.has_stock_entry())

	def has_stock_entry(self):
		return frappe.db.exists("Stock Entry", {"job_card": self.name, "docstatus": ["!=", 2]})

	def before_validate(self):
		self.set_wip_warehouse()

	def validate(self):
		self.validate_time_logs()
		self.set_status()
		self.validate_operation_id()
		self.reset_required_items()
		self.set_hour_rate()
		self.validate_sequence_id()
		self.set_sub_operations()
		self.update_sub_operation_status()
		self.validate_work_order()

		if self.docstatus == 1:
			self.validate_input_from_previous_operations()

	def on_update(self):
		self.validate_job_card_qty()

	def set_hour_rate(self):
		if self.is_corrective_job_card:
			self.set_corrective_hour_rate()
			return

		if not (self.workstation and self.operation_id):
			return

		operation = frappe.db.get_value(
			"Work Order Operation", self.operation_id, ["workstation", "hour_rate"], as_dict=True
		)
		if operation and operation.workstation == self.workstation and flt(operation.hour_rate):
			self.hour_rate = operation.hour_rate
		else:
			self.hour_rate = flt(frappe.get_cached_value("Workstation", self.workstation, "hour_rate"))

	def set_corrective_hour_rate(self):
		"""Keep a manual rate until the workstation changes, starting from the amended or source card's."""
		previous = self.get_doc_before_save()
		previous_workstation = (
			previous.workstation
			if previous
			else frappe.db.get_value("Job Card", self.amended_from or self.for_job_card, "workstation")
		)
		if self.workstation and self.workstation != previous_workstation:
			self.hour_rate = flt(frappe.get_cached_value("Workstation", self.workstation, "hour_rate"))

<<<<<<< HEAD
=======
	def validate_semi_finished_goods(self):
		if not self.track_semi_finished_goods or self.is_subcontracted:
			return

		if self.items and not self.transferred_qty and not self.skip_material_transfer:
			self.throw_materials_not_moved()

		if self.docstatus == 1 and not (
			self.total_completed_qty or self.process_loss_qty or self.pending_qty
		):
			frappe.throw(
				_(
					"Job Card {0} has no completed quantity yet. Click Start Job when the work begins, then click Complete Job and enter the quantity made. After that you can submit it."
				).format(bold(self.name)),
				title=_("Job Not Done Yet"),
			)

	def throw_materials_not_moved(self):
		still_to_move = [
			_("{0}: {1} moved out of {2}").format(
				bold(row.item_code),
				self.get_qty_with_uom(row.transferred_qty, row.item_code),
				self.get_qty_with_uom(row.required_qty, row.item_code),
			)
			for row in self.get_rows_to_move()
		]

		message = _(
			"Move the raw materials to the Work In Progress warehouse {0} first. Click Move Materials on Job Card {1} and submit the Stock Entry it opens. Then click Start Job."
		).format(bold(self.wip_warehouse), bold(self.name))

		frappe.throw(
			message + "<br><br>" + "<br>".join(still_to_move),
			title=_("Raw Materials Not Moved"),
		)

	def get_rows_to_move(self):
		precision = self.precision("transferred_qty", "items")
		return [
			row
			for row in self.items
			if flt(row.transferred_qty, precision) < flt(row.required_qty, precision)
		]

	@frappe.whitelist()
	def get_material_shortages(self):
		rows = [row for row in self.get_rows_to_move() if row.source_warehouse]
		in_stock = get_actual_qty_map(rows)

		shortages = []
		for row in rows:
			key = (row.item_code, row.source_warehouse)
			qty_to_move = flt(row.required_qty) - flt(row.transferred_qty)
			available = max(flt(in_stock.get(key)), 0)
			in_stock[key] = available - qty_to_move

			if available < qty_to_move:
				shortages.append(
					{
						"name": row.name,
						"item_code": row.item_code,
						"warehouse": row.source_warehouse,
						"qty_to_move": qty_to_move,
						"available_qty": available,
						"shortage_qty": qty_to_move - available,
						"uom": row.stock_uom or row.uom,
					}
				)

		return shortages

	def on_update(self):
		self.validate_job_card_qty()

	def validate_on_hold(self):
		if not self.is_paused or (self.time_logs and self.has_qty_left_to_make()):
			return

		self.is_paused = 0
		self.set_status()
		self.update_sub_operation_status()

	def has_qty_left_to_make(self):
		precision = self.precision("total_completed_qty")
		made_qty = flt(self.total_completed_qty) + flt(self.process_loss_qty)
		return flt(made_qty, precision) < flt(self.for_quantity, precision)

	def set_manufactured_qty(self):
		self.manufactured_qty = flt(self.get_manufactured_qty())
		self.db_set("manufactured_qty", self.manufactured_qty)

		self.update_semi_finished_good_details()
		self.set_status(update_status=True)

	@property
	def is_cost_carried_forward(self):
		return bool(self.skip_semi_finished_goods and not self.finished_good)

	def get_manufactured_qty(self):
		if self.is_cost_carried_forward:
			return self.get_consumed_for_qty() if self.items else flt(self.total_completed_qty)

		table_name = "Subcontracting Receipt Item" if self.is_subcontracted else "Stock Entry"

		table = frappe.qb.DocType(table_name)
		query = frappe.qb.from_(table).where((table.job_card == self.name) & (table.docstatus == 1))

		if self.is_subcontracted:
			query = query.select(Sum(table.qty))
		else:
			child = frappe.qb.DocType("Stock Entry Detail")
			query = (
				query.join(child)
				.on(table.name == child.parent)
				.select(Sum(child.transfer_qty))
				.where((table.purpose == "Manufacture") & (child.is_finished_item == 1))
			)

		return query.run()[0][0] or 0.0

	def get_consumed_for_qty(self):
		table = frappe.qb.DocType("Stock Entry")
		query = (
			frappe.qb.from_(table)
			.select(Sum(table.fg_completed_qty - table.process_loss_qty))
			.where(
				(table.job_card == self.name)
				& (table.docstatus == 1)
				& (table.purpose == "Material Consumption for Manufacture")
			)
		)
		return query.run()[0][0] or 0.0

>>>>>>> 4240535 (refactor(manufacturing): check the card's rows in hand for a short transfer)
	def validate_job_card_qty(self):
		if self.is_corrective_job_card or not (self.operation_id and self.work_order):
			return

		wo_qty = flt(frappe.get_cached_value("Work Order", self.work_order, "qty"))

		over_production_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)

		wo_qty = wo_qty + (wo_qty * over_production_percentage / 100)

		job_card_qty = frappe.get_all(
			"Job Card",
			fields=["sum(for_quantity)"],
			filters={
				"work_order": self.work_order,
				"operation_id": self.operation_id,
				"docstatus": ["!=", 2],
				"is_corrective_job_card": 0,
			},
			as_list=1,
		)

		job_card_qty = flt(job_card_qty[0][0]) if job_card_qty else 0

		precision = self.precision("for_quantity")
		if flt(job_card_qty, precision) > flt(wo_qty, precision):
			form_link = get_link_to_form("Manufacturing Settings", "Manufacturing Settings")
			frappe.throw(
				_(
					"Qty To Manufacture in the job card cannot be greater than Qty To Manufacture in the work order for the operation {0}. <br><br><b>Solution: </b> Either you can reduce the Qty To Manufacture in the job card or set the 'Overproduction Percentage For Work Order' in the {1}."
				).format(bold(self.operation), form_link),
				title=_("Extra Job Card Quantity"),
			)

	def set_sub_operations(self):
		if not self.sub_operations and self.operation:
			self.sub_operations = []
			for row in frappe.get_all(
				"Sub Operation",
				filters={"parent": self.operation},
				fields=["operation", "idx"],
				order_by="idx",
			):
				row.status = "Pending"
				row.sub_operation = row.operation
				self.append("sub_operations", row)

	def validate_time_logs(self):
		self.total_time_in_mins = 0.0
		self.total_completed_qty = 0.0

		if self.get("time_logs"):
			for d in self.get("time_logs"):
				if d.to_time and get_datetime(d.from_time) > get_datetime(d.to_time):
					frappe.throw(_("Row {0}: From time must be less than to time").format(d.idx))

				self.validate_employee_time_overlap(d)

				open_job_cards = []
				if d.get("employee"):
					open_job_cards = self.get_open_job_cards(d.get("employee"), workstation=self.workstation)

				data = self.get_overlap_for(d, open_job_cards=open_job_cards, include_running=True)
				if data:
					frappe.throw(
						_("Row {0}: From Time and To Time of {1} is overlapping with {2}").format(
							d.idx, self.name, data.name
						),
						OverlapError,
					)

				if d.from_time and d.to_time:
					d.time_in_mins = time_diff_in_hours(d.to_time, d.from_time) * 60

				if d.completed_qty and not self.sub_operations:
					self.total_completed_qty += d.completed_qty

			self.total_time_in_mins = flt(
				get_workstation_minutes(self.time_logs), self.precision("total_time_in_mins")
			)
			self.total_completed_qty = flt(self.total_completed_qty, self.precision("total_completed_qty"))

		for row in self.sub_operations:
			self.total_completed_qty += row.completed_qty

	def validate_employee_time_overlap(self, d):
		if not (d.get("employee") and d.from_time and d.to_time):
			return

		clash = self.get_employee_clash_in_card(d) or self.get_employee_clash_in_other_cards(d)
		if not clash:
			return

		if clash.name == self.name or frappe.has_permission("Job Card", "read", doc=clash.name):
			message = _("Row {0}: Employee {1} is already working from {2} to {3} on Job Card {4}").format(
				d.idx, d.employee, clash.from_time, clash.to_time, clash.name
			)
		else:
			message = _("Row {0}: Employee {1} is already working at this time on another Job Card").format(
				d.idx, d.employee
			)
		frappe.throw(message, OverlapError)

	def get_employee_clash_in_card(self, d):
		for row in self.time_logs:
			if row is d or row.employee != d.employee or not (row.from_time and row.to_time):
				continue

			if get_datetime(row.from_time) < get_datetime(d.to_time) and get_datetime(
				row.to_time
			) > get_datetime(d.from_time):
				return frappe._dict(name=self.name, from_time=row.from_time, to_time=row.to_time)

	def get_employee_clash_in_other_cards(self, d):
		jc = frappe.qb.DocType("Job Card")
		jctl = frappe.qb.DocType("Job Card Time Log")
		clashes = (
			frappe.qb.from_(jctl)
			.inner_join(jc)
			.on(jctl.parent == jc.name)
			.select(jc.name, jctl.from_time, jctl.to_time)
			.where(
				(jctl.employee == d.employee)
				& (jctl.parenttype == "Job Card")
				& (jc.docstatus < 2)
				& (jc.name != (self.name or ""))
				& (jctl.from_time < d.to_time)
				& (jctl.to_time > d.from_time)
			)
			.limit(1)
		).run(as_dict=True)
		return clashes[0] if clashes else None

	def get_overlap_for(self, args, open_job_cards=None, include_running=False):
		time_logs = []

		time_logs.extend(self.get_time_logs(args, "Job Card Time Log", include_running=include_running))

		time_logs.extend(self.get_time_logs(args, "Job Card Scheduled Time", open_job_cards=open_job_cards))

		if not time_logs:
			return {}

		time_logs = sorted(time_logs, key=lambda x: x.get("to_time"))

		production_capacity = 1
		if self.workstation:
			production_capacity = (
				frappe.get_cached_value("Workstation", self.workstation, "production_capacity") or 1
			)

		if not self.has_overlap(production_capacity, time_logs):
			return {}

		if not self.workstation and self.workstation_type:
			if workstation := self.get_free_workstation(time_logs):
				self.workstation = workstation
				return {}

		return time_logs[0]

	def has_overlap(self, production_capacity, time_logs):
		overlap = False
		if production_capacity == 1 and len(time_logs) >= 1:
			return True
		if not len(time_logs):
			return False

		# sorting overlapping job cards as per from_time
		time_logs = sorted(merge_time_logs_per_job_card(time_logs), key=lambda x: x.get("from_time"))
		# alloted_capacity has key number starting from 1. Key number will increment by 1 if non sequential job card found
		# if key number reaches/crosses to production_capacity means capacity is full and overlap error generated
		# this will store last to_time of sequential job cards
		alloted_capacity = {1: time_logs[0]["to_time"]}
		for i in range(1, len(time_logs)):
			sequential_job_card_found = False
			# scanning for all Existing keys
			for key in alloted_capacity.keys():
				# if current Job Card from time is greater than last to_time in that key means these job card are sequential
				if alloted_capacity[key] <= time_logs[i]["from_time"]:
					# So update key's value with last to_time
					alloted_capacity[key] = time_logs[i]["to_time"]
					# flag is true as we get sequential Job Card for that key
					sequential_job_card_found = True
					# Immediately break so that job card to time is not added with any other key except this
					break
			# if sequential job card not found above means it is overlapping  so increment key number to alloted_capacity
			if not sequential_job_card_found:
				# increment key number
				key = key + 1
				# for that key last to time is assigned.
				alloted_capacity[key] = time_logs[i]["to_time"]
		if len(alloted_capacity) >= production_capacity:
			# if number of keys greater or equal to production caoacity means full capacity is utilized and we should throw overlap error
			return True
		return overlap

	def get_time_logs(self, args, doctype, open_job_cards=None, include_running=False):
		if args.get("remaining_time_in_mins") and get_datetime(args.from_time) >= get_datetime(args.to_time):
			args.to_time = add_to_date(args.from_time, minutes=args.get("remaining_time_in_mins"))

		jc = frappe.qb.DocType("Job Card")
		jctl = frappe.qb.DocType(doctype)

		# a running time log has no To Time yet and keeps the workstation busy
		to_time = (args.to_time or RUNNING_TIME_LOG_END) if include_running else args.to_time
		time_conditions = [
			((jctl.from_time < args.from_time) & (jctl.to_time > args.from_time)),
			((jctl.from_time < to_time) & (jctl.to_time > to_time)),
			((jctl.from_time >= args.from_time) & (jctl.to_time <= to_time)),
		]
		if include_running and args.from_time:
			time_conditions.append(jctl.to_time.isnull() & (jc.docstatus == 0) & (jctl.from_time < to_time))

		query = (
			frappe.qb.from_(jctl)
			.from_(jc)
			.select(
				jc.name.as_("name"),
				jctl.name.as_("row_name"),
				jctl.from_time,
				jctl.to_time,
				jc.workstation,
				jc.workstation_type,
			)
			.where(
				(jctl.parent == jc.name)
				& (Criterion.any(time_conditions))
				& (jctl.name != f"{args.name or 'No Name'}")
				& (jc.name != f"{args.parent or 'No Name'}")
				& (jc.docstatus < 2)
			)
			.orderby(jctl.to_time)
		)

		if self.workstation:
			query = query.where(jc.workstation == self.workstation)
		elif self.workstation_type:
			if workstations := get_workstations(self.workstation_type):
				query = query.where(jc.workstation.isin(workstations))
			else:
				query = query.where(jc.workstation_type == self.workstation_type)

		if args.get("employee"):
			if not open_job_cards and doctype == "Job Card Scheduled Time":
				return []

			if doctype == "Job Card Scheduled Time":
				query = query.where(jc.name.isin(open_job_cards))

		if doctype == "Job Card Time Log":
			query = query.where(jc.docstatus < 2)
		else:
			query = query.where((jc.docstatus == 0) & (jc.total_time_in_mins == 0))

		time_logs = query.run(as_dict=True)
		for log in time_logs:
			# only a running time log comes back without a To Time
			log.to_time = log.to_time or RUNNING_TIME_LOG_END
		return time_logs

	def get_open_job_cards(self, employee, workstation=None):
		jc = frappe.qb.DocType("Job Card")
		jctl = frappe.qb.DocType("Job Card Time Log")

		query = (
			frappe.qb.from_(jc)
			.left_join(jctl)
			.on(jc.name == jctl.parent)
			.select(jc.name)
			.where(
				(jctl.parent == jc.name)
				& (jctl.employee == employee)
				& (jc.docstatus < 1)
				& (jc.name != self.name)
			)
		)

		if workstation:
			query = query.where(jc.workstation == workstation)

		jobs = query.run(as_dict=True)
		return [job.get("name") for job in jobs] if jobs else []

	def get_free_workstation(self, overlapping_time_logs):
		for workstation in get_workstations(self.workstation_type):
			time_logs = [row for row in overlapping_time_logs if row.workstation == workstation]
			if not time_logs or not self.has_overlap(
				frappe.get_cached_value("Workstation", workstation, "production_capacity") or 1, time_logs
			):
				return workstation

	def schedule_time_logs(self, row):
		row.remaining_time_in_mins = row.time_in_mins
		while row.remaining_time_in_mins > 0:
			slot_end = self.place_row_start(row)
			if not slot_end:
				self.schedule_without_working_hours(row)
				continue

			self.consume_working_hour_slot(row, slot_end)
			if row.remaining_time_in_mins > 0:
				row.planned_start_time = row.planned_end_time

	def place_row_start(self, row):
		while True:
			start = get_datetime(row.planned_start_time)
			args = frappe._dict(
				{
					"from_time": row.planned_start_time,
					"to_time": add_to_date(row.planned_start_time, minutes=row.remaining_time_in_mins),
					"remaining_time_in_mins": row.remaining_time_in_mins,
				}
			)
			self.validate_overlap_for_workstation(args, row)
			slot_end = self.align_start_to_working_time(row)
			if get_datetime(row.planned_start_time) == start:
				return slot_end

	def align_start_to_working_time(self, row):
		workstation_doc = frappe.get_cached_doc("Workstation", self.workstation)
		working_hours = get_sorted_working_hours(workstation_doc)
		allow_overtime = cint(frappe.db.get_single_value("Manufacturing Settings", "allow_overtime"))

		for _day in range(366):
			start_date = self.adjust_start_date_for_holiday(workstation_doc, row)
			if not working_hours or allow_overtime:
				return None

			if slot_end := self.move_start_into_working_slot(working_hours, row, start_date):
				return slot_end

			row.planned_start_time = datetime.datetime.combine(
				add_days(start_date, 1), get_time(working_hours[0].start_time)
			)

	@staticmethod
	def move_start_into_working_slot(working_hours, row, start_date):
		for time_slot in working_hours:
			slot_start = datetime.datetime.combine(start_date, get_time(time_slot.start_time))
			slot_end = datetime.datetime.combine(start_date, get_time(time_slot.end_time))
			if get_datetime(row.planned_start_time) < slot_end:
				row.planned_start_time = max(get_datetime(row.planned_start_time), slot_start)
				return slot_end

	def validate_overlap_for_workstation(self, args, row):
		# get the last record based on the to time from the job card
		data = self.get_overlap_for(args)

		if not self.workstation:
			workstations = get_workstations(self.workstation_type)
			if not workstations:
				frappe.throw(_("Workstation Type {0} has no Workstation").format(bold(self.workstation_type)))

			self.workstation = workstations[0]

		if not data:
			row.planned_start_time = args.from_time
			return

		if data:
			args.planned_start_time = get_datetime(data.to_time + get_mins_between_operations())
			args.from_time = args.planned_start_time
			args.to_time = add_to_date(args.planned_start_time, minutes=row.remaining_time_in_mins)

			self.validate_overlap_for_workstation(args, row)

	def schedule_without_working_hours(self, row):
		row.planned_end_time = add_to_date(row.planned_start_time, minutes=row.remaining_time_in_mins)
		row.remaining_time_in_mins = 0.0
		self.update_time_logs(row)

	def adjust_start_date_for_holiday(self, workstation_doc, row):
		start_date = getdate(row.planned_start_time)
		start_time = get_time(row.planned_start_time)

		new_start_date = workstation_doc.validate_workstation_holiday(start_date)

		if new_start_date != start_date:
			row.planned_start_time = datetime.datetime.combine(new_start_date, start_time)
			start_date = new_start_date

		return start_date

	def consume_working_hour_slot(self, row, workstation_end_time):
		planned_end_time = get_datetime(
			add_to_date(row.planned_start_time, minutes=row.remaining_time_in_mins)
		)

		# compare datetimes, not float minutes, so float noise cannot spill into the next slot
		if planned_end_time <= workstation_end_time:
			row.planned_end_time = planned_end_time
			row.remaining_time_in_mins = 0
		else:
			row.planned_end_time = workstation_end_time
			row.remaining_time_in_mins -= time_diff_in_minutes(workstation_end_time, row.planned_start_time)

		self.update_time_logs(row)

	def add_time_log(self, args):
		self.validate_transfer_qty()

		last_row = []
		employees = args.employees
		if isinstance(employees, str):
			employees = json.loads(employees)

		if self.time_logs and len(self.time_logs) > 0:
			last_row = self.time_logs[-1]

		self.reset_timer_value(args)
		if last_row and args.get("complete_time"):
			for row in self.time_logs:
				if not row.to_time:
					row.update(
						{
							"to_time": get_datetime(args.get("complete_time")),
							"operation": args.get("sub_operation"),
							"completed_qty": (args.get("completed_qty") if last_row.idx == row.idx else 0.0),
						}
					)
		elif args.get("start_time"):
			new_args = frappe._dict(
				{
					"from_time": get_datetime(args.get("start_time")),
					"operation": args.get("sub_operation"),
					"completed_qty": 0.0,
				}
			)

			if employees:
				for name in employees:
					new_args.employee = name.get("employee")
					self.add_start_time_log(new_args)
			else:
				self.add_start_time_log(new_args)

		if not self.employee and employees:
			self.set_employees(employees)

		if self.status == "On Hold":
			self.current_time = time_diff_in_seconds(last_row.to_time, last_row.from_time)

		self.save()

	def add_start_time_log(self, args):
		self.append("time_logs", args)

	def set_employees(self, employees):
		for name in employees:
			self.append("employee", {"employee": name.get("employee"), "completed_qty": 0.0})

	def reset_timer_value(self, args):
		self.started_time = None

		if args.get("status") in ["Work In Progress", "Complete"]:
			self.current_time = 0.0

			if args.get("status") == "Work In Progress":
				self.started_time = get_datetime(args.get("start_time"))

		if args.get("status") == "Resume Job":
			args["status"] = "Work In Progress"

		if args.get("status"):
			self.status = args.get("status")

	def update_sub_operation_status(self):
		if not (self.sub_operations and self.time_logs):
			return

		operation_wise_completed_time = {}
		for time_log in self.time_logs:
			if time_log.operation not in operation_wise_completed_time:
				operation_wise_completed_time.setdefault(
					time_log.operation,
					frappe._dict(
						{"status": "Pending", "completed_qty": 0.0, "completed_time": 0.0, "employee": []}
					),
				)

			op_row = operation_wise_completed_time[time_log.operation]
			op_row.status = "Work In Progress" if not time_log.time_in_mins else "Complete"
			if self.status == "On Hold":
				op_row.status = "Pause"

			op_row.employee.append(time_log.employee)
			if time_log.time_in_mins:
				op_row.completed_time += time_log.time_in_mins
				op_row.completed_qty += flt(time_log.completed_qty)

		for row in self.sub_operations:
			operation_deatils = operation_wise_completed_time.get(row.sub_operation)
			if operation_deatils:
				if row.status != "Complete":
					row.status = operation_deatils.status

				row.completed_time = operation_deatils.completed_time
				if operation_deatils.employee:
					row.completed_time = row.completed_time / len(set(operation_deatils.employee))

				if operation_deatils.completed_qty:
					row.completed_qty = operation_deatils.completed_qty
			else:
				row.status = "Pending"
				row.completed_time = 0.0
				row.completed_qty = 0.0

	def update_time_logs(self, row):
		self.append(
			"scheduled_time_logs",
			{
				"from_time": row.planned_start_time,
				"to_time": row.planned_end_time,
				"completed_qty": 0,
				"time_in_mins": time_diff_in_minutes(row.planned_end_time, row.planned_start_time),
			},
		)

	def reset_required_items(self):
		"""Fill the items of a new card sent without them, as the form does, and rescale the items'
		Required Qty to a changed For Quantity."""
		if self.is_new():
			if not self.items:
				self.set_required_items()
			return

		if not self.items or not self.has_value_changed("for_quantity"):
			return

		self.set_required_items()

	@frappe.whitelist()
	def get_required_items(self):
		self.set_required_items()

	def set_required_items(self):
		if not self.get("work_order"):
			return

		doc = frappe.get_doc("Work Order", self.get("work_order"))
		if doc.transfer_material_against == "Work Order" or doc.skip_transfer:
			return

		other_job_cards_qty = self.get_other_job_cards_qty()
		unmatched_rows = list(self.items)
		for d in doc.required_items:
			self.set_required_item(doc, d, other_job_cards_qty, unmatched_rows)

		for row in unmatched_rows:
			if not flt(row.transferred_qty):
				self.remove(row)

	def get_other_job_cards_qty(self) -> frappe._dict:
		"""For Quantity and Required Qty per item of the other job cards of this operation."""
		job_card = frappe.qb.DocType("Job Card")
		job_card_item = frappe.qb.DocType("Job Card Item")
		other_job_cards = (
			(job_card.work_order == self.work_order)
			& (job_card.operation_id == self.operation_id)
			& (job_card.name != (self.name or ""))
			& (job_card.docstatus < 2)
			& (IfNull(job_card.is_corrective_job_card, 0) == 0)
		)
		for_quantity = frappe.qb.from_(job_card).select(Sum(job_card.for_quantity)).where(other_job_cards)
		required_qty = (
			frappe.qb.from_(job_card_item)
			.join(job_card)
			.on(job_card_item.parent == job_card.name)
			.select(job_card_item.item_code, Sum(job_card_item.required_qty))
			.where(other_job_cards)
			.groupby(job_card_item.item_code)
		)
		return frappe._dict(for_quantity=flt(for_quantity.run()[0][0]), required_qty=dict(required_qty.run()))

	def set_required_item(self, doc, d, other_job_cards_qty, unmatched_rows):
		if not d.operation:
			frappe.throw(
				_("Row {0} : Operation is required against the raw material item {1}").format(
					d.idx, d.item_code
				)
			)

		if self.get("operation") != d.operation and not self.is_corrective_job_card:
			return

		required_qty = self.get_required_qty(d, doc.qty, other_job_cards_qty)
		if row := next((row for row in unmatched_rows if row.item_code == d.item_code), None):
			unmatched_rows.remove(row)
			row.required_qty = max(required_qty, flt(row.transferred_qty))
			return

		# Rows added in validate miss the link fetches, so set the fetched fields here.
		item = frappe.get_cached_value("Item", d.item_code, ["stock_uom", "item_group"], as_dict=True)
		self.append(
			"items",
			{
				"item_code": d.item_code,
				"source_warehouse": d.source_warehouse,
				"uom": item.stock_uom,
				"stock_uom": item.stock_uom,
				"item_group": item.item_group,
				"item_name": d.item_name,
				"description": d.description,
				"required_qty": required_qty,
			},
		)

	def get_required_qty(self, d, operation_qty, other_job_cards_qty) -> float:
		"""This job card's share of the work order item: the rounded qty up to the operation's
		running For Quantity, less what the other job cards of the operation hold."""
		precision = self.precision("required_qty", "items")
		total_for_quantity = other_job_cards_qty.for_quantity + flt(self.for_quantity)
		total_qty = flt(flt(d.required_qty) * total_for_quantity / flt(operation_qty), precision)
		return flt(total_qty - flt(other_job_cards_qty.required_qty.get(d.item_code)), precision)

	def before_save(self):
		self.set_expected_and_actual_time()
		self.set_process_loss()

	def on_submit(self):
		self.validate_transfer_qty()
		self.validate_job_card()
		self.validate_later_operations()
		self.update_work_order()
		self.set_transferred_qty()

	def on_cancel(self):
		self.ignore_linked_doctypes = ("Quality Inspection",)
		self.update_work_order()
		self.validate_later_operations()
		self.set_transferred_qty()

	def validate_transfer_qty(self):
		if (
			not self.is_corrective_job_card
			and self.items
			and (self.transferred_qty < self.for_quantity or self.has_short_transferred_material())
		):
			frappe.throw(
				_(
					"Materials needs to be transferred to the work in progress warehouse for the job card {0}"
				).format(self.name)
			)

	def has_short_transferred_material(self):
		if not (self.work_order and flt(self.for_quantity)):
			return False

		wo_qty = flt(frappe.db.get_value("Work Order", self.work_order, "qty"))
		if not wo_qty:
			return False

		wo_items = frappe.get_all(
			"Work Order Item",
			filters={"parent": self.work_order, "parenttype": "Work Order", "operation": self.operation},
			fields=["item_code", "required_qty"],
		)
		transferred = dict(
			frappe.get_all(
				"Job Card Item",
				filters={"parent": self.name, "parenttype": "Job Card"},
				fields=["item_code", "transferred_qty"],
				as_list=True,
			)
		)
		other_job_cards_qty = self.get_other_job_cards_qty()
		precision = self.precision("transferred_qty", "items")
		for row in wo_items:
			expected = self.get_required_qty(row, wo_qty, other_job_cards_qty)
			if flt(transferred.get(row.item_code), precision) < flt(expected, precision):
				return True
		return False

	def validate_job_card(self):
		if self.work_order and frappe.get_cached_value("Work Order", self.work_order, "status") == "Stopped":
			frappe.throw(
				_("Transaction not allowed against stopped Work Order {0}").format(
					get_link_to_form("Work Order", self.work_order)
				)
			)

		if not self.time_logs:
			frappe.throw(
				_("Time logs are required for {0} {1}").format(
					bold("Job Card"), get_link_to_form("Job Card", self.name)
				)
			)
		elif frappe.db.get_single_value("Manufacturing Settings", "enforce_time_logs"):
			for row in self.time_logs:
				if not row.from_time or not row.to_time:
					frappe.throw(
						_("Row #{0}: From Time and To Time fields are required").format(row.idx),
					)

		precision = self.precision("total_completed_qty")
		total_completed_qty = flt(
			flt(self.total_completed_qty, precision) + flt(self.process_loss_qty, precision)
		)

		if self.for_quantity and flt(total_completed_qty, precision) != flt(self.for_quantity, precision):
			total_completed_qty_label = bold(_("Total Completed Qty"))
			qty_to_manufacture = bold(_("Qty to Manufacture"))

			frappe.throw(
				_("The {0} ({1}) must be equal to {2} ({3})").format(
					total_completed_qty_label,
					bold(flt(total_completed_qty, precision)),
					qty_to_manufacture,
					bold(self.for_quantity),
				)
			)

	def set_expected_and_actual_time(self):
		if not self.time_logs:
			self.actual_start_date = self.actual_end_date = None

		for child_table, start_field, end_field, time_required in [
			("scheduled_time_logs", "expected_start_date", "expected_end_date", "time_required"),
			("time_logs", "actual_start_date", "actual_end_date", "total_time_in_mins"),
		]:
			if not self.get(child_table):
				continue

			time_list = []
			time_in_mins = 0.0
			for row in self.get(child_table):
				time_in_mins += flt(row.get("time_in_mins"))
				for field in ["from_time", "to_time"]:
					if row.get(field):
						time_list.append(get_datetime(row.get(field)))

			if time_list:
				self.set(start_field, min(time_list))
				if end_field == "actual_end_date" and not self.time_logs[-1].to_time:
					self.set(end_field, "")
					return

				self.set(end_field, max(time_list))

			if child_table == "time_logs":
				time_in_mins = flt(
					get_workstation_minutes(self.time_logs), self.precision("total_time_in_mins")
				)

			self.set(time_required, time_in_mins)

	def set_process_loss(self):
		precision = self.precision("total_completed_qty")
		should_set_process_loss = self.total_completed_qty or self.process_loss_qty

		self.process_loss_qty = 0.0
		if should_set_process_loss and self.for_quantity > self.total_completed_qty:
			self.process_loss_qty = flt(self.for_quantity, precision) - flt(
				self.total_completed_qty, precision
			)

	def update_work_order(self):
		if not self.work_order:
			return

		if self.is_corrective_job_card and not cint(
			frappe.db.get_single_value(
				"Manufacturing Settings", "add_corrective_operation_cost_in_finished_good_valuation"
			)
		):
			return

		for_quantity, time_in_mins, process_loss_qty = 0, 0, 0
		_from_time_list, _to_time_list = [], []

		data = self.get_current_operation_data()
		if data and len(data) > 0:
			for_quantity = flt(data[0].completed_qty)
			time_in_mins = flt(data[0].time_in_mins)
			process_loss_qty = flt(data[0].process_loss_qty)

		wo = frappe.get_doc("Work Order", self.work_order)

		if self.is_corrective_job_card:
			self.update_corrective_in_work_order(wo)

		elif self.operation_id:
			self.validate_produced_quantity(for_quantity, process_loss_qty, wo)
			self.update_work_order_data(for_quantity, process_loss_qty, time_in_mins, wo)

	def update_corrective_in_work_order(self, wo):
		corrective_operation_cost = sum(
			flt(row.total_time_in_mins) / 60 * flt(row.hour_rate)
			for row in frappe.get_all(
				"Job Card",
				fields=["total_time_in_mins", "hour_rate"],
				filters={"is_corrective_job_card": 1, "docstatus": 1, "work_order": self.work_order},
			)
		)
		wo.corrective_operation_cost = flt(
			corrective_operation_cost, wo.precision("corrective_operation_cost")
		)

		wo.calculate_operating_cost()
		wo.flags.ignore_validate_update_after_submit = True
		wo.save()

	def validate_produced_quantity(self, for_quantity, process_loss_qty, wo):
		if self.docstatus < 2:
			return

		if wo.produced_qty > for_quantity + process_loss_qty:
			first_part_msg = _(
				"The {0} {1} is used to calculate the valuation cost for the finished good {2}."
			).format(frappe.bold(_("Job Card")), frappe.bold(self.name), frappe.bold(self.production_item))

			second_part_msg = _(
				"Kindly cancel the Manufacturing Entries first against the work order {0}."
			).format(frappe.bold(get_link_to_form("Work Order", self.work_order)))

			frappe.throw(first_part_msg + " " + second_part_msg, JobCardCancelError, title=_("Error"))

	def update_work_order_data(self, for_quantity, process_loss_qty, time_in_mins, wo):
		jc = frappe.qb.DocType("Job Card")
		jctl = frappe.qb.DocType("Job Card Time Log")

		time_data = (
			frappe.qb.from_(jc)
			.from_(jctl)
			.select(Min(jctl.from_time).as_("start_time"), Max(jctl.to_time).as_("end_time"))
			.where(
				(jctl.parent == jc.name)
				& (jc.work_order == self.work_order)
				& (jc.operation_id == self.operation_id)
				& (jc.docstatus == 1)
				& (IfNull(jc.is_corrective_job_card, 0) == 0)
			)
		).run(as_dict=True)

		for data in wo.operations:
			if data.get("name") == self.operation_id:
				data.completed_qty = for_quantity
				data.process_loss_qty = process_loss_qty
				data.actual_operation_time = time_in_mins
				data.actual_start_time = time_data[0].start_time if time_data else None
				data.actual_end_time = time_data[0].end_time if time_data else None

		wo.flags.ignore_validate_update_after_submit = True
		wo.update_operation_status(self.operation_id)
		wo.calculate_operating_cost()
		wo.set_actual_dates()
		wo.save()

	def get_current_operation_data(self):
		return frappe.get_all(
			"Job Card",
			fields=[
				"sum(total_time_in_mins) as time_in_mins",
				"sum(total_completed_qty) as completed_qty",
				"sum(process_loss_qty) as process_loss_qty",
			],
			filters={
				"docstatus": 1,
				"work_order": self.work_order,
				"operation_id": self.operation_id,
				"is_corrective_job_card": 0,
			},
		)

	def set_transferred_qty_in_job_card_item(self, ste_doc):
		def _get_job_card_items_transferred_qty(ste_doc):
			from frappe.query_builder.functions import Sum

			job_card_items_transferred_qty = {}
			job_card_items = [x.get("job_card_item") for x in ste_doc.get("items") if x.get("job_card_item")]

			if job_card_items:
				se = frappe.qb.DocType("Stock Entry")
				sed = frappe.qb.DocType("Stock Entry Detail")

				query = (
					frappe.qb.from_(sed)
					.join(se)
					.on(sed.parent == se.name)
					.select(
						sed.job_card_item,
						Sum(Case().when(se.is_return == 1, -sed.transfer_qty).else_(sed.transfer_qty)),
					)
					.where(
						(sed.job_card_item.isin(job_card_items))
						& (se.docstatus == 1)
						& (se.purpose == "Material Transfer for Manufacture")
					)
					.groupby(sed.job_card_item)
				)

				job_card_items_transferred_qty = frappe._dict(query.run(as_list=True))

			return job_card_items_transferred_qty

		def _validate_over_transfer(row, transferred_qty):
			"Block over transfer of items if not allowed in settings."
			required_qty = frappe.db.get_value("Job Card Item", row.job_card_item, "required_qty")
			is_excess = flt(transferred_qty) > flt(required_qty)
			if is_excess:
				frappe.throw(
					_(
						"Row #{0}: Cannot transfer more than Required Qty {1} for Item {2} against Job Card {3}"
					).format(
						row.idx, frappe.bold(required_qty), frappe.bold(row.item_code), ste_doc.job_card
					),
					title=_("Excess Transfer"),
					exc=JobCardOverTransferError,
				)

		job_card_items_transferred_qty = _get_job_card_items_transferred_qty(ste_doc) or {}
		allow_excess = frappe.db.get_single_value("Manufacturing Settings", "job_card_excess_transfer")

		for row in ste_doc.items:
			if not row.job_card_item:
				continue

			transferred_qty = flt(job_card_items_transferred_qty.get(row.job_card_item, 0.0))
			if flt(transferred_qty, 6) < 0:
				self.throw_components_already_returned()

			if not allow_excess:
				_validate_over_transfer(row, transferred_qty)

			frappe.db.set_value("Job Card Item", row.job_card_item, "transferred_qty", flt(transferred_qty))

		self.set_status(update_status=True)

	def throw_components_already_returned(self):
		frappe.throw(
			_(
				"Job Card {0} has more components returned than transferred. Cancel its return entries first."
			).format(get_link_to_form("Job Card", self.name)),
			title=_("Components Returned"),
		)

	def set_transferred_qty(self, update_status=False):
		"Set total FG Qty in Job Card for which RM was transferred."
		if not self.items:
			self.transferred_qty = self.for_quantity if self.docstatus == 1 else 0

		doc = frappe.get_doc("Work Order", self.get("work_order"))
		if doc.transfer_material_against == "Work Order" or doc.skip_transfer:
			return

		if self.items:
			# sum of 'For Quantity' of Stock Entries against JC
			stock_entry = frappe.qb.DocType("Stock Entry")
			fg_completed_qty = (
				Case()
				.when(stock_entry.is_return == 1, -stock_entry.fg_completed_qty)
				.else_(stock_entry.fg_completed_qty)
			)
			self.transferred_qty = flt(
				(
					frappe.qb.from_(stock_entry)
					.select(Sum(fg_completed_qty))
					.where(
						(stock_entry.job_card == self.name)
						& (stock_entry.work_order == self.work_order)
						& (stock_entry.docstatus == 1)
						& (stock_entry.purpose == "Material Transfer for Manufacture")
					)
				).run()[0][0]
			)

		if flt(self.transferred_qty, 6) < 0:
			self.throw_components_already_returned()

<<<<<<< HEAD
		self.db_set("transferred_qty", self.transferred_qty)

		qty = 0
		if self.work_order:
			if doc.transfer_material_against == "Job Card" and not doc.skip_transfer:
				min_qty = []
				for d in doc.operations:
					completed_qty = (
						flt(d.completed_qty) + flt(d.process_loss_qty) + get_upstream_process_loss(doc, d)
					)
					if completed_qty:
						min_qty.append(completed_qty)
					else:
						min_qty = []
						break

				if min_qty:
					qty = min(min_qty)
=======
	def has_short_transferred_material(self):
		"""A row transferred below its Required Qty, or a material of the operation with no row."""
		if not (self.work_order and flt(self.for_quantity)):
			return False

		if self.get_rows_to_move():
			return True

		return self.has_missing_material({row.item_code for row in self.items})

	def has_missing_material(self, item_codes):
		"""Whether the card has no row for a material of its operation that it has a share of."""
		wo_qty = self.get_work_order_qty_details().operation_qty
		if not wo_qty:
			return False

		wo_items = frappe.get_all(
			"Work Order Item",
			filters={"parent": self.work_order, "parenttype": "Work Order"},
			fields=["item_code", "required_qty", "operation", "operation_row_id"],
		)
		missing = [row for row in wo_items if self.is_own_material(row) and row.item_code not in item_codes]
		if not missing:
			return False

		other_job_cards_qty = self.get_other_job_cards_qty()
		precision = self.precision("required_qty", "items")
		return any(
			flt(self.get_required_qty(row, wo_qty, other_job_cards_qty), precision) > 0 for row in missing
		)
>>>>>>> 1e23b43 (fix(manufacturing): check a Job Card's transfer against its own Required Qty)

				doc.db_set("material_transferred_for_manufacturing", qty)

		self.set_status(update_status)

	def set_requested_qty(self):
		mr = frappe.qb.DocType("Material Request")
		mr_item = frappe.qb.DocType("Material Request Item")
		requested = frappe._dict(
			(
				frappe.qb.from_(mr_item)
				.inner_join(mr)
				.on(mr_item.parent == mr.name)
				.select(mr_item.job_card_item, Sum(mr_item.stock_qty))
				.where((mr.job_card == self.name) & (mr.docstatus == 1) & (mr.status != "Stopped"))
				.groupby(mr_item.job_card_item)
			).run()
		)

		items = [d for d in self.items if flt(d.required_qty) > 0]
		requested_fraction = (
			min(flt(requested.get(d.name)) / flt(d.required_qty) for d in items) if items else 0.0
		)
		self.db_set(
			"requested_qty", flt(requested_fraction * flt(self.for_quantity), self.precision("requested_qty"))
		)

	def set_status(self, update_status=False):
		if self.status == "On Hold" and self.docstatus == 0:
			return

		self.status = {0: "Open", 1: "Submitted", 2: "Cancelled"}[self.docstatus or 0]

		if self.docstatus < 2:
			if self.items:
				item_data = frappe.get_all(
					"Job Card Item",
					filters={"parent": self.name},
					fields=["transferred_qty", "required_qty"],
				)
				all_transferred = item_data and all(
					flt(d.transferred_qty) >= flt(d.required_qty) for d in item_data
				)
				any_transferred = any(flt(d.transferred_qty) > 0 for d in item_data)

				if all_transferred:
					self.status = "Material Transferred"
				elif any_transferred:
					self.status = "Partially Transferred"
			elif flt(self.for_quantity) <= flt(self.transferred_qty):
				self.status = "Material Transferred"

			if self.time_logs:
				self.status = "Work In Progress"

			completed_qty = flt(
				flt(self.total_completed_qty) + flt(self.process_loss_qty),
				self.precision("total_completed_qty"),
			)
			if self.docstatus == 1 and (self.for_quantity <= completed_qty or not self.items):
				self.status = "Completed"

		if update_status:
			self.db_set("status", self.status)

		if self.status in ["Completed", "Work In Progress"]:
			status = {
				"Completed": "Off",
				"Work In Progress": "Production",
			}.get(self.status)

			self.update_status_in_workstation(status)

	def set_wip_warehouse(self):
		if not self.wip_warehouse:
			self.wip_warehouse = frappe.db.get_single_value("Manufacturing Settings", "default_wip_warehouse")

	def validate_operation_id(self):
		if (
			self.get("operation_id")
			and self.get("operation_row_number")
			and self.operation
			and self.work_order
			and frappe.get_cached_value("Work Order Operation", self.operation_row_number, "name")
			!= self.operation_id
		):
			work_order = bold(get_link_to_form("Work Order", self.work_order))
			frappe.throw(
				_("Operation {0} does not belong to the work order {1}").format(
					bold(self.operation), work_order
				),
				OperationMismatchError,
			)

	def validate_sequence_id(self):
		if self.is_corrective_job_card:
			return

		if not (self.work_order and self.sequence_id):
			return

		current_operation_qty = 0.0
		data = self.get_current_operation_data()
		if data and len(data) > 0:
			current_operation_qty = flt(data[0].completed_qty)

		current_operation_qty = flt(
			current_operation_qty + flt(self.total_completed_qty), self.precision("total_completed_qty")
		)

		data = frappe.get_all(
			"Work Order Operation",
			fields=["operation", "status", "completed_qty", "sequence_id"],
			filters={"docstatus": 1, "parent": self.work_order, "sequence_id": ("<", self.sequence_id)},
			order_by="sequence_id, idx",
		)

		message = "Job Card {}: As per the sequence of the operations in the work order {}".format(
			bold(self.name), bold(get_link_to_form("Work Order", self.work_order))
		)

		for row in data:
			if row.status != "Completed" and row.completed_qty < current_operation_qty:
				frappe.throw(
					_("{0}, complete the operation {1} before the operation {2}.").format(
						message, bold(row.operation), bold(self.operation)
					),
					OperationSequenceError,
				)

			if row.completed_qty < current_operation_qty:
				frappe.throw(
					_(
						"The completed quantity {0} of an operation {1} cannot be greater than the completed quantity {2} of a previous operation {3}."
					).format(
						bold(current_operation_qty),
						bold(self.operation),
						bold(row.completed_qty),
						bold(row.operation),
					)
				)

	def validate_later_operations(self):
		if self.is_corrective_job_card or not (self.work_order and self.sequence_id and self.operation_id):
			return

		data = self.get_current_operation_data()
		operation_qty = flt(data[0].completed_qty) if data else 0.0
		later_operations = frappe.get_all(
			"Work Order Operation",
			filters={"parent": self.work_order, "sequence_id": (">", self.sequence_id)},
			fields=["operation", "completed_qty", "process_loss_qty"],
		)
		for row in later_operations:
			used_qty = flt(
				flt(row.completed_qty) + flt(row.process_loss_qty), self.precision("total_completed_qty")
			)
			if used_qty > operation_qty:
				frappe.throw(
					_(
						"Operation {0} has already completed or lost {1}, more than the {2} that operation {3} would have. Cancel the Job Cards of operation {0} first."
					).format(
						bold(row.operation),
						bold(used_qty),
						bold(operation_qty),
						bold(self.operation),
					),
					OperationSequenceError,
				)

	def get_operation_input_qty(self):
		"""Qty of the previous operation used by submitted job cards of this operation and this card's completed qty."""
		submitted = self.get_current_operation_data()[0]
		return flt(submitted.completed_qty) + flt(submitted.process_loss_qty) + flt(self.total_completed_qty)

	def validate_input_from_previous_operations(self):
		"""Completed qty and process loss together can't exceed what the previous operation completed.
		Once the previous operation is done, its loss is taken off this card's loss and For Quantity."""
		if self.is_corrective_job_card or not self.sequence_id:
			return

		previous_operations = frappe.get_all(
			"Work Order Operation",
			fields=["operation", "status", "completed_qty"],
			filters={"docstatus": 1, "parent": self.work_order, "sequence_id": ("<", self.sequence_id)},
		)
		if not previous_operations:
			return

		previous = min(previous_operations, key=lambda row: flt(row.completed_qty))
		precision = self.precision("total_completed_qty")
		input_qty = flt(self.get_operation_input_qty() + flt(self.process_loss_qty), precision)
		excess_qty = flt(input_qty - flt(previous.completed_qty), precision)
		if excess_qty <= 0:
			return

		if previous.status == "Completed" and excess_qty <= flt(self.process_loss_qty, precision):
			self.process_loss_qty = flt(
				self.process_loss_qty - excess_qty, self.precision("process_loss_qty")
			)
			self.for_quantity = flt(self.for_quantity - excess_qty, self.precision("for_quantity"))
			return

		frappe.throw(
			_(
				"Job Card {0}: Completed Qty and Process Loss of operation {1} add up to {2}, but the previous operation {3} completed only {4}. Reduce {5} to {6}."
			).format(
				bold(self.name),
				bold(self.operation),
				bold(input_qty),
				bold(previous.operation),
				bold(flt(previous.completed_qty, precision)),
				_(self.meta.get_label("for_quantity")),
				bold(flt(self.for_quantity - input_qty + flt(previous.completed_qty), precision)),
			),
			OperationSequenceError,
		)

	def validate_work_order(self):
		if self.is_work_order_closed():
			frappe.throw(_("You can't make any changes to Job Card since Work Order is closed."))

	def is_work_order_closed(self):
		if self.work_order:
			status = frappe.get_value("Work Order", self.work_order, "status")

			if status in ["Closed", "Stopped"]:
				return True

		return False

	def update_status_in_workstation(self, status):
		if not self.workstation:
			return

		frappe.db.set_value("Workstation", self.workstation, "status", status)


def get_sorted_working_hours(workstation_doc):
	return sorted(
		(row for row in workstation_doc.working_hours if row.enabled),
		key=lambda row: get_time(row.start_time),
	)


@frappe.whitelist()
def make_time_log(args):
	if isinstance(args, str):
		args = json.loads(args)

	args = frappe._dict(args)
	doc = frappe.get_doc("Job Card", args.job_card_id)
	doc.validate_sequence_id()
	doc.add_time_log(args)


@frappe.whitelist()
def get_operation_details(work_order, operation):
	frappe.has_permission("Work Order", "read", doc=work_order, throw=True)

	if work_order and operation:
		return frappe.get_all(
			"Work Order Operation",
			fields=["name", "idx"],
			filters={"parent": work_order, "operation": operation},
		)


@frappe.whitelist()
def get_operations(doctype, txt, searchfield, start, page_len, filters):
	if not filters.get("work_order"):
		frappe.msgprint(_("Please select a Work Order first."))
		return []

	frappe.has_permission("Work Order", "read", doc=filters.get("work_order"), throw=True)
	args = {"parent": filters.get("work_order")}
	if txt:
		args["operation"] = ("like", f"%{txt}%")

	return frappe.get_all(
		"Work Order Operation",
		filters=args,
		fields=["distinct operation as operation"],
		limit_start=start,
		limit_page_length=page_len,
		order_by="idx asc",
		as_list=1,
	)


@frappe.whitelist()
def make_material_request(source_name, target_doc=None):
	def update_item(obj, target, source_parent):
		target.warehouse = source_parent.wip_warehouse

	def set_missing_values(source, target):
		target.material_request_type = "Material Transfer"

	doclist = get_mapped_doc(
		"Job Card",
		source_name,
		{
			"Job Card": {
				"doctype": "Material Request",
				"field_map": {
					"name": "job_card",
				},
			},
			"Job Card Item": {
				"doctype": "Material Request Item",
				"field_map": {"required_qty": "qty", "uom": "stock_uom", "name": "job_card_item"},
				"postprocess": update_item,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


@frappe.whitelist()
def make_stock_entry(source_name: str, target_doc: Document | str | None = None):
	def update_item(source, target, source_parent):
		target.t_warehouse = source_parent.wip_warehouse

		if not target.conversion_factor:
			target.conversion_factor = 1

		pending_rm_qty = flt(source.required_qty) - flt(source.transferred_qty)
		target.qty = pending_rm_qty if pending_rm_qty > 0 else flt(source.required_qty)

	def set_missing_values(source, target):
		if not source.items:
			frappe.throw(_("This Job Card has no raw materials to transfer."))

		target.purpose = "Material Transfer for Manufacture"
		target.from_bom = 1

		# avoid negative 'For Quantity'
		pending_fg_qty = flt(source.get("for_quantity", 0)) - flt(source.get("transferred_qty", 0))
		target.fg_completed_qty = pending_fg_qty if pending_fg_qty > 0 else 0

		target.set_missing_values()
		target.set_stock_entry_type()

		wo_allows_alternate_item = frappe.db.get_value(
			"Work Order", target.work_order, "allow_alternative_item"
		)
		for item in target.items:
			item.allow_alternative_item = int(
				wo_allows_alternate_item
				and frappe.get_cached_value("Item", item.item_code, "allow_alternative_item")
			)

	allow_excess_transfer = frappe.db.get_single_value("Manufacturing Settings", "job_card_excess_transfer")
	doclist = get_mapped_doc(
		"Job Card",
		source_name,
		{
			"Job Card": {
				"doctype": "Stock Entry",
				"field_map": {"name": "job_card", "for_quantity": "fg_completed_qty"},
			},
			"Job Card Item": {
				"doctype": "Stock Entry Detail",
				"field_map": {
					"source_warehouse": "s_warehouse",
					"required_qty": "qty",
					"name": "job_card_item",
				},
				"postprocess": update_item,
				"condition": lambda doc: flt(doc.required_qty) > 0
				and (allow_excess_transfer or flt(doc.required_qty) > flt(doc.transferred_qty)),
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


def merge_time_logs_per_job_card(time_logs):
	time_logs = [frappe._dict(log) for log in time_logs]
	merged = [log for log in time_logs if not log.name]
	for name in dict.fromkeys(log.name for log in time_logs if log.name):
		for log in sorted((log for log in time_logs if log.name == name), key=lambda log: log.from_time):
			if merged and merged[-1].name == name and log.from_time < merged[-1].to_time:
				merged[-1].to_time = max(merged[-1].to_time, log.to_time)
			else:
				merged.append(log)
	return merged


def get_workstation_minutes(time_logs):
	intervals, minutes = [], 0.0
	for row in time_logs:
		if row.from_time and (row.to_time or flt(row.time_in_mins)):
			start = get_datetime(row.from_time)
			end = (
				get_datetime(row.to_time)
				if row.to_time
				else add_to_date(start, minutes=flt(row.time_in_mins))
			)
			intervals.append((start, end))
		else:
			minutes += flt(row.time_in_mins)

	current_start = current_end = None
	for start, end in sorted(intervals):
		if current_end and start <= current_end:
			current_end = max(current_end, end)
			continue
		if current_end:
			minutes += time_diff_in_minutes(current_end, current_start)
		current_start, current_end = start, end

	if current_end:
		minutes += time_diff_in_minutes(current_end, current_start)
	return minutes


def time_diff_in_minutes(string_ed_date, string_st_date):
	return time_diff(string_ed_date, string_st_date).total_seconds() / 60


@frappe.whitelist()
def get_job_details(start: str, end: str, filters: str | None = None):
	events = []

	event_color = {
		"Completed": "#cdf5a6",
		"Material Transferred": "#ffdd9e",
		"Partially Transferred": "#ffe5b4",
		"Work In Progress": "#D3D3D3",
	}

	from frappe.desk.reportview import get_filters_cond, get_match_cond

	conditions = get_filters_cond("Job Card", filters, []) + get_match_cond("Job Card")

	job_cards = frappe.db.sql(
		f""" SELECT `tabJob Card`.name, `tabJob Card`.work_order,
			`tabJob Card`.status, ifnull(`tabJob Card`.remarks, ''),
			min(`tabJob Card Time Log`.from_time) as from_time,
			max(`tabJob Card Time Log`.to_time) as to_time
		FROM `tabJob Card` , `tabJob Card Time Log`
		WHERE
			`tabJob Card`.name = `tabJob Card Time Log`.parent {conditions}
			group by `tabJob Card`.name""",
		as_dict=1,
	)

	for d in job_cards:
		subject_data = []
		for field in ["name", "work_order", "remarks"]:
			if not d.get(field):
				continue

			subject_data.append(d.get(field))

		color = event_color.get(d.status)
		job_card_data = {
			"from_time": d.from_time,
			"to_time": d.to_time,
			"name": d.name,
			"subject": "\n".join(subject_data),
			"color": color if color else "#89bcde",
		}

		events.append(job_card_data)

	return events


@frappe.whitelist()
def make_stock_return_entry(job_card: str):
	frappe.has_permission("Stock Entry", "create", throw=True)
	job_card_doc = frappe.get_doc("Job Card", job_card)
	job_card_doc.check_permission("read")

	stock_entry = frappe.new_doc("Stock Entry")
	stock_entry.company = job_card_doc.company
	stock_entry.from_bom = 1
	stock_entry.is_return = 1
	stock_entry.work_order = job_card_doc.work_order
	stock_entry.job_card = job_card_doc.name
	stock_entry.purpose = "Material Transfer for Manufacture"
	stock_entry.bom_no = job_card_doc.bom_no
	stock_entry.fg_completed_qty = job_card_doc.transferred_qty
	stock_entry.add_transfered_raw_materials_in_items()
	stock_entry.set_stock_entry_type()

	job_card_items = {row.item_code: row.name for row in job_card_doc.items}
	for row in stock_entry.items:
		row.job_card_item = job_card_items.get(row.original_item or row.item_code)

	return stock_entry


@frappe.whitelist()
def make_corrective_job_card(source_name, operation=None, for_operation=None, target_doc=None):
	def set_missing_values(source, target):
		target.is_corrective_job_card = 1
		target.operation = operation
		target.for_operation = for_operation
		target.total_completed_qty = 0
		target.process_loss_qty = 0

		target.set("time_logs", [])
		target.set("employee", [])
		target.set("items", [])
		target.set("sub_operations", [])
		target.set_sub_operations()
		target.get_required_items()
		target.validate_time_logs()

	doclist = get_mapped_doc(
		"Job Card",
		source_name,
		{
			"Job Card": {
				"doctype": "Job Card",
				"field_map": {
					"name": "for_job_card",
				},
			}
		},
		target_doc,
		set_missing_values,
	)

	return doclist
