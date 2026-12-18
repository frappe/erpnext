import frappe
from frappe.query_builder import Case, Order
from frappe.query_builder.functions import Coalesce, Min, Sum
from frappe.utils import flt, get_datetime, now
from pypika.terms import PseudoColumn

from erpnext.stock.period_balance import (
	get_month_terms,
	get_next_period_start,
	get_period_datetime,
	get_period_start,
	get_period_start_of_month,
	get_range_condition,
)

PERIOD_FIELDS = (
	"qty_change",
	"closing_qty",
	"min_qty",
	"first_reconciliation_datetime",
	"min_qty_before_reconciliation",
	"closing_value",
	"closing_stock_queue",
)
LEDGER_INDEX = "item_code_warehouse_posting_datetime_creation_index"


def is_reconciliation_entry(entry):
	return entry.get("voucher_type") == "Stock Reconciliation" and not (
		entry.get("has_batch_no") or entry.get("batch_no")
	)


def get_reconciliation_condition(sle):
	return (
		(sle.voucher_type == "Stock Reconciliation")
		& (sle.has_batch_no == 0)
		& (Coalesce(sle.batch_no, "") == "")
	)


def get_ledger_query(item_code, warehouse):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = frappe.qb.from_(sle).where(
		(sle.item_code == item_code) & (sle.warehouse == warehouse) & (sle.is_cancelled == 0)
	)
	if frappe.db.db_type == "mariadb":
		query = query.force_index(LEDGER_INDEX)

	return sle, query


def get_ledger_periods(item_code, warehouse, from_date=None, to_date=None):
	opening = get_ledger_qty_before(item_code, warehouse, from_date) if from_date else 0.0
	periods = []
	for row in get_monthly_totals(item_code, warehouse, from_date, to_date):
		period = frappe._dict(
			period_start=get_period_start_of_month(row.year, row.month),
			qty_change=flt(row.qty_change),
			min_qty=flt(row.min_qty),
			first_reconciliation_datetime=row.first_reconciliation_datetime,
		)
		period.update(get_closing_entry(item_code, warehouse, period.period_start))
		period.min_qty_before_reconciliation = get_min_qty_before_reconciliation(
			item_code, warehouse, period, opening
		)
		opening = period.closing_qty
		periods.append(period)

	return periods


def get_monthly_totals(item_code, warehouse, from_date=None, to_date=None):
	sle, query = get_ledger_query(item_code, warehouse)
	year, month = get_month_terms(sle.posting_datetime)
	return (
		query.select(
			year.as_("year"),
			month.as_("month"),
			Sum(sle.actual_qty).as_("qty_change"),
			Min(sle.qty_after_transaction).as_("min_qty"),
			Min(Case().when(get_reconciliation_condition(sle), sle.posting_datetime)).as_(
				"first_reconciliation_datetime"
			),
		)
		.where(get_range_condition(sle.posting_datetime, from_date, to_date))
		.groupby(year, month)
		.orderby(year)
		.orderby(month)
		.run(as_dict=True)
	)


def get_ledger_qty_before(item_code, warehouse, period_start):
	sle, query = get_ledger_query(item_code, warehouse)
	rows = (
		query.select(sle.qty_after_transaction)
		.where(sle.posting_datetime < get_period_datetime(period_start))
		.orderby(sle.posting_datetime, order=Order.desc)
		.orderby(sle.creation, order=Order.desc)
		.limit(1)
		.run()
	)
	return flt(rows[0][0]) if rows else 0.0


def get_closing_entry(item_code, warehouse, period_start):
	sle, query = get_ledger_query(item_code, warehouse)
	rows = (
		query.select(
			sle.qty_after_transaction.as_("closing_qty"),
			sle.stock_value.as_("closing_value"),
			sle.stock_queue.as_("closing_stock_queue"),
		)
		.where(get_range_condition(sle.posting_datetime, period_start, get_next_period_start(period_start)))
		.orderby(sle.posting_datetime, order=Order.desc)
		.orderby(sle.creation, order=Order.desc)
		.limit(1)
		.run(as_dict=True)
	)
	return rows[0] if rows else frappe._dict(closing_qty=0.0, closing_value=0.0, closing_stock_queue=None)


def get_first_reconciliation(item_code, warehouse, posting_datetime, fields=None):
	sle, query = get_ledger_query(item_code, warehouse)
	rows = (
		query.select(*(fields or ("name", "posting_datetime", "creation")))
		.where((sle.posting_datetime == posting_datetime) & get_reconciliation_condition(sle))
		.orderby(sle.creation)
		.orderby(sle.name)
		.limit(1)
		.run(as_dict=True)
	)
	return rows[0] if rows else None


def get_min_qty_before_reconciliation(item_code, warehouse, period, opening):
	if not period.first_reconciliation_datetime:
		return period.min_qty

	reconciliation = get_first_reconciliation(item_code, warehouse, period.first_reconciliation_datetime)
	sle, query = get_ledger_query(item_code, warehouse)
	posting_datetime = get_datetime(reconciliation.posting_datetime)
	rows = (
		query.select(Min(sle.qty_after_transaction))
		.where(
			(sle.posting_datetime >= get_period_datetime(period.period_start))
			& (
				(sle.posting_datetime < posting_datetime)
				| ((sle.posting_datetime == posting_datetime) & (sle.creation < reconciliation.creation))
			)
		)
		.run()
	)
	return flt(rows[0][0]) if rows and rows[0][0] is not None else flt(opening)


def get_stored_periods(item_code, warehouse, from_date=None, to_date=None, for_update=False):
	table = frappe.qb.DocType("Stock Period Balance")
	query = (
		frappe.qb.from_(table)
		.select(table.name, table.period_start, *PERIOD_FIELDS)
		.where((table.item_code == item_code) & (table.warehouse == warehouse))
		.orderby(table.period_start)
	)
	if from_date:
		query = query.where(table.period_start >= from_date)
	if to_date:
		query = query.where(table.period_start < to_date)
	if for_update:
		query = query.for_update()

	return query.run(as_dict=True)


def rebuild_periods(item_code, warehouse, from_date=None, to_date=None):
	periods = get_ledger_periods(item_code, warehouse, from_date, to_date)
	delete_periods(item_code, warehouse, from_date, to_date)
	insert_periods(item_code, warehouse, periods)


def delete_periods(item_code, warehouse, from_date=None, to_date=None):
	table = frappe.qb.DocType("Stock Period Balance")
	query = (
		frappe.qb.from_(table).delete().where((table.item_code == item_code) & (table.warehouse == warehouse))
	)
	if from_date:
		query = query.where(table.period_start >= from_date)
	if to_date:
		query = query.where(table.period_start < to_date)

	query.run()


def insert_periods(item_code, warehouse, periods):
	if not periods:
		return

	company = frappe.get_cached_value("Warehouse", warehouse, "company")
	next_name, timestamp = get_next_name_term("stock_period_balance"), now()
	frappe.db.bulk_insert(
		"Stock Period Balance",
		["name", "creation", "modified", "item_code", "warehouse", "company", "period_start", *PERIOD_FIELDS],
		[
			(
				next_name,
				timestamp,
				timestamp,
				item_code,
				warehouse,
				company,
				period.period_start,
				*tuple(period.get(field) for field in PERIOD_FIELDS),
			)
			for period in periods
		],
	)


def get_next_name_term(table_name):
	if frappe.db.db_type == "postgres":
		return PseudoColumn(f"nextval('\"{table_name}_id_seq\"')")

	return PseudoColumn(f"nextval(`{table_name}_id_seq`)")


def add_current_dated_entry(entry):
	period_start = get_period_start(entry.posting_datetime)
	stored = get_stored_periods(
		entry.item_code, entry.warehouse, period_start, get_next_period_start(period_start)
	)
	qty = flt(entry.qty_after_transaction)
	closing = {
		"closing_qty": qty,
		"closing_value": flt(entry.stock_value),
		"closing_stock_queue": get_queue(entry),
	}
	if not stored:
		insert_periods(entry.item_code, entry.warehouse, [get_new_period(entry, period_start, closing)])
		return

	period = stored[0]
	values = {
		**closing,
		"qty_change": flt(period.qty_change) + flt(entry.actual_qty),
		"min_qty": min(flt(period.min_qty), qty),
	}
	if not period.first_reconciliation_datetime and is_reconciliation_entry(entry):
		values["first_reconciliation_datetime"] = entry.posting_datetime
	elif not period.first_reconciliation_datetime:
		values["min_qty_before_reconciliation"] = min(flt(period.min_qty_before_reconciliation), qty)

	frappe.db.set_value("Stock Period Balance", period.name, values, update_modified=False)


def get_new_period(entry, period_start, closing):
	qty = closing["closing_qty"]
	is_reconciliation = is_reconciliation_entry(entry)
	return frappe._dict(
		closing,
		period_start=period_start,
		qty_change=flt(entry.actual_qty),
		min_qty=qty,
		first_reconciliation_datetime=entry.posting_datetime if is_reconciliation else None,
		min_qty_before_reconciliation=get_ledger_qty_before(entry.item_code, entry.warehouse, period_start)
		if is_reconciliation
		else qty,
	)


def get_queue(entry):
	stock_queue = entry.get("stock_queue")
	if stock_queue is None or isinstance(stock_queue, str):
		return stock_queue

	return frappe.as_json(stock_queue, indent=None)


def update_back_dated_periods(entry, qty_shift, boundary=None):
	period_start = get_period_start(entry.posting_datetime)
	next_period = get_next_period_start(period_start)
	boundary_start = get_period_start(boundary.posting_datetime) if boundary else None
	rebuild_periods(entry.item_code, entry.warehouse, period_start, next_period)
	if boundary_start == period_start:
		return

	for period in get_stored_periods(entry.item_code, entry.warehouse, next_period, boundary_start):
		shift_period(entry.item_code, entry.warehouse, period, qty_shift)

	if boundary_start:
		rebuild_periods(
			entry.item_code, entry.warehouse, boundary_start, get_next_period_start(boundary_start)
		)


def shift_period(item_code, warehouse, period, qty_shift):
	values = dict(get_closing_entry(item_code, warehouse, period.period_start))
	values["min_qty"] = flt(flt(period.min_qty) + flt(qty_shift), 9)
	values["min_qty_before_reconciliation"] = flt(
		flt(period.min_qty_before_reconciliation) + flt(qty_shift), 9
	)
	frappe.db.set_value("Stock Period Balance", period.name, values, update_modified=False)


def get_later_periods(item_code, warehouse, period_start):
	table = frappe.qb.DocType("Stock Period Balance")
	return (
		frappe.qb.from_(table)
		.select(table.name, table.period_start, *PERIOD_FIELDS)
		.where((table.item_code == item_code) & (table.warehouse == warehouse))
		.where(table.period_start > period_start)
		.orderby(table.period_start)
		.run(as_dict=True)
	)


def get_next_reconciliation_period(item_code, warehouse, period_start):
	table = frappe.qb.DocType("Stock Period Balance")
	rows = (
		frappe.qb.from_(table)
		.select(table.first_reconciliation_datetime)
		.where((table.item_code == item_code) & (table.warehouse == warehouse))
		.where((table.period_start > period_start) & table.first_reconciliation_datetime.isnotnull())
		.orderby(table.period_start)
		.limit(1)
		.run()
	)
	return rows[0][0] if rows else None
