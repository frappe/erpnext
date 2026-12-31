# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.database.utils import drop_index_if_exists
from frappe.utils import cint

BUNDLE_ENTRY = "Inventory Bundle Entry"
ENTRY_DOCTYPES = (BUNDLE_ENTRY, "Serial and Batch Valuation")

# doctype, fields and index name, the default name of an index on many fields is too long
SERIAL_NO_INDEXES = [(doctype, ["serial_no", "posting_datetime"], None) for doctype in ENTRY_DOCTYPES]
BATCH_INDEXES = [(doctype, ["warehouse", "batch_no", "posting_datetime"], None) for doctype in ENTRY_DOCTYPES]

DIMENSION_INDEXES = [(BUNDLE_ENTRY, ["item_code", "warehouse", "posting_datetime"], None)]

ITEM_BIN_INDEX = "item_bin_qty_index"
ITEM_BIN_BATCH_INDEX = "item_bin_batch_qty_index"

# the qty is in each index, then a balance is read without reading the entries
QTY_FIELDS = ["docstatus", "is_cancelled", "posting_datetime", "qty"]
BIN_INDEXES = [
	(BUNDLE_ENTRY, ["item_code", "warehouse", "bin", *QTY_FIELDS], ITEM_BIN_INDEX),
	(
		BUNDLE_ENTRY,
		["bin", "item_code", "warehouse", *QTY_FIELDS],
		"bin_item_qty_index",
	),
]
BIN_BATCH_INDEXES = [
	(
		BUNDLE_ENTRY,
		["item_code", "warehouse", "bin", "batch_no", *QTY_FIELDS],
		ITEM_BIN_BATCH_INDEX,
	),
	(
		BUNDLE_ENTRY,
		["bin", "item_code", "batch_no", "warehouse", *QTY_FIELDS],
		"bin_item_batch_qty_index",
	),
]
BIN_SERIAL_NO_INDEXES = [
	(
		BUNDLE_ENTRY,
		["serial_no", "bin", "warehouse", *QTY_FIELDS],
		"serial_no_bin_qty_index",
	),
]

# an index with the batch also serves the queries of the index without it
REPLACED_BY = {
	ITEM_BIN_INDEX: ITEM_BIN_BATCH_INDEX,
	"bin_item_qty_index": "bin_item_batch_qty_index",
}


def add_indexes_for_enabled_settings(doctype=None):
	"""Adding an index commits the transaction, so call this from schema sync, patches and jobs only."""
	# Stock Settings may not be synced yet, get_single_value needs its meta
	settings = frappe.db.get_singles_dict("Stock Settings")
	for index_doctype, fields, index_name in get_missing_indexes(settings):
		if doctype in (None, index_doctype):
			frappe.db.add_index(index_doctype, fields, index_name)
			drop_replaced_index(index_doctype, index_name)


def drop_replaced_index(doctype, index_name):
	for replaced, replaced_by in REPLACED_BY.items():
		if replaced_by == index_name:
			drop_index_if_exists(f"tab{doctype}", replaced)


def enqueue_missing_indexes(settings):
	if not get_missing_indexes(settings):
		return

	frappe.enqueue(
		add_indexes_for_enabled_settings,
		queue="long",
		timeout=6 * 60 * 60,
		enqueue_after_commit=True,
		job_id="add_inventory_tracking_indexes",
		deduplicate=True,
	)


def get_missing_indexes(settings):
	return [
		(doctype, fields, index_name)
		for doctype, fields, index_name in get_indexes_for_settings(settings)
		if frappe.db.table_exists(doctype)
		and not has_index(doctype, fields, index_name)
		and not (index_name in REPLACED_BY and has_index(doctype, fields, REPLACED_BY[index_name]))
	]


def get_indexes_for_settings(settings):
	has_serial_no = cint(settings.get("enable_serial_no"))
	has_batch = cint(settings.get("enable_batch"))

	indexes = []
	if has_serial_no:
		indexes += SERIAL_NO_INDEXES
	if has_batch:
		indexes += BATCH_INDEXES
	if cint(settings.get("enable_inventory_dimensions")):
		indexes += DIMENSION_INDEXES
	if cint(settings.get("enable_rack_and_bin")):
		indexes += BIN_BATCH_INDEXES if has_batch else BIN_INDEXES
		indexes += BIN_SERIAL_NO_INDEXES if has_serial_no else []

	return indexes


def get_item_bin_index():
	for index_name in (ITEM_BIN_BATCH_INDEX, ITEM_BIN_INDEX):
		if has_index(BUNDLE_ENTRY, None, index_name):
			return index_name


def has_index(doctype, fields, index_name=None):
	table_name = f"tab{doctype}"
	if index_name:
		return bool(frappe.db.has_index(table_name, index_name))

	if frappe.db.db_type == "postgres":
		from frappe.database.postgres.schema import get_qualified_index_name

		return bool(frappe.db.has_index(table_name, get_qualified_index_name(table_name, fields)))

	return bool(frappe.db.has_index(table_name, frappe.db.get_index_name(fields)))
