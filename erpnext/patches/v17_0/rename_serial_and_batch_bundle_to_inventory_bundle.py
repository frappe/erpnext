import frappe
from frappe.model.utils.rename_field import (
	update_property_setters,
	update_reports,
	update_user_settings,
	update_users_report_view_settings,
)

from erpnext.patches.v17_0.rename_bin_to_inventory_level import rename_doctype

BATCH_SIZE = 100_000

BUNDLE_FIELDS = {
	"serial_and_batch_bundle": "inventory_bundle",
	"rejected_serial_and_batch_bundle": "rejected_inventory_bundle",
	"current_serial_and_batch_bundle": "current_inventory_bundle",
	"auto_created_serial_and_batch_bundle": "auto_created_inventory_bundle",
}

DOCTYPES_WITH_BUNDLE = (
	"Asset Capitalization Stock Item",
	"Asset Repair Consumed Item",
	"Delivery Note Item",
	"Installation Note Item",
	"Job Card",
	"Maintenance Schedule Item",
	"POS Invoice Item",
	"Packed Item",
	"Pick List Item",
	"Purchase Invoice Item",
	"Purchase Receipt Item",
	"Sales Invoice Item",
	"Stock Entry Detail",
	"Stock Ledger Entry",
	"Stock Reconciliation Item",
	"Subcontracting Receipt Item",
	"Subcontracting Receipt Supplied Item",
)


def execute():
	frappe.clear_cache()
	for doctype in DOCTYPES_WITH_BUNDLE:
		rename_bundle_fields(doctype)

	rename_doctype("Serial and Batch Entry", "Inventory Bundle Entry")
	update_parenttype()
	rename_doctype("Serial and Batch Bundle", "Inventory Bundle")
	frappe.clear_cache()


def rename_bundle_fields(doctype):
	if not frappe.db.table_exists(doctype, cached=False):
		return

	columns = frappe.db.get_db_table_columns(f"tab{doctype}")
	for old, new in BUNDLE_FIELDS.items():
		if old in columns and new not in columns:
			# frappe.db.rename_column drops NOT NULL and the default, which rebuilds the table
			frappe.db.sql_ddl(f"ALTER TABLE `tab{doctype}` RENAME COLUMN `{old}` TO `{new}`")

		if new in columns or old in columns:
			update_field_references(doctype, old, new)


def update_field_references(doctype, old, new):
	frappe.db.set_value(
		"DocField", {"parent": doctype, "fieldname": old}, "fieldname", new, update_modified=False
	)
	update_property_setters(doctype, old, new)
	update_reports(doctype, old, new)
	update_users_report_view_settings(doctype, old, new)
	update_user_settings(doctype, old, new)


def update_parenttype():
	"""Update in batches, so that rename_doc does not lock the whole table in one long statement."""
	if not frappe.db.table_exists("Inventory Bundle Entry", cached=False):
		return

	entry = frappe.qb.DocType("Inventory Bundle Entry")
	start = ""
	while start is not None:
		end = get_batch_end(entry, start)
		query = (
			frappe.qb.update(entry)
			.set(entry.parenttype, "Inventory Bundle")
			.where((entry.parenttype == "Serial and Batch Bundle") & (entry.name > start))
		)
		if end:
			query = query.where(entry.name <= end)

		query.run()
		frappe.db.commit()
		start = end


def get_batch_end(entry, start):
	names = (
		frappe.qb.from_(entry)
		.select(entry.name)
		.where(entry.name > start)
		.orderby(entry.name)
		.limit(1)
		.offset(BATCH_SIZE - 1)
		.run(pluck=True)
	)
	return names[0] if names else None
