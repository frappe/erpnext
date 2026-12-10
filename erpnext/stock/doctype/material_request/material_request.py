# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

# ERPNext - web based ERP (http://erpnext.com)
# For license information, please see license.txt


import json

import frappe
import frappe.defaults
from frappe import _, msgprint
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder import Case, Order
from frappe.query_builder.functions import IfNull, Min, Sum
from frappe.utils import (
	cint,
	comma_and,
	cstr,
	flt,
	get_link_to_form,
	getdate,
	new_line_sep,
	nowdate,
)

from erpnext.buying.utils import check_on_hold_or_closed_status, validate_for_items
from erpnext.controllers.buying_controller import BuyingController
from erpnext.controllers.mapper import get_qty_already_mapped
from erpnext.manufacturing.doctype.work_order.work_order import get_item_details
from erpnext.setup.doctype.brand.brand import get_brand_defaults
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.stock.doctype.item.item import get_item_defaults
from erpnext.stock.doctype.price_list.price_list import is_price_list_enabled
from erpnext.stock.get_item_details import get_default_supplier, get_price_list_rate_for
from erpnext.stock.stock_balance import get_indented_qty, update_bin_qty
from erpnext.subcontracting.doctype.subcontracting_bom.subcontracting_bom import (
	get_subcontracting_boms_for_finished_goods,
)

form_grid_templates = {"items": "templates/form_grid/material_request_grid.html"}


class MaterialRequest(BuyingController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.material_request_item.material_request_item import MaterialRequestItem

		amended_from: DF.Link | None
		auto_created_via_reorder: DF.Check
		buying_price_list: DF.Link | None
		company: DF.Link
		customer: DF.Link | None
		items: DF.Table[MaterialRequestItem]
		job_card: DF.Link | None
		letter_head: DF.Link | None
		material_request_type: DF.Literal[
			"Purchase",
			"Material Transfer",
			"Material Issue",
			"Manufacture",
			"Subcontracting",
			"Customer Provided",
		]
		naming_series: DF.Literal["MAT-MR-.YYYY.-"]
		per_ordered: DF.Percent
		per_received: DF.Percent
		scan_barcode: DF.Data | None
		schedule_date: DF.Date | None
		select_print_heading: DF.Link | None
		set_from_warehouse: DF.Link | None
		set_warehouse: DF.Link | None
		status: DF.Literal[
			"",
			"Draft",
			"Submitted",
			"Stopped",
			"Cancelled",
			"Pending",
			"Partially Ordered",
			"Partially Received",
			"Ordered",
			"Issued",
			"Transferred",
			"Received",
		]
		tc_name: DF.Link | None
		terms: DF.TextEditor | None
		title: DF.Data | None
		transaction_date: DF.Date
		transfer_status: DF.Literal["", "Not Started", "In Transit", "Completed"]
		work_order: DF.Link | None
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.status_updater = [
			{
				"source_dt": "Material Request Item",
				"target_dt": "Sales Order Item",
				"target_field": "requested_qty",
				"target_parent_dt": "Sales Order",
				"target_parent_field": "",
				"join_field": "sales_order_item",
				"target_ref_field": "stock_qty",
				"source_field": "stock_qty",
			},
			{
				"source_dt": "Material Request Item",
				"target_dt": "Packed Item",
				"target_field": "requested_qty",
				"target_parent_dt": "Sales Order",
				"join_field": "packed_item",
				"target_ref_field": "qty",
				# packed item qty is in the component's stock uom
				"source_field": "stock_qty",
			},
		]

	def check_if_already_pulled(self):
		pass

	def validate_with_previous_doc(self):
		super().validate_with_previous_doc(
			{
				"Sales Order": {
					"ref_dn_field": "sales_order",
					"compare_fields": [["company", "="]],
				},
				"Sales Order Item": {
					"ref_dn_field": "sales_order_item",
					"compare_fields": [["item_code", "="], ["uom", "="], ["conversion_factor", "="]],
					"is_child_table": True,
					"allow_duplicate_prev_row_id": True,
				},
			}
		)

	def validate_qty_against_so(self):
		so_items = {}  # Format --> {'SO/00001': {'Item/001': 120, 'Item/002': 24}}
		for d in self.get("items"):
			if d.sales_order:
				if d.sales_order not in so_items:
					so_items[d.sales_order] = {d.item_code: flt(d.qty)}
				else:
					if d.item_code not in so_items[d.sales_order]:
						so_items[d.sales_order][d.item_code] = flt(d.qty)
					else:
						so_items[d.sales_order][d.item_code] += flt(d.qty)

		for so_no in so_items.keys():
			for item in so_items[so_no].keys():
				already_indented = frappe.db.sql(
					"""select sum(qty)
					from `tabMaterial Request Item`
					where item_code = %s and sales_order = %s and
					docstatus = 1 and parent != %s""",
					(item, so_no, self.name),
				)
				already_indented = already_indented and flt(already_indented[0][0]) or 0

				actual_so_qty = frappe.db.sql(
					"""select sum(stock_qty) from `tabSales Order Item`
					where parent = %s and item_code = %s and docstatus = 1""",
					(so_no, item),
				)
				actual_so_qty = actual_so_qty and flt(actual_so_qty[0][0]) or 0

				if actual_so_qty and (flt(so_items[so_no][item]) + already_indented > actual_so_qty):
					frappe.throw(
						_(
							"Material Request of maximum {0} can be made for Item {1} against Sales Order {2}"
						).format(actual_so_qty - already_indented, item, so_no)
					)

	def set_item_amounts(self):
		precision = self.precision("amount", "items")
		for item in self.items:
			item.amount = flt(flt(item.qty) * flt(item.rate), precision)

	def validate(self):
		self.clear_source_warehouse()
		self.validate_material_request_type()
		super().validate()

		self.validate_schedule_date()
		self.set_item_amounts()
		self.check_for_on_hold_or_closed_status("Sales Order", "sales_order")
		self.validate_with_previous_doc()
		self.validate_uom_is_integer("uom", "qty")
		self.validate_uom_is_integer("stock_uom", "stock_qty")

		if not self.status:
			self.status = "Draft"

		from erpnext.controllers.status_updater import validate_status

		validate_status(
			self.status,
			[
				"Draft",
				"Submitted",
				"Stopped",
				"Cancelled",
				"Pending",
				"Partially Ordered",
				"Ordered",
				"Issued",
				"Transferred",
				"Received",
			],
		)

		validate_for_items(self)

		self.set_title()
		# self.validate_qty_against_so()
		# NOTE: Since Item BOM and FG quantities are combined, using current data, it cannot be validated
		# Though the creation of Material Request from a Production Plan can be rethought to fix this

		self.reset_default_field_value("set_warehouse", "items", "warehouse")
		self.reset_default_field_value("set_from_warehouse", "items", "from_warehouse")

		self.validate_pp_qty()
		self.set_buying_price_list()

	def set_buying_price_list(self):
		if not is_valid_buying_price_list(self.buying_price_list):
			self.buying_price_list = None

		if self.buying_price_list:
			return

		default_price_list = frappe.defaults.get_defaults().buying_price_list
		if is_valid_buying_price_list(default_price_list) and frappe.has_permission(
			"Price List", "read", default_price_list
		):
			self.buying_price_list = default_price_list

	def on_update(self):
		if (
			self.get_doc_before_save()
			and self.buying_price_list
			and self.has_value_changed("buying_price_list")
		):
			self.update_item_rates()

	def update_item_rates(self):
		price_not_uom_dependent = frappe.get_value(
			"Price List", self.buying_price_list, "price_not_uom_dependent"
		)
		precision = self.precision("amount", "items")
		for item in self.items:
			rate = get_price_list_rate_for(
				frappe._dict(
					{
						"price_list": self.buying_price_list,
						"uom": item.uom,
						"transaction_date": self.transaction_date,
						"qty": item.qty,
						"stock_uom": item.stock_uom,
						"conversion_factor": item.conversion_factor,
						"price_list_uom_dependant": price_not_uom_dependent,
					}
				),
				item.item_code,
			)
			if rate is not None:
				item.db_set(
					{
						"price_list_rate": rate,
						"rate": rate,
						"amount": flt(rate * item.qty, precision),
					}
				)

		frappe.msgprint(
			_("Item rates have been updated based on the selected Buying Price List {0}").format(
				self.buying_price_list
			),
			alert=True,
		)

	def validate_pp_qty(self):
		items_from_pp = [item for item in self.items if item.material_request_plan_item]
		if not items_from_pp:
			return

		plan_items = self.get_plan_items(items_from_pp)
		requested_qty = {}
		for item in items_from_pp:
			row = plan_items[item.material_request_plan_item]
			precision = item.precision("qty")
			available_qty = flt(flt(row.quantity) - flt(row.requested_qty), precision)
			qty = get_qty_in_plan_uom(item, row)
			requested_qty[row.name] = requested_qty.get(row.name, 0) + qty
			if max(flt(qty, precision), flt(requested_qty[row.name], precision)) > available_qty:
				frappe.throw(
					_("Quantity cannot be greater than {0} for Item {1}").format(
						available_qty, item.item_code
					)
				)

	def get_plan_items(self, items):
		return {
			row.name: row
			for row in frappe.get_all(
				"Material Request Plan Item",
				filters={"name": ("in", {item.material_request_plan_item for item in items})},
				fields=["name", "quantity", "requested_qty", "conversion_factor"],
			)
		}

	def before_update_after_submit(self):
		self.validate_schedule_date()

	def clear_source_warehouse(self):
		"""Source Warehouse is only used by Material Transfer, so it stays hidden and stale otherwise."""
		if self.material_request_type == "Material Transfer":
			return

		for item in self.items:
			item.from_warehouse = None

	def validate_material_request_type(self):
		"""Validate fields in accordance with selected type"""

		if self.material_request_type == "Customer Provided":
			self.validate_customer_provided_items()
		else:
			self.customer = None

		if self.material_request_type == "Subcontracting":
			self.validate_subcontracted_items()

	def validate_customer_provided_items(self):
		items = {d.item_code for d in self.items if d.item_code}
		provided_items = frappe.get_all(
			"Item", filters={"name": ("in", items), "is_customer_provided_item": 1}, pluck="name"
		)
		if other_items := items - set(provided_items):
			frappe.throw(
				_("Items {0} are not Customer Provided Items").format(
					", ".join(frappe.bold(d) for d in sorted(other_items))
				)
			)

	def validate_subcontracted_items(self):
		items = frappe.get_all(
			"Item",
			filters={"name": ["in", list({d.item_code for d in self.items if d.item_code})]},
			fields=["name", "is_stock_item", "is_sub_contracted_item"],
		)
		items = {d.name: d for d in items}

		for row in self.items:
			item = items.get(row.item_code)
			if item and not (item.is_stock_item and item.is_sub_contracted_item):
				frappe.throw(
					_(
						"Row #{0}: Item {1} must be a stock item with Supply Raw Materials for Purchase enabled for a Subcontracting Material Request"
					).format(row.idx, get_link_to_form("Item", row.item_code)),
					title=_("Invalid Item"),
				)

	def set_title(self):
		"""Set title as comma separated list of items"""
		if not self.title:
			items = ", ".join([d.item_name for d in self.items][:3])
			self.title = _("{0} Request for {1}").format(_(self.material_request_type), items)[:100]

	def on_submit(self):
		self.update_requested_qty_in_production_plan()
		self.update_requested_qty()
		self.update_requested_qty_in_job_card()
		self.update_requested_qty_in_work_order()
		self.update_prevdoc_status()
		if self.material_request_type == "Purchase" and frappe.db.exists(
			"Budget", {"applicable_on_material_request": 1, "docstatus": 1}
		):
			self.validate_budget()

	def before_save(self):
		self.set_status(update=True)

	def before_submit(self):
		self.set_status(update=True)
		self.validate_pending_qty_in_job_card()
		self.validate_pending_qty_in_work_order()

	def validate_pending_qty_in_job_card(self):
		if self.job_card:
			job_card = frappe.get_doc("Job Card", self.job_card, for_update=True)
			job_card.validate_incoming_material_demand(self)

	def validate_pending_qty_in_work_order(self):
		"""Job card requests are tracked on the job card, not the work order."""
		if not self.work_order or self.job_card or self.material_request_type != "Material Transfer":
			return

		work_order = frappe.get_doc("Work Order", self.work_order, for_update=True)
		incoming = {}
		for row in self.items:
			incoming[row.item_code] = incoming.get(row.item_code, 0.0) + flt(row.stock_qty)

		work_order.validate_incoming_material_demand(incoming)

	def before_cancel(self):
		# if MRQ is already closed, no point saving the document
		check_on_hold_or_closed_status(self.doctype, self.name)

		self.set_status(update=True, status="Cancelled")

	def check_modified_date(self):
		mod_db = frappe.db.sql("""select modified from `tabMaterial Request` where name = %s""", self.name)
		date_diff = frappe.db.sql("""select TIMEDIFF(%s, %s)""", (mod_db[0][0], cstr(self.modified)))

		if date_diff and date_diff[0][0]:
			frappe.throw(_("{0} {1} has been modified. Please refresh.").format(_(self.doctype), self.name))

	def update_status(self, status):
		self.check_modified_date()
		self.status_can_change(status)
		self.set_status(update=True, status=status)
		self.update_requested_qty()
		self.update_requested_qty_in_job_card()
		self.update_requested_qty_in_work_order()

	def status_can_change(self, status):
		"""
		validates that `status` is acceptable for the present controller status
		and throws an Exception if otherwise.
		"""
		if self.status and self.status == "Cancelled":
			# cancelled documents cannot change
			if status != self.status:
				frappe.throw(
					_("{0} {1} is cancelled so the action cannot be completed").format(
						_(self.doctype), self.name
					),
					frappe.InvalidStatusError,
				)

		elif self.status and self.status == "Draft":
			# draft document to pending only
			if status != "Pending":
				frappe.throw(
					_("{0} {1} has not been submitted so the action cannot be completed").format(
						_(self.doctype), self.name
					),
					frappe.InvalidStatusError,
				)

	def on_cancel(self):
		self.update_requested_qty_in_production_plan(cancel=True)
		self.update_requested_qty()
		self.update_requested_qty_in_job_card()
		self.update_requested_qty_in_work_order()
		self.update_prevdoc_status()

	def get_mr_items_ordered_qty(self, mr_items):
		mr_items_ordered_qty = {}
		mr_items = [d.name for d in self.get("items") if d.name in mr_items]

		doctype = qty_field = None
		if self.material_request_type in ("Material Issue", "Material Transfer", "Customer Provided"):
			doctype = frappe.qb.DocType("Stock Entry Detail")
			qty_field = doctype.transfer_qty
		elif self.material_request_type == "Manufacture":
			doctype = frappe.qb.DocType("Work Order")
			qty_field = (
				Case()
				.when(
					(doctype.status == "Closed") & (doctype.produced_qty < doctype.qty), doctype.produced_qty
				)
				.else_(doctype.qty)
			)

		if doctype and qty_field:
			query = (
				frappe.qb.from_(doctype)
				.select(doctype.material_request_item, Sum(qty_field))
				.where(
					(doctype.material_request == self.name)
					& (doctype.material_request_item.isin(mr_items))
					& (doctype.docstatus == 1)
				)
				.groupby(doctype.material_request_item)
			)

			mr_items_ordered_qty = frappe._dict(query.run())

		return mr_items_ordered_qty

	def update_completed_qty(self, mr_items=None, update_modified=True):
		if self.material_request_type == "Purchase":
			return

		if not mr_items:
			mr_items = [d.name for d in self.get("items")]

		mr_items_ordered_qty = self.get_mr_items_ordered_qty(mr_items)
		mr_qty_allowance = frappe.db.get_single_value("Stock Settings", "mr_qty_allowance")

		for d in self.get("items"):
			precision = d.precision("ordered_qty")
			if d.name in mr_items:
				if self.material_request_type in ("Material Issue", "Material Transfer", "Customer Provided"):
					d.ordered_qty = flt(mr_items_ordered_qty.get(d.name))

					if mr_qty_allowance:
						allowed_qty = flt(
							(d.stock_qty + (d.stock_qty * (mr_qty_allowance / 100))),
							d.precision("ordered_qty"),
						)

						if d.ordered_qty and flt(d.ordered_qty, precision) > flt(allowed_qty, precision):
							frappe.throw(
								_(
									"The total Issue / Transfer quantity {0} in Material Request {1}  cannot be greater than allowed requested quantity {2} for Item {3}"
								).format(d.ordered_qty, d.parent, allowed_qty, d.item_code)
							)

					elif d.ordered_qty and flt(d.ordered_qty, precision) > flt(d.stock_qty, precision):
						frappe.throw(
							_(
								"The total Issue / Transfer quantity {0} in Material Request {1} cannot be greater than requested quantity {2} for Item {3}"
							).format(d.ordered_qty, d.parent, d.qty, d.item_code)
						)

				elif self.material_request_type == "Manufacture":
					ordered_qty = flt(mr_items_ordered_qty.get(d.name))
					self.validate_work_order_qty(d, ordered_qty, mr_qty_allowance)
					d.ordered_qty = ordered_qty

				frappe.db.set_value(d.doctype, d.name, "ordered_qty", d.ordered_qty)

		self.update_per_ordered(update_modified)
		self.update_requested_qty_in_work_order()

	def update_per_ordered(self, update_modified=True):
		self._update_percent_field(
			{
				"target_dt": "Material Request Item",
				"target_parent_dt": self.doctype,
				"target_parent_field": "per_ordered",
				"target_ref_field": "stock_qty",
				"target_field": "ordered_qty",
				"name": self.name,
			},
			update_modified,
		)

	def update_requested_qty_in_work_order(self):
		"""Refresh both counters: stop and cancel also flip pick list coverage."""
		if not self.work_order or self.material_request_type != "Material Transfer":
			return

		work_order = frappe.get_doc("Work Order", self.work_order)
		work_order.update_requested_qty_for_required_items()
		work_order.update_picked_qty_for_required_items()

	def update_requested_qty_in_job_card(self):
		if self.job_card:
			frappe.get_doc("Job Card", self.job_card).set_requested_qty()

	def validate_work_order_qty(self, row, ordered_qty, mr_qty_allowance):
		precision = row.precision("ordered_qty")
		if flt(ordered_qty, precision) <= flt(row.ordered_qty, precision):
			return

		if self.status == "Stopped":
			frappe.throw(_("Material Request {0} is stopped").format(self.name), frappe.InvalidStatusError)

		allowed_qty = flt(row.stock_qty + row.stock_qty * flt(mr_qty_allowance) / 100, precision)
		if flt(ordered_qty, precision) > allowed_qty:
			frappe.throw(
				_(
					"The total Work Order quantity {0} in Material Request {1} cannot be greater than allowed requested quantity {2} for Item {3}"
				).format(ordered_qty, self.name, allowed_qty, row.item_code)
			)

	def update_requested_qty(self, mr_item_rows=None):
		"""update requested qty (before ordered_qty is updated)"""
		item_warehouses = dict.fromkeys(
			(d.item_code, d.warehouse)
			for d in self.get("items")
			if d.warehouse and (not mr_item_rows or d.name in mr_item_rows)
		)
		if not item_warehouses:
			return

		stock_items = set(
			frappe.get_all(
				"Item",
				filters={
					"name": ("in", {item_code for item_code, warehouse in item_warehouses}),
					"is_stock_item": 1,
				},
				pluck="name",
			)
		)

		for item_code, warehouse in item_warehouses:
			if item_code not in stock_items:
				continue

			update_bin_qty(
				item_code,
				warehouse,
				{
					"indented_qty": get_indented_qty(item_code, warehouse),
				},
			)

	def update_requested_qty_in_production_plan(self, cancel=False):
		items_from_pp = [d for d in self.items if d.production_plan and d.material_request_plan_item]
		if not items_from_pp:
			return

		update_plan_item_requested_qty({d.material_request_plan_item for d in items_from_pp})
		update_production_plan_status({d.production_plan for d in items_from_pp})


def update_production_plan_status(production_plans):
	for production_plan in production_plans:
		doc = frappe.get_doc("Production Plan", production_plan)
		doc.flags.ignore_permissions = True
		doc.set_status()
		doc.db_set("status", doc.status)


def update_plan_item_requested_qty(plan_item_names):
	mr_item = frappe.qb.DocType("Material Request Item")
	plan_item = frappe.qb.DocType("Material Request Plan Item")
	requested = (
		frappe.qb.from_(plan_item)
		.left_join(mr_item)
		.on((mr_item.material_request_plan_item == plan_item.name) & (mr_item.docstatus == 1))
		.select(
			plan_item.name, plan_item.conversion_factor, Sum(IfNull(mr_item.stock_qty, 0)).as_("stock_qty")
		)
		.where(plan_item.name.isin(list(plan_item_names)))
		.groupby(plan_item.name, plan_item.conversion_factor)
	).run(as_dict=True)

	for row in requested:
		requested_qty = flt(row.stock_qty) / (flt(row.conversion_factor) or 1)
		frappe.db.set_value("Material Request Plan Item", row.name, "requested_qty", requested_qty)


def get_qty_in_plan_uom(item, plan_item):
	return flt(item.stock_qty) / (flt(plan_item.conversion_factor) or 1)


def validate_request_not_stopped(source_name):
	if frappe.db.get_value("Material Request", source_name, "status") == "Stopped":
		frappe.throw(_("Material Request {0} is stopped").format(source_name), frappe.InvalidStatusError)


def get_open_pick_qty(material_request: str) -> dict[str, float]:
	"""Stock qty picked on submitted pick lists but not yet transferred, per request row."""
	pick_list = frappe.qb.DocType("Pick List")
	pick_list_item = frappe.qb.DocType("Pick List Item")
	rows = (
		frappe.qb.from_(pick_list_item)
		.join(pick_list)
		.on(pick_list.name == pick_list_item.parent)
		.select(
			pick_list_item.material_request_item,
			Sum(pick_list_item.picked_qty - pick_list_item.transferred_qty),
		)
		.where((pick_list.docstatus == 1) & (pick_list_item.material_request == material_request))
		.groupby(pick_list_item.material_request_item)
	).run()

	return {row_name: flt(qty) for row_name, qty in rows}


def get_pending_pick_qty(row, open_pick_qty: dict[str, float]):
	# ordered_qty already holds what open picks transferred, so add only the untransferred part
	return flt(row.stock_qty) - flt(row.ordered_qty) - flt(open_pick_qty.get(row.name))


def get_draft_work_order_qty(material_request):
	work_order = frappe.qb.DocType("Work Order")
	return frappe._dict(
		frappe.qb.from_(work_order)
		.select(work_order.material_request_item, Sum(work_order.qty))
		.where((work_order.material_request == material_request) & (work_order.docstatus == 0))
		.groupby(work_order.material_request_item)
		.run()
	)


def is_valid_buying_price_list(price_list: str | None) -> bool:
	return is_price_list_enabled(price_list) and bool(frappe.get_value("Price List", price_list, "buying"))


def update_completed_and_requested_qty(stock_entry, method):
	if stock_entry.doctype == "Stock Entry":
		material_request_map = {}

		for d in stock_entry.get("items"):
			if d.material_request:
				material_request_map.setdefault(d.material_request, []).append(d.material_request_item)

		for mr, mr_item_rows in material_request_map.items():
			if mr and mr_item_rows:
				mr_obj = frappe.get_doc("Material Request", mr)

				if mr_obj.status in ["Stopped", "Cancelled"]:
					frappe.throw(
						_("{0} {1} is cancelled or stopped").format(_("Material Request"), mr),
						frappe.InvalidStatusError,
					)

				mr_obj.update_completed_qty(mr_item_rows)
				mr_obj.update_requested_qty(mr_item_rows)


def set_missing_values(source, target_doc):
	if target_doc.doctype == "Purchase Order" and getdate(target_doc.schedule_date) < getdate(nowdate()):
		target_doc.schedule_date = None
	target_doc.run_method("set_missing_values")
	target_doc.run_method("calculate_taxes_and_totals")


def get_source_item_for_qty(item, qty):
	"""Copy of the source row whose pending quantity is the requested quantity."""
	source_item = frappe._dict(item.as_dict())
	source_item.ordered_qty = 0
	source_item.received_qty = 0
	source_item.stock_qty = flt(qty) * flt(item.conversion_factor)

	return source_item


def update_item(obj, target, source_parent):
	target.conversion_factor = obj.conversion_factor

	qty = obj.ordered_qty or obj.received_qty
	target.qty = flt(flt(obj.stock_qty) - flt(qty)) / target.conversion_factor
	target.stock_qty = target.qty * target.conversion_factor
	if getdate(target.schedule_date) < getdate(nowdate()):
		target.schedule_date = None

	if target.fg_item:
		target.fg_item_qty = target.stock_qty
		if sc_bom := get_subcontracting_boms_for_finished_goods(target.fg_item):
			target.item_code = sc_bom.service_item
			target.uom = sc_bom.service_item_uom
			target.conversion_factor = (
				frappe.db.get_value(
					"UOM Conversion Detail",
					{"parent": sc_bom.service_item, "uom": sc_bom.service_item_uom},
					"conversion_factor",
				)
				or 1
			)
			target.qty = target.fg_item_qty * sc_bom.conversion_factor
			target.stock_qty = target.qty * target.conversion_factor


def notify_missing_service_items(purchase_order):
	finished_goods = list(
		dict.fromkeys(d.fg_item for d in purchase_order.items if d.fg_item and not d.item_code)
	)
	if not finished_goods:
		return

	frappe.msgprint(
		_(
			"No active Subcontracting BOM found for Finished Good {0}. Please select the Service Item manually for these rows."
		).format(comma_and([get_link_to_form("Item", fg_item) for fg_item in finished_goods])),
		title=_("Service Item Not Set"),
		indicator="orange",
	)


def get_list_context(context=None):
	from erpnext.controllers.website_list_for_contact import get_list_context

	list_context = get_list_context(context)
	list_context.update(
		{
			"show_sidebar": True,
			"show_search": True,
			"no_breadcrumbs": True,
			"title": _("Material Request"),
			"list_template": "templates/includes/list/list.html",
		}
	)

	return list_context


@frappe.whitelist()
def update_status(name, status):
	material_request = frappe.get_doc("Material Request", name)
	material_request.check_permission("write")
	material_request.update_status(status)


@frappe.whitelist()
def make_purchase_order(
	source_name: str,
	target_doc: str | dict | Document | None = None,
	args: str | dict | None = None,
):
	validate_request_not_stopped(source_name)
	if args is None:
		args = frappe.flags.args or {}
	if isinstance(args, str):
		args = json.loads(args)

	mapped_qty_by_item = get_qty_already_mapped(target_doc, "material_request_item", "stock_qty")

	is_subcontracted = (
		frappe.db.get_value("Material Request", source_name, "material_request_type") == "Subcontracting"
	)

	requested_qty = args.get("requested_qty") or {}

	def postprocess(source, target_doc):
		target_doc.is_subcontracted = is_subcontracted
		if args.get("supplier"):
			target_doc.supplier = args.get("supplier")
		set_missing_values(source, target_doc)

	def update_requested_item(obj, target, source_parent):
		if obj.name in requested_qty:
			obj = get_source_item_for_qty(obj, requested_qty[obj.name])
		update_item(obj, target, source_parent)
		if not target.rate and not target.price_list_rate:
			# unpriced rows fetch the price for the Purchase Order's supplier
			target.rate = target.price_list_rate = None

	def select_item(d):
		filtered_items = args.get("filtered_children", [])
		child_filter = d.name in filtered_items if filtered_items else True

		qty = (d.ordered_qty or d.received_qty) + flt(mapped_qty_by_item.get(d.name, 0))

		return qty < d.stock_qty and child_filter

	def generate_field_map():
		field_map = [
			["name", "material_request_item"],
			["parent", "material_request"],
			["sales_order", "sales_order"],
			["sales_order_item", "sales_order_item"],
			["wip_composite_asset", "wip_composite_asset"],
		]

		if is_subcontracted:
			field_map.extend([["item_code", "fg_item"], ["qty", "fg_item_qty"]])
		else:
			field_map.extend([["uom", "stock_uom"], ["uom", "uom"]])

		return field_map

	doclist = get_mapped_doc(
		"Material Request",
		source_name,
		{
			"Material Request": {
				"doctype": "Purchase Order",
				"validation": {
					"docstatus": ["=", 1],
					"material_request_type": ["in", ["Purchase", "Subcontracting"]],
				},
			},
			"Material Request Item": {
				"doctype": "Purchase Order Item",
				"field_map": generate_field_map(),
				"field_no_map": ["item_code", "item_name", "qty", "expense_account"]
				if is_subcontracted
				else [],
				"postprocess": update_requested_item,
				"condition": select_item,
			},
		},
		target_doc,
		postprocess,
	)

	if is_subcontracted:
		notify_missing_service_items(doclist)

	doclist.set_onload("load_after_mapping", False)
	return doclist


def get_default_supplier_for_item(item_code: str, company: str) -> str | None:
	return get_default_supplier(
		frappe._dict(),
		get_item_defaults(item_code, company),
		get_item_group_defaults(item_code, company),
		get_brand_defaults(item_code, company),
	)


@frappe.whitelist()
def get_item_default_suppliers(source_name: str, filtered_children: str | list | None = None) -> list[dict]:
	"""Pending items of the Material Request with their default supplier."""
	filtered_children = frappe.parse_json(filtered_children) if filtered_children else []

	material_request = frappe.get_doc("Material Request", source_name)
	material_request.check_permission("read")

	items = []
	for item in material_request.items:
		if filtered_children and item.name not in filtered_children:
			continue

		ordered_qty = flt(item.ordered_qty) or flt(item.received_qty)
		if ordered_qty >= flt(item.stock_qty):
			continue

		items.append(
			{
				"material_request_item": item.name,
				"item_code": item.item_code,
				"item_name": item.item_name,
				"pending_qty": (flt(item.stock_qty) - ordered_qty) / (flt(item.conversion_factor) or 1),
				"uom": item.uom,
				"supplier": get_default_supplier_for_item(item.item_code, material_request.company),
			}
		)

	return items


@frappe.whitelist(methods=["POST"])
def make_purchase_orders_by_supplier(source_name: str, item_suppliers: str | list) -> list[str]:
	"""Create one draft Purchase Order per supplier for the given Material Request items."""
	item_suppliers = frappe.parse_json(item_suppliers)
	if not item_suppliers:
		frappe.throw(_("Select at least one Item"))

	pending_items = {
		d["material_request_item"]: frappe._dict(d) for d in get_item_default_suppliers(source_name)
	}

	items_by_supplier = {}
	requested_items = set()
	for row in item_suppliers:
		row = frappe._dict(row)
		pending = pending_items.get(row.material_request_item) or frappe._dict()
		item_link = get_link_to_form("Item", row.item_code)

		if row.material_request_item in requested_items:
			frappe.throw(_("Item {0} cannot be ordered more than once").format(item_link))

		requested_items.add(row.material_request_item)

		if not row.supplier:
			frappe.throw(_("Select a Supplier for Item {0}").format(item_link))

		if flt(row.qty) <= 0 or flt(row.qty) > flt(pending.pending_qty):
			pending_qty = frappe.format_value(flt(pending.pending_qty), "Float")
			frappe.throw(
				_("Quantity for Item {0} must be greater than zero and cannot exceed {1}").format(
					item_link, frappe.bold(f"{pending_qty} {pending.uom or ''}".strip())
				)
			)

		items_by_supplier.setdefault(row.supplier, {})[row.material_request_item] = flt(row.qty)

	purchase_orders = []
	is_rescheduled = False
	for supplier, requested_qty in items_by_supplier.items():
		purchase_order = make_purchase_order(
			source_name,
			args={
				"supplier": supplier,
				"filtered_children": list(requested_qty),
				"requested_qty": requested_qty,
			},
		)
		for item in purchase_order.items:
			if not item.schedule_date:
				item.schedule_date = nowdate()
				is_rescheduled = True

		purchase_order.insert()
		purchase_orders.append(purchase_order.name)

	if is_rescheduled:
		frappe.toast(
			_("{0} was set to today for items whose requested date has passed").format(
				_(frappe.get_meta("Purchase Order Item").get_label("schedule_date"))
			),
			indicator="orange",
		)

	if len(purchase_orders) > 1:
		frappe.msgprint(
			_("{0} created").format(
				comma_and([get_link_to_form("Purchase Order", name) for name in purchase_orders])
			)
		)

	return purchase_orders


@frappe.whitelist()
def make_request_for_quotation(source_name: str, target_doc: str | dict | Document | None = None):
	validate_request_not_stopped(source_name)

	def update_item(obj, target, source_parent):
		qty = obj.ordered_qty or obj.received_qty
		target.qty = flt(flt(obj.stock_qty) - flt(qty)) / target.conversion_factor
		target.stock_qty = target.qty * target.conversion_factor

	def select_item(d):
		qty = d.ordered_qty or d.received_qty
		return qty < d.stock_qty

	doclist = get_mapped_doc(
		"Material Request",
		source_name,
		{
			"Material Request": {
				"doctype": "Request for Quotation",
				"validation": {"docstatus": ["=", 1], "material_request_type": ["=", "Purchase"]},
			},
			"Material Request Item": {
				"doctype": "Request for Quotation Item",
				"field_map": [
					["name", "material_request_item"],
					["parent", "material_request"],
					["project", "project_name"],
					["cost_center", "cost_center"],
				],
				"postprocess": update_item,
				"condition": select_item,
			},
		},
		target_doc,
	)

	return doclist


@frappe.whitelist()
def make_purchase_order_based_on_supplier(source_name, target_doc=None, args=None):
	mr = source_name

	supplier_items = get_items_based_on_default_supplier(args.get("supplier"))

	def postprocess(source, target_doc):
		target_doc.supplier = args.get("supplier")
		if getdate(target_doc.schedule_date) < getdate(nowdate()):
			target_doc.schedule_date = None
		target_doc.set(
			"items",
			[d for d in target_doc.get("items") if d.get("item_code") in supplier_items and d.get("qty") > 0],
		)

		set_missing_values(source, target_doc)

	target_doc = get_mapped_doc(
		"Material Request",
		mr,
		{
			"Material Request": {
				"doctype": "Purchase Order",
			},
			"Material Request Item": {
				"doctype": "Purchase Order Item",
				"field_map": [
					["name", "material_request_item"],
					["parent", "material_request"],
					["uom", "stock_uom"],
					["uom", "uom"],
				],
				"postprocess": update_item,
				"condition": lambda doc: doc.ordered_qty < doc.qty,
			},
		},
		target_doc,
		postprocess,
	)

	return target_doc


@frappe.whitelist()
def get_items_based_on_default_supplier(supplier: str):
	frappe.has_permission("Item", "select", throw=True)
	# Child rows are only candidates; return names allowed by the parent Item permissions.
	supplier_items = frappe.get_all(
		"Item Default", {"default_supplier": supplier, "parenttype": "Item"}, pluck="parent"
	)
	if not supplier_items:
		return []

	permitted_items = set(
		frappe.get_list("Item", filters={"name": ["in", supplier_items]}, pluck="name", limit=0)
	)
	return [item for item in supplier_items if item in permitted_items]


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_material_requests_based_on_supplier(doctype, txt, searchfield, start, page_len, filters):
	supplier = filters.get("supplier")
	supplier_items = get_items_based_on_default_supplier(supplier)

	if not supplier_items:
		frappe.throw(_("{0} is not the default supplier for any items.").format(supplier))

	mr_filters = [
		["material_request_type", "=", "Purchase"],
		["per_ordered", "<", 99.99],
		["docstatus", "=", 1],
		["status", "!=", "Stopped"],
		["company", "=", filters.get("company")],
	]

	if frappe.has_permission("Material Request", "read"):
		mr_filters.append(["Material Request Item", "item_code", "in", supplier_items])
	else:
		parents = frappe.get_all(
			"Material Request Item",
			filters={"item_code": ("in", supplier_items), "parenttype": "Material Request"},
			pluck="parent",
			distinct=True,
		)
		mr_filters.append(["name", "in", parents or [""]])

	if txt:
		mr_filters.append(["name", "like", f"%{txt}%"])

	if filters.get("transaction_date"):
		date = filters.get("transaction_date")[1]
		mr_filters.append(["transaction_date", "between", [date[0], date[1]]])

	# get_list applies the permission conditions but cannot order by a child-table column, and this
	# picker has always been ordered by Material Request Item.item_code. Resolve names, then order.
	permitted = frappe.get_list(
		"Material Request",
		filters=mr_filters,
		pluck="name",
		order_by="",
		limit_page_length=0,
	)

	if not permitted:
		return []

	mr = frappe.qb.DocType("Material Request")
	mr_item = frappe.qb.DocType("Material Request Item")

	# group_by, not distinct: frappe drops ORDER BY from a distinct query on Postgres. item_code is
	# aggregated because it is not a grouped column; Min() preserves the original ascending order.
	return (
		frappe.qb.from_(mr)
		.from_(mr_item)
		.select(mr.name, mr.transaction_date, mr.company)
		.where((mr.name == mr_item.parent) & mr.name.isin(permitted) & mr_item.item_code.isin(supplier_items))
		.groupby(mr.name, mr.transaction_date, mr.company)
		.orderby(Min(mr_item.item_code), order=Order.asc)
		.limit(cint(page_len))
		.offset(cint(start))
	).run()


@frappe.whitelist()
def make_supplier_quotation(source_name: str, target_doc: str | dict | Document | None = None):
	validate_request_not_stopped(source_name)

	def postprocess(source, target_doc):
		set_missing_values(source, target_doc)

	doclist = get_mapped_doc(
		"Material Request",
		source_name,
		{
			"Material Request": {
				"doctype": "Supplier Quotation",
				"validation": {"docstatus": ["=", 1], "material_request_type": ["=", "Purchase"]},
			},
			"Material Request Item": {
				"doctype": "Supplier Quotation Item",
				"field_map": {
					"name": "material_request_item",
					"parent": "material_request",
					"sales_order": "sales_order",
				},
				"condition": lambda doc: flt(doc.ordered_qty or doc.received_qty) < flt(doc.stock_qty),
			},
		},
		target_doc,
		postprocess,
	)

	doclist.set_onload("load_after_mapping", False)
	return doclist


@frappe.whitelist()
def make_stock_entry(source_name: str, target_doc: str | dict | None = None):
	validate_request_not_stopped(source_name)

	def update_item(obj, target, source_parent):
		qty = (
			flt(flt(obj.stock_qty) - flt(obj.ordered_qty)) / target.conversion_factor
			if flt(obj.stock_qty) > flt(obj.ordered_qty)
			else 0
		)
		target.qty = qty
		target.transfer_qty = qty * obj.conversion_factor
		target.conversion_factor = obj.conversion_factor

		if (
			source_parent.material_request_type == "Material Transfer"
			or source_parent.material_request_type == "Customer Provided"
		):
			target.t_warehouse = obj.warehouse
		else:
			target.s_warehouse = obj.warehouse

		if source_parent.material_request_type == "Customer Provided":
			target.allow_zero_valuation_rate = 1

		if source_parent.material_request_type == "Material Transfer":
			target.s_warehouse = obj.from_warehouse

	def set_missing_values(source, target):
		target.purpose = source.material_request_type
		target.from_warehouse = source.set_from_warehouse
		target.to_warehouse = source.set_warehouse
		if source.material_request_type == "Material Issue":
			target.from_warehouse = source.set_warehouse
			target.to_warehouse = None

		if source.job_card:
			target.purpose = "Material Transfer for Manufacture"

		if source.work_order:
			target.purpose = "Material Transfer for Manufacture"

		if source.material_request_type == "Customer Provided":
			target.purpose = "Material Receipt"

		target.set_transfer_qty()
		target.set_actual_qty()
		target.calculate_rate_and_amount(raise_error_if_no_rate=False)
		target.stock_entry_type = target.purpose
		target.set_job_card_data()

		if source.job_card:
			job_card_details = frappe.get_all(
				"Job Card", filters={"name": source.job_card}, fields=["bom_no", "for_quantity"]
			)

			if job_card_details and job_card_details[0]:
				target.bom_no = job_card_details[0].bom_no
				target.fg_completed_qty = job_card_details[0].for_quantity
				target.from_bom = 1

		if source.work_order:
			work_order_details = frappe.db.get_value(
				"Work Order", source.work_order, ["bom_no", "use_multi_level_bom"], as_dict=True
			)

			if work_order_details:
				target.bom_no = work_order_details.bom_no
				target.use_multi_level_bom = work_order_details.use_multi_level_bom
				target.from_bom = 1
				if not source.job_card:
					# not fg-qty-driven, mirrors the Pick List -> Stock Entry transfer for this Work Order
					target.fg_completed_qty = 0

	doclist = get_mapped_doc(
		"Material Request",
		source_name,
		{
			"Material Request": {
				"doctype": "Stock Entry",
				"validation": {
					"docstatus": ["=", 1],
					"material_request_type": [
						"in",
						["Material Transfer", "Material Issue", "Customer Provided"],
					],
				},
			},
			"Material Request Item": {
				"doctype": "Stock Entry Detail",
				"field_map": {
					"name": "material_request_item",
					"parent": "material_request",
					"uom": "stock_uom",
					"job_card_item": "job_card_item",
				},
				"field_no_map": ["expense_account"],
				"postprocess": update_item,
				"condition": lambda doc: (
					flt(doc.ordered_qty, doc.precision("ordered_qty"))
					< flt(doc.stock_qty, doc.precision("ordered_qty"))
				),
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


@frappe.whitelist(methods=["POST"])
def raise_work_orders(material_request: str, company: str):
	mr = frappe.get_doc("Material Request", material_request)
	mr.check_permission("read")
	if mr.docstatus != 1:
		frappe.throw(_("Material Request must be submitted to create Work Orders"))
	mr.validate_value("material_request_type", "=", "Manufacture")
	if mr.status == "Stopped":
		frappe.throw(_("Cannot create Work Orders from a stopped Material Request"))

	errors = []
	work_orders = []
	default_wip_warehouse = frappe.get_cached_value("Company", company, "default_wip_warehouse")
	draft_qty = get_draft_work_order_qty(mr.name)

	for d in mr.items:
		pending_qty = flt(d.stock_qty - d.ordered_qty - flt(draft_qty.get(d.name)), d.precision("stock_qty"))
		if pending_qty > 0:
			if frappe.db.exists("BOM", {"item": d.item_code, "is_default": 1, "is_active": 1}) or (
				(variant_of := frappe.get_value("Item", d.item_code, "variant_of"))
				and frappe.db.exists("BOM", {"item": variant_of, "is_default": 1, "is_active": 1})
			):
				wo_order = frappe.new_doc("Work Order")
				wo_order.update(
					{
						"production_item": d.item_code,
						"qty": pending_qty,
						"fg_warehouse": d.warehouse,
						"wip_warehouse": default_wip_warehouse,
						"description": d.description,
						"stock_uom": d.stock_uom,
						"expected_delivery_date": d.schedule_date,
						"sales_order": d.sales_order,
						"sales_order_item": d.get("sales_order_item"),
						"bom_no": get_item_details(d.item_code).bom_no,
						"material_request": mr.name,
						"material_request_item": d.name,
						"planned_start_date": mr.transaction_date,
						"company": mr.company,
						"project": d.project,
					}
				)

				wo_order.get_items_and_operations_from_bom()
				wo_order.flags.ignore_validate = True
				wo_order.flags.ignore_mandatory = True
				wo_order.save()

				work_orders.append(wo_order.name)
			else:
				errors.append(
					_("Row {0}: Bill of Materials not found for the Item {1}").format(
						d.idx, get_link_to_form("Item", d.item_code)
					)
				)

	if work_orders:
		work_orders_list = [get_link_to_form("Work Order", d) for d in work_orders]

		if len(work_orders) > 1:
			msgprint(
				_("The following {0} were created: {1}").format(
					frappe.bold(_("Work Orders")), "<br>" + ", ".join(work_orders_list)
				)
			)
		else:
			msgprint(
				_("The {0} {1} created successfully").format(
					frappe.bold(_("Work Order")), work_orders_list[0]
				)
			)

	if errors:
		frappe.throw(
			_("Work Order cannot be created for following reason: <br> {0}").format(new_line_sep(errors))
		)

	return work_orders


@frappe.whitelist()
def create_pick_list(source_name: str, target_doc: str | dict | Document | None = None):
	validate_request_not_stopped(source_name)
	open_pick_qty = get_open_pick_qty(source_name)

	def update_item(obj, target, source_parent):
		qty = flt(get_pending_pick_qty(obj, open_pick_qty) / target.conversion_factor, obj.precision("qty"))
		target.qty = qty
		target.stock_qty = qty * obj.conversion_factor
		target.conversion_factor = obj.conversion_factor

	doc = get_mapped_doc(
		"Material Request",
		source_name,
		{
			"Material Request": {
				"doctype": "Pick List",
				"field_map": {"material_request_type": "purpose"},
				"validation": {"docstatus": ["=", 1], "material_request_type": ["=", "Material Transfer"]},
			},
			"Material Request Item": {
				"doctype": "Pick List Item",
				"field_map": {
					"name": "material_request_item",
					"stock_qty": "stock_qty",
					"from_warehouse": "warehouse",
				},
				"postprocess": update_item,
				"condition": lambda doc: (
					flt(get_pending_pick_qty(doc, open_pick_qty), doc.precision("stock_qty")) > 0
				),
			},
		},
		target_doc,
	)

	if not doc.pick_manually:
		doc.set_item_locations()

	return doc


@frappe.whitelist()
def make_in_transit_stock_entry(source_name, in_transit_warehouse):
	ste_doc = make_stock_entry(source_name)
	ste_doc.add_to_transit = 1
	ste_doc.to_warehouse = in_transit_warehouse

	for row in ste_doc.items:
		row.t_warehouse = in_transit_warehouse

	return ste_doc
