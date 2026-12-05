# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt


from typing import Literal

import frappe
from frappe.test_runner import make_test_records
from frappe.tests.utils import FrappeTestCase, change_settings
from frappe.utils import flt, random_string
from frappe.utils.data import add_to_date, now, today

from erpnext.manufacturing.doctype.job_card.job_card import (
	JobCardCancelError,
	JobCardOverTransferError,
	OperationMismatchError,
	OperationSequenceError,
	OverlapError,
	make_corrective_job_card,
	make_material_request,
	make_stock_return_entry,
)
from erpnext.manufacturing.doctype.job_card.job_card import (
	make_stock_entry as make_stock_entry_from_jc,
)
from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
from erpnext.manufacturing.doctype.work_order.work_order import WorkOrder, close_work_order, make_job_card
from erpnext.manufacturing.doctype.work_order.work_order import (
	make_stock_entry as make_stock_entry_for_work_order,
)
from erpnext.manufacturing.doctype.workstation.test_workstation import make_workstation
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.stock.doctype.stock_entry.stock_entry import OperationsNotCompleteError
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry


class TestJobCard(FrappeTestCase):
	def setUp(self):
		make_bom_for_jc_tests()
		self.transfer_material_against: Literal["Work Order", "Job Card"] = "Work Order"
		self.source_warehouse = None
		self._work_order = None

	@property
	def work_order(self) -> WorkOrder:
		"""Work Order lazily created for tests."""
		if not self._work_order:
			self._work_order = make_wo_order_test_record(
				item="_Test FG Item 2",
				qty=2,
				transfer_material_against=self.transfer_material_against,
				source_warehouse=self.source_warehouse,
			)
		return self._work_order

	def generate_required_stock(self, work_order: WorkOrder) -> None:
		"""Create twice the stock for all required items in work order."""
		for item in work_order.required_items:
			make_stock_entry(
				item_code=item.item_code,
				target=item.source_warehouse or self.source_warehouse,
				qty=item.required_qty * 2,
				basic_rate=100,
			)

	def tearDown(self):
		frappe.db.rollback()

	def test_job_card_operations(self):
		job_cards = frappe.get_all(
			"Job Card", filters={"work_order": self.work_order.name}, fields=["operation_id", "name"]
		)

		if job_cards:
			job_card = job_cards[0]
			frappe.db.set_value("Job Card", job_card.name, "operation_row_number", job_card.operation_id)

			doc = frappe.get_doc("Job Card", job_card.name)
			doc.operation_id = "Test Data"
			self.assertRaises(OperationMismatchError, doc.save)

	def test_job_card_with_different_work_station(self):
		job_cards = frappe.get_all(
			"Job Card",
			filters={"work_order": self.work_order.name},
			fields=["operation_id", "workstation", "name", "for_quantity"],
		)

		job_card = job_cards[0]

		if job_card:
			workstation = frappe.db.get_value(
				"Workstation", {"name": ("not in", [job_card.workstation])}, "name"
			)

			if not workstation or job_card.workstation == workstation:
				workstation = make_workstation(workstation_name=random_string(5)).name

			doc = frappe.get_doc("Job Card", job_card.name)
			doc.workstation = workstation
			doc.append(
				"time_logs",
				{
					"from_time": "2009-01-01 12:06:25",
					"to_time": "2009-01-01 12:37:25",
					"time_in_mins": "31.00002",
					"completed_qty": job_card.for_quantity,
				},
			)
			doc.submit()

			completed_qty = frappe.db.get_value(
				"Work Order Operation", job_card.operation_id, "completed_qty"
			)
			self.assertEqual(completed_qty, job_card.for_quantity)

	def test_removing_all_time_logs_clears_actual_dates(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00", "to_time": "2024-03-01 09:00:00"})
		job_card.save()
		self.assertTrue(job_card.actual_start_date and job_card.actual_end_date)

		job_card.set("time_logs", [])
		job_card.save()
		self.assertEqual((job_card.actual_start_date, job_card.actual_end_date), (None, None))

	def test_job_card_overlap(self):
		wo2 = make_wo_order_test_record(item="_Test FG Item 2", qty=2)

		jc1 = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		jc2 = frappe.get_last_doc("Job Card", {"work_order": wo2.name})

		employee = "_T-Employee-00001"  # from test records

		jc1.append(
			"time_logs",
			{
				"from_time": "2021-01-01 00:00:00",
				"to_time": "2021-01-01 08:00:00",
				"completed_qty": 1,
				"employee": employee,
			},
		)
		jc1.save()

		# add a new entry in same time slice
		jc2.append(
			"time_logs",
			{
				"from_time": "2021-01-01 00:01:00",
				"to_time": "2021-01-01 06:00:00",
				"completed_qty": 1,
				"employee": employee,
			},
		)
		self.assertRaises(OverlapError, jc2.save)

	def test_job_card_overlap_with_capacity(self):
		wo2 = make_wo_order_test_record(item="_Test FG Item 2", qty=2)

		workstation = make_workstation(workstation_name=random_string(5)).name
		frappe.db.set_value("Workstation", workstation, "production_capacity", 1)

		jc1 = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		jc2 = frappe.get_last_doc("Job Card", {"work_order": wo2.name})

		jc1.workstation = workstation
		jc1.append(
			"time_logs",
			{"from_time": "2021-01-01 00:00:00", "to_time": "2021-01-01 08:00:00", "completed_qty": 1},
		)
		jc1.save()

		jc2.workstation = workstation

		# add a new entry in same time slice
		jc2.append(
			"time_logs",
			{"from_time": "2021-01-01 00:01:00", "to_time": "2021-01-01 06:00:00", "completed_qty": 1},
		)
		self.assertRaises(OverlapError, jc2.save)

		frappe.db.set_value("Workstation", workstation, "production_capacity", 2)
		jc2.load_from_db()

		jc2.workstation = workstation

		# add a new entry in same time slice
		jc2.append(
			"time_logs",
			{"from_time": "2021-01-01 00:01:00", "to_time": "2021-01-01 06:00:00", "completed_qty": 1},
		)

		jc2.save()
		self.assertTrue(jc2.name)

	def test_job_card_multiple_materials_transfer(self):
		"Test transferring RMs separately against Job Card with multiple RMs."
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)

		job_card_name = frappe.db.get_value("Job Card", {"work_order": self.work_order.name})
		job_card = frappe.get_doc("Job Card", job_card_name)

		transfer_entry_1 = make_stock_entry_from_jc(job_card_name)
		del transfer_entry_1.items[1]  # transfer only 1 of 2 RMs
		transfer_entry_1.insert()
		transfer_entry_1.submit()

		job_card.reload()

		self.assertEqual(transfer_entry_1.fg_completed_qty, 2)
		self.assertEqual(job_card.transferred_qty, 2)

		# transfer second RM
		transfer_entry_2 = make_stock_entry_from_jc(job_card_name)
		self.assertEqual(len(transfer_entry_2.items), 1)
		transfer_entry_2.insert()
		transfer_entry_2.submit()

		# 'For Quantity' here will be 0 since
		# transfer was made for 2 fg qty in first transfer Stock Entry
		self.assertEqual(transfer_entry_2.fg_completed_qty, 0)

	@change_settings("Manufacturing Settings", {"job_card_excess_transfer": 1})
	def test_job_card_excess_material_transfer(self):
		"Test transferring more than required RM against Job Card."
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		self.assertEqual(job_card.status, "Open")

		# fully transfer both RMs
		transfer_entry_1 = make_stock_entry_from_jc(job_card.name)
		transfer_entry_1.insert()
		transfer_entry_1.submit()

		# transfer extra qty of both RM due to previously damaged RM
		transfer_entry_2 = make_stock_entry_from_jc(job_card.name)
		# deliberately change 'For Quantity'
		transfer_entry_2.fg_completed_qty = 1
		transfer_entry_2.items[0].qty = 5
		transfer_entry_2.items[1].qty = 3
		transfer_entry_2.insert()
		transfer_entry_2.submit()

		job_card.reload()
		self.assertGreater(job_card.transferred_qty, job_card.for_quantity)

		# Check if 'For Quantity' is negative
		# as 'transferred_qty' > Qty to Manufacture
		transfer_entry_3 = make_stock_entry_from_jc(job_card.name)
		self.assertEqual(transfer_entry_3.fg_completed_qty, 0)

		job_card.append(
			"time_logs",
			{"from_time": "2021-01-01 00:01:00", "to_time": "2021-01-01 06:00:00", "completed_qty": 2},
		)
		job_card.save()
		job_card.submit()

		# JC is Completed with excess transfer
		self.assertEqual(job_card.status, "Completed")

	def test_transfer_refuses_job_card_item_of_other_job_card(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"
		self.generate_required_stock(self.work_order)
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})

		other_work_order = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=2,
			transfer_material_against="Job Card",
			source_warehouse="Stores - _TC",
		)
		other_job_card = frappe.get_last_doc("Job Card", {"work_order": other_work_order.name})

		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.items[0].job_card_item = other_job_card.items[0].name
		self.assertRaisesRegex(
			frappe.ValidationError,
			f"Job Card Item {other_job_card.items[0].name} does not belong to Job Card {job_card.name}",
			transfer_entry.insert,
		)

		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.submit()
		self.assertEqual(
			frappe.db.get_value("Job Card Item", job_card.items[0].name, "transferred_qty"),
			job_card.items[0].required_qty,
		)

	def test_job_card_time_log_blocked_until_material_transfer(self):
		"Time logs must wait for the transfer when RMs move against Job Card."
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})

		self.assertRaises(
			frappe.ValidationError, job_card.add_time_log, frappe._dict(start_time=now(), employees=[])
		)

		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.insert()
		transfer_entry.submit()

		job_card.reload()
		job_card.add_time_log(frappe._dict(start_time=now(), employees=[]))
		self.assertTrue(job_card.time_logs)

	@change_settings("Manufacturing Settings", {"job_card_excess_transfer": 0})
	def test_job_card_excess_material_transfer_block(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)

		job_card_name = frappe.db.get_value("Job Card", {"work_order": self.work_order.name})

		# fully transfer both RMs
		transfer_entry_1 = make_stock_entry_from_jc(job_card_name)
		transfer_entry_1.insert()
		transfer_entry_1.submit()

		# transfer extra qty of both RM due to previously damaged RM
		transfer_entry_2 = frappe.copy_doc(transfer_entry_1)
		# deliberately change 'For Quantity'
		transfer_entry_2.fg_completed_qty = 1
		transfer_entry_2.items[0].qty = 5
		transfer_entry_2.items[1].qty = 3

		def save_and_submit():
			transfer_entry_2.insert()
			transfer_entry_2.submit()

		self.assertRaises(JobCardOverTransferError, save_and_submit)

	@change_settings("Manufacturing Settings", {"job_card_excess_transfer": 0})
	def test_job_card_excess_material_transfer_with_no_reference(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)

		job_card_name = frappe.db.get_value("Job Card", {"work_order": self.work_order.name})

		# fully transfer both RMs
		transfer_entry_1 = make_stock_entry_from_jc(job_card_name)
		row = transfer_entry_1.items[0]

		# Add new row without reference of the job card item
		transfer_entry_1.append(
			"items",
			{
				"item_code": row.item_code,
				"item_name": row.item_name,
				"item_group": row.item_group,
				"qty": row.qty,
				"uom": row.uom,
				"conversion_factor": row.conversion_factor,
				"stock_uom": row.stock_uom,
				"basic_rate": row.basic_rate,
				"basic_amount": row.basic_amount,
				"expense_account": row.expense_account,
				"cost_center": row.cost_center,
				"s_warehouse": row.s_warehouse,
				"t_warehouse": row.t_warehouse,
			},
		)

		self.assertRaises(frappe.ValidationError, transfer_entry_1.insert)

	def test_job_card_partial_material_transfer(self):
		"Test partial material transfer against Job Card"
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"

		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})

		# partially transfer
		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.fg_completed_qty = 1
		transfer_entry.get_items()
		transfer_entry.insert()
		transfer_entry.submit()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 1)
		self.assertEqual(transfer_entry.items[0].qty, 5)
		self.assertEqual(transfer_entry.items[1].qty, 3)

		# transfer remaining
		transfer_entry_2 = make_stock_entry_from_jc(job_card.name)

		self.assertEqual(transfer_entry_2.fg_completed_qty, 1)
		self.assertEqual(transfer_entry_2.items[0].qty, 5)
		self.assertEqual(transfer_entry_2.items[1].qty, 3)

		transfer_entry_2.insert()
		transfer_entry_2.submit()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 2)

		transfer_entry_2.cancel()
		transfer_entry.cancel()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 0.0)

	def test_work_order_transferred_qty_with_multiple_job_cards(self):
		create_bom_with_multiple_operations()
		work_order = make_wo_with_transfer_against_jc()
		self.generate_required_stock(work_order)

		job_cards = frappe.get_all(
			"Job Card",
			filters={"work_order": work_order.name},
			pluck="name",
			order_by="sequence_id",
		)
		completed_qty = (4, 3)

		for job_card_name, qty in zip(job_cards, completed_qty, strict=True):
			job_card = frappe.get_doc("Job Card", job_card_name)
			job_card.for_quantity = qty
			job_card.save()

			transfer_entry = make_stock_entry_from_jc(job_card.name)
			transfer_entry.fg_completed_qty = qty
			transfer_entry.get_items()
			transfer_entry.submit()

			job_card.reload()
			job_card.append(
				"time_logs",
				{
					"from_time": now(),
					"to_time": add_to_date(now(), hours=1),
					"completed_qty": qty,
				},
			)
			job_card.submit()

		work_order.reload()
		self.assertEqual(work_order.material_transferred_for_manufacturing, min(completed_qty))

		# Refreshing required items must not replace the Job Card roll-up with the sum
		# of FG quantities from Material Transfer Stock Entries (4 + 3).
		work_order.update_required_items()
		work_order.reload()
		self.assertEqual(work_order.material_transferred_for_manufacturing, min(completed_qty))

	def test_return_components_from_draft_job_card(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"
		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.insert()
		transfer_entry.submit()

		return_entry = make_stock_return_entry(job_card.name)
		self.assertEqual(return_entry.fg_completed_qty, 2)
		self.assertEqual(
			sorted((row.item_code, row.qty, row.s_warehouse, row.t_warehouse) for row in return_entry.items),
			sorted(
				(row.item_code, row.qty, row.t_warehouse, row.s_warehouse) for row in transfer_entry.items
			),
		)
		self.assertTrue(all(row.job_card_item for row in return_entry.items))
		return_entry.insert()
		return_entry.submit()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 0)
		self.assertEqual([row.transferred_qty for row in job_card.items], [0, 0])

		self.work_order.reload()
		for row in self.work_order.required_items:
			self.assertEqual((row.transferred_qty, row.returned_qty, row.consumed_qty), (0, 0, 0))

		transfer_again = make_stock_entry_from_jc(job_card.name)
		self.assertEqual(
			sorted((row.item_code, row.qty) for row in transfer_again.items),
			sorted((row.item_code, row.qty) for row in transfer_entry.items),
		)
		transfer_again.insert()
		transfer_again.submit()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 2)

	def test_return_components_within_job_card_transfer(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"
		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.insert()
		transfer_entry.submit()

		return_entry = make_stock_return_entry(job_card.name)
		return_entry.items[0].qty += 1
		self.assertRaisesRegex(frappe.ValidationError, "left unconsumed", return_entry.insert)

		return_entry = make_stock_return_entry(job_card.name)
		return_entry.fg_completed_qty += 1
		self.assertRaisesRegex(frappe.ValidationError, "transferred against Job Card", return_entry.insert)

		return_entry = make_stock_return_entry(job_card.name)
		return_entry.items[0].qty -= 1
		return_entry.fg_completed_qty = 0
		return_entry.insert()
		return_entry.submit()

		job_card.reload()
		returned_item = job_card.get("items", {"item_code": return_entry.items[0].item_code})[0]
		self.assertEqual(returned_item.transferred_qty, 1)

	def test_cancel_transfer_after_components_returned(self):
		self.transfer_material_against = "Job Card"
		self.source_warehouse = "Stores - _TC"
		self.generate_required_stock(self.work_order)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.insert()
		transfer_entry.submit()
		for row in transfer_entry.items:
			make_stock_entry(item_code=row.item_code, target=row.t_warehouse, qty=row.qty, basic_rate=100)

		return_entry = make_stock_return_entry(job_card.name)
		return_entry.items[0].qty -= 1
		return_entry.fg_completed_qty = 1
		return_entry.insert()
		return_entry.submit()

		transfer_entry.reload()
		frappe.db.savepoint("cancel_transfer")
		self.assertRaisesRegex(
			frappe.ValidationError, "Cancel its return entries first", transfer_entry.cancel
		)
		frappe.db.rollback(save_point="cancel_transfer")

		return_entry.cancel()
		transfer_entry.reload()
		transfer_entry.cancel()
		job_card.reload()
		self.assertEqual(job_card.transferred_qty, 0)
		self.assertEqual([row.transferred_qty for row in job_card.items], [0, 0])

	@change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
			"disable_capacity_planning": 1,
		},
	)
	def test_returned_components_issued_to_another_work_order(self):
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		def make_work_order():
			return make_wo_order_test_record(
				item="_Test FG Item 2",
				qty=2,
				transfer_material_against="Job Card",
				source_warehouse="Stores - _TC",
			)

		first_work_order, second_work_order = make_work_order(), make_work_order()
		for item in first_work_order.required_items:
			make_stock_entry(
				item_code=item.item_code, target="Stores - _TC", qty=item.required_qty, basic_rate=100
			)

		first_job_card = frappe.get_last_doc("Job Card", {"work_order": first_work_order.name})
		make_stock_entry_from_jc(first_job_card.name).submit()
		make_stock_return_entry(first_job_card.name).submit()

		second_job_card = frappe.get_last_doc("Job Card", {"work_order": second_work_order.name})
		transfer_entry = make_stock_entry_from_jc(second_job_card.name)
		transfer_entry.submit()
		second_job_card.reload()
		second_job_card.append(
			"time_logs", {"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 2}
		)
		second_job_card.submit()

		manufacture = frappe.get_doc(make_stock_entry_for_wo(second_work_order.name, "Manufacture", qty=2))
		manufacture.submit()
		self.assertEqual(
			sorted((row.item_code, row.qty) for row in manufacture.items if not row.is_finished_item),
			sorted((row.item_code, row.qty) for row in transfer_entry.items),
		)

		second_work_order.reload()
		self.assertEqual(second_work_order.status, "Completed")
		first_work_order.reload()
		self.assertEqual([row.transferred_qty for row in first_work_order.required_items], [0, 0])

	@change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
			"disable_capacity_planning": 1,
		},
	)
	def test_job_card_return_after_work_order_consumed_components(self):
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		work_order = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=2,
			transfer_material_against="Job Card",
			source_warehouse="Stores - _TC",
		)
		for item in work_order.required_items:
			make_stock_entry(
				item_code=item.item_code, target="Stores - _TC", qty=item.required_qty, basic_rate=100
			)

		job_card = frappe.get_last_doc("Job Card", {"work_order": work_order.name})
		transfer_entry = make_stock_entry_from_jc(job_card.name)
		transfer_entry.submit()
		for row in transfer_entry.items:
			make_stock_entry(item_code=row.item_code, target=row.t_warehouse, qty=row.qty, basic_rate=100)

		job_card.reload()
		job_card.append(
			"time_logs", {"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 2}
		)
		job_card.submit()
		frappe.get_doc(make_stock_entry_for_wo(work_order.name, "Manufacture", qty=2)).submit()

		return_entry = make_stock_return_entry(job_card.name)
		self.assertRaisesRegex(frappe.ValidationError, "left unconsumed", return_entry.insert)

	def test_job_card_material_transfer_correctness(self):
		"""
		1. Test if only current Job Card Items are pulled in a Stock Entry against a Job Card
		2. Test impact of changing 'For Qty' in such a Stock Entry
		"""
		create_bom_with_multiple_operations()
		work_order = make_wo_with_transfer_against_jc()

		job_card_name = frappe.db.get_value(
			"Job Card", {"work_order": work_order.name, "operation": "Test Operation A"}
		)
		job_card = frappe.get_doc("Job Card", job_card_name)

		self.assertEqual(len(job_card.items), 1)
		self.assertEqual(job_card.items[0].item_code, "_Test Item")

		# check if right items are mapped in transfer entry
		transfer_entry = make_stock_entry_from_jc(job_card_name)
		transfer_entry.insert()

		self.assertEqual(len(transfer_entry.items), 1)
		self.assertEqual(transfer_entry.items[0].item_code, "_Test Item")
		self.assertEqual(transfer_entry.items[0].qty, 4)

		# change 'For Qty' and check impact on items table
		# no.of items should be the same with qty change
		transfer_entry.fg_completed_qty = 2
		transfer_entry.get_items()

		self.assertEqual(len(transfer_entry.items), 1)
		self.assertEqual(transfer_entry.items[0].item_code, "_Test Item")
		self.assertEqual(transfer_entry.items[0].qty, 2)

	@change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
			"overproduction_percentage_for_work_order": 0,
		},
	)
	def test_corrective_job_card_transfer_excluded_from_transferred_qty(self):
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		wo = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=4,
			transfer_material_against="Work Order",
			source_warehouse=self.source_warehouse,
		)
		self.generate_required_stock(wo)

		transfer = frappe.get_doc(
			make_stock_entry_for_wo(wo.name, "Material Transfer for Manufacture", qty=4)
		)
		transfer.submit()

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo.name})
		job_card.append(
			"time_logs",
			{"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 4},
		)
		job_card.submit()

		corrective_operation = frappe.get_doc(
			doctype="Operation", is_corrective_operation=1, name=frappe.generate_hash()
		).insert()
		corrective_job_card = make_corrective_job_card(
			job_card.name, operation=corrective_operation.name, for_operation=job_card.operation
		)
		corrective_job_card.for_quantity = 2
		rm_item = wo.required_items[0]
		corrective_job_card.append(
			"items",
			{
				"item_code": rm_item.item_code,
				"source_warehouse": rm_item.source_warehouse,
				"uom": frappe.db.get_value("Item", rm_item.item_code, "stock_uom"),
				"required_qty": 2,
			},
		)
		corrective_job_card.insert()

		corrective_transfer = make_stock_entry_from_jc(corrective_job_card.name)
		corrective_transfer.submit()

		wo.reload()
		self.assertEqual(wo.material_transferred_for_manufacturing, 4)

		original_qty = sum(row.qty for row in transfer.items if row.item_code == rm_item.item_code)
		manufacture = frappe.get_doc(make_stock_entry_for_wo(wo.name, "Manufacture", qty=4))
		consumed = sum(
			row.qty
			for row in manufacture.items
			if row.item_code == rm_item.item_code and row.s_warehouse and not row.is_finished_item
		)
		self.assertEqual(flt(consumed), flt(original_qty + 2))

	def test_corrective_job_card_transfer_excluded_from_item_transferred_qty(self):
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_for_wo,
		)
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_return_entry,
		)

		wo = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=4,
			transfer_material_against="Work Order",
			source_warehouse=self.source_warehouse,
		)
		self.generate_required_stock(wo)

		transfer = frappe.get_doc(
			make_stock_entry_for_wo(wo.name, "Material Transfer for Manufacture", qty=2)
		)
		transfer.fg_completed_qty = 0
		transfer.submit()

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo.name})
		job_card.append(
			"time_logs",
			{"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 4},
		)
		job_card.submit()

		corrective_operation = frappe.get_doc(
			doctype="Operation", is_corrective_operation=1, name=frappe.generate_hash()
		).insert()
		corrective_job_card = make_corrective_job_card(
			job_card.name, operation=corrective_operation.name, for_operation=job_card.operation
		)
		corrective_job_card.for_quantity = 1
		corrective_item = create_item(f"Corrective Item {frappe.generate_hash(length=8)}")
		corrective_source_warehouse = wo.required_items[0].source_warehouse
		make_stock_entry(
			item_code=corrective_item.name,
			target=corrective_source_warehouse,
			qty=1,
			basic_rate=100,
		)
		for row in wo.required_items:
			corrective_job_card.append(
				"items",
				{
					"item_code": row.item_code,
					"source_warehouse": row.source_warehouse,
					"uom": frappe.db.get_value("Item", row.item_code, "stock_uom"),
					"required_qty": flt(row.required_qty) / 4,
				},
			)
		corrective_job_card.append(
			"items",
			{
				"item_code": corrective_item.name,
				"source_warehouse": corrective_source_warehouse,
				"uom": corrective_item.stock_uom,
				"required_qty": 1,
			},
		)
		corrective_job_card.insert()

		corrective_transfer = make_stock_entry_from_jc(corrective_job_card.name)
		corrective_transfer.submit()

		wo.reload()
		self.assertNotIn(corrective_item.name, [row.item_code for row in wo.required_items])
		for row in wo.required_items:
			self.assertEqual(flt(row.transferred_qty), flt(row.required_qty) / 2)

		close_work_order(wo.name, "Closed")
		stock_return = make_stock_return_entry(wo.name)
		stock_return.company = wo.company
		for row in stock_return.items:
			row.cost_center = frappe.get_cached_value("Company", wo.company, "cost_center")
		returned_by_item = {
			row.item_code: flt(row.transfer_qty) for row in stock_return.items if row.item_code
		}
		self.assertEqual(returned_by_item[corrective_item.name], 1)
		for row in wo.required_items:
			self.assertGreater(returned_by_item[row.item_code], flt(row.transferred_qty))

		stock_return.submit()
		wo.reload()
		for row in wo.required_items:
			self.assertEqual(flt(row.returned_qty), flt(row.transferred_qty))

	@change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 1}
	)
	def test_corrective_costing(self):
		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})

		job_card.append(
			"time_logs",
			{"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 2},
		)
		job_card.submit()

		self.work_order.reload()
		original_cost = self.work_order.total_operating_cost

		# Create a corrective operation against it
		corrective_action = frappe.get_doc(
			doctype="Operation", is_corrective_operation=1, name=frappe.generate_hash()
		).insert()

		corrective_job_card = make_corrective_job_card(
			job_card.name, operation=corrective_action.name, for_operation=job_card.operation
		)
		corrective_job_card.hour_rate = 100
		corrective_job_card.insert()
		corrective_job_card.append(
			"time_logs",
			{
				"from_time": add_to_date(now(), hours=2),
				"to_time": add_to_date(now(), hours=2, minutes=30),
				"completed_qty": 2,
			},
		)
		corrective_job_card.submit()

		self.work_order.reload()
		cost_after_correction = self.work_order.total_operating_cost
		self.assertGreater(cost_after_correction, original_cost)

		corrective_job_card.cancel()
		self.work_order.reload()
		cost_after_cancel = self.work_order.total_operating_cost
		self.assertEqual(cost_after_cancel, original_cost)

	@change_settings(
		"Manufacturing Settings",
		{"add_corrective_operation_cost_in_finished_good_valuation": 1, "disable_capacity_planning": 1},
	)
	def test_corrective_operation_cost_is_rounded(self):
		workstation = make_jc_review_workstation(hour_rate=600)
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-11 08:00:00", 60, job_card.for_quantity))
		job_card.submit()

		corrective_operation = frappe.get_doc(
			doctype="Operation", is_corrective_operation=1, name=frappe.generate_hash()
		).insert()
		for from_time in ("2031-03-11 10:00:00", "2031-03-11 11:00:00"):
			corrective_job_card = make_corrective_job_card(
				job_card.name, operation=corrective_operation.name, for_operation=job_card.operation
			)
			corrective_job_card.hour_rate = 1000
			corrective_job_card.insert()
			corrective_job_card.append(
				"time_logs", jc_review_log(from_time, 7, corrective_job_card.for_quantity)
			)
			corrective_job_card.submit()

		# 233.34 if each card's cost were rounded before adding them up
		self.assertEqual(
			frappe.db.get_value("Work Order", wo.name, ["corrective_operation_cost", "total_operating_cost"]),
			(233.33, 833.33),
		)

	@change_settings(
		"Manufacturing Settings",
		{"add_corrective_operation_cost_in_finished_good_valuation": 1, "disable_capacity_planning": 1},
	)
	def test_corrective_job_card_takes_the_rate_of_its_new_workstation(self):
		wo, corrective_job_card = make_jc_review_corrective_job_card_on_new_workstation()
		corrective_job_card.submit()

		self.assertEqual(corrective_job_card.hour_rate, 1500)
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "corrective_operation_cost"), 1500)

	@change_settings(
		"Manufacturing Settings",
		{"add_corrective_operation_cost_in_finished_good_valuation": 1, "disable_capacity_planning": 1},
	)
	def test_amended_corrective_job_card_keeps_its_manual_rate(self):
		_wo, corrective_job_card = make_jc_review_corrective_job_card_on_new_workstation()
		corrective_job_card.insert()
		corrective_job_card.hour_rate = 1400
		corrective_job_card.submit()
		corrective_job_card.cancel()

		amended = frappe.copy_doc(corrective_job_card)
		amended.amended_from = corrective_job_card.name
		amended.docstatus = 0
		amended.insert()

		self.assertEqual(amended.hour_rate, 1400)

	@change_settings(
		"Manufacturing Settings",
		{"add_corrective_operation_cost_in_finished_good_valuation": 1, "disable_capacity_planning": 1},
	)
	def test_corrective_job_card_rate_follows_a_workstation_change_after_save(self):
		wo, corrective_job_card = make_jc_review_corrective_job_card_on_new_workstation()
		corrective_job_card.insert()
		corrective_job_card.workstation = frappe.db.get_value(
			"Job Card", corrective_job_card.for_job_card, "workstation"
		)
		corrective_job_card.submit()

		self.assertEqual(corrective_job_card.hour_rate, 600)
		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "corrective_operation_cost"), 600)

	@change_settings(
		"Manufacturing Settings", {"add_corrective_operation_cost_in_finished_good_valuation": 1}
	)
	def test_if_corrective_jc_ops_cost_is_added_to_manufacture_stock_entry(self):
		wo = make_wo_order_test_record(
			item="_Test FG Item 2",
			qty=10,
			transfer_material_against=self.transfer_material_against,
			source_warehouse=self.source_warehouse,
		)
		self.generate_required_stock(wo)
		job_card = frappe.get_last_doc("Job Card", {"work_order": wo.name})
		job_card.update({"for_quantity": 4})
		job_card.append(
			"time_logs",
			{"from_time": now(), "to_time": add_to_date(now(), hours=1), "completed_qty": 4},
		)
		job_card.submit()

		corrective_action = frappe.get_doc(
			doctype="Operation", is_corrective_operation=1, name=frappe.generate_hash()
		).insert()

		corrective_job_card = make_corrective_job_card(
			job_card.name, operation=corrective_action.name, for_operation=job_card.operation
		)
		corrective_job_card.hour_rate = 100
		corrective_job_card.insert()
		corrective_job_card.append(
			"time_logs",
			{
				"from_time": add_to_date(now(), hours=2),
				"to_time": add_to_date(now(), hours=2, minutes=30),
				"completed_qty": 4,
			},
		)
		corrective_job_card.submit()
		wo.reload()

		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		stock_entry = make_stock_entry_for_wo(wo.name, "Manufacture", qty=3)
		self.assertEqual(stock_entry.additional_costs[1].amount, 37.5)
		frappe.get_doc(stock_entry).submit()

		from erpnext.manufacturing.doctype.work_order.work_order import make_job_card

		make_job_card(
			wo.name,
			[{"name": wo.operations[0].name, "operation": "_Test Operation 1", "qty": 3, "pending_qty": 3}],
		)
		workstation = job_card.workstation
		job_card = frappe.get_last_doc("Job Card", {"work_order": wo.name})
		job_card.update({"for_quantity": 3})
		job_card.workstation = workstation
		job_card.append(
			"time_logs",
			{
				"from_time": add_to_date(now(), hours=3),
				"to_time": add_to_date(now(), hours=4),
				"completed_qty": 3,
			},
		)
		job_card.submit()

		corrective_job_card = make_corrective_job_card(
			job_card.name, operation=corrective_action.name, for_operation=job_card.operation
		)
		corrective_job_card.hour_rate = 80
		corrective_job_card.insert()
		corrective_job_card.append(
			"time_logs",
			{
				"from_time": add_to_date(now(), hours=4),
				"to_time": add_to_date(now(), hours=4, minutes=30),
				"completed_qty": 3,
			},
		)
		corrective_job_card.submit()
		wo.reload()

		stock_entry = make_stock_entry_for_wo(wo.name, "Manufacture", qty=4)
		self.assertEqual(stock_entry.additional_costs[1].amount, 52.5)

	def test_job_card_statuses(self):
		def assertStatus(status):
			jc.set_status()
			self.assertEqual(jc.status, status)

		jc = frappe.new_doc("Job Card")
		jc.process_loss_qty = 0
		jc.for_quantity = 2
		jc.transferred_qty = 1
		jc.total_completed_qty = 0
		assertStatus("Open")

		jc.transferred_qty = jc.for_quantity
		assertStatus("Material Transferred")

		jc.append("time_logs", {})
		assertStatus("Work In Progress")

		jc.docstatus = 1
		jc.total_completed_qty = jc.for_quantity
		assertStatus("Completed")

		jc.docstatus = 2
		assertStatus("Cancelled")

	def test_job_card_material_request_and_bom_details(self):
		from erpnext.stock.doctype.material_request.material_request import make_stock_entry

		create_bom_with_multiple_operations()
		work_order = make_wo_with_transfer_against_jc()

		job_card_name = frappe.db.get_value("Job Card", {"work_order": work_order.name}, "name")

		mr = make_material_request(job_card_name)
		mr.schedule_date = today()
		mr.submit()

		ste = make_stock_entry(mr.name)
		self.assertEqual(ste.purpose, "Material Transfer for Manufacture")
		self.assertEqual(ste.work_order, work_order.name)
		self.assertEqual(ste.job_card, job_card_name)
		self.assertEqual(ste.from_bom, 1.0)
		self.assertEqual(ste.bom_no, work_order.bom_no)

	def test_job_card_material_transfer_via_pick_list(self):
		from erpnext.stock.doctype.material_request.material_request import create_pick_list
		from erpnext.stock.doctype.pick_list.pick_list import (
			create_stock_entry as create_stock_entry_from_pick_list,
		)

		create_bom_with_multiple_operations()
		work_order = make_wo_with_transfer_against_jc()

		for item in work_order.required_items:
			make_stock_entry(
				item_code=item.item_code,
				target=item.source_warehouse,
				qty=item.required_qty * 2,
				basic_rate=100,
			)

		job_card_name = frappe.db.get_value("Job Card", {"work_order": work_order.name}, "name")
		job_card = frappe.get_doc("Job Card", job_card_name)

		mr = make_material_request(job_card_name)
		mr.schedule_date = today()
		mr.submit()

		pick_list = create_pick_list(mr.name)
		pick_list.submit()

		ste = frappe.get_doc(create_stock_entry_from_pick_list(pick_list.as_dict()))
		self.assertEqual(ste.purpose, "Material Transfer for Manufacture")
		self.assertEqual(ste.job_card, job_card_name)
		self.assertEqual(ste.work_order, work_order.name)
		self.assertEqual(ste.fg_completed_qty, job_card.for_quantity)
		for row in ste.items:
			self.assertEqual(row.t_warehouse, job_card.wip_warehouse)
			self.assertTrue(row.job_card_item)

		ste.insert()
		ste.submit()

		job_card.reload()
		self.assertEqual(job_card.transferred_qty, job_card.for_quantity)

	def test_job_card_proccess_qty_and_completed_qty(self):
		from erpnext.manufacturing.doctype.routing.test_routing import (
			create_routing,
			setup_bom,
			setup_operations,
		)
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_for_wo,
		)
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		operations = [
			{"operation": "Test Operation A1", "workstation": "Test Workstation A", "time_in_mins": 30},
			{"operation": "Test Operation B1", "workstation": "Test Workstation A", "time_in_mins": 20},
		]

		make_test_records("UOM")

		warehouse = create_warehouse("Test Warehouse 123 for Job Card")

		setup_operations(operations)

		item_code = "Test Job Card Process Qty Item"
		for item in [item_code, item_code + "RM 1", item_code + "RM 2"]:
			if not frappe.db.exists("Item", item):
				make_item(
					item,
					{
						"item_name": item,
						"stock_uom": "Nos",
						"is_stock_item": 1,
					},
				)

		routing_doc = create_routing(routing_name="Testing Route", operations=operations)
		bom_doc = setup_bom(
			item_code=item_code,
			routing=routing_doc.name,
			raw_materials=[item_code + "RM 1", item_code + "RM 2"],
			source_warehouse=warehouse,
		)

		for row in bom_doc.items:
			make_stock_entry(
				item_code=row.item_code,
				target=row.source_warehouse,
				qty=10,
				basic_rate=100,
			)

		wo_doc = make_wo_order_test_record(
			production_item=item_code,
			bom_no=bom_doc.name,
			skip_transfer=1,
			from_wip_warehouse=1,
			wip_warehouse=warehouse,
			source_warehouse=warehouse,
		)

		for row in routing_doc.operations:
			self.assertEqual(row.sequence_id, row.idx)

		first_job_card = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name, "sequence_id": 1},
			fields=["name"],
			order_by="sequence_id",
			limit=1,
		)[0].name

		jc = frappe.get_doc("Job Card", first_job_card)
		for row in jc.scheduled_time_logs:
			jc.append(
				"time_logs",
				{
					"from_time": row.from_time,
					"to_time": row.to_time,
					"time_in_mins": row.time_in_mins,
				},
			)

		jc.time_logs[0].completed_qty = 8
		jc.save()
		jc.submit()

		self.assertEqual(jc.process_loss_qty, 2)
		self.assertEqual(jc.for_quantity, 10)

		second_job_card = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name, "sequence_id": 2},
			fields=["name"],
			order_by="sequence_id",
			limit=1,
		)[0].name

		jc2 = frappe.get_doc("Job Card", second_job_card)
		for row in jc2.scheduled_time_logs:
			jc2.append(
				"time_logs",
				{
					"from_time": row.from_time,
					"to_time": row.to_time,
					"time_in_mins": row.time_in_mins,
				},
			)
		jc2.time_logs[0].completed_qty = 10

		self.assertRaises(frappe.ValidationError, jc2.save)

		jc2.load_from_db()
		for row in jc2.scheduled_time_logs:
			jc2.append(
				"time_logs",
				{
					"from_time": row.from_time,
					"to_time": row.to_time,
					"time_in_mins": row.time_in_mins,
				},
			)

		jc2.time_logs[0].completed_qty = 8
		jc2.for_quantity = 8
		jc2.save()
		jc2.submit()

		self.assertEqual(jc2.for_quantity, 8)
		self.assertEqual(jc2.process_loss_qty, 0)

		s = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 10))
		s.submit()

		self.assertEqual(s.process_loss_qty, 2)

		wo_doc.reload()
		self.assertEqual([row.completed_qty for row in wo_doc.operations], [8, 8])
		self.assertEqual([row.process_loss_qty for row in wo_doc.operations], [2, 0])

		self.assertEqual(wo_doc.produced_qty, 8)
		self.assertEqual(wo_doc.process_loss_qty, 2)
		self.assertEqual(wo_doc.status, "Completed")

	def make_two_operation_work_order(self, qty=10):
		from erpnext.manufacturing.doctype.routing.test_routing import (
			create_routing,
			setup_bom,
			setup_operations,
		)
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		operations = [
			{"operation": "Test Operation A1", "workstation": "Test Workstation A", "time_in_mins": 30},
			{"operation": "Test Operation B1", "workstation": "Test Workstation A", "time_in_mins": 20},
		]

		warehouse = create_warehouse("Test Warehouse 123 for Job Card")
		setup_operations(operations)

		item_code = "Test Job Card Process Qty Item"
		for item in [item_code, item_code + "RM 1", item_code + "RM 2"]:
			if not frappe.db.exists("Item", item):
				make_item(item, {"item_name": item, "stock_uom": "Nos", "is_stock_item": 1})

		routing_doc = create_routing(routing_name="Testing Route", operations=operations)
		bom_doc = setup_bom(
			item_code=item_code,
			routing=routing_doc.name,
			raw_materials=[item_code + "RM 1", item_code + "RM 2"],
			source_warehouse=warehouse,
		)

		for row in bom_doc.items:
			make_stock_entry(item_code=row.item_code, target=row.source_warehouse, qty=qty, basic_rate=100)

		return make_wo_order_test_record(
			production_item=item_code,
			bom_no=bom_doc.name,
			qty=qty,
			skip_transfer=1,
			wip_warehouse=warehouse,
			source_warehouse=warehouse,
		)

	def test_upstream_process_loss_in_manufacturing(self):
		for upstream_qty, upstream_output, downstream_qty, downstream_output, manufacture_entries in (
			(100, 95, 95, 95, [(100, 5, 95)]),
			(100, 95, 95, 90, [(50, 10, 40), (50, 0, 50)]),
			(50, 45, 45, 45, [(50, 5, 45)]),
		):
			with self.subTest(
				upstream_qty=upstream_qty, downstream_qty=downstream_qty, output=downstream_output
			):
				work_order = self.make_two_operation_work_order(qty=100)
				job_cards = frappe.get_all(
					"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
				)
				for index, (for_quantity, completed_qty) in enumerate(
					((upstream_qty, upstream_output), (downstream_qty, downstream_output))
				):
					job_card = frappe.get_doc("Job Card", job_cards[index])
					job_card.for_quantity = for_quantity
					job_card.append(
						"time_logs",
						{
							"from_time": add_to_date("2024-03-01 08:00:00", hours=index),
							"to_time": add_to_date("2024-03-01 08:00:00", hours=index, minutes=30),
							"completed_qty": completed_qty,
						},
					)
					job_card.save()
					job_card.submit()

				work_order.reload()
				self.assertEqual(
					[row.status for row in work_order.operations],
					["Completed" if upstream_qty == 100 else "Work in Progress"] * 2,
				)
				if upstream_qty == 100:
					# Simulate the stored operation status of an existing work order after upgrading.
					work_order.operations[1].db_set("status", "Work in Progress")
					work_order = frappe.get_doc("Work Order", work_order.name)
					work_order.run_method("onload")
					work_order.expected_delivery_date = add_to_date(today(), days=1)
					work_order.save()
					self.assertEqual(
						str(work_order.reload().expected_delivery_date), add_to_date(today(), days=1)
					)
					self.assertEqual(work_order.operations[1].status, "Work in Progress")

				frappe.get_doc("BOM", work_order.bom_no).db_set("process_loss_percentage", 10)
				entries = []
				for qty, loss, finished_qty in manufacture_entries:
					stock_entry = frappe.get_doc(
						make_stock_entry_for_work_order(work_order.name, "Manufacture", qty)
					)
					stock_entry.submit()
					self.assertEqual(stock_entry.process_loss_qty, loss)
					self.assertEqual(
						sum(row.qty for row in stock_entry.items if row.is_finished_item), finished_qty
					)
					ledger = frappe.db.get_value(
						"Stock Ledger Entry",
						{
							"voucher_no": stock_entry.name,
							"item_code": work_order.production_item,
							"is_cancelled": 0,
						},
						["actual_qty", "stock_value_difference"],
						as_dict=True,
					)
					self.assertEqual(ledger.actual_qty, finished_qty)
					self.assertEqual(ledger.stock_value_difference, qty * 200)
					entries.append(stock_entry)

				if upstream_qty < 100:
					# v16 checks the operations while it fetches the items
					with self.assertRaises(OperationsNotCompleteError):
						frappe.get_doc(
							make_stock_entry_for_work_order(work_order.name, "Manufacture", 5)
						).submit()
				else:
					self.assertEqual(work_order.reload().status, "Completed")

				work_order.reload()
				self.assertEqual(work_order.produced_qty, downstream_output)
				self.assertEqual(work_order.process_loss_qty, sum(row[1] for row in manufacture_entries))
				self.assertEqual(
					frappe.db.count("Stock Entry", {"work_order": work_order.name, "docstatus": 1}),
					len(entries),
				)
				for entry in reversed(entries):
					entry.cancel()
				self.assertEqual(work_order.reload().produced_qty, 0)
				self.assertEqual(work_order.process_loss_qty, 0)
				for name in reversed(job_cards):
					frappe.get_doc("Job Card", name).cancel()
				self.assertTrue(all(row.status == "Pending" for row in work_order.reload().operations))

	def test_job_card_input_limited_to_previous_operation_output(self):
		work_order = self.make_two_operation_work_order(qty=100)
		first, second = (
			frappe.get_doc("Job Card", name)
			for name in frappe.get_all(
				"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
			)
		)
		for index, job_card in enumerate((first, second)):
			job_card.append(
				"time_logs",
				{
					"from_time": add_to_date("2024-04-10 08:00:00", hours=index),
					"to_time": add_to_date("2024-04-10 08:00:00", hours=index, minutes=30),
					"completed_qty": 95,
				},
			)
			job_card.save()
			if job_card is first:
				job_card.submit()

		second.time_logs[0].completed_qty = 90
		second.save()
		self.assertEqual(second.process_loss_qty, 10)

		# 5 of it was already lost by the first operation
		second.submit()
		self.assertEqual((second.for_quantity, second.process_loss_qty), (95, 5))

		# A later card without loss can't use the qty already lost.
		make_job_card(
			work_order.name,
			[
				{
					"name": second.operation_id,
					"operation": second.operation,
					"sequence_id": second.sequence_id,
					"qty": 5,
					"pending_qty": 5,
				}
			],
		)
		extra = frappe.get_last_doc("Job Card", {"work_order": work_order.name})
		extra.append(
			"time_logs",
			{
				"from_time": "2024-04-10 10:00:00",
				"to_time": "2024-04-10 10:30:00",
				"completed_qty": 5,
			},
		)
		self.assertRaises(OperationSequenceError, extra.submit)

	def test_job_card_keeps_qty_still_to_come_from_previous_operation(self):
		work_order = self.make_two_operation_work_order(qty=10)
		first, second = (
			frappe.get_doc("Job Card", name)
			for name in frappe.get_all(
				"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
			)
		)
		for index, (job_card, completed_qty) in enumerate(((first, 5), (second, 4))):
			job_card.append(
				"time_logs",
				{
					"from_time": add_to_date("2024-04-10 08:00:00", hours=index),
					"to_time": add_to_date("2024-04-10 08:00:00", hours=index, minutes=30),
					"completed_qty": completed_qty,
				},
			)
		first.for_quantity = 5
		first.save()
		first.submit()

		# the first operation still has 5 to make, so they aren't its loss
		second.save()
		self.assertEqual(second.process_loss_qty, 6)
		self.assertRaises(OperationSequenceError, second.submit)

	def test_upstream_cancel_counts_process_loss_of_later_operation(self):
		work_order = self.make_two_operation_work_order(qty=10)
		first, second = (
			frappe.get_doc("Job Card", name)
			for name in frappe.get_all(
				"Job Card", filters={"work_order": work_order.name}, order_by="sequence_id", pluck="name"
			)
		)
		first.for_quantity = 8
		first.save()
		make_job_card(
			work_order.name,
			[
				{
					"name": first.operation_id,
					"operation": first.operation,
					"workstation": first.workstation,
					"sequence_id": first.sequence_id,
					"qty": 2,
					"pending_qty": 2,
				}
			],
		)
		extra = frappe.get_last_doc("Job Card", {"work_order": work_order.name})

		for index, (job_card, completed_qty) in enumerate(((first, 8), (extra, 2), (second, 8))):
			job_card.append(
				"time_logs",
				{
					"from_time": add_to_date("2024-04-10 08:00:00", hours=index),
					"to_time": add_to_date("2024-04-10 08:00:00", hours=index, minutes=30),
					"completed_qty": completed_qty,
				},
			)
			job_card.save()
			job_card.submit()

		self.assertEqual(second.process_loss_qty, 2)
		self.assertRaises(OperationSequenceError, extra.cancel)

	def test_op_cost_calculation(self):
		from erpnext.manufacturing.doctype.routing.test_routing import (
			create_routing,
			setup_bom,
			setup_operations,
		)
		from erpnext.manufacturing.doctype.work_order.work_order import make_job_card
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_for_wo,
		)
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		suffix = random_string(5)
		workstation = make_workstation(
			workstation_name=f"Test Workstation Z {suffix}", hour_rate_rent=240, hour_rate_labour=0
		)
		workstation.update(
			{
				"hour_rate_rent": 240,
				"hour_rate_labour": 0,
				"hour_rate_electricity": 0,
				"hour_rate_consumable": 0,
			}
		)
		workstation.save()
		operations = [
			{
				"operation": f"Test Operation A1 {suffix}",
				"workstation": workstation.name,
				"time_in_mins": 30,
			},
		]

		warehouse = create_warehouse(f"Test Warehouse 123 for Job Card {suffix}")
		setup_operations(operations)

		item_code = f"Test Job Card Process Qty Item {suffix}"
		for item in [item_code, item_code + "RM 1", item_code + "RM 2"]:
			if not frappe.db.exists("Item", item):
				make_item(
					item,
					{
						"item_name": item,
						"stock_uom": "Nos",
						"is_stock_item": 1,
					},
				)

		routing_doc = create_routing(routing_name="Testing Route", operations=operations)
		bom_doc = setup_bom(
			item_code=item_code,
			routing=routing_doc.name,
			raw_materials=[item_code + "RM 1", item_code + "RM 2"],
			source_warehouse=warehouse,
		)

		for row in bom_doc.items:
			make_stock_entry(
				item_code=row.item_code,
				target=row.source_warehouse,
				qty=10,
				basic_rate=100,
			)

		wo_doc = make_wo_order_test_record(
			production_item=item_code,
			bom_no=bom_doc.name,
			qty=10,
			skip_transfer=1,
			wip_warehouse=warehouse,
			source_warehouse=warehouse,
		)

		first_job_card = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name, "sequence_id": 1},
			fields=["name"],
			order_by="sequence_id",
			limit=1,
		)[0].name

		jc = frappe.get_doc("Job Card", first_job_card)
		from_time = "2025-01-01 09:00:00"
		for _ in jc.scheduled_time_logs:
			jc.append(
				"time_logs",
				{
					"from_time": from_time,
					"to_time": add_to_date(from_time, minutes=1),
					"completed_qty": 4,
				},
			)
		jc.for_quantity = 4
		jc.save()
		jc.submit()

		s1 = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 4))
		s1.submit()

		wo_doc.reload()
		precision = s1.additional_costs[0].precision("amount")
		self.assertEqual(
			flt(s1.additional_costs[0].amount, precision),
			flt(wo_doc.operations[0].actual_operating_cost, precision),
		)

		make_job_card(
			wo_doc.name,
			[
				{
					"name": wo_doc.operations[0].name,
					"operation": operations[0]["operation"],
					"workstation": wo_doc.operations[0].workstation,
					"qty": 6,
					"pending_qty": 6,
				}
			],
		)

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo_doc.name})
		from_time = "2025-01-01 10:00:00"
		job_card.append(
			"time_logs",
			{
				"from_time": from_time,
				"to_time": add_to_date(from_time, minutes=2),
				"completed_qty": 6,
			},
		)
		job_card.for_quantity = 6
		job_card.save()
		job_card.submit()

		s2 = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 6))
		wo_doc.reload()
		precision = s2.additional_costs[0].precision("amount")
		self.assertEqual(
			flt(s2.additional_costs[0].amount, precision),
			flt(wo_doc.operations[0].actual_operating_cost - s1.additional_costs[0].amount, precision),
		)

<<<<<<< HEAD
	@change_settings("Manufacturing Settings", {"overproduction_percentage_for_work_order": 100})
=======
	def test_get_items_is_refused_on_record_output_entry(self):
		work_order = self.make_semi_fg_work_order("Record Output Get Items")

		job_card = self.get_semi_fg_job_card(work_order, "Record Output Get Items Op A")
		job_card.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 5},
		)
		job_card.submit()

		entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		self.assertRaises(frappe.ValidationError, entry.get_items)

	def test_semi_fg_secondary_items_across_split_job_cards(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.manufacturing.doctype.work_order.mapper import make_job_card
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Split JC Scrap RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		fg = make_item("Split JC Scrap FG", {"is_stock_item": 1}).name
		scrap = make_item("Split JC Scrap", {"is_stock_item": 1, "valuation_rate": 5}).name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})
		fg_bom.append("secondary_items", {"item_code": scrap, "qty": 1, "secondary_item_type": "Scrap"})

		operation = {
			"operation": "Split JC Scrap Op",
			"workstation": "_Test Workstation A",
			"finished_good": fg,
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
		fg_bom.append("operations", operation)
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=10,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)

		job_card = frappe.get_doc(
			"Job Card", frappe.db.get_value("Job Card", {"work_order": work_order.name}, "name")
		)
		job_card.for_quantity = 5
		job_card.secondary_items[0].stock_qty = 5
		job_card.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 5},
		)
		job_card.save()
		job_card.submit()
		frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item()).submit()

		make_job_card(
			work_order.name,
			[
				{
					"name": work_order.operations[0].name,
					"operation": "Split JC Scrap Op",
					"qty": 5,
					"pending_qty": 5,
					"skip_material_transfer": 1,
				}
			],
		)

		job_card = frappe.get_doc(
			"Job Card", frappe.db.get_value("Job Card", {"work_order": work_order.name, "docstatus": 0})
		)
		job_card.append(
			"time_logs",
			{"from_time": "2024-02-02 08:00:00", "to_time": "2024-02-02 09:00:00", "completed_qty": 5},
		)
		job_card.save()
		job_card.submit()

		stock_entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		scrap_qty = sum(row.qty for row in stock_entry.items if row.item_code == scrap)
		self.assertEqual(scrap_qty, 5)

	def test_batch_split_operation_creates_child_batches(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
			get_batch_from_bundle,
		)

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

		warehouse = "Stores - _TC"
		rm = make_item(
			"Batch Split Rod KG",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BS-ROD-KG-.####",
			},
		).name
		fg = make_item(
			"Batch Split Rod PC",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BS-ROD-PC-.####",
			},
		).name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})

		operation = {
			"operation": "Batch Split Op A",
			"workstation": "_Test Workstation A",
			"finished_good": fg,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
			"batch_split": 1,
			"weight_per_piece": 10,
		}
		make_workstation(operation)
		make_operation(operation)
		fg_bom.append("operations", operation)
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=50,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.save()
		work_order.submit()

		self.assertEqual(work_order.operations[0].batch_split, 1)
		self.assertEqual(flt(work_order.operations[0].weight_per_piece), 10.0)

		source_entry = make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)
		parent_batch = get_batch_from_bundle(source_entry.items[0].serial_and_batch_bundle)

		job_card = frappe.get_doc(
			"Job Card", frappe.db.get_value("Job Card", {"work_order": work_order.name}, "name")
		)
		self.assertEqual(job_card.batch_split, 1)

		job_card.append(
			"time_logs",
			{"from_time": "2024-03-01 08:00:00", "to_time": "2024-03-01 09:00:00", "completed_qty": 50},
		)
		job_card.save()
		job_card.submit()

		manufacture_entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		manufacture_entry.submit()

		rm_row = next(row for row in manufacture_entry.items if row.item_code == rm)
		self.assertEqual(flt(rm_row.transfer_qty), 50.0)

		fg_row = next(row for row in manufacture_entry.items if row.item_code == fg)
		self.assertEqual(flt(fg_row.transfer_qty), 50.0)

		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": fg_row.serial_and_batch_bundle},
			fields=["batch_no", "qty"],
		)

		self.assertEqual(len(entries), 5)
		for entry in entries:
			self.assertEqual(flt(entry.qty), 10.0)
			self.assertTrue(frappe.db.get_value("Batch", entry.batch_no, "batch_id").startswith("BS-ROD-PC-"))
			self.assertEqual(frappe.db.get_value("Batch", entry.batch_no, "parent_batch"), parent_batch)

		manufacture_entry.reload()
		manufacture_entry.cancel()

		for entry in entries:
			self.assertTrue(frappe.db.exists("Batch", entry.batch_no))

		self.assertTrue(frappe.db.exists("Batch", parent_batch))

	def test_semi_fg_pending_qty_is_left_to_another_job_card(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Pending Qty RM 1", {"is_stock_item": 1}).name
		fg = make_item("Pending Qty FG 1", {"is_stock_item": 1}).name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})

		operation = {
			"operation": "Pending Qty Op A",
			"workstation": "_Test Workstation A",
			"finished_good": fg,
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
		fg_bom.append("operations", operation)
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {"from_time": "2024-04-01 08:00:00"})
		job_card.save()

		job_card.complete_job_card(
			qty=2,
			for_quantity=5,
			pending_qty=3,
			process_loss_qty=0,
			end_time="2024-04-01 09:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.for_quantity), 5)
		self.assertEqual(flt(job_card.pending_qty), 3)
		self.assertEqual(flt(job_card.process_loss_qty), 0)

		job_card.submit()
		self.assertEqual(job_card.status, "To Manufacture")

		manufacturing_entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		finished_item = next(row for row in manufacturing_entry.items if row.is_finished_item)
		self.assertEqual(flt(finished_item.qty), 2)
		raw_material = next(row for row in manufacturing_entry.items if row.item_code == rm)
		self.assertEqual(flt(raw_material.qty), 2)
		manufacturing_entry.submit()

		job_card.reload()
		self.assertEqual(flt(job_card.manufactured_qty), 2)
		self.assertEqual(job_card.status, "Completed")

		make_job_card(
			work_order.name,
			[
				{
					"name": work_order.operations[0].name,
					"operation": "Pending Qty Op A",
					"qty": 3,
					"pending_qty": 3,
				}
			],
		)
		follow_up_job_card = frappe.get_last_doc(
			"Job Card", {"work_order": work_order.name, "operation_id": work_order.operations[0].name}
		)
		self.assertEqual(flt(follow_up_job_card.for_quantity), 3)

	def test_semi_fg_process_loss_rolls_up_to_work_order(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Process Loss Rollup RM 1", {"is_stock_item": 1}).name
		fg = make_item("Process Loss Rollup FG 1", {"is_stock_item": 1}).name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})

		operation = {
			"operation": "Process Loss Rollup Op A",
			"workstation": "_Test Workstation A",
			"finished_good": fg,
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
		fg_bom.append("operations", operation)
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=10,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)

		job_card = self.get_first_job_card(work_order.name)
		job_card.append("time_logs", {"from_time": "2024-05-01 08:00:00"})
		job_card.save()

		job_card.complete_job_card(
			qty=8,
			for_quantity=10,
			pending_qty=0,
			process_loss_qty=2,
			end_time="2024-05-01 09:00:00",
		)

		job_card.reload()
		self.assertEqual(flt(job_card.process_loss_qty), 2)

		job_card.submit()
		frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item()).submit()

		self.assertEqual(
			flt(
				frappe.db.get_value("Work Order Operation", work_order.operations[0].name, "process_loss_qty")
			),
			2,
		)

		work_order.reload()
		self.assertEqual(flt(work_order.produced_qty), 8)
		self.assertEqual(flt(work_order.process_loss_qty), 2)
		self.assertEqual(work_order.status, "Completed")

	def test_semi_fg_process_loss_of_an_intermediate_operation_rolls_up_to_work_order(self):
		"""Loss booked by an earlier operation shrinks what the final operation can produce,
		so it has to show up on the work order even though the final operation loses nothing."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Intermediate Loss RM 1", {"is_stock_item": 1}).name
		sfg = make_item("Intermediate Loss SFG 1", {"is_stock_item": 1}).name
		fg = make_item("Intermediate Loss FG 1", {"is_stock_item": 1}).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)

		operations = [
			{
				"operation": "Intermediate Loss Op A",
				"finished_good": sfg,
				"bom_no": sfg_bom.name,
				"sequence_id": 1,
			},
			{
				"operation": "Intermediate Loss Op B",
				"finished_good": fg,
				"is_final_finished_good": 1,
				"sequence_id": 2,
			},
		]

		for row in operations:
			row.update(
				{
					"workstation": "_Test Workstation A",
					"finished_good_qty": 1,
					"time_in_mins": 60,
					"source_warehouse": warehouse,
					"fg_warehouse": warehouse,
					"skip_material_transfer": 1,
				}
			)
			make_workstation(row)
			make_operation(row)
			fg_bom.append("operations", row)

		fg_bom.append("items", {"item_code": sfg, "qty": 1, "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=10,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		for row in work_order.operations:
			row.time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=100, basic_rate=100)

		def get_job_card(operation):
			return frappe.get_doc(
				"Job Card",
				frappe.db.get_value(
					"Job Card",
					{"work_order": work_order.name, "operation": operation, "docstatus": 0},
					"name",
				),
			)

		jc_a = get_job_card("Intermediate Loss Op A")
		jc_a.append("time_logs", {"from_time": "2024-06-01 08:00:00"})
		jc_a.save()
		jc_a.complete_job_card(
			qty=8, for_quantity=10, pending_qty=0, process_loss_qty=2, end_time="2024-06-01 09:00:00"
		)
		jc_a.reload()
		jc_a.submit()
		frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item()).submit()

		work_order.reload()
		self.assertEqual(flt(work_order.process_loss_qty), 2)

		# Operation A handed over only 8 units, so the final operation works on 8.
		jc_b = get_job_card("Intermediate Loss Op B")
		jc_b.for_quantity = 8
		for row in jc_b.items:
			row.required_qty = 8
		jc_b.append(
			"time_logs",
			{"from_time": "2024-06-02 08:00:00", "to_time": "2024-06-02 09:00:00", "completed_qty": 8},
		)
		jc_b.save()
		jc_b.submit()
		frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item()).submit()

		work_order.reload()
		self.assertEqual(flt(work_order.produced_qty), 8)
		self.assertEqual(flt(work_order.process_loss_qty), 2)
		self.assertEqual(work_order.status, "Completed")

	def test_semi_fg_sequence_needs_previous_operations_manufactured(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm1 = make_item("Sequence Check RM 1", {"is_stock_item": 1}).name
		rm2 = make_item("Sequence Check RM 2", {"is_stock_item": 1}).name
		sfg1 = make_item("Sequence Check SFG 1", {"is_stock_item": 1}).name
		sfg2 = make_item("Sequence Check SFG 2", {"is_stock_item": 1}).name
		fg = make_item("Sequence Check FG 1", {"is_stock_item": 1}).name

		semi_fg_boms = {}
		for semi_fg_item, raw_material in ((sfg1, rm1), (sfg2, rm2)):
			bom = frappe.new_doc("BOM", company="_Test Company", item=semi_fg_item, quantity=1)
			bom.append("items", {"item_code": raw_material, "qty": 1})
			bom.insert()
			bom.submit()
			semi_fg_boms[semi_fg_item] = bom.name

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)

		operations = [
			{
				"operation": "Sequence Check Op A",
				"finished_good": sfg1,
				"bom_no": semi_fg_boms[sfg1],
				"sequence_id": 1,
			},
			{
				"operation": "Sequence Check Op B",
				"finished_good": sfg2,
				"bom_no": semi_fg_boms[sfg2],
				"sequence_id": 1,
			},
			{
				"operation": "Sequence Check Op C",
				"finished_good": fg,
				"is_final_finished_good": 1,
				"sequence_id": 2,
			},
		]

		for row in operations:
			row.update(
				{
					"workstation": "_Test Workstation A",
					"finished_good_qty": 1,
					"time_in_mins": 60,
					"source_warehouse": warehouse,
					"fg_warehouse": warehouse,
					"skip_material_transfer": 1,
				}
			)

			make_workstation(row)
			make_operation(row)
			fg_bom.append("operations", row)

		fg_bom.append("items", {"item_code": sfg1, "qty": 1, "operation_row_id": 3})
		fg_bom.append("items", {"item_code": sfg2, "qty": 1, "operation_row_id": 3})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)

		for row in work_order.operations:
			row.time_in_mins = 60

		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm1, target=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item_code=rm2, target=warehouse, qty=10, basic_rate=100)

		def get_job_card(operation):
			return frappe.get_doc(
				"Job Card",
				frappe.db.get_value(
					"Job Card",
					{"work_order": work_order.name, "operation": operation, "docstatus": 0},
					"name",
				),
			)

		def add_time_log(job_card, day, qty):
			job_card.append(
				"time_logs",
				{
					"from_time": f"2024-01-{day} 08:00:00",
					"to_time": f"2024-01-{day} 09:00:00",
					"completed_qty": qty,
				},
			)

		jc_a = get_job_card("Sequence Check Op A")
		jc_a.for_quantity = 3
		add_time_log(jc_a, "01", 3)
		jc_a.submit()

		jc_b = get_job_card("Sequence Check Op B")
		add_time_log(jc_b, "02", jc_b.for_quantity)
		jc_b.submit()
		frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item()).submit()

		jc_c = get_job_card("Sequence Check Op C")
		jc_c.for_quantity = 3
		add_time_log(jc_c, "03", 3)
		self.assertRaises(OperationSequenceError, jc_c.save)

		frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item()).submit()

		jc_c.reload()
		jc_c.for_quantity = 4
		add_time_log(jc_c, "03", 4)
		self.assertRaises(OperationSequenceError, jc_c.save)

		jc_c.reload()
		jc_c.for_quantity = 3
		add_time_log(jc_c, "03", 3)
		jc_c.submit()

		self.assertEqual(jc_c.docstatus, 1)

	def test_unstarted_job_card_saves_before_previous_operations_produce(self):
		"""Allow preparation edits before the prior operation starts."""
		from erpnext.manufacturing.doctype.job_card.job_card import make_time_log
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.setup.doctype.employee.test_employee import make_employee
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Unstarted Prep RM", {"is_stock_item": 1}).name
		fg = make_item("Unstarted Prep FG", {"is_stock_item": 1}).name

		bom = frappe.new_doc("BOM", company="_Test Company", item=fg, quantity=1, with_operations=1)
		bom.append("items", {"item_code": rm, "qty": 1})
		for row in (
			{"operation": "Unstarted Prep Op A", "sequence_id": 1},
			{"operation": "Unstarted Prep Op B", "sequence_id": 2},
		):
			row.update({"workstation": "_Test Workstation A", "time_in_mins": 60})
			make_workstation(row)
			make_operation(row)
			bom.append("operations", row)
		bom.insert()
		bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.save()
		work_order.submit()

		jc_b = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card",
				{"work_order": work_order.name, "operation": "Unstarted Prep Op B", "docstatus": 0},
				"name",
			),
		)

		self.assertFalse(jc_b.time_logs)
		self.assertEqual(jc_b.total_completed_qty, 0)

		jc_b.source_warehouse = "_Test Warehouse - _TC"
		jc_b.save()
		self.assertEqual(jc_b.docstatus, 0)
		self.assertEqual(jc_b.source_warehouse, "_Test Warehouse - _TC")

		# Submit still follows the sequence, also for cards that skip the time log check.
		self.assertRaises(OperationSequenceError, jc_b.submit)
		jc_b.reload()

		employee = make_employee("prep_test@example.com", company="_Test Company")
		self.assertRaises(
			OperationSequenceError,
			make_time_log,
			{
				"job_card_id": jc_b.name,
				"from_time": "2024-01-01 08:00:00",
				"employees": [{"employee": employee}],
			},
		)

		# Start Job adds a time log and saves, so the sequence check runs.
		self.assertRaises(
			OperationSequenceError,
			jc_b.start_timer,
			start_time="2024-01-01 08:00:00",
			employees=[{"employee": employee}],
		)

	def test_semi_fg_batch_auto_pull_on_manufacture(self):
		"""Batch produced by an operation should auto-pull into the next operation's
		semi-finished consumption row (skip-transfer Manufacture entry)."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 0)
		frappe.db.set_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order", 0)
		warehouse = "Stores - _TC"

		rm1 = make_item("Auto Pull RM 1", {"is_stock_item": 1}).name
		rm2 = make_item("Auto Pull RM 2", {"is_stock_item": 1}).name
		fg1 = make_item("Auto Pull FG 1", {"is_stock_item": 1}).name
		sfg = make_item(
			"Auto Pull SFG 1",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "AP-SFG-.#####",
			},
		).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm1, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg1,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm2, "qty": 1})

		operation1 = {
			"operation": "Auto Pull Op A",
			"workstation": "_Test Workstation A",
			"finished_good": sfg,
			"bom_no": sfg_bom.name,
			"finished_good_qty": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		operation2 = {
			"operation": "Auto Pull Op B",
			"workstation": "_Test Workstation A",
			"finished_good": fg1,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 2,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}

		make_workstation(operation1)
		make_operation(operation1)
		make_operation(operation2)

		fg_bom.append("operations", operation1)
		fg_bom.append("operations", operation2)
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "uom": "Nos", "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg1,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.operations[1].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm1, target=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item_code=rm2, target=warehouse, qty=10, basic_rate=100)

		# Operation A -> produces the SFG batch
		jc_a = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "Auto Pull Op A"}, "name"
			),
		)
		jc_a.append(
			"time_logs",
			{
				"from_time": "2024-01-01 08:00:00",
				"to_time": "2024-01-01 09:00:00",
				"completed_qty": jc_a.for_quantity,
			},
		)
		jc_a.submit()
		me_a = frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item())
		me_a.submit()

		me_a.reload()
		sfg_fg_row = next(r for r in me_a.items if r.is_finished_item and r.item_code == sfg)
		self.assertTrue(sfg_fg_row.serial_and_batch_bundle)
		produced_batches = get_batches_from_bundle(sfg_fg_row.serial_and_batch_bundle)

		# Operation B -> consumes the SFG; its batch should be auto-pulled from Operation A
		jc_b = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "Auto Pull Op B"}, "name"
			),
		)
		jc_b.append(
			"time_logs",
			{
				"from_time": "2024-02-01 08:00:00",
				"to_time": "2024-02-01 09:00:00",
				"completed_qty": jc_b.for_quantity,
			},
		)
		jc_b.submit()
		me_b = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())

		sfg_consume_row = next(r for r in me_b.items if r.item_code == sfg and r.s_warehouse)
		self.assertTrue(
			sfg_consume_row.serial_and_batch_bundle,
			"Previous operation's batch was not auto-pulled into the semi-finished consumption row",
		)
		consumed_batches = get_batches_from_bundle(sfg_consume_row.serial_and_batch_bundle)
		self.assertEqual(set(consumed_batches.keys()), set(produced_batches.keys()))

	def test_manufacture_entry_process_loss_not_taken_from_previous_operation(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm1 = make_item("PL Scope RM 1", {"is_stock_item": 1}).name
		rm2 = make_item("PL Scope RM 2", {"is_stock_item": 1}).name
		sfg = make_item("PL Scope SFG 1", {"is_stock_item": 1}).name
		fg1 = make_item("PL Scope FG 1", {"is_stock_item": 1}).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm1, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg1,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		operation1 = {
			"operation": "PL Scope Op A",
			"workstation": "_Test Workstation A",
			"finished_good": sfg,
			"bom_no": sfg_bom.name,
			"finished_good_qty": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		operation2 = {
			"operation": "PL Scope Op B",
			"workstation": "_Test Workstation A",
			"finished_good": fg1,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 2,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		make_workstation(operation1)
		make_operation(operation1)
		make_operation(operation2)
		fg_bom.append("operations", operation1)
		fg_bom.append("operations", operation2)
		fg_bom.append("items", {"item_code": rm2, "qty": 1})
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg1,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
		)

		make_stock_entry(item_code=rm1, target=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item_code=rm2, target=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item_code=sfg, target=warehouse, qty=10, basic_rate=100)

		jc_a = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "PL Scope Op A"}, "name"
			),
		)
		jc_a.append(
			"time_logs",
			{"from_time": "2024-01-01 08:00:00", "to_time": "2024-01-01 09:00:00", "completed_qty": 3},
		)
		jc_a.pending_qty = 0
		jc_a.process_loss_qty = 2
		jc_a.submit()
		me_a = frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item())
		me_a.submit()
		self.assertEqual(flt(me_a.process_loss_qty), 2.0)

		jc_b = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "PL Scope Op B"}, "name"
			),
		)
		jc_b.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 3},
		)
		jc_b.pending_qty = 2
		jc_b.submit()
		me_b = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())

		# operation A's loss must not leak into operation B's entry
		self.assertEqual(flt(me_b.process_loss_qty), 0.0)
		fg_row = next(row for row in me_b.items if row.is_finished_item)
		self.assertEqual(flt(fg_row.qty), 3.0)
		me_b.submit()

	def test_subcontracted_job_card_received_qty_counts_for_later_operations(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_subcontracting_order
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry
		from erpnext.manufacturing.doctype.job_card.mapper import make_subcontracting_po
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			get_mapped_subcontracting_receipt,
		)

		warehouse = "Stores - _TC"
		rm = make_item("Subcontracted Later Op RM", {"is_stock_item": 1}).name
		sfg = make_item("Subcontracted Later Op SFG", {"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		fg = make_item("Subcontracted Later Op FG", {"is_stock_item": 1}).name
		service = make_item("Subcontracted Later Op Service", {"is_stock_item": 0}).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()
		frappe.get_doc(
			{
				"doctype": "Subcontracting BOM",
				"finished_good": sfg,
				"finished_good_qty": 1,
				"service_item": service,
				"service_item_qty": 1,
				"finished_good_bom": sfg_bom.name,
				"is_active": 1,
			}
		).insert()

		common = {
			"workstation": "_Test Workstation A",
			"finished_good_qty": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		sterilization = {
			**common,
			"operation": "Subcontracted Later Op Sterilization",
			"finished_good": sfg,
			"is_subcontracted": 1,
			"bom_no": sfg_bom.name,
			"sequence_id": 1,
			"batch_size": 6,
		}
		packaging = {
			**common,
			"operation": "Subcontracted Later Op Packaging",
			"finished_good": fg,
			"is_final_finished_good": 1,
			"sequence_id": 2,
		}
		make_workstation(sterilization)
		make_operation(sterilization)
		make_operation(packaging)
		frappe.db.set_value(
			"Operation",
			sterilization["operation"],
			{"create_job_card_based_on_batch_size": 1, "batch_size": 6},
		)

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("operations", sterilization)
		fg_bom.append("operations", packaging)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg,
			qty=10,
			source_warehouse=warehouse,
			wip_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
		)
		make_stock_entry(item_code=rm, target=warehouse, qty=10, basic_rate=100)

		first, second = frappe.get_all(
			"Job Card",
			filters={"work_order": work_order.name, "operation": sterilization["operation"]},
			order_by="creation",
			pluck="name",
		)
		frappe.get_doc("Job Card", first).submit()

		# receive the first job card's 6 from the subcontractor
		supplier_warehouse = create_warehouse("Subcontracted Later Op Supplier WH", company="_Test Company")
		po = frappe.get_doc(make_subcontracting_po(first))
		po.supplier = "_Test Supplier"
		po.supplier_warehouse = supplier_warehouse
		po.schedule_date = today()
		for item in po.items:
			item.schedule_date = today()
			item.qty = item.fg_item_qty = 6
		po.submit()
		sco = make_subcontracting_order(po.name)
		sco.supplier_warehouse = supplier_warehouse
		sco.submit()
		frappe.get_doc(make_rm_stock_entry(sco.name)).submit()
		get_mapped_subcontracting_receipt(sco.name, items=[{"name": sco.items[0].name, "qty": 6}]).submit()

		packaging_job_card = self.get_semi_fg_job_card(work_order, packaging["operation"])
		packaging_job_card.for_quantity = 6
		packaging_job_card.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 6},
		)
		packaging_job_card.submit()
		frappe.get_doc(packaging_job_card.make_stock_entry_for_semi_fg_item()).submit()

		# packaging used the 6 received, so the rest of sterilization can still be submitted
		frappe.get_doc("Job Card", second).submit()
		completed_qty = frappe.db.get_value(
			"Work Order Operation",
			{"parent": work_order.name, "operation": sterilization["operation"]},
			"completed_qty",
		)
		self.assertEqual(completed_qty, 6)

	def make_semi_fg_work_order(self, prefix, qty=5):
		"""Two-operation semi FG work order: Op A makes the SFG from RM 1, final Op B
		consumes it. Both operations skip material transfer; stock is pre-seeded."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm1 = make_item(f"{prefix} RM 1", {"is_stock_item": 1}).name
		rm2 = make_item(f"{prefix} RM 2", {"is_stock_item": 1}).name
		sfg = make_item(f"{prefix} SFG 1", {"is_stock_item": 1}).name
		fg1 = make_item(f"{prefix} FG 1", {"is_stock_item": 1}).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm1, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg1,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		operation1 = {
			"operation": f"{prefix} Op A",
			"workstation": "_Test Workstation A",
			"finished_good": sfg,
			"bom_no": sfg_bom.name,
			"finished_good_qty": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		operation2 = {
			"operation": f"{prefix} Op B",
			"workstation": "_Test Workstation A",
			"finished_good": fg1,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 2,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		make_workstation(operation1)
		make_operation(operation1)
		make_operation(operation2)
		fg_bom.append("operations", operation1)
		fg_bom.append("operations", operation2)
		fg_bom.append("items", {"item_code": rm2, "qty": 1})
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg1,
			qty=qty,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
		)

		for item_code in (rm1, rm2, sfg):
			make_stock_entry(item_code=item_code, target=warehouse, qty=10, basic_rate=100)

		return work_order

	def get_semi_fg_job_card(self, work_order, operation):
		return frappe.get_doc(
			"Job Card",
			frappe.db.get_value("Job Card", {"work_order": work_order.name, "operation": operation}, "name"),
		)

	def test_partial_manufacture_entry_then_finish(self):
		work_order = self.make_semi_fg_work_order("PL Partial")

		jc_a = self.get_semi_fg_job_card(work_order, "PL Partial Op A")
		jc_a.append(
			"time_logs",
			{"from_time": "2024-01-01 08:00:00", "to_time": "2024-01-01 09:00:00", "completed_qty": 5},
		)
		jc_a.submit()
		frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item()).submit()

		jc_b = self.get_semi_fg_job_card(work_order, "PL Partial Op B")
		jc_b.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 3},
		)
		jc_b.pending_qty = 0
		jc_b.process_loss_qty = 2
		jc_b.submit()

		# book 1 of the 3 finished units now; the full process loss goes with this first entry,
		# so it accounts for 3 of 5 and its materials are trimmed to the same share
		first = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())
		fg_row = next(row for row in first.items if row.is_finished_item)
		fg_row.qty = 1
		for row in first.items:
			if row.s_warehouse and not row.is_finished_item:
				row.qty = flt(row.qty) * 3 / 5
		first.save()
		first.submit()

		# the follow-up entry must be generated net of the already-booked loss and still submit
		jc_b.reload()
		second = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())
		fg_row = next(row for row in second.items if row.is_finished_item)
		self.assertEqual(flt(fg_row.qty), 2.0)
		self.assertEqual(flt(second.process_loss_qty), 0.0)
		second.submit()

		jc_b.reload()
		self.assertEqual(flt(jc_b.manufactured_qty), 3.0)

		# across both entries, consumption adds up to the job card's requirement of 5, no more
		consumed = frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": ["in", [first.name, second.name]], "s_warehouse": ["is", "set"]},
			fields=["item_code", {"SUM": "qty", "as": "qty"}],
			group_by="item_code",
		)
		self.assertTrue(consumed)
		for row in consumed:
			self.assertEqual(flt(row.qty), 5.0, f"{row.item_code} mis-consumed across partial entries")

	def test_update_after_submit_keeps_manufacture_entry_intact(self):
		work_order = self.make_semi_fg_work_order("PL Update")

		jc_a = self.get_semi_fg_job_card(work_order, "PL Update Op A")
		jc_a.append(
			"time_logs",
			{"from_time": "2024-01-01 08:00:00", "to_time": "2024-01-01 09:00:00", "completed_qty": 3},
		)
		jc_a.pending_qty = 0
		jc_a.process_loss_qty = 2
		jc_a.submit()

		entry = frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item())
		entry.submit()

		if not frappe.db.exists("Print Heading", "_Test SFG Heading"):
			frappe.get_doc({"doctype": "Print Heading", "print_heading": "_Test SFG Heading"}).insert()

		entry.reload()
		entry.select_print_heading = "_Test SFG Heading"
		entry.save()

		entry.reload()
		self.assertEqual(flt(entry.process_loss_qty), 2.0)

	def test_stale_manufacture_draft_cannot_over_produce_without_operation_bom(self):
		work_order = self.make_semi_fg_work_order("PL NoBom")

		jc_a = self.get_semi_fg_job_card(work_order, "PL NoBom Op A")
		jc_a.append(
			"time_logs",
			{"from_time": "2024-01-01 08:00:00", "to_time": "2024-01-01 09:00:00", "completed_qty": 5},
		)
		jc_a.submit()
		frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item()).submit()

		# Op B has no operation BOM, so its entries carry no For Quantity to validate against
		jc_b = self.get_semi_fg_job_card(work_order, "PL NoBom Op B")
		jc_b.append(
			"time_logs",
			{"from_time": "2024-02-01 08:00:00", "to_time": "2024-02-01 09:00:00", "completed_qty": 3},
		)
		jc_b.pending_qty = 0
		jc_b.process_loss_qty = 2
		jc_b.submit()

		draft_one = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())
		draft_two = frappe.get_doc(jc_b.make_stock_entry_for_semi_fg_item())

		draft_one.submit()

		stale = frappe.get_doc("Stock Entry", draft_two.name)
		self.assertRaises(frappe.ValidationError, stale.submit)

	def test_semi_fg_auto_pull_with_uom_conversion(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.services.manufacturing import (
			set_previous_operation_serial_batch,
		)
		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle

		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 0)
		frappe.db.set_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order", 0)
		warehouse = "Stores - _TC"

		rm1 = make_item("UOM Pull RM 1", {"is_stock_item": 1}).name
		rm2 = make_item("UOM Pull RM 2", {"is_stock_item": 1}).name
		fg1 = make_item("UOM Pull FG 1", {"is_stock_item": 1}).name
		sfg = make_item(
			"UOM Pull SFG 1",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "UP-SFG-.#####",
				"uoms": [{"uom": "Box", "conversion_factor": 5}],
			},
		).name

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm1, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg1,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		fg_bom.append("items", {"item_code": rm2, "qty": 1})

		operation1 = {
			"operation": "UOM Pull Op A",
			"workstation": "_Test Workstation A",
			"finished_good": sfg,
			"bom_no": sfg_bom.name,
			"finished_good_qty": 1,
			"sequence_id": 1,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}
		operation2 = {
			"operation": "UOM Pull Op B",
			"workstation": "_Test Workstation A",
			"finished_good": fg1,
			"finished_good_qty": 1,
			"is_final_finished_good": 1,
			"sequence_id": 2,
			"time_in_mins": 60,
			"source_warehouse": warehouse,
			"fg_warehouse": warehouse,
			"skip_material_transfer": 1,
		}

		make_workstation(operation1)
		make_operation(operation1)
		make_operation(operation2)

		fg_bom.append("operations", operation1)
		fg_bom.append("operations", operation2)
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "uom": "Nos", "operation_row_id": 2})
		fg_bom.insert()
		fg_bom.submit()

		work_order = make_wo_order_test_record(
			item=fg1,
			qty=5,
			source_warehouse=warehouse,
			fg_warehouse=warehouse,
			bom_no=fg_bom.name,
			skip_transfer=1,
			do_not_save=True,
		)
		work_order.operations[0].time_in_mins = 60
		work_order.operations[1].time_in_mins = 60
		work_order.save()
		work_order.submit()

		make_stock_entry(item_code=rm1, target=warehouse, qty=10, basic_rate=100)
		make_stock_entry(item_code=sfg, target=warehouse, qty=5, basic_rate=100, posting_date="2024-01-01")

		jc_a = frappe.get_doc(
			"Job Card",
			frappe.db.get_value(
				"Job Card", {"work_order": work_order.name, "operation": "UOM Pull Op A"}, "name"
			),
		)
		jc_a.append(
			"time_logs",
			{
				"from_time": "2024-02-01 08:00:00",
				"to_time": "2024-02-01 09:00:00",
				"completed_qty": jc_a.for_quantity,
			},
		)
		jc_a.submit()
		me_a = frappe.get_doc(jc_a.make_stock_entry_for_semi_fg_item())
		me_a.submit()
		me_a.reload()

		sfg_fg_row = next(r for r in me_a.items if r.is_finished_item and r.item_code == sfg)
		produced_batches = get_batches_from_bundle(sfg_fg_row.serial_and_batch_bundle)

		se = frappe.new_doc("Stock Entry")
		se.company = "_Test Company"
		se.purpose = "Material Transfer"
		se.work_order = work_order.name
		se.set_stock_entry_type()
		row = se.append(
			"items",
			{
				"item_code": sfg,
				"qty": 1,
				"uom": "Box",
				"conversion_factor": 5,
				"s_warehouse": warehouse,
				"t_warehouse": "_Test Warehouse - _TC",
			},
		)
		set_previous_operation_serial_batch(se, row)

		self.assertTrue(row.serial_and_batch_bundle)
		self.assertEqual(
			abs(frappe.db.get_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "total_qty")),
			5.0,
		)

		se.save()
		se.submit()
		se.reload()

		row = se.items[0]
		consumed_batches = get_batches_from_bundle(row.serial_and_batch_bundle)
		self.assertEqual(set(consumed_batches.keys()), set(produced_batches.keys()))
		self.assertEqual(abs(sum(consumed_batches.values())), 5.0)

	def test_secondary_items_without_sfg(self):
		for row in frappe.get_doc("BOM", self.work_order.bom_no).items:
			make_stock_entry(
				item_code=row.item_code,
				target="_Test Warehouse - _TC",
				qty=10,
				basic_rate=100,
			)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		job_card.append(
			"secondary_items", {"item_code": "_Test Item", "stock_qty": 2, "secondary_item_type": "Scrap"}
		)
		job_card.append(
			"time_logs",
			{
				"from_time": "2009-01-01 12:06:25",
				"to_time": "2009-01-01 12:37:25",
				"completed_qty": job_card.for_quantity,
			},
		)
		job_card.save()
		job_card.submit()

		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		s = frappe.get_doc(make_stock_entry_for_wo(self.work_order.name, "Manufacture"))
		s.submit()

		self.assertEqual(s.items[3].item_code, "_Test Item")
		self.assertEqual(s.items[3].transfer_qty, 2)

		frappe.db.set_value(
			"Stock Entry Detail",
			s.items[3].name,
			{"secondary_item_type": None, "valuation_type": "Valuation Rate"},
		)

		from erpnext.stock.doctype.stock_entry.services.manufacturing import ManufactureStockEntry

		stock_entry = frappe.get_doc({"doctype": "Stock Entry", "work_order": self.work_order.name})
		used_secondary_items = ManufactureStockEntry(stock_entry).get_used_secondary_items()
		self.assertEqual(used_secondary_items[("_Test Item", "Scrap")], 2)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_secondary_items_with_process_loss(self):
		stock_entry = self.make_job_card_scrap_entry(completed_qty=8)
		self.assertEqual(stock_entry.process_loss_qty, 2)
		self.assertEqual([row.qty for row in stock_entry.items if row.item_code == "JC Loss Scrap"], [3])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_secondary_items_with_bom_process_loss(self):
		stock_entry = self.make_job_card_scrap_entry(completed_qty=10, process_loss_percentage=20)
		self.assertEqual(stock_entry.process_loss_qty, 2)
		self.assertEqual([row.qty for row in stock_entry.items if row.item_code == "JC Loss Scrap"], [3])

	def make_job_card_scrap_entry(self, completed_qty, process_loss_percentage=0):
		"""Manufacture entry for 10 after a Job Card records 3 scrap."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("JC Loss Scrap RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		fg = make_item("JC Loss Scrap FG", {"is_stock_item": 1}).name
		scrap = make_item("JC Loss Scrap", {"is_stock_item": 1, "valuation_rate": 5}).name
		operation = {"operation": "JC Loss Scrap Op", "workstation": "JC Loss Scrap WS", "time_in_mins": 60}
		make_workstation(operation)
		make_operation(operation)

		bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=10,
			with_operations=1,
			process_loss_percentage=process_loss_percentage,
		)
		bom.append("items", {"item_code": rm, "qty": 10})
		bom.append("operations", operation)
		bom.insert()
		bom.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=10, basic_rate=100)
		work_order = make_wo_order_test_record(
			item=fg, qty=10, bom_no=bom.name, skip_transfer=1, source_warehouse=warehouse
		)
		job_card = frappe.get_last_doc("Job Card", {"work_order": work_order.name})
		job_card.append(
			"secondary_items", {"item_code": scrap, "stock_qty": 3, "secondary_item_type": "Scrap"}
		)
		job_card.append(
			"time_logs",
			{
				"from_time": "2024-03-01 08:00:00",
				"to_time": "2024-03-01 09:00:00",
				"completed_qty": completed_qty,
			},
		)
		job_card.save()
		job_card.submit()

		return frappe.get_doc(make_stock_entry_for_work_order(work_order.name, "Manufacture", 10))

	def test_partial_manufacture_consumes_completed_share_of_job_card_transfer(self):
		"""A Job Card moves 10 RM and completes 6, so the Manufacture for 6 leaves 4 RM in WIP."""
		from erpnext.stock.utils import get_bin

		work_order, rm = make_partly_completed_job_card_transfer_order("JC Transfer Completed", 1)
		manufacture = frappe.get_doc(make_stock_entry_for_work_order(work_order.name, "Manufacture", 6))
		self.assertEqual(sum(row.transfer_qty for row in manufacture.items if row.item_code == rm), 6)

		manufacture.submit()
		self.assertEqual(get_bin(rm, work_order.wip_warehouse).actual_qty, 4)

	def test_partial_manufacture_consumes_its_share_of_job_card_transfer(self):
		"""The RM is used in two operations, so each Job Card moves its own share of it."""
		work_order, rm = make_partly_completed_job_card_transfer_order("JC Transfer Share", 2)
		manufacture = frappe.get_doc(make_stock_entry_for_work_order(work_order.name, "Manufacture", 6))
		self.assertEqual(sum(row.transfer_qty for row in manufacture.items if row.item_code == rm), 12)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_secondary_items_replace_bom_secondary_items(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{"secondary_item_type": "Scrap"}
		)
		item_code = bom.secondary_items[0].item_code
		self.assertEqual([row.qty for row in stock_entry.items if row.item_code == item_code], [3])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_secondary_items_kept_when_items_are_fetched_again(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{"secondary_item_type": "Scrap"}
		)
		stock_entry.fg_completed_qty = 5
		stock_entry.get_items()
		secondary_item = bom.secondary_items[0]
		self.assertEqual(
			[
				(row.qty, row.stock_uom)
				for row in stock_entry.items
				if row.item_code == secondary_item.item_code
			],
			# 3 * 5 / 10, rounded up for the whole-number UOM
			[(2, secondary_item.stock_uom)],
		)

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "BOM", "overproduction_percentage_for_work_order": 100},
	)
	def test_overproduction_past_job_card_qty_gets_no_job_card_secondary_items(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{"secondary_item_type": "Scrap"}
		)
		stock_entry.submit()
		overproduction = frappe.get_doc(
			make_stock_entry_for_work_order(stock_entry.work_order, "Manufacture", 1)
		)
		item_code = bom.secondary_items[0].item_code
		self.assertFalse([row for row in overproduction.items if row.item_code == item_code])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"backflush_raw_materials_based_on": "BOM", "overproduction_percentage_for_work_order": 100},
	)
	def test_overproduction_gets_only_the_job_card_secondary_items_left(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{"secondary_item_type": "Scrap"}
		)
		stock_entry.fg_completed_qty = 5
		stock_entry.get_items()
		stock_entry.submit()
		# 5 left on the Job Card, 5 past it
		overproduction = frappe.get_doc(
			make_stock_entry_for_work_order(stock_entry.work_order, "Manufacture", 10)
		)
		item_code = bom.secondary_items[0].item_code
		# the Job Card recorded 3 and the first entry booked 2
		self.assertEqual([row.qty for row in overproduction.items if row.item_code == item_code], [1])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_scrap_goes_to_work_order_scrap_warehouse(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{"secondary_item_type": "Scrap"}
		)
		scrap_warehouse = frappe.db.get_value("Work Order", stock_entry.work_order, "scrap_warehouse")
		row = next(row for row in stock_entry.items if row.item_code == bom.secondary_items[0].item_code)
		self.assertTrue(scrap_warehouse)
		self.assertEqual(row.t_warehouse, scrap_warehouse)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_secondary_item_keeps_bom_cost_allocation(self):
		bom, stock_entry = make_manufacture_entry_with_job_card_secondary_item(
			{
				"secondary_item_type": "Co-Product",
				"valuation_type": "% of Component Cost",
				"cost_allocation_per": 20,
			}
		)
		row = next(row for row in stock_entry.items if row.item_code == bom.secondary_items[0].item_code)
		self.assertEqual(row.bom_secondary_item, bom.secondary_items[0].name)
		self.assertEqual(row.basic_amount, 200)

	def test_operation_output_carries_only_its_non_stock_items(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("Per Op Service RM", {"is_stock_item": 1, "valuation_rate": 50}).name
		service_a = make_item("Per Op Service A Item", {"is_stock_item": 0, "valuation_rate": 30}).name
		service = make_item("Per Op Service", {"is_stock_item": 0, "valuation_rate": 100}).name
		unassigned = make_item("Per Op Unassigned Service", {"is_stock_item": 0, "valuation_rate": 40}).name
		sfg = make_item("Per Op Service SFG", {"is_stock_item": 1}).name
		fg = make_item("Per Op Service FG", {"is_stock_item": 1}).name
		make_stock_entry(item_code=rm, target=warehouse, qty=20, basic_rate=50)

		sfg_bom = frappe.new_doc("BOM", company="_Test Company", item=sfg, quantity=1)
		sfg_bom.append("items", {"item_code": rm, "qty": 1})
		sfg_bom.insert()
		sfg_bom.submit()

		fg_bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=1,
			with_operations=1,
			track_semi_finished_goods=1,
		)
		operations = [
			{"operation": "Per Op Service A", "finished_good": sfg, "bom_no": sfg_bom.name, "sequence_id": 1},
			{
				"operation": "Per Op Service B",
				"finished_good": fg,
				"is_final_finished_good": 1,
				"sequence_id": 2,
			},
		]
		for operation in operations:
			operation.update({"workstation": "Per Op Service WS", "finished_good_qty": 1, "time_in_mins": 60})
			make_workstation(operation)
			make_operation(operation)
			fg_bom.append("operations", operation)
		fg_bom.append("items", {"item_code": rm, "qty": 1, "operation_row_id": 1})
		fg_bom.append("items", {"item_code": sfg, "qty": 1, "operation_row_id": 2})
		fg_bom.append("items", {"item_code": service_a, "qty": 1, "operation_row_id": 1})
		fg_bom.append("items", {"item_code": service, "qty": 1, "operation_row_id": 2})
		fg_bom.append("items", {"item_code": unassigned, "qty": 1})
		fg_bom.insert()
		fg_bom.submit()
		service_a_amount = next(row.base_amount for row in fg_bom.items if row.item_code == service_a)
		service_amount = sum(
			row.base_amount for row in fg_bom.items if row.item_code in (service, unassigned)
		)

		work_order = make_wo_order_test_record(
			item=fg, qty=10, source_warehouse=warehouse, bom_no=fg_bom.name, skip_transfer=1
		)
		non_stock_costs = []
		for index, operation in enumerate(operations):
			job_card = frappe.get_doc(
				"Job Card",
				frappe.db.get_value(
					"Job Card", {"work_order": work_order.name, "operation": operation["operation"]}, "name"
				),
			)
			job_card.append(
				"time_logs",
				{
					"from_time": f"2024-05-01 0{index}:00:00",
					"to_time": f"2024-05-01 0{index}:30:00",
					"completed_qty": job_card.for_quantity,
				},
			)
			job_card.submit()
			stock_entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
			non_stock_costs.append(
				sum(
					row.amount for row in stock_entry.additional_costs if row.description == "Non stock items"
				)
			)
			stock_entry.submit()

		self.assertEqual(non_stock_costs, [flt(service_a_amount * 10), flt(service_amount * 10)])

	def test_job_card_secondary_item_relinks_when_its_item_changes(self):
		"""A secondary row whose item changes links the BOM row of the new item, not the old one."""
		from erpnext.stock.doctype.item.test_item import make_item

		other_scrap = make_item("JC Relinked Scrap", {"is_stock_item": 1, "valuation_rate": 20}).name
		bom, job_card = make_job_card_with_bom_secondary_items(
			{"secondary_item_type": "Scrap"}, {"item_code": other_scrap, "secondary_item_type": "Scrap"}
		)
		row = job_card.append(
			"secondary_items",
			{"item_code": bom.secondary_items[0].item_code, "stock_qty": 3, "secondary_item_type": "Scrap"},
		)
		job_card.save()
		self.assertEqual(row.bom_secondary_item, bom.secondary_items[0].name)

		row.item_code = other_scrap
		job_card.save()
		self.assertEqual(row.bom_secondary_item, bom.secondary_items[1].name)

	def test_secondary_items_from_multiple_boms_stay_separate(self):
		"""Rows linked to different BOM rows keep their own quantity and valuation mode."""
		from erpnext.stock.doctype.item.test_item import make_item

		secondary_item = make_item(properties={"is_stock_item": 1, "valuation_rate": 50}).name

		bom_links = []
		for cost_allocation_per in (0, 10):
			fg_item = make_item(properties={"is_stock_item": 1}).name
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
					"item_code": secondary_item,
					"secondary_item_type": "Scrap",
					"qty": 1,
					"cost_allocation_per": cost_allocation_per,
					"valuation_type": "% of Component Cost" if cost_allocation_per else "Valuation Rate",
				},
			)
			bom_doc.save()
			bom_doc.submit()
			bom_links.append(bom_doc.secondary_items[0].name)

		for row in frappe.get_doc("BOM", self.work_order.bom_no).items:
			make_stock_entry(
				item_code=row.item_code,
				target="_Test Warehouse - _TC",
				qty=10,
				basic_rate=100,
			)

		job_card = frappe.get_last_doc("Job Card", {"work_order": self.work_order.name})
		job_card.append(
			"secondary_items",
			{
				"item_code": secondary_item,
				"stock_qty": 2,
				"secondary_item_type": "Scrap",
				"bom_secondary_item": bom_links[0],
			},
		)
		job_card.append(
			"secondary_items",
			{
				"item_code": secondary_item,
				"stock_qty": 3,
				"secondary_item_type": "Scrap",
				"bom_secondary_item": bom_links[1],
			},
		)
		job_card.append(
			"time_logs",
			{
				"from_time": "2009-01-01 12:06:25",
				"to_time": "2009-01-01 12:37:25",
				"completed_qty": job_card.for_quantity,
			},
		)
		job_card.save()
		job_card.submit()

		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_stock_entry_for_wo,
		)

		s = frappe.get_doc(make_stock_entry_for_wo(self.work_order.name, "Manufacture"))

		rows = {d.bom_secondary_item: d for d in s.items if d.item_code == secondary_item}
		self.assertEqual(len(rows), 2)
		self.assertEqual(rows[bom_links[0]].qty, 2)
		self.assertEqual(rows[bom_links[0]].valuation_type, "Valuation Rate")
		self.assertEqual(rows[bom_links[1]].qty, 3)
		self.assertEqual(rows[bom_links[1]].valuation_type, "% of Component Cost")

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 100}
	)
>>>>>>> ec3a57b (test(manufacturing): Job Card secondary items on refetch and overproduction)
	def test_operating_cost_with_overproduction(self):
		from erpnext.manufacturing.doctype.routing.test_routing import (
			create_routing,
			setup_bom,
			setup_operations,
		)
		from erpnext.manufacturing.doctype.work_order.work_order import make_job_card
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_entry as make_stock_entry_for_wo,
		)
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		suffix = random_string(5)
		workstation = make_workstation(
			workstation_name=f"Test Workstation for Overproduction {suffix}",
			hour_rate_rent=10,
			hour_rate_labour=10,
		)
		workstation.update(
			{
				"hour_rate_rent": 10,
				"hour_rate_labour": 10,
				"hour_rate_electricity": 0,
				"hour_rate_consumable": 0,
			}
		)
		workstation.save()
		operations = [
			{"operation": f"Test Operation 1 {suffix}", "workstation": workstation.name, "time_in_mins": 30},
			{"operation": f"Test Operation 2 {suffix}", "workstation": workstation.name, "time_in_mins": 30},
		]
		warehouse = create_warehouse(f"Test Warehouse for Overproduction {suffix}")
		setup_operations(operations)

		fg = make_item(f"Test FG for Overproduction {suffix}", {"stock_uom": "Nos", "is_stock_item": 1})
		rm = make_item(f"Test RM for Overproduction {suffix}", {"stock_uom": "Nos", "is_stock_item": 1})

		routing_doc = create_routing(routing_name=f"Testing Route {suffix}", operations=operations)
		bom_doc = setup_bom(
			item_code=fg.name,
			routing=routing_doc.name,
			raw_materials=[rm.name],
			source_warehouse=warehouse,
		)

		for row in bom_doc.items:
			make_stock_entry(
				item_code=row.item_code,
				target=row.source_warehouse,
				qty=100,
				basic_rate=100,
			)

		wo_doc = make_wo_order_test_record(
			production_item=fg.name,
			bom_no=bom_doc.name,
			qty=10,
			skip_transfer=1,
			source_warehouse=warehouse,
		)

		first_operation = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name, "sequence_id": 1},
			fields=["name"],
			order_by="sequence_id",
			limit=1,
		)[0].name

		jc = frappe.get_doc("Job Card", first_operation)
		from_time = "2025-01-02 09:00:00"
		for _ in jc.scheduled_time_logs:
			jc.append(
				"time_logs",
				{
					"from_time": from_time,
					"to_time": add_to_date(from_time, days=1),
					"completed_qty": 4,
				},
			)
		jc.for_quantity = 4
		jc.save()
		jc.submit()

		second_operation = frappe.get_all(
			"Job Card",
			filters={"work_order": wo_doc.name, "sequence_id": 2},
			fields=["name"],
			order_by="sequence_id",
			limit=1,
		)[0].name

		jc = frappe.get_doc("Job Card", second_operation)
		from_time = "2025-01-05 09:00:00"
		for _ in jc.scheduled_time_logs:
			jc.append(
				"time_logs",
				{
					"from_time": from_time,
					"to_time": add_to_date(from_time, days=2),
					"completed_qty": 4,
				},
			)
		jc.for_quantity = 4
		jc.save()
		jc.submit()

		s = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 6))  # overproduction
		s.submit()

		def assert_operating_costs(stock_entry, qty, previous_entries):
			wo_doc.reload()
			for idx, operation in enumerate(wo_doc.operations):
				consumed_cost = sum(
					entry.additional_costs[idx].amount for entry in previous_entries if entry.docstatus == 1
				)
				consumed_qty = sum(
					entry.additional_costs[idx].qty for entry in previous_entries if entry.docstatus == 1
				)
				remaining_cost = operation.actual_operating_cost - consumed_cost
				remaining_qty = operation.completed_qty - consumed_qty
				precision = stock_entry.additional_costs[idx].precision("amount")
				expected_cost = flt(remaining_cost / remaining_qty * min(remaining_qty, qty), precision)

				self.assertEqual(flt(stock_entry.additional_costs[idx].amount, precision), expected_cost)

		assert_operating_costs(s, 6, [])

		make_job_card(
			wo_doc.name,
			[
				{
					"name": wo_doc.operations[0].name,
					"operation": operations[0]["operation"],
					"workstation": wo_doc.operations[0].workstation,
					"qty": 2,
					"pending_qty": 2,
				}
			],
		)

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo_doc.name})
		from_time = "2025-01-09 09:00:00"
		job_card.append(
			"time_logs",
			{
				"from_time": from_time,
				"to_time": add_to_date(from_time, days=1),
				"completed_qty": 2,
			},
		)
		job_card.for_quantity = 2
		job_card.save()
		job_card.submit()

		make_job_card(
			wo_doc.name,
			[
				{
					"name": wo_doc.operations[1].name,
					"operation": operations[1]["operation"],
					"workstation": wo_doc.operations[1].workstation,
					"qty": 2,
					"pending_qty": 2,
				}
			],
		)

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo_doc.name})
		from_time = "2025-01-12 09:00:00"
		job_card.append(
			"time_logs",
			{
				"from_time": from_time,
				"to_time": add_to_date(from_time, days=2),
				"completed_qty": 2,
			},
		)
		job_card.for_quantity = 2
		job_card.save()
		job_card.submit()

		s2 = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 1))
		s2.submit()

		assert_operating_costs(s2, 1, [s])

		make_job_card(
			wo_doc.name,
			[
				{
					"name": wo_doc.operations[0].name,
					"operation": operations[0]["operation"],
					"workstation": wo_doc.operations[0].workstation,
					"qty": 2,
					"pending_qty": 2,
				}
			],
		)

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo_doc.name})
		from_time = "2025-01-16 09:00:00"
		job_card.append(
			"time_logs",
			{
				"from_time": from_time,
				"to_time": add_to_date(from_time, days=1),
				"completed_qty": 2,
			},
		)
		job_card.for_quantity = 2
		job_card.save()
		job_card.submit()

		make_job_card(
			wo_doc.name,
			[
				{
					"name": wo_doc.operations[1].name,
					"operation": operations[1]["operation"],
					"workstation": wo_doc.operations[1].workstation,
					"qty": 2,
					"pending_qty": 2,
				}
			],
		)

		job_card = frappe.get_last_doc("Job Card", {"work_order": wo_doc.name})
		from_time = "2025-01-19 09:00:00"
		job_card.append(
			"time_logs",
			{
				"from_time": from_time,
				"to_time": add_to_date(from_time, days=2),
				"completed_qty": 2,
			},
		)
		job_card.for_quantity = 2
		job_card.save()
		job_card.submit()

		s3 = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 2))
		s3.submit()

		assert_operating_costs(s3, 2, [s, s2])

		s2.cancel()

		s4 = frappe.get_doc(make_stock_entry_for_wo(wo_doc.name, "Manufacture", 3))
		s4.submit()

		assert_operating_costs(s4, 3, [s, s3])

	def test_completed_qty_sums_without_float_noise(self):
		jc = frappe.new_doc("Job Card")
		jc.update({"docstatus": 1, "for_quantity": 0.8, "total_completed_qty": 0.7, "process_loss_qty": 0.1})
		jc.append("items", {"item_code": "_Test Item"})
		jc.set_status()
		self.assertEqual(jc.status, "Completed")

	def test_set_process_loss(self):
		nothing_done = frappe.new_doc("Job Card")
		nothing_done.for_quantity = 10
		nothing_done.total_completed_qty = 0
		nothing_done.set_process_loss()
		self.assertEqual(nothing_done.process_loss_qty, 0)

		all_process_loss = frappe.new_doc("Job Card")
		all_process_loss.for_quantity = 10
		all_process_loss.process_loss_qty = 10
		all_process_loss.set_process_loss()
		self.assertEqual(all_process_loss.process_loss_qty, 10)

	def test_lowered_overproduction_allowance_checks_only_job_card_operation(self):
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation

		item = create_item("Lowered Allowance FG").name
		bom = frappe.new_doc("BOM", company="_Test Company", item=item, quantity=1, with_operations=1)
		bom.append("items", {"item_code": "_Test Item", "qty": 1})
		for operation in ("Lowered Allowance Op A", "Lowered Allowance Op B"):
			make_operation(operation=operation, workstation="_Test Workstation 1")
			bom.append(
				"operations",
				{"operation": operation, "workstation": "_Test Workstation 1", "time_in_mins": 1},
			)
		bom.insert()
		bom.submit()

		def complete(job_card, qty, hours):
			job_card.append(
				"time_logs",
				{
					"from_time": add_to_date(now(), hours=hours),
					"to_time": add_to_date(now(), hours=hours + 1),
					"completed_qty": qty,
				},
			)

		with change_settings("Manufacturing Settings", {"overproduction_percentage_for_work_order": 100}):
			work_order = make_wo_order_test_record(
				item=item, qty=2, bom_no=bom.name, skip_transfer=1, source_warehouse="Stores - _TC"
			)
			job_card_a = frappe.get_last_doc(
				"Job Card", {"work_order": work_order.name, "operation": "Lowered Allowance Op A"}
			)
			job_card_a.for_quantity = 4
			complete(job_card_a, 4, -4)
			job_card_a.submit()

		with change_settings("Manufacturing Settings", {"overproduction_percentage_for_work_order": 0}):
			job_card_b = frappe.get_last_doc(
				"Job Card", {"work_order": work_order.name, "operation": "Lowered Allowance Op B"}
			)
			complete(job_card_b, 2, -2)
			job_card_b.submit()

			operation_a = work_order.operations[0]
			self.assertRaisesRegex(
				frappe.ValidationError,
				"cannot be greater than Qty To Manufacture",
				make_job_card,
				work_order.name,
				[
					{
						"name": operation_a.name,
						"operation": operation_a.operation,
						"workstation": operation_a.workstation,
						"qty": 1,
						"pending_qty": 1,
					}
				],
			)

		work_order.reload()
		self.assertEqual([row.status for row in work_order.operations], ["Completed", "Completed"])

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_extra_job_card_is_refused_after_the_operation_is_complete(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 6}],
			skip_transfer=1,
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 60, 10))
		job_card.submit()

		extra_job_card = frappe.get_doc(
			{
				"doctype": "Job Card",
				"work_order": wo.name,
				"operation": operation,
				"operation_id": job_card.operation_id,
				"workstation": workstation,
				"for_quantity": 10,
				"company": wo.company,
				"wip_warehouse": "_Test Warehouse 1 - _TC",
				"posting_date": today(),
			}
		)
		self.assertRaisesRegex(
			frappe.ValidationError, "cannot be greater than Qty To Manufacture", extra_job_card.insert
		)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_sub_operations_with_two_operators_keep_completed_qty(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		operation = make_jc_review_operation(
			workstation, sub_operations=[{"operation": cutting}, {"operation": welding}]
		)
		rm_item = make_jc_review_item()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": rm_item, "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		)
		first_operator, second_operator = make_jc_review_employee(), make_jc_review_employee()

		job_card = get_jc_review_job_cards(wo.name)[0]
		for idx, (sub_operation, completed_qty) in enumerate(((cutting, 0), (welding, 10))):
			start = add_to_date("2031-03-03 08:00:00", hours=idx)
			job_card.append("time_logs", jc_review_log(start, 30, 0, first_operator, operation=sub_operation))
			job_card.append(
				"time_logs",
				jc_review_log(start, 30, completed_qty, second_operator, operation=sub_operation),
			)
		job_card.save()
		job_card.save()

		self.assertEqual([row.completed_qty for row in job_card.sub_operations], [0, 10])
		self.assertEqual((job_card.total_completed_qty, job_card.process_loss_qty), (10, 0))

	@change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 0, "mins_between_operations": 10}
	)
	def test_workstation_type_card_is_scheduled_on_the_free_workstation(self):
		workstation_type, (busy, free) = make_jc_review_type_workstations(2)
		make_jc_review_scheduled_job_card("2031-03-03 08:00:00", 12, workstation=busy)

		job_card = make_jc_review_scheduled_job_card(
			"2031-03-03 09:00:00", 6, workstation_type=workstation_type
		)
		self.assertEqual(job_card.workstation, free)
		self.assertEqual(
			[(str(row.from_time), str(row.to_time)) for row in job_card.scheduled_time_logs],
			[("2031-03-03 09:00:00", "2031-03-03 10:00:00")],
		)

	@change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 0, "mins_between_operations": 10}
	)
	def test_workstation_type_card_uses_spare_workstation_capacity(self):
		workstation_type, (workstation,) = make_jc_review_type_workstations(1)
		frappe.db.set_value("Workstation", workstation, "production_capacity", 2)
		make_jc_review_scheduled_job_card("2031-03-03 08:00:00", 12, workstation=workstation)

		job_card = make_jc_review_scheduled_job_card(
			"2031-03-03 09:00:00", 6, workstation_type=workstation_type
		)
		self.assertEqual(job_card.workstation, workstation)
		self.assertEqual(
			[(str(row.from_time), str(row.to_time)) for row in job_card.scheduled_time_logs],
			[("2031-03-03 09:00:00", "2031-03-03 10:00:00")],
		)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 0})
	def test_work_order_planned_end_date_is_the_latest_parallel_operation_end(self):
		long_workstation, short_workstation = make_jc_review_workstation(), make_jc_review_workstation()
		operations = [
			{
				"operation": make_jc_review_operation(workstation),
				"workstation": workstation,
				"time_in_mins": minutes,
				"sequence_id": 1,
			}
			for workstation, minutes in ((long_workstation, 9), (short_workstation, 6))
		]
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			operations,
			skip_transfer=1,
			planned_start_date="2031-05-05 08:00:00",
		)

		self.assertEqual(
			str(frappe.db.get_value("Work Order", wo.name, "planned_end_date")), "2031-05-05 09:30:00"
		)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_operation_cost_uses_each_job_card_workstation_rate(self):
		first_workstation = make_jc_review_workstation(hour_rate=600)
		second_workstation = make_jc_review_workstation(hour_rate=1200)
		operation = make_jc_review_operation(first_workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": first_workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		first_card = get_jc_review_job_cards(wo.name)[0]
		second_card = frappe.copy_doc(first_card)
		first_card.for_quantity = 5
		first_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 60, 5))
		first_card.submit()

		second_card.update({"workstation": second_workstation, "for_quantity": 5})
		second_card.set("time_logs", [jc_review_log("2031-03-03 10:00:00", 60, 5)])
		second_card.set("scheduled_time_logs", [])
		second_card.insert()
		second_card.submit()

		operation_cost = frappe.db.get_value(
			"Work Order Operation", {"parent": wo.name}, "actual_operating_cost"
		)
		self.assertEqual(operation_cost, 1800)

		second_card.cancel()
		operation_cost = frappe.db.get_value(
			"Work Order Operation", {"parent": wo.name}, "actual_operating_cost"
		)
		self.assertEqual(operation_cost, 600)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_operation_cost_of_job_card_without_hour_rate(self):
		workstation = make_jc_review_workstation(hour_rate=600)
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		first_card = get_jc_review_job_cards(wo.name)[0]
		second_card = frappe.copy_doc(first_card)
		first_card.for_quantity = 5
		first_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 60, 5))
		first_card.submit()
		# submitted before Job Cards stored their rate
		first_card.db_set("hour_rate", 0)

		second_card.for_quantity = 5
		second_card.set("time_logs", [jc_review_log("2031-03-03 10:00:00", 60, 5)])
		second_card.set("scheduled_time_logs", [])
		second_card.insert()
		second_card.submit()

		operation_cost = frappe.db.get_value(
			"Work Order Operation", {"parent": wo.name}, "actual_operating_cost"
		)
		self.assertEqual(operation_cost, 1200)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_operation_cost_of_job_card_without_hour_rate_on_alternate_workstation(self):
		workstation = make_jc_review_workstation(hour_rate=600)
		alternate_workstation = make_jc_review_workstation(hour_rate=300)
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		first_card = get_jc_review_job_cards(wo.name)[0]
		second_card = frappe.copy_doc(first_card)
		first_card.update({"workstation": alternate_workstation, "for_quantity": 5})
		first_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 60, 5))
		first_card.submit()
		# submitted before Job Cards stored their rate
		first_card.db_set("hour_rate", 0)

		second_card.for_quantity = 5
		second_card.set("time_logs", [jc_review_log("2031-03-03 10:00:00", 60, 5)])
		second_card.set("scheduled_time_logs", [])
		second_card.insert()
		second_card.submit()

		operation_cost = frappe.db.get_value(
			"Work Order Operation", {"parent": wo.name}, "actual_operating_cost"
		)
		self.assertEqual(operation_cost, 900)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_operation_cost_of_job_card_on_zero_rate_alternate_workstation(self):
		workstation = make_jc_review_workstation(hour_rate=600)
		zero_rate_workstation = make_jc_review_workstation(hour_rate=0)
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		first_card = get_jc_review_job_cards(wo.name)[0]
		second_card = frappe.copy_doc(first_card)
		first_card.for_quantity = 5
		first_card.append("time_logs", jc_review_log("2031-03-03 08:00:00", 60, 5))
		first_card.submit()

		second_card.update({"workstation": zero_rate_workstation, "for_quantity": 5})
		second_card.set("time_logs", [jc_review_log("2031-03-03 10:00:00", 60, 5)])
		second_card.set("scheduled_time_logs", [])
		second_card.insert()
		second_card.submit()

		operation_cost = frappe.db.get_value(
			"Work Order Operation", {"parent": wo.name}, "actual_operating_cost"
		)
		self.assertEqual(operation_cost, 600)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_workstation_capacity_counts_logs_of_other_employees(self):
		workstation = make_jc_review_workstation(capacity=1)
		operation = make_jc_review_operation(workstation)
		operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		fg_item = make_jc_review_item()
		first_card = get_jc_review_job_cards(
			make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1).name
		)[0]
		second_card = get_jc_review_job_cards(
			make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1).name
		)[0]

		first_card.append(
			"time_logs", jc_review_log("2031-03-03 17:20:00", 60, 10, make_jc_review_employee())
		)
		first_card.submit()

		second_card.append(
			"time_logs", jc_review_log("2031-03-03 17:50:00", 60, 10, make_jc_review_employee())
		)
		self.assertRaises(OverlapError, second_card.save)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_two_operators_on_one_card_take_one_workstation_slot(self):
		workstation = make_jc_review_workstation(capacity=2)
		operation = make_jc_review_operation(workstation)
		operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		fg_item = make_jc_review_item()
		first_card = get_jc_review_job_cards(
			make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1).name
		)[0]
		second_card = get_jc_review_job_cards(
			make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1).name
		)[0]

		first_card.append("time_logs", jc_review_log("2031-03-15 08:00:00", 60, 0, make_jc_review_employee()))
		first_card.append(
			"time_logs", jc_review_log("2031-03-15 08:00:00", 60, 10, make_jc_review_employee())
		)
		first_card.submit()

		second_card.append(
			"time_logs", jc_review_log("2031-03-15 08:00:00", 60, 10, make_jc_review_employee())
		)
		second_card.save()
		self.assertEqual(len(second_card.time_logs), 1)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_employee_cannot_log_overlapping_time_anywhere(self):
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		fg_item = make_jc_review_item()
		job_cards = []
		for _idx in range(2):
			workstation = make_jc_review_workstation(capacity=2)
			operation = make_jc_review_operation(workstation)
			operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
			wo = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
			job_cards.append(get_jc_review_job_cards(wo.name)[0])

		employee = make_jc_review_employee()
		first_card, second_card = job_cards
		first_card.append("time_logs", jc_review_log("2031-03-04 08:00:00", 60, 10, employee))
		first_card.save()

		second_card.append("time_logs", jc_review_log("2031-03-04 08:30:00", 60, 10, employee))
		self.assertRaisesRegex(OverlapError, "is already working", second_card.save)

		first_card.append("time_logs", jc_review_log("2031-03-04 08:00:00", 60, 0, employee))
		self.assertRaisesRegex(OverlapError, "is already working", first_card.save)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_employee_overlap_hides_a_job_card_the_user_cannot_read(self):
		from frappe.permissions import add_user_permission

		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		fg_item = make_jc_review_item()
		cards = []
		for _idx in range(2):
			workstation = make_jc_review_workstation()
			operation = make_jc_review_operation(workstation)
			operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
			wo = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
			cards.append(get_jc_review_job_cards(wo.name)[0])

		allowed_card, restricted_card = cards
		employee = make_jc_review_employee()
		restricted_card.append("time_logs", jc_review_log("2031-03-16 08:00:00", 60, 0, employee))
		restricted_card.save()

		user = make_jc_review_user("jc-overlap-restricted@example.com")
		add_user_permission("Work Order", allowed_card.work_order, user.name)
		with self.set_user(user.name):
			card = frappe.get_doc("Job Card", allowed_card.name)
			card.append("time_logs", jc_review_log("2031-03-16 08:30:00", 60, 0, employee))
			with self.assertRaises(OverlapError) as error:
				card.save()

		self.assertNotIn(restricted_card.name, str(error.exception))

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_employee_with_an_earlier_draft_card_can_log_on_a_shared_workstation(self):
		shared_workstation = make_jc_review_workstation(capacity=2)
		other_workstation = make_jc_review_workstation()
		shared_operation = make_jc_review_operation(shared_workstation)
		other_operation = make_jc_review_operation(other_workstation)
		employee, colleague = make_jc_review_employee(), make_jc_review_employee()

		def make_card(operation, workstation):
			wo = make_jc_review_work_order(
				make_jc_review_item(),
				[{"item_code": make_jc_review_item(), "qty": 1}],
				[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			)
			return get_jc_review_job_cards(wo.name)[0]

		earlier_card = make_card(other_operation, other_workstation)
		earlier_card.append("time_logs", jc_review_log("2031-04-01 08:00:00", 60, 0, employee))
		earlier_card.save()
		colleague_card = make_card(shared_operation, shared_workstation)
		colleague_card.append("time_logs", jc_review_log("2031-04-01 10:00:00", 60, 0, colleague))
		colleague_card.save()

		job_card = make_card(shared_operation, shared_workstation)
		job_card.append("time_logs", jc_review_log("2031-04-01 10:30:00", 60, 0, employee))
		job_card.save()

		self.assertEqual(len(job_card.time_logs), 1)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_running_job_keeps_its_workstation_busy(self):
		running_card, second_card = make_jc_review_job_cards(make_jc_review_workstation(capacity=1), 2)

		running_card.add_time_log(
			frappe._dict(
				start_time="2031-03-04 08:00:00",
				employees=[{"employee": make_jc_review_employee()}],
				status="Work In Progress",
			)
		)
		second_card.append(
			"time_logs", {"from_time": "2031-03-04 08:30:00", "employee": make_jc_review_employee()}
		)
		self.assertRaises(OverlapError, second_card.save)

		second_card.reload()
		second_card.append("time_logs", jc_review_log("2031-03-04 08:30:00", 30, 10))
		self.assertRaises(OverlapError, second_card.save)

		# a qty-only time log takes no workstation time
		second_card.reload()
		second_card.append("time_logs", {"completed_qty": 10})
		second_card.save()

		running_card.reload()
		running_card.add_time_log(
			frappe._dict(complete_time="2031-03-04 09:30:00", completed_qty=10, status="Complete")
		)
		self.assertEqual(frappe.db.get_value("Job Card", running_card.name, "total_completed_qty"), 10)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_running_job_takes_one_slot_of_its_workstation(self):
		running_card, first_card, second_card = make_jc_review_job_cards(
			make_jc_review_workstation(capacity=2), 3
		)
		running_card.add_time_log(
			frappe._dict(
				start_time="2031-03-05 08:00:00",
				employees=[{"employee": make_jc_review_employee()}],
				status="Work In Progress",
			)
		)
		first_card.append("time_logs", jc_review_log("2031-03-05 08:00:00", 60))
		first_card.save()

		second_card.append("time_logs", jc_review_log("2031-03-05 08:30:00", 60))
		self.assertRaises(OverlapError, second_card.save)

		second_card.reload()
		second_card.append("time_logs", jc_review_log("2031-03-05 09:00:00", 60))
		second_card.save()

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_two_operators_on_one_job_charge_the_workstation_once(self):
		workstation = make_jc_review_workstation(hour_rate=600, capacity=1)
		operation = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)

		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-05 08:00:00", 60, 0, make_jc_review_employee()))
		job_card.append("time_logs", jc_review_log("2031-03-05 08:00:00", 60, 10, make_jc_review_employee()))
		job_card.submit()

		self.assertEqual(job_card.total_time_in_mins, 60)
		operation_row = frappe.db.get_value(
			"Work Order Operation",
			{"parent": wo.name},
			["actual_operation_time", "actual_operating_cost"],
			as_dict=True,
		)
		self.assertEqual(
			(operation_row.actual_operation_time, operation_row.actual_operating_cost), (60, 600)
		)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_inserted_without_items_gets_them(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		raw_material = make_jc_review_item()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = reinsert_jc_review_job_card_without_items(get_jc_review_job_cards(wo.name)[0])

		job_card.reload()
		self.assertEqual(
			[(row.item_code, row.stock_uom, row.item_group) for row in job_card.items],
			[(raw_material, "Nos", "Products")],
		)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_with_materials_partly_transferred_cannot_be_submitted(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		first_item, second_item = make_jc_review_item(), make_jc_review_item()
		for item_code in (first_item, second_item):
			make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=50, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[
				{"item_code": first_item, "qty": 2, "operation": operation},
				{"item_code": second_item, "qty": 3, "operation": operation},
			],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]

		transfer = make_stock_entry_from_jc(job_card.name)
		transfer.items = [row for row in transfer.items if row.item_code == first_item]
		transfer.submit()

		job_card.reload()
		job_card.append("time_logs", jc_review_log("2031-03-07 08:00:00", 60, 10))
		self.assertRaisesRegex(frappe.ValidationError, "Materials needs to be transferred", job_card.submit)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_with_fractional_material_can_be_submitted_after_full_transfer(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		raw_material = make_jc_review_item(stock_uom="Kg")
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=1,
			bom_quantity=3,
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()

		job_card.reload()
		job_card.append("time_logs", jc_review_log("2031-03-07 08:00:00", 60, 1))
		job_card.submit()

		self.assertEqual(job_card.docstatus, 1)
		self.assertEqual(job_card.items[0].transferred_qty, 0.333)

	@change_settings("System Settings", {"float_precision": 3})
	def test_full_transfer_of_a_required_qty_with_more_decimals_than_float_precision(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		raw_material = make_jc_review_item(stock_uom="Kg")
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=2,
			bom_quantity=3,
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()  # 2/3 Kg

		job_card.reload()
		self.assertEqual(job_card.items[0].transferred_qty, 0.667)
		self.assertEqual(job_card.status, "Material Transferred")

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_split_job_cards_with_fractional_material_can_be_submitted_after_full_transfer(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation, create_job_card_based_on_batch_size=1, batch_size=1)
		raw_material = make_jc_review_item(stock_uom="Kg")
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=3,
			bom_quantity=3,
			transfer_material_against="Job Card",
		)
		job_cards = get_jc_review_job_cards(wo.name)
		self.assertEqual(len(job_cards), 3)
		for index, job_card in enumerate(job_cards):
			frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()
			job_card.reload()
			job_card.append("time_logs", jc_review_log(f"2031-03-07 0{index}:00:00", 60, 1))
			job_card.submit()

		self.assertEqual([job_card.docstatus for job_card in job_cards], [1, 1, 1])

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_last_split_job_card_transfers_the_rounding_remainder(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation, create_job_card_based_on_batch_size=1, batch_size=1)
		raw_material = make_jc_review_item(stock_uom="Kg")
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=3,
			bom_quantity=3,
			transfer_material_against="Job Card",
		)
		for index, job_card in enumerate(get_jc_review_job_cards(wo.name)):
			frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()
			job_card.reload()
			job_card.append("time_logs", jc_review_log(f"2031-03-07 0{index}:00:00", 60, 1))
			job_card.submit()

		wo.reload()
		self.assertEqual(wo.required_items[0].transferred_qty, 1)
		manufacture = frappe.get_doc(make_stock_entry_for_work_order(wo.name, "Manufacture", 3))
		manufacture.submit()
		self.assertEqual(manufacture.docstatus, 1)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_split_job_card_raised_above_operation_qty_gets_its_full_share(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation, create_job_card_based_on_batch_size=1, batch_size=5)
		raw_material = make_jc_review_item(stock_uom="Kg")

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=10,
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[1]
		job_card.for_quantity = 6
		job_card.items = []
		job_card.get_required_items()

		self.assertEqual(job_card.items[0].required_qty, 6)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_for_quantity_raised_after_transfer_keeps_transferred_items(self):
		job_card = make_jc_review_transferred_job_card()
		item_row = job_card.items[0].name
		job_card.for_quantity = 4
		job_card.save()
		frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()

		job_card.reload()
		self.assertEqual(job_card.items[0].name, item_row)
		self.assertEqual(job_card.items[0].transferred_qty, 8)
		job_card.append("time_logs", jc_review_log("2031-03-09 00:00:00", 60, 4))
		job_card.submit()

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_for_quantity_lowered_after_transfer_keeps_transferred_requirement(self):
		job_card = make_jc_review_transferred_job_card()
		job_card.for_quantity = 1
		job_card.save()
		self.assertEqual(job_card.items[0].required_qty, 4)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_for_quantity_change_drops_untransferred_rows_the_operation_does_not_need(self):
		job_card = make_jc_review_transferred_job_card()
		item_row = job_card.items[0].name
		job_card.append("items", {"item_code": make_jc_review_item(), "required_qty": 5})
		job_card.for_quantity = 4
		job_card.save()

		self.assertEqual([row.name for row in job_card.items], [item_row])

	@change_settings(
		"Manufacturing Settings", {"disable_capacity_planning": 0, "mins_between_operations": 10}
	)
	def test_pushed_back_operation_is_scheduled_for_its_whole_time(self):
		workstation = make_jc_review_workstation()
		rm_item = make_jc_review_item()

		def make_work_order(minutes_per_unit, planned_start_date):
			return make_jc_review_work_order(
				make_jc_review_item(),
				[{"item_code": rm_item, "qty": 1}],
				[
					{
						"operation": make_jc_review_operation(workstation),
						"workstation": workstation,
						"time_in_mins": minutes,
					}
					for minutes in minutes_per_unit
				],
				planned_start_date=planned_start_date,
			)

		make_work_order([6], "2031-03-03 07:20:00")
		wo = make_work_order([6, 3], "2031-03-03 08:00:00")

		self.assertEqual(
			[
				[(str(row.from_time), str(row.to_time)) for row in job_card.scheduled_time_logs]
				for job_card in get_jc_review_job_cards(wo.name)
			],
			[
				[("2031-03-03 08:30:00", "2031-03-03 09:30:00")],
				[("2031-03-03 09:40:00", "2031-03-03 10:10:00")],
			],
		)

	@change_settings(
		"Manufacturing Settings",
		{"disable_capacity_planning": 0, "mins_between_operations": 10, "allow_overtime": 0},
	)
	def test_float_noise_does_not_book_another_working_hour_slot(self):
		for time_in_mins, qty, start, expected in [
			# 60 / 29 * 29 is 60.00000000000001
			(60, 29, "2031-03-03 11:00:00", [("2031-03-03 11:00:00", "2031-03-03 12:00:00")]),
			# 256.1 - 16.1 - 240 leaves 2.8e-14 minutes
			(
				256.1,
				1,
				"2031-03-03 11:43:54",
				[
					("2031-03-03 11:43:54", "2031-03-03 12:00:00"),
					("2031-03-03 13:00:00", "2031-03-03 17:00:00"),
				],
			),
		]:
			workstation = frappe.get_doc("Workstation", make_jc_review_workstation())
			workstation.append("working_hours", {"start_time": "08:00:00", "end_time": "12:00:00"})
			workstation.append("working_hours", {"start_time": "13:00:00", "end_time": "17:00:00"})
			workstation.save()
			operation = {
				"operation": make_jc_review_operation(workstation.name),
				"workstation": workstation.name,
				"time_in_mins": time_in_mins,
				"fixed_time": 1,
			}
			wo = make_jc_review_work_order(
				make_jc_review_item(),
				[{"item_code": make_jc_review_item(), "qty": 1}],
				[operation],
				qty=qty,
				planned_start_date=start,
			)

			job_card = get_jc_review_job_cards(wo.name)[0]
			self.assertEqual(
				[(str(row.from_time), str(row.to_time)) for row in job_card.scheduled_time_logs], expected
			)

	@change_settings(
		"Manufacturing Settings",
		{"disable_capacity_planning": 1, "overproduction_percentage_for_work_order": 100},
	)
	def test_split_job_cards_keep_rounded_shares_on_recalculation_and_submit(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation, create_job_card_based_on_batch_size=1, batch_size=1)
		raw_material = make_jc_review_item(stock_uom="Kg")
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 2, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			qty=3,
			bom_quantity=3,
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[1]
		for for_quantity in (2, 1):
			job_card.for_quantity = for_quantity
			job_card.items = []
			job_card.get_required_items()
			job_card.save()

		job_cards = get_jc_review_job_cards(wo.name)
		self.assertEqual(flt(sum(job_card.items[0].required_qty for job_card in job_cards), 3), 2)
		for index, job_card in enumerate(job_cards):
			frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()
			job_card.reload()
			job_card.append("time_logs", jc_review_log(f"2031-03-08 0{index}:00:00", 60, 1))
			job_card.submit()

		self.assertEqual([job_card.docstatus for job_card in job_cards], [1, 1, 1])

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_earlier_operation_cannot_be_undone_after_the_next_one(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[
				{"operation": cutting, "workstation": workstation, "time_in_mins": 60},
				{"operation": welding, "workstation": workstation, "time_in_mins": 60},
			],
			skip_transfer=1,
		)

		first_card, second_card = get_jc_review_job_cards(wo.name)
		first_card.append("time_logs", jc_review_log("2031-03-08 08:00:00", 60, 10))
		first_card.submit()
		second_card.append("time_logs", jc_review_log("2031-03-08 10:00:00", 60, 10))
		second_card.submit()

		self.assertRaises(OperationSequenceError, first_card.cancel)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_earlier_operation_after_manufacture_asks_to_cancel_the_manufacture_entry(self):
		workstation = make_jc_review_workstation()
		cutting = make_jc_review_operation(workstation)
		welding = make_jc_review_operation(workstation)
		raw_material = make_jc_review_item()
		make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": raw_material, "qty": 1}],
			[
				{"operation": cutting, "workstation": workstation, "time_in_mins": 60},
				{"operation": welding, "workstation": workstation, "time_in_mins": 60},
			],
			qty=1,
			skip_transfer=1,
		)

		first_card, second_card = get_jc_review_job_cards(wo.name)
		first_card.append("time_logs", jc_review_log("2031-03-09 08:00:00", 60, 1))
		first_card.submit()
		second_card.append("time_logs", jc_review_log("2031-03-09 10:00:00", 60, 1))
		second_card.submit()
		frappe.get_doc(make_stock_entry_for_work_order(wo.name, "Manufacture", 1)).submit()

		self.assertRaises(JobCardCancelError, first_card.cancel)
		self.assertRaises(JobCardCancelError, second_card.cancel)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_job_card_lookups_follow_work_order_user_permissions(self):
		from frappe.permissions import add_user_permission

		from erpnext.manufacturing.doctype.job_card.job_card import get_job_details, get_operation_details

		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rows = [{"item_code": make_jc_review_item(), "qty": 1}]
		operations = [{"operation": operation, "workstation": workstation, "time_in_mins": 60}]
		fg_item = make_jc_review_item()
		allowed = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
		restricted = make_jc_review_work_order(fg_item, rows, operations, skip_transfer=1)
		restricted_card = get_jc_review_job_cards(restricted.name)[0]
		restricted_card.append("time_logs", jc_review_log("2031-03-10 08:00:00", 60, 0))
		restricted_card.save()

		user = make_jc_review_user("jc-lookup-restricted@example.com")
		add_user_permission("Work Order", allowed.name, user.name)

		with self.set_user(user.name):
			self.assertEqual(
				get_job_details("2031-03-10", "2031-03-11", frappe.as_json({"work_order": restricted.name})),
				[],
			)
			self.assertRaises(frappe.PermissionError, get_operation_details, restricted.name, operation)
			self.assertEqual(len(get_operation_details(allowed.name, operation)), 1)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_second_material_transfer_maps_only_pending_rows(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		first_item, second_item = make_jc_review_item(), make_jc_review_item()
		for item_code in (first_item, second_item):
			make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=50, basic_rate=100)

		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[
				{"item_code": first_item, "qty": 2, "operation": operation},
				{"item_code": second_item, "qty": 3, "operation": operation},
			],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]

		transfer = make_stock_entry_from_jc(job_card.name)
		transfer.items = [row for row in transfer.items if row.item_code == first_item]
		transfer.submit()

		next_transfer = make_stock_entry_from_jc(job_card.name)
		self.assertEqual([(row.item_code, row.qty) for row in next_transfer.items], [(second_item, 30)])

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_corrective_job_card_after_process_loss(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rework = make_jc_review_operation(workstation)
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			skip_transfer=1,
		)
		job_card = get_jc_review_job_cards(wo.name)[0]
		job_card.append("time_logs", jc_review_log("2031-03-12 08:00:00", 60, 8))
		job_card.save()
		job_card.submit()
		self.assertEqual(job_card.process_loss_qty, 2)

		corrective = make_corrective_job_card(job_card.name, operation=rework, for_operation=operation)
		corrective.insert()
		self.assertEqual(corrective.process_loss_qty, 0)

	@change_settings("Manufacturing Settings", {"disable_capacity_planning": 1})
	def test_material_request_updates_job_card_requested_qty(self):
		workstation = make_jc_review_workstation()
		operation = make_jc_review_operation(workstation)
		rm_item = make_jc_review_item()
		wo = make_jc_review_work_order(
			make_jc_review_item(),
			[{"item_code": rm_item, "qty": 2, "operation": operation}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
			transfer_material_against="Job Card",
		)
		job_card = get_jc_review_job_cards(wo.name)[0]

		material_request = make_material_request(job_card.name)
		material_request.schedule_date = today()
		material_request.submit()
		self.assertEqual(frappe.db.get_value("Job Card", job_card.name, "requested_qty"), 10)

		material_request.cancel()
		self.assertEqual(frappe.db.get_value("Job Card", job_card.name, "requested_qty"), 0)

	@change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_scrap_items_with_process_loss(self):
		stock_entry = self.make_job_card_scrap_entry(completed_qty=8)
		self.assertEqual(stock_entry.process_loss_qty, 2)
		self.assertEqual([row.qty for row in stock_entry.items if row.item_code == "JC Loss Scrap"], [3])

	@change_settings("Manufacturing Settings", {"backflush_raw_materials_based_on": "BOM"})
	def test_job_card_scrap_items_with_bom_process_loss(self):
		stock_entry = self.make_job_card_scrap_entry(completed_qty=10, process_loss_percentage=20)
		self.assertEqual(stock_entry.process_loss_qty, 2)
		self.assertEqual([row.qty for row in stock_entry.items if row.item_code == "JC Loss Scrap"], [3])

	def make_job_card_scrap_entry(self, completed_qty, process_loss_percentage=0):
		"""Manufacture entry for 10 after a Job Card records 3 scrap."""
		from erpnext.manufacturing.doctype.operation.test_operation import make_operation
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "Stores - _TC"
		rm = make_item("JC Loss Scrap RM", {"is_stock_item": 1, "valuation_rate": 100}).name
		fg = make_item("JC Loss Scrap FG", {"is_stock_item": 1}).name
		scrap = make_item("JC Loss Scrap", {"is_stock_item": 1, "valuation_rate": 5}).name
		operation = {"operation": "JC Loss Scrap Op", "workstation": "JC Loss Scrap WS", "time_in_mins": 60}
		make_workstation(operation)
		make_operation(operation)

		bom = frappe.new_doc(
			"BOM",
			company="_Test Company",
			item=fg,
			quantity=10,
			with_operations=1,
			process_loss_percentage=process_loss_percentage,
		)
		bom.append("items", {"item_code": rm, "qty": 10})
		bom.append("operations", operation)
		bom.insert()
		bom.submit()

		make_stock_entry(item_code=rm, target=warehouse, qty=10, basic_rate=100)
		work_order = make_wo_order_test_record(
			item=fg, qty=10, bom_no=bom.name, skip_transfer=1, source_warehouse=warehouse
		)
		job_card = frappe.get_last_doc("Job Card", {"work_order": work_order.name})
		job_card.append("scrap_items", {"item_code": scrap, "stock_qty": 3})
		job_card.append(
			"time_logs",
			{
				"from_time": "2024-03-01 08:00:00",
				"to_time": "2024-03-01 09:00:00",
				"completed_qty": completed_qty,
			},
		)
		job_card.save()
		job_card.submit()

		return frappe.get_doc(make_stock_entry_for_work_order(work_order.name, "Manufacture", 10))


def create_bom_with_multiple_operations():
	"Create a BOM with multiple operations and Material Transfer against Job Card"
	from erpnext.manufacturing.doctype.operation.test_operation import make_operation

	test_record = frappe.get_test_records("BOM")[2]
	bom_doc = frappe.get_doc(test_record)

	row = {
		"operation": "Test Operation A",
		"workstation": "_Test Workstation A",
		"hour_rate_rent": 300,
		"time_in_mins": 60,
	}
	make_workstation(row)
	make_operation(row)

	bom_doc.append(
		"operations",
		{
			"operation": "Test Operation A",
			"description": "Test Operation A",
			"workstation": "_Test Workstation A",
			"hour_rate": 300,
			"time_in_mins": 60,
			"operating_cost": 100,
		},
	)

	bom_doc.transfer_material_against = "Job Card"
	bom_doc.save()
	bom_doc.submit()

	return bom_doc


def make_wo_with_transfer_against_jc():
	"Create a WO with multiple operations and Material Transfer against Job Card"

	work_order = make_wo_order_test_record(
		item="_Test FG Item 2",
		qty=4,
		transfer_material_against="Job Card",
		source_warehouse="Stores - _TC",
		do_not_submit=True,
	)
	work_order.required_items[0].operation = "Test Operation A"
	work_order.required_items[1].operation = "_Test Operation 1"
	work_order.submit()

	return work_order


def make_bom_for_jc_tests():
	test_records = frappe.get_test_records("BOM")
	bom = frappe.copy_doc(test_records[2])
	bom.set_rate_of_sub_assembly_item_based_on_bom = 0
	bom.rm_cost_as_per = "Valuation Rate"
	bom.items[0].uom = "_Test UOM 1"
	bom.items[0].conversion_factor = 5
	bom.insert()


def make_jc_review_transferred_job_card():
	"""Job Card for 2 of a 4 qty Work Order, with its 4 Kg of raw material transferred."""
	workstation = make_jc_review_workstation()
	operation = make_jc_review_operation(workstation)
	raw_material = make_jc_review_item(stock_uom="Kg")
	make_stock_entry(item_code=raw_material, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

	wo = make_jc_review_work_order(
		make_jc_review_item(),
		[{"item_code": raw_material, "qty": 2, "operation": operation}],
		[{"operation": operation, "workstation": workstation, "time_in_mins": 60}],
		qty=4,
		transfer_material_against="Job Card",
	)
	job_card = get_jc_review_job_cards(wo.name)[0]
	job_card.for_quantity = 2
	job_card.save()
	frappe.get_doc(make_stock_entry_from_jc(job_card.name)).submit()
	job_card.reload()
	return job_card


def make_jc_review_item(**properties):
	from erpnext.stock.doctype.item.test_item import make_item

	return make_item(properties={"is_stock_item": 1, "valuation_rate": 100, **properties}).name


def make_jc_review_workstation(hour_rate=600, capacity=1):
	workstation = make_workstation(
		workstation_name=f"_Test JC Review Workstation {frappe.generate_hash(length=6)}",
		hour_rate_rent=hour_rate,
	).name
	frappe.db.set_value("Workstation", workstation, "production_capacity", capacity)
	return workstation


def make_jc_review_operation(workstation, **values):
	from erpnext.manufacturing.doctype.operation.test_operation import make_operation

	operation = make_operation(
		operation=f"_Test JC Review Operation {frappe.generate_hash(length=6)}", workstation=workstation
	)
	if values:
		operation.update(values)
		operation.save()
	return operation.name


def make_jc_review_work_order(fg_item, rows, operations, qty=10, bom_quantity=1, **kwargs):
	bom = frappe.get_doc(
		{
			"doctype": "BOM",
			"item": fg_item,
			"company": "_Test Company",
			"currency": "INR",
			"quantity": bom_quantity,
			"rm_cost_as_per": "Valuation Rate",
			"with_operations": 1,
			"items": rows,
			"operations": operations,
		}
	)
	bom.insert()
	bom.submit()

	wo = frappe.get_doc(
		{
			"doctype": "Work Order",
			"production_item": fg_item,
			"bom_no": bom.name,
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
	wo.submit()
	return wo


def make_jc_review_type_workstations(count):
	from erpnext.manufacturing.doctype.workstation_type.test_workstation_type import (
		create_workstation_type,
	)

	workstation_type = create_workstation_type(
		workstation_type=f"_Test JC Review Type {random_string(6)}"
	).name
	workstations = [
		make_workstation(
			workstation_name=f"_Test JC Review Workstation {random_string(6)}",
			workstation_type=workstation_type,
		).name
		for _ in range(count)
	]
	return workstation_type, workstations


def make_jc_review_scheduled_job_card(planned_start, time_in_mins, workstation=None, workstation_type=None):
	operation = {
		"operation": make_jc_review_operation(workstation),
		"workstation": workstation,
		"workstation_type": workstation_type,
		"time_in_mins": time_in_mins,
	}
	wo = make_jc_review_work_order(
		make_jc_review_item(),
		[{"item_code": make_jc_review_item(), "qty": 1}],
		[operation],
		planned_start_date=planned_start,
	)
	return get_jc_review_job_cards(wo.name)[0]


def make_jc_review_corrective_job_card_on_new_workstation():
	"""Return a Work Order and an unsaved corrective card moved from a 600 to a 1,500 per hour workstation."""
	workstation = make_jc_review_workstation(hour_rate=600)
	rework_workstation = make_jc_review_workstation(hour_rate=1500)
	operation = make_jc_review_operation(workstation)
	rework = make_jc_review_operation(rework_workstation, is_corrective_operation=1)
	wo = make_jc_review_work_order(
		make_jc_review_item(),
		[{"item_code": make_jc_review_item(), "qty": 1}],
		[{"operation": operation, "workstation": workstation, "time_in_mins": 6}],
		skip_transfer=1,
	)
	job_card = get_jc_review_job_cards(wo.name)[0]
	job_card.append("time_logs", jc_review_log("2031-03-06 08:00:00", 60, 10))
	job_card.submit()

	corrective_job_card = make_corrective_job_card(job_card.name, operation=rework, for_operation=operation)
	corrective_job_card.workstation = rework_workstation
	corrective_job_card.append("time_logs", jc_review_log("2031-03-06 10:00:00", 60, 10))
	return wo, corrective_job_card


def get_jc_review_job_cards(work_order):
	return [
		frappe.get_doc("Job Card", name)
		for name in frappe.get_all(
			"Job Card", filters={"work_order": work_order}, order_by="sequence_id, creation", pluck="name"
		)
	]


def reinsert_jc_review_job_card_without_items(job_card):
	"""Delete a mapped card and insert it again with only the fields an API caller sends."""
	frappe.delete_doc("Job Card", job_card.name)
	fields = (
		"work_order",
		"operation",
		"operation_id",
		"workstation",
		"for_quantity",
		"company",
		"wip_warehouse",
	)
	return frappe.get_doc(
		{"doctype": "Job Card", **{field: job_card.get(field) for field in fields}}
	).insert()


def make_jc_review_job_cards(workstation, count):
	operation = make_jc_review_operation(workstation)
	return [
		get_jc_review_job_cards(
			make_jc_review_work_order(
				make_jc_review_item(),
				[{"item_code": make_jc_review_item(), "qty": 1}],
				[{"operation": operation, "workstation": workstation, "time_in_mins": 6}],
				skip_transfer=1,
			).name
		)[0]
		for _ in range(count)
	]


def jc_review_log(from_time, minutes, completed_qty=0, employee=None, **values):
	return {
		"from_time": from_time,
		"to_time": add_to_date(from_time, minutes=minutes),
		"time_in_mins": minutes,
		"completed_qty": completed_qty,
		"employee": employee,
		**values,
	}


def make_jc_review_user(email):
	user = frappe.new_doc("User")
	user.update({"email": email, "first_name": email.split("@")[0], "send_welcome_email": 0})
	user.append("roles", {"role": "Manufacturing User"})
	return user.insert()


def make_jc_review_employee():
	from erpnext.setup.doctype.employee.test_employee import make_employee

	return make_employee(f"jc-review-{frappe.generate_hash(length=8)}@example.com", company="_Test Company")
