# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt


import frappe
from frappe.utils import cint

from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
from erpnext.stock.doctype.delivery_note.mapper import make_packing_slip
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite


class TestPackingSlip(ERPNextTestSuite):
	def test_packing_slip(self):
		# Step - 1: Create a Product Bundle
		items = create_items()
		make_product_bundle(items[0], items[1:], 5)

		# Step - 2: Create a Delivery Note (Draft) with Product Bundle
		dn = create_delivery_note(
			item_code=items[0],
			qty=2,
			do_not_save=True,
		)
		dn.append(
			"items",
			{
				"item_code": items[1],
				"warehouse": "_Test Warehouse - _TC",
				"qty": 10,
			},
		)
		dn.save()

		# Step - 3: Make a Packing Slip from Delivery Note for 4 Qty
		ps1 = make_packing_slip(dn.name)
		for item in ps1.items:
			item.qty = 4
		ps1.save()
		ps1.submit()

		# Test - 1: `Packed Qty` should be updated to 4 in Delivery Note Items and Packed Items.
		dn.load_from_db()
		for item in dn.items:
			if not frappe.db.exists("Product Bundle", {"new_item_code": item.item_code}):
				self.assertEqual(item.packed_qty, 4)

		for item in dn.packed_items:
			self.assertEqual(item.packed_qty, 4)

		# Step - 4: Make another Packing Slip from Delivery Note for 6 Qty
		ps2 = make_packing_slip(dn.name)
		ps2.save()
		ps2.submit()

		# Test - 2: `Packed Qty` should be updated to 10 in Delivery Note Items and Packed Items.
		dn.load_from_db()
		for item in dn.items:
			if not frappe.db.exists("Product Bundle", {"new_item_code": item.item_code}):
				self.assertEqual(item.packed_qty, 10)

		for item in dn.packed_items:
			self.assertEqual(item.packed_qty, 10)

		# Step - 5: Cancel Packing Slip [1]
		ps1.cancel()

		# Test - 3: `Packed Qty` should be updated to 4 in Delivery Note Items and Packed Items.
		dn.load_from_db()
		for item in dn.items:
			if not frappe.db.exists("Product Bundle", {"new_item_code": item.item_code}):
				self.assertEqual(item.packed_qty, 6)

		for item in dn.packed_items:
			self.assertEqual(item.packed_qty, 6)

		# Step - 6: Cancel Packing Slip [2]
		ps2.cancel()

		# Test - 4: `Packed Qty` should be updated to 0 in Delivery Note Items and Packed Items.
		dn.load_from_db()
		for item in dn.items:
			if not frappe.db.exists("Product Bundle", {"new_item_code": item.item_code}):
				self.assertEqual(item.packed_qty, 0)

		for item in dn.packed_items:
			self.assertEqual(item.packed_qty, 0)

		# Step - 7: Make Packing Slip for more Qty than Delivery Note
		ps3 = make_packing_slip(dn.name)
		ps3.items[0].qty = 20

		# Test - 5: Should throw an ValidationError, as Packing Slip Qty is more than Delivery Note Qty
		self.assertRaises(frappe.exceptions.ValidationError, ps3.save)

		# Step - 8: Make Packing Slip for less Qty than Delivery Note
		ps4 = make_packing_slip(dn.name)
		ps4.items[0].qty = 5
		ps4.save()
		ps4.submit()

		# Test - 6: Delivery Note should throw a ValidationError on Submit, as Packed Qty and Delivery Note Qty are not the same
		dn.load_from_db()
		self.assertRaises(frappe.exceptions.ValidationError, dn.submit)

	def test_fully_packed_bundle_has_no_unpacked_items(self):
		items = create_items()
		bundle = make_product_bundle(items[0], items[1:2], 2)
		dn = create_delivery_note(item_code=items[0], qty=2, do_not_submit=True)

		ps = make_packing_slip(dn.name)
		ps.items[0].qty = 1
		ps.submit()
		dn.load_from_db()
		self.assertTrue(dn.has_unpacked_items())

		# a deactivated version still packs the row through its packed items
		bundle.is_active = 0
		bundle.save()
		ps = make_packing_slip(dn.name)
		self.assertFalse([item for item in ps.items if item.dn_detail])

		ps.submit()
		dn.load_from_db()
		self.assertFalse(dn.has_unpacked_items())


def create_items():
	items_properties = [
		{"is_stock_item": 0},
		{"is_stock_item": 1, "stock_uom": "Nos"},
		{"is_stock_item": 1, "stock_uom": "Box"},
	]

	items = []
	for properties in items_properties:
		items.append(make_item(properties=properties).name)

	return items


class TestPackingSlipValidation(ERPNextTestSuite):
	"""Package-number and item validations, exercised on the document directly so no
	Delivery Note fixture is needed (the integration test above covers the full pack)."""

	def make_slip(self, **fields):
		doc = frappe.new_doc("Packing Slip")
		doc.update(fields)
		return doc

	def test_from_package_no_must_be_positive(self):
		self.assertRaises(frappe.ValidationError, self.make_slip(from_case_no=0).validate_case_nos)

	def test_to_package_no_cannot_be_less_than_from(self):
		doc = self.make_slip(from_case_no=5, to_case_no=3)
		self.assertRaises(frappe.ValidationError, doc.validate_case_nos)

	def test_to_package_no_defaults_to_from(self):
		doc = self.make_slip(from_case_no=3)
		doc.validate_case_nos()
		self.assertEqual(cint(doc.to_case_no), 3)

	def test_item_qty_must_be_greater_than_zero(self):
		doc = self.make_slip()
		doc.append("items", {"item_code": "_Test Item", "qty": 0, "dn_detail": "dummy"})
		self.assertRaises(frappe.ValidationError, doc.validate_items)

	def test_item_requires_a_source_reference(self):
		doc = self.make_slip()
		# positive qty but neither a Delivery Note Item nor a Packed Item reference
		doc.append("items", {"item_code": "_Test Item", "qty": 1})
		self.assertRaises(frappe.ValidationError, doc.validate_items)


class TestPackingSlipReferences(ERPNextTestSuite):
	def make_draft_delivery_note(self, qty=5, **kwargs):
		item_code = make_item(properties={"is_stock_item": 1, **kwargs}).name
		if frappe.get_cached_value("Item", item_code, "is_stock_item"):
			make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=qty, basic_rate=100)
		return create_delivery_note(item_code=item_code, qty=qty, do_not_submit=True)

	def test_item_search_needs_delivery_note_access(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.stock.doctype.packing_slip.packing_slip import item_details

		delivery_note = self.make_draft_delivery_note()
		search = {
			"doctype": "Item",
			"txt": "",
			"searchfield": "name",
			"start": 0,
			"page_len": 20,
			"filters": {"delivery_note": delivery_note.name},
		}
		item_manager = create_user("packing-slip-item-manager@example.com", "Item Manager").name
		stock_user = create_user("packing-slip-stock-user@example.com", "Stock User").name
		self.addCleanup(frappe.set_user, "Administrator")

		frappe.set_user(item_manager)
		self.assertRaises(frappe.PermissionError, item_details, **search)

		frappe.set_user(stock_user)
		self.assertEqual([row[0] for row in item_details(**search)], [delivery_note.items[0].item_code])

	def test_row_must_belong_to_slip_delivery_note_and_item(self):
		dn_a = self.make_draft_delivery_note()
		dn_b = self.make_draft_delivery_note()

		slip = make_packing_slip(dn_a.name)
		slip.items[0].dn_detail = dn_b.items[0].name
		self.assertRaises(frappe.ValidationError, slip.insert)

		slip = make_packing_slip(dn_a.name)
		slip.items[0].item_code = dn_b.items[0].item_code
		self.assertRaises(frappe.ValidationError, slip.insert)

	def test_rows_for_same_reference_are_checked_together(self):
		delivery_note = self.make_draft_delivery_note(qty=5)

		slip = make_packing_slip(delivery_note.name)
		slip.items[0].qty = 4
		slip.append("items", slip.items[0].as_dict().copy().update({"name": None, "idx": 2}))
		self.assertRaises(frappe.ValidationError, slip.insert)

	def test_net_weight_uses_uom_conversion(self):
		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"weight_per_unit": 1,
				"weight_uom": "Kg",
				"uoms": [{"uom": "Box", "conversion_factor": 12}],
			}
		).name
		delivery_note = create_delivery_note(item_code=item_code, qty=2, do_not_save=True)
		delivery_note.items[0].update({"uom": "Box", "conversion_factor": 12})
		delivery_note.save()

		slip = make_packing_slip(delivery_note.name)
		slip.insert()

		self.assertEqual(slip.net_weight_pkg, 24)

	def test_packed_item_names_survive_delivery_note_edit(self):
		items = create_items()
		make_product_bundle(items[0], items[1:], 2)
		delivery_note = create_delivery_note(item_code=items[0], qty=2, do_not_submit=True)
		packed_item_names = [row.name for row in delivery_note.packed_items]

		slip = make_packing_slip(delivery_note.name)
		slip.submit()

		delivery_note.reload()
		delivery_note.append("items", {"item_code": items[1], "warehouse": "_Test Warehouse - _TC", "qty": 1})
		delivery_note.save()

		self.assertEqual([row.name for row in delivery_note.packed_items], packed_item_names)

	def test_slip_cannot_be_cancelled_after_delivery_note_submit(self):
		delivery_note = self.make_draft_delivery_note(qty=5)
		slip = make_packing_slip(delivery_note.name)
		slip.submit()
		delivery_note.reload()
		delivery_note.submit()

		slip.reload()
		self.assertRaises(frappe.ValidationError, slip.cancel)

		delivery_note.cancel()
		self.assertEqual(frappe.db.get_value("Packing Slip", slip.name, "docstatus"), 2)
