# Copyright (c) 2023, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from typing import Any

import frappe
from frappe import _
from frappe.utils import create_batch, flt
from frappe.utils.nestedset import get_descendants_of

from erpnext.accounts.report.utils import get_filter_values, validate_date_range
from erpnext.stock.report.utils import prepare_serial_batch_report
from erpnext.stock.serial_batch_bundle import RESERVING_VOUCHER_TYPES
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.services.inventory_location_bundles import LOCATION_MOVE


def execute(filters=None):
	validate_date_range(filters)

	data = get_data(filters)
	columns = get_columns(filters, data)

	return prepare_serial_batch_report(columns, data)


def get_data(filters):
	filter_conditions = get_filter_conditions(filters)

	data = frappe.get_all(
		"Inventory Bundle",
		fields=[
			"`tabInventory Bundle`.`voucher_type`",
			"`tabInventory Bundle`.`posting_datetime` as posting_date",
			"`tabInventory Bundle`.`name`",
			"`tabInventory Bundle`.`company`",
			"`tabInventory Bundle`.`voucher_no`",
			"`tabInventory Bundle`.`item_code`",
			"`tabInventory Bundle`.`item_name`",
			"`tabInventory Bundle Entry`.`serial_no`",
			"`tabInventory Bundle Entry`.`batch_no`",
			"`tabInventory Bundle Entry`.`warehouse`",
			"`tabInventory Bundle Entry`.`name` as entry",
			"`tabInventory Bundle Entry`.`qty`",
		],
		filters=filter_conditions,
		order_by="posting_datetime",
	)
	# bundles that only hold the location of an item without serial and batch nos
	data = [row for row in data if row.serial_no or row.batch_no]
	set_entry_rates(data)
	return data


def set_entry_rates(data):
	for rows in create_batch(data, 1000):
		rates = {
			rate.name: rate
			for rate in frappe.get_all(
				"Serial and Batch Valuation",
				filters={"name": ("in", [row.entry for row in rows])},
				fields=["name", "incoming_rate", "stock_value_difference"],
			)
		}
		for row in rows:
			rate = rates.get(row.pop("entry")) or {}
			row.incoming_rate = flt(rate.get("incoming_rate"))
			row.stock_value_difference = flt(rate.get("stock_value_difference"))


def get_filter_conditions(filters):
	filter_conditions = [
		["Inventory Bundle", "type_of_transaction", "!=", LOCATION_MOVE],
		["Inventory Bundle Entry", "docstatus", "=", 1],
		["Inventory Bundle Entry", "is_cancelled", "=", 0],
	]

	# show reserving bundles only when asked for
	if not filters.get("voucher_type"):
		filter_conditions.append(["Inventory Bundle", "voucher_type", "not in", RESERVING_VOUCHER_TYPES])

	for field in ["voucher_type", "voucher_no", "item_code", "warehouse", "company"]:
		if filters.get(field):
			if field == "warehouse":
				filter_conditions.append(
					[
						"Inventory Bundle Entry",
						field,
						"in",
						get_warehouses_with_descendants(filters.get(field)),
					]
				)
			elif field == "voucher_no":
				filter_conditions.append(
					["Inventory Bundle", field, "in", get_filter_values(filters.get(field))]
				)
			else:
				doctype = "Inventory Bundle Entry" if field == "item_code" else "Inventory Bundle"
				filter_conditions.append([doctype, field, "=", filters.get(field)])

	if filters.get("from_date") and filters.get("to_date"):
		filter_conditions.append(
			[
				"Inventory Bundle Entry",
				"posting_datetime",
				"between",
				[filters.get("from_date"), filters.get("to_date")],
			]
		)

	for field in ["serial_no", "batch_no"]:
		if filters.get(field):
			filter_conditions.append(["Inventory Bundle Entry", field, "=", filters.get(field)])

	return filter_conditions


def get_warehouses_with_descendants(value):
	warehouses = set()
	for warehouse in get_filter_values(value):
		warehouses.update([*get_descendants_of("Warehouse", warehouse), warehouse])

	return list(warehouses)


def show_warehouse_column(filters):
	warehouses = get_filter_values(filters.get("warehouse"))
	if not warehouses:
		return True

	return len(warehouses) != 1 or bool(frappe.get_cached_value("Warehouse", warehouses[0], "is_group"))


def get_columns(filters, data):
	columns = [
		{
			"label": _("Company"),
			"fieldname": "company",
			"fieldtype": "Link",
			"options": "Company",
			"width": 120,
		},
		{
			"label": _("Inventory Bundle"),
			"fieldname": "name",
			"fieldtype": "Link",
			"options": "Inventory Bundle",
			"width": 110,
		},
		{"label": _("Posting Date"), "fieldname": "posting_date", "fieldtype": "Date", "width": 100},
	]

	item_details = {}

	item_codes = []
	if filters.get("voucher_type"):
		item_codes = [d.item_code for d in data]

	if filters.get("item_code") or (item_codes and len(list(set(item_codes))) == 1):
		item_details = frappe.get_cached_value(
			"Item",
			filters.get("item_code") or item_codes[0],
			["has_serial_no", "has_batch_no"],
			as_dict=True,
		)

	if not filters.get("voucher_no"):
		columns.extend(
			[
				{
					"label": _("Voucher Type"),
					"fieldname": "voucher_type",
					"fieldtype": "Link",
					"options": "DocType",
					"width": 120,
				},
				{
					"label": _("Voucher No"),
					"fieldname": "voucher_no",
					"fieldtype": "Dynamic Link",
					"options": "voucher_type",
					"width": 160,
				},
			]
		)

	if not filters.get("item_code"):
		columns.extend(
			[
				{
					"label": _("Item Code"),
					"fieldname": "item_code",
					"fieldtype": "Link",
					"options": "Item",
					"width": 120,
				},
				{"label": _("Item Name"), "fieldname": "item_name", "fieldtype": "Data", "width": 120},
			]
		)

	if show_warehouse_column(filters):
		columns.append(
			{
				"label": _("Warehouse"),
				"fieldname": "warehouse",
				"fieldtype": "Link",
				"options": "Warehouse",
				"width": 120,
			}
		)

	if not item_details or item_details.get("has_serial_no"):
		columns.append(
			{
				"label": _("Serial No"),
				"fieldname": "serial_no",
				"fieldtype": "Link",
				"width": 120,
				"options": "Serial No",
			}
		)

	if not item_details or item_details.get("has_batch_no"):
		columns.append(
			{
				"label": _("Batch No"),
				"fieldname": "batch_no",
				"fieldtype": "Link",
				"options": "Batch",
				"width": 120,
			}
		)

	columns.extend(
		[
			{"label": _("Qty"), "fieldname": "qty", "fieldtype": "Float", "width": 120},
			{"label": _("Incoming Rate"), "fieldname": "incoming_rate", "fieldtype": "Float", "width": 120},
			{
				"label": _("Change in Stock Value"),
				"fieldname": "stock_value_difference",
				"fieldtype": "Float",
				"width": 120,
			},
		]
	)

	return columns


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_voucher_type(doctype: Any, txt: str, searchfield: Any, start: int, page_len: int, filters: dict):
	child_doctypes = frappe.get_all(
		"DocField",
		filters={"fieldname": "inventory_bundle"},
		fields=["parent"],
		distinct=True,
	)

	query_filters = {"options": ["in", [d.parent for d in child_doctypes]]}
	if txt:
		query_filters["parent"] = ["like", f"%{txt}%"]

	return frappe.get_all("DocField", filters=query_filters, fields=["parent"], as_list=True, distinct=True)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_serial_nos(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	return get_serial_batch_options("Serial No", txt, start, page_len, filters)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_batch_nos(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	return get_serial_batch_options("Batch", txt, start, page_len, filters)


def get_serial_batch_options(doctype, txt, start, page_len, filters):
	if not filters.get("item_code") and not filters.get("voucher_no"):
		return []

	if filters.get("voucher_no") and not filters.get("voucher_type"):
		return []

	voucher_nos = filters.get("voucher_no") or []
	if isinstance(voucher_nos, str):
		voucher_nos = [voucher_nos]

	for voucher_no in voucher_nos:
		frappe.has_permission(filters["voucher_type"], "read", voucher_no, throw=True)

	if filters.get("item_code"):
		frappe.has_permission("Item", "read", filters["item_code"], throw=True)

	if not frappe.has_permission(doctype, "select"):
		return []

	identity = SerialBatchIdentity(doctype)
	query = frappe.qb.get_query(
		doctype,
		fields=["name", identity.number_field, identity.item_field],
		filters={identity.item_field: filters["item_code"]} if filters.get("item_code") else {},
		or_filters={
			"name": ("like", f"%{txt}%"),
			identity.number_field: ("like", f"%{txt}%"),
		},
		order_by=f"{identity.number_field} asc, name asc",
		limit=page_len,
		offset=start,
		ignore_permissions=False,
	)
	if voucher_nos:
		entry_field = "serial_no" if doctype == "Serial No" else "batch_no"
		used_ids = frappe.qb.get_query(
			"Inventory Bundle",
			fields=[f"entries.{entry_field}"],
			filters={
				"voucher_type": filters["voucher_type"],
				"voucher_no": ("in", voucher_nos),
				"docstatus": 1,
				"is_cancelled": 0,
			},
		)
		query = query.where(frappe.qb.DocType(doctype).name.isin(used_ids))
	return query.run(as_list=True)
