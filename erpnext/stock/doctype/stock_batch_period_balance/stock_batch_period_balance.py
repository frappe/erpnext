# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class StockBatchPeriodBalance(Document):
	pass


def on_doctype_update():
	frappe.db.add_unique(
		"Stock Batch Period Balance",
		["batch_no", "warehouse", "period_start"],
		constraint_name="unique_batch_warehouse_period",
	)
	frappe.db.add_index("Stock Batch Period Balance", ["item_code", "warehouse", "period_start"])
