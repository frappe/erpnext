import json

import frappe
from frappe.query_builder import Criterion, Field
from frappe.query_builder.functions import Coalesce, Max, Min, Sum
from frappe.utils import flt, now
from pypika import analytics

from erpnext.stock.period_balance import (
	get_month_terms,
	get_next_period_start,
	get_period_start,
	get_period_start_of_month,
	get_range_condition,
)
from erpnext.stock.period_balance.item_balance import get_next_name_term

DIMENSION_FIELDS = ("qty_change", "closing_qty", "min_qty")


def get_validated_dimension_fields():
	from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions

	return sorted(
		dimension.fieldname
		for dimension in get_inventory_dimensions()
		if dimension.get("validate_negative_stock")
	)


def get_dimension_key(values):
	values = {fieldname: value for fieldname, value in values.items() if value}
	return json.dumps(sorted(values.items()), separators=(",", ":")) if values else None


def get_entry_dimension_key(entry, fieldnames=None):
	fieldnames = get_validated_dimension_fields() if fieldnames is None else fieldnames
	return get_dimension_key({fieldname: entry.get(fieldname) for fieldname in fieldnames})


def is_key_matching(key, dimensions):
	values = dict(json.loads(key))
	return all(values.get(fieldname) == value for fieldname, value in dimensions.items())


def get_key_condition(sle, fieldnames, key):
	values = dict(json.loads(key))
	return Criterion.all(
		[
			(sle[fieldname] == values[fieldname])
			if fieldname in values
			else (Coalesce(sle[fieldname], "") == "")
			for fieldname in fieldnames
		]
	)


def get_monthly_dimension_totals(item_code, warehouse, fieldnames, key=None, from_date=None, to_date=None):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	year, month = get_month_terms(sle.posting_datetime)
	dimension_terms = [sle[fieldname] for fieldname in fieldnames]
	running_qty = (
		analytics.Sum(sle.actual_qty)
		.over(*dimension_terms)
		.orderby(sle.posting_datetime, sle.creation, sle.name)
		.as_("running_qty")
	)
	ordered = (
		frappe.qb.from_(sle)
		.select(*dimension_terms, year.as_("year"), month.as_("month"), sle.actual_qty, running_qty)
		.where((sle.item_code == item_code) & (sle.warehouse == warehouse) & (sle.is_cancelled == 0))
		.where(Criterion.any([Coalesce(term, "") != "" for term in dimension_terms]))
		.where(get_range_condition(sle.posting_datetime, from_date, to_date))
	)
	if key:
		ordered = ordered.where(get_key_condition(sle, fieldnames, key))

	grouping = [Field(fieldname, table=ordered) for fieldname in fieldnames]
	return (
		frappe.qb.from_(ordered)
		.select(
			*grouping,
			ordered.year,
			ordered.month,
			Sum(ordered.actual_qty).as_("qty_change"),
			Min(ordered.running_qty).as_("min_running_qty"),
		)
		.groupby(*grouping, ordered.year, ordered.month)
		.orderby(*grouping, ordered.year, ordered.month)
		.run(as_dict=True)
	)


def get_ledger_dimension_periods(item_code, warehouse, key=None, from_date=None, to_date=None, openings=None):
	fieldnames = get_validated_dimension_fields()
	if not fieldnames:
		return []

	openings = openings or {}
	running, periods = {}, []
	for row in get_monthly_dimension_totals(item_code, warehouse, fieldnames, key, from_date, to_date):
		row_key = get_entry_dimension_key(row, fieldnames)
		start = running.setdefault(row_key, [flt(openings.get(row_key)), flt(openings.get(row_key))])
		start[1] += flt(row.qty_change)
		periods.append(
			frappe._dict(
				inventory_dimension_key=row_key,
				period_start=get_period_start_of_month(row.year, row.month),
				qty_change=flt(row.qty_change),
				closing_qty=flt(start[1], 9),
				min_qty=flt(start[0] + flt(row.min_running_qty), 9),
			)
		)

	return periods


def get_stored_dimension_openings(item_code, warehouse, period_start, key=None):
	table = frappe.qb.DocType("Stock Dimension Period Balance")
	latest = (
		frappe.qb.from_(table)
		.select(table.inventory_dimension_key, Max(table.period_start).as_("period_start"))
		.where((table.item_code == item_code) & (table.warehouse == warehouse))
		.where(table.period_start < period_start)
		.groupby(table.inventory_dimension_key)
	)
	if key:
		latest = latest.where(table.inventory_dimension_key == key)

	rows = (
		frappe.qb.from_(table)
		.inner_join(latest)
		.on(
			(latest.inventory_dimension_key == table.inventory_dimension_key)
			& (latest.period_start == table.period_start)
		)
		.select(table.inventory_dimension_key, table.closing_qty)
		.where((table.item_code == item_code) & (table.warehouse == warehouse))
		.run()
	)
	return {row_key: flt(qty) for row_key, qty in rows}


def rebuild_dimension_periods(item_code, warehouse, key=None, from_date=None, to_date=None):
	openings = get_stored_dimension_openings(item_code, warehouse, from_date, key) if from_date else {}
	periods = get_ledger_dimension_periods(item_code, warehouse, key, from_date, to_date, openings)
	delete_dimension_periods(item_code, warehouse, key, from_date, to_date)
	insert_dimension_periods(item_code, warehouse, periods)


def delete_dimension_periods(item_code, warehouse, key=None, from_date=None, to_date=None):
	table = frappe.qb.DocType("Stock Dimension Period Balance")
	query = (
		frappe.qb.from_(table).delete().where((table.item_code == item_code) & (table.warehouse == warehouse))
	)
	if key:
		query = query.where(table.inventory_dimension_key == key)
	if from_date:
		query = query.where(table.period_start >= from_date)
	if to_date:
		query = query.where(table.period_start < to_date)

	query.run()


def insert_dimension_periods(item_code, warehouse, periods):
	if not periods:
		return

	next_name, timestamp = get_next_name_term("stock_dimension_period_balance"), now()
	frappe.db.bulk_insert(
		"Stock Dimension Period Balance",
		[
			"name",
			"creation",
			"modified",
			"item_code",
			"warehouse",
			"inventory_dimension_key",
			"period_start",
			*DIMENSION_FIELDS,
		],
		[
			(
				next_name,
				timestamp,
				timestamp,
				item_code,
				warehouse,
				period.inventory_dimension_key,
				period.period_start,
				*(period.get(field) for field in DIMENSION_FIELDS),
			)
			for period in periods
		],
	)


def get_stored_dimension_period(item_code, warehouse, key, period_start):
	table = frappe.qb.DocType("Stock Dimension Period Balance")
	rows = (
		frappe.qb.from_(table)
		.select(table.name, *DIMENSION_FIELDS)
		.where((table.item_code == item_code) & (table.warehouse == warehouse))
		.where((table.inventory_dimension_key == key) & (table.period_start == period_start))
		.run(as_dict=True)
	)
	return rows[0] if rows else None


def add_current_dated_dimension(entry):
	key = get_entry_dimension_key(entry)
	if not key:
		return

	qty = flt(entry.actual_qty)
	period_start = get_period_start(entry.posting_datetime)
	period = get_stored_dimension_period(entry.item_code, entry.warehouse, key, period_start)
	if not period:
		opening = get_stored_dimension_openings(entry.item_code, entry.warehouse, period_start, key).get(key)
		closing_qty = flt(flt(opening) + qty, 9)
		insert_dimension_periods(
			entry.item_code,
			entry.warehouse,
			[
				frappe._dict(
					inventory_dimension_key=key,
					period_start=period_start,
					qty_change=qty,
					closing_qty=closing_qty,
					min_qty=closing_qty,
				)
			],
		)
		return

	closing_qty = flt(flt(period.closing_qty) + qty, 9)
	frappe.db.set_value(
		"Stock Dimension Period Balance",
		period.name,
		{
			"qty_change": flt(flt(period.qty_change) + qty, 9),
			"closing_qty": closing_qty,
			"min_qty": min(flt(period.min_qty), closing_qty),
		},
		update_modified=False,
	)


def update_back_dated_dimension(entry):
	key = get_entry_dimension_key(entry)
	if not key:
		return

	period_start = get_period_start(entry.posting_datetime)
	next_period = get_next_period_start(period_start)
	rebuild_dimension_periods(entry.item_code, entry.warehouse, key, period_start, next_period)
	table = frappe.qb.DocType("Stock Dimension Period Balance")
	qty_shift = flt(entry.actual_qty)
	(
		frappe.qb.update(table)
		.set(table.closing_qty, table.closing_qty + qty_shift)
		.set(table.min_qty, table.min_qty + qty_shift)
		.where((table.item_code == entry.item_code) & (table.warehouse == entry.warehouse))
		.where((table.inventory_dimension_key == key) & (table.period_start >= next_period))
		.run()
	)


def rebuild_entry_dimension(entry):
	if key := get_entry_dimension_key(entry):
		period_start = get_period_start(entry.posting_datetime)
		rebuild_dimension_periods(
			entry.item_code, entry.warehouse, key, period_start, get_next_period_start(period_start)
		)


def get_dimension_qty_from_periods(item_code, warehouse, dimensions, posting_datetime):
	period_start = get_period_start(posting_datetime)
	openings = get_stored_dimension_openings(item_code, warehouse, period_start)
	return period_start, sum(qty for key, qty in openings.items() if is_key_matching(key, dimensions))
