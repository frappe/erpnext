# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe.model.utils.rename_field import rename_field


def execute():
	frappe.reload_doc("stock", "doctype", "quality_inspection")
	if not frappe.db.has_column("Quality Inspection", "item_serial_no"):
		return

	rename_field("Quality Inspection", "item_serial_no", "serial_no")
	set_physical_serial_numbers()


def set_physical_serial_numbers():
	"""item_serial_no linked a Serial No by name; serial_no holds its physical number."""
	inspection = frappe.qb.DocType("Quality Inspection")
	serial = frappe.qb.DocType("Serial No")
	rows = (
		frappe.qb.from_(inspection)
		.join(serial)
		.on(serial.name == inspection.serial_no)
		.select(inspection.name, serial.serial_no)
		.where(serial.name != serial.serial_no)
		.run(as_dict=True)
	)
	if rows:
		frappe.db.bulk_update(
			"Quality Inspection",
			{row.name: {"serial_no": row.serial_no} for row in rows},
			update_modified=False,
		)
