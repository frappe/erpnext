# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Rows of the read-only Quality Triggers and Periodic Quality Checks tables on Item and Item Group."""

import frappe
from frappe import _
from frappe.utils.nestedset import get_ancestors_of

ITEM = "Item"
ITEM_GROUP = "Item Group"

DOCUMENT_ABBREVIATIONS = {
	"Purchase Receipt": "PR",
	"Purchase Invoice": "PI",
	"Subcontracting Receipt": "SCR",
	"Goods Inward Note": "GIN",
	"Delivery Note": "DN",
	"Sales Invoice": "SI",
}
DIRECTION_ARROWS = {"Inbound": "⇣", "Outbound": "⇡"}


def applicable_quality_triggers(doctype: str, name: str | None) -> list[dict]:
	"""Quality Triggers that reach the record, most specific first, disabled ones included."""
	levels = _levels(doctype, name)
	if not levels:
		return []

	triggers = frappe.get_all(
		"Quality Trigger",
		filters=_level_filters(levels),
		fields=["name", "enabled", "apply_on", "item_code", "item_group", "inspection_template", "condition"],
	)
	if not triggers:
		return []

	events_by_trigger = {}
	for event in frappe.get_all(
		"Quality Trigger Event",
		filters={"parenttype": "Quality Trigger", "parent": ("in", [row.name for row in triggers])},
		fields=["parent", "document_type", "stock_entry_type", "direction", "action"],
		order_by="idx asc",
	):
		events_by_trigger.setdefault(event.parent, []).append(_event_label(event))

	rows = []
	for trigger in triggers:
		rank, source = _level_of(levels, trigger)
		rows.append(
			(
				rank,
				0 if trigger.condition else 1,
				trigger.name,
				{
					"name": trigger.name,
					"quality_trigger": trigger.name,
					"source": source,
					"inspect_on": ", ".join(events_by_trigger.get(trigger.name, [])),
					"inspection_template": trigger.inspection_template,
					"enabled": trigger.enabled,
				},
			)
		)
	return [row for *_order, row in sorted(rows)]


def applicable_periodic_checks(doctype: str, name: str | None) -> list[dict]:
	"""Periodic Quality Checks that reach the record, most specific first, disabled ones included."""
	levels = _levels(doctype, name)
	if not levels:
		return []

	checks = frappe.get_all(
		"Periodic Quality Check",
		filters=_level_filters(levels),
		fields=[
			"name",
			"enabled",
			"apply_on",
			"item_code",
			"item_group",
			"inspection_template",
			"retest_interval_days",
		],
	)

	rows = []
	for check in checks:
		rank, source = _level_of(levels, check)
		rows.append(
			(
				rank,
				check.name,
				{
					"name": check.name,
					"periodic_quality_check": check.name,
					"source": source,
					"retest_interval_days": check.retest_interval_days,
					"inspection_template": check.inspection_template,
					"enabled": check.enabled,
				},
			)
		)
	return [row for *_order, row in sorted(rows)]


def _levels(doctype, name):
	"""(apply_on, record, source label) from the most to the least specific."""
	if not name:
		return []

	if doctype == ITEM:
		levels = [(ITEM, name, _("This item"))]
		group = frappe.db.get_value(ITEM, name, "item_group")
		if not group:
			return levels
		levels.append((ITEM_GROUP, group, _("Group: {0}").format(group)))
	else:
		group = name
		levels = [(ITEM_GROUP, group, _("This group"))]

	# a group being deleted or merged has already left the tree
	if frappe.db.exists(ITEM_GROUP, group):
		levels.extend(
			(ITEM_GROUP, ancestor, _("Group: {0}").format(ancestor))
			for ancestor in get_ancestors_of(ITEM_GROUP, group)
		)
	return levels


def _level_filters(levels):
	items = [record for apply_on, record, _source in levels if apply_on == ITEM]
	groups = [record for apply_on, record, _source in levels if apply_on == ITEM_GROUP]
	conditions = []
	if items:
		conditions.append([["apply_on", "=", ITEM], "and", ["item_code", "in", items]])
	if groups:
		conditions.append([["apply_on", "=", ITEM_GROUP], "and", ["item_group", "in", groups]])
	return conditions[0] if len(conditions) == 1 else [conditions[0], "or", conditions[1]]


def _level_of(levels, record):
	for rank, (apply_on, linked, source) in enumerate(levels):
		if (
			record.apply_on == apply_on
			and (record.item_code if apply_on == ITEM else record.item_group) == linked
		):
			return rank, source
	return len(levels), ""


def _event_label(event):
	if event.document_type == "Stock Entry":
		document = _("SE {0}").format(_(event.stock_entry_type) if event.stock_entry_type else _("Any"))
	else:
		document = DOCUMENT_ABBREVIATIONS.get(event.document_type, _(event.document_type))
	return f"{document} {DIRECTION_ARROWS.get(event.direction, '')} {_(event.action)}"
