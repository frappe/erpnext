from collections import defaultdict
from contextlib import contextmanager

import frappe
from frappe.query_builder import Order
from frappe.query_builder.functions import Max, Min, Sum
from frappe.utils import flt, now
from pypika import analytics

from erpnext.stock.period_balance import (
	get_month_terms,
	get_next_period_start,
	get_period_start,
	get_period_start_of_month,
	get_range_condition,
	is_period_balance_used,
)
from erpnext.stock.period_balance.item_balance import get_next_name_term

BATCH_FIELDS = ("qty_change", "closing_qty", "min_qty", "closing_value")
EXCLUDED_VOUCHER_TYPES = ("Pick List", "POS Invoice")


def get_batch_entry_condition(entry, item_code, warehouse, batches):
	return (
		(entry.item_code == item_code)
		& (entry.warehouse == warehouse)
		& entry.batch_no.isin(batches)
		& (entry.docstatus == 1)
		& (entry.is_cancelled == 0)
		& entry.type_of_transaction.isin(["Inward", "Outward"])
		& entry.voucher_type.notin(EXCLUDED_VOUCHER_TYPES)
	)


def get_monthly_batch_totals(item_code, warehouse, batches, from_date=None, to_date=None):
	entry = frappe.qb.DocType("Serial and Batch Entry")
	year, month = get_month_terms(entry.posting_datetime)
	running_qty = (
		analytics.Sum(entry.qty)
		.over(entry.batch_no)
		.orderby(entry.posting_datetime, entry.creation, entry.name)
		.as_("running_qty")
	)
	ordered = (
		frappe.qb.from_(entry)
		.select(
			entry.batch_no,
			year.as_("year"),
			month.as_("month"),
			entry.qty,
			entry.stock_value_difference,
			running_qty,
		)
		.where(get_batch_entry_condition(entry, item_code, warehouse, batches))
		.where(get_range_condition(entry.posting_datetime, from_date, to_date))
	)
	return (
		frappe.qb.from_(ordered)
		.select(
			ordered.batch_no,
			ordered.year,
			ordered.month,
			Sum(ordered.qty).as_("qty_change"),
			Sum(ordered.stock_value_difference).as_("value_change"),
			Min(ordered.running_qty).as_("min_running_qty"),
		)
		.groupby(ordered.batch_no, ordered.year, ordered.month)
		.orderby(ordered.batch_no)
		.orderby(ordered.year)
		.orderby(ordered.month)
		.run(as_dict=True)
	)


def get_ledger_batch_periods(item_code, warehouse, batches, from_date=None, to_date=None, openings=None):
	openings = openings or {}
	running = {batch_no: list(openings.get(batch_no, (0.0, 0.0))) for batch_no in batches}
	starts = {batch_no: running[batch_no][0] for batch_no in batches}
	periods = []
	for row in get_monthly_batch_totals(item_code, warehouse, batches, from_date, to_date):
		balance = running[row.batch_no]
		balance[0] += flt(row.qty_change)
		balance[1] += flt(row.value_change)
		periods.append(
			frappe._dict(
				batch_no=row.batch_no,
				period_start=get_period_start_of_month(row.year, row.month),
				qty_change=flt(row.qty_change),
				closing_qty=flt(balance[0], 9),
				min_qty=flt(starts[row.batch_no] + flt(row.min_running_qty), 9),
				closing_value=flt(balance[1], 9),
			)
		)

	return periods


def get_stored_openings(warehouse, batches, period_start):
	table = frappe.qb.DocType("Stock Batch Period Balance")
	latest = (
		frappe.qb.from_(table)
		.select(table.batch_no, Max(table.period_start).as_("period_start"))
		.where((table.warehouse == warehouse) & table.batch_no.isin(batches))
		.where(table.period_start < period_start)
		.groupby(table.batch_no)
	)
	rows = (
		frappe.qb.from_(table)
		.inner_join(latest)
		.on((latest.batch_no == table.batch_no) & (latest.period_start == table.period_start))
		.select(table.batch_no, table.closing_qty, table.closing_value)
		.where(table.warehouse == warehouse)
		.run(as_dict=True)
	)
	return {row.batch_no: (flt(row.closing_qty), flt(row.closing_value)) for row in rows}


def rebuild_batch_periods(item_code, warehouse, batches, from_date=None, to_date=None):
	batches = sorted(set(batches) - {None, ""})
	if not batches:
		return

	openings = get_stored_openings(warehouse, batches, from_date) if from_date else {}
	periods = get_ledger_batch_periods(item_code, warehouse, batches, from_date, to_date, openings)
	delete_batch_periods(warehouse, batches, from_date, to_date)
	insert_batch_periods(item_code, warehouse, periods)


def delete_batch_periods(warehouse, batches, from_date=None, to_date=None):
	table = frappe.qb.DocType("Stock Batch Period Balance")
	query = (
		frappe.qb.from_(table).delete().where((table.warehouse == warehouse) & table.batch_no.isin(batches))
	)
	if from_date:
		query = query.where(table.period_start >= from_date)
	if to_date:
		query = query.where(table.period_start < to_date)

	query.run()


def insert_batch_periods(item_code, warehouse, periods):
	if not periods:
		return

	next_name, timestamp = get_next_name_term("stock_batch_period_balance"), now()
	frappe.db.bulk_insert(
		"Stock Batch Period Balance",
		["name", "creation", "modified", "item_code", "warehouse", "batch_no", "period_start", *BATCH_FIELDS],
		[
			(
				next_name,
				timestamp,
				timestamp,
				item_code,
				warehouse,
				period.batch_no,
				period.period_start,
				*tuple(period.get(field) for field in BATCH_FIELDS),
			)
			for period in periods
		],
	)


def get_bundle_batch_totals(serial_and_batch_bundle):
	entry = frappe.qb.DocType("Serial and Batch Entry")
	rows = (
		frappe.qb.from_(entry)
		.select(entry.batch_no, Sum(entry.qty), Sum(entry.stock_value_difference))
		.where((entry.parent == serial_and_batch_bundle) & entry.batch_no.isnotnull())
		.groupby(entry.batch_no)
		.run()
	)
	return {batch_no: (flt(qty), flt(value)) for batch_no, qty, value in rows if batch_no}


def add_current_dated_batches(entry):
	totals = get_bundle_batch_totals(entry.serial_and_batch_bundle)
	if not totals:
		return

	period_start = get_period_start(entry.posting_datetime)
	stored = {
		row.batch_no: row for row in get_stored_batch_periods(entry.warehouse, list(totals), period_start)
	}
	missing = sorted(set(totals) - set(stored))
	openings = get_stored_openings(entry.warehouse, missing, period_start) if missing else {}
	new_periods = []
	for batch_no, (qty, value) in totals.items():
		if batch_no in stored:
			add_to_stored_batch_period(stored[batch_no], qty, value)
			continue

		opening_qty, opening_value = openings.get(batch_no, (0.0, 0.0))
		closing_qty = flt(opening_qty + qty, 9)
		new_periods.append(
			frappe._dict(
				batch_no=batch_no,
				period_start=period_start,
				qty_change=qty,
				closing_qty=closing_qty,
				min_qty=closing_qty,
				closing_value=flt(opening_value + value, 9),
			)
		)

	insert_batch_periods(entry.item_code, entry.warehouse, new_periods)


def add_to_stored_batch_period(period, qty, value):
	closing_qty = flt(flt(period.closing_qty) + qty, 9)
	frappe.db.set_value(
		"Stock Batch Period Balance",
		period.name,
		{
			"qty_change": flt(flt(period.qty_change) + qty, 9),
			"closing_qty": closing_qty,
			"min_qty": min(flt(period.min_qty), closing_qty),
			"closing_value": flt(flt(period.closing_value) + value, 9),
		},
		update_modified=False,
	)


def get_stored_batch_periods(warehouse, batches, period_start):
	table = frappe.qb.DocType("Stock Batch Period Balance")
	return (
		frappe.qb.from_(table)
		.select(table.name, table.batch_no, *BATCH_FIELDS)
		.where((table.warehouse == warehouse) & table.batch_no.isin(batches))
		.where(table.period_start == period_start)
		.run(as_dict=True)
	)


def rebuild_entry_batches(entry, to_date=None):
	if not entry.get("serial_and_batch_bundle"):
		return

	batches = list(get_bundle_batch_totals(entry.serial_and_batch_bundle))
	rebuild_batch_periods(
		entry.item_code, entry.warehouse, batches, get_period_start(entry.posting_datetime), to_date
	)


def get_item_batches(item_code):
	return frappe.get_all("Batch", filters={"item": item_code}, pluck="name", order_by="name")


@contextmanager
def batch_period_reads_paused():
	frappe.local.batch_period_reads_paused = True
	try:
		yield
	finally:
		frappe.local.batch_period_reads_paused = False


def is_batch_period_read_used():
	return is_period_balance_used() and not getattr(frappe.local, "batch_period_reads_paused", False)


def get_batch_stock_from_periods(item_code, warehouse, batches, posting_datetime):
	period_start = get_period_start(posting_datetime)
	stock = defaultdict(lambda: frappe._dict(qty=0.0, incoming_rate=0.0))
	for batch_no, (qty, value) in get_stored_openings(warehouse, batches, period_start).items():
		stock[batch_no].update(batch_no=batch_no, qty=qty, incoming_rate=value)

	for row in get_pos_invoice_batch_stock(item_code, warehouse, batches, period_start):
		stock[row.batch_no].batch_no = row.batch_no
		stock[row.batch_no].qty += flt(row.qty)
		stock[row.batch_no].incoming_rate += flt(row.incoming_rate)

	return stock, period_start


def get_pos_invoice_batch_stock(item_code, warehouse, batches, period_start):
	entry = frappe.qb.DocType("Serial and Batch Entry")
	return (
		frappe.qb.from_(entry)
		.select(
			entry.batch_no,
			Sum(entry.stock_value_difference).as_("incoming_rate"),
			Sum(entry.qty).as_("qty"),
		)
		.where(
			(entry.item_code == item_code)
			& (entry.warehouse == warehouse)
			& entry.batch_no.isin(batches)
			& (entry.docstatus == 1)
			& (entry.is_cancelled == 0)
			& entry.type_of_transaction.isin(["Inward", "Outward"])
			& (entry.voucher_type == "POS Invoice")
		)
		.where(get_range_condition(entry.posting_datetime, None, period_start))
		.groupby(entry.batch_no)
		.orderby(entry.batch_no, order=Order.asc)
		.run(as_dict=True)
	)


def get_next_batch_period_start(posting_datetime):
	return get_next_period_start(get_period_start(posting_datetime))
