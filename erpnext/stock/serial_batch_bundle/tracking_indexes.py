# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.database.utils import drop_index_if_exists
from frappe.utils import cint

LOCATION_DOCTYPE = "Inventory Bundle Entry"
ENTRY_DOCTYPES = (LOCATION_DOCTYPE, "Serial and Batch Valuation")

# doctype, fields and index name, the default name of an index on many fields is too long
SERIAL_NO_INDEXES = [(doctype, ["serial_no", "posting_datetime"], None) for doctype in ENTRY_DOCTYPES]
BATCH_INDEXES = [(doctype, ["warehouse", "batch_no", "posting_datetime"], None) for doctype in ENTRY_DOCTYPES]

DIMENSION_INDEXES = [(LOCATION_DOCTYPE, ["item_code", "warehouse", "posting_datetime"], None)]

ITEM_LOCATION_INDEX = "item_location_qty_index"
ITEM_LOCATION_BATCH_INDEX = "item_location_batch_qty_index"

# the qty is in each index, then a balance is read without reading the entries
QTY_FIELDS = ["docstatus", "is_cancelled", "qty"]
LOCATION_INDEXES = [
	(LOCATION_DOCTYPE, ["item_code", "warehouse", "inventory_location", *QTY_FIELDS], ITEM_LOCATION_INDEX),
	(
		LOCATION_DOCTYPE,
		["inventory_location", "item_code", "warehouse", *QTY_FIELDS],
		"location_item_qty_index",
	),
]
LOCATION_BATCH_INDEXES = [
	(
		LOCATION_DOCTYPE,
		["item_code", "warehouse", "inventory_location", "batch_no", *QTY_FIELDS],
		ITEM_LOCATION_BATCH_INDEX,
	),
	(
		LOCATION_DOCTYPE,
		["inventory_location", "item_code", "batch_no", "warehouse", *QTY_FIELDS],
		"location_item_batch_qty_index",
	),
]
LOCATION_SERIAL_NO_INDEXES = [
	(
		LOCATION_DOCTYPE,
		["serial_no", "inventory_location", "warehouse", *QTY_FIELDS],
		"serial_no_location_qty_index",
	),
]

# an index with the batch also serves the queries of the index without it
REPLACED_BY = {
	ITEM_LOCATION_INDEX: ITEM_LOCATION_BATCH_INDEX,
	"location_item_qty_index": "location_item_batch_qty_index",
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
		indexes += LOCATION_BATCH_INDEXES if has_batch else LOCATION_INDEXES
		indexes += LOCATION_SERIAL_NO_INDEXES if has_serial_no else []

	return indexes


def get_item_location_index():
	for index_name in (ITEM_LOCATION_BATCH_INDEX, ITEM_LOCATION_INDEX):
		if has_index(LOCATION_DOCTYPE, None, index_name):
			return index_name


def has_index(doctype, fields, index_name=None):
	table_name = f"tab{doctype}"
	if index_name:
		return bool(frappe.db.has_index(table_name, index_name))

	if frappe.db.db_type == "postgres":
		from frappe.database.postgres.schema import get_qualified_index_name

		return bool(frappe.db.has_index(table_name, get_qualified_index_name(table_name, fields)))

	return bool(frappe.db.has_index(table_name, frappe.db.get_index_name(fields)))
