# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Which quality records reach an item, and in which order they are checked."""

import frappe
from frappe import _
from frappe.utils import flt
from frappe.utils.nestedset import get_ancestors_of


def records_for_item(doctype: str, item_code: str) -> list:
	"""Enabled records that apply to an item, most specific first.

	The item's own records come first, then each Item Group from nearest to
	root. Inside one level, a record with a condition comes before one without.
	"""
	records = _enabled_records(doctype, {"apply_on": "Item", "item_code": item_code})
	item_group = frappe.get_cached_value("Item", item_code, "item_group")
	if item_group:
		for group in [item_group, *get_ancestors_of("Item Group", item_group)]:
			records.extend(_enabled_records(doctype, {"apply_on": "Item Group", "item_group": group}))
	return records


def _enabled_records(doctype: str, filters: dict) -> list:
	names = frappe.get_all(
		doctype,
		filters={**filters, "enabled": 1},
		pluck="name",
		order_by="name asc",
	)
	records = [frappe.get_doc(doctype, name) for name in names]
	# a doctype without a condition field simply sorts by name
	records.sort(key=lambda record: 0 if record.get("condition") else 1)
	return records


def inspection_template_for(record, item_code: str):
	return record.inspection_template or frappe.get_cached_value(
		"Item", item_code, "quality_inspection_template"
	)


def get_sample_size(record, qty):
	"""The sample to inspect for a quantity, per the record's configuration.

	A percentage is taken of the quantity and rounded up — a sample is at least
	one unit — and a fixed size is capped at the quantity on hand.
	"""
	import math

	if not record or not flt(record.sample_size):
		return None

	qty = flt(qty)
	if record.sample_size_is_percentage:
		return min(qty, math.ceil(qty * flt(record.sample_size) / 100)) if qty else None

	return min(qty, flt(record.sample_size)) if qty else flt(record.sample_size)


def validate_apply_on(doc):
	if doc.apply_on == "Item Group":
		doc.item_code = None
		if not doc.item_group:
			frappe.throw(_("Select an Item Group."))
	else:
		doc.item_group = None
		if not doc.item_code:
			frappe.throw(_("Select an Item."))
