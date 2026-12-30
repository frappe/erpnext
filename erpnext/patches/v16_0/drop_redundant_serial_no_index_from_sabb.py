from frappe.database.utils import drop_index_if_exists


def execute():
	drop_index_if_exists("tabInventory Bundle Entry", "serial_no")
	drop_index_if_exists("tabInventory Bundle Entry", "warehouse")
	drop_index_if_exists("tabInventory Bundle Entry", "type_of_transaction")
