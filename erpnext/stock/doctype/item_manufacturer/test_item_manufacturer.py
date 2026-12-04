# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt
import frappe
from frappe.tests.utils import FrappeTestCase

from erpnext.stock.doctype.item.test_item import make_item


class TestItemManufacturer(FrappeTestCase):
	def setUp(self):
		self.item_code = make_item(properties={"is_stock_item": 1}).name
		for manufacturer in ("_Test IM Maker 1", "_Test IM Maker 2"):
			if not frappe.db.exists("Manufacturer", manufacturer):
				frappe.get_doc({"doctype": "Manufacturer", "short_name": manufacturer}).insert()

	def tearDown(self):
		frappe.db.rollback()

	def make_row(self, manufacturer, part_no, is_default=0, item_code=None):
		return frappe.get_doc(
			{
				"doctype": "Item Manufacturer",
				"item_code": item_code or self.item_code,
				"manufacturer": manufacturer,
				"manufacturer_part_no": part_no,
				"is_default": is_default,
			}
		).insert()

	def test_purchase_order_part_no_follows_manufacturer(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		self.make_row("_Test IM Maker 1", "P-1", is_default=1)
		self.make_row("_Test IM Maker 2", "Q-1")
		order = create_purchase_order(item_code=self.item_code, do_not_submit=True)
		self.assertEqual(order.items[0].manufacturer_part_no, "P-1")

		order.items[0].manufacturer = "_Test IM Maker 2"
		order.save()
		self.assertEqual(order.items[0].manufacturer_part_no, "Q-1")

		self.make_row("_Test IM Maker 1", "Q-1")
		order.items[0].manufacturer = "_Test IM Maker 1"
		order.save()
		self.assertEqual(order.items[0].manufacturer_part_no, "Q-1")

	def get_item_default(self, item_code=None):
		return tuple(
			frappe.db.get_value(
				"Item",
				item_code or self.item_code,
				["default_item_manufacturer", "default_manufacturer_part_no"],
			)
		)

	def test_editing_row_into_duplicate_is_refused(self):
		self.make_row("_Test IM Maker 1", "P-1", is_default=1)
		other = self.make_row("_Test IM Maker 1", "P-2")

		other.manufacturer_part_no = "P-1"
		self.assertRaises(frappe.ValidationError, other.save)
		self.assertEqual(self.get_item_default(), ("_Test IM Maker 1", "P-1"))

	def test_editing_default_row_clears_old_item_default(self):
		row = self.make_row("_Test IM Maker 1", "P-1", is_default=1)

		row.update({"manufacturer": "_Test IM Maker 2", "manufacturer_part_no": "Q-9", "is_default": 0})
		row.save()

		self.assertEqual(self.get_item_default(), (None, None))

	def test_moving_default_row_clears_only_old_item_default(self):
		other_item = make_item(properties={"is_stock_item": 1}).name
		row = self.make_row("_Test IM Maker 1", "P-1", is_default=1)
		self.make_row("_Test IM Maker 1", "P-1", is_default=1, item_code=other_item)

		row.update({"item_code": other_item, "manufacturer_part_no": "P-2", "is_default": 0})
		row.save()

		self.assertEqual(self.get_item_default(), (None, None))
		self.assertEqual(self.get_item_default(other_item), ("_Test IM Maker 1", "P-1"))

	def test_moving_row_as_default_updates_both_items(self):
		other_item = make_item(properties={"is_stock_item": 1}).name
		row = self.make_row("_Test IM Maker 1", "P-1", is_default=1)

		row.update({"item_code": other_item, "manufacturer_part_no": "P-2"})
		row.save()

		self.assertEqual(self.get_item_default(), (None, None))
		self.assertEqual(self.get_item_default(other_item), ("_Test IM Maker 1", "P-2"))

	def test_deleting_default_row_clears_item_default(self):
		row = self.make_row("_Test IM Maker 1", "P-1", is_default=1)
		row.delete()

		self.assertEqual(self.get_item_default(), (None, None))

	def test_default_needs_item_write_permission(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		user = create_user("test_item_manufacturer@example.com", "Stock User")
		frappe.set_user(user.name)
		try:
			self.assertRaises(frappe.PermissionError, self.make_row, "_Test IM Maker 2", "SU-1", 1)
		finally:
			frappe.set_user("Administrator")

		self.assertEqual(self.get_item_default(), (None, None))

	def test_part_no_needs_item_read_permission(self):
		from erpnext.stock.doctype.item_manufacturer.item_manufacturer import get_item_manufacturer_part_no
		from erpnext.tests.permission_test_utils import as_user, assert_refused, make_fenced_user

		self.make_row("_Test IM Maker 1", "P-1")
		self.assertEqual(get_item_manufacturer_part_no(self.item_code, "_Test IM Maker 1"), "P-1")

		for user, roles in (
			("_test_im_no_role@example.com", []),
			("_test_im_desk@example.com", ["Desk User"]),
		):
			with as_user(make_fenced_user(user, roles)):
				assert_refused(self, get_item_manufacturer_part_no, self.item_code, "_Test IM Maker 1")

		with as_user(make_fenced_user("_test_im_purchase@example.com", ["Purchase User"])):
			self.assertEqual(get_item_manufacturer_part_no(self.item_code, "_Test IM Maker 1"), "P-1")

	def test_part_no_applies_item_user_permission(self):
		from erpnext.stock.doctype.item_manufacturer.item_manufacturer import get_item_manufacturer_part_no
		from erpnext.tests.permission_test_utils import as_user, assert_refused, make_fenced_user

		permitted_item = make_item(properties={"is_stock_item": 1}).name
		self.make_row("_Test IM Maker 1", "P-1")
		self.make_row("_Test IM Maker 1", "P-2", item_code=permitted_item)
		user = make_fenced_user(
			"_test_im_item_fenced@example.com", ["Purchase User"], [("Item", permitted_item)]
		)

		with as_user(user):
			assert_refused(self, get_item_manufacturer_part_no, self.item_code, "_Test IM Maker 1")
			self.assertEqual(get_item_manufacturer_part_no(permitted_item, "_Test IM Maker 1"), "P-2")
