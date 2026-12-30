import frappe

from erpnext.stock.serial_batch_bundle.tracking_indexes import add_indexes_for_enabled_settings


def execute():
	if not frappe.get_all("Inventory Dimension", limit=1):
		return

	frappe.db.set_single_value("Stock Settings", "enable_inventory_dimensions", 1)
	frappe.db.set_default("enable_inventory_dimensions", 1)
	add_indexes_for_enabled_settings()
