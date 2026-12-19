import frappe


def execute():
	if not frappe.db.get_single_value("Stock Settings", "bin_lock_wait_in_web_request"):
		frappe.db.set_single_value("Stock Settings", "bin_lock_wait_in_web_request", 20)
