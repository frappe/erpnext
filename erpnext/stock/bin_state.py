import json

import frappe
from frappe.model.meta import get_field_precision
from frappe.query_builder import Case, Order, Tuple
from frappe.utils import cint, flt, get_datetime, now_datetime

from erpnext.stock.utils import get_combine_datetime, get_float_precision, get_valuation_method
from erpnext.stock.valuation import FIFOValuation, LIFOValuation

OPEN_REPOST_STATUSES = ("Queued", "In Progress", "Failed")
REPOST_BASES = ("Item and Warehouse", "Transaction")
QUEUE_VALUATIONS = {"FIFO": FIFOValuation, "LIFO": LIFOValuation}
FILL_BATCH_SIZE = 100


class BinStatePosting:
	def __init__(self, sl_entries, cancelled=False, via_landed_cost_voucher=False):
		self.item_warehouses = {(sle.get("item_code"), sle.get("warehouse")) for sle in sl_entries}
		self.current_dated = set()
		if not cancelled and not via_landed_cost_voucher:
			self.current_dated = self.get_current_dated(sl_entries[0])

	@property
	def covers_voucher(self):
		return self.current_dated == self.item_warehouses

	def is_used_for(self, item_code, warehouse):
		return (item_code, warehouse) in self.current_dated

	def get_current_dated(self, first_entry):
		posting_datetime = get_combine_datetime(
			first_entry.get("posting_date"), first_entry.get("posting_time")
		)
		return set(
			get_current_dated_states(self.item_warehouses, posting_datetime, first_entry.get("company"))
		)

	def get_previous_entry(self, args):
		from erpnext.stock.stock_ledger import get_previous_sle_of_current_voucher

		if (args.item_code, args.warehouse) not in self.current_dated:
			return get_previous_sle_of_current_voucher(args)

		args["posting_datetime"] = get_combine_datetime(args.posting_date, args.posting_time)
		(state,) = get_bin_states({(args.item_code, args.warehouse)})
		return get_previous_entry_from_state(state)


def get_current_dated_states(item_warehouses, posting_datetime, company, for_update=True):
	states = get_valid_states(item_warehouses, posting_datetime, company, for_update)
	return {key: state for key, state in states.items() if not has_serial_or_batch_no(key[0])}


def get_valid_states(item_warehouses, posting_datetime, company, for_update=True):
	"""Bin states that hold the balance after every entry posted up to `posting_datetime`."""
	states = {
		(row.item_code, row.warehouse): row
		for row in get_bin_states(item_warehouses, for_update)
		if row.last_posting_datetime
		and get_datetime(row.last_posting_datetime) <= get_datetime(posting_datetime)
		and get_valuation_method(row.item_code, company) != "Standard Cost"
	}
	for item_warehouse in get_item_warehouses_with_open_repost(set(states)):
		states.pop(item_warehouse)

	return states


def has_serial_or_batch_no(item_code):
	return any(frappe.get_cached_value("Item", item_code, ["has_serial_no", "has_batch_no"]) or [])


def get_previous_entries_for_rate(item_warehouses, posting_datetime, company):
	if not item_warehouses:
		return {}

	states = get_current_dated_states(item_warehouses, posting_datetime, company, for_update=False)
	return {key: get_previous_entry_from_state(state) for key, state in states.items()}


def get_bin_states(item_warehouses, for_update=True):
	bin = frappe.qb.DocType("Bin")
	query = (
		frappe.qb.from_(bin)
		.select(
			bin.name,
			bin.item_code,
			bin.warehouse,
			bin.actual_qty,
			bin.stock_value,
			bin.valuation_rate,
			bin.stock_queue,
			bin.last_posting_datetime,
		)
		.where(Tuple(bin.item_code, bin.warehouse).isin(sorted(item_warehouses)))
	)
	if for_update:
		query = query.for_update()

	return query.run(as_dict=True)


def get_item_warehouses_with_open_repost(item_warehouses):
	if not item_warehouses:
		return set()

	riv = frappe.qb.DocType("Repost Item Valuation")
	sle = frappe.qb.DocType("Stock Ledger Entry")
	is_open = (
		riv.based_on.isin(REPOST_BASES)
		& riv.status.isin(OPEN_REPOST_STATUSES)
		& (riv.docstatus == 1)
		& (riv.repost_only_accounting_ledgers == 0)
	)
	if not frappe.qb.from_(riv).select(riv.name).where(is_open).limit(1).run():
		return set()

	item_reposts = (
		frappe.qb.from_(riv)
		.select(riv.item_code, riv.warehouse)
		.where(
			is_open
			& (riv.based_on == "Item and Warehouse")
			& Tuple(riv.item_code, riv.warehouse).isin(sorted(item_warehouses))
		)
	)
	transaction_reposts = (
		frappe.qb.from_(riv)
		.inner_join(sle)
		.on((sle.voucher_type == riv.voucher_type) & (sle.voucher_no == riv.voucher_no))
		.select(sle.item_code, sle.warehouse)
		.where(
			is_open
			& (riv.based_on == "Transaction")
			& Tuple(sle.item_code, sle.warehouse).isin(sorted(item_warehouses))
		)
	)
	return {tuple(row) for row in [*item_reposts.run(), *transaction_reposts.run()]}


def get_previous_entry_from_state(state):
	posting_datetime = get_datetime(state.last_posting_datetime)
	return frappe._dict(
		qty_after_transaction=flt(state.actual_qty),
		valuation_rate=flt(state.valuation_rate),
		stock_value=flt(state.stock_value),
		stock_queue=state.stock_queue or "[]",
		posting_datetime=posting_datetime,
		posting_date=posting_datetime.date(),
		posting_time=posting_datetime.time(),
	)


def get_state_values(entry):
	stock_queue = entry.get("stock_queue")
	if not isinstance(stock_queue, str):
		stock_queue = json.dumps(stock_queue or [])

	return {
		"actual_qty": flt(entry.get("qty_after_transaction")),
		"stock_value": flt(entry.get("stock_value")),
		"valuation_rate": flt(entry.get("valuation_rate")),
		"stock_queue": stock_queue,
	}


def get_back_dated_state(state, entry, valuation_method):
	qty = flt(state.actual_qty) + flt(entry.actual_qty)
	stock_value = flt(state.stock_value) + flt(entry.stock_value_difference)
	return {
		"stock_value": stock_value,
		"valuation_rate": stock_value / qty if qty else flt(state.valuation_rate),
		"stock_queue": json.dumps(get_back_dated_queue(state, entry, valuation_method)),
	}


def get_back_dated_queue(state, entry, valuation_method):
	stock_queue = json.loads(state.stock_queue or "[]") or []
	if valuation_method not in QUEUE_VALUATIONS or not state.stock_queue or not flt(entry.actual_qty):
		return stock_queue

	valuation = QUEUE_VALUATIONS[valuation_method](stock_queue)
	if flt(entry.actual_qty) > 0:
		valuation.add_stock(flt(entry.actual_qty), flt(entry.incoming_rate))
	else:
		valuation.remove_stock(-flt(entry.actual_qty))

	return valuation.state


def update_back_dated_bin_state(item_code, warehouse, entry, valuation_method):
	from erpnext.stock.doctype.bin.bin import update_bin_columns

	states = get_bin_states({(item_code, warehouse)})
	if states:
		update_bin_columns(states[0].name, get_back_dated_state(states[0], entry, valuation_method))


def set_bin_state_from_ledger(item_code, warehouse):
	states = get_bin_states({(item_code, warehouse)})
	if states:
		set_bin_state(states[0].name, get_ledger_balance(item_code, warehouse))


def set_bin_state(bin_name, balance):
	from erpnext.stock.doctype.bin.bin import update_bin_columns

	values = get_state_values(get_running_entry(balance))
	values["last_posting_datetime"] = balance.posting_datetime
	update_bin_columns(bin_name, values)


def get_ledger_balance(item_code, warehouse):
	from erpnext.stock.ledger_balance import get_balance

	return get_balance(item_code, warehouse, from_ledger=True)


def get_running_entry(balance):
	from erpnext.stock.ledger_balance import get_running_entry

	return get_running_entry(balance)


def fill_bin_state(batch_size=FILL_BATCH_SIZE):
	last_name = ""
	while bins := get_unfilled_bins(last_name, batch_size):
		for row in bins:
			fill_one_bin(row)

		last_name = bins[-1].name
		if not frappe.in_test:
			frappe.db.commit()  # nosemgrep


def get_unfilled_bins(last_name, batch_size):
	bin = frappe.qb.DocType("Bin")
	return (
		frappe.qb.from_(bin)
		.select(bin.name, bin.item_code, bin.warehouse, bin.actual_qty, bin.stock_value, bin.valuation_rate)
		.where((bin.name > last_name) & bin.last_posting_datetime.isnull())
		.orderby(bin.name)
		.limit(batch_size)
		.for_update()
		.run(as_dict=True)
	)


def fill_one_bin(row):
	balance = get_ledger_balance(row.item_code, row.warehouse)
	if balance.posting_datetime and is_same_balance(row, get_running_entry(balance)):
		set_bin_state(row.name, balance)


def is_same_balance(row, last_entry):
	"""Whether the Bin holds the ledger's qty and value at their precision. The rate is left out:
	older code rounded the value before dividing, and the fill sets the ledger's rate."""
	qty_precision = get_float_precision()
	value_precision = get_field_precision(frappe.get_meta("Stock Ledger Entry").get_field("stock_value"))
	return (flt(row.actual_qty, qty_precision), flt(row.stock_value, value_precision)) == (
		flt(last_entry.qty_after_transaction, qty_precision),
		flt(last_entry.stock_value, value_precision),
	)
