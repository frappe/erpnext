# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
import math
from collections import defaultdict
from functools import partial
from itertools import groupby

import frappe
from dateutil.relativedelta import relativedelta
from frappe import _
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder import Case, CustomFunction, Order
from frappe.query_builder.functions import Coalesce, CombineDatetime, Count, IfNull, Max, Min, Sum
from frappe.utils import (
	cint,
	date_diff,
	flt,
	get_datetime,
	get_link_to_form,
	getdate,
	now,
	nowdate,
	parse_json,
	time_diff_in_hours,
)
from pypika import functions as fn
from pypika.terms import ExistsCriterion

from erpnext import get_company_currency, require_permission
from erpnext.buying.utils import check_on_hold_or_closed_status
from erpnext.manufacturing.doctype.bom.bom import (
	get_bom_items_as_dict,
	validate_production_bom,
)
from erpnext.manufacturing.doctype.manufacturing_settings.manufacturing_settings import (
	get_capacity_planning_days,
	get_mins_between_operations,
)
from erpnext.manufacturing.doctype.production_plan.work_order_quantities import (
	ProductionPlanWorkOrderQuantities,
)
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.stock.doctype.batch.batch import make_batch
from erpnext.stock.doctype.item.item import get_item_defaults, validate_end_of_life
from erpnext.stock.doctype.packed_item.packed_item import get_delivered_qty_of_packed_items
from erpnext.stock.doctype.serial_no.serial_no import get_available_serial_nos, get_serial_nos
from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
	StockReservation,
	clear_reserve_stock_if_disabled,
	get_sre_reserved_qty_details_for_voucher,
	has_reserved_stock,
)
from erpnext.stock.get_item_details import get_conversion_factor
from erpnext.stock.stock_balance import get_planned_qty, update_bin_qty
from erpnext.stock.utils import get_bin, get_latest_stock_qty_for_items, validate_warehouse_company
from erpnext.utilities.transaction_base import validate_uom_is_integer

CONSUMPTION_PURPOSES = ("Manufacture", "Material Consumption for Manufacture")
_SO_FIELDS = [
	"item_code",
	"name",
	"stock_qty",
	"stock_reserved_qty",
	"warehouse",
	"parent as voucher_no",
	"parenttype as voucher_type",
	"delivered_qty",
	"conversion_factor",
]
_PACKED_ITEM_FIELDS = [
	"item_code",
	"name",
	"qty",
	"warehouse",
	"parent as voucher_no",
	"parenttype as voucher_type",
]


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
	"quality_inspection_required",
)


class WorkOrder(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.manufacturing.doctype.work_order_additional_item.work_order_additional_item import (
			WorkOrderAdditionalItem,
		)
		from erpnext.manufacturing.doctype.work_order_item.work_order_item import WorkOrderItem
		from erpnext.manufacturing.doctype.work_order_operation.work_order_operation import WorkOrderOperation

		actual_end_date: DF.Datetime | None
		actual_operating_cost: DF.Currency
		actual_start_date: DF.Datetime | None
		additional_operating_cost: DF.Currency
		additional_transferred_qty: DF.Float
		allow_alternative_item: DF.Check
		amended_from: DF.Link | None
		batch_size: DF.Float
		bom_no: DF.Link
		company: DF.Link
		complete_work_order_based_on: DF.Literal["Manufactured Qty + Process Loss Qty", "Manufactured Qty"]
		corrective_operation_cost: DF.Currency
		description: DF.SmallText | None
		disassembled_qty: DF.Float
		expected_delivery_date: DF.Date | None
		fg_warehouse: DF.Link | None
		from_wip_warehouse: DF.Check
		has_batch_no: DF.Check
		has_serial_no: DF.Check
		image: DF.AttachImage | None
		item_name: DF.Data | None
		lead_time: DF.Float
		material_request: DF.Link | None
		material_request_item: DF.Data | None
		material_transferred_for_manufacturing: DF.Float
		max_producible_qty: DF.Float
		mps: DF.Link | None
		naming_series: DF.Literal["MFG-WO-.YYYY.-"]
		non_stock_items: DF.Table[WorkOrderAdditionalItem]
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
		reserve_stock: DF.Check
		sales_order: DF.Link | None
		sales_order_item: DF.Data | None
		scrap_warehouse: DF.Link | None
		secondary_items: DF.Table[WorkOrderAdditionalItem]
		skip_semi_finished_goods: DF.Check
		skip_transfer: DF.Check
		source_warehouse: DF.Link | None
		status: DF.Literal[
			"",
			"Draft",
			"Submitted",
			"Not Started",
			"In Process",
			"Stock Reserved",
			"Stock Partially Reserved",
			"Completed",
			"Stopped",
			"Closed",
			"Cancelled",
		]
		stock_uom: DF.Link | None
		subcontracting_inward_order: DF.Link | None
		subcontracting_inward_order_item: DF.Data | None
		total_operating_cost: DF.Currency
		track_semi_finished_goods: DF.Check
		transfer_material_against: DF.Literal["", "Work Order", "Job Card"]
		update_consumed_material_cost_in_project: DF.Check
		use_multi_level_bom: DF.Check
		wip_warehouse: DF.Link | None
	# end: auto-generated types

	@property
	def is_process_manufacturing(self) -> bool:
		return bool(self.track_semi_finished_goods) and self.bom_no in get_process_manufacturing_boms(
			[self.bom_no]
		)

	def onload(self):
		ms = frappe.get_doc("Manufacturing Settings")
		self.set_onload("allow_editing_items", ms.allow_editing_of_items_and_quantities_in_work_order)
		self.set_onload("material_consumption", ms.material_consumption)
		self.set_onload("backflush_raw_materials_based_on", ms.backflush_raw_materials_based_on)
		self.set_onload("overproduction_percentage", ms.overproduction_percentage_for_work_order)
		self.set_onload("transfer_extra_materials_percentage", ms.transfer_extra_materials_percentage)
		self.set_onload("show_create_job_card_button", self.show_create_job_card_button())
		self.set_onload(
			"operation_target_qty", {d.name: get_operation_target_qty(self, d) for d in self.operations}
		)
		self.set_onload("upstream_process_loss", get_upstream_process_loss(self))
		self.set_onload("is_process_manufacturing", self.is_process_manufacturing)
		self.set_onload(
			"enable_stock_reservation",
			frappe.db.get_single_value("Stock Settings", "enable_stock_reservation"),
		)

		if self.bom_no:
			if based_on := frappe.get_cached_value("BOM", self.bom_no, "backflush_based_on"):
				self.set_onload("backflush_raw_materials_based_on", based_on)

	@property
	def target_qty(self):
		if self.complete_work_order_based_on == "Manufactured Qty":
			return flt(self.qty) + flt(self.process_loss_qty)
		return flt(self.qty)

	def get_required_qty_for_target(self, required_qty, stock_uom=None):
		"""Required qty of a row for the target qty, rounded up for a whole number UOM."""
		from erpnext.stock.doctype.stock_entry.stock_entry import ceil_qty_if_uom_has_whole_number

		extra_qty = self.target_qty - flt(self.qty)
		if not extra_qty:
			return flt(required_qty)

		return ceil_qty_if_uom_has_whole_number(
			flt(required_qty) + flt(required_qty) * extra_qty / flt(self.qty), stock_uom
		)

	@property
	def secondary_items(self):
		parent = frappe.qb.DocType("Stock Entry")
		child = frappe.qb.DocType("Stock Entry Detail")
		secondary_items_generated = (
			frappe.qb.from_(parent)
			.join(child)
			.on(parent.name == child.parent)
			.where(
				(parent.work_order == self.name)
				& (parent.docstatus == 1)
				& ((child.secondary_item_type != "") | (Coalesce(child.valuation_type, "") != ""))
			)
			.select(
				child.item_code,
				Coalesce(child.secondary_item_type, "Scrap (Legacy)").as_("secondary_item_type"),
				child.qty,
				child.uom,
				child.amount,
			)
			.run(as_dict=True)
		)
		if secondary_items_generated:
			self.set_onload("secondary_items_generated", True)
			return secondary_items_generated
		else:
			secondary_items = frappe.get_query(
				"BOM",
				filters={"name": self.bom_no},
				fields=[
					"secondary_items.item_code",
					"secondary_items.secondary_item_type",
					"secondary_items.qty",
					"secondary_items.uom",
					"secondary_items.base_cost as amount",
					"quantity as bom_qty",
				],
			).run(as_dict=True)
			secondary_items = [item for item in secondary_items if item.item_code]
			precision = frappe.get_precision("Work Order Additional Item", "amount")
			for item in secondary_items:
				item["qty"] = (item.qty / item.bom_qty) * self.qty
				item["amount"] = flt(flt(item.amount) * self.qty / item.bom_qty, precision)
			return secondary_items

	@property
	def uses_wip_warehouse(self):
		return bool(not self.skip_transfer or self.from_wip_warehouse)

	@property
	def non_stock_items(self):
		non_stock_items = frappe.get_query(
			"BOM",
			filters={"name": self.bom_no, "items.is_stock_item": 0, "items.is_phantom_item": 0},
			fields=[
				"items.item_code",
				"items.qty",
				"items.uom",
				"items.base_rate as rate",
				"items.base_amount as amount",
				"quantity as bom_qty",
			],
		).run(as_dict=True)
		for item in non_stock_items:
			item["qty"] = (item.qty / item.bom_qty) * self.qty
			item["amount"] = item.rate * item["qty"]
		return non_stock_items

	def show_create_job_card_button(self):
		jc_doctype = frappe.qb.DocType("Job Card")
		query = (
			frappe.qb.from_(jc_doctype)
			.select(jc_doctype.operation_id, Sum(jc_doctype.for_quantity - IfNull(jc_doctype.pending_qty, 0)))
			.where((jc_doctype.docstatus < 2) & (jc_doctype.work_order == self.name))
			.groupby(jc_doctype.operation_id)
		)

		operation_details = query.run(as_list=1)
		operation_details = frappe._dict(operation_details)

		for d in self.operations:
			job_card_qty = flt(
				get_operation_target_qty(self, d) - flt(operation_details.get(d.name)),
				d.precision("completed_qty"),
			)
			if job_card_qty > 0:
				return True

		return False

	def on_discard(self):
		self.db_set("status", "Cancelled")

	def before_insert(self):
		self.enable_reserve_stock_for_produced_serial_no()

	def validate(self):
		self.validate_production_item()
		if self.bom_no:
			validate_production_bom(self.production_item, self.bom_no)

		if not self.subcontracting_inward_order:
			self.validate_sales_order()

		self.set_default_warehouse()
		self.set_operation_warehouses()
		self.validate_warehouse_belongs_to_company()
		self.check_wip_warehouse_skip()
		self.reset_use_multi_level_bom()
		self.calculate_operating_cost()
		self.validate_qty()
		self.validate_transfer_against()
		self.validate_operations()
		self.set_complete_work_order_based_on()
		self.status = self.get_status()
		self.validate_workstation_type()
		self.clear_reserve_stock_if_disabled()
		self.set_reserve_stock()
		self.validate_fg_warehouse_for_reservation()
		self.validate_dates()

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
		self.enable_auto_reserve_stock()
		self.validate_operations_sequence()
		self.validate_subcontracting_inward_order()

	def validate_dates(self):
		if self.planned_start_date and self.planned_end_date:
			if get_datetime(self.planned_end_date) < get_datetime(self.planned_start_date):
				frappe.throw(_("Planned End Date cannot be before Planned Start Date"))

		if self.actual_start_date and self.actual_end_date:
			if self.actual_end_date < self.actual_start_date:
				frappe.throw(_("Actual End Date cannot be before Actual Start Date"))

	def validate_fg_warehouse_for_reservation(self):
		if (
			self.reserve_stock
			and self.sales_order
			and not self.subcontracting_inward_order
			and not self.production_plan_sub_assembly_item
		):
			so_items, packed_items = self.get_sales_order_rows(["warehouse"], ["warehouse"])
			warehouses = [d.warehouse for d in so_items + packed_items if d.warehouse]

			if warehouses and self.fg_warehouse not in warehouses:
				frappe.throw(
					_("Warehouse {0} is not allowed for Sales Order {1}, it should be {2}").format(
						self.fg_warehouse, self.sales_order, warehouses[0]
					),
					title=_("Target Warehouse Reservation Error"),
				)

	def enable_reserve_stock_for_produced_serial_no(self):
		"""Reserve the produced serial nos for a Sales Order Item with ensure delivery by serial no."""

		if self.reserve_stock or not self.sales_order_item:
			return

		if not frappe.db.get_single_value("Stock Settings", "enable_stock_reservation"):
			return

		if frappe.db.get_value(
			"Sales Order Item", self.sales_order_item, "ensure_delivery_based_on_produced_serial_no"
		):
			self.reserve_stock = 1

	def clear_reserve_stock_if_disabled(self):
		"""Subcontracting Inward Work Orders always reserve the customer's materials."""
		if not self.subcontracting_inward_order:
			clear_reserve_stock_if_disabled(self)

	def set_reserve_stock(self):
		for row in self.required_items:
			row.reserve_stock = self.reserve_stock

	def enable_auto_reserve_stock(self):
		if self.is_new() and frappe.db.get_single_value("Stock Settings", "auto_reserve_stock"):
			self.reserve_stock = 1

	def before_save(self):
		self.set_skip_transfer_for_operations()

	def set_skip_transfer_for_operations(self):
		if not self.track_semi_finished_goods:
			return

		for op in self.operations:
			op.skip_material_transfer = self.skip_transfer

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

	def validate_subcontracting_inward_order(self):
		if scio := self.subcontracting_inward_order:
			if self.source_warehouse != (
				rm_receipt_warehouse := frappe.get_cached_value(
					"Subcontracting Inward Order",
					scio,
					"customer_warehouse",
				)
			):
				frappe.throw(
					_(
						"Source Warehouse {0} must be same as Customer Warehouse {1} in the Subcontracting Inward Order."
					).format(
						get_link_to_form("Warehouse", self.source_warehouse),
						get_link_to_form("Warehouse", rm_receipt_warehouse),
					)
				)

			if self.fg_warehouse != (
				delivery_warehouse := frappe.get_cached_value(
					"Subcontracting Inward Order Item",
					self.subcontracting_inward_order_item,
					"delivery_warehouse",
				)
			):
				frappe.throw(
					_(
						"Target Warehouse {0} must be same as Delivery Warehouse {1} in the Subcontracting Inward Order Item."
					).format(
						get_link_to_form("Warehouse", self.fg_warehouse),
						get_link_to_form(
							"Warehouse",
							delivery_warehouse,
						),
					)
				)

			possible_customer_provided_items = frappe.get_all(
				"Subcontracting Inward Order Received Item",
				{
					"reference_name": self.subcontracting_inward_order_item,
					"is_customer_provided_item": 1,
					"docstatus": 1,
				},
				["rm_item_code", "received_qty", "returned_qty", "work_order_qty"],
			)
			item_codes = []
			for item in self.required_items:
				if item.is_customer_provided_item:
					if item.source_warehouse != self.source_warehouse:
						frappe.throw(
							_(
								"Row #{0}: Source Warehouse {1} for item {2} must be same as Source Warehouse {3} in the Work Order."
							).format(
								item.idx,
								get_link_to_form("Warehouse", item.source_warehouse),
								get_link_to_form("Item", item.item_code),
								get_link_to_form("Warehouse", self.source_warehouse),
							)
						)
					elif item.item_code in item_codes:
						frappe.throw(
							_("Row #{0}: Customer Provided Item {1} cannot be added multiple times.").format(
								item.idx,
								get_link_to_form("Item", item.item_code),
							)
						)
					else:
						row = next(
							(i for i in possible_customer_provided_items if i.rm_item_code == item.item_code),
							None,
						)
						if row:
							if item.required_qty > row.received_qty - row.returned_qty - row.work_order_qty:
								frappe.throw(
									_(
										"Row #{0}: Customer Provided Item {1} has insufficient quantity in the Subcontracting Inward Order. Available quantity is {2}."
									).format(
										item.idx,
										get_link_to_form("Item", item.item_code),
										frappe.bold(row.received_qty - row.returned_qty - row.work_order_qty),
									)
								)
							else:
								item_codes.append(item.item_code)
						else:
							frappe.throw(
								_(
									"Row #{0}: Customer Provided Item {1} does not exist in the Required Items table linked to the Subcontracting Inward Order."
								).format(
									item.idx,
									get_link_to_form("Item", item.item_code),
								)
							)
				elif frappe.get_cached_value("Warehouse", item.source_warehouse, "customer"):
					frappe.throw(
						_(
							"Row #{0}: Source Warehouse {1} for item {2} cannot be a customer warehouse."
						).format(
							item.idx,
							get_link_to_form("Warehouse", item.source_warehouse),
							get_link_to_form("Item", item.item_code),
						)
					)

	def set_warehouses(self):
		for row in self.required_items:
			if not row.source_warehouse:
				row.source_warehouse = self.source_warehouse

	def reset_use_multi_level_bom(self):
		previous = None if self.is_new() else self.get_doc_before_save()
		self.sync_operations_with_bom(previous)

	def sync_operations_with_bom(self, previous):
		if previous is None:
			# never filled from the BOM, as the API and reports can leave it; the form fills both tables
			if not self.operations and not self.required_items:
				self.set_work_order_operations()
			return

		if previous.bom_no != self.bom_no or previous.use_multi_level_bom != self.use_multi_level_bom:
			self.get_items_and_operations_from_bom()
		elif flt(previous.qty) != flt(self.qty) and flt(previous.qty):
			self.scale_saved_operation_time(previous)
			self.scale_saved_output_qty(previous)

	def scale_saved_output_qty(self, previous):
		saved_rows = {row.name: row for row in previous.get("operations")}
		for d in self.get("operations"):
			saved = saved_rows.get(d.name)
			if saved and flt(saved.output_qty) and flt(saved.output_qty) == flt(d.output_qty):
				output_qty = flt(saved.output_qty) * flt(self.qty) / flt(previous.qty)
				d.output_qty = flt(output_qty, d.precision("output_qty"))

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
			check_on_hold_or_closed_status("Sales Order", self.sales_order)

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

	def set_default_warehouse(self):
		if not self.wip_warehouse and not self.skip_transfer:
			self.wip_warehouse = frappe.get_cached_value("Company", self.company, "default_wip_warehouse")
		if not self.fg_warehouse:
			self.fg_warehouse = self.get_default_fg_warehouse()
		self.set_default_source_warehouse()
		if not self.scrap_warehouse:
			self.scrap_warehouse = frappe.get_cached_value("Company", self.company, "default_scrap_warehouse")

	def set_default_source_warehouse(self):
		if not self.source_warehouse or self.has_bom_changed_without_source_warehouse():
			self.source_warehouse = self.get_bom_warehouse("default_source_warehouse")

	def has_bom_changed_without_source_warehouse(self):
		previous = self.get_doc_before_save()
		return bool(
			previous
			and not self.subcontracting_inward_order
			and previous.bom_no != self.bom_no
			and previous.source_warehouse == self.source_warehouse
		)

	def get_default_fg_warehouse(self):
		return (
			self.get_bom_warehouse("default_target_warehouse")
			or frappe.get_cached_value("Company", self.company, "default_fg_warehouse")
			or self.get_production_item_warehouse()
		)

	def get_bom_warehouse(self, fieldname):
		warehouse = self.bom_no and frappe.get_cached_value("BOM", self.bom_no, fieldname)
		if warehouse and frappe.get_cached_value("Warehouse", warehouse, "company") == self.company:
			return warehouse

	def get_production_item_warehouse(self):
		if not self.production_item:
			return None

		return get_item_defaults(self.production_item, self.company).get(
			"default_warehouse"
		) or get_item_group_defaults(self.production_item, self.company).get("default_warehouse")

	def check_wip_warehouse_skip(self):
		if not self.uses_wip_warehouse:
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

	def set_operation_cost(self, d, job_card_costs):
		if d.workstation and (not d.hour_rate or self.has_stale_hour_rate(d)):
			d.hour_rate = get_hour_rate(d.workstation)

		d.planned_operating_cost = flt(
			flt(d.hour_rate) * (flt(d.time_in_mins) / 60.0), d.precision("planned_operating_cost")
		)
		actual_cost = job_card_costs.get(d.name)
		if actual_cost is None:
			actual_cost = flt(d.hour_rate) * (flt(d.actual_operation_time) / 60.0)
		d.actual_operating_cost = flt(actual_cost, d.precision("actual_operating_cost"))

	def has_stale_hour_rate(self, row):
		"""Workstation changed but the hour rate did not, e.g. through the API."""
		before = self.get_doc_before_save()
		previous = before and before.get("operations", {"name": row.name})
		return bool(previous) and (
			previous[0].workstation != row.workstation and flt(previous[0].hour_rate) == flt(row.hour_rate)
		)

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
		from erpnext.manufacturing.doctype.production_plan.production_plan import (
			get_qty_before_process_loss,
		)

		# already ordered qty; sub-assembly Work Orders make input for the parent assembly, not the qty sold
		wo = frappe.qb.DocType("Work Order")
		plan_item = frappe.qb.DocType("Production Plan Item")
		ordered_qty_against_so = (
			frappe.qb.from_(wo)
			.left_join(plan_item)
			.on(plan_item.name == wo.production_plan_item)
			.select(Sum(qty_against_sales_order(wo, plan_item)))
			.where(
				(wo.production_item == self.production_item)
				& (wo.sales_order == self.sales_order)
				& (wo.docstatus == 1)
				& (wo.name != self.name)
				& (IfNull(wo.production_plan_sub_assembly_item, "") == "")
			)
		).run()[0][0]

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

		max_qty = get_qty_before_process_loss(
			so_qty + (allowance_percentage / 100 * so_qty) - flt(ordered_qty_against_so),
			self._planned_process_loss_percentage(),
			self.stock_uom,
		)
		precision = self.precision("qty")
		if flt(self.qty, precision) > flt(max_qty, precision):
			frappe.throw(
				_("Cannot produce more Item {0} than Sales Order quantity {1} {2}").format(
					get_link_to_form("Item", self.production_item),
					frappe.bold(so_qty),
					frappe.bold(frappe.get_value("Item", self.production_item, "stock_uom")),
				),
				OverProductionError,
			)

	def _planned_process_loss_percentage(self):
		if not self.production_plan_item:
			return 0
		return frappe.db.get_value(
			"Production Plan Item", self.production_plan_item, "process_loss_percentage"
		)

	def update_status(self, status=None):
		"""Update status of work order if unknown"""
		if self.docstatus == 1:
			# Refresh material_transferred_for_manufacturing before deciding status so pick-list-
			# driven transfers (where this qty is derived from item transfers, not fg_completed_qty)
			# are reflected immediately, instead of only after the next status update call.
			self.refresh_material_transferred_for_manufacturing()

		if self.status != "Closed":
			if status not in ["Stopped", "Closed"]:
				status = self.get_status(status)

			if status != self.status:
				self.db_set("status", status)

		self.update_required_items()
		if self.reserve_stock and self.docstatus == 1:
			self.reload()
			self.refresh_status()

		return status or self.status

	def get_status(self, status=None):
		"""Return the status based on stock entries against this work order"""
		if not status:
			status = self.status

		if self.docstatus == 1 and status == "Closed":
			return status

		if self.docstatus == 0:
			status = "Draft"
		elif self.docstatus == 1:
			if status not in ["Closed", "Stopped"]:
				status = "Not Started"
				if (
					flt(self.material_transferred_for_manufacturing) > 0
					or self._has_transferred_material()
					or self._has_consumed_material()
				):
					status = "In Process"

				precision = frappe.get_precision("Work Order", "produced_qty")
				total_qty = flt(self.produced_qty, precision) + flt(self.process_loss_qty, precision)
				if flt(total_qty, precision) >= flt(self.target_qty, precision):
					status = "Completed"
		else:
			status = "Cancelled"

		if self.skip_transfer and self.produced_qty:
			precision = frappe.get_precision("Work Order", "produced_qty")
			total_qty = flt(self.produced_qty, precision) + flt(self.process_loss_qty, precision)
			if flt(self.target_qty, precision) > flt(total_qty, precision):
				status = "In Process"

		if status != "Completed":
			if not all(d.status == "Pending" for d in self.operations):
				status = "In Process"

		if status == "Not Started" and self.reserve_stock:
			if any(row.stock_reserved_qty or row.subcontracted_qty for row in self.required_items):
				if any(self.get_unreserved_qty(row) > 0 for row in self.required_items):
					status = "Stock Partially Reserved"
				else:
					status = "Stock Reserved"

		return status

	def refresh_status(self):
		"""Save the computed status if it changed, unless the order is Stopped or Closed or another transaction changed its status."""
		status = self.get_status()
		if status == self.status:
			return

		saved_status = frappe.db.get_value("Work Order", self.name, "status", for_update=True)
		if saved_status == self.status and saved_status not in ("Stopped", "Closed"):
			self.db_set("status", status)

	@staticmethod
	def get_unreserved_qty(row):
		# a Subcontracting Order reserves and sends what it took over
		return flt(
			row.required_qty - row.subcontracted_qty - row.stock_reserved_qty, row.precision("required_qty")
		)

	def _has_transferred_material(self):
		"""True if any raw material transferred against this work order via a pick list or a
		material request is still, net of returns, in WIP (these leave
		material_transferred_for_manufacturing at 0 via the min-fraction rule)."""
		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")
		mr_ste = frappe.qb.DocType("Stock Entry")
		mr_child = frappe.qb.DocType("Stock Entry Detail")
		# Stock Entry only carries `material_request` at the child-row level, so a Stock
		# Entry is "MR-sourced" if *any* of its rows link back to a Material Request against
		# this work order; the join to mr_ste keeps this scoped to this work order's entries
		# instead of scanning every Material-Request-linked row in the system.
		mr_sourced_stock_entries = (
			frappe.qb.from_(mr_child)
			.inner_join(mr_ste)
			.on(mr_ste.name == mr_child.parent)
			.select(mr_child.parent)
			.where(
				(mr_child.material_request.isnotnull())
				& (mr_ste.work_order == self.name)
				& (mr_ste.docstatus == 1)
				& (mr_ste.purpose == "Material Transfer for Manufacture")
			)
		)
		common_filters = (
			(ste.work_order == self.name)
			& (ste.docstatus == 1)
			& (ste.purpose == "Material Transfer for Manufacture")
		)
		transferred_qty = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.select(Sum(ste_child.transfer_qty))
			.where(
				common_filters
				& (ste.is_return == 0)
				& (ste.pick_list.isnotnull() | ste.name.isin(mr_sourced_stock_entries))
			)
		).run()[0][0]
		# Returns don't carry their own pick_list/material_request reference, so net every
		# return against this work order to correctly clear WIP after a full return.
		returned_qty = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.select(Sum(ste_child.transfer_qty))
			.where(common_filters & (ste.is_return == 1))
		).run()[0][0]
		return flt(transferred_qty) - flt(returned_qty) > 0

	def _has_consumed_material(self):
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

		if self.track_semi_finished_goods:
			return

		# Lock the plan row before any Work Order quantity update takes a row lock.
		self.set_process_loss_qty()
		overproduction_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)
		transfer_extra_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "transfer_extra_materials_percentage")
		)

		for purpose, fieldname in (
			("Manufacture", "produced_qty"),
			("Material Transfer for Manufacture", "material_transferred_for_manufacturing"),
			("Material Transfer for Manufacture", "additional_transferred_qty"),
		):
			if (
				purpose == "Material Transfer for Manufacture"
				and self.operations
				and self.transfer_material_against == "Job Card"
			):
				continue

			qty = self.get_transferred_or_manufactured_qty(purpose, fieldname)

			allowance_percentage = overproduction_percentage
			if purpose == "Material Transfer for Manufacture":
				allowance_percentage = transfer_extra_percentage or overproduction_percentage

			completed_qty = self.target_qty + (allowance_percentage / 100 * self.qty)
			qty_to_validate = qty + flt(self.process_loss_qty) if purpose == "Manufacture" else qty
			precision = self.precision(fieldname)
			if flt(qty_to_validate, precision) > flt(completed_qty, precision):
				frappe.throw(
					_("{0} ({1}) cannot be greater than planned quantity ({2}) in Work Order {3}").format(
						_("Manufactured Qty (including Process Loss)")
						if purpose == "Manufacture"
						else _(self.meta.get_label(fieldname)),
						flt(qty_to_validate, precision),
						completed_qty,
						self.name,
					),
					StockOverProductionError,
				)

			if purpose == "Manufacture":
				self.validate_produced_qty_covers_disassembly(qty, precision)

			self.db_set(fieldname, qty)
			if purpose == "Manufacture" and self.production_plan:
				ProductionPlanWorkOrderQuantities(self.production_plan).validate_work_order(
					self, process_loss_qty=self.process_loss_qty
				)

			from erpnext.selling.doctype.sales_order.sales_order import update_produced_qty_in_so_item

			if self.sales_order and self.sales_order_item and not self.production_plan_sub_assembly_item:
				update_produced_qty_in_so_item(self.sales_order, self.sales_order_item)

		self.update_work_order_qty_in_sales_orders()

		if self.production_plan:
			self.set_produced_qty_for_sub_assembly_item()
			self.update_production_plan_status()

		if self.additional_transferred_qty:
			self.validate_additional_transferred_qty()

	def validate_additional_transferred_qty(self):
		transfer_extra_materials_percentage = frappe.db.get_single_value(
			"Manufacturing Settings", "transfer_extra_materials_percentage"
		)

		allowed_qty = self.target_qty + flt(flt(self.qty) * flt(transfer_extra_materials_percentage) / 100)

		actual_qty = flt(self.material_transferred_for_manufacturing) + flt(self.additional_transferred_qty)

		precision = frappe.get_precision("Work Order", "qty")
		if flt(allowed_qty - actual_qty, precision) < 0:
			frappe.throw(
				_(
					"""Additional Transferred Qty {0}
					cannot be greater than {1}.
					To fix this, increase the percentage value
					of the field 'Transfer Extra Raw Materials to WIP'
					in Manufacturing Settings."""
				).format(actual_qty, allowed_qty),
			)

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

	def get_transferred_or_manufactured_qty(self, purpose, fieldname):
		parent = frappe.qb.DocType("Stock Entry")

		query = frappe.qb.from_(parent).where(
			(parent.work_order == self.name)
			& (parent.docstatus == 1)
			& (parent.purpose == purpose)
			& (parent.is_additional_transfer_entry == cint(fieldname == "additional_transferred_qty"))
		)

		if purpose == "Manufacture":
			child = frappe.qb.DocType("Stock Entry Detail")
			query = (
				query.join(child)
				.on(parent.name == child.parent)
				.select(Sum(child.transfer_qty))
				.where(child.is_finished_item == 1)
			)
		else:
			job_card = frappe.qb.DocType("Job Card")
			query = (
				query.left_join(job_card)
				.on(parent.job_card == job_card.name)
				.where(IfNull(job_card.is_corrective_job_card, 0) == 0)
				.select(Sum(parent.fg_completed_qty))
			)

		return flt(query.run()[0][0])

	def set_process_loss_qty(self):
		quantities = None
		if self.docstatus == 1 and self.production_plan:
			quantities = ProductionPlanWorkOrderQuantities(self.production_plan)
			quantities.lock_plan_row(self)

		process_loss_qty = self._process_loss_qty()
		if quantities:
			previous_loss_qty = frappe.db.get_value(
				"Work Order", self.name, "process_loss_qty", for_update=True
			)
			if process_loss_qty < flt(previous_loss_qty):
				# Replacement Work Orders may have consumed the recorded loss.
				quantities.validate_work_order(self, process_loss_qty=process_loss_qty)
		self.db_set("process_loss_qty", process_loss_qty)

	def _process_loss_in_finished_good_units(self, row):
		operation_qty = get_operation_qty(self, row)
		if not operation_qty:
			return 0.0

		process_loss_qty = flt(row.process_loss_qty) * flt(self.qty) / operation_qty
		return flt(process_loss_qty, self.precision("process_loss_qty"))

	def _process_loss_qty(self):
		if self.track_semi_finished_goods:
			return flt(sum(self._process_loss_in_finished_good_units(row) for row in self.operations))

		table = frappe.qb.DocType("Stock Entry")
		process_loss_qty = (
			frappe.qb.from_(table)
			.select(Sum(table.process_loss_qty))
			.where(
				(table.work_order == self.name) & (table.purpose == "Manufacture") & (table.docstatus == 1)
			)
		).run()[0][0]

		return flt(process_loss_qty)

	def update_production_plan_status(self):
		production_plan = frappe.get_doc("Production Plan", self.production_plan)
		production_plan.flags.ignore_permissions = True
		produced_qty = 0
		if self.production_plan_item:
			total_qty = frappe.get_all(
				"Work Order",
				fields=[{"SUM": "produced_qty", "as": "produced_qty"}],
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

	def validate_warehouse(self):
		if not self.wip_warehouse and not self.skip_transfer:
			frappe.throw(_("Work-in-Progress Warehouse is required before Submit"))
		if not self.fg_warehouse and not self.track_semi_finished_goods:
			frappe.throw(_("Target Warehouse is required before Submit"))
		for row in self.required_items:
			if not row.source_warehouse:
				frappe.throw(
					_("Row #{0}: Source Warehouse is required for item {1} before Submit").format(
						row.idx, get_link_to_form("Item", row.item_code)
					)
				)

	def before_submit(self):
		if self.production_plan:
			ProductionPlanWorkOrderQuantities(self.production_plan).validate_work_order(self)
		self.create_serial_no_batch_no()

	def on_submit(self):
		self.validate_warehouse()
		self.update_work_order_qty_in_sales_orders()

		self.update_ordered_qty()
		self.update_reserved_qty_for_production()
		self.update_completed_qty_in_material_request()
		self.update_planned_qty()
		self.create_job_card()
		self.update_subcontracting_inward_order_received_items()

		if self.reserve_stock:
			self.update_stock_reservation()

	def on_cancel(self):
		self.validate_cancel()
		self.db_set("status", "Cancelled")

		self.on_close_or_cancel()

	def on_close_or_cancel(self):
		self.update_work_order_qty_in_sales_orders()

		self.update_completed_qty_in_material_request()
		self.update_planned_qty()
		self.update_ordered_qty()
		self.update_reserved_qty_for_production()

		if self.reserve_stock:
			self.update_stock_reservation()

		self.update_subcontracting_inward_order_received_items()
		self.discard_draft_job_cards()

	def discard_draft_job_cards(self):
		for name in frappe.get_all(
			"Job Card", filters={"work_order": self.name, "docstatus": 0}, pluck="name"
		):
			job_card = frappe.get_doc("Job Card", name)
			job_card.flags.ignore_permissions = True
			job_card.discard()

	def update_stock_reservation(self):
		reserve_stock_for_work_order(self)
		self.db_set("status", self.get_status())

	def set_qty_change(self):
		"""Excess received qty to move into this Work Order's reservation on submit."""
		if scio_item_name := self.get("subcontracting_inward_order_item"):
			self.qty_change = frappe._dict()

			data = frappe.get_all(
				"Subcontracting Inward Order Received Item",
				{"reference_name": scio_item_name, "docstatus": 1, "is_customer_provided_item": 1},
				["rm_item_code", "required_qty as bom_qty", "work_order_qty", "received_qty"],
			)
			for d in data:
				wo_item = next(
					(
						wo_item
						for wo_item in self.get("required_items")
						if wo_item.item_code == d.rm_item_code
					),
					None,
				)

				if wo_item and d.work_order_qty == d.bom_qty and d.received_qty > d.bom_qty:
					self.qty_change[wo_item.name] = d.received_qty - d.bom_qty

	def update_subcontracting_inward_order_received_items(self):
		"""Recompute the qty of each raw material allocated to Work Orders on the inward order."""
		if not (scio_item_name := self.get("subcontracting_inward_order_item")):
			return

		scio_rm_data = frappe.get_all(
			"Subcontracting Inward Order Received Item",
			filters={
				"reference_name": scio_item_name,
				"docstatus": 1,
				"rm_item_code": ["in", [d.item_code for d in self.get("required_items")]],
			},
			fields=["name", "rm_item_code"],
		)
		if not scio_rm_data:
			return

		allocated_qty = get_work_order_allocated_qty(scio_item_name, [d.rm_item_code for d in scio_rm_data])
		table = frappe.qb.DocType("Subcontracting Inward Order Received Item")
		case_expr = Case()
		for item in scio_rm_data:
			case_expr = case_expr.when(
				table.rm_item_code == item.rm_item_code, flt(allocated_qty.get(item.rm_item_code))
			)

		frappe.qb.update(table).set(table.work_order_qty, case_expr).where(
			(table.name.isin([d.name for d in scio_rm_data])) & (table.docstatus == 1)
		).run()

	def create_serial_no_batch_no(self):
		if self.track_semi_finished_goods:
			return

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

		serial_no_values = frappe._dict(
			company=self.company,
			item_code=self.production_item,
			item_name=item_details.item_name,
			description=item_details.description,
			work_order=self.name,
		)
		serial_nos = get_available_serial_nos(
			item_details.serial_no_series, qty or self.qty, serial_no_values
		)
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
			qty = get_operation_qty(self, row)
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
		if self.track_semi_finished_goods:
			return

		update_bin_qty(
			self.production_item,
			self.fg_warehouse,
			{"planned_qty": get_planned_qty(self.production_item, self.fg_warehouse)},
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

			if self.production_plan_item:
				frappe.db.set_value("Production Plan Item", self.production_plan_item, "ordered_qty", qty)
			elif self.production_plan_sub_assembly_item:
				frappe.db.set_value(
					"Production Plan Sub Assembly Item",
					self.production_plan_sub_assembly_item,
					"ordered_qty",
					qty,
				)

			doc = frappe.get_doc("Production Plan", self.production_plan)
			doc.flags.ignore_permissions = True
			doc.update_status_and_bin_qty()
			doc.update_bin_qty({d.item_code for d in self.required_items})

	def update_work_order_qty_in_sales_orders(self):
		# a plan row that kept its Sales Order has no references
		has_own_order = self.production_plan_item and frappe.db.get_value(
			"Production Plan Item", self.production_plan_item, "sales_order"
		)
		if (
			not has_own_order
			and self.production_plan
			and frappe.db.exists("Production Plan Item Reference", {"parent": self.production_plan})
		):
			self.update_work_order_qty_in_combined_so()
		else:
			self.update_work_order_qty_in_so()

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
			flt(
				work_order_qty / total_bundle_qty, frappe.get_precision("Sales Order Item", "work_order_qty")
			),
		)

	def get_work_order_qty_against_sales_order(self):
		wo = frappe.qb.DocType("Work Order")
		plan_item = frappe.qb.DocType("Production Plan Item")
		query = (
			frappe.qb.from_(wo)
			.left_join(plan_item)
			.on(plan_item.name == wo.production_plan_item)
			.select(Sum(qty_against_sales_order(wo, plan_item)))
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
		plan_item = frappe.qb.DocType("Production Plan Item")
		return flt(
			(
				frappe.qb.from_(work_order)
				.left_join(plan_item)
				.on(plan_item.name == work_order.production_plan_item)
				.select(Sum(qty_against_sales_order(work_order, plan_item)))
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

		def _get_operations(bom_no):
			return frappe.get_all(
				"BOM Operation",
				filters={"parent": bom_no},
				fields=[
					"operation",
					"description",
					"workstation",
					"idx",
					"finished_good",
					"finished_good_qty",
					"is_subcontracted",
					"wip_warehouse",
					"source_warehouse",
					"fg_warehouse",
					"workstation_type",
					"base_hour_rate as hour_rate",
					"time_in_mins",
					"parent as bom",
					"name as bom_operation",
					"bom_no",
					"batch_size",
					"sequence_id",
					"fixed_time",
					"skip_material_transfer",
					"backflush_from_wip_warehouse",
					"set_cost_based_on_bom_qty",
					"quality_inspection_required",
				],
				order_by="idx",
			)

		self.set("operations", [])
		if not self.bom_no:
			return

		# With multi-level BOM, sub-assembly operations apply even when the top-level BOM has none
		if not self.use_multi_level_bom and not frappe.get_cached_value(
			"BOM", self.bom_no, "with_operations"
		):
			return

		groups = []

		if self.use_multi_level_bom:
			bom_tree = frappe.get_doc("BOM", self.bom_no).get_tree_representation()
			bom_traversal = reversed(bom_tree.level_order_traversal())

			for node in bom_traversal:
				if node.is_bom:
					qty = node.exploded_qty / node.good_qty
					groups.append((_get_operations(node.name), qty, qty * node.bom_qty, True))

		bom_qty = frappe.get_cached_value("BOM", self.bom_no, "quantity")
		groups.append((_get_operations(self.bom_no), bom_qty, 1, False))

		batch_size_flags = get_batch_size_flags(d.operation for data, *_ in groups for d in data)

		operations = []
		for data, qty, units, exploded in groups:
			for d in data:
				if not d.fixed_time:
					d.time_in_mins = get_operation_time_per_unit(d, qty, units, exploded, batch_size_flags)

				d.status = "Pending"
				d.output_qty = self._operation_output_qty(d, qty, exploded)
				d.batch_size = self._operation_batch_size(d, units)

				if self.track_semi_finished_goods and not d.sequence_id:
					d.sequence_id = d.idx

				operations.append(d)

		for correct_index, operation in enumerate(operations, start=1):
			operation.idx = correct_index

		self.set("operations", operations)
		self.calculate_time()
		self.set_operation_warehouses()

	def _operation_batch_size(self, d, units):
		"""Batch size in the qty Job Cards split on, so they follow a sub-assembly operation's batches."""
		if self.track_semi_finished_goods and d.output_qty:
			return d.batch_size

		# a Job Card qty is in Work Order units: keep the BOM batch size if a batch is not a whole
		# number of them (e.g. 8 sub-assemblies at 3 per finished good)
		batch_size = flt(flt(d.batch_size) / flt(units), 9)
		return batch_size if batch_size.is_integer() else d.batch_size

	def _operation_output_qty(self, d, qty, exploded):
		finished_good_qty = flt(d.pop("finished_good_qty", 0))
		if not (finished_good_qty and flt(qty) and d.finished_good):
			return 0

		if d.finished_good == self.production_item:
			return 0

		per_unit = finished_good_qty * flt(qty) if exploded else finished_good_qty / flt(qty)
		return flt(per_unit * flt(self.qty), self.precision("output_qty", "operations"))

	def set_operation_warehouses(self):
		if not self.track_semi_finished_goods or not self.operations:
			return

		operations = self.operations
		last_idx = len(operations) - 1
		for idx, op in enumerate(operations):
			if not op.source_warehouse:
				op.source_warehouse = self.source_warehouse

			if not op.fg_warehouse:
				op.fg_warehouse = self.fg_warehouse if idx == last_idx else self.source_warehouse

			if not op.wip_warehouse:
				op.wip_warehouse = self.wip_warehouse

	def calculate_time(self):
		for d in self.get("operations"):
			if not d.fixed_time:
				d.time_in_mins = flt(d.time_in_mins) * flt(self.qty)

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

		for d in self.get("operations"):
			precision = d.precision("completed_qty")
			operation_qty = get_operation_qty(self, d)
			max_allowed_qty_for_wo = operation_qty + (allowance_percentage / 100 * operation_qty)
			qty = flt(flt(d.completed_qty, precision) + flt(d.process_loss_qty, precision), precision)
			operation_target_qty = get_operation_target_qty(self, d)
			if not qty and operation_target_qty:
				d.status = "Pending"
			elif qty < operation_target_qty:
				d.status = "Work in Progress"
			elif qty == flt(operation_qty, precision):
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
		if self.qty <= 0:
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

		if self.subcontracting_inward_order and self.qty > self.max_producible_qty:
			frappe.msgprint(
				_(
					"Warning: Quantity exceeds maximum producible quantity based on quantity of raw materials received through the Subcontracting Inward Order {0}."
				).format(get_link_to_form("Subcontracting Inward Order", self.subcontracting_inward_order)),
				alert=True,
				indicator="orange",
			)

	def validate_transfer_against(self):
		if self.docstatus != 1:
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

	def set_complete_work_order_based_on(self):
		based_on = frappe.db.get_single_value("Manufacturing Settings", "complete_work_order_based_on")
		if self.operations or based_on != "Manufactured Qty":
			based_on = "Manufactured Qty + Process Loss Qty"
		self.complete_work_order_based_on = based_on

	def update_required_items(self):
		"""
		update bin reserved_qty_for_production
		called from Stock Entry for production, after submit, cancel
		"""
		if self.docstatus == 1:
			self.update_returned_qty()

		# calculate consumed qty based on submitted stock entries
		self.update_consumed_qty_for_required_items()

		if self.docstatus == 1:
			# calculate transferred qty based on submitted stock entries
			self.update_transferred_qty_for_required_items()

			# update in bin
			self.update_reserved_qty_for_production()

		self.validate_reserved_qty()

		self.update_subcontracting_inward_order_received_items()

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

		self.set_default_source_warehouse()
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

	def set_required_items(self, reset_only_qty=False, reset_source_warehouse=False):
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
					if bom_item := find_bom_item(item_dict, d):
						d.required_qty = bom_item.get("qty")

					if not d.operation:
						d.operation = operation
			else:
				header = self.source_warehouse
				is_user_pick = header != self.get_bom_warehouse("default_source_warehouse")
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
							"source_warehouse": (
								item.source_warehouse
								or self.source_warehouse
								or item.default_warehouse
								or get_item_group_defaults(item.item_code, self.company).get(
									"default_warehouse"
								)
							)
							# header wins if it is an inward order's customer warehouse or the user changed the BOM default
							if not (
								reset_source_warehouse
								or (header and (self.subcontracting_inward_order or is_user_pick))
							)
							else header,
							"include_item_in_manufacturing": item.include_item_in_manufacturing,
							"operation_row_id": item.operation_row_id,
						},
					)

					if self.subcontracting_inward_order and not frappe.get_cached_value(
						"Item", item.item_code, "is_customer_provided_item"
					):
						self.required_items[-1].source_warehouse = item.default_warehouse

					if not self.project:
						self.project = item.get("project")

			self.set_available_qty()

	def set_details_for_edited_items(self):
		"""Fetch item details and rate afresh for rows whose item was added or changed by hand."""
		previous = self.get_doc_before_save()
		previous_rows = {d.name: d for d in previous.required_items} if previous else {}
		bom_items = get_bom_items_as_dict(self.bom_no, self.company, fetch_exploded=self.use_multi_level_bom)
		edited_rows = [d for d in self.get("required_items") if is_edited_item(d, previous_rows, bom_items)]
		if not edited_rows:
			return

		bom_doc = frappe.get_cached_doc("BOM", self.bom_no)
		for d in edited_rows:
			if d.item_code:
				set_item_details(d, previous_rows.get(d.name))
			d.rate = flt(get_raw_material_rate(d, self, bom_doc), d.precision("rate"))

	def set_required_item_amounts(self):
		for d in self.get("required_items"):
			d.amount = flt(flt(d.rate) * flt(d.required_qty), d.precision("amount"))

	def update_transferred_qty_for_required_items(self):
		if self.skip_transfer:
			return

		transferred_by_key = self._material_transfer_qty_by_item_warehouse_and_operation()
		transferred_items = frappe._dict()
		for (item_code, _warehouse, _operation_row_id, _operation), qty in transferred_by_key.items():
			transferred_items[item_code] = flt(transferred_items.get(item_code)) + qty

		row_wise_serial_batch = frappe._dict({})
		sent_to_subcontractor = {}
		made_by_transfer = set()
		if self.reserve_stock:
			made_by_transfer = self.get_reservations_made_by_transfer()
			row_wise_serial_batch = get_row_wise_serial_batch(self.name)
			sent_to_subcontractor = self._subcontract_transferred_qty_by_item()

		transferred_by_row = distribute_transfers_over_rows(self.required_items, transferred_by_key)
		for row in self.required_items:
			transferred_qty = transferred_by_row[row.name]
			row.db_set("transferred_qty", transferred_qty, update_modified=False)
			if self.reserve_stock:
				# stock sent to a subcontractor uses the reservation too; rows of the same item share it
				key = (row.item_code, row.source_warehouse)
				sent_qty = sent_to_subcontractor.get(key, 0.0)
				unused_qty = self.update_qty_in_stock_reservation(
					row, transferred_qty + sent_qty, row_wise_serial_batch, sent_qty, made_by_transfer
				)
				sent_to_subcontractor[key] = min(sent_qty, unused_qty)

		self.recompute_material_transferred_for_manufacturing(transferred_items)

	def refresh_material_transferred_for_manufacturing(self):
		"""Recompute material_transferred_for_manufacturing only, without touching per-row
		transferred_qty or stock reservations. Used to get a status decision (Not Started vs
		In Process) based on fresh data, ahead of the fuller update_required_items() pass.
		"""
		if self.skip_transfer:
			return
		transferred_items = self._material_transfer_qty_by_item(is_return=0)
		self.recompute_material_transferred_for_manufacturing(transferred_items)

	def _material_transfer_qty_by_item(self, is_return):
		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")
		job_card = frappe.qb.DocType("Job Card")

		query = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.left_join(job_card)
			.on(ste.job_card == job_card.name)
			.select(
				ste_child.item_code,
				ste_child.original_item,
				fn.Sum(self._signed_transfer_qty(ste, ste_child)).as_("qty"),
			)
			.where(self._material_transfer_filter(ste, is_return))
			.where(fn.Coalesce(job_card.is_corrective_job_card, 0) == 0)
			.groupby(ste_child.item_code, ste_child.original_item)
		)

		data = query.run(as_dict=1) or []
		# An item's own transfer and its substitutes both key to the original item, so sum them.
		transferred_items = frappe._dict()
		for d in data:
			key = d.original_item or d.item_code
			transferred_items[key] = flt(transferred_items.get(key)) + flt(d.qty)

		if is_return:
			return self._cap_returned_qty_to_transferred(transferred_items)

		return transferred_items

	def _material_transfer_filter(self, ste, is_return):
		has_job_card = IfNull(ste.job_card, "") != ""
		if is_return:
			return_filter = (ste.is_return == 1) & ~has_job_card
		else:
			return_filter = (ste.is_return == 0) | has_job_card

		return (
			(ste.docstatus == 1)
			& (ste.work_order == self.name)
			& (ste.purpose == "Material Transfer for Manufacture")
			& return_filter
		)

	def _signed_transfer_qty(self, ste, ste_child):
		is_job_card_return = (ste.is_return == 1) & (IfNull(ste.job_card, "") != "")
		return Case().when(is_job_card_return, -ste_child.transfer_qty).else_(ste_child.transfer_qty)

	def _cap_returned_qty_to_transferred(self, returned_qty_by_item):
		transferred_qty_by_item = self._material_transfer_qty_by_item(is_return=0)
		return frappe._dict(
			{
				item_code: min(flt(returned_qty), flt(transferred_qty_by_item.get(item_code)))
				for item_code, returned_qty in returned_qty_by_item.items()
			}
		)

	def _material_transfer_qty_by_item_warehouse_and_operation(self):
		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")
		job_card = frappe.qb.DocType("Job Card")
		query = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.left_join(job_card)
			.on(ste.job_card == job_card.name)
			.select(
				ste_child.item_code,
				ste_child.original_item,
				ste_child.s_warehouse,
				ste_child.t_warehouse,
				ste.is_return,
				job_card.operation_row_id,
				job_card.operation,
				fn.Sum(self._signed_transfer_qty(ste, ste_child)).as_("qty"),
			)
			.where(self._material_transfer_filter(ste, 0))
			.where(fn.Coalesce(job_card.is_corrective_job_card, 0) == 0)
			.groupby(
				ste_child.item_code,
				ste_child.original_item,
				ste_child.s_warehouse,
				ste_child.t_warehouse,
				ste.is_return,
				job_card.operation_row_id,
				job_card.operation,
			)
		)
		qty_by_key = {}
		for d in query.run(as_dict=1) or []:
			warehouse = d.t_warehouse if d.is_return else d.s_warehouse
			key = (d.original_item or d.item_code, warehouse, d.operation_row_id, d.operation)
			qty_by_key[key] = qty_by_key.get(key, 0.0) + flt(d.qty)

		return qty_by_key

	def recompute_material_transferred_for_manufacturing(self, transferred_items):
		"""Set material_transferred_for_manufacturing based on actual item-level transfers, not fg_completed_qty."""
		# Job Card transfers use the minimum completed quantity across operations.
		if self.operations and self.transfer_material_against == "Job Card":
			return

		# When only direct stock entries (fg_completed_qty > 0) transferred, preserve the
		# SUM(fg_completed_qty) approach so excess-transfer tracking works correctly.
		sum_fg_completed_qty = self.get_transferred_or_manufactured_qty(
			"Material Transfer for Manufacture", "material_transferred_for_manufacturing"
		)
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
		material_transferred = max(min(min_fraction * flt(self.qty), self.target_qty), sum_fg_completed_qty)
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
				"is_additional_transfer_entry": 0,
				"fg_completed_qty": 0,
				"job_card": ("is", "not set"),
			},
		)

	def get_reservations_made_by_transfer(self):
		sre = frappe.qb.DocType("Stock Reservation Entry")
		ste = frappe.qb.DocType("Stock Entry")
		return set(
			frappe.qb.from_(sre)
			.inner_join(ste)
			.on((sre.from_voucher_type == "Stock Entry") & (sre.from_voucher_no == ste.name))
			.select(sre.name)
			.where(
				(sre.voucher_type == "Work Order")
				& (sre.voucher_no == self.name)
				& (ste.purpose == "Material Transfer for Manufacture")
			)
			.run(pluck=True)
		)

	def restore_reservations_made_by_transfer(self):
		source_warehouses = {row.name: row.source_warehouse for row in self.required_items}
		released = frappe.get_all(
			"Stock Reservation Entry",
			filters={
				"name": ("in", list(self.get_reservations_made_by_transfer())),
				"docstatus": 1,
				"transferred_qty": (">", 0),
			},
			fields=["name", "item_code", "warehouse", "voucher_detail_no"],
			order_by="creation",
		)
		released = [d for d in released if d.warehouse == source_warehouses.get(d.voucher_detail_no)]
		sent_to_subcontractor = self._subcontract_transferred_qty_by_item() if released else {}
		for entry in released:
			if (entry.item_code, entry.warehouse) not in sent_to_subcontractor:
				self.restore_unreserved_stock(entry.name)

	def restore_unreserved_stock(self, name):
		doc = frappe.get_doc("Stock Reservation Entry", name)
		stock = frappe.db.get_value(
			"Bin",
			{"item_code": doc.item_code, "warehouse": doc.warehouse},
			["actual_qty", "reserved_stock"],
			as_dict=True,
		)
		unreserved_qty = max(flt(stock.actual_qty) - flt(stock.reserved_stock), 0)
		transferred_qty = flt(doc.transferred_qty - unreserved_qty, doc.precision("transferred_qty"))
		self.set_transferred_qty_in_reservation(doc, max(transferred_qty, 0))

	def update_reservation_made_by_transfer(self, name, sent_qty):
		doc = frappe.get_doc("Stock Reservation Entry", name)
		if doc.docstatus != 1 or doc.reservation_based_on == "Serial and Batch":
			sent_qty = 0.0

		pending_qty = max(flt(doc.reserved_qty - doc.consumed_qty), 0)
		transferred_qty = min(max(flt(sent_qty), flt(doc.transferred_qty)), pending_qty)
		if doc.docstatus == 1 and transferred_qty != flt(doc.transferred_qty):
			self.set_transferred_qty_in_reservation(doc, transferred_qty)

		return max(flt(sent_qty - transferred_qty, doc.precision("transferred_qty")), 0)

	def set_transferred_qty_in_reservation(self, doc, transferred_qty):
		doc.db_set("transferred_qty", transferred_qty, update_modified=False)
		doc.update_status()
		doc.update_reserved_stock_in_bin()
		doc.update_reserved_qty_in_voucher()

	def update_qty_in_stock_reservation(
		self, row, transferred_qty, row_wise_serial_batch, sent_qty=0.0, made_by_transfer=None
	):
		"""Set `transferred_qty` on the row's reservations and return the qty none of them could take."""
		filters = {
			"voucher_no": self.name,
			"item_code": row.item_code,
			"voucher_detail_no": row.name,
			"warehouse": row.source_warehouse,
		}
		# serial and batch reservations first, so a qty one only takes what they did not match;
		# a Closed one stays in, so a qty one does not take what it already matched
		names = frappe.get_all(
			"Stock Reservation Entry",
			# a fully transferred reservation is Closed, and must reopen when its transfer is cancelled
			filters={**filters, "docstatus": 1},
			pluck="name",
			order_by="reservation_based_on desc, creation",
		)
		if self.status == "Closed":
			names += frappe.get_all(
				"Stock Reservation Entry",
				filters={**filters, "docstatus": 2, "transferred_qty": (">", 0)},
				pluck="name",
				order_by="reservation_based_on desc, creation",
			)

		if names:
			made_by_transfer = made_by_transfer or set()
			for name in sorted(names, key=lambda name: name in made_by_transfer):
				if name in made_by_transfer:
					transferred_qty = self.update_reservation_made_by_transfer(
						name, max(min(flt(transferred_qty), flt(sent_qty)), 0)
					)
					continue

				doc = frappe.get_doc("Stock Reservation Entry", name)
				qty_to_update = 0.0
				if transferred_qty < 0:
					continue

				qty_to_update = min(flt(transferred_qty), flt(doc.reserved_qty - doc.consumed_qty))
				if qty_to_update < 0:
					transferred_qty = flt(transferred_qty) - qty_to_update
					continue

				if doc.docstatus == 2:
					doc.db_set("transferred_qty", flt(qty_to_update), update_modified=False)
					doc.release_reversed_usage("transferred_qty", row_wise_serial_batch)
				else:
					if (
						doc.has_batch_no or doc.has_serial_no
					) and doc.reservation_based_on == "Serial and Batch":
						doc.consume_serial_batch_for_material_transfer(row_wise_serial_batch)
						qty_to_update = doc.matched_serial_batch_qty

					doc.db_set("transferred_qty", flt(qty_to_update), update_modified=False)
					if doc.transferred_qty >= doc.reserved_qty:
						doc.db_set("status", "Closed", update_modified=False)

					doc.update_status()
					doc.update_reserved_stock_in_bin()
					doc.update_reserved_qty_in_voucher()

				# a serial and batch reservation keeps only what it matched
				transferred_qty = flt(transferred_qty - doc.transferred_qty, doc.precision("transferred_qty"))

		return transferred_qty

	def update_returned_qty(self):
		returned_by_row = distribute_over_rows(
			self.required_items, self._material_transfer_qty_by_item(is_return=1)
		)
		for row in self.required_items:
			row.db_set("returned_qty", returned_by_row[row.name], update_modified=False)

	def validate_incoming_material_demand(self, incoming_qty_by_item):
		"""Reject demand exceeding the pending requirement; callers must hold the
		work order row lock (for_update=True)."""
		allowed_by_item = {}
		uom_by_item = {}
		for row in self.required_items:
			allowed_by_item[row.item_code] = allowed_by_item.get(
				row.item_code, 0.0
			) + get_allowed_transfer_qty(row.required_qty, self, row.stock_uom)
			uom_by_item.setdefault(row.item_code, row.stock_uom)

		transferred = self._material_transfer_qty_by_item(is_return=0)
		requested = self._material_request_pending_qty_by_item()
		picked = self._pick_list_pending_qty_by_item()
		precision = frappe.get_precision("Work Order Item", "required_qty")

		for item_code, incoming_qty in incoming_qty_by_item.items():
			if item_code not in allowed_by_item:
				continue

			pending = flt(
				allowed_by_item[item_code]
				- flt(transferred.get(item_code))
				- flt(requested.get(item_code))
				- flt(picked.get(item_code)),
				precision,
			)
			if flt(incoming_qty, precision) > pending:
				frappe.throw(
					_("Only {0} {1} of {2} is pending in Work Order {3}.").format(
						max(pending, 0.0), uom_by_item[item_code], item_code, self.name
					),
					title=_("Exceeds Pending Qty"),
				)

	def update_requested_qty_for_required_items(self):
		"""Refresh per-row qty requested via open Material Requests but not yet transferred."""
		requested_items = self._material_request_pending_qty_by_item()
		for row in self.required_items:
			row.db_set("requested_qty", (requested_items.get(row.item_code) or 0.0), update_modified=False)

	def _material_request_pending_qty_by_item(self):
		mr = frappe.qb.DocType("Material Request")
		mr_item = frappe.qb.DocType("Material Request Item")
		query = (
			frappe.qb.from_(mr)
			.inner_join(mr_item)
			.on(mr_item.parent == mr.name)
			.select(mr_item.item_code, fn.Sum(mr_item.stock_qty - mr_item.ordered_qty).as_("qty"))
			.where(
				(mr.docstatus == 1)
				& (mr.work_order == self.name)
				& (fn.Coalesce(mr.job_card, "") == "")
				& (mr.material_request_type == "Material Transfer")
				& (mr.status != "Stopped")
				& (mr_item.stock_qty > mr_item.ordered_qty)
			)
			.groupby(mr_item.item_code)
		)
		return frappe._dict({d.item_code: flt(d.qty) for d in query.run(as_dict=1)})

	def update_picked_qty_for_required_items(self):
		"""Refresh per-row qty picked but not yet transferred. Rows of a live material
		request count as requested_qty instead, until that request stops or cancels."""
		picked_items = self._pick_list_pending_qty_by_item()
		for row in self.required_items:
			row.db_set("picked_qty", (picked_items.get(row.item_code) or 0.0), update_modified=False)

	def _pick_list_pending_qty_by_item(self):
		pick_list = frappe.qb.DocType("Pick List")
		pick_list_item = frappe.qb.DocType("Pick List Item")
		mr = frappe.qb.DocType("Material Request")
		query = (
			frappe.qb.from_(pick_list)
			.inner_join(pick_list_item)
			.on(pick_list_item.parent == pick_list.name)
			.left_join(mr)
			.on(pick_list_item.material_request == mr.name)
			.select(
				pick_list_item.item_code,
				fn.Sum(pick_list_item.picked_qty - pick_list_item.transferred_qty).as_("qty"),
			)
			.where(
				(pick_list.docstatus == 1)
				& (pick_list.work_order == self.name)
				& (pick_list_item.picked_qty > pick_list_item.transferred_qty)
				& (
					(fn.Coalesce(pick_list_item.material_request_item, "") == "")
					| (mr.docstatus != 1)
					| (mr.status == "Stopped")
				)
			)
			.groupby(pick_list_item.item_code)
		)
		return frappe._dict({d.item_code: flt(d.qty) for d in query.run(as_dict=1)})

	def update_consumed_qty_for_required_items(self):
		"""
		Update consumed qty from submitted stock entries
		against a work order for each stock item
		"""
		wip_warehouse = self.wip_warehouse if self.uses_wip_warehouse else None

		consumed_by_item = self.get_consumed_qty_by_item()
		consumed_by_row = distribute_over_rows(self.required_items, consumed_by_item)
		reserved_consumption = (
			self.split_consumption_over_reservations(consumed_by_item, wip_warehouse)
			if self.reserve_stock
			else {}
		)
		made_by_transfer = self.get_reservations_made_by_transfer() if self.reserve_stock else set()
		for item in self.required_items:
			consumed_qty = consumed_by_row[item.name] + flt(item.returned_qty)
			item.db_set("consumed_qty", flt(consumed_qty), update_modified=False)

			if not self.reserve_stock:
				continue

			warehouse = wip_warehouse or item.source_warehouse
			self.update_consumed_qty_in_stock_reservation(
				item,
				flt(reserved_consumption.get(item.name)) + flt(item.returned_qty),
				warehouse,
				made_by_transfer,
			)

	def split_consumption_over_reservations(self, consumed_by_item, wip_warehouse):
		sre = frappe.qb.DocType("Stock Reservation Entry")
		query = (
			frappe.qb.from_(sre)
			.select(sre.voucher_detail_no, sre.warehouse, fn.Sum(sre.reserved_qty).as_("qty"))
			.where((sre.voucher_type == "Work Order") & (sre.voucher_no == self.name))
			.groupby(sre.voucher_detail_no, sre.warehouse)
		)
		if self.status == "Closed":
			query = query.where(sre.docstatus.isin([1, 2]) & ((sre.docstatus == 1) | (sre.consumed_qty > 0)))
		else:
			query = query.where(sre.docstatus == 1)

		if not self.skip_transfer:
			query = query.where(fn.Coalesce(sre.from_voucher_no, "") != "")

		reserved = {(row.voucher_detail_no, row.warehouse): flt(row.qty) for row in query.run(as_dict=True)}
		remaining = {item_code: flt(qty) for item_code, qty in consumed_by_item.items()}
		consumption_by_row = {}
		for row in self.required_items:
			reserved_qty = reserved.get((row.name, wip_warehouse or row.source_warehouse), 0.0)
			qty = min(reserved_qty, remaining.get(row.item_code, 0.0))
			consumption_by_row[row.name] = qty
			remaining[row.item_code] = remaining.get(row.item_code, 0.0) - qty

		return consumption_by_row

	def get_consumed_qty_by_item(self):
		return get_consumed_qty_by_work_order([self.name]).get(self.name, frappe._dict())

	def update_consumed_qty_in_stock_reservation(
		self, item, consumed_qty, wip_warehouse, made_by_transfer=None
	):
		filters = {
			"voucher_no": self.name,
			"voucher_detail_no": item.name,
			"warehouse": wip_warehouse,
			"docstatus": 1,
		}
		or_filters = None
		if self.status == "Closed":
			filters["docstatus"] = ("in", [1, 2])
			or_filters = {"docstatus": 1, "consumed_qty": (">", 0)}

		if not self.skip_transfer:
			filters["from_voucher_no"] = ("is", "set")

		row_wise_serial_batch = get_row_wise_serial_batch(self.name, CONSUMPTION_PURPOSES)

		if names := frappe.get_all(
			"Stock Reservation Entry",
			filters=filters,
			or_filters=or_filters,
			pluck="name",
			order_by="reservation_based_on desc, creation",
		):
			made_by_transfer = made_by_transfer or set()
			for name in sorted(names, key=lambda name: name not in made_by_transfer):
				if consumed_qty < 0:
					consumed_qty = 0

				doc = frappe.get_doc("Stock Reservation Entry", name)
				reserved_qty = doc.reserved_qty
				qty_to_update = consumed_qty if consumed_qty < reserved_qty else reserved_qty
				if qty_to_update >= 0:
					doc.db_set("consumed_qty", flt(qty_to_update), update_modified=False)

				if doc.docstatus == 2:
					doc.release_reversed_usage("consumed_qty", row_wise_serial_batch)
				else:
					if (
						doc.has_batch_no or doc.has_serial_no
					) and doc.reservation_based_on == "Serial and Batch":
						doc.consume_serial_batch_for_material_transfer(row_wise_serial_batch)
						doc.db_set("consumed_qty", doc.matched_serial_batch_qty, update_modified=False)

					doc.update_status()
					doc.update_reserved_stock_in_bin()
					doc.update_reserved_qty_in_voucher()

				# a serial and batch reservation keeps only what it matched
				consumed_qty = flt(consumed_qty - doc.consumed_qty, doc.precision("consumed_qty"))

	def validate_reserved_qty(self):
		sre_details = get_sre_details(self.name)
		for item in self.required_items:
			if details := sre_details.get(item.name):
				if details.reserved_qty < details.consumed_qty:
					frappe.throw(
						_("Consumed Qty cannot be greater than Reserved Qty for item {0}").format(
							details.consumed_qty, details.reserved_qty, item.item_code
						)
					)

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
		sources_by_name = {d.name: d for sources in source_operations.values() for d in sources}
		occurrence = {}
		rows = []
		for operation in self.operations:
			source = self.get_source_bom_operation(operation, source_operations, sources_by_name, occurrence)
			rows.append(self.get_bom_operation_row(operation, bom_qty, source))

		return rows

	def get_source_bom_operation(self, operation, source_operations, sources_by_name, occurrence):
		if operation.get("bom_operation"):
			source = sources_by_name.get(operation.bom_operation)
			if source and (source.parent, source.operation) != (
				operation.bom or self.bom_no,
				operation.operation,
			):
				source = None
		else:
			key = (operation.bom or self.bom_no, operation.operation)
			idx = occurrence[key] = occurrence.get(key, -1) + 1
			sources = source_operations.get(key, [])
			source = sources[idx] if idx < len(sources) else None

		return source if source and source.keeps_own_time else None

	def get_source_bom_operations(self):
		operations = frappe.get_all(
			"BOM Operation",
			filters={"parent": self.bom_no, "parenttype": "BOM"},
			fields=["name", "parent", "operation", "time_in_mins", "fixed_time", "batch_size"],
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
			completed_qty = flt(operation.completed_qty) * flt(self.qty) / get_operation_qty(self, operation)
			time_per_unit = flt(operation.actual_operation_time) / completed_qty
		else:
			time_per_unit = flt(operation.time_in_mins) / flt(self.qty)

		row["time_in_mins"] = time_per_unit * flt(bom_qty)
		if operation.bom and operation.bom != self.bom_no:
			row["batch_size"] = flt(bom_qty) or 1
		return row

	def set_reserved_qty_for_wip_and_fg(self, stock_entry):
		if stock_entry.is_return:
			return

		items = frappe._dict()

		stock_entry.reload()
		if stock_entry.purpose == "Manufacture" and (
			self.sales_order
			or self.production_plan_sub_assembly_item
			or self.subcontracting_inward_order
			or stock_entry.job_card
		):
			items = self.get_finished_goods_for_reservation(stock_entry)
		elif stock_entry.purpose == "Material Transfer for Manufacture":
			items = self.get_list_of_materials_for_reservation(stock_entry)

		if not items:
			return

		item_list = list(items.values())
		reserve_stock_for_work_order(self, item_list, is_transfer=False, notify=True)

	def get_list_of_materials_for_reservation(self, stock_entry):
		items = frappe._dict()
		voucher_detail_no = {d.item_code: d.name for d in self.required_items}

		for row in stock_entry.items:
			if row.item_code not in items:
				items[row.item_code] = frappe._dict(
					{
						"voucher_no": self.name,
						"voucher_type": self.doctype,
						"voucher_detail_no": voucher_detail_no.get(row.original_item or row.item_code),
						"item_code": row.item_code,
						"warehouse": row.t_warehouse,
						"stock_qty": row.transfer_qty,
						"from_voucher_no": stock_entry.name,
						"from_voucher_type": stock_entry.doctype,
						"from_voucher_detail_no": row.name,
						"serial_and_batch_bundles": [row.serial_and_batch_bundle],
					}
				)
			else:
				items[row.item_code]["stock_qty"] += row.transfer_qty
				if row.serial_and_batch_bundle:
					items[row.item_code]["serial_and_batch_bundles"].append(row.serial_and_batch_bundle)

		return items

	def get_finished_goods_for_reservation(self, stock_entry):
		items = frappe._dict()

		if self.production_plan_sub_assembly_item:
			# Reserve the sub-assembly item for the final product for the work order.
			item_details = self.get_wo_details()
		elif self.subcontracting_inward_order:
			item_details = self.get_scio_details()
		elif stock_entry.job_card:
			# Reserve the final product for the job card.
			finished_good = frappe.db.get_value("Job Card", stock_entry.job_card, "finished_good")
			if finished_good == self.production_item:
				return

			item_details = self.get_items_to_reserve_for_job_card(stock_entry, finished_good)
		else:
			# Reserve the final product for the sales order.
			item_details = self.get_so_details()

		precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
		unreserved_qty = {row.name: row.transfer_qty for row in stock_entry.items}
		for item in item_details:
			qty_to_reserve = flt(
				flt(item.stock_qty)
				- flt(item.stock_reserved_qty)
				- flt(item.get("delivered_qty")) * flt(item.get("conversion_factor") or 1),
				precision,
			)
			if qty_to_reserve <= 0:
				continue

			warehouse = item.warehouse
			if (
				item.get("parenttype") == "Work Order"
				and item.get("skip_transfer")
				and item.get("from_wip_warehouse")
			):
				warehouse = item.wip_warehouse

			for row in stock_entry.items:
				reserved_qty = min(qty_to_reserve, unreserved_qty[row.name])
				if (
					reserved_qty <= 0
					or not row.t_warehouse
					or not row.is_finished_item
					or row.t_warehouse != warehouse
					or row.item_code != item.item_code
				):
					continue

				unreserved_qty[row.name] = flt(unreserved_qty[row.name] - reserved_qty, precision)
				qty_to_reserve = flt(qty_to_reserve - reserved_qty, precision)
				if item.name not in items:
					items[item.name] = frappe._dict(
						{
							"voucher_no": item.voucher_no,
							"voucher_type": item.voucher_type,
							"voucher_detail_no": item.name,
							"item_code": row.item_code,
							"warehouse": row.t_warehouse,
							"stock_qty": reserved_qty,
							"from_voucher_no": stock_entry.name,
							"from_voucher_type": stock_entry.doctype,
							"from_voucher_detail_no": row.name,
							"serial_and_batch_bundles": [row.serial_and_batch_bundle],
						}
					)
				else:
					items[item.name]["stock_qty"] += reserved_qty

		return items

	def get_items_to_reserve_for_job_card(self, stock_entry, finished_good):
		item_details = []
		for row in stock_entry.items:
			if row.item_code == finished_good:
				name = frappe.db.get_value(
					"Work Order Item",
					{"item_code": finished_good, "parent": self.name},
					"name",
				)

				sres = frappe.get_all(
					"Stock Reservation Entry",
					fields=["reserved_qty"],
					filters={
						"voucher_no": self.name,
						"item_code": finished_good,
						"voucher_detail_no": name,
						"warehouse": row.t_warehouse,
						"docstatus": 1,
						"status": "Reserved",
					},
				)

				pending_qty = row.qty
				for d in sres:
					pending_qty -= d.reserved_qty

				if pending_qty > 0:
					item_details = [
						frappe._dict(
							{
								"item_code": row.item_code,
								"stock_qty": pending_qty,
								"stock_reserved_qty": 0,
								"warehouse": row.t_warehouse,
								"voucher_no": stock_entry.work_order,
								"voucher_type": "Work Order",
								"name": name,
								"delivered_qty": 0,
							}
						)
					]

				break

		return item_details

	def get_wo_details(self):
		doctype = frappe.qb.DocType("Work Order")
		child_doctype = frappe.qb.DocType("Work Order Item")

		query = (
			frappe.qb.from_(doctype)
			.inner_join(child_doctype)
			.on(doctype.name == child_doctype.parent)
			.select(
				child_doctype.name,
				child_doctype.required_qty.as_("stock_qty"),
				child_doctype.transferred_qty.as_("delivered_qty"),
				child_doctype.stock_reserved_qty,
				child_doctype.source_warehouse.as_("warehouse"),
				doctype.wip_warehouse,
				doctype.skip_transfer,
				doctype.from_wip_warehouse,
				child_doctype.parenttype,
				child_doctype.item_code,
				child_doctype.parent.as_("voucher_no"),
				child_doctype.parenttype.as_("voucher_type"),
			)
			.where(
				(child_doctype.item_code == self.production_item)
				& (doctype.docstatus == 1)
				& (doctype.status != "Closed")
				& (doctype.production_plan == self.production_plan)
				& (
					IfNull(doctype.production_plan_sub_assembly_item, "")
					!= self.production_plan_sub_assembly_item
				)
			)
		)

		return query.run(as_dict=1)

	def get_scio_details(self):
		return frappe.get_all(
			"Subcontracting Inward Order Item",
			filters={
				"name": self.subcontracting_inward_order_item,
				"docstatus": 1,
			},
			fields=[
				"item_code",
				"name",
				"qty as stock_qty",
				"produced_qty as stock_reserved_qty",
				"delivery_warehouse as warehouse",
				"parent as voucher_no",
				"parenttype as voucher_type",
				"delivered_qty",
			],
		)

	def get_so_details(self):
		if frappe.db.get_value("Sales Order", self.sales_order, "status") == "Closed":
			return []

		so_items, packed_items = self.get_sales_order_rows(_SO_FIELDS, _PACKED_ITEM_FIELDS)
		return so_items + self.set_packed_item_qty(packed_items)

	def get_sales_order_rows(self, so_item_fields, packed_item_fields):
		filters = {"parent": self.sales_order, "item_code": self.production_item, "docstatus": 1}
		row = self.get_sales_order_row()
		so_items = frappe.get_all(
			"Sales Order Item",
			filters={**filters, "name": row} if row else filters,
			fields=so_item_fields,
			order_by="idx",
		)
		packed_items = frappe.get_all(
			"Packed Item",
			filters={**filters, "parenttype": "Sales Order"},
			or_filters={"name": row, "parent_detail_docname": row} if row else None,
			fields=packed_item_fields,
			order_by="idx",
		)
		return so_items, packed_items

	def get_sales_order_row(self):
		if self.production_plan_item:
			packed_item = frappe.db.get_value(
				"Production Plan Item", self.production_plan_item, "sales_order_packed_item"
			)
			if packed_item:
				return packed_item
		return self.sales_order_item

	def set_packed_item_qty(self, packed_items):
		if not packed_items:
			return packed_items

		reserved = get_sre_reserved_qty_details_for_voucher("Sales Order", self.sales_order)
		delivered_qty = get_delivered_qty_of_packed_items([d.name for d in packed_items])
		for packed_item in packed_items:
			packed_item.stock_qty = packed_item.qty
			packed_item.stock_reserved_qty = flt(reserved.get(packed_item.name))
			packed_item.delivered_qty = delivered_qty[packed_item.name]
		return packed_items

	def get_voucher_details(self, stock_entry):
		vocher_detail_no = {}

		if stock_entry.purpose == "Manufacture" and self.sales_order:
			so_details = frappe.db.get_value(
				"Sales Order Item",
				{
					"parent": self.sales_order,
					"item_code": self.production_item,
					"docstatus": 1,
					"stock_reserved_qty": 0,
				},
				["name", "stock_qty", "stock_reserved_qty"],
				as_dict=1,
			)

			vocher_detail_no = {self.production_item: so_details}
		else:
			vocher_detail_no = {d.item_code: d.name for d in self.required_items}

		return frappe._dict(vocher_detail_no)

	def cancel_reserved_qty_for_wip_and_fg(self, ste_doc):
		sre_list = frappe.get_all(
			"Stock Reservation Entry",
			filters={
				"from_voucher_no": ste_doc.name,
				"from_voucher_detail_no": ("in", [row.name for row in ste_doc.items]),
				"docstatus": 1,
			},
			pluck="name",
		)
		for name in sre_list:
			sre_doc = frappe.get_doc("Stock Reservation Entry", name)
			sre_doc.flags.ignore_permissions = True
			sre_doc.cancel()

		if sre_list:
			self.reload()
			self.db_set("status", self.get_status())

	def release_reserved_qty_for_subcontract_transfer(self):
		"""Free this Work Order's own reservation for items sent to a subcontractor.

		A ``Send to Subcontractor`` Stock Entry raised against a Work Order consumes stock that
		the same Work Order reserved (e.g. the semi-finished item of a subcontracted operation).
		The sent qty is recorded as ``transferred_qty`` on the matching Stock Reservation Entries
		so the negative-stock guard stops treating it as reserved for "other transactions". The
		figure is recomputed from every submitted ``Send to Subcontractor`` entry for the Work
		Order, so it self-corrects on cancellation / reposting.

		Note: only qty-based reservations are handled here; serial/batch reservations are left to
		the existing material-transfer machinery.
		"""
		sent = self._subcontract_transferred_qty_by_item()

		entries = frappe.get_all(
			"Stock Reservation Entry",
			filters={"voucher_no": self.name, "voucher_type": "Work Order", "docstatus": 1},
			fields=["name", "item_code", "warehouse", "reservation_based_on"],
			order_by="creation",
		)

		for entry in entries:
			if entry.reservation_based_on == "Serial and Batch":
				continue

			key = (entry.item_code, entry.warehouse)
			sre = frappe.get_doc("Stock Reservation Entry", entry.name)

			# Cap at what is still reservable (qty not already delivered/consumed). Always set the
			# value -- including back to 0 when nothing (or less) is now sent -- so cancelling a
			# transfer restores the reservation.
			available = flt(sre.reserved_qty) - flt(sre.consumed_qty) - flt(sre.delivered_qty)
			qty_to_set = max(min(flt(sent.get(key, 0.0)), available), 0.0)
			if key in sent:
				sent[key] = flt(sent[key]) - qty_to_set

			if flt(sre.transferred_qty) == qty_to_set:
				continue

			sre.db_set("transferred_qty", qty_to_set, update_modified=False)
			sre.update_status()
			sre.update_reserved_stock_in_bin()
			sre.update_reserved_qty_in_voucher()

		self.reload()
		self.refresh_status()

	def _subcontract_transferred_qty_by_item(self):
		"""Qty sent to subcontractors for this Work Order, keyed by (item_code, source warehouse).

		The transfer Stock Entries are linked to the Work Order through its subcontracted Job Cards
		(Job Card -> Subcontracting Order / Purchase Order -> Send to Subcontractor entry), since the
		entry itself does not retain ``work_order``. Only submitted (docstatus 1) entries contribute,
		so a cancelled transfer drops out and the reservation is restored on the next recompute.
		"""
		job_cards = frappe.get_all(
			"Job Card", filters={"work_order": self.name, "is_subcontracted": 1}, pluck="name"
		)
		if not job_cards:
			return {}

		sco_names = frappe.get_all(
			"Subcontracting Order Item", filters={"job_card": ["in", job_cards]}, pluck="parent"
		)
		po_names = frappe.get_all(
			"Purchase Order Item", filters={"job_card": ["in", job_cards]}, pluck="parent"
		)
		if not sco_names and not po_names:
			return {}

		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")

		link = None
		if sco_names:
			link = ste.subcontracting_order.isin(list(set(sco_names)))
		if po_names:
			po_link = ste.purchase_order.isin(list(set(po_names)))
			link = po_link if link is None else (link | po_link)

		rows = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.select(ste_child.item_code, ste_child.s_warehouse, fn.Sum(ste_child.transfer_qty).as_("qty"))
			.where(
				(ste.docstatus == 1)
				& (ste.purpose == "Send to Subcontractor")
				& (ste_child.s_warehouse.isnotnull())
				& link
			)
			.groupby(ste_child.item_code, ste_child.s_warehouse)
		).run(as_dict=1)
		return {(d.item_code, d.s_warehouse): flt(d.qty) for d in rows}

	def remove_additional_items(self, stock_entry):
		for row in stock_entry.items:
			for item in self.required_items:
				if (row.original_item or row.item_code) == item.item_code and (
					row.name == item.voucher_detail_reference
				):
					item.delete()

	def add_additional_items(self, stock_entry):
		if frappe.db.get_single_value("Manufacturing Settings", "validate_components_quantities_per_bom"):
			return

		if stock_entry.purpose != "Material Transfer for Manufacture":
			return

		if stock_entry.job_card and frappe.get_cached_value(
			"Job Card", stock_entry.job_card, "is_corrective_job_card"
		):
			return

		required_items = [d.item_code for d in self.required_items]

		additional_items = frappe._dict()
		for row in stock_entry.items:
			item_code = row.original_item or row.item_code
			if item_code not in required_items:
				additional_items.setdefault(item_code, []).append(row)

		for item_code, rows in additional_items.items():
			for row in rows:
				child_row = self.append(
					"required_items",
					{
						"item_code": item_code,
						"source_warehouse": row.s_warehouse,
						"item_name": row.item_name,
						"required_qty": row.transfer_qty,
						"stock_uom": row.stock_uom,
						"rate": row.basic_rate,
						"amount": row.amount,
						"description": row.description,
						"docstatus": 1,
						"is_additional_item": 1,
						"voucher_detail_reference": row.name,
					},
				)

				child_row.insert()

			stock_entry.reload()


@frappe.whitelist()
def make_stock_reservation_entries(doc, items=None, is_transfer=True, notify=False):
	"""Whitelisted entry point: authorise the caller against the Work Order, then reserve."""
	if isinstance(doc, str):
		doc = parse_json(doc)
		doc = frappe.get_doc("Work Order", doc.get("name"))

	frappe.has_permission("Work Order", "write", doc=doc, throw=True)
	reserve_stock_for_work_order(doc, items, is_transfer, notify)


def reserve_stock_for_work_order(doc, items=None, is_transfer=True, notify=False):
	"""Reserve stock for a Work Order. Internal: no permission check, because the Work Order and
	Stock Entry lifecycles reach it for a user who need not hold Work Order write. The cancelled and
	closed branches unreserve, so the whitelisted entry point above needs the same right as the
	cancel sibling.
	"""
	is_transfer = cint(is_transfer)
	if items and isinstance(items, str):
		items = parse_json(items)

	sre = StockReservation(doc, items=items)
	if doc.docstatus == 2 or doc.status == "Closed":
		sre.cancel_stock_reservation_entries()
	elif doc.docstatus == 1:
		if doc.production_plan and is_transfer and has_reserved_stock("Production Plan", doc.production_plan):
			sre.transfer_reservation_entries_to(
				doc.production_plan, from_doctype="Production Plan", to_doctype="Work Order"
			)
		elif doc.subcontracting_inward_order and is_transfer:
			doc.set_qty_change()
			sre.transfer_reservation_entries_to(
				doc.subcontracting_inward_order,
				from_doctype="Subcontracting Inward Order",
				to_doctype="Work Order",
				against_fg_item=doc.subcontracting_inward_order_item,
				qty_change=doc.get("qty_change"),
			)
		else:
			sre_created = sre.make_stock_reservation_entries()
			if sre_created:
				frappe.msgprint(_("Stock Reservation Entries Created"), alert=True)

	doc.reload()
	doc.db_set("status", doc.get_status())


@frappe.whitelist()
def cancel_stock_reservation_entries(doc, sre_list):
	"""Whitelisted entry point: authorise the caller against the Work Order, then unreserve."""
	if isinstance(doc, str):
		doc = parse_json(doc)
		doc = frappe.get_doc("Work Order", doc.get("name"))

	frappe.has_permission("Work Order", "write", doc=doc, throw=True)
	if isinstance(sre_list, str):
		sre_list = parse_json(sre_list)

	unreserve_stock_for_work_order(doc, sre_list)


def unreserve_stock_for_work_order(doc, sre_list):
	"""Cancel a Work Order's stock reservations. Internal: no permission check, because the
	Stock Entry cancellation lifecycle reaches it for a user who need not hold Work Order write.
	"""
	sre = StockReservation(doc)
	sre.cancel_stock_reservation_entries(sre_list)

	doc.reload()
	doc.db_set("status", doc.get_status())


def get_sre_details(work_order):
	sre_details = frappe._dict()

	data = frappe.get_all(
		"Stock Reservation Entry",
		filters={"voucher_no": work_order, "docstatus": 1},
		fields=[
			"item_code",
			"warehouse",
			"reserved_qty",
			"transferred_qty",
			"consumed_qty",
			"voucher_detail_no",
		],
	)

	for row in data:
		if row.voucher_detail_no not in sre_details:
			sre_details.setdefault(row.voucher_detail_no, row)
		else:
			sre_details[row.voucher_detail_no].reserved_qty += row.reserved_qty
			sre_details[row.voucher_detail_no].transferred_qty += row.transferred_qty
			sre_details[row.voucher_detail_no].consumed_qty += row.consumed_qty

	return sre_details


def get_consumed_qty(work_order, item_code):
	stock_entry = frappe.qb.DocType("Stock Entry")
	stock_entry_detail = frappe.qb.DocType("Stock Entry Detail")

	query = (
		frappe.qb.from_(stock_entry)
		.inner_join(stock_entry_detail)
		.on(stock_entry_detail.parent == stock_entry.name)
		.select(fn.Sum(stock_entry_detail.transfer_qty).as_("qty"))
		.where(
			(stock_entry.work_order == work_order)
			& (stock_entry.purpose.isin(CONSUMPTION_PURPOSES))
			& (stock_entry.docstatus == 1)
			& (stock_entry_detail.s_warehouse.isnotnull())
			# an alternative item row belongs to the item it replaced, not to both item codes
			& (
				fn.Coalesce(fn.NullIf(stock_entry_detail.original_item, ""), stock_entry_detail.item_code)
				== item_code
			)
		)
	)

	result = query.run()

	return flt(result[0][0]) if result else 0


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
	wo_doc.track_semi_finished_goods = frappe.db.get_value("BOM", bom_no, "track_semi_finished_goods")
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


def get_template_rm_item(wo_doc, item_code):
	for row in wo_doc.required_items:
		if row.item_code == item_code:
			return row


@frappe.whitelist()
def check_if_scrap_warehouse_mandatory(bom_no):
	res = {"set_scrap_wh_mandatory": False}
	if bom_no:
		bom = frappe.get_doc("BOM", bom_no)

		if bom.has_scrap_items():
			res["set_scrap_wh_mandatory"] = True

	return res


@frappe.whitelist(methods=["POST"])
def set_work_order_ops(name: str):
	po = frappe.get_doc("Work Order", name)
	po.set_work_order_operations()
	po.save()


@frappe.whitelist()
def make_stock_entry(
	work_order_id: str,
	purpose: str,
	qty: float | None = None,
	target_warehouse: str | None = None,
	is_additional_transfer_entry: bool = False,
	source_stock_entry: str | None = None,
):
	work_order = frappe.get_doc("Work Order", work_order_id, check_permission="read")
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
	if purpose in ["Material Transfer for Manufacture", "Manufacture"]:
		stock_entry.subcontracting_inward_order = work_order.subcontracting_inward_order
	# accept 0 qty as well
	stock_entry.fg_completed_qty = (
		qty if qty is not None else (flt(work_order.qty) - flt(work_order.produced_qty))
	)

	if purpose == "Material Transfer for Manufacture":
		stock_entry.to_warehouse = wip_warehouse
		stock_entry.project = work_order.project
	else:
		stock_entry.from_warehouse = (
			wip_warehouse if work_order.uses_wip_warehouse else work_order.source_warehouse
		)
		stock_entry.to_warehouse = work_order.fg_warehouse
		stock_entry.project = work_order.project
		if work_order.bom_no:
			stock_entry.inspection_required = frappe.db.get_value(
				"BOM", work_order.bom_no, "inspection_required"
			)

	if purpose == "Disassemble":
		stock_entry.from_warehouse = work_order.fg_warehouse
		stock_entry.to_warehouse = target_warehouse or work_order.source_warehouse
		if source_stock_entry:
			stock_entry.source_stock_entry = source_stock_entry

	stock_entry.set_stock_entry_type()
	stock_entry.is_additional_transfer_entry = is_additional_transfer_entry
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

	already_disassembled = flt(frappe.db.get_value("Stock Entry", filters, [{"SUM": "fg_completed_qty"}]))

	return flt(
		flt(se.fg_completed_qty) - flt(se.process_loss_qty) - already_disassembled,
		frappe.get_precision("Stock Entry", "fg_completed_qty"),
	)


@frappe.whitelist()
def get_default_warehouse(company):
	require_permission("Company", company, "select")
	wip, fg, scrap = frappe.get_cached_value(
		"Company", company, ["default_wip_warehouse", "default_fg_warehouse", "default_scrap_warehouse"]
	)
	return {
		"wip_warehouse": wip,
		"fg_warehouse": fg,
		"scrap_warehouse": scrap,
	}


def distribute_transfers_over_rows(rows, qty_by_item_warehouse_and_operation):
	"""Split each transfer over the rows of its item, keeping a Job Card's transfer on its operation."""
	rows_by_item = {}
	for row in rows:
		rows_by_item.setdefault(row.item_code, []).append(row)

	qty_by_row = {row.name: 0.0 for row in rows}
	for key, qty in qty_by_item_warehouse_and_operation.items():
		item_code, warehouse, operation_row_id, operation = key
		item_rows = rows_by_item.get(item_code)
		if not item_rows:
			continue

		if operation:
			job_card_operation = frappe._dict(operation_row_id=operation_row_id, operation=operation)
			item_rows = [
				row for row in item_rows if is_row_of_operation(row, job_card_operation)
			] or item_rows

		share_by_row = {}
		matching_rows = [row for row in item_rows if row.source_warehouse == warehouse] or item_rows
		split_item_qty(matching_rows, flt(qty), share_by_row)
		for name, share in share_by_row.items():
			qty_by_row[name] += share

	return qty_by_row


def is_row_of_operation(row, operation):
	"""Whether a required item row belongs to a Job Card's operation."""
	if cint(row.operation_row_id) and cint(operation.operation_row_id):
		return cint(row.operation_row_id) == cint(operation.operation_row_id)

	return not row.operation or row.operation == operation.operation


def get_consumed_qty_by_work_order(work_orders):
	"""Return {work_order: {item_code: qty}} consumed by submitted stock entries, returns excluded."""
	ste = frappe.qb.DocType("Stock Entry")
	ste_child = frappe.qb.DocType("Stock Entry Detail")
	item_code = fn.Coalesce(fn.NullIf(ste_child.original_item, ""), ste_child.item_code)
	query = (
		frappe.qb.from_(ste)
		.inner_join(ste_child)
		.on(ste_child.parent == ste.name)
		.select(ste.work_order, item_code.as_("item_code"), fn.Sum(ste_child.transfer_qty).as_("qty"))
		.where(
			(ste.work_order.isin(work_orders))
			& (ste.purpose.isin(CONSUMPTION_PURPOSES))
			& (ste.docstatus == 1)
			& (ste_child.s_warehouse.isnotnull())
		)
		.groupby(ste.work_order, item_code)
	)

	consumed = {}
	for d in query.run(as_dict=1):
		consumed.setdefault(d.work_order, frappe._dict())[d.item_code] = flt(d.qty)
	return consumed


def distribute_over_rows(rows, qty_by_item):
	rows_by_item = {}
	for row in rows:
		rows_by_item.setdefault(row.item_code, []).append(row)

	qty_by_row = {}
	for item_code, item_rows in rows_by_item.items():
		split_item_qty(item_rows, flt(qty_by_item.get(item_code)), qty_by_row)
	return qty_by_row


def get_allowed_transfer_qty(required_qty, work_order=None, stock_uom=None):
	"""Required qty for the Work Order's target qty, plus the Transfer Extra Materials Percentage allowance."""
	extra_pct = flt(
		frappe.db.get_single_value("Manufacturing Settings", "transfer_extra_materials_percentage")
	)
	target_qty = (
		work_order.get_required_qty_for_target(required_qty, stock_uom) if work_order else flt(required_qty)
	)
	return target_qty + flt(required_qty) * extra_pct / 100


def split_item_qty(rows, qty, qty_by_row):
	required_qty = sum(flt(row.required_qty) for row in rows)
	remaining_qty = qty
	for row in rows[:-1]:
		share = qty * flt(row.required_qty) / required_qty if required_qty else 0.0
		qty_by_row[row.name] = share
		remaining_qty -= share
	qty_by_row[rows[-1].name] = remaining_qty


def set_item_details(row, previous_row):
	details = frappe.get_cached_value(
		"Item",
		row.item_code,
		["item_name", "description", "allow_alternative_item", "include_item_in_manufacturing"],
		as_dict=True,
	)
	# details the form fetched for the new item are kept, the user may have changed its checks
	if row.item_name != details.item_name or (previous_row and previous_row.item_name == row.item_name):
		row.update(details)


def is_edited_item(row, previous_rows, bom_items):
	if row.name in previous_rows:
		return previous_rows[row.name].item_code != row.item_code
	return not row.rate or not row.item_name or not find_bom_item(bom_items, row)


def find_bom_item(item_dict, row):
	for key in ((row.item_code, row.operation), (row.item_code, row.operation_row_id), row.item_code):
		if key in item_dict:
			return item_dict[key]


def get_batch_size_flags(operation_names):
	names = {name for name in operation_names if name}
	if not names:
		return {}

	return dict(
		frappe.get_all(
			"Operation",
			filters={"name": ["in", list(names)]},
			fields=["name", "create_job_card_based_on_batch_size"],
			as_list=True,
			limit_page_length=0,
		)
	)


def get_operation_time_per_unit(d, qty, units, exploded, batch_size_flags):
	is_per_batch = batch_size_flags.get(d.operation) or d.set_cost_based_on_bom_qty
	if is_per_batch and flt(d.batch_size):
		return d.time_in_mins * flt(units) / flt(d.batch_size)
	return d.time_in_mins * flt(qty) if exploded else d.time_in_mins / flt(qty)


def qty_against_sales_order(wo, plan_item):
	"""Good output a Work Order counts against its Sales Order, after recorded or planned process loss."""
	loss_percentage = IfNull(plan_item.process_loss_percentage, 0)
	planned_loss_qty = wo.qty * loss_percentage / 100
	recorded_loss_qty = counted_process_loss_qty(wo)
	loss_qty = Case().when(recorded_loss_qty > planned_loss_qty, recorded_loss_qty).else_(planned_loss_qty)
	output_qty = Case().when(wo.produced_qty > wo.qty - loss_qty, wo.produced_qty).else_(wo.qty - loss_qty)
	return Case().when(wo.status == "Closed", wo.produced_qty).else_(output_qty)


def counted_process_loss_qty(wo):
	return Case().when(wo.complete_work_order_based_on == "Manufactured Qty", 0).else_(wo.process_loss_qty)


def validate_status_change(work_order, status, allowed_statuses):
	if status not in allowed_statuses:
		frappe.throw(_("Work Order status cannot be set to {0}").format(frappe.bold(status)))

	if work_order.docstatus != 1:
		frappe.throw(_("Only a submitted Work Order can be closed, stopped or resumed"))


@frappe.whitelist(methods=["POST"])
def stop_unstop(work_order: str, status: str):
	"""Called from client side on Stop/Unstop event"""

	frappe.has_permission("Work Order", "write", throw=True)

	# the check above is doctype level, so on its own it lets a caller restricted to one company stop
	# another company's orders.
	pro_order = frappe.get_doc("Work Order", work_order, check_permission="write")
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
def make_job_card(work_order: str, operations: str | list, parent_bom: str | None = None):
	if isinstance(operations, str):
		operations = json.loads(operations)

	work_order = frappe.get_doc("Work Order", work_order)
	for row in operations:
		row = frappe._dict(row)
		row.update(get_operation_details(row.name, work_order, parent_bom))

		validate_operation_data(row)
		qty = row.get("qty")
		while qty > 0:
			qty = split_qty_based_on_batch_size(work_order, row, qty)
			if row.job_card_qty > 0:
				create_job_card(work_order, row, auto_create=True)


def get_operation_details(name, work_order, parent_bom):
	for row in work_order.operations:
		if row.name == name:
			return {
				"idx": row.idx,
				"workstation": row.workstation,
				"workstation_type": row.workstation_type,
				"source_warehouse": row.source_warehouse,
				"fg_warehouse": row.fg_warehouse,
				"wip_warehouse": row.wip_warehouse,
				"finished_good": row.finished_good,
				"bom_no": row.get("bom_no") or parent_bom,
				"is_subcontracted": row.get("is_subcontracted"),
				"output_qty": row.output_qty,
			}


@frappe.whitelist(methods=["POST"])
def close_work_order(work_order: str, status: str):
	frappe.has_permission("Work Order", "write", throw=True)

	# doctype level above, record level here — see stop_unstop()
	work_order = frappe.get_doc("Work Order", work_order, check_permission="write")
	validate_status_change(work_order, status, ("Closed",))
	if work_order.status == "Closed":
		frappe.throw(_("Work Order {0} is already Closed").format(work_order.name))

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


def get_operation_qty(work_order, operation):
	if work_order.get("track_semi_finished_goods") and flt(operation.get("output_qty")):
		return flt(operation.get("output_qty"))

	return flt(work_order.get("qty"))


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
		get_operation_qty(work_order, operation) - get_upstream_process_loss(work_order, operation),
		operation.precision("completed_qty"),
	)


def split_qty_based_on_batch_size(wo_doc, row, qty):
	if not cint(frappe.get_cached_value("Operation", row.operation, "create_job_card_based_on_batch_size")):
		row.batch_size = row.get("qty") or get_operation_qty(wo_doc, row)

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
			_("For operation {0}: Quantity ({1}) can not be greater than pending quantity({2})").format(
				frappe.bold(row.get("operation")),
				frappe.bold(row.get("qty")),
				frappe.bold(row.get("pending_qty")),
			)
		)


def create_job_card(work_order, row, enable_capacity_planning=False, auto_create=False):
	doc = frappe.new_doc("Job Card")
	qty = row.job_card_qty or work_order.get("qty", 0)
	if work_order.track_semi_finished_goods and work_order.uses_wip_warehouse and row.get("wip_warehouse"):
		wip_warehouse = row.get("wip_warehouse")
	elif work_order.uses_wip_warehouse:
		wip_warehouse = work_order.wip_warehouse or row.get("wip_warehouse")
	else:
		wip_warehouse = work_order.source_warehouse or row.get("source_warehouse")

	doc.update(
		{
			"work_order": work_order.name,
			"workstation_type": row.get("workstation_type"),
			"operation": row.get("operation"),
			"workstation": row.get("workstation"),
			"operation_row_id": cint(row.idx),
			"posting_date": nowdate(),
			"for_quantity": qty,
			"operation_id": row.get("name"),
			"bom_no": work_order.bom_no,
			"project": work_order.project,
			"company": work_order.company,
			"sequence_id": row.get("sequence_id"),
			"hour_rate": row.get("hour_rate"),
			"serial_no": row.get("serial_no"),
			"time_required": (row.get("time_in_mins", 0) / get_operation_qty(work_order, row)) * qty,
			"source_warehouse": row.get("source_warehouse") or work_order.get("source_warehouse"),
			"target_warehouse": row.get("fg_warehouse") or work_order.get("fg_warehouse"),
			"wip_warehouse": wip_warehouse,
			"skip_material_transfer": row.get("skip_material_transfer"),
			"backflush_from_wip_warehouse": row.get("backflush_from_wip_warehouse"),
			"finished_good": row.get("finished_good"),
			"semi_fg_bom": row.get("bom_no"),
			"is_subcontracted": row.get("is_subcontracted"),
		}
	)

	if work_order.track_semi_finished_goods or (
		work_order.transfer_material_against == "Job Card" and not work_order.skip_transfer
	):
		doc.get_required_items()

	if work_order.track_semi_finished_goods:
		doc.set_secondary_items()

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
def create_pick_list(source_name: str, target_doc: str | dict | None = None, for_qty: float | None = None):
	if for_qty is None:
		for_qty = frappe.parse_json(target_doc or "{}").get("for_qty")

	for_qty = _validated_for_qty(for_qty)
	work_order = frappe.get_doc("Work Order", source_name)
	allocation = _allocate_material_demand(work_order, for_qty / flt(work_order.qty))
	postprocess = partial(_set_pick_list_item_qty, allocation_by_item=allocation)

	doc = get_mapped_doc("Work Order", source_name, _pick_list_mapping(postprocess, allocation), target_doc)
	_validate_material_is_pending(doc.locations)
	doc.purpose = "Material Transfer for Manufacture"
	doc.for_qty = for_qty

	if not doc.pick_manually:
		doc.set_item_locations()

	return doc


def _pick_list_mapping(postprocess, allocation):
	return {
		"Work Order": {"doctype": "Pick List", "validation": {"docstatus": ["=", 1]}},
		"Work Order Item": {
			"doctype": "Pick List Item",
			"field_no_map": ["transferred_qty"],
			"postprocess": postprocess,
			"condition": lambda doc: _allocation_key(doc) in allocation,
		},
	}


def _allocate_material_demand(work_order, fraction):
	"""Fraction of each (item, warehouse, operation row) group's requirement, capped
	at the group's proportional share of the item's pending pool. Whole number UOMs
	round up, within the item's rounded up total and its unrounded pending qty."""
	required_by_item = {}
	target_by_item = {}
	covered_by_item = {}
	required_by_group = {}
	uom_by_item = {}
	for row in work_order.required_items:
		required_by_item[row.item_code] = required_by_item.get(row.item_code, 0.0) + flt(row.required_qty)
		target_by_item[row.item_code] = target_by_item.get(
			row.item_code, 0.0
		) + work_order.get_required_qty_for_target(row.required_qty, row.stock_uom)
		uom_by_item.setdefault(row.item_code, row.stock_uom)
		covered_by_item.setdefault(row.item_code, flt(row.requested_qty) + flt(row.picked_qty))
		covered_by_item[row.item_code] += flt(row.transferred_qty)
		key = _allocation_key(row)
		required_by_group[key] = required_by_group.get(key, 0.0) + flt(row.required_qty)

	precision = frappe.get_precision("Work Order Item", "required_qty")
	pending_pool = {
		item_code: flt(target_qty - covered_by_item[item_code], precision)
		for item_code, target_qty in target_by_item.items()
	}

	remaining_by_item = {
		item_code: min(
			_round_demand(required_qty * fraction, uom_by_item[item_code], precision),
			pending_pool[item_code],
		)
		for item_code, required_qty in required_by_item.items()
	}

	allocation = {}
	for key, required_qty in required_by_group.items():
		item_code = key[0]
		if required_by_item[item_code] <= 0:
			continue

		pool_share = pending_pool[item_code] * required_qty / required_by_item[item_code]
		qty = _round_demand(min(required_qty * fraction, pool_share), uom_by_item[item_code], precision)
		qty = min(qty, remaining_by_item[item_code])
		if qty > 0:
			allocation[key] = qty
			remaining_by_item[item_code] -= qty
	return allocation


def _round_demand(qty, stock_uom, precision):
	"""Whole number UOMs round up even a demand below field precision. Rounding to 9
	decimals first keeps float noise (30 * 0.1) from adding a unit."""
	if cint(frappe.get_cached_value("UOM", stock_uom, "must_be_whole_number")):
		return math.ceil(flt(qty, 9))
	return flt(qty, precision)


def _allocation_key(row):
	"""Manual rows have no operation_row_id; their operation label splits them."""
	return (row.item_code, row.source_warehouse, cint(row.operation_row_id) or row.operation)


def _merge_allocation_per_item(allocation):
	"""Material Request rejects repeated item codes unless Buying Settings allows them."""
	merged = {}
	key_by_item = {}
	for key, qty in allocation.items():
		item_code = key[0]
		if item_code in key_by_item:
			merged[key_by_item[item_code]] += qty
		else:
			key_by_item[item_code] = key
			merged[key] = qty
	return merged


def _validated_for_qty(for_qty):
	qty = flt(for_qty)
	if not math.isfinite(qty) or qty <= 0:
		frappe.throw(_("Quantity must be greater than zero."))
	return qty


def _validate_material_is_pending(rows):
	if not rows:
		frappe.throw(
			_("All required items have already been transferred, requested or picked."),
			title=_("No Pending Materials"),
		)


def _set_pick_list_item_qty(source, target, source_parent, allocation_by_item):
	qty = allocation_by_item.pop(_allocation_key(source), 0.0)
	if qty <= 0:
		target.delete()
		return

	target.qty = qty
	target.stock_qty = qty
	target.uom = frappe.get_value("Item", source.item_code, "stock_uom")
	target.stock_uom = target.uom
	target.conversion_factor = 1


def get_reserved_qty_for_production(
	item_code: str,
	warehouse: str,
	non_completed_production_plans: list | None = None,
	check_production_plan: bool = False,
) -> float:
	"""Get total reserved quantity for any item in specified warehouse"""
	wo = frappe.qb.DocType("Work Order")
	wo_item = frappe.qb.DocType("Work Order Item")
	stock_uom = frappe.get_cached_value("Item", item_code, "stock_uom")
	round_up = cint(frappe.get_cached_value("UOM", stock_uom, "must_be_whole_number"))
	required_qty = _target_required_qty(wo, wo_item, round_up)

	if check_production_plan:
		qty_field = wo_item.required_qty
	else:
		qty_field = Case()
		qty_field = qty_field.when((wo.skip_transfer == 0) & (wo_item.transferred_qty > required_qty), 0.0)
		qty_field = qty_field.when(wo.skip_transfer == 0, required_qty - wo_item.transferred_qty)
		qty_field = qty_field.when(wo_item.consumed_qty > required_qty, 0.0)
		qty_field = qty_field.else_(required_qty - wo_item.consumed_qty)
		# what Subcontracting Orders took over is their demand, not the Work Order's, even when they
		# send what the Work Order already transferred
		not_subcontracted = required_qty - wo_item.subcontracted_qty
		qty_field = (
			Case()
			.when(not_subcontracted <= 0, 0.0)
			.when(not_subcontracted < qty_field, not_subcontracted)
			.else_(qty_field)
		)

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
			& ((required_qty > wo_item.transferred_qty) | (required_qty > wo_item.consumed_qty))
			& ExistsCriterion(_earlier_operation_making_item(wo, wo_item)).negate()
		)

	if non_completed_production_plans:
		query = query.where(wo.production_plan.isin(non_completed_production_plans))

	return query.run()[0][0] or 0.0


def _target_required_qty(wo, wo_item, round_up):
	"""Required qty for the Work Order's target qty, which includes lost qty it makes again.
	A whole number UOM rounds it up, as `WorkOrder.get_required_qty_for_target` does."""
	target_required_qty = wo_item.required_qty * (wo.qty + wo.process_loss_qty) / wo.qty
	if round_up:
		target_required_qty = CustomFunction("CEIL", ["qty"])(target_required_qty)

	return (
		Case()
		.when(
			(wo.complete_work_order_based_on == "Manufactured Qty") & (wo.process_loss_qty > 0),
			target_required_qty,
		)
		.else_(wo_item.required_qty)
	)


def _earlier_operation_making_item(wo, wo_item):
	"""An earlier operation of the Work Order that makes the row's item for the operation using it."""
	operation = frappe.qb.DocType("Work Order Operation")
	return (
		frappe.qb.from_(operation)
		.select(operation.name)
		.where(
			(operation.parent == wo.name)
			& (operation.finished_good == wo_item.item_code)
			& (operation.idx < wo_item.operation_row_id)
		)
	)


@frappe.whitelist()
def make_material_request(
	source_name: str, target_doc: str | dict | None = None, for_qty: float | None = None
):
	frappe.has_permission("Material Request", "create", throw=True)

	if for_qty is None and frappe.flags.args:
		for_qty = frappe.flags.args.for_qty

	work_order = frappe.get_doc("Work Order", source_name)
	fraction = 1.0
	if for_qty is not None:
		fraction = _validated_for_qty(for_qty) / flt(work_order.qty)

	allocation = _allocate_material_demand(work_order, fraction)
	if not cint(frappe.db.get_single_value("Buying Settings", "allow_multiple_items")):
		allocation = _merge_allocation_per_item(allocation)
	postprocess = partial(_set_material_request_item, allocation_by_item=allocation)
	doc = get_mapped_doc(
		"Work Order", source_name, _material_request_mapping(postprocess, allocation), target_doc
	)
	_validate_material_is_pending(doc.items)
	doc.material_request_type = "Material Transfer"
	return doc


def _material_request_mapping(postprocess, allocation):
	return {
		"Work Order": {
			"doctype": "Material Request",
			"validation": {"docstatus": ["=", 1]},
			"field_map": {"name": "work_order"},
		},
		"Work Order Item": {
			"doctype": "Material Request Item",
			"field_map": [
				("stock_uom", "uom"),
				("source_warehouse", "from_warehouse"),
			],
			"postprocess": postprocess,
			"condition": lambda doc: _allocation_key(doc) in allocation,
		},
	}


def _set_material_request_item(source, target, source_parent, allocation_by_item):
	qty = allocation_by_item.pop(_allocation_key(source), 0.0)
	if qty <= 0:
		target.delete()
		return

	target.warehouse = source_parent.wip_warehouse
	target.qty = qty
	target.schedule_date = nowdate()


@frappe.whitelist()
def make_stock_return_entry(work_order: str):
	from erpnext.stock.doctype.stock_entry.stock_entry import get_available_materials

	wo_doc = frappe.get_doc("Work Order", work_order, check_permission="read")
	non_consumed_items = get_available_materials(work_order)
	if not non_consumed_items:
		return

	stock_entry = frappe.new_doc("Stock Entry")
	stock_entry.from_bom = 1
	stock_entry.is_return = 1
	stock_entry.work_order = work_order
	stock_entry.company = wo_doc.company
	stock_entry.purpose = "Material Transfer for Manufacture"
	stock_entry.bom_no = wo_doc.bom_no
	stock_entry.add_transfered_raw_materials_in_items()
	stock_entry.set_stock_entry_type()

	return stock_entry


def get_row_wise_serial_batch(work_order, purpose=None):
	if not purpose:
		purpose = "Material Transfer for Manufacture"

	purposes = [purpose] if isinstance(purpose, str) else purpose
	stock_entries = frappe.get_all(
		"Stock Entry",
		filters={
			"work_order": work_order,
			"purpose": ("in", purposes),
			"docstatus": 1,
		},
		pluck="name",
	)

	serial_batch_entries = frappe.get_all(
		"Serial and Batch Bundle",
		fields=[
			"`tabSerial and Batch Entry`.`serial_no`",
			"`tabSerial and Batch Entry`.`batch_no`",
			"`tabSerial and Batch Entry`.`qty`",
			"`tabSerial and Batch Bundle`.`warehouse`",
			"`tabSerial and Batch Bundle`.`item_code`",
			"`tabSerial and Batch Bundle`.`voucher_detail_no`",
		],
		filters=[
			["Serial and Batch Bundle", "voucher_type", "=", "Stock Entry"],
			["Serial and Batch Bundle", "voucher_no", "in", stock_entries],
			["Serial and Batch Bundle", "voucher_detail_no", "is", "set"],
			["Serial and Batch Bundle", "docstatus", "<", 2],
			["Serial and Batch Bundle", "is_cancelled", "=", 0],
			["Serial and Batch Entry", "qty", "<", 0],
		],
	)

	row_wise_serial_batch = {}
	for entry in serial_batch_entries:
		key = (entry.item_code, entry.warehouse)
		if key not in row_wise_serial_batch:
			row_wise_serial_batch[key] = frappe._dict(
				{
					"serial_nos": set(),
					"batch_nos": defaultdict(float),
				}
			)

		details = row_wise_serial_batch[key]
		if entry.serial_no:
			details.serial_nos.add(entry.serial_no)
		if entry.batch_no:
			details.batch_nos[entry.batch_no] += abs(entry.qty)

	return row_wise_serial_batch


def release_unused_inward_reservations(
	scio: str, short_qty: dict[str, float], lower_voucher_qty: bool = False
) -> None:
	"""Give each inward order row back, up to its `short_qty`, the customer material Work Orders hold beyond their required or used qty; `lower_voucher_qty` when that material is gone for good."""
	precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
	sres = get_inward_reservations(scio, list(short_qty))
	unused_qty = get_unused_inward_qty(sres)
	for sre in sres:
		release_qty = flt(
			min(
				sre.reserved_qty - sre.used_qty,
				unused_qty[sre.voucher_detail_no],
				short_qty[sre.from_voucher_detail_no],
			),
			precision,
		)
		if release_qty <= 0:
			continue

		released_qty = release_inward_reservation(sre, release_qty, lower_voucher_qty)
		unused_qty[sre.voucher_detail_no] -= released_qty
		short_qty[sre.from_voucher_detail_no] -= released_qty


def restore_inward_reservations(scio: str, return_qty: dict[str, float]) -> None:
	"""Give Work Orders back, up to `return_qty` per inward order row, the customer material a return released from them."""
	precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
	free_qty = get_sre_reserved_qty_details_for_voucher("Subcontracting Inward Order", scio)
	for sre in get_inward_reservations(scio, list(return_qty)):
		restore_qty = flt(
			min(
				sre.voucher_qty - sre.reserved_qty,
				flt(free_qty.get(sre.from_voucher_detail_no)),
				return_qty[sre.from_voucher_detail_no],
			),
			precision,
		)
		if restore_qty <= 0:
			continue

		release_inward_reservation(sre, -restore_qty)
		free_qty[sre.from_voucher_detail_no] -= restore_qty
		return_qty[sre.from_voucher_detail_no] -= restore_qty


def get_unused_inward_qty(sres: list[dict]) -> dict[str, float]:
	"""Reserved qty of each Work Order row beyond its need."""
	sres_by_row = defaultdict(list)
	for sre in sres:
		sres_by_row[sre.voucher_detail_no].append(sre)

	unused_qty = {}
	for voucher_detail_no, rows in sres_by_row.items():
		needed_qty = max(rows[0].required_qty, sum(row.used_qty for row in rows))
		unused_qty[voucher_detail_no] = sum(row.reserved_qty for row in rows) - needed_qty

	return unused_qty


def get_inward_reservations(scio: str, scio_details: list[str]) -> list[dict]:
	"""Qty based Work Order reservations taken from these inward order rows, newest first, locked for update."""
	sre = frappe.qb.DocType("Stock Reservation Entry")
	wo_item = frappe.qb.DocType("Work Order Item")
	return (
		frappe.qb.from_(sre)
		.inner_join(wo_item)
		.on(wo_item.name == sre.voucher_detail_no)
		.select(
			sre.name,
			sre.voucher_detail_no,
			sre.from_voucher_detail_no,
			sre.reserved_qty,
			sre.voucher_qty,
			(sre.delivered_qty + sre.transferred_qty + sre.consumed_qty).as_("used_qty"),
			wo_item.required_qty,
		)
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == "Work Order")
			& (sre.from_voucher_type == "Subcontracting Inward Order")
			& (sre.reservation_based_on == "Qty")
			& (sre.from_voucher_no == scio)
			& (sre.from_voucher_detail_no.isin(scio_details))
		)
		.orderby(sre.creation, order=Order.desc)
		.for_update()
	).run(as_dict=True)


def release_inward_reservation(sre: dict, qty: float, lower_voucher_qty: bool = False) -> float:
	"""Lower a Work Order reservation by `qty` (raise it when negative), not below what it used, and give the change back to the inward order reservation it came from."""
	doc = frappe.get_doc("Stock Reservation Entry", sre.name, for_update=True)
	used_qty = doc.delivered_qty + doc.transferred_qty + doc.consumed_qty
	reserved_qty = flt(max(doc.reserved_qty - qty, used_qty), doc.precision("reserved_qty"))
	released_qty = doc.reserved_qty - reserved_qty
	doc.db_set("reserved_qty", reserved_qty, update_modified=False)
	if lower_voucher_qty:
		doc.db_set(
			"voucher_qty",
			flt(doc.voucher_qty - released_qty, doc.precision("voucher_qty")),
			update_modified=False,
		)
	doc.update_status()
	doc.update_reserved_qty_in_voucher()
	doc.update_delivered_qty_in_from_voucher_reservations()
	doc.update_reserved_stock_in_bin()
	return released_qty


@frappe.request_cache
def get_hour_rate(workstation):
	return frappe.get_cached_value("Workstation", workstation, "hour_rate") or 0.0


def get_process_manufacturing_boms(boms: list[str]) -> set[str]:
	boms = [bom for bom in boms if bom]
	if not boms:
		return set()

	bom = frappe.qb.DocType("BOM")
	creator = frappe.qb.DocType("BOM Creator")
	return set(
		frappe.qb.from_(bom)
		.inner_join(creator)
		.on(creator.name == bom.bom_creator)
		.select(bom.name)
		.where(bom.name.isin(boms) & (creator.manufacturing_type == "Process"))
		.run(pluck=True)
	)
