import frappe


def execute():
	# "Standard" was an option of the old select and not a Print Format, so the link can't hold it
	frappe.db.set_value(
		"Payment Request", {"print_format": "Standard"}, "print_format", None, update_modified=False
	)
