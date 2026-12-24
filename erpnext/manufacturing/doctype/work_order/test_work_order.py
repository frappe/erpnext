# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from collections import defaultdict
from unittest.mock import patch

import frappe
from frappe.tests import timeout
from frappe.utils import (
	add_days,
	add_months,
	add_to_date,
	cint,
	flt,
	get_datetime,
	now,
	nowdate,
	nowtime,
	today,
)

from erpnext.accounts.default_accounts import OPERATING_COST, set_default_account
from erpnext.manufacturing.doctype.bom.services.operations_cost import add_additional_cost
from erpnext.manufacturing.doctype.job_card.job_card import JobCardCancelError
from erpnext.manufacturing.doctype.job_card.mapper import make_stock_entry as make_stock_entry_from_jc
from erpnext.manufacturing.doctype.production_plan.services.work_order_quantities import (
	ProductionPlanWorkOrderQuantities,
)
from erpnext.manufacturing.doctype.production_plan.test_production_plan import (
	create_production_plan,
	make_bom,
)
from erpnext.manufacturing.doctype.work_order.mapper import (
	get_upstream_process_loss,
	make_material_request,
	make_stock_entry,
	make_stock_return_entry,
	make_work_order,
)
from erpnext.manufacturing.doctype.work_order.services.reservation import WorkOrderStockReservation
from erpnext.manufacturing.doctype.work_order.work_order import (
	CapacityError,
	ItemHasVariantError,
	OverProductionError,
	StockOverProductionError,
	close_work_order,
	get_reserved_qty_for_production,
	make_job_card,
	make_stock_reservation_entries,
	stop_unstop,
)
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.item.test_item import create_item, make_item
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
	get_serial_numbers_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.doctype.stock_entry import test_stock_entry
from erpnext.stock.doctype.stock_entry.services.manufacturing import (
	get_secondary_item_qty,
	get_secondary_items,
)
from erpnext.stock.doctype.stock_entry.stock_entry import OperationsNotCompleteError, get_pending_fg_qty
from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.stock_ledger import NegativeStockError
from erpnext.stock.utils import get_bin
from erpnext.tests.utils import ERPNextTestSuite


class TestWorkOrder(ERPNextTestSuite):
	def setUp(self):
		self.warehouse = "_Test Warehouse 2 - _TC"
		self.item = "_Test Item"

	def check_planned_qty(self):
		planned0 = (
			frappe.db.get_value(
				"Bin", {"item_code": "_Test FG Item", "warehouse": "_Test Warehouse 1 - _TC"}, "planned_qty"
			)
			or 0
		)

		wo_order = make_wo_order_test_record()

		planned1 = frappe.db.get_value(
			"Bin", {"item_code": "_Test FG Item", "warehouse": "_Test Warehouse 1 - _TC"}, "planned_qty"
		)

		self.assertEqual(planned1, planned0 + 10)

		# add raw materials to stores
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="Stores - _TC", qty=100, basic_rate=100
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="Stores - _TC", qty=100, basic_rate=100
		)

		# from stores to wip
		s = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 4))
		for d in s.get("items"):
			d.s_warehouse = "Stores - _TC"
		s.insert()
		s.submit()

		# from wip to fg
		s = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 4))
		s.insert()
		s.submit()

		self.assertEqual(frappe.db.get_value("Work Order", wo_order.name, "produced_qty"), 4)

		planned2 = frappe.db.get_value(
			"Bin", {"item_code": "_Test FG Item", "warehouse": "_Test Warehouse 1 - _TC"}, "planned_qty"
		)

		self.assertEqual(planned2, planned0 + 6)

		return wo_order

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 100}
	)
	def test_actual_dates_ignore_unsubmitted_stock_entries(self):
		work_order = self.make_work_order_for_actual_dates()
		for posting_time in ("02:00:00", "22:00:00"):
			entry = self.make_manufacture_for_actual_dates(work_order, posting_time)
			entry.submit()
			entry.cancel()
		for posting_time in ("01:30:00", "23:00:00"):
			self.make_manufacture_for_actual_dates(work_order, posting_time, qty=1)
		self.make_manufacture_for_actual_dates(work_order, "05:00:00").submit()
		work_order.reload()
		self.assertEqual(work_order.status, "Completed")
		self.assertEqual(work_order.actual_start_date, get_datetime(f"{today()} 05:00:00"))
		self.assertEqual(work_order.actual_end_date, work_order.actual_start_date)

	def test_actual_dates_recompute_on_cancellation(self):
		work_order = self.make_work_order_for_actual_dates()
		first = self.make_manufacture_for_actual_dates(work_order, "03:00:00", qty=1)
		first.submit()
		last = self.make_manufacture_for_actual_dates(work_order, "05:00:00", qty=1)
		last.submit()
		work_order.reload()
		self.assertEqual(work_order.actual_start_date, get_datetime(f"{today()} 03:00:00"))
		self.assertEqual(work_order.actual_end_date, get_datetime(f"{today()} 05:00:00"))

		first.cancel()
		work_order.reload()
		self.assertNotEqual(work_order.status, "Completed")
		self.assertEqual(work_order.actual_start_date, get_datetime(f"{today()} 05:00:00"))
		self.assertIsNone(work_order.actual_end_date)
		last.cancel()
		work_order.reload()
		self.assertIsNone(work_order.actual_start_date)
		self.assertIsNone(work_order.actual_end_date)

	def make_work_order_for_actual_dates(self):
		for item in ("_Test Item", "_Test Item Home Desktop 100"):
			test_stock_entry.make_stock_entry(
				item_code=item,
				target="Stores - _TC",
				qty=100,
				basic_rate=100,
				posting_date=today(),
				posting_time="01:00:00",
			)
		work_order = make_wo_order_test_record(qty=2, source_warehouse="Stores - _TC", skip_transfer=1)
		self.assertFalse(work_order.operations)
		return work_order

	def make_manufacture_for_actual_dates(self, work_order, posting_time, qty=2):
		entry = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", qty))
		entry.update({"set_posting_time": 1, "posting_date": today(), "posting_time": posting_time})
		return entry.insert()

	def test_over_production(self):
		wo_doc = self.check_planned_qty()

		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=100, basic_rate=100
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="_Test Warehouse - _TC", qty=100, basic_rate=100
		)

		s = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 7))
		self.assertRaisesRegex(frappe.ValidationError, "not yet produced", s.insert)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_manufacture_refused_beyond_transferred_qty(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=20, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=10, source_warehouse="Stores - _TC"
		)
		frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 4)).submit()

		manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 10))
		self.assertRaisesRegex(frappe.ValidationError, "not yet produced", manufacture.insert)
		frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 4)).submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 0}
	)
	def test_manufacture_refused_beyond_transferred_qty_left_after_production(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}], process_loss_percentage=20)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100
		)
		wo = make_review_work_order(fg_item, bom.name, 10)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5)).submit()

		# 4 produced and 1 lost leave 5 of the 10 transferred
		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 6))
		self.assertRaisesRegex(frappe.ValidationError, "not yet produced", manufacture.insert)
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5)).submit()

	def test_planned_operating_cost(self):
		wo_order = make_wo_order_test_record(
			item="_Test FG Item 2", planned_start_date=now(), qty=1, do_not_save=True
		)
		wo_order.set_work_order_operations()
		cost = wo_order.planned_operating_cost
		wo_order.qty = 2
		wo_order.set_work_order_operations()
		self.assertEqual(wo_order.planned_operating_cost, cost * 2)

	def test_hour_rate_follows_changed_workstation(self):
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation

		fg = make_item(properties={"is_stock_item": 1}).name
		rm = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		workstation = make_workstation(
			workstation=f"_Test WO Review Workstation {frappe.generate_hash(length=6)}", hour_rate_rent=100
		).name
		new_workstation = make_workstation(
			workstation=f"_Test WO Review Workstation {frappe.generate_hash(length=6)}", hour_rate_rent=500
		).name
		operation = make_operation(
			operation=f"_Test WO Review Operation {frappe.generate_hash(length=6)}", workstation=workstation
		).name
		bom = make_review_bom(
			fg,
			[{"item_code": rm, "qty": 1}],
			operations=[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		)
		work_order = make_review_work_order(fg, bom.name, 1, submit=False)

		work_order.operations[0].workstation = new_workstation
		work_order.save()

		self.assertEqual(work_order.operations[0].hour_rate, 500)
		self.assertEqual(work_order.planned_operating_cost, 500)

		work_order.operations[0].workstation = workstation
		work_order.operations[0].hour_rate = 250
		work_order.save()

		self.assertEqual(work_order.operations[0].hour_rate, 250)

	def test_new_work_order_gets_operations_from_bom(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[{"operation": operation, "workstation": workstation, "time_in_mins": 10}],
		)

		def new_work_order():
			return frappe.get_doc(
				{
					"doctype": "Work Order",
					"production_item": fg_item,
					"bom_no": bom.name,
					"qty": 2,
					"company": "_Test Company",
					"wip_warehouse": "_Test Warehouse 1 - _TC",
					"fg_warehouse": "_Test Warehouse 2 - _TC",
				}
			)

		wo = new_work_order().insert()
		self.assertEqual([(row.operation, row.time_in_mins) for row in wo.operations], [(operation, 20)])

		# operations removed after filling from the BOM, as in the form, stay removed
		wo = new_work_order()
		wo.get_items_and_operations_from_bom()
		wo.operations = []
		wo.insert()
		self.assertEqual(wo.operations, [])

	def test_reserved_qty_for_partial_completion(self):
		item = "_Test Item"
		warehouse = "_Test Warehouse - _TC"

		bin1_at_start = get_bin(item, warehouse)

		# reset to correct value
		bin1_at_start.update_reserved_qty_for_production()

		wo_order = make_wo_order_test_record(
			item="_Test FG Item", qty=2, source_warehouse=warehouse, skip_transfer=1
		)

		reserved_qty_on_submission = cint(get_bin(item, warehouse).reserved_qty_for_production)

		# reserved qty for production is updated
		self.assertEqual(cint(bin1_at_start.reserved_qty_for_production) + 2, reserved_qty_on_submission)

		test_stock_entry.make_stock_entry(item_code="_Test Item", target=warehouse, qty=100, basic_rate=100)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target=warehouse, qty=100, basic_rate=100
		)

		s = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 1))
		s.submit()

		bin1_at_completion = get_bin(item, warehouse)

		self.assertEqual(cint(bin1_at_completion.reserved_qty_for_production), reserved_qty_on_submission - 1)

	def test_production_item(self):
		wo_order = make_wo_order_test_record(item="_Test FG Item", qty=1, do_not_save=True)
		frappe.db.set_value("Item", "_Test FG Item", "end_of_life", "2000-1-1")

		self.assertRaises(frappe.ValidationError, wo_order.save)

		frappe.db.set_value("Item", "_Test FG Item", "end_of_life", None)
		frappe.db.set_value("Item", "_Test FG Item", "disabled", 1)

		self.assertRaises(frappe.ValidationError, wo_order.save)

		frappe.db.set_value("Item", "_Test FG Item", "disabled", 0)

		wo_order = make_wo_order_test_record(item="_Test Variant Item", qty=1, do_not_save=True)
		self.assertRaises(ItemHasVariantError, wo_order.save)

	def test_reserved_qty_for_production_submit(self):
		self.bin1_at_start = get_bin(self.item, self.warehouse)

		# reset to correct value
		self.bin1_at_start.update_reserved_qty_for_production()

		self.wo_order = make_wo_order_test_record(
			item="_Test FG Item", qty=2, source_warehouse=self.warehouse
		)

		self.bin1_on_submit = get_bin(self.item, self.warehouse)

		# reserved qty for production is updated
		self.assertEqual(
			cint(self.bin1_at_start.reserved_qty_for_production) + 2,
			cint(self.bin1_on_submit.reserved_qty_for_production),
		)
		self.assertEqual(cint(self.bin1_at_start.projected_qty), cint(self.bin1_on_submit.projected_qty) + 2)

	def test_reserved_qty_for_production_cancel(self):
		self.test_reserved_qty_for_production_submit()

		self.wo_order.cancel()

		bin1_on_cancel = get_bin(self.item, self.warehouse)

		# reserved_qty_for_producion updated
		self.assertEqual(
			cint(self.bin1_at_start.reserved_qty_for_production),
			cint(bin1_on_cancel.reserved_qty_for_production),
		)
		self.assertEqual(self.bin1_at_start.projected_qty, cint(bin1_on_cancel.projected_qty))

	def test_reserved_qty_for_production_on_stock_entry(self):
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target=self.warehouse, qty=100, basic_rate=100
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target=self.warehouse, qty=100, basic_rate=100
		)

		self.test_reserved_qty_for_production_submit()

		s = frappe.get_doc(make_stock_entry(self.wo_order.name, "Material Transfer for Manufacture", 2))

		s.submit()

		bin1_on_start_production = get_bin(self.item, self.warehouse)

		# reserved_qty_for_producion updated
		self.assertEqual(
			cint(self.bin1_at_start.reserved_qty_for_production),
			cint(bin1_on_start_production.reserved_qty_for_production),
		)

		# projected qty will now be 2 less (becuase of item movement)
		self.assertEqual(
			cint(self.bin1_at_start.projected_qty), cint(bin1_on_start_production.projected_qty) + 2
		)

		s = frappe.get_doc(make_stock_entry(self.wo_order.name, "Manufacture", 2))

		bin1_on_end_production = get_bin(self.item, self.warehouse)

		# no change in reserved / projected
		self.assertEqual(
			cint(bin1_on_end_production.reserved_qty_for_production),
			cint(bin1_on_start_production.reserved_qty_for_production),
		)

	def test_reserved_qty_for_production_closed(self):
		wo1 = make_wo_order_test_record(item="_Test FG Item", qty=2, source_warehouse=self.warehouse)
		item = wo1.required_items[0].item_code
		bin_before = get_bin(item, self.warehouse)
		bin_before.update_reserved_qty_for_production()

		make_wo_order_test_record(item="_Test FG Item", qty=2, source_warehouse=self.warehouse)
		close_work_order(wo1.name, "Closed")

		bin_after = get_bin(item, self.warehouse)
		self.assertEqual(bin_before.reserved_qty_for_production, bin_after.reserved_qty_for_production)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 30}
	)
	def test_backflush_qty_for_overpduction_manufacture(self):
		wo_order = make_wo_order_test_record(planned_start_date=now(), qty=100)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=120, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			target="_Test Warehouse - _TC",
			qty=240,
			basic_rate=1000.0,
		)

		s = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 60))
		s.submit()

		s = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 60))
		s.submit()

		s = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 60))
		s.submit()

		s1 = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 50))
		s1.submit()

		self.assertEqual(s1.items[0].qty, 50)
		self.assertEqual(s1.items[1].qty, 100)

	def test_reserved_qty_for_stopped_production(self):
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target=self.warehouse, qty=100, basic_rate=100
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target=self.warehouse, qty=100, basic_rate=100
		)

		# 	0 0 0

		self.test_reserved_qty_for_production_submit()

		# 2 0 -2

		s = frappe.get_doc(make_stock_entry(self.wo_order.name, "Material Transfer for Manufacture", 1))

		s.submit()

		# 1 -1 0

		bin1_on_start_production = get_bin(self.item, self.warehouse)

		# reserved_qty_for_producion updated
		self.assertEqual(
			cint(self.bin1_at_start.reserved_qty_for_production) + 1,
			cint(bin1_on_start_production.reserved_qty_for_production),
		)

		# projected qty will now be 2 less (becuase of item movement)
		self.assertEqual(
			cint(self.bin1_at_start.projected_qty), cint(bin1_on_start_production.projected_qty) + 2
		)

		# STOP
		stop_unstop(self.wo_order.name, "Stopped")

		bin1_on_stop_production = get_bin(self.item, self.warehouse)

		# no change in reserved / projected
		self.assertEqual(
			cint(bin1_on_stop_production.reserved_qty_for_production),
			cint(self.bin1_at_start.reserved_qty_for_production),
		)
		self.assertEqual(
			cint(bin1_on_stop_production.projected_qty) + 1, cint(self.bin1_at_start.projected_qty)
		)

	def test_secondary_material_qty(self):
		wo_order = make_wo_order_test_record(planned_start_date=now(), qty=2)

		# add raw materials to stores
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="Stores - _TC", qty=10, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="Stores - _TC", qty=10, basic_rate=1000.0
		)

		s = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 2))
		for d in s.get("items"):
			d.s_warehouse = "Stores - _TC"
		s.insert()
		s.submit()

		s = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 2))
		s.insert()
		s.submit()

		wo_order_details = frappe.db.get_value(
			"Work Order", wo_order.name, ["scrap_warehouse", "qty", "produced_qty", "bom_no"], as_dict=1
		)

		secondary_item_details = get_secondary_item_details(wo_order_details.bom_no)

		self.assertEqual(wo_order_details.produced_qty, 2)

		for item in s.items:
			if item.bom_no and item.item_code in secondary_item_details:
				self.assertEqual(wo_order_details.scrap_warehouse, item.t_warehouse)
				self.assertEqual(
					flt(wo_order_details.qty) * flt(secondary_item_details[item.item_code]), item.qty
				)

	def test_allow_overproduction(self):
		allow_overproduction("overproduction_percentage_for_work_order", 0)
		wo_order = make_wo_order_test_record(planned_start_date=now(), qty=2)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=1000.0,
		)

		s = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 3))
		s.insert()
		self.assertRaises(StockOverProductionError, s.submit)

		allow_overproduction("overproduction_percentage_for_work_order", 50)
		s.load_from_db()
		s.submit()
		self.assertEqual(s.docstatus, 1)

		allow_overproduction("overproduction_percentage_for_work_order", 0)

	def test_over_production_for_sales_order(self):
		so = make_sales_order(item_code="_Test FG Item", qty=2)

		allow_overproduction("overproduction_percentage_for_sales_order", 0)
		wo_order = make_wo_order_test_record(
			planned_start_date=now(), sales_order=so.name, qty=3, do_not_save=True
		)

		self.assertRaises(OverProductionError, wo_order.save)

		allow_overproduction("overproduction_percentage_for_sales_order", 50)
		wo_order = make_wo_order_test_record(planned_start_date=now(), sales_order=so.name, qty=3)

		self.assertEqual(wo_order.docstatus, 1)

		allow_overproduction("overproduction_percentage_for_sales_order", 0)

	def test_sales_order_counts_planned_process_loss_from_production_plan(self):
		fg_item = make_item("_Test SO Plan Loss FG", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		rm_item = make_item("_Test SO Plan Loss RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		make_bom(item=fg_item, raw_materials=[rm_item], process_loss_percentage=20)
		so = make_sales_order(item_code=fg_item, qty=80)
		allow_overproduction("overproduction_percentage_for_sales_order", 0)

		plan = create_production_plan(
			get_items_from="Sales Order", sales_order=so, consider_process_loss=1, skip_getting_mr_items=True
		)
		plan.make_work_order()
		work_order = frappe.get_doc("Work Order", {"production_plan": plan.name})
		self.assertEqual(work_order.qty, 100)
		work_order.wip_warehouse = "Work In Progress - _TC"
		work_order.source_warehouse = "_Test Warehouse - _TC"
		work_order.submit()
		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "work_order_qty"), 80)

	def test_sales_order_work_order_ignores_bom_process_loss(self):
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

		fg_item = make_item("_Test SO Loss FG", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		rm_item = make_item("_Test SO Loss RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		make_bom(item=fg_item, raw_materials=[rm_item], process_loss_percentage=20)
		so = make_sales_order(item_code=fg_item, qty=80)
		allow_overproduction("overproduction_percentage_for_sales_order", 0)

		self.assertEqual(get_work_order_items(so.name)[0]["pending_qty"], 80)
		work_order = make_wo_order_test_record(
			production_item=fg_item, sales_order=so.name, qty=81, stock_uom="Kg", do_not_save=True
		)
		work_order.sales_order_item = so.items[0].name
		self.assertRaises(OverProductionError, work_order.save)

	def test_sales_order_work_order_qty_follows_recorded_process_loss(self):
		fg_item = make_item("_Test SO Recorded Loss FG", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		rm_item = make_item("_Test SO Recorded Loss RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		make_bom(item=fg_item, raw_materials=[rm_item], process_loss_percentage=20)
		so = make_sales_order(item_code=fg_item, qty=80)
		work_order = make_wo_order_test_record(
			production_item=fg_item,
			sales_order=so.name,
			qty=80,
			stock_uom="Kg",
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
			do_not_save=True,
		)
		work_order.sales_order_item = so.items[0].name
		work_order.submit()
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=80, basic_rate=10
		)

		entry = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 80))
		entry.process_loss_percentage = 12.5
		entry.process_loss_qty = 10
		for item in entry.items:
			if item.is_finished_item:
				item.qty = 70
		entry.submit()

		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "work_order_qty"), 70)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"complete_work_order_based_on": "Manufactured Qty"}
	)
	def test_sales_order_work_order_qty_ignores_loss_made_again(self):
		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		rm_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		make_bom(item=fg_item, raw_materials=[rm_item])
		so = make_sales_order(item_code=fg_item, qty=80)
		work_order = make_wo_order_test_record(
			production_item=fg_item,
			sales_order=so.name,
			qty=80,
			stock_uom="Kg",
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
			do_not_save=True,
		)
		work_order.sales_order_item = so.items[0].name
		work_order.submit()
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=80, basic_rate=10
		)

		entry = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 80))
		entry.process_loss_percentage = 12.5
		entry.process_loss_qty = 10
		for item in entry.items:
			if item.is_finished_item:
				item.qty = 70
		entry.submit()

		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "work_order_qty"), 80)

	def test_production_plan_ignores_loss_made_again(self):
		quantities = ProductionPlanWorkOrderQuantities("_Test Production Plan")
		work_order = frappe._dict(
			qty=10, produced_qty=8, process_loss_qty=2, complete_work_order_based_on="Manufactured Qty"
		)
		self.assertEqual(quantities._get_committed_qty(work_order, 2, 0), 10)

		work_order.complete_work_order_based_on = "Manufactured Qty + Process Loss Qty"
		self.assertEqual(quantities._get_committed_qty(work_order, 2, 0), 8)

	def test_work_order_with_non_stock_item(self):
		items = {
			"Finished Good Test Item For non stock": 1,
			"_Test FG Item": 1,
			"_Test FG Non Stock Item": 0,
		}
		for item, is_stock_item in items.items():
			make_item(item, {"is_stock_item": is_stock_item})

		if not frappe.db.get_value("Item Price", {"item_code": "_Test FG Non Stock Item"}):
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": "_Test FG Non Stock Item",
					"price_list_rate": 1000,
					"price_list": "_Test Price List India",
				}
			).insert(ignore_permissions=True)

		fg_item = "Finished Good Test Item For non stock"
		test_stock_entry.make_stock_entry(
			item_code="_Test FG Item", target="_Test Warehouse - _TC", qty=1, basic_rate=100
		)

		if not frappe.db.get_value("BOM", {"item": fg_item, "docstatus": 1}):
			bom = make_bom(
				item=fg_item,
				rate=1000,
				raw_materials=["_Test FG Item", "_Test FG Non Stock Item"],
				do_not_save=True,
			)
			bom.rm_cost_as_per = "Price List"  # non stock item won't have valuation rate
			bom.buying_price_list = "_Test Price List India"
			bom.currency = "INR"
			bom.save()

		wo = make_wo_order_test_record(production_item=fg_item)

		se = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 1))
		se.insert()
		se.submit()

		ste = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1))
		ste.insert()
		self.assertEqual(len(ste.additional_costs), 1)
		self.assertEqual(ste.total_additional_costs, 1000)

	def test_additional_costs_of_foreign_currency_bom(self):
		from erpnext.manufacturing.doctype.bom.test_bom import make_usd_bom

		rm_item = make_item("_Test USD BOM RM", {"is_stock_item": 1, "valuation_rate": 80}).name
		service_item = make_item("_Test USD BOM Service", {"is_stock_item": 0, "valuation_rate": 160}).name
		fg_item = make_item("_Test USD BOM FG", {"is_stock_item": 1}).name
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=2, basic_rate=80
		)
		bom = make_usd_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}, {"item_code": service_item, "qty": 1}],
			fg_based_operating_cost=1,
			operating_cost_per_bom_quantity=3,
		)

		for use_multi_level_bom in (0, 1):
			wo = make_wo_order_test_record(
				item=fg_item,
				bom_no=bom.name,
				qty=1,
				skip_transfer=1,
				use_multi_level_bom=use_multi_level_bom,
				source_warehouse="_Test Warehouse - _TC",
			)
			ste = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1))
			ste.insert()
			# USD 2 service + USD 3 operating cost at 80
			self.assertEqual(ste.total_additional_costs, 400)

	@timeout(seconds=60)
	def test_job_card(self):
		stock_entries = []
		bom = frappe.get_doc(
			"BOM", {"docstatus": 1, "with_operations": 1, "company": "_Test Company", "has_variants": 0}
		)
		work_order = make_wo_order_test_record(
			item=bom.item, qty=1, bom_no=bom.name, source_warehouse="_Test Warehouse - _TC"
		)

		for row in work_order.required_items:
			stock_entry_doc = test_stock_entry.make_stock_entry(
				item_code=row.item_code, target="_Test Warehouse - _TC", qty=row.required_qty, basic_rate=100
			)
			stock_entries.append(stock_entry_doc)

		ste = frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 1))
		ste.submit()
		stock_entries.append(ste)

		job_cards = frappe.get_all(
			"Job Card", filters={"work_order": work_order.name}, order_by="creation asc"
		)
		self.assertEqual(len(job_cards), len(bom.operations))

		for _i, job_card in enumerate(job_cards):
			doc = frappe.get_doc("Job Card", job_card)
			for row in doc.scheduled_time_logs:
				doc.append(
					"time_logs",
					{
						"from_time": row.from_time,
						"to_time": row.to_time,
						"time_in_mins": row.time_in_mins,
						"completed_qty": 0,
					},
				)

			doc.time_logs[0].completed_qty = 1
			doc.submit()

		ste1 = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
		ste1.submit()
		stock_entries.append(ste1)

		for job_card in job_cards:
			doc = frappe.get_doc("Job Card", job_card)
			self.assertRaises(JobCardCancelError, doc.cancel)

		stock_entries.reverse()
		for stock_entry in stock_entries:
			stock_entry.cancel()

	@timeout(seconds=60)
	def test_manufacture_blocked_until_operations_completed(self):
		bom = frappe.get_doc(
			"BOM", {"docstatus": 1, "with_operations": 1, "company": "_Test Company", "has_variants": 0}
		)
		work_order = make_wo_order_test_record(
			item=bom.item, qty=1, bom_no=bom.name, source_warehouse="_Test Warehouse - _TC", skip_transfer=1
		)

		stock_entry = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
		self.assertRaises(OperationsNotCompleteError, stock_entry.insert)

	def test_skip_transfer_work_order_completed_with_fractional_process_loss(self):
		# 11.2 + 0.2 == 11.399999999999999 in float, which must still complete 11.4
		work_order = frappe.new_doc("Work Order")
		work_order.update(
			{"docstatus": 1, "skip_transfer": 1, "qty": 11.4, "produced_qty": 11.2, "process_loss_qty": 0.2}
		)

		self.assertEqual(work_order.get_status(), "Completed")

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 5}
	)
	def test_operation_targets_include_upstream_process_loss(self):
		for operations, upstream_losses, total_loss in (
			([(1, 95, 5), (2, 92, 3), (3, 90, 2)], [0, 5, 8], 10),
			([(1, 95, 5), (1, 97, 3), (2, 93, 2)], [0, 0, 5], 7),
			([(1, 95, 5), (2, 90, 10), (3, 90, 10)], [0, 5, 10], 10),
			([(1, 100, 5), (2, 100, 0)], [0, 5], 5),
			([(0, 95, 5), (0, 95, 5)], [0, 0], 5),
			([(1, 0, 100), (2, 0, 0)], [0, 100], 100),
		):
			with self.subTest(operations=operations):
				work_order = frappe.get_doc(
					{
						"doctype": "Work Order",
						"qty": 100,
						"operations": [
							{
								"sequence_id": sequence_id,
								"completed_qty": completed_qty,
								"process_loss_qty": process_loss_qty,
							}
							for sequence_id, completed_qty, process_loss_qty in operations
						],
					}
				)
				self.assertEqual(
					[get_upstream_process_loss(work_order, row) for row in work_order.operations],
					upstream_losses,
				)
				self.assertEqual(get_upstream_process_loss(work_order), total_loss)
				work_order.update_operation_status()
				self.assertTrue(all(row.status == "Completed" for row in work_order.operations))
				work_order.track_semi_finished_goods = 1
				self.assertEqual(get_upstream_process_loss(work_order), 0)

	def test_operation_target_rounds_upstream_process_loss(self):
		work_order = frappe.get_doc(
			{
				"doctype": "Work Order",
				"qty": 0.3,
				"operations": [
					{"sequence_id": 1, "completed_qty": 0.2, "process_loss_qty": 0.1},
					{"sequence_id": 2, "completed_qty": 0, "process_loss_qty": 0.2},
					{"sequence_id": 3},
				],
			}
		)
		work_order.update_operation_status()
		self.assertEqual(work_order.operations[2].status, "Completed")

	def test_work_order_material_transferred_qty_with_process_loss(self):
		stock_entries = []
		item_code = make_item("_Test Item For Process Loss", {"is_stock_item": 1}).name
		rm_item_code = make_item("Test Item For Process Loss RM", {"is_stock_item": 1}).name

		bom = make_bom(
			item=item_code,
			raw_materials=[rm_item_code],
			with_operations=1,
			do_not_save=True,
		)

		operation_name = "_Test Custom Operation"
		workstation_name = "_Test Custom Workstation"

		if not frappe.db.exists("Workstation", workstation_name):
			doc = frappe.new_doc("Workstation")
			doc.workstation_name = workstation_name
			doc.save()

		if not frappe.db.exists("Operation", operation_name):
			doc = frappe.new_doc("Operation")
			doc.name = operation_name
			doc.workstation = workstation_name
			doc.save()

		operation = {
			"operation": operation_name,
			"workstation": workstation_name,
			"description": "Test Data",
			"operating_cost": 100,
			"time_in_mins": 40,
		}

		bom.append("operations", operation)
		bom.save()
		bom.submit()

		work_order = make_wo_order_test_record(
			item=bom.item,
			qty=2,
			bom_no=bom.name,
			source_warehouse="_Test Warehouse - _TC",
			transfer_material_against="Job Card",
		)

		self.assertEqual(work_order.qty, 2)

		for row in work_order.required_items:
			stock_entry_doc = test_stock_entry.make_stock_entry(
				item_code=row.item_code, target="_Test Warehouse - _TC", qty=row.required_qty, basic_rate=100
			)
			stock_entries.append(stock_entry_doc)

		job_cards = frappe.get_all(
			"Job Card", filters={"work_order": work_order.name}, order_by="creation asc"
		)

		for row in job_cards:
			transfer_entry_1 = make_stock_entry_from_jc(row.name)
			transfer_entry_1.submit()

			doc = frappe.get_doc("Job Card", row.name)
			for row in doc.scheduled_time_logs:
				doc.append(
					"time_logs",
					{
						"from_time": row.from_time,
						"to_time": row.to_time,
						"time_in_mins": row.time_in_mins,
						"completed_qty": 1,
					},
				)

			doc.save()
			doc.submit()

			self.assertEqual(doc.total_completed_qty, 1)
			self.assertEqual(doc.process_loss_qty, 1)

		work_order.reload()

		self.assertEqual(work_order.material_transferred_for_manufacturing, 2)

		for row in work_order.operations:
			self.assertEqual(row.completed_qty, 1)
			self.assertEqual(row.process_loss_qty, 1)

	def test_capcity_planning(self):
		frappe.db.set_single_value(
			"Manufacturing Settings", {"disable_capacity_planning": 0, "capacity_planning_for_days": 1}
		)

		data = frappe.get_cached_value(
			"BOM",
			{"docstatus": 1, "item": "_Test FG Item 2", "with_operations": 1, "company": "_Test Company"},
			["name", "item"],
		)

		if data:
			bom, bom_item = data

			planned_start_date = add_months(today(), months=-1)
			work_order = make_wo_order_test_record(
				item=bom_item, qty=10, bom_no=bom, planned_start_date=planned_start_date
			)

			work_order1 = make_wo_order_test_record(
				item=bom_item, qty=30, bom_no=bom, planned_start_date=planned_start_date, do_not_submit=1
			)

			self.assertRaises(CapacityError, work_order1.submit)

			frappe.db.set_single_value("Manufacturing Settings", {"capacity_planning_for_days": 30})

			work_order1.reload()
			work_order1.submit()
			self.assertTrue(work_order1.docstatus, 1)

			work_order1.cancel()
			work_order.cancel()

	def test_planned_qty_updates_after_closing_work_order(self):
		item_code = "_Test FG Item"
		fg_warehouse = "_Test Warehouse 1 - _TC"

		planned_before = (
			frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": fg_warehouse}, "planned_qty")
			or 0
		)

		wo = make_wo_order_test_record(item=item_code, fg_warehouse=fg_warehouse, qty=10)

		planned_after_submit = (
			frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": fg_warehouse}, "planned_qty")
			or 0
		)
		self.assertEqual(planned_after_submit, planned_before + 10)

		close_work_order(wo.name, "Closed")

		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), "Closed")

		planned_after_close = (
			frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": fg_warehouse}, "planned_qty")
			or 0
		)
		self.assertEqual(planned_after_close, planned_before)

	def test_work_order_with_non_transfer_item(self):
		frappe.db.set_single_value("Manufacturing Settings", "backflush_raw_materials_based_on", "BOM")

		items = {"Finished Good Transfer Item": 1, "_Test FG Item": 1, "_Test FG Item 1": 0}
		for item, allow_transfer in items.items():
			make_item(item, {"include_item_in_manufacturing": allow_transfer})

		fg_item = "Finished Good Transfer Item"
		test_stock_entry.make_stock_entry(
			item_code="_Test FG Item", target="_Test Warehouse - _TC", qty=1, basic_rate=100
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test FG Item 1", target="_Test Warehouse - _TC", qty=1, basic_rate=100
		)

		if not frappe.db.get_value("BOM", {"item": fg_item}):
			make_bom(item=fg_item, raw_materials=["_Test FG Item", "_Test FG Item 1"])

		wo = make_wo_order_test_record(production_item=fg_item)
		ste = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 1))
		ste.insert()
		ste.submit()
		self.assertEqual(len(ste.items), 1)
		ste1 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1))
		self.assertEqual(len(ste1.items), 3)

	def test_cost_center_for_manufacture(self):
		wo_order = make_wo_order_test_record()
		ste = frappe.get_doc(
			make_stock_entry(wo_order.name, "Material Transfer for Manufacture", wo_order.qty)
		)
		ste.save()
		self.assertEqual(ste.get("items")[0].get("cost_center"), "_Test Cost Center - _TC")

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 0})
	def test_cost_center_for_manufacture_falls_back_to_item_group_default(self):
		# "_Test Item Group" is master data with buying_cost_center already set to
		# "_Test Cost Center 2 - _TC" for "_Test Company"; only the FG item and its
		# BOM need to be created, since no existing item in that group has one.
		fg_item = make_item(
			"_Test FG Item For Item Group Cost Center",
			{"is_stock_item": 1, "item_group": "_Test Item Group", "include_item_in_manufacturing": 1},
		)

		if not frappe.db.exists("BOM", {"item": fg_item.name, "is_active": 1, "is_default": 1}):
			make_bom(item=fg_item.name, raw_materials=["_Test Item"])

		wo_order = make_wo_order_test_record(
			production_item=fg_item.name, skip_transfer=1, source_warehouse="_Test Warehouse - _TC"
		)
		ste = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", wo_order.qty))
		ste.insert()

		fg_row = next(d for d in ste.items if d.is_finished_item)
		self.assertEqual(fg_row.cost_center, "_Test Cost Center 2 - _TC")

	def test_default_fg_warehouse_prefers_bom_then_company_over_item(self):
		fg_item = make_item(
			properties={
				"is_stock_item": 1,
				"item_defaults": [
					{"company": "_Test Company", "default_warehouse": "_Test Warehouse 1 - _TC"}
				],
			}
		).name
		bom = make_bom(item=fg_item, raw_materials=["_Test Item"])
		frappe.db.set_value("Company", "_Test Company", "default_fg_warehouse", "Finished Goods - _TC")

		def get_fg_warehouse():
			wo = frappe.new_doc(
				"Work Order", company="_Test Company", production_item=fg_item, bom_no=bom.name, qty=1
			)
			wo.get_items_and_operations_from_bom()
			return wo.fg_warehouse

		self.assertEqual(get_fg_warehouse(), "Finished Goods - _TC")

		frappe.db.set_value("BOM", bom.name, "default_target_warehouse", "_Test Warehouse - _TC")
		self.assertEqual(get_fg_warehouse(), "_Test Warehouse - _TC")

		other_company_warehouse = create_warehouse(
			"_Test Other Company FG Warehouse", company="_Test Company 1"
		)
		frappe.db.set_value("BOM", bom.name, "default_target_warehouse", other_company_warehouse)
		self.assertEqual(get_fg_warehouse(), "Finished Goods - _TC")

		frappe.db.set_value("Company", "_Test Company", "default_fg_warehouse", None)
		self.assertEqual(get_fg_warehouse(), "_Test Warehouse 1 - _TC")

	def test_changed_header_source_warehouse_wins_over_bom_rows(self):
		fg_item = make_item(properties={"is_stock_item": 1}).name
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		bom = make_bom(
			item=fg_item, raw_materials=[rm_item], source_warehouse="Stores - _TC", do_not_save=True
		)
		bom.default_source_warehouse = "Stores - _TC"
		bom.submit()

		wo = frappe.new_doc(
			"Work Order", company="_Test Company", production_item=fg_item, bom_no=bom.name, qty=1
		)
		wo.get_items_and_operations_from_bom()
		wo.update({"source_warehouse": "_Test Warehouse - _TC", "qty": 2})
		wo.get_items_and_operations_from_bom()
		self.assertEqual(wo.required_items[0].source_warehouse, "_Test Warehouse - _TC")

	def test_operation_time_with_batch_size(self):
		fg_item = "Test Batch Size Item For BOM"
		rm1 = "Test Batch Size Item RM 1 For BOM"

		for item in ["Test Batch Size Item For BOM", "Test Batch Size Item RM 1 For BOM"]:
			make_item(item, {"include_item_in_manufacturing": 1, "is_stock_item": 1})

		bom_name = frappe.db.get_value("BOM", {"item": fg_item, "is_active": 1, "with_operations": 1}, "name")

		if not bom_name:
			bom = make_bom(item=fg_item, rate=1000, raw_materials=[rm1], do_not_save=True)
			bom.with_operations = 1
			operation = make_operation(operation="Batch Size Operation")
			operation.create_job_card_based_on_batch_size = 1
			operation.save()

			bom.append(
				"operations",
				{
					"operation": "Batch Size Operation",
					"workstation": "_Test Workstation 1",
					"description": "Test Data",
					"operating_cost": 100,
					"time_in_mins": 40,
					"batch_size": 5,
				},
			)

			bom.save()
			bom.submit()
			bom_name = bom.name

		work_order = make_wo_order_test_record(
			item=fg_item, planned_start_date=now(), qty=1, do_not_save=True
		)

		work_order.set_work_order_operations()
		work_order.save()
		self.assertEqual(work_order.operations[0].time_in_mins, 8.0)

		work_order1 = make_wo_order_test_record(
			item=fg_item, planned_start_date=now(), qty=5, do_not_save=True
		)

		work_order1.set_work_order_operations()
		work_order1.save()
		self.assertEqual(work_order1.operations[0].time_in_mins, 40.0)

	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_batch_size_for_fg_item(self):
		fg_item = "Test Batch Size Item For BOM 3"
		rm1 = "Test Batch Size Item RM 1 For BOM 3"

		frappe.db.set_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order", 0)
		for item in ["Test Batch Size Item For BOM 3", "Test Batch Size Item RM 1 For BOM 3"]:
			item_args = {"include_item_in_manufacturing": 1, "is_stock_item": 1}

			if item == fg_item:
				item_args["has_batch_no"] = 1
				item_args["create_new_batch"] = 1
				item_args["batch_number_series"] = "TBSI3.#####"

			make_item(item, item_args)

		bom_name = frappe.db.get_value("BOM", {"item": fg_item, "is_active": 1, "with_operations": 1}, "name")

		if not bom_name:
			bom = make_bom(item=fg_item, rate=1000, raw_materials=[rm1], do_not_save=True)
			bom.save()
			bom.submit()
			bom_name = bom.name

		ste1 = test_stock_entry.make_stock_entry(
			item_code=rm1, target="_Test Warehouse - _TC", qty=32, basic_rate=5000.0
		)

		work_order = make_wo_order_test_record(
			item=fg_item, skip_transfer=True, planned_start_date=now(), qty=1
		)
		ste1 = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
		for row in ste1.get("items"):
			if row.is_finished_item:
				self.assertEqual(row.item_code, fg_item)

		work_order = make_wo_order_test_record(
			item=fg_item, skip_transfer=True, planned_start_date=now(), qty=1
		)
		frappe.db.set_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order", 1)
		ste1 = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
		for row in ste1.get("items"):
			if row.is_finished_item:
				self.assertEqual(row.item_code, fg_item)

		work_order = make_wo_order_test_record(
			item=fg_item,
			skip_transfer=True,
			planned_start_date=now(),
			qty=30,
			do_not_save=True,
			source_warehouse="_Test Warehouse - _TC",
		)
		work_order.batch_size = 10
		work_order.insert()
		work_order.submit()
		self.assertEqual(work_order.has_batch_no, 1)
		batches = frappe.get_all("Batch", filters={"reference_name": work_order.name})
		self.assertEqual(len(batches), 3)
		batches = [batch.name for batch in batches]

		ste1 = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 10))
		for row in ste1.get("items"):
			if row.is_finished_item:
				self.assertEqual(row.item_code, fg_item)
				self.assertEqual(row.qty, 10)

				bundle_id = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
				for bundle_row in bundle_id.get("entries"):
					self.assertIn(bundle_row.batch_no, batches)
					batches.remove(bundle_row.batch_no)

		ste1.submit()

		remaining_batches = []
		ste1 = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 20))
		for row in ste1.get("items"):
			if row.is_finished_item:
				self.assertEqual(row.item_code, fg_item)
				self.assertEqual(row.qty, 20)

				bundle_id = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
				for bundle_row in bundle_id.get("entries"):
					self.assertIn(bundle_row.batch_no, batches)
					remaining_batches.append(bundle_row.batch_no)

		self.assertEqual(sorted(remaining_batches), sorted(batches))

		frappe.db.set_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order", 0)

	def test_partial_entries_consume_all_transferred_materials(self):
		consumption = "Material Consumption for Manufacture"
		for loss, continuous, steps in (
			(10, 0, [("Manufacture", 5, 5), ("Manufacture", 5, 5)]),
			(0, 1, [(consumption, 4, 4), (consumption, 6, 6)]),
		):
			with (
				self.subTest(loss=loss, continuous=continuous),
				self.change_settings(
					"Manufacturing Settings",
					{
						"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
						"material_consumption": continuous,
					},
				),
			):
				work_order, raw_materials = make_transfer_based_work_order(1, loss)
				for purpose, qty, raw_material_qty in steps:
					entry = frappe.get_doc(make_stock_entry(work_order.name, purpose, qty))
					self.assertEqual(
						{row.item_code: row.qty for row in entry.items if row.s_warehouse},
						{raw_materials[0]: raw_material_qty},
					)
					entry.submit()

				self.assertEqual(get_bin(raw_materials[0], work_order.wip_warehouse).actual_qty, 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_bom_backflush_consumes_full_rate_after_process_loss(self):
		work_order, raw_materials = make_transfer_based_work_order(1, 10)
		for _ in range(2):
			entry = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5))
			self.assertEqual(
				{row.item_code: row.qty for row in entry.items if row.s_warehouse},
				{raw_materials[0]: 5},
			)
			entry.submit()

		work_order.reload()
		self.assertEqual(work_order.status, "Completed")
		self.assertEqual(work_order.produced_qty, 9)
		self.assertEqual(work_order.process_loss_qty, 1)
		self.assertEqual(get_bin(raw_materials[0], work_order.wip_warehouse).actual_qty, 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	def test_transfer_based_manufacture_keeps_whole_number_share_below_precision(self):
		"""1 Nos for 250 FG: a Manufacture for 1 takes the whole unit, not 0.004 rounded to 0."""
		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)
		rm_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], quantity=250)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=1, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=250, source_warehouse="Stores - _TC"
		)
		frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 250)).submit()

		manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
		self.assertEqual([row.qty for row in manufacture.items if row.item_code == rm_item], [1])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
			"material_consumption": 1,
		},
	)
	def test_material_consumption_in_stages(self):
		consumption = "Material Consumption for Manufacture"
		work_order, raw_materials = make_transfer_based_work_order(2)
		first_stage = frappe.get_doc(make_stock_entry(work_order.name, consumption, 5))
		first_stage.remove(next(row for row in first_stage.items if row.item_code == raw_materials[1]))
		first_stage.submit()

		# the second material is still due for the first 5
		second_stage = frappe.get_doc(make_stock_entry(work_order.name, consumption, 5))
		self.assertEqual(
			{row.item_code: row.qty for row in second_stage.items if row.s_warehouse},
			{raw_materials[0]: 5, raw_materials[1]: 5},
		)
		second_stage.submit()

		# more than is pending only consumes what is left
		last_stage = frappe.get_doc(make_stock_entry(work_order.name, consumption, 10))
		self.assertEqual(
			{row.item_code: row.qty for row in last_stage.items if row.s_warehouse},
			{raw_materials[1]: 5},
		)
		last_stage.submit()
		for item in raw_materials:
			self.assertEqual(get_bin(item, work_order.wip_warehouse).actual_qty, 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_material_consumption_mixed_with_manufacture(self):
		consumption = "Material Consumption for Manufacture"
		work_order, raw_materials = make_transfer_based_work_order(2)
		first_consumption = frappe.get_doc(make_stock_entry(work_order.name, consumption, 5))
		first_consumption.remove(
			next(row for row in first_consumption.items if row.item_code == raw_materials[1])
		)
		first_consumption.submit()

		manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5))
		self.assertEqual(
			{row.item_code: row.qty for row in manufacture.items if row.s_warehouse},
			{raw_materials[0]: 5, raw_materials[1]: 5},
		)
		manufacture.submit()

		last_consumption = frappe.get_doc(make_stock_entry(work_order.name, consumption, 5))
		self.assertEqual(
			{row.item_code: row.qty for row in last_consumption.items if row.s_warehouse},
			{raw_materials[1]: 5},
		)
		last_consumption.submit()
		frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5)).submit()
		for item in raw_materials:
			self.assertEqual(get_bin(item, work_order.wip_warehouse).actual_qty, 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "backflush_raw_materials_based_on": "BOM"}
	)
	def test_skip_transfer_work_order_in_process_after_consumption(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=20, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=10,
			source_warehouse="Stores - _TC",
			skip_transfer=1,
		)
		consumption = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Consumption for Manufacture", 5)
		)
		consumption.submit()
		self.assertEqual(work_order.reload().status, "In Process")

		consumption.cancel()
		self.assertEqual(work_order.reload().status, "Not Started")

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_partial_material_consumption(self):
		wo_order = make_wo_order_test_record(planned_start_date=now(), qty=4)

		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=20, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			target="_Test Warehouse - _TC",
			qty=20,
			basic_rate=1000.0,
		)

		s = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 4))
		s.submit()

		ste1 = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 2))
		ste1.submit()

		ste3 = frappe.get_doc(make_stock_entry(wo_order.name, "Material Consumption for Manufacture", 2))
		self.assertEqual(ste3.fg_completed_qty, 2)

		expected_qty = {"_Test Item": 2, "_Test Item Home Desktop 100": 4}
		for row in ste3.items:
			self.assertEqual(row.qty, expected_qty.get(row.item_code))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"material_consumption": 0,
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
		},
	)
	def test_extra_material_transfer(self):
		wo_order = make_wo_order_test_record(planned_start_date=now(), qty=4)

		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=20, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			target="_Test Warehouse - _TC",
			qty=20,
			basic_rate=1000.0,
		)

		itemwise_qty = {}
		s = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 4))
		for row in s.items:
			row.qty = row.qty + 2
			itemwise_qty.setdefault(row.item_code, row.qty)

		s.submit()

		ste3 = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 2))
		for ste_row in ste3.items:
			if itemwise_qty.get(ste_row.item_code) and ste_row.s_warehouse:
				self.assertEqual(ste_row.qty, itemwise_qty.get(ste_row.item_code) / 2)

		ste3.submit()

		ste2 = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 2))
		for ste_row in ste2.items:
			if itemwise_qty.get(ste_row.item_code) and ste_row.s_warehouse:
				self.assertEqual(ste_row.qty, itemwise_qty.get(ste_row.item_code) / 2)

	def test_make_stock_entry_for_customer_provided_item(self):
		finished_item = "Test Item for Make Stock Entry 1"
		make_item(finished_item, {"include_item_in_manufacturing": 1, "is_stock_item": 1})

		customer_provided_item = "CUST-0987"
		make_item(
			customer_provided_item,
			{
				"is_purchase_item": 0,
				"is_customer_provided_item": 1,
				"is_stock_item": 1,
				"include_item_in_manufacturing": 1,
				"customer": "_Test Customer",
			},
		)

		if not frappe.db.exists("BOM", {"item": finished_item}):
			make_bom(item=finished_item, raw_materials=[customer_provided_item], rm_qty=1)

		company = "_Test Company with perpetual inventory"
		customer_warehouse = create_warehouse("Test Customer Provided Warehouse", company=company)
		wo = make_wo_order_test_record(
			item=finished_item, qty=1, source_warehouse=customer_warehouse, company=company
		)

		ste = frappe.get_doc(make_stock_entry(wo.name, purpose="Material Transfer for Manufacture"))
		ste.insert()

		self.assertEqual(len(ste.items), 1)
		for item in ste.items:
			self.assertEqual(item.allow_zero_valuation_rate, 1)
			self.assertEqual(item.valuation_rate, 0)

	def test_valuation_rate_missing_on_make_stock_entry(self):
		item_name = "Test Valuation Rate Missing"
		rm_item = "_Test raw material item"
		make_item(
			item_name,
			{
				"is_stock_item": 1,
				"include_item_in_manufacturing": 1,
			},
		)
		make_item(
			"_Test raw material item",
			{
				"is_stock_item": 1,
				"include_item_in_manufacturing": 1,
			},
		)

		if not frappe.db.get_value("BOM", {"item": item_name}):
			make_bom(item=item_name, raw_materials=[rm_item], rm_qty=1)

		company = "_Test Company with perpetual inventory"
		source_warehouse = create_warehouse("Test Valuation Rate Missing Warehouse", company=company)
		wo = make_wo_order_test_record(
			item=item_name, qty=1, source_warehouse=source_warehouse, company=company
		)

		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture"))
		self.assertRaises(frappe.ValidationError, stock_entry.save)

	def test_wo_completion_with_pl_bom(self):
		from erpnext.manufacturing.doctype.bom.test_bom import (
			create_bom_with_process_loss_item,
			create_process_loss_bom_items,
		)

		qty = 10
		source_warehouse = "Stores - _TC"
		wip_warehouse = "_Test Warehouse - _TC"
		fg_item_non_whole, _, bom_item = create_process_loss_bom_items()

		test_stock_entry.make_stock_entry(
			item_code=bom_item.item_code, target=source_warehouse, qty=qty, basic_rate=100
		)

		bom_no = f"BOM-{fg_item_non_whole.item_code}-001"
		if not frappe.db.exists("BOM", bom_no):
			bom_doc = create_bom_with_process_loss_item(
				fg_item_non_whole,
				bom_item,
				fg_qty=1,
				process_loss_percentage=10,
				company="_Test Company",
			)
			bom_doc.submit()

		wo = make_wo_order_test_record(
			production_item=fg_item_non_whole.item_code,
			bom_no=bom_no,
			wip_warehouse=wip_warehouse,
			qty=qty,
			skip_transfer=1,
			source_warehouse=wip_warehouse,
			stock_uom=fg_item_non_whole.stock_uom,
		)

		se = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", qty))
		se.get("items")[0].s_warehouse = "Stores - _TC"
		se.get("items")[0].t_warehouse = wip_warehouse
		se.insert()
		se.submit()

		se = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", qty))
		se.insert()
		se.submit()

		# Testing stock entry values
		items = se.get("items")
		self.assertEqual(len(items), 2, "There should be 3 items including process loss.")
		fg_item = items[1]

		self.assertEqual(fg_item.qty, qty - 1)
		self.assertEqual(se.process_loss_percentage, 10)
		self.assertEqual(se.process_loss_qty, 1)

		wo.load_from_db()
		self.assertEqual(wo.status, "Completed")

		from erpnext.stock.stock_balance import get_planned_qty

		completed_planned_qty = get_bin(wo.production_item, wo.fg_warehouse).planned_qty
		expected_completed_qty = get_planned_qty(wo.production_item, wo.fg_warehouse)

		se.cancel()
		wo.reload()
		self.assertEqual(wo.status, "In Process")
		cancelled_planned_qty = get_bin(wo.production_item, wo.fg_warehouse).planned_qty
		expected_cancelled_qty = get_planned_qty(wo.production_item, wo.fg_warehouse)

		self.assertEqual(completed_planned_qty, expected_completed_qty)
		self.assertEqual(cancelled_planned_qty, expected_cancelled_qty)

	@timeout(seconds=60)
	def test_job_card_secondary_item(self):
		items = [
			"Test FG Item for Scrap Item Test",
			"Test RM Item 1 for Scrap Item Test",
			"Test RM Item 2 for Scrap Item Test",
		]

		job_cards = frappe.get_all(
			"Job Card Time Log",
			fields=["parent as name", "docstatus"],
			order_by="creation asc",  # pg-ok: dropped under distinct on PG — set is just iterated to cancel, order irrelevant
			distinct=True,
		)

		for job_card in job_cards:
			if job_card.docstatus == 1:
				frappe.get_doc("Job Card", job_card.name).cancel()

			frappe.delete_doc("Job Card Time Log", job_card.name)

		company = "_Test Company with perpetual inventory"
		for item_code in items:
			create_item(
				item_code=item_code,
				is_stock_item=1,
				is_purchase_item=1,
				opening_stock=100,
				valuation_rate=10,
				company=company,
				warehouse="Stores - TCP1",
			)

		item = "Test FG Item for Scrap Item Test"
		raw_materials = ["Test RM Item 1 for Scrap Item Test", "Test RM Item 2 for Scrap Item Test"]
		if not frappe.db.get_value("BOM", {"item": item}):
			bom = make_bom(
				item=item, source_warehouse="Stores - TCP1", raw_materials=raw_materials, do_not_save=True
			)
			bom.with_operations = 1
			bom.append(
				"operations",
				{
					"operation": "_Test Operation 1",
					"workstation": "_Test Workstation 1",
					"hour_rate": 20,
					"time_in_mins": 60,
				},
			)

			bom.submit()

		wo_order = make_wo_order_test_record(
			item=item, company=company, planned_start_date=now(), qty=20, skip_transfer=1
		)
		job_card = frappe.db.get_value("Job Card", {"work_order": wo_order.name}, "name")
		update_job_card(job_card)

		stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 10))
		for row in stock_entry.items:
			if row.secondary_item_type or row.valuation_type:
				self.assertEqual(row.qty, 1)

		# Partial Job Card 1 with qty 10
		wo_order = make_wo_order_test_record(
			item=item, company=company, planned_start_date=add_days(now(), 60), qty=20, skip_transfer=1
		)
		job_card = frappe.db.get_value("Job Card", {"work_order": wo_order.name}, "name")
		update_job_card(job_card, 10, 1)

		stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 10))
		for row in stock_entry.items:
			if row.secondary_item_type or row.valuation_type:
				self.assertEqual(row.qty, 2)

		# Partial Job Card 2 with qty 10
		operations = []
		wo_order.load_from_db()
		for row in wo_order.operations:
			n_dict = row.as_dict()
			n_dict["qty"] = 10
			n_dict["pending_qty"] = 10
			operations.append(n_dict)

		make_job_card(wo_order.name, operations)
		job_card = frappe.db.get_value("Job Card", {"work_order": wo_order.name, "docstatus": 0}, "name")

	def test_close_work_order(self):
		items = [
			"Test FG Item for Closed WO",
			"Test RM Item 1 for Closed WO",
			"Test RM Item 2 for Closed WO",
		]

		company = "_Test Company with perpetual inventory"
		for item_code in items:
			create_item(
				item_code=item_code,
				is_stock_item=1,
				is_purchase_item=1,
				opening_stock=100,
				valuation_rate=10,
				company=company,
				warehouse="Stores - TCP1",
			)

		item = "Test FG Item for Closed WO"
		raw_materials = ["Test RM Item 1 for Closed WO", "Test RM Item 2 for Closed WO"]
		if not frappe.db.get_value("BOM", {"item": item}):
			bom = make_bom(
				item=item, source_warehouse="Stores - TCP1", raw_materials=raw_materials, do_not_save=True
			)
			bom.with_operations = 1
			bom.append(
				"operations",
				{
					"operation": "_Test Operation 1",
					"workstation": "_Test Workstation 1",
					"hour_rate": 20,
					"time_in_mins": 60,
				},
			)

			bom.submit()

		wo_order = make_wo_order_test_record(
			item=item, company=company, planned_start_date=now(), qty=20, skip_transfer=1
		)
		job_cards = frappe.db.get_value("Job Card", {"work_order": wo_order.name}, "name")

		if len(job_cards) == len(bom.operations):
			for jc in job_cards:
				job_card_doc = frappe.get_doc("Job Card", jc)
				job_card_doc.append(
					"time_logs",
					{"from_time": now(), "time_in_mins": 60, "completed_qty": job_card_doc.for_quantity},
				)

				job_card_doc.submit()

			close_work_order(wo_order, "Closed")
			self.assertEqual(wo_order.get("status"), "Closed")

	def test_fix_time_operations(self):
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": "_Test FG Item 2",
				"is_active": 1,
				"is_default": 1,
				"quantity": 1.0,
				"company": "_Test Company",
				"with_operations": 1,
				"operations": [
					{
						"operation": "_Test Operation 1",
						"description": "_Test",
						"workstation": "_Test Workstation 1",
						"time_in_mins": 60,
						"operating_cost": 140,
						"fixed_time": 1,
					}
				],
				"items": [
					{
						"amount": 5000.0,
						"doctype": "BOM Item",
						"item_code": "_Test Item",
						"parentfield": "items",
						"qty": 1.0,
						"rate": 5000.0,
					},
				],
			}
		)
		bom.save()
		bom.submit()

		wo1 = make_wo_order_test_record(
			item=bom.item, bom_no=bom.name, qty=1, skip_transfer=1, do_not_submit=1
		)
		wo2 = make_wo_order_test_record(
			item=bom.item, bom_no=bom.name, qty=2, skip_transfer=1, do_not_submit=1
		)

		self.assertEqual(wo1.operations[0].time_in_mins, wo2.operations[0].time_in_mins)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "Material Transferred for Manufacture"},
	)
	def test_partial_manufacture_entries(self):
		wo_order = make_wo_order_test_record(planned_start_date=now(), qty=100)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=120, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			target="_Test Warehouse - _TC",
			qty=240,
			basic_rate=1000.0,
		)

		sm = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 100))
		for row in sm.get("items"):
			if row.get("item_code") == "_Test Item":
				row.qty = 120

		sm.submit()

		s = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 90))
		for row in s.get("items"):
			if row.get("item_code") == "_Test Item":
				self.assertEqual(row.get("qty"), 108)
		s.submit()

		s1 = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 5))
		for row in s1.get("items"):
			if row.get("item_code") == "_Test Item":
				self.assertEqual(row.get("qty"), 6)
		s1.submit()

		s2 = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 5))
		for row in s2.get("items"):
			if row.get("item_code") == "_Test Item":
				self.assertEqual(row.get("qty"), 6)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	def test_finished_good_row_for_item_without_serial_or_batch(self):
		fg_item = make_item("_Test FG Without Serial Or Batch", {"is_stock_item": 1}).name
		rm_item = make_item("_Test RM For FG Without Serial Or Batch", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item])
		wo = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=1,
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
		)

		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1))

		self.assertEqual([row.item_code for row in stock_entry.items if row.is_finished_item], [fg_item])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	def test_manufacturing_user_submits_work_order_that_creates_batches(self):
		from erpnext.buying.test_utils import create_user_with_roles

		fg_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "MUWO-.#####",
			}
		).name
		rm_item = make_item(properties={"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item])
		user = create_user_with_roles("wo-manufacturing-user@example.com", "Manufacturing User").name
		with self.set_user(user):
			wo = make_wo_order_test_record(
				item=fg_item, qty=2, batch_size=1, skip_transfer=1, source_warehouse="_Test Warehouse - _TC"
			)

		self.assertEqual(frappe.db.count("Batch", {"reference_name": wo.name}), 2)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	def test_auto_batch_creation(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		fg_item = frappe.generate_hash(length=20)
		child_item = frappe.generate_hash(length=20)

		bom_tree = {fg_item: {child_item: {}}}

		create_nested_bom(bom_tree, prefix="")

		item = frappe.get_doc("Item", fg_item)
		item.has_batch_no = 1
		item.create_new_batch = 0
		item.save()

		wo_order = make_wo_order_test_record(item=fg_item, do_not_submit=True)
		self.assertRaisesRegex(frappe.ValidationError, "Automatically Create New Batch", wo_order.submit)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_auto_serial_no_creation(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		fg_item = frappe.generate_hash(length=20)
		child_item = frappe.generate_hash(length=20)

		bom_tree = {fg_item: {child_item: {}}}

		create_nested_bom(bom_tree, prefix="")

		item = frappe.get_doc("Item", fg_item)
		item.has_serial_no = 1
		item.serial_no_series = f"{item.name}.#####"
		item.save()

		other_item = make_item(f"{fg_item}-other", {"has_serial_no": 1})
		for item_code, number in (
			(item.name, f"{item.name.upper()}00001"),
			(other_item.name, f"{item.name}00002"),
		):
			frappe.get_doc(
				doctype="Serial No", item_code=item_code, serial_no=number, company="_Test Company"
			).insert()

		try:
			wo_order = make_wo_order_test_record(item=fg_item, qty=2, skip_transfer=True)
			serial_nos = self.get_serial_nos_for_fg(wo_order.name)
			serials = frappe.get_all(
				"Serial No",
				filters={"work_order": wo_order.name},
				fields=["name", "serial_no", "item_code", "status"],
				order_by="serial_no",
			)
			self.assertEqual([d.serial_no for d in serials], [f"{item.name}00002", f"{item.name}00003"])
			for serial in serials:
				self.assertNotEqual(serial.name, serial.serial_no)
				self.assertEqual(serial.item_code, item.name)
				self.assertEqual(serial.status, "Inactive")

			stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 10))
			stock_entry.set_work_order_details()
			for row in stock_entry.items:
				if row.item_code == fg_item:
					self.assertTrue(row.serial_and_batch_bundle)
					self.assertEqual(
						sorted(get_serial_nos_from_bundle(row.serial_and_batch_bundle)), sorted(serial_nos)
					)

		except frappe.MandatoryError:
			self.fail("Batch generation causing failing in Work Order")

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_auto_serial_no_series_with_fieldname(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		fg_item = frappe.generate_hash(length=20)
		create_nested_bom({fg_item: {frappe.generate_hash(length=20): {}}}, prefix="")

		item = frappe.get_doc("Item", fg_item)
		item.has_serial_no = 1
		item.serial_no_series = "WOF-.{work_order}.-.#####"
		item.save()

		wo_order = make_wo_order_test_record(item=fg_item, qty=1, skip_transfer=True)
		serial_nos = frappe.get_all("Serial No", {"work_order": wo_order.name}, pluck="serial_no")
		self.assertEqual(serial_nos, [f"WOF-{wo_order.name}-00001"])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_auto_serial_no_batch_creation(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_nested_bom

		fg_item = frappe.generate_hash(length=20)
		child_item = frappe.generate_hash(length=20)

		bom_tree = {fg_item: {child_item: {}}}

		create_nested_bom(bom_tree, prefix="")

		item = frappe.get_doc("Item", fg_item)
		item.update(
			{
				"has_serial_no": 1,
				"has_batch_no": 1,
				"serial_no_series": f"SN-TEST-{item.name}.#####",
				"create_new_batch": 1,
				"batch_number_series": f"BATCH-TEST-{item.name}.#####",
			}
		)
		item.save()

		try:
			wo_order = make_wo_order_test_record(item=fg_item, batch_size=5, qty=10, skip_transfer=True)
			serial_nos = self.get_serial_nos_for_fg(wo_order.name)

			stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 10))
			stock_entry.set_work_order_details()
			for row in stock_entry.items:
				if row.item_code == fg_item:
					self.assertTrue(row.serial_and_batch_bundle)
					self.assertEqual(
						sorted(get_serial_nos_from_bundle(row.serial_and_batch_bundle)), sorted(serial_nos)
					)

					sn_doc = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
					for row in sn_doc.entries:
						self.assertTrue(row.serial_no)
						self.assertTrue(row.batch_no)

		except frappe.MandatoryError:
			self.fail("Batch generation causing failing in Work Order")

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"make_serial_no_batch_from_work_order": 1, "overproduction_percentage_for_work_order": 100},
	)
	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_manufacture_entry_without_work_order_serial_nos(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1, "has_serial_no": 1}).name
		frappe.db.set_value("Item", fg_item, "serial_no_series", f"{fg_item}-.#####")
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=2, basic_rate=100
		)

		wo_order = make_wo_order_test_record(
			item=fg_item, qty=1, skip_transfer=True, source_warehouse="_Test Warehouse - _TC"
		)
		frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 1)).submit()

		stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 1))
		stock_entry.submit()

		stock_entry.reload()
		fg_row = next(row for row in stock_entry.items if row.is_finished_item)
		self.assertEqual(len(get_serial_nos_from_bundle(fg_row.serial_and_batch_bundle)), 1)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"make_serial_no_batch_from_work_order": 1, "overproduction_percentage_for_work_order": 100},
	)
	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_manufacture_entry_after_work_order_batches_are_used_up(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=2, basic_rate=100
		)

		wo_order = make_wo_order_test_record(
			item=fg_item, qty=1, skip_transfer=True, source_warehouse="_Test Warehouse - _TC"
		)
		frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 1)).submit()

		stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 1))
		stock_entry.submit()

		stock_entry.reload()
		fg_row = next(row for row in stock_entry.items if row.is_finished_item)
		batch_no = get_batch_from_bundle(fg_row.serial_and_batch_bundle)
		self.assertNotEqual(frappe.db.get_value("Batch", batch_no, "reference_name"), wo_order.name)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	def test_batch_finished_good_bundle_is_net_of_process_loss(self):
		wo_order = make_batch_finished_good_work_order(process_loss_percentage=10)
		stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 10))
		stock_entry.insert()
		stock_entry.submit()

		fg_row = next(row for row in stock_entry.items if row.is_finished_item)
		self.assertEqual(fg_row.qty, 9)
		bundle = frappe.get_doc("Serial and Batch Bundle", fg_row.serial_and_batch_bundle)
		self.assertEqual(bundle.total_qty, 9)
		self.assertEqual(
			frappe.db.get_value("Batch", bundle.entries[0].batch_no, "reference_name"), wo_order.name
		)

		wo_order.reload()
		self.assertEqual(wo_order.status, "Completed")
		self.assertEqual(wo_order.produced_qty, 9)
		self.assertEqual(wo_order.process_loss_qty, 1)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	def test_reset_batch_finished_good_bundle_takes_stock_qty(self):
		for conversion_factor in (2, None):
			wo_order = make_batch_finished_good_work_order(
				fg_properties={"uoms": [{"uom": "Box", "conversion_factor": 2}]}
			)
			stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 10))
			fg_row = next(row for row in stock_entry.items if row.is_finished_item)
			fg_row.update(
				{
					"serial_and_batch_bundle": None,
					"uom": "Box",
					"conversion_factor": conversion_factor,
					"qty": 5,
				}
			)
			stock_entry.insert()

			self.assertEqual(
				frappe.db.get_value("Serial and Batch Bundle", fg_row.serial_and_batch_bundle, "total_qty"),
				10,
			)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	def test_work_order_without_serial_no_series_is_not_submitted(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1, "has_serial_no": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1)

		wo_order = make_wo_order_test_record(item=fg_item, qty=1, skip_transfer=True, do_not_submit=True)
		self.assertRaisesRegex(frappe.ValidationError, "Serial Number Series", wo_order.submit)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"make_serial_no_batch_from_work_order": 1, "overproduction_percentage_for_work_order": 100},
	)
	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_no_reset_message_for_empty_finished_good_row(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=2, basic_rate=100
		)

		wo_order = make_wo_order_test_record(
			item=fg_item, qty=1, skip_transfer=True, source_warehouse="_Test Warehouse - _TC"
		)
		frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 1)).submit()

		frappe.clear_messages()
		frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 1)).insert()
		self.assertNotIn("has been reset", str(frappe.message_log))

	def get_serial_nos_for_fg(self, work_order):
		serial_nos = []
		for row in frappe.get_all("Serial No", filters={"work_order": work_order}):
			serial_nos.append(row.name)

		return serial_nos

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "Material Transferred for Manufacture"},
	)
	def test_manufacture_entry_mapped_idx_with_exploded_bom(self):
		"""Test if WO containing BOM with partial exploded items and scrap items, maps idx correctly."""
		test_stock_entry.make_stock_entry(
			item_code="_Test Item",
			target="_Test Warehouse - _TC",
			basic_rate=5000.0,
			qty=2,
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			target="_Test Warehouse - _TC",
			basic_rate=1000.0,
			qty=2,
		)

		wo_order = make_wo_order_test_record(
			qty=1,
			use_multi_level_bom=1,
			skip_transfer=1,
		)

		ste_manu = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 1))

		for index, row in enumerate(ste_manu.get("items"), start=1):
			self.assertEqual(index, row.idx)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "Material Transferred for Manufacture"},
	)
	def test_work_order_multiple_material_transfer(self):
		"""
		Test transferring multiple RMs in separate Stock Entries.
		"""
		work_order = make_wo_order_test_record(planned_start_date=now(), qty=1)
		test_stock_entry.make_stock_entry(  # stock up RM
			item_code="_Test Item",
			target="_Test Warehouse - _TC",
			qty=1,
			basic_rate=5000.0,
		)
		test_stock_entry.make_stock_entry(  # stock up RM
			item_code="_Test Item Home Desktop 100",
			target="_Test Warehouse - _TC",
			qty=2,
			basic_rate=1000.0,
		)

		transfer_entry = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Transfer for Manufacture", 1)
		)
		del transfer_entry.get("items")[0]  # transfer only one RM
		transfer_entry.submit()

		# WO's "Material Transferred for Mfg" shows all is transferred, one RM is pending
		work_order.reload()
		self.assertEqual(work_order.material_transferred_for_manufacturing, 1)
		self.assertEqual(work_order.required_items[0].transferred_qty, 0)
		self.assertEqual(work_order.required_items[1].transferred_qty, 2)

		final_transfer_entry = frappe.get_doc(  # transfer last RM with For Quantity = 0
			make_stock_entry(work_order.name, "Material Transfer for Manufacture", 0)
		)
		final_transfer_entry.save()

		self.assertEqual(final_transfer_entry.fg_completed_qty, 0.0)
		self.assertEqual(final_transfer_entry.items[0].qty, 1)

		final_transfer_entry.submit()
		work_order.reload()

		# WO's "Material Transferred for Mfg" shows all is transferred, no RM is pending
		self.assertEqual(work_order.material_transferred_for_manufacturing, 1)
		self.assertEqual(work_order.required_items[0].transferred_qty, 1)
		self.assertEqual(work_order.required_items[1].transferred_qty, 2)

	def test_material_transferred_min_fraction_on_partial_pick_list(self):
		"""Pick-list flow (fg_completed_qty = 0): 'Material Transferred for Manufacturing'
		must reflect the least-transferred required item (the bottleneck), instead of being
		marked fully transferred prematurely when only some materials are transferred.
		"""
		work_order = make_wo_order_test_record(planned_start_date=now(), qty=2)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="_Test Warehouse - _TC", qty=10, basic_rate=1000.0
		)

		required_qty = {row.item_code: flt(row.required_qty) for row in work_order.required_items}

		# pick-list transfer: For Quantity = 0
		transfer_entry = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Transfer for Manufacture", 0)
		)
		self.assertEqual(transfer_entry.fg_completed_qty, 0.0)

		for item in transfer_entry.items:
			full_qty = required_qty[item.item_code]
			item.qty = full_qty if item.item_code == "_Test Item" else full_qty / 2
			item.transfer_qty = item.qty
		transfer_entry.submit()

		work_order.reload()
		transferred_qty = {row.item_code: flt(row.transferred_qty) for row in work_order.required_items}
		self.assertEqual(transferred_qty["_Test Item"], required_qty["_Test Item"])
		self.assertEqual(
			transferred_qty["_Test Item Home Desktop 100"],
			required_qty["_Test Item Home Desktop 100"] / 2,
		)
		# bottleneck fraction = 0.5 -> 0.5 * qty(2) = 1.0
		self.assertEqual(work_order.material_transferred_for_manufacturing, 1.0)

	def test_material_transferred_full_via_pick_list_flow(self):
		"""Pick-list flow with every required item fully transferred marks the work order
		as fully transferred (min fraction = 1.0)."""
		work_order = make_wo_order_test_record(planned_start_date=now(), qty=2)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="_Test Warehouse - _TC", qty=10, basic_rate=1000.0
		)

		required_qty = {row.item_code: flt(row.required_qty) for row in work_order.required_items}

		transfer_entry = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Transfer for Manufacture", 0)
		)
		self.assertEqual(transfer_entry.fg_completed_qty, 0.0)
		for item in transfer_entry.items:
			item.qty = required_qty[item.item_code]
			item.transfer_qty = item.qty
		transfer_entry.submit()

		work_order.reload()
		self.assertEqual(work_order.material_transferred_for_manufacturing, 2.0)

	def _make_shared_alternative_transfer(self):
		work_order = make_wo_order_test_record(planned_start_date=now(), qty=2)
		allow_alternative_item(work_order, "_Test Item Home Desktop 100", "_Test Item")
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=5000.0
		)

		transfer_entry = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Transfer for Manufacture", 2)
		)
		for item in transfer_entry.items:
			if item.item_code == "_Test Item Home Desktop 100":
				item.item_code = "_Test Item"
				item.original_item = "_Test Item Home Desktop 100"
		transfer_entry.submit()
		return work_order

	def test_return_needs_completed_or_closed_work_order(self):
		work_order = self._make_shared_alternative_transfer()

		return_entry = make_stock_return_entry(work_order.name)
		self.assertRaisesRegex(frappe.ValidationError, "Completed or Closed", return_entry.save)

	def test_return_entry_uses_work_order_company(self):
		"""Return Components must take the company from the Work Order, not the user default."""
		previous_default = frappe.defaults.get_user_default("company")
		self.addCleanup(self._set_default_company, previous_default)
		self._set_default_company("_Test Company 1")

		work_order = self._make_shared_alternative_transfer()
		self.assertEqual(work_order.company, "_Test Company")

		return_entry = make_stock_return_entry(work_order.name)
		self.assertEqual(return_entry.company, work_order.company)

	@staticmethod
	def _set_default_company(company):
		frappe.defaults.set_user_default("company", company)
		# new_doc caches a per doctype template, drop it so the changed default applies
		frappe.local.new_doc_templates.clear()

	def test_return_attribution_when_item_doubles_as_alternative(self):
		"""An item transferred for itself and as an alternative must return per requirement."""
		work_order = self._make_shared_alternative_transfer()

		work_order.reload()
		self.assertEqual(work_order.material_transferred_for_manufacturing, 2.0)
		close_work_order(work_order.name, "Closed")

		return_entry = make_stock_return_entry(work_order.name)
		rows_by_attribution = {row.original_item: row for row in return_entry.items}
		self.assertEqual(set(rows_by_attribution), {None, "_Test Item Home Desktop 100"})
		self.assertEqual(rows_by_attribution[None].qty, 2)
		self.assertEqual(rows_by_attribution["_Test Item Home Desktop 100"].qty, 4)

		return_entry.remove(rows_by_attribution[None])
		return_entry.items[0].qty = 2
		return_entry.save()
		return_entry.submit()

		work_order.reload()
		returned_by_item = {row.item_code: row.returned_qty for row in work_order.required_items}
		self.assertEqual(returned_by_item["_Test Item"], 0)
		self.assertEqual(returned_by_item["_Test Item Home Desktop 100"], 2)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	def test_return_after_consumption_preserves_attribution(self):
		work_order = self._make_shared_alternative_transfer()

		manufacture_entry = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
		consumed_by_attribution = {
			row.original_item: row.qty for row in manufacture_entry.items if row.s_warehouse
		}
		self.assertEqual(consumed_by_attribution, {None: 1.0, "_Test Item Home Desktop 100": 2.0})
		manufacture_entry.submit()
		work_order.reload()
		consumed_by_item = {row.item_code: row.consumed_qty for row in work_order.required_items}
		self.assertEqual(consumed_by_item, {"_Test Item": 1.0, "_Test Item Home Desktop 100": 2.0})

		return_entry = make_stock_return_entry(work_order.name)
		available_by_attribution = {row.original_item: row.qty for row in return_entry.items}
		self.assertEqual(available_by_attribution, {None: 1.0, "_Test Item Home Desktop 100": 2.0})

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_return_excludes_material_consumption_entry(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=10, basic_rate=100)

		work_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=10, source_warehouse="Stores - _TC"
		)
		frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 10)).submit()
		frappe.get_doc(make_stock_entry(work_order.name, "Material Consumption for Manufacture", 6)).submit()

		return_entry = make_stock_return_entry(work_order.name)
		self.assertEqual([row.qty for row in return_entry.items], [4])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_material_consumption_refused_on_closed_work_order(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=20, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=10, source_warehouse="Stores - _TC"
		)
		frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 10)).submit()
		close_work_order(work_order.name, "Closed")

		consumption = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)
		)
		self.assertRaisesRegex(frappe.ValidationError, "closed Work Order", consumption.submit)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 0})
	def test_material_consumption_refused_when_setting_is_off(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1)
		work_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=10, source_warehouse="Stores - _TC"
		)

		consumption = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)
		)
		self.assertRaisesRegex(frappe.ValidationError, "Material Consumption is not set", consumption.save)

	def test_stock_entry_takes_bom_from_work_order(self):
		work_order = make_wo_order_test_record(planned_start_date=now(), qty=4)
		entry = frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 4))
		entry.bom_no = None
		entry.save()

		self.assertEqual(entry.bom_no, work_order.bom_no)

	def test_status_in_process_when_only_one_required_item_transferred(self):
		"""Stock Entry created from a Pick List that picked only one of the required items:
		min-fraction keeps material_transferred_for_manufacturing at 0, but the work order must
		still move to In Process because material is already in WIP."""
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list
		from erpnext.stock.doctype.pick_list.mapper import create_stock_entry

		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=2, source_warehouse="Stores - _TC"
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="Stores - _TC", qty=10, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="Stores - _TC", qty=10, basic_rate=1000.0
		)

		pick_list = create_pick_list(work_order.name, for_qty=work_order.qty)
		# pick only _Test Item; the other required item is left out of this pick list
		pick_list.pick_manually = 1
		pick_list.locations = [loc for loc in pick_list.locations if loc.item_code == "_Test Item"]
		pick_list.save()
		pick_list.submit()

		stock_entry = frappe.get_doc(create_stock_entry(pick_list.as_dict()))
		self.assertEqual(stock_entry.fg_completed_qty, 0.0)
		stock_entry.submit()

		work_order.reload()
		self.assertEqual(work_order.material_transferred_for_manufacturing, 0.0)
		self.assertEqual(work_order.status, "In Process")

	def test_work_order_material_request_and_bom_details(self):
		from erpnext.stock.doctype.material_request.mapper import make_stock_entry as mr_to_stock_entry

		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=2, source_warehouse="Stores - _TC"
		)

		mr = make_material_request(work_order.name)
		mr.schedule_date = today()
		for item in mr.items:
			item.schedule_date = today()
		mr.submit()
		self.assertEqual(mr.work_order, work_order.name)

		ste = mr_to_stock_entry(mr.name)
		self.assertEqual(ste.purpose, "Material Transfer for Manufacture")
		self.assertEqual(ste.work_order, work_order.name)
		self.assertEqual(ste.from_bom, 1.0)
		self.assertEqual(ste.bom_no, work_order.bom_no)
		self.assertEqual(ste.fg_completed_qty, 0.0)

	def test_status_in_process_when_only_one_required_item_transferred_via_material_request(self):
		"""Same bottleneck scenario as the Pick List flow, but the intermediate document is a
		Material Request created directly from the Work Order: min-fraction keeps
		material_transferred_for_manufacturing at 0, but the work order must still move to
		In Process because material is already in WIP.
		"""
		from erpnext.stock.doctype.material_request.mapper import make_stock_entry as mr_to_stock_entry

		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=2, source_warehouse="Stores - _TC"
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="Stores - _TC", qty=10, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="Stores - _TC", qty=10, basic_rate=1000.0
		)

		mr = make_material_request(work_order.name)
		mr.schedule_date = today()
		# request only _Test Item; the other required item is left off this material request
		mr.items = [item for item in mr.items if item.item_code == "_Test Item"]
		for item in mr.items:
			item.schedule_date = today()
		mr.submit()

		stock_entry = frappe.get_doc(mr_to_stock_entry(mr.name))
		self.assertEqual(stock_entry.fg_completed_qty, 0.0)
		stock_entry.submit()

		work_order.reload()
		self.assertEqual(work_order.material_transferred_for_manufacturing, 0.0)
		self.assertEqual(work_order.status, "In Process")

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "Material Transferred for Manufacture"},
	)
	def test_transferred_qty_counts_direct_and_pick_list_transfers(self):
		work_order = make_mixed_transfer_work_order()
		self.assertEqual(work_order.material_transferred_for_manufacturing, 10)

		manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 4))
		self.assertEqual([row.qty for row in manufacture.items if row.s_warehouse], [8])

		# both transfers count towards the qty a Manufacture may take
		frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 10)).insert()

	def test_patch_recalculates_transferred_qty_of_open_mixed_transfer_work_orders(self):
		from erpnext.patches.v16_0.recalculate_transferred_qty_of_work_orders_with_mixed_transfers import (
			execute,
		)

		open_order = make_mixed_transfer_work_order()
		closed_order = make_mixed_transfer_work_order()
		closed_order.db_set("status", "Closed")
		# the value stored before pick list transfers counted next to direct ones
		for work_order in (open_order, closed_order):
			work_order.db_set("material_transferred_for_manufacturing", 4)

		execute()

		self.assertEqual(open_order.reload().material_transferred_for_manufacturing, 10)
		self.assertEqual(closed_order.reload().material_transferred_for_manufacturing, 4)
		frappe.get_doc(make_stock_entry(open_order.name, "Manufacture", 10)).insert()

	def test_pick_list_transfer_first_covers_what_direct_transfer_left_out(self):
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list
		from erpnext.stock.doctype.pick_list.mapper import create_stock_entry

		rm_items = [make_item(properties={"is_stock_item": 1}).name for _ in range(2)]
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=rm_items, rm_qty=2)
		for rm_item in rm_items:
			test_stock_entry.make_stock_entry(
				item_code=rm_item, target="Stores - _TC", qty=20, basic_rate=100
			)
		work_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=10, source_warehouse="Stores - _TC"
		)
		transfer = frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 4))
		transfer.items = [row for row in transfer.items if row.item_code == rm_items[0]]
		transfer.submit()
		pick_list = create_pick_list(work_order.name, for_qty=4)
		pick_list.submit()
		frappe.get_doc(create_stock_entry(pick_list.as_dict())).submit()

		# the second item covers only 4 of the 10
		self.assertEqual(work_order.reload().material_transferred_for_manufacturing, 4)

	def test_material_request_qty_scales_with_requested_qty(self):
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)
		required_qty = {row.item_code: flt(row.required_qty) for row in work_order.required_items}

		mr = make_material_request(work_order.name, for_qty=4)
		self.assertEqual(len(mr.items), len(required_qty))
		for row in mr.items:
			self.assertEqual(row.qty, required_qty[row.item_code] * 4 / 10)

		mr = make_material_request(work_order.name)
		for row in mr.items:
			self.assertEqual(row.qty, required_qty[row.item_code])

	def test_partial_qty_rounds_up_whole_number_uom(self):
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list

		fg = make_item(properties={"is_stock_item": 1}).name
		rm = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM"}).name
		bom = make_bom(item=fg, raw_materials=[rm], source_warehouse="Stores - _TC")
		test_stock_entry.make_stock_entry(item_code=rm, target="Stores - _TC", qty=10, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=fg, bom_no=bom.name, qty=5, source_warehouse="Stores - _TC"
		)

		pick_list = create_pick_list(work_order.name, for_qty=2.5)
		self.assertEqual([row.qty for row in pick_list.locations], [3])

		mr = self.submit_material_request(work_order.name, for_qty=2.5)
		self.assertEqual([row.qty for row in mr.items], [3])

		# rounding up stays within the 2 left to request
		mr = make_material_request(work_order.name, for_qty=2.5)
		self.assertEqual([row.qty for row in mr.items], [2])

	def test_partial_qty_rounds_up_once_for_item_in_two_operations(self):
		rm = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM"}).name
		fg = make_item(properties={"is_stock_item": 1}).name
		first_operation, workstation = make_review_operation()
		second_operation, _workstation = make_review_operation()
		bom = make_review_bom(
			fg,
			[
				{"item_code": rm, "qty": 1, "operation": first_operation},
				{"item_code": rm, "qty": 1, "operation": second_operation},
			],
			operations=[
				{"operation": first_operation, "workstation": workstation, "time_in_mins": 6},
				{"operation": second_operation, "workstation": _workstation, "time_in_mins": 6},
			],
		)
		work_order = make_review_work_order(fg, bom.name, 3)

		with self.change_settings("Buying Settings", {"allow_multiple_items": 0}):
			mr = make_material_request(work_order.name, for_qty=1.5)
		self.assertEqual([row.qty for row in mr.items], [3])

		with self.change_settings("Buying Settings", {"allow_multiple_items": 1}):
			mr = make_material_request(work_order.name, for_qty=1.5)
		self.assertEqual([row.qty for row in mr.items], [2, 1])

	def test_full_request_fits_unrounded_pending_qty(self):
		rm = make_item(
			properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1", "valuation_rate": 100}
		).name
		fg = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg, [{"item_code": rm, "qty": 2}], quantity=3)
		work_order = make_review_work_order(fg, bom.name, 1)

		mr = self.submit_material_request(work_order.name)
		self.assertEqual(mr.docstatus, 1)

	def test_partial_qty_rounds_up_whole_number_demand_below_precision(self):
		rm = make_item(properties={"is_stock_item": 1, "stock_uom": "_Test UOM", "valuation_rate": 100}).name
		fg = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg, [{"item_code": rm, "qty": 1}], quantity=10000)
		work_order = make_review_work_order(fg, bom.name, 10000)

		mr = make_material_request(work_order.name, for_qty=1)
		self.assertEqual([row.qty for row in mr.items], [1])

	def test_request_for_pending_qty_below_qty_precision(self):
		rm = make_item(
			properties={"is_stock_item": 1, "stock_uom": "_Test UOM 1", "valuation_rate": 100}
		).name
		fg = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg, [{"item_code": rm, "qty": 100}])
		work_order = make_review_work_order(fg, bom.name, 10)
		self.submit_material_request(work_order.name, for_qty=9.9996)

		mr = make_material_request(work_order.name, for_qty=0.01)
		self.assertEqual([row.qty for row in mr.items], [0.04])

	def test_nonpositive_qty_is_rejected(self):
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list

		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)

		for make in (make_material_request, create_pick_list):
			for for_qty in (0, -1, float("inf"), float("nan")):
				with self.subTest(make=make.__name__, for_qty=for_qty):
					self.assertRaises(frappe.ValidationError, make, work_order.name, for_qty=for_qty)
		self.assertRaises(frappe.ValidationError, create_pick_list, work_order.name)

	def submit_material_request(self, work_order_name, for_qty=None):
		mr = make_material_request(work_order_name, for_qty=for_qty)
		mr.schedule_date = today()
		for item in mr.items:
			item.schedule_date = today()
		mr.insert()
		mr.submit()
		return mr

	def receive_test_fg_raw_materials(self):
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="Stores - _TC", qty=100, basic_rate=5000.0
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="Stores - _TC", qty=100, basic_rate=1000.0
		)

	def test_requested_qty_tracks_open_material_requests(self):
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)

		mr = self.submit_material_request(work_order.name, for_qty=4)
		mr_qty = {row.item_code: flt(row.qty) for row in mr.items}

		work_order.reload()
		for row in work_order.required_items:
			self.assertEqual(row.requested_qty, mr_qty[row.item_code])

		remainder_mr = make_material_request(work_order.name, for_qty=10)
		for row in remainder_mr.items:
			required_row = next(item for item in work_order.required_items if item.item_code == row.item_code)
			self.assertEqual(row.qty, flt(required_row.required_qty) - mr_qty[row.item_code])

		mr.cancel()
		work_order.reload()
		for row in work_order.required_items:
			self.assertEqual(row.requested_qty, 0)

	def test_requested_qty_moves_to_transferred_qty_on_stock_entry(self):
		from erpnext.stock.doctype.material_request.mapper import make_stock_entry as mr_to_stock_entry

		self.receive_test_fg_raw_materials()
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)

		mr = self.submit_material_request(work_order.name, for_qty=4)
		mr_qty = {row.item_code: flt(row.qty) for row in mr.items}

		stock_entry = frappe.get_doc(mr_to_stock_entry(mr.name))
		stock_entry.insert()
		stock_entry.submit()

		work_order.reload()
		for row in work_order.required_items:
			self.assertEqual(row.requested_qty, 0)
			self.assertEqual(row.transferred_qty, mr_qty[row.item_code])

		remainder_mr = make_material_request(work_order.name)
		for row in remainder_mr.items:
			required_row = next(item for item in work_order.required_items if item.item_code == row.item_code)
			self.assertEqual(row.qty, flt(required_row.required_qty) - mr_qty[row.item_code])

	def test_picked_qty_tracks_open_pick_lists(self):
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list

		self.receive_test_fg_raw_materials()
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)

		pick_list = create_pick_list(work_order.name, for_qty=4)
		pick_list.insert()
		pick_list.submit()
		picked_qty = {row.item_code: flt(row.stock_qty) for row in pick_list.locations}

		work_order.reload()
		for row in work_order.required_items:
			self.assertEqual(row.picked_qty, picked_qty[row.item_code])

		remainder_pick_list = create_pick_list(work_order.name, for_qty=10)
		for row in remainder_pick_list.locations:
			required_row = next(item for item in work_order.required_items if item.item_code == row.item_code)
			self.assertEqual(row.qty, flt(required_row.required_qty) - picked_qty[row.item_code])

		remainder_pick_list.insert()
		remainder_pick_list.submit()
		self.assertRaises(frappe.ValidationError, create_pick_list, work_order.name, for_qty=10)

	def test_material_request_submit_rejects_exceeding_pending_qty(self):
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)

		def full_draft():
			mr = make_material_request(work_order.name)
			mr.schedule_date = today()
			for item in mr.items:
				item.schedule_date = today()
			mr.insert()
			return mr

		first, second = full_draft(), full_draft()
		first.submit()
		self.assertRaises(frappe.ValidationError, second.submit)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"transfer_extra_materials_percentage": 10, "backflush_raw_materials_based_on": "BOM"},
	)
	def test_material_request_allows_transfer_extra_materials_percentage(self):
		from erpnext.stock.doctype.material_request.mapper import make_stock_entry as mr_to_stock_entry

		self.receive_test_fg_raw_materials()
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)

		def draft_with_extra(extra_pct):
			mr = make_material_request(work_order.name)
			mr.schedule_date = today()
			for item in mr.items:
				item.schedule_date = today()
				item.qty = flt(item.qty * (1 + extra_pct / 100), item.precision("qty"))
			return mr.insert()

		self.assertRaises(frappe.ValidationError, draft_with_extra(20).submit)

		mr = draft_with_extra(10)
		mr.submit()

		stock_entry = frappe.get_doc(mr_to_stock_entry(mr.name))
		stock_entry.insert()
		stock_entry.submit()

		work_order.reload()
		for row in work_order.required_items:
			self.assertEqual(
				row.transferred_qty, flt(row.required_qty * 1.1, row.precision("transferred_qty"))
			)

	def test_picked_qty_counts_pick_list_of_stopped_material_request(self):
		from erpnext.stock.doctype.material_request.mapper import create_pick_list as mr_to_pick_list

		self.receive_test_fg_raw_materials()
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)

		mr = self.submit_material_request(work_order.name, for_qty=4)
		mr_qty = {row.item_code: flt(row.qty) for row in mr.items}

		pick_list = mr_to_pick_list(mr.name)
		pick_list.insert()
		pick_list.submit()

		work_order.reload()
		for row in work_order.required_items:
			self.assertEqual(row.requested_qty, mr_qty[row.item_code])
			self.assertEqual(row.picked_qty, 0)

		mr.reload()
		mr.update_status("Stopped")

		work_order.reload()
		for row in work_order.required_items:
			self.assertEqual(row.requested_qty, 0)
			self.assertEqual(row.picked_qty, mr_qty[row.item_code])

	def test_pending_demand_shared_across_duplicate_item_rows(self):
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)
		first = work_order.required_items[0]
		duplicate = work_order.append(
			"required_items",
			{
				"item_code": first.item_code,
				"required_qty": 5,
				"stock_uom": first.stock_uom,
				"source_warehouse": first.source_warehouse,
				"docstatus": 1,
			},
		)
		duplicate.db_insert()
		work_order.reload()
		total_required = flt(first.required_qty) + 5

		mr = self.submit_material_request(work_order.name, for_qty=4)
		requested = sum(flt(row.qty) for row in mr.items if row.item_code == first.item_code)
		self.assertAlmostEqual(requested, total_required * 4 / 10, places=6)

		work_order.reload()
		for row in work_order.required_items:
			if row.item_code == first.item_code:
				self.assertAlmostEqual(row.requested_qty, requested, places=6)

		remainder_mr = make_material_request(work_order.name, for_qty=10)
		remainder = sum(flt(row.qty) for row in remainder_mr.items if row.item_code == first.item_code)
		self.assertAlmostEqual(remainder, total_required - requested, places=6)

	def test_allocation_collapses_groups_when_multiple_items_disallowed(self):
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)
		first = work_order.required_items[0]
		duplicate = work_order.append(
			"required_items",
			{
				"item_code": first.item_code,
				"required_qty": 5,
				"stock_uom": first.stock_uom,
				"source_warehouse": "_Test Warehouse 1 - _TC",
				"docstatus": 1,
			},
		)
		duplicate.db_insert()
		work_order.reload()

		mr = self.submit_material_request(work_order.name, for_qty=4)
		rows = [row for row in mr.items if row.item_code == first.item_code]
		self.assertEqual(len(rows), 1)
		self.assertAlmostEqual(flt(rows[0].qty), (flt(first.required_qty) + 5) * 4 / 10, places=6)

	def test_remainder_allocation_splits_proportionally_across_groups(self):
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)
		first = work_order.required_items[0]
		duplicate = work_order.append(
			"required_items",
			{
				"item_code": first.item_code,
				"required_qty": 5,
				"stock_uom": first.stock_uom,
				"source_warehouse": "_Test Warehouse 1 - _TC",
				"docstatus": 1,
			},
		)
		duplicate.db_insert()
		work_order.reload()

		with self.change_settings("Buying Settings", {"allow_multiple_items": 1}):
			self.submit_material_request(work_order.name, for_qty=4)
			work_order.reload()
			remainder = make_material_request(work_order.name, for_qty=10)
		rows = {
			row.from_warehouse: flt(row.qty) for row in remainder.items if row.item_code == first.item_code
		}
		self.assertAlmostEqual(rows["Stores - _TC"], flt(first.required_qty) * 6 / 10, places=6)
		self.assertAlmostEqual(rows["_Test Warehouse 1 - _TC"], 5 * 6 / 10, places=6)

	def test_allocation_splits_manual_rows_by_operation_label(self):
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)
		first = work_order.required_items[0]
		for operation in ("_Test Operation A", "_Test Operation B"):
			row = work_order.append(
				"required_items",
				{
					"item_code": first.item_code,
					"required_qty": 5,
					"stock_uom": first.stock_uom,
					"source_warehouse": first.source_warehouse,
					"operation": operation,
					"docstatus": 1,
				},
			)
			row.db_insert()
		work_order.reload()

		with self.change_settings("Buying Settings", {"allow_multiple_items": 1}):
			mr = make_material_request(work_order.name, for_qty=4)
		rows = [flt(row.qty) for row in mr.items if row.item_code == first.item_code]
		self.assertEqual(len(rows), 3)
		self.assertAlmostEqual(sum(rows), (flt(first.required_qty) + 10) * 4 / 10, places=6)

	def test_pick_list_rejects_over_pick_against_material_request(self):
		from erpnext.stock.doctype.material_request.mapper import create_pick_list as mr_to_pick_list

		self.receive_test_fg_raw_materials()
		work_order = make_wo_order_test_record(
			planned_start_date=now(), qty=10, source_warehouse="Stores - _TC"
		)

		mr = self.submit_material_request(work_order.name, for_qty=4)
		pick_list = mr_to_pick_list(mr.name)
		pick_list.insert()
		pick_list.locations[0].picked_qty = flt(pick_list.locations[0].stock_qty) + 1

		self.assertRaises(frappe.ValidationError, pick_list.submit)

	def test_backflushed_batch_raw_materials_based_on_transferred(self):
		prepare_data_for_backflush_based_on_materials_transferred()
		frappe.db.set_single_value(
			"Manufacturing Settings",
			"backflush_raw_materials_based_on",
			"Material Transferred for Manufacture",
		)

		batch_item = "Test Batch MCC Keyboard"
		fg_item = "Test FG Item with Batch Raw Materials"

		ste_doc = test_stock_entry.make_stock_entry(
			item_code=batch_item, target="Stores - _TC", qty=4, basic_rate=100, do_not_save=True
		)

		# Inward raw materials in Stores warehouse
		ste_doc.insert()
		ste_doc.submit()
		ste_doc.load_from_db()

		batch_no = get_batch_from_bundle(ste_doc.items[0].serial_and_batch_bundle)

		wo_doc = make_wo_order_test_record(production_item=fg_item, qty=4)
		transferred_ste_doc = frappe.get_doc(
			make_stock_entry(wo_doc.name, "Material Transfer for Manufacture", 4)
		)

		transferred_ste_doc.items[0].qty = 4
		transferred_ste_doc.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": batch_item,
					"warehouse": "Stores - _TC",
					"company": transferred_ste_doc.company,
					"qty": 4,
					"voucher_type": "Stock Entry",
					"batches": frappe._dict({batch_no: 4}),
					"posting_date": transferred_ste_doc.posting_date,
					"posting_time": transferred_ste_doc.posting_time,
					"type_of_transaction": "Outward",
					"do_not_submit": True,
				}
			)
		).name

		transferred_ste_doc.submit()
		transferred_ste_doc.load_from_db()

		# First Manufacture stock entry
		manufacture_ste_doc1 = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 1))
		manufacture_ste_doc1.submit()
		manufacture_ste_doc1.load_from_db()

		# Batch no should be same as transferred Batch no
		self.assertEqual(
			get_batch_from_bundle(manufacture_ste_doc1.items[0].serial_and_batch_bundle), batch_no
		)
		self.assertEqual(manufacture_ste_doc1.items[0].qty, 1)

		# Second Manufacture stock entry
		manufacture_ste_doc2 = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 2))
		manufacture_ste_doc2.submit()
		manufacture_ste_doc2.load_from_db()

		self.assertTrue(manufacture_ste_doc2.items[0].serial_and_batch_bundle)
		bundle_doc = frappe.get_doc(
			"Serial and Batch Bundle", manufacture_ste_doc2.items[0].serial_and_batch_bundle
		)

		for d in bundle_doc.entries:
			self.assertEqual(d.batch_no, batch_no)
			self.assertEqual(abs(d.qty), 2)

	def test_backflushed_serial_no_raw_materials_based_on_transferred(self):
		prepare_data_for_backflush_based_on_materials_transferred()
		frappe.db.set_single_value(
			"Manufacturing Settings",
			"backflush_raw_materials_based_on",
			"Material Transferred for Manufacture",
		)

		sn_item = "Test Serial No BTT Headphone"
		fg_item = "Test FG Item with Serial No Raw Materials"

		ste_doc = test_stock_entry.make_stock_entry(
			item_code=sn_item, target="Stores - _TC", qty=4, basic_rate=100, do_not_save=True
		)

		# Inward raw materials in Stores warehouse
		ste_doc.submit()
		ste_doc.reload()

		serial_nos_list = sorted(get_serial_numbers_from_bundle(ste_doc.items[0].serial_and_batch_bundle))

		wo_doc = make_wo_order_test_record(production_item=fg_item, qty=4)
		transferred_ste_doc = frappe.get_doc(
			make_stock_entry(wo_doc.name, "Material Transfer for Manufacture", 4)
		)

		transferred_ste_doc.items[0].serial_no = "\n".join(serial_nos_list)
		transferred_ste_doc.submit()

		# First Manufacture stock entry
		manufacture_ste_doc1 = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 1))
		manufacture_ste_doc1.submit()
		manufacture_ste_doc1.reload()

		# Serial nos should be same as transferred Serial nos
		self.assertEqual(
			sorted(get_serial_numbers_from_bundle(manufacture_ste_doc1.items[0].serial_and_batch_bundle)),
			serial_nos_list[0:1],
		)
		self.assertEqual(manufacture_ste_doc1.items[0].qty, 1)

		# Second Manufacture stock entry
		manufacture_ste_doc2 = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 3))

		# Serial nos should be same as transferred Serial nos
		self.assertEqual(get_serial_nos(manufacture_ste_doc2.items[0].serial_no), serial_nos_list[1:4])
		self.assertEqual(manufacture_ste_doc2.items[0].qty, 3)

	def test_backflushed_serial_no_batch_raw_materials_based_on_transferred(self):
		prepare_data_for_backflush_based_on_materials_transferred()
		frappe.db.set_single_value(
			"Manufacturing Settings",
			"backflush_raw_materials_based_on",
			"Material Transferred for Manufacture",
		)

		sn_batch_item = "Test Batch Serial No WebCam"
		fg_item = "Test FG Item with Serial & Batch No Raw Materials"

		ste_doc = test_stock_entry.make_stock_entry(
			item_code=sn_batch_item, target="Stores - _TC", qty=4, basic_rate=100, do_not_save=True
		)

		# Inward raw materials in Stores warehouse
		ste_doc.insert()
		ste_doc.submit()
		ste_doc.load_from_db()

		serial_nos = []
		for row in ste_doc.items:
			bundle_doc = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)

			for d in bundle_doc.entries:
				serial_nos.append(d.serial_no)

		wo_doc = make_wo_order_test_record(production_item=fg_item, qty=4)
		transferred_ste_doc = frappe.get_doc(
			make_stock_entry(wo_doc.name, "Material Transfer for Manufacture", 4)
		)

		transferred_ste_doc.items[0].qty = 4
		transferred_ste_doc.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": transferred_ste_doc.get("items")[0].item_code,
					"warehouse": transferred_ste_doc.get("items")[0].s_warehouse,
					"company": transferred_ste_doc.company,
					"qty": 4,
					"type_of_transaction": "Outward",
					"voucher_type": "Stock Entry",
					"serial_nos": serial_nos,
					"posting_date": transferred_ste_doc.posting_date,
					"posting_time": transferred_ste_doc.posting_time,
					"do_not_submit": True,
				}
			)
		).name

		transferred_ste_doc.submit()
		transferred_ste_doc.load_from_db()

		# First Manufacture stock entry
		manufacture_ste_doc1 = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 1))
		manufacture_ste_doc1.submit()
		manufacture_ste_doc1.load_from_db()

		# Batch no & Serial Nos should be same as transferred Batch no & Serial Nos
		bundle = manufacture_ste_doc1.items[0].serial_and_batch_bundle
		self.assertTrue(bundle)

		bundle_doc = frappe.get_doc("Serial and Batch Bundle", bundle)
		for d in bundle_doc.entries:
			self.assertTrue(d.serial_no)
			self.assertTrue(d.batch_no)
			batch_no = frappe.get_cached_value("Serial No", d.serial_no, "batch_no")
			self.assertEqual(d.batch_no, batch_no)
			serial_nos.remove(d.serial_no)

		# Second Manufacture stock entry
		manufacture_ste_doc2 = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 3))
		manufacture_ste_doc2.submit()
		manufacture_ste_doc2.load_from_db()

		bundle = manufacture_ste_doc2.items[0].serial_and_batch_bundle
		self.assertTrue(bundle)

		bundle_doc = frappe.get_doc("Serial and Batch Bundle", bundle)
		for d in bundle_doc.entries:
			self.assertTrue(d.serial_no)
			self.assertTrue(d.batch_no)
			serial_nos.remove(d.serial_no)

		self.assertFalse(serial_nos)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_backflushed_batch_raw_materials_based_on_transferred_autosabb(self):
		prepare_data_for_backflush_based_on_materials_transferred()
		frappe.db.set_single_value(
			"Manufacturing Settings",
			"backflush_raw_materials_based_on",
			"Material Transferred for Manufacture",
		)

		batch_item = "Test Batch MCC Keyboard"
		fg_item = "Test FG Item with Batch Raw Materials"

		ste_doc = test_stock_entry.make_stock_entry(
			item_code=batch_item, target="Stores - _TC", qty=8, basic_rate=100, do_not_save=True
		)

		# Inward raw materials in Stores warehouse
		ste_doc.submit()
		ste_doc.reload()

		batch_no = get_batch_from_bundle(ste_doc.items[0].serial_and_batch_bundle)

		wo_doc = make_wo_order_test_record(production_item=fg_item, qty=4)
		# action taken upon Start button:
		transferred_ste_doc = frappe.get_doc(
			make_stock_entry(wo_doc.name, "Material Transfer for Manufacture", 4)
		)

		transferred_ste_doc.submit()
		transferred_ste_doc.reload()

		self.assertTrue(transferred_ste_doc.items[0].serial_and_batch_bundle)
		self.assertEqual(
			get_batch_from_bundle(transferred_ste_doc.items[0].serial_and_batch_bundle), batch_no
		)
		self.assertEqual(transferred_ste_doc.items[0].qty, 4.0)

		# Make additional consumption and link to WO
		test_stock_entry.make_stock_entry(
			item_code="Test Batch Battery Consumable",
			target="Stores - _TC",
			qty=8,
			basic_rate=2.33,
		)
		consume_use_doc = test_stock_entry.make_stock_entry(
			item_code="Test Batch Battery Consumable",  # consumable not linked to BOM
			source="Stores - _TC",
			qty=4,
			purpose="Material Consumption for Manufacture",
			do_not_save=True,
		)
		consume_use_doc.work_order = wo_doc.name
		consume_use_doc.fg_completed_qty = 4
		consume_use_doc.submit()
		consume_use_doc.reload()

		manufacture_ste_doc = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 4))
		mfr_items = [i.as_dict() for i in manufacture_ste_doc.items]
		manufacture_ste_doc.submit()
		manufacture_ste_doc.reload()

		self.assertTrue(len(mfr_items), 2)
		self.assertTrue(manufacture_ste_doc.items[0].serial_and_batch_bundle)
		self.assertEqual(
			get_batch_from_bundle(manufacture_ste_doc.items[0].serial_and_batch_bundle), batch_no
		)
		self.assertEqual(manufacture_ste_doc.items[0].qty, 4.0)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_backflushed_serial_no_raw_materials_based_on_transferred_autosabb(self):
		prepare_data_for_backflush_based_on_materials_transferred()
		frappe.db.set_single_value(
			"Manufacturing Settings",
			"backflush_raw_materials_based_on",
			"Material Transferred for Manufacture",
		)

		sn_item = "Test Serial No BTT Headphone"
		fg_item = "Test FG Item with Serial No Raw Materials"

		ste_doc = test_stock_entry.make_stock_entry(
			item_code=sn_item, target="Stores - _TC", qty=4, basic_rate=100, do_not_save=True
		)

		# Inward raw materials in Stores warehouse
		ste_doc.submit()
		ste_doc.reload()

		serial_nos_list = sorted(get_serial_nos_from_bundle(ste_doc.items[0].serial_and_batch_bundle))

		wo_doc = make_wo_order_test_record(production_item=fg_item, qty=4)
		transferred_ste_doc = frappe.get_doc(
			make_stock_entry(wo_doc.name, "Material Transfer for Manufacture", 4)
		)

		transferred_ste_doc.submit()
		transferred_ste_doc.reload()

		self.assertTrue(transferred_ste_doc.items[0].serial_and_batch_bundle)
		self.assertEqual(
			sorted(get_serial_nos_from_bundle(transferred_ste_doc.items[0].serial_and_batch_bundle)),
			serial_nos_list,
		)
		self.assertEqual(transferred_ste_doc.items[0].qty, 4.0)

		# Make additional consumption and link to WO
		test_stock_entry.make_stock_entry(
			item_code="Test Serial Battery Consumable",
			target="Stores - _TC",
			qty=8,
			basic_rate=3.33,
		)
		consume_use_doc = test_stock_entry.make_stock_entry(
			item_code="Test Serial Battery Consumable",  # consumable not linked to BOM
			source="Stores - _TC",
			qty=4,
			purpose="Material Consumption for Manufacture",
			do_not_save=True,
		)
		consume_use_doc.work_order = wo_doc.name
		consume_use_doc.fg_completed_qty = 4
		consume_use_doc.submit()
		consume_use_doc.reload()

		manufacture_ste_doc = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 4))
		mfr_items = [i.as_dict() for i in manufacture_ste_doc.items]
		manufacture_ste_doc.submit()
		manufacture_ste_doc.reload()

		self.assertTrue(len(mfr_items), 2)
		self.assertTrue(manufacture_ste_doc.items[0].serial_and_batch_bundle)
		self.assertEqual(
			sorted(get_serial_nos_from_bundle(manufacture_ste_doc.items[0].serial_and_batch_bundle)),
			serial_nos_list,
		)
		self.assertEqual(manufacture_ste_doc.items[0].qty, 4.0)

	def test_backflushed_serial_no_batch_raw_materials_based_on_transferred_autosabb(self):
		prepare_data_for_backflush_based_on_materials_transferred()
		frappe.db.set_single_value(
			"Manufacturing Settings",
			"backflush_raw_materials_based_on",
			"Material Transferred for Manufacture",
		)

		sn_batch_item = "Test Batch Serial No WebCam"
		fg_item = "Test FG Item with Serial & Batch No Raw Materials"

		ste_doc = test_stock_entry.make_stock_entry(
			item_code=sn_batch_item, target="Stores - _TC", qty=4, basic_rate=100, do_not_save=True
		)

		ste_doc.submit()
		ste_doc.reload()

		serial_nos_list = sorted(get_serial_nos_from_bundle(ste_doc.items[0].serial_and_batch_bundle))
		batch_no = get_batch_from_bundle(ste_doc.items[0].serial_and_batch_bundle)

		wo_doc = make_wo_order_test_record(production_item=fg_item, qty=4)
		transferred_ste_doc = frappe.get_doc(
			make_stock_entry(wo_doc.name, "Material Transfer for Manufacture", 4)
		)

		transferred_ste_doc.submit()
		transferred_ste_doc.reload()

		self.assertTrue(transferred_ste_doc.items[0].serial_and_batch_bundle)
		self.assertEqual(
			sorted(get_serial_nos_from_bundle(transferred_ste_doc.items[0].serial_and_batch_bundle)),
			serial_nos_list,
		)
		self.assertEqual(
			get_batch_from_bundle(transferred_ste_doc.items[0].serial_and_batch_bundle), batch_no
		)
		self.assertEqual(transferred_ste_doc.items[0].qty, 4.0)

		manufacture_ste_doc = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 4))
		manufacture_ste_doc.submit()
		manufacture_ste_doc.reload()

		self.assertTrue(manufacture_ste_doc.items[0].serial_and_batch_bundle)
		self.assertEqual(
			sorted(get_serial_nos_from_bundle(manufacture_ste_doc.items[0].serial_and_batch_bundle)),
			serial_nos_list,
		)
		self.assertEqual(
			get_batch_from_bundle(manufacture_ste_doc.items[0].serial_and_batch_bundle), batch_no
		)
		self.assertEqual(manufacture_ste_doc.items[0].qty, 4.0)

		bundle = manufacture_ste_doc.items[0].serial_and_batch_bundle
		bundle_doc = frappe.get_doc("Serial and Batch Bundle", bundle)
		qty = sum(e.qty for e in bundle_doc.entries)
		self.assertEqual(qty, -4.0)

	###
	def test_non_consumed_material_return_against_work_order(self):
		prepare_data_for_backflush_based_on_materials_transferred()
		frappe.db.set_single_value(
			"Manufacturing Settings",
			"backflush_raw_materials_based_on",
			"Material Transferred for Manufacture",
		)

		item = make_item(
			"Test FG Item To Test Return Case",
			{
				"is_stock_item": 1,
			},
		)

		item_code = item.name
		bom_doc = make_bom(
			item=item_code,
			source_warehouse="Stores - _TC",
			raw_materials=["Test Batch MCC Keyboard", "Test Serial No BTT Headphone"],
		)

		# Create a work order
		wo_doc = make_wo_order_test_record(production_item=item_code, qty=5)
		wo_doc.save()

		self.assertEqual(wo_doc.bom_no, bom_doc.name)

		# Transfer material for manufacture
		ste_doc = frappe.get_doc(make_stock_entry(wo_doc.name, "Material Transfer for Manufacture", 5))
		for row in ste_doc.items:
			row.qty += 2
			row.transfer_qty += 2
			test_stock_entry.make_stock_entry(
				item_code=row.item_code, target="Stores - _TC", qty=row.qty, basic_rate=100
			)

		ste_doc.save()
		ste_doc.submit()
		ste_doc.load_from_db()

		# Create a stock entry to manufacture the item
		ste_doc = frappe.get_doc(make_stock_entry(wo_doc.name, "Manufacture", 5))
		for row in ste_doc.items:
			if row.s_warehouse and not row.t_warehouse:
				row.qty -= 2
				row.transfer_qty -= 2

			if row.serial_no:
				serial_nos = get_serial_nos(row.serial_no)
				row.serial_no = "\n".join(serial_nos[:5])

		ste_doc.save()
		ste_doc.submit()

		wo_doc.load_from_db()
		for row in wo_doc.required_items:
			self.assertEqual(row.transferred_qty, 7)
			self.assertEqual(row.consumed_qty, 5)

		self.assertEqual(wo_doc.status, "Completed")
		return_ste_doc = make_stock_return_entry(wo_doc.name)
		return_ste_doc.save()

		self.assertTrue(return_ste_doc.is_return)
		for row in return_ste_doc.items:
			self.assertEqual(row.qty, 2)

	def test_workstation_type_for_work_order(self):
		prepare_data_for_workstation_type_check()

		workstation_types = ["Workstation Type 1", "Workstation Type 2", "Workstation Type 3"]
		planned_start_date = "2022-11-14 10:00:00"

		wo_order = make_wo_order_test_record(
			item="Test FG Item For Workstation Type", planned_start_date=planned_start_date, qty=2
		)

		job_cards = frappe.get_all(
			"Job Card",
			fields=[
				"`tabJob Card`.`name`",
				"`tabJob Card`.`workstation_type`",
				"`tabJob Card`.`workstation`",
				"`tabJob Card Time Log`.`from_time`",
				"`tabJob Card Time Log`.`to_time`",
				"`tabJob Card Time Log`.`time_in_mins`",
			],
			filters=[
				["Job Card", "work_order", "=", wo_order.name],
				["Job Card Time Log", "docstatus", "=", 1],
			],
			order_by="`tabJob Card`.`creation` desc",
		)

		workstations_to_check = ["Workstation 1", "Workstation 3", "Workstation 5"]
		for index, row in enumerate(job_cards):
			if index != 0:
				planned_start_date = add_to_date(planned_start_date, minutes=40)

			self.assertEqual(row.workstation_type, workstation_types[index])
			self.assertEqual(row.from_time, planned_start_date)
			self.assertEqual(row.to_time, add_to_date(planned_start_date, minutes=30))
			self.assertEqual(row.workstation, workstations_to_check[index])

		planned_start_date = "2022-11-14 10:00:00"

		wo_order = make_wo_order_test_record(
			item="Test FG Item For Workstation Type", planned_start_date=planned_start_date, qty=2
		)

		job_cards = frappe.get_all(
			"Job Card",
			fields=[
				"`tabJob Card`.`name`",
				"`tabJob Card`.`workstation_type`",
				"`tabJob Card`.`workstation`",
				"`tabJob Card Time Log`.`from_time`",
				"`tabJob Card Time Log`.`to_time`",
				"`tabJob Card Time Log`.`time_in_mins`",
			],
			filters=[
				["Job Card", "work_order", "=", wo_order.name],
				["Job Card Time Log", "docstatus", "=", 1],
			],
			order_by="`tabJob Card`.`creation` desc",
		)

		workstations_to_check = ["Workstation 2", "Workstation 4", "Workstation 6"]
		for index, row in enumerate(job_cards):
			if index != 0:
				planned_start_date = add_to_date(planned_start_date, minutes=40)

			self.assertEqual(row.workstation_type, workstation_types[index])
			self.assertEqual(row.from_time, planned_start_date)
			self.assertEqual(row.to_time, add_to_date(planned_start_date, minutes=30))
			self.assertEqual(row.workstation, workstations_to_check[index])

	def test_job_card_extra_qty(self):
		items = [
			"Test FG Item for Scrap Item Test 1",
			"Test RM Item 1 for Scrap Item Test 1",
			"Test RM Item 2 for Scrap Item Test 1",
		]

		company = "_Test Company with perpetual inventory"
		for item_code in items:
			create_item(
				item_code=item_code,
				is_stock_item=1,
				is_purchase_item=1,
				opening_stock=100,
				valuation_rate=10,
				company=company,
				warehouse="Stores - TCP1",
			)

		item = "Test FG Item for Scrap Item Test 1"
		raw_materials = ["Test RM Item 1 for Scrap Item Test 1", "Test RM Item 2 for Scrap Item Test 1"]
		if not frappe.db.get_value("BOM", {"item": item}):
			bom = make_bom(
				item=item, source_warehouse="Stores - TCP1", raw_materials=raw_materials, do_not_save=True
			)
			bom.with_operations = 1
			bom.append(
				"operations",
				{
					"operation": "_Test Operation 1",
					"workstation": "_Test Workstation 1",
					"hour_rate": 20,
					"time_in_mins": 60,
				},
			)

			bom.submit()

		wo_order = make_wo_order_test_record(
			item=item,
			company=company,
			planned_start_date=now(),
			qty=20,
		)
		job_card = frappe.db.get_value("Job Card", {"work_order": wo_order.name}, "name")
		job_card_doc = frappe.get_doc("Job Card", job_card)
		for row in job_card_doc.scheduled_time_logs:
			job_card_doc.append(
				"time_logs",
				{
					"from_time": row.from_time,
					"to_time": row.to_time,
					"time_in_mins": row.time_in_mins,
					"completed_qty": 20,
				},
			)

		job_card_doc.save()

		# Make another Job Card for the same Work Order
		job_card2 = frappe.copy_doc(job_card_doc)
		job_card2.append(
			"time_logs",
			{
				"from_time": row.from_time,
				"to_time": row.to_time,
				"time_in_mins": row.time_in_mins,
			},
		)

		job_card2.time_logs[0].completed_qty = 20

		self.assertRaises(frappe.ValidationError, job_card2.save)

		frappe.db.set_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order", 100)

		job_card2 = frappe.copy_doc(job_card_doc)
		job_card2.time_logs = []
		job_card2.save()

	def test_operating_cost_account(self):
		operating_cost_account = "Test Operating Cost Account - _TC"
		company = "_Test Company"
		if not frappe.db.exists("Account", operating_cost_account):
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "Test Operating Cost Account",
					"account_type": "Expense Account",
					"company": company,
					"parent_account": "Expenses - _TC",
					"root_type": "Expense",
				}
			).insert()

		set_default_account(company, OPERATING_COST, operating_cost_account)

		for item in ["TEST RM OP COST Item 1", "TEST FG OP COST Item"]:
			if not frappe.db.exists("Item", item):
				make_item(item_code=item, properties={"is_stock_item": 1})

		fg_item = "TEST FG OP COST Item"
		bom_doc = make_bom(
			item=fg_item,
			raw_materials=["TEST RM OP COST Item 1"],
			rate=150,
			with_operations=1,
			do_not_save=True,
		)

		workstation = "Test Workstation For Capacity Planning 1"
		if not frappe.db.exists("Workstation", workstation):
			make_workstation(workstation=workstation, production_capacity=1)

		operation = "Test Operation For Capacity Planning 1"
		if not frappe.db.exists("Operation", operation):
			make_operation(operation=operation, workstation=workstation)

		bom_doc.append(
			"operations",
			{"operation": operation, "time_in_mins": 60, "hour_rate": 100, "workstation": workstation},
		)

		bom_doc.save()
		bom_doc.submit()

		wo = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom_doc.name,
			qty=1,
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
		)

		job_cards = frappe.get_all("Job Card", filters={"work_order": wo.name})
		for job_card in job_cards:
			job_card_doc = frappe.get_doc("Job Card", job_card.name)
			job_card_doc.time_logs = []
			job_card_doc.append(
				"time_logs",
				{
					"from_time": now(),
					"to_time": add_to_date(now(), minutes=60),
					"time_in_mins": 60,
					"completed_qty": 1,
				},
			)

			job_card_doc.submit()

		se_doc = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1))
		se_doc.save()

		for row in se_doc.additional_costs:
			self.assertEqual(row.expense_account, operating_cost_account)

	def test_set_op_cost_and_secondary_items_from_sub_assemblies(self):
		# Make Sub Assembly BOM 1

		frappe.db.set_single_value(
			"Manufacturing Settings", "set_op_cost_and_secondary_items_from_sub_assemblies", 1
		)

		items = {
			"Test Final FG Item": 0,
			"Test Final SF Item 1": 0,
			"Test Final SF Item 2": 0,
			"Test Final RM Item 1": 100,
			"Test Final RM Item 2": 200,
			"Test Final Scrap Item 1": 50,
			"Test Final Scrap Item 2": 60,
		}

		for item in items:
			if not frappe.db.exists("Item", item):
				item_properties = {"is_stock_item": 1, "valuation_rate": items[item]}

				(make_item(item_code=item, properties=item_properties),)

		prepare_boms_for_sub_assembly_test()

		wo_order = make_wo_order_test_record(
			production_item="Test Final FG Item",
			qty=10,
			use_multi_level_bom=1,
			skip_transfer=1,
			from_wip_warehouse=1,
		)

		se_doc = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 10))
		se_doc.save()

		self.assertTrue(se_doc.additional_costs)
		secondary_items = []
		for item in se_doc.items:
			if item.secondary_item_type or item.valuation_type:
				secondary_items.append(item.item_code)

		self.assertEqual(
			sorted(secondary_items), sorted(["Test Final Scrap Item 1", "Test Final Scrap Item 2"])
		)
		for row in se_doc.additional_costs:
			self.assertEqual(row.amount, 3000)

		frappe.db.set_single_value(
			"Manufacturing Settings", "set_op_cost_and_secondary_items_from_sub_assemblies", 0
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"set_op_cost_and_secondary_items_from_sub_assemblies": 1}
	)
	def test_sub_assembly_co_product_takes_its_share_of_the_sub_assembly_components(self):
		amounts = make_sub_assembly_co_product_entry()
		self.assertEqual(amounts["co_product"], 20)
		self.assertEqual(amounts["fg_item"], 980)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"set_op_cost_and_secondary_items_from_sub_assemblies": 1}
	)
	def test_sub_assembly_co_product_share_ignores_process_loss_and_rounding_of_its_qty(self):
		# 0.2 Nos of co-product per finished good, halved by process loss, is rounded up to 1
		amounts = make_sub_assembly_co_product_entry(sub_bom_qty=10, process_loss_per=50)
		self.assertEqual(amounts["co_product"], 20)
		self.assertEqual(amounts["fg_item"], 980)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"set_op_cost_and_secondary_items_from_sub_assemblies": 1}
	)
	def test_nested_sub_assembly_co_product_takes_its_share_net_of_the_inner_co_product(self):
		# FG: 2 SA2 + 1 RMB at 900; SA2: 1 SA1, 20% co-product; SA1: 1 RMA at 100, 20% co-product
		rm_a, rm_b = make_co_product_raw_materials()
		inner, outer, fg_item, inner_co_product, outer_co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(5)
		)
		inner_bom = make_co_product_bom(inner, [(rm_a, 1, None)], inner_co_product)
		outer_bom = make_co_product_bom(outer, [(inner, 1, inner_bom)], outer_co_product)
		bom = make_co_product_bom(fg_item, [(outer, 2, outer_bom), (rm_b, 1, None)])
		se_doc = make_multi_level_manufacture_entry(fg_item, bom)

		# as BOM costing: SA1 80 (co-product 20), SA2 64 (co-product 16 of 80), FG 2 x 64 + 900
		rows = {d.item_code: (d.qty, d.amount) for d in se_doc.items if not d.s_warehouse}
		self.assertEqual(rows[inner_co_product], (2, 40))
		self.assertEqual(rows[outer_co_product], (2, 32))
		self.assertEqual(rows[fg_item], (1, 1028))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"set_op_cost_and_secondary_items_from_sub_assemblies": 1}
	)
	def test_outer_sub_assembly_co_product_nets_only_its_own_inner_co_product(self):
		# FG: 1 SA2 + 1 SA1 + 1 RMB at 900; SA2: 1 SA1, 20% co-product; SA1: 1 RMA at 100, 20% co-product
		rm_a, rm_b = make_co_product_raw_materials()
		inner, outer, fg_item, inner_co_product, outer_co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(5)
		)
		inner_bom = make_co_product_bom(inner, [(rm_a, 1, None)], inner_co_product)
		outer_bom = make_co_product_bom(outer, [(inner, 1, inner_bom)], outer_co_product)
		bom = make_co_product_bom(fg_item, [(outer, 1, outer_bom), (inner, 1, inner_bom), (rm_b, 1, None)])
		se_doc = make_multi_level_manufacture_entry(fg_item, bom)

		# as BOM costing: SA1 80 (co-product 20), SA2 64 (co-product 16 of 80), FG 64 + 80 + 900
		rows = defaultdict(lambda: [0, 0])
		for d in se_doc.items:
			if not d.s_warehouse:
				rows[d.item_code][0] += d.qty
				rows[d.item_code][1] += d.amount

		self.assertEqual(rows[inner_co_product], [2, 40])
		self.assertEqual(rows[outer_co_product], [1, 16])
		self.assertEqual(rows[fg_item], [1, 1044])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"set_op_cost_and_secondary_items_from_sub_assemblies": 1}
	)
	def test_nested_sub_assembly_co_products_count_the_sub_assembly_process_loss(self):
		# FG: 8 SA2 + 1 RMB at 900; SA2: 10 SA1 make 8, 20% co-product; SA1: 1 RMA at 100, 20% co-product
		rm_a, rm_b = make_co_product_raw_materials()
		test_stock_entry.make_stock_entry(
			item_code=rm_a, target="_Test Warehouse - _TC", qty=5, basic_rate=100
		)
		inner, outer, fg_item, inner_co_product, outer_co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(5)
		)
		inner_bom = make_co_product_bom(inner, [(rm_a, 1, None)], inner_co_product)
		outer_bom = make_co_product_bom(
			outer,
			[(inner, 10, inner_bom)],
			outer_co_product,
			quantity=10,
			co_product_qty=10,
			process_loss_percentage=20,
		)
		bom = make_co_product_bom(fg_item, [(outer, 8, outer_bom), (rm_b, 1, None)])
		se_doc = make_multi_level_manufacture_entry(fg_item, bom)

		# as BOM costing: 10 SA1 made, co-product 20 each; SA2 co-product 160 of 800; FG 8 x 80 + 900
		rows = {d.item_code: (d.qty, d.amount) for d in se_doc.items if not d.s_warehouse}
		self.assertEqual(rows[inner_co_product], (10, 200))
		self.assertEqual(rows[outer_co_product], (10, 160))
		self.assertEqual(rows[fg_item], (1, 1540))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"set_op_cost_and_secondary_items_from_sub_assemblies": 1}
	)
	def test_sub_assembly_from_two_boms_takes_each_bom_yield(self):
		# FG: 8 SA from BOM A (4 RMA make 8 of 10, 10 co-product) and 2 SA from BOM B (5 RMA make 10)
		rm_a, rm_b = make_co_product_raw_materials()
		sub_assembly, fg_item, co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(3)
		)
		bom_a = make_co_product_bom(
			sub_assembly,
			[(rm_a, 4, None)],
			co_product,
			quantity=10,
			co_product_qty=10,
			process_loss_percentage=20,
		)
		bom_b = make_co_product_bom(sub_assembly, [(rm_a, 5, None)], quantity=10)
		bom = make_co_product_bom(fg_item, [(sub_assembly, 8, bom_a), (sub_assembly, 2, bom_b)])
		se_doc = make_multi_level_manufacture_entry(fg_item, bom)

		# 8 good SA from BOM A take one run of 10, which makes 10 co-product
		self.assertEqual(next(d.qty for d in se_doc.items if d.item_code == co_product), 10)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"set_op_cost_and_secondary_items_from_sub_assemblies": 1}
	)
	def test_sub_assembly_co_product_net_of_its_loss_is_not_rounded_up_a_unit(self):
		# SA: 9 RMA make 9 of 10; 10 co-product less 10%. 1 SA makes 10 / 9 x 0.9 = 1 co-product
		rm_a, rm_b = make_co_product_raw_materials()
		sub_assembly, fg_item, co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(3)
		)
		sub_bom = make_co_product_bom(
			sub_assembly,
			[(rm_a, 9, None)],
			co_product,
			quantity=10,
			co_product_qty=10,
			process_loss_per=10,
			process_loss_percentage=10,
		)
		bom = make_co_product_bom(fg_item, [(sub_assembly, 1, sub_bom), (rm_b, 1, None)])
		se_doc = make_multi_level_manufacture_entry(fg_item, bom)

		self.assertEqual(next(d.qty for d in se_doc.items if d.item_code == co_product), 1)

	def test_co_product_net_of_a_rounded_loss_is_not_rounded_up_a_unit(self):
		# 33.33% of 3 is 0.9999, which the BOM rounds to a loss of 1
		rm_a, rm_b = make_co_product_raw_materials()
		fg_item, co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(2)
		)
		bom = make_co_product_bom(
			fg_item, [(rm_a, 1, None)], co_product, co_product_qty=3, process_loss_per=33.33
		)
		se_doc = make_multi_level_manufacture_entry(fg_item, bom)

		self.assertEqual(next(d.qty for d in se_doc.items if d.item_code == co_product), 2)

	def test_disassembly_from_bom_takes_the_co_product_qty_manufacture_makes(self):
		# 33.33% of 3 Nos is a BOM loss of 1, so 100 FG make 200, not 201
		rm_item, fg_item, co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(3)
		)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=100, basic_rate=100
		)
		bom = make_co_product_bom(
			fg_item, [(rm_item, 1, None)], co_product, co_product_qty=3, process_loss_per=33.33
		)
		wo_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom,
			qty=100,
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
		)
		manufacture = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 100))
		manufacture.insert()
		disassembly = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Disassemble",
				"stock_entry_type": "Disassemble",
				"company": "_Test Company",
				"from_bom": 1,
				"bom_no": bom,
				"fg_completed_qty": 100,
				"from_warehouse": "_Test Warehouse - _TC",
				"to_warehouse": "_Test Warehouse - _TC",
			}
		)
		disassembly.get_items()

		for entry in (manufacture, disassembly):
			self.assertEqual(next(d.qty for d in entry.items if d.item_code == co_product), 200)

	def test_co_product_below_the_row_precision_is_left_out(self):
		# 1 FG of a BOM for 3 makes a third of the smallest qty the row holds, which saves as 0
		rm_a, rm_b = make_co_product_raw_materials()
		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name
		co_product = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		precision = frappe.get_precision("BOM Secondary Item", "qty")
		bom = make_co_product_bom(
			fg_item, [(rm_a, 3, None)], co_product, quantity=3, co_product_qty=10**-precision
		)
		se_doc = make_multi_level_manufacture_entry(fg_item, bom)

		self.assertFalse([d for d in se_doc.items if d.item_code == co_product])

	def test_whole_number_co_product_below_the_row_precision_is_rounded_up(self):
		# 1 Nos per 1,000 FG: 4 FG make 0.004, which a whole number UOM rounds up to 1
		rm_a, rm_b = make_co_product_raw_materials()
		fg_item, co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(2)
		)
		bom = make_co_product_bom(fg_item, [(rm_a, 1000, None)], co_product, quantity=1000)

		self.assertEqual(get_secondary_item_qty(get_secondary_items(bom)[0], 4), 1)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"set_op_cost_and_secondary_items_from_sub_assemblies": 1}
	)
	def test_sub_assembly_co_product_takes_no_more_than_the_posted_component_cost(self):
		# 2 FG need 2 RMA at 100 for 2 SA, but only 1 is posted: the co-product takes 20% of 100, not 200
		rm_a, rm_b = make_co_product_raw_materials()
		sub_assembly, fg_item, co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(3)
		)
		sub_bom = make_co_product_bom(sub_assembly, [(rm_a, 1, None)], co_product)
		bom = make_co_product_bom(fg_item, [(sub_assembly, 1, sub_bom), (rm_b, 1, None)])
		wo_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom,
			qty=2,
			use_multi_level_bom=1,
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
		)
		se_doc = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 2))
		next(d for d in se_doc.items if d.item_code == rm_a).qty = 1
		se_doc.insert()
		se_doc.submit()

		amounts = {d.item_code: d.amount for d in se_doc.items}
		self.assertEqual(amounts[co_product], 20)
		self.assertEqual(amounts[fg_item], 1880)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"set_op_cost_and_secondary_items_from_sub_assemblies": 1}
	)
	def test_co_product_of_a_sub_assembly_reached_through_two_paths_is_rounded_once(self):
		# FG: 1 SA1 + 1 SA2, each using 4 SA; SA's BOM makes 1 Nos co-product per 1,000: 0.008 is 1
		rm_a, rm_b = make_co_product_raw_materials()
		test_stock_entry.make_stock_entry(
			item_code=rm_a, target="_Test Warehouse - _TC", qty=5, basic_rate=100
		)
		sub_assembly, sa1, sa2, fg_item, co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(5)
		)
		sub_bom = make_co_product_bom(sub_assembly, [(rm_a, 1000, None)], co_product, quantity=1000)
		bom_1 = make_co_product_bom(sa1, [(sub_assembly, 4, sub_bom)])
		bom_2 = make_co_product_bom(sa2, [(sub_assembly, 4, sub_bom)])
		bom = make_co_product_bom(fg_item, [(sa1, 1, bom_1), (sa2, 1, bom_2)])
		se_doc = make_multi_level_manufacture_entry(fg_item, bom)

		self.assertEqual([d.qty for d in se_doc.items if d.item_code == co_product], [1])

	def test_job_card_default_takes_the_co_product_qty_manufacture_makes(self):
		# 33.33% of 3 Nos is a BOM loss of 1, so 100 FG make 200, not 200.01
		rm_item, fg_item, co_product = (
			make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(3)
		)
		bom = make_co_product_bom(
			fg_item, [(rm_item, 1, None)], co_product, co_product_qty=3, process_loss_per=33.33
		)
		job_card = frappe.new_doc("Job Card", company="_Test Company", bom_no=bom, for_quantity=100)
		job_card.set_secondary_items()

		self.assertEqual(job_card.secondary_items[0].stock_qty, 200)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "get_rm_cost_from_consumption_entry": 1}
	)
	def test_get_rm_cost_from_consumption_entry(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		rm = make_item(properties={"is_stock_item": 1}).name
		fg = make_item(properties={"is_stock_item": 1}).name

		make_stock_entry_test_record(
			purpose="Material Receipt",
			item_code=rm,
			target="Stores - _TC",
			qty=10,
			basic_rate=100,
		)
		make_stock_entry_test_record(
			purpose="Material Receipt",
			item_code=rm,
			target="Stores - _TC",
			qty=10,
			basic_rate=200,
		)

		bom = make_bom(item=fg, raw_materials=[rm], rate=150).name
		wo = make_wo_order_test_record(
			production_item=fg,
			bom_no=bom,
			qty=10,
		)

		mte = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		mte.items[0].s_warehouse = "Stores - _TC"
		mte.insert().submit()

		mce = frappe.get_doc(make_stock_entry(wo.name, "Material Consumption for Manufacture", 10))
		mce.insert().submit()

		me = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		me.insert().submit()

		valuation_rate = sum([item.valuation_rate * item.transfer_qty for item in mce.items]) / 10
		self.assertEqual(me.items[0].valuation_rate, valuation_rate)

	def test_capcity_planning_for_workstation(self):
		frappe.db.set_single_value(
			"Manufacturing Settings",
			{
				"disable_capacity_planning": 0,
				"capacity_planning_for_days": 1,
				"mins_between_operations": 10,
			},
		)

		properties = {"is_stock_item": 1, "valuation_rate": 100}
		fg_item = make_item("Test FG Item For Capacity Planning", properties).name

		rm_item = make_item("Test RM Item For Capacity Planning", properties).name

		workstation = "Test Workstation For Capacity Planning"
		if not frappe.db.exists("Workstation", workstation):
			make_workstation(workstation=workstation, production_capacity=1)

		operation = "Test Operation For Capacity Planning"
		if not frappe.db.exists("Operation", operation):
			make_operation(operation=operation, workstation=workstation)

		bom_doc = make_bom(
			item=fg_item,
			source_warehouse="Stores - _TC",
			raw_materials=[rm_item],
			with_operations=1,
			do_not_submit=True,
		)

		bom_doc.append(
			"operations",
			{"operation": operation, "time_in_mins": 1420, "hour_rate": 100, "workstation": workstation},
		)
		bom_doc.submit()

		# 1st Work Order,
		# Capacity to run parallel the operation 'Test Operation For Capacity Planning' is 2
		wo_doc = make_wo_order_test_record(
			production_item=fg_item, qty=1, planned_start_date="2024-02-25 00:00:00", do_not_submit=1
		)

		wo_doc.submit()
		job_cards = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name},
		)

		self.assertEqual(len(job_cards), 1)

		# 2nd Work Order,
		wo_doc = make_wo_order_test_record(
			production_item=fg_item, qty=1, planned_start_date="2024-02-25 00:00:00", do_not_submit=1
		)

		wo_doc.submit()
		job_cards = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name},
		)

		self.assertEqual(len(job_cards), 1)

		# 3rd Work Order, capacity is full
		wo_doc = make_wo_order_test_record(
			production_item=fg_item, qty=1, planned_start_date="2024-02-25 00:00:00", do_not_submit=1
		)

		self.assertRaises(CapacityError, wo_doc.submit)

		frappe.db.set_single_value(
			"Manufacturing Settings", {"disable_capacity_planning": 1, "mins_between_operations": 0}
		)

	def test_partial_material_consumption_with_batch(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		frappe.db.set_single_value("Manufacturing Settings", "material_consumption", 1)
		frappe.db.set_single_value(
			"Manufacturing Settings",
			"backflush_raw_materials_based_on",
			"Material Transferred for Manufacture",
		)

		fg_item = make_item(
			"Test FG Item For Partial Material Consumption",
			{"is_stock_item": 1},
		).name

		rm_item = make_item(
			"Test RM Item For Partial Material Consumption",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TST-BATCH-PMCC-.####",
			},
		).name

		make_bom(
			item=fg_item,
			source_warehouse="Stores - _TC",
			raw_materials=[rm_item],
		)

		make_stock_entry_test_record(
			purpose="Material Receipt",
			item_code=rm_item,
			target="Stores - _TC",
			qty=10,
			basic_rate=100,
		)

		wo_order = make_wo_order_test_record(item=fg_item, qty=10)

		stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 10))
		stock_entry.submit()
		stock_entry.reload()

		batch_no = get_batch_from_bundle(stock_entry.items[0].serial_and_batch_bundle)

		stock_entry = frappe.get_doc(
			make_stock_entry(wo_order.name, "Material Consumption for Manufacture", 10)
		)

		self.assertEqual(stock_entry.items[0].batch_no, batch_no)
		self.assertEqual(stock_entry.items[0].use_serial_batch_fields, 1)

		frappe.db.set_single_value("Manufacturing Settings", "material_consumption", 0)
		frappe.db.set_single_value(
			"Manufacturing Settings",
			"backflush_raw_materials_based_on",
			"BOM",
		)

	def test_disassemby_order(self):
		fg_item = "Test Disassembly Item"
		source_warehouse = "Stores - _TC"
		raw_materials = ["Test Disassembly RM Item 1", "Test Disassembly RM Item 2"]

		make_item(fg_item, {"is_stock_item": 1})
		for item in raw_materials:
			make_item(item, {"is_stock_item": 1})
			test_stock_entry.make_stock_entry(
				item_code=item,
				target=source_warehouse,
				qty=1,
				basic_rate=100,
			)

		make_bom(item=fg_item, source_warehouse=source_warehouse, raw_materials=raw_materials)

		wo = make_wo_order_test_record(
			item=fg_item,
			qty=1,
			source_warehouse=source_warehouse,
			skip_transfer=1,
		)

		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1))
		for row in stock_entry.items:
			if row.item_code in raw_materials:
				row.s_warehouse = source_warehouse

		stock_entry.submit()

		wo.reload()
		self.assertEqual(wo.status, "Completed")

		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", 1))
		stock_entry.save()

		self.assertEqual(stock_entry.purpose, "Disassemble")

		for row in stock_entry.items:
			if row.item_code == fg_item:
				self.assertTrue(row.s_warehouse)
				self.assertFalse(row.t_warehouse)
			else:
				self.assertFalse(row.s_warehouse)
				self.assertTrue(row.t_warehouse)

		stock_entry.submit()

	def test_disassembled_qty_sums_without_float_noise(self):
		wo = frappe.new_doc("Work Order")
		wo.update({"docstatus": 1, "produced_qty": 0.3, "disassembled_qty": 0.1})
		with (
			patch.object(wo, "db_set"),
			patch(
				"erpnext.stock.doctype.stock_entry.services.manufacturing.get_available_fg_qty",
				return_value=0.2,
			),
		):
			wo.update_disassembled_qty(0.2)

		self.assertEqual(wo.disassembled_qty, 0.3)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 1,
		},
	)
	def test_disassembly_returns_material_of_consumption_entries(self):
		consumption = "Material Consumption for Manufacture"
		work_order = make_transferred_consumption_work_order()
		rm_item = work_order.required_items[0].item_code
		first = frappe.get_doc(make_stock_entry(work_order.name, consumption, 6)).submit()
		second = frappe.get_doc(make_stock_entry(work_order.name, consumption, 4)).submit()
		frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 10)).submit()

		returned = defaultdict(float)
		for qty in (3, 7):
			disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", qty))
			disassembly.submit()
			rows = [row for row in disassembly.items if row.item_code == rm_item]
			self.assertEqual(sum(row.qty for row in rows), qty * 2)
			self.assertEqual(disassembly.total_incoming_value, disassembly.total_outgoing_value)
			for row in rows:
				returned[row.against_stock_entry] += row.qty

		self.assertEqual(returned, {first.name: 12, second.name: 8})

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_shares_consumption_over_manufacture_entries(self):
		consumption = "Material Consumption for Manufacture"
		work_order = make_transferred_consumption_work_order()
		rm_item = work_order.required_items[0].item_code
		for qty in (6, 4):
			frappe.get_doc(make_stock_entry(work_order.name, consumption, qty)).submit()
		source = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5)).submit().name
		frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5)).submit()

		# the whole order first, then one entry, which must net what the first returned from each row
		for qty, source_stock_entry in ((5, None), (1, source), (4, source)):
			disassembly = frappe.get_doc(
				make_stock_entry(work_order.name, "Disassemble", qty, source_stock_entry=source_stock_entry)
			)
			disassembly.submit()
			returned_qty = sum(row.qty for row in disassembly.items if row.item_code == rm_item)
			self.assertEqual(returned_qty, qty * 2)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_of_serial_item_in_consumption_and_manufacture_entries(self):
		work_order = make_transferred_consumption_work_order(
			rm_properties={"stock_uom": "Nos", "has_serial_no": 1, "serial_no_series": "DIS-CON-.#####"}
		)
		rm_item = work_order.required_items[0].item_code
		frappe.get_doc(make_stock_entry(work_order.name, "Material Consumption for Manufacture", 5)).submit()
		for _ in range(2):
			manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5))
			row = next(row for row in manufacture.items if row.item_code == rm_item)
			row.qty = 5
			manufacture.submit()

		returned = []
		for qty in (3, 7):
			disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", qty))
			disassembly.insert().submit()
			for row in disassembly.items:
				if row.item_code == rm_item:
					returned += get_serial_nos_from_bundle(row.serial_and_batch_bundle)

		self.assertEqual(len(returned), 20)
		self.assertEqual(len(set(returned)), 20)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_of_manufacture_entry_skips_returned_serial_nos(self):
		work_order = make_transferred_consumption_work_order(
			rm_properties={"stock_uom": "Nos", "has_serial_no": 1, "serial_no_series": "DIS-SKIP-.#####"}
		)
		rm_item = work_order.required_items[0].item_code
		frappe.get_doc(make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)).submit()
		source = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5)).submit().name
		frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5)).submit()

		returned = set()
		for source_stock_entry in (None, source):
			disassembly = frappe.get_doc(
				make_stock_entry(work_order.name, "Disassemble", 5, source_stock_entry=source_stock_entry)
			)
			disassembly.insert().submit()
			row = next(row for row in disassembly.items if row.item_code == rm_item)
			returned.update(get_serial_nos_from_bundle(row.serial_and_batch_bundle))

		self.assertEqual(len(returned), 20)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_whole_order_disassembly_counts_entry_without_work_order(self):
		work_order = make_transferred_consumption_work_order(rm_properties={"stock_uom": "Nos"})
		rm_item = work_order.required_items[0].item_code
		consumption = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)
		)
		consumption.items[0].qty = 3
		consumption.submit()
		for _ in range(2):
			manufacture = make_manufacture_entry_without_materials(work_order, 5)

		by_source = frappe.get_doc(
			make_stock_entry(work_order.name, "Disassemble", 5, source_stock_entry=manufacture.name)
		)
		by_source.work_order = None
		by_source.submit()
		self.assertEqual(by_source.work_order, work_order.name)
		whole_order = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 5)).submit()

		returned = [row.qty for row in by_source.items + whole_order.items if row.item_code == rm_item]
		self.assertEqual(returned, [1, 2])
		self.assertEqual(frappe.db.get_value("Work Order", work_order.name, "disassembled_qty"), 10)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_cannot_be_posted_before_consumption(self):
		def make_disassembly(consumed_qty):
			work_order = make_transferred_consumption_work_order(rm_properties={"stock_uom": "Nos"})
			make_manufacture_entry_without_materials(work_order, 5)
			consumption = frappe.get_doc(
				make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)
			)
			consumption.items[0].qty = consumed_qty
			consumption.update({"set_posting_time": 1, "posting_date": add_days(today(), 2)})
			consumption.submit()
			disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 2))
			disassembly.update({"set_posting_time": 1, "posting_date": add_days(today(), 1)})
			return disassembly

		self.assertRaisesRegex(
			frappe.ValidationError, "consumed the raw materials", make_disassembly(consumed_qty=20).save
		)
		# 2 of 5 finished goods return no whole unit of 1, so that entry does not limit the date
		make_disassembly(consumed_qty=1).submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_rows_must_match_source_rows(self):
		work_order = make_transferred_consumption_work_order()
		other_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		frappe.get_doc(make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)).submit()
		make_manufacture_entry_without_materials(work_order, 10)

		def duplicate_material(disassembly, material, _):
			disassembly.append("items", {**material.as_dict(), "name": None, "idx": None})

		def change_material(_, material, __):
			material.item_code = other_item

		def receive_finished_good(_, __, finished_good):
			finished_good.t_warehouse, finished_good.s_warehouse = finished_good.s_warehouse, None

		later_entry = test_stock_entry.make_stock_entry(
			item_code=other_item,
			target="Stores - _TC",
			qty=1,
			basic_rate=100,
			posting_date=add_days(today(), 1),
			posting_time="10:00:00",
			do_not_submit=True,
		)

		def link_row_of_another_entry(_, material, __):
			material.ste_detail = later_entry.items[0].name

		for tamper, message in (
			(duplicate_material, "already returned by another row"),
			(change_material, "is not part of the source"),
			(receive_finished_good, "must only have a Source Warehouse"),
			(link_row_of_another_entry, "is missing from this disassembly"),
		):
			disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 10))
			finished_good = next(row for row in disassembly.items if row.is_finished_item)
			material = next(row for row in disassembly.items if not row.is_finished_item)
			tamper(disassembly, material, finished_good)
			with self.subTest(tamper.__name__):
				self.assertRaisesRegex(frappe.ValidationError, message, disassembly.save)

		disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 10))
		material = next(row for row in disassembly.items if not row.is_finished_item)
		source_entry, material.against_stock_entry = material.against_stock_entry, None
		disassembly.save()
		self.assertEqual(material.against_stock_entry, source_entry)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_returns_free_material_at_zero_value(self):
		work_order = make_transferred_consumption_work_order(rm_rate=0)
		rm_item = work_order.required_items[0].item_code
		frappe.get_doc(make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)).submit()
		manufacture = make_manufacture_entry_without_materials(work_order, 10, submit=False)
		manufacture.items[0].allow_zero_valuation_rate = 1
		manufacture.submit()
		# stock of the same material with a value must not set the rate of the returned one
		test_stock_entry.make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=5, basic_rate=100)

		disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 10)).submit()
		self.assertEqual(disassembly.total_incoming_value, 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_refuses_source_entry_without_work_order(self):
		work_order = make_transferred_consumption_work_order()
		standalone = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5))
		standalone.work_order = None
		standalone.submit()
		frappe.get_doc(make_stock_entry(work_order.name, "Material Consumption for Manufacture", 5)).submit()
		make_manufacture_entry_without_materials(work_order, 5)

		disassembly = frappe.get_doc(
			make_stock_entry(work_order.name, "Disassemble", 5, source_stock_entry=standalone.name)
		)
		self.assertRaisesRegex(frappe.ValidationError, "does not belong to Work Order", disassembly.save)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_leaves_material_consumed_for_later_production(self):
		def consume(work_order, qty):
			frappe.get_doc(
				make_stock_entry(work_order.name, "Material Consumption for Manufacture", qty)
			).submit()

		def get_returned_qty(work_order, qty):
			disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", qty)).submit()
			return sum(row.transfer_qty for row in disassembly.items if not row.is_finished_item)

		# material for 10 consumed at once, finished goods made and disassembled 5 at a time
		work_order = make_transferred_consumption_work_order()
		consume(work_order, 10)
		for _ in range(2):
			make_manufacture_entry_without_materials(work_order, 5)
			self.assertEqual(get_returned_qty(work_order, 5), 10)

		# the first consumption entry is returned in full before the second one is made
		work_order = make_transferred_consumption_work_order()
		returned = []
		for disassembled in ((5,), (2, 3)):
			consume(work_order, 5)
			make_manufacture_entry_without_materials(work_order, 5)
			returned += [get_returned_qty(work_order, qty) for qty in disassembled]
		self.assertEqual(returned, [10, 4, 6])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_of_material_in_manufacture_and_consumption_entries(self):
		consumption_purpose = "Material Consumption for Manufacture"

		def get_returned(**kwargs):
			disassembly = frappe.get_doc(
				make_stock_entry(work_order.name, "Disassemble", 5, **kwargs)
			).submit()
			return {row.against_stock_entry: row.qty for row in disassembly.items if not row.is_finished_item}

		# 5 made from the material of their own entry, more consumed for the other 5
		work_order = make_transferred_consumption_work_order()
		manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5)).submit()
		consumption = frappe.get_doc(make_stock_entry(work_order.name, consumption_purpose, 5)).submit()
		self.assertRaisesRegex(frappe.ValidationError, "finished goods made so far need", get_returned)

		other_manufacture = make_manufacture_entry_without_materials(work_order, 5)
		self.assertEqual(get_returned(source_stock_entry=manufacture.name), {manufacture.name: 10})
		self.assertEqual(get_returned(source_stock_entry=other_manufacture.name), {consumption.name: 10})

		# half of the material of the same 5 in each entry
		work_order = make_transferred_consumption_work_order()
		entries = []
		for purpose in (consumption_purpose, "Manufacture"):
			entry = frappe.get_doc(make_stock_entry(work_order.name, purpose, 5))
			next(row for row in entry.items if not row.is_finished_item).qty = 5
			entries.append(entry.submit().name)
		self.assertEqual(get_returned(), dict.fromkeys(entries, 5))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_returns_substitute_in_manufacture_and_consumption_entries(self):
		work_order = make_transferred_consumption_work_order()
		planned_item = work_order.required_items[0].item_code
		substitute = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		allow_alternative_item(work_order, planned_item, substitute)
		test_stock_entry.make_stock_entry(
			item_code=substitute, target=work_order.wip_warehouse, qty=10, basic_rate=100
		)

		consumed = {}
		for purpose, fg_qty, qty in (("Material Consumption for Manufacture", 2, 4), ("Manufacture", 5, 6)):
			entry = frappe.get_doc(make_stock_entry(work_order.name, purpose, fg_qty))
			row = next(row for row in entry.items if not row.is_finished_item)
			row.update({"item_code": substitute, "original_item": planned_item, "qty": qty})
			consumed[(entry.submit().name, substitute)] = qty

		disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 5)).submit()
		returned = {
			(row.against_stock_entry, row.item_code): row.qty
			for row in disassembly.items
			if not row.is_finished_item
		}
		self.assertEqual(returned, consumed)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
			"overproduction_percentage_for_work_order": 20,
		},
	)
	def test_disassembly_leaves_material_consumed_for_overproduction(self):
		# material for 12 consumed at once, as the allowance lets an order of 10 make 12
		work_order = make_transferred_consumption_work_order(rm_qty=3)
		consumption = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)
		)
		consumption.fg_completed_qty = 12
		consumption.items[0].qty = 24
		consumption.submit()

		for _ in range(2):
			make_manufacture_entry_without_materials(work_order, 6)
			disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 6)).submit()
			self.assertEqual([row.qty for row in disassembly.items if not row.is_finished_item], [12])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_returns_whole_units_of_several_consumption_entries(self):
		work_order = make_transferred_consumption_work_order(rm_properties={"stock_uom": "Nos"})
		for _ in range(5):
			frappe.get_doc(
				make_stock_entry(work_order.name, "Material Consumption for Manufacture", 2)
			).submit()
		make_manufacture_entry_without_materials(work_order, 10)

		# each entry consumed 4, so 20% of it is not a whole unit
		for qty in (2, 8):
			disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", qty)).submit()
			returned_qty = sum(row.qty for row in disassembly.items if not row.is_finished_item)
			self.assertEqual(returned_qty, qty * 2)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_needs_access_to_consumption_entries(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		from erpnext.projects.doctype.project.test_project import make_project

		work_order = make_transferred_consumption_work_order()
		consumption = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)
		).submit()
		make_manufacture_entry_without_materials(work_order, 10)
		disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 10))

		allowed, hidden = (
			make_project({"project_name": f"_Test Disassembly {name}"}).name for name in ("Allowed", "Hidden")
		)
		consumption.db_set("project", hidden)
		user = create_user("wo-disassembly-restricted@example.com", "Manufacturing User", "Stock User")
		add_user_permission("Project", allowed, user.name)

		with self.set_user(user.name):
			self.assertRaises(frappe.PermissionError, disassembly.insert)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_returns_batch_of_each_consumed_row(self):
		work_order = make_transferred_consumption_work_order(
			rm_properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "DIS-ROW-.#####",
			}
		)
		consumption = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)
		)
		material = consumption.items[0]
		test_stock_entry.make_stock_entry(
			item_code=material.item_code, target=material.s_warehouse, qty=10, basic_rate=150
		)
		first_batch, second_batch = frappe.get_all(
			"Batch", {"item": material.item_code}, pluck="name", order_by="creation"
		)
		material.update({"qty": 10, "use_serial_batch_fields": 1, "batch_no": first_batch})
		consumption.append(
			"items", {**material.as_dict(), "name": None, "idx": None, "batch_no": second_batch}
		)
		consumption.insert().submit()
		make_manufacture_entry_without_materials(work_order, 10)

		disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 5)).insert().submit()
		returned = [
			(get_batch_from_bundle(row.serial_and_batch_bundle), row.qty)
			for row in disassembly.items
			if not row.is_finished_item
		]
		self.assertEqual(returned, [(first_batch, 5), (second_batch, 5)])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_skips_material_that_rounds_to_zero(self):
		work_order = make_transferred_consumption_work_order(rm_qty=10)
		rm_item = frappe.get_doc("Item", work_order.required_items[0].item_code)
		rm_item.append("uoms", {"uom": "Tonne", "conversion_factor": 1000}).db_insert()
		consumption = frappe.get_doc(
			make_stock_entry(work_order.name, "Material Consumption for Manufacture", 10)
		)
		consumption.items[0].update({"qty": 0.1, "uom": "Tonne", "conversion_factor": 1000})
		consumption.submit()
		make_manufacture_entry_without_materials(work_order, 10)

		# 0.01 of 10 finished goods returns 0.1 Kg, which is 0.0001 Tonne
		disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 0.01)).submit()
		self.assertEqual([row.is_finished_item for row in disassembly.items], [1])
		# the next disassembly returns it together with its own material
		disassembly = frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 9.99)).submit()
		material = next(row for row in disassembly.items if not row.is_finished_item)
		self.assertEqual(material.transfer_qty, 100)

	def test_disassembly_of_semi_finished_good_is_not_counted_in_work_order(self):
		work_order = make_transferred_consumption_work_order()
		source = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 10)).submit().name
		disassembly = frappe.get_doc(
			make_stock_entry(work_order.name, "Disassemble", 1, source_stock_entry=source)
		)
		disassembly.work_order = None
		# an operation has produced its item, the Work Order has not produced the final one yet
		work_order.db_set({"track_semi_finished_goods": 1, "produced_qty": 0})
		disassembly.submit()

		self.assertFalse(disassembly.work_order)
		self.assertEqual(work_order.reload().disassembled_qty, 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"get_rm_cost_from_consumption_entry": 0,
		},
	)
	def test_disassembly_returns_serial_nos_consumed_again(self):
		consumption = "Material Consumption for Manufacture"
		work_order = make_transferred_consumption_work_order(
			rm_properties={"stock_uom": "Nos", "has_serial_no": 1, "serial_no_series": "DIS-AGAIN-.#####"}
		)
		rm_item = work_order.required_items[0].item_code

		def disassemble(source):
			disassembly = frappe.get_doc(
				make_stock_entry(work_order.name, "Disassemble", 5, source_stock_entry=source.name)
			)
			disassembly.insert().submit()
			rows = [row for row in disassembly.items if row.item_code == rm_item]
			return [
				serial_no
				for row in rows
				for serial_no in get_serial_nos_from_bundle(row.serial_and_batch_bundle)
			]

		frappe.get_doc(make_stock_entry(work_order.name, consumption, 5)).submit()
		returned = disassemble(make_manufacture_entry_without_materials(work_order, 5))
		numbers = "\n".join(SerialBatchIdentity("Serial No").get_number_map(returned).values())

		# the returned serial nos go back to production and are consumed by a second entry
		test_stock_entry.make_stock_entry(
			item_code=rm_item,
			source="Stores - _TC",
			target=work_order.wip_warehouse,
			qty=10,
			serial_no=numbers,
			use_serial_batch_fields=1,
		)
		second = frappe.get_doc(make_stock_entry(work_order.name, consumption, 5))
		second.items[0].update({"serial_no": numbers, "use_serial_batch_fields": 1})
		second.insert().submit()

		returned_again = disassemble(make_manufacture_entry_without_materials(work_order, 5))
		self.assertCountEqual(returned_again, returned)

	def test_disassembly_available_qty_has_no_float_noise(self):
		from erpnext.manufacturing.doctype.work_order.work_order import get_disassembly_available_qty

		real_get_value = frappe.db.get_value

		def get_value(doctype, filters=None, *args, **kwargs):
			if doctype != "Stock Entry":
				return real_get_value(doctype, filters, *args, **kwargs)
			return frappe._dict(fg_completed_qty=0.3) if isinstance(filters, str) else 0.1

		with patch.object(frappe.db, "get_value", side_effect=get_value):
			self.assertEqual(get_disassembly_available_qty("Manufacture Entry"), 0.2)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_disassembly_after_process_loss_uses_the_finished_good_qty(self):
		from erpnext.manufacturing.doctype.work_order.work_order import get_disassembly_available_qty

		rm_item = make_item("Test Loss Disassembly RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		fg_item = make_item("Test Loss Disassembly FG", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], process_loss_percentage=10)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=40)

		def make_work_order(manufacture_qtys):
			work_order = make_wo_order_test_record(
				production_item=fg_item,
				bom_no=bom.name,
				qty=10,
				skip_transfer=1,
				source_warehouse="_Test Warehouse - _TC",
				stock_uom="Kg",
			)
			for qty in manufacture_qtys:
				manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", qty))
				manufacture.submit()
			return work_order.name, manufacture.name

		def disassembled_rm_qty(work_order, source_stock_entry=None):
			disassembly = frappe.get_doc(
				make_stock_entry(work_order, "Disassemble", 9, source_stock_entry=source_stock_entry)
			)
			return sum(row.qty for row in disassembly.items if row.item_code == rm_item)

		work_order, manufacture = make_work_order([10])
		self.assertEqual(get_disassembly_available_qty(manufacture), 9)
		self.assertEqual(disassembled_rm_qty(work_order, manufacture), 10)

		work_order, _ = make_work_order([5, 5])
		self.assertEqual(disassembled_rm_qty(work_order), 10)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "BOM", "transfer_extra_materials_percentage": 50},
	)
	def test_work_order_details_propose_the_qty_for_the_purpose(self):
		from erpnext.stock.doctype.stock_entry.stock_entry import get_work_order_details

		rm_item = make_item("Test Proposed Qty RM", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		fg_item = make_item("Test Proposed Qty FG", {"is_stock_item": 1, "stock_uom": "Kg"}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], process_loss_percentage=10)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=40)

		def proposed_qty(work_order, purpose):
			return get_work_order_details(work_order.name, "_Test Company", purpose)["fg_completed_qty"]

		def new_work_order(**kwargs):
			return make_wo_order_test_record(
				production_item=fg_item,
				bom_no=bom.name,
				qty=10,
				source_warehouse="_Test Warehouse - _TC",
				stock_uom="Kg",
				**kwargs,
			)

		work_order = new_work_order()
		frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 4)).submit()
		self.assertEqual(proposed_qty(work_order, "Material Transfer for Manufacture"), 6)

		work_order = new_work_order(skip_transfer=1)
		frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5)).submit()
		self.assertEqual(proposed_qty(work_order, "Manufacture"), 5)
		self.assertEqual(proposed_qty(work_order, "Disassemble"), 4.5)

		work_order = new_work_order()
		frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 15)).submit()
		self.assertEqual(proposed_qty(work_order, "Manufacture"), 10)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_pending_work_orders_for_disassemble(self):
		from erpnext.stock.doctype.stock_entry.stock_entry import get_pending_work_orders

		rm_item = make_item("Test Pending Disassemble RM", {"is_stock_item": 1}).name
		fg_item = make_item("Test Pending Disassemble FG", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item])
		test_stock_entry.make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=2)
		work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=2,
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
		)
		frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 2)).submit()

		def is_offered(purpose):
			filters = {"company": "_Test Company", "purpose": purpose}
			rows = get_pending_work_orders("Work Order", work_order.name, "name", 0, 20, filters)
			return work_order.name in [row[0] for row in rows]

		self.assertEqual(frappe.db.get_value("Work Order", work_order.name, "status"), "Completed")
		self.assertFalse(is_offered("Manufacture"))
		self.assertTrue(is_offered("Disassemble"))

		frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 2)).submit()
		self.assertFalse(is_offered("Disassemble"))

	def test_disassembly_order_with_qty_from_wo_behavior(self):
		# Create raw material and FG item
		raw_item = make_item("Test Raw for Disassembly", {"is_stock_item": 1}).name
		fg_item = make_item("Test FG for Disassembly", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, quantity=10, raw_materials=[raw_item], rm_qty=5)

		# Create and submit a Work Order for 10 qty
		wo = make_wo_order_test_record(production_item=fg_item, qty=10, bom_no=bom.name, status="Not Started")

		# create material receipt stock entry for raw material
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		make_stock_entry_test_record(
			item_code=raw_item,
			purpose="Material Receipt",
			target=wo.wip_warehouse,
			qty=10,
			basic_rate=100,
		)
		make_stock_entry_test_record(
			item_code=raw_item,
			purpose="Material Receipt",
			target=wo.fg_warehouse,
			qty=10,
			basic_rate=100,
		)

		# create material transfer for manufacture stock entry
		se_for_material_tranfer_mfr = frappe.get_doc(
			make_stock_entry(wo.name, "Material Transfer for Manufacture", wo.qty)
		)
		se_for_material_tranfer_mfr.items[0].s_warehouse = wo.wip_warehouse
		se_for_material_tranfer_mfr.save()
		se_for_material_tranfer_mfr.submit()

		se_for_manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", wo.qty))
		se_for_manufacture.submit()

		# Disassembly via WO required_items path (no source_stock_entry)
		disassemble_qty = 4
		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", disassemble_qty))

		wo.reload()
		stock_entry.save()
		stock_entry.submit()

		# Assert FG item is present with correct qty
		finished_good_entry = next((item for item in stock_entry.items if item.item_code == fg_item), None)
		self.assertIsNotNone(finished_good_entry, "Finished good item missing from stock entry")
		self.assertEqual(
			finished_good_entry.qty,
			disassemble_qty,
			f"Expected FG qty {disassemble_qty}, found {finished_good_entry.qty}",
		)

		# Assert raw materials - qty scaled from WO required_items
		for item in stock_entry.items:
			if item.item_code == fg_item:
				continue
			bom_item = next((i for i in bom.items if i.item_code == item.item_code), None)
			if bom_item:
				expected_qty = (bom_item.qty / bom.quantity) * disassemble_qty
				self.assertAlmostEqual(
					item.qty,
					expected_qty,
					places=3,
					msg=f"Raw item {item.item_code} qty mismatch: expected {expected_qty}, got {item.qty}",
				)
			else:
				self.fail(f"Unexpected item {item.item_code} found in stock entry")

		wo.reload()
		# Assert disassembled_qty field updated in Work Order
		self.assertEqual(
			wo.disassembled_qty,
			disassemble_qty,
			f"Work Order disassembled_qty mismatch: expected {disassemble_qty}, got {wo.disassembled_qty}",
		)

		# Second disassembly: explicitly linked to manufacture SE — verifies SE-linked path
		# (first disassembly auto-set source_stock_entry since there's only one manufacture entry)
		disassemble_qty_2 = 2
		stock_entry_2 = frappe.get_doc(
			make_stock_entry(
				wo.name, "Disassemble", disassemble_qty_2, source_stock_entry=se_for_manufacture.name
			)
		)
		stock_entry_2.save()
		stock_entry_2.submit()

		# All rows must trace back to se_for_manufacture
		for item in stock_entry_2.items:
			self.assertEqual(item.against_stock_entry, se_for_manufacture.name)
			self.assertTrue(item.ste_detail)

		# RM qty scaled from the manufacture SE rows
		rm_row = next((i for i in stock_entry_2.items if i.item_code == raw_item), None)
		expected_rm_qty = (bom.items[0].qty / bom.quantity) * disassemble_qty_2
		self.assertAlmostEqual(rm_row.qty, expected_rm_qty, places=3)

		wo.reload()
		self.assertEqual(wo.disassembled_qty, disassemble_qty + disassemble_qty_2)

	def test_disassembly_with_multiple_manufacture_entries(self):
		"""
		Test that disassembly does not create duplicate items when manufacturing
		is done in multiple batches (multiple manufacture stock entries), including
		secondary/scrap items.

		Scenario:
		1. Create Work Order for 10 units
		2. Transfer raw materials
		3. Manufacture in 2 parts (3 units, then 7 units) - creates 2 stock entries
		4. Create Disassembly for 4 units
		5. Verify no duplicate items in the disassembly stock entry
		"""
		# Create RM, scrap and FG item
		raw_item1 = make_item("Test Raw for Multi Batch Disassembly 1", {"is_stock_item": 1}).name
		raw_item2 = make_item("Test Raw for Multi Batch Disassembly 2", {"is_stock_item": 1}).name
		scrap_item = make_item("Test Scrap for Multi Batch Disassembly", {"is_stock_item": 1}).name
		fg_item = make_item("Test FG for Multi Batch Disassembly", {"is_stock_item": 1}).name
		bom = make_bom(
			item=fg_item,
			quantity=1,
			raw_materials=[raw_item1, raw_item2],
			rm_qty=2,
			scrap_items=[scrap_item],
			scrap_qty=10,
		)

		# Create WO
		wo = make_wo_order_test_record(production_item=fg_item, qty=10, bom_no=bom.name, status="Not Started")

		# Ensure enough stock
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		make_stock_entry_test_record(
			item_code=raw_item1,
			purpose="Material Receipt",
			target=wo.wip_warehouse,
			qty=50,
			basic_rate=100,
		)
		make_stock_entry_test_record(
			item_code=raw_item2,
			purpose="Material Receipt",
			target=wo.wip_warehouse,
			qty=50,
			basic_rate=100,
		)

		# Transfer for manufacture
		se_for_material_transfer = frappe.get_doc(
			make_stock_entry(wo.name, "Material Transfer for Manufacture", wo.qty)
		)
		for item in se_for_material_transfer.items:
			item.s_warehouse = wo.wip_warehouse
		se_for_material_transfer.save()
		se_for_material_transfer.submit()

		# First Manufacture Entry - 3 units
		se_manufacture1 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3))
		se_manufacture1.submit()

		# Second Manufacture Entry - 7 units
		se_manufacture2 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 7))
		se_manufacture2.submit()

		wo.reload()
		self.assertEqual(wo.produced_qty, 10)

		# Count manufacture entries
		manufacture_entries = frappe.get_all(
			"Stock Entry",
			filters={
				"work_order": wo.name,
				"purpose": "Manufacture",
				"docstatus": 1,
			},
		)
		self.assertEqual(len(manufacture_entries), 2, "Expected 2 manufacture entries")

		# Disassembly for 4 units
		disassemble_qty = 4
		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", disassemble_qty))
		stock_entry.save()
		stock_entry.submit()

		item_counts = {}
		for item in stock_entry.items:
			item_code = item.item_code
			item_counts[item_code] = item_counts.get(item_code, 0) + 1

		# No duplicates
		duplicates = {k: v for k, v in item_counts.items() if v > 1}
		self.assertEqual(
			len(duplicates),
			0,
			f"Found duplicate items in disassembly stock entry: {duplicates}",
		)

		expected_items = 4  # FG item + 2 raw materials + 1 scrap item
		self.assertEqual(
			len(stock_entry.items),
			expected_items,
			f"Expected {expected_items} items, found {len(stock_entry.items)}",
		)

		# FG item qty
		fg_item_row = next((i for i in stock_entry.items if i.item_code == fg_item), None)
		self.assertEqual(fg_item_row.qty, disassemble_qty)

		# Secondary/Scrap item: should be taken from scrap warehouse in disassembly
		scrap_row = next((i for i in stock_entry.items if i.item_code == scrap_item), None)
		self.assertIsNotNone(scrap_row)
		self.assertEqual(scrap_row.secondary_item_type, "Scrap")
		self.assertTrue(scrap_row.s_warehouse)
		self.assertFalse(scrap_row.t_warehouse)
		self.assertEqual(scrap_row.s_warehouse, wo.scrap_warehouse)
		# BOM has scrap_qty=10/FG but also process_loss_per=10%, so actual scrap per FG = 9
		# Total produced = 9*3 + 9*7 = 90, disassemble 4/10 → 36
		self.assertEqual(scrap_row.qty, 36)

		# RM quantities
		for bom_item in bom.items:
			expected_qty = (bom_item.qty / bom.quantity) * disassemble_qty
			rm_row = next((i for i in stock_entry.items if i.item_code == bom_item.item_code), None)
			self.assertAlmostEqual(
				rm_row.qty,
				expected_qty,
				places=3,
				msg=f"Raw material {bom_item.item_code} qty mismatch",
			)

		# -- BOM-path disassembly (no source_stock_entry, no work_order) --

		make_stock_entry_test_record(
			item_code=scrap_item,
			purpose="Material Receipt",
			target=wo.fg_warehouse,
			qty=50,
			basic_rate=10,
		)

		bom_disassemble_qty = 2
		bom_se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Disassemble",
				"purpose": "Disassemble",
				"from_bom": 1,
				"bom_no": bom.name,
				"fg_completed_qty": bom_disassemble_qty,
				"from_warehouse": wo.fg_warehouse,
				"to_warehouse": wo.wip_warehouse,
				"company": wo.company,
				"posting_date": nowdate(),
				"posting_time": nowtime(),
			}
		)
		bom_se.get_items()
		bom_se.save()
		bom_se.submit()

		bom_scrap_row = next((i for i in bom_se.items if i.item_code == scrap_item), None)
		self.assertIsNotNone(bom_scrap_row, "Scrap item must appear in BOM-path disassembly")
		# Without fix 3: qty = 10 * 2 = 20; with fix 3 (process_loss_per=10%): qty = 9 * 2 = 18
		self.assertEqual(
			bom_scrap_row.qty,
			18,
			f"BOM-path disassembly must apply process_loss_per; expected 18, got {bom_scrap_row.qty}",
		)

	def test_disassembly_mixed_uom_rows_are_aggregated_in_stock_uom(self):
		"""Quantities and rates from different row UOMs must be aggregated in stock UOM."""
		from erpnext.stock.doctype.stock_entry.services.disassemble import DisassembleStockEntry
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		raw_item_doc = make_item(
			"Test Raw for Disassembly Coherence", {"is_stock_item": 1, "stock_uom": "Nos"}
		)
		box_uom = next((row for row in raw_item_doc.uoms if row.uom == "Box"), None)
		if box_uom:
			box_uom.conversion_factor = 5
		else:
			raw_item_doc.append("uoms", {"uom": "Box", "conversion_factor": 5})
		raw_item_doc.save()
		raw_item = raw_item_doc.name
		fg_item = make_item("Test FG for Disassembly Coherence", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, quantity=1, raw_materials=[raw_item], rm_qty=2)

		wo = make_wo_order_test_record(production_item=fg_item, qty=10, bom_no=bom.name, status="Not Started")
		make_stock_entry_test_record(
			item_code=raw_item,
			purpose="Material Receipt",
			target=wo.wip_warehouse,
			qty=50,
			basic_rate=100,
		)

		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", wo.qty))
		for item in transfer.items:
			item.s_warehouse = wo.wip_warehouse
		transfer.save()
		transfer.submit()

		first = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5))
		first.submit()
		second = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5))
		second.submit()
		wo.reload()

		first_row = next(row for row in first.items if row.item_code == raw_item)
		second_row = next(row for row in second.items if row.item_code == raw_item)
		first_stock_qty = flt(first_row.transfer_qty)
		frappe.db.set_value(
			"Stock Entry Detail",
			first_row.name,
			{
				"uom": "Box",
				"conversion_factor": 5,
				"qty": first_stock_qty / 5,
				"transfer_qty": first_stock_qty,
				"basic_rate": 100,
			},
			update_modified=False,
		)
		frappe.db.set_value("Stock Entry Detail", second_row.name, "basic_rate", 200, update_modified=False)

		posted_rows = frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": ("in", [first.name, second.name]), "item_code": raw_item},
			fields=["qty", "transfer_qty", "uom", "conversion_factor", "basic_rate"],
		)
		self.assertEqual(len({row.uom for row in posted_rows}), 2)
		self.assertTrue(
			all(flt(row.qty) * flt(row.conversion_factor) == flt(row.transfer_qty) for row in posted_rows)
		)

		service = DisassembleStockEntry(frappe._dict(work_order=wo.name, source_stock_entry=None))
		source_row = next(
			row for row in service.get_items_from_manufacture_stock_entry() if row.item_code == raw_item
		)

		expected_stock_qty = sum(flt(row.transfer_qty) for row in posted_rows)
		expected_rate = (
			sum(flt(row.basic_rate) * flt(row.transfer_qty) for row in posted_rows) / expected_stock_qty
		)
		self.assertEqual(source_row.uom, source_row.stock_uom)
		self.assertEqual(flt(source_row.conversion_factor), 1.0)
		self.assertEqual(flt(source_row.qty), expected_stock_qty)
		self.assertEqual(flt(source_row.transfer_qty), expected_stock_qty)
		self.assertAlmostEqual(flt(source_row.basic_rate), expected_rate, places=6)

		disassemble_qty = 4
		disassembly = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", disassemble_qty))
		disassembly.save()
		disassembly_row = next(row for row in disassembly.items if row.item_code == raw_item)
		expected_disassembly_qty = expected_stock_qty * disassemble_qty / flt(wo.produced_qty)
		self.assertEqual(disassembly_row.uom, disassembly_row.stock_uom)
		self.assertEqual(flt(disassembly_row.conversion_factor), 1.0)
		self.assertEqual(flt(disassembly_row.transfer_qty), expected_disassembly_qty)
		disassembly.submit()

	def test_disassembly_representative_is_stable_when_entries_share_a_creation(self):
		"""The representative line must be decided by the query, not by row order on disk.

		When two Manufacture entries share a creation timestamp the entry name decides, as it always
		did -- but compared in Python, so the database's collation does not.
		"""
		from erpnext.stock.doctype.stock_entry.services.disassemble import DisassembleStockEntry
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		raw_item = make_item("Test RM for Disassembly Tie", {"is_stock_item": 1}).name
		fg_item = make_item("Test FG for Disassembly Tie", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, quantity=1, raw_materials=[raw_item], rm_qty=2)

		wo = make_wo_order_test_record(production_item=fg_item, qty=10, bom_no=bom.name, status="Not Started")
		make_stock_entry_test_record(
			item_code=raw_item,
			purpose="Material Receipt",
			target=wo.wip_warehouse,
			qty=50,
			basic_rate=100,
		)
		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", wo.qty))
		for item in transfer.items:
			item.s_warehouse = wo.wip_warehouse
		transfer.save()
		transfer.submit()

		first = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5))
		first.submit()
		second = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5))
		second.submit()

		shared_creation = frappe.db.get_value("Stock Entry", first.name, "creation")
		frappe.db.set_value("Stock Entry", second.name, "creation", shared_creation, update_modified=False)

		rows = frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": ("in", [first.name, second.name]), "item_code": raw_item},
			fields=["name", "parent", "idx"],
			order_by="name",
		)
		self.assertEqual(len(rows), 2)
		self.assertEqual(len({row.idx for row in rows}), 1, "idx must repeat for the tie to matter")

		# mark the two lines apart on a column the representative alone supplies
		warehouses = {}
		for offset, row in enumerate(rows):
			warehouse = create_warehouse(f"_Test Disassembly Tie {offset}")
			warehouses[row.parent] = warehouse
			frappe.db.set_value(
				"Stock Entry Detail", row.name, "s_warehouse", warehouse, update_modified=False
			)

		service = DisassembleStockEntry(frappe._dict(work_order=wo.name, source_stock_entry=None))
		source_row = next(
			row for row in service.get_items_from_manufacture_stock_entry() if row.item_code == raw_item
		)

		self.assertEqual(source_row.s_warehouse, warehouses[min(warehouses, key=str.casefold)])

	def test_disassembly_with_additional_rm_not_in_bom(self):
		"""
		Test that SE-linked disassembly includes additional raw materials
		that were manually added during manufacturing (not part of the BOM).

		Scenario:
		1. Create Work Order for 10 units with 2 raw materials in BOM
		2. Transfer raw materials for manufacture
		3. Manufacture in 2 parts (3 units, then 7 units)
		4. In each manufacture entry, manually add an extra consumable item
		5. Disassemble 3 units linked to first manufacture entry
		6. Verify additional RM is included with correct proportional qty from SE1
		"""
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		# Create RM and FG item
		raw_item1 = make_item("Test BOM Raw 1 for Additional RM Disassembly", {"is_stock_item": 1}).name
		raw_item2 = make_item("Test BOM Raw 2 for Additional RM Disassembly", {"is_stock_item": 1}).name
		additional_rm = make_item("Test Additional RM for Disassembly", {"is_stock_item": 1}).name
		fg_item = make_item("Test FG for Additional RM Disassembly", {"is_stock_item": 1}).name

		bom = make_bom(item=fg_item, quantity=1, raw_materials=[raw_item1, raw_item2], rm_qty=2)

		# Create WO
		wo = make_wo_order_test_record(production_item=fg_item, qty=10, bom_no=bom.name, status="Not Started")

		# Ensure enough stock
		for item in [raw_item1, raw_item2, additional_rm]:
			make_stock_entry_test_record(
				item_code=item,
				purpose="Material Receipt",
				target=wo.wip_warehouse,
				qty=100,
				basic_rate=100,
			)

		# Transfer for manufacture
		se_for_material_transfer = frappe.get_doc(
			make_stock_entry(wo.name, "Material Transfer for Manufacture", wo.qty)
		)
		for item in se_for_material_transfer.items:
			item.s_warehouse = wo.wip_warehouse
		se_for_material_transfer.save()
		se_for_material_transfer.submit()

		# First Manufacture Entry - 3 units with additional RM
		se_manufacture1 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3))
		se_manufacture1.append(
			"items",
			{
				"item_code": additional_rm,
				"qty": 3,  # 1 per unit
				"s_warehouse": wo.wip_warehouse,
				"is_finished_item": 0,
			},
		)
		se_manufacture1.save()
		se_manufacture1.submit()

		# Second Manufacture Entry - 7 units with additional RM
		se_manufacture2 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 7))
		se_manufacture2.append(
			"items",
			{
				"item_code": additional_rm,
				"qty": 7,  # 1 per unit
				"s_warehouse": wo.wip_warehouse,
				"is_finished_item": 0,
			},
		)
		se_manufacture2.save()
		se_manufacture2.submit()

		wo.reload()
		self.assertEqual(wo.produced_qty, 10)

		# Disassemble 3 units linked to first manufacture entry
		disassemble_qty = 3
		stock_entry = frappe.get_doc(
			make_stock_entry(wo.name, "Disassemble", disassemble_qty, source_stock_entry=se_manufacture1.name)
		)
		stock_entry.save()
		stock_entry.submit()

		# No duplicates
		item_counts = {}
		for item in stock_entry.items:
			item_code = item.item_code
			item_counts[item_code] = item_counts.get(item_code, 0) + 1

		duplicates = {k: v for k, v in item_counts.items() if v > 1}
		self.assertEqual(
			len(duplicates),
			0,
			f"Found duplicate items in disassembly stock entry: {duplicates}",
		)

		# Additional RM should be included — qty proportional to SE1 (3 units -> 3 additional RM)
		additional_rm_row = next((i for i in stock_entry.items if i.item_code == additional_rm), None)
		self.assertIsNotNone(
			additional_rm_row,
			f"Additional raw material {additional_rm} not found in disassembly",
		)

		# SE1 had 3 additional RM for 3 manufactured units, disassembling all 3
		expected_additional_rm_qty = 3
		self.assertAlmostEqual(
			additional_rm_row.qty,
			expected_additional_rm_qty,
			places=3,
			msg=f"Additional RM qty mismatch: expected {expected_additional_rm_qty}, got {additional_rm_row.qty}",
		)

		# BOM RM qty — scaled from SE1's rows
		for bom_item in bom.items:
			expected_qty = (bom_item.qty / bom.quantity) * disassemble_qty
			rm_row = next((i for i in stock_entry.items if i.item_code == bom_item.item_code), None)
			self.assertIsNotNone(rm_row, f"BOM raw material {bom_item.item_code} not found")
			self.assertAlmostEqual(
				rm_row.qty,
				expected_qty,
				places=3,
				msg=f"BOM raw material {bom_item.item_code} qty mismatch",
			)

		# FG qty
		fg_item_row = next((i for i in stock_entry.items if i.item_code == fg_item), None)
		self.assertEqual(fg_item_row.qty, disassemble_qty)

		# FG + 2 BOM RM + 1 additional RM = 4 items
		expected_items = 4
		self.assertEqual(
			len(stock_entry.items),
			expected_items,
			f"Expected {expected_items} items, found {len(stock_entry.items)}",
		)

		# Verify traceability
		for item in stock_entry.items:
			self.assertEqual(item.against_stock_entry, se_manufacture1.name)
			self.assertTrue(item.ste_detail)

	def test_disassembly_cannot_be_posted_before_source_manufacture(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		raw_item = make_item("Test Raw Disassembly Posting Time", {"is_stock_item": 1}).name
		fg_item = make_item("Test FG Disassembly Posting Time", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, quantity=1, raw_materials=[raw_item], rm_qty=2)
		wo = make_wo_order_test_record(production_item=fg_item, qty=5, bom_no=bom.name, status="Not Started")

		setup_date, manufacture_date = add_days(today(), -2), add_days(today(), -1)
		make_stock_entry_test_record(
			item_code=raw_item,
			purpose="Material Receipt",
			target=wo.wip_warehouse,
			qty=50,
			basic_rate=13.37,
			posting_date=setup_date,
			posting_time="08:00:00",
		)
		make_stock_entry_test_record(
			item_code=fg_item,
			purpose="Material Receipt",
			target=wo.fg_warehouse,
			qty=3,
			basic_rate=50,
			posting_date=setup_date,
			posting_time="08:00:00",
		)

		def make_entry(purpose, qty, posting_time, date=manufacture_date):
			entry = frappe.get_doc(make_stock_entry(wo.name, purpose, qty))
			entry.update({"set_posting_time": 1, "posting_date": date, "posting_time": posting_time})
			return entry

		se_transfer = make_entry("Material Transfer for Manufacture", wo.qty, "09:00:00", setup_date)
		for item in se_transfer.items:
			item.s_warehouse = wo.wip_warehouse
		se_transfer.submit()
		se_manufacture = make_entry("Manufacture", wo.qty, "10:30:00")
		se_manufacture.submit()

		disassembly = make_entry("Disassemble", 3, "10:29:59")
		self.assertEqual(disassembly.source_stock_entry, se_manufacture.name)
		self.assertRaisesRegex(frappe.ValidationError, "cannot be before", disassembly.save)

		disassembly.posting_time = "10:30:00"
		disassembly.submit()

	def test_disassembly_auto_sets_source_stock_entry(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		raw_item = make_item("Test Raw Auto Set Disassembly", {"is_stock_item": 1}).name
		fg_item = make_item("Test FG Auto Set Disassembly", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, quantity=1, raw_materials=[raw_item], rm_qty=2)

		wo = make_wo_order_test_record(production_item=fg_item, qty=5, bom_no=bom.name, status="Not Started")

		make_stock_entry_test_record(
			item_code=raw_item, purpose="Material Receipt", target=wo.wip_warehouse, qty=50, basic_rate=100
		)

		se_transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", wo.qty))
		for item in se_transfer.items:
			item.s_warehouse = wo.wip_warehouse
		se_transfer.save()
		se_transfer.submit()

		se_manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", wo.qty))
		se_manufacture.submit()

		# Disassemble without specifying source_stock_entry
		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", 3))
		stock_entry.save()

		# source_stock_entry should be auto-set since only one manufacture entry
		self.assertEqual(stock_entry.source_stock_entry, se_manufacture.name)

		# All items should have against_stock_entry linked
		for item in stock_entry.items:
			self.assertEqual(item.against_stock_entry, se_manufacture.name)
			self.assertTrue(item.ste_detail)

		stock_entry.submit()

	def test_disassembly_batch_tracked_items(self):
		from erpnext.stock.doctype.batch.batch import make_batch
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		wip_wh = "_Test Warehouse - _TC"

		rm_item = make_item(
			"Test Batch RM for Disassembly SB",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBRD-RM-.###",
			},
		).name
		fg_item = make_item(
			"Test Batch FG for Disassembly SB",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBRD-FG-.###",
			},
		).name

		bom = make_bom(item=fg_item, quantity=1, raw_materials=[rm_item], rm_qty=2)
		wo = make_wo_order_test_record(
			production_item=fg_item,
			qty=6,
			bom_no=bom.name,
			skip_transfer=1,
			source_warehouse=wip_wh,
			status="Not Started",
		)

		# Two separate RM receipts → two distinct batches (batch_1, batch_2)
		rm_receipt_1 = make_stock_entry_test_record(
			item_code=rm_item, purpose="Material Receipt", target=wip_wh, qty=6, basic_rate=100
		)
		rm_batch_1 = get_batch_from_bundle(
			frappe.db.get_value(
				"Stock Entry Detail",
				{"parent": rm_receipt_1.name, "item_code": rm_item},
				"serial_and_batch_bundle",
			)
		)

		rm_receipt_2 = make_stock_entry_test_record(
			item_code=rm_item, purpose="Material Receipt", target=wip_wh, qty=6, basic_rate=100
		)
		rm_batch_2 = get_batch_from_bundle(
			frappe.db.get_value(
				"Stock Entry Detail",
				{"parent": rm_receipt_2.name, "item_code": rm_item},
				"serial_and_batch_bundle",
			)
		)

		self.assertNotEqual(rm_batch_1, rm_batch_2, "Two receipts must create two distinct RM batches")

		fg_batch_1 = make_batch(frappe._dict(item=fg_item))
		fg_batch_2 = make_batch(frappe._dict(item=fg_item))

		# Manufacture entry 1 — 3 FG using batch_1 RM/FG
		se_manufacture_1 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3))
		for row in se_manufacture_1.items:
			if row.item_code == rm_item:
				row.batch_no = rm_batch_1
				row.use_serial_batch_fields = 1
			elif row.item_code == fg_item:
				row.batch_no = fg_batch_1
				row.use_serial_batch_fields = 1
		se_manufacture_1.save()
		se_manufacture_1.submit()

		# Manufacture entry 2 — 3 FG using batch_2 RM/FG
		se_manufacture_2 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3))
		for row in se_manufacture_2.items:
			if row.item_code == rm_item:
				row.batch_no = rm_batch_2
				row.use_serial_batch_fields = 1
			elif row.item_code == fg_item:
				row.batch_no = fg_batch_2
				row.use_serial_batch_fields = 1
		se_manufacture_2.save()
		se_manufacture_2.submit()

		# Disassemble 2 units from SE_1 only — must use SE_1's batches, not SE_2's
		disassemble_qty = 2
		stock_entry = frappe.get_doc(
			make_stock_entry(
				wo.name, "Disassemble", disassemble_qty, source_stock_entry=se_manufacture_1.name
			)
		)
		stock_entry.save()
		stock_entry.submit()

		# FG row: must use fg_batch_1 exclusively (fg_batch_2 must not appear)
		fg_row = next((i for i in stock_entry.items if i.item_code == fg_item), None)
		self.assertIsNotNone(fg_row)
		self.assertTrue(fg_row.serial_and_batch_bundle, "FG row must have a serial_and_batch_bundle")
		self.assertEqual(get_batch_from_bundle(fg_row.serial_and_batch_bundle), fg_batch_1)
		self.assertNotEqual(get_batch_from_bundle(fg_row.serial_and_batch_bundle), fg_batch_2)

		# RM row: must use rm_batch_1 exclusively (rm_batch_2 must not appear)
		rm_row = next((i for i in stock_entry.items if i.item_code == rm_item), None)
		self.assertIsNotNone(rm_row)
		self.assertTrue(rm_row.serial_and_batch_bundle, "RM row must have a serial_and_batch_bundle")
		self.assertEqual(get_batch_from_bundle(rm_row.serial_and_batch_bundle), rm_batch_1)
		self.assertNotEqual(get_batch_from_bundle(rm_row.serial_and_batch_bundle), rm_batch_2)

		# RM qty: 2 FG disassembled x 2 RM per FG = 4
		self.assertAlmostEqual(rm_row.qty, 4.0, places=3)

	def test_disassembly_serial_tracked_items(self):
		from frappe.model.naming import make_autoname

		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		wip_wh = "_Test Warehouse - _TC"

		rm_item = make_item(
			"Test Serial RM for Disassembly SB",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TSRD-RM-.####"},
		).name
		fg_item = make_item(
			"Test Serial FG for Disassembly SB",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TSRD-FG-.####"},
		).name

		bom = make_bom(item=fg_item, quantity=1, raw_materials=[rm_item], rm_qty=2)
		wo = make_wo_order_test_record(
			production_item=fg_item,
			qty=6,
			bom_no=bom.name,
			skip_transfer=1,
			source_warehouse=wip_wh,
			status="Not Started",
		)

		# Two separate RM receipts → two disjoint sets of serial numbers
		rm_receipt_1 = make_stock_entry_test_record(
			item_code=rm_item, purpose="Material Receipt", target=wip_wh, qty=6, basic_rate=100
		)
		rm_serials_1 = get_serial_numbers_from_bundle(
			frappe.db.get_value(
				"Stock Entry Detail",
				{"parent": rm_receipt_1.name, "item_code": rm_item},
				"serial_and_batch_bundle",
			)
		)
		self.assertEqual(len(rm_serials_1), 6)

		rm_receipt_2 = make_stock_entry_test_record(
			item_code=rm_item, purpose="Material Receipt", target=wip_wh, qty=6, basic_rate=100
		)
		rm_serials_2 = get_serial_numbers_from_bundle(
			frappe.db.get_value(
				"Stock Entry Detail",
				{"parent": rm_receipt_2.name, "item_code": rm_item},
				"serial_and_batch_bundle",
			)
		)
		self.assertEqual(len(rm_serials_2), 6)
		self.assertFalse(
			set(rm_serials_1) & set(rm_serials_2), "Two receipts must produce disjoint RM serial sets"
		)

		# Pre-generate two sets of FG serial numbers
		series = frappe.db.get_value("Item", fg_item, "serial_no_series")
		fg_serials_1 = [make_autoname(series) for _ in range(3)]
		fg_serials_2 = [make_autoname(series) for _ in range(3)]

		# Manufacture entry 1 — consumes rm_serials_1, produces fg_serials_1
		se_manufacture_1 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3))
		for row in se_manufacture_1.items:
			if row.item_code == rm_item:
				row.serial_no = "\n".join(rm_serials_1)
				row.use_serial_batch_fields = 1
			elif row.item_code == fg_item:
				row.serial_no = "\n".join(fg_serials_1)
				row.use_serial_batch_fields = 1
		se_manufacture_1.save()
		se_manufacture_1.submit()

		# Manufacture entry 2 — consumes rm_serials_2, produces fg_serials_2
		se_manufacture_2 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3))
		for row in se_manufacture_2.items:
			if row.item_code == rm_item:
				row.serial_no = "\n".join(rm_serials_2)
				row.use_serial_batch_fields = 1
			elif row.item_code == fg_item:
				row.serial_no = "\n".join(fg_serials_2)
				row.use_serial_batch_fields = 1
		se_manufacture_2.save()
		se_manufacture_2.submit()

		# Disassemble 2 units from SE_1 only — must use SE_1's serials, not SE_2's
		disassemble_qty = 2
		stock_entry = frappe.get_doc(
			make_stock_entry(
				wo.name, "Disassemble", disassemble_qty, source_stock_entry=se_manufacture_1.name
			)
		)
		stock_entry.save()
		stock_entry.submit()

		# FG row: 2 serials consumed — must be subset of fg_serials_1, disjoint from fg_serials_2
		fg_row = next((i for i in stock_entry.items if i.item_code == fg_item), None)
		self.assertIsNotNone(fg_row)
		self.assertTrue(fg_row.serial_and_batch_bundle, "FG row must have a serial_and_batch_bundle")
		fg_dasm_serials = get_serial_numbers_from_bundle(fg_row.serial_and_batch_bundle)
		self.assertEqual(len(fg_dasm_serials), disassemble_qty)
		self.assertTrue(set(fg_dasm_serials).issubset(set(fg_serials_1)))
		self.assertFalse(
			set(fg_dasm_serials) & set(fg_serials_2), "Disassembly must not use SE_2's FG serials"
		)

		# RM row: 4 serials returned (2 FG x 2 RM each) — subset of rm_serials_1, disjoint from rm_serials_2
		rm_row = next((i for i in stock_entry.items if i.item_code == rm_item), None)
		self.assertIsNotNone(rm_row)
		self.assertTrue(rm_row.serial_and_batch_bundle, "RM row must have a serial_and_batch_bundle")
		rm_dasm_serials = get_serial_numbers_from_bundle(rm_row.serial_and_batch_bundle)
		self.assertEqual(len(rm_dasm_serials), disassemble_qty * 2)
		self.assertTrue(set(rm_dasm_serials).issubset(set(rm_serials_1)))
		self.assertFalse(
			set(rm_dasm_serials) & set(rm_serials_2), "Disassembly must not use SE_2's RM serials"
		)

	def test_partial_disassemblies_use_different_serial_nos(self):
		from frappe.model.naming import make_autoname

		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		wip_wh = "_Test Warehouse - _TC"
		rm_item = make_item(
			"Test Serial RM for Partial Disassembly",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TSPD-RM-.####"},
		).name
		fg_item = make_item(
			"Test Serial FG for Partial Disassembly",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TSPD-FG-.####"},
		).name
		bom = make_bom(item=fg_item, quantity=1, raw_materials=[rm_item], rm_qty=2)
		wo = make_wo_order_test_record(
			production_item=fg_item, qty=4, bom_no=bom.name, skip_transfer=1, source_warehouse=wip_wh
		)

		rm_receipt = make_stock_entry_test_record(
			item_code=rm_item, purpose="Material Receipt", target=wip_wh, qty=8, basic_rate=100
		)
		rm_serials = get_serial_numbers_from_bundle(rm_receipt.items[0].serial_and_batch_bundle)
		series = frappe.db.get_value("Item", fg_item, "serial_no_series")
		fg_serials = [make_autoname(series) for _ in range(4)]

		se_manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 4))
		for row in se_manufacture.items:
			row.serial_no = "\n".join(rm_serials if row.item_code == rm_item else fg_serials)
			row.use_serial_batch_fields = 1
		se_manufacture.save()
		se_manufacture.submit()

		used_serials = {rm_item: [], fg_item: []}
		for _ in range(2):
			disassembly = frappe.get_doc(
				make_stock_entry(wo.name, "Disassemble", 2, source_stock_entry=se_manufacture.name)
			)
			disassembly.save()
			disassembly.submit()
			for row in disassembly.items:
				used_serials[row.item_code] += get_serial_numbers_from_bundle(row.serial_and_batch_bundle)

		self.assertCountEqual(used_serials[rm_item], rm_serials)
		self.assertCountEqual(used_serials[fg_item], fg_serials)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM", "material_consumption": 0}
	)
	def test_partial_manufactures_round_whole_number_raw_material_once(self):
		work_order, rm_item = make_whole_number_partial_work_order(rm_qty=1)

		consumed_qty, fg_rates = [], []
		for _ in range(4):
			manufacture = submit_manufacture_of_one(work_order)
			consumed_qty.append(sum(row.qty for row in manufacture.items if row.item_code == rm_item))
			fg_rates.append(next(row.valuation_rate for row in manufacture.items if row.is_finished_item))

		self.assertEqual(consumed_qty, [1, 0, 0, 0])
		self.assertEqual(fg_rates, [100, 0, 0, 0])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM", "material_consumption": 0}
	)
	def test_partial_manufactures_take_whole_number_raw_material_not_consumed_yet(self):
		work_order, rm_item = make_whole_number_partial_work_order(rm_qty=2)
		consumed_qty = []
		for _ in range(4):
			manufacture = submit_manufacture_of_one(work_order)
			consumed_qty.append(sum(row.qty for row in manufacture.items if row.item_code == rm_item))
		self.assertEqual(consumed_qty, [1, 0, 1, 0])

		work_order, rm_item = make_whole_number_partial_work_order(rm_qty=1)
		submit_manufacture_of_one(work_order).cancel()
		manufacture = submit_manufacture_of_one(work_order)
		self.assertEqual(sum(row.qty for row in manufacture.items if row.item_code == rm_item), 1)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 0,
			"validate_components_quantities_per_bom": 1,
		},
	)
	def test_bom_component_check_takes_whole_number_share_of_running_total(self):
		# 1.5 per unit: rounding each entry up would expect 2 every time
		work_order, rm_item = make_whole_number_partial_work_order(rm_qty=6)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=2, basic_rate=100)
		consumed_qty = []
		for _ in range(4):
			manufacture = submit_manufacture_of_one(work_order)
			consumed_qty.append(sum(row.qty for row in manufacture.items if row.item_code == rm_item))
		self.assertEqual(consumed_qty, [2, 1, 2, 1])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "BOM",
			"material_consumption": 1,
			"validate_components_quantities_per_bom": 1,
		},
	)
	def test_bom_component_check_takes_unconsumed_share_with_continuous_consumption(self):
		# 0.5 per unit: the second entry takes 1 of the 1 unconsumed, not 0 of the running total
		work_order, rm_item = make_whole_number_partial_work_order(rm_qty=2)
		consumed_qty = []
		for _ in range(2):
			manufacture = submit_manufacture_of_one(work_order)
			consumed_qty.append(sum(row.qty for row in manufacture.items if row.item_code == rm_item))
		self.assertEqual(consumed_qty, [1, 1])

	def test_bom_component_check_keeps_bom_qty_for_semi_finished_goods(self):
		"""A semi-finished goods entry is checked on its own BOM, not on the Work Order's running total."""
		from erpnext.stock.doctype.stock_entry.services.manufacturing import ManufactureStockEntry

		# the Work Order's BOM needs 1 Nos per 4 finished goods, the Job Card BOM 1 Nos per unit
		work_order, rm_item = make_whole_number_partial_work_order(rm_qty=1)
		entry = frappe.new_doc("Stock Entry", purpose="Manufacture", fg_completed_qty=4)
		service = ManufactureStockEntry(entry)
		service._wo_doc = work_order
		work_order_bom_item = frappe._dict(item_code=rm_item, qty=0.25, stock_uom="Nos")
		self.assertEqual(service.get_bom_component_qty(work_order_bom_item), 1)

		work_order.track_semi_finished_goods = 1
		job_card_bom_item = frappe._dict(item_code=rm_item, qty=1, stock_uom="Nos")
		self.assertEqual(service.get_bom_component_qty(job_card_bom_item), 4)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM", "material_consumption": 0}
	)
	def test_partial_manufactures_without_raw_materials_value_scrap_at_zero(self):
		"""An entry whose whole-number share was consumed earlier values nothing, its scrap included."""
		for valuation_type in ("Valuation Rate", "Manual"):
			with self.subTest(valuation_type=valuation_type):
				rates = get_partial_manufacture_scrap_rates(valuation_type)
				self.assertEqual(rates, [(90, 10), (0, 0), (0, 0), (0, 0)])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM", "material_consumption": 0}
	)
	def test_partial_manufactures_cap_scrap_at_consumed_cost(self):
		"""Scrap worth more than the entry's consumed cost is scaled down to it, so the finished good is not negative."""
		for valuation_type in ("Valuation Rate", "Manual"):
			with self.subTest(valuation_type=valuation_type):
				# later entries consume 1 Kg at 1 but no Nos, against scrap at 10
				rates = get_partial_manufacture_scrap_rates(valuation_type, kg_rm_qty=4)
				self.assertEqual(rates, [(91, 10), (0, 1), (0, 1), (0, 1)])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM", "material_consumption": 0}
	)
	def test_repost_keeps_capped_scrap_rate(self):
		"""A repost after later entries submit still caps the scrap of a short entry."""
		scrap_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Nos", "valuation_rate": 10}).name
		work_order, _rm_item = make_whole_number_partial_work_order(
			rm_qty=1, scrap_item=scrap_item, kg_rm_qty=4
		)
		manufactures = [submit_manufacture_of_one(work_order) for _ in range(4)]

		manufacture = frappe.get_doc("Stock Entry", manufactures[1].name)
		manufacture.flags.via_repost = True
		manufacture.calculate_rate_and_amount(reset_outgoing_rate=False, raise_error_if_no_rate=False)
		scrap_row = next(row for row in manufacture.items if row.item_code == scrap_item)
		self.assertEqual(scrap_row.basic_rate, 1)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM", "material_consumption": 0}
	)
	def test_capped_manual_scrap_rate_goes_back_up_with_consumed_cost(self):
		"""A Manual scrap rate capped on a short draft goes back to its BOM rate once the consumed cost covers it."""
		scrap_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name
		work_order, _rm_item = make_whole_number_partial_work_order(
			rm_qty=1, scrap_item=scrap_item, scrap_valuation_type="Manual", kg_rm_qty=4
		)
		submit_manufacture_of_one(work_order)

		# consumes 1 Kg at 1 and no Nos, against scrap at 10
		manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
		manufacture.save()
		scrap_row = next(row for row in manufacture.items if row.item_code == scrap_item)
		self.assertEqual(scrap_row.basic_rate, 1)

		# only Kg at 99 is left to consume
		kg_item = next(row.item_code for row in manufacture.items if row.s_warehouse)
		test_stock_entry.make_stock_entry(item_code=kg_item, target="Stores - _TC", qty=3, basic_rate=99)
		test_stock_entry.make_stock_entry(item_code=kg_item, source="Stores - _TC", qty=3)
		manufacture.save()
		scrap_row = next(row for row in manufacture.items if row.item_code == scrap_item)
		self.assertEqual(scrap_row.basic_rate, 10)

	def test_capped_secondary_rows_add_up_to_consumed_cost(self):
		"""Capping rounds the running total, so a small consumed cost leaves no row negative."""
		entry = frappe.new_doc("Stock Entry")
		for _ in range(5):
			entry.append("items", {"transfer_qty": 1, "basic_rate": 1, "basic_amount": 1})

		entry.cap_costed_out_items(entry.items, 0.03)
		self.assertEqual([row.basic_amount for row in entry.items], [0.01, 0, 0.01, 0, 0.01])

	def test_capping_sets_negative_secondary_rows_to_zero(self):
		"""A sub-assembly row priced below zero by own-cost rows is not kept negative by the cap."""
		entry = frappe.new_doc("Stock Entry")
		for amount in (10, -4.5):
			entry.append("items", {"transfer_qty": 1, "basic_rate": amount, "basic_amount": amount})

		entry.cap_costed_out_items(entry.items, 1)
		self.assertEqual([row.basic_amount for row in entry.items], [1, 0])

	def test_capping_sets_negative_secondary_rows_to_zero_within_the_consumed_cost(self):
		"""Rows that add up to less than the consumed cost still keep no negative row."""
		entry = frappe.new_doc("Stock Entry")
		for amount in (0.6, -0.05):
			entry.append("items", {"transfer_qty": 1, "basic_rate": amount, "basic_amount": amount})

		entry.cap_costed_out_items(entry.items, 1)
		self.assertEqual([row.basic_amount for row in entry.items], [0.6, 0])

	def test_partial_disassemblies_round_whole_number_components(self):
		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)
		wo, rm_item = make_whole_number_work_order("Test Whole Number Partial Disassembly")

		rm_qty = []
		for _ in range(3):
			disassembly = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", 1))
			disassembly.save()
			disassembly.submit()
			rm_qty += [row.qty for row in disassembly.items if row.item_code == rm_item]

		self.assertEqual(rm_qty, [1, 1, 2])

	def test_partial_disassemblies_skip_components_rounded_to_zero(self):
		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)
		wo, rm_item = make_whole_number_work_order("Test Zero Whole Number Partial Disassembly")

		def make_disassembly(qty):
			disassembly = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", qty))
			disassembly.save()
			return disassembly

		def rm_qty(disassembly):
			return [row.qty for row in disassembly.items if row.item_code == rm_item]

		first = make_disassembly(2)
		first.submit()
		make_disassembly(1).submit()
		first.cancel()

		# both drafts are made before either is submitted
		skipped, stale = make_disassembly(1), make_disassembly(1)
		skipped.submit()
		self.assertEqual(rm_qty(skipped), [])
		self.assertRaisesRegex(frappe.ValidationError, "missing", stale.submit)

		last = make_disassembly(1)
		last.submit()
		self.assertEqual(rm_qty(last), [2])

	def test_partial_disassemblies_round_in_the_coarser_whole_number_uom(self):
		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 1)
		wo, rm_item = make_whole_number_work_order(
			"Test Coarser Whole Number Partial Disassembly",
			{"stock_uom": "Box", "uoms": [{"uom": "Nos", "conversion_factor": 0.5}]},
			rm_row_uom=("Nos", 0.5),
		)

		rm_qty = []
		for _ in range(3):
			disassembly = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", 1))
			disassembly.save()
			disassembly.submit()
			rm_qty += [(row.qty, row.transfer_qty) for row in disassembly.items if row.item_code == rm_item]

		self.assertEqual(rm_qty, [(2, 1), (2, 1), (4, 2)])

	def test_partial_disassemblies_fill_batches_with_rounded_qty(self):
		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)
		wo, rm_item = make_whole_number_work_order(
			"Test Batch Whole Number Partial Disassembly",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TBWPD-.####"},
		)

		for expected_qty in (1, 1, 2):
			disassembly = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", 1))
			disassembly.save()
			disassembly.submit()
			rm_row = next(row for row in disassembly.items if row.item_code == rm_item)
			batch_qty = frappe.get_all(
				"Serial and Batch Entry", filters={"parent": rm_row.serial_and_batch_bundle}, pluck="qty"
			)
			self.assertEqual((rm_row.qty, batch_qty), (expected_qty, [expected_qty]))

	def test_partial_disassemblies_return_the_exact_fractional_total(self):
		wo, rm_item = make_whole_number_work_order(
			"Test Fractional Partial Disassembly",
			{
				"stock_uom": "Kg",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TFPD-.####",
			},
		)
		source = frappe.db.get_value("Stock Entry", {"work_order": wo.name, "purpose": "Manufacture"})

		rm_qty = 0
		for _ in range(3):
			disassembly = frappe.get_doc(
				make_stock_entry(wo.name, "Disassemble", 1, source_stock_entry=source)
			)
			disassembly.save()
			disassembly.submit()
			rm_qty += sum(row.transfer_qty for row in disassembly.items if row.item_code == rm_item)

		self.assertEqual(flt(rm_qty, 6), 4)

	def test_partial_disassemblies_in_a_uom_that_does_not_divide_evenly(self):
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 0)
		wo, rm_item = make_whole_number_work_order(
			"Test Uneven UOM Partial Disassembly",
			{"stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": 8}]},
			rm_row_uom=("Box", 8),
		)
		source = frappe.db.get_value("Stock Entry", {"work_order": wo.name, "purpose": "Manufacture"})

		rm_qty = 0
		for _ in range(3):
			disassembly = frappe.get_doc(
				make_stock_entry(wo.name, "Disassemble", 1, source_stock_entry=source)
			)
			disassembly.save()
			disassembly.submit()
			rm_qty += sum(row.transfer_qty for row in disassembly.items if row.item_code == rm_item)

		self.assertEqual(flt(rm_qty, 6), 4)

	def test_disassembly_rejects_an_edited_conversion_factor(self):
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 0)
		wo, rm_item = make_whole_number_work_order(
			"Test Disassembly Edited Conversion Factor",
			{"stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": 3}]},
			rm_row_uom=("Box", 3),
		)
		source = frappe.db.get_value("Stock Entry", {"work_order": wo.name, "purpose": "Manufacture"})
		disassembly = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", 1, source_stock_entry=source))
		row = next(row for row in disassembly.items if row.item_code == rm_item)

		# one qty unit that posts 1000 Kg instead of the expected 1.33
		qty_unit = 1 / 10 ** frappe.get_precision("Stock Entry Detail", "qty")
		row.qty, row.conversion_factor = qty_unit, 1000 / qty_unit

		self.assertRaises(frappe.ValidationError, disassembly.save)

	def test_disassembly_rejects_one_extra_qty_unit_in_a_large_uom(self):
		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 0)
		qty_precision = frappe.get_precision("Stock Entry Detail", "qty")
		conversion_factor = 10**qty_precision
		wo, rm_item = make_whole_number_work_order(
			"Test Disassembly One Extra Qty Unit",
			{"stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": conversion_factor}]},
			rm_row_uom=("Box", conversion_factor),
		)
		source = frappe.db.get_value("Stock Entry", {"work_order": wo.name, "purpose": "Manufacture"})
		disassembly = frappe.get_doc(make_stock_entry(wo.name, "Disassemble", 3, source_stock_entry=source))
		row = next(row for row in disassembly.items if row.item_code == rm_item)

		# one more qty unit of Box posts 5 Kg instead of the 4 consumed
		row.qty = 5 / conversion_factor

		self.assertRaises(frappe.ValidationError, disassembly.save)

	def test_components_alternate_item_for_bom_based_manufacture_entry(self):
		frappe.db.set_single_value("Manufacturing Settings", "backflush_raw_materials_based_on", "BOM")
		frappe.db.set_single_value("Manufacturing Settings", "validate_components_quantities_per_bom", 1)

		fg_item = "Test FG Item For Component Validation for alternate item"
		source_warehouse = "Stores - _TC"
		raw_materials = ["Test Component Validation RM Item 112", "Test Component Validation RM Item 22"]
		alternate_item = ["Alternate Test Component Validation RM Item 1"]

		make_item(fg_item, {"is_stock_item": 1})
		for item in raw_materials + alternate_item:
			make_item(item, {"is_stock_item": 1, "allow_alternative_item": 1})
			test_stock_entry.make_stock_entry(
				item_code=item,
				target=source_warehouse,
				qty=10,
				basic_rate=100,
			)

		frappe.get_doc(
			{
				"doctype": "Item Alternative",
				"item_code": raw_materials[0],
				"alternative_item_code": alternate_item[0],
				"two_way": 1,
			}
		).insert()

		make_bom(item=fg_item, source_warehouse=source_warehouse, raw_materials=raw_materials)

		wo = make_wo_order_test_record(
			item=fg_item,
			qty=10,
			source_warehouse=source_warehouse,
			allow_alternative_item=1,
		)

		transfer_entry = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		transfer_entry.save()
		transfer_entry.items[0].item_code = alternate_item[0]
		transfer_entry.items[0].original_item = raw_materials[0]
		transfer_entry.submit()

		self.assertEqual(transfer_entry.docstatus, 1)

		manufacture_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		manufacture_entry.save()
		self.assertEqual(manufacture_entry.items[0].item_code, alternate_item[0])
		self.assertEqual(manufacture_entry.items[0].original_item, raw_materials[0])

		manufacture_entry.submit()

		frappe.db.set_single_value("Manufacturing Settings", "validate_components_quantities_per_bom", 0)

	def test_components_qty_for_bom_based_manufacture_entry(self):
		frappe.db.set_single_value("Manufacturing Settings", "backflush_raw_materials_based_on", "BOM")
		frappe.db.set_single_value("Manufacturing Settings", "validate_components_quantities_per_bom", 1)

		fg_item = "Test FG Item For Component Validation"
		source_warehouse = "Stores - _TC"
		raw_materials = ["Test Component Validation RM Item 1", "Test Component Validation RM Item 2"]

		make_item(fg_item, {"is_stock_item": 1})
		for item in raw_materials:
			make_item(item, {"is_stock_item": 1})
			test_stock_entry.make_stock_entry(
				item_code=item,
				target=source_warehouse,
				qty=10,
				basic_rate=100,
			)

		make_bom(item=fg_item, source_warehouse=source_warehouse, raw_materials=raw_materials)

		wo = make_wo_order_test_record(
			item=fg_item,
			qty=10,
			source_warehouse=source_warehouse,
		)

		transfer_entry = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		transfer_entry.save()
		for row in transfer_entry.items:
			row.qty = 5

		self.assertRaises(frappe.ValidationError, transfer_entry.save)

		transfer_entry.reload()
		for row in transfer_entry.items:
			self.assertEqual(row.qty, 10)

		transfer_entry.submit()

		manufacture_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		manufacture_entry.save()
		for row in manufacture_entry.items:
			if not row.s_warehouse:
				continue

			row.qty = 5

		self.assertRaises(frappe.ValidationError, manufacture_entry.save)
		manufacture_entry.reload()
		manufacture_entry.submit()

		frappe.db.set_single_value("Manufacturing Settings", "validate_components_quantities_per_bom", 0)

	def test_components_as_per_bom_for_manufacture_entry(self):
		frappe.db.set_single_value("Manufacturing Settings", "backflush_raw_materials_based_on", "BOM")
		frappe.db.set_single_value("Manufacturing Settings", "validate_components_quantities_per_bom", 1)

		fg_item = "Test FG Item For Component Validation 1"
		source_warehouse = "Stores - _TC"
		raw_materials = ["Test Component Validation RM Item 11", "Test Component Validation RM Item 12"]

		make_item(fg_item, {"is_stock_item": 1})
		for item in raw_materials:
			make_item(item, {"is_stock_item": 1})
			test_stock_entry.make_stock_entry(
				item_code=item,
				target=source_warehouse,
				qty=10,
				basic_rate=100,
			)

		make_bom(item=fg_item, source_warehouse=source_warehouse, raw_materials=raw_materials)

		wo = make_wo_order_test_record(
			item=fg_item,
			qty=10,
			source_warehouse=source_warehouse,
		)

		transfer_entry = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		transfer_entry.save()
		transfer_entry.remove(transfer_entry.items[0])

		self.assertRaises(frappe.ValidationError, transfer_entry.save)

		transfer_entry = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		transfer_entry.save()
		transfer_entry.submit()

		manufacture_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		manufacture_entry.save()

		manufacture_entry.remove(manufacture_entry.items[0])

		self.assertRaises(frappe.ValidationError, manufacture_entry.save)
		manufacture_entry.delete()

		manufacture_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		manufacture_entry.save()
		manufacture_entry.submit()

		frappe.db.set_single_value("Manufacturing Settings", "validate_components_quantities_per_bom", 0)

	def test_wip_skip(self):
		wo = make_wo_order_test_record(
			item="_Test FG Item",
			qty=10,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="Stores - _TC",
		)
		manufacture_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		self.assertEqual(manufacture_entry.items[0].s_warehouse, "Stores - _TC")

		wo = make_wo_order_test_record(
			item="_Test FG Item",
			qty=10,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="Stores - _TC",
			skip_transfer=1,
		)
		manufacture_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		self.assertEqual(manufacture_entry.items[0].s_warehouse, "_Test Warehouse - _TC")

		wo = make_wo_order_test_record(
			item="_Test FG Item",
			qty=10,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="Stores - _TC",
			skip_transfer=1,
			from_wip_warehouse=1,
		)
		manufacture_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		self.assertEqual(manufacture_entry.items[0].s_warehouse, "Stores - _TC")

	def test_serial_no_status_for_stock_entry(self):
		items = {
			"Finished Good Test Item 1": {"is_stock_item": 1},
			"_Test RM Item with Serial No": {
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SN-FCG-NO-.####",
			},
		}
		for item, properties in items.items():
			make_item(item, properties)

		fg_item = "Finished Good Test Item 1"
		rec_se = test_stock_entry.make_stock_entry(
			item_code="_Test RM Item with Serial No", target="_Test Warehouse - _TC", qty=4, basic_rate=100
		)

		if not frappe.db.get_value("BOM", {"item": fg_item, "docstatus": 1}):
			bom = make_bom(
				item=fg_item,
				rate=1000,
				raw_materials=["_Test RM Item with Serial No"],
				do_not_save=True,
			)
			bom.rm_cost_as_per = "Price List"  # non stock item won't have valuation rate
			bom.buying_price_list = "_Test Price List India"
			bom.currency = "INR"
			bom.save()

		wo = make_wo_order_test_record(
			production_item=fg_item, skip_transfer=1, source_warehouse="_Test Warehouse - _TC"
		)

		ste = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 4))
		ste.items[0].use_serial_batch_fields = 1
		ste.items[0].serial_no = "\n".join(
			get_serial_numbers_from_bundle(rec_se.items[0].serial_and_batch_bundle)
		)
		ste.insert()
		ste.submit()

		ste.reload()
		serial_nos = get_serial_nos_from_bundle(ste.items[0].serial_and_batch_bundle)
		for row in serial_nos:
			status = frappe.db.get_value("Serial No", row, "status")
			self.assertEqual(status, "Consumed")

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_stock_reservation_for_serialized_raw_material(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		production_item = "Test Stock Reservation FG 1"
		rm_item = "Test Stock Reservation RM 1"
		source_warehouse = "Stores - _TC"

		make_item(production_item, {"is_stock_item": 1})
		make_item(rm_item, {"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TST-SER-RES-.###"})

		bom = make_bom(
			item=production_item,
			source_warehouse=source_warehouse,
			raw_materials=[rm_item],
			operating_cost_per_bom_quantity=100,
			do_not_submit=True,
		)

		for row in bom.exploded_items:
			make_stock_entry_test_record(
				item_code=row.item_code,
				target=source_warehouse,
				qty=10,
				basic_rate=100,
			)

		wo = make_wo_order_test_record(
			item=production_item,
			qty=10,
			reserve_stock=1,
			source_warehouse=source_warehouse,
		)

		self.assertTrue(frappe.get_all("Stock Reservation Entry", filters={"voucher_no": wo.name}))

		wo1 = make_wo_order_test_record(
			item=production_item,
			qty=10,
			reserve_stock=1,
			source_warehouse=source_warehouse,
		)

		self.assertFalse(frappe.get_all("Stock Reservation Entry", filters={"voucher_no": wo1.name}))

		transfer_entry = frappe.get_doc(make_stock_entry(wo1.name, "Material Transfer for Manufacture", 10))
		transfer_entry.save()

		self.assertRaises(frappe.ValidationError, transfer_entry.submit)

	def test_stock_reservation_moves_from_store_to_wip_on_transfer(self):
		# Spec #7: a Material Transfer for Manufacture (Store -> WIP) for a reserve_stock Work Order
		# must move the reservation from the Store warehouse to the WIP warehouse; cancelling the
		# transfer must move it back.
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 1)
		try:
			store = "Stores - _TC"
			wip = "Work In Progress - _TC"
			fg = make_item("Test SR Move FG", {"is_stock_item": 1}).name
			rm = make_item("Test SR Move RM", {"is_stock_item": 1}).name

			bom = make_bom(item=fg, raw_materials=[rm], source_warehouse=store, do_not_submit=True)
			bom.save()
			bom.submit()
			make_stock_entry_test_record(item_code=rm, target=store, qty=10, basic_rate=100)

			wo = make_wo_order_test_record(
				production_item=fg,
				qty=10,
				bom_no=bom.name,
				reserve_stock=1,
				source_warehouse=store,
				wip_warehouse=wip,
				fg_warehouse=wip,
				do_not_save=True,
			)
			wo.save()
			wo.submit()

			def reserved_in(warehouse):
				return sum(
					flt(r.reserved_qty) - flt(r.transferred_qty) - flt(r.delivered_qty) - flt(r.consumed_qty)
					for r in frappe.get_all(
						"Stock Reservation Entry",
						filters={
							"voucher_no": wo.name,
							"item_code": rm,
							"warehouse": warehouse,
							"docstatus": 1,
						},
						fields=["reserved_qty", "transferred_qty", "delivered_qty", "consumed_qty"],
					)
				)

			self.assertEqual(reserved_in(store), 10, "RM should be reserved in Store after WO submit")
			self.assertEqual(reserved_in(wip), 0)

			# Transfer Store -> WIP.
			se = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
			se.submit()

			self.assertEqual(reserved_in(store), 0, "Store reservation should be freed after transfer")
			self.assertEqual(reserved_in(wip), 10, "Reservation should move to WIP after transfer")

			# Cancel the transfer -> reservation returns to Store.
			se.cancel()
			self.assertEqual(reserved_in(store), 10, "Cancelling transfer must restore Store reservation")
			self.assertEqual(reserved_in(wip), 0)
		finally:
			frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 0)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1, "allow_negative_stock": 0},
	)
	def test_staged_transfers_do_not_bring_back_the_store_reservation(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		store, wip = "Stores - _TC", "Work In Progress - _TC"
		fg = make_item(properties={"is_stock_item": 1}).name
		rm = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg, raw_materials=[rm], source_warehouse=store)
		make_stock_entry_test_record(item_code=rm, target=store, qty=6, basic_rate=100)
		wo = make_wo_order_test_record(
			production_item=fg,
			qty=10,
			bom_no=bom.name,
			reserve_stock=1,
			source_warehouse=store,
			wip_warehouse=wip,
			fg_warehouse=wip,
		)
		make_stock_entry_test_record(item_code=rm, target=store, qty=14, basic_rate=100)

		for qty in (4, 6):
			frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", qty)).submit()

		self.assertEqual(
			frappe.get_all(
				"Stock Reservation Entry",
				filters={"voucher_no": wo.name, "warehouse": store, "docstatus": 1},
				pluck="transferred_qty",
			),
			[6],
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1, "allow_negative_stock": 0},
	)
	def test_partial_finish_in_one_warehouse_keeps_pending_material_reserved(self):
		for required_qty, stock_qty in ((960, 895.51), (3140, 1435.08), (960, 960)):
			with self.subTest(required_qty=required_qty, stock_qty=stock_qty):
				wo, rm_item = make_one_warehouse_work_order(5000, required_qty, stock_qty)
				frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 5000)).submit()
				self.assertAlmostEqual(get_open_reserved_qty(wo, rm_item), required_qty, 2)

				manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3178))
				manufacture.submit()
				self.assertAlmostEqual(get_open_reserved_qty(wo, rm_item), required_qty * 1822 / 5000, 2)

				manufacture.cancel()
				self.assertAlmostEqual(get_open_reserved_qty(wo, rm_item), required_qty, 2)

				frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3178)).submit()
				frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1822)).submit()
				self.assertEqual(get_open_reserved_qty(wo, rm_item), 0)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1, "allow_negative_stock": 0},
	)
	def test_wrongly_released_transfer_reservation_is_corrected_on_next_entry(self):
		wo, rm_item = make_one_warehouse_work_order(5000, 960, 895.51)
		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 5000))
		transfer.submit()
		reservation = frappe.get_doc("Stock Reservation Entry", {"from_voucher_no": transfer.name})
		reservation.db_set("transferred_qty", 64.49)

		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3178)).submit()

		reservation.reload()
		self.assertEqual(reservation.transferred_qty, 0)
		self.assertAlmostEqual(get_open_reserved_qty(wo, rm_item), 349.824, 2)
		self.assertAlmostEqual(get_bin(rm_item, wo.wip_warehouse).reserved_stock, 349.824, 2)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1, "allow_negative_stock": 0},
	)
	def test_released_transfer_reservation_leaves_stock_reserved_by_another_work_order(self):
		for other_qty, sent_qty in ((4, 0), (2, 0), (4, 2)):
			with self.subTest(other_qty=other_qty, sent_qty=sent_qty):
				wo, rm_item = make_one_warehouse_work_order(10, 10, 6, received_qty=4)
				transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
				transfer.submit()
				reservation = frappe.get_doc("Stock Reservation Entry", {"from_voucher_no": transfer.name})
				reservation.db_set("transferred_qty", 4)
				reservation.update_reserved_stock_in_bin()
				other = make_review_work_order(
					wo.production_item, wo.bom_no, other_qty, reserve_stock=1, wip_warehouse=wo.wip_warehouse
				)

				sent = {(rm_item, wo.wip_warehouse): sent_qty} if sent_qty else {}
				with patch.object(
					WorkOrderStockReservation, "_subcontract_transferred_qty_by_item", side_effect=sent.copy
				):
					frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1)).submit()

				reservation.reload()
				self.assertEqual(reservation.transferred_qty, other_qty)
				self.assertEqual(reservation.consumed_qty, 1)
				self.assertEqual(get_open_reserved_qty(other, rm_item), other_qty)
				self.assertEqual(get_bin(rm_item, wo.wip_warehouse).reserved_stock, 9)
				with self.assertRaises(NegativeStockError):
					frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 9)).submit()

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1, "allow_negative_stock": 0},
	)
	def test_material_sent_to_subcontractor_stays_released_on_next_entry(self):
		wo, rm_item = make_one_warehouse_work_order(10, 10, 6)
		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		transfer.submit()
		reservation = frappe.get_doc("Stock Reservation Entry", {"from_voucher_no": transfer.name})
		reservation.db_set("transferred_qty", 4)

		with patch.object(
			WorkOrderStockReservation,
			"_subcontract_transferred_qty_by_item",
			return_value={(rm_item, wo.wip_warehouse): 4},
		):
			frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5)).submit()

		reservation.reload()
		self.assertEqual(reservation.transferred_qty, 4)
		self.assertEqual(reservation.consumed_qty, 5)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1, "allow_negative_stock": 0},
	)
	def test_staged_transfers_in_one_warehouse_keep_transferred_material_reserved(self):
		wo, rm_item = make_one_warehouse_work_order(10, 10, 6)
		transfers = []
		for qty in (4, 6):
			transfers.append(
				frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", qty))
			)
			transfers[-1].submit()

		self.assertEqual(get_open_reserved_qty(wo, rm_item), 10)

		transfers[1].cancel()
		self.assertEqual(get_open_reserved_qty(wo, rm_item), 6)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1, "allow_negative_stock": 0},
	)
	def test_sub_assembly_reserved_in_one_warehouse_follows_transfer_and_consumption(self):
		wo, sub_assembly = make_work_order_with_reserved_sub_assembly()
		self.assertEqual(get_open_reserved_qty(wo, sub_assembly), 10)

		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10)).submit()
		self.assertEqual(get_open_reserved_qty(wo, sub_assembly), 10)

		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 6)).submit()
		self.assertEqual(get_open_reserved_qty(wo, sub_assembly), 4)

		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 4)).submit()
		self.assertEqual(get_open_reserved_qty(wo, sub_assembly), 0)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_manufacturing_user_can_submit_a_work_order_that_reserves_stock(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		fg = make_item(properties={"is_stock_item": 1}).name
		rm = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg, raw_materials=[rm], source_warehouse="Stores - _TC")
		make_stock_entry_test_record(item_code=rm, target="Stores - _TC", qty=10, basic_rate=100)
		user = make_fenced_user("test-wo-reserve-stock@example.com", ["Manufacturing User"])

		with as_user(user):
			work_order = make_wo_order_test_record(
				production_item=fg, bom_no=bom.name, qty=5, reserve_stock=1, source_warehouse="Stores - _TC"
			)

		self.assertTrue(
			frappe.db.exists("Stock Reservation Entry", {"voucher_no": work_order.name, "docstatus": 1})
		)

		with as_user(user):
			frappe.get_doc("Work Order", work_order.name).cancel()

		self.assertFalse(
			frappe.db.exists("Stock Reservation Entry", {"voucher_no": work_order.name, "docstatus": 1})
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 0, "allow_negative_stock": 0},
	)
	def test_work_order_reservation_respects_allow_partial_reservation(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		fg = make_item(properties={"is_stock_item": 1}).name
		rm = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg, raw_materials=[rm], source_warehouse="Stores - _TC")
		make_stock_entry_test_record(item_code=rm, target="Stores - _TC", qty=6, basic_rate=100)

		work_order = make_wo_order_test_record(
			production_item=fg, bom_no=bom.name, qty=10, reserve_stock=1, source_warehouse="Stores - _TC"
		)

		self.assertFalse(
			frappe.db.exists("Stock Reservation Entry", {"voucher_no": work_order.name, "docstatus": 1})
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_pick_list_can_pick_stock_reserved_for_its_own_work_order(self):
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		fg = make_item(properties={"is_stock_item": 1}).name
		rm = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg, raw_materials=[rm], source_warehouse="Stores - _TC")
		make_stock_entry_test_record(item_code=rm, target="Stores - _TC", qty=5, basic_rate=100)

		work_order = make_wo_order_test_record(
			production_item=fg, bom_no=bom.name, qty=5, reserve_stock=1, source_warehouse="Stores - _TC"
		)
		self.assertTrue(
			frappe.db.exists("Stock Reservation Entry", {"voucher_no": work_order.name, "docstatus": 1})
		)

		pick_list = create_pick_list(work_order.name, for_qty=5)
		self.assertEqual([(row.item_code, row.qty) for row in pick_list.locations], [(rm, 5)])

		pick_list.pick_manually = 1
		pick_list.save()
		pick_list.submit()

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_stock_picked_for_reserved_work_order_is_not_held_twice(self):
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		fg = make_item(properties={"is_stock_item": 1}).name
		rm = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg, raw_materials=[rm], source_warehouse="Stores - _TC")
		make_stock_entry_test_record(item_code=rm, target="Stores - _TC", qty=15, basic_rate=100)

		reserved_work_order = make_wo_order_test_record(
			production_item=fg, bom_no=bom.name, qty=10, reserve_stock=1, source_warehouse="Stores - _TC"
		)
		create_pick_list(reserved_work_order.name, for_qty=10).save()

		work_order = make_wo_order_test_record(
			production_item=fg, bom_no=bom.name, qty=5, source_warehouse="Stores - _TC"
		)
		pick_list = create_pick_list(work_order.name, for_qty=5)
		self.assertEqual([(row.item_code, row.qty) for row in pick_list.locations], [(rm, 5)])

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_pick_list_can_pick_fractional_stock_left_after_reservation(self):
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		fg = make_item(properties={"is_stock_item": 1}).name
		rm = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		bom = make_bom(item=fg, raw_materials=[rm], rm_qty=0.1, source_warehouse="Stores - _TC")
		make_stock_entry_test_record(item_code=rm, target="Stores - _TC", qty=0.3, basic_rate=100)

		reserved_work_order = make_wo_order_test_record(
			production_item=fg, bom_no=bom.name, qty=2, reserve_stock=1, source_warehouse="Stores - _TC"
		)
		create_pick_list(reserved_work_order.name, for_qty=1).save()

		work_order = make_wo_order_test_record(
			production_item=fg, bom_no=bom.name, qty=1, source_warehouse="Stores - _TC"
		)
		pick_list = create_pick_list(work_order.name, for_qty=1)
		self.assertEqual([(row.item_code, row.qty) for row in pick_list.locations], [(rm, 0.1)])

		pick_list.pick_manually = 1
		pick_list.save()
		pick_list.submit()

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"enable_stock_reservation": 1,
			"allow_negative_stock": 0,
			"auto_reserve_serial_and_batch": 1,
			"enable_serial_and_batch_no_for_item": 1,
		},
	)
	def test_work_order_serial_reservation_cannot_take_serials_reserved_elsewhere(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		fg = make_item(properties={"is_stock_item": 1}).name
		rm = make_item(properties={"is_stock_item": 1, "has_serial_no": 1}).name
		bom = make_bom(item=fg, raw_materials=[rm], source_warehouse="Stores - _TC")
		make_stock_entry_test_record(
			item_code=rm,
			target="Stores - _TC",
			qty=4,
			basic_rate=100,
			serial_no="\n".join(f"{rm}-{i}" for i in range(4)),
			use_serial_batch_fields=1,
		)
		sales_order = make_sales_order(item_code=rm, warehouse="Stores - _TC", qty=2)
		sales_order.create_stock_reservation_entries(notify=False)
		work_order = make_wo_order_test_record(
			production_item=fg, bom_no=bom.name, qty=2, reserve_stock=1, source_warehouse="Stores - _TC"
		)

		order_reservation = frappe.get_last_doc("Stock Reservation Entry", {"voucher_no": sales_order.name})
		work_order_reservation = frappe.get_last_doc(
			"Stock Reservation Entry", {"voucher_no": work_order.name}
		)
		work_order_reservation.set(
			"sb_entries",
			[
				{"serial_no": entry.serial_no, "qty": 1, "warehouse": "Stores - _TC"}
				for entry in order_reservation.sb_entries
			],
		)
		self.assertRaises(frappe.ValidationError, work_order_reservation.save)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"enable_stock_reservation": 1,
			"allow_negative_stock": 0,
			"auto_reserve_serial_and_batch": 0,
			"enable_serial_and_batch_no_for_item": 1,
		},
	)
	def test_work_order_reserves_serial_items_by_qty_without_auto_selection(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		fg = make_item(properties={"is_stock_item": 1}).name
		rm = make_item(properties={"is_stock_item": 1, "has_serial_no": 1}).name
		bom = make_bom(item=fg, raw_materials=[rm], source_warehouse="Stores - _TC")
		make_stock_entry_test_record(
			item_code=rm,
			target="Stores - _TC",
			qty=2,
			basic_rate=100,
			serial_no="\n".join(f"{rm}-{i}" for i in range(2)),
			use_serial_batch_fields=1,
		)
		work_order = make_wo_order_test_record(
			production_item=fg, bom_no=bom.name, qty=2, reserve_stock=1, source_warehouse="Stores - _TC"
		)

		self.assertEqual(
			frappe.db.get_value("Stock Reservation Entry", {"voucher_no": work_order.name}, "reserved_qty"), 2
		)

	def test_sales_order_linked_work_order_reserves_finished_good(self):
		# Spec #8: when a Work Order is linked to a Sales Order, manufacturing the finished good must
		# reserve it against that Sales Order; cancelling the manufacture must release the reservation.
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 1)
		try:
			warehouse = "_Test Warehouse - _TC"
			wip = "_Test Warehouse 1 - _TC"
			fg = make_item("Test SR SO-WO FG", {"is_stock_item": 1}).name
			rm = make_item("Test SR SO-WO RM", {"is_stock_item": 1}).name

			bom = make_bom(item=fg, raw_materials=[rm], source_warehouse=warehouse, do_not_submit=True)
			bom.save()
			bom.submit()
			make_stock_entry_test_record(item_code=rm, target=warehouse, qty=10, basic_rate=100)

			# The finished good is reserved in the Sales Order item's warehouse, so the WO must produce
			# the FG into that same warehouse.
			so = make_sales_order(item_code=fg, warehouse=warehouse, qty=10, rate=500)

			wo = make_wo_order_test_record(
				production_item=fg,
				qty=10,
				bom_no=bom.name,
				sales_order=so.name,
				reserve_stock=1,
				source_warehouse=warehouse,
				wip_warehouse=wip,
				fg_warehouse=warehouse,
				do_not_save=True,
			)
			wo.save()
			wo.submit()

			# Transfer the raw material to WIP, then manufacture the finished good.
			transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
			transfer.submit()
			manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
			manufacture.submit()

			def so_fg_reserved():
				return sum(
					flt(r.reserved_qty)
					for r in frappe.get_all(
						"Stock Reservation Entry",
						filters={
							"voucher_type": "Sales Order",
							"voucher_no": so.name,
							"item_code": fg,
							"docstatus": 1,
						},
						fields=["reserved_qty"],
					)
				)

			self.assertEqual(so_fg_reserved(), 10, "Finished good should be reserved against the Sales Order")

			# Cancelling the manufacture releases the finished-good reservation.
			manufacture.cancel()
			self.assertEqual(so_fg_reserved(), 0, "Cancelling manufacture must release the SO reservation")
		finally:
			frappe.db.set_single_value("Stock Settings", "enable_stock_reservation", 0)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_bundle_item_work_order_reserves_finished_good_against_packed_item(self):
		fg_item = make_bundle_fg_items(1, rm_qty=10)[0]
		so = make_bundle_sales_order([fg_item], qty=10)
		wo = make_wo_order_test_record(
			production_item=fg_item,
			qty=10,
			sales_order=so.name,
			reserve_stock=1,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="_Test Warehouse 1 - _TC",
			fg_warehouse="_Test Warehouse - _TC",
		)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10)).submit()
		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		manufacture.submit()

		self.assertEqual(
			get_sales_order_reservations(so.name), [(so.packed_items[0].name, "_Test Warehouse - _TC", 10)]
		)

		manufacture.cancel()
		self.assertEqual(get_sales_order_reservations(so.name), [])

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_sales_order_work_order_rejects_other_target_warehouse(self):
		fg_item, second_fg_item = make_bundle_fg_items(2)
		bundle_so = make_bundle_sales_order([fg_item], qty=10)
		so = make_sales_order(item_code=second_fg_item, warehouse="_Test Warehouse - _TC", qty=10)

		for sales_order, item_code in ((bundle_so, fg_item), (so, second_fg_item)):
			work_order = make_wo_order_test_record(
				production_item=item_code,
				qty=10,
				sales_order=sales_order.name,
				reserve_stock=1,
				fg_warehouse="_Test Warehouse 2 - _TC",
				do_not_save=True,
			)
			self.assertRaisesRegex(frappe.ValidationError, "is not allowed for Sales Order", work_order.save)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_bundle_item_work_order_reserves_only_unreserved_qty(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		fg_item = make_bundle_fg_items(1, rm_qty=10)[0]
		test_stock_entry.make_stock_entry(
			item_code=fg_item, target="_Test Warehouse - _TC", qty=4, basic_rate=100
		)
		so = make_bundle_sales_order([fg_item], qty=10)
		so.create_stock_reservation_entries(
			items_details=[
				{
					"sales_order_item": so.packed_items[0].name,
					"item_code": fg_item,
					"warehouse": "_Test Warehouse - _TC",
					"qty_to_reserve": 4,
				}
			],
			notify=False,
		)

		wo = make_wo_order_test_record(
			production_item=fg_item,
			qty=10,
			sales_order=so.name,
			reserve_stock=1,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="_Test Warehouse 1 - _TC",
			fg_warehouse="_Test Warehouse - _TC",
		)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10)).submit()
		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		manufacture.submit()

		self.assertEqual(
			frappe.db.get_value(
				"Stock Reservation Entry",
				{"from_voucher_no": manufacture.name, "docstatus": 1},
				"reserved_qty",
			),
			6,
		)

		make_delivery_note(so.name).submit()
		delivered_qty = frappe.get_all(
			"Stock Reservation Entry", {"voucher_no": so.name, "docstatus": 1}, pluck="delivered_qty"
		)
		self.assertEqual(sum(delivered_qty), 10)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_sales_order_work_orders_reserve_against_their_own_row(self):
		from erpnext.selling.doctype.sales_order.mapper import make_work_orders
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

		fg_item = make_bundle_fg_items(1, rm_qty=10)[0]
		so = make_bundle_sales_order([fg_item], qty=5, fg_item_qty=5)
		items = frappe.as_json({"items": get_work_order_items(so.name)})
		manufacture_work_orders(reversed(make_work_orders(items, so.name, so.company)))

		self.assertCountEqual(
			get_sales_order_reservations(so.name),
			[
				(so.items[0].name, "_Test Warehouse - _TC", 5),
				(so.packed_items[0].name, "_Test Warehouse - _TC", 5),
			],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_production_plan_work_orders_reserve_against_their_own_row(self):
		fg_item = make_bundle_fg_items(1, rm_qty=10)[0]
		so = make_bundle_sales_order([fg_item], qty=5, fg_item_qty=5)
		plan = create_production_plan(
			get_items_from="Sales Order", sales_order=so, skip_getting_mr_items=True
		)
		plan.make_work_order()
		manufacture_work_orders(frappe.get_all("Work Order", {"production_plan": plan.name}, pluck="name"))

		self.assertCountEqual(
			get_sales_order_reservations(so.name),
			[
				(so.items[0].name, "_Test Warehouse - _TC", 5),
				(so.packed_items[0].name, "_Test Warehouse - _TC", 5),
			],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_production_plan_work_order_reserves_against_its_own_occurrence_of_a_component(self):
		fg_item = make_bundle_fg_items(1, rm_qty=4)[0]
		bundle_item = make_item(properties={"is_stock_item": 0}).name
		bundle = frappe.get_doc(
			{
				"doctype": "Product Bundle",
				"new_item_code": bundle_item,
				"items": [{"item_code": fg_item, "qty": 3}, {"item_code": fg_item, "qty": 1}],
			}
		)
		bundle.insert()
		bundle.submit()
		so = make_sales_order(item_code=bundle_item, qty=1, rate=500, warehouse="_Test Warehouse - _TC")
		plan = create_production_plan(
			get_items_from="Sales Order", sales_order=so, skip_getting_mr_items=True
		)
		plan.make_work_order()
		work_order = frappe.get_value("Work Order", {"production_plan": plan.name, "qty": 1})
		manufacture_work_orders([work_order])

		self.assertEqual(
			get_sales_order_reservations(so.name), [(so.packed_items[1].name, "_Test Warehouse - _TC", 1)]
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_bundle_items_use_their_own_packed_item_warehouse(self):
		from erpnext.selling.doctype.sales_order.mapper import make_work_orders
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

		fg_item, second_fg_item = make_bundle_fg_items(2, rm_qty=15)
		so = make_bundle_sales_order(
			[fg_item, second_fg_item],
			qty=5,
			fg_item_qty=5,
			packed_item_warehouses={fg_item: "_Test Warehouse 2 - _TC"},
		)
		packed_items = {row.item_code: row.name for row in so.packed_items}

		for item_code, sales_order_item, fg_warehouse in (
			(fg_item, so.items[0].name, "_Test Warehouse 2 - _TC"),
			(fg_item, packed_items[fg_item], "_Test Warehouse - _TC"),
			(second_fg_item, packed_items[second_fg_item], "_Test Warehouse 2 - _TC"),
			(fg_item, so.items[1].name, "_Test Warehouse - _TC"),
			(second_fg_item, so.items[1].name, "_Test Warehouse 2 - _TC"),
		):
			work_order = make_wo_order_test_record(
				production_item=item_code,
				qty=1,
				sales_order=so.name,
				reserve_stock=1,
				fg_warehouse=fg_warehouse,
				do_not_save=True,
			)
			work_order.sales_order_item = sales_order_item
			self.assertRaisesRegex(frappe.ValidationError, "is not allowed for Sales Order", work_order.save)

		items = frappe.as_json({"items": get_work_order_items(so.name)})
		manufacture_work_orders(make_work_orders(items, so.name, so.company))

		self.assertCountEqual(
			get_sales_order_reservations(so.name),
			[
				(so.items[0].name, "_Test Warehouse - _TC", 5),
				(packed_items[fg_item], "_Test Warehouse 2 - _TC", 5),
				(packed_items[second_fg_item], "_Test Warehouse - _TC", 5),
			],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_service_bundle_of_manufactured_items_reserves_every_row(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note, make_work_orders
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

		fg_item, first_component, second_component = make_bundle_fg_items(3, rm_qty=14)
		service_item = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(service_item, [first_component, second_component], qty=2)
		so = make_sales_order(
			item_list=[
				{"item_code": fg_item, "qty": 4, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
				{"item_code": service_item, "qty": 2, "rate": 500, "warehouse": "_Test Warehouse - _TC"},
			]
		)
		packed_items = {row.item_code: row.name for row in so.packed_items}

		items = frappe.as_json({"items": get_work_order_items(so.name)})
		manufacture_work_orders(make_work_orders(items, so.name, so.company))

		self.assertCountEqual(
			get_sales_order_reservations(so.name),
			[
				(so.items[0].name, "_Test Warehouse - _TC", 4),
				(packed_items[first_component], "_Test Warehouse - _TC", 4),
				(packed_items[second_component], "_Test Warehouse - _TC", 4),
			],
		)

		make_delivery_note(so.name).submit()
		delivered_qty = frappe.get_all(
			"Stock Reservation Entry", {"voucher_no": so.name, "docstatus": 1}, pluck="delivered_qty"
		)
		self.assertEqual(sum(delivered_qty), 12)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_production_plan_work_orders_reserve_in_their_own_row_warehouse(self):
		fg_item = make_bundle_fg_items(1, rm_qty=10)[0]
		so = make_bundle_sales_order(
			[fg_item], qty=5, fg_item_qty=5, packed_item_warehouses={fg_item: "_Test Warehouse 2 - _TC"}
		)
		plan = create_production_plan(
			get_items_from="Sales Order", sales_order=so, skip_getting_mr_items=True
		)
		plan.make_work_order()
		manufacture_work_orders(frappe.get_all("Work Order", {"production_plan": plan.name}, pluck="name"))

		self.assertCountEqual(
			get_sales_order_reservations(so.name),
			[
				(so.items[0].name, "_Test Warehouse - _TC", 5),
				(so.packed_items[0].name, "_Test Warehouse 2 - _TC", 5),
			],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_work_order_without_sales_order_item_reserves_across_rows(self):
		fg_item = make_bundle_fg_items(1, rm_qty=6)[0]
		so = make_bundle_sales_order([fg_item], qty=5, fg_item_qty=5)
		wo = make_wo_order_test_record(
			production_item=fg_item,
			qty=6,
			sales_order=so.name,
			reserve_stock=1,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="_Test Warehouse 1 - _TC",
			fg_warehouse="_Test Warehouse - _TC",
		)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 6)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 6)).submit()

		self.assertCountEqual(
			get_sales_order_reservations(so.name),
			[
				(so.items[0].name, "_Test Warehouse - _TC", 5),
				(so.packed_items[0].name, "_Test Warehouse - _TC", 1),
			],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_manufacture_row_split_across_rows_reserves_each_serial_no_once(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=4, basic_rate=100
		)
		fg_item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SR-SPLIT-.#####"}
		).name
		make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		so = make_bundle_sales_order([fg_item], qty=2, fg_item_qty=2)
		wo = make_wo_order_test_record(
			production_item=fg_item,
			qty=4,
			sales_order=so.name,
			reserve_stock=1,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="_Test Warehouse 1 - _TC",
			fg_warehouse="_Test Warehouse - _TC",
		)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 4)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 4)).submit()

		reservations = frappe.get_all(
			"Stock Reservation Entry",
			filters={"voucher_no": so.name, "docstatus": 1},
			fields=["name", "voucher_detail_no", "reserved_qty", "reservation_based_on"],
		)
		self.assertEqual(
			sorted((row.voucher_detail_no, row.reservation_based_on) for row in reservations),
			sorted([(so.items[0].name, "Serial and Batch"), (so.packed_items[0].name, "Serial and Batch")]),
		)

		serial_nos = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": ("in", [row.name for row in reservations])},
			pluck="serial_no",
		)
		self.assertEqual(len(serial_nos), 4)
		self.assertEqual(len(set(serial_nos)), 4)

		make_delivery_note(so.name).submit()
		delivered_qty = frappe.get_all(
			"Stock Reservation Entry", {"voucher_no": so.name, "docstatus": 1}, pluck="delivered_qty"
		)
		self.assertEqual(sum(delivered_qty), 4)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_manufacture_after_partial_delivery_reserves_the_rest(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		fg_item, second_fg_item = make_bundle_fg_items(2, rm_qty=12)
		bundle_so = make_bundle_sales_order([fg_item], qty=10)
		so = make_sales_order(item_code=second_fg_item, warehouse="_Test Warehouse - _TC", qty=10)

		for sales_order, item_code, row in (
			(bundle_so, fg_item, bundle_so.packed_items[0].name),
			(so, second_fg_item, so.items[0].name),
		):
			test_stock_entry.make_stock_entry(
				item_code=item_code, target="_Test Warehouse - _TC", qty=4, basic_rate=100
			)
			delivery_note = make_delivery_note(sales_order.name)
			delivery_note.items[0].qty = 4
			delivery_note.submit()

			wo = make_wo_order_test_record(
				production_item=item_code,
				qty=6,
				sales_order=sales_order.name,
				reserve_stock=1,
				source_warehouse="_Test Warehouse - _TC",
				wip_warehouse="_Test Warehouse 1 - _TC",
				fg_warehouse="_Test Warehouse - _TC",
			)
			frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 6)).submit()
			frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 6)).submit()

			self.assertEqual(
				get_sales_order_reservations(sales_order.name), [(row, "_Test Warehouse - _TC", 6)]
			)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_work_order_does_not_reserve_against_a_closed_bundle_row(self):
		from erpnext.controllers.item_close import update_closed_status
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

		fg_item = make_bundle_fg_items(1, rm_qty=5)[0]
		bundle_item = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle_item, [fg_item])
		so = make_sales_order(
			item_list=[
				{"item_code": bundle_item, "qty": 5, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
				{"item_code": bundle_item, "qty": 5, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
			]
		)
		update_closed_status("Sales Order", so.name, [so.items[0].name], 1)
		open_row = next(row.name for row in so.packed_items if row.parent_detail_docname == so.items[1].name)

		wo = make_wo_order_test_record(
			production_item=fg_item,
			qty=5,
			sales_order=so.name,
			reserve_stock=1,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="_Test Warehouse 1 - _TC",
			fg_warehouse="_Test Warehouse - _TC",
		)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 5)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5)).submit()

		self.assertEqual(get_sales_order_reservations(so.name), [(open_row, "_Test Warehouse - _TC", 5)])

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_work_order_for_a_closed_row_still_checks_the_target_warehouse(self):
		from erpnext.controllers.item_close import update_closed_status

		fg_item = make_bundle_fg_items(1)[0]
		so = make_sales_order(
			item_list=[
				{"item_code": fg_item, "qty": 10, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
				{"item_code": fg_item, "qty": 10, "rate": 100, "warehouse": "_Test Warehouse 1 - _TC"},
			]
		)
		work_order = make_wo_order_test_record(
			production_item=fg_item,
			qty=10,
			sales_order=so.name,
			reserve_stock=1,
			fg_warehouse="_Test Warehouse 2 - _TC",
			do_not_save=True,
		)
		work_order.sales_order_item = so.items[0].name
		update_closed_status("Sales Order", so.name, [so.items[0].name], 1)

		self.assertRaisesRegex(frappe.ValidationError, "is not allowed for Sales Order", work_order.save)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_work_order_without_a_sales_order_row_checks_only_open_row_warehouses(self):
		from erpnext.controllers.item_close import update_closed_status

		fg_item = make_bundle_fg_items(1)[0]
		so = make_sales_order(
			item_list=[
				{"item_code": fg_item, "qty": 10, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
				{"item_code": fg_item, "qty": 10, "rate": 100, "warehouse": "_Test Warehouse 1 - _TC"},
			]
		)
		update_closed_status("Sales Order", so.name, [so.items[0].name], 1)
		work_order = make_wo_order_test_record(
			production_item=fg_item,
			qty=10,
			sales_order=so.name,
			reserve_stock=1,
			fg_warehouse="_Test Warehouse - _TC",
			do_not_save=True,
		)

		self.assertRaisesRegex(frappe.ValidationError, "is not allowed for Sales Order", work_order.save)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_work_order_does_not_reserve_for_a_closed_sales_order(self):
		fg_item = make_bundle_fg_items(1, rm_qty=5)[0]
		so = make_bundle_sales_order([fg_item], qty=5)
		wo = make_wo_order_test_record(
			production_item=fg_item,
			qty=5,
			sales_order=so.name,
			reserve_stock=1,
			source_warehouse="_Test Warehouse - _TC",
			wip_warehouse="_Test Warehouse 1 - _TC",
			fg_warehouse="_Test Warehouse - _TC",
		)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 5)).submit()
		so.reload()
		so.update_status("Closed")
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5)).submit()

		self.assertEqual(get_sales_order_reservations(so.name), [])

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_send_to_subcontractor_can_consume_work_order_reserved_stock(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry
		from erpnext.manufacturing.doctype.job_card.mapper import make_subcontracting_po
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		company = "_Test Company"
		warehouse = "Stores - _TC"
		supplier_warehouse = create_warehouse("Test S2S Supplier WH", company=company)

		fabric = make_item("Test S2S Fabric", {"is_stock_item": 1}).name
		stitched = make_item("Test S2S Stitched Shirt", {"is_stock_item": 1}).name
		tshirt = make_item("Test S2S T-Shirt", {"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		service_item = make_item("Test S2S Ironing Service", {"is_stock_item": 0}).name

		# Semi-FG BOM: Stitched Shirt from Fabric.
		sfg_bom = frappe.new_doc("BOM")
		sfg_bom.company = company
		sfg_bom.item = stitched
		sfg_bom.quantity = 1
		sfg_bom.append("items", {"item_code": fabric, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		# Subcontracting BOM: how to make the final T-Shirt at the supplier (consuming Stitched Shirt).
		tshirt_from_stitched = frappe.new_doc("BOM")
		tshirt_from_stitched.company = company
		tshirt_from_stitched.item = tshirt
		tshirt_from_stitched.quantity = 1
		tshirt_from_stitched.append("items", {"item_code": stitched, "qty": 1})
		tshirt_from_stitched.insert()
		tshirt_from_stitched.submit()

		if not frappe.db.exists("Subcontracting BOM", {"finished_good": tshirt}):
			frappe.get_doc(
				{
					"doctype": "Subcontracting BOM",
					"finished_good": tshirt,
					"finished_good_qty": 1,
					"service_item": service_item,
					"service_item_qty": 1,
					"finished_good_bom": tshirt_from_stitched.name,
					"is_active": 1,
				}
			).insert()

		if not frappe.db.exists("Workstation", "Test S2S Workstation"):
			make_workstation(workstation="Test S2S Workstation", production_capacity=1)
		for op in ("Test S2S Stitching", "Test S2S Ironing"):
			if not frappe.db.exists("Operation", op):
				make_operation(operation=op, workstation="Test S2S Workstation")

		# Final BOM for T-Shirt: internal Stitching op (produces Stitched Shirt) + subcontracted Ironing.
		fg_bom = frappe.new_doc("BOM")
		fg_bom.company = company
		fg_bom.item = tshirt
		fg_bom.quantity = 1
		fg_bom.with_operations = 1
		fg_bom.track_semi_finished_goods = 1
		fg_bom.append("items", {"item_code": fabric, "qty": 1})
		fg_bom.append(
			"operations",
			{
				"operation": "Test S2S Stitching",
				"workstation": "Test S2S Workstation",
				"finished_good": stitched,
				"finished_good_qty": 1,
				"bom_no": sfg_bom.name,
				"time_in_mins": 60,
				"sequence_id": 1,
			},
		)
		fg_bom.append(
			"operations",
			{
				"operation": "Test S2S Ironing",
				"workstation": "Test S2S Workstation",
				"finished_good": tshirt,
				"finished_good_qty": 1,
				"is_final_finished_good": 1,
				"is_subcontracted": 1,
				"bom_no": tshirt_from_stitched.name,
				"time_in_mins": 60,
				"sequence_id": 2,
			},
		)
		fg_bom.append("items", {"item_code": stitched, "qty": 1, "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		make_stock_entry_test_record(item_code=fabric, target=warehouse, qty=10, basic_rate=100)

		wo = make_wo_order_test_record(
			production_item=tshirt,
			qty=10,
			bom_no=fg_bom.name,
			reserve_stock=1,
			skip_transfer=1,
			source_warehouse=warehouse,
			wip_warehouse=warehouse,
			fg_warehouse=warehouse,
			do_not_save=True,
		)
		wo.operations[0].time_in_mins = 60
		wo.operations[1].time_in_mins = 60
		wo.save()
		wo.submit()

		# The Work Order makes the Stitched Shirt itself, so it is no demand on the warehouse.
		self.assertEqual(get_reserved_qty_for_production(stitched, warehouse), 0)

		# Complete the internal Stitching job card -> Stitched Shirt is produced into WIP and reserved.
		stitching_jc = frappe.get_doc(
			"Job Card",
			frappe.db.get_value("Job Card", {"work_order": wo.name, "operation": "Test S2S Stitching"}),
		)
		stitching_jc.append(
			"time_logs",
			{
				"from_time": "2024-01-01 08:00:00",
				"to_time": "2024-01-01 09:00:00",
				"completed_qty": stitching_jc.for_quantity,
			},
		)
		stitching_jc.submit()

		manufacturing_entry = frappe.get_doc(stitching_jc.make_stock_entry_for_semi_fg_item())
		manufacturing_entry.submit()

		# Producing the Stitched Shirt does not consume it.
		wo.reload()
		stitched_row = next(row for row in wo.required_items if row.item_code == stitched)
		self.assertEqual(stitched_row.consumed_qty, 0)

		sre_name = frappe.db.get_value(
			"Stock Reservation Entry",
			{"voucher_no": wo.name, "item_code": stitched, "warehouse": warehouse, "docstatus": 1},
		)
		self.assertTrue(sre_name, "Work Order should have reserved the semi-finished good")

		# Subcontract the Ironing operation: Job Card -> Subcontracting PO -> Subcontracting Order.
		ironing_jc = frappe.db.get_value("Job Card", {"work_order": wo.name, "operation": "Test S2S Ironing"})
		po = frappe.get_doc(make_subcontracting_po(ironing_jc))
		po.supplier = "_Test Supplier"
		po.supplier_warehouse = supplier_warehouse
		po.schedule_date = nowdate()
		for item in po.items:
			item.schedule_date = nowdate()
		po.insert()
		po.submit()

		sco = make_subcontracting_order(po.name)
		sco.supplier_warehouse = supplier_warehouse
		for item in sco.supplied_items:
			item.reserve_warehouse = warehouse
		sco.insert()
		sco.submit()

		# Transfer the reserved Stitched Shirt to the subcontractor. This must NOT raise
		# NegativeStockError ("reserved for other transactions").
		ste = frappe.new_doc("Stock Entry").update(make_rm_stock_entry(sco.name))
		ste.insert()
		ste.submit()

		# The reservation is freed: transferred_qty == sent qty and the SRE is Closed.
		sre = frappe.get_doc("Stock Reservation Entry", sre_name)
		self.assertEqual(sre.transferred_qty, 10)
		self.assertEqual(sre.status, "Closed")
		self.assertEqual(get_reserved_qty_for_production(stitched, warehouse), 0)

		# Cancelling the transfer restores the reservation.
		ste.cancel()
		sre.reload()
		self.assertEqual(sre.transferred_qty, 0)
		self.assertEqual(sre.status, "Reserved")

	def test_subcontracting_order_takes_over_the_subcontracted_operation_inputs(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		warehouse = "Stores - _TC"
		reserve_warehouse = create_warehouse("Test SOI Reserve WH", company="_Test Company")
		wo = self.make_subcontracted_operation_work_order(skip_transfer=1)
		cloth = wo.required_items[0].item_code

		# Until a Subcontracting Order takes it, the Work Order keeps the cloth reserved.
		self.assertEqual(get_reserved_qty_for_production(cloth, warehouse), 10)

		# The order reserves it from its own warehouse instead.
		sco = self.subcontract_work_order(wo, 10, reserve_warehouse)
		self.assertEqual(
			frappe.db.get_value("Work Order Item", wo.required_items[0].name, "subcontracted_qty"), 10
		)
		self.assertEqual(get_reserved_qty_for_production(cloth, warehouse), 0)
		self.assertEqual(get_projected_qty(cloth, reserve_warehouse), -10)

		sco.cancel()
		self.assertEqual(get_reserved_qty_for_production(cloth, warehouse), 10)
		self.assertEqual(get_projected_qty(cloth, warehouse), -10)
		self.assertEqual(get_projected_qty(cloth, reserve_warehouse), 0)

	def test_semi_finished_goods_work_order_transfers_from_job_cards(self):
		from erpnext.manufacturing.doctype.job_card.mapper import (
			make_stock_entry as make_stock_entry_from_job_card,
		)

		wo = self.make_subcontracted_operation_work_order(
			skip_transfer=0, wip_warehouse="_Test Warehouse - _TC"
		)

		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 4))
		self.assertRaisesRegex(frappe.ValidationError, "from its Job Cards", transfer.insert)

		# The subcontracted operation's material goes through its Subcontracting Order.
		transfer = make_stock_entry_from_job_card(frappe.db.get_value("Job Card", {"work_order": wo.name}))
		self.assertRaisesRegex(frappe.ValidationError, "from its Subcontracting Order", transfer.insert)

	def test_job_card_transfer_is_credited_to_its_operation(self):
		from erpnext.manufacturing.doctype.job_card.mapper import (
			make_stock_entry as make_stock_entry_from_job_card,
		)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		warehouse = "Stores - _TC"
		cloth = make_item("Test JCT Cloth", {"is_stock_item": 1}).name
		shirt = make_item("Test JCT Shirt", {"is_stock_item": 1}).name
		if not frappe.db.exists("Workstation", "Test JCT Workstation"):
			make_workstation(workstation="Test JCT Workstation", production_capacity=1)

		bom = frappe.new_doc("BOM")
		bom.company = "_Test Company"
		bom.item = shirt
		bom.quantity = 1
		bom.with_operations = 1
		for operation in ("Test JCT Cutting", "Test JCT Lining"):
			if not frappe.db.exists("Operation", operation):
				make_operation(operation=operation, workstation="Test JCT Workstation")
			bom.append(
				"operations",
				{"operation": operation, "workstation": "Test JCT Workstation", "time_in_mins": 60},
			)
			bom.append("items", {"item_code": cloth, "qty": 1, "operation": operation})
		bom.insert()
		bom.submit()

		wo = make_wo_order_test_record(
			production_item=shirt,
			qty=10,
			bom_no=bom.name,
			source_warehouse=warehouse,
			transfer_material_against="Job Card",
		)
		make_stock_entry_test_record(item_code=cloth, target=warehouse, qty=10, basic_rate=100)
		job_card = frappe.db.get_value("Job Card", {"work_order": wo.name, "operation": "Test JCT Cutting"})
		make_stock_entry_from_job_card(job_card).submit()

		transferred = {row.operation: row.transferred_qty for row in wo.reload().required_items}
		self.assertEqual(transferred, {"Test JCT Cutting": 10, "Test JCT Lining": 0})

	def test_subcontracting_order_reserves_job_card_materials_from_source_warehouse(self):
		wo = self.make_subcontracted_operation_work_order(
			skip_transfer=1, fg_warehouse="_Test Warehouse - _TC"
		)
		sco = self.subcontract_work_order(wo, 10)
		self.assertEqual([row.reserve_warehouse for row in sco.supplied_items], ["Stores - _TC"])

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_stock_sent_to_subcontractor_is_not_reserved_again(self):
		wo = self.send_reserved_cloth_to_subcontractor(10)
		items = [{**get_unreserved_items(wo)[0], "required_qty": 10}]
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Cannot reserve more than Allowed Qty",
			make_stock_reservation_entries,
			wo.as_dict(),
			items=items,
			is_transfer=0,
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_stock_sent_to_subcontractor_leaves_the_work_order_row_reservation(self):
		wo = self.send_reserved_cloth_to_subcontractor(4)
		self.assertEqual(wo.required_items[0].stock_reserved_qty, 6)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reservation_partly_sent_to_subcontractor_can_be_updated(self):
		wo = self.send_reserved_cloth_to_subcontractor(4)
		frappe.get_doc("Stock Reservation Entry", {"voucher_no": wo.name, "docstatus": 1}).save()

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_stock_sent_to_subcontractor_stays_reserved_in_the_status(self):
		for qty in (4, 10):
			wo = self.send_reserved_cloth_to_subcontractor(qty)
			self.assertEqual(wo.get_status(), "Stock Reserved")

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_partial_reservation": 1}
	)
	def test_subcontracting_refreshes_the_saved_work_order_status(self):
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

		cloth = make_item("Test SOI Cloth", {"is_stock_item": 1}).name
		test_stock_entry.make_stock_entry(item_code=cloth, target="Stores - _TC", qty=6, basic_rate=100)
		wo = self.make_subcontracted_operation_work_order(skip_transfer=1, reserve_stock=1)
		sco = self.subcontract_work_order(wo, 4)
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), "Stock Reserved")

		send = frappe.new_doc("Stock Entry").update(make_rm_stock_entry(sco.name))
		send.submit()
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), "Stock Partially Reserved")

		send.cancel()
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), "Stock Reserved")

		sco.reload()
		sco.cancel()
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), "Stock Partially Reserved")

	def test_subcontracting_po_from_job_card_leaves_out_ordered_qty(self):
		from erpnext.manufacturing.doctype.job_card.mapper import make_subcontracting_po

		wo = self.make_subcontracted_operation_work_order(skip_transfer=1)
		self.subcontract_work_order(wo, 4)

		job_card = frappe.db.get_value("Job Card", {"work_order": wo.name})
		self.assertEqual([(d.qty, d.fg_item_qty) for d in make_subcontracting_po(job_card).items], [(6, 6)])

		self.subcontract_work_order(wo, 6)
		self.assertRaises(frappe.ValidationError, make_subcontracting_po, job_card)

	def test_subcontracting_po_from_job_card_after_closing_po_short(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import update_status
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry
		from erpnext.manufacturing.doctype.job_card.mapper import make_subcontracting_po
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)

		cloth = make_item("Test SOI Cloth", {"is_stock_item": 1}).name
		test_stock_entry.make_stock_entry(item_code=cloth, target="Stores - _TC", qty=10, basic_rate=100)
		wo = self.make_subcontracted_operation_work_order(skip_transfer=1)
		sco = self.subcontract_work_order(wo, 10)
		frappe.new_doc("Stock Entry").update(make_rm_stock_entry(sco.name)).submit()
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 4
		scr.submit()

		job_card = frappe.db.get_value("Job Card", {"work_order": wo.name})
		self.assertRaises(frappe.ValidationError, make_subcontracting_po, job_card)

		update_status("Closed", sco.purchase_order)
		self.assertEqual([(d.qty, d.fg_item_qty) for d in make_subcontracting_po(job_card).items], [(6, 6)])

	def test_subcontracting_po_from_job_card_for_rejected_qty(self):
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry
		from erpnext.manufacturing.doctype.job_card.mapper import make_subcontracting_po
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)

		cloth = make_item("Test SOI Cloth", {"is_stock_item": 1}).name
		test_stock_entry.make_stock_entry(item_code=cloth, target="Stores - _TC", qty=10, basic_rate=100)
		wo = self.make_subcontracted_operation_work_order(skip_transfer=1)
		sco = self.subcontract_work_order(wo, 10)
		frappe.new_doc("Stock Entry").update(make_rm_stock_entry(sco.name)).submit()
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 8
		scr.items[0].rejected_qty = 2
		scr.items[0].rejected_warehouse = "_Test Warehouse - _TC"
		scr.submit()

		job_card = frappe.db.get_value("Job Card", {"work_order": wo.name})
		self.assertEqual([(d.qty, d.fg_item_qty) for d in make_subcontracting_po(job_card).items], [(2, 2)])

	def test_subcontracting_po_from_job_card_after_closing_sco_short(self):
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry
		from erpnext.manufacturing.doctype.job_card.mapper import make_subcontracting_po
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
			update_subcontracting_order_status,
		)

		cloth = make_item("Test SOI Cloth", {"is_stock_item": 1}).name
		test_stock_entry.make_stock_entry(item_code=cloth, target="Stores - _TC", qty=10, basic_rate=100)
		wo = self.make_subcontracted_operation_work_order(skip_transfer=1)
		sco = self.subcontract_work_order(wo, 10)
		frappe.new_doc("Stock Entry").update(make_rm_stock_entry(sco.name)).submit()
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 4
		scr.submit()

		update_subcontracting_order_status(sco.name, "Closed")
		job_card = frappe.db.get_value("Job Card", {"work_order": wo.name})
		self.assertEqual([(d.qty, d.fg_item_qty) for d in make_subcontracting_po(job_card).items], [(6, 6)])

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 1})
	def test_subcontracting_po_from_job_card_after_closing_po_row(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order
		from erpnext.controllers.item_close import update_closed_status
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry
		from erpnext.manufacturing.doctype.job_card.mapper import make_subcontracting_po
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)

		cloth = make_item("Test SOI Cloth", {"is_stock_item": 1}).name
		test_stock_entry.make_stock_entry(item_code=cloth, target="Stores - _TC", qty=10, basic_rate=100)
		wo = self.make_subcontracted_operation_work_order(skip_transfer=1)
		job_card = frappe.db.get_value("Job Card", {"work_order": wo.name})

		supplier_warehouse = create_warehouse("Test SOI Supplier WH", company="_Test Company")
		po = frappe.get_doc(make_subcontracting_po(job_card))
		po.supplier = "_Test Supplier"
		po.supplier_warehouse = supplier_warehouse
		po.schedule_date = nowdate()
		po.items[0].schedule_date = nowdate()
		po.items[0].qty = po.items[0].fg_item_qty = 4
		po.append("items", {**po.items[0].as_dict(no_default_fields=True), "qty": 6, "fg_item_qty": 6})
		po.insert()
		po.submit()

		# the row closed with nothing received counts for nothing; the open row counts its rest once
		update_closed_status("Purchase Order", po.name, [po.items[0].name], 1)
		sco = make_subcontracting_order(po.name)
		sco.supplier_warehouse = supplier_warehouse
		sco.insert()
		sco.submit()
		frappe.new_doc("Stock Entry").update(make_rm_stock_entry(sco.name)).submit()
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 2
		scr.submit()

		self.assertEqual([(d.qty, d.fg_item_qty) for d in make_subcontracting_po(job_card).items], [(4, 4)])

	def send_reserved_cloth_to_subcontractor(self, qty):
		"""A skip-transfer Work Order that reserved its cloth and sent qty of it to a subcontractor."""
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

		cloth = make_item("Test SOI Cloth", {"is_stock_item": 1}).name
		test_stock_entry.make_stock_entry(item_code=cloth, target="Stores - _TC", qty=20, basic_rate=100)
		wo = self.make_subcontracted_operation_work_order(skip_transfer=1, reserve_stock=1)
		sco = self.subcontract_work_order(wo, qty)
		frappe.new_doc("Stock Entry").update(make_rm_stock_entry(sco.name)).submit()
		wo.reload()
		return wo

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 1}
	)
	def test_subcontracted_final_operation_books_work_order_costs(self):
		sco = self.make_subcontracted_work_order_with_costs()

		first = self.make_receipt_of_subcontracted_work_order(sco, 4)
		second = self.make_receipt_of_subcontracted_work_order(sco, 6)

		for scr, additional, corrective in ((first, 40, 20), (second, 60, 30)):
			self.assertEqual(self.get_additional_cost(scr, "Additional Operating Cost"), additional)
			self.assertEqual(self.get_additional_cost(scr, "Corrective Operation Cost"), corrective)
			self.assertEqual({row.item_row for row in scr.additional_costs}, {scr.items[0].name})
		self.assertEqual(flt(first.items[0].additional_cost_per_qty), 15)

	def test_work_order_cost_shares_add_up_to_the_cost(self):
		from erpnext.manufacturing.doctype.bom.services.operations_cost import _split_per_unit_cost

		shares = _split_per_unit_cost(50 / 3, [1, 1, 1], 2)
		self.assertEqual(shares, [16.67, 16.66, 16.67])
		self.assertEqual(flt(sum(shares), 2), 50)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 1}
	)
	def test_returned_corrective_operation_cost_is_booked_again(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		sco = self.make_subcontracted_work_order_with_costs()
		scr = self.make_receipt_of_subcontracted_work_order(sco, 4)

		scr_return = make_return_doc("Subcontracting Receipt", scr.name)
		scr_return.items[0].qty = -2
		scr_return.submit()
		self.assertEqual(self.get_additional_cost(scr_return, "Corrective Operation Cost"), -10)

		rest = self.make_receipt_of_subcontracted_work_order(sco, 8)
		self.assertEqual(self.get_additional_cost(rest, "Corrective Operation Cost"), 40)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 0}
	)
	def test_work_order_costs_are_replaced_on_save(self):
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)

		sco = self.make_subcontracted_work_order_with_costs()
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 4
		scr.append(
			"additional_costs",
			{
				"expense_account": "Expenses Included In Valuation - _TC",
				"description": "Freight",
				"amount": 10,
			},
		)
		scr.save()
		scr.save()

		self.assertEqual(
			[(row.description, row.amount) for row in scr.additional_costs],
			[("Freight", 10), ("Additional Operating Cost", 40)],
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 0}
	)
	def test_work_order_cost_keeps_the_account_picked(self):
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)

		sco = self.make_subcontracted_work_order_with_costs()
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 4
		scr.save()

		scr.additional_costs[0].expense_account = "Expenses Included In Valuation - _TC"
		scr.save()
		self.assertEqual(scr.additional_costs[0].expense_account, "Expenses Included In Valuation - _TC")

	def test_work_order_cost_rows_keep_their_accounts_on_first_save(self):
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)

		sco = self.make_subcontracted_work_order_with_costs()
		scr = make_subcontracting_receipt(sco.name)
		scr.items[0].qty = 2
		scr.append("items", scr.items[0].as_dict(no_default_fields=True))
		# rows of an unsaved form carry temporary names
		for item in scr.items:
			item.name = f"new-subcontracting-receipt-item-{item.idx}"
		scr.set_missing_values()

		picked_account = "Expenses Included In Valuation - _TC"
		cost_rows = [row for row in scr.additional_costs if row.work_order and not row.has_corrective_cost]
		default_account = cost_rows[0].expense_account
		cost_rows[1].expense_account = picked_account
		scr.insert()

		accounts = [
			row.expense_account
			for row in scr.additional_costs
			if row.work_order and not row.has_corrective_cost
		]
		self.assertEqual(accounts, [default_account, picked_account])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 0}
	)
	def test_work_order_costs_leave_the_order_costs_to_later_receipts(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		freight = {
			"expense_account": "Expenses Included In Valuation - _TC",
			"description": "Freight",
			"amount": 100,
		}
		sco = self.make_subcontracted_work_order_with_costs(additional_costs=[freight])

		first = self.make_receipt_of_subcontracted_work_order(sco, 4)
		scr_return = make_return_doc("Subcontracting Receipt", first.name)
		scr_return.items[0].qty = -2
		scr_return.submit()
		rest = self.make_receipt_of_subcontracted_work_order(sco, 8)

		self.assertEqual(self.get_additional_cost(rest, "Freight"), 80)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 0}
	)
	def test_work_order_costs_of_unlinked_receipt_leave_the_order_costs_to_later_receipts(self):
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			get_mapped_subcontracting_receipt,
		)

		freight = {
			"expense_account": "Expenses Included In Valuation - _TC",
			"description": "Freight",
			"amount": 100,
		}
		sco = self.make_subcontracted_work_order_with_costs(additional_costs=[freight])

		first = get_mapped_subcontracting_receipt(sco.name, items=[{"name": sco.items[0].name, "qty": 4}])
		first.set("additional_costs", [])
		first.submit()
		self.assertEqual(self.get_additional_cost(first, "Additional Operating Cost"), 40)
		rest = self.make_receipt_of_subcontracted_work_order(sco, 6)

		self.assertEqual(self.get_additional_cost(rest, "Freight"), 100)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 1}
	)
	def test_work_order_costs_are_booked_on_process_loss_qty_too(self):
		sco = self.make_subcontracted_work_order_with_costs()

		receipts = [
			self.make_receipt_of_subcontracted_work_order(sco, 5, process_loss_qty=1) for _ in range(2)
		]

		for description, cost in (("Additional Operating Cost", 100), ("Corrective Operation Cost", 50)):
			self.assertEqual(sum(self.get_additional_cost(scr, description) for scr in receipts), cost)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 1}
	)
	def test_rejected_return_leaves_the_corrective_cost_to_later_receipts(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			get_mapped_subcontracting_receipt,
		)

		sco = self.make_subcontracted_work_order_with_costs()
		first = get_mapped_subcontracting_receipt(sco.name, items=[{"name": sco.items[0].name, "qty": 5}])
		first.items[0].qty = 4
		first.items[0].rejected_qty = 1
		first.items[0].rejected_warehouse = create_warehouse("Test SOI Rejected WH", company="_Test Company")
		first.submit()
		make_return_doc("Subcontracting Receipt", first.name, return_against_rejected_qty=True).submit()
		rest = self.make_receipt_of_subcontracted_work_order(sco, 6)

		self.assertEqual(self.get_additional_cost(rest, "Corrective Operation Cost"), 30)

	def make_subcontracted_work_order_with_costs(self, additional_costs=()):
		"""Subcontracting Order for all of a Work Order with 100 additional and 50 corrective operation cost."""
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

		wo = self.make_subcontracted_operation_work_order(skip_transfer=1)
		wo.db_set({"additional_operating_cost": 100, "corrective_operation_cost": 50})
		test_stock_entry.make_stock_entry(
			item_code=wo.required_items[0].item_code, target="Stores - _TC", qty=10, basic_rate=100
		)
		sco = self.subcontract_work_order(wo, 10, additional_costs=additional_costs)
		frappe.get_doc(make_rm_stock_entry(sco.name)).submit()
		return sco

	def make_receipt_of_subcontracted_work_order(self, sco, qty, process_loss_qty=0):
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			get_mapped_subcontracting_receipt,
		)

		scr = get_mapped_subcontracting_receipt(sco.name, items=[{"name": sco.items[0].name, "qty": qty}])
		scr.items[0].qty = qty - process_loss_qty
		scr.items[0].process_loss_qty = process_loss_qty
		scr.submit()
		return scr

	def make_subcontracted_operation_work_order(self, **kwargs):
		"""A Work Order for 10 shirts whose only operation, a subcontracted dyeing, uses 10 cloth."""
		company = "_Test Company"
		warehouse = "Stores - _TC"

		cloth = make_item("Test SOI Cloth", {"is_stock_item": 1}).name
		shirt = make_item("Test SOI Shirt", {"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		service_item = make_item("Test SOI Dyeing Service", {"is_stock_item": 0}).name

		shirt_from_cloth = frappe.new_doc("BOM")
		shirt_from_cloth.company = company
		shirt_from_cloth.item = shirt
		shirt_from_cloth.quantity = 1
		shirt_from_cloth.append("items", {"item_code": cloth, "qty": 1})
		shirt_from_cloth.insert()
		shirt_from_cloth.submit()

		if not frappe.db.exists("Subcontracting BOM", {"finished_good": shirt}):
			frappe.get_doc(
				{
					"doctype": "Subcontracting BOM",
					"finished_good": shirt,
					"finished_good_qty": 1,
					"service_item": service_item,
					"service_item_qty": 1,
					"finished_good_bom": shirt_from_cloth.name,
					"is_active": 1,
				}
			).insert()

		if not frappe.db.exists("Workstation", "Test SOI Workstation"):
			make_workstation(workstation="Test SOI Workstation", production_capacity=1)
		if not frappe.db.exists("Operation", "Test SOI Dyeing"):
			make_operation(operation="Test SOI Dyeing", workstation="Test SOI Workstation")

		bom = frappe.new_doc("BOM")
		bom.company = company
		bom.item = shirt
		bom.quantity = 1
		bom.with_operations = 1
		bom.track_semi_finished_goods = 1
		bom.append(
			"operations",
			{
				"operation": "Test SOI Dyeing",
				"workstation": "Test SOI Workstation",
				"finished_good": shirt,
				"finished_good_qty": 1,
				"is_final_finished_good": 1,
				"is_subcontracted": 1,
				"bom_no": shirt_from_cloth.name,
				"time_in_mins": 60,
				"sequence_id": 1,
			},
		)
		bom.append("items", {"item_code": cloth, "qty": 1, "operation_row_id": 1})
		bom.insert()
		bom.submit()

		kwargs.setdefault("wip_warehouse", warehouse)
		kwargs.setdefault("fg_warehouse", warehouse)
		return make_wo_order_test_record(
			production_item=shirt,
			qty=10,
			bom_no=bom.name,
			source_warehouse=warehouse,
			**kwargs,
		)

	def subcontract_work_order(self, wo, qty, reserve_warehouse=None, additional_costs=()):
		"""Submit a Subcontracting Order for qty of the Work Order's subcontracted Job Card."""
		from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order
		from erpnext.manufacturing.doctype.job_card.mapper import make_subcontracting_po
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		supplier_warehouse = create_warehouse("Test SOI Supplier WH", company="_Test Company")
		po = frappe.get_doc(make_subcontracting_po(frappe.db.get_value("Job Card", {"work_order": wo.name})))
		po.supplier = "_Test Supplier"
		po.supplier_warehouse = supplier_warehouse
		po.schedule_date = nowdate()
		for item in po.items:
			item.schedule_date = nowdate()
			item.qty = item.fg_item_qty = qty
		po.insert()
		po.submit()

		sco = make_subcontracting_order(po.name)
		sco.supplier_warehouse = supplier_warehouse
		sco.set_reserve_warehouse = reserve_warehouse
		for row in additional_costs:
			sco.append("additional_costs", row)
		sco.insert()
		sco.submit()
		return sco

	def test_subcontracted_final_operation_without_bom_supplies_only_its_own_materials(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order
		from erpnext.manufacturing.doctype.job_card.mapper import make_subcontracting_po

		company = "_Test Company"
		cloth = make_item("Test SFO Cloth", {"is_stock_item": 1}).name
		cut_cloth = make_item("Test SFO Cut Cloth", {"is_stock_item": 1}).name
		shirt = make_item("Test SFO Shirt", {"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		service_item = make_item("Test SFO Stitching Service", {"is_stock_item": 0}).name

		cut_cloth_bom = frappe.new_doc("BOM")
		cut_cloth_bom.company = company
		cut_cloth_bom.item = cut_cloth
		cut_cloth_bom.quantity = 1
		cut_cloth_bom.append("items", {"item_code": cloth, "qty": 1})
		cut_cloth_bom.insert()
		cut_cloth_bom.submit()

		if not frappe.db.exists("Workstation", "Test SFO Workstation"):
			make_workstation(workstation="Test SFO Workstation", production_capacity=1)
		for operation in ("Test SFO Cutting", "Test SFO Stitching"):
			if not frappe.db.exists("Operation", operation):
				make_operation(operation=operation, workstation="Test SFO Workstation")

		# The final operation has no BOM of its own, so its Job Card uses this one.
		bom = frappe.new_doc("BOM")
		bom.company = company
		bom.item = shirt
		bom.quantity = 1
		bom.with_operations = 1
		bom.track_semi_finished_goods = 1
		bom.append(
			"operations",
			{
				"operation": "Test SFO Cutting",
				"workstation": "Test SFO Workstation",
				"finished_good": cut_cloth,
				"finished_good_qty": 1,
				"bom_no": cut_cloth_bom.name,
				"time_in_mins": 60,
				"sequence_id": 1,
			},
		)
		bom.append(
			"operations",
			{
				"operation": "Test SFO Stitching",
				"workstation": "Test SFO Workstation",
				"finished_good": shirt,
				"finished_good_qty": 1,
				"is_final_finished_good": 1,
				"is_subcontracted": 1,
				"time_in_mins": 60,
				"sequence_id": 2,
			},
		)
		bom.append("items", {"item_code": cloth, "qty": 1, "operation_row_id": 1})
		bom.append("items", {"item_code": cut_cloth, "qty": 1, "operation_row_id": 2})
		bom.insert()
		bom.submit()

		if not frappe.db.exists("Subcontracting BOM", {"finished_good": shirt}):
			frappe.get_doc(
				{
					"doctype": "Subcontracting BOM",
					"finished_good": shirt,
					"finished_good_qty": 1,
					"service_item": service_item,
					"service_item_qty": 1,
					"finished_good_bom": bom.name,
					"is_active": 1,
				}
			).insert()

		wo = make_wo_order_test_record(
			production_item=shirt,
			qty=10,
			bom_no=bom.name,
			skip_transfer=1,
			source_warehouse="Stores - _TC",
			wip_warehouse="Stores - _TC",
			fg_warehouse="Stores - _TC",
		)
		job_card = frappe.db.get_value("Job Card", {"work_order": wo.name, "operation": "Test SFO Stitching"})

		supplier_warehouse = create_warehouse("Test SFO Supplier WH", company=company)
		po = frappe.get_doc(make_subcontracting_po(job_card))
		po.supplier = "_Test Supplier"
		po.supplier_warehouse = supplier_warehouse
		po.schedule_date = nowdate()
		for item in po.items:
			item.schedule_date = nowdate()
		po.insert()
		po.submit()

		sco = make_subcontracting_order(po.name)
		sco.supplier_warehouse = supplier_warehouse
		sco.insert()

		# The cloth belongs to the Cutting operation, which the Work Order does itself.
		supplied = {row.rm_item_code: row.required_qty for row in sco.supplied_items}
		self.assertEqual(supplied, {cut_cloth: 10})

	def test_rework_keeps_the_reworked_item_reserved(self):
		warehouse = "Stores - _TC"
		item = make_item("Test Rework Item", {"is_stock_item": 1}).name
		polish = make_item("Test Rework Polish", {"is_stock_item": 1}).name

		if not frappe.db.exists("Workstation", "Test Rework Workstation"):
			make_workstation(workstation="Test Rework Workstation", production_capacity=1)
		if not frappe.db.exists("Operation", "Test Rework"):
			make_operation(operation="Test Rework", workstation="Test Rework Workstation")

		bom = frappe.new_doc("BOM")
		bom.company = "_Test Company"
		bom.item = item
		bom.quantity = 1
		bom.with_operations = 1
		bom.track_semi_finished_goods = 1
		bom.append(
			"operations",
			{
				"operation": "Test Rework",
				"workstation": "Test Rework Workstation",
				"finished_good": item,
				"finished_good_qty": 1,
				"is_final_finished_good": 1,
				"time_in_mins": 60,
				"sequence_id": 1,
			},
		)
		bom.append("items", {"item_code": item, "qty": 1, "do_not_explode": 1, "operation_row_id": 1})
		bom.append("items", {"item_code": polish, "qty": 1, "operation_row_id": 1})
		bom.insert()
		bom.submit()

		make_wo_order_test_record(
			production_item=item,
			qty=10,
			bom_no=bom.name,
			skip_transfer=1,
			source_warehouse=warehouse,
			wip_warehouse=warehouse,
			fg_warehouse=warehouse,
		)

		# The item to rework comes from the warehouse, though the operation makes it again.
		self.assertEqual(get_reserved_qty_for_production(item, warehouse), 10)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_work_order_reserves_available_stock_when_its_plan_holds_none(self):
		source_warehouse = "Stores - _TC"
		fg_item = make_item("Test Plan Without Reservation FG", {"is_stock_item": 1}).name
		rm_item = make_item("Test Plan Without Reservation RM", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=source_warehouse, rm_qty=2)

		plan = create_production_plan(
			item_code=fg_item,
			planned_qty=5,
			ignore_existing_ordered_qty=1,
			for_warehouse=source_warehouse,
			reserve_stock=1,
		)
		test_stock_entry.make_stock_entry(item_code=rm_item, target=source_warehouse, qty=10, basic_rate=10)

		plan.make_work_order()
		wo = frappe.get_doc("Work Order", {"production_plan": plan.name})
		wo.wip_warehouse = "_Test Warehouse - _TC"
		wo.fg_warehouse = "_Test Warehouse 1 - _TC"
		wo.submit()

		self.assertEqual(get_bin(rm_item, source_warehouse).reserved_stock, 10)
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), "Stock Reserved")

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_alternative_item_transfer_uses_the_work_order_reservation(self):
		source_warehouse = "Stores - _TC"
		fg_item = make_item("Test Alternative Reservation FG", {"is_stock_item": 1}).name
		rm_item = make_item(
			"Test Alternative Reservation RM", {"is_stock_item": 1, "allow_alternative_item": 1}
		)
		alternative_item = make_item(
			"Test Alternative Reservation RM Alternate", {"is_stock_item": 1, "allow_alternative_item": 1}
		)
		for item in (rm_item.name, alternative_item.name):
			test_stock_entry.make_stock_entry(item_code=item, target=source_warehouse, qty=10, basic_rate=10)

		frappe.get_doc(
			{
				"doctype": "Item Alternative",
				"item_code": rm_item.name,
				"alternative_item_code": alternative_item.name,
				"two_way": 1,
			}
		).insert()
		make_bom(item=fg_item, raw_materials=[rm_item.name], source_warehouse=source_warehouse)

		wo = make_wo_order_test_record(
			item=fg_item, qty=5, reserve_stock=1, source_warehouse=source_warehouse, allow_alternative_item=1
		)
		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 5))
		transfer.items[0].item_code = alternative_item.name
		transfer.items[0].original_item = rm_item.name
		transfer.submit()
		self.assertEqual(get_bin(rm_item.name, source_warehouse).reserved_stock, 0)
		self.assertEqual(get_bin(alternative_item.name, wo.wip_warehouse).reserved_stock, 5)

		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5)).submit()
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), "Completed")
		self.assertEqual(get_bin(alternative_item.name, wo.wip_warehouse).reserved_stock, 0)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_finished_good_is_reserved_for_the_sales_order_row_of_the_work_order(self):
		source_warehouse = "Stores - _TC"
		fg_warehouse = "_Test Warehouse 1 - _TC"
		fg_item = make_item("Test Sales Order Row Reservation FG", {"is_stock_item": 1}).name
		rm_item = make_item("Test Sales Order Row Reservation RM", {"is_stock_item": 1}).name
		test_stock_entry.make_stock_entry(item_code=rm_item, target=source_warehouse, qty=10, basic_rate=10)
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=source_warehouse)

		sales_order = make_sales_order(item_code=fg_item, qty=2, warehouse=fg_warehouse, do_not_submit=True)
		sales_order.append(
			"items",
			{
				"item_code": fg_item,
				"qty": 3,
				"rate": 100,
				"warehouse": fg_warehouse,
				"delivery_date": sales_order.delivery_date,
			},
		)
		sales_order.submit()

		wo = make_wo_order_test_record(
			item=fg_item,
			qty=3,
			reserve_stock=1,
			source_warehouse=source_warehouse,
			sales_order=sales_order.name,
			do_not_save=True,
		)
		wo.sales_order_item = sales_order.items[1].name
		wo.submit()
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 3)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3)).submit()

		reserved_qty = frappe.get_all(
			"Sales Order Item", filters={"parent": sales_order.name}, fields=["idx", "stock_reserved_qty"]
		)
		self.assertEqual({row.idx: row.stock_reserved_qty for row in reserved_qty}, {1: 0, 2: 3})

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_finished_good_is_reserved_for_a_partly_delivered_sales_order_row(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		source_warehouse = "Stores - _TC"
		fg_warehouse = "_Test Warehouse 1 - _TC"
		fg_item = make_item(
			"Test Partly Delivered Reservation FG",
			{"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 12}]},
		).name
		rm_item = make_item("Test Partly Delivered Reservation RM", {"is_stock_item": 1}).name
		test_stock_entry.make_stock_entry(item_code=rm_item, target=source_warehouse, qty=24, basic_rate=10)
		test_stock_entry.make_stock_entry(item_code=fg_item, target=fg_warehouse, qty=12, basic_rate=10)
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=source_warehouse)

		sales_order = make_sales_order(item_code=fg_item, qty=2, uom="Box", warehouse=fg_warehouse)
		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.items[0].qty = 1
		delivery_note.submit()

		wo = make_wo_order_test_record(
			item=fg_item,
			qty=24,
			reserve_stock=1,
			source_warehouse=source_warehouse,
			sales_order=sales_order.name,
		)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 24)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 24)).submit()

		# 2 Box ordered and 1 Box delivered leaves 12 units to reserve
		self.assertEqual(
			frappe.db.get_value("Sales Order Item", sales_order.items[0].name, "stock_reserved_qty"), 12
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_finished_good_is_split_over_partly_delivered_sales_order_rows(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		source_warehouse = "Stores - _TC"
		fg_warehouse = "_Test Warehouse 1 - _TC"
		fg_item = make_item(
			"Test Split Reservation FG",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TSRFG-.#####"},
		).name
		rm_item = make_item("Test Split Reservation RM", {"is_stock_item": 1}).name
		test_stock_entry.make_stock_entry(item_code=rm_item, target=source_warehouse, qty=4, basic_rate=10)
		test_stock_entry.make_stock_entry(item_code=fg_item, target=fg_warehouse, qty=6, basic_rate=10)
		make_bom(item=fg_item, raw_materials=[rm_item], source_warehouse=source_warehouse)

		sales_order = make_sales_order(item_code=fg_item, qty=5, warehouse=fg_warehouse, do_not_submit=True)
		sales_order.append(
			"items",
			{
				"item_code": fg_item,
				"qty": 5,
				"rate": 100,
				"warehouse": fg_warehouse,
				"delivery_date": sales_order.delivery_date,
			},
		)
		sales_order.submit()
		delivery_note = make_delivery_note(sales_order.name)
		for row in delivery_note.items:
			row.qty = 3
		delivery_note.submit()

		wo = make_wo_order_test_record(
			item=fg_item,
			qty=4,
			reserve_stock=1,
			source_warehouse=source_warehouse,
			sales_order=sales_order.name,
		)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 4)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 4)).submit()

		# each row has 2 left to deliver, so the 4 made are split and no serial no is reserved twice
		reserved_qty = frappe.get_all(
			"Sales Order Item", filters={"parent": sales_order.name}, fields=["idx", "stock_reserved_qty"]
		)
		self.assertEqual({row.idx: row.stock_reserved_qty for row in reserved_qty}, {1: 2, 2: 2})
		sre_names = frappe.get_all(
			"Stock Reservation Entry", filters={"voucher_no": sales_order.name, "docstatus": 1}, pluck="name"
		)
		serial_nos = frappe.get_all(
			"Serial and Batch Entry", filters={"parent": ("in", sre_names)}, pluck="serial_no"
		)
		self.assertEqual(len(set(serial_nos)), 4)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_stock_reservation_for_batched_raw_material(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		production_item = "Test Stock Reservation FG 2"
		rm_item = "Test Stock Reservation RM 2"
		source_warehouse = "Stores - _TC"

		make_item(production_item, {"is_stock_item": 1})
		make_item(
			rm_item,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "TST-BATCH-RES-.###",
				"create_new_batch": 1,
			},
		)

		bom = make_bom(
			item=production_item,
			source_warehouse=source_warehouse,
			raw_materials=[rm_item],
			operating_cost_per_bom_quantity=100,
			do_not_submit=True,
		)

		for row in bom.exploded_items:
			make_stock_entry_test_record(
				item_code=row.item_code,
				target=source_warehouse,
				qty=10,
				basic_rate=100,
			)

		wo = make_wo_order_test_record(
			item=production_item,
			qty=10,
			reserve_stock=1,
			source_warehouse=source_warehouse,
		)

		self.assertTrue(frappe.get_all("Stock Reservation Entry", filters={"voucher_no": wo.name}))

		wo1 = make_wo_order_test_record(
			item=production_item,
			qty=10,
			reserve_stock=1,
			source_warehouse=source_warehouse,
		)

		self.assertFalse(frappe.get_all("Stock Reservation Entry", filters={"voucher_no": wo1.name}))

		transfer_entry = frappe.get_doc(make_stock_entry(wo1.name, "Material Transfer for Manufacture", 10))
		transfer_entry.save()

		self.assertRaises(frappe.ValidationError, transfer_entry.submit)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1},
	)
	def test_transfer_frees_reserved_batch_in_source_warehouse(self):
		production_item = "Test Transfer Batch Release FG"
		rm_item = "Test Transfer Batch Release RM"
		source_warehouse = "Stores - _TC"

		make_item(production_item, {"is_stock_item": 1})
		make_item(
			rm_item,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "TST-BATCH-REL-.###",
				"create_new_batch": 1,
			},
		)
		make_bom(item=production_item, source_warehouse=source_warehouse, raw_materials=[rm_item])

		receipt = test_stock_entry.make_stock_entry(
			item_code=rm_item, target=source_warehouse, qty=30, basic_rate=100
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		wo = make_wo_order_test_record(
			item=production_item, qty=20, reserve_stock=1, source_warehouse=source_warehouse
		)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 20)).submit()

		issue = test_stock_entry.make_stock_entry(
			item_code=rm_item,
			source=source_warehouse,
			qty=5,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)
		self.assertEqual(issue.docstatus, 1)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1},
	)
	def test_transfer_of_other_batch_keeps_reservation_open(self):
		production_item = "Test Other Batch Release FG"
		rm_item = "Test Other Batch Release RM"
		source_warehouse = "Stores - _TC"

		make_item(production_item, {"is_stock_item": 1})
		make_item(
			rm_item,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "TST-BATCH-OTH-.###",
				"create_new_batch": 1,
			},
		)
		make_bom(item=production_item, source_warehouse=source_warehouse, raw_materials=[rm_item])

		batches = []
		for _ in range(2):
			receipt = test_stock_entry.make_stock_entry(
				item_code=rm_item, target=source_warehouse, qty=50, basic_rate=100
			)
			batches.append(get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle))

		wo = make_wo_order_test_record(
			item=production_item, qty=50, reserve_stock=1, source_warehouse=source_warehouse
		)
		sre = frappe.get_doc(
			"Stock Reservation Entry",
			{"voucher_no": wo.name, "warehouse": source_warehouse, "docstatus": 1},
		)
		reserved_batch = sre.sb_entries[0].batch_no
		other_batch = batches[1] if batches[0] == reserved_batch else batches[0]

		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 50))
		for row in transfer.items:
			row.update(
				{"batch_no": other_batch, "use_serial_batch_fields": 1, "serial_and_batch_bundle": None}
			)
		transfer.insert()
		transfer.submit()

		sre.reload()
		self.assertEqual(sre.status, "Reserved")
		self.assertEqual(sre.transferred_qty, 0)
		self.assertEqual([(row.batch_no, row.delivered_qty) for row in sre.sb_entries], [(reserved_batch, 0)])

		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 50)).submit()
		wo.reload()
		self.assertEqual(wo.required_items[0].stock_reserved_qty, 50)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1, "allow_negative_stock": 0},
	)
	def test_transfer_takes_reserved_batches_up_to_requested_qty(self):
		wo, batches = make_batch_reserved_work_order("Test Reserved Batch Split RM", [2, 10])

		for qty, expected in ((5, [(batches[0], 2), (batches[1], 3)]), (7, [(batches[1], 7)])):
			transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", qty))
			self.assertEqual([(row.batch_no, row.qty) for row in transfer.items], expected)
			transfer.submit()

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1, "allow_negative_stock": 0},
	)
	def test_transfer_takes_untransferred_qty_of_reserved_batches(self):
		wo, batches = make_batch_reserved_work_order("Test Partly Transferred Batch RM", [10, 2])

		for qty, expected in ((5, [(batches[0], 5)]), (7, [(batches[0], 5), (batches[1], 2)])):
			transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", qty))
			self.assertEqual([(row.batch_no, row.qty) for row in transfer.items], expected)
			transfer.submit()

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"enable_stock_reservation": 1,
			"allow_partial_reservation": 1,
			"auto_reserve_serial_and_batch": 1,
			"allow_negative_stock": 0,
		},
	)
	def test_transfer_adds_unreserved_row_for_short_reservation(self):
		wo = make_partially_reserved_work_order(
			"Test Short Batch Reservation RM",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TST-SHORT-RES-.###"},
		)
		reservation = frappe.get_doc("Stock Reservation Entry", {"voucher_no": wo.name, "docstatus": 1})

		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		self.assertEqual(
			[(row.batch_no, row.qty) for row in transfer.items],
			[(reservation.sb_entries[0].batch_no, 4), (None, 6)],
		)
		transfer.submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "backflush_raw_materials_based_on": "BOM"}
	)
	def test_material_consumption_proposes_pending_qty(self):
		consumption = "Material Consumption for Manufacture"
		work_order = make_transferred_consumption_work_order()
		frappe.get_doc(make_stock_entry(work_order.name, consumption, 4)).submit()

		proposal = frappe.get_doc(make_stock_entry(work_order.name, consumption))
		self.assertEqual(proposal.fg_completed_qty, 6)
		self.assertEqual([row.qty for row in proposal.items], [12])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "backflush_raw_materials_based_on": "BOM"}
	)
	def test_material_consumption_after_manufacture_proposes_unconsumed_qty(self):
		consumption = "Material Consumption for Manufacture"
		work_order = make_transferred_consumption_work_order()
		frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 4)).submit()
		frappe.get_doc(make_stock_entry(work_order.name, consumption, 4)).submit()

		proposal = frappe.get_doc(make_stock_entry(work_order.name, consumption))
		self.assertEqual(proposal.fg_completed_qty, 2)
		self.assertEqual([row.qty for row in proposal.items], [4])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "backflush_raw_materials_based_on": "BOM"}
	)
	def test_material_consumption_proposal_after_process_loss(self):
		"""The Manufacture also takes the unconsumed 5 Kg, so 5 Kg is left for 2.5 FG."""
		consumption = "Material Consumption for Manufacture"
		work_order = make_transferred_consumption_work_order(process_loss_percentage=10)
		frappe.get_doc(make_stock_entry(work_order.name, consumption, 5)).submit()
		frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5)).submit()

		proposal = frappe.get_doc(make_stock_entry(work_order.name, consumption))
		self.assertEqual(proposal.fg_completed_qty, 2.5)
		self.assertEqual([row.qty for row in proposal.items], [5])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"material_consumption": 1, "backflush_raw_materials_based_on": "BOM"}
	)
	def test_material_consumption_proposal_rounds_down(self):
		"""20 Kg left at 3 Kg per FG proposes 6.66 FG (19.98 Kg), not 6.67 (20.01 Kg)."""
		work_order = make_transferred_consumption_work_order(rm_qty=3, transferred_rm_qty=20)

		proposal = frappe.get_doc(make_stock_entry(work_order.name, "Material Consumption for Manufacture"))
		self.assertEqual(proposal.fg_completed_qty, 6.66)
		self.assertEqual([row.qty for row in proposal.items], [19.98])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"material_consumption": 1,
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
		},
	)
	def test_transfer_based_consumption_proposal_drains_edited_consumption(self):
		consumption = "Material Consumption for Manufacture"
		work_order = make_transferred_consumption_work_order()
		stock_entry = frappe.get_doc(make_stock_entry(work_order.name, consumption, 4))
		stock_entry.items[0].qty = 12
		stock_entry.submit()

		proposal = frappe.get_doc(make_stock_entry(work_order.name, consumption))
		self.assertEqual(proposal.fg_completed_qty, 6)
		self.assertEqual([row.qty for row in proposal.items], [8])

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1},
	)
	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_material_consumption_uses_batch_reservation(self):
		production_item = "Test Consumption Reservation FG"
		rm_item = "Test Consumption Reservation RM"
		source_warehouse = "Stores - _TC"

		make_item(production_item, {"is_stock_item": 1})
		make_item(
			rm_item,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "TST-BATCH-MCM-.###",
				"create_new_batch": 1,
			},
		)
		make_bom(item=production_item, source_warehouse=source_warehouse, raw_materials=[rm_item])
		test_stock_entry.make_stock_entry(item_code=rm_item, target=source_warehouse, qty=50, basic_rate=100)

		wo = make_wo_order_test_record(
			item=production_item, qty=50, reserve_stock=1, source_warehouse=source_warehouse
		)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 50)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Material Consumption for Manufacture", 50)).submit()

		wip_reservation = frappe.db.get_value(
			"Stock Reservation Entry",
			{"voucher_no": wo.name, "warehouse": wo.wip_warehouse, "docstatus": 1},
			["consumed_qty", "status"],
			as_dict=True,
		)
		self.assertEqual(wip_reservation.consumed_qty, 50)
		self.assertEqual(wip_reservation.status, "Delivered")

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1, "auto_reserve_serial_and_batch": 1},
	)
	def test_consumption_counts_split_batch_once_across_reservations(self):
		wo = make_partially_reserved_work_order(
			"Test Split Batch Consumption RM",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TST-SPLIT-CON-.###"},
		)
		for _ in range(2):
			frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 2)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3)).submit()

		consumed_qty = frappe.get_all(
			"Stock Reservation Entry",
			filters={"voucher_no": wo.name, "warehouse": wo.wip_warehouse, "docstatus": 1},
			pluck="consumed_qty",
			order_by="creation",
		)
		self.assertEqual(consumed_qty, [2, 1])

	def make_transferred_batches(self, prefix, batch_qtys, transfer_qtys=None):
		transfer_qtys = transfer_qtys or batch_qtys
		production_item, rm_item = f"{prefix} FG", f"{prefix} RM"
		make_item(production_item, {"is_stock_item": 1})
		make_item(
			rm_item,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": f"{prefix}-.###",
				"create_new_batch": 1,
			},
		)
		make_bom(item=production_item, source_warehouse="Stores - _TC", raw_materials=[rm_item])
		wo = make_wo_order_test_record(
			item=production_item, qty=sum(transfer_qtys), source_warehouse="Stores - _TC"
		)

		batches = []
		for qty in batch_qtys:
			receipt = test_stock_entry.make_stock_entry(
				item_code=rm_item, target="Stores - _TC", qty=qty, basic_rate=100
			)
			batches.append(get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle))

		for qty in transfer_qtys:
			frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", qty)).submit()

		return wo, rm_item, batches

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_manufacture_consumes_batches_from_every_transfer(self):
		wo, rm_item, batches = self.make_transferred_batches("TST-TRB", [10, 5])

		for qty, expected in ((12, [(batches[0], 10), (batches[1], 2)]), (3, [(batches[1], 3)])):
			manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", qty))
			self.assertEqual(
				[(row.batch_no, row.qty) for row in manufacture.items if row.item_code == rm_item], expected
			)
			manufacture.submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_manufacture_splits_batches_from_one_transfer(self):
		wo, rm_item, batches = self.make_transferred_batches("TST-OTB", [10, 5], transfer_qtys=[15])

		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 15))
		self.assertEqual(
			[(row.batch_no, row.qty) for row in manufacture.items if row.item_code == rm_item],
			[(batches[0], 10), (batches[1], 5)],
		)
		manufacture.submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1, "allow_negative_stock": 0},
	)
	def test_manufacture_skips_batch_qty_reserved_by_other_vouchers(self):
		wo, rm_item, batches = self.make_transferred_batches("TST-RTB", [15, 10])
		make_wo_order_test_record(
			item=wo.production_item,
			qty=7,
			reserve_stock=1,
			skip_transfer=1,
			source_warehouse=wo.wip_warehouse,
		)

		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 15))
		self.assertEqual(
			[(row.batch_no, row.qty) for row in manufacture.items if row.item_code == rm_item],
			[(batches[0], 8), (batches[1], 7)],
		)
		manufacture.submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "auto_reserve_serial_and_batch": 1, "allow_negative_stock": 0},
	)
	def test_manufacture_keeps_batches_when_unreserved_qty_is_short(self):
		wo, rm_item, batches = self.make_transferred_batches("TST-SRB", [15, 10])
		make_wo_order_test_record(
			item=wo.production_item,
			qty=12,
			reserve_stock=1,
			skip_transfer=1,
			source_warehouse=wo.wip_warehouse,
		)

		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 15))
		self.assertEqual(
			[(row.batch_no, row.qty) for row in manufacture.items if row.item_code == rm_item],
			[(batches[0], 15)],
		)
		self.assertRaises(frappe.ValidationError, manufacture.submit)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_material_returns_net_off_transferred_materials(self):
		wo, _rm_item, batches = self.make_transferred_batches("TST-RTN", [4])
		close_work_order(wo.name, "Closed")

		first_return = make_stock_return_entry(wo.name)
		first_return.items[0].qty = 1
		first_return.submit()

		second_return = make_stock_return_entry(wo.name)
		self.assertEqual(
			[(row.s_warehouse, row.t_warehouse, row.batch_no, row.qty) for row in second_return.items],
			[(wo.wip_warehouse, "Stores - _TC", batches[0], 3)],
		)

	def test_manufacture_cannot_be_cancelled_below_the_disassembled_qty(self):
		rm_item = make_item("_Test Disassembled Cancel RM", {"is_stock_item": 1}).name
		fg_item = make_item("_Test Disassembled Cancel FG", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1)
		work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=2,
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
		)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=5, basic_rate=100
		)

		manufacture_entries = []
		for _qty in range(2):
			entry = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
			entry.submit()
			manufacture_entries.append(entry)

		frappe.get_doc(make_stock_entry(work_order.name, "Disassemble", 2)).submit()
		self.assertRaises(frappe.ValidationError, manufacture_entries[0].cancel)

	def test_manufacture_without_from_bom_keeps_the_work_order_qty(self):
		rm_item = make_item("_Test Without From BOM RM", {"is_stock_item": 1}).name
		fg_item = make_item("_Test Without From BOM FG", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2)
		work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=5,
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
		)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100
		)

		entry = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 5))
		entry.from_bom = 0
		entry.submit()

		self.assertEqual(entry.fg_completed_qty, 5)
		self.assertEqual(frappe.db.get_value("Work Order", work_order.name, "produced_qty"), 5)

	def test_return_is_capped_at_the_work_order_unconsumed_qty(self):
		work_order = make_wo_order_test_record(planned_start_date=now(), qty=2)
		for item_code in ("_Test Item", "_Test Item Home Desktop 100"):
			test_stock_entry.make_stock_entry(
				item_code=item_code, target="_Test Warehouse - _TC", qty=20, basic_rate=100
			)

		frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 2)).submit()
		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target=work_order.wip_warehouse, qty=10, basic_rate=100
		)
		close_work_order(work_order.name, "Closed")

		return_entry = make_stock_return_entry(work_order.name)
		row = next(d for d in return_entry.items if d.item_code == "_Test Item")
		row.qty += 10
		self.assertRaises(frappe.ValidationError, return_entry.save)

	def test_return_of_components_transferred_in_two_uoms(self):
		raw_material = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Kg",
				"uoms": [{"uom": "Box", "conversion_factor": 50}],
			}
		).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=finished_good, raw_materials=[raw_material], rm_qty=60)
		test_stock_entry.make_stock_entry(
			item_code=raw_material, target="_Test Warehouse - _TC", qty=100, basic_rate=10
		)
		work_order = make_wo_order_test_record(
			production_item=finished_good, bom_no=bom.name, qty=1, source_warehouse="_Test Warehouse - _TC"
		)

		for fg_qty, uom, conversion_factor, qty in ((1, "Box", 50, 1), (0, "Kg", 1, 10)):
			transfer = frappe.get_doc(
				make_stock_entry(work_order.name, "Material Transfer for Manufacture", 1)
			)
			transfer.fg_completed_qty = fg_qty
			transfer.items[0].update({"uom": uom, "conversion_factor": conversion_factor, "qty": qty})
			transfer.submit()
		close_work_order(work_order.name, "Closed")

		return_entry = make_stock_return_entry(work_order.name)
		return_entry.save()
		self.assertEqual(sum(row.transfer_qty for row in return_entry.items), 60)

	def test_return_of_components_transferred_in_another_uom(self):
		raw_material = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Kg",
				"uoms": [{"uom": "Box", "conversion_factor": 50}],
			}
		).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=finished_good, raw_materials=[raw_material], rm_qty=50)
		test_stock_entry.make_stock_entry(
			item_code=raw_material, target="_Test Warehouse - _TC", qty=100, basic_rate=10
		)
		work_order = make_wo_order_test_record(
			production_item=finished_good, bom_no=bom.name, qty=1, source_warehouse="_Test Warehouse - _TC"
		)

		transfer = frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 1))
		transfer.items[0].update({"uom": "Box", "conversion_factor": 50, "qty": 1})
		transfer.submit()
		close_work_order(work_order.name, "Closed")

		return_entry = make_stock_return_entry(work_order.name)
		return_entry.save()
		self.assertEqual(sum(row.transfer_qty for row in return_entry.items), 50)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_excess_transfer_check_uses_the_stock_uom_qty(self):
		rm_item = make_item(
			"_Test Excess Transfer UOM RM",
			{"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 50}]},
		).name
		fg_item = make_item("_Test Excess Transfer UOM FG", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=10)
		work_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=1, source_warehouse="_Test Warehouse - _TC"
		)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=100)

		transfer = frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 0))
		transfer.items[0].update({"qty": 1, "uom": "Box", "conversion_factor": 50})
		self.assertRaises(frappe.ValidationError, transfer.save)

	def test_operating_cost_of_an_operation_planned_on_a_workstation_type(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation
		from erpnext.manufacturing.doctype.workstation_type.test_workstation_type import (
			create_workstation_type,
		)

		workstation_type = create_workstation_type(
			workstation_type="_Test Costed Workstation Type",
			workstation_costs=[{"operating_component": "Rent", "operating_cost": 1200}],
		).name
		uncosted_type = create_workstation_type(workstation_type="_Test Uncosted Workstation Type").name
		workstations = {
			"_Test Costed Operation 2": make_workstation(
				workstation="_Test Costed Typed Workstation", workstation_type=workstation_type
			).name,
			"_Test Costed Operation 3": make_workstation(
				workstation="_Test Uncosted Typed Workstation",
				workstation_type=uncosted_type,
				hour_rate_rent=300,
			).name,
		}
		workstation = make_workstation(workstation="_Test Costed Workstation", hour_rate_rent=600).name
		make_operation(operation="_Test Costed Operation 1", workstation=workstation)
		make_operation(operation="_Test Costed Operation 2")
		make_operation(operation="_Test Costed Operation 3")

		rm_item = make_item("_Test Workstation Type Cost RM", {"is_stock_item": 1}).name
		fg_item = make_item("_Test Workstation Type Cost FG", {"is_stock_item": 1}).name
		bom = make_bom(
			item=fg_item, raw_materials=[rm_item], with_operations=1, currency="INR", do_not_submit=True
		)
		bom.append(
			"operations",
			{"operation": "_Test Costed Operation 1", "workstation": workstation, "time_in_mins": 6},
		)
		bom.append(
			"operations",
			{
				"operation": "_Test Costed Operation 2",
				"workstation_type": workstation_type,
				"time_in_mins": 6,
			},
		)
		bom.append(
			"operations",
			{"operation": "_Test Costed Operation 3", "workstation_type": uncosted_type, "time_in_mins": 6},
		)
		bom.submit()
		test_stock_entry.make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10)

		work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=10,
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
		)
		for index, job_card in enumerate(
			frappe.get_all("Job Card", {"work_order": work_order.name}, pluck="name", order_by="name")
		):
			job_card = frappe.get_doc("Job Card", job_card)
			job_card.workstation = job_card.workstation or workstations[job_card.operation]
			from_time = add_to_date("2024-04-01 08:00:00", hours=index)
			job_card.append(
				"time_logs",
				{"from_time": from_time, "to_time": add_to_date(from_time, minutes=60), "completed_qty": 10},
			)
			job_card.submit()

		manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 10))
		self.assertEqual(sum(row.amount for row in manufacture.additional_costs), 2100)

	def make_work_order_with_fractional_rm_share(self, rm_item, properties, receipts):
		"""Work Order for 3 of a BOM that needs 5 Nos of `rm_item`, with all 5 transferred."""
		rm_item = make_item(rm_item, {"is_stock_item": 1, "stock_uom": "Nos", **properties}).name
		fg_item = make_item("_Test Fraction FG", {"is_stock_item": 1, "stock_uom": "Nos"}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=5, quantity=3)
		for qty in receipts:
			test_stock_entry.make_stock_entry(
				item_code=rm_item, target="_Test Warehouse - _TC", qty=qty, basic_rate=100
			)
		work_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=3,
			source_warehouse="_Test Warehouse - _TC",
			stock_uom="Nos",
		)
		frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 3)).submit()
		return work_order, rm_item

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	def test_backflush_takes_serial_nos_for_the_rounded_qty(self):
		work_order, rm_item = self.make_work_order_with_fractional_rm_share(
			"_Test Fraction Serial RM", {"has_serial_no": 1, "serial_no_series": "TFSRM-.####"}, [5]
		)

		manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
		row = next(row for row in manufacture.items if row.item_code == rm_item)
		self.assertEqual(row.qty, 2)
		self.assertEqual(len(get_serial_nos(row.serial_no)), 2)
		manufacture.submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	def test_backflush_splits_batches_for_the_rounded_qty(self):
		work_order, rm_item = self.make_work_order_with_fractional_rm_share(
			"_Test Fraction Batch RM",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TFBRM-.####"},
			[1, 4],
		)

		manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
		rows = [row for row in manufacture.items if row.item_code == rm_item]
		self.assertEqual(len(rows), 2)
		self.assertEqual(sum(row.qty for row in rows), 2)
		manufacture.submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"backflush_raw_materials_based_on": "Material Transferred for Manufacture"}
	)
	def test_excess_transfer_check_follows_the_bom_backflush(self):
		rm_item = make_item("_Test Excess Transfer BOM Backflush RM", {"is_stock_item": 1}).name
		fg_item = make_item("_Test Excess Transfer BOM Backflush FG", {"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], backflush_based_on="BOM")
		work_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=10, source_warehouse="_Test Warehouse - _TC"
		)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=100)

		transfer = frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 0))
		transfer.items[0].qty = 15
		self.assertRaises(frappe.ValidationError, transfer.save)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "BOM", "validate_components_quantities_per_bom": 1},
	)
	def test_bom_component_check_compares_the_stock_qty(self):
		def make_manufacture(rm_props, fg_uom, bom_qty, wo_qty):
			rm_item = make_item(properties={"is_stock_item": 1, **rm_props}).name
			fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": fg_uom}).name
			bom = make_bom(item=fg_item, raw_materials=[rm_item], quantity=bom_qty)
			test_stock_entry.make_stock_entry(item_code=rm_item, target="_Test Warehouse - _TC", qty=10)
			work_order = make_wo_order_test_record(
				production_item=fg_item,
				bom_no=bom.name,
				qty=wo_qty,
				skip_transfer=1,
				source_warehouse="_Test Warehouse - _TC",
				stock_uom=fg_uom,
			)
			manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
			return manufacture, next(row for row in manufacture.items if row.item_code == rm_item)

		manufacture, row = make_manufacture(
			{"stock_uom": "Kg", "uoms": [{"uom": "Gram", "conversion_factor": 0.001}]}, "Kg", 1, 2
		)
		row.update({"uom": "Gram", "conversion_factor": 0.001, "qty": 1000})
		manufacture.save()

		# a stale conversion factor on a stock UOM row is reset to 1 before the check
		manufacture, row = make_manufacture({"stock_uom": "Kg"}, "Kg", 1, 2)
		row.update({"qty": 2, "conversion_factor": 0.5})
		self.assertRaises(frappe.ValidationError, manufacture.save)

		manufacture, row = make_manufacture({"stock_uom": "Nos"}, "Nos", 2, 4)
		self.assertEqual(row.qty, 1)
		manufacture.save()

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_negative_stock": 0},
	)
	def test_ledger_preview_ignores_own_work_order_reservation(self):
		from erpnext.controllers.ledger_preview import get_stock_ledger_preview

		production_item = "Test Preview Reservation FG"
		rm_item = "Test Preview Reservation RM"
		source_warehouse = "Stores - _TC"

		make_item(production_item, {"is_stock_item": 1})
		make_item(rm_item, {"is_stock_item": 1})
		make_bom(item=production_item, source_warehouse=source_warehouse, raw_materials=[rm_item])
		test_stock_entry.make_stock_entry(item_code=rm_item, target=source_warehouse, qty=20, basic_rate=100)

		wo = make_wo_order_test_record(
			item=production_item, qty=20, reserve_stock=1, source_warehouse=source_warehouse
		)
		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 20))
		transfer.insert()

		transfer.run_method("before_sl_preview")
		_, sl_data = get_stock_ledger_preview(transfer, frappe._dict(company=transfer.company))

		self.assertEqual(len(sl_data), 2)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1},
	)
	def test_unreserved_component_keeps_partially_reserved_status(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		production_item = "Test Unreserved Component FG"
		reserved_rm, unreserved_rm = "Test Reserved Component RM", "Test Unreserved Component RM"
		source_warehouse = "Stores - _TC"

		for item in (production_item, reserved_rm, unreserved_rm):
			make_item(item, {"is_stock_item": 1})

		make_bom(
			item=production_item,
			source_warehouse=source_warehouse,
			raw_materials=[reserved_rm, unreserved_rm],
		)
		make_stock_entry_test_record(item_code=reserved_rm, target=source_warehouse, qty=10, basic_rate=100)

		wo = make_wo_order_test_record(
			item=production_item, qty=10, reserve_stock=1, source_warehouse=source_warehouse
		)
		wo.reload()
		self.assertEqual(wo.status, "Stock Partially Reserved")

		make_stock_entry_test_record(item_code=unreserved_rm, target=source_warehouse, qty=10, basic_rate=100)
		make_stock_reservation_entries(wo.as_dict(), items=get_unreserved_items(wo), is_transfer=0)

		wo.reload()
		self.assertEqual(wo.status, "Stock Reserved")

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1},
	)
	def test_partial_reservation_records_full_voucher_qty(self):
		# Regression: a short reservation must keep voucher_qty as the full requirement.
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		production_item = "Test Partial Reservation FG"
		rm_item = "Test Partial Reservation RM"
		source_warehouse = "Stores - _TC"

		make_item(production_item, {"is_stock_item": 1})
		make_item(rm_item, {"is_stock_item": 1})

		make_bom(item=production_item, source_warehouse=source_warehouse, raw_materials=[rm_item])

		# Only 6 units on hand while the Work Order needs 10.
		make_stock_entry_test_record(item_code=rm_item, target=source_warehouse, qty=6, basic_rate=100)

		wo = make_wo_order_test_record(
			item=production_item,
			qty=10,
			reserve_stock=1,
			source_warehouse=source_warehouse,
		)

		sre = frappe.get_all(
			"Stock Reservation Entry",
			filters={"voucher_no": wo.name, "docstatus": 1},
			fields=["voucher_qty", "reserved_qty", "status"],
		)
		self.assertEqual(len(sre), 1)
		self.assertEqual(sre[0].reserved_qty, 6)
		self.assertEqual(sre[0].voucher_qty, 10)
		self.assertEqual(sre[0].status, "Partially Reserved")

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1},
	)
	def test_top_up_reservation_records_full_voucher_qty(self):
		wo = make_partially_reserved_work_order("Test Top Up Reservation RM")

		make_stock_reservation_entries(wo.as_dict(), items=get_unreserved_items(wo), is_transfer=0)

		reservations = frappe.get_all(
			"Stock Reservation Entry",
			filters={"voucher_no": wo.name, "docstatus": 1},
			fields=["reserved_qty", "voucher_qty"],
			order_by="creation",
		)
		self.assertEqual([(row.reserved_qty, row.voucher_qty) for row in reservations], [(4, 10), (6, 10)])

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1, "auto_reserve_serial_and_batch": 1},
	)
	def test_batch_reservation_cannot_exceed_required_qty(self):
		wo = make_partially_reserved_work_order(
			"Test Repeated Batch Reservation RM",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TST-REP-RES-.###"},
		)
		items = get_unreserved_items(wo)

		make_stock_reservation_entries(wo.as_dict(), items=items, is_transfer=0)
		self.assertRaises(
			frappe.ValidationError, make_stock_reservation_entries, wo.as_dict(), items=items, is_transfer=0
		)

		reserved_qty = frappe.get_all(
			"Stock Reservation Entry",
			filters={"voucher_no": wo.name, "docstatus": 1},
			pluck="reserved_qty",
			order_by="creation",
		)
		self.assertEqual(reserved_qty, [4, 6])

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1},
	)
	def test_reservation_counts_qty_transferred_and_consumed(self):
		wo = make_partially_reserved_work_order("Test WIP Reservation Top Up RM")
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 4)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 4)).submit()
		items = get_unreserved_items(wo)
		items[0]["required_qty"] = 6

		self.assertRaises(
			frappe.ValidationError,
			make_stock_reservation_entries,
			wo.as_dict(),
			items=[{**items[0], "required_qty": 10}],
			is_transfer=0,
		)

		make_stock_reservation_entries(wo.as_dict(), items=items, is_transfer=0)
		self.assertEqual(
			frappe.db.get_value("Work Order Item", items[0]["work_order_item"], "stock_reserved_qty"), 6
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reservation_counts_qty_transferred_without_reservation(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 10}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=30, basic_rate=10
		)
		wo = make_review_work_order(fg_item, bom.name, 10, reserve_stock=0)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 4)).submit()
		items = get_unreserved_items(wo)

		self.assertRaises(
			frappe.ValidationError, make_stock_reservation_entries, wo.as_dict(), items=items, is_transfer=0
		)

		make_stock_reservation_entries(wo.as_dict(), items=[{**items[0], "required_qty": 6}], is_transfer=0)
		wo.reload()
		self.assertEqual(wo.required_items[0].stock_reserved_qty, 6)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"enable_stock_reservation": 1, "allow_partial_reservation": 1},
	)
	def test_reservation_counts_qty_reserved_in_other_warehouses(self):
		rm_item = "Test Other Warehouse Reservation RM"
		other_warehouse = "_Test Warehouse 2 - _TC"
		wo = make_partially_reserved_work_order(rm_item)
		test_stock_entry.make_stock_entry(item_code=rm_item, target=other_warehouse, qty=10, basic_rate=100)
		items = [{**row, "warehouse": other_warehouse} for row in get_unreserved_items(wo)]

		self.assertRaises(
			frappe.ValidationError,
			make_stock_reservation_entries,
			wo.as_dict(),
			items=[{**items[0], "required_qty": 10}],
			is_transfer=0,
		)

		make_stock_reservation_entries(wo.as_dict(), items=items, is_transfer=0)
		wo.reload()
		self.assertEqual(wo.required_items[0].stock_reserved_qty, 10)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_auto_stock_reservation_for_batched_raw_material(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		frappe.db.set_single_value("Stock Settings", "auto_reserve_serial_and_batch", 1)

		production_item = "Test Stock Reservation FG 3"
		rm_item = "Test Stock Reservation RM 3"
		source_warehouse = "Stores - _TC"

		make_item(production_item, {"is_stock_item": 1})
		make_item(
			rm_item,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "TST-BATCH-RES-.###",
				"create_new_batch": 1,
			},
		)

		bom = make_bom(
			item=production_item,
			source_warehouse=source_warehouse,
			raw_materials=[rm_item],
			operating_cost_per_bom_quantity=100,
			do_not_submit=True,
		)

		itemwise_batches = frappe._dict()
		for row in bom.exploded_items:
			se = make_stock_entry_test_record(
				item_code=row.item_code,
				target=source_warehouse,
				qty=10,
				basic_rate=100,
			)

			itemwise_batches[row.item_code] = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		wo = make_wo_order_test_record(
			item=production_item,
			qty=10,
			reserve_stock=1,
			source_warehouse=source_warehouse,
		)

		self.assertTrue(frappe.get_all("Stock Reservation Entry", filters={"voucher_no": wo.name}))

		for row in frappe.get_all("Stock Reservation Entry", filters={"voucher_no": wo.name}):
			reservation_entry = frappe.get_doc("Stock Reservation Entry", row.name)
			self.assertTrue(reservation_entry.has_batch_no)
			self.assertTrue(reservation_entry.sb_entries)

		for row in bom.exploded_items:
			make_stock_entry_test_record(
				item_code=row.item_code,
				target=source_warehouse,
				qty=10,
				basic_rate=100,
			)

		transfer_entry = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		transfer_entry.save()
		transfer_entry.submit()

		for row in transfer_entry.items:
			batch_no = get_batch_from_bundle(row.serial_and_batch_bundle)
			self.assertEqual(batch_no, itemwise_batches[row.item_code])

	def test_work_order_valuation_auto_pick(self):
		fg_item = "Test FG Item For Non Transfer Item Batch"
		rm_item = "Test RM Item For Non Transfer Item Batch"

		make_item(fg_item, {"is_stock_item": 1})
		make_item(
			rm_item,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TST-BATCH-NTI-.###",
			},
		)

		source_warehouse = "_Test Warehouse - _TC"
		wip_warehouse = "Stores - _TC"
		finished_goods_warehouse = create_warehouse("_Test Finished Goods Warehouse", company="_Test Company")

		batches = make_stock_in_entries_and_get_batches(rm_item, source_warehouse, wip_warehouse)

		if not frappe.db.get_value("BOM", {"item": fg_item}):
			make_bom(item=fg_item, raw_materials=[rm_item])

		wo = make_wo_order_test_record(
			item=fg_item,
			qty=5,
			source_warehouse=source_warehouse,
			wip_warehouse=wip_warehouse,
			fg_warehouse=finished_goods_warehouse,
		)

		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 5))
		stock_entry.items[0].batch_no = batches[1]
		stock_entry.items[0].use_serial_batch_fields = 1
		stock_entry.submit()
		stock_entry.reload()

		self.assertEqual(stock_entry.items[0].valuation_rate, 200)

		original_value = frappe.db.get_single_value(
			"Stock Settings", "auto_create_serial_and_batch_bundle_for_outward"
		)
		original_based_on = frappe.db.get_single_value("Stock Settings", "pick_serial_and_batch_based_on")

		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 1)
		frappe.db.set_single_value("Stock Settings", "pick_serial_and_batch_based_on", "Expiry")

		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5))
		stock_entry.items[0].use_serial_batch_fields = 1
		stock_entry.submit()
		stock_entry.reload()

		batch_no = get_batch_from_bundle(stock_entry.items[0].serial_and_batch_bundle)
		self.assertEqual(batch_no, batches[1])
		self.assertEqual(stock_entry.items[0].valuation_rate, 200)
		self.assertEqual(stock_entry.items[1].valuation_rate, 200)

		frappe.db.set_single_value(
			"Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", original_value
		)
		frappe.db.set_single_value("Stock Settings", "pick_serial_and_batch_based_on", original_based_on)

	def test_operations_time_planning_calculation(self):
		from erpnext.manufacturing.doctype.routing.test_routing import create_routing, setup_operations

		operations = [
			{"operation": "Test Operation A", "workstation": "Test Workstation A", "time_in_mins": 1},
			{"operation": "Test Operation B", "workstation": "Test Workstation A", "time_in_mins": 4},
			{"operation": "Test Operation C", "workstation": "Test Workstation A", "time_in_mins": 3},
			{"operation": "Test Operation D", "workstation": "Test Workstation A", "time_in_mins": 2},
		]
		setup_operations(operations)
		routing_doc = create_routing(routing_name="Testing Route", operations=operations)
		bom = make_bom(
			item="_Test FG Item", raw_materials=["_Test Item"], with_operations=1, routing=routing_doc.name
		)

		wo = make_wo_order_test_record(
			item="_Test FG Item",
			bom_no=bom.name,
			qty=5,
			source_warehouse="_Test Warehouse 1 - _TC",
			skip_transfer=1,
			fg_warehouse="_Test Warehouse 2 - _TC",
		)

		wo = frappe.copy_doc(wo)
		wo.operations[3].sequence_id = None

		# Test 1 : If any one operation does not have sequence ID then error will be thrown
		self.assertRaises(frappe.ValidationError, wo.submit)

		for op in wo.operations:
			op.sequence_id = None
		wo.submit()

		# Test 2 : If none of the operations have sequence ID then they will be sequenced as per their idx
		for op in wo.operations:
			self.assertEqual(op.sequence_id, op.idx)

		wo = frappe.copy_doc(wo)
		wo.operations[0].sequence_id = 2

		# Test 3 : Sequence IDs should not miss the correct sequence of numbers
		self.assertRaises(frappe.ValidationError, wo.submit)

		wo.operations[1].sequence_id = 1

		# Test 4 : Sequence IDs should be in the correct ascending order
		self.assertRaises(frappe.ValidationError, wo.submit)

		workstation = frappe.get_doc("Workstation", "Test Workstation A")
		workstation.production_capacity = 4
		workstation.save()
		wo = frappe.copy_doc(wo)
		wo.operations[0].sequence_id = 1
		wo.operations[1].sequence_id = 2
		wo.operations[2].sequence_id = 2
		wo.operations[3].sequence_id = 3
		wo.submit()

		# Test 5 : If two operations have the same sequence ID then the next operation will start 10 mins after the longest previous operation ends
		self.assertEqual(
			wo.operations[3].planned_start_time, add_to_date(wo.operations[1].planned_end_time, minutes=10)
		)

	def test_allow_additional_material_transfer(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		frappe.db.set_single_value("Manufacturing Settings", "transfer_extra_materials_percentage", 50)
		wo_order = make_wo_order_test_record(planned_start_date=now(), qty=2)
		for row in wo_order.required_items:
			make_stock_entry_test_record(
				item_code=row.item_code,
				target=row.source_warehouse,
				qty=row.required_qty * 2,
				basic_rate=100,
			)

		stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 2))
		stock_entry.insert()
		stock_entry.submit()

		wo_order.reload()
		self.assertEqual(wo_order.material_transferred_for_manufacturing, 2)

		stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 1))
		stock_entry.insert()
		stock_entry.submit()

		wo_order.reload()
		self.assertEqual(wo_order.material_transferred_for_manufacturing, 3)
		frappe.db.set_single_value("Manufacturing Settings", "transfer_extra_materials_percentage", 0)

	def test_req_qty_clamping_in_manufacture_entry(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		fg_item = "Test Unconsumed RM FG Item"
		rm_item_1 = "Test Unconsumed RM Item 1"
		rm_item_2 = "Test Unconsumed RM Item 2"

		source_warehouse = "_Test Warehouse - _TC"
		wip_warehouse = "Stores - _TC"
		fg_warehouse = create_warehouse("_Test Finished Goods Warehouse", company="_Test Company")

		make_item(fg_item, {"is_stock_item": 1})
		make_item(rm_item_1, {"is_stock_item": 1})
		make_item(rm_item_2, {"is_stock_item": 1})

		# create a BOM: 1 FG = 1 RM1 + 1 RM2
		bom = make_bom(
			item=fg_item,
			source_warehouse=source_warehouse,
			raw_materials=[rm_item_1, rm_item_2],
			operating_cost_per_bom_quantity=1,
			do_not_submit=True,
		)

		for row in bom.exploded_items:
			make_stock_entry_test_record(
				item_code=row.item_code,
				target=source_warehouse,
				qty=100,
				basic_rate=100,
			)

		wo = make_wo_order_test_record(
			item=fg_item,
			qty=50,
			source_warehouse=source_warehouse,
			wip_warehouse=wip_warehouse,
		)
		wo.submit()

		# first partial transfer & manufacture (6 units)
		se_transfer_1 = frappe.get_doc(
			make_stock_entry(wo.name, "Material Transfer for Manufacture", 6, wip_warehouse)
		)
		se_transfer_1.insert()
		se_transfer_1.submit()

		stock_entry_1 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 6, fg_warehouse))

		# remove rm_2 from the items to simulate unconsumed RM scenario
		stock_entry_1.items = [row for row in stock_entry_1.items if row.item_code != rm_item_2]
		stock_entry_1.save()
		stock_entry_1.submit()

		wo.reload()

		se_transfer_2 = frappe.get_doc(
			make_stock_entry(wo.name, "Material Transfer for Manufacture", 20, wip_warehouse)
		)
		se_transfer_2.insert()
		se_transfer_2.submit()

		stock_entry_2 = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 20, fg_warehouse))

		# validate rm_item_2 quantity is clamped correctly (per-unit BOM = 1 → max 20)
		for row in stock_entry_2.items:
			if row.item_code == rm_item_2:
				self.assertLessEqual(row.qty, 20)
				self.assertGreaterEqual(row.qty, 0)

	def test_overproduction_allowed_qty(self):
		"""Test overproduction allowed qty in work order"""
		allow_overproduction("overproduction_percentage_for_work_order", 50)

		wo_order = make_wo_order_test_record(planned_start_date=now(), qty=10)

		test_stock_entry.make_stock_entry(
			item_code="_Test Item", target="Stores - _TC", qty=100, basic_rate=100
		)
		test_stock_entry.make_stock_entry(
			item_code="_Test Item Home Desktop 100",
			target="_Test Warehouse - _TC",
			qty=100,
			basic_rate=1000.0,
		)

		mt_stock_entry = frappe.get_doc(
			make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 10)
		)
		mt_stock_entry.submit()

		fg_stock_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 10))
		fg_stock_entry.items[2].qty = 15
		fg_stock_entry.fg_completed_qty = 15
		fg_stock_entry.submit()

		wo_order.reload()

		self.assertEqual(wo_order.produced_qty, 15)
		self.assertEqual(wo_order.status, "Completed")

		allow_overproduction("overproduction_percentage_for_work_order", 0)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reserved_serial_batch(self):
		raw_materials = []
		for item_code, properties in {
			"Test Reserved FG Item": {"is_stock_item": 1},
			"Test Reserved Serial Item": {"has_serial_no": 1, "serial_no_series": "TSNN-RSI-.####"},
			"Test Reserved Batch Item": {
				"has_batch_no": 1,
				"batch_number_series": "BCH-RBI-.####",
				"create_new_batch": 1,
			},
			"Test Reserved Serial Batch Item": {
				"has_serial_no": 1,
				"serial_no_series": "TSNB-RSBI-.####",
				"has_batch_no": 1,
				"batch_number_series": "BCH-RSBI-.####",
				"create_new_batch": 1,
			},
		}.items():
			make_item(item_code, properties=properties)
			if item_code != "Test Reserved FG Item":
				raw_materials.append(item_code)
				test_stock_entry.make_stock_entry(
					item_code=item_code,
					target="Stores - _TC",
					qty=5,
					basic_rate=100,
				)

		original_auto_reserve = frappe.db.get_single_value("Stock Settings", "auto_reserve_serial_and_batch")
		original_backflush = frappe.db.get_single_value(
			"Manufacturing Settings", "backflush_raw_materials_based_on"
		)
		frappe.db.set_single_value(
			"Manufacturing Settings",
			"backflush_raw_materials_based_on",
			"Material Transferred for Manufacture",
		)
		frappe.db.set_single_value("Stock Settings", "auto_reserve_serial_and_batch", 1)

		make_bom(
			item="Test Reserved FG Item",
			source_warehouse="Stores - _TC",
			raw_materials=raw_materials,
		)

		wo = make_wo_order_test_record(
			item="Test Reserved FG Item",
			qty=5,
			source_warehouse="Stores - _TC",
			reserve_stock=1,
		)

		_reserved_item = get_reserved_entries(wo.name)
		for key, value in _reserved_item.items():
			self.assertEqual(key[1], "Stores - _TC")
			self.assertEqual(value.reserved_qty, 5)
			if value.serial_nos:
				self.assertEqual(len(value.serial_nos), 5)

			if value.batch_nos:
				self.assertEqual(sum(value.batch_nos.values()), 5)

		# Transfer 5 qty
		mt_stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 5))
		mt_stock_entry.submit()

		for row in mt_stock_entry.items:
			value = _reserved_item[(row.item_code, row.s_warehouse)]
			self.assertEqual(row.qty, value.reserved_qty)
			if value.serial_nos:
				serial_nos = get_serial_nos_from_bundle(row.serial_and_batch_bundle)
				self.assertEqual(sorted(serial_nos), sorted(value.serial_nos))

			if value.batch_nos:
				self.assertIn(row.batch_no, value.batch_nos)

		_before_reserved_item = get_reserved_entries(wo.name, mt_stock_entry.items[0].t_warehouse)

		# Manufacture 2 qty
		fg_stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 2))
		fg_stock_entry.submit()

		for row in fg_stock_entry.items:
			if not row.s_warehouse:
				continue

			value = _before_reserved_item[(row.item_code, row.s_warehouse)]
			if row.serial_no:
				serial_nos = get_serial_nos_from_bundle(row.serial_and_batch_bundle)
				for sn in serial_nos:
					self.assertIn(sn, value.serial_nos)
					value.serial_nos.remove(sn)

			if row.batch_no:
				self.assertIn(row.batch_no, value.batch_nos)
				value.batch_nos[row.batch_no] -= row.qty
				if row.serial_no:
					sns = get_serial_nos_from_bundle(row.serial_and_batch_bundle)
					for sn in sns:
						self.assertIn(sn, value.serial_batches[row.batch_no])
						value.serial_batches[row.batch_no].remove(sn)

		# Manufacture 3 qty
		fg_stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3))
		fg_stock_entry.submit()

		for row in fg_stock_entry.items:
			if not row.s_warehouse:
				continue

			value = _before_reserved_item[(row.item_code, row.s_warehouse)]

			if row.serial_no:
				serial_nos = get_serial_nos_from_bundle(row.serial_and_batch_bundle)
				self.assertEqual(sorted(serial_nos), sorted(value.serial_nos))

			if row.batch_no:
				self.assertIn(row.batch_no, value.batch_nos)
				self.assertEqual(value.batch_nos[row.batch_no], row.qty)
				if row.serial_no:
					sns = get_serial_nos_from_bundle(row.serial_and_batch_bundle)
					self.assertEqual(sorted(sns), sorted(value.serial_batches[row.batch_no]))

		frappe.db.set_single_value(
			"Manufacturing Settings", "backflush_raw_materials_based_on", original_backflush
		)
		frappe.db.set_single_value("Stock Settings", "auto_reserve_serial_and_batch", original_auto_reserve)

	def test_phantom_bom_item_not_in_additional_cost(self):
		"""Test that phantom BOMs are not added to additional costs,
		but regular non-stock items in the FG BOM are added."""

		from erpnext.stock.doctype.item.test_item import make_item

		# Create items:
		# - FG Item (stock item)
		# - Phantom sub-assembly (non-stock item to be phantom)
		# - Phantom RM (stock item - component of phantom BOM)
		# - Packing Material (non-stock item - directly in FG BOM)
		# - Regular RM (stock item - directly in FG BOM)

		fg_item = make_item(
			"Test FG Item For Phantom Non Stock",
			{"is_stock_item": 1, "valuation_rate": 100},
		).name

		phantom_item = make_item(
			"Test Phantom Sub Assembly Non Stock",
			{"is_stock_item": 0, "valuation_rate": 0},
		).name

		phantom_rm = make_item(
			"Test Phantom RM Item",
			{"is_stock_item": 1, "valuation_rate": 200},
		).name

		packing_material = make_item(
			"Test Packing Material Non Stock",
			{"is_stock_item": 0, "valuation_rate": 150},
		).name

		regular_rm = make_item(
			"Test Regular RM Stock Item",
			{"is_stock_item": 1, "valuation_rate": 100},
		).name

		# Create price list entries for non-stock items
		price_list = "_Test Price List India"
		for item_code, rate in [
			(phantom_item, 500),
			(phantom_rm, 200),
			(packing_material, 150),
		]:
			if not frappe.db.get_value("Item Price", {"item_code": item_code, "price_list": price_list}):
				frappe.get_doc(
					{
						"doctype": "Item Price",
						"item_code": item_code,
						"price_list_rate": rate,
						"price_list": price_list,
					}
				).insert(ignore_permissions=True)

		# Create Phantom BOM (for the phantom sub-assembly)
		phantom_bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": phantom_item,
				"is_default": 1,
				"is_active": 1,
				"is_phantom_bom": 1,  # Mark as phantom BOM
				"currency": "INR",
				"quantity": 1,
				"company": "_Test Company",
				"rm_cost_as_per": "Price List",
				"buying_price_list": price_list,
			}
		)
		phantom_bom.append(
			"items",
			{
				"item_code": phantom_rm,
				"qty": 1,
				"rate": 200,
			},
		)
		phantom_bom.insert()
		phantom_bom.submit()

		# Create FG BOM with phantom item, packing material, and regular RM
		fg_bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"is_default": 1,
				"is_active": 1,
				"currency": "INR",
				"quantity": 1,
				"company": "_Test Company",
				"rm_cost_as_per": "Price List",
				"buying_price_list": price_list,
			}
		)

		# Add phantom item (will be marked as is_phantom_item based on is_phantom_bom)
		fg_bom.append(
			"items",
			{
				"item_code": phantom_item,
				"qty": 1,
				"rate": 200,
				"bom_no": phantom_bom.name,
			},
		)

		# Add packing material (non-stock, directly in FG BOM)
		fg_bom.append(
			"items",
			{
				"item_code": packing_material,
				"qty": 1,
				"rate": 150,
			},
		)

		# Add regular RM (stock item)
		fg_bom.append(
			"items",
			{
				"item_code": regular_rm,
				"qty": 1,
				"rate": 100,
			},
		)

		fg_bom.insert()
		fg_bom.submit()

		# Ensure stock
		test_stock_entry.make_stock_entry(
			item_code=regular_rm,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
		)

		test_stock_entry.make_stock_entry(
			item_code=phantom_rm,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=200,
		)

		# Create work order
		wo = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=fg_bom.name,
			qty=1,
			source_warehouse="_Test Warehouse - _TC",
			skip_transfer=1,
		)

		# Manufacture
		se_manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1))
		se_manufacture.insert()

		# Verify additional costs
		self.assertTrue(se_manufacture.additional_costs, "Additional costs should not be empty")
		total_additional_cost = sum(row.amount for row in se_manufacture.additional_costs)

		self.assertEqual(
			total_additional_cost,
			150,  # only packing material; phantom RM excluded
			f"Additional cost should be 150 (packing material only), got {total_additional_cost}",
		)

		self.assertEqual(
			se_manufacture.total_outgoing_value,
			300,  # 100 (regular RM) + 200 (phantom RM)
			f"Total outgoing value should be 300, got {se_manufacture.total_outgoing_value}",
		)

		self.assertEqual(
			se_manufacture.total_incoming_value,
			450,  # 300 (RM total) + 150 (packing material)
			f"Total incoming value should be 450, got {se_manufacture.total_incoming_value}",
		)

	def test_phantom_bom_explosion(self):
		from erpnext.manufacturing.doctype.bom.test_bom import create_tree_for_phantom_bom_tests

		expected = create_tree_for_phantom_bom_tests()

		wo = make_wo_order_test_record(item="Top Level Parent")
		self.assertEqual([item.item_code for item in wo.required_items], expected)

	def test_reserved_qty_for_pp_with_extra_material_transfer(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import (
			make_stock_entry as make_stock_entry_test_record,
		)

		rm_item_code = make_item(
			"_Test Reserved Qty PP Item",
			{
				"is_stock_item": 1,
			},
		).name

		fg_item_code = make_item(
			"_Test Reserved Qty PP FG Item",
			{
				"is_stock_item": 1,
			},
		).name

		make_stock_entry_test_record(
			item_code=rm_item_code, target="_Test Warehouse - _TC", qty=10, basic_rate=100
		)

		make_bom(
			item=fg_item_code,
			raw_materials=[rm_item_code],
		)

		wo_order = make_wo_order_test_record(
			item=fg_item_code,
			qty=1,
			source_warehouse="_Test Warehouse - _TC",
			skip_transfer=0,
			target_warehouse="_Test Warehouse - _TC",
		)

		bin1_at_completion = get_bin(rm_item_code, "_Test Warehouse - _TC")
		self.assertEqual(bin1_at_completion.reserved_qty_for_production, 1)

		s = frappe.get_doc(make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 1))
		s.items[0].qty += 2  # extra material transfer
		s.submit()

		bin1_at_completion = get_bin(rm_item_code, "_Test Warehouse - _TC")

		self.assertEqual(bin1_at_completion.reserved_qty_for_production, 0)

	def test_operating_time(self):
		workstation = make_workstation(workstation="Test Workstation for Operating Time")
		raw_material = make_item(item_code="Raw Material 1", properties={"is_stock_item": 1})
		subassembly_item = make_item(item_code="Subassembly Item", properties={"is_stock_item": 1})
		subassembly_bom = make_bom(
			item=subassembly_item.name,
			quantity=5,
			raw_materials=[raw_material.name],
			rm_qty=25,
			with_operations=1,
			do_not_submit=True,
		)
		subassembly_operation = make_operation(operation="Subassembly Operation")
		subassembly_bom.append(
			"operations",
			{
				"operation": subassembly_operation.name,
				"time_in_mins": 60,
				"workstation": workstation.name,
			},
		)
		subassembly_bom.save()
		subassembly_bom.submit()

		fg_item = make_item(item_code="FG Item", properties={"is_stock_item": 1})
		fg_bom = make_bom(
			item=fg_item.name,
			quantity=50,
			raw_materials=[subassembly_item.name],
			rm_qty=3,
			with_operations=1,
			do_not_submit=True,
		)
		fg_operation = make_operation(operation="FG Operation")
		fg_operation.create_job_card_based_on_batch_size = 1
		fg_operation.batch_size = 25
		fg_operation.save()
		fg_bom.append(
			"operations",
			{
				"operation": fg_operation.name,
				"batch_size": fg_operation.batch_size,
				"time_in_mins": 60,
				"workstation": workstation.name,
			},
		)
		fg_bom.items[0].do_not_explode = 0
		fg_bom.items[0].bom_no = subassembly_bom.name
		fg_bom.save()
		fg_bom.submit()
		self.assertEqual(fg_bom.operations[0].batch_size, 25)

		wo_order = make_wo_order_test_record(
			item=fg_item.name,
			qty=100,
			use_multi_level_bom=1,
		)
		self.assertEqual(wo_order.operations[0].time_in_mins, 72)
		self.assertEqual(wo_order.operations[1].time_in_mins, 240)

	def test_backflush_based_on_in_bom(self):
		raw_material_1 = make_item(item_code="BOM RM 1", properties={"is_stock_item": 1}).name
		raw_material_2 = make_item(item_code="BOM RM 2", properties={"is_stock_item": 1}).name
		fg_item = make_item(item_code="BOM FG 1", properties={"is_stock_item": 1}).name

		frappe.db.set_single_value("Manufacturing Settings", "backflush_raw_materials_based_on", "BOM")

		backflush_based_on = frappe.db.get_single_value(
			"Manufacturing Settings", "backflush_raw_materials_based_on"
		)
		self.assertEqual(backflush_based_on, "BOM")

		for item_code in [raw_material_1, raw_material_2]:
			test_stock_entry.make_stock_entry(
				item_code=item_code, target="Stores - _TC", qty=1, basic_rate=100
			)

		bom = make_bom(
			item=fg_item,
			quantity=1,
			raw_materials=[raw_material_1],
			backflush_based_on="Material Transferred for Manufacture",
		)

		wo_order = make_wo_order_test_record(item=fg_item, qty=1, source_warehouse="Stores - _TC")

		self.assertEqual(bom.name, wo_order.bom_no)
		backflush_based_on = frappe.db.get_value("BOM", wo_order.bom_no, "backflush_based_on")
		self.assertEqual(backflush_based_on, "Material Transferred for Manufacture")

		material_transfer_entry = frappe.get_doc(
			make_stock_entry(wo_order.name, "Material Transfer for Manufacture", 1)
		)
		material_transfer_entry.save()

		# Add second raw material in the material transfer entry which is not in the BOM to simulate backflush based on material transfer scenario
		material_transfer_entry.append(
			"items",
			{
				"item_code": raw_material_2,
				"item_name": raw_material_2,
				"item_group": frappe.get_value("Item", raw_material_2, "item_group"),
				"uom": frappe.get_value("Item", raw_material_2, "stock_uom"),
				"conversion_factor": 1,
				"s_warehouse": "Stores - _TC",
				"t_warehouse": material_transfer_entry.items[0].t_warehouse,
				"qty": 1,
			},
		)

		material_transfer_entry.submit()
		manufacture_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 1))
		manufacture_entry.save()

		self.assertEqual(len(manufacture_entry.items), 3)
		for row in manufacture_entry.items:
			if row.s_warehouse:
				self.assertIn(row.item_code, [raw_material_1, raw_material_2])

	def test_non_stock_items_shown_in_work_order(self):
		"""Non stock, non phantom raw materials should appear in non_stock_items with scaled qty & amount."""
		fg_item = make_item("_Test WO Non Stock FG", {"is_stock_item": 1}).name
		stock_rm = make_item(
			"_Test WO Non Stock - Stock RM", {"is_stock_item": 1, "valuation_rate": 100}
		).name
		non_stock_rm = make_item(
			"_Test WO Non Stock - Non Stock RM", {"is_stock_item": 0, "valuation_rate": 7}
		).name

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"currency": "INR",
				"quantity": 8,
				"company": "_Test Company",
			}
		)
		bom.append("items", {"item_code": stock_rm, "qty": 5})
		bom.append("items", {"item_code": non_stock_rm, "qty": 3})
		bom.insert()
		bom.submit()

		wo_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=20, skip_transfer=1, do_not_save=True
		)

		non_stock_items = wo_order.non_stock_items
		# only the non stock, non phantom item is shown; the stock item is excluded
		self.assertEqual(len(non_stock_items), 1)
		row = non_stock_items[0]
		self.assertEqual(row.item_code, non_stock_rm)
		# qty = (bom_item_qty / bom_qty) * wo_qty = (3 / 8) * 20 = 7.5
		self.assertEqual(flt(row.qty, 6), 7.5)
		# amount = base_rate * qty = 7 * 7.5 = 52.5
		self.assertEqual(flt(row.amount, 6), 52.5)

	def test_secondary_items_from_bom_without_manufacture_entry(self):
		"""Without any manufacture entry, secondary items are derived from the BOM with scaled qty & amount."""
		fg_item = make_item("_Test WO Sec BOM FG", {"is_stock_item": 1}).name
		stock_rm = make_item("_Test WO Sec BOM RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		scrap_item = make_item("_Test WO Sec BOM Scrap", {"is_stock_item": 1, "valuation_rate": 0}).name

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"currency": "INR",
				"quantity": 8,
				"company": "_Test Company",
			}
		)
		bom.append("items", {"item_code": stock_rm, "qty": 2})
		bom.append(
			"secondary_items",
			{
				"secondary_item_type": "Scrap",
				"item_code": scrap_item,
				"item_name": scrap_item,
				"qty": 3,
				"cost_allocation_per": 25,
				"valuation_type": "% of Component Cost",
				"process_loss_per": 0,
			},
		)
		bom.insert()
		bom.submit()
		# cost = raw_material_cost * (cost_allocation_per / 100) = 200 * 0.25 = 50
		self.assertEqual(flt(bom.secondary_items[0].cost, 6), 50.0)

		wo_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=20, skip_transfer=1
		)

		secondary_items = wo_order.secondary_items
		self.assertEqual(len(secondary_items), 1)
		row = secondary_items[0]
		self.assertEqual(row.item_code, scrap_item)
		self.assertEqual(row.secondary_item_type, "Scrap")
		# data is fetched from the BOM (carries bom_qty)
		self.assertEqual(flt(row.bom_qty), 8.0)
		# qty = (bom_secondary_qty / bom_qty) * wo_qty = (3 / 8) * 20 = 7.5
		self.assertEqual(flt(row.qty, 6), 7.5)
		# amount = (cost / bom_qty) * wo_qty = (50 / 8) * 20 = 125
		self.assertEqual(flt(row.amount, 6), 125.0)

	def test_secondary_items_reflect_manufacture_entry(self):
		"""Once a manufacture entry exists, secondary items reflect what was generated, not the BOM."""
		fg_item = make_item("_Test WO Sec SE FG", {"is_stock_item": 1}).name
		stock_rm = make_item("_Test WO Sec SE RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		scrap_item = make_item("_Test WO Sec SE Scrap", {"is_stock_item": 1, "valuation_rate": 0}).name

		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": fg_item,
				"currency": "INR",
				"quantity": 8,
				"company": "_Test Company",
			}
		)
		bom.append("items", {"item_code": stock_rm, "qty": 2})
		bom.append(
			"secondary_items",
			{
				"secondary_item_type": "Scrap",
				"item_code": scrap_item,
				"item_name": scrap_item,
				"qty": 3,
				"cost_allocation_per": 25,
				"valuation_type": "% of Component Cost",
				"process_loss_per": 0,
			},
		)
		bom.insert()
		bom.submit()

		wo_order = make_wo_order_test_record(
			production_item=fg_item,
			bom_no=bom.name,
			qty=20,
			skip_transfer=1,
			source_warehouse="_Test Warehouse - _TC",
		)

		# before any manufacture entry, data comes from the BOM
		self.assertEqual(flt(wo_order.secondary_items[0].qty, 6), 7.5)

		# make raw material available and manufacture a partial quantity
		test_stock_entry.make_stock_entry(
			item_code=stock_rm, target="_Test Warehouse - _TC", qty=100, basic_rate=100
		)
		manufacture_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 8))
		manufacture_entry.submit()

		generated_row = next(row for row in manufacture_entry.items if row.secondary_item_type == "Scrap")

		wo_order.reload()
		secondary_items = wo_order.secondary_items
		self.assertEqual(len(secondary_items), 1)
		row = secondary_items[0]
		# now sourced from the manufacture entry, not the BOM
		self.assertIsNone(row.get("bom_qty"))
		self.assertEqual(row.item_code, scrap_item)
		self.assertEqual(flt(row.qty, 6), flt(generated_row.qty, 6))
		self.assertEqual(flt(row.amount, 6), flt(generated_row.amount, 6))
		# generated qty (3.0 for 8 units) differs from the BOM-scaled qty (7.5 for 20 units)
		self.assertEqual(flt(row.qty, 6), 3.0)

	def test_transferred_qty_not_misattributed_between_item_and_its_substitute(self):
		"""When one item is transferred both for itself and as a substitute for another required item,
		each transfer must be credited to the right required item.

		_material_transfer_qty_by_item grouped Stock Entry Detail by item_code only and picked
		Max(original_item); for item B transferred once for itself (original_item NULL) and once as a
		substitute for A (original_item=A), Max picked A and credited B's whole transfer to A, leaving
		B at 0. Grouping by (item_code, original_item) and accumulating into the keyed dict attributes
		each transfer correctly, deterministically on MariaDB and Postgres.
		"""
		from erpnext.manufacturing.doctype.work_order.services.required_items import RequiredItemsService

		source_warehouse = "Stores - _TC"
		fg_item = make_item("Test WO SelfSub FG", {"is_stock_item": 1}).name
		item_a = make_item("Test WO SelfSub RM A", {"is_stock_item": 1, "allow_alternative_item": 1}).name
		item_b = make_item("Test WO SelfSub RM B", {"is_stock_item": 1, "allow_alternative_item": 1}).name

		# B is a registered alternative for A
		if not frappe.db.exists("Item Alternative", {"item_code": item_a, "alternative_item_code": item_b}):
			frappe.get_doc(
				{
					"doctype": "Item Alternative",
					"item_code": item_a,
					"alternative_item_code": item_b,
					"two_way": 1,
				}
			).insert()

		# stock B generously (covers B-for-A plus B-for-itself)
		for item, qty in ((item_a, 50), (item_b, 100)):
			test_stock_entry.make_stock_entry(
				item_code=item, target=source_warehouse, qty=qty, basic_rate=100
			)

		make_bom(item=fg_item, source_warehouse=source_warehouse, raw_materials=[item_a, item_b])
		wo = make_wo_order_test_record(
			item=fg_item, qty=10, source_warehouse=source_warehouse, allow_alternative_item=1
		)

		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		transfer.save()
		# substitute B for the A line; the existing B line stays as B's own transfer
		for d in transfer.items:
			if d.item_code == item_a:
				d.item_code = item_b
				d.original_item = item_a
		transfer.submit()

		qty_by_item = RequiredItemsService(wo)._material_transfer_qty_by_item(is_return=0)
		# B transferred as a substitute for A -> credited to A; B transferred for itself -> credited to B.
		self.assertEqual(flt(qty_by_item.get(item_a)), 10.0)
		self.assertEqual(flt(qty_by_item.get(item_b)), 10.0)

	def test_wip_warehouse_required_when_tracking_semi_finished_goods(self):
		wo = frappe.new_doc("Work Order")
		wo.track_semi_finished_goods = 1
		wo.skip_transfer = 0
		wo.fg_warehouse = "_Test Warehouse 1 - _TC"

		self.assertRaises(frappe.ValidationError, wo.validate_warehouse)

		wo.wip_warehouse = "_Test Warehouse - _TC"
		wo.validate_warehouse()

		# the top-level target warehouse stays optional; operations may carry their own
		wo.fg_warehouse = None
		wo.validate_warehouse()

		wo.track_semi_finished_goods = 0
		self.assertRaises(frappe.ValidationError, wo.validate_warehouse)

	def test_source_warehouse_required_for_required_items_on_submit(self):
		wo = make_wo_order_test_record(do_not_submit=True)
		wo.required_items[0].source_warehouse = None
		self.assertRaises(frappe.ValidationError, wo.submit)

	def test_semi_fg_job_card_qty_follows_operation_output_qty(self):
		warehouse = "Stores - _TC"
		wo = self.make_car_with_four_wheels_work_order(warehouse)
		wheel_operation, assembly_operation = wo.operations
		self.assertEqual(wheel_operation.output_qty, 4)
		self.assertFalse(assembly_operation.output_qty)

		wheel_jc = self.get_semi_fg_job_card(wo, wheel_operation)
		self.assertEqual(wheel_jc.for_quantity, 4)
		self.assertEqual(
			{d.item_code: d.required_qty for d in wheel_jc.items}, {"Test JCO Rubber": 4, "Test JCO Rim": 4}
		)

		self.complete_semi_fg_job_card(wheel_jc, 4, "2024-01-01")
		wheel_entry = frappe.get_doc(wheel_jc.make_stock_entry_for_semi_fg_item())
		self.assertEqual(
			{(d.item_code, d.qty) for d in wheel_entry.items},
			{("Test JCO Rubber", 4), ("Test JCO Rim", 4), ("Test JCO Wheel", 4)},
		)
		wheel_entry.submit()
		self.assertEqual(
			frappe.db.get_value("Work Order Operation", wheel_operation.name, "status"), "Completed"
		)

		assembly_jc = self.get_semi_fg_job_card(wo, assembly_operation)
		self.assertEqual(assembly_jc.for_quantity, 1)
		self.assertEqual(
			{d.item_code: d.required_qty for d in assembly_jc.items},
			{"Test JCO Wheel": 4, "Test JCO Body": 1},
		)

		self.complete_semi_fg_job_card(assembly_jc, 1, "2024-01-02")
		assembly_entry = frappe.get_doc(assembly_jc.make_stock_entry_for_semi_fg_item())
		assembly_entry.submit()
		self.assertEqual(
			{(d.item_code, d.qty) for d in assembly_entry.items},
			{("Test JCO Wheel", 4), ("Test JCO Body", 1), ("Test JCO Car", 1)},
		)
		self.assertEqual(wo.reload().produced_qty, 1)

	def test_semi_fg_additional_operating_cost_is_booked_once(self):
		wo = self.make_car_with_four_wheels_work_order("Stores - _TC")
		wo.db_set("additional_operating_cost", 100)

		wheel_entry, assembly_entry = self.complete_semi_fg_work_order(wo)
		self.assertEqual(self.get_additional_cost(wheel_entry, "Additional Operating Cost"), 0)
		self.assertEqual(self.get_additional_cost(assembly_entry, "Additional Operating Cost"), 100)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 1}
	)
	def test_semi_fg_corrective_operation_cost_is_booked_on_finished_good(self):
		wo = self.make_car_with_four_wheels_work_order("Stores - _TC")
		wo.db_set("corrective_operation_cost", 100)

		wheel_entry, assembly_entry = self.complete_semi_fg_work_order(wo)
		self.assertEqual(self.get_additional_cost(wheel_entry, "Corrective Operation Cost"), 0)
		self.assertEqual(self.get_additional_cost(assembly_entry, "Corrective Operation Cost"), 100)

		# semi-finished output recorded after the finished good is produced
		later_wheel_entry = frappe.copy_doc(wheel_entry)
		add_additional_cost(later_wheel_entry, wo.reload(), frappe.get_doc("Job Card", wheel_entry.job_card))
		self.assertEqual(self.get_additional_cost(later_wheel_entry, "Corrective Operation Cost"), 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 1}
	)
	def test_semi_fg_corrective_operation_cost_is_spread_over_finished_good_qty(self):
		wo = self.make_car_with_four_wheels_work_order(
			"Stores - _TC", prefix="Test JCO Kg", stock_uom="Kg", bom_qty=3, wheel_qty=1
		)
		wo.db_set("corrective_operation_cost", 100)

		assembly_entry = self.complete_semi_fg_work_order(wo)[-1]
		self.assertEqual(self.get_additional_cost(assembly_entry, "Corrective Operation Cost"), 100)

	def test_bom_from_semi_fg_work_order_keeps_operation_time(self):
		wo = self.make_car_with_four_wheels_work_order("Stores - _TC")
		self.complete_semi_fg_work_order(wo)

		new_bom = frappe.get_doc("Work Order", wo.name).make_bom()
		self.assertEqual([flt(d.time_in_mins) for d in new_bom.operations], [60, 60])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"material_consumption": 1,
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
		},
	)
	def test_bom_from_work_order_includes_material_consumption(self):
		rm_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2)
		test_stock_entry.make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=20, basic_rate=100)
		work_order = make_wo_order_test_record(
			production_item=fg_item, bom_no=bom.name, qty=10, source_warehouse="Stores - _TC"
		)
		for purpose in (
			"Material Transfer for Manufacture",
			"Material Consumption for Manufacture",
			"Manufacture",
		):
			frappe.get_doc(make_stock_entry(work_order.name, purpose, 10)).submit()

		new_bom = frappe.get_doc("Work Order", work_order.name).make_bom()
		self.assertEqual([(d.item_code, d.qty) for d in new_bom.items], [(rm_item, 20)])

	def test_semi_fg_schedule_block_needs_full_operation_output_on_job_cards(self):
		from erpnext.manufacturing.scheduling.loaders import filter_covered_schedule_rows

		wo = self.make_car_with_four_wheels_work_order("Stores - _TC")
		wo.db_set({"production_plan": "Test JCO Plan", "production_plan_item": "Test JCO Plan Row"})
		wheel_operation = wo.operations[0]
		wheel_jc = self.get_semi_fg_job_card(wo, wheel_operation)
		wheel_jc.db_set({"for_quantity": 2, "total_time_in_mins": 60})

		block = frappe._dict(
			production_plan="Test JCO Plan", plan_row="Test JCO Plan Row", operation=wheel_operation.operation
		)
		self.assertEqual(filter_covered_schedule_rows([block]), [block])

		wheel_jc.db_set("for_quantity", 4)
		self.assertEqual(filter_covered_schedule_rows([block]), [])

	def test_semi_fg_fractional_output_qty_completes_work_order(self):
		wo = self.make_car_with_four_wheels_work_order(
			"Stores - _TC", prefix="Test JCO Kg", stock_uom="Kg", bom_qty=3, wheel_qty=1
		)
		wheel_operation = wo.operations[0]
		self.assertEqual(wheel_operation.output_qty, flt(1 / 3, wheel_operation.precision("output_qty")))

		self.complete_semi_fg_work_order(wo)
		self.assertEqual(wo.reload().produced_qty, 1)

	def get_additional_cost(self, stock_entry, description):
		return sum(flt(row.amount) for row in stock_entry.additional_costs if row.description == description)

	def complete_semi_fg_work_order(self, wo):
		entries = []
		for day, operation in enumerate(wo.operations, start=1):
			job_card = self.get_semi_fg_job_card(wo, operation)
			self.complete_semi_fg_job_card(job_card, job_card.for_quantity, f"2024-02-0{day}")
			entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
			entry.submit()
			entries.append(entry)

		return entries

	def make_car_with_four_wheels_work_order(
		self, warehouse, prefix="Test JCO", stock_uom=None, bom_qty=1, wheel_qty=4
	):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
			make_stock_entry as make_stock_entry_test_record,
		)

		properties = {"is_stock_item": 1, "stock_uom": stock_uom} if stock_uom else {"is_stock_item": 1}
		items = {
			name: make_item(f"{prefix} {name}", properties).name
			for name in ("Rubber", "Rim", "Wheel", "Body", "Car")
		}
		if not frappe.db.exists("Workstation", "Test JCO Workstation"):
			make_workstation(workstation="Test JCO Workstation", production_capacity=1)
		for operation in ("Test JCO Wheel Making", "Test JCO Assembly"):
			if not frappe.db.exists("Operation", operation):
				make_operation(operation=operation, workstation="Test JCO Workstation")

		wheel_bom = frappe.new_doc("BOM", company="_Test Company", item=items["Wheel"], quantity=1)
		wheel_bom.append("items", {"item_code": items["Rubber"], "qty": 1})
		wheel_bom.append("items", {"item_code": items["Rim"], "qty": 1})
		wheel_bom.insert()
		wheel_bom.submit()

		car_bom = self.make_car_bom(items, wheel_bom.name, bom_qty, wheel_qty)
		for item_code, qty in ((items["Rubber"], 4), (items["Rim"], 4), (items["Body"], 1)):
			make_stock_entry_test_record(item_code=item_code, target=warehouse, qty=qty, basic_rate=100)

		return make_wo_order_test_record(
			production_item=items["Car"],
			qty=1,
			bom_no=car_bom.name,
			skip_transfer=1,
			source_warehouse=warehouse,
			wip_warehouse=warehouse,
			fg_warehouse=warehouse,
		)

	def make_car_bom(self, items, wheel_bom, bom_qty=1, wheel_qty=4):
		car_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=items["Car"],
			quantity=bom_qty,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		operation = {"workstation": "Test JCO Workstation", "time_in_mins": 60}
		car_bom.append(
			"operations",
			{
				**operation,
				"operation": "Test JCO Wheel Making",
				"finished_good": items["Wheel"],
				"finished_good_qty": wheel_qty,
				"bom_no": wheel_bom,
				"sequence_id": 1,
			},
		)
		car_bom.append(
			"operations",
			{
				**operation,
				"operation": "Test JCO Assembly",
				"finished_good": items["Car"],
				"finished_good_qty": 1,
				"is_final_finished_good": 1,
				"sequence_id": 2,
			},
		)
		car_bom.append("items", {"item_code": items["Wheel"], "qty": wheel_qty, "operation_row_id": 2})
		car_bom.append("items", {"item_code": items["Body"], "qty": 1, "operation_row_id": 2})
		car_bom.insert()
		car_bom.submit()
		return car_bom

	def get_semi_fg_job_card(self, wo, operation):
		return frappe.get_doc(
			"Job Card",
			frappe.db.get_value("Job Card", {"work_order": wo.name, "operation_id": operation.name}),
		)

	def complete_semi_fg_job_card(self, job_card, qty, day):
		job_card.append(
			"time_logs",
			{"from_time": f"{day} 08:00:00", "to_time": f"{day} 09:00:00", "completed_qty": qty},
		)
		job_card.submit()

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"allow_alternative_finished_goods": 1})
	def test_change_finished_item_to_alternative_finished_good(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			get_fg_conversion_details,
			make_fg_conversion_entry,
		)

		wo_order, alt_item, other_item = prepare_data_for_fg_conversion_test()

		details = get_fg_conversion_details(wo_order.name)
		self.assertEqual(details["alternative_items"], [alt_item])
		self.assertEqual(details["available_qty"], 10.0)

		conversion_entry = frappe.get_doc(make_fg_conversion_entry(wo_order.name, alt_item, 4))
		self.assertEqual(conversion_entry.purpose, "Repack")
		self.assertEqual(conversion_entry.work_order, wo_order.name)
		self.assertTrue(conversion_entry.is_fg_conversion)
		conversion_entry.insert()
		conversion_entry.submit()

		fg_row = next(row for row in conversion_entry.items if row.is_finished_item)
		self.assertEqual(fg_row.item_code, alt_item)
		self.assertEqual(flt(fg_row.amount), 400.0)

		self.assertEqual(frappe.db.get_value("Work Order", wo_order.name, "produced_qty"), 10)
		self.assertEqual(get_fg_conversion_details(wo_order.name)["available_qty"], 6.0)

		excess_entry = frappe.get_doc(make_fg_conversion_entry(wo_order.name, alt_item, 7))
		self.assertRaises(frappe.ValidationError, excess_entry.insert)

		invalid_item_entry = frappe.get_doc(make_fg_conversion_entry(wo_order.name, other_item, 2))
		self.assertRaises(frappe.ValidationError, invalid_item_entry.insert)

		mismatch_entry = frappe.get_doc(make_fg_conversion_entry(wo_order.name, alt_item, 2))
		for row in mismatch_entry.items:
			if row.is_finished_item:
				row.qty = 3
		self.assertRaises(frappe.ValidationError, mismatch_entry.insert)

		self.assertRaises(frappe.ValidationError, make_fg_conversion_entry, wo_order.name, alt_item, 0)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"allow_alternative_finished_goods": 1})
	def test_fg_conversion_and_disassembly_share_produced_qty(self):
		from erpnext.manufacturing.doctype.work_order.mapper import (
			get_fg_conversion_details,
			make_fg_conversion_entry,
		)

		wo_order, alt_item, _ = prepare_data_for_fg_conversion_test()
		frappe.get_doc(make_stock_entry(wo_order.name, "Disassemble", 6)).submit()
		self.assertEqual(get_fg_conversion_details(wo_order.name)["available_qty"], 4)

		excess_entry = frappe.get_doc(make_fg_conversion_entry(wo_order.name, alt_item, 5))
		self.assertRaises(frappe.ValidationError, excess_entry.insert)
		frappe.get_doc(make_fg_conversion_entry(wo_order.name, alt_item, 4)).submit()

		# FG stock from elsewhere must not let this Work Order disassemble more
		test_stock_entry.make_stock_entry(
			item_code=wo_order.production_item, target=wo_order.fg_warehouse, qty=1, basic_rate=100
		)
		disassembly = frappe.get_doc(make_stock_entry(wo_order.name, "Disassemble", 1))
		self.assertRaisesRegex(
			frappe.ValidationError, "not converted to an alternative item", disassembly.submit
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"allow_alternative_finished_goods": 1})
	def test_last_fraction_of_produced_qty_can_be_converted(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_fg_conversion_entry

		wo_order, alt_item, _ = prepare_data_for_fg_conversion_test(qty=0.3, stock_uom="Kg")

		frappe.get_doc(make_fg_conversion_entry(wo_order.name, alt_item, 0.1)).submit()
		frappe.get_doc(make_fg_conversion_entry(wo_order.name, alt_item, 0.2)).submit()

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"allow_alternative_finished_goods": 0})
	def test_fg_conversion_not_allowed_when_setting_is_disabled(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_fg_conversion_entry

		wo_order, alt_item, _ = prepare_data_for_fg_conversion_test()

		conversion_entry = frappe.get_doc(make_fg_conversion_entry(wo_order.name, alt_item, 2))
		self.assertRaises(frappe.ValidationError, conversion_entry.insert)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "BOM", "validate_components_quantities_per_bom": 1},
	)
	def test_partial_alternative_item_transfer_for_bom_based_manufacture(self):
		source_warehouse = "Stores - _TC"
		fg_item = make_item("Test WO Partial Alt FG", {"is_stock_item": 1}).name
		item_a = make_item("Test WO Partial Alt RM A", {"is_stock_item": 1, "allow_alternative_item": 1}).name
		item_b = make_item("Test WO Partial Alt RM B", {"is_stock_item": 1, "allow_alternative_item": 1}).name

		if not frappe.db.exists("Item Alternative", {"item_code": item_a, "alternative_item_code": item_b}):
			frappe.get_doc(
				{"doctype": "Item Alternative", "item_code": item_a, "alternative_item_code": item_b}
			).insert()

		for item in (item_a, item_b):
			test_stock_entry.make_stock_entry(item_code=item, target=source_warehouse, qty=20, basic_rate=100)

		make_bom(item=fg_item, source_warehouse=source_warehouse, raw_materials=[item_a])
		wo = make_wo_order_test_record(
			item=fg_item, qty=10, source_warehouse=source_warehouse, do_not_save=True
		)
		wo.allow_alternative_item = 1
		wo.insert()
		wo.submit()

		# 5 qty transferred as the alternative RM B
		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 5))
		self.assertEqual(transfer.items[0].allow_alternative_item, 1)
		transfer.items[0].item_code = item_b
		transfer.items[0].original_item = item_a
		transfer.items[0].allow_alternative_item = 0
		transfer.insert()
		# the flag is restored from the work order and the original item on save
		self.assertEqual(transfer.items[0].allow_alternative_item, 1)
		transfer.submit()

		# remaining 5 qty transferred as RM A itself
		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 5))
		self.assertEqual(transfer.items[0].item_code, item_a)
		transfer.insert()
		transfer.submit()

		def get_rm_qty(stock_entry):
			rm_qty = defaultdict(float)
			for row in stock_entry.items:
				if row.s_warehouse:
					rm_qty[(row.item_code, row.original_item or None)] += flt(row.qty)
			return dict(rm_qty)

		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 4))
		self.assertEqual(get_rm_qty(manufacture), {(item_b, item_a): 2.0, (item_a, None): 2.0})
		manufacture.insert()
		manufacture.submit()

		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 6))
		self.assertEqual(get_rm_qty(manufacture), {(item_b, item_a): 3.0, (item_a, None): 3.0})
		manufacture.insert()
		manufacture.submit()

		wo.reload()
		self.assertEqual(wo.produced_qty, 10)
		self.assertEqual(len(wo.required_items), 1)
		self.assertEqual(wo.required_items[0].item_code, item_a)
		self.assertEqual(wo.required_items[0].transferred_qty, 10)
		self.assertEqual(wo.required_items[0].consumed_qty, 10)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "BOM", "material_consumption": 1},
	)
	def test_partial_alternative_item_transfer_with_material_consumption(self):
		source_warehouse = "Stores - _TC"
		fg_item = make_item("Test WO Partial Alt Consumption FG", {"is_stock_item": 1}).name
		item_a = make_item("Test WO Partial Alt RM A", {"is_stock_item": 1, "allow_alternative_item": 1}).name
		item_b = make_item("Test WO Partial Alt RM B", {"is_stock_item": 1, "allow_alternative_item": 1}).name

		if not frappe.db.exists("Item Alternative", {"item_code": item_a, "alternative_item_code": item_b}):
			frappe.get_doc(
				{"doctype": "Item Alternative", "item_code": item_a, "alternative_item_code": item_b}
			).insert()

		for item in (item_a, item_b):
			test_stock_entry.make_stock_entry(item_code=item, target=source_warehouse, qty=20, basic_rate=100)

		make_bom(item=fg_item, source_warehouse=source_warehouse, raw_materials=[item_a])
		wo = make_wo_order_test_record(
			item=fg_item, qty=10, source_warehouse=source_warehouse, do_not_save=True
		)
		wo.allow_alternative_item = 1
		wo.insert()
		wo.submit()

		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		transfer.items[0].qty = 6
		transfer.items[0].item_code = item_b
		transfer.items[0].original_item = item_a
		transfer.append("items", {**transfer.items[0].as_dict(), "name": None, "idx": None})
		transfer.items[1].item_code = item_a
		transfer.items[1].original_item = None
		transfer.items[1].qty = 4
		transfer.insert()
		transfer.submit()

		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		rm_qty = defaultdict(float)
		for row in manufacture.items:
			if row.s_warehouse:
				rm_qty[(row.item_code, row.original_item or None)] += flt(row.qty)

		self.assertEqual(dict(rm_qty), {(item_b, item_a): 6.0, (item_a, None): 4.0})
		manufacture.insert()
		manufacture.submit()

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "BOM", "validate_components_quantities_per_bom": 1},
	)
	def test_partial_alternative_item_transfer_with_different_stock_uom(self):
		source_warehouse = "Stores - _TC"
		fg_item = make_item("Test WO Partial Alt UOM FG", {"is_stock_item": 1}).name
		item_a = make_item(
			"Test WO Partial Alt UOM RM A",
			{"is_stock_item": 1, "allow_alternative_item": 1, "stock_uom": "Kg"},
		).name
		item_b = make_item(
			"Test WO Partial Alt UOM RM B",
			{"is_stock_item": 1, "allow_alternative_item": 1, "stock_uom": "Litre"},
		).name
		if not frappe.db.exists("Item Alternative", {"item_code": item_a, "alternative_item_code": item_b}):
			frappe.get_doc(
				{"doctype": "Item Alternative", "item_code": item_a, "alternative_item_code": item_b}
			).insert()

		for item in (item_a, item_b):
			test_stock_entry.make_stock_entry(item_code=item, target=source_warehouse, qty=20, basic_rate=100)

		make_bom(item=fg_item, source_warehouse=source_warehouse, raw_materials=[item_a])
		wo = make_wo_order_test_record(
			item=fg_item, qty=10, source_warehouse=source_warehouse, do_not_save=True
		)
		wo.allow_alternative_item = 1
		wo.insert()
		wo.submit()

		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		transfer.items[0].qty = 4
		transfer.append("items", {**transfer.items[0].as_dict(), "name": None, "idx": None})
		transfer.items[1].update(
			{"item_code": item_b, "original_item": item_a, "qty": 6, "uom": "Litre", "stock_uom": "Litre"}
		)
		transfer.insert()
		transfer.submit()

		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		rm_rows = {
			(row.item_code, row.stock_uom): flt(row.transfer_qty)
			for row in manufacture.items
			if row.s_warehouse
		}
		self.assertEqual(rm_rows, {(item_a, "Kg"): 4.0, (item_b, "Litre"): 6.0})
		manufacture.insert()
		manufacture.submit()

		wo.reload()
		self.assertEqual(wo.required_items[0].consumed_qty, 10)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_cancel_keeps_closed_and_stopped_status(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[{"operation": operation, "workstation": workstation, "time_in_mins": 6}],
		)

		for status in ("Closed", "Stopped"):
			wo = make_review_work_order(fg_item, bom.name, 10)
			job_card = complete_review_job_card(wo.name, 5)
			if status == "Closed":
				close_work_order(wo.name, status)
			else:
				stop_unstop(wo.name, status)

			job_card.cancel()
			self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), status)

	def test_closed_work_order_keeps_produced_qty_on_sales_order(self):
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100
		)
		so = make_sales_order(item_code=fg_item, qty=10, rate=100)
		wo = make_review_work_order(
			fg_item, bom.name, 10, skip_transfer=1, sales_order=so.name, sales_order_item=so.items[0].name
		)
		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 4))
		manufacture.submit()
		close_work_order(wo.name, "Closed")

		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "work_order_qty"), 4)
		self.assertEqual(get_work_order_items(so.name)[0]["pending_qty"], 6)
		self.assertRaises(
			OverProductionError,
			make_review_work_order,
			fg_item,
			bom.name,
			10,
			sales_order=so.name,
			sales_order_item=so.items[0].name,
		)

	def test_closed_work_order_refuses_new_transfer_and_manufacture(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=20, basic_rate=100
		)
		wo = make_review_work_order(fg_item, bom.name, 10)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 6)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 4)).submit()
		close_work_order(wo.name, "Closed")

		for purpose in ("Material Transfer for Manufacture", "Manufacture"):
			entry = frappe.get_doc(make_stock_entry(wo.name, purpose, 2))
			entry.insert()
			self.assertRaisesRegex(frappe.ValidationError, "closed Work Order", entry.submit)

		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "produced_qty"), 4)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_closed_work_order_refuses_entries_marked_as_return(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=20, basic_rate=100
		)
		wo = make_review_work_order(fg_item, bom.name, 10, skip_transfer=1)
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 6)).submit()
		close_work_order(wo.name, "Closed")

		for purpose in ("Manufacture", "Material Consumption for Manufacture"):
			entry = frappe.get_doc(make_stock_entry(wo.name, purpose, 4))
			entry.is_return = 1
			entry.insert()
			self.assertRaisesRegex(frappe.ValidationError, "closed Work Order", entry.submit)

		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "produced_qty"), 6)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_transfer_takes_only_its_operation_rows(self):
		from erpnext.manufacturing.doctype.job_card.mapper import make_stock_entry as make_job_card_entry

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		first_operation, workstation = make_review_operation()
		second_operation, _workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[
				{"item_code": rm_item, "qty": 1, "operation": first_operation},
				{"item_code": rm_item, "qty": 1, "operation": second_operation},
			],
			operations=[
				{"operation": first_operation, "workstation": workstation, "time_in_mins": 6},
				{"operation": second_operation, "workstation": _workstation, "time_in_mins": 6},
			],
		)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=20, basic_rate=100
		)
		wo = make_review_work_order(fg_item, bom.name, 4, transfer_material_against="Job Card")
		job_card = frappe.get_doc("Job Card", {"work_order": wo.name, "operation": first_operation})

		entry = frappe.get_doc(make_job_card_entry(job_card.name))
		entry.get_items()

		self.assertEqual(sum(flt(row.qty) for row in entry.items if row.item_code == rm_item), 4)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 1, "material_consumption": 1}
	)
	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_consumption_is_shared_over_row_reservations_of_one_material(self):
		consumed = self.consume_two_row_reservations(skip_transfer=1)

		self.assertEqual(sum(row.reserved_qty for row in consumed), 8)
		self.assertEqual(sum(row.consumed_qty for row in consumed), 4)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 1, "material_consumption": 1}
	)
	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_consumption_reaches_the_wip_reservation_after_transfer(self):
		consumed = self.consume_two_row_reservations(skip_transfer=0)

		self.assertEqual(sum(row.reserved_qty for row in consumed), 8)
		self.assertEqual(sum(row.consumed_qty for row in consumed), 4)

	def consume_two_row_reservations(self, skip_transfer):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		first_operation, workstation = make_review_operation()
		second_operation, _workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[
				{"item_code": rm_item, "qty": 1, "operation": first_operation},
				{"item_code": rm_item, "qty": 1, "operation": second_operation},
			],
			operations=[
				{"operation": first_operation, "workstation": workstation, "time_in_mins": 6},
				{"operation": second_operation, "workstation": _workstation, "time_in_mins": 6},
			],
		)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=8, basic_rate=100
		)
		wo = make_review_work_order(fg_item, bom.name, 4, reserve_stock=1, skip_transfer=skip_transfer)
		if not skip_transfer:
			frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 4)).submit()

		job_cards = frappe.get_all(
			"Job Card", filters={"work_order": wo.name}, order_by="sequence_id, creation", pluck="name"
		)
		for idx, name in enumerate(job_cards):
			job_card = frappe.get_doc("Job Card", name)
			job_card.for_quantity = 2
			start = add_to_date(now(), hours=idx - len(job_cards) - 1)
			job_card.append(
				"time_logs",
				{"from_time": start, "to_time": add_to_date(start, minutes=30), "completed_qty": 2},
			)
			job_card.submit()
		frappe.get_doc(make_stock_entry(wo.name, "Material Consumption for Manufacture", 2)).submit()

		filters = {"voucher_no": wo.name, "item_code": rm_item, "docstatus": 1}
		if not skip_transfer:
			filters["warehouse"] = wo.wip_warehouse
		return frappe.get_all(
			"Stock Reservation Entry", filters=filters, fields=["reserved_qty", "consumed_qty"]
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_same_material_in_two_operations_splits_transferred_qty(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		first_operation, workstation = make_review_operation()
		second_operation, _workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[
				{"item_code": rm_item, "qty": 1, "operation": first_operation},
				{"item_code": rm_item, "qty": 1, "operation": second_operation},
			],
			operations=[
				{"operation": first_operation, "workstation": workstation, "time_in_mins": 6},
				{"operation": second_operation, "workstation": _workstation, "time_in_mins": 6},
			],
		)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=20, basic_rate=100
		)
		wo = make_review_work_order(fg_item, bom.name, 4)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 2)).submit()

		wo.reload()
		self.assertEqual([row.transferred_qty for row in wo.required_items], [2, 2])
		reserved_qty = frappe.db.get_value(
			"Bin", {"item_code": rm_item, "warehouse": "_Test Warehouse - _TC"}, "reserved_qty_for_production"
		)
		self.assertEqual(reserved_qty, 4)

		next_transfer = make_stock_entry(wo.name, "Material Transfer for Manufacture", 2)
		self.assertEqual(sum(flt(row["qty"]) for row in next_transfer["items"]), 4)

		from erpnext.manufacturing.doctype.work_order.mapper import make_material_request

		request = make_material_request(wo.name)
		self.assertEqual(sum(flt(row.qty) for row in request.items), 4)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"disable_capacity_planning": 1, "allow_editing_of_items_and_quantities_in_work_order": 0},
	)
	def test_draft_work_order_rows_follow_qty_and_bom_changes(self):
		first_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		second_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		other_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		_operation, _workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[
				{"item_code": first_item, "qty": 1, "operation": operation},
				{"item_code": second_item, "qty": 1},
			],
			operations=[{"operation": operation, "workstation": workstation, "time_in_mins": 10}],
		)
		other_bom = make_review_bom(fg_item, [{"item_code": other_item, "qty": 2}])

		wo = make_review_work_order(fg_item, bom.name, 5, submit=False)
		self.assertEqual([row.time_in_mins for row in wo.operations], [50])

		wo.qty = 20
		wo.save()
		self.assertEqual([row.required_qty for row in wo.required_items], [20, 20])
		self.assertEqual([row.time_in_mins for row in wo.operations], [200])

		wo.qty = 10
		wo.get_items_and_operations_from_bom()
		wo.save()
		self.assertEqual([row.time_in_mins for row in wo.operations], [100])

		wo.operations[0].workstation = _workstation
		wo.save()
		wo.qty = 20
		wo.save()
		self.assertEqual(
			[(row.workstation, row.time_in_mins) for row in wo.operations], [(_workstation, 200)]
		)

		wo.bom_no = other_bom.name
		wo.save()
		self.assertEqual([(row.item_code, row.required_qty) for row in wo.required_items], [(other_item, 40)])
		self.assertEqual(wo.operations, [])

	def test_draft_bom_change_resets_operating_cost(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{"operation": operation, "workstation": workstation, "time_in_mins": 30, "hour_rate": 120}
			],
		)
		other_bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])

		wo = make_review_work_order(fg_item, bom.name, 1, submit=False, use_multi_level_bom=0)
		self.assertEqual(wo.planned_operating_cost, 60)

		wo.bom_no = other_bom.name
		wo.save()
		self.assertEqual(wo.operations, [])
		self.assertEqual(wo.planned_operating_cost, 0)
		self.assertEqual(wo.total_operating_cost, 0)

	def test_draft_qty_change_keeps_fixed_time_of_sub_assembly_operations(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		sub_assembly = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		fixed_operation, workstation = make_review_operation()
		operation, _workstation = make_review_operation()
		sub_bom = make_review_bom(
			sub_assembly,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{
					"operation": fixed_operation,
					"workstation": workstation,
					"time_in_mins": 30,
					"fixed_time": 1,
				}
			],
		)
		bom = make_review_bom(
			fg_item,
			[{"item_code": sub_assembly, "qty": 1, "bom_no": sub_bom.name}],
			operations=[{"operation": operation, "workstation": _workstation, "time_in_mins": 10}],
		)

		wo = make_review_work_order(fg_item, bom.name, 5, submit=False, use_multi_level_bom=1)
		self.assertEqual(
			sorted((row.operation, row.time_in_mins) for row in wo.operations),
			sorted([(fixed_operation, 30), (operation, 50)]),
		)

		wo.qty = 10
		wo.save()
		self.assertEqual(
			sorted((row.operation, row.time_in_mins) for row in wo.operations),
			sorted([(fixed_operation, 30), (operation, 100)]),
		)

	def test_status_change_accepts_only_its_own_statuses(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		wo = make_review_work_order(fg_item, bom.name, 10)
		draft = make_review_work_order(fg_item, bom.name, 10, submit=False)

		self.assertRaisesRegex(frappe.ValidationError, "cannot be set to", stop_unstop, wo.name, "Closed")
		self.assertRaisesRegex(
			frappe.ValidationError, "cannot be set to", close_work_order, wo.name, "Not Started"
		)
		self.assertRaisesRegex(
			frappe.ValidationError, "Only a submitted", close_work_order, draft.name, "Closed"
		)
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), "Not Started")
		self.assertEqual(frappe.db.get_value("Work Order", draft.name, "status"), "Draft")

		wo.cancel()
		self.assertRaisesRegex(frappe.ValidationError, "Only a submitted", stop_unstop, wo.name, "Stopped")
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), "Cancelled")

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_create_bom_from_work_order_uses_produced_qty(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 2}])
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=20, basic_rate=100
		)
		wo = make_review_work_order(fg_item, bom.name, 10, skip_transfer=1)
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10)).submit()

		new_bom = frappe.get_doc("Work Order", wo.name).make_bom()
		self.assertEqual(new_bom.quantity, 10)
		self.assertEqual([(row.item_code, row.qty) for row in new_bom.items], [(rm_item, 20)])

		operation, workstation = make_review_operation()
		bom_with_operation = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 2}],
			operations=[{"operation": operation, "workstation": workstation, "time_in_mins": 6}],
		)
		wo = make_review_work_order(fg_item, bom_with_operation.name, 10)
		new_bom = frappe.get_doc("Work Order", wo.name).make_bom()
		self.assertEqual(
			[(row.doctype, row.operation, row.time_in_mins) for row in new_bom.operations],
			[("BOM Operation", operation, 60)],
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"overproduction_percentage_for_work_order": 10, "transfer_extra_materials_percentage": 50},
	)
	def test_transfer_allowance_uses_transfer_extra_first(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=20, basic_rate=100
		)
		wo = make_review_work_order(fg_item, bom.name, 10)
		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 15)).submit()

		self.assertEqual(
			frappe.db.get_value("Work Order", wo.name, "material_transferred_for_manufacturing"), 15
		)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_sales_order_row_work_order_qty_is_per_row(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		so = make_sales_order(item_code=fg_item, qty=5, rate=100, do_not_submit=True)
		so.append("items", {**so.items[0].as_dict(), "name": None, "idx": None, "qty": 3})
		so.submit()

		for row in so.items:
			make_review_work_order(fg_item, bom.name, row.qty, sales_order=so.name, sales_order_item=row.name)

		self.assertEqual(
			[frappe.db.get_value("Sales Order Item", row.name, "work_order_qty") for row in so.items], [5, 3]
		)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_product_bundle_row_work_order_qty_is_per_row(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		component = make_item(properties={"is_stock_item": 1}).name
		bundle_item = make_item(properties={"is_stock_item": 0}).name
		bom = make_review_bom(component, [{"item_code": rm_item, "qty": 1}])
		make_product_bundle(parent=bundle_item, items=[component])
		so = make_sales_order(item_code=bundle_item, qty=10, rate=100, do_not_submit=True)
		so.append("items", {**so.items[0].as_dict(), "name": None, "idx": None, "qty": 5})
		so.submit()

		for row in so.items:
			make_review_work_order(
				component,
				bom.name,
				row.qty,
				sales_order=so.name,
				sales_order_item=row.name,
				product_bundle_item=bundle_item,
			)

		self.assertEqual(
			[frappe.db.get_value("Sales Order Item", row.name, "work_order_qty") for row in so.items], [10, 5]
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_multi_level_operation_time_with_batch_size(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		sub_assembly = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		frappe.db.set_value("Operation", operation, "create_job_card_based_on_batch_size", 1)
		batch_operation = [
			{"operation": operation, "workstation": workstation, "time_in_mins": 60, "batch_size": 10}
		]
		sub_assembly_bom = make_review_bom(
			sub_assembly, [{"item_code": rm_item, "qty": 1}], operations=batch_operation
		)
		fg_bom = make_review_bom(
			fg_item,
			[{"item_code": sub_assembly, "qty": 2, "bom_no": sub_assembly_bom.name}],
			operations=batch_operation,
		)

		wo = make_review_work_order(fg_item, fg_bom.name, 10, submit=False, use_multi_level_bom=1)
		self.assertEqual(
			[(row.bom, row.time_in_mins) for row in wo.operations],
			[(sub_assembly_bom.name, 120), (fg_bom.name, 60)],
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_multi_level_operation_time_includes_sub_assembly_process_loss(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		sub_assembly = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		sub_assembly_bom = make_review_bom(
			sub_assembly,
			[{"item_code": rm_item, "qty": 4}],
			quantity=4,
			process_loss_percentage=25,
			operations=[{"operation": operation, "workstation": workstation, "time_in_mins": 40}],
		)
		fg_bom = make_review_bom(
			fg_item, [{"item_code": sub_assembly, "qty": 1, "bom_no": sub_assembly_bom.name}]
		)

		# 12 good sub-assemblies need 16 made, i.e. 4 batches of 40 mins
		wo = make_review_work_order(fg_item, fg_bom.name, 12, submit=False, use_multi_level_bom=1)
		self.assertEqual(
			[(row.bom, row.time_in_mins) for row in wo.operations], [(sub_assembly_bom.name, 160)]
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_sub_assembly_batch_job_cards_split_on_sub_assembly_qty(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		frappe.db.set_value("Operation", operation, "create_job_card_based_on_batch_size", 1)
		batch_operation = [
			{"operation": operation, "workstation": workstation, "time_in_mins": 40, "batch_size": 8}
		]

		def get_job_cards(sub_assembly_qty, process_loss_percentage, qty):
			sub_assembly = make_item(properties={"is_stock_item": 1}).name
			sub_assembly_bom = make_review_bom(
				sub_assembly,
				[{"item_code": rm_item, "qty": 8}],
				quantity=8,
				process_loss_percentage=process_loss_percentage,
				operations=batch_operation,
			)
			fg_bom = make_review_bom(
				fg_item,
				[{"item_code": sub_assembly, "qty": sub_assembly_qty, "bom_no": sub_assembly_bom.name}],
			)
			wo = make_review_work_order(fg_item, fg_bom.name, qty, use_multi_level_bom=1)
			return frappe.get_all(
				"Job Card",
				filters={"work_order": wo.name},
				fields=["for_quantity", "time_required"],
				order_by="name",
			)

		# 8 good sub-assemblies need 16 made: 2 batches of 8, each for 4 finished goods
		job_cards = get_job_cards(1, 50, 8)
		self.assertEqual([(d.for_quantity, d.time_required) for d in job_cards], [(4, 40), (4, 40)])

		# a batch of 8 at 3 sub-assemblies per finished good is not whole finished goods: split as before
		job_cards = get_job_cards(3, 0, 8)
		self.assertEqual([(d.for_quantity, d.time_required) for d in job_cards], [(8, 120)])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_multi_level_bom_fetches_sub_assembly_operations_without_fg_operations(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		sub_assembly = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		sub_assembly_bom = make_review_bom(
			sub_assembly,
			[{"item_code": rm_item, "qty": 1}],
			operations=[{"operation": operation, "workstation": workstation, "time_in_mins": 30}],
		)
		fg_bom = make_review_bom(
			fg_item, [{"item_code": sub_assembly, "qty": 2, "bom_no": sub_assembly_bom.name}]
		)
		self.assertFalse(fg_bom.with_operations)

		wo = make_review_work_order(fg_item, fg_bom.name, 5, submit=False, use_multi_level_bom=1)
		self.assertEqual(
			[(row.bom, row.operation, row.time_in_mins) for row in wo.operations],
			[(sub_assembly_bom.name, operation, 300)],
		)

		wo = make_review_work_order(fg_item, fg_bom.name, 5, submit=False, use_multi_level_bom=0)
		self.assertEqual(wo.operations, [])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"disable_capacity_planning": 1, "set_op_cost_and_secondary_items_from_sub_assemblies": 0},
	)
	def test_multi_level_bom_keeps_fg_based_operating_cost(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		sub_assembly = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		sub_assembly_bom = make_review_bom(
			sub_assembly,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{"operation": operation, "workstation": workstation, "time_in_mins": 30, "hour_rate": 120}
			],
		)
		fg_bom = make_review_bom(
			fg_item,
			[{"item_code": sub_assembly, "qty": 1, "bom_no": sub_assembly_bom.name}],
			fg_based_operating_cost=1,
			operating_cost_per_bom_quantity=100,
		)

		wo = make_review_work_order(fg_item, fg_bom.name, 1, use_multi_level_bom=1, skip_transfer=1)
		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1))
		self.assertEqual(sum(row.amount for row in stock_entry.additional_costs), 160)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"disable_capacity_planning": 1, "set_op_cost_and_secondary_items_from_sub_assemblies": 0},
	)
	def test_multi_level_bom_keeps_fg_based_operating_cost_of_every_level(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		leaf_item, mid_item, fg_item = (make_item(properties={"is_stock_item": 1}).name for _ in range(3))
		operation, workstation = make_review_operation()
		leaf_bom = make_review_bom(
			leaf_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{"operation": operation, "workstation": workstation, "time_in_mins": 30, "hour_rate": 120}
			],
		)
		mid_bom = make_review_bom(
			mid_item,
			[{"item_code": leaf_item, "qty": 1, "bom_no": leaf_bom.name}],
			fg_based_operating_cost=1,
			operating_cost_per_bom_quantity=50,
		)
		fg_bom = make_review_bom(
			fg_item,
			[{"item_code": mid_item, "qty": 1, "bom_no": mid_bom.name}],
			fg_based_operating_cost=1,
			operating_cost_per_bom_quantity=100,
		)

		wo = make_review_work_order(fg_item, fg_bom.name, 1, use_multi_level_bom=1, skip_transfer=1)
		stock_entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 1))
		self.assertEqual(sum(row.amount for row in stock_entry.additional_costs), 210)

	def test_planned_qty_leaves_out_process_loss(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}], process_loss_percentage=20)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100
		)
		wo = make_review_work_order(fg_item, bom.name, 10, skip_transfer=1)
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5)).submit()

		self.assertEqual(
			frappe.db.get_value("Work Order", wo.name, ["produced_qty", "process_loss_qty"]), (4, 1)
		)
		planned_qty = frappe.db.get_value(
			"Bin", {"item_code": fg_item, "warehouse": "_Test Warehouse 2 - _TC"}, "planned_qty"
		)
		self.assertEqual(planned_qty, 5)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"complete_work_order_based_on": "Manufactured Qty"}
	)
	def test_work_order_completed_on_manufactured_qty_makes_lost_qty_again(self):
		wo = make_work_order_with_process_loss()
		self.assertEqual(wo.complete_work_order_based_on, "Manufactured Qty")
		self.assertEqual((wo.produced_qty, wo.process_loss_qty, wo.status), (8, 2, "In Process"))
		self.assertEqual(get_pending_fg_qty(wo, "Material Transfer for Manufacture"), 2)

		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 2))
		self.assertEqual(transfer.items[0].qty, 2)
		transfer.submit()
		wo.reload()
		self.assertEqual(get_pending_fg_qty(wo, "Manufacture"), 2)

		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 2)).submit()
		wo.reload()
		self.assertEqual((wo.produced_qty, wo.process_loss_qty, wo.status), (10, 2, "Completed"))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"complete_work_order_based_on": "Manufactured Qty"}
	)
	def test_material_for_lost_qty_made_again_is_requested_and_reserved(self):
		from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list

		wo = make_work_order_with_process_loss()
		rm_item = wo.required_items[0].item_code

		material_request = make_material_request(wo.name)
		self.assertEqual([(row.item_code, row.qty) for row in material_request.items], [(rm_item, 2)])
		pick_list = create_pick_list(wo.name, for_qty=2)
		self.assertEqual([(row.item_code, row.qty) for row in pick_list.locations], [(rm_item, 2)])
		self.assertEqual(get_reserved_qty_for_production(rm_item, "_Test Warehouse - _TC"), 2)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"complete_work_order_based_on": "Manufactured Qty"}
	)
	def test_lost_qty_made_again_rounds_up_whole_number_material(self):
		"""1 Nos per 3 FG with 1 FG lost: making it again takes a whole Nos, not 0.333."""
		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)
		wo = make_work_order_with_process_loss(qty=3, process_loss_qty=1, bom_qty=3, rm_uom="Nos")
		rm_item = wo.required_items[0].item_code

		self.assertEqual(get_reserved_qty_for_production(rm_item, "_Test Warehouse - _TC"), 1)
		material_request = make_material_request(wo.name)
		self.assertEqual([(row.item_code, row.qty) for row in material_request.items], [(rm_item, 1)])

		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 1))
		transfer.fg_completed_qty = 0
		transfer.items[0].qty = 1
		transfer.submit()
		self.assertEqual(
			frappe.db.get_value("Work Order Item", wo.required_items[0].name, "transferred_qty"), 2
		)

	def test_process_loss_completes_work_order_by_default(self):
		wo = make_work_order_with_process_loss()
		self.assertEqual(wo.complete_work_order_based_on, "Manufactured Qty + Process Loss Qty")
		self.assertEqual((wo.produced_qty, wo.process_loss_qty, wo.status), (8, 2, "Completed"))
		self.assertEqual(get_pending_fg_qty(wo, "Material Transfer for Manufacture"), 0)
		self.assertEqual(get_pending_fg_qty(wo, "Manufacture"), 0)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"complete_work_order_based_on": "Manufactured Qty"}
	)
	def test_work_order_with_operations_completes_with_process_loss(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[{"operation": operation, "workstation": workstation, "time_in_mins": 10}],
		)

		wo = make_review_work_order(fg_item, bom.name, 10, submit=False)

		self.assertEqual(wo.complete_work_order_based_on, "Manufactured Qty + Process Loss Qty")

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"complete_work_order_based_on": "Manufactured Qty"}
	)
	def test_planned_qty_keeps_loss_made_again(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}], process_loss_percentage=20)
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100
		)
		wo = make_review_work_order(fg_item, bom.name, 10, skip_transfer=1)
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5)).submit()

		wo.reload()
		self.assertEqual((wo.produced_qty, wo.process_loss_qty, wo.status), (4, 1, "In Process"))
		self.assertEqual(get_pending_fg_qty(wo, "Manufacture"), 6)
		planned_qty = frappe.db.get_value(
			"Bin", {"item_code": fg_item, "warehouse": "_Test Warehouse 2 - _TC"}, "planned_qty"
		)
		self.assertEqual(planned_qty, 6)

	def test_lead_time_is_saved_from_stock_entries(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		test_stock_entry.make_stock_entry(
			item_code=rm_item,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			posting_date=add_days(today(), -3),
		)
		wo = make_review_work_order(fg_item, bom.name, 10)
		transfer = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 10))
		transfer.update(
			{"set_posting_time": 1, "posting_date": add_days(today(), -1), "posting_time": "10:00:00"}
		)
		transfer.submit()
		manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 10))
		manufacture.update({"set_posting_time": 1, "posting_date": today(), "posting_time": "10:00:00"})
		manufacture.submit()

		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "lead_time"), 1440)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_amended_work_order_reuses_serial_and_batch_nos(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		frappe.db.set_value(
			"Item",
			fg_item,
			{
				"has_serial_no": 1,
				"serial_no_series": f"{fg_item}.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": f"{fg_item}-B.#####",
			},
		)
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		wo = make_review_work_order(fg_item, bom.name, 3)
		wo.cancel()

		amended = frappe.copy_doc(wo)
		amended.update({"amended_from": wo.name, "docstatus": 0, "status": "Draft"})
		amended.insert()
		amended.submit()

		serial_nos = frappe.get_all("Serial No", filters={"item_code": fg_item}, pluck="work_order")
		batches = frappe.get_all("Batch", filters={"item": fg_item}, pluck="reference_name")
		self.assertEqual(serial_nos, [amended.name] * 3)
		self.assertEqual(batches, [amended.name])

	def test_negative_batch_size_is_refused(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Batch Size cannot be negative",
			make_review_work_order,
			fg_item,
			bom.name,
			10,
			submit=False,
			batch_size=-1,
		)

	def test_stock_entry_helpers_follow_work_order_user_permissions(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		allowed = make_review_work_order(fg_item, bom.name, 5)
		restricted = make_review_work_order(fg_item, bom.name, 7)
		user = create_user("wo-stock-entry-restricted@example.com", "Manufacturing User", "Stock User")
		add_user_permission("Work Order", allowed.name, user.name)

		with self.set_user(user.name):
			self.assertEqual(make_stock_entry(allowed.name, "Manufacture")["fg_completed_qty"], 5)
			self.assertRaises(frappe.PermissionError, make_stock_entry, restricted.name, "Manufacture")
			self.assertRaises(frappe.PermissionError, make_stock_return_entry, restricted.name)

	def test_default_warehouse_follows_company_user_permission(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		from erpnext.manufacturing.doctype.work_order.work_order import get_default_warehouse

		frappe.db.set_value("Company", "_Test Company", "default_wip_warehouse", "_Test Warehouse - _TC")
		user = create_user("wo-default-warehouse-planner@example.com", "Manufacturing User")
		add_user_permission("Company", "_Test Company", user.name)
		website_user = frappe.get_doc(
			{
				"doctype": "User",
				"email": "wo-default-warehouse-website@example.com",
				"first_name": "Website",
				"user_type": "Website User",
				"send_welcome_email": 0,
			}
		).insert(ignore_permissions=True)

		with self.set_user(user.name):
			defaults = get_default_warehouse("_Test Company")
			self.assertRaises(frappe.PermissionError, get_default_warehouse, "_Test Company 1")

		self.assertEqual(defaults["wip_warehouse"], "_Test Warehouse - _TC")
		with self.set_user(website_user.name):
			self.assertRaises(frappe.PermissionError, get_default_warehouse, "_Test Company")

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_qty_change_scales_a_normal_row_of_a_repeated_fixed_operation(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{"operation": operation, "workstation": workstation, "time_in_mins": 30, "fixed_time": 1},
				{"operation": operation, "workstation": workstation, "time_in_mins": 10},
			],
		)
		wo = make_review_work_order(fg_item, bom.name, 2, submit=False)
		before = [row.time_in_mins for row in wo.operations]

		wo.qty = 4
		wo.save()

		self.assertEqual(before, [30, 20])
		self.assertEqual([row.time_in_mins for row in wo.operations], [30, 40])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_qty_change_keeps_every_copy_of_a_shared_child_fixed_operation(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		child_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		child_bom = make_review_bom(
			child_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{"operation": operation, "workstation": workstation, "time_in_mins": 15, "fixed_time": 1}
			],
		)
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[{"operation": operation, "workstation": workstation, "time_in_mins": 10}],
		)
		wo = make_review_work_order(fg_item, bom.name, 2, submit=False)
		for _copy in range(2):
			wo.append(
				"operations",
				{
					"operation": operation,
					"workstation": workstation,
					"bom": child_bom.name,
					"time_in_mins": 15,
					"sequence_id": len(wo.operations) + 1,
				},
			)
		wo.save()

		wo.qty = 4
		wo.save()

		self.assertEqual([row.time_in_mins for row in wo.operations], [40, 15, 15])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_same_material_from_two_warehouses_keeps_its_rows(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		first_operation, workstation = make_review_operation()
		second_operation, _workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[
				{"item_code": rm_item, "qty": 1, "operation": first_operation},
				{"item_code": rm_item, "qty": 1, "operation": second_operation},
			],
			operations=[
				{"operation": first_operation, "workstation": workstation, "time_in_mins": 6},
				{"operation": second_operation, "workstation": _workstation, "time_in_mins": 6},
			],
		)
		wo = make_review_work_order(fg_item, bom.name, 4, submit=False)
		wo.required_items[1].source_warehouse = "_Test Warehouse 2 - _TC"
		wo.save()
		wo.submit()

		transfer = make_stock_entry(wo.name, "Material Transfer for Manufacture", 4)
		self.assertEqual(
			sorted((row["s_warehouse"], row["qty"]) for row in transfer["items"]),
			[("_Test Warehouse - _TC", 4), ("_Test Warehouse 2 - _TC", 4)],
		)

		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=4, basic_rate=100
		)
		first_warehouse_transfer = frappe.get_doc(transfer)
		first_warehouse_transfer.items = [
			row for row in first_warehouse_transfer.items if row.s_warehouse == "_Test Warehouse - _TC"
		]
		first_warehouse_transfer.submit()

		wo.reload()
		self.assertEqual(
			[(row.source_warehouse, row.transferred_qty) for row in wo.required_items],
			[("_Test Warehouse - _TC", 4), ("_Test Warehouse 2 - _TC", 0)],
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_create_bom_keeps_each_repeated_operation_row_settings(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{"operation": operation, "workstation": workstation, "time_in_mins": 30, "fixed_time": 1},
				{"operation": operation, "workstation": workstation, "time_in_mins": 10},
			],
		)
		wo = make_review_work_order(fg_item, bom.name, 2)

		new_bom = frappe.get_doc("Work Order", wo.name).make_bom()
		self.assertEqual(
			[(row.time_in_mins, cint(row.fixed_time)) for row in new_bom.operations], [(30, 1), (20, 0)]
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_create_bom_keeps_the_fixed_row_after_its_repeat_is_removed(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{"operation": operation, "workstation": workstation, "time_in_mins": 10},
				{"operation": operation, "workstation": workstation, "time_in_mins": 30, "fixed_time": 1},
			],
		)
		wo = make_review_work_order(fg_item, bom.name, 2, submit=False)
		wo.remove(wo.operations[0])
		wo.operations[0].sequence_id = 1
		wo.save()
		wo.submit()

		new_bom = frappe.get_doc("Work Order", wo.name).make_bom()
		self.assertEqual([(row.time_in_mins, cint(row.fixed_time)) for row in new_bom.operations], [(30, 1)])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_create_bom_does_not_copy_settings_to_a_replaced_operation(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		fixed_operation, workstation = make_review_operation()
		other_operation, _workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{
					"operation": fixed_operation,
					"workstation": workstation,
					"time_in_mins": 30,
					"fixed_time": 1,
				}
			],
		)
		wo = make_review_work_order(fg_item, bom.name, 2, submit=False)
		wo.operations[0].operation = other_operation
		wo.save()
		wo.submit()

		new_bom = frappe.get_doc("Work Order", wo.name).make_bom()
		self.assertEqual(
			[(row.operation, row.time_in_mins, cint(row.fixed_time)) for row in new_bom.operations],
			[(other_operation, 30, 0)],
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_create_bom_from_a_copied_work_order_keeps_the_fixed_row(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{"operation": operation, "workstation": workstation, "time_in_mins": 10},
				{"operation": operation, "workstation": workstation, "time_in_mins": 30, "fixed_time": 1},
			],
		)
		wo = make_review_work_order(fg_item, bom.name, 2, submit=False)
		wo.remove(wo.operations[0])
		wo.operations[0].sequence_id = 1
		wo.save()

		copy = frappe.copy_doc(wo, ignore_no_copy=False)
		copy.insert()
		copy.submit()

		new_bom = frappe.get_doc("Work Order", copy.name).make_bom()
		self.assertEqual([(row.time_in_mins, cint(row.fixed_time)) for row in new_bom.operations], [(30, 1)])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_create_bom_keeps_fixed_and_batch_operation_times(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		fixed_operation, workstation = make_review_operation()
		batch_operation, _workstation = make_review_operation()
		frappe.db.set_value("Operation", batch_operation, "create_job_card_based_on_batch_size", 1)
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{
					"operation": fixed_operation,
					"workstation": workstation,
					"time_in_mins": 30,
					"fixed_time": 1,
				},
				{
					"operation": batch_operation,
					"workstation": _workstation,
					"time_in_mins": 60,
					"batch_size": 10,
				},
			],
		)
		wo = make_review_work_order(fg_item, bom.name, 20)

		new_bom = frappe.get_doc("Work Order", wo.name).make_bom()
		self.assertEqual(
			[(row.operation, row.time_in_mins, row.fixed_time, row.batch_size) for row in new_bom.operations],
			[(fixed_operation, 30, 1, 1), (batch_operation, 60, 0, 10)],
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_create_bom_matches_operations_of_their_own_bom(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		sub_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		operation, workstation = make_review_operation()
		sub_bom = make_review_bom(
			sub_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{"operation": operation, "workstation": workstation, "time_in_mins": 10, "fixed_time": 1}
			],
		)
		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			operations=[
				{"operation": operation, "workstation": workstation, "time_in_mins": 30, "fixed_time": 1}
			],
		)
		wo = frappe.get_doc("Work Order", make_review_work_order(fg_item, bom.name, 2).name)
		wo.append(
			"operations",
			{
				"operation": operation,
				"bom": sub_bom.name,
				"workstation": workstation,
				"time_in_mins": 20,
				"batch_size": 10,
			},
		)

		new_bom = wo.make_bom()

		self.assertEqual(
			[(cint(row.fixed_time), row.time_in_mins) for row in new_bom.operations], [(1, 30), (0, 20)]
		)
		self.assertEqual(new_bom.operations[1].batch_size, 2)

		wo.qty = 2.5
		self.assertEqual(wo.make_bom().operations[1].batch_size, 2.5)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"make_serial_no_batch_from_work_order": 1})
	@ERPNextTestSuite.change_settings("Global Defaults", {"default_company": "_Test Company"})
	def test_amended_work_order_fills_reused_batches_before_new_ones(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		frappe.db.set_value(
			"Item",
			fg_item,
			{
				"has_serial_no": 1,
				"serial_no_series": f"{fg_item}.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": f"{fg_item}-B.#####",
			},
		)
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
		wo = make_review_work_order(fg_item, bom.name, 2, batch_size=2)
		wo.cancel()

		amended = frappe.copy_doc(wo)
		amended.update({"amended_from": wo.name, "docstatus": 0, "status": "Draft", "qty": 4})
		amended.insert()
		amended.submit()

		serials_per_batch = {}
		for batch_no in frappe.get_all("Serial No", filters={"item_code": fg_item}, pluck="batch_no"):
			serials_per_batch[batch_no] = serials_per_batch.get(batch_no, 0) + 1
		self.assertEqual(sorted(serials_per_batch.values()), [2, 2])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"allow_editing_of_items_and_quantities_in_work_order": 0}
	)
	def test_required_item_amount_follows_qty_change(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])

		wo = make_review_work_order(fg_item, bom.name, 5, submit=False)
		self.assertEqual(wo.required_items[0].amount, 500)

		wo.qty = 8
		wo.save()
		self.assertEqual(wo.required_items[0].amount, 800)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"allow_editing_of_items_and_quantities_in_work_order": 1}
	)
	def test_edited_required_items_get_fresh_rate(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		changed_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 250}).name
		added_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 40}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])

		wo = make_review_work_order(fg_item, bom.name, 5, submit=False)
		wo.required_items[0].item_code = changed_item
		wo.append(
			"required_items",
			{"item_code": added_item, "required_qty": 2, "source_warehouse": "_Test Warehouse - _TC"},
		)
		wo.save()
		self.assertEqual([(d.rate, d.amount) for d in wo.required_items], [(250, 1250), (40, 80)])

	def test_scrap_warehouse_defaults_from_company(self):
		frappe.db.set_value(
			"Company", "_Test Company", "default_scrap_warehouse", "_Test Scrap Warehouse - _TC"
		)
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])

		wo = make_review_work_order(fg_item, bom.name, 1, submit=False)

		self.assertEqual(wo.scrap_warehouse, "_Test Scrap Warehouse - _TC")

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"allow_editing_of_items_and_quantities_in_work_order": 1}
	)
	def test_added_required_item_gets_item_details(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		added_item = make_item(
			properties={"is_stock_item": 1, "valuation_rate": 40, "include_item_in_manufacturing": 1}
		)
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])

		wo = make_review_work_order(fg_item, bom.name, 5, submit=False)
		wo.append("required_items", {"item_code": added_item.name, "required_qty": 2})
		wo.save()

		row = wo.required_items[-1]
		self.assertEqual((row.item_name, row.include_item_in_manufacturing), (added_item.item_name, 1))

		# as the form adds it, with the check cleared by the user
		wo.append(
			"required_items",
			{"item_code": added_item.name, "item_name": added_item.item_name, "required_qty": 1},
		)
		wo.save()
		self.assertEqual(wo.required_items[-1].include_item_in_manufacturing, 0)

		# item changed through the API, details follow the new item
		changed_item = make_item(
			properties={"is_stock_item": 1, "valuation_rate": 30, "include_item_in_manufacturing": 0}
		)
		wo.required_items[0].item_code = changed_item.name
		wo.save()

		row = wo.required_items[0]
		self.assertEqual((row.item_name, row.include_item_in_manufacturing), (changed_item.item_name, 0))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"allow_editing_of_items_and_quantities_in_work_order": 1}
	)
	def test_added_required_item_rate_is_in_company_currency(self):
		price_list = frappe.get_doc(
			{
				"doctype": "Price List",
				"price_list_name": f"_Test USD Buying {frappe.generate_hash(length=6)}",
				"currency": "USD",
				"buying": 1,
			}
		).insert()
		rm_item = make_item(properties={"is_stock_item": 1}).name
		added_item = make_item(properties={"is_stock_item": 1}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		for item_code, rate in ((rm_item, 2), (added_item, 10)):
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"price_list": price_list.name,
					"item_code": item_code,
					"price_list_rate": rate,
				}
			).insert()

		bom = make_review_bom(
			fg_item,
			[{"item_code": rm_item, "qty": 1}],
			rm_cost_as_per="Price List",
			buying_price_list=price_list.name,
			currency="USD",
			conversion_rate=80,
		)
		wo = make_review_work_order(fg_item, bom.name, 1, submit=False)
		wo.append(
			"required_items",
			{"item_code": added_item, "required_qty": 1, "source_warehouse": "_Test Warehouse - _TC"},
		)
		wo.save()

		row = wo.required_items[1]
		self.assertEqual(row.rate, flt(10 * bom.plc_conversion_rate, row.precision("rate")))

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"allow_editing_of_items_and_quantities_in_work_order": 1}
	)
	def test_item_changed_before_first_save_gets_fresh_rate(self):
		rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
		changed_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 250}).name
		fg_item = make_item(properties={"is_stock_item": 1}).name
		bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])

		wo = frappe.new_doc(
			"Work Order", production_item=fg_item, bom_no=bom.name, qty=5, company="_Test Company"
		)
		wo.get_items_and_operations_from_bom()
		wo.required_items[0].item_code = changed_item
		wo.insert()
		self.assertEqual((wo.required_items[0].rate, wo.required_items[0].amount), (250, 1250))
		self.assertEqual(
			wo.required_items[0].item_name, frappe.db.get_value("Item", changed_item, "item_name")
		)

	def test_variant_work_order_requires_the_template_row_in_stock_uom(self):
		from erpnext.manufacturing.doctype.bom.test_bom import make_template_bom_with_box_row

		data = make_template_bom_with_box_row()
		variant_items = [
			{"item_code": data.template_rm, "variant_item_code": data.rm_variant, "qty": 4, "uom": "Box"}
		]
		wo = make_work_order(
			data.bom, data.variant, 2, "_Test Company", variant_items=variant_items, use_multi_level_bom=0
		)
		wo.wip_warehouse = wo.fg_warehouse = "_Test Warehouse - _TC"
		wo.insert()

		row = wo.required_items[0]
		self.assertEqual((row.item_code, row.required_qty, row.stock_uom), (data.rm_variant, 40, "Nos"))
		self.assertEqual((row.rate, row.amount), (5, 200))

	def test_bom_that_only_consumes_the_item_is_rejected(self):
		raw_material = make_item(properties={"is_stock_item": 1}).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=finished_good, raw_materials=[raw_material])

		wo = make_wo_order_test_record(production_item=raw_material, bom_no=bom.name, do_not_save=True)
		with self.assertRaisesRegex(frappe.ValidationError, "does not belong to Item"):
			wo.insert()

	def test_over_consumption_with_skip_transfer_reserves_nothing(self):
		"""A Work Order that consumed more than it needs must not lower the reservation of others."""
		warehouse = "_Test Warehouse - _TC"
		raw_material, finished_good = (make_item(properties={"is_stock_item": 1}).name for _ in range(2))
		test_stock_entry.make_stock_entry(item_code=raw_material, target=warehouse, qty=40, basic_rate=10)
		make_bom(item=finished_good, raw_materials=[raw_material], source_warehouse=warehouse)

		work_orders = [
			make_wo_order_test_record(
				production_item=finished_good,
				qty=qty,
				skip_transfer=1,
				source_warehouse=warehouse,
				wip_warehouse=warehouse,
				fg_warehouse="Finished Goods - _TC",
			)
			for qty in (10, 5)
		]

		stock_entry = frappe.get_doc(make_stock_entry(work_orders[0].name, "Manufacture", 5))
		for row in stock_entry.items:
			if row.item_code == raw_material:
				row.qty = row.transfer_qty = 12
		stock_entry.submit()

		reserved_qty = frappe.db.get_value(
			"Bin", {"item_code": raw_material, "warehouse": warehouse}, "reserved_qty_for_production"
		)
		self.assertEqual(reserved_qty, 5)


def prepare_data_for_fg_conversion_test(qty=10, stock_uom=None):
	suffix = f" {stock_uom}" if stock_uom else ""
	properties = {"is_stock_item": 1, "stock_uom": stock_uom or "Nos"}
	fg_item = make_item(f"_Test FG Conversion Item{suffix}", {**properties, "allow_alternative_item": 1}).name
	alt_item = make_item(f"_Test FG Conversion Alt Item{suffix}", properties).name
	other_item = make_item(f"_Test FG Conversion Other Item{suffix}", properties).name
	rm_item = make_item(f"_Test FG Conversion RM{suffix}", {**properties, "valuation_rate": 100}).name

	frappe.db.set_value("Item", fg_item, "allow_alternative_item", 1)
	if not frappe.db.exists("Item Alternative", {"item_code": fg_item, "alternative_item_code": alt_item}):
		frappe.get_doc(
			{"doctype": "Item Alternative", "item_code": fg_item, "alternative_item_code": alt_item}
		).insert()

	bom = frappe.get_doc(
		{
			"doctype": "BOM",
			"item": fg_item,
			"currency": "INR",
			"quantity": 1,
			"company": "_Test Company",
		}
	)
	bom.append("items", {"item_code": rm_item, "qty": 1})
	bom.insert()
	bom.submit()

	wo_order = make_wo_order_test_record(
		production_item=fg_item,
		bom_no=bom.name,
		qty=qty,
		stock_uom=stock_uom,
		skip_transfer=1,
		source_warehouse="_Test Warehouse - _TC",
	)

	test_stock_entry.make_stock_entry(
		item_code=rm_item, target="_Test Warehouse - _TC", qty=qty, basic_rate=100
	)

	manufacture_entry = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", qty))
	manufacture_entry.insert()
	manufacture_entry.submit()

	return wo_order, alt_item, other_item


def get_reserved_entries(voucher_no, warehouse=None):
	doctype = frappe.qb.DocType("Stock Reservation Entry")
	sabb = frappe.qb.DocType("Serial and Batch Entry")

	query = (
		frappe.qb.from_(doctype)
		.left_join(sabb)
		.on(doctype.name == sabb.parent)
		.select(
			doctype.name,
			doctype.item_code,
			doctype.warehouse,
			doctype.reserved_qty,
			sabb.serial_no,
			sabb.batch_no,
			sabb.qty,
			sabb.delivered_qty,
		)
		.where((doctype.voucher_no == voucher_no) & (doctype.docstatus == 1))
	)

	if warehouse:
		query = query.where(doctype.warehouse == warehouse)

	reservation_entries = query.run(as_dict=True)

	_reserved_item = frappe._dict({})
	for entry in reservation_entries:
		key = (entry.item_code, entry.warehouse)
		if key not in _reserved_item:
			_reserved_item[key] = frappe._dict(
				{
					"reserved_qty": 0,
					"serial_nos": [],
					"batch_nos": defaultdict(int),
					"serial_batches": defaultdict(list),
				}
			)

		_reserved_item[key].reserved_qty += entry.qty
		if entry.batch_no:
			_reserved_item[key].batch_nos[entry.batch_no] += entry.qty
			if entry.serial_no:
				_reserved_item[key].serial_batches[entry.batch_no].append(entry.serial_no)
		if entry.serial_no:
			_reserved_item[key].serial_nos.append(entry.serial_no)

	return _reserved_item


def make_stock_in_entries_and_get_batches(rm_item, source_warehouse, wip_warehouse):
	from erpnext.stock.doctype.stock_entry.test_stock_entry import (
		make_stock_entry as make_stock_entry_test_record,
	)

	batches = []
	for qty, rate in ((5, 100), (5, 200)):
		stock_entry = make_stock_entry_test_record(
			item_code=rm_item,
			target=source_warehouse,
			qty=qty,
			basic_rate=rate,
		)
		stock_entry.submit()
		stock_entry.reload()

		batch_no = get_batch_from_bundle(stock_entry.items[0].serial_and_batch_bundle)
		batch_doc = frappe.get_doc("Batch", batch_no)

		# keep early expiry date for the batch having rate 200
		days = 10 if rate == 100 else 1
		batch_doc.db_set("expiry_date", add_to_date(now(), days=days))

		batches.append(batch_no)

		stock_entry = make_stock_entry_test_record(
			item_code=rm_item,
			target=wip_warehouse,
			qty=qty,
			basic_rate=rate,
		)
		stock_entry.submit()
		stock_entry.reload()
		batch_no = get_batch_from_bundle(stock_entry.items[0].serial_and_batch_bundle)
		batch_doc = frappe.get_doc("Batch", batch_no)
		batch_doc.db_set("expiry_date", add_to_date(now(), days=10))

	return batches


def make_operation(**kwargs):
	kwargs = frappe._dict(kwargs)

	operation_doc = frappe.get_doc(
		{
			"doctype": "Operation",
			"name": kwargs.operation,
			"workstation": kwargs.workstation,
		}
	)
	operation_doc.insert()

	return operation_doc


def make_workstation(**kwargs):
	kwargs = frappe._dict(kwargs)

	workstation_doc = frappe.get_doc(
		{
			"doctype": "Workstation",
			"workstation_name": kwargs.workstation,
			"workstation_type": kwargs.workstation_type,
			"production_capacity": kwargs.production_capacity or 0,
			"hour_rate": kwargs.hour_rate or 100,
		}
	)
	workstation_doc.insert()

	return workstation_doc


def prepare_boms_for_sub_assembly_test():
	if not frappe.db.exists("BOM", {"item": "Test Final SF Item 1"}):
		bom = make_bom(
			item="Test Final SF Item 1",
			source_warehouse="Stores - _TC",
			currency="INR",
			raw_materials=["Test Final RM Item 1"],
			operating_cost_per_bom_quantity=100,
			do_not_submit=True,
		)

		bom.append(
			"secondary_items",
			{
				"item_code": "Test Final Scrap Item 1",
				"secondary_item_type": "Scrap",
				"qty": 1,
				"valuation_type": "Valuation Rate",
			},
		)

		bom.submit()

	if not frappe.db.exists("BOM", {"item": "Test Final SF Item 2"}):
		bom = make_bom(
			item="Test Final SF Item 2",
			source_warehouse="Stores - _TC",
			currency="INR",
			raw_materials=["Test Final RM Item 2"],
			operating_cost_per_bom_quantity=200,
			do_not_submit=True,
		)

		bom.append(
			"secondary_items",
			{
				"item_code": "Test Final Scrap Item 2",
				"secondary_item_type": "Scrap",
				"qty": 1,
				"valuation_type": "Valuation Rate",
			},
		)

		bom.submit()

	if not frappe.db.exists("BOM", {"item": "Test Final FG Item"}):
		bom = make_bom(
			item="Test Final FG Item",
			source_warehouse="Stores - _TC",
			currency="INR",
			raw_materials=["Test Final SF Item 1", "Test Final SF Item 2"],
		)


def prepare_data_for_workstation_type_check():
	from erpnext.manufacturing.doctype.operation.test_operation import make_operation
	from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation
	from erpnext.manufacturing.doctype.workstation_type.test_workstation_type import (
		create_workstation_type,
	)

	workstation_types = ["Workstation Type 1", "Workstation Type 2", "Workstation Type 3"]
	for workstation_type in workstation_types:
		create_workstation_type(workstation_type=workstation_type)

	operations = ["Cutting", "Sewing", "Packing"]
	for operation in operations:
		make_operation(
			{
				"operation": operation,
			}
		)

	workstations = [
		{
			"workstation": "Workstation 1",
			"workstation_type": "Workstation Type 1",
		},
		{
			"workstation": "Workstation 2",
			"workstation_type": "Workstation Type 1",
		},
		{
			"workstation": "Workstation 3",
			"workstation_type": "Workstation Type 2",
		},
		{
			"workstation": "Workstation 4",
			"workstation_type": "Workstation Type 2",
		},
		{
			"workstation": "Workstation 5",
			"workstation_type": "Workstation Type 3",
		},
		{
			"workstation": "Workstation 6",
			"workstation_type": "Workstation Type 3",
		},
	]

	for row in workstations:
		make_workstation(row)

	fg_item = make_item(
		"Test FG Item For Workstation Type",
		{
			"is_stock_item": 1,
		},
	)

	rm_item = make_item(
		"Test RM Item For Workstation Type",
		{
			"is_stock_item": 1,
		},
	)

	if not frappe.db.exists("BOM", {"item": fg_item.name}):
		bom_doc = make_bom(
			item=fg_item.name,
			source_warehouse="Stores - _TC",
			raw_materials=[rm_item.name],
			do_not_submit=True,
		)

		submit_bom = False
		for index, operation in enumerate(operations):
			if not frappe.db.exists("BOM Operation", {"parent": bom_doc.name, "operation": operation}):
				bom_doc.append(
					"operations",
					{
						"operation": operation,
						"time_in_mins": 30,
						"hour_rate": 100,
						"workstation_type": workstation_types[index],
					},
				)

				submit_bom = True

		if submit_bom:
			bom_doc.submit()


def prepare_data_for_backflush_based_on_materials_transferred():
	batch_item_doc = make_item(
		"Test Batch MCC Keyboard",
		{
			"is_stock_item": 1,
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_number_series": "TBMK.#####",
			"valuation_rate": 100,
			"stock_uom": "Nos",
		},
	)

	item = make_item(
		"Test FG Item with Batch Raw Materials",
		{
			"is_stock_item": 1,
		},
	)

	make_bom(item=item.name, source_warehouse="Stores - _TC", raw_materials=[batch_item_doc.name])

	# Make additional items not attached to a BOM
	make_item(
		"Test Batch Battery Consumable",
		{
			"is_stock_item": 1,
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_number_series": "TBMK.#####",
			"valuation_rate": 2.33,
			"stock_uom": "Nos",
		},
	)
	make_item(
		"Test Serial Battery Consumable",
		{
			"is_stock_item": 1,
			"has_serial_no": 1,
			"serial_no_series": "TSBH.#####",
			"valuation_rate": 3.33,
			"stock_uom": "Nos",
		},
	)

	sn_item_doc = make_item(
		"Test Serial No BTT Headphone",
		{
			"is_stock_item": 1,
			"has_serial_no": 1,
			"serial_no_series": "TSBH.#####",
			"valuation_rate": 100,
			"stock_uom": "Nos",
		},
	)

	item = make_item(
		"Test FG Item with Serial No Raw Materials",
		{
			"is_stock_item": 1,
		},
	)

	make_bom(item=item.name, source_warehouse="Stores - _TC", raw_materials=[sn_item_doc.name])

	sn_batch_item_doc = make_item(
		"Test Batch Serial No WebCam",
		{
			"is_stock_item": 1,
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_number_series": "TBSW.#####",
			"has_serial_no": 1,
			"serial_no_series": "TBSWC.#####",
			"valuation_rate": 100,
			"stock_uom": "Nos",
		},
	)

	item = make_item(
		"Test FG Item with Serial & Batch No Raw Materials",
		{
			"is_stock_item": 1,
		},
	)

	make_bom(item=item.name, source_warehouse="Stores - _TC", raw_materials=[sn_batch_item_doc.name])


def update_job_card(job_card, jc_qty=None, days=None):
	employee = frappe.db.get_value("Employee", {"status": "Active"}, "name")
	job_card_doc = frappe.get_doc("Job Card", job_card)
	job_card_doc.set(
		"secondary_items",
		[
			{"item_code": "Test RM Item 1 for Scrap Item Test", "stock_qty": 2},
			{"item_code": "Test RM Item 2 for Scrap Item Test", "stock_qty": 2},
		],
	)

	if jc_qty:
		job_card_doc.for_quantity = jc_qty

	for row in job_card_doc.scheduled_time_logs:
		job_card_doc.append(
			"time_logs",
			{
				"from_time": row.from_time,
				"to_time": row.to_time,
				"employee": employee,
				"time_in_mins": 60,
				"completed_qty": 0.0,
			},
		)

	if not job_card_doc.time_logs and days:
		planned_start_time = add_days(now(), days=days)
		job_card_doc.append(
			"time_logs",
			{
				"from_time": planned_start_time,
				"to_time": add_to_date(planned_start_time, minutes=60),
				"employee": employee,
				"time_in_mins": 60,
				"completed_qty": 0.0,
			},
		)

	job_card_doc.time_logs[0].completed_qty = job_card_doc.for_quantity

	job_card_doc.submit()


def get_secondary_item_details(bom_no):
	secondary_items = {}
	for item in frappe.get_all(
		"BOM Secondary Item", filters={"parent": bom_no}, fields=["item_code", "stock_qty"]
	):
		secondary_items[item.item_code] = item.stock_qty

	return secondary_items


def allow_overproduction(fieldname, percentage):
	doc = frappe.get_doc("Manufacturing Settings")
	doc.update({fieldname: percentage})
	doc.save()


def allow_alternative_item(work_order, item_code, alternative_item_code):
	work_order.db_set("allow_alternative_item", 1)
	frappe.db.set_value("Item", item_code, "allow_alternative_item", 1)
	if not frappe.db.exists(
		"Item Alternative", {"item_code": item_code, "alternative_item_code": alternative_item_code}
	):
		frappe.get_doc(
			{
				"doctype": "Item Alternative",
				"item_code": item_code,
				"alternative_item_code": alternative_item_code,
			}
		).insert()


def make_sub_assembly_co_product_entry(sub_bom_qty=1, process_loss_per=0):
	"""Submit a Manufacture entry for 1 FG made of 1 SA (1 RMA at 100, 20% co-product) and 1 RMB at 900."""
	rm_a, rm_b = make_co_product_raw_materials()
	sub_assembly, fg_item, co_product = (
		make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(3)
	)
	sub_bom = make_co_product_bom(
		sub_assembly,
		[(rm_a, sub_bom_qty, None)],
		co_product,
		quantity=sub_bom_qty,
		co_product_qty=2,
		process_loss_per=process_loss_per,
	)
	bom = make_co_product_bom(fg_item, [(sub_assembly, 1, sub_bom), (rm_b, 1, None)])
	se_doc = make_multi_level_manufacture_entry(fg_item, bom)

	names = {fg_item: "fg_item", co_product: "co_product"}
	return {names[d.item_code]: d.amount for d in se_doc.items if d.item_code in names}


def make_co_product_raw_materials():
	"""RMA at 100 and RMB at 900, 5 of each in _Test Warehouse - _TC."""
	rm_a, rm_b = (make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name for _ in range(2))
	for item, rate in ((rm_a, 100), (rm_b, 900)):
		test_stock_entry.make_stock_entry(
			item_code=item, target="_Test Warehouse - _TC", qty=5, basic_rate=rate
		)

	return rm_a, rm_b


def make_co_product_bom(
	item,
	components,
	co_product=None,
	quantity=1,
	co_product_qty=1,
	process_loss_per=0,
	process_loss_percentage=0,
):
	"""Submit a BOM of (item_code, qty, bom_no) components, with a 20% of Component Cost co-product."""
	bom = frappe.new_doc("BOM")
	bom.update(
		{
			"item": item,
			"quantity": quantity,
			"company": "_Test Company",
			"currency": "INR",
			"process_loss_percentage": process_loss_percentage,
		}
	)
	for item_code, qty, bom_no in components:
		bom.append("items", {"item_code": item_code, "qty": qty, "bom_no": bom_no})

	if co_product:
		bom.append(
			"secondary_items",
			{
				"item_code": co_product,
				"secondary_item_type": "Co-Product",
				"qty": co_product_qty,
				"process_loss_per": process_loss_per,
				"cost_allocation_per": 20,
				"valuation_type": "% of Component Cost",
			},
		)

	bom.submit()
	return bom.name


def make_multi_level_manufacture_entry(fg_item, bom_no):
	"""Submit a Manufacture entry for 1 FG of a multi-level Work Order."""
	wo_order = make_wo_order_test_record(
		production_item=fg_item,
		bom_no=bom_no,
		qty=1,
		use_multi_level_bom=1,
		skip_transfer=1,
		source_warehouse="_Test Warehouse - _TC",
	)
	se_doc = frappe.get_doc(make_stock_entry(wo_order.name, "Manufacture", 1))
	se_doc.insert()
	se_doc.submit()
	return se_doc


def make_whole_number_partial_work_order(
	rm_qty, scrap_item=None, scrap_valuation_type="Valuation Rate", kg_rm_qty=0
):
	"""Work Order for 4 Nos of a finished good that needs rm_qty Nos of a whole-number raw material
	at 100 and kg_rm_qty Kg of another at 1, and makes 1 Nos of scrap_item per finished good, valued at 10 each."""
	frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)
	rm_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Nos", "valuation_rate": 100}).name
	fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name
	bom = make_bom(
		item=fg_item, quantity=4, raw_materials=[rm_item], rm_qty=rm_qty, currency="INR", do_not_save=True
	)
	if kg_rm_qty:
		kg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg", "valuation_rate": 1}).name
		bom.append(
			"items", {"item_code": kg_item, "qty": kg_rm_qty, "uom": "Kg", "stock_uom": "Kg", "rate": 1}
		)
		test_stock_entry.make_stock_entry(
			item_code=kg_item, target="Stores - _TC", qty=kg_rm_qty, basic_rate=1
		)
	if scrap_item:
		bom.append(
			"secondary_items",
			{
				"secondary_item_type": "Scrap",
				"item_code": scrap_item,
				"qty": 4,
				"uom": "Nos",
				"valuation_type": scrap_valuation_type,
				"cost": 40 if scrap_valuation_type == "Manual" else 0,
			},
		)
	bom.insert()
	bom.submit()
	test_stock_entry.make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=4, basic_rate=100)
	work_order = make_wo_order_test_record(
		production_item=fg_item, bom_no=bom.name, qty=4, skip_transfer=1, source_warehouse="Stores - _TC"
	)
	return work_order, rm_item


def submit_manufacture_of_one(work_order):
	manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", 1))
	manufacture.submit()
	return manufacture


def get_partial_manufacture_scrap_rates(scrap_valuation_type, kg_rm_qty=0):
	"""(finished good, scrap) valuation rates of four Manufactures of 1 against a Work Order that needs 1 Nos."""
	scrap_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Nos", "valuation_rate": 10}).name
	work_order, _rm_item = make_whole_number_partial_work_order(
		rm_qty=1, scrap_item=scrap_item, scrap_valuation_type=scrap_valuation_type, kg_rm_qty=kg_rm_qty
	)

	rates = []
	for _ in range(4):
		manufacture = submit_manufacture_of_one(work_order)
		fg_row = next(row for row in manufacture.items if row.is_finished_item)
		scrap_row = next(row for row in manufacture.items if row.item_code == scrap_item)
		rates.append((fg_row.valuation_rate, scrap_row.valuation_rate))

	return rates


def make_whole_number_work_order(name, rm_properties=None, rm_row_uom=None):
	"""Work order that turned 4 of a raw material's stock UOM into 3 Nos of a finished good. rm_row_uom
	is the (uom, conversion_factor) the manufacture entry consumes the raw material in."""
	from erpnext.stock.doctype.stock_entry.test_stock_entry import (
		make_stock_entry as make_stock_entry_test_record,
	)

	wip_wh = "_Test Warehouse - _TC"
	rm_item = make_item(f"{name} RM", {"is_stock_item": 1, "stock_uom": "Nos", **(rm_properties or {})}).name
	fg_item = make_item(f"{name} FG", {"is_stock_item": 1, "stock_uom": "Nos"}).name
	bom = make_bom(item=fg_item, quantity=3, raw_materials=[rm_item], rm_qty=4)
	wo = make_wo_order_test_record(
		production_item=fg_item, qty=3, bom_no=bom.name, skip_transfer=1, source_warehouse=wip_wh
	)
	receipt = make_stock_entry_test_record(
		item_code=rm_item, purpose="Material Receipt", target=wip_wh, qty=4, basic_rate=100
	)

	se_manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 3))
	for row in se_manufacture.items:
		if row.item_code == rm_item and rm_row_uom:
			row.uom, row.conversion_factor = rm_row_uom
			row.qty = 4 / row.conversion_factor
		if row.item_code == rm_item and receipt.items[0].serial_and_batch_bundle:
			row.batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
			row.use_serial_batch_fields = 1
	se_manufacture.save()
	se_manufacture.submit()
	return wo, rm_item


def make_batch_finished_good_work_order(fg_properties=None, process_loss_percentage=0):
	rm_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
	fg_item = make_item(
		properties={
			"is_stock_item": 1,
			"stock_uom": "Kg",
			"has_batch_no": 1,
			"create_new_batch": 1,
			**(fg_properties or {}),
		}
	).name
	make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=1, process_loss_percentage=process_loss_percentage)
	test_stock_entry.make_stock_entry(
		item_code=rm_item, target="_Test Warehouse - _TC", qty=10, basic_rate=100
	)
	return make_wo_order_test_record(
		item=fg_item, qty=10, skip_transfer=True, source_warehouse="_Test Warehouse - _TC"
	)


def make_mixed_transfer_work_order():
	"""Work Order for 10 with 4 transferred directly and 6 through a Pick List."""
	from erpnext.manufacturing.doctype.work_order.mapper import create_pick_list
	from erpnext.stock.doctype.pick_list.mapper import create_stock_entry

	rm_item = make_item(properties={"is_stock_item": 1}).name
	fg_item = make_item(properties={"is_stock_item": 1}).name
	bom = make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=2)
	test_stock_entry.make_stock_entry(item_code=rm_item, target="Stores - _TC", qty=20, basic_rate=100)
	work_order = make_wo_order_test_record(
		production_item=fg_item, bom_no=bom.name, qty=10, source_warehouse="Stores - _TC"
	)
	frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 4)).submit()
	pick_list = create_pick_list(work_order.name, for_qty=6)
	pick_list.submit()
	frappe.get_doc(create_stock_entry(pick_list.as_dict())).submit()
	return work_order.reload()


def make_wo_order_test_record(**args):
	args = frappe._dict(args)
	if args.company and args.company != "_Test Company":
		warehouse_map = {"fg_warehouse": "_Test FG Warehouse", "wip_warehouse": "_Test WIP Warehouse"}

		for attr, wh_name in warehouse_map.items():
			if not args.get(attr):
				args[attr] = create_warehouse(wh_name, company=args.company)

	wo_order = frappe.new_doc("Work Order")
	wo_order.production_item = args.production_item or args.item or args.item_code or "_Test FG Item"
	wo_order.bom_no = args.bom_no or frappe.db.get_value(
		"BOM", {"item": wo_order.production_item, "is_active": 1, "is_default": 1}
	)
	wo_order.qty = args.qty or 10
	wo_order.reserve_stock = args.reserve_stock or 0
	wo_order.wip_warehouse = args.wip_warehouse or "_Test Warehouse - _TC"
	wo_order.fg_warehouse = args.fg_warehouse or "_Test Warehouse 1 - _TC"
	wo_order.scrap_warehouse = args.fg_warehouse or "_Test Scrap Warehouse - _TC"
	wo_order.company = args.company or "_Test Company"
	wo_order.stock_uom = args.stock_uom or "_Test UOM"
	wo_order.use_multi_level_bom = args.use_multi_level_bom or 0
	wo_order.skip_transfer = args.skip_transfer or 0
	wo_order.allow_alternative_item = args.allow_alternative_item or 0
	wo_order.get_items_and_operations_from_bom()
	wo_order.sales_order = args.sales_order or None
	wo_order.planned_start_date = args.planned_start_date or now()
	wo_order.transfer_material_against = args.transfer_material_against or "Work Order"
	wo_order.from_wip_warehouse = args.from_wip_warehouse or 0
	wo_order.batch_size = args.batch_size or 0
	wo_order.status = args.status or "Draft"

	if args.source_warehouse:
		wo_order.source_warehouse = args.source_warehouse
	# every required item needs a source warehouse to submit
	for item in wo_order.get("required_items"):
		item.source_warehouse = args.source_warehouse or item.source_warehouse or wo_order.wip_warehouse

	if not args.do_not_save:
		wo_order.insert()

		if not args.do_not_submit:
			wo_order.submit()
	return wo_order


def make_transfer_based_work_order(components, process_loss_percentage=0):
	"""Work Order for 10 Kg with 10 Kg of each raw material transferred."""
	company = "_Test Company with perpetual inventory"
	raw_materials = [make_item(properties={"stock_uom": "Kg"}).name for _ in range(components)]
	finished_good = make_item(properties={"stock_uom": "Kg"}).name
	for item in raw_materials:
		test_stock_entry.make_stock_entry(
			item_code=item, company=company, target="Stores - TCP1", qty=10, basic_rate=10
		)

	bom = make_bom(
		item=finished_good,
		company=company,
		currency="INR",
		quantity=10,
		raw_materials=raw_materials,
		rm_qty=10,
		process_loss_percentage=process_loss_percentage,
		do_not_save=True,
	)
	bom.insert()
	bom.submit()
	work_order = make_wo_order_test_record(
		production_item=finished_good,
		bom_no=bom.name,
		company=company,
		qty=10,
		stock_uom="Kg",
		source_warehouse="Stores - TCP1",
		wip_warehouse="Work In Progress - TCP1",
		fg_warehouse="Finished Goods - TCP1",
	)
	frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 10)).submit()
	return work_order, raw_materials


def make_transferred_consumption_work_order(
	rm_qty=2, transferred_rm_qty=None, process_loss_percentage=0, rm_properties=None, rm_rate=100
):
	"""Work Order for 10 FG with its materials transferred, or `transferred_rm_qty` of them."""
	rm_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg", **(rm_properties or {})}).name
	fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
	bom = make_bom(
		item=fg_item, raw_materials=[rm_item], rm_qty=rm_qty, process_loss_percentage=process_loss_percentage
	)
	receipt = test_stock_entry.make_stock_entry(
		item_code=rm_item, target="Stores - _TC", qty=rm_qty * 10, basic_rate=rm_rate, do_not_save=True
	)
	receipt.items[0].allow_zero_valuation_rate = not rm_rate
	receipt.submit()
	work_order = make_wo_order_test_record(
		production_item=fg_item, bom_no=bom.name, qty=10, source_warehouse="Stores - _TC"
	)
	transfer = frappe.get_doc(make_stock_entry(work_order.name, "Material Transfer for Manufacture", 10))
	if transferred_rm_qty:
		transfer.items[0].qty = transferred_rm_qty
	transfer.submit()
	return work_order


def make_one_warehouse_work_order(qty, required_qty, stock_qty, received_qty=None):
	warehouse = "_Test Warehouse - _TC"
	rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100, "stock_uom": "Kg"}).name
	fg_item = make_item(properties={"is_stock_item": 1}).name
	bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": required_qty}], quantity=qty)
	test_stock_entry.make_stock_entry(item_code=rm_item, target=warehouse, qty=stock_qty, basic_rate=100)
	wo = make_review_work_order(fg_item, bom.name, qty, reserve_stock=1, wip_warehouse=warehouse)
	test_stock_entry.make_stock_entry(
		item_code=rm_item, target=warehouse, qty=received_qty or required_qty, basic_rate=100
	)
	return wo, rm_item


def make_work_order_with_reserved_sub_assembly():
	warehouse = "_Test Warehouse - _TC"
	rm_item, sub_assembly, fg_item = (
		make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name for _i in range(3)
	)
	sub_assembly_bom = make_review_bom(sub_assembly, [{"item_code": rm_item, "qty": 1}])
	make_review_bom(fg_item, [{"item_code": sub_assembly, "qty": 1, "bom_no": sub_assembly_bom.name}])
	test_stock_entry.make_stock_entry(item_code=rm_item, target=warehouse, qty=10, basic_rate=100)

	plan = create_production_plan(
		item_code=fg_item,
		planned_qty=10,
		ignore_existing_ordered_qty=1,
		skip_getting_mr_items=1,
		do_not_submit=1,
		warehouse=warehouse,
		sub_assembly_warehouse=warehouse,
		reserve_stock=1,
	)
	plan.get_sub_assembly_items()
	plan.submit()
	plan.make_work_order()

	work_orders = {}
	for name in frappe.get_all("Work Order", {"production_plan": plan.name}, pluck="name"):
		wo = frappe.get_doc("Work Order", name)
		wo.update({"reserve_stock": 1, "source_warehouse": warehouse, "wip_warehouse": warehouse})
		wo.required_items[0].source_warehouse = warehouse
		wo.submit()
		work_orders[wo.production_item] = wo

	sub_assembly_work_order = work_orders[sub_assembly].name
	for purpose in ("Material Transfer for Manufacture", "Manufacture"):
		frappe.get_doc(make_stock_entry(sub_assembly_work_order, purpose, 10)).submit()

	return work_orders[fg_item], sub_assembly


def get_open_reserved_qty(wo, item_code):
	reservations = frappe.get_all(
		"Stock Reservation Entry",
		filters={"voucher_no": wo.name, "item_code": item_code, "docstatus": 1},
		fields=["reserved_qty", "transferred_qty", "delivered_qty", "consumed_qty"],
	)
	return flt(
		sum(r.reserved_qty - r.transferred_qty - r.delivered_qty - r.consumed_qty for r in reservations), 3
	)


def make_manufacture_entry_without_materials(work_order, qty, submit=True):
	"""Manufacture entry holding only the finished good, as its materials were consumed separately."""
	manufacture = frappe.get_doc(make_stock_entry(work_order.name, "Manufacture", qty))
	manufacture.set("items", [row for row in manufacture.items if row.is_finished_item])
	return manufacture.submit() if submit else manufacture


def make_partially_reserved_work_order(rm_item, rm_properties=None):
	"""Work Order needing 10 of `rm_item`, submitted with 4 on hand, then 26 more received."""
	from erpnext.stock.doctype.stock_entry.stock_entry_utils import (
		make_stock_entry as make_stock_entry_test_record,
	)

	source_warehouse = "Stores - _TC"
	production_item = make_item(properties={"is_stock_item": 1}).name
	make_item(rm_item, {"is_stock_item": 1, **(rm_properties or {})})
	make_bom(item=production_item, source_warehouse=source_warehouse, raw_materials=[rm_item])

	make_stock_entry_test_record(item_code=rm_item, target=source_warehouse, qty=4, basic_rate=100)
	wo = make_wo_order_test_record(
		item=production_item, qty=10, reserve_stock=1, source_warehouse=source_warehouse
	)
	make_stock_entry_test_record(item_code=rm_item, target=source_warehouse, qty=26, basic_rate=100)
	return wo


def make_batch_reserved_work_order(rm_item, batch_qtys):
	"""Work Order reserving one batch of `rm_item` per qty in `batch_qtys`, in that order."""
	source_warehouse = "Stores - _TC"
	production_item = make_item(properties={"is_stock_item": 1}).name
	make_item(rm_item, {"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1})
	make_bom(item=production_item, source_warehouse=source_warehouse, raw_materials=[rm_item])

	batches = []
	for qty in batch_qtys:
		receipt = test_stock_entry.make_stock_entry(
			item_code=rm_item, target=source_warehouse, qty=qty, basic_rate=100
		)
		batches.append(get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle))

	wo = make_wo_order_test_record(
		item=production_item, qty=sum(batch_qtys), reserve_stock=1, source_warehouse=source_warehouse
	)
	return wo, batches


def get_unreserved_items(wo):
	"""Rows the Reserve dialog sends: the unreserved qty of each required item."""
	wo.reload()
	return [
		{
			"work_order_item": row.name,
			"item_code": row.item_code,
			"warehouse": row.source_warehouse,
			"required_qty": row.required_qty - row.stock_reserved_qty,
		}
		for row in wo.required_items
	]


def make_review_bom(fg_item, rows, quantity=1, operations=None, **kwargs):
	bom = frappe.get_doc(
		{
			"doctype": "BOM",
			"item": fg_item,
			"company": "_Test Company",
			"currency": "INR",
			"quantity": quantity,
			"rm_cost_as_per": "Valuation Rate",
			"with_operations": 1 if operations else 0,
			"items": rows,
			"operations": operations or [],
			**kwargs,
		}
	)
	bom.insert()
	bom.submit()
	return bom


def make_review_operation(hour_rate=600):
	workstation = make_workstation(
		workstation=f"_Test WO Review Workstation {frappe.generate_hash(length=6)}", hour_rate=hour_rate
	)
	operation = make_operation(
		operation=f"_Test WO Review Operation {frappe.generate_hash(length=6)}",
		workstation=workstation.name,
	)
	return operation.name, workstation.name


def make_work_order_with_process_loss(qty=10, process_loss_qty=2, bom_qty=1, rm_uom="_Test UOM"):
	rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100, "stock_uom": rm_uom}).name
	fg_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
	bom = make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}], quantity=bom_qty)
	test_stock_entry.make_stock_entry(
		item_code=rm_item, target="_Test Warehouse - _TC", qty=20, basic_rate=100
	)
	wo = make_review_work_order(fg_item, bom.name, qty)
	frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", qty)).submit()

	manufacture = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", qty))
	manufacture.process_loss_qty = process_loss_qty
	for item in manufacture.items:
		if item.is_finished_item:
			item.qty = qty - process_loss_qty
	manufacture.submit()
	wo.reload()
	return wo


def make_review_work_order(fg_item, bom_no, qty, submit=True, **kwargs):
	wo = frappe.get_doc(
		{
			"doctype": "Work Order",
			"production_item": fg_item,
			"bom_no": bom_no,
			"qty": qty,
			"company": "_Test Company",
			"source_warehouse": "_Test Warehouse - _TC",
			"wip_warehouse": "_Test Warehouse 1 - _TC",
			"fg_warehouse": "_Test Warehouse 2 - _TC",
			"planned_start_date": now(),
			**kwargs,
		}
	)
	wo.get_items_and_operations_from_bom()
	wo.insert()
	if submit:
		wo.submit()
	return wo


def make_bundle_fg_items(count, rm_qty=0):
	rm_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 100}).name
	if rm_qty:
		test_stock_entry.make_stock_entry(
			item_code=rm_item, target="_Test Warehouse - _TC", qty=rm_qty, basic_rate=100
		)

	fg_items = [make_item(properties={"is_stock_item": 1}).name for _i in range(count)]
	for fg_item in fg_items:
		make_review_bom(fg_item, [{"item_code": rm_item, "qty": 1}])
	return fg_items


def make_bundle_sales_order(fg_items, qty, fg_item_qty=0, packed_item_warehouses=None):
	from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

	bundle_item = make_item(properties={"is_stock_item": 0}).name
	make_product_bundle(bundle_item, fg_items)

	items = [{"item_code": bundle_item, "qty": qty, "rate": 500, "warehouse": "_Test Warehouse - _TC"}]
	if fg_item_qty:
		items.insert(
			0,
			{"item_code": fg_items[0], "qty": fg_item_qty, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
		)

	so = make_sales_order(item_list=items, do_not_submit=True)
	for row in so.packed_items:
		row.warehouse = (packed_item_warehouses or {}).get(row.item_code, row.warehouse)
	so.save()
	so.submit()
	return so


def manufacture_work_orders(work_orders):
	for name in work_orders:
		wo = frappe.get_doc("Work Order", name)
		wo.reserve_stock = 1
		wo.wip_warehouse = "_Test Warehouse 1 - _TC"
		for row in wo.required_items:
			row.source_warehouse = "_Test Warehouse - _TC"
		wo.submit()

		frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", wo.qty)).submit()
		frappe.get_doc(make_stock_entry(wo.name, "Manufacture", wo.qty)).submit()


def get_sales_order_reservations(sales_order):
	return [
		tuple(row)
		for row in frappe.get_all(
			"Stock Reservation Entry",
			filters={"voucher_no": sales_order, "docstatus": 1},
			fields=["voucher_detail_no", "warehouse", "reserved_qty"],
			as_list=True,
		)
	]


def complete_review_job_card(work_order, qty, hours_ago=2):
	job_card = frappe.get_doc("Job Card", {"work_order": work_order})
	start = add_to_date(now(), hours=-hours_ago)
	job_card.for_quantity = qty
	job_card.append(
		"time_logs",
		{
			"from_time": start,
			"to_time": add_to_date(start, minutes=30),
			"completed_qty": qty,
			"time_in_mins": 30,
		},
	)
	job_card.submit()
	return job_card


def get_projected_qty(item_code, warehouse):
	return frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "projected_qty") or 0
