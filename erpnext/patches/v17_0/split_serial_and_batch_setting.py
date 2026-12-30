import frappe
from frappe.utils import cint

OLD_SETTING = "enable_serial_and_batch_no_for_item"


def execute():
	singles = frappe.qb.DocType("Singles")
	saved_setting = (
		frappe.qb.from_(singles)
		.select(singles.value)
		.where((singles.doctype == "Stock Settings") & (singles.field == OLD_SETTING))
	).run(pluck=True)
	if not saved_setting:
		return

	enabled = cint(saved_setting[0])

	for setting in ("enable_serial_no", "enable_batch"):
		frappe.db.set_single_value("Stock Settings", setting, enabled)
		frappe.db.set_default(setting, enabled)

	frappe.db.delete("Singles", {"doctype": "Stock Settings", "field": OLD_SETTING})
	frappe.db.delete("DefaultValue", {"parent": "__default", "defkey": OLD_SETTING})
