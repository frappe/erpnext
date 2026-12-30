# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Subcontracting (inward) integration for Sales Order."""

import frappe
from frappe import _

from erpnext.stock.get_item_details import get_default_bom


class SubcontractingService:
	def __init__(self, doc):
		self.doc = doc

	def validate_fg_item_for_subcontracting(self) -> None:
		doc = self.doc
		if doc.is_subcontracted:
			fg_items_with_scbom = self.get_fg_items_with_subcontracting_bom()
			for item in doc.items:
				if not item.fg_item:
					frappe.throw(
						_("Row #{0}: Finished Good Item is not specified for service item {1}").format(
							item.idx, item.item_code
						)
					)
				else:
					if not frappe.get_cached_value("Item", item.fg_item, "is_sub_contracted_item"):
						frappe.throw(
							_("Row #{0}: Finished Good Item {1} must be a sub-contracted item").format(
								item.idx, item.fg_item
							)
						)
					if item.fg_item not in fg_items_with_scbom and not get_default_bom(item.fg_item):
						frappe.throw(
							_("Row #{0}: BOM not found for FG Item {1}").format(item.idx, item.fg_item)
						)
				if not item.fg_item_qty:
					frappe.throw(_("Row #{0}: Finished Good Item Qty can not be zero").format(item.idx))
		else:
			for item in doc.items:
				item.set("fg_item", None)
				item.set("fg_item_qty", 0)

	def get_fg_items_with_subcontracting_bom(self) -> set:
		fg_items = [item.fg_item for item in self.doc.items if item.fg_item]
		if not fg_items:
			return set()

		return set(
			frappe.get_all(
				"Subcontracting BOM",
				filters={"finished_good": ("in", fg_items), "is_active": 1},
				pluck="finished_good",
			)
		)

	def can_update_items(self) -> bool:
		result = True

		if self.doc.is_subcontracted:
			if frappe.db.exists(
				"Subcontracting Inward Order", {"sales_order": self.doc.name, "docstatus": 1}
			):
				result = False

		return result

	def close_inward_orders(self) -> None:
		from erpnext.subcontracting.doctype.subcontracting_inward_order.subcontracting_inward_order import (
			set_subcontracting_inward_order_status as update_scio_status,
		)

		doc = self.doc
		if doc.is_subcontracted:
			for scio in frappe.get_all(
				"Subcontracting Inward Order", {"sales_order": doc.name, "docstatus": 1}, pluck="name"
			):
				update_scio_status(scio, "Closed")
