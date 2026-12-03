# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
from itertools import groupby

import frappe
from dateutil.relativedelta import relativedelta
from frappe import _
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder import Case
from frappe.query_builder.functions import CombineDatetime, Count, IfNull, Max, Min, Sum
from frappe.utils import (
	cint,
	date_diff,
	flt,
	get_datetime,
	get_link_to_form,
	getdate,
	now,
	nowdate,
	time_diff_in_hours,
)
from pypika import functions as fn

from erpnext import get_company_currency
from erpnext.manufacturing.doctype.bom.bom import (
	get_bom_items_as_dict,
	validate_production_bom,
)
from erpnext.manufacturing.doctype.manufacturing_settings.manufacturing_settings import (
	get_capacity_planning_days,
	get_mins_between_operations,
)
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.stock.doctype.batch.batch import make_batch
from erpnext.stock.doctype.item.item import get_item_defaults, validate_end_of_life
from erpnext.stock.doctype.serial_no.serial_no import get_available_serial_nos, get_serial_nos
from erpnext.stock.get_item_details import get_conversion_factor
from erpnext.stock.stock_balance import get_planned_qty, update_bin_qty
from erpnext.stock.utils import get_bin, get_latest_stock_qty_for_items, validate_warehouse_company
from erpnext.utilities.transaction_base import validate_uom_is_integer


class OverProductionError(frappe.ValidationError):
	pass


class CapacityError(frappe.ValidationError):
	pass


class StockOverProductionError(frappe.ValidationError):
	pass


class OperationTooLongError(frappe.ValidationError):
	pass


class ItemHasVariantError(frappe.ValidationError):
	pass


class SerialNoQtyError(frappe.ValidationError):
	pass


_BOM_OPERATION_FIELDS_FROM_WORK_ORDER = (
	"operation",
	"workstation",
	"workstation_type",
	"description",
	"hour_rate",
	"sequence_id",
	"batch_size",
)


class WorkOrder(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.manufacturing.doctype.work_order_item.work_order_item import WorkOrderItem
		from erpnext.manufacturing.doctype.work_order_operation.work_order_operation import (
			WorkOrderOperation,
		)

		actual_end_date: DF.Datetime | None
		actual_operating_cost: DF.Currency
		actual_start_date: DF.Datetime | None
		additional_operating_cost: DF.Currency
		allow_alternative_item: DF.Check
		amended_from: DF.Link | None
		batch_size: DF.Float
		bom_no: DF.Link
		company: DF.Link
		corrective_operation_cost: DF.Currency
		description: DF.SmallText | None
		disassembled_qty: DF.Float
		expected_delivery_date: DF.Date | None
		fg_warehouse: DF.Link
		from_wip_warehouse: DF.Check
		has_batch_no: DF.Check
		has_serial_no: DF.Check
		image: DF.AttachImage | None
		item_name: DF.Data | None
		lead_time: DF.Float
		material_request: DF.Link | None
		material_request_item: DF.Data | None
		material_transferred_for_manufacturing: DF.Float
		naming_series: DF.Literal["MFG-WO-.YYYY.-"]
		operations: DF.Table[WorkOrderOperation]
		planned_end_date: DF.Datetime | None
		planned_operating_cost: DF.Currency
		planned_start_date: DF.Datetime
		process_loss_qty: DF.Float
		produced_qty: DF.Float
		product_bundle_item: DF.Link | None
		production_item: DF.Link
		production_plan: DF.Link | None
		production_plan_item: DF.Data | None
		production_plan_sub_assembly_item: DF.Data | None
		project: DF.Link | None
		qty: DF.Float
		required_items: DF.Table[WorkOrderItem]
		sales_order: DF.Link | None
		sales_order_item: DF.Data | None
		scrap_warehouse: DF.Link | None
		skip_transfer: DF.Check
		source_warehouse: DF.Link | None
		status: DF.Literal[
			"",
			"Draft",
			"Submitted",
			"Not Started",
			"In Process",
			"Completed",
			"Stopped",
			"Closed",
			"Cancelled",
		]
		stock_uom: DF.Link | None
		total_operating_cost: DF.Currency
		transfer_material_against: DF.Literal["", "Work Order", "Job Card"]
		update_consumed_material_cost_in_project: DF.Check
		use_multi_level_bom: DF.Check
		wip_warehouse: DF.Link | None
	# end: auto-generated types

	def onload(self):
		ms = frappe.get_doc("Manufacturing Settings")
		self.set_onload("allow_editing_items", ms.allow_editing_of_items_and_quantities_in_work_order)
		self.set_onload("material_consumption", ms.material_consumption)
		self.set_onload("backflush_raw_materials_based_on", ms.backflush_raw_materials_based_on)
		self.set_onload("overproduction_percentage", ms.overproduction_percentage_for_work_order)
		self.set_onload(
			"operation_target_qty", {d.name: get_operation_target_qty(self, d) for d in self.operations}
		)
		self.set_onload("upstream_process_loss", get_upstream_process_loss(self))

	def validate(self):
		self.validate_production_item()
		if self.bom_no:
			validate_production_bom(self.production_item, self.bom_no)

		self.validate_sales_order()
		self.set_default_warehouse()
		self.validate_warehouse_belongs_to_company()
		self.check_wip_warehouse_skip()
		self.reset_use_multi_level_bom()
		self.calculate_operating_cost()
		self.validate_qty()
		self.validate_dates()
		self.validate_transfer_against()
		self.validate_operations()
		self.status = self.get_status()
		self.validate_workstation_type()

		if self.source_warehouse:
			self.set_warehouses()

		validate_uom_is_integer(self, "stock_uom", ["required_qty"])

		if not len(self.get("required_items")) or not frappe.db.get_single_value(
			"Manufacturing Settings", "allow_editing_of_items_and_quantities_in_work_order"
		):
			self.set_required_items(reset_only_qty=len(self.get("required_items")))
		else:
			self.set_details_for_edited_items()

		self.set_required_item_amounts()
		self.validate_operations_sequence()

	def validate_dates(self):
		if self.planned_start_date and self.planned_end_date:
			if get_datetime(self.planned_end_date) < get_datetime(self.planned_start_date):
				frappe.throw(_("Planned End Date cannot be before Planned Start Date"))

	def validate_operations_sequence(self):
		if all([not op.sequence_id for op in self.operations]):
			for op in self.operations:
				op.sequence_id = op.idx
		else:
			sequence_id = 1
			for op in self.operations:
				if op.idx == 1 and op.sequence_id != 1:
					frappe.throw(
						_("Row #1: Sequence ID must be 1 for Operation {0}.").format(
							frappe.bold(op.operation)
						)
					)
				elif op.sequence_id != sequence_id and op.sequence_id != sequence_id + 1:
					frappe.throw(
						_("Row #{0}: Sequence ID must be {1} or {2} for Operation {3}.").format(
							op.idx,
							frappe.bold(sequence_id),
							frappe.bold(sequence_id + 1),
							frappe.bold(op.operation),
						)
					)
				sequence_id = op.sequence_id

	def set_warehouses(self):
		for row in self.required_items:
			if not row.source_warehouse:
				row.source_warehouse = self.source_warehouse

	def reset_use_multi_level_bom(self):
		previous = None if self.is_new() else self.get_doc_before_save()
		self.sync_operations_with_bom(previous)

	def sync_operations_with_bom(self, previous):
		if previous is None:
			return

		if previous.bom_no != self.bom_no or previous.use_multi_level_bom != self.use_multi_level_bom:
			self.get_items_and_operations_from_bom()
		elif flt(previous.qty) != flt(self.qty) and flt(previous.qty):
			self.scale_saved_operation_time(previous)

	def scale_saved_operation_time(self, previous):
		saved_rows = {row.name: row for row in previous.get("operations")}
		fixed_flags = self.get_fixed_time_flags()
		occurrence = {}
		for d in self.get("operations"):
			key = (d.bom or self.bom_no, d.operation)
			idx = occurrence[key] = occurrence.get(key, -1) + 1
			flags = fixed_flags.get(key, [])
			is_fixed = flags[idx % len(flags)] if flags else False
			saved = saved_rows.get(d.name)
			if not saved or is_fixed or flt(saved.time_in_mins) != flt(d.time_in_mins):
				continue
			d.time_in_mins = flt(saved.time_in_mins) * flt(self.qty) / flt(previous.qty)

	def get_fixed_time_flags(self):
		boms = {d.bom or self.bom_no for d in self.get("operations")}
		flags = {}
		for row in frappe.get_all(
			"BOM Operation",
			filters={"parent": ["in", list(boms)], "parenttype": "BOM"},
			fields=["parent", "operation", "fixed_time"],
			order_by="idx",
		):
			flags.setdefault((row.parent, row.operation), []).append(cint(row.fixed_time))
		return flags

	def validate_workstation_type(self):
		if not self.docstatus.is_submitted():
			return

		for row in self.operations:
			if not row.workstation and not row.workstation_type:
				frappe.throw(
					_("Row {0}: Workstation or Workstation Type is mandatory for an operation {1}").format(
						row.idx, row.operation
					)
				)

	def validate_sales_order(self):
		if self.production_plan_sub_assembly_item:
			return

		production_item = self.production_item

		if self.material_request_item and (
			mr_plan_item := frappe.get_value(
				"Material Request Item", self.material_request_item, "material_request_plan_item"
			)
		):
			if main_item_code := frappe.get_value(
				"Material Request Plan Item", mr_plan_item, "main_item_code"
			):
				production_item = main_item_code

		if self.sales_order:
			self.check_sales_order_on_hold_or_close()

			SalesOrder = frappe.qb.DocType("Sales Order")
			SalesOrderItem = frappe.qb.DocType("Sales Order Item")
			PackedItem = frappe.qb.DocType("Packed Item")
			ProductBundleItem = frappe.qb.DocType("Product Bundle Item")

			so_query = (
				frappe.qb.from_(SalesOrder)
				.inner_join(SalesOrderItem)
				.on(SalesOrderItem.parent == SalesOrder.name)
				.left_join(ProductBundleItem)
				.on(ProductBundleItem.parent == SalesOrderItem.item_code)
				.select(SalesOrder.name, SalesOrder.project, SalesOrderItem.delivery_date)
				.where(
					(SalesOrder.skip_delivery_note == 0)
					& (SalesOrder.docstatus == 1)
					& (SalesOrder.name == self.sales_order)
					& (
						(SalesOrderItem.item_code == production_item)
						| (ProductBundleItem.item_code == production_item)
					)
				)
			)

			if self.sales_order_item:
				so_query = so_query.where(SalesOrderItem.name == self.sales_order_item)

			so = so_query.run(as_dict=1)

			if not so:
				packed_so_query = (
					frappe.qb.from_(SalesOrder)
					.inner_join(SalesOrderItem)
					.on(SalesOrderItem.parent == SalesOrder.name)
					.inner_join(PackedItem)
					.on(
						(PackedItem.parent == SalesOrder.name)
						& (PackedItem.parent_detail_docname == SalesOrderItem.name)
					)
					.select(SalesOrder.name, SalesOrder.project, SalesOrderItem.delivery_date)
					.where(
						(SalesOrder.name == self.sales_order)
						& (SalesOrder.skip_delivery_note == 0)
						& (SalesOrderItem.item_code == PackedItem.parent_item)
						& (SalesOrder.docstatus == 1)
						& (PackedItem.item_code == production_item)
					)
				)

				if self.sales_order_item:
					packed_so_query = packed_so_query.where(
						(PackedItem.name == self.sales_order_item)
						| (SalesOrderItem.name == self.sales_order_item)
					)

				so = packed_so_query.run(as_dict=1)

			if len(so):
				if not self.expected_delivery_date:
					self.expected_delivery_date = so[0].delivery_date

				if so[0].project:
					self.project = so[0].project

				if not self.material_request:
					self.validate_work_order_against_so()
			else:
				frappe.throw(_("Sales Order {0} is not valid").format(self.sales_order))

	def check_sales_order_on_hold_or_close(self):
		status = frappe.db.get_value("Sales Order", self.sales_order, "status")
		if status in ("Closed", "On Hold"):
			frappe.throw(_("Sales Order {0} is {1}").format(self.sales_order, status))

	def set_default_warehouse(self):
		if not self.wip_warehouse and not self.skip_transfer:
			self.wip_warehouse = frappe.db.get_single_value("Manufacturing Settings", "default_wip_warehouse")
		if not self.fg_warehouse:
			self.fg_warehouse = self.get_default_fg_warehouse()
		if not self.scrap_warehouse:
			self.scrap_warehouse = frappe.get_cached_value("Company", self.company, "default_scrap_warehouse")

	def get_default_fg_warehouse(self):
		return (
			frappe.db.get_single_value("Manufacturing Settings", "default_fg_warehouse")
			or self.get_production_item_warehouse()
		)

	def get_production_item_warehouse(self):
		if not self.production_item:
			return None

		return get_item_defaults(self.production_item, self.company).get(
			"default_warehouse"
		) or get_item_group_defaults(self.production_item, self.company).get("default_warehouse")

	def check_wip_warehouse_skip(self):
		if self.skip_transfer and not self.from_wip_warehouse:
			self.wip_warehouse = None

	def validate_warehouse_belongs_to_company(self):
		warehouses = [self.fg_warehouse, self.wip_warehouse]
		for d in self.get("required_items"):
			if d.source_warehouse not in warehouses:
				warehouses.append(d.source_warehouse)

		for wh in warehouses:
			validate_warehouse_company(wh, self.company)

	def calculate_operating_cost(self):
		self.planned_operating_cost, self.actual_operating_cost = 0.0, 0.0
		job_card_costs = self.get_job_card_operating_costs()
		for d in self.get("operations"):
			self.set_operation_cost(d, job_card_costs)
			self.planned_operating_cost += flt(d.planned_operating_cost)
			self.actual_operating_cost += flt(d.actual_operating_cost)

		variable_cost = (
			self.actual_operating_cost if self.actual_operating_cost else self.planned_operating_cost
		)

		self.total_operating_cost = flt(
			flt(self.additional_operating_cost) + flt(variable_cost) + flt(self.corrective_operation_cost),
			self.precision("total_operating_cost"),
		)

	@staticmethod
	def set_operation_cost(d, job_card_costs):
		if not d.hour_rate and d.workstation:
			d.hour_rate = get_hour_rate(d.workstation)

		d.planned_operating_cost = flt(
			flt(d.hour_rate) * (flt(d.time_in_mins) / 60.0), d.precision("planned_operating_cost")
		)
		actual_cost = job_card_costs.get(d.name)
		if actual_cost is None:
			actual_cost = flt(d.hour_rate) * (flt(d.actual_operation_time) / 60.0)
		d.actual_operating_cost = flt(actual_cost, d.precision("actual_operating_cost"))

	def get_job_card_operating_costs(self):
		if self.docstatus != 1 or not self.get("operations"):
			return {}

		job_card = frappe.qb.DocType("Job Card")
		operation = frappe.qb.DocType("Work Order Operation")
		workstation = frappe.qb.DocType("Workstation")
		# Job Cards made before they stored a rate: the operation's rate on its workstation, else their workstation's
		legacy_rate = (
			Case()
			.when(job_card.workstation == operation.workstation, operation.hour_rate)
			.else_(IfNull(workstation.hour_rate, 0))
		)
		hour_rate = Case().when(IfNull(job_card.hour_rate, 0) == 0, legacy_rate).else_(job_card.hour_rate)
		rows = (
			frappe.qb.from_(job_card)
			.join(operation)
			.on(operation.name == job_card.operation_id)
			.left_join(workstation)
			.on(workstation.name == job_card.workstation)
			.select(
				job_card.operation_id,
				Sum(job_card.total_time_in_mins * hour_rate / 60.0).as_("cost"),
			)
			.where(
				(job_card.work_order == self.name)
				& (job_card.docstatus == 1)
				& (IfNull(job_card.is_corrective_job_card, 0) == 0)
			)
			.groupby(job_card.operation_id)
		).run(as_dict=True)
		return {row.operation_id: flt(row.cost) for row in rows}

	def validate_work_order_against_so(self):
		# already ordered qty; sub-assembly Work Orders make input for the parent assembly, not the qty sold
		wo = frappe.qb.DocType("Work Order")
		ordered_qty_against_so = (
			frappe.qb.from_(wo)
			.select(Sum(qty_against_sales_order(wo, wo.qty - wo.process_loss_qty)))
			.where(
				(wo.production_item == self.production_item)
				& (wo.sales_order == self.sales_order)
				& (wo.docstatus == 1)
				& (wo.name != self.name)
				& (IfNull(wo.production_plan_sub_assembly_item, "") == "")
			)
		).run()[0][0]

		total_qty = flt(ordered_qty_against_so) + flt(self.qty)

		# get qty from Sales Order Item table
		so_item_qty = frappe.db.sql(
			"""select sum(stock_qty) from `tabSales Order Item`
			where parent = %s and item_code = %s and docstatus = 1""",
			(self.sales_order, self.production_item),
		)[0][0]
		# get qty from Packing Item table
		dnpi_qty = frappe.db.sql(
			"""select sum(qty) from `tabPacked Item`
			where parent = %s and parenttype = 'Sales Order' and item_code = %s and docstatus = 1""",
			(self.sales_order, self.production_item),
		)[0][0]
		# total qty in SO
		so_qty = flt(so_item_qty) + flt(dnpi_qty)

		allowance_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_sales_order")
		)

		if total_qty > so_qty + (allowance_percentage / 100 * so_qty):
			frappe.throw(
				_("Cannot produce more Item {0} than Sales Order quantity {1} {2}").format(
					get_link_to_form("Item", self.production_item),
					frappe.bold(so_qty),
					frappe.bold(frappe.get_value("Item", self.production_item, "stock_uom")),
				),
				OverProductionError,
			)

	def update_status(self, status=None):
		"""Update status of work order if unknown"""
		if self.status != "Closed":
			if status not in ["Stopped", "Closed"]:
				status = self.get_status(status)

			if status != self.status:
				self.db_set("status", status)

		self.update_required_items()

		return status or self.status

	def get_status(self, status=None):
		"""Return the status based on stock entries against this work order"""
		if not status:
			status = self.status

		if self.docstatus == 0:
			status = "Draft"
		elif self.docstatus == 1:
			if status not in ["Closed", "Stopped"]:
				status = "Not Started"
				if (
					flt(self.material_transferred_for_manufacturing) > 0
					or self.has_transferred_material()
					or self.has_consumed_material()
				):
					status = "In Process"

				precision = frappe.get_precision("Work Order", "produced_qty")
				total_qty = flt(self.produced_qty, precision) + flt(self.process_loss_qty, precision)
				if flt(total_qty, precision) >= flt(self.qty, precision):
					status = "Completed"
		else:
			status = "Cancelled"

		if self.skip_transfer and self.produced_qty:
			precision = frappe.get_precision("Work Order", "produced_qty")
			total_qty = flt(self.produced_qty, precision) + flt(self.process_loss_qty, precision)
			if flt(self.qty, precision) > flt(total_qty, precision):
				status = "In Process"

		return status

	def has_transferred_material(self):
		"""True if any raw material was transferred against this work order via a pick list
		(these leave material_transferred_for_manufacturing at 0 via the min-fraction rule)."""
		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")
		qty = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.select(Sum(ste_child.transfer_qty))
			.where(
				(ste.work_order == self.name)
				& (ste.docstatus == 1)
				& (ste.purpose == "Material Transfer for Manufacture")
				& (ste.is_return == 0)
				& (ste.pick_list.isnotnull())
			)
		).run()[0][0]
		return flt(qty) > 0

	def has_consumed_material(self):
		"""True if a submitted Material Consumption entry exists, e.g. on a skip-transfer order."""
		return bool(
			frappe.db.exists(
				"Stock Entry",
				{
					"work_order": self.name,
					"docstatus": 1,
					"purpose": "Material Consumption for Manufacture",
				},
			)
		)

	def update_work_order_qty(self):
		"""Update **Manufactured Qty** and **Material Transferred for Qty** in Work Order
		based on Stock Entry"""

		allowance_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)

		for purpose, fieldname in (
			("Manufacture", "produced_qty"),
			("Material Transfer for Manufacture", "material_transferred_for_manufacturing"),
		):
			if (
				purpose == "Material Transfer for Manufacture"
				and self.operations
				and self.transfer_material_against == "Job Card"
			):
				continue

			qty = self.get_transferred_or_manufactured_qty(purpose)

			completed_qty = self.qty + (allowance_percentage / 100 * self.qty)
			if qty > completed_qty:
				frappe.throw(
					_("{0} ({1}) cannot be greater than planned quantity ({2}) in Work Order {3}").format(
						_(self.meta.get_label(fieldname)), qty, completed_qty, self.name
					),
					StockOverProductionError,
				)

			if purpose == "Manufacture":
				self.validate_produced_qty_covers_disassembly(qty, self.precision("disassembled_qty"))

			self.db_set(fieldname, qty)
			self.set_process_loss_qty()

			from erpnext.selling.doctype.sales_order.sales_order import update_produced_qty_in_so_item

			if self.sales_order and self.sales_order_item and not self.production_plan_sub_assembly_item:
				update_produced_qty_in_so_item(self.sales_order, self.sales_order_item)

		if self.production_plan:
			self.set_produced_qty_for_sub_assembly_item()
			self.update_production_plan_status()

	def validate_produced_qty_covers_disassembly(self, produced_qty, precision):
		if flt(produced_qty, precision) >= flt(self.disassembled_qty, precision):
			return

		frappe.throw(
			_(
				"Manufactured Qty ({0}) cannot be less than the Disassembled Qty ({1}) of Work Order {2}. Cancel the disassembly first."
			).format(flt(produced_qty, precision), flt(self.disassembled_qty, precision), self.name)
		)

	def update_disassembled_qty(self, qty, is_cancel=False):
		precision = self.precision("disassembled_qty")
		if is_cancel:
			self.disassembled_qty = max(0, flt(self.disassembled_qty - qty, precision))
		else:
			if self.docstatus == 1:
				self.disassembled_qty = flt(self.disassembled_qty + qty, precision)

		if not is_cancel and self.disassembled_qty > self.produced_qty:
			frappe.throw(_("Cannot disassemble more than produced quantity."))

		self.db_set("disassembled_qty", self.disassembled_qty)

	def get_transferred_or_manufactured_qty(self, purpose):
		table = frappe.qb.DocType("Stock Entry")
		query = frappe.qb.from_(table).where(
			(table.work_order == self.name) & (table.docstatus == 1) & (table.purpose == purpose)
		)

		if purpose == "Manufacture":
			child = frappe.qb.DocType("Stock Entry Detail")
			query = (
				query.join(child)
				.on(table.name == child.parent)
				.select(Sum(child.transfer_qty))
				.where(child.is_finished_item == 1)
			)
		else:
			job_card = frappe.qb.DocType("Job Card")
			query = (
				query.left_join(job_card)
				.on(table.job_card == job_card.name)
				.where(IfNull(job_card.is_corrective_job_card, 0) == 0)
				.select(Sum(table.fg_completed_qty))
			)

		return flt(query.run()[0][0])

	def set_process_loss_qty(self):
		table = frappe.qb.DocType("Stock Entry")
		process_loss_qty = (
			frappe.qb.from_(table)
			.select(Sum(table.process_loss_qty))
			.where(
				(table.work_order == self.name) & (table.purpose == "Manufacture") & (table.docstatus == 1)
			)
		).run()[0][0]

		self.db_set("process_loss_qty", flt(process_loss_qty))

	def update_production_plan_status(self):
		production_plan = frappe.get_doc("Production Plan", self.production_plan)
		production_plan.flags.ignore_permissions = True
		produced_qty = 0
		if self.production_plan_item:
			total_qty = frappe.get_all(
				"Work Order",
				fields="sum(produced_qty) as produced_qty",
				filters={
					"docstatus": 1,
					"production_plan": self.production_plan,
					"production_plan_item": self.production_plan_item,
				},
				as_list=1,
			)

			produced_qty = total_qty[0][0] if total_qty else 0

		self.update_status()
		production_plan.run_method("update_produced_pending_qty", produced_qty, self.production_plan_item)

	def before_submit(self):
		self.create_serial_no_batch_no()

	def validate_warehouse(self):
		if not self.wip_warehouse and not self.skip_transfer:
			frappe.throw(_("Work-in-Progress Warehouse is required before Submit"))
		if not self.fg_warehouse:
			frappe.throw(_("For Warehouse is required before Submit"))
		for row in self.required_items:
			if not row.source_warehouse:
				frappe.throw(
					_("Row #{0}: Source Warehouse is required for item {1} before Submit").format(
						row.idx, get_link_to_form("Item", row.item_code)
					)
				)

	def on_submit(self):
		self.validate_warehouse()

		if self.production_plan and frappe.db.exists(
			"Production Plan Item Reference", {"parent": self.production_plan}
		):
			self.update_work_order_qty_in_combined_so()
		else:
			self.update_work_order_qty_in_so()

		self.update_ordered_qty()
		self.update_reserved_qty_for_production()
		self.update_completed_qty_in_material_request()
		self.update_planned_qty()
		self.create_job_card()

	def on_cancel(self):
		self.validate_cancel()
		self.db_set("status", "Cancelled")

		self.on_close_or_cancel()

	def on_close_or_cancel(self):
		if self.production_plan and frappe.db.exists(
			"Production Plan Item Reference", {"parent": self.production_plan}
		):
			self.update_work_order_qty_in_combined_so()
		else:
			self.update_work_order_qty_in_so()

		self.update_completed_qty_in_material_request()
		self.update_planned_qty()
		self.update_ordered_qty()
		self.update_reserved_qty_for_production()

	def create_serial_no_batch_no(self):
		if not (self.has_serial_no or self.has_batch_no):
			return

		if not cint(
			frappe.db.get_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order")
		):
			return

		if self.has_batch_no:
			remaining_qty = flt(self.qty) - self.reuse_batches_of_amended_order()
			if remaining_qty > 0:
				self.create_batch_for_finished_good(remaining_qty)

		args = {"item_code": self.production_item, "work_order": self.name}

		if self.has_serial_no:
			remaining_qty = flt(self.qty) - self.reuse_serial_nos_of_amended_order()
			if remaining_qty > 0:
				self.make_serial_nos(args, remaining_qty)

	def reuse_batches_of_amended_order(self):
		if not self.amended_from:
			return 0

		batches = frappe.get_all(
			"Batch",
			filters={
				"reference_doctype": self.doctype,
				"reference_name": self.amended_from,
				"item": self.production_item,
			},
			fields=["name", "qty_to_produce"],
		)
		if not batches:
			return 0

		batch = frappe.qb.DocType("Batch")
		frappe.qb.update(batch).set(batch.reference_name, self.name).where(
			batch.name.isin([d.name for d in batches])
		).run()
		return sum(flt(d.qty_to_produce) for d in batches)

	def reuse_serial_nos_of_amended_order(self):
		if not self.amended_from:
			return 0

		serial_nos = frappe.get_all(
			"Serial No",
			filters={
				"work_order": self.amended_from,
				"item_code": self.production_item,
				"status": "Inactive",
			},
			order_by="creation",
			limit=cint(self.qty),
			pluck="name",
		)
		if serial_nos:
			serial_no = frappe.qb.DocType("Serial No")
			frappe.qb.update(serial_no).set(serial_no.work_order, self.name).where(
				serial_no.name.isin(serial_nos)
			).run()
		return len(serial_nos)

	def get_batch_capacity(self):
		batches = frappe.get_all(
			"Batch",
			filters={"reference_doctype": self.doctype, "reference_name": self.name},
			fields=["name", "qty_to_produce"],
			order_by="creation",
		)
		serial_no = frappe.qb.DocType("Serial No")
		used = dict(
			frappe.qb.from_(serial_no)
			.select(serial_no.batch_no, Count(serial_no.name))
			.where(
				(serial_no.work_order == self.name)
				& serial_no.batch_no.isin([d.name for d in batches] or [""])
			)
			.groupby(serial_no.batch_no)
			.run()
		)
		return [[d.name, cint(d.qty_to_produce) - cint(used.get(d.name))] for d in batches]

	def create_batch_for_finished_good(self, total_qty=None):
		total_qty = total_qty or self.qty
		if not self.batch_size:
			self.batch_size = self.qty

		if not frappe.get_cached_value("Item", self.production_item, "create_new_batch"):
			self.throw_missing_item_setting("create_new_batch")

		while total_qty > 0:
			qty = self.batch_size
			if self.batch_size >= total_qty:
				qty = total_qty

			if total_qty > self.batch_size:
				total_qty -= self.batch_size
			else:
				qty = total_qty
				total_qty = 0

			make_batch(
				frappe._dict(
					{
						"item": self.production_item,
						"qty_to_produce": qty,
						"reference_doctype": self.doctype,
						"reference_name": self.name,
					}
				)
			)

	def make_serial_nos(self, args, qty=None):
		item_details = frappe.get_cached_value(
			"Item", self.production_item, ["serial_no_series", "item_name", "description"], as_dict=1
		)

		batch_capacity = self.get_batch_capacity() if self.has_batch_no else []

		if not item_details.serial_no_series:
			self.throw_missing_item_setting("serial_no_series")

		serial_nos = get_available_serial_nos(item_details.serial_no_series, qty or self.qty)
		if not serial_nos:
			return

		fields = [
			"name",
			"serial_no",
			"creation",
			"modified",
			"owner",
			"modified_by",
			"company",
			"item_code",
			"item_name",
			"description",
			"status",
			"work_order",
			"batch_no",
		]

		serial_nos_details = []
		for serial_no in serial_nos:
			batch_no = None
			for capacity in batch_capacity:
				if capacity[1] > 0:
					batch_no = capacity[0]
					capacity[1] -= 1
					break

			serial_nos_details.append(
				(
					serial_no,
					serial_no,
					now(),
					now(),
					frappe.session.user,
					frappe.session.user,
					self.company,
					self.production_item,
					item_details.item_name,
					item_details.description,
					"Inactive",
					self.name,
					batch_no,
				)
			)

		frappe.db.bulk_insert("Serial No", fields=fields, values=set(serial_nos_details))

	def create_job_card(self):
		manufacturing_settings_doc = frappe.get_doc("Manufacturing Settings")

		enable_capacity_planning = not cint(manufacturing_settings_doc.disable_capacity_planning)
		plan_days = get_capacity_planning_days()

		for idx, row in enumerate(self.operations):
			qty = self.qty
			card_times = []
			while qty > 0:
				qty = split_qty_based_on_batch_size(self, row, qty)
				if row.job_card_qty > 0:
					self.prepare_data_for_job_card(row, idx, plan_days, enable_capacity_planning)
					card_times.append(
						(get_datetime(row.planned_start_time), get_datetime(row.planned_end_time))
					)

			self.set_batch_operation_time(row, card_times)

		# operations with the same Sequence ID run in parallel, so the last row may not end last
		end_times = [get_datetime(row.planned_end_time) for row in self.operations if row.planned_end_time]
		if end_times:
			self.db_set("planned_end_date", max(end_times))

	@staticmethod
	def set_batch_operation_time(row, card_times):
		"""Batch cards can be scheduled out of order, so the operation spans all of them."""
		if len(card_times) < 2:
			return

		start = min(start for start, _end in card_times)
		end = max(end for _start, end in card_times)
		if (start, end) != card_times[-1]:
			row.planned_start_time, row.planned_end_time = start, end
			row.db_update()

	def prepare_data_for_job_card(self, row, idx, plan_days, enable_capacity_planning):
		self.set_operation_start_end_time(row, idx)

		job_card_doc = create_job_card(
			self, row, auto_create=True, enable_capacity_planning=enable_capacity_planning
		)

		if enable_capacity_planning and job_card_doc:
			row.planned_start_time = job_card_doc.scheduled_time_logs[0].from_time
			row.planned_end_time = job_card_doc.scheduled_time_logs[-1].to_time

			if date_diff(row.planned_end_time, self.planned_start_date) > plan_days:
				frappe.message_log.pop()
				frappe.throw(
					_(
						"Unable to find the time slot in the next {0} days for the operation {1}. Please increase the 'Capacity Planning For (Days)' in the {2}."
					).format(
						plan_days,
						row.operation,
						get_link_to_form("Manufacturing Settings", "Manufacturing Settings"),
					),
					CapacityError,
				)

			row.db_update()

	def set_operation_start_end_time(self, row, idx):
		"""Set start and end time for given operation. If first operation, set start as
		`planned_start_date`, else add time diff to end time of earlier operation."""
		if idx == 0:
			# first operation at planned_start date
			row.planned_start_time = self.planned_start_date
		elif self.operations[idx - 1].sequence_id:
			if self.operations[idx - 1].sequence_id == row.sequence_id:
				row.planned_start_time = self.operations[idx - 1].planned_start_time
			else:
				last_ops_with_same_sequence_ids = sorted(
					[op for op in self.operations if op.sequence_id == self.operations[idx - 1].sequence_id],
					key=lambda op: get_datetime(op.planned_end_time),
				)
				row.planned_start_time = (
					get_datetime(last_ops_with_same_sequence_ids[-1].planned_end_time)
					+ get_mins_between_operations()
				)
		else:
			row.planned_start_time = (
				get_datetime(self.operations[idx - 1].planned_end_time) + get_mins_between_operations()
			)

		row.planned_end_time = get_datetime(row.planned_start_time) + relativedelta(minutes=row.time_in_mins)

		if row.planned_start_time == row.planned_end_time:
			frappe.throw(_("Capacity Planning Error, planned start time can not be same as end time"))

	def throw_missing_item_setting(self, fieldname):
		frappe.throw(
			_("Set {0} in Item {1} or disable {2} in {3}").format(
				frappe.bold(_(frappe.get_meta("Item").get_label(fieldname))),
				get_link_to_form("Item", self.production_item),
				frappe.bold(
					_(
						frappe.get_meta("Manufacturing Settings").get_label(
							"make_serial_no_batch_from_work_order"
						)
					)
				),
				get_link_to_form("Manufacturing Settings", "Manufacturing Settings"),
			)
		)

	def validate_cancel(self):
		if self.status == "Stopped":
			frappe.throw(_("Stopped Work Order cannot be cancelled, Unstop it first to cancel"))

		# Check whether any stock entry exists against this Work Order
		stock_entry = frappe.db.sql(
			"""select name from `tabStock Entry`
			where work_order = %s and docstatus = 1""",
			self.name,
		)
		if stock_entry:
			frappe.throw(
				_("Cannot cancel because submitted Stock Entry {0} exists").format(
					frappe.utils.get_link_to_form("Stock Entry", stock_entry[0][0])
				)
			)

	def update_planned_qty(self):
		from erpnext.manufacturing.doctype.production_plan.production_plan import (
			get_reserved_qty_for_sub_assembly,
		)

		qty_dict = {"planned_qty": get_planned_qty(self.production_item, self.fg_warehouse)}

		if self.production_plan_sub_assembly_item and self.production_plan:
			qty_dict["reserved_qty_for_production_plan"] = get_reserved_qty_for_sub_assembly(
				self.production_item, self.fg_warehouse
			)

		update_bin_qty(
			self.production_item,
			self.fg_warehouse,
			qty_dict,
		)

		if self.material_request:
			mr_obj = frappe.get_doc("Material Request", self.material_request)
			mr_obj.update_requested_qty([self.material_request_item])

	def set_produced_qty_for_sub_assembly_item(self):
		table = frappe.qb.DocType("Work Order")

		query = (
			frappe.qb.from_(table)
			.select(Sum(table.produced_qty))
			.where(
				(table.production_plan == self.production_plan)
				& (table.production_plan_sub_assembly_item == self.production_plan_sub_assembly_item)
				& (table.docstatus == 1)
			)
		).run()

		produced_qty = flt(query[0][0]) if query else 0

		frappe.db.set_value(
			"Production Plan Sub Assembly Item",
			self.production_plan_sub_assembly_item,
			"wo_produced_qty",
			produced_qty,
		)

	def update_ordered_qty(self):
		if self.production_plan and (self.production_plan_item or self.production_plan_sub_assembly_item):
			table = frappe.qb.DocType("Work Order")

			query = (
				frappe.qb.from_(table)
				.select(Sum(table.qty))
				.where((table.production_plan == self.production_plan) & (table.docstatus == 1))
			)

			if self.production_plan_item:
				query = query.where(table.production_plan_item == self.production_plan_item)
			elif self.production_plan_sub_assembly_item:
				query = query.where(
					table.production_plan_sub_assembly_item == self.production_plan_sub_assembly_item
				)

			query = query.run()
			qty = flt(query[0][0]) if query else 0

			doc = frappe.get_doc("Production Plan", self.production_plan)
			had_unordered_items = doc.has_unordered_items

			if self.production_plan_item:
				frappe.db.set_value("Production Plan Item", self.production_plan_item, "ordered_qty", qty)
			elif self.production_plan_sub_assembly_item:
				frappe.db.set_value(
					"Production Plan Sub Assembly Item",
					self.production_plan_sub_assembly_item,
					"ordered_qty",
					qty,
				)

			doc.reload()
			doc.flags.ignore_permissions = True
			doc.update_status_and_bin_qty()
			if had_unordered_items != doc.has_unordered_items:
				doc.update_raw_material_bin_qty()
			else:
				doc.update_raw_material_bin_qty({d.item_code for d in self.required_items})

	def update_work_order_qty_in_so(self):
		if (not self.sales_order and not self.sales_order_item) or self.production_plan_sub_assembly_item:
			return

		total_bundle_qty = 1
		if self.product_bundle_item:
			total_bundle_qty = frappe.db.sql(
				""" select sum(qty) from
				`tabProduct Bundle Item` where parent = %s""",
				(frappe.db.escape(self.product_bundle_item)),
			)[0][0]

			if not total_bundle_qty:
				# product bundle is 0 (product bundle allows 0 qty for items)
				total_bundle_qty = 1

		qty = self.get_work_order_qty_against_sales_order()

		work_order_qty = qty[0][0] if qty and qty[0][0] else 0
		frappe.db.set_value(
			"Sales Order Item",
			self.sales_order_item,
			"work_order_qty",
			flt(work_order_qty / total_bundle_qty, 2),
		)

	def get_work_order_qty_against_sales_order(self):
		wo = frappe.qb.DocType("Work Order")
		query = (
			frappe.qb.from_(wo)
			.select(Sum(qty_against_sales_order(wo, wo.qty)))
			.where(
				(wo.sales_order == self.sales_order)
				& (wo.sales_order_item == self.sales_order_item)
				& (wo.docstatus == 1)
			)
		)
		if self.product_bundle_item:
			query = query.where(wo.product_bundle_item == self.product_bundle_item)
		else:
			query = query.where(wo.production_item == self.production_item)

		return query.run(as_list=1)

	def update_work_order_qty_in_combined_so(self):
		total_bundle_qty = 1
		if self.product_bundle_item:
			total_bundle_qty = frappe.db.sql(
				""" select sum(qty) from
				`tabProduct Bundle Item` where parent = %s""",
				(frappe.db.escape(self.product_bundle_item)),
			)[0][0]

			if not total_bundle_qty:
				# product bundle is 0 (product bundle allows 0 qty for items)
				total_bundle_qty = 1

		prod_plan = frappe.get_doc("Production Plan", self.production_plan)
		item_reference = frappe.get_value(
			"Production Plan Item", self.production_plan_item, "sales_order_item"
		)

		ordered_qty = self.get_ordered_qty_of_plan_item()
		for plan_reference in prod_plan.prod_plan_references:
			if plan_reference.item_reference != item_reference:
				continue

			allocated_qty = min(flt(plan_reference.qty), ordered_qty)
			ordered_qty -= allocated_qty
			frappe.db.set_value(
				"Sales Order Item",
				plan_reference.sales_order_item,
				"work_order_qty",
				allocated_qty / total_bundle_qty,
			)

	def get_ordered_qty_of_plan_item(self):
		work_order = frappe.qb.DocType("Work Order")
		return flt(
			(
				frappe.qb.from_(work_order)
				.select(Sum(work_order.qty))
				.where(
					(work_order.production_plan_item == self.production_plan_item)
					& (work_order.docstatus == 1)
					& (work_order.status != "Closed")
				)
			).run()[0][0]
		)

	def update_completed_qty_in_material_request(self):
		if self.material_request and self.material_request_item:
			frappe.get_doc("Material Request", self.material_request).update_completed_qty(
				[self.material_request_item]
			)

	def set_work_order_operations(self):
		"""Fetch operations from BOM and set in 'Work Order'"""

		def _get_operations(bom_no, qty=1):
			data = frappe.get_all(
				"BOM Operation",
				filters={"parent": bom_no},
				fields=[
					"operation",
					"description",
					"workstation",
					"idx",
					"workstation_type",
					"base_hour_rate as hour_rate",
					"time_in_mins",
					"parent as bom",
					"batch_size",
					"sequence_id",
					"fixed_time",
				],
				order_by="idx",
			)

			for d in data:
				if not d.fixed_time:
					d.time_in_mins = flt(d.time_in_mins) * flt(qty)
				d.status = "Pending"

			return data

		self.set("operations", [])
		if not self.bom_no or not frappe.get_cached_value("BOM", self.bom_no, "with_operations"):
			return

		operations = []

		if self.use_multi_level_bom:
			bom_tree = frappe.get_doc("BOM", self.bom_no).get_tree_representation()
			bom_traversal = reversed(bom_tree.level_order_traversal())

			for node in bom_traversal:
				if node.is_bom:
					operations.extend(_get_operations(node.name, qty=node.exploded_qty / node.bom_qty))

		bom_qty = frappe.get_cached_value("BOM", self.bom_no, "quantity")
		operations.extend(_get_operations(self.bom_no, qty=1.0 / bom_qty))

		for correct_index, operation in enumerate(operations, start=1):
			operation.idx = correct_index

		self.set("operations", operations)
		self.calculate_time()

	def calculate_time(self):
		for d in self.get("operations"):
			if not d.fixed_time:
				d.time_in_mins = flt(d.time_in_mins) * (flt(self.qty) / flt(d.batch_size))

		self.calculate_operating_cost()

	def get_holidays(self, workstation):
		holiday_list = frappe.db.get_value("Workstation", workstation, "holiday_list")

		holidays = {}

		if holiday_list not in holidays:
			holiday_list_days = [
				getdate(d[0])
				for d in frappe.get_all(
					"Holiday",
					fields=["holiday_date"],
					filters={"parent": holiday_list},
					order_by="holiday_date",
					limit_page_length=0,
					as_list=1,
				)
			]

			holidays[holiday_list] = holiday_list_days

		return holidays[holiday_list]

	def update_operation_status(self, operation_id=None):
		allowance_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)
		max_allowed_qty_for_wo = flt(self.qty) + (allowance_percentage / 100 * flt(self.qty))

		for d in self.get("operations"):
			precision = d.precision("completed_qty")
			qty = flt(flt(d.completed_qty, precision) + flt(d.process_loss_qty, precision), precision)
			operation_target_qty = get_operation_target_qty(self, d)
			if not qty and operation_target_qty:
				d.status = "Pending"
			elif qty < operation_target_qty:
				d.status = "Work in Progress"
			elif qty == flt(self.qty, precision):
				d.status = "Completed"
			elif qty <= flt(max_allowed_qty_for_wo, precision) or d.name != operation_id:
				d.status = "Completed"
			else:
				frappe.throw(_("Completed Qty cannot be greater than 'Qty to Manufacture'"))

	def set_actual_dates(self):
		if self.get("operations"):
			actual_start_dates = [d.actual_start_time for d in self.get("operations") if d.actual_start_time]
			if actual_start_dates:
				self.actual_start_date = min(actual_start_dates)

			actual_end_dates = [d.actual_end_time for d in self.get("operations") if d.actual_end_time]
			if actual_end_dates:
				self.actual_end_date = max(actual_end_dates)
		else:
			stock_entry = frappe.qb.DocType("Stock Entry")
			posting_datetime = CombineDatetime(stock_entry.posting_date, stock_entry.posting_time)
			data = (
				frappe.qb.from_(stock_entry)
				.select(Min(posting_datetime).as_("start_date"), Max(posting_datetime).as_("end_date"))
				.where(
					(stock_entry.work_order == self.name)
					& (stock_entry.docstatus == 1)
					& (stock_entry.purpose.isin(["Material Transfer for Manufacture", "Manufacture"]))
				)
				.run(as_dict=True)
			)
			start_date = data[0].start_date
			end_date = data[0].end_date if self.status == "Completed" else None
			lead_time = flt(time_diff_in_hours(end_date, start_date) * 60) if start_date and end_date else 0
			self.db_set(
				{"actual_start_date": start_date, "actual_end_date": end_date, "lead_time": lead_time}
			)

		self.set_lead_time()

	def set_lead_time(self):
		if self.actual_start_date and self.actual_end_date:
			self.lead_time = flt(time_diff_in_hours(self.actual_end_date, self.actual_start_date) * 60)

	def validate_production_item(self):
		if frappe.get_cached_value("Item", self.production_item, "has_variants"):
			frappe.throw(_("Work Order cannot be raised against a Item Template"), ItemHasVariantError)

		if self.production_item:
			validate_end_of_life(self.production_item)

	def validate_qty(self):
		if not self.qty > 0:
			frappe.throw(_("Quantity to Manufacture must be greater than 0."))

		if flt(self.batch_size) < 0:
			frappe.throw(_("Batch Size cannot be negative."))

		if (
			self.stock_uom
			and frappe.get_cached_value("UOM", self.stock_uom, "must_be_whole_number")
			and abs(cint(self.qty) - flt(self.qty, self.precision("qty"))) > 0.0000001
		):
			frappe.throw(
				_(
					"Qty To Manufacture ({0}) cannot be a fraction for the UOM {2}. To allow this, disable '{1}' in the UOM {2}."
				).format(
					flt(self.qty, self.precision("qty")),
					frappe.bold(_("Must be Whole Number")),
					frappe.bold(self.stock_uom),
				),
			)

		if self.production_plan and self.production_plan_item and not self.production_plan_sub_assembly_item:
			qty_dict = frappe.db.get_value(
				"Production Plan Item", self.production_plan_item, ["planned_qty", "ordered_qty"], as_dict=1
			)

			if not qty_dict:
				return

			allowance_qty = (
				flt(
					frappe.db.get_single_value(
						"Manufacturing Settings", "overproduction_percentage_for_work_order"
					)
				)
				/ 100
				* qty_dict.get("planned_qty", 0)
			)

			max_qty = qty_dict.get("planned_qty", 0) + allowance_qty - qty_dict.get("ordered_qty", 0)

			if not max_qty > 0:
				frappe.throw(
					_("Cannot produce more item for {0}").format(self.production_item), OverProductionError
				)
			elif self.qty > max_qty:
				frappe.throw(
					_("Cannot produce more than {0} items for {1}").format(max_qty, self.production_item),
					OverProductionError,
				)

	def validate_transfer_against(self):
		if not self.docstatus == 1:
			# let user configure operations until they're ready to submit
			return
		if not self.operations:
			self.transfer_material_against = "Work Order"
		if not self.transfer_material_against:
			frappe.throw(
				_("Setting {0} is required").format(_(self.meta.get_label("transfer_material_against"))),
				title=_("Missing value"),
			)

	def validate_operations(self):
		for d in self.operations:
			if not d.batch_size or d.batch_size <= 0:
				d.batch_size = 1

			if d.time_in_mins <= 0:
				frappe.throw(_("Operation Time must be greater than 0 for Operation {0}").format(d.operation))

	def update_required_items(self):
		"""
		update bin reserved_qty_for_production
		called from Stock Entry for production, after submit, cancel
		"""
		# calculate consumed qty based on submitted stock entries
		self.update_consumed_qty_for_required_items()

		if self.docstatus == 1:
			# calculate transferred qty based on submitted stock entries
			self.update_transferred_qty_for_required_items()
			self.update_returned_qty()

			# update in bin
			self.update_reserved_qty_for_production()

	def update_reserved_qty_for_production(self, items=None):
		"""update reserved_qty_for_production in bins"""
		for d in self.required_items:
			if d.source_warehouse:
				stock_bin = get_bin(d.item_code, d.source_warehouse)
				stock_bin.update_reserved_qty_for_production()

	@frappe.whitelist()
	def get_items_and_operations_from_bom(self):
		if not self.fg_warehouse:
			self.fg_warehouse = self.get_default_fg_warehouse()

		self.set_required_items()
		self.set_work_order_operations()

		return check_if_scrap_warehouse_mandatory(self.bom_no)

	def set_available_qty(self):
		items_by_warehouse = {}
		for d in self.get("required_items"):
			for warehouse in (d.source_warehouse, self.wip_warehouse):
				if warehouse:
					items_by_warehouse.setdefault(warehouse, set()).add(d.item_code)

		available_qty = get_latest_stock_qty_for_items(items_by_warehouse)
		for d in self.get("required_items"):
			if d.source_warehouse:
				d.available_qty_at_source_warehouse = available_qty.get((d.item_code, d.source_warehouse))

			if self.wip_warehouse:
				d.available_qty_at_wip_warehouse = available_qty.get((d.item_code, self.wip_warehouse))

	def set_required_items(self, reset_only_qty=False):
		"""set required_items for production to keep track of reserved qty"""
		if not reset_only_qty:
			self.required_items = []

		operation = None
		if self.get("operations") and len(self.operations) == 1:
			operation = self.operations[0].operation

		if self.bom_no and self.qty:
			item_dict = get_bom_items_as_dict(
				self.bom_no, self.company, qty=self.qty, fetch_exploded=self.use_multi_level_bom
			)

			if reset_only_qty:
				for d in self.get("required_items"):
					if item_dict.get(d.item_code):
						d.required_qty = item_dict.get(d.item_code).get("qty")

					if not d.operation:
						d.operation = operation
			else:
				for item in sorted(item_dict.values(), key=lambda d: d["idx"] or float("inf")):
					self.append(
						"required_items",
						{
							"rate": item.rate,
							"amount": item.rate * item.qty,
							"operation": item.operation or operation,
							"item_code": item.item_code,
							"item_name": item.item_name,
							"stock_uom": item.stock_uom,
							"description": item.description,
							"allow_alternative_item": item.allow_alternative_item,
							"required_qty": item.qty,
							"source_warehouse": item.source_warehouse
							or item.default_warehouse
							or self.source_warehouse
							or get_item_group_defaults(item.item_code, self.company).get("default_warehouse"),
							"include_item_in_manufacturing": item.include_item_in_manufacturing,
						},
					)

					if not self.project:
						self.project = item.get("project")

			self.set_available_qty()

	def set_rate_for_edited_items(self):
		"""Fetch rate afresh for rows whose item was added or changed by hand."""
		previous = self.get_doc_before_save()
		previous_items = {d.name: d.item_code for d in previous.required_items} if previous else {}
		bom_items = get_bom_items_as_dict(self.bom_no, self.company, fetch_exploded=self.use_multi_level_bom)
		edited_rows = [d for d in self.get("required_items") if is_edited_item(d, previous_items, bom_items)]
		if not edited_rows:
			return

		bom_doc = frappe.get_cached_doc("BOM", self.bom_no)
		for d in edited_rows:
			d.rate = flt(get_raw_material_rate(d, self, bom_doc), d.precision("rate"))

	def set_required_item_amounts(self):
		for d in self.get("required_items"):
			d.amount = flt(flt(d.rate) * flt(d.required_qty), d.precision("amount"))

	def update_transferred_qty_for_required_items(self):
		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")
		job_card = frappe.qb.DocType("Job Card")
		has_job_card = IfNull(ste.job_card, "") != ""

		query = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.left_join(job_card)
			.on(ste.job_card == job_card.name)
			.select(
				ste_child.item_code,
				ste_child.original_item,
				fn.Sum(
					Case().when(ste.is_return == 1, -ste_child.transfer_qty).else_(ste_child.transfer_qty)
				).as_("qty"),
			)
			.where(
				(ste.docstatus == 1)
				& (ste.work_order == self.name)
				& (ste.purpose == "Material Transfer for Manufacture")
				& ((ste.is_return == 0) | has_job_card)
				& (IfNull(job_card.is_corrective_job_card, 0) == 0)
			)
			.groupby(ste_child.item_code, ste_child.original_item)
		)

		data = query.run(as_dict=1) or []
		# An item's own transfer and its substitutes both key to the original item, so sum them.
		transferred_items = frappe._dict()
		for d in data:
			key = d.original_item or d.item_code
			transferred_items[key] = flt(transferred_items.get(key)) + flt(d.qty)

		for row in self.required_items:
			row.db_set(
				"transferred_qty", (transferred_items.get(row.item_code) or 0.0), update_modified=False
			)

		self.recompute_material_transferred_for_manufacturing(transferred_items)

	def recompute_material_transferred_for_manufacturing(self, transferred_items):
		"""Set material_transferred_for_manufacturing based on actual item-level transfers, not fg_completed_qty."""
		# Job Card transfers use the minimum completed quantity across operations.
		if self.operations and self.transfer_material_against == "Job Card":
			return

		# When only direct stock entries (fg_completed_qty > 0) transferred, preserve the
		# SUM(fg_completed_qty) approach so excess-transfer tracking works correctly.
		sum_fg_completed_qty = self.get_transferred_or_manufactured_qty("Material Transfer for Manufacture")
		if sum_fg_completed_qty and not self._has_transfer_without_for_quantity():
			self.db_set("material_transferred_for_manufacturing", sum_fg_completed_qty)
			return

		# Pick list flow sets fg_completed_qty=0; use min-fraction of actual item transfers
		# so partial availability does not prematurely mark the work order as fully transferred.
		required_by_item = {}
		for row in self.required_items:
			if not row.include_item_in_manufacturing or flt(row.required_qty) <= 0:
				continue
			required_by_item[row.item_code] = required_by_item.get(row.item_code, 0.0) + flt(row.required_qty)

		if not required_by_item:
			return

		min_fraction = min(
			flt(transferred_items.get(item_code) or 0) / required_qty
			for item_code, required_qty in required_by_item.items()
		)
		min_fraction = min(min_fraction, 1.0)
		material_transferred = max(min_fraction * flt(self.qty), sum_fg_completed_qty)
		self.db_set(
			"material_transferred_for_manufacturing",
			flt(material_transferred, self.precision("material_transferred_for_manufacturing")),
		)

	def _has_transfer_without_for_quantity(self):
		return frappe.db.exists(
			"Stock Entry",
			{
				"work_order": self.name,
				"docstatus": 1,
				"purpose": "Material Transfer for Manufacture",
				"is_return": 0,
				"fg_completed_qty": 0,
				"job_card": ("is", "not set"),
			},
		)

	def update_returned_qty(self):
		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")

		query = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.select(
				ste_child.item_code,
				ste_child.original_item,
				fn.Sum(ste_child.transfer_qty).as_("qty"),
			)
			.where(
				(ste.docstatus == 1)
				& (ste.work_order == self.name)
				& (ste.purpose == "Material Transfer for Manufacture")
				& (ste.is_return == 1)
				& (IfNull(ste.job_card, "") == "")
			)
			.groupby(ste_child.item_code)
		)

		data = query.run(as_dict=1) or []
		returned_dict = frappe._dict({d.original_item or d.item_code: d.qty for d in data})

		for row in self.required_items:
			returned_qty = min(flt(returned_dict.get(row.item_code)), flt(row.transferred_qty))
			row.db_set("returned_qty", returned_qty, update_modified=False)

	def update_consumed_qty_for_required_items(self):
		"""
		Update consumed qty from submitted stock entries
		against a work order for each stock item
		"""

		for item in self.required_items:
			consumed_qty = frappe.db.sql(
				"""
				SELECT
					SUM(detail.qty)
				FROM
					`tabStock Entry` entry,
					`tabStock Entry Detail` detail
				WHERE
					entry.work_order = %(name)s
						AND (entry.purpose = "Material Consumption for Manufacture"
							OR entry.purpose = "Manufacture")
						AND entry.docstatus = 1
						AND detail.parent = entry.name
						AND detail.s_warehouse IS NOT null
						AND (detail.original_item = %(item)s
							OR (IFNULL(detail.original_item, '') = '' AND detail.item_code = %(item)s))
				""",
				{"name": self.name, "item": item.item_code},
			)[0][0]

			item.db_set("consumed_qty", flt(consumed_qty), update_modified=False)

	@frappe.whitelist()
	def make_bom(self):
		bom = frappe.new_doc("BOM")
		bom.item = self.production_item
		bom.company = self.company
		bom.currency = get_company_currency(self.company)
		bom.conversion_rate = 1
		bom.quantity = flt(self.produced_qty) or flt(self.qty)

		for d in self.get_consumed_items_for_bom():
			bom.append("items", {"item_code": d.item_code, "qty": d.qty, "source_warehouse": d.s_warehouse})

		if self.operations:
			bom.with_operations = 1
			for row in self.get_bom_operation_rows(bom.quantity):
				bom.append("operations", row)

		bom.set_bom_material_details()
		return bom

	def get_consumed_items_for_bom(self):
		sed = frappe.qb.DocType("Stock Entry Detail")
		se = frappe.qb.DocType("Stock Entry")
		return (
			frappe.qb.from_(sed)
			.inner_join(se)
			.on(se.name == sed.parent)
			.select(sed.item_code, sed.s_warehouse, Sum(sed.transfer_qty).as_("qty"))
			.where(
				se.purpose.isin(["Manufacture", "Material Consumption for Manufacture"])
				& (sed.t_warehouse.isnull() | (sed.t_warehouse == ""))
				& (se.docstatus == 1)
				& (se.work_order == self.name)
			)
			.groupby(sed.item_code, sed.s_warehouse)
			.orderby(Min(sed.idx))
			.run(as_dict=1)
		)

	def get_bom_operation_rows(self, bom_qty):
		source_operations = self.get_source_bom_operations()
		occurrence = {}
		rows = []
		for operation in self.operations:
			key = (operation.bom or self.bom_no, operation.operation)
			idx = occurrence[key] = occurrence.get(key, -1) + 1
			sources = source_operations.get(key, [])
			source = sources[idx] if idx < len(sources) else None
			if source and not source.keeps_own_time:
				source = None

			rows.append(self.get_bom_operation_row(operation, bom_qty, source))

		return rows

	def get_source_bom_operations(self):
		operations = frappe.get_all(
			"BOM Operation",
			filters={"parent": self.bom_no, "parenttype": "BOM"},
			fields=["parent", "operation", "time_in_mins", "fixed_time", "batch_size"],
			order_by="idx",
		)
		batch_based = set(
			frappe.get_all(
				"Operation",
				filters={
					"name": ("in", list({d.operation for d in operations}) or [""]),
					"create_job_card_based_on_batch_size": 1,
				},
				pluck="name",
			)
		)

		source_operations = {}
		for d in operations:
			d.keeps_own_time = cint(d.fixed_time) or (d.operation in batch_based and flt(d.batch_size))
			source_operations.setdefault((d.parent, d.operation), []).append(d)
		return source_operations

	def get_bom_operation_row(self, operation, bom_qty, source=None):
		row = {}
		for fieldname in _BOM_OPERATION_FIELDS_FROM_WORK_ORDER:
			row[fieldname] = operation.get(fieldname)

		if source:
			row.update(
				{
					"time_in_mins": source.time_in_mins,
					"fixed_time": source.fixed_time,
					"batch_size": source.batch_size,
				}
			)
			return row

		if flt(operation.completed_qty) and flt(operation.actual_operation_time):
			time_per_unit = flt(operation.actual_operation_time) / flt(operation.completed_qty)
		else:
			time_per_unit = flt(operation.time_in_mins) / flt(self.qty)

		row["time_in_mins"] = time_per_unit * flt(bom_qty)
		if operation.bom and operation.bom != self.bom_no:
			row["batch_size"] = flt(bom_qty) or 1
		return row

<<<<<<< HEAD
=======
	def calculate_operating_cost(self):
		return OperationsService(self).calculate_operating_cost()

	def set_work_order_operations(self):
		return OperationsService(self).set_work_order_operations()

	def set_operation_warehouses(self):
		return OperationsService(self).set_operation_warehouses()

	def update_operation_status(self, operation_id=None):
		return OperationsService(self).update_operation_status(operation_id)

	def set_actual_dates(self):
		return OperationsService(self).set_actual_dates()

	def create_job_card_from_wo(self):
		return OperationsService(self).create_job_card()

	def update_required_items(self):
		RequiredItemsService(self).update_required_items()
		self.update_subcontracting_inward_order_received_items()

	def update_reserved_qty_for_production(self, items=None):
		return RequiredItemsService(self).update_reserved_qty_for_production(items)

	@frappe.whitelist()
	def get_items_and_operations_from_bom(self):
		return RequiredItemsService(self).get_items_and_operations_from_bom()

	def set_available_qty(self):
		return RequiredItemsService(self).set_available_qty()

	def set_required_items(self, reset_only_qty=False, reset_source_warehouse=False):
		return RequiredItemsService(self).set_required_items(reset_only_qty, reset_source_warehouse)

	def set_details_for_edited_items(self):
		return RequiredItemsService(self).set_details_for_edited_items()

	def set_required_item_amounts(self):
		return RequiredItemsService(self).set_required_item_amounts()

	def update_transferred_qty_for_required_items(self):
		return RequiredItemsService(self).update_transferred_qty_for_required_items()

	def refresh_material_transferred_for_manufacturing(self):
		return RequiredItemsService(self).refresh_material_transferred_for_manufacturing()

	def update_returned_qty(self):
		return RequiredItemsService(self).update_returned_qty()

	def update_consumed_qty_for_required_items(self):
		return RequiredItemsService(self).update_consumed_qty_for_required_items()

	def remove_additional_items(self, stock_entry):
		return RequiredItemsService(self).remove_additional_items(stock_entry)

	def add_additional_items(self, stock_entry):
		return RequiredItemsService(self).add_additional_items(stock_entry)

	def validate_work_order_against_so(self):
		return StatusService(self).validate_work_order_against_so()

	def update_status(self, status=None):
		return StatusService(self).update_status(status)

	def refresh_status(self):
		return StatusService(self).refresh_status()

	def get_status(self, status=None):
		return StatusService(self).get_status(status)

	def update_work_order_qty(self):
		return StatusService(self).update_work_order_qty()

	def update_disassembled_qty(self, qty, is_cancel=False):
		return StatusService(self).update_disassembled_qty(qty, is_cancel)

	def get_transferred_or_manufactured_qty(self, purpose, fieldname):
		return StatusService(self).get_transferred_or_manufactured_qty(purpose, fieldname)

	def set_process_loss_qty(self):
		return StatusService(self).set_process_loss_qty()

	def update_production_plan_status(self):
		return StatusService(self).update_production_plan_status()

	def update_planned_qty(self):
		return StatusService(self).update_planned_qty()

	def set_produced_qty_for_sub_assembly_item(self):
		return StatusService(self).set_produced_qty_for_sub_assembly_item()

	def update_ordered_qty(self):
		return StatusService(self).update_ordered_qty()

	def update_work_order_qty_in_sales_orders(self):
		return StatusService(self).update_work_order_qty_in_sales_orders()

	def update_work_order_qty_in_so(self):
		return StatusService(self).update_work_order_qty_in_so()

	def update_work_order_qty_in_combined_so(self):
		return StatusService(self).update_work_order_qty_in_combined_so()

	def update_completed_qty_in_material_request(self):
		return StatusService(self).update_completed_qty_in_material_request()


def get_work_order_allocated_qty(scio_item_name: str, rm_item_codes: list[str]) -> dict[str, float]:
	"""Qty of each raw material held by the submitted Work Orders of an inward order item: a closed order the qty it used or still holds, any other its required qty or the qty it used if more."""
	work_order = frappe.qb.DocType("Work Order")
	work_order_item = frappe.qb.DocType("Work Order Item")
	used_qty = (
		Case()
		.when(
			work_order_item.transferred_qty > work_order_item.consumed_qty,
			work_order_item.transferred_qty - work_order_item.returned_qty,
		)
		.else_(work_order_item.consumed_qty - work_order_item.returned_qty)
	)
	return dict(
		frappe.qb.from_(work_order_item)
		.join(work_order)
		.on(work_order.name == work_order_item.parent)
		.select(
			work_order_item.item_code,
			Sum(
				Case()
				.when(
					(work_order.status == "Closed") | (used_qty > work_order_item.required_qty),
					used_qty,
				)
				.else_(work_order_item.required_qty)
			),
		)
		.where(
			(work_order.docstatus == 1)
			& (work_order.subcontracting_inward_order_item == scio_item_name)
			& (work_order_item.item_code.isin(rm_item_codes))
		)
		.groupby(work_order_item.item_code)
		.run()
	)

>>>>>>> b457f00 (fix: fetch item details for work order rows added by hand)

@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_bom_operations(doctype, txt, searchfield, start, page_len, filters):
	parent = filters.get("parent")
	parenttype = filters.get("parenttype") or "BOM"
	if not parent or not frappe.db.exists(parenttype, parent):
		return []

	ptype = "select" if frappe.only_has_select_perm(parenttype) else "read"
	frappe.has_permission(parenttype, ptype, doc=parent, throw=True)

	if txt:
		filters["operation"] = ("like", "%%%s%%" % txt)

	return frappe.get_all("BOM Operation", filters=filters, fields=["operation"], as_list=1)


@frappe.whitelist()
def get_item_details(item, project=None, skip_bom_info=False, throw=True):
	frappe.has_permission("Item", "read", doc=item, throw=True)

	res = frappe.db.sql(
		"""
		select stock_uom, description, item_name, allow_alternative_item,
			include_item_in_manufacturing
		from `tabItem`
		where disabled=0
			and (end_of_life is null or end_of_life='0000-00-00' or end_of_life > %s)
			and name=%s
	""",
		(nowdate(), item),
		as_dict=1,
	)

	if not res:
		return {}

	res = res[0]
	if skip_bom_info:
		return res

	filters = {"item": item, "is_default": 1, "docstatus": 1}

	if project:
		filters = {"item": item, "project": project}

	res["bom_no"] = frappe.db.get_value("BOM", filters=filters)

	if not res["bom_no"]:
		variant_of = frappe.db.get_value("Item", item, "variant_of")

		if variant_of:
			res["bom_no"] = frappe.db.get_value("BOM", filters={"item": variant_of, "is_default": 1})

	if not res["bom_no"]:
		if project:
			res = get_item_details(item, throw=throw)
			frappe.msgprint(
				_("Default BOM not found for Item {0} and Project {1}").format(item, project), alert=1
			)
		else:
			msg = _("Default BOM for {0} not found").format(item)
			frappe.msgprint(msg, raise_exception=throw, indicator="yellow", alert=(not throw))

			return res

	bom_data = frappe.db.get_value(
		"BOM",
		res["bom_no"],
		["project", "allow_alternative_item", "transfer_material_against", "item_name"],
		as_dict=1,
	)

	res["project"] = project or bom_data.pop("project")
	res.update(bom_data)
	res.update(check_if_scrap_warehouse_mandatory(res["bom_no"]))

	return res


@frappe.whitelist()
def make_work_order(
	bom_no: str,
	item: str,
	qty: float = 0,
	company: str | None = None,
	project: str | None = None,
	variant_items: str | list | None = None,
	use_multi_level_bom: bool | None = None,
):
	from erpnext import get_default_company

	if not frappe.has_permission("Work Order", "write"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	item_details = get_item_details(item, project)

	# selected BOM already belongs to this variant — keep it
	if frappe.db.get_value("Item", item, "variant_of") and frappe.db.get_value("BOM", bom_no, "item") != item:
		if variant_bom := frappe.db.get_value(
			"BOM",
			{"item": item, "is_default": 1, "docstatus": 1},
		):
			bom_no = variant_bom

	wo_doc = frappe.new_doc("Work Order")
	wo_doc.production_item = item
	wo_doc.company = company or get_default_company()
	wo_doc.update(item_details)
	wo_doc.bom_no = bom_no
	wo_doc.use_multi_level_bom = cint(use_multi_level_bom)

	if flt(qty) > 0:
		wo_doc.qty = flt(qty)
		wo_doc.get_items_and_operations_from_bom()

	if variant_items and not wo_doc.use_multi_level_bom:
		add_variant_item(variant_items, wo_doc, bom_no, "required_items")

	return wo_doc


def add_variant_item(variant_items, wo_doc, bom_no, table_name="items"):
	if isinstance(variant_items, str):
		variant_items = json.loads(variant_items)

	for item in variant_items:
		args = frappe._dict(
			{
				"item_code": item.get("variant_item_code"),
				"source_warehouse": item.get("source_warehouse"),
				"operation": item.get("operation"),
			}
		)

		bom_doc = frappe.get_cached_doc("BOM", bom_no)
		item_data = get_item_details(args.item_code, skip_bom_info=True)
		args.update(item_data)
		args.update(_variant_row_qty(args.item_code, item, item_data.stock_uom))

		args["rate"] = get_raw_material_rate(args, wo_doc, bom_doc)

		if not args.source_warehouse:
			args["source_warehouse"] = get_item_defaults(
				item.get("variant_item_code"), wo_doc.company
			).default_warehouse

		args["amount"] = flt(args.get("required_qty")) * flt(args.get("rate"))

		if table_name != "required_items":
			# bom rows are costed per row uom, work order rows per stock uom
			args["rate"] = flt(args.rate * args.conversion_factor, frappe.get_precision("BOM Item", "rate"))
			wo_doc.append(table_name, args)
			continue

		existing_row = get_template_rm_item(wo_doc, item.get("item_code"))
		if existing_row:
			existing_row.update(args)
		else:
			wo_doc.append(table_name, args)


def _variant_row_qty(item_code, item, stock_uom):
	"""The dialog qty is in the template row's uom; the work order needs the stock qty."""
	uom = item.get("uom") or stock_uom
	conversion_factor = flt(get_conversion_factor(item_code, uom)["conversion_factor"])
	stock_qty = flt(
		flt(item.get("qty")) * conversion_factor, frappe.get_precision("Work Order Item", "required_qty")
	)
	return {
		"qty": flt(item.get("qty")),  # for bom
		"uom": uom,
		"conversion_factor": conversion_factor,
		"stock_qty": stock_qty,
		"required_qty": stock_qty,
	}


def get_raw_material_rate(args, wo_doc, bom_doc):
	"""Rate in company currency, costed the way the BOM costs its raw materials."""
	rate = bom_doc.get_rm_rate(
		{
			"company": wo_doc.company,
			"item_code": args.get("item_code"),
			"qty": args.get("required_qty"),
			"uom": args.get("stock_uom"),
			"stock_uom": args.get("stock_uom"),
			"conversion_factor": 1,
			"source_warehouse": args.get("source_warehouse"),
		},
		notify=False,
	)
	return rate * flt(bom_doc.conversion_rate or 1)


def is_edited_item(row, previous_items, bom_items):
	if row.name in previous_items:
		return previous_items[row.name] != row.item_code
	return not row.rate or row.item_code not in bom_items


def get_template_rm_item(wo_doc, item_code):
	for row in wo_doc.required_items:
		if row.item_code == item_code:
			return row


@frappe.whitelist()
def check_if_scrap_warehouse_mandatory(bom_no):
	res = {"set_scrap_wh_mandatory": False}
	if bom_no:
		bom = frappe.get_doc("BOM", bom_no)

		if len(bom.scrap_items) > 0:
			res["set_scrap_wh_mandatory"] = True

	return res


@frappe.whitelist(methods=["POST"])
def set_work_order_ops(name: str):
	po = frappe.get_doc("Work Order", name)
	po.set_work_order_operations()
	po.save()


def validate_status_change(work_order, status, allowed_statuses):
	if status not in allowed_statuses:
		frappe.throw(_("Work Order status cannot be set to {0}").format(frappe.bold(status)))

	if work_order.docstatus != 1:
		frappe.throw(_("Only a submitted Work Order can be closed, stopped or resumed"))


def qty_against_sales_order(wo, open_qty):
	return Case().when(wo.status == "Closed", wo.produced_qty).else_(open_qty)


@frappe.whitelist()
def make_stock_entry(
	work_order_id: str,
	purpose: str,
	qty: float | None = None,
	target_warehouse: str | None = None,
	source_stock_entry: str | None = None,
):
	work_order = frappe.get_doc("Work Order", work_order_id)
	work_order.check_permission("read")
	if not frappe.db.get_value("Warehouse", work_order.wip_warehouse, "is_group"):
		wip_warehouse = work_order.wip_warehouse
	else:
		wip_warehouse = None

	stock_entry = frappe.new_doc("Stock Entry")
	stock_entry.purpose = purpose
	stock_entry.work_order = work_order_id
	stock_entry.company = work_order.company
	stock_entry.from_bom = 1
	stock_entry.bom_no = work_order.bom_no
	stock_entry.use_multi_level_bom = work_order.use_multi_level_bom
	# accept 0 qty as well
	stock_entry.fg_completed_qty = (
		qty if qty is not None else (flt(work_order.qty) - flt(work_order.produced_qty))
	)

	if work_order.bom_no:
		stock_entry.inspection_required = frappe.db.get_value("BOM", work_order.bom_no, "inspection_required")

	if purpose == "Material Transfer for Manufacture":
		stock_entry.to_warehouse = wip_warehouse
		stock_entry.project = work_order.project
	else:
		stock_entry.from_warehouse = (
			work_order.source_warehouse
			if work_order.skip_transfer and not work_order.from_wip_warehouse
			else wip_warehouse
		)
		stock_entry.to_warehouse = work_order.fg_warehouse
		stock_entry.project = work_order.project

	if purpose == "Disassemble":
		stock_entry.from_warehouse = work_order.fg_warehouse
		stock_entry.to_warehouse = target_warehouse or work_order.source_warehouse
		if source_stock_entry:
			stock_entry.source_stock_entry = source_stock_entry

	stock_entry.set_stock_entry_type()
	stock_entry.get_items()

	if purpose != "Disassemble":
		stock_entry.set_serial_no_batch_for_finished_good()

	return stock_entry.as_dict()


@frappe.whitelist()
def get_disassembly_available_qty(stock_entry_name: str, current_se_name: str | None = None) -> float:
	frappe.has_permission("Stock Entry", "read", doc=stock_entry_name, throw=True)
	se = frappe.db.get_value(
		"Stock Entry", stock_entry_name, ["fg_completed_qty", "process_loss_qty"], as_dict=True
	)
	if not se:
		return 0.0

	filters = {
		"source_stock_entry": stock_entry_name,
		"purpose": "Disassemble",
		"docstatus": 1,
	}

	if current_se_name:
		filters["name"] = ("!=", current_se_name)

	already_disassembled = flt(
		frappe.db.get_value("Stock Entry", filters, "sum(fg_completed_qty)", order_by=None)
	)

	return flt(
		flt(se.fg_completed_qty) - flt(se.process_loss_qty) - already_disassembled,
		frappe.get_precision("Stock Entry", "fg_completed_qty"),
	)


@frappe.whitelist()
def get_default_warehouse():
	doc = frappe.get_cached_doc("Manufacturing Settings")

	return {
		"wip_warehouse": doc.default_wip_warehouse,
		"fg_warehouse": doc.default_fg_warehouse,
		"scrap_warehouse": doc.default_scrap_warehouse,
	}


@frappe.whitelist(methods=["POST"])
def stop_unstop(work_order: str, status: str):
	"""Called from client side on Stop/Unstop event"""

	frappe.has_permission("Work Order", "write", throw=True)

	# the check above is doctype level and never consults User Permissions, so on its own it lets
	# a caller restricted to one company stop another company's orders
	pro_order = frappe.get_doc("Work Order", work_order)
	pro_order.check_permission("write")
	validate_status_change(pro_order, status, ("Stopped", "Resumed"))

	if pro_order.status == "Closed":
		frappe.throw(_("Closed Work Order can not be stopped or Re-opened"))

	pro_order.update_status(status)
	pro_order.update_planned_qty()
	frappe.msgprint(_("Work Order has been {0}").format(status))
	pro_order.notify_update()

	return pro_order.status


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def query_sales_order(doctype, txt, searchfield, start, page_len, filters) -> list[str]:
	return frappe.get_list(
		"Sales Order",
		fields=["name"],
		filters=[
			["Sales Order", "docstatus", "=", 1],
		],
		or_filters=[
			["Sales Order Item", "item_code", "=", filters.get("production_item")],
			["Packed Item", "item_code", "=", filters.get("production_item")],
		],
		as_list=True,
		distinct=True,
	)


@frappe.whitelist()
def make_job_card(work_order, operations):
	if isinstance(operations, str):
		operations = json.loads(operations)

	work_order = frappe.get_doc("Work Order", work_order)
	for row in operations:
		row = frappe._dict(row)
		validate_operation_data(row)
		qty = row.get("qty")
		while qty > 0:
			qty = split_qty_based_on_batch_size(work_order, row, qty)
			if row.job_card_qty > 0:
				create_job_card(work_order, row, auto_create=True)


@frappe.whitelist(methods=["POST"])
def close_work_order(work_order: str, status: str):
	frappe.has_permission("Work Order", "write", throw=True)

	# doctype level above, record level here — see stop_unstop()
	work_order = frappe.get_doc("Work Order", work_order)
	work_order.check_permission("write")
	validate_status_change(work_order, status, ("Closed",))
	if work_order.get("operations"):
		job_cards = frappe.get_list(
			"Job Card",
			filters={"work_order": work_order.name, "status": "Work In Progress", "docstatus": 1},
			pluck="name",
		)

		if job_cards:
			job_cards = ", ".join(job_cards)
			frappe.throw(
				_("Can not close Work Order. Since {0} Job Cards are in Work In Progress state.").format(
					job_cards
				)
			)

	work_order.update_status(status)
	work_order.on_close_or_cancel()
	frappe.msgprint(_("Work Order has been {0}").format(status))
	work_order.notify_update()
	return work_order.status


def get_upstream_process_loss(work_order, operation=None):
	"""Loss before an operation, or before finished goods when no operation is supplied."""
	if work_order.get("track_semi_finished_goods"):
		return 0

	process_loss_qty = 0
	available_qty = None
	for sequence_id, rows in groupby(
		sorted(work_order.get("operations") or [], key=lambda row: cint(row.sequence_id)),
		key=lambda row: cint(row.sequence_id),
	):
		if operation is not None and sequence_id >= cint(operation.get("sequence_id")):
			break

		rows = list(rows)
		# Cap new loss at the previous output; legacy cards can repeat upstream loss.
		process_loss_qty += max(
			(
				flt(row.process_loss_qty)
				if available_qty is None
				else min(flt(row.process_loss_qty), max(available_qty - flt(row.completed_qty), 0))
			)
			for row in rows
		)
		available_qty = min(flt(row.completed_qty) for row in rows)

	return flt(process_loss_qty)


def get_operation_target_qty(work_order, operation):
	"""Operation qty less the process loss booked before it."""
	return flt(
		flt(work_order.get("qty")) - get_upstream_process_loss(work_order, operation),
		operation.precision("completed_qty"),
	)


def split_qty_based_on_batch_size(wo_doc, row, qty):
	if not cint(frappe.db.get_value("Operation", row.operation, "create_job_card_based_on_batch_size")):
		row.batch_size = row.get("qty") or wo_doc.qty

	row.job_card_qty = row.batch_size
	if row.batch_size and qty >= row.batch_size:
		qty -= row.batch_size
	elif qty > 0:
		row.job_card_qty = qty
		qty = 0

	get_serial_nos_for_job_card(row, wo_doc)

	return qty


def get_serial_nos_for_job_card(row, wo_doc):
	if not wo_doc.has_serial_no:
		return

	serial_nos = get_serial_nos_for_work_order(wo_doc.name, wo_doc.production_item)
	used_serial_nos = []
	for d in frappe.get_all(
		"Job Card",
		fields=["serial_no"],
		filters={"docstatus": ("<", 2), "work_order": wo_doc.name, "operation_id": row.name},
	):
		used_serial_nos.extend(get_serial_nos(d.serial_no))

	serial_nos = sorted(list(set(serial_nos) - set(used_serial_nos)))
	row.serial_no = "\n".join(serial_nos[0 : cint(row.job_card_qty)])


def get_serial_nos_for_work_order(work_order, production_item):
	serial_nos = []
	for d in frappe.get_all(
		"Serial No",
		fields=["name"],
		filters={
			"work_order": work_order,
			"item_code": production_item,
		},
	):
		serial_nos.append(d.name)

	return serial_nos


def validate_operation_data(row):
	if flt(row.get("qty")) <= 0:
		frappe.throw(
			_("Quantity to Manufacture can not be zero for the operation {0}").format(
				frappe.bold(row.get("operation"))
			)
		)

	if flt(row.get("qty")) > flt(row.get("pending_qty")):
		frappe.throw(
			_("For operation {0}: Quantity ({1}) can not be greter than pending quantity({2})").format(
				frappe.bold(row.get("operation")),
				frappe.bold(row.get("qty")),
				frappe.bold(row.get("pending_qty")),
			)
		)


def create_job_card(work_order, row, enable_capacity_planning=False, auto_create=False):
	doc = frappe.new_doc("Job Card")
	doc.update(
		{
			"work_order": work_order.name,
			"workstation_type": row.get("workstation_type"),
			"operation": row.get("operation"),
			"workstation": row.get("workstation"),
			"posting_date": nowdate(),
			"for_quantity": row.job_card_qty or work_order.get("qty", 0),
			"operation_id": row.get("name"),
			"bom_no": row.get("bom") or work_order.bom_no,
			"project": work_order.project,
			"company": work_order.company,
			"sequence_id": row.get("sequence_id"),
			"wip_warehouse": work_order.wip_warehouse or row.get("wip_warehouse")
			if not work_order.skip_transfer or work_order.from_wip_warehouse
			else work_order.source_warehouse or row.get("source_warehouse"),
			"hour_rate": row.get("hour_rate"),
			"serial_no": row.get("serial_no"),
		}
	)

	if work_order.transfer_material_against == "Job Card" and not work_order.skip_transfer:
		doc.get_required_items()

	if auto_create:
		doc.flags.ignore_mandatory = True
		if enable_capacity_planning:
			doc.schedule_time_logs(row)

		doc.insert()
		frappe.msgprint(_("Job card {0} created").format(get_link_to_form("Job Card", doc.name)), alert=True)

	if enable_capacity_planning:
		# automatically added scheduling rows shouldn't change status to WIP
		doc.db_set("status", "Open")

	return doc


def get_work_order_operation_data(work_order, operation, workstation):
	for d in work_order.operations:
		if d.operation == operation and d.workstation == workstation:
			return d


@frappe.whitelist()
def create_pick_list(source_name, target_doc=None, for_qty=None):
	for_qty = for_qty or json.loads(target_doc).get("for_qty")
	max_finished_goods_qty = frappe.db.get_value("Work Order", source_name, "qty")

	def update_item_quantity(source, target, source_parent):
		pending_to_issue = flt(source.required_qty) - flt(source.transferred_qty)
		desire_to_transfer = flt(source.required_qty) / max_finished_goods_qty * flt(for_qty)

		qty = 0
		if desire_to_transfer <= pending_to_issue:
			qty = desire_to_transfer
		elif pending_to_issue > 0:
			qty = pending_to_issue

		if qty:
			target.qty = qty
			target.stock_qty = qty
			target.uom = frappe.get_value("Item", source.item_code, "stock_uom")
			target.stock_uom = target.uom
			target.conversion_factor = 1
		else:
			target.delete()

	doc = get_mapped_doc(
		"Work Order",
		source_name,
		{
			"Work Order": {"doctype": "Pick List", "validation": {"docstatus": ["=", 1]}},
			"Work Order Item": {
				"doctype": "Pick List Item",
				"postprocess": update_item_quantity,
				"condition": lambda doc: abs(doc.transferred_qty) < abs(doc.required_qty),
			},
		},
		target_doc,
	)

	doc.purpose = "Material Transfer for Manufacture"
	doc.for_qty = for_qty

	doc.set_item_locations()

	return doc


def get_reserved_qty_for_production(
	item_code: str,
	warehouse: str,
	non_completed_production_plans: list | None = None,
	check_production_plan: bool = False,
) -> float:
	"""Get total reserved quantity for any item in specified warehouse"""
	wo = frappe.qb.DocType("Work Order")
	wo_item = frappe.qb.DocType("Work Order Item")

	if check_production_plan:
		qty_field = wo_item.required_qty
	else:
		qty_field = Case()
		qty_field = qty_field.when(
			((wo.skip_transfer == 0) & (wo_item.transferred_qty > wo_item.required_qty)), 0.0
		)
		qty_field = qty_field.when(wo.skip_transfer == 0, wo_item.required_qty - wo_item.transferred_qty)
		qty_field = qty_field.when(wo_item.consumed_qty > wo_item.required_qty, 0.0)
		qty_field = qty_field.else_(wo_item.required_qty - wo_item.consumed_qty)

	query = (
		frappe.qb.from_(wo)
		.from_(wo_item)
		.select(Sum(qty_field))
		.where(
			(wo_item.item_code == item_code)
			& (wo_item.parent == wo.name)
			& (wo.docstatus == 1)
			& (wo_item.source_warehouse == warehouse)
		)
	)

	if check_production_plan:
		query = query.where(wo.production_plan.isnotnull())
	else:
		query = query.where(
			(wo.status.notin(["Stopped", "Completed", "Closed"]))
			& (
				(wo_item.required_qty > wo_item.transferred_qty)
				| (wo_item.required_qty > wo_item.consumed_qty)
			)
		)

	if non_completed_production_plans:
		query = query.where(wo.production_plan.isin(non_completed_production_plans))

	return query.run()[0][0] or 0.0


@frappe.whitelist()
def make_stock_return_entry(work_order):
	from erpnext.stock.doctype.stock_entry.stock_entry import get_available_materials

	wo_doc = frappe.get_doc("Work Order", work_order)
	wo_doc.check_permission("read")
	non_consumed_items = get_available_materials(work_order)
	if not non_consumed_items:
		return

	stock_entry = frappe.new_doc("Stock Entry")
	stock_entry.company = wo_doc.company
	stock_entry.from_bom = 1
	stock_entry.is_return = 1
	stock_entry.work_order = work_order
	stock_entry.purpose = "Material Transfer for Manufacture"
	stock_entry.bom_no = wo_doc.bom_no
	stock_entry.add_transfered_raw_materials_in_items()
	stock_entry.set_stock_entry_type()

	return stock_entry


@frappe.request_cache
def get_hour_rate(workstation):
	return frappe.get_cached_value("Workstation", workstation, "hour_rate") or 0.0
