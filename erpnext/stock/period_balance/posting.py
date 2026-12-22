import frappe
from frappe.utils import get_datetime

from erpnext.stock.period_balance import get_next_period_start, get_period_start, is_period_balance_maintained
from erpnext.stock.period_balance.batch_balance import (
	add_current_dated_batches,
	get_item_batches,
	rebuild_batch_periods,
	rebuild_entry_batches,
)
from erpnext.stock.period_balance.dimension_balance import (
	add_current_dated_dimension,
	rebuild_entry_dimension,
	update_back_dated_dimension,
)
from erpnext.stock.period_balance.item_balance import (
	add_current_dated_entry,
	rebuild_periods,
	update_back_dated_periods,
)
from erpnext.stock.utils import get_combine_datetime


def update_period_balances(args, processed_entry, shift, is_back_dated, rebuild):
	if not is_period_balance_maintained():
		return

	entry = frappe._dict(args, posting_datetime=get_entry_datetime(args))
	if is_back_dated:
		update_back_dated_periods(
			entry,
			shift.qty_shift if shift else 0.0,
			shift.reco if shift else None,
			get_value_shift(args, shift),
		)
		rebuild_entry_batches(entry)
		update_back_dated_dimension(entry)
	elif rebuild or not processed_entry:
		period_start = get_period_start(entry.posting_datetime)
		rebuild_periods(entry.item_code, entry.warehouse, period_start, get_next_period_start(period_start))
		rebuild_entry_batches(entry)
		rebuild_entry_dimension(entry)
	else:
		add_current_dated_entries([processed_entry])


def get_value_shift(args, shift):
	from erpnext.stock.stock_ledger import get_value_shift_for_future_sle

	if not shift or not shift.has_later_entries:
		return 0.0

	return get_value_shift_for_future_sle(args)


def add_current_dated_entries(entries):
	if not is_period_balance_maintained():
		return

	for entry in entries:
		entry = frappe._dict(entry, posting_datetime=get_entry_datetime(entry))
		add_current_dated_entry(entry)
		if entry.get("serial_and_batch_bundle"):
			add_current_dated_batches(entry)
		add_current_dated_dimension(entry)


def get_entry_datetime(entry):
	return get_datetime(
		entry.get("posting_datetime")
		or get_combine_datetime(entry.get("posting_date"), entry.get("posting_time"))
	)


def refresh_walked_periods(walked_periods):
	if not walked_periods or not is_period_balance_maintained():
		return

	for (item_code, warehouse), period_starts in sorted(walked_periods.items()):
		from_date, last = min(period_starts), max(period_starts)
		rebuild_periods(item_code, warehouse, from_date, get_next_period_start(last))
		if frappe.get_cached_value("Item", item_code, "has_batch_no"):
			rebuild_batch_periods(item_code, warehouse, get_item_batches(item_code), from_date)
