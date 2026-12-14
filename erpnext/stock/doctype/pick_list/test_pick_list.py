# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe import _dict

from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
from erpnext.selling.doctype.sales_order.mapper import create_pick_list
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.item.test_item import create_item, make_item
from erpnext.stock.doctype.packed_item.test_packed_item import create_product_bundle
from erpnext.stock.doctype.pick_list.mapper import (
	create_delivery,
	create_delivery_note,
	create_dn_for_pick_lists,
	create_stock_entry,
)
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import (
	EmptyStockReconciliationItemsError,
)
from erpnext.stock.serial_batch_bundle import get_batches_from_bundle
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.tests.utils import ERPNextTestSuite


class TestPickList(ERPNextTestSuite):
	def test_whole_number_qty_must_not_be_fractional(self):
		from erpnext.utilities.transaction_base import UOMMustBeIntegerError

		item = make_item(properties={"stock_uom": "Nos"})
		make_stock_entry(item_code=item.name, qty=5, target="_Test Warehouse - _TC", basic_rate=10)
		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"pick_manually": 1,
				"locations": [
					{
						"item_code": item.name,
						"qty": 2.5,
						"uom": "Nos",
						"stock_uom": "Nos",
						"stock_qty": 2.5,
						"picked_qty": 2.5,
						"conversion_factor": 1,
						"warehouse": "_Test Warehouse - _TC",
					}
				],
			}
		)

		self.assertRaises(UOMMustBeIntegerError, pick_list.insert)

	def test_filter_locations_consumes_picked_qty_across_rows(self):
		from erpnext.stock.doctype.pick_list.pick_list import filter_locations_by_picked_materials

		key = ("Test Warehouse", "Test Batch")
		locations = [
			_dict(warehouse=key[0], batch_no=key[1], qty=5),
			_dict(warehouse=key[0], batch_no=key[1], qty=5),
		]
		picked_item_details = {key: {"picked_qty": 7}}

		filtered_locations = filter_locations_by_picked_materials(locations, picked_item_details)

		self.assertEqual(len(filtered_locations), 1)
		self.assertEqual(filtered_locations[0].qty, 3)
		self.assertEqual(picked_item_details[key]["picked_qty"], 0)

	def test_filter_locations_preserves_serial_order(self):
		from erpnext.stock.doctype.pick_list.pick_list import filter_locations_by_picked_materials

		warehouse = "Test Warehouse"
		locations = [
			_dict(
				warehouse=warehouse,
				batch_no=None,
				qty=4,
				serial_nos=["SN-1", "SN-2", "SN-3", "SN-4"],
			)
		]
		picked_item_details = {warehouse: {"picked_qty": 2, "serial_no": ["SN-2", "SN-4"]}}

		filtered_locations = filter_locations_by_picked_materials(locations, picked_item_details)

		self.assertEqual(filtered_locations[0].serial_nos, ["SN-1", "SN-3"])

	def test_filter_locations_offers_no_more_qty_than_free_serial_nos(self):
		"""A partly transferred row still lists both picked serial nos while it holds only 1."""
		from erpnext.stock.doctype.pick_list.pick_list import filter_locations_by_picked_materials

		warehouse = "Test Warehouse"
		locations = [
			_dict(warehouse=warehouse, batch_no=None, qty=4, serial_nos=["SN-1", "SN-2", "SN-3", "SN-4"])
		]
		picked_item_details = {warehouse: {"picked_qty": 1, "serial_no": ["SN-1", "SN-2"]}}

		filtered_locations = filter_locations_by_picked_materials(locations, picked_item_details)

		self.assertEqual(filtered_locations[0].qty, 2)
		self.assertEqual(filtered_locations[0].serial_nos, ["SN-3", "SN-4"])

	def test_get_items_with_location_trims_allocated_serial_nos(self):
		from erpnext.stock.doctype.pick_list.pick_list import get_items_with_location_and_quantity

		item_code = make_item("Test Serial Item", properties={"has_serial_no": 1}).name
		serial_ids = SerialBatchIdentity("Serial No").resolve(
			item_code, ["SN-1", "SN-2", "SN-3", "SN-4"], create=True, defaults={"company": "_Test Company"}
		)
		item = _dict(item_code=item_code, qty=2, stock_qty=2, conversion_factor=1, uom="Nos")
		item_location_map = {
			item.item_code: [
				_dict(
					warehouse="Test Warehouse",
					batch_no=None,
					qty=4,
					serial_nos=serial_ids,
				)
			]
		}

		first_locations = get_items_with_location_and_quantity(item, item_location_map, docstatus=0)
		second_locations = get_items_with_location_and_quantity(item, item_location_map, docstatus=0)

		self.assertEqual(first_locations[0].serial_no, "SN-1\nSN-2")
		self.assertEqual(second_locations[0].serial_no, "SN-3\nSN-4")

	def test_pick_list_picks_warehouse_for_each_item(self):
		item_code = make_item().name
		try:
			frappe.get_doc(
				{
					"doctype": "Stock Reconciliation",
					"company": "_Test Company",
					"purpose": "Opening Stock",
					"expense_account": "Temporary Opening - _TC",
					"items": [
						{
							"item_code": item_code,
							"warehouse": "_Test Warehouse - _TC",
							"valuation_rate": 100,
							"qty": 5,
						}
					],
				}
			).submit()
		except EmptyStockReconciliationItemsError:
			pass

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"customer": "_Test Customer",
				"items_based_on": "Sales Order",
				"purpose": "Delivery",
				"locations": [
					{
						"item_code": item_code,
						"qty": 5,
						"stock_qty": 5,
						"conversion_factor": 1,
						"sales_order": "_T-Sales Order-1",
						"sales_order_item": "_T-Sales Order-1_item",
					}
				],
			}
		)
		pick_list.set_item_locations()

		self.assertEqual(pick_list.locations[0].item_code, item_code)
		self.assertEqual(pick_list.locations[0].warehouse, "_Test Warehouse - _TC")
		self.assertEqual(pick_list.locations[0].qty, 5)

	def test_get_stock_availability(self):
		from erpnext.stock.doctype.pick_list.pick_list import get_stock_availability

		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=100, basic_rate=100)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"locations": [
					{
						"item_code": item,
						"qty": 40,
						"stock_qty": 40,
						"picked_qty": 40,
						"conversion_factor": 1,
						"warehouse": "_Test Warehouse - _TC",
					}
				],
			}
		).save()

		items = frappe.as_json([{"item_code": item, "warehouse": "_Test Warehouse - _TC"}])
		rows = get_stock_availability(items)

		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0].actual_qty, 100.0)
		self.assertEqual(rows[0].picked_qty, 40.0)
		self.assertEqual(rows[0].reserved_qty, 0.0)
		self.assertEqual(rows[0].free_qty, 60.0)
		self.assertEqual([d.pick_list for d in rows[0].pick_lists], [pick_list.name])
		self.assertEqual(rows[0].pick_lists[0].status, "Draft")

		rows = get_stock_availability(items, pick_list=pick_list.name)
		self.assertEqual(rows[0].picked_qty, 0.0)
		self.assertEqual(rows[0].free_qty, 100.0)

		pick_list.submit()
		rows = get_stock_availability(items)
		self.assertEqual(rows[0].picked_qty, 40.0)
		self.assertEqual(rows[0].pick_lists[0].status, "Open")

	def test_pick_list_splits_row_according_to_warehouse_availability(self):
		try:
			frappe.get_doc(
				{
					"doctype": "Stock Reconciliation",
					"company": "_Test Company",
					"purpose": "Opening Stock",
					"expense_account": "Temporary Opening - _TC",
					"items": [
						{
							"item_code": "_Test Item Warehouse Group Wise Reorder",
							"warehouse": "_Test Warehouse Group-C1 - _TC",
							"valuation_rate": 100,
							"qty": 5,
						}
					],
				}
			).submit()
		except EmptyStockReconciliationItemsError:
			pass

		try:
			frappe.get_doc(
				{
					"doctype": "Stock Reconciliation",
					"company": "_Test Company",
					"purpose": "Opening Stock",
					"expense_account": "Temporary Opening - _TC",
					"items": [
						{
							"item_code": "_Test Item Warehouse Group Wise Reorder",
							"warehouse": "_Test Warehouse 2 - _TC",
							"valuation_rate": 400,
							"qty": 10,
						}
					],
				}
			).submit()
		except EmptyStockReconciliationItemsError:
			pass

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"customer": "_Test Customer",
				"items_based_on": "Sales Order",
				"purpose": "Delivery",
				"locations": [
					{
						"item_code": "_Test Item Warehouse Group Wise Reorder",
						"qty": 1000,
						"stock_qty": 1000,
						"conversion_factor": 1,
						"sales_order": "_T-Sales Order-1",
						"sales_order_item": "_T-Sales Order-1_item",
					}
				],
			}
		)

		pick_list.set_item_locations()

		self.assertEqual(pick_list.locations[0].item_code, "_Test Item Warehouse Group Wise Reorder")
		self.assertEqual(pick_list.locations[0].warehouse, "_Test Warehouse Group-C1 - _TC")
		self.assertEqual(pick_list.locations[0].qty, 5)

		self.assertEqual(pick_list.locations[1].item_code, "_Test Item Warehouse Group Wise Reorder")
		self.assertEqual(pick_list.locations[1].warehouse, "_Test Warehouse 2 - _TC")
		self.assertEqual(pick_list.locations[1].qty, 10)

	def test_pick_list_shows_serial_no_for_serialized_item(self):
		serial_nos = ["SADD-0001", "SADD-0002", "SADD-0003", "SADD-0004", "SADD-0005"]

		for serial_no in serial_nos:
			if not frappe.db.exists(
				"Serial No", {"item_code": "_Test Serialized Item", "serial_no": serial_no}
			):
				frappe.get_doc(
					{
						"doctype": "Serial No",
						"company": "_Test Company",
						"item_code": "_Test Serialized Item",
						"serial_no": serial_no,
					}
				).insert()

		serial_ids = SerialBatchIdentity("Serial No").resolve("_Test Serialized Item", serial_nos)
		stock_reconciliation = frappe.get_doc(
			{
				"doctype": "Stock Reconciliation",
				"purpose": "Stock Reconciliation",
				"company": "_Test Company",
				"items": [
					{
						"item_code": "_Test Serialized Item",
						"warehouse": "_Test Warehouse - _TC",
						"valuation_rate": 100,
						"reconcile_all_serial_batch": 1,
						"qty": 5,
						"serial_and_batch_bundle": make_serial_batch_bundle(
							frappe._dict(
								{
									"item_code": "_Test Serialized Item",
									"warehouse": "_Test Warehouse - _TC",
									"qty": 5,
									"rate": 100,
									"type_of_transaction": "Inward",
									"do_not_submit": True,
									"voucher_type": "Stock Reconciliation",
									"serial_nos": serial_ids,
								}
							)
						).name,
					}
				],
			}
		)

		try:
			stock_reconciliation.submit()
		except EmptyStockReconciliationItemsError:
			pass

		so = make_sales_order(
			item_code="_Test Serialized Item", warehouse="_Test Warehouse - _TC", qty=5, rate=1000
		)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"customer": "_Test Customer",
				"items_based_on": "Sales Order",
				"purpose": "Delivery",
				"locations": [
					{
						"item_code": "_Test Serialized Item",
						"qty": 1000,
						"stock_qty": 1000,
						"conversion_factor": 1,
						"warehouse": "_Test Warehouse - _TC",
						"sales_order": so.name,
						"sales_order_item": so.items[0].name,
					}
				],
			}
		)

		pick_list.save()
		pick_list.submit()

		self.assertEqual(pick_list.locations[0].item_code, "_Test Serialized Item")
		self.assertEqual(pick_list.locations[0].warehouse, "_Test Warehouse - _TC")
		self.assertEqual(pick_list.locations[0].qty, 5)
		self.assertCountEqual(
			get_serial_nos_from_bundle(pick_list.locations[0].serial_and_batch_bundle), serial_ids
		)

	def test_pick_list_shows_batch_no_for_batched_item(self):
		# check if oldest batch no is picked
		item = frappe.db.exists("Item", {"item_name": "Batched Item"})
		if not item:
			item = create_item("Batched Item")
			item.has_batch_no = 1
			item.create_new_batch = 1
			item.batch_number_series = "B-BATCH-.##"
			item.save()
		else:
			item = frappe.get_doc("Item", {"item_name": "Batched Item"})

		pr1 = make_purchase_receipt(item_code="Batched Item", qty=1, rate=100.0)

		pr1.load_from_db()
		oldest_batch_no = get_batch_from_bundle(pr1.items[0].serial_and_batch_bundle)

		pr2 = make_purchase_receipt(item_code="Batched Item", qty=2, rate=100.0)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"locations": [
					{
						"item_code": "Batched Item",
						"qty": 1,
						"stock_qty": 1,
						"conversion_factor": 1,
					}
				],
			}
		)
		pick_list.set_item_locations()
		self.assertEqual(pick_list.locations[0].batch_no, oldest_batch_no)

		pr1.cancel()
		pr2.cancel()

	def test_pick_list_warehouse_for_batched_item(self):
		"""
		Test that pick list respects company based warehouse assignment for batched items.

		This test verifies that when creating a pick list for a batched item,
		the system correctly identifies and assigns the appropriate warehouse
		based on the company.
		"""
		from erpnext.stock.doctype.batch.test_batch import make_new_batch

		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"

		batch_item = frappe.db.exists("Item", "Batch Warehouse Item")
		if not batch_item:
			batch_item = create_item("Batch Warehouse Item")
			batch_item.has_batch_no = 1
			batch_item.create_new_batch = 1
			batch_item.save()
		else:
			batch_item = frappe.get_doc("Item", "Batch Warehouse Item")

		batch_no = make_new_batch(item_code=batch_item.name, batch_id="B-WH-ITEM-001")

		make_stock_entry(
			item_code=batch_item.name,
			qty=5,
			company=company,
			to_warehouse=warehouse,
			batch_no=batch_no.name,
			rate=100.0,
		)
		make_stock_entry(
			item_code=batch_item.name,
			qty=5,
			to_warehouse="_Test Warehouse - _TC",
			batch_no=batch_no.name,
			rate=100.0,
		)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": company,
				"purpose": "Material Transfer",
				"locations": [
					{
						"item_code": batch_item.name,
						"qty": 10,
						"stock_qty": 10,
						"conversion_factor": 1,
					}
				],
			}
		)

		pick_list.set_item_locations()
		self.assertEqual(len(pick_list.locations), 1)
		self.assertEqual(pick_list.locations[0].qty, 5)
		self.assertEqual(pick_list.locations[0].batch_no, batch_no.name)
		self.assertEqual(pick_list.locations[0].warehouse, warehouse)

	def test_pick_list_warehouse_validation(self):
		"""check if the warehouse validations are triggered"""
		from erpnext.stock.doctype.pick_list.pick_list import (
			IncorrectWarehouseValidationError,
			MissingWarehouseValidationError,
		)

		warehouse_item = create_item("Warehouse Item")
		warehouse = "Stores - TCP1"

		make_stock_entry(item_code=warehouse_item.name, qty=10, rate=100.0, to_warehouse=warehouse)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company with perpetual inventory",
				"purpose": "Material Transfer",
				"pick_manually": 1,
				"locations": [
					{
						"item_code": warehouse_item.name,
						"qty": 5,
						"stock_qty": 5,
						"conversion_factor": 1,
					}
				],
			}
		)

		self.assertRaises(MissingWarehouseValidationError, pick_list.insert)
		pick_list.locations[0].warehouse = "_Test Warehouse - _TC"
		self.assertRaises(IncorrectWarehouseValidationError, pick_list.insert)
		pick_list.locations[0].warehouse = warehouse
		pick_list.insert()

	def test_pick_list_for_batched_and_serialised_item(self):
		# check if oldest batch no and serial nos are picked
		item = frappe.db.exists("Item", {"item_name": "Batched and Serialised Item"})
		if not item:
			item = create_item("Batched and Serialised Item")
			item.has_batch_no = 1
			item.create_new_batch = 1
			item.has_serial_no = 1
			item.batch_number_series = "B-BATCH-.##"
			item.serial_no_series = "S-.####"
			item.save()
		else:
			item = frappe.get_doc("Item", {"item_name": "Batched and Serialised Item"})

		pr1 = make_purchase_receipt(item_code="Batched and Serialised Item", qty=2, rate=100.0)

		pr1.load_from_db()
		oldest_batch_no = get_batch_from_bundle(pr1.items[0].serial_and_batch_bundle)
		oldest_serial_nos = get_serial_nos_from_bundle(pr1.items[0].serial_and_batch_bundle)

		make_purchase_receipt(item_code="Batched and Serialised Item", qty=2, rate=100.0)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"locations": [
					{
						"item_code": "Batched and Serialised Item",
						"qty": 2,
						"stock_qty": 2,
						"conversion_factor": 1,
					}
				],
			}
		)
		pick_list.set_item_locations()
		pick_list.submit()
		pick_list.reload()

		self.assertEqual(
			get_batch_from_bundle(pick_list.locations[0].serial_and_batch_bundle), oldest_batch_no
		)
		self.assertEqual(
			get_serial_nos_from_bundle(pick_list.locations[0].serial_and_batch_bundle), oldest_serial_nos
		)

	def test_pick_list_for_items_from_multiple_sales_orders(self):
		item_code = make_item().name
		try:
			frappe.get_doc(
				{
					"doctype": "Stock Reconciliation",
					"company": "_Test Company",
					"purpose": "Opening Stock",
					"expense_account": "Temporary Opening - _TC",
					"items": [
						{
							"item_code": item_code,
							"warehouse": "_Test Warehouse - _TC",
							"valuation_rate": 100,
							"qty": 10,
						}
					],
				}
			).submit()
		except EmptyStockReconciliationItemsError:
			pass

		sales_order = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": "_Test Customer",
				"company": "_Test Company",
				"items": [
					{
						"item_code": item_code,
						"qty": 10,
						"delivery_date": frappe.utils.today(),
						"warehouse": "_Test Warehouse - _TC",
					}
				],
			}
		)
		sales_order.submit()

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"customer": "_Test Customer",
				"items_based_on": "Sales Order",
				"purpose": "Delivery",
				"locations": [
					{
						"item_code": item_code,
						"qty": 5,
						"stock_qty": 5,
						"conversion_factor": 1,
						"sales_order": "_T-Sales Order-1",
						"sales_order_item": "_T-Sales Order-1_item",
					},
					{
						"item_code": item_code,
						"qty": 5,
						"stock_qty": 5,
						"conversion_factor": 1,
						"sales_order": sales_order.name,
						"sales_order_item": sales_order.items[0].name,
					},
				],
			}
		)
		pick_list.set_item_locations()

		self.assertEqual(pick_list.locations[0].item_code, item_code)
		self.assertEqual(pick_list.locations[0].warehouse, "_Test Warehouse - _TC")
		self.assertEqual(pick_list.locations[0].qty, 5)
		self.assertEqual(pick_list.locations[0].sales_order_item, "_T-Sales Order-1_item")

		self.assertEqual(pick_list.locations[1].item_code, item_code)
		self.assertEqual(pick_list.locations[1].warehouse, "_Test Warehouse - _TC")
		self.assertEqual(pick_list.locations[1].qty, 5)
		self.assertEqual(pick_list.locations[1].sales_order_item, sales_order.items[0].name)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_pick_list_for_items_with_multiple_UOM(self):
		item_code = make_item(
			uoms=[
				{"uom": "Nos", "conversion_factor": 1},
				{"uom": "Hand", "conversion_factor": 5},
				{"uom": "Unit", "conversion_factor": 0.5},
			]
		).name
		make_purchase_receipt(item_code=item_code, qty=10)

		sales_order = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": "_Test Customer",
				"company": "_Test Company",
				"items": [
					{
						"item_code": item_code,
						"qty": 1,
						"uom": "Hand",
						"delivery_date": frappe.utils.today(),
						"warehouse": "_Test Warehouse - _TC",
					},
					{
						"item_code": item_code,
						"qty": 1,
						"conversion_factor": 1,
						"delivery_date": frappe.utils.today(),
						"warehouse": "_Test Warehouse - _TC",
					},
				],
			}
		).insert()

		sales_order.submit()

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"customer": "_Test Customer",
				"items_based_on": "Sales Order",
				"purpose": "Delivery",
				"locations": [
					{
						"item_code": item_code,
						"qty": 2,
						"stock_qty": 1,
						"uom": "Unit",
						"conversion_factor": 0.5,
						"sales_order": sales_order.name,
						"sales_order_item": sales_order.items[0].name,
					},
					{
						"item_code": item_code,
						"qty": 1,
						"stock_qty": 1,
						"conversion_factor": 1,
						"sales_order": sales_order.name,
						"sales_order_item": sales_order.items[1].name,
					},
				],
			}
		)
		pick_list.set_item_locations()
		pick_list.submit()

		delivery_note = create_delivery_note(pick_list.name)
		pick_list.load_from_db()

		#  pick list stk_qty / dn conversion_factor = dn qty (1/5 = 0.2)
		self.assertEqual(
			pick_list.locations[0].picked_qty,
			delivery_note.items[0].qty * delivery_note.items[0].conversion_factor,
		)
		self.assertEqual(pick_list.locations[1].qty, delivery_note.items[1].qty)
		self.assertEqual(sales_order.items[0].conversion_factor, delivery_note.items[0].conversion_factor)

	def test_delivery_note_from_pick_list_for_internal_customer(self):
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer

		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, qty=2, target=warehouse, basic_rate=100)
		customer = create_internal_customer(represents_company="_Test Company")
		sales_order = make_sales_order(
			customer=customer, item_code=item, warehouse=warehouse, qty=2, rate=100
		)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		delivery_note = create_delivery_note(pick_list.name)

		self.assertEqual(delivery_note.docstatus, 0)
		self.assertRaisesRegex(frappe.ValidationError, "Target Warehouse is mandatory", delivery_note.submit)

	def test_pick_list_grouping_before_print(self):
		def _compare_dicts(a, b):
			"compare dicts but ignore missing keys in `a`"
			for key, value in a.items():
				self.assertEqual(b.get(key), value, msg=f"{key} doesn't match")

		# nothing should be grouped
		pl = frappe.get_doc(
			doctype="Pick List",
			group_same_items=True,
			locations=[
				_dict(item_code="A", warehouse="X", qty=1, picked_qty=2),
				_dict(item_code="B", warehouse="X", qty=1, picked_qty=2),
				_dict(item_code="A", warehouse="Y", qty=1, picked_qty=2),
				_dict(item_code="B", warehouse="Y", qty=1, picked_qty=2),
			],
		)
		pl.before_print()
		self.assertEqual(len(pl.locations), 4)

		# grouping should not happen if group_same_items is False
		pl = frappe.get_doc(
			doctype="Pick List",
			group_same_items=False,
			locations=[
				_dict(item_code="A", warehouse="X", qty=5, picked_qty=1),
				_dict(item_code="B", warehouse="Y", qty=4, picked_qty=2),
				_dict(item_code="A", warehouse="X", qty=3, picked_qty=2),
				_dict(item_code="B", warehouse="Y", qty=2, picked_qty=2),
			],
		)
		pl.before_print()
		self.assertEqual(len(pl.locations), 4)

		# grouping should halve the number of items
		pl.group_same_items = True
		pl.before_print()
		self.assertEqual(len(pl.locations), 2)

		expected_items = [
			_dict(item_code="A", warehouse="X", qty=8, picked_qty=3),
			_dict(item_code="B", warehouse="Y", qty=6, picked_qty=4),
		]
		for expected_item, created_item in zip(expected_items, pl.locations, strict=False):
			_compare_dicts(expected_item, created_item)

	def test_multiple_dn_creation(self):
		sales_order_1 = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": "_Test Customer",
				"company": "_Test Company",
				"items": [
					{
						"item_code": "_Test Item",
						"qty": 1,
						"conversion_factor": 1,
						"delivery_date": frappe.utils.today(),
					}
				],
			}
		).insert()
		sales_order_1.submit()
		sales_order_2 = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": "_Test Customer 1",
				"company": "_Test Company",
				"items": [
					{
						"item_code": "_Test Item 2",
						"qty": 1,
						"conversion_factor": 1,
						"delivery_date": frappe.utils.today(),
					},
				],
			}
		).insert()
		sales_order_2.submit()
		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"items_based_on": "Sales Order",
				"purpose": "Delivery",
				"customer": "_Test Customer",
				"locations": [
					{
						"item_code": "_Test Item",
						"qty": 1,
						"stock_qty": 1,
						"conversion_factor": 1,
						"sales_order": sales_order_1.name,
						"sales_order_item": sales_order_1.items[0].name,
					},
					{
						"item_code": "_Test Item 2",
						"qty": 1,
						"stock_qty": 1,
						"conversion_factor": 1,
						"sales_order": sales_order_2.name,
						"sales_order_item": sales_order_2.items[0].name,
					},
				],
			}
		)
		pick_list.set_item_locations()
		pick_list.submit()
		create_delivery_note(pick_list.name)
		for dn in frappe.get_all(
			"Delivery Note",
			filters={"against_pick_list": pick_list.name, "customer": "_Test Customer"},
			fields=["name"],
		):
			for dn_item in frappe.get_doc("Delivery Note", dn.name).get("items"):
				self.assertEqual(dn_item.item_code, "_Test Item")
				self.assertEqual(dn_item.against_sales_order, sales_order_1.name)
				self.assertEqual(dn_item.against_pick_list, pick_list.name)
				self.assertEqual(dn_item.pick_list_item, pick_list.locations[0].name)

		for dn in frappe.get_all(
			"Delivery Note",
			filters={"against_pick_list": pick_list.name, "customer": "_Test Customer 1"},
			fields=["name"],
		):
			for dn_item in frappe.get_doc("Delivery Note", dn.name).get("items"):
				self.assertEqual(dn_item.item_code, "_Test Item 2")
				self.assertEqual(dn_item.against_sales_order, sales_order_2.name)
				self.assertEqual(dn_item.against_pick_list, pick_list.name)
				self.assertEqual(dn_item.pick_list_item, pick_list.locations[1].name)
		# test DN creation without so
		pick_list_1 = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Delivery",
				"locations": [
					{
						"item_code": "_Test Item",
						"qty": 1,
						"stock_qty": 1,
						"conversion_factor": 1,
					},
					{
						"item_code": "_Test Item 2",
						"qty": 2,
						"stock_qty": 2,
						"conversion_factor": 1,
					},
				],
			}
		)
		pick_list_1.set_item_locations()
		pick_list_1.submit()
		create_delivery_note(pick_list_1.name)
		for dn in frappe.get_all(
			"Delivery Note", filters={"against_pick_list": pick_list_1.name}, fields=["name"]
		):
			for dn_item in frappe.get_doc("Delivery Note", dn.name).get("items"):
				if dn_item.item_code == "_Test Item":
					self.assertEqual(dn_item.qty, 1)
				if dn_item.item_code == "_Test Item 2":
					self.assertEqual(dn_item.qty, 2)

	def test_sales_order_row_cannot_be_picked_beyond_its_qty(self):
		item = make_item(properties={"is_stock_item": 1}).name
		other_item = make_item(properties={"is_stock_item": 1}).name
		for item_code in (item, other_item):
			make_stock_entry(item=item_code, to_warehouse="_Test Warehouse - _TC", qty=30, basic_rate=100)

		sales_order = make_sales_order(
			item_code=item, warehouse="_Test Warehouse - _TC", qty=10, do_not_submit=1
		)
		sales_order.append("items", copy_of_row(sales_order.items[0], item_code=other_item))
		sales_order.submit()

		pick_lists = []
		for _pick in range(2):
			pick_list = create_pick_list(sales_order.name)
			pick_list.locations = [row for row in pick_list.locations if row.item_code == item]
			pick_list.save()
			pick_lists.append(pick_list)

		pick_lists[0].submit()
		self.assertRaises(frappe.ValidationError, pick_lists[1].submit)

	def test_material_request_picked_qty_follows_the_picked_qty(self):
		from erpnext.stock.doctype.material_request.mapper import (
			create_pick_list as create_pick_list_from_request,
		)

		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)
		material_request = frappe.get_doc(
			{
				"doctype": "Material Request",
				"material_request_type": "Material Transfer",
				"company": "_Test Company",
				"schedule_date": frappe.utils.nowdate(),
				"items": [
					{
						"item_code": item,
						"qty": 10,
						"schedule_date": frappe.utils.nowdate(),
						"from_warehouse": "_Test Warehouse - _TC",
						"warehouse": "_Test Warehouse 1 - _TC",
					}
				],
			}
		).insert()
		material_request.submit()

		pick_list = create_pick_list_from_request(material_request.name)
		pick_list.insert()
		pick_list.locations[0].picked_qty = 6
		pick_list.submit()

		self.assertEqual(
			frappe.db.get_value("Material Request Item", material_request.items[0].name, "picked_qty"), 6
		)

	def test_whole_number_uom_moves_past_a_location_too_small_for_one_unit(self):
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 1)
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 12}],
			}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)
		make_stock_entry(item=item, to_warehouse="_Test Warehouse 1 - _TC", qty=36, basic_rate=100)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"locations": [
					{"item_code": item, "qty": 2, "uom": "Box", "conversion_factor": 12, "stock_qty": 24}
				],
			}
		)
		pick_list.set_item_locations()

		self.assertEqual(
			[(row.warehouse, row.qty) for row in pick_list.locations], [("_Test Warehouse 1 - _TC", 2)]
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_cancelling_a_pick_list_cancels_its_open_reservations(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=10, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		pick_list.create_stock_reservation_entries(notify=False)

		pick_list.reload()
		pick_list.cancel()

		self.assertFalse(
			frappe.db.exists(
				"Stock Reservation Entry",
				{"from_voucher_type": "Pick List", "from_voucher_no": pick_list.name, "docstatus": 1},
			)
		)

	def test_delivery_pick_prefers_the_order_warehouse_and_skips_transit(self):
		item = make_item(properties={"is_stock_item": 1}).name
		for warehouse in ("Goods In Transit - _TC", "_Test Warehouse 1 - _TC", "_Test Warehouse - _TC"):
			make_stock_entry(item=item, to_warehouse=warehouse, qty=10, basic_rate=100)

		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=15, rate=100)
		pick_list = create_pick_list(sales_order.name)

		self.assertEqual(
			[(row.warehouse, row.qty) for row in pick_list.locations],
			[("_Test Warehouse - _TC", 10), ("_Test Warehouse 1 - _TC", 5)],
		)

	def test_work_order_pick_leaves_out_the_wip_warehouse(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import (
			create_pick_list as create_pick_list_from_wo,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		root_warehouse = frappe.db.get_value(
			"Warehouse", {"company": "_Test Company", "parent_warehouse": ["IS", "NOT SET"], "is_group": 1}
		)
		wip_warehouse = create_warehouse("_Test Pick List WIP", {"parent_warehouse": root_warehouse})
		raw_material = make_item(properties={"is_stock_item": 1}).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=finished_good, raw_materials=[raw_material], rm_qty=2)
		make_stock_entry(item=raw_material, to_warehouse="_Test Warehouse - _TC", qty=6, basic_rate=100)
		make_stock_entry(item=raw_material, to_warehouse=wip_warehouse, qty=50, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=finished_good,
			bom_no=bom.name,
			qty=5,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse=wip_warehouse,
		)

		pick_list = create_pick_list_from_wo(work_order.name, None, 5)
		self.assertNotIn(wip_warehouse, [row.warehouse for row in pick_list.locations])

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_work_order_pick_uses_serials_reserved_for_it(self):
		pick_list = make_work_order_pick_list_with_reserved_serials()
		sre_name = frappe.db.get_value("Stock Reservation Entry", {"voucher_no": pick_list.work_order})
		reserved_serial_nos = frappe.get_all(
			"Serial and Batch Entry", filters={"parent": sre_name}, pluck="serial_no"
		)

		self.assertEqual(
			sorted(sn for row in pick_list.locations for sn in get_serial_nos(row.serial_no)),
			sorted(
				SerialBatchIdentity("Serial No").get_numbers(
					pick_list.locations[0].item_code, reserved_serial_nos
				)
			),
		)
		pick_list.submit()

		self.assertEqual(pick_list.docstatus, 1)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_stock_entry_from_work_order_pick_list_moves_picked_serials(self):
		pick_list = make_work_order_pick_list_with_reserved_serials()
		pick_list.submit()

		stock_entry = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		stock_entry.submit()

		self.assertEqual(stock_entry.items[0].serial_no, pick_list.locations[0].serial_no)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_next_delivery_from_pick_list_gets_only_undelivered_serial_nos(self):
		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLUND-.#####"}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		picked_serial_nos = get_serial_nos(pick_list.locations[0].serial_no)

		first_delivery = create_delivery_note(pick_list.name)
		first_delivery.items[0].qty = 2
		first_delivery.items[0].serial_no = "\n".join(picked_serial_nos[:2])
		first_delivery.submit()

		second_delivery = create_delivery_note(pick_list.name)
		self.assertEqual(second_delivery.items[0].qty, 1)
		self.assertEqual(get_serial_nos(second_delivery.items[0].serial_no), picked_serial_nos[2:])
		second_delivery.submit()

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_next_delivery_from_pick_list_after_an_unpicked_serial_no_gets_its_pending_qty(self):
		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLUNP-.#####"}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		picked_serial_nos = get_serial_nos(pick_list.locations[0].serial_no)
		unpicked_serial_no = frappe.get_all(
			"Serial No", {"item_code": item, "serial_no": ("not in", picked_serial_nos)}, pluck="serial_no"
		)[0]

		first_delivery = create_delivery_note(pick_list.name)
		first_delivery.items[0].qty = 1
		first_delivery.items[0].serial_no = unpicked_serial_no
		first_delivery.submit()

		second_delivery = create_delivery_note(pick_list.name)
		self.assertEqual(second_delivery.items[0].qty, 2)
		self.assertEqual(get_serial_nos(second_delivery.items[0].serial_no), picked_serial_nos[:2])
		second_delivery.submit()

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_rows_of_the_same_serialized_item_get_the_oldest_serial_nos_in_a_fractional_uom(self):
		frappe.db.set_value("UOM", "Kg", "must_be_whole_number", 0)
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "PLFIFO-.#####",
				"stock_uom": "Kg",
			}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)

		sales_order = make_sales_order(
			item_list=[
				{
					"item_code": item,
					"warehouse": "_Test Warehouse - _TC",
					"qty": qty,
					"rate": 100,
					"uom": "Kg",
				}
				for qty in (1, 2)
			]
		)
		pick_list = create_pick_list(sales_order.name)
		pick_list.save()

		oldest_serial_nos = frappe.get_all(
			"Serial No", filters={"item_code": item}, order_by="serial_no", limit=3, pluck="serial_no"
		)
		self.assertEqual(
			[get_serial_nos(row.serial_no) for row in pick_list.locations],
			[oldest_serial_nos[:1], oldest_serial_nos[1:]],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_pick_leaves_stock_reserved_for_other_orders(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)
		make_stock_entry(item=item, to_warehouse="_Test Warehouse 1 - _TC", qty=10, basic_rate=100)

		reserving_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=8, rate=100)
		reserving_order.create_stock_reservation_entries(notify=False)
		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=5, rate=100)
		pick_list = create_pick_list(sales_order.name)

		self.assertEqual(
			[(row.warehouse, row.qty) for row in pick_list.locations],
			[("_Test Warehouse - _TC", 2), ("_Test Warehouse 1 - _TC", 3)],
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1}
	)
	def test_pick_skips_serial_nos_reserved_for_other_orders(self):
		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLRSN-.#####"}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=3, basic_rate=100)

		reserving_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=2, rate=100)
		reserving_order.create_stock_reservation_entries(notify=False)
		sre_name = frappe.db.get_value("Stock Reservation Entry", {"voucher_no": reserving_order.name})
		reserved_serial_nos = frappe.get_all(
			"Serial and Batch Entry", filters={"parent": sre_name}, pluck="serial_no"
		)
		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=1, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		self.assertNotIn(
			pick_list.locations[0].serial_no,
			SerialBatchIdentity("Serial No").get_numbers(item, reserved_serial_nos),
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1}
	)
	def test_pick_counts_serial_nos_reserved_by_other_pick_list_once(self):
		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLRPL-.#####"}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=3, basic_rate=100)

		reserving_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=2, rate=100)
		reserving_pick_list = create_pick_list(reserving_order.name)
		reserving_pick_list.submit()
		reserving_pick_list.create_stock_reservation_entries(notify=False)
		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=1, rate=100)
		pick_list = create_pick_list(sales_order.name)

		self.assertEqual([row.qty for row in pick_list.locations], [1])

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1}
	)
	def test_pick_keeps_draft_hold_without_serial_nos_when_skipping_reserved(self):
		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLRDH-.#####"}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)

		holding_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=2, rate=100)
		holding_pick_list = create_pick_list(holding_order.name)
		holding_pick_list.pick_manually = 1
		holding_pick_list.locations[0].serial_no = ""
		holding_pick_list.save()
		reserving_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=1, rate=100)
		reserving_order.create_stock_reservation_entries(notify=False)
		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)

		self.assertEqual(sum(row.qty for row in pick_list.locations), 2)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1}
	)
	def test_work_order_pick_skips_serial_nos_reserved_for_other_work_order(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import (
			create_pick_list as create_pick_list_from_wo,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		raw_material = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLRWO-.#####"}
		).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=finished_good, raw_materials=[raw_material], rm_qty=1)
		make_stock_entry(item=raw_material, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)
		work_orders = [
			make_wo_order_test_record(
				production_item=finished_good,
				bom_no=bom.name,
				qty=2,
				reserve_stock=1,
				source_warehouse="_Test Warehouse - _TC",
				wip_warehouse="_Test Warehouse 2 - _TC",
			)
			for _work_order in range(2)
		]
		sre_name = frappe.db.get_value("Stock Reservation Entry", {"voucher_no": work_orders[0].name})
		reserved_serial_nos = frappe.get_all(
			"Serial and Batch Entry", filters={"parent": sre_name}, pluck="serial_no"
		)

		pick_list = create_pick_list_from_wo(work_orders[1].name, None, 2)
		pick_list.save()

		picked_serial_nos = [sn for row in pick_list.locations for sn in get_serial_nos(row.serial_no)]
		self.assertEqual(len(picked_serial_nos), 2)
		self.assertFalse(
			set(picked_serial_nos)
			& set(SerialBatchIdentity("Serial No").get_numbers(raw_material, reserved_serial_nos))
		)

	def test_delivery_note_maps_only_the_selected_pick_list_rows(self):
		items = [make_item(properties={"is_stock_item": 1}).name for _item in range(2)]
		for item in items:
			make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)

		sales_order = make_sales_order(
			item_code=items[0], warehouse="_Test Warehouse - _TC", qty=5, do_not_submit=1
		)
		sales_order.append("items", copy_of_row(sales_order.items[0], item_code=items[1]))
		sales_order.submit()
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		selected_row = next(row.name for row in pick_list.locations if row.item_code == items[0])
		delivery_note = frappe.new_doc("Delivery Note")
		delivery_note.update({"company": "_Test Company", "customer": sales_order.customer})
		delivery_note = create_dn_for_pick_lists(
			pick_list.name,
			delivery_note.as_dict(),
			{"customer": sales_order.customer, "filtered_children": [selected_row]},
		)

		self.assertEqual([row.item_code for row in delivery_note.items], [items[0]])

	def test_bundle_picked_qty_uses_order_row_version(self):
		from erpnext.selling.doctype.product_bundle.product_bundle import (
			get_active_product_bundle,
			make_new_version,
		)

		warehouse = "_Test Warehouse - _TC"
		bundle, _components = create_product_bundle([2], warehouse=warehouse)  # v1: 2 per bundle
		v1 = get_active_product_bundle(bundle)

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3)  # 6 components
		self.assertEqual(sales_order.items[0].product_bundle, v1)

		# a new version with a larger component qty becomes the active one
		v2 = make_new_version(v1)
		v2.items[0].qty = 4
		v2.insert()
		v2.submit()
		self.assertNotEqual(get_active_product_bundle(bundle), v1)

		pick_list = create_pick_list(sales_order.name)
		for row in pick_list.locations:
			row.picked_qty = row.qty
		pick_list.submit()

		# 6 picked / 2 (the version the order was placed with) = 3 bundles, not 6/4
		self.assertEqual(frappe.db.get_value("Sales Order Item", sales_order.items[0].name, "picked_qty"), 3)

	def test_bundle_picked_qty_converts_component_uom(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(
			properties={"stock_uom": "Nos", "uoms": [{"uom": "Box", "conversion_factor": 12}]}
		).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=50, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		bundle_doc.append("items", {"item_code": component, "qty": 1, "uom": "Box"})  # 1 Box = 12 Nos
		bundle_doc.insert()
		bundle_doc.submit()

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=1)  # 12 Nos
		pick_list = create_pick_list(sales_order.name)
		for row in pick_list.locations:
			row.picked_qty = row.qty
		pick_list.submit()

		# 12 Nos picked / 12 (1 Box in stock units) = 1 bundle, not 12
		self.assertEqual(frappe.db.get_value("Sales Order Item", sales_order.items[0].name, "picked_qty"), 1)

	def test_bundle_sold_in_non_stock_uom_picks_component_stock_qty(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=20, rate=100)
		bundle = make_item(
			properties={"is_stock_item": 0, "uoms": [{"uom": "Box", "conversion_factor": 2}]}
		).name
		make_product_bundle(bundle, [component])

		sales_order = make_sales_order(
			item_code=bundle, warehouse=warehouse, qty=3, uom="Box", do_not_save=True
		)
		sales_order.items[0].conversion_factor = 2
		sales_order.submit()  # 6 Nos of the component

		pick_list = create_pick_list(sales_order.name)
		pick_list.save()

		self.assertEqual(pick_list.locations[0].qty, 6)
		self.assertEqual(pick_list.locations[0].stock_qty, 6)

	def test_bundle_sold_in_non_stock_uom_is_delivered_in_order_uom(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=20, rate=100)
		bundle = make_item(
			properties={"is_stock_item": 0, "uoms": [{"uom": "Box", "conversion_factor": 2}]}
		).name
		make_product_bundle(bundle, [component])

		sales_order = make_sales_order(
			item_code=bundle, warehouse=warehouse, qty=3, uom="Box", do_not_save=True
		)
		sales_order.items[0].conversion_factor = 2
		sales_order.submit()

		pick_list = create_pick_list(sales_order.name)
		pick_list.locations[0].picked_qty = 6
		pick_list.submit()
		delivery_note = create_delivery_note(pick_list.name)

		self.assertEqual(delivery_note.items[0].qty, 3)
		self.assertEqual(delivery_note.packed_items[0].qty, 6)

	def test_no_delivery_note_when_less_than_one_bundle_is_picked(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=20, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component], qty=2)

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3)
		pick_list = create_pick_list(sales_order.name)
		pick_list.locations[0].picked_qty = 1
		pick_list.submit()

		delivery_notes = frappe.db.count("Delivery Note")
		self.assertRaises(frappe.ValidationError, create_delivery_note, pick_list.name)
		self.assertEqual(frappe.db.count("Delivery Note"), delivery_notes)

	def test_bundle_delivery_keeps_order_qty_after_component_uom_change(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(
			properties={"stock_uom": "Nos", "uoms": [{"uom": "Box", "conversion_factor": 10}]}
		)
		make_stock_entry(item=component.name, to_warehouse=warehouse, qty=100, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		bundle_doc.append("items", {"item_code": component.name, "qty": 1, "uom": "Box"})
		bundle_doc.insert()
		bundle_doc.submit()

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=2)  # 20 Nos
		next(row for row in component.uoms if row.uom == "Box").conversion_factor = 12
		component.save()

		pick_list = create_pick_list(sales_order.name)
		for row in pick_list.locations:
			row.picked_qty = row.qty
		pick_list.submit()

		self.assertEqual(frappe.db.get_value("Sales Order Item", sales_order.items[0].name, "picked_qty"), 2)

		delivery_note = frappe.get_doc(create_delivery_note(pick_list.name))
		self.assertEqual(delivery_note.items[0].qty, 2)
		self.assertEqual(delivery_note.packed_items[0].qty, 20)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_bundle_delivery_from_pick_list_keeps_the_picked_batch(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PLBB-.#####",
			}
		).name
		stock_entry = make_stock_entry(item=component, to_warehouse=warehouse, qty=5, rate=100)
		make_stock_entry(item=component, to_warehouse=warehouse, qty=10, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=4)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		delivery_note = create_delivery_note(pick_list.name)
		delivery_note.submit()

		batch_no = get_batch_from_bundle(stock_entry.items[0].serial_and_batch_bundle)
		self.assertEqual(
			get_batches_from_bundle(delivery_note.packed_items[0].serial_and_batch_bundle), {batch_no: -4}
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_bundle_delivery_from_pick_list_keeps_the_picked_serial_nos(self):
		component, pick_list = self.make_serialized_bundle_pick_list()
		self.assert_delivers_picked_serial_nos(component, pick_list)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_bundle_delivery_from_pick_list_keeps_manually_picked_serial_nos(self):
		component, pick_list = self.make_serialized_bundle_pick_list()
		serial_nos = frappe.get_all(
			"Serial No", {"item_code": component}, pluck="serial_no", order_by="serial_no"
		)
		pick_list.pick_manually = 1
		pick_list.locations[0].serial_no = "\n".join(serial_nos[3:])
		pick_list.locations[0].serial_and_batch_bundle = None
		self.assert_delivers_picked_serial_nos(component, pick_list)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_bundle_invoice_from_pick_list_keeps_the_picked_warehouse_and_serial_nos(self):
		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLBSI-.#####"}
		).name
		make_stock_entry(item=component, to_warehouse="_Test Warehouse 1 - _TC", qty=2, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])

		sales_order = make_sales_order(item_code=bundle, warehouse="_Test Warehouse - _TC", qty=2)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		sales_invoice = create_delivery(pick_list.name, target="Sales Invoice")
		sales_invoice.save()

		packed_item = sales_invoice.packed_items[0]
		self.assertEqual(packed_item.warehouse, "_Test Warehouse 1 - _TC")
		self.assertEqual(packed_item.serial_no, pick_list.locations[0].serial_no)

	def make_serialized_bundle_pick_list(self):
		"""Draft Pick List for a bundle of 2 serialized components, with 5 in stock."""
		warehouse = "_Test Warehouse - _TC"
		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLBS-.#####"}
		).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=5, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component], qty=2)

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=1)
		return component, create_pick_list(sales_order.name)

	def assert_delivers_picked_serial_nos(self, component, pick_list):
		pick_list.submit()
		delivery_note = create_delivery_note(pick_list.name)
		delivery_note.submit()

		delivered_serial_nos = SerialBatchIdentity("Serial No").get_numbers(
			component, get_serial_nos_from_bundle(delivery_note.packed_items[0].serial_and_batch_bundle)
		)
		self.assertEqual(
			sorted(delivered_serial_nos), sorted(get_serial_nos(pick_list.locations[0].serial_no))
		)

	def test_bundle_with_repeated_component_is_picked_per_packed_row(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=100, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		bundle_doc.append("items", {"item_code": component, "qty": 1})
		bundle_doc.append("items", {"item_code": component, "qty": 2})
		bundle_doc.insert()
		bundle_doc.submit()

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3)  # 3 and 6
		pick_list = create_pick_list(sales_order.name)
		self.assertEqual(sorted(row.qty for row in pick_list.locations), [3, 6])
		for row in pick_list.locations:
			row.picked_qty = row.qty
		pick_list.submit()

		self.assertEqual(frappe.db.get_value("Sales Order Item", sales_order.items[0].name, "picked_qty"), 3)

		delivery_note = frappe.get_doc(create_delivery_note(pick_list.name))
		self.assertEqual(delivery_note.items[0].qty, 3)

	def test_bundle_with_repeated_component_keeps_undelivered_bundles_pending(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=100, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		bundle_doc.append("items", {"item_code": component, "qty": 1})
		bundle_doc.append("items", {"item_code": component, "qty": 2})
		bundle_doc.insert()
		bundle_doc.submit()

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3)
		pick_list = create_pick_list(sales_order.name)
		for row in pick_list.locations:
			row.picked_qty = row.qty
		pick_list.submit()

		delivery_note = frappe.get_doc(create_delivery_note(pick_list.name))
		delivery_note.items[0].qty = 1
		delivery_note.submit()

		pick_list.reload()
		delivery_note = frappe.get_doc(create_delivery_note(pick_list.name))
		self.assertEqual(delivery_note.items[0].qty, 2)
		self.assertEqual([row.qty for row in delivery_note.packed_items], [2, 4])

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_serialized_bundle_is_delivered_partly_from_pick_list(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLPSB-.#####"}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		make_stock_entry(item=component, to_warehouse=warehouse, qty=5, basic_rate=100)

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		picked_serial_nos = get_serial_nos(pick_list.locations[0].serial_no)

		first_delivery = create_delivery_note(pick_list.name)
		first_delivery.items[0].qty = 2
		first_delivery.packed_items[0].qty = 2
		first_delivery.packed_items[0].serial_no = "\n".join(picked_serial_nos[:2])
		first_delivery.save()
		self.assertEqual(get_serial_nos(first_delivery.packed_items[0].serial_no), picked_serial_nos[:2])
		first_delivery.submit()

		pick_list.reload()
		self.assertEqual(pick_list.locations[0].delivered_qty, 2)

		second_delivery = create_delivery_note(pick_list.name)
		self.assertEqual(second_delivery.items[0].qty, 1)
		self.assertEqual(get_serial_nos(second_delivery.packed_items[0].serial_no), picked_serial_nos[2:])
		second_delivery.submit()

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_lowered_bundle_qty_keeps_as_many_picked_serial_nos(self):
		pick_list = make_serialized_bundle_pick_list()
		picked_serial_nos = get_serial_nos(pick_list.locations[0].serial_no)

		delivery = create_delivery_note(pick_list.name)
		delivery.items[0].qty = 1
		delivery.save()

		self.assertEqual(get_serial_nos(delivery.packed_items[0].serial_no), picked_serial_nos[:1])
		delivery.submit()

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_raised_bundle_qty_tops_up_picked_serial_nos(self):
		pick_list = make_serialized_bundle_pick_list()
		picked_serial_nos = get_serial_nos(pick_list.locations[0].serial_no)

		delivery = create_delivery_note(pick_list.name)
		delivery.items[0].qty = 1
		delivery.save()
		delivery.items[0].qty = 4
		delivery.save()

		self.assertEqual(get_serial_nos(delivery.packed_items[0].serial_no), picked_serial_nos)
		delivery.submit()

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_next_bundle_delivery_takes_the_component_warehouse_not_delivered_yet(self):
		pick_list, _first_delivery, other_location = deliver_bundle_from_first_of_two_warehouses()

		second_delivery = create_delivery_note(pick_list.name)
		self.assertEqual(second_delivery.packed_items[0].warehouse, other_location.warehouse)
		self.assertEqual(second_delivery.packed_items[0].serial_no, other_location.serial_no)
		second_delivery.submit()

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_draft_bundle_delivery_keeps_its_warehouse_after_earlier_delivery_is_cancelled(self):
		pick_list, first_delivery, other_location = deliver_bundle_from_first_of_two_warehouses()
		second_delivery = create_delivery_note(pick_list.name)
		second_delivery.save()

		first_delivery.cancel()
		second_delivery.reload()
		second_delivery.save()

		self.assertEqual(second_delivery.packed_items[0].warehouse, other_location.warehouse)
		self.assertEqual(second_delivery.packed_items[0].serial_no, other_location.serial_no)
		second_delivery.submit()

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "enable_stock_reservation": 1, "allow_partial_reservation": 1},
	)
	def test_draft_bundle_delivery_keeps_its_warehouse_when_order_reserves_stock(self):
		pick_list, first_delivery, other_location = deliver_bundle_from_first_of_two_warehouses(
			reserve_stock=1
		)
		second_delivery = create_delivery_note(pick_list.name)
		second_delivery.save()

		first_delivery.cancel()
		second_delivery.reload()
		second_delivery.save()

		self.assertEqual(second_delivery.packed_items[0].warehouse, other_location.warehouse)
		second_delivery.submit()

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_bundle_is_delivered_from_each_warehouse_it_is_picked_from(self):
		pick_list = pick_bundle_from_two_warehouses()

		delivery_note = create_delivery_note(pick_list.name)
		self.assertEqual(get_packed_locations(delivery_note), get_packed_locations(pick_list, "locations"))
		delivery_note.submit()

		pick_list.reload()
		self.assertEqual(pick_list.per_delivered, 100)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_split_bundle_delivery_takes_batch_qty_of_each_packed_row(self):
		from erpnext.stock.get_item_details import get_batch_qty_taken_by_rows

		component, pick_list = pick_batch_bundle_from_two_warehouses("PLSBQ-.#####")
		delivery_note = create_delivery_note(pick_list.name)
		delivery_note.save()

		self.assertEqual(len(delivery_note.packed_items), 2)
		for row in delivery_note.packed_items:
			self.assertEqual(
				get_batch_qty_taken_by_rows(delivery_note, component, row.warehouse), [(row.batch_no, 2)]
			)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_split_bundle_delivery_takes_batch_qty_of_a_location_the_re_pack_adds(self):
		from erpnext.stock.get_item_details import get_batch_qty_taken_by_rows

		component, pick_list = pick_batch_bundle_from_two_warehouses("PLRPA-.#####")
		delivery_note = create_delivery_note(pick_list.name)
		delivery_note.items[0].qty = 2
		delivery_note.save()
		kept_warehouse = delivery_note.packed_items[0].warehouse
		dropped = next(row for row in pick_list.locations if row.warehouse != kept_warehouse)

		# unsaved: the re-pack packs the dropped location again
		delivery_note.items[0].qty = 4
		self.assertEqual(
			get_batch_qty_taken_by_rows(delivery_note, component, dropped.warehouse), [(dropped.batch_no, 2)]
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_split_bundle_delivery_releases_serial_nos_the_re_pack_trims(self):
		from erpnext.stock.get_item_details import get_used_serial_nos

		delivery_note = create_delivery_note(pick_bundle_from_two_warehouses().name)
		delivery_note.save()

		# unsaved: a lower bundle qty trims a packed row's serial nos
		delivery_note.items[0].qty = 3
		used_serial_nos = get_used_serial_nos(delivery_note)
		delivery_note.save()

		self.assertEqual(len(used_serial_nos), 3)
		self.assertEqual(used_serial_nos, get_used_serial_nos(delivery_note, "packed_items"))

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_split_bundle_delivery_keeps_edited_serial_nos_on_save(self):
		pick_list = pick_bundle_from_two_warehouses()
		picked_serial_nos = [
			number for row in pick_list.locations for number in get_serial_nos(row.serial_no)
		]
		unpicked = frappe.db.get_value(
			"Serial No",
			{"item_code": pick_list.locations[0].item_code, "serial_no": ("not in", picked_serial_nos)},
			["serial_no", "warehouse"],
			as_dict=True,
		)

		delivery_note = create_delivery_note(pick_list.name)
		packed_item = next(row for row in delivery_note.packed_items if row.warehouse == unpicked.warehouse)
		serial_nos = get_serial_nos(packed_item.serial_no)
		packed_item.serial_no = "\n".join([*serial_nos[1:], unpicked.serial_no])
		delivery_note.save()

		self.assertEqual(len(delivery_note.packed_items), 2)
		self.assertIn(unpicked.serial_no, get_serial_nos(packed_item.serial_no))
		delivery_note.submit()

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_split_bundle_delivery_is_returned_to_each_warehouse(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		delivery_note = create_delivery_note(pick_bundle_from_two_warehouses().name)
		delivery_note.submit()

		sales_return = make_sales_return(delivery_note.name)
		sales_return.save()
		self.assertEqual(
			[(row.warehouse, -row.qty, row.serial_no) for row in sales_return.packed_items],
			[(row.warehouse, row.qty, row.serial_no) for row in delivery_note.packed_items],
		)
		sales_return.submit()

	def test_repost_keeps_the_rate_of_a_split_bundle_row_in_another_warehouse(self):
		from frappe.utils import add_days, nowdate

		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost_entries

		warehouse, other_warehouse = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
		posting_date = add_days(nowdate(), -5)
		delivery_note = deliver_bundle_from_two_warehouses_at_two_rates(posting_date)

		# a backdated receipt reposts only the first warehouse
		make_stock_entry(
			item=delivery_note.packed_items[0].item_code,
			to_warehouse=warehouse,
			qty=5,
			basic_rate=150,
			posting_date=add_days(posting_date, -1),
		)
		repost_entries()

		rates = frappe.get_all(
			"Packed Item", {"parent": delivery_note.name}, ["warehouse", "incoming_rate"], as_list=True
		)
		self.assertEqual(sorted(rates), [(warehouse, 150), (other_warehouse, 200)])

	def test_partial_return_of_split_bundle_delivery_fills_each_delivered_row(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		delivery_note = deliver_bundle_from_two_warehouses_at_two_rates()
		first_return = make_sales_return(delivery_note.name)
		first_return.items[0].qty = -1
		first_return.submit()
		self.assertEqual(sorted(row.qty for row in first_return.packed_items), [-1, 0])

		second_return = make_sales_return(delivery_note.name)
		second_return.submit()
		returned = {}
		for row in first_return.packed_items + second_return.packed_items:
			returned[row.warehouse] = returned.get(row.warehouse, 0) - row.qty
		self.assertEqual(returned, {row.warehouse: row.qty for row in delivery_note.packed_items})

	def test_split_bundle_return_takes_back_each_row_at_its_delivered_rate(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		sales_return = make_sales_return(deliver_bundle_from_two_warehouses_at_two_rates().name)
		sales_return.submit()

		rates = frappe.get_all(
			"Stock Ledger Entry",
			{"voucher_no": sales_return.name},
			["warehouse", "incoming_rate"],
			as_list=True,
		)
		self.assertEqual(sorted(rates), [("_Test Warehouse - _TC", 100), ("_Test Warehouse 1 - _TC", 200)])

	def test_repost_keeps_the_value_of_a_split_bundle_return_to_one_warehouse(self):
		from frappe.utils import add_days, nowdate

		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost_entries

		return_warehouse = "_Test Warehouse 2 - _TC"
		frappe.db.set_value(
			"Company", "_Test Company", "default_warehouse_for_sales_return", return_warehouse
		)
		posting_date = add_days(nowdate(), -5)
		delivery_note = deliver_bundle_from_two_warehouses_at_two_rates(posting_date)
		sales_return = make_sales_return(delivery_note.name)
		sales_return.submit()

		# a backdated receipt into the return warehouse reposts the return
		make_stock_entry(
			item=delivery_note.packed_items[0].item_code,
			to_warehouse=return_warehouse,
			qty=1,
			basic_rate=50,
			posting_date=add_days(posting_date, -1),
		)
		repost_entries()
		values = frappe.get_all(
			"Stock Ledger Entry", {"voucher_no": sales_return.name}, pluck="stock_value_difference"
		)
		self.assertEqual(sum(values), 2 * 100 + 2 * 200)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_two_return_rows_of_a_split_bundle_take_back_different_delivered_rows(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		delivery_note = deliver_bundle_from_two_warehouses_at_two_rates()
		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].qty = -2
		sales_return.append("items", sales_return.items[0].as_dict(no_default_fields=True))
		sales_return.submit()

		returned = sorted(row.return_against_packed_item for row in sales_return.packed_items if row.qty)
		self.assertEqual(returned, sorted(row.name for row in delivery_note.packed_items))

	def test_split_bundle_return_takes_back_a_batch_at_each_delivered_row_rate(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PLSBR-.#####",
			}
		).name
		receipt = make_stock_entry(
			item=component, to_warehouse="_Test Warehouse - _TC", qty=1, basic_rate=100
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		make_stock_entry(
			item=component, to_warehouse="_Test Warehouse 1 - _TC", qty=2, basic_rate=200, batch_no=batch_no
		)
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		sales_order = make_sales_order(item_code=bundle, warehouse="_Test Warehouse - _TC", qty=3, rate=500)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		delivery_note = create_delivery_note(pick_list.name)
		delivery_note.submit()

		sales_return = make_sales_return(delivery_note.name)
		sales_return.submit()

		values = frappe.get_all(
			"Stock Ledger Entry", {"voucher_no": sales_return.name}, pluck="stock_value_difference"
		)
		self.assertEqual(sum(values), 1 * 100 + 2 * 200)

	def test_partial_return_of_repeated_bundle_component_takes_back_each_occurrence(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.delivery_note.test_delivery_note import (
			create_delivery_note as make_delivery_note,
		)

		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse="_Test Warehouse - _TC", qty=8, basic_rate=100)
		bundle = make_bundle_with_repeated_component(component)
		delivery_note = make_delivery_note(item_code=bundle, warehouse="_Test Warehouse - _TC", qty=2)

		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].qty = -1
		sales_return.submit()
		self.assertEqual([row.qty for row in sales_return.packed_items], [-3, -1])

	def test_partial_return_of_repeated_component_split_across_warehouses(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse="_Test Warehouse - _TC", qty=4, basic_rate=100)
		make_stock_entry(item=component, to_warehouse="_Test Warehouse 1 - _TC", qty=4, basic_rate=100)
		bundle = make_bundle_with_repeated_component(component)

		sales_order = make_sales_order(item_code=bundle, warehouse="_Test Warehouse - _TC", qty=2)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		delivery_note = create_delivery_note(pick_list.name)
		delivery_note.submit()

		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].qty = -1
		sales_return.submit()

		order_rows = {row.name: row.sales_order_packed_item for row in delivery_note.packed_items}
		returned_qty = {row.name: 0 for row in sales_order.packed_items}
		for row in sales_return.packed_items:
			returned_qty[order_rows[row.return_against_packed_item]] += row.qty
		self.assertEqual(list(returned_qty.values()), [-3, -1])

	def test_split_rows_of_repeated_component_pair_with_their_order_row(self):
		from erpnext.stock.doctype.packed_item.packed_item import get_order_packed_item_pairs

		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse="_Test Warehouse - _TC", qty=2, basic_rate=100)
		make_stock_entry(item=component, to_warehouse="_Test Warehouse 1 - _TC", qty=2, basic_rate=100)
		bundle = make_bundle_with_repeated_component(component)

		sales_order = make_sales_order(item_code=bundle, warehouse="_Test Warehouse - _TC", qty=1)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		delivery_note = create_delivery_note(pick_list.name)
		self.assertEqual(len(delivery_note.packed_items), 3)
		self.assertEqual(
			[so_packed_item.name for _, so_packed_item in get_order_packed_item_pairs(delivery_note)],
			[row.sales_order_packed_item for row in delivery_note.packed_items],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_bundle_delivered_with_unpicked_serial_no_counts_on_pick_list(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLUSB-.#####"}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		make_stock_entry(item=component, to_warehouse=warehouse, qty=5, basic_rate=100)

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		picked_serial_nos = get_serial_nos(pick_list.locations[0].serial_no)
		unpicked_serial_no = frappe.db.get_value(
			"Serial No", {"item_code": component, "serial_no": ("not in", picked_serial_nos)}, "serial_no"
		)

		delivery_note = create_delivery_note(pick_list.name)
		delivery_note.items[0].qty = 1
		delivery_note.packed_items[0].qty = 1
		delivery_note.packed_items[0].serial_no = unpicked_serial_no
		delivery_note.save()
		delivery_note.submit()

		pick_list.reload()
		self.assertEqual(pick_list.locations[0].delivered_qty, 1)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_bundle_with_repeated_serial_component_delivers_serials_per_packed_row(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLRPT-.#####"}
		).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=10, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		bundle_doc.append("items", {"item_code": component, "qty": 1})
		bundle_doc.append("items", {"item_code": component, "qty": 2})
		bundle_doc.insert()
		bundle_doc.submit()

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=1)
		pick_list = create_pick_list(sales_order.name)
		for row in pick_list.locations:
			row.picked_qty = row.qty
		pick_list.submit()

		delivery_note = frappe.get_doc(create_delivery_note(pick_list.name))
		self.assertEqual(
			[row.serial_no for row in delivery_note.packed_items],
			[row.serial_no for row in pick_list.locations],
		)
		delivery_note.submit()

	def test_next_pick_list_picks_what_is_left_on_each_bundle_component(self):
		warehouse = "_Test Warehouse - _TC"
		bundle, (component_a, component_b) = create_product_bundle([1, 2])
		make_stock_entry(item=component_a, to_warehouse=warehouse, qty=100, rate=100)
		make_stock_entry(item=component_b, to_warehouse=warehouse, qty=3, rate=100)

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3)
		pick_list = create_pick_list(sales_order.name)
		for row in pick_list.locations:
			row.picked_qty = row.qty
		pick_list.submit()  # 3 A and 3 B: 1 bundle

		make_stock_entry(item=component_b, to_warehouse=warehouse, qty=10, rate=100)
		pick_list = create_pick_list(sales_order.name)

		self.assertEqual([(row.item_code, row.qty) for row in pick_list.locations], [(component_b, 3)])

	def test_pick_list_picks_bundle_components_for_order_in_other_uom(self):
		warehouse = "_Test Warehouse - _TC"
		bundle, (component,) = create_product_bundle([1])
		bundle_item = frappe.get_doc("Item", bundle)
		bundle_item.append("uoms", {"uom": "_Test UOM 1", "conversion_factor": 2})
		bundle_item.save()
		make_stock_entry(item=component, to_warehouse=warehouse, qty=20, rate=100)

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3, uom="_Test UOM 1")
		self.assertEqual(sales_order.packed_items[0].qty, 6)
		pick_list = create_pick_list(sales_order.name)
		pick_list.save()

		self.assertEqual(
			[(row.qty, row.stock_qty, row.conversion_factor) for row in pick_list.locations], [(6, 6, 1)]
		)
		pick_list.submit()
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order.name, "per_picked"), 100)

	def test_bundle_picked_qty_counts_components_picked_across_pick_lists(self):
		warehouse = "_Test Warehouse - _TC"
		bundle, (component_a, component_b) = create_product_bundle(quantities=[1, 2])
		make_stock_entry(item=component_a, to_warehouse=warehouse, qty=3, rate=100)
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3)

		def pick():
			pick_list = create_pick_list(sales_order.name)
			for row in pick_list.locations:
				row.picked_qty = row.qty
			pick_list.submit()
			return frappe.db.get_value("Sales Order Item", sales_order.items[0].name, "picked_qty")

		self.assertEqual(pick(), 0)  # no B picked yet
		make_stock_entry(item=component_b, to_warehouse=warehouse, qty=6, rate=100)
		self.assertEqual(pick(), 3)

	def test_delivery_from_a_pick_list_skips_bundles_it_does_not_complete(self):
		warehouse = "_Test Warehouse - _TC"
		bundle, (component_a, component_b) = create_product_bundle(quantities=[1, 2])
		make_stock_entry(item=component_a, to_warehouse=warehouse, qty=3, rate=100)
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3)

		def pick():
			pick_list = create_pick_list(sales_order.name)
			for row in pick_list.locations:
				row.picked_qty = row.qty
			pick_list.submit()
			return pick_list

		pick()  # picks only A
		make_stock_entry(item=component_b, to_warehouse=warehouse, qty=6, rate=100)
		pick_list = pick()  # picks only B

		self.assertRaises(frappe.ValidationError, create_delivery_note, pick_list.name)

	def test_bundle_picked_qty_skips_non_stock_and_pools_repeated_components(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(properties={"is_stock_item": 1}).name
		service = make_item(properties={"is_stock_item": 0}).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=3, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		product_bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		for item_code, qty in [(component, 1), (component, 2), (service, 1)]:
			product_bundle.append("items", {"item_code": item_code, "qty": qty})
		product_bundle.insert()
		product_bundle.submit()
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3)

		pick_list = create_pick_list(sales_order.name)
		for row in pick_list.locations:
			row.picked_qty = row.qty
		pick_list.submit()

		# 3 picked of the 3 per bundle, the service is not picked
		self.assertEqual(frappe.db.get_value("Sales Order Item", sales_order.items[0].name, "picked_qty"), 1)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 3})
	def test_bundle_picked_qty_counts_component_qty_a_delivery_packs(self):
		cases = (
			(62.5, 3, [0.125], 2),
			(62.8, 3, [0.125], 1),
			(62.2, 3, [0.124], 2),
			(0.1, 14, [0.001], 14),
			(0.8, 2, [0.002, 0.002, 0.001], 1),
		)
		for grams, order_qty, picked_qty, bundles in cases:
			with self.subTest(grams=grams, picked_qty=picked_qty):
				sales_order_item = self.pick_rounded_bundle_component(grams, order_qty, picked_qty)
				self.assertEqual(
					frappe.db.get_value("Sales Order Item", sales_order_item, "picked_qty"), bundles
				)

	def pick_rounded_bundle_component(self, grams, order_qty, picked_qty):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(
			properties={"stock_uom": "Kg", "uoms": [{"uom": "Gram", "conversion_factor": 0.001}]}
		).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=10, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		for _ in picked_qty:
			bundle_doc.append("items", {"item_code": component, "qty": grams, "uom": "Gram"})
		bundle_doc.insert()
		bundle_doc.submit()

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=order_qty)
		pick_list = create_pick_list(sales_order.name)
		for location, qty in zip(pick_list.locations, picked_qty, strict=True):
			location.picked_qty = qty
		pick_list.submit()
		return sales_order.items[0].name

	def test_pick_list_skips_closed_bundle_rows(self):
		from erpnext.controllers.item_close import update_closed_status

		warehouse = "_Test Warehouse - _TC"
		bundle, _components = create_product_bundle([2], warehouse=warehouse)
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3)

		# closing the bundle row drops its components from the pick list too
		update_closed_status("Sales Order", sales_order.name, [sales_order.items[0].name], 1)

		pick_list = create_pick_list(sales_order.name)
		self.assertEqual(pick_list.locations, [])

	def test_closed_sales_order_releases_the_stock_its_pick_list_holds(self):
		from erpnext.controllers.item_close import update_closed_status
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		other_item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=20, basic_rate=100)
		make_stock_entry(item=other_item, to_warehouse=warehouse, qty=5, basic_rate=100)
		row_closed = make_sales_order(
			item_list=[
				{"item_code": item, "warehouse": warehouse, "qty": 10, "rate": 100},
				{"item_code": other_item, "warehouse": warehouse, "qty": 5, "rate": 100},
			]
		)
		order_closed = make_sales_order(item_code=item, warehouse=warehouse, qty=10, rate=100)
		for sales_order in (row_closed, order_closed):
			create_pick_list(sales_order.name).submit()

		update_closed_status("Sales Order", row_closed.name, [row_closed.items[0].name], 1)
		self.assertNotEqual(frappe.db.get_value("Sales Order", row_closed.name, "status"), "Closed")
		self.assertEqual(sum(row.holding_qty for row in get_pick_list_holders([other_item])), 5)
		order_closed.reload()
		order_closed.update_status("Closed")

		self.assertEqual(get_pick_list_holders([item]), [])
		new_order = make_sales_order(item_code=item, warehouse=warehouse, qty=20, rate=100)
		self.assertEqual([row.qty for row in create_pick_list(new_order.name).locations], [20])

		# reopening holds the stock again
		update_closed_status("Sales Order", row_closed.name, [row_closed.items[0].name], 0)
		order_closed.reload()
		order_closed.update_status("Draft")
		self.assertEqual(sum(row.holding_qty for row in get_pick_list_holders([item])), 20)

	def test_settled_material_request_releases_the_stock_its_pick_list_holds(self):
		from erpnext.stock.doctype.material_request.mapper import (
			create_pick_list as create_pick_list_from_request,
		)
		from erpnext.stock.doctype.material_request.mapper import (
			make_stock_entry as make_stock_entry_from_request,
		)
		from erpnext.stock.doctype.material_request.test_material_request import make_material_request
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=40, basic_rate=100)
		stopped_request, transferred_request = (
			make_material_request(
				material_request_type="Material Transfer",
				item_code=item,
				qty=20,
				uom="Nos",
				from_warehouse=warehouse,
				warehouse="_Test Warehouse 1 - _TC",
			)
			for _ in range(2)
		)
		for request in (stopped_request, transferred_request):
			create_pick_list_from_request(request.name).insert().submit()
		self.assertEqual(sum(row.holding_qty for row in get_pick_list_holders([item])), 40)

		stopped_request.reload()
		stopped_request.update_status("Stopped")
		self.assertEqual(sum(row.holding_qty for row in get_pick_list_holders([item])), 20)

		# a transfer made without the pick list settles the request too
		make_stock_entry_from_request(transferred_request.name).insert().submit()
		self.assertEqual(get_pick_list_holders([item]), [])
		new_order = make_sales_order(item_code=item, warehouse=warehouse, qty=20, rate=100)
		self.assertEqual([row.qty for row in create_pick_list(new_order.name).locations], [20])

		# unstopping holds the stock again
		stopped_request.reload()
		stopped_request.update_status("Submitted")
		self.assertEqual(sum(row.holding_qty for row in get_pick_list_holders([item])), 20)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_bundle_row_with_reserved_components_cannot_close(self):
		from erpnext.controllers.item_close import update_closed_status

		warehouse = "_Test Warehouse - _TC"
		bundle, _components = create_product_bundle([2], warehouse=warehouse)
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=2)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		pick_list.create_stock_reservation_entries(notify=False)

		with self.assertRaisesRegex(frappe.ValidationError, "Unreserve it before closing the row"):
			update_closed_status("Sales Order", sales_order.name, [sales_order.items[0].name], 1)

	def test_delivery_note_leaves_out_unselected_bundles_and_rows_without_order(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		other_item = make_item(properties={"is_stock_item": 1}).name
		for item_code in (item, other_item):
			make_stock_entry(item=item_code, to_warehouse=warehouse, qty=5, basic_rate=100)
		bundle, _components = create_product_bundle([1, 1], warehouse=warehouse)

		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=2, do_not_submit=1)
		sales_order.append("items", copy_of_row(sales_order.items[0], item_code=bundle))
		sales_order.submit()
		pick_list = create_pick_list(sales_order.name)
		pick_list.append("locations", {"item_code": other_item, "warehouse": warehouse, "qty": 1})
		pick_list.save()
		pick_list.submit()

		selected_row = next(row.name for row in pick_list.locations if row.item_code == item)
		delivery_note = frappe.new_doc("Delivery Note")
		delivery_note.update({"company": "_Test Company", "customer": sales_order.customer})
		delivery_note = create_dn_for_pick_lists(
			pick_list.name, delivery_note.as_dict(), {"filtered_children": [selected_row]}
		)

		self.assertEqual([row.item_code for row in delivery_note.items], [item])

	def test_pick_list_stops_holding_rows_delivered_without_it(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=20, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=5, rate=100)
		create_pick_list(sales_order.name).submit()
		make_delivery_note(sales_order.name).submit()

		next_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=20, rate=100)
		pick_list = create_pick_list(next_order.name)

		self.assertEqual(sum(row.stock_qty for row in pick_list.locations), 15)

	def test_pick_list_holds_only_what_a_partly_delivered_order_row_still_needs(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		warehouse, other_warehouse = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=20, basic_rate=100)
		make_stock_entry(item=item, to_warehouse=other_warehouse, qty=20, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=30, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		self.assertEqual(len(pick_list.locations), 2)

		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.items[0].qty = 20
		delivery_note.submit()

		# the order row needs 10 more, shared by both picked rows
		self.assertEqual(sum(row.holding_qty for row in get_pick_list_holders([item])), 10)
		next_order = make_sales_order(item_code=item, warehouse=warehouse, qty=20, rate=100)
		self.assertEqual(sum(row.stock_qty for row in create_pick_list(next_order.name).locations), 10)

	def test_pick_made_after_a_partial_delivery_keeps_its_hold(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=40, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=30, rate=100)
		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.items[0].qty = 20
		delivery_note.submit()

		create_pick_list(sales_order.name).submit()
		self.assertEqual(sum(row.holding_qty for row in get_pick_list_holders([item])), 10)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_partly_delivered_order_row_keeps_the_hold_on_the_batch_still_in_stock(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PL-HOLD-BATCH-.####",
			}
		).name
		batch_a, batch_b = (
			get_batch_from_bundle(
				make_stock_entry(item=item, to_warehouse=warehouse, qty=20, basic_rate=100)
				.items[0]
				.serial_and_batch_bundle
			)
			for _ in range(2)
		)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=30, rate=100)
		create_pick_list(sales_order.name).submit()

		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.items[0].update({"qty": 20, "batch_no": batch_b, "use_serial_batch_fields": 1})
		delivery_note.submit()

		holds = {row.batch_no: row.holding_qty for row in get_pick_list_holders([item])}
		self.assertEqual((holds.get(batch_a), holds.get(batch_b)), (10, 0))

	def test_partly_delivered_order_row_keeps_the_hold_where_its_stock_still_is(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		warehouse, other_warehouse = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item=item, to_warehouse=other_warehouse, qty=20, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=30, rate=100)

		def deliver(qty, from_warehouse):
			delivery_note = make_delivery_note(sales_order.name)
			delivery_note.items[0].update({"qty": qty, "warehouse": from_warehouse})
			delivery_note.submit()

		# delivered before and after the pick, from different warehouses
		deliver(10, other_warehouse)
		create_pick_list(sales_order.name).submit()
		deliver(5, warehouse)

		holds = {row.warehouse: row.holding_qty for row in get_pick_list_holders([item])}
		self.assertEqual((holds[warehouse], holds[other_warehouse]), (5, 10))

	def test_picks_of_one_order_row_share_the_stock_left_at_a_warehouse(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		warehouse, other_warehouse = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=20, basic_rate=100)
		make_stock_entry(item=item, to_warehouse=other_warehouse, qty=20, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=30, rate=100)
		first_pick = create_pick_list(sales_order.name)
		first_pick.locations = first_pick.locations[:1]
		first_pick.locations[0].update({"qty": 10, "stock_qty": 10})
		first_pick.submit()
		second_pick = create_pick_list(sales_order.name)
		second_pick.submit()
		self.assertEqual([row.warehouse for row in second_pick.locations], [warehouse, other_warehouse])

		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.items[0].qty = 15
		delivery_note.submit()

		# both picks hold stock in the first warehouse, which has only 5 left
		holds = {}
		for row in get_pick_list_holders([item]):
			holds[row.warehouse] = holds.get(row.warehouse, 0) + row.holding_qty
		self.assertEqual((holds[warehouse], holds[other_warehouse]), (5, 10))

	def test_reduced_hold_leaves_the_stock_another_order_holds(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		warehouse, other_warehouse = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item=item, to_warehouse=other_warehouse, qty=10, basic_rate=100)
		first_order = make_sales_order(item_code=item, warehouse=warehouse, qty=20, rate=100)
		first_pick = create_pick_list(first_order.name)
		first_pick.submit()
		make_stock_entry(item=item, to_warehouse=warehouse, qty=10, basic_rate=100)
		second_order = make_sales_order(item_code=item, warehouse=warehouse, qty=10, rate=100)
		second_pick = create_pick_list(second_order.name)
		second_pick.submit()

		delivery_note = make_delivery_note(first_order.name)
		delivery_note.items[0].qty = 10
		delivery_note.submit()

		# the second order still holds the 10 left in the first warehouse, so the first keeps the other one
		holds = {
			row.pick_list: (row.warehouse, row.holding_qty)
			for row in get_pick_list_holders([item])
			if row.holding_qty
		}
		self.assertEqual(holds, {first_pick.name: (other_warehouse, 10), second_pick.name: (warehouse, 10)})

	@ERPNextTestSuite.change_settings("Stock Settings", {"over_picking_allowance": 50})
	def test_over_picked_qty_stays_held(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=15, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=10, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.locations[0].update({"qty": 15, "stock_qty": 15})
		pick_list.submit()
		self.assertEqual(sum(row.holding_qty for row in get_pick_list_holders([item])), 15)

		# the allowance stays a share of the ordered qty after a direct delivery: 6 pending + 5
		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.items[0].qty = 4
		delivery_note.submit()
		self.assertEqual(sum(row.holding_qty for row in get_pick_list_holders([item])), 11)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_reduced_hold_keeps_its_picked_serials_away_from_other_picks(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
			get_serial_numbers_from_bundle,
		)

		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PL-HOLD-SN-.####"}
		).name
		stock_entry = make_stock_entry(item=item, to_warehouse=warehouse, qty=50, basic_rate=100)
		serial_nos = get_serial_numbers_from_bundle(stock_entry.items[0].serial_and_batch_bundle)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=30, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		picked = set(get_serial_nos(pick_list.locations[0].serial_no))
		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.items[0].update(
			{
				"qty": 20,
				"serial_no": "\n".join([sn for sn in serial_nos if sn not in picked][:20]),
				"use_serial_batch_fields": 1,
			}
		)
		delivery_note.submit()

		# the first pick list still delivers its picked serials, so no other pick may take them
		next_order = make_sales_order(item_code=item, warehouse=warehouse, qty=20, rate=100)
		next_pick = create_pick_list(next_order.name)
		self.assertFalse(picked & {sn for row in next_pick.locations for sn in get_serial_nos(row.serial_no)})

	def test_order_partly_delivered_without_a_pick_list_is_not_over_picked(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=20, basic_rate=100)
		bundle, _components = create_product_bundle([2, 1], warehouse=warehouse)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=10, rate=100, do_not_submit=1)
		sales_order.append("items", copy_of_row(sales_order.items[0], item_code=bundle, qty=3))
		sales_order.submit()

		# 4 of the item and 1 bundle go out without a pick list
		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.items[0].qty = 4
		delivery_note.items[1].qty = 1
		delivery_note.submit()

		pick_list = create_pick_list(sales_order.name)
		self.assertEqual([row.stock_qty for row in pick_list.locations], [6, 4, 2])
		pick_list.submit()

		self.assertEqual(create_pick_list(sales_order.name).locations, [])

	def test_repeated_bundle_component_is_not_picked_again_after_a_partial_delivery(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		warehouse = "_Test Warehouse - _TC"
		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=60, basic_rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		product_bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		for qty in (1, 2):
			product_bundle.append("items", {"item_code": component, "qty": qty})
		product_bundle.insert().submit()

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		# the delivered 3 components all land on the first pick list row
		delivery_note = create_delivery_note(pick_list.name)
		delivery_note.items[0].qty = 1
		delivery_note.submit()

		self.assertEqual(create_pick_list(sales_order.name).locations, [])

		# a row picked short gets the rest, not the other row of the same component
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.locations[0].qty = pick_list.locations[0].stock_qty = 1
		pick_list.submit()

		pick_list = create_pick_list(sales_order.name)
		self.assertEqual(
			[(row.product_bundle_item, row.qty) for row in pick_list.locations],
			[(sales_order.packed_items[0].name, 2)],
		)
		pick_list.submit()

		# a bundle delivered without a pick list leaves each row its own share to pick
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3, rate=100)
		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.items[0].qty = 1
		delivery_note.submit()

		self.assertEqual([row.qty for row in create_pick_list(sales_order.name).locations], [2, 4])

		# one bundle from a pick list short on the first row, then one without it:
		# the second row's 4 picked units cover the 3 left
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.locations[0].qty = pick_list.locations[0].stock_qty = 1
		pick_list.submit()
		for delivery_note in (create_delivery_note(pick_list.name), make_delivery_note(sales_order.name)):
			delivery_note.items[0].qty = 1
			delivery_note.submit()

		self.assertEqual(create_pick_list(sales_order.name).locations, [])

		# a bundle from a pick list short on the second row: its 3 components all land on the first row,
		# so the second row's 2 picked units stay with it and each row gets 2 more
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.locations[1].qty = pick_list.locations[1].stock_qty = 2
		pick_list.submit()
		create_delivery_note(pick_list.name).submit()

		self.assertEqual(
			[(row.product_bundle_item, row.qty) for row in create_pick_list(sales_order.name).locations],
			[(sales_order.packed_items[0].name, 2), (sales_order.packed_items[1].name, 2)],
		)

	def test_repeated_bundle_component_picked_on_one_row_then_delivered_both_ways(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		warehouse = "_Test Warehouse - _TC"
		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=20, basic_rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		product_bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		for _row in range(2):
			product_bundle.append("items", {"item_code": component, "qty": 1})
		product_bundle.insert().submit()

		# 2 picked on the first row only, one bundle delivered from the pick list and one without it
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=4, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.locations = pick_list.locations[:1]
		pick_list.locations[0].qty = pick_list.locations[0].stock_qty = 2
		pick_list.submit()
		for delivery_note in (create_delivery_note(pick_list.name), make_delivery_note(sales_order.name)):
			delivery_note.items[0].qty = 1
			delivery_note.submit()

		self.assertEqual(sum(row.qty for row in create_pick_list(sales_order.name).locations), 4)

		# 4 picked on the first row: its 2 picked units left cover the first row, 2 more for the second
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=4, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.locations = pick_list.locations[:1]
		pick_list.submit()
		for delivery_note in (create_delivery_note(pick_list.name), make_delivery_note(sales_order.name)):
			delivery_note.items[0].qty = 1
			delivery_note.submit()

		self.assertEqual(sum(row.qty for row in create_pick_list(sales_order.name).locations), 2)

	@ERPNextTestSuite.change_settings("Stock Settings", {"over_delivery_receipt_allowance": 100})
	def test_repeated_bundle_component_delivered_beyond_its_pick_leaves_whole_qty_to_pick(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=20, basic_rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		product_bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		for _row in range(2):
			product_bundle.append("items", {"item_code": component, "qty": 1})
		product_bundle.insert().submit()

		# 1 and 2 picked, 2 bundles delivered from the pick list: the first row's extra unit was not picked
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=4, rate=100)
		pick_list = create_pick_list(sales_order.name)
		for location, qty in zip(pick_list.locations, (1, 2), strict=True):
			location.qty = location.stock_qty = qty
		pick_list.submit()
		delivery_note = create_delivery_note(pick_list.name)
		delivery_note.items[0].qty = 2
		delivery_note.submit()

		self.assertEqual(
			[(row.product_bundle_item, row.qty) for row in create_pick_list(sales_order.name).locations],
			[(sales_order.packed_items[0].name, 2), (sales_order.packed_items[1].name, 2)],
		)

	def test_short_pick_in_a_larger_uom_leaves_whole_stock_units_to_pick(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Hand", "conversion_factor": 6}],
			}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)
		sales_order = make_sales_order(
			item_code=item, warehouse="_Test Warehouse - _TC", qty=1, rate=100, do_not_submit=1
		)
		sales_order.items[0].update({"uom": "Hand", "conversion_factor": 6})
		sales_order.submit()

		pick_list = create_pick_list(sales_order.name)
		pick_list.locations[0].update({"qty": 5 / 6, "stock_qty": 5})
		pick_list.submit()

		# the 1 Nos left is 0.1666 Hand, which rounded in Hand is not a whole Nos
		pick_list = create_pick_list(sales_order.name)
		self.assertEqual(pick_list.locations[0].stock_qty, 1)
		pick_list.submit()

	def test_orders_with_different_discounts_get_their_own_delivery_note(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)
		first_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=2, rate=1000)
		second_order = make_sales_order(
			item_code=item, warehouse="_Test Warehouse - _TC", qty=3, rate=1000, do_not_submit=1
		)
		second_order.additional_discount_percentage = 10
		second_order.submit()

		pick_list = create_pick_list(first_order.name)
		pick_list = create_pick_list(second_order.name, pick_list)
		pick_list.submit()
		create_delivery_note(pick_list.name)

		delivery_notes = frappe.get_all(
			"Delivery Note Item",
			filters={"against_pick_list": pick_list.name},
			pluck="parent",
			distinct=True,
		)
		self.assertEqual(
			sorted(frappe.db.get_value("Delivery Note", name, "grand_total") for name in delivery_notes),
			[2000, 2700],
		)

	def test_orders_with_different_taxes_or_terms_get_their_own_delivery_note(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)

		orders = []
		for update in ({}, {"terms": "Deliver before noon"}, {"tax_rate": 10}):
			order = make_sales_order(
				item_code=item, warehouse="_Test Warehouse - _TC", qty=1, rate=1000, do_not_submit=1
			)
			order.terms = update.get("terms")
			if update.get("tax_rate"):
				order.append(
					"taxes",
					{
						"charge_type": "On Net Total",
						"account_head": "_Test Account Service Tax - _TC",
						"cost_center": "_Test Cost Center - _TC",
						"description": "Service Tax",
						"rate": update["tax_rate"],
					},
				)
			order.submit()
			orders.append(order)

		pick_list = create_pick_list(orders[0].name)
		for order in orders[1:]:
			pick_list = create_pick_list(order.name, pick_list)
		pick_list.submit()
		create_delivery_note(pick_list.name)

		delivery_notes = frappe.get_all(
			"Delivery Note Item",
			filters={"against_pick_list": pick_list.name},
			pluck="parent",
			distinct=True,
		)
		self.assertEqual(len(delivery_notes), 3)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_batch_pick_counts_unreserved_rows_after_partial_delivery(self):
		from erpnext.stock.doctype.pick_list.mapper import create_delivery_note

		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		batch = frappe.get_doc({"doctype": "Batch", "item": item, "batch_id": f"{item}-P1"}).insert()
		make_stock_entry(
			item=item,
			to_warehouse="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			batch_no=batch.name,
			use_serial_batch_fields=1,
		)
		sales_order = make_sales_order(
			item_code=item, warehouse="_Test Warehouse - _TC", qty=4, rate=100, do_not_submit=1
		)
		sales_order.append("items", copy_of_row(sales_order.items[0]))
		sales_order.submit()
		reserving_pick = create_pick_list(sales_order.name)
		reserving_pick.submit()
		reserving_pick.create_stock_reservation_entries(notify=False)
		frappe.get_doc(
			"Stock Reservation Entry",
			{"from_voucher_no": reserving_pick.name, "voucher_detail_no": sales_order.items[1].name},
		).cancel()
		delivery_note = create_delivery_note(reserving_pick.name)
		delivery_note.items = [
			row for row in delivery_note.items if row.so_detail == sales_order.items[0].name
		]
		delivery_note.items[0].qty = 2
		delivery_note.submit()

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"pick_manually": 1,
				"locations": [
					{
						"item_code": item,
						"warehouse": "_Test Warehouse - _TC",
						"qty": 3,
						"picked_qty": 3,
						"batch_no": batch.name,
						"use_serial_batch_fields": 1,
					}
				],
			}
		)

		self.assertRaises(frappe.ValidationError, pick_list.insert)

	def test_discounted_orders_with_different_tax_rows_get_their_own_delivery_note(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)

		orders = []
		for tax_rate in (0, 10):
			order = make_sales_order(
				item_code=item, warehouse="_Test Warehouse - _TC", qty=1, rate=1000, do_not_submit=1
			)
			order.discount_amount = 50
			if tax_rate:
				order.append(
					"taxes",
					{
						"charge_type": "On Net Total",
						"account_head": "_Test Account Service Tax - _TC",
						"cost_center": "_Test Cost Center - _TC",
						"description": "Service Tax",
						"rate": tax_rate,
					},
				)
			order.save()
			order.submit()
			orders.append(order)

		pick_list = create_pick_list(orders[0].name)
		pick_list = create_pick_list(orders[1].name, pick_list)
		pick_list.submit()
		create_delivery_note(pick_list.name)

		delivery_notes = frappe.get_all(
			"Delivery Note Item",
			filters={"against_pick_list": pick_list.name},
			pluck="parent",
			distinct=True,
		)
		self.assertEqual(len(delivery_notes), 2)

	def test_row_stock_qty_is_derived_on_the_server(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 12}],
			}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=24, basic_rate=100)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"pick_manually": 1,
				"locations": [
					{
						"item_code": item,
						"qty": 2,
						"uom": "Box",
						"conversion_factor": 1,
						"warehouse": "_Test Warehouse - _TC",
					}
				],
			}
		).insert()
		pick_list.submit()

		row = pick_list.locations[0]
		self.assertEqual((row.conversion_factor, row.stock_qty, row.picked_qty), (12, 24, 24))

	def test_sales_order_pick_list_keeps_the_ordered_conversion_factor(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			}
		)
		make_stock_entry(item=item.name, to_warehouse="_Test Warehouse - _TC", qty=100, basic_rate=100)
		sales_order = make_sales_order(
			item_code=item.name, qty=2, uom="Box", warehouse="_Test Warehouse - _TC"
		)

		next(row for row in item.uoms if row.uom == "Box").conversion_factor = 12
		item.save()

		pick_list = create_pick_list(sales_order.name)
		pick_list.save()
		pick_list.submit()

		row = pick_list.locations[0]
		self.assertEqual((row.conversion_factor, row.stock_qty, row.picked_qty), (10, 20, 20))

	def test_draft_pick_list_loads_with_the_ordered_conversion_factor(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			}
		)
		make_stock_entry(item=item.name, to_warehouse="_Test Warehouse - _TC", qty=100, basic_rate=100)
		sales_order = make_sales_order(
			item_code=item.name, qty=2, uom="Box", warehouse="_Test Warehouse - _TC"
		)

		next(row for row in item.uoms if row.uom == "Box").conversion_factor = 12
		item.save()

		pick_list = create_pick_list(sales_order.name)
		pick_list.save()
		pick_list = frappe.get_doc("Pick List", pick_list.name)
		pick_list.run_method("onload")

		self.assertEqual(pick_list.locations[0].conversion_factor, 10)

	def test_manual_pick_of_an_expired_batch_is_refused_before_picked_qty_is_set(self):
		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		batch = frappe.get_doc(
			{
				"doctype": "Batch",
				"item": item,
				"batch_id": f"{item}-EXP",
				"expiry_date": frappe.utils.add_days(frappe.utils.nowdate(), -1),
			}
		).insert()
		make_stock_entry(
			item=item,
			to_warehouse="_Test Warehouse - _TC",
			qty=5,
			basic_rate=100,
			batch_no=batch.name,
			posting_date=frappe.utils.add_days(frappe.utils.nowdate(), -5),
			use_serial_batch_fields=1,
		)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"pick_manually": 1,
				"locations": [
					{
						"item_code": item,
						"qty": 2,
						"warehouse": "_Test Warehouse - _TC",
						"batch_no": batch.name,
						"use_serial_batch_fields": 1,
					}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, pick_list.insert)

	def test_manual_pick_checks_stock_across_rows_and_open_pick_lists(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)

		def make_manual_pick_list(*row_qtys):
			return frappe.get_doc(
				{
					"doctype": "Pick List",
					"company": "_Test Company",
					"purpose": "Material Transfer",
					"pick_manually": 1,
					"locations": [
						{
							"item_code": item,
							"warehouse": "_Test Warehouse - _TC",
							"qty": qty,
							"picked_qty": qty,
						}
						for qty in row_qtys
					],
				}
			)

		self.assertRaises(frappe.ValidationError, make_manual_pick_list(8, 8).insert)
		make_manual_pick_list(8).insert().submit()
		self.assertRaises(frappe.ValidationError, make_manual_pick_list(8).insert)

	def test_submit_derives_stock_qty_from_unsaved_changes(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 12}],
			}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=36, basic_rate=100)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"pick_manually": 1,
				"locations": [
					{"item_code": item, "qty": 1, "uom": "Box", "warehouse": "_Test Warehouse - _TC"}
				],
			}
		).insert()
		pick_list.locations[0].qty = 2
		pick_list.submit()

		row = pick_list.locations[0]
		self.assertEqual((row.stock_qty, row.picked_qty), (24, 24))

	def test_manual_rows_without_picked_qty_are_checked_on_submit(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"pick_manually": 1,
				"locations": [
					{"item_code": item, "warehouse": "_Test Warehouse - _TC", "qty": 8} for _row in range(2)
				],
			}
		).insert()

		self.assertRaises(frappe.ValidationError, pick_list.submit)

	def test_manual_batch_pick_checks_other_open_pick_lists(self):
		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		batch = frappe.get_doc({"doctype": "Batch", "item": item, "batch_id": f"{item}-B1"}).insert()
		make_stock_entry(
			item=item,
			to_warehouse="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			batch_no=batch.name,
			use_serial_batch_fields=1,
		)

		def make_batch_pick_list():
			return frappe.get_doc(
				{
					"doctype": "Pick List",
					"company": "_Test Company",
					"purpose": "Material Transfer",
					"pick_manually": 1,
					"locations": [
						{
							"item_code": item,
							"warehouse": "_Test Warehouse - _TC",
							"qty": 8,
							"picked_qty": 8,
							"batch_no": batch.name,
							"use_serial_batch_fields": 1,
						}
					],
				}
			)

		make_batch_pick_list().insert().submit()
		self.assertRaises(frappe.ValidationError, make_batch_pick_list().insert)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_batch_pick_does_not_count_reserved_pick_twice(self):
		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		batch = frappe.get_doc({"doctype": "Batch", "item": item, "batch_id": f"{item}-R1"}).insert()
		make_stock_entry(
			item=item,
			to_warehouse="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			batch_no=batch.name,
			use_serial_batch_fields=1,
		)
		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=4, rate=100)
		reserving_pick = create_pick_list(sales_order.name)
		reserving_pick.submit()
		reserving_pick.create_stock_reservation_entries(notify=False)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"pick_manually": 1,
				"locations": [
					{
						"item_code": item,
						"warehouse": "_Test Warehouse - _TC",
						"qty": 3,
						"picked_qty": 3,
						"batch_no": batch.name,
						"use_serial_batch_fields": 1,
					}
				],
			}
		).insert()
		pick_list.submit()

		self.assertEqual(pick_list.docstatus, 1)

	def test_grouped_print_keeps_different_uoms_apart(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 12}],
			}
		).name
		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"group_same_items": 1,
				"locations": [
					{
						"item_code": item,
						"warehouse": "_Test Warehouse - _TC",
						"qty": 1,
						"uom": "Box",
						"stock_qty": 12,
						"picked_qty": 12,
					},
					{
						"item_code": item,
						"warehouse": "_Test Warehouse - _TC",
						"qty": 5,
						"uom": "Nos",
						"stock_qty": 5,
						"picked_qty": 5,
					},
					{
						"item_code": item,
						"warehouse": "_Test Warehouse - _TC",
						"qty": 3,
						"uom": "Nos",
						"stock_qty": 3,
						"picked_qty": 3,
					},
				],
			}
		)
		pick_list.group_similar_items()

		self.assertEqual(
			[(row.uom, row.qty, row.stock_qty) for row in pick_list.locations],
			[("Box", 1, 12), ("Nos", 8, 8)],
		)

	def test_stock_entry_cannot_transfer_more_than_picked_or_from_elsewhere(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)
		make_stock_entry(item=item, to_warehouse="_Test Warehouse 1 - _TC", qty=10, basic_rate=100)
		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"pick_manually": 1,
				"locations": [
					{"item_code": item, "warehouse": "_Test Warehouse - _TC", "qty": 5, "picked_qty": 5}
				],
			}
		).insert()
		pick_list.submit()

		for field, value in (("qty", 8), ("s_warehouse", "_Test Warehouse 1 - _TC")):
			stock_entry = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
			stock_entry.items[0].t_warehouse = "_Test Warehouse 2 - _TC"
			stock_entry.items[0].set(field, value)
			self.assertRaises(frappe.ValidationError, stock_entry.insert)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"transfer_extra_materials_percentage": 50})
	def test_stock_entry_against_work_order_pick_list_honours_transfer_allowance(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import (
			create_pick_list as create_pick_list_from_work_order,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		raw_material = make_item(properties={"is_stock_item": 1}).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=finished_good, raw_materials=[raw_material], rm_qty=1)
		make_stock_entry(item=raw_material, to_warehouse="_Test Warehouse - _TC", qty=50, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=finished_good,
			bom_no=bom.name,
			qty=50,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="_Test Warehouse 1 - _TC",
		)
		pick_list = create_pick_list_from_work_order(work_order.name, None, 10)
		pick_list.submit()

		stock_entry = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		stock_entry.items[0].qty = 15
		stock_entry.insert()

		stock_entry = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		stock_entry.items[0].qty = 16
		self.assertRaisesRegex(frappe.ValidationError, "more than the 15.0 allowed", stock_entry.insert)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"transfer_extra_materials_percentage": 50})
	def test_over_transferred_row_keeps_pick_list_open_for_pending_rows(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import (
			create_pick_list as create_pick_list_from_work_order,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		over_transferred = make_item(properties={"is_stock_item": 1}).name
		pending = make_item(properties={"is_stock_item": 1}).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=finished_good, raw_materials=[over_transferred, pending], rm_qty=1)
		for item in (over_transferred, pending):
			make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=20, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=finished_good,
			bom_no=bom.name,
			qty=20,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="_Test Warehouse 1 - _TC",
		)
		pick_list = create_pick_list_from_work_order(work_order.name, None, 10)
		pick_list.submit()

		stock_entry = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		for row in stock_entry.items:
			row.qty = 15 if row.item_code == over_transferred else 5
		stock_entry.submit()

		pick_list.reload()
		self.assertEqual(pick_list.status, "Partially Transferred")
		holds = {row.item_code: row.holding_qty for row in get_pick_list_holders([over_transferred, pending])}
		self.assertEqual(holds, {over_transferred: 0, pending: 5})

	def test_delivery_note_and_sales_invoice_both_count_as_delivered(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse="_Test Warehouse - _TC", qty=10, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		delivery_note = create_delivery_note(pick_list.name)
		delivery_note.items[0].qty = 4
		delivery_note.submit()
		create_delivery(pick_list.name, target="Sales Invoice").submit()

		pick_list.reload()
		self.assertEqual((pick_list.locations[0].delivered_qty, pick_list.status), (10, "Completed"))

	def test_delivery_from_pick_list_refuses_another_item(self):
		warehouse = "_Test Warehouse - _TC"
		picked_item = make_item(properties={"is_stock_item": 1}).name
		other_item = make_item(properties={"is_stock_item": 1}).name
		for item in (picked_item, other_item):
			make_stock_entry(item=item, to_warehouse=warehouse, qty=10, basic_rate=100)
		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"customer": "_Test Customer",
				"purpose": "Delivery",
				"locations": [
					{
						"item_code": picked_item,
						"qty": 10,
						"stock_qty": 10,
						"picked_qty": 10,
						"conversion_factor": 1,
						"warehouse": warehouse,
					}
				],
			}
		).submit()

		for target in ("Delivery Note", "Sales Invoice"):
			target_doc = frappe.new_doc(target, company="_Test Company", currency="INR")
			delivery = create_delivery(pick_list.name, target_doc=target_doc, target=target)
			delivery.items[0].update({"item_code": other_item, "item_name": other_item})
			self.assertRaisesRegex(frappe.ValidationError, "is not the item", delivery.save)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_sales_invoice_from_pick_list_copies_old_batch_serial_fields(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			f"_Test PLSI Old Fields {frappe.generate_hash(length=8)}",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"has_serial_no": 1,
				"batch_number_series": f"PLSI-OLD-B-{frappe.generate_hash(length=6)}-.#####",
				"serial_no_series": f"PLSI-OLD-S-{frappe.generate_hash(length=6)}-.#####",
			},
		).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=2, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=2, rate=100)

		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		pick_list_item = pick_list.locations[0]

		self.assertTrue(pick_list_item.use_serial_batch_fields)
		self.assertTrue(pick_list_item.batch_no)
		self.assertTrue(pick_list_item.serial_no)

		sales_invoice = create_delivery(pick_list.name, target="Sales Invoice")
		sales_invoice_item = sales_invoice.items[0]

		self.assertEqual(sales_invoice.update_stock, 1)
		self.assertEqual(sales_invoice_item.against_pick_list, pick_list.name)
		self.assertEqual(sales_invoice_item.pick_list_item, pick_list_item.name)
		self.assertEqual(sales_invoice_item.use_serial_batch_fields, 1)
		self.assertEqual(sales_invoice_item.batch_no, pick_list_item.batch_no)
		self.assertEqual(
			set(sales_invoice_item.serial_no.split("\n")), set(pick_list_item.serial_no.split("\n"))
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_sales_invoice_from_pick_list_copies_serial_and_batch_bundle(self):
		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 0)

		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			f"_Test PLSI Bundle {frappe.generate_hash(length=8)}",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"has_serial_no": 1,
				"batch_number_series": f"PLSI-BND-B-{frappe.generate_hash(length=6)}-.#####",
				"serial_no_series": f"PLSI-BND-S-{frappe.generate_hash(length=6)}-.#####",
			},
		).name

		stock_entry = make_stock_entry(item=item, to_warehouse=warehouse, qty=2, basic_rate=100)
		batch_no = get_batch_from_bundle(stock_entry.items[0].serial_and_batch_bundle)
		serial_nos = get_serial_nos_from_bundle(stock_entry.items[0].serial_and_batch_bundle)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=2, rate=100)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"customer": "_Test Customer",
				"items_based_on": "Sales Order",
				"purpose": "Delivery",
				"pick_manually": 1,
				"locations": [
					{
						"item_code": item,
						"warehouse": warehouse,
						"qty": 2,
						"stock_qty": 2,
						"picked_qty": 2,
						"conversion_factor": 1,
						"sales_order": sales_order.name,
						"sales_order_item": sales_order.items[0].name,
						"use_serial_batch_fields": 0,
					}
				],
			}
		).insert()

		from erpnext.stock.serial_batch_bundle import SerialBatchCreation

		pick_list.locations[0].serial_and_batch_bundle = (
			SerialBatchCreation(
				{
					"item_code": item,
					"warehouse": warehouse,
					"voucher_type": "Pick List",
					"voucher_no": pick_list.name,
					"voucher_detail_no": pick_list.locations[0].name,
					"qty": -2,
					"batches": frappe._dict({batch_no: 2}),
					"serial_nos": serial_nos,
					"type_of_transaction": "Outward",
					"company": "_Test Company",
					"do_not_submit": True,
				}
			)
			.make_serial_and_batch_bundle()
			.name
		)
		pick_list.locations[0].db_set(
			{
				"use_serial_batch_fields": 0,
				"batch_no": None,
				"serial_no": None,
				"serial_and_batch_bundle": pick_list.locations[0].serial_and_batch_bundle,
			}
		)
		pick_list.reload()
		pick_list_item = pick_list.locations[0]

		self.assertFalse(pick_list_item.use_serial_batch_fields)
		self.assertTrue(pick_list_item.serial_and_batch_bundle)

		sales_invoice = create_delivery(pick_list.name, target="Sales Invoice")
		sales_invoice_item = sales_invoice.items[0]

		self.assertEqual(sales_invoice_item.against_pick_list, pick_list.name)
		self.assertEqual(sales_invoice_item.pick_list_item, pick_list_item.name)
		self.assertFalse(sales_invoice_item.use_serial_batch_fields)
		self.assertTrue(sales_invoice_item.serial_and_batch_bundle)
		self.assertNotEqual(
			sales_invoice_item.serial_and_batch_bundle, pick_list_item.serial_and_batch_bundle
		)
		self.assertEqual(
			get_batch_from_bundle(sales_invoice_item.serial_and_batch_bundle),
			get_batch_from_bundle(pick_list_item.serial_and_batch_bundle),
		)
		self.assertEqual(
			set(get_serial_nos_from_bundle(sales_invoice_item.serial_and_batch_bundle)),
			set(get_serial_nos_from_bundle(pick_list_item.serial_and_batch_bundle)),
		)

	def test_sales_invoice_from_sales_order_pick_list_updates_sales_order(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item().name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=5, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=5, rate=100)

		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		sales_invoice = create_delivery(pick_list.name, target="Sales Invoice")
		sales_invoice_item = sales_invoice.items[0]

		self.assertEqual(sales_invoice_item.sales_order, sales_order.name)
		self.assertEqual(sales_invoice_item.so_detail, sales_order.items[0].name)
		self.assertEqual(sales_invoice_item.against_pick_list, pick_list.name)
		self.assertEqual(sales_invoice_item.pick_list_item, pick_list.locations[0].name)

		sales_invoice.submit()
		pick_list.reload()
		sales_order.reload()

		self.assertEqual(pick_list.locations[0].delivered_qty, pick_list.locations[0].picked_qty)
		self.assertEqual(pick_list.per_delivered, 100)
		self.assertEqual(pick_list.delivery_status, "Fully Delivered")
		self.assertEqual(pick_list.status, "Completed")

		self.assertEqual(sales_order.items[0].picked_qty, 5)
		self.assertEqual(sales_order.items[0].delivered_qty, 5)
		self.assertEqual(sales_order.per_delivered, 100)
		self.assertEqual(sales_order.delivery_status, "Fully Delivered")
		self.assertEqual(sales_order.per_billed, 100)
		self.assertEqual(sales_order.billing_status, "Fully Billed")
		self.assertEqual(sales_order.status, "Completed")

	def test_sales_invoice_against_pick_list_requires_update_stock(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item().name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=5, basic_rate=100)
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=5, rate=100)

		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		sales_invoice = create_delivery(pick_list.name, target="Sales Invoice")
		sales_invoice.update_stock = 0

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Update Stock.*Pick List",
			sales_invoice.save,
		)

	def test_picklist_reserved_qty_validation(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		warehouse = "_Test Warehouse - _TC"
		test_stock_item = "_Test Stock Item"

		# Ensure stock item exists
		if not frappe.db.exists("Item", test_stock_item):
			create_item(
				item_code=test_stock_item,
				is_stock_item=1,
			)

		# Add initial stock qty
		make_stock_entry(item_code=test_stock_item, to_warehouse=warehouse, qty=15)

		# Create SO for 10 qty
		sales_order_1 = make_sales_order(item_code=test_stock_item, warehouse=warehouse, qty=10)

		# Create and Submit picklist for SO
		picklist_1 = create_pick_list(sales_order_1.name)
		picklist_1.submit()

		# Create DN for 5 qty
		dn = create_delivery_note(picklist_1.name)
		dn.items[0].qty = 5
		dn.save()
		dn.submit()

		# Verify partly delivered state
		picklist_1.reload()
		self.assertEqual(picklist_1.status, "Partly Delivered")

		# Create another SO (10 qty)
		sales_order_2 = make_sales_order(item_code=test_stock_item, warehouse=warehouse, qty=10)

		# Expected pick qty = 5
		picklist_2 = create_pick_list(sales_order_2.name)
		self.assertEqual(picklist_2.locations[0].qty, 5)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_short_picked_serial_row_needs_only_the_picked_serial_nos(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLSP-.#####"}
		).name
		make_stock_entry(item_code=item, target=warehouse, qty=5, basic_rate=100)
		so = make_sales_order(item_code=item, warehouse=warehouse, qty=2)

		pl = create_pick_list(so.name)
		pl.save()
		pl.locations[0].picked_qty = 1
		self.assertRaises(frappe.ValidationError, pl.submit)

		pl.reload()
		pl.locations[0].picked_qty = 1
		pl.locations[0].serial_no = get_serial_nos(pl.locations[0].serial_no)[0]
		pl.submit()
		self.assertEqual(len(get_serial_nos_from_bundle(pl.locations[0].serial_and_batch_bundle)), 1)

		dn = create_delivery_note(pl.name)
		dn.submit()
		self.assertEqual(dn.items[0].qty, 1)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_short_picked_batch_row_bundle_holds_the_picked_qty(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PLSB-.#####",
			}
		).name
		make_stock_entry(item_code=item, target=warehouse, qty=5, basic_rate=100)
		so = make_sales_order(item_code=item, warehouse=warehouse, qty=4)

		pl = create_pick_list(so.name)
		pl.save()
		pl.locations[0].picked_qty = 2
		pl.submit()

		bundle_qty = frappe.db.get_value(
			"Serial and Batch Bundle", pl.locations[0].serial_and_batch_bundle, "total_qty"
		)
		self.assertEqual(abs(bundle_qty), 2)

	def test_short_picked_batch_bundle_row_needs_only_the_picked_qty(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PLBB-.#####",
			}
		).name
		make_stock_entry(item_code=item, target=warehouse, qty=5, basic_rate=100)
		so = make_sales_order(item_code=item, warehouse=warehouse, qty=2)

		pl = create_pick_list(so.name)
		pl.save()
		row = pl.locations[0]
		row.serial_and_batch_bundle = make_serial_batch_bundle(
			{
				"item_code": item,
				"warehouse": warehouse,
				"voucher_type": "Pick List",
				"voucher_no": pl.name,
				"qty": -2,
				"batches": {row.batch_no: 2},
				"type_of_transaction": "Outward",
				"do_not_submit": True,
			}
		).name
		row.use_serial_batch_fields = 0
		row.batch_no = None
		row.picked_qty = 1
		pl.save()
		self.assertRaises(frappe.ValidationError, pl.submit)

	def test_picklist_with_multi_uom(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"uoms": [dict(uom="Box", conversion_factor=24)]}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=1000)

		so = make_sales_order(item_code=item, qty=10, rate=42, uom="Box")
		pl = create_pick_list(so.name)
		# pick half the qty
		for loc in pl.locations:
			loc.picked_qty = loc.stock_qty / 2
		pl.save()
		pl.submit()

		so.reload()
		self.assertEqual(so.per_picked, 50)

	def test_picklist_for_batch_item(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			properties={"is_stock_item": 1, "has_batch_no": 1, "batch_number_series": "PICKLT-.######"}
		).name

		# create batch
		batches = {}
		for batch_id in ["PICKLT-000001", "PICKLT-000002"]:
			if not frappe.db.exists("Batch", {"item": item, "batch_id": batch_id}):
				frappe.get_doc(
					{
						"doctype": "Batch",
						"batch_id": batch_id,
						"item": item,
					}
				).insert()
			batches[batch_id] = frappe.db.get_value("Batch", {"item": item, "batch_id": batch_id}, "name")

		make_stock_entry(
			item=item,
			to_warehouse=warehouse,
			qty=50,
			basic_rate=100,
			batches=frappe._dict({batches["PICKLT-000001"]: 30, batches["PICKLT-000002"]: 20}),
		)

		so = make_sales_order(item_code=item, qty=25.0, rate=100)
		pl = create_pick_list(so.name)
		pl.submit()
		# pick half the qty
		for loc in pl.locations:
			self.assertEqual(loc.qty, 25.0)
			self.assertTrue(loc.serial_and_batch_bundle)

		pl.save()
		pl.submit()

		so1 = make_sales_order(item_code=item, qty=10.0, rate=100)
		pl1 = create_pick_list(so1.name)
		pl1.submit()

		# pick half the qty
		for loc in pl1.locations:
			self.assertEqual(loc.qty, 5.0)
			self.assertTrue(loc.serial_and_batch_bundle)

			data = frappe.get_all(
				"Serial and Batch Entry",
				fields=["qty", "batch_no"],
				filters={"parent": loc.serial_and_batch_bundle},
			)

			for d in data:
				self.assertIn(d.batch_no, batches.values())
				if d.batch_no == batches["PICKLT-000001"]:
					self.assertEqual(d.qty, 5.0 * -1)
				elif d.batch_no == batches["PICKLT-000002"]:
					self.assertEqual(d.qty, 5.0 * -1)

		pl1.cancel()
		pl.cancel()

	def test_picklist_deducts_quantities_from_multiple_bundle_batches(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1})
		batches = [
			frappe.get_doc(doctype="Batch", item=item.name, batch_id=f"{item.name}-{index}").insert().name
			for index in (1, 2)
		]
		make_stock_entry(
			item=item.name,
			to_warehouse=warehouse,
			qty=50,
			basic_rate=100,
			batches={batches[0]: 30, batches[1]: 20},
		)
		pick_list = frappe.get_doc(
			doctype="Pick List",
			company="_Test Company",
			purpose="Delivery",
			pick_manually=1,
			locations=[
				{
					"item_code": item.name,
					"warehouse": warehouse,
					"qty": 15,
					"stock_qty": 15,
					"picked_qty": 15,
					"uom": item.stock_uom,
					"stock_uom": item.stock_uom,
					"conversion_factor": 1,
				}
			],
		).insert()
		bundle = make_serial_batch_bundle(
			{
				"item_code": item.name,
				"warehouse": warehouse,
				"voucher_type": "Pick List",
				"voucher_no": pick_list.name,
				"qty": -15,
				"batches": {batches[0]: 10, batches[1]: 5},
				"do_not_submit": True,
			}
		)
		pick_list.locations[0].serial_and_batch_bundle = bundle.name
		pick_list.save()
		self.assertFalse(pick_list.locations[0].batch_no)
		self.assertEqual(len(bundle.entries), 2)

		sales_order = make_sales_order(item_code=item.name, warehouse=warehouse, qty=50, rate=100)
		next_pick_list = create_pick_list(sales_order.name)

		self.assertEqual(
			{row.batch_no: row.stock_qty for row in next_pick_list.locations},
			{batches[0]: 20, batches[1]: 15},
		)

	def test_next_delivery_from_pick_list_copies_only_undelivered_serial_nos_of_its_bundle(self):
		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLUNB-.#####"}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)
		picked_serial_nos = sorted(
			frappe.get_all(
				"Serial No", filters={"item_code": item}, pluck="name", order_by="creation", limit=3
			)
		)
		pick_list, _ = self.deliver_two_of_three_picked_in_a_bundle(
			item, {"serial_nos": picked_serial_nos}, {"serial_nos": picked_serial_nos[:2]}
		)

		second_delivery = create_delivery_note(pick_list.name)
		second_delivery.save()
		self.assertEqual(second_delivery.items[0].qty, 1)
		self.assertEqual(
			get_serial_nos_from_bundle(second_delivery.items[0].serial_and_batch_bundle),
			picked_serial_nos[2:],
		)
		second_delivery.submit()

	def test_next_delivery_from_pick_list_skips_a_returned_serial_no_of_its_bundle(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLRSN-.#####"}
		).name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)
		picked_serial_nos = sorted(
			frappe.get_all(
				"Serial No", filters={"item_code": item}, pluck="name", order_by="creation", limit=3
			)
		)
		pick_list, first_delivery = self.deliver_two_of_three_picked_in_a_bundle(
			item, {"serial_nos": picked_serial_nos}, {"serial_nos": picked_serial_nos[:2]}
		)
		sales_return = make_return_doc("Delivery Note", first_delivery.name)
		sales_return.items[0].qty = -1
		sales_return.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			{
				"item_code": item,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Delivery Note",
				"qty": 1,
				"serial_nos": picked_serial_nos[:1],
				"do_not_submit": True,
			}
		).name
		sales_return.submit()

		second_delivery = create_delivery_note(pick_list.name)
		second_delivery.save()
		self.assertEqual(second_delivery.items[0].qty, 1)
		self.assertEqual(
			get_serial_nos_from_bundle(second_delivery.items[0].serial_and_batch_bundle),
			picked_serial_nos[2:],
		)
		second_delivery.submit()

	def test_next_delivery_from_pick_list_copies_only_undelivered_batch_qty_of_its_bundle(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PLUBQ-.#####",
			}
		).name
		stock_entry = make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)
		batch = get_batch_from_bundle(stock_entry.items[0].serial_and_batch_bundle)
		pick_list, _ = self.deliver_two_of_three_picked_in_a_bundle(
			item, {"batches": {batch: 3}}, {"batches": {batch: 2}}
		)

		second_delivery = create_delivery_note(pick_list.name)
		second_delivery.save()
		self.assertEqual(second_delivery.items[0].qty, 1)
		self.assertEqual(
			get_batches_from_bundle(second_delivery.items[0].serial_and_batch_bundle), {batch: -1}
		)
		second_delivery.submit()

	def deliver_two_of_three_picked_in_a_bundle(self, item, picked, delivered):
		"""Pick 3 of the item manually in a bundle and deliver 2 of them."""
		warehouse = "_Test Warehouse - _TC"
		sales_order = make_sales_order(item_code=item, warehouse=warehouse, qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.pick_manually = 1
		pick_list.save()
		pick_list.locations[0].update(
			{
				"use_serial_batch_fields": 0,
				"serial_no": None,
				"batch_no": None,
				"serial_and_batch_bundle": make_serial_batch_bundle(
					{
						"item_code": item,
						"warehouse": warehouse,
						"voucher_type": "Pick List",
						"qty": -3,
						"do_not_submit": True,
						**picked,
					}
				).name,
			}
		)
		pick_list.submit()

		delivery = create_delivery_note(pick_list.name)
		delivery.items[0].qty = 2
		delivery.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			{
				"item_code": item,
				"warehouse": warehouse,
				"voucher_type": "Delivery Note",
				"qty": -2,
				"do_not_submit": True,
				**delivered,
			}
		).name
		delivery.submit()

		return pick_list, delivery

	def test_picklist_for_serial_item(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SN-PICKLT-.######"}
		).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=50, basic_rate=100)

		so = make_sales_order(item_code=item, qty=25.0, rate=100)
		pl = create_pick_list(so.name)
		pl.submit()
		picked_serial_nos = []
		# pick half the qty
		for loc in pl.locations:
			self.assertEqual(loc.qty, 25.0)
			self.assertTrue(loc.serial_and_batch_bundle)

			data = frappe.get_all(
				"Serial and Batch Entry",
				fields=["serial_no"],
				filters={"parent": loc.serial_and_batch_bundle},
			)

			picked_serial_nos = [d.serial_no for d in data]
			self.assertEqual(len(picked_serial_nos), 25)

		so1 = make_sales_order(item_code=item, qty=10.0, rate=100)
		pl1 = create_pick_list(so1.name)
		pl1.submit()
		# pick half the qty
		for loc in pl1.locations:
			self.assertEqual(loc.qty, 10.0)
			self.assertTrue(loc.serial_and_batch_bundle)

			data = frappe.get_all(
				"Serial and Batch Entry",
				fields=["qty", "batch_no"],
				filters={"parent": loc.serial_and_batch_bundle},
			)

			self.assertEqual(len(data), 10)
			for d in data:
				self.assertNotIn(d.serial_no, picked_serial_nos)

		pl1.cancel()
		pl.cancel()

	def test_picklist_with_bundles(self):
		warehouse = "_Test Warehouse - _TC"

		quantities = [5, 2]
		bundle, components = create_product_bundle(quantities, warehouse=warehouse)
		bundle_items = dict(zip(components, quantities, strict=False))
		so = make_sales_order(item_code=bundle, qty=3, rate=42)

		pl = create_pick_list(so.name)
		pl.save()
		self.assertEqual(len(pl.locations), 2)
		for item in pl.locations:
			self.assertEqual(item.stock_qty, bundle_items[item.item_code] * 3)

		# check picking status on sales order
		pl.submit()
		so.reload()
		self.assertEqual(so.per_picked, 100)

		# deliver
		dn = create_delivery_note(pl.name).submit()
		self.assertEqual(dn.items[0].rate, 42)
		self.assertEqual(dn.packed_items[0].warehouse, warehouse)
		so.reload()
		self.assertEqual(so.per_delivered, 100)
		pl.reload()
		for location in pl.locations:
			self.assertEqual(location.delivered_qty, location.picked_qty)
		self.assertEqual(pl.per_delivered, 100)
		self.assertEqual(pl.delivery_status, "Fully Delivered")
		self.assertEqual(pl.status, "Completed")

		dn.cancel()
		pl.reload()
		for location in pl.locations:
			self.assertEqual(location.delivered_qty, 0)
		self.assertEqual(pl.per_delivered, 0)
		self.assertEqual(pl.delivery_status, "Not Delivered")
		self.assertEqual(pl.status, "Open")

	def test_picklist_with_bundle_from_sales_invoice(self):
		warehouse = "_Test Warehouse - _TC"
		bundle, _components = create_product_bundle([1, 1], warehouse=warehouse)
		so = make_sales_order(item_code=bundle, qty=1, rate=42)
		pl = create_pick_list(so.name).save().submit()

		sales_invoice = create_delivery(pl.name, target="Sales Invoice").submit()

		pl.reload()
		for location in pl.locations:
			self.assertEqual(location.delivered_qty, location.picked_qty)
		self.assertEqual(pl.per_delivered, 100)
		self.assertEqual(pl.delivery_status, "Fully Delivered")
		self.assertEqual(pl.status, "Completed")

		sales_invoice.cancel()
		pl.reload()
		for location in pl.locations:
			self.assertEqual(location.delivered_qty, 0)
		self.assertEqual(pl.per_delivered, 0)
		self.assertEqual(pl.delivery_status, "Not Delivered")
		self.assertEqual(pl.status, "Open")

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_partial_bundle_delivery_with_split_pick_list_rows(self):
		primary_warehouse = "_Test Warehouse - _TC"
		secondary_warehouse = "_Test Warehouse 2 - _TC"
		bundle = make_item(properties={"is_stock_item": 0}).name
		serialized_component = make_item(
			properties={
				"has_serial_no": 1,
				"serial_no_series": f"PL-BUNDLE-{frappe.generate_hash(length=6)}-.#####",
			}
		).name
		other_component = make_item().name
		make_product_bundle(bundle, [serialized_component, other_component])
		make_stock_entry(item=serialized_component, to_warehouse=primary_warehouse, qty=1)
		make_stock_entry(item=serialized_component, to_warehouse=secondary_warehouse, qty=2)
		make_stock_entry(item=other_component, to_warehouse=primary_warehouse, qty=3)
		so = make_sales_order(item_code=bundle, qty=3, rate=42)

		pl = create_pick_list(so.name).save().submit()
		serialized_locations = [row for row in pl.locations if row.item_code == serialized_component]
		self.assertEqual(len(serialized_locations), 2)

		dn = create_delivery_note(pl.name)
		dn.items[0].qty = 2
		dn.save().submit()
		delivered_component = next(row for row in dn.packed_items if row.item_code == serialized_component)
		self.assertEqual(delivered_component.warehouse, secondary_warehouse)
		delivered_location = next(row for row in serialized_locations if row.warehouse == secondary_warehouse)
		self.assertEqual(
			set(delivered_component.serial_no.split("\n")),
			set(delivered_location.serial_no.split("\n")),
		)

		pl.reload()
		for location in pl.locations:
			if location.item_code == serialized_component:
				expected_qty = 2 if location.warehouse == secondary_warehouse else 0
				self.assertEqual(location.delivered_qty, expected_qty)
			else:
				self.assertEqual(location.delivered_qty, 2)
		self.assertEqual(pl.per_delivered, 66.666667)
		self.assertEqual(pl.delivery_status, "Partly Delivered")
		self.assertEqual(pl.status, "Partly Delivered")

		dn.cancel()
		pl.reload()
		for location in pl.locations:
			self.assertEqual(location.delivered_qty, 0)

	def test_picklist_with_partial_bundles(self):
		# from self.globalTestRecords
		warehouse = "_Test Warehouse - _TC"

		quantities = [5, 2]
		bundle, components = create_product_bundle(quantities, warehouse=warehouse)

		so = make_sales_order(item_code=bundle, qty=4, rate=42)

		pl = create_pick_list(so.name)
		for loc in pl.locations:
			loc.picked_qty = loc.qty / 2

		pl.save().submit()
		so.reload()
		self.assertEqual(so.per_picked, 50)

		# deliver half qty
		dn = create_delivery_note(pl.name).submit()
		self.assertEqual(dn.items[0].rate, 42)
		so.reload()
		self.assertEqual(so.per_delivered, 50)

		pl = create_pick_list(so.name)
		pl.save().submit()
		so.reload()
		self.assertEqual(so.per_picked, 100)

		# deliver remaining
		dn = create_delivery_note(pl.name).submit()
		self.assertEqual(dn.items[0].rate, 42)
		so.reload()
		self.assertEqual(so.per_delivered, 100)

	def test_second_delivery_note_maps_only_undelivered_bundles(self):
		warehouse = "_Test Warehouse - _TC"
		bundle, components = create_product_bundle([5, 2], warehouse=warehouse)
		so = make_sales_order(item_code=bundle, qty=4, rate=42)
		pl = create_pick_list(so.name).save().submit()

		first_dn = create_delivery_note(pl.name)
		first_dn.items[0].qty = 1
		first_dn.save().submit()

		second_dn = create_delivery_note(pl.name)
		self.assertEqual(second_dn.items[0].qty, 3)
		packed_qty = {row.item_code: row.qty for row in second_dn.packed_items}
		self.assertEqual(packed_qty, {components[0]: 15, components[1]: 6})

		second_dn.submit()
		so.reload()
		self.assertEqual(so.items[0].delivered_qty, 4)
		self.assertEqual(so.per_delivered, 100)
		pl.reload()
		self.assertEqual(pl.per_delivered, 100)
		self.assertEqual(pl.status, "Completed")

	def test_pick_list_status(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=10)

		so = make_sales_order(item_code=item, qty=10, rate=100)

		pl = create_pick_list(so.name)
		pl.save()
		pl.reload()
		self.assertEqual(pl.status, "Draft")

		pl.submit()
		pl.reload()
		self.assertEqual(pl.status, "Open")

		dn = create_delivery_note(pl.name)
		dn.save()
		pl.reload()
		self.assertEqual(pl.status, "Open")

		dn.submit()
		pl.reload()
		self.assertEqual(pl.status, "Completed")

		dn.cancel()
		pl.reload()
		self.assertEqual(pl.status, "Open")

		pl.cancel()
		pl.reload()
		self.assertEqual(pl.status, "Cancelled")

	def test_pick_list_partial_transfer_status(self):
		"""Partial Stock Entries from a Pick List should track transferred_qty and drive the
		Partially Transferred / Completed status, and allow further transfers for the remainder."""
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		item = make_item(properties={"is_stock_item": 1}).name
		source_warehouse = "_Test Warehouse - _TC"
		target_warehouse = create_warehouse("_Test Transfer Target Warehouse")
		make_stock_entry(item=item, to_warehouse=source_warehouse, qty=10)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"pick_manually": 1,
				"locations": [
					{
						"item_code": item,
						"qty": 10,
						"stock_qty": 10,
						"conversion_factor": 1,
						"warehouse": source_warehouse,
						"picked_qty": 10,
					}
				],
			}
		)
		pick_list.submit()
		self.assertEqual(pick_list.status, "Open")

		# Transfer 4 of the 10 picked units.
		se1 = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		self.assertEqual(se1.items[0].qty, 10)
		se1.items[0].qty = 4
		se1.items[0].t_warehouse = target_warehouse
		se1.submit()

		pick_list.reload()
		self.assertEqual(pick_list.locations[0].transferred_qty, 4)
		self.assertEqual(pick_list.status, "Partially Transferred")

		# The next Stock Entry should only offer the remaining 6 units.
		se2 = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		self.assertEqual(se2.items[0].qty, 6)
		se2.items[0].t_warehouse = target_warehouse
		se2.submit()

		pick_list.reload()
		self.assertEqual(pick_list.locations[0].transferred_qty, 10)
		self.assertEqual(pick_list.status, "Completed")

		# Cancelling the last entry rolls transferred_qty and status back.
		se2.cancel()
		pick_list.reload()
		self.assertEqual(pick_list.locations[0].transferred_qty, 4)
		self.assertEqual(pick_list.status, "Partially Transferred")

	def test_stock_entry_transfers_the_picked_qty_in_a_fractional_uom(self):
		"""0.1 + 0.2 is 0.30000000000000004 in float, which must still match the 0.3 picked."""
		frappe.db.set_value("UOM", "Kg", "must_be_whole_number", 0)
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Kg",
				"uoms": [{"uom": "Kg", "conversion_factor": 1}, {"uom": "Nos", "conversion_factor": 0.1}],
			}
		).name
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item=item, to_warehouse=warehouse, qty=10, basic_rate=100)
		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"locations": [
					{
						"item_code": item,
						"qty": 0.3,
						"stock_qty": 0.3,
						"picked_qty": 0.3,
						"conversion_factor": 1,
						"warehouse": warehouse,
					}
				],
			}
		).submit()

		for qty in (1, 2):
			stock_entry = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
			row = stock_entry.items[0]
			row.uom, row.conversion_factor, row.qty = "Nos", 0.1, qty
			row.t_warehouse = "_Test Warehouse 1 - _TC"
			stock_entry.submit()

		self.assertEqual(
			frappe.db.get_value("Pick List Item", pick_list.locations[0].name, "transferred_qty"), 0.3
		)

	def test_get_items_keeps_pick_list_rows_on_stock_entry(self):
		"""Entering fg_completed_qty on a Stock Entry mapped from a Pick List triggers get_items();
		it must not refetch from the BOM, or the pick_list_item links transferred_qty rides on are
		lost and the Pick List stays Open with every row offered again."""
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list as pick_list_for_wo
		from erpnext.manufacturing.doctype.work_order.work_order import make_work_order
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		source_warehouse = create_warehouse("_Test Partial Transfer Source")
		wip_warehouse = create_warehouse("_Test Partial Transfer WIP", company="_Test Company")
		fg_warehouse = create_warehouse("_Test Partial Transfer FG", company="_Test Company")
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, rate=100, raw_materials=[rm_item])
		make_stock_entry(item=rm_item, to_warehouse=source_warehouse, qty=100)

		wo = make_work_order(item=fg_item, qty=10, bom_no=bom.name, company="_Test Company")
		wo.required_items[0].source_warehouse = source_warehouse
		wo.wip_warehouse = wip_warehouse
		wo.fg_warehouse = fg_warehouse
		wo.submit()

		pick_list = pick_list_for_wo(wo.name, for_qty=wo.qty)
		pick_list.save().submit()
		self.assertEqual(pick_list.status, "Open")

		se = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		self.assertTrue(all(row.pick_list_item for row in se.items))
		self.assertEqual(se.fg_completed_qty, 0)

		se.fg_completed_qty = 4
		se.get_items()
		self.assertEqual(len(se.items), len(pick_list.locations))
		self.assertTrue(all(row.pick_list_item for row in se.items))
		se.fg_completed_qty = 0

		for row in se.items:
			row.qty = 4
		se.save().submit()
		self.assertEqual(se.fg_completed_qty, 0)

		pick_list.reload()
		self.assertEqual(pick_list.locations[0].transferred_qty, 4)
		self.assertEqual(pick_list.status, "Partially Transferred")

		next_se = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		self.assertEqual(len(next_se.items), 1)
		self.assertEqual(next_se.items[0].qty, 6)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_next_stock_entry_from_pick_list_gets_only_untransferred_serial_nos(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list as pick_list_for_wo
		from erpnext.manufacturing.doctype.work_order.work_order import make_work_order

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLUNT-.#####"}
		).name
		bom = make_bom(item=fg_item, rate=100, raw_materials=[rm_item])
		make_stock_entry(item=rm_item, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)

		wo = make_work_order(item=fg_item, qty=3, bom_no=bom.name, company="_Test Company")
		wo.required_items[0].source_warehouse = "_Test Warehouse - _TC"
		wo.wip_warehouse = "Work In Progress - _TC"
		wo.fg_warehouse = "Finished Goods - _TC"
		wo.submit()

		pick_list = pick_list_for_wo(wo.name, for_qty=wo.qty)
		pick_list.save().submit()
		picked_serial_nos = get_serial_nos(pick_list.locations[0].serial_no)

		first_transfer = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		first_transfer.items[0].qty = 2
		first_transfer.items[0].serial_no = "\n".join(picked_serial_nos[:2])
		first_transfer.save().submit()

		pick_list.reload()
		second_transfer = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		self.assertEqual(second_transfer.items[0].qty, 1)
		self.assertEqual(get_serial_nos(second_transfer.items[0].serial_no), picked_serial_nos[2:])
		second_transfer.save().submit()

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_next_delivery_from_pick_list_skips_a_returned_serial_no(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		warehouse = "_Test Warehouse - _TC"
		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLRSN-.#####"}
		).name
		make_stock_entry(item=component, to_warehouse=warehouse, qty=5, basic_rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])

		for item_code, table in ((component, "items"), (bundle, "packed_items")):
			with self.subTest(table=table):
				sales_order = make_sales_order(item_code=item_code, warehouse=warehouse, qty=3, rate=100)
				pick_list = create_pick_list(sales_order.name)
				pick_list.submit()
				picked_serial_nos = get_serial_nos(pick_list.locations[0].serial_no)

				first_delivery = create_delivery_note(pick_list.name)
				first_delivery.items[0].qty = 2
				first_delivery.get(table)[0].qty = 2
				first_delivery.get(table)[0].serial_no = "\n".join(picked_serial_nos[:2])
				first_delivery.save()
				first_delivery.submit()

				sales_return = make_sales_return(first_delivery.name)
				sales_return.items[0].qty = -1
				sales_return.get(table)[0].qty = -1
				sales_return.get(table)[0].serial_no = picked_serial_nos[0]
				sales_return.save()
				sales_return.submit()

				second_delivery = create_delivery_note(pick_list.name)
				self.assertEqual(
					get_serial_nos(second_delivery.get(table)[0].serial_no), picked_serial_nos[2:]
				)
				second_delivery.submit()

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_next_stock_entry_from_pick_list_skips_a_serial_no_moved_back_to_its_warehouse(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list as pick_list_for_wo
		from erpnext.manufacturing.doctype.work_order.work_order import make_work_order

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLMBS-.#####"}
		).name
		bom = make_bom(item=fg_item, rate=100, raw_materials=[rm_item])
		make_stock_entry(item=rm_item, to_warehouse="_Test Warehouse - _TC", qty=5, basic_rate=100)

		wo = make_work_order(item=fg_item, qty=3, bom_no=bom.name, company="_Test Company")
		wo.required_items[0].source_warehouse = "_Test Warehouse - _TC"
		wo.wip_warehouse = "Work In Progress - _TC"
		wo.fg_warehouse = "Finished Goods - _TC"
		wo.submit()

		pick_list = pick_list_for_wo(wo.name, for_qty=wo.qty)
		pick_list.save().submit()
		picked_serial_nos = get_serial_nos(pick_list.locations[0].serial_no)

		first_transfer = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		first_transfer.items[0].qty = 2
		first_transfer.items[0].serial_no = "\n".join(picked_serial_nos[:2])
		first_transfer.save().submit()

		make_stock_entry(
			item_code=rm_item,
			source="Work In Progress - _TC",
			target="_Test Warehouse - _TC",
			qty=1,
			serial_no=picked_serial_nos[0],
			use_serial_batch_fields=1,
		)

		pick_list.reload()
		second_transfer = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		self.assertEqual(second_transfer.items[0].qty, 1)
		self.assertEqual(get_serial_nos(second_transfer.items[0].serial_no), picked_serial_nos[2:])
		second_transfer.save().submit()

	def test_stock_entry_moves_only_the_picked_item(self):
		warehouse = "_Test Warehouse - _TC"
		picked_item = make_item(properties={"is_stock_item": 1}).name
		other_item = make_item(properties={"is_stock_item": 1}).name
		for item in (picked_item, other_item):
			make_stock_entry(item=item, to_warehouse=warehouse, qty=10)
		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"locations": [
					{
						"item_code": picked_item,
						"qty": 10,
						"stock_qty": 10,
						"picked_qty": 10,
						"conversion_factor": 1,
						"warehouse": warehouse,
					}
				],
			}
		).submit()

		def transfer(item_code, original_item=None):
			stock_entry = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
			row = stock_entry.items[0]
			row.item_code, row.item_name, row.original_item = item_code, item_code, original_item
			row.t_warehouse = "_Test Warehouse 1 - _TC"
			return stock_entry.submit()

		for original_item in (None, picked_item):
			self.assertRaisesRegex(
				frappe.ValidationError, "is not the item", transfer, other_item, original_item
			)

		transfer(picked_item, original_item=other_item)
		self.assertEqual(
			frappe.db.get_value("Pick List Item", pick_list.locations[0].name, "transferred_qty"), 10
		)

	def test_stock_entry_from_work_order_pick_list_moves_an_alternative_item(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import (
			create_pick_list as create_pick_list_from_wo,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "Stores - _TC"
		picked_item = make_item(properties={"is_stock_item": 1, "allow_alternative_item": 1}).name
		alternative_item = make_item(properties={"is_stock_item": 1}).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		frappe.get_doc(
			{
				"doctype": "Item Alternative",
				"item_code": picked_item,
				"alternative_item_code": alternative_item,
			}
		).insert()
		bom = make_bom(item=finished_good, raw_materials=[picked_item])
		for item in (picked_item, alternative_item):
			make_stock_entry(item=item, to_warehouse=warehouse, qty=2, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=finished_good,
			bom_no=bom.name,
			qty=2,
			source_warehouse=warehouse,
			allow_alternative_item=1,
		)
		pick_list = create_pick_list_from_wo(work_order.name, None, 2).submit()

		stock_entry = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		row = stock_entry.items[0]
		row.item_code, row.item_name, row.original_item = alternative_item, alternative_item, picked_item
		stock_entry.submit()

		self.assertEqual(
			frappe.db.get_value("Pick List Item", pick_list.locations[0].name, "transferred_qty"), 2
		)

	def test_pick_list_validation(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item("Test Non Serialized Pick List Item", properties={"is_stock_item": 1}).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=10)

		so = make_sales_order(item_code=item, qty=5, rate=100)

		pl = create_pick_list(so.name)
		pl.save()
		pl.submit()
		self.assertEqual(pl.locations[0].qty, 5.0)
		self.assertTrue(hasattr(pl, "locations"))

		so = make_sales_order(item_code=item, qty=5, rate=100)

		pl = create_pick_list(so.name)
		pl.save()
		self.assertEqual(pl.locations[0].qty, 5.0)
		self.assertTrue(hasattr(pl, "locations"))

		so = make_sales_order(item_code=item, qty=4, rate=100)
		pl = create_pick_list(so.name)
		self.assertFalse(pl.locations)

	def test_pick_list_warehouse_for_work_order(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list
		from erpnext.manufacturing.doctype.work_order.work_order import make_work_order
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		# Create Warehouses for Work Order
		source_warehouse = create_warehouse("_Test WO Warehouse")
		wip_warehouse = create_warehouse("_Test WIP Warehouse", company="_Test Company")
		fg_warehouse = create_warehouse("_Test Finished Goods Warehouse", company="_Test Company")

		# Create Finished Good Item
		fg_item = make_item("Test Work Order Finished Good Item", properties={"is_stock_item": 1}).name

		# Create Raw Material Item
		rm_item = make_item("Test Work Order Raw Material Item", properties={"is_stock_item": 1}).name

		# Create BOM
		bom = make_bom(item=fg_item, rate=100, raw_materials=[rm_item])

		# Create Inward entry for Raw Material
		make_stock_entry(item=rm_item, to_warehouse=wip_warehouse, qty=10)
		make_stock_entry(item=rm_item, to_warehouse=source_warehouse, qty=10)

		# Create Work Order
		wo = make_work_order(item=fg_item, qty=5, bom_no=bom.name, company="_Test Company")
		wo.required_items[0].source_warehouse = source_warehouse
		wo.fg_warehouse = fg_warehouse
		wo.skip_transfer = True
		wo.submit()

		# Create Pick List
		pl = create_pick_list(wo.name, for_qty=wo.qty)

		# System prioritises the Source Warehouse
		self.assertEqual(pl.locations[0].warehouse, source_warehouse)
		self.assertEqual(pl.locations[0].item_code, rm_item)
		self.assertEqual(pl.locations[0].qty, 5)

		# Create Outward Entry from Source Warehouse
		make_stock_entry(item=rm_item, from_warehouse=source_warehouse, qty=10)
		pl.set_item_locations()

		# System should pick other available warehouses
		self.assertEqual(pl.locations[0].warehouse, wip_warehouse)
		self.assertEqual(pl.locations[0].item_code, rm_item)
		self.assertEqual(pl.locations[0].qty, 5)

	def test_pick_list_validation_for_serial_no(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			"Test Serialized Pick List Item",
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SN-SPLI-.####"},
		).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=10)

		so = make_sales_order(item_code=item, qty=5, rate=100)

		pl = create_pick_list(so.name)
		pl.locations[0].qty = 5
		pl.save()
		pl.submit()
		self.assertTrue(pl.locations[0].serial_no)
		self.assertEqual(pl.locations[0].qty, 5.0)
		self.assertTrue(hasattr(pl, "locations"))

		so = make_sales_order(item_code=item, qty=5, rate=100)

		pl = create_pick_list(so.name)
		pl.save()
		self.assertTrue(pl.locations[0].serial_no)
		self.assertEqual(pl.locations[0].qty, 5.0)
		self.assertTrue(hasattr(pl, "locations"))

		so = make_sales_order(item_code=item, qty=4, rate=100)
		pl = create_pick_list(so.name)
		self.assertFalse(pl.locations)

	def test_pick_list_validation_for_batch_no(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			"Test Batch Pick List Item",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "BATCH-SPLI-.####",
				"create_new_batch": 1,
			},
		).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=10)

		so = make_sales_order(item_code=item, qty=5, rate=100)

		pl = create_pick_list(so.name)
		pl.locations[0].qty = 5
		pl.save()
		pl.submit()
		self.assertTrue(pl.locations[0].batch_no)
		self.assertEqual(pl.locations[0].qty, 5.0)
		self.assertTrue(hasattr(pl, "locations"))

		so = make_sales_order(item_code=item, qty=5, rate=100)

		pl = create_pick_list(so.name)
		pl.save()
		self.assertTrue(pl.locations[0].batch_no)
		self.assertEqual(pl.locations[0].qty, 5.0)
		self.assertTrue(hasattr(pl, "locations"))

		so = make_sales_order(item_code=item, qty=4, rate=100)
		pl = create_pick_list(so.name)
		self.assertFalse(pl.locations)

	def test_pick_list_validation_for_batch_no_and_serial_item(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			"Test Serialized Batch Pick List Item",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "SN-BT-BATCH-SPLI-.####",
				"create_new_batch": 1,
				"has_serial_no": 1,
				"serial_no_series": "SN-BT-SPLI-.####",
			},
		).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=10)

		so = make_sales_order(item_code=item, qty=5, rate=100)

		pl = create_pick_list(so.name)
		pl.locations[0].qty = 5
		pl.save()
		pl.submit()
		self.assertTrue(pl.locations[0].batch_no)
		self.assertTrue(pl.locations[0].serial_no)
		self.assertEqual(pl.locations[0].qty, 5.0)
		self.assertTrue(hasattr(pl, "locations"))

		so = make_sales_order(item_code=item, qty=5, rate=100)

		pl = create_pick_list(so.name)
		pl.save()
		self.assertTrue(pl.locations[0].batch_no)
		self.assertTrue(pl.locations[0].serial_no)
		self.assertEqual(pl.locations[0].qty, 5.0)
		self.assertTrue(hasattr(pl, "locations"))

		so = make_sales_order(item_code=item, qty=4, rate=100)
		pl = create_pick_list(so.name)
		self.assertFalse(pl.locations)

	def test_pick_list_validation_for_multiple_batches_and_sales_order(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			"Test Batch Pick List Item For Multiple Batches",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "SN-BT-BATCH-SPLIMBATCH-.####",
				"create_new_batch": 1,
			},
		).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=5)
		make_stock_entry(item=item, to_warehouse=warehouse, qty=5)

		so = make_sales_order(item_code=item, qty=6, rate=100)

		pl1 = create_pick_list(so.name)
		pl1.save()
		self.assertEqual(pl1.locations[0].qty, 5.0)
		self.assertEqual(pl1.locations[1].qty, 1.0)

		so = make_sales_order(item_code=item, qty=4, rate=100)

		pl = create_pick_list(so.name)
		pl.save()
		self.assertEqual(pl.locations[0].qty, 4.0)
		self.assertTrue(hasattr(pl, "locations"))

		pl1.submit()

		pl.reload()
		pl.submit()
		self.assertEqual(pl.locations[0].qty, 4.0)
		self.assertTrue(hasattr(pl, "locations"))

	def test_pick_list_for_multiple_sales_order_with_multiple_batches(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			"Test Batch Pick List Item For Multiple Batches and Sales Order",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "SN-SOO-BT-SPLIMBATCH-.####",
				"create_new_batch": 1,
			},
		).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=100)
		make_stock_entry(item=item, to_warehouse=warehouse, qty=100)

		so = make_sales_order(item_code=item, qty=10, rate=100)

		pl1 = create_pick_list(so.name)
		pl1.save()
		self.assertEqual(pl1.locations[0].qty, 10)

		so = make_sales_order(item_code=item, qty=110, rate=100)

		pl = create_pick_list(so.name)
		pl.save()
		self.assertEqual(pl.locations[0].qty, 90.0)
		self.assertEqual(pl.locations[1].qty, 20.0)
		self.assertTrue(hasattr(pl, "locations"))

		pl1.submit()

		pl.reload()
		pl.submit()
		self.assertEqual(pl.locations[0].qty, 90.0)
		self.assertEqual(pl.locations[1].qty, 20.0)
		self.assertTrue(hasattr(pl, "locations"))

	def test_pick_list_for_multiple_sales_order_with_multiple_serial_nos(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			"Test Serial No Pick List Item For Multiple Batches and Sales Order",
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SNNN-SOO-BT-SPLIMBATCH-.####",
			},
		).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=100)
		make_stock_entry(item=item, to_warehouse=warehouse, qty=100)

		so = make_sales_order(item_code=item, qty=10, rate=100)

		pl1 = create_pick_list(so.name)
		pl1.save()
		self.assertEqual(pl1.locations[0].qty, 10)

		serial_nos = pl1.locations[0].serial_no.split("\n")
		self.assertEqual(len(serial_nos), 10)

		so = make_sales_order(item_code=item, qty=110, rate=100)

		pl = create_pick_list(so.name)
		pl.save()
		self.assertEqual(pl.locations[0].qty, 110.0)
		self.assertTrue(hasattr(pl, "locations"))

		new_serial_nos = pl.locations[0].serial_no.split("\n")
		self.assertEqual(len(new_serial_nos), 110)

		for sn in serial_nos:
			self.assertNotIn(sn, new_serial_nos)

		pl1.submit()

		pl.reload()
		pl.submit()
		self.assertEqual(pl.locations[0].qty, 110.0)
		self.assertTrue(hasattr(pl, "locations"))

	def test_pick_list_for_multiple_sales_orders_for_non_serialized_item(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			"Test Non Serialized Pick List Item For Multiple Batches and Sales Order",
			properties={
				"is_stock_item": 1,
			},
		).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=100)
		make_stock_entry(item=item, to_warehouse=warehouse, qty=100)

		so = make_sales_order(item_code=item, qty=10, rate=100)

		pl1 = create_pick_list(so.name)
		pl1.save()
		self.assertEqual(pl1.locations[0].qty, 10)

		so = make_sales_order(item_code=item, qty=110, rate=100)

		pl = create_pick_list(so.name)
		pl.save()
		self.assertEqual(pl.locations[0].qty, 110.0)
		self.assertTrue(hasattr(pl, "locations"))

		pl1.submit()

		pl.reload()
		pl.submit()
		self.assertEqual(pl.locations[0].qty, 110.0)
		self.assertTrue(hasattr(pl, "locations"))

		so = make_sales_order(item_code=item, qty=110, rate=100)
		pl = create_pick_list(so.name)
		pl.save()

		self.assertEqual(pl.locations[0].qty, 80.0)

	def test_validate_picked_qty_with_manual_option(self):
		warehouse = "_Test Warehouse - _TC"
		non_serialized_item = make_item(
			"Test Non Serialized Pick List Item For Manual Option", properties={"is_stock_item": 1}
		).name

		serialized_item = make_item(
			"Test Serialized Pick List Item For Manual Option",
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SN-HSNMSPLI-.####"},
		).name

		batched_item = make_item(
			"Test Batched Pick List Item For Manual Option",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "SN-HBNMSPLI-.####",
				"create_new_batch": 1,
			},
		).name

		make_stock_entry(item=non_serialized_item, to_warehouse=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item=serialized_item, to_warehouse=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item=batched_item, to_warehouse=warehouse, qty=10, basic_rate=100)

		so = make_sales_order(
			item_code=non_serialized_item, qty=10, rate=100, do_not_save=True, warehouse=warehouse
		)
		so.append("items", {"item_code": serialized_item, "qty": 10, "rate": 100, "warehouse": warehouse})
		so.append("items", {"item_code": batched_item, "qty": 10, "rate": 100, "warehouse": warehouse})
		so.set_missing_values()
		so.save()
		so.submit()

		pl = create_pick_list(so.name)
		pl.pick_manually = 1

		for row in pl.locations:
			row.qty = row.qty + 10
			row.picked_qty = row.qty

		self.assertRaises(frappe.ValidationError, pl.save)

	def test_over_allowance_picking(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			"Test Over Allowance Picking Item",
			properties={
				"is_stock_item": 1,
			},
		).name

		make_stock_entry(item=item, to_warehouse=warehouse, qty=100)

		so = make_sales_order(item_code=item, qty=10, rate=100)

		pl_doc = create_pick_list(so.name)
		pl_doc.save()
		self.assertEqual(pl_doc.locations[0].qty, 10)

		pl_doc.locations[0].qty = 15
		pl_doc.locations[0].stock_qty = 15
		pl_doc.save()

		self.assertEqual(pl_doc.locations[0].qty, 15)
		self.assertRaises(frappe.ValidationError, pl_doc.submit)

		frappe.db.set_single_value("Stock Settings", "over_picking_allowance", 50)

		pl_doc.reload()
		pl_doc.submit()

		frappe.db.set_single_value("Stock Settings", "over_picking_allowance", 0)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_ignore_pricing_rule_in_pick_list(self):
		frappe.flags.print_stmt = False
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "IPR-PICKLT-.######",
				"create_new_batch": 1,
			}
		).name

		make_stock_entry(
			item=item,
			to_warehouse=warehouse,
			qty=2,
			basic_rate=100,
		)

		pricing_rule = frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "Same Free Item",
				"price_or_product_discount": "Product",
				"selling": 1,
				"apply_on": "Item Code",
				"items": [
					{
						"item_code": item,
					}
				],
				"same_item": 1,
				"is_recursive": 1,
				"recurse_for": 2,
				"free_qty": 1,
				"dont_enforce_free_item_qty": 0,
				"company": "_Test Company",
				"customer": "_Test Customer",
			}
		)

		pricing_rule.save()
		frappe.flags.print_stmt = True

		so = make_sales_order(item_code=item, qty=2, rate=100, do_not_save=True)
		so.set_warehouse = warehouse
		so.submit()

		self.assertEqual(len(so.items), 2)
		self.assertTrue(so.items[1].is_free_item)

		pl = create_pick_list(so.name)
		pl.ignore_pricing_rule = 1
		pl.save()
		pl.submit()

		self.assertEqual(len(pl.locations), 1)

		delivery_note = create_delivery_note(pl.name)

		self.assertEqual(len(delivery_note.items), 1)

	def test_pick_list_not_reset_batch(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			"Test Do Not Reset Picked Item",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BTH-PICKLT-.######",
			},
		).name

		se = make_stock_entry(item=item, to_warehouse=warehouse, qty=10)
		batch1 = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		se = make_stock_entry(item=item, to_warehouse=warehouse, qty=10)
		batch2 = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		so = make_sales_order(item_code=item, qty=10, rate=100)

		pl = create_pick_list(so.name)
		pl.save()

		for loc in pl.locations:
			self.assertEqual(loc.batch_no, batch1)
			loc.batch_no = batch2
			loc.picked_qty = 0.0

		pl.save()

		for loc in pl.locations:
			self.assertEqual(loc.batch_no, batch1)
			loc.batch_no = batch2
			loc.picked_qty = 10.0

		pl.save()

		for loc in pl.locations:
			self.assertEqual(loc.batch_no, batch2)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_multiple_pick_lists_delivery_note(self):
		from erpnext.stock.doctype.pick_list.mapper import create_dn_for_pick_lists

		item_code = make_item().name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(item=item_code, to_warehouse=warehouse, qty=500, basic_rate=100)

		def create_pick_list(qty):
			pick_list = frappe.get_doc(
				{
					"doctype": "Pick List",
					"company": "_Test Company",
					"customer": "_Test Customer",
					"purpose": "Delivery",
					"locations": [
						{
							"item_code": item_code,
							"warehouse": warehouse,
							"qty": qty,
							"stock_qty": qty,
							"picked_qty": 0,
							"sales_order": sales_order.name,
							"sales_order_item": sales_order.items[0].name,
						},
					],
				}
			)
			pick_list.submit()
			return pick_list

		sales_order = make_sales_order(item_code=item_code, qty=50, rate=100)
		pick_list_1 = create_pick_list(10)
		pick_list_2 = create_pick_list(20)

		delivery_note = create_dn_for_pick_lists(pick_list_1.name)
		delivery_note = create_dn_for_pick_lists(pick_list_2.name, delivery_note)
		delivery_note.items[0].qty = 5
		delivery_note.submit()

		sales_order.reload()
		pick_list_1.reload()
		pick_list_2.reload()

		self.assertEqual(sales_order.items[0].picked_qty, 30)
		self.assertEqual(pick_list_1.locations[0].delivered_qty, delivery_note.items[0].qty)
		self.assertEqual(pick_list_1.status, "Partly Delivered")
		self.assertEqual(pick_list_2.status, "Completed")

	def test_packed_item_in_pick_list(self):
		warehouse_1 = "_Test Warehouse - _TC"
		warehouse_2 = "_Test Warehouse 2 - _TC"
		item_1 = make_item(properties={"is_stock_item": 0}).name
		item_2 = make_item().name
		item_3 = make_item().name

		make_product_bundle(item_1, items=[item_2, item_3])

		make_stock_entry(item=item_2, to_warehouse=warehouse_1, qty=10, basic_rate=100)
		make_stock_entry(item=item_3, to_warehouse=warehouse_1, qty=4, basic_rate=100)
		make_stock_entry(item=item_3, to_warehouse=warehouse_2, qty=6, basic_rate=100)

		sales_order = make_sales_order(item_code=item_1, qty=10, rate=100)

		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		self.assertEqual(len(pick_list.locations), 3)
		delivery_note = create_delivery_note(pick_list.name)

		self.assertEqual(delivery_note.items[0].qty, 10)
		self.assertEqual(delivery_note.packed_items[0].warehouse, warehouse_1)
		self.assertEqual(delivery_note.packed_items[1].warehouse, warehouse_2)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_packed_item_multiple_times_in_so(self):
		frappe.db.delete("Item Price")
		warehouse_1 = "_Test Warehouse - _TC"
		warehouse_2 = "_Test Warehouse 2 - _TC"
		warehouse = "_Test Warehouse - _TC"
		item_1 = make_item(properties={"is_stock_item": 0}).name
		item_2 = make_item().name
		item_3 = make_item().name

		make_product_bundle(item_1, items=[item_2, item_3])

		make_stock_entry(item=item_2, to_warehouse=warehouse_1, qty=20, basic_rate=100)
		make_stock_entry(item=item_3, to_warehouse=warehouse_1, qty=8, basic_rate=100)
		make_stock_entry(item=item_3, to_warehouse=warehouse_2, qty=12, basic_rate=100)

		sales_order = make_sales_order(
			item_list=[
				{"item_code": item_1, "qty": 8, "rate": 100, "warehouse": warehouse},
				{"item_code": item_1, "qty": 12, "rate": 100, "warehouse": warehouse},
			]
		)

		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		self.assertEqual(len(pick_list.locations), 4)
		delivery_note = create_delivery_note(pick_list.name)

		self.assertEqual(delivery_note.items[0].qty, 8)
		self.assertEqual(delivery_note.items[1].qty, 12)

		self.assertEqual(delivery_note.packed_items[0].qty, 8)
		self.assertEqual(delivery_note.packed_items[2].qty, 12)

		self.assertEqual(delivery_note.packed_items[0].warehouse, warehouse_1)
		self.assertEqual(delivery_note.packed_items[1].warehouse, warehouse_1)
		self.assertEqual(delivery_note.packed_items[2].warehouse, warehouse_1)
		self.assertEqual(delivery_note.packed_items[3].warehouse, warehouse_2)

	def test_pick_list_with_and_without_so(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item().name

		sales_order = make_sales_order(item_code=item, qty=20, rate=100)
		stock_entry = make_stock_entry(item=item, to_warehouse=warehouse, qty=500, basic_rate=100)

		pick_list = create_pick_list(sales_order.name)
		pick_list.append(
			"locations",
			{
				"item_code": item,
				"qty": 10,
				"stock_qty": 10,
				"warehouse": warehouse,
				"picked_qty": 0,
			},
		)
		pick_list.submit()

		delivery_note = create_dn_for_pick_lists(pick_list.name)

		self.assertEqual(delivery_note.items[0].against_pick_list, pick_list.name)
		self.assertEqual(delivery_note.items[0].against_sales_order, sales_order.name)
		self.assertEqual(delivery_note.items[0].qty, 20)

		self.assertEqual(delivery_note.items[1].against_pick_list, pick_list.name)
		self.assertEqual(delivery_note.items[1].qty, 10)

		pick_list.cancel()
		sales_order.cancel()
		stock_entry.cancel()

	def test_delivery_from_pick_list_whose_rows_without_so_are_delivered(self):
		warehouse = "_Test Warehouse - _TC"
		item_with_so = make_item().name
		item_without_so = make_item().name
		make_stock_entry(item=item_with_so, to_warehouse=warehouse, qty=5, basic_rate=100)
		make_stock_entry(item=item_without_so, to_warehouse=warehouse, qty=5, basic_rate=100)

		sales_order = make_sales_order(item_code=item_with_so, warehouse=warehouse, qty=3, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.append(
			"locations",
			{"item_code": item_without_so, "qty": 2, "stock_qty": 2, "picked_qty": 2, "warehouse": warehouse},
		)
		pick_list.submit()

		create_delivery_note(pick_list.name)
		for name in frappe.get_all(
			"Delivery Note Item", {"against_pick_list": pick_list.name}, pluck="parent"
		):
			delivery_note = frappe.get_doc("Delivery Note", name)
			if delivery_note.items[0].item_code == item_without_so:
				delivery_note.submit()
			else:
				delivery_note.delete()

		delivery_note = create_delivery_note(pick_list.name)
		self.assertEqual([(row.item_code, row.qty) for row in delivery_note.items], [(item_with_so, 3)])

	@ERPNextTestSuite.change_settings("Global Defaults", {"default_currency": "USD"})
	def test_sales_invoice_from_pick_list_without_so_takes_company_currency(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=2, basic_rate=100)

		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"customer": "_Test Customer",
				"purpose": "Delivery",
				"locations": [
					{"item_code": item, "qty": 2, "stock_qty": 2, "picked_qty": 2, "warehouse": warehouse}
				],
			}
		).submit()

		sales_invoice = create_delivery(pick_list.name, target="Sales Invoice")
		self.assertEqual((sales_invoice.currency, sales_invoice.conversion_rate), ("INR", 1))

	def test_creating_dn_from_so_with_different_addresses(self):
		warehouse = "_Test Warehouse - _TC"
		item1 = make_item().name
		item2 = make_item().name
		item3 = make_item().name

		customer_shipping_address_1 = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": "Customer Shipping Address",
				"address_type": "Shipping",
				"address_line1": "123, ABC Street",
				"city": "Mumbai",
				"country": "India",
				"links": [{"link_doctype": "Customer", "link_name": "_Test Customer"}],
				"is_shipping_address": 1,
			}
		).insert()

		sales_order1 = make_sales_order(item_code=item1, qty=1)
		make_stock_entry(item=item1, to_warehouse=warehouse, qty=1)
		sales_order2 = make_sales_order(item_code=item2, qty=1)
		make_stock_entry(item=item2, to_warehouse=warehouse, qty=1)
		sales_order3 = make_sales_order(item_code=item3, qty=1, do_not_submit=True)

		customer_shipping_address_2 = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": "Customer Shipping Address",
				"address_type": "Shipping",
				"address_line1": "123, ABC Street",
				"city": "Mumbai",
				"country": "India",
				"links": [{"link_doctype": "Customer", "link_name": "_Test Customer"}],
			}
		).insert()
		sales_order3.shipping_address_name = customer_shipping_address_2.name
		sales_order3.submit()
		make_stock_entry(item=item3, to_warehouse=warehouse, qty=1)

		from json import dumps

		from frappe.model.mapper import map_docs

		pick_list = frappe.new_doc("Pick List")
		map_docs(
			"erpnext.selling.doctype.sales_order.mapper.create_pick_list",
			dumps([sales_order1.name, sales_order2.name, sales_order3.name]),
			pick_list,
		)
		pick_list.submit()

		create_delivery_note(pick_list.name)
		delivery_notes = frappe.get_all(
			"Delivery Note Item", filters={"against_pick_list": pick_list.name}, pluck="parent", distinct=True
		)
		self.assertEqual(len(delivery_notes), 2)

		for delivery_note in delivery_notes:
			doc = frappe.get_doc("Delivery Note", delivery_note)
			if len(doc.items) == 1:
				self.assertEqual(doc.items[0].item_code, item3)
				self.assertEqual(doc.shipping_address_name, customer_shipping_address_2.name)
			else:
				self.assertEqual(doc.shipping_address_name, customer_shipping_address_1.name)
				item_codes = [item.item_code for item in doc.items]
				self.assertIn(item1, item_codes)
				self.assertIn(item2, item_codes)

	def test_get_pick_list_query_postgres_valid(self):
		"""get_pick_list_query selects Sales Order.customer (a joined-table column) under
		GROUP BY Pick List.name. Postgres rejects that bare column (PK functional dependency does
		not cross tables), so the link query raised GroupingError. customer is pinned to one value
		by the filter, so adding it to the GROUP BY is identical on MariaDB and valid on Postgres."""
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_query

		warehouse = "_Test Warehouse - _TC"
		item = make_item().name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=100, basic_rate=100)
		so = make_sales_order(item_code=item, qty=5, rate=100)
		pl = create_pick_list(so.name)
		pl.submit()

		# must run without raising on either engine (GroupingError on Postgres before the fix)
		result = get_pick_list_query(
			"Pick List", "", "name", 0, 20, {"company": so.company, "customer": so.customer}
		)
		self.assertIn(pl.name, [row["name"] for row in result])

	def test_pick_list_query_lists_pick_list_without_sales_order_for_its_customer(self):
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_query

		warehouse = "_Test Warehouse - _TC"
		item = make_item().name
		make_stock_entry(item=item, to_warehouse=warehouse, qty=10, basic_rate=100)

		def make_pick_list(purpose):
			return frappe.get_doc(
				{
					"doctype": "Pick List",
					"company": "_Test Company",
					"purpose": purpose,
					"customer": "_Test Customer",
					"locations": [
						{
							"item_code": item,
							"qty": 2,
							"stock_qty": 2,
							"conversion_factor": 1,
							"warehouse": warehouse,
						}
					],
				}
			).submit()

		def get_listed(customer):
			filters = {"company": "_Test Company", "customer": customer}
			return [row["name"] for row in get_pick_list_query("Pick List", "", "name", 0, 20, filters)]

		pick_list = make_pick_list("Delivery")
		transfer_pick_list = make_pick_list("Material Transfer")

		self.assertIn(pick_list.name, get_listed("_Test Customer"))
		self.assertNotIn(pick_list.name, get_listed("_Test Customer 1"))
		self.assertNotIn(transfer_pick_list.name, get_listed("_Test Customer"))

		# Get Items From fills the open form and leaves saving to the user
		delivery_note = frappe.new_doc("Delivery Note", company="_Test Company", customer="_Test Customer")
		delivery_note = create_dn_for_pick_lists(
			pick_list.name, delivery_note.as_dict(), {"customer": "_Test Customer"}
		)

		self.assertTrue(delivery_note.is_new())
		self.assertEqual([row.against_pick_list for row in delivery_note.items], [pick_list.name])

	def test_pick_list_query_keeps_company_restricted_user_in_own_company(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_query

		item = make_item().name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)
		sales_order = make_sales_order(item_code=item, qty=5, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		users = {}
		for company in ("_Test Company 1", "_Test Company"):
			users[company] = create_user(
				f"pick-list-query-{frappe.scrub(company)}@example.com", "Stock User"
			).name
			if not frappe.db.exists("User Permission", {"user": users[company], "allow": "Company"}):
				add_user_permission("Company", company, users[company])
		filters = {"company": sales_order.company, "customer": sales_order.customer}
		self.addCleanup(frappe.set_user, "Administrator")

		frappe.set_user(users["_Test Company 1"])
		self.assertRaises(
			frappe.PermissionError, get_pick_list_query, "Pick List", "", "name", 0, 20, filters
		)

		frappe.set_user(users["_Test Company"])
		result = get_pick_list_query("Pick List", "", "name", 0, 20, filters)
		self.assertIn(pick_list.name, [row["name"] for row in result])

	def test_pick_list_query_follows_user_permissions(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_query

		item = make_item().name
		make_stock_entry(item=item, to_warehouse="_Test Warehouse - _TC", qty=10, basic_rate=100)
		sales_order = make_sales_order(item_code=item, qty=5, rate=100)
		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()

		visible = {
			("Customer", "_Test Customer 1", None): False,
			("Customer", "_Test Customer 1", "Sales Order"): False,
			("Warehouse", "_Test Warehouse 1 - _TC", None): False,
			("Customer", sales_order.customer, None): True,
		}
		filters = {"company": sales_order.company, "customer": sales_order.customer}
		self.addCleanup(frappe.set_user, "Administrator")

		for (allow, value, applicable_for), expected in visible.items():
			email = (
				f"pick-list-query-{frappe.scrub(value)}-{frappe.scrub(applicable_for or 'all')}@example.com"
			)
			user = create_user(email, "Stock User").name
			add_user_permission(allow, value, user, applicable_for=applicable_for)

			frappe.set_user(user)
			result = get_pick_list_query("Pick List", "", "name", 0, 20, filters)
			self.assertEqual(pick_list.name in [row["name"] for row in result], expected, (allow, value))
			frappe.set_user("Administrator")

	def test_pick_list_query_refuses_a_company_that_is_not_text(self):
		from erpnext.stock.doctype.pick_list.pick_list import get_pending_work_orders, get_pick_list_query

		filters = {"company": 123, "customer": "_Test Customer"}
		self.assertRaises(
			frappe.ValidationError, get_pick_list_query, "Pick List", "", "name", 0, 20, filters
		)
		self.assertRaises(
			frappe.ValidationError, get_pending_work_orders, "Work Order", "", "name", 0, 20, filters
		)

	def test_transferred_qty_is_no_longer_held_by_the_pick_list(self):
		"""Stock a Stock Entry moved out for a Material Transfer pick list is not held there any more."""
		from erpnext.stock.doctype.pick_list.pick_list import get_pick_list_holders

		warehouse = "_Test Warehouse - _TC"
		item_code = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item_code, qty=10, rate=10, to_warehouse=warehouse)
		row = {
			"item_code": item_code,
			"qty": 10,
			"stock_qty": 10,
			"picked_qty": 10,
			"warehouse": warehouse,
			"conversion_factor": 1,
		}
		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"locations": [row],
			}
		).submit()

		stock_entry = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		stock_entry.items[0].qty = 6
		stock_entry.items[0].t_warehouse = "_Test Warehouse 1 - _TC"
		stock_entry.submit()

		(holder,) = get_pick_list_holders([item_code], [warehouse])
		self.assertEqual(holder.holding_qty, 4)


def make_work_order_pick_list_with_reserved_serials():
	"""Saved pick list for a Work Order that reserves 2 of 4 serial nos of its raw material."""
	from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
	from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list as create_pick_list_from_wo
	from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

	raw_material = make_item(
		properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PL-WO-SN-.#####"}
	).name
	finished_good = make_item(properties={"is_stock_item": 1}).name
	bom = make_bom(item=finished_good, raw_materials=[raw_material], rm_qty=1)
	make_stock_entry(item=raw_material, to_warehouse="_Test Warehouse - _TC", qty=4, basic_rate=100)
	work_order = make_wo_order_test_record(
		production_item=finished_good,
		bom_no=bom.name,
		qty=2,
		reserve_stock=1,
		source_warehouse="_Test Warehouse - _TC",
		wip_warehouse="_Test Warehouse 2 - _TC",
	)

	pick_list = create_pick_list_from_wo(work_order.name, None, 2)
	pick_list.save()
	return pick_list


def make_serialized_bundle_pick_list():
	"""Pick 4 bundles of 1 serialized component each."""
	warehouse = "_Test Warehouse - _TC"
	component = make_item(
		properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLLBQ-.#####"}
	).name
	bundle = make_item(properties={"is_stock_item": 0}).name
	make_product_bundle(bundle, [component])
	make_stock_entry(item=component, to_warehouse=warehouse, qty=4, basic_rate=100)

	sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=4, rate=100)
	pick_list = create_pick_list(sales_order.name)
	pick_list.submit()
	return pick_list


def pick_batch_bundle_from_two_warehouses(batch_number_series):
	"""Submitted Pick List of 4 bundles whose batch component is picked 2 from each of two warehouses."""
	component = make_item(
		properties={
			"is_stock_item": 1,
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_number_series": batch_number_series,
		}
	).name
	for warehouse in ("_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"):
		make_stock_entry(item=component, to_warehouse=warehouse, qty=2, basic_rate=100)
	bundle = make_item(properties={"is_stock_item": 0}).name
	make_product_bundle(bundle, [component])

	sales_order = make_sales_order(item_code=bundle, warehouse="_Test Warehouse - _TC", qty=4, rate=100)
	pick_list = create_pick_list(sales_order.name)
	pick_list.submit()
	return component, pick_list


def pick_bundle_from_two_warehouses():
	"""Submitted Pick List of 4 bundles whose serialized component no single warehouse has enough of."""
	component = make_item(
		properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLBTW-.#####"}
	).name
	make_stock_entry(item=component, to_warehouse="_Test Warehouse - _TC", qty=2, basic_rate=100)
	make_stock_entry(item=component, to_warehouse="_Test Warehouse 1 - _TC", qty=3, basic_rate=100)
	bundle = make_item(properties={"is_stock_item": 0}).name
	make_product_bundle(bundle, [component])

	sales_order = make_sales_order(item_code=bundle, warehouse="_Test Warehouse - _TC", qty=4, rate=100)
	pick_list = create_pick_list(sales_order.name)
	pick_list.submit()
	return pick_list


def deliver_bundle_from_two_warehouses_at_two_rates(posting_date=None):
	"""Submitted Delivery Note of 4 bundles whose FIFO component is picked 2 at 100 and 2 at 200 from two warehouses."""
	component = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
	for warehouse, rate in (("_Test Warehouse - _TC", 100), ("_Test Warehouse 1 - _TC", 200)):
		make_stock_entry(
			item=component, to_warehouse=warehouse, qty=2, basic_rate=rate, posting_date=posting_date
		)
	bundle = make_item(properties={"is_stock_item": 0}).name
	make_product_bundle(bundle, [component])

	sales_order = make_sales_order(item_code=bundle, warehouse="_Test Warehouse - _TC", qty=4, rate=100)
	pick_list = create_pick_list(sales_order.name)
	pick_list.submit()
	delivery_note = create_delivery_note(pick_list.name)
	delivery_note.submit()
	return delivery_note


def make_bundle_with_repeated_component(component):
	"""Product Bundle of 3 and then 1 of ``component``."""
	bundle = make_item(properties={"is_stock_item": 0}).name
	bundle_doc = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
	bundle_doc.append("items", {"item_code": component, "qty": 3})
	bundle_doc.append("items", {"item_code": component, "qty": 1})
	bundle_doc.insert()
	bundle_doc.submit()
	return bundle


def get_packed_locations(doc, table="packed_items"):
	return sorted((row.warehouse, row.qty, row.serial_no) for row in doc.get(table))


def deliver_bundle_from_first_of_two_warehouses(reserve_stock=0):
	"""Pick a serialized bundle component from two warehouses and deliver the first one."""
	warehouse, other_warehouse = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
	component = make_item(
		properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PLBWH-.#####"}
	).name
	make_stock_entry(item=component, to_warehouse=warehouse, qty=2, basic_rate=100)
	make_stock_entry(item=component, to_warehouse=other_warehouse, qty=1, basic_rate=100)
	bundle = make_item(properties={"is_stock_item": 0}).name
	make_product_bundle(bundle, [component])

	sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=3, rate=100, do_not_save=True)
	sales_order.reserve_stock = reserve_stock
	sales_order.insert()
	sales_order.submit()
	if reserve_stock:
		# a pick list needs the order's stock unreserved
		sales_order.cancel_stock_reservation_entries(notify=False)

	pick_list = create_pick_list(sales_order.name)
	pick_list.submit()
	other_location = next(row for row in pick_list.locations if row.warehouse == other_warehouse)

	first_delivery = create_delivery_note(pick_list.name)
	first_delivery.items[0].qty = 2
	first_delivery.save()
	first_delivery.submit()
	return pick_list, first_delivery, other_location


def copy_of_row(row, **values):
	"""A new child row with the fields of `row`, placed after the existing rows."""
	return {**row.as_dict(), "name": None, "idx": None, **values}
