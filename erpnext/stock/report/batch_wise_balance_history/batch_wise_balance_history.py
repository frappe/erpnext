# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, getdate
from pypika import Order
from pypika import functions as fn
from pypika.analytics import RowNumber

from erpnext.accounts.report.utils import validate_mandatory_date_range
from erpnext.deprecation_dumpster import deprecated
from erpnext.stock.doctype.stock_closing_entry.stock_closing_entry import StockClosing
from erpnext.stock.doctype.warehouse.warehouse import apply_warehouse_filter, get_child_warehouses
from erpnext.stock.report.utils import prepare_serial_batch_report
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.utils import get_valuation_method

SLE_COUNT_LIMIT = 100_000


def execute(filters=None):
	data = get_data(filters)
	return prepare_serial_batch_report(get_columns(filters), data)


def get_data(filters=None):
	if not filters:
		filters = {}

	sle_count = frappe.db.estimate_count("Stock Ledger Entry")

	if (
		sle_count > SLE_COUNT_LIMIT
		and not filters.get("item_code")
		and not filters.get("warehouse")
		and not filters.get("warehouse_type")
	):
		frappe.throw(
			_("Please select either the Item or Warehouse or Warehouse Type filter to generate the report.")
		)

	validate_mandatory_date_range(filters)

	float_precision = cint(frappe.db.get_default("float_precision")) or 3

	item_map = get_item_details(filters)
	iwb_map = get_item_warehouse_batch_map(filters, float_precision)
	reserved_stock = get_reserved_stock(filters, iwb_map)
	batch_numbers = get_batch_numbers(iwb_map)

	data = []
	for item in sorted(iwb_map):
		if not filters.get("item") or filters.get("item") == item:
			for wh in sorted(iwb_map[item]):
				for batch in sorted(iwb_map[item][wh], key=lambda batch: batch_numbers.get(batch, batch)):
					qty_dict = iwb_map[item][wh][batch]
					if qty_dict.opening_qty or qty_dict.in_qty or qty_dict.out_qty or qty_dict.bal_qty:
						data.append(
							[
								item,
								item_map[item]["item_name"],
								item_map[item]["description"],
								wh,
								batch,
								flt(qty_dict.opening_qty, float_precision),
								flt(qty_dict.in_qty, float_precision),
								flt(qty_dict.out_qty, float_precision),
								flt(qty_dict.bal_qty, float_precision),
								flt(
									(qty_dict.bal_value / qty_dict.bal_qty) if qty_dict.bal_qty else 0,
									float_precision,
								),
								flt(qty_dict.bal_value, float_precision),
								item_map[item]["stock_uom"],
								flt(reserved_stock.get((item, wh, batch), 0), float_precision),
							]
						)

	return data


def get_batch_numbers(iwb_map):
	return SerialBatchIdentity("Batch").get_number_map(
		{batch for warehouses in iwb_map.values() for batches in warehouses.values() for batch in batches}
	)


def get_columns(filters):
	"""return columns based on filters"""

	columns = [
		_("Item") + ":Link/Item:100",
		_("Item Name") + "::120",
		_("Description") + "::90",
		_("Warehouse") + ":Link/Warehouse:100",
		_("Batch") + ":Link/Batch:100",
		_("Opening Qty") + ":Float:90",
		_("In Qty") + ":Float:80",
		_("Out Qty") + ":Float:80",
		_("Balance Qty") + ":Float:120",
		_("Valuation Rate") + ":Float:120",
		_("Balance Value") + ":Currency:120",
		_("UOM") + "::90",
		_("Reserved Stock (Current)") + ":Float:175",
	]

	return columns


def get_reserved_stock(filters, iwb_map):
	if not iwb_map:
		return {}

	sre = frappe.qb.DocType("Stock Reservation Entry")
	sb_entry = frappe.qb.DocType("Inventory Bundle Entry")
	warehouses = {warehouse for item in iwb_map.values() for warehouse in item}
	query = (
		frappe.qb.from_(sre)
		.inner_join(sb_entry)
		.on(sre.name == sb_entry.parent)
		.select(
			sre.item_code,
			sre.warehouse,
			sb_entry.batch_no,
			fn.Sum(sb_entry.qty - sb_entry.delivered_qty).as_("reserved_qty"),
		)
		.where(
			(sre.docstatus == 1)
			& (sre.reservation_based_on == "Serial and Batch")
			& (sre.status.notin(["Closed", "Delivered"]))
			& (sre.item_code.isin(list(iwb_map)))
			& (sre.warehouse.isin(warehouses))
			& (sb_entry.batch_no.isnotnull())
			& (sb_entry.qty > sb_entry.delivered_qty)
		)
		.groupby(sre.item_code, sre.warehouse, sb_entry.batch_no)
	)
	if filters.get("company"):
		query = query.where(sre.company == filters.company)
	if filters.get("batch_no"):
		query = query.where(sb_entry.batch_no == filters.batch_no)

	return {(row.item_code, row.warehouse, row.batch_no): row.reserved_qty for row in query.run(as_dict=True)}


def get_stock_ledger_entries(filters):
	entries = []

	stk_cl_obj = StockClosing(filters.company, filters.from_date, filters.from_date)
	if stk_cl_obj.last_closing_balance:
		entries += get_stock_closing_balance(stk_cl_obj, filters)
		filters.start_from = stk_cl_obj.last_closing_balance.to_date

	entries += get_stock_ledger_entries_for_batch_no(filters)
	entries += get_stock_ledger_entries_for_batch_bundle(filters)

	return entries


def get_stock_closing_balance(stk_cl_obj, filters):
	query_filters = {}
	for field in ["item_code", "company", "batch_no"]:
		if filters.get(field):
			query_filters[field] = filters.get(field)

	if filters.warehouse:
		# closing balances are kept per leaf warehouse
		query_filters["warehouse"] = get_child_warehouses(filters.warehouse)

	if filters.warehouse_type and not filters.warehouse:
		warehouses = frappe.get_all(
			"Warehouse",
			filters={"warehouse_type": filters.warehouse_type, "is_group": 0},
			pluck="name",
		)
		query_filters["warehouse"] = warehouses

	return stk_cl_obj.get_stock_closing_balance(query_filters, for_batch=True)


@deprecated(f"{__name__}.get_stock_ledger_entries_for_batch_no", "unknown", "v16", "No known instructions.")
def get_stock_ledger_entries_for_batch_no(filters):
	if not filters.get("from_date"):
		frappe.throw(_("'From Date' is required"))
	if not filters.get("to_date"):
		frappe.throw(_("'To Date' is required"))

	posting_datetime = get_datetime(add_to_date(filters["to_date"], days=1))

	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = (
		frappe.qb.from_(sle)
		.select(
			sle.item_code,
			sle.warehouse,
			sle.batch_no,
			# posting_date is constant per voucher_no (grouped) -> Max() is unchanged and postgres-valid
			fn.Max(sle.posting_date).as_("posting_date"),
			fn.Sum(sle.actual_qty).as_("actual_qty"),
			fn.Sum(sle.stock_value_difference).as_("stock_value_difference"),
		)
		.where(
			(sle.docstatus < 2)
			& (sle.is_cancelled == 0)
			& (sle.batch_no != "")
			& (sle.posting_datetime < posting_datetime)
		)
		.groupby(sle.voucher_no, sle.batch_no, sle.item_code, sle.warehouse)
	)

	query = apply_warehouse_filter(query, sle, filters)
	if filters.warehouse_type and not filters.warehouse:
		warehouses = frappe.get_all(
			"Warehouse",
			filters={"warehouse_type": filters.warehouse_type, "is_group": 0},
			pluck="name",
		)

		if warehouses:
			query = query.where(sle.warehouse.isin(warehouses))

	for field in ["item_code", "batch_no", "company"]:
		if filters.get(field):
			query = query.where(sle[field] == filters.get(field))

	if filters.start_from:
		query = query.where(sle.posting_datetime > get_datetime(filters.start_from))

	if filters.to_datetime:
		query = query.where(sle.posting_datetime <= get_datetime(filters.to_datetime))

	return query.run(as_dict=True) or []


def get_stock_ledger_entries_for_batch_bundle(filters):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	batch_package = frappe.qb.DocType("Serial and Batch Valuation")

	to_date = get_datetime(str(filters.to_date) + " 23:59:59.999999")

	query = (
		frappe.qb.from_(sle)
		.inner_join(batch_package)
		.on(batch_package.inventory_bundle == sle.inventory_bundle)
		.select(
			# item_code/warehouse/posting_date are constant per grouped voucher_no+batch_no+warehouse
			# (a batch belongs to one item; warehouse mirrors the grouped batch_package.warehouse;
			# a voucher has one posting_date) -> Max() is unchanged and postgres-valid
			fn.Max(sle.item_code).as_("item_code"),
			fn.Max(sle.warehouse).as_("warehouse"),
			batch_package.batch_no,
			fn.Max(sle.posting_date).as_("posting_date"),
			fn.Sum(batch_package.qty).as_("actual_qty"),
			fn.Sum(batch_package.stock_value_difference).as_("stock_value_difference"),
		)
		.where(
			(sle.docstatus < 2)
			& (sle.is_cancelled == 0)
			& (sle.has_batch_no == 1)
			& (sle.posting_datetime <= to_date)
		)
		.groupby(sle.voucher_no, batch_package.batch_no, batch_package.warehouse)
	)

	query = apply_warehouse_filter(query, sle, filters)
	if filters.warehouse_type and not filters.warehouse:
		warehouses = frappe.get_all(
			"Warehouse",
			filters={"warehouse_type": filters.warehouse_type, "is_group": 0},
			pluck="name",
		)

		if warehouses:
			query = query.where(sle.warehouse.isin(warehouses))

	for field in ["item_code", "batch_no", "company"]:
		if filters.get(field):
			if field == "batch_no":
				query = query.where(batch_package[field] == filters.get(field))
			else:
				query = query.where(sle[field] == filters.get(field))

	if filters.start_from:
		query = query.where(sle.posting_date > getdate(filters.start_from))

	if filters.to_datetime:
		query = query.where(sle.posting_datetime <= get_datetime(filters.to_datetime))

	return query.run(as_dict=True) or []


def get_item_warehouse_batch_map(filters, float_precision):
	sle = get_stock_ledger_entries(filters)
	iwb_map = {}

	from_date = getdate(filters["from_date"])
	to_date = getdate(filters["to_date"])

	for d in sle:
		iwb_map.setdefault(d.item_code, {}).setdefault(d.warehouse, {}).setdefault(
			d.batch_no,
			frappe._dict(
				{"opening_qty": 0.0, "in_qty": 0.0, "out_qty": 0.0, "bal_qty": 0.0, "bal_value": 0.0}
			),
		)
		qty_dict = iwb_map[d.item_code][d.warehouse][d.batch_no]
		if d.posting_date < from_date:
			qty_dict.opening_qty = flt(qty_dict.opening_qty, float_precision) + flt(
				d.actual_qty, float_precision
			)
		elif d.posting_date >= from_date and d.posting_date <= to_date:
			if flt(d.actual_qty) > 0:
				qty_dict.in_qty = flt(qty_dict.in_qty, float_precision) + flt(d.actual_qty, float_precision)
			else:
				qty_dict.out_qty = flt(qty_dict.out_qty, float_precision) + abs(
					flt(d.actual_qty, float_precision)
				)

		qty_dict.bal_qty = flt(qty_dict.bal_qty, float_precision) + flt(d.actual_qty, float_precision)
		qty_dict.bal_value += flt(d.stock_value_difference)

	set_pooled_batch_values(filters, iwb_map)
	return iwb_map


def set_pooled_batch_values(filters, iwb_map):
	moving_average_is_pooled = frappe.get_single_value("Stock Settings", "do_not_use_batchwise_valuation")
	pooled_items = [item for item in iwb_map if is_pooled(item, filters.company, moving_average_is_pooled)]
	if not pooled_items:
		return

	warehouses = {warehouse for item in pooled_items for warehouse in iwb_map[item]}
	cutoff = get_datetime(filters.to_datetime or f"{filters.to_date} 23:59:59.999999")
	rates = get_last_valuation_rates(pooled_items, warehouses, cutoff)

	for item in pooled_items:
		for warehouse, batches in iwb_map[item].items():
			rate = flt(rates.get((item, warehouse)))
			for balance in batches.values():
				balance.bal_value = balance.bal_qty * rate


def get_last_valuation_rates(items, warehouses, cutoff):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	ranked = (
		frappe.qb.from_(sle)
		.select(
			sle.item_code,
			sle.warehouse,
			sle.valuation_rate,
			RowNumber()
			.over(sle.item_code, sle.warehouse)
			.orderby(sle.posting_datetime, sle.creation, order=Order.desc)
			.as_("row_no"),
		)
		.where(
			(sle.is_cancelled == 0)
			& sle.item_code.isin(items)
			& sle.warehouse.isin(list(warehouses))
			& (sle.posting_datetime <= cutoff)
		)
	)
	rows = (
		frappe.qb.from_(ranked)
		.select(ranked.item_code, ranked.warehouse, ranked.valuation_rate)
		.where(ranked.row_no == 1)
		.run(as_dict=True)
	)
	return {(row.item_code, row.warehouse): row.valuation_rate for row in rows}


def is_pooled(item, company, moving_average_is_pooled):
	has_serial_no, serial_no_wise = frappe.get_cached_value(
		"Item", item, ["has_serial_no", "use_serial_no_wise_valuation"]
	)
	if has_serial_no:
		return not serial_no_wise

	return moving_average_is_pooled and get_valuation_method(item, company) == "Moving Average"


def get_item_details(filters):
	item_map = {}
	for d in (frappe.qb.from_("Item").select("name", "item_name", "description", "stock_uom")).run(as_dict=1):
		item_map.setdefault(d.name, d)

	return item_map
