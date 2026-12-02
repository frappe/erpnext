# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.share import add as share_add

from erpnext.manufacturing.doctype.bom.bom import get_children
from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom, make_user_with_roles
from erpnext.manufacturing.page.bom_browser.bom_browser import get_bom_tree, get_boms
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.tests.utils import ERPNextTestSuite


class TestBOMBrowser(ERPNextTestSuite):
	def test_tree_has_every_level(self):
		prefix = "_Test BOM Browser "
		tree = {"Scooter": {"Frame": {"Tube": {}, "Fold": {"Hinge": {}}}, "Carton": {}}}
		create_nested_bom(tree, prefix=prefix)
		bom = frappe.db.get_value("BOM", {"item": prefix + "Scooter", "docstatus": 1})

		data = get_bom_tree(bom)

		self.assertEqual(data["bom"].item, prefix + "Scooter")
		self.assertEqual([row["item_code"] for row in data["items"]], [prefix + "Frame", prefix + "Carton"])
		frame = data["items"][0]
		self.assertTrue(frame["bom_no"])
		self.assertEqual([row["item_code"] for row in frame["children"]], [prefix + "Tube", prefix + "Fold"])
		self.assertEqual(frame["children"][1]["children"][0]["item_code"], prefix + "Hinge")
		self.assertEqual(data["items"][1]["children"], [])
		self.assertIn(frame["bom_no"], data["boms"])

	def test_row_keeps_its_uom_and_stock_uom(self):
		raw_material = make_item(
			properties={"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 12}]}
		)
		finished_good = make_item(properties={"is_stock_item": 1}).name
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"company": "_Test Company",
				"item": finished_good,
				"quantity": 1,
				"items": [{"item_code": raw_material.name, "qty": 2, "uom": "Box"}],
			}
		).insert()

		row = get_bom_tree(bom.name)["items"][0]
		self.assertEqual((row["qty"], row["uom"]), (2, "Box"))
		self.assertEqual((row["stock_qty"], row["stock_uom"]), (24, raw_material.stock_uom))

		# The BOM tree view shows the row qty, so it needs the row UOM with it
		node = get_children(parent=bom.name)[0]
		self.assertEqual((node.qty, node.uom), (2, "Box"))

	def test_needs_read_permission_on_the_bom(self):
		create_nested_bom({"Bike": {"Wheel": {}}}, prefix="_Test BOM Browser ")
		bom = frappe.db.get_value("BOM", {"item": "_Test BOM Browser Bike", "docstatus": 1})
		user = make_user_with_roles("bom-browser-no-access@example.com", "Accounts User")

		frappe.set_user(user)
		try:
			self.assertRaises(frappe.PermissionError, get_bom_tree, bom)
			self.assertRaises(frappe.PermissionError, get_boms)
		finally:
			frappe.set_user("Administrator")

	def test_sub_bom_the_user_cannot_read_stays_closed(self):
		create_nested_bom({"Cart": {"Axle": {"Pin": {}}}}, prefix="_Test BOM Browser ")
		bom = frappe.db.get_value("BOM", {"item": "_Test BOM Browser Cart", "docstatus": 1})
		# No role can read BOM, so only the shared root is readable
		user = make_user_with_roles("bom-browser-shared@example.com", "Accounts User")
		share_add("BOM", bom, user, read=1, flags={"ignore_share_permission": True})

		frappe.set_user(user)
		try:
			axle = get_bom_tree(bom)["items"][0]
		finally:
			frappe.set_user("Administrator")

		self.assertTrue(axle["bom_no"])
		self.assertEqual(axle["children"], [])

	def test_missing_bom_is_not_found_and_its_name_is_escaped(self):
		name = '<a href="https://evil.example">Sign in again</a>'

		with self.assertRaises(frappe.DoesNotExistError) as raised:
			get_bom_tree(name)

		self.assertNotIn("<a href", str(raised.exception))
		self.assertIn("&lt;a href", str(raised.exception))
