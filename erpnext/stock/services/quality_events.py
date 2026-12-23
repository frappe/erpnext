# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""The one registry of inspectable documents, their directions and header filters."""

import frappe

from erpnext.stock.services.quality_warehouse import is_transit_warehouse

INBOUND = "Inbound"
OUTBOUND = "Outbound"

DOCUMENT_DIRECTIONS = {
	"Purchase Receipt": {INBOUND},
	"Purchase Invoice": {INBOUND},
	"Subcontracting Receipt": {INBOUND},
	"Goods Inward Note": {INBOUND},
	# Outbound inspects the delivery, Inbound inspects the customer return.
	"Delivery Note": {INBOUND, OUTBOUND},
	"Sales Invoice": {INBOUND, OUTBOUND},
}

STOCK_ENTRY_PURPOSE_DIRECTIONS = {
	"Material Receipt": {INBOUND},
	"Material Issue": {OUTBOUND},
	"Material Consumption for Manufacture": {OUTBOUND},
	"Send to Subcontractor": {OUTBOUND},
	# subcontracting inward flow: the customer's material arrives with a
	# receipt or a return of what we delivered; deliveries and raw material
	# going back to the customer only ever leave
	"Receive from Customer": {INBOUND},
	"Subcontracting Return": {INBOUND},
	"Subcontracting Delivery": {OUTBOUND},
	"Return Raw Material to Customer": {OUTBOUND},
	"Material Transfer": {INBOUND, OUTBOUND},
	"Material Transfer for Manufacture": {INBOUND, OUTBOUND},
	"Manufacture": {INBOUND, OUTBOUND},
	"Repack": {INBOUND, OUTBOUND},
	"Disassemble": {INBOUND, OUTBOUND},
}

# these Stock Entries carry both legs on one row and so share one Quality Inspection
SINGLE_ROW_TRANSFER_PURPOSES = {"Material Transfer", "Material Transfer for Manufacture"}

BUYING = {"Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt", "Goods Inward Note"}
SELLING = {"Delivery Note", "Sales Invoice"}
TRANSFER_TYPE_DOCUMENTS = {"Purchase Receipt", "Purchase Invoice", "Delivery Note", "Sales Invoice"}

DIRECTION_ORDER = (INBOUND, OUTBOUND)

QUALITY_CONTROL_RELEASE = "Quality Control Release"


def allowed_directions(document_type: str, stock_entry_type: str | None = None) -> set[str]:
	if document_type in DOCUMENT_DIRECTIONS:
		return set(DOCUMENT_DIRECTIONS[document_type])
	if document_type != "Stock Entry":
		return {INBOUND, OUTBOUND}
	if not stock_entry_type:
		return {INBOUND, OUTBOUND}
	purpose = frappe.db.get_value("Stock Entry Type", stock_entry_type, "purpose")
	return _purpose_directions(purpose)


def _purpose_directions(purpose: str | None) -> set[str]:
	if purpose == QUALITY_CONTROL_RELEASE:
		return set()
	return set(STOCK_ENTRY_PURPOSE_DIRECTIONS.get(purpose, {INBOUND, OUTBOUND}))


def default_action(direction: str | None) -> str:
	return "Quarantine" if direction == INBOUND else "Block"


def filters_for(document_type: str) -> dict:
	"""Which header filters apply to a document."""
	return {
		"supplier": document_type in BUYING,
		"customer": document_type in SELLING,
		"transfer_type": document_type in TRANSFER_TYPE_DOCUMENTS,
	}


def _ordered_directions(directions: set[str]) -> list[str]:
	return [direction for direction in DIRECTION_ORDER if direction in directions]


@frappe.whitelist()
def get_event_directions() -> dict:
	"""The registry the form fills Event rows from."""
	documents = [*DOCUMENT_DIRECTIONS, "Stock Entry"]
	stock_entry_directions = {}
	for name, purpose in frappe.get_all("Stock Entry Type", fields=["name", "purpose"], as_list=True):
		if purpose == QUALITY_CONTROL_RELEASE:
			continue
		stock_entry_directions[name] = _ordered_directions(_purpose_directions(purpose))

	return {
		"documents": documents,
		"directions": {document: _ordered_directions(allowed_directions(document)) for document in documents},
		"stock_entry_directions": stock_entry_directions,
		"filters": {document: filters_for(document) for document in documents},
	}


def _reverse(role):
	return INBOUND if role == OUTBOUND else OUTBOUND


def movements_of(doc):
	"""Yield (row, direction, warehouse) for each directional stock movement on a doc.

	Sales/Purchase Invoices only move stock when update_stock is set. A return
	reverses the stock direction: a sales (Delivery Note / Sales Invoice) return
	brings stock back in, a purchase return sends it back out.
	"""
	doctype = doc.doctype
	inbound_natural = doctype in ("Purchase Receipt", "Subcontracting Receipt", "Purchase Invoice")
	role = INBOUND if inbound_natural else OUTBOUND
	if doc.get("is_return"):
		role = _reverse(role)

	if doctype == "Goods Inward Note":
		# custody, not stock: the goods are inbound but sit in no warehouse yet
		for row in doc.get("items") or []:
			yield row, INBOUND, None
		return

	if doctype in ("Purchase Receipt", "Subcontracting Receipt"):
		for row in doc.get("items") or []:
			if row.get("warehouse"):
				yield row, role, row.warehouse

	elif doctype == "Purchase Invoice":
		if doc.get("update_stock"):
			for row in doc.get("items") or []:
				if row.get("warehouse"):
					yield row, role, row.warehouse

	elif doctype == "Delivery Note":
		yield from _selling_movements(doc, role)

	elif doctype == "Sales Invoice":
		if doc.get("update_stock"):
			yield from _selling_movements(doc, role)

	elif doctype == "Stock Entry":
		# In-transit transfers move stock through a dummy Transit warehouse, which
		# is not a real inspection point: skip the first entry's move into transit
		# and the end entry's move out of transit. The real source-out and
		# target-in legs still apply.
		for row in doc.get("items") or []:
			t_warehouse = row.get("t_warehouse")
			if t_warehouse and not is_transit_warehouse(t_warehouse):
				yield row, INBOUND, t_warehouse
			s_warehouse = row.get("s_warehouse")
			if s_warehouse and not is_transit_warehouse(s_warehouse):
				yield row, OUTBOUND, s_warehouse


def _selling_movements(doc, role):
	"""Rows of a Delivery Note / Sales Invoice that actually move stock.

	A Product Bundle line is not itself stock — the ledger posts its components
	from packed_items, so that is where a component's quality trigger has to be
	resolved. The bundle's own row is skipped, identified by the components that
	name it, so a bundle is never inspected as though it were a physical item.
	"""
	bundled = {row.get("parent_item") for row in doc.get("packed_items") or []}

	for row in doc.get("items") or []:
		if row.get("warehouse") and row.get("item_code") not in bundled:
			yield row, role, row.warehouse

	for row in doc.get("packed_items") or []:
		if row.get("warehouse"):
			yield row, role, row.warehouse
