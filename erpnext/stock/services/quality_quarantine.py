# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Quarantine actions: mint Quality Control Lots when stock lands in a Quality Control warehouse.

This is deliberately route-agnostic — it reacts to a positive movement into a
Quality warehouse rather than re-resolving the trigger, so it works no matter how
the stock got there (receipt, transfer, redirect).
"""

import frappe
from frappe import _
from frappe.query_builder.functions import IfNull
from frappe.utils import flt, get_link_to_form

from erpnext.stock.services.quality_events import INBOUND, movements_of
from erpnext.stock.services.quality_scope import inspection_template_for
from erpnext.stock.services.quality_tracking import get_items_doctype
from erpnext.stock.services.quality_warehouse import get_quality_warehouse, is_quality_warehouse
from erpnext.stock.utils import get_combine_datetime


def get_lot_serial_members(lot) -> set[str]:
	"""The serials that physically entered quarantine with this lot.

	Bound to the lot's own source row: two rows of the same item on one document
	mint separate lots, and neither may inspect or release the other's serials.
	Lots minted before the row was recorded fall back to the whole document.
	"""
	from erpnext.stock.services.quality_tracking import get_row_serial_nos

	if not (lot.get("source_document_type") and lot.get("source_document")):
		return set()

	source_doctype = lot.get("source_document_type")
	child_doctypes = [get_items_doctype(source_doctype)]
	if source_doctype in ("Delivery Note", "Sales Invoice"):
		child_doctypes.append("Packed Item")

	filters = {"parent": lot.get("source_document"), "item_code": lot.get("item_code")}
	if lot.get("source_document_row"):
		filters["name"] = lot.get("source_document_row")

	members = set()
	for child_doctype in child_doctypes:
		for row in frappe.get_all(
			child_doctype, filters=filters, fields=["item_code", "serial_no", "serial_and_batch_bundle"]
		):
			members.update(get_row_serial_nos(row))
	return members


def announce_quarantine(doc, plan):
	"""Say on a draft where each Quarantine row goes on submit."""
	if getattr(doc, "_action", None) == "submit":
		return

	for point in _points_to_route(plan):
		frappe.msgprint(
			_("Row #{0}: Item {1} will be quarantined into {2} on submit.").format(
				point.row.idx,
				get_link_to_form("Item", point.item_code),
				get_link_to_form("Warehouse", _quality_warehouse_for(point)),
			),
			alert=True,
		)


def apply_quarantine_routing(doc, plan):
	"""Move Quarantine rows into their Quality Control Warehouse before submit.

	A draft keeps the warehouse the user entered. Several stores often share one
	Quality Control Warehouse, so the row keeps the entered warehouse in
	Quarantined From Warehouse. The plan was built in validate, before this
	moves any row.
	"""
	target_fieldname = get_inbound_warehouse_field(doc)

	for point in _points_to_route(plan):
		quality_warehouse = _quality_warehouse_for(point)
		point.row.quarantined_from_warehouse = point.warehouse
		point.row.set(target_fieldname, quality_warehouse)
		_redirect_draft_bundle(point.row, quality_warehouse)
		frappe.msgprint(
			_("Row #{0}: Item {1} is routed to {2} for quality inspection.").format(
				point.row.idx,
				get_link_to_form("Item", point.item_code),
				get_link_to_form("Warehouse", quality_warehouse),
			),
			alert=True,
		)


def _points_to_route(plan):
	return [
		point
		for point in plan.for_action("Quarantine")
		if point.direction == INBOUND and not is_quality_warehouse(point.warehouse)
	]


def _quality_warehouse_for(point):
	quality_warehouse = get_quality_warehouse(point.warehouse)
	if not quality_warehouse:
		frappe.throw(
			_(
				"Row #{0}: Item {1} requires quarantine for quality inspection, but warehouse {2} "
				"has no Quality Control Warehouse configured."
			).format(
				point.row.idx,
				get_link_to_form("Item", point.item_code),
				get_link_to_form("Warehouse", point.warehouse),
			),
			title=_("Quality Control Warehouse Missing"),
		)
	return quality_warehouse


def _redirect_draft_bundle(row, quality_warehouse):
	"""A draft Serial and Batch Bundle built before routing still points at the
	original warehouse — carry it along, or its validation rightly refuses."""
	bundle = row.get("serial_and_batch_bundle")
	if not bundle:
		return

	info = frappe.db.get_value("Serial and Batch Bundle", bundle, ["docstatus", "warehouse"], as_dict=True)
	if not info or info.docstatus != 0 or info.warehouse == quality_warehouse:
		return

	frappe.db.set_value(
		"Serial and Batch Bundle", bundle, "warehouse", quality_warehouse, update_modified=False
	)
	entry = frappe.qb.DocType("Serial and Batch Entry")
	frappe.qb.update(entry).set(entry.warehouse, quality_warehouse).where(entry.parent == bundle).run()


def get_inbound_warehouse_field(doc):
	return "t_warehouse" if doc.doctype == "Stock Entry" else "warehouse"


def validate_quality_warehouse_usage(doc):
	"""Refuse an inbound Quality Control Warehouse that routing did not pick.

	Routing fills it in on submit, so a draft names one only on a due re-test
	transfer. An amended row gets back the warehouse it was quarantined from,
	and is routed again.
	"""
	from erpnext.stock.services.quality_retest import is_due_retest_transfer

	for row, role, warehouse in movements_of(doc):
		if role != INBOUND or not is_quality_warehouse(warehouse):
			continue
		if is_due_retest_transfer(doc, row):
			continue

		store = doc.get("amended_from") and row.get("quarantined_from_warehouse")
		if store:
			row.set(get_inbound_warehouse_field(doc), store)
			row.quarantined_from_warehouse = None
			_redirect_draft_bundle(row, store)
			continue

		frappe.throw(
			_(
				"Row #{0}: {1} is a Quality Control Warehouse. Enter the warehouse the stock "
				"arrives in. On submit, a Quarantine trigger moves it into quarantine."
			).format(row.idx, get_link_to_form("Warehouse", warehouse)),
			title=_("Quality Control Warehouse"),
		)

	validate_rejected_and_target_warehouses(doc)


def validate_rejected_and_target_warehouses(doc):
	"""Refuse a Quality Control Warehouse as a row's Rejected or internal transfer Target Warehouse.

	Only routing puts stock into quarantine, with a lot; these warehouses are never routed."""
	for row, _role, _warehouse in movements_of(doc):
		for fieldname in ("rejected_warehouse", "target_warehouse"):
			warehouse = row.get(fieldname)
			if not is_quality_warehouse(warehouse):
				continue
			frappe.throw(
				_(
					"Row #{0}: {1} is a Quality Control Warehouse. Enter another {2}. Only a "
					"Quarantine trigger moves stock into quarantine, on submit."
				).format(row.idx, get_link_to_form("Warehouse", warehouse), _(row.meta.get_label(fieldname))),
				title=_("Quality Control Warehouse"),
			)


def stamp_tracking_on_outward_row(
	row, *, item_code, warehouse, qty, company, batch_no=None, serial_nos=None, voucher_type="Stock Entry"
):
	"""Stamp batch / serial identity on a generated outward row, honouring Stock Settings.

	With use_serial_batch_fields enabled the legacy fields carry the (single)
	batch or the serials' physical numbers; otherwise a Serial and Batch Bundle is
	created for the outward leg. Serial-tracked rows without an explicit list
	auto-pick. ``serial_nos`` are Serial No names.
	"""
	from frappe.utils import cint

	from erpnext.stock.services.quality_tracking import get_serial_numbers

	if not batch_no and not serial_nos:
		has_serial_no = frappe.get_cached_value("Item", item_code, "has_serial_no")
		if not has_serial_no:
			return row

	if cint(frappe.db.get_single_value("Stock Settings", "use_serial_batch_fields")):
		row["use_serial_batch_fields"] = 1
		if batch_no:
			row["batch_no"] = batch_no
		if serial_nos:
			row["serial_no"] = "\n".join(get_serial_numbers(item_code, serial_nos))
		return row

	from erpnext.stock.serial_batch_bundle import SerialBatchCreation

	args = {
		"item_code": item_code,
		"warehouse": warehouse,
		"actual_qty": -flt(qty),
		"qty": -flt(qty),
		"type_of_transaction": "Outward",
		"voucher_type": voucher_type,
		"company": company,
		"do_not_submit": True,
	}
	if serial_nos:
		args["serial_nos"] = serial_nos
	if batch_no:
		args["batches"] = frappe._dict({batch_no: qty})

	bundle = SerialBatchCreation(args).make_serial_and_batch_bundle()
	if bundle.get("name"):
		row["serial_and_batch_bundle"] = bundle.name
	return row


def sync_source_document_quality_status(source_doctype, source_name):
	"""Aggregate a document's lot statuses onto its Quality Status field."""
	if not source_doctype or not source_name:
		return
	if not frappe.get_meta(source_doctype).has_field("quality_status"):
		return

	statuses = set(
		frappe.get_all(
			"Quality Control Lot",
			filters={"source_document_type": source_doctype, "source_document": source_name},
			pluck="status",
		)
	)

	if "Under Inspection" in statuses:
		value = "Under Inspection"
	elif "Awaiting Release" in statuses:
		value = "Awaiting Release"
	elif "Partially Released" in statuses:
		value = "Partially Released"
	elif statuses == {"Released"}:
		value = "Released"
	elif statuses == {"Rejected"}:
		value = "Rejected"
	elif statuses:
		value = "Inspection Completed"
	else:
		value = None

	frappe.db.set_value(source_doctype, source_name, "quality_status", value, update_modified=False)


def _lots_minted_by(doc):
	return frappe.get_all(
		"Quality Control Lot",
		filters={"source_document_type": doc.doctype, "source_document": doc.name},
		fields=["name", "accepted_qty", "rejected_qty"],
	)


def block_cancel_when_lot_decided(doc, method=None):
	"""A lot that already released or rejected quantity blocks the cancellation —
	that stock has left quarantine, so reversing the deposit would go negative.
	Runs before_cancel: the guard must speak before the stock ledger reversal
	throws its raw negative-stock error.
	"""
	for lot in _lots_minted_by(doc):
		if flt(lot.accepted_qty) or flt(lot.rejected_qty):
			frappe.throw(
				_(
					"Cannot cancel: Quality Control Lot {0} created by this document has already been "
					"released or rejected. Unwind the Quality Control Release or purchase return first."
				).format(get_link_to_form("Quality Control Lot", lot.name)),
				title=_("Quality Control Lot In Use"),
			)


def handle_source_document_cancel(doc, method=None):
	"""Cascade a source-document cancellation onto its Quality Control Lots.

	An untouched lot (nothing released or rejected yet) is deleted along with the
	reversed stock; block_cancel_when_lot_decided already refused everything else.
	"""
	for lot in _lots_minted_by(doc):
		_unlink_cancelled_lot_references(lot.name)
		frappe.delete_doc("Quality Control Lot", lot.name, ignore_permissions=True)


def _unlink_cancelled_lot_references(lot_name):
	"""Shed links to the lot held by cancelled documents so it can be deleted.

	A fully unwound lot may still be referenced by its cancelled Quality Control
	Releases and inspections — their bookings are already reversed, but frappe
	refuses to delete a referenced document. Draft references are left alone and
	block the deletion, exactly like any other dangling draft.
	"""
	releases = frappe.get_all(
		"Stock Entry", filters={"quality_control_lot": lot_name, "docstatus": 2}, pluck="name"
	)
	for release in releases:
		frappe.db.set_value("Stock Entry", release, "quality_control_lot", None, update_modified=False)

	inspections = frappe.get_all(
		"Quality Inspection",
		filters={"reference_type": "Quality Control Lot", "reference_name": lot_name, "docstatus": 2},
		pluck="name",
	)
	for inspection in inspections:
		frappe.db.set_value(
			"Quality Inspection",
			inspection,
			{"reference_type": None, "reference_name": None},
			update_modified=False,
		)


def block_stock_reconciliation_on_quality_warehouse(doc, method=None):
	"""Stock Reconciliation may not touch a Quality Control warehouse.

	Reconciliation sets absolute quantities, which would silently desynchronise
	the warehouse balance from its Quality Control Lots. Quarantined stock only
	moves through controlled flows (release / return / cancellation).
	"""
	for row in doc.get("items") or []:
		if is_quality_warehouse(row.get("warehouse")):
			frappe.throw(
				_(
					"Row #{0}: {1} is a Quality Control warehouse. Stock Reconciliation is not "
					"allowed on quarantined stock."
				).format(row.idx, get_link_to_form("Warehouse", row.warehouse)),
				title=_("Quality Control Warehouse"),
			)


def create_quality_control_lots(doc, plan):
	"""Mint a Quality Control Lot for each item moving into a Quality warehouse on this document."""
	periodic_check = doc.get("periodic_quality_check") if doc.doctype == "Stock Entry" else None

	for row, role, warehouse in movements_of(doc):
		if role != INBOUND or not is_quality_warehouse(warehouse):
			continue

		# a customer return carries negative quantities; the lot records the
		# absolute quantity that physically entered the Quality Control warehouse
		received_qty = abs(flt(row.get("transfer_qty") or row.get("stock_qty") or row.get("qty")))
		if not received_qty:
			continue

		# one lot per batch: a row carrying several batches in its bundle splits,
		# so every lot keeps the batch guarantees (release, return, re-test)
		batch_no = row.get("batch_no")
		bundle = row.get("serial_and_batch_bundle")
		if not batch_no and not bundle:
			# tracking auto-created during submission (series-named serials,
			# batches and their bundle) is stamped on the database row only;
			# the in-memory child row stays bare
			db_tracking = (
				frappe.db.get_value(
					row.doctype, row.name, ["batch_no", "serial_and_batch_bundle"], as_dict=True
				)
				or frappe._dict()
			)
			batch_no = db_tracking.batch_no
			bundle = db_tracking.serial_and_batch_bundle

		batch_qty_map = {}
		if batch_no:
			batch_qty_map[batch_no] = received_qty
		elif bundle:
			for entry in frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": bundle, "batch_no": ("is", "set")},
				fields=["batch_no", "qty"],
			):
				batch_qty_map[entry.batch_no] = batch_qty_map.get(entry.batch_no, 0) + abs(flt(entry.qty))
		if not batch_qty_map:
			batch_qty_map = {None: received_qty}

		# a re-test transfer exists only for its check, so the check decides the
		# inspection even when a Quarantine trigger also matches the movement
		point = plan.inbound_point(row.get("name"))
		check = periodic_check
		if check:
			template = inspection_template_for(
				frappe.get_cached_doc("Periodic Quality Check", check), row.get("item_code")
			)
			basis = "Sample"
			quality_trigger = None
			# a re-test transfer takes the batch out of its store
			quarantined_from = row.get("s_warehouse")
		else:
			template = point.inspection_template if point else None
			basis = point.inspection_basis if point else None
			quality_trigger = point.quality_trigger if point else None
			quarantined_from = row.get("quarantined_from_warehouse")

		for batch_no, batch_qty in batch_qty_map.items():
			lot = frappe.get_doc(
				{
					"doctype": "Quality Control Lot",
					"item_code": row.get("item_code"),
					"company": doc.get("company"),
					"quality_warehouse": warehouse,
					"quarantined_from_warehouse": quarantined_from,
					"batch_no": batch_no,
					"received_qty": batch_qty,
					"source_document_type": doc.doctype,
					"source_document": doc.name,
					"source_document_row": row.get("name"),
					"source_posting_datetime": get_combine_datetime(doc.posting_date, doc.posting_time),
					"inspection_template": template,
					"quality_trigger": quality_trigger,
					"periodic_quality_check": check,
				}
			)
			if basis:
				lot.inspection_basis = basis
			lot.insert(ignore_permissions=True)


def remind_pending_quality_inspections():
	"""Daily: nudge Quality Managers about lots awaiting inspection too long.

	Quarantined stock that nobody decides is working capital standing still;
	the threshold lives in Stock Settings and zero disables the reminder.
	"""
	from frappe.utils import add_days, cint, today

	days = cint(frappe.db.get_single_value("Stock Settings", "pending_quality_inspection_reminder_days"))
	if days < 1:
		return

	lot = frappe.qb.DocType("Quality Control Lot")
	quarantined_on = IfNull(lot.source_posting_datetime, lot.creation)
	lots = (
		frappe.qb.from_(lot)
		.select(lot.name, lot.item_code, lot.received_qty, lot.decided_qty)
		.where(quarantined_on < add_days(today(), -days))
		.orderby(quarantined_on)
		.run(as_dict=True)
	)
	pending = [lot for lot in lots if flt(lot.received_qty) > flt(lot.decided_qty)]
	if not pending:
		return

	quality_managers = frappe.get_all(
		"Has Role",
		filters={"role": "Quality Manager", "parenttype": "User"},
		pluck="parent",
	)
	enabled = set(frappe.get_all("User", filters={"enabled": 1}, pluck="name"))

	subject = _("{0} Quality Control Lot(s) have been awaiting inspection for over {1} day(s)").format(
		len(pending), days
	)
	details = "<br>".join(
		_("{0}: {1} ({2} of {3} undecided)").format(
			get_link_to_form("Quality Control Lot", lot.name),
			lot.item_code,
			flt(lot.received_qty) - flt(lot.decided_qty),
			lot.received_qty,
		)
		for lot in pending[:20]
	)

	for user in quality_managers:
		if user not in enabled:
			continue
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"document_type": "Quality Control Lot",
				"document_name": pending[0].name,
				"subject": subject,
				"email_content": details,
			}
		).insert(ignore_permissions=True)
