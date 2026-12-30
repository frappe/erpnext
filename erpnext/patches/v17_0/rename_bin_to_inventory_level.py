import re

import frappe


def execute():
	if not frappe.db.table_exists("Bin") or frappe.db.table_exists("Inventory Level"):
		return

	frappe.rename_doc("DocType", "Bin", "Inventory Level", force=True)
	update_custom_reports()


def update_custom_reports():
	for report in frappe.get_all("Report", filters={"is_standard": "No"}, fields=["name", "json", "query"]):
		values = {}
		if report.json and '"Bin' in report.json:
			values["json"] = re.sub(r'"Bin([".])', r'"Inventory Level\1', report.json)

		if report.query and "tabBin" in report.query:
			values["query"] = re.sub(r"`?\btabBin\b`?", "`tabInventory Level`", report.query)

		if values:
			frappe.db.set_value("Report", report.name, values, update_modified=False)
