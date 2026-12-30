# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import cint

ENTRY_DOCTYPES = ("Inventory Bundle Entry", "Serial and Batch Valuation")
ITEM_LOCATION_INDEX = "item_location_qty_index"

# doctype, fields and index name, the default name of an index on many fields is too long
TRACKING_INDEXES = {
	"enable_serial_no": [(doctype, ["serial_no", "posting_datetime"], None) for doctype in ENTRY_DOCTYPES],
	"enable_batch": [
		(doctype, ["warehouse", "batch_no", "posting_datetime"], None) for doctype in ENTRY_DOCTYPES
	],
	"enable_rack_and_bin": [
		(
			"Inventory Bundle Entry",
			[
				"item_code",
				"warehouse",
				"inventory_location",
				"batch_no",
				"docstatus",
				"is_cancelled",
				"qty",
			],
			ITEM_LOCATION_INDEX,
		),
		(
			"Inventory Bundle Entry",
			["inventory_location", "item_code", "batch_no", "docstatus", "is_cancelled", "qty"],
			"location_item_qty_index",
		),
	],
}


def add_indexes_for_enabled_settings(doctype=None):
	"""Adding an index commits the transaction, so call this from schema sync, patches and jobs only."""
	# Stock Settings may not be synced yet, get_single_value needs its meta
	settings = frappe.db.get_singles_dict("Stock Settings")
	for index_doctype, fields, index_name in get_missing_indexes(settings):
		if doctype in (None, index_doctype):
			frappe.db.add_index(index_doctype, fields, index_name)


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
		for setting, indexes in TRACKING_INDEXES.items()
		if cint(settings.get(setting))
		for doctype, fields, index_name in indexes
		if frappe.db.table_exists(doctype) and not has_index(doctype, fields, index_name)
	]


def has_index(doctype, fields, index_name=None):
	table_name = f"tab{doctype}"
	if index_name:
		return bool(frappe.db.has_index(table_name, index_name))

	if frappe.db.db_type == "postgres":
		from frappe.database.postgres.schema import get_qualified_index_name

		return bool(frappe.db.has_index(table_name, get_qualified_index_name(table_name, fields)))

	return bool(frappe.db.has_index(table_name, frappe.db.get_index_name(fields)))
