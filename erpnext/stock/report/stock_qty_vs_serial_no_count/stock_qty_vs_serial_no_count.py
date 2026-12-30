# Copyright (c) 2013, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.query_builder import Order
from frappe.query_builder.functions import Coalesce, Count, Sum
from frappe.utils import cstr, flt
from pypika import analytics as an

from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_masters_condition
from erpnext.stock.serial_batch_bundle import get_serial_no_status


def execute(filters=None):
	validate_warehouse(filters)
	columns = get_columns()
	data = get_data(filters.warehouse, filters.show_disabled_items)
	return columns, data


def validate_warehouse(filters):
	company = filters.company
	warehouse = filters.warehouse
	if not frappe.db.exists("Warehouse", {"name": warehouse, "company": company}):
		frappe.throw(_("Warehouse: {0} does not belong to {1}").format(warehouse, company))


def get_columns():
	columns = [
		{
			"label": _("Item Code"),
			"fieldname": "item_code",
			"fieldtype": "Link",
			"options": "Item",
			"width": 200,
		},
		{"label": _("Item Name"), "fieldname": "item_name", "fieldtype": "Data", "width": 200},
		{"label": _("Serial No Count"), "fieldname": "total", "fieldtype": "Float", "width": 150},
		{"label": _("Stock Qty"), "fieldname": "stock_qty", "fieldtype": "Float", "width": 150},
		{"label": _("Difference"), "fieldname": "difference", "fieldtype": "Float", "width": 150},
	]

	return columns


def get_warehouses(warehouse):
	if frappe.db.get_value("Warehouse", warehouse, "is_group"):
		from erpnext.stock.doctype.warehouse.warehouse import get_child_warehouses

		return get_child_warehouses(warehouse)

	return [warehouse]


def get_data(warehouse, show_disabled_items):
	# A group (parent) warehouse holds no stock itself; stock lives in its child
	# warehouses. Expand it to all its descendants so the report aggregates them.
	warehouses = get_warehouses(warehouse)

	filters = {"has_serial_no": True}
	if not show_disabled_items:
		filters["disabled"] = False

	item_filters = [filters]
	if condition := get_allowed_masters_condition(frappe.qb.DocType("Item").name, "Item"):
		item_filters.append(condition)

	serial_item_list = frappe.get_all(
		"Item",
		filters=item_filters,
		fields=["item_code", "item_name"],
	)

	serial_no_counts = get_serial_no_counts(warehouses)
	bin_qty = get_bin_qty(warehouses)
	data = []
	for item in serial_item_list:
		total_serial_no = serial_no_counts.get(item.item_code, 0)
		# 0 when no Inventory Level record exists for the item in these warehouses
		actual_qty = flt(bin_qty.get(item.item_code))

		difference = total_serial_no - actual_qty

		row = {
			"item_code": item.item_code,
			"item_name": item.item_name,
			"total": total_serial_no,
			"stock_qty": actual_qty,
			"difference": difference,
		}

		data.append(row)

	return data


def get_serial_no_counts(warehouses):
	serial_no = frappe.qb.DocType("Serial No")
	return dict(
		frappe.qb.from_(serial_no)
		.select(serial_no.item_code, Count("*"))
		.where(serial_no.status.isin(["Active", "Expired"]) & serial_no.warehouse.isin(warehouses))
		.groupby(serial_no.item_code)
		.run()
	)


def get_bin_qty(warehouses):
	bin_table = frappe.qb.DocType("Inventory Level")
	return dict(
		frappe.qb.from_(bin_table)
		.select(bin_table.item_code, Sum(bin_table.actual_qty))
		.where(bin_table.warehouse.isin(warehouses))
		.groupby(bin_table.item_code)
		.run()
	)


SYNC_CHUNK_SIZE = 1000


@frappe.whitelist(methods=["POST"])
def sync_serial_no_status(warehouse: str, item_code: str | None = None):
	if not frappe.has_permission("Serial No", "write"):
		frappe.throw(_("Not permitted to update Serial No"), frappe.PermissionError)

	warehouse = cstr(warehouse)
	item_code = cstr(item_code) if item_code else None
	if not frappe.db.exists("Warehouse", warehouse):
		frappe.throw(_("Warehouse {0} does not exist").format(warehouse))

	if item_code and not frappe.db.exists("Item", item_code):
		frappe.throw(_("Item {0} does not exist").format(item_code))

	frappe.enqueue(
		sync_serial_no_status_for_warehouse,
		queue="long",
		warehouse=warehouse,
		item_code=item_code,
	)
	frappe.msgprint(
		_("Serial No status sync has been queued. Reload the report after a few minutes."),
		alert=True,
	)


def sync_serial_no_status_for_warehouse(warehouse, item_code=None):
	filters = {"has_serial_no": 1}
	if item_code:
		filters["name"] = item_code

	warehouses = get_warehouses(warehouse)
	for item in frappe.get_all("Item", filters=filters, pluck="name"):
		sync_serial_no_status_for_item(item, warehouses)
		restore_serial_nos_in_stock(item, warehouses)


def restore_serial_nos_in_stock(item_code, warehouses):
	serial_nos = get_serial_nos_received_in(item_code, warehouses)
	if not serial_nos:
		return

	last_moves = get_last_ledger_moves(item_code, serial_nos)
	warehouse_wise_serial_nos = defaultdict(list)
	for serial_no in serial_nos:
		row = last_moves.get(serial_no)
		if row and flt(row.qty) > 0 and row.warehouse in warehouses:
			warehouse_wise_serial_nos[row.warehouse].append(serial_no)

	for warehouse, names in warehouse_wise_serial_nos.items():
		set_serial_no_state(names, warehouse, "Active")


def get_serial_nos_received_in(item_code, warehouses):
	entry = frappe.qb.DocType("Serial and Batch Entry")
	serial_no = frappe.qb.DocType("Serial No")
	return (
		frappe.qb.from_(entry)
		.inner_join(serial_no)
		.on(serial_no.name == entry.serial_no)
		.select(entry.serial_no)
		.distinct()
		.where(
			(entry.item_code == item_code)
			& (entry.docstatus == 1)
			& (Coalesce(entry.is_cancelled, 0) == 0)
			& (entry.qty > 0)
			& (entry.warehouse.isin(warehouses))
			& (
				(serial_no.status.notin(["Active", "Expired"]))
				| (Coalesce(serial_no.warehouse, "").notin(warehouses))
			)
		)
		.run(pluck=True)
	)


def sync_serial_no_status_for_item(item_code, warehouses):
	"""Correct Serial No records this report counts in the warehouse but whose last
	stock ledger movement says the stock left it. Reposting rebuilds qty and valuation
	from the ledger but never rewrites Serial No warehouse/status, so records orphaned
	by cancelled or amended vouchers keep inflating the serial count."""
	serial_nos = frappe.get_all(
		"Serial No",
		filters={
			"item_code": item_code,
			"warehouse": ("in", warehouses),
			"status": ("in", ["Active", "Expired"]),
		},
		fields=["name", "warehouse"],
	)
	if not serial_nos:
		return

	last_moves = get_last_ledger_moves(item_code, [d.name for d in serial_nos])
	state_wise_serial_nos = defaultdict(list)
	for serial_no in serial_nos:
		row = last_moves.get(serial_no.name)
		if row and flt(row.qty) > 0 and row.warehouse == serial_no.warehouse:
			continue

		state_wise_serial_nos[get_serial_no_state_from_ledger(row)].append(serial_no.name)

	for (warehouse, status), names in state_wise_serial_nos.items():
		set_serial_no_state(names, warehouse, status)


def set_serial_no_state(serial_nos, warehouse, status):
	for start in range(0, len(serial_nos), SYNC_CHUNK_SIZE):
		frappe.db.set_value(
			"Serial No",
			{"name": ("in", serial_nos[start : start + SYNC_CHUNK_SIZE])},
			{"warehouse": warehouse, "status": status},
			update_modified=False,
		)


def get_serial_no_state_from_ledger(row):
	"""(warehouse, status) of a serial no as per its last ledger move."""
	if not row:
		return None, "Inactive"

	status = get_serial_no_status(
		frappe._dict(
			actual_qty=flt(row.qty),
			warehouse=row.warehouse,
			voucher_type=row.voucher_type,
			voucher_no=row.voucher_no,
			is_cancelled=0,
		)
	)
	warehouse = row.warehouse if status == "Active" else None
	return warehouse, status


def get_last_ledger_moves(item_code, serial_nos):
	last_moves = get_last_bundle_moves(item_code, serial_nos)
	if missing := [serial_no for serial_no in serial_nos if serial_no not in last_moves]:
		set_legacy_last_moves(item_code, missing, last_moves)

	return last_moves


def get_last_bundle_moves(item_code, serial_nos):
	last_moves = {}
	for start in range(0, len(serial_nos), SYNC_CHUNK_SIZE):
		for row in get_last_bundle_moves_chunk(item_code, serial_nos[start : start + SYNC_CHUNK_SIZE]):
			last_moves[row.serial_no] = row

	return last_moves


def get_last_bundle_moves_chunk(item_code, serial_nos):
	"""A bundle can be created much before its Stock Ledger Entry, so same-posting-datetime
	ties are broken on the creation of the bundle's own SLE. The SLE join also keeps only
	real stock movements - reservation bundles (Pick List) carry no SLE."""
	entry = frappe.qb.DocType("Serial and Batch Entry")
	bundle = frappe.qb.DocType("Serial and Batch Bundle")
	sle = frappe.qb.DocType("Stock Ledger Entry")

	row_number = (
		an.RowNumber()
		.over(entry.serial_no)
		.orderby(Coalesce(entry.posting_datetime, bundle.posting_datetime), order=Order.desc)
		.orderby(sle.creation, order=Order.desc)
	)

	ranked = (
		frappe.qb.from_(entry)
		.inner_join(bundle)
		.on(entry.parent == bundle.name)
		.inner_join(sle)
		.on(sle.serial_and_batch_bundle == bundle.name)
		.select(
			entry.serial_no,
			entry.qty,
			Coalesce(entry.warehouse, bundle.warehouse).as_("warehouse"),
			bundle.voucher_type,
			bundle.voucher_no,
			row_number.as_("row_no"),
		)
		.where(
			(bundle.docstatus == 1)
			& (Coalesce(bundle.is_cancelled, 0) == 0)
			& (sle.is_cancelled == 0)
			& (bundle.item_code == item_code)
			& (entry.serial_no.isin(serial_nos))
		)
	).as_("ranked")

	return (
		frappe.qb.from_(ranked)
		.select(ranked.serial_no, ranked.qty, ranked.warehouse, ranked.voucher_type, ranked.voucher_no)
		.where(ranked.row_no == 1)
		.run(as_dict=True)
	)


def set_legacy_last_moves(item_code, serial_nos, last_moves):
	"""Movements posted before Serial and Batch Bundle exist only as newline-separated
	text on Stock Ledger Entry."""
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	pending = set(serial_nos)
	rows = frappe.get_all(
		"Stock Ledger Entry",
		filters={"item_code": item_code, "is_cancelled": 0, "serial_no": ("is", "set")},
		fields=["serial_no", "actual_qty", "warehouse", "voucher_type", "voucher_no"],
		order_by="posting_datetime asc, creation asc",
	)

	for row in rows:
		qty = 1 if flt(row.actual_qty) > 0 else -1
		for serial_no in get_serial_nos(row.serial_no):
			if serial_no in pending:
				last_moves[serial_no] = frappe._dict(
					qty=qty,
					warehouse=row.warehouse,
					voucher_type=row.voucher_type,
					voucher_no=row.voucher_no,
				)
