# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt


import copy
from collections import defaultdict
from unittest.mock import patch

import frappe
from frappe.utils import add_days, cint, flt, nowtime, today

import erpnext
from erpnext.accounts.default_accounts import STOCK_ADJUSTMENT, get_default_account
from erpnext.accounts.doctype.account.test_account import get_inventory_account
from erpnext.controllers.ledger_preview import (
	get_accounting_ledger_preview,
	get_stock_ledger_preview,
)
from erpnext.controllers.sales_and_purchase_return import StockOverReturnError, make_return_doc
from erpnext.controllers.tests.test_subcontracting_controller import (
	get_rm_items,
	get_subcontracting_order,
	make_stock_in_entry,
	make_stock_transfer_entry,
	make_subcontracted_item,
	set_backflush_based_on,
)
from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
from erpnext.projects.doctype.project.test_project import make_project
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import get_gl_entries
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
	get_serial_numbers_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
	get_mapped_subcontracting_receipt,
	make_subcontracting_receipt,
)
from erpnext.subcontracting.doctype.subcontracting_order.test_subcontracting_order import (
	make_subcontracted_purchase_order,
)
from erpnext.subcontracting.doctype.subcontracting_receipt.subcontracting_receipt import (
	BOMQuantityError,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestSubcontractingReceipt(ERPNextTestSuite):
	def test_finished_good_qty_must_be_whole_number(self):
		from unittest.mock import patch

		from erpnext.utilities.transaction_base import UOMMustBeIntegerError

		sco = get_subcontracting_order(do_not_submit=1)
		sco.submit()
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 2.5

		with patch.object(type(scr), "set_items_received_qty"):
			self.assertRaises(UOMMustBeIntegerError, scr.save)

	def test_fractional_secondary_qty_in_whole_number_uom(self):
		# Secondary rows get a read-only qty from the BOM, so the user cannot round it.
		set_backflush_based_on("BOM")
		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)

		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 3,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 3,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.get_secondary_items()
		secondary_row = next(row for row in scr.items if row.secondary_item_type)
		self.assertEqual(secondary_row.stock_uom, "Nos")
		self.assertEqual(flt(secondary_row.qty), 1.5)

		scr.save()
		scr.submit()
		self.assertEqual(scr.docstatus, 1)

	def test_receipt_inserted_as_submitted_gets_secondary_items(self):
		set_backflush_based_on("BOM")
		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item)
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 10,
					"rate": 100,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=make_stock_in_entry(rm_items=rm_items)
		)

		scr = make_subcontracting_receipt(sco.name)
		# outside tests, the insert adds the secondary rows
		with patch.object(frappe, "in_test", False):
			scr.submit()

		secondary_row = next(row for row in scr.items if row.secondary_item_type)
		self.assertEqual(flt(secondary_row.qty), 5)
		self.assertTrue(secondary_row.expense_account)
		self.assertEqual(flt(scr.items[0].rate), 195)

	def test_project_is_carried_over_from_subcontracting_order(self):
		project = make_project({"project_name": "_Test SCR Project"}).name
		po = make_subcontracted_purchase_order(project)
		sco = get_subcontracting_order(po_name=po.name)

		scr = make_subcontracting_receipt(sco.name)

		self.assertEqual(scr.project, project)
		self.assertEqual(scr.items[0].project, project)

	def test_project_cannot_differ_from_subcontracting_order(self):
		project = make_project({"project_name": "_Test SCR Project"}).name
		other_project = make_project({"project_name": "_Test SCR Project 2"}).name
		po = make_subcontracted_purchase_order(project)
		sco = get_subcontracting_order(po_name=po.name)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].project = other_project
		self.assertRaises(frappe.ValidationError, scr.save)

	def test_supplied_items_ledger_takes_project_of_finished_good_row(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		project = make_project({"project_name": "_Test SCR Project"}).name
		po = create_purchase_order(
			rm_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 7",
					"qty": 10,
					"rate": 100,
					"fg_item": "Subcontracted Item SA7",
					"fg_item_qty": 10,
				},
			],
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
			do_not_submit=1,
		)
		po.items[0].project = project
		po.submit()
		sco = get_subcontracting_order(po_name=po.name)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.submit()

		self.assertFalse(scr.project)
		self.assertEqual(scr.items[0].project, project)
		supplied_item_projects = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": scr.name, "warehouse": scr.supplier_warehouse},
			pluck="project",
		)
		self.assertTrue(supplied_item_projects)
		self.assertEqual(set(supplied_item_projects), {project})

	def test_subcontracting(self):
		set_backflush_based_on("BOM")
		make_stock_entry(item_code="_Test Item", qty=100, target="_Test Warehouse 1 - _TC", basic_rate=100)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			qty=100,
			target="_Test Warehouse 1 - _TC",
			basic_rate=100,
		)
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 100,
				"fg_item": "_Test FG Item",
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()
		rm_supp_cost = sum(item.amount for item in scr.get("supplied_items"))
		self.assertEqual(scr.get("items")[0].rm_supp_cost, flt(rm_supp_cost))

	def test_available_qty_for_consumption(self):
		set_backflush_based_on("BOM")
		make_stock_entry(item_code="_Test Item", qty=100, target="_Test Warehouse 1 - _TC", basic_rate=100)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			qty=100,
			target="_Test Warehouse 1 - _TC",
			basic_rate=100,
		)
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 100,
				"fg_item": "_Test FG Item",
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = [
			{
				"main_item_code": "_Test FG Item",
				"item_code": "_Test Item",
				"qty": 5.0,
				"rate": 100.0,
				"stock_uom": "_Test UOM",
				"warehouse": "_Test Warehouse - _TC",
			},
			{
				"main_item_code": "_Test FG Item",
				"item_code": "_Test Item Home Desktop 100",
				"qty": 10.0,
				"rate": 100.0,
				"stock_uom": "_Test UOM",
				"warehouse": "_Test Warehouse - _TC",
			},
		]
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()

	def test_subcontracting_gle_fg_item_rate_zero(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import get_gl_entries

		set_backflush_based_on("BOM")
		make_stock_entry(
			item_code="_Test Item",
			target="Work In Progress - TCP1",
			qty=100,
			basic_rate=100,
			company="_Test Company with perpetual inventory",
		)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			target="Work In Progress - TCP1",
			qty=100,
			basic_rate=100,
			company="_Test Company with perpetual inventory",
		)
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 0,
				"fg_item": "_Test FG Item",
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()

		gl_entries = get_gl_entries("Subcontracting Receipt", scr.name)
		self.assertFalse(gl_entries)

	def test_subcontracting_over_receipt(self):
		"""
		Behaviour: Raise multiple SCRs against one SCO that in total
		                receive more than the required qty in the SCO.
		Expected Result: Error Raised for Over Receipt against SCO.
		"""
		from erpnext.controllers.subcontracting_controller import (
			make_rm_stock_entry as make_subcontract_transfer_entry,
		)
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)

		set_backflush_based_on("Material Transferred for Subcontract")
		item_code = "_Test Subcontracted FG Item 1"
		make_subcontracted_item(item_code=item_code)
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": "_Test Subcontracted FG Item 1",
				"fg_item_qty": 1,
			},
		]
		sco = get_subcontracting_order(
			service_items=service_items,
			include_exploded_items=0,
		)

		# stock raw materials in a warehouse before transfer
		make_stock_entry(
			target="_Test Warehouse - _TC", item_code="_Test Extra Item 1", qty=10, basic_rate=100
		)
		make_stock_entry(target="_Test Warehouse - _TC", item_code="_Test FG Item", qty=1, basic_rate=100)
		make_stock_entry(target="_Test Warehouse - _TC", item_code="Test Extra Item 2", qty=1, basic_rate=100)

		rm_items = [
			{
				"item_code": item_code,
				"rm_item_code": sco.supplied_items[0].rm_item_code,
				"item_name": "_Test FG Item",
				"qty": sco.supplied_items[0].required_qty,
				"warehouse": "_Test Warehouse - _TC",
				"stock_uom": "Nos",
			},
			{
				"item_code": item_code,
				"rm_item_code": sco.supplied_items[1].rm_item_code,
				"item_name": "Test Extra Item 1",
				"qty": sco.supplied_items[1].required_qty,
				"warehouse": "_Test Warehouse - _TC",
				"stock_uom": "Nos",
			},
		]
		ste = frappe.get_doc(make_subcontract_transfer_entry(sco.name, rm_items))
		ste.to_warehouse = "_Test Warehouse 1 - _TC"
		ste.save()
		ste.submit()

		scr1 = make_subcontracting_receipt(sco.name)
		scr2 = make_subcontracting_receipt(sco.name)

		scr1.submit()
		self.assertRaises(frappe.ValidationError, scr2.submit)

	def test_subcontracting_receipt_partial_return(self):
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr1 = make_subcontracting_receipt(sco.name)
		scr1.save()
		scr1.submit()

		scr1_return = make_return_subcontracting_receipt(scr_name=scr1.name, qty=-3)
		scr1.load_from_db()
		self.assertEqual(scr1_return.status, "Return")
		self.assertIsNotNone(scr1_return.items[0].bom)
		self.assertEqual(scr1.items[0].returned_qty, 3)

		scr2_return = make_return_subcontracting_receipt(scr_name=scr1.name, qty=-7)
		scr1.load_from_db()
		self.assertEqual(scr2_return.status, "Return")
		self.assertIsNotNone(scr2_return.items[0].bom)
		self.assertEqual(scr1.status, "Return Issued")
		self.assertEqual(scr1.items[0].returned_qty, 10)

	def test_return_against_closed_order_keeps_it_closed(self):
		for closed_doctype in ("Subcontracting Order", "Purchase Order"):
			with self.subTest(closed_doctype=closed_doctype):
				sco = get_subcontracting_order()
				rm_items = get_rm_items(sco.supplied_items)
				make_stock_transfer_entry(
					sco_no=sco.name,
					rm_items=rm_items,
					itemwise_details=make_stock_in_entry(rm_items=rm_items),
				)
				scr = make_subcontracting_receipt(sco.name)
				scr.items[0].qty = 6
				scr.submit()

				closed_order = sco.name if closed_doctype == "Subcontracting Order" else sco.purchase_order
				frappe.get_doc(closed_doctype, closed_order).update_status("Closed")

				scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-2)
				sco.load_from_db()
				self.assertEqual((sco.status, sco.items[0].received_qty), ("Closed", 4))

				scr_return.cancel()
				sco.load_from_db()
				self.assertEqual((sco.status, sco.items[0].received_qty), ("Closed", 6))

				self.assertRaises(frappe.InvalidStatusError, make_subcontracting_receipt(sco.name).submit)

	def test_receipt_and_return_over_putaway_capacity_are_refused(self):
		from erpnext.stock.doctype.putaway_rule.test_putaway_rule import create_putaway_rule
		from erpnext.stock.utils import get_stock_balance

		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()

		finished_good = scr.items[0]
		stock = get_stock_balance(finished_good.item_code, finished_good.warehouse)
		rule = create_putaway_rule(
			item_code=finished_good.item_code, warehouse=finished_good.warehouse, capacity=stock + 9
		)
		self.assertRaisesRegex(frappe.ValidationError, "is being received into Warehouse", scr.submit)

		rule.capacity = stock + 10
		rule.save()
		scr.reload()
		scr.submit()

		# the return puts the raw materials back in the job worker's warehouse
		raw_material = scr.supplied_items[0].rm_item_code
		stock = get_stock_balance(raw_material, scr.supplier_warehouse)
		create_putaway_rule(item_code=raw_material, warehouse=scr.supplier_warehouse, capacity=stock + 1)
		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		self.assertRaisesRegex(frappe.ValidationError, "is being received into Warehouse", scr_return.save)

	def test_full_return_with_secondary_items_marks_the_receipt_returned(self):
		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item)
		scr = make_receipt_with_secondary_items(fg_item, 10)

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		scr_return.get_secondary_items()
		scr_return.save()
		scr_return.submit()

		scr.load_from_db()
		self.assertEqual(scr.per_returned, 100)
		self.assertEqual(scr.status, "Return Issued")

	def test_full_return_of_a_receipt_made_before_v16(self):
		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item)
		scr = make_receipt_with_secondary_items(fg_item, 10)
		make_secondary_rows_pre_v16(scr.name)

		make_partial_return(scr.name, 10)

		scr.load_from_db()
		self.assertEqual(scr.per_returned, 100)
		self.assertEqual(scr.status, "Return Issued")

	def test_full_return_of_a_receipt_made_before_v16_with_an_item_received_twice(self):
		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item, secondary_item_types=("Scrap", "Co-Product"))
		scr = make_receipt_with_secondary_items(fg_item, 10)
		make_secondary_rows_pre_v16(scr.name)

		make_partial_return(scr.name, 10)

		scr.load_from_db()
		self.assertEqual(scr.per_returned, 100)
		self.assertEqual(scr.status, "Return Issued")

	def test_full_return_of_an_item_received_as_two_secondary_types(self):
		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item, secondary_item_types=("Scrap", "Co-Product"))
		scr = make_receipt_with_secondary_items(fg_item, 10)

		make_partial_return(scr.name, 10)

		scr.load_from_db()
		self.assertEqual(scr.per_returned, 100)
		self.assertEqual(scr.status, "Return Issued")

	def test_full_return_of_a_receipt_made_before_v16_with_its_bom_rows_reordered(self):
		fg_item = "Subcontracted Item SA1"
		bom = make_bom_with_secondary_item(fg_item, secondary_item_types=("Scrap", "Co-Product"))
		first, second = bom.secondary_items
		frappe.db.set_value("BOM Secondary Item", second.name, {"qty": 1, "stock_qty": 1})
		scr = make_receipt_with_secondary_items(fg_item, 10)
		make_secondary_rows_pre_v16(scr.name)
		# the v16 migration does not keep the order of a BOM's scrap rows
		frappe.db.set_value("BOM Secondary Item", first.name, "idx", 2)
		frappe.db.set_value("BOM Secondary Item", second.name, "idx", 1)

		make_partial_return(scr.name, 10)

		scr.load_from_db()
		self.assertEqual(scr.per_returned, 100)
		self.assertEqual(scr.status, "Return Issued")

	def test_return_of_a_receipt_made_before_v16_without_the_smaller_row_of_an_item(self):
		fg_item = "Subcontracted Item SA1"
		bom = make_bom_with_secondary_item(
			fg_item, secondary_qty=1, secondary_item_types=("Scrap", "Co-Product")
		)
		smaller = bom.secondary_items[0]
		frappe.db.set_value("BOM Secondary Item", smaller.name, {"qty": 0.01, "stock_qty": 0.01})
		scr = make_receipt_with_secondary_items(fg_item, 2)
		frappe.db.delete(
			"Subcontracting Receipt Item", {"parent": scr.name, "bom_secondary_item": smaller.name}
		)
		make_secondary_rows_pre_v16(scr.name)

		scr_return = make_partial_return(scr.name, 1)

		self.assertEqual([row.qty for row in scr_return.items], [-1, -1])

	def test_partial_returns_add_up_to_the_received_secondary_qty(self):
		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item, quantity=3, secondary_qty=2)
		scr = make_receipt_with_secondary_items(fg_item, 3)

		for _ in range(3):
			make_partial_return(scr.name, 1)

		scr.load_from_db()
		self.assertEqual(scr.per_returned, 100)
		self.assertEqual(scr.status, "Return Issued")

	def test_return_after_a_cancelled_return_takes_the_secondary_qty_left(self):
		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item, quantity=3, secondary_qty=2)
		scr = make_receipt_with_secondary_items(fg_item, 3)

		# returns of 0.67, 0.66 and 0.67, the middle one cancelled
		returns = [make_partial_return(scr.name, 1) for _ in range(3)]
		returns[1].cancel()
		scr_return = make_partial_return(scr.name, 1)

		secondary_row = next(row for row in scr_return.items if row.bom_secondary_item)
		self.assertEqual(secondary_row.qty, -0.66)
		scr.load_from_db()
		self.assertEqual(scr.per_returned, 100)

	def test_return_after_a_cancelled_return_takes_the_secondary_qty_left_that_rounds_to_zero(self):
		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item, quantity=1000, secondary_qty=0.6)
		scr = make_receipt_with_secondary_items(fg_item, 1000)

		# returns of 0, 0.01 and 0.59, the middle one cancelled
		returns = [make_partial_return(scr.name, qty) for qty in (8, 8, 984)]
		returns[1].cancel()
		# its share of the running total rounds to 0
		scr_return = make_partial_return(scr.name, 8)

		secondary_row = next(row for row in scr_return.items if row.bom_secondary_item)
		self.assertEqual(secondary_row.qty, -0.01)
		scr.load_from_db()
		self.assertEqual(scr.per_returned, 100)

	def test_return_of_the_rest_after_all_secondary_qty_is_returned(self):
		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item, quantity=1000, secondary_qty=0.6)
		scr = make_receipt_with_secondary_items(fg_item, 1000)

		make_partial_return(scr.name, 992)
		scr_return = make_partial_return(scr.name, 8)

		self.assertEqual(len(scr_return.items), 1)
		scr.load_from_db()
		self.assertEqual(scr.per_returned, 100)

	def test_return_values_the_finished_good_at_the_returned_receipt_rate(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		fg_item = make_item(
			properties={"is_stock_item": 1, "is_sub_contracted_item": 1, "valuation_method": "FIFO"}
		).name
		make_bom(item=fg_item, raw_materials=[rm_item])
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 5,
				"rate": 30,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			}
		]

		receipts = []
		for rate in (100, 300):
			sco = get_subcontracting_order(service_items=service_items)
			rm_items = [{**get_rm_items(sco.supplied_items)[0], "qty": 5, "rate": rate}]
			itemwise_details = make_stock_in_entry(rm_items=rm_items)
			make_stock_transfer_entry(sco_no=sco.name, rm_items=rm_items, itemwise_details=itemwise_details)
			scr = make_subcontracting_receipt(sco.name)
			scr.save()
			scr.submit()
			receipts.append(scr)

		self.assertEqual(receipts[1].items[0].rate, 330)
		scr_return = make_return_subcontracting_receipt(scr_name=receipts[1].name, qty=-2)
		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": fg_item, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, -660)

	def test_return_with_more_secondary_qty_than_its_share_keeps_the_receipt_rate(self):
		scr = make_receipt_with_scrap()

		# the secondary row keeps the full receipt qty
		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		scr_return.get_secondary_items(recalculate_rate=True)
		scr_return.items[0].qty = -1
		scr_return.submit()

		self.assertEqual(scr_return.items[0].rate, scr.items[0].rate)
		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": scr.items[0].item_code, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, scr_return.items[0].amount)

	def test_return_values_the_secondary_items_at_the_receipt_rate(self):
		scr = make_receipt_with_scrap()
		make_stock_entry(
			item_code=scr.items[1].item_code, target="_Test Warehouse - _TC", qty=10, basic_rate=30
		)

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items[0].qty = -1
		scr_return.save()
		scr_return.get_secondary_items(recalculate_rate=True)
		scr_return.submit()

		self.assertEqual(scr_return.items[1].rate, scr.items[1].rate)
		self.assertEqual(scr_return.items[0].rate, scr.items[0].rate)

	def test_return_values_manual_secondary_items_at_the_receipt_rate(self):
		scr = make_receipt_with_scrap(valuation_type="Manual", scrap_rate=15)

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		scr_return.get_secondary_items(recalculate_rate=True)
		scr_return.submit()

		self.assertEqual(scr_return.items[1].rate, 15)
		self.assertEqual(scr_return.items[0].rate, scr.items[0].rate)

	def test_finished_good_takes_the_share_of_a_co_product_not_received(self):
		scr = make_receipt_with_scrap(co_product_allocation=20, do_not_submit=True)
		scr.items = [row for row in scr.items if row.secondary_item_type != "Co-Product"]
		scr.save()

		fg, scrap = scr.items
		consumed = sum(row.amount for row in scr.supplied_items)
		self.assertEqual(fg.amount, consumed + 200 - scrap.amount)

	def test_return_of_a_receipt_without_the_co_product_keeps_the_receipt_rate(self):
		scr = make_receipt_with_scrap(co_product_allocation=20, do_not_submit=True)
		scr.items = [row for row in scr.items if row.secondary_item_type != "Co-Product"]
		scr.submit()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		scr_return.items[1].reference_name = scr_return.items[0].name
		scr_return.submit()

		self.assertEqual(scr_return.items[0].rate, scr.items[0].rate)

	def test_return_of_a_receipt_without_the_co_product_does_not_return_it(self):
		scr = make_receipt_with_scrap(co_product_allocation=20, do_not_submit=True)
		scr.items = [row for row in scr.items if row.secondary_item_type != "Co-Product"]
		scr.submit()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		scr_return.get_secondary_items(recalculate_rate=True)

		self.assertEqual([row.item_code for row in scr_return.items], [row.item_code for row in scr.items])

	def test_return_values_percentage_secondary_items_at_the_receipt_rate(self):
		scr = make_receipt_with_scrap(co_product_allocation=10)

		# the secondary rows keep the full receipt qty
		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		scr_return.get_secondary_items(recalculate_rate=True)
		scr_return.items[0].qty = -1
		scr_return.submit()

		co_product = scr_return.items[2]
		self.assertEqual(co_product.rate, scr.items[2].rate)
		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": co_product.item_code, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, co_product.amount)

	def test_partial_receipts_take_the_order_additional_costs_once(self):
		sco = make_order_with_additional_cost_and_transfer(1000)

		first = make_subcontracting_receipt(sco.name)
		first.items[0].qty = 4
		first.save()
		first.submit()
		second = make_subcontracting_receipt(sco.name)
		second.save()
		second.submit()

		self.assertEqual(first.total_additional_costs + second.total_additional_costs, 1000)

	def test_receipt_mapped_for_selected_qty_takes_its_share_of_order_additional_costs(self):
		sco = make_order_with_additional_cost_and_transfer(1000)

		first = get_mapped_subcontracting_receipt(sco.name, items=[{"name": sco.items[0].name, "qty": 4}])
		first.save()
		first.submit()
		second = make_subcontracting_receipt(sco.name)
		second.save()
		second.submit()

		self.assertEqual(first.total_additional_costs, 400)
		self.assertEqual(second.total_additional_costs, 600)

	def test_receipt_after_one_without_linked_cost_rows_takes_the_order_cost_balance(self):
		sco = make_order_with_additional_cost_and_transfer(1000)

		first = make_subcontracting_receipt(sco.name)
		first.items[0].qty = 4
		first.save()
		first.submit()
		# stands in for a receipt submitted before cost rows were linked to the order
		frappe.db.set_value(
			"Landed Cost Taxes and Charges", {"parent": first.name}, "subcontracting_order_cost", None
		)
		second = make_subcontracting_receipt(sco.name)
		second.save()

		self.assertEqual(second.total_additional_costs, 600)

	def test_receipt_after_older_ones_booked_the_order_cost_in_full_takes_nothing(self):
		sco = make_order_with_additional_cost_and_transfer(1000)

		first = make_subcontracting_receipt(sco.name)
		first.items[0].qty = 4
		first.save()
		first.submit()
		# stands in for a receipt submitted before cost rows were linked, which booked 1,200
		frappe.db.set_value(
			"Landed Cost Taxes and Charges", {"parent": first.name}, "subcontracting_order_cost", None
		)
		frappe.db.set_value(
			"Subcontracting Receipt Item", first.items[0].name, "additional_cost_per_qty", 300
		)
		second = make_subcontracting_receipt(sco.name)
		second.save()

		self.assertEqual(second.total_additional_costs, 0)

	def test_receipt_cannot_repeat_an_order_additional_cost_row(self):
		sco = make_order_with_additional_cost_and_transfer(1000)

		scr = make_subcontracting_receipt(sco.name)
		scr.append("additional_costs", scr.additional_costs[0].as_dict(no_default_fields=True))

		self.assertRaisesRegex(frappe.ValidationError, "repeats a cost", scr.save)

	def test_draft_receipts_take_their_share_of_order_additional_costs(self):
		sco = make_order_with_additional_cost_and_transfer(1000)

		first = make_subcontracting_receipt(sco.name)
		first.items[0].qty = 4
		first.append(
			"additional_costs",
			{"expense_account": "Cost of Goods Sold - _TC", "description": "Handling", "amount": 500},
		)
		first.save()
		second = make_subcontracting_receipt(sco.name)
		second.items[0].qty = 6
		second.save()
		first.submit()
		second.submit()

		self.assertEqual([row.amount for row in first.additional_costs], [400, 500])
		self.assertEqual([row.amount for row in second.additional_costs], [600])

	def test_receipt_of_two_orders_takes_each_order_share_of_additional_costs(self):
		first_order = make_order_with_additional_cost_and_transfer(1000)
		second_order = make_order_with_additional_cost_and_transfer(100)

		scr = make_subcontracting_receipt(first_order.name)
		scr = get_mapped_subcontracting_receipt(second_order.name, target_doc=scr)
		scr.items[0].qty = 5
		scr.save()
		scr.submit()
		next_scr = make_subcontracting_receipt(first_order.name)

		self.assertEqual([row.amount for row in scr.additional_costs], [500, 100])
		self.assertEqual([row.amount for row in next_scr.additional_costs], [500])

	def test_return_of_one_order_of_a_receipt_keeps_the_other_order_costs(self):
		first_order = make_order_with_additional_cost_and_transfer(1000)
		second_order = make_order_with_additional_cost_and_transfer(100)
		scr = make_subcontracting_receipt(first_order.name)
		scr = get_mapped_subcontracting_receipt(second_order.name, target_doc=scr)
		scr.save()
		scr.submit()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.set(
			"items", [row for row in scr_return.items if row.subcontracting_order == first_order.name]
		)
		scr_return.save()
		scr_return.submit()
		replacement = make_subcontracting_receipt(first_order.name)
		replacement.save()

		self.assertEqual([row.amount for row in scr_return.additional_costs], [-550, 0])
		self.assertEqual(replacement.total_additional_costs, 550)

	def test_full_return_of_receipt_with_process_loss_returns_the_accepted_qty(self):
		set_backflush_based_on("BOM")
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].process_loss_qty = 2
		scr.save()
		scr.submit()

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-8)

		self.assertEqual(scr_return.items[0].process_loss_qty, 0)
		self.assertEqual(scr_return.items[0].received_qty, -8)

	def test_full_return_of_receipt_with_process_loss_marks_it_returned(self):
		set_backflush_based_on("BOM")
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].process_loss_qty = 2
		scr.save()
		scr.submit()

		make_return_subcontracting_receipt(scr_name=scr.name)

		scr.load_from_db()
		self.assertEqual(scr.per_returned, 100)
		self.assertEqual(scr.status, "Return Issued")

	def test_full_return_of_receipt_with_process_loss_returns_its_secondary_items(self):
		fg_item = "Subcontracted Item SA1"
		make_bom_with_secondary_item(fg_item)
		scr = make_receipt_with_secondary_items(fg_item, 10, process_loss_qty=2)

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		scr_return.get_secondary_items()
		scr_return.save()
		scr_return.submit()

		scr.load_from_db()
		self.assertEqual(scr.items[1].returned_qty, 5)
		self.assertEqual(scr.status, "Return Issued")

	def test_batch_return_value_matches_receipt(self):
		fg_item = make_item(
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SCR-RET-BATCH-.####",
			}
		).name
		make_bom(item=fg_item, raw_materials=[make_item(properties={"is_stock_item": 1}).name])
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 10,
					"rate": 50,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-4)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": fg_item, "is_cancelled": 0},
			["stock_value_difference", "serial_and_batch_bundle"],
			as_dict=True,
		)
		bundle_value = frappe.db.get_value(
			"Serial and Batch Bundle", sle.serial_and_batch_bundle, "total_amount"
		)
		self.assertEqual(sle.stock_value_difference, -4 * scr.items[0].rate)
		self.assertEqual(bundle_value, sle.stock_value_difference)

	def test_batch_return_takes_the_batch_of_the_returned_receipt(self):
		fg_item = make_item(
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SCR-RET-OWN-BATCH-.####",
			}
		).name
		make_bom(item=fg_item, raw_materials=[make_item(properties={"is_stock_item": 1}).name])

		receipts = []
		for _ in range(2):
			sco = get_subcontracting_order(
				service_items=[
					{
						"warehouse": "_Test Warehouse - _TC",
						"item_code": "Subcontracted Service Item 1",
						"qty": 5,
						"rate": 50,
						"fg_item": fg_item,
						"fg_item_qty": 5,
					}
				]
			)
			rm_items = get_rm_items(sco.supplied_items)
			itemwise_details = make_stock_in_entry(rm_items=rm_items)
			make_stock_transfer_entry(
				sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
			)
			scr = make_subcontracting_receipt(sco.name)
			scr.submit()
			receipts.append(scr)

		scr_return = make_return_subcontracting_receipt(scr_name=receipts[1].name, qty=-2)

		def get_batch(scr):
			bundle = frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": scr.name, "item_code": fg_item, "is_cancelled": 0},
				"serial_and_batch_bundle",
			)
			return get_batch_from_bundle(bundle)

		self.assertEqual(get_batch(scr_return), get_batch(receipts[1]))

	def test_serial_return_skips_serial_nos_moved_out_of_the_warehouse(self):
		fg_item = make_item(
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SCR-RET-MOVED-SN-.####",
			}
		).name
		make_bom(item=fg_item, raw_materials=[make_item(properties={"is_stock_item": 1}).name])
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 2,
					"rate": 50,
					"fg_item": fg_item,
					"fg_item_qty": 2,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()
		scr.reload()

		moved, remaining = get_serial_numbers_from_bundle(scr.items[0].serial_and_batch_bundle)
		make_stock_entry(
			item_code=fg_item,
			qty=1,
			from_warehouse="_Test Warehouse - _TC",
			to_warehouse="_Test Warehouse 1 - _TC",
			serial_no=moved,
			use_serial_batch_fields=1,
		)

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-1)

		self.assertEqual(
			get_serial_numbers_from_bundle(scr_return.items[0].serial_and_batch_bundle), [remaining]
		)

	def test_batch_return_skips_a_batch_moved_out_of_the_warehouse(self):
		fg_item = make_item(
			properties={"is_stock_item": 1, "is_sub_contracted_item": 1, "has_batch_no": 1}
		).name
		make_bom(item=fg_item, raw_materials=[make_item(properties={"is_stock_item": 1}).name])
		moved, remaining = (
			frappe.get_doc({"doctype": "Batch", "item": fg_item, "batch_id": f"{fg_item}-{suffix}"})
			.insert()
			.name
			for suffix in ("A", "B")
		)
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 5,
					"rate": 50,
					"fg_item": fg_item,
					"fg_item_qty": 5,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			{
				"item_code": fg_item,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Subcontracting Receipt",
				"qty": 5,
				"rate": 100,
				"batches": frappe._dict({moved: 2, remaining: 3}),
				"do_not_submit": True,
			}
		).name
		scr.submit()
		make_stock_entry(
			item_code=fg_item,
			qty=2,
			from_warehouse="_Test Warehouse - _TC",
			to_warehouse="_Test Warehouse 1 - _TC",
			batch_no=moved,
			use_serial_batch_fields=1,
		)

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-3)

		self.assertEqual(get_batch_from_bundle(scr_return.items[0].serial_and_batch_bundle), remaining)

	def test_serial_return_from_rejected_warehouse_takes_the_rejected_serial_nos(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		fg_item = make_item(
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SCR-RET-REJ-SN-.####",
			}
		).name
		make_bom(item=fg_item, raw_materials=[make_item(properties={"is_stock_item": 1}).name])
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 5,
					"rate": 50,
					"fg_item": fg_item,
					"fg_item_qty": 5,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = create_warehouse("_Test SCR Rejected Serial Return Warehouse")
		scr.save()
		scr.submit()

		scr_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		scr_return.save()
		scr_return.reload()
		scr_return.submit()
		scr.reload()
		scr_return.reload()

		self.assertEqual(
			sorted(get_serial_nos_from_bundle(scr_return.items[0].serial_and_batch_bundle)),
			sorted(get_serial_nos_from_bundle(scr.items[0].rejected_serial_and_batch_bundle)),
		)

	def test_return_from_rejected_warehouse_takes_the_rejected_serial_nos_of_the_returned_receipt(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		fg_item = make_item(
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SCR-RET-OWN-REJ-SN-.####",
			}
		).name
		make_bom(item=fg_item, raw_materials=[make_item(properties={"is_stock_item": 1}).name])
		rejected_warehouse = create_warehouse("_Test SCR Own Rejected Serial Return Warehouse")

		receipts = []
		for _ in range(2):
			sco = get_subcontracting_order(
				service_items=[
					{
						"warehouse": "_Test Warehouse - _TC",
						"item_code": "Subcontracted Service Item 1",
						"qty": 5,
						"rate": 50,
						"fg_item": fg_item,
						"fg_item_qty": 5,
					}
				]
			)
			rm_items = get_rm_items(sco.supplied_items)
			itemwise_details = make_stock_in_entry(rm_items=rm_items)
			make_stock_transfer_entry(
				sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
			)
			scr = make_subcontracting_receipt(sco.name)
			scr.items[0].qty = 3
			scr.items[0].rejected_qty = 2
			scr.items[0].rejected_warehouse = rejected_warehouse
			scr.submit()
			scr.reload()
			receipts.append(scr)

		scr_return = make_subcontract_return_against_rejected_warehouse(receipts[1].name)
		scr_return.submit()
		scr_return.reload()

		self.assertEqual(
			sorted(get_serial_nos_from_bundle(scr_return.items[0].serial_and_batch_bundle)),
			sorted(get_serial_nos_from_bundle(receipts[1].items[0].rejected_serial_and_batch_bundle)),
		)

		# a return of only the accepted qty skips the rejected serial nos
		make_return_subcontracting_receipt(scr_name=receipts[1].name, qty=-3)

	def test_return_from_rejected_warehouse_keeps_chosen_serial_nos_and_accepted_rows(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		fg_item = make_item(
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SCR-RET-REJ-MIX-SN-.####",
			}
		).name
		make_bom(item=fg_item, raw_materials=[make_item(properties={"is_stock_item": 1}).name])
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 5,
					"rate": 50,
					"fg_item": fg_item,
					"fg_item_qty": 5,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = create_warehouse("_Test SCR Rejected Mixed Return Warehouse")
		scr.submit()
		scr.reload()
		accepted = get_serial_nos_from_bundle(scr.items[0].serial_and_batch_bundle)
		rejected = sorted(get_serial_nos_from_bundle(scr.items[0].rejected_serial_and_batch_bundle))

		chosen_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		chosen_return.items[0].qty = -1
		chosen_return.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": fg_item,
					"warehouse": chosen_return.items[0].warehouse,
					"qty": -1,
					"serial_nos": [rejected[1]],
					"voucher_type": "Subcontracting Receipt",
					"type_of_transaction": "Outward",
					"do_not_submit": True,
				}
			)
		).name
		chosen_return.submit()
		chosen_return.reload()
		self.assertEqual(
			get_serial_nos_from_bundle(chosen_return.items[0].serial_and_batch_bundle), [rejected[1]]
		)

		# one return of the rest: a rejected warehouse row and an accepted row for the same receipt row
		mixed_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		mixed_return.items[0].qty = -1
		accepted_row = make_return_doc("Subcontracting Receipt", scr.name).items[0]
		mixed_return.append("items", {**accepted_row.as_dict(), "name": None, "idx": None, "qty": -1})
		mixed_return.submit()
		mixed_return.reload()

		self.assertEqual(
			get_serial_nos_from_bundle(mixed_return.items[0].serial_and_batch_bundle), [rejected[0]]
		)
		self.assertIn(get_serial_nos_from_bundle(mixed_return.items[1].serial_and_batch_bundle)[0], accepted)

	def test_batch_raw_material_return_value_matches_receipt(self):
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SCR-RM-RET-BATCH-.####",
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item])
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 10,
					"rate": 50,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-4)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": rm_item, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(scr_return.supplied_items[0].rate, scr.supplied_items[0].rate)
		self.assertEqual(stock_value_difference, 4 * scr.supplied_items[0].rate)

	def test_batch_raw_material_return_value_after_reposting(self):
		company = "_Test Company with perpetual inventory"
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SCR-RM-REPOST-BATCH-.####",
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], company=company, currency="INR")
		sco = get_subcontracting_order(
			company=company,
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=[
				{
					"warehouse": "Stores - TCP1",
					"item_code": "Subcontracted Service Item 7",
					"qty": 10,
					"rate": 10,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			],
		)
		rm_items = get_rm_items(sco.supplied_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=make_stock_in_entry(rm_items=rm_items)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()
		scr_return = make_return_subcontracting_receipt(
			scr_name=scr.name, qty=-10, supplier_warehouse=scr.supplier_warehouse
		)

		make_stock_entry(
			item_code=rm_item,
			qty=10,
			target=rm_items[0]["warehouse"],
			basic_rate=500,
			batch_no=frappe.db.get_value("Batch", {"item": rm_item}),
			posting_date=add_days(today(), -2),
			company=company,
		)

		def get_rm_value(voucher_no):
			return frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": voucher_no, "item_code": rm_item, "is_cancelled": 0},
				"stock_value_difference",
			)

		self.assertEqual(get_rm_value(scr.name), -3000)
		self.assertEqual(get_rm_value(scr_return.name), 3000)

	def test_rejected_return_brings_back_batch_raw_materials_at_zero_value(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		company = "_Test Company with perpetual inventory"
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SCR-RM-REJECTED-BATCH-.####",
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], company=company, currency="INR")
		sco = get_subcontracting_order(
			company=company,
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=[
				{
					"warehouse": "Stores - TCP1",
					"item_code": "Subcontracted Service Item 7",
					"qty": 10,
					"rate": 10,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			],
		)
		rm_items = get_rm_items(sco.supplied_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=make_stock_in_entry(rm_items=rm_items)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.save()
		scr.submit()

		scr_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		scr_return.save()
		scr_return.reload()
		scr_return.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": rm_item, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 0)

	def test_return_sends_back_batches_consumed_by_the_receipt(self):
		sco = make_order_with_two_batches_transferred()
		for _ in range(2):
			scr = make_subcontracting_receipt(sco.name)
			scr.items[0].qty = 5
			scr.save()
			scr.submit()

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-2)

		self.assertEqual(
			get_batch_from_bundle(scr_return.supplied_items[0].serial_and_batch_bundle),
			get_batch_from_bundle(scr.supplied_items[0].serial_and_batch_bundle),
		)
		self.assertEqual(scr_return.supplied_items[0].rate, scr.supplied_items[0].rate)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_return_of_receipt_without_consumed_bundle_keeps_consumed_rate(self):
		sco = make_order_with_two_batches_transferred()
		for _ in range(2):
			scr = make_subcontracting_receipt(sco.name)
			scr.items[0].qty = 5
			scr.save()
			scr.submit()

		# receipts made before serial and batch bundles have no bundle on the consumed rows
		frappe.db.set_value(
			"Subcontracting Receipt Supplied Item",
			scr.supplied_items[0].name,
			"serial_and_batch_bundle",
			None,
		)
		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-2, do_not_submit=True)

		self.assertEqual(scr_return.supplied_items[0].rate, scr.supplied_items[0].rate)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"backflush_raw_materials_of_subcontract_based_on": "Material Transferred for Subcontract",
			"validate_consumed_qty": 0,
		},
	)
	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_return_sends_back_no_more_than_the_receipt_consumed(self):
		sco = make_order_with_two_batches_transferred()
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.supplied_items[0].consumed_qty = 5
		scr.save()
		scr.submit()

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-10)

		self.assertEqual(sum(row.consumed_qty for row in scr_return.supplied_items), -5)

	def test_return_cannot_send_back_batches_already_returned(self):
		sco = make_order_with_two_batches_transferred()
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()
		first_return, second_return = (
			make_return_subcontracting_receipt(scr_name=scr.name, qty=-5, do_not_submit=True)
			for _ in range(2)
		)
		first_return.submit()

		self.assertRaises(frappe.ValidationError, second_return.submit)

	def test_return_must_use_the_receipt_job_worker_warehouse(self):
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=make_stock_in_entry(rm_items=rm_items)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()

		self.assertRaises(
			frappe.ValidationError,
			make_return_subcontracting_receipt,
			scr_name=scr.name,
			qty=-5,
			supplier_warehouse="Finished Goods - _TC",
		)

	def test_moving_average_return_takes_the_finished_good_out_at_the_receipt_rate_on_submit(self):
		moving_average = {"is_stock_item": 1, "valuation_method": "Moving Average"}
		rm_item = make_item(properties=moving_average).name
		fg_item = make_item(properties={**moving_average, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item])
		make_stock_entry(item_code=fg_item, target="_Test Warehouse - _TC", qty=5, basic_rate=500)

		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 5,
					"rate": 30,
					"fg_item": fg_item,
					"fg_item_qty": 5,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name).submit()

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-2)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": fg_item, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, -2 * scr.items[0].rate)

	def test_lifo_return_takes_the_finished_good_out_at_the_returned_receipt_rate_on_submit(self):
		fg_item = make_subcontracted_fg_item("LIFO")
		scr = make_fg_receipt(fg_item, rm_rate=100)
		make_fg_receipt(fg_item, rm_rate=300)

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-2)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": fg_item, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, -2 * scr.items[0].rate)

	def test_return_of_a_row_with_rejected_qty_takes_the_accepted_warehouse_rate_on_submit(self):
		fg_item = make_subcontracted_fg_item("FIFO")
		make_fg_receipt(fg_item, rm_rate=100)
		scr = make_fg_receipt(fg_item, rm_rate=300, rejected_qty=1)

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.supplier_warehouse = "_Test Warehouse 1 - _TC"
		scr_return.items[0].qty = -2
		scr_return.items[0].rejected_qty = 0
		scr_return.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": fg_item, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, -2 * scr.items[0].rate)

	def test_return_sends_back_the_edited_consumed_qty(self):
		sco = make_order_with_two_batches_transferred()
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()
		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-4, do_not_submit=True)
		scr_return.supplied_items[0].consumed_qty = -3
		scr_return.save()
		scr_return.submit()

		bundle = scr_return.supplied_items[0].serial_and_batch_bundle
		self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", bundle, "total_qty"), 3)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_return_sends_back_a_lowered_consumed_qty_at_its_batch_rate(self):
		scr, scr_return = make_draft_return_of_two_batches(-4)
		scr_return.supplied_items[0].consumed_qty = -3
		scr_return.save()
		scr_return.submit()

		returned, consumed = scr_return.supplied_items[0], scr.supplied_items[0]
		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": returned.rm_item_code, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(
			get_batch_from_bundle(returned.serial_and_batch_bundle),
			get_batch_from_bundle(consumed.serial_and_batch_bundle),
		)
		self.assertEqual(stock_value_difference, 3 * consumed.rate)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_return_sends_back_each_edited_batch_at_its_consumed_rate(self):
		self.assert_edited_return_keeps_batch_rates()

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_bundle_mode_return_sends_back_each_edited_batch_at_its_consumed_rate(self):
		self.assert_edited_return_keeps_batch_rates()

	def assert_edited_return_keeps_batch_rates(self):
		scr, scr_return = make_draft_return_of_two_batches(-7)
		# the draft shows the batches, as a Purchase Receipt return does
		self.assertTrue(
			all(row.batch_no and not row.serial_and_batch_bundle for row in scr_return.supplied_items)
		)
		scr_return.supplied_items[-1].consumed_qty = -1
		scr_return.save()
		scr_return.submit()

		returned_rates, consumed_rates = get_batch_rates(scr_return.name), get_batch_rates(scr.name)
		stock_value_difference = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": scr_return.name, "item_code": scr.supplied_items[0].rm_item_code},
			pluck="stock_value_difference",
		)
		self.assertEqual(len(returned_rates), 2)
		self.assertEqual(returned_rates, {batch_no: consumed_rates[batch_no] for batch_no in returned_rates})
		self.assertEqual(
			sum(stock_value_difference),
			sum(-row.consumed_qty * consumed_rates[row.batch_no] for row in scr_return.supplied_items),
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_return_row_sends_back_a_changed_batch_at_its_consumed_rate(self):
		scr, scr_return = make_draft_return_of_two_batches(-4)
		consumed_rates = get_batch_rates(scr.name)
		row = scr_return.supplied_items[0]
		other_batch = next(batch_no for batch_no in consumed_rates if batch_no != row.batch_no)
		row.batch_no = other_batch
		scr_return.save()
		scr_return.submit()

		self.assertEqual(scr_return.supplied_items[0].rate, consumed_rates[other_batch])
		self.assertEqual(get_batch_rates(scr_return.name), {other_batch: consumed_rates[other_batch]})

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_return_does_not_rewrite_a_picked_bundle(self):
		_scr, scr_return = make_draft_return_of_two_batches(-4)
		row = scr_return.supplied_items[0]
		# as the serial and batch selector does
		bundle = make_serial_batch_bundle(
			{
				"item_code": row.rm_item_code,
				"warehouse": scr_return.supplier_warehouse,
				"qty": 4,
				"batches": frappe._dict({row.batch_no: 4}),
				"voucher_type": "Subcontracting Receipt",
				"do_not_submit": True,
			}
		).name
		row.update({"use_serial_batch_fields": 0, "batch_no": None, "serial_and_batch_bundle": bundle})
		scr_return.save()
		scr_return.supplied_items[0].consumed_qty = -3

		self.assertRaisesRegex(frappe.ValidationError, "does not match", scr_return.save)
		self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", bundle, "total_qty"), 4)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_return_sends_back_the_serial_nos_left_on_an_edited_row(self):
		scr_return = make_draft_return_of_serial_nos(-4)
		row = scr_return.supplied_items[0]
		serial_nos = row.serial_no.split("\n")[:3]
		row.update({"consumed_qty": -3, "serial_no": "\n".join(serial_nos)})
		scr_return.save()
		scr_return.submit()

		self.assertEqual(
			get_serial_numbers_from_bundle(scr_return.supplied_items[0].serial_and_batch_bundle),
			sorted(serial_nos),
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_return_sends_back_a_picked_bundle_at_its_consumed_batch_rate(self):
		scr, scr_return = make_draft_return_of_two_batches(-10)
		row = scr_return.supplied_items[0]
		batch_no, qty = row.batch_no, abs(row.consumed_qty)
		# as the serial and batch selector does: the bundle has no rate
		bundle = make_serial_batch_bundle(
			{
				"item_code": row.rm_item_code,
				"warehouse": scr_return.supplier_warehouse,
				"qty": qty,
				"batches": frappe._dict({batch_no: qty}),
				"voucher_type": "Subcontracting Receipt",
				"do_not_submit": True,
			}
		).name
		row.update({"use_serial_batch_fields": 0, "batch_no": None, "serial_and_batch_bundle": bundle})
		scr_return.save()
		scr_return.submit()

		row, consumed_rate = scr_return.supplied_items[0], get_batch_rates(scr.name)[batch_no]
		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_detail_no": row.name, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(row.rate, consumed_rate)
		self.assertEqual(stock_value_difference, qty * consumed_rate)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_return_sends_back_each_batch_of_a_mixed_rate_bundle_at_its_consumed_rate(self):
		scr, scr_return = make_draft_return_of_two_batches(-4)
		consumed_rates = get_batch_rates(scr.name)
		cheaper, dearer = sorted(consumed_rates, key=consumed_rates.get)
		row = scr_return.supplied_items[0]
		# as the serial and batch selector does: the bundle has no rate
		bundle = make_serial_batch_bundle(
			{
				"item_code": row.rm_item_code,
				"warehouse": scr_return.supplier_warehouse,
				"qty": 4,
				"batches": frappe._dict({cheaper: 1, dearer: 3}),
				"voucher_type": "Subcontracting Receipt",
				"do_not_submit": True,
			}
		).name
		row.update(
			{
				"consumed_qty": -4,
				"use_serial_batch_fields": 0,
				"batch_no": None,
				"serial_and_batch_bundle": bundle,
			}
		)
		scr_return.supplied_items = [row]
		scr_return.save()
		scr_return.submit()

		self.assertEqual(
			get_batch_rates(scr_return.name),
			{cheaper: consumed_rates[cheaper], dearer: consumed_rates[dearer]},
		)

	def test_repost_keeps_the_consumed_batch_rate_on_each_return_entry(self):
		scr, scr_return = make_draft_return_of_two_batches(-10)
		scr_return.submit()
		frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Item and Warehouse",
			item_code=scr_return.supplied_items[0].rm_item_code,
			warehouse=scr_return.supplier_warehouse,
			company=scr_return.company,
			posting_date=scr.posting_date,
			posting_time=scr.posting_time,
		).submit()

		incoming_rates = dict(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={
					"voucher_detail_no": ("in", [row.name for row in scr_return.supplied_items]),
					"is_cancelled": 0,
				},
				fields=["voucher_detail_no", "incoming_rate"],
				as_list=True,
			)
		)
		self.assertEqual(sorted(incoming_rates.values()), [100, 300])
		self.assertEqual(incoming_rates, {row.name: row.rate for row in scr_return.supplied_items})

	def test_standard_cost_raw_material_return_uses_current_standard_rate(self):
		from erpnext.stock.doctype.item_standard_cost.test_item_standard_cost import (
			create_item_standard_cost,
			create_standard_cost_item,
		)

		rm_item = create_standard_cost_item().name
		create_item_standard_cost(rm_item, rate=50, effective_date=add_days(today(), -1))
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item])
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 10,
					"rate": 50,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 6
		scr.save()
		scr.submit()
		create_item_standard_cost(rm_item, rate=80)

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-2)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": rm_item, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(scr_return.supplied_items[0].rate, 80)
		self.assertEqual(stock_value_difference, 2 * 80)

	def test_standard_cost_raw_material_return_after_full_consumption_uses_current_standard_rate(self):
		from erpnext.stock.doctype.item_standard_cost.test_item_standard_cost import (
			create_item_standard_cost,
			create_standard_cost_item,
		)

		rm_item = create_standard_cost_item().name
		create_item_standard_cost(rm_item, rate=50, effective_date=add_days(today(), -1))
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item])
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 10,
					"rate": 50,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()
		create_item_standard_cost(rm_item, rate=80)

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-2)

		self.assertEqual(scr_return.supplied_items[0].rate, 80)

	def test_standard_cost_serial_raw_material_return_uses_current_standard_rate(self):
		from erpnext.stock.doctype.item_standard_cost.test_item_standard_cost import (
			create_item_standard_cost,
			create_standard_cost_item,
		)

		rm_item = create_standard_cost_item(
			has_serial_no=1, serial_no_series="SCRS-.#####", use_serial_no_wise_valuation=1
		).name
		create_item_standard_cost(rm_item, rate=50, effective_date=add_days(today(), -1))
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item])
		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 10,
					"rate": 50,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()
		create_item_standard_cost(rm_item, rate=80)

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-2)

		self.assertEqual(scr_return.supplied_items[0].rate, 80)

	def test_subcontracting_receipt_over_return(self):
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr1 = make_subcontracting_receipt(sco.name)
		scr1.save()
		scr1.submit()

		args = frappe._dict(scr_name=scr1.name, qty=-15)
		self.assertRaises(StockOverReturnError, make_return_subcontracting_receipt, **args)

	def test_return_is_capped_by_the_accepted_and_rejected_qty(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = create_warehouse("_Test SCR Over Return Rejected Warehouse")
		scr.save()
		scr.submit()

		def make_accepted_return(qty):
			scr_return = make_return_doc("Subcontracting Receipt", scr.name)
			scr_return.supplier_warehouse = "_Test Warehouse 1 - _TC"
			scr_return.items[0].qty = qty
			return scr_return

		make_accepted_return(-3).submit()
		self.assertRaises(StockOverReturnError, make_accepted_return(-1).save)

		rejected_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		over_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		rejected_return.submit()

		over_return.items[0].qty = -2
		self.assertRaises(StockOverReturnError, over_return.save)

	def test_rejected_return_is_capped_by_the_returned_qty(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = create_warehouse("_Test SCR Over Return Rejected Warehouse")
		scr.save()
		scr.submit()

		# process loss lowers the received qty, but not the qty taken out of the rejected warehouse
		over_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		over_return.items[0].qty = -3
		over_return.items[0].process_loss_qty = 1
		self.assertRaises(StockOverReturnError, over_return.save)

	def test_subcontracting_receipt_no_gl_entry(self):
		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 0)
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - _TC",
				"description": "Test Additional Costs",
				"amount": 100,
			},
		)
		scr.save()
		scr.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Subcontracting Receipt",
				"voucher_no": scr.name,
				"item_code": "Subcontracted Item SA7",
				"warehouse": "_Test Warehouse - _TC",
			},
			"stock_value_difference",
		)

		# Service Cost(100 * 10) + Raw Materials Cost(100 * 10) + Additional Costs(10 * 10) = 2100
		self.assertEqual(stock_value_difference, 2100)
		self.assertFalse(get_gl_entries("Subcontracting Receipt", scr.name))
		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 1)

	def test_subcontracting_receipt_gl_entry(self):
		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 0)
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		additional_costs_expense_account = "Expenses Included In Valuation - TCP1"
		scr.append(
			"additional_costs",
			{
				"expense_account": additional_costs_expense_account,
				"description": "Test Additional Costs",
				"amount": 100,
				"base_amount": 100,
			},
		)
		scr.save()
		scr.submit()

		self.assertEqual(cint(erpnext.is_perpetual_inventory_enabled(scr.company)), 1)

		gl_entries = get_gl_entries("Subcontracting Receipt", scr.name)
		self.assertTrue(gl_entries)

		fg_warehouse_ac = get_inventory_account(scr.company, scr.items[0].warehouse)
		expense_account = scr.items[0].expense_account
		expected_values = {
			fg_warehouse_ac: [2100.0, 1000],
			expense_account: [1100, 2100],
			additional_costs_expense_account: [0.0, 100.0],
		}

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account][0], gle.debit)
			self.assertEqual(expected_values[gle.account][1], gle.credit)

		scr.reload()
		scr.cancel()
		self.assertTrue(get_gl_entries("Subcontracting Receipt", scr.name))
		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 1)

	def test_return_takes_back_additional_costs(self):
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		additional_costs_account = "Expenses Included In Valuation - TCP1"
		scr = make_subcontracting_receipt(sco.name)
		scr.append(
			"additional_costs",
			{
				"expense_account": additional_costs_account,
				"description": "Test Additional Costs",
				"amount": 100,
				"base_amount": 100,
			},
		)
		scr.save()
		scr.submit()

		scr_return = make_return_subcontracting_receipt(
			scr_name=scr.name, qty=-4, supplier_warehouse=scr.supplier_warehouse
		)

		additional_costs = sum(
			gle.debit - gle.credit
			for gle in get_gl_entries("Subcontracting Receipt", scr_return.name)
			if gle.account == additional_costs_account
		)
		self.assertEqual(additional_costs, 40)

	def test_return_takes_back_additional_costs_of_rows_with_rejected_qty(self):
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		additional_costs_account = "Expenses Included In Valuation - TCP1"
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.append(
			"additional_costs",
			{
				"expense_account": additional_costs_account,
				"description": "Test Additional Costs",
				"amount": 100,
				"base_amount": 100,
			},
		)
		scr.save()
		scr.submit()

		scr_return = make_return_subcontracting_receipt(
			scr_name=scr.name, qty=-8, supplier_warehouse=scr.supplier_warehouse
		)

		additional_costs = sum(
			gle.debit - gle.credit
			for gle in get_gl_entries("Subcontracting Receipt", scr_return.name)
			if gle.account == additional_costs_account
		)
		self.assertEqual(additional_costs, 100)

	def test_return_takes_back_additional_costs_allocated_by_amount(self):
		service_items = [
			{
				"warehouse": "Stores - TCP1",
				"item_code": service_item,
				"qty": 5,
				"rate": rate,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			}
			for service_item, fg_item, rate in (
				("Subcontracted Service Item 7", "Subcontracted Item SA7", 100),
				("Subcontracted Service Item 1", "Subcontracted Item SA4", 300),
			)
		]
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=service_items,
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		additional_costs_account = "Expenses Included In Valuation - TCP1"
		scr = make_subcontracting_receipt(sco.name)
		scr.distribute_additional_costs_based_on = "Amount"
		scr.append(
			"additional_costs",
			{
				"expense_account": additional_costs_account,
				"description": "Test Additional Costs",
				"amount": 100,
				"base_amount": 100,
			},
		)
		scr.save()
		scr.submit()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items = scr_return.items[:1]
		scr_return.save()
		scr_return.submit()

		additional_costs = sum(
			gle.debit - gle.credit
			for gle in get_gl_entries("Subcontracting Receipt", scr_return.name)
			if gle.account == additional_costs_account
		)
		self.assertEqual(additional_costs, flt(scr.items[0].additional_cost_per_qty * 5, 2))

	def test_rejected_only_row_posts_raw_material_gl_entry(self):
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 0
		scr.items[0].rejected_qty = 10
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.save()
		scr.submit()

		consumed_value = sum(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": scr.name, "warehouse": scr.supplier_warehouse},
				pluck="stock_value_difference",
			)
		)
		supplier_warehouse_account = get_inventory_account(scr.company, scr.supplier_warehouse)
		gl_value = sum(
			gle.debit - gle.credit
			for gle in get_gl_entries("Subcontracting Receipt", scr.name)
			if gle.account == supplier_warehouse_account
		)

		self.assertEqual(consumed_value, -1000)
		self.assertEqual(gl_value, consumed_value)

	def test_landed_cost_voucher_gets_only_the_finished_goods_of_a_receipt(self):
		from erpnext.stock.doctype.landed_cost_voucher.landed_cost_voucher import get_pr_items

		scr = make_receipt_with_scrap(co_product_allocation=20)

		items = get_pr_items(
			frappe._dict(receipt_document_type="Subcontracting Receipt", receipt_document=scr.name)
		)
		self.assertEqual([row.name for row in items], [scr.items[0].name])

	def test_additional_and_landed_costs_with_rejected_qty(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)

		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - TCP1",
				"description": "Test Additional Costs",
				"amount": 100,
				"base_amount": 100,
			},
		)
		scr.save()
		scr.submit()

		sle_filters = {"voucher_no": scr.name, "warehouse": "Stores - TCP1", "is_cancelled": 0}
		self.assertEqual(
			frappe.db.get_value("Stock Ledger Entry", sle_filters, "stock_value_difference"), 2100
		)

		make_landed_cost_voucher(
			company=scr.company,
			receipt_document_type="Subcontracting Receipt",
			receipt_document=scr.name,
			charges=100,
			distribute_charges_based_on="Qty",
			expense_account="Expenses Included In Valuation - TCP1",
		)
		self.assertEqual(
			frappe.db.get_value("Stock Ledger Entry", sle_filters, "stock_value_difference"), 2200
		)

	def test_additional_costs_without_accepted_qty(self):
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 0
		scr.items[0].rejected_qty = 10
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - TCP1",
				"description": "Test Additional Costs",
				"amount": 100,
				"base_amount": 100,
			},
		)
		scr.save()
		scr.submit()

		expense = sum(
			gle.debit - gle.credit
			for gle in get_gl_entries("Subcontracting Receipt", scr.name)
			if gle.account == scr.items[0].expense_account
		)
		self.assertEqual(expense, 1100)

	def test_additional_cost_without_base_amount(self):
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - TCP1",
				"description": "Test Additional Costs",
				"amount": 100,
			},
		)
		scr.save()
		scr.submit()

		self.assertEqual(scr.additional_costs[0].base_amount, 100)
		self.assertEqual(
			sum(
				gle.credit
				for gle in get_gl_entries("Subcontracting Receipt", scr.name)
				if gle.account == "Expenses Included In Valuation - TCP1"
			),
			100,
		)

	def test_ledger_preview(self):
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.save()

		gl_columns, gl_data = get_accounting_ledger_preview(
			scr, frappe._dict(company=scr.company, include_dimensions=1)
		)
		scr.reload()
		sl_columns, sl_data = get_stock_ledger_preview(scr, frappe._dict(company=scr.company))

		self.assertTrue(gl_columns)
		self.assertTrue(gl_data)
		self.assertTrue(sl_columns)
		self.assertTrue(sl_data)
		self.assertFalse(frappe.db.exists("GL Entry", {"voucher_type": scr.doctype, "voucher_no": scr.name}))
		self.assertFalse(
			frappe.db.exists("Stock Ledger Entry", {"voucher_type": scr.doctype, "voucher_no": scr.name})
		)

	def make_receipt_with_taxed_freight(self, cost_centers, freight_rows=1):
		"""Subcontracting Receipt of one order per cost center, each with freight and a tax on the first row."""
		set_backflush_based_on("BOM")
		orders = [get_subcontracting_order() for _ in cost_centers]
		for idx, (sco, cost_center) in enumerate(zip(orders, cost_centers, strict=True)):
			freights = [
				{
					"idx": row + 1,
					"charge_type": "Actual",
					"account_head": "_Test Account Shipping Charges - _TC",
					"description": f"Freight {idx}",
					"tax_amount": 10 ** (row + 1) * (idx + 1),
				}
				for row in range(freight_rows)
			]
			for charge in (
				*freights,
				{
					"idx": freight_rows + 1,
					"charge_type": "On Previous Row Amount",
					"row_id": "1",
					"rate": 10,
					"account_head": "_Test Account Excise Duty - _TC",
					"description": f"Freight Tax {idx}",
				},
			):
				frappe.get_doc(
					{
						"doctype": "Purchase Taxes and Charges",
						"parent": sco.purchase_order,
						"parenttype": "Purchase Order",
						"parentfield": "taxes",
						"category": "Total",
						"add_deduct_tax": "Add",
						"cost_center": cost_center,
						**charge,
					}
				).db_insert()
			rm_items = get_rm_items(sco.supplied_items)
			itemwise_details = make_stock_in_entry(rm_items=rm_items)
			make_stock_transfer_entry(
				sco_no=sco.name,
				rm_items=rm_items,
				itemwise_details=copy.deepcopy(itemwise_details),
			)

		scr = None
		for sco in orders:
			scr = make_subcontracting_receipt(sco.name, scr)

		return scr

	def test_purchase_receipt_keeps_charges_of_every_order(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"])
		scr.submit()

		pr = make_purchase_receipt(scr.name)
		self.assertEqual(
			[(t.description, t.tax_amount) for t in pr.taxes], [("Freight 0", 30), ("Freight Tax 0", 3)]
		)

	def test_purchase_receipt_merges_repeated_charges_by_position(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"], freight_rows=2)
		scr.submit()

		pr = make_purchase_receipt(scr.name)
		self.assertEqual(
			[t.tax_amount for t in pr.taxes],
			[30, 300, 3],
		)

	def test_next_purchase_receipt_takes_only_the_charges_left(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		# the orders have a freight of 10 and 20, and the first receipt leaves the second order out
		for first_freight, next_charges in ((10, [20, 2]), (30, [0, 0])):
			with self.subTest(first_freight=first_freight):
				scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"])
				scr.submit()

				pr = make_purchase_receipt(scr.name)
				self.assertEqual(pr.taxes[0].tax_amount, 30)
				pr.remove(pr.items[1])
				pr.taxes[0].tax_amount = first_freight
				pr.submit()

				next_pr = make_purchase_receipt(scr.name)
				self.assertEqual([t.tax_amount for t in next_pr.taxes], next_charges)

	def test_next_purchase_receipt_keeps_repeated_charges_on_their_rows(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		# the freight rows of 30 and 300 are on one account, with a tax of 10% on the first
		for first_charges, next_charges in (((18, 180), [12, 120, 1.2]), ((0, 300), [30, 0, 3])):
			with self.subTest(first_charges=first_charges):
				scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"], freight_rows=2)
				scr.submit()

				pr = make_purchase_receipt(scr.name)
				for item in pr.items:
					item.update({"qty": 1, "received_qty": 1})
				pr.taxes[0].tax_amount, pr.taxes[1].tax_amount = first_charges
				pr.submit()

				next_pr = make_purchase_receipt(scr.name)
				self.assertEqual([t.tax_amount for t in next_pr.taxes], next_charges)

	def test_next_purchase_receipt_takes_only_the_charge_that_a_return_refunds(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"], freight_rows=2)
		scr.submit()
		for item in scr.items:
			second_charge = {"parent": item.purchase_order, "idx": 2}
			frappe.db.set_value("Purchase Taxes and Charges", second_charge, "description", "Handling")
		pr = make_purchase_receipt(scr.name)
		pr.submit()

		# only the handling of 300 is refunded
		purchase_return = make_purchase_return(pr.name)
		for item in purchase_return.items:
			item.update({"qty": -1, "received_qty": -1})
		purchase_return.taxes = [purchase_return.taxes[1]]
		purchase_return.submit()
		self.assertEqual([t.tax_amount for t in make_purchase_receipt(scr.name).taxes], [0, 300, 0])

	def test_next_purchase_receipt_keeps_charges_of_orders_with_other_rows(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		# rows of 30 and 300, with a tax of 10% on the first; each order is for 10
		for second_order, first_order_qty, second_charge, keeps_first_row, next_charges in (
			(("Packing", "Freight"), 10, 100, True, [0, 200, 0]),
			(("Handling", "Freight"), 5, 300, False, [30, 0, 3]),
		):
			with self.subTest(second_order=second_order):
				scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"], freight_rows=2)
				scr.submit()
				for item, charges in zip(scr.items, (("Freight", "Handling"), second_order), strict=True):
					for idx, description in enumerate(charges, 1):
						charge = {"parent": item.purchase_order, "idx": idx}
						frappe.db.set_value("Purchase Taxes and Charges", charge, "description", description)

				pr = make_purchase_receipt(scr.name)
				for item, qty in zip(pr.items, (first_order_qty, 5), strict=True):
					item.update({"qty": qty, "received_qty": qty})
				pr.taxes[1].tax_amount = second_charge
				if not keeps_first_row:
					pr.taxes = [pr.taxes[1]]
				pr.submit()

				next_pr = make_purchase_receipt(scr.name)
				self.assertEqual([t.tax_amount for t in next_pr.taxes], next_charges)

	def test_next_purchase_receipt_keeps_charges_after_rows_are_moved_by_hand(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		# rows of 30 and 300, with a tax of 10% on the first; the first receipt takes only the 300
		for removes_first_order in (False, True):
			with self.subTest(removes_first_order=removes_first_order):
				scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"], freight_rows=2)
				scr.submit()

				pr = make_purchase_receipt(scr.name)
				for item in pr.items:
					item.update({"qty": 5, "received_qty": 5})
				first_charge, second_charge, tax = pr.taxes
				if removes_first_order:
					pr.items = [pr.items[1]]
					pr.taxes = [second_charge]
				else:
					first_charge.tax_amount = 0
					tax.row_id = 2
					pr.taxes = [second_charge, first_charge, tax]
				for idx, row in enumerate(pr.taxes, 1):
					row.idx = idx
				pr.submit()

				next_pr = make_purchase_receipt(scr.name)
				self.assertEqual([t.tax_amount for t in next_pr.taxes], [30, 0, 3])

	def test_next_purchase_receipt_keeps_charges_of_orders_that_did_not_merge(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = self.make_receipt_with_taxed_freight(["Main - _TC"] * 3)
		orders = [item.purchase_order for item in scr.items]
		frappe.db.delete(
			"Purchase Taxes and Charges",
			{"parent": ["in", orders], "charge_type": "On Previous Row Amount"},
		)
		# the first order has another account, so the other two keep their own rows
		first_order_charge = {"parent": orders[0], "charge_type": "Actual"}
		frappe.db.set_value(
			"Purchase Taxes and Charges",
			first_order_charge,
			"account_head",
			"_Test Account Excise Duty - _TC",
		)
		scr.submit()

		pr = make_purchase_receipt(scr.name)
		self.assertEqual([t.tax_amount for t in pr.taxes], [10, 20, 30])
		for item in pr.items:
			item.update({"qty": 5, "received_qty": 5})
		pr.taxes[1].tax_amount = 0
		pr.submit()

		self.assertEqual([t.tax_amount for t in make_purchase_receipt(scr.name).taxes], [0, 20, 0])

	def test_next_purchase_receipt_keeps_charge_whose_account_was_changed(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"], freight_rows=2)
		scr.submit()

		pr = make_purchase_receipt(scr.name)
		for item in pr.items:
			item.update({"qty": 5, "received_qty": 5})
		pr.taxes = pr.taxes[:2]
		pr.taxes[0].account_head = "_Test Account Excise Duty - _TC"
		pr.taxes[1].tax_amount = 30
		pr.submit()

		self.assertEqual([t.tax_amount for t in make_purchase_receipt(scr.name).taxes], [0, 270, 0])

	def test_next_purchase_receipt_keeps_the_charge_of_the_order_left_out(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		# freight of 10 and 20 on one row
		scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"])
		scr.submit()

		pr = make_purchase_receipt(scr.name)
		pr.items = [pr.items[1]]
		pr.taxes[0].tax_amount = 20
		pr.submit()

		self.assertEqual([t.tax_amount for t in make_purchase_receipt(scr.name).taxes], [10, 1])

	def test_next_purchase_receipt_after_a_refund_added_by_hand(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"])
		scr.submit()

		pr = make_purchase_receipt(scr.name)
		for item in pr.items:
			item.update({"qty": 5, "received_qty": 5})
		pr.taxes[0].tax_amount = 18
		pr.submit()

		purchase_return = make_purchase_return(pr.name)
		for item in purchase_return.items:
			item.update({"qty": -1, "received_qty": -1})
		purchase_return.taxes = [purchase_return.taxes[0]]
		purchase_return.taxes[0].update({"tax_amount": -18, "purchase_order_charges": None})
		purchase_return.submit()

		self.assertEqual([t.tax_amount for t in make_purchase_receipt(scr.name).taxes], [30, 3])

	def test_purchase_receipts_share_the_charge_of_a_tax_template(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"])
		orders = [item.purchase_order for item in scr.items]
		# the first order has a template without its rows, the second one only freight
		frappe.db.delete("Purchase Taxes and Charges", {"parent": orders[0]})
		frappe.db.delete("Purchase Taxes and Charges", {"parent": orders[1], "charge_type": ["!=", "Actual"]})
		template = frappe.get_doc(
			{
				"doctype": "Purchase Taxes and Charges Template",
				"title": "_Test Fixed Freight",
				"company": "_Test Company",
				"taxes": [
					{
						"category": "Total",
						"add_deduct_tax": "Add",
						"charge_type": "Actual",
						"account_head": "_Test Account Shipping Charges - _TC",
						"cost_center": "Main - _TC",
						"description": "Freight",
						"tax_amount": 10,
						"purchase_order_charges": "row-of-another-order",
					}
				],
			}
		).insert()
		frappe.db.set_value("Purchase Order", orders[0], "taxes_and_charges", template.name)
		scr.submit()

		pr = make_purchase_receipt(scr.name)
		self.assertEqual([t.tax_amount for t in pr.taxes], [30])
		for item in pr.items:
			item.update({"qty": 5, "received_qty": 5})
		pr.taxes[0].tax_amount = 24
		pr.submit()

		self.assertEqual([t.tax_amount for t in make_purchase_receipt(scr.name).taxes], [6])

	def test_receipt_refuses_orders_whose_taxed_freight_cannot_merge(self):
		scr = self.make_receipt_with_taxed_freight(["Main - _TC", "_Test Cost Center - _TC"])

		self.assertRaisesRegex(frappe.ValidationError, "Make one Subcontracting Receipt for each", scr.save)

	def make_receipt_of_two_orders(
		self, taxes=None, discounts=None, cost_centers=("Main - _TC", "Main - _TC"), currencies=None
	):
		"""Subcontracting Receipt of two orders; taxes and discounts are keyed by the order's position."""
		set_backflush_based_on("BOM")
		orders = [get_subcontracting_order(), get_subcontracting_order()]
		for idx, sco in enumerate(orders):
			for tax_idx, rate in enumerate((taxes or {}).get(idx, []), 1):
				frappe.get_doc(
					{
						"doctype": "Purchase Taxes and Charges",
						"parent": sco.purchase_order,
						"parenttype": "Purchase Order",
						"parentfield": "taxes",
						"idx": tax_idx,
						"category": "Total",
						"add_deduct_tax": "Add",
						"charge_type": "On Net Total",
						"account_head": "_Test Account Excise Duty - _TC",
						"cost_center": cost_centers[idx],
						"description": f"Excise {rate}",
						"rate": rate,
					}
				).db_insert()
			if currency := (currencies or {}).get(idx):
				frappe.db.set_value("Purchase Order", sco.purchase_order, "currency", currency)
			if discount := (discounts or {}).get(idx):
				frappe.db.set_value(
					"Purchase Order",
					sco.purchase_order,
					{"apply_discount_on": "Net Total", "additional_discount_percentage": discount},
				)
			rm_items = get_rm_items(sco.supplied_items)
			itemwise_details = make_stock_in_entry(rm_items=rm_items)
			make_stock_transfer_entry(
				sco_no=sco.name,
				rm_items=rm_items,
				itemwise_details=copy.deepcopy(itemwise_details),
			)

		scr = make_subcontracting_receipt(orders[0].name)
		return make_subcontracting_receipt(orders[1].name, scr)

	def test_receipt_refuses_orders_with_different_taxes(self):
		scr = self.make_receipt_of_two_orders(taxes={1: [10]})

		self.assertRaisesRegex(frappe.ValidationError, "Make one Subcontracting Receipt for each", scr.save)

	def test_receipt_refuses_orders_with_different_discounts(self):
		scr = self.make_receipt_of_two_orders(discounts={0: 10})

		self.assertRaisesRegex(frappe.ValidationError, "Make one Subcontracting Receipt for each", scr.save)

	def test_receipt_refuses_orders_with_taxes_in_different_cost_centers(self):
		scr = self.make_receipt_of_two_orders(
			taxes={0: [10], 1: [10]}, cost_centers=("Main - _TC", "_Test Cost Center - _TC")
		)

		self.assertRaisesRegex(frappe.ValidationError, "Make one Subcontracting Receipt for each", scr.save)

	def test_receipt_refuses_orders_in_different_currencies(self):
		scr = self.make_receipt_of_two_orders(currencies={1: "USD"})

		self.assertRaisesRegex(frappe.ValidationError, "Make one Subcontracting Receipt for each", scr.save)

	def test_purchase_receipt_combines_orders_with_the_same_tax(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = self.make_receipt_of_two_orders(taxes={0: [10], 1: [10]})
		scr.submit()

		pr = make_purchase_receipt(scr.name)
		self.assertEqual(len({item.purchase_order for item in pr.items}), 2)
		self.assertEqual([tax.description for tax in pr.taxes], ["Excise 10"])

	def test_subcontracting_receipt_gl_entry_with_different_rm_expense_accounts(self):
		service_items = [
			{
				"warehouse": "Stores - TCP1",
				"item_code": "Subcontracted Service Item 7",
				"qty": 10,
				"rate": 100,
				"fg_item": "Subcontracted Item SA4",
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=service_items,
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.supplied_items[1].expense_account = "_Test Write Off - TCP1"
		scr.save()
		scr.submit()

		for item in scr.supplied_items:
			self.assertTrue(item.expense_account)

		gl_entries = get_gl_entries("Subcontracting Receipt", scr.name)
		self.assertTrue(gl_entries)

		fg_warehouse_ac = get_inventory_account(scr.company, scr.items[0].warehouse)
		expense_account = scr.items[0].expense_account
		expected_values = {
			fg_warehouse_ac: [4000, 3000],
			expense_account: [2000, 4000],
			"_Test Write Off - TCP1": [1000, 0],
		}

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account][0], gle.debit)
			self.assertEqual(expected_values[gle.account][1], gle.credit)

	def test_subcontracting_receipt_for_service_expense_account(self):
		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)

		for item in scr.items:
			self.assertEqual(item.service_expense_account, service_expense_account)

		gl_entries = get_gl_entries("Subcontracting Receipt", scr.name)
		self.assertTrue(gl_entries)

		fg_warehouse_ac = get_inventory_account(scr.company, scr.items[0].warehouse)
		expense_account = scr.items[0].expense_account
		expected_values = {
			fg_warehouse_ac: [2000, 1000],
			expense_account: [1000, 1000],
			service_expense_account: [0, 1000],
		}

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account][0], gle.debit)
			self.assertEqual(expected_values[gle.account][1], gle.credit)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_service_invoice_rate_revalues_finished_goods(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		pr = make_purchase_receipt(scr.name)
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate = 120
		pi.submit()

		self.assertEqual(get_receipt_stock_value(scr), 2200)
		self.assertEqual(get_account_balance(service_expense_account, [scr.name, pi.name]), 0)

		pi.reload()
		pi.cancel()
		self.assertEqual(get_receipt_stock_value(scr), 2000)
		self.assertEqual(get_account_balance(service_expense_account, [scr.name, pi.name]), -1000)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_cancelled_service_receipt_drops_invoice_rate_from_finished_goods(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		pr = make_purchase_receipt(scr.name)
		pr.submit()
		pi = make_purchase_invoice(scr.items[0].purchase_order)
		pi.items[0].rate = 120
		pi.submit()
		self.assertEqual(get_receipt_stock_value(scr), 2200)

		pr.reload()
		pr.cancel()
		self.assertEqual(get_receipt_stock_value(scr), 2000)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_service_invoice_rate_split_over_rows_adds_up(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		for rate, invoice_rate in ((300, 300.01), (100.01, 100.02)):
			with self.subTest(rate=rate):
				scr = make_service_receipt(
					"Subcontracted Service Item 10",
					"Subcontracted Item SA10",
					1,
					rate,
					3,
					rows=[{"qty": 1}] * 3,
				)
				pr = make_purchase_receipt(scr.name)
				pr.submit()
				pi = make_purchase_invoice(pr.name)
				pi.items[0].rate = invoice_rate
				pi.submit()

				self.assertEqual(get_account_balance(service_expense_account, [scr.name, pi.name]), 0)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_rejected_row_takes_no_share_of_service_invoice_rate(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		# 1 of 5 finished goods is a fraction of the service unit
		uom = frappe.get_doc("UOM", frappe.db.get_value("Item", "Subcontracted Service Item 10", "stock_uom"))
		uom.must_be_whole_number = 0
		uom.save()
		self.addCleanup(frappe.clear_document_cache, "UOM", uom.name)
		rejected_row = {"qty": 0, "rejected_qty": 1, "rejected_warehouse": "Finished Goods - TCP1"}
		scr = make_service_receipt(
			"Subcontracted Service Item 10",
			"Subcontracted Item SA10",
			1,
			166.67,
			5,
			rows=[rejected_row, {"qty": 1}],
		)
		pr = make_purchase_receipt(scr.name)
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate = 166.70
		pi.submit()

		self.assertEqual(get_account_balance(service_expense_account, [scr.name, pi.name]), 0)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"allow_multiple_items": 1,
		},
	)
	def test_service_invoice_rate_adds_up_over_split_service_receipt_rows(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		pr = make_purchase_receipt(scr.name)
		pr.items[0].qty = 6
		pr.append("items", {**pr.items[0].as_dict(), "name": None, "idx": None, "qty": 4})
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		for item in pi.items:
			item.rate = 120
		pi.submit()

		self.assertEqual(get_receipt_stock_value(scr), 2200)
		self.assertEqual(get_account_balance(service_expense_account, [scr.name, pi.name]), 0)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"allow_multiple_items": 1,
		},
	)
	def test_service_invoice_rates_that_cancel_out_add_up(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		# half of the service unit on each Purchase Receipt row
		uom = frappe.get_doc("UOM", frappe.db.get_value("Item", "Subcontracted Service Item 10", "stock_uom"))
		uom.must_be_whole_number = 0
		uom.save()
		self.addCleanup(frappe.clear_document_cache, "UOM", uom.name)
		scr = make_service_receipt(
			"Subcontracted Service Item 10", "Subcontracted Item SA10", 1, 100, 3, rows=[{"qty": 1}] * 3
		)
		pr = make_purchase_receipt(scr.name)
		pr.items[0].qty = 0.5
		pr.append("items", {**pr.items[0].as_dict(), "name": None, "idx": None})
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate, pi.items[1].rate = 110, 90
		pi.submit()

		self.assertEqual(get_account_balance(service_expense_account, [scr.name, pi.name]), 0)

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-1)
		self.assertEqual(get_account_balance(service_expense_account, [scr.name, scr_return.name]), 0)

	def test_service_cost_split_over_finished_goods_is_credited_in_full(self):
		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 1, 100, 6)

		service_credit = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": scr.name, "account": service_expense_account, "is_cancelled": 0},
			pluck="credit",
		)
		self.assertEqual(service_credit, [100])

	def test_service_cost_of_rejected_and_lost_qty_is_credited_to_the_service_account(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		rejected_warehouse = create_warehouse(
			"_Test Rejected Warehouse", company="_Test Company with perpetual inventory"
		)
		for fg_row_values in (
			{"qty": 8, "rejected_qty": 2, "rejected_warehouse": rejected_warehouse},
			{"qty": 9, "process_loss_qty": 1},
		):
			scr = make_service_receipt(
				"Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10, fg_row_values
			)
			scr_return = make_return_doc("Subcontracting Receipt", scr.name)
			scr_return.submit()

			for voucher_no, side in ((scr.name, "credit"), (scr_return.name, "debit")):
				service_amount = frappe.get_all(
					"GL Entry",
					filters={"voucher_no": voucher_no, "account": service_expense_account, "is_cancelled": 0},
					pluck=side,
				)
				self.assertEqual(service_amount, [1000])

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_subcontracting_receipt_with_zero_service_cost(self):
		warehouse = "Stores - TCP1"
		service_items = [
			{
				"warehouse": warehouse,
				"item_code": "Subcontracted Service Item 6",
				"qty": 10,
				"rate": 0,
				"fg_item": "Subcontracted Item SA7",
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse=warehouse,
			supplier_warehouse="Work In Progress - TCP1",
			service_items=service_items,
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()

		gl_entries = get_gl_entries("Subcontracting Receipt", scr.name)
		self.assertTrue(gl_entries)

		fg_warehouse_ac = get_inventory_account(scr.company, scr.items[0].warehouse)
		expense_account = scr.items[0].expense_account
		expected_values = {
			fg_warehouse_ac: [1000, 1000],
			expense_account: [1000, 1000],
		}

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account][0], gle.debit)
			self.assertEqual(expected_values[gle.account][1], gle.credit)

	def test_supplied_items_consumed_qty(self):
		# Set Backflush Based On as "Material Transferred for Subcontracting" to transfer RM's more than the required qty
		set_backflush_based_on("Material Transferred for Subcontract")

		# Create Material Receipt for RM's
		make_stock_entry(item_code="_Test Item", qty=100, target="_Test Warehouse 1 - _TC", basic_rate=100)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			qty=100,
			target="_Test Warehouse 1 - _TC",
			basic_rate=100,
		)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 100,
				"fg_item": "_Test FG Item",
				"fg_item_qty": 10,
			},
		]

		# Create Subcontracting Order
		sco = get_subcontracting_order(service_items=service_items)

		# Transfer RM's
		rm_items = get_rm_items(sco.supplied_items)
		rm_items[0]["qty"] = 20  # Extra 10 Qty
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		# Create Subcontracting Receipt
		scr = make_subcontracting_receipt(sco.name)
		scr.rejected_warehouse = "_Test Warehouse 1 - _TC"

		scr.items[0].qty = 5  # Accepted Qty
		scr.items[0].rejected_qty = 3
		scr.save()

		# consumed_qty should be (received_qty * (transfered_qty / qty)) = (8 * (20 / 10)) = 16
		self.assertEqual(scr.supplied_items[0].consumed_qty, 16)

		# Set Backflush Based On as "BOM"
		set_backflush_based_on("BOM")

		scr.items[0].qty = 6  # Accepted Qty
		scr.items[0].rejected_qty = 4
		scr.set_missing_values()
		scr.save()

		# consumed_qty should be (accepted_qty * qty_consumed_per_unit) = (6 * 1) = 6
		self.assertEqual(scr.supplied_items[0].consumed_qty, 10)

		# Do not transfer materials to the supplier warehouse and check whether system allows to consumed directly from the supplier's warehouse
		sco = get_subcontracting_order(service_items=service_items)

		# Transfer RM's
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items, warehouse="_Test Warehouse 1 - _TC")

		# Create Subcontracting Receipt
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()
		self.assertEqual(scr.docstatus, 1)

		for item in scr.supplied_items:
			self.assertFalse(item.available_qty_for_consumption)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": True})
	def test_supplied_items_consumed_qty_for_similar_finished_goods(self):
		"""
		Test that supplied raw material consumption is calculated correctly
		when multiple subcontracted service items use the same finished good
		but different BOMs.
		"""

		from erpnext.controllers.subcontracting_controller import (
			make_rm_stock_entry as make_subcontract_transfer_entry,
		)
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		# Configuration: Backflush based on subcontract material transfer
		set_backflush_based_on("Material Transferred for Subcontract")

		# Create Raw Materials
		raw_material_1 = make_item("_RM Item 1", properties={"is_stock_item": 1}).name

		raw_material_2 = make_item("_RM Item 2", properties={"is_stock_item": 1}).name

		# Create Subcontracted Finished Good
		finished_good = make_item("_Finished Good Item", properties={"is_stock_item": 1})
		finished_good.is_sub_contracted_item = 1
		finished_good.save()

		# Receive Raw Materials into Warehouse
		for raw_material in (raw_material_1, raw_material_2):
			make_stock_entry(
				item_code=raw_material,
				qty=10,
				target="_Test Warehouse - _TC",
				basic_rate=100,
			)

		# Create BOMs for the same Finished Good with different RMs
		bom_rm_1 = make_bom(
			item=finished_good.name,
			quantity=1,
			raw_materials=[raw_material_1],
		).name

		_bom_rm_2 = make_bom(
			item=finished_good.name,
			quantity=1,
			raw_materials=[raw_material_2],
		).name

		# Define Subcontracted Service Items
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": finished_good.name,
				"fg_item_qty": 10,
			},
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 150,
				"fg_item": finished_good.name,
				"fg_item_qty": 10,
			},
		]

		# Create Subcontracting Order
		subcontracting_order = get_subcontracting_order(
			service_items=service_items,
			do_not_save=True,
		)

		# Assign BOM only to the first service item
		subcontracting_order.items[0].bom = bom_rm_1
		subcontracting_order.save()
		subcontracting_order.submit()

		# Prepare Raw Material Transfer Items
		raw_material_transfer_items = []
		for supplied_item in subcontracting_order.supplied_items:
			raw_material_transfer_items.append(
				{
					"item_code": supplied_item.main_item_code,
					"rm_item_code": supplied_item.rm_item_code,
					"qty": supplied_item.required_qty,
					"warehouse": "_Test Warehouse - _TC",
					"stock_uom": "Nos",
				}
			)

		# Transfer Raw Materials to Subcontractor Warehouse
		stock_entry = frappe.get_doc(
			make_subcontract_transfer_entry(
				subcontracting_order.name,
				raw_material_transfer_items,
			)
		)
		stock_entry.to_warehouse = "_Test Warehouse 1 - _TC"
		stock_entry.save()
		stock_entry.submit()

		# Create Subcontracting Receipt
		subcontracting_receipt = make_subcontracting_receipt(subcontracting_order.name)
		subcontracting_receipt.save()

		# Check consumed_qty for each supplied item
		self.assertEqual(len(subcontracting_receipt.supplied_items), 2)
		self.assertEqual(subcontracting_receipt.supplied_items[0].consumed_qty, 10)
		self.assertEqual(subcontracting_receipt.supplied_items[1].consumed_qty, 10)

	def test_repost_revalues_the_secondary_items_with_the_finished_good(self):
		scr = make_receipt_with_scrap(co_product_allocation=20)
		create_stock_reconciliation(
			item_code=scr.supplied_items[0].rm_item_code,
			warehouse=scr.supplier_warehouse,
			qty=100,
			rate=50,
			posting_date=add_days(today(), -1),
		)

		scr.load_from_db()
		consumed = sum(row.amount for row in scr.supplied_items)
		self.assertNotEqual(consumed, 200)

		fg, scrap, co_product = scr.items
		self.assertEqual(scrap.amount, 20)
		self.assertAlmostEqual(co_product.amount, (consumed + 200 - 20) * 0.2)
		self.assertAlmostEqual(fg.amount + scrap.amount + co_product.amount, consumed + 200)
		stock_values = dict(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": scr.name, "is_cancelled": 0, "actual_qty": (">", 0)},
				fields=["voucher_detail_no", "stock_value_difference"],
				as_list=True,
			)
		)
		for row in scr.items:
			self.assertAlmostEqual(stock_values[row.name], row.amount, places=2)

	def test_backdated_receipt_values_valuation_rate_secondary_items_at_its_posting_date(self):
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

		set_backflush_based_on("BOM")
		posting_date = add_days(today(), -2)
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		bom = make_bom_with_secondary_item(fg_item, secondary_qty=1)
		scrap_item = bom.secondary_items[0].item_code
		make_stock_entry(
			item_code=scrap_item,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=5,
			posting_date=add_days(today(), -5),
		)
		make_stock_entry(item_code=scrap_item, target="_Test Warehouse - _TC", qty=10, basic_rate=50)
		make_stock_entry(
			item_code=bom.items[0].item_code,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			posting_date=add_days(today(), -5),
		)
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 10,
				"fg_item": fg_item,
				"fg_item_qty": 10,
			}
		]
		sco = get_subcontracting_order(service_items=service_items)
		transfer = frappe.get_doc(
			make_rm_stock_entry(
				sco.name,
				[
					{
						"item_code": fg_item,
						"rm_item_code": row.rm_item_code,
						"item_name": row.rm_item_code,
						"qty": row.required_qty,
						"rate": 100,
						"stock_uom": row.stock_uom,
						"warehouse": "_Test Warehouse - _TC",
					}
					for row in sco.supplied_items
				],
			)
		)
		transfer.set_posting_time = 1
		transfer.posting_date = add_days(today(), -3)
		transfer.submit()

		scr = make_subcontracting_receipt(sco.name)
		scr.set_posting_time = 1
		scr.posting_date = posting_date
		scr.save()
		scr.get_secondary_items(recalculate_rate=True)
		scr.save()

		self.assertEqual(scr.items[1].item_code, scrap_item)
		self.assertEqual(scr.items[1].rate, 5)

	def test_supplied_items_cost_after_reposting(self):
		# Set Backflush Based On as "BOM"
		set_backflush_based_on("BOM")

		# Create Material Receipt for RM's
		make_stock_entry(
			item_code="_Test Item",
			qty=100,
			target="_Test Warehouse 1 - _TC",
			basic_rate=100,
			posting_date=add_days(today(), -2),
		)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			qty=100,
			target="_Test Warehouse 1 - _TC",
			basic_rate=100,
		)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 100,
				"fg_item": "_Test FG Item",
				"fg_item_qty": 10,
			},
		]

		# Create Subcontracting Order
		sco = get_subcontracting_order(service_items=service_items)

		# Transfer RM's
		rm_items = get_rm_items(sco.supplied_items)

		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		# Create Subcontracting Receipt
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()

		# Create Backdated Stock Reconciliation
		sr = create_stock_reconciliation(
			item_code=rm_items[0].get("item_code"),
			warehouse="_Test Warehouse 1 - _TC",
			qty=100,
			rate=50,
			posting_date=add_days(today(), -1),
		)

		# Cost should be updated in Subcontracting Receipt after reposting
		prev_cost = scr.supplied_items[0].rate
		scr.load_from_db()
		self.assertNotEqual(scr.supplied_items[0].rate, prev_cost)
		self.assertEqual(scr.supplied_items[0].rate, sr.items[0].valuation_rate)

	def test_return_supplied_items_cost_after_reposting(self):
		company = "_Test Company with perpetual inventory"
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], company=company, currency="INR")
		sco = get_subcontracting_order(
			company=company,
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=[
				{
					"warehouse": "Stores - TCP1",
					"item_code": "Subcontracted Service Item 7",
					"qty": 10,
					"rate": 10,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			],
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()
		scr_return = make_return_subcontracting_receipt(
			scr_name=scr.name, qty=-10, supplier_warehouse=scr.supplier_warehouse
		)

		make_stock_entry(
			item_code=rm_item,
			qty=10,
			target=rm_items[0]["warehouse"],
			basic_rate=500,
			posting_date=add_days(today(), -2),
			company=company,
		)

		def get_rm_value(voucher_no):
			return frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": voucher_no, "item_code": rm_item, "is_cancelled": 0},
				"stock_value_difference",
			)

		self.assertEqual(get_rm_value(scr.name), -5000)
		self.assertEqual(get_rm_value(scr_return.name), 5000)
		self.assertEqual(
			frappe.db.get_value(
				"Subcontracting Receipt Supplied Item", scr_return.supplied_items[0].name, "rate"
			),
			500,
		)

		stock_adjustment_account = get_default_account(company, STOCK_ADJUSTMENT)
		gl_entries = get_gl_entries(scr_return.doctype, scr_return.name, skip_cancelled=True)
		self.assertFalse(
			flt(
				sum(gle.debit - gle.credit for gle in gl_entries if gle.account == stock_adjustment_account),
				2,
			)
		)

	def test_return_stock_gl_matches_ledger_after_reposting(self):
		company = "_Test Company with perpetual inventory"
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], company=company, currency="INR")
		sco = get_subcontracting_order(
			company=company,
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=[
				{
					"warehouse": "Stores - TCP1",
					"item_code": "Subcontracted Service Item 7",
					"qty": 10,
					"rate": 10,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			],
		)
		rm_items = get_rm_items(sco.supplied_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=make_stock_in_entry(rm_items=rm_items)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()
		scr_return = make_return_subcontracting_receipt(
			scr_name=scr.name, qty=-10, supplier_warehouse=scr.supplier_warehouse
		)
		make_stock_entry(
			item_code=rm_item,
			qty=10,
			target=rm_items[0]["warehouse"],
			basic_rate=500,
			posting_date=add_days(today(), -2),
			company=company,
		)

		stock_value = sum(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": scr_return.name, "is_cancelled": 0},
				pluck="stock_value_difference",
			)
		)
		stock_accounts = {
			get_inventory_account(company, warehouse)
			for warehouse in (scr_return.supplier_warehouse, scr_return.items[0].warehouse)
		}
		gl_value = sum(
			gle.debit - gle.credit
			for gle in get_gl_entries(scr_return.doctype, scr_return.name, skip_cancelled=True)
			if gle.account in stock_accounts
		)
		self.assertEqual(flt(gl_value, 2), flt(stock_value, 2))

	def test_lifo_return_takes_the_finished_good_out_at_the_returned_receipt_rate(self):
		from erpnext.controllers.stock_controller import create_repost_item_valuation_entry

		lifo = {"is_stock_item": 1, "valuation_method": "LIFO"}
		rm_item = make_item(properties=lifo).name
		fg_item = make_item(properties={**lifo, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item])

		receipts = []
		for rate in (100, 300):
			sco = get_subcontracting_order(
				service_items=[
					{
						"warehouse": "_Test Warehouse - _TC",
						"item_code": "Subcontracted Service Item 1",
						"qty": 5,
						"rate": 30,
						"fg_item": fg_item,
						"fg_item_qty": 5,
					}
				]
			)
			rm_items = [{**get_rm_items(sco.supplied_items)[0], "qty": 5, "rate": rate}]
			itemwise_details = make_stock_in_entry(rm_items=rm_items)
			make_stock_transfer_entry(
				sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
			)
			receipts.append(make_subcontracting_receipt(sco.name).submit())

		scr_return = make_return_subcontracting_receipt(scr_name=receipts[0].name, qty=-2)
		create_repost_item_valuation_entry(
			{
				"voucher_type": scr_return.doctype,
				"voucher_no": scr_return.name,
				"posting_date": scr_return.posting_date,
				"posting_time": scr_return.posting_time,
				"company": scr_return.company,
			}
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": fg_item, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, -2 * receipts[0].items[0].rate)

	def test_return_of_a_row_with_rejected_qty_takes_the_accepted_rate(self):
		from erpnext.controllers.stock_controller import create_repost_item_valuation_entry

		fifo = {"is_stock_item": 1, "valuation_method": "FIFO"}
		rm_item = make_item(properties=fifo).name
		fg_item = make_item(properties={**fifo, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item])

		receipts = []
		for rate, rejected_qty in ((100, 0), (300, 1)):
			sco = get_subcontracting_order(
				service_items=[
					{
						"warehouse": "_Test Warehouse - _TC",
						"item_code": "Subcontracted Service Item 1",
						"qty": 5,
						"rate": 30,
						"fg_item": fg_item,
						"fg_item_qty": 5,
					}
				]
			)
			rm_items = [{**get_rm_items(sco.supplied_items)[0], "qty": 5, "rate": rate}]
			itemwise_details = make_stock_in_entry(rm_items=rm_items)
			make_stock_transfer_entry(
				sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
			)
			scr = make_subcontracting_receipt(sco.name)
			scr.rejected_warehouse = "_Test Warehouse 1 - _TC"
			scr.items[0].qty = 5 - rejected_qty
			scr.items[0].rejected_qty = rejected_qty
			receipts.append(scr.submit())

		scr_return = make_return_doc("Subcontracting Receipt", receipts[1].name)
		scr_return.supplier_warehouse = "_Test Warehouse 1 - _TC"
		scr_return.items[0].qty = -2
		scr_return.items[0].rejected_qty = 0
		scr_return.submit()
		create_repost_item_valuation_entry(
			{
				"voucher_type": scr_return.doctype,
				"voucher_no": scr_return.name,
				"posting_date": scr_return.posting_date,
				"posting_time": scr_return.posting_time,
				"company": scr_return.company,
			}
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": fg_item, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, -2 * receipts[1].items[0].rate)

	def test_supplied_items_keep_their_own_rates(self):
		company = "_Test Company with perpetual inventory"
		raw_materials = [make_item(properties={"is_stock_item": 1}).name for _ in range(2)]
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=raw_materials, company=company, currency="INR")
		sco = get_subcontracting_order(
			company=company,
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=[
				{
					"warehouse": "Stores - TCP1",
					"item_code": "Subcontracted Service Item 7",
					"qty": 10,
					"rate": 10,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			],
		)
		rm_items = get_rm_items(sco.supplied_items)
		for row, rate in zip(rm_items, (100, 200), strict=True):
			row["rate"] = rate
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=make_stock_in_entry(rm_items=rm_items)
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.save()

		expected_rates = {row["item_code"]: row["rate"] for row in rm_items}
		self.assertEqual({row.rm_item_code: row.rate for row in scr.supplied_items}, expected_rates)

	def test_value_short_of_the_receipt_amount_is_a_stock_adjustment_loss(self):
		# 300000 finished goods at 13.333... reach the ledger at 3,999,999.90, 0.10 short of the amount
		set_backflush_based_on("BOM")
		company = "_Test Company with perpetual inventory"
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], quantity=3, company=company, currency="INR")
		make_stock_entry(
			item_code=rm_item, qty=100000, target="Work In Progress - TCP1", basic_rate=10, company=company
		)
		sco = get_subcontracting_order(
			company=company,
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=[
				{
					"warehouse": "Stores - TCP1",
					"item_code": "Subcontracted Service Item 7",
					"qty": 300000,
					"rate": 10,
					"fg_item": fg_item,
					"fg_item_qty": 300000,
				}
			],
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()

		balances = defaultdict(float)
		for gle in get_gl_entries(scr.doctype, scr.name):
			balances[gle.account] += gle.debit - gle.credit

		stock_adjustment_account = get_default_account(company, STOCK_ADJUSTMENT)
		self.assertEqual(flt(balances[stock_adjustment_account], 2), 0.1)

	def test_subcontracting_receipt_for_batch_raw_materials_without_material_transfer(self):
		set_backflush_based_on("BOM")

		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		rm_item1 = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BNGS-.####",
			}
		).name

		bom = make_bom(item=fg_item, raw_materials=[rm_item1])

		rm_batch_no = None
		for row in bom.items:
			se = make_stock_entry(
				item_code=row.item_code,
				qty=1,
				target="_Test Warehouse 1 - _TC",
				rate=300,
			)

			se.reload()
			rm_batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 1,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.reload()

		bundle_doc = make_serial_batch_bundle(
			{
				"item_code": scr.supplied_items[0].rm_item_code,
				"warehouse": "_Test Warehouse 1 - _TC",
				"voucher_type": "Subcontracting Receipt",
				"posting_date": today(),
				"posting_time": nowtime(),
				"qty": -1,
				"batches": frappe._dict({rm_batch_no: 1}),
				"type_of_transaction": "Outward",
				"do_not_submit": True,
			}
		)

		scr.supplied_items[0].serial_and_batch_bundle = bundle_doc.name
		scr.submit()
		scr.reload()

		batch_no = get_batch_from_bundle(scr.supplied_items[0].serial_and_batch_bundle)
		self.assertEqual(batch_no, rm_batch_no)
		self.assertEqual(scr.items[0].rm_cost_per_qty, 300)
		self.assertEqual(scr.items[0].service_cost_per_qty, 100)

	def test_disabled_raw_material_batch_cannot_be_consumed(self):
		set_backflush_based_on("BOM")

		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BNDS-.####",
			}
		).name
		make_bom(item=fg_item, raw_materials=[rm_item])

		se = make_stock_entry(item_code=rm_item, qty=1, target="_Test Warehouse 1 - _TC", rate=300)
		se.reload()
		rm_batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 1,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.reload()

		bundle_doc = make_serial_batch_bundle(
			{
				"item_code": scr.supplied_items[0].rm_item_code,
				"warehouse": "_Test Warehouse 1 - _TC",
				"voucher_type": "Subcontracting Receipt",
				"posting_date": today(),
				"posting_time": nowtime(),
				"qty": -1,
				"batches": frappe._dict({rm_batch_no: 1}),
				"type_of_transaction": "Outward",
				"do_not_submit": True,
			}
		)
		scr.supplied_items[0].serial_and_batch_bundle = bundle_doc.name
		frappe.db.set_value("Batch", rm_batch_no, "disabled", 1)

		self.assertRaises(frappe.ValidationError, scr.submit)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}
	)
	def test_disabled_batch_of_auto_picked_serial_raw_material_cannot_be_consumed(self):
		set_backflush_based_on("BOM")

		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BNDA-.####",
				"has_serial_no": 1,
				"serial_no_series": "SNDA-.####",
			}
		).name
		make_bom(item=fg_item, raw_materials=[rm_item])

		se = make_stock_entry(item_code=rm_item, qty=1, target="_Test Warehouse 1 - _TC", rate=300)
		se.reload()
		rm_batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 1,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.reload()
		self.assertFalse(scr.supplied_items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", rm_batch_no, "disabled", 1)

		self.assertRaises(frappe.ValidationError, scr.submit)

	def test_subcontracting_receipt_valuation_with_auto_created_serial_batch_bundle(self):
		set_backflush_based_on("BOM")

		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		rm_item1 = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BNGS-.####",
			}
		).name

		rm_item2 = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"has_serial_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BNGS0-.####",
				"serial_no_series": "BNSS90-.####",
			}
		).name

		rm_item3 = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "BSSSS-.####",
			}
		).name

		bom = make_bom(item=fg_item, raw_materials=[rm_item1, rm_item2, rm_item3])

		for row in bom.items:
			make_stock_entry(
				item_code=row.item_code,
				qty=1,
				target="_Test Warehouse 1 - _TC",
				rate=300,
			)

			make_stock_entry(
				item_code=row.item_code,
				qty=1,
				target="_Test Warehouse 1 - _TC",
				rate=400,
			)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 1,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)

		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 1)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()
		scr.reload()

		for row in scr.supplied_items:
			self.assertEqual(row.rate, 300.00)
			self.assertTrue(row.serial_and_batch_bundle)
			serial_and_batch_bundle = frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": scr.name, "voucher_detail_no": row.name},
				"serial_and_batch_bundle",
			)

			self.assertTrue(serial_and_batch_bundle)

		self.assertEqual(scr.items[0].rm_cost_per_qty, 900)
		self.assertEqual(scr.items[0].service_cost_per_qty, 100)
		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 0)

	def test_subcontracting_receipt_valuation_for_fg_with_auto_created_serial_batch_bundle(self):
		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 0)
		set_backflush_based_on("BOM")

		fg_item = make_item(
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BSSNGS-.####",
			}
		).name

		rm_item1 = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BNGS-.####",
			}
		).name

		rm_item2 = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"has_serial_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BNGS91-.####",
				"serial_no_series": "BNSS91-.####",
			}
		).name

		rm_item3 = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "BSSSS-.####",
			}
		).name

		bom = make_bom(item=fg_item, raw_materials=[rm_item1, rm_item2, rm_item3])

		for row in bom.items:
			make_stock_entry(
				item_code=row.item_code,
				qty=1,
				target="_Test Warehouse 1 - _TC",
				rate=300,
			)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 1,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)

		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 1)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()
		scr.reload()

		for row in scr.supplied_items:
			self.assertEqual(row.rate, 300.00)
			self.assertTrue(row.serial_and_batch_bundle)
			auto_created_serial_batch = frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": scr.name, "voucher_detail_no": row.name},
				"auto_created_serial_and_batch_bundle",
			)

			self.assertTrue(auto_created_serial_batch)

		self.assertEqual(scr.items[0].rm_cost_per_qty, 900)
		self.assertEqual(scr.items[0].service_cost_per_qty, 100)
		self.assertEqual(scr.items[0].rate, 1000)
		valuation_rate = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr.name, "voucher_detail_no": scr.items[0].name},
			"valuation_rate",
		)

		self.assertEqual(flt(valuation_rate), flt(1000))

		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 0)
		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 1)

	def test_subcontracting_receipt_raw_material_rate(self):
		# Step - 1: Set Backflush Based On as "BOM"
		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 0)
		set_backflush_based_on("BOM")

		# Step - 2: Create FG and RM Items
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		rm_item1 = make_item(properties={"is_stock_item": 1}).name
		rm_item2 = make_item(properties={"is_stock_item": 1}).name

		# Step - 3: Create BOM for FG Item
		bom = make_bom(item=fg_item, raw_materials=[rm_item1, rm_item2])
		for rm_item in bom.items:
			self.assertEqual(rm_item.rate, 0)
			self.assertEqual(rm_item.amount, 0)
		bom = bom.name

		# Step - 4: Create PO and SCO
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 100,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 100,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		for rm_item in sco.supplied_items:
			self.assertEqual(rm_item.rate, 0)
			self.assertEqual(rm_item.amount, 0)

		# Step - 5: Inward Raw Materials
		rm_items = get_rm_items(sco.supplied_items)
		for rm_item in rm_items:
			rm_item["rate"] = 100
		itemwise_details = make_stock_in_entry(rm_items=rm_items)

		# Step - 6: Transfer RM's to Subcontractor
		se = make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		for item in se.items:
			self.assertEqual(item.qty, 100)
			self.assertEqual(item.basic_rate, 100)
			self.assertEqual(item.amount, item.qty * item.basic_rate)

		# Step - 7: Create Subcontracting Receipt
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()
		scr.load_from_db()
		for rm_item in scr.supplied_items:
			self.assertEqual(rm_item.consumed_qty, 100)
			self.assertEqual(rm_item.rate, 100)
			self.assertEqual(rm_item.amount, rm_item.consumed_qty * rm_item.rate)

		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 1)

	def test_quality_inspection_for_subcontracting_receipt(self):
		from erpnext.stock.doctype.quality_inspection.test_quality_inspection import (
			create_quality_inspection,
		)

		set_backflush_based_on("BOM")
		fg_item = "Subcontracted Item SA1"
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 5,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr1 = make_subcontracting_receipt(sco.name)
		scr1.items[0].qty = 2
		scr1.save()

		# Enable `Inspection Required before Purchase` in Item Master
		frappe.db.set_value("Item", fg_item, "inspection_required_before_purchase", 1)

		# ValidationError should be raised as Quality Inspection is not created/linked
		self.assertRaises(frappe.ValidationError, scr1.submit)

		qa = create_quality_inspection(
			reference_type="Subcontracting Receipt",
			reference_name=scr1.name,
			inspection_type="Incoming",
			item_code=fg_item,
		)
		scr1.reload()
		self.assertEqual(scr1.items[0].quality_inspection, qa.name)

		# SCR should be submitted successfully as Quality Inspection is set
		scr1.submit()

		scr2 = make_subcontracting_receipt(sco.name)
		scr2.save()

		# Disable `Inspection Required before Purchase` in Item Master
		frappe.db.set_value("Item", fg_item, "inspection_required_before_purchase", 0)

		# ValidationError should not be raised as `Inspection Required before Purchase` is disabled
		scr2.submit()

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"allow_to_make_quality_inspection_after_purchase_or_delivery": 1}
	)
	def test_quality_inspection_allowed_after_subcontracting_receipt(self):
		set_backflush_based_on("BOM")
		fg_item = "Subcontracted Item SA1"
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 5,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		frappe.db.set_value("Item", fg_item, "inspection_required_before_purchase", 1)

		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()

		self.assertEqual(scr.docstatus, 1)
		self.assertFalse(scr.items[0].quality_inspection)

		scr.run_method("onload")
		self.assertTrue(scr.get_onload().get("allow_to_make_qc_after_submission"))

	def test_secondary_item_without_its_finished_good_row_cannot_be_submitted(self):
		scr = make_receipt_with_scrap(do_not_submit=True)
		scr.items[1].reference_name = "not-a-row-of-this-receipt"

		self.assertRaises(frappe.ValidationError, scr.submit)

	def test_secondary_items_for_subcontracting_receipt(self):
		set_backflush_based_on("BOM")

		fg_item = "Subcontracted Item SA1"

		# Create Raw Materials
		raw_materials = [
			make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name,
			make_item(properties={"is_stock_item": 1, "valuation_rate": 200}).name,
		]

		# Create Scrap Items
		secondary_item_1 = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		secondary_item_2 = make_item(properties={"is_stock_item": 1, "valuation_rate": 20}).name
		secondary_items = [secondary_item_1, secondary_item_2]

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 10,
			},
		]

		# Create BOM with Scrap Items
		bom = make_bom(
			item=fg_item, raw_materials=raw_materials, rate=100, currency="INR", do_not_submit=True
		)
		for idx, item in enumerate(bom.items):
			item.qty = 1 * (idx + 1)
		for idx, item in enumerate(secondary_items):
			bom.append(
				"secondary_items",
				{
					"item_code": item,
					"secondary_item_type": "Scrap",
					"stock_qty": 1 * (idx + 1),
					"valuation_type": "Valuation Rate",
				},
			)
		manual_item = make_item(properties={"is_stock_item": 1}).name
		bom.append(
			"secondary_items",
			{
				"item_code": manual_item,
				"secondary_item_type": "By-Product",
				"stock_qty": 1,
				"valuation_type": "Manual",
				"cost": 30,
			},
		)
		percentage_item = make_item(properties={"is_stock_item": 1}).name
		bom.append(
			"secondary_items",
			{
				"item_code": percentage_item,
				"secondary_item_type": "Co-Product",
				"stock_qty": 1,
				"valuation_type": "% of Component Cost",
				"cost_allocation_per": 10,
			},
		)
		bom.save()
		bom.submit()

		# Create PO and SCO
		sco = get_subcontracting_order(service_items=service_items)

		# Inward Raw Materials
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)

		# Transfer RM's to Subcontractor
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		# Create Subcontracting Receipt
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.get_secondary_items()

		scr_secondary_items = set(
			[item.item_code for item in scr.items if item.secondary_item_type or item.valuation_type]
		)
		self.assertEqual(len(scr.items), 5)  # 1 FG Item + 4 Secondary Items
		self.assertEqual(scr_secondary_items, {*secondary_items, manual_item, percentage_item})

		# without a document level warehouse the rows fall back to the FG row's warehouse
		scr.set_warehouse = None
		scr.get_secondary_items()
		fg_warehouse = next(item.warehouse for item in scr.items if item.bom)
		for item in scr.items:
			if item.secondary_item_type or item.valuation_type:
				self.assertEqual(item.warehouse, fg_warehouse)

		# the percentage row allocates from the cost net of the own-cost rows, so the
		# received value equals the consumed value
		scr.save()
		fg_row = next(item for item in scr.items if item.bom)
		fg_gross = (
			flt(fg_row.rm_cost_per_qty)
			+ flt(fg_row.service_cost_per_qty)
			+ flt(fg_row.additional_cost_per_qty)
		) * flt(fg_row.received_qty)
		secondary_total = sum(
			flt(row.amount) for row in scr.items if row.secondary_item_type or row.valuation_type
		)
		self.assertAlmostEqual(flt(fg_row.amount) + secondary_total, fg_gross, places=2)

		# valuation rate rows are repriced at their warehouse on every save
		make_stock_entry(item_code=secondary_item_1, target="_Test Warehouse - _TC", qty=5, basic_rate=40)
		vr_row = next(item for item in scr.items if item.item_code == secondary_item_1)
		vr_row.warehouse = "_Test Warehouse - _TC"
		scr.save()
		vr_row = next(item for item in scr.items if item.item_code == secondary_item_1)
		self.assertEqual(vr_row.rate, 40)

		# the manual row starts at the BOM cost per unit and takes the user's own rate
		manual_row = next(item for item in scr.items if item.item_code == manual_item)
		self.assertEqual(manual_row.rate, 30)
		manual_row.rate = 45
		scr.save()
		manual_row = next(item for item in scr.items if item.item_code == manual_item)
		self.assertEqual(manual_row.rate, 45)
		self.assertEqual(manual_row.amount, 45 * manual_row.qty)

		# percentage rows reprice on save when the own-cost basis changes
		own_total = sum(
			flt(row.amount) for row in scr.items if row.valuation_type in ("Valuation Rate", "Manual")
		)
		percentage_row = next(item for item in scr.items if item.item_code == percentage_item)
		self.assertAlmostEqual(flt(percentage_row.amount), (fg_gross - own_total) * 0.10, places=2)

		# the finished good's rate is its cost allocation share of the net cost
		fg_row = next(item for item in scr.items if item.bom)
		self.assertTrue(fg_row.secondary_items_cost_per_qty > 0)
		fg_percent = flt(frappe.get_value("BOM", fg_row.bom, "cost_allocation_per")) / 100
		self.assertAlmostEqual(
			flt(fg_row.rate),
			(
				flt(fg_row.rm_cost_per_qty)
				+ flt(fg_row.service_cost_per_qty)
				+ flt(fg_row.additional_cost_per_qty)
				- flt(fg_row.secondary_items_cost_per_qty)
			)
			* fg_percent,
			places=2,
		)

		scr.submit()

	def test_manual_secondary_item_of_foreign_currency_bom_uses_company_currency_cost(self):
		set_backflush_based_on("BOM")

		fg_item = "Subcontracted Item SA1"
		raw_material = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		manual_item = make_item(properties={"is_stock_item": 1}).name

		bom = make_bom(item=fg_item, raw_materials=[raw_material], rate=100, do_not_submit=True)
		bom.conversion_rate = 80
		bom.append(
			"secondary_items",
			{
				"item_code": manual_item,
				"secondary_item_type": "By-Product",
				"stock_qty": 1,
				"valuation_type": "Manual",
				"cost": 0.5,
			},
		)
		bom.save()
		bom.submit()

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.get_secondary_items()

		# 0.5 USD at 80 per unit
		manual_row = next(item for item in scr.items if item.item_code == manual_item)
		self.assertEqual(manual_row.rate, 40)

	def test_subcontracting_receipt_cancel_with_batch(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		# Step - 1: Set Backflush Based On as "BOM"
		set_backflush_based_on("BOM")

		# Step - 2: Create FG and RM Items
		fg_item = make_item(
			properties={"is_stock_item": 1, "is_sub_contracted_item": 1, "has_batch_no": 1}
		).name
		rm_item1 = make_item(properties={"is_stock_item": 1}).name
		rm_item2 = make_item(properties={"is_stock_item": 1}).name
		make_item("Subcontracted Service Item Test For Batch 1", {"is_stock_item": 0})

		# Step - 3: Create BOM for FG Item
		bom = make_bom(item=fg_item, raw_materials=[rm_item1, rm_item2])
		for rm_item in bom.items:
			self.assertEqual(rm_item.rate, 0)
			self.assertEqual(rm_item.amount, 0)
		bom = bom.name

		# Step - 4: Create PO and SCO
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item Test For Batch 1",
				"qty": 100,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 100,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		for rm_item in sco.supplied_items:
			self.assertEqual(rm_item.rate, 0)
			self.assertEqual(rm_item.amount, 0)

		# Step - 5: Inward Raw Materials
		rm_items = get_rm_items(sco.supplied_items)
		for rm_item in rm_items:
			rm_item["rate"] = 100
		itemwise_details = make_stock_in_entry(rm_items=rm_items)

		# Step - 6: Transfer RM's to Subcontractor
		se = make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		for item in se.items:
			self.assertEqual(item.qty, 100)
			self.assertEqual(item.basic_rate, 100)
			self.assertEqual(item.amount, item.qty * item.basic_rate)

		batch_doc = frappe.get_doc(
			{
				"doctype": "Batch",
				"item": fg_item,
				"batch_id": frappe.generate_hash(length=10),
			}
		).insert(ignore_permissions=True)

		serial_batch_bundle = frappe.get_doc(
			{
				"doctype": "Serial and Batch Bundle",
				"company": sco.company,
				"item_code": fg_item,
				"warehouse": sco.items[0].warehouse,
				"has_batch_no": 1,
				"type_of_transaction": "Inward",
				"voucher_type": "Subcontracting Receipt",
				"entries": [{"batch_no": batch_doc.name, "qty": 100}],
			}
		).insert(ignore_permissions=True)

		# Step - 7: Create Subcontracting Receipt
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].serial_and_batch_bundle = serial_batch_bundle.name
		scr.save()
		scr.submit()
		scr.load_from_db()

		# Step - 8: Cancel Subcontracting Receipt
		scr.cancel()
		self.assertEqual(scr.docstatus, 2)

	def test_subcontract_return_from_rejected_warehouse(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		# Create subcontracted item
		fg_item = make_item(
			"_Test Subcontract Item Return from Rejected Warehouse",
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
			},
		).name

		# Create service item
		service_item = make_item(
			"_Test Service Item Return from Rejected Warehouse", properties={"is_stock_item": 0}
		).name

		# Create BOM for the subcontracted item with required raw materials
		rm_item1 = make_item(
			"_Test RM Item 1 Return from Rejected Warehouse", properties={"is_stock_item": 1}
		).name

		rm_item2 = make_item(
			"_Test RM Item 2 Return from Rejected Warehouse", properties={"is_stock_item": 1}
		).name

		make_bom(item=fg_item, raw_materials=[rm_item1, rm_item2])

		# Create warehouses
		rejected_warehouse = create_warehouse("_Test Subcontract Rejected Warehouse Return Qty Warehouse")

		# Create service items for subcontracting order
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": service_item,
				"qty": 10,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 10,
			},
		]

		# Create Subcontracting Order
		sco = get_subcontracting_order(service_items=service_items)

		# Stock raw materials
		make_stock_entry(item_code=rm_item1, qty=100, target="_Test Warehouse 1 - _TC", basic_rate=100)
		make_stock_entry(item_code=rm_item2, qty=100, target="_Test Warehouse 1 - _TC", basic_rate=100)

		# Transfer raw materials
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		# Step 1: Create Subcontracting Receipt with rejected quantity
		sr = make_subcontracting_receipt(sco.name)
		sr.items[0].qty = 8  # Accepted quantity
		sr.items[0].rejected_qty = 2
		sr.items[0].rejected_warehouse = rejected_warehouse
		sr.save()
		sr.submit()

		# Verify initial state
		sr.reload()
		self.assertEqual(sr.items[0].qty, 8)
		self.assertEqual(sr.items[0].rejected_qty, 2)
		self.assertEqual(sr.items[0].rejected_warehouse, rejected_warehouse)

		# Step 2: Create Subcontract Return from Rejected Warehouse
		sr_return = make_subcontract_return_against_rejected_warehouse(sr.name)

		# Verify the return document properties
		self.assertEqual(sr_return.doctype, "Subcontracting Receipt")
		self.assertEqual(sr_return.is_return, 1)
		self.assertEqual(sr_return.return_against, sr.name)

		# Verify item details in return document
		self.assertEqual(len(sr_return.items), 1)
		self.assertEqual(sr_return.items[0].item_code, fg_item)
		self.assertEqual(sr_return.items[0].warehouse, rejected_warehouse)
		self.assertEqual(sr_return.items[0].qty, -2.0)  # Negative for return
		self.assertEqual(sr_return.items[0].rejected_qty, 0.0)
		self.assertEqual(sr_return.items[0].rejected_warehouse, "")

		# Check specific fields that should be set for subcontracting returns
		self.assertEqual(sr_return.items[0].subcontracting_order, sco.name)
		self.assertEqual(sr_return.items[0].subcontracting_order_item, sr.items[0].subcontracting_order_item)
		self.assertEqual(sr_return.items[0].return_qty_from_rejected_warehouse, 1)

		# For returns from rejected warehouse, supplied_items might be empty initially
		# They might get populated when the document is saved/submitted
		# Or they might not be needed since we're returning finished goods

		# Save and submit the return
		sr_return.save()
		sr_return.submit()

		# Verify final state
		sr_return.reload()
		self.assertEqual(sr_return.docstatus, 1)
		self.assertEqual(sr_return.status, "Return")

		# Verify stock ledger entries for the return
		sle = frappe.get_all(
			"Stock Ledger Entry",
			filters={
				"voucher_type": "Subcontracting Receipt",
				"voucher_no": sr_return.name,
				"warehouse": rejected_warehouse,
			},
			fields=["item_code", "actual_qty", "warehouse"],
		)

		self.assertEqual(len(sle), 1)
		self.assertEqual(sle[0].item_code, fg_item)
		self.assertEqual(sle[0].actual_qty, -2.0)  # Outward entry from rejected warehouse
		self.assertEqual(sle[0].warehouse, rejected_warehouse)

		# Verify that the original document's rejected quantity is not affected
		sr.reload()
		self.assertEqual(sr.items[0].rejected_qty, 2)  # Should remain the same

	def test_no_rejected_warehouse_return_after_all_rejected_qty_is_returned(self):
		scr, _scrap_item = make_receipt_with_rejected_qty_and_scrap()
		self.assertTrue(scr.has_rejected_qty_to_return())

		make_return_doc("Subcontracting Receipt", scr.name, return_against_rejected_qty=True).submit()

		self.assertFalse(scr.has_rejected_qty_to_return())
		self.assertRaises(
			frappe.ValidationError,
			make_return_doc,
			"Subcontracting Receipt",
			scr.name,
			return_against_rejected_qty=True,
		)

	def test_return_of_rejected_qty_gets_no_secondary_items(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		scr, _scrap_item = make_receipt_with_rejected_qty_and_scrap()

		scr_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		scr_return.save()
		scr_return.get_secondary_items(recalculate_rate=True)
		scr_return.save()
		scr_return.submit()

		self.assertEqual([item.item_code for item in scr_return.items], [scr.items[0].item_code])

	def test_rejected_return_moved_to_the_accepted_warehouse_gets_secondary_items(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		scr, scrap_item = make_receipt_with_rejected_qty_and_scrap()

		scr_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		scr_return.items[0].warehouse = scr.items[0].warehouse
		scr_return.save()
		scr_return.get_secondary_items(recalculate_rate=True)
		scr_return.save()
		scr_return.submit()

		self.assertIn(scrap_item, [item.item_code for item in scr_return.items])

	def test_rejected_return_brings_back_raw_materials_at_zero_value(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.save()
		scr.submit()

		scr_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		scr_return.save()
		scr_return.reload()
		scr_return.submit()

		returned_values = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": scr_return.name, "warehouse": scr_return.supplier_warehouse},
			pluck="stock_value_difference",
		)
		self.assertTrue(returned_values)
		self.assertEqual(sum(returned_values), 0)

	def test_accepted_return_from_the_rejected_warehouse_brings_back_raw_materials_at_their_rate(self):
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.submit()

		make_stock_entry(
			item_code=scr.items[0].item_code,
			from_warehouse="Stores - TCP1",
			to_warehouse="Finished Goods - TCP1",
			qty=2,
			company=scr.company,
		)

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items[0].qty = -2
		scr_return.items[0].rejected_qty = 0
		scr_return.items[0].warehouse = "Finished Goods - TCP1"
		scr_return.save()

		consumed_rates = {row.rm_item_code: row.rate for row in scr.supplied_items}
		for row in scr_return.supplied_items:
			self.assertTrue(row.rate)
			self.assertEqual(row.rate, consumed_rates[row.rm_item_code])

	def test_accepted_return_from_the_rejected_warehouse_sends_finished_goods_back_at_their_rate(self):
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=make_stock_in_entry(rm_items=rm_items)
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.submit()

		make_stock_entry(
			item_code=scr.items[0].item_code,
			from_warehouse="Stores - TCP1",
			to_warehouse="Finished Goods - TCP1",
			qty=2,
			company=scr.company,
		)

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items[0].qty = -2
		scr_return.items[0].rejected_qty = 0
		scr_return.items[0].warehouse = "Finished Goods - TCP1"
		scr_return.items[0].rejected_warehouse = ""
		scr_return.submit()

		finished_good_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr_return.name, "item_code": scr.items[0].item_code, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(scr_return.items[0].amount, -2 * scr.items[0].rate)
		self.assertEqual(finished_good_value, -2 * scr.items[0].rate)

	def test_recalculate_valuation_rate_keeps_rejected_material_unvalued(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		pr = make_purchase_receipt(
			item_code=sco.items[0].item_code,
			qty=1,
			rate=50,
			company=sco.company,
			warehouse="Finished Goods - TCP1",
			posting_date=add_days(today(), -2),
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.submit()

		frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Transaction",
			voucher_type=pr.doctype,
			voucher_no=pr.name,
			recalculate_valuation_rate=1,
			posting_date=pr.posting_date,
			posting_time=pr.posting_time,
		).submit()

		rejected_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr.name, "warehouse": "Finished Goods - TCP1", "is_cancelled": 0},
			["incoming_rate", "stock_value_difference"],
			as_dict=True,
		)
		self.assertEqual((rejected_sle.incoming_rate, rejected_sle.stock_value_difference), (0, 0))

	def test_rejected_return_books_no_service_cost(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.save()
		scr.submit()

		scr_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		scr_return.save()
		scr_return.submit()

		net_by_account = {}
		for entry in get_gl_entries(scr_return.doctype, scr_return.name, skip_cancelled=True):
			net_by_account[entry.account] = net_by_account.get(entry.account, 0) + entry.debit - entry.credit
		self.assertFalse({account: net for account, net in net_by_account.items() if flt(net, 2)})

	def test_rejected_return_moved_to_accepted_warehouse_gets_service_cost(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=make_stock_in_entry(rm_items=rm_items)
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.save()
		scr.submit()

		scr_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		scr_return.save()
		self.assertEqual(scr_return.items[0].service_cost_per_qty, 0)

		scr_return.items[0].warehouse = scr.items[0].warehouse
		scr_return.save()
		self.assertEqual(scr_return.items[0].service_cost_per_qty, scr.items[0].service_cost_per_qty)

	def test_rejected_return_of_standard_cost_raw_materials_matches_the_ledger(self):
		from erpnext.stock.doctype.item_standard_cost.test_item_standard_cost import (
			create_item_standard_cost,
			create_standard_cost_item,
			ensure_ppv_account,
		)
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return_against_rejected_warehouse,
		)

		company = "_Test Company with perpetual inventory"
		ensure_ppv_account(company)
		raw_material = create_standard_cost_item().name
		create_item_standard_cost(
			raw_material, rate=50, company=company, effective_date=add_days(today(), -1)
		)
		finished_good = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=finished_good, raw_materials=[raw_material], company=company, currency="INR")

		sco = get_subcontracting_order(
			company=company,
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=[
				{
					"warehouse": "Stores - TCP1",
					"item_code": "Subcontracted Service Item 7",
					"qty": 10,
					"rate": 100,
					"fg_item": finished_good,
					"fg_item_qty": 10,
				}
			],
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.save()
		scr.submit()

		scr_return = make_subcontract_return_against_rejected_warehouse(scr.name)
		scr_return.save()
		scr_return.reload()
		scr_return.submit()

		stock_value = sum(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": scr_return.name, "warehouse": scr_return.supplier_warehouse},
				pluck="stock_value_difference",
			)
		)
		supplier_warehouse_account = get_inventory_account(company, scr_return.supplier_warehouse)
		gl_value = sum(
			gle.debit - gle.credit
			for gle in get_gl_entries("Subcontracting Receipt", scr_return.name)
			if gle.account == supplier_warehouse_account
		)
		self.assertTrue(stock_value)
		self.assertEqual(gl_value, stock_value)

	def test_purchase_receipt_maps_all_receipt_rows(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		set_backflush_based_on("BOM")
		orders = [get_subcontracting_order(), get_subcontracting_order()]
		for sco in orders:
			rm_items = get_rm_items(sco.supplied_items)
			itemwise_details = make_stock_in_entry(rm_items=rm_items)
			make_stock_transfer_entry(
				sco_no=sco.name,
				rm_items=rm_items,
				itemwise_details=copy.deepcopy(itemwise_details),
			)

		scr = make_subcontracting_receipt(orders[0].name)
		scr.items[0].qty = 6
		scr.append("items", {**scr.items[0].as_dict(), "name": None, "idx": None, "qty": 4})
		scr = make_subcontracting_receipt(orders[1].name, scr)
		scr.save()
		scr.submit()

		make_purchase_receipt(scr.name).submit()

		for sco in orders:
			self.assertEqual(frappe.db.get_value("Purchase Order", sco.purchase_order, "per_received"), 100)

	def test_purchase_receipt_receives_the_service_for_process_loss_qty(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		set_backflush_based_on("BOM")
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 9
		scr.items[0].process_loss_qty = 1
		scr.save()
		scr.submit()

		pr = make_purchase_receipt(scr.name)
		pr.submit()

		self.assertEqual(pr.items[0].qty, 10)
		self.assertEqual(frappe.db.get_value("Purchase Order", sco.purchase_order, "per_received"), 100)

	@ERPNextTestSuite.change_settings("Stock Settings", {"over_delivery_receipt_allowance": 0})
	def test_purchase_receipt_leaves_out_returned_qty(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		set_backflush_based_on("BOM")
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.submit()
		make_return_subcontracting_receipt(scr_name=scr.name, qty=-4)

		pr = make_purchase_receipt(scr.name)
		self.assertEqual(pr.items[0].qty, 6)
		pr.submit()

		replacement = make_subcontracting_receipt(sco.name)
		self.assertEqual(replacement.items[0].qty, 4)
		replacement.submit()
		make_purchase_receipt(replacement.name).submit()
		self.assertEqual(frappe.db.get_value("Purchase Order", sco.purchase_order, "per_received"), 100)

	def test_purchase_receipt_without_order_line_leaves_out_returned_qty(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = make_service_receipt(
			"Subcontracted Service Item 10",
			"Subcontracted Item SA10",
			10,
			100,
			10,
			rows=[{"qty": 6}, {"qty": 4}],
		)
		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items = scr_return.items[1:]
		scr_return.submit()
		# receipts made before the order line was stored on the row
		for row in scr.items:
			row.db_set("purchase_order_item", None)

		self.assertEqual([row.qty for row in make_purchase_receipt(scr.name).items], [6])

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	def test_purchase_receipt_without_order_line_splits_qty_over_order_lines(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		set_backflush_based_on("BOM")
		service_item = {
			"warehouse": "_Test Warehouse - _TC",
			"item_code": "Subcontracted Service Item 10",
			"rate": 100,
			"fg_item": "Subcontracted Item SA10",
		}
		# 2 service units for each finished good
		sco = get_subcontracting_order(
			service_items=[
				{**service_item, "qty": 12, "fg_item_qty": 6},
				{**service_item, "qty": 8, "fg_item_qty": 4},
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)

		def submit_receipt_without_order_line():
			scr = make_subcontracting_receipt(sco.name)
			scr.submit()
			# receipts made before the order line was stored on the row
			for row in scr.items:
				row.db_set("purchase_order_item", None)
			return scr

		scr = submit_receipt_without_order_line()
		self.assertEqual([row.qty for row in make_purchase_receipt(scr.name).items], [12, 8])

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items = scr_return.items[1:]
		scr_return.items[0].qty = -3
		scr_return.submit()
		pr = make_purchase_receipt(scr.name)
		self.assertEqual([row.qty for row in pr.items], [12, 2])
		pr.submit()

		replacement = submit_receipt_without_order_line()
		self.assertEqual([row.qty for row in make_purchase_receipt(replacement.name).items], [6])

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_service_invoice_rate_after_subcontract_return(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		# 2 service units for each finished good
		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 20, 50, 10)
		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-4)
		pr = make_purchase_receipt(scr.name)
		self.assertEqual(pr.items[0].qty, 12)
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate = 60
		pi.submit()

		# raw material 100 and service 120 for each finished good
		self.assertEqual(get_receipt_stock_value(scr), 2200)
		self.assertEqual(
			get_account_balance(service_expense_account, [scr.name, scr_return.name, pi.name]), 0
		)

		# a return after the invoice does not change the rate
		make_return_subcontracting_receipt(scr_name=scr.name, qty=-1)
		scr.reload()
		scr.calculate_items_qty_and_amount()
		self.assertEqual(scr.items[0].rate, 220)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_reduced_purchase_receipt_takes_invoice_rate_for_billed_qty(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		stock_adjustment = frappe.get_cached_value(
			"Company", "_Test Company with perpetual inventory", "stock_adjustment_account"
		)
		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		pr = make_purchase_receipt(scr.name)
		pr.items[0].update({"qty": 6, "received_qty": 6})
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate = 110
		pi.submit()

		# the 4 that are not billed keep the order rate
		self.assertEqual(get_receipt_stock_value(scr), 2060)

		# returning them leaves 6 at the invoice rate
		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-4)
		self.assertEqual(get_receipt_stock_value(scr), 2100)
		vouchers = [scr.name, scr_return.name, pi.name]
		self.assertEqual(get_account_balance(service_expense_account, vouchers), 0)
		self.assertEqual(get_account_balance(stock_adjustment, vouchers), 0)

		scr_return.cancel()
		self.assertEqual(get_receipt_stock_value(scr), 2060)

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", {"item_based_reposting": 1})
	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_service_invoice_rate_reaches_returns_of_standard_cost_goods(self):
		from erpnext.stock.doctype.item_standard_cost.test_item_standard_cost import (
			create_item_standard_cost,
			ensure_ppv_account,
		)
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		company = "_Test Company with perpetual inventory"
		ensure_ppv_account(company)
		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		fg_item = make_subcontracted_fg_item("Standard Cost")
		rm_item = frappe.db.get_value("BOM Item", {"parent": ["like", f"BOM-{fg_item}-%"]}, "item_code")
		for item_code, rate in ((rm_item, 100), (fg_item, 200)):
			create_item_standard_cost(item_code, rate, company=company, effective_date=add_days(today(), -30))

		scr = make_service_receipt("Subcontracted Service Item 10", fg_item, 10, 100, 10)
		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-4)
		pr = make_purchase_receipt(scr.name)
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate = 110
		pi.submit()

		self.assertEqual(
			get_account_balance(service_expense_account, [scr.name, scr_return.name, pi.name]), 0
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_return_at_service_invoice_rate_posts_no_stock_adjustment(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		set_service_expense_account("Subcontracted Service Item 10")
		stock_adjustment = frappe.get_cached_value(
			"Company", "_Test Company with perpetual inventory", "stock_adjustment_account"
		)
		for process_loss_qty in (0, 2):
			with self.subTest(process_loss_qty=process_loss_qty):
				scr = make_service_receipt(
					"Subcontracted Service Item 10",
					"Subcontracted Item SA10",
					10,
					100,
					10,
					fg_row_values={"qty": 10 - process_loss_qty, "process_loss_qty": process_loss_qty},
				)
				before_invoice = make_return_subcontracting_receipt(scr_name=scr.name, qty=-4)
				pr = make_purchase_receipt(scr.name)
				pr.submit()
				pi = make_purchase_invoice(pr.name)
				pi.items[0].rate = 110
				pi.submit()
				after_invoice = make_return_subcontracting_receipt(scr_name=scr.name, qty=-1)

				for scr_return in (before_invoice, after_invoice):
					self.assertFalse(
						frappe.db.exists(
							"GL Entry",
							{"voucher_no": scr_return.name, "account": stock_adjustment, "is_cancelled": 0},
						)
					)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_return_with_co_product_at_service_invoice_rate_posts_no_stock_adjustment(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		company = "_Test Company with perpetual inventory"
		scr = make_receipt_with_scrap(
			co_product_allocation=10,
			company=company,
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		pr = make_purchase_receipt(scr.name)
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate = 110
		pi.submit()
		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-1, do_not_submit=True)
		# tests skip adding secondary items on save
		scr_return.get_secondary_items()
		scr_return.submit()

		self.assertTrue(frappe.db.exists("GL Entry", {"voucher_no": scr_return.name, "is_cancelled": 0}))
		stock_adjustment = frappe.get_cached_value("Company", company, "stock_adjustment_account")
		self.assertEqual(get_account_balance(stock_adjustment, [scr_return.name]), 0)

	def test_purchase_receipt_leaves_out_returned_rejected_qty(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr, _scrap_item = make_receipt_with_rejected_qty_and_scrap()
		make_return_doc("Subcontracting Receipt", scr.name, return_against_rejected_qty=True).submit()

		pr = make_purchase_receipt(scr.name)
		self.assertEqual((pr.items[0].qty, pr.items[0].rejected_qty), (1, 0))

		accepted_return = make_return_doc("Subcontracting Receipt", scr.name)
		accepted_return.save()
		accepted_return.get_secondary_items()
		accepted_return.submit()
		self.assertRaisesRegex(frappe.ValidationError, "are returned", make_purchase_receipt, scr.name)

	def test_no_empty_purchase_receipt_when_only_rejected_qty_is_left(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr, _scrap_item = make_receipt_with_rejected_qty_and_scrap()
		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		scr_return.get_secondary_items()
		scr_return.submit()
		# receipts made before the order line was stored on the row
		for row in scr.items:
			row.db_set("purchase_order_item", None)

		self.assertRaisesRegex(frappe.ValidationError, "are left to add", make_purchase_receipt, scr.name)

	def test_purchase_receipt_only_once_from_submitted_receipt(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		set_backflush_based_on("BOM")
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		self.assertRaises(frappe.ValidationError, make_purchase_receipt, scr.name)

		scr.submit()
		purchase_receipt = make_purchase_receipt(scr.name, save=True)
		self.assertRaises(frappe.ValidationError, make_purchase_receipt, scr.name)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"is already made against Subcontracting Receipt",
			frappe.copy_doc(purchase_receipt).insert,
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_goods_take_the_invoice_rates_of_all_their_purchase_receipts(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		for second_rate, stock_value in ((110, 2100), (100, 2060)):
			with self.subTest(second_rate=second_rate):
				scr = make_service_receipt(
					"Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10
				)
				vouchers = [scr.name]
				for qty, rate in ((6, 110), (4, second_rate)):
					pr = make_purchase_receipt(scr.name)
					pr.items[0].update({"qty": qty, "received_qty": qty})
					pr.submit()
					pi = make_purchase_invoice(pr.name)
					pi.items[0].rate = rate
					pi.submit()
					vouchers.append(pi.name)

				self.assertEqual(get_receipt_stock_value(scr), stock_value)
				self.assertEqual(get_account_balance(service_expense_account, vouchers), 0)
				self.assertRaisesRegex(
					frappe.ValidationError, "is already made", make_purchase_receipt, scr.name
				)

	def test_next_purchase_receipt_takes_only_the_qty_left(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		# 2 service units for each finished good
		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 20, 50, 10)
		order = frappe.get_doc("Purchase Order", scr.items[0].purchase_order)
		order.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "_Test Account Shipping Charges - TCP1",
				"description": "Freight",
				"tax_amount": 100,
			},
		)
		order.taxes[0].db_insert()
		pr = make_purchase_receipt(scr.name)
		self.assertEqual(pr.total_taxes_and_charges, 100)
		pr.items[0].update({"qty": 12, "received_qty": 12})
		pr.submit()
		make_return_subcontracting_receipt(scr_name=scr.name, qty=-1)

		pr = make_purchase_receipt(scr.name)
		self.assertEqual(pr.items[0].qty, 6)
		self.assertEqual(pr.total_taxes_and_charges, 0)
		pr.items[0].update({"qty": 7, "received_qty": 7})
		self.assertRaisesRegex(frappe.ValidationError, "is left to receive", pr.insert)

		# units rejected on the Purchase Receipt are received too
		pr.items[0].update(
			{"qty": 4, "rejected_qty": 2, "received_qty": 6, "rejected_warehouse": "Finished Goods - TCP1"}
		)
		pr.insert()
		self.assertRaisesRegex(frappe.ValidationError, "is already made", make_purchase_receipt, scr.name)

		# Desk clears the order lines of a duplicate, but not its Subcontracting Receipt
		duplicate = frappe.copy_doc(pr)
		duplicate.items[0].update({"purchase_order": None, "purchase_order_item": None})
		self.assertRaisesRegex(frappe.ValidationError, "is already made", duplicate.insert)

	def test_next_purchase_receipt_takes_qty_sent_back_with_a_purchase_return(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		pr = make_purchase_receipt(scr.name)
		pr.submit()
		purchase_return = make_purchase_return(pr.name)
		purchase_return.items[0].update({"qty": -2, "received_qty": -2})
		purchase_return.submit()

		next_pr = make_purchase_receipt(scr.name)
		self.assertEqual(next_pr.items[0].qty, 2)
		next_pr.submit()
		self.assertRaisesRegex(
			frappe.ValidationError, "is on another Purchase Receipt", purchase_return.cancel
		)

	def test_purchase_return_received_again_cannot_be_cancelled_after_a_subcontract_return(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		make_return_subcontracting_receipt(scr_name=scr.name, qty=-2)
		pr = make_purchase_receipt(scr.name)
		pr.submit()
		purchase_return = make_purchase_return(pr.name)
		purchase_return.items[0].update({"qty": -2, "received_qty": -2})
		purchase_return.submit()
		make_purchase_receipt(scr.name).submit()

		self.assertRaisesRegex(
			frappe.ValidationError, "is on another Purchase Receipt", purchase_return.cancel
		)

	def test_purchase_return_cannot_be_cancelled_after_a_draft_took_its_qty(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		pr = make_purchase_receipt(scr.name)
		pr.items[0].update({"qty": 6, "received_qty": 6})
		pr.submit()
		draft = make_purchase_receipt(scr.name)
		draft.insert()
		purchase_return = make_purchase_return(pr.name)
		purchase_return.items[0].update({"qty": -2, "received_qty": -2})
		purchase_return.submit()
		draft.items[0].update({"qty": 6, "received_qty": 6})
		draft.submit()

		self.assertRaisesRegex(
			frappe.ValidationError, "is on another Purchase Receipt", purchase_return.cancel
		)

	def test_purchase_return_can_be_cancelled_when_only_another_line_is_over(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"])
		scr.submit()
		pr = make_purchase_receipt(scr.name)
		pr.items[0].update({"qty": 6, "received_qty": 6})
		pr.submit()
		purchase_return = make_purchase_return(pr.name)
		purchase_return.remove(purchase_return.items[1])
		purchase_return.items[0].update({"qty": -2, "received_qty": -2})
		purchase_return.submit()
		next_pr = make_purchase_receipt(scr.name)
		next_pr.items[0].update({"qty": 4, "received_qty": 4})
		next_pr.submit()

		# the second line is on the first receipt in full, and 2 of its goods go back
		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.remove(scr_return.items[0])
		scr_return.items[0].qty = -2
		scr_return.submit()

		purchase_return.cancel()
		self.assertEqual(purchase_return.docstatus, 2)

	def test_purchase_return_can_be_cancelled_after_a_later_receipt_of_another_line(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = self.make_receipt_with_taxed_freight(["Main - _TC", "Main - _TC"])
		scr.submit()
		pr = make_purchase_receipt(scr.name)
		pr.items[1].update({"qty": 6, "received_qty": 6})
		pr.submit()
		purchase_return = make_purchase_return(pr.name)
		purchase_return.remove(purchase_return.items[1])
		purchase_return.items[0].update({"qty": -2, "received_qty": -2})
		purchase_return.submit()
		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.remove(scr_return.items[1])
		scr_return.items[0].qty = -2
		scr_return.submit()

		next_pr = make_purchase_receipt(scr.name)
		self.assertEqual(
			[item.purchase_order_item for item in next_pr.items], [pr.items[1].purchase_order_item]
		)
		next_pr.submit()
		purchase_return.cancel()
		self.assertEqual(purchase_return.docstatus, 2)

	def test_next_purchase_receipt_takes_only_the_discount_left(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		frappe.db.set_value(
			"Purchase Order",
			scr.items[0].purchase_order,
			{"apply_discount_on": "Net Total", "discount_amount": 100},
		)
		pr = make_purchase_receipt(scr.name)
		pr.items[0].update({"qty": 6, "received_qty": 6})
		pr.submit()
		self.assertEqual(pr.net_total, 500)
		self.assertEqual(make_purchase_receipt(scr.name).net_total, 400)

		# the return takes the discount back
		make_purchase_return(pr.name).submit()
		self.assertEqual(make_purchase_receipt(scr.name).net_total, 900)

	def test_next_purchase_receipt_takes_the_rest_of_a_lowered_discount(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		frappe.db.set_value(
			"Purchase Order",
			scr.items[0].purchase_order,
			{"apply_discount_on": "Net Total", "discount_amount": 100},
		)
		pr = make_purchase_receipt(scr.name)
		pr.items[0].update({"qty": 6, "received_qty": 6})
		pr.discount_amount = 60
		pr.insert()
		self.assertEqual(make_purchase_receipt(scr.name).discount_amount, 40)

		pr.submit()
		self.assertEqual(make_purchase_receipt(scr.name).discount_amount, 40)

	def test_next_purchase_receipt_counts_qty_in_the_uom_of_the_order(self):
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		box = {"uom": "Box", "conversion_factor": 10}
		frappe.db.set_value("Purchase Order Item", scr.items[0].purchase_order_item, box)
		pr = make_purchase_receipt(scr.name)
		pr.items[0].update({"qty": 5, "received_qty": 5, "conversion_factor": 12})
		pr.submit()

		# 5 boxes of 12 are 6 boxes of 10
		pr = make_purchase_receipt(scr.name)
		self.assertEqual((pr.items[0].qty, pr.items[0].conversion_factor), (4, 10))
		pr.items[0].conversion_factor = 12
		self.assertRaisesRegex(frappe.ValidationError, "is left to receive", pr.insert)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_cancelled_purchase_receipt_spreads_the_invoice_rate_of_the_other_again(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		pr = make_purchase_receipt(scr.name)
		pr.items[0].update({"qty": 6, "received_qty": 6})
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate = 110
		pi.submit()
		not_invoiced = make_purchase_receipt(scr.name)
		not_invoiced.submit()
		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-2)
		self.assertEqual(get_receipt_stock_value(scr), 2060)

		# the return holds goods that are on no Purchase Receipt now
		not_invoiced.reload()
		not_invoiced.cancel()
		self.assertEqual(get_receipt_stock_value(scr), 2075)

		scr_return.reload()
		scr_return.cancel()
		self.assertEqual(get_receipt_stock_value(scr), 2060)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_purchase_return_leaves_its_qty_out_of_the_invoice_rate(self):
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice, make_purchase_return
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		service_expense_account = set_service_expense_account("Subcontracted Service Item 10")
		scr = make_service_receipt("Subcontracted Service Item 10", "Subcontracted Item SA10", 10, 100, 10)
		pr = make_purchase_receipt(scr.name)
		pr.items[0].update({"qty": 6, "received_qty": 6})
		pr.submit()
		pi = make_purchase_invoice(pr.name)
		pi.items[0].rate = 110
		pi.submit()

		second_pr = make_purchase_receipt(scr.name)
		second_pr.submit()
		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-2)
		purchase_return = make_purchase_return(second_pr.name)
		purchase_return.items[0].update({"qty": -2, "received_qty": -2})
		purchase_return.submit()
		second_pi = make_purchase_invoice(second_pr.name)
		second_pi.submit()

		# 8 units are left, invoiced at 6 * 110 + 2 * 100
		self.assertEqual(get_receipt_stock_value(scr), 2075)
		vouchers = [scr.name, scr_return.name, pi.name, second_pi.name]
		self.assertEqual(get_account_balance(service_expense_account, vouchers), 0)

		purchase_return.cancel()
		self.assertEqual(get_receipt_stock_value(scr), 2060)

	@ERPNextTestSuite.change_settings("Stock Settings", {"over_delivery_receipt_allowance": 0})
	def test_subcontracted_service_cannot_be_received_beyond_the_order(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt as make_po_receipt
		from erpnext.controllers.status_updater import OverAllowanceError
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		set_backflush_based_on("BOM")
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		make_po_receipt(sco.purchase_order).submit()

		scr = make_subcontracting_receipt(sco.name)
		scr.submit()

		self.assertRaises(OverAllowanceError, make_purchase_receipt(scr.name).submit)

	def test_purchase_receipt_keeps_purchase_order_currency(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		po = create_purchase_order(
			rm_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 10,
					"rate": 100,
					"fg_item": "Subcontracted Item SA1",
					"fg_item_qty": 10,
				},
			],
			is_subcontracted=1,
			supplier="_Test Supplier USD",
			currency="USD",
			supplier_warehouse="_Test Warehouse 1 - _TC",
			do_not_submit=True,
		)
		po.conversion_rate = 80
		po.save()
		po.submit()

		sco = get_subcontracting_order(po_name=po.name)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()

		pr = make_purchase_receipt(scr.name, save=True)

		self.assertEqual(pr.currency, "USD")
		self.assertEqual(pr.conversion_rate, 80)
		self.assertEqual(pr.grand_total, 1000)
		self.assertEqual(pr.base_grand_total, 80000)

	@ERPNextTestSuite.change_settings("Buying Settings", {"auto_create_purchase_receipt": 1})
	def test_auto_create_purchase_receipt(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		fg_item = "Subcontracted Item SA7"
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 7",
				"qty": 10,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			},
		]

		po = create_purchase_order(
			rm_items=service_items,
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
			do_not_submit=True,
		)
		po.append(
			"taxes",
			{
				"account_head": "_Test Account Excise Duty - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Excise Duty",
				"doctype": "Purchase Taxes and Charges",
				"rate": 10,
			},
		)
		po.save()
		po.submit()

		sco = get_subcontracting_order(po_name=po.name)

		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.save()
		scr.submit()

		pr_details = frappe.get_all(
			"Purchase Receipt",
			filters={"subcontracting_receipt": scr.name},
			fields=["name", "total_taxes_and_charges"],
		)

		self.assertTrue(pr_details)

		pr_qty = frappe.db.get_value("Purchase Receipt Item", {"parent": pr_details[0]["name"]}, "qty")
		self.assertEqual(pr_qty, 6)

		self.assertEqual(pr_details[0]["total_taxes_and_charges"], 60)

	@ERPNextTestSuite.change_settings("Buying Settings", {"auto_create_purchase_receipt": 1})
	def test_auto_create_purchase_receipt_with_tax_withholding_row(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		fg_item = "Subcontracted Item SA7"
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 7",
				"qty": 10,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			},
		]

		po = create_purchase_order(
			rm_items=service_items,
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
			do_not_submit=True,
		)
		# withheld against the full PO value, and not recomputed on a partial receipt
		po.append(
			"taxes",
			{
				"account_head": "_Test Account Excise Duty - _TC",
				"charge_type": "Actual",
				"add_deduct_tax": "Deduct",
				"cost_center": "_Test Cost Center - _TC",
				"description": "TDS on Contract",
				"doctype": "Purchase Taxes and Charges",
				"tax_amount": 800,
				"is_tax_withholding_account": 1,
			},
		)
		po.save()
		po.submit()
		self.assertEqual(po.grand_total, 200)

		sco = get_subcontracting_order(po_name=po.name)

		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.save()

		# carrying the withholding row over would deduct 800 from a 600 receipt,
		# and Purchase Receipt rejects the resulting negative Grand Total
		scr.submit()

		pr_name = frappe.db.get_value("Purchase Receipt", {"subcontracting_receipt": scr.name})
		self.assertTrue(pr_name)

		pr = frappe.get_doc("Purchase Receipt", pr_name)
		self.assertEqual(pr.items[0].qty, 6)
		self.assertEqual(pr.net_total, 600)
		self.assertFalse([row for row in pr.taxes if row.is_tax_withholding_account])
		self.assertEqual(pr.grand_total, 600)

	@ERPNextTestSuite.change_settings("Buying Settings", {"auto_create_purchase_receipt": 1})
	def test_auto_create_purchase_receipt_with_no_reference_of_po_item(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		fg_item = "Subcontracted Item SA7"
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 7",
				"qty": 10,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			},
		]

		po = create_purchase_order(
			rm_items=service_items,
			is_subcontracted=1,
			supplier_warehouse="_Test Warehouse 1 - _TC",
			do_not_submit=True,
		)
		po.append(
			"taxes",
			{
				"account_head": "_Test Account Excise Duty - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Excise Duty",
				"doctype": "Purchase Taxes and Charges",
				"rate": 10,
			},
		)
		po.save()
		po.submit()

		sco = get_subcontracting_order(po_name=po.name)
		for row in sco.items:
			row.db_set("purchase_order_item", None)

		sco.reload()

		for row in sco.items:
			self.assertFalse(row.purchase_order_item)

		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		for row in scr.items:
			self.assertFalse(row.purchase_order_item)

		scr.items[0].qty = 3
		scr.save()
		scr.submit()

		pr_details = frappe.get_all(
			"Purchase Receipt",
			filters={"subcontracting_receipt": scr.name},
			fields=["name", "total_taxes_and_charges"],
		)

		self.assertTrue(pr_details)

		pr_qty = frappe.db.get_value("Purchase Receipt Item", {"parent": pr_details[0]["name"]}, "qty")
		self.assertEqual(pr_qty, 6)

		self.assertEqual(pr_details[0]["total_taxes_and_charges"], 60)

	def test_use_serial_batch_fields_for_subcontracting_receipt(self):
		fg_item = make_item(
			"Test Subcontracted Item With Batch No",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BATCH-BNGS-.####",
				"is_sub_contracted_item": 1,
			},
		).name

		make_item(
			"Test Subcontracted Item With Batch No Service Item 1",
			properties={"is_stock_item": 0},
		)

		make_bom(
			item=fg_item,
			raw_materials=[
				make_item(
					"Test Subcontracted Item With Batch No RM Item 1",
					properties={
						"is_stock_item": 1,
						"has_batch_no": 1,
						"create_new_batch": 1,
						"batch_number_series": "BATCH-RM-BNGS-.####",
					},
				).name
			],
		)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Test Subcontracted Item With Batch No Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 1,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		batch_no = "BATCH-BNGS-0001"
		if not frappe.db.exists("Batch", {"item": fg_item, "batch_id": batch_no}):
			frappe.get_doc(
				{
					"doctype": "Batch",
					"batch_id": batch_no,
					"item": fg_item,
				}
			).insert()
		batch_no = frappe.db.get_value("Batch", {"item": fg_item, "batch_id": batch_no}, "name")

		scr = make_subcontracting_receipt(sco.name)
		self.assertFalse(scr.items[0].serial_and_batch_bundle)
		scr.items[0].use_serial_batch_fields = 1
		scr.items[0].batch_no = batch_no

		scr.save()
		get_accounting_ledger_preview(scr, frappe._dict(company=scr.company, include_dimensions=1))
		scr.reload()
		self.assertFalse(scr.items[0].serial_and_batch_bundle)

		scr.submit()
		scr.reload()
		self.assertTrue(scr.items[0].serial_and_batch_bundle)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	def test_supplied_row_skips_serial_nos_held_by_another_row(self):
		set_backflush_based_on("BOM")
		rm_item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SCR-HELD-.####"}
		).name
		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2)
		service_item = {
			"warehouse": "_Test Warehouse - _TC",
			"item_code": "Subcontracted Service Item 1",
			"qty": 1,
			"rate": 50,
			"fg_item": fg_item,
			"fg_item_qty": 1,
		}
		sco = get_subcontracting_order(service_items=[service_item, service_item.copy()])
		# not transferred against the order, so the receipt picks the serial nos itself
		make_stock_entry(item_code=rm_item, target=sco.supplier_warehouse, qty=4, basic_rate=100)

		scr = make_subcontracting_receipt(sco.name)
		scr.save()

		self.assertEqual([len(row.serial_no.splitlines()) for row in scr.supplied_items], [2, 2])

	@ERPNextTestSuite.change_settings("Buying Settings", {"validate_consumed_qty": 1})
	def test_return_takes_back_the_raw_material_the_receipt_consumed_per_unit(self):
		rm_item = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1"}).name
		scr = make_receipt_consuming_transferred_materials(qty=2, rm_items={rm_item: 3})

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-1)

		stock_adjustment = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_no": scr_return.name,
				"account": get_default_account(scr.company, STOCK_ADJUSTMENT),
				"is_cancelled": 0,
			},
		)
		self.assertEqual(scr_return.supplied_items[0].consumed_qty, -1.5)
		self.assertEqual(scr_return.items[0].rate, scr.items[0].rate)
		self.assertFalse(stock_adjustment)

	def test_partial_returns_take_back_all_consumed_raw_materials(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		# transferred for the order but not in its BOM
		other_item = make_item(properties={"is_stock_item": 1}).name
		scr = make_receipt_consuming_transferred_materials(qty=3, rm_items={rm_item: 10, other_item: 2})

		returned = defaultdict(float)
		for _ in range(3):
			scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-1)
			for row in scr_return.supplied_items:
				returned[row.rm_item_code] += row.consumed_qty

		self.assertEqual(
			{item: flt(qty, 2) for item, qty in returned.items()}, {rm_item: -10, other_item: -2}
		)

	def test_return_rows_of_one_receipt_row_take_back_no_more_than_consumed(self):
		scr = make_receipt_with_return_below_its_share()

		scr_return = make_return_of_two_rows(scr.name)
		scr_return.submit()

		self.assertEqual(sum(row.consumed_qty for row in scr_return.supplied_items), -15)

	def test_return_row_changed_after_save_counts_the_rows_kept(self):
		scr = make_receipt_with_return_below_its_share()
		scr_return = make_return_of_two_rows(scr.name)
		scr_return.save()

		scr_return.items[1].qty = -2
		scr_return.save()

		self.assertEqual(sum(row.consumed_qty for row in scr_return.supplied_items), -13)

	def test_draft_returns_cannot_together_take_back_more_than_consumed(self):
		scr = make_receipt_with_return_below_its_share()
		drafts = [
			make_return_subcontracting_receipt(scr_name=scr.name, qty=qty, do_not_submit=True)
			for qty in (-2, -3)
		]

		drafts[0].submit()

		self.assertRaises(frappe.ValidationError, drafts[1].submit)

	def test_return_after_one_that_took_back_more_than_its_share_takes_back_nothing(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		scr = make_receipt_consuming_transferred_materials(qty=10, rm_items={rm_item: 5})
		submit_return_taking_back(scr.name, qty=-2, consumed_qty=-2)

		scr_return = make_return_subcontracting_receipt(scr_name=scr.name, qty=-1)

		self.assertFalse(scr_return.supplied_items)

	def test_partial_returns_take_back_whole_units(self):
		for properties in (
			{"has_serial_no": 1, "serial_no_series": "SCR-RET-SN-.#####"},
			{"stock_uom": "_Test UOM"},
		):
			rm_item = make_item(properties={"is_stock_item": 1, **properties}).name
			scr = make_receipt_consuming_transferred_materials(qty=2, rm_items={rm_item: 3})

			returns = [make_return_subcontracting_receipt(scr_name=scr.name, qty=-1) for _ in range(2)]

			self.assertEqual(
				[sum(row.consumed_qty for row in scr_return.supplied_items) for scr_return in returns],
				[-2, -1],
			)

	def test_use_serial_batch_fields_for_subcontracting_receipt_with_rejected_qty(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		fg_item = make_item(
			"Test Subcontracted Item With Batch No for Rejected Qty",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BATCH-REJ-BNGS-.####",
				"is_sub_contracted_item": 1,
			},
		).name

		make_item(
			"Test Subcontracted Item With Batch No Service Item 2",
			properties={"is_stock_item": 0},
		)

		make_bom(
			item=fg_item,
			raw_materials=[
				make_item(
					"Test Subcontracted Item With Batch No RM Item 2",
					properties={
						"is_stock_item": 1,
						"has_batch_no": 1,
						"create_new_batch": 1,
						"batch_number_series": "BATCH-REJ-RM-BNGS-.####",
					},
				).name
			],
		)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Test Subcontracted Item With Batch No Service Item 2",
				"qty": 10,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		batch_no = "BATCH-REJ-BNGS-0001"
		if not frappe.db.exists("Batch", {"item": fg_item, "batch_id": batch_no}):
			frappe.get_doc(
				{
					"doctype": "Batch",
					"batch_id": batch_no,
					"item": fg_item,
				}
			).insert()
		batch_no = frappe.db.get_value("Batch", {"item": fg_item, "batch_id": batch_no}, "name")

		rej_warehouse = create_warehouse("_Test Subcontract Warehouse For Rejected Qty")

		scr = make_subcontracting_receipt(sco.name)
		self.assertFalse(scr.items[0].serial_and_batch_bundle)
		scr.items[0].use_serial_batch_fields = 1
		scr.items[0].batch_no = batch_no
		scr.items[0].received_qty = 10
		scr.items[0].rejected_qty = 2
		scr.items[0].qty = 8
		scr.items[0].rejected_warehouse = rej_warehouse

		scr.save()
		scr.submit()
		scr.reload()
		self.assertTrue(scr.items[0].serial_and_batch_bundle)
		self.assertTrue(scr.items[0].rejected_serial_and_batch_bundle)

	def test_subcontracting_receipt_for_batch_materials_without_use_serial_batch_fields(self):
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

		set_backflush_based_on("Material Transferred for Subcontract")

		fg_item = make_item(
			"Test Subcontracted FG Item With Batch No and Without Use Serial Batch Fields",
			properties={"is_stock_item": 1, "is_sub_contracted_item": 1},
		).name

		rm_item1 = make_item(
			"Test Subcontracted RM Item With Batch No and Without Use Serial Batch Fields",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BATCH-RM-BNGS-.####",
			},
		).name

		make_item(
			"Subcontracted Service Item 21",
			properties={
				"is_stock_item": 0,
			},
		)

		bom = make_bom(item=fg_item, raw_materials=[rm_item1])

		rm_batch_no = None
		for row in bom.items:
			se = make_stock_entry(
				item_code=row.item_code,
				qty=10,
				target="_Test Warehouse - _TC",
				rate=300,
			)

			se.reload()
			rm_batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 21",
				"qty": 10,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		self.assertTrue(sco.docstatus)
		rm_items = [
			{
				"name": sco.supplied_items[0].name,
				"item_code": rm_item1,
				"rm_item_code": rm_item1,
				"item_name": rm_item1,
				"qty": 10,
				"warehouse": "_Test Warehouse - _TC",
				"rate": 100,
				"stock_uom": frappe.get_cached_value("Item", rm_item1, "stock_uom"),
				"use_serial_batch_fields": 1,
			},
		]
		se = frappe.get_doc(make_rm_stock_entry(sco.name, rm_items))
		se.items[0].subcontracted_item = fg_item
		se.items[0].s_warehouse = "_Test Warehouse - _TC"
		se.items[0].t_warehouse = "_Test Warehouse 1 - _TC"
		se.items[0].use_serial_batch_fields = 1
		se.items[0].batch_no = rm_batch_no
		se.submit()

		self.assertEqual(se.items[0].batch_no, rm_batch_no)
		self.assertEqual(se.items[0].use_serial_batch_fields, 1)

		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 0)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 2
		scr.save()
		scr.submit()

		self.assertEqual(scr.supplied_items[0].consumed_qty, 2)
		self.assertEqual(scr.supplied_items[0].batch_no, rm_batch_no)
		self.assertEqual(get_batch_from_bundle(scr.supplied_items[0].serial_and_batch_bundle), rm_batch_no)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 2
		scr.save()
		scr.submit()

		self.assertEqual(scr.supplied_items[0].consumed_qty, 2)
		self.assertEqual(scr.supplied_items[0].batch_no, rm_batch_no)
		self.assertEqual(get_batch_from_bundle(scr.supplied_items[0].serial_and_batch_bundle), rm_batch_no)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 6
		scr.save()
		scr.submit()

		self.assertEqual(scr.supplied_items[0].consumed_qty, 6)
		self.assertEqual(scr.supplied_items[0].batch_no, rm_batch_no)
		self.assertEqual(get_batch_from_bundle(scr.supplied_items[0].serial_and_batch_bundle), rm_batch_no)

		sco.reload()
		self.assertEqual(sco.status, "Completed")

		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 1)

	def test_change_batch_for_raw_materials(self):
		set_backflush_based_on("BOM")

		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		rm_item1 = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BNGS-.####",
			}
		).name

		bom = make_bom(item=fg_item, raw_materials=[rm_item1])
		second_batch_no = None
		for row in bom.items:
			se = make_stock_entry(
				item_code=row.item_code,
				qty=1,
				target="_Test Warehouse 1 - _TC",
				rate=300,
			)

			se.reload()
			se1 = make_stock_entry(
				item_code=row.item_code,
				qty=1,
				target="_Test Warehouse 1 - _TC",
				rate=300,
			)

			se1.reload()

			second_batch_no = get_batch_from_bundle(se1.items[0].serial_and_batch_bundle)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 1,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.reload()

		scr.supplied_items[0].batch_no = second_batch_no
		scr.supplied_items[0].use_serial_batch_fields = 1
		scr.submit()
		scr.reload()

		batch_no = get_batch_from_bundle(scr.supplied_items[0].serial_and_batch_bundle)
		self.assertEqual(batch_no, second_batch_no)
		self.assertEqual(scr.items[0].rm_cost_per_qty, 300)
		self.assertEqual(scr.items[0].service_cost_per_qty, 100)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_bundle_batch_not_supplied_against_order(self):
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

		set_backflush_based_on("Material Transferred for Subcontract")

		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BNSO-.####",
			}
		).name
		make_bom(item=fg_item, raw_materials=[rm_item])

		supplied_batch, other_batch = (
			get_batch_from_bundle(
				make_stock_entry(item_code=rm_item, qty=5, target="_Test Warehouse - _TC", rate=100)
				.items[0]
				.serial_and_batch_bundle
			)
			for _ in range(2)
		)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 5,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = [
			{
				"name": sco.supplied_items[0].name,
				"item_code": rm_item,
				"rm_item_code": rm_item,
				"item_name": rm_item,
				"qty": 5,
				"warehouse": "_Test Warehouse - _TC",
				"rate": 100,
				"stock_uom": "Nos",
			},
		]
		se = frappe.get_doc(make_rm_stock_entry(sco.name, rm_items))
		se.items[0].subcontracted_item = fg_item
		se.items[0].s_warehouse = "_Test Warehouse - _TC"
		se.items[0].t_warehouse = sco.supplier_warehouse
		se.items[0].use_serial_batch_fields = 1
		se.items[0].batch_no = supplied_batch
		se.submit()

		make_stock_entry(
			item_code=rm_item,
			qty=5,
			source="_Test Warehouse - _TC",
			target=sco.supplier_warehouse,
			batch_no=other_batch,
			use_serial_batch_fields=1,
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.save()

		row = scr.supplied_items[0]
		row.batch_no = None
		row.serial_and_batch_bundle = make_serial_batch_bundle(
			{
				"item_code": rm_item,
				"warehouse": sco.supplier_warehouse,
				"voucher_type": "Subcontracting Receipt",
				"qty": -row.consumed_qty,
				"batches": frappe._dict({other_batch: row.consumed_qty}),
				"type_of_transaction": "Outward",
				"do_not_submit": 1,
			}
		).name

		self.assertRaisesRegex(frappe.ValidationError, "has not been supplied", scr.save)

	def test_bom_required_qty_validation_based_on_bom(self):
		set_backflush_based_on("BOM")
		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 1)

		fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		rm_item1 = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BRQV-.####",
			}
		).name

		make_bom(item=fg_item, raw_materials=[rm_item1], rm_qty=2)
		se = make_stock_entry(
			item_code=rm_item1,
			qty=1,
			target="_Test Warehouse 1 - _TC",
			rate=300,
		)

		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 1,
			},
		]

		sco = get_subcontracting_order(service_items=service_items)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.reload()

		self.assertEqual(scr.supplied_items[0].batch_no, batch_no)
		self.assertEqual(scr.supplied_items[0].consumed_qty, 1)
		self.assertEqual(scr.supplied_items[0].required_qty, 2)

		self.assertRaises(BOMQuantityError, scr.submit)

		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 0)

	def test_bom_required_qty_validation_based_on_transfer(self):
		from erpnext.controllers.subcontracting_controller import (
			make_rm_stock_entry as make_subcontract_transfer_entry,
		)

		set_backflush_based_on("Material Transferred for Subcontract")
		frappe.db.set_single_value("Buying Settings", "validate_consumed_qty", 1)

		item_code = "_Test Subcontracted Validation FG Item 1"
		rm_item1 = make_item(
			properties={
				"is_stock_item": 1,
			}
		).name

		make_subcontracted_item(item_code=item_code, raw_materials=[rm_item1])
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 100,
				"fg_item": item_code,
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(
			service_items=service_items,
			include_exploded_items=0,
		)

		# inward raw material stock
		make_stock_entry(target="_Test Warehouse - _TC", item_code=rm_item1, qty=10, basic_rate=100)

		rm_items = [
			{
				"item_code": item_code,
				"rm_item_code": sco.supplied_items[0].rm_item_code,
				"qty": sco.supplied_items[0].required_qty - 5,
				"warehouse": "_Test Warehouse - _TC",
				"stock_uom": "Nos",
			},
		]

		# transfer partial raw materials
		ste = frappe.get_doc(make_subcontract_transfer_entry(sco.name, rm_items))
		ste.to_warehouse = "_Test Warehouse 1 - _TC"
		ste.save()
		ste.submit()

		scr = make_subcontracting_receipt(sco.name)
		scr.save()

		self.assertRaises(BOMQuantityError, scr.submit)

	def test_supplied_items_follow_changed_accepted_qty(self):
		set_backflush_based_on("BOM")
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 5
		scr.save()

		self.assertEqual(scr.items[0].received_qty, 5)
		self.assertEqual(
			sum(row.consumed_qty for row in scr.supplied_items), sum(row["qty"] for row in rm_items) / 2
		)

	def test_bom_required_qty_validation_over_all_rows(self):
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

		set_backflush_based_on("Material Transferred for Subcontract")
		frappe.db.set_single_value("Buying Settings", "validate_consumed_qty", 1)

		item_code = "_Test Subcontracted Split Rows FG Item"
		rm_item = make_item(properties={"is_stock_item": 1}).name
		make_subcontracted_item(item_code=item_code, raw_materials=[rm_item])
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 100,
				"fg_item": item_code,
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(service_items=service_items, include_exploded_items=0)
		make_stock_entry(target="_Test Warehouse - _TC", item_code=rm_item, qty=10, basic_rate=100)

		ste = frappe.get_doc(make_rm_stock_entry(sco.name))
		ste.to_warehouse = "_Test Warehouse 1 - _TC"
		ste.save()
		ste.submit()

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = scr.items[0].received_qty = 6
		scr.append(
			"items", {**scr.items[0].as_dict(), "name": None, "idx": None, "qty": 4, "received_qty": 4}
		)
		scr.save()

		scr.supplied_items = [row for row in scr.supplied_items if row.reference_name == scr.items[0].name]
		scr.save()

		self.assertRaises(BOMQuantityError, scr.submit)

	def test_transfer_based_backflush_consumes_material_for_rejected_qty(self):
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

		set_backflush_based_on("Material Transferred for Subcontract")

		item_code = "_Test Subcontracted Rejected Qty FG Item"
		rm_item = make_item(properties={"is_stock_item": 1}).name
		make_subcontracted_item(item_code=item_code, raw_materials=[rm_item])
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 100,
				"fg_item": item_code,
				"fg_item_qty": 10,
			},
		]
		sco = get_subcontracting_order(service_items=service_items, include_exploded_items=0)
		make_stock_entry(target="_Test Warehouse - _TC", item_code=rm_item, qty=10, basic_rate=100)

		ste = frappe.get_doc(make_rm_stock_entry(sco.name))
		ste.to_warehouse = "_Test Warehouse 1 - _TC"
		ste.save()
		ste.submit()

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "_Test Warehouse 2 - _TC"
		scr.save()

		self.assertEqual(sum(row.consumed_qty for row in scr.supplied_items), ste.items[0].transfer_qty)

	@ERPNextTestSuite.change_settings("Buying Settings", {"over_transfer_allowance": 20})
	@ERPNextTestSuite.change_settings("Stock Settings", {"over_delivery_receipt_allowance": 20})
	def test_over_receipt(self):
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

		set_backflush_based_on("BOM")

		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		rm_items[0]["qty"] = 2
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		self.assertFalse(frappe.get_doc(make_rm_stock_entry(sco.name)).items)
		row = sco.supplied_items[0]
		doc = frappe.get_doc(make_rm_stock_entry(sco.name, [{**row.as_dict(), "qty": 2}]))
		doc.submit()

		frappe.flags["args"] = {"items": [{"name": sco.items[0].name, "qty": 2}]}
		scr = make_subcontracting_receipt(sco.name)
		self.assertEqual(scr.items[0].qty, 2)
		scr.submit()
		frappe.flags["args"].pop("items", None)

	def test_inventory_dimensions(self):
		"""
		The subcontracting controller resets the supplied items table on each save causing the inventory dimensions to be lost.
		This test ensures that the inventory dimensions are retained on each save.
		"""
		from erpnext.stock.doctype.inventory_dimension.test_inventory_dimension import (
			create_inventory_dimension,
		)

		create_inventory_dimension(
			apply_to_all_doctypes=1,
			dimension_name="Inv Site",
			reference_document="Inv Site",
			document_type="Inv Site",
		)

		set_backflush_based_on("BOM")

		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].inv_site = "Site 1"
		scr.save()

		scr.supplied_items[0].inv_site = "Site 1"
		scr.save()

		self.assertEqual(scr.supplied_items[0].inv_site, "Site 1")

	def test_mandatory_inventory_dimension_of_supplied_items_is_checked_on_submit(self):
		from erpnext.stock.doctype.inventory_dimension.test_inventory_dimension import (
			create_inventory_dimension,
		)

		create_inventory_dimension(
			apply_to_all_doctypes=1,
			dimension_name="Inv Site",
			reference_document="Inv Site",
			document_type="Inv Site",
		)
		set_backflush_based_on("BOM")

		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		dimension = frappe._dict(name="Inv Site", source_fieldname="inv_site", reqd=1)
		with patch(
			"erpnext.controllers.stock_controller.get_mandatory_inventory_dimensions",
			return_value=[dimension],
		):
			scr = make_subcontracting_receipt(sco.name)
			scr.items[0].inv_site = "Site 1"
			scr.save()

			self.assertTrue(scr.supplied_items)
			self.assertRaisesRegex(
				frappe.ValidationError, "is mandatory for the Inventory Dimension", scr.submit
			)

	def make_amount_distributed_receipt_with_rejected_qty(self):
		service_items = [
			{
				"warehouse": "Stores - TCP1",
				"item_code": service_item,
				"qty": 5,
				"rate": rate,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			}
			for service_item, fg_item, rate in (
				("Subcontracted Service Item 7", "Subcontracted Item SA7", 100),
				("Subcontracted Service Item 8", "Subcontracted Item SA8", 300),
			)
		]
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=service_items,
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.distribute_additional_costs_based_on = "Amount"
		scr.items[0].qty = 3
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - TCP1",
				"description": "Test Additional Costs",
				"amount": 3000,
				"base_amount": 3000,
			},
		)
		scr.save()
		scr.submit()
		return scr

	def test_multi_row_return_keeps_original_additional_cost_per_qty(self):
		scr = self.make_amount_distributed_receipt_with_rejected_qty()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		costs_after_save = [row.additional_cost_per_qty for row in scr_return.items]
		scr_return.get_secondary_items(recalculate_rate=True)

		for return_row, original_row, cost_after_save in zip(
			scr_return.items, scr.items, costs_after_save, strict=True
		):
			cost_per_accepted_qty = (
				original_row.additional_cost_per_qty * original_row.received_qty / original_row.qty
			)
			self.assertEqual(flt(cost_after_save, 2), flt(cost_per_accepted_qty, 2))
			self.assertEqual(flt(return_row.additional_cost_per_qty, 2), flt(cost_per_accepted_qty, 2))

	def test_partial_return_of_amount_distributed_receipt_balances_the_ledger(self):
		scr = self.make_amount_distributed_receipt_with_rejected_qty()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items = [scr_return.items[1]]
		scr_return.save()
		scr_return.submit()

		original_row = scr.items[1]
		self.assertEqual(
			flt(scr_return.total_additional_costs, 2),
			flt(-1 * original_row.qty * original_row.additional_cost_per_qty, 2),
		)

	def make_receipt_with_targeted_additional_cost(self):
		"""Two finished good rows of 5 received: 100 spread over both, 300 on the second row only."""
		service_items = [
			{
				"warehouse": "Stores - TCP1",
				"item_code": service_item,
				"qty": 5,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			}
			for service_item, fg_item in (
				("Subcontracted Service Item 7", "Subcontracted Item SA7"),
				("Subcontracted Service Item 8", "Subcontracted Item SA8"),
			)
		]
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=service_items,
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.items[0].process_loss_qty = 0
		cost_row = {"expense_account": "Expenses Included In Valuation - TCP1", "description": "Freight"}
		scr.append("additional_costs", {**cost_row, "amount": 100, "base_amount": 100})
		scr.save()
		scr.append(
			"additional_costs",
			{**cost_row, "amount": 300, "base_amount": 300, "item_row": scr.items[1].name},
		)
		scr.save()
		return scr

	def test_targeted_additional_cost_goes_to_its_row_only(self):
		scr = self.make_receipt_with_targeted_additional_cost()

		self.assertEqual([flt(row.additional_cost_per_qty, 2) for row in scr.items], [10.0, 70.0])

	def test_resave_keeps_amount_based_split_with_targeted_additional_cost(self):
		scr = self.make_receipt_with_targeted_additional_cost()
		scr.distribute_additional_costs_based_on = "Amount"
		scr.save()
		costs = [flt(row.additional_cost_per_qty, 2) for row in scr.items]
		scr.save()

		self.assertEqual([flt(row.additional_cost_per_qty, 2) for row in scr.items], costs)

	def test_amount_based_split_uses_the_qty_saved(self):
		scr = self.make_receipt_with_targeted_additional_cost()
		scr.distribute_additional_costs_based_on = "Amount"
		scr.items[0].qty = 1
		scr.save()
		scr.items[0].qty = 3
		scr.save()

		self.assertEqual([flt(row.additional_cost_per_qty, 2) for row in scr.items], [10.0, 70.0])

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	def test_resave_keeps_amount_based_split_with_a_co_product(self):
		scr = self.make_amount_split_receipt_with_a_co_product()
		# the first save reprices the mapped amounts with the BOM's cost allocation
		scr.save()
		scr.save()
		costs = [flt(row.additional_cost_per_qty, 2) for row in scr.items if row.bom]
		scr.save()

		self.assertEqual([flt(row.additional_cost_per_qty, 2) for row in scr.items if row.bom], costs)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	def test_first_save_keeps_amount_based_split_with_a_co_product(self):
		scr = self.make_amount_split_receipt_with_a_co_product()
		scr.save()
		# the first save adds the secondary rows outside tests
		scr.get_secondary_items(recalculate_rate=True)
		costs = [flt(row.additional_cost_per_qty, 2) for row in scr.items if row.bom]
		scr.save()

		self.assertEqual([flt(row.additional_cost_per_qty, 2) for row in scr.items if row.bom], costs)

	def make_amount_split_receipt_with_a_co_product(self):
		set_backflush_based_on("BOM")
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		service_items = []
		for co_product_allocation in (20, 0):
			fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
			bom = make_bom(
				item=fg_item, raw_materials=[rm_item], rate=100, currency="INR", do_not_submit=True
			)
			if co_product_allocation:
				bom.append(
					"secondary_items",
					{
						"item_code": make_item(properties={"is_stock_item": 1}).name,
						"secondary_item_type": "Co-Product",
						"qty": 1,
						"stock_qty": 1,
						"valuation_type": "% of Component Cost",
						"cost_allocation_per": co_product_allocation,
					},
				)
			bom.save()
			bom.submit()
			service_items.append(
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": 2,
					"rate": 100,
					"fg_item": fg_item,
					"fg_item_qty": 2,
				}
			)
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.distribute_additional_costs_based_on = "Amount"
		scr.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - _TC",
				"description": "Freight",
				"amount": 100,
			},
		)
		return scr

	def test_return_takes_back_targeted_additional_cost_with_its_row(self):
		scr = self.make_receipt_with_targeted_additional_cost()
		scr.submit()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items = [scr_return.items[1]]
		scr_return.save()

		self.assertEqual([row.amount for row in scr_return.additional_costs], [-50.0, -300.0])

	def test_return_spreads_netted_out_additional_costs_by_costing_qty(self):
		scr = self.make_receipt_with_targeted_additional_cost()
		scr.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - TCP1",
				"description": "Discount",
				"amount": -100,
				"base_amount": -100,
			},
		)
		scr.save()
		scr.submit()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items = [scr_return.items[1]]
		scr_return.save()

		# the first row's rejected qty weighs in, as in the original split: 5 of 10, not 5 of 8
		self.assertEqual([row.amount for row in scr_return.additional_costs], [-50.0, -300.0, 50.0])

	def test_additional_cost_cannot_target_a_row_outside_the_receipt(self):
		scr = self.make_receipt_with_targeted_additional_cost()
		scr.additional_costs[1].item_row = "not-a-row"

		self.assertRaises(frappe.ValidationError, scr.save)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"backflush_raw_materials_of_subcontract_based_on": "Material Transferred for Subcontract",
			"validate_consumed_qty": 0,
		},
	)
	def test_combined_accepted_and_rejected_return_with_additional_costs_balances_the_ledger(self):
		service_items = [
			{
				"warehouse": "Stores - TCP1",
				"item_code": "Subcontracted Service Item 7",
				"qty": 5,
				"rate": 100,
				"fg_item": "Subcontracted Item SA7",
				"fg_item_qty": 5,
			}
		]
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=service_items,
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - TCP1",
				"description": "Test Additional Costs",
				"amount": 100,
				"base_amount": 100,
			},
		)
		scr.save()
		scr.submit()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items[0].rejected_qty = -2
		scr_return.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr_return.save()
		scr_return.submit()

		self.assertEqual(flt(scr_return.total_additional_costs, 2), -100)

	def test_return_of_accepted_qty_values_goods_at_receipt_rate(self):
		service_items = [
			{
				"warehouse": "Stores - TCP1",
				"item_code": "Subcontracted Service Item 7",
				"qty": 5,
				"rate": 100,
				"fg_item": "Subcontracted Item SA7",
				"fg_item_qty": 5,
			}
		]
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			service_items=service_items,
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "Finished Goods - TCP1"
		scr.save()
		scr.submit()

		combined_return = make_return_doc("Subcontracting Receipt", scr.name)
		combined_return.items[0].rejected_qty = -2
		combined_return.items[0].rejected_warehouse = "Finished Goods - TCP1"
		combined_return.save()
		self.assertLessEqual(abs(combined_return.items[0].amount), scr.items[0].amount)

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		scr_return.submit()

		self.assertEqual(flt(scr_return.items[0].amount, 2), flt(-1 * scr.items[0].amount, 2))
		stock_adjustment_account = get_default_account(scr.company, STOCK_ADJUSTMENT)
		self.assertFalse(
			[
				gle
				for gle in get_gl_entries("Subcontracting Receipt", scr_return.name)
				if gle.account == stock_adjustment_account
			]
		)

	def test_bom_backflush_return_of_accepted_and_rejected_qty(self):
		set_backflush_based_on("BOM")
		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "_Test Warehouse 2 - _TC"
		scr.save()
		scr.submit()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items[0].rejected_qty = -2
		scr_return.items[0].rejected_warehouse = "_Test Warehouse 2 - _TC"
		scr_return.save()
		scr_return.submit()

		self.assertEqual(scr_return.docstatus, 1)
		self.assertEqual(sum(row.consumed_qty for row in scr_return.supplied_items), -5)

	def test_return_of_rows_sharing_a_raw_material(self):
		set_backflush_based_on("BOM")
		rm_item = make_item(properties={"is_stock_item": 1}).name
		service_items = []
		for service_item, qty in (("Subcontracted Service Item 1", 3), ("Subcontracted Service Item 2", 2)):
			fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
			make_bom(item=fg_item, raw_materials=[rm_item])
			service_items.append(
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": service_item,
					"qty": qty,
					"rate": 100,
					"fg_item": fg_item,
					"fg_item_qty": qty,
				}
			)

		make_stock_entry(item_code=rm_item, qty=5, target="_Test Warehouse 1 - _TC", basic_rate=100)
		sco = get_subcontracting_order(service_items=service_items)
		scr = make_subcontracting_receipt(sco.name)
		scr.save()
		scr.submit()

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.save()
		scr_return.submit()

		self.assertEqual(sum(row.consumed_qty for row in scr_return.supplied_items), -5)

	def test_return_takes_back_additional_costs_that_net_to_zero(self):
		sco = get_subcontracting_order(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		scr = make_subcontracting_receipt(sco.name)
		for description, amount in (("Freight", 100), ("Rebate", -100)):
			scr.append(
				"additional_costs",
				{
					"expense_account": "Expenses Included In Valuation - TCP1",
					"description": description,
					"amount": amount,
					"base_amount": amount,
				},
			)
		scr.save()
		scr.submit()

		scr_return = make_return_subcontracting_receipt(
			scr_name=scr.name, supplier_warehouse=scr.supplier_warehouse
		)

		self.assertEqual([row.amount for row in scr_return.additional_costs], [-100, 100])

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_finished_good_revalued_after_all_supplied_batches(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		set_backflush_based_on("BOM")
		fg_item = make_item(
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SCR-FG-REVAL-.###",
			}
		).name
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SCR-RM-REVAL-.###",
			}
		).name
		service_item = make_item(properties={"is_stock_item": 0}).name
		make_bom(item=fg_item, raw_materials=[rm_item])

		warehouse = "_Test Warehouse - _TC"
		posting_date = add_days(today(), -3)
		receipts = [
			make_purchase_receipt(
				item_code=rm_item, qty=10, rate=rate, warehouse=warehouse, posting_date=posting_date
			)
			for rate in (100, 200)
		]

		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": warehouse,
					"item_code": service_item,
					"qty": 20,
					"rate": 50,
					"fg_item": fg_item,
					"fg_item_qty": 20,
				}
			]
		)
		for receipt in receipts:
			transfer = make_stock_entry(
				item_code=rm_item,
				qty=10,
				source=warehouse,
				target=sco.supplier_warehouse,
				batch_no=get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle),
				purpose="Send to Subcontractor",
				do_not_save=True,
			)
			transfer.subcontracting_order = sco.name
			transfer.items[0].subcontracted_item = fg_item
			transfer.submit()

		scr = make_subcontracting_receipt(sco.name)
		scr.submit()

		# revalue the batch of the last supplied row, the one a repost reaches last
		last_batch = scr.supplied_items[-1].batch_no
		receipt = next(
			r for r in receipts if get_batch_from_bundle(r.items[0].serial_and_batch_bundle) == last_batch
		)
		create_landed_cost_voucher("Purchase Receipt", receipt.name, "_Test Company", charges=500)

		scr.reload()
		fg_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr.name, "item_code": fg_item, "is_cancelled": 0},
			["stock_value_difference", "serial_and_batch_bundle"],
			as_dict=True,
		)
		self.assertEqual(scr.items[0].amount, 4500)
		self.assertEqual(fg_sle.stock_value_difference, 4500)
		self.assertEqual(
			frappe.db.get_value("Serial and Batch Bundle", fg_sle.serial_and_batch_bundle, "total_amount"),
			4500,
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	@ERPNextTestSuite.change_settings("Buying Settings", {"set_valuation_rate_for_rejected_materials": 0})
	def test_rejected_qty_of_batched_finished_good_has_no_value(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		fg_item = make_item(
			"_Test Batched Subcontracted FG Rejected",
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BSFGR-.####",
			},
		).name
		rm_item = make_item("_Test RM Batched Subcontracted FG Rejected", {"is_stock_item": 1}).name
		service_item = make_item("_Test Service Batched Subcontracted FG Rejected", {"is_stock_item": 0}).name
		make_bom(item=fg_item, raw_materials=[rm_item])
		rejected_warehouse = create_warehouse("_Test Rejected Warehouse Batched Subcontracted FG")

		sco = get_subcontracting_order(
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": service_item,
					"qty": 10,
					"rate": 100,
					"fg_item": fg_item,
					"fg_item_qty": 10,
				}
			]
		)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = rejected_warehouse
		scr.save()
		scr.submit()

		rejected_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": scr.name, "warehouse": rejected_warehouse, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(rejected_value, 0)


def make_order_with_two_batches_transferred():
	"""Subcontracting Order for 10 whose raw material was sent in two batches, 5 at 100 and 5 at 300."""
	rm_item = make_item(
		properties={
			"is_stock_item": 1,
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_number_series": "SCR-RM-RET-OWN-.####",
		}
	).name
	fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
	make_bom(item=fg_item, raw_materials=[rm_item])
	sco = get_subcontracting_order(
		service_items=[
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 50,
				"fg_item": fg_item,
				"fg_item_qty": 10,
			}
		]
	)
	rm_item_row = get_rm_items(sco.supplied_items)[0]
	rm_items = [{**rm_item_row, "qty": 5, "rate": 100}, {**rm_item_row, "qty": 5, "rate": 300}]
	itemwise_details = make_stock_in_entry(rm_items=rm_items)
	make_stock_transfer_entry(
		sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
	)
	return sco


def make_draft_return_of_two_batches(qty):
	"""A submitted receipt of make_order_with_two_batches_transferred and its draft return of qty."""
	scr = make_subcontracting_receipt(make_order_with_two_batches_transferred().name)
	scr.submit()
	return scr, make_return_subcontracting_receipt(scr_name=scr.name, qty=qty, do_not_submit=True)


def make_draft_return_of_serial_nos(qty):
	"""A draft return of qty for a submitted receipt of 10 that consumed a serial no raw material."""
	rm_item = make_item(
		properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SCR-RET-SN-.####"}
	).name
	fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
	make_bom(item=fg_item, raw_materials=[rm_item])
	sco = get_subcontracting_order(
		service_items=[
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 10,
				"rate": 50,
				"fg_item": fg_item,
				"fg_item_qty": 10,
			}
		]
	)
	rm_items = get_rm_items(sco.supplied_items)
	itemwise_details = make_stock_in_entry(rm_items=rm_items)
	make_stock_transfer_entry(
		sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
	)
	scr = make_subcontracting_receipt(sco.name)
	scr.submit()
	return make_return_subcontracting_receipt(scr_name=scr.name, qty=qty, do_not_submit=True)


def get_batch_rates(scr_name):
	"""Rate of each raw material batch a receipt or return moved."""
	bundles = frappe.get_all(
		"Subcontracting Receipt Supplied Item", filters={"parent": scr_name}, pluck="serial_and_batch_bundle"
	)
	return dict(
		frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": ("in", bundles)},
			fields=["batch_no", "incoming_rate"],
			as_list=True,
		)
	)


def make_receipt_with_rejected_qty_and_scrap():
	"""Submitted receipt of 1 accepted and 1 rejected finished good whose BOM yields a scrap item."""
	from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

	fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
	service_item = make_item(properties={"is_stock_item": 0}).name
	raw_material = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
	scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name

	bom = make_bom(item=fg_item, raw_materials=[raw_material], rate=100, currency="INR", do_not_submit=True)
	bom.append(
		"secondary_items",
		{
			"item_code": scrap_item,
			"secondary_item_type": "Scrap",
			"stock_qty": 1,
			"valuation_type": "Valuation Rate",
		},
	)
	bom.save()
	bom.submit()

	sco = get_subcontracting_order(
		service_items=[
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": service_item,
				"qty": 2,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": 2,
			}
		]
	)
	rm_items = get_rm_items(sco.supplied_items)
	itemwise_details = make_stock_in_entry(rm_items=rm_items)
	make_stock_transfer_entry(
		sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
	)

	scr = make_subcontracting_receipt(sco.name)
	scr.items[0].qty = 1
	scr.items[0].rejected_qty = 1
	scr.items[0].rejected_warehouse = create_warehouse("_Test Rejected Warehouse Without Secondary Items")
	scr.save()
	# tests skip adding secondary items on save
	scr.get_secondary_items()
	scr.save()
	scr.submit()

	return scr, scrap_item


def make_bom_with_secondary_item(fg_item, quantity=1, secondary_qty=0.5, secondary_item_types=("Scrap",)):
	"""BOM with one raw material per unit and a secondary item of each type."""
	raw_material = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
	secondary_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Nos", "valuation_rate": 10}).name

	bom = make_bom(
		item=fg_item,
		raw_materials=[raw_material],
		rate=100,
		currency="INR",
		quantity=quantity,
		rm_qty=quantity,
		do_not_submit=True,
	)
	for secondary_item_type in secondary_item_types:
		bom.append(
			"secondary_items",
			{
				"item_code": secondary_item,
				"secondary_item_type": secondary_item_type,
				"qty": secondary_qty,
				"stock_qty": secondary_qty,
				"valuation_type": "Valuation Rate",
			},
		)
	bom.save()
	bom.submit()
	return bom


def make_receipt_with_secondary_items(fg_item, qty, process_loss_qty=0):
	"""Submitted receipt for qty of fg_item, with its secondary rows."""
	set_backflush_based_on("BOM")
	service_items = [
		{
			"warehouse": "_Test Warehouse - _TC",
			"item_code": "Subcontracted Service Item 1",
			"qty": qty,
			"rate": 100,
			"fg_item": fg_item,
			"fg_item_qty": qty,
		},
	]
	sco = get_subcontracting_order(service_items=service_items)
	rm_items = get_rm_items(sco.supplied_items)
	itemwise_details = make_stock_in_entry(rm_items=rm_items)
	make_stock_transfer_entry(
		sco_no=sco.name,
		rm_items=rm_items,
		itemwise_details=copy.deepcopy(itemwise_details),
	)
	scr = make_subcontracting_receipt(sco.name)
	scr.items[0].qty = qty - process_loss_qty
	scr.items[0].process_loss_qty = process_loss_qty
	scr.save()
	scr.get_secondary_items()
	scr.save()
	scr.submit()
	return scr


def make_receipt_consuming_transferred_materials(qty, rm_items):
	"""Submitted receipt for qty of a finished good whose BOM needs 1 of the first raw material per unit,
	consuming the qty of each raw material transferred for its order."""
	set_backflush_based_on("Material Transferred for Subcontract")
	company = "_Test Company with perpetual inventory"
	fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
	make_bom(item=fg_item, raw_materials=[next(iter(rm_items))], company=company, currency="INR", rate=100)
	sco = get_subcontracting_order(
		company=company,
		warehouse="Stores - TCP1",
		supplier_warehouse="Work In Progress - TCP1",
		service_items=[
			{
				"warehouse": "Stores - TCP1",
				"item_code": "Subcontracted Service Item 7",
				"qty": qty,
				"rate": 100,
				"fg_item": fg_item,
				"fg_item_qty": qty,
			}
		],
	)
	bom_row = get_rm_items(sco.supplied_items)[0]
	transfer_rows = [{**bom_row, "item_code": item, "qty": item_qty} for item, item_qty in rm_items.items()]
	make_stock_transfer_entry(
		sco_no=sco.name, rm_items=transfer_rows, itemwise_details=make_stock_in_entry(rm_items=transfer_rows)
	)
	scr = make_subcontracting_receipt(sco.name)
	scr.submit()
	return scr


def make_secondary_rows_pre_v16(scr_name):
	"""Secondary rows received before v16 have no bom_secondary_item."""
	frappe.db.set_value(
		"Subcontracting Receipt Item",
		{"parent": scr_name, "bom_secondary_item": ("is", "set")},
		"bom_secondary_item",
		None,
	)


def make_partial_return(scr_name, fg_qty):
	"""Submitted return of fg_qty of the receipt's finished good, saved as outside tests."""
	scr_return = make_return_doc("Subcontracting Receipt", scr_name)
	scr_return.items[0].qty = -fg_qty
	# outside tests, the first save rebuilds the secondary rows
	with patch.object(frappe, "in_test", False):
		scr_return.save()
	scr_return.submit()
	return scr_return


def make_receipt_with_return_below_its_share():
	"""Receipt of 10 finished goods consuming 20 raw materials, with a return of 5 that took back only 5."""
	rm_item = make_item(properties={"is_stock_item": 1}).name
	scr = make_receipt_consuming_transferred_materials(qty=10, rm_items={rm_item: 20})
	submit_return_taking_back(scr.name, qty=-5, consumed_qty=-5)
	return scr


def submit_return_taking_back(scr_name, qty, consumed_qty):
	scr_return = make_return_subcontracting_receipt(scr_name=scr_name, qty=qty, do_not_submit=True)
	scr_return.supplied_items[0].consumed_qty = consumed_qty
	scr_return.save()
	scr_return.submit()


def make_return_of_two_rows(scr_name):
	"""Unsaved return of 2 and 3 finished goods, in two rows of the same receipt row."""
	scr_return = make_return_doc("Subcontracting Receipt", scr_name)
	scr_return.items[0].qty = -2
	scr_return.append("items", scr_return.items[0].as_dict(no_default_fields=True)).qty = -3
	return scr_return


def make_return_subcontracting_receipt(**args):
	args = frappe._dict(args)
	return_doc = make_return_doc("Subcontracting Receipt", args.scr_name)
	if args.supplier_warehouse:
		return_doc.supplier_warehouse = args.supplier_warehouse

	if args.qty:
		for item in return_doc.items:
			item.qty = args.qty

	if not args.do_not_save:
		return_doc.save()
		if not args.do_not_submit:
			return_doc.submit()

	return_doc.load_from_db()
	return return_doc


def make_subcontracted_fg_item(valuation_method):
	properties = {"is_stock_item": 1, "valuation_method": valuation_method}
	rm_item = make_item(properties=properties).name
	fg_item = make_item(properties={**properties, "is_sub_contracted_item": 1}).name
	make_bom(item=fg_item, raw_materials=[rm_item])
	return fg_item


def make_fg_receipt(fg_item, rm_rate, rejected_qty=0):
	"""Receipt of 5 finished goods made from raw materials at `rm_rate`, service rate 30."""
	sco = get_subcontracting_order(
		service_items=[
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 5,
				"rate": 30,
				"fg_item": fg_item,
				"fg_item_qty": 5,
			}
		]
	)
	rm_items = [{**get_rm_items(sco.supplied_items)[0], "qty": 5, "rate": rm_rate}]
	itemwise_details = make_stock_in_entry(rm_items=rm_items)
	make_stock_transfer_entry(
		sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
	)
	scr = make_subcontracting_receipt(sco.name)
	if rejected_qty:
		scr.rejected_warehouse = "_Test Warehouse 1 - _TC"
		scr.items[0].qty = 5 - rejected_qty
		scr.items[0].rejected_qty = rejected_qty
	return scr.submit()


def get_items(**args):
	args = frappe._dict(args)
	return [
		{
			"conversion_factor": 1.0,
			"description": "_Test Item",
			"doctype": "Subcontracting Receipt Item",
			"item_code": "_Test Item",
			"item_name": "_Test Item",
			"parentfield": "items",
			"qty": 5.0,
			"rate": 50.0,
			"received_qty": 5.0,
			"rejected_qty": 0.0,
			"stock_uom": "_Test UOM",
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"cost_center": args.cost_center or "Main - _TC",
		},
		{
			"conversion_factor": 1.0,
			"description": "_Test Item Home Desktop 100",
			"doctype": "Subcontracting Receipt Item",
			"item_code": "_Test Item Home Desktop 100",
			"item_name": "_Test Item Home Desktop 100",
			"parentfield": "items",
			"qty": 5.0,
			"rate": 50.0,
			"received_qty": 5.0,
			"rejected_qty": 0.0,
			"stock_uom": "_Test UOM",
			"warehouse": args.warehouse or "_Test Warehouse 1 - _TC",
			"cost_center": args.cost_center or "Main - _TC",
		},
	]


def set_service_expense_account(service_item):
	service_expense_account = (
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "_Test Service Expense",
				"account_type": "Expense Account",
				"company": "_Test Company with perpetual inventory",
				"is_group": 0,
				"parent_account": "Indirect Expenses - TCP1",
			}
		)
		.insert(ignore_if_duplicate=True)
		.name
	)

	service_item_doc = frappe.get_doc("Item", service_item)
	service_item_doc.append(
		"item_defaults",
		{
			"company": "_Test Company with perpetual inventory",
			"expense_account": service_expense_account,
			"default_warehouse": "Stores - TCP1",
		},
	)
	service_item_doc.save()

	return service_expense_account


def make_service_receipt(service_item, fg_item, qty, rate, fg_item_qty, fg_row_values=None, rows=None):
	service_items = [
		{
			"warehouse": "Stores - TCP1",
			"item_code": service_item,
			"qty": qty,
			"rate": rate,
			"fg_item": fg_item,
			"fg_item_qty": fg_item_qty,
		},
	]
	sco = get_subcontracting_order(
		company="_Test Company with perpetual inventory",
		warehouse="Stores - TCP1",
		supplier_warehouse="Work In Progress - TCP1",
		service_items=service_items,
	)
	rm_items = get_rm_items(sco.supplied_items)
	itemwise_details = make_stock_in_entry(rm_items=rm_items)
	make_stock_transfer_entry(
		sco_no=sco.name,
		rm_items=rm_items,
		itemwise_details=copy.deepcopy(itemwise_details),
	)

	scr = make_subcontracting_receipt(sco.name)
	scr.items[0].update(fg_row_values or {})
	# one finished good row per dict of values
	for values in (rows or [])[1:]:
		scr.append("items", {**scr.items[0].as_dict(), "name": None, "idx": None, **values})
	scr.items[0].update((rows or [{}])[0])
	scr.submit()
	return scr


def get_receipt_stock_value(scr):
	return sum(
		frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": scr.name, "is_cancelled": 0, "actual_qty": (">", 0)},
			pluck="stock_value_difference",
		)
	)


def get_account_balance(account, vouchers):
	entries = frappe.get_all(
		"GL Entry",
		filters={"voucher_no": ("in", vouchers), "account": account, "is_cancelled": 0},
		fields=["debit", "credit"],
	)
	return flt(sum(row.debit - row.credit for row in entries), 2)


def make_receipt_with_scrap(
	valuation_type="Valuation Rate",
	scrap_rate=None,
	co_product_allocation=None,
	do_not_submit=False,
	**order_args,
):
	"""Receipt of 2 finished goods, with 2 scrap valued at 10 unless given a rate, and an optional co-product."""
	set_backflush_based_on("BOM")
	rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
	secondary_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
	fg_item = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
	bom = make_bom(item=fg_item, raw_materials=[rm_item], rate=100, currency="INR", do_not_submit=True)
	bom.append(
		"secondary_items",
		{
			"item_code": secondary_item,
			"secondary_item_type": "Scrap",
			"qty": 1,
			"stock_qty": 1,
			"valuation_type": valuation_type,
		},
	)
	if co_product_allocation:
		bom.append(
			"secondary_items",
			{
				"item_code": make_item(properties={"is_stock_item": 1}).name,
				"secondary_item_type": "Co-Product",
				"qty": 1,
				"stock_qty": 1,
				"valuation_type": "% of Component Cost",
				"cost_allocation_per": co_product_allocation,
			},
		)
	bom.save()
	bom.submit()
	service_items = [
		{
			"warehouse": order_args.get("warehouse", "_Test Warehouse - _TC"),
			"item_code": "Subcontracted Service Item 1",
			"qty": 2,
			"rate": 100,
			"fg_item": fg_item,
			"fg_item_qty": 2,
		}
	]
	sco = get_subcontracting_order(service_items=service_items, **order_args)
	rm_items = get_rm_items(sco.supplied_items)
	itemwise_details = make_stock_in_entry(rm_items=rm_items)
	make_stock_transfer_entry(
		sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
	)
	scr = make_subcontracting_receipt(sco.name)
	scr.save()
	scr.get_secondary_items(recalculate_rate=True)
	if scrap_rate:
		scr.items[1].rate = scrap_rate
	scr.save()
	if not do_not_submit:
		scr.submit()
	return scr


def make_order_with_additional_cost_and_transfer(amount):
	set_backflush_based_on("BOM")
	sco = get_subcontracting_order(do_not_submit=1)
	sco.append(
		"additional_costs",
		{"expense_account": "Cost of Goods Sold - _TC", "description": "Freight", "amount": amount},
	)
	sco.submit()
	rm_items = get_rm_items(sco.supplied_items)
	itemwise_details = make_stock_in_entry(rm_items=rm_items)
	make_stock_transfer_entry(
		sco_no=sco.name,
		rm_items=rm_items,
		itemwise_details=copy.deepcopy(itemwise_details),
	)
	return sco
