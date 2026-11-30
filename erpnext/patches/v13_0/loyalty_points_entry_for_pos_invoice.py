# Copyright (c) 2019, Frappe and Contributors
# License: GNU General Public License v3. See license.txt


import frappe


def execute():
	"""`sales_invoice` field from loyalty point entry is splitted into `voucher_type` & `voucher_no` fields.

	The fields were called `invoice_type` and `invoice` until `align_loyalty_point_entry_with_ledgers`.
	"""

	frappe.reload_doc("Accounts", "doctype", "loyalty_point_entry")

	if not frappe.db.has_column("Loyalty Point Entry", "sales_invoice"):
		return

	frappe.db.sql(
		"""UPDATE `tabLoyalty Point Entry` lpe
		SET lpe.`voucher_type` = 'Sales Invoice', lpe.`voucher_no` = lpe.`sales_invoice`
		WHERE lpe.`sales_invoice` IS NOT NULL
		AND (lpe.`voucher_no` IS NULL OR lpe.`voucher_no` = '')"""
	)
