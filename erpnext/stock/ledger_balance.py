import copy
import datetime
import json
from collections import defaultdict

import frappe
from frappe.model.meta import get_field_precision
from frappe.query_builder import Order
from frappe.query_builder.functions import Sum
from frappe.utils import create_batch, flt, get_datetime

from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.ledger_replay_cache import CachedReplay, ReplayCache
from erpnext.stock.period_balance import (
	PERIOD_BALANCE,
	get_next_period_start,
	get_period_datetime,
	get_period_start,
	is_period_balance_used,
)
from erpnext.stock.period_balance.item_balance import get_item_warehouse_total_condition
from erpnext.stock.utils import (
	get_float_precision,
	get_valuation_method,
	is_serial_no_wise_valuation_disabled,
)
from erpnext.stock.valuation import FIFOValuation, LIFOValuation, round_off_if_near_zero

PAGE_SIZE = 1000
RATE_PRECISION = 9
LEDGER_INDEX = "item_code_warehouse_posting_datetime_creation_index"
CORRECTION_INDEX = "correction_of_index"
LATEST_CREATION = datetime.datetime(9999, 12, 31, 23, 59, 59)
QUEUE_VALUATIONS = {"FIFO": FIFOValuation, "LIFO": LIFOValuation}
REPLAY_CACHE = ReplayCache()
RETURN_VOUCHER_TYPES = ("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt")
ENTRY_FIELDS = (
	"name",
	"item_code",
	"warehouse",
	"company",
	"posting_date",
	"posting_time",
	"posting_datetime",
	"creation",
	"voucher_type",
	"voucher_no",
	"voucher_detail_no",
	"actual_qty",
	"incoming_rate",
	"outgoing_rate",
	"stock_value_difference",
	"qty_after_transaction",
	"valuation_rate",
	"is_adjustment_entry",
	"has_batch_no",
	"has_serial_no",
	"batch_no",
	"serial_no",
	"serial_and_batch_bundle",
)
CORRECTED_FIELDS = ("actual_qty", "stock_value_difference")
RATE_FIELDS = ("incoming_rate", "outgoing_rate")


def get_point(posting_datetime, creation=None, name=None, inclusive=False):
	return frappe._dict(
		posting_datetime=get_datetime(posting_datetime),
		creation=get_datetime(creation) if creation else None,
		name=name,
		inclusive=inclusive,
	)


def get_point_after(entry):
	return get_point(entry.posting_datetime, entry.creation, entry.get("name"), inclusive=True)


def get_balance(item_code, warehouse, before=None, valuation_method=None, from_ledger=False):
	company = frappe.get_cached_value("Warehouse", warehouse, "company")
	valuation_method = valuation_method or get_valuation_method(item_code, company)
	if not from_ledger and (state := get_valid_bin_state(item_code, warehouse, company, before)):
		return get_bin_balance(state)

	before = before or get_end_point(item_code, warehouse)
	if not before:
		return get_empty_balance()

	return get_replayed_balance(item_code, warehouse, before, valuation_method, company)


def get_replayed_balance(item_code, warehouse, before, valuation_method, company):
	opening, from_datetime = get_opening(item_code, warehouse, before)
	key = (item_code, warehouse, valuation_method, from_datetime)
	cached = REPLAY_CACHE.get(key, opening, before)
	if cached and cached.point == before:
		return copy.deepcopy(cached.replay.balance)

	if not cached:
		replay = LedgerReplay(item_code, warehouse, opening, valuation_method, company)
		cached = CachedReplay(replay, opening)

	for page in get_entry_pages(item_code, warehouse, from_datetime, before, cached.last):
		cached.apply_all(page)

	REPLAY_CACHE.put(key, before, cached)
	return copy.deepcopy(cached.replay.balance)


def get_running_balances(entries, opening=None, valuation_method=None):
	if not entries:
		return

	first = entries[0]
	replay = LedgerReplay(first.item_code, first.warehouse, opening, valuation_method)
	replay.prefetch(entries)
	for entry in entries:
		replay.apply(entry)
		yield entry, copy.deepcopy(replay.balance)


def get_empty_balance():
	return frappe._dict(qty=0.0, value=0.0, rate=0.0, queue=[], posting_datetime=None)


def get_bin_balance(state):
	return frappe._dict(
		qty=flt(state.actual_qty),
		value=flt(state.stock_value),
		rate=flt(state.valuation_rate),
		queue=json.loads(state.stock_queue or "[]") or [],
		posting_datetime=state.last_posting_datetime,
	)


def get_valid_bin_state(item_code, warehouse, company, before):
	from erpnext.stock.bin_state import get_valid_states

	posting_datetime = before.posting_datetime if before else datetime.datetime.max
	states = get_valid_states({(item_code, warehouse)}, posting_datetime, company, for_update=False)
	state = states.get((item_code, warehouse))
	if state and before and has_entry_from(item_code, warehouse, state, before):
		return None

	return state


def has_entry_from(item_code, warehouse, state, point):
	"""Whether an entry sorts at or after `point`. A valid Bin state has no entry after its
	`last_posting_datetime`, so only a point at that time needs the ledger."""
	if (
		point.creation == LATEST_CREATION
		or get_datetime(state.last_posting_datetime) < point.posting_datetime
	):
		return False

	sle, query = get_ledger_query(item_code, warehouse)
	rows = (
		query.select(sle.name)
		.where(sle.posting_datetime >= point.posting_datetime)
		.where(sle.correction_of.isnull())
		.where(get_before_condition(sle, point).negate())
		.limit(1)
		.run()
	)
	return bool(rows)


def get_end_point(item_code, warehouse):
	sle, query = get_ledger_query(item_code, warehouse)
	rows = query.select(sle.posting_datetime).orderby(sle.posting_datetime, order=Order.desc).limit(1).run()
	return get_point(rows[0][0], LATEST_CREATION) if rows else None


def get_ledger_query(item_code, warehouse):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = frappe.qb.from_(sle).where(
		(sle.item_code == item_code) & (sle.warehouse == warehouse) & (sle.is_cancelled == 0)
	)
	if frappe.db.db_type == "mariadb":
		query = query.force_index(LEDGER_INDEX)

	return sle, query


def get_opening(item_code, warehouse, before):
	if not is_period_balance_used():
		return get_empty_balance(), None

	period = get_last_period_before(item_code, warehouse, get_period_start(before.posting_datetime))
	if not period:
		return get_empty_balance(), None

	return get_period_balance(period), get_period_datetime(get_next_period_start(period.period_start))


def get_last_period_before(item_code, warehouse, period_start):
	table = frappe.qb.DocType(PERIOD_BALANCE)
	rows = (
		frappe.qb.from_(table)
		.select(table.period_start, table.closing_qty, table.closing_value, table.closing_stock_queue)
		.where(get_item_warehouse_total_condition(table, item_code, warehouse))
		.where(table.period_start < period_start)
		.orderby(table.period_start, order=Order.desc)
		.limit(1)
		.run(as_dict=True)
	)
	return rows[0] if rows else None


def get_period_balance(period):
	qty, value = flt(period.closing_qty), flt(period.closing_value)
	return frappe._dict(
		qty=qty,
		value=value,
		rate=get_queue_rate(json.loads(period.closing_stock_queue or "[]") or [], qty, value),
		queue=json.loads(period.closing_stock_queue or "[]") or [],
		posting_datetime=None,
	)


def get_queue_rate(queue, qty, value):
	if queue:
		queue_qty, queue_value = FIFOValuation(copy.deepcopy(queue)).get_total_stock_and_value()
		return queue_value / queue_qty if queue_qty else flt(queue[-1][1])

	return value / qty if flt(qty) else 0.0


def get_entry_pages(item_code, warehouse, from_datetime=None, before=None, last=None):
	while True:
		rows = get_entry_page(item_code, warehouse, from_datetime, before, last)
		if rows:
			yield fold_corrections(rows)

		if len(rows) < PAGE_SIZE:
			return

		last = rows[-1]


def get_entry_page(item_code, warehouse, from_datetime, before, last):
	sle, query = get_ledger_query(item_code, warehouse)
	query = (
		query.select(*get_entry_fields(sle))
		.where(sle.correction_of.isnull())
		.orderby(sle.posting_datetime)
		.orderby(sle.creation)
		.orderby(sle.name)
		.limit(PAGE_SIZE)
	)
	if from_datetime:
		query = query.where(sle.posting_datetime >= from_datetime)
	if before:
		query = query.where(get_before_condition(sle, before))
	if last:
		query = query.where(get_after_condition(sle, last))

	return query.run(as_dict=True)


def get_entry_fields(sle):
	return [sle[field] for field in get_entry_fieldnames()]


def get_entry_fieldnames():
	return [*ENTRY_FIELDS, *(dimension.fieldname for dimension in get_inventory_dimensions())]


def get_before_condition(table, point):
	condition = table.posting_datetime < point.posting_datetime
	if not point.creation:
		return (
			condition | (table.posting_datetime == point.posting_datetime) if point.inclusive else condition
		)

	same_time = table.posting_datetime == point.posting_datetime
	if not point.name:
		creation_condition = (
			table.creation <= point.creation if point.inclusive else table.creation < point.creation
		)
		return condition | (same_time & creation_condition)

	name_condition = table.name <= point.name if point.inclusive else table.name < point.name
	return condition | (
		same_time
		& ((table.creation < point.creation) | ((table.creation == point.creation) & name_condition))
	)


def get_after_condition(table, entry):
	return (table.posting_datetime > entry.posting_datetime) | (
		(table.posting_datetime == entry.posting_datetime)
		& (
			(table.creation > entry.creation)
			| ((table.creation == entry.creation) & (table.name > entry.name))
		)
	)


def fold_corrections(entries):
	corrections = get_corrections([entry.name for entry in entries])
	for entry in entries:
		apply_corrections(entry, corrections.get(entry.name, []))

	return entries


def get_effective_entries(filters, limit=None, fields=()):
	entries = frappe.get_all(
		"Stock Ledger Entry",
		filters={**filters, "correction_of": ("is", "not set")},
		fields=["name", *CORRECTED_FIELDS, *RATE_FIELDS, *fields],
		limit=limit,
	)
	return fold_corrections(entries)


def get_correction_value(name):
	sle, query = get_correction_query()
	rows = query.select(Sum(sle.stock_value_difference)).where(sle.correction_of == name).run()
	return flt(rows[0][0]) if rows else 0.0


def get_correction_query(alias=None):
	"""Correction rows by `correction_of`. MariaDB keeps the index statistics it took while every
	`correction_of` was NULL until enough rows change, and then picks a full table scan."""
	sle = frappe.qb.DocType("Stock Ledger Entry")
	if alias:
		sle = sle.as_(alias)

	query = frappe.qb.from_(sle)
	if frappe.db.db_type == "mariadb":
		query = query.force_index(CORRECTION_INDEX)

	return sle, query


def get_corrections(names):
	corrections = defaultdict(list)
	for names_to_read in create_batch(names, PAGE_SIZE):
		for row in get_correction_rows(names_to_read):
			corrections[row.correction_of].append(row)

	return corrections


def get_correction_rows(names):
	sle, query = get_correction_query()
	return (
		query.select(sle.correction_of, sle.modified, *CORRECTED_FIELDS, *RATE_FIELDS)
		.where(sle.correction_of.isin(names) & (sle.is_cancelled == 0))
		.orderby(sle.modified)
		.orderby(sle.name)
		.run(as_dict=True)
	)


def apply_corrections(entry, corrections):
	entry.stored_values = {field: flt(entry.get(field)) for field in (*CORRECTED_FIELDS, *RATE_FIELDS)}
	entry.correction_count = len(corrections)
	for correction in corrections:
		for field in CORRECTED_FIELDS:
			entry[field] = flt(flt(entry.get(field)) + flt(correction.get(field)), RATE_PRECISION)

	if corrections:
		for field in RATE_FIELDS:
			entry[field] = flt(corrections[-1].get(field))

	return entry


def get_effective_values(entry):
	return {field: flt(entry.get(field)) for field in (*CORRECTED_FIELDS, *RATE_FIELDS)}


def is_counted_entry(
	entry, valuation_method, skip_serial_batch_valuation, has_dimensions, reconcile_all_flags=None
):
	if entry.voucher_type != "Stock Reconciliation" or entry.is_adjustment_entry:
		return False

	if valuation_method == "Standard Cost":
		return not entry.serial_and_batch_bundle

	if (entry.serial_no or entry.serial_and_batch_bundle) and not skip_serial_batch_valuation:
		return False

	if entry.batch_no or entry.has_batch_no or has_dimensions:
		return False

	return not is_specific_serial_batch_count(entry, reconcile_all_flags)


def is_specific_serial_batch_count(entry, reconcile_all_flags=None):
	"""A reconciliation row that counts only its selected serial and batch nos, so it moves them."""
	if not entry.serial_and_batch_bundle:
		return False

	if entry.voucher_detail_no in (reconcile_all_flags or {}):
		return not reconcile_all_flags[entry.voucher_detail_no]

	return not frappe.db.get_value(
		"Stock Reconciliation Item", entry.voucher_detail_no, "reconcile_all_serial_batch", cache=True
	)


def get_reconcile_all_flags(entries):
	rows = {
		entry.voucher_detail_no
		for entry in entries
		if entry.voucher_type == "Stock Reconciliation" and entry.serial_and_batch_bundle
	}
	if not rows:
		return {}

	return dict(
		frappe.get_all(
			"Stock Reconciliation Item",
			filters={"name": ("in", list(rows))},
			fields=["name", "reconcile_all_serial_batch"],
			as_list=True,
		)
	)


def is_count_without_qty_change(entry):
	"""A Stock Reconciliation entry posted before entries carried their qty change, whose counted qty
	sets the balance. The reset of an Adjustment Entry moves stock, it does not set a balance."""
	return (
		entry.voucher_type == "Stock Reconciliation"
		and not entry.get("is_adjustment_entry")
		and not flt(entry.actual_qty)
	)


class LedgerReplay:
	def __init__(self, item_code, warehouse, opening=None, valuation_method=None, company=None):
		self.company = company or frappe.get_cached_value("Warehouse", warehouse, "company")
		self.valuation_method = valuation_method or get_valuation_method(item_code, self.company)
		self.skip_serial_batch_valuation = is_serial_no_wise_valuation_disabled(item_code)
		self.has_batch_no = frappe.get_cached_value("Item", item_code, "has_batch_no")
		self.flt_precision = get_float_precision()
		self.currency_precision = get_field_precision(
			frappe.get_meta("Stock Ledger Entry").get_field("stock_value")
		)
		self.dimensions = [dimension.fieldname for dimension in get_inventory_dimensions()]
		self.balance = copy.deepcopy(opening) if opening else get_empty_balance()
		self.balance.queue = self.balance.queue or []
		self.return_vouchers = set()
		self.bundle_queues = {}
		self.reconcile_all_flags = {}

	def apply_all(self, entries):
		self.prefetch(entries)
		for entry in entries:
			self.apply(entry)

	def prefetch(self, entries):
		self.return_vouchers |= get_return_vouchers(entries)
		self.reconcile_all_flags.update(get_reconcile_all_flags(entries))
		if self.has_batch_no and self.valuation_method in QUEUE_VALUATIONS:
			self.bundle_queues.update(get_bundle_queues(entries))

	def apply(self, entry):
		if self.is_counted(entry):
			self.reset(entry)
		else:
			self.move(entry)

		self.balance.value = flt(self.balance.value, self.currency_precision)

		self.balance.posting_datetime = entry.posting_datetime
		return self.balance

	def is_counted(self, entry):
		return is_counted_entry(
			entry,
			self.valuation_method,
			self.skip_serial_batch_valuation,
			self.has_dimensions(entry),
			self.reconcile_all_flags,
		)

	def is_bundle_valued(self, entry):
		return bool(entry.serial_and_batch_bundle and not self.skip_serial_batch_valuation)

	def has_dimensions(self, entry):
		return any(entry.get(fieldname) for fieldname in self.dimensions)

	def reset(self, entry):
		qty, rate = flt(entry.qty_after_transaction, self.flt_precision), flt(entry.valuation_rate)
		self.balance.update(qty=qty, rate=rate, value=flt(qty * rate, self.currency_precision))
		if self.valuation_method != "Moving Average":
			self.balance.queue = [[qty, rate]]

	def move(self, entry):
		previous_qty = self.balance.qty
		actual_qty = flt(entry.actual_qty)
		self.balance.qty = round_off_if_near_zero(flt(previous_qty + actual_qty, self.flt_precision))
		self.balance.value = flt(self.balance.value) + flt(entry.stock_value_difference)
		if self.is_bundle_valued(entry):
			self.move_bundle(entry)
		elif self.valuation_method in QUEUE_VALUATIONS and not self.is_legacy_entry(entry):
			self.move_queue(entry)
		else:
			self.move_average(entry, previous_qty)

	def is_legacy_entry(self, entry):
		if self.skip_serial_batch_valuation:
			return False

		if entry.serial_no:
			return True

		return bool(
			entry.batch_no
			and frappe.db.get_value("Batch", entry.batch_no, "use_batchwise_valuation", cache=True)
		)

	def move_bundle(self, entry):
		if entry.serial_and_batch_bundle in self.bundle_queues:
			self.balance.queue = copy.deepcopy(self.bundle_queues[entry.serial_and_batch_bundle])

		if flt(self.balance.qty, self.flt_precision):
			self.balance.rate = self.balance.value / self.balance.qty

	def move_average(self, entry, previous_qty):
		qty = self.balance.qty
		if flt(qty, self.flt_precision):
			self.balance.rate = flt(flt(self.balance.value, self.currency_precision) / qty, RATE_PRECISION)
		elif flt(entry.actual_qty) > 0 and previous_qty <= 0:
			self.balance.rate = flt(entry.incoming_rate)
		elif flt(entry.actual_qty) < 0 and flt(entry.outgoing_rate):
			self.balance.rate = flt(entry.outgoing_rate)

		if self.valuation_method == "Standard Cost":
			self.balance.queue = [[qty, self.balance.rate]]

	def move_queue(self, entry):
		actual_qty = flt(entry.actual_qty)
		queue = QUEUE_VALUATIONS[self.valuation_method](copy.deepcopy(self.balance.queue))
		if actual_qty > 0:
			queue.add_stock(qty=actual_qty, rate=flt(entry.incoming_rate))
		else:
			queue.remove_stock(
				qty=abs(actual_qty),
				outgoing_rate=flt(entry.outgoing_rate),
				rate_generator=lambda: self.get_entry_rate(entry),
				is_return_purchase_entry=self.is_return_purchase_entry(entry),
			)

		self.balance.queue = queue.state
		if not self.balance.queue:
			self.balance.queue.append(
				[0, flt(entry.incoming_rate) or flt(entry.outgoing_rate) or self.balance.rate]
			)

		queue_qty, queue_value = queue.get_total_stock_and_value()
		if flt(queue_qty, self.flt_precision):
			self.balance.rate = queue_value / queue_qty

	def get_entry_rate(self, entry):
		if not flt(entry.actual_qty):
			return self.balance.rate

		return abs(flt(entry.stock_value_difference) / flt(entry.actual_qty))

	def is_return_purchase_entry(self, entry):
		if self.skip_serial_batch_valuation:
			return False

		return (entry.voucher_type, entry.voucher_no) in self.return_vouchers


def get_return_vouchers(entries):
	vouchers = defaultdict(set)
	for entry in entries:
		if entry.voucher_type in RETURN_VOUCHER_TYPES and flt(entry.actual_qty) < 0:
			vouchers[entry.voucher_type].add(entry.voucher_no)

	return {
		(voucher_type, name)
		for voucher_type, names in vouchers.items()
		for name in frappe.get_all(
			voucher_type, filters={"name": ("in", list(names)), "is_return": 1}, pluck="name"
		)
	}


def get_bundle_queues(entries):
	bundles = [entry.serial_and_batch_bundle for entry in entries if entry.serial_and_batch_bundle]
	if not bundles:
		return {}

	table = frappe.qb.DocType("Serial and Batch Entry")
	rows = (
		frappe.qb.from_(table)
		.select(table.parent, table.stock_queue)
		.where(table.parent.isin(bundles) & table.stock_queue.isnotnull() & (table.stock_queue != ""))
		.orderby(table.idx)
		.run(as_dict=True)
	)
	return {row.parent: json.loads(row.stock_queue) or [] for row in rows}


def get_entries_with_balance(entries):
	for entry in fold_corrections(entries):
		balance = get_balance(entry.item_code, entry.warehouse, get_point_after(entry), from_ledger=True)
		entry.update(get_running_fields(balance))

	return entries


def get_running_fields(balance):
	return {
		"qty_after_transaction": flt(balance.qty),
		"valuation_rate": flt(balance.rate, RATE_PRECISION),
		"stock_value": get_held_value(balance),
		"stock_queue": json.dumps(balance.queue or []),
	}


def get_entry_balance(entry):
	queue = entry.get("stock_queue") or []
	if isinstance(queue, str):
		queue = json.loads(queue) or []

	return frappe._dict(
		qty=flt(entry.get("qty_after_transaction")),
		value=flt(entry.get("stock_value")),
		rate=flt(entry.get("valuation_rate")),
		queue=copy.deepcopy(queue),
		posting_datetime=entry.get("posting_datetime"),
	)


def get_running_entry(balance, entry=None):
	posting_datetime = get_datetime(balance.posting_datetime) if balance.posting_datetime else None
	return frappe._dict(
		entry or {},
		qty_after_transaction=flt(balance.qty),
		valuation_rate=flt(balance.rate),
		stock_value=get_held_value(balance),
		stock_queue=json.dumps(balance.queue or []),
		posting_datetime=(entry or {}).get("posting_datetime") or posting_datetime,
	)


def get_held_value(balance):
	return flt(balance.value) if flt(balance.qty, get_float_precision()) else 0.0
