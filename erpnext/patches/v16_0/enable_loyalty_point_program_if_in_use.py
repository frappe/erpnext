import frappe
from frappe.utils import cint

from erpnext.accounts.doctype.accounts_settings.accounts_settings import (
	toggle_loyalty_point_program_section,
)


def execute():
	"""Turn the setting on where a Loyalty Program exists or the loyalty fields are still shown,
	because it was added with no default and invoices now earn points only when it is on."""
	if frappe.db.get_single_value("Accounts Settings", "enable_loyalty_point_program", cache=False):
		return

	if not frappe.db.count("Loyalty Program") and is_loyalty_section_hidden():
		return

	frappe.db.set_single_value("Accounts Settings", "enable_loyalty_point_program", 1)
	toggle_loyalty_point_program_section(False)


def is_loyalty_section_hidden() -> bool:
	hidden = frappe.db.get_value(
		"Property Setter",
		{"doc_type": "Sales Invoice", "field_name": "loyalty_points_redemption", "property": "hidden"},
		"value",
	)
	return bool(cint(hidden))
