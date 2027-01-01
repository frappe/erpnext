# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import copy
import json
from collections import defaultdict
from decimal import ROUND_CEILING, Decimal

import frappe
from frappe import _, msgprint
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder import Case
from frappe.query_builder.functions import IfNull, Max, Sum
from frappe.utils import (
	add_days,
	ceil,
	cint,
	comma_and,
	flt,
	get_filtered_list_link,
	get_link_to_form,
	getdate,
	now,
	now_datetime,
	nowdate,
	parse_json,
)
from frappe.utils.csvutils import build_csv_response
from pypika.terms import ExistsCriterion

import erpnext
from erpnext.deprecation_dumpster import deprecated
from erpnext.manufacturing.doctype.bom.bom import get_children as get_bom_children
from erpnext.manufacturing.doctype.bom.bom import validate_production_bom
from erpnext.manufacturing.doctype.production_plan.work_order_quantities import (
	ProductionPlanWorkOrderQuantities,
)
from erpnext.manufacturing.doctype.work_order.work_order import get_item_details
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.stock.doctype.item.item import get_item_defaults, get_uom_conv_factor
from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
	StockReservation,
	clear_reserve_stock_if_disabled,
)
from erpnext.stock.get_item_details import get_conversion_factor
from erpnext.stock.utils import get_or_make_bin, validate_warehouse_company
from erpnext.utilities.query import get_user_permission_conditions_qb
from erpnext.utilities.transaction_base import validate_uom_is_integer


class ProductionPlan(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.manufacturing.doctype.material_request_plan_item.material_request_plan_item import (
			MaterialRequestPlanItem,
		)
		from erpnext.manufacturing.doctype.production_plan_item.production_plan_item import ProductionPlanItem
		from erpnext.manufacturing.doctype.production_plan_item_reference.production_plan_item_reference import (
			ProductionPlanItemReference,
		)
		from erpnext.manufacturing.doctype.production_plan_material_request.production_plan_material_request import (
			ProductionPlanMaterialRequest,
		)
		from erpnext.manufacturing.doctype.production_plan_material_request_warehouse.production_plan_material_request_warehouse import (
			ProductionPlanMaterialRequestWarehouse,
		)
		from erpnext.manufacturing.doctype.production_plan_sales_order.production_plan_sales_order import (
			ProductionPlanSalesOrder,
		)
		from erpnext.manufacturing.doctype.production_plan_sub_assembly_item.production_plan_sub_assembly_item import (
			ProductionPlanSubAssemblyItem,
		)

		amended_from: DF.Link | None
		combine_items: DF.Check
		combine_sub_items: DF.Check
		company: DF.Link
		consider_minimum_order_qty: DF.Check
		consider_process_loss: DF.Check
		customer: DF.Link | None
		for_warehouse: DF.Link | None
		from_date: DF.Date | None
		from_delivery_date: DF.Date | None
		get_items_from: DF.Literal["", "Sales Order", "Material Request"]
		ignore_existing_ordered_qty: DF.Check
		include_non_stock_items: DF.Check
		include_safety_stock: DF.Check
		include_subcontracted_items: DF.Check
		item_code: DF.Link | None
		material_requests: DF.Table[ProductionPlanMaterialRequest]
		mr_items: DF.Table[MaterialRequestPlanItem]
		naming_series: DF.Literal["MFG-PP-.YYYY.-"]
		po_items: DF.Table[ProductionPlanItem]
		posting_date: DF.Date
		prod_plan_references: DF.Table[ProductionPlanItemReference]
		project: DF.Link | None
		raw_material_group_warehouse: DF.Link | None
		reserve_stock: DF.Check
		sales_order_status: DF.Literal["", "To Deliver and Bill", "To Bill", "To Deliver"]
		sales_orders: DF.Table[ProductionPlanSalesOrder]
		skip_available_sub_assembly_item: DF.Check
		status: DF.Literal[
			"",
			"Draft",
			"Submitted",
			"Not Started",
			"In Process",
			"Completed",
			"Closed",
			"Cancelled",
			"Material Requested",
		]
		sub_assembly_items: DF.Table[ProductionPlanSubAssemblyItem]
		sub_assembly_warehouse: DF.Link | None
		to_date: DF.Date | None
		to_delivery_date: DF.Date | None
		total_planned_qty: DF.Float
		total_produced_qty: DF.Float
		warehouse: DF.Link | None
		warehouses: DF.TableMultiSelect[ProductionPlanMaterialRequestWarehouse]
	# end: auto-generated types

	def onload(self):
		self.set_onload(
			"enable_stock_reservation",
			frappe.db.get_single_value("Stock Settings", "enable_stock_reservation"),
		)

		if self.docstatus == 1:
			self.set_onload(
				"pending_work_order_qty",
				ProductionPlanWorkOrderQuantities(self.name).get_pending_quantities(self),
			)

	def on_discard(self):
		self.db_set("status", "Cancelled")

	def validate(self):
		self.set_pending_qty_in_row_without_reference()
		self.set_process_loss_percentage()
		self.calculate_total_planned_qty()
		self.set_status()
		self._rename_temporary_references()
		validate_uom_is_integer(self, "stock_uom", "planned_qty")
		self.validate_data()
		self.validate_sales_orders()
		self.validate_material_request_type()
		self.validate_raw_material_group_warehouse()
		self.validate_warehouse_belongs_to_company()
		clear_reserve_stock_if_disabled(self)
		self.enable_auto_reserve_stock()

	def validate_warehouse_belongs_to_company(self):
		warehouses = {self.for_warehouse, self.sub_assembly_warehouse}
		warehouses.update(row.warehouse for row in self.po_items)
		warehouses.update(row.fg_warehouse for row in self.sub_assembly_items)
		for row in self.mr_items:
			warehouses.update((row.warehouse, row.from_warehouse))

		for warehouse in warehouses:
			if warehouse:
				validate_warehouse_company(warehouse, self.company)

	def validate_raw_material_group_warehouse(self):
		if not self.raw_material_group_warehouse:
			return

		group = frappe.db.get_value(
			"Warehouse",
			{"name": self.raw_material_group_warehouse, "is_group": 1, "company": self.company},
			["lft", "rgt"],
			as_dict=True,
		)
		if not group:
			frappe.throw(
				_("{0} must be a group warehouse of company {1}.").format(
					frappe.bold(_("Raw Material Group Warehouse")), frappe.bold(self.company)
				)
			)

		if self.for_warehouse and not frappe.db.exists(
			"Warehouse",
			{"name": self.for_warehouse, "is_group": 0, "lft": (">", group.lft), "rgt": ("<", group.rgt)},
		):
			frappe.throw(
				_("For Warehouse {0} must be a non-group warehouse under {1}.").format(
					frappe.bold(self.for_warehouse), frappe.bold(self.raw_material_group_warehouse)
				)
			)

	def enable_auto_reserve_stock(self):
		if self.is_new() and frappe.db.get_single_value("Stock Settings", "auto_reserve_stock"):
			self.reserve_stock = 1

	def validate_material_request_type(self):
		for row in self.get("mr_items"):
			if row.from_warehouse and row.material_request_type != "Material Transfer":
				row.from_warehouse = ""

	@frappe.whitelist()
	def validate_sales_orders(self, sales_order=None):
		sales_orders = []

		if sales_order:
			sales_orders.append(sales_order)
		else:
			sales_orders = [row.sales_order for row in self.sales_orders if row.sales_order]

		data = sales_order_query(filters={"company": self.company, "sales_orders": sales_orders})

		title = _("Nothing to Produce")
		if not data and sales_orders:
			msg = _("No items are available in the sales order {0} for production").format(sales_orders[0])
			if len(sales_orders) > 1:
				sales_orders = ", ".join(sales_orders)
				msg = _("No items are available in sales orders {0} for production").format(sales_orders)

			frappe.throw(msg, title=title)

		data = [d[0] for d in data]

		for sales_order in sales_orders:
			if sales_order not in data:
				frappe.throw(
					_("No items are available in the sales order {0} for production").format(sales_order),
					title=title,
				)

	def set_pending_qty_in_row_without_reference(self):
		"Set Pending Qty in independent rows (not from SO or MR)."
		if self.docstatus > 0:  # set only to initialise value before submit
			return

		for item in self.po_items:
			if not item.get("sales_order") or not item.get("material_request"):
				item.pending_qty = item.planned_qty

	def set_process_loss_percentage(self):
		for item in self.po_items:
			item.process_loss_percentage = get_plan_process_loss_percentage(self, item.bom_no)

	def calculate_total_planned_qty(self):
		self.total_planned_qty = 0
		for d in self.po_items:
			self.total_planned_qty += flt(d.planned_qty)

	def validate_data(self):
		templates = frappe.get_all(
			"Item",
			filters={"name": ("in", [d.item_code for d in self.po_items]), "has_variants": 1},
			pluck="name",
		)
		for d in self.get("po_items"):
			if d.item_code in templates:
				frappe.throw(
					_("Row #{0}: Item Template {1} cannot be planned.").format(
						d.idx, frappe.bold(d.item_code)
					)
				)

			if not d.bom_no:
				frappe.throw(_("Please select BOM for Item in Row {0}").format(d.idx))

			if not flt(d.planned_qty):
				frappe.throw(
					_("Row #{0}: Planned Qty must be greater than 0 for Item {1}.").format(
						d.idx, frappe.bold(d.item_code)
					)
				)

		self.validate_boms()

	def validate_boms(self):
		"""Each BOM must produce the item of its row."""
		boms = dict.fromkeys((d.item_code, d.bom_no) for d in self.po_items)
		boms.update(dict.fromkeys((d.production_item, d.bom_no) for d in self.sub_assembly_items if d.bom_no))
		for item_code, bom_no in boms:
			validate_production_bom(item_code, bom_no)

	def _rename_temporary_references(self):
		"""po_items and sub_assembly_items items are both constructed client side without saving.

		Attempt to fix linkages by using temporary names to map final row names.
		"""
		reset_shared_temporary_names(self.po_items)
		new_name_map = {d.temporary_name: d.name for d in self.po_items if d.temporary_name}
		actual_names = {d.name for d in self.po_items}

		for sub_assy in self.sub_assembly_items:
			if sub_assy.production_plan_item not in actual_names:
				sub_assy.production_plan_item = new_name_map.get(sub_assy.production_plan_item)

	@frappe.whitelist()
	def get_open_sales_orders(self):
		"""Pull sales orders  which are pending to deliver based on criteria selected"""
		open_so = get_sales_orders(self)
		self.add_so_in_table(open_so)
		if not open_so:
			frappe.msgprint(_("Sales orders are not available for production"))

	def add_so_in_table(self, open_so):
		"""Add sales orders in the table"""
		self.set("sales_orders", [])

		for data in open_so:
			self.append(
				"sales_orders",
				{
					"sales_order": data.name,
					"sales_order_date": data.transaction_date,
					"customer": data.customer,
					"grand_total": data.base_grand_total,
				},
			)

	@frappe.whitelist()
	def get_pending_material_requests(self):
		"""Pull Material Requests that are pending based on criteria selected"""

		bom = frappe.qb.DocType("BOM")
		mr = frappe.qb.DocType("Material Request")
		mr_item = frappe.qb.DocType("Material Request Item")

		pending_mr_query = (
			frappe.qb.from_(mr)
			.from_(mr_item)
			.select(mr.name, mr.transaction_date)
			.distinct()
			.where(
				(mr_item.parent == mr.name)
				& (mr.material_request_type == "Manufacture")
				& (mr.docstatus == 1)
				& (mr.status != "Stopped")
				& (mr.company == self.company)
				& (mr_item.stock_qty > IfNull(mr_item.ordered_qty, 0))
				& (mr_item.stock_qty > IfNull(get_mr_item_planned_qty_query(mr_item), 0))
				& (
					ExistsCriterion(
						frappe.qb.from_(bom)
						.select(bom.name)
						.where((bom.item == mr_item.item_code) & (bom.is_active == 1))
					)
				)
			)
		)

		if self.from_date:
			pending_mr_query = pending_mr_query.where(mr.transaction_date >= self.from_date)

		if self.to_date:
			pending_mr_query = pending_mr_query.where(mr.transaction_date <= self.to_date)

		if self.warehouse:
			pending_mr_query = pending_mr_query.where(mr_item.warehouse == self.warehouse)

		if self.item_code:
			pending_mr_query = pending_mr_query.where(mr_item.item_code == self.item_code)

		pending_mr = pending_mr_query.run(as_dict=True)

		self.add_mr_in_table(pending_mr)

	def add_mr_in_table(self, pending_mr):
		"""Add Material Requests in the table"""
		self.set("material_requests", [])

		for data in pending_mr:
			self.append(
				"material_requests",
				{"material_request": data.name, "material_request_date": data.transaction_date},
			)

	@frappe.whitelist()
	def combine_so_items(self):
		if self.combine_items and self.po_items and len(self.po_items) > 0:
			items = []
			for row in self.po_items:
				items.append(
					frappe._dict(
						{
							"parent": row.sales_order,
							"name": row.sales_order_item,
							"parent_item": row.product_bundle_item,
							"item_code": row.item_code,
							"warehouse": row.warehouse,
							"qty": row.pending_qty,
							"pending_qty": row.pending_qty,
							"conversion_factor": 1.0,
							"description": row.description,
							"bom_no": row.bom_no,
						}
					)
				)

			self.set("po_items", [])
			self.add_items(items)
		else:
			self.get_items()

	@frappe.whitelist()
	def get_items(self):
		self.set("po_items", [])
		if self.get_items_from == "Sales Order":
			self.get_so_items()

		elif self.get_items_from == "Material Request":
			self.get_mr_items()

	def get_so_mr_list(self, field, table):
		"""Returns a list of Sales Orders or Material Requests from the respective tables"""
		so_mr_list = [d.get(field) for d in self.get(table) if d.get(field)]
		return so_mr_list

	def get_bom_item_condition(self):
		"""Check if Item or if its Template has a BOM."""
		bom_item_condition = None
		has_bom = frappe.db.exists({"doctype": "BOM", "item": self.item_code, "docstatus": 1})

		if not has_bom:
			bom = frappe.qb.DocType("BOM")
			template_item = frappe.db.get_value("Item", self.item_code, ["variant_of"])
			bom_item_condition = bom.item == template_item or None

		return bom_item_condition

	def get_so_items(self):
		# Check for empty table or empty rows
		if not self.get("sales_orders") or not self.get_so_mr_list("sales_order", "sales_orders"):
			frappe.throw(_("Please fill the Sales Orders table"), title=_("Sales Orders Required"))

		so_list = self.get_so_mr_list("sales_order", "sales_orders")

		bom = frappe.qb.DocType("BOM")
		so_item = frappe.qb.DocType("Sales Order Item")

		items_subquery = get_item_or_template_bom_query(bom, so_item)
		items_query = (
			frappe.qb.from_(so_item)
			.select(
				so_item.parent,
				so_item.item_code,
				so_item.warehouse,
				(so_item.stock_qty - _reserved_qty_from_stock(so_item)).as_("qty"),
				_reserved_work_order_output_qty(so_item).as_("reserved_work_order_output_qty"),
				so_item.work_order_qty,
				so_item.production_plan_qty,
				so_item.delivered_qty,
				so_item.conversion_factor,
				so_item.description,
				so_item.name,
				so_item.idx,
				so_item.bom_no,
			)
			.distinct()
			.where(
				(so_item.parent.isin(so_list))
				& (so_item.docstatus == 1)
				& ((so_item.stock_qty - _reserved_qty_from_stock(so_item)) > so_item.work_order_qty)
				& ((so_item.stock_qty - _reserved_qty_from_stock(so_item)) > so_item.production_plan_qty)
			)
		)

		if self.item_code and frappe.db.exists("Item", self.item_code):
			items_query = items_query.where(so_item.item_code == self.item_code)
			items_subquery = items_subquery.where(
				self.get_bom_item_condition() or bom.item == so_item.item_code
			)

		items_query = items_query.where(ExistsCriterion(items_subquery))

		items = items_query.run(as_dict=True)

		precision = frappe.get_precision("Production Plan Item", "planned_qty")
		for item in items:
			# Reserved Work Order output is not delivered yet, so deliveries come on top of it
			delivered_or_reserved_qty = flt(item.delivered_qty) * item.conversion_factor + flt(
				item.reserved_work_order_output_qty
			)
			pending_qty = flt(item.qty) - max(item.work_order_qty, delivered_or_reserved_qty, 0)
			item.pending_qty = flt(
				max(min(pending_qty, flt(item.qty) - flt(item.production_plan_qty)), 0), precision
			)

		pi = frappe.qb.DocType("Packed Item")

		per_bundle = pi.qty / so_item.qty
		work_order_qty = so_item.work_order_qty * per_bundle
		# reserved stock may be Work Order output, so like deliveries it overlaps work_order_qty
		delivered_or_reserved_qty = so_item.delivered_qty * per_bundle + _reserved_packed_item_qty(pi)
		pending_qty = pi.qty - (
			frappe.qb.terms.Case()
			.when(work_order_qty > delivered_or_reserved_qty, work_order_qty)
			.else_(delivered_or_reserved_qty)
		)

		packed_items_query = (
			frappe.qb.from_(so_item)
			.from_(pi)
			.select(
				pi.parent,
				pi.name.as_("packed_item"),
				pi.item_code,
				pi.warehouse.as_("warehouse"),
				pending_qty.as_("pending_qty"),
				pi.qty,
				pi.parent_item,
				pi.description,
				so_item.name,
				so_item.idx,
				pi.idx.as_("packed_item_idx"),
			)
			.distinct()
			.where(
				(so_item.parent == pi.parent)
				& (so_item.docstatus == 1)
				& (pi.parent_detail_docname == so_item.name)
				& (so_item.parent.isin(so_list))
				& (
					(
						(so_item.work_order_qty > so_item.delivered_qty)
						& (so_item.qty > so_item.work_order_qty)
					)
					| (
						(so_item.work_order_qty <= so_item.delivered_qty)
						& (so_item.qty > so_item.delivered_qty)
					)
				)
				& (
					ExistsCriterion(
						frappe.qb.from_(bom)
						.select(bom.name)
						.where((bom.item == pi.item_code) & (bom.is_active == 1))
					)
				)
			)
		)

		if self.item_code:
			packed_items_query = packed_items_query.where(so_item.item_code == self.item_code)

		packed_items = packed_items_query.run(as_dict=True)
		_set_packed_item_pending_qty(packed_items)

		self.add_items(
			sorted(items + packed_items, key=lambda item: (item.parent, item.idx, item.packed_item_idx or 0))
		)
		self.calculate_total_planned_qty()

	def get_mr_items(self):
		# Check for empty table or empty rows
		if not self.get("material_requests") or not self.get_so_mr_list(
			"material_request", "material_requests"
		):
			frappe.throw(_("Please fill the Material Requests table"), title=_("Material Requests Required"))

		mr_list = self.get_so_mr_list("material_request", "material_requests")

		bom = frappe.qb.DocType("BOM")
		mr_item = frappe.qb.DocType("Material Request Item")

		items_query = (
			frappe.qb.from_(mr_item)
			.select(
				mr_item.parent,
				mr_item.name,
				mr_item.item_code,
				mr_item.warehouse,
				mr_item.description,
				mr_item.bom_no,
				# ordered_qty of a Manufacture request is the Work Order qty in stock UOM
				(mr_item.stock_qty - mr_item.ordered_qty).as_("pending_qty"),
				mr_item.stock_qty,
				IfNull(get_mr_item_planned_qty_query(mr_item), 0).as_("planned_qty"),
			)
			.distinct()
			.where(
				(mr_item.parent.isin(mr_list))
				& (mr_item.docstatus == 1)
				& (mr_item.stock_qty > mr_item.ordered_qty)
				& (
					ExistsCriterion(
						frappe.qb.from_(bom)
						.select(bom.name)
						.where((bom.item == mr_item.item_code) & (bom.is_active == 1))
					)
				)
			)
		)

		if self.item_code:
			items_query = items_query.where(mr_item.item_code == self.item_code)

		items = items_query.run(as_dict=True)
		for item in items:
			item.pending_qty = max(min(flt(item.pending_qty), flt(item.stock_qty) - flt(item.planned_qty)), 0)

		self.add_items(items)
		self.calculate_total_planned_qty()

	def add_items(self, items):
		if self.combine_items:
			# a combined row is linked to a product bundle only if all its lines are
			items = sorted(items, key=lambda item: bool(item.parent_item))

		refs = {}
		for data in items:
			if not data.pending_qty:
				continue

			item_details = get_item_details(data.item_code, throw=False)
			bom_no = data.bom_no or item_details and item_details.get("bom_no") or ""
			if not bom_no:
				continue

			if self.combine_items:
				if bom_no in refs:
					refs[bom_no]["so_details"].append(
						{"sales_order": data.parent, "sales_order_item": data.name, "qty": data.pending_qty}
					)
					refs[bom_no]["qty"] += data.pending_qty
					continue

				else:
					refs[bom_no] = {
						"qty": data.pending_qty,
						"po_item_ref": data.name,
						"so_details": [],
					}
					refs[bom_no]["so_details"].append(
						{"sales_order": data.parent, "sales_order_item": data.name, "qty": data.pending_qty}
					)

			pi = self.append(
				"po_items",
				{
					"warehouse": data.warehouse,
					"item_code": data.item_code,
					"description": data.description or item_details.description,
					"stock_uom": item_details and item_details.stock_uom or "",
					"bom_no": bom_no,
					"planned_qty": data.pending_qty,
					"pending_qty": data.pending_qty,
					"planned_start_date": now_datetime(),
					"product_bundle_item": data.parent_item,
				},
			)
			pi._set_defaults()

			if self.get_items_from == "Sales Order":
				pi.sales_order = data.parent
				pi.sales_order_item = data.name
				pi.sales_order_packed_item = data.get("packed_item")
				pi.description = data.description

			elif self.get_items_from == "Material Request":
				pi.material_request = data.parent
				pi.material_request_item = data.name
				pi.description = data.description

		if refs:
			# clear the Sales Order and add references only on rows that combine several order lines
			combined = {
				bom_no: ref
				for bom_no, ref in refs.items()
				if len({detail["sales_order_item"] for detail in ref["so_details"]}) > 1
			}
			for po_item in self.po_items:
				ref = refs[po_item.bom_no]
				po_item.planned_qty = ref["qty"]
				po_item.pending_qty = ref["qty"]
				if len(ref["so_details"]) > 1:
					po_item.sales_order_packed_item = ""
				if po_item.bom_no in combined:
					po_item.sales_order = ""
			self.add_pp_ref(combined)

	def add_pp_ref(self, refs):
		for bom_no in refs:
			for so_detail in refs[bom_no]["so_details"]:
				self.append(
					"prod_plan_references",
					{
						"item_reference": refs[bom_no]["po_item_ref"],
						"sales_order": so_detail["sales_order"],
						"sales_order_item": so_detail["sales_order_item"],
						"qty": so_detail["qty"],
					},
				)

	def calculate_total_produced_qty(self):
		self.total_produced_qty = 0
		for d in self.po_items:
			self.total_produced_qty += flt(d.produced_qty)

		self.db_set("total_produced_qty", self.total_produced_qty, update_modified=False)

	def update_produced_pending_qty(self, produced_qty, production_plan_item):
		for data in self.po_items:
			if data.name == production_plan_item:
				data.produced_qty = produced_qty
				data.pending_qty = flt(data.planned_qty - produced_qty)
				data.db_update()

		self.calculate_total_produced_qty()
		self.update_status_and_bin_qty()

	def update_status_and_bin_qty(self):
		previous_status = self.status
		self.set_status()
		self.db_set("status", self.status)
		if previous_status != self.status and "Completed" in (previous_status, self.status):
			self.update_bin_qty()

	def before_submit(self):
		self.validate_sales_order_planned_qty()
		self.validate_bundle_component_planned_qty()

	def validate_sales_order_planned_qty(self):
		planned_qty = self.get_so_item_planned_qty()
		if not planned_qty:
			return

		already_planned = self.get_so_wise_planned_qty(list({key[0] for key in planned_qty}))
		so_items = self.get_so_items_to_validate([key[1] for key in planned_qty])
		allowance = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_sales_order")
		)
		precision = frappe.get_precision("Production Plan Item", "planned_qty")

		for (sales_order, so_item), qty in planned_qty.items():
			row = so_items[so_item]
			qty = flt(qty, precision)
			unplanned_qty = flt(
				flt(row.stock_qty) * (1 + allowance / 100)
				- flt(row.reserved_qty)
				- flt(already_planned.get((sales_order, so_item))),
				precision,
			)
			if qty > unplanned_qty:
				throw_sales_order_qty_exceeded(qty, row.stock_uom, row.item_code, sales_order, unplanned_qty)

	def validate_bundle_component_planned_qty(self):
		planned_qty = {}
		for row in self.po_items:
			if row.sales_order and row.sales_order_item and row.product_bundle_item:
				key = (row.sales_order, row.sales_order_item, row.item_code)
				planned_qty[key] = planned_qty.get(key, 0) + flt(row.planned_qty)
		if not planned_qty:
			return

		so_items = list({key[1] for key in planned_qty})
		already_planned = get_planned_bundle_component_qty(so_items)
		reserved_qty = get_reserved_bundle_component_qty(so_items)
		packed_qty = {
			(row.parent_detail_docname, row.item_code): row
			for row in frappe.get_all(
				"Packed Item",
				filters={"parenttype": "Sales Order", "parent_detail_docname": ("in", so_items)},
				fields=["parent_detail_docname", "item_code", "uom", {"SUM": "qty", "as": "qty"}],
				group_by="parent_detail_docname, item_code, uom",
			)
		}
		allowance = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_sales_order")
		)
		precision = frappe.get_precision("Production Plan Item", "planned_qty")

		for (sales_order, so_item, item_code), qty in planned_qty.items():
			packed = packed_qty.get((so_item, item_code)) or frappe._dict()
			unplanned_qty = flt(
				flt(packed.qty) * (1 + allowance / 100)
				- reserved_qty.get((so_item, item_code), 0)
				- already_planned.get((so_item, item_code), 0),
				precision,
			)
			if flt(qty, precision) > unplanned_qty:
				throw_sales_order_qty_exceeded(qty, packed.uom, item_code, sales_order, unplanned_qty)

	@staticmethod
	def get_so_items_to_validate(so_items):
		"""Sales Order Items by name, with the reserved qty that is not their own Work Order output."""
		so_item = frappe.qb.DocType("Sales Order Item")
		rows = (
			frappe.qb.from_(so_item)
			.select(
				so_item.name,
				so_item.item_code,
				so_item.stock_qty,
				_reserved_qty_from_stock(so_item).as_("reserved_qty"),
				so_item.stock_uom,
			)
			.where(so_item.name.isin(so_items))
			.run(as_dict=True)
		)
		return {row.name: row for row in rows}

	def get_so_item_planned_qty(self):
		"""Planned qty per Sales Order line, excluding product bundle components."""
		planned_qty = {}
		for row in self.po_items:
			if row.sales_order and row.sales_order_item and not row.product_bundle_item:
				key = (row.sales_order, row.sales_order_item)
				planned_qty[key] = planned_qty.get(key, 0) + flt(row.planned_qty)

		for row in self.get_consolidated_planned_qty():
			key = (row.sales_order, row.sales_order_item)
			planned_qty[key] = planned_qty.get(key, 0) + row.qty

		return planned_qty

	def get_consolidated_planned_qty(self):
		"""Planned qty of consolidated rows allotted to their Sales Order lines, excluding product bundle lines."""
		allotted = [row for row in self.get_allocated_references() if row.qty > 0]
		if not allotted:
			return []

		bundle_lines = frappe.get_all(
			"Packed Item",
			filters={"parent_detail_docname": ("in", [row.sales_order_item for row in allotted])},
			pluck="parent_detail_docname",
		)
		return [row for row in allotted if row.sales_order_item not in bundle_lines]

	def get_allocated_references(self):
		"""Combined references with the qty this plan's consolidated rows give each."""
		planned_qty = {}
		for row in self.po_items:
			if not row.sales_order:
				key = (self.name, row.sales_order_item)
				planned_qty[key] = planned_qty.get(key, 0) + flt(row.planned_qty)

		return allocate_reference_qty(self.prod_plan_references, planned_qty)

	def on_submit(self):
		self.update_bin_qty()
		self.update_sales_order()
		self.add_reference_to_raw_materials()
		self.update_stock_reservation()

	def on_cancel(self):
		self.db_set("status", "Cancelled")
		self.delete_draft_work_order()
		self.update_bin_qty()
		self.update_sales_order()
		self.update_stock_reservation()

	def update_stock_reservation(self):
		if not self.reserve_stock:
			return

		reserve_stock_for_production_plan(self)

	def add_reference_to_raw_materials(self):
		for item in self.mr_items:
			if reference := next(
				(
					sa_item.name
					for sa_item in self.sub_assembly_items
					if sa_item.production_item == item.main_item_code and sa_item.bom_no == item.from_bom
				),
				None,
			):
				item.db_set("sub_assembly_item_reference", reference)
			elif (
				self.reserve_stock
				and item.main_item_code
				and item.from_bom
				and item.main_item_code != frappe.get_cached_value("BOM", item.from_bom, "item")
			):
				frappe.throw(
					_(
						"Sub assembly item references are missing. Please fetch the sub assemblies and raw materials again."
					)
				)

	def update_sales_order(self):
		so_items = {
			(row.sales_order, row.sales_order_item)
			for row in self.po_items + self.prod_plan_references
			if row.sales_order and row.sales_order_item
		}
		if not so_items:
			return

		so_wise_planned_qty = self.get_so_wise_planned_qty(list({key[0] for key in so_items}))
		for key in so_items:
			frappe.db.set_value(
				"Sales Order Item", key[1], "production_plan_qty", flt(so_wise_planned_qty.get(key))
			)

	@staticmethod
	def get_so_wise_planned_qty(sales_orders):
		so_wise_planned_qty = frappe._dict()
		data = frappe.get_all(
			"Production Plan Item",
			fields=["sales_order", "sales_order_item", {"SUM": "planned_qty", "as": "qty"}],
			filters={
				"sales_order": ("in", sales_orders),
				"docstatus": 1,
				"sales_order_item": ("is", "set"),
				"product_bundle_item": ("is", "not set"),
			},
			group_by="sales_order, sales_order_item",
		)

		data += get_planned_qty_of_references(sales_orders)
		data += get_planned_bundle_qty(sales_orders)

		for row in data:
			key = (row.sales_order, row.sales_order_item)
			so_wise_planned_qty[key] = flt(so_wise_planned_qty.get(key)) + flt(row.qty)

		return so_wise_planned_qty

	def update_bin_qty(self, item_codes: set[str] | None = None):
		rows = [(d.item_code, d.warehouse) for d in self.mr_items]
		rows += [
			(d.production_item, d.fg_warehouse)
			for d in self.sub_assembly_items
			if d.type_of_manufacturing == "In House"
		]
		for item_code, warehouse in rows:
			if warehouse and (item_codes is None or item_code in item_codes):
				bin_name = get_or_make_bin(item_code, warehouse)
				bin = frappe.get_doc("Bin", bin_name, for_update=True)
				bin.update_reserved_qty_for_production_plan()

	def delete_draft_work_order(self):
		for d in frappe.get_all(
			"Work Order", fields=["name"], filters={"docstatus": 0, "production_plan": ("=", self.name)}
		):
			frappe.delete_doc("Work Order", d.name)

	def cancel_untouched_stock_reservations(self):
		sre_list = frappe.get_all(
			"Stock Reservation Entry",
			filters={
				"voucher_type": self.doctype,
				"voucher_no": self.name,
				"docstatus": 1,
				"status": ("in", ["Reserved", "Partially Reserved"]),
			},
			pluck="name",
		)
		for sre_name in sre_list:
			sre_doc = frappe.get_doc("Stock Reservation Entry", sre_name)
			sre_doc.flags.ignore_permissions = True
			sre_doc.cancel()

	@frappe.whitelist()
	def set_status(self, close: bool | None = None, update_bin: bool = False):
		if close is not None:
			self.reload()
			if self.docstatus != 1:
				frappe.throw(_("Only a submitted Production Plan can be closed or re-opened"))

		self.check_permission("write")

		if close is None and self.status == "Closed":
			return

		self.status = {0: "Draft", 1: "Submitted", 2: "Cancelled"}.get(self.docstatus)

		if close:
			self.db_set("status", "Closed")
			self.cancel_untouched_stock_reservations()
			self.update_bin_qty()
			return

		if self.total_produced_qty > 0:
			self.status = "In Process"
			if self.all_items_completed():
				self.status = "Completed"

		if self.status != "Completed":
			self.update_requested_status()
			self.update_ordered_status()

		if close is not None:
			self.db_set("status", self.status)

		if update_bin and self.docstatus == 1 and self.status != "Completed":
			self.update_bin_qty()

	def update_ordered_status(self):
		for child_table in ["po_items", "sub_assembly_items"]:
			for item in self.get(child_table):
				if item.ordered_qty:
					self.status = "In Process"
					return

	def update_requested_status(self):
		rows_to_request = [d for d in self.mr_items if flt(d.quantity) > 0]
		if rows_to_request and all(flt(d.requested_qty) >= flt(d.quantity) for d in rows_to_request):
			self.status = "Material Requested"

	def get_production_items(self):
		item_dict = {}
		pending = ProductionPlanWorkOrderQuantities(self.name).get_pending_quantities(self)

		for d in self.po_items:
			item_details = {
				"production_item": d.item_code,
				"use_multi_level_bom": d.include_exploded_items,
				"sales_order": d.sales_order,
				"sales_order_item": d.sales_order_item,
				"material_request": d.material_request,
				"material_request_item": d.material_request_item,
				"bom_no": d.bom_no,
				"description": d.description,
				"stock_uom": d.stock_uom,
				"company": self.company,
				"source_warehouse": frappe.get_value("BOM", d.bom_no, "default_source_warehouse"),
				"fg_warehouse": d.warehouse,
				"production_plan": self.name,
				"production_plan_item": d.name,
				"product_bundle_item": d.product_bundle_item,
				"planned_start_date": d.planned_start_date,
				"project": self.project,
			}

			if not item_details["project"] and d.sales_order:
				item_details["project"] = frappe.get_cached_value("Sales Order", d.sales_order, "project")

			item_details["qty"] = pending["production_plan_item"][d.name]
			# A Work Order can reference only one Production Plan row.
			item_dict[d.name] = item_details

		return item_dict

	@frappe.whitelist()
	def make_work_order(self):
		from erpnext.manufacturing.doctype.work_order.work_order import get_default_warehouse

		self.validate_plan_is_open()
		self.reload()
		wo_list, po_list = [], []
		subcontracted_po = {}
		default_warehouses = get_default_warehouse(self.company)

		self.make_work_order_for_finished_goods(wo_list, default_warehouses)
		self.make_work_order_for_subassembly_items(wo_list, subcontracted_po, default_warehouses)
		self.make_subcontracted_purchase_order(subcontracted_po, po_list)
		self.show_list_created_message("Work Order", wo_list)
		self.show_list_created_message("Purchase Order", po_list)

		if not wo_list:
			frappe.msgprint(_("No Work Orders were created"))

		if not po_list:
			frappe.msgprint(_("No Purchase Orders were created"))

	def validate_plan_is_open(self):
		status = (
			frappe.db.get_value("Production Plan", self.name, "status") if not self.is_new() else self.status
		)
		if status in ("Closed", "Completed"):
			frappe.throw(
				_("Production Plan {0} is {1}").format(frappe.bold(self.name), _(status)),
				frappe.InvalidStatusError,
			)

	def make_work_order_for_finished_goods(self, wo_list, default_warehouses):
		items_data = self.get_production_items()

		for _key, item in items_data.items():
			if self.sub_assembly_items:
				item["use_multi_level_bom"] = 0

			set_default_warehouses(item, default_warehouses)
			work_order = self.create_work_order(item)
			if work_order:
				wo_list.append(work_order)

	def make_work_order_for_subassembly_items(self, wo_list, subcontracted_po, default_warehouses):
		pending = ProductionPlanWorkOrderQuantities(self.name).get_pending_quantities(self)
		for row in self.sub_assembly_items:
			if row.type_of_manufacturing == "Subcontract":
				order_qty = ProductionPlanWorkOrderQuantities.get_order_qty(
					row, "production_plan_sub_assembly_item"
				)
				subcontracted_po.setdefault(row.supplier, []).append(
					frappe._dict(row.as_dict(), qty=order_qty)
				)
				continue

			if row.type_of_manufacturing == "Material Request":
				continue

			work_order_data = {
				"source_warehouse": frappe.get_value("BOM", row.bom_no, "default_source_warehouse"),
				"wip_warehouse": default_warehouses.get("wip_warehouse"),
				"fg_warehouse": default_warehouses.get("fg_warehouse"),
				"scrap_warehouse": default_warehouses.get("scrap_warehouse"),
				"company": self.get("company"),
			}

			self.prepare_data_for_sub_assembly_items(
				row, work_order_data, pending["production_plan_sub_assembly_item"][row.name]
			)

			if work_order_data.get("qty") <= 0:
				continue

			work_order = self.create_work_order(work_order_data)
			if work_order:
				wo_list.append(work_order)

	def prepare_data_for_sub_assembly_items(self, row, wo_data, pending_qty=None):
		for field in [
			"production_item",
			"item_name",
			"fg_warehouse",
			"description",
			"bom_no",
			"stock_uom",
			"bom_level",
			"schedule_date",
			"sales_order",
			"sales_order_item",
		]:
			if row.get(field):
				wo_data[field] = row.get(field)

		if pending_qty is None:
			pending_qty = ProductionPlanWorkOrderQuantities(self.name).get_pending_quantities(self)[
				"production_plan_sub_assembly_item"
			][row.name]
		wo_data["qty"] = pending_qty

		wo_data.update(
			{
				"use_multi_level_bom": 0,
				"production_plan": self.name,
				"production_plan_sub_assembly_item": row.name,
			}
		)

	def get_subcontracted_qty(self):
		po_item = frappe.qb.DocType("Purchase Order Item")
		return frappe._dict(
			(
				frappe.qb.from_(po_item)
				.select(po_item.production_plan_sub_assembly_item, Sum(po_item.fg_item_qty))
				.where((po_item.production_plan == self.name) & (po_item.docstatus < 2))
				.groupby(po_item.production_plan_sub_assembly_item)
			).run()
		)

	def make_subcontracted_purchase_order(self, subcontracted_po, purchase_orders):
		if not subcontracted_po:
			return

		subcontracted_po = consolidate_subcontracted_po(subcontracted_po, self.get_subcontracted_qty())

		for supplier, po_list in subcontracted_po.items():
			po = frappe.new_doc("Purchase Order")
			po.company = self.company
			po.supplier = supplier
			po.schedule_date = getdate(po_list[0].schedule_date) if po_list[0].schedule_date else nowdate()
			po.is_subcontracted = 1
			for row in po_list:
				po_data = {
					"fg_item": row.production_item,
					"warehouse": row.fg_warehouse,
					"production_plan_sub_assembly_item": row.name,
					"bom": row.bom_no,
					"production_plan": self.name,
					"fg_item_qty": row.qty,
				}

				for field in [
					"schedule_date",
					"qty",
					"description",
					"production_plan_item",
					"sales_order",
					"sales_order_item",
				]:
					po_data[field] = row.get(field)

				po.append("items", po_data)

			po.set_service_items_for_finished_goods()
			po.set_missing_values()
			po.flags.ignore_mandatory = True
			po.flags.ignore_validate = True
			po.insert()
			purchase_orders.append(po.name)

	def show_list_created_message(self, doctype, doc_list=None):
		if not doc_list:
			return

		frappe.flags.mute_messages = False
		msgprint(_("{0} created").format(get_filtered_list_link(doctype, doc_list)))

	def create_work_order(self, item):
		from erpnext.manufacturing.doctype.work_order.work_order import OverProductionError

		if flt(item.get("qty")) <= 0:
			return

		wo = frappe.new_doc("Work Order")
		wo.update(item)

		wo.reserve_stock = self.reserve_stock
		wo.planned_start_date = item.get("planned_start_date") or item.get("schedule_date")

		if item.get("warehouse"):
			wo.fg_warehouse = item.get("warehouse")

		wo.set_work_order_operations()
		wo.set_required_items()

		try:
			wo.flags.ignore_mandatory = True
			wo.flags.ignore_validate = True
			wo.company = self.company
			wo.insert()
			return wo.name
		except OverProductionError:
			pass

	def validate_mr_subcontracted(self):
		for row in self.mr_items:
			if row.material_request_type == "Subcontracting":
				if not frappe.db.get_value("Item", row.item_code, "is_sub_contracted_item"):
					frappe.throw(
						_("Item {0} is not a subcontracted item").format(row.item_code),
						title=_("Invalid Item"),
					)

	@frappe.whitelist()
	def make_material_request(self):
		self.load_saved_plan_for_material_request()
		self.validate_mr_subcontracted()

		"""Create Material Requests grouped by Sales Order and Material Request Type"""
		material_request_list = []
		material_request_map = {}
		draft_qty = self.get_draft_requested_qty()

		for item in self.mr_items:
			qty_to_request = get_qty_to_request(item, draft_qty)
			if qty_to_request <= 0:
				continue

			item_doc = frappe.get_cached_doc("Item", item.item_code)

			# a group warehouse cannot receive stock; it must never reach a Material Request line
			if item.warehouse and frappe.get_cached_value("Warehouse", item.warehouse, "is_group"):
				frappe.throw(
					_("Cannot create Material Request for item {0} in group warehouse {1}.").format(
						frappe.bold(item.item_code), frappe.bold(item.warehouse)
					)
				)

			material_request_type = item.material_request_type or item_doc.default_material_request_type

			# key for Sales Order:Material Request Type:Customer
			key = "{}:{}:{}".format(item.sales_order, material_request_type, "")
			schedule_date = item.schedule_date or add_days(nowdate(), cint(item_doc.lead_time_days))

			if key not in material_request_map:
				# make a new MR for the combination
				material_request_map[key] = frappe.new_doc("Material Request")
				material_request = material_request_map[key]
				material_request.update(
					{
						"transaction_date": nowdate(),
						"status": "Draft",
						"company": self.company,
						"material_request_type": material_request_type,
					}
				)
				material_request_list.append(material_request)
			else:
				material_request = material_request_map[key]

			# add item
			material_request.append(
				"items",
				{
					"item_code": item.item_code,
					"from_warehouse": item.from_warehouse
					if material_request_type == "Material Transfer"
					else None,
					"qty": qty_to_request,
					"uom": item.uom,
					"schedule_date": max(getdate(schedule_date), getdate(nowdate())),
					"warehouse": item.warehouse,
					"sales_order": item.sales_order,
					"production_plan": self.name,
					"material_request_plan_item": item.name,
					"project": frappe.db.get_value("Sales Order", item.sales_order, "project")
					if item.sales_order
					else None,
				},
			)

		if not material_request_list:
			msgprint(_("All items are already requested"))
			return

		for material_request in material_request_list:
			# submit
			material_request.flags.ignore_permissions = 1
			material_request.run_method("set_missing_values")

			material_request.save()
			if self.get("submit_material_request"):
				material_request.submit()

		frappe.flags.mute_messages = False

		if material_request_list:
			material_request_list = [
				get_link_to_form("Material Request", m.name) for m in material_request_list
			]
			msgprint(_("{0} created").format(comma_and(material_request_list)))
		else:
			msgprint(_("No material request created"))

	def load_saved_plan_for_material_request(self):
		submit_material_request = cint(self.get("submit_material_request"))
		if not (self.name and frappe.db.exists("Production Plan", self.name)):
			frappe.throw(_("Save the Production Plan before creating Material Requests"))

		self.load_from_db()
		self.check_permission("write")
		self.submit_material_request = submit_material_request
		self.validate_plan_is_open()

	def get_draft_requested_qty(self):
		mr_item = frappe.qb.DocType("Material Request Item")
		return frappe._dict(
			(
				frappe.qb.from_(mr_item)
				.select(mr_item.material_request_plan_item, Sum(mr_item.stock_qty))
				.where((mr_item.production_plan == self.name) & (mr_item.docstatus == 0))
				.groupby(mr_item.material_request_plan_item)
			).run()
		)

	@frappe.whitelist()
	def get_sub_assembly_items(self, manufacturing_type: str | None = None):
		"Fetch sub assembly items and optionally combine them."
		self.sub_assembly_items = []
		sub_assembly_items_store = []  # temporary store to process all subassembly items
		bin_details = frappe._dict()

		track_semi_finished_goods = True
		for row in self.po_items:
			if self.skip_available_sub_assembly_item and not self.sub_assembly_warehouse:
				frappe.throw(_("Row #{0}: Please select the Sub Assembly Warehouse").format(row.idx))

			if not row.item_code:
				frappe.throw(_("Row #{0}: Please select Item Code in Assembly Items").format(row.idx))

			if not row.bom_no:
				frappe.throw(_("Row #{0}: Please select the BOM No in Assembly Items").format(row.idx))

			if frappe.db.get_value("BOM", row.bom_no, "track_semi_finished_goods"):
				frappe.msgprint(
					_(
						"Row #{0}: Since 'Produce Item per Operation' is enabled, the BOM {1} cannot be used for Sub Assembly Items"
					).format(row.idx, row.bom_no)
				)
				continue

			bom_data = []

			track_semi_finished_goods = False

			get_sub_assembly_items(
				bin_details,
				row.bom_no,
				bom_data,
				get_qty_before_process_loss(
					row.planned_qty, get_plan_process_loss_percentage(self, row.bom_no), row.stock_uom
				),
				self.company,
				warehouse=self.sub_assembly_warehouse,
				skip_available_sub_assembly_item=self.skip_available_sub_assembly_item,
				consider_process_loss=self.consider_process_loss,
			)
			self.set_sub_assembly_items_based_on_level(row, bom_data, manufacturing_type)
			sub_assembly_items_store.extend(bom_data)

		if (
			not track_semi_finished_goods
			and not sub_assembly_items_store
			and self.skip_available_sub_assembly_item
		):
			message = (
				_(
					"As there are sufficient Sub Assembly Items, Work Order is not required for Warehouse {0}."
				).format(self.sub_assembly_warehouse)
				+ "<br><br>"
			)
			message += _("If you still want to proceed, please disable '{0}' checkbox.").format(
				self.meta.get_field("skip_available_sub_assembly_item").label
			)

			frappe.msgprint(message, title=_("Note"))

		if self.combine_sub_items:
			# Combine subassembly items
			sub_assembly_items_store = self.combine_subassembly_items(sub_assembly_items_store)

		for idx, row in enumerate(sub_assembly_items_store):
			row.idx = idx + 1
			self.append("sub_assembly_items", row)

		self.set_default_supplier_for_subcontracting_order()

	def set_sub_assembly_items_based_on_level(self, row, bom_data, manufacturing_type=None):
		"Modify bom_data, set additional details."
		is_group_warehouse = frappe.db.get_value("Warehouse", self.sub_assembly_warehouse, "is_group")
		if not row.name:
			# the row is not saved yet; validate links the sub-assemblies through this name
			row.temporary_name = frappe.generate_hash(length=10)

		for data in bom_data:
			data.qty = data.stock_qty
			data.production_plan_item = row.name or row.temporary_name
			data.schedule_date = row.planned_start_date
			data.type_of_manufacturing = manufacturing_type or (
				"Subcontract" if data.is_sub_contracted_item else "In House"
			)

			if not is_group_warehouse:
				data.fg_warehouse = self.sub_assembly_warehouse

			if not self.combine_sub_items:
				data.sales_order = row.sales_order
				data.sales_order_item = row.sales_order_item

	def set_default_supplier_for_subcontracting_order(self):
		items = [
			d.production_item for d in self.sub_assembly_items if d.type_of_manufacturing == "Subcontract"
		]

		if not items:
			return

		default_supplier = frappe._dict(
			frappe.get_all(
				"Item Default",
				fields=["parent", "default_supplier"],
				filters={"parent": ("in", items), "default_supplier": ("is", "set")},
				as_list=1,
			)
		)

		if not default_supplier:
			return

		for row in self.sub_assembly_items:
			if row.type_of_manufacturing != "Subcontract":
				continue

			row.supplier = default_supplier.get(row.production_item)

	def combine_subassembly_items(self, sub_assembly_items_store):
		"Aggregate if same: Item, Warehouse, Inhouse/Outhouse Manu.g, BOM No."
		key_wise_data = {}
		for row in sub_assembly_items_store:
			key = (
				row.get("production_item"),
				row.get("fg_warehouse"),
				row.get("bom_no"),
				row.get("type_of_manufacturing"),
			)
			if key not in key_wise_data:
				# intialise (item, wh, bom no, man.g type) wise dict
				key_wise_data[key] = row
				continue

			existing_row = key_wise_data[key]
			if existing_row:
				# if row with same (item, wh, bom no, man.g type) key, merge
				existing_row.qty += flt(row.qty)
				existing_row.required_qty += flt(row.required_qty)
				existing_row.stock_qty += flt(row.stock_qty)
				existing_row.bom_level = max(existing_row.bom_level, row.bom_level)
				continue
			else:
				# add row with key
				key_wise_data[key] = row

		sub_assembly_items_store = [
			key_wise_data[key] for key in key_wise_data
		]  # unpack into single level list
		return sub_assembly_items_store

	def all_items_completed(self):
		all_items_produced = all(flt(d.planned_qty) - flt(d.produced_qty) < 0.000001 for d in self.po_items)
		if not all_items_produced:
			return False

		wo_status = frappe.get_all(
			"Work Order",
			filters={
				"production_plan": self.name,
				"status": ("not in", ["Closed", "Stopped"]),
				"docstatus": 1,
			},
			fields="status",
			pluck="status",
		)
		all_work_orders_completed = all(s == "Completed" for s in wo_status)
		return all_work_orders_completed


def _reserved_qty_from_stock(so_item):
	"""Reserved qty of a Sales Order Item, less the Work Order output that work_order_qty already counts."""
	return so_item.stock_reserved_qty - _reserved_work_order_output_qty(so_item)


def _reserved_work_order_output_qty(so_item):
	"""Open reservations of the output of a Sales Order Item's own Work Orders, or of Work Orders
	planned for it, which production_plan_qty already counts."""
	sre = frappe.qb.DocType("Stock Reservation Entry")
	stock_entry = frappe.qb.DocType("Stock Entry")
	work_order = frappe.qb.DocType("Work Order")
	plan_item = frappe.qb.DocType("Production Plan Item")
	work_order_output_qty = (
		frappe.qb.from_(sre)
		.inner_join(stock_entry)
		.on(stock_entry.name == sre.from_voucher_no)
		.inner_join(work_order)
		.on(work_order.name == stock_entry.work_order)
		.left_join(plan_item)
		.on(plan_item.name == work_order.production_plan_item)
		.select(Sum(sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty))
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == "Sales Order")
			& (sre.voucher_detail_no == so_item.name)
			& (sre.from_voucher_type == "Stock Entry")
			& ((work_order.sales_order_item == so_item.name) | (plan_item.sales_order_item == so_item.name))
		)
	)
	return IfNull(work_order_output_qty, 0)


def _reserved_packed_item_qty(packed_item):
	"""Open reservations of a bundle component, which reserves against its Packed Item."""
	sre = frappe.qb.DocType("Stock Reservation Entry")
	reserved_qty = (
		frappe.qb.from_(sre)
		.select(Sum(sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty))
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == "Sales Order")
			& (sre.voucher_detail_no == packed_item.name)
		)
	)
	return IfNull(reserved_qty, 0)


def get_mr_item_planned_qty_query(mr_item):
	plan_item = frappe.qb.DocType("Production Plan Item")
	return (
		frappe.qb.from_(plan_item)
		.select(Sum(plan_item.planned_qty))
		.where((plan_item.material_request_item == mr_item.name) & (plan_item.docstatus == 1))
	)


def _set_packed_item_pending_qty(items):
	"""Share out what is left to plan of each component of a Sales Order line across its packed rows."""
	so_items = [item.name for item in items]
	planned_qty = get_planned_bundle_component_qty(so_items)
	reserved_qty = get_reserved_bundle_component_qty(so_items)
	totals = {}
	for item in items:
		key = (item.name, item.item_code)
		unplanned, pending = totals.get(key, (-planned_qty.get(key, 0) - reserved_qty.get(key, 0), 0))
		totals[key] = (unplanned + flt(item.qty), pending + flt(item.pending_qty))
	remaining = {key: min(unplanned, pending) for key, (unplanned, pending) in totals.items()}

	precision = frappe.get_precision("Production Plan Item", "planned_qty")
	for item in items:
		key = (item.name, item.item_code)
		item.pending_qty = flt(max(min(flt(item.pending_qty), remaining[key]), 0), precision)
		remaining[key] -= item.pending_qty


def get_planned_bundle_component_qty(so_items):
	"""Qty of each product bundle component of a Sales Order line planned on submitted plans."""
	if not so_items:
		return {}

	rows = frappe.get_all(
		"Production Plan Item",
		filters={
			"sales_order": ("is", "set"),
			"sales_order_item": ("in", so_items),
			"product_bundle_item": ("is", "set"),
			"docstatus": 1,
		},
		fields=["sales_order_item", "item_code", {"SUM": "planned_qty", "as": "qty"}],
		group_by="sales_order_item, item_code",
	)
	return {(row.sales_order_item, row.item_code): flt(row.qty) for row in rows}


def get_reserved_bundle_component_qty(so_items):
	"""Stock reserved for each product bundle component of a Sales Order line, less Work Order output."""
	if not so_items:
		return {}

	sre = frappe.qb.DocType("Stock Reservation Entry")
	pi = frappe.qb.DocType("Packed Item")
	rows = (
		frappe.qb.from_(sre)
		.join(pi)
		.on(pi.name == sre.voucher_detail_no)
		.select(
			pi.parent_detail_docname,
			pi.item_code,
			Sum(sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty).as_("qty"),
		)
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == "Sales Order")
			& (IfNull(sre.from_voucher_type, "") != "Stock Entry")
			& pi.parent_detail_docname.isin(so_items)
		)
		.groupby(pi.parent_detail_docname, pi.item_code)
	).run(as_dict=True)
	return {(row.parent_detail_docname, row.item_code): flt(row.qty) for row in rows}


def get_planned_bundle_qty(sales_orders):
	"""Bundles planned per Sales Order line: the least planned share among its manufactured components."""
	components = _get_manufactured_bundle_components(sales_orders)
	planned_qty = get_planned_bundle_component_qty(list({row.sales_order_item for row in components}))
	precision = frappe.get_precision("Sales Order Item", "production_plan_qty")

	bundle_qty = {}
	for row in components:
		key = (row.sales_order, row.sales_order_item)
		planned = planned_qty.get((row.sales_order_item, row.item_code), 0)
		qty = flt(planned * flt(row.stock_qty) / flt(row.qty), precision)
		bundle_qty[key] = min(bundle_qty.get(key, qty), qty)

	return [
		frappe._dict(sales_order=key[0], sales_order_item=key[1], qty=qty) for key, qty in bundle_qty.items()
	]


def _get_manufactured_bundle_components(sales_orders):
	bom = frappe.qb.DocType("BOM")
	so_item = frappe.qb.DocType("Sales Order Item")
	pi = frappe.qb.DocType("Packed Item")
	bom_exists = ExistsCriterion(
		frappe.qb.from_(bom).select(bom.name).where((bom.item == pi.item_code) & (bom.is_active == 1))
	)
	return (
		frappe.qb.from_(pi)
		.join(so_item)
		.on(pi.parent_detail_docname == so_item.name)
		.select(
			pi.parent.as_("sales_order"),
			so_item.name.as_("sales_order_item"),
			so_item.stock_qty,
			pi.item_code,
			Sum(pi.qty).as_("qty"),
		)
		.where((pi.parenttype == "Sales Order") & pi.parent.isin(sales_orders) & (pi.qty > 0) & bom_exists)
		.groupby(pi.parent, so_item.name, so_item.stock_qty, pi.item_code)
	).run(as_dict=True)


def throw_sales_order_qty_exceeded(qty, uom, item_code, sales_order, unplanned_qty):
	frappe.throw(
		_("Cannot plan {0} {1} of Item {2} against Sales Order {3}. Only {4} {1} is left to plan.").format(
			qty, uom, frappe.bold(item_code), sales_order, max(unplanned_qty, 0)
		),
		title=_("Sales Order Qty Exceeded"),
	)


def get_planned_qty_of_references(sales_orders):
	plans = get_plans_with_references(sales_orders)
	if not plans:
		return []

	reference = frappe.qb.DocType("Production Plan Item Reference")
	references = (
		frappe.qb.from_(reference)
		.select(
			reference.parent,
			reference.item_reference,
			reference.sales_order,
			reference.sales_order_item,
			reference.qty,
		)
		.where(reference.parent.isin(plans))
		.orderby(reference.idx)
	).run(as_dict=True)
	return allocate_reference_qty(references, get_planned_qty_by_order_row(plans))


def allocate_reference_qty(references, planned_qty):
	"""Split the planned qty of each combined row over its references, in order.
	Qty above the references goes to the row's own line, its first reference."""
	allocated = []
	own_line = {}
	for row in references:
		key = (row.parent, row.item_reference)
		qty = min(flt(row.qty), max(planned_qty.get(key, 0), 0))
		planned_qty[key] = planned_qty.get(key, 0) - qty
		line = frappe._dict(sales_order=row.sales_order, sales_order_item=row.sales_order_item, qty=qty)
		allocated.append(line)
		own_line.setdefault(key, line)

	for key, line in own_line.items():
		line.qty += planned_qty[key]
	return allocated


def get_plans_with_references(sales_orders):
	reference = frappe.qb.DocType("Production Plan Item Reference")
	plan = frappe.qb.DocType("Production Plan")
	return (
		frappe.qb.from_(reference)
		.join(plan)
		.on(plan.name == reference.parent)
		.select(reference.parent)
		.distinct()
		.where(reference.sales_order.isin(sales_orders) & (plan.docstatus == 1))
	).run(pluck=True)


def get_planned_qty_by_order_row(plans):
	"""Planned qty of consolidated rows, which have no Sales Order of their own."""
	plan_item = frappe.qb.DocType("Production Plan Item")
	rows = (
		frappe.qb.from_(plan_item)
		.select(plan_item.parent, plan_item.sales_order_item, Sum(plan_item.planned_qty).as_("qty"))
		.where(plan_item.parent.isin(plans) & (IfNull(plan_item.sales_order, "") == ""))
		.groupby(plan_item.parent, plan_item.sales_order_item)
	).run(as_dict=True)
	return {(row.parent, row.sales_order_item): flt(row.qty) for row in rows}


def get_qty_to_request(item, draft_qty):
	qty_to_request = flt(
		flt(item.quantity)
		- flt(item.requested_qty)
		- flt(draft_qty.get(item.name)) / (flt(item.conversion_factor) or 1),
		item.precision("quantity"),
	)
	if qty_to_request > 0 and frappe.get_cached_value("UOM", item.uom, "must_be_whole_number"):
		qty_to_request = ceil(qty_to_request)

	return qty_to_request


@frappe.whitelist()
def download_raw_materials(doc, warehouses=None):
	if isinstance(doc, str):
		doc = frappe._dict(json.loads(doc))

	item_list = [
		[
			"Item Code",
			"Item Name",
			"Description",
			"Stock UOM",
			"Warehouse",
			"Required Qty as per BOM",
			"Projected Qty",
			"Available Qty In Hand",
			"Ordered Qty",
			"Planned Qty",
			"Reserved Qty for Production",
			"Safety Stock",
			"Required Qty",
			"UOM",
		]
	]

	doc.warehouse = None
	frappe.flags.show_qty_in_stock_uom = 1
	items = get_items_for_material_requests(doc, warehouses=warehouses, get_parent_warehouse_data=True)

	precision = frappe.get_precision("Material Request Plan Item", "quantity")
	duplicate_item_wh_list = frappe._dict()

	for d in items:
		key = (d.get("item_code"), d.get("warehouse"))
		if key in duplicate_item_wh_list:
			# transfer rows are in stock UOM and purchase rows in purchase UOM, so add in the row's UOM
			merged = duplicate_item_wh_list[key]
			merged.quantity += _stock_quantity(d) / merged.conversion_factor
			merged.row[12] = flt(merged.quantity, precision)
			merged.row[5] = flt(flt(merged.row[5]) + flt(d.get("required_bom_qty")), precision)
			continue

		rm_data = [
			d.get("item_code"),
			d.get("item_name"),
			d.get("description"),
			d.get("stock_uom"),
			d.get("warehouse"),
			d.get("required_bom_qty"),
			d.get("projected_qty"),
			d.get("actual_qty"),
			d.get("ordered_qty"),
			d.get("planned_qty"),
			d.get("reserved_qty_for_production"),
			d.get("safety_stock"),
			d.get("quantity"),
			d.get("uom"),
		]

		duplicate_item_wh_list[key] = frappe._dict(
			row=rm_data,
			conversion_factor=flt(d.get("conversion_factor")) or 1,
			quantity=flt(d.get("quantity")),
		)
		item_list.append(rm_data)

		if not doc.get("for_warehouse"):
			row = {"item_code": d.get("item_code")}
			for bin_dict in _get_bin_details(row, doc.company, all_warehouse=True):
				if d.get("warehouse") == bin_dict.get("warehouse"):
					continue

				item_list.append(
					[
						"",
						"",
						"",
						"",
						bin_dict.get("warehouse"),
						"",
						bin_dict.get("projected_qty", 0),
						bin_dict.get("actual_qty", 0),
						bin_dict.get("ordered_qty", 0),
						bin_dict.get("planned_qty", 0),
						bin_dict.get("reserved_qty_for_production", 0),
					]
				)

	build_csv_response(item_list, doc.name)


def get_exploded_items(item_details, company, bom_no, include_non_stock_items, planned_qty=1, doc=None):
	bei = frappe.qb.DocType("BOM Explosion Item")
	bom = frappe.qb.DocType("BOM")
	item = frappe.qb.DocType("Item")
	item_default = frappe.qb.DocType("Item Default")
	item_uom = frappe.qb.DocType("UOM Conversion Detail")

	data = (
		frappe.qb.from_(bei)
		.join(bom)
		.on(bom.name == bei.parent)
		.join(item)
		.on(item.name == bei.item_code)
		.left_join(item_default)
		.on((item_default.parent == item.name) & (item_default.company == company))
		.left_join(item_uom)
		.on((item.name == item_uom.parent) & (item_uom.uom == item.purchase_uom))
		.select(
			(IfNull(Sum(bei.stock_qty / IfNull(bom.quantity, 1)), 0) * planned_qty).as_("qty"),
			item.item_name,
			item.name.as_("item_code"),
			bei.description,
			bei.stock_uom,
			item.min_order_qty,
			bei.source_warehouse,
			item.default_material_request_type,
			item.min_order_qty,
			item_default.default_warehouse,
			item.purchase_uom,
			item_uom.conversion_factor,
			item.safety_stock,
			bom.item.as_("main_bom_item"),
			bom.name.as_("main_bom"),
		)
		.where(
			(bei.docstatus < 2)
			& (bei.is_sub_assembly_item == 0)
			& (bom.name == bom_no)
			& (item.is_stock_item.isin([0, 1]) if include_non_stock_items else item.is_stock_item == 1)
		)
		.groupby(bei.item_code, bei.stock_uom)
	).run(as_dict=True)

	for d in data:
		if not d.conversion_factor and d.purchase_uom:
			d.conversion_factor = get_uom_conversion_factor(d.item_code, d.purchase_uom)
		item_details.setdefault(d.get("item_code"), d)

	return item_details


def get_planned_process_loss_percentage(bom_no):
	"""BOM process loss % to add to the quantity, 0 when the BOM loses everything."""
	return get_planned_loss_percentage(frappe.get_cached_value("BOM", bom_no, "process_loss_percentage"))


def get_plan_process_loss_percentage(plan, bom_no):
	"""BOM process loss % a Production Plan orders for, 0 unless it considers process loss."""
	if not plan.get("consider_process_loss"):
		return 0
	return get_planned_process_loss_percentage(bom_no)


def get_planned_loss_percentage(loss_percentage):
	"""Process loss % to plan for, 0 when everything is lost."""
	loss_percentage = flt(loss_percentage)
	return loss_percentage if loss_percentage < 100 else 0


def get_qty_before_process_loss(qty, loss_percentage, uom):
	"""Quantity to make so that `qty` is left after `loss_percentage` process loss."""
	loss_percentage = get_planned_loss_percentage(loss_percentage)
	if not loss_percentage:
		return flt(qty)
	return round_up_to_whole_unit(flt(qty) / (1 - loss_percentage / 100), uom)


def round_up_to_whole_unit(qty, uom):
	"""A fraction of a whole number UOM cannot be made, so make the next whole unit."""
	if uom and frappe.get_cached_value("UOM", uom, "must_be_whole_number"):
		return ceil(flt(qty, frappe.get_precision("Work Order", "qty")))
	return qty


def get_uom_conversion_factor(item_code, uom):
	item = frappe.get_cached_value("Item", item_code, ["variant_of", "stock_uom"], as_dict=True)
	conversion_factor = frappe.db.get_value(
		"UOM Conversion Detail", {"parent": item_code, "uom": uom}, "conversion_factor"
	)
	if not conversion_factor and item.variant_of:
		conversion_factor = frappe.db.get_value(
			"UOM Conversion Detail", {"parent": item.variant_of, "uom": uom}, "conversion_factor"
		)

	return conversion_factor or get_uom_conv_factor(uom, item.stock_uom)


def get_subitems(
	doc,
	data,
	item_details,
	bom_no,
	company,
	include_non_stock_items,
	include_subcontracted_items,
	parent_qty,
	planned_qty=1,
):
	bom_item = frappe.qb.DocType("BOM Item")
	bom = frappe.qb.DocType("BOM")
	item = frappe.qb.DocType("Item")
	item_default = frappe.qb.DocType("Item Default")
	item_uom = frappe.qb.DocType("UOM Conversion Detail")

	items = (
		frappe.qb.from_(bom_item)
		.join(bom)
		.on(bom.name == bom_item.parent)
		.join(item)
		.on(bom_item.item_code == item.name)
		.left_join(item_default)
		.on((item.name == item_default.parent) & (item_default.company == company))
		.left_join(item_uom)
		.on((item.name == item_uom.parent) & (item_uom.uom == item.purchase_uom))
		.select(
			bom_item.item_code,
			item.default_material_request_type,
			item.item_name,
			IfNull(parent_qty * Sum(bom_item.stock_qty / IfNull(bom.quantity, 1)) * planned_qty, 0).as_(
				"qty"
			),
			item.is_sub_contracted_item.as_("is_sub_contracted"),
			bom_item.source_warehouse,
			item.default_bom.as_("default_bom"),
			Max(bom_item.bom_no).as_("line_bom_no"),
			bom_item.do_not_explode,
			bom_item.description.as_("description"),
			bom_item.stock_uom.as_("stock_uom"),
			item.min_order_qty.as_("min_order_qty"),
			item.safety_stock.as_("safety_stock"),
			item_default.default_warehouse,
			item.purchase_uom,
			item_uom.conversion_factor,
			bom.item.as_("main_bom_item"),
			bom.name.as_("main_bom"),
			bom_item.is_phantom_item,
		)
		.where(
			(bom.name == bom_no)
			& (bom_item.is_sub_assembly_item == 0)
			& (bom_item.docstatus < 2)
			& (
				(item.is_stock_item.isin([0, 1]) if include_non_stock_items else item.is_stock_item == 1)
				| (bom_item.is_phantom_item == 1)
			)
		)
		.groupby(bom_item.item_code, bom_item.do_not_explode)
		.orderby(bom_item.idx)
	).run(as_dict=True)

	for d in items:
		# a Do Not Explode line has no BOM, so it must not take the item's default BOM
		child_bom = d.line_bom_no or (None if d.do_not_explode else d.default_bom)
		if (d.item_code, child_bom) in (data.get("requested_sub_assemblies") or ()):
			continue

		# a planned sub-assembly is made or subcontracted, so only its components are requested
		sub_assembly_type = (data.get("planned_sub_assemblies") or {}).get((d.item_code, d.line_bom_no))
		if sub_assembly_type == "Subcontract" and not include_subcontracted_items:
			continue

		explodable = d.is_phantom_item or (data.get("include_exploded_items") and child_bom)
		explode = (
			explodable
			and (sub_assembly_type or _should_explode_subitem(d, include_subcontracted_items))
			and d.qty > 0
		)
		if not explode:
			_merge_subitem(item_details, d)
		else:
			qty = (
				d.qty
				if d.is_phantom_item
				else get_qty_before_process_loss(
					d.qty, get_plan_process_loss_percentage(doc, child_bom), d.stock_uom
				)
			)
			get_subitems(
				doc,
				data,
				item_details,
				child_bom,
				company,
				include_non_stock_items,
				include_subcontracted_items,
				qty,
			)
	return {key: value for key, value in item_details.items() if not value.get("is_phantom_item")}


def _merge_subitem(item_details, d):
	if d.item_code in item_details:
		item_details[d.item_code].qty = item_details[d.item_code].qty + d.qty
		return

	if not d.conversion_factor and d.purchase_uom:
		d.conversion_factor = get_uom_conversion_factor(d.item_code, d.purchase_uom)
	item_details[d.item_code] = d


def _should_explode_subitem(d, include_subcontracted_items):
	return bool(
		(d.default_material_request_type in ["Manufacture", "Purchase"] and not d.is_sub_contracted)
		or (d.is_sub_contracted and include_subcontracted_items)
		or d.is_phantom_item
	)


def get_material_request_items(
	doc,
	row,
	sales_order,
	company,
	ignore_existing_ordered_qty,
	include_safety_stock,
	warehouse,
	target_warehouse,
	bin_dict,
	consumed_qty,
	shortage_bin,
	is_transfer=False,
):
	required_qty = _required_qty_for_mr(
		row, ignore_existing_ordered_qty, warehouse, shortage_bin, consumed_qty, include_safety_stock
	)

	item_group_defaults = get_item_group_defaults(row.item_code, company)
	purchase_uom = get_mr_purchase_uom(row)
	conversion_factor = 1.0
	if purchase_uom:
		conversion_factor = get_conversion_factor(row.item_code, purchase_uom).get("conversion_factor") or 1.0

	uom = purchase_uom or row.get("stock_uom")
	min_order_qty = flt(row.get("min_order_qty")) if doc.get("consider_minimum_order_qty") else 0
	if is_transfer:  # whole stock UOM; what is left to purchase rounds later
		quantity = round_up_whole_uom(required_qty, row.get("stock_uom")) / conversion_factor
	else:
		quantity = round_up_whole_uom(
			_quantity_in_purchase_uom(required_qty, conversion_factor, min_order_qty), uom
		)
	item = {
		"item_code": row.item_code,
		"item_name": row.item_name,
		"quantity": quantity,
		"conversion_factor": conversion_factor,
		"required_bom_qty": row.get("qty"),
		"stock_uom": row.get("stock_uom"),
		"warehouse": target_warehouse
		or row.get("source_warehouse")
		or row.get("default_warehouse")
		or item_group_defaults.get("default_warehouse"),
		"safety_stock": row.safety_stock,
		"actual_qty": bin_dict.get("actual_qty", 0),
		"projected_qty": bin_dict.get("projected_qty", 0),
		"ordered_qty": bin_dict.get("ordered_qty", 0),
		"reserved_qty_for_production": bin_dict.get("reserved_qty_for_production", 0),
		"planned_qty": bin_dict.get("planned_qty", 0),
		"min_order_qty": row["min_order_qty"],
		"material_request_type": row.get("default_material_request_type"),
		"sales_order": sales_order,
		"description": row.get("description"),
		"uom": uom,
		"main_item_code": row.get("main_bom_item"),
		"from_bom": row.get("main_bom"),
		"schedule_date": row.get("required_by"),
	}
	if not is_transfer:
		_keep_stock_qty_whole(item, required_qty)
	return item


def consolidate_subcontracted_po(subcontracted_po, subcontracted_qty):
	items_to_remove = defaultdict(list)
	for supplier, items in subcontracted_po.items():
		for item in items:
			ordered_qty = flt(subcontracted_qty.get(item.name))
			if flt(item.qty) <= ordered_qty:
				items_to_remove[supplier].append(item)
			elif ordered_qty:
				item.qty -= ordered_qty

		subcontracted_po[supplier] = [item for item in items if item not in items_to_remove[supplier]]
	return {key: value for key, value in subcontracted_po.items() if value}


def _get_sub_assembly_start_dates(doc):
	start_dates = defaultdict(list)
	for row in doc.get("sub_assembly_items") or []:
		row = frappe._dict(row)
		if row.type_of_manufacturing != "Material Request":
			start_dates[row.production_plan_item].append(row.schedule_date)
	return start_dates


def _get_earliest_date(*dates):
	return min((getdate(date) for date in dates if date), default=None)


def _get_sub_assemblies_by_plan_row(doc):
	"""(item, BOM) of each plan row's sub-assemblies: the ones to request, and the type of the others."""
	requested, planned = defaultdict(set), defaultdict(dict)
	for row in doc.get("sub_assembly_items") or []:
		row = frappe._dict(row)
		key = (row.production_item, row.bom_no)
		if row.type_of_manufacturing == "Material Request":
			requested[row.production_plan_item].add(key)
		else:
			planned[row.production_plan_item][key] = row.type_of_manufacturing
	return requested, planned


def reset_shared_temporary_names(po_items):
	"""A row that shares an earlier row's temporary name (a copy) gets a fresh one, so sub-assemblies stay with the first."""
	seen = set()
	for row in po_items:
		temporary_name = row.get("temporary_name")
		if temporary_name and temporary_name in seen:
			row.update({"temporary_name": frappe.generate_hash(length=10)})
		seen.add(temporary_name)


def round_up_whole_uom(quantity, uom):
	if uom and frappe.get_cached_value("UOM", uom, "must_be_whole_number"):
		return ceil(flt(quantity, frappe.get_precision("Material Request Plan Item", "quantity")))
	return quantity


def get_mr_purchase_uom(row):
	item_details = frappe.get_cached_value("Item", row.item_code, ["purchase_uom", "stock_uom"], as_dict=1)
	if (
		row.get("default_material_request_type") == "Purchase"
		and item_details.purchase_uom
		and item_details.purchase_uom != item_details.stock_uom
	):
		return item_details.purchase_uom


def _quantity_in_purchase_uom(required_qty, conversion_factor, min_order_qty=0):
	"""Convert to purchase UOM; a binding minimum order qty takes the smallest
	representable quantity whose stock equivalent still meets it. The minimum is
	capped at the requirement so a small shortage never rounds down to zero."""
	min_order_qty = min(min_order_qty, required_qty)
	precision = frappe.get_precision("Material Request Plan Item", "quantity")
	quantity = flt(required_qty / conversion_factor, precision)
	if min_order_qty and quantity * conversion_factor < min_order_qty <= required_qty:
		grid = Decimal(10) ** -precision
		exact = Decimal(str(min_order_qty)) / Decimal(str(conversion_factor))
		quantity = flt(exact.quantize(grid, rounding=ROUND_CEILING))
	return quantity


def _apply_minimum_order_qty(mr_items):
	for rows in _purchase_rows_by_item(mr_items).values():
		surplus_qty = 0.0
		for order_rows in _rows_by_sales_order(rows):
			surplus_qty = _apply_minimum_order_qty_to_order(order_rows, surplus_qty)


def _purchase_rows_by_item(mr_items):
	rows_by_item = defaultdict(list)
	for row in mr_items:
		if row.get("material_request_type") not in ("Purchase", "Subcontracting"):
			continue
		if flt(row.get("quantity")) <= 0:
			continue
		key = (
			row.get("item_code"),
			row.get("warehouse"),
			row.get("material_request_type"),
			row.get("supplier"),
		)
		rows_by_item[key].append(row)
	return rows_by_item


def _rows_by_sales_order(rows):
	rows_by_order = defaultdict(list)
	for row in rows:
		rows_by_order[row.get("sales_order") or ""].append(row)
	# Keep surplus allocation stable when upstream queries return orders in a different order.
	return [rows_by_order[sales_order] for sales_order in sorted(rows_by_order)]


def _apply_minimum_order_qty_to_order(rows, surplus_qty):
	"""Cover the order from an earlier order's surplus, then raise the rest to the minimum.

	Material Requests and Purchase Orders are raised per Sales Order and a Purchase
	Order rejects an item below its minimum, so each order either buys at least the
	minimum or is covered by what an earlier order over-purchased."""
	demand_qty = sum(_stock_quantity(row) for row in rows)
	_cover_from_surplus(rows, surplus_qty)

	min_order_qty = max(flt(row.get("min_order_qty")) for row in rows)
	total_qty = sum(_stock_quantity(row) for row in rows)
	if 0 < total_qty < min_order_qty:
		row = next(row for row in rows if _stock_quantity(row) > 0)
		_set_stock_quantity(row, _stock_quantity(row) + min_order_qty - total_qty)

	purchased_qty = sum(_stock_quantity(row) for row in rows)
	return surplus_qty + purchased_qty - demand_qty


def _cover_from_surplus(rows, surplus_qty):
	for row in rows:
		covered_qty = min(surplus_qty, _stock_quantity(row))
		if covered_qty <= 0:
			break
		_set_stock_quantity(row, _stock_quantity(row) - covered_qty)
		surplus_qty -= covered_qty


def _stock_quantity(row):
	return flt(row.get("quantity")) * (flt(row.get("conversion_factor")) or 1)


def _set_stock_quantity(row, stock_qty):
	conversion_factor = flt(row.get("conversion_factor")) or 1
	quantity = _quantity_in_purchase_uom(stock_qty, conversion_factor, stock_qty)
	if frappe.get_cached_value("UOM", row.get("uom"), "must_be_whole_number"):
		quantity = ceil(quantity)
	row["quantity"] = quantity
	_keep_stock_qty_whole(row, stock_qty)


def _keep_stock_qty_whole(row, stock_qty):
	"""Request ``stock_qty`` in the stock UOM when the row's qty is a fraction of a whole number stock UOM."""
	stock_uom = row.get("stock_uom")
	if not frappe.get_cached_value("UOM", stock_uom, "must_be_whole_number"):
		return

	row_stock_qty = flt(_stock_quantity(row), frappe.get_precision("Material Request Item", "stock_qty"))
	if row_stock_qty.is_integer():
		return

	row.update(
		{"uom": stock_uom, "conversion_factor": 1.0, "quantity": round_up_whole_uom(stock_qty, stock_uom)}
	)


def get_sales_orders(self):
	bom = frappe.qb.DocType("BOM")
	pi = frappe.qb.DocType("Packed Item")
	so = frappe.qb.DocType("Sales Order")
	so_item = frappe.qb.DocType("Sales Order Item")

	open_so_subquery1 = get_item_or_template_bom_query(bom, so_item)

	open_so_subquery2 = (
		frappe.qb.from_(pi)
		.select(pi.name)
		.where(
			(pi.parent == so.name)
			& (pi.parent_item == so_item.item_code)
			& (
				ExistsCriterion(
					frappe.qb.from_(bom)
					.select(bom.name)
					.where((bom.item == pi.item_code) & (bom.is_active == 1))
				)
			)
		)
	)

	open_so_query = (
		frappe.qb.from_(so)
		.from_(so_item)
		.select(so.name, so.transaction_date, so.customer, so.base_grand_total)
		.distinct()
		.where(
			(so_item.parent == so.name)
			& (so.docstatus == 1)
			& (so.status.notin(["Stopped", "Closed"]))
			& (so.company == self.company)
			& ((so_item.stock_qty - _reserved_qty_from_stock(so_item)) > so_item.production_plan_qty)
			& (so_item.delivered_qty < so_item.qty)
		)
	)

	date_field_mapper = {
		"from_date": so.transaction_date >= self.from_date,
		"to_date": so.transaction_date <= self.to_date,
		"from_delivery_date": so_item.delivery_date >= self.from_delivery_date,
		"to_delivery_date": so_item.delivery_date <= self.to_delivery_date,
	}

	for field, value in date_field_mapper.items():
		if self.get(field):
			open_so_query = open_so_query.where(value)

	for field in ("customer", "project", "sales_order_status"):
		if self.get(field):
			so_field = "status" if field == "sales_order_status" else field
			open_so_query = open_so_query.where(so[so_field] == self.get(field))

	if self.item_code and frappe.db.exists("Item", self.item_code):
		open_so_query = open_so_query.where(so_item.item_code == self.item_code)
		open_so_subquery1 = open_so_subquery1.where(
			self.get_bom_item_condition() or bom.item == so_item.item_code
		)

	open_so_query = open_so_query.where(
		ExistsCriterion(open_so_subquery1) | ExistsCriterion(open_so_subquery2)
	)

	open_so = open_so_query.run(as_dict=True)

	return open_so


def get_item_or_template_bom_query(bom, so_item):
	"""Active BOMs of the Sales Order item or of its template."""
	item = frappe.qb.DocType("Item")
	return (
		frappe.qb.from_(bom)
		.from_(item)
		.select(bom.name)
		.where(
			(item.name == so_item.item_code)
			& bom.item.isin([item.name, item.variant_of])
			& (bom.is_active == 1)
		)
	)


def _required_qty_for_mr(
	row, ignore_existing_ordered_qty, warehouse, bin_dict, consumed_qty, include_safety_stock
):
	safety_stock = flt(row["safety_stock"]) if include_safety_stock else 0
	qty = flt(row.get("qty"))
	projected_qty = max(0, flt(bin_dict.get("projected_qty"))) if ignore_existing_ordered_qty else 0

	key = (row.get("item_code"), warehouse)
	available_qty = projected_qty - consumed_qty[key]
	required_qty = max(0, qty - (available_qty - safety_stock))
	consumed_qty[key] += qty - required_qty
	return _adjust_required_qty_for_uom(row, required_qty)


def _adjust_required_qty_for_uom(row, required_qty):
	if not row["purchase_uom"]:
		row["purchase_uom"] = row["stock_uom"]

	if row["purchase_uom"] != row["stock_uom"]:
		if not (row["conversion_factor"] or frappe.flags.show_qty_in_stock_uom):
			frappe.throw(
				_("UOM Conversion factor ({0} -> {1}) not found for item: {2}").format(
					row["purchase_uom"], row["stock_uom"], row.item_code
				)
			)

	return required_qty


@frappe.whitelist()
def get_bin_details(row, company, for_warehouse=None, all_warehouse=False):
	frappe.has_permission("Production Plan", "read", throw=True)
	return _get_bin_details(row, company, for_warehouse, all_warehouse, ignore_permissions=False)


def _get_bin_details(row, company, for_warehouse=None, all_warehouse=False, ignore_permissions=True):
	if isinstance(row, str):
		row = frappe._dict(json.loads(row))

	bin = frappe.qb.DocType("Bin")
	wh = frappe.qb.DocType("Warehouse")

	subquery = frappe.qb.get_query("Warehouse", fields=["name"], ignore_permissions=ignore_permissions).where(
		wh.company == company
	)

	warehouse = ""
	if not all_warehouse:
		warehouse = for_warehouse or row.get("source_warehouse") or row.get("default_warehouse")

	if warehouse:
		lft, rgt = frappe.db.get_value("Warehouse", warehouse, ["lft", "rgt"])
		subquery = subquery.where((wh.lft >= lft) & (wh.rgt <= rgt) & (wh.name == bin.warehouse))

	query = (
		frappe.qb.from_(bin)
		.select(
			bin.warehouse,
			IfNull(Sum(bin.projected_qty), 0).as_("projected_qty"),
			IfNull(Sum(bin.actual_qty), 0).as_("actual_qty"),
			IfNull(Sum(bin.ordered_qty), 0).as_("ordered_qty"),
			IfNull(Sum(bin.reserved_qty_for_production), 0).as_("reserved_qty_for_production"),
			IfNull(Sum(bin.planned_qty), 0).as_("planned_qty"),
		)
		.where((bin.item_code == row["item_code"]) & (bin.warehouse.isin(subquery)))
		.groupby(bin.item_code, bin.warehouse)
	)

	return query.run(as_dict=True)


@frappe.whitelist()
def get_pooled_bin_details(row: str | dict, company: str, for_warehouse: str):
	frappe.has_permission("Production Plan", "read", throw=True)
	return _aggregate_bin_details(_get_bin_details(row, company, for_warehouse, ignore_permissions=False))


@frappe.whitelist()
def get_so_details(sales_order):
	# planners pick orders without a Sales Order role, as in sales_order_query
	frappe.has_permission("Production Plan", throw=True)
	erpnext.require_user_permission("Sales Order", sales_order)

	return frappe.db.get_value(
		"Sales Order",
		{"name": sales_order, "docstatus": 1},
		["transaction_date", "customer", "grand_total"],
		as_dict=1,
	)


def get_warehouse_list(warehouses):
	warehouse_list = []

	if isinstance(warehouses, str):
		warehouses = json.loads(warehouses)

	for row in warehouses:
		child_warehouses = frappe.db.get_descendants("Warehouse", row.get("warehouse"))
		if child_warehouses:
			warehouse_list.extend(child_warehouses)
		else:
			warehouse_list.append(row.get("warehouse"))

	return warehouse_list


def _authorize_mr_request(doc, warehouses=None):
	"""Scope a caller-supplied plan to what the caller may see; `doc` is often unsaved, so check only a real name.

	`warehouses` is accepted so the call site reads the same as on develop, where it also narrows
	the caller to their permitted companies. There is no Company Restriction on this branch.
	"""
	name = doc.get("name")
	if isinstance(name, str) and frappe.db.exists("Production Plan", name):
		frappe.has_permission("Production Plan", doc=name, throw=True)

	# Values arrive through frappe.parse_json, so container elements are untyped: a dict reaches
	# frappe.db.get_value() in its *name* position and becomes a filter.
	for row in _iter_mr_rows(doc):
		for fieldname in ("item_code", "warehouse", "bom_no", "sales_order", "uom", "purchase_uom"):
			value = row.get(fieldname)
			if value is not None and not isinstance(value, str):
				frappe.throw(_("Invalid {0}").format(fieldname), frappe.PermissionError)


def _iter_mr_rows(doc):
	for key in ("po_items", "items", "sub_assembly_items"):
		for row in doc.get(key) or []:
			if isinstance(row, dict):
				yield row


@frappe.whitelist()
def get_items_for_material_requests(
	doc: str | dict, warehouses: str | list[dict] | None = None, get_parent_warehouse_data: bool | None = None
):
	frappe.has_permission("Production Plan", "read", throw=True)

	doc = frappe._dict(json.loads(doc) if isinstance(doc, str) else doc)
	_authorize_mr_request(doc, warehouses)
	_validate_group_warehouse_target(doc)

	if warehouses:
		warehouses = list(set(get_warehouse_list(warehouses)))

		if doc.get("for_warehouse") in warehouses:
			warehouses.remove(doc.get("for_warehouse"))

	doc["mr_items"] = []

	po_items = doc.get("po_items") if doc.get("po_items") else doc.get("items")

	if doc.get("sub_assembly_items"):
		for sa_row in doc.sub_assembly_items:
			sa_row = frappe._dict(sa_row)
			if sa_row.type_of_manufacturing == "Material Request":
				po_items.append(
					frappe._dict(
						{
							"item_code": sa_row.production_item,
							"required_qty": sa_row.qty,
							"include_exploded_items": 0,
							"planned_start_date": sa_row.schedule_date,
						}
					)
				)

	# Check for empty table or empty rows
	if not po_items or not [row.get("item_code") for row in po_items if row.get("item_code")]:
		frappe.throw(
			_("Items to Manufacture are required to pull the Raw Materials associated with it."),
			title=_("Items Required"),
		)

	company = doc.get("company")
	ignore_existing_ordered_qty = doc.get("ignore_existing_ordered_qty")
	include_safety_stock = doc.get("include_safety_stock")

	so_item_details = frappe._dict()
	existing_sub_assembly_items = set()

	sub_assembly_items = defaultdict(int)
	if doc.get("skip_available_sub_assembly_item") and doc.get("sub_assembly_items"):
		for d in doc.get("sub_assembly_items"):
			if d.get("type_of_manufacturing") == "Material Request":
				continue

			sub_assembly_items[
				(d.get("production_item"), d.get("bom_no"), d.get("type_of_manufacturing"))
			] += get_qty_before_process_loss(
				d.get("qty"), d.get("process_loss_percentage"), d.get("stock_uom")
			)
		sub_assembly_items = {k[:2]: v for k, v in sub_assembly_items.items()}

	requested_sub_assemblies, planned_sub_assemblies = _get_sub_assemblies_by_plan_row(doc)
	sub_assembly_start_dates = _get_sub_assembly_start_dates(doc)
	all_requested = set().union(*requested_sub_assemblies.values())
	all_planned = {key: value for rows in planned_sub_assemblies.values() for key, value in rows.items()}
	combined = doc.get("combine_sub_items")
	reset_shared_temporary_names(po_items)
	for data in po_items:
		if not data.get("include_exploded_items") and doc.get("sub_assembly_items"):
			data["include_exploded_items"] = 1

		row_name = data.get("name") or data.get("temporary_name")
		data["requested_sub_assemblies"] = (
			all_requested if combined else requested_sub_assemblies.get(row_name, set())
		)
		data["planned_sub_assemblies"] = all_planned if combined else planned_sub_assemblies.get(row_name, {})

		planned_qty = data.get("required_qty") or data.get("planned_qty")
		if data.get("bom_no") and not data.get("required_qty"):
			loss_percentage = get_plan_process_loss_percentage(doc, data.get("bom_no"))
			planned_qty = get_qty_before_process_loss(planned_qty, loss_percentage, data.get("stock_uom"))
		ignore_existing_ordered_qty = data.get("ignore_existing_ordered_qty") or ignore_existing_ordered_qty

		item_details = {}
		if data.get("bom") or data.get("bom_no"):
			if data.get("required_qty"):
				bom_no = data.get("bom")
				include_non_stock_items = 1
				include_subcontracted_items = 1 if data.get("include_exploded_items") else 0
			else:
				bom_no = data.get("bom_no")
				include_subcontracted_items = doc.get("include_subcontracted_items")
				include_non_stock_items = doc.get("include_non_stock_items")

			if not planned_qty:
				frappe.throw(_("For row {0}: Enter Planned Qty").format(data.get("idx")))

			if bom_no:
				if (
					data.get("include_exploded_items")
					and doc.get("skip_available_sub_assembly_item")
					and doc.get("sub_assembly_items")
				):
					item_details = get_raw_materials_of_sub_assembly_items(
						existing_sub_assembly_items,
						item_details,
						company,
						bom_no,
						include_non_stock_items,
						sub_assembly_items,
						planned_qty=planned_qty,
					)
				elif (
					data.get("include_exploded_items")
					and include_subcontracted_items
					and not data.get("requested_sub_assemblies")
				):
					# fetch exploded items from BOM
					item_details = get_exploded_items(
						item_details,
						company,
						bom_no,
						include_non_stock_items,
						planned_qty=planned_qty,
						doc=doc,
					)
				else:
					item_details = get_subitems(
						doc,
						data,
						item_details,
						bom_no,
						company,
						include_non_stock_items,
						include_subcontracted_items,
						1,
						planned_qty=planned_qty,
					)
		elif data.get("item_code"):
			item_master = get_item_defaults(data["item_code"], doc.get("company"))
			purchase_uom = item_master.purchase_uom or item_master.stock_uom
			conversion_factor = (
				get_uom_conversion_factor(item_master.name, purchase_uom) if item_master.purchase_uom else 1.0
			)

			item_details[item_master.item_code] = frappe._dict(
				{
					"item_name": item_master.item_name,
					"default_bom": doc.bom,
					"purchase_uom": purchase_uom,
					"default_warehouse": item_master.default_warehouse,
					"min_order_qty": item_master.min_order_qty,
					"default_material_request_type": item_master.default_material_request_type,
					"qty": planned_qty or 1,
					"is_sub_contracted": item_master.is_sub_contracted_item,
					"item_code": item_master.name,
					"description": item_master.description,
					"stock_uom": item_master.stock_uom,
					"conversion_factor": conversion_factor,
					"safety_stock": item_master.safety_stock,
				}
			)

		# a consolidated plan requests the raw materials of all its orders together
		sales_order = "" if doc.get("combine_items") else data.get("sales_order")
		qty_precision = frappe.get_precision("Material Request Plan Item", "quantity")
		required_by = _get_earliest_date(data.get("planned_start_date"), *sub_assembly_start_dates[row_name])

		for key, details in item_details.items():
			details.qty = flt(details.qty, qty_precision)
			so_item_details.setdefault(sales_order, frappe._dict())
			if key in so_item_details.get(sales_order, {}):
				existing = so_item_details[sales_order][key]
				existing["qty"] = existing.get("qty", 0) + flt(details.qty)
				existing["required_by"] = _get_earliest_date(existing.get("required_by"), required_by)
			else:
				details["required_by"] = required_by
				so_item_details[sales_order][key] = details

	mr_items = []
	consumed_qty = defaultdict(float)
	# raw_material_group_warehouse (optional, group) only widens the availability
	# scope to its child warehouses; material is still received into for_warehouse.
	target_warehouse = doc.get("for_warehouse")
	scope_warehouse = doc.get("raw_material_group_warehouse") or target_warehouse
	is_transfer = bool((ignore_existing_ordered_qty or get_parent_warehouse_data) and warehouses)
	transfer_warehouses = set(warehouses) if is_transfer else set()

	for sales_order in so_item_details:
		item_dict = so_item_details[sales_order]
		for details in item_dict.values():
			fallback = details.get("source_warehouse") or details.get("default_warehouse")
			row_scope_warehouse = scope_warehouse or fallback
			row_target_warehouse = target_warehouse or fallback
			# _get_bin_details scopes to the warehouse's descendants, returning one row per
			# child warehouse; sum them so a group warehouse reflects combined child stock.
			bins = _get_bin_details(details, doc.company, row_scope_warehouse)
			bin_dict = _aggregate_bin_details(bins)
			shortage_warehouse, shortage_bin = row_scope_warehouse, bin_dict
			if is_transfer and row_scope_warehouse != row_target_warehouse:
				shortage_warehouse = row_target_warehouse
				shortage_bin = _aggregate_bin_details(
					row for row in bins if row.warehouse == row_target_warehouse
				)
			elif is_transfer and not row_scope_warehouse:
				# no warehouse: availability spans all warehouses, the selected ones included, so leave
				# those out, but keep the item group's default warehouse, which receives the material
				receiving_warehouse = get_item_group_defaults(details.item_code, company).get(
					"default_warehouse"
				)
				shortage_bin = _aggregate_bin_details(
					row
					for row in bins
					if row.warehouse == receiving_warehouse or row.warehouse not in transfer_warehouses
				)

			if details.qty > 0:
				items = get_material_request_items(
					doc,
					details,
					sales_order,
					company,
					ignore_existing_ordered_qty,
					include_safety_stock,
					shortage_warehouse,
					row_target_warehouse,
					bin_dict,
					consumed_qty,
					shortage_bin,
					is_transfer,
				)
				if items:
					mr_items.append(items)

	if is_transfer:
		new_mr_items = []
		locations_by_item = _get_transfer_locations(mr_items, warehouses, company)
		for item in mr_items:
			get_materials_from_other_locations(
				item,
				warehouses,
				new_mr_items,
				company,
				consider_minimum_order_qty=doc.get("consider_minimum_order_qty"),
				locations=locations_by_item[item.get("item_code")],
			)

		mr_items = new_mr_items

	if doc.get("consider_minimum_order_qty"):
		_apply_minimum_order_qty(mr_items)

	if not mr_items:
		to_enable = frappe.bold(
			frappe.get_meta("Production Plan").get_field("ignore_existing_ordered_qty").label
		)
		warehouse = frappe.bold(doc.get("for_warehouse"))
		message = (
			_(
				"As there are sufficient raw materials, Material Request is not required for Warehouse {0}."
			).format(warehouse)
			+ "<br><br>"
		)
		message += _("If you still want to proceed, please enable {0}.").format(to_enable)

		frappe.msgprint(message, title=_("Note"))

	return mr_items


def _validate_group_warehouse_target(doc):
	# the group only scopes availability; raw materials still need a concrete
	# receiving warehouse, so for_warehouse is required once we generate items.
	if doc.get("raw_material_group_warehouse") and not doc.get("for_warehouse"):
		frappe.throw(
			_("{0} is required to get raw materials when {1} is set.").format(
				frappe.bold(_("For Warehouse")), frappe.bold(_("Raw Material Group Warehouse"))
			)
		)


def _aggregate_bin_details(bin_list):
	qty_fields = (
		"projected_qty",
		"actual_qty",
		"ordered_qty",
		"reserved_qty_for_production",
		"planned_qty",
	)
	aggregated = {field: 0 for field in qty_fields}
	for row in bin_list or []:
		for field in qty_fields:
			aggregated[field] += flt(row.get(field))
	return aggregated


def get_materials_from_other_locations(
	item, warehouses, new_mr_items, company, consider_minimum_order_qty=False, locations=None
):
	if locations is None:
		locations = _get_transfer_locations([item], warehouses, company)[item.get("item_code")]

	required_qty = item.get("quantity")
	if item.get("conversion_factor") and item.get("purchase_uom") != item.get("stock_uom"):
		# Convert qty to stock UOM
		required_qty = required_qty * item.get("conversion_factor")

	first_row = len(new_mr_items)
	required_qty = _transfer_from_locations(item, locations, new_mr_items, required_qty)

	# raise purchase request for remaining qty

	precision = frappe.get_precision("Material Request Plan Item", "quantity")
	if flt(required_qty, precision) > 0:
		min_order_qty = flt(item.get("min_order_qty")) if consider_minimum_order_qty else 0
		quantity = _quantity_in_purchase_uom(required_qty, item.get("conversion_factor"), min_order_qty)
		item["quantity"] = round_up_whole_uom(quantity, item.get("uom"))
		_keep_stock_qty_whole(item, required_qty)

		new_mr_items.append(item)

	_split_required_bom_qty(item, new_mr_items[first_row:])


def _split_required_bom_qty(item, rows):
	"""Share the item's BOM qty across the rows it is split into, so it is reserved once."""
	if not rows:
		return

	precision = frappe.get_precision("Material Request Plan Item", "required_bom_qty")
	remaining_qty = flt(item.get("required_bom_qty"))
	for row in rows[:-1]:
		row["required_bom_qty"] = flt(min(flt(row.get("quantity")), remaining_qty), precision)
		remaining_qty -= row["required_bom_qty"]
	rows[-1]["required_bom_qty"] = flt(remaining_qty, precision)


def _get_transfer_locations(mr_items, warehouses, company):
	from erpnext.stock.doctype.pick_list.pick_list import get_available_item_locations

	required_qty_by_item = defaultdict(float)
	for item in mr_items:
		required_qty_by_item[item.get("item_code")] += max(
			0, flt(item.get("quantity")) * flt(item.get("conversion_factor"))
		)

	# keep all locations, so a skipped receiving warehouse does not crowd out the others
	return {
		item_code: get_available_item_locations(
			item_code, warehouses, required_qty, company, ignore_validation=True, keep_all_locations=True
		)
		if required_qty > 0
		else []
		for item_code, required_qty in required_qty_by_item.items()
	}


def _transfer_from_locations(item, locations, new_mr_items, required_qty):
	precision = frappe.get_precision("Material Request Plan Item", "quantity")
	transfers_by_warehouse = {}
	for d in locations:
		if flt(required_qty, precision) <= 0:
			return required_qty

		# stock is not transferred from the receiving warehouse to itself
		if d.get("warehouse") == item.get("warehouse"):
			continue

		quantity = flt(min(required_qty, d.get("qty")), precision)
		if quantity <= 0:
			continue
		d["qty"] -= quantity
		required_qty -= quantity

		warehouse = d.get("warehouse")
		if warehouse in transfers_by_warehouse:
			transfer = transfers_by_warehouse[warehouse]
			transfer["quantity"] = flt(transfer["quantity"] + quantity, precision)
			continue

		new_dict = copy.deepcopy(item)
		new_dict.update(
			{
				"quantity": quantity,
				"material_request_type": "Material Transfer",
				"uom": new_dict.get("stock_uom"),  # internal transfer should be in stock UOM
				"from_warehouse": warehouse,
				"conversion_factor": 1.0,
			}
		)
		transfers_by_warehouse[warehouse] = new_dict
		new_mr_items.append(new_dict)
	return required_qty


@frappe.whitelist()
def get_item_data(item_code):
	item_details = get_item_details(item_code)

	return {
		"bom_no": item_details.get("bom_no"),
		"stock_uom": item_details.get("stock_uom"),
		"description": item_details.get("description"),
	}


def get_sub_assembly_items(
	bin_details,
	bom_no,
	bom_data,
	to_produce_qty,
	company,
	warehouse=None,
	indent=0,
	skip_available_sub_assembly_item=False,
	consider_process_loss=False,
):
	data = get_bom_children(parent=bom_no)
	precision = frappe.get_precision("Production Plan Sub Assembly Item", "qty")
	for d in data:
		if d.expandable:
			parent_item_code = frappe.get_cached_value("BOM", bom_no, "item")
			stock_qty = (d.stock_qty / d.parent_bom_qty) * flt(to_produce_qty)
			required_qty = stock_qty

			if warehouse and d.item_code not in bin_details:
				bins = _get_bin_details(d, company, for_warehouse=warehouse)
				bin_details[d.item_code] = frappe._dict(_aggregate_bin_details(bins))

			if skip_available_sub_assembly_item:
				bin_dict = bin_details[d.item_code]
				available_qty = bin_dict.get("available_qty", bin_dict.projected_qty)
				if available_qty >= stock_qty:
					bin_dict.available_qty = available_qty - stock_qty
					stock_qty = 0
				elif available_qty > 0:
					bin_dict.available_qty = 0
					stock_qty -= available_qty

			if not d.is_phantom_item:
				d.process_loss_percentage = (
					get_planned_process_loss_percentage(d.value) if consider_process_loss else 0
				)
				stock_qty = round_up_to_whole_unit(stock_qty, d.stock_uom)
				bom_data.append(
					frappe._dict(
						{
							"actual_qty": bin_details.get(d.item_code, {}).get("actual_qty", 0),
							"parent_item_code": parent_item_code,
							"description": d.description,
							"production_item": d.item_code,
							"item_name": d.item_name,
							"stock_uom": d.stock_uom,
							"uom": d.stock_uom,
							"bom_no": d.value,
							"is_sub_contracted_item": d.is_sub_contracted_item,
							"bom_level": indent,
							"indent": indent,
							"stock_qty": flt(stock_qty, precision),
							"required_qty": flt(required_qty, precision),
							"process_loss_percentage": d.process_loss_percentage,
							"projected_qty": bin_details.get(d.item_code, {}).get("projected_qty", 0),
							"main_bom": bom_no,
						}
					)
				)
				stock_qty = get_qty_before_process_loss(stock_qty, d.process_loss_percentage, d.stock_uom)

			if d.value:
				get_sub_assembly_items(
					bin_details,
					d.value,
					bom_data,
					stock_qty,
					company,
					warehouse,
					indent=indent + 1,
					skip_available_sub_assembly_item=skip_available_sub_assembly_item,
					consider_process_loss=consider_process_loss,
				)


def set_default_warehouses(row, default_warehouses):
	for field in ["wip_warehouse", "fg_warehouse", "scrap_warehouse"]:
		if not row.get(field):
			row[field] = default_warehouses.get(field)


def get_reserved_qty_for_production_plan(item_code, warehouse):
	plan_reservations = _get_plan_reservations(item_code)
	if not plan_reservations:
		return None

	work_order_reservations = _get_work_order_reservations(item_code, list(plan_reservations))
	reserved_qty = 0.0
	for plan, plan_qty_by_warehouse in plan_reservations.items():
		reserved_qty += _get_remaining_reserved_qty(
			plan_qty_by_warehouse, work_order_reservations.get(plan, {}), warehouse
		)

	return reserved_qty


def _get_remaining_reserved_qty(plan_qty_by_warehouse, work_order_qty_by_warehouse, warehouse):
	remaining_qty_by_warehouse = {
		plan_warehouse: max(qty - work_order_qty_by_warehouse.get(plan_warehouse, 0.0), 0.0)
		for plan_warehouse, qty in plan_qty_by_warehouse.items()
	}
	total_remaining_qty = sum(remaining_qty_by_warehouse.values())
	if not total_remaining_qty:
		return 0.0

	matched_qty = sum(plan_qty_by_warehouse.values()) - total_remaining_qty
	unmatched_qty = min(sum(work_order_qty_by_warehouse.values()) - matched_qty, total_remaining_qty)
	remaining_qty = remaining_qty_by_warehouse.get(warehouse, 0.0)
	return remaining_qty - remaining_qty * unmatched_qty / total_remaining_qty


def _get_plan_reservations(item_code):
	return _group_by_plan_and_warehouse(
		_get_material_request_plan_query(item_code), _get_sub_assembly_plan_query(item_code)
	)


def _get_material_request_plan_query(item_code):
	table = frappe.qb.DocType("Production Plan")
	child = frappe.qb.DocType("Material Request Plan Item")
	return (
		frappe.qb.from_(table)
		.inner_join(child)
		.on(table.name == child.parent)
		.select(
			table.name.as_("production_plan"),
			child.warehouse,
			Sum(child.required_bom_qty).as_("reserved_qty"),
		)
		.where(_is_open_plan(table) & (child.item_code == item_code))
		.groupby(table.name, child.warehouse)
	)


def _get_sub_assembly_plan_query(item_code):
	table = frappe.qb.DocType("Production Plan")
	child = frappe.qb.DocType("Production Plan Sub Assembly Item")
	return (
		frappe.qb.from_(table)
		.inner_join(child)
		.on(table.name == child.parent)
		.select(
			table.name.as_("production_plan"),
			child.fg_warehouse.as_("warehouse"),
			Sum(child.required_qty).as_("reserved_qty"),
		)
		.where(
			_is_open_plan(table)
			& (child.production_item == item_code)
			& (child.type_of_manufacturing == "In House")
		)
		.groupby(table.name, child.fg_warehouse)
	)


def _is_open_plan(table):
	return (table.docstatus == 1) & table.status.notin(["Completed", "Closed"])


def _get_work_order_reservations(item_code, plan_names):
	work_order = frappe.qb.DocType("Work Order")
	work_order_item = frappe.qb.DocType("Work Order Item")
	query = (
		frappe.qb.from_(work_order)
		.from_(work_order_item)
		.select(
			work_order.production_plan,
			work_order_item.source_warehouse.as_("warehouse"),
			Sum(work_order_item.required_qty).as_("reserved_qty"),
		)
		.where(
			(work_order_item.item_code == item_code)
			& (work_order_item.parent == work_order.name)
			& (work_order.docstatus == 1)
			& (IfNull(work_order_item.source_warehouse, "") != "")
			& work_order.production_plan.isin(plan_names)
		)
		.groupby(work_order.production_plan, work_order_item.source_warehouse)
	)
	return _group_by_plan_and_warehouse(query)


def _group_by_plan_and_warehouse(*queries):
	reservations = defaultdict(lambda: defaultdict(float))
	for query in queries:
		for row in query.run(as_dict=True):
			reservations[row.production_plan][row.warehouse] += flt(row.reserved_qty)
	return reservations


def get_non_completed_production_plans():
	table = frappe.qb.DocType("Production Plan")

	return (
		frappe.qb.from_(table)
		.select(table.name)
		.distinct()
		.where((table.docstatus == 1) & (table.status.notin(["Completed", "Closed"])))
	).run(pluck="name")


def get_raw_materials_of_sub_assembly_items(
	existing_sub_assembly_items,
	item_details,
	company,
	bom_no,
	include_non_stock_items,
	sub_assembly_items,
	planned_qty=1,
):
	bei = frappe.qb.DocType("BOM Item")
	bom = frappe.qb.DocType("BOM")
	item = frappe.qb.DocType("Item")
	item_default = frappe.qb.DocType("Item Default")
	item_uom = frappe.qb.DocType("UOM Conversion Detail")

	query = (
		frappe.qb.from_(bei)
		.join(bom)
		.on(bom.name == bei.parent)
		.join(item)
		.on(item.name == bei.item_code)
		.left_join(item_default)
		.on((item_default.parent == item.name) & (item_default.company == company))
		.left_join(item_uom)
		.on((item.name == item_uom.parent) & (item_uom.uom == item.purchase_uom))
		.select(
			(IfNull(Sum(bei.stock_qty / IfNull(bom.quantity, 1)), 0) * planned_qty).as_("qty"),
			item.item_name,
			item.name.as_("item_code"),
			bei.description,
			bei.stock_uom,
			bei.is_phantom_item,
			bei.bom_no,
			item.min_order_qty,
			bei.source_warehouse,
			item.default_material_request_type,
			item.min_order_qty,
			item_default.default_warehouse,
			item.purchase_uom,
			item_uom.conversion_factor,
			item.safety_stock,
			bom.item.as_("main_bom_item"),
			bom.name.as_("main_bom"),
		)
		.where(
			(bei.docstatus == 1)
			& (bei.is_sub_assembly_item == 0)
			& (bom.name == bom_no)
			& (
				(item.is_stock_item.isin([0, 1]) if include_non_stock_items else item.is_stock_item == 1)
				| (bei.is_phantom_item == 1)
			)
		)
		.groupby(bei.item_code, bei.stock_uom)
	)

	for item in query.run(as_dict=True):
		key = (item.item_code, item.bom_no)
		existing_key = (item.item_code, item.bom_no or item.main_bom)

		if item.bom_no and not item.is_phantom_item and key not in sub_assembly_items:
			continue

		if not item.is_phantom_item and existing_key in existing_sub_assembly_items:
			continue

		if item.bom_no:
			recursion_qty = flt(item.get("qty")) if item.is_phantom_item else flt(sub_assembly_items[key])
			get_raw_materials_of_sub_assembly_items(
				existing_sub_assembly_items,
				item_details,
				company,
				item.bom_no,
				include_non_stock_items,
				sub_assembly_items,
				planned_qty=recursion_qty,
			)
			if not item.is_phantom_item:
				existing_sub_assembly_items.add(existing_key)
		else:
			if not item.conversion_factor and item.purchase_uom:
				item.conversion_factor = get_uom_conversion_factor(item.item_code, item.purchase_uom)

			if details := item_details.get((item.get("item_code"), item.get("main_bom"))):
				details.qty += item.get("qty")
			else:
				item_details.setdefault((item.get("item_code"), item.get("main_bom")), item)

	return item_details


@frappe.whitelist()
def sales_order_query(doctype=None, txt=None, searchfield=None, start=None, page_len=None, filters=None):
	frappe.has_permission("Production Plan", throw=True)

	if not filters:
		filters = {}

	so_table = frappe.qb.DocType("Sales Order")
	table = frappe.qb.DocType("Sales Order Item")

	query = (
		frappe.qb.from_(so_table)
		.join(table)
		.on(table.parent == so_table.name)
		.select(table.parent)
		.distinct()
		.where(
			((table.stock_qty - _reserved_qty_from_stock(table)) > table.production_plan_qty)
			& (table.delivered_qty < table.qty)
			& (table.docstatus == 1)
		)
	)

	if filters.get("company"):
		query = query.where(so_table.company == filters.get("company"))

	if filters.get("sales_orders"):
		query = query.where(so_table.name.isin(filters.get("sales_orders")))

	if filters.get("item_code"):
		query = query.where(table.item_code == filters.get("item_code"))

	if txt:
		query = query.where(table.parent.like(f"%{txt}%"))

	for condition in get_user_permission_conditions_qb("Sales Order", so_table):
		query = query.where(condition)

	if page_len:
		query = query.limit(page_len)

	if start:
		query = query.offset(start)

	return query.run()


@deprecated(
	f"{__name__}.get_reserved_qty_for_sub_assembly",
	"2026-10-07",
	"v18",
	"Use get_reserved_qty_for_production_plan, which also counts sub-assembly items.",
)
def get_reserved_qty_for_sub_assembly(item_code, warehouse):
	return get_reserved_qty_for_production_plan(item_code, warehouse)


@frappe.whitelist()
def make_stock_reservation_entries(doc, items=None, table_name=None, notify=False):
	"""Whitelisted entry point: authorise the caller against the Production Plan, then reserve."""
	if isinstance(doc, str):
		doc = parse_json(doc)
		doc = frappe.get_doc("Production Plan", doc.get("name"))

	frappe.has_permission("Production Plan", "write", doc=doc, throw=True)
	reserve_stock_for_production_plan(doc, items, table_name, notify)


def reserve_stock_for_production_plan(doc, items=None, table_name=None, notify=False):
	"""Reserve stock for a Production Plan. Internal: no permission check, because the Production
	Plan submit and cancel lifecycles reach it for a user who need not hold Production Plan write.
	The cancelled branch unreserves, so the whitelisted entry point above needs the same right as
	the cancel sibling.
	"""
	if items and isinstance(items, str):
		items = parse_json(items)

	mapper = {
		"sub_assembly_items": {
			"table_name": "sub_assembly_items",
			"qty_field": "required_qty",
			"warehouse_field": "fg_warehouse",
		},
		"mr_items": {
			"table_name": "mr_items",
			"qty_field": "required_bom_qty",
			"warehouse_field": "warehouse",
		},
	}

	for child_table_name in mapper:
		if table_name and table_name != child_table_name:
			continue

		sre = StockReservation(doc, items=items, kwargs=mapper[child_table_name])
		if doc.docstatus == 1:
			sre_created = sre.make_stock_reservation_entries()
			if sre_created:
				frappe.msgprint(_("Stock Reservation Entries Created"), alert=True)
		elif doc.docstatus == 2:
			sre.cancel_stock_reservation_entries()

	doc.reload()


@frappe.whitelist()
def cancel_stock_reservation_entries(doc, sre_list):
	"""Whitelisted entry point: authorise the caller against the Production Plan, then unreserve."""
	if isinstance(doc, str):
		doc = parse_json(doc)
		doc = frappe.get_doc("Production Plan", doc.get("name"))

	frappe.has_permission("Production Plan", "write", doc=doc, throw=True)

	sre = StockReservation(doc)
	sre.cancel_stock_reservation_entries(sre_list)

	doc.reload()


def get_subcontracted_received_qty(po_details):
	"""Accepted finished good qty from Subcontracting Receipts, by Purchase Order Item."""
	if not po_details:
		return {}

	scr_item = frappe.qb.DocType("Subcontracting Receipt Item")
	sco_item = frappe.qb.DocType("Subcontracting Order Item")
	# return rows don't carry purchase_order_item, so link via the subcontracting order item
	return_against = frappe.qb.DocType("Subcontracting Receipt Item").as_("return_against")

	return frappe._dict(
		frappe.qb.from_(scr_item)
		.inner_join(sco_item)
		.on(scr_item.subcontracting_order_item == sco_item.name)
		.left_join(return_against)
		.on(scr_item.subcontracting_receipt_item == return_against.name)
		.select(sco_item.purchase_order_item, Sum(scr_item.qty))
		.where(
			(scr_item.docstatus == 1)
			& sco_item.purchase_order_item.isin(po_details)
			# skip returns of rejected qty, they come out of the rejected warehouse
			& (
				return_against.name.isnull()
				| (scr_item.warehouse != IfNull(return_against.rejected_warehouse, ""))
			)
		)
		.groupby(sco_item.purchase_order_item)
		.run()
	)


def update_subcontracted_received_qty(subcontracting_order_items: list[str]):
	"""Set the accepted finished good qty received on the plan's subcontracted sub-assembly rows."""
	if not subcontracting_order_items:
		return

	po_item = frappe.qb.DocType("Purchase Order Item")
	sco_item = frappe.qb.DocType("Subcontracting Order Item")
	sub_assembly_items = (
		frappe.qb.from_(sco_item)
		.inner_join(po_item)
		.on(po_item.name == sco_item.purchase_order_item)
		.select(po_item.production_plan_sub_assembly_item)
		.distinct()
		.where(
			sco_item.name.isin(subcontracting_order_items)
			& (IfNull(po_item.production_plan_sub_assembly_item, "") != "")
		)
		.run(pluck=True)
	)
	if not sub_assembly_items:
		return

	po_items = frappe.get_all(
		"Purchase Order Item",
		filters={"production_plan_sub_assembly_item": ("in", sub_assembly_items), "docstatus": 1},
		fields=["name", "production_plan_sub_assembly_item", "production_plan"],
	)
	received_qty = get_subcontracted_received_qty([row.name for row in po_items])

	sub_assembly_received_qty = dict.fromkeys(sub_assembly_items, 0.0)
	for row in po_items:
		sub_assembly_received_qty[row.production_plan_sub_assembly_item] += flt(received_qty.get(row.name))

	precision = frappe.get_precision("Production Plan Sub Assembly Item", "received_qty")
	for name, qty in sub_assembly_received_qty.items():
		frappe.db.set_value("Production Plan Sub Assembly Item", name, "received_qty", flt(qty, precision))

	# so an open plan form can't save its stale received qty back
	frappe.db.set_value(
		"Production Plan",
		{"name": ("in", list({row.production_plan for row in po_items}))},
		{"modified": now(), "modified_by": frappe.session.user},
		update_modified=False,
	)
