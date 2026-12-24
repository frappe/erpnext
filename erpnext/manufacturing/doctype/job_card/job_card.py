# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt
import datetime
import json

import frappe
from frappe import _, bold
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder import Case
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
	now_datetime,
	time_diff,
	time_diff_in_hours,
)

from erpnext.controllers.stock_controller import (
	QualityInspectionNotSubmittedError,
	QualityInspectionRejectedError,
)
from erpnext.manufacturing.doctype.bom.bom import add_additional_cost, get_bom_items_as_dict
from erpnext.manufacturing.doctype.manufacturing_settings.manufacturing_settings import (
	get_mins_between_operations,
)
from erpnext.manufacturing.doctype.production_plan.work_order_quantities import (
	ProductionPlanWorkOrderQuantities,
)
from erpnext.manufacturing.doctype.work_order.work_order import (
	get_operation_qty,
	get_upstream_process_loss,
)
from erpnext.manufacturing.doctype.workstation_type.workstation_type import get_workstations
from erpnext.subcontracting.doctype.subcontracting_bom.subcontracting_bom import (
	get_subcontracting_boms_for_finished_goods,
)

CLOSED_WORK_ORDER_STATUSES = ("Closed", "Stopped")
RUNNING_TIME_LOG_END = datetime.datetime(9999, 12, 31)


class OverlapError(frappe.ValidationError):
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
		from erpnext.manufacturing.doctype.job_card_secondary_item.job_card_secondary_item import (
			JobCardSecondaryItem,
		)
		from erpnext.manufacturing.doctype.job_card_time_log.job_card_time_log import JobCardTimeLog

		actual_end_date: DF.Datetime | None
		actual_start_date: DF.Datetime | None
		amended_from: DF.Link | None
		backflush_from_wip_warehouse: DF.Check
		barcode: DF.Barcode | None
		batch_no: DF.Link | None
		bom_no: DF.Link | None
		company: DF.Link
		employee: DF.TableMultiSelect[JobCardTimeLog]
		expected_end_date: DF.Datetime | None
		expected_start_date: DF.Datetime | None
		finished_good: DF.Link | None
		for_job_card: DF.Link | None
		for_operation: DF.Link | None
		for_quantity: DF.Float
		hour_rate: DF.Currency
		is_corrective_job_card: DF.Check
		is_paused: DF.Check
		is_subcontracted: DF.Check
		item_name: DF.ReadOnly | None
		items: DF.Table[JobCardItem]
		manufactured_qty: DF.Float
		naming_series: DF.Literal["PO-JOB.#####"]
		operation: DF.Link
		operation_id: DF.Data | None
		operation_row_id: DF.Int
		pending_qty: DF.Float
		posting_date: DF.Date | None
		process_loss_qty: DF.Float
		production_item: DF.Link | None
		project: DF.Link | None
		quality_inspection: DF.Link | None
		quality_inspection_template: DF.Link | None
		remarks: DF.SmallText | None
		requested_qty: DF.Float
		scheduled_time_logs: DF.Table[JobCardScheduledTime]
		secondary_items: DF.Table[JobCardSecondaryItem]
		semi_fg_bom: DF.Link | None
		sequence_id: DF.Int
		serial_and_batch_bundle: DF.Link | None
		serial_no: DF.SmallText | None
		skip_material_transfer: DF.Check
		skip_semi_finished_goods: DF.Check
		source_warehouse: DF.Link | None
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
		stock_uom: DF.Link | None
		sub_operations: DF.Table[JobCardOperation]
		target_warehouse: DF.Link | None
		time_logs: DF.Table[JobCardTimeLog]
		time_required: DF.Float
		total_completed_qty: DF.Float
		total_time_in_mins: DF.Float
		track_semi_finished_goods: DF.Check
		transferred_qty: DF.Float
		wip_warehouse: DF.Link | None
		work_order: DF.Link
		workstation: DF.Link
		workstation_type: DF.Link | None
	# end: auto-generated types

	def onload(self):
		excess_transfer = frappe.db.get_single_value("Manufacturing Settings", "job_card_excess_transfer")
		self.set_onload("job_card_excess_transfer", excess_transfer)
		self.set_onload(
			"enforce_time_logs", frappe.db.get_single_value("Manufacturing Settings", "enforce_time_logs")
		)
		self.set_onload("work_order_closed", self.is_work_order_closed())
		self.set_onload("has_stock_entry", self.has_stock_entry())
		if not self.track_semi_finished_goods:
			self.set_onload("overproduction_percentage", self.overproduction_percentage)
		if self.docstatus == 0:
			self.set_onload("max_completable_qty", self.get_max_completable_qty())

	def on_discard(self):
		self.db_set("status", "Cancelled")
		self.clear_breakdown()

	def on_trash(self):
		if self.docstatus == 0:
			self.clear_breakdown()

	def has_stock_entry(self):
		return frappe.db.exists("Stock Entry", {"job_card": self.name, "docstatus": ["!=", 2]})

	def before_validate(self):
		self.set_wip_warehouse()
		self.set_stock_uom()

	def validate(self):
		self.validate_time_logs()
		self.set_status()
		self.set_operation_id()
		self.set_operation_row_id()
		self.reset_required_items()
		self.set_hour_rate()
		# A draft without time logs or loss can be edited. Start, progress and submit follow the sequence.
		if self.docstatus == 1 or self.time_logs or flt(self.process_loss_qty):
			self.validate_sequence_id()
		self.set_sub_operations()
		self.link_secondary_items_to_bom()
		self.update_sub_operation_status()
		if self.sub_operations:
			self.set_total_completed_qty_from_sub_operations()

		self.validate_on_hold()
		self.validate_pending_qty()
		self.validate_work_order()
		self.set_employees()

		if self.docstatus == 1:
			self.validate_input_from_previous_operations()
			self.validate_semi_finished_goods()

	def validate_pending_qty(self):
		precision = self.precision("total_completed_qty")
		remaining_qty = flt(flt(self.for_quantity) - flt(self.total_completed_qty), precision)
		if flt(self.pending_qty, precision) > 0 and flt(self.pending_qty, precision) > remaining_qty:
			frappe.throw(
				_("Pending Qty {0} cannot be more than the {1} left after the Total Completed Qty").format(
					bold(self.get_qty_with_uom(self.pending_qty)), bold(self.get_qty_with_uom(remaining_qty))
				)
			)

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
		return [row for row in self.items if flt(row.transferred_qty) < flt(row.required_qty)]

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

	@property
	def produced_item(self):
		"""The semi-finished good this operation makes, else the Work Order's production item."""
		return self.finished_good or self.production_item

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

	def validate_job_card_qty(self):
		if self.is_corrective_job_card or not (self.operation_id and self.work_order):
			return

		wo_qty = self.get_work_order_qty_details().operation_qty

		over_production_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)

		wo_qty = wo_qty + (wo_qty * over_production_percentage / 100)

		job_card = frappe.qb.DocType("Job Card")
		job_card_qty = (
			frappe.qb.from_(job_card)
			.select(Sum(job_card.for_quantity - IfNull(job_card.pending_qty, 0)))
			.where(
				(job_card.work_order == self.work_order)
				& (job_card.operation_id == self.operation_id)
				& (job_card.docstatus != 2)
				& (IfNull(job_card.is_corrective_job_card, 0) == 0)
			)
			.run()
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

	@property
	def overproduction_percentage(self):
		return flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)

	def get_qty_with_overproduction(self, qty):
		return flt(qty) + flt(qty) * self.overproduction_percentage / 100

	def is_within_overproduction(self, accounted_qty, for_quantity, pending_qty, process_loss_qty):
		if self.track_semi_finished_goods or flt(pending_qty) or flt(process_loss_qty):
			return False

		precision = self.precision("total_completed_qty")
		accounted_qty = flt(accounted_qty, precision)
		return (
			flt(for_quantity, precision)
			< accounted_qty
			<= flt(self.get_qty_with_overproduction(for_quantity), precision)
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

	def get_work_order_qty_details(self):
		work_order = (
			frappe.db.get_value(
				"Work Order",
				self.work_order,
				["qty", "track_semi_finished_goods", "production_item"],
				as_dict=True,
			)
			or frappe._dict()
		)
		output_qty = self.operation_id and frappe.db.get_value(
			"Work Order Operation", self.operation_id, "output_qty"
		)
		work_order.operation_qty = get_operation_qty(work_order, {"output_qty": output_qty})
		return work_order

	def convert_to_current_operation_qty(self, rows, fields):
		work_order = self.get_work_order_qty_details()
		precision = self.precision("total_completed_qty")
		for row in rows:
			operation_qty = get_operation_qty(work_order, row)
			if not operation_qty or operation_qty == work_order.operation_qty:
				continue

			for field in fields:
				row[field] = flt(flt(row.get(field)) * work_order.operation_qty / operation_qty, precision)

	def set_secondary_items(self):
		if not self.semi_fg_bom and not self.bom_no:
			return

		qty = flt(self.for_quantity)
		if not self.semi_fg_bom and self.work_order:
			work_order = self.get_work_order_qty_details()
			if work_order.track_semi_finished_goods and self.finished_good != work_order.production_item:
				return

			if work_order.operation_qty:
				qty = qty * flt(work_order.qty) / work_order.operation_qty

		items_dict = get_bom_items_as_dict(
			self.semi_fg_bom or self.bom_no,
			self.company,
			qty=qty,
			fetch_exploded=0,
			fetch_secondary_items=1,
		)
		for values in items_dict.values():
			values = frappe._dict(values)
			secondary_item = {
				"item_code": values.item_code,
				# net of the BOM's rounded loss qty, as manufacture and disassembly from the BOM count it
				"stock_qty": flt(
					values.qty - flt(values.process_loss_qty),
					frappe.get_precision("Job Card Secondary Item", "stock_qty"),
				),
				"item_name": values.item_name,
				"stock_uom": values.stock_uom,
				"secondary_item_type": values.secondary_item_type,
				"bom_secondary_item": values.name,
			}

			self.append("secondary_items", secondary_item)

	def link_secondary_items_to_bom(self):
		"""Link a secondary item added or changed by hand to the BOM row of its item and type, so it keeps that row's valuation."""
		bom_no = self.semi_fg_bom or self.bom_no
		if not bom_no:
			return

		unlinked_rows = self.get_secondary_items_without_bom_row()
		if not unlinked_rows:
			return

		bom_rows = {
			(row.item_code, row.secondary_item_type): row.name
			for row in frappe.get_all(
				"BOM Secondary Item",
				filters={"parent": bom_no, "parenttype": "BOM"},
				fields=["name", "item_code", "secondary_item_type"],
			)
		}
		for row in unlinked_rows:
			row.bom_secondary_item = bom_rows.get((row.item_code, row.secondary_item_type))

	def get_secondary_items_without_bom_row(self):
		"""Rows with no BOM row, or whose item or type no longer matches the BOM row they link."""
		links = [row.bom_secondary_item for row in self.secondary_items if row.bom_secondary_item]
		if not links:
			return self.secondary_items

		linked_rows = {
			row.name: (row.item_code, row.secondary_item_type)
			for row in frappe.get_all(
				"BOM Secondary Item",
				filters={"name": ("in", links)},
				fields=["name", "item_code", "secondary_item_type"],
			)
		}
		return [
			row
			for row in self.secondary_items
			if linked_rows.get(row.bom_secondary_item) != (row.item_code, row.secondary_item_type)
		]

	def validate_time_logs(self, save=False):
		self.total_time_in_mins = 0.0
		self.total_completed_qty = 0.0

		if not self.get("time_logs"):
			return

		for d in self.get("time_logs"):
			self.validate_time_log_row(d)

		self.total_time_in_mins = flt(
			get_workstation_minutes(self.time_logs), self.precision("total_time_in_mins")
		)
		self.total_completed_qty = flt(self.total_completed_qty, self.precision("total_completed_qty"))

		if save and self.docstatus == 1:
			self.save_time_log_totals()

	def validate_time_log_row(self, d):
		if d.to_time and get_datetime(d.from_time) > get_datetime(d.to_time):
			frappe.throw(_("Row {0}: From time must be less than to time").format(d.idx))

		self.validate_overlap_in_time_log(d)

		if d.from_time and d.to_time:
			d.time_in_mins = time_diff_in_hours(d.to_time, d.from_time) * 60

		if d.completed_qty and not self.sub_operations:
			self.total_completed_qty += d.completed_qty

	def validate_overlap_in_time_log(self, d):
		self.validate_employee_time_overlap(d)
		if not d.from_time:
			return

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

	def save_time_log_totals(self):
		self.db_set(
			{
				"total_time_in_mins": self.total_time_in_mins,
				"total_completed_qty": self.total_completed_qty,
			}
		)

	def set_total_completed_qty_from_sub_operations(self):
		sub_op_total_qty = []
		for row in self.sub_operations:
			sub_op_total_qty.append(flt(row.completed_qty))

		if sub_op_total_qty:
			self.total_completed_qty = min(sub_op_total_qty)

	def get_overlap_for(self, args, open_job_cards=None, include_running=False):
		time_logs = self.get_overlapping_time_logs(args, open_job_cards, include_running)
		if not time_logs:
			return {}

		time_logs = sorted(time_logs, key=lambda x: x.get("to_time"))

		if not self.has_overlap(self.get_production_capacity(), time_logs):
			return {}

		if not self.workstation and self.workstation_type:
			if workstation := self.get_free_workstation(time_logs):
				self.workstation = workstation
				return {}

		return time_logs[0]

	def get_overlapping_time_logs(self, args, open_job_cards=None, include_running=False):
		time_logs = []
		time_logs.extend(self.get_time_logs(args, "Job Card Time Log", include_running=include_running))
		time_logs.extend(self.get_time_logs(args, "Job Card Scheduled Time", open_job_cards=open_job_cards))
		return time_logs

	def get_production_capacity(self, workstation=None):
		workstation = workstation or self.workstation
		if workstation:
			return frappe.get_cached_value("Workstation", workstation, "production_capacity") or 1
		return 1

	def has_overlap(self, production_capacity, time_logs):
		if production_capacity == 1 and len(time_logs) >= 1:
			return True
		if not len(time_logs):
			return False

		alloted_capacity = self.get_alloted_capacity(merge_time_logs_per_job_card(time_logs))
		# if number of keys is greater or equal to production capacity, full capacity is utilized -> overlap
		return len(alloted_capacity) >= production_capacity

	def get_alloted_capacity(self, time_logs):
		# sorting overlapping job cards as per from_time
		time_logs = sorted(time_logs, key=lambda x: x.get("from_time"))
		# alloted_capacity has key number starting from 1. Key number increments by 1 if a non sequential job card found.
		# Each key stores the last to_time of its sequential job cards.
		alloted_capacity = {1: time_logs[0]["to_time"]}
		for i in range(1, len(time_logs)):
			sequential_job_card_found = False
			for key in alloted_capacity.keys():
				# if current job card from_time is >= last to_time in that key, these job cards are sequential
				if alloted_capacity[key] <= time_logs[i]["from_time"]:
					alloted_capacity[key] = time_logs[i]["to_time"]
					sequential_job_card_found = True
					break
			# if no sequential job card found above, it is overlapping -> open a new capacity slot
			if not sequential_job_card_found:
				key = key + 1
				alloted_capacity[key] = time_logs[i]["to_time"]
		return alloted_capacity

	def get_time_logs(self, args, doctype, open_job_cards=None, include_running=False):
		if args.get("remaining_time_in_mins") and get_datetime(args.from_time) >= get_datetime(args.to_time):
			args.to_time = add_to_date(args.from_time, minutes=args.get("remaining_time_in_mins"))

		if args.get("employee") and not open_job_cards and doctype == "Job Card Scheduled Time":
			return []

		jc = frappe.qb.DocType("Job Card")
		jctl = frappe.qb.DocType(doctype)

		query = self.get_base_overlap_query(jc, jctl, args, include_running)
		query = self.apply_workstation_filters(query, jc)
		query = self.apply_employee_filters(query, jc, jctl, args, doctype, open_job_cards)
		query = self.apply_docstatus_filters(query, jc, doctype)

		time_logs = query.run(as_dict=True)
		for log in time_logs:
			# only a running time log comes back without a To Time
			log.to_time = log.to_time or RUNNING_TIME_LOG_END
		return time_logs

	def get_base_overlap_query(self, jc, jctl, args, include_running=False):
		to_time = args.to_time or (RUNNING_TIME_LOG_END if include_running else args.from_time)
		ends_after_start = jctl.to_time > args.from_time
		if include_running:
			ends_after_start |= jctl.to_time.isnull() & (jc.docstatus == 0)

		return (
			frappe.qb.from_(jctl)
			.inner_join(jc)
			.on(jctl.parent == jc.name)
			.select(
				jc.name.as_("name"),
				jctl.name.as_("row_name"),
				jctl.from_time,
				jctl.to_time,
				jc.workstation,
				jc.workstation_type,
			)
			.where(
				(jctl.from_time < to_time)
				& ends_after_start
				& (jctl.name != f"{args.name or 'No Name'}")
				& (jc.name != f"{args.parent or 'No Name'}")
				& (jc.docstatus < 2)
			)
			.orderby(jctl.to_time)
		)

	def apply_workstation_filters(self, query, jc):
		if self.workstation:
			return query.where(jc.workstation == self.workstation)

		if self.workstation_type:
			if workstations := get_workstations(self.workstation_type):
				return query.where(jc.workstation.isin(workstations))
			return query.where(jc.workstation_type == self.workstation_type)

		return query

	def apply_employee_filters(self, query, jc, jctl, args, doctype, open_job_cards):
		if args.get("employee") and doctype == "Job Card Scheduled Time":
			query = query.where(jc.name.isin(open_job_cards))

		return query

	def apply_docstatus_filters(self, query, jc, doctype):
		if doctype == "Job Card Time Log":
			query = query.where(jc.docstatus < 2)
		else:
			query = query.where((jc.docstatus == 0) & (jc.total_time_in_mins == 0))

		return query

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
			if not time_logs or not self.has_overlap(self.get_production_capacity(workstation), time_logs):
				return workstation

	def get_alternative_workstations(self) -> list[str]:
		workstation_type = self.workstation_type or frappe.get_cached_value(
			"Workstation", self.workstation, "workstation_type"
		)
		workstations = get_workstations(workstation_type) if workstation_type else []
		return workstations if self.workstation in workstations else [self.workstation, *workstations]

	def get_workstations_free_at(self, from_time, workstations) -> set[str]:
		"""Workstations whose time logs and reserved slots leave room to start this card at from_time."""
		args = frappe._dict(from_time=from_time, parent=self.name)
		time_logs = []
		for doctype in ("Job Card Time Log", "Job Card Scheduled Time"):
			jc, log = frappe.qb.DocType("Job Card"), frappe.qb.DocType(doctype)
			query = self.get_base_overlap_query(jc, log, args, include_running=True)
			query = self.apply_docstatus_filters(query.where(jc.workstation.isin(workstations)), jc, doctype)
			time_logs.extend(query.run(as_dict=True))

		for time_log in time_logs:
			time_log.to_time = time_log.to_time or RUNNING_TIME_LOG_END

		return {
			workstation
			for workstation in workstations
			if not self.has_overlap(
				self.get_production_capacity(workstation),
				[row for row in time_logs if row.workstation == workstation],
			)
		}

	def schedule_time_logs(self, row):
		row.remaining_time_in_mins = flt(self.time_required)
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
				frappe.throw(
					_("Workstation Type {0} has no enabled Workstation").format(bold(self.workstation_type))
				)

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
		last_row = []
		employees = args.employees
		if isinstance(employees, str):
			employees = json.loads(employees)

		if self.time_logs and len(self.time_logs) > 0:
			last_row = self.time_logs[-1]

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
					self.append("time_logs", new_args)
			else:
				self.append("time_logs", new_args)

	def update_sub_operation_status(self):
		if not self.sub_operations:
			return

		operation_wise_completed_time = {}
		for time_log in self.time_logs:
			if time_log.operation not in operation_wise_completed_time:
				operation_wise_completed_time.setdefault(
					time_log.operation,
					frappe._dict(
						{
							"status": "Pending",
							"completed_qty": 0.0,
							"process_loss_qty": 0.0,
							"completed_time": 0.0,
							"employee": [],
						}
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
				op_row.process_loss_qty += flt(time_log.process_loss_qty)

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

				row.process_loss_qty = flt(
					operation_deatils.process_loss_qty, row.precision("process_loss_qty")
				)
			else:
				row.status = "Pending"
				row.completed_time = 0.0
				row.completed_qty = 0.0
				row.process_loss_qty = 0.0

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
		if not doc.track_semi_finished_goods and (
			doc.transfer_material_against == "Work Order" or doc.skip_transfer
		):
			return

		operation = next((row for row in doc.operations if row.name == self.operation_id), {})
		operation_qty = get_operation_qty(doc, operation)
		other_job_cards_qty = self.get_other_job_cards_qty()
		unmatched_rows = list(self.items)
		for d in doc.required_items:
			self.set_required_item(doc, d, operation_qty, other_job_cards_qty, unmatched_rows)

		for row in unmatched_rows:
			if not (flt(row.transferred_qty) or flt(row.consumed_qty)):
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

	def set_required_item(self, doc, d, operation_qty, other_job_cards_qty, unmatched_rows):
		if not doc.track_semi_finished_goods and not d.operation and not d.operation_row_id:
			frappe.throw(
				_("Row {0} : Operation is required against the raw material item {1}").format(
					d.idx, d.item_code
				)
			)

		if not (self.is_corrective_job_card or self.is_own_material(d)):
			return

		required_qty = self.get_required_qty(d, operation_qty, other_job_cards_qty)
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
				"source_warehouse": self.source_warehouse or d.source_warehouse,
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
		self.validate_inspection()
		self.validate_transfer_qty()
		self.validate_job_card()
		self.validate_later_operations()
		self.update_work_order()
		self.set_transferred_qty()
		if self.is_cost_carried_forward and not self.items:
			self.set_manufactured_qty()

	def on_cancel(self):
		self.ignore_linked_doctypes = ("Quality Inspection",)
		self.validate_later_operations()
		self.update_work_order()
		self.set_transferred_qty()
		if self.is_cost_carried_forward and not self.items:
			self.update_semi_finished_good_details()

	def validate_inspection(self):
		action_submit, action_reject = frappe.get_single_value(
			"Stock Settings",
			["action_if_quality_inspection_is_not_submitted", "action_if_quality_inspection_is_rejected"],
		)

		bom_inspection_required = frappe.get_value("BOM", self.bom_no, "inspection_required")
		operation_inspection_required = frappe.get_value(
			"Work Order Operation", self.operation_id, "quality_inspection_required"
		)
		if bom_inspection_required and operation_inspection_required:
			if not self.quality_inspection:
				frappe.throw(
					_(
						"Quality Inspection is required for the item {0} before completing the job card {1}"
					).format(get_link_to_form("Item", self.produced_item), bold(self.name))
				)

			from erpnext.stock.doctype.quality_inspection.quality_inspection import validate_qi_reference

			validate_qi_reference(self, self, item_code=self.produced_item)

			qa_status, docstatus = frappe.get_value(
				"Quality Inspection", self.quality_inspection, ["status", "docstatus"]
			)
			if docstatus != 1:
				if action_submit == "Stop":
					frappe.throw(
						_("Quality Inspection {0} is not submitted for the item: {1}").format(
							get_link_to_form("Quality Inspection", self.quality_inspection),
							get_link_to_form("Item", self.produced_item),
						),
						title=_("Inspection Submission"),
						exc=QualityInspectionNotSubmittedError,
					)
				else:
					frappe.msgprint(
						_("Quality Inspection {0} is not submitted for the item: {1}").format(
							get_link_to_form("Quality Inspection", self.quality_inspection),
							get_link_to_form("Item", self.produced_item),
						),
						alert=True,
						indicator="orange",
					)
			elif qa_status == "Rejected":
				if action_reject == "Stop":
					frappe.throw(
						_("Quality Inspection {0} is rejected for the item: {1}").format(
							get_link_to_form("Quality Inspection", self.quality_inspection),
							get_link_to_form("Item", self.produced_item),
						),
						title=_("Inspection Rejected"),
						exc=QualityInspectionRejectedError,
					)
				else:
					frappe.msgprint(
						_("Quality Inspection {0} is rejected for the item: {1}").format(
							get_link_to_form("Quality Inspection", self.quality_inspection),
							get_link_to_form("Item", self.produced_item),
						),
						alert=True,
						indicator="orange",
					)

	def validate_transfer_qty(self):
		if self.track_semi_finished_goods and self.skip_material_transfer:
			return

		if (
			not self.finished_good
			and not self.is_cost_carried_forward
			and not self.is_corrective_job_card
			and self.items
			and (self.transferred_qty < self.for_quantity or self.has_short_transferred_material())
		):
			self.throw_materials_not_moved()

	def validate_job_card(self):
		if self.work_order and frappe.get_cached_value("Work Order", self.work_order, "status") == "Stopped":
			frappe.throw(
				_("Transaction not allowed against stopped Work Order {0}").format(
					get_link_to_form("Work Order", self.work_order)
				)
			)

		self.validate_not_on_hold()
		self.validate_time_logs_present()

	def validate_not_on_hold(self):
		if self.is_paused:
			frappe.throw(
				_(
					"Cannot submit Job Card {0} while it is On Hold. Please resume and complete the job before submission."
				).format(get_link_to_form("Job Card", self.name)),
				title=_("Job Card On Hold"),
			)

	def validate_time_logs_present(self):
		if self.track_semi_finished_goods and self.is_subcontracted:
			return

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
		accounted_qty = flt(
			flt(self.total_completed_qty, precision)
			+ flt(self.process_loss_qty, precision)
			+ flt(self.pending_qty, precision)
		)

		if not self.for_quantity or flt(accounted_qty, precision) == flt(self.for_quantity, precision):
			return

		if self.is_within_overproduction(
			accounted_qty, self.for_quantity, self.pending_qty, self.process_loss_qty
		):
			return

		message = _(
			"Total Completed Qty ({0}), Process Loss Qty ({1}) and Pending Qty ({2}) must add up to the Qty to Manufacture ({3})."
		).format(
			bold(self.get_qty_with_uom(self.total_completed_qty)),
			bold(self.get_qty_with_uom(self.process_loss_qty)),
			bold(self.get_qty_with_uom(self.pending_qty)),
			bold(self.get_qty_with_uom(self.for_quantity)),
		)
		frappe.throw(message + self.get_overproduction_hint(self.for_quantity))

	def get_overproduction_hint(self, for_quantity, processed_qty=0.0):
		if self.track_semi_finished_goods or not self.overproduction_percentage:
			return ""

		allowed_qty = self.get_qty_with_overproduction(flt(processed_qty) + flt(for_quantity)) - flt(
			processed_qty
		)
		return " " + _(
			"With no Pending Qty and no Process Loss Qty, the Completed Qty can be up to {0} as per the Overproduction Percentage For Work Order ({1}) in Manufacturing Settings."
		).format(
			bold(self.get_qty_with_uom(allowed_qty)),
			frappe.format(self.overproduction_percentage, {"fieldtype": "Percent"}),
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

			if self.set_time_for_child_table(child_table, start_field, end_field, time_required):
				return

	def set_time_for_child_table(self, child_table, start_field, end_field, time_required):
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
				return True

			self.set(end_field, max(time_list))

		if child_table == "time_logs":
			time_in_mins = flt(get_workstation_minutes(self.time_logs), self.precision("total_time_in_mins"))

		self.set(time_required, time_in_mins)
		return False

	def set_process_loss(self):
		# qty of a pending sub operation is not lost yet, so keep the loss booked so far
		if any(row.status != "Complete" for row in self.sub_operations):
			return

		precision = self.precision("total_completed_qty")
		should_set_process_loss = self.total_completed_qty or self.process_loss_qty

		self.process_loss_qty = 0.0
		if should_set_process_loss and self.for_quantity > self.total_completed_qty:
			self.process_loss_qty = max(
				flt(self.for_quantity, precision)
				- flt(self.total_completed_qty, precision)
				- flt(self.pending_qty, precision),
				0.0,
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

		for_quantity, time_in_mins, process_loss_qty, pending_qty = 0, 0, 0, 0

		data = self.get_current_operation_data()
		if data and len(data) > 0:
			for_quantity = flt(data[0].completed_qty)
			time_in_mins = flt(data[0].time_in_mins)
			process_loss_qty = flt(data[0].process_loss_qty)
			pending_qty = flt(data[0].pending_qty)

		if self.track_semi_finished_goods:
			for_quantity = get_semi_fg_completed_qty(self.get_submitted_operation_job_cards())

		wo = frappe.get_doc("Work Order", self.work_order)

		if self.is_corrective_job_card:
			self.update_corrective_in_work_order(wo)

		elif self.operation_id:
			self.validate_produced_quantity(for_quantity, process_loss_qty, wo)
			self.update_work_order_data(for_quantity, process_loss_qty, pending_qty, time_in_mins, wo)

	def update_semi_finished_good_details(self):
		if not self.operation_id:
			return

		work_order = frappe.get_doc("Work Order", self.work_order)
		if work_order.production_plan:
			ProductionPlanWorkOrderQuantities(work_order.production_plan).lock_plan_row(work_order)

		job_cards = self.get_submitted_operation_job_cards()
		completed_qty = get_semi_fg_completed_qty(job_cards)

		operation = next(row for row in work_order.operations if row.name == self.operation_id)
		operation.completed_qty = completed_qty
		work_order.update_operation_status()
		frappe.db.set_value(
			"Work Order Operation",
			self.operation_id,
			{"completed_qty": completed_qty, "status": operation.status},
		)
		if self.finished_good and work_order.production_item == self.finished_good:
			work_order.db_set("produced_qty", sum(flt(row.manufactured_qty) for row in job_cards))
			if work_order.production_plan:
				ProductionPlanWorkOrderQuantities(work_order.production_plan).validate_work_order(
					work_order, process_loss_qty=work_order.process_loss_qty
				)
			work_order.update_work_order_qty_in_sales_orders()
			work_order.db_set("status", work_order.get_status())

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

		operation = next((row for row in wo.operations if row.name == self.operation_id), {})
		# pending qty is handed to another card, so it is not done by the remaining cards
		operation_total = (for_quantity + process_loss_qty) * flt(wo.qty)
		operation_total = flt(
			operation_total / get_operation_qty(wo, operation), wo.precision("produced_qty")
		)
		if wo.produced_qty > operation_total:
			first_part_msg = _(
				"The {0} {1} is used to calculate the valuation cost for the finished good {2}."
			).format(frappe.bold(_("Job Card")), frappe.bold(self.name), frappe.bold(self.production_item))

			second_part_msg = _(
				"Kindly cancel the Manufacturing Entries first against the work order {0}."
			).format(frappe.bold(get_link_to_form("Work Order", self.work_order)))

			frappe.throw(first_part_msg + " " + second_part_msg, JobCardCancelError, title=_("Error"))

	def update_work_order_data(self, for_quantity, process_loss_qty, pending_qty, time_in_mins, wo):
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
				data.pending_qty = pending_qty
				data.actual_operation_time = time_in_mins
				data.actual_start_time = time_data[0].start_time if time_data else None
				data.actual_end_time = time_data[0].end_time if time_data else None

		wo.flags.ignore_validate_update_after_submit = True
		wo.update_operation_status(self.operation_id)
		wo.calculate_operating_cost()
		wo.set_actual_dates()

		if wo.track_semi_finished_goods:
			wo.set_process_loss_qty()
			wo.update_work_order_qty_in_sales_orders()

		wo.status = wo.get_status()
		wo.save()

	def get_submitted_operation_job_cards(self):
		return frappe.get_all(
			"Job Card",
			filters={
				"work_order": self.work_order,
				"operation_id": self.operation_id,
				"docstatus": 1,
				"is_corrective_job_card": 0,
			},
			fields=["manufactured_qty", "total_completed_qty"],
		)

	def get_current_operation_data(self):
		return frappe.get_all(
			"Job Card",
			fields=[
				{"SUM": "total_time_in_mins", "as": "time_in_mins"},
				{"SUM": "total_completed_qty", "as": "completed_qty"},
				{"SUM": "process_loss_qty", "as": "process_loss_qty"},
				{"SUM": "pending_qty", "as": "pending_qty"},
			],
			filters={
				"docstatus": 1,
				"work_order": self.work_order,
				"operation_id": self.operation_id,
				"is_corrective_job_card": 0,
			},
		)

	def set_consumed_qty_in_job_card_item(self, ste_doc):
		jc_item_names = [row.job_card_item for row in ste_doc.get("items") if row.get("job_card_item")]

		if not jc_item_names:
			return

		se = frappe.qb.DocType("Stock Entry")
		sed = frappe.qb.DocType("Stock Entry Detail")

		query = (
			frappe.qb.from_(sed)
			.join(se)
			.on(sed.parent == se.name)
			.select(sed.job_card_item, Sum(sed.transfer_qty))
			.where(
				(sed.job_card_item.isin(jc_item_names))
				& (se.docstatus == 1)
				& (se.purpose.isin(["Manufacture", "Material Consumption for Manufacture"]))
			)
			.groupby(sed.job_card_item)
		)

		itemwise_consumed_qty = frappe._dict(query.run(as_list=True))

		for row in ste_doc.items:
			if not row.get("job_card_item"):
				continue

			consumed_qty = flt(itemwise_consumed_qty.get(row.job_card_item, 0.0))

			frappe.db.set_value("Job Card Item", row.job_card_item, "consumed_qty", consumed_qty)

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
						row.idx,
						frappe.bold(self.get_qty_with_uom(required_qty, row.item_code)),
						frappe.bold(row.item_code),
						ste_doc.job_card,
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
		from frappe.query_builder.functions import Sum

		stock_entry = frappe.qb.DocType("Stock Entry")

		query = (
			frappe.qb.from_(stock_entry)
			.select(
				Sum(
					Case()
					.when(stock_entry.is_return == 1, -stock_entry.fg_completed_qty)
					.else_(stock_entry.fg_completed_qty)
				)
			)
			.where(
				(stock_entry.job_card == self.name)
				& (stock_entry.docstatus == 1)
				& (stock_entry.purpose == "Material Transfer for Manufacture")
			)
			.groupby(stock_entry.job_card)
		)

		query = query.run()
		qty = 0

		if query and query[0][0]:
			qty = flt(query[0][0])

		if flt(qty, 6) < 0:
			self.throw_components_already_returned()

		self.db_set("transferred_qty", qty)
		self.set_status(update_status)

		if self.work_order and not frappe.get_cached_value(
			"Work Order", self.work_order, "track_semi_finished_goods"
		):
			self.set_transferred_qty_in_work_order()

	def has_short_transferred_material(self):
		"""A material moved below both the card's share and its rows' editable Required Qty."""
		precision = self.precision("transferred_qty", "items")
		short_rows = {}
		for row in self.items:
			is_short = flt(row.transferred_qty, precision) < flt(row.required_qty, precision)
			short_rows[row.item_code] = short_rows.get(row.item_code) or is_short

		return any(short_rows.get(item_code, True) for item_code in self.get_items_short_of_share())

	def get_items_short_of_share(self):
		"""Materials of the card's operation moved below the card's share of the Work Order."""
		if not (self.work_order and flt(self.for_quantity)):
			return set()

		wo_qty = self.get_work_order_qty_details().operation_qty
		if not wo_qty:
			return set()

		wo_items = frappe.get_all(
			"Work Order Item",
			filters={"parent": self.work_order, "parenttype": "Work Order"},
			fields=["item_code", "required_qty", "operation", "operation_row_id"],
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
		short_items = set()
		for row in wo_items:
			if not self.is_own_material(row):
				continue
			expected = self.get_required_qty(row, wo_qty, other_job_cards_qty)
			if flt(transferred.get(row.item_code), precision) < flt(expected, precision):
				short_items.add(row.item_code)
		return short_items

	def is_own_material(self, row):
		if row.operation_row_id and self.operation_row_id:
			return cint(row.operation_row_id) == cint(self.operation_row_id)
		return row.operation == self.operation

	def get_requested_qty_by_item(self):
		"""Stock qty per job card item in submitted, unstopped Material Requests."""
		mr = frappe.qb.DocType("Material Request")
		mr_item = frappe.qb.DocType("Material Request Item")
		return frappe._dict(
			(
				frappe.qb.from_(mr_item)
				.inner_join(mr)
				.on(mr_item.parent == mr.name)
				.select(mr_item.job_card_item, Sum(mr_item.stock_qty))
				.where((mr.job_card == self.name) & (mr.docstatus == 1) & (mr.status != "Stopped"))
				.groupby(mr_item.job_card_item)
			).run()
		)

	def validate_incoming_material_demand(self, material_request):
		"""Reject requests beyond an item's required qty; callers must hold the
		job card row lock (for_update=True)."""
		if frappe.db.get_single_value("Manufacturing Settings", "job_card_excess_transfer"):
			return

		incoming = {}
		for row in material_request.items:
			incoming[row.job_card_item] = incoming.get(row.job_card_item, 0.0) + flt(row.stock_qty)

		requested = self.get_requested_qty_by_item()
		for item in self.items:
			if item.name not in incoming:
				continue

			pending = flt(item.required_qty) - flt(requested.get(item.name))
			if flt(incoming[item.name] - pending, item.precision("required_qty")) > 0:
				frappe.throw(
					_("Only {0} {1} of {2} is pending to request in Job Card {3}.").format(
						max(pending, 0.0), item.stock_uom, item.item_code, self.name
					),
					title=_("Exceeds Pending Qty"),
				)

	def set_requested_qty(self):
		requested = self.get_requested_qty_by_item()
		items = [d for d in self.items if flt(d.required_qty) > 0]
		requested_fraction = (
			min(flt(requested.get(d.name)) / flt(d.required_qty) for d in items) if items else 0.0
		)
		self.db_set(
			"requested_qty", flt(requested_fraction * flt(self.for_quantity), self.precision("requested_qty"))
		)

	def set_transferred_qty_in_work_order(self):
		doc = frappe.get_doc("Work Order", self.work_order)

		qty = 0.0
		if doc.transfer_material_against == "Job Card" and not doc.skip_transfer:
			min_qty = []
			precision = self.precision("total_completed_qty")
			for d in doc.operations:
				completed_qty = (
					flt(d.completed_qty) + flt(d.process_loss_qty) + get_upstream_process_loss(doc, d)
				) * flt(doc.qty)
				completed_qty = flt(completed_qty / get_operation_qty(doc, d), precision)
				if completed_qty:
					min_qty.append(completed_qty)
				else:
					min_qty = []
					break

			if min_qty:
				qty = min(min_qty)

			doc.db_set("material_transferred_for_manufacturing", qty)

	def set_status(self, update_status=False):
		self.status = {0: "Open", 1: "Submitted", 2: "Cancelled"}[self.docstatus or 0]
		precision = self.precision("total_completed_qty")
		if (self.finished_good or self.is_cost_carried_forward) and self.docstatus == 1:
			if (
				flt(flt(self.manufactured_qty) + flt(self.process_loss_qty), precision)
				>= self.get_qty_to_produce()
			):
				self.status = "Completed"
			elif self.transferred_qty > 0 or self.skip_material_transfer:
				self.status = "Work In Progress"

		if self.docstatus == 0 and self.time_logs:
			self.status = "Work In Progress"

		if not self.track_semi_finished_goods and self.docstatus < 2:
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

			completed_qty = flt(flt(self.total_completed_qty) + flt(self.process_loss_qty), precision)
			if self.docstatus == 1 and (self.get_qty_to_produce() <= completed_qty or not self.items):
				self.status = "Completed"

		if self.is_paused:
			self.status = "On Hold"

		if update_status:
			self.db_set("status", self.status)

		if self.workstation:
			self.update_workstation_status()

	def get_qty_to_produce(self):
		"""Qty this job card is expected to produce, the pending qty is left to another job card."""
		return flt(flt(self.for_quantity) - flt(self.pending_qty), self.precision("total_completed_qty"))

	def get_qty_with_uom(self, qty, item_code=None):
		"""A quantity in a message reads as a count of nothing without the unit it is measured in."""
		uom = self.stock_uom
		if item_code:
			uom = frappe.get_cached_value("Item", item_code, "stock_uom")

		return f"{flt(qty, self.precision('total_completed_qty'))} {uom or ''}".strip()

	def set_wip_warehouse(self):
		if not self.wip_warehouse:
			self.wip_warehouse = frappe.get_cached_value("Company", self.company, "default_wip_warehouse")

	def set_stock_uom(self):
		if self.produced_item:
			self.stock_uom = frappe.get_cached_value("Item", self.produced_item, "stock_uom")

	def set_operation_id(self):
		if not (self.work_order and self.operation):
			return

		if self.operation_id and self.docstatus != 0:
			return

		operation_rows = frappe.get_all(
			"Work Order Operation",
			filters={"parent": self.work_order, "operation": self.operation},
			pluck="name",
		)

		if self.operation_id:
			if operation_rows and self.operation_id not in operation_rows:
				frappe.throw(
					_("Operation {0} does not belong to the work order {1}").format(
						bold(self.operation), get_link_to_form("Work Order", self.work_order)
					)
				)
		elif len(operation_rows) == 1:
			self.operation_id = operation_rows[0]
		elif operation_rows and self.docstatus == 0:
			frappe.throw(
				_(
					"Operation {0} is added multiple times in the work order {1}. Please select the operation row."
				).format(bold(self.operation), get_link_to_form("Work Order", self.work_order))
			)

	def set_operation_row_id(self):
		"""Materials are matched by operation row, so keep it in step with the operation_id."""
		if self.operation_id:
			self.operation_row_id = frappe.db.get_value("Work Order Operation", self.operation_id, "idx")

	@frappe.whitelist()
	def pause_job(self, **kwargs):
		frappe.has_permission("Job Card", "write", doc=self, throw=True)

		self.validate_docstatus()
		if self.is_paused:
			frappe.throw(
				_("Job Card {0} is already paused.").format(bold(self.name)), title=_("Already Paused")
			)

		if isinstance(kwargs, dict):
			kwargs = frappe._dict(kwargs)

		self.db_set("is_paused", 1)
		self.add_time_logs(
			to_time=kwargs.end_time or now_datetime(), completed_qty=0.0, employees=self.employee
		)

	@frappe.whitelist()
	def resume_job(self, **kwargs):
		frappe.has_permission("Job Card", "write", doc=self, throw=True)

		self.validate_docstatus()
		if not self.is_paused:
			frappe.throw(_("Job Card {0} is not paused.").format(bold(self.name)), title=_("Not Paused"))

		if self.has_open_time_log:
			frappe.throw(
				_("Job Card {0} still has a running time log. Set its To Time, then resume.").format(
					bold(self.name)
				),
				title=_("Running Time Log"),
			)

		if isinstance(kwargs, dict):
			kwargs = frappe._dict(kwargs)

		self.db_set("is_paused", 0)
		self.add_time_logs(
			from_time=kwargs.start_time or now_datetime(),
			employees=self.employee,
			completed_qty=0.0,
		)

	def validate_sequence_id(self):
		if self.is_new():
			return

		if self.is_corrective_job_card:
			return

		if not (self.work_order and self.sequence_id):
			return

		current_operation_qty = 0.0
		data = self.get_current_operation_data()
		if data and len(data) > 0:
			current_operation_qty = flt(data[0].completed_qty)

		current_operation_qty += flt(self.total_completed_qty)

		previous_operations = self.get_previous_operations()

		message = "Job Card {}: As per the sequence of the operations in the work order {}".format(
			bold(self.name), bold(get_link_to_form("Work Order", self.work_order))
		)

		for row in previous_operations:
			if self.track_semi_finished_goods:
				self.validate_previous_operation_manufactured_qty(row, current_operation_qty)
				continue

			if not row.completed_qty:
				frappe.throw(
					_("{0}, complete the operation {1} before the operation {2}.").format(
						message, bold(row.operation), bold(self.operation)
					),
					OperationSequenceError,
				)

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
						bold(self.get_qty_with_uom(current_operation_qty)),
						bold(self.operation),
						bold(self.get_qty_with_uom(row.completed_qty, row.finished_good)),
						bold(row.operation),
					)
				)

	def get_manufactured_qty_per_operation(self, operation_ids):
		job_card = frappe.qb.DocType("Job Card")

		data = (
			frappe.qb.from_(job_card)
			.select(job_card.operation_id, Sum(job_card.manufactured_qty))
			.where(
				(job_card.work_order == self.work_order)
				& (job_card.docstatus == 1)
				& (IfNull(job_card.is_corrective_job_card, 0) == 0)
				& (job_card.operation_id.isin(operation_ids))
			)
			.groupby(job_card.operation_id)
		).run()

		return dict(data)

	def validate_later_operations(self):
		if self.is_corrective_job_card or not (self.work_order and self.sequence_id and self.operation_id):
			return

		if self.track_semi_finished_goods:
			operation_qty = get_semi_fg_completed_qty(self.get_submitted_operation_job_cards())
		else:
			data = self.get_current_operation_data()
			operation_qty = flt(data[0].completed_qty) if data else 0.0

		operation_qty = flt(operation_qty, self.precision("total_completed_qty"))
		later_operations = frappe.get_all(
			"Work Order Operation",
			filters={"parent": self.work_order, "sequence_id": (">", self.sequence_id)},
			fields=["operation", "completed_qty", "process_loss_qty", "output_qty"],
		)
		if self.track_semi_finished_goods:
			self.convert_to_current_operation_qty(later_operations, ["completed_qty"])

		for row in later_operations:
			used_qty = flt(
				flt(row.completed_qty) + (0 if self.track_semi_finished_goods else flt(row.process_loss_qty)),
				self.precision("total_completed_qty"),
			)
			if used_qty > operation_qty:
				frappe.throw(
					_(
						"Operation {0} has already completed or lost {1}, more than the {2} that operation {3} would have. Cancel the Job Cards of operation {0} first."
					).format(
						bold(row.operation),
						bold(self.get_qty_with_uom(used_qty)),
						bold(self.get_qty_with_uom(operation_qty)),
						bold(self.operation),
					),
					OperationSequenceError,
				)

	def get_previous_operations(self):
		previous_operations = frappe.get_all(
			"Work Order Operation",
			fields=[
				"name",
				"operation",
				"status",
				"completed_qty",
				"sequence_id",
				"finished_good",
				"output_qty",
			],
			filters={"docstatus": 1, "parent": self.work_order, "sequence_id": ("<", self.sequence_id)},
			order_by="sequence_id, idx",
		)

		if self.track_semi_finished_goods and previous_operations:
			totals = self.get_manufactured_qty_per_operation([row.name for row in previous_operations])
			for row in previous_operations:
				row.manufactured_qty = flt(totals.get(row.name))

			self.convert_to_current_operation_qty(previous_operations, ["completed_qty", "manufactured_qty"])

		return previous_operations

	def get_current_operation_completed_qty(self):
		current_operation_qty = 0.0
		data = self.get_current_operation_data()
		if data and len(data) > 0:
			current_operation_qty = flt(data[0].completed_qty)

		return flt(
			current_operation_qty + flt(self.total_completed_qty), self.precision("total_completed_qty")
		)

	def get_max_completable_qty(self):
		if self.is_corrective_job_card or not (self.work_order and self.sequence_id):
			return None

		previous_operations = self.get_previous_operations()
		if not previous_operations:
			return None

		qty_field = "manufactured_qty" if self.track_semi_finished_goods else "completed_qty"
		min_completed_qty = min(flt(row.get(qty_field)) for row in previous_operations)

		used_qty = (
			self.get_current_operation_completed_qty()
			if self.track_semi_finished_goods
			else self.get_operation_input_qty()
		)
		return flt(min_completed_qty - used_qty, self.precision("total_completed_qty"))

	def get_operation_input_qty(self):
		"""Qty of the previous operation used by submitted job cards of this operation and this card's completed qty."""
		submitted = self.get_current_operation_data()[0]
		return flt(submitted.completed_qty) + flt(submitted.process_loss_qty) + flt(self.total_completed_qty)

	def validate_input_from_previous_operations(self):
		"""Completed qty and process loss together can't exceed what the previous operation completed.
		Once the previous operation is done, its loss is taken off this card's loss and For Quantity."""
		if self.is_corrective_job_card or self.track_semi_finished_goods or not self.sequence_id:
			return

		previous_operations = self.get_previous_operations()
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
				bold(self.get_qty_with_uom(input_qty)),
				bold(previous.operation),
				bold(self.get_qty_with_uom(previous.completed_qty)),
				_(self.meta.get_label("for_quantity")),
				bold(flt(self.for_quantity - input_qty + flt(previous.completed_qty), precision)),
			),
			OperationSequenceError,
		)

	def validate_previous_operation_manufactured_qty(self, row, current_operation_qty):
		manufactured_qty = flt(row.manufactured_qty)

		if not manufactured_qty:
			frappe.throw(
				_(
					"Job Card {0}: As per the sequence of the operations in the work order {1}, submit the manufacturing entry for the operation {2} before the operation {3}."
				).format(
					bold(self.name),
					bold(get_link_to_form("Work Order", self.work_order)),
					bold(row.operation),
					bold(self.operation),
				),
				OperationSequenceError,
			)

		if manufactured_qty < current_operation_qty:
			frappe.throw(
				_(
					"The completed quantity {0} of an operation {1} cannot be greater than the manufactured quantity {2} of a previous operation {3}. Submit the manufacturing entry for the operation {3} first."
				).format(
					bold(self.get_qty_with_uom(current_operation_qty)),
					bold(self.operation),
					bold(self.get_qty_with_uom(manufactured_qty, row.finished_good)),
					bold(row.operation),
				),
				OperationSequenceError,
			)

	def validate_work_order(self):
		if self.is_work_order_closed():
			frappe.throw(_("You can't make any changes to Job Card since Work Order is closed."))

	def set_employees(self):
		self.employee = []
		# nosemgrep: frappe-semgrep-rules.rules.frappe-modifying-child-tables-while-iterating -- appends to employee, not time_logs
		for item in self.time_logs:
			if not any(d.employee == item.employee for d in self.employee):
				self.append("employee", {"employee": item.employee, "completed_qty": 0.0})

	def is_work_order_closed(self):
		if self.work_order:
			status = frappe.get_value("Work Order", self.work_order, "status")

			if status in CLOSED_WORK_ORDER_STATUSES:
				return True

		return False

	def update_status_in_workstation(self, status):
		if not self.workstation:
			return

		frappe.db.set_value("Workstation", self.workstation, "status", status)

	def add_time_logs(self, **kwargs):
		kwargs = frappe._dict(kwargs)
		if not kwargs.employees and kwargs.to_time:
			for row in self.time_logs:
				if not row.to_time and row.from_time:
					row.to_time = kwargs.to_time
					row.time_in_mins = time_diff_in_minutes(row.to_time, row.from_time)

					if kwargs.get("completed_qty") is not None:
						row.completed_qty = kwargs.completed_qty
						row.process_loss_qty = flt(kwargs.process_loss_qty, row.precision("process_loss_qty"))
					row.db_update()
		else:
			self.add_time_logs_for_employess(kwargs)

		self.validate_time_logs(save=True)
		self.save()

	def add_time_logs_for_employess(self, kwargs):
		if not kwargs.from_time and not kwargs.to_time and kwargs.get("completed_qty") is not None:
			self.update_latest_time_log_qty(kwargs)
			self.set_status(update_status=True)
			return

		row = None
		update_status = False
		kwargs.employees = kwargs.employees or [frappe._dict(employee=None)]
		# picked before any log is closed, so the cycle's qty goes on one log
		cycle_log = next((row for row in reversed(self.time_logs) if not row.to_time), None)

		for employee in kwargs.employees:
			kwargs.employee = employee.get("employee")
			if kwargs.from_time and not kwargs.to_time:
				if kwargs.get("qty") is not None:
					kwargs.completed_qty = kwargs.qty

				row = self.append("time_logs", kwargs)
				row.db_update()
				self.db_set("status", "Work In Progress")
			else:
				update_status = True
				for row in self.time_logs:
					if row.to_time or row.employee != kwargs.employee:
						continue

					row.to_time = kwargs.to_time
					row.time_in_mins = time_diff_in_minutes(row.to_time, row.from_time)
					if kwargs.get("sub_operation"):
						row.operation = kwargs.get("sub_operation")

					if row is cycle_log:
						row.completed_qty = kwargs.completed_qty
						row.process_loss_qty = flt(kwargs.process_loss_qty, row.precision("process_loss_qty"))

					row.db_update()

			self.set_status(update_status=update_status)

	def update_latest_time_log_qty(self, kwargs):
		if not self.time_logs:
			return

		self.time_logs[-1].completed_qty = kwargs.completed_qty
		self.time_logs[-1].db_update()

	def update_workstation_status(self):
		status = self.get_workstation_status()
		workstation = frappe.get_doc("Workstation", self.workstation)
		if workstation.status not in (status, "Problem"):
			workstation.db_set("status", status, notify=True)

	def get_workstation_status(self, include_self=True):
		job_cards = frappe.get_all(
			"Job Card",
			fields=["name", "status"],
			filters={"workstation": self.workstation, "docstatus": 0, "status": ("!=", "Completed")},
		)
		# Validation runs before the current card's status is written to the database.
		statuses = {row.status for row in job_cards if row.name != self.name}
		if include_self and self.docstatus == 0:
			statuses.add(self.status)

		status = "Off"
		if "Work In Progress" in statuses:
			status = "Production"
		elif "On Hold" in statuses:
			status = "Idle"
		return status

	def clear_breakdown(self):
		if not self.is_paused or not self.track_semi_finished_goods:
			return

		workstation = frappe.get_doc("Workstation", self.workstation)
		if workstation.status == "Problem":
			workstation.db_set("status", self.get_workstation_status(include_self=False), notify=True)

	@frappe.whitelist()
	def start_timer(self, **kwargs):
		frappe.has_permission("Job Card", "write", doc=self, throw=True)
		self.validate_docstatus()
		self.validate_transfer_qty()
		if self.is_paused:
			frappe.throw(
				_("Job Card {0} is paused. Resume it instead.").format(bold(self.name)), title=_("Paused")
			)

		if isinstance(kwargs, dict):
			kwargs = frappe._dict(kwargs)

		if isinstance(kwargs.employees, str):
			kwargs.employees = [{"employee": kwargs.employees}]

		self.validate_not_already_started(kwargs.employees)

		self.add_time_logs(from_time=kwargs.start_time or now_datetime(), employees=kwargs.employees)

	def validate_not_already_started(self, employees: list | None) -> None:
		"""Block a second open log for the same employee; other employees may still join."""
		started_employees = {log.employee for log in self.time_logs if log.from_time and not log.to_time}
		requested_employees = {row.get("employee") for row in employees or []}
		already_started = (
			started_employees & requested_employees if requested_employees else started_employees
		)

		if already_started:
			frappe.throw(
				_("Job Card {0} is already started for {1}.").format(
					bold(self.name),
					", ".join(bold(employee or _("an operator")) for employee in already_started),
				),
				title=_("Already Started"),
			)

	@frappe.whitelist()
	def complete_job_card(self, **kwargs):
		if isinstance(kwargs, dict):
			kwargs = frappe._dict(kwargs)

		frappe.has_permission("Job Card", "write", doc=self, throw=True)
		self.validate_docstatus()
		self.validate_transfer_qty()

		if isinstance(kwargs, dict):
			kwargs = frappe._dict(kwargs)

		self.validate_sub_operation_has_open_time_log(kwargs)
		self.set_for_quantity(kwargs)
		self.validate_complete_job_card_qty(kwargs)

	def set_for_quantity(self, kwargs):
		"""Qty to Manufacture of the completion dialog covers the current cycle only,
		so the qty completed and lost by the earlier cycles of this job card is kept."""
		if not flt(kwargs.for_quantity):
			return

		processed_qty = flt(self.total_completed_qty) + flt(self.process_loss_qty)
		if sub_operation := self.get_cycle_sub_operation(kwargs):
			processed_qty = self.get_sub_operation_processed_qty(sub_operation)
			# a sub operation behind another one only works on qty the card already took in
			if processed_qty < max(self.get_sub_operation_processed_qty(row) for row in self.sub_operations):
				return

		self.for_quantity = flt(processed_qty + flt(kwargs.for_quantity), self.precision("for_quantity"))

	def get_sub_operation_processed_qty(self, row):
		return flt(flt(row.completed_qty) + flt(row.process_loss_qty), self.precision("for_quantity"))

	def get_pending_qty_after_cycle(self, kwargs):
		"""With sub operations the cycle's pending qty covers that sub operation only,
		so the job card's pending qty is what its slowest sub operation has left."""
		sub_operation = self.get_cycle_sub_operation(kwargs)
		if not sub_operation:
			return flt(kwargs.pending_qty)

		completed_qty = min(
			flt(row.completed_qty) + (flt(kwargs.qty) if row is sub_operation else 0.0)
			for row in self.sub_operations
		)
		return max(
			flt(self.for_quantity - completed_qty - self.process_loss_qty, self.precision("pending_qty")), 0.0
		)

	def get_cycle_sub_operation(self, kwargs):
		if not kwargs.sub_operation:
			return

		return next((row for row in self.sub_operations if row.sub_operation == kwargs.sub_operation), None)

	def validate_docstatus(self):
		if self.docstatus == 2:
			frappe.throw(_("Cancelled Job Card cannot be processed."))

		if self.docstatus == 1:
			frappe.throw(_("Submitted Job Card cannot be processed."))

	def validate_complete_job_card_qty(self, kwargs):
		if flt(kwargs.qty) < 0:
			frappe.throw(_("Completed quantity cannot be negative."))

		if flt(kwargs.pending_qty) and flt(kwargs.pending_qty) < 0:
			frappe.throw(_("Pending quantity cannot be negative."))

		if flt(kwargs.process_loss_qty) and flt(kwargs.process_loss_qty) < 0:
			frappe.throw(_("Process loss quantity cannot be negative."))

		if flt(kwargs.pending_qty) and flt(kwargs.pending_qty) > self.for_quantity:
			frappe.throw(_("Pending quantity cannot be greater than the for quantity."))

		self.validate_completion_qty_split(kwargs)

		self.process_loss_qty = flt(self.process_loss_qty) + flt(kwargs.process_loss_qty)
		self.pending_qty = self.get_pending_qty_after_cycle(kwargs)

		# an end time closes an open time log; with none open, the qty goes on the latest one
		if kwargs.end_time and self.has_open_time_log:
			self.add_time_logs(
				to_time=kwargs.end_time,
				completed_qty=kwargs.qty,
				process_loss_qty=kwargs.process_loss_qty,
				employees=self.employee,
				sub_operation=kwargs.get("sub_operation"),
			)

			if self.docstatus == 1:
				self.update_work_order()
		else:
			self.add_time_logs(completed_qty=self.get_completion_qty(kwargs), employees=self.employee)
			self.save()

		if kwargs.auto_submit:
			self.submit()

			if not self.finished_good and not (self.is_cost_carried_forward and self.items):
				return

			self.make_stock_entry_for_semi_fg_item(kwargs.auto_submit)
			frappe.msgprint(
				_("Job Card {0} has been completed").format(get_link_to_form("Job Card", self.name))
			)

	def validate_completion_qty_split(self, kwargs):
		if not flt(kwargs.for_quantity):
			return

		precision = self.precision("total_completed_qty")
		accounted_qty = flt(
			flt(kwargs.qty, precision)
			+ flt(kwargs.pending_qty, precision)
			+ flt(kwargs.process_loss_qty, precision)
		)

		if flt(accounted_qty, precision) == flt(kwargs.for_quantity, precision):
			return

		processed_qty = self.get_processed_qty(kwargs)
		if self.is_within_overproduction(
			processed_qty + accounted_qty,
			processed_qty + flt(kwargs.for_quantity),
			kwargs.pending_qty,
			flt(self.process_loss_qty) + flt(kwargs.process_loss_qty),
		):
			return

		message = _(
			"Completed Quantity ({0}), Pending Quantity ({1}) and Process Loss Quantity ({2}) must add up to the Qty to Manufacture ({3})."
		).format(
			bold(self.get_qty_with_uom(kwargs.qty)),
			bold(self.get_qty_with_uom(kwargs.pending_qty)),
			bold(self.get_qty_with_uom(kwargs.process_loss_qty)),
			bold(self.get_qty_with_uom(kwargs.for_quantity)),
		)
		frappe.throw(message + self.get_overproduction_hint(kwargs.for_quantity, processed_qty))

	def get_processed_qty(self, kwargs):
		if sub_operation := self.get_cycle_sub_operation(kwargs):
			return self.get_sub_operation_processed_qty(sub_operation)

		return flt(self.total_completed_qty) + flt(self.process_loss_qty)

	def validate_sub_operation_has_open_time_log(self, kwargs):
		"""With no open time log, the qty would go on the latest log, which may belong to another sub operation."""
		if not (kwargs.end_time and self.sub_operations) or self.has_open_time_log:
			return

		frappe.throw(
			_(
				"Job Card {0} has no running time log. Start the job, or add a time log with a From Time, then complete it."
			).format(bold(self.name)),
			title=_("No Running Time Log"),
		)

	def get_completion_qty(self, kwargs):
		"""With an end time the cycle has no open time log of its own, so its qty adds to the latest one."""
		if not (kwargs.end_time and self.time_logs):
			return kwargs.qty

		latest_log = self.time_logs[-1]
		return flt(flt(latest_log.completed_qty) + flt(kwargs.qty), latest_log.precision("completed_qty"))

	@property
	def has_open_time_log(self):
		return any(row.from_time and not row.to_time for row in self.time_logs)

	def get_consumed_process_loss(self):
		table = frappe.qb.DocType("Stock Entry")
		query = (
			frappe.qb.from_(table)
			.select(Sum(table.process_loss_qty))
			.where(
				(table.purpose.isin(["Manufacture", "Material Consumption for Manufacture"]))
				& (table.job_card == self.name)
				& (table.docstatus == 1)
			)
		)
		return query.run()[0][0] or 0

	@property
	def qty_left_to_manufacture(self):
		return (
			flt(self.get_qty_to_produce())
			- flt(self.manufactured_qty)
			- flt(self.get_consumed_process_loss())
		)

	@property
	def unbooked_process_loss_qty(self):
		return max(flt(self.process_loss_qty) - flt(self.get_consumed_process_loss()), 0)

	@frappe.whitelist()
	def make_stock_entry_for_semi_fg_item(self, auto_submit: bool = False):
		frappe.has_permission("Job Card", "write", doc=self, throw=True)
		frappe.has_permission("Stock Entry", "create", throw=True)
		validate_job_card_submitted_for_manufacture(self)

		from erpnext.stock.doctype.stock_entry_type.stock_entry_type import ManufactureEntry

		ste = ManufactureEntry(
			{
				"for_quantity": self.qty_left_to_manufacture,
				"process_loss_qty": self.unbooked_process_loss_qty,
				"job_card": self.name,
				"skip_material_transfer": self.skip_material_transfer,
				"backflush_from_wip_warehouse": self.backflush_from_wip_warehouse,
				"keeps_pending_materials": self.flags.keeps_pending_materials,
				"work_order": self.work_order,
				"purpose": "Material Consumption for Manufacture"
				if self.is_cost_carried_forward
				else "Manufacture",
				"production_item": self.finished_good,
				"company": self.company,
				"wip_warehouse": self.wip_warehouse,
				"fg_warehouse": self.target_warehouse,
				"bom_no": self.semi_fg_bom,
				"project": frappe.db.get_value("Work Order", self.work_order, "project"),
			}
		)

		self.populate_manufacture_stock_entry(ste)

		if auto_submit:
			ste.stock_entry.submit()
		else:
			ste.stock_entry.save()

		frappe.msgprint(
			_("Stock Entry {0} has created").format(get_link_to_form("Stock Entry", ste.stock_entry.name))
		)

		return ste.stock_entry.as_dict()

	def populate_manufacture_stock_entry(self, ste):
		ste.make_stock_entry()
		ste.stock_entry.flags.ignore_mandatory = True
		if self.is_cost_carried_forward:
			return

		wo_doc = frappe.get_doc("Work Order", self.work_order)
		# the stored cost may predate the current costing
		wo_doc.calculate_operating_cost()
		add_additional_cost(ste.stock_entry, wo_doc, self)
		ste.stock_entry.pro_doc = frappe.get_doc("Work Order", self.work_order)
		ste.stock_entry.set_secondary_items_from_job_card()
		for row in ste.stock_entry.items:
			if (row.secondary_item_type or row.valuation_type) and not row.t_warehouse:
				row.t_warehouse = self.target_warehouse


def get_actual_qty_map(rows):
	if not rows:
		return {}

	bin_table = frappe.qb.DocType("Bin")
	stock = (
		frappe.qb.from_(bin_table)
		.select(bin_table.item_code, bin_table.warehouse, bin_table.actual_qty)
		.where(bin_table.item_code.isin(list({row.item_code for row in rows})))
		.where(bin_table.warehouse.isin(list({row.source_warehouse for row in rows})))
		.run(as_dict=True)
	)

	return {(row.item_code, row.warehouse): flt(row.actual_qty) for row in stock}


@frappe.whitelist()
def make_subcontracting_po(source_name, target_doc=None):
	def set_missing_values(source, target):
		_item_details = get_subcontracting_boms_for_finished_goods(source.finished_good)

		pending_qty = flt(
			source.for_quantity - source.manufactured_qty - get_qty_to_receive(source.name),
			frappe.get_precision("Purchase Order Item", "fg_item_qty"),
		)
		if pending_qty <= 0:
			frappe.throw(_("Purchase Orders already cover the full qty of Job Card {0}").format(source.name))
		service_item_qty = flt(_item_details.service_item_qty) or 1.0
		fg_item_qty = flt(_item_details.finished_good_qty) or 1.0

		target.is_subcontracted = 1
		target.supplier_warehouse = source.wip_warehouse
		target.append(
			"items",
			{
				"item_code": _item_details.service_item,
				"fg_item": source.finished_good,
				"uom": _item_details.service_item_uom,
				"stock_uom": _item_details.service_item_uom,
				"conversion_factor": _item_details.conversion_factor or 1,
				"item_name": _item_details.service_item,
				"qty": pending_qty * service_item_qty / fg_item_qty,
				"fg_item_qty": pending_qty,
				"job_card": source.name,
				"bom": source.semi_fg_bom,
				"warehouse": source.target_warehouse,
			},
		)

	doclist = get_mapped_doc(
		"Job Card",
		source_name,
		{
			"Job Card": {"doctype": "Purchase Order"},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


def get_qty_to_receive(job_card):
	"""Finished good qty still to be received on the open purchase orders of the job card."""
	po = frappe.qb.DocType("Purchase Order")
	po_item = frappe.qb.DocType("Purchase Order Item")
	rows = (
		frappe.qb.from_(po_item)
		.inner_join(po)
		.on(po.name == po_item.parent)
		.select(po_item.name, po_item.fg_item_qty)
		.where((po_item.job_card == job_card) & (po.docstatus < 2) & (po.status != "Closed"))
	).run(as_dict=True)
	if not rows:
		return 0

	sco = frappe.qb.DocType("Subcontracting Order")
	sco_item = frappe.qb.DocType("Subcontracting Order Item")
	# a closed subcontracting order delivers no more than it has received
	settled = dict(
		frappe.qb.from_(sco_item)
		.inner_join(sco)
		.on(sco.name == sco_item.parent)
		.select(
			sco_item.purchase_order_item,
			Sum(Case().when(sco.status == "Closed", sco_item.qty).else_(sco_item.received_qty)),
		)
		.where((sco_item.purchase_order_item.isin([d.name for d in rows])) & (sco.docstatus == 1))
		.groupby(sco_item.purchase_order_item)
		.run()
	)
	return sum(max(flt(d.fg_item_qty) - flt(settled.get(d.name)), 0) for d in rows)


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


def get_semi_fg_completed_qty(job_cards):
	"""A subcontracted job card records its output in manufactured qty, not total completed qty."""
	return flt(
		sum(max(flt(row.manufactured_qty), flt(row.total_completed_qty)) for row in job_cards),
		frappe.get_precision("Work Order Operation", "completed_qty"),
	)


def validate_job_card_submitted_for_manufacture(job_card):
	if job_card.docstatus != 1:
		frappe.throw(
			_("Submit Job Card {0} before making its Manufacture entry").format(
				get_link_to_form("Job Card", job_card.name)
			)
		)


def get_sorted_working_hours(workstation_doc):
	return sorted(
		(row for row in workstation_doc.working_hours if row.enabled),
		key=lambda row: get_time(row.start_time),
	)


@frappe.whitelist(methods=["POST"])
def make_time_log(kwargs: str | dict):
	if isinstance(kwargs, str):
		kwargs = json.loads(kwargs)

	kwargs = frappe._dict(kwargs)
	doc = frappe.get_doc("Job Card", kwargs.job_card_id)
	frappe.has_permission("Job Card", "write", doc=doc, throw=True)
	doc.validate_docstatus()
	doc.validate_sequence_id()
	doc.add_time_log(kwargs)
	# save runs the time log validations: overlaps and From/To order
	doc.save()


@frappe.whitelist()
def get_operation_details(work_order: str, operation: str):
	frappe.has_permission("Work Order", "read", doc=work_order, throw=True)

	if work_order and operation:
		return frappe.get_all(
			"Work Order Operation",
			fields=["name", "idx"],
			filters={"parent": work_order, "operation": operation},
		)


@frappe.whitelist()
def get_operations(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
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
		fields=["operation"],
		limit_start=start,
		limit_page_length=page_len,
		order_by="idx asc",
		as_list=1,
		distinct=True,
	)


@frappe.whitelist()
def make_material_request(source_name: str, target_doc: str | dict | Document | None = None):
	shortages = get_shortages_to_request(source_name)
	pending = get_pending_qty_to_request(source_name)
	allow_excess_transfer = frappe.db.get_single_value("Manufacturing Settings", "job_card_excess_transfer")

	def update_item(obj, target, source_parent):
		target.warehouse = source_parent.wip_warehouse
		if shortages is not None:
			target.qty = shortages[obj.name]
		if pending[obj.name] > 0:
			target.qty = min(flt(target.qty), pending[obj.name])

	def can_request(row):
		if shortages is not None and row.name not in shortages:
			return False
		return allow_excess_transfer or pending[row.name] > 0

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
				"condition": can_request,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


def get_pending_qty_to_request(job_card):
	"""Qty per item still open to request."""
	doc = frappe.get_doc("Job Card", job_card)
	requested = doc.get_requested_qty_by_item()
	return {
		item.name: flt(flt(item.required_qty) - flt(requested.get(item.name)), item.precision("required_qty"))
		for item in doc.items
	}


def get_shortages_to_request(job_card):
	if not (frappe.flags.args or {}).get("only_shortage"):
		return None

	shortages = frappe.get_doc("Job Card", job_card).get_material_shortages()
	return {row["name"]: row["shortage_qty"] for row in shortages}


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

		if source.finished_good and not source.target_warehouse:
			frappe.throw(_("Please set the Target Warehouse in the Job Card"))

		if not source.skip_material_transfer or source.backflush_from_wip_warehouse:
			if not source.wip_warehouse:
				frappe.throw(_("Please set the WIP Warehouse in the Job Card"))

		target.purpose = "Material Transfer for Manufacture"
		target.from_bom = 1

		if source.semi_fg_bom:
			target.bom_no = source.semi_fg_bom

		# avoid negative 'For Quantity'
		pending_fg_qty = flt(source.get("for_quantity", 0)) - flt(source.get("transferred_qty", 0))
		target.fg_completed_qty = pending_fg_qty if pending_fg_qty > 0 else 0

		target.set_missing_values()
		target.set_stock_entry_type()

		from erpnext.stock.doctype.stock_entry.stock_entry import set_previous_operation_serial_batch

		wo_allows_alternate_item = frappe.db.get_value(
			"Work Order", target.work_order, "allow_alternative_item"
		)
		for item in target.items:
			item.allow_alternative_item = int(
				wo_allows_alternate_item
				and frappe.get_cached_value("Item", item.item_code, "allow_alternative_item")
			)
			set_previous_operation_serial_batch(target, item)

	allow_excess_transfer = frappe.db.get_single_value("Manufacturing Settings", "job_card_excess_transfer")
	doclist = get_mapped_doc(
		"Job Card",
		source_name,
		{
			"Job Card": {
				"doctype": "Stock Entry",
				"field_map": {"name": "job_card", "for_quantity": "fg_completed_qty"},
				"field_no_map": ["naming_series", "posting_date"],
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
	job_card_doc = frappe.get_doc("Job Card", job_card, check_permission="read")

	stock_entry = frappe.new_doc("Stock Entry")
	stock_entry.from_bom = 1
	stock_entry.is_return = 1
	stock_entry.work_order = job_card_doc.work_order
	stock_entry.job_card = job_card_doc.name
	stock_entry.company = job_card_doc.company
	stock_entry.purpose = "Material Transfer for Manufacture"
	stock_entry.bom_no = job_card_doc.semi_fg_bom or job_card_doc.bom_no
	stock_entry.fg_completed_qty = job_card_doc.transferred_qty
	stock_entry.add_transfered_raw_materials_in_items()
	stock_entry.set_stock_entry_type()

	job_card_items = {row.item_code: row.name for row in job_card_doc.items}
	for row in stock_entry.items:
		row.job_card_item = job_card_items.get(row.original_item or row.item_code)

	return stock_entry


@frappe.whitelist()
def make_corrective_job_card(
	source_name: str,
	operation: str | None = None,
	for_operation: str | None = None,
	target_doc: str | dict | Document | None = None,
):
	def set_missing_values(source, target):
		target.is_corrective_job_card = 1
		target.operation = operation
		target.for_operation = for_operation
		target.total_completed_qty = 0
		target.process_loss_qty = 0
		target.pending_qty = 0

		target.set("time_logs", [])
		target.set("employee", [])
		target.set("items", [])
		target.set("sub_operations", [])
		target.set_sub_operations()
		target.get_required_items()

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
