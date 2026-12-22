import frappe
from frappe.database.utils import drop_index_if_exists


def execute():
	# on_doctype_update only runs when the DocType itself is re-synced, so existing sites need this.
	frappe.db.add_index("Serial No", ["item_code", "warehouse", "creation"])
	# postgres prefixes default index names with the table name
	for index in ("item_code_warehouse_index", "tabSerial No_item_code_warehouse_index"):
		drop_index_if_exists("tabSerial No", index)
