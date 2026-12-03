import frappe
from frappe.model.document import Document
from frappe.model.naming import set_new_name
from frappe.utils import now


def bulk_insert_rows(rows: list[Document], chunk_size: int = 1000) -> None:
	if not rows:
		return

	values = [get_insert_values(row) for row in rows]
	columns = list(values[0])
	frappe.db.bulk_insert(
		rows[0].doctype,
		columns,
		[[row_values[column] for column in columns] for row_values in values],
		chunk_size=chunk_size,
	)

	for row in rows:
		row.set("__islocal", False)
		row.flags.bulk_inserted = True


def get_insert_values(row: Document) -> dict:
	if not row.name:
		set_new_name(row)

	if not row.creation:
		row.creation = row.modified = now()
		row.owner = row.modified_by = frappe.session.user

	return row.get_valid_dict(convert_dates_to_str=True, ignore_virtual=True)


def skip_if_bulk_inserted(row: Document) -> bool:
	return bool(row.flags.pop("bulk_inserted", False))
