# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU GPL v3. See LICENSE

import json

import frappe
from frappe import _
from frappe.utils import cint, flt, get_link_to_form, parse_json

from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.report.utils import prepare_serial_batch_report
from erpnext.stock.stock_ledger import adds_qty_of_dimension
from erpnext.stock.utils import get_stock_value_precision, get_valuation_method

SLE_FIELDS = (
	"name",
	"posting_date",
	"posting_time",
	"creation",
	"voucher_type",
	"voucher_no",
	"actual_qty",
	"qty_after_transaction",
	"incoming_rate",
	"outgoing_rate",
	"stock_queue",
	"batch_no",
	"serial_no",
	"stock_value",
	"stock_value_difference",
	"valuation_rate",
	"voucher_detail_no",
	"serial_and_batch_bundle",
	"is_adjustment_entry",
)


def execute(filters=None):
	columns = get_columns()
	data = get_data(filters)
	return prepare_serial_batch_report(columns, data)


def get_data(filters):
	sles = get_stock_ledger_entries(filters)
	return add_invariant_check_fields(sles, filters)


def get_stock_ledger_entries(filters):
	return frappe.get_all(
		"Stock Ledger Entry",
		fields=get_sle_fields(),
		filters={"item_code": filters.item_code, "warehouse": filters.warehouse, "is_cancelled": 0},
		order_by="posting_datetime, creation",
	)


def get_sle_fields():
	return [*SLE_FIELDS, *(dimension.fieldname for dimension in get_inventory_dimensions())]


def is_reco_balance_entry(sle):
	# the reset of an Adjustment Entry and a count with a dimension move stock, they do not set a balance
	return (
		sle.voucher_type == "Stock Reconciliation"
		and not sle.batch_no
		and not sle.serial_and_batch_bundle
		and not sle.is_adjustment_entry
		and not adds_qty_of_dimension(sle)
	)


def get_stock_reco_item_qty(sles):
	voucher_detail_nos = [sle.voucher_detail_no for sle in sles if is_reco_balance_entry(sle)]
	if not voucher_detail_nos:
		return {}

	return dict(
		frappe.get_all(
			"Stock Reconciliation Item",
			filters={"name": ("in", voucher_detail_nos)},
			fields=["name", "qty"],
			as_list=True,
		)
	)


def add_invariant_check_fields(sles, filters, opening_sle=None):
	opening_sle = opening_sle or frappe._dict()
	balance_qty = flt(opening_sle.qty_after_transaction)
	balance_stock_value = flt(opening_sle.stock_value)

	company = frappe.get_cached_value("Warehouse", filters.warehouse, "company")
	valuation_method = get_valuation_method(filters.item_code, company)

	incorrect_idx = None
	float_precision = cint(frappe.db.get_single_value("System Settings", "float_precision")) or 3
	currency_precision = get_stock_value_precision()
	reco_qty = get_stock_reco_item_qty(sles)
	for idx, sle in enumerate(sles):
		if sle.batch_no:
			sle.use_batchwise_valuation = frappe.db.get_value(
				"Batch", sle.batch_no, "use_batchwise_valuation", cache=True
			)

		if sle.actual_qty < 0:
			sle.consumption_rate = sle.stock_value_difference / sle.actual_qty

		balance_qty += sle.actual_qty
		balance_stock_value += sle.stock_value_difference
		if is_reco_balance_entry(sle):
			balance_qty = reco_qty.get(sle.voucher_detail_no)
			if balance_qty is None:
				balance_qty = sle.qty_after_transaction

		sle.balance_value_by_qty = (
			sle.stock_value / sle.qty_after_transaction if sle.qty_after_transaction else None
		)
		sle.expected_qty_after_transaction = balance_qty
		sle.stock_value_from_diff = balance_stock_value

		sle.difference_in_qty = sle.qty_after_transaction - sle.expected_qty_after_transaction
		sle.valuation_diff = (
			sle.valuation_rate - sle.balance_value_by_qty if sle.balance_value_by_qty else None
		)
		sle.diff_value_diff = sle.stock_value_from_diff - sle.stock_value

		if maintains_fifo_queue(sle, valuation_method):
			add_fifo_fields(sle, sles[idx - 1] if idx else None, currency_precision)

		if incorrect_idx is None and not is_sle_has_correct_data(sle, float_precision, currency_precision):
			incorrect_idx = idx

	if filters.get("show_incorrect_entries"):
		if incorrect_idx is None:
			return []
		return sles[max(incorrect_idx - 1, 0) :]

	return sles


def maintains_fifo_queue(sle, valuation_method):
	if valuation_method == "Moving Average":
		return False

	return not (
		sle.serial_and_batch_bundle or sle.serial_no or (sle.batch_no and sle.use_batchwise_valuation)
	)


def add_fifo_fields(sle, prev_sle, currency_precision=None):
	queue = json.loads(sle.stock_queue) if sle.stock_queue else []

	fifo_qty = 0.0
	fifo_value = 0.0
	for qty, rate in queue:
		fifo_qty += qty
		fifo_value += qty * flt(rate)

	sle.fifo_queue_qty = fifo_qty
	sle.fifo_stock_value = fifo_value
	sle.fifo_valuation_rate = fifo_value / fifo_qty if fifo_qty else None
	sle.fifo_qty_diff = sle.qty_after_transaction - fifo_qty
	sle.fifo_value_diff = sle.stock_value - fifo_value
	sle.fifo_valuation_diff = (
		sle.valuation_rate - sle.fifo_valuation_rate if sle.fifo_valuation_rate else None
	)
	# prev row may not maintain a queue; H and H - F stay blank across the gap
	if prev_sle and prev_sle.fifo_stock_value is not None:
		sle.fifo_stock_diff = flt(sle.fifo_stock_value, currency_precision) - flt(
			prev_sle.fifo_stock_value, currency_precision
		)
		sle.fifo_difference_diff = sle.fifo_stock_diff - sle.stock_value_difference


def is_sle_has_correct_data(sle, float_precision, currency_precision):
	return (
		flt(sle.difference_in_qty, float_precision) == 0.0
		and flt(sle.diff_value_diff, currency_precision) == 0.0
		and flt(sle.fifo_qty_diff, float_precision) == 0.0
		and flt(sle.fifo_value_diff, currency_precision) == 0.0
		and flt(sle.fifo_difference_diff, currency_precision) == 0.0
		and abs(flt(sle.valuation_diff) * flt(sle.qty_after_transaction)) < 1 / (10**currency_precision)
	)


def get_columns():
	return [
		{
			"fieldname": "name",
			"fieldtype": "Link",
			"label": _("Stock Ledger Entry"),
			"options": "Stock Ledger Entry",
		},
		{
			"fieldname": "posting_date",
			"fieldtype": "Data",
			"label": _("Posting Date"),
		},
		{
			"fieldname": "posting_time",
			"fieldtype": "Data",
			"label": _("Posting Time"),
		},
		{
			"fieldname": "creation",
			"fieldtype": "Data",
			"label": _("Creation"),
		},
		{
			"fieldname": "voucher_type",
			"fieldtype": "Link",
			"label": _("Voucher Type"),
			"options": "DocType",
		},
		{
			"fieldname": "voucher_no",
			"fieldtype": "Dynamic Link",
			"label": _("Voucher No"),
			"options": "voucher_type",
		},
		{
			"fieldname": "batch_no",
			"fieldtype": "Link",
			"label": _("Batch"),
			"options": "Batch",
		},
		{
			"fieldname": "serial_and_batch_bundle",
			"fieldtype": "Link",
			"label": _("Serial and Batch Bundle"),
			"options": "Serial and Batch Bundle",
		},
		{
			"fieldname": "use_batchwise_valuation",
			"fieldtype": "Check",
			"label": _("Batchwise Valuation"),
		},
		{
			"fieldname": "actual_qty",
			"fieldtype": "Float",
			"label": _("Qty Change"),
		},
		{
			"fieldname": "incoming_rate",
			"fieldtype": "Float",
			"label": _("Incoming Rate"),
		},
		{
			"fieldname": "consumption_rate",
			"fieldtype": "Float",
			"label": _("Consumption Rate"),
		},
		{
			"fieldname": "qty_after_transaction",
			"fieldtype": "Float",
			"label": _("(A) Qty After Transaction"),
		},
		{
			"fieldname": "expected_qty_after_transaction",
			"fieldtype": "Float",
			"label": _("(B) Expected Qty After Transaction"),
		},
		{
			"fieldname": "difference_in_qty",
			"fieldtype": "Float",
			"label": _("A - B"),
		},
		{
			"fieldname": "stock_queue",
			"fieldtype": "Data",
			"label": _("FIFO/LIFO Queue"),
		},
		{
			"fieldname": "fifo_queue_qty",
			"fieldtype": "Float",
			"label": _("(C) Total Qty in Queue"),
		},
		{
			"fieldname": "fifo_qty_diff",
			"fieldtype": "Float",
			"label": _("A - C"),
		},
		{
			"fieldname": "stock_value",
			"fieldtype": "Float",
			"label": _("(D) Balance Stock Value"),
		},
		{
			"fieldname": "fifo_stock_value",
			"fieldtype": "Float",
			"label": _("(E) Balance Stock Value in Queue"),
		},
		{
			"fieldname": "fifo_value_diff",
			"fieldtype": "Float",
			"label": _("D - E"),
		},
		{
			"fieldname": "stock_value_difference",
			"fieldtype": "Float",
			"label": _("(F) Change in Stock Value"),
		},
		{
			"fieldname": "stock_value_from_diff",
			"fieldtype": "Float",
			"label": _("(G) Sum of Change in Stock Value"),
		},
		{
			"fieldname": "diff_value_diff",
			"fieldtype": "Float",
			"label": _("G - D"),
		},
		{
			"fieldname": "fifo_stock_diff",
			"fieldtype": "Float",
			"label": _("(H) Change in Stock Value (FIFO Queue)"),
		},
		{
			"fieldname": "fifo_difference_diff",
			"fieldtype": "Float",
			"label": _("H - F"),
		},
		{
			"fieldname": "valuation_rate",
			"fieldtype": "Float",
			"label": _("(I) Valuation Rate"),
		},
		{
			"fieldname": "fifo_valuation_rate",
			"fieldtype": "Float",
			"label": _("(J) Valuation Rate as per FIFO"),
		},
		{
			"fieldname": "fifo_valuation_diff",
			"fieldtype": "Float",
			"label": _("I - J"),
		},
		{
			"fieldname": "balance_value_by_qty",
			"fieldtype": "Float",
			"label": _("(K) Valuation = Value (D) ÷ Qty (A)"),
		},
		{
			"fieldname": "valuation_diff",
			"fieldtype": "Float",
			"label": _("I - K"),
		},
	]


@frappe.whitelist(methods=["POST"])
def create_reposting_entries(rows: str | list, item_code: str | None = None, warehouse: str | None = None):
	if isinstance(rows, str):
		rows = parse_json(rows)

	entries = []
	for row in rows:
		row = frappe._dict(row)

		frappe.db.savepoint("repost_invariant_check")
		try:
			doc = frappe.get_doc(
				{
					"doctype": "Repost Item Valuation",
					"based_on": "Item and Warehouse",
					"status": "Queued",
					"item_code": item_code or row.item_code,
					"warehouse": warehouse or row.warehouse,
					"posting_date": row.posting_date,
					"posting_time": row.posting_time,
					"allow_negative_stock": 1,
				}
			).submit()

			entries.append(get_link_to_form("Repost Item Valuation", doc.name))
		except frappe.DuplicateEntryError:
			frappe.db.rollback(save_point="repost_invariant_check")
			continue

	if entries:
		entries = ", ".join(entries)
		frappe.msgprint(_("Reposting entries created: {0}").format(entries))
