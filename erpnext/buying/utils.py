# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import cint, flt, getdate

from erpnext.stock.doctype.item.item import get_last_purchase_details, validate_end_of_life


def update_last_purchase_rate(doc, is_submit) -> None:
	"""updates last_purchase_rate in item table for each item"""

	if doc.get("is_internal_supplier") or frappe.db.get_single_value(
		"Buying Settings", "disable_last_purchase_rate"
	):
		return

	this_purchase_date = getdate(doc.get("posting_date") or doc.get("transaction_date"))

	for d in doc.get("items"):
		if d.get("is_free_item"):
			continue

		# get last purchase details
		last_purchase_details = get_last_purchase_details(d.item_code, doc.name)

		# compare last purchase date and this transaction's date
		last_purchase_rate = None
		if last_purchase_details and (
			doc.get("docstatus") == 2 or last_purchase_details.purchase_date > this_purchase_date
		):
			last_purchase_rate = last_purchase_details["base_net_rate"]
		elif is_submit == 1:
			# even if this transaction is the latest one, it should be submitted
			# for it to be considered for latest purchase rate
			if flt(d.conversion_factor):
				last_purchase_rate = flt(d.base_net_rate) / flt(d.conversion_factor)
			# Check if item code is present
			# Conversion factor should not be mandatory for non itemized items
			elif d.item_code:
				frappe.throw(_("UOM Conversion factor is required in row {0}").format(d.idx))

		# update last purchsae rate
		frappe.db.set_value(
			"Item", d.item_code, "last_purchase_rate", flt(last_purchase_rate), update_modified=False
		)


def validate_for_items(doc) -> None:
	rows = doc.get("items")
	items = get_item_basic_data({d.item_code for d in rows})
	projected_qty = get_projected_qty(rows)
	for d in rows:
		set_stock_levels(row=d, projected_qty=projected_qty.get((d.item_code, d.warehouse)))
		item = validate_item_and_get_basic_data(row=d, items=items)
		validate_stock_item_warehouse(row=d, item=item)
		validate_end_of_life(d.item_code, item.end_of_life, item.disabled)

	validate_duplicate_items(doc)


def validate_duplicate_items(doc) -> None:
	rows = [
		(
			row.item_code,
			row.get("purchase_receipt"),
			row.get("purchase_order"),
			row.get("material_request"),
			row.get("supplier_quotation"),
		)
		for row in doc.get("items")
		if row.item_code
	]
	if len(rows) != len(set(rows)) and not cint(
		frappe.db.get_single_value("Buying Settings", "allow_multiple_items")
	):
		frappe.throw(_("Same item cannot be entered multiple times."))


def get_projected_qty(rows) -> dict:
	bins = frappe.get_all(
		"Inventory Level",
		filters={
			"item_code": ["in", {d.item_code for d in rows}],
			"warehouse": ["in", {d.warehouse for d in rows if d.warehouse}],
		},
		fields=["item_code", "warehouse", "projected_qty"],
	)
	return {(b.item_code, b.warehouse): b.projected_qty for b in bins}


def set_stock_levels(row, projected_qty) -> None:
	qty_data = {
		"projected_qty": flt(projected_qty),
		"ordered_qty": 0,
		"received_qty": 0,
	}
	if row.doctype in ("Purchase Receipt Item", "Purchase Invoice Item"):
		qty_data.pop("received_qty")

	for field in qty_data:
		if row.meta.get_field(field):
			row.set(field, qty_data[field])


def get_item_basic_data(item_codes) -> dict:
	items = frappe.get_all(
		"Item",
		filters={"name": ["in", item_codes]},
		fields=["name", "is_stock_item", "is_sub_contracted_item", "end_of_life", "disabled"],
	)
	return {item.name: item for item in items}


def validate_item_and_get_basic_data(row, items) -> dict:
	if row.item_code not in items:
		frappe.throw(_("Row #{0}: Item {1} does not exist").format(row.idx, frappe.bold(row.item_code)))

	return items[row.item_code]


def validate_stock_item_warehouse(row, item) -> None:
	if item.is_stock_item == 1 and row.qty and not row.warehouse and not row.get("delivered_by_supplier"):
		frappe.throw(
			_("Row #{1}: Warehouse is mandatory for stock Item {0}").format(
				frappe.bold(row.item_code), row.idx
			)
		)


def check_on_hold_or_closed_status(doctype, docname) -> None:
	status = frappe.db.get_value(doctype, docname, "status")

	if status in ("Closed", "On Hold"):
		frappe.throw(
			_("{0} {1} status is {2}.").format(
				frappe.bold(_(doctype)),
				frappe.bold(docname),
				frappe.bold(_(status)),
			),
			frappe.InvalidStatusError,
		)


@frappe.whitelist()
def get_linked_material_requests(items: str | list):
	"""
	Retrieve Material Requests linked to a list of items.
	"""

	try:
		items = frappe.parse_json(items)
	except (TypeError, ValueError):
		frappe.throw(_("Items must be a list of Item codes"))

	if isinstance(items, str):
		items = [items]

	if not isinstance(items, list | tuple) or any(not isinstance(item, str) for item in items):
		frappe.throw(_("Items must be a list of Item codes"))

	permitted_material_requests = frappe.get_list(
		"Material Request",
		filters=[
			["material_request_type", "=", "Purchase"],
			["docstatus", "=", 1],
			["status", "!=", "Stopped"],
			["per_ordered", "<", 99.99],
			["Material Request Item", "item_code", "in", items],
		],
		pluck="name",
		distinct=True,
	)

	if not permitted_material_requests:
		return []

	mr_list = []

	mr = frappe.qb.DocType("Material Request")
	mr_item = frappe.qb.DocType("Material Request Item")

	for item in items:
		query = (
			frappe.qb.from_(mr)
			.join(mr_item)
			.on(mr.name == mr_item.parent)
			.select(
				mr.name.as_("mr_name"),
				(mr_item.qty - mr_item.ordered_qty).as_("qty"),
				mr_item.item_code,
				mr_item.name.as_("mr_item"),
			)
			.where(mr.name.isin(permitted_material_requests))
			.where(mr_item.item_code == item)
			.where(mr.material_request_type == "Purchase")
			.where(mr.per_ordered < 99.99)
			.where(mr.docstatus == 1)
			.where(mr.status != "Stopped")
			.distinct()
			.orderby(mr_item.item_code)
		)

		result = query.run(as_dict=True)
		if result:
			mr_list.extend(result)

	return mr_list


def get_qty_to_order(rows, link_field: str) -> dict:
	"""Qty of each row left to order, in its UOM, from the unrounded stock qty of submitted Purchase Orders."""
	po_item = frappe.qb.DocType("Purchase Order Item")
	ordered_stock_qty = dict(
		frappe.qb.from_(po_item)
		.select(po_item[link_field], Sum(po_item.qty * po_item.conversion_factor))
		.where((po_item.docstatus == 1) & po_item[link_field].isin([row.name for row in rows]))
		.groupby(po_item[link_field])
		.run()
	)
	return {
		row.name: flt(
			row.qty - flt(ordered_stock_qty.get(row.name)) / row.conversion_factor, row.precision("qty")
		)
		for row in rows
	}
