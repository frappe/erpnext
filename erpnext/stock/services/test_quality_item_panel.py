# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

from unittest.mock import patch

import frappe

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.services.quality_item_panel import get_quality_checks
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
			"events": [
				{
					"document_type": document_type,
					"direction": "Inbound",
					"action": action,
				}
			],
		}
	).insert()


class TestQualityItemPanel(ERPNextTestSuite):
	def setUp(self):
		make_item_group(PARENT_GROUP, is_group=1)
		make_item_group(GROUP, PARENT_GROUP)
		self.item_code = make_item(
			"_Test QC Panel Item", properties={"item_group": GROUP, "has_batch_no": 1}
		).name

	def test_more_specific_triggers_come_first(self):
		ancestor = make_trigger("Item Group", PARENT_GROUP)
		group = make_trigger("Item Group", GROUP)
		item = make_trigger("Item", self.item_code)

		triggers = get_quality_checks("Item", self.item_code)["triggers"]
		rows = {row["name"]: row for row in triggers}

		self.assertLess(triggers.index(rows[item.name]), triggers.index(rows[group.name]))
		self.assertLess(triggers.index(rows[group.name]), triggers.index(rows[ancestor.name]))
		self.assertEqual(rows[item.name]["source"], "This item")
		self.assertEqual(rows[group.name]["source"], "This group")
		self.assertEqual(rows[ancestor.name]["source"], f"Group: {PARENT_GROUP}")

	def test_disabled_trigger_is_listed(self):
		trigger = make_trigger("Item Group", GROUP, enabled=0)

		rows = get_quality_checks("Item", self.item_code)["triggers"]
		row = next(row for row in rows if row["name"] == trigger.name)
		self.assertEqual(row["enabled"], 0)
		self.assertFalse(row["applies"])

	def test_events_and_template_label(self):
		trigger = make_trigger("Item Group", GROUP)

		row = next(
			row
			for row in get_quality_checks("Item", self.item_code)["triggers"]
			if row["name"] == trigger.name
		)
		self.assertEqual(row["template_label"], "from item")
		self.assertIsNone(row["inspection_template"])
		self.assertEqual(
			row["events"],
			[
				{
					"document_type": "Purchase Receipt",
					"stock_entry_type": None,
					"direction": "Inbound",
					"action": "Quarantine",
				}
			],
		)

	def test_periodic_checks_empty_without_doctype(self):
		exists = frappe.db.exists

		def fake_exists(doctype, name=None, *args, **kwargs):
			if name == "Periodic Quality Check":
				return None
			return exists(doctype, name, *args, **kwargs)

		with patch("erpnext.stock.services.quality_item_panel.frappe.db.exists", side_effect=fake_exists):
			checks = get_quality_checks("Item", self.item_code)

		self.assertEqual(checks["periodic_checks"], [])
