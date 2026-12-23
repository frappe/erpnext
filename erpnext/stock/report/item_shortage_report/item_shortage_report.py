# Copyright (c) 2013, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils.nestedset import get_descendants_of

from erpnext.accounts.report.utils import get_filter_values


def execute(filters=None):
	columns = get_columns()
	data = get_data(filters)

	if not data:
		return [], [], None, []

	chart_data = get_chart_data(data)

	return columns, data, None, chart_data


def get_data(filters):
	bin = frappe.qb.DocType("Bin")
	wh = frappe.qb.DocType("Warehouse")
	item = frappe.qb.DocType("Item")

	query = (
		frappe.qb.from_(bin)
		.from_(wh)
		.from_(item)
		.select(
			bin.warehouse,
			bin.item_code,
			bin.actual_qty,
			bin.ordered_qty,
			bin.indented_qty,
			bin.planned_qty,
			bin.reserved_qty,
			bin.reserved_qty_for_production,
			bin.reserved_qty_for_sub_contract,
			bin.reserved_qty_for_production_plan,
			bin.projected_qty,
			wh.company,
			wh.is_group,
			item.item_name,
			item.description,
		)
		.where(
			(item.disabled == 0)
			& (bin.projected_qty < 0)
			& (wh.name == bin.warehouse)
			& (bin.item_code == item.name)
		)
		.orderby(bin.projected_qty)
	)

	if warehouses := get_filter_values(filters.get("warehouse")):
		query = query.where(bin.warehouse.isin(get_warehouses_with_descendants(warehouses)))

	if filters.get("company"):
		query = query.where(wh.company == filters.get("company"))

	data = []
	for row in query.run(as_dict=True):
		if row.pop("is_group"):
			# a group is short only by what the warehouses under it cannot cover
			row.update(get_group_warehouse_qty(row.item_code, row.warehouse))
			if row.projected_qty >= 0:
				continue
		data.append(row)

	return sorted(data, key=lambda row: row.projected_qty)


QTY_FIELDS = (
	"actual_qty",
	"ordered_qty",
	"indented_qty",
	"planned_qty",
	"reserved_qty",
	"reserved_qty_for_production",
	"reserved_qty_for_sub_contract",
	"reserved_qty_for_production_plan",
	"projected_qty",
)


def get_group_warehouse_qty(item_code: str, warehouse: str) -> dict:
	bin = frappe.qb.DocType("Bin")
	return (
		frappe.qb.from_(bin)
		.select(*[Sum(bin[field]).as_(field) for field in QTY_FIELDS])
		.where(
			(bin.item_code == item_code)
			& bin.warehouse.isin([warehouse, *get_descendants_of("Warehouse", warehouse)])
		)
	).run(as_dict=True)[0]


def get_warehouses_with_descendants(warehouses):
	result = set(warehouses)
	for warehouse in warehouses:
		result.update(get_descendants_of("Warehouse", warehouse))

	return list(result)


def get_chart_data(data):
	labels, datapoints = [], []

	for row in data:
		labels.append(row.get("item_code"))
		datapoints.append(row.get("projected_qty"))

	if len(data) > 10:
		labels = labels[:10]
		datapoints = datapoints[:10]

	return {
		"data": {"labels": labels, "datasets": [{"name": _("Projected Qty"), "values": datapoints}]},
		"type": "bar",
	}


def get_columns():
	columns = [
		{
			"label": _("Warehouse"),
			"fieldname": "warehouse",
			"fieldtype": "Link",
			"options": "Warehouse",
			"width": 150,
		},
		{
			"label": _("Item"),
			"fieldname": "item_code",
			"fieldtype": "Link",
			"options": "Item",
			"width": 150,
		},
		{
			"label": _("Actual Quantity"),
			"fieldname": "actual_qty",
			"fieldtype": "Float",
			"width": 120,
			"convertible": "qty",
		},
		{
			"label": _("Ordered Quantity"),
			"fieldname": "ordered_qty",
			"fieldtype": "Float",
			"width": 120,
			"convertible": "qty",
		},
		{
			"label": _("Requested Quantity"),
			"fieldname": "indented_qty",
			"fieldtype": "Float",
			"width": 120,
			"convertible": "qty",
		},
		{
			"label": _("Planned Quantity"),
			"fieldname": "planned_qty",
			"fieldtype": "Float",
			"width": 120,
			"convertible": "qty",
		},
		{
			"label": _("Reserved Quantity"),
			"fieldname": "reserved_qty",
			"fieldtype": "Float",
			"width": 120,
			"convertible": "qty",
		},
		{
			"label": _("Reserved Quantity for Production"),
			"fieldname": "reserved_qty_for_production",
			"fieldtype": "Float",
			"width": 120,
			"convertible": "qty",
		},
		{
			"label": _("Reserved Quantity for Subcontracting"),
			"fieldname": "reserved_qty_for_sub_contract",
			"fieldtype": "Float",
			"width": 120,
			"convertible": "qty",
		},
		{
			"label": _("Reserved Quantity for Production Plan"),
			"fieldname": "reserved_qty_for_production_plan",
			"fieldtype": "Float",
			"width": 120,
			"convertible": "qty",
		},
		{
			"label": _("Projected Quantity"),
			"fieldname": "projected_qty",
			"fieldtype": "Float",
			"width": 120,
			"convertible": "qty",
		},
		{
			"label": _("Company"),
			"fieldname": "company",
			"fieldtype": "Link",
			"options": "Company",
			"width": 120,
		},
		{"label": _("Item Name"), "fieldname": "item_name", "fieldtype": "Data", "width": 100},
		{"label": _("Description"), "fieldname": "description", "fieldtype": "Data", "width": 120},
	]

	return columns
