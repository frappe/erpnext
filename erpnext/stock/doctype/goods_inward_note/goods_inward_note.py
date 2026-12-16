# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""Custody before ownership: goods that have physically arrived but are not stock yet.

A consignment waiting at a custody point — a factory gate, a customs area, a
port warehouse — is recorded here against its order, without any stock or
accounting impact: nothing is owned until a receipt is made from this note.
One note follows the consignment from its first custody point to receipt; the
current location is updated as it moves, and quality triggers may demand an
inspection before the goods are allowed to become stock at all.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, get_link_to_form

from erpnext.stock.doctype.quality_inspection.unit_readings import get_verdict_split
from erpnext.stock.utils import validate_disabled_warehouse, validate_warehouse_company

ORDER_ITEM_DOCTYPES = {
	"Purchase Order": "Purchase Order Item",
	"Subcontracting Order": "Subcontracting Order Item",
}
RECEIPT_DOCTYPES = {
	"Purchase Order": "Purchase Receipt",
	"Subcontracting Order": "Subcontracting Receipt",
}
# receiving rows point back at their order through (link field, row link field);
# a stock-updating Purchase Invoice receives like a receipt
ORDER_REFERENCE_FIELDS = {
	"Purchase Receipt": ("purchase_order", "purchase_order_item"),
	"Purchase Invoice": ("purchase_order", "po_detail"),
	"Subcontracting Receipt": ("subcontracting_order", "subcontracting_order_item"),
}
# subcontracted goods are ordered in stock units; purchases in the purchase unit
ORDER_UOM_FIELDS = {"Purchase Order": "uom", "Subcontracting Order": "stock_uom"}


class GoodsInwardNote(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.goods_inward_note_item.goods_inward_note_item import (
			GoodsInwardNoteItem,
		)

		amended_from: DF.Link | None
		arrived_on: DF.Datetime
		company: DF.Link
		warehouse: DF.Link
		customs_reference: DF.Data | None
		gross_weight: DF.Float
		items: DF.Table[GoodsInwardNoteItem]
		naming_series: DF.Literal["GIN-.YYYY.-"]
		net_weight: DF.Float
		order: DF.DynamicLink
		order_type: DF.Literal["Purchase Order", "Subcontracting Order"]
		remarks: DF.Text | None
		status: DF.Literal["In Custody", "Partially Received", "Received"]
		supplier: DF.Link
		supplier_document_date: DF.Date | None
		supplier_document_number: DF.Data | None
		tare_weight: DF.Float
		transport_document_date: DF.Date | None
		transport_document_number: DF.Data | None
		transporter: DF.Link | None
		vehicle_number: DF.Data | None
	# end: auto-generated types

	def validate(self):
		self.validate_order()
		self.set_details_from_order()
		self.validate_warehouse()
		if self.order:
			self.validate_items_against_order()
		else:
			self.set_manual_items()
		self.validate_quantities()
		if self.order:
			self.validate_arrivals_against_order_qty()
		self.set_net_weight()
		self.set_status()

	def on_submit(self):
		self.notify_pending_inspections()

	def notify_pending_inspections(self):
		"""Custody never waits for quality: arrival is a fact, the note records it.

		Items whose triggers demand a custody inspection are flagged here — their
		quantities stay out of receipts until an inspection at the inward location
		decides them.
		"""
		from erpnext.stock.services.inspection_plan import make_inspection_plan

		custody = get_custody_split([row.name for row in self.items])
		pending = sorted(
			{
				point.item_code
				for point in make_inspection_plan(self)
				if point.action in ("Block", "Warn") and custody[point.row.name].undecided > 0
			}
		)
		if pending:
			frappe.msgprint(
				_("Quality inspection pending at {0} for: {1}.").format(
					get_link_to_form("Warehouse", self.warehouse),
					", ".join(get_link_to_form("Item", item) for item in pending),
				),
				title=_("Inspect In Custody"),
				indicator="orange",
				alert=True,
			)

	def on_update_after_submit(self):
		# the warehouse may change while the consignment moves
		self.validate_warehouse()
		self.validate_quantities()
		self.update_status()

	def validate_warehouse(self):
		validate_disabled_warehouse(self.warehouse)
		validate_warehouse_company(self.warehouse, self.company)

	def update_status(self):
		# runs after the database write: the recomputed status must persist itself
		self.set_status()
		self.db_set("status", self.status, update_modified=False)

	def validate_order(self):
		if self.order and not self.order_type:
			frappe.throw(_("Select an Order Type for Order {0}.").format(frappe.bold(self.order)))
		if self.order_type == "Subcontracting Order" and not self.order:
			frappe.throw(_("Select a Subcontracting Order."))

	def set_details_from_order(self):
		if not self.order:
			return
		fields = ["supplier", "company", "docstatus", "status"]
		if self.order_type == "Purchase Order":
			fields.append("is_subcontracted")
		order = frappe.db.get_value(self.order_type, self.order, fields, as_dict=True)
		if not order:
			return
		if order.get("is_subcontracted"):
			frappe.throw(
				_(
					"{0} is subcontracted — the goods arrive against its Subcontracting Order. "
					"Record the arrival there."
				).format(get_link_to_form(self.order_type, self.order)),
				title=_("Use the Subcontracting Order"),
			)
		if order.docstatus != 1:
			frappe.throw(
				_("{0} {1} is not submitted.").format(
					_(self.order_type), get_link_to_form(self.order_type, self.order)
				)
			)
		if order.status == "Closed":
			frappe.throw(
				_("{0} {1} is closed.").format(
					_(self.order_type), get_link_to_form(self.order_type, self.order)
				)
			)
		self.supplier = order.supplier
		self.company = order.company

	def set_manual_items(self):
		for row in self.items:
			row.order_item = None
			if not row.uom:
				row.uom = frappe.db.get_value("Item", row.item_code, "stock_uom")
			row.conversion_factor = flt(row.conversion_factor) or 1
			row.stock_qty = flt(row.qty) * row.conversion_factor

	def validate_items_against_order(self):
		"""Every arrival row fulfils a row of the order it references.

		Quantities live in the order row's unit of measure — receipts made from
		the note are in the same space — so the order's unit is authoritative.
		"""
		fields = ["name", "item_code", f"{ORDER_UOM_FIELDS[self.order_type]} as uom"]
		if self.order_type == "Purchase Order":
			fields.append("conversion_factor")
		order_items = {
			row.name: row
			for row in frappe.get_all(
				ORDER_ITEM_DOCTYPES[self.order_type], filters={"parent": self.order}, fields=fields
			)
		}
		items_on_order = {row.item_code for row in order_items.values()}

		for row in self.items:
			if row.order_item and row.order_item not in order_items:
				frappe.throw(
					_("Row #{0}: Order Item {1} is not on {2}.").format(
						row.idx, row.order_item, get_link_to_form(self.order_type, self.order)
					)
				)
			if row.order_item and order_items[row.order_item].item_code != row.item_code:
				frappe.throw(
					_("Row #{0}: Order Item {1} is for {2}, not {3}.").format(
						row.idx,
						row.order_item,
						get_link_to_form("Item", order_items[row.order_item].item_code),
						get_link_to_form("Item", row.item_code),
					)
				)
			if not row.order_item:
				if row.item_code not in items_on_order:
					frappe.throw(
						_("Row #{0}: Item {1} is not on {2}.").format(
							row.idx,
							get_link_to_form("Item", row.item_code),
							get_link_to_form(self.order_type, self.order),
						)
					)
				row.order_item = next(
					name for name, order_row in order_items.items() if order_row.item_code == row.item_code
				)
			row.uom = order_items[row.order_item].uom
			# the stock equivalent of the packages, as a hint beside the count
			row.conversion_factor = flt(order_items[row.order_item].get("conversion_factor")) or 1
			row.stock_qty = flt(row.qty) * row.conversion_factor

	def validate_quantities(self):
		for row in self.items:
			if flt(row.qty) <= 0:
				frappe.throw(_("Row #{0}: Quantity must be greater than zero.").format(row.idx))
			if flt(row.received_qty) < 0:
				frappe.throw(_("Row #{0}: Quantities cannot be negative.").format(row.idx))
			if flt(row.received_qty) > flt(row.qty):
				frappe.throw(
					_("Row #{0}: Received ({1}) cannot exceed the {2} unit(s) that arrived.").format(
						row.idx, row.received_qty, row.qty
					),
					title=_("More Than Arrived"),
				)

	def _lock_order_rows(self):
		"""Hold the order rows this note claims against, for the rest of the transaction.

		The arrival ceiling is a read of every other note and receipt drawing on the
		same order rows. Without the lock two notes — or a note and a direct receipt —
		read the same remaining allowance and both commit. A custody note writes no
		Stock Ledger Entry, so nothing downstream would notice the overshoot.
		Ordered by name so concurrent claimants queue instead of deadlocking.
		"""
		order_items = sorted({row.order_item for row in self.items if row.order_item})
		if not order_items:
			return

		order_item = frappe.qb.DocType(ORDER_ITEM_DOCTYPES[self.order_type])
		(
			frappe.qb.from_(order_item)
			.select(order_item.name)
			.where(order_item.name.isin(order_items))
			.orderby(order_item.name)
			.for_update()
			.run()
		)

	def validate_arrivals_against_order_qty(self):
		"""All arrivals together may not overshoot the order (plus allowance).

		An order row is claimed by this note, by other submitted notes, and by
		receipts made directly against the order outside any note. Receipts drawn
		from a note are already inside that note's claim, and a purchase return
		carries negative quantities — sending rejects back frees the claim, so
		their replacement may arrive on a new note.
		"""
		from erpnext.controllers.status_updater import get_allowance_for

		self._lock_order_rows()

		claimed = {}
		for row in self.items:
			claimed[row.order_item] = claimed.get(row.order_item, 0) + flt(row.qty)

		for other in frappe.get_all(
			"Goods Inward Note Item",
			filters={
				"order_item": ("in", list(claimed)),
				"docstatus": 1,
				"parent": ("!=", self.name),
			},
			fields=["order_item", "qty"],
		):
			claimed[other.order_item] += flt(other.qty)

		order_item_field = ORDER_REFERENCE_FIELDS[RECEIPT_DOCTYPES[self.order_type]][1]
		for received in frappe.get_all(
			RECEIPT_DOCTYPES[self.order_type] + " Item",
			filters={
				order_item_field: ("in", list(claimed)),
				"docstatus": 1,
				"goods_inward_note": ("is", "not set"),
			},
			fields=[f"{order_item_field} as order_item", "received_qty", "qty"],
		):
			claimed[received.order_item] += flt(received.received_qty) or flt(received.qty)
		for received in self._stock_invoice_rows():
			if received.order_item in claimed:
				claimed[received.order_item] += flt(received.received_qty) or flt(received.qty)

		item_allowance = {}
		global_qty_allowance = global_amount_allowance = None
		for order_row in frappe.get_all(
			ORDER_ITEM_DOCTYPES[self.order_type],
			filters={"name": ("in", list(claimed))},
			fields=["name", "item_code", "qty"],
		):
			allowance, item_allowance, global_qty_allowance, global_amount_allowance = get_allowance_for(
				order_row.item_code, item_allowance, global_qty_allowance, global_amount_allowance, "qty"
			)
			allowed = flt(order_row.qty) * (100 + flt(allowance)) / 100
			if flt(claimed[order_row.name] - allowed, 6) > 0:
				frappe.throw(
					_(
						"With this note, {0} unit(s) of {1} would have arrived against {2}, which "
						"orders only {3} (allowance included). Other open notes and receipts "
						"already claim the rest."
					).format(
						claimed[order_row.name],
						get_link_to_form("Item", order_row.item_code),
						get_link_to_form(self.order_type, self.order),
						allowed,
					),
					title=_("More Than Ordered"),
				)

	def set_net_weight(self):
		if self.gross_weight or self.tare_weight:
			self.net_weight = flt(self.gross_weight) - flt(self.tare_weight)

	def set_status(self):
		total = sum(flt(row.qty) for row in self.items)
		received = sum(flt(row.received_qty) for row in self.items)

		if total > 0 and received >= total:
			self.status = "Received"
		elif received > 0:
			self.status = "Partially Received"
		else:
			self.status = "In Custody"

	def outstanding_qty(self, row):
		"""What may still be received: arrived, minus already received."""
		return flt(row.qty) - flt(row.received_qty)

	@frappe.whitelist()
	def get_items_from_order(self):
		"""Prefill arrival rows from the order — the operator corrects quantities."""
		if not self.order or not self.order_type:
			frappe.throw(_("Select an Order before fetching its items."))
		# the form syncs this document back: supplier and company arrive with the
		# rows, so the client-side mandatory check is already satisfied
		self.set_details_from_order()
		received_by_order_item = self._received_against_order()
		fields = ["name", "item_code", "item_name", "qty", f"{ORDER_UOM_FIELDS[self.order_type]} as uom"]
		if self.order_type == "Purchase Order":
			fields.append("conversion_factor")
		self.set("items", [])
		for row in frappe.get_all(
			ORDER_ITEM_DOCTYPES[self.order_type],
			filters={"parent": self.order},
			fields=fields,
			order_by="idx",
		):
			pending = flt(row.qty) - received_by_order_item.get(row.name, 0)
			if pending <= 0:
				continue
			conversion_factor = flt(row.get("conversion_factor")) or 1
			self.append(
				"items",
				{
					"item_code": row.item_code,
					"item_name": row.item_name,
					"qty": pending,
					"uom": row.uom,
					"conversion_factor": conversion_factor,
					"stock_qty": pending * conversion_factor,
					"order_item": row.name,
				},
			)

	def _received_against_order(self):
		"""Order quantities already covered by receipts or other open notes."""
		covered = {}
		order_field, order_item_field = ORDER_REFERENCE_FIELDS[RECEIPT_DOCTYPES[self.order_type]]
		for row in frappe.get_all(
			RECEIPT_DOCTYPES[self.order_type] + " Item",
			filters={order_field: self.order, "docstatus": 1},
			fields=[f"{order_item_field} as order_item", "qty"],
		):
			covered[row.order_item] = covered.get(row.order_item, 0) + flt(row.qty)

		for row in self._stock_invoice_rows():
			covered[row.order_item] = covered.get(row.order_item, 0) + flt(row.qty)

		order_rows = frappe.get_all(
			ORDER_ITEM_DOCTYPES[self.order_type], filters={"parent": self.order}, pluck="name"
		)
		for row in frappe.get_all(
			"Goods Inward Note Item",
			filters={"order_item": ("in", order_rows), "docstatus": 1},
			fields=["order_item", "qty", "received_qty"],
		):
			# an open note already accounts for its unreceived quantity
			covered[row.order_item] = covered.get(row.order_item, 0) + self.outstanding_qty(row)
		return covered

	def _stock_invoice_rows(self):
		"""Submitted stock-updating Purchase Invoice rows against this order.

		They receive like receipts; rows drawn from a note are excluded — the
		note's own claim already covers them.
		"""
		if self.order_type != "Purchase Order":
			return []

		invoice = frappe.qb.DocType("Purchase Invoice")
		row = frappe.qb.DocType("Purchase Invoice Item")
		return (
			frappe.qb.from_(row)
			.join(invoice)
			.on(row.parent == invoice.name)
			.select(row.po_detail.as_("order_item"), row.received_qty, row.qty)
			.where(
				(row.docstatus == 1)
				& (invoice.update_stock == 1)
				& (row.purchase_order == self.order)
				& ((row.goods_inward_note == "") | row.goods_inward_note.isnull())
			)
		).run(as_dict=True)


def get_custody_split(row_names, exclude_inspection=None):
	"""Per Goods Inward Note row, in stock units: what was received and what custody verdicts decided.

	A row may be inspected a tranche at a time: an Each Quantity verdict decides
	its unit quantity, a Sample or manual verdict its Decided Quantity, by
	default whatever earlier verdicts left. Decided and rejected are capped at
	what arrived. Undecided in custody is what an inspection may still decide.
	"""
	if not row_names:
		return {}

	verdicts_by_row = {}
	for verdict in frappe.get_all(
		"Quality Inspection",
		filters=_custody_verdict_filters(row_names, exclude_inspection),
		fields=[
			"child_row_reference",
			"inspection_basis",
			"manual_inspection",
			"status",
			"accepted_unit_quantity",
			"rejected_unit_quantity",
			"decided_quantity",
		],
		order_by="creation asc",
	):
		verdicts_by_row.setdefault(verdict.child_row_reference, []).append(verdict)

	precision = frappe.get_precision("Goods Inward Note Item", "stock_qty")
	return {
		row.name: _custody_split(row, verdicts_by_row.get(row.name, []), precision)
		for row in frappe.get_all(
			"Goods Inward Note Item",
			filters={"name": ("in", list(row_names))},
			fields=["name", "stock_qty", "received_qty", "conversion_factor"],
		)
	}


def _custody_verdict_filters(row_names, exclude_inspection):
	filters = {
		"reference_type": "Goods Inward Note",
		"child_row_reference": ("in", list(row_names)),
		"docstatus": 1,
	}
	if exclude_inspection:
		filters["name"] = ("!=", exclude_inspection)
	return filters


def _custody_split(row, verdicts, precision):
	arrived = flt(row.stock_qty)
	decided = rejected = 0.0
	for verdict in verdicts:
		tranche = min(flt(verdict.decided_quantity) or arrived, max(arrived - decided, 0))
		split = get_verdict_split(verdict, tranche)
		decided += split.accepted_qty + split.rejected_qty
		rejected += split.rejected_qty

	decided = min(decided, arrived)
	rejected = min(rejected, arrived)
	received = flt(row.received_qty) * (flt(row.conversion_factor) or 1)
	return frappe._dict(
		received=flt(received, precision),
		decided=flt(decided, precision),
		accepted=flt(decided - rejected, precision),
		rejected=flt(rejected, precision),
		undecided=flt(arrived - decided, precision),
		undecided_in_custody=flt(max(min(arrived - received, arrived - decided), 0), precision),
	)
