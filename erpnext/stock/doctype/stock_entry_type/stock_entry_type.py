# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


from collections import defaultdict

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict
from erpnext.stock.serial_batch_bundle import SerialBatchCreation
from erpnext.stock.utils import get_combine_datetime


class StockEntryType(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		add_to_transit: DF.Check
		is_standard: DF.Check
		purpose: DF.Literal[
			"Material Issue",
			"Material Receipt",
			"Material Transfer",
			"Material Transfer for Manufacture",
			"Material Consumption for Manufacture",
			"Manufacture",
			"Repack",
			"Send to Subcontractor",
			"Disassemble",
			"Receive from Customer",
			"Return Raw Material to Customer",
			"Subcontracting Delivery",
			"Subcontracting Return",
		]
	# end: auto-generated types

	def validate(self):
		self.validate_standard_type()
		self.validate_add_to_transit()
		if self.add_to_transit and self.purpose != "Material Transfer":
			self.add_to_transit = 0

	def on_trash(self):
		if self.is_standard:
			frappe.throw(_("Standard Stock Entry Type {0} cannot be deleted").format(frappe.bold(self.name)))

	def validate_add_to_transit(self):
		if self.is_standard and self.add_to_transit:
			frappe.throw(
				_(
					"Add to Transit cannot be enabled on the standard Stock Entry Type {0}. Create a separate Stock Entry Type for transit transfers."
				).format(frappe.bold(self.name))
			)

	def validate_standard_type(self):
		if self.is_standard and self.name not in [
			"Material Issue",
			"Material Receipt",
			"Material Transfer",
			"Material Transfer for Manufacture",
			"Material Consumption for Manufacture",
			"Manufacture",
			"Repack",
			"Send to Subcontractor",
			"Disassemble",
			"Receive from Customer",
			"Return Raw Material to Customer",
			"Subcontracting Delivery",
			"Subcontracting Return",
		]:
			frappe.throw(f"Stock Entry Type {self.name} cannot be set as standard")


class ManufactureEntry:
	def __init__(self, kwargs) -> None:
		for key, value in kwargs.items():
			setattr(self, key, value)

	def make_stock_entry(self):
		self.stock_entry = frappe.new_doc("Stock Entry")
		self.stock_entry.purpose = self.purpose
		self.stock_entry.company = self.company

		if self.bom_no:
			self.stock_entry.from_bom = 1
			self.stock_entry.bom_no = self.bom_no
			self.stock_entry.use_multi_level_bom = 1

		self.stock_entry.fg_completed_qty = self.for_quantity
		self.stock_entry.process_loss_qty = self.process_loss_qty
		self.stock_entry.project = self.project
		self.stock_entry.job_card = self.job_card
		self.stock_entry.set_stock_entry_type()
		self.stock_entry.work_order = self.work_order

		self.prepare_source_warehouse()
		self.add_raw_materials()
		self.add_finished_good()

	def prepare_source_warehouse(self):
		self.source_wh = {}
		if self.skip_material_transfer:
			if not self.backflush_from_wip_warehouse:
				self.source_wh = frappe._dict(
					frappe.get_all(
						"Job Card Item",
						filters={"parent": self.job_card},
						fields=["item_code", "source_warehouse"],
						as_list=1,
					)
				)

	def add_raw_materials(self):
		from erpnext.stock.doctype.stock_entry.stock_entry import set_previous_operation_serial_batch

		if self.job_card:
			item_dict = {}
			if not item_dict:
				item_dict = self.get_items_from_job_card()

			backflush_based_on = frappe.db.get_single_value(
				"Manufacturing Settings", "backflush_raw_materials_based_on"
			)

			if self.bom_no:
				if based_on := frappe.get_cached_value("BOM", self.bom_no, "backflush_based_on"):
					backflush_based_on = based_on

			available_serial_batches = frappe._dict({})
			if backflush_based_on != "BOM":
				available_serial_batches = self.get_transferred_serial_batches()

			production_share = self.get_production_share()
			items_to_remove = []
			for item_code, _dict in item_dict.items():
				_dict.from_warehouse = self.source_wh.get(item_code) or self.wip_warehouse
				_dict.to_warehouse = ""

				if backflush_based_on != "BOM" and not self.skip_material_transfer:
					calculated_qty = flt(_dict.transferred_qty) - flt(_dict.consumed_qty)
					if calculated_qty < 0:
						frappe.throw(
							_("Consumed quantity of item {0} exceeds transferred quantity.").format(item_code)
						)

					_dict.qty = calculated_qty
					self.update_available_serial_batches(_dict, available_serial_batches)
				else:
					remaining_qty = max(flt(_dict.qty) - flt(_dict.consumed_qty), 0)
					_dict.qty = min(flt(_dict.qty) * production_share, remaining_qty)
					if not _dict.qty:
						items_to_remove.append(item_code)
						continue

					if self.skip_material_transfer:
						set_previous_operation_serial_batch(self.stock_entry, _dict)

			for item_code in items_to_remove:
				item_dict.pop(item_code)

			self.stock_entry.add_to_stock_entry_detail(item_dict)

	def get_production_share(self):
		"""Fraction of the job card's for_quantity this entry accounts for; raw materials are
		generated proportionally so several partial entries never consume more than required.
		The job card's required qty covers its pending qty too, so the pending qty stays in the base."""
		for_quantity = flt(frappe.db.get_value("Job Card", self.job_card, "for_quantity"))
		if not for_quantity:
			return 1

		return min(flt(self.for_quantity) / for_quantity, 1)

	def parse_available_serial_batches(self, item_dict, available_serial_batches):
		key = (item_dict.item_code, item_dict.s_warehouse)
		if key not in available_serial_batches:
			return [], {}

		_avl_dict = available_serial_batches[key]

		qty = item_dict.qty
		serial_nos = []
		batches = frappe._dict()

		if _avl_dict.serial_nos:
			serial_nos = _avl_dict.serial_nos[: cint(qty)]
			qty -= len(serial_nos)
			for sn in serial_nos:
				_avl_dict.serial_nos.remove(sn)

		elif _avl_dict.batches:
			batches = frappe._dict()
			for batch_no, batch_qty in _avl_dict.batches.items():
				if qty <= 0:
					break
				if batch_qty <= 0:
					continue
				if batch_qty <= qty:
					batches[batch_no] = batch_qty
					qty -= batch_qty
				else:
					batches[batch_no] = qty
					qty = 0

			for _used_batch_no in batches:
				_avl_dict.batches[_used_batch_no] -= batches[_used_batch_no]
				if _avl_dict.batches[_used_batch_no] <= 0:
					del _avl_dict.batches[_used_batch_no]

		return serial_nos, batches

	def update_available_serial_batches(self, item_dict, available_serial_batches):
		serial_nos, batches = self.parse_available_serial_batches(item_dict, available_serial_batches)
		if serial_nos or batches:
			sabb = SerialBatchCreation(
				{
					"item_code": item_dict.item_code,
					"warehouse": item_dict.s_warehouse,
					"posting_datetime": get_combine_datetime(
						self.stock_entry.posting_date, self.stock_entry.posting_time
					),
					"voucher_type": self.stock_entry.doctype,
					"company": self.stock_entry.company,
					"type_of_transaction": "Outward",
					"qty": item_dict.qty,
					"serial_nos": serial_nos,
					"batches": batches,
					"do_not_submit": True,
				}
			).make_serial_and_batch_bundle()

			item_dict.serial_and_batch_bundle = sabb.name

	def get_stock_entry_data(self):
		stock_entry = frappe.qb.DocType("Stock Entry")
		stock_entry_detail = frappe.qb.DocType("Stock Entry Detail")
		ledger = frappe.qb.DocType("Stock Ledger Entry")

		# Use the outward ledger row created on submission to order each detail once.
		return (
			frappe.qb.from_(stock_entry)
			.inner_join(stock_entry_detail)
			.on(stock_entry.name == stock_entry_detail.parent)
			.inner_join(ledger)
			.on(
				(ledger.voucher_type == "Stock Entry")
				& (ledger.voucher_no == stock_entry.name)
				& (ledger.voucher_detail_no == stock_entry_detail.name)
				& (ledger.warehouse == stock_entry_detail.s_warehouse)
				& (ledger.actual_qty < 0)
				& (ledger.is_cancelled == 0)
			)
			.select(
				stock_entry_detail.item_code,
				stock_entry_detail.qty,
				stock_entry_detail.serial_and_batch_bundle,
				stock_entry_detail.s_warehouse,
				stock_entry_detail.t_warehouse,
				stock_entry.purpose,
				stock_entry.is_return,
			)
			.where(
				(stock_entry.job_card == self.job_card)
				& (stock_entry_detail.serial_and_batch_bundle.isnotnull())
				& (stock_entry.docstatus == 1)
				& (
					stock_entry.purpose.isin(
						[
							"Material Transfer for Manufacture",
							"Manufacture",
							"Material Consumption for Manufacture",
						]
					)
				)
			)
			.orderby(stock_entry.posting_date, stock_entry.posting_time, ledger.creation, ledger.name)
		).run(as_dict=True)

	def get_transferred_serial_batches(self):
		available_serial_batches = frappe._dict({})

		stock_entry_data = self.get_stock_entry_data()

		for row in stock_entry_data:
			transfer_to_wip = row.purpose == "Material Transfer for Manufacture" and not row.is_return
			warehouse = row.t_warehouse if transfer_to_wip else row.s_warehouse
			if not warehouse:
				continue

			key = (row.item_code, warehouse)
			if key not in available_serial_batches:
				available_serial_batches[key] = frappe._dict(
					{
						"batches": defaultdict(float),
						"serial_nos": [],
					}
				)

			_avl_dict = available_serial_batches[key]

<<<<<<< HEAD
			sabb_data = frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": row.serial_and_batch_bundle},
				fields=["serial_no", "batch_no", "qty"],
			)
			for entry in sabb_data:
=======
			for entry in entries_by_bundle.get(row.serial_and_batch_bundle, []):
				# Bundles record outward quantities from the source, including transfers into WIP.
				qty = -flt(entry.qty) if transfer_to_wip else flt(entry.qty)
>>>>>>> abf6607 (fix(stock): read transferred serial and batch bundles from s_warehouse)
				if entry.serial_no:
					if qty > 0:
						_avl_dict.serial_nos.append(entry.serial_no)
					elif entry.serial_no in _avl_dict.serial_nos:
						_avl_dict.serial_nos.remove(entry.serial_no)
				if entry.batch_no:
					_avl_dict.batches[entry.batch_no] += qty

		return available_serial_batches

	def get_items_from_job_card(self):
		item_dict = {}
		items = frappe.get_all(
			"Job Card Item",
			fields=[
				"name as job_card_item",
				"item_code",
				"source_warehouse",
				"required_qty as qty",
				"transferred_qty",
				"consumed_qty",
				"item_name",
				"uom",
				"stock_uom",
				"item_group",
				"description",
			],
			filters={"parent": self.job_card},
		)

		for item in items:
			key = item.item_code

			if key in item_dict:
				item_dict[key]["qty"] += flt(item.qty)
			else:
				item_dict[key] = item

		for item, item_details in item_dict.items():
			for d in [
				["Account", "expense_account", "stock_adjustment_account"],
				["Cost Center", "cost_center", "cost_center"],
				["Warehouse", "default_warehouse", ""],
			]:
				company_in_record = frappe.db.get_value(d[0], item_details.get(d[1]), "company")
				if not item_details.get(d[1]) or (company_in_record and self.company != company_in_record):
					item_dict[item][d[1]] = (
						frappe.get_cached_value("Company", self.company, d[2]) if d[2] else None
					)

		return item_dict

	def add_finished_good(self):
		from erpnext.stock.doctype.item.item import get_item_defaults

		item = get_item_defaults(self.production_item, self.company)

		args = {
			"to_warehouse": self.fg_warehouse,
			"from_warehouse": "",
			"qty": self.for_quantity - self.process_loss_qty,
			"item_name": item.item_name,
			"description": item.description,
			"stock_uom": item.stock_uom,
			"expense_account": item.get("expense_account"),
			"cost_center": item.get("buying_cost_center"),
			"is_finished_item": 1,
		}

<<<<<<< HEAD
		self.stock_entry.add_to_stock_entry_detail({self.production_item: args}, bom_no=self.bom_no)
=======
		self.stock_entry.append("items", args)


def get_entries_by_bundle(bundles):
	entries_by_bundle = {}
	if not bundles:
		return entries_by_bundle

	for entry in frappe.get_all(
		"Serial and Batch Entry",
		filters={"parent": ("in", bundles)},
		fields=["parent", "serial_no", "batch_no", "qty"],
		order_by="idx",
	):
		entries_by_bundle.setdefault(entry.parent, []).append(entry)

	return entries_by_bundle
>>>>>>> abf6607 (fix(stock): read transferred serial and batch bundles from s_warehouse)
