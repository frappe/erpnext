# Copyright (c) 2017, Velometro Mobility Inc and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import cint, flt

from erpnext.stock.doctype.warehouse.warehouse import get_child_warehouses


def execute(filters=None):
	wo_list = get_work_orders()
	data = get_item_list(wo_list, filters)
	columns = get_columns()
	return columns, data


def get_item_list(wo_list, filters):
	out = []

	if wo_list:
		bom = frappe.qb.DocType("BOM")
		bom_item = frappe.qb.DocType("BOM Item")

		# Add a row for each item/qty
		for wo_details in wo_list:
			desc = frappe.db.get_value("BOM", wo_details.bom_no, "description")

			for wo_item_details in frappe.db.get_values(
				"Work Order Item", {"parent": wo_details.name}, ["item_code", "source_warehouse"], as_dict=1
			):
				actual_qty = get_actual_qty(
					wo_item_details.item_code, wo_item_details.source_warehouse or filters.warehouse
				)
				item_list = (
					frappe.qb.from_(bom)
					.from_(bom_item)
					.select(
						bom_item.item_code.as_("item_code"),
						IfNull(actual_qty * bom.quantity / bom_item.stock_qty, 0).as_("build_qty"),
					)
					.where(
						(bom.name == bom_item.parent)
						& (bom_item.item_code == wo_item_details.item_code)
						& (bom.name == wo_details.bom_no)
					)
					.groupby(bom_item.item_code)
				).run(as_dict=1)

				stock_qty = 0
				count = 0
				buildable_qty = wo_details.qty
				for item in item_list:
					count = count + 1
					if item.build_qty >= (wo_details.qty - wo_details.produced_qty):
						stock_qty = stock_qty + 1
					elif buildable_qty >= item.build_qty:
						buildable_qty = item.build_qty

				if count == stock_qty:
					build = "Y"
				else:
					build = "N"

				row = frappe._dict(
					{
						"work_order": wo_details.name,
						"status": wo_details.status,
						"req_items": cint(count),
						"instock": stock_qty,
						"description": desc,
						"source_warehouse": wo_item_details.source_warehouse,
						"item_code": wo_item_details.item_code,
						"bom_no": wo_details.bom_no,
						"qty": wo_details.qty,
						"buildable_qty": buildable_qty,
						"ready_to_build": build,
					}
				)

				out.append(row)

	return out


def get_actual_qty(item_code, warehouse):
	if not warehouse:
		return 0

	# a group warehouse holds no stock itself, so sum the stock of its child warehouses
	bin = frappe.qb.DocType("Bin")
	result = (
		frappe.qb.from_(bin)
		.select(Sum(bin.actual_qty))
		.where((bin.item_code == item_code) & bin.warehouse.isin(get_child_warehouses(warehouse)))
	).run()

	return flt(result[0][0])


def get_work_orders():
	out = frappe.get_all(
		"Work Order",
		filters={"docstatus": 1, "status": ("!=", "Completed")},
		fields=["name", "status", "bom_no", "qty", "produced_qty"],
		order_by="name",
	)

	return out


def get_columns():
	columns = [
		{
			"fieldname": "work_order",
			"label": _("Work Order"),
			"fieldtype": "Link",
			"options": "Work Order",
			"width": 110,
		},
		{"fieldname": "bom_no", "label": _("BOM"), "fieldtype": "Link", "options": "BOM", "width": 120},
		{
			"fieldname": "description",
			"label": _("Description"),
			"fieldtype": "Data",
			"options": "",
			"width": 230,
		},
		{
			"fieldname": "item_code",
			"label": _("Item Code"),
			"fieldtype": "Link",
			"options": "Item",
			"width": 110,
		},
		{
			"fieldname": "source_warehouse",
			"label": _("Source Warehouse"),
			"fieldtype": "Link",
			"options": "Warehouse",
			"width": 110,
		},
		{
			"fieldname": "qty",
			"label": _("Qty to Build"),
			"fieldtype": "Data",
			"options": "",
			"width": 110,
		},
		{"fieldname": "status", "label": _("Status"), "fieldtype": "Data", "options": "", "width": 100},
		{
			"fieldname": "req_items",
			"label": _("# Req'd Items"),
			"fieldtype": "Data",
			"options": "",
			"width": 105,
		},
		{
			"fieldname": "instock",
			"label": _("# In Stock"),
			"fieldtype": "Data",
			"options": "",
			"width": 105,
		},
		{
			"fieldname": "buildable_qty",
			"label": _("Buildable Qty"),
			"fieldtype": "Data",
			"options": "",
			"width": 100,
		},
		{
			"fieldname": "ready_to_build",
			"label": _("Build All?"),
			"fieldtype": "Data",
			"options": "",
			"width": 90,
		},
	]

	return columns
