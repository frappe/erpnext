# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json
from collections import defaultdict

import frappe
from frappe import _
from frappe.core.doctype.user_permission.user_permission import get_user_permissions
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.permissions import get_allowed_docs_for_doctype
from frappe.query_builder.functions import Sum
from frappe.utils import (
	cint,
	cstr,
	flt,
	get_link_to_form,
	nowdate,
)

import erpnext
from erpnext.accounts.default_accounts import COST_OF_GOODS_SOLD, STOCK_ADJUSTMENT, get_default_account
from erpnext.buying.utils import check_on_hold_or_closed_status
from erpnext.controllers.taxes_and_totals import init_landed_taxes_and_totals
from erpnext.manufacturing.doctype.bom.bom import (
	get_op_cost_from_sub_assemblies,
	validate_bom_no,
)
from erpnext.manufacturing.doctype.work_order.mapper import get_upstream_process_loss
from erpnext.manufacturing.doctype.work_order.services.required_items import get_allowed_transfer_qty
from erpnext.setup.doctype.brand.brand import get_brand_defaults
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.stock import stock_ledger
from erpnext.stock.doctype.item.item import validate_item_uoms
from erpnext.stock.get_item_details import (
	_get_bin_details,
	get_barcode_data,
	get_conversion_factor,
	get_default_cost_center,
)
from erpnext.stock.services.quality_warehouse import TRANSIT_WAREHOUSE_TYPE
from erpnext.stock.stock_ledger import get_previous_sle, get_valuation_rate
from erpnext.stock.utils import (
	_get_incoming_rate,
	check_company,
	check_warehouse_company,
	get_combine_datetime,
	validate_warehouse_company,
)

from .services.carried_cost import CarriedCost
from .services.disassemble import DisassembleStockEntry
from .services.manufacturing import (
	DuplicateEntryForWorkOrderError,
	ManufacturedQtyMandatoryError,
	ManufactureStockEntry,
	MaterialConsumptionForManufactureStockEntry,
	OperationsNotCompleteError,
	RepackStockEntry,
	get_bom_items,
	get_secondary_items_from_sub_assemblies,
)
from .services.material_receipt_issue import (
	MaterialIssueStockEntry,
	MaterialReceiptStockEntry,
	SourceOnlyStockEntry,
)
from .services.material_transfer import (
	MaterialRequestStockEntry,
	MaterialTransferForManufactureStockEntry,
	MaterialTransferStockEntry,
)
from .services.quality_control_release import QualityControlReleaseStockEntry
from .services.serial_batch import StockEntrySABB, set_fg_mapping_on_submit
from .services.subcontracting import SendToSubcontractorStockEntry

WORK_ORDER_ALTERNATIVE_ITEM_PURPOSES = (
	"Material Transfer for Manufacture",
	"Manufacture",
	"Material Consumption for Manufacture",
)

WORK_ORDER_PURPOSES = (*WORK_ORDER_ALTERNATIVE_ITEM_PURPOSES, "Disassemble", "Repack")
FROM_BOM_PURPOSES = (*WORK_ORDER_PURPOSES, "Material Issue", "Send to Subcontractor")


class FinishedGoodError(frappe.ValidationError):
	pass


class IncorrectValuationRateError(frappe.ValidationError):
	pass


class MaxSampleAlreadyRetainedError(frappe.ValidationError):
	pass


from erpnext.controllers.stock_controller import StockController
from erpnext.controllers.subcontracting_inward_controller import SubcontractingInwardController

form_grid_templates = {"items": "templates/form_grid/stock_entry_grid.html"}


def is_costed_out_of_finished_item(row) -> bool:
	"""Whether the row takes its value out of the finished good instead of adding to it.

	A secondary item that is not linked to a BOM has no cost allocation of its own, so it is
	valued the way the legacy scrap item was: its cost is deducted from the finished good.
	"""
	return bool(
		row.valuation_type in ("Valuation Rate", "Manual")
		or (row.secondary_item_type and not row.bom_secondary_item)
	)


@frappe.request_cache
def get_sub_assembly_secondary_qty(bom_no) -> dict:
	"""Qty of each sub-assembly secondary row per finished good of the BOM."""
	qty = defaultdict(float)
	for d in get_secondary_items_from_sub_assemblies(bom_no):
		qty[d.name] += flt(d.qty)

	return qty


class StockEntry(StockController, SubcontractingInwardController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.landed_cost_taxes_and_charges.landed_cost_taxes_and_charges import (
			LandedCostTaxesandCharges,
		)
		from erpnext.stock.doctype.stock_entry_detail.stock_entry_detail import StockEntryDetail

		add_to_transit: DF.Check
		additional_costs: DF.Table[LandedCostTaxesandCharges]
		address_display: DF.TextEditor | None
		amended_from: DF.Link | None
		apply_putaway_rule: DF.Check
		asset_repair: DF.Link | None
		bom_no: DF.Link | None
		company: DF.Link
		cost_center: DF.Link | None
		credit_note: DF.Link | None
		delivery_note_no: DF.Link | None
		fg_completed_qty: DF.Float
		from_bom: DF.Check
		from_warehouse: DF.Link | None
		is_additional_transfer_entry: DF.Check
		is_fg_conversion: DF.Check
		is_opening: DF.Literal["No", "Yes"]
		is_periodic_retest_transfer: DF.Check
		is_return: DF.Check
		items: DF.Table[StockEntryDetail]
		job_card: DF.Link | None
		letter_head: DF.Link | None
		naming_series: DF.Literal["MAT-STE-.YYYY.-"]
		outgoing_stock_entry: DF.Link | None
		per_transferred: DF.Percent
		pick_list: DF.Link | None
		posting_date: DF.Date | None
		posting_time: DF.Time | None
		quality_status: DF.Literal[
			"",
			"Under Inspection",
			"Awaiting Release",
			"Partially Released",
			"Released",
			"Rejected",
			"Inspection Completed",
		]
		process_loss_percentage: DF.Percent
		process_loss_qty: DF.Float
		quality_control_lot: DF.Link | None
		project: DF.Link | None
		purchase_receipt_no: DF.Link | None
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
			"Quality Control Release",
		]
		remarks: DF.Text | None
		sales_invoice_no: DF.Link | None
		scan_barcode: DF.Data | None
		select_print_heading: DF.Link | None
		set_posting_time: DF.Check
		source_address_display: DF.TextEditor | None
		source_stock_entry: DF.Link | None
		source_warehouse_address: DF.Link | None
		stock_entry_type: DF.Link
		periodic_quality_check: DF.Link | None
		subcontracting_inward_order: DF.Link | None
		subcontracting_order: DF.Link | None
		supplier: DF.Link | None
		supplier_address: DF.Link | None
		supplier_name: DF.Data | None
		target_address_display: DF.TextEditor | None
		target_warehouse_address: DF.Link | None
		to_warehouse: DF.Link | None
		total_additional_costs: DF.Currency
		total_amount: DF.Currency
		total_incoming_value: DF.Currency
		total_outgoing_value: DF.Currency
		use_multi_level_bom: DF.Check
		value_difference: DF.Currency
		weight_per_piece: DF.Float
		work_order: DF.Link | None
	# end: auto-generated types

	def __setattr__(self, name, value):
		super().__setattr__(name, value)
		if name == "purpose":
			self._configure_purpose_class()

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self._configure_purpose_class()
		self.status_updater = [
			{
				"source_dt": "Stock Entry Detail",
				"target_dt": "Pick List Item",
				"join_field": "pick_list_item",
				"target_field": "transferred_qty",
				"source_field": "transfer_qty",
			}
		]

		if self.subcontracting_inward_order:
			self.subcontract_data = frappe._dict(
				{
					"order_doctype": "Subcontracting Inward Order",
					"order_field": "subcontracting_inward_order",
					"rm_detail_field": "scio_detail",
					"order_received_items_field": "Subcontracting Inward Order Received Item",
				}
			)
		else:
			self.subcontract_data = frappe._dict(
				{
					"order_doctype": "Subcontracting Order",
					"order_field": "subcontracting_order",
					"rm_detail_field": "sco_rm_detail",
					"order_supplied_items_field": "Subcontracting Order Supplied Item",
				}
			)

	def _configure_purpose_class(self):
		purpose_map = {
			"Manufacture": ManufactureStockEntry,
			"Repack": RepackStockEntry,
			"Material Transfer": MaterialTransferStockEntry,
			"Material Transfer for Manufacture": MaterialTransferForManufactureStockEntry,
			"Material Consumption for Manufacture": MaterialConsumptionForManufactureStockEntry,
			"Disassemble": DisassembleStockEntry,
			"Send to Subcontractor": SendToSubcontractorStockEntry,
			"Material Issue": MaterialIssueStockEntry,
			"Material Receipt": MaterialReceiptStockEntry,
			"Receive from Customer": MaterialReceiptStockEntry,
			"Return Raw Material to Customer": SourceOnlyStockEntry,
			"Subcontracting Delivery": SourceOnlyStockEntry,
			"Subcontracting Return": MaterialReceiptStockEntry,
			"Quality Control Release": QualityControlReleaseStockEntry,
		}

		self.purpose_cls = purpose_map.get(self.purpose)

		if self.purpose == "Material Transfer" and self.transfer_for_material_request():
			self.purpose_cls = MaterialRequestStockEntry

	def transfer_for_material_request(self):
		if self.outgoing_stock_entry and frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": self.outgoing_stock_entry, "material_request": ("is", "set")},
			pluck="name",
		):
			return True

		for item in self.items:
			if item.material_request:
				return True

	def onload(self):
		self.update_items_from_bin_details()

	def before_print(self, settings=None):
		super().before_print(settings)
		self.update_items_from_bin_details()

	def update_items_from_bin_details(self):
		for item in self.get("items"):
			item.update(_get_bin_details(item.item_code, item.s_warehouse or item.t_warehouse))

	def before_insert(self):
		if self.subcontracting_order and frappe.get_cached_value(
			"Subcontracting Order", self.subcontracting_order, "reserve_stock"
		):
			self.set_serial_batch_from_reserved_entry()

	def before_validate(self):
		from erpnext.stock.doctype.putaway_rule.putaway_rule import _apply_putaway_rule

		self.clear_links_hidden_for_purpose()

		if self.purpose_cls and hasattr(self.purpose_cls, "before_validate"):
			self.purpose_cls(self).before_validate()

		self.set_bom_from_work_order()
		self.set_default_cost_center()
		self.set_allow_alternative_item()

		apply_rule = self.apply_putaway_rule and (self.purpose in ["Material Transfer", "Material Receipt"])

		if self.get("items") and apply_rule:
			if items := _apply_putaway_rule(
				self.doctype,
				self.get("items"),
				self.company,
				purpose=self.purpose,
				on_submit=self._action == "submit",
			):
				self.items = items

		if self.project:
			for item in self.items:
				if not item.project:
					item.project = self.project

	def set_bom_from_work_order(self):
		"""The form locks the BOM to the Work Order's; a Job Card brings its own."""
		if self.job_card or self.is_fg_conversion or not self.work_order:
			return

		work_order = frappe.db.get_value(
			"Work Order", self.work_order, ["bom_no", "track_semi_finished_goods"], as_dict=True
		)
		if work_order and not work_order.track_semi_finished_goods:
			self.bom_no = work_order.bom_no

	def set_default_cost_center(self):
		for row in self.items:
			if not row.cost_center:
				row.cost_center = self.cost_center or get_default_cost_center(
					row,
					row,
					get_item_group_defaults(row.item_code, self.company),
					get_brand_defaults(row.item_code, self.company),
					self.company,
				)

	def clear_links_hidden_for_purpose(self):
		if self.purpose not in WORK_ORDER_PURPOSES:
			self.work_order = None
			self.job_card = None

		if self.purpose not in FROM_BOM_PURPOSES:
			self.from_bom = 0
			self.bom_no = None

	def set_allow_alternative_item(self):
		"""Raw materials of a work order can be swapped only when both the work order and the item allow it."""
		if not self.work_order or self.purpose not in WORK_ORDER_ALTERNATIVE_ITEM_PURPOSES:
			return

		wo_allows_alternative_item = frappe.db.get_value(
			"Work Order", self.work_order, "allow_alternative_item"
		)
		for row in self.items:
			if not row.s_warehouse or row.is_finished_item:
				continue

			row.allow_alternative_item = cint(
				wo_allows_alternative_item
				and frappe.get_cached_value(
					"Item", row.original_item or row.item_code, "allow_alternative_item"
				)
			)

	def validate(self):
		from erpnext.stock.doctype.putaway_rule.putaway_rule import validate_putaway_capacity
		from erpnext.stock.services.quality_retest import clear_manual_retest_fields
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService
		from erpnext.stock.services.serial_batch_validation_service import SerialBatchValidationService

		clear_manual_retest_fields(self)
		validation = SerialBatchValidationService(self)

		self.validate_reference_companies()
		self.validate_row_reference_parents()
		if self.purpose_cls:
			self.purpose_cls(self).validate()

		# rows of every purpose count towards the Material Request
		MaterialRequestStockEntry(self).validate_material_request()
		self.validate_warehouses_company()
		validation.validate_duplicate_serial_and_batch_bundle("items")
		self.validate_posting_time()
		MaterialTransferStockEntry(self).validate_posting_datetime_with_outgoing_entry()
		if self.purpose == "Disassemble":
			DisassembleStockEntry(self).validate_posting_datetime_with_source_entry()
		self.validate_item()
		validate_item_uoms(self.get("items"))
		self.validate_customer_provided_item()
		self.set_transfer_qty()
		# compares the rows' transfer_qty, so it runs after set_transfer_qty
		if self.purpose in ("Manufacture", "Material Transfer for Manufacture"):
			self.purpose_cls(self).validate_component_and_quantities()

		self.validate_uom_is_integer("uom", "qty")
		self.validate_uom_is_integer("stock_uom", "transfer_qty")
		validation.validate_warehouse_of_sabb()
		self.validate_source_stock_entry()
		self.validate_bom()
		self.validate_company_in_accounting_dimension()

		if self.purpose in ("Manufacture", "Repack"):
			self.mark_finished_and_secondary_items()
			self.set_bomless_secondary_valuation_types()
			if self.purpose == "Repack":
				# reads is_finished_item, so it must run after the rows are marked
				self.purpose_cls(self).validate_repack_entry()

			if not self.job_card:
				self.validate_finished_goods()
			else:
				self.validate_job_card_fg_item()

			if self.purpose == "Manufacture":
				self.validate_outputs_of_manufacture()

		# Must run after set_transfer_qty() and mark_finished_and_secondary_items() so the
		# qty parity and conversion cap checks see recomputed transfer_qty on edited rows.
		if self.is_fg_conversion:
			if self.purpose != "Repack":
				frappe.throw(_("A finished good conversion entry must have the purpose 'Repack'."))
			self.purpose_cls(self).validate_fg_conversion()

		# Disassembly rows are fully derived from the source manufacture entry / work order;
		# verify the posted stock quantities have not been tampered with (raw-material minting).
		# Must run after set_transfer_qty() so row.transfer_qty reflects qty * conversion_factor.
		if self.purpose == "Disassemble" and self.purpose_cls:
			self.purpose_cls(self).validate_disassembly_quantities()

		self.validate_batch()
		self.validate_against_pick_list()
		self.validate_inspection()
		self.set_process_loss_qty()
		self.validate_job_card_pending_production()
		self.validate_difference_account()
		self.validate_job_card_item()
		self.set_purpose_for_stock_entry()
		self.validate_transit_warehouse()
		SerialBatchBundleService(self).clean_serial_nos()
		self.remove_fg_completed_qty()
		if self.docstatus == 1:
			StockEntrySABB(self).make_serial_and_batch_bundle_for_outward()

		validation.validate_serialized_batch()
		self.calculate_rate_and_amount()
		validate_putaway_capacity(self)
		# validate() does not call super(), so the shared check runs here
		self.validate_inventory_dimension_mandatory()
		self.validate_closed_subcontracting_order()
		super().validate_subcontracting_inward()

	def validate_transit_warehouse(self):
		"""An in-transit leg must park stock in a Transit warehouse of this company.

		Quality movement resolution skips transit legs by warehouse type, so a leg
		flagged as in-transit that lands anywhere else is read as a real arrival
		and can pull inspection or quarantine onto stock still in motion.
		"""
		if not self.add_to_transit or self.purpose != "Material Transfer":
			return

		for row in self.get("items"):
			if not row.t_warehouse:
				continue

			details = frappe.get_cached_value(
				"Warehouse", row.t_warehouse, ["warehouse_type", "is_group", "company"], as_dict=True
			)
			if details.warehouse_type != TRANSIT_WAREHOUSE_TYPE or details.is_group:
				frappe.throw(
					_(
						"Row #{0}: {1} is not a Transit warehouse. An in-transit transfer must target "
						"one, so the leg is recognised as stock still in motion."
					).format(row.idx, get_link_to_form("Warehouse", row.t_warehouse)),
					title=_("Invalid Transit Warehouse"),
				)
			if details.company != self.company:
				frappe.throw(
					_("Row #{0}: Transit warehouse {1} does not belong to {2}.").format(
						row.idx, get_link_to_form("Warehouse", row.t_warehouse), frappe.bold(self.company)
					),
					title=_("Invalid Transit Warehouse"),
				)

	def remove_fg_completed_qty(self):
		if not self.from_bom and not self.work_order and self.fg_completed_qty:
			self.fg_completed_qty = 0.0

	def validate_reference_companies(self):
		for doctype, names in self.get_referenced_documents().items():
			if other_company_document := frappe.get_all(
				doctype,
				filters={"name": ("in", list(names)), "company": ("!=", self.company)},
				pluck="name",
				limit=1,
			):
				frappe.throw(
					_("{0} {1} does not belong to Company {2}").format(
						_(doctype), other_company_document[0], self.company
					)
				)

	def validate_row_reference_parents(self):
		for row_field, child_doctype, parent_field in (
			("pick_list_item", "Pick List Item", "pick_list"),
			("job_card_item", "Job Card Item", "job_card"),
		):
			names = {row.get(row_field) for row in self.items if row.get(row_field)}
			parent = self.get(parent_field) or ""
			if names and (
				other_parent_row := frappe.get_all(
					child_doctype,
					filters={"name": ("in", list(names)), "parent": ("!=", parent)},
					pluck="name",
					limit=1,
				)
			):
				frappe.throw(
					_("{0} {1} does not belong to {2} {3}").format(
						_(child_doctype),
						other_parent_row[0],
						_(self.meta.get_label(parent_field)),
						parent,
					)
				)

	def get_referenced_documents(self):
		references = defaultdict(set)
		for fieldname in (
			"work_order",
			"job_card",
			"pick_list",
			"purchase_order",
			"subcontracting_order",
			"subcontracting_inward_order",
			"outgoing_stock_entry",
			"source_stock_entry",
		):
			if name := self.get(fieldname):
				references[self.meta.get_options(fieldname)].add(name)

		for row in self.get("items"):
			if row.material_request:
				references["Material Request"].add(row.material_request)
			if row.against_stock_entry:
				references["Stock Entry"].add(row.against_stock_entry)

		return references

	def get_item_warehouses(self):
		item_warehouses = super().get_item_warehouses()
		if not self.subcontracting_order:
			return item_warehouses

		item_codes = {row.original_item or row.item_code for row in self.items}
		supplied_items = frappe.get_all(
			"Subcontracting Order Supplied Item",
			filters={"parent": self.subcontracting_order, "rm_item_code": ("in", item_codes)},
			fields=["rm_item_code", "reserve_warehouse"],
		)
		item_warehouses.update(
			(row.rm_item_code, row.reserve_warehouse) for row in supplied_items if row.reserve_warehouse
		)
		return item_warehouses

	def before_submit(self):
		self.validate_additional_cost_accounts()
		super().before_submit()
		if self.purpose_cls and hasattr(self.purpose_cls, "before_submit"):
			self.purpose_cls(self).before_submit()

	def on_submit(self):
		self.make_bundle_using_old_serial_batch_fields()
		if self.purpose_cls and hasattr(self.purpose_cls, "on_submit"):
			self.purpose_cls(self).on_submit()

		self.adjust_stock_reservation_entries_for_return()
		self.update_stock_reservation_entries()
		# Release the Work Order's own reservation for items being sent to the subcontractor
		# before the negative-stock guard runs in update_stock_ledger().
		self.update_wo_reservation_for_subcontracting()
		self.update_stock_ledger()
		self.validate_future_batch_quantity()
		# finished good serial / batch nos exist only after the stock ledger is posted
		set_fg_mapping_on_submit(self)
		self.make_stock_reserve_for_wip_and_fg()
		self.reserve_stock_for_subcontracting()
		self.update_subcontracting_order_status()
		self.update_pick_list_status()

		self.make_gl_entries()

		self.repost_future_sle_and_gle()
		self.update_project_consumed_material_cost()
		self.update_quality_inspection()
		super().on_submit_subcontracting_inward()
		self.update_material_request_qty()
		self.process_quality_control()

	def before_cancel(self):
		super().before_cancel()
		self.validate_reserved_stock_not_moved_on()
		self.validate_quality_control_cancel()

	def on_cancel(self):
		if self.purpose_cls and hasattr(self.purpose_cls, "on_cancel"):
			self.purpose_cls(self).on_cancel()

		self.validate_subcontracting_inward_cancel()
		self.validate_asset_repair_is_cancelled()
		self.delink_asset_repair_sabb()
		self.validate_closed_subcontracting_order()
		self.update_subcontracting_order_status()
		self.update_pick_list_status()
		self.cancel_stock_reserve_for_wip_and_fg()

		if self.work_order and self.purpose == "Material Consumption for Manufacture":
			self.validate_work_order_status()

		self.cancel_stock_reservation_entries_for_inward()
		self.cancel_stock_reservation_entries_for_subcontracting()
		self.update_stock_ledger()

		self.ignore_linked_doctypes = (
			"GL Entry",
			"Stock Ledger Entry",
			"Repost Item Valuation",
			"Serial and Batch Bundle",
			"Quality Inspection",
		)

		self.make_gl_entries_on_cancel()
		self.repost_future_sle_and_gle()
		self.update_project_consumed_material_cost()
		self.update_quality_inspection()
		self.adjust_stock_reservation_entries_for_return()
		self.update_stock_reservation_entries()
		# Recompute (now excludes this cancelled entry) so the freed reservation is restored.
		self.update_wo_reservation_for_subcontracting()
		self.delete_auto_created_batches()
		self.delete_linked_stock_entry()
		super().on_cancel_subcontracting_inward()
		self.update_material_request_qty()
		self.cancel_quality_control()

	def on_update(self):
		super().on_update()
		self.set_serial_and_batch_bundle()

	def validate_job_card_fg_item(self):
		if not self.job_card:
			return

		job_card = frappe.db.get_value(
			"Job Card", self.job_card, ["finished_good", "manufactured_qty"], as_dict=1
		)

		for row in self.items:
			if row.is_finished_item and row.item_code != job_card.finished_good:
				frappe.throw(_("Row #{0}: Finished Good must be {1}").format(row.idx, job_card.finished_good))

	def validate_job_card_item(self):
		if not self.job_card or self.purpose == "Manufacture":
			return

		if cint(frappe.db.get_single_value("Manufacturing Settings", "job_card_excess_transfer")):
			return

		for row in self.items:
			if row.job_card_item or not row.s_warehouse:
				continue

			frappe.throw(
				_(
					"Row #{0}: The job card item reference is missing. Kindly create the stock entry from the job card. If you have added the row manually then you won't be able to add job card item reference."
				).format(row.idx)
			)

	def validate_work_order_status(self):
		pro_doc = frappe.get_doc("Work Order", self.work_order)
		if pro_doc.status == "Completed":
			frappe.throw(_("Cannot cancel transaction for Completed Work Order."))

	def delete_linked_stock_entry(self):
		if self.purpose == "Send to Warehouse":
			for d in frappe.get_all(
				"Stock Entry",
				filters={
					"docstatus": 0,
					"outgoing_stock_entry": self.name,
					"purpose": "Receive at Warehouse",
				},
			):
				frappe.delete_doc("Stock Entry", d.name)

	def validate_asset_repair_is_cancelled(self):
		if self.asset_repair and frappe.db.get_value("Asset Repair", self.asset_repair, "docstatus") == 1:
			frappe.throw(
				_("Cancel Asset Repair {0} instead, it cancels this Stock Entry").format(
					get_link_to_form("Asset Repair", self.asset_repair)
				)
			)

	def delink_asset_repair_sabb(self):
		if not self.asset_repair:
			return

		for row in self.items:
			row.delink_asset_repair_sabb(self.asset_repair)

	def set_transfer_qty(self):
		self.validate_qty_is_not_zero()
		for item in self.get("items"):
			item.set_transfer_qty()

	def validate_item(self):
		for item in self.get("items"):
			item_details = self.get_item_details(
				frappe._dict(
					{
						"item_code": item.item_code,
						"company": self.company,
						"project": self.project,
						"uom": item.uom,
						"s_warehouse": item.s_warehouse,
						"is_finished_item": item.is_finished_item,
					}
				),
				for_update=True,
			)

			item.validate_and_update_item_details(item_details)

	def validate_difference_account(self):
		if not cint(erpnext.is_perpetual_inventory_enabled(self.company)):
			return

		for d in self.get("items"):
			d.validate_expense_account(self.is_opening, self.purpose)

	def validate_additional_cost_accounts(self):
		if not cint(erpnext.is_perpetual_inventory_enabled(self.company)):
			return

		for d in self.get("additional_costs"):
			if d.expense_account or not flt(d.amount):
				continue

			message = _("Row {0} of Additional Costs: enter an Expense Account.").format(d.idx)
			if self.work_order:
				message += " " + _(
					"Manufacture entries take it from the Default Operating Cost Account of Company {0}."
				).format(frappe.bold(self.company))
			frappe.throw(message, title=_("Missing Expense Account"))

	def validate_source_stock_entry(self):
		if not self.get("source_stock_entry"):
			return

		if self.work_order:
			source_wo = frappe.db.get_value("Stock Entry", self.source_stock_entry, "work_order")
			if source_wo and source_wo != self.work_order:
				frappe.throw(
					_(
						"Source Stock Entry {0} belongs to Work Order {1}, not {2}. Please use a manufacture entry from the same Work Order."
					).format(self.source_stock_entry, source_wo, self.work_order),
					title=_("Work Order Mismatch"),
				)

	def validate_warehouses_company(self):
		warehouses = {d.s_warehouse for d in self.get("items")} | {d.t_warehouse for d in self.get("items")}
		for warehouse in warehouses - {None, ""}:
			validate_warehouse_company(warehouse, self.company)

	def set_actual_qty(self):
		self.validate_warehouses_company()
		for d in self.get("items"):
			d.set_actual_qty(self.posting_date, self.posting_time)

	@frappe.whitelist()
	def get_stock_and_rate(self):
		self.check_source_documents_permission()
		self.set_work_order_details()
		if self.bom_no:
			erpnext.require_permission("BOM", self.bom_no)
		self.set_transfer_qty()
		self.set_actual_qty()
		self.calculate_rate_and_amount()

	def calculate_rate_and_amount(self, reset_outgoing_rate=True, raise_error_if_no_rate=True):
		self.set_basic_rate(reset_outgoing_rate, raise_error_if_no_rate)
		CarriedCost(self).set_rows()
		init_landed_taxes_and_totals(self)
		self.distribute_additional_costs()
		self.update_valuation_rate()
		self.set_total_incoming_outgoing_value()
		self.set_total_amount()

	def set_basic_rate(self, reset_outgoing_rate=True, raise_error_if_no_rate=True):
		"""Set rate for outgoing, secondary and finished items."""
		outgoing_items_cost = self.set_rate_for_outgoing_items(reset_outgoing_rate, raise_error_if_no_rate)
		raise_error_if_no_rate = raise_error_if_no_rate and not self.is_new()
		has_running_total_share = self.has_running_total_share()
		# without raw material rows, earlier entries consumed this entry's whole-number share
		has_consumption_basis = has_running_total_share or self.has_consumption_basis()

		bom_cost_allocation_per = (
			self.get_finished_good_cost_allocation_per() if self.bom_no or self.job_card else None
		)

		secondary_items_cost_basis = self.get_secondary_items_cost_basis(outgoing_items_cost)

		zero_valuation_items = []
		rate_args = (
			outgoing_items_cost,
			raise_error_if_no_rate,
			zero_valuation_items,
			bom_cost_allocation_per,
			has_consumption_basis,
			secondary_items_cost_basis,
		)
		# Own-cost rows first, then sub-assembly percentage rows, inner BOMs first: their value is
		# deducted from the basis the outer BOMs' rows and the finished good split.
		finished_items_last = sorted(
			self.get("items"),
			key=lambda row: (
				cint(row.is_finished_item),
				cint(not self.is_costed_out(row)),
				cint(not is_costed_out_of_finished_item(row)),
				self.count_secondary_items_under(row),
			),
		)
		costed_out_items = [d for d in finished_items_last if self.is_costed_out(d)]
		# Manual rates are kept unless earlier entries consumed part of this entry's share
		manufacture = ManufactureStockEntry(self) if has_running_total_share else None
		is_short = bool(manufacture and manufacture.is_short_of_raw_material_share())
		if is_short and not self.flags.via_repost:
			# a rate capped on an earlier save goes back up when the consumed cost rises;
			# a repost keeps the submitted rate, as the BOM may have changed since
			manufacture.set_manual_secondary_rates_from_bom(costed_out_items)

		for d in costed_out_items:
			self._set_incoming_item_rate(d, *rate_args)

		if is_short:
			self.cap_costed_out_items(costed_out_items, outgoing_items_cost)

		for d in finished_items_last:
			if not self.is_costed_out(d):
				self._set_incoming_item_rate(d, *rate_args)

		if zero_valuation_items:
			self._notify_zero_valuation_rate(zero_valuation_items)

	def get_finished_good_cost_allocation_per(self) -> float:
		secondary_rows = {
			d.bom_secondary_item for d in self.get("items") if d.bom_secondary_item and flt(d.transfer_qty)
		}
		if not secondary_rows:
			return 100.0

		# a stage without a BOM of its own makes the secondary items of the work order's BOM
		filters = {"name": ("in", list(secondary_rows))}
		if self.bom_no:
			filters["parent"] = self.bom_no

		allocated_per = frappe.get_all("BOM Secondary Item", filters=filters, pluck="cost_allocation_per")
		return flt(100 - sum(flt(per) for per in allocated_per))

	def get_secondary_items_cost_basis(self, outgoing_items_cost) -> float:
		"""The cost a BOM allocation splits: the consumed rows, or the entry that replaced them."""
		if outgoing_items_cost or self.purpose != "Manufacture" or not self.work_order:
			return outgoing_items_cost

		settings = frappe.get_single("Manufacturing Settings")
		if not (settings.material_consumption and settings.get_rm_cost_from_consumption_entry):
			return outgoing_items_cost

		if not self.get_consumption_entries():
			return outgoing_items_cost

		return self._fetch_consumption_entry_cost()

	def has_consumption_basis(self) -> bool:
		"""Whether the cost of the consumed items is known, even when that cost is zero."""
		if any(d.s_warehouse for d in self.get("items")):
			return True

		return self.is_rm_cost_from_consumption_entries() or CarriedCost(self).has_carried_cost

	def has_running_total_share(self) -> bool:
		"""A Manufacture whose whole-number raw materials follow the Work Order's running total."""
		return bool(
			self.purpose == "Manufacture"
			and self.work_order
			and ManufactureStockEntry(self).consumes_running_total_share
		)

	def cap_costed_out_items(self, rows, consumed_cost):
		"""Scale the rows deducted from the finished good down to the consumed cost, as an earlier
		entry may have consumed the whole unit they come from. Rounds the running total, so no row
		goes negative and the rows add up to the consumed cost."""
		# a sub-assembly row is negative when own-cost rows exceed its components
		for d in rows:
			if flt(d.basic_amount) < 0:
				d.basic_rate = d.basic_amount = 0.0
		rows = [d for d in rows if flt(d.basic_amount)]
		costed_out_cost = sum(flt(d.basic_amount) for d in rows)
		if costed_out_cost <= consumed_cost:
			return

		scaled_cost = allocated_cost = 0.0
		for d in rows:
			scaled_cost += flt(d.basic_amount) * consumed_cost / costed_out_cost
			total_cost = flt(scaled_cost, d.precision("basic_amount"))
			d.basic_amount = flt(total_cost - allocated_cost, d.precision("basic_amount"))
			d.basic_rate = d.basic_amount / flt(d.transfer_qty)
			allocated_cost = total_cost

	def is_rm_cost_from_consumption_entries(self) -> bool:
		"""Whether the consumption entries replace the raw materials of this entry."""
		settings = frappe.get_single("Manufacturing Settings")
		if settings.material_consumption and settings.get_rm_cost_from_consumption_entry and self.work_order:
			return bool(self.get_consumption_entries())

		return False

	def get_consumption_entries(self) -> list[str]:
		# Cached: queried in both has_consumption_basis() and _get_rm_cost_for_manufacture()
		if getattr(self, "_consumption_entries", None) is None:
			self._consumption_entries = (
				[]
				if CarriedCost(self).has_carried_cost
				else frappe.get_all(
					"Stock Entry",
					filters={
						"docstatus": 1,
						"work_order": self.work_order,
						"purpose": "Material Consumption for Manufacture",
					},
					pluck="name",
				)
			)
		return self._consumption_entries

	def _set_incoming_item_rate(
		self,
		d,
		outgoing_items_cost,
		raise_error_if_no_rate,
		zero_valuation_items,
		bom_cost_allocation_per=None,
		has_consumption_basis=False,
		secondary_items_cost_basis=0,
	):
		if d.s_warehouse or d.set_basic_rate_manually:
			if d.set_basic_rate_manually:
				d.basic_amount = flt(flt(d.transfer_qty) * flt(d.basic_rate), d.precision("basic_amount"))
			return

		# Zero-qty secondary items carry no inventory value; skip rate calculation
		if d.secondary_item_type and flt(d.transfer_qty) == 0:
			d.basic_rate = 0.0
			d.basic_amount = 0.0
			return

		has_derived_rate = False

		# a zero valued finished good takes no share of the cost, even before it has a rate
		if (
			d.allow_zero_valuation_rate
			and (d.basic_rate or d.is_finished_item)
			and self.purpose != "Receive from Customer"
		):
			if d.basic_rate:
				zero_valuation_items.append(d.item_code)
			d.basic_rate = 0.0
		elif d.is_finished_item:
			if self.purpose == "Manufacture":
				# the cost is split over every finished good row, so a split row is not given all of it
				d.basic_rate = self.get_basic_rate_for_manufactured_item(
					self.get_finished_items_qty(), outgoing_items_cost, has_consumption_basis
				)
				has_derived_rate = has_consumption_basis or self.has_manually_rated_finished_items()
			elif self.purpose == "Repack":
				d.basic_rate = self.get_basic_rate_for_repacked_items(
					self.get_finished_items_qty(), outgoing_items_cost
				)
				# Repack rate comes from consumed source-warehouse rows, not consumption entries
				has_derived_rate = any(item.s_warehouse for item in self.get("items"))

			if bom_cost_allocation_per is not None:
				d.basic_rate *= bom_cost_allocation_per / 100
		elif is_costed_out_of_finished_item(d):
			# Recomputed every time: a rate fetched before the target warehouse was set
			# must not stick to the row.
			d.basic_rate = self.get_row_valuation_rate(d, raise_error_if_no_rate)
			has_derived_rate = True
		elif d.secondary_item_type and d.bom_secondary_item:
			cost_allocation_per = flt(
				frappe.get_value("BOM Secondary Item", d.bom_secondary_item, "cost_allocation_per")
			)
			if flt(d.transfer_qty):
				secondary_items_qty = sum(
					flt(item.transfer_qty)
					for item in self.items
					if item.bom_secondary_item == d.bom_secondary_item
					and not item.s_warehouse
					and not item.set_basic_rate_manually
					and not is_costed_out_of_finished_item(item)
				)
				if self.is_sub_assembly_secondary_item(d):
					allocation_basis = self.get_sub_assembly_component_cost(d)
				else:
					allocation_basis = secondary_items_cost_basis - self.get_costed_out_items_cost()
					# the basis automatic finished goods split: manual ones take their value first, down to zero
					if self.get_finished_items_qty() and allocation_basis > 0:
						allocation_basis = max(
							allocation_basis - self.get_manually_rated_finished_items()[1], 0
						)
				d.basic_rate = (allocation_basis * (cost_allocation_per / 100)) / secondary_items_qty
				has_derived_rate = True

		# A rate of zero that was derived rather than left unset is a real cost. Falling back to
		# the item's valuation here would value free inputs, or an unallocated row, as output.
		if not d.basic_rate and not d.allow_zero_valuation_rate and not has_derived_rate:
			d.basic_rate = self.get_row_valuation_rate(d, raise_error_if_no_rate)

		# do not round off basic rate to avoid precision loss
		d.basic_rate = flt(d.basic_rate)
		d.basic_amount = flt(flt(d.transfer_qty) * flt(d.basic_rate), d.precision("basic_amount"))

	def get_row_valuation_rate(self, d, raise_error_if_no_rate):
		return get_valuation_rate(
			d.item_code,
			d.t_warehouse,
			self.doctype,
			self.name,
			d.allow_zero_valuation_rate,
			currency=erpnext.get_company_currency(self.company),
			company=self.company,
			raise_error_if_no_rate=raise_error_if_no_rate,
			batch_no=d.batch_no,
			serial_and_batch_bundle=d.serial_and_batch_bundle,
			posting_datetime=get_combine_datetime(self.posting_date, self.posting_time),
			creation=self.first_sle_creation,
		)

	def _notify_zero_valuation_rate(self, items):
		if len(items) > 1:
			message = _(
				"Items rate has been updated to zero as Allow Zero Valuation Rate is checked for the following items: {0}"
			).format(", ".join(frappe.bold(item) for item in items))
		else:
			message = _(
				"Item rate has been updated to zero as Allow Zero Valuation Rate is checked for item {0}"
			).format(frappe.bold(items[0]))

		frappe.msgprint(message, alert=True)

	def set_rate_for_outgoing_items(self, reset_outgoing_rate=True, raise_error_if_no_rate=True):
		outgoing_items_cost = 0.0
		for d in self.get("items"):
			if d.s_warehouse:
				if reset_outgoing_rate:
					args = self.get_args_for_incoming_rate(d)
					rate = _get_incoming_rate(args, raise_error_if_no_rate)
					if rate >= 0:
						d.basic_rate = rate

				d.basic_amount = flt(flt(d.transfer_qty) * flt(d.basic_rate), d.precision("basic_amount"))
				if not d.t_warehouse:
					outgoing_items_cost += flt(d.basic_amount)

		return outgoing_items_cost

	def get_args_for_incoming_rate(self, item):
		return frappe._dict(
			{
				"item_code": item.item_code,
				"warehouse": item.s_warehouse or item.t_warehouse,
				"posting_date": self.posting_date,
				"posting_time": self.posting_time,
				"qty": item.s_warehouse and -1 * flt(item.transfer_qty) or flt(item.transfer_qty),
				"voucher_type": self.doctype,
				"voucher_no": self.name,
				"company": self.company,
				# a mapped row is rated before validate flags it as customer provided
				"allow_zero_valuation": item.allow_zero_valuation_rate
				or frappe.get_cached_value("Item", item.item_code, "is_customer_provided_item"),
				"serial_and_batch_bundle": item.serial_and_batch_bundle,
				"voucher_detail_no": item.name,
				"batch_no": item.batch_no,
				"serial_no": item.serial_no,
			}
		)

	def get_finished_items_qty(self) -> float:
		"""Qty of the received finished good rows whose rate is derived from the consumed cost.
		Manual and zero valued rows take no share, so the others carry the whole cost."""
		return sum(
			flt(d.transfer_qty)
			for d in self.get("items")
			if d.is_finished_item
			and d.t_warehouse
			and not d.s_warehouse
			and not d.set_basic_rate_manually
			and not d.allow_zero_valuation_rate
		)

	def has_manually_rated_finished_items(self) -> bool:
		"""Whether hand rated finished goods took part of the cost, so a zero left for the rest is real."""
		return self.get_manually_rated_finished_items()[1] > 0

	def get_manually_rated_finished_items(self) -> tuple[float, float]:
		"""Qty and value of the received finished good rows whose rate was set by hand."""
		rows = [
			d
			for d in self.get("items")
			if d.is_finished_item and d.t_warehouse and not d.s_warehouse and d.set_basic_rate_manually
		]
		return (
			sum(flt(d.transfer_qty) for d in rows),
			sum(flt(d.transfer_qty) * flt(d.basic_rate) for d in rows),
		)

	def get_basic_rate_for_repacked_items(self, finished_item_qty, outgoing_items_cost):
		manual_cost = self.get_manually_rated_finished_items()[1]
		cost_left = outgoing_items_cost - self.get_costed_out_items_cost() - manual_cost
		if self.flags.via_repost:
			cost_left = max(cost_left, 0)

		return flt(cost_left / finished_item_qty) if finished_item_qty else 0.0

	def set_bomless_secondary_valuation_types(self):
		"""Secondary rows without a BOM link choose their own costing: valuation rate or manual.

		There is no percentage to allocate without a BOM row, so % of Component Cost is rejected."""
		for d in self.get("items"):
			if d.bom_secondary_item:
				continue

			if not d.secondary_item_type:
				if d.valuation_type:
					d.valuation_type = ""
					d.set_basic_rate_manually = 0
				continue

			if d.valuation_type == "% of Component Cost":
				frappe.throw(
					_(
						"Row #{0}: % of Component Cost needs a BOM secondary item. Choose Valuation Rate or Manual for {1}."
					).format(d.idx, frappe.bold(d.item_code))
				)

			if not d.valuation_type:
				d.valuation_type = "Valuation Rate"

			d.set_basic_rate_manually = cint(d.valuation_type == "Manual")

	def get_costed_out_items_cost(self) -> float:
		"""Total value of the rows that are deducted from the cost the other incoming rows split."""
		return sum(flt(d.basic_amount) for d in self.get("items") if self.is_costed_out(d))

	def is_costed_out(self, row) -> bool:
		return is_costed_out_of_finished_item(row) or self.is_sub_assembly_secondary_item(row)

	def is_sub_assembly_secondary_item(self, row) -> bool:
		"""A secondary row of a sub-assembly BOM: it takes its share of that BOM's components,
		and the finished good and the top BOM's rows split what is left."""
		return bool(
			self.bom_no
			and row.bom_secondary_item
			and frappe.get_cached_value("BOM Secondary Item", row.bom_secondary_item, "parent") != self.bom_no
		)

	def get_sub_assembly_component_cost(self, row) -> float:
		"""Consumed cost of the components of the sub-assembly BOM the secondary row comes from.
		Scaled by the finished qty, not the row's qty, which process loss and whole-number UOMs change."""
		bom_no, qty_per_bom = frappe.get_cached_value(
			"BOM Secondary Item", row.bom_secondary_item, ["parent", "stock_qty"]
		)
		if not flt(qty_per_bom):
			return 0.0

		qty_per_finished_good = get_sub_assembly_secondary_qty(self.bom_no).get(row.bom_secondary_item, 0)
		boms_made = qty_per_finished_good * flt(self.fg_completed_qty) / flt(qty_per_bom)
		consumed_rates = self.get_consumed_rates()
		components = frappe.get_all(
			"BOM Explosion Item", filters={"parent": bom_no}, fields=["item_code", "stock_qty"]
		)
		component_cost = sum(
			flt(c.stock_qty) * boms_made * consumed_rates.get(c.item_code, 0) for c in components
		)
		sub_assemblies_made = boms_made * flt(frappe.get_cached_value("BOM", bom_no, "quantity"))
		# its own-cost rows can be worth more than its posted components: it then takes nothing
		return max(component_cost - self.get_secondary_items_cost_within(bom_no, sub_assemblies_made), 0)

	def get_consumed_rates(self) -> dict:
		"""Consumed value of each component per unit consumed, or per unit the entry's BOM needs when
		that is more, keyed by the BOM item it was consumed for. A sub-assembly's share of what the BOM
		needs then takes no more than the value posted, which rounding can make less than the need."""
		rows = self.get("items")
		if self.is_rm_cost_from_consumption_entries():
			rows = frappe.get_all(
				"Stock Entry Detail",
				filters={"parent": ("in", self.get_consumption_entries())},
				fields=["item_code", "original_item", "s_warehouse", "transfer_qty", "basic_amount"],
			)

		qty, value = defaultdict(float), defaultdict(float)
		for d in rows:
			if d.s_warehouse:
				item_code = d.original_item or d.item_code
				qty[item_code] += flt(d.transfer_qty)
				value[item_code] += flt(d.basic_amount)

		required = {
			d.item_code: d.qty
			for d in get_bom_items(self.bom_no, use_multi_level_bom=1, qty=self.fg_completed_qty)
		}
		return {
			item_code: value[item_code] / max(qty[item_code], flt(required.get(item_code)))
			for item_code in qty
			if qty[item_code]
		}

	def get_secondary_items_cost_within(self, bom_no, qty) -> float:
		"""Value of the BOM's Valuation Rate and Manual secondary rows, and of what its sub-assemblies
		make of every sub-assembly secondary row for qty of its item, which its percentages exclude."""
		qty_within = get_sub_assembly_secondary_qty(bom_no)
		qty_per_finished_good = get_sub_assembly_secondary_qty(self.bom_no)
		total = 0.0
		for d in self.get("items"):
			if qty_within.get(d.bom_secondary_item):
				# the finished good may also make the row through other sub-assemblies
				total_qty = qty_per_finished_good.get(d.bom_secondary_item, 0) * flt(self.fg_completed_qty)
				if total_qty:
					total += flt(d.basic_amount) * qty_within[d.bom_secondary_item] * qty / total_qty
			elif (
				d.bom_secondary_item
				and is_costed_out_of_finished_item(d)
				and frappe.get_cached_value("BOM Secondary Item", d.bom_secondary_item, "parent") == bom_no
			):
				total += flt(d.basic_amount)

		return total

	def count_secondary_items_under(self, row) -> int:
		"""Secondary rows under the BOM a sub-assembly secondary row comes from: fewer for inner BOMs."""
		if not self.is_sub_assembly_secondary_item(row):
			return 0

		bom_no = frappe.get_cached_value("BOM Secondary Item", row.bom_secondary_item, "parent")
		return len(get_sub_assembly_secondary_qty(bom_no))

	def get_basic_rate_for_manufactured_item(
		self, finished_item_qty, outgoing_items_cost=0, has_consumption_basis=False
	) -> float:
		settings = frappe.get_single("Manufacturing Settings")
		scrap_items_cost = self.get_costed_out_items_cost()
		manual_qty, manual_cost = self.get_manually_rated_finished_items()

		if settings.material_consumption:
			outgoing_items_cost = self._get_rm_cost_for_manufacture(
				settings, finished_item_qty + manual_qty, outgoing_items_cost, has_consumption_basis
			)

		cost_left = outgoing_items_cost - scrap_items_cost - manual_cost
		# capped secondary items can leave a float residue just below zero
		if self.flags.via_repost or flt(cost_left, self.precision("basic_amount", "items")) == 0:
			cost_left = max(cost_left, 0)

		return flt(cost_left / finished_item_qty) if finished_item_qty else 0.0

	def _get_rm_cost_for_manufacture(
		self, settings, finished_item_qty, outgoing_items_cost, has_consumption_basis=False
	):
		if settings.get_rm_cost_from_consumption_entry and self.work_order:
			if self.get_consumption_entries():
				self._validate_no_raw_materials_in_manufacture_entry(settings)
				self._validate_single_manufacture_entry()
				return self._fetch_consumption_entry_cost()
		# Estimate from the BOM only when nothing was consumed. A consumed cost of zero is a
		# real cost, so substituting BOM rates would value free inputs as output.
		elif not outgoing_items_cost and not has_consumption_basis:
			bom_items = self.get_bom_raw_materials(finished_item_qty)
			outgoing_items_cost = sum([flt(row.qty) * flt(row.rate) for row in bom_items.values()])

		return outgoing_items_cost

	def _validate_no_raw_materials_in_manufacture_entry(self, settings):
		for item in self.items:
			if not item.is_finished_item and not item.secondary_item_type and not item.valuation_type:
				label = frappe.get_meta(settings.doctype).get_translated_label(
					"get_rm_cost_from_consumption_entry"
				)
				frappe.throw(
					_(
						"Row {0}: As {1} is enabled, raw materials cannot be added to {2} entry. Use {3} entry to consume raw materials."
					).format(
						item.idx,
						frappe.bold(label),
						frappe.bold(_("Manufacture")),
						frappe.bold(_("Material Consumption for Manufacture")),
					)
				)

	def _validate_single_manufacture_entry(self):
		if frappe.db.exists(
			"Stock Entry",
			{
				"docstatus": 1,
				"work_order": self.work_order,
				"purpose": "Manufacture",
				"name": ("!=", self.name),
			},
		):
			frappe.throw(
				_("Only one {0} entry can be created against the Work Order {1}").format(
					frappe.bold(_("Manufacture")), frappe.bold(self.work_order)
				)
			)

	def _fetch_consumption_entry_cost(self):
		SE = frappe.qb.DocType("Stock Entry")
		SE_ITEM = frappe.qb.DocType("Stock Entry Detail")

		return (
			frappe.qb.from_(SE)
			.left_join(SE_ITEM)
			.on(SE.name == SE_ITEM.parent)
			.select(Sum(SE_ITEM.valuation_rate * SE_ITEM.transfer_qty))
			.where(
				(SE.docstatus == 1)
				& (SE.work_order == self.work_order)
				& (SE.purpose == "Material Consumption for Manufacture")
			)
		).run()[0][0] or 0

	def distribute_additional_costs(self):
		# If no incoming items, set additional costs blank
		if not any(d.item_code for d in self.items if d.t_warehouse):
			self.additional_costs = []

		self.total_additional_costs = sum(flt(t.base_amount) for t in self.get("additional_costs"))

		for d in self.get("items"):
			d.additional_cost = 0

		for d, _account, _amount, base_amount in self.get_additional_cost_split():
			d.additional_cost = flt(d.additional_cost + base_amount, d.precision("additional_cost"))

	def get_additional_cost_split(self) -> list[tuple]:
		"""(row, expense account, amount, base amount) for each expense account's share of each
		incoming row. Shares are rounded so the rows and the accounts carry exactly the cost."""
		incoming_items, basis, total_basis = self.get_additional_cost_allocation()
		if not total_basis:
			return []

		precision = incoming_items[0].precision("additional_cost")
		weights = [flt(d.get(basis)) / total_basis for d in incoming_items]

		split = []
		for account, (amount, base_amount) in self.get_additional_costs_by_account().items():
			amounts = split_by_weights(amount, weights, precision)
			base_amounts = split_by_weights(base_amount, weights, precision)
			for d, row_amount, row_base_amount in zip(incoming_items, amounts, base_amounts, strict=True):
				split.append((d, account, row_amount, row_base_amount))

		return split

	def get_additional_costs_by_account(self) -> dict:
		"""(amount, base amount) of the additional costs per expense account."""
		costs = {}
		for cost in self.get("additional_costs"):
			amount, base_amount = costs.get(cost.expense_account, (0.0, 0.0))
			costs[cost.expense_account] = (amount + flt(cost.amount), base_amount + flt(cost.base_amount))

		return costs

	def get_additional_cost_allocation(self):
		if self.purpose in ("Repack", "Manufacture"):
			incoming_items = [d for d in self.get("items") if d.is_finished_item]
		else:
			incoming_items = [d for d in self.get("items") if d.t_warehouse]

		total_basic_amount = sum(flt(d.basic_amount) for d in incoming_items)
		if total_basic_amount:
			return incoming_items, "basic_amount", total_basic_amount

		return incoming_items, "transfer_qty", sum(flt(d.transfer_qty) for d in incoming_items)

	def update_valuation_rate(self, reset_outgoing_rate=True):
		for d in self.get("items"):
			if not reset_outgoing_rate and d.s_warehouse:
				continue

			if d.transfer_qty:
				d.amount = flt(
					flt(flt(d.basic_amount) + flt(d.additional_cost) + flt(d.landed_cost_voucher_amount)),
					d.precision("amount"),
				)
				# Do not round off valuation rate to avoid precision loss
				d.valuation_rate = flt(d.basic_rate) + (
					flt(flt(d.additional_cost) + flt(d.landed_cost_voucher_amount)) / flt(d.transfer_qty)
				)

	def set_total_incoming_outgoing_value(self):
		self.total_incoming_value = self.total_outgoing_value = 0.0
		for d in self.get("items"):
			if d.t_warehouse:
				self.total_incoming_value += flt(d.amount)
			if d.s_warehouse:
				self.total_outgoing_value += flt(d.amount)

		self.value_difference = self.total_incoming_value - self.total_outgoing_value

	def set_total_amount(self):
		self.total_amount = None
		if self.purpose not in ["Manufacture", "Repack"]:
			self.total_amount = sum([flt(item.amount) for item in self.get("items")])

	def set_stock_entry_type(self):
		if self.purpose:
			self.stock_entry_type = frappe.get_cached_value(
				"Stock Entry Type", {"purpose": self.purpose, "is_standard": 1}, "name"
			)

	def set_purpose_for_stock_entry(self):
		if self.stock_entry_type and not self.purpose:
			self.purpose = frappe.get_cached_value("Stock Entry Type", self.stock_entry_type, "purpose")

	def validate_bom(self):
		for d in self.get("items"):
			if d.bom_no and d.is_finished_item:
				item_code = d.original_item or d.item_code
				validate_bom_no(item_code, d.bom_no)

	def validate_closed_subcontracting_order(self):
		order = self.get("subcontracting_order") or self.get("subcontracting_inward_order")
		if order:
			check_on_hold_or_closed_status(
				"Subcontracting Order" if self.get("subcontracting_order") else "Subcontracting Inward Order",
				order,
			)

	def mark_finished_and_secondary_items(self):
		if self.purpose != "Repack" and any(
			[d.item_code for d in self.items if (d.is_finished_item and d.t_warehouse)]
		):
			return

		finished_item = self.get_finished_item()

		if not finished_item and self.purpose == "Manufacture":
			# In case of independent Manufacture entry, don't auto set
			# user must decide and set
			return

		for d in self.items:
			if d.t_warehouse and not d.s_warehouse:
				if d.secondary_item_type or d.valuation_type:
					d.is_finished_item = 0
				elif self.purpose == "Repack" or d.item_code == finished_item:
					d.is_finished_item = 1
			else:
				d.is_finished_item = 0
				d.secondary_item_type = ""

	def validate_outputs_of_manufacture(self):
		for d in self.get("items"):
			if d.t_warehouse and not d.s_warehouse and not d.is_finished_item and not d.secondary_item_type:
				frappe.throw(
					_(
						"Row #{0}: {1} is received but is neither the finished good nor a secondary item. Set its Secondary Item Type or remove the row."
					).format(d.idx, frappe.bold(d.item_code)),
					title=_("Unvalued Output"),
				)

	def get_finished_item(self):
		finished_item = None
		if self.work_order:
			finished_item = frappe.db.get_value("Work Order", self.work_order, "production_item")
		elif self.bom_no:
			finished_item = frappe.db.get_value("BOM", self.bom_no, "item")

		return finished_item

	def validate_finished_goods(self):
		"""
		1. Check if FG exists (mfg, repack)
		2. Check if Multiple FG Items are present (mfg)
		3. Check FG Item and Qty against WO if present (mfg)
		"""
		production_item, wo_qty, finished_items = None, 0, []
		if self.work_order:
			wo_details = frappe.db.get_value("Work Order", self.work_order, ["production_item", "qty"])
			if wo_details:
				production_item, wo_qty = wo_details

		for d in self.get("items"):
			if d.is_finished_item:
				if not self.work_order or self.is_fg_conversion:
					# Independent MFG Entry/ Repack Entry, no WO to match against
					finished_items.append(d.item_code)
					continue

				if d.item_code != production_item:
					frappe.throw(
						_("Finished Item {0} does not match with Work Order {1}").format(
							d.item_code, self.work_order
						)
					)

				finished_items.append(d.item_code)

		if not finished_items:
			frappe.throw(
				msg=_("There must be at least 1 Finished Good in this Stock Entry"),
				title=_("Missing Finished Good"),
				exc=FinishedGoodError,
			)

		if self.purpose == "Manufacture":
			if len(set(finished_items)) > 1:
				frappe.throw(
					msg=_("Multiple items cannot be marked as finished item"),
					title=_("Note"),
					exc=FinishedGoodError,
				)

			allowance_percentage = flt(
				frappe.db.get_single_value(
					"Manufacturing Settings", "overproduction_percentage_for_work_order"
				)
			)
			allowed_qty = wo_qty + ((allowance_percentage / 100) * wo_qty)

			# No work order could mean independent Manufacture entry, if so skip validation
			if self.work_order and self.fg_completed_qty > allowed_qty:
				frappe.throw(
					_("Quantity {0} should not be greater than allowed quantity {1}").format(
						flt(self.fg_completed_qty), allowed_qty
					)
				)

	def get_stock_movements(self) -> list[tuple]:
		"""(item, warehouse, stock qty) of each move the rows make, negative when stock goes out."""
		movements = []
		for row in self.items:
			movements.append((row.item_code, row.s_warehouse, -flt(row.transfer_qty)))
			movements.append((row.item_code, row.t_warehouse, flt(row.transfer_qty)))

		return movements

	def update_stock_ledger(self, allow_negative_stock=False, via_landed_cost_voucher=False):
		"""On submit, post the source legs, recalculate once for bundles picked while posting them,
		then post the target legs. All gates are taken first to keep their sorted order, and only
		the second call updates batch qty, for the whole voucher."""
		source_entries, target_entries = [], []
		finished_item_row = self.get_finished_item_row()
		self.get_sle_for_source_warehouse(source_entries, finished_item_row)
		self.get_sle_for_target_warehouse(target_entries, finished_item_row)

		if self.docstatus == 2:
			self.make_sl_entries(
				(source_entries + target_entries)[::-1],
				allow_negative_stock=allow_negative_stock,
				via_landed_cost_voucher=via_landed_cost_voucher,
			)
			return

		stock_ledger.make_sl_entries(
			source_entries, allow_negative_stock, via_landed_cost_voucher, defer_dimension_checks=True
		)
		if self.recalculate_for_bundles_picked_while_posting():
			valuation_rates = {d.name: flt(d.valuation_rate) for d in self.items}
			for sle in target_entries:
				sle.incoming_rate = valuation_rates[sle.voucher_detail_no]

		self.make_sl_entries(
			target_entries,
			allow_negative_stock=allow_negative_stock,
			via_landed_cost_voucher=via_landed_cost_voucher,
		)
		stock_ledger.run_pending_dimension_checks(self.doctype, self.name)

	def recalculate_for_bundles_picked_while_posting(self) -> bool:
		"""Reload first: posting wrote the picked bundles and their outgoing rates to the rows."""
		if not frappe.db.exists(
			"Stock Ledger Entry",
			{
				"voucher_type": self.doctype,
				"voucher_no": self.name,
				"actual_qty": ("<", 0),
				"auto_created_serial_and_batch_bundle": 1,
				"is_cancelled": 0,
			},
		):
			return False

		self.reload()
		self.calculate_rate_and_amount(reset_outgoing_rate=False, raise_error_if_no_rate=False)
		self.db_update_all()
		return True

	def get_finished_item_row(self):
		finished_item_row = None
		if self.purpose in ("Manufacture", "Repack"):
			for d in self.get("items"):
				if d.is_finished_item:
					finished_item_row = d

		return finished_item_row

	def get_source_bundle_types(self):
		bundles = [
			d.serial_and_batch_bundle for d in self.items if d.s_warehouse and d.serial_and_batch_bundle
		]
		if not bundles:
			return {}

		return dict(
			frappe.get_all(
				"Serial and Batch Bundle",
				filters={"name": ("in", bundles)},
				fields=["name", "type_of_transaction"],
				as_list=True,
			)
		)

	def validate_serial_batch_bundle_type(self, serial_and_batch_bundle, type_of_transaction):
		if type_of_transaction != "Outward":
			frappe.throw(
				_(
					"The Serial and Batch Bundle {0} is not valid for this transaction. The 'Type of Transaction' should be 'Outward' instead of 'Inward' in Serial and Batch Bundle {0}"
				).format(get_link_to_form("Serial and Batch Bundle", serial_and_batch_bundle)),
				title=_("Invalid Serial and Batch Bundle"),
			)

	def get_sle_for_source_warehouse(self, sl_entries, finished_item_row):
		bundle_types = self.get_source_bundle_types() if self.docstatus == 1 else {}
		for d in self.get("items"):
			if cstr(d.s_warehouse):
				if d.serial_and_batch_bundle and self.docstatus == 1:
					self.validate_serial_batch_bundle_type(
						d.serial_and_batch_bundle, bundle_types.get(d.serial_and_batch_bundle)
					)

				sle = self.get_sl_entries(
					d,
					{
						"warehouse": cstr(d.s_warehouse),
						"actual_qty": -flt(d.transfer_qty),
						"incoming_rate": 0,
					},
				)
				if cstr(d.t_warehouse):
					sle.dependant_sle_voucher_detail_no = d.name
				elif finished_item_row and (
					finished_item_row.item_code != d.item_code
					or finished_item_row.t_warehouse != d.s_warehouse
				):
					sle.dependant_sle_voucher_detail_no = finished_item_row.name

				if sle.serial_and_batch_bundle and self.docstatus == 2:
					bundle_id = frappe.get_cached_value(
						"Serial and Batch Bundle",
						{
							"voucher_detail_no": d.name,
							"voucher_no": self.name,
							"is_cancelled": 0,
							"type_of_transaction": "Outward",
						},
						"name",
					)

					if bundle_id:
						sle.serial_and_batch_bundle = bundle_id

				sl_entries.append(sle)

	def make_serial_and_batch_bundle_for_transfer(self):
		ids = frappe._dict(
			frappe.get_all(
				"Stock Entry Detail",
				fields=["name", "serial_and_batch_bundle"],
				filters={"parent": self.outgoing_stock_entry, "serial_and_batch_bundle": ("is", "set")},
				as_list=1,
			)
		)

		if not ids:
			return

		received = self.get_serial_batch_received_from_transit(list(ids))
		for d in self.get("items"):
			serial_and_batch_bundle = ids.get(d.ste_detail)
			if not serial_and_batch_bundle:
				continue

			d.serial_and_batch_bundle = self.make_package_for_transfer(
				serial_and_batch_bundle,
				d.s_warehouse,
				"Outward",
				do_not_submit=True,
				exclude_serial_nos=received[d.ste_detail].serial_nos,
				exclude_batch_qty=received[d.ste_detail].batch_qty,
			)
			# the row runs on the bundle, which holds only what is left in transit
			d.serial_no = None
			d.use_serial_batch_fields = 0

	def get_serial_batch_received_from_transit(self, outward_rows):
		"""Serial nos and batch qty that earlier end transit entries took out, per outward row."""
		row = frappe.qb.DocType("Stock Entry Detail")
		bundle_entry = frappe.qb.DocType("Serial and Batch Entry")

		data = (
			frappe.qb.from_(row)
			.inner_join(bundle_entry)
			.on(bundle_entry.parent == row.serial_and_batch_bundle)
			.select(row.ste_detail, bundle_entry.serial_no, bundle_entry.batch_no, bundle_entry.qty)
			.where(row.ste_detail.isin(outward_rows) & (row.docstatus == 1))
		).run(as_dict=True)

		received = defaultdict(lambda: frappe._dict(serial_nos=[], batch_qty=defaultdict(float)))
		for d in data:
			if d.serial_no:
				received[d.ste_detail].serial_nos.append(d.serial_no)
			elif d.batch_no:
				received[d.ste_detail].batch_qty[d.batch_no] += abs(flt(d.qty))

		return received

	def get_sle_for_target_warehouse(self, sl_entries, finished_item_row):
		for d in self.get("items"):
			if cstr(d.t_warehouse):
				sle = self.get_sl_entries(
					d,
					{
						"warehouse": cstr(d.t_warehouse),
						"actual_qty": flt(d.transfer_qty),
						"incoming_rate": flt(d.valuation_rate),
					},
				)

				# every finished good row takes its rate from the consumed cost, not only the last one
				if cstr(d.s_warehouse) or (finished_item_row and d.is_finished_item):
					sle.recalculate_rate = 1

				allowed_types = [
					"Material Transfer",
					"Send to Subcontractor",
					"Material Transfer for Manufacture",
					"Quality Control Release",
				]

				if self.purpose in allowed_types and d.serial_and_batch_bundle and self.docstatus == 1:
					sle.serial_and_batch_bundle = self.make_package_for_transfer(
						d.serial_and_batch_bundle, d.t_warehouse
					)

				if sle.serial_and_batch_bundle and self.docstatus == 2:
					bundle_id = frappe.get_cached_value(
						"Serial and Batch Bundle",
						{
							"voucher_detail_no": d.name,
							"voucher_no": self.name,
							"is_cancelled": 0,
							"type_of_transaction": "Inward",
						},
						"name",
					)

					if sle.serial_and_batch_bundle != bundle_id:
						sle.serial_and_batch_bundle = bundle_id

				sl_entries.append(sle)

	def get_gl_entries(self, inventory_account_map):
		from erpnext.stock.doctype.stock_entry.services.gl_composer import StockEntryGLComposer

		return StockEntryGLComposer(self).compose(inventory_account_map)

	@property
	def pro_doc(self):
		if not getattr(self, "_wo_doc", None):
			if self.work_order:
				self._wo_doc = frappe.get_doc("Work Order", self.work_order)
		return getattr(self, "_wo_doc", None)

	def make_stock_reserve_for_wip_and_fg(self):
		from erpnext.manufacturing.doctype.work_order.services.reservation import (
			WorkOrderStockReservation,
		)

		if self.is_stock_reserve_for_work_order():
			pro_doc = frappe.get_doc("Work Order", self.work_order)
			if self.skips_finished_good_reservation(pro_doc):
				return

			WorkOrderStockReservation(pro_doc).set_reserved_qty_for_wip_and_fg(self)

	def skips_finished_good_reservation(self, pro_doc) -> bool:
		return self.purpose == "Manufacture" and not (
			pro_doc.sales_order
			or self.job_card
			or pro_doc.production_plan_sub_assembly_item
			or pro_doc.subcontracting_inward_order
		)

	@property
	def is_reserved_components_return(self) -> bool:
		"""A Return of Components against a Subcontracting Order that reserves stock."""
		return bool(
			self.is_return
			and self.purpose == "Material Transfer"
			and self.subcontracting_order
			and frappe.get_value("Subcontracting Order", self.subcontracting_order, "reserve_stock")
		)

	def reserve_stock_for_subcontracting(self):
		if self.purpose == "Send to Subcontractor" and frappe.get_value(
			"Subcontracting Order", self.subcontracting_order, "reserve_stock"
		):
			items = self.get_subcontracting_reservation_items()
		elif self.is_reserved_components_return:
			items = self.get_returned_components_to_reserve()
		else:
			return

		# no items would reserve every supplied item of the order
		if not items:
			return

		order = frappe.get_doc("Subcontracting Order", self.subcontracting_order)
		# the order takes one request per supplied item, so each warehouse goes separately
		for warehouse in {item.warehouse for item in items}:
			order.make_raw_material_reservations(
				items=[item for item in items if item.warehouse == warehouse], stock_entry=self.name
			)

	def get_subcontracting_reservation_items(self) -> list:
		"""Qty and bundles of the entry per Subcontracting Order supplied item and target warehouse, to reserve there."""
		items = {}
		for item in self.items:
			if not item.sco_rm_detail:
				continue

			key = (item.sco_rm_detail, item.t_warehouse)
			if key in items:
				items[key].qty_to_reserve += item.transfer_qty
				items[key].serial_and_batch_bundles.append(item.serial_and_batch_bundle)
			else:
				items[key] = frappe._dict(
					{
						"name": item.sco_rm_detail,
						"qty_to_reserve": item.transfer_qty,
						"warehouse": item.t_warehouse,
						"reference_voucher_detail_no": item.name,
						"serial_and_batch_bundles": [item.serial_and_batch_bundle],
					}
				)

		return list(items.values())

	def get_returned_components_to_reserve(self) -> list:
		"""Returned components, up to what the order's reservations do not hold yet; the rest is released."""
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_sre_held_qty_for_voucher_detail_nos,
		)

		items = self.get_subcontracting_reservation_items()
		if not items:
			return []

		held_qty = get_sre_held_qty_for_voucher_detail_nos([item.name for item in items])
		required_qty = dict(
			frappe.get_all(
				"Subcontracting Order Supplied Item",
				filters={"name": ("in", [item.name for item in items])},
				fields=["name", "required_qty"],
				as_list=True,
			)
		)
		needed_qty = {name: flt(qty) - held_qty.get(name, 0) for name, qty in required_qty.items()}
		precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
		for item in items:
			item.qty_to_reserve = flt(max(min(item.qty_to_reserve, needed_qty[item.name]), 0), precision)
			needed_qty[item.name] -= item.qty_to_reserve

		return [item for item in items if item.qty_to_reserve > 0]

	def validate_reserved_stock_not_moved_on(self):
		"""Cancelling an entry whose reserved stock a later entry moved on would leave both entries' reservations."""
		if (
			self.purpose == "Send to Subcontractor" or self.is_reserved_components_return
		) and frappe.db.exists(
			"Stock Reservation Entry",
			{
				"docstatus": 1,
				"from_voucher_type": "Stock Entry",
				"from_voucher_no": self.name,
				"transferred_qty": (">", 0),
			},
		):
			frappe.throw(
				_("A later entry against {0} moved the stock this entry reserved. Cancel it first.").format(
					get_link_to_form("Subcontracting Order", self.subcontracting_order)
				)
			)

	def cancel_stock_reservation_entries_for_subcontracting(self):
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			cancel_stock_reservation_entries,
		)

		if self.purpose == "Send to Subcontractor" or self.is_reserved_components_return:
			cancel_stock_reservation_entries(
				from_voucher_type="Stock Entry", from_voucher_no=self.name, notify=False
			)

	def cancel_stock_reserve_for_wip_and_fg(self):
		from erpnext.manufacturing.doctype.work_order.services.reservation import (
			WorkOrderStockReservation,
		)

		if self.is_stock_reserve_for_work_order():
			pro_doc = frappe.get_doc("Work Order", self.work_order)
			if self.skips_finished_good_reservation(pro_doc):
				return

			WorkOrderStockReservation(pro_doc).cancel_reserved_qty_for_wip_and_fg(self)

	def is_stock_reserve_for_work_order(self):
		if (
			self.work_order
			and self.purpose in ["Material Transfer for Manufacture", "Manufacture"]
			and frappe.get_cached_value("Work Order", self.work_order, "reserve_stock")
		):
			return True

		return False

	def before_sl_preview(self):
		self.release_work_order_reservation_for_preview()

	def before_gl_preview(self):
		self.release_work_order_reservation_for_preview()

	def release_work_order_reservation_for_preview(self):
		"""Releases the Work Order's own reservation as submit does, inside the rolled-back preview."""
		if not self.is_stock_reserve_for_work_order():
			return

		self.db_set("docstatus", 1, update_modified=False)
		self.pro_doc.update_required_items()

	def update_wo_reservation_for_subcontracting(self):
		# A "Send to Subcontractor" entry never keeps its `work_order` (validate clears it for this
		# purpose), so the owning Work Order is derived from the Subcontracting Order / Purchase Order
		# that raised the transfer. Each such Work Order that reserves stock gets its reservation for
		# the sent items released, so the negative-stock guard stops blocking the consumption.
		from erpnext.manufacturing.doctype.work_order.services.reservation import (
			WorkOrderStockReservation,
		)

		if self.purpose != "Send to Subcontractor":
			return

		for wo_name in self.get_reserved_work_orders_for_subcontracting():
			pro_doc = frappe.get_doc("Work Order", wo_name)
			WorkOrderStockReservation(pro_doc).release_reserved_qty_for_subcontract_transfer()

	def get_reserved_work_orders_for_subcontracting(self):
		job_cards = set()
		if self.subcontracting_order:
			job_cards.update(
				frappe.get_all(
					"Subcontracting Order Item",
					filters={"parent": self.subcontracting_order},
					pluck="job_card",
				)
			)
		if self.purchase_order:
			job_cards.update(
				frappe.get_all(
					"Purchase Order Item", filters={"parent": self.purchase_order}, pluck="job_card"
				)
			)

		job_cards = {jc for jc in job_cards if jc}
		if not job_cards:
			return []

		work_orders = frappe.get_all(
			"Job Card", filters={"name": ["in", list(job_cards)]}, pluck="work_order"
		)

		reserved_work_orders = []
		for work_order in set(work_orders):
			if not work_order:
				continue

			if frappe.get_cached_value("Work Order", work_order, "reserve_stock"):
				reserved_work_orders.append(work_order)

		return reserved_work_orders

	@frappe.whitelist()
	def get_item_details(self, args: frappe._dict | None = None, for_update: bool = False):
		item = self._fetch_item_data(args)
		item_group_defaults = get_item_group_defaults(item.name, self.company)
		brand_defaults = get_brand_defaults(item.name, self.company)

		ret = self._build_item_ret(args, item, item_group_defaults, brand_defaults, for_update)
		self._apply_account_defaults(ret)

		args["posting_date"] = self.posting_date
		args["posting_time"] = self.posting_time
		ret.update(get_warehouse_details(args) if args.get("warehouse") else {})

		if self.purpose == "Send to Subcontractor":
			self._resolve_subcontract_item(args, ret)

		barcode_data = get_barcode_data(item_code=item.name)
		if barcode_data and len(barcode_data.get(item.name)) == 1:
			ret["barcode"] = barcode_data.get(item.name)[0]

		return ret

	def _fetch_item_data(self, args):
		item_dt = frappe.qb.DocType("Item")
		item_default = frappe.qb.DocType("Item Default")

		result = (
			frappe.qb.from_(item_dt)
			.left_join(item_default)
			.on((item_dt.name == item_default.parent) & (item_default.company == self.company))
			.select(
				item_dt.name,
				item_dt.stock_uom,
				item_dt.description,
				item_dt.image,
				item_dt.is_stock_item,
				item_dt.item_name,
				item_dt.item_group,
				item_dt.has_batch_no,
				item_dt.sample_quantity,
				item_dt.has_serial_no,
				item_dt.allow_alternative_item,
				item_default.expense_account,
				item_default.buying_cost_center,
			)
			.where(
				(item_dt.name == args.get("item_code"))
				& (item_dt.disabled == 0)
				& (
					(item_dt.end_of_life.isnull())
					| (item_dt.end_of_life < "1900-01-01")
					| (item_dt.end_of_life > nowdate())
				)
			)
		).run(as_dict=True)

		if not result:
			frappe.throw(
				_("Item {0} is not active or end of life has been reached").format(args.get("item_code"))
			)

		return result[0]

	def _build_item_ret(self, args, item, item_group_defaults, brand_defaults, for_update):
		ret = frappe._dict(
			{
				"uom": item.stock_uom,
				"stock_uom": item.stock_uom,
				"description": item.description,
				"image": item.image,
				"item_name": item.item_name,
				"cost_center": get_default_cost_center(
					args, item, item_group_defaults, brand_defaults, self.company
				),
				"qty": args.get("qty"),
				"transfer_qty": args.get("qty"),
				"conversion_factor": 1,
				"actual_qty": 0,
				"basic_rate": 0,
				"has_serial_no": item.has_serial_no,
				"has_batch_no": item.has_batch_no,
				"sample_quantity": item.sample_quantity,
				"expense_account": item.expense_account or item_group_defaults.get("expense_account"),
				"is_stock_item": item.is_stock_item,
			}
		)

		if self.purpose == "Send to Subcontractor":
			ret["allow_alternative_item"] = item.allow_alternative_item
		elif self.work_order and self.purpose in WORK_ORDER_ALTERNATIVE_ITEM_PURPOSES:
			ret["allow_alternative_item"] = cint(
				item.allow_alternative_item
				and frappe.db.get_value("Work Order", self.work_order, "allow_alternative_item")
			)

		if args.get("uom") and for_update:
			ret.update(get_uom_details(args.get("item_code"), args.get("uom"), args.get("qty")))

		if self.purpose == "Material Issue":
			ret["expense_account"] = item.get("expense_account") or item_group_defaults.get("expense_account")
		elif self.purpose in ("Subcontracting Delivery", "Subcontracting Return"):
			ret["expense_account"] = get_default_account(self.company, COST_OF_GOODS_SOLD)

		return ret

	def _apply_account_defaults(self, ret):
		if not ret.get("expense_account"):
			ret["expense_account"] = get_default_account(self.company, STOCK_ADJUSTMENT)

		if not ret.get("cost_center"):
			ret["cost_center"] = frappe.get_cached_value("Company", self.company, "cost_center")

	def _resolve_subcontract_item(self, args, ret):
		if not (self.get(self.subcontract_data.order_field) and args.get("item_code")):
			return

		subcontract_items = frappe.get_all(
			self.subcontract_data.order_supplied_items_field,
			{
				"parent": self.get(self.subcontract_data.order_field),
				"rm_item_code": args.get("item_code"),
			},
			"main_item_code",
		)

		if subcontract_items and len(subcontract_items) == 1:
			ret["subcontracted_item"] = subcontract_items[0].main_item_code

	@frappe.whitelist()
	def set_items_for_stock_in(self):
		self.items = []

		if self.outgoing_stock_entry and self.purpose == "Material Transfer":
			erpnext.require_permission("Stock Entry", self.outgoing_stock_entry)
			doc = frappe.get_doc("Stock Entry", self.outgoing_stock_entry)

			if doc.per_transferred == 100:
				frappe.throw(_("Goods are already received against the outward entry {0}").format(doc.name))

			for d in doc.items:
				self.append(
					"items",
					{
						"s_warehouse": d.t_warehouse,
						"item_code": d.item_code,
						"qty": d.qty,
						"uom": d.uom,
						"against_stock_entry": d.parent,
						"ste_detail": d.name,
						"stock_uom": d.stock_uom,
						"conversion_factor": d.conversion_factor,
					},
				)

	@frappe.whitelist()
	def get_items(self):
		if self.pick_list:
			return

		if self.job_card and self.purpose == "Manufacture":
			frappe.throw(
				_(
					"Items of this Stock Entry come from Job Card {0}. Use Record Output on the Job Card instead of Get Items."
				).format(frappe.bold(self.job_card))
			)

		if self.purpose in ("Manufacture", "Repack") and self.from_bom and not flt(self.fg_completed_qty):
			frappe.throw(_("Please set Finished Good Quantity before fetching items from the BOM."))

		self.check_source_documents_permission()
		self.set("items", [])
		if self.purpose_cls and hasattr(self.purpose_cls, "add_items"):
			self.purpose_cls(self).add_items()

		self.set_serial_batch_from_reserved_entry()
		self.set_actual_qty()
		self.validate_customer_provided_item()
		self.calculate_rate_and_amount(raise_error_if_no_rate=False)

	def check_source_documents_permission(self):
		for doctype, name in (
			("Work Order", self.work_order),
			("BOM", self.bom_no),
			("Stock Entry", self.source_stock_entry),
		):
			if name:
				erpnext.require_permission(doctype, name)

	def set_serial_batch_from_reserved_entry(self):
		StockEntrySABB(self).set_serial_batch_based_on_reservation()

	def set_process_loss_qty(self):
		if self.purpose not in ("Manufacture", "Repack"):
			return

		if self.from_bom and self.bom_no and flt(self.fg_completed_qty) and not self.is_fg_conversion:
			self.set_process_loss_from_finished_goods()
		else:
			self.reset_process_loss_to_pending_qty()

	def set_process_loss_from_finished_goods(self):
		"""Loss is the part of Finished Good Quantity the BOM item rows do not cover."""
		precision = self.precision("process_loss_qty")
		finished_qty = flt(self.get_bom_item_finished_qty(), precision)
		fg_completed_qty = flt(self.fg_completed_qty, precision)

		# raw materials are fetched and consumed for Finished Good Quantity, so making more than
		# that would book finished goods without the material (and value) behind them
		if finished_qty > fg_completed_qty:
			frappe.throw(
				_(
					"The finished good rows receive {0}, which is more than the Finished Good Quantity {1}. Set Finished Good Quantity to {0} and get the items again, or reduce the finished good rows."
				).format(frappe.bold(finished_qty), frappe.bold(fg_completed_qty)),
				title=_("Finished Good Quantity Exceeded"),
				exc=FinishedGoodError,
			)

		process_loss_qty = fg_completed_qty - finished_qty
		self.process_loss_qty = flt(process_loss_qty, precision)
		self.set_process_loss_percentage()

	def get_bom_item_finished_qty(self):
		"""Received qty of the BOM item and its variants. Other Repack outputs do not count."""
		bom_item = frappe.get_cached_value("BOM", self.bom_no, "item")
		received_rows = [
			row for row in self.items if row.is_finished_item and row.t_warehouse and not row.s_warehouse
		]
		bom_outputs = [bom_item, *self.get_variants_of(bom_item, {row.item_code for row in received_rows})]
		bom_item_rows = [row for row in received_rows if row.item_code in bom_outputs]

		if not bom_item_rows:
			frappe.throw(
				_(
					"This entry is made from BOM {0}, so its finished good must be {1} or a variant of it. Uncheck From BOM to make another item."
				).format(frappe.bold(self.bom_no), frappe.bold(bom_item)),
				title=_("Finished Good Does Not Match BOM"),
				exc=FinishedGoodError,
			)

		if not self.work_order:
			self.validate_finished_good_stock_uom(bom_item, bom_item_rows)

		return sum(flt(row.transfer_qty) for row in bom_item_rows)

	def validate_finished_good_stock_uom(self, bom_item, rows):
		"""Without a work order, Finished Good Quantity is in the BOM item's stock UOM."""
		stock_uom = frappe.get_cached_value("Item", bom_item, "stock_uom")
		for row in rows:
			if row.stock_uom != stock_uom:
				frappe.throw(
					_(
						"Row {0}: {1} has stock UOM {2}, but Finished Good Quantity is in {3}, the stock UOM of {4}. Make it through a Work Order, or uncheck From BOM."
					).format(
						row.idx,
						frappe.bold(row.item_code),
						frappe.bold(row.stock_uom),
						frappe.bold(stock_uom),
						frappe.bold(bom_item),
					),
					title=_("Finished Good UOM Mismatch"),
					exc=FinishedGoodError,
				)

	def get_variants_of(self, template, item_codes):
		other_items = item_codes - {template}
		if not other_items:
			return []

		return frappe.get_all(
			"Item", filters={"name": ["in", list(other_items)], "variant_of": template}, pluck="name"
		)

	def set_process_loss_percentage(self):
		if not flt(self.fg_completed_qty):
			return

		self.process_loss_percentage = flt(
			flt(self.process_loss_qty) / flt(self.fg_completed_qty) * 100,
			self.precision("process_loss_percentage"),
		)

	def reset_process_loss_to_pending_qty(self):
		precision = self.precision("process_loss_qty")
		process_loss_qty = self.get_pending_process_loss_qty()
		if process_loss_qty and flt(self.process_loss_qty, precision) != flt(process_loss_qty, precision):
			self.process_loss_qty = flt(process_loss_qty, precision)

			frappe.msgprint(
				_("The Process Loss Qty has been reset as per the job card's Process Loss Qty"),
				alert=True,
			)

	def validate_job_card_pending_production(self):
		"""A draft created before other entries were submitted must not book more than the job
		card still has left; without this, a stale draft over-produces the finished good."""
		if self.purpose != "Manufacture" or not self.job_card:
			return

		if self._action == "update_after_submit":
			return

		job_card = frappe.get_doc("Job Card", self.job_card)
		if job_card.is_corrective_job_card or job_card.is_subcontracted:
			return

		if self.docstatus == 1:
			from erpnext.manufacturing.doctype.job_card.job_card import (
				validate_job_card_submitted_for_manufacture,
			)

			validate_job_card_submitted_for_manufacture(job_card)

		precision = frappe.get_precision("Stock Entry Detail", "qty")
		pending_qty = flt(job_card.qty_left_to_manufacture, precision)
		finished_qty = flt(sum(flt(d.transfer_qty) for d in self.items if d.is_finished_item), precision)
		entry_qty = flt(finished_qty + flt(self.process_loss_qty), precision)

		if entry_qty > pending_qty:
			uom = job_card.stock_uom
			frappe.throw(
				_(
					"The Job Card {0} has only {1} left to produce, but this entry books {2} ({3} finished goods and {4} process loss). Cancel or update its other manufacture entries first."
				).format(
					frappe.bold(self.job_card),
					frappe.bold(f"{pending_qty} {uom}"),
					frappe.bold(f"{entry_qty} {uom}"),
					f"{finished_qty} {uom}",
					f"{flt(self.process_loss_qty, precision)} {uom}",
				)
			)

	def get_pending_process_loss_qty(self):
		"""Loss this entry should still book: the job card's unbooked loss when the entry
		belongs to one, else the cumulative operation loss on the work order."""
		if self.job_card:
			job_card = frappe.get_doc("Job Card", self.job_card)
			return job_card.unbooked_process_loss_qty

		if self.work_order:
			work_order = self.pro_doc
			return max(get_upstream_process_loss(work_order) - flt(work_order.process_loss_qty), 0)

		return 0

	def set_work_order_details(self):
		if not self.work_order:
			return

		if self.pro_doc and self.is_fg_conversion:
			return

		# common validations
		if self.pro_doc and not self.pro_doc.track_semi_finished_goods:
			self.bom_no = self.pro_doc.bom_no
		else:
			# invalid work order
			self.work_order = None

	def get_bom_raw_materials(self, qty):
		from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict

		# item dict = { item_code: {qty, description, stock_uom} }
		item_dict = get_bom_items_as_dict(
			self.bom_no,
			self.company,
			qty=qty,
			fetch_exploded=self.use_multi_level_bom,
			fetch_qty_in_stock_uom=False,
		)

		used_alternative_items = get_used_alternative_items(
			subcontract_order_field=self.subcontract_data.order_field, work_order=self.work_order
		)

		skip_transfer, from_wip_warehouse, wo_allow_alternative_item = (
			frappe.get_value(
				"Work Order",
				self.work_order,
				["skip_transfer", "from_wip_warehouse", "allow_alternative_item"],
			)
			if self.work_order
			else [None, None, None]
		)
		wo_item_source_warehouses = {}
		if skip_transfer and not from_wip_warehouse:
			for d in frappe.get_all(
				"Work Order Item",
				filters={"parent": self.work_order},
				fields=["item_code", "source_warehouse"],
			):
				# default ordering is creation desc; keep the first (most recent) row per
				# item_code to match the limit-1 behaviour of the get_value call this replaces
				wo_item_source_warehouses.setdefault(d.item_code, d.source_warehouse)

		for item in item_dict.values():
			# if source warehouse presents in BOM set from_warehouse as bom source_warehouse
			if item["allow_alternative_item"]:
				item["allow_alternative_item"] = wo_allow_alternative_item

			item.from_warehouse = (
				wo_item_source_warehouses.get(item.item_code)
				if skip_transfer and not from_wip_warehouse
				else self.from_warehouse or item.source_warehouse or item.default_warehouse
			)
			if item.item_code in used_alternative_items:
				alternative_item_data = used_alternative_items.get(item.item_code)
				item.item_code = alternative_item_data.item_code
				item.item_name = alternative_item_data.item_name
				item.stock_uom = alternative_item_data.stock_uom
				item.uom = alternative_item_data.uom
				item.conversion_factor = alternative_item_data.conversion_factor
				item.description = alternative_item_data.description

		return item_dict

	def validate_against_pick_list(self):
		pick_list_items = {d.pick_list_item for d in self.items if d.pick_list_item}
		if not pick_list_items or self.is_return:
			return

		picked_rows = {
			row.name: row
			for row in frappe.get_all(
				"Pick List Item",
				filters={"name": ("in", list(pick_list_items))},
				fields=["name", "item_code", "warehouse", "picked_qty", "transferred_qty"],
			)
		}
		precision = frappe.get_precision("Pick List Item", "transferred_qty")
		transfer_qty = defaultdict(float)
		for d in self.items:
			picked_row = picked_rows.get(d.pick_list_item)
			if not picked_row:
				continue

			# validate_alternative_items checks original_item only for these entries
			is_work_order_alternative = (
				self.work_order
				and self.purpose in WORK_ORDER_ALTERNATIVE_ITEM_PURPOSES
				and d.original_item == picked_row.item_code
			)
			if d.item_code != picked_row.item_code and not is_work_order_alternative:
				frappe.throw(
					_("Row #{0}: Item {1} is not the item {2} picked in {3}.").format(
						d.idx, frappe.bold(d.item_code), frappe.bold(picked_row.item_code), self.pick_list
					)
				)

			if d.s_warehouse and d.s_warehouse != picked_row.warehouse:
				frappe.throw(
					_("Row #{0}: Item {1} was picked from {2}, not {3}.").format(
						d.idx,
						frappe.bold(d.item_code),
						frappe.bold(picked_row.warehouse),
						frappe.bold(d.s_warehouse),
					)
				)

			transfer_qty[d.pick_list_item] += flt(d.transfer_qty)
			transferred_qty = flt(flt(picked_row.transferred_qty) + transfer_qty[d.pick_list_item], precision)
			allowed_qty = flt(
				get_allowed_transfer_qty(picked_row.picked_qty) if self.work_order else picked_row.picked_qty,
				precision,
			)
			if transferred_qty > allowed_qty:
				frappe.throw(
					_("Row #{0}: Item {1} is transferred more than the {2} allowed in {3}.").format(
						d.idx, frappe.bold(d.item_code), allowed_qty, self.pick_list
					)
				)

	def validate_batch(self):
		if self.purpose in [
			"Material Transfer for Manufacture",
			"Manufacture",
			"Repack",
			"Send to Subcontractor",
		]:
			for item in self.get("items"):
				item.validate_batch()

	def update_quality_inspection(self):
		reference_type = reference_name = ""
		if self.docstatus == 1:
			reference_name = self.name
			reference_type = "Stock Entry"

		if inspections := [d.quality_inspection for d in self.items if d.quality_inspection]:
			frappe.db.set_value(
				"Quality Inspection",
				{"name": ("in", inspections)},
				{"reference_type": reference_type, "reference_name": reference_name},
			)

	def update_subcontracting_order_status(self):
		if self.subcontracting_order and self.purpose in ["Send to Subcontractor", "Material Transfer"]:
			from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
				set_subcontracting_order_status,
			)

			# Trusted submit/cancel flow — a Stock operation must not require Subcontracting Order
			# write permission, so use the no-check internal helper (not the whitelisted boundary).
			set_subcontracting_order_status(self.subcontracting_order)

	def update_pick_list_status(self):
		from erpnext.stock.doctype.pick_list.pick_list import update_pick_list_status

		if self.pick_list:
			self.update_qty()

		update_pick_list_status(self.pick_list)

	def update_material_request_qty(self):
		material_request_map = {}

		for d in self.get("items"):
			if d.material_request:
				material_request_map.setdefault(d.material_request, []).append(d.material_request_item)

		for mr, mr_item_rows in material_request_map.items():
			if mr and mr_item_rows:
				mr_obj = frappe.get_doc("Material Request", mr)

				if mr_obj.status in ["Stopped", "Cancelled"]:
					frappe.throw(
						_("{0} {1} is cancelled or stopped").format(_("Material Request"), mr),
						frappe.InvalidStatusError,
					)

				mr_obj.update_completed_qty(mr_item_rows)
				mr_obj.update_requested_qty(mr_item_rows)

	def set_missing_values(self):
		"Updates rate and availability of all the items of mapped doc."
		self.set_transfer_qty()
		self.set_actual_qty()
		self.calculate_rate_and_amount()


def split_by_weights(amount: float, weights: list[float], precision: int) -> list[float]:
	"""`amount` split by `weights`. Rounds the running total, so the shares add up to `amount`
	and a row with no weight gets nothing."""
	shares, previous_total, cumulative_weight = [], 0.0, 0.0
	for weight in weights:
		cumulative_weight += weight
		total = flt(amount * cumulative_weight, precision)
		shares.append(flt(total - previous_total, precision))
		previous_total = total

	return shares


@frappe.whitelist()
def make_stock_in_entry(source_name: str, target_doc: str | dict | Document | None = None):
	qty_precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")

	def get_remaining_transfer_qty(source_doc):
		remaining_qty = flt(source_doc.transfer_qty) - flt(source_doc.transferred_qty)
		return flt(remaining_qty, qty_precision)

	def set_missing_values(source, target):
		target.stock_entry_type = "Material Transfer"
		target.add_to_transit = 0
		target.set_missing_values()

		if not frappe.get_single_value("Stock Settings", "use_serial_batch_fields"):
			target.make_serial_and_batch_bundle_for_transfer()

	def update_item(source_doc, target_doc, source_parent):
		target_doc.t_warehouse = ""

		if source_doc.material_request_item and source_doc.material_request:
			add_to_transit = frappe.db.get_value("Stock Entry", source_name, "add_to_transit")
			if add_to_transit:
				warehouse = frappe.get_value(
					"Material Request Item", source_doc.material_request_item, "warehouse"
				)
				target_doc.t_warehouse = warehouse

		target_doc.s_warehouse = source_doc.t_warehouse
		target_doc.qty = get_remaining_qty_in_row_uom(source_doc)
		map_target_dimensions_to_source(source_doc, target_doc)

	def map_target_dimensions_to_source(source_doc, target_doc):
		# the stock sits in transit with the outward entry's target dimensions,
		# so the end transit entry must take it out from there
		from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions

		for dimension in get_inventory_dimensions():
			fieldname = dimension.source_fieldname
			if fieldname.startswith("to_") or not target_doc.meta.has_field(f"to_{fieldname}"):
				continue

			target_doc.set(fieldname, source_doc.get(f"to_{fieldname}"))
			target_doc.set(f"to_{fieldname}", None)

	def get_remaining_qty_in_row_uom(source_doc):
		remaining_qty = get_remaining_transfer_qty(source_doc)
		conversion_factor = flt(source_doc.conversion_factor)
		qty = flt(
			flt(source_doc.qty) - flt(source_doc.transferred_qty) / conversion_factor,
			source_doc.precision("qty"),
		)
		if flt(qty * conversion_factor, qty_precision) == remaining_qty:
			return qty

		return remaining_qty / conversion_factor

	doclist = get_mapped_doc(
		"Stock Entry",
		source_name,
		{
			"Stock Entry": {
				"doctype": "Stock Entry",
				"field_map": {"name": "outgoing_stock_entry"},
				"validation": {
					"docstatus": ["=", 1],
					"purpose": ["=", "Material Transfer"],
					"add_to_transit": ["=", 1],
				},
			},
			"Stock Entry Detail": {
				"doctype": "Stock Entry Detail",
				"field_map": {
					"name": "ste_detail",
					"parent": "against_stock_entry",
					"serial_no": "serial_no",
					"batch_no": "batch_no",
				},
				"postprocess": update_item,
				"condition": lambda doc: get_remaining_transfer_qty(doc) > 0,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_pending_work_orders(
	doctype: str, txt: str, searchfield: str, start: int, page_length: int, filters: dict
) -> list:
	work_order = frappe.qb.DocType("Work Order")
	query = frappe.qb.get_query(
		"Work Order",
		fields=["name", "production_item"],
		filters={
			"docstatus": 1,
			"company": filters.get("company"),
			"name": ("like", f"%{txt}%"),
		},
		order_by="name",
		limit=cint(page_length),
		offset=cint(start),
		ignore_permissions=False,
	)
	if filters.get("purpose") == "Disassemble":
		return query.where(work_order.produced_qty > work_order.disassembled_qty).run()
	return query.where(work_order.qty > work_order.produced_qty).run()


@frappe.whitelist()
def get_work_order_details(work_order: str, company: str, purpose: str | None = None):
	work_order = frappe.get_doc("Work Order", work_order)
	work_order.check_permission("read")

	return {
		"from_bom": 1,
		"bom_no": work_order.bom_no,
		"use_multi_level_bom": work_order.use_multi_level_bom,
		"wip_warehouse": work_order.wip_warehouse,
		"fg_warehouse": work_order.fg_warehouse,
		"fg_completed_qty": get_pending_fg_qty(work_order, purpose),
	}


def get_pending_fg_qty(work_order, purpose):
	"""Default Finished Good Quantity of a new entry of this purpose for the Work Order."""
	if purpose == "Disassemble":
		qty = flt(work_order.produced_qty) - flt(work_order.disassembled_qty)
	elif purpose == "Material Transfer for Manufacture":
		qty = work_order.target_qty - flt(work_order.material_transferred_for_manufacturing)
	elif purpose == "Manufacture":
		transferred_qty = (
			0 if work_order.skip_transfer else flt(work_order.material_transferred_for_manufacturing)
		)
		# extra material transferred is no allowance to produce more
		planned_qty = min(transferred_qty or work_order.target_qty, work_order.target_qty)
		qty = planned_qty - flt(work_order.produced_qty) - flt(work_order.process_loss_qty)
	else:
		qty = flt(work_order.qty) - flt(work_order.produced_qty)

	return max(flt(qty, work_order.precision("qty")), 0)


def get_consumed_operating_cost(wo_name, bom_no, operation_id):
	table = frappe.qb.DocType("Stock Entry")
	child_table = frappe.qb.DocType("Landed Cost Taxes and Charges")
	query = (
		frappe.qb.from_(child_table)
		.join(table)
		.on(child_table.parent == table.name)
		.select(
			Sum(child_table.amount).as_("consumed_cost"),
			Sum(child_table.qty).as_("consumed_qty"),
			child_table.operating_component,
		)
		.where(
			(table.docstatus == 1)
			& (table.work_order == wo_name)
			& (table.purpose == "Manufacture")
			& (table.bom_no == bom_no)
			& (child_table.has_operating_cost == 1)
			& (child_table.operation_id == operation_id)
		)
		.groupby(child_table.operation_id, child_table.operating_component)
	)
	return query.run(as_dict=True)


def uses_sub_assembly_operating_cost(work_order, bom_no):
	return bool(
		bom_no
		and frappe.db.get_single_value(
			"Manufacturing Settings", "set_op_cost_and_secondary_items_from_sub_assemblies"
		)
		and frappe.get_cached_value("Work Order", work_order.name, "use_multi_level_bom")
	)


def get_remaining_operating_cost(work_order=None, bom_no=None):
	remaining_operating_cost = 0
	if work_order:
		if uses_sub_assembly_operating_cost(work_order, bom_no):
			return get_op_cost_from_sub_assemblies(bom_no)

		if not bom_no:
			bom_no = work_order.bom_no

		for d in work_order.get("operations"):
			consumed_op_cost = get_consumed_operating_cost(work_order.name, bom_no, d.name) or []
			cost = 0
			for row in consumed_op_cost:
				cost += flt(row.consumed_cost)

			if flt(d.completed_qty):
				remaining_operating_cost += flt(d.actual_operating_cost - cost)
			elif work_order.qty:
				remaining_operating_cost += flt(d.planned_operating_cost) / flt(work_order.qty)

	# Get operating cost from BOM if not found in work_order.
	if not remaining_operating_cost and bom_no:
		bom = frappe.db.get_value("BOM", bom_no, ["base_operating_cost", "quantity"], as_dict=1)
		if bom.quantity:
			remaining_operating_cost = flt(bom.base_operating_cost) / flt(bom.quantity)

	return remaining_operating_cost


def get_used_alternative_items(
	subcontract_order=None, subcontract_order_field="subcontracting_order", work_order=None
):
	ste = frappe.qb.DocType("Stock Entry")
	sted = frappe.qb.DocType("Stock Entry Detail")

	query = (
		frappe.qb.from_(ste)
		.inner_join(sted)
		.on(sted.parent == ste.name)
		.select(
			sted.original_item,
			sted.uom,
			sted.conversion_factor,
			sted.item_code,
			sted.item_name,
			sted.stock_uom,
			sted.description,
		)
		.where((ste.docstatus == 1) & (sted.original_item != sted.item_code))
	)

	if subcontract_order:
		# subcontract_order_field is interpolated as a column identifier; restrict it to the two known
		# Stock Entry link fields so an unexpected value can't reference an arbitrary column.
		if subcontract_order_field not in ("subcontracting_order", "subcontracting_inward_order"):
			frappe.throw(_("Invalid subcontract order field: {0}").format(subcontract_order_field))
		query = query.where(
			(ste.purpose == "Send to Subcontractor") & (ste[subcontract_order_field] == subcontract_order)
		)
	elif work_order:
		query = query.where(
			(ste.purpose == "Material Transfer for Manufacture") & (ste.work_order == work_order)
		)
	else:
		return {}

	used_alternative_items = {}
	for d in query.run(as_dict=1):
		used_alternative_items[d.original_item] = d

	return used_alternative_items


@frappe.whitelist()
def get_uom_details(item_code: str, uom: str, qty: float | None):
	"""Returns dict `{"conversion_factor": [value], "transfer_qty": qty * [value]}`
	:param args: dict with `item_code`, `uom` and `qty`"""
	conversion_factor = get_conversion_factor(item_code, uom).get("conversion_factor")

	if not conversion_factor:
		frappe.msgprint(_("UOM conversion factor required for UOM: {0} in Item: {1}").format(uom, item_code))
		ret = {"uom": ""}
	else:
		ret = {
			"conversion_factor": flt(conversion_factor),
			"transfer_qty": flt(qty) * flt(conversion_factor),
		}
	return ret


@frappe.whitelist()
def get_warehouse_details(args: str | dict):
	args = frappe.parse_json(args)

	args = frappe._dict(args)

	frappe.has_permission("Item", ptype="select", throw=True)
	frappe.has_permission("Stock Entry", "read", throw=True)
	check_warehouse_company(args.get("warehouse"))
	check_company(args.get("company"))
	if args.warehouse:
		check_stock_entry_warehouse_permission(args.warehouse)

	ret = {}
	if args.warehouse and args.item_code:
		args.update(
			{
				"posting_date": args.posting_date,
				"posting_time": args.posting_time,
			}
		)
		ret = {
			"actual_qty": get_previous_sle(args).get("qty_after_transaction") or 0,
			"basic_rate": _get_incoming_rate(args),
		}
	return ret


def check_stock_entry_warehouse_permission(warehouse: str) -> None:
	user_permissions = get_user_permissions()
	company = frappe.get_cached_value("Warehouse", warehouse, "company")
	for doctype, name in (("Warehouse", warehouse), ("Company", company)):
		allowed_docs = get_allowed_docs_for_doctype(user_permissions.get(doctype, []), "Stock Entry")
		if allowed_docs and name not in allowed_docs:
			frappe.throw(_("Not permitted for {0}").format(name), frappe.PermissionError)
