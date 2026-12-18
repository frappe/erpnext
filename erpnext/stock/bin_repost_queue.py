import frappe
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from erpnext.stock.bin_state import is_bin_repost_queue_used

CLAIM_BATCH_SIZE = 100


def create_queued_reposts():
	if not is_bin_repost_queue_used():
		return

	quiet_period = cint(frappe.get_single_value("Stock Reposting Settings", "repost_quiet_period_minutes"))
	create_reposts_from_bins(add_to_date(now_datetime(), minutes=-quiet_period))


def mark_voucher_bins(voucher_type, voucher_no, repost_from):
	from erpnext.stock.bin_state import request_repost

	for item_code, warehouse in get_voucher_item_warehouses(voucher_type, voucher_no):
		request_repost(item_code, warehouse, repost_from)

	create_reposts_in_test(voucher_type, voucher_no)


def get_voucher_item_warehouses(voucher_type, voucher_no):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	return (
		frappe.qb.from_(sle)
		.select(sle.item_code, sle.warehouse)
		.distinct()
		.where((sle.voucher_type == voucher_type) & (sle.voucher_no == voucher_no))
		.orderby(sle.item_code)
		.orderby(sle.warehouse)
		.run()
	)


def create_reposts_in_test(voucher_type, voucher_no):
	if not frappe.in_test or cint(
		frappe.get_single_value("Stock Reposting Settings", "repost_quiet_period_minutes")
	):
		return

	for bin_name in get_requested_bins_of_voucher(voucher_type, voucher_no):
		create_repost_from_bin(bin_name)


def get_requested_bins_of_voucher(voucher_type, voucher_no):
	bin = frappe.qb.DocType("Bin")
	sle = frappe.qb.DocType("Stock Ledger Entry")
	return (
		frappe.qb.from_(sle)
		.inner_join(bin)
		.on((bin.item_code == sle.item_code) & (bin.warehouse == sle.warehouse))
		.select(bin.name)
		.distinct()
		.where(
			(sle.voucher_type == voucher_type) & (sle.voucher_no == voucher_no) & bin.repost_from.isnotnull()
		)
		.orderby(bin.name)
		.run(pluck=True)
	)


def create_reposts_from_bins(requested_before=None):
	last_name = ""
	while bin_names := get_requested_bins(last_name, requested_before):
		for bin_name in bin_names:
			create_repost_from_bin(bin_name, requested_before)
			if not frappe.in_test:
				frappe.db.commit()  # nosemgrep

		last_name = bin_names[-1]


def get_requested_bins(last_name, requested_before):
	bin = frappe.qb.DocType("Bin")
	query = (
		frappe.qb.from_(bin)
		.select(bin.name)
		.where(bin.repost_from.isnotnull() & (bin.name > last_name))
		.orderby(bin.name)
		.limit(CLAIM_BATCH_SIZE)
	)
	if requested_before:
		query = query.where(bin.repost_requested_on <= requested_before)

	return query.run(pluck=True)


def create_repost_from_bin(bin_name, requested_before=None):
	from erpnext.controllers.stock_controller import create_repost_item_valuation_entry

	row = claim_bin(bin_name, requested_before)
	if not row:
		return

	repost_from = get_datetime(row.repost_from)
	create_repost_item_valuation_entry(
		{
			"based_on": "Item and Warehouse",
			"item_code": row.item_code,
			"warehouse": row.warehouse,
			"posting_date": repost_from.date(),
			"posting_time": repost_from.time().isoformat(),
			"company": row.company or frappe.get_cached_value("Warehouse", row.warehouse, "company"),
			"skip_unchanged_entries": 1,
		}
	)


def claim_bin(bin_name, requested_before=None):
	bin = frappe.qb.DocType("Bin")
	rows = (
		frappe.qb.from_(bin)
		.select(bin.item_code, bin.warehouse, bin.company, bin.repost_from, bin.repost_requested_on)
		.where(bin.name == bin_name)
		.for_update()
		.run(as_dict=True)
	)
	if not rows or not rows[0].repost_from:
		return None

	if requested_before and get_datetime(rows[0].repost_requested_on) > get_datetime(requested_before):
		return None

	frappe.qb.update(bin).set(bin.repost_from, None).set(bin.repost_requested_on, None).where(
		bin.name == bin_name
	).run()
	frappe.clear_document_cache("Bin", bin_name)
	return rows[0]
