# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""Sales Order / Material Request sourcing into Production Plan items (extracted from production_plan.py)."""

import frappe
from frappe import _
from frappe.query_builder.functions import Coalesce, IfNull, Sum
from frappe.utils import flt, now_datetime
from pypika.terms import ExistsCriterion

from erpnext.manufacturing.doctype.production_plan.services.planning_queries import (
	get_item_or_template_bom_query,
	get_reserved_packed_item_qty,
	get_reserved_qty_from_stock,
	get_reserved_work_order_output_qty,
	get_sales_orders,
)
from erpnext.manufacturing.doctype.work_order.services.status import qty_against_sales_order
from erpnext.manufacturing.doctype.work_order.work_order import get_item_details


class SalesOrderSourcingService:
	def __init__(self, doc):
		self.doc = doc

	def get_open_sales_orders(self):
		"""Pull sales orders  which are pending to deliver based on criteria selected"""
		open_so = get_sales_orders(self.doc)
		self.add_so_in_table(open_so)
		if not open_so:
			frappe.msgprint(_("Sales orders are not available for production"))

	def add_so_in_table(self, open_so):
		"""Add sales orders in the table"""
		self.doc.set("sales_orders", [])

		for data in open_so:
			self.doc.append(
				"sales_orders",
				{
					"sales_order": data.name,
					"sales_order_date": data.transaction_date,
					"customer": data.customer,
					"grand_total": data.base_grand_total,
				},
			)

	def get_pending_material_requests(self):
		"""Pull Material Requests that are pending based on criteria selected"""
		mr = frappe.qb.DocType("Material Request")
		mr_item = frappe.qb.DocType("Material Request Item")
		query = self._pending_mr_base_query(mr, mr_item)
		query = self._apply_pending_mr_filters(query, mr, mr_item)
		self.add_mr_in_table(query.run(as_dict=True))

	def _pending_mr_base_query(self, mr, mr_item):
		bom = frappe.qb.DocType("BOM")
		bom_exists = ExistsCriterion(
			frappe.qb.from_(bom)
			.select(bom.name)
			.where((bom.item == mr_item.item_code) & (bom.is_active == 1))
		)
		return (
			frappe.qb.from_(mr)
			.from_(mr_item)
			.select(mr.name, mr.transaction_date)
			.distinct()
			.where(
				(mr_item.parent == mr.name)
				& (mr.material_request_type == "Manufacture")
				& (mr.docstatus == 1)
				& (mr.status != "Stopped")
				& (mr.company == self.doc.company)
				& (mr_item.stock_qty > IfNull(mr_item.ordered_qty, 0))
				& (mr_item.stock_qty > IfNull(_mr_item_planned_qty_query(mr_item), 0))
				& bom_exists
			)
		)

	def _apply_pending_mr_filters(self, query, mr, mr_item):
		if self.doc.from_date:
			query = query.where(mr.transaction_date >= self.doc.from_date)
		if self.doc.to_date:
			query = query.where(mr.transaction_date <= self.doc.to_date)
		if self.doc.warehouse:
			query = query.where(mr_item.warehouse == self.doc.warehouse)
		if self.doc.item_code:
			query = query.where(mr_item.item_code == self.doc.item_code)
		return query

	def add_mr_in_table(self, pending_mr):
		"""Add Material Requests in the table"""
		self.doc.set("material_requests", [])

		for data in pending_mr:
			self.doc.append(
				"material_requests",
				{"material_request": data.name, "material_request_date": data.transaction_date},
			)

	def combine_so_items(self):
		if not (self.doc.combine_items and self.doc.po_items and len(self.doc.po_items) > 0):
			self.get_items()
			return

		items = [self._combined_so_item(row) for row in self.doc.po_items]
		self.doc.set("po_items", [])
		self.add_items(items)

	@staticmethod
	def _combined_so_item(row):
		return frappe._dict(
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

	def get_items(self):
		self.doc.set("po_items", [])
		if self.doc.get_items_from == "Sales Order":
			self.get_so_items()
		elif self.doc.get_items_from == "Material Request":
			self.get_mr_items()

	def get_so_mr_list(self, field, table):
		"""Returns a list of Sales Orders or Material Requests from the respective tables"""
		so_mr_list = [d.get(field) for d in self.doc.get(table) if d.get(field)]
		return so_mr_list

	def get_bom_item_condition(self):
		"""Check if Item or if its Template has a BOM."""
		bom_item_condition = None
		has_bom = frappe.db.exists({"doctype": "BOM", "item": self.doc.item_code, "docstatus": 1})

		if not has_bom:
			bom = frappe.qb.DocType("BOM")
			template_item = frappe.db.get_value("Item", self.doc.item_code, ["variant_of"])
			bom_item_condition = bom.item == template_item or None

		return bom_item_condition

	def get_so_items(self):
		# Check for empty table or empty rows
		if not self.doc.get("sales_orders") or not self.get_so_mr_list("sales_order", "sales_orders"):
			frappe.throw(_("Please fill the Sales Orders table"), title=_("Sales Orders Required"))

		so_list = self.get_so_mr_list("sales_order", "sales_orders")
		items = self._so_items(so_list)
		packed_items = self._so_packed_items(so_list)

		self.add_items(items + packed_items)
		self.doc.calculate_total_planned_qty()

	def _so_items(self, so_list):
		bom = frappe.qb.DocType("BOM")
		so_item = frappe.qb.DocType("Sales Order Item")
		items_subquery = get_item_or_template_bom_query(bom, so_item)
		items_query = (
			frappe.qb.from_(so_item)
			.select(*_so_item_columns(so_item))
			.distinct()
			.where(_so_items_filter(so_item, so_list))
		)
		if self.doc.item_code and frappe.db.exists("Item", self.doc.item_code):
			items_query = items_query.where(so_item.item_code == self.doc.item_code)
			items_subquery = items_subquery.where(
				self.get_bom_item_condition() or bom.item == so_item.item_code
			)

		items = items_query.where(ExistsCriterion(items_subquery)).run(as_dict=True)
		_set_so_item_pending_qty(items)
		return items

	def _so_packed_items(self, so_list):
		bom = frappe.qb.DocType("BOM")
		so_item = frappe.qb.DocType("Sales Order Item")
		pi = frappe.qb.DocType("Packed Item")
		query = (
			frappe.qb.from_(so_item)
			.from_(pi)
			.select(*_so_packed_columns(so_item, pi))
			.distinct()
			.where(_so_packed_filter(bom, so_item, pi, so_list))
		)
		if self.doc.item_code:
			query = query.where(so_item.item_code == self.doc.item_code)

		items = query.run(as_dict=True)
		_set_packed_item_pending_qty(items)
		return items

	def get_mr_items(self):
		# Check for empty table or empty rows
		if not self.doc.get("material_requests") or not self.get_so_mr_list(
			"material_request", "material_requests"
		):
			frappe.throw(_("Please fill the Material Requests table"), title=_("Material Requests Required"))

		mr_list = self.get_so_mr_list("material_request", "material_requests")
		items = self._mr_items(mr_list)
		self.add_items(items)
		self.doc.calculate_total_planned_qty()

	def _mr_items(self, mr_list):
		bom = frappe.qb.DocType("BOM")
		mr_item = frappe.qb.DocType("Material Request Item")
		query = (
			frappe.qb.from_(mr_item)
			.select(*_mr_item_columns(mr_item))
			.distinct()
			.where(_mr_items_filter(bom, mr_item, mr_list))
		)
		if self.doc.item_code:
			query = query.where(mr_item.item_code == self.doc.item_code)

		items = query.run(as_dict=True)
		for item in items:
			item.pending_qty = max(min(flt(item.pending_qty), flt(item.stock_qty) - flt(item.planned_qty)), 0)

		return items

	def add_items(self, items):
		refs = {}
		for data in items:
			if not data.pending_qty:
				continue

			item_details = get_item_details(data.item_code, throw=False)
			bom_no = data.bom_no or item_details and item_details.get("bom_no") or ""
			if not bom_no:
				continue

			# bundle components keep their own Sales Order line, which tracks them per component
			if self.doc.combine_items and not data.parent_item and self._add_combine_ref(refs, data, bom_no):
				continue
			self._append_po_item(data, item_details, bom_no)

		if refs:
			self._apply_combined_refs(refs)

	@staticmethod
	def _add_combine_ref(refs, data, bom_no):
		detail = {"sales_order": data.parent, "sales_order_item": data.name, "qty": data.pending_qty}
		if bom_no in refs:
			refs[bom_no]["so_details"].append(detail)
			refs[bom_no]["qty"] += data.pending_qty
			return True

		refs[bom_no] = {"qty": data.pending_qty, "po_item_ref": data.name, "so_details": [detail]}
		return False

	def _append_po_item(self, data, item_details, bom_no):
		pi = self.doc.append("po_items", self._po_item_values(data, item_details, bom_no))
		pi._set_defaults()

		if self.doc.get_items_from == "Sales Order":
			pi.sales_order = data.parent
			pi.sales_order_item = data.name
			pi.description = data.description
		elif self.doc.get_items_from == "Material Request":
			pi.material_request = data.parent
			pi.material_request_item = data.name
			pi.description = data.description

	@staticmethod
	def _po_item_values(data, item_details, bom_no):
		return {
			"warehouse": data.warehouse,
			"item_code": data.item_code,
			"description": data.description or item_details.description,
			"stock_uom": item_details and item_details.stock_uom or "",
			"bom_no": bom_no,
			"planned_qty": data.pending_qty,
			"pending_qty": data.pending_qty,
			"planned_start_date": now_datetime(),
			"product_bundle_item": data.parent_item,
		}

	def _apply_combined_refs(self, refs):
		"""Clear the Sales Order and add references only on rows that combine several order lines."""
		combined = {
			bom_no: ref
			for bom_no, ref in refs.items()
			if len({detail["sales_order_item"] for detail in ref["so_details"]}) > 1
		}
		for po_item in self.doc.po_items:
			if po_item.product_bundle_item:
				continue
			ref = refs[po_item.bom_no]
			po_item.planned_qty = ref["qty"]
			po_item.pending_qty = ref["qty"]
			if po_item.bom_no in combined:
				po_item.sales_order = ""
		self.add_pp_ref(combined)

	def add_pp_ref(self, refs):
		for bom_no in refs:
			for so_detail in refs[bom_no]["so_details"]:
				self.doc.append(
					"prod_plan_references",
					{
						"item_reference": refs[bom_no]["po_item_ref"],
						"sales_order": so_detail["sales_order"],
						"sales_order_item": so_detail["sales_order_item"],
						"qty": so_detail["qty"],
					},
				)


def _so_item_columns(so_item):
	return [
		so_item.parent,
		so_item.item_code,
		so_item.warehouse,
		(so_item.stock_qty - get_reserved_qty_from_stock(so_item)).as_("qty"),
		get_reserved_work_order_output_qty(so_item).as_("reserved_work_order_output_qty"),
		so_item.work_order_qty,
		so_item.production_plan_qty,
		so_item.delivered_qty,
		so_item.conversion_factor,
		so_item.description,
		so_item.name,
		so_item.bom_no,
	]


def _so_items_filter(so_item, so_list):
	return (
		(so_item.parent.isin(so_list))
		& (so_item.docstatus == 1)
		& (so_item.closed == 0)
		& ((so_item.stock_qty - get_reserved_qty_from_stock(so_item)) > so_item.work_order_qty)
		& ((so_item.stock_qty - get_reserved_qty_from_stock(so_item)) > so_item.production_plan_qty)
	)


def _set_so_item_pending_qty(items):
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


def _set_packed_item_pending_qty(items):
	"""Share out what is left to plan of each component of a Sales Order line across its packed rows."""
	so_items = [item.name for item in items]
	planned_qty = get_planned_bundle_component_qty(so_items)
	reserved_qty = get_reserved_bundle_component_qty(so_items)
	work_order_qty = get_bundle_component_work_order_qty(so_items)
	totals = {}
	for item in items:
		key = (item.name, item.item_code)
		qty, delivered_or_reserved = totals.get(key, (0, 0))
		totals[key] = (qty + flt(item.qty), delivered_or_reserved + flt(item.delivered_or_reserved_qty))
	remaining = {
		key: min(
			qty - planned_qty.get(key, 0) - reserved_qty.get(key, 0),
			# Work Order output may be delivered or reserved already
			qty - max(work_order_qty.get(key, 0), delivered_or_reserved),
		)
		for key, (qty, delivered_or_reserved) in totals.items()
	}

	precision = frappe.get_precision("Production Plan Item", "planned_qty")
	for item in items:
		key = (item.name, item.item_code)
		pending_qty = flt(item.qty) - flt(item.delivered_or_reserved_qty)
		item.pending_qty = flt(max(min(pending_qty, remaining[key]), 0), precision)
		remaining[key] -= item.pending_qty


def _so_packed_columns(so_item, pi):
	delivered_qty = so_item.delivered_qty * pi.qty / so_item.qty
	return [
		pi.parent,
		pi.name.as_("packed_item"),
		pi.item_code,
		pi.warehouse.as_("warehouse"),
		(delivered_qty + get_reserved_packed_item_qty(pi)).as_("delivered_or_reserved_qty"),
		pi.qty,
		pi.parent_item,
		pi.description,
		so_item.name,
	]


def _so_packed_filter(bom, so_item, pi, so_list):
	bom_exists = ExistsCriterion(
		frappe.qb.from_(bom).select(bom.name).where((bom.item == pi.item_code) & (bom.is_active == 1))
	)
	return (
		(so_item.parent == pi.parent)
		& (so_item.docstatus == 1)
		& (pi.parent_detail_docname == so_item.name)
		& (so_item.closed == 0)
		& (so_item.parent.isin(so_list))
		& (so_item.qty > so_item.delivered_qty)
		& bom_exists
	)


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
	bundle_qty = get_covered_bundle_qty(
		sales_orders,
		get_planned_bundle_component_qty,
		frappe.get_precision("Sales Order Item", "production_plan_qty"),
	)
	return [
		frappe._dict(sales_order=key[0], sales_order_item=key[1], qty=qty) for key, qty in bundle_qty.items()
	]


def get_covered_bundle_qty(sales_orders, get_component_qty, precision):
	"""Bundles per Sales Order line that `get_component_qty` of each of its manufactured components covers."""
	components = _get_manufactured_bundle_components(sales_orders)
	component_qty = get_component_qty(list({row.sales_order_item for row in components}))

	bundle_qty = {}
	for row in components:
		key = (row.sales_order, row.sales_order_item)
		covered = component_qty.get((row.sales_order_item, row.item_code), 0)
		qty = flt(covered * flt(row.stock_qty) / flt(row.qty), precision)
		bundle_qty[key] = min(bundle_qty.get(key, qty), qty)

	return bundle_qty


def get_bundle_component_work_order_qty(so_items):
	"""Qty submitted Work Orders count against each Sales Order line, by production item.

	A Work Order made from the Sales Order for a bundle component links to its Packed Item."""
	if not so_items:
		return {}

	wo = frappe.qb.DocType("Work Order")
	plan_item = frappe.qb.DocType("Production Plan Item")
	pi = frappe.qb.DocType("Packed Item")
	so_item = Coalesce(pi.parent_detail_docname, wo.sales_order_item)
	rows = (
		frappe.qb.from_(wo)
		.left_join(plan_item)
		.on(plan_item.name == wo.production_plan_item)
		.left_join(pi)
		.on((pi.name == wo.sales_order_item) & (pi.parent == wo.sales_order))
		.select(so_item, wo.production_item, Sum(qty_against_sales_order(wo, plan_item)))
		.where(
			so_item.isin(so_items)
			& (IfNull(wo.sales_order, "") != "")
			& (IfNull(wo.production_plan_sub_assembly_item, "") == "")
			& (wo.docstatus == 1)
		)
		.groupby(so_item, wo.production_item)
	).run()
	return {(so_item, item_code): flt(qty) for so_item, item_code, qty in rows}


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


def _mr_item_columns(mr_item):
	return [
		mr_item.parent,
		mr_item.name,
		mr_item.item_code,
		mr_item.warehouse,
		mr_item.description,
		mr_item.bom_no,
		# ordered_qty of a Manufacture request is the Work Order qty in stock UOM
		(mr_item.stock_qty - mr_item.ordered_qty).as_("pending_qty"),
		mr_item.stock_qty,
		IfNull(_mr_item_planned_qty_query(mr_item), 0).as_("planned_qty"),
	]


def _mr_item_planned_qty_query(mr_item):
	plan_item = frappe.qb.DocType("Production Plan Item")
	return (
		frappe.qb.from_(plan_item)
		.select(Sum(plan_item.planned_qty))
		.where((plan_item.material_request_item == mr_item.name) & (plan_item.docstatus == 1))
	)


def _mr_items_filter(bom, mr_item, mr_list):
	bom_exists = ExistsCriterion(
		frappe.qb.from_(bom).select(bom.name).where((bom.item == mr_item.item_code) & (bom.is_active == 1))
	)
	return (
		(mr_item.parent.isin(mr_list))
		& (mr_item.docstatus == 1)
		& (mr_item.stock_qty > mr_item.ordered_qty)
		& bom_exists
	)
