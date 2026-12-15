# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Resolve which quality inspections a stock transaction requires.

Each item row of a stock voucher is decomposed into directional movements
(inbound into a target warehouse, outbound out of a source warehouse). Each
movement is matched against the Quality Triggers of the item and its Item
Groups, most-specific first, to produce the set of required inspection points.

This module only *resolves* points; enforcing them (block / warn / quarantine)
is wired separately.
"""

import frappe
from frappe import _
from frappe.utils import get_link_to_form

from erpnext.stock.services.quality_events import INBOUND, filters_for, movements_of
from erpnext.stock.services.quality_scope import (
	get_sample_size,
	inspection_template_for,
	records_for_item,
)


def item_has_trigger_for_doctype(item_code, document_type):
	"""Whether an item (or its Item Group ancestors) has any trigger for a doctype.

	Used to offer the "Make Quality Inspection" button. Looser than full
	resolution (it ignores warehouse / direction / party specifics) on purpose —
	the precise gate is applied at submission.
	"""
	return bool(get_trigger_for_doctype(item_code, document_type))


def get_trigger_for_doctype(item_code, document_type):
	"""The item's most specific Quality Trigger for a document type, or None.

	Looser than full resolution (warehouse / party specifics ignored), used for
	form defaults; the precise gate is applied at submission.
	"""
	for trigger in records_for_item("Quality Trigger", item_code):
		if any(event.document_type == document_type for event in trigger.events):
			return trigger
	return None


def get_inspection_basis(item_code, document_type):
	"""The inspection basis (Sample / Each Quantity) of the item's most specific
	trigger for a document type. Items without a trigger inspect on a sample."""
	trigger = get_trigger_for_doctype(item_code, document_type)
	return (trigger.inspection_basis if trigger else None) or "Sample"


def _is_internal_transfer(doc):
	return bool(doc.get("is_internal_supplier") or doc.get("is_internal_customer"))


def _matching_event(trigger, doc, direction):
	for event in trigger.events:
		if event.document_type != doc.doctype or event.direction != direction:
			continue
		# Stock Entry Type filter (blank = any type)
		if doc.doctype == "Stock Entry" and event.stock_entry_type:
			if event.stock_entry_type != doc.get("stock_entry_type"):
				continue
		return event
	return None


def _header_filters_pass(trigger, doc, row, warehouse):
	filters = filters_for(doc.doctype)

	# the movement's warehouse: the target inbound, the source outbound
	if trigger.warehouse and trigger.warehouse != warehouse:
		return False

	# party filters apply only to the documents that carry that party
	if filters["supplier"] and trigger.supplier and doc.get("supplier") != trigger.supplier:
		return False
	if filters["customer"] and trigger.customer and doc.get("customer") != trigger.customer:
		return False

	# External / Internal Transfer filter (blank = both)
	if filters["transfer_type"] and trigger.transfer_type:
		internal = _is_internal_transfer(doc)
		if trigger.transfer_type == "Internal Transfer" and not internal:
			return False
		if trigger.transfer_type == "External" and internal:
			return False

	# optional Python condition against the row / doc
	if trigger.condition:
		try:
			if not frappe.safe_eval(trigger.condition, None, {"doc": doc, "row": row}):
				return False
		except Exception:
			item_code = row.get("item_code")
			frappe.log_error(
				title="Quality trigger condition failed",
				message=_("Quality Trigger {0}, evaluating {1} against {2} {3} (item {4})").format(
					trigger.name,
					trigger.condition,
					doc.doctype,
					doc.name,
					item_code,
				)
				+ "\n\n"
				+ frappe.get_traceback(),
			)
			frappe.throw(
				_(
					"Quality trigger condition on {0} could not be evaluated for item {1}: {2}<br><br>"
					"Fix the condition before submitting — stock is not cleared while the rule that "
					"decides its inspection is broken."
				).format(
					get_link_to_form("Quality Trigger", trigger.name),
					get_link_to_form("Item", item_code),
					frappe.bold(trigger.condition),
				),
				title=_("Broken Quality Trigger"),
			)

	return True


def _matching_trigger(triggers, doc, row, direction, warehouse):
	for trigger in triggers:
		event = _matching_event(trigger, doc, direction)
		if event and _header_filters_pass(trigger, doc, row, warehouse):
			return trigger, event
	return None, None


def _decided_in_custody(doc, row):
	"""Whether a custody inspection already decided this receiving row's goods."""
	if doc.doctype not in ("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"):
		return False
	if not row.get("goods_inward_note"):
		return False

	from erpnext.stock.doctype.goods_inward_note.goods_inward_note import ORDER_REFERENCE_FIELDS

	order_item_field = ORDER_REFERENCE_FIELDS[doc.doctype][1]
	note_rows = frappe.get_all(
		"Goods Inward Note Item",
		filters={"parent": row.goods_inward_note, "order_item": row.get(order_item_field)},
		pluck="name",
	)
	if not note_rows:
		return False

	# partial verdicts are safe to exempt: the receipt is capped to decided units
	return bool(
		frappe.db.exists(
			"Quality Inspection",
			{
				"reference_type": "Goods Inward Note",
				"child_row_reference": ("in", note_rows),
				"docstatus": 1,
			},
		)
	)


def resolve_inspection_points(doc):
	"""Return the inspection points a transaction requires.

	One point per matching movement, using the most-specific trigger. Movements
	with no matching trigger produce nothing.
	"""
	points = []
	triggers_by_item = {}

	for row, direction, warehouse in movements_of(doc):
		item_code = row.get("item_code")
		if not item_code:
			continue

		# goods decided by a custody inspection are not re-inspected on receipt
		if direction == INBOUND and _decided_in_custody(doc, row):
			continue

		if item_code not in triggers_by_item:
			triggers_by_item[item_code] = records_for_item("Quality Trigger", item_code)

		trigger, event = _matching_trigger(triggers_by_item[item_code], doc, row, direction, warehouse)
		if not trigger:
			continue

		qty = row.get("stock_qty") or row.get("qty")
		points.append(
			frappe._dict(
				item_code=item_code,
				qty=qty,
				direction=direction,
				warehouse=warehouse,
				row=row,
				quality_trigger=trigger.name,
				event=event,
				action=event.action,
				inspection_template=inspection_template_for(trigger, item_code),
				inspection_basis=trigger.inspection_basis or "Sample",
				sample_size=get_sample_size(trigger, qty),
				trigger=trigger,
			)
		)

	return points
