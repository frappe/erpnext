# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe.utils import flt


def get_qty_already_mapped(
	target_doc, ref_field: str, qty_field: str = "qty", in_stock_uom: bool = False
) -> frappe._dict:
	"""Return a map: {source row name: qty} of rows already mapped into the target document.

	"Get Items From" passes the in-progress (unsaved) document back as `target_doc`. Its rows
	are invisible to the pending-qty queries in the mappers, which only count submitted
	documents -- so without this, selecting the same source document twice maps every row
	again. Rows are keyed by `ref_field` (dn_detail, so_detail, ...), and a row is present in
	the map even when its qty is 0, so mappers without qty tracking can dedupe on presence.
	`in_stock_uom` converts the qty, as the row's own `stock_qty` is rounded.
	"""

	def get_qty(row):
		return flt(row.get(qty_field)) * (flt(row.get("conversion_factor")) if in_stock_uom else 1)

	return frappe._dict(
		{
			ref: sum(get_qty(row) for row in rows)
			for ref, rows in get_rows_already_mapped(target_doc, ref_field).items()
		}
	)


def get_rows_already_mapped(target_doc, ref_field: str) -> dict:
	"""Return a map: {source row name: rows already mapped into the target document}."""
	if isinstance(target_doc, str):
		target_doc = frappe.parse_json(target_doc)

	rows = {}
	for row in (target_doc and target_doc.get("items")) or []:
		if ref := row.get(ref_field):
			rows.setdefault(ref, []).append(row)

	return rows


def get_uom_factor(row, reference) -> float:
	"""Units of the reference row's UOM in one unit of the row's UOM; 1 when both name the same UOM."""
	if row.get("uom") == reference.get("uom") or not flt(reference.get("conversion_factor")):
		return 1.0

	return flt(row.get("conversion_factor")) / flt(reference.get("conversion_factor"))


def add_mapped_qty(qty: float, source_row, mapped_rows: list | None, qty_fields: tuple = ("qty",)) -> float:
	"""Add the qty of the already mapped rows, in the source row's UOM, to its fulfilled qty."""
	if not mapped_rows:
		return flt(qty)

	mapped_qty = sum(
		flt(row.get(field)) * get_uom_factor(row, source_row) for row in mapped_rows for field in qty_fields
	)
	# the stored qty is rounded, so a sum of qtys from different UOMs can miss the full qty by a hair
	return flt(flt(qty) + mapped_qty, 8)
