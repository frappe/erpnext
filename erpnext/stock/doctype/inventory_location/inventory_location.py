# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class InventoryLocation(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		allow_mixed_batches: DF.Check
		allow_mixed_items: DF.Check
		company: DF.Link | None
		disabled: DF.Check
		location_code: DF.Data
		position: DF.Data | None
		rack: DF.Data | None
		shelf: DF.Data | None
		warehouse: DF.Link
	# end: auto-generated types

	def validate(self):
		warehouse = frappe.get_cached_value(
			"Warehouse", self.warehouse, ["is_group", "company"], as_dict=True
		)
		if warehouse.is_group:
			frappe.throw(
				_("{0} is a group warehouse. Select a warehouse that holds stock.").format(self.warehouse)
			)

		self.company = warehouse.company
