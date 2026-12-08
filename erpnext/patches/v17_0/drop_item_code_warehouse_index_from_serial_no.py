from frappe.database.utils import drop_index_if_exists


def execute():
	drop_index_if_exists("tabSerial No", "item_code_warehouse_index")
