# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe import _
from frappe.utils.nestedset import get_ancestors_of

ITEM = "Item"
ITEM_GROUP = "Item Group"


@frappe.whitelist()
def get_quality_checks(doctype: str, name: str) -> dict:
	if doctype not in (ITEM, ITEM_GROUP):
		frappe.throw(_("Quality checks are only for Item and Item Group."))
	if not frappe.has_permission(doctype, "read", name):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	levels = _levels(doctype, name)
	return {
		"triggers": _triggers(levels),
		"periodic_checks": _periodic_checks(levels),
		"is_batch_item": _is_batch_item(doctype, name),
	}


def _levels(doctype, name):
	"""Return (apply_on, record name, source label) from most to least specific."""
	if doctype == ITEM:
		levels = [(ITEM, name, _("This item"))]
		group = frappe.db.get_value(ITEM, name, "item_group")
		if group:
			levels.append((ITEM_GROUP, group, _("This group")))
			levels.extend(
				(ITEM_GROUP, group, _("Group: {0}").format(group))
				for group in get_ancestors_of(ITEM_GROUP, group)
			)
		return levels

	levels = [(ITEM_GROUP, name, _("This group"))]
	levels.extend(
		(ITEM_GROUP, group, _("Group: {0}").format(group)) for group in get_ancestors_of(ITEM_GROUP, name)
	)
	return levels


def _is_batch_item(doctype, name):
	if doctype != ITEM:
		return None
	return bool(frappe.db.get_value(ITEM, name, "has_batch_no"))


def _level_filters(levels):
	"""One OR-ed filter that matches the item and each group level."""
	conditions = [
		[["apply_on", "=", apply_on], "and", _name_filter(apply_on, record)]
		for apply_on, record, _source in levels
	]
	filters = conditions[0]
	for condition in conditions[1:]:
		filters = [filters, "or", condition]
	return filters


def _name_filter(apply_on, record):
	return ["item_code" if apply_on == ITEM else "item_group", "=", record]


def _trigger_level(levels, row):
	for rank, (apply_on, record, source) in enumerate(levels):
		if row.apply_on == apply_on and (row.item_code if apply_on == ITEM else row.item_group) == record:
			return rank, source
	return None


def _triggers(levels):
	if not frappe.db.exists("DocType", "Quality Trigger"):
		return []

	fields = [
		"name",
		"title",
		"enabled",
		"apply_on",
		"item_code",
		"item_group",
		"inspection_template",
		"condition",
	]
	triggers = frappe.get_all("Quality Trigger", filters=_level_filters(levels), fields=fields)
	if not triggers:
		return []

	events = frappe.get_all(
		"Quality Trigger Event",
		filters={"parenttype": "Quality Trigger", "parent": ["in", [row.name for row in triggers]]},
		fields=["parent", "document_type", "stock_entry_type", "direction", "action"],
		order_by="idx asc",
	)
	events_by_trigger = {}
	for event in events:
		events_by_trigger.setdefault(event.parent, []).append(
			{
				"document_type": event.document_type,
				"stock_entry_type": event.stock_entry_type,
				"direction": event.direction,
				"action": event.action,
			}
		)

	rows = []
	for trigger in triggers:
		level = _trigger_level(levels, trigger)
		if not level:
			continue
		rank, source = level
		rows.append(
			(
				rank,
				0 if trigger.condition else 1,
				trigger.name,
				{
					"name": trigger.name,
					"title": trigger.title,
					"source": source,
					"enabled": trigger.enabled,
					"inspection_template": trigger.inspection_template,
					"template_label": trigger.inspection_template or _("from item"),
					"events": events_by_trigger.get(trigger.name, []),
					"applies": bool(trigger.enabled),
				},
			)
		)

	return [row for _rank, _condition, _name, row in sorted(rows)]


def _periodic_checks(levels):
	if not frappe.db.exists("DocType", "Periodic Quality Check"):
		return []

	fields = [
		"name",
		"title",
		"enabled",
		"apply_on",
		"item_code",
		"item_group",
		"inspection_template",
		"retest_interval_days",
	]
	checks = frappe.get_all("Periodic Quality Check", filters=_level_filters(levels), fields=fields)

	rows = []
	for check in checks:
		level = _trigger_level(levels, check)
		if not level:
			continue
		rank, source = level
		rows.append(
			(
				rank,
				check.name,
				{
					"name": check.name,
					"title": check.title,
					"source": source,
					"enabled": check.enabled,
					"inspection_template": check.inspection_template,
					"template_label": check.inspection_template or _("from item"),
					"retest_interval_days": check.retest_interval_days,
					"events": [],
					"applies": False,
				},
			)
		)

	rows.sort()
	applied = False
	result = []
	for _rank, _name, row in rows:
		if row["enabled"] and not applied:
			row["applies"] = True
			applied = True
		result.append(row)
	return result
