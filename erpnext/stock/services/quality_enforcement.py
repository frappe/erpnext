# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Enforce Block and Warn inspection points when a stock document is saved or submitted."""

import frappe
from frappe import _
from frappe.utils import flt

from erpnext.stock.services.quality_tracking import get_row_batch_nos, get_stock_rows, row_inspections


def validate_inspection_references(doc):
	"""A row may link only an inspection made for this document and the row's item."""
	rows = [row for row in get_stock_rows(doc) if row.get("quality_inspection")]
	if not rows:
		return

	inspections = {
		inspection.name: inspection
		for inspection in frappe.get_all(
			"Quality Inspection",
			filters={"name": ("in", {row.quality_inspection for row in rows})},
			fields=["name", "reference_type", "reference_name", "item_code"],
		)
	}
	for row in rows:
		inspection = inspections.get(row.quality_inspection)
		if not inspection:
			continue
		if (inspection.reference_type, inspection.reference_name) != (doc.doctype, doc.name):
			frappe.throw(
				_(
					"Row #{0}: Please select a valid Quality Inspection with Reference Type {1} and Reference Name {2}."
				).format(row.idx, frappe.bold(doc.doctype), frappe.bold(doc.name))
			)
		if inspection.item_code != row.item_code:
			frappe.throw(
				_("Row #{0}: Please select a valid Quality Inspection with Item Code {1}.").format(
					row.idx, frappe.bold(row.item_code)
				)
			)


def enforce_inspection_points(doc, plan):
	"""Enforce Block / Warn inspection points on a stock transaction.

	Quarantine is handled by warehouse routing and does not gate the document
	here. Block stops submission when the row's Quality Inspection is missing,
	unsubmitted or rejected; Warn only flags it.
	"""
	from frappe.utils import get_link_to_form

	submitting = doc.docstatus == 1

	for point in plan.for_action("Block", "Warn"):
		block = point.action == "Block"
		row = point.row
		qi = row.get("quality_inspection")

		if not qi:
			if block:
				msg = _("Row #{0}: Quality Inspection is required for Item {1}.").format(
					row.idx, get_link_to_form("Item", row.get("item_code"))
				)
				if submitting:
					frappe.throw(msg, title=_("Inspection Required"))
				else:
					frappe.msgprint(msg, title=_("Inspection Required"), indicator="orange", alert=True)
			else:
				# Warn never demands — it nudges
				frappe.msgprint(
					_("Row #{0}: Quality Inspection not created for Item {1}.").format(
						row.idx, get_link_to_form("Item", row.get("item_code"))
					),
					indicator="orange",
					alert=True,
				)
			continue

		if not submitting:
			continue

		info = frappe.db.get_value("Quality Inspection", qi, ["docstatus", "status"], as_dict=True)
		link = get_link_to_form("Quality Inspection", qi)
		msg = None
		if not info or info.docstatus != 1:
			msg = _("Row #{0}: Quality Inspection {1} is not submitted.").format(row.idx, link)
		elif info.status == "Rejected" and not _row_honours_rejection(row):
			msg = _(
				"Row #{0}: Quality Inspection {1} was rejected. Receive the goods as Rejected "
				"Quantity only (Apply → Inspection Outcome), or remove the row."
			).format(row.idx, link)

		if msg:
			if block:
				frappe.throw(msg, title=_("Quality Inspection"))
			else:
				frappe.msgprint(msg, title=_("Quality Inspection"), indicator="orange", alert=True)
			continue

		if block:
			_validate_identity_covered(doc, row)


def _row_honours_rejection(row):
	"""A wholly rejected verdict may still be honoured, not defied.

	Nothing accepted, everything booked as rejected quantity bound for the
	supplier return. Rows without a rejected quantity (deliveries, stock
	entries) have no such way out and stay blocked.
	"""
	return flt(row.get("rejected_qty")) > 0 and not flt(row.get("qty"))


def _validate_identity_covered(doc, row):
	"""Identity known before submission must be spoken for by the row's verdicts.

	A batch is a quality boundary of its own: each one moving needs a
	submitted inspection naming it, and a verdict naming none on such a row
	is ambiguous evidence that must be cancelled. Serials need no rule here:
	the inspection itself refuses to submit unnamed when the row has serials
	to name. Identity born at the document's submission cannot be
	pre-inspected — rows without any stay exempt.
	"""
	from frappe.utils import get_link_to_form

	row_batches = get_row_batch_nos(row)
	if not row_batches:
		return

	covered = set()
	for inspection in row_inspections(doc, row):
		if not inspection.batch_no:
			frappe.throw(
				_(
					"Row #{0}: Quality Inspection {1} names no batch, but this row moves batched "
					"stock — the verdict cannot say which batch it judged. Cancel {1} and "
					"inspect each batch by name."
				).format(row.idx, get_link_to_form("Quality Inspection", inspection.name)),
				title=_("Verdict Names No Batch"),
			)
		covered.add(inspection.batch_no)
	missing = sorted(row_batches - covered)
	if missing:
		frappe.throw(
			_(
				"Row #{0}: batch(es) {1} carry no verdict — every batch moving must be covered "
				"by a submitted Quality Inspection naming it."
			).format(
				row.idx,
				", ".join(get_link_to_form("Batch", batch) for batch in missing),
			),
			title=_("Batches Not Inspected"),
		)
