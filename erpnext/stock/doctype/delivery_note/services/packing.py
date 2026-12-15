# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Packing slip and product bundle handling for Delivery Note."""

import frappe
from frappe import _
from frappe.utils import flt


class PackingService:
	def __init__(self, doc):
		self.doc = doc

	def validate_packed_qty(self) -> None:
		"""Validate that if packed qty exists, it should be equal to qty"""
		doc = self.doc

		if frappe.db.exists("Packing Slip", {"docstatus": 1, "delivery_note": doc.name}):
			for item in self.get_rows_to_pack():
				if flt(item.packed_qty) and flt(item.packed_qty) != flt(item.qty):
					frappe.throw(
						_("Row {0}: Packed Qty must be equal to {1} Qty.").format(
							item.idx, frappe.bold(item.doctype)
						)
					)

	def has_unpacked_items(self) -> bool:
		return any(flt(item.packed_qty) < flt(item.qty) for item in self.get_rows_to_pack())

	def get_rows_to_pack(self) -> list:
		# a bundle row is packed through its packed items, whatever the state of its version
		return [item for item in self.doc.items if not item.get("is_product_bundle")] + self.doc.packed_items

	def cancel_packing_slips(self) -> None:
		"""Cancel submitted packing slips related to this delivery note"""
		res = frappe.get_all(
			"Packing Slip", filters={"delivery_note": self.doc.name, "docstatus": 1}, pluck="name"
		)

		if res:
			for r in res:
				ps = frappe.get_doc("Packing Slip", r)
				ps.flags.cancelled_by_delivery_note = True
				ps.cancel()
			frappe.msgprint(_("Packing Slip(s) cancelled"))
