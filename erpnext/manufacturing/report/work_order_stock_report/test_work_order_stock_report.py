# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.tests.utils import FrappeTestCase

from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
from erpnext.manufacturing.report.work_order_stock_report.work_order_stock_report import execute
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry
from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse


class TestWorkOrderStockReport(FrappeTestCase):
	def get_row(self, work_order, warehouse=None):
		data = execute(frappe._dict(warehouse=warehouse))[1]
		return next(row for row in data if row.work_order == work_order)

	def test_group_source_warehouse_counts_child_warehouse_stock(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1)
		group = create_warehouse("_Test WO Stock Report Source Group", properties={"is_group": 1})
		for name in ("_Test WO Stock Report Source Child", "_Test WO Stock Report Source Other"):
			warehouse = create_warehouse(name, properties={"parent_warehouse": group})
			make_stock_entry(item_code=rm_item, target=warehouse, qty=3, basic_rate=10)

		wo = make_wo_order_test_record(production_item=fg_item, qty=5, source_warehouse=group)
		self.assertEqual(wo.required_items[0].source_warehouse, group)

		row = self.get_row(wo.name)
		self.assertEqual((row.buildable_qty, row.ready_to_build), (5, "Y"))

	def test_group_filter_warehouse_counts_child_warehouse_stock(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1)
		group = create_warehouse("_Test WO Stock Report Filter Group", properties={"is_group": 1})
		child = create_warehouse("_Test WO Stock Report Filter Child", properties={"parent_warehouse": group})
		make_stock_entry(item_code=rm_item, target=child, qty=5, basic_rate=10)

		wo = make_wo_order_test_record(production_item=fg_item, qty=5, source_warehouse=child)
		frappe.db.set_value("Work Order Item", wo.required_items[0].name, "source_warehouse", None)

		row = self.get_row(wo.name, warehouse=group)
		self.assertEqual((row.buildable_qty, row.ready_to_build), (5, "Y"))
