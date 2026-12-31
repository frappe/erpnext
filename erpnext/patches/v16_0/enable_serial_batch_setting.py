import frappe


def execute():
	if not frappe.get_all("Serial No", limit=1) and not frappe.get_all("Batch", limit=1):
		return

	for setting in ("enable_serial_no", "enable_batch"):
		frappe.db.set_single_value("Stock Settings", setting, 1)
		frappe.db.set_default(setting, 1)
