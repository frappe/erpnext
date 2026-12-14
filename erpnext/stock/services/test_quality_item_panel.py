# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.services.test_quality_retest import make_periodic_quality_check
from erpnext.tests.utils import ERPNextTestSuite

PARENT_GROUP = "_Test QC Panel Parent Group"
GROUP = "_Test QC Panel Group"


def make_item_group(name, parent="All Item Groups", is_group=0):
	if frappe.db.exists("Item Group", name):
		group = frappe.get_doc("Item Group", name)
		group.parent_item_group = parent
		group.is_group = is_group
		group.save()
		return name

	frappe.get_doc(
		{
			"doctype": "Item Group",
			"item_group_name": name,
			"parent_item_group": parent,
			"is_group": is_group,
		}
	).insert()
	return name


def make_trigger(apply_on, record, enabled=1, document_type="Purchase Receipt", action="Quarantine"):
	return frappe.get_doc(
		{
			"doctype": "Quality Trigger",
			"enabled": enabled,
			"apply_on": apply_on,
			"item_code": record if apply_on == "Item" else None,
			"item_group": record if apply_on == "Item Group" else None,
			"events": [{"document_type": document_type, "direction": "Inbound", "action": action}],
		}
	).insert()


class TestQualityItemPanel(ERPNextTestSuite):
	def setUp(self):
		make_item_group(PARENT_GROUP, is_group=1)
		make_item_group(GROUP, PARENT_GROUP)
		self.item_code = make_item(
			"_Test QC Panel Item", properties={"item_group": GROUP, "has_batch_no": 1}
		).name

	def trigger_rows(self, doctype="Item", name=None):
		return frappe.get_doc(doctype, name or self.item_code).applicable_quality_triggers

	def test_more_specific_triggers_come_first(self):
		ancestor = make_trigger("Item Group", PARENT_GROUP)
		group = make_trigger("Item Group", GROUP)
		item = make_trigger("Item", self.item_code)

		rows = self.trigger_rows()
		order = [row.quality_trigger for row in rows]
		sources = {row.quality_trigger: row.source for row in rows}

		self.assertLess(order.index(item.name), order.index(group.name))
		self.assertLess(order.index(group.name), order.index(ancestor.name))
		self.assertEqual(sources[item.name], "This item")
		self.assertEqual(sources[group.name], f"Group: {GROUP}")
		self.assertEqual(sources[ancestor.name], f"Group: {PARENT_GROUP}")

		group_rows = self.trigger_rows("Item Group", GROUP)
		self.assertNotIn(item.name, [row.quality_trigger for row in group_rows])
		self.assertEqual(group_rows[0].source, "This group")

	def test_row_shows_events_template_and_state(self):
		disabled = make_trigger("Item Group", GROUP, enabled=0)

		row = next(row for row in self.trigger_rows() if row.quality_trigger == disabled.name)
		self.assertEqual(row.enabled, 0)
		self.assertEqual(row.inspect_on, "PR ⇣ Quarantine")
		self.assertFalse(row.inspection_template)

	def test_periodic_checks_item_before_group(self):
		group_check = make_periodic_quality_check(item_group=GROUP)
		item_check = make_periodic_quality_check(item_code=self.item_code)

		rows = frappe.get_doc("Item", self.item_code).applicable_periodic_checks
		self.assertEqual(
			[row.periodic_quality_check for row in rows][:2], [item_check.name, group_check.name]
		)

	def test_form_load_carries_rows_and_save_skips_them(self):
		trigger = make_trigger("Item", self.item_code)

		item = frappe.get_doc("Item", self.item_code)
		loaded = item.as_dict()["applicable_quality_triggers"]
		self.assertEqual(loaded[0]["quality_trigger"], trigger.name)

		# the rows are computed, never stored: saving the item must not try to write them
		item.description = "re-saved with its quality tables loaded"
		item.save()
		self.assertFalse(frappe.db.table_exists("Quality Trigger Summary"))

	def test_dialog_save_keeps_edits_adds_and_drops_rows(self):
		from frappe.client import save

		trigger = make_trigger("Item", self.item_code)
		trigger.append(
			"events", {"document_type": "Purchase Invoice", "direction": "Inbound", "action": "Block"}
		)
		trigger.save()
		kept, dropped = trigger.events

		# the shape the Item dialog sends: existing rows keep their name, a new row has none
		record = trigger.as_dict()
		record["sample_size"] = 3
		record["events"] = [
			{
				"doctype": "Quality Trigger Event",
				"name": kept.name,
				"document_type": "Purchase Receipt",
				"direction": "Inbound",
				"action": "Warn",
			},
			{"doctype": "Quality Trigger Event", "document_type": "Delivery Note", "direction": "Outbound"},
		]
		save(record)

		trigger.reload()
		self.assertEqual(trigger.sample_size, 3)
		self.assertEqual(
			[(row.document_type, row.action) for row in trigger.events],
			[("Purchase Receipt", "Warn"), ("Delivery Note", "Block")],
		)
		self.assertEqual(trigger.events[0].name, kept.name)
		self.assertFalse(frappe.db.exists("Quality Trigger Event", dropped.name))
