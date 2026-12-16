# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Releases out of quarantine: the verdict's consequences on the Quality Control Lot.

A submitted Quality Inspection books its accepted/rejected increment on the lot
and auto-releases accepted stock into the warehouse it was quarantined from; manual releases and
rejected-stock dispositions are built from the lot. Serial guards union across
every verdict of the lot — never a rejected or undecided serial leaves.
"""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, flt, get_link_to_form

from erpnext.stock.doctype.quality_control_lot.quality_control_lot import get_rejected_outstanding_qty
from erpnext.stock.doctype.quality_inspection.unit_readings import get_verdict_split
from erpnext.stock.services.quality_quarantine import stamp_tracking_on_outward_row
from erpnext.stock.services.quality_tracking import get_serial_names


def process_inspection_result(doc, method=None):
	"""React to a submitted Quality Inspection that decides a Quality Control Lot.

	The verdict books its increment on the lot — per-unit counts for an Each
	Quantity inspection, the decided quantity otherwise — and the accepted part
	auto-releases into the warehouse the lot was quarantined from.
	"""
	if doc.reference_type != "Quality Control Lot" or not doc.reference_name:
		return

	lot = frappe.get_doc("Quality Control Lot", doc.reference_name, for_update=True)
	undecided_qty = lot.undecided_qty()
	if undecided_qty <= 0:
		return

	if lot.batch_no:
		from erpnext.stock.services.quality_retest import schedule_next_retest

		schedule_next_retest(lot.item_code, lot.batch_no)

	# the inspection's basis governs (the lot's is the fetched proposal, which
	# the inspector may override); inspections may decide the lot in parts, so
	# every increment is bounded by what no earlier verdict has decided
	split = get_verdict_split(doc, min(flt(doc.decided_quantity) or undecided_qty, undecided_qty))
	accepted_qty = min(split.accepted_qty, undecided_qty)
	rejected_qty = min(split.rejected_qty, undecided_qty - accepted_qty)

	precision = lot.precision("decided_qty")
	lot.decided_qty = flt(flt(lot.decided_qty) + accepted_qty + rejected_qty, precision)
	if rejected_qty:
		lot.rejected_qty = flt(flt(lot.rejected_qty) + rejected_qty, precision)
	# save unconditionally: the deciding inspection is on record now, so the
	# status recomputes even when nothing books yet (Awaiting Release when the
	# release cannot run automatically)
	lot.flags.ignore_permissions = True
	lot.save()

	if not accepted_qty:
		return

	if cint(frappe.db.get_single_value("Stock Settings", "disable_automatic_quality_control_release")):
		# the site releases by hand: the lot waits (Awaiting Release) for a
		# manually created Quality Control Release
		return

	release_warehouse = lot.quarantined_from_warehouse
	if not release_warehouse:
		frappe.msgprint(
			_(
				"Quality Control Lot {0} is accepted, but it has no warehouse it was quarantined from. "
				"Create the Quality Control Release manually."
			).format(get_link_to_form("Quality Control Lot", lot.name)),
			alert=True,
		)
		return

	accepted_serials = None
	if doc.get("unit_readings"):
		accepted_serials = list(get_serial_names(lot.item_code, split.accepted_serials).values()) or None
	elif _union_unit_serials(lot, "Rejected") | _union_unit_serials(lot, "Accepted"):
		# a verdict-less remainder after per-unit tranches: release exactly the
		# serials no verdict rejected and no other verdict claimed
		accepted_serials = _accepted_serials_awaiting_release(lot)

	release = frappe.new_doc("Stock Entry")
	release.purpose = "Quality Control Release"
	release.stock_entry_type = "Quality Control Release"
	release.company = lot.company
	release.quality_control_lot = lot.name
	release_row = {
		"item_code": lot.item_code,
		"qty": accepted_qty,
		"s_warehouse": lot.quality_warehouse,
		"t_warehouse": release_warehouse,
	}
	stamp_tracking_on_outward_row(
		release_row,
		item_code=lot.item_code,
		warehouse=lot.quality_warehouse,
		qty=accepted_qty,
		company=lot.company,
		batch_no=lot.batch_no,
		serial_nos=accepted_serials,
	)
	release.append("items", release_row)
	release.flags.ignore_permissions = True
	release.insert()
	release.submit()

	frappe.msgprint(
		_("Quality Control Release {0} created: {1} released to {2}.").format(
			frappe.utils.get_link_to_form("Stock Entry", release.name),
			accepted_qty,
			get_link_to_form("Warehouse", release_warehouse),
		),
		alert=True,
	)


def reverse_inspection_result(doc, method=None):
	"""Cancelling a deciding inspection unwinds its increment on the lot.

	The lot's only verdict: its Quality Control Releases are cancelled (stock
	returns to quarantine) and the booked quantities cleared, so the lot is
	back under inspection in full. One verdict of several: only its decided and
	rejected increments are removed — and the cancellation is refused while
	physical bookings (releases, returns, dispositions) exceed what the
	remaining verdicts support, mirroring every other dependency chain here.
	"""
	if doc.reference_type != "Quality Control Lot" or not doc.reference_name:
		return
	if not frappe.db.exists("Quality Control Lot", doc.reference_name):
		return

	lot = frappe.get_doc("Quality Control Lot", doc.reference_name, for_update=True)
	other_verdicts = frappe.get_all(
		"Quality Inspection",
		filters={
			"reference_type": "Quality Control Lot",
			"reference_name": lot.name,
			"docstatus": 1,
			"name": ("!=", doc.name),
		},
		pluck="name",
	)

	if not other_verdicts:
		if flt(lot.returned_qty) or flt(lot.disposed_qty):
			frappe.throw(
				_(
					"Cannot cancel: a purchase return or disposition is already booked against "
					"Quality Control Lot {0}. Unwind it first."
				).format(get_link_to_form("Quality Control Lot", lot.name)),
				title=_("Rejected Stock Already Moved"),
			)

		releases = frappe.get_all(
			"Stock Entry",
			filters={"quality_control_lot": lot.name, "docstatus": 1},
			pluck="name",
		)
		for name in releases:
			release = frappe.get_doc("Stock Entry", name)
			release.flags.ignore_permissions = True
			release.cancel()

		lot.reload()
		lot.decided_qty = 0
		lot.rejected_qty = 0
		lot.flags.ignore_permissions = True
		lot.save()
		return

	# one verdict of several: remove its increment, keep the rest standing
	split = get_verdict_split(doc)
	precision = lot.precision("decided_qty")
	remaining_decided = flt(flt(lot.decided_qty) - split.accepted_qty - split.rejected_qty, precision)
	remaining_rejected = flt(flt(lot.rejected_qty) - split.rejected_qty, precision)

	if remaining_rejected < flt(flt(lot.returned_qty) + flt(lot.disposed_qty), precision):
		frappe.throw(
			_(
				"Cannot cancel: returns or dispositions already moved more rejected stock of "
				"Quality Control Lot {0} than the remaining verdicts cover. Unwind them first."
			).format(get_link_to_form("Quality Control Lot", lot.name)),
			title=_("Rejected Stock Already Moved"),
		)
	if flt(remaining_decided - remaining_rejected, precision) < flt(lot.accepted_qty, precision):
		frappe.throw(
			_(
				"Cannot cancel: releases already moved more accepted stock of Quality Control "
				"Lot {0} than the remaining verdicts cover. Unwind the releases first."
			).format(get_link_to_form("Quality Control Lot", lot.name)),
			title=_("Accepted Stock Already Released"),
		)

	lot.decided_qty = remaining_decided
	lot.rejected_qty = remaining_rejected
	lot.flags.ignore_permissions = True
	lot.save()


def has_submitted_inspection(lot_name: str) -> bool:
	return bool(
		frappe.db.exists(
			"Quality Inspection",
			{"reference_type": "Quality Control Lot", "reference_name": lot_name, "docstatus": 1},
		)
	)


@frappe.whitelist()
def get_release_prefill_for_lot(lot_name: str, release_warehouse: str | None = None):
	"""The release row for a lot's accepted stock still in quarantine.

	Shared by make_release_for_lot and the Stock Entry form (picking the lot on
	a Quality Control Release prefills the row): the quantity the inspection
	accepted that has not left quarantine, the lot's batch and exactly the
	accepted serials; the target defaults to the warehouse the lot was quarantined from.
	"""
	frappe.has_permission("Stock Entry", "create", throw=True)
	lot = frappe.get_doc("Quality Control Lot", lot_name)
	lot.check_permission("read")

	if not has_submitted_inspection(lot.name):
		frappe.throw(
			_(
				"Quality Control Lot {0} has no submitted Quality Inspection. Stock cannot leave "
				"quarantine without a recorded inspection decision."
			).format(get_link_to_form("Quality Control Lot", lot.name)),
			title=_("Inspection Pending"),
		)

	accepted_qty = lot.awaiting_release_qty()
	if accepted_qty <= 0:
		frappe.throw(
			_("Quality Control Lot {0} has no accepted quantity awaiting release.").format(
				get_link_to_form("Quality Control Lot", lot.name)
			)
		)

	accepted_serials = _accepted_serials_awaiting_release(lot)
	if accepted_serials:
		accepted_serials = accepted_serials[: int(accepted_qty)]

	stock_uom = frappe.get_cached_value("Item", lot.item_code, "stock_uom")
	row = {
		"item_code": lot.item_code,
		"qty": accepted_qty,
		"uom": stock_uom,
		"stock_uom": stock_uom,
		"conversion_factor": 1,
		"s_warehouse": lot.quality_warehouse,
		"t_warehouse": release_warehouse or lot.quarantined_from_warehouse,
	}
	stamp_tracking_on_outward_row(
		row,
		item_code=lot.item_code,
		warehouse=lot.quality_warehouse,
		qty=accepted_qty,
		company=lot.company,
		batch_no=lot.batch_no,
		serial_nos=accepted_serials,
	)
	return {"company": lot.company, "row": row}


@frappe.whitelist()
def make_release_for_lot(lot_name: str, release_warehouse: str | None = None):
	"""A Quality Control Release pre-filled with the lot's accepted stock.

	The path for when the automatic release is off or could not run. The caller
	(or the form) picks the target warehouse.
	"""
	prefill = get_release_prefill_for_lot(lot_name, release_warehouse)
	entry = frappe.new_doc("Stock Entry")
	entry.purpose = "Quality Control Release"
	entry.stock_entry_type = "Quality Control Release"
	entry.company = prefill["company"]
	entry.quality_control_lot = lot_name
	entry.append("items", prefill["row"])
	return entry


@frappe.whitelist()
def make_releases_for_lots(lots: str, release_warehouse: str) -> list[str]:
	"""Release every lot of a document awaiting one, into a single store.

	A receipt spanning batches quarantines a lot per batch, and releasing them
	meant building and submitting a Stock Entry from each. Submits rather than
	drafts, mirroring the automatic release that already runs per lot — the
	verdict is on record, the stock has somewhere to go, and a draft per lot
	would leave the same pile of documents behind.
	"""
	frappe.has_permission("Stock Entry", "create", throw=True)

	released = []
	for lot_name in frappe.parse_json(lots):
		lot = frappe.get_doc("Quality Control Lot", lot_name, for_update=True)
		lot.check_permission("read")
		if lot.awaiting_release_qty() <= 0:
			continue

		entry = make_release_for_lot(lot_name, release_warehouse)
		entry.insert()
		entry.submit()
		released.append(entry.name)

	if not released:
		frappe.throw(
			_("No Quality Control Lot on this document has accepted stock awaiting release."),
			title=_("Nothing To Release"),
		)

	return released


@frappe.whitelist()
def make_rejected_stock_transfer_for_lot(lot_name: str):
	"""A Quality Control Release moving the lot's rejected stock to a Rejected warehouse.

	The other disposition for rejected stock besides a purchase return: out of
	quarantine into a Rejected warehouse, where normal stock rules take over
	(scrap with a Material Issue, rework, sale as scrap). Pre-filled with the
	rejected quantity still in quarantine, the lot's batch and exactly the
	rejected serials; the target is resolved when the company has a single
	Rejected warehouse, otherwise the user picks it.
	"""
	frappe.has_permission("Stock Entry", "create", throw=True)
	lot = frappe.get_doc("Quality Control Lot", lot_name)
	lot.check_permission("read")

	outstanding = get_rejected_outstanding_qty(lot)
	if outstanding <= 0:
		frappe.throw(
			_("Quality Control Lot {0} has no rejected quantity in quarantine.").format(
				get_link_to_form("Quality Control Lot", lot.name)
			)
		)

	rejected_warehouses = frappe.get_all(
		"Warehouse",
		filters={
			"warehouse_type": "Rejected",
			"company": lot.company,
			"is_group": 0,
			"disabled": 0,
		},
		pluck="name",
	)
	if not rejected_warehouses:
		frappe.throw(
			_(
				"No Rejected warehouse exists for {0}. Create a warehouse with type Rejected to "
				"move rejected stock out of quarantine."
			).format(get_link_to_form("Company", lot.company)),
			title=_("Rejected Warehouse Missing"),
		)

	entry = frappe.new_doc("Stock Entry")
	entry.purpose = "Quality Control Release"
	entry.stock_entry_type = "Quality Control Release"
	entry.company = lot.company
	entry.quality_control_lot = lot.name
	stock_uom = frappe.get_cached_value("Item", lot.item_code, "stock_uom")
	row = {
		"item_code": lot.item_code,
		"qty": outstanding,
		"uom": stock_uom,
		"stock_uom": stock_uom,
		"conversion_factor": 1,
		"s_warehouse": lot.quality_warehouse,
		"t_warehouse": rejected_warehouses[0] if len(rejected_warehouses) == 1 else None,
	}
	stamp_tracking_on_outward_row(
		row,
		item_code=lot.item_code,
		warehouse=lot.quality_warehouse,
		qty=outstanding,
		company=lot.company,
		batch_no=lot.batch_no,
		serial_nos=_rejected_serials_awaiting_return(lot, outstanding),
	)
	entry.append("items", row)
	return entry


def get_verdict_serials_by_lot(lot_names, status):
	"""The Serial No names each lot's submitted verdicts gave this status."""
	inspections = frappe.get_all(
		"Quality Inspection",
		filters={
			"reference_type": "Quality Control Lot",
			"reference_name": ("in", list(lot_names)),
			"docstatus": 1,
		},
		fields=["name", "reference_name", "item_code", "inspection_basis", "manual_inspection", "status"],
	)
	readings = defaultdict(list)
	if inspections:
		for entry in frappe.get_all(
			"Quality Inspection Reading Entry",
			filters={
				"parenttype": "Quality Inspection",
				"parentfield": "unit_readings",
				"parent": ("in", [inspection.name for inspection in inspections]),
			},
			fields=["parent", "unit_no", "serial_no", "status"],
			order_by="parent, idx",
		):
			readings[entry.parent].append(entry)

	numbers = defaultdict(set)
	for inspection in inspections:
		split = get_verdict_split(inspection, unit_readings=readings[inspection.name])
		numbers[(inspection.reference_name, inspection.item_code)].update(
			split.accepted_serials if status == "Accepted" else split.rejected_serials
		)
	return _get_serial_names_by_lot(numbers)


def get_verdict_serials(lots, status):
	"""By lot, the Serial No names its verdicts gave this status.

	Per-unit verdicts name their serials. Once a lot is decided, the units no
	verdict named are its verdict-less remainder's, and they count for the
	status when it covers more units than its verdicts named.
	"""
	lot_names = [lot.name for lot in lots]
	named = get_verdict_serials_by_lot(lot_names, status)
	opposite = get_verdict_serials_by_lot(lot_names, "Accepted" if status == "Rejected" else "Rejected")
	unnamed = _get_unnamed_serials(
		[lot for lot in lots if _has_unnamed_units(lot, status, len(named[lot.name]))], opposite
	)
	return {lot.name: named[lot.name] | unnamed.get(lot.name, set()) for lot in lots}


def _has_unnamed_units(lot, status, named_count):
	"""Whether a decided lot has more units of this status than its verdicts named."""
	precision = frappe.get_precision("Quality Control Lot", "decided_qty")
	if flt(flt(lot.received_qty) - flt(lot.decided_qty), precision) > 0:
		return False

	status_qty = flt(lot.rejected_qty)
	if status == "Accepted":
		status_qty = flt(lot.decided_qty) - status_qty
	return flt(status_qty, precision) > named_count


def _get_unnamed_serials(lots, opposite):
	"""By lot, its own serials of its batch that no verdict of the opposite status named."""
	from erpnext.stock.services.quality_quarantine import get_lot_serial_members

	members = {}
	candidates = {}
	for lot in lots:
		# lots of one source row (one per batch) share its serials
		source_row = (lot.source_document_type, lot.source_document, lot.source_document_row)
		if source_row not in members:
			members[source_row] = get_lot_serial_members(lot)
		candidates[lot.name] = members[source_row] - opposite[lot.name]

	all_candidates = set().union(*candidates.values())
	if not all_candidates:
		return {}

	batches = dict(
		frappe.get_all(
			"Serial No",
			filters={"name": ("in", list(all_candidates))},
			fields=["name", "batch_no"],
			as_list=True,
		)
	)
	return {
		lot.name: {
			serial
			for serial in candidates[lot.name]
			if not (lot.batch_no and batches.get(serial) and batches[serial] != lot.batch_no)
		}
		for lot in lots
	}


def _get_serial_names_by_lot(numbers):
	"""Turn the physical numbers verdicts name, by (lot, item), into Serial No names by lot."""
	numbers_by_item = defaultdict(set)
	for (_lot_name, item_code), lot_numbers in numbers.items():
		numbers_by_item[item_code].update(lot_numbers)
	names_by_item = {
		item_code: get_serial_names(item_code, list(item_numbers))
		for item_code, item_numbers in numbers_by_item.items()
	}

	serials = defaultdict(set)
	for (lot_name, item_code), lot_numbers in numbers.items():
		names = names_by_item[item_code]
		serials[lot_name].update(names[number] for number in lot_numbers if number in names)
	return serials


def _union_unit_serials(lot, status):
	"""The serials every submitted verdict of the lot gave this status."""
	return get_verdict_serials_by_lot([lot.name], status)[lot.name]


def get_serials_held_by_lot(lot, serials):
	"""Those of the serials still in the lot's Quality warehouse and of its batch."""
	if not serials:
		return set()

	held = frappe.get_all(
		"Serial No",
		filters={"name": ("in", list(serials)), "warehouse": lot.quality_warehouse},
		fields=["name", "batch_no"],
	)
	return {
		serial.name
		for serial in held
		if not (lot.batch_no and serial.batch_no and serial.batch_no != lot.batch_no)
	}


def _accepted_serials_awaiting_release(lot):
	"""The serials a release may move: accepted by a verdict, or — once the lot
	is fully decided — claimed by no per-unit verdict at all (a verdict-less
	remainder), and still in the Quality Control warehouse. Never a rejected or
	undecided serial."""
	from erpnext.stock.services.quality_quarantine import get_lot_serial_members

	allowed = _union_unit_serials(lot, "Accepted")
	if lot.undecided_qty() <= 0:
		# fully decided: serials no per-unit verdict claimed belong to a
		# verdict-less remainder verdict (partial verdicts of serialized items
		# must name their units, so nothing here is undecided)
		allowed |= get_lot_serial_members(lot) - _union_unit_serials(lot, "Rejected")

	return sorted(get_serials_held_by_lot(lot, allowed)) or None


def _rejected_serials_awaiting_return(lot, outstanding):
	"""The rejected serials still in the Quality Control warehouse."""
	rejected = get_verdict_serials([lot], "Rejected")[lot.name]
	return sorted(get_serials_held_by_lot(lot, rejected))[: int(outstanding)] or None
