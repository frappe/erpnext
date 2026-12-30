# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt

from erpnext.stock.services.inventory_location_balance import get_location_qty_query


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_data(filters):
	locations = get_locations(filters)
	if not locations:
		return []

	precision = frappe.get_precision("Inventory Bundle Entry", "qty")
	data = []
	qty_in_locations = defaultdict(float)
	for row in get_location_balances(filters, locations):
		row.qty = flt(row.qty, precision)
		if not row.qty:
			continue

		qty_in_locations[(row.item_code, row.warehouse)] += row.qty
		if row.inventory_location in locations:
			data.append(row.update(locations[row.inventory_location]))

	if not filters.inventory_location:
		data += get_stock_not_in_locations(filters, locations, qty_in_locations, precision)

	set_item_details(data)
	return sorted(
		data, key=lambda row: (row.warehouse, row.inventory_location or "", row.item_code, row.batch_no or "")
	)


def get_locations(filters):
	conditions = {"company": filters.company}
	if filters.warehouse:
		conditions["warehouse"] = filters.warehouse
	if filters.inventory_location:
		conditions["name"] = filters.inventory_location

	# get_list applies the user permissions
	return {
		row.pop("name"): row
		for row in frappe.get_list(
			"Inventory Location",
			filters=conditions,
			fields=["name", "warehouse", "rack", "shelf", "position"],
			limit=0,
		)
	}


def get_location_balances(filters, locations):
	"""Includes the locations that the user cannot see, their stock is in a bin too."""
	names = list(locations)
	if not filters.inventory_location:
		warehouses = list({location.warehouse for location in locations.values()})
		names = frappe.get_all("Inventory Location", filters={"warehouse": ("in", warehouses)}, pluck="name")

	entry = frappe.qb.DocType("Inventory Bundle Entry")
	fields = ["inventory_location", "item_code", "warehouse"]
	if frappe.db.exists("Item", {"has_batch_no": 1}):
		fields.insert(2, "batch_no")

	query = get_location_qty_query(*fields).where(entry.inventory_location.isin(names))
	if filters.item_code:
		query = query.where(entry.item_code == filters.item_code)

	return query.run(as_dict=True)


def get_stock_not_in_locations(filters, locations, qty_in_locations, precision):
	conditions = {
		"warehouse": ("in", list({location.warehouse for location in locations.values()})),
		"actual_qty": ("!=", 0),
	}
	if filters.item_code:
		conditions["item_code"] = filters.item_code

	rows = []
	for row in frappe.get_all(
		"Inventory Level", filters=conditions, fields=["item_code", "warehouse", "actual_qty as qty"]
	):
		row.qty = flt(row.qty - qty_in_locations[(row.item_code, row.warehouse)], precision)
		if row.qty:
			rows.append(row)

	return rows


def set_item_details(data):
	items = {
		row.name: row
		for row in frappe.get_all(
			"Item",
			filters={"name": ("in", list({row.item_code for row in data}))},
			fields=["name", "item_name", "stock_uom"],
		)
	}
	for row in data:
		row.update(item_name=items[row.item_code].item_name, stock_uom=items[row.item_code].stock_uom)


def get_columns():
	return [
		get_column("warehouse", _("Warehouse"), "Link", "Warehouse", 180),
		get_column("inventory_location", _("Inventory Location"), "Link", "Inventory Location", 160),
		get_column("rack", _("Rack"), "Data", width=90),
		get_column("shelf", _("Shelf"), "Data", width=90),
		get_column("position", _("Position"), "Data", width=90),
		get_column("item_code", _("Item Code"), "Link", "Item", 160),
		get_column("item_name", _("Item Name"), "Data", width=160),
		get_column("batch_no", _("Batch No"), "Link", "Batch", 140),
		get_column("qty", _("Quantity"), "Float", width=110),
		get_column("stock_uom", _("Stock UOM"), "Link", "UOM", 100),
	]


def get_column(fieldname, label, fieldtype, options=None, width=120):
	return {
		"fieldname": fieldname,
		"label": label,
		"fieldtype": fieldtype,
		"options": options,
		"width": width,
	}
