# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class StockPeriodBalance(Document):
	pass


def on_doctype_update():
	frappe.db.add_unique(
		"Stock Period Balance",
		["item_code", "warehouse", "batch_no", "inventory_dimension_key", "period_start"],
		constraint_name="unique_period_balance",
	)
	frappe.db.add_index("Stock Period Balance", ["batch_no", "warehouse", "period_start"])
