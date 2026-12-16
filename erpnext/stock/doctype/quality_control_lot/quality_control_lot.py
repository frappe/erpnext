# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, get_link_to_form, nowdate


class QualityControlLot(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		accepted_qty: DF.Float
		batch_no: DF.Link | None
		company: DF.Link | None
		decided_qty: DF.Float
		disposed_qty: DF.Float
		inspection_basis: DF.Literal["Sample", "Each Quantity"]
		inspection_template: DF.Link | None
		item_code: DF.Link
		naming_series: DF.Literal["QCLOT-.YYYY.-"]
		pending_qty: DF.Float
		periodic_quality_check: DF.Link | None
		quality_trigger: DF.Link | None
		quality_warehouse: DF.Link
		received_qty: DF.Float
		rejected_qty: DF.Float
		returned_qty: DF.Float
		source_document: DF.DynamicLink | None
		source_document_row: DF.Data | None
		source_document_type: DF.Link | None
		source_posting_datetime: DF.Datetime | None
		stock_uom: DF.Link | None
		status: DF.Literal[
			"Under Inspection", "Awaiting Release", "Partially Released", "Released", "Rejected"
		]
	# end: auto-generated types

	def onload(self):
		from erpnext.stock.services.quality_warehouse import get_store_warehouse

		# the release dialog defaults to the unique store pointing at this
		# lot's Quality Control warehouse; ambiguity leaves the choice open
		self.set_onload("default_release_warehouse", get_store_warehouse(self.quality_warehouse))
		self.set_onload("rejected_outstanding_qty", get_rejected_outstanding_qty(self))

	def on_update(self):
		self._sync_source_quality_status()

	def on_trash(self):
		"""The lot is the only handle on quarantined stock, so only the cascade may drop it.

		Deleting a lot by hand strands its stock in the Quality Control warehouse:
		the ledger still refuses to let it out, and nothing is left to inspect or
		release it with. Cancelling the source document is the supported unwind,
		and it reverses the stock in the same breath.
		"""
		if self.is_source_cancelled():
			return

		frappe.throw(
			_(
				"Quality Control Lot {0} is maintained by the system and cannot be deleted. "
				"Cancel {1} to unwind the quarantined stock along with its lot."
			).format(
				frappe.bold(self.name),
				get_link_to_form(self.source_document_type, self.source_document)
				if self.source_document
				else _("its source document"),
			),
			title=_("System Managed Lot"),
		)

	def is_source_cancelled(self):
		return bool(self.source_document) and (
			frappe.db.get_value(self.source_document_type, self.source_document, "docstatus") == 2
		)

	def after_delete(self):
		self._sync_source_quality_status()

	def _sync_source_quality_status(self):
		from erpnext.stock.services.quality_quarantine import sync_source_document_quality_status

		sync_source_document_quality_status(self.source_document_type, self.source_document)

	def validate(self):
		self.validate_quantities()
		self.set_pending_qty_and_status()

	def validate_quantities(self):
		"""Each booking stays within the quantity that backs it."""
		precision = self.precision("received_qty")
		limits = (
			(self.decided_qty, self.received_qty, _("Decided Qty cannot exceed Received Qty.")),
			(
				self.accepted_qty,
				flt(self.decided_qty) - flt(self.rejected_qty),
				_("Accepted Qty cannot exceed Decided Qty less Rejected Qty."),
			),
			(
				flt(self.returned_qty) + flt(self.disposed_qty),
				self.rejected_qty,
				_("Returned Qty and Disposed Qty together cannot exceed Rejected Qty."),
			),
		)
		for qty, limit, message in limits:
			if flt(qty, precision) > flt(limit, precision):
				frappe.throw(
					_("Quality Control Lot {0}: {1}").format(frappe.bold(self.name), message),
					title=_("Invalid Lot Quantities"),
				)

	def set_pending_qty_and_status(self):
		self.pending_qty = flt(
			flt(self.received_qty) - flt(self.accepted_qty) - flt(self.rejected_qty),
			self.precision("pending_qty"),
		)

		undecided = self.undecided_qty()
		awaiting_release = self.awaiting_release_qty()
		moved = flt(self.accepted_qty) + flt(self.rejected_qty)
		if undecided > 0:
			# inspections may decide the lot in parts; until every unit is
			# decided the lot stays under inspection — Partially Released only
			# once accepted stock has actually left (a rejection is a verdict,
			# not a movement)
			self.status = "Partially Released" if flt(self.accepted_qty) > 0 else "Under Inspection"
		elif awaiting_release > 0:
			if flt(self.accepted_qty) > 0:
				self.status = "Partially Released"
			else:
				# the verdict is in but no stock has left yet — typically no
				# unique release warehouse, so the release awaits the user
				self.status = "Awaiting Release"
		elif flt(self.received_qty) <= 0 or moved <= 0:
			self.status = "Under Inspection"
		elif flt(self.accepted_qty) <= 0:
			self.status = "Rejected"
		else:
			self.status = "Released"

	def undecided_qty(self):
		return flt(flt(self.received_qty) - flt(self.decided_qty), self.precision("decided_qty"))

	def awaiting_release_qty(self):
		return flt(
			flt(self.decided_qty) - flt(self.rejected_qty) - flt(self.accepted_qty),
			self.precision("accepted_qty"),
		)


def get_rejected_outstanding_qty(lot) -> float:
	"""Rejected stock of a lot (document or row) neither returned nor disposed yet."""
	return flt(
		flt(lot.rejected_qty) - flt(lot.returned_qty) - flt(lot.disposed_qty),
		frappe.get_precision("Quality Control Lot", "rejected_qty"),
	)


def get_expected_hold_qty(lot) -> float:
	"""What a lot (document or row) should still hold in its Quality warehouse."""
	return flt(
		flt(lot.pending_qty) + get_rejected_outstanding_qty(lot),
		frappe.get_precision("Quality Control Lot", "pending_qty"),
	)


@frappe.whitelist()
def make_inspections_for_lots(lots: str) -> list[str]:
	"""Draft a Quality Inspection for each of several lots awaiting one.

	A receipt spanning batches mints a lot per batch, and inspecting them meant
	opening every lot in turn. Each draft arrives with the identity and template
	its lot already knows, so the inspector is left with the readings.
	"""
	frappe.has_permission("Quality Inspection", "create", throw=True)

	created = []
	for lot_name in frappe.parse_json(lots):
		lot = frappe.get_doc("Quality Control Lot", lot_name)
		lot.check_permission("read")

		undecided_qty = lot.undecided_qty()
		if undecided_qty <= 0:
			continue

		inspection = frappe.new_doc("Quality Inspection")
		inspection.inspection_type = "Incoming"
		inspection.reference_type = "Quality Control Lot"
		inspection.reference_name = lot.name
		inspection.item_code = lot.item_code
		inspection.inspected_by = frappe.session.user
		inspection.report_date = nowdate()
		inspection.quality_inspection_template = lot.inspection_template
		inspection.inspection_basis = lot.inspection_basis
		if lot.inspection_basis != "Each Quantity":
			inspection.sample_size = undecided_qty
		inspection.insert()
		created.append(inspection.name)

	if not created:
		frappe.throw(
			_("Every Quality Control Lot on this document has already been decided."),
			title=_("Nothing To Inspect"),
		)

	return created


@frappe.whitelist()
def get_batch_summary(lot_name: str):
	"""The lot's batch with its live quarantine balance against the expected hold.

	The lot ledger says what should still be in the Quality Control warehouse
	(pending plus rejected stock not yet returned or disposed); the batch's
	actual balance there says what is. Computed fresh so a mismatch — however it
	came about — is visible right on the lot.
	"""
	from erpnext.stock.doctype.batch.batch import get_batch_qty

	lot = frappe.get_doc("Quality Control Lot", lot_name)
	lot.check_permission("read")
	if not lot.batch_no:
		return None

	return {
		"batch_no": lot.batch_no,
		"held_qty": flt(get_batch_qty(lot.batch_no, lot.quality_warehouse)),
		"expected_qty": get_expected_hold_qty(lot),
	}


@frappe.whitelist()
def get_serial_numbers(lot_name: str):
	"""The lot's serials with their inspection verdict and current whereabouts.

	Membership comes from the lot's source document rows (the serials that
	physically entered quarantine with this lot), the verdict from the deciding
	inspections' per-unit verdicts, and the state from where each serial sits now —
	computed fresh, since serials leave the lot piecemeal through releases,
	returns and dispositions.
	"""
	from erpnext.stock.services.quality_quarantine import get_lot_serial_members
	from erpnext.stock.services.quality_warehouse import is_rejected_warehouse

	lot = frappe.get_doc("Quality Control Lot", lot_name)
	lot.check_permission("read")
	if not frappe.get_cached_value("Item", lot.item_code, "has_serial_no"):
		return []

	members = get_lot_serial_members(lot)
	if not members:
		return []

	from erpnext.stock.services.quality_release import _union_unit_serials

	verdicts = {}
	for serial in _union_unit_serials(lot, "Accepted"):
		verdicts[serial] = "Accepted"
	for serial in _union_unit_serials(lot, "Rejected"):
		verdicts[serial] = "Rejected"

	serials = []
	for serial in frappe.get_all(
		"Serial No",
		filters={"name": ("in", list(members))},
		fields=["name", "warehouse", "batch_no"],
		order_by="name",
	):
		# a per-batch lot covers only its own batch's serials
		if lot.batch_no and serial.batch_no and serial.batch_no != lot.batch_no:
			continue

		if serial.warehouse == lot.quality_warehouse:
			state = "In Quarantine"
		elif is_rejected_warehouse(serial.warehouse):
			state = "Rejected Stock"
		elif serial.warehouse:
			state = "Released"
		else:
			state = "Returned"

		serials.append(
			{
				"serial_no": serial.name,
				"verdict": verdicts.get(serial.name),
				"warehouse": serial.warehouse,
				"state": state,
			}
		)
	return serials
