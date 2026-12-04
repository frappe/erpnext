import unittest

import frappe

from erpnext.tests.utils import ERPNextTestSuite


class TestUtils(ERPNextTestSuite):
	def test_reset_default_field_value(self):
		doc = frappe.get_doc(
			{
				"doctype": "Purchase Receipt",
				"set_warehouse": "Warehouse 1",
			}
		)

		# Same values
		doc.items = [
			{"warehouse": "Warehouse 1"},
			{"warehouse": "Warehouse 1"},
			{"warehouse": "Warehouse 1"},
		]
		doc.reset_default_field_value("set_warehouse", "items", "warehouse")
		self.assertEqual(doc.set_warehouse, "Warehouse 1")

		# Mixed values
		doc.items = [
			{"warehouse": "Warehouse 1"},
			{"warehouse": "Warehouse 2"},
			{"warehouse": "Warehouse 1"},
		]
		doc.reset_default_field_value("set_warehouse", "items", "warehouse")
		self.assertEqual(doc.set_warehouse, None)

	def test_reset_default_field_value_in_mfg_stock_entry(self):
		# manufacture stock entry with rows having blank source/target wh
		se = frappe.get_doc(
			doctype="Stock Entry",
			purpose="Manufacture",
			stock_entry_type="Manufacture",
			company="_Test Company",
			from_warehouse="_Test Warehouse - _TC",
			to_warehouse="_Test Warehouse 1 - _TC",
			items=[
				frappe._dict(
					item_code="_Test Item", qty=1, basic_rate=200, s_warehouse="_Test Warehouse - _TC"
				),
				frappe._dict(
					item_code="_Test FG Item",
					qty=4,
					t_warehouse="_Test Warehouse 1 - _TC",
					is_finished_item=1,
				),
			],
		)
		se.save()

		# default fields must be untouched
		self.assertEqual(se.from_warehouse, "_Test Warehouse - _TC")
		self.assertEqual(se.to_warehouse, "_Test Warehouse 1 - _TC")

		se.delete()

	def test_reset_default_field_value_in_transfer_stock_entry(self):
		doc = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Material Receipt",
				"from_warehouse": "Warehouse 1",
				"to_warehouse": "Warehouse 2",
			}
		)

		# Same values
		doc.items = [
			{"s_warehouse": "Warehouse 1", "t_warehouse": "Warehouse 2"},
			{"s_warehouse": "Warehouse 1", "t_warehouse": "Warehouse 2"},
			{"s_warehouse": "Warehouse 1", "t_warehouse": "Warehouse 2"},
		]

		doc.reset_default_field_value("from_warehouse", "items", "s_warehouse")
		doc.reset_default_field_value("to_warehouse", "items", "t_warehouse")
		self.assertEqual(doc.from_warehouse, "Warehouse 1")
		self.assertEqual(doc.to_warehouse, "Warehouse 2")

		# Mixed values in source wh
		doc.items = [
			{"s_warehouse": "Warehouse 1", "t_warehouse": "Warehouse 2"},
			{"s_warehouse": "Warehouse 3", "t_warehouse": "Warehouse 2"},
			{"s_warehouse": "Warehouse 1", "t_warehouse": "Warehouse 2"},
		]

		doc.reset_default_field_value("from_warehouse", "items", "s_warehouse")
		doc.reset_default_field_value("to_warehouse", "items", "t_warehouse")
		self.assertEqual(doc.from_warehouse, None)
		self.assertEqual(doc.to_warehouse, "Warehouse 2")

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_changed_header_warehouse_is_copied_to_rows(self):
		from frappe.utils import add_days, today

		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		so = make_sales_order(qty=1, do_not_save=True)
		so.set_warehouse = "_Test Warehouse - _TC"
		so.append("items", {**so.items[0].as_dict(no_default_fields=True), "qty": 2})
		so.delivery_date = add_days(today(), 5)
		so.insert()

		so.set_warehouse = "_Test Warehouse 1 - _TC"
		so.save()
		self.assertEqual({row.warehouse for row in so.items}, {"_Test Warehouse 1 - _TC"})

		# a row warehouse sent with the change keeps the rows as sent, so the header no longer applies
		so.set_warehouse = "_Test Warehouse 2 - _TC"
		so.items[1].warehouse = "_Test Warehouse - _TC"
		so.save()
		self.assertEqual(
			[row.warehouse for row in so.items], ["_Test Warehouse 1 - _TC", "_Test Warehouse - _TC"]
		)
		self.assertIsNone(so.set_warehouse)

	def test_changed_header_warehouse_is_copied_to_packed_rows(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.item.test_item import make_item

		bundle = make_item("_Test Header Warehouse Bundle", {"is_stock_item": 0}).name
		make_product_bundle(bundle, ["_Test Item"])
		dn = create_delivery_note(item_code=bundle, warehouse="_Test Warehouse - _TC", do_not_save=True)
		dn.set_warehouse = "_Test Warehouse - _TC"
		dn.insert()

		dn.set_warehouse = "_Test Warehouse 1 - _TC"
		dn.save()
		self.assertEqual(dn.packed_items[0].warehouse, "_Test Warehouse 1 - _TC")
