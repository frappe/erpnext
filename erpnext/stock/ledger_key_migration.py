import frappe
from frappe import _
from frappe.core.doctype.doctype.doctype import change_name_column_type
from frappe.custom.doctype.property_setter.property_setter import (
	delete_property_setter,
	make_property_setter,
)
from frappe.utils import cint
from frappe.utils.scheduler import is_scheduler_disabled

DOCTYPE = "Stock Ledger Entry"
TABLE = "tabStock Ledger Entry"
BIGINT_TABLE = "tabStock Ledger Entry_bigint"
LEGACY_TABLE = "tabStock Ledger Entry_legacy"
ORDER_INDEX = "ledger_key_migration_order"
COPY_BATCH_SIZE = 50000


class LedgerKeyMigrationError(frappe.ValidationError):
	pass


def migrate_stock_ledger_key(batch_size: int = COPY_BATCH_SIZE):
	validate_offline()
	validate_can_migrate()
	create_bigint_table()
	add_order_index()
	copy_ledger(cint(batch_size) or COPY_BATCH_SIZE)
	frappe.db.sql_ddl(f"alter table `{TABLE}` drop index `{ORDER_INDEX}`")
	validate_copy()
	enable_autoincrement_naming((get_last_copied_row() or frappe._dict(name=0)).name)
	frappe.db.sql_ddl(f"rename table `{TABLE}` to `{LEGACY_TABLE}`, `{BIGINT_TABLE}` to `{TABLE}`")
	frappe.clear_cache()


def rollback_stock_ledger_key():
	validate_offline()
	validate_can_rollback()
	delete_property_setter(DOCTYPE, "autoname")
	frappe.db.sql_ddl(f"rename table `{TABLE}` to `{BIGINT_TABLE}`, `{LEGACY_TABLE}` to `{TABLE}`")
	frappe.db.sql_ddl(f"drop table `{BIGINT_TABLE}`")
	frappe.db.sql_ddl(f"drop sequence if exists `{get_sequence_name()}`")
	frappe.clear_cache()


def convert_empty_stock_ledger_key():
	if frappe.db.db_type != "mariadb" or is_ledger_key_bigint():
		return

	sle = frappe.qb.DocType(DOCTYPE)
	if frappe.qb.from_(sle).select(sle.name).limit(1).run():
		return

	enable_autoincrement_naming(0)
	change_name_column_type(DOCTYPE, "bigint")
	frappe.clear_cache()


def is_ledger_key_bigint() -> bool:
	return frappe.db.get_column_type(DOCTYPE, "name").startswith("bigint")


def validate_offline():
	if frappe.db.db_type != "mariadb":
		frappe.throw(_("The Stock Ledger Entry key migration supports MariaDB only"), LedgerKeyMigrationError)

	if not cint(frappe.conf.maintenance_mode) or not is_scheduler_disabled(verbose=False):
		frappe.throw(
			_(
				"Enable maintenance mode and disable the scheduler before you change the Stock Ledger Entry key"
			),
			LedgerKeyMigrationError,
		)

	if frappe.db.exists("Repost Item Valuation", {"status": "In Progress"}):
		frappe.throw(
			_("Wait until the Repost Item Valuation in progress is finished"), LedgerKeyMigrationError
		)


def validate_can_migrate():
	if is_ledger_key_bigint():
		frappe.throw(_("The Stock Ledger Entry key is already a number"), LedgerKeyMigrationError)

	if table_exists(LEGACY_TABLE):
		frappe.throw(
			_("Table {0} exists. Drop it or roll back before you migrate again").format(LEGACY_TABLE),
			LedgerKeyMigrationError,
		)

	sle = frappe.qb.DocType(DOCTYPE)
	missing_order_key = sle.posting_datetime.isnull() | sle.creation.isnull()
	if frappe.qb.from_(sle).select(sle.name).where(missing_order_key).limit(1).run():
		frappe.throw(
			_("Some Stock Ledger Entries have no posting datetime or creation. Fill them before you migrate"),
			LedgerKeyMigrationError,
		)


def validate_can_rollback():
	if not is_ledger_key_bigint() or not table_exists(LEGACY_TABLE):
		frappe.throw(_("The Stock Ledger Entry key was not migrated on this site"), LedgerKeyMigrationError)

	if get_ledger_checksum(TABLE, "legacy_name") != get_ledger_checksum(LEGACY_TABLE, "name"):
		frappe.throw(
			_("Stock Ledger Entries changed after the key migration. A rollback would lose these changes"),
			LedgerKeyMigrationError,
		)


def validate_copy():
	copied = frappe.db.sql(f"select count(*) from `{BIGINT_TABLE}`")[0][0]
	existing = frappe.db.sql(f"select count(*) from `{TABLE}`")[0][0]
	if copied != existing:
		frappe.throw(
			_("Copied {0} of {1} Stock Ledger Entries. The ledger was not changed").format(copied, existing),
			LedgerKeyMigrationError,
		)


def table_exists(table: str) -> bool:
	return table in frappe.db.get_tables(cached=False)


def create_bigint_table():
	frappe.db.sql_ddl(f"drop table if exists `{BIGINT_TABLE}`")
	frappe.db.sql_ddl(f"create table `{BIGINT_TABLE}` like `{TABLE}`")
	frappe.db.sql_ddl(
		f"""alter table `{BIGINT_TABLE}`
		modify `name` bigint not null,
		add column `legacy_name` varchar({frappe.db.VARCHAR_LEN}),
		add index `legacy_name` (`legacy_name`)"""
	)


def add_order_index():
	if not frappe.db.has_index(TABLE, ORDER_INDEX):
		frappe.db.sql_ddl(
			f"alter table `{TABLE}` add index `{ORDER_INDEX}` (`posting_datetime`, `creation`, `name`)"
		)


def copy_ledger(batch_size: int):
	columns = ", ".join(f"`{column}`" for column in get_ledger_columns(TABLE))
	last_row = frappe._dict(name=0)
	while True:
		copy_batch(columns, last_row, batch_size)
		# nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- offline copy commits each batch
		frappe.db.commit()
		next_row = get_last_copied_row()
		if not next_row or next_row.name == last_row.name:
			return

		last_row = next_row


def copy_batch(columns: str, last_row: dict, batch_size: int):
	after_last_row = "1 = 1"
	if last_row.name:
		after_last_row = """posting_datetime > %(posting_datetime)s or (posting_datetime = %(posting_datetime)s
			and (creation > %(creation)s or (creation = %(creation)s and name > %(legacy_name)s)))"""

	frappe.db.sql(
		f"""insert into `{BIGINT_TABLE}` (`name`, `legacy_name`, {columns})
		select %(last_name)s + row_number() over (order by posting_datetime, creation, name), name, {columns}
		from (
			select * from `{TABLE}` force index (`{ORDER_INDEX}`)
			where {after_last_row}
			order by posting_datetime, creation, name
			limit %(batch_size)s
		) batch""",
		{**last_row, "last_name": last_row.name, "batch_size": batch_size},
	)


def get_last_copied_row():
	table = frappe.qb.Table(BIGINT_TABLE)
	rows = (
		frappe.qb.from_(table)
		.select(table.name, table.legacy_name, table.posting_datetime, table.creation)
		.orderby(table.name, order=frappe.qb.desc)
		.limit(1)
		.run(as_dict=True)
	)
	return rows[0] if rows else None


def get_ledger_columns(table: str) -> list[str]:
	columns = frappe.db.get_table_columns_description(table)
	return [column.name for column in columns if column.name not in ("name", "legacy_name")]


def get_ledger_checksum(table: str, name_column: str) -> tuple:
	values = ", ".join(f"quote(`{column}`)" for column in [name_column, *get_ledger_columns(LEGACY_TABLE)])
	return tuple(
		frappe.db.sql(f"select count(*), bit_xor(crc32(concat_ws('|', {values}))) from `{table}`")[0]
	)


def enable_autoincrement_naming(last_name: int):
	frappe.db.sql_ddl(f"drop sequence if exists `{get_sequence_name()}`")
	frappe.db.create_sequence(DOCTYPE, start_value=cint(last_name) + 1)
	make_property_setter(DOCTYPE, None, "autoname", "autoincrement", "Data", for_doctype=True)


def get_sequence_name() -> str:
	return frappe.scrub(f"{DOCTYPE}_id_seq")
