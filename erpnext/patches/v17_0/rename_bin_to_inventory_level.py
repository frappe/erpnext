import re

import frappe


def execute():
	rename_bin()
	update_custom_reports()


def rename_bin():
	if not frappe.db.table_exists("Bin", cached=False):
		return

	if frappe.db.table_exists("Inventory Level", cached=False):
		frappe.throw("Cannot rename Bin: both the Bin and Inventory Level tables exist")

	if frappe.db.exists("DocType", "Bin"):
		frappe.rename_doc("DocType", "Bin", "Inventory Level", force=True)
	else:
		# an earlier run renamed the DocType and stopped before the table
		frappe.db.rename_table("Bin", "Inventory Level")


def update_custom_reports():
	for report in frappe.get_all("Report", filters={"is_standard": "No"}, fields=["name", "json", "query"]):
		values = {}
		if report.json and '"Bin' in report.json:
			values["json"] = re.sub(r'"Bin([".])', r'"Inventory Level\1', report.json)

		if report.query and "tabBin" in report.query:
			values["query"] = re.sub(r"`?\btabBin\b`?", "`tabInventory Level`", report.query)

		if values:
			frappe.db.set_value("Report", report.name, values, update_modified=False)
