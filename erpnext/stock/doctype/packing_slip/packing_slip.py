# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe import _
from frappe.utils import cint, flt

from erpnext.controllers.status_updater import StatusUpdater


class PackingSlip(StatusUpdater):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.packing_slip_item.packing_slip_item import PackingSlipItem

		amended_from: DF.Link | None
		delivery_note: DF.Link
		from_case_no: DF.Int
		gross_weight_pkg: DF.Float
		gross_weight_uom: DF.Link | None
		items: DF.Table[PackingSlipItem]
		letter_head: DF.Link | None
		naming_series: DF.Literal["MAT-PAC-.YYYY.-"]
		net_weight_pkg: DF.Float
		net_weight_uom: DF.Link | None
		to_case_no: DF.Int
	# end: auto-generated types

	def __init__(self, *args, **kwargs) -> None:
		super().__init__(*args, **kwargs)
		self.status_updater = [
			{
				"target_dt": "Delivery Note Item",
				"join_field": "dn_detail",
				"target_field": "packed_qty",
				"target_parent_dt": "Delivery Note",
				"target_ref_field": "qty",
				"source_dt": "Packing Slip Item",
				"source_field": "qty",
			},
			{
				"target_dt": "Packed Item",
				"join_field": "pi_detail",
				"target_field": "packed_qty",
				"target_parent_dt": "Delivery Note",
				"target_ref_field": "qty",
				"source_dt": "Packing Slip Item",
				"source_field": "qty",
			},
		]

	def validate(self) -> None:
		from erpnext.utilities.transaction_base import validate_uom_is_integer

		self.validate_delivery_note()
		self.validate_case_nos()
		self.validate_items()

		validate_uom_is_integer(self, "stock_uom", "qty")
		validate_uom_is_integer(self, "weight_uom", "net_weight")

		self.set_missing_values()
		self.calculate_net_total_pkg()

	def on_submit(self):
		self.update_prevdoc_status()

	def before_cancel(self):
		if self.flags.cancelled_by_delivery_note:
			return

		if cint(frappe.db.get_value("Delivery Note", self.delivery_note, "docstatus")) == 1:
			frappe.throw(
				_("Packing Slip cannot be cancelled as Delivery Note {0} is already submitted.").format(
					frappe.bold(self.delivery_note)
				)
			)

	def on_cancel(self):
		self.update_prevdoc_status()

	def validate_delivery_note(self):
		"""Raises an exception if the `Delivery Note` status is not Draft"""

		if cint(frappe.db.get_value("Delivery Note", self.delivery_note, "docstatus")) != 0:
			frappe.throw(_("A Packing Slip can only be created for a Draft Delivery Note."))

	def validate_case_nos(self):
		"""Validate if case nos overlap. If they do, recommend next case no."""

		if cint(self.from_case_no) <= 0:
			frappe.throw(_("The 'From Package No.' field must not be empty or have a value less than 1."))
		elif not self.to_case_no:
			self.to_case_no = self.from_case_no
		elif cint(self.to_case_no) < cint(self.from_case_no):
			frappe.throw(_("'To Package No.' cannot be less than 'From Package No.'"))
		else:
			ps = frappe.qb.DocType("Packing Slip")
			res = (
				frappe.qb.from_(ps)
				.select(
					ps.name,
				)
				.where(
					(ps.delivery_note == self.delivery_note)
					& (ps.docstatus == 1)
					& (
						(ps.from_case_no.between(self.from_case_no, self.to_case_no))
						| (ps.to_case_no.between(self.from_case_no, self.to_case_no))
						| ((ps.from_case_no <= self.from_case_no) & (ps.to_case_no >= self.from_case_no))
					)
				)
			).run()

			if res:
				frappe.throw(
					_("""Package No(s) already in use. Try from Package No {0}""").format(
						self.get_recommended_case_no()
					)
				)

	def validate_items(self):
		references = {}
		reference_rows = self.get_reference_rows()
		for item in self.items:
			if item.qty <= 0:
				frappe.throw(_("Row {0}: Qty must be greater than 0.").format(item.idx))

			if not item.dn_detail and not item.pi_detail:
				frappe.throw(
					_("Row {0}: Either Delivery Note Item or Packed Item reference is mandatory.").format(
						item.idx
					)
				)

			reference = reference_rows.get((get_reference_doctype(item), item.dn_detail or item.pi_detail))
			self.validate_reference_row(item, reference)
			self.validate_remaining_qty(item, flt(reference.qty) - flt(reference.packed_qty))
			references[item.dn_detail or item.pi_detail] = reference

		self.validate_total_qty_per_reference(references)

	def validate_total_qty_per_reference(self, references):
		qty_by_reference = {}
		for item in self.items:
			key = item.dn_detail or item.pi_detail
			qty_by_reference[key] = qty_by_reference.get(key, 0) + flt(item.qty)

			reference = references[key]
			remaining_qty = flt(reference.qty) - flt(reference.packed_qty)
			if qty_by_reference[key] > remaining_qty:
				frappe.throw(
					_("Row {0}: Total packed qty cannot be greater than {1} for the Item {2}.").format(
						item.idx, frappe.bold(remaining_qty), frappe.bold(item.item_code)
					)
				)

	def get_reference_rows(self):
		"""Draft rows the items refer to, by (doctype, name)."""
		reference_rows = {}
		for doctype in ("Delivery Note Item", "Packed Item"):
			names = [
				item.dn_detail or item.pi_detail
				for item in self.items
				if (item.dn_detail or item.pi_detail) and get_reference_doctype(item) == doctype
			]
			if not names:
				continue

			for row in frappe.get_all(
				doctype,
				filters={"name": ("in", names), "docstatus": 0},
				fields=["name", "parent", "item_code", "qty", "packed_qty"],
			):
				reference_rows[(doctype, row.name)] = row

		return reference_rows

	def validate_reference_row(self, item, reference):
		if not reference or reference.parent != self.delivery_note or reference.item_code != item.item_code:
			frappe.throw(
				_("Row {0}: Please provide a valid Delivery Note Item or Packed Item reference.").format(
					item.idx
				)
			)

	def validate_remaining_qty(self, item, remaining_qty):
		if remaining_qty <= 0:
			frappe.throw(
				_("Row {0}: Packing Slip is already created for Item {1}.").format(
					item.idx, frappe.bold(item.item_code)
				)
			)
		elif item.qty > remaining_qty:
			frappe.throw(
				_("Row {0}: Qty cannot be greater than {1} for the Item {2}.").format(
					item.idx, frappe.bold(remaining_qty), frappe.bold(item.item_code)
				)
			)

	def set_missing_values(self):
		if not self.from_case_no:
			self.from_case_no = self.get_recommended_case_no()

		item_weights = self.get_item_weights()
		conversion_factors = self.get_conversion_factors()

		for item in self.items:
			weight_per_unit, weight_uom = item_weights.get(item.item_code, (None, None))

			if weight_per_unit and not item.net_weight:
				item.net_weight = flt(weight_per_unit) * (flt(conversion_factors.get(item.dn_detail)) or 1.0)
			if weight_uom and not item.weight_uom:
				item.weight_uom = weight_uom

	def get_item_weights(self):
		"""(weight_per_unit, weight_uom) of each item."""
		item_codes = list({item.item_code for item in self.items if item.item_code})
		if not item_codes:
			return {}

		return {
			name: (weight_per_unit, weight_uom)
			for name, weight_per_unit, weight_uom in frappe.get_all(
				"Item",
				filters={"name": ("in", item_codes)},
				fields=["name", "weight_per_unit", "weight_uom"],
				as_list=True,
			)
		}

	def get_conversion_factors(self):
		"""Conversion factor of each Delivery Note Item the items refer to."""
		dn_details = [item.dn_detail for item in self.items if item.dn_detail]
		if not dn_details:
			return {}

		return dict(
			frappe.get_all(
				"Delivery Note Item",
				filters={"name": ("in", dn_details)},
				fields=["name", "conversion_factor"],
				as_list=True,
			)
		)

	def get_recommended_case_no(self):
		"""Returns the next case no. for a new packing slip for a delivery note"""

		return (
			cint(
				frappe.db.get_value(
					"Packing Slip",
					{"delivery_note": self.delivery_note, "docstatus": 1},
					[{"MAX": "to_case_no"}],
				)
			)
			+ 1
		)

	def calculate_net_total_pkg(self):
		self.net_weight_uom = self.items[0].weight_uom if self.items else None
		self.gross_weight_uom = self.net_weight_uom

		net_weight_pkg = 0
		for item in self.items:
			if item.weight_uom != self.net_weight_uom:
				frappe.throw(
					_(
						"Different UOM for items will lead to incorrect (Total) Net Weight value. Make sure that Net Weight of each item is in the same UOM."
					)
				)

			net_weight_pkg += flt(item.net_weight) * flt(item.qty)

		self.net_weight_pkg = round(net_weight_pkg, 2)

		if not flt(self.gross_weight_pkg):
			self.gross_weight_pkg = self.net_weight_pkg


def get_reference_doctype(item):
	return "Delivery Note Item" if item.dn_detail else "Packed Item"


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def item_details(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	item = frappe.qb.DocType("Item")
	dn_item = frappe.qb.DocType("Delivery Note Item")
	delivery_note = (filters or {}).get("delivery_note")
	frappe.has_permission("Delivery Note", "read", delivery_note, throw=True)

	query = frappe.qb.get_query(
		"Item",
		fields=["name", "item_name", "description"],
		ignore_permissions=False,
	)

	return (
		query.where(
			item.name.isin(
				frappe.qb.from_(dn_item).select(dn_item.item_code).where(dn_item.parent == delivery_note)
			)
			& item[searchfield].like(f"%{txt}%")
		)
		.limit(page_len)
		.offset(start)
		.run()
	)
