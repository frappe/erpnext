# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe.utils import add_to_date, nowdate

from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import get_gl_entries
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite


def create_product_bundle(
	quantities: list[int] | None = None, warehouse: str | None = None
) -> tuple[str, list[str]]:
	"""Get a new product_bundle for use in tests.

	Create 10x required stock if warehouse is specified.
	"""
	if not quantities:
		quantities = [2, 2]

	bundle = make_item(properties={"is_stock_item": 0}).name

	bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})

	components = []
	for qty in quantities:
		compoenent = make_item().name
		components.append(compoenent)
		bundle_doc.append("items", {"item_code": compoenent, "qty": qty})
		if warehouse:
			make_stock_entry(item=compoenent, to_warehouse=warehouse, qty=10 * qty, rate=100)

	bundle_doc.insert()

	return bundle, components


class TestPackedItem(ERPNextTestSuite):
	"Test impact on Packed Items table in various scenarios."

	def setUp(self) -> None:
		self.warehouse = "_Test Warehouse - _TC"

		self.bundle, self.bundle_items = create_product_bundle(warehouse=self.warehouse)
		self.bundle2, self.bundle2_items = create_product_bundle(warehouse=self.warehouse)

		self.normal_item = make_item().name

	def test_adding_bundle_item(self):
		"Test impact on packed items if bundle item row is added."
		so = make_sales_order(item_code=self.bundle, qty=1, do_not_submit=True)

		self.assertEqual(so.items[0].qty, 1)
		self.assertEqual(len(so.packed_items), 2)
		self.assertEqual(so.packed_items[0].item_code, self.bundle_items[0])
		self.assertEqual(so.packed_items[0].qty, 2)

<<<<<<< HEAD
	def test_component_uom_is_converted_to_stock_qty(self):
		"A component measured in a non-stock UOM packs the converted stock quantity."
		component = make_item(
			properties={"stock_uom": "Nos", "uoms": [{"uom": "Box", "conversion_factor": 12}]}
		).name
		make_stock_entry(item=component, to_warehouse=self.warehouse, qty=100, rate=100)

		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		bundle_doc.append("items", {"item_code": component, "qty": 1, "uom": "Box"})
		bundle_doc.insert()

		so = make_sales_order(item_code=bundle, qty=2, warehouse=self.warehouse, do_not_submit=True)
		# 1 Box (= 12 Nos) x 2 bundles = 24 Nos, packed in the component's stock UOM
		self.assertEqual(so.packed_items[0].qty, 24)
		self.assertEqual(so.packed_items[0].uom, "Nos")

	def test_get_items_from_product_bundle_converts_component_uom(self):
		"The buying dialog returns component qty in stock units, like packing."
		import json

		from erpnext.stock.doctype.packed_item.packed_item import get_items_from_product_bundle

		component = make_item(
			properties={"stock_uom": "Nos", "uoms": [{"uom": "Box", "conversion_factor": 12}]}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		bundle_doc.append("items", {"item_code": component, "qty": 1, "uom": "Box"})
		bundle_doc.insert()

		items = get_items_from_product_bundle(
			json.dumps(
				{
					"item_code": bundle,
					"quantity": 2,
					"doctype": "Purchase Order",
					"parenttype": "Purchase Order",
					"company": "_Test Company",
					"currency": "INR",
					"conversion_rate": 1,
					"transaction_date": nowdate(),
				}
			)
		)
		self.assertEqual([i.qty for i in items], [24])  # 2 x 1 Box (= 12 Nos)
=======
	def test_packed_items_follow_a_changed_bundle_row_warehouse(self):
		so = make_sales_order(item_code=self.bundle, qty=1, warehouse=self.warehouse, do_not_submit=True)
		so.packed_items[1].warehouse = "_Test Warehouse 2 - _TC"
		so.save()

		so.items[0].warehouse = "_Test Warehouse 1 - _TC"
		so.save()

		# a packed row moved to its own warehouse keeps it
		self.assertEqual(
			[row.warehouse for row in so.packed_items], ["_Test Warehouse 1 - _TC", "_Test Warehouse 2 - _TC"]
		)
>>>>>>> 48d08e5 (test: packed items follow a changed bundle row warehouse)

	def test_updating_bundle_item(self):
		"Test impact on packed items if bundle item row is updated."
		so = make_sales_order(item_code=self.bundle, qty=1, do_not_submit=True)

		so.items[0].qty = 2  # change qty
		so.save()

		self.assertEqual(so.packed_items[0].qty, 4)
		self.assertEqual(so.packed_items[1].qty, 4)

		# change item code to non bundle item
		so.items[0].item_code = self.normal_item
		so.save()

		self.assertEqual(len(so.packed_items), 0)

	def test_updating_bundle_with_a_repeated_component(self):
		component = make_item().name
		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		bundle_doc.append("items", {"item_code": component, "qty": 2})
		bundle_doc.append("items", {"item_code": component, "qty": 3})
		bundle_doc.insert()

		so = make_sales_order(item_code=bundle, qty=1, do_not_submit=True)
		self.assertEqual([pi.qty for pi in so.packed_items], [2, 3])

		# both rows must scale with the bundle qty; the bug updated one and left the other stale
		so.items[0].qty = 2
		so.save()
		self.assertEqual(sorted(pi.qty for pi in so.packed_items), [4, 6])

	def test_update_items_keeps_ordered_component_qty_after_uom_change(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		component = make_item(
			properties={"stock_uom": "Nos", "uoms": [{"uom": "Box", "conversion_factor": 10}]}
		)
		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		bundle_doc.append("items", {"item_code": component.name, "qty": 1, "uom": "Box"})
		bundle_doc.insert()

		so = make_sales_order(item_code=bundle, qty=2, warehouse=self.warehouse)  # 20 Nos
		next(row for row in component.uoms if row.uom == "Box").conversion_factor = 12
		component.save()

		row = so.items[0]
		for qty, packed_qty in ((2, 20), (3, 30)):
			trans_item = {"docname": row.name, "item_code": bundle, "qty": qty, "rate": 150}
			trans_item.update({"uom": row.uom, "conversion_factor": row.conversion_factor})
			update_child_qty_rate("Sales Order", frappe.as_json([trans_item]), so.name)
			so.reload()
			self.assertEqual(so.packed_items[0].qty, packed_qty)

	def test_update_items_packs_exact_component_qty_on_qty_increase(self):
		"A qty increase packs from the exact conversion, not the ratio of the order's rounded packed qty."
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		component = make_item(
			properties={"stock_uom": "Kg", "uoms": [{"uom": "Nos", "conversion_factor": 1 / 3}]}
		)
		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		bundle_doc.append("items", {"item_code": component.name, "qty": 1, "uom": "Nos"})
		bundle_doc.insert()

		so = make_sales_order(item_code=bundle, qty=1, warehouse=self.warehouse)
		row = so.items[0]
		trans_item = {"docname": row.name, "item_code": bundle, "qty": 30, "rate": row.rate}
		trans_item.update({"uom": row.uom, "conversion_factor": row.conversion_factor})
		update_child_qty_rate("Sales Order", frappe.as_json([trans_item]), so.name)
		so.reload()
		self.assertEqual(so.packed_items[0].qty, 10)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_recurring_bundle_item(self):
		"Test impact on packed items if same bundle item is added and removed."
		so_items = []
		for qty in [2, 4, 6, 8]:
			so_items.append(
				{"item_code": self.bundle, "qty": qty, "rate": 400, "warehouse": "_Test Warehouse - _TC"}
			)

		# create SO with recurring bundle item
		so = make_sales_order(item_list=so_items, do_not_submit=True)

		# check alternate rows for qty
		self.assertEqual(len(so.packed_items), 8)
		self.assertEqual(so.packed_items[1].item_code, self.bundle_items[1])
		self.assertEqual(so.packed_items[1].qty, 4)
		self.assertEqual(so.packed_items[3].qty, 8)
		self.assertEqual(so.packed_items[5].qty, 12)
		self.assertEqual(so.packed_items[7].qty, 16)

		# delete intermediate row (2nd)
		del so.items[1]
		so.save()

		# check alternate rows for qty
		self.assertEqual(len(so.packed_items), 6)
		self.assertEqual(so.packed_items[1].qty, 4)
		self.assertEqual(so.packed_items[3].qty, 12)
		self.assertEqual(so.packed_items[5].qty, 16)

		# delete last row
		del so.items[2]
		so.save()

		# check alternate rows for qty
		self.assertEqual(len(so.packed_items), 4)
		self.assertEqual(so.packed_items[1].qty, 4)
		self.assertEqual(so.packed_items[3].qty, 12)

	@ERPNextTestSuite.change_settings("Selling Settings", {"editable_bundle_item_rates": 1})
	def test_bundle_item_cumulative_price(self):
		"Test if Bundle Item rate is cumulative from packed items."
		so = make_sales_order(item_code=self.bundle, qty=2, do_not_submit=True)

		so.packed_items[0].rate = 150
		so.packed_items[1].rate = 200
		so.save()

		self.assertEqual(so.items[0].rate, 700)
		self.assertEqual(so.items[0].amount, 1400)

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"editable_bundle_item_rates": 1, "allow_zero_qty_in_sales_order": 1}
	)
	def test_zero_qty_bundle_row_keeps_its_rate(self):
		so = make_sales_order(item_code=self.bundle, qty=1, rate=100, do_not_save=True)
		so.items[0].qty = 0
		so.save()

		self.assertEqual(so.items[0].rate, 100)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_newly_mapped_doc_packed_items(self):
		"Test impact on packed items in newly mapped DN from SO."
		so_items = []
		for qty in [2, 4]:
			so_items.append(
				{"item_code": self.bundle, "qty": qty, "rate": 400, "warehouse": "_Test Warehouse - _TC"}
			)

		# create SO with recurring bundle item
		so = make_sales_order(item_list=so_items)

		dn = make_delivery_note(so.name)
		dn.items[1].qty = 3  # change second row qty for inserting doc
		dn.save()

		self.assertEqual(len(dn.packed_items), 4)
		self.assertEqual(dn.packed_items[2].qty, 6)
		self.assertEqual(dn.packed_items[3].qty, 6)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_newly_mapped_doc_with_removed_bundle_row(self):
		"Packed items of a removed row must not move to another row with the same bundle."
		so_items = [
			{"item_code": self.bundle, "qty": 1, "rate": 400, "warehouse": warehouse}
			for warehouse in ("_Test Warehouse - _TC", "_Test Warehouse 1 - _TC")
		]
		so = make_sales_order(item_list=so_items)

		dn = make_delivery_note(so.name)
		dn.items.pop(0)
		dn.insert()

		self.assertEqual(len(dn.packed_items), 2)
		self.assertEqual({pi.warehouse for pi in dn.packed_items}, {"_Test Warehouse 1 - _TC"})

	def test_reposting_packed_items(self):
		warehouse = "Stores - TCP1"
		company = "_Test Company with perpetual inventory"

		today = nowdate()
		yesterday = add_to_date(today, days=-1, as_string=True)

		for item in self.bundle_items:
			make_stock_entry(item_code=item, to_warehouse=warehouse, qty=10, rate=100, posting_date=today)

		so = make_sales_order(item_code=self.bundle, qty=1, company=company, warehouse=warehouse)

		dn = make_delivery_note(so.name)
		dn.save()
		dn.submit()

		gles = get_gl_entries(dn.doctype, dn.name)
		credit_before_repost = sum(gle.credit for gle in gles)

		# backdated stock entry
		for item in self.bundle_items:
			make_stock_entry(item_code=item, to_warehouse=warehouse, qty=10, rate=200, posting_date=yesterday)

		# assert correct reposting
		gles = get_gl_entries(dn.doctype, dn.name)
		credit_after_reposting = sum(gle.credit for gle in gles)
		self.assertNotEqual(credit_before_repost, credit_after_reposting)
		self.assertAlmostEqual(credit_after_reposting, 2 * credit_before_repost)

	def assertReturns(self, original, returned):
		self.assertEqual(len(original), len(returned))

		def sort_function(p):
			return p.parent_item, p.item_code, p.qty

		for sent_item, returned_item in zip(
			sorted(original, key=sort_function), sorted(returned, key=sort_function), strict=False
		):
			self.assertEqual(sent_item.item_code, returned_item.item_code)
			self.assertEqual(sent_item.parent_item, returned_item.parent_item)
			self.assertEqual(sent_item.qty, -1 * returned_item.qty)

	def test_returning_full_bundles(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return

		item_list = [
			{
				"item_code": self.bundle,
				"warehouse": self.warehouse,
				"qty": 1,
				"rate": 100,
			},
			{
				"item_code": self.bundle2,
				"warehouse": self.warehouse,
				"qty": 1,
				"rate": 100,
			},
		]
		so = make_sales_order(item_list=item_list, warehouse=self.warehouse)

		dn = make_delivery_note(so.name)
		dn.save()
		dn.submit()

		# create return
		dn_ret = make_sales_return(dn.name)
		dn_ret.save()
		dn_ret.submit()
		self.assertReturns(dn.packed_items, dn_ret.packed_items)

	def test_returning_partial_bundles(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return

		item_list = [
			{
				"item_code": self.bundle,
				"warehouse": self.warehouse,
				"qty": 1,
				"rate": 100,
			},
			{
				"item_code": self.bundle2,
				"warehouse": self.warehouse,
				"qty": 1,
				"rate": 100,
			},
		]
		so = make_sales_order(item_list=item_list, warehouse=self.warehouse)

		dn = make_delivery_note(so.name)
		dn.save()
		dn.submit()

		# create return
		dn_ret = make_sales_return(dn.name)
		# remove bundle 2
		dn_ret.items.pop()

		dn_ret.save()
		dn_ret.submit()
		dn_ret.reload()

		self.assertTrue(all(d.parent_item == self.bundle for d in dn_ret.packed_items))

		expected_returns = [d for d in dn.packed_items if d.parent_item == self.bundle]
		self.assertReturns(expected_returns, dn_ret.packed_items)

	def test_return_keeps_packed_item_warehouse(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return

		other_warehouse = "_Test Warehouse 1 - _TC"
		for item in self.bundle_items:
			make_stock_entry(item_code=item, to_warehouse=other_warehouse, qty=10, rate=100)

		so = make_sales_order(item_code=self.bundle, warehouse=self.warehouse, qty=1)
		dn = make_delivery_note(so.name)
		dn.save()
		for row in dn.packed_items:
			row.warehouse = other_warehouse
		dn.save()
		dn.submit()

		dn_ret = make_sales_return(dn.name)
		dn_ret.packed_items[1].warehouse = "_Test Warehouse 2 - _TC"
		dn_ret.save()

		# components return to where they were delivered from, and an edit before save sticks
		self.assertEqual(
			[row.warehouse for row in dn_ret.packed_items], [other_warehouse, "_Test Warehouse 2 - _TC"]
		)

	def test_mapped_docs_keep_order_packed_item_warehouse(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		other_warehouse = "_Test Warehouse 1 - _TC"
		so = make_sales_order(item_code=self.bundle, warehouse=self.warehouse, qty=1, do_not_submit=True)
		for row in so.packed_items:
			row.warehouse = other_warehouse
		so.save()
		so.submit()

		for target in (make_delivery_note(so.name), make_sales_invoice(so.name)):
			self.assertEqual([row.warehouse for row in target.packed_items], [other_warehouse] * 2)

	def test_amended_order_keeps_packed_item_warehouse(self):
		other_warehouse = "_Test Warehouse 1 - _TC"
		item_list = [
			{"item_code": item_code, "warehouse": self.warehouse, "qty": 1, "rate": 100}
			for item_code in (self.normal_item, self.bundle)
		]
		so = make_sales_order(item_list=item_list, do_not_submit=True)
		for row in so.packed_items:
			row.warehouse = other_warehouse
		so.save()
		so.submit()
		so.cancel()

		# amending from the desk keeps no-copy fields, so packed rows still point to the cancelled rows,
		# but resets the workflow state (a Sales Order workflow left by another test would block insert)
		amended = frappe.copy_doc(so, ignore_no_copy=True)
		amended.amended_from = so.name
		amended.docstatus = 0
		amended.workflow_state = None
		amended.insert()

		self.assertEqual([row.warehouse for row in amended.packed_items], [other_warehouse] * 2)

	def test_returning_partial_bundle_qty(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return

		so = make_sales_order(item_code=self.bundle, warehouse=self.warehouse, qty=2)

		dn = make_delivery_note(so.name)
		dn.save()
		dn.submit()

		# create return
		dn_ret = make_sales_return(dn.name)
		# halve the qty
		dn_ret.items[0].qty = -1
		dn_ret.save()
		dn_ret.submit()

		expected_returns = dn.packed_items
		for d in expected_returns:
			d.qty /= 2
		self.assertReturns(expected_returns, dn_ret.packed_items)

	@ERPNextTestSuite.change_settings("Selling Settings", {"editable_bundle_item_rates": 1})
	def test_bundle_rate_from_components_is_per_row_uom(self):
		"""The bundle row's rate is per its own UOM, so a Box of 12 bundles costs 12 components."""
		bundle = make_item(
			properties={
				"is_stock_item": 0,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 12}],
			}
		).name
		component = make_item(properties={"is_stock_item": 1}).name
		make_product_bundle(bundle, [component], 1)

		so = make_sales_order(item_code=bundle, qty=1, do_not_save=True)
		so.items[0].update({"uom": "Box", "conversion_factor": 12})
		so.save()
		so.packed_items[0].rate = 10
		so.save()

		self.assertEqual(so.items[0].rate, 120)
		self.assertEqual(so.items[0].amount, 120)

	def test_return_keeps_bundle_rate_of_original(self):
		"""A return credits its original's bundle rate, not one rebuilt from component rates."""
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return

		so = make_sales_order(item_code=self.bundle, warehouse=self.warehouse, qty=1, rate=100)
		dn = make_delivery_note(so.name)
		dn.save()
		for row in dn.packed_items:
			row.rate = 10
		dn.save()
		dn.submit()

		with self.change_settings("Selling Settings", {"editable_bundle_item_rates": 1}):
			dn_ret = make_sales_return(dn.name)
			dn_ret.save()

		self.assertEqual(dn_ret.items[0].rate, 100)
