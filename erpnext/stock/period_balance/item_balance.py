import frappe
from frappe.query_builder.functions import Coalesce
from frappe.utils import flt, now

from erpnext.stock.period_balance import (
	get_next_period_start,
	get_period_datetime,
	get_period_start,
)
from erpnext.stock.utils import insert_rows_with_new_names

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
	from erpnext.stock.ledger_balance import LedgerReplay, get_balance, get_entry_pages, get_point

	opening = (
		get_balance(item_code, warehouse, get_point(get_period_datetime(from_date))) if from_date else None
	)
	replay = LedgerReplay(item_code, warehouse, opening)
	before = get_point(get_period_datetime(to_date)) if to_date else None
	from_datetime = get_period_datetime(from_date) if from_date else None
	periods = []
	for page in get_entry_pages(item_code, warehouse, from_datetime, before):
		replay.prefetch(page)
		for entry in page:
			add_entry_to_periods(periods, entry, replay)

	for period in periods:
		if not period.first_reconciliation_datetime:
			period.min_qty_before_reconciliation = period.min_qty

	return periods


def add_entry_to_periods(periods, entry, replay):
	period_start = get_period_start(entry.posting_datetime)
	if not periods or periods[-1].period_start != period_start:
		periods.append(get_empty_period(period_start, replay.balance.qty))

	period = periods[-1]
	if is_reconciliation_entry(entry) and not period.first_reconciliation_datetime:
		period.first_reconciliation_datetime = entry.posting_datetime
		period.min_qty_before_reconciliation = (
			period.opening_qty if period.min_qty is None else period.min_qty
		)

	balance = replay.apply(entry)
	period.min_qty = balance.qty if period.min_qty is None else min(period.min_qty, balance.qty)
	period.update(get_closing_values(balance))
	period.qty_change = flt(balance.qty - period.opening_qty, 9)


def get_empty_period(period_start, opening_qty):
	return frappe._dict(
		period_start=period_start,
		opening_qty=flt(opening_qty),
		qty_change=0.0,
		min_qty=None,
		first_reconciliation_datetime=None,
		min_qty_before_reconciliation=None,
	)


def get_closing_values(balance):
	return {
		"closing_qty": flt(balance.qty, 9),
		"closing_value": flt(balance.value),
		"closing_stock_queue": frappe.as_json(balance.queue or [], indent=None),
	}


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
	timestamp = now()
	insert_rows_with_new_names(
		"Stock Period Balance",
		["creation", "modified", "item_code", "warehouse", "company", "period_start", *PERIOD_FIELDS],
		[
			(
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
		"qty_change": flt(flt(period.qty_change) + qty - flt(period.closing_qty), 9),
		"min_qty": min(flt(period.min_qty), qty),
	}
	if not period.first_reconciliation_datetime and is_reconciliation_entry(entry):
		values["first_reconciliation_datetime"] = entry.posting_datetime
	elif not period.first_reconciliation_datetime:
		values["min_qty_before_reconciliation"] = min(flt(period.min_qty_before_reconciliation), qty)

	frappe.db.set_value("Stock Period Balance", period.name, values, update_modified=False)


def get_new_period(entry, period_start, closing):
	from erpnext.stock.ledger_balance import get_balance, get_point

	qty = closing["closing_qty"]
	opening_qty = get_balance(
		entry.item_code, entry.warehouse, get_point(get_period_datetime(period_start))
	).qty
	is_reconciliation = is_reconciliation_entry(entry)
	return frappe._dict(
		closing,
		period_start=period_start,
		qty_change=flt(qty - flt(opening_qty), 9),
		min_qty=qty,
		first_reconciliation_datetime=entry.posting_datetime if is_reconciliation else None,
		min_qty_before_reconciliation=flt(opening_qty) if is_reconciliation else qty,
	)


def get_queue(entry):
	stock_queue = entry.get("stock_queue")
	if stock_queue is None or isinstance(stock_queue, str):
		return stock_queue

	return frappe.as_json(stock_queue, indent=None)


def update_back_dated_periods(entry, qty_shift, boundary=None, value_shift=0.0):
	period_start = get_period_start(entry.posting_datetime)
	next_period = get_next_period_start(period_start)
	boundary_start = get_period_start(boundary.posting_datetime) if boundary else None
	rebuild_periods(entry.item_code, entry.warehouse, period_start, next_period)
	if boundary_start == period_start:
		return

	is_queue_squashed = is_queue_shifted(entry)
	for period in get_stored_periods(entry.item_code, entry.warehouse, next_period, boundary_start):
		shift_period(period, qty_shift, value_shift, is_queue_squashed)

	if boundary_start:
		rebuild_periods(
			entry.item_code, entry.warehouse, boundary_start, get_next_period_start(boundary_start)
		)


def is_queue_shifted(entry):
	from erpnext.stock.utils import get_valuation_method

	if entry.get("has_serial_no") or entry.get("has_batch_no"):
		return False

	return get_valuation_method(entry.item_code, entry.get("company")) in ("FIFO", "LIFO")


def shift_period(period, qty_shift, value_shift, is_queue_squashed):
	closing_qty = flt(flt(period.closing_qty) + flt(qty_shift), 9)
	closing_value = flt(period.closing_value) + flt(value_shift)
	values = {
		"closing_qty": closing_qty,
		"closing_value": closing_value,
		"min_qty": flt(flt(period.min_qty) + flt(qty_shift), 9),
		"min_qty_before_reconciliation": flt(flt(period.min_qty_before_reconciliation) + flt(qty_shift), 9),
	}
	if value_shift and is_queue_squashed and closing_qty:
		values["closing_stock_queue"] = frappe.as_json(
			[[closing_qty, closing_value / closing_qty]], indent=None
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
