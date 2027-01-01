import frappe


def execute():
	if not frappe.get_all("Accounting Dimension", limit=1):
		return

	# GL Entry has no such section, so only the settings toggle could have created this.
	# If the toggle has already hidden the sections, leave the setting off.
	if frappe.db.exists(
		"Property Setter",
		{
			"doc_type": "GL Entry",
			"field_name": "accounting_dimensions_section",
			"property": "hidden",
			"value": "1",
		},
	):
		return

	frappe.db.set_single_value("Accounts Settings", "enable_accounting_dimensions", 1)
