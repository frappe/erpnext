# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt
import csv
import io
import json

import frappe
from frappe.utils import add_to_date, flt, getdate, now_datetime, nowdate

from erpnext.controllers.item_variant import create_variant
from erpnext.manufacturing.doctype.production_plan.mapper import sales_order_query
from erpnext.manufacturing.doctype.production_plan.production_plan import (
	get_items_for_material_requests,
	get_sales_orders,
	get_warehouse_list,
)
from erpnext.manufacturing.doctype.production_plan.services.planning_queries import (
	get_pooled_bin_details,
)
from erpnext.manufacturing.doctype.production_plan.services.work_order_quantities import (
	ProductionPlanWorkOrderQuantities,
)
from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_se_from_wo
from erpnext.manufacturing.doctype.work_order.work_order import OverProductionError
from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.item.test_item import create_item, make_item
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
)
from erpnext.stock.doctype.stock_entry.test_stock_entry import make_material_receipt, make_stock_entry
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import StockReservation
from erpnext.stock.utils import InvalidWarehouseCompany
from erpnext.tests.utils import ERPNextTestSuite

MIXED_RESERVATION_SETTINGS = {
	"enable_stock_reservation": 1,
	"auto_reserve_serial_and_batch": 0,
	"auto_create_serial_and_batch_bundle_for_outward": 1,
	"use_serial_batch_fields": 0,
}


class TestProductionPlan(ERPNextTestSuite):
	def setUp(self):
		for item in [
			"Test Production Item 1",
			"Subassembly Item 1",
			"Raw Material Item 1",
			"Raw Material Item 2",
		]:
			create_item(item, valuation_rate=100)

			sr = frappe.db.get_value(
				"Stock Reconciliation Item", {"item_code": item, "docstatus": 1}, "parent"
			)
			if sr:
				sr_doc = frappe.get_doc("Stock Reconciliation", sr)
				sr_doc.cancel()

		create_item("Test Non Stock Raw Material", is_stock_item=0)
		for item, raw_materials in {
			"Subassembly Item 1": ["Raw Material Item 1", "Raw Material Item 2"],
			"Test Production Item 1": [
				"Raw Material Item 1",
				"Subassembly Item 1",
				"Test Non Stock Raw Material",
			],
		}.items():
			if not frappe.db.get_value("BOM", {"item": item}):
				make_bom(item=item, raw_materials=raw_materials)

	def make_unsaved_plan_with_sub_assembly(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		create_nested_bom(
			{"_Test Linked Laptop": {"_Test Linked Board": {"_Test Linked Wire": {}}}}, prefix=""
		)
		plan = create_production_plan(item_code="_Test Linked Laptop", skip_getting_mr_items=1, do_not_save=1)
		plan.get_sub_assembly_items()
		return plan

	def test_sub_assembly_items_fetched_before_save_stay_linked(self):
		plan = self.make_unsaved_plan_with_sub_assembly()
		plan.insert()

		self.assertEqual(
			[row.production_plan_item for row in plan.sub_assembly_items], [plan.po_items[0].name]
		)

	def test_raw_materials_skip_sub_assembly_requested_before_save(self):
		plan = self.make_unsaved_plan_with_sub_assembly()
		plan.sub_assembly_items[0].type_of_manufacturing = "Material Request"

		items = get_items_for_material_requests(plan.as_dict())
		self.assertEqual([d["item_code"] for d in items], ["_Test Linked Board"])

	def test_sub_assemblies_stay_with_row_copied_before_save(self):
		plan = self.make_unsaved_plan_with_sub_assembly()
		plan.sub_assembly_items[0].type_of_manufacturing = "Material Request"
		plan.append("po_items", plan.po_items[0].as_dict(no_default_fields=True))

		items = get_items_for_material_requests(plan.as_dict())
		self.assertEqual(sorted(d["item_code"] for d in items), ["_Test Linked Board", "_Test Linked Wire"])

		plan.insert()
		self.assertEqual(
			[row.production_plan_item for row in plan.sub_assembly_items], [plan.po_items[0].name]
		)

	def test_visualizer_counts_process_loss_as_done(self):
		from erpnext.manufacturing.page.production_plan_visualizer.production_plan_visualizer import (
			get_finished_goods,
		)

		plan = frappe._dict(
			po_items=[frappe._dict(name="row", item_code="Test Production Item 1", planned_qty=10)],
		)
		work_orders = [frappe._dict(production_plan_item="row", qty=10, produced_qty=9, process_loss_qty=1)]

		self.assertEqual(get_finished_goods(plan, work_orders)[0]["pending_qty"], 0)

	def test_production_plan_mr_creation(self):
		"Test if MRs are created for unavailable raw materials."
		pln = create_production_plan(item_code="Test Production Item 1")
		self.assertEqual(len(pln.mr_items), 2)

		for row in pln.mr_items:
			row.db_set("schedule_date", add_to_date(nowdate(), days=10))

		pln.make_material_request()
		pln.reload()
		# Material Requests are created as drafts, so nothing is requested yet.
		self.assertEqual(pln.status, "Submitted")

		material_requests = frappe.get_all(
			"Material Request Item",
			fields=["parent"],
			filters={"production_plan": pln.name},
			as_list=1,
			distinct=True,
		)

		# Both raw materials are purchased without a Sales Order, so they share one Material Request.
		self.assertEqual(len(material_requests), 1)

		for row in material_requests:
			mr_schedule_date = getdate(frappe.db.get_value("Material Request", row[0], "schedule_date"))

			expected_date = getdate(add_to_date(nowdate(), days=10))

			self.assertEqual(mr_schedule_date, expected_date)

		pln.make_work_order()
		work_orders = frappe.get_all(
			"Work Order", fields=["name"], filters={"production_plan": pln.name}, as_list=1
		)

		pln.make_work_order()
		nwork_orders = frappe.get_all(
			"Work Order", fields=["name"], filters={"production_plan": pln.name}, as_list=1
		)

		self.assertEqual(len(work_orders), len(nwork_orders))

		self.assertEqual(len(work_orders), len(pln.po_items))

		for name in material_requests:
			mr = frappe.get_doc("Material Request", name[0])
			if mr.docstatus != 0:
				mr.cancel()

		for name in work_orders:
			mr = frappe.delete_doc("Work Order", name[0])

		pln = frappe.get_doc("Production Plan", pln.name)
		pln.cancel()

	def test_production_plan_material_request_skips_zero_qty_items(self):
		pln = create_production_plan(item_code="Test Production Item 1")
		zero_qty_item, requested_item = pln.mr_items
		zero_qty_item.db_set("quantity", 0)

		pln.make_material_request()

		material_request_items = frappe.get_all(
			"Material Request Item",
			filters={"production_plan": pln.name},
			fields=["item_code", "qty"],
		)
		self.assertEqual(
			material_request_items,
			[{"item_code": requested_item.item_code, "qty": requested_item.quantity}],
		)

	def test_material_request_uses_the_stored_plan_rows(self):
		pln = create_production_plan(item_code="Test Production Item 1")
		stored_qty = {row.name: row.quantity for row in pln.mr_items}

		posted = frappe.get_doc({**pln.as_dict(), "__islocal": 1})
		for row in posted.mr_items:
			row.quantity = 999
		posted.make_material_request()

		requested = frappe.get_all(
			"Material Request Item",
			filters={"production_plan": pln.name},
			fields=["material_request_plan_item", "qty"],
		)
		self.assertEqual({row.material_request_plan_item: row.qty for row in requested}, stored_qty)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Save the Production Plan",
			frappe.new_doc("Production Plan").make_material_request,
		)

	def test_production_plan_start_date(self):
		"Test if Work Order has same Planned Start Date as Prod Plan."
		planned_date = add_to_date(date=None, days=3)
		plan = create_production_plan(item_code="Test Production Item 1", planned_start_date=planned_date)
		plan.make_work_order()

		work_orders = frappe.get_all(
			"Work Order", fields=["name", "planned_start_date"], filters={"production_plan": plan.name}
		)

		self.assertEqual(work_orders[0].planned_start_date, planned_date)

		for wo in work_orders:
			frappe.delete_doc("Work Order", wo.name)

		plan.reload()
		plan.cancel()

	def test_subassembly_work_order_uses_raw_material_default_warehouses(self):
		raw_material_warehouses = {
			make_item(
				properties={
					"is_stock_item": 1,
					"item_defaults": [
						{"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"}
					],
				}
			).name: "_Test Warehouse - _TC",
			make_item(
				properties={
					"is_stock_item": 1,
					"item_defaults": [
						{"company": "_Test Company", "default_warehouse": "_Test Warehouse 1 - _TC"}
					],
				}
			).name: "_Test Warehouse 1 - _TC",
		}
		subassembly_item = make_item(properties={"is_stock_item": 1}).name
		finished_item = make_item(properties={"is_stock_item": 1}).name

		make_bom(item=subassembly_item, raw_materials=raw_material_warehouses)
		make_bom(item=finished_item, raw_materials=[subassembly_item])

		plan = create_production_plan(
			item_code=finished_item,
			warehouse="Finished Goods - _TC",
			sub_assembly_warehouse="Finished Goods - _TC",
			skip_available_sub_assembly_item=1,
			skip_getting_mr_items=1,
			do_not_submit=1,
		)
		plan.get_sub_assembly_items()
		plan.save()
		plan.submit()
		plan.make_work_order()

		work_order_name = frappe.db.get_value(
			"Work Order",
			{"production_plan": plan.name, "production_item": subassembly_item},
		)
		work_order = frappe.get_doc("Work Order", work_order_name)

		self.assertFalse(work_order.source_warehouse)
		self.assertEqual(work_order.fg_warehouse, plan.sub_assembly_warehouse)
		self.assertEqual(
			{row.item_code: row.source_warehouse for row in work_order.required_items},
			raw_material_warehouses,
		)

	def test_production_plan_for_existing_ordered_qty(self):
		"""
		- Enable 'ignore_existing_ordered_qty'.
		- Test if MR Planning table pulls Raw Material Qty even if it is in stock.
		"""
		sr1 = create_stock_reconciliation(
			item_code="Raw Material Item 1", target="_Test Warehouse - _TC", qty=1, rate=110
		)
		sr2 = create_stock_reconciliation(
			item_code="Raw Material Item 2", target="_Test Warehouse - _TC", qty=1, rate=120
		)

		pln = create_production_plan(item_code="Test Production Item 1", ignore_existing_ordered_qty=0)
		self.assertTrue(len(pln.mr_items))
		self.assertEqual(flt(pln.mr_items[0].quantity), 1.0)

		sr1.cancel()
		sr2.cancel()
		pln.cancel()

	def test_projected_qty_cascading_across_multiple_sales_orders(self):
		rm_item = make_item(
			"_Test RM For Cascading",
			{"is_stock_item": 1, "valuation_rate": 100},
		).name

		fg_item_a = make_item(
			"_Test FG A For Cascading",
			{"is_stock_item": 1, "valuation_rate": 200},
		).name

		if not frappe.db.exists("BOM", {"item": fg_item_a, "docstatus": 1}):
			make_bom(item=fg_item_a, raw_materials=[rm_item], rm_qty=1)

		# Stock for RM
		sr = create_stock_reconciliation(item_code=rm_item, target="_Test Warehouse - _TC", qty=1, rate=100)

		# Sales orders
		so1 = make_sales_order(item_code=fg_item_a, qty=1)
		so2 = make_sales_order(item_code=fg_item_a, qty=1)

		# Production plan
		pln = frappe.get_doc(
			{
				"doctype": "Production Plan",
				"company": "_Test Company",
				"posting_date": nowdate(),
				"get_items_from": "Sales Order",
				"ignore_existing_ordered_qty": 1,
			}
		)
		pln.append(
			"sales_orders",
			{
				"sales_order": so1.name,
				"sales_order_date": so1.transaction_date,
				"customer": so1.customer,
				"grand_total": so1.grand_total,
			},
		)
		pln.append(
			"sales_orders",
			{
				"sales_order": so2.name,
				"sales_order_date": so2.transaction_date,
				"customer": so2.customer,
				"grand_total": so2.grand_total,
			},
		)

		pln.get_items()
		pln.insert()

		mr_items = get_items_for_material_requests(pln.as_dict())
		quantities = [d["quantity"] for d in mr_items]
		rm_qty = sum(quantities)

		self.assertEqual(len(mr_items), 2)  # one for each SO
		self.assertEqual(rm_qty, 1, "Cascading failed: total MR qty should be 1 (2 needed - 1 in stock)")
		self.assertEqual(
			quantities,
			[0, 1],
			"Cascading failed: first item should consume stock (qty=0), second should need procurement (qty=1)",
		)

		sr.cancel()

	def test_production_plan_with_non_stock_item(self):
		"Test if MR Planning table includes Non Stock RM."
		pln = create_production_plan(item_code="Test Production Item 1", include_non_stock_items=1)
		self.assertEqual(len(pln.mr_items), 3)
		pln.cancel()

	def test_production_plan_without_multi_level(self):
		"Test MR Planning table for non exploded BOM."
		pln = create_production_plan(item_code="Test Production Item 1", use_multi_level_bom=0)
		self.assertEqual(
			sorted(row.item_code for row in pln.mr_items), ["Raw Material Item 1", "Subassembly Item 1"]
		)
		pln.cancel()

	def test_production_plan_without_multi_level_for_existing_ordered_qty(self):
		"""
		- Disable 'ignore_existing_ordered_qty'.
		- Test if MR Planning table avoids pulling Raw Material Qty as it is in stock for
		non exploded BOM.
		"""
		sr1 = create_stock_reconciliation(
			item_code="Raw Material Item 1", target="_Test Warehouse - _TC", qty=1, rate=130
		)
		sr2 = create_stock_reconciliation(
			item_code="Subassembly Item 1", target="_Test Warehouse - _TC", qty=1, rate=140
		)

		pln = create_production_plan(
			item_code="Test Production Item 1", use_multi_level_bom=0, ignore_existing_ordered_qty=1
		)

		items = []
		for row in pln.mr_items:
			if row.quantity > 0:
				items.append(row.item_code)

		self.assertFalse(len(items))

		pln.cancel()
		sr1.cancel()
		sr2.cancel()

	def test_production_plan_sales_orders(self):
		"Test if previously fulfilled SO (with WO) is pulled into Prod Plan."
		item = "Test Production Item 1"
		so = make_sales_order(item_code=item, qty=1)
		sales_order = so.name
		sales_order_item = so.items[0].name

		pln = frappe.new_doc("Production Plan")
		pln.company = so.company
		pln.get_items_from = "Sales Order"

		pln.append(
			"sales_orders",
			{
				"sales_order": so.name,
				"sales_order_date": so.transaction_date,
				"customer": so.customer,
				"grand_total": so.grand_total,
			},
		)

		pln.get_so_items()
		pln.submit()
		pln.make_work_order()

		work_order = frappe.db.get_value(
			"Work Order",
			{"sales_order": sales_order, "production_plan": pln.name, "sales_order_item": sales_order_item},
			"name",
		)

		wo_doc = frappe.get_doc("Work Order", work_order)
		wo_doc.update({"wip_warehouse": "Work In Progress - _TC", "fg_warehouse": "Finished Goods - _TC"})
		wo_doc.submit()

		so_wo_qty = frappe.db.get_value("Sales Order Item", sales_order_item, "work_order_qty")
		self.assertEqual(so_wo_qty, 1)

		pln = frappe.new_doc("Production Plan")
		pln.update(
			{
				"from_date": so.transaction_date,
				"to_date": so.transaction_date,
				"customer": so.customer,
				"item_code": item,
				"sales_order_status": so.status,
			}
		)
		sales_orders = get_sales_orders(pln) or {}
		sales_orders = [d.get("name") for d in sales_orders if d.get("name") == sales_order]

		self.assertEqual(sales_orders, [])

	def test_donot_allow_to_make_multiple_pp_against_same_so(self):
		item = "Test SO Production Item 1"
		create_item(item)

		raw_material = "Test SO RM Production Item 1"
		create_item(raw_material)

		if not frappe.db.get_value("BOM", {"item": item}):
			make_bom(item=item, raw_materials=[raw_material])

		so = make_sales_order(item_code=item, qty=4)
		pln = frappe.new_doc("Production Plan")
		pln.company = so.company
		pln.get_items_from = "Sales Order"

		pln.append(
			"sales_orders",
			{
				"sales_order": so.name,
				"sales_order_date": so.transaction_date,
				"customer": so.customer,
				"grand_total": so.grand_total,
			},
		)

		pln.get_so_items()
		pln.submit()

		pln = frappe.new_doc("Production Plan")
		pln.company = so.company
		pln.get_items_from = "Sales Order"

		pln.append(
			"sales_orders",
			{
				"sales_order": so.name,
				"sales_order_date": so.transaction_date,
				"customer": so.customer,
				"grand_total": so.grand_total,
			},
		)

		pln.get_so_items()
		self.assertRaises(frappe.ValidationError, pln.save)

	def test_so_based_bill_of_material(self):
		item = "Test SO Production Item 1"
		create_item(item)

		raw_material = "Test SO RM Production Item 1"
		create_item(raw_material)

		bom1 = make_bom(item=item, raw_materials=[raw_material])

		so = make_sales_order(item_code=item, qty=4)

		# Create new BOM and assign to new sales order
		bom2 = make_bom(item=item, raw_materials=[raw_material])
		so2 = make_sales_order(item_code=item, qty=4)

		pln1 = frappe.new_doc("Production Plan")
		pln1.company = so.company
		pln1.get_items_from = "Sales Order"

		pln1.append(
			"sales_orders",
			{
				"sales_order": so.name,
				"sales_order_date": so.transaction_date,
				"customer": so.customer,
				"grand_total": so.grand_total,
			},
		)

		pln1.get_so_items()

		self.assertEqual(pln1.po_items[0].bom_no, bom1.name)

		pln2 = frappe.new_doc("Production Plan")
		pln2.company = so2.company
		pln2.get_items_from = "Sales Order"

		pln2.append(
			"sales_orders",
			{
				"sales_order": so2.name,
				"sales_order_date": so2.transaction_date,
				"customer": so2.customer,
				"grand_total": so2.grand_total,
			},
		)

		pln2.get_so_items()

		self.assertEqual(pln2.po_items[0].bom_no, bom2.name)

	def test_production_plan_with_non_active_bom_item(self):
		item = make_item("Test Production Item 1 for Non Active BOM", {"is_stock_item": 1}).name

		so1 = make_sales_order(item_code=item, qty=1)

		pln = frappe.new_doc("Production Plan")
		pln.company = so1.company
		pln.get_items_from = "Sales Order"
		pln.append(
			"sales_orders",
			{
				"sales_order": so1.name,
				"sales_order_date": so1.transaction_date,
				"customer": so1.customer,
				"grand_total": so1.grand_total,
			},
		)

		pln.get_items()

		self.assertFalse(pln.po_items)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reserved_part_of_sales_order_is_not_planned_again(self):
		fg_item = make_item("_Test FG For Reserved SO Planning", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[make_item("_Test RM For Reserved SO Planning").name])
		make_stock_entry(item_code=fg_item, target="_Test Warehouse - _TC", qty=4, basic_rate=100)
		sales_order = make_sales_order(item_code=fg_item, qty=10)
		sales_order.create_stock_reservation_entries(notify=False)

		def plan_sales_order():
			plan = frappe.new_doc("Production Plan")
			plan.company = sales_order.company
			plan.get_items_from = "Sales Order"
			plan.append("sales_orders", {"sales_order": sales_order.name})
			plan.get_items()
			return plan

		first_plan, second_plan = plan_sales_order(), plan_sales_order()
		self.assertEqual([row.planned_qty for row in first_plan.po_items], [6])
		first_plan.po_items[0].planned_qty = 2
		first_plan.submit()
		self.assertRaisesRegex(frappe.ValidationError, "Only 4.0 Nos is left to plan", second_plan.submit)

		last_plan = plan_sales_order()
		self.assertEqual([row.planned_qty for row in last_plan.po_items], [4])
		last_plan.submit()

		self.assertFalse(plan_sales_order().po_items)
		self.assertFalse(sales_order_query(filters={"company": sales_order.company, "item_code": fg_item}))

	def test_production_plan_combine_items(self):
		"Test combining FG items in Production Plan."
		item = "Test Production Item 1"
		so1 = make_sales_order(item_code=item, qty=1)

		pln = frappe.new_doc("Production Plan")
		pln.company = so1.company
		pln.get_items_from = "Sales Order"
		pln.append(
			"sales_orders",
			{
				"sales_order": so1.name,
				"sales_order_date": so1.transaction_date,
				"customer": so1.customer,
				"grand_total": so1.grand_total,
			},
		)
		so2 = make_sales_order(item_code=item, qty=2)
		pln.append(
			"sales_orders",
			{
				"sales_order": so2.name,
				"sales_order_date": so2.transaction_date,
				"customer": so2.customer,
				"grand_total": so2.grand_total,
			},
		)
		pln.combine_items = 1
		pln.get_items()
		pln.submit()

		self.assertEqual(pln.po_items[0].planned_qty, 3)

		pln.make_work_order()
		work_order = frappe.db.get_value(
			"Work Order",
			{"production_plan_item": pln.po_items[0].name, "production_plan": pln.name},
			"name",
		)

		wo_doc = frappe.get_doc("Work Order", work_order)
		wo_doc.update(
			{
				"wip_warehouse": "Work In Progress - _TC",
			}
		)

		wo_doc.submit()
		so_items = []
		for plan_reference in pln.prod_plan_references:
			so_items.append(plan_reference.sales_order_item)
			so_wo_qty = frappe.db.get_value(
				"Sales Order Item", plan_reference.sales_order_item, "work_order_qty"
			)
			self.assertEqual(so_wo_qty, plan_reference.qty)

		wo_doc.cancel()
		for so_item in so_items:
			so_wo_qty = frappe.db.get_value("Sales Order Item", so_item, "work_order_qty")
			self.assertEqual(so_wo_qty, 0.0)

		pln.reload()
		pln.cancel()

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_combined_plan_skips_references_of_items_without_default_bom(self):
		item = "Test Production Item 1"
		item_with_draft_bom = make_item("_Test PP Combine Item With Draft BOM", {"is_stock_item": 1}).name
		make_bom(item=item_with_draft_bom, raw_materials=["Raw Material Item 1"], do_not_submit=True)
		sales_order = make_sales_order(item_code=item, qty=5, do_not_submit=1)
		for item_code, qty in ((item, 3), (item_with_draft_bom, 2)):
			sales_order.append(
				"items",
				{
					"item_code": item_code,
					"qty": qty,
					"rate": 100,
					"warehouse": sales_order.items[0].warehouse,
				},
			)
		sales_order.submit()

		pln = frappe.new_doc("Production Plan")
		pln.company = sales_order.company
		pln.get_items_from = "Sales Order"
		pln.combine_items = 1
		pln.append("sales_orders", {"sales_order": sales_order.name})
		pln.get_items()

		self.assertEqual(
			[(row.sales_order_item, row.qty) for row in pln.prod_plan_references],
			[(sales_order.items[0].name, 5), (sales_order.items[1].name, 3)],
		)

	def test_combining_fetched_items_keeps_sales_order_links(self):
		item = "Test Production Item 1"
		sales_orders = [make_sales_order(item_code=item, qty=qty) for qty in (5, 3)]

		plan = frappe.new_doc("Production Plan")
		plan.company = sales_orders[0].company
		plan.get_items_from = "Sales Order"
		for sales_order in sales_orders:
			plan.append("sales_orders", {"sales_order": sales_order.name})
		plan.get_items()
		plan.combine_items = 1
		plan.combine_so_items()
		plan.submit()

		so_items = [sales_order.items[0].name for sales_order in sales_orders]
		self.assertCountEqual([row.sales_order_item for row in plan.prod_plan_references], so_items)
		self.assertEqual(
			[frappe.db.get_value("Sales Order Item", name, "production_plan_qty") for name in so_items],
			[5, 3],
		)

	def test_production_plan_subassembly_default_supplier(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		bom_tree_1 = {"Test Laptop": {"Test Motherboard": {"Test Motherboard Wires": {}}}}
		create_nested_bom(bom_tree_1, prefix="")

		item_doc = frappe.get_doc("Item", "Test Motherboard")
		company = "_Test Company"

		item_doc.is_sub_contracted_item = 1
		for row in item_doc.item_defaults:
			if row.company == company and not row.default_supplier:
				row.default_supplier = "_Test Supplier"

		if not item_doc.item_defaults:
			item_doc.append("item_defaults", {"company": company, "default_supplier": "_Test Supplier"})

		item_doc.save()

		plan = create_production_plan(item_code="Test Laptop", use_multi_level_bom=1, do_not_submit=True)
		plan.get_sub_assembly_items()
		plan.set_default_supplier_for_subcontracting_order()

		self.assertEqual(plan.sub_assembly_items[0].supplier, "_Test Supplier")

	def test_production_plan_for_subcontracting_po(self):
		from erpnext.controllers.status_updater import OverAllowanceError
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.subcontracting.doctype.subcontracting_bom.test_subcontracting_bom import (
			create_subcontracting_bom,
		)

		def make_purchase_receipt_from_po(po_doc):
			from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order
			from erpnext.controllers.subcontracting_controller import make_rm_stock_entry
			from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
			from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
				make_subcontracting_receipt,
			)
			from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
				make_purchase_receipt as scr_make_purchase_receipt,
			)

			sco = make_subcontracting_order(po_doc.name)
			sco.supplier_warehouse = "Work In Progress - _TC1"
			sco.items[0].warehouse = "Finished Goods - _TC1"
			sco.submit()
			make_purchase_receipt(
				qty=10,
				item_code="Test Motherboard Wires 1",
				company="_Test Company 1",
				warehouse="Work In Progress - _TC1",
			).submit()
			make_rm_stock_entry(sco.name)
			scr = make_subcontracting_receipt(sco.name)
			scr.submit()
			doc = scr_make_purchase_receipt(scr.name)
			doc.currency = "INR"
			doc.submit()

		fg_item = "Test Motherboard 1"
		bom_tree_1 = {"Test Laptop 1": {fg_item: {"Test Motherboard Wires 1": {}}}}
		create_nested_bom(bom_tree_1, prefix="")

		item_doc = frappe.get_doc("Item", fg_item)
		company = "_Test Company"

		item_doc.is_sub_contracted_item = 1
		for row in item_doc.item_defaults:
			if row.company == company and not row.default_supplier:
				row.default_supplier = "_Test Supplier"

		if not item_doc.item_defaults:
			item_doc.append("item_defaults", {"company": company, "default_supplier": "_Test Supplier"})

		item_doc.save()

		service_item = make_item(properties={"is_stock_item": 0}).name
		create_subcontracting_bom(
			finished_good=fg_item,
			service_item=service_item,
		)

		plan = create_production_plan(
			item_code="Test Laptop 1",
			planned_qty=10,
			use_multi_level_bom=1,
			do_not_submit=True,
			company="_Test Company 1",
			skip_getting_mr_items=True,
		)
		plan.get_sub_assembly_items()
		plan.set_default_supplier_for_subcontracting_order()
		plan.submit()

		self.assertEqual(plan.sub_assembly_items[0].supplier, "_Test Supplier")
		plan.make_work_order()

		po = frappe.db.get_value("Purchase Order Item", {"production_plan": plan.name}, "parent")
		po_doc = frappe.get_doc("Purchase Order", po)
		self.assertEqual(po_doc.supplier, "_Test Supplier")
		self.assertEqual(po_doc.items[0].qty, 10.0)
		self.assertEqual(po_doc.items[0].fg_item_qty, 10.0)
		self.assertEqual(po_doc.items[0].fg_item, fg_item)
		self.assertEqual(po_doc.items[0].item_code, service_item)

		po_doc.items[0].qty = 11
		po_doc.items[0].fg_item_qty = 11

		# Test - 1 : Quantity of item cannot exceed quantity in production plan
		self.assertRaises(OverAllowanceError, po_doc.submit)

		po_doc.cancel()
		po_doc = frappe.copy_doc(po_doc)
		po_doc.items[0].qty = 5
		po_doc.items[0].fg_item_qty = 5
		po_doc.submit()
		make_purchase_receipt_from_po(po_doc)

		plan.reload()
		plan.make_work_order()
		po = frappe.db.get_value("Purchase Order Item", {"production_plan": plan.name}, "parent")
		po_doc = frappe.get_doc("Purchase Order", po)

		# Test - 2 : Quantity of item in new PO should be the available quantity from Production Plan
		self.assertEqual(po_doc.items[0].qty, 5.0)

		po_doc.submit()
		plan.make_work_order()

		# Test - 3 : New POs should not be created since the quantity is already fulfilled
		self.assertEqual(
			frappe.db.count("Purchase Order Item", {"production_plan": plan.name, "docstatus": 1}), 2
		)  # 2 since we have already created and submitted 2 POs

	def test_sales_order_references_for_sub_assembly_items(self):
		"""
		Test that Sales Order and Sales Order Item references in Work Order and Purchase Order
		are correctly propagated from the Production Plan.
		"""

		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		# Setup Test Items & BOM
		fg_item = "Test FG Good Item"
		sub_assembly_item1 = "Test Sub Assembly Item 1"
		sub_assembly_item2 = "Test Sub Assembly Item 2"

		bom_tree = {
			fg_item: {
				sub_assembly_item1: {"Test Raw Material 1": {}},
				sub_assembly_item2: {"Test Raw Material 2": {}},
			}
		}

		create_nested_bom(bom_tree, prefix="")

		# Create Sales Order
		so = make_sales_order(item_code=fg_item, qty=10)
		so_item_row = so.items[0].name

		# Create Production Plan from Sales Order
		production_plan = frappe.new_doc("Production Plan")
		production_plan.company = so.company
		production_plan.get_items_from = "Sales Order"
		production_plan.item_code = fg_item

		production_plan.get_open_sales_orders()
		self.assertEqual(production_plan.sales_orders[0].sales_order, so.name)

		production_plan.get_so_items()

		production_plan.skip_available_sub_assembly_item = 0
		production_plan.get_sub_assembly_items()

		self.assertEqual(len(production_plan.sub_assembly_items), 2)

		# Validate Sales Order references in Sub Assembly Items
		for row in production_plan.sub_assembly_items:
			if row.production_item == sub_assembly_item1:
				row.supplier = "_Test Supplier"
				row.type_of_manufacturing = "Subcontract"

			self.assertEqual(row.sales_order, so.name)
			self.assertEqual(row.sales_order_item, so_item_row)

		# Submit Production Plan
		production_plan.save()
		production_plan.submit()
		production_plan.make_work_order()

		# Validate Purchase Order (Subcontracted Item)
		po_items = frappe.get_all(
			"Purchase Order Item",
			{
				"production_plan": production_plan.name,
				"fg_item": sub_assembly_item1,
			},
			["sales_order", "sales_order_item"],
		)

		self.assertTrue(po_items)
		self.assertEqual(po_items[0].sales_order, so.name)
		self.assertEqual(po_items[0].sales_order_item, so_item_row)

		# Validate Work Order (In-house Item)
		work_orders = frappe.get_all(
			"Work Order",
			{
				"production_plan": production_plan.name,
				"production_item": sub_assembly_item2,
			},
			["sales_order", "sales_order_item"],
		)

		self.assertTrue(work_orders)
		self.assertEqual(work_orders[0].sales_order, so.name)
		self.assertEqual(work_orders[0].sales_order_item, so_item_row)

	def test_production_plan_for_mr_items(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		def setup_item(fg_item):
			item_doc = frappe.get_doc("Item", fg_item)
			company = "_Test Company"

			item_doc.is_sub_contracted_item = 1
			for row in item_doc.item_defaults:
				if row.company == company and not row.default_supplier:
					row.default_supplier = "_Test Supplier"

			if not item_doc.item_defaults:
				item_doc.append("item_defaults", {"company": company, "default_supplier": "_Test Supplier"})

			item_doc.save()

		fg_item = "Test Motherboard 1"
		fg_item_2 = "Test CPU 1"
		bom_tree_1 = {
			"Test Laptop 1": {fg_item: {"Test Motherboard Wires 1": {}}, fg_item_2: {"Test Pins 1": {}}}
		}
		create_nested_bom(bom_tree_1, prefix="")

		setup_item(fg_item)
		setup_item(fg_item_2)

		plan = create_production_plan(
			item_code="Test Laptop 1", planned_qty=10, use_multi_level_bom=1, do_not_submit=True
		)
		plan.get_sub_assembly_items()
		plan.set_default_supplier_for_subcontracting_order()
		plan.submit()

		plan.make_material_request()
		mr_item = frappe.db.get_value("Material Request Item", {"production_plan": plan.name}, "parent")
		mr_doc = frappe.get_doc("Material Request", mr_item)
		mr_doc.submit()
		plan.reload()
		plan.make_material_request()

		# Test 1 : No more MRs should be created as quantity from Production Plan is fulfilled
		self.assertEqual(frappe.db.count("Material Request Item", {"production_plan": plan.name}), 2)

		mr_doc.cancel()
		plan.reload()

		# Test 2 : Requested quantity should be updated in Production Plan on cancellation of MR
		self.assertEqual(plan.mr_items[0].requested_qty, 0)

		plan.make_material_request()
		mr_item = frappe.db.get_value("Material Request Item", {"production_plan": plan.name}, "parent")
		mr_doc = frappe.get_doc("Material Request", mr_item)
		mr_doc.items[0].qty = 5
		mr_doc.submit()
		plan.reload()
		plan.make_material_request()
		mr_item = frappe.db.get_value("Material Request Item", {"production_plan": plan.name}, "parent")
		mr_doc = frappe.get_doc("Material Request", mr_item)

		# Test 3 : Since Item 2 has been fully requested, it should not be included in the new MR by default
		self.assertEqual(len(mr_doc.items), 1)

		# Test 4 : Quantity in new MR should be the available quantity from Production Plan
		self.assertEqual(mr_doc.items[0].qty, 5.0)

		mr_doc.items[0].qty = 6

		# Test 5 : Quantity of item cannot exceed available quantity from Production Plan
		self.assertRaises(frappe.ValidationError, mr_doc.submit)

	def test_consolidated_orders_make_one_row_and_record_planned_qty(self):
		item = "Test Production Item 1"
		first = make_sales_order(item_code=item, qty=5)
		second = make_sales_order(item_code=item, qty=3)

		plan = frappe.new_doc("Production Plan")
		plan.company = first.company
		plan.get_items_from = "Sales Order"
		for order in (first, second):
			plan.append(
				"sales_orders",
				{
					"sales_order": order.name,
					"sales_order_date": order.transaction_date,
					"customer": order.customer,
				},
			)
		plan.combine_items = 1
		plan.get_items()
		plan.submit()

		self.assertEqual([row.planned_qty for row in plan.po_items], [8])
		self.assertEqual(plan.total_planned_qty, 8)
		for order, qty in ((first, 5), (second, 3)):
			self.assertEqual(
				frappe.db.get_value("Sales Order Item", order.items[0].name, "production_plan_qty"), qty
			)

	def test_reduced_consolidated_row_records_only_its_planned_qty(self):
		item = "Test Production Item 1"
		first = make_sales_order(item_code=item, qty=5)
		second = make_sales_order(item_code=item, qty=3)

		plan = frappe.new_doc("Production Plan")
		plan.company = first.company
		plan.get_items_from = "Sales Order"
		for order in (first, second):
			plan.append(
				"sales_orders",
				{
					"sales_order": order.name,
					"sales_order_date": order.transaction_date,
					"customer": order.customer,
				},
			)
		plan.combine_items = 1
		plan.get_items()
		plan.po_items[0].planned_qty = 4
		plan.submit()

		for order, qty in ((first, 4), (second, 0)):
			self.assertEqual(
				frappe.db.get_value("Sales Order Item", order.items[0].name, "production_plan_qty"), qty
			)

	def test_consolidated_plan_keeps_sales_order_on_rows_it_does_not_combine(self):
		item = "Test Production Item 1"
		single_order_item = make_item("_Test PP Single Order Item", {"is_stock_item": 1}).name
		make_bom(item=single_order_item, raw_materials=["Raw Material Item 1"])
		first = make_sales_order(item_code=item, qty=5)
		second = make_sales_order(item_code=item, qty=3, do_not_submit=1)
		second.append(
			"items",
			{"item_code": single_order_item, "qty": 2, "rate": 100, "warehouse": second.items[0].warehouse},
		)
		second.submit()

		plan = frappe.new_doc("Production Plan")
		plan.company = first.company
		plan.get_items_from = "Sales Order"
		plan.combine_items = 1
		for order in (first, second):
			plan.append("sales_orders", {"sales_order": order.name})
		plan.get_items()

		self.assertEqual(
			{row.item_code: row.sales_order for row in plan.po_items},
			{item: "", single_order_item: second.name},
		)
		raw_materials = get_items_for_material_requests(plan.as_dict())
		self.assertFalse([row["sales_order"] for row in raw_materials if row["sales_order"]])
		self.assertEqual(len(raw_materials), len({row["item_code"] for row in raw_materials}))

		plan.submit()
		plan.make_work_order()
		work_order = frappe.get_doc(
			"Work Order", {"production_plan": plan.name, "production_item": single_order_item}
		)
		self.assertEqual(work_order.sales_order, second.name)
		work_order.wip_warehouse = "Work In Progress - _TC"
		work_order.submit()
		self.assertEqual(frappe.db.get_value("Sales Order Item", second.items[1].name, "work_order_qty"), 2)

	def test_draft_request_in_another_unit_counts_in_plan_units(self):
		from erpnext.stock.doctype.item.test_item import make_item

		raw_material = make_item(
			properties={"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 10}]}
		)
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[raw_material.name], rm_qty=100)
		plan = frappe.get_doc(
			{
				"doctype": "Production Plan",
				"company": "_Test Company",
				"posting_date": nowdate(),
				"po_items": [
					{
						"item_code": fg_item,
						"bom_no": bom.name,
						"planned_qty": 1,
						"warehouse": "_Test Warehouse - _TC",
					}
				],
				"mr_items": [
					{
						"item_code": raw_material.name,
						"quantity": 10,
						"uom": "Box",
						"conversion_factor": 10,
						"warehouse": "_Test Warehouse - _TC",
						"material_request_type": "Purchase",
					}
				],
			}
		).submit()
		plan.make_material_request()

		draft = frappe.get_doc(
			"Material Request",
			frappe.db.get_value(
				"Material Request Item", {"material_request_plan_item": plan.mr_items[0].name}, "parent"
			),
		)
		draft.items[0].update({"uom": raw_material.stock_uom, "conversion_factor": 1, "qty": 10})
		draft.save()

		plan.make_material_request()
		requested = frappe.get_all(
			"Material Request Item",
			filters={"material_request_plan_item": plan.mr_items[0].name, "parent": ("!=", draft.name)},
			fields=["qty", "uom"],
		)
		self.assertEqual([(row.qty, row.uom) for row in requested], [(9, "Box")])

	def test_remaining_request_in_a_whole_number_unit_is_rounded_up(self):
		from erpnext.stock.doctype.item.test_item import make_item

		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 1)
		raw_material = make_item(
			properties={"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 10}]}
		)
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[raw_material.name], rm_qty=100)
		plan = frappe.get_doc(
			{
				"doctype": "Production Plan",
				"company": "_Test Company",
				"posting_date": nowdate(),
				"po_items": [
					{
						"item_code": fg_item,
						"bom_no": bom.name,
						"planned_qty": 1,
						"warehouse": "_Test Warehouse - _TC",
					}
				],
				"mr_items": [
					{
						"item_code": raw_material.name,
						"quantity": 10,
						"uom": "Box",
						"conversion_factor": 10,
						"warehouse": "_Test Warehouse - _TC",
						"material_request_type": "Purchase",
					}
				],
			}
		).submit()
		plan.make_material_request()
		draft = frappe.get_doc(
			"Material Request",
			frappe.db.get_value(
				"Material Request Item", {"material_request_plan_item": plan.mr_items[0].name}, "parent"
			),
		)
		draft.items[0].update({"uom": raw_material.stock_uom, "conversion_factor": 1, "qty": 5})
		draft.save()

		plan.make_material_request()

		requested = frappe.get_all(
			"Material Request Item",
			filters={"material_request_plan_item": plan.mr_items[0].name, "parent": ("!=", draft.name)},
			pluck="qty",
		)
		self.assertEqual(requested, [10])

	def test_material_request_is_not_planned_twice(self):
		from erpnext.stock.doctype.material_request.test_material_request import make_material_request

		request = make_material_request(
			item_code="Test Production Item 1", qty=10, uom="Nos", material_request_type="Manufacture"
		)

		def plan_from_request(planned_qty=None):
			plan = frappe.new_doc("Production Plan")
			plan.company = request.company
			plan.get_items_from = "Material Request"
			plan.append("material_requests", {"material_request": request.name})
			plan.get_items()
			if planned_qty:
				plan.po_items[0].planned_qty = planned_qty
			return plan

		first = plan_from_request(planned_qty=6)
		first.submit()

		second = plan_from_request()
		self.assertEqual([row.planned_qty for row in second.po_items], [4])

		second.get_pending_material_requests()
		self.assertIn(request.name, [row.material_request for row in second.material_requests])

		second.po_items[0].planned_qty = 4
		second.submit()
		third = frappe.new_doc("Production Plan")
		third.company = request.company
		third.get_items_from = "Material Request"
		third.get_pending_material_requests()
		self.assertNotIn(request.name, [row.material_request for row in third.material_requests])

	def test_manufacture_request_in_another_uom_keeps_its_pending_qty(self):
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.stock.doctype.material_request.test_material_request import make_material_request

		fg_item = make_item(
			"_Test FG For MR UOM Planning",
			{"is_stock_item": 1, "stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": 12}]},
		).name
		make_bom(item=fg_item, raw_materials=[make_item("_Test RM For MR UOM Planning").name])
		request = make_material_request(
			item_code=fg_item, qty=2, uom="Box", conversion_factor=12, material_request_type="Manufacture"
		)

		work_order = make_wo_order_test_record(item=fg_item, qty=12, stock_uom="Kg", do_not_save=1)
		work_order.material_request = request.name
		work_order.material_request_item = request.items[0].name
		work_order.submit()

		plan = frappe.new_doc("Production Plan")
		plan.company = request.company
		plan.get_items_from = "Material Request"
		plan.get_pending_material_requests()
		self.assertIn(request.name, [row.material_request for row in plan.material_requests])

		plan.set("material_requests", [{"material_request": request.name}])
		plan.get_items()
		self.assertEqual([row.planned_qty for row in plan.po_items], [12])

	def test_raw_materials_keep_their_own_default_warehouse(self):
		warehouses = {
			"_Test PP Default WH RM 1": "Stores - _TC",
			"_Test PP Default WH RM 2": "Finished Goods - _TC",
		}
		for item_code, warehouse in warehouses.items():
			make_item(
				item_code,
				{
					"is_stock_item": 1,
					"item_defaults": [{"company": "_Test Company", "default_warehouse": warehouse}],
				},
			)
		fg_item = make_item("_Test PP Default WH FG", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=list(warehouses), currency="INR")

		plan = create_production_plan(
			item_code=fg_item, planned_qty=1, skip_getting_mr_items=True, do_not_submit=1
		)
		items = get_items_for_material_requests(plan.as_dict())

		self.assertEqual({row.get("item_code"): row.get("warehouse") for row in items}, warehouses)

	def test_sub_assembly_rows_are_not_requested_as_raw_materials(self):
		rm_items = [
			make_item(f"_Test PP Planned Sub RM {idx}", {"is_stock_item": 1}).name for idx in range(3)
		]
		subcontracted = make_item(
			"_Test PP Planned Sub Subcontracted", {"is_stock_item": 1, "is_sub_contracted_item": 1}
		).name
		in_house = make_item(
			"_Test PP Planned Sub In House",
			{"is_stock_item": 1, "default_material_request_type": "Material Transfer"},
		).name
		make_bom(item=subcontracted, raw_materials=[rm_items[1]], currency="INR")
		make_bom(item=in_house, raw_materials=[rm_items[2]], currency="INR")
		fg_item = make_item("_Test PP Planned Sub FG", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[subcontracted, in_house, rm_items[0]], currency="INR")

		plan = create_production_plan(
			item_code=fg_item, planned_qty=1, skip_getting_mr_items=True, do_not_submit=1
		)
		plan.get_sub_assembly_items()
		plan.include_subcontracted_items = 0
		items = get_items_for_material_requests(plan.as_dict())

		self.assertEqual(sorted(row.get("item_code") for row in items), sorted([rm_items[0], rm_items[2]]))

	def test_do_not_explode_line_of_a_planned_sub_assembly_is_requested(self):
		rm_item = make_item("_Test PP Unplanned Line RM", {"is_stock_item": 1}).name
		subcontracted = make_item(
			"_Test PP Unplanned Line Subcontracted", {"is_stock_item": 1, "is_sub_contracted_item": 1}
		).name
		in_house = make_item("_Test PP Unplanned Line In House", {"is_stock_item": 1}).name
		make_bom(item=subcontracted, raw_materials=[rm_item], currency="INR")
		make_bom(item=in_house, raw_materials=[subcontracted], currency="INR")
		fg_item = make_item("_Test PP Unplanned Line FG", {"is_stock_item": 1}).name
		fg_bom = make_bom(
			item=fg_item, raw_materials=[in_house, subcontracted], currency="INR", do_not_save=True
		)
		fg_bom.items[1].do_not_explode = 1
		fg_bom.insert()
		fg_bom.submit()

		plan = create_production_plan(
			item_code=fg_item, planned_qty=1, skip_getting_mr_items=True, do_not_submit=1
		)
		plan.get_sub_assembly_items()
		plan.include_subcontracted_items = 0
		items = get_items_for_material_requests(plan.as_dict())

		self.assertEqual([row.get("item_code") for row in items], [subcontracted])

	def test_raw_materials_cover_finished_good_process_loss(self):
		rm_item = make_item("_Test PP FG Loss RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		fg_item = make_item("_Test PP FG Loss FG", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		make_bom(item=fg_item, raw_materials=[rm_item], process_loss_percentage=20, currency="INR")

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=80,
			consider_process_loss=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		items = get_items_for_material_requests(plan.as_dict())

		self.assertEqual(
			[(row.get("item_code"), row.get("required_bom_qty")) for row in items], [(rm_item, 100)]
		)

	def test_raw_materials_cover_sub_assembly_process_loss(self):
		rm_item = make_item("_Test PP Loss RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		sub_item = make_item("_Test PP Loss Sub", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		fg_item = make_item("_Test PP Loss FG", {"is_stock_item": 1}).name
		make_bom(item=sub_item, raw_materials=[rm_item], process_loss_percentage=20, currency="INR")
		make_bom(item=fg_item, raw_materials=[sub_item], currency="INR")

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=80,
			consider_process_loss=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		plan.po_items[0].include_exploded_items = 1
		items = get_items_for_material_requests(plan.as_dict())

		self.assertEqual(
			[(row.get("item_code"), row.get("required_bom_qty")) for row in items], [(rm_item, 100)]
		)

	def test_plan_ignores_process_loss_unless_considered(self):
		rm_item = make_item("_Test PP Ignored Loss RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		sub_item = make_item("_Test PP Ignored Loss Sub", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		fg_item = make_item("_Test PP Ignored Loss FG", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		make_bom(item=sub_item, raw_materials=[rm_item], process_loss_percentage=20, currency="INR")
		make_bom(item=fg_item, raw_materials=[sub_item], process_loss_percentage=20, currency="INR")

		plan = create_production_plan(
			item_code=fg_item, planned_qty=80, stock_uom="Kg", skip_getting_mr_items=True, do_not_submit=1
		)
		plan.get_sub_assembly_items()
		plan.save()

		self.assertEqual(plan.po_items[0].process_loss_percentage, 0)
		self.assertEqual(
			(plan.sub_assembly_items[0].qty, plan.sub_assembly_items[0].process_loss_percentage), (80, 0)
		)
		plan.po_items[0].include_exploded_items = 1
		items = get_items_for_material_requests(plan.as_dict())
		self.assertEqual(
			[(row.get("item_code"), row.get("required_bom_qty")) for row in items], [(rm_item, 80)]
		)

	def test_whole_number_sub_assembly_rounds_up_for_process_loss(self):
		rm_item = make_item("_Test PP Whole Loss RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		sub_item = make_item("_Test PP Whole Loss Sub", {"is_stock_item": 1, "stock_uom": "Nos"}).name
		fg_item = make_item("_Test PP Whole Loss FG", {"is_stock_item": 1}).name
		make_bom(
			item=sub_item, raw_materials=[rm_item], quantity=10, process_loss_percentage=10, currency="INR"
		)
		make_bom(item=fg_item, raw_materials=[sub_item], currency="INR")

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=10,
			consider_process_loss=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		plan.get_sub_assembly_items()

		row = plan.sub_assembly_items[0]
		order_qty = ProductionPlanWorkOrderQuantities.get_order_qty(row, "production_plan_sub_assembly_item")
		self.assertEqual((row.qty, order_qty), (10, 12))

	def test_whole_number_sub_assembly_rounds_up_without_process_loss(self):
		rm_item = make_item("_Test PP Whole Ratio RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		sub_item = make_item("_Test PP Whole Ratio Sub", {"is_stock_item": 1, "stock_uom": "Nos"}).name
		fg_item = make_item("_Test PP Whole Ratio FG", {"is_stock_item": 1}).name
		make_bom(item=sub_item, raw_materials=[rm_item], currency="INR")
		make_bom(item=fg_item, raw_materials=[sub_item], quantity=10, rm_qty=3, currency="INR")

		plan = create_production_plan(
			item_code=fg_item, planned_qty=5, skip_getting_mr_items=True, do_not_submit=1
		)
		plan.get_sub_assembly_items()

		self.assertEqual(plan.sub_assembly_items[0].qty, 2)

	def test_transfer_type_raw_material_stays_in_stock_uom(self):
		rm_item = make_item(
			"_Test PP Transfer Box RM",
			{
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"purchase_uom": "Box",
				"default_material_request_type": "Material Transfer",
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 10}],
			},
		).name
		fg_item = make_item("_Test PP Transfer Box FG", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=15, currency="INR")

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=1,
			for_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		row = get_items_for_material_requests(plan.as_dict())[0]

		self.assertEqual((row.get("quantity"), row.get("uom"), row.get("conversion_factor")), (15, "Nos", 1))

	def test_whole_number_purchase_uom_is_rounded_after_conversion(self):
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 1)
		rm_item = make_item(
			"_Test PP Whole Box RM",
			{
				"is_stock_item": 1,
				"stock_uom": "Kg",
				"purchase_uom": "Box",
				"uoms": [{"uom": "Kg", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 10}],
			},
		).name
		fg_item = make_item("_Test PP Whole Box FG", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=15, currency="INR")

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=1,
			for_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		row = get_items_for_material_requests(plan.as_dict())[0]

		self.assertEqual((row.get("quantity"), row.get("uom"), row.get("conversion_factor")), (2, "Box", 10))

	def test_purchase_uom_without_a_whole_stock_qty_is_requested_in_stock_uom(self):
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 0)
		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)
		rm_item = make_item(
			"_Test PP Fraction Box RM",
			{
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"purchase_uom": "Box",
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
			},
		).name
		fg_item = make_item("_Test PP Fraction Box FG", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=13, currency="INR")

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=1,
			for_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		row = get_items_for_material_requests(plan.as_dict())[0]

		self.assertEqual((row.get("quantity"), row.get("uom"), row.get("conversion_factor")), (13, "Nos", 1))

	def make_box_item(self):
		"""A Material Transfer item stocked in Nos and bought in Boxes of 12 Nos."""
		return make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"purchase_uom": "Box",
				"default_material_request_type": "Material Transfer",
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
			},
		).name

	def make_plan_row_saved_with_purchase_uom(self, rm_item, qty=13):
		"""A submitted plan whose row for `qty` Nos of `rm_item` is saved as `qty` Box at conversion factor 1."""
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=qty, currency="INR")
		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=1,
			warehouse="_Test Warehouse - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		plan.for_warehouse = "Stores - _TC"
		plan.set("mr_items", get_items_for_material_requests(plan.as_dict()))
		plan.submit()
		# rows saved before #60628 kept the stock qty under the purchase UOM
		frappe.db.set_value(
			"Material Request Plan Item", plan.mr_items[0].name, {"uom": "Box", "conversion_factor": 1}
		)
		return plan

	def make_legacy_request_of_one_box(self, plan):
		"""A submitted Material Request for 1 Box of the plan row, counted as the updater before #60628 did."""
		row = plan.mr_items[0]
		mr = frappe.new_doc("Material Request")
		mr.update(
			{
				"material_request_type": "Material Transfer",
				"company": plan.company,
				"schedule_date": nowdate(),
			}
		)
		mr.append(
			"items",
			{
				"item_code": row.item_code,
				"qty": 1,
				"uom": "Box",
				"schedule_date": nowdate(),
				"warehouse": row.warehouse,
				"production_plan": plan.name,
				"material_request_plan_item": row.name,
			},
		)
		mr.submit()
		# the updater before #60628 counted the Material Request qty: 1 Box
		frappe.db.set_value("Material Request Plan Item", row.name, "requested_qty", 1)
		frappe.db.set_value("Production Plan", plan.name, "status", "Submitted")

	def assert_patched_plan_requests_stock_uom(self, plan):
		from erpnext.patches.v16_0.set_stock_uom_on_plan_rows_without_conversion import execute

		execute()
		plan.make_material_request()

		requested = frappe.get_all(
			"Material Request Item",
			filters={"production_plan": plan.name},
			fields=["qty", "uom", "stock_qty"],
		)
		self.assertEqual([(row.qty, row.uom, row.stock_qty) for row in requested], [(13, "Nos", 13)])

	def test_patch_sets_stock_uom_on_plan_rows_saved_with_purchase_uom(self):
		rm_item = self.make_box_item()

		self.assert_patched_plan_requests_stock_uom(self.make_plan_row_saved_with_purchase_uom(rm_item))

	def test_patch_sets_stock_uom_on_plan_rows_of_a_variant_with_the_template_uom(self):
		template = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"has_variants": 1,
				"attributes": [{"attribute": "Test Size"}],
				"default_material_request_type": "Material Transfer",
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
			},
		).name
		variant = create_variant(template, {"Test Size": "Large"})
		variant.insert()

		self.assert_patched_plan_requests_stock_uom(self.make_plan_row_saved_with_purchase_uom(variant.name))

	def test_patch_rebuilds_requested_qty_of_plan_rows_saved_with_purchase_uom(self):
		from erpnext.patches.v16_0.set_stock_uom_on_plan_rows_without_conversion import execute

		plan = self.make_plan_row_saved_with_purchase_uom(self.make_box_item())
		self.make_legacy_request_of_one_box(plan)

		execute()

		self.assertEqual(
			frappe.db.get_value("Material Request Plan Item", plan.mr_items[0].name, "requested_qty"), 12
		)

	def test_plan_with_all_raw_materials_in_stock_is_not_material_requested(self):
		rm_item = make_item("_Test PP All In Stock RM", {"is_stock_item": 1}).name
		fg_item = make_item("_Test PP All In Stock FG", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], currency="INR")
		make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=100, basic_rate=100)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=10,
			for_warehouse="Stores - _TC",
			ignore_existing_ordered_qty=1,
		)

		self.assertEqual([row.quantity for row in plan.mr_items], [0])
		self.assertEqual(frappe.db.get_value("Production Plan", plan.name, "status"), "Submitted")

	def test_patch_marks_a_plan_requested_in_full_as_material_requested(self):
		from erpnext.patches.v16_0.set_stock_uom_on_plan_rows_without_conversion import execute

		plan = self.make_plan_row_saved_with_purchase_uom(self.make_box_item(), qty=12)
		self.make_legacy_request_of_one_box(plan)

		execute()

		self.assertEqual(frappe.db.get_value("Production Plan", plan.name, "status"), "Material Requested")

	def test_download_raw_materials_shows_uom_of_required_qty(self):
		rm_item = make_item(
			"_Test PP Download Box RM",
			{
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"purchase_uom": "Box",
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 10}],
			},
		).name
		fg_item = make_item("_Test PP Download Box FG", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1, currency="INR")

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=50,
			for_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		header, row = download_raw_material_rows(plan)[:2]

		self.assertEqual((row[header.index("Required Qty")], row[header.index("UOM")]), ("5", "Box"))

	def test_download_raw_materials_merges_transfer_and_purchase_in_one_uom(self):
		rm_item = make_item(
			"_Test PP Download Merge RM",
			{
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"purchase_uom": "Box",
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 10}],
			},
		).name
		fg_item = make_item("_Test PP Download Merge FG", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1, currency="INR")
		make_stock_entry(item_code=rm_item, target="Finished Goods - _TC", qty=20, rate=100)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=50,
			for_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		# 20 Nos transferred from Finished Goods and 3 Box purchased
		header, row = download_raw_material_rows(plan, warehouses=[{"warehouse": "Finished Goods - _TC"}])[:2]

		self.assertEqual((flt(row[header.index("Required Qty")]), row[header.index("UOM")]), (50, "Nos"))
		self.assertEqual(flt(row[header.index("Required Qty as per BOM")]), 50)

	def test_transfer_is_taken_off_the_shortage_before_rounding_to_purchase_uom(self):
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"purchase_uom": "Box",
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 10}],
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1, currency="INR")
		make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=3, rate=100)
		make_stock_entry(item_code=rm_item, target="Finished Goods - _TC", qty=7, rate=100)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=50,
			for_warehouse="Stores - _TC",
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		items = get_items_for_material_requests(
			plan.as_dict(), warehouses=[{"warehouse": "Finished Goods - _TC"}]
		)

		# 47 short: 7 transferred, 40 Nos (4 Box) purchased
		self.assertEqual(
			[(d["material_request_type"], d["quantity"], d["uom"]) for d in items],
			[("Material Transfer", 7, "Nos"), ("Purchase", 4, "Box")],
		)

	def test_transfer_rounds_up_to_a_whole_stock_uom(self):
		rm_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1, quantity=3, currency="INR")
		make_stock_entry(item_code=rm_item, target="Finished Goods - _TC", qty=10, rate=100)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=5,
			for_warehouse="Stores - _TC",
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		items = get_items_for_material_requests(
			plan.as_dict(), warehouses=[{"warehouse": "Finished Goods - _TC"}]
		)

		# 5 / 3 = 1.667 Nos short, rounded up to 2
		self.assertEqual(
			[(d["material_request_type"], d["quantity"], d["uom"]) for d in items],
			[("Material Transfer", 2, "Nos")],
		)

	def test_download_raw_materials_puts_other_warehouse_qty_under_its_columns(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1, currency="INR")
		make_stock_entry(item_code=rm_item, target="Finished Goods - _TC", qty=7, rate=100)
		frappe.db.set_value(
			"Bin", {"item_code": rm_item, "warehouse": "Finished Goods - _TC"}, "planned_qty", 4
		)

		plan = create_production_plan(
			item_code=fg_item, planned_qty=50, skip_getting_mr_items=True, do_not_submit=1
		)
		header, item_row, warehouse_row = download_raw_material_rows(plan)[:3]

		self.assertEqual(flt(item_row[header.index("Planned Qty")]), 4)
		self.assertEqual(warehouse_row[header.index("Warehouse")], "Finished Goods - _TC")
		self.assertEqual(flt(warehouse_row[header.index("Available Qty In Hand")]), 7)
		self.assertEqual(flt(warehouse_row[header.index("Planned Qty")]), 4)

	def test_download_without_for_warehouse_counts_transfer_stock_once(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		# no default warehouse, so availability is checked across all warehouses
		frappe.db.delete("Item Default", {"parent": rm_item})
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2, currency="INR")
		make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=7, rate=100)
		make_stock_entry(item_code=rm_item, target="Work In Progress - _TC", qty=5, rate=100)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=10,
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		header, item_row = download_raw_material_rows(
			plan, warehouses=[{"warehouse": "Work In Progress - _TC"}]
		)[:2]

		# 7 in Stores is available: 5 transferred from Work In Progress and 8 bought
		self.assertEqual(flt(item_row[header.index("Required Qty")]), 13)

	def test_transfer_counts_stock_of_selected_default_warehouse(self):
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"item_defaults": [{"company": "_Test Company", "default_warehouse": "Stores - _TC"}],
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], currency="INR")
		make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=7, rate=100)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=5,
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		items = get_items_for_material_requests(
			plan.as_dict(), warehouses=[{"warehouse": "Stores - _TC"}], get_parent_warehouse_data=True
		)

		# 7 in Stores covers the 5 needed
		self.assertFalse(items)

	def test_no_transfer_from_receiving_warehouse_to_itself(self):
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"item_defaults": [{"company": "_Test Company", "default_warehouse": "Stores - _TC"}],
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2, currency="INR")
		make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=7, rate=100)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=10,
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		items = get_items_for_material_requests(
			plan.as_dict(), warehouses=[{"warehouse": "Stores - _TC"}], get_parent_warehouse_data=True
		)

		# 7 of the 20 needed is already in Stores, so only 13 is bought
		self.assertEqual(
			[(d["material_request_type"], d.get("from_warehouse"), d["quantity"]) for d in items],
			[("Purchase", None, 13)],
		)

	def test_receiving_warehouse_does_not_crowd_out_transfer_stock(self):
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"item_defaults": [{"company": "_Test Company", "default_warehouse": "Stores - _TC"}],
			}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2, currency="INR")
		make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=7, rate=100)
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=20, rate=100)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=10,
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		items = get_items_for_material_requests(
			plan.as_dict(),
			warehouses=[{"warehouse": "Stores - _TC"}, {"warehouse": "_Test Warehouse - _TC"}],
			get_parent_warehouse_data=True,
		)

		# Stores is listed first, but the 13 short is all transferred from _Test Warehouse
		self.assertEqual(
			[(d["material_request_type"], d.get("from_warehouse"), d["quantity"]) for d in items],
			[("Material Transfer", "_Test Warehouse - _TC", 13)],
		)

	def test_selected_item_group_warehouse_counts_as_available(self):
		item_group = frappe.get_doc(
			{
				"doctype": "Item Group",
				"item_group_name": "_Test PP Receiving Group",
				"parent_item_group": "All Item Groups",
				"item_group_defaults": [{"company": "_Test Company", "default_warehouse": "Stores - _TC"}],
			}
		).insert()
		rm_item = make_item(properties={"is_stock_item": 1, "item_group": item_group.name}).name
		# no item default, so the item group's Stores receives the material
		frappe.db.delete("Item Default", {"parent": rm_item})
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2, currency="INR")
		make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=7, rate=100)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=10,
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		items = get_items_for_material_requests(
			plan.as_dict(), warehouses=[{"warehouse": "Stores - _TC"}], get_parent_warehouse_data=True
		)

		# 7 of the 20 needed is already in Stores, so only 13 is bought
		self.assertEqual(
			[(d["material_request_type"], d["warehouse"], d["quantity"]) for d in items],
			[("Purchase", "Stores - _TC", 13)],
		)

	def test_requested_sub_assembly_components_are_not_requested(self):
		for item in (
			"_Test PP Bought SA RM",
			"_Test PP Bought SA RM 2",
			"_Test PP Bought SA",
			"_Test PP Bought SA FG",
		):
			make_item(item, {"is_stock_item": 1})
		make_bom(item="_Test PP Bought SA", raw_materials=["_Test PP Bought SA RM"], rm_qty=2, currency="INR")
		make_bom(
			item="_Test PP Bought SA FG",
			raw_materials=["_Test PP Bought SA", "_Test PP Bought SA RM 2"],
			currency="INR",
		)

		plan = create_production_plan(
			item_code="_Test PP Bought SA FG",
			planned_qty=5,
			for_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		plan.get_sub_assembly_items()
		for row in plan.sub_assembly_items:
			row.type_of_manufacturing = "Material Request"
		plan.save()

		items = get_items_for_material_requests(plan.as_dict())
		self.assertEqual(
			sorted((row.get("item_code"), row.get("quantity")) for row in items),
			[("_Test PP Bought SA", 5), ("_Test PP Bought SA RM 2", 5)],
		)

	def test_requested_sub_assembly_gets_item_default_warehouse(self):
		make_item("_Test PP Default WH SA RM", {"is_stock_item": 1})
		make_item(
			"_Test PP Default WH SA",
			{
				"is_stock_item": 1,
				"item_defaults": [{"company": "_Test Company", "default_warehouse": "Stores - _TC"}],
			},
		)
		make_item("_Test PP Default WH FG", {"is_stock_item": 1})
		make_bom(item="_Test PP Default WH SA", raw_materials=["_Test PP Default WH SA RM"], currency="INR")
		make_bom(item="_Test PP Default WH FG", raw_materials=["_Test PP Default WH SA"], currency="INR")

		plan = create_production_plan(
			item_code="_Test PP Default WH FG", planned_qty=5, skip_getting_mr_items=True, do_not_submit=1
		)
		plan.get_sub_assembly_items()
		for row in plan.sub_assembly_items:
			row.type_of_manufacturing = "Material Request"
		plan.save()

		items = get_items_for_material_requests(plan.as_dict())
		self.assertEqual(
			[(row.get("item_code"), row.get("warehouse")) for row in items],
			[("_Test PP Default WH SA", "Stores - _TC")],
		)

	def test_sub_assembly_bought_for_one_row_is_still_made_for_another(self):
		for item in (
			"_Test PP Mixed SA RM",
			"_Test PP Mixed RM",
			"_Test PP Mixed SA",
			"_Test PP Mixed FG 1",
			"_Test PP Mixed FG 2",
		):
			make_item(item, {"is_stock_item": 1})
		make_bom(item="_Test PP Mixed SA", raw_materials=["_Test PP Mixed SA RM"], rm_qty=2, currency="INR")
		boms = [
			make_bom(item=fg, raw_materials=["_Test PP Mixed SA", "_Test PP Mixed RM"], currency="INR")
			for fg in ("_Test PP Mixed FG 1", "_Test PP Mixed FG 2")
		]

		plan = create_production_plan(
			item_code="_Test PP Mixed FG 1",
			planned_qty=5,
			for_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		plan.append(
			"po_items",
			{
				"item_code": "_Test PP Mixed FG 2",
				"bom_no": boms[1].name,
				"planned_qty": 5,
				"warehouse": plan.po_items[0].warehouse,
				"planned_start_date": plan.po_items[0].planned_start_date,
			},
		)
		plan.save()
		plan.get_sub_assembly_items()
		for row in plan.sub_assembly_items:
			if row.production_plan_item == plan.po_items[0].name:
				row.type_of_manufacturing = "Material Request"
		plan.save()

		items = get_items_for_material_requests(plan.as_dict())
		quantities = {}
		for row in items:
			quantities[row.get("item_code")] = quantities.get(row.get("item_code"), 0) + row.get("quantity")
		self.assertEqual(
			quantities,
			{"_Test PP Mixed SA": 5, "_Test PP Mixed SA RM": 10, "_Test PP Mixed RM": 10},
		)

	def test_exploded_row_keeps_sub_assemblies_it_does_not_explode(self):
		make_item("_Test PP Kept SA RM", {"is_stock_item": 1})
		make_item("_Test PP Kept SA RM 2", {"is_stock_item": 1})
		make_item(
			"_Test PP Kept SA", {"is_stock_item": 1, "default_material_request_type": "Material Transfer"}
		)
		make_item("_Test PP Kept SA FG", {"is_stock_item": 1})
		make_bom(item="_Test PP Kept SA", raw_materials=["_Test PP Kept SA RM"], currency="INR")
		make_bom(
			item="_Test PP Kept SA FG",
			raw_materials=["_Test PP Kept SA", "_Test PP Kept SA RM 2"],
			rm_qty=2,
			currency="INR",
		)

		plan = create_production_plan(
			item_code="_Test PP Kept SA FG",
			planned_qty=1,
			for_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		plan.include_subcontracted_items = 0
		plan.po_items[0].include_exploded_items = 1

		items = get_items_for_material_requests(plan.as_dict())
		self.assertEqual(
			sorted((row.get("item_code"), row.get("quantity")) for row in items),
			[("_Test PP Kept SA", 2), ("_Test PP Kept SA RM 2", 2)],
		)

	def test_material_request_is_made_from_the_stored_plan_rows(self):
		import json

		from frappe.handler import run_doc_method

		plan = create_production_plan(
			item_code="Test Production Item 1", for_warehouse="_Test Warehouse - _TC"
		)
		stored = {row.item_code: row.quantity for row in plan.mr_items}

		posted = plan.as_dict()
		posted["mr_items"] = [dict(posted["mr_items"][0], item_code="_Test Item", quantity=999)]
		frappe.local.request = frappe._dict(method="POST")
		self.addCleanup(delattr, frappe.local, "request")
		frappe.local.response = frappe._dict(docs=[])
		run_doc_method("make_material_request", docs=json.dumps(posted, default=str))

		requested = frappe.get_all(
			"Material Request Item", filters={"production_plan": plan.name}, fields=["item_code", "qty"]
		)
		self.assertEqual({row.item_code: row.qty for row in requested}, stored)

	def test_consolidated_orders_get_the_work_order_qty_in_order(self):
		item = "Test Production Item 1"
		first = make_sales_order(item_code=item, qty=5)
		second = make_sales_order(item_code=item, qty=3)

		plan = frappe.new_doc("Production Plan")
		plan.company = first.company
		plan.get_items_from = "Sales Order"
		for order in (first, second):
			plan.append(
				"sales_orders",
				{
					"sales_order": order.name,
					"sales_order_date": order.transaction_date,
					"customer": order.customer,
				},
			)
		plan.combine_items = 1
		plan.get_items()
		plan.submit()
		plan.make_work_order()

		draft = frappe.get_doc("Work Order", {"production_plan": plan.name, "docstatus": 0})
		draft.wip_warehouse = "Work In Progress - _TC"
		draft.qty = 4
		other = frappe.copy_doc(draft)
		draft.submit()

		def work_order_qty():
			return [
				frappe.db.get_value("Sales Order Item", order.items[0].name, "work_order_qty")
				for order in (first, second)
			]

		self.assertEqual(work_order_qty(), [4, 0])
		other.submit()
		self.assertEqual(work_order_qty(), [5, 3])
		draft.cancel()
		self.assertEqual(work_order_qty(), [4, 0])

	def test_repeated_create_does_not_duplicate_drafts(self):
		plan = create_production_plan(
			item_code="Test Production Item 1", for_warehouse="_Test Warehouse - _TC"
		)

		plan.make_work_order()
		plan.make_work_order()
		self.assertEqual(frappe.db.count("Work Order", {"production_plan": plan.name, "docstatus": 0}), 1)

		plan.reload()
		plan.submit_material_request = 0
		plan.make_material_request()
		plan.reload()
		plan.submit_material_request = 0
		plan.make_material_request()
		requested = frappe.get_all(
			"Material Request Item",
			filters={"production_plan": plan.name},
			fields=["material_request_plan_item", "qty"],
		)
		self.assertEqual(
			{row.material_request_plan_item: row.qty for row in requested},
			{row.name: row.quantity for row in plan.mr_items},
		)
		self.assertEqual(len(requested), len(plan.mr_items))

	def test_closed_plan_creates_no_documents(self):
		plan = create_production_plan(
			item_code="Test Production Item 1", for_warehouse="_Test Warehouse - _TC"
		)
		plan.set_status(close=True)
		plan.reload()

		self.assertRaises(frappe.InvalidStatusError, plan.make_work_order)
		self.assertRaises(frappe.InvalidStatusError, plan.make_material_request)
		self.assertFalse(frappe.db.exists("Work Order", {"production_plan": plan.name}))

	def test_subcontract_purchase_order_fills_ordered_qty(self):
		make_item("_Test PP Subcontract RM", {"is_stock_item": 1})
		sub_item = make_item(
			"_Test PP Subcontract SA", {"is_stock_item": 1, "is_sub_contracted_item": 1}
		).name
		fg_item = make_item("_Test PP Subcontract FG", {"is_stock_item": 1}).name
		service_item = make_item("_Test PP Subcontract Service", {"is_stock_item": 0}).name
		sub_bom = make_bom(item=sub_item, raw_materials=["_Test PP Subcontract RM"], currency="INR")
		make_bom(item=fg_item, raw_materials=[sub_item], rm_qty=2, currency="INR")
		if not frappe.db.exists("Subcontracting BOM", {"finished_good": sub_item, "is_active": 1}):
			frappe.get_doc(
				{
					"doctype": "Subcontracting BOM",
					"finished_good": sub_item,
					"finished_good_qty": 1,
					"finished_good_bom": sub_bom.name,
					"service_item": service_item,
					"service_item_qty": 1,
					"is_active": 1,
				}
			).insert()

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=5,
			sub_assembly_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		plan.get_sub_assembly_items()
		for row in plan.sub_assembly_items:
			row.type_of_manufacturing = "Subcontract"
			row.supplier = "_Test Supplier"
		plan.submit()
		plan.make_work_order()

		purchase_order = frappe.db.get_value("Purchase Order Item", {"production_plan": plan.name}, "parent")
		frappe.get_doc("Purchase Order", purchase_order).submit()

		row = frappe.db.get_value(
			"Production Plan Sub Assembly Item",
			plan.sub_assembly_items[0].name,
			["ordered_qty", "received_qty"],
			as_dict=True,
		)
		self.assertEqual((row.ordered_qty, row.received_qty), (10, 0))

	def test_visualizer_shows_subcontracted_sub_assembly_received_qty(self):
		from erpnext.manufacturing.page.production_plan_visualizer.production_plan_visualizer import (
			get_plan_overview,
		)
		from erpnext.manufacturing.report.production_plan_summary.production_plan_summary import (
			execute as execute_summary,
		)
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import (
			make_subcontract_return,
			make_subcontract_return_against_rejected_warehouse,
		)

		plan, po, sco = make_plan_with_subcontracted_sub_assembly()

		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 3
		scr.items[0].rejected_qty = 1
		scr.items[0].rejected_warehouse = "_Test Rejected Warehouse - _TC"
		scr.items[0].process_loss_qty = 1
		scr.submit()

		# Subcontracting Receipt does not update the Purchase Order Item's received_qty
		self.assertEqual(frappe.db.get_value("Purchase Order Item", po.items[0].name, "received_qty"), 0)

		# rejected and process loss qty are not counted as produced
		sub_assembly = get_plan_overview(plan.name)["sub_assemblies"][0]
		self.assertEqual(sub_assembly["produced_qty"], 3)
		self.assertEqual(sub_assembly["pending_qty"], 2)
		self.assertEqual(sub_assembly["documents"][0]["produced_qty"], 3)
		summary = execute_summary(frappe._dict(production_plan=plan.name))[1]
		self.assertEqual(
			next(r for r in summary if r.get("document_type") == "Purchase Order")["produced_qty"], 3
		)

		# returning accepted qty reduces the produced qty
		scr_return = make_subcontract_return(scr.name)
		scr_return.items[0].qty = -1
		scr_return.items[0].received_qty = -1
		scr_return.submit()

		sub_assembly = get_plan_overview(plan.name)["sub_assemblies"][0]
		self.assertEqual(sub_assembly["produced_qty"], 2)
		self.assertEqual(sub_assembly["pending_qty"], 3)

		# returning rejected qty does not change the produced qty
		make_subcontract_return_against_rejected_warehouse(scr.name).submit()

		sub_assembly = get_plan_overview(plan.name)["sub_assemblies"][0]
		self.assertEqual(sub_assembly["produced_qty"], 2)
		self.assertEqual(sub_assembly["pending_qty"], 3)

	def test_subcontracting_receipt_sets_the_accepted_sub_assembly_received_qty(self):
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)
		from erpnext.subcontracting.doctype.subcontracting_receipt.mapper import make_purchase_receipt

		plan, _po, sco = make_plan_with_subcontracted_sub_assembly()
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 4
		scr.items[0].rejected_qty = 1
		scr.items[0].rejected_warehouse = "_Test Rejected Warehouse - _TC"
		scr.submit()

		def get_received_qty():
			return frappe.db.get_value(
				"Production Plan Sub Assembly Item", plan.sub_assembly_items[0].name, "received_qty"
			)

		self.assertEqual(get_received_qty(), 4)

		# the service Purchase Receipt leaves it as it is
		purchase_receipt = make_purchase_receipt(scr.name)
		purchase_receipt.submit()
		self.assertEqual(get_received_qty(), 4)
		purchase_receipt.cancel()
		self.assertEqual(get_received_qty(), 4)

		scr.reload()
		scr.cancel()
		self.assertEqual(get_received_qty(), 0)

	def test_partial_material_request_keeps_the_plan_open_for_requests(self):
		plan = create_production_plan(
			item_code="Test Production Item 1", planned_qty=10, for_warehouse="_Test Warehouse - _TC"
		)
		plan.submit_material_request = 0
		plan.make_material_request()

		request = frappe.get_doc(
			"Material Request",
			frappe.db.get_value("Material Request Item", {"production_plan": plan.name}, "parent"),
		)
		request.items = request.items[:1]
		request.items[0].qty = 4
		request.submit()

		self.assertNotEqual(frappe.db.get_value("Production Plan", plan.name, "status"), "Material Requested")

	def test_combined_bought_sub_assembly_skips_components_for_every_finished_good(self):
		for item in (
			"_Test PP Comb SA RM",
			"_Test PP Comb RM 2",
			"_Test PP Comb SA",
			"_Test PP Comb FG 1",
			"_Test PP Comb FG 2",
		):
			make_item(item, {"is_stock_item": 1})
		make_bom(item="_Test PP Comb SA", raw_materials=["_Test PP Comb SA RM"], currency="INR")
		for fg in ("_Test PP Comb FG 1", "_Test PP Comb FG 2"):
			make_bom(item=fg, raw_materials=["_Test PP Comb SA", "_Test PP Comb RM 2"], currency="INR")

		plan = create_production_plan(
			item_code="_Test PP Comb FG 1",
			planned_qty=2,
			for_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		plan.append(
			"po_items",
			{
				**plan.po_items[0].as_dict(),
				"name": None,
				"item_code": "_Test PP Comb FG 2",
				"bom_no": frappe.db.get_value("Item", "_Test PP Comb FG 2", "default_bom"),
				"planned_qty": 3,
			},
		)
		plan.combine_sub_items = 1
		plan.get_sub_assembly_items()
		for row in plan.sub_assembly_items:
			row.type_of_manufacturing = "Material Request"
		plan.save()

		items = get_items_for_material_requests(plan.as_dict())
		self.assertNotIn("_Test PP Comb SA RM", [row.get("item_code") for row in items])

	def test_combined_bought_sub_assembly_keeps_in_house_rows_of_another_bom(self):
		for item in (
			"_Test PP CombB SA",
			"_Test PP CombB RM 1",
			"_Test PP CombB RM 2",
			"_Test PP CombB FG 1",
			"_Test PP CombB FG 2",
		):
			make_item(item, {"is_stock_item": 1})
		bought_bom = make_bom(item="_Test PP CombB SA", raw_materials=["_Test PP CombB RM 1"], currency="INR")
		in_house_bom = make_bom(
			item="_Test PP CombB SA", raw_materials=["_Test PP CombB RM 2"], currency="INR"
		)
		for fg, sa_bom in (("_Test PP CombB FG 1", bought_bom), ("_Test PP CombB FG 2", in_house_bom)):
			fg_bom = make_bom(item=fg, raw_materials=["_Test PP CombB SA"], currency="INR", do_not_save=1)
			fg_bom.items[0].bom_no = sa_bom.name
			fg_bom.insert()
			fg_bom.submit()

		plan = create_production_plan(
			item_code="_Test PP CombB FG 1",
			planned_qty=1,
			for_warehouse="Stores - _TC",
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		plan.append(
			"po_items",
			{
				**plan.po_items[0].as_dict(),
				"name": None,
				"item_code": "_Test PP CombB FG 2",
				"bom_no": frappe.db.get_value("BOM", {"item": "_Test PP CombB FG 2", "docstatus": 1}),
			},
		)
		plan.combine_sub_items = 1
		plan.get_sub_assembly_items()
		for row in plan.sub_assembly_items:
			if row.bom_no == bought_bom.name:
				row.type_of_manufacturing = "Material Request"
		plan.save()

		items = [row.get("item_code") for row in get_items_for_material_requests(plan.as_dict())]
		self.assertIn("_Test PP CombB RM 2", items)
		self.assertNotIn("_Test PP CombB RM 1", items)

	def test_exploded_branch_follows_the_bom_selected_on_the_line(self):
		for item in (
			"_Test PP Line SA",
			"_Test PP Line SA RM",
			"_Test PP Line SA2",
			"_Test PP Line RM A",
			"_Test PP Line RM B",
			"_Test PP Line FG",
		):
			make_item(item, {"is_stock_item": 1})
		make_bom(item="_Test PP Line SA", raw_materials=["_Test PP Line SA RM"], currency="INR")
		selected_bom = make_bom(
			item="_Test PP Line SA2", raw_materials=["_Test PP Line RM B"], currency="INR"
		)
		make_bom(item="_Test PP Line SA2", raw_materials=["_Test PP Line RM A"], currency="INR")
		fg_bom = make_bom(
			item="_Test PP Line FG",
			raw_materials=["_Test PP Line SA", "_Test PP Line SA2"],
			currency="INR",
			do_not_save=1,
		)
		fg_bom.items[1].bom_no = selected_bom.name
		fg_bom.insert()
		fg_bom.submit()

		plan = create_production_plan(
			item_code="_Test PP Line FG",
			planned_qty=1,
			for_warehouse="Stores - _TC",
			include_subcontracted_items=1,
			skip_getting_mr_items=True,
			do_not_submit=1,
		)
		plan.po_items[0].bom_no = fg_bom.name
		plan.get_sub_assembly_items()
		for row in plan.sub_assembly_items:
			if row.production_item == "_Test PP Line SA":
				row.type_of_manufacturing = "Material Request"
		plan.save()

		items = [row.get("item_code") for row in get_items_for_material_requests(plan.as_dict())]
		self.assertIn("_Test PP Line RM B", items)
		self.assertNotIn("_Test PP Line RM A", items)

	def test_do_not_explode_line_is_requested_without_subcontracted_items(self):
		properties = {"is_stock_item": 1, "default_material_request_type": "Purchase"}
		rm_item = make_item(properties=properties).name
		sub_assembly_rm = make_item(properties=properties).name
		sub_assembly = make_item(properties=properties).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=sub_assembly, raw_materials=[sub_assembly_rm], rm_qty=2, currency="INR")
		fg_bom = make_bom(item=fg_item, raw_materials=[sub_assembly, rm_item], currency="INR", do_not_save=1)
		fg_bom.items[0].do_not_explode = 1
		fg_bom.insert()
		fg_bom.submit()

		plan = create_production_plan(
			item_code=fg_item, planned_qty=1, skip_getting_mr_items=True, do_not_submit=1
		)
		items = get_items_for_material_requests(plan.as_dict())

		self.assertEqual(
			sorted((row.get("item_code"), row.get("quantity")) for row in items),
			sorted([(sub_assembly, 1), (rm_item, 1)]),
		)

	def test_do_not_explode_line_is_not_merged_with_an_exploded_line(self):
		properties = {"is_stock_item": 1, "default_material_request_type": "Purchase"}
		sub_assembly_rm = make_item(properties=properties).name
		sub_assembly = make_item(properties=properties).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=sub_assembly, raw_materials=[sub_assembly_rm], rm_qty=2, currency="INR")
		fg_bom = make_bom(
			item=fg_item, raw_materials=[sub_assembly, sub_assembly], currency="INR", do_not_save=1
		)
		fg_bom.items[0].do_not_explode = 1
		fg_bom.insert()
		fg_bom.submit()

		plan = create_production_plan(
			item_code=fg_item, planned_qty=1, skip_getting_mr_items=True, do_not_submit=1
		)
		items = get_items_for_material_requests(plan.as_dict())

		self.assertEqual(
			sorted((row.get("item_code"), row.get("quantity")) for row in items),
			sorted([(sub_assembly, 1), (sub_assembly_rm, 2)]),
		)

	def test_do_not_explode_line_is_not_merged_with_a_phantom_line(self):
		properties = {"is_stock_item": 1, "default_material_request_type": "Purchase"}
		sub_assembly_rm = make_item(properties=properties).name
		phantom_rm = make_item(properties=properties).name
		sub_assembly = make_item(properties=properties).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=sub_assembly, raw_materials=[sub_assembly_rm], currency="INR")
		phantom_bom = make_bom(item=sub_assembly, raw_materials=[phantom_rm], currency="INR", do_not_save=1)
		phantom_bom.is_phantom_bom = 1
		phantom_bom.is_default = 0
		phantom_bom.insert()
		phantom_bom.submit()
		fg_bom = make_bom(
			item=fg_item, raw_materials=[sub_assembly, sub_assembly], currency="INR", do_not_save=1
		)
		fg_bom.items[0].bom_no = phantom_bom.name
		fg_bom.items[1].do_not_explode = 1
		fg_bom.insert()
		fg_bom.submit()

		plan = create_production_plan(
			item_code=fg_item, planned_qty=1, skip_getting_mr_items=True, do_not_submit=1
		)
		plan.po_items[0].include_exploded_items = 0
		items = get_items_for_material_requests(plan.as_dict())

		self.assertEqual(
			sorted((row.get("item_code"), row.get("quantity")) for row in items),
			sorted([(sub_assembly, 1), (phantom_rm, 1)]),
		)

	def test_production_plan_combine_subassembly(self):
		"""
		Test combining Sub assembly items belonging to the same BOM in Prod Plan.
		1) Red-Car -> Wheel (sub assembly) > BOM-WHEEL-001
		2) Green-Car -> Wheel (sub assembly) > BOM-WHEEL-001
		"""
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		bom_tree_1 = {"Red-Car": {"Wheel": {"Rubber": {}}}}
		bom_tree_2 = {"Green-Car": {"Wheel": {"Rubber": {}}}}

		parent_bom_1 = create_nested_bom(bom_tree_1, prefix="")
		parent_bom_2 = create_nested_bom(bom_tree_2, prefix="")

		# make sure both boms use same subassembly bom
		subassembly_bom = parent_bom_1.items[0].bom_no
		frappe.db.set_value("BOM Item", parent_bom_2.items[0].name, "bom_no", subassembly_bom)

		plan = create_production_plan(item_code="Red-Car", use_multi_level_bom=1, do_not_save=True)
		plan.append(
			"po_items",
			{  # Add Green-Car to Prod Plan
				"use_multi_level_bom": 1,
				"item_code": "Green-Car",
				"bom_no": frappe.db.get_value("Item", "Green-Car", "default_bom"),
				"planned_qty": 1,
				"planned_start_date": now_datetime(),
			},
		)
		plan.get_sub_assembly_items()
		self.assertEqual(len(plan.sub_assembly_items), 2)

		plan.combine_sub_items = 1
		plan.get_sub_assembly_items()

		self.assertEqual(len(plan.sub_assembly_items), 1)  # check if sub-assembly items merged
		self.assertEqual(plan.sub_assembly_items[0].qty, 2.0)
		self.assertEqual(plan.sub_assembly_items[0].stock_qty, 2.0)
		self.assertEqual(plan.sub_assembly_items[0].required_qty, 2.0)

		# sub-assemblies go to the plan's sub-assembly warehouse, so a row warehouse does not split them
		plan.po_items[0].warehouse = "Finished Goods - _TC"
		plan.get_sub_assembly_items()
		self.assertEqual(len(plan.sub_assembly_items), 1)

	def test_consolidated_subassembly_required_qty_with_projected_stock(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		rm_item = make_item(properties={"is_stock_item": 1}).name
		subassembly = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=subassembly, raw_materials=[rm_item])
		warehouse = create_warehouse("Consolidated Sub Assembly Warehouse", company="_Test Company")
		make_stock_entry(item_code=subassembly, qty=750, rate=100, target=warehouse)
		plan = self._plan_with_shared_raw_material(subassembly, qty_per_order=1000)
		plan.sub_assembly_warehouse = warehouse

		for consider_projected_qty in (0, 1):
			with self.subTest(consider_projected_qty=consider_projected_qty):
				plan.skip_available_sub_assembly_item = consider_projected_qty
				plan.combine_sub_items = 0
				plan.get_sub_assembly_items()
				self.assertEqual([row.required_qty for row in plan.sub_assembly_items], [1000, 1000])
				self.assertEqual(
					[row.qty for row in plan.sub_assembly_items],
					[250, 1000] if consider_projected_qty else [1000, 1000],
				)

				plan.combine_sub_items = 1
				plan.get_sub_assembly_items()
				self.assertEqual(len(plan.sub_assembly_items), 1)
				row = plan.sub_assembly_items[0]
				self.assertEqual(row.required_qty, 2000)
				self.assertEqual(row.projected_qty, 750)
				self.assertEqual(row.actual_qty, 750)
				self.assertEqual(row.qty, 1250 if consider_projected_qty else 2000)
				self.assertEqual(row.stock_qty, row.qty)

	def test_pp_to_mr_customer_provided(self):
		"Test Material Request from Production Plan for Customer Provided Item."
		create_item("CUST-0987", is_customer_provided_item=1, customer="_Test Customer", is_purchase_item=0)
		create_item("Production Item CUST")

		for item, raw_materials in {"Production Item CUST": ["Raw Material Item 1", "CUST-0987"]}.items():
			if not frappe.db.get_value("BOM", {"item": item}):
				make_bom(item=item, raw_materials=raw_materials)
		production_plan = create_production_plan(item_code="Production Item CUST")
		production_plan.make_material_request()

		material_request = frappe.db.get_value(
			"Material Request Item",
			{"production_plan": production_plan.name, "item_code": "CUST-0987"},
			"parent",
		)
		mr = frappe.get_doc("Material Request", material_request)

		self.assertEqual(mr.material_request_type, "Customer Provided")

	def test_production_plan_with_multi_level_bom(self):
		"""
		Item Code	|	Qty	|
		|Test BOM 1	|	1	|
		|Test BOM 2	|	2	|
		|Test BOM 3	|	3	|
		"""

		for item_code in ["Test BOM 1", "Test BOM 2", "Test BOM 3", "Test RM BOM 1"]:
			create_item(item_code, is_stock_item=1)

		# created bom upto 3 level
		if not frappe.db.get_value("BOM", {"item": "Test BOM 3"}):
			make_bom(item="Test BOM 3", raw_materials=["Test RM BOM 1"], rm_qty=3)

		if not frappe.db.get_value("BOM", {"item": "Test BOM 2"}):
			make_bom(item="Test BOM 2", raw_materials=["Test BOM 3"], rm_qty=3)

		if not frappe.db.get_value("BOM", {"item": "Test BOM 1"}):
			make_bom(item="Test BOM 1", raw_materials=["Test BOM 2"], rm_qty=2)

		item_code = "Test BOM 1"
		pln = frappe.new_doc("Production Plan")
		pln.company = "_Test Company"
		pln.append(
			"po_items",
			{
				"item_code": item_code,
				"bom_no": frappe.db.get_value("BOM", {"item": "Test BOM 1"}),
				"planned_qty": 3,
			},
		)

		pln.skip_available_sub_assembly_item = 0
		pln.get_sub_assembly_items("In House")
		pln.submit()
		pln.make_work_order()

		# last level sub-assembly work order produce qty
		to_produce_qty = frappe.db.get_value(
			"Work Order", {"production_plan": pln.name, "production_item": "Test BOM 3"}, "qty"
		)

		self.assertEqual(to_produce_qty, 18.0)
		pln.cancel()
		frappe.delete_doc("Production Plan", pln.name)

	def test_sub_assembly_bom_must_produce_its_item(self):
		for item_code in ["PP SA BOM FG", "PP SA BOM SA", "PP SA BOM RM", "PP SA BOM Other"]:
			create_item(item_code, is_stock_item=1)

		make_bom(item="PP SA BOM SA", raw_materials=["PP SA BOM RM"])
		fg_bom = make_bom(item="PP SA BOM FG", raw_materials=["PP SA BOM SA"])
		other_bom = make_bom(item="PP SA BOM Other", raw_materials=["PP SA BOM SA"])

		pln = frappe.new_doc("Production Plan")
		pln.company = "_Test Company"
		pln.sub_assembly_warehouse = "_Test Warehouse - _TC"
		pln.append("po_items", {"item_code": "PP SA BOM FG", "bom_no": fg_bom.name, "planned_qty": 1})
		pln.get_sub_assembly_items("In House")
		pln.sub_assembly_items[0].bom_no = other_bom.name

		self.assertRaisesRegex(frappe.ValidationError, "does not belong to Item", pln.save)

	def test_get_warehouse_list_group(self):
		"Check if required child warehouses are returned."
		warehouse_json = '[{"warehouse":"_Test Warehouse Group - _TC"}]'

		warehouses = set(get_warehouse_list(warehouse_json))
		expected_warehouses = {"_Test Warehouse Group-C1 - _TC", "_Test Warehouse Group-C2 - _TC"}

		missing_warehouse = expected_warehouses - warehouses

		self.assertEqual(
			len(missing_warehouse),
			0,
			msg=f"Following warehouses were expected {', '.join(missing_warehouse)}",
		)

	def test_get_warehouse_list_single(self):
		"Check if same warehouse is returned in absence of child warehouses."
		warehouse_json = '[{"warehouse":"_Test Scrap Warehouse - _TC"}]'

		warehouses = set(get_warehouse_list(warehouse_json))
		expected_warehouses = {
			"_Test Scrap Warehouse - _TC",
		}

		self.assertEqual(warehouses, expected_warehouses)

	def test_get_sales_orders_skips_orders_without_a_bom_item(self):
		traded_item = make_item("Test PP Traded Item Without BOM", {"is_stock_item": 1}).name
		so = make_sales_order(item_code=traded_item, qty=5)

		plan = frappe.new_doc("Production Plan")
		plan.company = so.company
		plan.get_items_from = "Sales Order"
		plan.customer = so.customer
		plan.get_open_sales_orders()

		self.assertNotIn(so.name, [row.sales_order for row in plan.sales_orders])

	def test_get_sales_orders_clears_table_when_no_order_matches(self):
		so = make_sales_order(item_code="Test Production Item 1", qty=5)

		plan = frappe.new_doc("Production Plan")
		plan.company = so.company
		plan.get_items_from = "Sales Order"
		plan.item_code = "Test Production Item 1"
		plan.get_open_sales_orders()
		self.assertIn(so.name, [row.sales_order for row in plan.sales_orders])

		plan.item_code = make_item("Test PP Item Without Sales Order", {"is_stock_item": 1}).name
		plan.get_open_sales_orders()
		self.assertFalse(plan.sales_orders)

	@ERPNextTestSuite.change_settings("Stock Settings", {"over_delivery_receipt_allowance": 25})
	def test_fully_delivered_sales_orders_are_not_planned(self):
		item = "Test Production Item 1"
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=22, basic_rate=100)
		sales_orders = [make_sales_order(item_code=item, qty=10) for _ in range(2)]
		for so, delivered_qty in zip(sales_orders, (10, 12), strict=True):
			dn = make_delivery_note(so.name)
			dn.items[0].qty = delivered_qty
			dn.submit()
		names = [so.name for so in sales_orders]

		plan = frappe.new_doc("Production Plan")
		plan.update({"company": "_Test Company", "get_items_from": "Sales Order", "item_code": item})
		plan.get_open_sales_orders()
		self.assertFalse({row.sales_order for row in plan.sales_orders} & set(names))
		self.assertFalse(sales_order_query(filters={"company": "_Test Company", "sales_orders": names}))
		self.assertFalse(make_plan_from_sales_orders(sales_orders).po_items)

	def test_get_sales_order_with_variant(self):
		"Check if Template BOM is fetched in absence of Variant BOM."
		rm_item = create_item("PIV_RM", valuation_rate=100)
		if not frappe.db.exists("Item", {"item_code": "PIV"}):
			item = create_item("PIV", valuation_rate=100)
			variant_settings = {
				"attributes": [
					{"attribute": "Colour"},
				],
				"has_variants": 1,
			}
			item.update(variant_settings)
			item.save()
			parent_bom = make_bom(item="PIV", raw_materials=[rm_item.item_code])
		if not frappe.db.exists("BOM", {"item": "PIV"}):
			parent_bom = make_bom(item="PIV", raw_materials=[rm_item.item_code])
		else:
			parent_bom = frappe.get_doc("BOM", {"item": "PIV"})

		if not frappe.db.exists("Item", {"item_code": "PIV-RED"}):
			variant = create_variant("PIV", {"Colour": "Red"})
			variant.save()
			variant_bom = make_bom(item=variant.item_code, raw_materials=[rm_item.item_code])
		else:
			variant = frappe.get_doc("Item", "PIV-RED")
		if not frappe.db.exists("BOM", {"item": "PIV-RED"}):
			variant_bom = make_bom(item=variant.item_code, raw_materials=[rm_item.item_code])

		"""Testing when item variant has a BOM"""
		so = make_sales_order(item_code="PIV-RED", qty=5)
		pln = frappe.new_doc("Production Plan")
		pln.company = so.company
		pln.get_items_from = "Sales Order"
		pln.item_code = "PIV-RED"
		pln.get_open_sales_orders()
		self.assertEqual(pln.sales_orders[0].sales_order, so.name)
		pln.get_so_items()
		self.assertEqual(pln.po_items[0].item_code, "PIV-RED")
		self.assertEqual(pln.po_items[0].bom_no, variant_bom.name)
		so.cancel()
		frappe.delete_doc("Sales Order", so.name)
		variant_bom.cancel()
		frappe.delete_doc("BOM", variant_bom.name)

		"""Testing when item variant doesn't have a BOM"""
		so = make_sales_order(item_code="PIV-RED", qty=5)
		pln.get_open_sales_orders()
		self.assertEqual(pln.sales_orders[0].sales_order, so.name)
		pln.po_items = []
		pln.get_so_items()
		self.assertEqual(pln.po_items[0].item_code, "PIV-RED")
		self.assertEqual(pln.po_items[0].bom_no, parent_bom.name)

	def test_template_item_cannot_be_planned_but_variant_can_use_template_bom(self):
		template = make_item(
			"Test PP Template Item",
			{
				"is_stock_item": 1,
				"has_variants": 1,
				"attributes": [{"attribute": "Colour"}],
			},
		)
		bom = make_bom(item=template.name, raw_materials=["Raw Material Item 1"])
		plan = create_production_plan(
			item_code=template.name,
			skip_getting_mr_items=1,
			do_not_save=1,
		)
		plan.po_items[0].bom_no = bom.name

		with self.assertRaisesRegex(frappe.ValidationError, "Item Template"):
			plan.insert()

		variant = create_variant(template.name, {"Colour": "Red"}).insert()
		plan = create_production_plan(
			item_code=variant.name,
			skip_getting_mr_items=1,
			do_not_save=1,
		)
		plan.po_items[0].bom_no = bom.name
		plan.insert()
		plan.submit()

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_closed_sales_order_rows_are_not_planned(self):
		from erpnext.controllers.item_close import update_closed_status

		def so_row(item_code, qty):
			return {"item_code": item_code, "warehouse": "_Test Warehouse - _TC", "qty": qty, "rate": 100}

		fg_item = "Test Production Item 1"
		so = make_sales_order(item_list=[so_row(fg_item, 5), so_row(fg_item, 7)])
		update_closed_status("Sales Order", so.name, [so.items[1].name], 1)
		plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", do_not_save=True, skip_getting_mr_items=True
		)
		self.assertEqual([row.planned_qty for row in plan.po_items], [5])

		traded_item = make_item("Test PP Traded Item Without BOM", {"is_stock_item": 1}).name
		so = make_sales_order(item_list=[so_row(fg_item, 4), so_row(traded_item, 1)])
		update_closed_status("Sales Order", so.name, [so.items[0].name], 1)
		plan.item_code = fg_item
		plan.get_open_sales_orders()
		self.assertNotIn(so.name, [row.sales_order for row in plan.sales_orders])

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_closed_product_bundle_row_is_not_planned(self):
		from erpnext.controllers.item_close import update_closed_status
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

		bundle = make_item("Test PP Bundle With BOM Component", {"is_stock_item": 0}).name
		make_product_bundle(parent=bundle, items=["Test Production Item 1"])
		so = make_sales_order(
			item_list=[
				{"item_code": bundle, "warehouse": "_Test Warehouse - _TC", "qty": qty, "rate": 100}
				for qty in (3, 4)
			]
		)
		update_closed_status("Sales Order", so.name, [so.items[1].name], 1)
		plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", do_not_save=True, skip_getting_mr_items=True
		)
		self.assertEqual([row.planned_qty for row in plan.po_items], [3])

	def test_get_sales_order_items_for_product_bundle(self):
		"""Testing the Planned Qty for Product Bundle Item"""
		from erpnext.manufacturing.doctype.work_order.test_work_order import (
			make_stock_entry as create_stock_entry,
		)
		from erpnext.manufacturing.doctype.work_order.test_work_order import (
			make_wo_order_test_record,
		)
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		# 1. Create required items
		bundle_item = create_item(item_code="Bundle Item", is_stock_item=0)
		bom_item = create_item(item_code="BOM Item")
		rm_item = create_item(item_code="RM Item")

		fg_warehouse = "_Test FG Warehouse - _TC"

		# Create warehouse if it doesn't exist
		if not frappe.db.exists("Warehouse", fg_warehouse):
			create_warehouse(warehouse_name="_Test FG Warehouse")

		# 2. Create initial stock for components
		make_stock_entry(item_code=bom_item.name, target="_Test FG Warehouse - _TC", qty=15)
		make_stock_entry(item_code=rm_item.name, target="Stores - _TC", qty=25)

		# 3. Create BOM for manufactured item
		bom = make_bom(
			item=bom_item.name,
			raw_materials=[rm_item.name],
			set_as_default_bom=1,
		)

		# 4. Create Product Bundle (Bundle Item → contains BOM Item)
		make_product_bundle(parent=bundle_item.name, items=[bom_item.name])

		# 5. Create Sales Order for 50 units of Bundle Item
		sales_order = make_sales_order(item_code=bundle_item.name, qty=50, warehouse=fg_warehouse)

		# 6. Create Work Order for partial quantity (25 out of 50)
		work_order_qty = 25
		work_order = make_wo_order_test_record(
			production_item=bom_item.name,
			bom_no=bom.name,
			qty=work_order_qty,
			sales_order=sales_order.name,
			source_warehouse="Stores - _TC",
			fg_warehouse=fg_warehouse,
			do_not_save=1,
		)

		# Link Work Order to correct Sales Order Item row
		work_order.sales_order_item = sales_order.items[0].name
		work_order.save()
		work_order.submit()

		# 7. Material transfer from Stores → WIP
		transfer_entry = frappe.get_doc(
			create_stock_entry(work_order.name, "Material Transfer for Manufacture")
		)
		for d in transfer_entry.get("items"):
			d.s_warehouse = "Stores - _TC"
		transfer_entry.insert()
		transfer_entry.submit()

		# 8. Complete manufacturing (WIP → Finished Goods)
		manufacture_entry = frappe.get_doc(create_stock_entry(work_order.name, "Manufacture"))
		manufacture_entry.insert()
		manufacture_entry.submit()

		# 9. Verify work order qty is correctly updated in Sales Order
		sales_order.reload()
		self.assertEqual(sales_order.items[0].work_order_qty, work_order_qty)

		# 10. Create partial Delivery Note (40 out of 50)
		dn = make_delivery_note(sales_order.name)
		dn.items[0].qty = 40
		dn.save()
		dn.submit()

		# 11. Check delivered quantity updated correctly
		sales_order.reload()
		self.assertEqual(sales_order.items[0].delivered_qty, 40)

		# 12. Create Production Plan from remaining open Sales Order quantity
		pln = frappe.new_doc("Production Plan")
		pln.company = sales_order.company
		pln.get_items_from = "Sales Order"
		pln.item_code = bundle_item.name

		# Fetch open sales orders
		pln.get_open_sales_orders()
		self.assertEqual(pln.sales_orders[0].sales_order, sales_order.name)

		# Pull items → should plan remaining 10 qty
		pln.get_so_items()

		"""
		Test Case: Production Plan should plan remaining 10 units
		(50 ordered - 25 manufactured - 40 delivered = 10 pending)
		"""
		self.assertEqual(pln.po_items[0].planned_qty, 10)

	def test_planned_bundle_components_are_not_planned_again(self):
		bundle_item, components = make_manufactured_bundle("_Test PP Bundle Replan")
		fg_item = make_item("_Test PP Bundle Replan FG", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=["_Test PP Bundle Replan RM"], currency="INR")

		sales_order = make_sales_order(item_code=bundle_item, qty=10, do_not_submit=1)
		sales_order.append(
			"items",
			{"item_code": fg_item, "qty": 10, "rate": 100, "warehouse": sales_order.items[0].warehouse},
		)
		sales_order.submit()

		first_plan = make_plan_from_sales_orders([sales_order])
		first_plan.set("po_items", [row for row in first_plan.po_items if row.item_code != fg_item])
		first_plan.submit()
		bundle_line = sales_order.items[0].name
		self.assertEqual(frappe.db.get_value("Sales Order Item", bundle_line, "production_plan_qty"), 10)

		second_plan = make_plan_from_sales_orders([sales_order])
		self.assertEqual([(row.item_code, row.planned_qty) for row in second_plan.po_items], [(fg_item, 10)])

		extra_plan = create_production_plan(
			item_code=components[0], planned_qty=20, skip_getting_mr_items=True, do_not_submit=1
		)
		extra_plan.po_items[0].update({"sales_order": sales_order.name, "sales_order_item": bundle_line})
		extra_plan.po_items[0].product_bundle_item = bundle_item
		self.assertRaisesRegex(frappe.ValidationError, "is left to plan", extra_plan.submit)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_planned_and_reserved_bundle_components_are_not_planned_again(self):
		bundle_item, components = make_manufactured_bundle("_Test PP Bundle Reserved")
		warehouse = "_Test Warehouse - _TC"
		sales_order = make_sales_order(item_code=bundle_item, qty=10, warehouse=warehouse)
		first_plan = make_plan_from_sales_orders([sales_order])
		first_plan.set("po_items", [row for row in first_plan.po_items if row.item_code == components[0]])
		first_plan.po_items[0].planned_qty = 12
		first_plan.submit()

		make_stock_entry(item_code=components[0], target=warehouse, qty=10, basic_rate=100)
		sales_order.reload()
		sales_order.create_stock_reservation_entries(
			items_details=[
				{
					"sales_order_item": sales_order.packed_items[0].name,
					"item_code": components[0],
					"qty_to_reserve": 10,
					"warehouse": warehouse,
				}
			],
			notify=False,
		)

		second_plan = make_plan_from_sales_orders([sales_order])
		self.assertEqual([row.item_code for row in second_plan.po_items], [components[1]])

		extra_plan = frappe.copy_doc(first_plan)
		extra_plan.po_items[0].planned_qty = 8
		self.assertRaisesRegex(frappe.ValidationError, "is left to plan", extra_plan.submit)

	def test_bundle_components_on_work_orders_are_not_subtracted_twice(self):
		bundle_item, components = make_manufactured_bundle("_Test PP Bundle WO")
		sales_order = make_sales_order(item_code=bundle_item, qty=10)
		first_plan = make_plan_from_sales_orders([sales_order])
		for row in first_plan.po_items:
			row.planned_qty /= 2
		first_plan.submit()
		# what Work Orders for 5 of the 10 bundles write
		frappe.db.set_value("Sales Order Item", sales_order.items[0].name, "work_order_qty", 5)

		second_plan = make_plan_from_sales_orders([sales_order])
		self.assertEqual([row.planned_qty for row in second_plan.po_items], [10, 10])

	def test_bundle_work_order_qty_follows_least_covered_component(self):
		bundle_item, components = make_manufactured_bundle("_Test PP Bundle Least WO")
		sales_order = make_sales_order(item_code=bundle_item, qty=10)
		bundle_line = sales_order.items[0].name
		first_plan = make_plan_from_sales_orders([sales_order])
		first_plan.set("po_items", [row for row in first_plan.po_items if row.item_code == components[0]])
		first_plan.submit()
		submit_work_order_from_plan(first_plan, 20, "Stores - _TC")
		self.assertEqual(frappe.db.get_value("Sales Order Item", bundle_line, "work_order_qty"), 0)

		second_plan = make_plan_from_sales_orders([sales_order])
		self.assertEqual(
			[(row.item_code, row.planned_qty) for row in second_plan.po_items], [(components[1], 20)]
		)
		second_plan.submit()
		submit_work_order_from_plan(second_plan, 10, "Stores - _TC")
		self.assertEqual(frappe.db.get_value("Sales Order Item", bundle_line, "work_order_qty"), 5)

	def test_bundle_component_offers_its_last_unit(self):
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		bundle_item, component, bom_no = make_bundle_of_one_component("_Test PP Bundle Last Unit", 2500)
		sales_order = make_sales_order(item_code=bundle_item, qty=10)
		work_order = make_wo_order_test_record(
			production_item=component,
			bom_no=bom_no,
			qty=24999,
			sales_order=sales_order.name,
			source_warehouse="Stores - _TC",
			do_not_save=1,
		)
		work_order.sales_order_item = sales_order.items[0].name
		work_order.product_bundle_item = bundle_item
		work_order.save()
		work_order.submit()

		plan = make_plan_from_sales_orders([sales_order])
		self.assertEqual([(row.item_code, row.planned_qty) for row in plan.po_items], [(component, 1)])
		plan.submit()

	def test_bundle_work_orders_made_from_sales_order_count_on_its_line(self):
		bundle_item, _ = make_manufactured_bundle("_Test PP Bundle SO WO")
		sales_order = make_sales_order(item_code=bundle_item, qty=10)
		submit_sales_order_work_orders(sales_order)

		self.assertEqual(
			frappe.db.get_value("Sales Order Item", sales_order.items[0].name, "work_order_qty"), 10
		)
		self.assertFalse(make_plan_from_sales_orders([sales_order]).po_items)

	def test_bundle_line_with_sales_order_work_order_is_not_deleted(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		bundle_item, components = make_manufactured_bundle("_Test PP Bundle SO WO Delete")
		sales_order = make_sales_order(item_code=bundle_item, qty=10, do_not_submit=1)
		sales_order.append(
			"items",
			{"item_code": "_Test Item", "qty": 5, "rate": 100, "warehouse": sales_order.items[0].warehouse},
		)
		sales_order.submit()
		submit_sales_order_work_orders(sales_order, components[0])

		kept = sales_order.items[1]
		trans_items = json.dumps([{"docname": kept.name, "item_code": kept.item_code, "qty": 5, "rate": 100}])
		self.assertRaisesRegex(
			frappe.ValidationError,
			"has work order assigned",
			update_child_qty_rate,
			"Sales Order",
			trans_items,
			sales_order.name,
		)

	def test_bundle_line_with_a_component_unit_left_to_plan_is_selected(self):
		bundle_item, component, _ = make_bundle_of_one_component("_Test PP Bundle Plan Unit", 2500)
		sales_order = make_sales_order(item_code=bundle_item, qty=10)
		first_plan = make_plan_from_sales_orders([sales_order])
		first_plan.po_items[0].planned_qty = 24999
		first_plan.submit()
		# 9.9996 bundles, rounded to the field precision
		self.assertEqual(
			frappe.db.get_value("Sales Order Item", sales_order.items[0].name, "production_plan_qty"), 10
		)

		self.assertIn(sales_order.name, get_open_sales_order_names(sales_order))

		second_plan = make_plan_from_sales_orders([sales_order])
		self.assertEqual([(row.item_code, row.planned_qty) for row in second_plan.po_items], [(component, 1)])
		second_plan.submit()
		self.assertNotIn(sales_order.name, get_open_sales_order_names(sales_order))

	def test_bundle_line_with_work_order_is_not_deleted(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		bundle_item, components = make_manufactured_bundle("_Test PP Bundle Delete")
		sales_order = make_sales_order(item_code=bundle_item, qty=10, do_not_submit=1)
		sales_order.append(
			"items",
			{"item_code": "_Test Item", "qty": 5, "rate": 100, "warehouse": sales_order.items[0].warehouse},
		)
		sales_order.submit()
		plan = make_plan_from_sales_orders([sales_order])
		plan.set("po_items", [row for row in plan.po_items if row.item_code == components[0]])
		plan.submit()
		submit_work_order_from_plan(plan, 20, "Stores - _TC")

		kept = sales_order.items[1]
		trans_items = json.dumps([{"docname": kept.name, "item_code": kept.item_code, "qty": 5, "rate": 100}])
		self.assertRaisesRegex(
			frappe.ValidationError,
			"has work order assigned",
			update_child_qty_rate,
			"Sales Order",
			trans_items,
			sales_order.name,
		)

	def test_combined_bundle_components_of_two_orders_submit(self):
		bundle_item, components = make_manufactured_bundle("_Test PP Bundle Combine")
		sales_orders = [make_sales_order(item_code=bundle_item, qty=10) for _ in range(2)]
		plan = make_plan_from_sales_orders(sales_orders, combine_items=1)
		self.assertEqual([row.planned_qty for row in plan.po_items], [20, 20, 20, 20])
		plan.submit()

	def test_planned_qty_of_bundle_component_on_two_rows(self):
		rm_item = make_item("_Test PP Bundle Twice RM", {"is_stock_item": 1}).name
		component = make_item("_Test PP Bundle Twice A", {"is_stock_item": 1}).name
		make_bom(item=component, raw_materials=[rm_item], currency="INR")
		bundle_item = make_item("_Test PP Bundle Twice", {"is_stock_item": 0}).name
		bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle_item})
		bundle.append("items", {"item_code": component, "qty": 2})
		bundle.append("items", {"item_code": component, "qty": 2})
		bundle.insert().submit()
		sales_order = make_sales_order(item_code=bundle_item, qty=10)

		first_plan = make_plan_from_sales_orders([sales_order])
		for row in first_plan.po_items:
			row.planned_qty /= 2
		first_plan.submit()
		bundle_line = sales_order.items[0].name
		self.assertEqual(frappe.db.get_value("Sales Order Item", bundle_line, "production_plan_qty"), 5)
		# what Work Orders for 5 of the 10 bundles write
		frappe.db.set_value("Sales Order Item", bundle_line, "work_order_qty", 5)

		second_plan = make_plan_from_sales_orders([sales_order])
		self.assertEqual(sum(row.planned_qty for row in second_plan.po_items), 20)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_bundle_on_two_sales_order_lines(self):
		bundle_item, components = make_manufactured_bundle("_Test PP Bundle Two Lines")
		sales_order = make_sales_order(item_code=bundle_item, qty=10, do_not_submit=1)
		sales_order.append(
			"items",
			{"item_code": bundle_item, "qty": 5, "rate": 100, "warehouse": sales_order.items[0].warehouse},
		)
		sales_order.submit()

		plan = make_plan_from_sales_orders([sales_order])
		self.assertEqual(sorted(row.planned_qty for row in plan.po_items), [10, 10, 20, 20])
		plan.submit()

	def test_multiple_work_order_for_production_plan_item(self):
		"Test producing Prod Plan (making WO) in parts."

		def create_work_order(pln, qty):
			# Get Production Items
			items_data = pln.get_production_items()

			# Update qty
			items_data[pln.po_items[0].name]["qty"] = qty

			# Create and Submit Work Order for each item in items_data
			for _key, item in items_data.items():
				if pln.sub_assembly_items:
					item["use_multi_level_bom"] = 0

				wo_name = pln.create_work_order(item)
				wo_doc = frappe.get_doc("Work Order", wo_name)
				wo_doc.update(
					{"wip_warehouse": "Work In Progress - _TC", "fg_warehouse": "Finished Goods - _TC"}
				)
				wo_doc.submit()
				wo_list.append(wo_name)

		item = "Test Production Item 1"
		raw_materials = ["Raw Material Item 1", "Raw Material Item 2"]

		# Create BOM
		bom = make_bom(item=item, raw_materials=raw_materials)

		# Create Production Plan
		pln = create_production_plan(item_code=bom.item, planned_qty=5)

		# All the created Work Orders
		wo_list = []

		# Create and Submit 1st Work Order for 3 qty
		create_work_order(pln, 3)
		pln.reload()
		self.assertEqual(pln.po_items[0].ordered_qty, 3)

		# Create and Submit 2nd Work Order for 2 qty
		create_work_order(pln, 2)
		pln.reload()
		self.assertEqual(pln.po_items[0].ordered_qty, 5)

		# Overproduction
		self.assertRaises(OverProductionError, create_work_order, pln=pln, qty=2)

		# Cancel 1st Work Order
		wo1 = frappe.get_doc("Work Order", wo_list[0])
		wo1.cancel()
		pln.reload()
		self.assertEqual(pln.po_items[0].ordered_qty, 2)

		# Cancel 2nd Work Order
		wo2 = frappe.get_doc("Work Order", wo_list[1])
		wo2.cancel()
		pln.reload()
		self.assertEqual(pln.po_items[0].ordered_qty, 0)

	def test_sub_assembly_work_order_not_counted_against_sales_order_qty(self):
		"""Sub-assembly Work Orders do not use up the Sales Order qty of the same item sold on its own."""
		rm = make_item("_Test SO SubAsm RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		sub = make_item("_Test SO SubAsm Sub", {"is_stock_item": 1, "valuation_rate": 100}).name
		fg = make_item("_Test SO SubAsm FG", {"is_stock_item": 1, "valuation_rate": 100}).name
		make_bom(item=sub, raw_materials=[rm])
		make_bom(item=fg, raw_materials=[sub])

		so = make_sales_order(
			item_list=[
				{"item_code": fg, "qty": 2, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
				{"item_code": sub, "qty": 5, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
			]
		)
		pln = create_production_plan(
			sales_order=so,
			get_items_from="Sales Order",
			sub_assembly_warehouse="Work In Progress - _TC",
			skip_getting_mr_items=True,
			do_not_submit=True,
		)
		pln.get_sub_assembly_items()
		pln.submit()
		pln.make_work_order()

		work_orders = frappe.get_all(
			"Work Order",
			filters={"production_plan": pln.name, "production_item": sub},
			fields=["name", "qty", "sales_order", "production_plan_sub_assembly_item"],
		)
		sub_assembly_wo = next(wo for wo in work_orders if wo.production_plan_sub_assembly_item)
		sold_qty_wo = next(wo for wo in work_orders if not wo.production_plan_sub_assembly_item)
		self.assertEqual((sub_assembly_wo.qty, sub_assembly_wo.sales_order), (2, so.name))
		self.assertEqual(sold_qty_wo.qty, 5)

		for name in (sub_assembly_wo.name, sold_qty_wo.name):
			wo = frappe.get_doc("Work Order", name)
			wo.update(
				{
					"wip_warehouse": "Work In Progress - _TC",
					"fg_warehouse": "Finished Goods - _TC",
					"source_warehouse": "_Test Warehouse - _TC",
				}
			)
			wo.submit()

		# The qty sold is still capped
		extra = frappe.copy_doc(wo)
		extra.update({"qty": 1, "production_plan": None, "production_plan_item": None})
		self.assertRaises(OverProductionError, extra.insert)

	def test_production_plan_pending_qty_with_sales_order(self):
		"""
		Test Prod Plan impact via: SO -> Prod Plan -> WO -> SE -> SE (cancel)
		"""
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="_Test Warehouse - _TC", qty=4, basic_rate=100
		)

		item = "_Test FG Item"

		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=1)

		so = make_sales_order(item_code=item, qty=2)

		dn = make_delivery_note(so.name)
		dn.items[0].qty = 1
		dn.save()
		dn.submit()

		pln = create_production_plan(
			company=so.company, get_items_from="Sales Order", sales_order=so, skip_getting_mr_items=True
		)
		self.assertEqual(pln.po_items[0].pending_qty, 1)

		wo = make_wo_order_test_record(
			item_code=item,
			qty=1,
			company=so.company,
			wip_warehouse="Work In Progress - _TC",
			fg_warehouse="Finished Goods - _TC",
			skip_transfer=1,
			use_multi_level_bom=1,
			do_not_submit=True,
		)
		wo.production_plan = pln.name
		wo.production_plan_item = pln.po_items[0].name
		wo.submit()

		se = frappe.get_doc(make_se_from_wo(wo.name, "Manufacture", 1))
		se.submit()

		pln.reload()
		self.assertEqual(pln.po_items[0].pending_qty, 0)

		se.cancel()
		pln.reload()
		self.assertEqual(pln.po_items[0].pending_qty, 1)

	def test_sales_order_items_fetch_unplanned_qty(self):
		so = make_sales_order(
			item_list=[
				{"item_code": "Test Production Item 1", "qty": 10, "rate": 100},
				{"item_code": "Subassembly Item 1", "qty": 5, "rate": 100},
			]
		)
		plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", do_not_submit=True, skip_getting_mr_items=True
		)
		plan.set("po_items", [row for row in plan.po_items if row.item_code == "Test Production Item 1"])
		plan.po_items[0].planned_qty = 6
		plan.submit()

		plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", do_not_save=True, skip_getting_mr_items=True
		)
		self.assertEqual(
			{row.item_code: row.planned_qty for row in plan.po_items},
			{"Test Production Item 1": 4, "Subassembly Item 1": 5},
		)

		plan.set("po_items", [row for row in plan.po_items if row.item_code == "Test Production Item 1"])
		plan.insert()
		plan.submit()

		plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", do_not_save=True, skip_getting_mr_items=True
		)
		self.assertEqual([row.item_code for row in plan.po_items], ["Subassembly Item 1"])

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reserved_work_order_output_is_not_counted_twice(self):
		sales_order = self.make_sales_order_with_reserved_work_order_output(
			"_Test FG For Reserved WO Output", link_sales_order_item=True
		)
		self.assert_plan_pulls_the_unmade_qty(sales_order)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reserved_output_of_work_order_without_sales_order_item_still_counts(self):
		sales_order = self.make_sales_order_with_reserved_work_order_output(
			"_Test FG For Unlinked WO Output", link_sales_order_item=False
		)
		self.assert_plan_pulls_the_unmade_qty(sales_order)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_delivery_of_other_reserved_stock_adds_to_reserved_work_order_output(self):
		sales_order = self.make_sales_order_with_reserved_work_order_output(
			"_Test FG For WO Output And Reserved Stock", link_sales_order_item=True, reserved_stock_qty=4
		)
		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.items[0].qty = 4
		delivery_note.submit()

		plan = create_production_plan(
			get_items_from="Sales Order", sales_order=sales_order, skip_getting_mr_items=True, do_not_save=1
		)
		self.assertEqual(plan.po_items, [])

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reserved_work_order_output_of_a_plan_leaves_the_rest_to_plan(self):
		sales_order = self.make_sales_order_with_reserved_work_order_output(
			"_Test FG For Planned WO Output", link_sales_order_item=True, from_production_plan=True
		)
		fg_item = sales_order.items[0].item_code
		rows = sales_order_query(filters={"company": sales_order.company, "item_code": fg_item})
		self.assertEqual([row[0] for row in rows], [sales_order.name])

		plan = frappe.new_doc("Production Plan")
		plan.company = sales_order.company
		plan.item_code = fg_item
		self.assertEqual([row.name for row in get_sales_orders(plan)], [sales_order.name])

		self.assert_plan_pulls_the_unmade_qty(sales_order).submit()

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reserved_output_of_a_planned_work_order_without_sales_order_item_counts_once(self):
		sales_order = self.make_sales_order_with_reserved_work_order_output(
			"_Test FG For Planned Unlinked WO Output", link_sales_order_item=False, from_production_plan=True
		)
		self.assert_plan_pulls_the_unmade_qty(sales_order)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reserved_bundle_component_is_not_planned_again(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.selling.doctype.sales_order.mapper import create_pick_list

		warehouse = "_Test Warehouse - _TC"
		component = make_item("_Test Reserved Bundle Component", {"is_stock_item": 1}).name
		make_bom(item=component, raw_materials=[make_item("_Test Reserved Bundle Component RM").name])
		make_stock_entry(item_code=component, target=warehouse, qty=4, basic_rate=100)
		bundle = make_item("_Test Bundle With Reserved Component", {"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=10)

		pick_list = create_pick_list(sales_order.name)
		pick_list.submit()
		pick_list.create_stock_reservation_entries(notify=False)

		self.assert_plan_pulls_the_unmade_qty(sales_order, 6)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reserved_row_of_a_repeated_bundle_component_is_planned_on_its_own(self):
		warehouse = "_Test Warehouse - _TC"
		component = make_item("_Test Repeated Bundle Component", {"is_stock_item": 1}).name
		make_bom(item=component, raw_materials=[make_item("_Test Repeated Bundle Component RM").name])
		make_stock_entry(item_code=component, target=warehouse, qty=10, basic_rate=100)
		bundle = make_item("_Test Bundle With Repeated Component", {"is_stock_item": 0}).name
		product_bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		for qty in (1, 2):
			product_bundle.append("items", {"item_code": component, "qty": qty})
		product_bundle.insert()
		if product_bundle.meta.is_submittable:
			product_bundle.submit()

		sales_order = make_sales_order(item_code=bundle, warehouse=warehouse, qty=10)
		sales_order.create_stock_reservation_entries(
			items_details=[
				{
					"sales_order_item": sales_order.packed_items[1].name,
					"item_code": component,
					"qty_to_reserve": 10,
					"warehouse": warehouse,
				}
			],
			notify=False,
		)

		plan = create_production_plan(
			get_items_from="Sales Order", sales_order=sales_order, skip_getting_mr_items=True, do_not_save=1
		)
		self.assertEqual(sorted(row.planned_qty for row in plan.po_items), [10, 10])

	def make_sales_order_with_reserved_work_order_output(
		self, fg_item, link_sales_order_item, reserved_stock_qty=0, from_production_plan=False
	):
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		warehouse = "_Test Warehouse - _TC"
		fg_item = make_item(fg_item, {"is_stock_item": 1}).name
		raw_material = make_item(f"{fg_item} RM", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[raw_material])
		make_stock_entry(item_code=raw_material, target=warehouse, qty=6, basic_rate=100)
		sales_order = make_sales_order(item_code=fg_item, qty=10, warehouse=warehouse)
		if reserved_stock_qty:
			make_stock_entry(item_code=fg_item, target=warehouse, qty=reserved_stock_qty, basic_rate=100)
			sales_order.create_stock_reservation_entries(
				items_details=[
					{
						"sales_order_item": sales_order.items[0].name,
						"qty_to_reserve": reserved_stock_qty,
						"warehouse": warehouse,
					}
				],
				notify=False,
			)

		work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=6,
			sales_order=sales_order.name,
			source_warehouse=warehouse,
			wip_warehouse=warehouse,
			fg_warehouse=warehouse,
			skip_transfer=1,
			reserve_stock=1,
			do_not_save=1,
		)
		if link_sales_order_item:
			work_order.sales_order_item = sales_order.items[0].name
		if from_production_plan:
			plan = create_production_plan(
				get_items_from="Sales Order",
				sales_order=sales_order,
				skip_getting_mr_items=True,
				do_not_save=1,
			)
			plan.po_items[0].planned_qty = work_order.qty
			plan.submit()
			work_order.production_plan = plan.name
			work_order.production_plan_item = plan.po_items[0].name
		work_order.submit()
		frappe.get_doc(make_se_from_wo(work_order.name, "Manufacture", 6)).submit()
		self.assertEqual(
			frappe.db.get_value("Sales Order Item", sales_order.items[0].name, "stock_reserved_qty"),
			6 + reserved_stock_qty,
		)
		return sales_order

	def assert_plan_pulls_the_unmade_qty(self, sales_order, unmade_qty=4):
		plan = create_production_plan(
			get_items_from="Sales Order", sales_order=sales_order, skip_getting_mr_items=True, do_not_save=1
		)
		self.assertEqual([row.planned_qty for row in plan.po_items], [unmade_qty])
		return plan

	def test_production_plan_cannot_exceed_sales_order_qty(self):
		so = make_sales_order(
			item_list=[
				{"item_code": "Test Production Item 1", "qty": 10, "rate": 100},
				{"item_code": "Subassembly Item 1", "qty": 5, "rate": 100},
			]
		)
		plans = []
		for _ in range(2):
			plan = create_production_plan(
				sales_order=so, get_items_from="Sales Order", do_not_save=True, skip_getting_mr_items=True
			)
			plan.set("po_items", [row for row in plan.po_items if row.item_code == "Test Production Item 1"])
			plans.append(plan.insert())
		plans[0].submit()

		self.assertRaisesRegex(frappe.ValidationError, "Only 0.0 Nos is left to plan", plans[1].submit)

		plans[1].reload()
		plans[1].po_items[0].planned_qty = 1
		with self.change_settings(
			"Manufacturing Settings", {"overproduction_percentage_for_sales_order": 10}
		):
			plans[1].submit()

	def test_production_plan_cannot_submit_closed_sales_order_rows(self):
		from erpnext.controllers.item_close import update_closed_status

		so = make_sales_order(
			item_list=[
				{"item_code": "Test Production Item 1", "qty": 5, "rate": 100},
				{"item_code": "Subassembly Item 1", "qty": 7, "rate": 100},
			]
		)
		plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", skip_getting_mr_items=True, do_not_submit=True
		)
		update_closed_status("Sales Order", so.name, [so.items[1].name], 1)
		self.assertRaisesRegex(frappe.ValidationError, "Row #2", plan.submit)

		plan.reload()
		plan.set("po_items", [row for row in plan.po_items if row.sales_order_item == so.items[0].name])
		plan.save()
		so.reload()
		so.update_status("Closed")
		self.assertRaises(frappe.ValidationError, plan.submit)

	def test_production_plan_ignores_closed_rows_it_does_not_plan(self):
		from erpnext.controllers.item_close import update_closed_status

		so = make_sales_order(
			item_list=[
				{"item_code": "Test Production Item 1", "qty": 5, "rate": 100},
				{"item_code": "Subassembly Item 1", "qty": 7, "rate": 100},
			]
		)
		plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", skip_getting_mr_items=True, do_not_save=True
		)
		plan.combine_items = 1
		plan.get_items()
		plan.set("po_items", [row for row in plan.po_items if row.item_code == "Test Production Item 1"])
		plan.insert()
		update_closed_status("Sales Order", so.name, [so.items[1].name], 1)

		plan.submit()
		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[1].name, "production_plan_qty"), 0)

	def test_consolidated_production_plan_cannot_exceed_sales_order_qty(self):
		so = make_sales_order(item_code="Test Production Item 1", qty=10)
		consolidated_plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", do_not_save=True, skip_getting_mr_items=True
		)
		consolidated_plan.combine_items = 1
		consolidated_plan.get_items()
		consolidated_plan.insert()

		plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", do_not_save=True, skip_getting_mr_items=True
		)
		plan.po_items[0].planned_qty = 5
		plan.submit()

		self.assertRaisesRegex(
			frappe.ValidationError, "Only 5.0 Nos is left to plan", consolidated_plan.submit
		)

	def test_consolidated_production_plan_qty_above_references_counts_against_sales_order(self):
		so = make_sales_order(item_code="Test Production Item 1", qty=10)
		plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", do_not_save=True, skip_getting_mr_items=True
		)
		plan.combine_items = 1
		plan.get_items()
		plan.po_items[0].planned_qty = 15
		plan.insert()

		self.assertRaisesRegex(frappe.ValidationError, "Only 10.0 Nos is left to plan", plan.submit)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_sales_order": 10}
	)
	def test_consolidated_production_plan_qty_above_references_is_recorded_on_sales_order(self):
		so = make_sales_order(item_code="Test Production Item 1", qty=10)
		plan = create_production_plan(
			sales_order=so, get_items_from="Sales Order", do_not_save=True, skip_getting_mr_items=True
		)
		plan.combine_items = 1
		plan.get_items()
		plan.po_items[0].planned_qty = 11
		plan.submit()

		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "production_plan_qty"), 11)

	def test_consolidated_production_plan_with_product_bundle_line_submits(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

		item = "Test Production Item 1"
		bundle = create_item("Test Production Plan Bundle", is_stock_item=0).name
		make_product_bundle(parent=bundle, items=[item], qty=2)
		orders = [make_sales_order(item_code=item, qty=10), make_sales_order(item_code=bundle, qty=1)]

		plan = frappe.new_doc("Production Plan")
		plan.company = orders[0].company
		plan.get_items_from = "Sales Order"
		for order in orders:
			plan.append("sales_orders", {"sales_order": order.name, "customer": order.customer})
		plan.combine_items = 1
		plan.get_items()
		plan.submit()

		self.assertEqual([row.planned_qty for row in plan.po_items], [10, 2])

	def test_consolidated_material_request_sums_rows_before_rounding(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

		rm_item = make_item("_Test PP MR Rounding RM", {"is_stock_item": 1}).name
		item = make_item("_Test PP MR Rounding A", {"is_stock_item": 1}).name
		# each plan row needs a third of the smallest quantity, both together two thirds
		precision = frappe.get_precision("Material Request Plan Item", "quantity")
		make_bom(item=item, raw_materials=[rm_item], quantity=6 * 10**precision, currency="INR")
		bundle_item = make_item("_Test PP MR Rounding Bundle", {"is_stock_item": 0}).name
		make_product_bundle(parent=bundle_item, items=[item], qty=2)
		orders = [make_sales_order(item_code=item, qty=2), make_sales_order(item_code=bundle_item, qty=1)]
		plan = make_plan_from_sales_orders(orders, combine_items=1)

		items = get_items_for_material_requests(plan.as_dict())
		self.assertEqual(
			[(row["item_code"], row["required_bom_qty"]) for row in items],
			[(rm_item, flt(10**-precision, precision))],
		)

	def test_production_plan_pending_qty_independent_items(self):
		"Test Prod Plan impact if items are added independently (no from SO or MR)."
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		make_stock_entry(
			item_code="Raw Material Item 1", target="_Test Warehouse - _TC", qty=2, basic_rate=100
		)
		make_stock_entry(
			item_code="Raw Material Item 2", target="_Test Warehouse - _TC", qty=2, basic_rate=100
		)

		pln = create_production_plan(item_code="Test Production Item 1", skip_getting_mr_items=True)
		self.assertEqual(pln.po_items[0].pending_qty, 1)

		wo = make_wo_order_test_record(
			item_code="Test Production Item 1",
			qty=1,
			company=pln.company,
			wip_warehouse="Work In Progress - _TC",
			fg_warehouse="Finished Goods - _TC",
			skip_transfer=1,
			use_multi_level_bom=1,
			do_not_submit=True,
		)
		wo.production_plan = pln.name
		wo.production_plan_item = pln.po_items[0].name
		wo.submit()

		se = frappe.get_doc(make_se_from_wo(wo.name, "Manufacture", 1))
		se.submit()

		pln.reload()
		self.assertEqual(pln.po_items[0].pending_qty, 0)

		se.cancel()
		pln.reload()
		self.assertEqual(pln.po_items[0].pending_qty, 1)

	def test_qty_based_status(self):
		pp = frappe.new_doc("Production Plan")
		pp.po_items = [frappe._dict(planned_qty=5, produce_qty=4)]
		self.assertFalse(pp.all_items_completed())

		pp.po_items = [
			frappe._dict(planned_qty=5, produce_qty=10),
			frappe._dict(planned_qty=5, produce_qty=4),
		]
		self.assertFalse(pp.all_items_completed())

	def test_production_plan_planned_qty(self):
		# Case 1: When Planned Qty is non-integer and UOM is integer.
		from erpnext.utilities.transaction_base import UOMMustBeIntegerError

		self.assertRaises(
			UOMMustBeIntegerError, create_production_plan, item_code="_Test FG Item", planned_qty=0.55
		)

		# Case 2: When Planned Qty is non-integer and UOM is also non-integer.
		from erpnext.stock.doctype.item.test_item import make_item

		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1"}).name
		bom_item = make_item().name

		make_bom(item=fg_item, raw_materials=[bom_item], source_warehouse="_Test Warehouse - _TC")

		pln = create_production_plan(item_code=fg_item, planned_qty=0.55, stock_uom="_Test UOM 1")
		self.assertEqual(pln.po_items[0].planned_qty, 0.55)

	def test_temporary_name_relinking(self):
		pp = frappe.new_doc("Production Plan")

		# this can not be unittested so mocking data that would be expected
		# from client side.
		for _ in range(10):
			po_item = pp.append(
				"po_items",
				{
					"name": frappe.generate_hash(length=10),
					"temporary_name": frappe.generate_hash(length=10),
				},
			)
			pp.append("sub_assembly_items", {"production_plan_item": po_item.temporary_name})
		pp._rename_temporary_references()

		for po_item, subassy_item in zip(pp.po_items, pp.sub_assembly_items, strict=False):
			self.assertEqual(po_item.name, subassy_item.production_plan_item)

		# bad links should be erased
		pp.append("sub_assembly_items", {"production_plan_item": frappe.generate_hash(length=16)})
		pp._rename_temporary_references()
		self.assertIsNone(pp.sub_assembly_items[-1].production_plan_item)
		pp.sub_assembly_items.pop()

		# reattempting on same doc shouldn't change anything
		pp._rename_temporary_references()
		for po_item, subassy_item in zip(pp.po_items, pp.sub_assembly_items, strict=False):
			self.assertEqual(po_item.name, subassy_item.production_plan_item)

	def test_produced_qty_for_multi_level_bom_item(self):
		# Create Items and BOMs
		rm_item = make_item(properties={"is_stock_item": 1}).name
		sub_assembly_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name

		make_stock_entry(
			item_code=rm_item,
			qty=60,
			to_warehouse="Work In Progress - _TC",
			rate=99,
			purpose="Material Receipt",
		)

		make_bom(item=sub_assembly_item, raw_materials=[rm_item], rm_qty=3)
		make_bom(item=fg_item, raw_materials=[sub_assembly_item], rm_qty=4)

		# Step - 1: Create Production Plan
		pln = create_production_plan(
			item_code=fg_item, planned_qty=5, skip_getting_mr_items=1, do_not_submit=1
		)
		pln.get_sub_assembly_items()
		pln.submit()

		# Step - 2: Create Work Orders
		pln.make_work_order()
		work_orders = frappe.get_all("Work Order", filters={"production_plan": pln.name}, pluck="name")
		sa_wo = fg_wo = None
		for work_order in work_orders:
			wo_doc = frappe.get_doc("Work Order", work_order)
			if wo_doc.production_plan_item:
				wo_doc.update(
					{
						"wip_warehouse": "Work In Progress - _TC",
						"fg_warehouse": "Finished Goods - _TC",
						"source_warehouse": "Work In Progress - _TC",
					}
				)
				fg_wo = wo_doc.name
			else:
				wo_doc.update(
					{
						"wip_warehouse": "Work In Progress - _TC",
						"fg_warehouse": "Work In Progress - _TC",
						"source_warehouse": "Work In Progress - _TC",
					}
				)
				sa_wo = wo_doc.name
			wo_doc.submit()

		# Step - 3: Complete Work Orders
		se = frappe.get_doc(make_se_from_wo(sa_wo, "Manufacture"))
		se.submit()

		se = frappe.get_doc(make_se_from_wo(fg_wo, "Manufacture"))
		se.submit()

		# Step - 4: Check Production Plan Item Produced Qty
		pln.load_from_db()
		self.assertEqual(pln.status, "Completed")
		self.assertEqual(pln.po_items[0].produced_qty, 5)

	def test_material_request_item_for_purchase_uom(self):
		from erpnext.stock.doctype.item.test_item import make_item

		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1"}).name
		bom_item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1", "purchase_uom": "Nos"}
		).name

		if not frappe.db.exists("UOM Conversion Detail", {"parent": bom_item, "uom": "Nos"}):
			doc = frappe.get_doc("Item", bom_item)
			doc.append("uoms", {"uom": "Nos", "conversion_factor": 10})
			doc.save()

		make_bom(item=fg_item, raw_materials=[bom_item], source_warehouse="_Test Warehouse - _TC")

		pln = create_production_plan(
			item_code=fg_item, planned_qty=10, ignore_existing_ordered_qty=1, stock_uom="_Test UOM 1"
		)

		pln.make_material_request()

		for row in pln.mr_items:
			self.assertEqual(row.uom, "Nos")
			self.assertEqual(row.quantity, 1)

		for row in frappe.get_all(
			"Material Request Item",
			filters={"production_plan": pln.name},
			fields=["item_code", "uom", "qty"],
		):
			self.assertEqual(row.item_code, bom_item)
			self.assertEqual(row.uom, "Nos")
			self.assertEqual(row.qty, 1)

	def test_material_request_item_quantity_rounded_to_precision(self):
		from erpnext.stock.doctype.item.test_item import make_item

		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1"}).name
		bom_item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1", "purchase_uom": "Kg"}
		).name

		if not frappe.db.exists("UOM Conversion Detail", {"parent": bom_item, "uom": "Kg"}):
			doc = frappe.get_doc("Item", bom_item)
			doc.append("uoms", {"uom": "Kg", "conversion_factor": 3})
			doc.save()

		make_bom(item=fg_item, raw_materials=[bom_item], source_warehouse="_Test Warehouse - _TC")

		pln = create_production_plan(
			item_code=fg_item, planned_qty=10, ignore_existing_ordered_qty=1, stock_uom="_Test UOM 1"
		)

		precision = frappe.get_precision("Material Request Plan Item", "quantity")
		self.assertEqual(len(pln.mr_items), 1)
		self.assertEqual(pln.mr_items[0].quantity, flt(10 / 3, precision))

	def test_material_request_for_sub_assembly_items(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		bom_tree = {
			"Fininshed Goods1 For MR": {
				"SubAssembly1 For MR": {"SubAssembly1-1 For MR": {"ChildPart1 For MR": {}}}
			}
		}

		parent_bom = create_nested_bom(bom_tree, prefix="")
		plan = create_production_plan(
			item_code=parent_bom.item, planned_qty=10, ignore_existing_ordered_qty=1, do_not_submit=1
		)

		plan.get_sub_assembly_items()

		mr_items = []
		for row in plan.sub_assembly_items:
			mr_items.append(row.production_item)
			row.type_of_manufacturing = "Material Request"

		plan.save()
		items = get_items_for_material_requests(plan.as_dict())

		validate_mr_items = [d.get("item_code") for d in items]
		for item_code in mr_items:
			self.assertIn(item_code, validate_mr_items)

	def test_reserved_qty_for_production_plan_for_material_requests(self):
		from erpnext.stock.utils import get_or_make_bin

		bin_name = get_or_make_bin("Raw Material Item 1", "_Test Warehouse - _TC")
		before_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		pln = create_production_plan(item_code="Test Production Item 1")

		bin_name = get_or_make_bin("Raw Material Item 1", "_Test Warehouse - _TC")
		after_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		self.assertEqual(after_qty - before_qty, 1)
		pln = frappe.get_doc("Production Plan", pln.name)
		pln.cancel()

		bin_name = get_or_make_bin("Raw Material Item 1", "_Test Warehouse - _TC")
		after_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		pln.reload()
		self.assertEqual(pln.docstatus, 2)
		self.assertEqual(after_qty, before_qty)

	def test_reserved_qty_for_production_plan_for_work_order(self):
		from erpnext.stock.utils import get_or_make_bin

		bin_name = get_or_make_bin("Raw Material Item 1", "_Test Warehouse - _TC")
		before_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		pln = create_production_plan(item_code="Test Production Item 1")

		bin_name = get_or_make_bin("Raw Material Item 1", "_Test Warehouse - _TC")
		after_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		self.assertEqual(after_qty - before_qty, 1)

		pln.make_work_order()

		work_orders = []
		for row in frappe.get_all("Work Order", filters={"production_plan": pln.name}, fields=["name"]):
			wo_doc = frappe.get_doc("Work Order", row.name)
			wo_doc.source_warehouse = "_Test Warehouse - _TC"
			wo_doc.wip_warehouse = "_Test Warehouse 1 - _TC"
			wo_doc.fg_warehouse = "_Test Warehouse - _TC"
			for d in wo_doc.required_items:
				d.source_warehouse = "_Test Warehouse - _TC"
				make_stock_entry(
					item_code=d.item_code,
					qty=d.required_qty,
					rate=100,
					target="_Test Warehouse - _TC",
				)

			wo_doc.submit()
			work_orders.append(wo_doc)

		bin_name = get_or_make_bin("Raw Material Item 1", "_Test Warehouse - _TC")
		after_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		self.assertEqual(after_qty, before_qty)

		rm_work_order = None
		for wo_doc in work_orders:
			for d in wo_doc.required_items:
				if d.item_code == "Raw Material Item 1":
					rm_work_order = wo_doc
					break

		if rm_work_order:
			s = frappe.get_doc(make_se_from_wo(rm_work_order.name, "Material Transfer for Manufacture", 1))
			s.submit()
			bin_name = get_or_make_bin("Raw Material Item 1", "_Test Warehouse - _TC")
			after_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

			self.assertEqual(after_qty, before_qty)

	def test_plan_reservation_offsets_work_order_in_another_warehouse(self):
		from erpnext.manufacturing.doctype.production_plan.services.reservation import (
			get_reserved_qty_for_production_plan,
		)

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		plan_warehouse = "_Test Warehouse - _TC"
		work_order_warehouse = "_Test Warehouse 1 - _TC"
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=plan_warehouse)

		plan = create_production_plan(
			item_code=fg_item, planned_qty=10, ignore_existing_ordered_qty=1, do_not_submit=1
		)
		plan.submit()
		self.assertEqual(get_reserved_qty_for_production_plan(rm_item, plan_warehouse), 10)
		bin_name = frappe.db.get_value("Bin", {"item_code": rm_item, "warehouse": plan_warehouse}, "name")
		bin = frappe.get_doc("Bin", bin_name)
		self.assertEqual(bin.reserved_qty_for_production_plan, 10)
		projected_qty = bin.projected_qty

		work_order = submit_work_order_from_plan(plan, 5, work_order_warehouse)

		self.assertEqual(get_reserved_qty_for_production_plan(rm_item, plan_warehouse), 5)
		bin.reload()
		self.assertEqual(bin.reserved_qty_for_production_plan, 5)
		self.assertEqual(bin.projected_qty, projected_qty + 5)

		work_order.cancel()
		bin.reload()
		self.assertEqual(bin.reserved_qty_for_production_plan, 10)
		self.assertEqual(bin.projected_qty, projected_qty)

	def test_plan_reservation_ignores_work_orders_of_other_plans(self):
		from erpnext.manufacturing.doctype.production_plan.services.reservation import (
			get_reserved_qty_for_production_plan,
		)

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		first_warehouse = "_Test Warehouse - _TC"
		second_warehouse = "_Test Warehouse 1 - _TC"
		plans = []
		for warehouse in (first_warehouse, second_warehouse):
			fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
			make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse)
			plans.append(
				create_production_plan(item_code=fg_item, planned_qty=10, ignore_existing_ordered_qty=1)
			)

		submit_work_order_from_plan(plans[1], 10, first_warehouse)

		self.assertEqual(get_reserved_qty_for_production_plan(rm_item, first_warehouse), 10)
		self.assertEqual(get_reserved_qty_for_production_plan(rm_item, second_warehouse), 0)

	def test_plan_reservation_kept_for_work_order_without_source_warehouse(self):
		from unittest.mock import patch

		from erpnext.manufacturing.doctype.production_plan.services.reservation import (
			get_reserved_qty_for_production_plan,
		)
		from erpnext.manufacturing.doctype.work_order.work_order import WorkOrder

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		plan_warehouse = "_Test Warehouse - _TC"
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=plan_warehouse)
		plan = create_production_plan(item_code=fg_item, planned_qty=10, ignore_existing_ordered_qty=1)

		# an order submitted before source warehouses were required
		with patch.object(WorkOrder, "validate_warehouse"):
			submit_work_order_from_plan(plan, 5, None)

		self.assertEqual(get_reserved_qty_for_production_plan(rm_item, plan_warehouse), 10)
		self.assertEqual(
			frappe.db.get_value(
				"Bin", {"item_code": rm_item, "warehouse": plan_warehouse}, "reserved_qty_for_production_plan"
			),
			10,
		)

	def test_plan_reservation_released_when_plan_completes(self):
		plan, work_order = make_plan_with_sub_assembly()
		work_order.submit()
		make_stock_entry(
			item_code=plan.sub_assembly_items[0].production_item,
			qty=5,
			rate=10,
			target=work_order.source_warehouse,
		)
		frappe.get_doc(make_se_from_wo(work_order.name, "Material Transfer for Manufacture", 5)).submit()
		raw_material = plan.mr_items[0]
		bin = frappe.get_doc(
			"Bin", {"item_code": raw_material.item_code, "warehouse": raw_material.warehouse}
		)
		self.assertEqual(bin.reserved_qty_for_production_plan, 5)

		manufacture = frappe.get_doc(make_se_from_wo(work_order.name, "Manufacture", 5))
		manufacture.submit()
		self.assertEqual(frappe.db.get_value("Production Plan", plan.name, "status"), "Completed")
		bin.reload()
		self.assertEqual(bin.reserved_qty_for_production_plan, 0)

		manufacture.cancel()
		bin.reload()
		self.assertEqual(bin.reserved_qty_for_production_plan, 5)

	def test_plan_reservation_released_when_last_work_order_is_closed(self):
		from unittest.mock import patch

		from erpnext.manufacturing.doctype.work_order.work_order import WorkOrder, close_work_order

		plan, work_order = make_plan_with_sub_assembly()
		work_order.submit()
		plan.make_work_order()
		sub_assembly = plan.sub_assembly_items[0]
		sub_assembly_work_order = frappe.get_doc(
			"Work Order", {"production_plan": plan.name, "production_item": sub_assembly.production_item}
		)
		sub_assembly_work_order.wip_warehouse = "_Test Warehouse 2 - _TC"
		for item in sub_assembly_work_order.required_items:
			item.source_warehouse = None
		# an order submitted before source warehouses were required
		with patch.object(WorkOrder, "validate_warehouse"):
			sub_assembly_work_order.submit()

		make_stock_entry(
			item_code=sub_assembly.production_item, qty=5, rate=10, target=work_order.source_warehouse
		)
		frappe.get_doc(make_se_from_wo(work_order.name, "Material Transfer for Manufacture", 5)).submit()
		frappe.get_doc(make_se_from_wo(work_order.name, "Manufacture", 5)).submit()
		raw_material = plan.mr_items[0]
		bin = frappe.get_doc(
			"Bin", {"item_code": raw_material.item_code, "warehouse": raw_material.warehouse}
		)
		self.assertEqual(bin.reserved_qty_for_production_plan, 5)

		close_work_order(sub_assembly_work_order.name, "Closed")
		self.assertEqual(frappe.db.get_value("Production Plan", plan.name, "status"), "Completed")
		bin.reload()
		self.assertEqual(bin.reserved_qty_for_production_plan, 0)

	def test_work_order_closed_short_leaves_its_rest_to_order_again(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order

		warehouse = "_Test Warehouse - _TC"
		properties = {"is_stock_item": 1, "valuation_rate": 10, "stock_uom": "Kg"}
		rm_item = make_item(properties=properties).name
		fg_item = make_item(properties=properties).name
		make_bom(
			item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse, process_loss_percentage=10
		)
		make_stock_entry(item_code=rm_item, qty=10, rate=10, target=warehouse)

		plan = create_production_plan(item_code=fg_item, planned_qty=10, warehouse=warehouse, stock_uom="Kg")
		plan.make_work_order()
		work_order = frappe.get_doc("Work Order", {"production_plan": plan.name})
		work_order.update({"skip_transfer": 1, "source_warehouse": warehouse, "fg_warehouse": warehouse})
		work_order.submit()
		frappe.get_doc(make_se_from_wo(work_order.name, "Manufacture", 6)).submit()
		close_work_order(work_order.name, "Closed")

		# 6 made with 10% unplanned loss leaves 5.4 good, so 4.6 is ordered again
		pending = ProductionPlanWorkOrderQuantities(plan.name).get_pending_quantities(plan)
		self.assertEqual(pending["production_plan_item"][plan.po_items[0].name], 4.6)

	def test_closed_work_order_that_made_all_good_output_leaves_nothing_pending(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order

		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)
		warehouse = "_Test Warehouse - _TC"
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		bom = make_bom(
			item=fg_item,
			raw_materials=[rm_item],
			quantity=10,
			rm_qty=10,
			process_loss_percentage=10,
			source_warehouse=warehouse,
		)
		make_stock_entry(item_code=rm_item, qty=20, rate=10, target=warehouse)

		# 10 Nos with 10% planned loss orders 12
		plan = create_production_plan(
			item_code=fg_item, planned_qty=10, warehouse=warehouse, consider_process_loss=1
		)
		plan.make_work_order()
		work_order = frappe.get_doc("Work Order", {"production_plan": plan.name})
		work_order.update({"skip_transfer": 1, "source_warehouse": warehouse, "fg_warehouse": warehouse})
		work_order.submit()
		# made with no loss, so 10 of the 12 already cover the plan
		bom.db_set("process_loss_percentage", 0)
		frappe.get_doc(make_se_from_wo(work_order.name, "Manufacture", 10)).submit()
		close_work_order(work_order.name, "Closed")

		pending = ProductionPlanWorkOrderQuantities(plan.name).get_pending_quantities(plan)
		self.assertEqual(pending["production_plan_item"][plan.po_items[0].name], 0)

	def test_plan_reserves_sub_assembly_taken_from_stock(self):
		warehouse = "_Test Warehouse - _TC"
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		sub_assembly_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		make_bom(item=sub_assembly_item, raw_materials=[rm_item], source_warehouse=warehouse)
		make_bom(item=fg_item, raw_materials=[sub_assembly_item], source_warehouse=warehouse)
		make_stock_entry(item_code=sub_assembly_item, qty=5, rate=10, target=warehouse)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=10,
			warehouse=warehouse,
			sub_assembly_warehouse=warehouse,
			skip_available_sub_assembly_item=1,
			skip_getting_mr_items=1,
			do_not_submit=1,
		)
		plan.get_sub_assembly_items()
		plan.submit()
		self.assertEqual(plan.sub_assembly_items[0].qty, 5)
		bin = frappe.get_doc("Bin", {"item_code": sub_assembly_item, "warehouse": warehouse})
		self.assertEqual(bin.reserved_qty_for_production_plan, 10)
		self.assertEqual(bin.projected_qty, -5)

		plan.make_work_order()
		for production_item in (fg_item, sub_assembly_item):
			work_order = frappe.get_doc(
				"Work Order", {"production_plan": plan.name, "production_item": production_item}
			)
			work_order.wip_warehouse = "_Test Warehouse 2 - _TC"
			work_order.submit()

		bin.reload()
		self.assertEqual(bin.reserved_qty_for_production, 10)
		self.assertEqual(bin.reserved_qty_for_production_plan, 0)
		self.assertEqual(bin.projected_qty, 0)

	def test_closed_plan_stays_closed_on_production(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		warehouse = "_Test Warehouse - _TC"
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=warehouse)
		plan = create_production_plan(item_code=fg_item, planned_qty=10, ignore_existing_ordered_qty=1)
		work_order = submit_work_order_from_plan(plan, 5, warehouse)
		plan.set_status(close=True)

		make_stock_entry(item_code=rm_item, qty=5, rate=10, target=warehouse)
		frappe.get_doc(make_se_from_wo(work_order.name, "Material Transfer for Manufacture", 5)).submit()
		frappe.get_doc(make_se_from_wo(work_order.name, "Manufacture", 5)).submit()

		self.assertEqual(frappe.db.get_value("Production Plan", plan.name, "status"), "Closed")
		self.assertEqual(
			frappe.db.get_value(
				"Bin", {"item_code": rm_item, "warehouse": warehouse}, "reserved_qty_for_production_plan"
			),
			0,
		)

	def test_plan_reservation_offsets_are_distributed_across_warehouses(self):
		from erpnext.manufacturing.doctype.production_plan.services.reservation import (
			_get_remaining_reserved_qty,
		)

		reservations = {"Warehouse A": 6, "Warehouse B": 4}
		cases = [
			({"Warehouse A": 5}, 1, 4),
			({"Warehouse C": 5}, 3, 2),
			({"Warehouse A": 8}, 0, 2),
			({"Warehouse C": 20}, 0, 0),
		]
		for work_order_reservations, warehouse_a_qty, warehouse_b_qty in cases:
			with self.subTest(work_order_reservations=work_order_reservations):
				self.assertEqual(
					_get_remaining_reserved_qty(reservations, work_order_reservations, "Warehouse A"),
					warehouse_a_qty,
				)
				self.assertEqual(
					_get_remaining_reserved_qty(reservations, work_order_reservations, "Warehouse B"),
					warehouse_b_qty,
				)

		self.assertEqual(
			_get_remaining_reserved_qty({"Warehouse A": 5}, {"Warehouse B": 4}, "Warehouse A"), 1
		)

	def test_reserved_qty_for_production_plan_for_less_rm_qty(self):
		from erpnext.stock.utils import get_or_make_bin

		bin_name = get_or_make_bin("Raw Material Item 1", "_Test Warehouse - _TC")
		before_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		pln = create_production_plan(item_code="Test Production Item 1", planned_qty=10)

		bin_name = get_or_make_bin("Raw Material Item 1", "_Test Warehouse - _TC")
		after_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		self.assertEqual(after_qty - before_qty, 10)

		pln.make_work_order()

		for row in frappe.get_all("Work Order", filters={"production_plan": pln.name}, fields=["name"]):
			wo_doc = frappe.get_doc("Work Order", row.name)
			wo_doc.source_warehouse = "_Test Warehouse - _TC"
			wo_doc.wip_warehouse = "_Test Warehouse 1 - _TC"
			wo_doc.fg_warehouse = "_Test Warehouse - _TC"
			for d in wo_doc.required_items:
				d.source_warehouse = "_Test Warehouse - _TC"
				d.required_qty -= 5
				make_stock_entry(
					item_code=d.item_code,
					qty=d.required_qty,
					rate=100,
					target="_Test Warehouse - _TC",
				)

			wo_doc.submit()

		bin_name = get_or_make_bin("Raw Material Item 1", "_Test Warehouse - _TC")
		after_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		self.assertEqual(after_qty, before_qty)
		self.assertNotIn(frappe.db.get_value("Production Plan", pln.name, "status"), ["Completed", "Closed"])

	def test_reserved_qty_for_production_plan_for_material_requests_with_multi_UOM(self):
		from erpnext.stock.utils import get_or_make_bin

		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1"}).name
		bom_item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1", "purchase_uom": "Nos"}
		).name

		if not frappe.db.exists("UOM Conversion Detail", {"parent": bom_item, "uom": "Nos"}):
			doc = frappe.get_doc("Item", bom_item)
			doc.append("uoms", {"uom": "Nos", "conversion_factor": 25})
			doc.save()

		make_bom(item=fg_item, raw_materials=[bom_item], source_warehouse="_Test Warehouse - _TC")

		bin_name = get_or_make_bin(bom_item, "_Test Warehouse - _TC")
		before_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		pln = create_production_plan(
			item_code=fg_item, planned_qty=100, ignore_existing_ordered_qty=1, stock_uom="_Test UOM 1"
		)

		for row in pln.mr_items:
			self.assertEqual(row.uom, "Nos")
			self.assertEqual(row.quantity, 4)

			reserved_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))
			self.assertEqual(reserved_qty - before_qty, 100.0)

		pln.submit_material_request = 1
		pln.make_work_order()

		for work_order in frappe.get_all(
			"Work Order",
			fields=["name"],
			filters={"production_plan": pln.name},
		):
			wo_doc = frappe.get_doc("Work Order", work_order.name)
			wo_doc.source_warehouse = "_Test Warehouse - _TC"
			wo_doc.wip_warehouse = "_Test Warehouse 1 - _TC"
			wo_doc.fg_warehouse = "_Test Warehouse - _TC"
			wo_doc.submit()

		reserved_qty_after_mr = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))
		self.assertEqual(reserved_qty_after_mr, before_qty)

	def test_reserved_qty_for_production_plan_with_partial_stock(self):
		from erpnext.stock.utils import get_or_make_bin

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse="_Test Warehouse - _TC")

		make_stock_entry(item_code=rm_item, qty=4, rate=100, target="_Test Warehouse - _TC")

		bin_name = get_or_make_bin(rm_item, "_Test Warehouse - _TC")
		before_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		pln = create_production_plan(item_code=fg_item, planned_qty=10, ignore_existing_ordered_qty=1)

		row = next(d for d in pln.mr_items if d.item_code == rm_item)
		self.assertEqual(row.required_bom_qty, 10)
		self.assertEqual(row.quantity, 6)

		after_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))
		self.assertEqual(after_qty - before_qty, 10)

		pln.reload()
		pln.cancel()

		after_cancel = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))
		self.assertEqual(after_cancel, before_qty)

	def test_reserved_qty_for_production_plan_with_split_raw_material(self):
		from erpnext.stock.utils import get_or_make_bin

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=10, source_warehouse="_Test Warehouse - _TC")
		make_stock_entry(item_code=rm_item, qty=6, rate=100, target="_Test Warehouse 1 - _TC")

		pln = create_production_plan(
			item_code=fg_item,
			for_warehouse="_Test Warehouse - _TC",
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=1,
			do_not_save=1,
		)
		items = get_items_for_material_requests(
			pln.as_dict(), warehouses=[{"warehouse": "_Test Warehouse 1 - _TC"}]
		)
		self.assertEqual([row["material_request_type"] for row in items], ["Material Transfer", "Purchase"])
		self.assertEqual([row["required_bom_qty"] for row in items], [6, 4])

		pln.extend("mr_items", items)
		pln.insert()
		pln.submit()

		bin_name = get_or_make_bin(rm_item, "_Test Warehouse - _TC")
		self.assertEqual(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"), 10)

	def _plan_with_shared_raw_material(self, rm_item, qty_per_order):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse="_Test Warehouse - _TC")

		pln = create_production_plan(
			item_code=fg_item,
			ignore_existing_ordered_qty=1,
			do_not_save=1,
			skip_getting_mr_items=1,
		)
		pln.get_items_from = "Sales Order"
		for _ in range(2):
			so = make_sales_order(item_code=fg_item, qty=qty_per_order)
			pln.append(
				"sales_orders",
				{
					"sales_order": so.name,
					"sales_order_date": so.transaction_date,
					"customer": so.customer,
					"grand_total": so.grand_total,
				},
			)
		pln.get_items()
		return pln

	def test_safety_stock_added_once_for_repeated_raw_material(self):
		rm_item = make_item(properties={"is_stock_item": 1, "safety_stock": 10, "valuation_rate": 100}).name
		make_stock_entry(item_code=rm_item, qty=100, rate=100, target="_Test Warehouse - _TC")

		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=50)
		pln.include_safety_stock = 1

		items = get_items_for_material_requests(pln.as_dict())
		quantities = sorted(flt(d.get("quantity")) for d in items if d.get("item_code") == rm_item)
		self.assertEqual(quantities, [0, 10])

	def test_safety_stock_added_once_with_negative_or_ignored_projected_qty(self):
		from erpnext.stock.utils import get_or_make_bin

		rm_item = make_item(properties={"is_stock_item": 1, "safety_stock": 100}).name
		bin_name = get_or_make_bin(rm_item, "_Test Warehouse - _TC")
		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=250)
		pln.po_items[1].planned_qty = 1000
		pln.include_safety_stock = 1

		for projected_qty in (-5, 0, 200, 1500):
			frappe.db.set_value("Bin", bin_name, "projected_qty", projected_qty)
			for consider_projected_qty in (0, 1):
				with self.subTest(projected_qty=projected_qty, consider_projected_qty=consider_projected_qty):
					pln.ignore_existing_ordered_qty = consider_projected_qty
					items = get_items_for_material_requests(pln.as_dict())
					expected_qty = [350, 1000]
					if consider_projected_qty and projected_qty > 0:
						expected_qty = [150, 1000] if projected_qty == 200 else [0, 0]
					self.assertEqual([row["quantity"] for row in items], expected_qty)
					self.assertEqual([row["required_bom_qty"] for row in items], [250, 1000])
					self.assertEqual([row["safety_stock"] for row in items], [100, 100])
					self.assertEqual(
						[row["sales_order"] for row in items], [row.sales_order for row in pln.po_items]
					)

	def test_safety_stock_counted_once_before_minimum_order_qty(self):
		from erpnext.stock.utils import get_or_make_bin

		rm_item = make_item(properties={"is_stock_item": 1, "safety_stock": 100, "min_order_qty": 1234}).name
		bin_name = get_or_make_bin(rm_item, "_Test Warehouse - _TC")
		frappe.db.set_value("Bin", bin_name, "projected_qty", -5)
		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=250)
		pln.include_safety_stock = 1
		pln.consider_minimum_order_qty = 1

		for second_qty, expected_qty in ((800, [1234, 0]), (1000, [1234, 1234])):
			with self.subTest(second_qty=second_qty):
				pln.po_items[1].planned_qty = second_qty
				items = get_items_for_material_requests(pln.as_dict())
				self.assertEqual([row["quantity"] for row in items], expected_qty)

	def test_safety_stock_is_separate_for_each_item_and_warehouse(self):
		from collections import defaultdict

		from erpnext.manufacturing.doctype.production_plan.services.material_request import (
			_required_qty_for_mr,
		)

		row = frappe._dict(qty=250, safety_stock=100, purchase_uom="Nos", stock_uom="Nos")
		items_and_warehouses = [
			("Raw Material Item 1", "_Test Warehouse - _TC"),
			("Raw Material Item 1", "_Test Warehouse 1 - _TC"),
			("Raw Material Item 2", "_Test Warehouse - _TC"),
		]
		for consider_projected_qty in (0, 1):
			with self.subTest(consider_projected_qty=consider_projected_qty):
				consumed_qty = defaultdict(float)
				quantities = []
				for item_code, warehouse in items_and_warehouses * 2:
					row.item_code = item_code
					quantities.append(
						_required_qty_for_mr(
							row, consider_projected_qty, warehouse, {"projected_qty": -5}, consumed_qty, True
						)
					)
				self.assertEqual(quantities, [350, 350, 350, 250, 250, 250])

	def test_safety_stock_added_once_before_transferring_materials(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.stock.utils import get_or_make_bin

		rm_item = make_item(properties={"is_stock_item": 1, "safety_stock": 100, "min_order_qty": 1234}).name
		source_warehouse = create_warehouse("Safety Stock Source Warehouse", company="_Test Company")
		make_stock_entry(item_code=rm_item, qty=2000, rate=100, target=source_warehouse)
		bin_name = get_or_make_bin(rm_item, "_Test Warehouse - _TC")
		frappe.db.set_value("Bin", bin_name, "projected_qty", -5)
		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=250)
		pln.po_items[1].planned_qty = 1000
		pln.for_warehouse = "_Test Warehouse - _TC"
		pln.include_safety_stock = 1
		pln.consider_minimum_order_qty = 1

		items = get_items_for_material_requests(pln.as_dict(), warehouses=[{"warehouse": source_warehouse}])
		self.assertEqual([row["material_request_type"] for row in items], ["Material Transfer"] * 2)
		self.assertEqual([row["quantity"] for row in items], [350, 1000])

	def test_minimum_order_qty_surplus_covers_later_rows(self):
		rm_item = make_item(properties={"is_stock_item": 1, "min_order_qty": 100, "valuation_rate": 100}).name
		make_stock_entry(item_code=rm_item, qty=40, rate=100, target="_Test Warehouse - _TC")

		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=50)
		pln.consider_minimum_order_qty = 1

		items = get_items_for_material_requests(pln.as_dict())
		quantities = sorted(flt(d.get("quantity")) for d in items if d.get("item_code") == rm_item)
		self.assertEqual(quantities, [0, 100])

	def test_minimum_order_qty_surplus_carries_across_sales_orders(self):
		from erpnext.stock.utils import get_or_make_bin

		rm_item = make_item(properties={"is_stock_item": 1, "min_order_qty": 1234}).name
		bin_name = get_or_make_bin(rm_item, "_Test Warehouse - _TC")
		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=250)
		pln.consider_minimum_order_qty = 1

		for projected_qty in (0, -5):
			frappe.db.set_value("Bin", bin_name, "projected_qty", projected_qty)
			for consider_projected_qty in (0, 1):
				pln.ignore_existing_ordered_qty = consider_projected_qty
				for second_qty, expected_qty in ((500, [1234, 0]), (984, [1234, 0]), (1000, [1234, 1234])):
					with self.subTest(
						projected_qty=projected_qty,
						consider_projected_qty=consider_projected_qty,
						second_qty=second_qty,
					):
						pln.po_items[1].planned_qty = second_qty
						items = get_items_for_material_requests(pln.as_dict())
						self.assertEqual([row["quantity"] for row in items], expected_qty)
						self.assertEqual([row["required_bom_qty"] for row in items], [250, second_qty])
						self.assertEqual(
							[row["sales_order"] for row in items], [row.sales_order for row in pln.po_items]
						)

	def test_minimum_order_qty_does_not_purchase_when_stock_covers_demand(self):
		rm_item = make_item(properties={"is_stock_item": 1, "min_order_qty": 1234}).name
		make_stock_entry(item_code=rm_item, qty=1000, rate=100, target="_Test Warehouse - _TC")
		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=250)
		pln.consider_minimum_order_qty = 1

		items = get_items_for_material_requests(pln.as_dict())
		self.assertEqual([row["quantity"] for row in items], [0, 0])

	def test_minimum_order_qty_does_not_transfer_surplus_stock(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		rm_item = make_item(properties={"is_stock_item": 1, "min_order_qty": 1234}).name
		source_warehouse = create_warehouse("MOQ Sufficient Source Warehouse", company="_Test Company")
		make_stock_entry(item_code=rm_item, qty=1500, rate=100, target=source_warehouse)
		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=250)
		pln.consider_minimum_order_qty = 1
		pln.for_warehouse = "_Test Warehouse - _TC"

		items = get_items_for_material_requests(pln.as_dict(), warehouses=[{"warehouse": source_warehouse}])
		self.assertEqual([row["material_request_type"] for row in items], ["Material Transfer"] * 2)
		self.assertEqual([row["quantity"] for row in items], [250, 250])

	def test_minimum_order_qty_respects_purchase_groups_and_sales_orders(self):
		from erpnext.manufacturing.doctype.production_plan.services.material_request import (
			_apply_minimum_order_qty,
		)

		base_row = {
			"item_code": "Raw Material Item 1",
			"warehouse": "_Test Warehouse - _TC",
			"supplier": "_Test Supplier",
			"sales_order": "SO-1",
			"material_request_type": "Purchase",
			"uom": "Nos",
			"conversion_factor": 1,
			"min_order_qty": 1234,
			"quantity": 250,
		}
		rows = [
			base_row.copy(),
			base_row | {"quantity": 500},
			base_row | {"warehouse": "_Test Warehouse 1 - _TC"},
			base_row | {"supplier": "_Test Supplier 1"},
			base_row | {"item_code": "Raw Material Item 2"},
			base_row | {"material_request_type": "Subcontracting"},
			base_row | {"material_request_type": "Material Transfer", "quantity": 1000},
			base_row | {"material_request_type": "Manufacture"},
			base_row | {"sales_order": "SO-2", "quantity": 400},
			base_row | {"sales_order": "SO-3", "quantity": 100},
		]
		expected_rows = [row.copy() for row in rows]
		quantities = [734, 500, 1234, 1234, 1234, 1234, 1000, 250, 0, 1234]
		for row, quantity in zip(expected_rows, quantities, strict=True):
			row["quantity"] = quantity

		_apply_minimum_order_qty(rows)
		self.assertEqual(rows, expected_rows)

	def test_minimum_order_qty_shortfall_uses_stock_uom(self):
		from erpnext.manufacturing.doctype.production_plan.services.material_request import (
			_apply_minimum_order_qty,
		)

		frappe.db.set_default("float_precision", "3")
		rows = [
			{
				"item_code": "Raw Material Item 1",
				"warehouse": "_Test Warehouse - _TC",
				"material_request_type": "Purchase",
				"uom": uom,
				"conversion_factor": conversion_factor,
				"min_order_qty": 1234,
				"quantity": quantity,
			}
			for uom, conversion_factor, quantity in (("_Test UOM 1", 7, 10), ("Nos", 1, 500))
		]
		_apply_minimum_order_qty(rows)
		self.assertEqual([row["quantity"] for row in rows], [104.858, 500])
		self.assertGreaterEqual(sum(row["quantity"] * row["conversion_factor"] for row in rows), 1234)

		rows[0].update(uom="Nos", quantity=10)
		_apply_minimum_order_qty(rows)
		self.assertEqual([row["quantity"] for row in rows], [105, 500])

	def test_minimum_order_qty_surplus_includes_rounding(self):
		from erpnext.manufacturing.doctype.production_plan.services.material_request import (
			_apply_minimum_order_qty,
		)

		rows = [
			{
				"item_code": "Raw Material Item 1",
				"warehouse": "_Test Warehouse - _TC",
				"sales_order": sales_order,
				"material_request_type": "Purchase",
				"uom": "Nos",
				"conversion_factor": 2,
				"min_order_qty": 5,
				"quantity": 1.5,
			}
			for sales_order in ("SO-1", "SO-2")
		]
		_apply_minimum_order_qty(rows)
		self.assertEqual([row["quantity"] for row in rows], [3, 0])

	def test_from_warehouse_for_purchase_material_request(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.stock.utils import get_or_make_bin

		create_item("RM-TEST-123 For Purchase", valuation_rate=100)
		get_or_make_bin("RM-TEST-123 For Purchase", "_Test Warehouse - _TC")
		t_warehouse = create_warehouse("_Test Store - _TC")
		make_stock_entry(
			item_code="Raw Material Item 1",
			qty=5,
			rate=100,
			target=t_warehouse,
		)

		plan = create_production_plan(item_code="Test Production Item 1", do_not_save=1)
		mr_items = get_items_for_material_requests(plan.as_dict(), warehouses=[{"warehouse": t_warehouse}])

		for d in mr_items:
			plan.append("mr_items", d)

		plan.save()

		for row in plan.mr_items:
			if row.material_request_type == "Material Transfer":
				self.assertEqual(row.from_warehouse, t_warehouse)

			row.material_request_type = "Purchase"

		plan.save()

		for row in plan.mr_items:
			self.assertFalse(row.from_warehouse)

	def _setup_group_rm_warehouse(self):
		"""FG + RM with a group raw-material warehouse (C1, C2) partially stocked (3 + 4)."""
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		group_warehouse = "_Test Warehouse Group - _TC"
		child_1 = "_Test Warehouse Group-C1 - _TC"
		child_2 = "_Test Warehouse Group-C2 - _TC"

		fg_item = "Test PP Group FG"
		rm_item = "Test PP Group RM"
		create_item(rm_item, valuation_rate=100)
		create_item(fg_item, valuation_rate=100)
		if not frappe.db.get_value("BOM", {"item": fg_item, "is_active": 1}):
			create_nested_bom({fg_item: {rm_item: {}}}, prefix="")

		make_stock_entry(item_code=rm_item, qty=3, rate=100, target=child_1)
		make_stock_entry(item_code=rm_item, qty=4, rate=100, target=child_2)

		return frappe._dict(
			group_warehouse=group_warehouse,
			children={child_1, child_2},
			for_wh=child_1,  # a leaf inside the group, used as For Warehouse
			fg_item=fg_item,
			rm_item=rm_item,
		)

	def test_group_raw_material_warehouse_aggregates_child_stock(self):
		"Combined child stock (3 + 4) is used as projected qty; material targets For Warehouse."
		data = self._setup_group_rm_warehouse()

		plan = create_production_plan(
			item_code=data.fg_item,
			planned_qty=10,
			for_warehouse=data.for_wh,
			raw_material_group_warehouse=data.group_warehouse,
			do_not_save=1,
			skip_getting_mr_items=1,
		)
		mr_items = get_items_for_material_requests(plan.as_dict())

		rm_rows = [d for d in mr_items if d.get("item_code") == data.rm_item]
		self.assertEqual(len(rm_rows), 1)
		# projected qty reflects the sum across both child warehouses, not a single child
		self.assertEqual(flt(rm_rows[0].get("projected_qty")), 7.0)
		# the group is only an availability scope; the row targets For Warehouse
		self.assertEqual(rm_rows[0].get("warehouse"), data.for_wh)

	def test_pooled_bin_details_sum_group_warehouse_children(self):
		data = self._setup_group_rm_warehouse()

		bin_details = get_pooled_bin_details(
			{"item_code": data.rm_item}, "_Test Company", data.group_warehouse
		)

		self.assertEqual(flt(bin_details["actual_qty"]), 7.0)
		self.assertEqual(flt(bin_details["projected_qty"]), 7.0)

	def test_group_raw_material_warehouse_transfers_from_child_warehouses(self):
		"Material is transferred only from actual child warehouses, never the group node."
		data = self._setup_group_rm_warehouse()

		plan = create_production_plan(
			item_code=data.fg_item,
			planned_qty=10,
			ignore_existing_ordered_qty=1,
			for_warehouse=data.for_wh,
			raw_material_group_warehouse=data.group_warehouse,
			do_not_save=1,
			skip_getting_mr_items=1,
		)
		mr_items = get_items_for_material_requests(
			plan.as_dict(), warehouses=[{"warehouse": data.group_warehouse}]
		)

		transfer_rows = [d for d in mr_items if d.get("material_request_type") == "Material Transfer"]
		self.assertTrue(transfer_rows)
		for row in transfer_rows:
			self.assertIn(row.get("from_warehouse"), data.children)
		for row in mr_items:
			# a group warehouse must never be a Material Request target
			self.assertNotEqual(row.get("warehouse"), data.group_warehouse)

	def test_group_transfer_buys_shortage_of_for_warehouse(self):
		data = self._setup_group_rm_warehouse()

		plan = create_production_plan(
			item_code=data.fg_item,
			planned_qty=10,
			ignore_existing_ordered_qty=1,
			for_warehouse=data.for_wh,
			raw_material_group_warehouse=data.group_warehouse,
			do_not_save=1,
			skip_getting_mr_items=1,
		)
		for get_parent_warehouse_data in (None, True):
			mr_items = get_items_for_material_requests(
				plan.as_dict(),
				warehouses=[{"warehouse": data.group_warehouse}],
				get_parent_warehouse_data=get_parent_warehouse_data,
			)

			quantities = {row.get("material_request_type"): flt(row.get("quantity")) for row in mr_items}
			self.assertEqual(quantities, {"Material Transfer": 4, "Purchase": 3})

	def test_for_warehouse_must_be_child_of_group(self):
		"A For Warehouse outside the chosen group warehouse is rejected on save."
		data = self._setup_group_rm_warehouse()

		plan = create_production_plan(
			item_code=data.fg_item,
			planned_qty=10,
			for_warehouse="_Test Warehouse - _TC",  # outside the group
			raw_material_group_warehouse=data.group_warehouse,
			do_not_save=1,
			skip_getting_mr_items=1,
		)
		self.assertRaises(frappe.ValidationError, plan.save)

	def test_group_warehouse_itself_or_of_another_company_is_rejected(self):
		data = self._setup_group_rm_warehouse()

		for for_warehouse, group_warehouse in (
			(data.group_warehouse, data.group_warehouse),
			(None, "All Warehouses - _TC1"),
		):
			plan = create_production_plan(
				item_code=data.fg_item,
				planned_qty=10,
				for_warehouse=for_warehouse,
				raw_material_group_warehouse=group_warehouse,
				do_not_save=1,
				skip_getting_mr_items=1,
			)
			self.assertRaises(frappe.ValidationError, plan.save)

	def test_for_warehouse_of_another_company_is_rejected(self):
		plan = create_production_plan(
			item_code=self._setup_group_rm_warehouse().fg_item,
			planned_qty=10,
			for_warehouse="_Test Warehouse 2 - _TC1",
			do_not_save=1,
			skip_getting_mr_items=1,
		)
		self.assertRaises(InvalidWarehouseCompany, plan.save)

	def test_row_warehouse_of_another_company_is_rejected(self):
		data = self._setup_group_rm_warehouse()
		other_company_warehouse = "_Test Warehouse 2 - _TC1"
		plan = create_production_plan(
			item_code=data.fg_item,
			planned_qty=10,
			warehouse="_Test Warehouse - _TC",
			do_not_save=1,
			skip_getting_mr_items=1,
		)
		plan.append(
			"mr_items",
			{"item_code": data.rm_item, "warehouse": other_company_warehouse, "quantity": 7},
		)
		self.assertRaises(InvalidWarehouseCompany, plan.save)

		plan.set("mr_items", [])
		plan.append(
			"sub_assembly_items",
			{
				"production_item": data.rm_item,
				"fg_warehouse": other_company_warehouse,
				"type_of_manufacturing": "In House",
				"qty": 5,
			},
		)
		self.assertRaises(InvalidWarehouseCompany, plan.save)

		plan.set("sub_assembly_items", [])
		plan.po_items[0].warehouse = other_company_warehouse
		self.assertRaises(InvalidWarehouseCompany, plan.save)

	def test_row_warehouse_of_plan_company_reserves_bin_on_submit(self):
		data = self._setup_group_rm_warehouse()
		warehouse = "_Test Warehouse - _TC"
		plan = create_production_plan(
			item_code=data.fg_item,
			planned_qty=10,
			warehouse=warehouse,
			do_not_save=1,
			skip_getting_mr_items=1,
		)
		plan.append(
			"mr_items",
			{"item_code": data.rm_item, "warehouse": warehouse, "quantity": 7, "required_bom_qty": 7},
		)

		def reserved_qty():
			return flt(
				frappe.db.get_value(
					"Bin",
					{"item_code": data.rm_item, "warehouse": warehouse},
					"reserved_qty_for_production_plan",
				)
			)

		reserved_before = reserved_qty()
		plan.insert()
		plan.submit()
		self.assertEqual(reserved_qty() - reserved_before, 7)

		plan.cancel()
		self.assertEqual(reserved_qty(), reserved_before)

	def test_for_warehouse_required_with_group_when_getting_raw_materials(self):
		"A group warehouse without a For Warehouse is rejected when raw materials are fetched."
		data = self._setup_group_rm_warehouse()

		plan = create_production_plan(
			item_code=data.fg_item,
			planned_qty=10,
			raw_material_group_warehouse=data.group_warehouse,
			skip_getting_mr_items=1,
		)
		self.assertRaises(frappe.ValidationError, get_items_for_material_requests, plan.as_dict())

	def test_skip_available_qty_for_sub_assembly_items(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		bom_tree = {
			"Fininshed Goods1 For SUB Test": {
				"SubAssembly1 For SUB Test": {"ChildPart1 For SUB Test": {}},
				"SubAssembly2 For SUB Test": {},
			}
		}

		parent_bom = create_nested_bom(bom_tree, prefix="")
		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=10,
			ignore_existing_ordered_qty=1,
			do_not_submit=1,
			skip_available_sub_assembly_item=1,
			sub_assembly_warehouse="_Test Warehouse - _TC",
			warehouse="_Test Warehouse - _TC",
		)

		make_stock_entry(
			item_code="SubAssembly1 For SUB Test",
			qty=5,
			rate=100,
			target="_Test Warehouse - _TC",
		)

		self.assertTrue(plan.skip_available_sub_assembly_item)

		plan.get_sub_assembly_items()

		for row in plan.sub_assembly_items:
			if row.production_item == "SubAssembly1 For SUB Test":
				self.assertEqual(row.qty, 5)

		mr_items = get_items_for_material_requests(plan.as_dict())
		for row in mr_items:
			row = frappe._dict(row)
			if row.item_code == "ChildPart1 For SUB Test":
				self.assertEqual(row.quantity, 5)

			if row.item_code == "SubAssembly2 For SUB Test":
				self.assertEqual(row.quantity, 10)

	def test_sub_assembly_and_their_raw_materials_exists(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		bom_tree = {
			"FG1 For SUB Test": {
				"SAB1 For SUB Test": {"CP1 For SUB Test": {}},
				"SAB2 For SUB Test": {},
			}
		}

		parent_bom = create_nested_bom(bom_tree, prefix="")
		for item in ["SAB1 For SUB Test", "SAB2 For SUB Test"]:
			make_stock_entry(item_code=item, qty=10, rate=100, target="_Test Warehouse - _TC")

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=10,
			ignore_existing_ordered_qty=1,
			do_not_submit=1,
			skip_available_sub_assembly_item=1,
			warehouse="_Test Warehouse - _TC",
			sub_assembly_warehouse="_Test Warehouse - _TC",
		)

		plan.get_sub_assembly_items()
		plan.save()

		items = get_items_for_material_requests(
			plan.as_dict(), warehouses=[{"warehouse": "_Test Warehouse - _TC"}]
		)

		self.assertFalse(items)

	def test_transfer_and_purchase_mrp_for_purchase_uom(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		bom_tree = {
			"Test FG Item INK PEN": {
				"Test RM Item INK": {},
			}
		}

		parent_bom = create_nested_bom(bom_tree, prefix="")
		if not frappe.db.exists("UOM Conversion Detail", {"parent": "Test RM Item INK", "uom": "Kg"}):
			doc = frappe.get_doc("Item", "Test RM Item INK")
			doc.purchase_uom = "Kg"
			doc.append("uoms", {"uom": "Kg", "conversion_factor": 0.5})
			doc.save()

		wh1 = create_warehouse("PNE Warehouse", company="_Test Company")
		wh2 = create_warehouse("MBE Warehouse", company="_Test Company")
		mrp_warhouse = create_warehouse("MRPBE Warehouse", company="_Test Company")

		make_stock_entry(
			item_code="Test RM Item INK",
			qty=2,
			rate=100,
			target=wh1,
		)

		make_stock_entry(
			item_code="Test RM Item INK",
			qty=2,
			rate=100,
			target=wh2,
		)

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=10,
			do_not_submit=1,
			warehouse="_Test Warehouse - _TC",
		)

		plan.for_warehouse = mrp_warhouse
		plan.ignore_existing_ordered_qty = 1

		items = get_items_for_material_requests(
			plan.as_dict(), warehouses=[{"warehouse": wh1}, {"warehouse": wh2}]
		)

		for row in items:
			row = frappe._dict(row)
			if row.material_request_type == "Material Transfer":
				self.assertEqual(row.uom, row.stock_uom)
				self.assertIn(row.from_warehouse, [wh1, wh2])
				self.assertEqual(row.quantity, 2)

			if row.material_request_type == "Purchase":
				self.assertNotEqual(row.uom, row.stock_uom)
				self.assertEqual(row.warehouse, mrp_warhouse)
				self.assertEqual(row.quantity, 12.0)

	def test_transfer_batches_share_stock_across_requirements(self):
		rm_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"safety_stock": 100,
				"min_order_qty": 1234,
			}
		).name
		source_warehouse = "_Test Warehouse 1 - _TC"
		for qty in (1, 1, 5, 3, 3, 4, 100):
			make_stock_entry(item_code=rm_item, qty=qty, rate=100, target=source_warehouse)
		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=250)
		pln.po_items[1].planned_qty = 1000
		pln.for_warehouse = "_Test Warehouse - _TC"
		warehouses = [{"warehouse": source_warehouse}]

		for safety_stock in (0, 1):
			for minimum_order_qty in (0, 1):
				with self.subTest(safety_stock=safety_stock, minimum_order_qty=minimum_order_qty):
					pln.include_safety_stock = safety_stock
					pln.consider_minimum_order_qty = minimum_order_qty
					items = get_items_for_material_requests(pln.as_dict(), warehouses=warehouses)
					self.assertEqual(
						[row["material_request_type"] for row in items],
						["Material Transfer", "Purchase", "Purchase"],
					)
					purchase_qty = [1234, 0] if minimum_order_qty else [133 + safety_stock * 100, 1000]
					self.assertEqual([row["quantity"] for row in items], [117, *purchase_qty])
					self.assertEqual(items[0]["from_warehouse"], source_warehouse)
					self.assertEqual([row["warehouse"] for row in items], [pln.for_warehouse] * 3)
					self.assertEqual([row["required_bom_qty"] for row in items], [117, 133, 1000])
					self.assertEqual(
						[row["sales_order"] for row in items],
						[pln.po_items[0].sales_order] * 2 + [pln.po_items[1].sales_order],
					)
					self.assertEqual(
						items, get_items_for_material_requests(pln.as_dict(), warehouses=warehouses)
					)

	def test_transfer_batches_keep_source_warehouses_and_requirements_separate(self):
		rm_item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1}).name
		source_warehouses = ["_Test Warehouse 1 - _TC", "_Test Warehouse 2 - _TC"]
		for warehouse, quantities in zip(source_warehouses, ((10, 20), (50, 60)), strict=True):
			for qty in quantities:
				make_stock_entry(item_code=rm_item, qty=qty, rate=100, target=warehouse)
		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=50)
		pln.po_items[1].planned_qty = 100
		pln.for_warehouse = "_Test Warehouse - _TC"

		items = get_items_for_material_requests(
			pln.as_dict(), warehouses=[{"warehouse": warehouse} for warehouse in source_warehouses]
		)
		transfers = [row for row in items if row["material_request_type"] == "Material Transfer"]
		self.assertEqual(len(transfers), 3)
		self.assertEqual(
			{(row["sales_order"], row["from_warehouse"]): row["quantity"] for row in transfers},
			{
				(pln.po_items[0].sales_order, source_warehouses[0]): 30,
				(pln.po_items[0].sales_order, source_warehouses[1]): 20,
				(pln.po_items[1].sales_order, source_warehouses[1]): 90,
			},
		)
		purchases = [row for row in items if row["material_request_type"] == "Purchase"]
		self.assertEqual(len(purchases), 1)
		self.assertEqual(purchases[0]["quantity"], 10)
		self.assertEqual(purchases[0]["sales_order"], pln.po_items[1].sales_order)

	def test_transfer_shared_stock_uses_stock_uom(self):
		rm_item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "Nos", "purchase_uom": "_Test UOM 1"},
			uoms=[{"uom": "_Test UOM 1", "conversion_factor": 10}],
		).name
		source_warehouse = "_Test Warehouse 1 - _TC"
		make_stock_entry(item_code=rm_item, qty=60, rate=100, target=source_warehouse)
		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=50)
		pln.for_warehouse = "_Test Warehouse - _TC"

		items = get_items_for_material_requests(pln.as_dict(), warehouses=[{"warehouse": source_warehouse}])
		self.assertEqual(
			[row["material_request_type"] for row in items],
			["Material Transfer", "Material Transfer", "Purchase"],
		)
		self.assertEqual([row["quantity"] for row in items], [50, 10, 4])
		self.assertEqual([row["uom"] for row in items], ["Nos", "Nos", "_Test UOM 1"])
		self.assertEqual([row["conversion_factor"] for row in items], [1, 1, 10])
		self.assertEqual(
			[row["sales_order"] for row in items],
			[pln.po_items[0].sales_order] + [pln.po_items[1].sales_order] * 2,
		)

	def test_transfer_shared_stock_rounds_away_float_residue(self):
		from erpnext.manufacturing.doctype.production_plan.services.material_request import (
			_transfer_from_locations,
		)

		locations = [
			frappe._dict(qty=0.7, warehouse="_Test Warehouse 1 - _TC"),
			frappe._dict(qty=1, warehouse="_Test Warehouse 2 - _TC"),
		]
		transfers = []
		for quantity in (0.1, 0.2, 0.4):
			item = {"item_code": "Raw Material Item 1", "quantity": quantity, "conversion_factor": 1}
			self.assertEqual(_transfer_from_locations(item, locations, transfers, quantity), 0)

		self.assertEqual(
			[(row["from_warehouse"], row["quantity"]) for row in transfers],
			[("_Test Warehouse 1 - _TC", quantity) for quantity in (0.1, 0.2, 0.4)],
		)

	def test_purchase_uom_falls_back_to_uom_conversion_factor(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		if not frappe.db.exists("UOM Conversion Factor", {"from_uom": "Kg", "to_uom": "Gram"}):
			frappe.get_doc(
				doctype="UOM Conversion Factor",
				category="Mass",
				from_uom="Kg",
				to_uom="Gram",
				value=1000,
			).insert()

		rm = make_item("Test RM Item Global CF", {"is_stock_item": 1, "stock_uom": "Gram"})
		rm.purchase_uom = "Kg"
		rm.save()
		self.assertFalse([row for row in rm.uoms if row.uom == "Kg"])

		bom_tree = {"Test FG Item Global CF": {rm.name: {}}}
		parent_bom = create_nested_bom(bom_tree, prefix="")

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=2000,
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=1,
			do_not_submit=1,
			warehouse="_Test Warehouse - _TC",
		)
		plan.for_warehouse = "_Test Warehouse - _TC"

		items = get_items_for_material_requests(
			plan.as_dict(), warehouses=[{"warehouse": "_Test Warehouse - _TC"}]
		)

		row = frappe._dict(next(item for item in items if item["item_code"] == rm.name))
		self.assertEqual(row.uom, "Kg")
		self.assertEqual(row.conversion_factor, 1000)
		self.assertEqual(row.quantity, 2)

	def test_variant_inherits_purchase_uom_conversion_factor_of_template(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		template = make_item(
			"TRMVCF",
			{
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"has_variants": 1,
				"attributes": [{"attribute": "Colour"}],
			},
		)
		if not [row for row in template.uoms if row.uom == "Box"]:
			template.purchase_uom = "Box"
			template.append("uoms", {"uom": "Box", "conversion_factor": 12})
			template.save()

		if not frappe.db.exists("Item", "TRMVCF-RED"):
			create_variant("TRMVCF", {"Colour": "Red"}).insert()

		variant = frappe.get_doc("Item", "TRMVCF-RED")
		variant.uoms = [row for row in variant.uoms if row.uom != "Box"]
		variant.purchase_uom = "Box"
		variant.save()

		bom_tree = {"Test FG Item Variant CF": {variant.name: {}}}
		parent_bom = create_nested_bom(bom_tree, prefix="")

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=24,
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=1,
			do_not_submit=1,
			warehouse="_Test Warehouse - _TC",
		)
		plan.for_warehouse = "_Test Warehouse - _TC"

		items = get_items_for_material_requests(
			plan.as_dict(), warehouses=[{"warehouse": "_Test Warehouse - _TC"}]
		)

		row = frappe._dict(next(item for item in items if item["item_code"] == variant.name))
		self.assertEqual(row.conversion_factor, 12)
		self.assertEqual(row.quantity, 2)

	def test_missing_purchase_uom_conversion_factor_throws(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		rm = make_item("Test RM Item Missing CF", {"is_stock_item": 1, "stock_uom": "Nos"})
		rm.purchase_uom = "Box"
		rm.save()

		bom_tree = {"Test FG Item Missing CF": {rm.name: {}}}
		parent_bom = create_nested_bom(bom_tree, prefix="")

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=10,
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=1,
			do_not_submit=1,
			warehouse="_Test Warehouse - _TC",
		)
		plan.for_warehouse = "_Test Warehouse - _TC"

		with self.assertRaises(frappe.ValidationError) as error:
			get_items_for_material_requests(
				plan.as_dict(), warehouses=[{"warehouse": "_Test Warehouse - _TC"}]
			)

		self.assertIn("UOM Conversion factor", str(error.exception))

	def test_mr_qty_for_complex_bom(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		def set_bom_qty(item_code, qtys):
			# assumes qtys is in same order as children
			bom = frappe.get_doc("BOM", {"item": item_code})
			for i, child in enumerate(bom.items):
				child.qty = qtys[i]
			bom.submit()
			return bom

		bom_tree = {
			"Test FG Complex": {
				"Test SubAssyL1-1": {  # x3
					"Test SubAssyL2-1": {  # x2
						"Test SAL2-1 Item1": {},  # x3
						"Test SAL2-1 Item2": {},  # x5
					},
					"Test SubAssyL2-2": {  # x7
						"Test SAL2-2 Item1": {},  # x2
						"Test SAL2-2 Item2": {},  # x13
					},
					"Test SAL1-1 Item1": {},  # x6
				},
				"Test SubAssyL1-2": {  # x5
					"Test SubAssyL2-3": {  # x1
						"Test SAL2-3 Item1": {},  # x4
						"Test SAL2-3 Item2": {},  # x11
					},
					"Test SAL1-2 Item1": {},  # x9
				},
				"Test FG Item1": {},  # x8
			}
		}
		test_qtys = {
			"Test SAL2-1 Item1": 18,
			"Test SAL2-1 Item2": 30,
			"Test SAL2-2 Item1": 42,
			"Test SAL2-2 Item2": 273,
			"Test SAL1-1 Item1": 18,
			"Test SAL2-3 Item1": 20,
			"Test SAL2-3 Item2": 55,
			"Test SAL1-2 Item1": 45,
			"Test FG Item1": 8,
		}

		create_nested_bom(bom_tree, prefix="", submit=False)
		# set quantities
		set_bom_qty("Test SubAssyL2-1", [3, 5])
		set_bom_qty("Test SubAssyL2-2", [2, 13])
		set_bom_qty("Test SubAssyL2-3", [4, 11])

		set_bom_qty("Test SubAssyL1-1", [2, 7, 6])
		set_bom_qty("Test SubAssyL1-2", [1, 9])

		parent_bom = set_bom_qty("Test FG Complex", [3, 5, 8])

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=3,
			do_not_submit=1,
			warehouse="_Test Warehouse - _TC",
		)

		stock_warehouse = create_warehouse("Stock Warehouse", company="_Test Company")
		plan.for_warehouse = stock_warehouse

		items = get_items_for_material_requests(plan.as_dict(), warehouses=[])

		for row in items:
			self.assertEqual(row["quantity"], test_qtys[row["item_code"]] * 3)

	def test_mr_qty_for_same_rm_with_different_sub_assemblies(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		bom_tree = {
			"Fininshed Goods2 For SUB Test": {
				"SubAssembly2 For SUB Test": {"ChildPart2 For SUB Test": {}},
				"SubAssembly3 For SUB Test": {"ChildPart2 For SUB Test": {}},
			}
		}

		parent_bom = create_nested_bom(bom_tree, prefix="")
		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=1,
			ignore_existing_ordered_qty=1,
			do_not_submit=1,
			skip_available_sub_assembly_item=1,
			sub_assembly_warehouse="_Test Warehouse - _TC",
			warehouse="_Test Warehouse - _TC",
		)

		plan.get_sub_assembly_items()
		plan.make_material_request()

		for row in plan.mr_items:
			if row.item_code == "ChildPart2 For SUB Test":
				self.assertEqual(row.quantity, 2)

	def test_reserve_sub_assembly_items(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		bom_tree = {
			"Fininshed Goods Bicycle": {
				"Frame Assembly": {"Frame": {}},
				"Chain Assembly": {"Chain": {}},
			}
		}
		parent_bom = create_nested_bom(bom_tree, prefix="")

		warehouse = "_Test Warehouse - _TC"
		company = "_Test Company"

		sub_assembly_warehouse = create_warehouse("SUB ASSEMBLY WH", company=company)

		for item_code in ["Frame", "Chain"]:
			make_stock_entry(item_code=item_code, target=warehouse, qty=2, basic_rate=100)

		before_qty = flt(
			frappe.db.get_value(
				"Bin",
				{"item_code": "Frame Assembly", "warehouse": sub_assembly_warehouse},
				"reserved_qty_for_production_plan",
			)
		)

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=2,
			ignore_existing_ordered_qty=1,
			skip_getting_mr_items=1,
			do_not_submit=1,
			skip_available_sub_assembly_item=1,
			warehouse=warehouse,
			sub_assembly_warehouse=sub_assembly_warehouse,
		)

		plan.get_sub_assembly_items()
		plan.submit()

		after_qty = flt(
			frappe.db.get_value(
				"Bin",
				{"item_code": "Frame Assembly", "warehouse": sub_assembly_warehouse},
				"reserved_qty_for_production_plan",
			)
		)

		self.assertEqual(after_qty, before_qty + 2)

		plan.make_work_order()
		work_orders = frappe.get_all(
			"Work Order",
			fields=["name", "production_item"],
			filters={"production_plan": plan.name},
			order_by="creation desc",
		)

		for d in work_orders:
			wo_doc = frappe.get_doc("Work Order", d.name)
			wo_doc.skip_transfer = 1
			wo_doc.from_wip_warehouse = 1

			wo_doc.wip_warehouse = (
				warehouse
				if d.production_item in ["Frame Assembly", "Chain Assembly"]
				else sub_assembly_warehouse
			)

			wo_doc.submit()

			if d.production_item == "Frame Assembly":
				self.assertEqual(wo_doc.fg_warehouse, sub_assembly_warehouse)
				se_doc = frappe.get_doc(make_se_from_wo(wo_doc.name, "Manufacture", 2))
				se_doc.submit()

		after_qty = flt(
			frappe.db.get_value(
				"Bin",
				{"item_code": "Frame Assembly", "warehouse": sub_assembly_warehouse},
				"reserved_qty_for_production_plan",
			)
		)

		self.assertEqual(after_qty, before_qty)

	def test_material_request_qty_purchase_and_material_transfer(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1"}).name
		bom_item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1", "purchase_uom": "Nos"}
		).name

		store_warehouse = create_warehouse("Store Warehouse", company="_Test Company")
		rm_warehouse = create_warehouse("RM Warehouse", company="_Test Company")

		make_stock_entry(
			item_code=bom_item,
			qty=60,
			target=store_warehouse,
			rate=99,
		)

		if not frappe.db.exists("UOM Conversion Detail", {"parent": bom_item, "uom": "Nos"}):
			doc = frappe.get_doc("Item", bom_item)
			doc.append("uoms", {"uom": "Nos", "conversion_factor": 10})
			doc.save()

		make_bom(item=fg_item, raw_materials=[bom_item], source_warehouse="_Test Warehouse - _TC")

		pln = create_production_plan(
			item_code=fg_item, planned_qty=10, stock_uom="_Test UOM 1", do_not_submit=1
		)

		pln.for_warehouse = rm_warehouse
		pln.ignore_existing_ordered_qty = 1
		items = get_items_for_material_requests(pln.as_dict(), warehouses=[{"warehouse": store_warehouse}])

		for row in items:
			self.assertEqual(row.get("quantity"), 10.0)
			self.assertEqual(row.get("material_request_type"), "Material Transfer")
			self.assertEqual(row.get("uom"), "_Test UOM 1")
			self.assertEqual(row.get("from_warehouse"), store_warehouse)
			self.assertEqual(row.get("conversion_factor"), 1.0)

		items = get_items_for_material_requests(pln.as_dict(), warehouses=[{"warehouse": pln.for_warehouse}])

		for row in items:
			self.assertEqual(row.get("quantity"), 1.0)
			self.assertEqual(row.get("material_request_type"), "Purchase")
			self.assertEqual(row.get("uom"), "Nos")
			self.assertEqual(row.get("conversion_factor"), 10.0)

	def test_remaining_purchase_qty_rounded_to_precision(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1"}).name
		bom_item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1", "purchase_uom": "Kg"}
		).name

		store_warehouse = create_warehouse("Store Warehouse", company="_Test Company")
		rm_warehouse = create_warehouse("RM Warehouse", company="_Test Company")

		make_stock_entry(item_code=bom_item, qty=4, target=store_warehouse, rate=100)

		if not frappe.db.exists("UOM Conversion Detail", {"parent": bom_item, "uom": "Kg"}):
			doc = frappe.get_doc("Item", bom_item)
			doc.append("uoms", {"uom": "Kg", "conversion_factor": 3})
			doc.save()

		make_bom(item=fg_item, raw_materials=[bom_item], source_warehouse="_Test Warehouse - _TC")

		pln = create_production_plan(
			item_code=fg_item, planned_qty=30, stock_uom="_Test UOM 1", do_not_submit=1
		)
		pln.for_warehouse = rm_warehouse
		pln.ignore_existing_ordered_qty = 1
		items = get_items_for_material_requests(pln.as_dict(), warehouses=[{"warehouse": store_warehouse}])

		rows_by_type = {row.get("material_request_type"): row for row in items}
		self.assertEqual(rows_by_type["Material Transfer"].get("quantity"), 4)

		precision = frappe.get_precision("Material Request Plan Item", "quantity")
		self.assertEqual(rows_by_type["Purchase"].get("quantity"), flt(26 / 3, precision))

	def test_unreserve_qty_on_closing_of_pp(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.stock.utils import get_or_make_bin

		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1"}).name
		rm_item = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1"}).name

		create_warehouse("Store Warehouse", company="_Test Company")
		rm_warehouse = create_warehouse("RM Warehouse", company="_Test Company")

		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse="_Test Warehouse - _TC")

		pln = create_production_plan(
			item_code=fg_item, planned_qty=10, stock_uom="_Test UOM 1", do_not_submit=1
		)

		pln.for_warehouse = rm_warehouse
		mr_items = get_items_for_material_requests(pln.as_dict())
		for d in mr_items:
			pln.append("mr_items", d)

		pln.save()
		pln.submit()

		bin_name = get_or_make_bin(rm_item, rm_warehouse)
		before_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))

		pln.reload()
		pln.set_status(close=True, update_bin=True)

		bin_name = get_or_make_bin(rm_item, rm_warehouse)
		after_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))
		self.assertAlmostEqual(after_qty, before_qty - 10)

		pln.reload()
		pln.set_status(close=False, update_bin=True)

		bin_name = get_or_make_bin(rm_item, rm_warehouse)
		after_qty = flt(frappe.db.get_value("Bin", bin_name, "reserved_qty_for_production_plan"))
		self.assertAlmostEqual(after_qty, before_qty)

	def test_min_order_qty_in_pp(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "min_order_qty": 1000}).name

		rm_warehouse = create_warehouse("RM Warehouse", company="_Test Company")

		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse="_Test Warehouse - _TC")

		pln = create_production_plan(item_code=fg_item, planned_qty=10, do_not_submit=1)

		pln.for_warehouse = rm_warehouse
		mr_items = get_items_for_material_requests(pln.as_dict())
		for d in mr_items:
			self.assertEqual(d.get("quantity"), 10.0)

		pln.consider_minimum_order_qty = 1
		mr_items = get_items_for_material_requests(pln.as_dict())
		for d in mr_items:
			self.assertEqual(d.get("quantity"), 1000.0)

		source_warehouse = create_warehouse("MOQ Source Warehouse", company="_Test Company")
		make_stock_entry(item_code=rm_item, qty=7, rate=100, target=source_warehouse)

		pln.ignore_existing_ordered_qty = 1
		mr_items = get_items_for_material_requests(
			pln.as_dict(), warehouses=[{"warehouse": source_warehouse}]
		)
		self.assertEqual(len(mr_items), 2)
		items_by_type = {d.get("material_request_type"): d for d in mr_items}
		self.assertEqual(items_by_type["Material Transfer"].get("quantity"), 7.0)
		self.assertEqual(items_by_type["Purchase"].get("quantity"), 1000.0)

	def test_min_order_qty_conversion_takes_grid_ceiling(self):
		from erpnext.manufacturing.doctype.production_plan.services.material_request import (
			_quantity_in_purchase_uom,
		)

		frappe.db.set_default("float_precision", "3")

		self.assertEqual(_quantity_in_purchase_uom(50000, 453.592292197, 50000), 110.232)
		self.assertEqual(_quantity_in_purchase_uom(2000, 0.453592, 2000), 4409.249)
		self.assertEqual(_quantity_in_purchase_uom(10, 0.5, 10), 20.0)
		self.assertEqual(_quantity_in_purchase_uom(50000, 453.592292197), 110.231)

	def test_min_order_qty_grid_ceiling_in_plan_items(self):
		frappe.db.set_default("float_precision", "3")

		conversion_factor = 453.592292197
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(
			properties={"is_stock_item": 1, "min_order_qty": 50000, "purchase_uom": "_Test UOM 1"},
			uoms=[{"uom": "_Test UOM 1", "conversion_factor": conversion_factor}],
		).name

		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse="_Test Warehouse - _TC")

		pln = create_production_plan(item_code=fg_item, planned_qty=1, do_not_submit=1)
		pln.consider_minimum_order_qty = 1
		mr_items = get_items_for_material_requests(pln.as_dict())

		row = mr_items[0]
		stock_uom = frappe.db.get_value("Item", rm_item, "stock_uom")
		self.assertEqual(
			(row.get("quantity"), row.get("uom"), row.get("conversion_factor")), (50000, stock_uom, 1)
		)
		self.assertGreaterEqual(row.get("quantity") * row.get("conversion_factor"), 50000)

	def test_min_order_qty_keeps_small_shortages_in_purchase_uom(self):
		frappe.db.set_default("float_precision", "3")
		conversion_factor = 10000
		rm_item = make_item(
			properties={"is_stock_item": 1, "min_order_qty": 50000, "purchase_uom": "_Test UOM 1"},
			uoms=[{"uom": "_Test UOM 1", "conversion_factor": conversion_factor}],
		).name
		pln = self._plan_with_shared_raw_material(rm_item, qty_per_order=1)
		pln.consider_minimum_order_qty = 1

		items = get_items_for_material_requests(pln.as_dict())
		self.assertEqual([row["quantity"] for row in items], [5, 0])
		self.assertEqual(sum(row["quantity"] * row["conversion_factor"] for row in items), 50000)

	def test_min_order_qty_grid_ceiling_from_other_locations(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		frappe.db.set_default("float_precision", "3")

		conversion_factor = 453.592292197
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(
			properties={"is_stock_item": 1, "min_order_qty": 50000, "purchase_uom": "_Test UOM 1"},
			uoms=[{"uom": "_Test UOM 1", "conversion_factor": conversion_factor}],
		).name

		rm_warehouse = create_warehouse("MOQ Ceiling RM Warehouse", company="_Test Company")
		source_warehouse = create_warehouse("MOQ Ceiling Source Warehouse", company="_Test Company")
		make_stock_entry(item_code=rm_item, qty=4, rate=100, target=source_warehouse)

		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse="_Test Warehouse - _TC")

		pln = create_production_plan(item_code=fg_item, planned_qty=10, do_not_submit=1)
		pln.for_warehouse = rm_warehouse
		pln.consider_minimum_order_qty = 1
		pln.ignore_existing_ordered_qty = 1
		mr_items = get_items_for_material_requests(
			pln.as_dict(), warehouses=[{"warehouse": source_warehouse}]
		)

		rows_by_type = {d.get("material_request_type"): d for d in mr_items}
		self.assertEqual(rows_by_type["Material Transfer"].get("quantity"), 4)
		purchase_row = rows_by_type["Purchase"]
		stock_uom = frappe.db.get_value("Item", rm_item, "stock_uom")
		self.assertEqual(
			(purchase_row.get("quantity"), purchase_row.get("uom"), purchase_row.get("conversion_factor")),
			(50000, stock_uom, 1),
		)

	def test_fg_item_quantity(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name

		other_fg_item = make_item(properties={"is_stock_item": 1}).name

		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse="_Test Warehouse - _TC")
		other_bom = make_bom(
			item=other_fg_item, raw_materials=[rm_item], source_warehouse="_Test Warehouse - _TC"
		)

		pln = create_production_plan(item_code=fg_item, planned_qty=10, do_not_submit=1)

		pln.append(
			"po_items",
			{
				"item_code": other_fg_item,
				"planned_qty": 20,
				"bom_no": other_bom.name,
				"warehouse": pln.po_items[0].warehouse,
				"planned_start_date": add_to_date(nowdate(), days=1),
			},
		)
		pln.submit()
		wo_qty = {}

		for row in pln.po_items:
			wo_qty[row.name] = row.planned_qty

		pln.make_work_order()

		work_orders = frappe.get_all(
			"Work Order",
			fields=["qty", "production_plan_item as name"],
			filters={"production_plan": pln.name},
		)
		self.assertEqual(len(work_orders), 2)

		for row in work_orders:
			self.assertEqual(row.qty, wo_qty[row.name])

	def test_parent_warehouse_for_sub_assembly_items(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		parent_warehouse = "_Test Warehouse Group - _TC"
		sub_warehouse = create_warehouse("Sub Warehouse", company="_Test Company")

		fg_item = make_item(properties={"is_stock_item": 1}).name
		sf_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name

		bom_tree = {fg_item: {sf_item: {rm_item: {}}}}
		create_nested_bom(bom_tree, prefix="")

		pln = create_production_plan(
			item_code=fg_item,
			planned_qty=10,
			warehouse="_Test Warehouse - _TC",
			sub_assembly_warehouse=parent_warehouse,
			skip_available_sub_assembly_item=1,
			do_not_submit=1,
			skip_getting_mr_items=1,
		)

		pln.get_sub_assembly_items()

		for row in pln.sub_assembly_items:
			self.assertFalse(row.fg_warehouse)
			self.assertEqual(row.production_item, sf_item)
			self.assertEqual(row.qty, 10.0)

		make_stock_entry(item_code=sf_item, qty=5, target=sub_warehouse, rate=100)

		pln.sub_assembly_items = []
		pln.get_sub_assembly_items()

		self.assertEqual(pln.sub_assembly_warehouse, parent_warehouse)
		for row in pln.sub_assembly_items:
			self.assertFalse(row.fg_warehouse)
			self.assertEqual(row.production_item, sf_item)
			self.assertEqual(row.qty, 5.0)

	def test_group_sub_assembly_warehouse_pools_child_stock(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.stock.utils import get_or_make_bin

		fg_item = make_item(properties={"is_stock_item": 1}).name
		sf_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		create_nested_bom({fg_item: {sf_item: {rm_item: {}}}}, prefix="")

		make_stock_entry(item_code=sf_item, qty=300, target=create_warehouse("Sub Assembly Pool A"), rate=100)
		short_bin = get_or_make_bin(sf_item, create_warehouse("Sub Assembly Pool B"))
		frappe.db.set_value("Bin", short_bin, "projected_qty", -100)

		pln = create_production_plan(
			item_code=fg_item,
			planned_qty=400,
			warehouse="_Test Warehouse - _TC",
			sub_assembly_warehouse="_Test Warehouse Group - _TC",
			skip_available_sub_assembly_item=1,
			do_not_submit=1,
			skip_getting_mr_items=1,
		)
		pln.get_sub_assembly_items()

		row = pln.sub_assembly_items[0]
		self.assertEqual(row.qty, 200)
		self.assertEqual(row.actual_qty, 300)
		self.assertEqual(row.projected_qty, 200)

	def test_pooled_sub_assembly_stock_consumed_once_across_branches(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		rm_item = make_item(properties={"is_stock_item": 1}).name
		shared_item = make_item(properties={"is_stock_item": 1}).name
		branch_a = make_item(properties={"is_stock_item": 1}).name
		branch_b = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=shared_item, raw_materials=[rm_item])
		make_bom(item=branch_a, raw_materials=[shared_item])
		make_bom(item=branch_b, raw_materials=[shared_item])
		make_bom(item=fg_item, raw_materials=[branch_a, branch_b])

		for warehouse, qty in (("Sub Assembly Pool A", 60), ("Sub Assembly Pool B", 90)):
			make_stock_entry(item_code=shared_item, qty=qty, target=create_warehouse(warehouse), rate=100)

		pln = create_production_plan(
			item_code=fg_item,
			planned_qty=100,
			warehouse="_Test Warehouse - _TC",
			sub_assembly_warehouse="_Test Warehouse Group - _TC",
			skip_available_sub_assembly_item=1,
			do_not_submit=1,
			skip_getting_mr_items=1,
		)
		pln.get_sub_assembly_items()

		shared_rows = [row for row in pln.sub_assembly_items if row.production_item == shared_item]
		self.assertEqual([row.qty for row in shared_rows], [0, 50])

	def test_remaining_sub_assembly_stock_consumed_across_finished_goods(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		shared_item = make_item(properties={"is_stock_item": 1}).name
		fg_a = make_item(properties={"is_stock_item": 1}).name
		fg_b = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=shared_item, raw_materials=[rm_item])
		make_bom(item=fg_a, raw_materials=[shared_item])
		make_bom(item=fg_b, raw_materials=[shared_item])
		make_stock_entry(item_code=shared_item, qty=6, target="_Test Warehouse - _TC", rate=100)

		pln = create_production_plan(
			item_code=fg_a,
			planned_qty=5,
			warehouse="_Test Warehouse - _TC",
			sub_assembly_warehouse="_Test Warehouse - _TC",
			skip_available_sub_assembly_item=1,
			do_not_save=1,
			skip_getting_mr_items=1,
		)
		pln.append(
			"po_items",
			{
				"item_code": fg_b,
				"bom_no": frappe.db.get_value("Item", fg_b, "default_bom"),
				"planned_qty": 10,
				"stock_uom": "Nos",
				"warehouse": "_Test Warehouse - _TC",
			},
		)
		pln.get_sub_assembly_items()

		self.assertEqual([row.qty for row in pln.sub_assembly_items], [0, 9])

	def test_calculation_of_sub_assembly_items(self):
		make_item("Sub Assembly Item ", properties={"is_stock_item": 1})
		make_item("Sub Assembly Item 2", properties={"is_stock_item": 1})
		make_item("RM Item 1", properties={"is_stock_item": 1})
		make_item("RM Item 2", properties={"is_stock_item": 1})
		make_item("_Test FG Item 3", properties={"is_stock_item": 1})
		make_item("_Test FG Item 4", properties={"is_stock_item": 1})
		make_bom(item="Sub Assembly Item", raw_materials=["RM Item 1", "RM Item 2"])
		make_bom(item="Sub Assembly Item 2", raw_materials=["RM Item 2"])
		make_bom(item="_Test FG Item", raw_materials=["Sub Assembly Item", "RM Item 1"])
		make_bom(item="_Test FG Item 2", raw_materials=["Sub Assembly Item"])
		make_bom(item="_Test FG Item 3", raw_materials=["RM Item 1"])
		make_bom(item="_Test FG Item 4", raw_materials=["Sub Assembly Item 2"])

		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		make_stock_entry(
			item_code="Sub Assembly Item",
			qty=80,
			purpose="Material Receipt",
			to_warehouse="_Test Warehouse - _TC",
		)
		make_stock_entry(
			item_code="RM Item 1", qty=90, purpose="Material Receipt", to_warehouse="_Test Warehouse - _TC"
		)

		plan = create_production_plan(
			skip_available_sub_assembly_item=1,
			sub_assembly_warehouse="_Test Warehouse - _TC",
			warehouse="_Test Warehouse - _TC",
			item_code="_Test FG Item",
			skip_getting_mr_items=1,
			planned_qty=100,
			do_not_save=1,
		)
		plan.get_items_from = ""
		plan.append(
			"po_items",
			{
				"use_multi_level_bom": 1,
				"item_code": "_Test FG Item 2",
				"bom_no": frappe.db.get_value("Item", "_Test FG Item 2", "default_bom"),
				"planned_qty": 50,
				"planned_start_date": now_datetime(),
				"stock_uom": "Nos",
				"warehouse": "_Test Warehouse - _TC",
			},
		)
		# Assembly item with similar RM item
		plan.append(
			"po_items",
			{
				"use_multi_level_bom": 1,
				"item_code": "_Test FG Item 3",
				"bom_no": frappe.db.get_value("Item", "_Test FG Item 3", "default_bom"),
				"planned_qty": 10,
				"planned_start_date": now_datetime(),
				"stock_uom": "Nos",
				"warehouse": "_Test Warehouse - _TC",
			},
		)
		# Sub-assembly item with similar RM item
		plan.append(
			"po_items",
			{
				"use_multi_level_bom": 1,
				"item_code": "_Test FG Item 4",
				"bom_no": frappe.db.get_value("Item", "_Test FG Item 4", "default_bom"),
				"planned_qty": 10,
				"planned_start_date": now_datetime(),
				"stock_uom": "Nos",
				"warehouse": "_Test Warehouse - _TC",
			},
		)
		plan.save()
		plan.ignore_existing_ordered_qty = 1

		plan.get_sub_assembly_items()

		self.assertEqual(plan.sub_assembly_items[0].qty, 20)  # Sub Assembly For FG 1
		self.assertEqual(plan.sub_assembly_items[1].qty, 50)  # Sub Assembly For FG 2
		self.assertEqual(plan.sub_assembly_items[2].qty, 10)  # Sub Assembly For FG 4

		from erpnext.manufacturing.doctype.production_plan.production_plan import (
			get_items_for_material_requests,
		)

		mr_items = get_items_for_material_requests(plan.as_dict())

		from collections import defaultdict

		mr_items_dict = defaultdict(float)
		for item in mr_items:
			mr_items_dict[item.get("item_code")] += item.get("quantity")

		# RM Item 1 (FG1 (100 + 100) + FG2 (50) + FG3 (10) - 90 in stock - 80 sub assembly stock)
		self.assertEqual(mr_items_dict["RM Item 1"], 90)

		# RM Item 2 (FG1 (100) + FG2 (50) + FG4 (10) - 80 sub assembly stock)
		self.assertEqual(mr_items_dict["RM Item 2"], 80)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_closing_a_plan_releases_its_untouched_reservations(self):
		plan = self.make_plan_with_reserved_raw_material()
		self.assertTrue(
			frappe.db.exists("Stock Reservation Entry", {"voucher_no": plan.name, "docstatus": 1})
		)
		frappe.is_whitelisted(type(plan).set_status)

		user = "plan-closing-manufacturing-user@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": user,
					"first_name": "Plan Closing",
					"send_welcome_email": 0,
					"roles": [{"role": "Manufacturing User"}],
				}
			).insert(ignore_permissions=True)
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(user)
		frappe.get_doc("Production Plan", plan.name).set_status(close=True)

		self.assertFalse(
			frappe.db.exists("Stock Reservation Entry", {"voucher_no": plan.name, "docstatus": 1})
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reserve_and_unreserve_stock_accept_dict_doc(self):
		from erpnext.manufacturing.doctype.production_plan.production_plan import (
			cancel_stock_reservation_entries,
			make_stock_reservation_entries,
		)

		plan = self.make_plan_with_reserved_raw_material()
		filters = {"voucher_no": plan.name, "docstatus": 1}
		sre_list = frappe.get_all("Stock Reservation Entry", filters=filters, pluck="name")
		self.assertTrue(sre_list)

		# The dialogs send the form's doc as a dict.
		cancel_stock_reservation_entries(doc=plan.as_dict(), sre_list=sre_list)
		self.assertFalse(frappe.db.exists("Stock Reservation Entry", filters))

		make_stock_reservation_entries(doc=plan.as_dict(), table_name="mr_items")
		self.assertTrue(frappe.db.exists("Stock Reservation Entry", filters))

	def make_plan_with_reserved_raw_material(self):
		from erpnext.manufacturing.doctype.production_plan.production_plan import (
			get_items_for_material_requests,
		)

		warehouse = "_Test Warehouse - _TC"
		raw_material = make_item(properties={"is_stock_item": 1}).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=finished_good, raw_materials=[raw_material], rm_qty=1)
		make_stock_entry(item_code=raw_material, target=warehouse, qty=5, basic_rate=100)

		plan = create_production_plan(
			item_code=finished_good,
			planned_qty=5,
			ignore_existing_ordered_qty=1,
			do_not_submit=1,
			warehouse=warehouse,
			for_warehouse=warehouse,
			reserve_stock=1,
		)
		plan.set("mr_items", [])
		for row in get_items_for_material_requests(plan.as_dict()):
			plan.append("mr_items", row)
		plan.submit()
		return plan

	def test_only_submitted_plan_can_be_closed_or_reopened(self):
		finished_good = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=finished_good, raw_materials=[make_item(properties={"is_stock_item": 1}).name])

		draft_plan = create_production_plan(
			item_code=finished_good, planned_qty=3, skip_getting_mr_items=1, do_not_submit=1
		)
		self.assertRaises(frappe.ValidationError, draft_plan.set_status, close=True)
		self.assertEqual(frappe.db.get_value("Production Plan", draft_plan.name, "status"), "Draft")

		draft_plan.docstatus = 1
		self.assertRaises(frappe.ValidationError, draft_plan.set_status, close=True)
		self.assertEqual(frappe.db.get_value("Production Plan", draft_plan.name, "status"), "Draft")

		cancelled_plan = create_production_plan(
			item_code=finished_good, planned_qty=3, skip_getting_mr_items=1
		)
		cancelled_plan.cancel()
		self.assertRaises(frappe.ValidationError, cancelled_plan.set_status, close=True)
		self.assertRaises(frappe.ValidationError, cancelled_plan.set_status, close=False)
		self.assertEqual(frappe.db.get_value("Production Plan", cancelled_plan.name, "status"), "Cancelled")

	def test_submitted_plan_can_be_closed_and_reopened(self):
		finished_good = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=finished_good, raw_materials=[make_item(properties={"is_stock_item": 1}).name])
		plan = create_production_plan(item_code=finished_good, planned_qty=3, skip_getting_mr_items=1)

		plan.set_status(close=True, update_bin=True)
		self.assertEqual(frappe.db.get_value("Production Plan", plan.name, "status"), "Closed")

		plan.reload()
		plan.set_status(close=False, update_bin=True)
		self.assertEqual(frappe.db.get_value("Production Plan", plan.name, "status"), "Submitted")

		plan.docstatus = 2
		plan.set_status(close=False, update_bin=True)
		self.assertEqual(frappe.db.get_value("Production Plan", plan.name, "status"), "Submitted")
		self.assertEqual(frappe.db.get_value("Production Plan", plan.name, "docstatus"), 1)

	def test_stock_reservation_against_production_plan(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.stock.doctype.material_request.mapper import make_purchase_order

		frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 1)

		bom_tree = {
			"Finished Good For SR": {
				"Sub Assembly For SR 1": {"Raw Material For SR 1": {}},
				"Sub Assembly For SR 2": {"Raw Material For SR 2": {}},
				"Sub Assembly For SR 3": {"Raw Material For SR 3": {}},
			}
		}
		parent_bom = create_nested_bom(bom_tree, prefix="")

		warehouse = "_Test Warehouse - _TC"

		for item_code in [
			"Sub Assembly For SR 1",
			"Sub Assembly For SR 2",
			"Sub Assembly For SR 3",
			"Raw Material For SR 1",
			"Raw Material For SR 2",
			"Raw Material For SR 3",
		]:
			make_stock_entry(item_code=item_code, target=warehouse, qty=5, basic_rate=100)

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=15,
			skip_available_sub_assembly_item=1,
			ignore_existing_ordered_qty=1,
			do_not_submit=1,
			warehouse=warehouse,
			sub_assembly_warehouse=warehouse,
			for_warehouse=warehouse,
			reserve_stock=1,
		)

		plan.get_sub_assembly_items()
		plan.set("mr_items", [])
		mr_items = get_items_for_material_requests(plan.as_dict())
		for d in mr_items:
			plan.append("mr_items", d)

		plan.save()

		self.assertEqual(len(plan.sub_assembly_items), 3)
		for row in plan.sub_assembly_items:
			self.assertEqual(row.required_qty, 15.0)
			self.assertEqual(row.qty, 10.0)

		self.assertEqual(len(plan.mr_items), 3)
		for row in plan.mr_items:
			self.assertEqual(row.required_bom_qty, 10.0)
			self.assertEqual(row.quantity, 5.0)

		plan.submit()

		sre = StockReservation(plan)
		reserved_entries = sre.get_reserved_entries("Production Plan", plan.name)
		self.assertEqual(len(reserved_entries), 6)

		for row in reserved_entries:
			self.assertEqual(row.reserved_qty, 5.0)

		plan.submit_material_request = 1
		plan.make_material_request()
		plan.make_work_order()

		material_requests = frappe.get_all(
			"Material Request", filters={"production_plan": plan.name}, pluck="name"
		)

		self.assertGreater(len(material_requests), 0)
		for mr_name in list(set(material_requests)):
			po = make_purchase_order(mr_name)
			po.supplier = "_Test Supplier"
			po.submit()

			pr = make_purchase_receipt(po.name)
			pr.submit()

		sre = StockReservation(plan)
		reserved_entries = sre.get_reserved_entries("Production Plan", plan.name)
		self.assertEqual(len(reserved_entries), 9)

		work_orders = frappe.get_all("Work Order", filters={"production_plan": plan.name}, pluck="name")
		for wo_name in list(set(work_orders)):
			wo_doc = frappe.get_doc("Work Order", wo_name)
			self.assertEqual(wo_doc.reserve_stock, 1)

			wo_doc.source_warehouse = warehouse
			wo_doc.wip_warehouse = warehouse
			wo_doc.fg_warehouse = warehouse
			wo_doc.submit()

			sre = StockReservation(wo_doc)
			reserved_entries = sre.get_reserved_entries("Work Order", wo_doc.name)
			if wo_doc.production_item == "Finished Good For SR":
				self.assertEqual(len(reserved_entries), 3)
			else:
				# For raw materials 2 stock reservation entries
				# 5 qty was present already in stock and 5 added from new PO
				self.assertEqual(len(reserved_entries), 1)

		sre = StockReservation(plan)
		reserved_entries = sre.get_reserved_entries("Production Plan", plan.name)
		self.assertEqual(len(reserved_entries), 0)
		frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 0)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	@ERPNextTestSuite.change_settings("Buying Settings", {"over_order_allowance": 200})
	def test_purchase_receipt_reserves_only_the_plan_shortfall(self):
		self.assert_receipt_reserves_only_the_plan_shortfall("RM For SR Shortfall")

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	@ERPNextTestSuite.change_settings("Buying Settings", {"over_order_allowance": 200})
	def test_purchase_receipt_reserves_only_the_plan_shortfall_of_batches(self):
		make_item(
			"Batch RM For SR Shortfall",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BRMSRS-.#####"},
		)
		self.assert_receipt_reserves_only_the_plan_shortfall("Batch RM For SR Shortfall")

	def assert_receipt_reserves_only_the_plan_shortfall(self, rm_item):
		plan = self.make_plan_short_of_stock(rm_item)
		self.receive_for_plan(plan, 15)

		reserved_entries = StockReservation(plan).get_reserved_entries("Production Plan", plan.name)
		reserved_qty = {row.name: row.reserved_qty for row in reserved_entries}
		self.assertEqual(sum(reserved_qty.values()), 10)
		self.assertEqual(
			frappe.db.get_value("Material Request Plan Item", plan.mr_items[0].name, "stock_reserved_qty"), 10
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_receipt_hands_reserved_stock_to_submitted_work_orders(self):
		plan = self.make_plan_short_of_stock("RM For SR Work Order Hand Off")
		plan.make_work_order()
		work_order = frappe.get_doc("Work Order", {"production_plan": plan.name})
		work_order.source_warehouse = work_order.wip_warehouse = "_Test Warehouse - _TC"
		work_order.fg_warehouse = "_Test Warehouse - _TC"
		work_order.submit()

		self.receive_for_plan(plan, 6)

		reserved_entries = StockReservation(work_order).get_reserved_entries("Work Order", work_order.name)
		self.assertEqual(sum({row.name: row.reserved_qty for row in reserved_entries}.values()), 10)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_receipt_skips_closed_work_orders(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order

		plan = self.make_plan_short_of_stock("RM For SR Closed Work Order")
		work_order = self.submit_plan_work_order(plan)
		close_work_order(work_order.name, "Closed")

		self.receive_for_plan(plan, 6)

		self.assertFalse(StockReservation(work_order).get_reserved_entries("Work Order", work_order.name))

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_receipt_hand_off_updates_work_order_status(self):
		plan = self.make_plan_short_of_stock("RM For SR Work Order Status")
		work_order = self.submit_plan_work_order(plan)

		self.receive_for_plan(plan, 6)

		self.assertEqual(frappe.db.get_value("Work Order", work_order.name, "status"), "Stock Reserved")

	def submit_plan_work_order(self, plan):
		plan.make_work_order()
		work_order = frappe.get_doc("Work Order", {"production_plan": plan.name})
		work_order.source_warehouse = work_order.wip_warehouse = "_Test Warehouse - _TC"
		work_order.fg_warehouse = "_Test Warehouse - _TC"
		work_order.submit()
		return work_order

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_hand_off_releases_the_plan_row(self):
		plan = self.make_plan_short_of_stock("RM For SR Hand Off Release")
		self.receive_for_plan(plan, 6)
		self.submit_plan_work_order(plan)

		self.assertEqual(
			frappe.db.get_value("Material Request Plan Item", plan.mr_items[0].name, "stock_reserved_qty"), 0
		)
		self.assertEqual(
			set(
				frappe.get_all(
					"Stock Reservation Entry",
					filters={"voucher_type": "Production Plan", "voucher_no": plan.name, "docstatus": 1},
					pluck="status",
				)
			),
			{"Closed"},
		)

	def make_plan_short_of_stock(self, rm_item):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		parent_bom = create_nested_bom({f"FG For {rm_item}": {rm_item: {}}}, prefix="")
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=rm_item, target=warehouse, qty=4, basic_rate=100)

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=10,
			ignore_existing_ordered_qty=1,
			do_not_submit=1,
			warehouse=warehouse,
			for_warehouse=warehouse,
			reserve_stock=1,
		)
		plan.set("mr_items", [])
		for d in get_items_for_material_requests(plan.as_dict()):
			plan.append("mr_items", d)
		plan.save()
		plan.submit()

		plan.submit_material_request = 1
		plan.make_material_request()
		return plan

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_purchase_invoice_with_update_stock_reserves_for_the_plan(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_invoice

		plan = self.make_plan_short_of_stock("RM For SR Purchase Invoice")
		invoice = make_purchase_invoice(self.order_for_plan(plan, 6).name)
		invoice.update_stock = 1
		invoice.submit()
		self.assertEqual(self.get_plan_reserved_qty(plan), 10)

		invoice.cancel()
		self.assertEqual(self.get_plan_reserved_qty(plan), 4)

	@ERPNextTestSuite.change_settings("Stock Settings", MIXED_RESERVATION_SETTINGS)
	def test_work_order_transfers_use_qty_and_batch_reservations_of_a_plan(self):
		work_order = self.make_work_order_with_mixed_reservations("Batch RM For SR Mixed Hand Off")

		for qty, transferred_qty in (
			(6, {"Serial and Batch": 6, "Qty": 0}),
			(4, {"Serial and Batch": 6, "Qty": 4}),
		):
			self.transfer_for_manufacture(work_order, qty)
			self.assertEqual(self.get_transferred_qty_by_mode(work_order), transferred_qty)

	@ERPNextTestSuite.change_settings("Stock Settings", MIXED_RESERVATION_SETTINGS)
	def test_transfer_of_a_batch_outside_the_batch_reservation_uses_the_qty_reservation(self):
		work_order = self.make_work_order_with_mixed_reservations("Batch RM For SR Qty Batch Transfer")
		first_batch = frappe.db.get_value(
			"Batch", {"item": work_order.required_items[0].item_code}, "name", order_by="creation asc"
		)

		self.transfer_for_manufacture(work_order, 4, first_batch)
		self.assertEqual(self.get_transferred_qty_by_mode(work_order), {"Serial and Batch": 0, "Qty": 4})

	def make_work_order_with_mixed_reservations(self, rm_item):
		make_item(
			rm_item, {"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BRMSRMH-.#####"}
		)
		plan = self.make_plan_short_of_stock(rm_item)
		self.receive_for_plan(plan, 6)
		return submit_work_order_from_plan(plan, 10, "_Test Warehouse - _TC")

	def transfer_for_manufacture(self, work_order, qty, batch_no=None):
		stock_entry = frappe.get_doc(
			make_se_from_wo(work_order.name, "Material Transfer for Manufacture", qty)
		)
		if batch_no:
			stock_entry.items[0].update({"batch_no": batch_no, "use_serial_batch_fields": 1})
		stock_entry.submit()

	def get_transferred_qty_by_mode(self, work_order):
		return dict(
			frappe.get_all(
				"Stock Reservation Entry",
				filters={"voucher_no": work_order.name, "warehouse": "_Test Warehouse - _TC", "docstatus": 1},
				fields=["reservation_based_on", "transferred_qty"],
				as_list=True,
			)
		)

	def get_plan_reserved_qty(self, plan):
		return sum(
			frappe.get_all(
				"Stock Reservation Entry",
				filters={"voucher_type": "Production Plan", "voucher_no": plan.name, "docstatus": 1},
				pluck="reserved_qty",
			)
		)

	def receive_for_plan(self, plan, qty):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt

		make_purchase_receipt(self.order_for_plan(plan, qty).name).submit()

	def order_for_plan(self, plan, qty):
		from erpnext.stock.doctype.material_request.mapper import make_purchase_order

		mr_name = frappe.db.get_value("Material Request", {"production_plan": plan.name})
		po = make_purchase_order(mr_name)
		po.supplier = "_Test Supplier"
		po.items[0].qty = qty
		po.submit()
		return po

	def test_no_stock_reservation_via_purchase_receipt_when_reserve_stock_disabled(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.stock.doctype.material_request.mapper import make_purchase_order

		frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 1)
		frappe.db.set_single_value("Stock Settings", "auto_reserve_stock", 0)

		bom_tree = {"FG For SR No Auto Reserve": {"RM For SR No Auto Reserve": {}}}
		parent_bom = create_nested_bom(bom_tree, prefix="")

		warehouse = "_Test Warehouse - _TC"

		# reserve_stock is deliberately left unset (defaults to 0): this is what happens when
		# "Auto Reserve Stock" is off and nobody ticks "Reserve Stock" on the Production Plan by hand.
		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=5,
			ignore_existing_ordered_qty=1,
			do_not_submit=1,
			warehouse=warehouse,
			for_warehouse=warehouse,
		)
		plan.get_sub_assembly_items()
		plan.set("mr_items", [])
		for d in get_items_for_material_requests(plan.as_dict()):
			plan.append("mr_items", d)
		plan.save()

		self.assertEqual(plan.reserve_stock, 0)
		plan.submit()

		plan.submit_material_request = 1
		plan.make_material_request()

		material_requests = frappe.get_all(
			"Material Request", filters={"production_plan": plan.name}, pluck="name"
		)
		self.assertGreater(len(material_requests), 0)

		for mr_name in list(set(material_requests)):
			po = make_purchase_order(mr_name)
			po.supplier = "_Test Supplier"
			po.submit()

			pr = make_purchase_receipt(po.name)
			pr.submit()

		sre = StockReservation(plan)
		reserved_entries = sre.get_reserved_entries("Production Plan", plan.name)
		self.assertEqual(len(reserved_entries), 0)

		frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 0)

	def test_stock_reservation_ignores_production_plans_with_reserve_stock_off_on_shared_purchase_order(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 1)
		frappe.db.set_single_value("Stock Settings", "auto_reserve_stock", 0)

		warehouse = "_Test Warehouse - _TC"

		bom_reserve = create_nested_bom({"FG SR Mixed Reserve": {"RM SR Mixed Reserve": {}}}, prefix="")
		bom_skip = create_nested_bom({"FG SR Mixed Skip": {"RM SR Mixed Skip": {}}}, prefix="")

		def make_submitted_plan(item_code, reserve_stock):
			plan = create_production_plan(
				item_code=item_code,
				planned_qty=5,
				ignore_existing_ordered_qty=1,
				do_not_submit=1,
				warehouse=warehouse,
				for_warehouse=warehouse,
				reserve_stock=reserve_stock,
			)
			plan.get_sub_assembly_items()
			plan.set("mr_items", [])
			for d in get_items_for_material_requests(plan.as_dict()):
				plan.append("mr_items", d)
			plan.save()
			plan.submit()
			plan.submit_material_request = 1
			plan.make_material_request()
			return plan

		plan_reserve = make_submitted_plan(bom_reserve.item, reserve_stock=1)
		plan_skip = make_submitted_plan(bom_skip.item, reserve_stock=0)

		self.assertEqual(plan_reserve.reserve_stock, 1)
		self.assertEqual(plan_skip.reserve_stock, 0)

		mr_reserve = frappe.get_all(
			"Material Request", filters={"production_plan": plan_reserve.name}, pluck="name"
		)[0]
		mr_skip = frappe.get_all(
			"Material Request", filters={"production_plan": plan_skip.name}, pluck="name"
		)[0]

		# One Purchase Order pulling rows from both Material Requests, so the Purchase Receipt made
		# from it has both a reservable and a non-reservable Production Plan reference in `doc.items`.
		po = frappe.new_doc("Purchase Order")
		po.supplier = "_Test Supplier"
		po.company = plan_reserve.company
		po.schedule_date = nowdate()

		for mr_name in (mr_reserve, mr_skip):
			mr = frappe.get_doc("Material Request", mr_name)
			for item in mr.items:
				po.append(
					"items",
					{
						"item_code": item.item_code,
						"qty": item.qty,
						"rate": 100,
						"schedule_date": nowdate(),
						"warehouse": warehouse,
						"material_request": mr.name,
						"material_request_item": item.name,
					},
				)

		po.submit()

		pr = make_purchase_receipt(po.name)
		pr.submit()

		reserved_for_plan_reserve = StockReservation(plan_reserve).get_reserved_entries(
			"Production Plan", plan_reserve.name
		)
		reserved_for_plan_skip = StockReservation(plan_skip).get_reserved_entries(
			"Production Plan", plan_skip.name
		)

		self.assertGreater(len(reserved_for_plan_reserve), 0)
		self.assertEqual(len(reserved_for_plan_skip), 0)

		frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 0)

	def test_stock_reservation_restored_on_work_order_cancel(self):
		# Spec #5 (cancellation path): when a Work Order created from a Production Plan is cancelled,
		# the reservation that was transferred PP -> WO must flow back to the still-open Production
		# Plan, not silently vanish.
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 1)
		try:
			bom_tree = {
				"FG For SR Cancel": {"Sub Assembly For SR Cancel 1": {"Raw Material For SR Cancel 1": {}}}
			}
			parent_bom = create_nested_bom(bom_tree, prefix="")
			warehouse = "_Test Warehouse - _TC"

			# Plenty of stock so the Production Plan reserves everything directly on submit.
			for item_code in ["Sub Assembly For SR Cancel 1", "Raw Material For SR Cancel 1"]:
				make_stock_entry(item_code=item_code, target=warehouse, qty=20, basic_rate=100)

			plan = create_production_plan(
				item_code=parent_bom.item,
				planned_qty=10,
				skip_available_sub_assembly_item=1,
				ignore_existing_ordered_qty=1,
				do_not_submit=1,
				warehouse=warehouse,
				sub_assembly_warehouse=warehouse,
				for_warehouse=warehouse,
				reserve_stock=1,
			)
			plan.get_sub_assembly_items()
			plan.set("mr_items", [])
			for d in get_items_for_material_requests(plan.as_dict()):
				plan.append("mr_items", d)
			plan.save()
			plan.submit()

			def pp_reserved():
				return sum(
					r.reserved_qty
					for r in StockReservation(plan).get_reserved_entries("Production Plan", plan.name)
				)

			reserved_before = pp_reserved()
			self.assertGreater(reserved_before, 0, "Production Plan should reserve stock on submit")

			plan.make_work_order()
			work_orders = frappe.get_all("Work Order", filters={"production_plan": plan.name}, pluck="name")
			work_orders = list(set(work_orders))
			for wo_name in work_orders:
				wo_doc = frappe.get_doc("Work Order", wo_name)
				wo_doc.source_warehouse = warehouse
				wo_doc.wip_warehouse = warehouse
				wo_doc.fg_warehouse = warehouse
				wo_doc.submit()

			# After all Work Orders are submitted the reservation has fully transferred off the plan.
			self.assertEqual(pp_reserved(), 0, "Reservation should transfer PP -> WO on submit")

			# Cancelling the Work Orders must return the reservation to the Production Plan.
			for wo_name in work_orders:
				frappe.get_doc("Work Order", wo_name).cancel()

			self.assertEqual(
				pp_reserved(), reserved_before, "Cancelling the Work Order must restore the PP reservation"
			)
		finally:
			frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 0)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_stock_reservation_of_serial_nos_against_production_plan(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.stock.doctype.material_request.mapper import make_purchase_order

		bom_tree = {
			"Finished Good For SR": {
				"SN Sub Assembly For SR 1": {"SN Raw Material For SR 1": {}},
				"SN Sub Assembly For SR 2": {"SN Raw Material For SR 2": {}},
				"SN Sub Assembly For SR 3": {"SN Raw Material For SR 3": {}},
			}
		}
		parent_bom = create_nested_bom(bom_tree, prefix="")

		warehouse = "_Test Warehouse - _TC"
		item_codes = [
			"SN Sub Assembly For SR 1",
			"SN Sub Assembly For SR 2",
			"SN Sub Assembly For SR 3",
			"SN Raw Material For SR 1",
			"SN Raw Material For SR 2",
			"SN Raw Material For SR 3",
		]

		for item_code in item_codes:
			doc = frappe.get_doc("Item", item_code)
			doc.has_serial_no = 1
			doc.serial_no_series = f"SNN-{item_code}.-.#####"
			doc.save()

		receive_items_for_reservation(item_codes, warehouse)

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=15,
			skip_available_sub_assembly_item=1,
			ignore_existing_ordered_qty=1,
			do_not_submit=1,
			warehouse=warehouse,
			sub_assembly_warehouse=warehouse,
			for_warehouse=warehouse,
			reserve_stock=1,
		)

		plan.get_sub_assembly_items()
		plan.set("mr_items", [])
		mr_items = get_items_for_material_requests(plan.as_dict())
		for d in mr_items:
			plan.append("mr_items", d)

		plan.save()

		self.assertEqual(len(plan.sub_assembly_items), 3)
		for row in plan.sub_assembly_items:
			self.assertEqual(row.required_qty, 15.0)
			self.assertEqual(row.qty, 10.0)

		self.assertEqual(len(plan.mr_items), 3)
		for row in plan.mr_items:
			self.assertEqual(row.required_bom_qty, 10.0)
			self.assertEqual(row.quantity, 5.0)

		plan.submit()

		sre = StockReservation(plan)
		reserved_entries = sre.get_reserved_entries("Production Plan", plan.name)
		self.assertEqual(len(reserved_entries), 30)

		for row in reserved_entries:
			self.assertEqual(row.reserved_qty, 5.0)

		plan.submit_material_request = 1
		plan.make_material_request()
		plan.make_work_order()

		material_requests = frappe.get_all(
			"Material Request", filters={"production_plan": plan.name}, pluck="name"
		)

		additional_serial_nos = []
		for row in receive_items_for_reservation(item_codes, warehouse).items:
			additional_serial_nos.extend(get_serial_nos_from_bundle(row.serial_and_batch_bundle))

		self.assertTrue(additional_serial_nos)

		self.assertGreater(len(material_requests), 0)
		for mr_name in list(set(material_requests)):
			po = make_purchase_order(mr_name)
			po.supplier = "_Test Supplier"
			po.submit()

			pr = make_purchase_receipt(po.name)
			pr.submit()

		sre = StockReservation(plan)
		reserved_entries = sre.get_reserved_entries("Production Plan", plan.name)
		self.assertEqual(len(reserved_entries), 45)
		serial_nos_res_for_pp = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": ("in", [x.name for x in reserved_entries]), "docstatus": 1},
			pluck="serial_no",
		)

		work_orders = frappe.get_all("Work Order", filters={"production_plan": plan.name}, pluck="name")
		for wo_name in list(set(work_orders)):
			wo_doc = frappe.get_doc("Work Order", wo_name)
			self.assertEqual(wo_doc.reserve_stock, 1)

			wo_doc.source_warehouse = warehouse
			wo_doc.wip_warehouse = warehouse
			wo_doc.fg_warehouse = warehouse
			wo_doc.submit()

			sre = StockReservation(wo_doc)
			reserved_entries = sre.get_reserved_entries("Work Order", wo_doc.name)
			serial_nos_res_for_wo = frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": ("in", [x.name for x in reserved_entries]), "docstatus": 1},
				pluck="serial_no",
			)

			for serial_no in serial_nos_res_for_wo:
				self.assertIn(serial_no, serial_nos_res_for_pp)
				self.assertNotIn(serial_no, additional_serial_nos)

			if wo_doc.production_item == "Finished Good For SR":
				self.assertEqual(len(reserved_entries), 15)
			else:
				# For raw materials 2 stock reservation entries
				# 5 qty was present already in stock and 5 added from new PO
				self.assertEqual(len(reserved_entries), 10)

		sre = StockReservation(plan)
		reserved_entries = sre.get_reserved_entries("Production Plan", plan.name)
		self.assertEqual(len(reserved_entries), 0)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_stock_reservation_of_batch_nos_against_production_plan(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom
		from erpnext.stock.doctype.material_request.mapper import make_purchase_order

		bom_tree = {
			"Finished Good For SR": {
				"Batch Sub Assembly For SR 1": {"Batch Raw Material For SR 1": {}},
				"Batch Sub Assembly For SR 2": {"Batch Raw Material For SR 2": {}},
				"Batch Sub Assembly For SR 3": {"Batch Raw Material For SR 3": {}},
			}
		}
		parent_bom = create_nested_bom(bom_tree, prefix="")

		warehouse = "_Test Warehouse - _TC"
		item_codes = [
			"Batch Sub Assembly For SR 1",
			"Batch Sub Assembly For SR 2",
			"Batch Sub Assembly For SR 3",
			"Batch Raw Material For SR 1",
			"Batch Raw Material For SR 2",
			"Batch Raw Material For SR 3",
		]

		for item_code in item_codes:
			doc = frappe.get_doc("Item", item_code)
			doc.has_batch_no = 1
			doc.create_new_batch = 1
			doc.batch_number_series = f"BCH-{item_code}.-.#####"
			doc.save()

		receive_items_for_reservation(item_codes, warehouse)

		plan = create_production_plan(
			item_code=parent_bom.item,
			planned_qty=15,
			skip_available_sub_assembly_item=1,
			ignore_existing_ordered_qty=1,
			do_not_submit=1,
			warehouse=warehouse,
			sub_assembly_warehouse=warehouse,
			for_warehouse=warehouse,
			reserve_stock=1,
		)

		plan.get_sub_assembly_items()
		plan.set("mr_items", [])
		mr_items = get_items_for_material_requests(plan.as_dict())
		for d in mr_items:
			plan.append("mr_items", d)

		plan.save()

		self.assertEqual(len(plan.sub_assembly_items), 3)
		for row in plan.sub_assembly_items:
			self.assertEqual(row.required_qty, 15.0)
			self.assertEqual(row.qty, 10.0)

		self.assertEqual(len(plan.mr_items), 3)
		for row in plan.mr_items:
			self.assertEqual(row.required_bom_qty, 10.0)
			self.assertEqual(row.quantity, 5.0)

		plan.submit()

		sre = StockReservation(plan)
		reserved_entries = sre.get_reserved_entries("Production Plan", plan.name)
		self.assertEqual(len(reserved_entries), 6)

		for row in reserved_entries:
			self.assertEqual(row.reserved_qty, 5.0)

		plan.submit_material_request = 1
		plan.make_material_request()
		plan.make_work_order()

		material_requests = frappe.get_all(
			"Material Request", filters={"production_plan": plan.name}, pluck="name"
		)

		additional_batches = [
			get_batch_from_bundle(row.serial_and_batch_bundle)
			for row in receive_items_for_reservation(item_codes, warehouse).items
		]

		self.assertTrue(additional_batches)

		self.assertGreater(len(material_requests), 0)
		for mr_name in list(set(material_requests)):
			po = make_purchase_order(mr_name)
			po.supplier = "_Test Supplier"
			po.submit()

			pr = make_purchase_receipt(po.name)
			pr.submit()

		sre = StockReservation(plan)
		reserved_entries = sre.get_reserved_entries("Production Plan", plan.name)
		self.assertEqual(len(reserved_entries), 9)
		batches_reserved_for_pp = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": ("in", [x.name for x in reserved_entries]), "docstatus": 1},
			pluck="batch_no",
		)

		work_orders = frappe.get_all("Work Order", filters={"production_plan": plan.name}, pluck="name")
		for wo_name in list(set(work_orders)):
			wo_doc = frappe.get_doc("Work Order", wo_name)
			self.assertEqual(wo_doc.reserve_stock, 1)

			wo_doc.source_warehouse = warehouse
			wo_doc.wip_warehouse = warehouse
			wo_doc.fg_warehouse = warehouse
			wo_doc.submit()

			sre = StockReservation(wo_doc)
			reserved_entries = sre.get_reserved_entries("Work Order", wo_doc.name)
			batches_reserved_for_wo = frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": ("in", [x.name for x in reserved_entries]), "docstatus": 1},
				pluck="batch_no",
			)

			for batch_no in batches_reserved_for_wo:
				self.assertIn(batch_no, batches_reserved_for_pp)
				self.assertNotIn(batch_no, additional_batches)

			if wo_doc.production_item == "Finished Good For SR":
				self.assertEqual(len(reserved_entries), 3)
			else:
				# For raw materials 2 stock reservation entries
				# 5 qty was present already in stock and 5 added from new PO
				self.assertEqual(len(reserved_entries), 2)

		sre = StockReservation(plan)
		reserved_entries = sre.get_reserved_entries("Production Plan", plan.name)
		self.assertEqual(len(reserved_entries), 0)

	def test_production_plan_for_partial_sub_assembly_items(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		frappe.flags.test_print = False

		fg_wo_item = "Test Motherboard 11"
		bom_tree_1 = {"Test Laptop 11": {fg_wo_item: {"Test Motherboard Wires 11": {}}}}
		create_nested_bom(bom_tree_1, prefix="")

		plan = create_production_plan(
			item_code="Test Laptop 11",
			planned_qty=10,
			use_multi_level_bom=1,
			do_not_submit=True,
			company="_Test Company",
			skip_getting_mr_items=True,
		)
		plan.get_sub_assembly_items()
		plan.submit()
		plan.make_work_order()

		work_order = frappe.db.get_value("Work Order", {"production_plan": plan.name, "docstatus": 0}, "name")
		wo_doc = frappe.get_doc("Work Order", work_order)

		wo_doc.qty = 5.0
		wo_doc.skip_transfer = 1
		wo_doc.from_wip_warehouse = 1
		wo_doc.wip_warehouse = "_Test Warehouse - _TC"
		wo_doc.fg_warehouse = "_Test Warehouse - _TC"
		wo_doc.submit()

		plan.reload()

		for row in plan.sub_assembly_items:
			self.assertEqual(row.ordered_qty, 5.0)

		plan.make_work_order()

		work_order = frappe.db.get_value("Work Order", {"production_plan": plan.name, "docstatus": 0}, "name")
		wo_doc = frappe.get_doc("Work Order", work_order)
		self.assertEqual(wo_doc.qty, 5.0)

		wo_doc.skip_transfer = 1
		wo_doc.from_wip_warehouse = 1
		wo_doc.wip_warehouse = "_Test Warehouse - _TC"
		wo_doc.fg_warehouse = "_Test Warehouse - _TC"
		wo_doc.submit()

		plan.reload()

		for row in plan.sub_assembly_items:
			self.assertEqual(row.ordered_qty, 10.0)

	def test_phantom_bom_explosion(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		bom_tree_1 = {
			"Top Level Parent": {
				"Sub Assembly Level 1-1": {"Phantom Item Level 1-2": {"Item Level 1-3": {}}},
				"Phantom Item Level 2-1": {"Sub Assembly Level 2-2": {"Item Level 2-3": {}}},
				"Item Level 3-1": {},
			}
		}
		phantom_list = ["Phantom Item Level 1-2", "Phantom Item Level 2-1"]
		create_nested_bom(bom_tree_1, prefix="", phantom_items=phantom_list)

		plan = create_production_plan(
			item_code="Top Level Parent",
			planned_qty=10,
			use_multi_level_bom=0,
			do_not_submit=True,
			company="_Test Company",
			skip_getting_mr_items=True,
		)
		plan.get_sub_assembly_items()
		plan.submit()

		plan.set("mr_items", [])
		mr_items = get_items_for_material_requests(plan.as_dict())
		for d in mr_items:
			plan.append("mr_items", d)

		self.assertEqual(
			[item.production_item for item in plan.sub_assembly_items],
			["Sub Assembly Level 1-1", "Sub Assembly Level 2-2"],
		)
		self.assertEqual(
			[item.item_code for item in plan.mr_items], ["Item Level 1-3", "Item Level 2-3", "Item Level 3-1"]
		)

	def test_phantom_bom_explosion_across_multiple_po_items(self):
		"""
		Regression: when the same phantom item (BOM) is referenced inside sub-assemblies
		of two different production plan items, its raw materials must be fully exploded
		for *both* plan items.
		"""
		# Setup items
		fg_a = make_item("FG for Cross-PO Phantom Test A")
		fg_b = make_item("FG for Cross-PO Phantom Test B")
		sa_a = make_item("SA for Cross-PO Phantom Test A")
		sa_b = make_item("SA for Cross-PO Phantom Test B")
		phantom = make_item("Phantom for Cross-PO Test")
		rm = make_item("RM for Cross-PO Phantom Test")

		# Create the shared phantom BOM
		phantom_bom = make_bom(item=phantom.name, raw_materials=[rm.name], do_not_save=True)
		phantom_bom.is_phantom_bom = 1
		phantom_bom.save()
		phantom_bom.submit()

		# Create SA-A BOM with phantom
		sa_a_bom = make_bom(item=sa_a.name, raw_materials=[phantom.name], do_not_save=True)
		sa_a_bom.items[0].bom_no = phantom_bom.name
		sa_a_bom.save()
		sa_a_bom.submit()

		# Create SA-B BOM with the SAME phantom
		sa_b_bom = make_bom(item=sa_b.name, raw_materials=[phantom.name], do_not_save=True)
		sa_b_bom.items[0].bom_no = phantom_bom.name
		sa_b_bom.save()
		sa_b_bom.submit()

		# Create FG-A BOM with SA-A
		fg_a_bom = make_bom(item=fg_a.name, raw_materials=[sa_a.name], do_not_save=True)
		fg_a_bom.items[0].bom_no = sa_a_bom.name
		fg_a_bom.save()
		fg_a_bom.submit()

		# Create FG-B BOM with SA-B
		fg_b_bom = make_bom(item=fg_b.name, raw_materials=[sa_b.name], do_not_save=True)
		fg_b_bom.items[0].bom_no = sa_b_bom.name
		fg_b_bom.save()
		fg_b_bom.submit()

		# Build Production Plan with both FGs
		plan = frappe.new_doc("Production Plan")
		plan.company = "_Test Company"
		plan.posting_date = nowdate()
		plan.ignore_existing_ordered_qty = 1
		plan.skip_available_sub_assembly_item = 1
		plan.sub_assembly_warehouse = "_Test Warehouse - _TC"

		for fg_item, bom in [(fg_a.name, fg_a_bom.name), (fg_b.name, fg_b_bom.name)]:
			plan.append(
				"po_items",
				{
					"use_multi_level_bom": 1,
					"item_code": fg_item,
					"bom_no": bom,
					"planned_qty": 1,
					"planned_start_date": now_datetime(),
					"stock_uom": "Nos",
				},
			)

		plan.insert()
		plan.get_sub_assembly_items()

		# Verify both sub-assemblies are present
		sa_items = {row.production_item for row in plan.sub_assembly_items}
		self.assertIn(sa_a.name, sa_items)
		self.assertIn(sa_b.name, sa_items)

		plan.submit()

		mr_items = get_items_for_material_requests(plan.as_dict())

		# Phantom raw material should be counted twice (once per FG → SA → shared phantom)
		rm_total_qty = sum(flt(d["quantity"]) for d in mr_items if d["item_code"] == rm.name)
		self.assertEqual(
			rm_total_qty,
			2.0,
			f"Expected RM qty=2 (1 per FG via shared phantom BOM), got {rm_total_qty}. "
			"The phantom BOM was not re-exploded for the second po_item.",
		)

	def test_sub_assembly_rm_query_keeps_bom_no_phantom_pair_coherent(self):
		"""bom_no and is_phantom_item must stay paired to the same BOM Item line.

		When a component is listed more than once in a sub-assembly BOM pointing at different
		sub-BOMs (one phantom, one not), grouping only by (item_code, stock_uom) collapsed both
		lines into one row, and the independent Max() per column could pair the phantom flag of
		one line with the bom_no of the other. The consumer keys on (item_code, bom_no) and
		recurses on is_phantom_item, so an incoherent pair recurses into the wrong sub-BOM.
		Grouping also by (bom_no, is_phantom_item) yields one coherent row per distinct sub-BOM.
		"""
		from erpnext.manufacturing.doctype.production_plan.services.sub_assembly_queries import (
			_sub_assembly_rm_query,
		)

		rm_phantom = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		rm_normal = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		component = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name

		# Phantom sub-BOM first (smaller auto-name); non-phantom second (larger name) -> the name
		# the old Max(bom_no) would pick, while Max(is_phantom_item)=1 came from the phantom line.
		phantom_bom = make_bom(item=component, raw_materials=[rm_phantom], do_not_save=True)
		phantom_bom.is_phantom_bom = 1
		phantom_bom.save()
		phantom_bom.submit()
		normal_bom = make_bom(item=component, raw_materials=[rm_normal])

		# Sub-assembly BOM lists `component` twice, once via each sub-BOM.
		sa_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		sa_bom = make_bom(item=sa_item, raw_materials=[component], do_not_save=True)
		sa_bom.items[0].bom_no = phantom_bom.name
		component_doc = frappe.get_doc("Item", component)
		sa_bom.append(
			"items",
			{
				"item_code": component,
				"qty": 1,
				"uom": component_doc.stock_uom,
				"stock_uom": component_doc.stock_uom,
				"bom_no": normal_bom.name,
			},
		)
		sa_bom.save()
		sa_bom.submit()

		rows = _sub_assembly_rm_query(
			company="_Test Company", bom_no=sa_bom.name, include_non_stock_items=1, planned_qty=1
		)
		by_bom_no = {row.bom_no: row for row in rows if row.item_code == component}

		# One coherent row per distinct sub-BOM, each carrying its own phantom flag.
		self.assertIn(phantom_bom.name, by_bom_no)
		self.assertIn(normal_bom.name, by_bom_no)
		self.assertEqual(by_bom_no[phantom_bom.name].is_phantom_item, 1)
		self.assertEqual(by_bom_no[normal_bom.name].is_phantom_item, 0)

	def test_subitems_query_keeps_real_rm_listed_alongside_phantom(self):
		"""bom_explosion._subitems_query groups BOM lines by item_code, and get_subitems() drops any
		grouped row whose is_phantom_item is truthy. When one item_code is listed in a BOM both as a
		phantom sub-assembly and as a plain raw material, Max(is_phantom_item)=1 made get_subitems
		silently drop the real material. Min(is_phantom_item) keeps it (phantom only when every line
		is phantom) and is deterministic on MariaDB and Postgres.
		"""
		from erpnext.manufacturing.doctype.production_plan.services.bom_explosion import _subitems_query

		component = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		rm_phantom = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name

		phantom_bom = make_bom(item=component, raw_materials=[rm_phantom], do_not_save=True)
		phantom_bom.is_phantom_bom = 1
		phantom_bom.save()
		phantom_bom.submit()
		# the phantom BOM is auto-set as the component's default; clear it so the second component line
		# stays a plain (non-phantom) raw material instead of inheriting the phantom BOM as its bom_no.
		frappe.db.set_value("Item", component, "default_bom", "")
		frappe.clear_document_cache("Item", component)

		fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		parent = make_bom(item=fg_item, raw_materials=[component], do_not_save=True)
		parent.items[0].bom_no = phantom_bom.name  # phantom line -> is_phantom_item = 1
		component_doc = frappe.get_doc("Item", component)
		parent.append(
			"items",
			{
				"item_code": component,
				"qty": 1,
				"uom": component_doc.stock_uom,
				"stock_uom": component_doc.stock_uom,
			},
		)  # plain raw-material line (no bom_no) -> is_phantom_item = 0
		parent.save()
		parent.submit()

		rows = _subitems_query("_Test Company", parent.name, 1, 1, 1)
		component_rows = [r for r in rows if r.item_code == component]
		self.assertEqual(len(component_rows), 1)
		# Min() keeps the real material; the old Max() returned 1 and get_subitems dropped it.
		self.assertEqual(component_rows[0].is_phantom_item, 0)

	def test_sales_order_query_follows_company_user_permission(self):
		item = make_item(properties={"is_stock_item": 1}).name
		sales_order = make_sales_order(item_code=item, qty=5, rate=100).name
		other_company_planner = create_manufacturing_user("planner-tc1@example.com", "_Test Company 1")
		same_company_planner = create_manufacturing_user("planner-tc@example.com", "_Test Company")

		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(other_company_planner)
		self.assertFalse(sales_order_query(filters={"item_code": item}))
		self.assertFalse(sales_order_query(filters={"company": "_Test Company", "item_code": item}))

		frappe.set_user(same_company_planner)
		rows = sales_order_query(filters={"company": "_Test Company", "item_code": item})
		self.assertEqual([row[0] for row in rows], [sales_order])

	def test_sales_order_query_without_user_permission_lists_all_open_orders(self):
		item = make_item(properties={"is_stock_item": 1}).name
		sales_order = make_sales_order(item_code=item, qty=5, rate=100).name
		planner = create_manufacturing_user("planner-unrestricted@example.com")

		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(planner)
		self.assertEqual([row[0] for row in sales_order_query(filters={"item_code": item})], [sales_order])

	def test_sales_order_query_skips_closed_orders_and_rows(self):
		from erpnext.controllers.item_close import update_closed_status
		from erpnext.manufacturing.doctype.production_plan.mapper import sales_order_query

		item = make_item(properties={"is_stock_item": 1}).name
		closed_order = make_sales_order(item_code=item, qty=3, rate=100)
		closed_order.update_status("Closed")
		order_with_closed_row = make_sales_order(
			item_list=[
				{"item_code": item, "warehouse": "_Test Warehouse - _TC", "qty": 3, "rate": 100},
				{"item_code": "_Test Item", "warehouse": "_Test Warehouse - _TC", "qty": 3, "rate": 100},
			]
		)
		update_closed_status(
			"Sales Order", order_with_closed_row.name, [order_with_closed_row.items[0].name], 1
		)
		open_order = make_sales_order(item_code=item, qty=3, rate=100).name

		rows = sales_order_query(filters={"company": "_Test Company", "item_code": item})
		self.assertEqual([row[0] for row in rows], [open_order])

	def test_sales_order_query_follows_item_user_permission_on_order_rows(self):
		from erpnext.manufacturing.doctype.production_plan.mapper import get_so_details, sales_order_query

		allowed_item = make_item(properties={"is_stock_item": 1}).name
		other_item = make_item(properties={"is_stock_item": 1}).name
		allowed_order = make_sales_order(item_code=allowed_item, qty=5, rate=100).name
		mixed_order = make_sales_order(
			item_list=[
				{"item_code": allowed_item, "warehouse": "_Test Warehouse - _TC", "qty": 5, "rate": 100},
				{"item_code": other_item, "warehouse": "_Test Warehouse - _TC", "qty": 3, "rate": 100},
			]
		).name
		planner = create_manufacturing_user("planner-item@example.com")
		frappe.get_doc(
			{"doctype": "User Permission", "user": planner, "allow": "Item", "for_value": allowed_item}
		).insert(ignore_permissions=True)

		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(planner)
		rows = sales_order_query(filters={"item_code": allowed_item})
		self.assertEqual([row[0] for row in rows], [allowed_order])
		self.assertEqual(get_so_details(allowed_order).customer, "_Test Customer")
		self.assertRaises(frappe.PermissionError, get_so_details, mixed_order)


def create_manufacturing_user(email, company=None):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": email.split("@")[0],
				"send_welcome_email": 0,
				"roles": [{"role": "Manufacturing User"}],
			}
		).insert(ignore_permissions=True)

	if company and not frappe.db.exists("User Permission", {"user": email, "allow": "Company"}):
		frappe.get_doc(
			{"doctype": "User Permission", "user": email, "allow": "Company", "for_value": company}
		).insert(ignore_permissions=True)

	return email


def create_production_plan(**args):
	"""
	sales_order (obj): Sales Order Doc Object
	get_items_from (str): Sales Order/Material Request
	skip_getting_mr_items (bool): Whether or not to plan for new MRs
	"""
	args = frappe._dict(args)

	pln = frappe.get_doc(
		{
			"doctype": "Production Plan",
			"company": args.company or "_Test Company",
			"customer": args.customer or "_Test Customer",
			"posting_date": nowdate(),
			"include_non_stock_items": args.include_non_stock_items or 0,
			"include_subcontracted_items": args.include_subcontracted_items or 0,
			"ignore_existing_ordered_qty": args.ignore_existing_ordered_qty or 0,
			"get_items_from": "Sales Order",
			"skip_available_sub_assembly_item": args.skip_available_sub_assembly_item or 0,
			"sub_assembly_warehouse": args.sub_assembly_warehouse,
			"reserve_stock": args.reserve_stock or 0,
			"consider_process_loss": args.consider_process_loss or 0,
			"for_warehouse": args.for_warehouse or None,
			"raw_material_group_warehouse": args.raw_material_group_warehouse or None,
		}
	)

	if not args.get("sales_order"):
		pln.append(
			"po_items",
			{
				"include_exploded_items": args.use_multi_level_bom,
				"item_code": args.item_code,
				"bom_no": frappe.db.get_value("Item", args.item_code, "default_bom"),
				"planned_qty": args.planned_qty or 1,
				"planned_start_date": args.planned_start_date or now_datetime(),
				"stock_uom": args.stock_uom or "Nos",
				"warehouse": args.warehouse,
			},
		)

	if args.get("get_items_from") == "Sales Order" and args.get("sales_order"):
		so = args.get("sales_order")
		pln.append(
			"sales_orders",
			{
				"sales_order": so.name,
				"sales_order_date": so.transaction_date,
				"customer": so.customer,
				"grand_total": so.grand_total,
			},
		)
		pln.get_items()

	if not args.get("skip_getting_mr_items"):
		mr_items = get_items_for_material_requests(pln.as_dict())
		for d in mr_items:
			pln.append("mr_items", d)

	if not args.do_not_save:
		pln.insert()
		if not args.do_not_submit:
			pln.submit()

	return pln


def download_raw_material_rows(plan, warehouses=None):
	"""Rows of the Download Required Materials CSV."""
	from erpnext.manufacturing.doctype.production_plan.services.material_request import (
		download_raw_materials,
	)

	download_raw_materials(plan.as_dict(), warehouses=warehouses)
	# the download sets this flag for its request; clear it so later tests still validate conversion factors
	frappe.flags.show_qty_in_stock_uom = None
	return list(csv.reader(io.StringIO(frappe.response.result)))


def submit_work_order_from_plan(plan, qty, source_warehouse):
	production_item = next(iter(plan.get_production_items().values()))
	production_item["qty"] = qty
	work_order = frappe.get_doc("Work Order", plan.create_work_order(production_item))
	work_order.source_warehouse = source_warehouse
	work_order.wip_warehouse = "_Test Warehouse 2 - _TC"
	work_order.fg_warehouse = "_Test Warehouse - _TC"
	for item in work_order.required_items:
		item.source_warehouse = source_warehouse
	work_order.submit()
	return work_order


def make_plan_with_sub_assembly():
	warehouse = "_Test Warehouse - _TC"
	rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
	sub_assembly_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
	fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
	make_bom(item=sub_assembly_item, raw_materials=[rm_item], source_warehouse=warehouse)
	make_bom(item=fg_item, raw_materials=[sub_assembly_item], source_warehouse=warehouse)

	plan = create_production_plan(
		item_code=fg_item,
		planned_qty=5,
		ignore_existing_ordered_qty=1,
		sub_assembly_warehouse="_Test Warehouse 1 - _TC",
		skip_getting_mr_items=1,
		do_not_submit=1,
	)
	plan.get_sub_assembly_items()
	for row in get_items_for_material_requests(plan.as_dict()):
		plan.append("mr_items", row)
	plan.submit()

	production_item = next(iter(plan.get_production_items().values()))
	production_item["use_multi_level_bom"] = 0
	work_order = frappe.get_doc("Work Order", plan.create_work_order(production_item))
	work_order.source_warehouse = warehouse
	work_order.wip_warehouse = "_Test Warehouse 2 - _TC"
	work_order.fg_warehouse = warehouse
	for item in work_order.required_items:
		item.source_warehouse = warehouse
	return plan, work_order


def receive_items_for_reservation(item_codes, warehouse):
	return make_material_receipt(
		[
			{"item_code": item_code, "target": warehouse, "qty": 5, "basic_rate": 100}
			for item_code in item_codes
		]
	)


def make_plan_with_subcontracted_sub_assembly():
	"""Submitted plan for 5 of a finished good whose sub-assembly is subcontracted, with the
	Subcontracting Order's raw materials sent to the supplier."""
	from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order
	from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

	rm_item = make_item("_Test PPV Subcontract RM", {"is_stock_item": 1}).name
	sub_item = make_item("_Test PPV Subcontract SA", {"is_stock_item": 1, "is_sub_contracted_item": 1}).name
	fg_item = make_item("_Test PPV Subcontract FG", {"is_stock_item": 1}).name
	service_item = make_item("_Test PPV Subcontract Service", {"is_stock_item": 0}).name
	sub_bom = make_bom(item=sub_item, raw_materials=[rm_item], currency="INR")
	make_bom(item=fg_item, raw_materials=[sub_item], currency="INR")
	if not frappe.db.exists("Subcontracting BOM", {"finished_good": sub_item, "is_active": 1}):
		frappe.get_doc(
			{
				"doctype": "Subcontracting BOM",
				"finished_good": sub_item,
				"finished_good_qty": 1,
				"finished_good_bom": sub_bom.name,
				"service_item": service_item,
				"service_item_qty": 1,
				"is_active": 1,
			}
		).insert()

	make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=5, rate=100)

	plan = create_production_plan(
		item_code=fg_item,
		planned_qty=5,
		sub_assembly_warehouse="Stores - _TC",
		skip_getting_mr_items=True,
		do_not_submit=1,
	)
	plan.get_sub_assembly_items()
	for row in plan.sub_assembly_items:
		row.type_of_manufacturing = "Subcontract"
		row.supplier = "_Test Supplier"
	plan.submit()
	plan.make_work_order()

	purchase_order = frappe.db.get_value("Purchase Order Item", {"production_plan": plan.name}, "parent")
	po = frappe.get_doc("Purchase Order", purchase_order)
	po.supplier_warehouse = "Work In Progress - _TC"
	po.submit()

	sco = make_subcontracting_order(po.name)
	sco.supplier_warehouse = "Work In Progress - _TC"
	sco.items[0].warehouse = "Stores - _TC"
	sco.submit()

	rm_transfer = frappe.get_doc(make_rm_stock_entry(sco.name))
	for item in rm_transfer.items:
		item.s_warehouse = "Stores - _TC"
	rm_transfer.submit()

	return plan, po, sco


def make_manufactured_bundle(prefix):
	"""Product Bundle of two components with a BOM, two of each per bundle."""
	from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

	rm_item = make_item(f"{prefix} RM", {"is_stock_item": 1}).name
	components = [make_item(f"{prefix} {name}", {"is_stock_item": 1}).name for name in "AB"]
	for item in components:
		make_bom(item=item, raw_materials=[rm_item], currency="INR")
	bundle_item = make_item(f"{prefix} Bundle", {"is_stock_item": 0}).name
	make_product_bundle(parent=bundle_item, items=components, qty=2)
	return bundle_item, components


def submit_sales_order_work_orders(sales_order, item_code=None):
	"""Submit the Work Orders the Sales Order's Work Order dialog offers, for `item_code` if given."""
	from erpnext.selling.doctype.sales_order.mapper import make_work_orders
	from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

	items = [
		row
		for row in get_work_order_items(sales_order.name)
		if not item_code or row["item_code"] == item_code
	]
	for name in make_work_orders({"items": items}, sales_order.name, sales_order.company):
		work_order = frappe.get_doc("Work Order", name)
		work_order.source_warehouse = "Stores - _TC"
		work_order.wip_warehouse = "_Test Warehouse 2 - _TC"
		for item in work_order.required_items:
			item.source_warehouse = "Stores - _TC"
		work_order.submit()


def make_bundle_of_one_component(prefix, qty):
	"""Product Bundle of `qty` of one component with a BOM."""
	from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

	rm_item = make_item(f"{prefix} RM", {"is_stock_item": 1}).name
	component = make_item(f"{prefix} A", {"is_stock_item": 1}).name
	bom = make_bom(item=component, raw_materials=[rm_item], currency="INR")
	bundle_item = make_item(prefix, {"is_stock_item": 0}).name
	make_product_bundle(parent=bundle_item, items=[component], qty=qty)
	return bundle_item, component, bom.name


def get_open_sales_order_names(sales_order):
	"""Sales Orders that Get Sales Orders lists for the customer of `sales_order`."""
	plan = frappe.new_doc("Production Plan")
	plan.company = sales_order.company
	plan.customer = sales_order.customer
	return [row.name for row in get_sales_orders(plan)]


def make_plan_from_sales_orders(sales_orders, combine_items=0):
	plan = frappe.new_doc("Production Plan")
	plan.company = sales_orders[0].company
	plan.get_items_from = "Sales Order"
	plan.combine_items = combine_items
	for sales_order in sales_orders:
		plan.append("sales_orders", {"sales_order": sales_order.name})
	plan.get_items()
	return plan


def make_bom(**args):
	args = frappe._dict(args)

	bom = frappe.get_doc(
		{
			"doctype": "BOM",
			"is_default": 1,
			"item": args.item,
			"currency": args.currency or "USD",
			"quantity": args.quantity or 1,
			"company": args.company or "_Test Company",
			"routing": args.routing,
			"with_operations": args.with_operations or 0,
			"process_loss_percentage": args.process_loss_percentage or 0,
		}
	)

	if args.backflush_based_on:
		bom.backflush_based_on = args.backflush_based_on

	if args.operating_cost_per_bom_quantity:
		bom.fg_based_operating_cost = 1
		bom.operating_cost_per_bom_quantity = args.operating_cost_per_bom_quantity

	for item in args.raw_materials:
		item_doc = frappe.get_doc("Item", item)
		bom.append(
			"items",
			{
				"item_code": item,
				"qty": args.rm_qty or 1.0,
				"uom": item_doc.stock_uom,
				"stock_uom": item_doc.stock_uom,
				"rate": item_doc.valuation_rate or args.rate,
				"source_warehouse": args.source_warehouse,
			},
		)

	if args.scrap_items:
		for item in args.scrap_items:
			item_doc = frappe.get_doc("Item", item)
			bom.append(
				"secondary_items",
				{
					"secondary_item_type": "Scrap",
					"item_code": item,
					"item_name": item,
					"uom": item_doc.stock_uom,
					"stock_uom": item_doc.stock_uom,
					"qty": args.scrap_qty or 1,
					"cost_allocation_per": args.scrap_cost_allocation_per or 10,
					"valuation_type": "% of Component Cost",
					"process_loss_per": args.scrap_process_loss_per or 10,
				},
			)

	if not args.do_not_save:
		bom.insert(ignore_permissions=True)

		if not args.do_not_submit:
			bom.submit()

	if args.set_as_default_bom and not args.do_not_save and not args.do_not_submit:
		frappe.set_value("Item", args.item, "default_bom", bom.name)

	return bom
