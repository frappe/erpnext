# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Quality inspection validation for stock transactions.

Extracted from ``StockController``. Validates that items requiring quality
inspection have a present / submitted / non-rejected Quality Inspection.
"""

import frappe
from frappe import _

from erpnext.exceptions import (
	QualityInspectionNotSubmittedError,
	QualityInspectionRejectedError,
	QualityInspectionRequiredError,
)

# Doctype -> the document-level "inspection required" flag.
#
# The old per-Item flags (inspection_required_before_purchase / _delivery) have
# been removed in favour of the Item Quality Trigger model. This map is emptied
# as part of that refactor; document-level enforcement is reimplemented by the
# trigger-resolution engine in a later step. Stock Entry inward inspection
# (driven by the document-level `inspection_required` flag) is unaffected.
INSPECTION_FIELDNAME_MAP = {}

# Purposes whose inward (t_warehouse) row is inspected.
QI_INCOMING_PURPOSES = (
	"Material Receipt",
	"Repack",
	"Receive from Customer",
	"Subcontracting Return",
)

# Purposes whose outgoing (s_warehouse) row is inspected. This is an explicit
# allow-list rather than "everything that isn't incoming" so a new purpose can't
# silently start requiring a QI. Material Consumption for Manufacture is left out
# on purpose: an inspection_required BOM inspects the manufactured output (handled
# by the "Manufacture" finished-good rule), not each consumed raw material.
# Keep this in sync with erpnext.stock.qi_* helpers in transaction.js.
QI_OUTGOING_PURPOSES = (
	"Material Issue",
	"Material Transfer",
	"Material Transfer for Manufacture",
	"Send to Subcontractor",
	"Subcontracting Delivery",
	"Disassemble",
)


SECONDARY_ITEM_PURPOSES = ("Manufacture", "Repack", "Disassemble")


def is_inspection_exempt_secondary_row(doc, row) -> bool:
	"""Whether the row is a secondary item on a document that produces secondary items."""
	if not (row.get("secondary_item_type") or row.get("valuation_type")):
		return False

	if doc.doctype == "Stock Entry":
		return doc.purpose in SECONDARY_ITEM_PURPOSES

	return doc.doctype == "Subcontracting Receipt"


def stock_entry_row_requires_inspection(purpose, row):
	"""Check if this Stock Entry row need a Quality Inspection."""
	if purpose in SECONDARY_ITEM_PURPOSES and (row.get("secondary_item_type") or row.get("valuation_type")):
		return False
	if purpose == "Manufacture":
		return bool(row.is_finished_item)
	if purpose in QI_INCOMING_PURPOSES:
		return bool(row.t_warehouse)
	if purpose in QI_OUTGOING_PURPOSES:
		return bool(row.s_warehouse and row.s_warehouse != row.t_warehouse)
	return False


class QualityInspectionService:
	def __init__(self, doc) -> None:
		self.doc = doc

	def validate_inspection(self):
		"""Checks if quality inspection is set/ is valid for Items that require inspection."""
		inspection_required_fieldname = INSPECTION_FIELDNAME_MAP.get(self.doc.doctype)

		# return if inspection is not required on document level
		if (
			(not inspection_required_fieldname and self.doc.doctype != "Stock Entry")
			or (self.doc.doctype == "Stock Entry" and not self.doc.inspection_required)
			or (self.doc.doctype in ["Sales Invoice", "Purchase Invoice"] and not self.doc.update_stock)
		):
			return

		inspections = self.get_row_inspections()
		for row in self.doc.get("items"):
			qi = inspections.get(row.quality_inspection) or frappe._dict()
			check_qi_reference(self.doc, row, qi)
			qi_required = False
			if inspection_required_fieldname and frappe.get_cached_value(
				"Item", row.item_code, inspection_required_fieldname
			):
				qi_required = True
			elif self.doc.doctype == "Stock Entry":
				qi_required = stock_entry_row_requires_inspection(self.doc.purpose, row)

			if is_inspection_exempt_secondary_row(self.doc, row):
				continue

			if qi_required:  # validate row only if inspection is required on item level
				if self.doc.doctype in [
					"Purchase Receipt",
					"Purchase Invoice",
					"Sales Invoice",
					"Delivery Note",
					"Subcontracting Receipt",
				] and frappe.get_single_value(
					"Stock Settings", "allow_to_make_quality_inspection_after_purchase_or_delivery"
				):
					continue

				self.validate_qi_presence(row)
				if self.doc.docstatus == 1:
					self.validate_qi_submission(row, qi)
					self.validate_qi_rejection(row, qi)

	def get_row_inspections(self):
		"""Return Quality Inspections of the rows, keyed by name."""
		names = [row.quality_inspection for row in self.doc.get("items") if row.get("quality_inspection")]
		if not names:
			return {}

		inspections = frappe.get_all(
			"Quality Inspection",
			filters={"name": ("in", names)},
			fields=["name", "reference_type", "reference_name", "item_code", "docstatus", "status"],
		)
		return {qi.name: qi for qi in inspections}

	def validate_qi_presence(self, row):
		"""Check if QI is present on row level. Warn on save and stop on submit if missing."""
		if not row.quality_inspection:
			msg = _("Row #{0}: Quality Inspection is required for Item {1}").format(
				row.idx, frappe.bold(row.item_code)
			)
			if self.doc.docstatus == 1:
				frappe.throw(msg, title=_("Inspection Required"), exc=QualityInspectionRequiredError)
			else:
				frappe.msgprint(msg, title=_("Inspection Required"), indicator="blue")

	def validate_qi_submission(self, row, qi):
		"""Check if QI is submitted on row level, during submission"""
		action = frappe.get_single_value("Stock Settings", "action_if_quality_inspection_is_not_submitted")

		if qi.docstatus != 1:
			link = frappe.utils.get_link_to_form("Quality Inspection", row.quality_inspection)
			msg = _("Row #{0}: Quality Inspection {1} is not submitted for the item: {2}").format(
				row.idx, link, row.item_code
			)
			if action == "Stop":
				frappe.throw(msg, title=_("Inspection Submission"), exc=QualityInspectionNotSubmittedError)
			else:
				frappe.msgprint(msg, alert=True, indicator="orange")

	def validate_qi_rejection(self, row, qi):
		"""Check if QI is rejected on row level, during submission"""
		action = frappe.get_single_value("Stock Settings", "action_if_quality_inspection_is_rejected")

		if qi.status != "Accepted":
			link = frappe.utils.get_link_to_form("Quality Inspection", row.quality_inspection)
			msg = _("Row #{0}: Quality Inspection {1} was rejected for item {2}").format(
				row.idx, link, row.item_code
			)
			if action == "Stop":
				frappe.throw(msg, title=_("Inspection Rejected"), exc=QualityInspectionRejectedError)
			else:
				frappe.msgprint(msg, alert=True, indicator="orange")


def validate_qi_reference(doc, row, item_code=None):
	if not row.get("quality_inspection"):
		return

	qi = frappe.db.get_value(
		"Quality Inspection",
		row.quality_inspection,
		["reference_type", "reference_name", "item_code"],
		as_dict=True,
	)
	check_qi_reference(doc, row, qi, item_code)


def check_qi_reference(doc, row, qi, item_code=None):
	if not qi:
		return

	if qi.reference_type != doc.doctype or qi.reference_name != doc.name:
		frappe.throw(
			_(
				"Row #{0}: Please select a valid Quality Inspection with Reference Type {1} and Reference Name {2}."
			).format(row.idx, frappe.bold(doc.doctype), frappe.bold(doc.name))
		)

	if qi.item_code != (item_code or row.item_code):
		frappe.throw(
			_("Row #{0}: Please select a valid Quality Inspection with Item Code {1}.").format(
				row.idx, frappe.bold(item_code or row.item_code)
			)
		)
