import json

import frappe
from frappe.utils import flt, getdate, now_datetime

from erpnext.stock.period_balance import PERIOD_BALANCE
from erpnext.stock.period_balance.batch_balance import (
	BATCH_FIELDS,
	get_batch_rows_condition,
	get_item_batches,
	get_ledger_batch_periods,
	rebuild_batch_periods,
)
from erpnext.stock.period_balance.dimension_balance import (
	DIMENSION_FIELDS,
	get_dimension_rows_condition,
	get_ledger_dimension_periods,
	rebuild_dimension_periods,
)
from erpnext.stock.period_balance.item_balance import (
	PERIOD_FIELDS,
	get_ledger_periods,
	get_stored_periods,
	rebuild_periods,
)

FILL_BATCH_SIZE = 100
SETTINGS = "Stock Reposting Settings"


def fill_period_balances(batch_size=FILL_BATCH_SIZE):
	if not frappe.get_single_value(SETTINGS, "period_balance_fill_started_on"):
		frappe.db.set_single_value(SETTINGS, "period_balance_fill_started_on", now_datetime())

	cursor = frappe.get_single_value(SETTINGS, "period_balance_fill_cursor") or ""
	while bins := get_bins_after(cursor, batch_size):
		for row in bins:
			lock_bin(row.name)
			rebuild_item_warehouse(row.item_code, row.warehouse)

		cursor = bins[-1].name
		frappe.db.set_single_value(SETTINGS, "period_balance_fill_cursor", cursor)
		if not frappe.in_test:
			frappe.db.commit()  # nosemgrep

	mark_period_balances_filled()


def mark_period_balances_filled():
	filled_on = now_datetime()
	frappe.db.set_single_value(
		SETTINGS,
		{
			"period_balance_fill_started_on": frappe.get_single_value(
				SETTINGS, "period_balance_fill_started_on"
			)
			or filled_on,
			"period_balance_filled_on": filled_on,
			"period_balance_fill_cursor": None,
		},
	)


def enqueue_period_balance_fill():
	if frappe.get_single_value(SETTINGS, "period_balance_filled_on"):
		return

	frappe.enqueue(
		"erpnext.stock.period_balance.fill.fill_period_balances",
		queue="long",
		job_id="fill_period_balances",
		deduplicate=True,
		enqueue_after_commit=True,
	)


def get_bins_after(cursor, batch_size):
	bin = frappe.qb.DocType("Bin")
	return (
		frappe.qb.from_(bin)
		.select(bin.name, bin.item_code, bin.warehouse)
		.where(bin.name > cursor)
		.orderby(bin.name)
		.limit(batch_size)
		.run(as_dict=True)
	)


def lock_bin(bin_name):
	bin = frappe.qb.DocType("Bin")
	frappe.qb.from_(bin).select(bin.name).where(bin.name == bin_name).for_update().run()


def rebuild_item_warehouse(item_code, warehouse):
	rebuild_periods(item_code, warehouse)
	if batches := get_batches_of_item(item_code):
		rebuild_batch_periods(item_code, warehouse, batches)
	rebuild_dimension_periods(item_code, warehouse)


def get_batches_of_item(item_code):
	if not frappe.get_cached_value("Item", item_code, "has_batch_no"):
		return []

	return get_item_batches(item_code)


def verify_period_balances(item_code=None, warehouse=None):
	filters = {key: value for key, value in (("item_code", item_code), ("warehouse", warehouse)) if value}
	differences = []
	for row in frappe.get_all("Bin", filters=filters, fields=["item_code", "warehouse"], order_by="name"):
		differences.extend(get_item_warehouse_differences(row.item_code, row.warehouse))

	return differences


def get_item_warehouse_differences(item_code, warehouse):
	table = frappe.qb.DocType(PERIOD_BALANCE)
	differences = compare_periods(
		"Item Warehouse",
		{(None, row.period_start): row for row in get_stored_periods(item_code, warehouse)},
		{(None, row.period_start): row for row in get_ledger_periods(item_code, warehouse)},
		PERIOD_FIELDS,
	)
	if batches := get_batches_of_item(item_code):
		differences += compare_periods(
			"Batch",
			get_stored_rows("batch_no", get_batch_rows_condition(table, warehouse, batches)),
			{
				(row.batch_no, row.period_start): row
				for row in get_ledger_batch_periods(item_code, warehouse, batches)
			},
			BATCH_FIELDS,
		)

	differences += compare_periods(
		"Inventory Dimension",
		get_stored_rows("inventory_dimension_key", get_dimension_rows_condition(table, item_code, warehouse)),
		{
			(row.inventory_dimension_key, row.period_start): row
			for row in get_ledger_dimension_periods(item_code, warehouse)
		},
		DIMENSION_FIELDS,
	)
	for difference in differences:
		difference.update(item_code=item_code, warehouse=warehouse)

	return differences


def get_stored_rows(key_field, condition):
	table = frappe.qb.DocType(PERIOD_BALANCE)
	rows = frappe.qb.from_(table).select("*").where(condition).run(as_dict=True)
	return {(row[key_field], getdate(row.period_start)): row for row in rows}


def compare_periods(kind, stored, ledger, fields):
	differences = []
	for key in sorted(set(stored) | set(ledger), key=lambda key: (str(key[0]), key[1])):
		stored_row, ledger_row = stored.get(key) or {}, ledger.get(key) or {}
		for field in fields:
			stored_value, ledger_value = stored_row.get(field), ledger_row.get(field)
			if not is_same_value(field, stored_value, ledger_value):
				differences.append(
					frappe._dict(
						kind=kind,
						key=key[0],
						period_start=key[1],
						field=field,
						stored=stored_value,
						ledger=ledger_value,
					)
				)

	return differences


def is_same_value(field, stored_value, ledger_value):
	if field == "closing_stock_queue":
		return json.loads(stored_value or "[]") == json.loads(ledger_value or "[]")

	if field == "first_reconciliation_datetime":
		return str(stored_value or "") == str(ledger_value or "")

	return flt(stored_value, 6) == flt(ledger_value, 6)
