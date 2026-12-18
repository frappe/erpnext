import datetime

import frappe
from frappe.utils import flt, now_datetime

from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.period_balance import is_period_balance_maintained
from erpnext.stock.period_balance.posting import add_current_dated_entries
from erpnext.stock.stock_ledger import (
	STORED_RATE_PRECISION,
	get_previous_sle_of_current_voucher,
	is_manufacture_or_repack_entry,
	update_entries_after,
	validate_future_dimension_balances,
)
from erpnext.stock.utils import get_combine_datetime, get_valuation_method

BULK_VOUCHER_TYPES = ("Delivery Note", "Sales Invoice", "Purchase Receipt", "Purchase Invoice", "Stock Entry")
ROW_FLAGS = (
	"recalculate_rate",
	"dependant_sle_voucher_detail_no",
	"serial_no",
	"batch_no",
	"serial_and_batch_bundle",
	"is_adjustment_entry",
	"ordered_qty",
	"reserved_qty",
	"indented_qty",
	"planned_qty",
)
STORED_QTY_FIELDS = ("actual_qty", "incoming_rate", "outgoing_rate")
VALUED_FIELDS = (
	"incoming_rate",
	"outgoing_rate",
	"valuation_rate",
	"qty_after_transaction",
	"stock_value",
	"stock_value_difference",
	"stock_queue",
)


class VoucherValuation(update_entries_after):
	def build(self):
		pass

	def initialize_previous_data(self, args):
		pass

	def save_valuation_fields(self, sle, stored_values):
		pass


def can_insert_in_bulk(sl_entries, cancelled, via_landed_cost_voucher, has_future_entries):
	if cancelled or via_landed_cost_voucher or has_future_entries:
		return False

	if not frappe.db.get_single_value("Stock Settings", "insert_ledger_entries_in_bulk"):
		return False

	return all(is_plain_entry(sle) for sle in sl_entries) and not has_reserved_stock(sl_entries)


def is_plain_entry(sle):
	if sle.get("voucher_type") not in BULK_VOUCHER_TYPES or not flt(sle.get("actual_qty")):
		return False

	if any(sle.get(fieldname) for fieldname in ROW_FLAGS):
		return False

	if any(sle.get(dimension.fieldname) for dimension in get_inventory_dimensions()):
		return False

	if sle.get("voucher_type") == "Stock Entry" and is_manufacture_or_repack_entry(sle.get("voucher_no")):
		return False

	return is_plain_item(sle.get("item_code"), sle.get("company"))


def is_plain_item(item_code, company):
	item = frappe.get_cached_value(
		"Item", item_code, ["is_stock_item", "has_serial_no", "has_batch_no"], as_dict=True
	)
	if not item or not item.is_stock_item or item.has_serial_no or item.has_batch_no:
		return False

	return get_valuation_method(item_code, company) != "Standard Cost"


def has_reserved_stock(sl_entries):
	item_warehouses = {(sle.get("item_code"), sle.get("warehouse")) for sle in sl_entries}
	bin = frappe.qb.DocType("Bin")
	return any(
		flt(row[2])
		for row in frappe.qb.from_(bin)
		.select(bin.item_code, bin.warehouse, bin.reserved_stock)
		.where(bin.item_code.isin([item_code for item_code, _ in item_warehouses]))
		.run()
		if (row[0], row[1]) in item_warehouses
	)


def insert_ledger_entries_in_bulk(
	sl_entries, allow_negative_stock=False, defer_dimension_checks=False, bin_state=None
):
	created_at = now_datetime()
	sle_docs = [
		make_entry_doc(sle, created_at + datetime.timedelta(microseconds=index), allow_negative_stock)
		for index, sle in enumerate(sl_entries)
	]
	valuation = value_entries(sle_docs, allow_negative_stock, bin_state)

	insert_entries(sle_docs)
	for sle_doc in sle_docs:
		sle_doc.run_post_save_methods()

	valuation.update_bin()
	if is_period_balance_maintained():
		add_current_dated_entries([sle_doc.as_dict() for sle_doc in sle_docs])
	validate_future_dimension_balances(sle_docs, defer=defer_dimension_checks)


def make_entry_doc(sle, creation, allow_negative_stock):
	doc = frappe.get_doc({**sle, "doctype": "Stock Ledger Entry"})
	doc.flags.ignore_permissions = 1
	doc.flags.defer_future_dimension_check = True
	doc.allow_negative_stock = allow_negative_stock
	doc.via_landed_cost_voucher = False
	doc.docstatus = 1
	doc._action = "submit"
	doc.set("__islocal", True)
	doc._set_defaults()
	doc.set_user_and_timestamp()
	doc.creation = doc.modified = creation
	doc._validate_links()
	doc.run_method("before_insert")
	doc.set_new_name()
	doc.run_before_save_methods()
	doc._validate()
	return doc


def value_entries(sle_docs, allow_negative_stock, bin_state=None):
	first = sle_docs[0]
	valuation = VoucherValuation(
		{
			"item_code": first.item_code,
			"warehouse": first.warehouse,
			"posting_date": first.posting_date,
			"posting_time": first.posting_time,
			"sle_id": first.name,
		},
		allow_negative_stock=allow_negative_stock,
	)
	for sle_doc in sle_docs:
		row = get_entry_row(sle_doc)
		seed_previous_entry(valuation, row, bin_state)
		valuation.process_sle(row)
		if valuation.exceptions:
			valuation.raise_exceptions()

		sle_doc.update({fieldname: row.get(fieldname) for fieldname in VALUED_FIELDS})

	return valuation


def get_entry_row(sle_doc):
	row = frappe._dict(sle_doc.as_dict())
	for fieldname in STORED_QTY_FIELDS:
		row[fieldname] = flt(row.get(fieldname), STORED_RATE_PRECISION)

	row.posting_datetime = get_combine_datetime(row.posting_date, row.posting_time)
	row.timestamp = row.posting_datetime
	return row


def seed_previous_entry(valuation, row, bin_state=None):
	key = (row.item_code, row.warehouse)
	if key in valuation.prev_sle_dict:
		return

	args = frappe._dict(row, sle_id=row.name)
	previous = bin_state.get_previous_entry(args) if bin_state else get_previous_sle_of_current_voucher(args)
	if previous:
		valuation.prev_sle_dict[key] = previous


def insert_entries(sle_docs):
	rows = [sle_doc.get_valid_dict(convert_dates_to_str=True, ignore_virtual=True) for sle_doc in sle_docs]
	fields = list(rows[0])
	frappe.db.bulk_insert(
		"Stock Ledger Entry", fields, [[row.get(field) for field in fields] for row in rows]
	)
