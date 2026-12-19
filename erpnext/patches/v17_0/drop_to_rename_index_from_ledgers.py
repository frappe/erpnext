import click
import frappe


def execute():
	index = "to_rename"

	for table in ("tabStock Ledger Entry", "tabGL Entry"):
		if not frappe.db.has_index(table, index):
			continue

		try:
			frappe.db.sql_ddl(f"ALTER TABLE `{table}` DROP INDEX `{index}`")
			click.echo(f"✓ dropped {index} index from {table}")
		except Exception:
			frappe.log_error("Failed to drop index")
