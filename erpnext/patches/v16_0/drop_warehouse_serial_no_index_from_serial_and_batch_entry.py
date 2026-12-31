from frappe.database.utils import drop_index_if_exists


def execute():
	drop_index_if_exists("tabInventory Bundle Entry", "warehouse_serial_no_posting_datetime_index")
