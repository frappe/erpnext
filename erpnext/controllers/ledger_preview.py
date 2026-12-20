# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Read-side GL / Stock / Payment Ledger preview helpers.

A dry-run consumer of the posting path, shared across accounts and stock vouchers
(Sales/Purchase Invoice, Payment Entry, Journal Entry, Invoice Discounting, Delivery
Note, Purchase Receipt, Subcontracting Receipt, Stock Entry): it submits-in-memory,
reads the resulting GL/SLE/Payment Ledger entries and formats them for the datatable
preview, then rolls back. Lives separately from the posting services it orchestrates.
The whitelisted ``show_*_preview`` entry points stay on ``stock_controller`` (their
dotted path is referenced from client JS).
"""

import frappe
from frappe.model.utils.mask import mask_dict_results

from erpnext import get_company_currency

STOCK_LEDGER_PREVIEW_DOCTYPES = frozenset(
	("Delivery Note", "Purchase Receipt", "Stock Entry", "Subcontracting Receipt")
)


def get_accounting_ledger_preview(doc, filters):
	from erpnext.accounts.report.general_ledger.general_ledger import get_columns as get_gl_columns

	gl_columns, gl_data = [], []
	fields = [
		"posting_date",
		"account",
		"debit",
		"credit",
		"against",
		"party_type",
		"party",
		"cost_center",
		"against_voucher_type",
		"against_voucher",
	]

	# Dry run: submit in memory to materialise GL entries, read them, then roll back
	# to the savepoint so the preview never persists anything, regardless of caller.
	frappe.db.savepoint("ledger_preview")
	try:
		make_gl_entries_for_preview(doc)
		columns = get_gl_columns(filters)
		masked_fields = frappe.get_meta("GL Entry").get_masked_fields()
		gl_entries = mask_dict_results(
			get_gl_entries_for_preview(doc.doctype, doc.name, fields), masked_fields
		)

		gl_columns = get_columns(columns, fields, get_company_currency(filters.company), masked_fields)
		gl_data = get_data(fields, gl_entries)
	finally:
		frappe.db.rollback(save_point="ledger_preview")

	return gl_columns, gl_data


def get_payment_ledger_preview(doc, filters):
	from erpnext.accounts.report.payment_ledger.payment_ledger import PaymentLedger

	pl_columns, pl_data = [], []
	fields = [
		"posting_date",
		"account",
		"party_type",
		"party",
		"against_voucher_type",
		"against_voucher_no",
		"amount",
	]

	# Payment Ledger Entries are written from the GL map, so dry run the GL posting
	frappe.db.savepoint("ledger_preview")
	try:
		make_gl_entries_for_preview(doc)
		report = PaymentLedger(filters)
		report.get_columns()
		masked_fields = frappe.get_meta("Payment Ledger Entry").get_masked_fields()
		pl_entries = mask_dict_results(
			get_pl_entries_for_preview(doc.doctype, doc.name, fields), masked_fields
		)

		pl_columns = get_columns(report.columns, fields, get_company_currency(filters.company), masked_fields)
		pl_data = get_data(fields, pl_entries)
	finally:
		frappe.db.rollback(save_point="ledger_preview")

	return pl_columns, pl_data


def get_stock_ledger_preview(doc, filters):
	from erpnext.stock.report.stock_ledger.stock_ledger import get_columns as get_sl_columns

	sl_columns, sl_data = [], []
	fields = [
		"item_code",
		"stock_uom",
		"actual_qty",
		"qty_after_transaction",
		"warehouse",
		"incoming_rate",
		"valuation_rate",
		"stock_value",
		"stock_value_difference",
	]
	columns_fields = [
		"item_code",
		"stock_uom",
		"in_qty",
		"out_qty",
		"qty_after_transaction",
		"warehouse",
		"incoming_rate",
		"in_out_rate",
		"stock_value",
		"stock_value_difference",
	]

	if doc.get("update_stock") or doc.doctype in STOCK_LEDGER_PREVIEW_DOCTYPES:
		# Dry run: submit in memory to materialise SLEs, read them, then roll back to
		# the savepoint so the preview never persists anything, regardless of caller.
		frappe.db.savepoint("ledger_preview")
		try:
			doc.docstatus = 1
			make_serial_and_batch_bundles_for_preview(doc)
			doc.update_stock_ledger()

			columns = get_sl_columns(filters)
			masked_fields = frappe.get_meta("Stock Ledger Entry").get_masked_fields()
			sl_entries = mask_dict_results(
				get_sl_entries_for_preview(doc.doctype, doc.name, fields), masked_fields
			)

			sl_columns = get_columns(
				columns, columns_fields, get_company_currency(filters.company), masked_fields
			)
			sl_data = get_data(columns_fields, sl_entries)
		finally:
			frappe.db.rollback(save_point="ledger_preview")

	return sl_columns, sl_data


def get_sl_entries_for_preview(doctype, docname, fields):
	from erpnext.stock.ledger_balance import get_entry_fieldnames
	from erpnext.stock.ledger_running import group_by_item_warehouse, set_window_running_values

	sl_entries = frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_type": doctype, "voucher_no": docname, "correction_of": ("is", "not set")},
		fields=list({*get_entry_fieldnames(), *fields}),
		order_by="posting_datetime desc, creation desc, name desc",
	)
	for (item_code, warehouse), rows in group_by_item_warehouse(sl_entries).items():
		set_window_running_values(item_code, warehouse, rows)

	for entry in sl_entries:
		if entry.actual_qty > 0:
			entry["in_qty"] = entry.actual_qty
			entry["out_qty"] = 0
		else:
			entry["out_qty"] = abs(entry.actual_qty)
			entry["in_qty"] = 0

		if entry.actual_qty < 0:
			entry["in_out_rate"] = entry.stock_value_difference / entry.actual_qty

	return sl_entries


def get_gl_entries_for_preview(doctype, docname, fields):
	return frappe.get_all("GL Entry", filters={"voucher_type": doctype, "voucher_no": docname}, fields=fields)


def get_pl_entries_for_preview(doctype, docname, fields):
	return frappe.get_all(
		"Payment Ledger Entry",
		filters={"voucher_type": doctype, "voucher_no": docname},
		fields=fields,
		order_by="creation",
	)


def make_gl_entries_for_preview(doc):
	doc.docstatus = 1

	if doc.get("update_stock") or doc.doctype in STOCK_LEDGER_PREVIEW_DOCTYPES:
		make_serial_and_batch_bundles_for_preview(doc)
		doc.update_stock_ledger()

	doc.make_gl_entries()


def make_serial_and_batch_bundles_for_preview(doc):
	table_names = (
		("items", "supplied_items") if doc.doctype == "Subcontracting Receipt" else ("items", "packed_items")
	)
	for table_name in table_names:
		if not doc.get(table_name):
			continue

		# a return takes back the serial / batch nos of the original voucher, as on submit
		if table_name != "supplied_items":
			doc.make_bundle_for_sales_purchase_return(table_name)
		doc.make_bundle_using_old_serial_batch_fields(table_name)


def get_columns(raw_columns, fields, currency, masked_fields):
	masked_fieldnames = {df.fieldname for df in masked_fields}
	columns = []
	for source_column in raw_columns:
		fieldname = source_column.get("fieldname")
		if source_column.get("hidden") or fieldname not in fields:
			continue

		column = {
			"name": source_column.get("label"),
			"editable": False,
			"width": 110,
			# masked values are placeholder text, not numbers
			"fieldtype": "Data" if fieldname in masked_fieldnames else source_column.get("fieldtype"),
		}
		if column["fieldtype"] == "Currency":
			column["options"] = currency
		columns.append(column)

	return columns


def get_data(raw_columns, raw_data):
	datatable_data = []
	for row in raw_data:
		data_row = []
		for column in raw_columns:
			data_row.append(row.get(column) or "")

		datatable_data.append(data_row)

	return datatable_data
