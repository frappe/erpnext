# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _, bold
from frappe.model.document import Document

from erpnext.stock.doctype.rack.rack import get_company_of_stock_warehouse


class Bin(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		allow_mixed_batches: DF.Check
		allow_mixed_items: DF.Check
		bin_code: DF.Data
		company: DF.Link | None
		disabled: DF.Check
		position: DF.Data | None
		rack: DF.Link | None
		shelf: DF.Data | None
		warehouse: DF.Link
	# end: auto-generated types

	def validate(self):
		self.company = get_company_of_stock_warehouse(self.warehouse)
		self.validate_rack()

	def validate_rack(self):
		if self.rack and frappe.db.get_value("Rack", self.rack, "warehouse") != self.warehouse:
			frappe.throw(
				_("Rack {0} does not belong to Warehouse {1}.").format(bold(self.rack), bold(self.warehouse))
			)

		if not self.is_new() and self.has_value_changed("rack") and self.has_stock():
			frappe.throw(
				_("Move the stock out of Bin {0} before you change its rack.").format(bold(self.name)),
				title=_("Bin Holds Stock"),
			)

	def has_stock(self):
		from erpnext.stock.services.rack_and_bin_balance import has_stock_in_bin

		return has_stock_in_bin(self.name)
