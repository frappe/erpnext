# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class StockDimensionPeriodBalance(Document):
	pass


def on_doctype_update():
	frappe.db.add_unique(
		"Stock Dimension Period Balance",
		["item_code", "warehouse", "inventory_dimension_key", "period_start"],
		constraint_name="unique_dimension_period",
	)
