# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Which quality rules reach an item, and in which order they are checked.

A rule is a row of the Quality Triggers or Periodic Re-tests table on an Item
or an Item Group."""

import frappe
from frappe import _
from frappe.utils import flt
from frappe.utils.nestedset import get_ancestors_of

# what an inspection or a lot keeps of the rule that asked for it
RULE_FIELDS = ("quality_rule_source_type", "quality_rule_source", "quality_rule")


def records_for_item(doctype: str, item_code: str) -> list:
	"""Rows of a rule table that apply to an item, most specific first.

	The item's own rows come first, then each Item Group's from nearest to
	root. Inside one level, a row with a condition comes before one without.
	"""
	records = _level_records(doctype, "Item", item_code)
	item_group = frappe.get_cached_value("Item", item_code, "item_group")
	if item_group:
		for group in [item_group, *get_ancestors_of("Item Group", item_group)]:
			records.extend(_level_records(doctype, "Item Group", group))
	return records


def rule_fields(rule) -> dict:
	"""The values an inspection or a lot keeps of the rule that asked for it."""
	if not rule:
		return dict.fromkeys(RULE_FIELDS)
	return {
		"quality_rule_source_type": rule.parenttype,
		"quality_rule_source": rule.parent,
		"quality_rule": rule.describe(),
	}


def _level_records(doctype: str, parenttype: str, parent: str) -> list:
	rows = frappe.get_all(
		doctype,
		filters={"parenttype": parenttype, "parent": parent},
		fields=["*"],
		order_by="idx asc",
	)
	records = [frappe.get_doc({**row, "doctype": doctype}) for row in rows]
	# a table without a condition field keeps its row order
	records.sort(key=lambda record: 0 if record.get("condition") else 1)
	return records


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
