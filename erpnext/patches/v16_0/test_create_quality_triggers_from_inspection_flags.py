# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe

from erpnext.patches.v16_0.create_quality_triggers_from_inspection_flags import (
	action_for,
	build_triggers,
	create_triggers,
	execute,
)
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.tests.utils import ERPNextTestSuite

ITEM = "_Test QC Patch Item"
BOM_TEMPLATE = "_Test QC Patch BOM Template"
ITEM_TEMPLATE = "_Test QC Patch Item Template"


def make_test_item():
	return make_item(item_code=f"{ITEM} {frappe.generate_hash(length=8)}", properties={"is_stock_item": 1})


class TestCreateQualityTriggersFromInspectionFlags(ERPNextTestSuite):
	def test_item_with_both_flags_gets_one_trigger(self):
		triggers = build_triggers(
			[
				{
					"name": ITEM,
					"inspection_required_before_purchase": 1,
					"inspection_required_before_delivery": 1,
				}
			],
			[],
			"Block",
		)

		self.assertEqual(len(triggers), 1)
		self.assertEqual(
			[event["document_type"] for event in triggers[0]["events"]],
			[
				"Purchase Receipt",
				"Purchase Invoice",
				"Subcontracting Receipt",
				"Delivery Note",
				"Sales Invoice",
			],
		)
		self.assertEqual(
			[event["direction"] for event in triggers[0]["events"]],
			["Inbound", "Inbound", "Inbound", "Outbound", "Outbound"],
		)
		self.assertEqual({event["action"] for event in triggers[0]["events"]}, {"Block"})
		self.assertEqual(triggers[0]["inspection_basis"], "Sample")
		self.assertIsNone(triggers[0]["inspection_template"])
		self.assertEqual(triggers[0]["title"], f"{ITEM} – from inspection settings")

	def test_delivery_flag_gets_two_outbound_events(self):
		triggers = build_triggers([{"name": ITEM, "inspection_required_before_delivery": 1}], [], "Block")

		self.assertEqual(len(triggers), 1)
		self.assertEqual(
			[event["document_type"] for event in triggers[0]["events"]],
			["Delivery Note", "Sales Invoice"],
		)
		self.assertEqual({event["direction"] for event in triggers[0]["events"]}, {"Outbound"})

	def test_item_without_flags_gets_no_trigger(self):
		self.assertEqual(build_triggers([{"name": ITEM}], [], "Block"), [])

	def test_warn_setting_maps_to_warn(self):
		self.assertEqual(action_for("Warn"), "Warn")
		self.assertEqual(action_for("Stop"), "Block")
		self.assertEqual(action_for(None), "Block")

		triggers = build_triggers(
			[{"name": ITEM, "inspection_required_before_purchase": 1}], [], action_for("Warn")
		)
		self.assertEqual({event["action"] for event in triggers[0]["events"]}, {"Warn"})

	def test_bom_with_its_own_template_gets_a_separate_trigger(self):
		triggers = build_triggers(
			[{"name": ITEM, "inspection_required_before_purchase": 1}],
			[
				{
					"name": "BOM-1",
					"item": ITEM,
					"quality_inspection_template": BOM_TEMPLATE,
					"item_template": ITEM_TEMPLATE,
				}
			],
			"Block",
		)

		self.assertEqual(len(triggers), 2)
		item_trigger = next(trigger for trigger in triggers if trigger["inspection_template"] is None)
		bom_trigger = next(trigger for trigger in triggers if trigger["inspection_template"] == BOM_TEMPLATE)
		self.assertEqual(len(item_trigger["events"]), 3)
		self.assertEqual(
			[
				(
					bom_trigger["events"][0]["document_type"],
					bom_trigger["events"][0]["stock_entry_type"],
					bom_trigger["events"][0]["direction"],
				)
			],
			[("Stock Entry", "Manufacture", "Inbound")],
		)

	def test_bom_with_the_item_template_joins_the_item_trigger(self):
		triggers = build_triggers(
			[{"name": ITEM, "inspection_required_before_purchase": 1}],
			[
				{
					"name": "BOM-1",
					"item": ITEM,
					"quality_inspection_template": ITEM_TEMPLATE,
					"item_template": ITEM_TEMPLATE,
				}
			],
			"Block",
		)

		self.assertEqual(len(triggers), 1)
		self.assertIsNone(triggers[0]["inspection_template"])
		self.assertEqual(len(triggers[0]["events"]), 4)

	def test_bom_item_without_flags_still_gets_the_manufacture_event(self):
		triggers = build_triggers(
			[], [{"name": "BOM-1", "item": ITEM, "quality_inspection_template": None}], "Block"
		)

		self.assertEqual(len(triggers), 1)
		self.assertEqual(triggers[0]["events"][0]["stock_entry_type"], "Manufacture")

	def test_running_twice_creates_nothing_new(self):
		item = make_test_item()
		triggers = build_triggers(
			[
				{
					"name": item.name,
					"inspection_required_before_purchase": 1,
					"inspection_required_before_delivery": 1,
				}
			],
			[],
			"Block",
		)

		created = create_triggers(triggers)
		self.assertEqual(len(created), 1)
		self.assertEqual(create_triggers(triggers), [])
		self.assertEqual(frappe.db.count("Quality Trigger", {"item_code": item.name}), 1)

		trigger = frappe.get_doc("Quality Trigger", created[0])
		self.assertEqual(len(trigger.events), 5)
		self.assertEqual({event.action for event in trigger.events}, {"Block"})

	def test_execute_does_nothing_when_the_old_columns_are_gone(self):
		if frappe.db.has_column("Item", "inspection_required_before_purchase"):
			self.skipTest("this site still has the old Item columns")

		before = frappe.db.count("Quality Trigger")
		execute()
		self.assertEqual(frappe.db.count("Quality Trigger"), before)

	def test_execute_turns_flags_into_triggers(self):
		if not frappe.db.has_column("Item", "inspection_required_before_purchase"):
			self.skipTest("this site never had the old Item columns")

		item = make_test_item()
		frappe.db.set_value(
			"Item",
			item.name,
			{"inspection_required_before_purchase": 1, "inspection_required_before_delivery": 1},
		)

		execute()

		name = frappe.db.get_value("Quality Trigger", {"item_code": item.name, "enabled": 1})
		self.assertTrue(name)
		trigger = frappe.get_doc("Quality Trigger", name)
		self.assertEqual(len(trigger.events), 5)
		self.assertTrue({event.action for event in trigger.events} <= {"Block", "Warn"})
