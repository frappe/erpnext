import frappe

from erpnext.patches.v16_0.update_serial_batch_entries import get_chunk_end
from erpnext.stock.serial_batch_bundle.entry_valuation import (
	DOCTYPE,
	ENTRY_FIELDS,
	RATE_FIELDS,
	VOUCHER_TYPES_WITHOUT_VALUE,
)


def execute():
	"""Copy the rates of the bundle entries to their own table, then drop the old columns."""
	columns = frappe.db.get_table_columns("Inventory Bundle Entry")
	if not set(RATE_FIELDS) <= set(columns):
		return

	last_name = ""
	while True:
		upper = get_chunk_end(last_name)
		copy_rates(last_name, upper)
		# a commit per chunk keeps the undo log small on sites with many entries
		frappe.db.commit()
		if not upper:
			break
		last_name = upper

	validate_all_copied()
	drop_old_columns()


def get_missing_entries():
	entry = frappe.qb.DocType("Inventory Bundle Entry")
	bundle = frappe.qb.DocType("Inventory Bundle")
	valuation = frappe.qb.DocType(DOCTYPE)
	query = (
		frappe.qb.from_(entry)
		.join(bundle)
		.on(entry.parent == bundle.name)
		.left_join(valuation)
		.on(valuation.name == entry.name)
		.where(
			(entry.parenttype == "Inventory Bundle")
			& bundle.voucher_type.notin(VOUCHER_TYPES_WITHOUT_VALUE)
			& valuation.name.isnull()
		)
	)
	return query, entry, bundle


def copy_rates(last_name, upper):
	query, entry, bundle = get_missing_entries()
	standard_fields = ("name", "creation", "modified", "owner", "modified_by")
	fields = (*standard_fields, *ENTRY_FIELDS, *RATE_FIELDS)
	query = query.select(*[entry[field] for field in fields], entry.parent, bundle.company)
	query = query.where(entry.name > last_name)
	if upper:
		query = query.where(entry.name <= upper)

	columns = ", ".join(f"`{field}`" for field in (*fields, "inventory_bundle", "company"))
	frappe.db.sql(f"INSERT INTO `tab{DOCTYPE}` ({columns}) {query.get_sql()}")


def validate_all_copied():
	query, entry, _bundle = get_missing_entries()
	if query.select(entry.name).limit(1).run():
		frappe.throw(f"Some rates were not copied to {DOCTYPE}. Run the migration again.")


def drop_old_columns():
	drops = ", ".join(f"DROP COLUMN `{field}`" for field in RATE_FIELDS)
	frappe.db.sql_ddl(f"ALTER TABLE `tabInventory Bundle Entry` {drops}")
	frappe.clear_cache(doctype="Inventory Bundle Entry")
