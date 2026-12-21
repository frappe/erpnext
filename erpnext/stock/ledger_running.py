import operator
from collections import defaultdict
from functools import reduce

import frappe
from frappe.query_builder.functions import Coalesce, Max, Sum
from frappe.utils import create_batch, flt, get_datetime

from erpnext.stock.ledger_balance import (
	LedgerReplay,
	fold_corrections,
	get_balance,
	get_before_condition,
	get_empty_balance,
	get_entry_fields,
	get_period_balance,
	get_point,
	get_running_balances,
	get_running_fields,
)
from erpnext.stock.period_balance import (
	PERIOD_BALANCE,
	get_next_period_start,
	get_period_datetime,
	get_period_start,
	get_total_row_condition,
	is_period_balance_used,
)

ITEM_WAREHOUSES_PER_READ = 100
RUNNING_FIELDS = ("qty_after_transaction", "valuation_rate", "stock_value", "stock_queue")


def set_running_values(entries, openings=None):
	"""Write the running balance after each entry onto it. `entries` are folded and in ledger order."""
	for key, group in group_by_item_warehouse(entries).items():
		for entry, balance in get_running_balances(group, (openings or {}).get(key)):
			entry.update(get_running_fields(balance))

	return entries


def set_window_running_values(item_code, warehouse, rows):
	"""Fold and set running values on base `rows` of one item-warehouse read newest first, starting
	from the balance just before the oldest of them."""
	if rows:
		oldest = rows[-1]
		point = get_point(oldest.posting_datetime, oldest.creation, oldest.name)
		opening = get_balance(item_code, warehouse, point, from_ledger=True)
		set_running_values(fold_corrections(rows[::-1]), {(item_code, warehouse): opening})

	return rows


def group_by_item_warehouse(entries):
	groups = defaultdict(list)
	for entry in entries:
		groups[(entry.item_code, entry.warehouse)].append(entry)

	return groups


def get_ledger_entries_with_running_values(entries, from_datetime=None):
	"""Fold the entries' corrections and set their running values, starting from the balance just
	before `from_datetime` (the start of the ledger when not given)."""
	fold_corrections(entries)
	openings = {}
	if from_datetime:
		openings = get_openings(list(group_by_item_warehouse(entries)), from_datetime)

	return set_running_values(entries, openings)


def get_openings(item_warehouses, posting_datetime, inclusive=False):
	"""The balance of each (item, warehouse) just before `posting_datetime`, or just after it when
	`inclusive`."""
	if not item_warehouses:
		return {}

	point = get_point(posting_datetime, inclusive=inclusive)
	if not is_period_balance_used():
		return {key: get_balance(*key, point, from_ledger=True) for key in item_warehouses}

	openings = {}
	for keys in create_batch(list(item_warehouses), ITEM_WAREHOUSES_PER_READ):
		openings.update(get_openings_from_periods(keys, point))

	return openings


def get_openings_at_queue_value(item_warehouses, posting_datetime):
	"""Openings valued at their queue, so that a check from `posting_datetime` reports only the
	differences that arise from then on."""
	openings = get_openings(item_warehouses, posting_datetime)
	for balance in openings.values():
		if balance.queue:
			balance.value = sum(flt(qty) * flt(rate) for qty, rate in balance.queue)

	return openings


def get_openings_from_periods(item_warehouses, point):
	periods = get_last_periods(item_warehouses, get_period_start(point.posting_datetime))
	starts = {}
	openings = {}
	for key in item_warehouses:
		period = periods.get(key)
		openings[key] = get_period_balance(period) if period else get_empty_balance()
		starts[key] = get_period_datetime(get_next_period_start(period.period_start)) if period else None

	entries = get_entries_between(starts, point)
	for key, group in group_by_item_warehouse(fold_corrections(entries)).items():
		replay = LedgerReplay(*key, openings[key])
		replay.apply_all(group)
		openings[key] = replay.balance

	return openings


def get_last_periods(item_warehouses, period_start):
	table = frappe.qb.DocType(PERIOD_BALANCE)
	latest = (
		frappe.qb.from_(table)
		.select(table.item_code, table.warehouse, Max(table.period_start).as_("period_start"))
		.where(get_item_warehouse_condition(table, item_warehouses) & get_total_row_condition(table))
		.where(table.period_start < period_start)
		.groupby(table.item_code, table.warehouse)
	)
	rows = (
		frappe.qb.from_(table)
		.inner_join(latest)
		.on(
			(table.item_code == latest.item_code)
			& (table.warehouse == latest.warehouse)
			& (table.period_start == latest.period_start)
		)
		.select(
			table.item_code,
			table.warehouse,
			table.period_start,
			table.closing_qty,
			table.closing_value,
			table.closing_stock_queue,
		)
		.where(get_total_row_condition(table))
		.run(as_dict=True)
	)
	return {(row.item_code, row.warehouse): row for row in rows}


def get_entries_between(starts, point):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	of_item_warehouses = reduce(
		operator.or_,
		(
			(sle.item_code == item_code)
			& (sle.warehouse == warehouse)
			& (sle.posting_datetime >= start if start else sle.posting_datetime.isnotnull())
			for (item_code, warehouse), start in starts.items()
		),
	)
	return (
		frappe.qb.from_(sle)
		.select(*get_entry_fields(sle))
		.where(
			(sle.is_cancelled == 0)
			& sle.correction_of.isnull()
			& get_before_condition(sle, point)
			& of_item_warehouses
		)
		.orderby(sle.posting_datetime)
		.orderby(sle.creation)
		.orderby(sle.name)
		.run(as_dict=True)
	)


def get_effective_term(sle, field):
	"""`field` of the base entry `sle` with its correction rows added, for a query that reads base
	entries only."""
	correction = frappe.qb.DocType("Stock Ledger Entry").as_("correction")
	corrected = (
		frappe.qb.from_(correction)
		.select(Sum(correction[field]))
		.where((correction.correction_of == sle.name) & (correction.is_cancelled == 0))
	)
	return (sle[field] + Coalesce(corrected, 0)).as_(field)


def set_running_values_of_part(entries, from_datetime, to_datetime):
	"""Fold `entries`, a filtered part of the ledger between the two datetimes, and set on them the
	running values of their whole item-warehouses."""
	fold_corrections(entries)
	whole = {}
	for keys in create_batch(list(group_by_item_warehouse(entries)), ITEM_WAREHOUSES_PER_READ):
		rows = get_item_warehouse_entries(keys, from_datetime, to_datetime)
		for row in get_ledger_entries_with_running_values(rows, from_datetime):
			whole[row.name] = row

	for entry in entries:
		entry.update(get_running_fields_of(whole[entry.name]))

	return entries


def get_running_fields_of(entry):
	return {field: entry.get(field) for field in RUNNING_FIELDS}


def get_item_warehouse_entries(item_warehouses, from_datetime, to_datetime):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	return (
		frappe.qb.from_(sle)
		.select(*get_entry_fields(sle))
		.where(
			(sle.is_cancelled == 0)
			& sle.correction_of.isnull()
			& (sle.posting_datetime >= from_datetime)
			& (sle.posting_datetime <= to_datetime)
			& get_item_warehouse_condition(sle, item_warehouses)
		)
		.orderby(sle.posting_datetime)
		.orderby(sle.creation)
		.orderby(sle.name)
		.run(as_dict=True)
	)


def get_item_warehouse_condition(table, item_warehouses):
	return reduce(
		operator.or_,
		(
			(table.item_code == item_code) & (table.warehouse == warehouse)
			for item_code, warehouse in item_warehouses
		),
	)
