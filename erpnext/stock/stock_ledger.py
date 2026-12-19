# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import copy
import gc
import gzip
import json
import os
from collections import deque
from contextlib import ExitStack
from datetime import datetime
from heapq import heappop, heappush, nsmallest
from itertools import count

import frappe
from frappe import _, bold, scrub
from frappe.model.meta import get_field_precision
from frappe.query_builder import Case, Order
from frappe.query_builder.functions import Coalesce, CombineDatetime, Concat, Lower, NullIf, Sum
from frappe.utils import (
	cint,
	flt,
	format_date,
	get_datetime,
	get_link_to_form,
	getdate,
	now,
	nowdate,
	nowtime,
	parse_json,
)

import erpnext
from erpnext.stock.doctype.bin.bin import update_bin_columns, update_qty_from_sle
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.doctype.repost_affected_voucher.repost_affected_voucher import (
	get_affected_vouchers,
	save_affected_vouchers,
)
from erpnext.stock.doctype.serial_and_batch_bundle.services.valuation import save_entry_rates
from erpnext.stock.doctype.stock_entry.services.carried_cost import CarriedCost, get_carrying_entries
from erpnext.stock.period_balance import get_period_start, is_period_balance_maintained
from erpnext.stock.period_balance.batch_balance import batch_period_reads_paused
from erpnext.stock.period_balance.posting import refresh_walked_periods
from erpnext.stock.repost_voucher_rates import StaleVoucherRates
from erpnext.stock.utils import (
	_get_stock_balance,
	get_combine_datetime,
	get_float_precision,
	get_incoming_outgoing_rate_for_cancel,
	get_or_make_bin,
	get_serial_nos_data,
	get_valuation_method,
	is_serial_no_wise_valuation_disabled,
)
from erpnext.stock.valuation import FIFOValuation, LIFOValuation, round_off_if_near_zero

# Number of stock ledger entries whose full row is loaded in memory at a time while
# reposting. The reposting queue itself only holds the identity/sort keys of the
# entries so that a repost spanning millions of entries does not blow up the worker.
REPOST_SLE_BATCH_SIZE = 500
REPOST_QUEUE_PAGE_SIZE = 10000
REPOST_WALK_LOCK_TIMEOUT = 60

# How many of the most recent messages to keep when trimming `frappe.local.message_log`
# during a repost. The failure handler in Repost Item Valuation reads the tail of this
# log to build the error log, so the recent entries have to survive.
REPOST_MESSAGE_LOG_LIMIT = 50

# Columns needed to queue and sort an entry for reposting. The remaining columns are
# fetched in batches of REPOST_SLE_BATCH_SIZE just before the entry is processed.
REPOST_SLE_QUEUE_FIELDS = (
	"name",
	"item_code",
	"warehouse",
	"posting_date",
	"posting_time",
	"posting_datetime",
	"creation",
)

BALANCE_FIELDS = ("qty_after_transaction", "valuation_rate", "stock_value", "stock_queue")
VALUATION_FIELDS = (
	"incoming_rate",
	"outgoing_rate",
	"valuation_rate",
	"qty_after_transaction",
	"stock_value",
	"stock_value_difference",
)
STORED_RATE_PRECISION = 9
OPEN_REPOST_STATUSES = ("Queued", "In Progress", "Failed")
LINKED_RATE_VOUCHER_TYPES = (
	"Delivery Note",
	"Sales Invoice",
	"Purchase Receipt",
	"Purchase Invoice",
	"Subcontracting Receipt",
)


class NegativeStockError(frappe.ValidationError):
	pass


class RepostQueue:
	"""Stock ledger entries waiting to be reposted, popped in posting order.

	Entries with the same posting datetime and creation pop in the order they were added.
	"""

	def __init__(self, sles=None):
		self._heap = []
		self._counter = count()
		self.extend(sles or [])

	def extend(self, sles, pages=None):
		for sle in sles:
			key = (get_datetime(sle.posting_datetime), get_datetime(sle.creation), next(self._counter))
			heappush(self._heap, (*key, sle, pages))

	def add_pages(self, pages):
		self.extend(pages.get_next_page(), pages)

	def popleft(self):
		*_, sle, pages = heappop(self._heap)
		if pages and pages.is_last_loaded(sle):
			self.add_pages(pages)

		return sle

	def first(self):
		return self._heap[0][-2]

	def peek(self, n):
		return [entry[-2] for entry in nsmallest(n, self._heap)]

	def __len__(self):
		return len(self._heap)


class LaterEntryPages:
	def __init__(self, kwargs):
		self.item_code = kwargs.get("item_code")
		self.warehouse = kwargs.get("warehouse")
		self.posting_datetime = get_start_datetime(kwargs)
		kwargs.setdefault("posting_datetime", self.posting_datetime)
		self.last = None
		self.is_exhausted = False

	def get_next_page(self):
		if self.is_exhausted:
			return []

		rows = self.get_query().run(as_dict=True)
		self.is_exhausted = len(rows) < REPOST_QUEUE_PAGE_SIZE
		self.last = rows[-1] if rows else None
		return rows

	def is_last_loaded(self, sle):
		return not self.is_exhausted and sle is self.last

	def get_query(self):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		query = (
			frappe.qb.from_(sle)
			.select(*REPOST_SLE_QUEUE_FIELDS, sle.posting_datetime.as_("timestamp"))
			.where(
				(sle.item_code == self.item_code)
				& (sle.warehouse == self.warehouse)
				& (sle.is_cancelled == 0)
				& (sle.posting_datetime >= self.posting_datetime)
			)
			.orderby(sle.posting_datetime)
			.orderby(sle.creation)
			.orderby(sle.name)
			.limit(REPOST_QUEUE_PAGE_SIZE)
		)
		if self.last:
			query = query.where(get_after_entry_condition(sle, self.last))

		return query


def get_start_datetime(kwargs):
	if kwargs.get("posting_datetime"):
		return kwargs.get("posting_datetime")

	if not kwargs.get("posting_date"):
		return "1900-01-01 00:00:00"

	return get_combine_datetime(kwargs.get("posting_date"), kwargs.get("posting_time") or "00:00:00")


class SerialNoExistsInFutureTransaction(frappe.ValidationError):
	pass


def validate_standard_cost_posting_date(sl_entries):
	"""R2: a Standard Cost item's stock transaction cannot be dated before the latest Item
	Standard Cost effective date. A backdated entry would slip in behind the standard-rate
	revaluation, making its on-hand snapshot stale and forcing a repost — which Standard Cost
	deliberately avoids. Enforced here so every stock voucher is covered uniformly."""
	checked = {}
	for sle in sl_entries:
		item_code, company = sle.get("item_code"), sle.get("company")
		if not item_code or not company or not sle.get("posting_date"):
			continue

		if (item_code, company) not in checked:
			checked[(item_code, company)] = get_standard_cost_boundary(item_code, company)

		boundary = checked[(item_code, company)]
		if not boundary or sle.get("voucher_no") == boundary.revaluation_entry:
			continue

		if is_before_standard_cost_boundary(sle, boundary):
			throw_standard_cost_backdated_error(item_code, sle.get("posting_date"), boundary)


def is_before_standard_cost_boundary(sle, boundary):
	posting_datetime = get_combine_datetime(sle.get("posting_date"), sle.get("posting_time"))
	if posting_datetime != boundary.posting_datetime:
		return posting_datetime < boundary.posting_datetime

	if not sle.get("is_cancelled") or not boundary.get("creation"):
		return False

	original_creation = frappe.db.get_value(
		"Stock Ledger Entry",
		{
			"voucher_type": sle.get("voucher_type"),
			"voucher_no": sle.get("voucher_no"),
			"voucher_detail_no": sle.get("voucher_detail_no"),
			"is_cancelled": 0,
		},
		"creation",
	)
	return bool(original_creation) and get_datetime(original_creation) < get_datetime(boundary.creation)


def get_standard_cost_boundary(item_code, company):
	if get_valuation_method(item_code, company) != "Standard Cost":
		return None

	latest_isc = frappe.db.get_value(
		"Item Standard Cost",
		{"item_code": item_code, "company": company, "docstatus": 1},
		["name", "effective_date", "revaluation_entry"],
		order_by="effective_date desc",
		as_dict=True,
	)
	if not latest_isc:
		return None

	latest_isc.posting_datetime = get_datetime(latest_isc.effective_date)
	if latest_isc.revaluation_entry:
		posting_date, posting_time, creation = frappe.db.get_value(
			"Stock Reconciliation", latest_isc.revaluation_entry, ["posting_date", "posting_time", "creation"]
		)
		latest_isc.posting_datetime = get_combine_datetime(posting_date, posting_time)
		latest_isc.creation = creation

	return latest_isc


def throw_standard_cost_backdated_error(item_code, posting_date, latest_isc):
	effective_date = frappe.bold(frappe.format(latest_isc.effective_date, "Date"))
	frappe.throw(
		_(
			"Cannot post Standard Cost item {0} on {1}: it is before {2}, the effective date of its latest Standard Valuation Rate {3}."
		).format(
			get_link_to_form("Item", item_code),
			frappe.bold(frappe.format(posting_date, "Date")),
			effective_date,
			get_link_to_form("Item Standard Cost", latest_isc.name),
		)
		+ "<br><br>"
		+ _("Post this entry after the revaluation on {0}.").format(effective_date),
		title=_("Backdated Entry Not Allowed"),
	)


def validate_stock_frozen_by_closing_entry(sl_entries):
	from erpnext.stock.doctype.stock_closing_entry.stock_closing_entry import (
		get_closing_entry_for_closed_period,
	)

	company = sl_entries[0].get("company")
	if not company:
		company = frappe.get_cached_value("Warehouse", sl_entries[0].get("warehouse"), "company")

	closing_entry = get_closing_entry_for_closed_period(company)
	if not closing_entry:
		return

	for sle in sl_entries:
		if sle.get("posting_date") and getdate(sle.get("posting_date")) <= getdate(closing_entry.to_date):
			frappe.throw(
				_(
					"Stock transactions dated on or before {0} are frozen because the period is closed and the Stock Closing Entry {1} has been generated. To make changes, cancel the Period Closing Voucher first."
				).format(
					frappe.bold(format_date(closing_entry.to_date)),
					get_link_to_form("Stock Closing Entry", closing_entry.name),
				),
				title=_("Stock Frozen"),
			)


def mark_stock_closing_outdated(sl_entries):
	from erpnext.stock.doctype.stock_closing_entry.stock_closing_entry import (
		has_closing_entry_to_coordinate,
		lock_company_for_closing,
		mark_closing_entries_outdated,
	)

	company = sl_entries[0].get("company")
	if not company:
		company = frappe.get_cached_value("Warehouse", sl_entries[0].get("warehouse"), "company")

	posting_dates = [getdate(sle.get("posting_date")) for sle in sl_entries if sle.get("posting_date")]
	if not posting_dates:
		return

	if has_closing_entry_to_coordinate(company, min(posting_dates)):
		lock_company_for_closing(company)

	mark_closing_entries_outdated(company, min(posting_dates))


def make_sl_entries(
	sl_entries, allow_negative_stock=False, via_landed_cost_voucher=False, defer_dimension_checks=False
):
	"""Create SL entries from SL entry dicts

	args:
	        - allow_negative_stock: disable negative stock valiations if true
	        - via_landed_cost_voucher: landed cost voucher cancels and reposts
	        entries of purchase document. This flag is used to identify if
	        cancellation and repost is happening via landed cost voucher, in
	        such cases certain validations need to be ignored (like negative
	                        stock)
	"""
	from erpnext.controllers.stock_controller import (
		future_sle_exists,
		invalidate_future_sle_cache,
		set_no_future_sle,
	)
	from erpnext.stock.bin_state import BinStatePosting
	from erpnext.stock.bulk_ledger_posting import can_insert_in_bulk, insert_ledger_entries_in_bulk

	if sl_entries:
		validate_stock_frozen_by_closing_entry(sl_entries)
		mark_stock_closing_outdated(sl_entries)

		cancelled = sl_entries[0].get("is_cancelled")
		validate_standard_cost_posting_date(sl_entries)
		if cancelled:
			validate_cancellation(sl_entries)
			set_as_cancel(sl_entries[0].get("voucher_type"), sl_entries[0].get("voucher_no"))

		args = get_args_for_future_sle(sl_entries[0])
		invalidate_future_sle_cache(args.voucher_type, args.voucher_no)
		bin_state = BinStatePosting(sl_entries, cancelled, via_landed_cost_voucher)
		if bin_state.covers_voucher:
			set_no_future_sle(args.voucher_type, args.voucher_no)
			has_future_entries = False
		else:
			has_future_entries = future_sle_exists(args, sl_entries)

		if can_insert_in_bulk(sl_entries, cancelled, via_landed_cost_voucher, has_future_entries):
			insert_ledger_entries_in_bulk(sl_entries, allow_negative_stock, defer_dimension_checks, bin_state)
			invalidate_future_sle_cache(args.voucher_type, args.voucher_no)
			return bin_state.covers_voucher

		sle_docs = []
		for sle in sl_entries:
			if cancelled:
				sle["actual_qty"] = -flt(sle.get("actual_qty"))

				if sle["actual_qty"] < 0 and not sle.get("outgoing_rate"):
					sle["outgoing_rate"] = get_incoming_outgoing_rate_for_cancel(
						sle.item_code, sle.voucher_type, sle.voucher_no, sle.voucher_detail_no
					)
					sle["incoming_rate"] = 0.0

				if sle["actual_qty"] > 0 and not sle.get("incoming_rate"):
					sle["incoming_rate"] = get_incoming_outgoing_rate_for_cancel(
						sle.item_code, sle.voucher_type, sle.voucher_no, sle.voucher_detail_no
					)
					sle["outgoing_rate"] = 0.0

			if not (sle.get("actual_qty") or sle.get("voucher_type") == "Stock Reconciliation"):
				continue

			sle_doc = make_entry(
				sle, allow_negative_stock, via_landed_cost_voucher, defer_future_dimension_check=True
			)
			sle_docs.append(sle_doc)
			args = sle_doc.as_dict()
			args["posting_datetime"] = get_combine_datetime(args.posting_date, args.posting_time)

			if sle.get("voucher_type") == "Stock Reconciliation":
				# preserve previous_qty_after_transaction for qty reposting
				args.previous_qty_after_transaction = sle.get("previous_qty_after_transaction")

			is_stock_item = frappe.get_cached_value("Item", args.get("item_code"), "is_stock_item")
			if is_stock_item:
				bin_name = get_or_make_bin(args.get("item_code"), args.get("warehouse"))
				args.reserved_stock = flt(frappe.db.get_value("Bin", bin_name, "reserved_stock"))
				args.bin_state = bin_state
				if cancelled:
					args.cancelled_entry = get_cancelled_entry(sle)

				repost_current_voucher(
					args, allow_negative_stock, via_landed_cost_voucher, cancelled=cancelled
				)
				update_qty_from_sle(bin_name, args)
			else:
				frappe.msgprint(
					_("Item {0} ignored since it is not a stock item").format(args.get("item_code"))
				)

		validate_future_dimension_balances(sle_docs, defer=defer_dimension_checks)

		invalidate_future_sle_cache(sl_entries[0].get("voucher_type"), sl_entries[0].get("voucher_no"))
		return bin_state.covers_voucher


def get_cancelled_entry(sle):
	rate = flt(sle.get("incoming_rate")) if flt(sle.get("actual_qty")) > 0 else flt(sle.get("outgoing_rate"))
	return frappe._dict(
		actual_qty=flt(sle.get("actual_qty")),
		incoming_rate=flt(sle.get("incoming_rate")),
		stock_value_difference=flt(sle.get("actual_qty")) * rate,
	)


def validate_future_dimension_balances(sle_docs, defer=False):
	if not sle_docs:
		return

	voucher_type, voucher_no = sle_docs[0].voucher_type, sle_docs[0].voucher_no
	get_pending_dimension_checks().setdefault((voucher_type, voucher_no), []).extend(sle_docs)
	if not defer:
		run_pending_dimension_checks(voucher_type, voucher_no)


def run_pending_dimension_checks(voucher_type, voucher_no):
	for sle_doc in get_pending_dimension_checks().pop((voucher_type, voucher_no), []):
		sle_doc.validate_future_dimension_balance_after_voucher()


def get_pending_dimension_checks():
	if not getattr(frappe.local, "pending_dimension_checks", None):
		frappe.local.pending_dimension_checks = {}

	return frappe.local.pending_dimension_checks


def repost_current_voucher(args, allow_negative_stock=False, via_landed_cost_voucher=False, cancelled=False):
	if args.get("actual_qty") or args.get("voucher_type") == "Stock Reconciliation":
		if not args.get("posting_date"):
			args["posting_date"] = nowdate()

		entries = None
		if not (args.get("is_cancelled") and via_landed_cost_voucher):
			# Reposts only current voucher SL Entries
			# Updates valuation rate, stock value, stock queue for current transaction
			entries = update_entries_after(
				{
					"item_code": args.get("item_code"),
					"warehouse": args.get("warehouse"),
					"posting_date": args.get("posting_date"),
					"posting_time": args.get("posting_time"),
					"voucher_type": args.get("voucher_type"),
					"voucher_no": args.get("voucher_no"),
					"sle_id": args.get("name"),
					"creation": args.get("creation"),
					"reserved_stock": args.get("reserved_stock"),
					"cancelled": cancelled,
					"bin_state": args.get("bin_state"),
					"cancelled_entry": args.get("cancelled_entry"),
				},
				allow_negative_stock=allow_negative_stock,
				via_landed_cost_voucher=via_landed_cost_voucher,
			)

		bin_state = args.get("bin_state")
		shift = None
		if bin_state and bin_state.is_used_for(args.item_code, args.warehouse):
			validate_negative_qty_in_future_sle(args, allow_negative_stock, negative_sle=[])
		else:
			# update qty in future sle and Validate negative qty
			# For LCV: update future balances with -ve LCV SLE, which will be balanced by +ve LCV SLE
			shift = update_qty_in_future_sle(args, allow_negative_stock)

		update_current_voucher_periods(args, entries, shift, via_landed_cost_voucher)


def update_current_voucher_periods(args, entries, shift, via_landed_cost_voucher):
	from erpnext.controllers.stock_controller import future_sle_exists
	from erpnext.stock.period_balance.posting import update_period_balances

	if not is_period_balance_maintained():
		return

	has_future_entries = entries.has_future_entries if entries else future_sle_exists(args)
	update_period_balances(
		args,
		entries.prev_sle_dict.get((args.item_code, args.warehouse)) if entries else None,
		shift,
		is_back_dated=bool(has_future_entries or (shift and shift.has_later_entries)),
		rebuild=bool(args.get("is_cancelled") or via_landed_cost_voucher),
	)


def get_args_for_future_sle(row):
	return frappe._dict(
		{
			"voucher_type": row.get("voucher_type"),
			"voucher_no": row.get("voucher_no"),
			"posting_date": row.get("posting_date"),
			"posting_time": row.get("posting_time"),
		}
	)


def validate_cancellation(kargs):
	if kargs[0].get("is_cancelled"):
		repost_entry = frappe.db.get_value(
			"Repost Item Valuation",
			{
				"voucher_type": kargs[0].voucher_type,
				"voucher_no": kargs[0].voucher_no,
				"docstatus": 1,
				"recreate_stock_ledgers": 0,
			},
			["name", "status"],
			as_dict=1,
		)

		if repost_entry:
			if repost_entry.status == "In Progress":
				frappe.throw(
					_(
						"Cannot cancel the transaction. Reposting of item valuation on submission is not completed yet."
					)
				)
			if repost_entry.status == "Queued":
				doc = frappe.get_doc("Repost Item Valuation", repost_entry.name)
				doc.status = "Skipped"
				doc.flags.ignore_permissions = True
				doc.cancel()


def set_as_cancel(voucher_type, voucher_no):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	(
		frappe.qb.update(sle)
		.set(sle.is_cancelled, 1)
		.set(sle.modified, now())
		.set(sle.modified_by, frappe.session.user)
		.where((sle.voucher_type == voucher_type) & (sle.voucher_no == voucher_no) & (sle.is_cancelled == 0))
	).run()


def make_entry(
	args, allow_negative_stock=False, via_landed_cost_voucher=False, defer_future_dimension_check=False
):
	args["doctype"] = "Stock Ledger Entry"
	sle = frappe.get_doc(args)
	sle.flags.ignore_permissions = 1
	sle.flags.defer_future_dimension_check = defer_future_dimension_check
	sle.allow_negative_stock = allow_negative_stock
	sle.via_landed_cost_voucher = via_landed_cost_voucher
	if args.get("is_cancelled"):
		sle.flags.ignore_links = True
	sle.submit()

	# Added to handle the case when the stock ledger entry is created from the repostig
	if args.get("creation_time") and args.get("voucher_type") == "Stock Reconciliation":
		sle.db_set("creation", args.get("creation_time"))

	return sle


def repost_future_sle(
	items_to_be_repost=None,
	voucher_type=None,
	voucher_no=None,
	allow_negative_stock=None,
	via_landed_cost_voucher=False,
	doc=None,
	allow_zero_rate=False,
):
	reposting_data = {}
	if not items_to_be_repost:
		items_to_be_repost = get_items_to_be_repost(
			voucher_type=voucher_type, voucher_no=voucher_no, doc=doc, reposting_data=reposting_data
		)

	if doc and doc.reposting_data_file:
		reposting_data = get_reposting_data(doc.reposting_data_file)

	repost_affected_transaction = get_affected_transactions(doc, reposting_data) or set()
	if doc:
		doc.flags.saved_affected_vouchers = set(repost_affected_transaction)
	resume_item_wh_wise_last_posted_sle = (
		get_item_wh_wise_last_posted_sle_from_reposting_data(doc, reposting_data) or {}
	)
	item_wh_first_reposted = get_item_wh_first_reposted_from_reposting_data(doc, reposting_data) or {}
	item_wh_reposted_till = get_item_wh_reposted_till_from_reposting_data(doc, reposting_data)
	if not items_to_be_repost:
		return

	is_merged = is_merged_repost(doc, items_to_be_repost)
	pending_item_wh = get_pending_item_wh(reposting_data, items_to_be_repost) if is_merged else []

	index = get_current_index(doc) or 0
	while index < len(items_to_be_repost):
		validate_item_warehouse(items_to_be_repost[index])

		item_code = items_to_be_repost[index].get("item_code")
		warehouse = items_to_be_repost[index].get("warehouse")
		obj = update_entries_after(
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"posting_date": items_to_be_repost[index].get("posting_date"),
				"posting_time": items_to_be_repost[index].get("posting_time"),
				"creation": items_to_be_repost[index].get("creation"),
				"current_idx": index,
				"items_to_be_repost": items_to_be_repost,
				"repost_doc": doc,
				"repost_affected_transaction": repost_affected_transaction,
				"item_wh_wise_last_posted_sle": resume_item_wh_wise_last_posted_sle,
				"item_wh_first_reposted": item_wh_first_reposted,
				"item_wh_reposted_till": item_wh_reposted_till,
				"pending_item_wh": pending_item_wh,
			},
			allow_zero_rate=allow_zero_rate,
			allow_negative_stock=allow_negative_stock,
			via_landed_cost_voucher=via_landed_cost_voucher,
		)

		index = len(items_to_be_repost) if is_merged else index + 1

		resume_item_wh_wise_last_posted_sle = {}
		repost_affected_transaction.update(obj.repost_affected_transaction)
		item_wh_first_reposted = obj.item_wh_first_reposted
		item_wh_reposted_till = obj.item_wh_reposted_till
		skip_reposts_covered_by_dependant_repost(doc, obj.reposted_dependant_item_wh, item_wh_reposted_till)
		update_args_in_repost_item_valuation(
			doc,
			index,
			items_to_be_repost,
			repost_affected_transaction,
			item_wh_first_reposted=item_wh_first_reposted,
			item_wh_reposted_till=item_wh_reposted_till,
		)


def is_merged_repost(doc, items_to_be_repost):
	"""An Item and Warehouse repost carrying other queued reposts walks all of them in one pass."""
	return bool(doc and doc.based_on == "Item and Warehouse" and len(items_to_be_repost) > 1)


def get_pending_item_wh(reposting_data, items_to_be_repost):
	if reposting_data and "pending_item_wh" in reposting_data:
		return [frappe._dict(row) for row in reposting_data.pending_item_wh]

	return [frappe._dict(row) for row in items_to_be_repost[1:]]


def skip_reposts_covered_by_dependant_repost(doc, reposted_dependant_item_wh, item_wh_reposted_till=None):
	"""Skip queued reposts that a Manufacture/Repack dependant repost has already covered.

	While reposting a raw material, the finished goods produced from it are reposted as
	dependants, from the posting datetime of the manufacture entry to the end of their
	ledger, or to the entry where the repost stopped them. A separate repost queued for
	the same finished good and warehouse inside that range therefore has nothing left to
	do, so it is marked as Skipped instead of walking the same entries again.

	Only `Item and Warehouse` reposts are skipped. A `Transaction` repost covers several
	item-warehouse combinations, so covering one of them says nothing about the rest.
	"""
	if not doc or not reposted_dependant_item_wh:
		return

	riv = frappe.qb.DocType("Repost Item Valuation")

	for (item_code, warehouse), posting_datetime in reposted_dependant_item_wh.items():
		if not posting_datetime:
			continue

		query = (
			frappe.qb.update(riv)
			.set(riv.status, "Skipped")
			.where(
				(riv.item_code == item_code)
				& (riv.warehouse == warehouse)
				& (riv.name != doc.name)
				& (riv.docstatus == 1)
				& (riv.status == "Queued")
				& (riv.based_on == "Item and Warehouse")
				& (CombineDatetime(riv.posting_date, riv.posting_time) >= posting_datetime)
				& (riv.creation <= doc.get_repost_started_at())
			)
		)

		if reposted_till := (item_wh_reposted_till or {}).get((item_code, warehouse)):
			query = query.where(get_reposted_till_condition(riv, reposted_till))

		query.run()


def get_reposted_till_condition(riv, reposted_till):
	return (riv.skip_unchanged_entries == 1) & (
		CombineDatetime(riv.posting_date, riv.posting_time) < get_datetime(reposted_till)
	)


def is_covered_till(repost, repost_datetime, reposted_till):
	if not reposted_till:
		return True

	return bool(repost.skip_unchanged_entries) and get_datetime(repost_datetime) < get_datetime(reposted_till)


def release_reposting_memory():
	"""Drop process local caches that keep growing over a long running repost.

	`frappe.get_cached_doc`/`get_cached_value` mirror every fetched document in
	`frappe.local.cache`, which is never evicted within a job. A repost touching
	thousands of distinct Stock Entries, Purchase Receipts or Serial and Batch Bundles
	therefore retains all of those documents until the worker exits. Everything dropped
	here is still in redis, so it is only re-fetched on demand.
	"""
	local_cache = getattr(frappe.local, "cache", None)
	if isinstance(local_cache, dict):
		for key in [key for key in local_cache if b"|document_cache::" in frappe.safe_encode(key)]:
			local_cache.pop(key, None)

	# msgprint during reposting (eg. negative stock warnings) accumulates here and is
	# never trimmed. Keep the most recent messages so that a failure later in the repost
	# can still report them, and drop only the older ones.
	message_log = getattr(frappe.local, "message_log", None)
	if message_log and len(message_log) > REPOST_MESSAGE_LOG_LIMIT:
		frappe.local.message_log = message_log[-REPOST_MESSAGE_LOG_LIMIT:]

	gc.collect()


def update_args_in_repost_item_valuation(
	doc,
	index,
	items_to_be_repost,
	repost_affected_transaction,
	item_wh_wise_last_posted_sle=None,
	item_wh_first_reposted=None,
	pending_item_wh=None,
	item_wh_reposted_till=None,
):
	if not item_wh_wise_last_posted_sle:
		item_wh_wise_last_posted_sle = {}

	if not item_wh_first_reposted:
		item_wh_first_reposted = {}

	reposting_data = {
		"item_wh_wise_last_posted_sle": {str(k): v for k, v in item_wh_wise_last_posted_sle.items()} or {},
		"item_wh_first_reposted": {str(k): v for k, v in item_wh_first_reposted.items()},
		"item_wh_reposted_till": {str(k): v for k, v in (item_wh_reposted_till or {}).items()},
		"pending_item_wh": list(pending_item_wh or []),
		"repost_started_at": doc.flags.repost_started_at,
	}
	if has_affected_vouchers_in_file(doc):
		reposting_data["repost_affected_transaction"] = repost_affected_transaction
	else:
		save_new_affected_vouchers(doc, repost_affected_transaction)

	doc.reposting_data_file = write_reposting_data_file(doc, reposting_data)
	doc.flags.affected_vouchers_file = doc.reposting_data_file

	doc.db_set(
		{
			"current_index": index,
			"items_to_be_repost": frappe.as_json(items_to_be_repost),
			"total_reposting_count": len(items_to_be_repost),
			"reposting_data_file": doc.reposting_data_file,
		}
	)

	if not frappe.in_test:
		# nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- background job saves progress or failure status
		frappe.db.commit()

	frappe.publish_realtime(
		"item_reposting_progress",
		{
			"name": doc.name,
			"current_index": index,
			"total_reposting_count": len(items_to_be_repost),
		},
		doctype=doc.doctype,
		docname=doc.name,
	)


def has_affected_vouchers_in_file(doc):
	if doc.flags.has_affected_vouchers_in_file is None:
		doc.flags.has_affected_vouchers_in_file = bool(
			doc.reposting_data_file
			and "repost_affected_transaction" in get_reposting_data(doc.reposting_data_file)
		)

	return doc.flags.has_affected_vouchers_in_file


def save_new_affected_vouchers(doc, repost_affected_transaction):
	saved = get_saved_affected_vouchers(doc)
	new_vouchers = set(repost_affected_transaction) - saved
	if new_vouchers:
		save_affected_vouchers(doc.name, sorted(new_vouchers))

	doc.flags.saved_affected_vouchers = saved | new_vouchers


def get_saved_affected_vouchers(doc):
	stored_file = frappe.db.get_value(doc.doctype, doc.name, "reposting_data_file")
	if doc.flags.saved_affected_vouchers is None or stored_file != doc.flags.affected_vouchers_file:
		doc.flags.saved_affected_vouchers = get_affected_vouchers(doc.name)

	return doc.flags.saved_affected_vouchers


def get_spare_reposting_file_name(doc):
	file = frappe.qb.DocType("File")
	query = (
		frappe.qb.from_(file)
		.select(file.name)
		.where(
			(file.attached_to_doctype == doc.doctype)
			& (file.attached_to_name == doc.name)
			& (file.attached_to_field == "reposting_data_file")
		)
		.limit(1)
	)

	if doc.reposting_data_file:
		query = query.where(file.file_url != doc.reposting_data_file)

	file_names = query.run(pluck=True)
	return file_names[0] if file_names else None


def write_reposting_data_file(doc, data) -> str:
	data["checkpoint"] = frappe.generate_hash()
	compressed_content = gzip.compress(frappe.safe_encode(frappe.as_json(data)))

	file_name = get_spare_reposting_file_name(doc)
	if not file_name:
		return create_file(doc, compressed_content)

	file_doc = frappe.get_doc("File", file_name)
	if "/frappe_s3_attachment." in file_doc.file_url:
		file_doc.delete()
		return create_file(doc, compressed_content)

	# nosemgrep: frappe-semgrep-rules.rules.security.frappe-security-file-traversal -- path comes from a File document or upload
	with open(file_doc.get_full_path(), "wb") as f:
		f.write(compressed_content)
		f.flush()
		os.fsync(f.fileno())

	return file_doc.file_url


def create_file(doc, compressed_content):
	json_filename = f"{scrub(doc.doctype)}-{scrub(doc.name)}.json.gz"
	_file = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": json_filename,
			"attached_to_doctype": doc.doctype,
			"attached_to_name": doc.name,
			"attached_to_field": "reposting_data_file",
			"content": compressed_content,
			"is_private": 1,
		}
	)
	_file.save(ignore_permissions=True)

	return _file.file_url


def validate_item_warehouse(args):
	for field in ["item_code", "warehouse", "posting_date", "posting_time"]:
		if args.get(field) in [None, ""]:
			frappe.throw(_("The field {0} is required for reposting").format(frappe.unscrub(field)))


def get_items_to_be_repost(voucher_type=None, voucher_no=None, doc=None, reposting_data=None):
	if reposting_data and reposting_data.items_to_be_repost:
		return reposting_data.items_to_be_repost

	items_to_be_repost = []

	if doc and doc.items_to_be_repost:
		items_to_be_repost = json.loads(doc.items_to_be_repost)

	if not items_to_be_repost and voucher_type and voucher_no:
		items_to_be_repost = frappe.db.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": voucher_type, "voucher_no": voucher_no},
			fields=[
				"item_code",
				"warehouse",
				# aggregate the non-grouped columns (earliest row per item+warehouse) so the GROUP BY
				# is valid on Postgres; a single voucher's entries share posting_date/time per group
				{"MIN": "posting_date", "as": "posting_date"},
				{"MIN": "posting_time", "as": "posting_time"},
				{"MIN": "creation", "as": "creation"},
				{"MIN": "posting_datetime", "as": "posting_datetime"},
			],
			order_by="creation asc",
			group_by="item_code, warehouse",
		)

	return items_to_be_repost or []


def get_affected_transactions(doc, reposting_data=None) -> set[tuple[str, str]]:
	if not reposting_data and doc and doc.reposting_data_file:
		reposting_data = get_reposting_data(doc.reposting_data_file)

	affected = get_affected_vouchers(doc.name) if doc and doc.name else set()
	if reposting_data and reposting_data.repost_affected_transaction:
		affected.update(tuple(transaction) for transaction in reposting_data.repost_affected_transaction)

	return affected


def get_item_wh_wise_last_posted_sle_from_reposting_data(doc, reposting_data=None):
	if not reposting_data and doc and doc.reposting_data_file:
		reposting_data = get_reposting_data(doc.reposting_data_file)

	if reposting_data and reposting_data.item_wh_wise_last_posted_sle:
		return frappe._dict(reposting_data.item_wh_wise_last_posted_sle)

	return frappe._dict()


def get_item_wh_first_reposted_from_reposting_data(doc, reposting_data=None):
	return get_item_wh_map_from_reposting_data(doc, "item_wh_first_reposted", reposting_data)


def get_item_wh_reposted_till_from_reposting_data(doc, reposting_data=None):
	return get_item_wh_map_from_reposting_data(doc, "item_wh_reposted_till", reposting_data)


def get_item_wh_map_from_reposting_data(doc, key, reposting_data=None):
	if not reposting_data and doc and doc.reposting_data_file:
		reposting_data = get_reposting_data(doc.reposting_data_file)

	if not reposting_data or not reposting_data.get(key):
		return {}

	return {frappe.safe_eval(item_wh): value for item_wh, value in reposting_data[key].items()}


def get_reposting_data(file_path) -> dict:
	file_name = frappe.db.get_value(
		"File",
		{
			"file_url": file_path,
			"attached_to_field": "reposting_data_file",
		},
		"name",
	)

	if not file_name:
		frappe.throw(
			_(
				"The reposting data file {0} is missing. Resuming this repost without it would silently skip the affected transactions during GL reposting. Restart the repost to regenerate it."
			).format(bold(file_path))
		)

	attached_file = frappe.get_doc("File", file_name)

	content = attached_file.get_content()
	if isinstance(content, str):
		content = content.encode("utf-8")

	try:
		data = json.loads(gzip.decompress(content).decode("utf-8"))
	except Exception:
		frappe.throw(
			_(
				"The reposting data file {0} is corrupted. Resuming this repost without it would silently skip the affected transactions during GL reposting. Restart the repost to regenerate it."
			).format(bold(file_path))
		)

	return parse_json(data)


def get_saved_gl_reposting_vouchers(doc) -> list[tuple[str, str]]:
	if not doc or not doc.reposting_data_file:
		return []

	vouchers = get_reposting_data(doc.reposting_data_file).get("gl_reposting_vouchers") or []
	return [tuple(voucher) for voucher in vouchers]


def save_gl_reposting_vouchers(doc, vouchers):
	data = get_reposting_data(doc.reposting_data_file) if doc.reposting_data_file else {}
	data["gl_reposting_vouchers"] = vouchers
	doc.reposting_data_file = write_reposting_data_file(doc, data)
	doc.db_set("reposting_data_file", doc.reposting_data_file)


def get_current_index(doc=None):
	if doc and doc.current_index:
		return doc.current_index


def get_resume_point(row):
	return frappe._dict(
		{
			"item_code": row.item_code,
			"warehouse": row.warehouse,
			"posting_date": row.get("posting_date"),
			"posting_time": row.get("posting_time"),
			"posting_datetime": row.get("posting_datetime")
			or get_combine_datetime(row.posting_date, row.posting_time),
			"creation": row.get("creation"),
		}
	)


class update_entries_after:
	"""
	update valution rate and qty after transaction
	from the current time-bucket onwards

	:param args: args as dict

	        args = {
	                "item_code": "ABC",
	                "warehouse": "XYZ",
	                "posting_date": "2012-12-12",
	                "posting_time": "12:00"
	        }
	"""

	def __init__(
		self,
		args,
		allow_zero_rate=False,
		allow_negative_stock=None,
		via_landed_cost_voucher=False,
		verbose=1,
	):
		self.exceptions = {}
		self.verbose = verbose
		self.allow_zero_rate = allow_zero_rate
		self.via_landed_cost_voucher = via_landed_cost_voucher
		self.item_code = args.get("item_code")
		self.stock_ledgers_to_repost = []
		self.current_idx = args.get("current_idx", 0)
		self.repost_doc = args.get("repost_doc") or None
		self.items_to_be_repost = args.get("items_to_be_repost") or None

		self.force_negative_stock = allow_negative_stock

		self.args = frappe._dict(args)
		if self.args.sle_id:
			self.args["name"] = self.args.sle_id

		self.prev_sle_dict = frappe._dict({})
		self.company = frappe.get_cached_value("Warehouse", self.args.warehouse, "company")
		self.set_precision()
		self.set_item_settings(self.item_code)
		self.repost_affected_transaction = args.get("repost_affected_transaction") or set()

		self.new_items_found = False
		self.reposted_dependant_item_wh = {}
		self.item_wh_reposted_till = {}
		self.recalculated_stock_entries = set()
		self.reserved_stock = {}
		self.pending_sle_updates = {}
		self.stale_voucher_rates = StaleVoucherRates(self.update_outgoing_rate_on_transaction)

		self.data = frappe._dict()

		if (not self.repost_doc or not self.args.get("item_wh_wise_last_posted_sle")) and not self.args.get(
			"cancelled"
		):
			self.initialize_previous_data(self.args)

		self.build()

	def set_item_settings(self, item_code):
		"""A repost also walks the items made from this one, so settings follow each entry's item."""
		self.valuation_method = get_valuation_method(item_code, self.company)
		self.skip_serial_batch_valuation = is_serial_no_wise_valuation_disabled(item_code)
		self.allow_negative_stock = self.force_negative_stock or is_negative_stock_allowed(
			item_code=item_code
		)

	def get_reserved_stock(self, item_code, warehouse):
		if (item_code, warehouse) in self.reserved_stock:
			return self.reserved_stock[(item_code, warehouse)]

		sre = frappe.qb.DocType("Stock Reservation Entry")
		posting_datetime = get_combine_datetime(self.args.posting_date, self.args.posting_time)
		query = (
			frappe.qb.from_(sre)
			.select(
				Sum(sre.reserved_qty)
				- (Sum(sre.delivered_qty) + Sum(sre.transferred_qty) + Sum(sre.consumed_qty))
			)
			.where(
				(sre.item_code == item_code)
				& (sre.warehouse == warehouse)
				& (sre.docstatus == 1)
				& (sre.creation <= posting_datetime)
			)
		).run()

		self.reserved_stock[(item_code, warehouse)] = flt(query[0][0]) if query else 0.0
		return self.reserved_stock[(item_code, warehouse)]

	def set_precision(self):
		self.flt_precision = get_float_precision()
		self.currency_precision = get_field_precision(
			frappe.get_meta("Stock Ledger Entry").get_field("stock_value")
		)

	def initialize_previous_data(self, args):
		"""
		Get previous sl entries for current item for each related warehouse
		and assigns into self.data dict

		:Data Structure:

		self.data = {
		        warehouse1: {
		                'previus_sle': {},
		                'qty_after_transaction': 10,
		                'valuation_rate': 100,
		                'stock_value': 1000,
		                'prev_stock_value': 1000,
		                'stock_queue': '[[10, 100]]',
		                'stock_value_difference': 1000
		        }
		}

		"""
		self.data.setdefault(args.warehouse, frappe._dict())
		warehouse_dict = self.data[args.warehouse]

		if self.stock_ledgers_to_repost:
			return

		bin_state = args.get("bin_state")
		previous_sle = (
			bin_state.get_previous_entry(args) if bin_state else get_previous_sle_of_current_voucher(args)
		)
		if previous_sle:
			self.prev_sle_dict[(args.get("item_code"), args.get("warehouse"))] = previous_sle

		warehouse_dict.previous_sle = previous_sle

		for key in ("qty_after_transaction", "valuation_rate", "stock_value"):
			setattr(warehouse_dict, key, flt(previous_sle.get(key)))

		warehouse_dict.update(
			{
				"prev_stock_value": previous_sle.stock_value or 0.0,
				"stock_queue": json.loads(previous_sle.stock_queue or "[]"),
				"stock_value_difference": 0.0,
			}
		)

	def build(self):
		from erpnext.controllers.stock_controller import future_sle_exists

		if self.args.get("sle_id"):
			self.process_sle_against_current_timestamp()
			has_future_entries = self.has_future_entries = future_sle_exists(self.args)
			if not has_future_entries:
				self.update_bin()
			elif not self.via_landed_cost_voucher:
				self.update_back_dated_bin()

			if (has_future_entries or self.args.cancelled) and not self.via_landed_cost_voucher:
				self.request_bin_repost()
		else:
			with ExitStack() as self.item_wh_locks:
				self.item_wh_wise_last_posted_sle = self.get_item_wh_wise_last_posted_sle()
				item_wh_sles = self.sort_sles(self.item_wh_wise_last_posted_sle.values())
				self.initialize_reposting()
				with batch_period_reads_paused():
					self.repost_stock_ledgers(item_wh_sles)
				self.set_bin_states_from_ledger()
				refresh_walked_periods(self.walked_periods)
				self.reset_vouchers_and_idx()
				self.update_data_in_repost()

		if self.exceptions:
			self.raise_exceptions()

	def initialize_reposting(self):
		self._sles = RepostQueue()
		self.pending_item_wh = deque(
			sorted(self.args.get("pending_item_wh") or [], key=lambda d: get_datetime(d.posting_datetime))
		)
		self._sle_batch = {}
		self.distinct_sles = set()
		self.distinct_dependant_item_wh = set()
		self.reposted_dependant_item_wh = {}
		self.prev_sle_dict = frappe._dict({})
		self.walked_periods = {}
		self.is_period_balance_maintained = is_period_balance_maintained()
		self.item_wh_first_reposted = dict(self.args.get("item_wh_first_reposted") or {})
		self.item_wh_reposted_till = dict(self.args.get("item_wh_reposted_till") or {})
		self.can_skip_unchanged_entries = bool(
			self.repost_doc and self.repost_doc.get("skip_unchanged_entries")
		)
		self.walk_start = {}
		self.paused_item_wh = {}
		self.last_balance_reset = {}
		self.change_datetimes = {}
		self.next_linked_rate_entry = {}
		self.locked_item_wh = set()

	def get_item_wh_wise_last_posted_sle(self):
		if self.args and self.args.get("item_wh_wise_last_posted_sle"):
			_sles = {}
			for key, sle in self.args.get("item_wh_wise_last_posted_sle").items():
				_sles[frappe.safe_eval(key)] = frappe._dict(sle)

			return _sles

		return {
			(self.args.item_code, self.args.warehouse): frappe._dict(
				{
					"item_code": self.args.item_code,
					"warehouse": self.args.warehouse,
					"posting_datetime": get_combine_datetime(self.args.posting_date, self.args.posting_time),
					"posting_date": self.args.posting_date,
					"posting_time": self.args.posting_time,
					"creation": self.args.creation,
				}
			)
		}

	def _get_future_entries_to_repost(self, item_wh_sles):
		sles = RepostQueue()

		for sle in item_wh_sles:
			if (sle.item_code, sle.warehouse) not in self.distinct_dependant_item_wh:
				self.distinct_dependant_item_wh.add((sle.item_code, sle.warehouse))

			self.mark_walk_start(sle)
			sles.add_pages(self.get_future_entries_to_repost(sle))

		return sles

	def repost_stock_ledgers(self, item_wh_sles=None):
		self._sles = self._get_future_entries_to_repost(item_wh_sles)

		i = 0
		while self._sles or self.pending_item_wh:
			self.start_pending_item_wh()
			if not self._sles:
				continue

			queued_sle = self._sles.popleft()
			if (queued_sle.item_code, queued_sle.warehouse) not in self.distinct_dependant_item_wh:
				self.distinct_dependant_item_wh.add((queued_sle.item_code, queued_sle.warehouse))

			if queued_sle.name in self.distinct_sles or self.is_paused(queued_sle):
				continue

			i += 1
			sle = self.get_sle_to_repost(queued_sle)
			if not sle:
				# the entry was cancelled or deleted after it was queued, so it must not be
				# reposted. Cancellation queues its own repost, which picks up from there.
				frappe.logger("stock_ledger").info(
					f"Skipped {queued_sle.name} while reposting {self.item_code}, "
					"entry is no longer active"
				)
				continue

			if not self.can_defer_write(sle) or (sle.item_code, sle.warehouse) not in self.prev_sle_dict:
				self.flush_sle_updates()

			if self.reads_stale_voucher_rates(sle):
				self.stale_voucher_rates.flush()

			self.prepare_item_wh_for_entry(queued_sle)

			saved_balance = frappe._dict({field: sle.get(field) for field in BALANCE_FIELDS})
			self.repost_stock_ledger_entry(sle)
			self.mark_walked_period(sle)

			# To avoid duplicate reposting of same sle in case of multiple dependant sle
			self.distinct_sles.add(sle.name)

			if sle.dependant_sle_voucher_detail_no:
				self.include_dependant_sle_in_reposting(sle)
				self.update_item_wh_wise_last_posted_sle(sle)
			elif self.is_carried_consumption(sle):
				self.include_carrying_entries_in_reposting(sle)
				self.update_item_wh_wise_last_posted_sle(sle)

			if self.is_settled(sle, saved_balance):
				self.pause_item_wh(sle)

			if i % 2000 == 0:
				self.update_data_in_repost(len(self._sles), i)

		self.flush_sle_updates()
		self.stale_voucher_rates.flush()

	def mark_walked_period(self, sle):
		if self.is_period_balance_maintained:
			self.walked_periods.setdefault((sle.item_code, sle.warehouse), set()).add(
				get_period_start(sle.posting_datetime)
			)

	def prepare_item_wh_for_entry(self, queued_sle):
		item_wh_key = (queued_sle.item_code, queued_sle.warehouse)
		sle_datetime = queued_sle.posting_datetime or get_combine_datetime(
			queued_sle.posting_date, queued_sle.posting_time
		)
		existing_datetime = self.item_wh_first_reposted.get(item_wh_key)
		if not existing_datetime or get_datetime(sle_datetime) < get_datetime(existing_datetime):
			self.item_wh_first_reposted[item_wh_key] = sle_datetime

		if self.paused_item_wh.pop(item_wh_key, None):
			self.prev_sle_dict[item_wh_key] = get_previous_sle_of_current_voucher(
				frappe._dict(queued_sle, sle_id=queued_sle.name)
			)
		elif item_wh_key not in self.prev_sle_dict:
			self.prev_sle_dict[item_wh_key] = get_previous_sle_of_current_voucher(queued_sle)

	def mark_walk_start(self, row):
		item_wh_key = (row.item_code, row.warehouse)
		posting_datetime = get_datetime(
			row.posting_datetime or get_combine_datetime(row.posting_date, row.posting_time)
		)
		self.walk_start[item_wh_key] = max(
			posting_datetime, self.walk_start.get(item_wh_key, posting_datetime)
		)

		if self.paused_item_wh.get(item_wh_key, posting_datetime) > posting_datetime:
			self.paused_item_wh[item_wh_key] = posting_datetime
			self.item_wh_wise_last_posted_sle[item_wh_key] = get_resume_point(row)

		return item_wh_key

	def is_paused(self, queued_sle):
		resume_at = self.paused_item_wh.get((queued_sle.item_code, queued_sle.warehouse))
		return bool(resume_at) and get_datetime(queued_sle.posting_datetime) < resume_at

	def is_settled(self, sle, saved_balance):
		item_wh_key = (sle.item_code, sle.warehouse)
		posting_datetime = get_datetime(sle.posting_datetime)
		is_balance_reset = self.is_balance_reset(sle)
		if is_balance_reset:
			self.last_balance_reset[item_wh_key] = posting_datetime

		if not self.can_skip_unchanged_entries or posting_datetime <= self.walk_start.get(
			item_wh_key, posting_datetime
		):
			return False

		if is_balance_reset:
			return True

		return self.has_saved_balance(sle, saved_balance) and not self.is_ledger_shifted(
			item_wh_key, posting_datetime
		)

	def is_balance_reset(self, sle):
		if sle.voucher_type != "Stock Reconciliation" or sle.is_adjustment_entry:
			return False

		if sle.has_batch_no or sle.batch_no or sle.serial_no or self.has_inventory_dimensions(sle):
			return False

		if not sle.has_serial_no:
			return True

		return self.skip_serial_batch_valuation and not self.is_specific_serial_batch_count(sle)

	@staticmethod
	def is_specific_serial_batch_count(sle):
		"""A reconciliation row that counts only its selected serial and batch nos, not the whole warehouse."""
		return bool(sle.serial_and_batch_bundle) and not frappe.db.get_value(
			"Stock Reconciliation Item", sle.voucher_detail_no, "reconcile_all_serial_batch", cache=True
		)

	def has_saved_balance(self, sle, saved_balance):
		if sle.serial_no or (
			(sle.has_serial_no or sle.has_batch_no) and not self.skip_serial_batch_valuation
		):
			return False

		running_balance = self.prev_sle_dict.get((sle.item_code, sle.warehouse))
		if not running_balance:
			return False

		return self.get_comparable_balance(running_balance) == self.get_comparable_balance(saved_balance)

	def get_comparable_balance(self, balance):
		stock_queue = balance.stock_queue or []
		if isinstance(stock_queue, str):
			try:
				stock_queue = json.loads(stock_queue)
			except ValueError:
				return None

		return (
			flt(balance.qty_after_transaction, self.flt_precision),
			flt(balance.stock_value, self.currency_precision),
			flt(balance.valuation_rate, STORED_RATE_PRECISION),
			[[flt(value, STORED_RATE_PRECISION) for value in bucket] for bucket in stock_queue],
		)

	def is_ledger_shifted(self, item_wh_key, posting_datetime):
		changes = [change for change in self.get_change_datetimes(item_wh_key) if change <= posting_datetime]
		if not changes:
			return False

		last_reset = self.last_balance_reset.get(item_wh_key)
		return not last_reset or last_reset <= max(changes)

	def get_change_datetimes(self, item_wh_key):
		if item_wh_key not in self.change_datetimes:
			self.change_datetimes[item_wh_key] = [
				get_datetime(
					row.get("posting_datetime")
					or get_combine_datetime(row.get("posting_date"), row.get("posting_time"))
				)
				for row in self.items_to_be_repost or []
				if (row.get("item_code"), row.get("warehouse")) == item_wh_key
			] + get_open_repost_datetimes(*item_wh_key, exclude=self.repost_doc.name)

		return self.change_datetimes[item_wh_key]

	def pause_item_wh(self, sle):
		item_wh_key = (sle.item_code, sle.warehouse)
		next_entry = self.get_next_linked_rate_entry(sle)
		self.paused_item_wh[item_wh_key] = (
			get_datetime(next_entry.posting_datetime) if next_entry else datetime.max
		)
		self.prev_sle_dict.pop(item_wh_key, None)

		reposted_till = self.item_wh_reposted_till.get(item_wh_key)
		if not reposted_till or get_datetime(sle.posting_datetime) < get_datetime(reposted_till):
			self.item_wh_reposted_till[item_wh_key] = sle.posting_datetime

		if next_entry:
			self.item_wh_wise_last_posted_sle[item_wh_key] = get_resume_point(next_entry)
		else:
			self.item_wh_wise_last_posted_sle.pop(item_wh_key, None)

	def get_next_linked_rate_entry(self, sle):
		item_wh_key = (sle.item_code, sle.warehouse)
		position = (get_datetime(sle.posting_datetime), get_datetime(sle.creation))
		searched_from, next_entry = self.next_linked_rate_entry.get(item_wh_key, (None, None))
		if searched_from and searched_from <= position and (not next_entry or position < next_entry.position):
			return next_entry

		next_entry = get_next_linked_rate_entry(sle)
		if next_entry:
			next_entry.position = (
				get_datetime(next_entry.posting_datetime),
				get_datetime(next_entry.creation),
			)

		self.next_linked_rate_entry[item_wh_key] = (position, next_entry)
		return next_entry

	def start_pending_item_wh(self):
		"""Queue each pending item-warehouse once the repost reaches its posting datetime.

		One that an earlier entry already queued as a dependant is covered from that earlier point.
		"""
		started = False
		while self.pending_item_wh and (
			not self._sles
			or get_datetime(self.pending_item_wh[0].posting_datetime)
			<= get_datetime(self._sles.first().posting_datetime)
		):
			pending = self.pending_item_wh.popleft()
			item_wh_key = self.mark_walk_start(pending)
			if item_wh_key in self.distinct_dependant_item_wh:
				continue

			self.distinct_dependant_item_wh.add(item_wh_key)
			self._sles.add_pages(self.get_future_entries_to_repost(pending))
			# resume from here if a checkpoint is saved before its first entry is reposted
			self.item_wh_wise_last_posted_sle[item_wh_key] = pending
			started = True

		if started:
			# the queue order changed, the prefetched window is no longer the next batch
			self._sle_batch = {}

	def get_sle_to_repost(self, queued_sle):
		"""Return the full stock ledger entry row for a queued entry.

		Rows are fetched (and locked) REPOST_SLE_BATCH_SIZE at a time so that only a
		small window of complete entries is ever held in memory.
		"""
		if sle := self._sle_batch.pop(queued_sle.name, None):
			return sle

		names = [queued_sle.name]
		for row in self._sles.peek(REPOST_SLE_BATCH_SIZE - 1):
			if row.name not in self.distinct_sles and not self.is_paused(row):
				names.append(row.name)

		missing = [name for name in names if name not in self._sle_batch]
		self._sle_batch.update({row.name: row for row in get_sle_entries_by_names(missing)})
		self._sle_batch = {name: self._sle_batch[name] for name in names if name in self._sle_batch}

		return self._sle_batch.pop(queued_sle.name, None)

	def sort_sles(self, sles):
		return sorted(
			sles,
			key=lambda d: (
				get_datetime(d.posting_datetime),
				get_datetime(d.creation),
			),
		)

	def include_dependant_sle_in_reposting(self, sle):
		# For a Manufacture/Repack entry the consumed row points at the finished good row,
		# so the dependants picked up here are the finished goods produced by this entry.
		# Reposting them here makes any queued repost for the same item-warehouse at a
		# later date redundant.
		produced_by_manufacture = sle.voucher_type == "Stock Entry" and is_manufacture_or_repack_entry(
			sle.voucher_no
		)

		# the consumed cost is split over all the entry's outputs, so all of them are reposted,
		# not only the finished good row the consumed row points at
		if produced_by_manufacture:
			dependant_sles = self.get_incoming_sles_of_entry(sle)
		else:
			dependant_sles = get_sle_by_voucher_detail_no(sle.dependant_sle_voucher_detail_no)

		# secondary items of a Subcontracting Receipt are valued from its finished good row
		if sle.voucher_type == "Subcontracting Receipt":
			dependant_sles += self.get_secondary_item_sles_of_receipt(sle)

		self.queue_dependant_sles(dependant_sles, produced_by_manufacture)

	@staticmethod
	def is_carried_consumption(sle):
		return (
			sle.voucher_type == "Stock Entry"
			and flt(sle.actual_qty) < 0
			and frappe.db.get_value("Stock Entry", sle.voucher_no, "purpose", cache=True)
			== "Material Consumption for Manufacture"
		)

	def include_carrying_entries_in_reposting(self, sle):
		if carrying_entries := get_carrying_entries(sle.voucher_no):
			dependant_sles = frappe.get_all(
				"Stock Ledger Entry",
				filters={
					"voucher_type": "Stock Entry",
					"voucher_no": ("in", carrying_entries),
					"actual_qty": (">", 0),
					"is_cancelled": 0,
				},
				fields=[
					"item_code",
					"warehouse",
					"posting_date",
					"posting_time",
					"posting_datetime",
					"creation",
				],
			)
			self.queue_dependant_sles(dependant_sles)

	def queue_dependant_sles(self, dependant_sles, produced_by_manufacture=False):
		for depend_sle in dependant_sles:
			item_wh_key = self.mark_walk_start(depend_sle)
			if item_wh_key in self.distinct_dependant_item_wh:
				continue

			self.distinct_dependant_item_wh.add(item_wh_key)
			self._sles.add_pages(self.get_future_entries_to_repost(depend_sle))

			if produced_by_manufacture:
				self.reposted_dependant_item_wh.setdefault(
					item_wh_key,
					depend_sle.posting_datetime
					or get_combine_datetime(depend_sle.posting_date, depend_sle.posting_time),
				)

	def repost_stock_ledger_entry(self, sle):
		if isinstance(sle, dict):
			sle = frappe._dict(sle)

		self.process_sle(sle)
		self.update_item_wh_wise_last_posted_sle(sle)

	def update_item_wh_wise_last_posted_sle(self, sle):
		if not self._sles and not self.pending_item_wh:
			self.item_wh_wise_last_posted_sle = frappe._dict()
			return

		self.item_wh_wise_last_posted_sle[(sle.item_code, sle.warehouse)] = get_resume_point(sle)

	def reset_vouchers_and_idx(self):
		self.stock_ledgers_to_repost = []
		self._sle_batch = {}
		self.prev_sle_dict = frappe._dict()
		self.item_wh_wise_last_posted_sle = frappe._dict()

	def update_data_in_repost(self, total_sles=None, index=None):
		if not self.repost_doc:
			return

		self.flush_sle_updates()
		self.stale_voucher_rates.flush()

		values_to_update = {
			"total_vouchers": cint(total_sles) + cint(index),
			"vouchers_posted": index or 0,
		}

		self.repost_doc.db_set(values_to_update)

		update_args_in_repost_item_valuation(
			self.repost_doc,
			self.current_idx,
			self.items_to_be_repost,
			self.repost_affected_transaction,
			self.item_wh_wise_last_posted_sle,
			self.item_wh_first_reposted,
			self.pending_item_wh,
			self.item_wh_reposted_till,
		)

		if not frappe.in_test:
			# To maintain the state of the reposting, so if timeout happens, it can be resumed from the last posted voucher
			frappe.db.commit()  # nosemgrep
			# the commit released the prefetched rows' locks, so they may be cancelled now
			self._sle_batch = {}

		release_reposting_memory()

		self.publish_real_time_progress(total_sles=total_sles, index=index)

	def publish_real_time_progress(self, total_sles=None, index=None):
		frappe.publish_realtime(
			"item_reposting_progress",
			{
				"name": self.repost_doc.name,
				"total_vouchers": cint(total_sles) + cint(index),
				"vouchers_posted": index or 0,
			},
			doctype=self.repost_doc.doctype,
			docname=self.repost_doc.name,
		)

	def get_future_entries_to_repost(self, kwargs):
		# The queue holds only the identity and sort keys, and is not locked. Rows are
		# locked REPOST_SLE_BATCH_SIZE at a time in `get_sle_to_repost`, so a repost
		# spanning millions of entries does not hold a lock on all of them.
		self.lock_item_warehouse(kwargs.get("item_code"), kwargs.get("warehouse"))
		return LaterEntryPages(kwargs)

	def lock_item_warehouse(self, item_code, warehouse):
		if (item_code, warehouse) in self.locked_item_wh or frappe.db.db_type not in ("mariadb", "postgres"):
			return

		self.item_wh_locks.enter_context(
			frappe.db.advisory_lock(f"stock_walk::{item_code}::{warehouse}", timeout=REPOST_WALK_LOCK_TIMEOUT)
		)
		self.locked_item_wh.add((item_code, warehouse))

	def get_incoming_sles_of_entry(self, sle):
		return (
			frappe.get_all(
				"Stock Ledger Entry",
				filters={
					"voucher_type": "Stock Entry",
					"voucher_no": sle.voucher_no,
					"actual_qty": (">", 0),
					"is_cancelled": 0,
					"dependant_sle_voucher_detail_no": ("!=", sle.dependant_sle_voucher_detail_no),
				},
				fields=[
					"item_code",
					"warehouse",
					"posting_date",
					"posting_time",
					"posting_datetime",
					"creation",
				],
			)
			or []
		)

	@staticmethod
	def get_secondary_item_sles_of_receipt(sle):
		secondary_rows = frappe.get_all(
			"Subcontracting Receipt Item",
			filters={"parent": sle.voucher_no, "reference_name": sle.dependant_sle_voucher_detail_no},
			pluck="name",
		)
		if not secondary_rows:
			return []

		return frappe.get_all(
			"Stock Ledger Entry",
			filters={
				"voucher_type": sle.voucher_type,
				"voucher_no": sle.voucher_no,
				"voucher_detail_no": ("in", secondary_rows),
				"is_cancelled": 0,
			},
			fields=["item_code", "warehouse", "posting_date", "posting_time", "posting_datetime", "creation"],
		)

	def has_stock_reco_with_serial_batch(self, sle):
		if (
			sle.voucher_type == "Stock Reconciliation"
			and frappe.db.get_value(sle.voucher_type, sle.voucher_no, "set_posting_time") == 1
		):
			return not (sle.batch_no or sle.serial_no or sle.serial_and_batch_bundle)

		return False

	def process_sle_against_current_timestamp(self):
		sl_entries = get_sle_against_current_voucher(self.args)
		if self.args.get("cancelled"):
			# Cancellation flags every entry of the voucher first, so this query usually returns
			# nothing and the args are the only anchor left to seed the previous values from.
			self.seed_previous_sle_for_cancellation(sl_entries[0] if sl_entries else self.args)
		for sle in sl_entries:
			sle["timestamp"] = sle.posting_datetime
			self.process_sle(sle)

	def seed_previous_sle_for_cancellation(self, anchor_sle):
		key = (anchor_sle.item_code, anchor_sle.warehouse)
		if key in self.prev_sle_dict:
			return

		args = frappe._dict(anchor_sle)
		args["sle_id"] = args.get("name")
		prev_sle = get_previous_sle_of_current_voucher(args)
		if prev_sle:
			self.prev_sle_dict[key] = prev_sle

	def get_future_entries_to_fix(self):
		# includes current entry!
		args = self.data[self.args.warehouse].previous_sle or frappe._dict(
			{"item_code": self.item_code, "warehouse": self.args.warehouse}
		)

		return list(self.get_sle_after_datetime(args))

	def validate_previous_sle_qty(self, sle):
		previous_sle = self.prev_sle_dict.get((sle.item_code, sle.warehouse))
		if previous_sle and previous_sle.get("qty_after_transaction") < 0 and sle.get("actual_qty") > 0:
			frappe.msgprint(
				_(
					"The stock for the item {0} in the {1} warehouse was negative on the {2}. You should create a positive entry {3} before the date {4} and time {5} to post the correct valuation rate. For more details, please read the <a href='https://docs.erpnext.com/docs/user/manual/en/stock-adjustment-cogs-with-negative-stock'>documentation</a>."
				).format(
					bold(sle.item_code),
					bold(sle.warehouse),
					bold(format_date(previous_sle.posting_date)),
					sle.voucher_no,
					bold(format_date(previous_sle.posting_date)),
					bold(previous_sle.posting_time),
				),
				title=_("Warning on Negative Stock"),
				indicator="blue",
			)

	def process_standard_cost(self, sle):
		from erpnext.stock.doctype.item_standard_cost.item_standard_cost import get_item_standard_rate

		rate = get_item_standard_rate(sle.item_code, self.company, sle.posting_date)
		if rate is None:
			frappe.throw(
				_(
					"No Standard Valuation Rate found for Item {0} in Company {1} as on {2}. Please create an Item Standard Cost record."
				).format(bold(sle.item_code), bold(self.company), bold(sle.posting_date))
			)

		# an adjustment entry or a bundle leg moves stock rather than setting a balance
		if (
			sle.voucher_type == "Stock Reconciliation"
			and sle.get("qty_after_transaction") is not None
			and not sle.is_adjustment_entry
			and not sle.serial_and_batch_bundle
		):
			self.wh_data.qty_after_transaction = flt(sle.qty_after_transaction)
		else:
			self.wh_data.qty_after_transaction += flt(sle.actual_qty)

		self.wh_data.valuation_rate = rate
		self.wh_data.stock_value = flt(self.wh_data.qty_after_transaction) * flt(rate)
		self.wh_data.stock_queue = [[self.wh_data.qty_after_transaction, rate]]

		if flt(sle.actual_qty) > 0:
			sle.incoming_rate = rate

	def process_sle(self, sle):
		stored_values = get_valuation_values(sle)
		self.set_item_settings(sle.item_code)

		# previous sle data for this warehouse
		key = (sle.item_code, sle.warehouse)
		if key not in self.prev_sle_dict:
			prev_sle = get_previous_sle_of_current_voucher(sle)
			if prev_sle:
				self.prev_sle_dict[key] = prev_sle

		if not self.prev_sle_dict.get(key):
			self.prev_sle_dict[key] = frappe._dict(
				{
					"qty_after_transaction": 0.0,
					"valuation_rate": 0.0,
					"stock_value": 0.0,
					"prev_stock_value": 0.0,
					"stock_queue": [],
				}
			)

		self.wh_data = self.prev_sle_dict.get(key)

		if self.wh_data.stock_queue and isinstance(self.wh_data.stock_queue, str):
			self.wh_data.stock_queue = json.loads(self.wh_data.stock_queue)

		if not self.wh_data.prev_stock_value:
			self.wh_data.prev_stock_value = self.wh_data.stock_value

		self.validate_previous_sle_qty(sle)

		if (sle.serial_no and not self.via_landed_cost_voucher) or not cint(self.allow_negative_stock):
			# validate negative stock for serialized items, fifo valuation
			# or when negative stock is not allowed for moving average
			if not self.validate_negative_stock(sle):
				self.wh_data.qty_after_transaction += flt(sle.actual_qty)
				return
		# Get dynamic incoming/outgoing rate
		if not self.args.get("sle_id"):
			self.get_dynamic_incoming_outgoing_rate(sle)

		if self.is_inward_transfer_leg(sle) and not self.has_bundle_valuation(sle):
			sle.incoming_rate = self.get_incoming_rate_from_outward_leg(sle)

		if self.is_produced_row(sle) and not self.has_bundle_valuation(sle):
			sle.incoming_rate = self.get_produced_row_rate(sle)

		if (
			sle.voucher_type in ["Purchase Receipt", "Purchase Invoice"]
			and sle.voucher_detail_no
			and is_internal_transfer(sle)
		):
			# Anchor both legs of an internal-transfer PR/PI to the DN/SI incoming_rate;
			# otherwise an inward SLE that inherits a stale PR.valuation_rate leaks the
			# gap to COGS via divisional_loss.
			rate = get_incoming_rate_for_inter_company_transfer(sle)
			if sle.actual_qty < 0:
				sle.outgoing_rate = rate
			elif rate:
				sle.incoming_rate = rate

		has_dimensions = self.has_inventory_dimensions(sle)

		if self.valuation_method == "Standard Cost":
			# Inventory is always carried at the standard rate effective on the posting date;
			# FIFO/Moving Average/serial-batch valuation is bypassed entirely.
			self.process_standard_cost(sle)
		elif self.has_bundle_valuation(sle):
			self.calculate_valuation_for_serial_batch_bundle(sle)
		elif sle.serial_no and not self.skip_serial_batch_valuation and not self.args.get("sle_id"):
			# Only run in reposting
			self.get_serialized_values(sle)
			self.wh_data.qty_after_transaction += flt(sle.actual_qty)
			if sle.voucher_type == "Stock Reconciliation" and not sle.batch_no and has_correct_data(sle):
				self.wh_data.qty_after_transaction = sle.qty_after_transaction

			self.wh_data.stock_value = flt(self.wh_data.qty_after_transaction) * flt(
				self.wh_data.valuation_rate
			)
		elif (
			sle.batch_no
			and not self.skip_serial_batch_valuation
			and frappe.db.get_value("Batch", sle.batch_no, "use_batchwise_valuation", cache=True)
			and not self.args.get("sle_id")
		):
			# Only run in reposting
			self.update_batched_values(sle)
		else:
			if (
				sle.voucher_type == "Stock Reconciliation"
				# an adjustment entry counted nothing, so it must not assert a balance
				and not sle.is_adjustment_entry
				and not sle.batch_no
				and not sle.has_batch_no
				and not has_dimensions
				and not self.is_specific_serial_batch_count(sle)
			):
				# assert
				self.wh_data.valuation_rate = sle.valuation_rate
				self.wh_data.qty_after_transaction = sle.qty_after_transaction
				self.wh_data.stock_value = flt(self.wh_data.qty_after_transaction) * flt(
					self.wh_data.valuation_rate
				)
				if self.valuation_method != "Moving Average":
					self.wh_data.stock_queue = [
						[self.wh_data.qty_after_transaction, self.wh_data.valuation_rate]
					]
			else:
				if self.valuation_method == "Moving Average":
					self.get_moving_average_values(sle)
					self.wh_data.qty_after_transaction += flt(sle.actual_qty)
					self.wh_data.stock_value = flt(self.wh_data.qty_after_transaction) * flt(
						self.wh_data.valuation_rate
					)

					if flt(self.wh_data.qty_after_transaction, self.flt_precision) != 0:
						self.wh_data.valuation_rate = flt(
							self.wh_data.stock_value, self.currency_precision
						) / flt(self.wh_data.qty_after_transaction, self.flt_precision)

					self.wh_data.valuation_rate = flt(self.wh_data.valuation_rate, STORED_RATE_PRECISION)

				else:
					self.update_queue_values(sle)

		# rounding as per precision
		self.wh_data.stock_value = flt(self.wh_data.stock_value, self.currency_precision)
		if not flt(self.wh_data.qty_after_transaction, self.flt_precision):
			self.wh_data.stock_value = 0.0

		if sle.actual_qty < 0:
			sle.incoming_rate = 0

		stock_value_difference = self.wh_data.stock_value - self.wh_data.prev_stock_value
		self.wh_data.prev_stock_value = self.wh_data.stock_value

		# update current sle
		sle.qty_after_transaction = flt(self.wh_data.qty_after_transaction, self.flt_precision)
		sle.valuation_rate = self.wh_data.valuation_rate
		sle.stock_value = self.wh_data.stock_value
		sle.stock_queue = json.dumps(self.wh_data.stock_queue)

		old_stock_value_difference = sle.stock_value_difference

		sle.stock_value_difference = stock_value_difference

		# Re-derive the write-off on every repost: whatever brings the running sum of
		# stock_value_difference back in line with the stock value held at this point. A non-zero
		# difference above means the entry moved something, so it is not a write-off and is left alone.
		if sle.is_adjustment_entry and flt(sle.stock_value_difference, self.currency_precision) == 0:
			value_till_now = get_stock_value_difference(
				sle.item_code,
				sle.warehouse,
				sle.posting_date,
				sle.posting_time,
				voucher_detail_no=sle.voucher_detail_no,
				creation=sle.creation,
			)

			sle.stock_value_difference = flt(flt(sle.stock_value) - value_till_now, self.currency_precision)

		sle.doctype = "Stock Ledger Entry"
		sle.modified = now()
		self.save_valuation_fields(sle, stored_values)

		self.prev_sle_dict[key] = sle

		is_value_changed = flt(old_stock_value_difference, self.currency_precision) != flt(
			sle.stock_value_difference, self.currency_precision
		)
		if self.needs_rate_on_transaction(sle, is_value_changed):
			self.update_outgoing_rate_on_transaction(sle)
		elif not self.args.get("sle_id"):
			self.check_rate_on_transaction(sle)

		if not is_value_changed:
			return

		if cint(erpnext.is_perpetual_inventory_enabled(sle.company)):
			self.repost_affected_transaction.add((sle.voucher_type, sle.voucher_no))

	def has_inventory_dimensions(self, sle):
		return any(sle.get(dimension.get("fieldname")) for dimension in get_inventory_dimensions())

	def needs_rate_on_transaction(self, sle, is_value_changed):
		if self.args.get("sle_id"):
			return bool(
				(sle.serial_and_batch_bundle and sle.auto_created_serial_and_batch_bundle)
				or self.is_outward_internal_transfer_leg(sle)
			)

		if is_value_changed or sle.voucher_type == "Stock Reconciliation":
			return True

		walk_start = self.walk_start.get((sle.item_code, sle.warehouse))
		return not walk_start or get_datetime(sle.posting_datetime) <= walk_start

	def check_rate_on_transaction(self, sle):
		if self.stale_voucher_rates.can_check(sle):
			self.stale_voucher_rates.add(sle)
		else:
			self.update_outgoing_rate_on_transaction(sle)

	def reads_stale_voucher_rates(self, sle):
		if sle.voucher_no in self.stale_voucher_rates.voucher_nos:
			return True

		return bool(sle.recalculate_rate) and sle.voucher_type != "Stock Entry"

	def save_valuation_fields(self, sle, stored_values):
		if get_valuation_values(sle) == stored_values:
			return

		if not self.can_defer_write(sle):
			self.update_sle_valuation_fields(sle)
			return

		self.pending_sle_updates[sle.name] = {
			fieldname: sle.get(fieldname) for fieldname in (*VALUATION_FIELDS, "stock_queue", "modified")
		}
		if len(self.pending_sle_updates) >= REPOST_SLE_BATCH_SIZE:
			self.flush_sle_updates()

	def can_defer_write(self, sle):
		if self.args.get("sle_id") or sle.recalculate_rate or sle.dependant_sle_voucher_detail_no:
			return False

		if sle.is_adjustment_entry or sle.serial_no or sle.batch_no or sle.serial_and_batch_bundle:
			return False

		if sle.voucher_type in ("Delivery Note", "Sales Invoice"):
			return flt(sle.actual_qty) < 0

		return sle.voucher_type in ("Purchase Receipt", "Purchase Invoice") and flt(sle.actual_qty) > 0

	def flush_sle_updates(self):
		if not self.pending_sle_updates:
			return

		frappe.db.bulk_update(
			"Stock Ledger Entry",
			self.pending_sle_updates,
			chunk_size=REPOST_SLE_BATCH_SIZE,
			update_modified=False,
		)
		self.pending_sle_updates = {}

	def update_sle_valuation_fields(self, sle):
		# Write back only what the repost recomputes. A full db_update would also write the
		# docstatus / is_cancelled read at the start of the repost, reviving an entry the user
		# cancelled while the repost was running.
		table = frappe.qb.DocType("Stock Ledger Entry")
		query = frappe.qb.update(table)
		for fieldname in (
			"incoming_rate",
			"outgoing_rate",
			"valuation_rate",
			"qty_after_transaction",
			"stock_value",
			"stock_value_difference",
			"stock_queue",
			"modified",
		):
			query = query.set(table[fieldname], sle.get(fieldname))

		query.where((table.name == sle.name) & (table.is_cancelled == 0)).run()

	def get_serialized_values(self, sle):
		from erpnext.stock.serial_batch_bundle import SerialNoValuation

		incoming_rate = flt(sle.incoming_rate)
		actual_qty = flt(sle.actual_qty)

		if incoming_rate < 0:
			# wrong incoming rate
			incoming_rate = self.wh_data.valuation_rate

		stock_value_change = 0
		if actual_qty > 0:
			stock_value_change = actual_qty * incoming_rate
		else:
			# In case of delivery/stock issue, get average purchase rate
			# of serial nos of current entry
			if not sle.is_cancelled:
				new_sle = copy.deepcopy(sle)
				new_sle.qty = new_sle.actual_qty
				new_sle.serial_nos = get_serial_nos_data(new_sle.get("serial_no"))

				sn_obj = SerialNoValuation(
					sle=new_sle, warehouse=new_sle.get("warehouse"), item_code=new_sle.get("item_code")
				)

				outgoing_value = sn_obj.get_incoming_rate()
				stock_value_change = actual_qty * outgoing_value
			else:
				stock_value_change = actual_qty * sle.outgoing_rate

		new_stock_qty = self.wh_data.qty_after_transaction + actual_qty

		if new_stock_qty > 0:
			new_stock_value = (
				self.wh_data.qty_after_transaction * self.wh_data.valuation_rate
			) + stock_value_change
			if new_stock_value >= 0:
				# calculate new valuation rate only if stock value is positive
				# else it remains the same as that of previous entry
				self.wh_data.valuation_rate = new_stock_value / new_stock_qty

		if self.wh_data.valuation_rate is None and sle.voucher_detail_no:
			allow_zero_rate = self.check_if_allow_zero_valuation_rate(sle.voucher_type, sle.voucher_detail_no)
			if not allow_zero_rate:
				self.wh_data.valuation_rate = self.get_fallback_rate(sle)

	def calculate_valuation_for_serial_batch_bundle(self, sle):
		if not frappe.db.exists("Serial and Batch Bundle", sle.serial_and_batch_bundle):
			return

		if sle.actual_qty < 0 and (
			sle.voucher_type in ["Stock Reconciliation", "Asset Capitalization"]
			or not frappe.db.get_value(sle.voucher_type, sle.voucher_no, "is_return")
		):
			doc = frappe._dict({})
			self.update_serial_batch_no_valuation(sle, doc, prev_sle=self.wh_data)
		else:
			doc = frappe.get_doc("Serial and Batch Bundle", sle.serial_and_batch_bundle)
			doc.set_incoming_rate(
				save=True, allow_negative_stock=self.allow_negative_stock, prev_sle=self.wh_data
			)
			doc.calculate_qty_and_amount(save=True)

		if stock_queue := frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": sle.serial_and_batch_bundle, "stock_queue": ("is", "set")},
			pluck="stock_queue",
			order_by="idx desc",
			limit=1,
		):
			self.wh_data.stock_queue = json.loads(stock_queue[0]) if stock_queue else []

		amount = doc.total_amount
		if self.is_inward_transfer_leg(sle):
			outward_value = self.get_outward_leg_value(sle)
			if outward_value is not None:
				amount = outward_value
				sle.incoming_rate = outward_value / flt(sle.actual_qty)

		if self.is_produced_row(sle):
			sle.incoming_rate = self.get_produced_row_rate(sle)
			self.update_bundle_rate(doc, sle.incoming_rate)
			amount = sle.incoming_rate * flt(sle.actual_qty)

		self.wh_data.stock_value = round_off_if_near_zero(self.wh_data.stock_value + amount)
		# Replay the immutable qty recorded on the SLE at submission, not the bundle's recomputed
		# total_qty. A valuation repost must never rewrite physical quantities; if the bundle's child
		# rows were edited after submission, doc.total_qty would silently corrupt qty_after_transaction
		# (and every downstream balance). sle.actual_qty is the frozen movement for this entry.
		self.wh_data.qty_after_transaction += flt(sle.actual_qty, self.flt_precision)
		if flt(self.wh_data.qty_after_transaction, self.flt_precision):
			self.wh_data.valuation_rate = flt(self.wh_data.stock_value, self.flt_precision) / flt(
				self.wh_data.qty_after_transaction, self.flt_precision
			)

	def update_serial_batch_no_valuation(self, sle, doc, prev_sle=None):
		from erpnext.stock.serial_batch_bundle import BatchNoValuation, SerialNoValuation

		sabb_data = get_serial_from_sabb(sle.serial_and_batch_bundle)
		if not sabb_data:
			doc.update({"total_amount": 0.0, "total_qty": 0.0, "avg_rate": 0.0})
			return

		serial_nos = [d.serial_no for d in sabb_data if d.serial_no]
		if serial_nos:
			sle["serial_nos"] = get_serial_nos_data(",".join(serial_nos))
			sn_obj = SerialNoValuation(
				sle=sle,
				item_code=sle.item_code,
				warehouse=sle.warehouse,
			)
		else:
			sle["batch_nos"] = {row.batch_no: row for row in sabb_data if row.batch_no}
			sn_obj = BatchNoValuation(
				sle=sle,
				item_code=sle.item_code,
				warehouse=sle.warehouse,
				prev_sle=prev_sle,
			)

		tot_amt = 0.0
		total_qty = 0.0
		avg_rate = 0.0
		entry_updates = {}

		for d in sabb_data:
			incoming_rate = get_incoming_rate_for_serial_and_batch(sle.item_code, d, sn_obj, self.company)
			amount = incoming_rate * flt(d.qty)
			tot_amt += flt(amount)
			total_qty += flt(d.qty)

			if flt(incoming_rate, self.currency_precision) == flt(
				d.incoming_rate, self.currency_precision
			) and not getattr(d, "stock_queue", None):
				continue

			values_to_update = {
				"incoming_rate": incoming_rate,
				"stock_value_difference": amount,
			}

			if d.stock_queue:
				values_to_update["stock_queue"] = d.stock_queue

			entry_updates[d.name] = values_to_update

		frappe.db.bulk_update("Serial and Batch Entry", entry_updates, update_modified=False)

		if total_qty:
			avg_rate = tot_amt / total_qty

		doc.update(
			{
				"total_amount": tot_amt,
				"total_qty": total_qty,
				"avg_rate": avg_rate,
			}
		)

		frappe.db.set_value(
			"Serial and Batch Bundle",
			sle.serial_and_batch_bundle,
			{
				"total_qty": total_qty,
				"avg_rate": avg_rate,
				"total_amount": tot_amt,
			},
			update_modified=False,
		)

		for key in ("serial_nos", "batch_nos"):
			if key in sle:
				del sle[key]

	def get_reserved_stock_to_keep(self, sle):
		"""Reserved qty this entry must leave in the warehouse.

		A serial / batch reconciliation takes out its current qty and puts the counted qty back,
		so only the reserved qty beyond the counted qty must stay."""
		reserved_stock = flt(self.get_reserved_stock(sle.item_code, sle.warehouse))
		if not reserved_stock or sle.voucher_type != "Stock Reconciliation" or flt(sle.actual_qty) >= 0:
			return reserved_stock

		counted_qty = frappe.db.get_value("Stock Reconciliation Item", sle.voucher_detail_no, "qty")
		return max(reserved_stock - flt(counted_qty), 0)

	def get_outgoing_rate_for_batched_item(self, sle):
		if self.wh_data.qty_after_transaction == 0:
			return 0

		return flt(self.wh_data.stock_value) / flt(self.wh_data.qty_after_transaction)

	def validate_negative_stock(self, sle):
		"""
		validate negative stock for entries current datetime onwards
		will not consider cancelled entries
		"""
		diff = self.wh_data.qty_after_transaction + flt(sle.actual_qty) - self.get_reserved_stock_to_keep(sle)
		diff = flt(diff, self.flt_precision)  # respect system precision

		if diff < 0:
			# negative stock!
			exc = sle.copy().update({"diff": diff})
			self.exceptions.setdefault(sle.warehouse, []).append(exc)
			return False
		else:
			return True

	def get_dynamic_incoming_outgoing_rate(self, sle):
		if sle.voucher_type == "Stock Entry" and flt(sle.actual_qty) < 0:
			# the ledger values it; a stored rate is left over from an old Recalculate Valuation Rate repost
			sle.outgoing_rate = 0.0
			return

		# Get updated incoming/outgoing rate from transaction
		if (
			sle.recalculate_rate
			or self.has_landed_cost_based_on_pi(sle)
			or (sle.voucher_type == "Stock Entry" and sle.actual_qty > 0 and is_repack_entry(sle.voucher_no))
			or is_manufactured_finished_good(sle)
			or self.recalculates_voucher(sle)
		):
			rate = self.get_incoming_outgoing_rate_from_transaction(sle)

			if flt(sle.actual_qty) >= 0:
				sle.incoming_rate = rate
			else:
				sle.outgoing_rate = rate

		elif self.has_stale_serial_no_wise_outgoing_rate(sle):
			# Serial No Wise Valuation is off, but the entry still carries its serial nos' rate and has
			# no recalculate_rate flag to re-derive it. Value it at the rate running just before it.
			sle.outgoing_rate = flt(self.wh_data.valuation_rate)

	def has_bundle_valuation(self, sle):
		return bool(sle.serial_and_batch_bundle and not self.skip_serial_batch_valuation)

	def is_inward_transfer_leg(self, sle):
		if not (sle.recalculate_rate and flt(sle.actual_qty) > 0):
			return False

		if sle.voucher_type == "Stock Entry":
			return True

		if sle.voucher_type not in ("Delivery Note", "Sales Invoice"):
			return False

		row = frappe.db.get_value(
			f"{sle.voucher_type} Item", sle.voucher_detail_no, ["item_code", "target_warehouse"], as_dict=True
		)
		return bool(row and row.item_code == sle.item_code and row.target_warehouse == sle.warehouse)

	def is_outward_internal_transfer_leg(self, sle):
		return bool(
			sle.voucher_type in ("Delivery Note", "Sales Invoice")
			and sle.dependant_sle_voucher_detail_no
			and flt(sle.actual_qty) < 0
		)

	def get_incoming_rate_from_outward_leg(self, sle):
		outward_value = self.get_outward_leg_value(sle)
		if outward_value is None:
			return sle.incoming_rate

		return outward_value / flt(sle.actual_qty)

	def is_produced_row(self, sle):
		return bool(
			sle.voucher_type == "Stock Entry"
			and flt(sle.actual_qty) > 0
			and is_manufacture_or_repack_entry(sle.voucher_no)
		)

	def update_bundle_rate(self, bundle, rate):
		"""Write the rate onto the bundle, so later withdrawals of its serials and batches take the same value."""
		changed = [entry for entry in bundle.entries if entry.incoming_rate != rate]
		for entry in changed:
			entry.incoming_rate, entry.stock_value_difference = rate, flt(entry.qty) * rate

		save_entry_rates(changed)

		bundle.calculate_qty_and_amount(save=True)

	def get_produced_row_rate(self, sle):
		"""Outputs carry exactly the consumed value plus additional and landed costs. Each output row is
		rounded on its own, so the largest finished good takes what the rounding left over."""
		rows = frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": sle.voucher_no},
			fields=[
				"name",
				"s_warehouse",
				"t_warehouse",
				"amount",
				"is_finished_item",
				"set_basic_rate_manually",
				"allow_zero_valuation_rate",
				"landed_cost_voucher_amount",
			],
			order_by="amount desc, idx asc",
		)
		outputs = [d for d in rows if d.t_warehouse and not d.s_warehouse]
		row = next((d for d in outputs if d.name == sle.voucher_detail_no), None)
		absorber = next((d for d in outputs if d.is_finished_item and not d.allow_zero_valuation_rate), None)
		if not row or not absorber or any(d.set_basic_rate_manually for d in outputs):
			return sle.incoming_rate

		if row.name != absorber.name:
			return flt(row.amount) / flt(sle.actual_qty)

		consumed = frappe.get_all(
			"Stock Ledger Entry",
			filters={
				"voucher_type": "Stock Entry",
				"voucher_no": sle.voucher_no,
				"voucher_detail_no": ("in", [d.name for d in rows if d.s_warehouse and not d.t_warehouse]),
				"is_cancelled": 0,
			},
			pluck="stock_value_difference",
		)
		if not consumed:
			return sle.incoming_rate

		additional_cost = frappe.db.get_value("Stock Entry", sle.voucher_no, "total_additional_costs")
		landed_cost = sum(flt(d.landed_cost_voucher_amount) for d in outputs)
		other_outputs = sum(flt(d.amount) for d in outputs if d.name != row.name)
		value = -sum(flt(v) for v in consumed) + flt(additional_cost) + landed_cost - other_outputs
		return max(value, 0) / flt(sle.actual_qty)

	def get_outward_leg_value(self, sle):
		"""Value that left the source warehouse for this transfer row, plus the row's additional cost."""
		outward_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": sle.voucher_type,
				"voucher_no": sle.voucher_no,
				"voucher_detail_no": sle.voucher_detail_no,
				"item_code": sle.item_code,
				"actual_qty": ("<", 0),
				"is_cancelled": 0,
			},
			"stock_value_difference",
		)
		if outward_value is None:
			return None

		if sle.voucher_type != "Stock Entry":
			return abs(flt(outward_value))

		additional_cost = frappe.db.get_value("Stock Entry Detail", sle.voucher_detail_no, "additional_cost")
		return abs(flt(outward_value)) + flt(additional_cost)

	def has_stale_serial_no_wise_outgoing_rate(self, sle):
		return bool(
			self.skip_serial_batch_valuation
			and self.valuation_method == "Moving Average"
			and flt(sle.actual_qty) < 0
			and flt(sle.outgoing_rate)
		)

	def recalculates_voucher(self, sle):
		return bool(
			self.repost_doc
			and self.repost_doc.get("recalculate_valuation_rate")
			and sle.voucher_type == self.repost_doc.voucher_type
			and sle.voucher_no == self.repost_doc.voucher_no
		)

	def has_landed_cost_based_on_pi(self, sle):
		if sle.voucher_type == "Purchase Receipt" and frappe.db.get_single_value(
			"Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate"
		):
			return True

		return False

	def get_incoming_outgoing_rate_from_transaction(self, sle):
		rate = 0
		# Material Transfer, Repack, Manufacturing
		if sle.voucher_type == "Stock Entry":
			self.recalculate_amounts_in_stock_entry(sle.voucher_no, sle.voucher_detail_no)
			rate = frappe.db.get_value("Stock Entry Detail", sle.voucher_detail_no, "valuation_rate")
		elif self.is_returned_supplied_item(sle):
			rate = self.get_returned_supplied_item_rate(sle)
		# Sales and Purchase Return
		elif sle.voucher_type in (
			"Purchase Receipt",
			"Purchase Invoice",
			"Delivery Note",
			"Sales Invoice",
			"Subcontracting Receipt",
		):
			if frappe.get_cached_value(sle.voucher_type, sle.voucher_no, "is_return"):
				from erpnext.controllers.sales_and_purchase_return import (
					get_rate_for_return,  # don't move this import to top
				)

				if self.valuation_method == "Moving Average" and (
					self.skip_serial_batch_valuation
					or not (sle.get("serial_no") or sle.get("batch_no") or sle.get("serial_and_batch_bundle"))
				):
					rate = self.get_moving_average_rate_for_return(sle)

					if not rate and sle.voucher_type in ["Delivery Note", "Sales Invoice"]:
						rate = get_rate_for_return(
							sle.voucher_type,
							sle.voucher_no,
							sle.item_code,
							voucher_detail_no=sle.voucher_detail_no,
							sle=sle,
						)

				elif self.skip_serial_batch_valuation and flt(sle.actual_qty) < 0:
					rate = 0.0

				else:
					rate = get_rate_for_return(
						sle.voucher_type,
						sle.voucher_no,
						sle.item_code,
						voucher_detail_no=sle.voucher_detail_no,
						sle=sle,
					)

				if (
					sle.get("serial_and_batch_bundle")
					and rate > 0
					and sle.voucher_type in ["Delivery Note", "Sales Invoice"]
				):
					frappe.db.set_value(
						sle.voucher_type + " Item",
						sle.voucher_detail_no,
						"incoming_rate",
						rate,
					)
			elif (
				sle.voucher_type in ["Purchase Receipt", "Purchase Invoice"]
				and sle.voucher_detail_no
				and is_internal_transfer(sle)
			):
				rate = get_incoming_rate_for_inter_company_transfer(sle)
			else:
				if sle.voucher_type in ("Purchase Receipt", "Purchase Invoice"):
					rate_field = "valuation_rate"
				elif sle.voucher_type == "Subcontracting Receipt":
					rate_field = "rate"
				else:
					rate_field = "incoming_rate"

				# check in item table
				item_code, incoming_rate = frappe.db.get_value(
					sle.voucher_type + " Item", sle.voucher_detail_no, ["item_code", rate_field]
				)

				if item_code == sle.item_code:
					rate = 0.0 if self.is_unvalued_rejected_material(sle) else incoming_rate
				else:
					if sle.voucher_type in ("Delivery Note", "Sales Invoice"):
						ref_doctype = "Packed Item"
					elif sle.voucher_type == "Subcontracting Receipt":
						ref_doctype = "Subcontracting Receipt Supplied Item"
					else:
						ref_doctype = "Purchase Receipt Item Supplied"

					rate = frappe.db.get_value(
						ref_doctype,
						{"parent_detail_docname": sle.voucher_detail_no, "item_code": sle.item_code},
						rate_field,
					)

		return rate

	@staticmethod
	def is_returned_supplied_item(sle):
		"""Raw material a Subcontracting Receipt return brings back to the supplier warehouse."""
		return (
			sle.voucher_type == "Subcontracting Receipt"
			and flt(sle.actual_qty) > 0
			and bool(sle.dependant_sle_voucher_detail_no)
		)

	@staticmethod
	def get_returned_supplied_item_rate(sle):
		scr = frappe.get_doc("Subcontracting Receipt", sle.voucher_no)
		row = scr.getone("supplied_items", {"name": sle.voucher_detail_no})
		return scr.get_supplied_item_rates([row])[0]

	def is_unvalued_rejected_material(self, sle):
		"""A receipt's rejected-warehouse entry carries no value unless Buying Settings values it."""
		from erpnext.buying.doctype.buying_settings.buying_settings import is_rejected_material_valued

		if sle.voucher_type not in ("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"):
			return False

		rejected_warehouse = frappe.db.get_value(
			f"{sle.voucher_type} Item", sle.voucher_detail_no, "rejected_warehouse"
		)
		return sle.warehouse == rejected_warehouse and not is_rejected_material_valued(
			sle.voucher_type, sle.voucher_detail_no
		)

	def get_moving_average_rate_for_return(self, sle):
		"""Rate just before this entry, taken from the in-memory running state so a
		multi-line return never reads a sibling row of its own voucher."""
		rate = flt(self.wh_data.valuation_rate)
		if rate:
			return rate

		previous_sle = get_previous_sle_of_current_voucher(
			frappe._dict(
				item_code=sle.item_code,
				warehouse=sle.warehouse,
				posting_date=sle.posting_date,
				posting_time=sle.posting_time,
				voucher_no=sle.voucher_no,
			),
			exclude_current_voucher=True,
		)

		rate = previous_sle.get("valuation_rate")
		if rate is None:
			rate = self.get_fallback_rate(sle)

		return flt(rate)

	def update_outgoing_rate_on_transaction(self, sle):
		"""
		Update outgoing rate in Stock Entry, Delivery Note, Sales Invoice and Sales Return
		In case of Stock Entry, also calculate FG Item rate and total incoming/outgoing amount
		"""
		if sle.voucher_type == "Stock Reconciliation":
			if not self.args.get("sle_id"):
				self.update_rate_on_stock_reconciliation(sle)
			return

		if sle.actual_qty and sle.voucher_detail_no:
			outgoing_rate = abs(flt(sle.stock_value_difference)) / abs(sle.actual_qty)

			if flt(sle.actual_qty) < 0 and sle.voucher_type == "Stock Entry":
				self.update_rate_on_stock_entry(sle, outgoing_rate)
			elif sle.voucher_type in ("Delivery Note", "Sales Invoice"):
				self.update_rate_on_delivery_and_sales_return(sle, outgoing_rate)
			elif flt(sle.actual_qty) < 0 and sle.voucher_type in ("Purchase Receipt", "Purchase Invoice"):
				self.update_rate_on_purchase_receipt(sle, outgoing_rate)
			elif sle.voucher_type == "Subcontracting Receipt" and (
				flt(sle.actual_qty) < 0 or self.is_returned_supplied_item(sle)
			):
				self.update_rate_on_subcontracting_receipt(sle, outgoing_rate)
			elif flt(sle.actual_qty) < 0 and sle.voucher_type == "Asset Capitalization":
				frappe.get_doc(sle.voucher_type, sle.voucher_no).update_stock_item_rate(
					sle.voucher_detail_no, outgoing_rate
				)

	def update_rate_on_stock_entry(self, sle, outgoing_rate):
		frappe.db.set_value("Stock Entry Detail", sle.voucher_detail_no, "basic_rate", outgoing_rate)
		self.recalculated_stock_entries.discard(sle.voucher_no)

		# Update outgoing item's rate, recalculate FG Item's rate and total incoming/outgoing amount
		if not self.args.get("sle_id") and not sle.dependant_sle_voucher_detail_no:
			self.recalculate_amounts_in_stock_entry(sle.voucher_no, sle.voucher_detail_no)

	def recalculate_amounts_in_stock_entry(self, voucher_no, voucher_detail_no):
		"""Skipped while every incoming row of a transfer is saved and no outgoing rate changed since."""
		if voucher_no in self.recalculated_stock_entries:
			return

		stock_entry = frappe.get_lazy_doc("Stock Entry", voucher_no, for_update=True)
		stock_entry.flags.via_repost = True
		stock_entry.calculate_rate_and_amount(reset_outgoing_rate=False, raise_error_if_no_rate=False)
		stock_entry.db_update()
		if CarriedCost(stock_entry).has_carried_cost:
			stock_entry.update_child_table("additional_costs")
		update_additional_cost_rows = bool(stock_entry.get("additional_costs"))
		for d in stock_entry.items:
			# Additional costs are redistributed across all incoming rows.
			if (
				d.name == voucher_detail_no
				or (not d.s_warehouse and d.t_warehouse)
				or stock_entry.purpose in ["Manufacture", "Repack"]
				or (update_additional_cost_rows and d.t_warehouse)
			):
				d.db_update()

		if update_additional_cost_rows and all(d.s_warehouse for d in stock_entry.items if d.t_warehouse):
			self.recalculated_stock_entries.add(voucher_no)

	def update_rate_on_delivery_and_sales_return(self, sle, outgoing_rate):
		# Update item's incoming rate on transaction
		item_code = frappe.db.get_value(sle.voucher_type + " Item", sle.voucher_detail_no, "item_code")
		if item_code == sle.item_code:
			frappe.db.set_value(
				sle.voucher_type + " Item", sle.voucher_detail_no, "incoming_rate", outgoing_rate
			)
		else:
			from erpnext.stock.doctype.packed_item.packed_item import get_location_filters

			# packed item; a component packed from several locations has a row per bundle or warehouse
			filters = {"parent_detail_docname": sle.voucher_detail_no, "item_code": sle.item_code}
			frappe.db.set_value(
				"Packed Item", filters | get_location_filters(sle), "incoming_rate", outgoing_rate
			)

	def update_rate_on_purchase_receipt(self, sle, outgoing_rate):
		if frappe.db.exists(sle.voucher_type + " Item", sle.voucher_detail_no):
			if sle.voucher_type in ["Purchase Receipt", "Purchase Invoice"]:
				details = frappe.get_cached_value(
					sle.voucher_type,
					sle.voucher_no,
					["is_internal_supplier", "is_return", "return_against"],
					as_dict=True,
				)
				if details.is_internal_supplier or (details.is_return and not details.return_against):
					rate = (
						outgoing_rate if details.is_return else self.get_internal_receipt_valuation_rate(sle)
					)

					frappe.db.set_value(
						f"{sle.voucher_type} Item", sle.voucher_detail_no, "valuation_rate", rate
					)
		else:
			frappe.db.set_value(
				"Purchase Receipt Item Supplied", sle.voucher_detail_no, "rate", outgoing_rate
			)

		# Recalculate subcontracted item's rate in case of subcontracted purchase receipt/invoice
		if frappe.get_cached_value(sle.voucher_type, sle.voucher_no, "is_subcontracted"):
			doc = frappe.get_lazy_doc(sle.voucher_type, sle.voucher_no)
			doc.update_valuation_rate(reset_outgoing_rate=False)
			for d in doc.items + doc.supplied_items:
				d.db_update()

	def get_internal_receipt_valuation_rate(self, sle):
		"""Rate of the stock an internal receipt row accepted: what its transit leg gives back plus
		the landed cost over the accepted qty, as the receipt itself values it."""
		from erpnext.controllers.buying_controller import get_stock_qty

		row = frappe.get_doc(sle.voucher_type + " Item", sle.voucher_detail_no)
		return flt(sle.outgoing_rate) + get_landed_cost_rate(
			row.doctype, row.name, get_stock_qty(row, row.qty)
		)

	def update_rate_on_subcontracting_receipt(self, sle, outgoing_rate):
		if frappe.db.exists("Subcontracting Receipt Item", sle.voucher_detail_no):
			frappe.db.set_value("Subcontracting Receipt Item", sle.voucher_detail_no, "rate", outgoing_rate)
		else:
			# consumed qty is the negated ledger qty, so a return's amount stays negative
			amount = flt(
				-flt(sle.actual_qty) * outgoing_rate,
				frappe.get_precision("Subcontracting Receipt Supplied Item", "amount"),
			)
			frappe.db.set_value(
				"Subcontracting Receipt Supplied Item",
				sle.voucher_detail_no,
				{"rate": outgoing_rate, "amount": amount},
			)

		scr = frappe.get_lazy_doc("Subcontracting Receipt", sle.voucher_no, for_update=True)
		scr.calculate_items_qty_and_amount()
		scr.db_update()
		for d in scr.items:
			d.db_update()

	def update_rate_on_stock_reconciliation(self, sle):
		# Refresh the reconciliation's difference amount and per-row current qty/rate from the reposted
		# ledger so the document keeps matching the GL entries. Handles serialized, batched and
		# non-serialized items uniformly (the document method reads the current bundle for serial/batch
		# rows and the pre-reconciliation ledger balance for non-serial rows).
		frappe.get_lazy_doc(
			"Stock Reconciliation", sle.voucher_no, for_update=True
		).recalculate_difference_amount_from_ledger(sle.voucher_detail_no)

	@staticmethod
	def get_incoming_value_for_serial_nos(sle, serial_nos):
		# get rate from serial nos within same company
		all_serial_nos = frappe.get_all(
			"Serial No", fields=["purchase_rate", "name", "company"], filters={"name": ("in", serial_nos)}
		)

		incoming_values = sum(flt(d.purchase_rate) for d in all_serial_nos if d.company == sle.company)

		# Get rate for serial nos which has been transferred to other company
		invalid_serial_nos = [d.name for d in all_serial_nos if d.company != sle.company]
		sle_entry = frappe.qb.DocType("Stock Ledger Entry")
		for serial_no in invalid_serial_nos:
			incoming_rate = (
				frappe.qb.from_(sle_entry)
				.select(sle_entry.incoming_rate)
				.where(
					(sle_entry.company == sle.company)
					& (sle_entry.actual_qty > 0)
					& (sle_entry.is_cancelled == 0)
					& (
						(Lower(sle_entry.serial_no) == serial_no.lower())
						| Lower(sle_entry.serial_no).like((serial_no + "\n%").lower())
						| Lower(sle_entry.serial_no).like(("%\n" + serial_no).lower())
						| Lower(sle_entry.serial_no).like(("%\n" + serial_no + "\n%").lower())
					)
				)
				.orderby(sle_entry.posting_date, order=frappe.qb.desc)
				.orderby(sle_entry.creation, order=frappe.qb.desc)
				.orderby(sle_entry.name, order=frappe.qb.desc)
				.limit(1)
			).run()

			incoming_values += flt(incoming_rate[0][0]) if incoming_rate else 0

		return incoming_values

	def get_moving_average_values(self, sle):
		actual_qty = flt(sle.actual_qty)
		new_stock_qty = flt(self.wh_data.qty_after_transaction) + actual_qty
		if new_stock_qty >= 0:
			if actual_qty > 0:
				if flt(self.wh_data.qty_after_transaction) <= 0:
					self.wh_data.valuation_rate = sle.incoming_rate
				else:
					new_stock_value = (self.wh_data.qty_after_transaction * self.wh_data.valuation_rate) + (
						actual_qty * sle.incoming_rate
					)

					self.wh_data.valuation_rate = new_stock_value / new_stock_qty

			elif sle.outgoing_rate:
				if new_stock_qty:
					new_stock_value = (self.wh_data.qty_after_transaction * self.wh_data.valuation_rate) + (
						actual_qty * sle.outgoing_rate
					)

					# an outflow at a set rate, like a purchase return, takes out at most the stock value
					self.wh_data.valuation_rate = max(new_stock_value, 0) / new_stock_qty
				else:
					self.wh_data.valuation_rate = sle.outgoing_rate
		else:
			if flt(self.wh_data.qty_after_transaction) >= 0 and sle.outgoing_rate:
				self.wh_data.valuation_rate = sle.outgoing_rate

			if not self.wh_data.valuation_rate and actual_qty > 0:
				self.wh_data.valuation_rate = sle.incoming_rate

			# Get valuation rate from previous SLE or Item master, if item does not have the
			# allow zero valuration rate flag set
			if not self.wh_data.valuation_rate and sle.voucher_detail_no:
				allow_zero_valuation_rate = self.check_if_allow_zero_valuation_rate(
					sle.voucher_type, sle.voucher_detail_no
				)
				if not allow_zero_valuation_rate:
					self.wh_data.valuation_rate = self.get_fallback_rate(sle)

	def update_queue_values(self, sle):
		incoming_rate = flt(sle.incoming_rate)
		actual_qty = flt(sle.actual_qty)
		outgoing_rate = flt(sle.outgoing_rate)

		self.wh_data.qty_after_transaction = round_off_if_near_zero(
			self.wh_data.qty_after_transaction + actual_qty
		)

		if self.valuation_method == "LIFO":
			stock_queue = LIFOValuation(self.wh_data.stock_queue)
		else:
			stock_queue = FIFOValuation(self.wh_data.stock_queue)

		_prev_qty, prev_stock_value = stock_queue.get_total_stock_and_value()

		if actual_qty > 0:
			stock_queue.add_stock(qty=actual_qty, rate=incoming_rate)
		else:

			def rate_generator() -> float:
				allow_zero_valuation_rate = self.check_if_allow_zero_valuation_rate(
					sle.voucher_type, sle.voucher_detail_no
				)
				if not allow_zero_valuation_rate:
					return self.get_fallback_rate(sle)
				else:
					return 0.0

			stock_queue.remove_stock(
				qty=abs(actual_qty),
				outgoing_rate=outgoing_rate,
				rate_generator=rate_generator,
				is_return_purchase_entry=self.is_return_purchase_entry(sle),
			)

		queue_qty, queue_value = stock_queue.get_total_stock_and_value()

		stock_value_difference = queue_value - prev_stock_value

		self.wh_data.stock_queue = stock_queue.state
		self.wh_data.stock_value = round_off_if_near_zero(self.wh_data.stock_value + stock_value_difference)

		if not self.wh_data.stock_queue:
			self.wh_data.stock_queue.append(
				[0, sle.incoming_rate or sle.outgoing_rate or self.wh_data.valuation_rate]
			)

		# running stock value is rounded to currency precision, the queue keeps the exact value
		if flt(queue_qty, self.flt_precision):
			self.wh_data.valuation_rate = queue_value / queue_qty

	def is_return_purchase_entry(self, sle):
		if self.skip_serial_batch_valuation:
			return False

		if sle.voucher_type in ["Purchase Invoice", "Purchase Receipt", "Subcontracting Receipt"]:
			return frappe.get_cached_value(sle.voucher_type, sle.voucher_no, "is_return")

		return False

	def update_batched_values(self, sle):
		from erpnext.stock.serial_batch_bundle import BatchNoValuation

		incoming_rate = flt(sle.incoming_rate)
		actual_qty = flt(sle.actual_qty)

		self.wh_data.qty_after_transaction = round_off_if_near_zero(
			self.wh_data.qty_after_transaction + actual_qty
		)

		if actual_qty > 0:
			stock_value_difference = incoming_rate * actual_qty
		else:
			new_sle = copy.deepcopy(sle)

			new_sle.qty = new_sle.actual_qty
			new_sle.batch_nos = frappe._dict({new_sle.batch_no: new_sle})
			batch_obj = BatchNoValuation(
				sle=new_sle,
				warehouse=new_sle.get("warehouse"),
				item_code=new_sle.get("item_code"),
			)

			outgoing_rate = batch_obj.get_incoming_rate()

			if outgoing_rate is None:
				# This can *only* happen if qty available for the batch is zero.
				# in such case fall back various other rates.
				# future entries will correct the overall accounting as each
				# batch individually uses moving average rates.
				outgoing_rate = self.get_fallback_rate(sle)

			stock_value_difference = outgoing_rate * actual_qty

		self.wh_data.stock_value = round_off_if_near_zero(self.wh_data.stock_value + stock_value_difference)
		if self.wh_data.qty_after_transaction:
			self.wh_data.valuation_rate = self.wh_data.stock_value / self.wh_data.qty_after_transaction

	def check_if_allow_zero_valuation_rate(self, voucher_type, voucher_detail_no):
		ref_item_dt = ""

		if voucher_type == "Stock Entry":
			ref_item_dt = voucher_type + " Detail"
		elif voucher_type in ["Purchase Invoice", "Sales Invoice", "Delivery Note", "Purchase Receipt"]:
			ref_item_dt = voucher_type + " Item"

		if ref_item_dt:
			return frappe.db.get_value(ref_item_dt, voucher_detail_no, "allow_zero_valuation_rate")
		else:
			return 0

	def get_fallback_rate(self, sle) -> float:
		"""When exact incoming rate isn't available use any of other "average" rates as fallback.
		This should only get used for negative stock."""
		self.flush_sle_updates()
		return get_valuation_rate(
			sle.item_code,
			sle.warehouse,
			sle.voucher_type,
			sle.voucher_no,
			self.allow_zero_rate,
			currency=erpnext.get_company_currency(sle.company),
			company=sle.company,
			posting_datetime=sle.posting_datetime,
			creation=sle.creation,
		)

	def get_sle_before_datetime(self, args):
		"""get previous stock ledger entry before current time-bucket"""
		sle = get_stock_ledger_entries(args, "<", "desc", "limit 1", for_update=False)
		sle = sle[0] if sle else frappe._dict()
		return sle

	def get_sle_after_datetime(self, args):
		"""get Stock Ledger Entries after a particular datetime, for reposting"""
		return get_stock_ledger_entries(args, ">", "asc", for_update=True, check_serial_no=False)

	def raise_exceptions(self):
		msg_list = []
		for warehouse, exceptions in self.exceptions.items():
			deficiency = min(e["diff"] for e in exceptions)

			if (
				exceptions[0]["voucher_type"],
				exceptions[0]["voucher_no"],
			) in frappe.local.flags.currently_saving:
				msg = _("{0} units of {1} needed in {2} to complete this transaction.").format(
					frappe.bold(abs(deficiency)),
					frappe.get_desk_link("Item", exceptions[0]["item_code"], show_title_with_name=True),
					frappe.get_desk_link("Warehouse", warehouse),
				)
			else:
				msg = _(
					"{0} units of {1} needed in {2} on {3} {4} for {5} to complete this transaction."
				).format(
					frappe.bold(abs(deficiency)),
					frappe.get_desk_link("Item", exceptions[0]["item_code"], show_title_with_name=True),
					frappe.get_desk_link("Warehouse", warehouse),
					exceptions[0]["posting_date"],
					exceptions[0]["posting_time"],
					frappe.get_desk_link(exceptions[0]["voucher_type"], exceptions[0]["voucher_no"]),
				)

			if msg:
				reserved_stock = self.get_reserved_stock(exceptions[0]["item_code"], warehouse)
				if reserved_stock:
					allowed_qty = flt(
						abs(exceptions[0]["actual_qty"]) - abs(exceptions[0]["diff"]), self.flt_precision
					)

					if allowed_qty > 0:
						msg = _(
							"{0} As {1} units are reserved for other sales orders, you are allowed to consume only {2} units."
						).format(msg, frappe.bold(reserved_stock), frappe.bold(allowed_qty))
					else:
						msg = _(
							"{0} As the full stock is reserved for other transactions, you're not allowed to consume the stock."
						).format(msg)

				msg_list.append(msg)

		if msg_list:
			message = "\n\n".join(msg_list)
			if self.verbose:
				frappe.throw(message, NegativeStockError, title=_("Insufficient Stock"))
			else:
				raise NegativeStockError(message)

	def update_bin(self):
		from erpnext.stock.bin_state import get_state_values

		for (item_code, warehouse), data in self.prev_sle_dict.items():
			bin_name = get_or_make_bin(item_code, warehouse)

			updated_values = get_state_values(data)
			if data.valuation_rate is None:
				updated_values.pop("valuation_rate")

			if not self.args.get("cancelled"):
				updated_values["last_posting_datetime"] = data.posting_datetime

			update_bin_columns(bin_name, updated_values)

		self.reset_bin_without_stock_ledger_entries()

	def update_back_dated_bin(self):
		from erpnext.stock.bin_state import update_back_dated_bin_state

		item_code, warehouse = self.args.item_code, self.args.warehouse
		entry = self.prev_sle_dict.get((item_code, warehouse)) if not self.args.cancelled else None
		update_back_dated_bin_state(
			item_code,
			warehouse,
			entry or self.args.get("cancelled_entry") or frappe._dict(),
			self.valuation_method,
		)

	def request_bin_repost(self):
		from erpnext.stock.bin_state import request_repost

		request_repost(
			self.args.item_code,
			self.args.warehouse,
			get_combine_datetime(self.args.posting_date, self.args.posting_time),
		)

	def set_bin_states_from_ledger(self):
		from erpnext.stock.bin_state import set_bin_state_from_ledger

		for item_code, warehouse in sorted(self.distinct_dependant_item_wh):
			set_bin_state_from_ledger(item_code, warehouse)

	def reset_bin_without_stock_ledger_entries(self):
		"""Reset the bin when its ledger has no entries left, prev_sle_dict never covers that case."""
		item_code, warehouse = self.args.get("item_code"), self.args.get("warehouse")
		if not item_code or not warehouse or (item_code, warehouse) in self.prev_sle_dict:
			return

		if frappe.db.exists(
			"Stock Ledger Entry", {"item_code": item_code, "warehouse": warehouse, "is_cancelled": 0}
		):
			return

		bin_name = frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse})
		if not bin_name:
			return

		update_bin_columns(bin_name, {"actual_qty": 0.0, "stock_value": 0.0, "valuation_rate": 0.0})


def get_valuation_values(sle):
	return (
		*(flt(sle.get(fieldname), STORED_RATE_PRECISION) for fieldname in VALUATION_FIELDS),
		sle.get("stock_queue") or "",
	)


def get_sle_against_current_voucher(kwargs):
	# Match on the row's stored posting_datetime. Re-deriving it from posting_date and posting_time
	# makes rows whose stored value differs unmatchable, so the voucher gets reposted against nothing.
	if kwargs.get("name") and not kwargs.get("posting_datetime"):
		kwargs["posting_datetime"] = frappe.db.get_value(
			"Stock Ledger Entry", kwargs.get("name"), "posting_datetime"
		)

	if not kwargs.get("posting_datetime"):
		kwargs["posting_datetime"] = get_combine_datetime(kwargs.posting_date, kwargs.posting_time)
	doctype = frappe.qb.DocType("Stock Ledger Entry")

	query = (
		frappe.qb.from_(doctype)
		.select("*")
		.where(
			(doctype.item_code == kwargs.item_code)
			& (doctype.warehouse == kwargs.warehouse)
			& (doctype.is_cancelled == 0)
			& (doctype.posting_datetime == kwargs.posting_datetime)
		)
		.orderby(doctype.creation, order=Order.asc)
		.for_update()
	)

	if not kwargs.get("cancelled"):
		query = query.where(doctype.creation == kwargs.creation)

	if frappe.db.db_type == "mariadb":
		query = query.force_index("item_code_warehouse_posting_datetime_creation_index")

	return query.run(as_dict=True)


def get_previous_sle_of_current_voucher(args, operator="<", exclude_current_voucher=False):
	"""get stock ledger entries filtered by specific posting datetime conditions"""

	if not args.get("posting_date"):
		args["posting_datetime"] = "1900-01-01 00:00:00"

	if not args.get("posting_datetime"):
		args["posting_datetime"] = get_combine_datetime(args["posting_date"], args["posting_time"])

	sle_doctype = frappe.qb.DocType("Stock Ledger Entry")
	posting_datetime = args.get("posting_datetime")

	datetime_conditions = {
		"<": sle_doctype.posting_datetime < posting_datetime,
		"<=": sle_doctype.posting_datetime <= posting_datetime,
		">": sle_doctype.posting_datetime > posting_datetime,
		">=": sle_doctype.posting_datetime >= posting_datetime,
	}
	if operator not in datetime_conditions:
		frappe.throw(_("Invalid operator {0}").format(operator))

	datetime_condition = datetime_conditions[operator]

	query = (
		frappe.qb.from_(sle_doctype)
		.select(sle_doctype.star, sle_doctype.posting_datetime.as_("timestamp"))
		.where(
			(sle_doctype.item_code == args.get("item_code"))
			& (sle_doctype.warehouse == args.get("warehouse"))
			& (sle_doctype.is_cancelled == 0)
		)
		.orderby(sle_doctype.posting_datetime, order=Order.desc)
		.orderby(sle_doctype.creation, order=Order.desc)
		.orderby(sle_doctype.name, order=Order.desc)
		.limit(1)
		.for_update()
	)

	if exclude_current_voucher:
		query = query.where(sle_doctype.voucher_no != args.get("voucher_no"))

	elif operator == "<" and args.get("creation") and args.get("sle_id") and not args.get("cancelled"):
		# creation only breaks ties at the same posting_datetime. Applying it to earlier rows too
		# would skip a backdated SLE that a concurrent submit created just after this one.
		datetime_condition = (sle_doctype.posting_datetime < posting_datetime) | (
			(sle_doctype.posting_datetime == posting_datetime) & (sle_doctype.creation < args.get("creation"))
		)

	sle = query.where(datetime_condition).run(as_dict=True)

	return sle[0] if sle else frappe._dict()


def get_previous_sle(args, for_update=False, extra_cond=None, for_report=False):
	"""
	get the last sle on or before the current time-bucket,
	to get actual qty before transaction, this function
	is called from various transaction like stock entry, reco etc

	args = {
	        "item_code": "ABC",
	        "warehouse": "XYZ",
	        "posting_date": "2012-12-12",
	        "posting_time": "12:00",
	        "sle": "name of reference Stock Ledger Entry"
	}
	"""
	args["name"] = args.get("sle", None) or ""
	sle = get_stock_ledger_entries(
		args, "<=", "desc", "limit 1", for_update=for_update, extra_cond=extra_cond, for_report=for_report
	)
	return sle and sle[0] or {}


def get_stock_ledger_entries(
	previous_sle,
	operator=None,
	order="desc",
	limit=None,
	for_update=False,
	debug=False,
	check_serial_no=True,
	extra_cond=None,
	for_report=False,
	fields=None,
):
	"""get stock ledger entries filtered by specific posting datetime conditions"""
	conditions = f" and posting_datetime {operator} %(posting_datetime)s"

	if item_code := previous_sle.get("item_code"):
		if isinstance(item_code, list | tuple):
			conditions += " and item_code in %(item_code)s"
		else:
			conditions += " and item_code = %(item_code)s"

	if warehouse := previous_sle.get("warehouse"):
		if isinstance(warehouse, list | tuple):
			conditions += " and warehouse in %(warehouse)s"

		else:
			conditions += " and warehouse = %(warehouse)s"

	if check_serial_no and previous_sle.get("serial_no"):
		# conditions += " and serial_no like {}".format(frappe.db.escape('%{0}%'.format(previous_sle.get("serial_no"))))
		serial_no = previous_sle.get("serial_no")
		# lower() both sides so the match is case-insensitive on postgres too (MariaDB's collation
		# already is); a no-op on MariaDB. The set is already narrowed by item_code/warehouse, so the
		# functional comparison does not cost an index here.
		conditions += (
			""" and
			(
				lower(serial_no) = lower({})
				or lower(serial_no) like lower({})
				or lower(serial_no) like lower({})
				or lower(serial_no) like lower({})
			)
		"""
		).format(
			frappe.db.escape(serial_no),
			frappe.db.escape(f"{serial_no}\n%"),
			frappe.db.escape(f"%\n{serial_no}"),
			frappe.db.escape(f"%\n{serial_no}\n%"),
		)

	if not previous_sle.get("posting_datetime"):
		# Derive only when the caller has not supplied the stored posting_datetime. Re-deriving it
		# would shift the boundary for rows whose stored value differs from posting_date + posting_time.
		if not previous_sle.get("posting_date"):
			previous_sle["posting_datetime"] = "1900-01-01 00:00:00"
		else:
			posting_time = previous_sle.get("posting_time")
			if not posting_time:
				posting_time = "00:00:00"

			previous_sle["posting_datetime"] = get_combine_datetime(
				previous_sle["posting_date"], posting_time
			)

	if operator in (">", "<=") and previous_sle.get("name"):
		conditions += " and name!=%(name)s"

	if extra_cond:
		conditions += f"{extra_cond}"

	if for_report and previous_sle.get("project"):
		conditions += " and project = %(project)s"

	select_fields = ", ".join(f"`{field}`" for field in fields) if fields else "*"

	# nosemgrep
	return frappe.db.sql(
		"""
		select {select_fields}, posting_datetime as "timestamp"
		from `tabStock Ledger Entry`
		where is_cancelled = 0
		{conditions}
		order by posting_datetime {order}, creation {order}, name {order}
		{limit} {for_update}""".format(
			select_fields=select_fields,
			conditions=conditions,
			limit=limit or "",
			for_update=for_update and "for update" or "",
			order=order,
		),
		previous_sle,
		as_dict=1,
		debug=debug,
	)


def get_sle_entries_by_names(names):
	"""Fetch and lock complete stock ledger entry rows for the given names."""
	if not names:
		return []

	# nosemgrep
	return frappe.db.sql(
		"""
		select *, posting_datetime as "timestamp"
		from `tabStock Ledger Entry`
		where name in %(names)s and is_cancelled = 0
		for update""",
		{"names": names},
		as_dict=1,
	)


def get_sle_by_voucher_detail_no(voucher_detail_no):
	return frappe.get_all(
		"Stock Ledger Entry",
		filters={
			"voucher_detail_no": voucher_detail_no,
			"is_cancelled": 0,
			"dependant_sle_voucher_detail_no": ("is", "not set"),
		},
		fields=["item_code", "warehouse", "posting_date", "posting_time", "posting_datetime", "creation"],
	)


def get_next_linked_rate_entry(sle):
	table = frappe.qb.DocType("Stock Ledger Entry")
	posting_datetime = get_datetime(sle.posting_datetime)
	entries = (
		frappe.qb.from_(table)
		.select(
			table.item_code,
			table.warehouse,
			table.posting_date,
			table.posting_time,
			table.posting_datetime,
			table.creation,
		)
		.where(
			(table.item_code == sle.item_code)
			& (table.warehouse == sle.warehouse)
			& (table.is_cancelled == 0)
			& (table.recalculate_rate == 1)
			& table.voucher_type.isin(LINKED_RATE_VOUCHER_TYPES)
			& (
				(table.posting_datetime > posting_datetime)
				| ((table.posting_datetime == posting_datetime) & (table.creation > sle.creation))
			)
		)
		.orderby(table.posting_datetime)
		.orderby(table.creation)
		.limit(1)
	).run(as_dict=True)

	return entries[0] if entries else None


def get_open_repost_datetimes(item_code, warehouse, exclude):
	riv = frappe.qb.DocType("Repost Item Valuation")
	sle = frappe.qb.DocType("Stock Ledger Entry")
	repost_datetime = CombineDatetime(riv.posting_date, riv.posting_time)
	is_open = (
		(riv.docstatus == 1)
		& riv.status.isin(OPEN_REPOST_STATUSES)
		& (riv.repost_only_accounting_ledgers == 0)
		& (riv.name != exclude)
	)

	item_reposts = (
		frappe.qb.from_(riv)
		.select(repost_datetime)
		.where(
			is_open
			& (riv.based_on == "Item and Warehouse")
			& (riv.item_code == item_code)
			& (riv.warehouse == warehouse)
		)
	)
	transaction_reposts = (
		frappe.qb.from_(riv)
		.inner_join(sle)
		.on((sle.voucher_type == riv.voucher_type) & (sle.voucher_no == riv.voucher_no))
		.select(repost_datetime)
		.where(
			is_open
			& (riv.based_on == "Transaction")
			& (sle.item_code == item_code)
			& (sle.warehouse == warehouse)
		)
	)

	return [get_datetime(row[0]) for row in [*item_reposts.run(), *transaction_reposts.run()] if row[0]]


def get_prior_ledger_condition(table, posting_datetime, creation):
	"""Restrict a ledger lookup to the entries that precede a voucher in ledger order."""
	if creation:
		return (table.posting_datetime < posting_datetime) | (
			(table.posting_datetime == posting_datetime) & (table.creation < creation)
		)
	return table.posting_datetime <= posting_datetime


def get_valuation_rate(
	item_code,
	warehouse,
	voucher_type,
	voucher_no,
	allow_zero_rate=False,
	currency=None,
	company=None,
	fallbacks=True,
	raise_error_if_no_rate=True,
	batch_no=None,
	serial_and_batch_bundle=None,
	posting_datetime=None,
	creation=None,
):
	from erpnext.stock.serial_batch_bundle import BatchNoValuation

	if not company:
		company = frappe.get_cached_value("Warehouse", warehouse, "company")

	if warehouse and batch_no and frappe.db.get_value("Batch", batch_no, "use_batchwise_valuation"):
		table = frappe.qb.DocType("Stock Ledger Entry")
		query = (
			frappe.qb.from_(table)
			.select(Sum(table.stock_value_difference) / NullIf(Sum(table.actual_qty), 0))
			.where(
				(table.item_code == item_code)
				& (table.warehouse == warehouse)
				& (table.batch_no == batch_no)
				& (table.is_cancelled == 0)
			)
		)
		if voucher_no:
			# Comparing against a None voucher_no yields NULL, which filters out every row
			query = query.where((table.voucher_no != voucher_no) | (table.voucher_type != voucher_type))

		if posting_datetime:
			query = query.where(get_prior_ledger_condition(table, posting_datetime, creation))

		last_valuation_rate = query.run()
		if last_valuation_rate and last_valuation_rate[0][0] is not None:
			return flt(last_valuation_rate[0][0])

	# Get moving average rate of a specific batch number
	if warehouse and serial_and_batch_bundle:
		bundle = frappe.get_value(
			"Serial and Batch Bundle",
			serial_and_batch_bundle,
			["total_qty", "posting_datetime"],
			as_dict=True,
		)
		batch_obj = BatchNoValuation(
			sle=frappe._dict(
				{
					"item_code": item_code,
					"warehouse": warehouse,
					"actual_qty": -abs(flt(bundle.total_qty)),
					"serial_and_batch_bundle": serial_and_batch_bundle,
					"posting_datetime": bundle.posting_datetime,
				}
			)
		)

		return batch_obj.get_incoming_rate()

	# Get valuation rate from last sle for the same item and warehouse
	sle_entry = frappe.qb.DocType("Stock Ledger Entry")
	last_sle_query = (
		frappe.qb.from_(sle_entry)
		.select(sle_entry.valuation_rate)
		.where(
			(sle_entry.item_code == item_code)
			& (sle_entry.warehouse == warehouse)
			& (sle_entry.valuation_rate >= 0)
			& (sle_entry.is_cancelled == 0)
		)
		.orderby(sle_entry.posting_datetime, order=frappe.qb.desc)
		.orderby(sle_entry.creation, order=frappe.qb.desc)
		.orderby(sle_entry.name, order=frappe.qb.desc)
		.limit(1)
	)
	if voucher_no:
		# Comparing against a None voucher_no yields NULL, which filters out every row
		last_sle_query = last_sle_query.where(
			~((sle_entry.voucher_no == voucher_no) & (sle_entry.voucher_type == voucher_type))
		)

	if posting_datetime:
		last_sle_query = last_sle_query.where(
			get_prior_ledger_condition(sle_entry, posting_datetime, creation)
		)

	if last_valuation_rate := last_sle_query.run():
		return flt(last_valuation_rate[0][0])

	if fallbacks:
		# If negative stock allowed, and item delivered without any incoming entry,
		# system does not found any SLE, then take valuation rate from Item
		if rate := (
			frappe.db.get_value("Item", item_code, "valuation_rate")
			or frappe.db.get_value("Item", item_code, "standard_rate")
			or get_buying_price_per_stock_uom(item_code, currency)
		):
			return flt(rate)

	if (
		not allow_zero_rate
		and raise_error_if_no_rate
		and cint(erpnext.is_perpetual_inventory_enabled(company))
	):
		throw_valuation_rate_missing(item_code, voucher_type, voucher_no, fallbacks)


def throw_valuation_rate_missing(item_code, voucher_type, voucher_no, fallbacks=True):
	"""Tell the user how to give the item a valuation rate."""
	form_link = get_link_to_form("Item", item_code)

	message = _("Valuation Rate for the Item {0}, is required to do accounting entries for {1} {2}.").format(
		form_link, voucher_type, voucher_no
	)
	message += "<br><br>" + _("Here are the options to proceed:")
	solutions = (
		"<li>"
		+ _(
			"If the item is transacting as a Zero Valuation Rate item in this entry, please enable 'Allow Zero Valuation Rate' in the {0} Item table."
		).format(voucher_type)
		+ "</li>"
	)
	solutions += (
		"<li>"
		+ _("If not, you can Cancel / Submit this entry")
		+ " {} ".format(frappe.bold(_("after")))
		+ _("performing either one below:")
		+ "</li>"
	)
	sub_solutions = "<ul><li>" + _("Create an incoming stock transaction for the Item.") + "</li>"
	if fallbacks:
		sub_solutions += "<li>" + _("Mention Valuation Rate in the Item master.") + "</li></ul>"
	else:
		sub_solutions += (
			"<li>"
			+ _("Enter the Incoming Rate (Costing) in the {0} Item table.").format(voucher_type)
			+ "</li></ul>"
		)
	msg = message + solutions + sub_solutions + "</li>"

	frappe.throw(msg=msg, title=_("Valuation Rate Missing"))


def get_buying_price_per_stock_uom(item_code, currency):
	"""A buying Item Price of the item, converted from the price's UOM to the stock UOM."""
	from erpnext.stock.get_item_details import get_conversion_factor

	price = frappe.db.get_value(
		"Item Price",
		{"item_code": item_code, "buying": 1, "currency": currency},
		["price_list_rate", "uom"],
		as_dict=True,
	)
	if not price:
		return 0.0

	return flt(price.price_list_rate) / get_conversion_factor(item_code, price.uom)["conversion_factor"]


def update_qty_in_future_sle(args, allow_negative_stock=False):
	"""Recalculate Qty after Transaction in future SLEs based on current SLE."""
	qty_shift = args.actual_qty

	posting_datetime = get_combine_datetime(args["posting_date"], args["posting_time"])
	args["posting_datetime"] = posting_datetime

	# find difference/shift in qty caused by stock reconciliation
	if args.voucher_type == "Stock Reconciliation":
		qty_shift = get_stock_reco_qty_shift(args)

	shift = get_qty_shift(args, qty_shift)
	shift.run(get_future_qty_update_query(args, qty_shift))

	validate_negative_qty_in_future_sle(args, allow_negative_stock, negative_sle=shift.first_negative)
	return shift


def get_qty_shift(args, qty_shift):
	from erpnext.stock.period_balance.qty_shift import PeriodQtyShift, is_period_shift_used

	if is_period_shift_used(args):
		return PeriodQtyShift(args, qty_shift)

	return FutureQtyShift(args, qty_shift)


def get_future_qty_update_query(args, qty_shift):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = frappe.qb.update(sle).where(sle.is_cancelled == 0)
	new_qty = sle.qty_after_transaction + qty_shift
	valuation_method = get_valuation_method(args.get("item_code"), args.get("company"))

	if valuation_method == "Standard Cost":
		# Standard Cost inventory is always carried at the standard rate, so a backdated entry only
		# shifts future balances — no full repost is needed. Update qty and value in place:
		# stock_value = qty_after_transaction * standard rate, which is constant across this range
		# (a rate change posts a reconciliation that bounds it). stock_value_difference is unchanged
		# because every future balance shifts by the same amount; the bounding reconciliation is
		# not shifted and gets its difference recomputed by the repost queued for it.
		from erpnext.stock.doctype.item_standard_cost.item_standard_cost import get_item_standard_rate

		standard_rate = flt(
			get_item_standard_rate(args.get("item_code"), args.get("company"), args.get("posting_date"))
		)

		# Set stock_value before qty_after_transaction: MariaDB evaluates SET left-to-right with the
		# already-updated values, so stock_value must be computed while qty still holds its pre-shift
		# value. (Postgres uses pre-update values throughout, so the result is the same either way.)
		query = query.set(sle.stock_value, new_qty * standard_rate)
	else:
		query = set_value_shift_in_future_sle(query, sle, args, new_qty, valuation_method)

	return query.set(sle.qty_after_transaction, new_qty)


class FutureQtyShift:
	PAGE_SIZE = 1000

	def __init__(self, args, qty_shift):
		self.args = args
		self.qty_shift = flt(qty_shift)
		self.posting_datetime = get_datetime(args.posting_datetime)
		self.creation = args.get("creation") if not args.get("is_cancelled") else None
		self.first_negative = []
		self.batches = None
		self.from_datetime = self.posting_datetime
		self.to_datetime = None
		self.reco = None
		self.has_later_entries = False

	def run(self, update_query):
		table = frappe.qb.DocType("Stock Ledger Entry")
		for page in self.get_pages():
			names, reached_reco = self.read_page(page)
			if names:
				update_query.where(table.name.isin(names)).run()

			if reached_reco:
				return

	def get_pages(self):
		last = None
		while True:
			page = self.get_page(last)
			if not page:
				return

			yield page
			if len(page) < self.PAGE_SIZE:
				return

			last = page[-1]

	def get_page(self, last):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		query = (
			frappe.qb.from_(sle)
			.select(*FUTURE_SHIFT_FIELDS)
			.where(
				(sle.item_code == self.args.get("item_code"))
				& (sle.warehouse == self.args.get("warehouse"))
				& (sle.is_cancelled == 0)
				& (sle.posting_datetime >= self.from_datetime)
			)
			.orderby(sle.posting_datetime)
			.orderby(sle.creation)
			.orderby(sle.name)
			.limit(self.PAGE_SIZE)
			.for_update()
		)
		if last:
			query = query.where(get_after_entry_condition(sle, last))
		if self.to_datetime:
			query = query.where(sle.posting_datetime < self.to_datetime)

		if frappe.db.db_type == "mariadb":
			query = query.force_index("item_code_warehouse_posting_datetime_creation_index")

		return query.run(as_dict=True)

	def read_page(self, page):
		names = []
		balance_setting_bundles = self.get_balance_setting_bundles(page)
		for row in page:
			is_later = self.is_later(row)
			self.has_later_entries |= is_later
			if self.is_reco_candidate(row, is_later) and self.is_balance_setting(
				row, balance_setting_bundles
			):
				self.reco = row
				return names, True

			if is_later:
				names.append(row.name)
				row.qty_after_transaction = flt(flt(row.qty_after_transaction) + self.qty_shift, 9)

			self.check_negative(row)

		return names, False

	def is_later(self, row):
		posting_datetime = get_datetime(row.posting_datetime)
		if posting_datetime != self.posting_datetime:
			return posting_datetime > self.posting_datetime

		return bool(self.creation) and get_datetime(row.creation) > get_datetime(self.creation)

	def is_reco_candidate(self, row, is_later):
		if row.voucher_type != "Stock Reconciliation" or row.voucher_no == self.args.get("voucher_no"):
			return False

		return is_later or bool(self.args.get("is_cancelled"))

	def is_balance_setting(self, row, balance_setting_bundles):
		if not is_batch_reco(row):
			return True

		batches = self.get_batches()
		return row.batch_no in batches or row.serial_and_batch_bundle in balance_setting_bundles

	def get_batches(self):
		if self.batches is None:
			self.batches = set(get_batches_of_entry(self.args))

		return self.batches

	def get_balance_setting_bundles(self, page):
		bundles = [
			row.serial_and_batch_bundle
			for row in page
			if row.voucher_type == "Stock Reconciliation"
			and row.serial_and_batch_bundle
			and is_batch_reco(row)
		]
		if not bundles or not self.get_batches():
			return set()

		entry = frappe.qb.DocType("Serial and Batch Entry")
		return set(
			frappe.qb.from_(entry)
			.select(entry.parent)
			.distinct()
			.where(
				entry.parent.isin(bundles)
				& (entry.warehouse == self.args.get("warehouse"))
				& entry.batch_no.isin(list(self.get_batches()))
				& (entry.voucher_type == "Stock Reconciliation")
			)
			.run(pluck=True)
		)

	def check_negative(self, row):
		if self.first_negative or row.voucher_no == self.args.get("voucher_no"):
			return

		if flt(row.qty_after_transaction) < 0:
			self.first_negative = [row]


FUTURE_SHIFT_FIELDS = (
	"name",
	"posting_date",
	"posting_time",
	"posting_datetime",
	"creation",
	"voucher_type",
	"voucher_no",
	"qty_after_transaction",
	"has_batch_no",
	"batch_no",
	"serial_and_batch_bundle",
)


def get_after_entry_condition(table, entry):
	return (table.posting_datetime > entry.posting_datetime) | (
		(table.posting_datetime == entry.posting_datetime)
		& (
			(table.creation > entry.creation)
			| ((table.creation == entry.creation) & (table.name > entry.name))
		)
	)


def set_value_shift_in_future_sle(query, sle, args, new_qty, valuation_method):
	value_shift = get_value_shift_for_future_sle(args)
	if not value_shift:
		return query

	new_value = sle.stock_value + value_shift
	new_rate = Case().when(new_qty != 0, new_value / new_qty).else_(sle.valuation_rate)

	if valuation_method in ("FIFO", "LIFO") and not (args.has_serial_no or args.has_batch_no):
		query = query.set(sle.stock_queue, Concat("[[", new_qty, ", ", new_rate, "]]"))

	return query.set(sle.valuation_rate, new_rate).set(sle.stock_value, new_value)


def get_value_shift_for_future_sle(args):
	from erpnext.controllers.stock_controller import future_sle_exists

	if not future_sle_exists(args):
		return 0.0

	if not args.get("is_cancelled"):
		return flt(frappe.db.get_value("Stock Ledger Entry", args.name, "stock_value_difference"))

	return -get_stock_value_difference_of_cancelled_entry(args)


def get_stock_value_difference_of_cancelled_entry(args):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	entry = (
		frappe.qb.from_(sle)
		.select(sle.stock_value_difference)
		.where(
			(sle.voucher_type == args.voucher_type)
			& (sle.voucher_no == args.voucher_no)
			& (sle.voucher_detail_no == args.voucher_detail_no)
			& (sle.item_code == args.item_code)
			& (sle.warehouse == args.warehouse)
			& (sle.is_cancelled == 1)
			& (sle.name != args.name)
			& (sle.actual_qty * flt(args.actual_qty) <= 0)
		)
		.orderby(sle.creation, order=Order.desc)
		.limit(1)
	).run()

	return flt(entry[0][0]) if entry else 0.0


def get_stock_reco_qty_shift(kwargs):
	stock_reco_qty_shift = 0
	if kwargs.get("serial_and_batch_bundle"):
		# a bundle entry moves its serial and batch nos in and out, on submit and on cancel
		return flt(kwargs.actual_qty)

	if kwargs.get("is_adjustment_entry") and not kwargs.get("is_cancelled"):
		# an adjustment entry moves stock rather than setting a balance, which the reset of an
		# Adjustment Entry does in several entries of one voucher
		return flt(kwargs.actual_qty)

	if kwargs.get("is_cancelled"):
		if kwargs.get("previous_qty_after_transaction"):
			# get qty (balance) that was set at submission
			last_balance = kwargs.get("previous_qty_after_transaction")
			stock_reco_qty_shift = flt(kwargs.qty_after_transaction) - flt(last_balance)
		else:
			stock_reco_qty_shift = flt(kwargs.actual_qty)

	else:
		# reco is being submitted
		last_balance = get_previous_sle_of_current_voucher(kwargs, "<=", exclude_current_voucher=True).get(
			"qty_after_transaction"
		)

		if last_balance is not None:
			stock_reco_qty_shift = flt(kwargs.qty_after_transaction) - flt(last_balance)
		else:
			stock_reco_qty_shift = kwargs.qty_after_transaction

	return stock_reco_qty_shift


def get_next_reco_datetime_condition(sle, kwargs):
	current_datetime = get_combine_datetime(kwargs.get("posting_date"), kwargs.get("posting_time"))

	if kwargs.get("is_cancelled"):
		return sle.posting_datetime >= current_datetime

	return (sle.posting_datetime > current_datetime) | (
		(sle.posting_datetime == current_datetime) & (sle.creation > kwargs.get("creation"))
	)


def get_next_stock_reco(kwargs):
	"""Returns next nearest stock reconciliaton's details."""

	sle = frappe.qb.DocType("Stock Ledger Entry")

	query = (
		frappe.qb.from_(sle)
		.select(
			sle.name,
			sle.posting_date,
			sle.posting_time,
			sle.creation,
			sle.voucher_no,
			sle.item_code,
			sle.batch_no,
			sle.serial_and_batch_bundle,
			sle.actual_qty,
			sle.has_batch_no,
		)
		.where(
			(sle.item_code == kwargs.get("item_code"))
			& (sle.warehouse == kwargs.get("warehouse"))
			& (sle.voucher_type == "Stock Reconciliation")
			& (sle.voucher_no != kwargs.get("voucher_no"))
			& (sle.is_cancelled == 0)
			& get_next_reco_datetime_condition(sle, kwargs)
		)
		.orderby(sle.posting_datetime)
		.orderby(sle.creation)
		.limit(1)
	)

	if frappe.db.db_type == "mariadb":
		query = query.force_index("item_code_warehouse_posting_datetime_creation_index").for_update()

	from erpnext.stock.period_balance.qty_shift import get_next_stock_reco_from_periods, is_period_lookup_used

	if is_period_lookup_used(kwargs.get("item_code")):
		return get_next_stock_reco_from_periods(query, sle, kwargs)

	next_reco = query.run(as_dict=True)
	if next_reco and is_batch_reco(next_reco[0]):
		next_reco = query.where(get_balance_setting_reco_condition(sle, kwargs)).run(as_dict=True)

	return next_reco


def is_batch_reco(reco):
	return bool(reco.has_batch_no or reco.batch_no)


def get_balance_setting_reco_condition(sle, kwargs):
	condition = (sle.has_batch_no == 0) & (Coalesce(sle.batch_no, "") == "")
	batches = get_batches_of_entry(kwargs)
	if not batches:
		return condition

	entry = frappe.qb.DocType("Serial and Batch Entry")
	bundles_counting_batches = (
		frappe.qb.from_(entry)
		.select(entry.parent)
		.where(
			(entry.warehouse == kwargs.get("warehouse"))
			& (entry.batch_no.isin(batches))
			& (entry.voucher_type == "Stock Reconciliation")
		)
	)

	return condition | sle.batch_no.isin(batches) | sle.serial_and_batch_bundle.isin(bundles_counting_batches)


def get_batches_of_entry(kwargs):
	batches = {kwargs.get("batch_no")} - {None, ""}
	if kwargs.get("serial_and_batch_bundle"):
		batches.update(
			frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": kwargs.get("serial_and_batch_bundle"), "batch_no": ("is", "set")},
				pluck="batch_no",
			)
		)

	return list(batches)


def validate_negative_qty_in_future_sle(args, allow_negative_stock=False, negative_sle=None):
	if (
		args.voucher_type == "Stock Reconciliation"
		and args.actual_qty < 0
		and args.get("serial_and_batch_bundle")
		and flt(frappe.db.get_value("Stock Reconciliation Item", args.voucher_detail_no, "qty")) > 0
	):
		return

	if allow_negative_stock or is_negative_stock_allowed(item_code=args.item_code):
		if not allow_negative_stock and is_reserved_stock_drawn(args):
			validate_reserved_stock(args)
		return

	if args.actual_qty >= 0 and args.voucher_type != "Stock Reconciliation":
		return

	neg_sle = negative_sle if negative_sle is not None else get_future_sle_with_negative_qty(args)

	if is_negative_with_precision(neg_sle):
		message = _("{0} units of {1} needed in {2} on {3} {4} for {5} to complete this transaction.").format(
			abs(neg_sle[0]["qty_after_transaction"]),
			frappe.get_desk_link("Item", args.item_code, show_title_with_name=True),
			frappe.get_desk_link("Warehouse", args.warehouse),
			neg_sle[0]["posting_date"],
			neg_sle[0]["posting_time"],
			frappe.get_desk_link(neg_sle[0]["voucher_type"], neg_sle[0]["voucher_no"]),
		)

		frappe.throw(message, NegativeStockError, title=_("Insufficient Stock"))

	if args.batch_no:
		neg_batch_sle = get_future_sle_with_negative_batch_qty(args)
		if is_negative_with_precision(neg_batch_sle, is_batch=True):
			message = _(
				"{0} units of {1} needed in {2} on {3} {4} for {5} to complete this transaction."
			).format(
				abs(neg_batch_sle[0]["cumulative_total"]),
				frappe.get_desk_link("Batch", args.batch_no),
				frappe.get_desk_link("Warehouse", args.warehouse),
				neg_batch_sle[0]["posting_date"],
				neg_batch_sle[0]["posting_time"],
				frappe.get_desk_link(neg_batch_sle[0]["voucher_type"], neg_batch_sle[0]["voucher_no"]),
			)
			frappe.throw(message, NegativeStockError, title=_("Insufficient Stock for Batch"))

	if args.reserved_stock:
		validate_reserved_stock(args)


def is_reserved_stock_drawn(sle):
	return bool(
		flt(sle.reserved_stock)
		and flt(sle.actual_qty) < 0
		and not sle.get("is_cancelled")
		and not frappe.get_cached_doc("Stock Settings").allow_negative_stock
	)


def is_negative_with_precision(neg_sle, is_batch=False):
	"""
	Returns whether system precision rounded qty is insufficient.
	E.g: -0.0003 in precision 3 (0.000) is sufficient for the user.
	"""

	if not neg_sle:
		return False

	field = "cumulative_total" if is_batch else "qty_after_transaction"
	precision = get_float_precision()
	qty_deficit = flt(neg_sle[0][field], precision)

	return qty_deficit < 0


def get_future_sle_with_negative_qty(sle_args):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	return (
		frappe.qb.from_(sle)
		.select(
			sle.qty_after_transaction,
			sle.posting_date,
			sle.posting_time,
			sle.voucher_type,
			sle.voucher_no,
		)
		.where(
			(sle.item_code == sle_args["item_code"])
			& (sle.warehouse == sle_args["warehouse"])
			& (sle.voucher_no != sle_args["voucher_no"])
			& (sle.posting_datetime >= sle_args["posting_datetime"])
			& (sle.is_cancelled == 0)
			& (sle.qty_after_transaction < 0)
		)
		.orderby(sle.posting_datetime)
		.orderby(sle.creation)
		.limit(1)
	).run(as_dict=1)


def get_future_sle_with_negative_batch_qty(sle_args):
	return frappe.db.sql(  # nosemgrep
		"""
		with batch_ledger as (
			select
				posting_date, posting_time, posting_datetime, voucher_type, voucher_no,
				sum(actual_qty) over (order by posting_datetime, creation) as cumulative_total
			from `tabStock Ledger Entry`
			where
				item_code = %(item_code)s
				and warehouse = %(warehouse)s
				and batch_no=%(batch_no)s
				and is_cancelled = 0
			order by posting_datetime, creation
		)
		select * from batch_ledger
		where
			cumulative_total < 0.0
			and posting_datetime >= %(posting_datetime)s
		limit 1
	""",
		sle_args,
		as_dict=1,
	)


def validate_reserved_stock(kwargs):
	# Qty based validation for non-serial-batch items OR SRE with Reservation Based On Qty.
	precision = get_float_precision()
	balance_qty = _get_stock_balance(kwargs.item_code, kwargs.warehouse)

	diff = flt(balance_qty - kwargs.get("reserved_stock", 0), precision)
	if diff < 0:
		msg = _("{0} units of {1} needed in {2} on {3} {4} to complete this transaction.").format(
			abs(diff),
			frappe.get_desk_link("Item", kwargs.item_code, show_title_with_name=True),
			frappe.get_desk_link("Warehouse", kwargs.warehouse),
			nowdate(),
			nowtime(),
		)
		frappe.throw(msg, title=_("Reserved Stock"))


def is_negative_stock_allowed(*, item_code: str | None = None) -> bool:
	if frappe.get_cached_doc("Stock Settings").allow_negative_stock:
		return True
	if item_code and cint(frappe.get_cached_value("Item", item_code, "allow_negative_stock")):
		return True
	return False


def get_incoming_rate_for_inter_company_transfer(sle) -> float:
	"""
	For inter company transfer, incoming rate is the average of the outgoing rate
	"""
	rate = 0.0

	field = "delivery_note_item" if sle.voucher_type == "Purchase Receipt" else "sales_invoice_item"

	doctype = "Delivery Note Item" if sle.voucher_type == "Purchase Receipt" else "Sales Invoice Item"

	# a return row reaches the delivery row through the receipt row it returns
	child_doctype = sle.voucher_type + " Item"
	detail_no = (
		frappe.get_cached_value(child_doctype, sle.voucher_detail_no, frappe.scrub(child_doctype))
		or sle.voucher_detail_no
	)

	reference_name = frappe.get_cached_value(child_doctype, detail_no, field)
	if sle.voucher_type == "Purchase Receipt" and not reference_name:
		doctype = "Packed Item"
		reference_name = frappe.get_cached_value(
			"Purchase Receipt Item", detail_no, "delivery_note_packed_item"
		)

	if reference_name:
		rate = frappe.get_cached_value(
			doctype,
			reference_name,
			"incoming_rate",
		)

	# the landed cost is added to the stock accepted, not to what leaves transit or was rejected
	rejected_warehouse = frappe.get_cached_value(child_doctype, sle.voucher_detail_no, "rejected_warehouse")
	if sle.actual_qty < 0 or sle.warehouse == rejected_warehouse:
		return rate

	return rate + get_landed_cost_rate(child_doctype, sle.voucher_detail_no, abs(sle.actual_qty))


def get_landed_cost_rate(child_doctype, voucher_detail_no, stock_qty) -> float:
	"""Landed cost of a receipt row per unit of stock_qty."""
	if not stock_qty:
		return 0.0

	lcv_amount = frappe.db.get_value(child_doctype, voucher_detail_no, "landed_cost_voucher_amount")
	return flt(lcv_amount) / stock_qty


def is_internal_transfer(sle):
	data = frappe.db.get_value(
		sle.voucher_type,
		sle.voucher_no,
		["is_internal_supplier", "represents_company", "company"],
		as_dict=True,
	)

	if data.is_internal_supplier and data.represents_company == data.company:
		return True


def get_stock_value_difference(
	item_code, warehouse, posting_date, posting_time, voucher_no=None, voucher_detail_no=None, creation=None
):
	table = frappe.qb.DocType("Stock Ledger Entry")
	posting_datetime = get_combine_datetime(posting_date, posting_time)

	query = (
		frappe.qb.from_(table)
		.select(Sum(table.stock_value_difference).as_("value"))
		.where((table.is_cancelled == 0) & (table.item_code == item_code) & (table.warehouse == warehouse))
	)

	if voucher_detail_no:
		query = query.where(
			(table.voucher_detail_no != voucher_detail_no) | (table.voucher_detail_no.isnull())
		)

	elif voucher_no:
		query = query.where(table.voucher_no != voucher_no)

	query = query.where(get_prior_ledger_condition(table, posting_datetime, creation))

	difference_amount = query.run()
	return flt(difference_amount[0][0]) if difference_amount else 0


@frappe.request_cache
def get_serial_from_sabb(serial_and_batch_bundle):
	return frappe.get_all(
		"Serial and Batch Entry",
		filters={"parent": serial_and_batch_bundle},
		fields=["serial_no", "batch_no", "name", "qty", "incoming_rate"],
		order_by="idx",
	)


def get_incoming_rate_for_serial_and_batch(item_code, row, sn_obj, company):
	if row.serial_no:
		return abs(sn_obj.serial_no_incoming_rate.get(row.serial_no, 0.0))
	else:
		stock_queue = []
		if hasattr(sn_obj, "stock_queue") and sn_obj.stock_queue:
			stock_queue = parse_json(sn_obj.stock_queue)

		val_method = get_valuation_method(item_code, company)

		actual_qty = row.qty
		if (
			stock_queue
			and val_method in ("FIFO", "LIFO")
			and row.batch_no in sn_obj.non_batchwise_valuation_batches
		):
			if actual_qty < 0:
				queue_class = LIFOValuation if val_method == "LIFO" else FIFOValuation
				stock_queue = queue_class(stock_queue)
				_prev_qty, prev_stock_value = stock_queue.get_total_stock_and_value()

				stock_queue.remove_stock(qty=abs(actual_qty))
				_qty, stock_value = stock_queue.get_total_stock_and_value()

				stock_value_difference = stock_value - prev_stock_value
				incoming_rate = abs(flt(stock_value_difference) / abs(flt(actual_qty)))
				stock_queue = stock_queue.state
			else:
				incoming_rate = abs(flt(sn_obj.batch_avg_rate.get(row.batch_no)))
				stock_queue.append([row.qty, incoming_rate])
			row.stock_queue = json.dumps(stock_queue)
		else:
			incoming_rate = abs(flt(sn_obj.batch_avg_rate.get(row.batch_no)))

	return incoming_rate


@frappe.request_cache
def is_repack_entry(stock_entry_id):
	return frappe.get_cached_value("Stock Entry", stock_entry_id, "purpose") == "Repack"


def is_manufactured_finished_good(sle):
	return bool(
		sle.voucher_type == "Stock Entry"
		and flt(sle.actual_qty) > 0
		and frappe.get_cached_value("Stock Entry", sle.voucher_no, "purpose") == "Manufacture"
		and frappe.db.get_value("Stock Entry Detail", sle.voucher_detail_no, "is_finished_item", cache=True)
	)


def is_manufacture_or_repack_entry(stock_entry_id):
	return frappe.get_cached_value("Stock Entry", stock_entry_id, "purpose") in ("Manufacture", "Repack")


def has_correct_data(sle):
	previous_sle = get_previous_sle(
		{
			"item_code": sle.item_code,
			"warehouse": sle.warehouse,
			"posting_date": sle.posting_date,
			"posting_time": sle.posting_time,
			"creation": sle.creation,
			"sle": sle.name,
		}
	)

	if not previous_sle:
		return True

	previous_qty = previous_sle.get("qty_after_transaction") or 0
	if previous_qty and not frappe.db.get_value(
		"Stock Ledger Entry",
		{"voucher_detail_no": sle.voucher_detail_no, "is_cancelled": 0, "actual_qty": ("<", 0)},
	):
		return False

	return True
