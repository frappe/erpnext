# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from collections import defaultdict
from unittest.mock import patch

from frappe.permissions import add_user_permission, remove_user_permission
from frappe.utils import add_days, cint, cstr, flt, get_time, getdate, nowtime, today

from erpnext.accounts.default_accounts import (
	COST_OF_GOODS_SOLD,
	STOCK_ADJUSTMENT,
	get_default_account,
	set_default_account,
)
from erpnext.accounts.doctype.account.test_account import get_inventory_account
from erpnext.controllers.accounts_controller import InvalidQtyError
from erpnext.exceptions import QualityInspectionRequiredError
from erpnext.stock.doctype.item.test_item import (
	create_item,
	make_item,
	make_item_variant,
	set_item_variant_settings,
)
from erpnext.stock.doctype.material_request.mapper import (
	make_in_transit_stock_entry,
)
from erpnext.stock.doctype.material_request.test_material_request import (
	get_in_transit_warehouse,
	make_material_request,
)
from erpnext.stock.doctype.serial_and_batch_bundle.api import add_serial_batch_ledgers
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.serial_no.serial_no import *
from erpnext.stock.doctype.stock_entry.stock_entry import (
	DuplicateEntryForWorkOrderError,
	FinishedGoodError,
	ManufacturedQtyMandatoryError,
	get_pending_work_orders,
	make_stock_in_entry,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_ledger_entry.stock_ledger_entry import StockFreezeError
from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import (
	OpeningEntryAccountError,
)
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.stock.stock_ledger import NegativeStockError, get_previous_sle
from erpnext.tests.utils import ERPNextTestSuite


def get_sle(**args):
	return frappe.get_all(
		"Stock Ledger Entry",
		filters=args,
		fields=["*"],
		order_by="posting_datetime desc, creation desc",
		limit=1,
	)


def stock_entry_row(item_code, qty, **kwargs):
	stock_uom = frappe.db.get_value("Item", item_code, "stock_uom")
	return {
		"item_code": item_code,
		"qty": qty,
		"transfer_qty": qty,
		"uom": stock_uom,
		"stock_uom": stock_uom,
		"conversion_factor": 1,
		**kwargs,
	}


def make_material_receipt(rows):
	entries = [make_stock_entry(do_not_save=True, **row) for row in rows]
	receipt = entries[0]
	for entry in entries[1:]:
		entry.items[0].idx = None
		receipt.append("items", entry.items[0])
	receipt.insert()
	receipt.submit()
	receipt.load_from_db()
	return receipt


class TestStockEntry(ERPNextTestSuite):
	def setUp(self):
		self.load_test_records("Stock Entry")
		frappe.local.flags.dont_execute_stock_reposts = False

	def test_header_cost_center_is_copied_to_rows(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		entry = make_stock_entry(
			item_code=item, target="_Test Warehouse - _TC", qty=1, basic_rate=10, do_not_save=True
		)
		entry.cost_center = "_Test Cost Center 2 - _TC"
		entry.items[0].cost_center = None
		entry.insert()
		self.assertEqual(entry.items[0].cost_center, "_Test Cost Center 2 - _TC")

		entry.cost_center = "_Test Cost Center - _TC"
		entry.save()
		self.assertEqual(entry.items[0].cost_center, "_Test Cost Center 2 - _TC")

	def test_subcontracting_inward_warehouse_direction(self):
		source_warehouse = "_Test Warehouse - _TC"
		target_warehouse = "_Test Warehouse 1 - _TC"

		for purpose in ("Return Raw Material to Customer", "Subcontracting Delivery"):
			with self.subTest(purpose=purpose):
				stock_entry = frappe.new_doc("Stock Entry")
				stock_entry.purpose = purpose
				stock_entry.from_warehouse = source_warehouse
				stock_entry.to_warehouse = target_warehouse
				stock_entry.append(
					"items",
					{
						"item_code": "_Test Item",
						"t_warehouse": target_warehouse,
						"cost_center": "Main - _TC",
					},
				)

				stock_entry.before_validate()

				self.assertEqual(stock_entry.from_warehouse, source_warehouse)
				self.assertIsNone(stock_entry.to_warehouse)
				self.assertEqual(stock_entry.items[0].s_warehouse, source_warehouse)
				self.assertIsNone(stock_entry.items[0].t_warehouse)

		for purpose in ("Receive from Customer", "Subcontracting Return"):
			with self.subTest(purpose=purpose):
				stock_entry = frappe.new_doc("Stock Entry")
				stock_entry.purpose = purpose
				stock_entry.from_warehouse = source_warehouse
				stock_entry.to_warehouse = target_warehouse
				stock_entry.append(
					"items",
					{
						"item_code": "_Test Item",
						"s_warehouse": source_warehouse,
						"cost_center": "Main - _TC",
					},
				)

				stock_entry.before_validate()

				self.assertIsNone(stock_entry.from_warehouse)
				self.assertEqual(stock_entry.to_warehouse, target_warehouse)
				self.assertIsNone(stock_entry.items[0].s_warehouse)
				self.assertEqual(stock_entry.items[0].t_warehouse, target_warehouse)

	def test_subcontracting_inward_warehouse_is_mandatory(self):
		purposes = {
			"Return Raw Material to Customer": "Source Warehouse is required",
			"Subcontracting Delivery": "Source Warehouse is required",
			"Receive from Customer": "Target Warehouse is required",
			"Subcontracting Return": "Target Warehouse is required",
		}

		for purpose, message in purposes.items():
			with self.subTest(purpose=purpose):
				stock_entry = frappe.new_doc("Stock Entry")
				stock_entry.purpose = purpose
				stock_entry.append("items", {"item_code": "_Test Item"})

				with self.assertRaisesRegex(frappe.ValidationError, message):
					stock_entry.validate()

	def test_group_warehouse_error_names_warehouse_and_item(self):
		se = make_stock_entry(
			item_code="_Test Item",
			target="_Test Warehouse Group - _TC",
			qty=1,
			basic_rate=100,
			do_not_submit=True,
		)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"_Test Warehouse Group - _TC.* of item .*_Test Item.* is a group warehouse",
			se.submit,
		)

	def test_stock_entry_qty(self):
		item_code = "_Test Item 2"
		warehouse = "_Test Warehouse - _TC"
		se = make_stock_entry(item_code=item_code, target=warehouse, qty=0, do_not_save=True)
		with self.assertRaises(InvalidQtyError):
			se.save()

		# No error with qty=1
		se.items[0].qty = 1
		se.save()
		self.assertEqual(se.items[0].qty, 1)

	def test_material_receipt_without_rate_takes_buying_price_per_stock_uom(self):
		item_code = make_item(
			properties={"is_stock_item": 1}, uoms=[{"uom": "Box", "conversion_factor": 12}]
		).name
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": item_code,
				"price_list": "_Test Price List India",
				"uom": "Box",
				"price_list_rate": 1200,
			}
		).insert()

		receipt = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5)

		self.assertEqual(receipt.items[0].basic_rate, 100)
		self.assertEqual(receipt.items[0].basic_amount, 500)

	def test_fifo(self):
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		item_code = "_Test Item 2"
		warehouse = "_Test Warehouse - _TC"

		create_stock_reconciliation(
			item_code="_Test Item 2", warehouse="_Test Warehouse - _TC", qty=0, rate=100
		)

		make_stock_entry(item_code=item_code, target=warehouse, qty=1, basic_rate=10)
		sle = get_sle(item_code=item_code, warehouse=warehouse)[0]

		self.assertEqual([[1, 10]], frappe.safe_eval(sle.stock_queue))

		# negative qty
		make_stock_entry(item_code=item_code, source=warehouse, qty=2, basic_rate=10)
		sle = get_sle(item_code=item_code, warehouse=warehouse)[0]

		self.assertEqual([[-1, 10]], frappe.safe_eval(sle.stock_queue))

		# further negative
		make_stock_entry(item_code=item_code, source=warehouse, qty=1)
		sle = get_sle(item_code=item_code, warehouse=warehouse)[0]

		self.assertEqual([[-2, 10]], frappe.safe_eval(sle.stock_queue))

		# move stock to positive
		make_stock_entry(item_code=item_code, target=warehouse, qty=3, basic_rate=20)
		sle = get_sle(item_code=item_code, warehouse=warehouse)[0]
		self.assertEqual([[1, 20]], frappe.safe_eval(sle.stock_queue))

		# incoming entry with diff rate
		make_stock_entry(item_code=item_code, target=warehouse, qty=1, basic_rate=30)
		sle = get_sle(item_code=item_code, warehouse=warehouse)[0]

		self.assertEqual([[1, 20], [1, 30]], frappe.safe_eval(sle.stock_queue))

		frappe.db.set_default("allow_negative_stock", 0)

	def test_auto_material_request(self):
		make_item_variant()
		self._test_auto_material_request("_Test Item")
		self._test_auto_material_request("_Test Item", material_request_type="Transfer")

	def test_barcode_item_stock_entry(self):
		item_code = make_item("_Test Item Stock Entry For Barcode", barcode="BDD-1234567890")

		se = make_stock_entry(item_code=item_code.name, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		self.assertEqual(se.items[0].barcode, "BDD-1234567890")

	def test_auto_material_request_for_variant(self):
		fields = [{"field_name": "reorder_levels"}]
		set_item_variant_settings(fields)
		make_item_variant()
		template = frappe.get_doc("Item", "_Test Variant Item")

		if not template.reorder_levels:
			template.append(
				"reorder_levels",
				{
					"material_request_type": "Purchase",
					"warehouse": "_Test Warehouse - _TC",
					"warehouse_reorder_level": 20,
					"warehouse_reorder_qty": 20,
				},
			)

		template.save()
		self._test_auto_material_request("_Test Variant Item-S")

	def test_auto_material_request_for_warehouse_group(self):
		self._test_auto_material_request(
			"_Test Item Warehouse Group Wise Reorder", warehouse="_Test Warehouse Group-C1 - _TC"
		)

	def _test_auto_material_request(
		self, item_code, material_request_type="Purchase", warehouse="_Test Warehouse - _TC"
	):
		variant = frappe.get_doc("Item", item_code)

		projected_qty, actual_qty = frappe.db.get_value(
			"Bin", {"item_code": item_code, "warehouse": warehouse}, ["projected_qty", "actual_qty"]
		) or [0, 0]

		# stock entry reqd for auto-reorder
		create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=actual_qty + abs(projected_qty) + 10, rate=100
		)

		projected_qty = (
			frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "projected_qty") or 0
		)

		frappe.db.set_single_value("Stock Settings", "auto_indent", 1)

		# update re-level qty so that it is more than projected_qty
		if projected_qty >= variant.reorder_levels[0].warehouse_reorder_level:
			variant.reorder_levels[0].warehouse_reorder_level += projected_qty
			variant.reorder_levels[0].material_request_type = material_request_type
			variant.save()

		from erpnext.stock.reorder_item import reorder_item

		mr_list = reorder_item()

		frappe.db.set_single_value("Stock Settings", "auto_indent", 0)

		items = []
		for mr in mr_list:
			for d in mr.items:
				items.append(d.item_code)

		self.assertIn(item_code, items)

	def test_add_to_transit_entry(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		item_code = "_Test Transit Item"
		company = "_Test Company"

		create_warehouse("Test From Warehouse")
		create_warehouse("Test Transit Warehouse", properties={"warehouse_type": "Transit"})
		frappe.db.set_value("Warehouse", "Test Transit Warehouse - _TC", "warehouse_type", "Transit")
		create_warehouse("Test To Warehouse")

		create_item(
			item_code=item_code,
			is_stock_item=1,
			is_purchase_item=1,
			company=company,
		)

		# create inward stock entry
		make_stock_entry(
			item_code=item_code,
			target="Test From Warehouse - _TC",
			qty=10,
			basic_rate=100,
			expense_account="Stock Adjustment - _TC",
			cost_center="Main - _TC",
		)

		transit_entry = make_stock_entry(
			item_code=item_code,
			source="Test From Warehouse - _TC",
			target="Test Transit Warehouse - _TC",
			add_to_transit=1,
			stock_entry_type="Material Transfer",
			purpose="Material Transfer",
			qty=10,
			basic_rate=100,
			expense_account="Stock Adjustment - _TC",
			cost_center="Main - _TC",
		)

		end_transit_entry = make_stock_in_entry(transit_entry.name)

		self.assertEqual(end_transit_entry.stock_entry_type, "Material Transfer")
		self.assertEqual(end_transit_entry.purpose, "Material Transfer")
		self.assertEqual(transit_entry.name, end_transit_entry.outgoing_stock_entry)
		self.assertEqual(transit_entry.name, end_transit_entry.items[0].against_stock_entry)
		self.assertEqual(transit_entry.items[0].name, end_transit_entry.items[0].ste_detail)

		transit_entry.reload()
		self.assertEqual(transit_entry.per_transferred, 0)

		end_transit_entry.to_warehouse = "Test To Warehouse - _TC"
		end_transit_entry.items[0].t_warehouse = "Test To Warehouse - _TC"
		end_transit_entry.save().submit()

		transit_entry.reload()
		self.assertEqual(transit_entry.per_transferred, 100)

	def test_end_transit_entry_cannot_be_posted_before_transit_entry(self):
		transit_warehouse = get_in_transit_warehouse("_Test Company")
		item_code = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=7,
			basic_rate=13.37,
			posting_date=add_days(today(), -3),
		)
		transit_entry = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target=transit_warehouse,
			purpose="Material Transfer",
			add_to_transit=1,
			qty=3,
			posting_date=add_days(today(), -1),
			posting_time="10:30:00",
		)

		end_transit_entry = make_stock_in_entry(transit_entry.name)
		end_transit_entry.items[0].t_warehouse = "_Test Warehouse 1 - _TC"
		end_transit_entry.update(
			{"set_posting_time": 1, "posting_date": transit_entry.posting_date, "posting_time": "10:29:59"}
		)
		self.assertRaisesRegex(frappe.ValidationError, "cannot be before", end_transit_entry.save)

		# received at the same time as it was sent
		end_transit_entry.posting_time = "10:30:00"
		end_transit_entry.submit()
		self.assertEqual(end_transit_entry.items[0].valuation_rate, 13.37)

	def test_end_transit_qty_with_inexact_uom_conversion(self):
		company = "_Test Company"
		transit_warehouse = get_in_transit_warehouse(company)
		frappe.get_doc({"doctype": "UOM", "uom_name": "_Test Lb"}).insert(ignore_if_duplicate=True)
		item_code = make_item(
			properties={"is_stock_item": 1, "stock_uom": "Kg"},
			uoms=[{"uom": "_Test Lb", "conversion_factor": 0.45359}],
		).name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=100, basic_rate=100)

		transit_entry = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target=transit_warehouse,
			purpose="Material Transfer",
			add_to_transit=1,
			qty=75,
			basic_rate=100,
			do_not_save=True,
		)
		transit_entry.items[0].uom = "_Test Lb"
		transit_entry.items[0].conversion_factor = 0.45359
		transit_entry.save().submit()

		self.assertEqual(make_stock_in_entry(transit_entry.name).items[0].qty, 75)

	def test_end_transit_after_a_partial_receipt_in_an_inexact_uom(self):
		company = "_Test Company"
		transit_warehouse = get_in_transit_warehouse(company)
		frappe.get_doc({"doctype": "UOM", "uom_name": "_Test Pack"}).insert(ignore_if_duplicate=True)
		item_code = make_item(
			properties={"is_stock_item": 1, "stock_uom": "Kg"},
			uoms=[{"uom": "_Test Pack", "conversion_factor": 2.5004}],
		).name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		transit_entry = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target=transit_warehouse,
			purpose="Material Transfer",
			add_to_transit=1,
			qty=1,
			basic_rate=100,
			do_not_save=True,
		)
		transit_entry.items[0].update({"uom": "_Test Pack", "conversion_factor": 2.5004})
		transit_entry.save().submit()

		for qty in (0.333, None):
			receipt = make_stock_in_entry(transit_entry.name)
			receipt.items[0].t_warehouse = "_Test Warehouse 1 - _TC"
			if qty:
				receipt.items[0].qty = qty
			receipt.save().submit()

		from erpnext.stock.utils import get_stock_balance

		self.assertEqual(get_stock_balance(item_code, transit_warehouse), 0)

	def test_end_transit_qty_with_uom_conversion(self):
		"""transferred_qty is tracked in the stock UOM, so the end transit qty must be converted back."""
		company = "_Test Company"
		source_warehouse = "_Test Warehouse - _TC"
		target_warehouse = "_Test Warehouse 1 - _TC"
		transit_warehouse = get_in_transit_warehouse(company)

		item_code = make_item(
			"_Test Transit UOM Conversion Item",
			{"is_stock_item": 1, "stock_uom": "Nos", "uoms": [{"uom": "Kg", "conversion_factor": 0.5}]},
		).name

		make_stock_entry(item_code=item_code, target=source_warehouse, qty=100, basic_rate=100)

		transit_entry = make_stock_entry(
			item_code=item_code,
			source=source_warehouse,
			target=transit_warehouse,
			purpose="Material Transfer",
			add_to_transit=1,
			qty=10,
			basic_rate=100,
			do_not_save=True,
		)
		transit_entry.items[0].uom = "Kg"
		transit_entry.items[0].conversion_factor = 0.5
		transit_entry.save().submit()
		self.assertEqual(transit_entry.items[0].transfer_qty, 5)

		partial_entry = make_stock_in_entry(transit_entry.name)
		partial_entry.to_warehouse = target_warehouse
		partial_entry.items[0].qty = 4
		partial_entry.items[0].t_warehouse = target_warehouse
		partial_entry.save().submit()

		remaining_entry = make_stock_in_entry(transit_entry.name)
		self.assertEqual(remaining_entry.items[0].uom, "Kg")
		self.assertEqual(remaining_entry.items[0].qty, 6)

		remaining_entry.to_warehouse = target_warehouse
		remaining_entry.items[0].t_warehouse = target_warehouse
		remaining_entry.save().submit()

		self.assertFalse(make_stock_in_entry(transit_entry.name).get("items"))

	def test_end_transit_maps_smallest_remaining_qty(self):
		"""The smallest storable remainder survives binary subtraction, 2.001 - 2 is 0.0009999999999998899."""
		company = "_Test Company"
		source_warehouse = "_Test Warehouse - _TC"
		target_warehouse = "_Test Warehouse 1 - _TC"
		transit_warehouse = get_in_transit_warehouse(company)

		item_code = make_item(
			"_Test Transit Fractional Item", {"is_stock_item": 1, "stock_uom": "Litre"}
		).name
		smallest_qty = 1 / (10 ** frappe.get_precision("Stock Entry Detail", "transfer_qty"))

		make_stock_entry(item_code=item_code, target=source_warehouse, qty=100, basic_rate=100)

		transit_entry = make_stock_entry(
			item_code=item_code,
			source=source_warehouse,
			target=transit_warehouse,
			purpose="Material Transfer",
			add_to_transit=1,
			qty=2 + smallest_qty,
			basic_rate=100,
		)

		partial_entry = make_stock_in_entry(transit_entry.name)
		partial_entry.to_warehouse = target_warehouse
		partial_entry.items[0].qty = 2
		partial_entry.items[0].t_warehouse = target_warehouse
		partial_entry.save().submit()

		remaining_entry = make_stock_in_entry(transit_entry.name)
		self.assertEqual(remaining_entry.items[0].qty, smallest_qty)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_second_end_transit_maps_only_the_serial_and_batch_still_in_transit(self):
		source_warehouse = "_Test Warehouse - _TC"
		target_warehouse = "_Test Warehouse 1 - _TC"
		transit_warehouse = get_in_transit_warehouse("_Test Company")

		batch_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRB-.#####",
			}
		).name
		serial_item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRS-.#####"}
		).name
		make_stock_entry(item_code=batch_item, target=source_warehouse, qty=6, basic_rate=100)
		make_stock_entry(item_code=batch_item, target=source_warehouse, qty=4, basic_rate=100)
		make_stock_entry(item_code=serial_item, target=source_warehouse, qty=10, basic_rate=100)

		def get_entries(bundle):
			return frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": bundle},
				fields=["serial_no", "batch_no", "qty"],
				order_by="idx",
			)

		for item_code in (batch_item, serial_item):
			# the serial nos go out typed in the row, which keeps them after its bundle is made
			typed_serial_nos = {}
			if item_code == serial_item:
				typed_serial_nos = {
					"use_serial_batch_fields": 1,
					"serial_no": "\n".join(
						frappe.get_all("Serial No", {"item_code": item_code}, pluck="serial_no")
					),
				}
			transit_entry = make_stock_entry(
				item_code=item_code,
				source=source_warehouse,
				target=transit_warehouse,
				purpose="Material Transfer",
				add_to_transit=1,
				qty=10,
				basic_rate=100,
				**typed_serial_nos,
			)
			sent = get_entries(transit_entry.items[0].serial_and_batch_bundle)

			# the first receipt takes 4: four serial nos, or the batch that went out with 4
			partial_entry = make_stock_in_entry(transit_entry.name)
			row = partial_entry.items[0]
			row.update({"qty": 4, "t_warehouse": target_warehouse, "serial_and_batch_bundle": None})
			row.use_serial_batch_fields = 1
			if item_code == serial_item:
				row.serial_no = "\n".join(
					frappe.db.get_value("Serial No", entry.serial_no, "serial_no") for entry in sent[:4]
				)
				in_transit = [(entry.serial_no, None, -1) for entry in sent[4:]]
			else:
				row.batch_no = next(entry.batch_no for entry in sent if entry.qty == -4)
				in_transit = [(None, entry.batch_no, -6) for entry in sent if entry.qty == -6]
			partial_entry.save().submit()

			remaining_entry = make_stock_in_entry(transit_entry.name)
			remaining_entry.items[0].t_warehouse = target_warehouse

			self.assertEqual(remaining_entry.items[0].qty, 6)
			self.assertEqual(
				[
					(entry.serial_no, entry.batch_no, entry.qty)
					for entry in get_entries(remaining_entry.items[0].serial_and_batch_bundle)
				],
				in_transit,
			)

			remaining_entry.save().submit()
			self.assertEqual(frappe.db.get_value("Stock Entry", transit_entry.name, "per_transferred"), 100)

	def test_add_to_transit_non_transit_target_warehouse_validation(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		item_code = "_Test Transit Item 2"
		company = "_Test Company"

		create_warehouse("Test Source Warehouse")
		create_warehouse("Test Regular Target Warehouse")

		create_item(
			item_code=item_code,
			is_stock_item=1,
			is_purchase_item=1,
			company=company,
		)

		make_stock_entry(
			item_code=item_code,
			target="Test Source Warehouse - _TC",
			qty=10,
			basic_rate=100,
			expense_account="Stock Adjustment - _TC",
			cost_center="Main - _TC",
		)

		# Submitting or saving with add_to_transit=1 and a non-transit target warehouse must be rejected
		se = frappe.new_doc("Stock Entry")
		se.purpose = "Material Transfer"
		se.stock_entry_type = "Material Transfer"
		se.company = company
		se.from_warehouse = "Test Source Warehouse - _TC"
		se.to_warehouse = "Test Regular Target Warehouse - _TC"
		se.add_to_transit = 1
		se.append(
			"items",
			{
				"item_code": item_code,
				"s_warehouse": "Test Source Warehouse - _TC",
				"t_warehouse": "Test Regular Target Warehouse - _TC",
				"qty": 5,
				"basic_rate": 100,
				"expense_account": "Stock Adjustment - _TC",
				"cost_center": "Main - _TC",
			},
		)
		self.assertRaises(frappe.ValidationError, se.save)

	def test_material_receipt_gl_entry(self):
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")

		mr = make_stock_entry(
			item_code="_Test Item",
			target="Stores - TCP1",
			company=company,
			qty=50,
			basic_rate=100,
			expense_account="Stock Adjustment - TCP1",
		)

		stock_in_hand_account = get_inventory_account(mr.company, mr.get("items")[0].t_warehouse)
		self.check_stock_ledger_entries("Stock Entry", mr.name, [["_Test Item", "Stores - TCP1", 50.0]])

		self.check_gl_entries(
			"Stock Entry",
			mr.name,
			sorted([[stock_in_hand_account, 5000.0, 0.0], ["Stock Adjustment - TCP1", 0.0, 5000.0]]),
		)

		mr.cancel()

		self.assertTrue(
			frappe.db.exists("Stock Ledger Entry", {"voucher_type": "Stock Entry", "voucher_no": mr.name})
		)

		self.assertTrue(frappe.db.exists("GL Entry", {"voucher_type": "Stock Entry", "voucher_no": mr.name}))

	def test_material_issue_gl_entry(self):
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")
		make_stock_entry(
			item_code="_Test Item",
			target="Stores - TCP1",
			company=company,
			qty=50,
			basic_rate=100,
			expense_account="Stock Adjustment - TCP1",
		)

		mi = make_stock_entry(
			item_code="_Test Item",
			source="Stores - TCP1",
			company=company,
			qty=40,
			expense_account="Stock Adjustment - TCP1",
		)

		self.check_stock_ledger_entries("Stock Entry", mi.name, [["_Test Item", "Stores - TCP1", -40.0]])

		stock_in_hand_account = get_inventory_account(mi.company, "Stores - TCP1")
		stock_value_diff = abs(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Stock Entry", "voucher_no": mi.name},
				"stock_value_difference",
			)
		)

		self.check_gl_entries(
			"Stock Entry",
			mi.name,
			sorted(
				[
					[stock_in_hand_account, 0.0, stock_value_diff],
					["Stock Adjustment - TCP1", stock_value_diff, 0.0],
				]
			),
		)
		mi.cancel()

	def test_material_transfer_gl_entry(self):
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")

		item_code = "Hand Sanitizer - 001"
		create_item(
			item_code=item_code,
			is_stock_item=1,
			is_purchase_item=1,
			opening_stock=1000,
			valuation_rate=10,
			company=company,
			warehouse="Stores - TCP1",
		)

		mtn = make_stock_entry(
			item_code=item_code,
			source="Stores - TCP1",
			target="Finished Goods - TCP1",
			qty=45,
			company=company,
		)

		self.check_stock_ledger_entries(
			"Stock Entry",
			mtn.name,
			[[item_code, "Stores - TCP1", -45.0], [item_code, "Finished Goods - TCP1", 45.0]],
		)

		source_warehouse_account = get_inventory_account(mtn.company, mtn.get("items")[0].s_warehouse)

		target_warehouse_account = get_inventory_account(mtn.company, mtn.get("items")[0].t_warehouse)

		if source_warehouse_account == target_warehouse_account:
			# no gl entry as both source and target warehouse has linked to same account.
			self.assertFalse(
				frappe.db.exists("GL Entry", {"voucher_type": "Stock Entry", "voucher_no": mtn.name})
			)

		else:
			stock_value_diff = abs(
				frappe.db.get_value(
					"Stock Ledger Entry",
					{"voucher_type": "Stock Entry", "voucher_no": mtn.name, "warehouse": "Stores - TCP1"},
					"stock_value_difference",
				)
			)

			self.check_gl_entries(
				"Stock Entry",
				mtn.name,
				sorted(
					[
						[source_warehouse_account, 0.0, stock_value_diff],
						[target_warehouse_account, stock_value_diff, 0.0],
					]
				),
			)

		mtn.cancel()

	def test_material_transfer_on_half_cent_moves_no_value(self):
		item_code = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		self.assert_half_cent_transfer_moves_no_value(item_code)

	def test_batch_transfer_on_half_cent_moves_no_value(self):
		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "HCBT-.#####",
			}
		).name
		self.assert_half_cent_transfer_moves_no_value(item_code)

	def test_serial_transfer_without_serial_wise_valuation_on_half_cent_moves_no_value(self):
		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"valuation_method": "Moving Average",
				"has_serial_no": 1,
				"serial_no_series": "HCSN-.#####",
				"use_serial_no_wise_valuation": 0,
			}
		).name
		self.assert_half_cent_transfer_moves_no_value(item_code)

	def assert_half_cent_transfer_moves_no_value(self, item_code):
		receipt = make_stock_entry(
			item_code=item_code, target="_Test Warehouse - _TC", qty=2, basic_rate=10.005
		)
		bundle = receipt.items[0].serial_and_batch_bundle
		has_batch_no, has_serial_no = frappe.get_cached_value(
			"Item", item_code, ["has_batch_no", "has_serial_no"]
		)

		transfer = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			qty=1,
			batch_no=get_batch_from_bundle(bundle) if has_batch_no else None,
			serial_no=get_serial_nos_from_bundle(bundle)[:1] if has_serial_no else None,
		)

		outward, inward = self.get_transfer_leg_values(transfer.name)
		self.assertEqual(flt(inward, 2), -flt(outward, 2))

	def test_half_cent_transfer_moves_no_value_after_target_warehouse_repost(self):
		item_code = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=2,
			basic_rate=10.005,
			posting_date=add_days(today(), -10),
		)
		transfer = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			qty=1,
			posting_date=add_days(today(), -5),
		)
		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse 1 - _TC",
			qty=1,
			basic_rate=7,
			posting_date=add_days(today(), -8),
		)

		outward, inward = self.get_transfer_leg_values(transfer.name)
		self.assertEqual(flt(inward, 2), -flt(outward, 2))

	def get_transfer_leg_values(self, voucher_no):
		return tuple(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": voucher_no, "warehouse": warehouse, "is_cancelled": 0},
				"stock_value_difference",
			)
			for warehouse in ("_Test Warehouse - _TC", "_Test Warehouse 1 - _TC")
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "do_not_use_batchwise_valuation": 0},
	)
	def test_auto_picked_transfer_batches_keep_their_rates(self):
		transfer = self.make_auto_picked_batch_transfer()

		self.assertEqual((transfer.items[0].basic_amount, transfer.items[0].amount), (300, 320))
		self.assertEqual((transfer.total_outgoing_value, transfer.total_incoming_value), (320, 320))
		inward = self.get_inward_transfer_leg(transfer)
		self.assertEqual(inward.incoming_rate, 160)
		self.assertEqual(self.get_batch_rates(inward.serial_and_batch_bundle), [110, 210])

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "do_not_use_batchwise_valuation": 0},
	)
	def test_repost_restores_flattened_transfer_batch_rates(self):
		from erpnext.controllers.stock_controller import create_repost_item_valuation_entry

		transfer = self.make_auto_picked_batch_transfer()
		bundle = self.get_inward_transfer_leg(transfer).serial_and_batch_bundle
		frappe.db.set_value(
			"Serial and Batch Entry",
			{"parent": bundle},
			{"incoming_rate": 160, "stock_value_difference": 160},
		)

		create_repost_item_valuation_entry(
			{
				"voucher_type": transfer.doctype,
				"voucher_no": transfer.name,
				"posting_date": transfer.posting_date,
				"posting_time": transfer.posting_time,
				"company": transfer.company,
			}
		)

		self.assertEqual(self.get_batch_rates(bundle), [110, 210])

	@ERPNextTestSuite.change_settings("Stock Settings", {"do_not_use_batchwise_valuation": 0})
	def test_leftover_draft_bundle_does_not_value_transfer(self):
		transfer, draft, batch_no = self.make_draft_transfer_with_bundle()
		make_stock_entry(
			item_code=transfer.items[0].item_code,
			target=transfer.items[0].s_warehouse,
			qty=10,
			rate=200,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)
		transfer.reload()
		transfer.items[0].update(
			{"serial_and_batch_bundle": None, "use_serial_batch_fields": 1, "batch_no": batch_no}
		)
		transfer.save()
		transfer.submit()

		self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", draft, "docstatus"), 0)
		inward = self.get_inward_transfer_leg(transfer)
		self.assertEqual(self.get_batch_rates(inward.serial_and_batch_bundle), [150])

	@ERPNextTestSuite.change_settings("Stock Settings", {"do_not_use_batchwise_valuation": 0})
	def test_leftover_draft_bundle_does_not_value_receipt(self):
		entry, draft, batch_no = self.make_draft_transfer_with_bundle()
		entry.stock_entry_type = entry.purpose = "Material Receipt"
		entry.items[0].update(
			{
				"s_warehouse": None,
				"serial_and_batch_bundle": None,
				"use_serial_batch_fields": 1,
				"batch_no": batch_no,
				"basic_rate": 200,
				"set_basic_rate_manually": 1,
			}
		)
		entry.save()
		entry.submit()

		self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", draft, "docstatus"), 0)
		inward = self.get_inward_transfer_leg(entry)
		self.assertEqual(inward.stock_value_difference, 1000)
		self.assertEqual(self.get_batch_rates(inward.serial_and_batch_bundle), [200])

	def make_draft_transfer_with_bundle(self):
		source, target = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "LDB-.#####",
			}
		).name
		receipt = make_stock_entry(item_code=item_code, target=source, qty=10, rate=100)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		transfer = make_stock_entry(
			item_code=item_code, source=source, target=target, qty=5, do_not_save=True
		)
		transfer.items[0].use_serial_batch_fields = 0
		transfer.insert()
		draft = add_serial_batch_ledgers(
			[{"batch_no": batch_no, "qty": 5}], transfer.items[0].as_dict(), transfer.as_dict(), source
		)
		transfer.items[0].serial_and_batch_bundle = draft.name
		transfer.save()
		self.assertEqual(self.get_batch_rates(draft.name), [100])
		return transfer, draft.name, batch_no

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "do_not_use_batchwise_valuation": 0},
	)
	def test_additional_cost_follows_auto_picked_transfer_rows(self):
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center

		create_cost_center(
			cost_center_name="_Test APBT Cost Center", company="_Test Company with perpetual inventory"
		)
		cost_centers = ("Main - TCP1", "_Test APBT Cost Center - TCP1")
		transfer = self.make_auto_picked_batch_transfer(
			rates=(100, 300), row_qtys=(1, 1), additional_cost=40, cost_centers=cost_centers
		)

		self.assertEqual([d.amount for d in transfer.items], [110, 330])
		freight = dict(
			frappe.get_all(
				"GL Entry",
				filters={
					"voucher_no": transfer.name,
					"account": transfer.additional_costs[0].expense_account,
					"is_cancelled": 0,
				},
				fields=["cost_center", "credit"],
				as_list=True,
			)
		)
		self.assertEqual(freight, dict(zip(cost_centers, (10, 30), strict=True)))
		inward_values = dict(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": transfer.name, "actual_qty": (">", 0), "is_cancelled": 0},
				fields=["voucher_detail_no", "stock_value_difference"],
				as_list=True,
			)
		)
		self.assertEqual(inward_values, {d.name: d.amount for d in transfer.items})

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "do_not_use_batchwise_valuation": 0},
	)
	def test_transfer_with_picked_and_auto_picked_rows_keeps_batch_qty(self):
		item_code = self.make_batches_at_rates((100, 300), "_Test Warehouse - _TC")
		batches = frappe.get_all("Batch", filters={"item": item_code}, pluck="name", order_by="creation")
		transfer = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			qty=1,
			batch_no=batches[0],
			use_serial_batch_fields=1,
			do_not_save=True,
		)
		transfer.append("items", {**transfer.items[0].as_dict(no_default_fields=True), "batch_no": None})
		transfer.insert()
		transfer.submit()

		self.assertEqual(
			frappe.db.count(
				"Serial and Batch Bundle",
				{"voucher_no": transfer.name, "type_of_transaction": "Inward", "is_cancelled": 0},
			),
			2,
		)
		self.assertEqual([frappe.db.get_value("Batch", batch, "batch_qty") for batch in batches], [1, 1])

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "do_not_use_batchwise_valuation": 0},
	)
	def test_auto_picked_repack_values_finished_good_at_consumed_cost(self):
		raw_material = self.make_batches_at_rates((100, 200, 600), "_Test Warehouse - _TC")
		finished_good = make_item(properties={"is_stock_item": 1}).name
		repack = make_stock_entry(
			item_code=raw_material,
			source="_Test Warehouse - _TC",
			qty=2,
			purpose="Repack",
			use_serial_batch_fields=1,
			do_not_save=True,
		)
		repack.append(
			"items",
			{
				"item_code": finished_good,
				"t_warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"conversion_factor": 1,
				"is_finished_item": 1,
			},
		)
		repack.insert()
		repack.submit()
		repack.reload()

		finished_good_row = repack.items[1]
		self.assertEqual(finished_good_row.amount, 300)
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_detail_no": finished_good_row.name, "is_cancelled": 0},
				"stock_value_difference",
			),
			300,
		)

	def make_batches_at_rates(self, rates, warehouse):
		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "APBT-.#####",
				"valuation_method": "Moving Average",
			}
		).name
		for rate in rates:
			make_stock_entry(
				item_code=item_code, target=warehouse, qty=1, rate=rate, use_serial_batch_fields=1
			)

		return item_code

	def make_auto_picked_batch_transfer(
		self, rates=(100, 200, 300), row_qtys=(2,), additional_cost=20, cost_centers=()
	):
		item_code = self.make_batches_at_rates(rates, "Stores - TCP1")
		transfer = make_stock_entry(
			item_code=item_code,
			source="Stores - TCP1",
			target="Finished Goods - TCP1",
			qty=row_qtys[0],
			use_serial_batch_fields=1,
			do_not_save=True,
		)
		for qty in row_qtys[1:]:
			transfer.append("items", {**transfer.items[0].as_dict(no_default_fields=True), "qty": qty})
		for row, cost_center in zip(transfer.items, cost_centers, strict=False):
			row.cost_center = cost_center
		transfer.append(
			"additional_costs",
			{
				"expense_account": get_default_account(transfer.company, COST_OF_GOODS_SOLD),
				"description": "Freight",
				"amount": additional_cost,
			},
		)
		transfer.insert()
		transfer.submit()
		transfer.reload()
		return transfer

	def get_inward_transfer_leg(self, transfer):
		return frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": transfer.name, "actual_qty": (">", 0), "is_cancelled": 0},
			["incoming_rate", "stock_value_difference", "serial_and_batch_bundle"],
			as_dict=True,
		)

	def get_batch_rates(self, bundle):
		return frappe.get_all(
			"Serial and Batch Entry", filters={"parent": bundle}, pluck="incoming_rate", order_by="idx"
		)

	def test_repack_multiple_fg(self):
		"Test `is_finished_item` for one item repacked into two items."
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=100, basic_rate=100)

		repack = frappe.copy_doc(self.globalTestRecords["Stock Entry"][3])
		repack.posting_date = nowdate()
		repack.posting_time = nowtime()

		repack.items[0].qty = 100.0
		repack.items[0].transfer_qty = 100.0
		repack.items[1].qty = 50.0

		repack.append(
			"items",
			{
				"conversion_factor": 1.0,
				"cost_center": "_Test Cost Center - _TC",
				"doctype": "Stock Entry Detail",
				"expense_account": "Stock Adjustment - _TC",
				"basic_rate": 150,
				"item_code": "_Test Item 2",
				"parentfield": "items",
				"qty": 50.0,
				"stock_uom": "_Test UOM",
				"t_warehouse": "_Test Warehouse - _TC",
				"transfer_qty": 50.0,
				"uom": "_Test UOM",
			},
		)
		repack.set_stock_entry_type()
		for row in repack.items:
			if row.t_warehouse:
				row.set_basic_rate_manually = 1

		repack.insert()

		self.assertEqual(repack.items[1].is_finished_item, 1)
		self.assertEqual(repack.items[2].is_finished_item, 1)

		repack.items[1].is_finished_item = 0
		repack.items[2].is_finished_item = 0

		# must raise error if 0 fg in repack entry
		self.assertRaises(FinishedGoodError, repack.validate_finished_goods)

		repack.delete()  # teardown

	def test_repack_no_change_in_valuation(self):
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=50, basic_rate=100)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="_Test Warehouse - _TC", qty=50, basic_rate=100
		)

		repack = frappe.copy_doc(self.globalTestRecords["Stock Entry"][3])
		repack.posting_date = nowdate()
		repack.posting_time = nowtime()
		repack.set_stock_entry_type()
		repack.insert()
		repack.submit()

		self.check_stock_ledger_entries(
			"Stock Entry",
			repack.name,
			[
				["_Test Item", "_Test Warehouse - _TC", -50.0],
				["_Test Item Home Desktop 100", "_Test Warehouse - _TC", 1],
			],
		)

		self.assertFalse(
			frappe.db.exists("GL Entry", {"voucher_type": "Stock Entry", "voucher_no": repack.name})
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "do_not_use_batchwise_valuation": 0},
	)
	def test_transfer_values_batches_picked_on_submit(self):
		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "POSB-.#####",
				"valuation_method": "Moving Average",
			}
		).name
		for rate in (100, 200, 300):
			make_stock_entry(
				item_code=item_code,
				target="_Test Warehouse - _TC",
				qty=1,
				rate=rate,
				use_serial_batch_fields=1,
			)

		transfer = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			qty=2,
			do_not_save=True,
		)
		transfer.items[0].use_serial_batch_fields = 0
		transfer.insert()
		transfer.submit()
		transfer.reload()

		self.assertEqual((transfer.items[0].basic_rate, transfer.items[0].amount), (150, 300))
		self.assertEqual((transfer.total_outgoing_value, transfer.total_incoming_value), (300, 300))

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"auto_create_serial_and_batch_bundle_for_outward": 1,
			"do_not_use_batchwise_valuation": 0,
			"allow_negative_stock": 0,
		},
	)
	def test_auto_picked_batches_differ_across_rows(self):
		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PABR-.#####",
			}
		).name
		for _ in range(3):
			make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=1, rate=100)

		transfer = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			qty=1,
			do_not_save=True,
		)
		for _ in range(2):
			transfer.append("items", transfer.items[0].as_dict(no_default_fields=True))
		for row in transfer.items:
			row.use_serial_batch_fields = 0
		transfer.insert()
		transfer.submit()

		picked = [get_batch_from_bundle(row.serial_and_batch_bundle) for row in transfer.items]
		self.assertEqual(len(set(picked)), 3)

	def test_batch_split_stock_entry_type(self):
		original_value = frappe.db.get_single_value(
			"Stock Settings", "auto_create_serial_and_batch_bundle_for_outward"
		)
		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 1)
		self.addCleanup(
			frappe.db.set_single_value,
			"Stock Settings",
			"auto_create_serial_and_batch_bundle_for_outward",
			original_value,
		)

		if not frappe.db.exists("Stock Entry Type", "Batch Split"):
			frappe.new_doc("Stock Entry Type", purpose="Repack", batch_split=1).insert(
				set_name="Batch Split", ignore_permissions=True
			)

		warehouse = "_Test Warehouse - _TC"
		rm = make_item(
			"Batch Split Repack RM",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BS-RP-RM-.####",
			},
		).name
		fg = make_item(
			"Batch Split Repack FG",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BS-RP-FG-.####",
			},
		).name

		first_receipt = make_stock_entry(item_code=rm, target=warehouse, qty=30, basic_rate=200)
		first_parent = get_batch_from_bundle(first_receipt.items[0].serial_and_batch_bundle)
		second_receipt = make_stock_entry(item_code=rm, target=warehouse, qty=20, basic_rate=200)
		second_parent = get_batch_from_bundle(second_receipt.items[0].serial_and_batch_bundle)

		repack = frappe.new_doc("Stock Entry")
		repack.stock_entry_type = "Batch Split"
		repack.company = "_Test Company"
		repack.weight_per_piece = 10
		repack.append("items", {"item_code": rm, "qty": 50, "s_warehouse": warehouse})
		repack.append("items", {"item_code": fg, "qty": 50, "t_warehouse": warehouse, "is_finished_item": 1})
		repack.insert()
		repack.submit()

		fg_row = next(row for row in repack.items if row.item_code == fg)
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": fg_row.serial_and_batch_bundle},
			fields=["batch_no", "qty"],
		)

		self.assertEqual(len(entries), 5)
		parent_wise_pieces = {}
		for entry in entries:
			self.assertEqual(flt(entry.qty), 10.0)
			parent = frappe.db.get_value("Batch", entry.batch_no, "parent_batch")
			parent_wise_pieces[parent] = parent_wise_pieces.get(parent, 0) + 1

		self.assertEqual(parent_wise_pieces, {first_parent: 3, second_parent: 2})

		repack.reload()
		repack.cancel()

		for entry in entries:
			self.assertTrue(frappe.db.exists("Batch", entry.batch_no))
			self.assertTrue(frappe.db.get_value("Batch", entry.batch_no, "parent_batch"))

	def test_batch_split_requires_single_batch_input(self):
		if not frappe.db.exists("Stock Entry Type", "Batch Split"):
			frappe.new_doc("Stock Entry Type", purpose="Repack", batch_split=1).insert(
				set_name="Batch Split", ignore_permissions=True
			)

		warehouse = "_Test Warehouse - _TC"
		items = {}
		for suffix in ("RM A", "RM B", "FG C"):
			items[suffix] = make_item(
				f"Batch Split Multi {suffix}",
				{
					"is_stock_item": 1,
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": f"BS-M-{suffix[-1]}-.####",
				},
			).name
			if suffix != "FG C":
				make_stock_entry(item_code=items[suffix], target=warehouse, qty=10, basic_rate=100)

		repack = frappe.new_doc("Stock Entry")
		repack.stock_entry_type = "Batch Split"
		repack.company = "_Test Company"
		repack.weight_per_piece = 10
		repack.append("items", {"item_code": items["RM A"], "qty": 10, "s_warehouse": warehouse})
		repack.append("items", {"item_code": items["RM B"], "qty": 10, "s_warehouse": warehouse})
		repack.append(
			"items", {"item_code": items["FG C"], "qty": 20, "t_warehouse": warehouse, "is_finished_item": 1}
		)
		repack.insert()

		self.assertRaises(frappe.ValidationError, repack.submit)

	def test_batch_split_requires_whole_piece_capacity(self):
		original_value = frappe.db.get_single_value(
			"Stock Settings", "auto_create_serial_and_batch_bundle_for_outward"
		)
		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 1)
		self.addCleanup(
			frappe.db.set_single_value,
			"Stock Settings",
			"auto_create_serial_and_batch_bundle_for_outward",
			original_value,
		)

		if not frappe.db.exists("Stock Entry Type", "Batch Split"):
			frappe.new_doc("Stock Entry Type", purpose="Repack", batch_split=1).insert(
				set_name="Batch Split", ignore_permissions=True
			)

		warehouse = "_Test Warehouse - _TC"
		items = {}
		for suffix in ("RM", "FG"):
			items[suffix] = make_item(
				f"Batch Split Capacity {suffix}",
				{
					"is_stock_item": 1,
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": f"BS-CAP-{suffix}-.####",
				},
			).name

		make_stock_entry(item_code=items["RM"], target=warehouse, qty=25, basic_rate=200)
		make_stock_entry(item_code=items["RM"], target=warehouse, qty=25, basic_rate=200)

		repack = frappe.new_doc("Stock Entry")
		repack.stock_entry_type = "Batch Split"
		repack.company = "_Test Company"
		repack.weight_per_piece = 10
		repack.append("items", {"item_code": items["RM"], "qty": 50, "s_warehouse": warehouse})
		repack.append(
			"items", {"item_code": items["FG"], "qty": 50, "t_warehouse": warehouse, "is_finished_item": 1}
		)
		repack.insert()

		self.assertRaises(frappe.ValidationError, repack.submit)

	def test_additional_cost_without_expense_account_names_row_on_submit(self):
		receipt = make_stock_entry(
			item_code="_Test Item", target="Stores - TCP1", qty=5, basic_rate=100, do_not_save=True
		)
		receipt.append("additional_costs", {"description": "Freight", "amount": 10})
		receipt.insert()

		self.assertRaisesRegex(
			frappe.ValidationError, "Row 1 of Additional Costs: enter an Expense Account", receipt.submit
		)

	def test_repack_with_additional_costs(self):
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")

		make_stock_entry(
			item_code="_Test Item",
			target="Stores - TCP1",
			company=company,
			qty=50,
			basic_rate=100,
			expense_account="Stock Adjustment - TCP1",
		)

		repack = make_stock_entry(company=company, purpose="Repack", do_not_save=True)
		repack.posting_date = nowdate()
		repack.posting_time = nowtime()

		default_expense_account = get_default_account(company, COST_OF_GOODS_SOLD)

		items = get_multiple_items()
		repack.items = []
		for item in items:
			repack.append("items", item)

		repack.set(
			"additional_costs",
			[
				{
					"expense_account": default_expense_account,
					"description": "Actual Operating Cost",
					"amount": 1000,
				},
				{
					"expense_account": default_expense_account,
					"description": "Additional Operating Cost",
					"amount": 200,
				},
			],
		)

		repack.set_stock_entry_type()
		repack.insert()
		repack.submit()

		stock_in_hand_account = get_inventory_account(repack.company, repack.get("items")[1].t_warehouse)
		rm_stock_value_diff = abs(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Stock Entry", "voucher_no": repack.name, "item_code": "_Test Item"},
				"stock_value_difference",
			)
		)

		fg_stock_value_diff = abs(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{
					"voucher_type": "Stock Entry",
					"voucher_no": repack.name,
					"item_code": "_Test Item Home Desktop 100",
				},
				"stock_value_difference",
			)
		)

		stock_value_diff = flt(fg_stock_value_diff - rm_stock_value_diff, 2)

		self.assertEqual(stock_value_diff, 1200)

		self.check_gl_entries(
			"Stock Entry",
			repack.name,
			sorted([[stock_in_hand_account, 1200, 0.0], ["Cost of Goods Sold - TCP1", 0.0, 1200.0]]),
		)

	def test_additional_cost_no_rounding_residual_on_stock_adjustment(self):
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")
		warehouse = "Stores - TCP1"
		items = [
			make_item(f"_Test Addl Cost Rounding {x}", {"is_stock_item": 1}).name for x in ("A", "B", "C")
		]

		for item_code in items:
			make_stock_entry(item_code=item_code, target=warehouse, company=company, qty=100, basic_rate=10)

		transfer = make_stock_entry(company=company, purpose="Material Transfer", do_not_save=True)
		transfer.from_warehouse = warehouse
		transfer.to_warehouse = warehouse
		transfer.items = []
		for item_code in items:
			transfer.append(
				"items",
				{
					"item_code": item_code,
					"qty": 100,
					"s_warehouse": warehouse,
					"t_warehouse": warehouse,
					"uom": "Nos",
					"conversion_factor": 1,
				},
			)
		transfer.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - TCP1",
				"description": "freight",
				"amount": 100,
			},
		)
		transfer.insert()
		transfer.submit()

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Stock Entry", "voucher_no": transfer.name},
			fields=["account", "debit", "credit"],
		)
		gl_map = {}
		for row in gl_entries:
			account = gl_map.setdefault(row.account, frappe._dict(debit=0.0, credit=0.0))
			account.debit += row.debit
			account.credit += row.credit

		self.assertNotIn("Stock Adjustment - TCP1", gl_map)

		stock_in_hand_account = get_inventory_account(company, warehouse)
		self.assertEqual(flt(gl_map[stock_in_hand_account].debit, 2), 100)
		self.assertEqual(flt(gl_map["Expenses Included In Valuation - TCP1"].credit, 2), 100)

	def check_stock_ledger_entries(self, voucher_type, voucher_no, expected_sle):
		expected_sle.sort(key=lambda x: x[1])

		# check stock ledger entries
		sle = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": voucher_type, "voucher_no": voucher_no},
			fields=["item_code", "warehouse", "actual_qty"],
			order_by="item_code, warehouse, actual_qty",
			as_list=True,
		)
		self.assertTrue(sle)
		sle = sorted(sle, key=lambda x: x[1])

		for i, sle_value in enumerate(sle):
			self.assertEqual(expected_sle[i][0], sle_value[0])
			self.assertEqual(expected_sle[i][1], sle_value[1])
			self.assertEqual(expected_sle[i][2], sle_value[2])

	def check_gl_entries(self, voucher_type, voucher_no, expected_gl_entries):
		expected_gl_entries.sort(key=lambda x: x[0])

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": voucher_type, "voucher_no": voucher_no},
			fields=["account", "debit", "credit"],
			order_by="account asc, debit asc",
			as_list=True,
		)

		self.assertTrue(gl_entries)
		gl_entries = sorted(gl_entries, key=lambda x: x[0])
		for i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gl_entries[i][0], gle[0])
			self.assertEqual(expected_gl_entries[i][1], gle[1])
			self.assertEqual(expected_gl_entries[i][2], gle[2])

	def test_serial_no_not_reqd(self):
		se = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0])
		se.get("items")[0].serial_no = "ABCD"

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": se.get("items")[0].item_code,
					"warehouse": se.get("items")[0].t_warehouse,
					"company": se.company,
					"qty": 2,
					"voucher_type": "Stock Entry",
					"serial_nos": ["ABCD"],
					"posting_date": se.posting_date,
					"posting_time": se.posting_time,
					"do_not_save": True,
				}
			)
		)

		self.assertRaises(frappe.ValidationError, bundle_id.make_serial_and_batch_bundle)

	def test_serial_no_reqd(self):
		se = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0])
		se.get("items")[0].item_code = "_Test Serialized Item"
		se.get("items")[0].qty = 2
		se.get("items")[0].transfer_qty = 2

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": se.get("items")[0].item_code,
					"warehouse": se.get("items")[0].t_warehouse,
					"company": se.company,
					"qty": 2,
					"voucher_type": "Stock Entry",
					"posting_date": se.posting_date,
					"posting_time": se.posting_time,
					"do_not_save": True,
				}
			)
		)

		self.assertRaises(frappe.ValidationError, bundle_id.make_serial_and_batch_bundle)

	def test_serial_no_qty_less(self):
		se = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0])
		se.get("items")[0].item_code = "_Test Serialized Item"
		se.get("items")[0].qty = 2
		se.get("items")[0].serial_no = "ABCD"
		se.get("items")[0].transfer_qty = 2

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": se.get("items")[0].item_code,
					"warehouse": se.get("items")[0].t_warehouse,
					"company": se.company,
					"qty": 2,
					"serial_nos": ["ABCD"],
					"voucher_type": "Stock Entry",
					"posting_date": se.posting_date,
					"posting_time": se.posting_time,
					"do_not_save": True,
				}
			)
		)

		self.assertRaises(frappe.ValidationError, bundle_id.make_serial_and_batch_bundle)

	def test_serial_no_transfer_in(self):
		serial_nos = ["ABCD1", "EFGH1"]
		for serial_no in serial_nos:
			if not frappe.db.exists(
				"Serial No", {"item_code": "_Test Serialized Item", "serial_no": serial_no}
			):
				doc = frappe.new_doc("Serial No")
				doc.serial_no = serial_no
				doc.item_code = "_Test Serialized Item"
				doc.company = "_Test Company"
				doc.insert(ignore_permissions=True)

		serial_nos = [
			frappe.db.get_value(
				"Serial No", {"item_code": "_Test Serialized Item", "serial_no": number}, "name"
			)
			for number in serial_nos
		]
		se = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0])
		se.get("items")[0].item_code = "_Test Serialized Item"
		se.get("items")[0].qty = 2
		se.get("items")[0].transfer_qty = 2
		se.set_stock_entry_type()

		se.get("items")[0].serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": se.get("items")[0].item_code,
					"warehouse": se.get("items")[0].t_warehouse,
					"company": se.company,
					"qty": 2,
					"voucher_type": "Stock Entry",
					"serial_nos": serial_nos,
					"posting_date": se.posting_date,
					"posting_time": se.posting_time,
					"do_not_submit": True,
				}
			)
		).name

		se.insert()
		se.submit()

		self.assertTrue(frappe.db.get_value("Serial No", serial_nos[0], "warehouse"))
		self.assertTrue(frappe.db.get_value("Serial No", serial_nos[1], "warehouse"))

		se.cancel()
		self.assertFalse(frappe.db.get_value("Serial No", serial_nos[0], "warehouse"))

	def test_serial_by_series(self):
		se = make_serialized_item(self)

		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)

		self.assertTrue(frappe.db.exists("Serial No", serial_nos[0]))
		self.assertTrue(frappe.db.exists("Serial No", serial_nos[1]))

		return se, serial_nos

	def test_serial_move(self):
		se = make_serialized_item(self)
		serial_no = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)[0]
		with patch.dict(frappe.flags, {"use_serial_and_batch_fields": True}):
			se = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0])
			se.purpose = "Material Transfer"
			se.get("items")[0].item_code = "_Test Serialized Item With Series"
			se.get("items")[0].qty = 1
			se.get("items")[0].transfer_qty = 1
			se.get("items")[0].serial_no = frappe.db.get_value("Serial No", serial_no, "serial_no")
			se.get("items")[0].s_warehouse = "_Test Warehouse - _TC"
			se.get("items")[0].t_warehouse = "_Test Warehouse 1 - _TC"
			se.set_stock_entry_type()
			se.insert()
			se.submit()
			self.assertTrue(
				frappe.db.get_value("Serial No", serial_no, "warehouse"), "_Test Warehouse 1 - _TC"
			)

			se.cancel()
			self.assertTrue(frappe.db.get_value("Serial No", serial_no, "warehouse"), "_Test Warehouse - _TC")

	def test_serial_cancel(self):
		se, serial_nos = self.test_serial_by_series()
		se.load_from_db()
		serial_no = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)[0]

		se.cancel()
		self.assertFalse(frappe.db.get_value("Serial No", serial_no, "warehouse"))

	def test_serial_batch_item_stock_entry(self):
		"""
		Behaviour: 1) Submit Stock Entry (Receipt) with Serial & Batched Item
		2) Cancel same Stock Entry
		Expected Result: 1) Batch is created with Reference in Serial No
		2) Batch is deleted and Serial No is Inactive
		"""
		from erpnext.stock.doctype.batch.batch import get_batch_qty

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

		se = make_stock_entry(item_code=item.item_code, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		serial_no = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)[0]
		batch_qty = get_batch_qty(batch_no, "_Test Warehouse - _TC", item.item_code)

		batch_in_serial_no = frappe.db.get_value("Serial No", serial_no, "batch_no")
		self.assertEqual(batch_in_serial_no, batch_no)

		self.assertEqual(batch_qty, 1)

		se.cancel()

		batch_in_serial_no = frappe.db.get_value("Serial No", serial_no, "batch_no")
		self.assertEqual(frappe.db.get_value("Serial No", serial_no, "warehouse"), None)

	def test_warehouse_company_validation(self):
		frappe.db.get_value("Warehouse", "_Test Warehouse 2 - _TC1", "company")
		frappe.get_doc("User", "test2@example.com").add_roles(
			"Sales User", "Sales Manager", "Stock User", "Stock Manager"
		)
		with self.set_user("test2@example.com"):
			from erpnext.stock.utils import InvalidWarehouseCompany

			st1 = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0])
			st1.get("items")[0].t_warehouse = "_Test Warehouse 2 - _TC1"
			st1.set_stock_entry_type()
			self.assertRaises(InvalidWarehouseCompany, st1.insert)

	def test_warehouse_of_other_company_is_not_priced(self):
		from erpnext.stock.utils import InvalidWarehouseCompany

		item_code = make_item("_Test Steel Rod", {"is_stock_item": 1}).name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=40, basic_rate=123.45)

		def new_material_issue(warehouse):
			entry = make_stock_entry(
				item_code=item_code, source=warehouse, qty=1, company="_Test Company", do_not_save=True
			)
			entry.items[0].basic_rate = 0
			return entry

		own_entry = new_material_issue("_Test Warehouse - _TC")
		own_entry.get_stock_and_rate()
		self.assertEqual(own_entry.items[0].basic_rate, 123.45)
		own_entry.insert()
		self.assertEqual(own_entry.items[0].basic_rate, 123.45)

		other_entry = new_material_issue("_Test Warehouse 2 - _TC1")
		self.assertRaises(InvalidWarehouseCompany, other_entry.get_stock_and_rate)
		self.assertRaises(InvalidWarehouseCompany, other_entry.insert)

	# permission tests
	def test_warehouse_user(self):
		add_user_permission("Warehouse", "_Test Warehouse 1 - _TC", "test@example.com")
		add_user_permission("Warehouse", "_Test Warehouse 2 - _TC1", "test2@example.com")
		add_user_permission("Company", "_Test Company 1", "test2@example.com")
		test_user = frappe.get_doc("User", "test@example.com")
		test_user.add_roles("Sales User", "Sales Manager", "Stock User")
		test_user.remove_roles("Stock Manager", "System Manager")

		frappe.get_doc("User", "test2@example.com").add_roles(
			"Sales User", "Sales Manager", "Stock User", "Stock Manager"
		)

		st1 = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0])
		st1.company = "_Test Company 1"

		with self.set_user("test@example.com"):
			st1.get("items")[0].t_warehouse = "_Test Warehouse 2 - _TC1"
			self.assertRaises(frappe.PermissionError, st1.insert)

		test_user.add_roles("System Manager")

		with self.set_user("test2@example.com"):
			st1 = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0])
			st1.company = "_Test Company 1"
			st1.get("items")[0].t_warehouse = "_Test Warehouse 2 - _TC1"
			st1.get("items")[0].expense_account = "Stock Adjustment - _TC1"
			st1.get("items")[0].cost_center = "Main - _TC1"
			st1.set_stock_entry_type()
			st1.insert()
			st1.submit()
			st1.cancel()

		remove_user_permission("Warehouse", "_Test Warehouse 1 - _TC", "test@example.com")
		remove_user_permission("Warehouse", "_Test Warehouse 2 - _TC1", "test2@example.com")
		remove_user_permission("Company", "_Test Company 1", "test2@example.com")

	def test_freeze_stocks(self):
		frappe.db.set_single_value("Stock Settings", "stock_auth_role", "")

		# test freeze_stocks_upto
		frappe.db.set_single_value("Stock Settings", "stock_frozen_upto", add_days(nowdate(), 5))
		se = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0]).insert()
		self.assertRaises(StockFreezeError, se.submit)

		frappe.db.set_single_value("Stock Settings", "stock_frozen_upto", "")

		# test freeze_stocks_upto_days
		frappe.db.set_single_value("Stock Settings", "stock_frozen_upto_days", -1)
		se = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0])
		se.set_posting_time = 1
		se.posting_date = nowdate()
		se.set_stock_entry_type()
		se.insert()
		self.assertRaises(StockFreezeError, se.submit)
		frappe.db.set_single_value("Stock Settings", "stock_frozen_upto_days", 0)

	def test_work_order(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as _make_stock_entry,
		)

		bom_no, bom_operation_cost = frappe.db.get_value(
			"BOM",
			{"item": "_Test FG Item 2", "is_default": 1, "docstatus": 1},
			["name", "base_operating_cost"],
		)

		work_order = frappe.new_doc("Work Order")
		work_order.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": "_Test FG Item 2",
				"bom_no": bom_no,
				"qty": 1.0,
				"stock_uom": "_Test UOM",
				"wip_warehouse": "_Test Warehouse - _TC",
				"additional_operating_cost": 1000,
			}
		)
		work_order.insert()
		work_order.submit()

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=50, basic_rate=100)
		make_stock_entry(item_code="_Test Item 2", target="_Test Warehouse - _TC", qty=50, basic_rate=20)

		stock_entry = _make_stock_entry(work_order.name, "Manufacture", 1)

		rm_cost = 0
		for d in stock_entry.get("items"):
			if d.item_code != "_Test FG Item 2":
				rm_cost += flt(d.amount)
		fg_cost = next(filter(lambda x: x.item_code == "_Test FG Item 2", stock_entry.get("items"))).amount
		self.assertEqual(fg_cost, flt(rm_cost + bom_operation_cost + work_order.additional_operating_cost, 2))

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 3})
	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_material_transfer_for_manufacture_qty_precision(self):
		from erpnext.stock.doctype.stock_entry.services.material_transfer import (
			MaterialTransferForManufactureStockEntry,
		)

		work_order = frappe.new_doc("Work Order")
		work_order.append(
			"required_items",
			{
				"item_code": "_Test Item",
				"required_qty": 33.876,
				"transferred_qty": 33.875,
			},
		)

		stock_entry = frappe.new_doc("Stock Entry")
		stock_entry.work_order = "Test Work Order"
		stock_entry.append(
			"items",
			{
				"item_code": "_Test Item",
				"s_warehouse": "_Test Warehouse - _TC",
				"qty": 0.001,
				"uom": "Nos",
			},
		)

		service = MaterialTransferForManufactureStockEntry(stock_entry)
		service._wo_doc = work_order
		service._validate_no_excess_transfer()

		stock_entry.items[0].qty = 0.002
		with self.assertRaises(frappe.ValidationError):
			service._validate_no_excess_transfer()

	def test_tracked_consumption_deducts_matching_attribution_bucket(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import ManufactureStockEntry

		service = ManufactureStockEntry(frappe._dict())
		serial_buckets = [
			frappe._dict(qty=2, serial_nos=["SERIAL-1", "SERIAL-2"]),
			frappe._dict(qty=2, serial_nos=["SERIAL-3", "SERIAL-4"]),
		]
		service._deduct_consumed_serial_nos(serial_buckets, ["SERIAL-3"])
		self.assertEqual([bucket.qty for bucket in serial_buckets], [2, 1])
		self.assertEqual(serial_buckets[1].serial_nos, ["SERIAL-4"])

		batch_buckets = [
			frappe._dict(qty=2, batches={"BATCH-1": 2}),
			frappe._dict(qty=3, batches={"BATCH-2": 3}),
		]
		service._deduct_consumed_batch_qty(batch_buckets, "BATCH-2", 1)
		self.assertEqual([bucket.qty for bucket in batch_buckets], [2, 2])
		self.assertEqual(batch_buckets[1].batches["BATCH-2"], 2)

	def test_consumption_prefers_exact_attribution_bucket(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import ManufactureStockEntry

		service = ManufactureStockEntry(frappe._dict())
		alternative = frappe._dict(original_item="REQUIRED-ITEM")
		direct = frappe._dict(original_item=None)
		service.available_materials = frappe._dict(
			{("ITEM", "WIP", "REQUIRED-ITEM"): alternative, ("ITEM", "WIP", None): direct}
		)

		legacy_row = frappe._dict(item_code="ITEM", warehouse="WIP", original_item=None)
		self.assertEqual(service._get_available_buckets(legacy_row), [direct, alternative])

		attributed_row = frappe._dict(item_code="ITEM", warehouse="WIP", original_item="REQUIRED-ITEM")
		self.assertEqual(service._get_available_buckets(attributed_row), [alternative])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_work_order_manufacture_with_material_consumption(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as _make_stock_entry,
		)

		bom_no = frappe.db.get_value("BOM", {"item": "_Test FG Item", "is_default": 1, "docstatus": 1})

		work_order = frappe.new_doc("Work Order")
		work_order.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": "_Test FG Item",
				"bom_no": bom_no,
				"qty": 1.0,
				"stock_uom": "_Test UOM",
				"wip_warehouse": "_Test Warehouse - _TC",
			}
		)
		work_order.insert()
		work_order.submit()

		make_stock_entry(item_code="_Test Item", target="Stores - _TC", qty=10, basic_rate=5000.0)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="Stores - _TC", qty=10, basic_rate=1000.0
		)

		s = frappe.get_doc(_make_stock_entry(work_order.name, "Material Transfer for Manufacture", 1))
		for d in s.get("items"):
			d.s_warehouse = "Stores - _TC"
		s.insert()
		s.submit()

		# When Stock Entry has RM and FG
		s = frappe.get_doc(_make_stock_entry(work_order.name, "Manufacture", 1))
		s.save()
		rm_cost = 0
		for d in s.get("items"):
			if d.s_warehouse:
				rm_cost += d.amount
		fg_cost = next(filter(lambda x: x.item_code == "_Test FG Item", s.get("items"))).amount
		secondary_item_cost = next(
			x.amount for x in s.get("items") if x.secondary_item_type or x.valuation_type
		)

		self.assertEqual(fg_cost, flt(rm_cost - secondary_item_cost, 2))

		# When Stock Entry has only FG + Scrap
		s.items.pop(0)
		s.items.pop(0)
		s.submit()

		rm_cost = 0
		for d in s.get("items"):
			if d.s_warehouse:
				rm_cost += d.amount
		self.assertEqual(rm_cost, 0)
		expected_fg_cost = s.get_basic_rate_for_manufactured_item(1)
		fg_cost = next(filter(lambda x: x.item_code == "_Test FG Item", s.get("items"))).amount
		self.assertEqual(flt(fg_cost, 2), flt(expected_fg_cost, 2))

	def test_variant_work_order(self):
		bom_no = frappe.db.get_value("BOM", {"item": "_Test Variant Item", "is_default": 1, "docstatus": 1})

		make_item_variant()  # make variant of _Test Variant Item if absent

		work_order = frappe.new_doc("Work Order")
		work_order.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": "_Test Variant Item-S",
				"bom_no": bom_no,
				"qty": 1.0,
				"stock_uom": "_Test UOM",
				"wip_warehouse": "_Test Warehouse - _TC",
				"skip_transfer": 1,
			}
		)
		# no operations, so manufacture needs no job cards
		work_order.get_items_and_operations_from_bom()
		work_order.operations = []
		work_order.insert()
		work_order.submit()

		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry

		stock_entry = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
		stock_entry.insert()
		self.assertIn("_Test Variant Item-S", [d.item_code for d in stock_entry.items])

	def test_nagative_stock_for_batch(self):
		item = make_item(
			"_Test Batch Negative Item",
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "B-BATCH-.##",
				"is_stock_item": 1,
			},
		)

		receipt = make_stock_entry(
			item_code=item.name, target="_Test Warehouse - _TC", qty=50, basic_rate=100
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		ste = frappe.new_doc("Stock Entry")
		ste.purpose = "Material Issue"
		ste.company = "_Test Company"
		for qty in [50, 20, 30]:
			ste.append(
				"items",
				{
					"item_code": item.name,
					"s_warehouse": "_Test Warehouse - _TC",
					"use_serial_batch_fields": 1,
					"batch_no": batch_no,
					"qty": qty,
					"uom": item.stock_uom,
					"stock_uom": item.stock_uom,
					"conversion_factor": 1,
					"transfer_qty": qty,
				},
			)

		ste.set_stock_entry_type()
		ste.insert()
		make_stock_entry(item_code=item.name, target="_Test Warehouse - _TC", qty=50, basic_rate=100)

		self.assertRaises(frappe.ValidationError, ste.submit)

	def test_manufacture_entry_with_valuation_rate_secondary_item(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as _make_stock_entry,
		)

		for same_item in (False, True):
			with self.subTest(same_item=same_item):
				fg_item = make_item(properties={"is_stock_item": 1}).name
				rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
				scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 50}).name
				by_product = scrap_item if same_item else make_item(properties={"is_stock_item": 1}).name

				make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

				bom_doc = frappe.new_doc("BOM")
				bom_doc.item = fg_item
				bom_doc.quantity = 1
				bom_doc.company = "_Test Company"
				bom_doc.currency = "INR"
				bom_doc.append(
					"items",
					{
						"item_code": rm_item,
						"qty": 10,
						"rate": 100.0,
						"source_warehouse": "_Test Warehouse - _TC",
					},
				)
				bom_doc.append(
					"secondary_items",
					{
						"item_code": scrap_item,
						"secondary_item_type": "Scrap",
						"qty": 2,
						"valuation_type": "Valuation Rate",
					},
				)
				bom_doc.append(
					"secondary_items",
					{
						"item_code": by_product,
						"secondary_item_type": "By-Product",
						"qty": 1,
						"cost": 90,
						"valuation_type": "Manual",
					},
				)
				bom_doc.save()
				bom_doc.submit()

				work_order = frappe.new_doc("Work Order")
				work_order.update(
					{
						"company": "_Test Company",
						"fg_warehouse": "_Test Warehouse 1 - _TC",
						"production_item": fg_item,
						"bom_no": bom_doc.name,
						"qty": 1.0,
						"stock_uom": frappe.db.get_value("Item", fg_item, "stock_uom"),
						"skip_transfer": 1,
					}
				)
				work_order.get_items_and_operations_from_bom()
				work_order.submit()

				entry = frappe.get_doc(_make_stock_entry(work_order.name, "Manufacture", 1))
				entry.insert()
				self.assertEqual(len([d for d in entry.items if not d.s_warehouse]), 3)

				rm_cost = sum(d.basic_amount for d in entry.items if d.s_warehouse)
				self.assertEqual(rm_cost, 1000)

				# the valuation rate and manual rows take their own cost; the finished good takes the rest
				scrap_row = next(d for d in entry.items if d.valuation_type == "Valuation Rate")
				self.assertEqual(scrap_row.basic_rate, 50)
				self.assertEqual(scrap_row.basic_amount, 100)

				by_product_row = next(d for d in entry.items if d.secondary_item_type == "By-Product")
				self.assertEqual(by_product_row.basic_amount, 90)

				fg_row = next(d for d in entry.items if d.is_finished_item)
				self.assertEqual(fg_row.basic_amount, 810)

				incoming_cost = sum(d.basic_amount for d in entry.items if not d.s_warehouse)
				self.assertEqual(incoming_cost, rm_cost)

				# a stale rate, e.g. fetched before the target warehouse was set, must not stick
				scrap_row.basic_rate = 999
				entry.save()
				scrap_row = next(d for d in entry.items if d.valuation_type == "Valuation Rate")
				self.assertEqual(scrap_row.basic_rate, 50)

	def test_secondary_item_cost_allocation_with_split_rows(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		co_product = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		warehouse = "_Test Warehouse - _TC"
		target_warehouse = "_Test Warehouse 1 - _TC"

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"quantity": 1,
				"company": "_Test Company",
				"currency": "INR",
				"items": [{"item_code": rm_item, "qty": 10, "rate": 100}],
				"secondary_items": [
					{
						"item_code": co_product,
						"qty": 2,
						"secondary_item_type": "Co-Product",
						"valuation_type": "% of Component Cost",
						"cost_allocation_per": 20,
					}
				],
			}
		).insert()
		bom.submit()
		self.assertEqual(bom.cost_allocation_per, 80)

		for purpose in ("Manufacture", "Repack"):
			for quantities in ((2,), (1, 1), (0.5, 1.5)):
				with self.subTest(purpose=purpose, quantities=quantities):
					make_stock_entry(item_code=rm_item, target=warehouse, qty=10, basic_rate=100)
					entry = frappe.get_doc(
						{
							"doctype": "Stock Entry",
							"purpose": purpose,
							"stock_entry_type": purpose,
							"company": "_Test Company",
							"from_bom": 1,
							"bom_no": bom.name,
							"fg_completed_qty": 1,
							"from_warehouse": warehouse,
							"to_warehouse": target_warehouse,
						}
					)
					entry.get_items()
					co_product_row = next(d for d in entry.items if d.bom_secondary_item)
					co_product_row.qty = quantities[0]
					if len(quantities) > 1:
						entry.append(
							"items",
							{
								**co_product_row.as_dict(no_default_fields=True),
								"qty": quantities[1],
								"t_warehouse": warehouse,
							},
						)
					entry.insert()
					entry.submit()
					entry.reload()

					fg_row = next(d for d in entry.items if d.is_finished_item)
					self.assertEqual(fg_row.basic_amount, 800)
					for row in entry.items:
						if row.bom_secondary_item:
							self.assertEqual(row.basic_rate, 100)
							self.assertEqual(row.basic_amount, row.transfer_qty * 100)
						self.assertEqual(
							frappe.db.get_value(
								"Stock Ledger Entry",
								{"voucher_detail_no": row.name, "is_cancelled": 0},
								"stock_value_difference",
							),
							-row.amount if row.s_warehouse else row.amount,
						)
					self.assertEqual(entry.total_incoming_value, 1000)
					self.assertEqual(entry.total_outgoing_value, 1000)
					self.assertEqual(entry.value_difference, 0)

	def test_manufacture_entry_with_manual_secondary_item(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as _make_stock_entry,
		)

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		by_product = make_item(properties={"is_stock_item": 1}).name

		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		bom_doc = frappe.new_doc("BOM")
		bom_doc.item = fg_item
		bom_doc.quantity = 1
		bom_doc.company = "_Test Company"
		bom_doc.currency = "INR"
		bom_doc.append(
			"items",
			{"item_code": rm_item, "qty": 10, "rate": 100.0, "source_warehouse": "_Test Warehouse - _TC"},
		)
		bom_doc.append(
			"secondary_items",
			{
				"item_code": by_product,
				"secondary_item_type": "By-Product",
				"qty": 2,
				"valuation_type": "Manual",
				"cost": 120,
			},
		)
		bom_doc.save()
		bom_doc.submit()

		work_order = frappe.new_doc("Work Order")
		work_order.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": fg_item,
				"bom_no": bom_doc.name,
				"qty": 1.0,
				"stock_uom": frappe.db.get_value("Item", fg_item, "stock_uom"),
				"skip_transfer": 1,
			}
		)
		work_order.get_items_and_operations_from_bom()
		work_order.submit()

		entry = frappe.get_doc(_make_stock_entry(work_order.name, "Manufacture", 1))
		entry.insert()

		# the manual row starts at the BOM cost per unit and is deducted from the FG
		manual_row = next(d for d in entry.items if d.valuation_type == "Manual")
		self.assertEqual(manual_row.set_basic_rate_manually, 1)
		self.assertEqual(manual_row.basic_rate, 60)
		self.assertEqual(manual_row.basic_amount, 120)
		fg_row = next(d for d in entry.items if d.is_finished_item)
		self.assertEqual(fg_row.basic_amount, 880)

		# the user's own rate reprices the row and the finished good
		manual_row.basic_rate = 100
		entry.save()
		fg_row = next(d for d in entry.items if d.is_finished_item)
		self.assertEqual(fg_row.basic_amount, 800)

		# a manual cost above the consumed cost would turn the finished good negative
		manual_row = next(d for d in entry.items if d.valuation_type == "Manual")
		manual_row.basic_rate = 600
		self.assertRaises(frappe.ValidationError, entry.save)

	def test_manual_secondary_item_of_foreign_currency_bom_uses_company_currency_cost(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as _make_stock_entry,
		)

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		by_product = make_item(properties={"is_stock_item": 1}).name

		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		bom_doc = frappe.new_doc("BOM")
		bom_doc.item = fg_item
		bom_doc.quantity = 1
		bom_doc.company = "_Test Company"
		bom_doc.currency = "USD"
		bom_doc.conversion_rate = 80
		bom_doc.append(
			"items",
			{"item_code": rm_item, "qty": 10, "rate": 1.25, "source_warehouse": "_Test Warehouse - _TC"},
		)
		bom_doc.append(
			"secondary_items",
			{
				"item_code": by_product,
				"secondary_item_type": "By-Product",
				"qty": 2,
				"valuation_type": "Manual",
				"cost": 1.5,
			},
		)
		bom_doc.save()
		bom_doc.submit()
		self.assertEqual(bom_doc.secondary_items[0].base_cost, 120)

		work_order = frappe.new_doc("Work Order")
		work_order.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": fg_item,
				"bom_no": bom_doc.name,
				"qty": 1.0,
				"stock_uom": frappe.db.get_value("Item", fg_item, "stock_uom"),
				"skip_transfer": 1,
			}
		)
		work_order.get_items_and_operations_from_bom()
		work_order.submit()

		entry = frappe.get_doc(_make_stock_entry(work_order.name, "Manufacture", 1))
		entry.insert()

		# the manual cost is in usd on the bom but the stock entry rate is in inr
		manual_row = next(d for d in entry.items if d.valuation_type == "Manual")
		self.assertEqual(manual_row.set_basic_rate_manually, 1)
		self.assertEqual(manual_row.basic_rate, 60)
		self.assertEqual(manual_row.basic_amount, 120)
		fg_row = next(d for d in entry.items if d.is_finished_item)
		self.assertEqual(fg_row.basic_amount, 880)

	def test_manual_secondary_item_from_job_card_of_foreign_currency_bom(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		warehouse = "Stores - _TC"
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		by_product = make_item(properties={"is_stock_item": 1}).name

		bom_doc = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg_item,
			quantity=1,
			currency="USD",
			conversion_rate=80,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		bom_doc.append("items", {"item_code": rm_item, "qty": 1, "rate": 1.25, "operation_row_id": 1})
		bom_doc.append(
			"secondary_items",
			{
				"item_code": by_product,
				"secondary_item_type": "By-Product",
				"qty": 1,
				"valuation_type": "Manual",
				"cost": 0.5,
			},
		)

		operation = {
			"operation": "_Test Manual Secondary Op",
			"workstation": "_Test Workstation A",
			"finished_good": fg_item,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		make_workstation(operation)
		make_operation(operation)
		bom_doc.append("operations", operation)
		bom_doc.insert()
		bom_doc.submit()
		self.assertEqual(bom_doc.secondary_items[0].base_cost, 40)

		work_order = make_wo_order_test_record(
			item=fg_item,
			qty=2,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=bom_doc.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm_item, target=warehouse, qty=10, basic_rate=100)

		job_card = frappe.get_doc(
			"Job Card", frappe.db.get_value("Job Card", {"work_order": work_order.name}, "name")
		)
		job_card.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 2},
		)
		job_card.save()
		job_card.submit()

		entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		manual_row = next(d for d in entry.items if d.item_code == by_product)
		self.assertEqual(manual_row.valuation_type, "Manual")
		self.assertEqual(manual_row.set_basic_rate_manually, 1)
		self.assertEqual(manual_row.qty, 2)
		self.assertEqual(manual_row.basic_rate, 40)

	def test_repack_entry_with_valuation_rate_secondary_item(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 50}).name

		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		bom_doc = frappe.new_doc("BOM")
		bom_doc.item = fg_item
		bom_doc.quantity = 1
		bom_doc.company = "_Test Company"
		bom_doc.currency = "INR"
		bom_doc.append("items", {"item_code": rm_item, "qty": 10, "rate": 100.0})
		bom_doc.append(
			"secondary_items",
			{
				"item_code": scrap_item,
				"secondary_item_type": "Scrap",
				"qty": 2,
				"valuation_type": "Valuation Rate",
			},
		)
		bom_doc.save()
		bom_doc.submit()

		entry = frappe.new_doc("Stock Entry")
		entry.company = "_Test Company"
		entry.purpose = "Repack"
		entry.set_stock_entry_type()
		entry.from_bom = 1
		entry.bom_no = bom_doc.name
		entry.fg_completed_qty = 1
		entry.from_warehouse = "_Test Warehouse - _TC"
		entry.to_warehouse = "_Test Warehouse 1 - _TC"
		entry.get_items()
		entry.insert()

		# the repacked good absorbs the consumed cost net of the own-cost rows
		scrap_row = next(d for d in entry.items if d.valuation_type == "Valuation Rate")
		self.assertEqual(scrap_row.basic_amount, 100)
		fg_row = next(d for d in entry.items if d.is_finished_item)
		self.assertEqual(fg_row.basic_amount, 900)

		outgoing = sum(d.basic_amount for d in entry.items if d.s_warehouse)
		incoming = sum(d.basic_amount for d in entry.items if not d.s_warehouse)
		self.assertEqual(incoming, outgoing)

	def test_bomless_manufacture_entry_secondary_valuation_types(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 50}).name
		manual_item = make_item(properties={"is_stock_item": 1}).name

		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		entry = frappe.new_doc("Stock Entry")
		entry.company = "_Test Company"
		entry.purpose = "Manufacture"
		entry.set_stock_entry_type()
		entry.fg_completed_qty = 1
		entry.append("items", stock_entry_row(rm_item, 10, s_warehouse="_Test Warehouse - _TC"))
		entry.append(
			"items",
			stock_entry_row(fg_item, 1, t_warehouse="_Test Warehouse 1 - _TC", is_finished_item=1),
		)
		entry.append(
			"items",
			stock_entry_row(
				scrap_item, 2, t_warehouse="_Test Warehouse 1 - _TC", secondary_item_type="Scrap"
			),
		)
		entry.append(
			"items",
			stock_entry_row(
				manual_item,
				1,
				t_warehouse="_Test Warehouse 1 - _TC",
				secondary_item_type="By-Product",
				valuation_type="Manual",
				basic_rate=70,
			),
		)
		entry.insert()

		# without a BOM link, the valuation type defaults to Valuation Rate
		scrap_row = next(d for d in entry.items if d.item_code == scrap_item)
		self.assertEqual(scrap_row.valuation_type, "Valuation Rate")
		self.assertEqual(scrap_row.basic_rate, 50)

		# a manual row keeps the user's rate
		manual_row = next(d for d in entry.items if d.item_code == manual_item)
		self.assertTrue(manual_row.set_basic_rate_manually)
		self.assertEqual(manual_row.basic_amount, 70)

		# both are deducted from the finished good
		fg_row = next(d for d in entry.items if d.is_finished_item)
		self.assertEqual(fg_row.basic_amount, 830)

		# there is no percentage to allocate without a BOM row
		manual_row.valuation_type = "% of Component Cost"
		self.assertRaises(frappe.ValidationError, entry.save)

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", {"item_based_reposting": 0})
	def test_repost_values_costed_out_row_as_of_posting_date(self):
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost_sl_entries

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		scrap_item = make_item(properties={"is_stock_item": 1}).name

		make_stock_entry(
			item_code=rm_item,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			posting_date=add_days(today(), -10),
		)
		make_stock_entry(
			item_code=scrap_item,
			target="_Test Warehouse 1 - _TC",
			qty=5,
			basic_rate=50,
			posting_date=add_days(today(), -10),
		)

		entry = frappe.new_doc("Stock Entry")
		entry.company = "_Test Company"
		entry.purpose = "Manufacture"
		entry.set_stock_entry_type()
		entry.set_posting_time = 1
		entry.posting_date = add_days(today(), -5)
		entry.posting_time = "10:00:00"
		entry.fg_completed_qty = 1
		entry.append("items", stock_entry_row(rm_item, 10, s_warehouse="_Test Warehouse - _TC"))
		entry.append(
			"items",
			stock_entry_row(fg_item, 1, t_warehouse="_Test Warehouse 1 - _TC", is_finished_item=1),
		)
		entry.append(
			"items",
			stock_entry_row(
				scrap_item, 2, t_warehouse="_Test Warehouse 1 - _TC", secondary_item_type="Scrap"
			),
		)
		entry.insert()
		entry.submit()

		self.assertEqual(entry.items[2].basic_rate, 50)
		self.assertEqual(entry.items[1].basic_rate, 900)

		make_stock_entry(
			item_code=scrap_item,
			target="_Test Warehouse 1 - _TC",
			qty=10,
			basic_rate=5000,
			posting_date=add_days(today(), -1),
		)

		make_stock_entry(
			item_code=scrap_item,
			target="_Test Warehouse 1 - _TC",
			qty=10,
			basic_rate=9000,
			posting_date=add_days(today(), -5),
			posting_time="10:00:00",
		)

		backdated_receipt = make_stock_entry(
			item_code=rm_item,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=200,
			posting_date=add_days(today(), -8),
		)
		repost = frappe.db.get_value(
			"Repost Item Valuation", {"voucher_no": backdated_receipt.name, "docstatus": 1}, "name"
		)
		repost_sl_entries(frappe.get_doc("Repost Item Valuation", repost))

		entry.load_from_db()

		self.assertEqual(entry.items[2].basic_rate, 50)
		self.assertEqual(entry.items[1].basic_rate, 1400)

	@ERPNextTestSuite.change_settings("Stock Settings", {"do_not_use_batchwise_valuation": 0})
	def test_repost_values_secondary_row_from_its_batch_before_the_entry(self):
		fg_item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 0}).name
		batch_no = (
			frappe.get_doc({"doctype": "Batch", "batch_id": frappe.generate_hash(length=10), "item": fg_item})
			.insert()
			.name
		)
		batch_row = {
			"batch_no": batch_no,
			"use_serial_batch_fields": 1,
			"t_warehouse": "_Test Warehouse 1 - _TC",
		}
		make_stock_entry(
			item_code=fg_item,
			target="_Test Warehouse 1 - _TC",
			qty=10,
			basic_rate=50,
			batch_no=batch_no,
			use_serial_batch_fields=1,
			posting_date=add_days(today(), -10),
		)
		entry, rm_item = self.make_manufacture_with_secondary_row(
			stock_entry_row(fg_item, 1, is_finished_item=1, **batch_row),
			stock_entry_row(fg_item, 10, secondary_item_type="Scrap", **batch_row),
		)
		self.assert_output_values(entry, [500, 500])

		self.make_backdated_raw_material_receipt(rm_item)

		self.assert_output_values(entry, [1000, 500])

	def test_repost_takes_manual_secondary_row_value_from_the_entry(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		scrap_item = make_item(properties={"is_stock_item": 1}).name
		entry, rm_item = self.make_manufacture_with_secondary_row(
			stock_entry_row(fg_item, 1, t_warehouse="_Test Warehouse 1 - _TC", is_finished_item=1),
			stock_entry_row(
				scrap_item,
				2,
				t_warehouse="_Test Warehouse 1 - _TC",
				secondary_item_type="Scrap",
				valuation_type="Manual",
				basic_rate=50,
			),
		)
		self.assert_output_values(entry, [900, 100])
		frappe.db.set_value("Stock Entry Detail", entry.items[2].name, "basic_rate", 80)

		self.make_backdated_raw_material_receipt(rm_item)

		self.assert_output_values(entry, [1340, 160])

	def make_manufacture_with_secondary_row(self, finished_good_row, secondary_row):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		make_stock_entry(
			item_code=rm_item,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			posting_date=add_days(today(), -10),
		)

		entry = frappe.new_doc("Stock Entry")
		entry.company = "_Test Company"
		entry.purpose = "Manufacture"
		entry.set_stock_entry_type()
		entry.set_posting_time = 1
		entry.posting_date = add_days(today(), -5)
		entry.posting_time = "10:00:00"
		entry.fg_completed_qty = 1
		entry.append("items", stock_entry_row(rm_item, 10, s_warehouse="_Test Warehouse - _TC"))
		entry.append("items", finished_good_row)
		entry.append("items", secondary_row)
		entry.insert()
		entry.submit()
		return entry, rm_item

	def make_backdated_raw_material_receipt(self, rm_item):
		make_stock_entry(
			item_code=rm_item,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=200,
			posting_date=add_days(today(), -8),
		)

	def assert_output_values(self, entry, values):
		entry.load_from_db()
		self.assertEqual(entry.total_incoming_value, entry.total_outgoing_value)
		for row, value in zip(entry.items[1:], values, strict=True):
			sle_value = frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_detail_no": row.name, "is_cancelled": 0},
				"stock_value_difference",
			)
			self.assertEqual((row.amount, sle_value), (value, value))

	def test_manufacture_splits_cost_over_finished_good_rows(self):
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost_sl_entries

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name

		make_stock_entry(
			item_code=rm_item,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			posting_date=add_days(today(), -10),
		)

		entry = frappe.new_doc("Stock Entry")
		entry.company = "_Test Company"
		entry.purpose = "Manufacture"
		entry.set_stock_entry_type()
		entry.set_posting_time = 1
		entry.posting_date = add_days(today(), -5)
		entry.fg_completed_qty = 10
		entry.append("items", stock_entry_row(rm_item, 10, s_warehouse="_Test Warehouse - _TC"))
		for warehouse in ("_Test Warehouse 1 - _TC", "_Test Warehouse 2 - _TC"):
			entry.append("items", stock_entry_row(fg_item, 5, t_warehouse=warehouse, is_finished_item=1))
		entry.insert()
		entry.submit()
		frappe.db.set_value(
			"Stock Ledger Entry", {"voucher_detail_no": entry.items[1].name}, "recalculate_rate", 0
		)

		def assert_finished_good_value(rate):
			entry.load_from_db()
			self.assertEqual(entry.total_incoming_value, entry.total_outgoing_value)
			for row in entry.items[1:]:
				self.assertEqual(row.basic_rate, rate)
				sle_value = frappe.db.get_value(
					"Stock Ledger Entry",
					{"voucher_detail_no": row.name, "is_cancelled": 0},
					"stock_value_difference",
				)
				self.assertEqual(sle_value, rate * 5)

		assert_finished_good_value(100)

		make_stock_entry(
			item_code=rm_item,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=300,
			posting_date=add_days(today(), -8),
		)
		for repost in frappe.get_all(
			"Repost Item Valuation", filters={"item_code": rm_item, "docstatus": 1, "status": "Queued"}
		):
			repost_sl_entries(frappe.get_doc("Repost Item Valuation", repost.name))

		assert_finished_good_value(200)

	def test_manufacture_takes_manually_rated_finished_good_value_out_of_cost(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		entry = self.make_manufacture_entry_with_manually_rated_row(rm_item, fg_item)
		self.assertEqual([row.basic_rate for row in entry.items[1:]], [50, 150])
		self.assertEqual(entry.total_incoming_value, entry.total_outgoing_value)
		self.assertEqual(self.get_finished_good_sle_values(entry), [250, 750])

	def test_manufacture_never_gives_finished_good_row_a_negative_rate(self):
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost_sl_entries

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		make_stock_entry(
			item_code=rm_item,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			posting_date=add_days(today(), -10),
		)
		entry = self.make_manufacture_entry_with_manually_rated_row(
			rm_item, fg_item, posting_date=add_days(today(), -5)
		)

		make_stock_entry(
			item_code=rm_item,
			target="_Test Warehouse - _TC",
			qty=90,
			basic_rate=1,
			posting_date=add_days(today(), -8),
		)
		for repost in frappe.get_all(
			"Repost Item Valuation", filters={"item_code": rm_item, "docstatus": 1, "status": "Queued"}
		):
			repost_sl_entries(frappe.get_doc("Repost Item Valuation", repost.name))

		entry.load_from_db()
		self.assertEqual([row.basic_rate for row in entry.items[1:]], [50, 0])
		self.assertEqual(self.get_finished_good_sle_values(entry), [250, 0])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "get_rm_cost_from_consumption_entry": 0}
	)
	def test_manufacture_keeps_zero_left_by_manually_rated_row_over_bom_cost(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=fg_item, target="_Test Warehouse 2 - _TC", qty=1, basic_rate=77)
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rate=100, currency="INR")

		entry = frappe.new_doc("Stock Entry")
		entry.company = "_Test Company"
		entry.purpose = "Manufacture"
		entry.set_stock_entry_type()
		entry.bom_no = bom.name
		entry.fg_completed_qty = 10
		entry.append(
			"items",
			stock_entry_row(
				fg_item,
				5,
				t_warehouse="_Test Warehouse 1 - _TC",
				is_finished_item=1,
				set_basic_rate_manually=1,
				basic_rate=300,
			),
		)
		entry.append(
			"items", stock_entry_row(fg_item, 5, t_warehouse="_Test Warehouse 2 - _TC", is_finished_item=1)
		)
		entry.calculate_rate_and_amount()
		self.assertLess(entry.items[1].basic_rate, 0)

		entry.flags.via_repost = True
		entry.calculate_rate_and_amount()
		self.assertEqual([row.basic_rate for row in entry.items], [300, 0])

		entry.items[0].basic_rate = 50
		entry.calculate_rate_and_amount()
		self.assertEqual([row.basic_rate for row in entry.items], [50, 150])

	def make_manufacture_entry_with_manually_rated_row(self, rm_item, fg_item, posting_date=None):
		entry = frappe.new_doc("Stock Entry")
		entry.company = "_Test Company"
		entry.purpose = "Manufacture"
		entry.set_stock_entry_type()
		if posting_date:
			entry.set_posting_time = 1
			entry.posting_date = posting_date
		entry.fg_completed_qty = 10
		entry.append("items", stock_entry_row(rm_item, 10, s_warehouse="_Test Warehouse - _TC"))
		entry.append(
			"items",
			stock_entry_row(
				fg_item,
				5,
				t_warehouse="_Test Warehouse 1 - _TC",
				is_finished_item=1,
				set_basic_rate_manually=1,
				basic_rate=50,
			),
		)
		entry.append(
			"items", stock_entry_row(fg_item, 5, t_warehouse="_Test Warehouse 2 - _TC", is_finished_item=1)
		)
		entry.insert()
		entry.submit()
		entry.load_from_db()
		return entry

	def test_manufacture_gives_zero_valued_finished_good_row_no_cost(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=20, basic_rate=100)

		entry = self.make_split_manufacture_entry(rm_item, fg_item, zero_valued_rows=(1,))
		self.assertEqual([row.basic_rate for row in entry.items[1:]], [0, 200])
		self.assertEqual(entry.total_incoming_value, entry.total_outgoing_value)
		self.assertEqual(self.get_finished_good_sle_values(entry), [0, 1000])

		entry = self.make_split_manufacture_entry(rm_item, fg_item, zero_valued_rows=(1, 2))
		self.assertEqual([row.basic_rate for row in entry.items[1:]], [0, 0])
		self.assertEqual(self.get_finished_good_sle_values(entry), [0, 0])

	def make_split_manufacture_entry(self, rm_item, fg_item, zero_valued_rows):
		entry = frappe.new_doc("Stock Entry")
		entry.company = "_Test Company"
		entry.purpose = "Manufacture"
		entry.set_stock_entry_type()
		entry.fg_completed_qty = 10
		entry.append("items", stock_entry_row(rm_item, 10, s_warehouse="_Test Warehouse - _TC"))
		for idx, warehouse in enumerate(("_Test Warehouse 1 - _TC", "_Test Warehouse 2 - _TC"), start=1):
			entry.append(
				"items",
				stock_entry_row(
					fg_item,
					5,
					t_warehouse=warehouse,
					is_finished_item=1,
					allow_zero_valuation_rate=cint(idx in zero_valued_rows),
				),
			)
		entry.insert()
		entry.submit()
		entry.load_from_db()
		return entry

	def get_finished_good_sle_values(self, entry):
		return [
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_detail_no": row.name, "is_cancelled": 0},
				"stock_value_difference",
			)
			for row in entry.items[1:]
		]

	def test_valuation_rate_lookup_without_voucher_no(self):
		from erpnext.stock.stock_ledger import get_valuation_rate

		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=5, basic_rate=77)

		# unsaved documents pass no voucher_no; the lookup must still find the last SLE
		rate = get_valuation_rate(
			item, "_Test Warehouse - _TC", "Stock Entry", None, raise_error_if_no_rate=False
		)
		self.assertEqual(rate, 77)

	def test_quality_check_for_secondary_item(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as _make_stock_entry,
		)

		secondary_item = "_Test Scrap Item 1"
		make_item(secondary_item, {"is_stock_item": 1, "is_purchase_item": 0})

		bom_name = frappe.db.get_value("BOM Secondary Item", {"docstatus": 1}, "parent")
		production_item = frappe.db.get_value("BOM", bom_name, "item")

		work_order = frappe.new_doc("Work Order")
		work_order.production_item = production_item
		work_order.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": production_item,
				"bom_no": bom_name,
				"qty": 1.0,
				"stock_uom": frappe.db.get_value("Item", production_item, "stock_uom"),
				"skip_transfer": 1,
			}
		)

		work_order.get_items_and_operations_from_bom()
		work_order.submit()

		stock_entry = frappe.get_doc(_make_stock_entry(work_order.name, "Manufacture", 1))
		for row in stock_entry.items:
			if row.s_warehouse:
				make_stock_entry(
					item_code=row.item_code,
					target=row.s_warehouse,
					qty=row.qty,
					basic_rate=row.basic_rate or 100,
				)

			if row.secondary_item_type or row.valuation_type:
				row.item_code = secondary_item
				row.uom = frappe.db.get_value("Item", secondary_item, "stock_uom")
				row.stock_uom = frappe.db.get_value("Item", secondary_item, "stock_uom")

		stock_entry.inspection_required = 1
		stock_entry.save()

		self.assertTrue(
			[row.item_code for row in stock_entry.items if row.secondary_item_type or row.valuation_type]
		)

		for row in stock_entry.items:
			if not row.secondary_item_type and not row.valuation_type:
				qc = frappe.get_doc(
					{
						"doctype": "Quality Inspection",
						"reference_name": stock_entry.name,
						"inspected_by": "Administrator",
						"reference_type": "Stock Entry",
						"inspection_type": "In Process",
						"status": "Accepted",
						"sample_size": 1,
						"item_code": row.item_code,
					}
				)

				qc_name = qc.submit()
				row.quality_inspection = qc_name

		stock_entry.reload()
		stock_entry.submit()
		for row in stock_entry.items:
			if row.secondary_item_type or row.valuation_type:
				self.assertFalse(row.quality_inspection)
			else:
				self.assertTrue(row.quality_inspection)

	def test_quality_check(self):
		item_code = "_Test Item For QC"
		if not frappe.db.exists("Item", item_code):
			create_item(item_code)

		repack = frappe.copy_doc(self.globalTestRecords["Stock Entry"][3])
		repack.inspection_required = 1
		for d in repack.items:
			if not d.s_warehouse and d.t_warehouse:
				d.item_code = item_code
				d.qty = 1
				d.uom = "Nos"
				d.stock_uom = "Nos"
				d.basic_rate = 5000

		repack.insert()
		self.assertRaises(frappe.ValidationError, repack.submit)

	def test_check_item_quality_inspection_returns_items_for_stock_entry(self):
		from erpnext.controllers.stock_controller import check_item_quality_inspection

		items = [
			{"item_code": "_Test Item", "qty": 1},
			{"item_code": "_Test Item Home Desktop 100", "qty": 1},
		]

		se_result = check_item_quality_inspection("Stock Entry", 0, items)
		self.assertEqual(len(se_result), 2)

		# a doctype not in INSPECTION_FIELDNAME_MAP and not a Stock Entry returns nothing
		self.assertEqual(check_item_quality_inspection("Material Request", 0, items), [])

	@ERPNextTestSuite.change_settings("Stock Settings", {"action_if_quality_inspection_is_rejected": "Stop"})
	def test_quality_inspection_across_stock_entry_purposes(self):
		from erpnext.controllers.stock_controller import check_item_quality_inspection
		from erpnext.exceptions import QualityInspectionRejectedError, QualityInspectionRequiredError
		from erpnext.stock.doctype.quality_inspection.test_quality_inspection import (
			create_quality_inspection,
		)

		item_code = "_Test Item For QI Purposes"
		if not frappe.db.exists("Item", item_code):
			create_item(item_code, is_stock_item=1)

		s_wh = "Stores - _TC"
		t_wh = "_Test Warehouse - _TC"
		# stock the source warehouse for transfer / issue purposes
		make_stock_entry(item_code=item_code, target=s_wh, qty=100, basic_rate=100)

		# purpose -> warehouses for the moved row and the direction QI is required on:
		# Material Receipt inspects the inward row, Transfer/Issue inspect the outgoing row.
		purposes = {
			"Material Receipt": {"warehouses": {"to_warehouse": t_wh}, "inspection_type": "Incoming"},
			"Material Transfer": {
				"warehouses": {"from_warehouse": s_wh, "to_warehouse": t_wh},
				"inspection_type": "Outgoing",
			},
			"Material Issue": {"warehouses": {"from_warehouse": s_wh}, "inspection_type": "Outgoing"},
		}

		for purpose, config in purposes.items():
			with self.subTest(purpose=purpose):
				warehouses = config["warehouses"]
				inspection_type = config["inspection_type"]

				se = make_stock_entry(
					item_code=item_code,
					qty=5,
					basic_rate=100,
					purpose=purpose,
					inspection_required=True,
					do_not_submit=True,
					**warehouses,
				)

				# QI can be created from the Stock Entry for any purpose
				allowed = check_item_quality_inspection("Stock Entry", 0, se.as_dict().get("items"))
				self.assertTrue(any(row.get("item_code") == item_code for row in allowed))

				# entry without QI must block submission
				self.assertRaises(QualityInspectionRequiredError, se.submit)

				# a rejected QI must also block submission
				se_rej = make_stock_entry(
					item_code=item_code,
					qty=5,
					basic_rate=100,
					purpose=purpose,
					inspection_required=True,
					do_not_submit=True,
					**warehouses,
				)
				create_quality_inspection(
					reference_type="Stock Entry",
					reference_name=se_rej.name,
					item_code=item_code,
					inspection_type=inspection_type,
					status="Rejected",
				)
				se_rej.reload()
				self.assertRaises(QualityInspectionRejectedError, se_rej.submit)

				# a submitted, accepted QI links itself to the inspected row; submission then succeeds
				se_ok = make_stock_entry(
					item_code=item_code,
					qty=5,
					basic_rate=100,
					purpose=purpose,
					inspection_required=True,
					do_not_submit=True,
					**warehouses,
				)
				create_quality_inspection(
					reference_type="Stock Entry",
					reference_name=se_ok.name,
					item_code=item_code,
					inspection_type=inspection_type,
					status="Accepted",
				)
				se_ok.reload()
				se_ok.submit()
				self.assertEqual(se_ok.docstatus, 1)

	def test_duplicate_entry_for_work_order(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_wo_stock_entry,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		wo = make_wo_order_test_record(qty=1)
		make_stock_entry(item_code="_Test Item", target="Stores - _TC", qty=10, basic_rate=100)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="Stores - _TC", qty=10, basic_rate=100
		)

		transfer = frappe.get_doc(make_wo_stock_entry(wo.name, "Material Transfer for Manufacture", 1))
		for d in transfer.get("items"):
			d.s_warehouse = "Stores - _TC"
		transfer.insert()
		transfer.submit()

		mfg = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1))
		mfg.insert()

		duplicate = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1))
		self.assertRaises(DuplicateEntryForWorkOrderError, duplicate.insert)

		with self.change_settings(
			"Manufacturing Settings", {"overproduction_percentage_for_work_order": 100}
		):
			within_allowance = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1))
			within_allowance.insert()

	def test_manufacture_blocked_without_manufactured_qty(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_wo_stock_entry,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		wo = make_wo_order_test_record(qty=1, source_warehouse="_Test Warehouse - _TC", skip_transfer=1)

		mfg = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1))
		mfg.fg_completed_qty = 0
		self.assertRaises(ManufacturedQtyMandatoryError, mfg.insert)

	@ERPNextTestSuite.change_settings("Stock Settings", {"action_if_quality_inspection_is_rejected": "Stop"})
	def test_quality_inspection_required_for_manufacture(self):
		from erpnext.exceptions import QualityInspectionRejectedError, QualityInspectionRequiredError
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_wo_stock_entry,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.quality_inspection.test_quality_inspection import (
			create_quality_inspection,
		)

		wo = make_wo_order_test_record(qty=1)
		make_stock_entry(item_code="_Test Item", target="Stores - _TC", qty=10, basic_rate=100)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="Stores - _TC", qty=10, basic_rate=100
		)

		# transfer raw materials to WIP (no inspection on the transfer)
		transfer = frappe.get_doc(make_wo_stock_entry(wo.name, "Material Transfer for Manufacture", 1))
		for d in transfer.get("items"):
			d.s_warehouse = "Stores - _TC"
		transfer.insert()
		transfer.submit()

		# manufacture with inspection required
		mfg = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1))
		mfg.inspection_required = 1
		mfg.insert()
		self.assertRaises(QualityInspectionRequiredError, mfg.submit)

		# a rejected QI on the finished-good row must also block submission
		qi = create_quality_inspection(
			reference_type="Stock Entry",
			reference_name=mfg.name,
			item_code=wo.production_item,
			inspection_type="Incoming",
			status="Rejected",
		)
		mfg.reload()
		self.assertRaises(QualityInspectionRejectedError, mfg.submit)

		# accepting the QI then allows submission
		frappe.db.set_value("Quality Inspection", qi.name, "status", "Accepted")
		mfg.reload()
		mfg.submit()
		self.assertEqual(mfg.docstatus, 1)

	@ERPNextTestSuite.change_settings("Stock Settings", {"action_if_quality_inspection_is_rejected": "Stop"})
	def test_quality_inspection_required_for_material_transfer_for_manufacture(self):
		from erpnext.exceptions import QualityInspectionRejectedError, QualityInspectionRequiredError
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_wo_stock_entry,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.quality_inspection.test_quality_inspection import (
			create_quality_inspection,
		)

		wo = make_wo_order_test_record(qty=1)
		make_stock_entry(item_code="_Test Item", target="Stores - _TC", qty=10, basic_rate=100)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="Stores - _TC", qty=10, basic_rate=100
		)

		transfer = frappe.get_doc(make_wo_stock_entry(wo.name, "Material Transfer for Manufacture", 1))
		for d in transfer.get("items"):
			d.s_warehouse = "Stores - _TC"
		transfer.inspection_required = 1
		transfer.insert()
		self.assertRaises(QualityInspectionRequiredError, transfer.submit)

		# a rejected QI on any row moved into WIP must block submission;
		# every raw-material row moved into WIP needs a QI
		qis = []
		for item_code in {d.item_code for d in transfer.items if d.t_warehouse}:
			qis.append(
				create_quality_inspection(
					reference_type="Stock Entry",
					reference_name=transfer.name,
					item_code=item_code,
					inspection_type="Incoming",
					status="Rejected",
				)
			)
		transfer.reload()
		self.assertRaises(QualityInspectionRejectedError, transfer.submit)

		# accepting every QI then allows submission
		for qi in qis:
			frappe.db.set_value("Quality Inspection", qi.name, "status", "Accepted")
		transfer.reload()
		transfer.submit()
		self.assertEqual(transfer.docstatus, 1)

	def test_quality_inspection_required_for_send_to_subcontractor(self):
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry
		from erpnext.controllers.tests.test_subcontracting_controller import (
			get_subcontracting_order,
			make_service_item,
		)
		from erpnext.exceptions import QualityInspectionRequiredError
		from erpnext.stock.doctype.quality_inspection.test_quality_inspection import (
			create_quality_inspection,
		)

		make_service_item("Subcontracted Service Item 1")
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 10,
					"rate": 500,
					"fg_item": "_Test FG Item",
					"fg_item_qty": 10,
				}
			]
		)
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=100, basic_rate=100)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="_Test Warehouse - _TC", qty=100, basic_rate=100
		)

		se = frappe.get_doc(make_rm_stock_entry(sco.name))
		se.from_warehouse = "_Test Warehouse - _TC"
		se.to_warehouse = "_Test Warehouse - _TC"
		se.stock_entry_type = "Send to Subcontractor"
		se.inspection_required = 1
		se.insert()
		self.assertRaises(QualityInspectionRequiredError, se.submit)

		for item_code in {row.item_code for row in se.items if row.t_warehouse}:
			create_quality_inspection(
				reference_type="Stock Entry",
				reference_name=se.name,
				item_code=item_code,
				inspection_type="Outgoing",
				status="Accepted",
			)
		se.reload()
		se.submit()
		self.assertEqual(se.docstatus, 1)

	@ERPNextTestSuite.change_settings("Stock Settings", {"action_if_quality_inspection_is_rejected": "Stop"})
	def test_quality_inspection_required_for_disassemble(self):
		from erpnext.exceptions import QualityInspectionRejectedError, QualityInspectionRequiredError
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_wo_stock_entry,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.quality_inspection.test_quality_inspection import (
			create_quality_inspection,
		)

		source_warehouse = "Stores - _TC"
		fg_item = make_item("Test Disassemble FG QI", {"is_stock_item": 1}).name
		raw_materials = ["Test Disassemble RM QI 1", "Test Disassemble RM QI 2"]
		for item in raw_materials:
			make_item(item, {"is_stock_item": 1})
			make_stock_entry(item_code=item, target=source_warehouse, qty=5, basic_rate=100)

		make_bom(item=fg_item, source_warehouse=source_warehouse, raw_materials=raw_materials)

		wo = make_wo_order_test_record(
			item=fg_item, qty=1, source_warehouse=source_warehouse, skip_transfer=1
		)

		# manufacture the FG so there is something to disassemble
		mfg = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1))
		for row in mfg.items:
			if row.item_code in raw_materials:
				row.s_warehouse = source_warehouse
		mfg.submit()

		# disassemble with inspection required -> the consumed (outgoing) rows need a QI
		dis = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1))
		dis.inspection_required = 1
		dis.insert()
		self.assertRaises(QualityInspectionRequiredError, dis.submit)

		# a rejected QI on any consumed (outgoing) row must also block submission
		qis = []
		for item_code in {row.item_code for row in dis.items if row.s_warehouse}:
			qis.append(
				create_quality_inspection(
					reference_type="Stock Entry",
					reference_name=dis.name,
					item_code=item_code,
					inspection_type="Outgoing",
					status="Rejected",
				)
			)
		dis.reload()
		self.assertRaises(QualityInspectionRejectedError, dis.submit)

		# accepting every QI then allows submission
		for qi in qis:
			frappe.db.set_value("Quality Inspection", qi.name, "status", "Accepted")
		dis.reload()
		dis.submit()
		self.assertEqual(dis.docstatus, 1)

	def test_customer_provided_parts_se(self):
		create_item("CUST-0987", is_customer_provided_item=1, customer="_Test Customer", is_purchase_item=0)
		se = make_stock_entry(
			item_code="CUST-0987", purpose="Material Receipt", qty=4, to_warehouse="_Test Warehouse - _TC"
		)
		self.assertEqual(se.get("items")[0].allow_zero_valuation_rate, 1)
		self.assertEqual(se.get("items")[0].amount, 0)

	def test_mapped_customer_provided_item_without_rate(self):
		item_code = "_Test Customer Provided Item Without Rate"
		create_item(item_code, is_customer_provided_item=1, customer="_Test Customer", is_purchase_item=0)
		se = make_stock_entry(
			item_code=item_code,
			purpose="Material Transfer",
			qty=1,
			source="Stores - TCP1",
			target="Finished Goods - TCP1",
			do_not_save=True,
		)

		se.set_missing_values()

		self.assertFalse(se.items[0].allow_zero_valuation_rate)
		self.assertEqual(se.items[0].basic_rate, 0)

	def test_zero_incoming_rate(self):
		"""Make sure incoming rate of 0 is allowed while consuming.

		qty  | rate | valuation rate
		 1   | 100  | 100
		 1   | 0    | 50
		-1   | 100  | 0
		-1   | 0  <--- assert this
		"""
		item_code = "_TestZeroVal"
		warehouse = "_Test Warehouse - _TC"
		create_item("_TestZeroVal")
		_receipt = make_stock_entry(item_code=item_code, qty=1, to_warehouse=warehouse, rate=100)
		receipt2 = make_stock_entry(
			item_code=item_code, qty=1, to_warehouse=warehouse, rate=0, do_not_save=True
		)
		receipt2.items[0].allow_zero_valuation_rate = 1
		receipt2.save()
		receipt2.submit()

		issue = make_stock_entry(item_code=item_code, qty=1, from_warehouse=warehouse)

		value_diff = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": issue.name, "voucher_type": "Stock Entry"},
			"stock_value_difference",
		)
		self.assertEqual(value_diff, -100)

		issue2 = make_stock_entry(item_code=item_code, qty=1, from_warehouse=warehouse)
		value_diff = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": issue2.name, "voucher_type": "Stock Entry"},
			"stock_value_difference",
		)
		self.assertEqual(value_diff, 0)

	def test_gle_for_opening_stock_entry(self):
		mr = make_stock_entry(
			item_code="_Test Item",
			target="Stores - TCP1",
			company="_Test Company with perpetual inventory",
			qty=50,
			basic_rate=100,
			expense_account="Stock Adjustment - TCP1",
			is_opening="Yes",
			do_not_save=True,
		)

		self.assertRaises(OpeningEntryAccountError, mr.save)

		mr.items[0].expense_account = "Temporary Opening - TCP1"

		mr.save()
		mr.submit()

		is_opening = frappe.db.get_value(
			"GL Entry",
			filters={"voucher_type": "Stock Entry", "voucher_no": mr.name},
			fieldname="is_opening",
		)
		self.assertEqual(is_opening, "Yes")

	def test_total_basic_amount_zero(self):
		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Material Receipt",
				"stock_entry_type": "Material Receipt",
				"posting_date": nowdate(),
				"company": "_Test Company with perpetual inventory",
				"items": [
					{
						"item_code": "_Test Item",
						"description": "_Test Item",
						"qty": 1,
						"basic_rate": 0,
						"uom": "Nos",
						"t_warehouse": "Stores - TCP1",
						"allow_zero_valuation_rate": 1,
						"cost_center": "Main - TCP1",
					},
					{
						"item_code": "_Test Item",
						"description": "_Test Item",
						"qty": 2,
						"basic_rate": 0,
						"uom": "Nos",
						"t_warehouse": "Stores - TCP1",
						"allow_zero_valuation_rate": 1,
						"cost_center": "Main - TCP1",
					},
				],
				"additional_costs": [
					{
						"expense_account": "Miscellaneous Expenses - TCP1",
						"amount": 100,
						"description": "miscellanous",
					}
				],
			}
		)
		se.insert()
		se.submit()

		self.assertEqual([33.33, 66.67], [flt(d.additional_cost, 2) for d in se.items])

		self.check_gl_entries(
			"Stock Entry",
			se.name,
			sorted([["Stock In Hand - TCP1", 100.0, 0.0], ["Miscellaneous Expenses - TCP1", 0.0, 100.0]]),
		)

	def test_additional_cost_split_over_equal_rows_adds_up_to_the_cost(self):
		receipt = make_stock_entry(
			company="_Test Company with perpetual inventory", purpose="Material Receipt", do_not_save=True
		)
		receipt.items = []
		for _ in range(3):
			item_code = make_item(properties={"is_stock_item": 1}).name
			receipt.append(
				"items",
				stock_entry_row(
					item_code, 1, t_warehouse="Stores - TCP1", cost_center="Main - TCP1", basic_rate=100
				),
			)

		expense_account = "Miscellaneous Expenses - TCP1"
		receipt.append(
			"additional_costs", {"expense_account": expense_account, "description": "Freight", "amount": 100}
		)
		receipt.insert()
		receipt.submit()
		receipt.reload()

		self.assertEqual(flt(sum(d.additional_cost for d in receipt.items), 2), 100)
		cost_credit = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": receipt.name, "account": expense_account, "is_cancelled": 0},
			pluck="credit",
		)
		self.assertEqual(flt(sum(cost_credit), 2), 100)

	def test_conversion_factor_change(self):
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		repack_entry = frappe.copy_doc(self.globalTestRecords["Stock Entry"][3])
		repack_entry.posting_date = nowdate()
		repack_entry.posting_time = nowtime()
		repack_entry.set_stock_entry_type()
		repack_entry.insert()

		# check current uom and conversion factor
		self.assertTrue(repack_entry.items[0].uom, "_Test UOM")
		self.assertTrue(repack_entry.items[0].conversion_factor, 1)

		# change conversion factor
		repack_entry.items[0].uom = "_Test UOM 1"
		repack_entry.items[0].stock_uom = "_Test UOM 1"
		repack_entry.items[0].conversion_factor = 2
		repack_entry.save()
		repack_entry.submit()

		self.assertEqual(repack_entry.items[0].conversion_factor, 2)
		self.assertEqual(repack_entry.items[0].uom, "_Test UOM 1")
		self.assertEqual(repack_entry.items[0].qty, 50)
		self.assertEqual(repack_entry.items[0].transfer_qty, 100)

		frappe.db.set_default("allow_negative_stock", 0)

	def test_additional_cost_distribution_manufacture(self):
		se = frappe.get_doc(
			doctype="Stock Entry",
			purpose="Manufacture",
			additional_costs=[frappe._dict(base_amount=100)],
			items=[
				frappe._dict(item_code="RM", basic_amount=10),
				frappe._dict(item_code="FG", basic_amount=20, t_warehouse="X", is_finished_item=1),
				frappe._dict(item_code="scrap", basic_amount=30, t_warehouse="X"),
			],
		)

		se.distribute_additional_costs()

		distributed_costs = [d.additional_cost for d in se.items]
		self.assertEqual([0.0, 100.0, 0.0], distributed_costs)

	def test_additional_cost_distribution_manufacture_zero_valued_items(self):
		se = frappe.get_doc(
			doctype="Stock Entry",
			purpose="Manufacture",
			additional_costs=[frappe._dict(base_amount=100)],
			items=[
				frappe._dict(item_code="RM", basic_amount=0, transfer_qty=10),
				frappe._dict(
					item_code="FG", basic_amount=0, transfer_qty=5, t_warehouse="X", is_finished_item=1
				),
				frappe._dict(item_code="scrap", basic_amount=0, transfer_qty=2, t_warehouse="X"),
			],
		)

		se.distribute_additional_costs()

		distributed_costs = [d.additional_cost for d in se.items]
		self.assertEqual([0.0, 100.0, 0.0], distributed_costs)

	def test_additional_cost_distribution_zero_valued_items(self):
		se = frappe.get_doc(
			doctype="Stock Entry",
			purpose="Material Receipt",
			additional_costs=[frappe._dict(base_amount=100)],
			items=[
				frappe._dict(item_code="RECEIVED_1", basic_amount=0, transfer_qty=20, t_warehouse="X"),
				frappe._dict(item_code="RECEIVED_2", basic_amount=0, transfer_qty=30, t_warehouse="X"),
			],
		)

		se.distribute_additional_costs()

		distributed_costs = [d.additional_cost for d in se.items]
		self.assertEqual([40.0, 60.0], distributed_costs)

	def test_additional_cost_gl_for_zero_valued_manufacture(self):
		company = "_Test Company with perpetual inventory"
		rm = make_item("_Test Zero Rate RM", {"is_stock_item": 1}).name
		fg = make_item("_Test Zero Rate FG", {"is_stock_item": 1}).name

		receipt = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Material Receipt",
				"stock_entry_type": "Material Receipt",
				"posting_date": nowdate(),
				"company": company,
				"items": [
					{
						"item_code": rm,
						"qty": 5,
						"basic_rate": 0,
						"uom": "Nos",
						"t_warehouse": "Stores - TCP1",
						"allow_zero_valuation_rate": 1,
						"cost_center": "Main - TCP1",
					}
				],
			}
		)
		receipt.insert()
		receipt.submit()

		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Manufacture",
				"stock_entry_type": "Manufacture",
				"posting_date": nowdate(),
				"company": company,
				"items": [
					{
						"item_code": rm,
						"qty": 5,
						"uom": "Nos",
						"s_warehouse": "Stores - TCP1",
						"cost_center": "Main - TCP1",
					},
					{
						"item_code": fg,
						"qty": 5,
						"uom": "Nos",
						"t_warehouse": "Finished Goods - TCP1",
						"is_finished_item": 1,
						"cost_center": "Main - TCP1",
					},
				],
				"additional_costs": [
					{
						"expense_account": "Miscellaneous Expenses - TCP1",
						"amount": 500,
						"description": "freight",
					}
				],
			}
		)
		se.insert()
		se.submit()

		self.assertEqual(500.0, se.items[1].additional_cost)
		self.check_gl_entries(
			"Stock Entry",
			se.name,
			sorted([["Stock In Hand - TCP1", 500.0, 0.0], ["Miscellaneous Expenses - TCP1", 0.0, 500.0]]),
		)

	def test_additional_cost_gl_matches_valuation_split(self):
		company = "_Test Company with perpetual inventory"
		cost_center = "_Test Additional Cost CC - TCP1"
		if not frappe.db.exists("Cost Center", cost_center):
			frappe.get_doc(
				{
					"doctype": "Cost Center",
					"cost_center_name": "_Test Additional Cost CC",
					"company": company,
					"is_group": 0,
					"parent_cost_center": "_Test Company with perpetual inventory - TCP1",
				}
			).insert()

		uoms = [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 2}]
		item_a = make_item("_Test Addl Cost CF A", {"is_stock_item": 1, "uoms": uoms}).name
		uoms[1]["conversion_factor"] = 3
		item_b = make_item("_Test Addl Cost CF B", {"is_stock_item": 1, "uoms": uoms}).name

		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Material Receipt",
				"stock_entry_type": "Material Receipt",
				"posting_date": nowdate(),
				"company": company,
				"items": [
					{
						"item_code": item_a,
						"qty": 1,
						"basic_rate": 0,
						"uom": "Box",
						"conversion_factor": 2,
						"t_warehouse": "Stores - TCP1",
						"allow_zero_valuation_rate": 1,
						"cost_center": "Main - TCP1",
					},
					{
						"item_code": item_b,
						"qty": 1,
						"basic_rate": 0,
						"uom": "Box",
						"conversion_factor": 3,
						"t_warehouse": "Stores - TCP1",
						"allow_zero_valuation_rate": 1,
						"cost_center": cost_center,
					},
				],
				"additional_costs": [
					{
						"expense_account": "Miscellaneous Expenses - TCP1",
						"amount": 100,
						"description": "misc",
					}
				],
			}
		)
		se.insert()
		se.submit()

		self.assertEqual([40.0, 60.0], [flt(d.additional_cost, 2) for d in se.items])

		expense_by_cost_center = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": se.name, "account": "Miscellaneous Expenses - TCP1"},
			fields=["cost_center", "credit"],
		)
		self.assertEqual(
			{"Main - TCP1": 40.0, cost_center: 60.0},
			{d.cost_center: d.credit for d in expense_by_cost_center},
		)

	def test_additional_cost_distribution_non_manufacture(self):
		se = frappe.get_doc(
			doctype="Stock Entry",
			purpose="Material Receipt",
			additional_costs=[frappe._dict(base_amount=100)],
			items=[
				frappe._dict(item_code="RECEIVED_1", basic_amount=20, t_warehouse="X"),
				frappe._dict(item_code="RECEIVED_2", basic_amount=30, t_warehouse="X"),
			],
		)

		se.distribute_additional_costs()

		distributed_costs = [d.additional_cost for d in se.items]
		self.assertEqual([40.0, 60.0], distributed_costs)

	def test_additional_cost_split_gives_nothing_to_a_zero_value_row(self):
		se = frappe.get_doc(
			doctype="Stock Entry",
			purpose="Material Receipt",
			additional_costs=[frappe._dict(base_amount=100)],
			items=[
				*[
					frappe._dict(item_code=f"RECEIVED_{i}", basic_amount=100, t_warehouse="X")
					for i in range(6)
				],
				frappe._dict(item_code="FREE", basic_amount=0, t_warehouse="X"),
			],
		)

		se.distribute_additional_costs()

		self.assertEqual(se.items[-1].additional_cost, 0)
		self.assertEqual(flt(sum(d.additional_cost for d in se.items), 2), 100)

	def test_independent_manufacture_entry(self):
		"Test FG items and incoming rate calculation in Maniufacture Entry without WO or BOM linked."
		se = frappe.get_doc(
			doctype="Stock Entry",
			purpose="Manufacture",
			stock_entry_type="Manufacture",
			company="_Test Company",
			items=[
				frappe._dict(
					item_code="_Test Item", qty=1, basic_rate=200, s_warehouse="_Test Warehouse - _TC"
				),
				frappe._dict(item_code="_Test FG Item", qty=4, t_warehouse="_Test Warehouse 1 - _TC"),
			],
		)
		set_default_account("_Test Company", STOCK_ADJUSTMENT, "Stock Adjustment - _TC")
		# SE must have atleast one FG
		self.assertRaises(FinishedGoodError, se.save)

		se.items[0].is_finished_item = 1
		se.items[1].is_finished_item = 1
		# SE cannot have multiple FGs
		self.assertRaises(FinishedGoodError, se.save)

		se.items[0].is_finished_item = 0
		se.save()

		# Check if FG cost is calculated based on RM total cost
		# RM total cost = 200, FG rate = 200/4(FG qty) =  50
		self.assertEqual(se.items[1].basic_rate, flt(se.items[0].basic_rate / 4))
		self.assertEqual(se.value_difference, 0.0)
		self.assertEqual(se.total_incoming_value, se.total_outgoing_value)

		self.assertEqual(se.items[0].expense_account, "_Test Account Cost for Goods Sold - _TC")
		self.assertEqual(se.items[1].expense_account, "_Test Account Cost for Goods Sold - _TC")

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_future_negative_sle(self):
		# Initialize item, batch, warehouse, opening qty
		item_code = "_Test Future Neg Item"
		batch_no = "_Test Future Neg Batch"
		warehouses = ["_Test Future Neg Warehouse Source", "_Test Future Neg Warehouse Destination"]
		warehouse_names = initialize_records_for_future_negative_sle_test(
			item_code, batch_no, warehouses, opening_qty=2, posting_date="2021-07-01"
		)

		# Executing an illegal sequence should raise an error
		batch_no = frappe.db.get_value("Batch", {"item": item_code, "batch_id": batch_no}, "name")
		sequence_of_entries = [
			dict(
				item_code=item_code,
				qty=2,
				from_warehouse=warehouse_names[0],
				to_warehouse=warehouse_names[1],
				batch_no=batch_no,
				posting_date="2021-07-03",
				purpose="Material Transfer",
			),
			dict(
				item_code=item_code,
				qty=2,
				from_warehouse=warehouse_names[1],
				to_warehouse=warehouse_names[0],
				batch_no=batch_no,
				posting_date="2021-07-04",
				purpose="Material Transfer",
			),
			dict(
				item_code=item_code,
				qty=2,
				from_warehouse=warehouse_names[0],
				to_warehouse=warehouse_names[1],
				batch_no=batch_no,
				posting_date="2021-07-02",  # Illegal SE
				purpose="Material Transfer",
			),
		]

		self.assertRaises(NegativeStockError, create_stock_entries, sequence_of_entries)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_future_negative_sle_batch(self):
		from erpnext.stock.doctype.batch.test_batch import TestBatch

		# Initialize item, batch, warehouse, opening qty
		item_code = "_Test MultiBatch Item"
		TestBatch.make_batch_item(item_code)

		batch_nos = []  # store generate batches
		warehouse = "_Test Warehouse - _TC"

		se1 = make_stock_entry(
			item_code=item_code,
			qty=2,
			to_warehouse=warehouse,
			posting_date="2021-09-01",
			purpose="Material Receipt",
		)
		batch_nos.append(get_batch_from_bundle(se1.items[0].serial_and_batch_bundle))
		se2 = make_stock_entry(
			item_code=item_code,
			qty=2,
			to_warehouse=warehouse,
			posting_date="2021-09-03",
			purpose="Material Receipt",
		)
		batch_nos.append(get_batch_from_bundle(se2.items[0].serial_and_batch_bundle))

		with self.assertRaises(frappe.ValidationError):
			make_stock_entry(
				item_code=item_code,
				qty=1,
				from_warehouse=warehouse,
				batch_no=batch_nos[1],
				posting_date="2021-09-02",  # backdated consumption of 2nd batch
				purpose="Material Issue",
			)

	def test_multi_batch_value_diff(self):
		"""Test value difference on stock entry in case of multi-batch.
		| Stock entry | batch | qty | rate | value diff on SE             |
		| ---         | ---   | --- | ---  | ---                          |
		| receipt     | A     | 1   | 10   | 30                           |
		| receipt     | B     | 1   | 20   |                              |
		| issue       | A     | -1  | 10   | -30 (to assert after submit) |
		| issue       | B     | -1  | 20   |                              |
		"""
		from erpnext.stock.doctype.batch.test_batch import TestBatch

		item_code = "_TestMultibatchFifo"
		TestBatch.make_batch_item(item_code)
		warehouse = "_Test Warehouse - _TC"
		receipt = make_stock_entry(
			item_code=item_code,
			qty=1,
			rate=10,
			to_warehouse=warehouse,
			purpose="Material Receipt",
			do_not_save=True,
		)
		receipt.append(
			"items", frappe.copy_doc(receipt.items[0], ignore_no_copy=False).update({"basic_rate": 20})
		)
		receipt.save()
		receipt.submit()
		receipt.load_from_db()

		batches = frappe._dict(
			{get_batch_from_bundle(row.serial_and_batch_bundle): row.qty for row in receipt.items}
		)

		self.assertEqual(receipt.value_difference, 30)

		issue = make_stock_entry(
			item_code=item_code,
			qty=2,
			from_warehouse=warehouse,
			purpose="Material Issue",
			do_not_save=True,
			batches=batches,
		)

		issue.save()
		issue.submit()
		issue.reload()  # reload because reposting current voucher updates rate
		self.assertEqual(issue.value_difference, -30)

	def test_transfer_qty_validation(self):
		se = make_stock_entry(item_code="_Test Item", do_not_save=True, qty=0.001, rate=100)
		se.items[0].uom = "Kg"
		se.items[0].conversion_factor = 0.002

		self.assertRaises(frappe.ValidationError, se.save)

	def test_mapped_stock_entry(self):
		"Check if rate and stock details are populated in mapped SE given warehouse."
		from erpnext.stock.doctype.purchase_receipt.mapper import make_stock_entry
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item_code = "_TestMappedItem"
		create_item(item_code, is_stock_item=True)

		pr = make_purchase_receipt(
			item_code=item_code, qty=2, rate=100, company="_Test Company", warehouse="Stores - _TC"
		)

		mapped_se = make_stock_entry(pr.name)

		self.assertEqual(mapped_se.items[0].s_warehouse, "Stores - _TC")
		self.assertEqual(mapped_se.items[0].actual_qty, 2)
		self.assertEqual(mapped_se.items[0].basic_rate, 100)
		self.assertEqual(mapped_se.items[0].basic_amount, 200)

	def test_stock_entry_item_details(self):
		item = make_item()

		se = make_stock_entry(
			item_code=item.name, qty=1, to_warehouse="_Test Warehouse - _TC", do_not_submit=True
		)

		self.assertEqual(se.items[0].item_name, item.item_name)
		se.items[0].item_name = "wat"
		se.items[0].stock_uom = "Kg"
		se.save()

		self.assertEqual(se.items[0].item_name, item.item_name)
		self.assertEqual(se.items[0].stock_uom, item.stock_uom)

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", {"item_based_reposting": 0})
	def test_reposting_for_depedent_warehouse(self):
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost_sl_entries
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		# Inward at WH1 warehouse (Component)
		# 1st Repack (Component (WH1) - Subcomponent (WH2))
		# 2nd Repack (Subcomponent (WH2) - FG Item (WH3))
		# Material Transfer of FG Item -> WH 3 -> WH2 -> Wh1 (Two transfer entries)
		# Backdated transction which should update valuation rate in repack as well trasfer entries

		for item_code in ["FG Item 1", "Sub Component 1", "Component 1"]:
			create_item(item_code)

		for warehouse in ["WH 1", "WH 2", "WH 3"]:
			create_warehouse(warehouse)

		make_stock_entry(
			item_code="Component 1",
			rate=100,
			purpose="Material Receipt",
			qty=10,
			to_warehouse="WH 1 - _TC",
			posting_date=add_days(nowdate(), -10),
		)

		repack1 = make_stock_entry(
			item_code="Component 1",
			purpose="Repack",
			do_not_save=True,
			qty=10,
			from_warehouse="WH 1 - _TC",
			posting_date=add_days(nowdate(), -9),
		)

		repack1.append(
			"items",
			{
				"item_code": "Sub Component 1",
				"qty": 10,
				"t_warehouse": "WH 2 - _TC",
				"transfer_qty": 10,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1.0,
			},
		)

		repack1.save()
		repack1.submit()

		self.assertEqual(repack1.items[1].basic_rate, 100)
		self.assertEqual(repack1.items[1].amount, 1000)

		repack2 = make_stock_entry(
			item_code="Sub Component 1",
			purpose="Repack",
			do_not_save=True,
			qty=10,
			from_warehouse="WH 2 - _TC",
			posting_date=add_days(nowdate(), -8),
		)

		repack2.append(
			"items",
			{
				"item_code": "FG Item 1",
				"qty": 10,
				"t_warehouse": "WH 3 - _TC",
				"transfer_qty": 10,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1.0,
			},
		)

		repack2.save()
		repack2.submit()

		self.assertEqual(repack2.items[1].basic_rate, 100)
		self.assertEqual(repack2.items[1].amount, 1000)

		transfer1 = make_stock_entry(
			item_code="FG Item 1",
			purpose="Material Transfer",
			qty=10,
			from_warehouse="WH 3 - _TC",
			to_warehouse="WH 2 - _TC",
			posting_date=add_days(nowdate(), -7),
		)

		self.assertEqual(transfer1.items[0].basic_rate, 100)
		self.assertEqual(transfer1.items[0].amount, 1000)

		transfer2 = make_stock_entry(
			item_code="FG Item 1",
			purpose="Material Transfer",
			qty=10,
			from_warehouse="WH 2 - _TC",
			to_warehouse="WH 1 - _TC",
			posting_date=add_days(nowdate(), -6),
		)

		self.assertEqual(transfer2.items[0].basic_rate, 100)
		self.assertEqual(transfer2.items[0].amount, 1000)

		# Backdated transaction
		receipt2 = make_stock_entry(
			item_code="Component 1",
			rate=200,
			purpose="Material Receipt",
			qty=10,
			to_warehouse="WH 1 - _TC",
			posting_date=add_days(nowdate(), -15),
		)

		self.assertEqual(receipt2.items[0].basic_rate, 200)
		self.assertEqual(receipt2.items[0].amount, 2000)

		repost_name = frappe.db.get_value(
			"Repost Item Valuation", {"voucher_no": receipt2.name, "docstatus": 1}, "name"
		)

		doc = frappe.get_doc("Repost Item Valuation", repost_name)
		repost_sl_entries(doc)

		for obj in [repack1, repack2, transfer1, transfer2]:
			obj.load_from_db()

			index = 1 if obj.purpose == "Repack" else 0
			self.assertEqual(obj.items[index].basic_rate, 200)
			self.assertEqual(obj.items[index].basic_amount, 2000)

	def test_batch_expiry(self):
		from erpnext.controllers.stock_controller import BatchExpiredError
		from erpnext.stock.doctype.batch.test_batch import make_new_batch

		item_code = "Test Batch Expiry Test Item - 001"
		item_doc = create_item(item_code=item_code, is_stock_item=1, valuation_rate=10)

		item_doc.has_batch_no = 1
		item_doc.save()

		batch = make_new_batch(
			batch_id=frappe.generate_hash("", 5),
			item_code=item_doc.name,
			manufacturing_date=add_days(today(), -2),
			expiry_date=add_days(today(), -1),
		)

		se = make_stock_entry(
			item_code=item_code,
			purpose="Material Receipt",
			qty=4,
			to_warehouse="_Test Warehouse - _TC",
			batch_no=batch.name,
			use_serial_batch_fields=1,
			do_not_save=True,
		)

		self.assertRaises(BatchExpiredError, se.save)

	def test_negative_stock_reco(self):
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)

		item_code = "Test Negative Item - 001"
		create_item(item_code=item_code, is_stock_item=1, valuation_rate=10)

		make_stock_entry(
			item_code=item_code,
			posting_date=add_days(today(), -3),
			posting_time="00:00:00",
			target="_Test Warehouse - _TC",
			qty=10,
			to_warehouse="_Test Warehouse - _TC",
		)

		make_stock_entry(
			item_code=item_code,
			posting_date=today(),
			posting_time="00:00:00",
			source="_Test Warehouse - _TC",
			qty=8,
			from_warehouse="_Test Warehouse - _TC",
		)

		sr_doc = create_stock_reconciliation(
			purpose="Stock Reconciliation",
			posting_date=add_days(today(), -3),
			posting_time="00:00:00",
			item_code=item_code,
			warehouse="_Test Warehouse - _TC",
			valuation_rate=10,
			qty=7,
			do_not_submit=True,
		)

		self.assertRaises(frappe.ValidationError, sr_doc.submit)

	def test_negative_batch(self):
		item_code = "Test Negative Batch Item - 001"
		make_item(
			item_code,
			{"has_batch_no": 1, "create_new_batch": 1, "batch_naming_series": "Test-BCH-NNS.#####"},
		)

		se1 = make_stock_entry(
			item_code=item_code,
			purpose="Material Receipt",
			qty=100,
			target="_Test Warehouse - _TC",
		)

		se1.reload()

		batch_no = get_batch_from_bundle(se1.items[0].serial_and_batch_bundle)

		se2 = make_stock_entry(
			item_code=item_code,
			purpose="Material Issue",
			batch_no=batch_no,
			qty=10,
			source="_Test Warehouse - _TC",
		)

		se2.reload()

		se3 = make_stock_entry(
			item_code=item_code,
			purpose="Material Receipt",
			qty=100,
			target="_Test Warehouse - _TC",
		)

		se3.reload()

		self.assertRaises(frappe.ValidationError, se1.cancel)

	def test_auto_reorder_level(self):
		from erpnext.stock.reorder_item import reorder_item

		item_doc = make_item(
			"Test Auto Reorder Item - 001",
			properties={"stock_uom": "Kg", "purchase_uom": "Nos", "is_stock_item": 1},
			uoms=[{"uom": "Nos", "conversion_factor": 5}],
		)

		if not frappe.db.exists("Item Reorder", {"parent": item_doc.name}):
			item_doc.append(
				"reorder_levels",
				{
					"warehouse_reorder_level": 0,
					"warehouse_reorder_qty": 10,
					"warehouse": "_Test Warehouse - _TC",
					"material_request_type": "Purchase",
				},
			)

		item_doc.save(ignore_permissions=True)

		frappe.db.set_single_value("Stock Settings", "auto_indent", 1)

		mr_list = reorder_item()

		frappe.db.set_single_value("Stock Settings", "auto_indent", 0)
		mrs = frappe.get_all(
			"Material Request Item",
			fields=["qty", "stock_uom", "stock_qty"],
			filters={"item_code": item_doc.name, "uom": "Nos"},
		)

		for mri in mrs:
			self.assertEqual(mri.stock_uom, "Kg")
			self.assertEqual(mri.stock_qty, 10)
			self.assertEqual(mri.qty, 2)

		for mr in mr_list:
			mr.cancel()
			mr.delete()

	def test_auto_reorder_level_with_lead_time_days(self):
		from erpnext.stock.reorder_item import reorder_item

		item_doc = make_item(
			"Test Auto Reorder Item - 002",
			properties={"stock_uom": "Kg", "purchase_uom": "Nos", "is_stock_item": 1, "lead_time_days": 2},
			uoms=[{"uom": "Nos", "conversion_factor": 5}],
		)

		if not frappe.db.exists("Item Reorder", {"parent": item_doc.name}):
			item_doc.append(
				"reorder_levels",
				{
					"warehouse_reorder_level": 0,
					"warehouse_reorder_qty": 10,
					"warehouse": "_Test Warehouse - _TC",
					"material_request_type": "Purchase",
				},
			)

		item_doc.save(ignore_permissions=True)

		frappe.db.set_single_value("Stock Settings", "auto_indent", 1)

		mr_list = reorder_item()

		frappe.db.set_single_value("Stock Settings", "auto_indent", 0)
		mrs = frappe.get_all(
			"Material Request Item",
			fields=["schedule_date"],
			filters={"item_code": item_doc.name, "uom": "Nos"},
		)

		for mri in mrs:
			self.assertEqual(getdate(mri.schedule_date), getdate(add_days(today(), 2)))

		for mr in mr_list:
			mr.cancel()
			mr.delete()

	def test_use_serial_and_batch_fields(self):
		item = make_item(
			"Test Use Serial and Batch Item SN Item - A",
			{"has_serial_no": 1, "is_stock_item": 1},
		)

		serial_nos = [
			"Test Use Serial and Batch Item SN Item - SN 001",
			"Test Use Serial and Batch Item SN Item - SN 002",
		]

		se = make_stock_entry(
			item_code=item.name,
			qty=2,
			to_warehouse="_Test Warehouse - _TC",
			use_serial_batch_fields=1,
			serial_no="\n".join(serial_nos),
		)

		self.assertTrue(se.items[0].use_serial_batch_fields)
		self.assertTrue(se.items[0].serial_no)
		self.assertTrue(se.items[0].serial_and_batch_bundle)

		for serial_no in serial_nos:
			self.assertTrue(frappe.db.exists("Serial No", {"item_code": item.name, "serial_no": serial_no}))
			self.assertEqual(
				frappe.db.get_value("Serial No", {"item_code": item.name, "serial_no": serial_no}, "status"),
				"Active",
			)

		se1 = make_stock_entry(
			item_code=item.name,
			qty=2,
			from_warehouse="_Test Warehouse - _TC",
			use_serial_batch_fields=1,
			serial_no="\n".join(serial_nos),
		)

		se1.reload()

		self.assertTrue(se1.items[0].use_serial_batch_fields)
		self.assertTrue(se1.items[0].serial_no)
		self.assertTrue(se1.items[0].serial_and_batch_bundle)

		for serial_no in serial_nos:
			self.assertTrue(frappe.db.exists("Serial No", {"item_code": item.name, "serial_no": serial_no}))
			self.assertEqual(
				frappe.db.get_value("Serial No", {"item_code": item.name, "serial_no": serial_no}, "status"),
				"Consumed",
			)

	def test_serial_batch_bundle_type_of_transaction(self):
		item = make_item(
			"Test Use Serial and Batch Item SN Item",
			{
				"has_batch_no": 1,
				"is_stock_item": 1,
				"create_new_batch": 1,
				"batch_naming_series": "Test-SBBTYT-NNS.#####",
			},
		).name

		se = make_stock_entry(
			item_code=item,
			qty=2,
			target="_Test Warehouse - _TC",
			use_serial_batch_fields=1,
		)

		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		se = make_stock_entry(
			item_code=item,
			qty=2,
			source="_Test Warehouse - _TC",
			target="Stores - _TC",
			use_serial_batch_fields=0,
			batch_no=batch_no,
			do_not_submit=True,
		)

		se.reload()
		sbb = se.items[0].serial_and_batch_bundle
		frappe.db.set_value("Serial and Batch Bundle", sbb, "type_of_transaction", "Inward")
		self.assertRaises(frappe.ValidationError, se.submit)

	def test_stock_entry_for_same_posting_date_and_time(self):
		warehouse = "_Test Warehouse - _TC"
		item_code = "Test Stock Entry For Same Posting Datetime 1"
		make_item(item_code, {"is_stock_item": 1})
		posting_date = nowdate()
		posting_time = nowtime()

		for index in range(3):
			se = make_stock_entry(
				item_code=item_code,
				qty=1,
				to_warehouse=warehouse,
				posting_date=posting_date,
				posting_time=posting_time,
				do_not_submit=True,
				purpose="Material Receipt",
				basic_rate=100,
			)

			se.append(
				"items",
				{
					"item_code": item_code,
					"item_name": se.items[0].item_name,
					"description": se.items[0].description,
					"t_warehouse": se.items[0].t_warehouse,
					"basic_rate": 100,
					"qty": 1,
					"stock_qty": 1,
					"conversion_factor": 1,
					"expense_account": se.items[0].expense_account,
					"cost_center": se.items[0].cost_center,
					"uom": se.items[0].uom,
					"stock_uom": se.items[0].stock_uom,
				},
			)

			se.remarks = f"The current number is {cstr(index)}"

			se.submit()

		sles = frappe.get_all(
			"Stock Ledger Entry",
			fields=[
				"posting_date",
				"posting_time",
				"actual_qty",
				"qty_after_transaction",
				"incoming_rate",
				"stock_value_difference",
				"stock_value",
			],
			filters={"item_code": item_code, "warehouse": warehouse},
			order_by="creation",
		)

		self.assertEqual(len(sles), 6)
		i = 0
		for sle in sles:
			i += 1
			self.assertEqual(getdate(sle.posting_date), getdate(posting_date))
			self.assertEqual(get_time(sle.posting_time), get_time(posting_time))
			self.assertEqual(sle.actual_qty, 1)
			self.assertEqual(sle.qty_after_transaction, i)
			self.assertEqual(sle.incoming_rate, 100)
			self.assertEqual(sle.stock_value_difference, 100)
			self.assertEqual(sle.stock_value, 100 * i)

	def test_stock_entry_amount(self):
		warehouse = "_Test Warehouse - _TC"
		rm_item_code = "Test Stock Entry Amount 1"
		make_item(rm_item_code, {"is_stock_item": 1})

		fg_item_code = "Test Repack Stock Entry Amount 1"
		make_item(fg_item_code, {"is_stock_item": 1})

		make_stock_entry(
			item_code=rm_item_code,
			qty=1,
			to_warehouse=warehouse,
			basic_rate=200,
			posting_date=nowdate(),
		)

		se = make_stock_entry(
			item_code=rm_item_code,
			qty=1,
			purpose="Repack",
			basic_rate=100,
			do_not_save=True,
		)

		se.items[0].s_warehouse = warehouse
		se.append(
			"items",
			{
				"item_code": fg_item_code,
				"qty": 1,
				"t_warehouse": warehouse,
				"uom": "Nos",
				"conversion_factor": 1.0,
			},
		)
		se.set_stock_entry_type()
		se.submit()

		self.assertEqual(se.items[0].amount, 200)
		self.assertEqual(se.items[0].basic_amount, 200)

		make_stock_entry(
			item_code=rm_item_code,
			qty=1,
			to_warehouse=warehouse,
			basic_rate=300,
			posting_date=add_days(nowdate(), -1),
		)

		se.reload()
		self.assertEqual(se.items[0].amount, 300)
		self.assertEqual(se.items[0].basic_amount, 300)

	def test_use_batch_wise_valuation_for_moving_average_item(self):
		item_code = "_Test Use Batch Wise MA Valuation Item"

		make_item(
			item_code,
			{
				"is_stock_item": 1,
				"valuation_method": "Moving Average",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_naming_series": "Test-UBWVMAV-T-NNS.#####",
			},
		)

		frappe.db.set_single_value("Stock Settings", "do_not_use_batchwise_valuation", 0)

		batches = []
		se = make_stock_entry(
			item_code=item_code,
			qty=10,
			to_warehouse="_Test Warehouse - _TC",
			basic_rate=100,
			posting_date=add_days(nowdate(), -2),
		)

		batches.append(get_batch_from_bundle(se.items[0].serial_and_batch_bundle))

		se = make_stock_entry(
			item_code=item_code,
			qty=10,
			to_warehouse="_Test Warehouse - _TC",
			basic_rate=300,
			posting_date=add_days(nowdate(), -1),
		)

		batches.append(get_batch_from_bundle(se.items[0].serial_and_batch_bundle))

		se = make_stock_entry(
			item_code=item_code,
			qty=5,
			from_warehouse="_Test Warehouse - _TC",
			batch_no=batches[1],
			posting_date=nowdate(),
		)

		self.assertEqual(se.items[0].basic_rate, 300)

	def test_periodic_accounting_entries(self):
		item_code = "_Test Periodic Accounting Item"
		make_item(item_code, {"is_stock_item": 1})

		company = "_Test Periodic Accounting Company"

		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": company,
				"abbr": "_TPC",
				"default_currency": "INR",
				"enable_perpetual_inventory": 0,
				"country": "India",
			}
		).insert(ignore_permissions=True)

		warehouse = frappe.db.get_value("Warehouse", {"company": company, "is_group": 0}, "name")

		make_stock_entry(
			item_code=item_code,
			qty=10,
			to_warehouse=warehouse,
			basic_rate=100,
			posting_date=add_days(nowdate(), -2),
		)

		jv = frappe.new_doc("Journal Entry")
		jv.voucher_type = "Periodic Accounting Entry"
		jv.posting_date = add_days(nowdate(), -1)
		jv.posting_time = nowtime()
		jv.company = company
		jv.for_all_stock_asset_accounts = 1
		jv.periodic_entry_difference_account = "Stock Adjustment - _TPC"
		jv.get_balance_for_periodic_accounting()
		jv.save()
		jv.submit()

		self.assertEqual(len(jv.accounts), 2)
		self.assertEqual(jv.accounts[0].debit_in_account_currency, 1000)
		self.assertEqual(jv.accounts[1].credit_in_account_currency, 1000)
		self.assertEqual(jv.accounts[0].account, "Stock In Hand - _TPC")
		self.assertEqual(jv.accounts[1].account, "Stock Adjustment - _TPC")

		make_stock_entry(
			item_code=item_code,
			qty=5,
			from_warehouse=warehouse,
			company=company,
			posting_date=nowdate(),
			posting_time=nowtime(),
		)

		jv = frappe.new_doc("Journal Entry")
		jv.voucher_type = "Periodic Accounting Entry"
		jv.posting_date = nowdate()
		jv.posting_time = nowtime()
		jv.company = company
		jv.for_all_stock_asset_accounts = 1
		jv.periodic_entry_difference_account = "Stock Adjustment - _TPC"
		jv.get_balance_for_periodic_accounting()
		jv.save()
		jv.submit()

		self.assertEqual(len(jv.accounts), 2)
		self.assertEqual(jv.accounts[0].credit_in_account_currency, 500)
		self.assertEqual(jv.accounts[1].debit_in_account_currency, 500)
		self.assertEqual(jv.accounts[0].account, "Stock In Hand - _TPC")
		self.assertEqual(jv.accounts[1].account, "Stock Adjustment - _TPC")

	def test_batch_item_additional_cost_for_material_transfer_entry(self):
		item_code = "_Test Batch Item Additional Cost MTE"
		make_item(
			item_code,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_naming_series": "BT-MTE.#####",
			},
		)

		se = make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=2,
			basic_rate=100,
			use_serial_batch_fields=1,
		)

		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		se = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			batch_no=batch_no,
			use_serial_batch_fields=1,
			qty=2,
			purpose="Material Transfer",
			do_not_save=True,
		)

		se.append(
			"additional_costs",
			{
				"cost_center": "Main - _TC",
				"amount": 50,
				"expense_account": "Stock Adjustment - _TC",
				"description": "Test Additional Cost",
			},
		)
		se.save()
		self.assertEqual(se.additional_costs[0].amount, 50)
		self.assertEqual(se.items[0].basic_rate, 100)
		self.assertEqual(se.items[0].valuation_rate, 125)

		se.submit()
		self.assertEqual(se.items[0].basic_rate, 100)
		self.assertEqual(se.items[0].valuation_rate, 125)

		incoming_rate = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"item_code": item_code,
				"warehouse": "_Test Warehouse 1 - _TC",
				"voucher_type": "Stock Entry",
				"voucher_no": se.name,
			},
			"incoming_rate",
		)

		self.assertEqual(incoming_rate, 125.0)

	def test_prevent_reuse_delivered_serial_no_in_repack(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = "Test Prevent Reuse Delivered Serial No"
		warehouse = "_Test Warehouse - _TC"

		item_doc = make_item(item, {"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SHGJ.####"})

		make_stock_entry(item_code="_Test Item", target=warehouse, qty=2, rate=100)
		make_stock_entry(item_code=item, target=warehouse, qty=2, rate=100)

		dn = create_delivery_note(item_code=item, qty=2)
		delivered_serial_no = get_serial_nos_from_bundle(dn.get("items")[0].serial_and_batch_bundle)[0]

		se = make_stock_entry(
			item_code="_Test Item", source=warehouse, qty=1, purpose="Repack", do_not_save=True
		)
		se.append(
			"items",
			{
				"item_code": item_doc.name,
				"item_name": item_doc.item_name,
				"s_warehouse": None,
				"t_warehouse": warehouse,
				"description": item_doc.description,
				"uom": item_doc.stock_uom,
				"qty": 1,
				"use_serial_batch_fields": 1,
				"serial_no": frappe.db.get_value("Serial No", delivered_serial_no, "serial_no"),
			},
		)

		se.save()
		status = frappe.db.get_value("Serial No", delivered_serial_no, "status")

		self.assertEqual(status, "Delivered")
		self.assertEqual(se.purpose, "Repack")
		self.assertRaises(frappe.ValidationError, se.submit)

	def test_transferred_qty_in_material_transfer(self):
		item_code = "_Test Item"
		source_warehouse = "_Test Warehouse - _TC"
		target_warehouse = "_Test Warehouse 1 - _TC"

		if not frappe.db.get_value("UOM Conversion Detail", {"parent": item_code, "uom": "Box"}):
			item_doc = frappe.get_doc("Item", item_code)
			item_doc.append("uoms", {"uom": "Box", "conversion_factor": 12})
			item_doc.save(ignore_permissions=True)

		make_stock_entry(item_code=item_code, target=source_warehouse, qty=12, rate=100)

		# Create a Material Request for Material Transfer
		material_request = make_material_request(
			material_request_type="Material Transfer",
			qty=1,
			item_code=item_code,
			uom="Box",
			conversion_factor=12,
			from_warehouse=source_warehouse,
			warehouse=target_warehouse,
		)
		in_transit_wh = get_in_transit_warehouse(material_request.company)

		# Create first Stock Entry (Source -> In-Transit)
		stock_entry_1 = make_in_transit_stock_entry(material_request.name, in_transit_wh)
		stock_entry_1.items[0].update(
			{
				"qty": 1,
				"s_warehouse": source_warehouse,
			}
		)
		stock_entry_1.save().submit()

		# Validate transfer status after first transfer
		material_request.reload()
		self.assertEqual(material_request.transfer_status, "In Transit")

		# Create final Stock Entry (In-Transit -> Target)
		end_transit_1 = make_stock_in_entry(stock_entry_1.name)
		end_transit_1.save().submit()
		end_transit_1.reload()

		# Validate quantities
		stock_entry_1.reload()
		self.assertEqual(stock_entry_1.items[0].qty, 1)
		self.assertEqual(stock_entry_1.items[0].transfer_qty, 12)
		self.assertEqual(stock_entry_1.items[0].transferred_qty, 12)

		# Validate transfer status after final transfer
		material_request.reload()
		self.assertEqual(material_request.transfer_status, "Completed")

	def test_manufacture_entry_without_wo(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		fg_item = make_item("_Mobiles", properties={"is_stock_item": 1}).name
		rm_item1 = make_item("_Temper Glass", properties={"is_stock_item": 1}).name
		rm_item2 = make_item("_Battery", properties={"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=rm_item1, target=warehouse, qty=5, purpose="Material Receipt")
		make_stock_entry(item_code=rm_item2, target=warehouse, qty=5, purpose="Material Receipt")

		bom_no = make_bom(item=fg_item, raw_materials=[rm_item1, rm_item2]).name
		se = make_stock_entry(item_code=fg_item, qty=1, purpose="Repack", do_not_save=True)
		se.from_bom = 1
		se.use_multi_level_bom = 1
		se.bom_no = bom_no
		se.fg_completed_qty = 1
		se.from_warehouse = warehouse
		se.to_warehouse = warehouse

		se.get_items()
		rm_items = {d.item_code: d.qty for d in se.items if d.item_code != fg_item}
		self.assertEqual(rm_items[rm_item1], 1)
		self.assertEqual(rm_items[rm_item2], 1)
		se.calculate_rate_and_amount()
		se.save()
		se.submit()

	def test_manufacture_with_zero_valued_raw_material(self):
		# A finished good produced from free inputs is worth nothing. Falling back to the item's
		# own valuation would create value out of nothing and inflate it on every production run.
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"
		fg_warehouse = "Finished Goods - _TC"

		rm_receipt = make_stock_entry(item_code=rm_item, target=warehouse, qty=100, rate=0, do_not_save=True)
		rm_receipt.items[0].allow_zero_valuation_rate = 1
		rm_receipt.save()
		rm_receipt.submit()

		# the finished good already carries a valuation in the target warehouse
		make_stock_entry(item_code=fg_item, target=fg_warehouse, qty=10, rate=100)

		se = frappe.new_doc("Stock Entry")
		se.purpose = se.stock_entry_type = "Manufacture"
		se.company = "_Test Company"
		se.append(
			"items",
			{"item_code": rm_item, "s_warehouse": warehouse, "qty": 10, "conversion_factor": 1},
		)
		se.append(
			"items",
			{
				"item_code": fg_item,
				"t_warehouse": fg_warehouse,
				"qty": 10,
				"is_finished_item": 1,
				"conversion_factor": 1,
			},
		)
		se.save()

		self.assertEqual(se.items[0].basic_amount, 0)
		self.assertEqual(se.items[1].basic_rate, 0)
		self.assertEqual(se.items[1].basic_amount, 0)

		se.submit()

		fg_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": se.name, "item_code": fg_item, "is_cancelled": 0},
			["incoming_rate", "stock_value_difference"],
			as_dict=True,
		)

		self.assertEqual(fg_sle.incoming_rate, 0)
		self.assertEqual(fg_sle.stock_value_difference, 0)

	def test_secondary_item_type_does_not_waive_inspection_outside_manufacturing(self):
		"""A stray secondary item type must not let a QI-required item through a receipt."""
		item = make_item(
			properties={
				"is_stock_item": 1,
				"valuation_rate": 50,
				"inspection_required_before_purchase": 1,
			}
		).name

		def receipt(secondary_item_type):
			se = frappe.new_doc("Stock Entry")
			se.purpose = se.stock_entry_type = "Material Receipt"
			se.company = "_Test Company"
			se.inspection_required = 1
			se.append(
				"items",
				{
					"item_code": item,
					"t_warehouse": "_Test Warehouse - _TC",
					"qty": 10,
					"conversion_factor": 1,
					"secondary_item_type": secondary_item_type,
				},
			)
			return se

		self.assertRaises(QualityInspectionRequiredError, receipt("").submit)
		self.assertRaises(QualityInspectionRequiredError, receipt("Scrap").submit)

	def test_manufacture_balances_secondary_item_added_without_a_bom(self):
		"""A secondary item with no BOM link is costed out of the finished good, as legacy scrap was."""
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 20}).name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(item_code=rm_item, target=warehouse, qty=10, basic_rate=100)

		se = frappe.new_doc("Stock Entry")
		se.purpose = se.stock_entry_type = "Manufacture"
		se.company = "_Test Company"
		se.append(
			"items", {"item_code": rm_item, "s_warehouse": warehouse, "qty": 10, "conversion_factor": 1}
		)
		se.append(
			"items",
			{
				"item_code": fg_item,
				"t_warehouse": warehouse,
				"qty": 10,
				"is_finished_item": 1,
				"conversion_factor": 1,
			},
		)
		se.append(
			"items",
			{
				"item_code": scrap_item,
				"t_warehouse": warehouse,
				"qty": 5,
				"secondary_item_type": "Scrap",
				"conversion_factor": 1,
			},
		)
		se.save()

		scrap_row = se.items[2]
		self.assertEqual(flt(scrap_row.basic_rate), 20.0)
		self.assertEqual(flt(scrap_row.basic_amount), 100.0)

		fg_row = se.items[1]
		self.assertEqual(flt(fg_row.basic_rate), 90.0)
		self.assertEqual(flt(fg_row.basic_amount), 900.0)

		self.assertEqual(flt(se.total_incoming_value), 1000.0)
		self.assertEqual(flt(se.total_outgoing_value), 1000.0)
		self.assertEqual(flt(se.value_difference), 0.0)

	def test_repack_allocates_cost_to_secondary_item(self):
		"""A Repack secondary item takes its own BOM share, not the finished good's."""
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 20}).name
		warehouse = "_Test Warehouse - _TC"

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"currency": "INR",
				"quantity": 10,
				"company": "_Test Company",
			}
		)
		bom.append("items", {"item_code": rm_item, "qty": 10})
		bom.append(
			"secondary_items",
			{
				"secondary_item_type": "Scrap",
				"item_code": scrap_item,
				"item_name": scrap_item,
				"qty": 5,
				"cost_allocation_per": 25,
				"process_loss_per": 0,
				"valuation_type": "% of Component Cost",
			},
		)
		bom.insert()
		bom.submit()
		self.assertEqual(flt(bom.cost_allocation_per), 75.0)

		make_stock_entry(item_code=rm_item, target=warehouse, qty=100, basic_rate=100)

		se = frappe.new_doc("Stock Entry")
		se.purpose = se.stock_entry_type = "Repack"
		se.company = "_Test Company"
		se.from_bom = 1
		se.bom_no = bom.name
		se.fg_completed_qty = 10
		se.from_warehouse = warehouse
		se.to_warehouse = warehouse
		se.get_items()
		se.save()

		fg_row = next(d for d in se.items if d.is_finished_item)
		scrap_row = next(d for d in se.items if d.secondary_item_type)

		self.assertFalse(scrap_row.is_finished_item)
		self.assertEqual(flt(scrap_row.basic_amount), 250.0)
		self.assertEqual(flt(fg_row.basic_amount), 750.0)

		self.assertEqual(flt(se.total_incoming_value), 1000.0)
		self.assertEqual(flt(se.total_outgoing_value), 1000.0)
		self.assertEqual(flt(se.value_difference), 0.0)

	def make_co_product_repack(self):
		"""Unsaved Repack of 2 FG from 2,000 of raw material, with a co-product at 20% of component cost."""
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		co_product = make_item(properties={"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=rm_item, target=warehouse, qty=20, basic_rate=100)

		bom = frappe.new_doc("BOM")
		bom.update({"item": fg_item, "quantity": 1, "company": "_Test Company", "currency": "INR"})
		bom.append("items", {"item_code": rm_item, "qty": 10})
		bom.append(
			"secondary_items",
			{
				"item_code": co_product,
				"secondary_item_type": "Co-Product",
				"qty": 2,
				"cost_allocation_per": 20,
				"valuation_type": "% of Component Cost",
			},
		)
		bom.submit()

		entry = frappe.new_doc("Stock Entry")
		entry.purpose = entry.stock_entry_type = "Repack"
		entry.update(
			{
				"company": "_Test Company",
				"from_bom": 1,
				"bom_no": bom.name,
				"fg_completed_qty": 2,
				"from_warehouse": warehouse,
				"to_warehouse": warehouse,
			}
		)
		entry.get_items()
		return entry, fg_item, co_product

	def append_manual_finished_good(self, entry, item_code, qty, rate):
		entry.append(
			"items",
			{
				"item_code": item_code,
				"qty": qty,
				"t_warehouse": entry.to_warehouse,
				"is_finished_item": 1,
				"set_basic_rate_manually": 1,
				"basic_rate": rate,
			},
		)

	def test_repack_co_product_shares_the_cost_left_after_a_manual_finished_good(self):
		"""A manual finished good takes its value first; the BOM percentages split what is left."""
		entry, fg_item, co_product = self.make_co_product_repack()
		next(d for d in entry.items if d.is_finished_item).qty = 1
		self.append_manual_finished_good(entry, fg_item, qty=1, rate=300)
		entry.insert()

		amounts = {(d.item_code, d.set_basic_rate_manually): d.basic_amount for d in entry.items}
		self.assertEqual(amounts[(co_product, 0)], 340)
		self.assertEqual(amounts[(fg_item, 0)], 1360)
		self.assertEqual(entry.total_incoming_value, entry.total_outgoing_value)

		entry.submit()
		ledger = dict(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": entry.name, "is_cancelled": 0},
				fields=["voucher_detail_no", "stock_value_difference"],
				as_list=True,
			)
		)
		for row in entry.items:
			if row.t_warehouse:
				self.assertEqual(ledger[row.name], row.basic_amount)
		# in equals out, so nothing is left for Stock Adjustment
		self.assertEqual(sum(ledger.values()), 0)

	def test_repack_co_product_keeps_its_share_when_every_finished_good_is_manual(self):
		"""With no automatic finished good, the co-product takes its percentage of the whole cost."""
		entry, fg_item, co_product = self.make_co_product_repack()
		entry.remove(next(d for d in entry.items if d.is_finished_item))
		self.append_manual_finished_good(entry, fg_item, qty=2, rate=800)
		entry.insert()

		co_row = next(d for d in entry.items if d.item_code == co_product)
		self.assertEqual(co_row.basic_amount, 400)
		self.assertEqual(entry.total_incoming_value, entry.total_outgoing_value)

	def test_secondary_item_with_zero_cost_allocation_carries_no_value(self):
		"""A BOM that allocates 0% to a secondary item gives the finished good everything."""
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_from_wo,
		)

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 20}).name
		warehouse = "_Test Warehouse - _TC"

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"currency": "INR",
				"quantity": 10,
				"company": "_Test Company",
			}
		)
		bom.append("items", {"item_code": rm_item, "qty": 10})
		bom.append(
			"secondary_items",
			{
				"secondary_item_type": "Scrap",
				"item_code": scrap_item,
				"item_name": scrap_item,
				"qty": 5,
				"cost_allocation_per": 0,
				"process_loss_per": 0,
				"valuation_type": "% of Component Cost",
			},
		)
		bom.insert()
		bom.submit()
		self.assertEqual(flt(bom.cost_allocation_per), 100.0)

		make_stock_entry(item_code=rm_item, target=warehouse, qty=100, basic_rate=100)
		wo = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=10, skip_transfer=1, source_warehouse=warehouse
		)

		se = frappe.get_doc(make_stock_entry_from_wo(wo.name, "Manufacture", 10))
		se.save()

		scrap_row = next(d for d in se.items if d.secondary_item_type)
		fg_row = next(d for d in se.items if d.is_finished_item)

		self.assertEqual(flt(scrap_row.basic_rate), 0.0)
		self.assertEqual(flt(scrap_row.basic_amount), 0.0)
		self.assertEqual(flt(fg_row.basic_amount), 1000.0)
		self.assertEqual(flt(se.value_difference), 0.0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "get_rm_cost_from_consumption_entry": 1}
	)
	def test_secondary_item_allocation_uses_consumption_entry_cost(self):
		"""A BOM allocation splits the consumption entry's cost, not an empty set of consumed rows."""
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_from_wo,
		)

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 20}).name
		warehouse = "_Test Warehouse - _TC"

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"currency": "INR",
				"quantity": 10,
				"company": "_Test Company",
			}
		)
		bom.append("items", {"item_code": rm_item, "qty": 10})
		bom.append(
			"secondary_items",
			{
				"secondary_item_type": "Scrap",
				"item_code": scrap_item,
				"item_name": scrap_item,
				"qty": 5,
				"cost_allocation_per": 25,
				"process_loss_per": 0,
				"valuation_type": "% of Component Cost",
			},
		)
		bom.insert()
		bom.submit()

		make_stock_entry(item_code=rm_item, target=warehouse, qty=100, basic_rate=100)
		wo = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=10, skip_transfer=1, source_warehouse=warehouse
		)

		consumption = frappe.get_doc(
			make_stock_entry_from_wo(wo.name, "Material Consumption for Manufacture", 10)
		)
		consumption.submit()
		self.assertEqual(flt(consumption.total_outgoing_value), 1000.0)

		se = frappe.get_doc(make_stock_entry_from_wo(wo.name, "Manufacture", 10))
		se.save()

		scrap_row = next(d for d in se.items if d.secondary_item_type)
		fg_row = next(d for d in se.items if d.is_finished_item)

		self.assertEqual(flt(fg_row.basic_amount), 750.0)
		self.assertEqual(flt(scrap_row.basic_amount), 250.0)
		self.assertEqual(flt(se.total_incoming_value), 1000.0)

	def _make_wo_for_free_raw_material(self, rm_item, fg_item, bom_no):
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_from_wo,
		)

		receipt = make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=10, rate=0, do_not_save=True)
		receipt.items[0].allow_zero_valuation_rate = 1
		receipt.save()
		receipt.submit()

		wo = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom_no, qty=10, source_warehouse="Stores - _TC"
		)

		transfer = frappe.get_doc(make_stock_entry_from_wo(wo.name, "Material Transfer for Manufacture", 10))
		transfer.items[0].s_warehouse = "Stores - _TC"
		transfer.insert().submit()

		return wo

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "get_rm_cost_from_consumption_entry": 0}
	)
	def test_manufacture_does_not_fall_back_to_bom_cost_for_free_raw_material(self):
		# The BOM is only an estimate for when nothing was consumed. Items that were consumed and
		# cost nothing are a real cost, so a BOM rate must not stand in for them.
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_from_wo,
		)

		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name

		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": rm_item,
				"price_list": "_Test Price List India",
				"price_list_rate": 150,
				"buying": 1,
			}
		).insert()

		# price the BOM off the price list so that it carries a rate the free stock does not
		bom = make_bom(item=fg_item, raw_materials=[rm_item], do_not_save=True)
		bom.rm_cost_as_per = "Price List"
		bom.buying_price_list = "_Test Price List India"
		bom.currency = "INR"
		bom.save()
		bom.submit()

		wo = self._make_wo_for_free_raw_material(rm_item, fg_item, bom.name)

		manufacture = frappe.get_doc(make_stock_entry_from_wo(wo.name, "Manufacture", 10))
		manufacture.save()

		fg_row = next(d for d in manufacture.items if d.is_finished_item)
		self.assertEqual(fg_row.basic_rate, 0)
		self.assertEqual(fg_row.basic_amount, 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "get_rm_cost_from_consumption_entry": 1}
	)
	def test_manufacture_with_zero_valued_consumption_entry(self):
		# The raw material is consumed by a separate entry, so the Manufacture entry carries no
		# consumed rows of its own. Its cost is still known, and it is zero.
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_from_wo,
		)

		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name

		# the finished good already carries a valuation in the work order's target warehouse
		make_stock_entry(item_code=fg_item, target="_Test Warehouse 1 - _TC", qty=10, rate=100)

		bom = make_bom(item=fg_item, raw_materials=[rm_item]).name
		wo = self._make_wo_for_free_raw_material(rm_item, fg_item, bom)

		consumption = frappe.get_doc(
			make_stock_entry_from_wo(wo.name, "Material Consumption for Manufacture", 10)
		)
		consumption.insert().submit()

		manufacture = frappe.get_doc(make_stock_entry_from_wo(wo.name, "Manufacture", 10))
		manufacture.save()

		fg_row = next(d for d in manufacture.items if d.is_finished_item)
		self.assertEqual(fg_row.basic_rate, 0)
		self.assertEqual(fg_row.basic_amount, 0)

	def test_disassembly_returns_each_consumed_batch_once(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		warehouse = "_Test Warehouse - _TC"
		for typed_batch_no in (1, 0):
			rm_item = make_item(
				properties={
					"is_stock_item": 1,
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": "DISB-.#####",
				}
			).name
			fg_item = make_item(properties={"is_stock_item": 1}).name
			make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100)
			batches = [
				get_batch_from_bundle(
					make_stock_entry(item_code=rm_item, target=warehouse, qty=5, basic_rate=100)
					.items[0]
					.serial_and_batch_bundle
				)
				for _ in range(2)
			]
			wo = make_wo_order_test_record(item=fg_item, qty=10, skip_transfer=1, source_warehouse=warehouse)

			for batch_no in batches:
				manufacture = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 5))
				if typed_batch_no:
					rm_row = next(row for row in manufacture.items if row.item_code == rm_item)
					rm_row.use_serial_batch_fields = 1
					rm_row.batch_no = batch_no
				manufacture.insert().submit()

			returned = []
			for _ in range(2):
				disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 5))
				disassembly.insert().submit()
				rm_row = next(row for row in disassembly.items if row.item_code == rm_item)
				returned.append(get_batch_from_bundle(rm_row.serial_and_batch_bundle))

			self.assertEqual(sorted(returned), sorted(batches))
			for batch_no in batches:
				self.assertEqual(get_batch_qty(batch_no, warehouse, rm_item), 5)

	def make_disassembly_work_order(
		self,
		fg_properties,
		qty_per_entry=(2, 2),
		one_fg_batch=False,
		fg_warehouses=None,
		secondary_item=None,
		rm_box_qty=None,
	):
		"""Work order whose Manufacture entries each consume their own batch of the raw material.

		one_fg_batch: every Manufacture entry makes the finished good in the first one's batch
		fg_warehouses: the warehouse each Manufacture entry makes the finished good in
		secondary_item: scrap made with the finished good
		rm_box_qty: the raw material is consumed in boxes of this qty
		"""
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "DFRM-.#####",
				"uoms": [{"uom": "Box", "conversion_factor": rm_box_qty}] if rm_box_qty else [],
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1, **fg_properties}).name
		make_bom(
			item=fg_item,
			raw_materials=[rm_item],
			source_warehouse=warehouse,
			rate=100,
			scrap_items=[secondary_item] if secondary_item else None,
		)
		wo = make_wo_order_test_record(
			item=fg_item, qty=sum(qty_per_entry), skip_transfer=1, source_warehouse=warehouse
		)

		entries = []
		for idx, qty in enumerate(qty_per_entry):
			receipt = make_stock_entry(item_code=rm_item, target=warehouse, qty=qty, basic_rate=100)
			manufacture = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", qty))
			rm_row = next(row for row in manufacture.items if row.item_code == rm_item)
			rm_row.use_serial_batch_fields = 1
			rm_row.batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
			if rm_box_qty:
				rm_row.update({"uom": "Box", "conversion_factor": rm_box_qty, "qty": qty / rm_box_qty})
			if fg_warehouses:
				next(
					row for row in manufacture.items if row.item_code == fg_item
				).t_warehouse = fg_warehouses[idx]
			if one_fg_batch and entries:
				fg_row = next(row for row in manufacture.items if row.item_code == fg_item)
				fg_row.use_serial_batch_fields = 1
				fg_row.batch_no = self.get_row_bundle(entries[0], fg_item, get_batch_from_bundle)
			manufacture.insert().submit()
			manufacture.reload()
			entries.append(manufacture)

		return wo, rm_item, fg_item, entries

	def get_row_bundle(self, entry, item_code, values):
		row = next(row for row in entry.items if row.item_code == item_code)
		return values(row.serial_and_batch_bundle)

	def pick_in_draft(self, disassembly, item_code, **values):
		"""Pick the finished good to take apart in a bundle of the saved draft, as the serial / batch selector does."""
		row = next(row for row in disassembly.items if row.item_code == item_code)
		row.serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_code,
					"warehouse": row.s_warehouse,
					"qty": -row.transfer_qty,
					"voucher_type": "Stock Entry",
					"type_of_transaction": "Outward",
					"do_not_submit": True,
					**values,
				}
			)
		).name
		disassembly.save()

	def test_disassembly_gives_back_the_batches_of_the_finished_good_picked(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		wo, rm_item, fg_item, entries = self.make_disassembly_work_order(
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DFFG-.#####"}
		)
		later_fg_batch = self.get_row_bundle(entries[1], fg_item, get_batch_from_bundle)

		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 2)).insert()
		self.pick_in_draft(disassembly, fg_item, batches=frappe._dict({later_fg_batch: 2}))
		disassembly.submit()

		# the later finished good batch, and the raw material batch its Manufacture entry consumed
		self.assertEqual(self.get_row_bundle(disassembly, fg_item, get_batch_from_bundle), later_fg_batch)
		self.assertEqual(
			self.get_row_bundle(disassembly, rm_item, get_batch_from_bundle),
			self.get_row_bundle(entries[1], rm_item, get_batch_from_bundle),
		)

	def test_disassembly_leaves_the_batch_picked_on_a_later_row(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		wo, _rm_item, fg_item, entries = self.make_disassembly_work_order(
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DFLR-.#####"}
		)
		first, later = (self.get_row_bundle(entry, fg_item, get_batch_from_bundle) for entry in entries)

		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 3))
		oldest_row = next(row for row in disassembly.items if row.item_code == fg_item)
		oldest_row.qty = 2
		picked_row = disassembly.append("items", frappe.copy_doc(oldest_row).as_dict())
		picked_row.update({"idx": None, "qty": 1, "use_serial_batch_fields": 1, "batch_no": first})
		disassembly.insert().submit()

		batches = [
			dict(get_batches_from_bundle(row.serial_and_batch_bundle))
			for row in disassembly.items
			if row.item_code == fg_item
		]
		self.assertEqual(batches, [{first: -1, later: -1}, {first: -1}])

	def test_source_availability_counts_work_order_disassembly(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.work_order import get_disassembly_available_qty

		wo, _, fg, entries = self.make_disassembly_work_order(
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DFMX-.#####"}
		)
		batch = self.get_row_bundle(entries[0], fg, get_batch_from_bundle)
		first = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1)).insert()
		self.pick_in_draft(first, fg, batches=frappe._dict({batch: 1}))
		first.submit()
		make_stock_entry(
			item_code=fg,
			target=wo.fg_warehouse,
			qty=1,
			basic_rate=100,
			batch_no=batch,
			use_serial_batch_fields=1,
		)

		self.assertEqual(get_disassembly_available_qty(entries[0].name), 1)
		self.assertEqual(get_disassembly_available_qty(entries[1].name), 2)
		with self.assertRaisesRegex(frappe.ValidationError, "available to disassemble"):
			frappe.get_doc(
				make_wo_stock_entry(wo.name, "Disassemble", 2, source_stock_entry=entries[0].name)
			).insert().submit()

	def test_disassembly_gives_back_the_stock_qty_of_a_component_consumed_in_another_uom(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		wo, rm_item, fg_item, entries = self.make_disassembly_work_order(
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DFUM-.#####"}, rm_box_qty=2
		)
		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 2)).insert()
		later_fg_batch = self.get_row_bundle(entries[1], fg_item, get_batch_from_bundle)
		self.pick_in_draft(disassembly, fg_item, batches=frappe._dict({later_fg_batch: 2}))
		disassembly.submit()

		rm_row = next(row for row in disassembly.items if row.item_code == rm_item)
		self.assertEqual(
			frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": rm_row.serial_and_batch_bundle},
				fields=["batch_no", "qty"],
			),
			[{"batch_no": self.get_row_bundle(entries[1], rm_item, get_batch_from_bundle), "qty": 2}],
		)

	def test_source_reversal_takes_the_secondary_items_of_its_own_entry(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		scrap_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "DFSC-.#####",
				"stock_uom": "Kg",
			}
		).name
		wo, _rm_item, _fg_item, entries = self.make_disassembly_work_order(
			{}, qty_per_entry=(10, 10), secondary_item=scrap_item
		)

		disassembly = frappe.get_doc(
			make_wo_stock_entry(wo.name, "Disassemble", 10, source_stock_entry=entries[1].name)
		)
		disassembly.insert().submit()

		self.assertEqual(
			self.get_row_bundle(disassembly, scrap_item, get_batch_from_bundle),
			self.get_row_bundle(entries[1], scrap_item, get_batch_from_bundle),
		)

	def test_source_reversal_refused_once_the_work_order_gave_back_its_components(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		# the finished good is not tracked: the work order gives back the oldest components
		wo, rm_item, _fg_item, entries = self.make_disassembly_work_order({})
		first = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 2)).insert()
		first.submit()
		self.assertEqual(
			self.get_row_bundle(first, rm_item, get_batch_from_bundle),
			self.get_row_bundle(entries[0], rm_item, get_batch_from_bundle),
		)

		disassembly = frappe.get_doc(
			make_wo_stock_entry(wo.name, "Disassemble", 2, source_stock_entry=entries[0].name)
		).insert()
		self.assertRaisesRegex(frappe.ValidationError, "left to take apart", disassembly.submit)

	def test_disassembly_counts_every_batch_entered_on_an_earlier_one(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		wo, _rm_item, fg_item, entries = self.make_disassembly_work_order(
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DFTR-.#####"}
		)
		batches = [self.get_row_bundle(entry, fg_item, get_batch_from_bundle) for entry in entries]
		first = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 3))
		fg_row = next(row for row in first.items if row.item_code == fg_item)
		fg_row.update({"qty": 1, "use_serial_batch_fields": 1, "batch_no": batches[0]})
		first.append("items", dict(fg_row.as_dict(no_default_fields=True), qty=2, batch_no=batches[1]))
		first.insert().submit()

		# more of the batch in stock, but the work order has none of it left
		make_stock_entry(
			item_code=fg_item,
			target=wo.fg_warehouse,
			qty=1,
			basic_rate=100,
			batch_no=batches[1],
			use_serial_batch_fields=1,
		)
		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1))
		fg_row = next(row for row in disassembly.items if row.item_code == fg_item)
		fg_row.update({"use_serial_batch_fields": 1, "batch_no": batches[1]})
		disassembly.insert()

		self.assertRaisesRegex(frappe.ValidationError, "left to take apart", disassembly.submit)

	def test_disassembly_refuses_a_finished_good_the_work_order_did_not_make(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		fg_properties = {"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DFFX-.#####"}
		wo, _rm_item, fg_item, _entries = self.make_disassembly_work_order(fg_properties)
		other_batch = get_batch_from_bundle(
			make_stock_entry(item_code=fg_item, target=wo.fg_warehouse, qty=2, basic_rate=100)
			.items[0]
			.serial_and_batch_bundle
		)

		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 2)).insert()
		self.pick_in_draft(disassembly, fg_item, batches=frappe._dict({other_batch: 2}))

		self.assertRaisesRegex(frappe.ValidationError, "left to take apart", disassembly.submit)

	def test_disassembly_refuses_a_finished_good_of_another_work_order_picked_on_submit(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		fg_properties = {"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DFOX-.#####"}
		wo, _rm_item, fg_item, _entries = self.make_disassembly_work_order(fg_properties)
		other_warehouse = "Stores - _TC"
		make_stock_entry(item_code=fg_item, target=other_warehouse, qty=2, basic_rate=100)

		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 2))
		next(row for row in disassembly.items if row.item_code == fg_item).s_warehouse = other_warehouse
		disassembly.insert()

		self.assertRaisesRegex(frappe.ValidationError, "left to take apart", disassembly.submit)

	def test_disassembly_refuses_another_work_order_finished_good_once_the_warehouse_has_none_left(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		fg_properties = {"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DFEX-.#####"}
		warehouse = "_Test Warehouse - _TC"
		wo, _rm_item, fg_item, _entries = self.make_disassembly_work_order(
			fg_properties, qty_per_entry=(1, 1), fg_warehouses=(warehouse, "Stores - _TC")
		)
		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1))
		next(row for row in disassembly.items if row.item_code == fg_item).s_warehouse = warehouse
		disassembly.insert().submit()

		# the work order has none left here, only another order's batch
		make_stock_entry(item_code=fg_item, target=warehouse, qty=1, basic_rate=100)
		for use_serial_batch_fields in (0, 1):
			disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1))
			fg_row = next(row for row in disassembly.items if row.item_code == fg_item)
			fg_row.s_warehouse = warehouse
			# with the fields left blank, no bundle is made on submit
			fg_row.use_serial_batch_fields = use_serial_batch_fields
			disassembly.insert()

			self.assertRaisesRegex(frappe.ValidationError, "left to take apart|add up to", disassembly.submit)

	def test_disassembly_keeps_the_finished_serial_no_entered(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		wo, rm_item, fg_item, entries = self.make_disassembly_work_order(
			{"has_serial_no": 1, "serial_no_series": "DFSN-.#####"}, qty_per_entry=(1, 1)
		)
		# the newest: disassembly picks the oldest by itself
		serial_no = self.get_row_bundle(entries[1], fg_item, get_serial_nos_from_bundle)[0]

		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1))
		fg_row = next(row for row in disassembly.items if row.item_code == fg_item)
		fg_row.use_serial_batch_fields = 1
		fg_row.serial_no = frappe.db.get_value("Serial No", serial_no, "serial_no")
		disassembly.insert().submit()

		self.assertEqual(self.get_row_bundle(disassembly, fg_item, get_serial_nos_from_bundle), [serial_no])
		self.assertEqual(
			self.get_row_bundle(disassembly, rm_item, get_batch_from_bundle),
			self.get_row_bundle(entries[1], rm_item, get_batch_from_bundle),
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 100}
	)
	def test_disassembly_takes_a_serial_no_made_again_by_an_entry_saved_earlier(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		wo, rm_item, fg_item, entries = self.make_disassembly_work_order(
			{"has_serial_no": 1, "serial_no_series": "DFRM-.#####"}, qty_per_entry=(1, 1)
		)
		serial_no = self.get_row_bundle(entries[0], fg_item, get_serial_nos_from_bundle)[0]
		frappe.get_doc(
			make_wo_stock_entry(wo.name, "Disassemble", 1, source_stock_entry=entries[0].name)
		).insert().submit()

		receipt = make_stock_entry(item_code=rm_item, target=wo.source_warehouse, qty=1, basic_rate=100)
		rm_batch = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		remade = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1))
		for row in remade.items:
			row.use_serial_batch_fields = 1
			if row.item_code == fg_item:
				row.serial_no = frappe.db.get_value("Serial No", serial_no, "serial_no")
			else:
				row.batch_no = rm_batch
		remade.insert().submit()
		# its draft was saved before the entry that first made the serial no
		remade.db_set("creation", add_days(entries[0].creation, -1), update_modified=False)

		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1)).insert().submit()

		self.assertEqual(self.get_row_bundle(disassembly, fg_item, get_serial_nos_from_bundle), [serial_no])
		self.assertEqual(self.get_row_bundle(disassembly, rm_item, get_batch_from_bundle), rm_batch)

	def test_disassembly_gives_back_whole_units_of_a_whole_number_component(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		fg_properties = {"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DFWU-.#####"}
		wo, rm_item, _fg_item, entries = self.make_disassembly_work_order(
			fg_properties, qty_per_entry=(1, 2), one_fg_batch=True
		)

		# a third of the finished good taken apart is from the first Manufacture entry
		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1)).insert()
		disassembly.submit()

		rm_row = next(row for row in disassembly.items if row.item_code == rm_item)
		self.assertEqual(
			frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": rm_row.serial_and_batch_bundle},
				fields=["batch_no", "qty"],
			),
			[{"batch_no": self.get_row_bundle(entries[1], rm_item, get_batch_from_bundle), "qty": 1}],
		)

	def make_dated_work_order(self, qty, receipts):
		"""A work order whose entries make_entry posts some days ago, all making one batch."""
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		properties = {"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1}
		rm_item, fg_item = (
			make_item(properties={**properties, "batch_number_series": f"{prefix}-.#####"}).name
			for prefix in ("DBRM", "DBFG")
		)
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100)
		rm_batches = [
			get_batch_from_bundle(
				make_stock_entry(
					item_code=rm_item,
					target=warehouse,
					qty=receipt_qty,
					basic_rate=rate,
					posting_date=add_days(today(), -5),
					posting_time="10:00:00",
				)
				.items[0]
				.serial_and_batch_bundle
			)
			for receipt_qty, rate in receipts
		]
		fg_batch = (
			frappe.get_doc({"doctype": "Batch", "item": fg_item, "batch_id": frappe.generate_hash(length=10)})
			.insert()
			.name
		)
		wo = make_wo_order_test_record(item=fg_item, qty=qty, skip_transfer=1, source_warehouse=warehouse)
		wo.db_set("creation", add_days(today(), -5))

		def make_entry(purpose, qty, days, batches, source_stock_entry=None, rm_qty=None, additional_cost=0):
			entry = frappe.get_doc(
				make_wo_stock_entry(wo.name, purpose, qty, source_stock_entry=source_stock_entry)
			)
			entry.update(
				{"set_posting_time": 1, "posting_date": add_days(today(), days), "posting_time": "10:00:00"}
			)
			for row in entry.items:
				if row.item_code in batches:
					row.update({"use_serial_batch_fields": 1, "batch_no": batches[row.item_code]})
				if rm_qty and row.item_code == rm_item:
					row.qty = rm_qty
			if additional_cost:
				entry.append(
					"additional_costs",
					{
						"expense_account": "Expenses Included In Valuation - _TC",
						"description": "Labour",
						"amount": additional_cost,
					},
				)
			return entry.insert().submit()

		return frappe._dict(
			rm_item=rm_item, fg_item=fg_item, rm_batches=rm_batches, fg_batch=fg_batch, make_entry=make_entry
		)

	def test_backdated_disassembly_takes_goods_made_before_it_first(self):
		made = self.make_dated_work_order(3, ((1, 10), (2, 30)))
		(rm_x, rm_y), fg = made.rm_batches, {made.fg_item: made.fg_batch}
		made.make_entry("Manufacture", 1, -4, {made.rm_item: rm_x, **fg})
		later = made.make_entry("Manufacture", 2, -2, {made.rm_item: rm_y, **fg})
		# the later goods are already taken apart: the earlier one still can be
		made.make_entry("Disassemble", 2, -1, fg, source_stock_entry=later.name)
		disassembly = made.make_entry("Disassemble", 1, -3, fg)

		self.assertEqual(self.get_row_bundle(disassembly, made.rm_item, get_batch_from_bundle), rm_x)

	def test_backdated_disassembly_takes_goods_made_at_the_same_time(self):
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		made = self.make_dated_work_order(4, ((2, 10), (2, 30)))
		(rm_x, rm_y), fg = made.rm_batches, {made.fg_item: made.fg_batch}
		made.make_entry("Manufacture", 2, -3, {made.rm_item: rm_x, **fg})
		made.make_entry("Manufacture", 2, -2, {made.rm_item: rm_y, **fg})
		disassembly = made.make_entry("Disassemble", 2, -3, fg)

		self.assertEqual(self.get_row_bundle(disassembly, made.rm_item, get_batches_from_bundle), {rm_x: 2})

	def test_backdated_disassembly_of_a_batch_only_a_later_entry_made(self):
		made = self.make_dated_work_order(2, ((1, 10), (1, 30)))
		(rm_x, rm_y), fg = made.rm_batches, {made.fg_item: made.fg_batch}
		first = made.make_entry("Manufacture", 1, -4, {made.rm_item: rm_x})
		made.make_entry("Manufacture", 1, -2, {made.rm_item: rm_y, **fg})
		# in stock before the work order made it
		make_stock_entry(
			item_code=made.fg_item,
			target=next(row for row in first.items if row.is_finished_item).t_warehouse,
			qty=1,
			basic_rate=100,
			batch_no=made.fg_batch,
			use_serial_batch_fields=1,
			posting_date=add_days(today(), -5),
			posting_time="10:00:00",
		)
		disassembly = made.make_entry("Disassemble", 1, -3, fg)

		self.assertEqual(self.get_row_bundle(disassembly, made.rm_item, get_batch_from_bundle), rm_y)

	def test_disassembly_skips_entries_already_taken_apart(self):
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		made = self.make_dated_work_order(4, ((1, 10), (2, 30)))
		(rm_x, rm_y), fg = made.rm_batches, {made.fg_item: made.fg_batch}
		first = made.make_entry("Manufacture", 1, -4, {made.rm_item: rm_x, **fg})
		made.make_entry("Disassemble", 1, -3, fg, source_stock_entry=first.name)
		# the component given back goes into another finished batch
		made.make_entry("Manufacture", 1, -2, {made.rm_item: rm_x})
		made.make_entry("Manufacture", 2, -2, {made.rm_item: rm_y, **fg})
		disassembly = made.make_entry("Disassemble", 2, -1, fg)

		self.assertEqual(self.get_row_bundle(disassembly, made.rm_item, get_batches_from_bundle), {rm_y: 2})

	def test_backdated_disassembly_takes_no_more_of_an_entry_than_is_left(self):
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		made = self.make_dated_work_order(4, ((2, 10), (2, 30)))
		(rm_x, rm_y), fg = made.rm_batches, {made.fg_item: made.fg_batch}
		first = made.make_entry("Manufacture", 1, -4, {made.rm_item: rm_x, **fg})
		made.make_entry("Manufacture", 1, -4, {made.rm_item: rm_x})
		made.make_entry("Manufacture", 2, -2, {made.rm_item: rm_y, **fg})
		# in stock before the later entry made it
		make_stock_entry(
			item_code=made.fg_item,
			target=next(row for row in first.items if row.is_finished_item).t_warehouse,
			qty=1,
			basic_rate=100,
			batch_no=made.fg_batch,
			use_serial_batch_fields=1,
			posting_date=add_days(today(), -5),
			posting_time="10:00:00",
		)
		disassembly = made.make_entry("Disassemble", 2, -3, fg)

		self.assertEqual(
			self.get_row_bundle(disassembly, made.rm_item, get_batches_from_bundle), {rm_x: 1, rm_y: 1}
		)

	def test_disassembly_from_bom_keeps_the_finished_serial_no_entered(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		warehouse = "_Test Warehouse - _TC"
		fg_item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "DFBS-.#####"}
		).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		receipt = make_stock_entry(item_code=fg_item, target=warehouse, qty=2, basic_rate=100)
		serial_no = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)[-1]

		disassembly = make_stock_entry(item_code=fg_item, qty=1, purpose="Disassemble", do_not_save=True)
		disassembly.from_bom = 1
		disassembly.bom_no = make_bom(item=fg_item, raw_materials=[rm_item]).name
		disassembly.fg_completed_qty = 1
		disassembly.from_warehouse = disassembly.to_warehouse = warehouse
		disassembly.get_items()
		fg_row = next(row for row in disassembly.items if row.is_finished_item)
		fg_row.use_serial_batch_fields = 1
		fg_row.serial_no = frappe.db.get_value("Serial No", serial_no, "serial_no")
		disassembly.insert().submit()

		self.assertEqual(self.get_row_bundle(disassembly, fg_item, get_serial_nos_from_bundle), [serial_no])

	def test_disassembly_follows_the_finished_good_mapping(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_fg_mapping,
		)

		warehouse = "_Test Warehouse - _TC"
		# one Manufacture takes the source entry path, two the work order path
		for qty_per_entry in ((2,), (2, 1)):
			with self.subTest(qty_per_entry=qty_per_entry):
				rm_item = make_item(
					properties={
						"is_stock_item": 1,
						"has_batch_no": 1,
						"create_new_batch": 1,
						"batch_number_series": "DMRM-.#####",
					}
				).name
				fg_item = make_item(
					properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "DMFG-.#####"}
				).name
				make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100)
				wo = make_wo_order_test_record(
					item=fg_item, qty=sum(qty_per_entry), skip_transfer=1, source_warehouse=warehouse
				)
				for _ in range(sum(qty_per_entry)):
					make_stock_entry(item_code=rm_item, target=warehouse, qty=1, basic_rate=100)

				expected = []
				for qty in qty_per_entry:
					manufacture = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", qty)).insert()
					manufacture.submit()
					manufacture.reload()
					serial_nos = self.get_row_bundle(manufacture, fg_item, get_serial_nos_from_bundle)
					rm_entries = get_raw_material_entries(manufacture.name)
					if qty > 1:
						# map the raw material batches to the finished goods in reverse order
						rm_entries.reverse()
						mapping = {
							row.name: serial_no for row, serial_no in zip(rm_entries, serial_nos, strict=True)
						}
						set_fg_mapping(manufacture.name, mapping)
					expected += [
						{"batch_no": row.batch_no, "fg_serial_no": serial_no}
						for serial_no, row in zip(serial_nos, rm_entries, strict=True)
					]

				# every finished good in one disassembly: each part is mapped to its own, the part of the
				# second Manufacture because that entry made only one finished good
				disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", len(expected)))
				fg_row = next(row for row in disassembly.items if row.item_code == fg_item)
				fg_row.use_serial_batch_fields = 1
				fg_row.serial_no = "\n".join(
					frappe.db.get_value("Serial No", row["fg_serial_no"], "serial_no") for row in expected
				)
				disassembly.insert().submit()

				rm_row = next(row for row in disassembly.items if row.item_code == rm_item)
				self.assertCountEqual(
					frappe.get_all(
						"Serial and Batch Entry",
						filters={"parent": rm_row.serial_and_batch_bundle},
						fields=["batch_no", "fg_serial_no"],
					),
					expected,
				)

	def make_component_return_order(self, properties, qty, rate, units=1):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		raw = make_item(properties={"is_stock_item": 1, **properties}).name
		fg = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "DRCO-.#####",
			}
		).name
		make_bom(item=fg, raw_materials=[raw], rm_qty=qty, source_warehouse=warehouse, rate=rate)
		make_stock_entry(item_code=raw, target=warehouse, qty=qty * units, basic_rate=rate)
		return make_wo_order_test_record(item=fg, qty=units, skip_transfer=1, source_warehouse=warehouse), raw

	@ERPNextTestSuite.change_settings("System Settings", {"currency_precision": "2"})
	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}
	)
	def test_disassembly_returns_the_full_consumption_value(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		serial = {
			"has_serial_no": 1,
			"serial_no_series": "DRCS-.#####",
			"valuation_method": "Moving Average",
			"use_serial_no_wise_valuation": 0,
		}
		batch = {"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DRCB-.#####"}
		for properties, qty, rate, value in ((serial, 1, 100, 100), (batch, 1000, 0.014, 14)):
			wo, raw = self.make_component_return_order(properties, qty, rate)
			production = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1)).insert().submit()
			disassembly = (
				frappe.get_doc(
					make_wo_stock_entry(wo.name, "Disassemble", 1, source_stock_entry=production.name)
				)
				.insert()
				.submit()
			)
			self.assertCountEqual(
				frappe.get_all(
					"Stock Ledger Entry",
					filters={"item_code": raw, "voucher_no": ["in", [production.name, disassembly.name]]},
					pluck="stock_value_difference",
				),
				[-value, value],
			)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "auto_map_raw_materials_to_finished_goods": 1},
	)
	def test_shared_batch_can_be_reversed_by_work_order_then_by_source(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		batch = {"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DRSH-.#####"}
		wo, raw = self.make_component_return_order(batch, 1, 100, units=2)
		first = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1)).insert().submit()
		finished_batch = self.get_row_bundle(first.reload(), wo.production_item, get_batch_from_bundle)
		second = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1))
		output = next(row for row in second.items if row.is_finished_item)
		output.update({"use_serial_batch_fields": 1, "batch_no": finished_batch})
		second.insert().submit()

		for source in (None, first.name):
			recovery = (
				frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1, source_stock_entry=source))
				.insert()
				.submit()
			)
			self.assertEqual(
				self.get_row_bundle(recovery, raw, get_batch_from_bundle),
				self.get_row_bundle(first, raw, get_batch_from_bundle),
			)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "auto_map_raw_materials_to_finished_goods": 1},
	)
	def test_recoveries_follow_the_allocation_order_for_backdated_manufacture(self):
		from frappe.utils import now_datetime

		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.stock.doctype.stock_entry.services.disassembly_components import get_remaining_components

		batch = {"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DRBD-.#####"}
		wo, raw = self.make_component_return_order(batch, 1, 100, units=3)
		earlier = now_datetime()
		first = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 2)).insert().submit()
		finished = self.get_row_bundle(first.reload(), wo.production_item, get_batch_from_bundle)
		second = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1))
		second.update({"set_posting_time": 1, "posting_date": earlier.date(), "posting_time": earlier.time()})
		output = next(row for row in second.items if row.is_finished_item)
		output.update({"use_serial_batch_fields": 1, "batch_no": finished})
		second.insert().submit()
		frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1)).insert().submit()

		remaining = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 2)).insert()
		sources = {(entry.name, ("fg_batch_no", finished)): 1 for entry in (first, second)}
		parts = get_remaining_components(remaining, sources)[0][raw]
		self.assertEqual({part.name: part.qty for part in parts}, {first.name: 1, second.name: 1})

	def test_recovery_cannot_use_a_later_manufacture_of_the_same_batch(self):
		from erpnext.stock.doctype.stock_entry.services.disassembly_components import remaining_by_item

		def movement(entry, batch, time, purpose="Manufacture"):
			return frappe._dict(
				name=entry,
				purpose=purpose,
				item_code="Component",
				qty=1,
				batch_no=batch,
				fg_batch_no="F",
				creation=time,
				posting_datetime=time,
			)

		rows = [
			movement("A", "X", 1),
			movement("A", "Y", 1),
			movement("Return", "X", 2, "Disassemble"),
			movement("B", "X", 3),
		]
		parts = remaining_by_item(rows, selected_source="A", made={})["Component"]
		self.assertEqual([part.batch_no for part in parts if part.qty], ["Y"])

	def make_mapped_disassembly(self, quantities, rates):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_fg_mapping,
		)

		warehouse = "_Test Warehouse - _TC"
		raw = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "DMRC-.#####",
			}
		).name
		fg = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "DMFC-.#####"}
		).name
		make_bom(item=fg, raw_materials=[raw], rm_qty=2, source_warehouse=warehouse, rate=100)
		wo = make_wo_order_test_record(item=fg, qty=2, skip_transfer=1, source_warehouse=warehouse)
		production = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 2))
		raw_row = next(row for row in production.items if row.item_code == raw)
		batches = []
		for idx, (qty, rate) in enumerate(zip(quantities, rates, strict=True)):
			receipt = make_stock_entry(item_code=raw, target=warehouse, qty=qty, basic_rate=rate)
			batch = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
			batches.append(batch)
			if quantities[0] != quantities[1]:
				continue
			row = production.append("items", raw_row.as_dict(no_default_fields=True)) if idx else raw_row
			row.update({"qty": qty, "use_serial_batch_fields": 1, "batch_no": batch})
		production.insert().submit()
		production.reload()
		serials = self.get_row_bundle(production, fg, get_serial_nos_from_bundle)
		set_fg_mapping(
			production.name,
			{
				row.name: serials[batches.index(row.batch_no)]
				for row in get_raw_material_entries(production.name)
			},
		)

		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1))
		fg_row = next(row for row in disassembly.items if row.is_finished_item)
		fg_row.use_serial_batch_fields = 1
		fg_row.serial_no = frappe.db.get_value("Serial No", serials[1], "serial_no")
		return disassembly, raw, batches[1]

	def test_disassembly_values_each_row_at_the_rate_of_the_returned_batch(self):
		disassembly, raw, batch = self.make_mapped_disassembly((2, 2), (10, 30))
		disassembly.insert().submit()
		disassembly.reload()
		self.assertEqual(
			[
				get_batch_from_bundle(row.serial_and_batch_bundle)
				for row in disassembly.items
				if row.item_code == raw
			],
			[batch, batch],
		)
		self.assertEqual(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": disassembly.name, "item_code": raw},
				pluck="stock_value_difference",
			),
			[30, 30],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_disassembly_without_a_mapping_keeps_the_average_rate(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		# a unit of each batch, at 10 and 20
		made = self.make_manufacture_with_component_rows("DAVG", (1, 1), ({0: 1, 1: 1},))
		for _ in range(2):
			disassembly = (
				frappe.get_doc(make_wo_stock_entry(made.wo.name, "Disassemble", 1)).insert().submit()
			)
			self.assertEqual(
				frappe.db.get_value(
					"Stock Ledger Entry",
					{"voucher_no": disassembly.name, "item_code": made.rm_item},
					"stock_value_difference",
				),
				15,
			)

	def test_remaining_components_keep_the_value_not_given_back(self):
		from erpnext.stock.doctype.stock_entry.services.disassembly_components import remaining_by_item

		def movement(
			entry, qty, rate, time, purpose="Manufacture", batch="X", posted=None, target="F", source=None
		):
			return frappe._dict(
				name=entry,
				row_name=(entry, time),
				purpose=purpose,
				item_code="Component",
				qty=qty,
				batch_no=batch,
				fg_batch_no=target,
				incoming_rate=rate,
				creation=time,
				posting_datetime=posted or time,
				source_stock_entry=source,
			)

		runs_at_three_rates = [movement("A", 2, 10, 1), movement("B", 2, 30, 2), movement("C", 1, 20, 3)]
		for rows in (
			# taken from B, though A comes first
			[movement("A", 1, 10, 1), movement("B", 2, 30, 2), movement("R", 2, 30, 3, "Disassemble")],
			# A and B's average is C's rate
			[*runs_at_three_rates, movement("R", 4, 20, 4, "Disassemble")],
			# backdated before B, which it still took a part of
			[
				movement("A", 1, 10, 1),
				movement("B", 1, 30, 3, batch="Y"),
				movement("R", 1, 30, 4, "Disassemble", batch="Y", posted=2),
				movement("C", 4, 50, 5, batch="Y"),
			],
			# taken from B, which got its parts for free or not
			[movement("A", 1, 0, 1), movement("B", 1, 100, 2), movement("R", 1, 100, 3, "Disassemble")],
			[movement("A", 1, 100, 1), movement("B", 1, 0, 2), movement("R", 1, 0, 3, "Disassemble")],
			# given back for A at another rate than consumed: in full, and with more value than A consumed
			[
				movement("A", 1, 100, 1),
				movement("B", 1, 100, 2, batch="Y"),
				movement("R", 1, 60, 3, "Disassemble", source="A"),
			],
			[
				movement("A", 1, 10, 1),
				movement("A", 1, 20, 1, batch="Y"),
				movement("B", 1, 20, 2, batch="Z"),
				movement("R", 1, 40, 3, "Disassemble", source="A"),
			],
		):
			consumed, returned = (
				sum(row.qty * row.incoming_rate for row in rows if (row.name == "R") == is_return)
				for is_return in (False, True)
			)
			parts = remaining_by_item(rows, selected_source=None, made={})["Component"]
			self.assertAlmostEqual(sum(part.qty * part.incoming_rate for part in parts), consumed - returned)

		# B's part of 600 came back with what A's return left over: its other parts keep their proportion
		rows = [
			movement("A", 1, 1000, 1, batch="W"),
			*(movement("B", 1, rate, 2, batch=batch) for batch, rate in (("X", 50), ("Y", 150), ("Z", 600))),
			movement("R", 1, 600, 3, "Disassemble", batch="W", source="A"),
			movement("R", 1, 900, 4, "Disassemble", batch="Z", source="B"),
		]
		parts = remaining_by_item(rows, selected_source=None, made={})["Component"]
		self.assertEqual([part.incoming_rate for part in parts if part.qty], [75, 225])

	def test_disassembly_takes_later_goods_only_after_all_parts_of_the_earlier_ones(self):
		from erpnext.stock.doctype.stock_entry.services.disassembly_components import allocate_components

		target = ("fg_batch_no", "F")
		parts = [
			frappe._dict(name="A", batch_no="X", qty=1),
			frappe._dict(name="B", batch_no="Y", qty=7),
			frappe._dict(name="C", batch_no="Z", qty=4, target=target),
		]
		sources = {("A", target): 0.5, ("B", target): 0.5, ("C", target): 0}
		row = frappe.new_doc("Stock Entry Detail", item_code="Component", transfer_qty=4)
		available = frappe._dict(batch_nos={"X": 1, "Y": 7, "Z": 4}, serial_nos=[])
		selected = allocate_components(row, parts, sources, {}, available, None, 1)
		given_back = defaultdict(float)
		for part, qty, _target in selected:
			given_back[part.batch_no] += qty
		self.assertEqual(given_back, {"X": 1, "Y": 3})

	def test_disassembly_takes_all_parts_of_a_finished_serial_before_unmapped_ones(self):
		from erpnext.stock.doctype.stock_entry.services.disassembly_components import allocate_components

		def part(entry, batch, qty, serial=None):
			target = ("fg_serial_no", serial) if serial else None
			return frappe._dict(name=entry, batch_no=batch, qty=qty, target=target)

		parts = [part("A", "X", 3, "S1"), part("A", "X", 1, "S2"), part("B", "Y", 1, "S3"), part("B", "Z", 3)]
		sources = {("A", ("fg_serial_no", "S1")): 1, ("B", ("fg_serial_no", "S3")): 1}
		row = frappe.new_doc("Stock Entry Detail", item_code="Component", transfer_qty=4)
		available = frappe._dict(batch_nos={"X": 4, "Y": 1, "Z": 3}, serial_nos=[])
		selected = allocate_components(row, parts, sources, {}, available, None, 1)
		self.assertEqual([(part.batch_no, qty) for part, qty, _target in selected], [("X", 3), ("Y", 1)])

	def test_disassembly_maps_parts_beyond_the_share_of_their_entry(self):
		from erpnext.stock.doctype.stock_entry.services.disassembly_components import allocate_components

		# A and B each made one finished good, from 1 and from 3 parts
		parts = [frappe._dict(name="A", batch_no="X", qty=1), frappe._dict(name="B", batch_no="Y", qty=3)]
		target_a, target_b = ("fg_batch_no", "FA"), ("fg_batch_no", "FB")
		row = frappe.new_doc("Stock Entry Detail", item_code="Component", transfer_qty=4)
		available = frappe._dict(batch_nos={"X": 1, "Y": 3}, serial_nos=[])
		made = {"A": {target_a}, "B": {target_b}}
		sources = {("A", target_a): 1, ("B", target_b): 1}
		selected = allocate_components(row, parts, sources, made, available, None, 1)
		self.assertEqual(
			[(part.batch_no, qty, target) for part, qty, target in selected],
			[("X", 1, target_a), ("Y", 2, target_b), ("Y", 1, target_b)],
		)

	def test_disassemblies_give_back_components_of_each_warehouse(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		made = self.make_manufacture_with_component_rows(
			"DEWR", (4,), ({0: 2}, {0: 2}), row_warehouses=("_Test Warehouse - _TC", "Stores - _TC")
		)
		for _ in range(2):
			disassembly = frappe.get_doc(make_wo_stock_entry(made.wo.name, "Disassemble", 2)).insert()
			disassembly.submit()
			self.assertEqual([row.qty for row in disassembly.items if row.item_code == made.rm_item], [1, 1])

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_disassemblies_by_work_order_and_by_source_keep_the_rates_of_each_entry(self):
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_fg_mapping,
		)

		# an unmapped entry of parts at 10 and 30, and a mapped one of a part at 20
		made = self.make_manufacture_with_component_rows(
			"DMIX", (1, 1, 1), ({0: 1, 2: 1},), fg_quantities=(2, 0), wo_qty=3
		)
		second = self.make_manufacture_of_component_rows(made, ({1: 1},), (0, 1))
		part = get_raw_material_entries(second.name)[0]
		set_fg_mapping(second.name, {part.name: made.fg_batches[1]})

		sources = (None, made.manufacture.name, second.name)
		self.assertEqual([self.disassemble_one(made, source) for source in sources], [10, 30, 20])

	def disassemble_one(self, made, source_entry):
		"""Value given back for one finished good."""
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		disassembly = frappe.get_doc(
			make_wo_stock_entry(made.wo.name, "Disassemble", 1, source_stock_entry=source_entry)
		)
		disassembly.insert().submit()
		return frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": disassembly.name, "item_code": made.rm_item},
			"stock_value_difference",
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_part_returned_before_the_mapping_does_not_change_the_value_of_another_entry(self):
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_fg_mapping,
		)

		# an entry of parts at 10 and 20, and one of a part at 30
		made = self.make_manufacture_with_component_rows(
			"DLMP", (1, 1, 1), ({0: 1, 1: 1},), fg_quantities=(2, 0), wo_qty=3
		)
		first, second = made.manufacture, self.make_manufacture_of_component_rows(made, ({2: 1},), (0, 1))
		self.assertEqual(self.disassemble_one(made, first.name), 15)

		set_fg_mapping(
			first.name, {row.name: made.fg_batches[0] for row in get_raw_material_entries(first.name)}
		)
		self.assertEqual([self.disassemble_one(made, entry.name) for entry in (first, second)], [15, 30])

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_disassembly_of_a_source_entry_belongs_to_its_work_order(self):
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_fg_mapping,
		)

		# parts at 10 and 20 in one entry, at 30 in the other: one of each comes back before the mapping
		made = self.make_manufacture_with_component_rows(
			"DSWO", (1, 1, 2), ({0: 1, 1: 1},), fg_quantities=(2, 0), wo_qty=4
		)
		entries = made.manufacture.name, self.make_manufacture_of_component_rows(made, ({2: 2},), (0, 2)).name
		self.disassemble_finished_good_batches(made, dict.fromkeys(made.fg_batches, 1))
		for entry, fg_batch in zip(entries, made.fg_batches, strict=True):
			set_fg_mapping(entry, {part.name: fg_batch for part in get_raw_material_entries(entry)})

		for entry in entries:
			disassembly = frappe.get_doc(
				{
					"doctype": "Stock Entry",
					"purpose": "Disassemble",
					"company": "_Test Company",
					"source_stock_entry": entry,
					"from_bom": 1,
					"fg_completed_qty": 1,
				}
			)
			disassembly.set_stock_entry_type()
			disassembly.get_items()
			disassembly.insert().submit()
			self.assertEqual(disassembly.work_order, made.wo.name)

		values = frappe.get_all(
			"Stock Ledger Entry",
			{"item_code": made.rm_item, "voucher_detail_no": ("is", "set"), "is_cancelled": 0},
			pluck="stock_value_difference",
		)
		# received at 90, and all of it is back in stock
		self.assertEqual(sum(values), 90)
		self.assertEqual(frappe.db.get_value("Work Order", made.wo.name, "disassembled_qty"), 4)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_part_of_a_finished_good_its_entry_has_no_more_of_is_given_back(self):
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_fg_mapping,
		)

		for by_source in (True, False):
			with self.subTest(by_source=by_source):
				# another entry also made the first finished good batch
				made = self.make_manufacture_with_component_rows(
					"DPNM", (1, 1, 1), ({0: 1, 1: 1},), fg_quantities=(1, 1), wo_qty=3
				)
				(rm_x, rm_y, _rm_z), (fg_a, fg_b) = made.rm_batches, made.fg_batches
				self.make_manufacture_of_component_rows(made, ({2: 1},), (1, 0))
				source = made.manufacture.name

				# X comes back for A, and is then mapped to B
				self.assertEqual(
					self.disassemble_finished_good_batches(made, {fg_a: 1}, source), {(rm_x, fg_a): 1}
				)
				mapping = {rm_x: fg_b, rm_y: fg_a}
				entries = get_raw_material_entries(source)
				set_fg_mapping(source, {row.name: mapping[row.batch_no] for row in entries})
				self.assertEqual(
					self.disassemble_finished_good_batches(made, {fg_b: 1}, by_source and source),
					{(rm_y, fg_b): 1},
				)

	def test_part_returned_for_the_goods_of_another_entry_is_deducted(self):
		from erpnext.stock.doctype.stock_entry.services.disassembly_components import remaining_by_item

		def movement(entry, batch, qty, time, purpose="Manufacture", target=None):
			return frappe._dict(
				name=entry,
				row_name=(entry, batch),
				purpose=purpose,
				item_code="Component",
				qty=qty,
				batch_no=batch,
				fg_batch_no=target,
				incoming_rate=90,
				creation=time,
				posting_datetime=time,
			)

		made = {entry: {("fg_batch_no", f"F{entry}")} for entry in "ABC"}
		rows = [
			movement("A", "X", 1, 1),
			movement("B", "Y", 3, 2),
			movement("R", "X", 1, 3, "Disassemble", target="FA"),
			movement("R", "Y", 1, 3, "Disassemble", target="FA"),
		]
		parts = remaining_by_item(rows, selected_source=None, made=made)["Component"]
		self.assertEqual([(part.qty, part.incoming_rate) for part in parts], [(0, 90), (2, 90)])

		# B's goods got back the part A's took from B, and one from C
		rows = [
			movement("A", "X", 1, 1),
			movement("B", "X", 3, 2),
			movement("R1", "X", 2, 3, "Disassemble", target="FA"),
			movement("C", "X", 5, 4),
			movement("R2", "X", 4, 5, "Disassemble", target="FB"),
		]
		parts = remaining_by_item(rows, selected_source=None, made=made)["Component"]
		self.assertEqual([(part.qty, part.incoming_rate) for part in parts], [(0, 90), (0, 90), (3, 90)])

		# C is mapped, so it can not stand in for what A's goods took from B: the rate still holds
		mapped = [
			movement("A", "X", 1, 1),
			movement("B", "X", 3, 2),
			movement("R1", "X", 2, 3, "Disassemble", target="FA"),
			movement("C", "X", 5, 5, target="FB"),
			movement("R2", "X", 4, 6, "Disassemble", target="FB"),
		]
		mapped[-1].posting_datetime = 4
		parts = remaining_by_item(mapped, selected_source=None, made=made)["Component"]
		self.assertEqual({part.incoming_rate for part in parts}, {90})

		# what B's goods got back is deducted from C, as no other part is left to deduct it from
		costly = movement("C", "Y", 2, 5, target="FB")
		costly.incoming_rate = 180
		for row in mapped:
			row.qty = {"A": 1, "B": 3, "R1": 2, "C": 3, "R2": 4}[row.name]
			row.incoming_rate = 90
		parts = remaining_by_item([*mapped, costly], selected_source=None, made=made)["Component"]
		self.assertEqual(
			[(part.qty, part.incoming_rate) for part in parts], [(0, 90), (0, 90), (1, 90), (2, 180)]
		)

	def test_additional_costs_of_a_disassembly_are_not_taken_from_the_next(self):
		made = self.make_dated_work_order(2, ((2, 100),))
		batches = {made.rm_item: made.rm_batches[0], made.fg_item: made.fg_batch}
		made.make_entry("Manufacture", 2, -4, batches)
		fg = {made.fg_item: made.fg_batch}
		costly = made.make_entry("Disassemble", 1, -3, fg, additional_cost=20)
		last = made.make_entry("Disassemble", 1, -2, fg)

		costly_row, last_row = (
			next(row for row in entry.items if row.item_code == made.rm_item) for entry in (costly, last)
		)
		self.assertEqual((costly_row.basic_rate, costly_row.valuation_rate), (100, 120))
		self.assertEqual((last_row.basic_rate, last_row.valuation_rate), (100, 100))

	def test_backdated_disassembly_is_covered_by_later_goods_when_short(self):
		made = self.make_dated_work_order(2, ((1, 10), (3, 30)))
		(rm_x, rm_y), fg = made.rm_batches, {made.fg_item: made.fg_batch}
		made.make_entry("Manufacture", 1, -4, {made.rm_item: rm_x, **fg})
		made.make_entry("Manufacture", 1, -2, {made.rm_item: rm_y, **fg}, rm_qty=3)
		disassembly = made.make_entry("Disassemble", 1, -3, fg)

		# the row asks for the average of both entries, more than the earlier one consumed
		self.assertEqual(
			self.get_parts_given_back(disassembly, made.rm_item),
			{(rm_x, made.fg_batch): 1, (rm_y, made.fg_batch): 1},
		)

	def test_disassembly_counts_the_parts_of_an_entry_without_bundles(self):
		made = self.make_dated_work_order(2, ((2, 100),))
		batches = {made.rm_item: made.rm_batches[0], made.fg_item: made.fg_batch}
		first = made.make_entry("Manufacture", 1, -4, batches)
		made.make_entry("Manufacture", 1, -3, batches)
		# as posted before v15
		for row in first.items:
			fields = {"serial_and_batch_bundle": None, "batch_no": batches[row.item_code]}
			row.db_set(fields)
			frappe.db.set_value("Stock Ledger Entry", {"voucher_detail_no": row.name}, fields)

		disassembly = made.make_entry("Disassemble", 2, -2, {made.fg_item: made.fg_batch})
		self.assertEqual(
			self.get_row_bundle(disassembly, made.rm_item, get_batch_from_bundle), made.rm_batches[0]
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}
	)
	def test_disassembly_never_takes_parts_mapped_to_another_serial(self):
		disassembly, _, _batch = self.make_mapped_disassembly((3, 1), (100, 100))
		with self.assertRaisesRegex(frappe.ValidationError, "mapped to another finished good"):
			disassembly.insert().submit()

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "auto_map_raw_materials_to_finished_goods": 0},
	)
	def test_previous_work_order_does_not_exhaust_a_reused_batch(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_fg_mapping,
		)

		first, raw, fg, entries = self.make_disassembly_work_order(
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DRFG-.#####"},
			qty_per_entry=(1,),
		)
		finished_batch = self.get_row_bundle(entries[0], fg, get_batch_from_bundle)
		reused_batch = self.get_row_bundle(entries[0], raw, get_batch_from_bundle)
		frappe.get_doc(make_wo_stock_entry(first.name, "Disassemble", 1)).insert().submit()

		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=raw, target=warehouse, qty=1, basic_rate=100)
		second = make_wo_order_test_record(item=fg, qty=2, skip_transfer=1, source_warehouse=warehouse)
		production = frappe.get_doc(make_wo_stock_entry(second.name, "Manufacture", 2))
		output = next(row for row in production.items if row.is_finished_item)
		output.update({"use_serial_batch_fields": 1, "batch_no": finished_batch})
		production.insert().submit()
		reused = next(
			row for row in get_raw_material_entries(production.name) if row.batch_no == reused_batch
		)
		set_fg_mapping(production.name, {reused.name: finished_batch})

		recovery = frappe.get_doc(make_wo_stock_entry(second.name, "Disassemble", 1)).insert().submit()
		self.assertEqual(self.get_row_bundle(recovery, raw, get_batch_from_bundle), reused_batch)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_disassemblies_of_a_finished_good_give_back_each_unmapped_part_once(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		rm_item, fg_item = (
			make_item(
				properties={
					"is_stock_item": 1,
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": f"{prefix}-.#####",
				}
			).name
			for prefix in ("DURM", "DUFG")
		)
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100)
		wo = make_wo_order_test_record(item=fg_item, qty=3, skip_transfer=1, source_warehouse=warehouse)
		rm_x, rm_y = (
			get_batch_from_bundle(
				make_stock_entry(item_code=rm_item, target=warehouse, qty=qty, basic_rate=100)
				.items[0]
				.serial_and_batch_bundle
			)
			for qty in (2, 1)
		)
		fg_a, fg_b = (
			frappe.get_doc({"doctype": "Batch", "item": fg_item, "batch_id": frappe.generate_hash(length=10)})
			.insert()
			.name
			for _ in range(2)
		)

		# the first entry makes only A, from a unit of X and the unit of Y; the second makes B from X
		for qty, materials, fg_batch in ((2, {rm_x: 1, rm_y: 1}, fg_a), (1, {rm_x: 1}, fg_b)):
			manufacture = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", qty))
			for item_code, batches, sign in ((rm_item, materials, -1), (fg_item, {fg_batch: qty}, 1)):
				row = next(row for row in manufacture.items if row.item_code == item_code)
				row.serial_and_batch_bundle = make_serial_batch_bundle(
					frappe._dict(
						{
							"item_code": item_code,
							"warehouse": row.s_warehouse or row.t_warehouse,
							"qty": sign * qty,
							"batches": frappe._dict(batches),
							"voucher_type": "Stock Entry",
							"type_of_transaction": "Outward" if sign < 0 else "Inward",
							"do_not_submit": True,
						}
					)
				).name
			manufacture.insert().submit()

		given_back = []
		for _ in range(2):
			disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1)).insert()
			self.pick_in_draft(disassembly, fg_item, batches=frappe._dict({fg_a: 1}))
			disassembly.submit()
			rm_row = next(row for row in disassembly.items if row.item_code == rm_item)
			given_back += frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": rm_row.serial_and_batch_bundle},
				fields=["batch_no", "fg_batch_no"],
			)

		self.assertCountEqual(
			given_back, [{"batch_no": rm_x, "fg_batch_no": fg_a}, {"batch_no": rm_y, "fg_batch_no": fg_a}]
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_disassembly_gives_back_a_part_of_the_finished_good_when_its_share_rounds_to_none(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		rm_item, fg_item = (
			make_item(
				properties={
					"is_stock_item": 1,
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": f"{prefix}-.#####",
				}
			).name
			for prefix in ("DRRM", "DRFG")
		)
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100)
		wo = make_wo_order_test_record(item=fg_item, qty=3, skip_transfer=1, source_warehouse=warehouse)
		rm_z, rm_x, rm_y = (
			get_batch_from_bundle(
				make_stock_entry(item_code=rm_item, target=warehouse, qty=1, basic_rate=100)
				.items[0]
				.serial_and_batch_bundle
			)
			for _ in range(3)
		)
		fg_a, fg_b = (
			frappe.get_doc({"doctype": "Batch", "item": fg_item, "batch_id": frappe.generate_hash(length=10)})
			.insert()
			.name
			for _ in range(2)
		)

		# B from the oldest batch Z, then A from X and another A from Y
		for rm_batch, fg_batch in ((rm_z, fg_b), (rm_x, fg_a), (rm_y, fg_a)):
			manufacture = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1))
			for item_code, batch_no in ((rm_item, rm_batch), (fg_item, fg_batch)):
				row = next(row for row in manufacture.items if row.item_code == item_code)
				row.use_serial_batch_fields = 1
				row.batch_no = batch_no
			manufacture.insert().submit()

		# each A's share of a unit rounds to none for one of the entries that made A
		given_back = []
		for _ in range(2):
			disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1)).insert()
			self.pick_in_draft(disassembly, fg_item, batches=frappe._dict({fg_a: 1}))
			disassembly.submit()
			rm_row = next(row for row in disassembly.items if row.item_code == rm_item)
			given_back += frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": rm_row.serial_and_batch_bundle},
				fields=["batch_no", "fg_batch_no"],
			)

		self.assertCountEqual(
			given_back, [{"batch_no": rm_x, "fg_batch_no": fg_a}, {"batch_no": rm_y, "fg_batch_no": fg_a}]
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	def test_disassembly_gives_back_each_component_row_its_own_batches(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "DOWN-.#####",
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100)
		for rate in (10, 20):
			make_stock_entry(item_code=rm_item, target=warehouse, qty=2, basic_rate=rate)
		wo = make_wo_order_test_record(
			item=fg_item, qty=4, source_warehouse=warehouse, wip_warehouse="Work In Progress - _TC"
		)
		frappe.get_doc(make_wo_stock_entry(wo.name, "Material Transfer for Manufacture", 4)).insert().submit()
		manufacture = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 4)).insert()
		manufacture.submit()

		# one row, at its own rate, for each batch consumed
		source_batches = {
			row.name: get_batch_from_bundle(row.serial_and_batch_bundle)
			for row in manufacture.items
			if row.item_code == rm_item
		}
		self.assertEqual(len(set(source_batches.values())), 2)

		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 2)).insert()
		disassembly.submit()

		self.assertEqual(
			{
				row.ste_detail: get_batch_from_bundle(row.serial_and_batch_bundle)
				for row in disassembly.items
				if row.item_code == rm_item
			},
			source_batches,
		)

	def make_manufacture_with_component_rows(
		self, prefix, receipts, rows, fg_quantities=None, row_warehouses=None, wo_qty=None
	):
		"""A work order's Manufacture entry with a component row for each of the rows, which consume the given
		qty of the batches received, by receipt index; it makes the finished good in batches of the given
		quantities, if any.

		row_warehouses: the warehouse of each row, where its batches are moved before the Manufacture
		wo_qty: the work order's qty, when more Manufacture entries are to follow
		"""
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		batch_properties = {
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_number_series": f"{prefix}-.#####",
		}
		rm_item = make_item(properties={"is_stock_item": 1, **batch_properties}).name
		fg_item = make_item(
			properties={"is_stock_item": 1, **(batch_properties if fg_quantities else {})}
		).name
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100)
		rm_batches = [
			get_batch_from_bundle(
				make_stock_entry(item_code=rm_item, target=warehouse, qty=qty, basic_rate=10 * idx)
				.items[0]
				.serial_and_batch_bundle
			)
			for idx, qty in enumerate(receipts, start=1)
		]
		fg_batches = [
			frappe.get_doc({"doctype": "Batch", "item": fg_item, "batch_id": frappe.generate_hash(length=10)})
			.insert()
			.name
			for _qty in fg_quantities or ()
		]
		row_warehouses = row_warehouses or [warehouse] * len(rows)
		for row_warehouse, batches in zip(row_warehouses, rows, strict=True):
			for idx, batch_qty in batches.items():
				if row_warehouse != warehouse:
					make_stock_entry(
						item_code=rm_item,
						source=warehouse,
						target=row_warehouse,
						qty=batch_qty,
						batch_no=rm_batches[idx],
					)

		made = frappe._dict(rm_item=rm_item, fg_item=fg_item, rm_batches=rm_batches, fg_batches=fg_batches)
		made.wo = make_wo_order_test_record(
			item=fg_item,
			qty=wo_qty or sum(sum(row.values()) for row in rows),
			skip_transfer=1,
			source_warehouse=warehouse,
		)
		made.manufacture = self.make_manufacture_of_component_rows(made, rows, fg_quantities, row_warehouses)
		return made

	def make_manufacture_of_component_rows(self, made, rows, fg_quantities=None, row_warehouses=None):
		"""A Manufacture entry of the work order with a component row for each of the rows."""
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		qty = sum(sum(row.values()) for row in rows)
		manufacture = frappe.get_doc(make_wo_stock_entry(made.wo.name, "Manufacture", qty))
		rm_row = next(row for row in manufacture.items if row.item_code == made.rm_item)
		for _row in rows[1:]:
			manufacture.append("items", stock_entry_row(made.rm_item, 1, s_warehouse=rm_row.s_warehouse))
		rm_rows = [row for row in manufacture.items if row.item_code == made.rm_item]
		for row, row_warehouse in zip(rm_rows, row_warehouses or (), strict=False):
			row.s_warehouse = row_warehouse
		bundles = [
			(
				row,
				made.rm_item,
				-sum(batches.values()),
				{made.rm_batches[idx]: qty for idx, qty in batches.items()},
			)
			for row, batches in zip(rm_rows, rows, strict=True)
		]
		if fg_quantities:
			fg_row = next(row for row in manufacture.items if row.item_code == made.fg_item)
			fg_batches = {
				batch: qty for batch, qty in zip(made.fg_batches, fg_quantities, strict=True) if qty
			}
			bundles.append((fg_row, made.fg_item, qty, fg_batches))

		for row, item_code, bundle_qty, batches in bundles:
			row.update({"qty": abs(bundle_qty), "transfer_qty": abs(bundle_qty)})
			row.serial_and_batch_bundle = make_serial_batch_bundle(
				frappe._dict(
					{
						"item_code": item_code,
						"warehouse": row.s_warehouse or row.t_warehouse,
						"qty": bundle_qty,
						"batches": frappe._dict(batches),
						"voucher_type": "Stock Entry",
						"type_of_transaction": "Outward" if bundle_qty < 0 else "Inward",
						"do_not_submit": True,
					}
				)
			).name
		manufacture.insert().submit()
		manufacture.reload()
		return manufacture

	def disassemble_finished_good_batches(self, made, batches, source_entry=None):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry

		qty = sum(batches.values())
		if source_entry:
			disassembly = frappe.get_doc(
				{
					"doctype": "Stock Entry",
					"purpose": "Disassemble",
					"company": "_Test Company",
					"work_order": made.wo.name,
					"source_stock_entry": source_entry,
					"fg_completed_qty": qty,
				}
			)
			disassembly.set_stock_entry_type()
			disassembly.get_items()
		else:
			disassembly = frappe.get_doc(make_wo_stock_entry(made.wo.name, "Disassemble", qty))
		disassembly.insert()
		self.pick_in_draft(disassembly, made.fg_item, batches=frappe._dict(batches))
		disassembly.submit()
		return self.get_parts_given_back(disassembly, made.rm_item)

	def get_parts_given_back(self, disassembly, item_code):
		"""Qty given back of each batch, by the finished good batch it is mapped to."""
		given_back = defaultdict(float)
		for entry in frappe.get_all(
			"Serial and Batch Entry",
			filters={
				"parent": (
					"in",
					[row.serial_and_batch_bundle for row in disassembly.items if row.item_code == item_code],
				)
			},
			fields=["batch_no", "fg_batch_no", "qty"],
		):
			given_back[(entry.batch_no, entry.fg_batch_no)] += entry.qty
		return given_back

	def test_disassemblies_give_back_each_component_row_its_own_part_of_a_shared_batch(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.stock.doctype.stock_entry.services.disassemble import get_bundle_serial_batch

		# the first row takes a unit of X and the unit of Y, the second two units of X
		made = self.make_manufacture_with_component_rows("DSRM", (3, 1), ({0: 1, 1: 1}, {0: 2}))
		source_batches = {
			row.name: get_bundle_serial_batch(row.serial_and_batch_bundle)[1]
			for row in made.manufacture.items
			if row.item_code == made.rm_item
		}

		given_back = defaultdict(lambda: defaultdict(float))
		for _ in range(2):
			disassembly = frappe.get_doc(make_wo_stock_entry(made.wo.name, "Disassemble", 2)).insert()
			disassembly.submit()
			for row in disassembly.items:
				if row.item_code == made.rm_item:
					for batch_no, qty in get_bundle_serial_batch(row.serial_and_batch_bundle)[1].items():
						given_back[row.ste_detail][batch_no] += qty

		self.assertEqual(given_back, source_batches)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_disassembly_gives_back_unmapped_parts_of_component_rows_in_proportion(self):
		made = self.make_manufacture_with_component_rows(
			"DPRM", (12, 24), ({0: 8}, {0: 4}, {1: 24}), fg_quantities=(36,)
		)
		(rm_x, rm_y), (fg_a,) = made.rm_batches, made.fg_batches

		self.assertEqual(
			self.disassemble_finished_good_batches(made, {fg_a: 27}), {(rm_x, fg_a): 9, (rm_y, fg_a): 18}
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_disassembly_gives_back_each_component_row_its_share_of_the_unmapped_parts(self):
		made = self.make_manufacture_with_component_rows(
			"DQRM", (12, 12), ({0: 8}, {1: 8}, {0: 4}, {1: 4}), fg_quantities=(24,)
		)
		(rm_x, rm_y), (fg_a,) = made.rm_batches, made.fg_batches

		self.assertEqual(
			self.disassemble_finished_good_batches(made, {fg_a: 18}), {(rm_x, fg_a): 9, (rm_y, fg_a): 9}
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_disassembly_gives_back_unmapped_parts_of_each_warehouse(self):
		made = self.make_manufacture_with_component_rows(
			"DWRM",
			(6, 2),
			({0: 4}, {0: 2}, {1: 2}),
			fg_quantities=(4, 4),
			row_warehouses=("_Test Warehouse - _TC", "Stores - _TC", "Stores - _TC"),
		)
		(rm_x, rm_y), (fg_a, _fg_b) = made.rm_batches, made.fg_batches

		self.assertEqual(
			self.disassemble_finished_good_batches(made, {fg_a: 4}), {(rm_x, fg_a): 3, (rm_y, fg_a): 1}
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_disassembly_keeps_each_manufacture_entry_s_own_parts(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_fg_mapping,
		)

		fg_properties = {"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DKFG-.#####"}
		wo, rm_item, fg_item, entries = self.make_disassembly_work_order(fg_properties, qty_per_entry=(2, 1))
		(rm_x, fg_a), (rm_y, fg_b) = (
			(
				self.get_row_bundle(entry, rm_item, get_batch_from_bundle),
				self.get_row_bundle(entry, fg_item, get_batch_from_bundle),
			)
			for entry in entries
		)
		# X went into A; the second entry made only B, from Y
		set_fg_mapping(entries[0].name, {row.name: fg_a for row in get_raw_material_entries(entries[0].name)})

		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 2)).insert()
		self.pick_in_draft(disassembly, fg_item, batches=frappe._dict({fg_a: 1, fg_b: 1}))
		disassembly.submit()

		self.assertEqual(self.get_parts_given_back(disassembly, rm_item), {(rm_x, fg_a): 1, (rm_y, fg_b): 1})

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_disassembly_gives_back_the_part_of_a_finished_good_taken_apart_without_it(self):
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_fg_mapping,
		)

		made = self.make_manufacture_with_component_rows(
			"DGNE", (1, 1), ({0: 1, 1: 1},), fg_quantities=(1, 1)
		)
		(rm_x, rm_y), (fg_a, fg_b) = made.rm_batches, made.fg_batches
		self.assertEqual(self.disassemble_finished_good_batches(made, {fg_b: 1}), {(rm_x, fg_b): 1})

		# mapped only now: X, already given back for B, into A
		mapping = {rm_x: fg_a, rm_y: fg_b}
		entries = get_raw_material_entries(made.manufacture.name)
		set_fg_mapping(made.manufacture.name, {row.name: mapping[row.batch_no] for row in entries})
		self.assertEqual(self.disassemble_finished_good_batches(made, {fg_a: 1}), {(rm_y, fg_a): 1})

	def test_disassemblies_of_a_finished_good_give_back_each_part_mapped_to_it_once(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_voucher_fg_mapping,
		)

		warehouse = "_Test Warehouse - _TC"
		rm_item, fg_item = (
			make_item(
				properties={
					"is_stock_item": 1,
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": f"{prefix}-.#####",
				}
			).name
			for prefix in ("DPRM", "DPFG")
		)
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100)
		wo = make_wo_order_test_record(item=fg_item, qty=3, skip_transfer=1, source_warehouse=warehouse)
		rm_x, rm_y = (
			get_batch_from_bundle(
				make_stock_entry(item_code=rm_item, target=warehouse, qty=qty, basic_rate=100)
				.items[0]
				.serial_and_batch_bundle
			)
			for qty in (2, 1)
		)
		fg_a, fg_b = (
			frappe.get_doc({"doctype": "Batch", "item": fg_item, "batch_id": frappe.generate_hash(length=10)})
			.insert()
			.name
			for _ in range(2)
		)

		manufacture = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 3))
		for item_code, batches, sign in ((rm_item, {rm_x: 2, rm_y: 1}, -1), (fg_item, {fg_a: 2, fg_b: 1}, 1)):
			row = next(row for row in manufacture.items if row.item_code == item_code)
			row.serial_and_batch_bundle = make_serial_batch_bundle(
				frappe._dict(
					{
						"item_code": item_code,
						"warehouse": row.s_warehouse or row.t_warehouse,
						"qty": sign * 3,
						"batches": frappe._dict(batches),
						"voucher_type": "Stock Entry",
						"type_of_transaction": "Outward" if sign < 0 else "Inward",
						"do_not_submit": True,
					}
				)
			).name
		manufacture.insert()
		x_entry, y_entry = sorted(get_raw_material_entries(manufacture.name), key=lambda row: row.qty)
		# a unit of X and the unit of Y went into A, the other unit of X into B
		set_voucher_fg_mapping(
			"Stock Entry",
			manufacture.name,
			{
				x_entry.name: [{"target": fg_a, "qty": 1}, {"target": fg_b, "qty": 1}],
				y_entry.name: fg_a,
			},
		)
		manufacture.reload()
		manufacture.submit()

		given_back = []
		for _ in range(2):
			disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1)).insert()
			self.pick_in_draft(disassembly, fg_item, batches=frappe._dict({fg_a: 1}))
			disassembly.submit()
			rm_row = next(row for row in disassembly.items if row.item_code == rm_item)
			given_back += frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": rm_row.serial_and_batch_bundle},
				fields=["batch_no", "fg_batch_no"],
			)

		self.assertCountEqual(
			given_back, [{"batch_no": rm_x, "fg_batch_no": fg_a}, {"batch_no": rm_y, "fg_batch_no": fg_a}]
		)

	def test_disassembly_parts_are_mapped_to_finished_goods_after_submit(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_voucher_fg_mapping,
		)

		wo, _rm_item, fg_item, entries = self.make_disassembly_work_order(
			{"has_serial_no": 1, "serial_no_series": "DPMS-.#####"}, qty_per_entry=(2,)
		)
		serial_no = self.get_row_bundle(entries[0], fg_item, get_serial_nos_from_bundle)[0]
		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 2)).insert()
		self.assertRaisesRegex(
			frappe.ValidationError,
			"once it is submitted",
			set_voucher_fg_mapping,
			"Stock Entry",
			disassembly.name,
			{},
		)

		disassembly.submit()
		# two finished goods taken apart from an unmapped Manufacture: the part is not mapped by itself
		[part] = get_raw_material_entries(disassembly.name, is_disassembly=True)
		self.assertFalse(part.fg_serial_no)

		set_voucher_fg_mapping("Stock Entry", disassembly.name, {part.name: serial_no})
		self.assertEqual(frappe.db.get_value("Serial and Batch Entry", part.name, "fg_serial_no"), serial_no)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_mapping_saved_on_a_disassembly_does_not_change_the_next_one(self):
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_raw_material_entries,
			set_voucher_fg_mapping,
		)

		made = self.make_manufacture_with_component_rows(
			"DMSN", (2, 2), ({0: 1, 1: 2},), fg_quantities=(2, 1), wo_qty=4
		)
		(rm_x, rm_y), (fg_a, fg_b) = made.rm_batches, made.fg_batches
		# a later entry also made A, from X
		later = self.make_manufacture_of_component_rows(made, ({0: 1},), fg_quantities=(1, 0))
		[entry] = get_raw_material_entries(later.name)
		set_voucher_fg_mapping("Stock Entry", later.name, {entry.name: fg_a})

		# X and Y come back from the first entry, unmapped
		self.assertEqual(
			self.disassemble_finished_good_batches(made, {fg_a: 1, fg_b: 1}),
			{(rm_x, None): 1, (rm_y, None): 1},
		)
		disassembly = frappe.get_last_doc("Stock Entry", {"purpose": "Disassemble"})
		part = next(
			row
			for row in get_raw_material_entries(disassembly.name, is_disassembly=True)
			if row.batch_no == rm_x
		)
		set_voucher_fg_mapping("Stock Entry", disassembly.name, {part.name: fg_a})

		# the X of the later entry is still there to give back
		self.assertEqual(
			self.disassemble_finished_good_batches(made, {fg_a: 1}, source_entry=later.name),
			{(rm_x, fg_a): 1},
		)

	def test_disassembly_after_material_transfer_returns_consumed_batches(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "DIST-.#####",
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100)
		batches = [
			get_batch_from_bundle(
				make_stock_entry(item_code=rm_item, target=warehouse, qty=5, basic_rate=100)
				.items[0]
				.serial_and_batch_bundle
			)
			for _ in range(2)
		]
		wo = make_wo_order_test_record(
			item=fg_item, qty=10, source_warehouse=warehouse, wip_warehouse="Work In Progress - _TC"
		)
		frappe.get_doc(
			make_wo_stock_entry(wo.name, "Material Transfer for Manufacture", 10)
		).insert().submit()
		for _ in range(2):
			frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 5)).insert().submit()

		returned = []
		for _ in range(2):
			disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 5))
			disassembly.insert().submit()
			rm_row = next(row for row in disassembly.items if row.item_code == rm_item)
			returned.append(get_batch_from_bundle(rm_row.serial_and_batch_bundle))

		self.assertEqual(sorted(returned), sorted(batches))

	def test_disassembly_picks_finished_serial_nos_from_its_source_warehouse(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse, other_warehouse = "_Test Warehouse - _TC", "Stores - _TC"
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "DISFG-.#####"}
		).name
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100)
		make_stock_entry(item_code=rm_item, target=warehouse, qty=2, basic_rate=100)
		wo = make_wo_order_test_record(item=fg_item, qty=2, skip_transfer=1, source_warehouse=warehouse)

		frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1)).insert().submit()
		wo.db_set("fg_warehouse", other_warehouse)
		manufacture = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", 1)).insert()
		manufacture.submit()
		manufacture.reload()
		fg_row = next(row for row in manufacture.items if row.item_code == fg_item)

		disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 1))
		disassembly.insert().submit()
		disassembled_row = next(row for row in disassembly.items if row.item_code == fg_item)

		self.assertEqual(disassembled_row.s_warehouse, other_warehouse)
		self.assertEqual(
			get_serial_nos_from_bundle(disassembled_row.serial_and_batch_bundle),
			get_serial_nos_from_bundle(fg_row.serial_and_batch_bundle),
		)

	def test_disassembly_skips_batch_left_with_rounding_residue(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "DISR-.#####",
				"stock_uom": "Kg",
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(
			item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, rate=100, do_not_submit=True
		)
		bom.items[0].qty = 0.1
		bom.submit()
		first_batch, second_batch = (
			get_batch_from_bundle(
				make_stock_entry(item_code=rm_item, target=warehouse, qty=1, basic_rate=100)
				.items[0]
				.serial_and_batch_bundle
			)
			for _ in range(2)
		)
		wo = make_wo_order_test_record(
			item=fg_item, qty=6, skip_transfer=1, source_warehouse=warehouse, bom_no=bom.name
		)

		# 0.1 + 0.2 of the first batch leaves a float residue once 0.3 is disassembled
		for fg_qty, batch_no in ((1, first_batch), (2, first_batch), (3, second_batch)):
			manufacture = frappe.get_doc(make_wo_stock_entry(wo.name, "Manufacture", fg_qty))
			rm_row = next(row for row in manufacture.items if row.item_code == rm_item)
			rm_row.use_serial_batch_fields = 1
			rm_row.batch_no = batch_no
			manufacture.insert().submit()

		returned = []
		for _ in range(2):
			disassembly = frappe.get_doc(make_wo_stock_entry(wo.name, "Disassemble", 3))
			disassembly.insert().submit()
			rm_row = next(row for row in disassembly.items if row.item_code == rm_item)
			returned.append(get_batch_from_bundle(rm_row.serial_and_batch_bundle))

		self.assertEqual(returned, [first_batch, second_batch])

	def test_disassemble_entry_without_wo(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		fg_item = make_item("_Disassemble Mobile", properties={"is_stock_item": 1}).name
		rm_item1 = make_item("_Disassemble Temper Glass", properties={"is_stock_item": 1}).name
		rm_item2 = make_item("_Disassemble Battery", properties={"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"

		# Stock up the FG item (what we'll disassemble)
		make_stock_entry(item_code=fg_item, target=warehouse, qty=5, purpose="Material Receipt")

		bom_no = make_bom(item=fg_item, raw_materials=[rm_item1, rm_item2]).name

		se = make_stock_entry(item_code=fg_item, qty=1, purpose="Disassemble", do_not_save=True)
		se.from_bom = 1
		se.use_multi_level_bom = 1
		se.bom_no = bom_no
		se.fg_completed_qty = 1
		se.from_warehouse = warehouse
		se.to_warehouse = warehouse

		se.get_items()
		# Verify FG as source (being consumed)
		fg_items = [d for d in se.items if d.is_finished_item]
		self.assertEqual(len(fg_items), 1)
		self.assertEqual(fg_items[0].item_code, fg_item)
		self.assertEqual(fg_items[0].qty, 1)
		self.assertEqual(fg_items[0].s_warehouse, warehouse)
		self.assertFalse(fg_items[0].t_warehouse)

		# Verify RM as target (being received)
		rm_items = {d.item_code: d for d in se.items if not d.is_finished_item}
		self.assertEqual(len(rm_items), 2)
		self.assertIn(rm_item1, rm_items)
		self.assertIn(rm_item2, rm_items)
		self.assertEqual(rm_items[rm_item1].qty, 1)
		self.assertEqual(rm_items[rm_item2].qty, 1)
		self.assertEqual(rm_items[rm_item1].t_warehouse, warehouse)
		self.assertFalse(rm_items[rm_item1].s_warehouse)

		se.calculate_rate_and_amount()
		se.save()
		se.submit()

	def test_bom_rows_in_non_stock_uom_are_converted_once(self):
		box = [{"uom": "Box", "conversion_factor": 12}]
		rm_item = make_item("_Test BOM Box Raw Material", {"is_stock_item": 1, "uoms": box}).name
		secondary_item = make_item("_Test BOM Box Secondary Item", {"is_stock_item": 1, "uoms": box}).name
		fg_item = make_item("_Test BOM Box Finished Good", {"is_stock_item": 1}).name
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company",
				"quantity": 1,
				"items": [
					{"item_code": rm_item, "qty": 1, "uom": "Box", "conversion_factor": 12, "rate": 10}
				],
				"secondary_items": [
					{
						"item_code": secondary_item,
						"qty": 1,
						"uom": "Box",
						"conversion_factor": 12,
						"secondary_item_type": "Scrap",
					}
				],
			}
		)
		bom.insert()
		bom.submit()

		for purpose in ("Manufacture", "Repack", "Material Issue", "Disassemble"):
			with self.subTest(purpose=purpose):
				se = frappe.get_doc(
					{
						"doctype": "Stock Entry",
						"company": "_Test Company",
						"purpose": purpose,
						"posting_date": nowdate(),
						"posting_time": nowtime(),
						"from_bom": 1,
						"bom_no": bom.name,
						"use_multi_level_bom": 0,
						"fg_completed_qty": 2,
						"from_warehouse": "_Test Warehouse - _TC",
						"to_warehouse": "_Test Warehouse - _TC",
					}
				)
				se.set_stock_entry_type()
				se.get_items()
				se.insert()

				bom_rows = [row for row in se.items if row.item_code != fg_item]
				self.assertTrue(bom_rows)
				for row in bom_rows:
					self.assertEqual(row.transfer_qty, 24)

	def test_disassemble_blocks_finished_good_qty_tampering(self):
		# A disassembly consuming N finished goods must consume exactly N (in stock UOM).
		# Switching the finished-good row to a larger UOM with a tiny conversion_factor previously
		# let a user consume ~0 finished goods while still producing the full raw materials --
		# minting inventory. The quantity invariant must reject this.
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		fg_item = make_item("_Disassemble Mint FG", properties={"is_stock_item": 1}).name
		rm_item1 = make_item("_Disassemble Mint RM1", properties={"is_stock_item": 1}).name
		rm_item2 = make_item("_Disassemble Mint RM2", properties={"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"

		# Give the finished good a non-stock UOM. When uom == stock_uom the system resets the
		# conversion_factor to 1, so the tamper is only possible (and worth guarding) on a
		# non-stock UOM, where the user-supplied conversion_factor is preserved.
		if not frappe.db.get_value("UOM Conversion Detail", {"parent": fg_item, "uom": "Box"}):
			item_doc = frappe.get_doc("Item", fg_item)
			item_doc.append("uoms", {"uom": "Box", "conversion_factor": 0.01})
			item_doc.save(ignore_permissions=True)

		make_stock_entry(item_code=fg_item, target=warehouse, qty=100, purpose="Material Receipt")
		bom_no = make_bom(item=fg_item, raw_materials=[rm_item1, rm_item2]).name

		se = make_stock_entry(item_code=fg_item, qty=100, purpose="Disassemble", do_not_save=True)
		se.from_bom = 1
		se.use_multi_level_bom = 1
		se.bom_no = bom_no
		se.fg_completed_qty = 100
		se.from_warehouse = warehouse
		se.to_warehouse = warehouse
		se.get_items()

		# Tamper the finished-good row: a tiny conversion factor on the larger UOM means only
		# 100 * 0.01 = 1 unit is actually consumed, while raw materials are still produced at full
		# quantity. The finished-good consumption invariant must reject the save.
		fg_row = next(d for d in se.items if d.is_finished_item)
		fg_row.uom = "Box"
		fg_row.conversion_factor = 0.01

		self.assertRaises(frappe.ValidationError, se.save)

	def test_sample_retention_stock_entry(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			move_sample_to_retention_warehouse,
		)

		frappe.db.set_value(
			"Company", "_Test Company", "sample_retention_warehouse", "_Test Warehouse 1 - _TC"
		)
		warehouse = "_Test Warehouse - _TC"
		retain_sample_item = make_item(
			"Retain Sample Item",
			properties={
				"is_stock_item": 1,
				"retain_sample": 1,
				"sample_quantity": 2,
				"has_batch_no": 1,
				"has_serial_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SAMPLE-RET-.#####",
				"serial_no_series": "SAMPLE-RET-SN-.#####",
			},
		)
		material_receipt = make_stock_entry(
			item_code=retain_sample_item.item_code, target=warehouse, qty=10, purpose="Material Receipt"
		)

		source_sabb = frappe.get_doc(
			"Serial and Batch Bundle", material_receipt.items[0].serial_and_batch_bundle
		)
		batch = source_sabb.entries[0].batch_no
		serial_nos = [entry.serial_no for entry in source_sabb.entries]

		sample_entry = frappe.get_doc(
			move_sample_to_retention_warehouse(material_receipt.company, material_receipt.items)
		)
		sample_entry.submit()
		target_sabb = frappe.get_doc("Serial and Batch Bundle", sample_entry.items[0].serial_and_batch_bundle)

		self.assertEqual(sample_entry.items[0].transfer_qty, 2)
		self.assertEqual(target_sabb.entries[0].batch_no, batch)
		self.assertEqual([entry.serial_no for entry in target_sabb.entries], serial_nos[:2])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 0})
	def test_raw_material_missing_validation(self):
		stock_entry = make_stock_entry(
			item_code="_Test Item",
			qty=1,
			target="_Test Warehouse - _TC",
			do_not_save=True,
		)

		stock_entry.purpose = "Manufacture"
		stock_entry.stock_entry_type = "Manufacture"
		stock_entry.items[0].is_finished_item = 1

		self.assertRaises(
			frappe.ValidationError,
			stock_entry.save,
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"material_consumption": 1,
			"backflush_raw_materials_based_on": "BOM",
			"validate_components_quantities_per_bom": 1,
		},
	)
	def test_validation_as_per_bom_with_continuous_raw_material_consumption(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as _make_stock_entry
		from erpnext.manufacturing.doctype.work_order.work_order import make_work_order

		fg_item = make_item("_Mobiles", properties={"is_stock_item": 1}).name
		rm_item1 = make_item("_Battery", properties={"is_stock_item": 1}).name
		warehouse = "Stores - WP"
		bom_no = make_bom(item=fg_item, raw_materials=[rm_item1]).name
		se = make_stock_entry(
			item_code=rm_item1, target=warehouse, qty=5, rate=10, purpose="Material Receipt"
		)

		work_order = make_work_order(bom_no, fg_item, 5)
		work_order.company = se.company
		work_order.skip_transfer = 1
		work_order.source_warehouse = warehouse
		work_order.fg_warehouse = warehouse
		work_order.submit()

		frappe.get_doc(_make_stock_entry(work_order.name, "Material Consumption for Manufacture", 5)).submit()
		frappe.get_doc(_make_stock_entry(work_order.name, "Manufacture", 5)).submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"material_consumption": 1, "backflush_raw_materials_based_on": "BOM"},
	)
	def test_qi_not_required_for_material_consumption_for_manufacture(self):
		"""An inspection_required BOM inspects the finished good (the Manufacture rule),
		not each consumed raw material, so Material Consumption for Manufacture (whose
		rows are outgoing only) must still submit without a Quality Inspection."""
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as _make_stock_entry
		from erpnext.manufacturing.doctype.work_order.work_order import make_work_order

		fg_item = make_item("_Test QI Consumption FG", properties={"is_stock_item": 1}).name
		rm_item = make_item("_Test QI Consumption RM", properties={"is_stock_item": 1}).name
		warehouse = "Stores - WP"

		bom = make_bom(item=fg_item, raw_materials=[rm_item], do_not_submit=True)
		bom.inspection_required = 1
		bom.submit()

		se = make_stock_entry(item_code=rm_item, target=warehouse, qty=5, rate=10, purpose="Material Receipt")

		work_order = make_work_order(bom.name, fg_item, 5)
		work_order.company = se.company
		work_order.skip_transfer = 1
		work_order.source_warehouse = warehouse
		work_order.fg_warehouse = warehouse
		work_order.submit()

		consumption = frappe.get_doc(
			_make_stock_entry(work_order.name, "Material Consumption for Manufacture", 5)
		)
		# the mapper copies inspection_required from the BOM ...
		self.assertEqual(consumption.inspection_required, 1)
		# ... but the consumed rows are outgoing-only, so no QI is required and submit succeeds
		consumption.submit()
		self.assertEqual(consumption.docstatus, 1)

	def test_qi_creation_with_naming_rule_company_condition(self):
		"""
		Unit test case to check the document naming rule with company condition
		For Quality Inspection, when created from Stock Entry.
		"""
		from erpnext.controllers.stock_controller import make_quality_inspections
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		# create a separate company to handle document naming rule with company condition
		qc_company = "Test Quality Company"

		# create document naming rule based on that for Quality Inspection Doctype
		qc_naming_rule = frappe.new_doc(
			"Document Naming Rule", document_type="Quality Inspection", prefix="NQC.-ST-", prefix_digits=5
		)
		qc_naming_rule.append("conditions", {"field": "company", "condition": "=", "value": qc_company})
		qc_naming_rule.save()

		warehouse = create_warehouse(warehouse_name="Test QI Warehouse", company=qc_company)
		item = create_item(
			item_code="Test QI DNR Item",
			is_stock_item=1,
		)

		# create inward stock entry
		stock_entry = make_stock_entry(
			item_code=item.item_code,
			target=warehouse,
			qty=10,
			basic_rate=100,
			inspection_required=True,
			do_not_submit=True,
		)

		# create QI from Stock Entry and check the naming series generated.
		qi = make_quality_inspections(
			stock_entry.company,
			stock_entry.doctype,
			stock_entry.name,
			stock_entry.as_dict().get("items"),
			"Incoming",
		)
		self.assertEqual(qi[0], "NQC-ST-00001")

		# delete naming rule
		frappe.delete_doc("Document Naming Rule", qc_naming_rule.name)

	def test_co_by_product(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		frappe.set_value("UOM", "Nos", "must_be_whole_number", 0)

		fg_item = make_item("FG Item", properties={"is_stock_item": 1}).name
		rm_item = make_item("RM Item", properties={"is_stock_item": 1}).name
		scrap_item = make_item("Scrap Item", properties={"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=rm_item, target=warehouse, qty=5, rate=10, purpose="Material Receipt")

		bom_no = make_bom(
			item=fg_item, raw_materials=[rm_item], scrap_items=[scrap_item], process_loss_percentage=10
		).name
		se = make_stock_entry(item_code=fg_item, qty=5, purpose="Manufacture", do_not_save=True)
		se.from_bom = 1
		se.bom_no = bom_no
		se.fg_completed_qty = 5
		se.from_warehouse = warehouse
		se.to_warehouse = "_Test Warehouse 1 - _TC"
		se.get_items()
		se.save()
		se.reload()

		self.assertEqual(se.items[1].qty, 4.5)
		self.assertEqual(se.items[1].amount, 45)
		self.assertEqual(se.items[2].qty, 4.5)
		self.assertEqual(se.items[2].amount, 5)

	def test_repack_output_takes_the_consumed_value(self):
		warehouse = "_Test Warehouse - _TC"
		for properties in (
			{},
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "RPB-.#####"},
			{"has_serial_no": 1, "serial_no_series": "RPS-.#####"},
		):
			raw_material = make_item(properties={"valuation_method": "Moving Average"}).name
			output = make_item(properties={"valuation_method": "Moving Average", **properties}).name
			make_stock_entry(item_code=raw_material, target=warehouse, qty=8, rate=209.416)
			make_stock_entry(item_code=raw_material, target=warehouse, qty=2, rate=19.14)

			repack = self.make_repack(raw_material, 5, warehouse, output, 11)

			self.assertEqual(self.get_value_change(repack, raw_material), -856.81)
			self.assertEqual(self.get_value_change(repack, output), 856.81)

			issue = make_stock_entry(item_code=output, source=warehouse, qty=5)
			self.assertEqual(self.get_value_change(issue, output), -389.46)

	def test_repack_output_leaves_out_warehouse_moves(self):
		raw_material, moved, output = (
			make_item(properties={"valuation_method": "FIFO"}).name for _ in range(3)
		)
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=raw_material, target=warehouse, qty=1, rate=100)
		make_stock_entry(item_code=moved, target=warehouse, qty=1, rate=200)
		repack = make_stock_entry(
			item_code=raw_material, source=warehouse, qty=1, purpose="Repack", do_not_save=True
		)
		repack.append(
			"items",
			{
				"item_code": moved,
				"s_warehouse": warehouse,
				"t_warehouse": "_Test Warehouse 1 - _TC",
				"qty": 1,
			},
		)
		repack.append(
			"items", {"item_code": output, "t_warehouse": warehouse, "qty": 1, "is_finished_item": 1}
		)
		repack.submit()

		self.assertEqual(self.get_value_change(repack, output), 100)

	def test_manufacture_outputs_split_the_consumed_value_without_a_remainder(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_manufacture_entry

		finished_good, raw_material, by_product, co_product = (
			make_item(properties={"valuation_method": "FIFO"}).name for _ in range(4)
		)
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=raw_material, target=warehouse, qty=6, rate=34.417)

		bom = frappe.new_doc("BOM")
		bom.update({"item": finished_good, "quantity": 2, "company": "_Test Company", "currency": "INR"})
		bom.append(
			"items", {"item_code": raw_material, "qty": 6, "rate": 34.417, "source_warehouse": warehouse}
		)
		for item_code, secondary_item_type, qty, share in (
			(by_product, "By-Product", 3, 12.5),
			(co_product, "Co-Product", 2, 5),
		):
			bom.append(
				"secondary_items",
				{
					"item_code": item_code,
					"secondary_item_type": secondary_item_type,
					"qty": qty,
					"cost_allocation_per": share,
					"valuation_type": "% of Component Cost",
				},
			)
		bom.save()
		bom.submit()

		work_order = frappe.new_doc("Work Order")
		work_order.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": finished_good,
				"bom_no": bom.name,
				"qty": 2,
				"stock_uom": "_Test UOM",
				"skip_transfer": 1,
			}
		)
		work_order.get_items_and_operations_from_bom()
		work_order.submit()

		entry = frappe.get_doc(make_manufacture_entry(work_order.name, "Manufacture", 2))
		entry.insert()
		entry.submit()

		value_changes = frappe.get_all(
			"Stock Ledger Entry",
			{"voucher_no": entry.name, "is_cancelled": 0},
			pluck="stock_value_difference",
		)
		self.assertEqual(flt(sum(value_changes), 2), 0)

	def test_repack_output_keeps_its_landed_cost(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)

		raw_material, output = (make_item(properties={"valuation_method": "FIFO"}).name for _ in range(2))
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=raw_material, target=warehouse, qty=1, rate=100)
		repack = self.make_repack(raw_material, 1, warehouse, output, 1)

		lcv = make_landed_cost_voucher(
			receipt_document_type="Stock Entry", receipt_document=repack.name, charges=20, do_not_save=True
		)
		lcv.get_items_from_purchase_receipts()
		lcv.insert()
		lcv.submit()

		self.assertEqual(self.get_value_change(repack, output), 120)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "get_rm_cost_from_consumption_entry": 1}
	)
	def test_manufacture_keeps_the_cost_of_its_consumption_entry(self):
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_from_wo,
		)

		raw_material, finished_good = (make_item(properties={"is_stock_item": 1}).name for _ in range(2))
		warehouse = "_Test Warehouse - _TC"
		bom = frappe.new_doc("BOM")
		bom.update({"item": finished_good, "quantity": 10, "company": "_Test Company", "currency": "INR"})
		bom.append("items", {"item_code": raw_material, "qty": 10})
		bom.insert()
		bom.submit()

		make_stock_entry(item_code=raw_material, target=warehouse, qty=10, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=finished_good,
			bom_no=bom.name,
			qty=10,
			skip_transfer=1,
			source_warehouse=warehouse,
		)
		frappe.get_doc(
			make_stock_entry_from_wo(work_order.name, "Material Consumption for Manufacture", 10)
		).submit()
		manufacture = frappe.get_doc(make_stock_entry_from_wo(work_order.name, "Manufacture", 10))
		manufacture.submit()

		self.assertEqual(self.get_value_change(manufacture, finished_good), 1000)

	def test_repack_output_stays_non_negative_after_repost(self):
		raw_material, output = (
			make_item(properties={"valuation_method": "Moving Average"}).name for _ in range(2)
		)
		scrap = make_item(properties={"valuation_rate": 80}).name
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(
			item_code=raw_material, target=warehouse, qty=1, rate=100, posting_date=add_days(today(), -3)
		)
		repack = make_stock_entry(
			item_code=raw_material,
			source=warehouse,
			qty=1,
			purpose="Repack",
			posting_date=add_days(today(), -1),
			do_not_save=True,
		)
		repack.append(
			"items", {"item_code": output, "t_warehouse": warehouse, "qty": 1, "is_finished_item": 1}
		)
		repack.append(
			"items", {"item_code": scrap, "t_warehouse": warehouse, "qty": 1, "secondary_item_type": "Scrap"}
		)
		repack.submit()
		self.assertEqual(self.get_value_change(repack, output), 20)

		make_stock_entry(
			item_code=raw_material,
			target=warehouse,
			qty=1,
			rate=0,
			allow_zero_valuation_rate=1,
			posting_date=add_days(today(), -5),
		)

		self.assertEqual(self.get_value_change(repack, output), 0)

	def make_repack(self, raw_material, qty, warehouse, output, output_qty):
		repack = make_stock_entry(
			item_code=raw_material, source=warehouse, qty=qty, purpose="Repack", do_not_save=True
		)
		repack.append(
			"items", {"item_code": output, "t_warehouse": warehouse, "qty": output_qty, "is_finished_item": 1}
		)
		repack.submit()
		return repack

	def get_value_change(self, stock_entry, item_code):
		return frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": stock_entry.name, "item_code": item_code, "is_cancelled": 0},
			"stock_value_difference",
		)

	def test_repack_takes_manual_finished_good_value_out_of_the_cost(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		entry = self.make_entry_with_rows(
			"Repack",
			stock_entry_row(rm_item, 10, s_warehouse="_Test Warehouse - _TC"),
			stock_entry_row(
				fg_item,
				5,
				t_warehouse="_Test Warehouse 1 - _TC",
				is_finished_item=1,
				set_basic_rate_manually=1,
				basic_rate=100,
			),
			stock_entry_row(fg_item, 5, t_warehouse="_Test Warehouse 1 - _TC", is_finished_item=1),
		)

		self.assertEqual([d.basic_amount for d in entry.items if d.is_finished_item], [500, 500])

	def test_repack_submitted_in_one_call_needs_manual_rates_for_two_finished_goods(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		first_output = make_item(properties={"is_stock_item": 1}).name
		second_output = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"multiple finished goods",
			self.make_entry_with_rows,
			"Repack",
			stock_entry_row(rm_item, 10, s_warehouse="_Test Warehouse - _TC"),
			stock_entry_row(first_output, 1, t_warehouse="_Test Warehouse - _TC"),
			stock_entry_row(second_output, 9, t_warehouse="_Test Warehouse - _TC"),
			docstatus=1,
		)

	def test_repack_needs_manual_rates_on_every_row_of_two_finished_goods(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		first_output = make_item(properties={"is_stock_item": 1}).name
		second_output = make_item(properties={"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"
		manual_rate = {"set_basic_rate_manually": 1, "basic_rate": 100}
		make_stock_entry(item_code=rm_item, target=warehouse, qty=10, basic_rate=100)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"multiple finished goods",
			self.make_entry_with_rows,
			"Repack",
			stock_entry_row(rm_item, 10, s_warehouse=warehouse),
			stock_entry_row(first_output, 1, t_warehouse=warehouse),
			stock_entry_row(first_output, 1, t_warehouse=warehouse, **manual_rate),
			stock_entry_row(second_output, 1, t_warehouse=warehouse),
			stock_entry_row(second_output, 1, t_warehouse=warehouse, **manual_rate),
		)

	def test_finished_good_takes_the_share_of_a_co_product_not_made(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		co_product = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		bom = frappe.new_doc("BOM")
		bom.update({"item": fg_item, "quantity": 1, "company": "_Test Company", "currency": "INR"})
		bom.append("items", {"item_code": rm_item, "qty": 2, "rate": 100})
		bom.append(
			"secondary_items",
			{
				"item_code": co_product,
				"secondary_item_type": "Co-Product",
				"qty": 1,
				"cost_allocation_per": 20,
				"valuation_type": "% of Component Cost",
			},
		)
		bom.submit()

		entry = frappe.new_doc("Stock Entry")
		entry.purpose = "Manufacture"
		entry.update(
			{
				"company": "_Test Company",
				"from_bom": 1,
				"bom_no": bom.name,
				"fg_completed_qty": 1,
				"from_warehouse": "_Test Warehouse - _TC",
				"to_warehouse": "_Test Warehouse - _TC",
			}
		)
		entry.set_stock_entry_type()
		entry.get_items()
		entry.items = [d for d in entry.items if d.item_code != co_product]
		entry.insert()

		self.assertEqual([d.basic_amount for d in entry.items if d.is_finished_item], [200])

	def test_manufacture_refuses_an_output_that_is_neither_finished_good_nor_secondary(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		other_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 500}).name
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		self.assertRaises(
			frappe.ValidationError,
			self.make_entry_with_rows,
			"Manufacture",
			stock_entry_row(rm_item, 2, s_warehouse="_Test Warehouse - _TC"),
			stock_entry_row(fg_item, 1, t_warehouse="_Test Warehouse 1 - _TC", is_finished_item=1),
			stock_entry_row(other_item, 1, t_warehouse="_Test Warehouse 1 - _TC"),
			fg_completed_qty=1,
		)

	def test_bom_disassembly_values_components_per_stock_uom(self):
		entry = self.make_bom_disassembly()
		self.assertEqual([(d.transfer_qty, d.basic_rate) for d in entry.items if d.t_warehouse], [(1, 100)])

	def test_bom_disassembly_refuses_component_qty_not_in_the_bom(self):
		self.assertRaises(frappe.ValidationError, self.make_bom_disassembly, component_qty=10)

	def test_bom_disassembly_checks_secondary_rows_too(self):
		self.assertRaisesRegex(
			frappe.ValidationError,
			"does not match the BOM quantity",
			self.make_bom_disassembly,
			component_qty=10,
			secondary_item_type="Scrap",
		)

	def make_bom_disassembly(self, component_qty=None, secondary_item_type=None):
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Kg",
				"uoms": [{"uom": "Gram", "conversion_factor": 0.001}],
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		make_stock_entry(item_code=fg_item, target="_Test Warehouse - _TC", qty=2, basic_rate=50)

		bom = frappe.new_doc("BOM")
		bom.update({"item": fg_item, "quantity": 1, "company": "_Test Company", "currency": "INR"})
		bom.append("items", {"item_code": rm_item, "qty": 500, "uom": "Gram", "conversion_factor": 0.001})
		bom.submit()

		entry = frappe.new_doc("Stock Entry")
		entry.purpose = "Disassemble"
		entry.update(
			{
				"company": "_Test Company",
				"bom_no": bom.name,
				"use_multi_level_bom": 0,
				"fg_completed_qty": 2,
				"from_warehouse": "_Test Warehouse - _TC",
				"to_warehouse": "_Test Warehouse - _TC",
			}
		)
		entry.set_stock_entry_type()
		entry.get_items()
		for row in entry.items:
			if component_qty and row.item_code == rm_item:
				row.qty = component_qty
				row.secondary_item_type = secondary_item_type

		entry.insert()
		return entry

	def test_stock_in_from_transit_must_take_the_sent_item_from_transit(self):
		item_code = make_item(properties={"is_stock_item": 1}).name
		other_item = make_item(properties={"is_stock_item": 1}).name
		for item in (item_code, other_item):
			make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=20, basic_rate=100)

		outward = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target="Goods In Transit - _TC",
			add_to_transit=1,
			qty=10,
		)

		for field, value in (("s_warehouse", "_Test Warehouse - _TC"), ("item_code", other_item)):
			stock_in = make_stock_in_entry(outward.name)
			stock_in.items[0].t_warehouse = "_Test Warehouse 1 - _TC"
			stock_in.items[0].set(field, value)
			self.assertRaises(frappe.ValidationError, stock_in.insert)

		plain_transfer = make_stock_entry(
			item_code=item_code, source="_Test Warehouse - _TC", target="_Test Warehouse 1 - _TC", qty=1
		)
		self.assertRaises(frappe.ValidationError, make_stock_in_entry, plain_transfer.name)

	def test_expired_batch_items_need_batch_read_and_leave_out_batches_expiring_today(self):
		from erpnext.stock.doctype.batch.test_batch import make_new_batch
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_expired_batch_items,
			get_expired_batches,
		)

		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		expiring_today = make_new_batch(
			batch_id=frappe.generate_hash("", 8), item_code=item, expiry_date=today()
		).name
		self.assertNotIn(expiring_today, get_expired_batches())

		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")
		self.assertRaises(frappe.PermissionError, get_expired_batch_items)

	def make_entry_with_rows(self, purpose, *rows, **kwargs):
		entry = frappe.new_doc("Stock Entry")
		entry.company = kwargs.pop("company", "_Test Company")
		entry.purpose = purpose
		entry.set_stock_entry_type()
		entry.update(kwargs)
		for row in rows:
			entry.append("items", row)

		entry.insert()
		return entry

	def test_submit_locks_bins_before_validate(self):
		from unittest.mock import patch

		from frappe.utils import get_datetime

		from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry
		from erpnext.stock.utils import lock_bins

		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PTRB-.#####",
			}
		).name
		receipt = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=2, rate=100)
		transfer = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			qty=1,
			batch_no=get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle),
			do_not_submit=True,
		)

		calls = []
		validate = StockEntry.validate
		lock_time = get_datetime(f"{transfer.posting_date} 23:59:59.123456")
		with (
			patch(
				"erpnext.stock.utils.lock_bins",
				lambda item_warehouses: calls.append("lock_bins") or lock_bins(item_warehouses),
			),
			patch.object(StockEntry, "validate", lambda doc: calls.append("validate") or validate(doc)),
			patch("erpnext.utilities.transaction_base.now_datetime", return_value=lock_time),
		):
			transfer.submit()

		self.assertEqual(calls, ["lock_bins", "validate"])
		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": transfer.name},
			fields=["posting_datetime", "serial_and_batch_bundle"],
		)
		self.assertEqual(len(sles), 2)
		for sle in sles:
			self.assertEqual(get_datetime(sle.posting_datetime), lock_time)
			bundle_time = frappe.db.get_value(
				"Serial and Batch Bundle", sle.serial_and_batch_bundle, "posting_datetime"
			)
			self.assertEqual(get_datetime(bundle_time), lock_time)


class TestStockEntryCoverage(ERPNextTestSuite):
	"""Tests for functions previously lacking dedicated coverage."""

	# ── ceil_qty_if_uom_has_whole_number ──────────────────────────────────────

	def test_ceil_qty_rounds_up_for_whole_number_uom(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			ceil_qty_if_uom_has_whole_number,
		)

		frappe.set_value("UOM", "Nos", "must_be_whole_number", 1)
		self.assertEqual(ceil_qty_if_uom_has_whole_number(2.3, "Nos"), 3)
		self.assertEqual(ceil_qty_if_uom_has_whole_number(3 * 0.1 / 0.3, "Nos"), 1)
		self.assertEqual(ceil_qty_if_uom_has_whole_number(1 / 2500, "Nos"), 1)
		frappe.set_value("UOM", "Nos", "must_be_whole_number", 0)

	def test_ceil_qty_ignores_float_noise(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			ceil_qty_if_uom_has_whole_number,
		)

		frappe.set_value("UOM", "Nos", "must_be_whole_number", 1)
		self.assertEqual(ceil_qty_if_uom_has_whole_number(0.07 * 100, "Nos"), 7)

	def test_ceil_qty_no_rounding_for_decimal_uom(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			ceil_qty_if_uom_has_whole_number,
		)

		frappe.set_value("UOM", "Nos", "must_be_whole_number", 0)
		self.assertEqual(ceil_qty_if_uom_has_whole_number(2.3, "Nos"), 2.3)

	# ── get_uom_details ────────────────────────────────────────────────────────

	def test_get_uom_details_returns_conversion_factor_and_transfer_qty(self):
		from erpnext.stock.doctype.stock_entry.stock_entry import get_uom_details

		result = get_uom_details("_Test Item", "Nos", 5)
		self.assertEqual(flt(result.get("conversion_factor")), 1.0)
		self.assertEqual(flt(result.get("transfer_qty")), 5.0)

	# ── get_warehouse_details ──────────────────────────────────────────────────

	def test_get_warehouse_details_returns_actual_qty_and_rate(self):
		import json

		from frappe.utils import nowdate, nowtime

		from erpnext.stock.doctype.stock_entry.stock_entry import get_warehouse_details

		make_stock_entry(
			item_code="_Test Item",
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
		)

		args = {
			"item_code": "_Test Item",
			"warehouse": "_Test Warehouse - _TC",
			"posting_date": nowdate(),
			"posting_time": nowtime(),
		}
		result = get_warehouse_details(json.dumps(args))
		self.assertGreater(result.get("actual_qty", 0), 0)
		self.assertGreater(result.get("basic_rate", 0), 0)

	def test_get_warehouse_details_empty_args_returns_empty_dict(self):
		from erpnext.stock.doctype.stock_entry.stock_entry import get_warehouse_details

		self.assertEqual(get_warehouse_details({}), {})

	def test_get_warehouse_details_needs_stock_entry_read(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.stock.doctype.stock_entry.stock_entry import get_warehouse_details

		user = create_user("test_warehouse_details_delivery@example.com", "Delivery User")
		args = {"item_code": "_Test Item", "warehouse": "_Test Warehouse - _TC"}

		with self.set_user(user.name):
			self.assertRaises(frappe.PermissionError, get_warehouse_details, args)

	def test_get_warehouse_details_applies_warehouse_user_permission(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.stock.doctype.stock_entry.stock_entry import get_warehouse_details

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		user = create_user("test_warehouse_details_stock@example.com", "Stock User")
		add_user_permission("Warehouse", "_Test Warehouse - _TC", user.name)
		self.addCleanup(remove_user_permission, "Warehouse", "_Test Warehouse - _TC", user.name)

		args = {"item_code": "_Test Item", "posting_date": today(), "posting_time": nowtime()}
		own_warehouse_args = {**args, "warehouse": "_Test Warehouse - _TC"}
		expected = get_warehouse_details(own_warehouse_args)

		with self.set_user(user.name):
			self.assertEqual(get_warehouse_details(own_warehouse_args), expected)
			self.assertRaises(
				frappe.PermissionError,
				get_warehouse_details,
				{**args, "warehouse": "_Test Warehouse 1 - _TC"},
			)

	def test_get_warehouse_details_applies_warehouse_user_permission_for_stock_entry(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.stock.doctype.stock_entry.stock_entry import get_warehouse_details

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse 1 - _TC", qty=10, basic_rate=100)
		stock_entry_user = create_user("test_warehouse_details_scoped@example.com", "Stock User")
		material_request_user = create_user("test_warehouse_details_other@example.com", "Stock User")
		for user, applicable_for in (
			(stock_entry_user.name, "Stock Entry"),
			(material_request_user.name, "Material Request"),
		):
			add_user_permission("Warehouse", "_Test Warehouse - _TC", user, applicable_for=applicable_for)
			self.addCleanup(remove_user_permission, "Warehouse", "_Test Warehouse - _TC", user)

		args = {"item_code": "_Test Item", "posting_date": today(), "posting_time": nowtime()}
		other_warehouse_args = {**args, "warehouse": "_Test Warehouse 1 - _TC"}
		expected = get_warehouse_details(other_warehouse_args)

		with self.set_user(stock_entry_user.name):
			self.assertRaises(frappe.PermissionError, get_warehouse_details, other_warehouse_args)

		with self.set_user(material_request_user.name):
			self.assertEqual(get_warehouse_details(other_warehouse_args), expected)

	def test_get_warehouse_details_needs_item_select(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_permission

		from erpnext.stock.doctype.stock_entry.stock_entry import get_warehouse_details

		role = "_Test Stock Entry Reader"
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 0}).insert()
		add_permission("Stock Entry", role)
		self.addCleanup(frappe.clear_cache, doctype="Stock Entry")
		user = create_user("test_warehouse_details_reader@example.com", role).name
		args = {"item_code": "_Test Item", "warehouse": "_Test Warehouse - _TC"}

		with self.set_user(user):
			self.assertTrue(frappe.has_permission("Stock Entry", "read"))
			self.assertFalse(frappe.has_permission("Item", "select"))
			self.assertRaises(frappe.PermissionError, get_warehouse_details, args)

	def test_get_warehouse_details_combines_warehouse_user_permissions_for_stock_entry(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.stock.doctype.stock_entry.stock_entry import get_warehouse_details

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse 1 - _TC", qty=10, basic_rate=100)
		user = create_user("test_warehouse_details_combined@example.com", "Stock User").name
		add_user_permission("Warehouse", "_Test Warehouse - _TC", user)
		add_user_permission("Warehouse", "_Test Warehouse 1 - _TC", user, applicable_for="Stock Entry")
		self.addCleanup(remove_user_permission, "Warehouse", "_Test Warehouse - _TC", user)
		self.addCleanup(remove_user_permission, "Warehouse", "_Test Warehouse 1 - _TC", user)

		args = {"item_code": "_Test Item", "posting_date": today(), "posting_time": nowtime()}
		stock_entry_warehouse_args = {**args, "warehouse": "_Test Warehouse 1 - _TC"}
		expected = get_warehouse_details(stock_entry_warehouse_args)

		with self.set_user(user):
			self.assertEqual(get_warehouse_details(stock_entry_warehouse_args), expected)
			self.assertRaises(
				frappe.PermissionError, get_warehouse_details, {**args, "warehouse": "Stores - _TC"}
			)

	def test_get_warehouse_details_applies_company_user_permission(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.stock.doctype.stock_entry.stock_entry import get_warehouse_details

		user = create_user("test_warehouse_details_company@example.com", "Stock User").name
		add_user_permission("Company", "_Test Company", user)
		self.addCleanup(remove_user_permission, "Company", "_Test Company", user)
		args = {"item_code": "_Test Item", "posting_date": today(), "posting_time": nowtime()}

		with self.set_user(user):
			self.assertEqual(
				set(get_warehouse_details({**args, "warehouse": "_Test Warehouse - _TC"})),
				{"actual_qty", "basic_rate"},
			)
			self.assertRaises(
				frappe.PermissionError,
				get_warehouse_details,
				{**args, "warehouse": "_Test Warehouse 2 - _TC1"},
			)

	# ── get_work_order_details ─────────────────────────────────────────────────

	def test_get_work_order_details_returns_correct_fields(self):
		from erpnext.stock.doctype.stock_entry.stock_entry import get_work_order_details

		bom_no = frappe.db.get_value("BOM", {"item": "_Test FG Item 2", "is_default": 1, "docstatus": 1})
		wo = frappe.new_doc("Work Order")
		wo.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": "_Test FG Item 2",
				"bom_no": bom_no,
				"qty": 3.0,
				"stock_uom": "_Test UOM",
				"wip_warehouse": "_Test Warehouse - _TC",
			}
		)
		wo.insert()
		wo.submit()

		result = get_work_order_details(wo.name, "_Test Company")
		self.assertEqual(result["bom_no"], bom_no)
		self.assertEqual(result["fg_completed_qty"], 3.0)
		self.assertEqual(result["from_bom"], 1)
		self.assertEqual(result["wip_warehouse"], wo.wip_warehouse)

	# ── get_production_item_details ────────────────────────────────────────────

	def test_get_production_item_details_from_bom(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			get_production_item_details,
		)

		bom_no = frappe.db.get_value("BOM", {"item": "_Test FG Item 2", "is_default": 1, "docstatus": 1})
		result = get_production_item_details(bom_no=bom_no)
		self.assertEqual(result.name, "_Test FG Item 2")
		self.assertIsNotNone(result.stock_uom)

	def test_get_production_item_details_from_work_order(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			get_production_item_details,
		)

		bom_no = frappe.db.get_value("BOM", {"item": "_Test FG Item 2", "is_default": 1, "docstatus": 1})
		wo = frappe.new_doc("Work Order")
		wo.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": "_Test FG Item 2",
				"bom_no": bom_no,
				"qty": 1.0,
				"stock_uom": "_Test UOM",
				"wip_warehouse": "_Test Warehouse - _TC",
			}
		)
		wo.insert()
		wo.submit()

		result = get_production_item_details(work_order=wo.name)
		self.assertEqual(result.name, "_Test FG Item 2")

	# ── get_bom_items ──────────────────────────────────────────────────────────

	def test_get_bom_items_returns_raw_materials_with_structure(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import get_bom_items

		bom_no = frappe.db.get_value("BOM", {"item": "_Test FG Item 2", "is_default": 1, "docstatus": 1})
		items = get_bom_items(bom_no)
		self.assertGreater(len(items), 0)
		for item in items:
			self.assertIn("item_code", item)
			self.assertIn("qty", item)

	def test_get_bom_items_scales_qty_proportionally(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import get_bom_items

		bom_no = frappe.db.get_value("BOM", {"item": "_Test FG Item 2", "is_default": 1, "docstatus": 1})
		items_1 = {i["item_code"]: i["qty"] for i in get_bom_items(bom_no, qty=1)}
		items_2 = {i["item_code"]: i["qty"] for i in get_bom_items(bom_no, qty=2)}
		for item_code, qty_at_1 in items_1.items():
			self.assertAlmostEqual(items_2[item_code], qty_at_1 * 2, places=4)

	# ── validate_sample_quantity ───────────────────────────────────────────────

	def test_validate_sample_quantity_raises_when_sample_exceeds_received_qty(self):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			validate_sample_quantity,
		)

		frappe.db.set_value(
			"Company", "_Test Company", "sample_retention_warehouse", "_Test Warehouse 1 - _TC"
		)
		item = make_item(
			"_Sample Qty Excess Item",
			{"is_stock_item": 1, "retain_sample": 1, "sample_quantity": 2},
		)
		self.assertRaises(frappe.ValidationError, validate_sample_quantity, item.name, 10, 5, "_Test Company")

	def test_validate_sample_quantity_raises_when_company_has_no_retention_warehouse(self):
		"""Item.retain_sample only needs *some* company configured, so the transaction company may not be."""
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			validate_sample_quantity,
		)

		frappe.db.set_value(
			"Company", "_Test Company", "sample_retention_warehouse", "_Test Warehouse 1 - _TC"
		)
		frappe.db.set_value("Company", "_Test Company 1", "sample_retention_warehouse", None)
		item = make_item(
			"_Sample Qty No Retention Item",
			{"is_stock_item": 1, "retain_sample": 1, "sample_quantity": 2, "has_batch_no": 1},
		)
		self.assertRaises(
			frappe.ValidationError,
			validate_sample_quantity,
			item.name,
			1,
			5,
			"_Test Company 1",
			"_Sample Batch",
		)

	def test_sample_retention_warehouse_denied_for_other_company(self):
		"""`company` comes from whitelisted callers, so it must not read another company's stock."""
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			get_sample_retention_warehouse,
		)

		frappe.db.set_value(
			"Company", "_Test Company", "sample_retention_warehouse", "_Test Warehouse 1 - _TC"
		)

		user = "test_sample_retention_perm@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": user,
					"first_name": "Sample Retention",
					"send_welcome_email": 0,
					"roles": [{"role": "Stock User"}],
				}
			).insert(ignore_permissions=True)

		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user,
				"allow": "Company",
				"for_value": "_Test Company 1",
			}
		).insert(ignore_permissions=True)

		with self.set_user(user):
			self.assertRaises(frappe.PermissionError, get_sample_retention_warehouse, "_Test Company")

	def test_stock_entry_refuses_work_order_of_other_company(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_transfer_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		fg_item = make_item("_Test Gear Box", {"is_stock_item": 1}).name
		rm_item = make_item("_Test Gear Wheel", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item])
		other_bom = make_bom(item=fg_item, raw_materials=[rm_item], company="_Test Company 1")

		def new_transfer_entry(work_order):
			entry = frappe.get_doc(
				make_transfer_entry(work_order.name, "Material Transfer for Manufacture", 1)
			)
			entry.company = "_Test Company"
			for row in entry.items:
				row.update(
					{
						"s_warehouse": "_Test Warehouse - _TC",
						"t_warehouse": "_Test Warehouse 1 - _TC",
						"expense_account": None,
						"cost_center": None,
					}
				)
			return entry

		own_work_order = make_wo_order_test_record(
			production_item=fg_item, qty=1, source_warehouse="_Test Warehouse - _TC"
		)
		new_transfer_entry(own_work_order).insert()

		other_work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=other_bom.name,
			company="_Test Company 1",
			qty=1,
			source_warehouse="Stores - _TC1",
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			f"Work Order {other_work_order.name} does not belong to Company _Test Company",
			new_transfer_entry(other_work_order).insert,
		)

	def test_stock_entry_refuses_pick_list_row_of_other_pick_list(self):
		from erpnext.stock.doctype.pick_list.mapper import create_stock_entry as make_entry_from_pick_list

		item = make_item(properties={"is_stock_item": 1}).name

		def new_pick_list(company, warehouse):
			make_stock_entry(item=item, to_warehouse=warehouse, qty=5, basic_rate=100)
			pick_list = frappe.get_doc(
				{
					"doctype": "Pick List",
					"company": company,
					"purpose": "Material Transfer",
					"pick_manually": 1,
					"locations": [{"item_code": item, "warehouse": warehouse, "qty": 5, "picked_qty": 5}],
				}
			).insert()
			pick_list.submit()
			return pick_list

		own_pick_list = new_pick_list("_Test Company", "_Test Warehouse - _TC")
		other_pick_list = new_pick_list("_Test Company 1", "_Test Warehouse 2 - _TC1")

		receipt = frappe.get_doc(make_entry_from_pick_list(own_pick_list.as_dict()))
		receipt.update({"purpose": "Material Receipt", "stock_entry_type": "Material Receipt"})
		receipt.items[0].update(
			{
				"s_warehouse": None,
				"t_warehouse": "_Test Warehouse - _TC",
				"basic_rate": 100,
				"pick_list_item": other_pick_list.locations[0].name,
			}
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			f"Pick List Item {other_pick_list.locations[0].name} does not belong to Pick List {own_pick_list.name}",
			receipt.insert,
		)

		transfer = frappe.get_doc(make_entry_from_pick_list(own_pick_list.as_dict()))
		transfer.items[0].t_warehouse = "_Test Warehouse 1 - _TC"
		transfer.submit()
		self.assertEqual(
			frappe.db.get_value("Pick List Item", own_pick_list.locations[0].name, "transferred_qty"), 5
		)

	def test_make_stock_entry_needs_stock_entry_permission(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		user = create_user("test_make_stock_entry_perm@example.com", "Delivery User")

		with self.set_user(user.name):
			self.assertRaises(
				frappe.PermissionError,
				make_stock_entry,
				item_code="_Test Item",
				target="_Test Warehouse - _TC",
				qty=1,
				do_not_save=1,
			)

	def test_get_items_checks_work_order_and_bom_permission(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		fg_item = make_item("_Test Steel Frame", {"is_stock_item": 1}).name
		rm_item = make_item("_Test Steel Sheet", {"is_stock_item": 1}).name
		own_bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=3)
		other_bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=3, company="_Test Company 1")
		other_work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=other_bom.name,
			company="_Test Company 1",
			qty=7,
			source_warehouse=create_warehouse("_Test Stores", company="_Test Company 1"),
		)

		user = create_user("test_get_items_company_perm@example.com", "Stock User")
		add_user_permission("Company", "_Test Company", user.name)
		self.addCleanup(remove_user_permission, "Company", "_Test Company", user.name)

		def new_stock_entry(**fields):
			return frappe.get_doc(
				{
					"doctype": "Stock Entry",
					"company": "_Test Company",
					"posting_date": today(),
					"posting_time": nowtime(),
					**fields,
				}
			)

		with self.set_user(user.name):
			own_entry = new_stock_entry(
				purpose="Material Issue", from_bom=1, bom_no=own_bom.name, fg_completed_qty=2
			)
			own_entry.get_items()
			self.assertEqual([(d.item_code, d.qty) for d in own_entry.items], [(rm_item, 6)])

			for fields in (
				{"purpose": "Material Issue", "from_bom": 1, "bom_no": other_bom.name, "fg_completed_qty": 1},
				{
					"purpose": "Material Transfer for Manufacture",
					"work_order": other_work_order.name,
					"fg_completed_qty": 7,
				},
			):
				self.assertRaises(frappe.PermissionError, new_stock_entry(**fields).get_items)

			entry = new_stock_entry(purpose="Manufacture", work_order=other_work_order.name)
			self.assertRaises(frappe.PermissionError, entry.get_stock_and_rate)

	def test_disassemble_get_items_checks_manufacture_entry_permission(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		fg_item = make_item("_Test Disassembled Steel Frame", {"is_stock_item": 1}).name
		rm_item = make_item("_Test Disassembled Steel Sheet", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=3, source_warehouse=warehouse)
		receipt = make_stock_entry(item_code=rm_item, target=warehouse, qty=9, basic_rate=7.33)
		work_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=2, skip_transfer=1, source_warehouse=warehouse
		)

		def manufacture():
			entry = frappe.get_doc(make_wo_stock_entry(work_order.name, "Manufacture", 1)).insert()
			entry.submit()
			return entry

		def disassembly_items():
			entry = frappe.get_doc(
				{
					"doctype": "Stock Entry",
					"purpose": "Disassemble",
					"company": "_Test Company",
					"work_order": work_order.name,
					"fg_completed_qty": 1,
				}
			)
			entry.get_items()
			return entry

		def allow_stock_entry(name):
			add_user_permission("Stock Entry", name, user.name)
			self.addCleanup(remove_user_permission, "Stock Entry", name, user.name)

		user = create_user("test_disassemble_source_perm@example.com", "Manufacturing User")
		allow_stock_entry(receipt.name)
		first = manufacture()

		with self.set_user(user.name):
			self.assertRaises(frappe.PermissionError, disassembly_items)

		allow_stock_entry(first.name)
		with self.set_user(user.name):
			self.assertEqual(disassembly_items().source_stock_entry, first.name)

		second = manufacture()
		with self.set_user(user.name):
			self.assertRaises(frappe.PermissionError, disassembly_items)

		allow_stock_entry(second.name)
		with self.set_user(user.name):
			entry = disassembly_items()
		self.assertFalse(entry.source_stock_entry)
		self.assertEqual(sorted(d.item_code for d in entry.items), sorted([fg_item, rm_item]))

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_get_stock_and_rate_checks_bom_of_work_order(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		fg_item = make_item("_Test Costed Steel Frame", {"is_stock_item": 1}).name
		rm_item = make_item("_Test Costed Steel Sheet", {"is_stock_item": 1}).name
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=5, basic_rate=7.33)
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=3, rate=7.33)
		other_bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1, rate=7.33)
		work_order = make_wo_order_test_record(production_item=fg_item, bom_no=bom.name, qty=7)

		def finished_good_rate():
			entry = frappe.get_doc(
				{
					"doctype": "Stock Entry",
					"purpose": "Manufacture",
					"company": "_Test Company",
					"work_order": work_order.name,
					"fg_completed_qty": 1,
					"posting_date": today(),
					"posting_time": nowtime(),
					"items": [
						{
							"item_code": fg_item,
							"t_warehouse": "_Test Warehouse 1 - _TC",
							"qty": 1,
							"uom": "_Test UOM",
							"conversion_factor": 1,
							"is_finished_item": 1,
						}
					],
				}
			)
			entry.get_stock_and_rate()
			return entry.items[0].basic_rate

		allowed_user = create_user("test_stock_and_rate_bom_allowed@example.com", "Manufacturing User")
		restricted_user = create_user("test_stock_and_rate_bom_restricted@example.com", "Manufacturing User")
		for user, bom_name in ((allowed_user.name, bom.name), (restricted_user.name, other_bom.name)):
			add_user_permission("BOM", bom_name, user, applicable_for="BOM")
			self.addCleanup(remove_user_permission, "BOM", bom_name, user)

		expected = finished_good_rate()
		self.assertGreater(expected, 0)
		with self.set_user(allowed_user.name):
			self.assertEqual(finished_good_rate(), expected)

		with self.set_user(restricted_user.name):
			self.assertRaises(frappe.PermissionError, finished_good_rate)

	# ── get_expired_batches ────────────────────────────────────────────────────

	def test_get_expired_batches_includes_expired_batch(self):
		from erpnext.stock.doctype.batch.test_batch import make_new_batch
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_expired_batches,
		)

		item = make_item("_Test Expired Batch Item", {"is_stock_item": 1, "has_batch_no": 1})
		batch = make_new_batch(
			batch_id=frappe.generate_hash("", 5),
			item_code=item.name,
			manufacturing_date=add_days(today(), -2),
			expiry_date=add_days(today(), -1),
		)

		expired = get_expired_batches()
		self.assertIn(batch.name, expired)
		self.assertEqual(expired[batch.name].item, item.name)

	def test_get_expired_batches_excludes_future_batch(self):
		from erpnext.stock.doctype.batch.test_batch import make_new_batch
		from erpnext.stock.doctype.stock_entry.services.serial_batch import (
			get_expired_batches,
		)

		item = make_item("_Test Future Batch Item", {"is_stock_item": 1, "has_batch_no": 1})
		future_batch = make_new_batch(
			batch_id=frappe.generate_hash("", 5),
			item_code=item.name,
			expiry_date=add_days(today(), 10),
		)

		expired = get_expired_batches()
		self.assertNotIn(future_batch.name, expired)

	# ── validate_source_stock_entry ────────────────────────────────────────────

	def test_validate_source_stock_entry_throws_on_work_order_mismatch(self):
		source_se = make_stock_entry(
			item_code="_Test Item",
			target="_Test Warehouse - _TC",
			qty=1,
			basic_rate=100,
		)
		frappe.db.set_value("Stock Entry", source_se.name, "work_order", "WO-FAKE-SOURCE-001")

		se = frappe.new_doc("Stock Entry")
		se.source_stock_entry = source_se.name
		se.work_order = "WO-FAKE-TARGET-999"

		self.assertRaises(frappe.ValidationError, se.validate_source_stock_entry)

	def test_validate_source_stock_entry_passes_with_matching_work_order(self):
		source_se = make_stock_entry(
			item_code="_Test Item",
			target="_Test Warehouse - _TC",
			qty=1,
			basic_rate=100,
		)
		frappe.db.set_value("Stock Entry", source_se.name, "work_order", "WO-SAME-001")

		se = frappe.new_doc("Stock Entry")
		se.source_stock_entry = source_se.name
		se.work_order = "WO-SAME-001"
		se.validate_source_stock_entry()  # must not raise

	# ── get_available_materials ────────────────────────────────────────────────

	def test_get_available_materials_tracks_transferred_qty(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as _make_stock_entry,
		)
		from erpnext.stock.doctype.stock_entry.services.disassemble import (
			get_available_materials,
		)

		fg = make_item("_AM FG Item", {"is_stock_item": 1}).name
		rm = make_item("_AM RM Item", {"is_stock_item": 1}).name
		source_wh = "_Test Warehouse - _TC"
		wip_wh = "_Test Warehouse 1 - _TC"

		make_stock_entry(item_code=rm, target=source_wh, qty=20, purpose="Material Receipt")

		bom_no = make_bom(item=fg, raw_materials=[rm]).name
		wo = frappe.new_doc("Work Order")
		wo.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": fg,
				"bom_no": bom_no,
				"qty": 2.0,
				"stock_uom": "Nos",
				"wip_warehouse": wip_wh,
				"source_warehouse": source_wh,
			}
		)
		wo.insert()
		wo.submit()

		transfer_se = frappe.get_doc(_make_stock_entry(wo.name, "Material Transfer for Manufacture", 2))
		for d in transfer_se.items:
			d.s_warehouse = source_wh
		transfer_se.insert()
		transfer_se.submit()

		materials = get_available_materials(wo.name)
		self.assertGreater(len(materials), 0)

		key = (rm, wip_wh)
		self.assertIn(key, materials)
		self.assertGreater(materials[key].qty, 0)

	def test_get_available_materials_reduces_qty_after_consumption(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as _make_stock_entry,
		)
		from erpnext.stock.doctype.stock_entry.services.disassemble import (
			get_available_materials,
		)

		fg = make_item("_AM2 FG Item", {"is_stock_item": 1}).name
		rm = make_item("_AM2 RM Item", {"is_stock_item": 1}).name
		source_wh = "_Test Warehouse - _TC"
		wip_wh = "_Test Warehouse 1 - _TC"

		make_stock_entry(item_code=rm, target=source_wh, qty=20, purpose="Material Receipt")

		bom_no = make_bom(item=fg, raw_materials=[rm]).name
		wo = frappe.new_doc("Work Order")
		wo.update(
			{
				"company": "_Test Company",
				"fg_warehouse": "_Test Warehouse 1 - _TC",
				"production_item": fg,
				"bom_no": bom_no,
				"qty": 2.0,
				"stock_uom": "Nos",
				"wip_warehouse": wip_wh,
				"source_warehouse": source_wh,
			}
		)
		wo.insert()
		wo.submit()

		transfer_se = frappe.get_doc(_make_stock_entry(wo.name, "Material Transfer for Manufacture", 2))
		for d in transfer_se.items:
			d.s_warehouse = source_wh
		transfer_se.insert()
		transfer_se.submit()

		manufacture_se = frappe.get_doc(_make_stock_entry(wo.name, "Manufacture", 2))
		manufacture_se.insert()
		manufacture_se.submit()

		materials = get_available_materials(wo.name)
		key = (rm, wip_wh)
		if key in materials:
			self.assertEqual(materials[key].qty, 0)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_validate_fg_resets_invalid_serial_no_on_manufacture(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as _make_stock_entry,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		fg_item = "_FG Serial No Item"
		rm_item = "RM for serial item"
		create_nested_bom({fg_item: {rm_item: {}}}, prefix="")

		item = frappe.get_doc("Item", fg_item)
		item.has_serial_no = 1
		item.serial_no_series = "FSNI-.####"
		item.save()

		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=20, basic_rate=100)

		wo1 = make_wo_order_test_record(item=fg_item, qty=2, skip_transfer=True)
		wo2 = make_wo_order_test_record(item=fg_item, qty=2, skip_transfer=True)
		wo1_serial_nos = frappe.get_all("Serial No", filters={"work_order": wo1.name}, pluck="name")
		wo2_serial_nos = frappe.get_all("Serial No", filters={"work_order": wo2.name}, pluck="name")

		se = frappe.get_doc(_make_stock_entry(wo1.name, "Manufacture", 2))
		for row in se.items:
			if row.is_finished_item:
				row.serial_no = wo2_serial_nos[0]
				row.serial_and_batch_bundle = None

		se.save()

		for row in se.items:
			if row.is_finished_item:
				self.assertIsNone(row.serial_no)
				self.assertTrue(row.serial_and_batch_bundle)
				for sn in get_serial_nos_from_bundle(row.serial_and_batch_bundle):
					self.assertIn(sn, wo1_serial_nos)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_validate_fg_resets_invalid_batch_no_on_manufacture(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as _make_stock_entry,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		fg_item = "_FG Batch No Item"
		rm_item = "RM for Batch Item"
		create_nested_bom({fg_item: {rm_item: {}}}, prefix="")

		item = frappe.get_doc("Item", fg_item)
		item.has_batch_no = 1
		item.create_new_batch = 1
		item.batch_number_series = "FBNI-.####"
		item.save()

		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=20, basic_rate=100)

		wo1 = make_wo_order_test_record(item=fg_item, qty=2, skip_transfer=True)
		wo2 = make_wo_order_test_record(item=fg_item, qty=2, skip_transfer=True)
		wo1_batches = frappe.get_all("Batch", filters={"reference_name": wo1.name}, pluck="name")
		wo2_batches = frappe.get_all("Batch", filters={"reference_name": wo2.name}, pluck="name")

		se = frappe.get_doc(_make_stock_entry(wo1.name, "Manufacture", 2))
		for row in se.items:
			if row.is_finished_item:
				row.batch_no = wo2_batches[0]
				row.serial_and_batch_bundle = None

		se.save()

		for row in se.items:
			if row.is_finished_item:
				self.assertIsNone(row.batch_no)
				self.assertTrue(row.serial_and_batch_bundle)
				for bn in list(get_batches_from_bundle(row.serial_and_batch_bundle).keys()):
					self.assertIn(bn, wo1_batches)

	def test_get_pending_work_orders(self):
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		wo = make_wo_order_test_record(qty=2, skip_transfer=True)

		def pending_work_orders(txt=""):
			return [
				row[0]
				for row in get_pending_work_orders("Work Order", txt, "name", 0, 0, {"company": wo.company})
			]

		self.assertIn(wo.name, pending_work_orders())
		self.assertIn(wo.name, pending_work_orders(wo.name.lower()))
		self.assertNotIn(wo.name, pending_work_orders("no-such-work-order"))

		frappe.db.set_value("Work Order", wo.name, "produced_qty", wo.qty)
		self.assertNotIn(wo.name, pending_work_orders())

	def make_process_loss_entry(self, purpose="Manufacture", fg_item=None):
		"""Entry for 100 units from a BOM with 5% process loss, items fetched but not saved."""
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		fg_item = fg_item or make_item("Process Loss FG", properties={"is_stock_item": 1}).name
		rm_item = make_item("Process Loss RM", properties={"is_stock_item": 1}).name

		se = make_stock_entry(
			item_code=fg_item, qty=100, purpose=purpose, company="_Test Company", do_not_save=True
		)
		se.items = []
		se.from_bom = 1
		se.bom_no = make_bom(
			item=fg_item, quantity=100, raw_materials=[rm_item], process_loss_percentage=5
		).name
		se.fg_completed_qty = 100
		se.from_warehouse = "_Test Warehouse - _TC"
		se.to_warehouse = "_Test Warehouse 1 - _TC"
		se.get_items()
		return se

	def get_finished_good_row(self, se):
		return next(row for row in se.items if row.is_finished_item)

	def test_process_loss_follows_finished_good_qty(self):
		for purpose in ("Manufacture", "Repack"):
			se = self.make_process_loss_entry(purpose)
			self.assertEqual(self.get_finished_good_row(se).qty, 95)

			self.get_finished_good_row(se).qty = 90
			se.save()

			self.assertEqual(se.process_loss_qty, 10)
			self.assertEqual(se.process_loss_percentage, 10)

	def test_from_bom_entry_rejects_finished_good_qty_above_fg_completed_qty(self):
		for purpose in ("Manufacture", "Repack"):
			se = self.make_process_loss_entry(purpose)
			self.get_finished_good_row(se).qty = 101

			self.assertRaisesRegex(FinishedGoodError, "more than the Finished Good Quantity", se.save)

	def test_process_loss_counts_variant_of_bom_item(self):
		make_item_variant()
		se = self.make_process_loss_entry(fg_item="_Test Variant Item")
		self.get_finished_good_row(se).item_code = "_Test Variant Item-S"
		self.get_finished_good_row(se).qty = 90
		se.save()

		self.assertEqual(se.process_loss_qty, 10)

	def test_from_bom_entry_rejects_variant_in_another_stock_uom(self):
		from erpnext.controllers.item_variant import create_variant

		frappe.delete_doc_if_exists("Item", "_Test Variant Item-L", force=1)
		with self.change_settings("Item Variant Settings", {"allow_different_uom": 1}):
			variant = create_variant("_Test Variant Item", {"Test Size": "Large"})
			variant.stock_uom = "_Test UOM 1"
			variant.insert()

		se = self.make_process_loss_entry(fg_item="_Test Variant Item")
		fg_row = self.get_finished_good_row(se)
		fg_row.item_code = variant.name
		fg_row.uom = "_Test UOM 1"
		fg_row.conversion_factor = 1

		self.assertRaisesRegex(FinishedGoodError, "has stock UOM", se.save)

	def test_process_loss_ignores_finished_flag_on_source_row(self):
		se = self.make_process_loss_entry()
		se.append(
			"items",
			{
				"item_code": self.get_finished_good_row(se).item_code,
				"qty": 5,
				"uom": "Nos",
				"conversion_factor": 1,
				"s_warehouse": "_Test Warehouse - _TC",
				"is_finished_item": 1,
			},
		)
		se.to_warehouse = None
		se.save()

		self.assertEqual(se.process_loss_qty, 5)

	def test_from_bom_entry_rejects_finished_item_other_than_bom_item(self):
		other_item = make_item("Process Loss Unrelated FG", properties={"is_stock_item": 1}).name
		for purpose in ("Manufacture", "Repack"):
			se = self.make_process_loss_entry(purpose)
			self.get_finished_good_row(se).item_code = other_item

			self.assertRaises(FinishedGoodError, se.save)

	def test_process_loss_ignores_other_repack_outputs(self):
		other_item = make_item("Process Loss Other Output", properties={"is_stock_item": 1}).name
		se = self.make_process_loss_entry("Repack")
		fg_row = self.get_finished_good_row(se)
		fg_row.set_basic_rate_manually = 1
		fg_row.basic_rate = 10
		other_output = se.append(
			"items",
			{
				"item_code": other_item,
				"qty": 10,
				"uom": "Nos",
				"conversion_factor": 1,
				"t_warehouse": "_Test Warehouse 1 - _TC",
				"is_finished_item": 1,
				"set_basic_rate_manually": 1,
				"basic_rate": 10,
			},
		)
		se.items.remove(other_output)
		se.items.insert(0, other_output)
		se.save()

		self.assertEqual(se.process_loss_qty, 5)

	def test_zero_process_loss_saves_despite_bom_percentage(self):
		se = self.make_process_loss_entry()
		self.get_finished_good_row(se).qty = 100
		se.save()

		self.assertEqual(se.process_loss_qty, 0)
		self.assertEqual(se.process_loss_percentage, 0)

	def test_get_items_recomputes_process_loss_from_bom(self):
		se = self.make_process_loss_entry()
		se.save()

		se.fg_completed_qty = 200
		se.get_items()

		self.assertEqual(se.process_loss_qty, 10)
		self.assertEqual(se.process_loss_percentage, 5)
		self.assertEqual(self.get_finished_good_row(se).qty, 190)

	def test_get_items_sets_default_warehouse_on_finished_good(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		company = "_Test Company"
		group_warehouse, item_warehouse = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"
		item_group = frappe.get_doc(
			{
				"doctype": "Item Group",
				"item_group_name": "Default Warehouse FG Group",
				"parent_item_group": "All Item Groups",
				"item_group_defaults": [{"company": company, "default_warehouse": group_warehouse}],
			}
		).insert()
		fg_item = make_item(
			"Default Warehouse FG",
			properties={"is_stock_item": 1, "item_group": item_group.name},
		)
		rm_item = make_item("Default Warehouse RM", properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item.name, quantity=1, raw_materials=[rm_item])
		fg_item.reload()  # the BOM sets itself as the item's default

		for item_default, expected_warehouse in (
			(None, group_warehouse),
			(item_warehouse, item_warehouse),
		):
			fg_item.set("item_defaults", [{"company": company, "default_warehouse": item_default}])
			fg_item.save()
			for purpose in ("Manufacture", "Repack"):
				se = make_stock_entry(
					item_code=fg_item.name, qty=1, purpose=purpose, company=company, do_not_save=True
				)
				se.update({"from_bom": 1, "bom_no": bom.name, "fg_completed_qty": 1})
				se.get_items()
				self.assertEqual(self.get_finished_good_row(se).t_warehouse, expected_warehouse, purpose)

	def test_get_items_receives_finished_good_in_work_order_warehouse(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_wo_stock_entry
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		work_order = make_wo_order_test_record(qty=1, skip_transfer=1)
		se = frappe.get_doc(make_wo_stock_entry(work_order.name, "Manufacture", 1))
		se.to_warehouse = None
		se.get_items()

		self.assertEqual(self.get_finished_good_row(se).t_warehouse, work_order.fg_warehouse)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "Material Transferred for Manufacture"},
	)
	def test_get_items_without_work_order_follows_bom(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		fg_item = make_item("Standalone Manufacture FG", properties={"is_stock_item": 1}).name
		rm_item = make_item("Standalone Manufacture RM", properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, quantity=1, raw_materials=[rm_item], rm_qty=2)

		for material_consumption in (0, 1):
			with self.change_settings(
				"Manufacturing Settings", {"material_consumption": material_consumption}
			):
				for purpose in ("Manufacture", "Material Consumption for Manufacture"):
					se = make_stock_entry(
						item_code=fg_item, qty=5, purpose=purpose, company="_Test Company", do_not_save=True
					)
					se.items = []
					se.from_bom = 1
					se.bom_no = bom.name
					se.fg_completed_qty = 5
					se.from_warehouse = "_Test Warehouse - _TC"
					se.to_warehouse = "_Test Warehouse 1 - _TC"
					se.get_items()

					rm_rows = [row for row in se.items if row.item_code == rm_item]
					self.assertEqual(len(rm_rows), 1, purpose)
					self.assertEqual(rm_rows[0].qty, 10)
					self.assertEqual(rm_rows[0].s_warehouse, "_Test Warehouse - _TC")

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_fifo_rate_for_serial_item_without_serial_wise_valuation(self):
		item = make_item(
			properties={
				"valuation_method": "FIFO",
				"has_serial_no": 1,
				"use_serial_no_wise_valuation": 0,
				"serial_no_series": "SNWV-.#####",
			}
		).name
		finished_good = make_item(properties={"valuation_method": "FIFO"}).name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(item_code=item, target=warehouse, qty=2, rate=100)
		receipt = make_stock_entry(item_code=item, target=warehouse, qty=2, rate=200)
		serial_no = frappe.db.get_value(
			"Serial No", get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)[0], "serial_no"
		)

		repack = make_stock_entry(
			item_code=item,
			source=warehouse,
			qty=1,
			purpose="Repack",
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_save=True,
		)
		repack.append(
			"items",
			{
				"item_code": finished_good,
				"t_warehouse": warehouse,
				"qty": 1,
				"transfer_qty": 1,
				"is_finished_item": 1,
			},
		)
		repack.save()
		repack.submit()

		self.assertEqual(repack.items[0].basic_rate, 100)
		self.assertEqual(repack.items[1].amount, 100)

	def test_fifo_batch_rate_when_moving_average_batches_are_pooled(self):
		frappe.db.set_single_value("Stock Settings", "do_not_use_batchwise_valuation", 1)
		item = make_item(properties={"valuation_method": "FIFO", "has_batch_no": 1}).name
		finished_good = make_item(properties={"valuation_method": "FIFO"}).name
		warehouse = "_Test Warehouse - _TC"
		first, second = (
			frappe.get_doc({"doctype": "Batch", "batch_id": frappe.generate_hash(length=10), "item": item})
			.insert()
			.name
			for _ in range(2)
		)

		make_stock_entry(item_code=item, target=warehouse, qty=3, rate=460, batch_no=first)
		make_stock_entry(item_code=item, target=warehouse, qty=10, rate=329, batch_no=second)
		repack = make_stock_entry(
			item_code=item, source=warehouse, qty=3, purpose="Repack", batch_no=second, do_not_save=True
		)
		repack.append(
			"items",
			{
				"item_code": finished_good,
				"t_warehouse": warehouse,
				"qty": 13,
				"transfer_qty": 13,
				"is_finished_item": 1,
			},
		)
		repack.save()
		repack.submit()

		self.assertEqual(repack.items[0].basic_rate, 329)
		self.assertEqual(repack.items[1].amount, 987)


def make_serialized_item(self, **args):
	args = frappe._dict(args)
	se = frappe.copy_doc(self.globalTestRecords["Stock Entry"][0])

	if args.company:
		se.company = args.company

	if args.target_warehouse:
		se.get("items")[0].t_warehouse = args.target_warehouse

	se.get("items")[0].item_code = args.item_code or "_Test Serialized Item With Series"

	if args.serial_no:
		serial_nos = args.serial_no
		if isinstance(serial_nos, str):
			serial_nos = [serial_nos]

		se.get("items")[0].serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": se.get("items")[0].item_code,
					"warehouse": se.get("items")[0].t_warehouse,
					"company": se.company,
					"qty": 2,
					"voucher_type": "Stock Entry",
					"serial_nos": serial_nos,
					"posting_date": today(),
					"posting_time": nowtime(),
					"do_not_submit": True,
				}
			)
		).name

	if args.cost_center:
		se.get("items")[0].cost_center = args.cost_center

	if args.expense_account:
		se.get("items")[0].expense_account = args.expense_account

	se.get("items")[0].qty = 2
	se.get("items")[0].transfer_qty = 2

	se.set_stock_entry_type()
	se.insert()
	se.submit()

	se.load_from_db()
	return se


def get_qty_after_transaction(**args):
	args = frappe._dict(args)
	last_sle = get_previous_sle(
		{
			"item_code": args.item_code or "_Test Item",
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"posting_date": args.posting_date or nowdate(),
			"posting_time": args.posting_time or nowtime(),
		}
	)
	return flt(last_sle.get("qty_after_transaction"))


def get_multiple_items():
	return [
		{
			"conversion_factor": 1.0,
			"cost_center": "Main - TCP1",
			"doctype": "Stock Entry Detail",
			"expense_account": "Stock Adjustment - TCP1",
			"basic_rate": 100,
			"item_code": "_Test Item",
			"qty": 50.0,
			"s_warehouse": "Stores - TCP1",
			"stock_uom": "_Test UOM",
			"transfer_qty": 50.0,
			"uom": "_Test UOM",
		},
		{
			"conversion_factor": 1.0,
			"cost_center": "Main - TCP1",
			"doctype": "Stock Entry Detail",
			"expense_account": "Stock Adjustment - TCP1",
			"basic_rate": 5000,
			"item_code": "_Test Item Home Desktop 100",
			"qty": 1,
			"stock_uom": "_Test UOM",
			"t_warehouse": "Stores - TCP1",
			"transfer_qty": 1,
			"uom": "_Test UOM",
		},
	]


def initialize_records_for_future_negative_sle_test(
	item_code, batch_no, warehouses, opening_qty, posting_date
):
	from erpnext.stock.doctype.batch.test_batch import TestBatch, make_new_batch
	from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
		create_stock_reconciliation,
	)
	from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

	TestBatch.make_batch_item(item_code)
	batch = make_new_batch(item_code=item_code, batch_id=batch_no)
	warehouse_names = [create_warehouse(w) for w in warehouses]
	create_stock_reconciliation(
		purpose="Opening Stock",
		posting_date=posting_date,
		posting_time="20:00:20",
		item_code=item_code,
		warehouse=warehouse_names[0],
		valuation_rate=100,
		qty=opening_qty,
		batch_no=batch.name,
	)
	return warehouse_names


class TestJobCardSecondaryItems(ERPNextTestSuite):
	"""get_secondary_items_from_job_card aggregates a work order's job cards into one row per item."""

	def setUp(self):
		from erpnext.manufacturing.doctype.job_card.test_job_card import (
			create_bom_with_multiple_operations,
		)
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation

		self.load_test_records("BOM")
		make_operation({"operation": "_Test Operation 1", "workstation": "_Test Workstation A"})
		create_bom_with_multiple_operations()

	def make_submitted_job_card(self, job_card_name, item_code, stock_qty, bom_secondary_item):
		job_card = frappe.get_doc("Job Card", job_card_name)
		job_card.append(
			"secondary_items",
			{
				"item_code": item_code,
				"stock_qty": stock_qty,
				"secondary_item_type": "Scrap",
				"bom_secondary_item": bom_secondary_item,
			},
		)
		job_card.append(
			"time_logs",
			{
				"from_time": "2009-01-01 12:06:25",
				"to_time": "2009-01-01 12:37:25",
				"time_in_mins": "31.00002",
				"completed_qty": job_card.for_quantity,
			},
		)
		job_card.submit()

	def make_work_order_with_two_job_cards(self):
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		work_order = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=2,
			transfer_material_against="Work Order",
			source_warehouse="Stores - _TC",
		)
		job_cards = frappe.get_all(
			"Job Card", filters={"work_order": work_order.name}, order_by="creation", pluck="name"
		)
		self.assertGreaterEqual(len(job_cards), 2, "fixture must produce at least two job cards")
		return work_order, job_cards

	def add_bom_scrap_row(self, bom_no, item_code):
		"""Add a Scrap row to a submitted BOM, so Job Card rows can link to it."""
		row = frappe.get_doc(
			{
				"doctype": "BOM Secondary Item",
				"parent": bom_no,
				"parenttype": "BOM",
				"parentfield": "secondary_items",
				"item_code": item_code,
				"secondary_item_type": "Scrap",
			}
		)
		row.db_insert()
		return row.name

	def test_secondary_item_columns_come_from_one_line(self):
		"""stock_uom is a stored snapshot, so it can differ between a work order's job cards.

		It was aggregated with Max(), a sort over text that MariaDB and PostgreSQL resolve
		differently, and one that can also report a unit belonging to neither the name nor the
		description beside it. Take it off the same representative line as those.
		"""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			get_secondary_items_from_job_card,
		)

		# the first card snapshots "Box"; Max() over the pair returns "Nos", so the two disagree
		scrap_item = make_item("_Test JC Secondary Snapshot", {"is_stock_item": 1, "stock_uom": "Box"})
		work_order, job_cards = self.make_work_order_with_two_job_cards()

		self.make_submitted_job_card(job_cards[0], scrap_item.name, 5, "BOM-ROW-A")

		scrap_item.reload()
		scrap_item.stock_uom = "Nos"
		scrap_item.item_name = "_Test JC Secondary Snapshot Renamed"
		scrap_item.save()

		self.make_submitted_job_card(job_cards[1], scrap_item.name, 3, "BOM-ROW-A")

		rows = [
			row
			for row in get_secondary_items_from_job_card(work_order.name)
			if row.item_code == scrap_item.name
		]

		self.assertEqual(len(rows), 1, "the reported row count must not change")
		self.assertEqual(rows[0].stock_uom, "Box")
		self.assertEqual(rows[0].item_name, "_Test JC Secondary Snapshot")
		self.assertEqual(flt(rows[0].stock_qty), 8)

	def test_secondary_item_metadata_is_scoped_to_its_bom_row(self):
		"""Two BOM rows for the same item and type are separate groups, each with its own line."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			get_secondary_items_from_job_card,
		)

		scrap_item = make_item("_Test JC Secondary Bom Row", {"is_stock_item": 1, "stock_uom": "Nos"})
		work_order, job_cards = self.make_work_order_with_two_job_cards()
		row_a, row_b = (self.add_bom_scrap_row(work_order.bom_no, scrap_item.name) for _ in range(2))

		self.make_submitted_job_card(job_cards[0], scrap_item.name, 5, row_a)

		scrap_item.reload()
		scrap_item.item_name = "_Test JC Secondary Bom Row Renamed"
		scrap_item.save()

		self.make_submitted_job_card(job_cards[1], scrap_item.name, 3, row_b)

		by_bom_row = {
			row.bom_secondary_item: row
			for row in get_secondary_items_from_job_card(work_order.name)
			if row.item_code == scrap_item.name
		}

		self.assertEqual(set(by_bom_row), {row_a, row_b})
		self.assertEqual(by_bom_row[row_a].item_name, "_Test JC Secondary Bom Row")
		self.assertEqual(by_bom_row[row_b].item_name, "_Test JC Secondary Bom Row Renamed")


def create_stock_entries(sequence_of_entries):
	for entry_detail in sequence_of_entries:
		make_stock_entry(**entry_detail)
