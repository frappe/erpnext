# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt
import unittest
from collections import defaultdict

import frappe

from erpnext.tests.utils import ERPNextTestSuite


class TestStockEntryType(ERPNextTestSuite):
	def test_stock_entry_type_non_standard(self):
		stock_entry_type = "Test Manufacturing"

		doc = frappe.get_doc(
			{
				"doctype": "Stock Entry Type",
				"__newname": stock_entry_type,
				"purpose": "Manufacture",
				"is_standard": 1,
			}
		)

		self.assertRaises(frappe.ValidationError, doc.insert)

	def test_stock_entry_type_is_standard(self):
		for stock_entry_type in [
			"Material Issue",
			"Material Receipt",
			"Material Transfer",
			"Material Transfer for Manufacture",
			"Material Consumption for Manufacture",
			"Manufacture",
			"Repack",
			"Send to Subcontractor",
		]:
			self.assertTrue(frappe.db.get_value("Stock Entry Type", stock_entry_type, "is_standard"))

	def test_add_to_transit_not_allowed_on_standard_type(self):
		doc = frappe.get_doc("Stock Entry Type", "Material Transfer")
		doc.add_to_transit = 1
		self.assertRaises(frappe.ValidationError, doc.save)

	def test_patch_clears_add_to_transit_only_on_standard_types(self):
		from erpnext.patches.v16_0.disable_add_to_transit_on_standard_stock_entry_types import execute

		standard_types = ["Material Transfer", "Material Issue"]
		for name in standard_types:
			frappe.db.set_value("Stock Entry Type", name, "add_to_transit", 1)

		custom_type = "_Test Custom Transit Type"
		if not frappe.db.exists("Stock Entry Type", custom_type):
			frappe.get_doc(
				{"doctype": "Stock Entry Type", "__newname": custom_type, "purpose": "Material Transfer"}
			).insert()
		frappe.db.set_value("Stock Entry Type", custom_type, "add_to_transit", 1)

		execute()
		execute()

		for name in standard_types:
			self.assertEqual(frappe.db.get_value("Stock Entry Type", name, "add_to_transit"), 0)
		self.assertEqual(frappe.db.get_value("Stock Entry Type", custom_type, "add_to_transit"), 1)

	def test_standard_type_cannot_be_deleted(self):
		self.assertRaises(frappe.ValidationError, frappe.delete_doc, "Stock Entry Type", "Disassemble")
		self.assertTrue(frappe.db.exists("Stock Entry Type", "Disassemble"))

	def _test_transferred_rm_partial_and_final(
		self,
		rm_code,
		fg_code,
		rm_props,
		receipt_qtys,
		first_qty,
		fields,
		hour,
	):
		with (
			self.change_settings("Stock Settings", {"enable_serial_and_batch_no_for_item": 1}),
			self.change_settings(
				"Manufacturing Settings",
				{
					"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
					"enable_operations_and_job_cards": 1,
					"material_consumption": 0,
				},
			),
		):
			job_card, transfer = _setup_job_card_with_transferred_rm(
				rm_code,
				fg_code,
				rm_props,
				receipt_qtys=receipt_qtys,
			)
			_complete_job_card(job_card, sum(receipt_qtys), hour)

			transferred = _get_bundle_entries(transfer.items[0].serial_and_batch_bundle, fields)

			first = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
			first.fg_completed_qty = first_qty
			first_fg = next(row for row in first.items if row.is_finished_item)
			first_fg.qty = first_fg.transfer_qty = first_qty
			first_rm = next(row for row in first.items if row.item_code == rm_code)
			first_rm.qty = first_rm.transfer_qty = first_qty
			bundle = frappe.get_doc("Serial and Batch Bundle", first_rm.serial_and_batch_bundle)
			bundle.entries = bundle.entries[:1]
			bundle.save()
			first.save()
			first.submit()

			job_card.reload()
			second = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item(auto_submit=True))

			for entry in (first, second):
				self.assertEqual(entry.docstatus, 1)
				self.assertEqual(entry.purpose, "Manufacture")

			first_rm = next(row for row in first.items if row.item_code == rm_code)
			second_rm = next(row for row in second.items if row.item_code == rm_code)
			picked = _get_bundle_entries(first_rm.serial_and_batch_bundle, fields) + _get_bundle_entries(
				second_rm.serial_and_batch_bundle, fields
			)
			if "batch_no" in fields:
				self.assertEqual(_get_batch_totals(picked), _get_batch_totals(transferred))
			else:
				self.assertEqual(picked, transferred)

	def test_job_card_record_output_picks_transferred_serial_nos(self):
		self._test_transferred_rm_partial_and_final(
			"_Test JC Transferred SN RM",
			"_Test JC Transferred SN FG",
			{"has_serial_no": 1, "serial_no_series": "TJCSN-.####"},
			receipt_qtys=[2],
			first_qty=1,
			fields=["serial_no"],
			hour=8,
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_serial_and_batch_no_for_item": 1})
	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"enable_operations_and_job_cards": 1})
	def test_job_card_counts_same_time_transfers(self):
		from erpnext.manufacturing.doctype.job_card.job_card import make_stock_entry as make_transfer_entry
		from erpnext.stock.doctype.stock_entry_type.stock_entry_type import ManufactureEntry

		rm_code = "_Test JC Transfer Order SN RM"
		job_card = _make_job_card_with_raw_materials(
			rm_code,
			"_Test JC Transfer Order SN FG",
			{"has_serial_no": 1, "serial_no_series": "TJCO-.####"},
			receipt_qtys=[2],
		)
		posting_datetime = frappe.utils.now_datetime()
		drafts = []
		for _ in range(2):
			transfer = make_transfer_entry(job_card.name)
			transfer.set_posting_time = 1
			transfer.posting_date = posting_datetime.date()
			transfer.posting_time = posting_datetime.time()
			transfer.fg_completed_qty = 1
			transfer.items[0].qty = 1
			drafts.append(transfer.insert())

		serial_nos = []
		for transfer in reversed(drafts):
			transfer.submit().reload()
			entry = _get_bundle_entries(transfer.items[0].serial_and_batch_bundle, ["serial_no"])[0]
			serial_nos.append(entry.serial_no)

		self.assertEqual(drafts[0].posting_date, drafts[1].posting_date)
		self.assertEqual(drafts[0].posting_time, drafts[1].posting_time)
		manufacture = ManufactureEntry({"job_card": job_card.name})
		available = manufacture.get_transferred_serial_batches()
		self.assertEqual(
			dict(available[(rm_code, job_card.wip_warehouse)].serial_nos), dict.fromkeys(serial_nos, 1)
		)

	def test_transferred_batch_picking_ignores_float_residue(self):
		from erpnext.stock.doctype.stock_entry_type.stock_entry_type import ManufactureEntry

		batches = defaultdict(float)
		for qty in (0.4, -0.1, -0.3):
			batches["A"] += qty
		batches.update({"B": 0.1, "C": 0.3, "D": 1})
		available = {("RM", "WIP"): frappe._dict(batches=batches, serial_nos={})}
		item = frappe._dict(item_code="RM", from_warehouse="WIP", qty=0.4)

		_serial_nos, picked = ManufactureEntry({}).parse_available_serial_batches(item, available)
		self.assertEqual(picked, {"B": 0.1, "C": 0.3})

	def test_job_card_record_output_picks_transferred_batches(self):
		self._test_transferred_rm_partial_and_final(
			"_Test JC Transferred Batch RM",
			"_Test JC Transferred Batch FG",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TJCB-.####"},
			receipt_qtys=[2, 1],
			first_qty=2,
			fields=["batch_no", "qty"],
			hour=10,
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_serial_and_batch_no_for_item": 1})
	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
			"enable_operations_and_job_cards": 1,
			"material_consumption": 0,
		},
	)
	def test_job_card_record_output_picks_replacement_batch_after_return(self):
		from erpnext.manufacturing.doctype.job_card.job_card import (
			make_stock_entry as make_transfer_entry,
		)
		from erpnext.manufacturing.doctype.job_card.job_card import (
			make_stock_return_entry,
		)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.serial_batch_bundle import get_batch_nos

		rm_code = "_Test JC Returned Batch RM"
		job_card, transfer = _setup_job_card_with_transferred_rm(
			rm_code,
			"_Test JC Returned Batch FG",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TJCRB-.####"},
			receipt_qtys=[1],
		)
		original_batch = next(iter(get_batch_nos(transfer.items[0].serial_and_batch_bundle)))
		make_stock_return_entry(job_card.name).submit()

		receipt = make_stock_entry(item_code=rm_code, target="Stores - _TC", qty=1, basic_rate=100)
		replacement_batch = next(iter(get_batch_nos(receipt.items[0].serial_and_batch_bundle)))
		self.assertNotEqual(replacement_batch, original_batch)
		replacement = make_transfer_entry(job_card.name)
		replacement.items[0].use_serial_batch_fields = 1
		replacement.items[0].batch_no = replacement_batch
		replacement.submit()

		_complete_job_card(job_card, 1, hour=14)
		output = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item(auto_submit=True))
		raw_material = next(row for row in output.items if row.item_code == rm_code)
		picked = _get_bundle_entries(raw_material.serial_and_batch_bundle, ["batch_no", "qty"])
		self.assertEqual(_get_batch_totals(picked), {replacement_batch: -1})

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_serial_and_batch_no_for_item": 1})
	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{
			"backflush_raw_materials_based_on": "Material Transferred for Manufacture",
			"enable_operations_and_job_cards": 1,
			"material_consumption": 1,
		},
	)
	def test_job_card_material_consumption_picks_remaining_serial_nos(self):
		from erpnext.stock.doctype.stock_entry_type.stock_entry_type import ManufactureEntry

		rm_code = "_Test JC Carried SN RM"
		job_card, transfer = _setup_job_card_with_transferred_rm(
			rm_code,
			"_Test JC Carried SN FG",
			{"has_serial_no": 1, "serial_no_series": "TJCMC-.####"},
			receipt_qtys=[2],
		)
		transferred = _get_bundle_entries(transfer.items[0].serial_and_batch_bundle, ["serial_no"])

		consumption = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Material Consumption for Manufacture",
				"company": job_card.company,
				"work_order": job_card.work_order,
				"job_card": job_card.name,
				"from_bom": 1,
				"bom_no": job_card.semi_fg_bom or job_card.bom_no,
				"items": [
					{
						"item_code": rm_code,
						"s_warehouse": job_card.wip_warehouse,
						"qty": 1,
						"job_card_item": job_card.items[0].name,
						"use_serial_batch_fields": 1,
						"serial_no": transferred[0].serial_no,
					}
				],
			}
		)
		consumption.set_stock_entry_type()
		consumption.insert()
		consumption.submit()

		manufacture = ManufactureEntry({"job_card": job_card.name})
		available = manufacture.get_transferred_serial_batches()
		serial_nos, _batches = manufacture.parse_available_serial_batches(
			frappe._dict(item_code=rm_code, from_warehouse=job_card.wip_warehouse, qty=1),
			available,
		)
		self.assertEqual(serial_nos, [transferred[1].serial_no])


def _get_bundle_entries(bundle, fields):
	return frappe.get_all(
		"Serial and Batch Entry",
		filters={"parent": bundle},
		fields=fields,
		order_by="idx",
	)


def _get_batch_totals(entries):
	totals = defaultdict(float)
	for entry in entries:
		totals[entry.batch_no] += entry.qty
	return totals


def _setup_job_card_with_transferred_rm(rm_code, fg_code, rm_props, receipt_qtys):
	from erpnext.manufacturing.doctype.job_card.job_card import make_stock_entry as make_transfer_entry

	job_card = _make_job_card_with_raw_materials(rm_code, fg_code, rm_props, receipt_qtys)
	transfer = make_transfer_entry(job_card.name).insert().submit()
	return job_card, transfer


def _make_job_card_with_raw_materials(rm_code, fg_code, rm_props, receipt_qtys):
	from erpnext.manufacturing.doctype.routing.test_routing import setup_operations
	from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
	from erpnext.stock.doctype.item.test_item import make_item
	from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

	op1 = {"operation": "_Test Transferred SB Op", "workstation": "_Test Workstation Without Costs"}
	setup_operations([op1])
	make_item(rm_code, {"is_stock_item": 1, **rm_props})
	make_item(fg_code, {"is_stock_item": 1})

	total_qty = sum(receipt_qtys)
	for qty in receipt_qtys:
		make_stock_entry(item_code=rm_code, target="Stores - _TC", qty=qty, basic_rate=100)

	bom = frappe.get_doc(
		{
			"doctype": "BOM",
			"item": fg_code,
			"company": "_Test Company",
			"currency": "INR",
			"quantity": 1,
			"with_operations": 1,
			"track_semi_finished_goods": 1,
			"items": [{"item_code": rm_code, "qty": 1, "rate": 100, "operation_row_id": 1}],
			"operations": [
				{
					**op1,
					"time_in_mins": 60,
					"sequence_id": 1,
					"finished_good": fg_code,
					"finished_good_qty": 1,
					"is_final_finished_good": 1,
				}
			],
		}
	).insert()
	bom.submit()

	work_order = make_wo_order_test_record(
		production_item=fg_code,
		bom_no=bom.name,
		qty=total_qty,
		company="_Test Company",
		skip_transfer=0,
		transfer_material_against="Job Card",
		source_warehouse="Stores - _TC",
		wip_warehouse="_Test Warehouse - _TC",
		fg_warehouse="_Test Warehouse 1 - _TC",
	)

	return frappe.get_doc(
		"Job Card",
		{"work_order": work_order.name, "operation_id": work_order.operations[0].name},
	)


def _complete_job_card(job_card, qty, hour):
	job_card.reload()
	job_card.append(
		"time_logs",
		{
			"from_time": f"{frappe.utils.today()} {hour:02d}:00:00",
			"to_time": f"{frappe.utils.today()} {hour + 1:02d}:00:00",
			"completed_qty": qty,
		},
	)
	job_card.submit()
	job_card.reload()
