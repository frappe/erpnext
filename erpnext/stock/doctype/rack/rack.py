# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class Rack(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		company: DF.Link | None
		disabled: DF.Check
		rack_code: DF.Data
		warehouse: DF.Link
	# end: auto-generated types

	def validate(self):
		self.company = get_company_of_stock_warehouse(self.warehouse)


def get_company_of_stock_warehouse(warehouse):
	details = frappe.get_cached_value("Warehouse", warehouse, ["is_group", "company"], as_dict=True)
	if details.is_group:
		frappe.throw(_("{0} is a group warehouse. Select a warehouse that holds stock.").format(warehouse))

	return details.company
