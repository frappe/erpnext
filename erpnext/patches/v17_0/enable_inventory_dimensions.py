import frappe


def execute():
	if not frappe.get_all("Inventory Dimension", limit=1):
		return

	frappe.db.set_single_value("Stock Settings", "enable_inventory_dimensions", 1)
	frappe.db.set_default("enable_inventory_dimensions", 1)
