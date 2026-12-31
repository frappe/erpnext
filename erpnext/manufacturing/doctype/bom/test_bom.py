# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from collections import deque
from contextlib import contextmanager
from functools import partial

import frappe
from frappe.tests import timeout
from frappe.utils import add_days, cint, cstr, flt, today

from erpnext.controllers.tests.test_subcontracting_controller import (
	set_backflush_based_on,
)
from erpnext.manufacturing.doctype.bom.bom import BOMRecursionError, item_query, make_variant_bom
from erpnext.manufacturing.doctype.bom_update_log.test_bom_update_log import (
	update_cost_in_all_boms_in_test,
)
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestBOM(ERPNextTestSuite):
	def setUp(self):
		self.load_test_records("BOM")

	@timeout
	def test_get_items(self):
		from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict

		items_dict = get_bom_items_as_dict(
			bom=get_default_bom(), company="_Test Company", qty=1, fetch_exploded=0
		)
		self.assertIn(self.globalTestRecords["BOM"][2]["items"][0]["item_code"], items_dict)
		self.assertIn(self.globalTestRecords["BOM"][2]["items"][1]["item_code"], items_dict)
		self.assertEqual(len(items_dict.values()), 2)

	@timeout
	def test_get_items_exploded(self):
		from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict

		items_dict = get_bom_items_as_dict(
			bom=get_default_bom(), company="_Test Company", qty=1, fetch_exploded=1
		)
		self.assertIn(self.globalTestRecords["BOM"][2]["items"][0]["item_code"], items_dict)
		self.assertNotIn(self.globalTestRecords["BOM"][2]["items"][1]["item_code"], items_dict)
		self.assertIn(self.globalTestRecords["BOM"][0]["items"][0]["item_code"], items_dict)
		self.assertIn(self.globalTestRecords["BOM"][0]["items"][1]["item_code"], items_dict)
		self.assertEqual(len(items_dict.values()), 3)

	@timeout
	def test_get_items_list(self):
		from erpnext.manufacturing.doctype.bom.bom import get_bom_items

		bom = get_default_bom()
		self.assertEqual(len(get_bom_items(bom=bom, company="_Test Company")), 3)

		# the roles that own the Stock Entry / Material Request workflows fetch components here
		with self.set_user(make_user_with_roles("_test_bom_stock_user@example.com", "Stock User")):
			self.assertEqual(len(get_bom_items(bom=bom, company="_Test Company")), 3)

		with self.set_user(make_user_with_roles("_test_bom_no_access@example.com")):
			self.assertRaises(frappe.PermissionError, get_bom_items, bom, "_Test Company")

	@timeout
	def test_get_items_as_dict_only_checks_permission_when_asked(self):
		from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict

		bom = get_default_bom()
		with self.set_user(make_user_with_roles("_test_bom_no_access@example.com")):
			# internal callers keep the privileged default, and nested BOMs inherit it
			self.assertTrue(get_bom_items_as_dict(bom=bom, company="_Test Company", fetch_exploded=0))
			self.assertRaises(
				frappe.PermissionError,
				partial(
					get_bom_items_as_dict,
					bom=bom,
					company="_Test Company",
					fetch_exploded=0,
					ignore_permissions=False,
				),
			)

	@timeout
	def test_get_bom_diff_checks_both_boms(self):
		from erpnext.manufacturing.doctype.bom.mapper import get_bom_diff

		bom1 = get_default_bom()
		bom2 = get_default_bom("_Test FG Item")

		with self.set_user(make_user_with_roles("_test_bom_stock_user@example.com", "Stock User")):
			self.assertTrue(get_bom_diff(bom1, bom2))

		with self.set_user(make_user_with_roles("_test_bom_no_access@example.com")):
			self.assertRaises(frappe.PermissionError, get_bom_diff, bom1, bom2)

	@timeout
	def test_bom_diff_preserves_repeated_rows(self):
		from erpnext.manufacturing.doctype.bom.mapper import _diff_table_field

		for old_qtys, new_qtys, added, removed, changed in (
			([1, 2], [2, 1], [], [], []),
			([1, 2], [2], [], [1], []),
			([1], [1, 1], [1], [], []),
			([1, 2], [2, 3], [], [], [1]),
		):
			with self.subTest(old_qtys=old_qtys, new_qtys=new_qtys):
				old, new = (
					frappe.get_doc(
						{"doctype": "BOM", "items": [{"item_code": "_Test Item", "qty": qty} for qty in qtys]}
					)
					for qtys in (old_qtys, new_qtys)
				)
				out = frappe._dict(added=[], removed=[], row_changed=[])
				_diff_table_field(old.meta.get_field("items"), old, new, out)

				self.assertEqual([row.qty for _, row in out.added], added)
				self.assertEqual([row.qty for _, row in out.removed], removed)
				self.assertEqual([index for _, index, _, _ in out.row_changed], changed)

	@timeout
	def test_get_items_keeps_bom_no_phantom_pair_coherent(self):
		from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		for phantom_first in (True, False):
			rm_phantom = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
			rm_normal = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
			component = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name

			# phantom sub-BOM created first -> smaller auto-name; the non-phantom one gets the
			# larger name, which is exactly what an independent Max(bom_no) would wrongly pick
			phantom_bom = make_bom(item=component, raw_materials=[rm_phantom], do_not_save=True)
			phantom_bom.is_phantom_bom = 1
			phantom_bom.save()
			phantom_bom.submit()
			normal_bom = make_bom(item=component, raw_materials=[rm_normal])

			fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
			first_bom, second_bom = (
				(phantom_bom.name, normal_bom.name) if phantom_first else (normal_bom.name, phantom_bom.name)
			)
			parent = make_bom(item=fg_item, raw_materials=[component], do_not_save=True)
			parent.items[0].bom_no = first_bom
			component_doc = frappe.get_doc("Item", component)
			parent.append(
				"items",
				{
					"item_code": component,
					"qty": 1,
					"uom": component_doc.stock_uom,
					"stock_uom": component_doc.stock_uom,
					"bom_no": second_bom,
				},
			)
			parent.save()
			parent.submit()

			items_dict = get_bom_items_as_dict(parent.name, "_Test Company", qty=1, fetch_exploded=0)
			self.assertIn(rm_phantom, items_dict)
			self.assertIn(component, items_dict)
			self.assertEqual(flt(items_dict[component].qty), 1.0)
			self.assertNotIn(rm_normal, items_dict)

	@timeout
	def test_get_items_explodes_phantom_row_by_stock_qty(self):
		from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		kit = make_item(
			properties={"is_stock_item": 0, "uoms": [{"uom": "Box", "conversion_factor": 5}]}
		).name
		phantom_bom = make_bom(item=kit, raw_materials=[rm], do_not_save=True)
		phantom_bom.is_phantom_bom = 1
		phantom_bom.save()
		phantom_bom.submit()

		fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		bom = make_bom(item=fg_item, raw_materials=[kit], do_not_save=True)
		bom.items[0].update({"qty": 2, "uom": "Box", "bom_no": phantom_bom.name})
		bom.save()
		bom.submit()

		for fetch_qty_in_stock_uom in (True, False):
			items_dict = get_bom_items_as_dict(
				bom.name,
				"_Test Company",
				qty=1,
				fetch_exploded=0,
				fetch_qty_in_stock_uom=fetch_qty_in_stock_uom,
			)
			self.assertEqual(flt(items_dict[rm].qty), 10.0)

	@timeout
	def test_get_items_amount_uses_each_lines_own_rate(self):
		from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm = make_item(properties={"is_stock_item": 1, "valuation_rate": 10, "stock_uom": "Nos"})
		if not any(row.uom == "Box" for row in rm.uoms):
			rm.append("uoms", {"uom": "Box", "conversion_factor": 5})
			rm.save()

		fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		bom = make_bom(item=fg_item, raw_materials=[rm.name], rm_qty=2, do_not_save=True)
		bom.append("items", {"item_code": rm.name, "qty": 3, "uom": "Box", "stock_uom": "Nos"})
		bom.save()
		bom.submit()

		lines = [row for row in bom.items if row.item_code == rm.name]
		self.assertEqual(len(lines), 2)
		self.assertEqual(len({flt(row.rate) for row in lines}), 2)

		requested_qty = 2
		expected = sum(flt(row.qty) * flt(row.rate) for row in lines) / flt(bom.quantity) * requested_qty
		items_dict = get_bom_items_as_dict(bom.name, "_Test Company", qty=requested_qty, fetch_exploded=0)

		self.assertEqual(len([row for row in items_dict if row == rm.name]), 1)
		self.assertAlmostEqual(flt(items_dict[rm.name].amount), expected, places=2)

	@timeout
	def test_get_items_takes_line_columns_from_one_line(self):
		from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		rm = make_item(properties={"is_stock_item": 1, "valuation_rate": 10})
		fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name

		first_warehouse = create_warehouse("_Test BOM Line A")
		second_warehouse = create_warehouse("_Test BOM Line B")

		bom = make_bom(item=fg_item, raw_materials=[rm.name], rm_qty=2, do_not_save=True)
		bom.items[0].description = "bbb first line"
		bom.items[0].source_warehouse = first_warehouse
		bom.append(
			"items",
			{
				"item_code": rm.name,
				"qty": 3,
				"uom": rm.stock_uom,
				"stock_uom": rm.stock_uom,
				"description": "ccc second line",
				"source_warehouse": second_warehouse,
			},
		)
		bom.save()
		bom.submit()

		items_dict = get_bom_items_as_dict(bom.name, "_Test Company", qty=1, fetch_exploded=0)
		row = items_dict[rm.name]

		# "ccc" sorts above "bbb" on either engine, so an aggregated description would win here;
		# the value must instead come from the first line, together with that line's warehouse
		self.assertEqual(row.description, "bbb first line")
		self.assertEqual(row.source_warehouse, first_warehouse)

	@timeout
	def test_default_bom(self):
		def _get_default_bom_in_item():
			return cstr(frappe.db.get_value("Item", "_Test FG Item 2", "default_bom"))

		bom = frappe.get_doc("BOM", {"item": "_Test FG Item 2", "is_default": 1})
		self.assertEqual(_get_default_bom_in_item(), bom.name)

		bom.is_active = 0
		bom.save()
		self.assertEqual(_get_default_bom_in_item(), "")

		bom.is_active = 1
		bom.is_default = 1
		bom.save()

		self.assertTrue(_get_default_bom_in_item(), bom.name)

	@timeout
	def test_update_bom_cost_in_all_boms(self):
		# get current rate for '_Test Item 2'
		bom_rates = frappe.db.get_values(
			"BOM Item",
			{
				"parent": "BOM-_Test Item Home Desktop Manufactured-001",
				"item_code": "_Test Item 2",
				"docstatus": 1,
			},
			fieldname=["rate", "base_rate"],
			as_dict=True,
		)
		rm_base_rate = bom_rates[0].get("base_rate") if bom_rates else 0

		# Reset item valuation rate
		reset_item_valuation_rate(item_code="_Test Item 2", qty=200, rate=rm_base_rate + 10)

		# update cost of all BOMs based on latest valuation rate
		update_cost_in_all_boms_in_test()

		# check if new valuation rate updated in all BOMs
		for d in frappe.get_all(
			"BOM Item",
			filters={"item_code": "_Test Item 2", "docstatus": 1, "parenttype": "BOM"},
			fields=["base_rate"],
		):
			self.assertEqual(d.base_rate, rm_base_rate + 10)

	@timeout
	def test_bom_cost(self):
		bom = frappe.copy_doc(self.globalTestRecords["BOM"][2])
		bom.insert()

		raw_material_cost = 0.0
		op_cost = 0.0

		for op_row in bom.operations:
			op_cost += op_row.operating_cost

		for row in bom.items:
			raw_material_cost += row.amount

		base_raw_material_cost = raw_material_cost * flt(
			bom.conversion_rate, bom.precision("conversion_rate")
		)
		base_op_cost = op_cost * flt(bom.conversion_rate, bom.precision("conversion_rate"))

		# test amounts in selected currency, almostEqual checks for 7 digits by default
		self.assertAlmostEqual(bom.operating_cost, op_cost)
		self.assertAlmostEqual(bom.raw_material_cost, raw_material_cost)
		self.assertAlmostEqual(bom.total_cost, raw_material_cost + op_cost)

		# test amounts in selected currency
		self.assertAlmostEqual(bom.base_operating_cost, base_op_cost)
		self.assertAlmostEqual(bom.base_raw_material_cost, base_raw_material_cost)
		self.assertAlmostEqual(bom.base_total_cost, base_raw_material_cost + base_op_cost)

	@timeout
	def test_bom_no_operation_time_validation(self):
		bom = frappe.copy_doc(self.globalTestRecords["BOM"][2])
		bom.docstatus = 0
		for op_row in bom.operations:
			op_row.time_in_mins = 0

		self.assertRaises(frappe.ValidationError, bom.save)

	@timeout
	def test_bom_cost_with_batch_size(self):
		bom = frappe.copy_doc(self.globalTestRecords["BOM"][2])
		bom.docstatus = 0
		op_cost = 0.0
		for op_row in bom.operations:
			op_row.docstatus = 0
			op_row.batch_size = 2
			op_row.set_cost_based_on_bom_qty = 1
			op_cost += op_row.operating_cost

		bom.save()

		for op_row in bom.operations:
			self.assertAlmostEqual(op_row.cost_per_unit, op_row.operating_cost / 2)

		self.assertAlmostEqual(bom.operating_cost, op_cost / 2)
		bom.delete()

	@timeout
	def test_bom_cost_multi_uom_multi_currency_based_on_price_list(self):
		for item_code, rate in (("_Test Item", 3600), ("_Test Item Home Desktop Manufactured", 3000)):
			item_price = frappe.new_doc("Item Price")
			item_price.price_list = "_Test Price List"
			item_price.item_code = item_code
			item_price.price_list_rate = rate
			item_price.insert()

		bom = frappe.copy_doc(self.globalTestRecords["BOM"][2])
		for item in bom.items:
			item.set_rate_of_sub_assembly_item_based_on_bom = 0
		bom.rm_cost_as_per = "Price List"
		bom.buying_price_list = "_Test Price List"
		bom.items[0].uom = "_Test UOM 1"
		bom.items[0].conversion_factor = 5
		bom.insert()

		bom.update_cost(update_hour_rate=False)

		# test amounts in selected currency
		self.assertEqual(bom.items[0].rate, 300)
		self.assertEqual(bom.items[1].rate, 50)
		self.assertEqual(bom.operating_cost, 100)
		self.assertEqual(bom.raw_material_cost, 450)
		self.assertEqual(bom.total_cost, 550)

		# test amounts in selected currency
		self.assertEqual(bom.items[0].base_rate, 18000)
		self.assertEqual(bom.items[1].base_rate, 3000)
		self.assertEqual(bom.base_operating_cost, 6000)
		self.assertEqual(bom.base_raw_material_cost, 27000)
		self.assertEqual(bom.base_total_cost, 33000)

	@timeout
	def test_bom_cost_multi_uom_based_on_valuation_rate(self):
		bom = frappe.copy_doc(self.globalTestRecords["BOM"][2])
		for item in bom.items:
			item.set_rate_of_sub_assembly_item_based_on_bom = 0
		bom.rm_cost_as_per = "Valuation Rate"
		bom.items[0].uom = "_Test UOM 1"
		bom.items[0].conversion_factor = 6
		bom.insert()

		reset_item_valuation_rate(
			item_code="_Test Item",
			warehouse_list=frappe.get_all("Warehouse", {"is_group": 0, "company": bom.company}, pluck="name"),
			qty=200,
			rate=200,
		)

		bom.update_cost()

		self.assertEqual(bom.items[0].rate, 20)

	@timeout
	def test_bom_cost_with_fg_based_operating_cost(self):
		bom = frappe.copy_doc(self.globalTestRecords["BOM"][4])
		bom.insert()

		raw_material_cost = 0.0
		op_cost = 0.0

		op_cost = bom.quantity * bom.operating_cost_per_bom_quantity

		for row in bom.items:
			raw_material_cost += row.amount

		base_raw_material_cost = flt(
			raw_material_cost * flt(bom.conversion_rate, bom.precision("conversion_rate")),
			bom.precision("base_raw_material_cost"),
		)
		base_op_cost = op_cost * flt(bom.conversion_rate, bom.precision("conversion_rate"))

		# test amounts in selected currency, almostEqual checks for 7 digits by default
		self.assertAlmostEqual(bom.operating_cost, op_cost)
		self.assertAlmostEqual(bom.raw_material_cost, raw_material_cost)
		self.assertAlmostEqual(bom.total_cost, raw_material_cost + op_cost)

		# test amounts in selected currency
		self.assertAlmostEqual(bom.base_operating_cost, base_op_cost)
		self.assertAlmostEqual(bom.base_raw_material_cost, base_raw_material_cost)
		self.assertAlmostEqual(bom.base_total_cost, base_raw_material_cost + base_op_cost)

	def test_base_costs_are_rounded_for_foreign_currency_bom(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		make_workstation(workstation_name="_Test WS Base Cost")
		make_operation(operation="_Test Op Base Cost", workstation="_Test WS Base Cost")
		rm_item = make_box_item("_Test BOM Box Base Cost RM")
		bom = make_bom(
			item=make_item(properties={"is_stock_item": 1}).name, raw_materials=[rm_item], do_not_save=True
		)
		bom.update({"currency": "USD", "conversion_rate": 80.07, "with_operations": 1})
		bom.items[0].update({"uom": "Box", "conversion_factor": 12})
		bom.append(
			"operations",
			{
				"operation": "_Test Op Base Cost",
				"workstation": "_Test WS Base Cost",
				"hour_rate": 1.25,
				"time_in_mins": 7,
			},
		)
		bom.insert()

		# amount 1.5 USD and 7 minutes at 1.25 USD an hour
		self.assertEqual(bom.items[0].base_amount, 120.1)
		self.assertEqual(
			(bom.operations[0].base_hour_rate, bom.operations[0].base_operating_cost), (100.09, 11.68)
		)
		self.assertEqual(
			(bom.base_raw_material_cost, bom.base_operating_cost, bom.base_total_cost), (120.1, 11.68, 131.78)
		)

	def test_parent_bom_follows_child_base_total_cost(self):
		def make_usd_bom(item, rows):
			return frappe.get_doc(
				{
					"doctype": "BOM",
					"item": item,
					"company": "_Test Company",
					"currency": "USD",
					"conversion_rate": 1.333,
					"items": rows,
				}
			).submit()

		rm_items = [make_item(properties={"is_stock_item": 0}).name for _ in range(2)]
		sub_item = make_item(properties={"is_stock_item": 1}).name
		child = make_usd_bom(sub_item, [{"item_code": item, "qty": 1, "rate": 1} for item in rm_items])
		parent = make_usd_bom(
			make_item(properties={"is_stock_item": 1}).name,
			[
				{
					"item_code": sub_item,
					"qty": 1,
					"bom_no": child.name,
					"set_rate_of_sub_assembly_item_based_on_bom": 1,
				}
			],
		)

		# the total stays 2 USD, the rounded base total goes from 2.66 to 2.67
		child.items[0].db_set("rate", 0.99)
		child.items[1].db_set("rate", 1.01)
		child.update_cost()

		self.assertEqual(frappe.db.get_value("BOM", child.name, ["total_cost", "base_total_cost"]), (2, 2.67))
		self.assertAlmostEqual(frappe.db.get_value("BOM Item", parent.items[0].name, "rate"), 2.67 / 1.333)

	@timeout
	def test_subcontractor_sourced_item(self):
		item_code = "_Test Subcontracted FG Item 1"
		set_backflush_based_on("Material Transferred for Subcontract")

		if not frappe.db.exists("Item", item_code):
			make_item(item_code, {"is_stock_item": 1, "is_sub_contracted_item": 1, "stock_uom": "Nos"})

		if not frappe.db.exists("Item", "Test Extra Item 1"):
			make_item("Test Extra Item 1", {"is_stock_item": 1, "stock_uom": "Nos"})

		if not frappe.db.exists("Item", "Test Extra Item 2"):
			make_item("Test Extra Item 2", {"is_stock_item": 1, "stock_uom": "Nos"})

		if not frappe.db.exists("Item", "Test Extra Item 3"):
			make_item("Test Extra Item 3", {"is_stock_item": 1, "stock_uom": "Nos"})
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"is_default": 1,
				"item": item_code,
				"currency": "USD",
				"quantity": 1,
				"company": "_Test Company",
			}
		)

		for item in ["Test Extra Item 1", "Test Extra Item 2"]:
			item_doc = frappe.get_doc("Item", item)

			bom.append(
				"items",
				{
					"item_code": item,
					"qty": 1,
					"uom": item_doc.stock_uom,
					"stock_uom": item_doc.stock_uom,
					"rate": item_doc.valuation_rate,
				},
			)

		bom.append(
			"items",
			{
				"item_code": "Test Extra Item 3",
				"qty": 1,
				"uom": item_doc.stock_uom,
				"stock_uom": item_doc.stock_uom,
				"rate": 0,
				"sourced_by_supplier": 1,
			},
		)
		bom.insert(ignore_permissions=True)
		bom.update_cost()
		bom.submit()
		# test that sourced_by_supplier rate is zero even after updating cost
		self.assertEqual(bom.items[2].rate, 0)

		from erpnext.controllers.tests.test_subcontracting_controller import (
			get_subcontracting_order,
			make_service_item,
		)

		make_service_item("Subcontracted Service Item 1")
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 1,
				"rate": 100,
				"fg_item": item_code,
				"fg_item_qty": 1,
			},
		]
		# test in Subcontracting Order sourced_by_supplier is not added to Supplied Item
		sco = get_subcontracting_order(
			service_items=service_items, supplier_warehouse="_Test Warehouse 1 - _TC"
		)
		bom_items = sorted([d.item_code for d in bom.items if d.sourced_by_supplier != 1])
		supplied_items = sorted([d.rm_item_code for d in sco.supplied_items])
		self.assertEqual(bom_items, supplied_items)

	@timeout
	def test_bom_tree_representation(self):
		bom_tree = {
			"Assembly": {
				"SubAssembly1": {
					"ChildPart1": {},
					"ChildPart2": {},
				},
				"SubAssembly2": {"ChildPart3": {}},
				"SubAssembly3": {"SubSubAssy1": {"ChildPart4": {}}},
				"ChildPart5": {},
				"ChildPart6": {},
				"SubAssembly4": {"SubSubAssy2": {"ChildPart7": {}}},
			}
		}
		parent_bom = create_nested_bom(bom_tree, prefix="")
		created_tree = parent_bom.get_tree_representation()

		reqd_order = level_order_traversal(bom_tree)[1:]  # skip first item
		created_order = created_tree.level_order_traversal()

		self.assertEqual(len(reqd_order), len(created_order))

		for reqd_item, created_item in zip(reqd_order, created_order, strict=False):
			self.assertEqual(reqd_item, created_item.item_code)

	@timeout
	def test_generated_variant_bom(self):
		from erpnext.controllers.item_variant import create_variant

		template_item = make_item(
			"_TestTemplateItem",
			{
				"has_variants": 1,
				"attributes": [
					{"attribute": "Test Size"},
				],
			},
		)
		variant = create_variant(template_item.item_code, {"Test Size": "Large"})
		variant.insert(ignore_if_duplicate=True)

		bom_tree = {
			template_item.item_code: {
				"SubAssembly1": {
					"ChildPart1": {},
					"ChildPart2": {},
				},
				"ChildPart5": {},
			}
		}
		template_bom = create_nested_bom(bom_tree, prefix="")
		variant_bom = make_variant_bom(
			template_bom.name, template_bom.name, variant.item_code, variant_items=[]
		)
		variant_bom.save()

		reqd_order = template_bom.get_tree_representation().level_order_traversal()
		created_order = variant_bom.get_tree_representation().level_order_traversal()

		self.assertEqual(len(reqd_order), len(created_order))

		for reqd_item, created_item in zip(reqd_order, created_order, strict=False):
			self.assertEqual(reqd_item.item_code, created_item.item_code)
			self.assertEqual(reqd_item.qty, created_item.qty)
			self.assertEqual(reqd_item.exploded_qty, created_item.exploded_qty)

	@timeout
	def test_bom_recursion_1st_level(self):
		"""BOM should not allow BOM item again in child"""
		item_code = make_item(properties={"is_stock_item": 1}).name

		bom = frappe.new_doc("BOM")
		bom.company = "_Test Company"
		bom.item = item_code
		bom.append("items", frappe._dict(item_code=item_code))
		bom.save()
		with self.assertRaises(BOMRecursionError):
			bom.items[0].bom_no = bom.name
			bom.save()

	@timeout
	def test_bom_recursion_transitive(self):
		item1 = make_item(properties={"is_stock_item": 1}).name
		item2 = make_item(properties={"is_stock_item": 1}).name

		bom1 = frappe.new_doc("BOM")
		bom1.company = "_Test Company"
		bom1.item = item1
		bom1.append("items", frappe._dict(item_code=item2))
		bom1.save()

		bom2 = frappe.new_doc("BOM")
		bom2.company = "_Test Company"
		bom2.item = item2
		bom2.append("items", frappe._dict(item_code=item1))
		bom2.save()

		bom2.items[0].bom_no = bom1.name
		bom1.items[0].bom_no = bom2.name

		with self.assertRaises(BOMRecursionError):
			bom1.save()
			bom2.save()

	@timeout
	def test_bom_with_process_loss_item(self):
		fg_item_non_whole, fg_item_whole, bom_item = create_process_loss_bom_items()

		bom_doc = create_bom_with_process_loss_item(
			fg_item_non_whole, bom_item, scrap_qty=2, process_loss_percentage=110
		)
		#  PL can't be > 100
		self.assertRaises(frappe.ValidationError, bom_doc.submit)

		bom_doc = create_bom_with_process_loss_item(fg_item_whole, bom_item, process_loss_percentage=20)
		#  Items with whole UOMs can't be PL Items
		self.assertRaises(frappe.ValidationError, bom_doc.submit)

	@timeout
	def test_fg_item_not_allowed_in_secondary_items(self):
		fg_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name

		bom_doc = frappe.new_doc("BOM")
		bom_doc.item = fg_item
		bom_doc.quantity = 1
		bom_doc.company = "_Test Company"
		bom_doc.currency = "INR"
		bom_doc.append("items", {"item_code": rm_item, "qty": 1, "rate": 100.0})
		bom_doc.append(
			"secondary_items",
			{
				"item_code": fg_item,
				"secondary_item_type": "Additional Finished Good",
				"qty": 1,
				"cost_allocation_per": 10,
				"valuation_type": "% of Component Cost",
			},
		)

		# FG item of the BOM cannot also be a secondary item
		self.assertRaises(frappe.ValidationError, bom_doc.save)

	@timeout
	def test_duplicate_secondary_item_not_allowed(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 50}).name

		bom_doc = frappe.new_doc("BOM")
		bom_doc.item = fg_item
		bom_doc.quantity = 1
		bom_doc.company = "_Test Company"
		bom_doc.currency = "INR"
		bom_doc.append("items", {"item_code": rm_item, "qty": 1, "rate": 100.0})
		bom_doc.append(
			"secondary_items",
			{
				"item_code": scrap_item,
				"secondary_item_type": "Scrap",
				"qty": 1,
				"valuation_type": "Valuation Rate",
			},
		)
		bom_doc.append(
			"secondary_items",
			{
				"item_code": scrap_item,
				"secondary_item_type": "Scrap",
				"qty": 1,
				"valuation_type": "Valuation Rate",
			},
		)
		self.assertRaises(frappe.ValidationError, bom_doc.save)

		# the same item with a different type is a distinct secondary output
		bom_doc.secondary_items[1].secondary_item_type = "By-Product"
		bom_doc.save()

	@timeout
	def test_secondary_item_manual_cost(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		by_product = make_item(properties={"is_stock_item": 1}).name

		bom_doc = frappe.new_doc("BOM")
		bom_doc.item = fg_item
		bom_doc.quantity = 1
		bom_doc.company = "_Test Company"
		bom_doc.currency = "INR"
		bom_doc.append("items", {"item_code": rm_item, "qty": 10, "rate": 100.0})
		bom_doc.append(
			"secondary_items",
			{
				"item_code": by_product,
				"secondary_item_type": "By-Product",
				"qty": 1,
				"valuation_type": "Manual",
				"cost": 150,
			},
		)
		bom_doc.save()

		row = bom_doc.secondary_items[0]
		self.assertEqual(row.cost, 150)
		self.assertEqual(row.cost_allocation_per, 0)
		self.assertEqual(bom_doc.secondary_items_cost, 150)
		self.assertEqual(bom_doc.total_cost, 850)
		self.assertEqual(bom_doc.cost_allocation, 850)

		# a manual cost above the raw material cost would turn the finished good negative
		bom_doc.secondary_items[0].cost = 1100
		self.assertRaises(frappe.ValidationError, bom_doc.save)

	@timeout
	def test_secondary_items_cannot_mix_percentage_with_own_cost(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		scrap_item, by_product = (
			make_item(properties={"is_stock_item": 1, "valuation_rate": 50}).name for _ in range(2)
		)
		rows = {
			"% of Component Cost": {"cost_allocation_per": 10},
			"Valuation Rate": {},
			"Manual": {"cost": 30},
		}
		for valuation_types, is_allowed in (
			(("% of Component Cost", "Valuation Rate"), False),
			(("Manual", "% of Component Cost"), False),
			(("% of Component Cost", "% of Component Cost"), True),
			(("Valuation Rate", "Manual"), True),
		):
			with self.subTest(valuation_types=valuation_types):
				bom_doc = frappe.new_doc("BOM")
				bom_doc.update(
					{"item": fg_item, "quantity": 1, "company": "_Test Company", "currency": "INR"}
				)
				bom_doc.append("items", {"item_code": rm_item, "qty": 10, "rate": 100.0})
				for item_code, valuation_type in zip((scrap_item, by_product), valuation_types, strict=True):
					bom_doc.append(
						"secondary_items",
						{
							"item_code": item_code,
							"secondary_item_type": "Scrap",
							"qty": 1,
							"valuation_type": valuation_type,
							**rows[valuation_type],
						},
					)
				if is_allowed:
					bom_doc.save()
				else:
					self.assertRaisesRegex(frappe.ValidationError, "cannot mix", bom_doc.save)

	def test_secondary_item_valuation_rate_method(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 50}).name
		by_product = make_item(properties={"is_stock_item": 1}).name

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

		scrap_row = bom_doc.secondary_items[0]
		self.assertEqual(scrap_row.cost, 100)
		self.assertEqual(scrap_row.cost_allocation_per, 0)

		# the finished good takes what the valuation rate and manual rows leave
		self.assertEqual(bom_doc.raw_material_cost, 1000)
		self.assertEqual(bom_doc.secondary_items[1].cost, 90)
		self.assertEqual(bom_doc.cost_allocation_per, 100)
		self.assertEqual(bom_doc.cost_allocation, 810)
		self.assertEqual(bom_doc.secondary_items_cost, 190)
		self.assertEqual(bom_doc.total_cost, 810)

	@timeout
	def test_rm_rate_scoped_to_source_warehouse(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1}).name

		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		make_stock_entry(item_code=rm_item, target="_Test Warehouse 1 - _TC", qty=10, basic_rate=50)

		bom_doc = frappe.new_doc("BOM")
		bom_doc.item = fg_item
		bom_doc.quantity = 1
		bom_doc.company = "_Test Company"
		bom_doc.currency = "INR"
		bom_doc.append("items", {"item_code": rm_item, "qty": 1, "source_warehouse": "_Test Warehouse - _TC"})
		bom_doc.save()
		self.assertEqual(bom_doc.items[0].rate, 100)

		bom_doc.items[0].source_warehouse = None
		bom_doc.save()
		self.assertEqual(bom_doc.items[0].rate, 75)

		bom_doc.default_source_warehouse = "_Test Warehouse 1 - _TC"
		bom_doc.save()
		self.assertEqual(bom_doc.items[0].rate, 50)

	@timeout
	def test_secondary_item_rate_scoped_to_target_warehouse(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		scrap_item = make_item(properties={"is_stock_item": 1}).name

		make_stock_entry(item_code=scrap_item, target="_Test Warehouse - _TC", qty=10, basic_rate=40)
		make_stock_entry(item_code=scrap_item, target="_Test Warehouse 1 - _TC", qty=10, basic_rate=20)

		bom_doc = frappe.new_doc("BOM")
		bom_doc.item = fg_item
		bom_doc.quantity = 1
		bom_doc.company = "_Test Company"
		bom_doc.currency = "INR"
		bom_doc.default_target_warehouse = "_Test Warehouse - _TC"
		bom_doc.append("items", {"item_code": rm_item, "qty": 10, "rate": 100.0})
		bom_doc.append(
			"secondary_items",
			{
				"item_code": scrap_item,
				"secondary_item_type": "Scrap",
				"qty": 1,
				"valuation_type": "Valuation Rate",
			},
		)
		bom_doc.save()
		self.assertEqual(bom_doc.secondary_items[0].cost, 40)

		bom_doc.default_target_warehouse = None
		bom_doc.save()
		self.assertEqual(bom_doc.secondary_items[0].cost, 30)

	@timeout
	def test_secondary_item_valuation_rate_refreshed_on_update_cost(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 50}).name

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

		frappe.db.set_value("Item", scrap_item, "valuation_rate", 80)
		bom_doc.update_cost()
		bom_doc.reload()

		self.assertEqual(bom_doc.secondary_items[0].cost, 160)
		self.assertEqual(bom_doc.total_cost, 840)
		self.assertEqual(bom_doc.cost_allocation, 840)

	@timeout
	def test_bom_item_query(self):
		query = partial(
			item_query,
			doctype="Item",
			txt="",
			searchfield="name",
			start=0,
			page_len=20,
			filters={"is_stock_item": 1},
		)

		test_items = query(txt="_Test")
		filtered = query(txt="_Test Item 2")

		self.assertNotEqual(len(test_items), len(filtered), msg="Item filtering showing excessive results")
		self.assertTrue(0 < len(filtered) <= 3, msg="Item filtering showing excessive results")

	@timeout
	def test_bom_item_query_matches_item_code_colliding_with_another_barcode(self):
		item = make_item(
			"_Test BOM Query 2.5MM",
			{"is_stock_item": 1, "item_name": "_Test BOM Query Sheet", "description": "sheet"},
		)
		make_item(
			"_Test BOM Query Barcode Holder",
			{"is_stock_item": 1},
			barcode=f"90{item.name}90",
		)

		results = item_query(
			doctype="Item",
			txt=item.name,
			searchfield="name",
			start=0,
			page_len=20,
			filters={"is_stock_item": 1},
		)

		self.assertIn(item.name, [d[0] for d in results])

	@timeout
	def test_bom_item_query_with_operator_filters(self):
		item = make_item("_Test BOM Query Operator Filter", {"is_stock_item": 1})

		results = item_query(
			doctype="Item",
			txt=item.name,
			searchfield="name",
			start=0,
			page_len=20,
			filters={"is_stock_item": ["!=", 0], "has_variants": ["=", 0]},
		)

		self.assertIn(item.name, [d[0] for d in results])

	@timeout
	def test_exclude_exploded_items_from_bom(self):
		bom_no = get_default_bom()
		new_bom = frappe.copy_doc(frappe.get_doc("BOM", bom_no))
		for row in new_bom.items:
			if row.item_code == "_Test Item Home Desktop Manufactured":
				self.assertTrue(row.bom_no)
				row.do_not_explode = True

		new_bom.docstatus = 0
		new_bom.save()
		new_bom.load_from_db()

		for row in new_bom.items:
			if row.item_code == "_Test Item Home Desktop Manufactured" and row.do_not_explode:
				self.assertFalse(row.bom_no)

		new_bom.delete()

	@timeout
	def test_valid_transfer_defaults(self):
		bom_with_op = frappe.db.get_value(
			"BOM", {"item": "_Test FG Item 2", "with_operations": 1, "is_active": 1}
		)
		bom = frappe.copy_doc(frappe.get_doc("BOM", bom_with_op), ignore_no_copy=False)

		# test defaults
		bom.docstatus = 0
		bom.transfer_material_against = None
		bom.insert()
		self.assertEqual(bom.transfer_material_against, "Work Order")

		bom.reload()
		bom.transfer_material_against = None
		with self.assertRaises(frappe.ValidationError):
			bom.save()
		bom.reload()

		# test saner default
		bom.transfer_material_against = "Job Card"
		bom.with_operations = 0
		bom.save()
		self.assertEqual(bom.transfer_material_against, "Work Order")

		# test no value on existing doc
		bom.transfer_material_against = None
		bom.with_operations = 0
		bom.save()
		self.assertEqual(bom.transfer_material_against, "Work Order")
		bom.delete()

	@timeout
	def test_new_bom_with_operations_needs_operations_enabled(self):
		bom_with_operations = get_bom_with_operations()
		new_bom = frappe.copy_doc(bom_with_operations)
		new_bom.docstatus = 0
		bom_without_operations = frappe.copy_doc(bom_with_operations)
		bom_without_operations.docstatus = 0
		bom_without_operations.with_operations = 0

		with operations_and_job_cards_disabled():
			with self.assertRaisesRegex(frappe.ValidationError, "Enable Operations & Job Cards"):
				new_bom.insert()

			bom_without_operations.insert()

		self.assertFalse(bom_without_operations.operations)

	@timeout
	def test_existing_bom_with_operations_saves_after_operations_disabled(self):
		draft = frappe.copy_doc(get_bom_with_operations())
		draft.docstatus = 0
		draft.insert()

		with operations_and_job_cards_disabled():
			draft.save()
			self.assertTrue(draft.operations)

			draft.with_operations = 0
			draft.save()
			self.assertFalse(draft.operations)

			draft.with_operations = 1
			with self.assertRaisesRegex(frappe.ValidationError, "Enable Operations & Job Cards"):
				draft.save()

	@timeout
	def test_bom_name_length(self):
		"""test >140 char names"""
		bom_tree = {"x" * 140: {" ".join(["abc"] * 35): {}}}
		create_nested_bom(bom_tree, prefix="")

	@timeout
	def test_version_index(self):
		bom = frappe.new_doc("BOM")

		version_index_test_cases = [
			(1, []),
			(1, ["BOM#XYZ"]),
			(2, ["BOM/ITEM/001"]),
			(2, ["BOM-ITEM-001"]),
			(3, ["BOM-ITEM-001", "BOM-ITEM-002"]),
			(4, ["BOM-ITEM-001", "BOM-ITEM-002", "BOM-ITEM-003"]),
		]

		for expected_index, existing_boms in version_index_test_cases:
			with self.subTest():
				self.assertEqual(
					expected_index,
					bom.get_next_version_index(existing_boms),
					msg=f"Incorrect index for {existing_boms}",
				)

	@timeout
	def test_bom_versioning(self):
		bom_tree = {frappe.generate_hash(length=10): {frappe.generate_hash(length=10): {}}}
		bom = create_nested_bom(bom_tree, prefix="")
		self.assertEqual(int(bom.name.split("-")[-1]), 1)
		original_bom_name = bom.name

		bom.cancel()
		bom.reload()
		self.assertEqual(bom.name, original_bom_name)

		# create a new amendment
		amendment = frappe.copy_doc(bom)
		amendment.docstatus = 0
		amendment.amended_from = bom.name

		amendment.save()
		amendment.submit()
		amendment.reload()

		self.assertNotEqual(amendment.name, bom.name)
		# `origname-001-1` version
		self.assertEqual(int(amendment.name.split("-")[-1]), 1)
		self.assertEqual(int(amendment.name.split("-")[-2]), 1)

		# create a new version
		version = frappe.copy_doc(amendment)
		version.docstatus = 0
		version.amended_from = None
		version.save()
		self.assertNotEqual(amendment.name, version.name)
		self.assertEqual(int(version.name.split("-")[-1]), 2)

	@timeout
	def test_clear_inpection_quality(self):
		bom = frappe.copy_doc(self.globalTestRecords["BOM"][2], ignore_no_copy=True)
		bom.company = "_Test Company"
		bom.docstatus = 0
		bom.is_default = 0
		bom.quality_inspection_template = "_Test Quality Inspection Template"
		bom.inspection_required = 1
		bom.save()
		bom.reload()

		self.assertEqual(bom.quality_inspection_template, "_Test Quality Inspection Template")

		bom.inspection_required = 0
		bom.save()
		bom.reload()

		self.assertEqual(bom.quality_inspection_template, None)

	@timeout
	def test_bom_pricing_based_on_lpp(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		parent = frappe.generate_hash(length=10)
		child = frappe.generate_hash(length=10)
		bom_tree = {parent: {child: {}}}
		bom = create_nested_bom(bom_tree, prefix="")

		# add last purchase price
		make_purchase_receipt(item_code=child, rate=42)

		bom = frappe.copy_doc(bom)
		bom.docstatus = 0
		bom.amended_from = None
		bom.rm_cost_as_per = "Last Purchase Rate"
		bom.conversion_rate = 1
		bom.save()
		bom.submit()
		self.assertEqual(bom.items[0].rate, 42)

	@timeout
	def test_set_default_bom_for_item_having_single_bom(self):
		from erpnext.stock.doctype.item.test_item import make_item

		fg_item = make_item(properties={"is_stock_item": 1})
		bom_item = make_item(properties={"is_stock_item": 1})

		# Step 1: Create BOM
		bom = frappe.new_doc("BOM")
		bom.company = "_Test Company"
		bom.item = fg_item.item_code
		bom.quantity = 1
		bom.append(
			"items",
			{
				"item_code": bom_item.item_code,
				"qty": 1,
				"uom": bom_item.stock_uom,
				"stock_uom": bom_item.stock_uom,
				"rate": 100.0,
			},
		)
		bom.save()
		bom.submit()
		self.assertEqual(frappe.get_value("Item", fg_item.item_code, "default_bom"), bom.name)

		# Step 2: Uncheck is_active field
		bom.is_active = 0
		bom.save()
		bom.reload()
		self.assertIsNone(frappe.get_value("Item", fg_item.item_code, "default_bom"))

		# Step 3: Check is_active field
		bom.is_active = 1
		bom.save()
		bom.reload()
		self.assertEqual(frappe.get_value("Item", fg_item.item_code, "default_bom"), bom.name)

	@timeout
	def test_exploded_items_rate(self):
		rm_item = make_item(
			properties={"is_stock_item": 1, "valuation_rate": 99, "last_purchase_rate": 89}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name

		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		bom = make_bom(item=fg_item, raw_materials=[rm_item], currency="INR", do_not_save=True)

		bom.rm_cost_as_per = "Last Purchase Rate"
		bom.save()
		self.assertEqual(bom.items[0].base_rate, 89)
		self.assertEqual(bom.exploded_items[0].rate, bom.items[0].base_rate)

		bom.rm_cost_as_per = "Price List"
		bom.save()
		self.assertEqual(bom.items[0].base_rate, 0.0)
		self.assertEqual(bom.exploded_items[0].rate, bom.items[0].base_rate)

		bom.rm_cost_as_per = "Valuation Rate"
		bom.save()
		self.assertEqual(bom.items[0].base_rate, 99)
		self.assertEqual(bom.exploded_items[0].rate, bom.items[0].base_rate)

		bom.submit()
		self.assertEqual(bom.exploded_items[0].rate, bom.items[0].base_rate)

	@timeout
	def test_bom_cost_update_flag(self):
		rm_item = make_item(
			properties={"is_stock_item": 1, "valuation_rate": 99, "last_purchase_rate": 89}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name

		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		bom = make_bom(item=fg_item, raw_materials=[rm_item])

		create_stock_reconciliation(item_code=rm_item, warehouse="_Test Warehouse - _TC", qty=100, rate=600)

		bom.load_from_db()
		bom.update_cost()
		self.assertTrue(bom.flags.cost_updated)

		bom.load_from_db()
		bom.update_cost()
		self.assertFalse(bom.flags.cost_updated)

	def test_bom_with_service_item_cost(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 1000.0}).name

		service_item = make_item(properties={"is_stock_item": 0}).name

		fg_item = make_item(properties={"is_stock_item": 1}).name

		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		bom = make_bom(item=fg_item, raw_materials=[rm_item, service_item], do_not_save=True)
		bom.rm_cost_as_per = "Valuation Rate"

		for row in bom.items:
			if row.item_code == service_item:
				row.rate = 566.00
			else:
				row.rate = 800.00

		bom.save()

		for row in bom.items:
			if row.item_code == service_item:
				self.assertEqual(row.is_stock_item, 0)
				self.assertEqual(row.rate, 566.00)
			else:
				self.assertEqual(row.is_stock_item, 1)

	def test_do_not_include_manufacturing_and_fixed_items(self):
		from erpnext.manufacturing.doctype.bom.bom import item_query

		if not frappe.db.exists("Asset Category", "Computers-Test"):
			doc = frappe.get_doc({"doctype": "Asset Category", "asset_category_name": "Computers-Test"})
			doc.flags.ignore_mandatory = True
			doc.insert()

		for item_code, properties in {
			"_Test RM Item 1 Do Not Include In Manufacture": {
				"is_stock_item": 1,
				"include_item_in_manufacturing": 0,
			},
			"_Test RM Item 2 Fixed Asset Item": {
				"is_fixed_asset": 1,
				"is_stock_item": 0,
				"asset_category": "Computers-Test",
			},
			"_Test RM Item 3 Manufacture Item": {"is_stock_item": 1, "include_item_in_manufacturing": 1},
		}.items():
			make_item(item_code, properties)

		data = item_query(
			"Item",
			txt="_Test RM Item",
			searchfield="name",
			start=0,
			page_len=20000,
			filters={"include_item_in_manufacturing": 1, "is_fixed_asset": 0},
		)

		items = []
		for row in data:
			items.append(row[0])

		self.assertNotIn("_Test RM Item 1 Do Not Include In Manufacture", items)
		self.assertNotIn("_Test RM Item 2 Fixed Asset Item", items)
		self.assertIn("_Test RM Item 3 Manufacture Item", items)

	def test_bom_raw_materials_stock_uom(self):
		rm_item = make_item(
			properties={"is_stock_item": 1, "valuation_rate": 1000.0, "stock_uom": "Nos"}
		).name
		fg_item = make_item(properties={"is_stock_item": 1}).name

		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		bom = make_bom(item=fg_item, raw_materials=[rm_item], do_not_submit=True)
		for row in bom.items:
			self.assertEqual(row.stock_uom, "Nos")

		frappe.db.set_value("Item", rm_item, "stock_uom", "Kg")

		bom.items[0].qty = 2
		bom.save()

		for row in bom.items:
			self.assertEqual(row.stock_uom, "Kg")

	@timeout
	def test_track_semi_finished_goods_requires_finished_good_on_operations(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		fg_item = make_item(properties={"is_stock_item": 1}).name
		sfg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name
		make_workstation({"workstation": "_Test SFG Workstation"})
		for operation in ("_Test SFG Operation", "_Test SFG Final Operation"):
			make_operation({"operation": operation, "workstation": "_Test SFG Workstation"})

		bom = frappe.new_doc("BOM")
		bom.company = "_Test Company"
		bom.item = fg_item
		bom.quantity = 1
		bom.with_operations = 1
		bom.track_semi_finished_goods = 1
		bom.append(
			"operations",
			{
				"operation": "_Test SFG Operation",
				"workstation": "_Test SFG Workstation",
				"time_in_mins": 30,
			},
		)
		bom.append(
			"operations",
			{
				"operation": "_Test SFG Final Operation",
				"workstation": "_Test SFG Workstation",
				"time_in_mins": 30,
				"is_final_finished_good": 1,
			},
		)
		bom.append("items", {"item_code": rm_item, "qty": 1, "operation_row_id": 1})
		bom.append("items", {"item_code": sfg_item, "qty": 1, "operation_row_id": 2})

		# the first operation produces nothing derivable: no FG item, no BOM to take it from
		self.assertRaises(frappe.ValidationError, bom.insert)

		bom.operations[0].finished_good = sfg_item
		bom.insert()

		# the final operation's FG item is derived from the BOM's own item
		self.assertEqual(bom.operations[1].finished_good, fg_item)

	@timeout
	def test_add_raw_materials_when_item_is_used_by_another_operation(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		fg_item = make_item(properties={"is_stock_item": 1}).name
		sfg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name
		make_workstation({"workstation": "_Test SFG Workstation"})
		for operation in ("_Test SFG Operation", "_Test SFG Final Operation"):
			make_operation({"operation": operation, "workstation": "_Test SFG Workstation"})

		bom = frappe.new_doc("BOM")
		bom.company = "_Test Company"
		bom.item = fg_item
		bom.quantity = 1
		bom.with_operations = 1
		bom.track_semi_finished_goods = 1
		bom.append(
			"operations",
			{
				"operation": "_Test SFG Operation",
				"workstation": "_Test SFG Workstation",
				"time_in_mins": 30,
				"finished_good": sfg_item,
			},
		)
		bom.append(
			"operations",
			{
				"operation": "_Test SFG Final Operation",
				"workstation": "_Test SFG Workstation",
				"time_in_mins": 30,
				"is_final_finished_good": 1,
			},
		)
		bom.append("items", {"item_code": rm_item, "qty": 1, "operation_row_id": 1})
		bom.append("items", {"item_code": sfg_item, "qty": 1, "operation_row_id": 2})
		bom.insert()

		def rows_for(item_code, operation_row_id):
			return [
				row
				for row in bom.items
				if row.item_code == item_code and cint(row.operation_row_id) == operation_row_id
			]

		# the item already used by operation 1 gets its own new row under operation 2
		bom.add_raw_materials(2, [{"item_code": rm_item, "qty": 3}])
		self.assertEqual(len(rows_for(rm_item, 2)), 1)
		self.assertEqual(flt(rows_for(rm_item, 2)[0].qty), 3.0)
		self.assertEqual(flt(rows_for(rm_item, 1)[0].qty), 1.0)

		# adding it again for the same operation updates the row instead of stacking another
		bom.add_raw_materials(2, [{"item_code": rm_item, "qty": 5}])
		self.assertEqual(len(rows_for(rm_item, 2)), 1)
		self.assertEqual(flt(rows_for(rm_item, 2)[0].qty), 5.0)

	@timeout
	def test_semi_finished_good_made_in_the_bom_adds_no_raw_material_cost(self):
		items = make_semi_finished_goods_items()
		bom = make_semi_finished_goods_bom(
			items, [(items.rm, 3, 1), (items.sfg, 1, 2), (items.packing, 3, 2)]
		)

		self.assertAlmostEqual(bom.raw_material_cost, 392.34)

		bom.track_semi_finished_goods = 0
		bom.save()
		self.assertAlmostEqual(bom.raw_material_cost, 1379.99)

	@timeout
	def test_reworked_stock_keeps_its_raw_material_cost(self):
		items = make_semi_finished_goods_items()
		bom = make_semi_finished_goods_bom(
			items, [(items.rm, 3, 1), (items.sfg, 1, 1), (items.sfg, 1, 2), (items.fg, 1, 2)]
		)

		# stock of the item an operation makes itself, and of the finished good, still costs
		self.assertAlmostEqual(bom.raw_material_cost, 370.35 + 987.65 + 55.55)

	@timeout
	def test_operation_bom_materials_expand_on_single_pass_submit(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		fg_item = make_item(properties={"is_stock_item": 1}).name
		sfg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name
		make_workstation({"workstation": "_Test SFG Workstation"})
		for operation in ("_Test SFG Operation", "_Test SFG Final Operation"):
			make_operation({"operation": operation, "workstation": "_Test SFG Workstation"})

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg_item, quantity=1)
		sfg_bom.append("items", {"item_code": rm_item, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		bom = frappe.new_doc("BOM")
		bom.company = "_Test Company"
		bom.item = fg_item
		bom.quantity = 1
		bom.with_operations = 1
		bom.track_semi_finished_goods = 1
		bom.append(
			"operations",
			{
				"operation": "_Test SFG Operation",
				"workstation": "_Test SFG Workstation",
				"time_in_mins": 30,
				"bom_no": sfg_bom.name,
			},
		)
		bom.append(
			"operations",
			{
				"operation": "_Test SFG Final Operation",
				"workstation": "_Test SFG Workstation",
				"time_in_mins": 30,
				"is_final_finished_good": 1,
			},
		)
		bom.append("items", {"item_code": sfg_item, "qty": 1, "operation_row_id": 2})
		bom.submit()

		self.assertEqual(bom.docstatus, 1)
		self.assertEqual(bom.operations[0].finished_good, sfg_item)
		self.assertTrue(
			any(row.item_code == rm_item and cint(row.operation_row_id) == 1 for row in bom.items)
		)

	@timeout
	def test_percentage_based_component_quantities(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm1 = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name
		rm2 = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name
		rm3 = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name

		bom = frappe.new_doc("BOM")
		bom.company = "_Test Company"
		bom.item = fg_item
		bom.quantity = 200
		bom.set_qty_based_on_percentage = 1
		bom.append("items", {"item_code": rm1, "percentage": 40, "qty": 1})
		bom.append("items", {"item_code": rm2, "percentage": 35, "qty": 1})
		bom.append("items", {"item_code": rm3, "is_balance_item": 1, "qty": 1})
		bom.insert()

		self.assertEqual(flt(bom.items[0].qty), 80)
		self.assertEqual(flt(bom.items[1].qty), 70)
		self.assertEqual(flt(bom.items[2].percentage), 25)
		self.assertEqual(flt(bom.items[2].qty), 50)

	@timeout
	def test_percentage_total_must_be_100(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm1 = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name
		rm2 = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name

		bom = frappe.new_doc("BOM")
		bom.company = "_Test Company"
		bom.item = fg_item
		bom.quantity = 100
		bom.set_qty_based_on_percentage = 1
		bom.append("items", {"item_code": rm1, "percentage": 40, "qty": 1})
		bom.append("items", {"item_code": rm2, "percentage": 30, "qty": 1})

		self.assertRaises(frappe.ValidationError, bom.insert)

		bom.items[1].percentage = 0
		self.assertRaises(frappe.ValidationError, bom.insert)

		bom.items[1].percentage = 60
		bom.with_operations = 1
		bom.track_semi_finished_goods = 1
		self.assertRaisesRegex(frappe.ValidationError, "Produce Item per Operation", bom.insert)

	@timeout
	def test_final_operation_must_produce_the_bom_item(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		fg_item = make_item(properties={"is_stock_item": 1}).name
		sfg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name
		make_workstation({"workstation": "_Test SFG Workstation"})
		for operation in ("_Test SFG Operation", "_Test SFG Final Operation"):
			make_operation({"operation": operation, "workstation": "_Test SFG Workstation"})

		bom = frappe.new_doc("BOM")
		bom.company = "_Test Company"
		bom.item = fg_item
		bom.quantity = 1
		bom.with_operations = 1
		bom.track_semi_finished_goods = 1
		bom.append(
			"operations",
			{
				"operation": "_Test SFG Operation",
				"workstation": "_Test SFG Workstation",
				"time_in_mins": 30,
				"finished_good": sfg_item,
			},
		)
		bom.append(
			"operations",
			{
				"operation": "_Test SFG Final Operation",
				"workstation": "_Test SFG Workstation",
				"time_in_mins": 30,
				"is_final_finished_good": 1,
				"finished_good": sfg_item,
			},
		)
		bom.append("items", {"item_code": rm_item, "qty": 1, "operation_row_id": 1})
		bom.append("items", {"item_code": sfg_item, "qty": 1, "operation_row_id": 2})

		# the final operation claims to produce the semi FG, not this BOM's item
		self.assertRaises(frappe.ValidationError, bom.insert)

		bom.operations[1].finished_good = fg_item
		bom.insert()

	def test_update_cost_saves_the_stored_bom_not_the_posted_one(self):
		import json

		from frappe.handler import run_doc_method

		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_item("_Test BOM Posted RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item("_Test BOM Posted FG", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], do_not_submit=True)

		posted = bom.as_dict()
		posted["quantity"] = 50
		posted["items"][0]["qty"] = 999
		posted["items"][0]["rate"] = 0

		frappe.local.request = frappe._dict(method="POST")
		self.addCleanup(delattr, frappe.local, "request")

		def call_update_cost():
			frappe.local.response = frappe._dict(docs=[])
			run_doc_method(
				"update_cost",
				docs=json.dumps(posted, default=str),
				args=json.dumps({"update_parent": True, "save": True, "from_child_bom": False}),
			)

		with self.set_user(make_user_with_roles("bom-stock-reader@example.com", "Stock User")):
			self.assertRaises(frappe.PermissionError, call_update_cost)

		call_update_cost()
		self.assertEqual(frappe.db.get_value("BOM", bom.name, "quantity"), 1)
		self.assertEqual(frappe.db.get_value("BOM Item", {"parent": bom.name}, "qty"), 1)

	def test_get_routing_checks_routing_read_permission(self):
		from erpnext.manufacturing.doctype.routing.test_routing import create_routing

		routing = create_routing(
			routing_name="_Test BOM Routing Read",
			operations=[
				{"operation": "_Test Operation 1", "workstation": "_Test Workstation 1", "time_in_mins": 45}
			],
		)

		def new_bom_with_routing():
			bom = frappe.new_doc("BOM")
			bom.update(
				{
					"item": "_Test FG Item",
					"company": "_Test Company",
					"quantity": 1,
					"currency": "INR",
					"conversion_rate": 1,
					"with_operations": 1,
					"routing": routing.name,
				}
			)
			return bom

		bom = new_bom_with_routing()
		with self.set_user(make_user_with_roles("bom-routing-stock-user@example.com", "Stock User")):
			self.assertRaises(frappe.PermissionError, bom.get_routing)
		self.assertFalse(bom.operations)

		bom = new_bom_with_routing()
		with self.set_user(make_user_with_roles("bom-routing-maker@example.com", "Manufacturing User")):
			bom.get_routing()
		self.assertEqual(
			[(row.operation, row.time_in_mins) for row in bom.operations], [("_Test Operation 1", 45)]
		)

	def test_routing_change_replaces_operations(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.routing.test_routing import create_routing

		first, second = (
			create_routing(
				routing_name="_Test BOM Routing Change",
				operations=[
					{
						"operation": "_Test Operation 1",
						"workstation": "_Test Workstation 1",
						"time_in_mins": mins,
					}
				],
			)
			for mins in (45, 90)
		)
		bom = make_bom(
			item="_Test FG Item",
			raw_materials=["_Test Item"],
			routing=first.name,
			with_operations=1,
			do_not_submit=True,
		)
		bom.operations[0].hour_rate = 100 / 3
		bom.save()

		# more decimals than stored and a number sent as a string are not edits
		bom.routing = second.name
		bom.operations[0].time_in_mins = "45"
		bom.track_semi_finished_goods = 1
		bom.save()

		self.assertEqual(
			[(row.time_in_mins, row.finished_good, row.is_final_finished_good) for row in bom.operations],
			[(90, "_Test FG Item", 1)],
		)

		bom.routing = first.name
		bom.operations[0].time_in_mins = 30
		bom.save()

		self.assertEqual([row.time_in_mins for row in bom.operations], [30])

	def test_bom_tree_returns_item_image_as_stored(self):
		from erpnext.manufacturing.doctype.bom.mapper import get_children
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		image = "/files/bom tree <b>part</b>'s photo.png"
		raw_material = make_item("_Test BOM Tree Image RM", {"is_stock_item": 1, "image": image}).name
		plain_material = make_item("_Test BOM Tree Plain RM", {"is_stock_item": 1}).name
		finished_good = make_item("_Test BOM Tree Image FG", {"is_stock_item": 1}).name
		bom = make_bom(item=finished_good, raw_materials=[raw_material, plain_material])

		images = {row.item_code: row.image for row in get_children(doctype="BOM", parent=bom.name)}
		self.assertEqual(images, {raw_material: image, plain_material: None})

	def test_update_cost_without_save_writes_nothing(self):
		import json

		from frappe.handler import run_doc_method

		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_item("_Test BOM Preview RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item("_Test BOM Preview FG", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], with_operations=1, do_not_save=True)
		bom.append(
			"operations",
			{"operation": "_Test Operation 1", "workstation": "_Test Workstation 1", "time_in_mins": 60},
		)
		bom.insert()

		posted = bom.as_dict()
		posted["operations"][0]["time_in_mins"] = 999

		frappe.local.request = frappe._dict(method="POST")
		self.addCleanup(delattr, frappe.local, "request")
		frappe.local.response = frappe._dict(docs=[])
		with self.set_user(make_user_with_roles("bom-preview-reader@example.com", "Stock User")):
			run_doc_method(
				"update_cost",
				docs=json.dumps(posted, default=str),
				args=json.dumps({"update_parent": False, "save": False, "from_child_bom": True}),
			)

		self.assertEqual(frappe.db.get_value("BOM Operation", {"parent": bom.name}, "time_in_mins"), 60)

	def test_price_list_rate_conversion_applies_only_to_price_list_rates(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		price_list = make_usd_buying_price_list(80)
		rm_item = make_item("_Test BOM USD RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		scrap_item = make_item("_Test BOM USD Scrap", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		sub_item = make_item("_Test BOM USD Sub", {"is_stock_item": 1}).name
		fg_item = make_item("_Test BOM USD FG", {"is_stock_item": 1}).name
		make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=800)
		make_stock_entry(item_code=scrap_item, target="_Test Warehouse - _TC", qty=10, basic_rate=80)
		frappe.get_doc(
			{"doctype": "Item Price", "item_code": rm_item, "price_list": price_list, "price_list_rate": 10}
		).insert()

		sub_bom = make_usd_bom(sub_item, [{"item_code": rm_item, "qty": 1}])
		self.assertEqual(sub_bom.total_cost, 10)

		bom = make_usd_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}, {"item_code": sub_item, "qty": 1, "bom_no": sub_bom.name}],
			rm_cost_as_per="Price List",
			buying_price_list=price_list,
			price_list_currency="USD",
			plc_conversion_rate=80,
			secondary_items=[
				{
					"item_code": scrap_item,
					"qty": 1,
					"uom": "Kg",
					"secondary_item_type": "Scrap",
					"valuation_type": "Valuation Rate",
				}
			],
		)

		self.assertEqual([row.rate for row in bom.items], [10, 10])
		self.assertEqual(bom.secondary_items[0].cost, 1)
		self.assertEqual(bom.total_cost, 19)

	def test_price_list_currency_and_rate_are_set_on_the_server(self):
		price_list = make_usd_buying_price_list(80)
		rm_item = make_item("_Test BOM USD Server RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		frappe.get_doc(
			{"doctype": "Item Price", "item_code": rm_item, "price_list": price_list, "price_list_rate": 10}
		).insert()

		bom = make_usd_bom(
			make_item("_Test BOM USD Server FG", {"is_stock_item": 1}).name,
			[{"item_code": rm_item, "qty": 1}],
			rm_cost_as_per="Price List",
			buying_price_list=price_list,
		)
		self.assertEqual((bom.price_list_currency, bom.plc_conversion_rate), ("USD", 80))
		self.assertEqual(bom.items[0].rate, 10)

		switched = make_usd_bom(
			make_item("_Test BOM USD Switched FG", {"is_stock_item": 1}).name,
			[{"item_code": rm_item, "qty": 1}],
		)
		switched.rm_cost_as_per = "Price List"
		switched.buying_price_list = price_list
		switched.save()
		switched.update_cost()
		switched.reload()
		self.assertEqual(switched.plc_conversion_rate, 80)
		self.assertEqual(switched.items[0].rate, 10)

	def test_exploded_items_use_the_current_stock_qty(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_box_item("_Test BOM Box RM")
		fg_item = make_item("_Test BOM Box FG", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], do_not_save=True)
		bom.items[0].update({"qty": 2, "uom": "Box", "conversion_factor": 12, "stock_qty": None})
		bom.insert()
		self.assertEqual(bom.exploded_items[0].stock_qty, 24)

		bom.items[0].qty = 3
		bom.save()
		self.assertEqual(bom.items[0].stock_qty, 36)
		self.assertEqual(bom.exploded_items[0].stock_qty, 36)

	def test_variant_bom_keeps_qty_per_unit_of_the_template(self):
		from erpnext.controllers.item_variant import create_variant
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		template_item = make_item(
			"_TestTemplateItem", {"has_variants": 1, "attributes": [{"attribute": "Test Size"}]}
		)
		variant = create_variant(template_item.item_code, {"Test Size": "Large"})
		variant.insert(ignore_if_duplicate=True)
		rm_item = make_item("_Test Variant BOM RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		template_rm = make_item(
			"_Test Variant BOM Template RM", {"has_variants": 1, "attributes": [{"attribute": "Test Size"}]}
		)
		rm_variant = create_variant(template_rm.item_code, {"Test Size": "Large"})
		rm_variant.insert(ignore_if_duplicate=True)

		template_bom = make_bom(
			item=template_item.item_code, raw_materials=[rm_item], quantity=10, rm_qty=20, do_not_save=True
		)
		template_bom.append("items", {"item_code": template_rm.item_code, "qty": 30})
		template_bom.insert()
		template_bom.submit()

		variant_bom = make_variant_bom(
			template_bom.name,
			template_bom.name,
			variant.item_code,
			variant_items=[
				{"item_code": template_rm.item_code, "variant_item_code": rm_variant.item_code, "qty": 3}
			],
		)
		variant_bom.save()

		per_unit = {row.item_code: row.qty / variant_bom.quantity for row in variant_bom.items}
		self.assertEqual(per_unit, {rm_item: 2, rm_variant.item_code: 3})

	def test_variant_bom_keeps_the_template_row_uom(self):
		data = make_template_bom_with_box_row()
		variant_items = [
			{"item_code": data.template_rm, "variant_item_code": data.rm_variant, "qty": 2, "uom": "Box"}
		]
		variant_bom = make_variant_bom(data.bom, data.bom, data.variant, variant_items=variant_items)

		row = variant_bom.items[0]
		self.assertEqual(
			(row.item_code, row.qty, row.uom, row.conversion_factor), (data.rm_variant, 2, "Box", 10)
		)
		self.assertEqual((row.stock_qty, row.rate, row.amount), (20, 50, 100))

		variant_bom.save()
		row = variant_bom.items[0]
		self.assertEqual((row.qty, row.uom, row.stock_qty, row.rate, row.amount), (2, "Box", 20, 50, 100))

	def test_operating_cost_from_sub_assemblies_covers_the_whole_tree(self):
		from erpnext.manufacturing.doctype.bom.services.operations_cost import (
			get_op_cost_from_sub_assemblies,
		)
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_item("_Test Op Tree RM", {"is_stock_item": 1, "valuation_rate": 10}).name
		leaf, mid, top = (
			make_item(f"_Test Op Tree {name}", {"is_stock_item": 1}).name for name in ("Leaf", "Mid", "Top")
		)
		make_bom(item=leaf, raw_materials=[rm_item], operating_cost_per_bom_quantity=30, currency="INR")
		make_bom(item=mid, raw_materials=[leaf], operating_cost_per_bom_quantity=20, currency="INR")
		top_bom = make_bom(
			item=top, raw_materials=[mid], rm_qty=2, operating_cost_per_bom_quantity=10, currency="INR"
		)

		self.assertEqual(get_op_cost_from_sub_assemblies(top_bom.name), 110)

	def test_operating_cost_from_sub_assemblies_is_in_company_currency(self):
		from erpnext.manufacturing.doctype.bom.services.operations_cost import (
			get_op_cost_from_sub_assemblies,
		)

		rm_item = make_item("_Test Op Tree USD RM", {"is_stock_item": 1, "valuation_rate": 10}).name
		sub_item = make_item("_Test Op Tree USD Sub", {"is_stock_item": 1}).name
		fg_item = make_item("_Test Op Tree USD FG", {"is_stock_item": 1}).name
		sub_bom = make_usd_bom(
			sub_item,
			[{"item_code": rm_item, "qty": 1}],
			fg_based_operating_cost=1,
			operating_cost_per_bom_quantity=10,
		)
		top_bom = make_usd_bom(
			fg_item,
			[{"item_code": sub_item, "qty": 1, "bom_no": sub_bom.name}],
			fg_based_operating_cost=1,
			operating_cost_per_bom_quantity=1,
		)

		self.assertEqual(get_op_cost_from_sub_assemblies(top_bom.name), 880)

	def test_operating_cost_from_sub_assemblies_of_another_company(self):
		from erpnext.manufacturing.doctype.bom.services.operations_cost import (
			get_op_cost_from_sub_assemblies,
		)

		rm_item = make_item("_Test Op Tree Group RM", {"is_stock_item": 1, "valuation_rate": 10}).name
		sub_item = make_item("_Test Op Tree Group Sub", {"is_stock_item": 1}).name
		fg_item = make_item("_Test Op Tree Group FG", {"is_stock_item": 1}).name
		sub_bom = make_usd_bom(
			sub_item,
			[{"item_code": rm_item, "qty": 1}],
			fg_based_operating_cost=1,
			operating_cost_per_bom_quantity=10,
		)
		top_bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company 1",
				"currency": "USD",
				"quantity": 1,
				"rm_cost_as_per": "Valuation Rate",
				"fg_based_operating_cost": 1,
				"operating_cost_per_bom_quantity": 1,
				"items": [{"item_code": sub_item, "qty": 1, "bom_no": sub_bom.name}],
			}
		)
		top_bom.insert()
		top_bom.submit()

		self.assertEqual(top_bom.conversion_rate, 1)
		self.assertEqual(get_op_cost_from_sub_assemblies(top_bom.name), 11)

	def test_bom_cannot_be_reactivated_with_an_inactive_sub_assembly_bom(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_item("_Test Reactivate RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		sub_item = make_item("_Test Reactivate Sub", {"is_stock_item": 1}).name
		fg_item = make_item("_Test Reactivate FG", {"is_stock_item": 1}).name
		sub_bom = make_bom(item=sub_item, raw_materials=[rm_item])
		parent = make_bom(item=fg_item, raw_materials=[sub_item])

		for bom, active in ((parent, 0), (sub_bom, 0)):
			bom.reload()
			bom.is_active = active
			bom.save()

		parent.reload()
		parent.is_active = 1
		self.assertRaisesRegex(frappe.ValidationError, "are not active", parent.save)

	def test_sub_assembly_cost_is_per_good_unit_after_process_loss(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_item(
			"_Test Loss RM", {"is_stock_item": 1, "valuation_rate": 100, "stock_uom": "Kg"}
		).name
		sub_item = make_item("_Test Loss Sub", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		fg_item = make_item("_Test Loss FG", {"is_stock_item": 1}).name
		sub_bom = make_bom(
			item=sub_item, raw_materials=[rm_item], quantity=10, rm_qty=10, process_loss_percentage=10
		)
		self.assertEqual(sub_bom.process_loss_qty, 1)

		parent = make_bom(item=fg_item, raw_materials=[sub_item])
		self.assertAlmostEqual(parent.items[0].rate, sub_bom.total_cost / 9, places=2)

	def test_exploded_items_cover_sub_assembly_process_loss(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_item("_Test Explosion Loss RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		sub_item = make_item("_Test Explosion Loss Sub", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		fg_item = make_item("_Test Explosion Loss FG", {"is_stock_item": 1}).name
		make_bom(item=sub_item, raw_materials=[rm_item], process_loss_percentage=20)
		parent = make_bom(item=fg_item, raw_materials=[sub_item])

		self.assertEqual([(row.item_code, row.stock_qty) for row in parent.exploded_items], [(rm_item, 1.25)])

	def test_exploded_items_ignore_phantom_process_loss(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_item("_Test Phantom Loss RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		phantom_item = make_item("_Test Phantom Loss Phantom", {"is_stock_item": 0, "stock_uom": "Kg"}).name
		fg_item = make_item("_Test Phantom Loss FG", {"is_stock_item": 1}).name
		phantom_bom = make_bom(
			item=phantom_item, raw_materials=[rm_item], process_loss_percentage=20, do_not_save=True
		)
		phantom_bom.is_phantom_bom = 1
		phantom_bom.submit()
		parent = make_bom(item=fg_item, raw_materials=[phantom_item])

		self.assertEqual([(row.item_code, row.stock_qty) for row in parent.exploded_items], [(rm_item, 1)])

	def test_cancelling_the_default_bom_promotes_another_active_bom(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_item("_Test Default BOM RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item("_Test Default BOM FG", {"is_stock_item": 1}).name
		first = make_bom(item=fg_item, raw_materials=[rm_item])
		second = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2, do_not_save=True)
		second.is_default = 0
		second.insert()
		second.submit()
		self.assertEqual(frappe.db.get_value("Item", fg_item, "default_bom"), first.name)

		first.reload()
		first.cancel()
		self.assertEqual(frappe.db.get_value("Item", fg_item, "default_bom"), second.name)
		self.assertEqual(frappe.db.get_value("BOM", second.name, "is_default"), 1)

	def test_bom_used_in_another_boms_operation_cannot_be_deactivated(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		rm_item = make_item("_Test Op Link RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		sub_item = make_item("_Test Op Link Sub", {"is_stock_item": 1}).name
		fg_item = make_item("_Test Op Link FG", {"is_stock_item": 1}).name
		make_workstation({"workstation": "_Test Op Link Workstation"})
		make_operation({"operation": "_Test Op Link Operation", "workstation": "_Test Op Link Workstation"})
		sub_bom = make_bom(item=sub_item, raw_materials=[rm_item])

		parent = frappe.new_doc("BOM", company="_Test Company", item=fg_item, quantity=1)
		parent.with_operations = 1
		parent.track_semi_finished_goods = 1
		operation = {
			"operation": "_Test Op Link Operation",
			"workstation": "_Test Op Link Workstation",
			"time_in_mins": 10,
		}
		parent.append(
			"operations", dict(operation, finished_good=sub_item, bom_no=sub_bom.name, finished_good_qty=1)
		)
		parent.append("operations", dict(operation, finished_good=fg_item, is_final_finished_good=1))
		parent.append("items", {"item_code": sub_item, "qty": 1, "operation_row_id": 2, "do_not_explode": 1})
		parent.insert()
		parent.submit()

		sub_bom.reload()
		sub_bom.is_active = 0
		self.assertRaisesRegex(frappe.ValidationError, "linked with other BOMs", sub_bom.save)

	def test_make_in_stages_lists_every_step_problem_together(self):
		fg_item, sfg_item, rm_item = make_stage_items()
		bom = make_stage_bom(
			fg_item,
			[
				{"operation": "_Test SFG Operation"},
				{
					"operation": "_Test SFG Final Operation",
					"is_final_finished_good": 1,
					"finished_good": sfg_item,
				},
			],
		)
		bom.append("items", {"item_code": rm_item, "qty": 1, "operation_row_id": 1})

		with self.assertRaises(frappe.ValidationError) as error:
			bom.insert()

		self.assertIn("Step 1", str(error.exception))
		self.assertIn("Step 2", str(error.exception))

	def test_make_in_stages_ticks_the_last_step_by_default(self):
		fg_item, sfg_item, rm_item = make_stage_items()
		bom = make_stage_bom(
			fg_item,
			[
				{"operation": "_Test SFG Operation", "finished_good": sfg_item},
				{"operation": "_Test SFG Final Operation"},
			],
		)
		bom.append("items", {"item_code": rm_item, "qty": 1, "operation_row_id": 1})
		bom.append("items", {"item_code": sfg_item, "qty": 1, "operation_row_id": 2})
		bom.insert()

		self.assertEqual(bom.operations[1].is_final_finished_good, 1)
		self.assertEqual(bom.operations[1].finished_good, fg_item)
		self.assertEqual(bom.operations[0].is_final_finished_good, 0)

	def test_make_in_stages_submit_lists_steps_without_raw_materials(self):
		fg_item, sfg_item, rm_item = make_stage_items()
		bom = make_stage_bom(
			fg_item,
			[
				{"operation": "_Test SFG Operation", "finished_good": sfg_item},
				{"operation": "_Test SFG Final Operation", "is_final_finished_good": 1},
			],
		)
		bom.append("items", {"item_code": rm_item, "qty": 1, "operation_row_id": 1})
		bom.insert()

		self.assertRaisesRegex(
			frappe.ValidationError, f"Step 2.*Add Raw Materials.*output item.*{fg_item}", bom.submit
		)

	def test_changing_step_bom_replaces_its_raw_materials(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		fg_item, sfg_item, first_rm = make_stage_items()
		second_rm = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name
		first_bom = make_bom(item=sfg_item, raw_materials=[first_rm])
		second_bom = make_bom(item=sfg_item, raw_materials=[second_rm])

		bom = make_stage_bom(
			fg_item,
			[
				{"operation": "_Test SFG Operation", "bom_no": first_bom.name},
				{"operation": "_Test SFG Final Operation", "is_final_finished_good": 1},
			],
		)
		bom.append("items", {"item_code": sfg_item, "qty": 1, "operation_row_id": 2})
		bom.insert()
		self.assertEqual(get_step_items(bom, 1), [first_rm])

		bom.operations[0].bom_no = second_bom.name
		bom.save()

		self.assertEqual(get_step_items(bom, 1), [second_rm])
		self.assertEqual(get_step_items(bom, 2), [sfg_item])

	def test_saving_keeps_edits_to_materials_imported_for_a_changed_step_bom(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		fg_item, sfg_item, first_rm = make_stage_items()
		second_rm = make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name
		first_bom = make_bom(item=sfg_item, raw_materials=[first_rm])
		second_bom = make_bom(item=sfg_item, raw_materials=[second_rm])

		bom = make_stage_bom(
			fg_item,
			[
				{"operation": "_Test SFG Operation", "bom_no": first_bom.name},
				{"operation": "_Test SFG Final Operation", "is_final_finished_good": 1},
			],
		)
		bom.append("items", {"item_code": sfg_item, "qty": 1, "operation_row_id": 2})
		bom.insert()

		bom.operations[0].bom_no = second_bom.name
		bom.add_materials_from_bom(sfg_item, second_bom.name, 1, replace=True)
		next(row for row in bom.items if row.item_code == second_rm).qty = 5
		bom.save()

		step_items = [(row.item_code, row.qty) for row in bom.items if row.operation_row_id == 1]
		self.assertEqual(step_items, [(second_rm, 5)])

	def test_materials_imported_for_a_step_bom_are_in_stock_uom(self):
		fg_item, sfg_item, _ = make_stage_items()
		raw_material = make_item(
			properties={"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 12}]}
		).name
		step_bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"company": "_Test Company",
				"item": sfg_item,
				"quantity": 1,
				"items": [{"item_code": raw_material, "qty": 1, "uom": "Box"}],
			}
		)
		step_bom.insert()
		step_bom.submit()

		bom = make_stage_bom(
			fg_item,
			[
				{"operation": "_Test SFG Operation", "bom_no": step_bom.name},
				{"operation": "_Test SFG Final Operation", "is_final_finished_good": 1},
			],
		)
		bom.append("items", {"item_code": sfg_item, "qty": 1, "operation_row_id": 2})
		bom.insert()

		row = next(row for row in bom.items if row.item_code == raw_material)
		self.assertEqual((row.qty, row.conversion_factor, row.stock_qty), (12, 1, 12))

	def test_sub_bom_that_only_consumes_the_row_item_is_rejected(self):
		raw_material = make_item(properties={"is_stock_item": 1}).name
		sub_assembly = make_item(properties={"is_stock_item": 1}).name
		sub_bom = make_usd_bom(sub_assembly, [{"item_code": raw_material, "qty": 1}])

		with self.assertRaisesRegex(frappe.ValidationError, "does not belong to Item"):
			make_usd_bom(
				make_item(properties={"is_stock_item": 1}).name,
				[{"item_code": raw_material, "qty": 1, "bom_no": sub_bom.name}],
			)

	def test_valuation_rate_from_source_warehouse_without_bin(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 0}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=rm_item, qty=10, rate=50, target="_Test Warehouse - _TC")

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company",
				"currency": "INR",
				"rm_cost_as_per": "Valuation Rate",
				"items": [{"item_code": rm_item, "qty": 1, "source_warehouse": "_Test Warehouse 1 - _TC"}],
			}
		).insert()

		# the source warehouse has no Inventory Level, so the last valuation rate is used
		self.assertEqual(bom.items[0].rate, 50)

	def test_valuation_rate_ignores_stock_of_other_company(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 5}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=rm_item, qty=10, rate=70, target="Stores - _TC1", company="_Test Company 1"
		)

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company",
				"currency": "INR",
				"rm_cost_as_per": "Valuation Rate",
				"items": [{"item_code": rm_item, "qty": 1}],
			}
		).insert()

		self.assertEqual(bom.items[0].rate, 5)

	def test_exploded_item_used_at_two_rates_merges_at_weighted_rate(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		rm_item = make_item(properties={"is_stock_item": 1}).name
		sub_item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=rm_item, qty=100, rate=10, target="_Test Warehouse - _TC")
		make_stock_entry(item_code=rm_item, qty=10, rate=50, target="_Test Warehouse 1 - _TC")
		sub_bom = make_bom(item=sub_item, raw_materials=[rm_item], currency="INR", do_not_save=True)
		sub_bom.items[0].source_warehouse = "_Test Warehouse - _TC"
		sub_bom.insert()
		sub_bom.submit()

		bom = make_bom(
			item=make_item(properties={"is_stock_item": 1}).name,
			raw_materials=[rm_item],
			currency="INR",
			do_not_save=True,
		)
		bom.items[0].source_warehouse = "_Test Warehouse 1 - _TC"
		bom.append("items", {"item_code": sub_item, "qty": 1, "bom_no": sub_bom.name})
		bom.insert()
		bom.submit()
		self.assertEqual(bom.raw_material_cost, 60)

		def assert_exploded_row(rate, amount):
			row = bom.exploded_items[0]
			self.assertEqual(
				(len(bom.exploded_items), row.stock_qty, row.rate, row.amount), (1, 2, rate, amount)
			)

		assert_exploded_row(30, 60)
		make_stock_entry(item_code=rm_item, qty=10, rate=150, target="_Test Warehouse 1 - _TC")
		bom.update_cost()
		bom.reload()
		self.assertEqual(bom.raw_material_cost, 110)
		assert_exploded_row(55, 110)

	def test_clearing_process_loss_percentage_clears_process_loss_qty(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		sub_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(
			item=sub_item,
			raw_materials=[rm_item],
			quantity=10,
			rm_qty=10,
			process_loss_percentage=10,
			do_not_submit=True,
		)
		self.assertEqual(bom.process_loss_qty, 1)

		bom.process_loss_percentage = 0
		bom.save()
		self.assertEqual(bom.process_loss_qty, 0)

	def test_price_list_in_bom_currency_uses_bom_conversion_rate(self):
		price_list = make_usd_buying_price_list(83)
		rm_item = make_item(properties={"is_stock_item": 1}).name
		frappe.get_doc(
			{"doctype": "Item Price", "item_code": rm_item, "price_list": price_list, "price_list_rate": 10}
		).insert()

		bom = make_usd_bom(
			make_item(properties={"is_stock_item": 1}).name,
			[{"item_code": rm_item, "qty": 1}],
			rm_cost_as_per="Price List",
			buying_price_list=price_list,
		)

		# the BOM's own conversion rate (80) applies, not the exchange rate (83)
		self.assertEqual(bom.plc_conversion_rate, 80)
		self.assertEqual(bom.items[0].rate, 10)

		# a row fetched on a form still holding the exchange rate
		bom.plc_conversion_rate = 83
		detail = bom.get_bom_material_detail({"item_code": rm_item, "qty": 1, "fetch_rate": True})
		self.assertEqual(detail["rate"], 10)

	def test_conversion_factor_follows_changed_uom(self):
		rm = make_item(
			properties={
				"is_stock_item": 1,
				"valuation_rate": 10,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
			}
		).name
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": make_item(properties={"is_stock_item": 1}).name,
				"company": "_Test Company",
				"rm_cost_as_per": "Valuation Rate",
				"items": [{"item_code": rm, "qty": 1, "uom": "Nos"}],
			}
		).insert()

		bom.items[0].uom = "Box"
		bom.save()

		self.assertEqual((bom.items[0].conversion_factor, bom.items[0].stock_qty), (12, 12))

		bom.items[0].uom = "Nos"
		bom.items[0].conversion_factor = 2
		bom.save()

		self.assertEqual(bom.items[0].conversion_factor, 2)

	def test_conversion_factor_uses_global_uom_conversion(self):
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": make_item(properties={"is_stock_item": 1}).name,
				"company": "_Test Company",
				"rm_cost_as_per": "Valuation Rate",
				"items": [
					{
						"item_code": make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name,
						"qty": 500,
						"uom": "Gram",
					}
				],
			}
		).insert()

		self.assertEqual((bom.items[0].conversion_factor, bom.items[0].stock_qty), (0.001, 0.5))

	def test_operation_hour_rate_follows_workstation_and_conversion_rate(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		workstation = {
			rate: make_workstation(workstation_name=f"_Test BOM Hour Rate {rate}", hour_rate_rent=rate).name
			for rate in (100, 300, 0)
		}
		operation = make_operation(operation="_Test BOM Hour Rate Op", workstation=workstation[100]).name
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": make_item(properties={"is_stock_item": 1}).name,
				"company": "_Test Company",
				"currency": "USD",
				"conversion_rate": 50,
				"with_operations": 1,
				"items": [{"item_code": make_item(properties={"is_stock_item": 1}).name, "qty": 1}],
				"operations": [{"operation": operation, "workstation": workstation[100], "time_in_mins": 60}],
			}
		).insert()
		self.assertEqual(bom.operations[0].hour_rate, 2)

		bom.conversion_rate = 100
		bom.save()
		self.assertEqual((bom.operations[0].hour_rate, bom.base_operating_cost), (1, 100))

		bom.operations[0].workstation = workstation[300]
		bom.save()
		self.assertEqual((bom.operations[0].hour_rate, bom.base_operating_cost), (3, 300))

		bom.operations[0].workstation = workstation[0]
		bom.save()
		self.assertEqual((bom.operations[0].hour_rate, bom.base_operating_cost), (0, 0))

		bom.operations[0].hour_rate = 10
		bom.conversion_rate = 83
		bom.save()
		bom.conversion_rate = 80
		bom.save()
		self.assertEqual(bom.operations[0].hour_rate, 10.38)

		bom.reload()
		bom.conversion_rate = 70
		bom.save()
		self.assertEqual(bom.operations[0].hour_rate, 11.86)

	def test_batch_operating_cost_matches_work_order(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		workstation = make_workstation(workstation_name="_Test BOM Batch WS", hour_rate_rent=100).name
		for batch_based_operation, cost_based_on_bom_qty in ((0, 1), (1, 0)):
			operation = make_operation(
				operation=f"_Test BOM Batch Op {batch_based_operation}", workstation=workstation
			)
			operation.update({"batch_size": 10, "create_job_card_based_on_batch_size": batch_based_operation})
			operation.save()

			bom = make_batch_operation_bom(
				operation.name, workstation, set_cost_based_on_bom_qty=cost_based_on_bom_qty
			)
			work_order = make_wo_order_test_record(
				production_item=bom.item, bom_no=bom.name, qty=10, stock_uom="Nos", do_not_save=True
			)
			work_order.insert()
			self.assertEqual(bom.operating_cost * 10, 100)
			self.assertEqual(work_order.planned_operating_cost, 100)

	def test_valuation_rate_secondary_item_cost_net_of_process_loss(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		scrap_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 5}).name

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company",
				"currency": "INR",
				"items": [{"item_code": rm_item, "qty": 1, "rate": 100}],
				"secondary_items": [
					{
						"item_code": scrap_item,
						"secondary_item_type": "Scrap",
						"valuation_type": "Valuation Rate",
						"qty": 10,
						"process_loss_per": 20,
					}
				],
			}
		).insert()

		# only 8 of the 10 scrap units are made
		self.assertEqual(bom.secondary_items_cost, 40)
		self.assertEqual(bom.total_cost, 60)

	def test_valuation_rate_secondary_item_cost_uses_rounded_process_loss_qty(self):
		from frappe.custom.doctype.property_setter.property_setter import make_property_setter

		# loss qty precision differs from the BOM quantity precision
		make_property_setter("BOM Secondary Item", "process_loss_qty", "precision", 2, "Select")

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 20000}).name
		scrap_item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "Kg", "valuation_rate": 10000}
		).name

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company",
				"currency": "INR",
				"items": [{"item_code": rm_item, "qty": 1, "rate": 20000}],
				"secondary_items": [
					{
						"item_code": scrap_item,
						"secondary_item_type": "Scrap",
						"valuation_type": "Valuation Rate",
						"qty": 1,
						"process_loss_per": 33.33,
					}
				],
			}
		).insert()

		# cost must match the stored (rounded) process loss qty
		row = bom.secondary_items[0]
		self.assertEqual(row.cost, flt(10000 * (row.stock_qty - row.process_loss_qty), row.precision("cost")))

		# Update Cost saves the loss its cost is net of, over a loss stored at another precision
		frappe.db.set_value("BOM Secondary Item", row.name, "process_loss_qty", 0.333)
		bom.update_cost()
		self.assertEqual(frappe.db.get_value("BOM Secondary Item", row.name, "process_loss_qty"), 0.33)

	def test_valuation_rate_secondary_item_loss_rounded_above_its_qty_is_capped(self):
		from frappe.custom.doctype.property_setter.property_setter import make_property_setter

		make_property_setter("BOM Secondary Item", "process_loss_qty", "precision", 2, "Select")

		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		scrap_item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "Kg", "valuation_rate": 10000}
		).name

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company",
				"currency": "INR",
				"items": [{"item_code": rm_item, "qty": 1, "rate": 100}],
				"secondary_items": [
					{
						"item_code": scrap_item,
						"secondary_item_type": "Scrap",
						"valuation_type": "Valuation Rate",
						"qty": 0.006,
						"process_loss_per": 90,
					}
				],
			}
		).insert()

		# 0.0054 rounds to 0.01, above the 0.006 made
		row = bom.secondary_items[0]
		self.assertEqual(row.process_loss_qty, row.stock_qty)
		self.assertEqual(row.cost, 0)

	def test_price_list_rate_valid_today(self):
		price_list = frappe.get_doc(
			{
				"doctype": "Price List",
				"price_list_name": frappe.generate_hash(length=10),
				"currency": "INR",
				"buying": 1,
			}
		).insert()
		current_item = make_item(properties={"is_stock_item": 1}).name
		expired_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		for item_code, rate, valid_from, valid_upto in (
			(current_item, 10, -30, None),
			(current_item, 12, 30, None),
			(expired_item, 7, -60, -30),
		):
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": item_code,
					"price_list": price_list.name,
					"price_list_rate": rate,
					"valid_from": add_days(today(), valid_from),
					"valid_upto": valid_upto and add_days(today(), valid_upto),
				}
			).insert()

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"company": "_Test Company",
				"currency": "INR",
				"rm_cost_as_per": "Price List",
				"buying_price_list": price_list.name,
				"items": [{"item_code": current_item, "qty": 1}, {"item_code": expired_item, "qty": 1}],
			}
		).insert()

		self.assertEqual(bom.items[0].rate, 10)
		self.assertEqual(bom.items[1].rate, 0)

	def test_get_items_rate_in_stock_uom(self):
		from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		rm_item = make_box_item("_Test BOM Box Rate RM")
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], currency="INR", do_not_save=True)
		bom.items[0].update({"uom": "Box", "conversion_factor": 12})
		bom.insert()
		bom.submit()
		self.assertEqual(bom.items[0].base_rate, 120)

		in_stock_uom = get_bom_items_as_dict(bom.name, "_Test Company", fetch_exploded=0)[rm_item]
		self.assertEqual((in_stock_uom.qty, in_stock_uom.rate), (12, 10))

		in_row_uom = get_bom_items_as_dict(
			bom.name, "_Test Company", fetch_exploded=0, fetch_qty_in_stock_uom=False
		)[rm_item]
		self.assertEqual((in_row_uom.qty, in_row_uom.rate), (1, 120))

	def test_currency_change_fetches_conversion_rate(self):
		set_inr_exchange_rate("EUR", 90)
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": make_item(properties={"is_stock_item": 1}).name,
				"company": "_Test Company",
				"currency": "USD",
				"conversion_rate": 80.0000000001,  # beyond the field precision
				"items": [{"item_code": make_item(properties={"is_stock_item": 1}).name, "qty": 1}],
			}
		).insert()

		bom.currency = "EUR"
		bom.save()
		self.assertEqual(bom.conversion_rate, 90)

	def test_update_cost_costs_batch_operation_per_batch(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		workstation = make_workstation(workstation_name="_Test BOM Batch WS", hour_rate_rent=100).name
		# Replace BOM recalculates without refreshing hour rates, which does not save the rows
		for update_hour_rate in (1, 0):
			operation = make_operation(
				operation=f"_Test BOM Batch Op Update Cost {update_hour_rate}", workstation=workstation
			)
			bom = make_batch_operation_bom(operation.name, workstation)
			self.assertEqual(bom.operating_cost, 100)

			operation.update({"batch_size": 10, "create_job_card_based_on_batch_size": 1})
			operation.save()
			bom.update_cost(update_hour_rate=update_hour_rate)
			bom.reload()
			self.assertEqual(bom.operating_cost, 10)
			# derived from the Operation, not stored on the row
			self.assertFalse(bom.operations[0].set_cost_based_on_bom_qty)

	def test_operation_no_longer_batch_based_is_not_costed_per_batch(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		workstation = make_workstation(workstation_name="_Test BOM Batch WS", hour_rate_rent=100).name
		operation = make_operation(operation="_Test BOM Batch Op Turned Off", workstation=workstation)
		operation.update({"batch_size": 10, "create_job_card_based_on_batch_size": 1})
		operation.save()
		bom = make_batch_operation_bom(operation.name, workstation)
		self.assertEqual(bom.operating_cost, 10)

		operation.create_job_card_based_on_batch_size = 0
		operation.save()
		bom.update_cost()
		bom.reload()
		self.assertEqual(bom.operating_cost, 100)

	def test_fixed_time_operation_is_not_costed_per_batch(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		workstation = make_workstation(workstation_name="_Test BOM Batch WS", hour_rate_rent=100).name
		operation = make_operation(operation="_Test BOM Batch Op Fixed Time", workstation=workstation)
		operation.update({"batch_size": 10, "create_job_card_based_on_batch_size": 1})
		operation.save()

		bom = make_batch_operation_bom(operation.name, workstation, fixed_time=1, set_cost_based_on_bom_qty=1)
		self.assertEqual(bom.operating_cost, 100)


def make_batch_operation_bom(operation, workstation, **row_values):
	bom = frappe.get_doc(
		{
			"doctype": "BOM",
			"item": make_item(properties={"is_stock_item": 1}).name,
			"company": "_Test Company",
			"currency": "INR",
			"with_operations": 1,
			"items": [{"item_code": make_item(properties={"is_stock_item": 1}).name, "qty": 1}],
			"operations": [
				{
					"operation": operation,
					"workstation": workstation,
					"time_in_mins": 60,
					"batch_size": 10,
					**row_values,
				}
			],
		}
	).insert()
	bom.submit()
	return bom


def make_stage_items():
	from erpnext.manufacturing.doctype.operation.test_operation import make_operation
	from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

	make_workstation({"workstation": "_Test SFG Workstation"})
	for operation in ("_Test SFG Operation", "_Test SFG Final Operation"):
		make_operation({"operation": operation, "workstation": "_Test SFG Workstation"})

	return (
		make_item(properties={"is_stock_item": 1}).name,
		make_item(properties={"is_stock_item": 1}).name,
		make_item(properties={"is_stock_item": 1, "valuation_rate": 100.0}).name,
	)


def make_stage_bom(fg_item, operations):
	bom = frappe.new_doc("BOM")
	bom.update(
		{"company": "_Test Company", "item": fg_item, "quantity": 1, "with_operations": 1, "currency": "USD"}
	)
	bom.track_semi_finished_goods = 1
	for operation in operations:
		bom.append("operations", {"workstation": "_Test SFG Workstation", "time_in_mins": 30, **operation})

	return bom


def get_step_items(bom, step):
	return [row.item_code for row in bom.items if row.operation_row_id == step]


def get_default_bom(item_code="_Test FG Item 2"):
	return frappe.db.get_value("BOM", {"item": item_code, "is_active": 1, "is_default": 1})


def get_bom_with_operations():
	return frappe.get_doc(
		"BOM", frappe.db.get_value("BOM", {"item": "_Test FG Item 2", "with_operations": 1, "is_active": 1})
	)


@contextmanager
def operations_and_job_cards_disabled():
	frappe.db.set_single_value("Manufacturing Settings", "enable_operations_and_job_cards", 0)
	try:
		yield
	finally:
		frappe.db.set_single_value("Manufacturing Settings", "enable_operations_and_job_cards", 1)


def make_user_with_roles(email, *roles):
	"""A user holding exactly `roles`, so permission boundaries are pinned to the roles alone."""
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": email.split("@")[0],
				"send_welcome_email": 0,
			}
		).insert(ignore_permissions=True)

	user = frappe.get_doc("User", email)
	if existing := [row.role for row in user.roles]:
		user.remove_roles(*existing)
	if roles:
		user.add_roles(*roles)

	return email


def level_order_traversal(node):
	traversal = []
	q = deque()
	q.append(node)

	while q:
		node = q.popleft()

		for node_name, subtree in node.items():
			traversal.append(node_name)
			q.append(subtree)

	return traversal


def create_nested_bom(tree, prefix="_Test bom ", submit=True, phantom_items=None):
	"""Helper function to create a simple nested bom from tree describing item names. (along with required items)"""

	def create_items(bom_tree):
		for item_code, subtree in bom_tree.items():
			bom_item_code = prefix + item_code
			if not frappe.db.exists("Item", bom_item_code):
				frappe.get_doc(
					doctype="Item", item_code=bom_item_code, item_group="_Test Item Group"
				).insert()
			create_items(subtree)

	if not phantom_items:
		phantom_items = []

	create_items(tree)

	def dfs(tree, node):
		"""naive implementation for searching right subtree"""
		for node_name, subtree in tree.items():
			if node_name == node:
				return subtree
			else:
				result = dfs(subtree, node)
				if result is not None:
					return result

	order_of_creating_bom = reversed(level_order_traversal(tree))

	for item in order_of_creating_bom:
		child_items = dfs(tree, item)
		if child_items:
			bom_item_code = prefix + item
			bom = frappe.get_doc(doctype="BOM", item=bom_item_code, is_phantom_bom=item in phantom_items)
			for child_item in child_items.keys():
				bom.append("items", {"item_code": prefix + child_item})
			bom.company = "_Test Company"
			bom.currency = "INR"
			bom.insert()
			if submit:
				bom.submit()

	return bom  # parent bom is last bom


def reset_item_valuation_rate(item_code, warehouse_list=None, qty=None, rate=None):
	if warehouse_list and isinstance(warehouse_list, str):
		warehouse_list = [warehouse_list]

	if not warehouse_list:
		# Reconcile every warehouse the item has a non-zero balance in -- including
		# negative balances left by other tests. `get_valuation_rate` averages
		# Sum(stock_value)/Sum(actual_qty) across all bins, so a leftover negative
		# balance in one warehouse can cancel the reset qty elsewhere and make the
		# average collapse to 0, which is a source of flaky BOM-cost failures.
		warehouse_list = frappe.get_all(
			"Inventory Level", filters={"item_code": item_code, "actual_qty": ["!=", 0]}, pluck="warehouse"
		)

		if not warehouse_list:
			warehouse_list.append("_Test Warehouse - _TC")

	for warehouse in warehouse_list:
		create_stock_reconciliation(item_code=item_code, warehouse=warehouse, qty=qty, rate=rate)


def create_bom_with_process_loss_item(
	fg_item, bom_item, scrap_qty=0, fg_qty=2, process_loss_percentage=0, company=None
):
	bom_doc = frappe.new_doc("BOM")
	bom_doc.item = fg_item.item_code
	bom_doc.quantity = fg_qty
	bom_doc.company = company
	bom_doc.append(
		"items",
		{
			"item_code": bom_item.item_code,
			"qty": 1,
			"uom": bom_item.stock_uom,
			"stock_uom": bom_item.stock_uom,
			"rate": 100.0,
		},
	)

	if scrap_qty:
		bom_doc.append(
			"secondary_items",
			{
				"item_code": fg_item.item_code,
				"secondary_item_type": "Scrap",
				"qty": scrap_qty,
				"stock_qty": scrap_qty,
				"uom": fg_item.stock_uom,
				"stock_uom": fg_item.stock_uom,
			},
		)

	bom_doc.currency = "INR"
	bom_doc.process_loss_percentage = process_loss_percentage
	return bom_doc


def create_process_loss_bom_items():
	item_list = [
		("_Test Item - Non Whole UOM", "Kg"),
		("_Test Item - Whole UOM", "Unit"),
		("_Test PL BOM Item", "Unit"),
	]
	return [create_process_loss_bom_item(it) for it in item_list]


def create_process_loss_bom_item(item_tuple):
	item_code, stock_uom = item_tuple
	if frappe.db.exists("Item", item_code) is None:
		return make_item(item_code, {"stock_uom": stock_uom, "valuation_rate": 100})
	else:
		return frappe.get_doc("Item", item_code)


def create_tree_for_phantom_bom_tests():  # returns expected explosion result
	bom_tree_1 = {
		"Top Level Parent": {
			"Sub Assembly Level 1-1": {"Phantom Item Level 1-2": {"Item Level 1-3": {}}},
			"Phantom Item Level 2-1": {"Phantom Item Level 2-2": {"Item Level 2-3": {}}},
		}
	}
	phantom_list = ["Phantom Item Level 1-2", "Phantom Item Level 2-1", "Phantom Item Level 2-2"]
	create_nested_bom(bom_tree_1, prefix="", phantom_items=phantom_list)
	return ["Sub Assembly Level 1-1", "Item Level 2-3"]


def make_usd_buying_price_list(exchange_rate):
	price_list = "_Test BOM USD Buying"
	if not frappe.db.exists("Price List", price_list):
		frappe.get_doc(
			{
				"doctype": "Price List",
				"price_list_name": price_list,
				"currency": "USD",
				"buying": 1,
				"enabled": 1,
			}
		).insert()

	set_inr_exchange_rate("USD", exchange_rate)
	return price_list


def set_inr_exchange_rate(currency, exchange_rate):
	today = frappe.utils.nowdate()
	frappe.db.delete("Currency Exchange", {"date": today, "from_currency": currency, "to_currency": "INR"})
	frappe.get_doc(
		{
			"doctype": "Currency Exchange",
			"date": today,
			"from_currency": currency,
			"to_currency": "INR",
			"exchange_rate": exchange_rate,
			"for_buying": 1,
			"for_selling": 1,
		}
	).insert()


def make_usd_bom(item, items, **values):
	bom = frappe.get_doc(
		{
			"doctype": "BOM",
			"item": item,
			"company": "_Test Company",
			"currency": "USD",
			"conversion_rate": 80,
			"quantity": 1,
			"rm_cost_as_per": "Valuation Rate",
			"items": [dict(row, source_warehouse="_Test Warehouse - _TC") for row in items],
			**values,
		}
	)
	bom.insert()
	bom.submit()
	return bom


def make_template_bom_with_box_row():
	"""Submitted template BOM whose only row is a template raw material of 2 Box (10 Nos each)."""
	from erpnext.controllers.item_variant import create_variant
	from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

	attributes = [{"attribute": "Test Size"}]
	template_item = make_item("_Test Variant UOM Tmpl", {"has_variants": 1, "attributes": attributes})
	template_rm = make_item(
		"_Test Variant UOM Tmpl RM",
		{"has_variants": 1, "attributes": attributes, "uoms": [{"uom": "Box", "conversion_factor": 10}]},
	)
	variants = {}
	for template in (template_item, template_rm):
		variant = create_variant(template.item_code, {"Test Size": "Large"})
		variant.valuation_rate = 5
		variant.insert(ignore_if_duplicate=True)
		variants[template.item_code] = variant.item_code

	bom = make_bom(
		item=template_item.item_code, raw_materials=[template_rm.item_code], currency="INR", do_not_save=True
	)
	bom.items[0].update({"qty": 2, "uom": "Box", "conversion_factor": 10, "stock_qty": None})
	bom.insert()
	bom.submit()
	return frappe._dict(
		bom=bom.name,
		variant=variants[template_item.item_code],
		template_rm=template_rm.item_code,
		rm_variant=variants[template_rm.item_code],
	)


def make_box_item(item_code):
	return make_item(
		item_code,
		{
			"is_stock_item": 1,
			"valuation_rate": 10,
			"stock_uom": "Nos",
			"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
		},
	).name


def make_semi_finished_goods_items():
	return frappe._dict(
		fg=make_item(properties={"is_stock_item": 1, "valuation_rate": 55.55}).name,
		sfg=make_item(properties={"is_stock_item": 1, "valuation_rate": 987.65}).name,
		rm=make_item(properties={"is_stock_item": 1, "valuation_rate": 123.45}).name,
		packing=make_item(properties={"is_stock_item": 1, "valuation_rate": 7.33}).name,
	)


def make_semi_finished_goods_bom(items, rows):
	"""A BOM whose first operation makes items.sfg and whose final operation makes items.fg.
	Each row is (item_code, qty, operation number)."""
	from erpnext.manufacturing.doctype.operation.test_operation import make_operation
	from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

	make_workstation({"workstation": "_Test SFG Workstation"})
	for operation in ("_Test SFG Operation", "_Test SFG Final Operation"):
		make_operation({"operation": operation, "workstation": "_Test SFG Workstation"})

	bom = frappe.new_doc("BOM")
	bom.update({"company": "_Test Company", "item": items.fg, "quantity": 1, "with_operations": 1})
	bom.update({"track_semi_finished_goods": 1, "rm_cost_as_per": "Valuation Rate"})
	for operation, finished_good in (("_Test SFG Operation", items.sfg), ("_Test SFG Final Operation", None)):
		bom.append(
			"operations",
			{
				"operation": operation,
				"workstation": "_Test SFG Workstation",
				"time_in_mins": 30,
				"finished_good": finished_good,
				"is_final_finished_good": 0 if finished_good else 1,
			},
		)
	for item_code, qty, operation in rows:
		bom.append(
			"items", {"item_code": item_code, "qty": qty, "operation_row_id": operation, "do_not_explode": 1}
		)

	return bom.insert()
