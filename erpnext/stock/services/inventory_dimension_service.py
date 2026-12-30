# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""Inventory dimension values in Inventory Bundle Entry.

An entry of a serial and batch bundle holds the dimensions of its Stock Ledger Entry. A ledger entry
without such a bundle gets a bundle of its own with one entry, and that bundle has the name of the
ledger entry. So the first entry of that bundle always has the dimensions of a ledger entry.
"""

import frappe
from frappe.query_builder.functions import Coalesce
from pypika.functions import NullIf

from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.services.inventory_location_bundles import ENTRY, get_plain_bundle, insert_bundles


def get_dimension_fieldnames() -> list[str]:
	return [dimension.fieldname for dimension in get_inventory_dimensions()]


def is_ledger_field(fieldname) -> bool:
	"""A dimension like Project is a field of the ledger itself, it is read there without a join."""
	return frappe.get_meta("Stock Ledger Entry").has_field(fieldname)


def join_dimensions(query, sle, fieldnames):
	"""Return the query and the column of each dimension of a Stock Ledger Entry."""
	entry = frappe.qb.DocType(ENTRY).as_("dimension_entry")
	columns = {field: (sle if is_ledger_field(field) else entry)[field] for field in fieldnames}
	if any(column.table is entry for column in columns.values()):
		bundle = Coalesce(NullIf(sle.inventory_bundle, ""), sle.name)
		query = query.left_join(entry).on((entry.parent == bundle) & (entry.idx == 1))

	return query, columns


def get_dimension_condition(fieldnames) -> str:
	"""Condition for a raw query on `tabStock Ledger Entry`, with the values as named parameters."""
	ledger_fields = [field for field in fieldnames if is_ledger_field(field)]
	condition = "".join(f" and `{field}` = %({field})s" for field in ledger_fields)
	entry_fields = [field for field in fieldnames if field not in ledger_fields]
	if not entry_fields:
		return condition

	entry_condition = " and ".join(f"dimension_entry.`{field}` = %({field})s" for field in entry_fields)
	return f"""{condition} and exists (
		select 1 from `tab{ENTRY}` dimension_entry
		where dimension_entry.parent = coalesce(
				nullif(`tabStock Ledger Entry`.inventory_bundle, ''), `tabStock Ledger Entry`.name
			)
			and dimension_entry.idx = 1
			and {entry_condition}
	)"""


def has_dimension_values(sle) -> bool:
	"""`sle` can be a saved ledger entry, which does not hold the values itself."""
	fieldnames = get_dimension_fieldnames()
	if not fieldnames or any(sle.get(field) for field in fieldnames):
		return bool(fieldnames)

	if not (sle.get("inventory_bundle") or sle.get("name")):
		return False

	values = frappe.db.get_value(
		ENTRY, {"parent": sle.get("inventory_bundle") or sle.get("name"), "idx": 1}, fieldnames
	)
	return any(values if isinstance(values, list | tuple) else [values])


def post_dimensions(sle):
	"""Write the dimensions of one posted ledger entry, the next row of the voucher checks them."""
	if sle.is_cancelled:
		return

	values = {field: sle.get(field) or None for field in get_dimension_fieldnames()}
	if not any(values.values()):
		return

	if sle.inventory_bundle:
		frappe.db.set_value(ENTRY, {"parent": sle.inventory_bundle}, values, update_modified=False)
		frappe.clear_document_cache("Inventory Bundle", sle.inventory_bundle)
		return

	bundle = get_plain_bundle(sle)
	# old serial and batch entries keep their numbers in the ledger, this bundle has none
	bundle.update(has_serial_no=0, has_batch_no=0)
	bundle.entries[0].update(values)
	insert_bundles([bundle], extra_fields=tuple(values))
