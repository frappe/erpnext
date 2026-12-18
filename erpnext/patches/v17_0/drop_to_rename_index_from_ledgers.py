import click
import frappe

INDEX = "to_rename"
TABLES = ("tabStock Ledger Entry", "tabGL Entry")
ATTEMPTS = 3


def execute():
	for table in TABLES:
		if frappe.db.has_index(table, INDEX):
			drop_index(table)


def drop_index(table):
	statement = get_drop_statement(table)
	for attempt in range(1, ATTEMPTS + 1):
		try:
			set_lock_wait_timeout(10)
			frappe.db.sql_ddl(statement)
			click.echo(f"Dropped {INDEX} index from {table}")
			return
		except Exception:
			frappe.db.rollback()
			click.echo(f"Could not drop {INDEX} index from {table}, attempt {attempt} of {ATTEMPTS}")
		finally:
			set_lock_wait_timeout(None)

	frappe.log_error(
		title=f"Drop {INDEX} index later", message=f"Run this when the site is idle:\n{statement}"
	)


def get_drop_statement(table):
	if frappe.db.db_type == "postgres":
		return f'DROP INDEX IF EXISTS "{INDEX}"'

	return f"ALTER TABLE `{table}` DROP INDEX `{INDEX}`"


def set_lock_wait_timeout(seconds):
	if frappe.db.db_type == "postgres":
		frappe.db.sql(f"SET lock_timeout = '{seconds}s'" if seconds else "SET lock_timeout = DEFAULT")
	else:
		frappe.db.sql(f"SET SESSION lock_wait_timeout = {seconds or 'DEFAULT'}")
