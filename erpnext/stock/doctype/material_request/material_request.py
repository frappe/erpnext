# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

# ERPNext - web based ERP (http://erpnext.com)
# For license information, please see license.txt


from typing import Any

import frappe
import frappe.defaults
from frappe import _, msgprint
from frappe.model.document import Document
from frappe.query_builder import Case
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import cint, flt, get_datetime, get_link_to_form, getdate, new_line_sep, nowdate

from erpnext.buying.utils import check_on_hold_or_closed_status, validate_for_items
from erpnext.controllers.buying_controller import BuyingController
from erpnext.manufacturing.doctype.work_order.work_order import get_item_details
from erpnext.stock.doctype.price_list.price_list import is_price_list_enabled
from erpnext.stock.get_item_details import get_price_list_rate_for
from erpnext.stock.stock_balance import get_indented_qty, update_bin_qty

from .mapper import (
	get_items_based_on_default_supplier,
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

		if not so_items:
			return

		item_codes = list({item for items in so_items.values() for item in items})
		indented_qty = get_qty_by_so_and_item(
			"Material Request Item",
			"sales_order",
			"qty",
			{
				"item_code": ["in", item_codes],
				"sales_order": ["in", list(so_items)],
				"docstatus": 1,
				"parent": ["!=", self.name],
			},
		)
		so_qty = get_qty_by_so_and_item(
			"Sales Order Item",
			"parent",
			"stock_qty",
			{"parent": ["in", list(so_items)], "item_code": ["in", item_codes], "docstatus": 1},
		)

		for so_no in so_items.keys():
			for item in so_items[so_no].keys():
				already_indented = flt(indented_qty.get((so_no, item)))
				actual_so_qty = flt(so_qty.get((so_no, item)))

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

	def allows_group_warehouse(self, row, fieldname: str) -> bool:
		"""A row can be taken on a group warehouse; the receipt still needs a leaf."""
		return fieldname == "warehouse" and row.doctype == "Material Request Item"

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
		self.update_requested_qty_in_work_order()
		self.update_requested_qty_in_job_card()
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

		from erpnext.manufacturing.doctype.work_order.services.required_items import RequiredItemsService

		work_order = frappe.get_doc("Work Order", self.work_order, for_update=True)
		incoming = {}
		for row in self.items:
			incoming[row.item_code] = incoming.get(row.item_code, 0.0) + flt(row.stock_qty)

		RequiredItemsService(work_order).validate_incoming_material_demand(incoming)

	def before_cancel(self):
		# if MRQ is already closed, no point saving the document
		check_on_hold_or_closed_status(self.doctype, self.name)

		self.set_status(update=True, status="Cancelled")

	def check_modified_date(self):
		mod_db = frappe.db.get_value("Material Request", self.name, "modified")

		if mod_db and get_datetime(mod_db) != get_datetime(self.modified):
			frappe.throw(_("{0} {1} has been modified. Please refresh.").format(_(self.doctype), self.name))

	def update_status(self, status):
		self.check_modified_date()
		self.status_can_change(status)
		self.set_status(update=True, status=status)
		self.update_requested_qty()
		self.update_requested_qty_in_work_order()
		self.update_requested_qty_in_job_card()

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
		self.update_requested_qty_in_work_order()
		self.update_requested_qty_in_job_card()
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
									"The total Issue / Transfer quantity {0} in Material Request {1} cannot be greater than allowed requested quantity {2} for Item {3}"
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

	def update_requested_qty_in_work_order(self):
		"""Refresh both counters: stop and cancel also flip pick list coverage."""
		if not self.work_order or self.material_request_type != "Material Transfer":
			return

		from erpnext.manufacturing.doctype.work_order.services.required_items import RequiredItemsService

		service = RequiredItemsService(frappe.get_doc("Work Order", self.work_order))
		service.update_requested_qty_for_required_items()
		service.update_picked_qty_for_required_items()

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


def get_qty_by_so_and_item(doctype: str, so_field: str, qty_field: str, filters: dict) -> dict:
	"""Sum of `qty_field` per (Sales Order, item) of the `doctype` rows matching `filters`."""
	rows = frappe.get_all(
		doctype,
		filters=filters,
		fields=[so_field, "item_code", {"SUM": qty_field, "as": "qty"}],
		group_by=f"{so_field}, item_code",
	)
	return {(row[so_field], row.item_code): row.qty for row in rows}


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


def is_valid_buying_price_list(price_list: str | None) -> bool:
	return is_price_list_enabled(price_list) and bool(frappe.get_value("Price List", price_list, "buying"))


def get_list_context(context=None):
	from erpnext.controllers.website_list_for_contact import get_list_context

	list_context = get_list_context(context)
	list_context.update(
		{
			"show_sidebar": True,
			"show_search": True,
			"no_breadcrumbs": True,
			"title": _("Material Request"),
		}
	)

	return list_context


@frappe.whitelist()
def update_status(name: str, status: str):
	material_request = frappe.get_doc("Material Request", name)
	material_request.check_permission("write")
	material_request.update_status(status)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_material_requests_based_on_supplier(
	doctype: Any, txt: str, searchfield: Any, start: int, page_len: int, filters: dict
):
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

	return frappe.get_list(
		"Material Request",
		filters=mr_filters,
		fields=["name", "transaction_date", "company"],
		group_by="name",
		order_by="name",
		limit_start=cint(start),
		limit_page_length=cint(page_len),
	)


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
			_("Work Order cannot be created for the following reason: <br> {0}").format(new_line_sep(errors))
		)

	return work_orders


def get_draft_work_order_qty(material_request):
	work_order = frappe.qb.DocType("Work Order")
	return frappe._dict(
		frappe.qb.from_(work_order)
		.select(work_order.material_request_item, Sum(work_order.qty))
		.where((work_order.material_request == material_request) & (work_order.docstatus == 0))
		.groupby(work_order.material_request_item)
		.run()
	)
