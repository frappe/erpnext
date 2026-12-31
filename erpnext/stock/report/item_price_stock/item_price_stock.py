# Copyright (c) 2013, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import today

from erpnext.stock.doctype.company_restriction.company_restriction import (
	get_allowed_masters_condition,
	get_allowed_warehouses_condition,
)


def execute(filters=None):
	frappe.has_permission("Item Price", "read", throw=True)

	columns, data = [], []
	columns = get_columns()
	data = get_data(filters, columns)
	return columns, data


def get_columns():
	return [
		{
			"label": _("Item Code"),
			"fieldname": "item_code",
			"fieldtype": "Link",
			"options": "Item",
			"width": 120,
		},
		{"label": _("Item Name"), "fieldname": "item_name", "fieldtype": "Data", "width": 120},
		{"label": _("Brand"), "fieldname": "brand", "fieldtype": "Data", "width": 100},
		{
			"label": _("Warehouse"),
			"fieldname": "warehouse",
			"fieldtype": "Link",
			"options": "Warehouse",
			"width": 120,
		},
		{
			"label": _("Stock Available"),
			"fieldname": "stock_available",
			"fieldtype": "Float",
			"width": 120,
		},
		{
			"label": _("Stock UOM"),
			"fieldname": "stock_uom",
			"fieldtype": "Link",
			"options": "UOM",
			"width": 80,
		},
		{
			"label": _("Buying Price List"),
			"fieldname": "buying_price_list",
			"fieldtype": "Link",
			"options": "Price List",
			"width": 120,
		},
		{
			"label": _("Buying Rate"),
			"fieldname": "buying_rate",
			"fieldtype": "Currency",
			"options": "currency",
			"width": 120,
		},
		{
			"label": _("Selling Price List"),
			"fieldname": "selling_price_list",
			"fieldtype": "Link",
			"options": "Price List",
			"width": 120,
		},
		{
			"label": _("Selling Rate"),
			"fieldname": "selling_rate",
			"fieldtype": "Currency",
			"options": "currency",
			"width": 120,
		},
		{
			"label": _("Currency"),
			"fieldname": "currency",
			"fieldtype": "Link",
			"options": "Currency",
			"hidden": 1,
		},
		{"label": _("Price UOM"), "fieldname": "uom", "fieldtype": "Link", "options": "UOM", "width": 80},
		{
			"label": _("Customer"),
			"fieldname": "customer",
			"fieldtype": "Link",
			"options": "Customer",
			"width": 120,
		},
		{
			"label": _("Supplier"),
			"fieldname": "supplier",
			"fieldtype": "Link",
			"options": "Supplier",
			"width": 120,
		},
	]


def get_data(filters, columns):
	item_price_qty_data = []
	item_price_qty_data = get_item_price_qty_data(filters)
	return item_price_qty_data


def get_item_price_qty_data(filters):
	item_price = frappe.qb.DocType("Item Price")
	bin = frappe.qb.DocType("Inventory Level")
	item = frappe.qb.DocType("Item")

	bin_join = item_price.item_code == bin.item_code
	if condition := get_allowed_warehouses_condition(bin.warehouse):
		bin_join &= condition

	query = (
		frappe.qb.from_(item_price)
		.inner_join(item)
		.on(item.name == item_price.item_code)
		.left_join(bin)
		.on(bin_join)
		.select(
			item_price.item_code,
			item_price.item_name,
			item_price.name.as_("price_list_name"),
			item_price.brand.as_("brand"),
			item_price.uom,
			item_price.currency,
			item.stock_uom,
			item_price.customer,
			item_price.supplier,
			bin.warehouse.as_("warehouse"),
			bin.actual_qty.as_("actual_qty"),
		)
		.where(
			(item_price.valid_from.isnull() | (item_price.valid_from <= today()))
			& (item_price.valid_upto.isnull() | (item_price.valid_upto >= today()))
		)
	)

	if filters.get("item_code"):
		query = query.where(item_price.item_code == filters.get("item_code"))

	if condition := get_allowed_masters_condition(item_price.item_code, "Item"):
		query = query.where(condition)

	item_results = query.run(as_dict=True)

	price_list_names = list(set(item.price_list_name for item in item_results))

	buying_price_map = get_price_map(price_list_names, buying=1)
	selling_price_map = get_price_map(price_list_names, selling=1)

	result = []
	if item_results:
		for item_dict in item_results:
			data = {
				"item_code": item_dict.item_code,
				"item_name": item_dict.item_name,
				"brand": item_dict.brand,
				"warehouse": item_dict.warehouse,
				"stock_available": item_dict.actual_qty or 0,
				"stock_uom": item_dict.stock_uom,
				"buying_price_list": "",
				"buying_rate": 0.0,
				"selling_price_list": "",
				"selling_rate": 0.0,
				"uom": item_dict.uom,
				"currency": item_dict.currency,
				"customer": item_dict.customer,
				"supplier": item_dict.supplier,
			}

			price_list = item_dict["price_list_name"]
			if buying_price_map.get(price_list):
				data["buying_price_list"] = buying_price_map.get(price_list)["Buying Price List"] or ""
				data["buying_rate"] = buying_price_map.get(price_list)["Buying Rate"] or 0
			if selling_price_map.get(price_list):
				data["selling_price_list"] = selling_price_map.get(price_list)["Selling Price List"] or ""
				data["selling_rate"] = selling_price_map.get(price_list)["Selling Rate"] or 0

			result.append(data)

	return result


def get_price_map(price_list_names, buying=0, selling=0):
	price_map = {}

	if not price_list_names:
		return price_map

	rate_key = "Buying Rate" if buying else "Selling Rate"
	price_list_key = "Buying Price List" if buying else "Selling Price List"

	filters = {"name": ("in", price_list_names)}
	if buying:
		filters["buying"] = 1
	else:
		filters["selling"] = 1

	pricing_details = frappe.get_all(
		"Item Price", fields=["name", "price_list", "price_list_rate"], filters=filters
	)

	for d in pricing_details:
		name = d["name"]
		price_map[name] = {price_list_key: d["price_list"], rate_key: d["price_list_rate"]}

	return price_map
