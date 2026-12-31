import re

import frappe


def execute():
	if is_old_bin() or not frappe.db.table_exists("Bin", cached=False):
		rename_doctype("Bin", "Inventory Level")


def is_old_bin():
	"""The new Bin is a place in a warehouse. Only the old one holds the qty of an item."""
	return frappe.db.table_exists("Bin", cached=False) and frappe.db.has_column("Bin", "projected_qty")


def rename_doctype(old, new):
	"""Rename a DocType. Safe to run again after a run that stopped halfway."""
	if frappe.db.table_exists(old, cached=False):
		rename_table(old, new)

	update_custom_reports(old, new)


def rename_table(old, new):
	if frappe.db.table_exists(new, cached=False):
		frappe.throw(f"Cannot rename {old}: both the {old} and {new} tables exist")

	if frappe.db.exists("DocType", old):
		frappe.rename_doc("DocType", old, new, force=True)
	else:
		# an earlier run renamed the DocType and stopped before the table
		frappe.db.rename_table(old, new)


def update_custom_reports(old, new):
	for report in frappe.get_all("Report", filters={"is_standard": "No"}, fields=["name", "json", "query"]):
		values = {}
		if report.json and f'"{old}' in report.json:
			values["json"] = re.sub(rf'"{old}([".])', rf'"{new}\1', report.json)

		if report.query and f"tab{old}" in report.query:
			values["query"] = re.sub(rf"`?\btab{old}\b`?", f"`tab{new}`", report.query)

		if values:
			frappe.db.set_value("Report", report.name, values, update_modified=False)
