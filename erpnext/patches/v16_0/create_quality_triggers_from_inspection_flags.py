"""Turn develop's per-document inspection flags into Quality Triggers.

The flags were removed from Item, BOM and Stock Settings without a migration.
Frappe leaves the columns in place, so an upgraded site still has the values.
The old flags only stopped or warned on submit and never moved stock, so they
map to Block or Warn — never Quarantine.
"""

import frappe
from frappe.utils import strip_html

PURCHASE_DOCUMENTS = ("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt")
DELIVERY_DOCUMENTS = ("Delivery Note", "Sales Invoice")
MANUFACTURE_STOCK_ENTRY_TYPE = "Manufacture"
ITEM_FLAGS = ("inspection_required_before_purchase", "inspection_required_before_delivery")


def execute():
	items = _read_items()
	boms = _read_boms()
	if not items and not boms:
		return

	created = create_triggers(build_triggers(items, boms, action_for(_old_action())))
	print(f"Quality Triggers created from the old inspection flags: {len(created)}")


def action_for(action_if_not_submitted):
	"""Stop maps to Block; the old flags never quarantined stock."""
	return "Warn" if action_if_not_submitted == "Warn" else "Block"


def build_triggers(items, boms, action):
	"""The triggers the old flags call for. Pure: reads no database and writes nothing."""
	planned = {}

	def add(item_code, template, events):
		trigger = planned.setdefault(
			(item_code, template),
			{
				"title": f"{item_code} – from inspection settings",
				"enabled": 1,
				"apply_on": "Item",
				"item_code": item_code,
				"inspection_template": template,
				"inspection_basis": "Sample",
				"events": [],
			},
		)
		trigger["events"].extend(events)

	for row in items:
		events = _item_events(row, action)
		if events:
			add(row["name"], None, events)

	for row in boms:
		bom_template = row.get("quality_inspection_template")
		# the BOM template only needs its own trigger when it differs from the item's
		template = bom_template if bom_template and bom_template != row.get("item_template") else None
		add(row["item"], template, [_manufacture_event(action)])

	return list(planned.values())


def create_triggers(triggers):
	"""Insert the triggers, skipping events an enabled trigger already has; a refusal is logged."""
	existing = _existing_events({trigger["item_code"] for trigger in triggers})
	created = []
	for trigger in triggers:
		new_events = [
			event for event in trigger["events"] if _event_key(event) not in existing[trigger["item_code"]]
		]
		if not new_events:
			continue
		try:
			doc = frappe.get_doc({**trigger, "doctype": "Quality Trigger", "events": new_events})
			doc.insert(ignore_permissions=True)
		except frappe.ValidationError as exception:
			frappe.log_error(
				title=f"Quality Trigger from inspection settings failed for {trigger['item_code']}",
				message=strip_html(str(exception)),
			)
			continue

		existing[doc.item_code].update(_event_key(event) for event in new_events)
		created.append(doc.name)
	return created


def _item_events(row, action):
	events = []
	if row.get("inspection_required_before_purchase"):
		events.extend(_event(document, None, "Inbound", action) for document in PURCHASE_DOCUMENTS)
	if row.get("inspection_required_before_delivery"):
		events.extend(_event(document, None, "Outbound", action) for document in DELIVERY_DOCUMENTS)
	return events


def _manufacture_event(action):
	return _event("Stock Entry", MANUFACTURE_STOCK_ENTRY_TYPE, "Inbound", action)


def _event(document_type, stock_entry_type, direction, action):
	return {
		"document_type": document_type,
		"stock_entry_type": stock_entry_type,
		"direction": direction,
		"action": action,
	}


def _event_key(event):
	return (event["document_type"], event.get("stock_entry_type") or "", event.get("direction") or "")


def _existing_events(item_codes):
	"""Events that enabled triggers on these items already have, by item."""
	if not item_codes:
		return {}

	item_of = dict(
		frappe.get_all(
			"Quality Trigger",
			filters={"apply_on": "Item", "item_code": ("in", list(item_codes)), "enabled": 1},
			fields=["name", "item_code"],
			as_list=True,
		)
	)
	existing = {item_code: set() for item_code in item_codes}
	if not item_of:
		return existing

	for event in frappe.get_all(
		"Quality Trigger Event",
		filters={"parent": ("in", list(item_of))},
		fields=["parent", "document_type", "stock_entry_type", "direction"],
	):
		existing[item_of[event.parent]].add(_event_key(event))
	return existing


def _old_action():
	# a Single stores its values as rows in tabSingles, not as table columns
	value = frappe.db.sql(
		"""select value from tabSingles
		where doctype = 'Stock Settings'
		and field = 'action_if_quality_inspection_is_not_submitted'"""
	)
	return value[0][0] if value else None


def _read_items():
	"""Items that still carry one of the removed inspection flags."""
	flags = [column for column in ITEM_FLAGS if frappe.db.has_column("Item", column)]
	if not flags:
		return []

	condition = " or ".join(f"`{column}` = 1" for column in flags)
	return frappe.db.sql(
		f"""select name, {", ".join(flags)}
		from `tabItem`
		where disabled = 0 and ({condition})""",
		as_dict=True,
	)


def _read_boms():
	"""Default active BOMs that required inspection, with their item's template."""
	if not frappe.db.has_column("BOM", "inspection_required"):
		return []

	bom_template = (
		"bom.quality_inspection_template"
		if frappe.db.has_column("BOM", "quality_inspection_template")
		else "NULL"
	)
	item_template = (
		"item.quality_inspection_template"
		if frappe.db.has_column("Item", "quality_inspection_template")
		else "NULL"
	)
	return frappe.db.sql(
		f"""select bom.name, bom.item, {bom_template} as quality_inspection_template,
		{item_template} as item_template
		from `tabBOM` bom
		left join `tabItem` item on item.name = bom.item
		where bom.inspection_required = 1 and bom.is_active = 1 and bom.is_default = 1""",
		as_dict=True,
	)
