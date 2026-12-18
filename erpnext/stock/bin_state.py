import json

import frappe
from frappe.query_builder import Case, Order, Tuple
from frappe.utils import cint, flt, get_datetime, now_datetime

from erpnext.stock.utils import get_combine_datetime, get_valuation_method
from erpnext.stock.valuation import FIFOValuation, LIFOValuation

STATE_PRECISION = 9
OPEN_REPOST_STATUSES = ("Queued", "In Progress", "Failed")
QUEUE_VALUATIONS = {"FIFO": FIFOValuation, "LIFO": LIFOValuation}
FILL_BATCH_SIZE = 100


class BinStatePosting:
	def __init__(self, sl_entries, cancelled=False, via_landed_cost_voucher=False):
		self.is_used = cint(frappe.get_single_value("Stock Reposting Settings", "use_bin_state_for_posting"))
		self.is_compared = cint(
			frappe.get_single_value("Stock Reposting Settings", "compare_bin_state_with_ledger")
		)
		self.item_warehouses = {(sle.get("item_code"), sle.get("warehouse")) for sle in sl_entries}
		self.current_dated = set()
		if (self.is_used or self.is_compared) and not cancelled and not via_landed_cost_voucher:
			self.current_dated = self.get_current_dated(sl_entries[0])

	@property
	def covers_voucher(self):
		return bool(self.is_used) and self.current_dated == self.item_warehouses

	def is_used_for(self, item_code, warehouse):
		return bool(self.is_used) and (item_code, warehouse) in self.current_dated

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
		from_bin = get_previous_entry_from_state(state)
		if not self.is_compared:
			return from_bin

		from_ledger = get_previous_sle_of_current_voucher(args)
		log_mismatch(args, from_bin, from_ledger)
		return from_bin if self.is_used else from_ledger


def get_current_dated_states(item_warehouses, posting_datetime, company, for_update=True):
	states = {
		(row.item_code, row.warehouse): row
		for row in get_bin_states(item_warehouses, for_update)
		if row.last_posting_datetime
		and not row.repost_from
		and get_datetime(row.last_posting_datetime) <= get_datetime(posting_datetime)
		and get_valuation_method(row.item_code, company) != "Standard Cost"
	}
	for item_warehouse in get_item_warehouses_with_open_repost(set(states)):
		states.pop(item_warehouse)

	return states


def get_previous_entries_for_rate(item_warehouses, posting_datetime, company):
	if not item_warehouses or not cint(
		frappe.get_single_value("Stock Reposting Settings", "use_bin_state_for_posting")
	):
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
			bin.repost_from,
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
		(riv.docstatus == 1)
		& riv.status.isin(OPEN_REPOST_STATUSES)
		& (riv.repost_only_accounting_ledgers == 0)
	)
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


def log_mismatch(args, from_bin, from_ledger):
	if get_comparable_state(from_bin) == get_comparable_state(from_ledger):
		return

	frappe.log_error(
		title="Bin state mismatch",
		message=json.dumps(
			{
				"item_code": args.item_code,
				"warehouse": args.warehouse,
				"bin": get_comparable_state(from_bin),
				"ledger": get_comparable_state(from_ledger),
			},
			indent=1,
		),
		reference_doctype=args.voucher_type,
		reference_name=args.voucher_no,
	)


def get_comparable_state(entry):
	stock_queue = entry.get("stock_queue") or "[]"
	if isinstance(stock_queue, str):
		stock_queue = json.loads(stock_queue) or []

	return [
		flt(entry.get("qty_after_transaction"), STATE_PRECISION),
		flt(entry.get("stock_value"), STATE_PRECISION),
		flt(entry.get("valuation_rate"), STATE_PRECISION),
		[[flt(value, STATE_PRECISION) for value in bucket] for bucket in stock_queue],
	]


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


def request_repost(item_code, warehouse, repost_from):
	if not is_bin_repost_queue_used():
		return

	bin = frappe.qb.DocType("Bin")
	(
		frappe.qb.update(bin)
		.set(
			bin.repost_from,
			Case()
			.when(bin.repost_from.isnull() | (bin.repost_from > repost_from), repost_from)
			.else_(bin.repost_from),
		)
		.set(bin.repost_requested_on, now_datetime())
		.where((bin.item_code == item_code) & (bin.warehouse == warehouse))
	).run()


def is_bin_repost_queue_used():
	return bool(cint(frappe.get_single_value("Stock Reposting Settings", "use_bin_repost_queue")))


def set_bin_state_from_ledger(item_code, warehouse):
	from erpnext.stock.doctype.bin.bin import update_bin_columns

	states = get_bin_states({(item_code, warehouse)})
	if not states:
		return

	last_entry = get_last_entry(item_code, warehouse, for_update=True) or frappe._dict()
	values = get_state_values(last_entry)
	values["last_posting_datetime"] = last_entry.get("posting_datetime")
	update_bin_columns(states[0].name, values)


def get_last_entry(item_code, warehouse, for_update=False):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = (
		frappe.qb.from_(sle)
		.select(
			sle.qty_after_transaction,
			sle.stock_value,
			sle.valuation_rate,
			sle.stock_queue,
			sle.posting_datetime,
		)
		.where((sle.item_code == item_code) & (sle.warehouse == warehouse) & (sle.is_cancelled == 0))
		.orderby(sle.posting_datetime, order=Order.desc)
		.orderby(sle.creation, order=Order.desc)
		.limit(1)
	)
	if for_update:
		query = query.for_update()

	if frappe.db.db_type == "mariadb":
		query = query.force_index("item_code_warehouse_posting_datetime_creation_index")

	entries = query.run(as_dict=True)
	return entries[0] if entries else None


def fill_bin_state(batch_size=FILL_BATCH_SIZE):
	last_name = ""
	while bins := get_unfilled_bins(last_name, batch_size):
		for row in bins:
			fill_one_bin(row)

		last_name = bins[-1].name
		if not frappe.in_test:
			frappe.db.commit()  # nosemgrep

	frappe.db.set_single_value("Stock Reposting Settings", "bin_state_filled_on", now_datetime())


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
	last_entry = get_last_entry(row.item_code, row.warehouse)
	if not last_entry or not is_same_balance(row, last_entry):
		return

	bin = frappe.qb.DocType("Bin")
	(
		frappe.qb.update(bin)
		.set(bin.stock_queue, last_entry.stock_queue or "[]")
		.set(bin.last_posting_datetime, last_entry.posting_datetime)
		.where(bin.name == row.name)
	).run()


def is_same_balance(row, last_entry):
	return (
		get_comparable_state(
			frappe._dict(
				qty_after_transaction=row.actual_qty,
				stock_value=row.stock_value,
				valuation_rate=row.valuation_rate,
			)
		)[:3]
		== get_comparable_state(last_entry)[:3]
	)
