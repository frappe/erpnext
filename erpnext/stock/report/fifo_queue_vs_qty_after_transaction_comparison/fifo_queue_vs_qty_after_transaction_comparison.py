# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json

import frappe
from frappe import _
from frappe.utils import flt, get_datetime
from frappe.utils.nestedset import get_descendants_of

from erpnext.accounts.report.utils import get_filter_values, validate_date_range
from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_companies_condition
from erpnext.stock.doctype.warehouse.warehouse import get_child_warehouses
from erpnext.stock.ledger_balance import fold_corrections, get_entry_fieldnames
from erpnext.stock.ledger_running import (
	get_openings_at_queue_value,
	group_by_item_warehouse,
	set_running_values,
)
from erpnext.stock.report.stock_ledger_invariant_check.stock_ledger_invariant_check import (
	maintains_fifo_queue,
)
from erpnext.stock.report.utils import prepare_serial_batch_report
from erpnext.stock.utils import get_valuation_method, is_serial_no_wise_valuation_disabled


def execute(filters=None):
	validate_date_range(filters)

	columns = get_columns()
	data = get_data(filters)
	return prepare_serial_batch_report(columns, data)


def get_data(filters):
	if not any([filters.warehouse, filters.item_code, filters.item_group]):
		frappe.throw(_("Any one of following filters required: warehouse, Item Code, Item Group"))
	sles = get_stock_ledger_entries(filters)
	return find_first_bad_queue(sles)


def get_stock_ledger_entries(filters):
	sle_filters = {"is_cancelled": 0, "correction_of": ("is", "not set")}

	if filters.warehouse:
		sle_filters["warehouse"] = ("in", get_warehouses_with_children(filters.warehouse))

	if filters.get("company"):
		sle_filters["company"] = filters.company

	if filters.item_code:
		sle_filters["item_code"] = filters.item_code
	elif filters.get("item_group"):
		item_group = filters.get("item_group")
		children = get_descendants_of("Item Group", item_group)
		item_group_filter = {"item_group": ("in", [*children, item_group])}
		sle_filters["item_code"] = (
			"in",
			frappe.get_all("Item", filters=item_group_filter, pluck="name", order_by=None),
		)

	if filters.from_date and filters.to_date:
		sle_filters["posting_date"] = ("between", [filters.from_date, filters.to_date])
	elif filters.from_date:
		sle_filters["posting_date"] = (">=", filters.from_date)
	elif filters.to_date:
		sle_filters["posting_date"] = ("<=", filters.to_date)

	ledger_filters = [sle_filters]
	sle = frappe.qb.DocType("Stock Ledger Entry")
	if condition := get_allowed_companies_condition(sle.company, "Stock Ledger Entry"):
		ledger_filters.append(condition)

	entries = frappe.get_all(
		"Stock Ledger Entry",
		fields=get_entry_fieldnames(),
		filters=ledger_filters,
		order_by="posting_datetime, creation, name",
	)
	fold_corrections(entries)
	openings = {}
	if filters.from_date:
		item_warehouses = list(group_by_item_warehouse(entries))
		openings = get_openings_at_queue_value(item_warehouses, get_datetime(filters.from_date))

	return set_running_values(entries, openings)


def get_warehouses_with_children(warehouses):
	all_warehouses = []
	for warehouse in get_filter_values(warehouses):
		all_warehouses.extend(get_child_warehouses(warehouse))

	return list(set(all_warehouses))


def find_first_bad_queue(sles):
	item_warehouse_sles = {}
	for sle in sles:
		item_warehouse_sles.setdefault((sle.item_code, sle.warehouse), []).append(sle)

	data = []
	valuation_methods = {}

	for (item_code, _warehouse), sles in item_warehouse_sles.items():
		for idx, sle in enumerate(sles):
			key = (item_code, sle.company)
			if key not in valuation_methods:
				valuation_methods[key] = get_valuation_method(item_code, sle.company)

			if sle.batch_no:
				sle.use_batchwise_valuation = frappe.db.get_value(
					"Batch", sle.batch_no, "use_batchwise_valuation", cache=True
				)

			if not keeps_fifo_queue(sle, valuation_methods[key]):
				continue

			set_queue_totals(sle)
			if abs(sle.fifo_qty_diff) > 0.001 or abs(sle.fifo_value_diff) > 0.1:
				if idx:
					data.append(sles[idx - 1])
				data.append(sle)
				data.append({})
				break

	return data


def keeps_fifo_queue(sle, valuation_method):
	if valuation_method != "Moving Average" and is_serial_no_wise_valuation_disabled(sle.item_code):
		return True

	return maintains_fifo_queue(sle, valuation_method)


def set_queue_totals(sle):
	sle.fifo_queue_qty = 0.0
	sle.fifo_stock_value = 0.0
	for qty, rate in json.loads(sle.stock_queue or "[]"):
		sle.fifo_queue_qty += flt(qty)
		sle.fifo_stock_value += flt(qty) * flt(rate)

	sle.fifo_qty_diff = sle.qty_after_transaction - sle.fifo_queue_qty
	sle.fifo_value_diff = sle.stock_value - sle.fifo_stock_value


def get_columns():
	return [
		{
			"fieldname": "name",
			"fieldtype": "Link",
			"label": _("Stock Ledger Entry"),
			"options": "Stock Ledger Entry",
		},
		{
			"fieldname": "item_code",
			"fieldtype": "Link",
			"label": _("Item Code"),
			"options": "Item",
		},
		{
			"fieldname": "warehouse",
			"fieldtype": "Link",
			"label": _("Warehouse"),
			"options": "Warehouse",
		},
		{
			"fieldname": "posting_date",
			"fieldtype": "Data",
			"label": _("Posting Date"),
		},
		{
			"fieldname": "posting_time",
			"fieldtype": "Data",
			"label": _("Posting Time"),
		},
		{
			"fieldname": "creation",
			"fieldtype": "Data",
			"label": _("Creation"),
		},
		{
			"fieldname": "voucher_type",
			"fieldtype": "Link",
			"label": _("Voucher Type"),
			"options": "DocType",
		},
		{
			"fieldname": "voucher_no",
			"fieldtype": "Dynamic Link",
			"label": _("Voucher No"),
			"options": "voucher_type",
		},
		{
			"fieldname": "batch_no",
			"fieldtype": "Link",
			"label": _("Batch"),
			"options": "Batch",
		},
		{
			"fieldname": "use_batchwise_valuation",
			"fieldtype": "Check",
			"label": _("Batchwise Valuation"),
		},
		{
			"fieldname": "actual_qty",
			"fieldtype": "Float",
			"label": _("Qty Change"),
		},
		{
			"fieldname": "qty_after_transaction",
			"fieldtype": "Float",
			"label": _("(A) Qty After Transaction"),
		},
		{
			"fieldname": "stock_queue",
			"fieldtype": "Data",
			"label": _("FIFO/LIFO Queue"),
		},
		{
			"fieldname": "fifo_queue_qty",
			"fieldtype": "Float",
			"label": _("(C) Total qty in queue"),
		},
		{
			"fieldname": "fifo_qty_diff",
			"fieldtype": "Float",
			"label": _("A - C"),
		},
		{
			"fieldname": "stock_value",
			"fieldtype": "Float",
			"label": _("(D) Balance Stock Value"),
		},
		{
			"fieldname": "fifo_stock_value",
			"fieldtype": "Float",
			"label": _("(E) Balance Stock Value in Queue"),
		},
		{
			"fieldname": "fifo_value_diff",
			"fieldtype": "Float",
			"label": _("D - E"),
		},
		{
			"fieldname": "valuation_rate",
			"fieldtype": "Float",
			"label": _("(H) Valuation Rate"),
		},
	]
