# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Purchase returns of rejected quarantined stock.

A return out of a Quality Control warehouse books against the lots its receipt
minted — allocated on submission, refused when the lots cannot cover it, given
back on cancellation — and returns built from a lot or a receipt are trimmed
and pre-filled with the rejected units still held.
"""

import frappe
from frappe import _
from frappe.utils import flt, get_link_to_form

from erpnext.controllers.sales_and_purchase_return import (
	get_available_serial_nos,
	get_return_against_item_fields,
	set_qty_left_to_return,
)
from erpnext.stock.doctype.quality_control_lot.quality_control_lot import (
	get_expected_hold_qty,
	get_rejected_outstanding_qty,
)
from erpnext.stock.doctype.quality_inspection.unit_readings import get_verdict_split
from erpnext.stock.services.quality_events import OUTBOUND, movements_of
from erpnext.stock.services.quality_quarantine import get_lot_serial_members, stamp_tracking_on_outward_row
from erpnext.stock.services.quality_release import (
	_rejected_serials_awaiting_return,
	get_verdict_serials_by_lot,
)
from erpnext.stock.services.quality_tracking import (
	get_items_doctype,
	get_row_batch_nos,
	get_row_batch_qty,
	get_row_serial_nos,
	get_row_stock_qty,
	get_serial_names,
	get_serial_numbers,
)
from erpnext.stock.services.quality_warehouse import is_quality_warehouse

RETURN_DOCTYPES = ("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt")


def update_lots_for_purchase_return(doc, method=None):
	"""Book a purchase return out of a Quality Control warehouse against its lots.

	The return has no explicit lot link, so allocation is implicit: each row
	taking stock out of a Quality Control warehouse books against the rejected
	stock awaiting return in the lots its receipt row minted, oldest first. Rows
	draw on shared lots one after another, and a row the lots cannot fully cover
	is refused, so a return cannot take pending or accepted stock out of
	quarantine. Cancelling the return books the allocation back.
	"""
	if method == "before_submit" or doc.doctype not in RETURN_DOCTYPES or not doc.get("is_return"):
		return

	for row, role, warehouse in movements_of(doc):
		if role != OUTBOUND or not is_quality_warehouse(warehouse):
			continue

		if method == "on_cancel":
			_reverse_return_allocation(doc, row)
		else:
			_allocate_return_row(doc, row, warehouse)


def _rejected_outstanding_lots(item_code, warehouse, source=None, source_row=None):
	"""Lots of the item in the warehouse, oldest first, narrowed to the receipt
	(and receipt row) the return gives back."""
	filters = {"item_code": item_code, "quality_warehouse": warehouse}
	if source:
		filters["source_document_type"], filters["source_document"] = source
	if source_row:
		filters["source_document_row"] = source_row
	return frappe.get_all(
		"Quality Control Lot",
		filters=filters,
		fields=[
			"name",
			"item_code",
			"batch_no",
			"pending_qty",
			"rejected_qty",
			"returned_qty",
			"disposed_qty",
			"quarantined_from_warehouse",
			"source_document_type",
			"source_document",
			"source_document_row",
		],
		order_by="creation",
	)


def _get_return_source(return_doc, row):
	"""The receipt and receipt row a return row gives back."""
	source = (return_doc.doctype, return_doc.return_against) if return_doc.get("return_against") else None
	return source, row.get(get_return_against_item_fields(return_doc.doctype))


def _allocate_return_row(doc, row, warehouse):
	if not flt(row.get("qty")):
		return

	source, source_row = _get_return_source(doc, row)
	lots = _rejected_outstanding_lots(row.item_code, warehouse, source=source, source_row=source_row)
	for portion in _get_return_portions(row, lots):
		unallocated = _book_return_allocation(doc, row, portion)
		if unallocated > 0:
			frappe.throw(
				_(
					"Row #{0}: Only {1} rejected unit(s) of {2} in {3} are awaiting return. Stock that "
					"is pending or accepted leaves quarantine through a Quality Control Release, not a "
					"purchase return."
				).format(
					row.idx,
					flt(
						portion.qty - unallocated, frappe.get_precision("Quality Control Lot", "returned_qty")
					),
					get_link_to_form("Item", row.item_code),
					get_link_to_form("Warehouse", warehouse),
				),
				title=_("Return Exceeds Rejected Stock"),
			)


def _get_return_portions(row, lots):
	"""Split a return row by what must cover it: each lot its own rejected
	serials, else each batch its own lots, else the row's lots together."""
	tracking = _get_row_tracking(row)
	serial_nos = get_row_serial_nos(tracking)
	if serial_nos and (portions := _get_serial_portions(row, serial_nos, lots)):
		return portions

	batch_nos = get_row_batch_nos(tracking)
	if batch_nos:
		return [
			frappe._dict(
				lots=[lot for lot in lots if lot.batch_no == batch_no],
				qty=get_row_batch_qty(tracking, batch_no),
			)
			for batch_no in sorted(batch_nos)
		]

	return [frappe._dict(lots=lots, qty=get_row_stock_qty(row))]


def _get_serial_portions(row, serial_nos, lots):
	"""Each lot covers the row's serials it rejected. Without per-unit verdicts
	the serials need only belong to the lots, and no portion is returned."""
	rejected = get_verdict_serials_by_lot([lot.name for lot in lots], "Rejected") if lots else {}
	allowed = set().union(*rejected.values())
	_validate_return_serials(row, serial_nos - (allowed or _get_lot_members(lots)))
	return [
		frappe._dict(lots=[lot], qty=len(lot_serial_nos), serial_nos=lot_serial_nos)
		for lot in lots
		if (lot_serial_nos := serial_nos & rejected[lot.name])
	]


def _get_row_tracking(row):
	"""The row's serial and batch identity, including a bundle stamped only on
	the database row during submission."""
	tracking = frappe._dict(
		item_code=row.item_code,
		serial_no=row.get("serial_no"),
		batch_no=row.get("batch_no"),
		serial_and_batch_bundle=row.get("serial_and_batch_bundle"),
		stock_qty=row.get("stock_qty"),
		qty=row.get("qty"),
	)
	if not (tracking.serial_no or tracking.batch_no or tracking.serial_and_batch_bundle):
		tracking.serial_and_batch_bundle = frappe.db.get_value(
			row.doctype, row.name, "serial_and_batch_bundle"
		)
	return tracking


def _get_lot_members(lots):
	return set().union(*(get_lot_serial_members(lot) for lot in lots))


def _validate_return_serials(row, stray_serial_nos):
	"""A return sends back only the serials its lots rejected, or any of their
	own serials when no per-unit verdict was recorded. The stock ledger already
	ensures each serial was still in the Quality warehouse."""
	if stray_serial_nos:
		frappe.throw(
			_(
				"Row #{0}: Serial No {1} is not rejected stock of this receipt awaiting return. Accepted "
				"or undecided units leave quarantine through a Quality Control Release."
			).format(row.idx, ", ".join(sorted(get_serial_numbers(row.item_code, stray_serial_nos)))),
			title=_("Serial Not Awaiting Return"),
		)


def _book_return_allocation(doc, row, portion):
	"""Take the portion out of its lots' rejected outstanding, record what came
	from where, and return what the lots could not cover."""
	qty = portion.qty
	for candidate in portion.lots:
		if qty <= 0:
			break

		lot = frappe.get_doc("Quality Control Lot", candidate.name, for_update=True)
		allocated = min(get_rejected_outstanding_qty(lot), qty)
		if allocated <= 0:
			continue

		_add_returned_qty(lot, allocated)
		frappe.get_doc(
			{
				"doctype": "Quality Control Lot Return Allocation",
				"voucher_type": doc.doctype,
				"voucher_no": doc.name,
				"voucher_detail_no": row.name,
				"quality_control_lot": lot.name,
				"qty": allocated,
				"batch_no": lot.batch_no,
				"serial_no": "\n".join(sorted(get_serial_numbers(row.item_code, portion.serial_nos)))
				if portion.serial_nos
				else row.get("serial_no"),
			}
		).insert(ignore_permissions=True)
		qty = flt(qty - allocated, lot.precision("returned_qty"))
	return qty


def _reverse_return_allocation(doc, row):
	"""Give back exactly what this return row took, to the lots it took it from.

	Re-running the allocator here would walk today's totals instead of the ones
	that existed at submission, so cancelling one return could unwind another
	return's allocation and silently reassign it to a different lot.
	"""
	allocations = frappe.get_all(
		"Quality Control Lot Return Allocation",
		filters={
			"voucher_type": doc.doctype,
			"voucher_no": doc.name,
			"voucher_detail_no": row.get("name"),
		},
		fields=["name", "quality_control_lot", "qty"],
	)

	for allocation in allocations:
		lot = frappe.get_doc("Quality Control Lot", allocation.quality_control_lot, for_update=True)
		_add_returned_qty(lot, -flt(allocation.qty))
		frappe.delete_doc(
			"Quality Control Lot Return Allocation",
			allocation.name,
			ignore_permissions=True,
			force=True,
		)


def _add_returned_qty(lot, qty):
	lot.returned_qty = flt(flt(lot.returned_qty) + qty, lot.precision("returned_qty"))
	lot.save(ignore_permissions=True)


@frappe.whitelist()
def make_purchase_return_for_lot(lot_name: str):
	"""A purchase return pre-filled with the lot's rejected quantity awaiting return.

	Built from the lot's source document, trimmed to the lot's own source row, with the
	quantity set to the rejected-outstanding units and the Quality Control
	warehouse as the source — the only stock a return may take out of quarantine.
	"""
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	lot = frappe.get_doc("Quality Control Lot", lot_name)
	lot.check_permission("read")

	if lot.source_document_type not in RETURN_DOCTYPES:
		frappe.throw(
			_(
				"A purchase return applies only to lots sourced from a Purchase Receipt, Purchase "
				"Invoice or Subcontracting Receipt. Lot {0} came from {1}."
			).format(get_link_to_form("Quality Control Lot", lot.name), frappe.bold(lot.source_document_type))
		)

	outstanding = get_rejected_outstanding_qty(lot)
	if outstanding <= 0:
		frappe.throw(
			_("Quality Control Lot {0} has no rejected quantity awaiting return.").format(
				get_link_to_form("Quality Control Lot", lot.name)
			)
		)

	return_doc = make_return_doc(lot.source_document_type, lot.source_document)
	source_row_field = get_return_against_item_fields(lot.source_document_type)
	# the source row may also come back as a released row from the store
	row = next(
		(
			row
			for row in return_doc.items
			if row.get(source_row_field) == lot.source_document_row and row.warehouse == lot.quality_warehouse
		),
		None,
	)
	if not row:
		frappe.throw(
			_("{0} has no returnable row for item {1} in {2}.").format(
				get_link_to_form(lot.source_document_type, lot.source_document),
				get_link_to_form("Item", lot.item_code),
				get_link_to_form("Warehouse", lot.quality_warehouse),
			)
		)

	return_doc.set("items", [row])
	# only the lot's rejected stock goes back, not the receipt row's Rejected Qty
	row.rejected_qty = 0
	set_return_stock_qty(row, outstanding)

	# the return carries the lot's batch and exactly the rejected serials still
	# held in quarantine
	_stamp_return_tracking(
		return_doc,
		row,
		lot.quality_warehouse,
		outstanding,
		batch_no=lot.batch_no,
		serial_nos=_rejected_serials_awaiting_return(lot, outstanding),
	)

	return return_doc


def trim_return_to_rejected_outstanding(return_doc):
	"""Shape a purchase return around the quality verdicts.

	A row drawing from a Quality Control warehouse offers its released units
	from the warehouse they were quarantined from, as ordinary stock, and its
	rejected units still awaiting return from quarantine. Pending stock is never
	offered. Rows from normal warehouses are untouched.
	"""
	source_inspections = _get_source_row_inspections(return_doc)
	kept = []
	touched = False
	for row in return_doc.items:
		warehouse = row.get("warehouse")
		if not warehouse or not is_quality_warehouse(warehouse):
			# Block flow: stock was never held, but the row's inspection still
			# knows what was rejected — prefill as an editable default
			source_row = _get_return_source(return_doc, row)[1]
			_prefill_rejections_from_row_inspection(return_doc, row, source_inspections.get(source_row))
			kept.append(row)
			continue

		touched = True
		kept.extend(_get_quarantined_return_rows(return_doc, row, warehouse))

	if touched and not kept:
		frappe.throw(
			_(
				"Nothing can be returned yet. Pending stock needs its inspection decision, and "
				"accepted stock needs its Quality Control Release first."
			),
			title=_("Nothing To Return"),
		)

	if touched:
		return_doc.set("items", kept)
		for idx, row in enumerate(return_doc.items, start=1):
			row.idx = idx


def _get_quarantined_return_rows(return_doc, row, warehouse):
	"""The rows returning a receipt row routed into quarantine: its released units,
	then its rejected units still awaiting return."""
	# each row offers what its own receipt row's lots hold, so rows of one
	# item never offer the same rejected stock twice
	source, source_row = _get_return_source(return_doc, row)
	lots = _rejected_outstanding_lots(row.item_code, warehouse, source=source, source_row=source_row)

	rows = []
	if released_row := _get_released_return_row(return_doc, row, lots):
		rows.append(released_row)
		# the receipt row's Rejected Qty goes back once, on the released row
		row.rejected_qty = 0
	if _trim_to_rejected_outstanding(return_doc, row, warehouse, lots):
		rows.append(row)
	return rows


def _get_released_return_row(return_doc, row, lots):
	"""A copy of the row returning its released units from the warehouse they were
	quarantined from, with the row's serials that are still there."""
	store = next((lot.quarantined_from_warehouse for lot in lots if lot.quarantined_from_warehouse), None)
	if not store:
		return None

	released_qty = _get_released_qty(row, lots)
	serial_nos = _get_released_serial_nos(lots, store)
	if serial_nos is not None:
		released_qty = min(released_qty, len(serial_nos))
	if released_qty <= 0:
		return None

	released_row = frappe.copy_doc(row)
	released_row.warehouse = store
	set_return_stock_qty(released_row, released_qty)
	if serial_nos:
		_stamp_return_tracking(
			return_doc,
			released_row,
			store,
			released_qty,
			batch_no=lots[0].batch_no if len(lots) == 1 else None,
			serial_nos=serial_nos[: int(released_qty)],
		)
	return released_row


def _get_released_qty(row, lots):
	"""What is left to return of the row, less what quarantine holds or disposed of."""
	held_qty = sum(get_expected_hold_qty(lot) + flt(lot.disposed_qty) for lot in lots)
	return flt(get_row_stock_qty(row) - held_qty, frappe.get_precision("Quality Control Lot", "accepted_qty"))


def _get_released_serial_nos(lots, store):
	"""The receipt row's serials now in the store, which only a release puts there.
	None for an item without serials."""
	if not frappe.get_cached_value("Item", lots[0].item_code, "has_serial_no"):
		return None
	members = get_lot_serial_members(lots[0])
	return sorted(get_available_serial_nos(list(members), store)) if members else []


def set_return_stock_qty(row, stock_qty):
	"""Return this stock qty on the row, in its UOM, with Received Qty = Accepted + Rejected Qty."""
	quantities = {"qty": stock_qty}
	if flt(row.get("rejected_qty")):
		quantities["rejected_qty"] = abs(flt(row.rejected_qty)) * (flt(row.conversion_factor) or 1)
	set_qty_left_to_return(row, quantities)

	if row.meta.has_field("stock_qty"):
		row.stock_qty = -flt(stock_qty, row.precision("stock_qty"))
	if row.meta.has_field("received_qty"):
		row.received_qty = flt(flt(row.qty) + flt(row.get("rejected_qty")), row.precision("received_qty"))


def _trim_to_rejected_outstanding(return_doc, row, warehouse, lots):
	"""Trim the row to its lots' rejected stock awaiting return, with the lot's
	batch and the rejected serials stamped. False when nothing awaits return."""
	outstanding = sum(max(get_rejected_outstanding_qty(lot), 0) for lot in lots)
	if outstanding <= 0:
		return False

	set_return_stock_qty(row, outstanding)

	if len(lots) == 1:
		lot = frappe.get_doc("Quality Control Lot", lots[0].name)
		_stamp_return_tracking(
			return_doc,
			row,
			warehouse,
			outstanding,
			batch_no=lot.batch_no,
			serial_nos=_rejected_serials_awaiting_return(lot, outstanding),
		)
	else:
		_clear_tracking(row)
	return True


def _stamp_return_tracking(return_doc, row, warehouse, qty, batch_no=None, serial_nos=None):
	"""Replace the row's tracking with this batch and these serials, out of the warehouse."""
	_clear_tracking(row)
	row.update(
		stamp_tracking_on_outward_row(
			{},
			item_code=row.item_code,
			warehouse=warehouse,
			qty=qty,
			company=return_doc.company,
			batch_no=batch_no,
			serial_nos=serial_nos,
			voucher_type=return_doc.doctype,
		)
	)


def _clear_tracking(row):
	row.serial_and_batch_bundle = None
	row.batch_no = None
	row.serial_no = None


def _get_source_row_inspections(return_doc):
	"""The inspection on each row of the returned receipt."""
	return dict(
		frappe.get_all(
			get_items_doctype(return_doc.doctype),
			filters={"parent": return_doc.return_against, "quality_inspection": ("is", "set")},
			fields=["name", "quality_inspection"],
			as_list=True,
		)
	)


def _prefill_rejections_from_row_inspection(return_doc, row, inspection_name):
	"""Best-effort prefill for Block-flow returns.

	Without quarantine there is no lot ledger or lock — the rejected units sit
	saleable in the store — so this only proposes a default: the inspection's
	rejected unit count minus what prior returns already took, with the rejected
	serials still present in the warehouse. The row stays editable.
	"""
	if not inspection_name:
		return

	inspection = frappe.get_doc("Quality Inspection", inspection_name)
	if inspection.docstatus != 1 or not inspection.get("unit_readings"):
		return
	split = get_verdict_split(inspection, inspection.unit_quantity)
	if not split.rejected_qty:
		return

	prior_returns = frappe.get_all(
		return_doc.doctype,
		filters={"return_against": return_doc.return_against, "docstatus": 1},
		pluck="name",
	)
	already_returned = 0.0
	if prior_returns:
		already_returned = abs(
			flt(
				frappe.db.get_value(
					f"{return_doc.doctype} Item",
					{"parent": ("in", prior_returns), "item_code": row.item_code},
					"sum(qty)",
				)
			)
		)

	outstanding = flt(min(split.rejected_qty - already_returned, abs(flt(row.qty))), row.precision("qty"))
	if outstanding <= 0:
		return

	# a transaction row's units are counted in its UOM
	set_return_stock_qty(row, outstanding * (flt(row.conversion_factor) or 1))

	rejected_serials = list(get_serial_names(row.item_code, split.rejected_serials).values())
	if rejected_serials:
		rejected_serials = frappe.get_all(
			"Serial No",
			filters={"name": ("in", rejected_serials), "warehouse": row.get("warehouse")},
			pluck="name",
			order_by="name",
			limit=int(outstanding),
		)
	if rejected_serials:
		row.serial_and_batch_bundle = None
		row.serial_no = None
		tracking = stamp_tracking_on_outward_row(
			{},
			item_code=row.item_code,
			warehouse=row.get("warehouse"),
			qty=outstanding,
			company=return_doc.company,
			batch_no=row.get("batch_no"),
			serial_nos=rejected_serials,
			voucher_type=return_doc.doctype,
		)
		row.update(tracking)
