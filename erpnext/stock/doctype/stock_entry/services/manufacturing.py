import json
from collections import Counter, defaultdict
from functools import cached_property

import frappe
from frappe import _, bold
from frappe.query_builder.functions import Coalesce, IfNull, Max, Min, NullIf, Sum
from frappe.utils import ceil, cint, flt, get_link_to_form

from erpnext.manufacturing.doctype.bom.bom import add_additional_cost
from erpnext.manufacturing.doctype.bom.services.costing import get_exploded_good_qty
from erpnext.manufacturing.doctype.production_plan.services.work_order_quantities import (
	ProductionPlanWorkOrderQuantities,
)
from erpnext.manufacturing.doctype.work_order.mapper import get_upstream_process_loss
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.get_item_details import (
	get_accessible_warehouse,
	get_conversion_factor,
	get_default_warehouses,
)
from erpnext.stock.serial_batch_bundle import (
	SerialBatchCreation,
	get_batch_nos,
	get_batches_from_bundle,
	get_empty_batches_based_work_order,
	get_serial_nos_from_bundle,
)
from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos
from erpnext.stock.serial_batch_identity import SerialBatchIdentity, SerialBatchNotFoundError
from erpnext.stock.utils import get_combine_datetime

from .carried_cost import is_skipped_step_consumption, validate_consumption_cancel
from .serial_batch import create_serial_and_batch_bundle
from .stock_entry_base import BaseStockEntry


class DuplicateEntryForWorkOrderError(frappe.ValidationError):
	pass


class ManufacturedQtyMandatoryError(frappe.ValidationError):
	pass


class OperationsNotCompleteError(frappe.ValidationError):
	pass


class BaseManufactureStockEntry(BaseStockEntry):
	def set_default_warehouse(self):
		for row in self.doc.items:
			if (
				not row.s_warehouse
				and self.doc.from_warehouse
				and not row.is_finished_item
				and not row.valuation_type
				and not row.secondary_item_type
			):
				row.s_warehouse = self.doc.from_warehouse
				row.t_warehouse = None

			elif (
				not row.t_warehouse
				and self.doc.to_warehouse
				and (row.is_finished_item or row.valuation_type or row.secondary_item_type)
			):
				row.t_warehouse = self.doc.to_warehouse
				row.s_warehouse = None

	def validate_warehouse(self):
		for row in self.doc.items:
			if not row.s_warehouse and not row.t_warehouse:
				frappe.throw(_("Source or Target Warehouse is required for item {0}").format(row.item_code))

	def validate_raw_materials_exists(self):
		if frappe.db.get_single_value("Manufacturing Settings", "material_consumption"):
			return

		raw_materials = []
		for row in self.doc.items:
			if row.s_warehouse:
				raw_materials.append(row.item_code)

		if not raw_materials:
			frappe.throw(
				_(
					"At least one raw material item must be present in the stock entry for the type {0}"
				).format(bold(self.doc.purpose)),
				title=_("Raw Materials Missing"),
			)

	def get_item_dict(self, row):
		item_args = {}
		fields = [
			"item_code",
			"item_name",
			"item_group",
			"description",
			"uom",
			"stock_uom",
			"conversion_factor",
			"allow_alternative_item",
		]
		for field in fields:
			if row.get(field):
				item_args[field] = row.get(field)

		return item_args

	def add_secondary_items(self):
		for row in self.get_bom_secondary_items():
			item_args = self.get_item_dict(row)
			item_args["valuation_type"] = row.get("valuation_type")
			item_args["secondary_item_type"] = row.secondary_item_type
			item_args["bom_secondary_item"] = row.name
			if row.get("valuation_type") == "Manual":
				item_args["set_basic_rate_manually"] = 1
				item_args["basic_rate"] = flt(row.get("manual_rate"))

			item_args["t_warehouse"] = (
				self.get_secondary_item_warehouse(row.secondary_item_type) or self.get_target_warehouse()
			)

			item_args["qty"] = get_secondary_item_qty(row, self.doc.fg_completed_qty)
			# the BOM's rounded loss or the row's precision can take the whole qty
			if item_args["qty"]:
				item_args["transfer_qty"] = item_args["qty"]
				self.doc.append("items", item_args)

	def get_secondary_item_warehouse(self, secondary_item_type):
		if secondary_item_type == "Scrap" and self.wo_doc and self.wo_doc.get("scrap_warehouse"):
			return self.wo_doc.scrap_warehouse
		return self.doc.to_warehouse

	def get_target_warehouse(self):
		return (
			self.doc.to_warehouse
			or (self.wo_doc and self.wo_doc.fg_warehouse)
			or frappe.get_cached_value("BOM", self.doc.bom_no, "default_target_warehouse")
		)

	def get_bom_secondary_items(self):
		return get_secondary_items(self.doc.bom_no, self.doc.work_order)

	def set_process_loss_qty(self):
		process_loss_qty = self.doc.get_pending_process_loss_qty()
		if not process_loss_qty and not (self.wo_doc and get_upstream_process_loss(self.wo_doc)):
			process_loss_percentage = frappe.get_cached_value(
				"BOM", self.doc.bom_no, "process_loss_percentage"
			)
			process_loss_qty = flt(self.doc.fg_completed_qty) * flt(process_loss_percentage) / 100

		self.doc.process_loss_qty = flt(process_loss_qty, self.doc.precision("process_loss_qty"))
		self.doc.set_process_loss_percentage()

	def add_finished_goods(self):
		item_details = get_production_item_details(self.doc.work_order, self.doc.bom_no)
		fg_item_qty = flt(self.doc.fg_completed_qty) - flt(self.doc.process_loss_qty)

		item_details.update(
			{
				"conversion_factor": 1,
				"uom": item_details.stock_uom,
				"qty": ceil_qty_if_uom_has_whole_number(fg_item_qty, item_details.stock_uom),
				"t_warehouse": self.get_finished_good_warehouse(item_details.name),
				"s_warehouse": None,
				"is_finished_item": 1,
			}
		)

		item_details["item_code"] = item_details["name"]
		del item_details["name"]

		item_details["transfer_qty"] = item_details["qty"]

		if (
			self.wo_doc
			and (self.wo_doc.has_serial_no or self.wo_doc.has_batch_no)
			and cint(
				frappe.db.get_single_value(
					"Manufacturing Settings", "make_serial_no_batch_from_work_order", cache=True
				)
			)
		):
			if self.wo_doc.has_serial_no:
				self.set_serial_nos_for_finished_good(item_details)
			elif self.wo_doc.has_batch_no:
				self.set_batchwise_finished_goods(item_details)
		else:
			self.doc.append("items", item_details)

	def get_finished_good_warehouse(self, item_code):
		return self.get_target_warehouse() or get_accessible_warehouse(
			*get_default_warehouses(item_code, self.doc.company)
		)

	def set_serial_nos_for_finished_good(self, item_details, existing_row=None):
		serial_nos = self.get_available_serial_nos_for_fg(item_details.item_code)
		if not serial_nos:
			if not existing_row:
				self.doc.append("items", item_details)
			return

		row = frappe._dict({"serial_nos": serial_nos[0 : cint(item_details.qty)]})

		_id = create_serial_and_batch_bundle(
			self.doc,
			row,
			frappe._dict(
				{
					"item_code": item_details.item_code,
					"warehouse": item_details.t_warehouse,
				}
			),
		)

		if existing_row:
			existing_row.serial_and_batch_bundle = _id
			existing_row.use_serial_batch_fields = 0
		else:
			item_details.serial_and_batch_bundle = _id
			item_details.use_serial_batch_fields = 0
			self.doc.append("items", item_details)

	def get_available_serial_nos_for_fg(self, item_code) -> list[str]:
		return frappe.get_all(
			"Serial No",
			filters={
				"item_code": item_code,
				"warehouse": ("is", "not set"),
				"status": "Inactive",
				"work_order": self.wo_doc.name,
			},
			pluck="name",
			order_by="creation asc",
		)

	def set_batchwise_finished_goods(self, item_details, existing_row=None):
		batches = get_empty_batches_based_work_order(self.doc.work_order, self.wo_doc.production_item)

		if not batches:
			if not existing_row:
				self.doc.append("items", item_details)
		else:
			self.add_batchwise_finished_good(batches, item_details, existing_row=existing_row)

	def add_batchwise_finished_good(self, batches, item_details, existing_row=None):
		qty = flt(item_details.qty)
		row = frappe._dict({"batches_to_be_consume": defaultdict(float)})
		self.update_batches_to_be_consume(batches, row, qty)
		if row.batches_to_be_consume:
			self._link_fg_bundle_and_append(item_details, row, existing_row=existing_row)
		elif not existing_row:
			self.doc.append("items", item_details)

	def _link_fg_bundle_and_append(self, item_details, row, existing_row=None):
		_id = create_serial_and_batch_bundle(
			self.doc,
			row,
			frappe._dict(
				{"item_code": self.wo_doc.production_item, "warehouse": item_details.get("t_warehouse")}
			),
		)
		if existing_row:
			existing_row.serial_and_batch_bundle = _id
			existing_row.use_serial_batch_fields = 0
		else:
			item_details["serial_and_batch_bundle"] = _id
			item_details["use_serial_batch_fields"] = 0
			self.doc.append("items", item_details)

	def update_batches_to_be_consume(self, batches, row, qty):
		qty_to_be_consumed = qty
		numbers = SerialBatchIdentity("Batch").get_number_map(list(batches))
		for batch_no, batch_qty in sorted(batches.items(), key=lambda x: numbers.get(x[0], x[0])):
			if qty_to_be_consumed <= 0 or batch_qty <= 0:
				continue
			batch_qty = min(batch_qty, qty_to_be_consumed)
			self._consume_batch(row, batch_no, batch_qty)
			qty_to_be_consumed -= batch_qty

	def _consume_batch(self, row, batch_no, batch_qty):
		row.batches_to_be_consume[batch_no] += batch_qty
		if batch_no and row.serial_nos:
			serial_nos = self.get_serial_nos_based_on_transferred_batch(batch_no, row.serial_nos)
			for sn in serial_nos[: cint(batch_qty)]:
				row.serial_nos.remove(sn)
		if "batch_details" in row:
			row.batch_details[batch_no] -= batch_qty


class ManufactureStockEntry(BaseManufactureStockEntry):
	scope_return_to_job_card = True

	def before_validate(self):
		self.set_default_warehouse()
		self.set_job_card_data()

	def before_submit(self):
		from .batch_split import BatchSplitFinishedGood

		BatchSplitFinishedGood(self.doc).process()

	def validate(self):
		self.validate_warehouse()
		self.validate_raw_materials_exists()
		self.validate_manufactured_qty()
		self.validate_qty_against_transferred_qty()
		self.check_if_operations_completed()
		self.check_duplicate_entry_for_work_order()
		self.validate_finished_good_serial_batch_for_work_order()
		self.validate_alternative_items()

	def validate_raw_materials_exists(self):
		if not self.is_raw_material_share_consumed():
			super().validate_raw_materials_exists()

	def is_raw_material_share_consumed(self):
		"""Earlier entries of the Work Order may have consumed this entry's whole-number share."""
		if not self.consumes_running_total_share:
			return False

		required_items = self.wo_doc.required_items
		return bool(required_items) and not any(self.get_wo_raw_material_qty(row) for row in required_items)

	def is_short_of_raw_material_share(self):
		"""The entry consumes less than its own share of a whole-number raw material. Read from the
		entry alone, not the Work Order's totals, so a repost gives the same answer."""
		if not self.consumes_running_total_share:
			return False

		consumed_qty, share_qty = defaultdict(float), defaultdict(float)
		for d in self.doc.items:
			if d.s_warehouse:
				consumed_qty[get_original_item(d)] += flt(d.transfer_qty)
		for row in self.wo_doc.required_items:
			if cint(frappe.get_cached_value("UOM", row.stock_uom, "must_be_whole_number")):
				share_qty[row.item_code] += self.get_wo_raw_material_entry_qty(row)

		return any(consumed_qty[item_code] < qty for item_code, qty in share_qty.items())

	@property
	def consumes_running_total_share(self):
		"""Raw materials follow the Work Order's running total, so earlier entries may consume a whole unit."""
		return bool(
			not frappe.db.get_single_value("Manufacturing Settings", "material_consumption")
			and self.takes_running_total_share
			and (self.backflush_based_on == "BOM" or self.wo_doc.skip_transfer)
		)

	def validate_finished_good_serial_batch_for_work_order(self):
		if not (
			self.doc.work_order
			and self.wo_doc
			and self.wo_doc.track_semi_finished_goods != 1
			and cint(
				frappe.db.get_single_value(
					"Manufacturing Settings", "make_serial_no_batch_from_work_order", cache=True
				)
			)
			and (self.wo_doc.has_serial_no or self.wo_doc.has_batch_no)
		):
			return

		for row in self.doc.items:
			if not row.is_finished_item:
				continue

			if self.check_invalid_serial_batch_nos_for_finished_good_item(row):
				had_selection = row.serial_no or row.batch_no or row.serial_and_batch_bundle
				self.reset_serial_batch_on_fg_row(row)
				if had_selection:
					frappe.msgprint(
						_(
							"Row {0}: Serial/Batch has been reset to values linked with Work Order {1}"
							" because the previously selected serial/batch does not belong to this Work Order."
						).format(row.idx, frappe.bold(self.doc.work_order))
					)

	def check_invalid_serial_batch_nos_for_finished_good_item(self, row) -> bool:
		if self.wo_doc.has_serial_no:
			serial_nos = get_serial_nos(row.serial_no) if row.serial_no else []
			if serial_nos:
				try:
					serial_nos = SerialBatchIdentity("Serial No").resolve(
						row.item_code, serial_nos, ignore_permissions=True
					)
				except SerialBatchNotFoundError:
					if not frappe.flags.mute_messages:
						frappe.clear_last_message()
					return True
			if not serial_nos and row.serial_and_batch_bundle:
				serial_nos = get_serial_nos_from_bundle(row.serial_and_batch_bundle)
			if serial_nos:
				valid_serial_nos = frappe.get_all(
					"Serial No",
					filters={
						"name": ("in", serial_nos),
						"item_code": row.item_code,
						"work_order": self.doc.work_order,
					},
					pluck="name",
				)
				return bool(set(serial_nos) - set(valid_serial_nos))
			else:
				return True

		if self.wo_doc.has_batch_no:
			batch_nos = [row.batch_no] if row.batch_no else []
			if not batch_nos and row.serial_and_batch_bundle:
				batch_nos = list(get_batches_from_bundle(row.serial_and_batch_bundle).keys())
			if batch_nos:
				valid_batch_nos = frappe.get_all(
					"Batch",
					filters={"name": ("in", batch_nos), "reference_name": self.doc.work_order},
					pluck="name",
				)
				return bool(set(batch_nos) - set(valid_batch_nos))
			else:
				return True

	def reset_serial_batch_on_fg_row(self, row):
		# Runs before validate_item sets the conversion factor.
		conversion_factor = flt(row.conversion_factor) or (
			get_conversion_factor(row.item_code, row.uom)["conversion_factor"] if row.uom else 1
		)
		stock_qty = flt(flt(row.qty) * conversion_factor, row.precision("transfer_qty"))
		item_details = frappe._dict(
			{
				"item_code": row.item_code,
				"t_warehouse": row.t_warehouse,
				"qty": stock_qty,
			}
		)

		row.serial_no = None
		row.batch_no = None
		row.serial_and_batch_bundle = None

		if self.wo_doc.has_serial_no:
			self.set_serial_nos_for_finished_good(item_details, existing_row=row)
		elif self.wo_doc.has_batch_no:
			self.set_batchwise_finished_goods(item_details, existing_row=row)

	def set_job_card_data(self):
		if self.doc.job_card and not self.doc.work_order:
			data = frappe.db.get_value(
				"Job Card",
				self.doc.job_card,
				["for_quantity", "work_order", "bom_no", "semi_fg_bom"],
				as_dict=1,
			)
			self.doc.fg_completed_qty = data.for_quantity
			self.doc.work_order = data.work_order
			self.doc.from_bom = 1
			self.doc.bom_no = data.semi_fg_bom or data.bom_no

	def validate_component_and_quantities(self):
		if not frappe.db.get_single_value("Manufacturing Settings", "validate_components_quantities_per_bom"):
			return

		consumes_transferred_qty = self.backflush_based_on == "Material Transferred for Manufacture" and not (
			self.wo_doc and self.wo_doc.skip_transfer
		)
		if not self.doc.fg_completed_qty or consumes_transferred_qty:
			return

		# an entry left without raw materials by earlier entries may still owe one per the BOM
		rm_items = [item for item in self.doc.items if item.s_warehouse]
		if not rm_items and not self.consumes_running_total_share:
			return

		# continuous consumption takes each entry's share of what is unconsumed, not of the running total
		get_qty = (
			None
			if frappe.db.get_single_value("Manufacturing Settings", "material_consumption")
			else self.get_bom_component_qty
		)
		_check_bom_component_qty(
			self.doc, get_bom_items(self.doc.bom_no, self.doc.use_multi_level_bom), get_qty
		)

	@property
	def takes_running_total_share(self):
		"""A semi-finished goods entry consumes per its Job Card, not per the Work Order's running total."""
		return bool(self.wo_doc) and not self.wo_doc.track_semi_finished_goods

	def get_bom_component_qty(self, bom_item):
		"""Qty a BOM item must have: a whole-number item's share of the running total at the BOM qty."""
		is_whole_number = cint(frappe.get_cached_value("UOM", bom_item.stock_uom, "must_be_whole_number"))
		required_items = (
			[row for row in self.wo_doc.required_items if row.item_code == bom_item.item_code]
			if self.takes_running_total_share and is_whole_number
			else []
		)
		required_qty = sum(flt(row.required_qty) for row in required_items)
		if not required_qty:
			return ceil_qty_if_uom_has_whole_number(
				bom_item.qty * flt(self.doc.fg_completed_qty), bom_item.stock_uom
			)
		# the BOM qty, not the Work Order's editable one, split over the item's Work Order rows
		return sum(
			self.get_wo_raw_material_qty(row, bom_item.qty * flt(row.required_qty) / required_qty)
			for row in required_items
		)

	def validate_work_order(self):
		if not self.doc.work_order:
			frappe.throw(_("Work Order is mandatory"))

	def validate_manufactured_qty(self):
		"""Without fg_completed_qty, submit never updates or validates the work order's produced qty."""
		if not self.wo_doc or self.wo_doc.track_semi_finished_goods:
			return

		if not self.doc.fg_completed_qty:
			frappe.throw(_("For Quantity (Manufactured Qty) is mandatory"), ManufacturedQtyMandatoryError)

	def validate_qty_against_transferred_qty(self):
		"""Once material is transferred to the Work Order, refuse to manufacture more than it covers,
		so BOM backflush does not take other orders' stock from the shared WIP warehouse."""
		wo = self.wo_doc
		if (
			not wo
			or wo.skip_transfer
			or wo.track_semi_finished_goods
			or wo.transfer_material_against == "Job Card"
			or not flt(wo.material_transferred_for_manufacturing)
		):
			return

		allowance_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)
		# lock on submit so concurrent Manufacture entries see each other's produced qty
		is_submitting = self.doc.docstatus == 1
		if is_submitting and wo.production_plan:
			# plan row before Work Order, the order update_work_order_qty locks them in
			ProductionPlanWorkOrderQuantities(wo.production_plan).lock_plan_row(wo)

		transferred_qty, produced_qty, process_loss_qty = frappe.db.get_value(
			"Work Order",
			wo.name,
			["material_transferred_for_manufacturing", "produced_qty", "process_loss_qty"],
			for_update=is_submitting,
		)
		precision = self.doc.precision("fg_completed_qty")
		allowed_qty = flt(
			flt(transferred_qty)
			+ flt(wo.qty) * allowance_percentage / 100
			- flt(produced_qty)
			- flt(process_loss_qty),
			precision,
		)
		if flt(self.doc.fg_completed_qty, precision) > allowed_qty:
			frappe.throw(
				_(
					"For Quantity ({0}) cannot be more than {1}, the qty transferred to Work Order {2} that is not yet produced."
				).format(
					flt(self.doc.fg_completed_qty, precision),
					allowed_qty,
					get_link_to_form("Work Order", self.doc.work_order),
				)
			)

	def check_if_operations_completed(self):
		"""Require operation (job card) completion before manufacture, so operating costs are captured."""
		if not self.wo_doc or self.wo_doc.track_semi_finished_goods:
			return

		allowance_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)
		total_completed_qty = (
			flt(self.doc.fg_completed_qty) + flt(self.wo_doc.produced_qty) + flt(self.wo_doc.process_loss_qty)
		)
		precision = self.doc.precision("fg_completed_qty")

		for row in self.wo_doc.operations:
			allowed_qty = (
				row.completed_qty
				+ row.process_loss_qty
				+ get_upstream_process_loss(self.wo_doc, row)
				+ (allowance_percentage / 100 * row.completed_qty)
			)
			if flt(total_completed_qty, precision) > flt(allowed_qty, precision):
				self.throw_operations_not_complete_error(row, total_completed_qty)

	def throw_operations_not_complete_error(self, operation_row, total_completed_qty):
		job_card = frappe.db.get_value(
			"Job Card",
			{"operation_id": operation_row.name, "docstatus": ("<", 2), "is_corrective_job_card": 0},
			"name",
		)
		if not job_card:
			frappe.throw(
				_("Work Order {0}: Job Card not found for the operation {1}").format(
					self.doc.work_order, operation_row.operation
				)
			)

		frappe.throw(
			_(
				"Row #{0}: Operation {1} is not completed for {2} qty of finished goods in Work Order {3}. Please update operation status via Job Card {4}."
			).format(
				operation_row.idx,
				bold(operation_row.operation),
				bold(total_completed_qty),
				get_link_to_form("Work Order", self.doc.work_order),
				get_link_to_form("Job Card", job_card),
			),
			OperationsNotCompleteError,
		)

	def check_duplicate_entry_for_work_order(self):
		"""Block another manufacture entry once existing entries already cover the work order qty plus allowance."""
		if not self.wo_doc or self.wo_doc.track_semi_finished_goods:
			return

		other_entries = frappe.get_all(
			"Stock Entry",
			filters={
				"work_order": self.doc.work_order,
				"purpose": self.doc.purpose,
				"docstatus": ["!=", 2],
				"name": ["!=", self.doc.name],
			},
			pluck="name",
		)
		if not other_entries:
			return

		allowance_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)
		allowed_qty = flt(self.wo_doc.qty) + (allowance_percentage / 100 * flt(self.wo_doc.qty))
		if self.get_fg_qty_already_entered(other_entries) >= allowed_qty:
			frappe.throw(
				_("Stock Entries already created for Work Order {0}: {1}").format(
					self.doc.work_order, ", ".join(other_entries)
				),
				DuplicateEntryForWorkOrderError,
			)

	def get_fg_qty_already_entered(self, other_entries):
		child = frappe.qb.DocType("Stock Entry Detail")
		qty = (
			frappe.qb.from_(child)
			.select(Sum(child.transfer_qty))
			.where(
				child.parent.isin(other_entries)
				& (child.item_code == self.wo_doc.production_item)
				& (child.s_warehouse.isnull() | (child.s_warehouse == ""))
			)
			.run()
		)[0][0]
		return flt(qty)

	def add_items(self):
		self.add_raw_materials()
		self.set_process_loss_qty()
		self.add_finished_goods()
		self.add_secondary_items()
		self.add_additional_cost()
		self.add_secondary_items_from_job_card()

	def add_raw_materials(self):
		if not self.wo_doc:
			# nothing was transferred or consumed for a standalone entry, so follow the BOM
			self.add_raw_materials_based_on_work_order()
			return

		if self.doc.is_rm_cost_from_consumption_entries():
			return

		if not frappe.db.get_single_value("Manufacturing Settings", "material_consumption"):
			if self.backflush_based_on == "BOM" or self.wo_doc.skip_transfer:
				self.add_raw_materials_based_on_work_order()
			else:
				self.add_raw_materials_based_on_transfer()
		elif self.backflush_based_on == "BOM":
			self.add_unconsumed_raw_materials()
		else:
			self.add_raw_materials_based_on_transfer()

	def add_unconsumed_raw_materials(self):
		wo = self.wo_doc
		if not wo:
			return
		work_order_qty = flt(wo.material_transferred_for_manufacturing) or flt(wo.qty)
		wo_qty_to_produce = work_order_qty - flt(wo.produced_qty) - flt(wo.process_loss_qty)
		alternative_items = self.get_alternative_items(wo.get("required_items"))
		for item in wo.get("required_items"):
			self._append_unconsumed_item(item, wo, wo_qty_to_produce, alternative_items)

	def _append_unconsumed_item(self, item, wo, wo_qty_to_produce, alternative_items):
		wo_item_qty = flt(item.transferred_qty) or flt(item.required_qty)
		wo_qty_unconsumed = wo_item_qty - flt(item.consumed_qty)
		bom_qty_per_unit = flt(item.required_qty) / flt(wo.qty)
		req_qty_each = min(wo_qty_unconsumed / (wo_qty_to_produce or 1), bom_qty_per_unit)
		qty = req_qty_each * flt(self.doc.fg_completed_qty)
		if qty <= 0:
			return
		item_args = self.get_item_dict(item)
		item_args.update(
			{
				"conversion_factor": 1,
				"s_warehouse": wo.wip_warehouse or item.source_warehouse,
				"uom": item.stock_uom,
				"qty": ceil_qty_if_uom_has_whole_number(qty, item.stock_uom),
			}
		)
		item_args["transfer_qty"] = item_args["qty"]
		self.append_raw_material_with_alternatives(item_args, alternative_items.get(item.item_code))

	def add_raw_materials_based_on_work_order(self):
		bom_items = (
			self.wo_doc.get("required_items")
			if self.wo_doc
			else get_bom_items(self.doc.bom_no, self.doc.use_multi_level_bom)
		)
		alternative_items = self.get_alternative_items(bom_items)
		for row in bom_items:
			self._append_wo_raw_material(row, alternative_items)

	def _append_wo_raw_material(self, row, alternative_items):
		item_args = self.get_item_dict(row)
		item_args.update(
			{
				"conversion_factor": 1,
				"item_group": row.get("item_group"),
				"s_warehouse": self._resolve_rm_warehouse(row),
				"uom": row.stock_uom,
			}
		)
		item_args["qty"] = (
			self.get_wo_raw_material_qty(row)
			if self.wo_doc
			else ceil_qty_if_uom_has_whole_number(
				flt(row.qty) * flt(self.doc.fg_completed_qty), row.stock_uom
			)
		)
		if not item_args["qty"]:
			# earlier entries already consumed the whole unit
			return
		item_args["transfer_qty"] = item_args["qty"]
		self.append_raw_material_with_alternatives(item_args, alternative_items.get(row.item_code))

	def get_wo_raw_material_qty(self, row, qty_per_unit=None):
		"""For a whole number UOM, round up the running total of the order's Manufacture entries
		and take what earlier entries did not consume, so partial entries do not consume a whole unit each.
		Never more than this entry's own share: a shortfall of earlier entries is not taken."""
		if qty_per_unit is None:
			qty_per_unit = row.required_qty / self.wo_doc.qty
		fg_completed_qty = flt(self.doc.fg_completed_qty)
		entry_qty = self.get_wo_raw_material_entry_qty(row, qty_per_unit)
		is_whole_number = cint(frappe.get_cached_value("UOM", row.stock_uom, "must_be_whole_number"))
		if self.doc.purpose != "Manufacture" or not is_whole_number:
			return entry_qty

		done_qty = flt(self.wo_doc.produced_qty) + flt(self.wo_doc.process_loss_qty)
		total_qty = ceil_qty_if_uom_has_whole_number(
			qty_per_unit * (done_qty + fg_completed_qty), row.stock_uom
		)
		consumed_qty = flt(row.consumed_qty) - flt(row.returned_qty)
		return min(max(ceil(flt(total_qty - consumed_qty, 9)), 0), entry_qty)

	def get_wo_raw_material_entry_qty(self, row, qty_per_unit=None):
		"""This entry's own share of a Work Order raw material, rounded up for a whole number UOM."""
		if qty_per_unit is None:
			qty_per_unit = row.required_qty / self.wo_doc.qty
		return ceil_qty_if_uom_has_whole_number(qty_per_unit * flt(self.doc.fg_completed_qty), row.stock_uom)

	def _resolve_rm_warehouse(self, row):
		if self.wo_doc and not self.wo_doc.uses_wip_warehouse:
			return row.get("source_warehouse")
		if self.doc.from_warehouse:
			return self.doc.from_warehouse
		if self.wo_doc and self.wo_doc.from_wip_warehouse:
			return self.wo_doc.wip_warehouse
		if s_warehouse := frappe.get_cached_value("BOM", self.doc.bom_no, "default_source_warehouse"):
			return s_warehouse
		return row.get("source_warehouse")

	def get_alternative_items(self, bom_items):
		"""Items transferred against each BOM item, for BOM items that had an alternative transferred.

		Returns {original_item: [details]} where each detail carries the qty still available in WIP
		(transferred - returned - consumed) and the qty transferred, both in stock UOM.
		"""
		if not self.doc.work_order:
			return frappe._dict()

		item_codes_in_bom = {row.item_code for row in bom_items}
		alternative_items = frappe._dict()
		for row in self._query_transferred_items(item_codes_in_bom):
			original_item = get_original_item(row)
			if original_item not in item_codes_in_bom:
				continue

			material = frappe._dict(
				item_code=row.item_code,
				item_name=row.item_name,
				item_group=row.item_group,
				description=row.description,
				stock_uom=row.stock_uom,
				original_item=original_item if original_item != row.item_code else None,
				transferred_qty=flt(row.transferred_qty),
				available_qty=flt(row.transferred_qty),
			)
			alternative_items.setdefault(original_item, []).append(material)

		# keep only the BOM items for which an alternative was actually transferred
		alternative_items = frappe._dict(
			{
				original_item: materials
				for original_item, materials in alternative_items.items()
				if any(d.original_item for d in materials)
			}
		)
		if alternative_items:
			self._deduct_used_qty_from_alternatives(alternative_items)

		return alternative_items

	def _query_transferred_items(self, item_codes_in_bom):
		doctype = frappe.qb.DocType("Stock Entry")
		child_doc = frappe.qb.DocType("Stock Entry Detail")
		item_codes = list(item_codes_in_bom)
		return (
			frappe.qb.from_(child_doc)
			.inner_join(doctype)
			.on(child_doc.parent == doctype.name)
			.select(
				child_doc.item_code,
				child_doc.original_item,
				Max(child_doc.item_name).as_("item_name"),
				Max(child_doc.item_group).as_("item_group"),
				Max(child_doc.description).as_("description"),
				Max(child_doc.stock_uom).as_("stock_uom"),
				Sum(child_doc.transfer_qty).as_("transferred_qty"),
				Min(child_doc.idx).as_("idx"),
			)
			.where(
				(doctype.work_order == self.doc.work_order)
				& (doctype.purpose == "Material Transfer for Manufacture")
				& (doctype.is_return == 0)
				& (doctype.docstatus == 1)
				& (child_doc.t_warehouse.isnotnull())
				& (child_doc.item_code.isin(item_codes) | child_doc.original_item.isin(item_codes))
			)
			.groupby(child_doc.item_code, child_doc.original_item)
			.orderby(Min(child_doc.idx))
		).run(as_dict=1)

	def _deduct_used_qty_from_alternatives(self, alternative_items):
		materials = {
			(d.item_code, original_item): d for original_item, rows in alternative_items.items() for d in rows
		}

		doctype = frappe.qb.DocType("Stock Entry")
		child_doc = frappe.qb.DocType("Stock Entry Detail")
		query = (
			frappe.qb.from_(child_doc)
			.inner_join(doctype)
			.on(child_doc.parent == doctype.name)
			.select(child_doc.item_code, child_doc.original_item, Sum(child_doc.transfer_qty).as_("qty"))
			.where(
				(doctype.work_order == self.doc.work_order)
				& (doctype.docstatus == 1)
				& (IfNull(child_doc.s_warehouse, "") != "")
				& (
					doctype.purpose.isin(["Manufacture", "Material Consumption for Manufacture"])
					| ((doctype.purpose == "Material Transfer for Manufacture") & (doctype.is_return == 1))
				)
				& child_doc.item_code.isin(list({key[0] for key in materials}))
			)
			.groupby(child_doc.item_code, child_doc.original_item)
		)
		if self.doc.name and not self.doc.is_new():
			query = query.where(doctype.name != self.doc.name)

		for row in query.run(as_dict=1):
			if material := materials.get((row.item_code, get_original_item(row))):
				material.available_qty -= flt(row.qty)

	def append_raw_material_with_alternatives(self, item_args, materials):
		"""Split the raw material qty across the item and its alternatives in the ratio they were
		transferred, so each line consumes what actually sits in the WIP warehouse."""
		if not materials:
			self.doc.append("items", item_args)
			return

		available = [max(flt(d.available_qty), 0.0) for d in materials]
		if not sum(available):
			# everything transferred is already used up (overproduction), keep the transferred ratio
			available = [max(flt(d.transferred_qty), 0.0) for d in materials]

		total = sum(available)
		if not total:
			self.doc.append("items", item_args)
			return

		precision = frappe.get_precision("Stock Entry Detail", "qty")
		pending_qty = flt(item_args["qty"])
		last_idx = max(idx for idx, qty in enumerate(available) if qty)
		for idx, material in enumerate(materials):
			if not available[idx]:
				continue

			if idx == last_idx:
				qty = pending_qty
			else:
				qty = ceil_qty_if_uom_has_whole_number(
					flt(flt(item_args["qty"]) * available[idx] / total, precision), material.stock_uom
				)
				qty = min(qty, pending_qty)

			pending_qty -= qty
			if flt(qty, precision) <= 0:
				continue

			row = item_args.copy()
			if material.original_item:
				row.update(
					{
						"item_code": material.item_code,
						"item_name": material.item_name,
						"item_group": material.item_group,
						"description": material.description,
						"stock_uom": material.stock_uom,
						"uom": material.stock_uom,
						"conversion_factor": 1,
						"original_item": material.original_item,
						"allow_alternative_item": 1,
					}
				)

			row["qty"] = flt(qty, precision)
			row["transfer_qty"] = row["qty"]
			self.doc.append("items", row)

	def add_raw_materials_based_on_transfer(self):
		self.prepare_available_materials_based_on_transfer()
		transferred_qty = flt(self.wo_doc.material_transferred_for_manufacturing)
		pending_qty_to_mfg = (
			transferred_qty - flt(self.wo_doc.produced_qty) - flt(self.wo_doc.process_loss_qty)
		)
		fg_completed_qty = flt(self.doc.fg_completed_qty)
		precision = self.doc.precision("fg_completed_qty")
		if not self.doc.get("is_return") and (
			flt(pending_qty_to_mfg, precision) <= 0 or not fg_completed_qty
		):
			return

		for material in self.available_materials.values():
			pending_qty, covered_qty = self.get_material_pending_qty(
				material, transferred_qty, pending_qty_to_mfg
			)
			if flt(covered_qty - fg_completed_qty, precision) <= 0:
				# an entry for all that is pending consumes what is left
				pending_qty = fg_completed_qty
			self._append_transfer_based_rm(material, pending_qty)

	def get_material_pending_qty(self, material, transferred_qty, pending_qty_to_mfg):
		"""Qty the material left in WIP is for, and the part of it that is ready to manufacture."""
		if self.wo_doc.transfer_material_against == "Job Card":
			pending_qty = self.get_job_card_material_pending_qty(material, transferred_qty)
			return pending_qty, pending_qty

		# a material is only covered by the entries that consumed it
		pending_qty = transferred_qty - sum(material.consumed_for.values())
		return pending_qty, min(pending_qty_to_mfg, pending_qty)

	def get_job_card_material_pending_qty(self, material, transferred_qty):
		"""The Work Order's transferred qty follows the completed operations, not the moved material,
		so use the item's moved share of its required qty, over its alternatives and warehouses."""
		item_code = material.original_item or material.item_code
		consumed_for = {}
		for row in self.available_materials.values():
			if (row.original_item or row.item_code) == item_code:
				consumed_for.update(row.consumed_for)

		# material moved in excess is spread over the order qty
		transferred_for_qty = min(
			self.get_material_transferred_for_qty(item_code), max(flt(self.wo_doc.qty), transferred_qty)
		)
		return transferred_for_qty - sum(consumed_for.values())

	def get_material_transferred_for_qty(self, item_code):
		"""Finished goods qty the item moved to WIP is for, as its share of the required qty."""
		required_qty = sum(
			flt(d.required_qty) for d in self.wo_doc.required_items if d.item_code == item_code
		)
		if not required_qty:
			return flt(self.wo_doc.qty)

		return self.transferred_qty_by_item[item_code] * flt(self.wo_doc.qty) / required_qty

	@cached_property
	def transferred_qty_by_item(self):
		qty = defaultdict(float)
		for row in self._transfer_entries:
			qty[row.original_item or row.item_code] += flt(row.transfer_qty)

		for row in getattr(self, "_consumption_entries", None) or []:
			if row.purpose == "Material Transfer for Manufacture" and row.job_card:
				qty[row.original_item or row.item_code] -= flt(row.transfer_qty)

		return qty

	def _append_transfer_based_rm(self, row, pending_qty_to_mfg):
		item_args = self.get_item_dict(row)
		if row.original_item:
			item_args["original_item"] = row.original_item
		is_return = self.doc.get("is_return")
		# drop float noise only, so 7.000000000000001 is not ceiled to 8 and 0.004 still is to 1
		qty = (
			row.qty
			if is_return
			else flt(flt(row.qty) * flt(self.doc.fg_completed_qty) / pending_qty_to_mfg, 9)
		)
		item_args["qty"] = ceil_qty_if_uom_has_whole_number(qty, row.uom)
		item_args["transfer_qty"] = item_args["qty"]
		if not flt(item_args["qty"], frappe.get_precision("Stock Entry Detail", "qty")):
			return
		if is_return:
			item_args["s_warehouse"], item_args["t_warehouse"] = row.s_warehouse, row.t_warehouse
		else:
			item_args["t_warehouse"], item_args["s_warehouse"] = None, row.warehouse
		if row.serial_nos or row.batches:
			self.assign_serial_batches_to_materials(item_args, row, item_args["qty"])
		else:
			self.doc.append("items", item_args)

	def assign_serial_batches_to_materials(self, item_args, row, qty):
		if row.serial_nos:
			self._append_with_serial_nos(item_args, row, qty)
			return

		row.batches = self.get_batches_to_consume(row, item_args["qty"])
		if len(row.batches) == 1:
			self._append_with_single_batch(item_args, row)
		elif row.batches:
			self.split_items_based_on_batches(qty, item_args, row)

	def get_batches_to_consume(self, row, qty):
		"""Batch qty not reserved by other vouchers when it covers the qty, else the transferred batches."""
		if not frappe.get_single_value("Stock Settings", "enable_stock_reservation"):
			return row.batches

		unreserved_qty = self.get_unreserved_batch_qty(row)
		batches = {
			batch_no: min(batch_qty, unreserved_qty[batch_no])
			for batch_no, batch_qty in row.batches.items()
			if batch_qty > 0 and batch_no in unreserved_qty
		}
		precision = frappe.get_precision("Stock Entry Detail", "qty")
		if flt(sum(batches.values()), precision) >= flt(qty, precision):
			return batches

		return row.batches

	def get_unreserved_batch_qty(self, row):
		batches = get_auto_batch_nos(
			frappe._dict(
				item_code=row.item_code,
				warehouse=row.warehouse,
				batch_no=list(row.batches),
				posting_date=self.doc.posting_date,
				posting_time=self.doc.posting_time,
				ignore_voucher_nos=self.work_order_reservations,
			)
		)
		return {batch.batch_no: batch.qty for batch in batches}

	@cached_property
	def work_order_reservations(self):
		return frappe.get_all(
			"Stock Reservation Entry",
			filters={"voucher_type": "Work Order", "voucher_no": self.doc.work_order, "docstatus": 1},
			pluck="name",
		)

	def _append_with_serial_nos(self, item_args, row, qty):
		if serial_nos := row.serial_nos[: cint(qty)]:
			item_args["serial_no"] = "\n".join(
				SerialBatchIdentity("Serial No").get_numbers(item_args["item_code"], serial_nos)
			)
		if not item_args.get("uom"):
			item_args["uom"] = row.stock_uom
		item_args["use_serial_batch_fields"] = 1
		self.doc.append("items", item_args)

	def _append_with_single_batch(self, item_args, row):
		item_args["batch_no"] = next(iter(row.batches.keys()))
		if not item_args.get("uom"):
			item_args["uom"] = row.stock_uom
		item_args["use_serial_batch_fields"] = 1
		self.doc.append("items", item_args)

	def split_items_based_on_batches(self, qty, item_args, row):
		for batch_no, batch_qty in row.batches.items():
			if qty <= 0:
				return
			if batch_qty > 0:
				qty = self._append_batch_split_item(item_args, row, batch_no, batch_qty, qty)

	def _append_batch_split_item(self, item_args, row, batch_no, batch_qty, qty):
		if batch_qty >= qty:
			item_args["qty"], qty = qty, 0
		else:
			item_args["qty"] = batch_qty
			qty -= batch_qty
		row.batches[batch_no] -= batch_qty
		if not item_args.get("uom"):
			item_args["uom"] = row.stock_uom
		item_args["batch_no"] = batch_no
		item_args["transfer_qty"] = item_args["qty"]
		item_args["use_serial_batch_fields"] = 1
		self.doc.append("items", item_args)
		return qty

	def prepare_available_materials_based_on_transfer(self):
		self.available_materials = frappe._dict()
		self._transfer_entries = self.get_transfer_entries()
		if not self._transfer_entries:
			return

		self.add_materials_from_transfer()
		self._consumption_entries = self.get_consumption_entries()
		if not self._consumption_entries:
			return

		self.remove_consumed_materials_from_available()

	def return_available_materials_in_source_wh(self):
		for row in self.doc.items:
			row.s_warehouse, row.t_warehouse = row.t_warehouse, row.s_warehouse

	def get_transfer_entries(self):
		stock_entry = frappe.qb.DocType("Stock Entry")
		stock_entry_detail = frappe.qb.DocType("Stock Entry Detail")

		query = (
			frappe.qb.from_(stock_entry)
			.inner_join(stock_entry_detail)
			.on(stock_entry.name == stock_entry_detail.parent)
			.select(stock_entry_detail.star)
			.where(
				(stock_entry.work_order == self.doc.work_order)
				& (stock_entry.purpose == "Material Transfer for Manufacture")
				& (stock_entry.is_return == 0)
				& (stock_entry.docstatus == 1)
			)
			.orderby(stock_entry.creation)
			.orderby(stock_entry.name)
			.orderby(stock_entry_detail.idx)
		)
		return self.filter_job_card_return(query, stock_entry).run(as_dict=1)

	def filter_job_card_return(self, query, stock_entry):
		if self.scope_return_to_job_card and self.doc.get("is_return") and self.doc.job_card:
			return query.where(stock_entry.job_card == self.doc.job_card)

		return query

	def add_materials_from_transfer(self):
		sabb_details = self.get_sabb_details(self._transfer_entries)
		for row in self._transfer_entries:
			row.warehouse = row.t_warehouse
			key = (row.item_code, row.warehouse, row.original_item or None)
			if key not in self.available_materials:
				self.available_materials[key] = frappe._dict(
					row,
					qty=0.0,
					uom=row.stock_uom,
					conversion_factor=1,
					serial_nos=[],
					batches=defaultdict(float),
					consumed_for={},
				)

			self.available_materials[key].qty += flt(row.transfer_qty)

			if row.serial_and_batch_bundle:
				material = self.available_materials[key]
				details = sabb_details[row.serial_and_batch_bundle]
				material.serial_nos.extend(details.serial_nos)
				for batch_no, qty in details.batches.items():
					material.batches[batch_no] += qty

	def get_consumption_entries(self):
		stock_entry = frappe.qb.DocType("Stock Entry")
		stock_entry_detail = frappe.qb.DocType("Stock Entry Detail")

		query = (
			frappe.qb.from_(stock_entry)
			.inner_join(stock_entry_detail)
			.on(stock_entry.name == stock_entry_detail.parent)
			.select(
				stock_entry_detail.star,
				stock_entry.fg_completed_qty,
				stock_entry.purpose,
				stock_entry.job_card,
			)
			.where(
				(stock_entry.work_order == self.doc.work_order)
				& (IfNull(stock_entry_detail.s_warehouse, "") != "")
				& (
					stock_entry.purpose.isin(["Manufacture", "Material Consumption for Manufacture"])
					| (
						(stock_entry.purpose == "Material Transfer for Manufacture")
						& (stock_entry.is_return == 1)
					)
				)
				& (stock_entry.docstatus == 1)
			)
			.orderby(stock_entry_detail.idx)
		)
		return self.filter_job_card_return(query, stock_entry).run(as_dict=1)

	def remove_consumed_materials_from_available(self):
		sabb_details = self.get_sabb_details(self._consumption_entries)
		for row in self._consumption_entries:
			row.warehouse = row.s_warehouse
			buckets = self._get_available_buckets(row)
			if not buckets:
				continue

			available_qty = [bucket.qty for bucket in buckets]
			if row.serial_and_batch_bundle:
				self._deduct_consumed_serial_batch(buckets, sabb_details[row.serial_and_batch_bundle])
			else:
				self._deduct_consumed_qty(buckets, flt(row.transfer_qty))

			if row.purpose != "Material Transfer for Manufacture":
				for bucket, qty in zip(buckets, available_qty, strict=True):
					if bucket.qty != qty:
						bucket.consumed_for[row.parent] = flt(row.fg_completed_qty)

	def _get_available_buckets(self, row):
		"""Use exact attribution when present; otherwise drain the direct item first."""
		key = (row.item_code, row.warehouse, row.original_item or None)
		if row.original_item and key in self.available_materials:
			return [self.available_materials[key]]

		buckets = [self.available_materials[key]] if key in self.available_materials else []
		buckets.extend(
			bucket
			for material_key, bucket in self.available_materials.items()
			if material_key[:2] == key[:2] and material_key != key
		)
		return buckets

	def _deduct_consumed_qty(self, buckets, consumed_qty):
		for bucket in buckets[:-1]:
			deducted = min(max(flt(bucket.qty), 0.0), consumed_qty)
			bucket.qty -= deducted
			consumed_qty -= deducted
		buckets[-1].qty -= consumed_qty

	def _deduct_consumed_serial_batch(self, buckets, details):
		if details.serial_nos:
			self._deduct_consumed_serial_nos(buckets, details.serial_nos)
		elif details.batches:
			for batch_no, qty in details.batches.items():
				self._deduct_consumed_batch_qty(buckets, batch_no, qty)

	def _deduct_consumed_serial_nos(self, buckets, serial_nos):
		for serial_no in serial_nos:
			bucket = next(
				(bucket for bucket in buckets if bucket.serial_nos and serial_no in bucket.serial_nos),
				buckets[-1],
			)
			bucket.serial_nos.remove(serial_no)
			bucket.qty -= 1

	def _deduct_consumed_batch_qty(self, buckets, batch_no, consumed_qty):
		holders = [bucket for bucket in buckets if bucket.batches and batch_no in bucket.batches]
		if not holders:
			holders = buckets[-1:]
		for bucket in holders[:-1]:
			deducted = min(max(flt(bucket.batches[batch_no]), 0.0), consumed_qty)
			bucket.batches[batch_no] -= deducted
			bucket.qty -= deducted
			consumed_qty -= deducted
		holders[-1].batches[batch_no] -= consumed_qty
		holders[-1].qty -= consumed_qty

	def add_additional_cost(self):
		if not self.wo_doc:
			return

		add_additional_cost(self.doc, self.wo_doc)

	def add_secondary_items_from_job_card(self):
		if not self.wo_doc:
			return

		secondary_items = self.get_secondary_items_from_job_card()
		bom_rows = self.get_bom_secondary_item_details(secondary_items)
		precision = frappe.get_precision("Stock Entry Detail", "qty")
		for row in secondary_items:
			row.qty = flt(ceil_qty_if_uom_has_whole_number(row.stock_qty, row.stock_uom), precision)
			if row.qty <= 0:
				continue

			row.uom = row.uom or row.stock_uom
			row.transfer_qty = row.qty
			row.s_warehouse = None
			row.t_warehouse = self.get_secondary_item_warehouse(row.secondary_item_type)
			bom_row = bom_rows.get(row.bom_secondary_item, frappe._dict())
			row.valuation_type = bom_row.get("valuation_type")
			if row.valuation_type == "Manual":
				row.set_basic_rate_manually = 1
				row.basic_rate = get_manual_secondary_rate(bom_row)
			row.secondary_item_type = row.get("secondary_item_type")

			self.doc.append("items", row)

	def set_manual_secondary_rates_from_bom(self, rows):
		"""Set Manual secondary rows to the rate of the BOM row they were mapped from."""
		manual_rows = [d for d in rows if d.valuation_type == "Manual" and d.bom_secondary_item]
		bom_rows = self.get_bom_secondary_item_details(manual_rows)
		for d in manual_rows:
			if bom_row := bom_rows.get(d.bom_secondary_item):
				d.basic_rate = get_manual_secondary_rate(bom_row)

	def get_bom_secondary_item_details(self, secondary_items) -> dict:
		names = [row.bom_secondary_item for row in secondary_items if row.bom_secondary_item]
		if not names:
			return {}

		return {
			row.name: row
			for row in frappe.get_all(
				"BOM Secondary Item",
				filters={"name": ("in", names)},
				fields=["name", "valuation_type", "base_cost", "stock_qty"],
			)
		}

	def get_bom_secondary_items(self):
		"""Skip the BOM estimate of a secondary item whose actual qty the Job Cards recorded."""
		recorded = {(row.item_code, row.secondary_item_type) for row in self.get_job_card_secondary_items()}
		return [
			row
			for row in super().get_bom_secondary_items()
			if (row.item_code, row.secondary_item_type) not in recorded
		]

	def get_job_card_secondary_items(self):
		if not self.wo_doc or not self.wo_doc.operations:
			return []
		return get_secondary_items_from_job_card(self.doc.work_order, self.doc.job_card)

	def get_secondary_items_from_job_card(self):
		secondary_items = self.get_job_card_secondary_items()
		if not secondary_items:
			return []
		pending_qty = self._get_pending_secondary_qty()
		# overproduction past the Job Card's completed qty has no recorded output left
		if flt(pending_qty, self.doc.precision("fg_completed_qty")) <= 0:
			return []

		used_secondary_items = self.get_used_secondary_items()
		self._adjust_secondary_item_qtys(secondary_items, used_secondary_items, pending_qty)
		return secondary_items

	def _get_pending_secondary_qty(self):
		if self.doc.job_card:
			return flt(self.doc.fg_completed_qty)
		# completed qty leaves out the unbooked job card loss that For Quantity includes
		return (
			flt(self.get_completed_job_card_qty())
			- flt(self.wo_doc.produced_qty)
			+ flt(self.doc.get_pending_process_loss_qty())
		)

	def _adjust_secondary_item_qtys(self, secondary_items, used_secondary_items, pending_qty):
		# the part made past the Job Card's completed qty has no recorded output
		covered_qty = min(flt(self.doc.fg_completed_qty), flt(pending_qty))
		for row in secondary_items:
			row.stock_qty -= flt(used_secondary_items.get(get_secondary_item_key(row)))
			row.stock_qty = row.stock_qty * covered_qty / flt(pending_qty)

	def get_used_secondary_items(self):
		data = self._query_used_secondary_items()
		used_secondary_items = defaultdict(float)
		for row in data:
			used_secondary_items[get_secondary_item_key(row)] += row.qty
		return used_secondary_items

	def _query_used_secondary_items(self):
		se = frappe.qb.DocType("Stock Entry")
		sed = frappe.qb.DocType("Stock Entry Detail")
		query = (
			frappe.qb.from_(se)
			.inner_join(sed)
			.on(sed.parent == se.name)
			.select(
				sed.item_code,
				sed.secondary_item_type,
				sed.valuation_type,
				sed.qty,
				sed.bom_secondary_item,
			)
			.where(
				(se.work_order == self.doc.work_order)
				& ((sed.secondary_item_type.isnotnull()) | (Coalesce(sed.valuation_type, "") != ""))
				& (se.docstatus == 1)
				& (se.purpose.isin(["Repack", "Manufacture"]))
			)
		)
		if self.doc.job_card:
			query = query.where(se.job_card == self.doc.job_card)

		return query.run(as_dict=1)

	def get_completed_job_card_qty(self):
		return flt(min([d.completed_qty for d in self.wo_doc.operations]))

	def get_sabb_details(self, rows):
		"""Return serial nos and batch qty per bundle of the given rows."""
		details = defaultdict(lambda: frappe._dict(serial_nos=[], batches=defaultdict(float)))
		bundles = {row.serial_and_batch_bundle for row in rows if row.serial_and_batch_bundle}
		if not bundles:
			return details

		sabb_entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": ("in", list(bundles)), "docstatus": 1, "is_cancelled": 0},
			fields=["parent", "serial_no", "batch_no", "qty"],
			order_by="idx",
		)

		for row in sabb_entries:
			if row.serial_no:
				details[row.parent].serial_nos.append(row.serial_no)
			else:
				details[row.parent].batches[row.batch_no] += abs(row.qty)

		return details

	def on_submit(self):
		self.update_job_card_and_work_order()

	def on_cancel(self):
		self.update_job_card_and_work_order()

	def update_job_card_and_work_order(self):
		if self.doc.job_card:
			self._update_job_card_on_manufacture()
		if self.doc.work_order:
			self._update_work_order_on_manufacture()

	def _update_job_card_on_manufacture(self):
		job_doc = frappe.get_doc("Job Card", self.doc.job_card)
		job_doc.set_consumed_qty_in_job_card_item(self.doc)
		job_doc.set_manufactured_qty()
		job_doc.update_work_order()

	def _update_work_order_on_manufacture(self):
		self._validate_work_order()
		if self.doc.fg_completed_qty:
			self.wo_doc.run_method("update_work_order_qty")
		self.wo_doc.run_method("update_status")
		if self.doc.fg_completed_qty:
			self.wo_doc.run_method("update_planned_qty")
		if not self.wo_doc.operations:
			self.wo_doc.set_actual_dates()


class RepackStockEntry(BaseManufactureStockEntry):
	def before_validate(self):
		self.set_default_warehouse()

	def before_submit(self):
		from .batch_split import BatchSplitFinishedGood

		BatchSplitFinishedGood(self.doc).process()

	def validate(self):
		self.validate_raw_materials_exists()

	def validate_fg_conversion(self):
		if not self.doc.is_fg_conversion:
			return

		if not frappe.db.get_single_value("Manufacturing Settings", "allow_alternative_finished_goods"):
			frappe.throw(
				_(
					"Enable 'Allow Alternative Finished Goods' in Manufacturing Settings to make a finished good conversion entry."
				)
			)

		if not self.wo_doc:
			frappe.throw(_("Work Order is mandatory for a finished good conversion entry."))

		self._validate_work_order()
		self.validate_alternative_finished_goods()
		self.validate_conversion_qty()

	def validate_alternative_finished_goods(self):
		production_item = self.wo_doc.production_item
		alternative_items = get_alternative_finished_goods(production_item)
		if not alternative_items:
			frappe.throw(
				_(
					"Please create Item Alternative records for the item {0} to change the finished item."
				).format(get_link_to_form("Item", production_item))
			)

		for row in self.doc.items:
			if row.is_finished_item and row.item_code not in alternative_items:
				frappe.throw(
					_("Row #{0}: Item {1} is not an alternative item of the production item {2}.").format(
						row.idx, bold(row.item_code), bold(production_item)
					)
				)

	def validate_conversion_qty(self):
		production_item = self.wo_doc.production_item
		precision = self.wo_doc.precision("produced_qty")
		consumed_qty = flt(
			sum(
				flt(row.transfer_qty)
				for row in self.doc.items
				if row.s_warehouse and row.item_code == production_item
			),
			precision,
		)

		if not consumed_qty:
			frappe.throw(
				_(
					"A finished good conversion entry must consume the production item {0} of the Work Order {1}."
				).format(bold(production_item), get_link_to_form("Work Order", self.doc.work_order))
			)

		self.validate_conversion_output_qty(consumed_qty, production_item)

		is_submitting = self.doc.docstatus == 1
		available_qty = get_available_fg_qty(
			self.doc.work_order, exclude=self.doc.name, for_update=is_submitting
		)
		if consumed_qty > available_qty:
			frappe.throw(
				_(
					"The qty {0} of the item {1} to convert cannot be more than the available produced qty {2} against the Work Order {3}."
				).format(
					consumed_qty,
					bold(production_item),
					available_qty,
					get_link_to_form("Work Order", self.doc.work_order),
				)
			)

	def validate_conversion_output_qty(self, consumed_qty, production_item):
		precision = self.doc.precision("fg_completed_qty")
		output_qty = sum(flt(row.transfer_qty) for row in self.doc.items if row.is_finished_item)

		if flt(output_qty, precision) != flt(consumed_qty, precision):
			frappe.throw(
				_(
					"The total qty {0} of the alternative finished goods must be equal to the converted qty {1} of the production item {2}."
				).format(output_qty, consumed_qty, bold(production_item))
			)

	def validate_repack_entry(self):
		fg_rows = [row for row in self.doc.items if row.is_finished_item]
		fg_items = list(dict.fromkeys(row.item_code for row in fg_rows))

		if len(fg_items) > 1 and not all(row.set_basic_rate_manually for row in fg_rows):
			frappe.throw(
				_(
					"When there are multiple finished goods ({0}) in a Repack stock entry, the basic rate for all finished goods must be set manually. To set rate manually, enable the checkbox 'Set Basic Rate Manually' in the respective finished good row."
				).format(", ".join(fg_items)),
				title=_("Set Basic Rate Manually"),
			)

	def add_items(self):
		self.add_raw_materials_based_on_bom()
		self.set_process_loss_qty()
		self.add_finished_goods()
		self.add_secondary_items()

	def add_raw_materials_based_on_bom(self):
		bom_items = get_bom_items(self.doc.bom_no, self.doc.use_multi_level_bom)

		for row in bom_items:
			row.s_warehouse = self.doc.from_warehouse
			row.qty = row.qty * flt(self.doc.fg_completed_qty)
			row.transfer_qty = row.qty
			if not row.uom:
				row.uom = row.stock_uom

			self.doc.append("items", row)


class MaterialConsumptionForManufactureStockEntry(ManufactureStockEntry):
	def before_validate(self):
		self.set_default_warehouse()

	def on_cancel(self):
		validate_consumption_cancel(self.doc)
		super().on_cancel()

	def validate(self):
		self.validate_material_consumption_enabled()
		self.validate_work_order()
		self.validate_manufactured_qty()
		self.check_if_operations_completed()
		self.validate_alternative_items()

	def validate_material_consumption_enabled(self):
		# with it off, Manufacture does not account for consumption entries
		if is_skipped_step_consumption(self.doc):
			return

		if not frappe.db.get_single_value("Manufacturing Settings", "material_consumption"):
			frappe.throw(_("Material Consumption is not set in Manufacturing Settings."))

	def add_items(self):
		if self.backflush_based_on == "BOM" or not self.wo_doc or self.wo_doc.skip_transfer:
			self.add_raw_materials_based_on_work_order()
		else:
			self.add_raw_materials_based_on_transfer()


def get_production_item_details(work_order=None, bom_no=None):
	production_item = (
		frappe.get_cached_value("Work Order", work_order, "production_item")
		if work_order
		else frappe.get_cached_value("BOM", bom_no, "item")
	)
	return frappe.get_cached_value(
		"Item",
		production_item,
		["item_name", "item_group", "description", "stock_uom", "name"],
		as_dict=1,
	)


def _check_bom_component_qty(doc, bom_items, get_qty=None):
	"""Validate that stock entry items match BOM quantities. get_qty gives the qty a BOM item must have."""
	precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
	for row in bom_items:
		# Get Items rounds a whole number qty up
		row.qty = (
			get_qty(row)
			if get_qty
			else ceil_qty_if_uom_has_whole_number(row.qty * doc.fg_completed_qty, row.stock_uom)
		)
		matched_items = [
			item for item in doc.items if item.s_warehouse and get_original_item(item) == row.item_code
		]
		if matched_items:
			stock_qty = sum(flt(item.transfer_qty) for item in matched_items)
			if flt(row.qty, precision) != flt(stock_qty, precision):
				frappe.throw(
					_(
						"For the item {0}, the consumed quantity should be {1} according to the BOM {2}."
					).format(
						bold(row.item_code),
						flt(row.qty),
						get_link_to_form("BOM", doc.bom_no),
					),
					title=_("Incorrect Component Quantity"),
				)
		elif row.qty:
			frappe.throw(
				_("According to the BOM {0}, the Item '{1}' is missing in the stock entry.").format(
					get_link_to_form("BOM", doc.bom_no), bold(row.item_code)
				),
				title=_("Missing Item"),
			)


def get_original_item(row):
	"""The BOM / Work Order item a raw material row is consumed against."""
	return row.get("original_item") or row.get("item_code")


def get_bom_items(bom_no, use_multi_level_bom=None, qty=None, fetch_secondary_items=False):
	if use_multi_level_bom is None:
		use_multi_level_bom = frappe.get_cached_value("BOM", bom_no, "use_multi_level_bom")
	qty = qty or 1

	if fetch_secondary_items:
		table_name = "BOM Secondary Item"
	else:
		table_name = "BOM Explosion Item" if use_multi_level_bom else "BOM Item"

	items = _run_bom_items_query(bom_no, table_name, qty)
	return _deduplicate_bom_items(items, by_type=fetch_secondary_items)


def _run_bom_items_query(bom_no, table_name, qty):
	bom_doc = frappe.qb.DocType("BOM")
	doctype = frappe.qb.DocType(table_name)
	query = (
		frappe.qb.from_(doctype)
		.inner_join(bom_doc)
		.on(doctype.parent == bom_doc.name)
		.select(
			doctype.item_code,
			doctype.item_name,
			doctype.stock_uom,
			doctype.description,
			(doctype.stock_qty / bom_doc.quantity.as_("qty") * qty).as_("qty"),
		)
		.where((bom_doc.name == bom_no) & (bom_doc.docstatus == 1))
		.orderby(doctype.idx)
	)
	return _add_bom_table_specific_fields(query, doctype, table_name).run(as_dict=1)


def get_manual_secondary_rate(bom_row) -> float:
	"""Rate per stock unit of a Manual BOM secondary row, in the company currency."""
	return flt(bom_row.base_cost) / flt(bom_row.stock_qty) if flt(bom_row.stock_qty) else 0.0


def _add_bom_table_specific_fields(query, doctype, table_name):
	if table_name == "BOM Secondary Item":
		return query.select(
			doctype.name,
			doctype.cost_allocation_per,
			doctype.stock_qty,
			doctype.process_loss_qty,
			doctype.secondary_item_type,
			doctype.valuation_type,
			(doctype.base_cost / NullIf(doctype.stock_qty, 0)).as_("manual_rate"),
		)
	if table_name == "BOM Item":
		return query.select(
			(doctype.base_rate / NullIf(doctype.conversion_factor, 0)).as_("basic_rate"),
			doctype.allow_alternative_item,
			doctype.bom_no,
		)
	return query.select(doctype.rate.as_("basic_rate"))


def _deduplicate_bom_items(items, by_type=False):
	item_dict = {}
	for item in items:
		key = (item.item_code, item.get("secondary_item_type") or "") if by_type else item.item_code
		if key in item_dict:
			item_dict[key].qty += item.qty
		else:
			item_dict[key] = item
	return list(item_dict.values())


def get_secondary_items(bom_no, work_order=None):
	if (
		frappe.db.get_single_value(
			"Manufacturing Settings", "set_op_cost_and_secondary_items_from_sub_assemblies"
		)
		and work_order
		and frappe.get_cached_value("Work Order", work_order, "use_multi_level_bom")
	):
		return merge_secondary_items_by_bom_row(get_secondary_items_from_sub_assemblies(bom_no))
	else:
		return get_bom_items(bom_no, fetch_secondary_items=True)


def get_secondary_items_from_sub_assemblies(bom_no, qty=1):
	"""Secondary items of the sub-assembly BOMs at every level, for qty of the BOM's item."""
	# by BOM, not item: two BOMs of one sub-assembly have their own yield and secondary items
	qty_per_bom = defaultdict(float)
	for row in _run_bom_items_query(bom_no, "BOM Item", qty):
		if row.bom_no:
			qty_per_bom[row.bom_no] += row.qty

	items = []
	for sub_bom_no, sub_assembly_qty in qty_per_bom.items():
		# the sub-assembly's process loss makes more of it than the parent consumes, as in the explosion
		bom = frappe.get_cached_value(
			"BOM", sub_bom_no, ["quantity", "process_loss_qty", "is_phantom_bom"], as_dict=True
		)
		qty_made = sub_assembly_qty * (flt(bom.quantity) / get_exploded_good_qty(bom))
		items.extend(get_bom_items(sub_bom_no, qty=qty_made, fetch_secondary_items=True))
		items.extend(get_secondary_items_from_sub_assemblies(sub_bom_no, qty_made))

	return items


def merge_secondary_items_by_bom_row(items):
	"""One row per BOM secondary row: a BOM reached through two paths makes its rows for both,
	and rounding each path's qty on its own could lose or add a whole unit."""
	merged = {}
	for row in items:
		if row.name in merged:
			merged[row.name].qty += row.qty
		else:
			merged[row.name] = row

	return list(merged.values())


def get_secondary_item_key(row):
	"""Identity of a secondary output: its BOM row when linked, else (item, type).

	Grouping only by (item, type) would merge rows that different BOMs of the same work
	order produce, and one BOM row's percentage or valuation mode would then govern the
	other BOMs' quantities too."""
	if row.get("bom_secondary_item"):
		return row.bom_secondary_item

	return (
		row.item_code,
		row.secondary_item_type or ("Scrap" if row.get("valuation_type") == "Valuation Rate" else ""),
	)


SECONDARY_GROUP_KEY = ("item_code", "secondary_item_type", "bom_secondary_item")


def get_secondary_items_from_job_card(work_order, jc_name=None):
	job_card = frappe.qb.DocType("Job Card")
	job_card_secondary_item = frappe.qb.DocType("Job Card Secondary Item")

	secondary_items = (
		frappe.qb.from_(job_card)
		.select(
			Sum(job_card_secondary_item.stock_qty).as_("stock_qty"),
			job_card_secondary_item.item_code,
			job_card_secondary_item.secondary_item_type,
			job_card_secondary_item.bom_secondary_item,
		)
		.join(job_card_secondary_item)
		.on(job_card_secondary_item.parent == job_card.name)
		.where(
			(job_card_secondary_item.item_code.isnotnull())
			& (job_card.work_order == work_order)
			& (job_card.docstatus == 1)
		)
		.groupby(
			job_card_secondary_item.item_code,
			job_card_secondary_item.secondary_item_type,
			job_card_secondary_item.bom_secondary_item,
		)
		.orderby(Min(job_card_secondary_item.idx))
	)

	if jc_name:
		secondary_items = secondary_items.where(job_card.name == jc_name)

	rows = secondary_items.run(as_dict=1)
	apply_representative_secondary_lines(rows, work_order, jc_name)
	return rows


def apply_representative_secondary_lines(rows, work_order, jc_name=None):
	"""Fill the line-level columns from one real Job Card Secondary Item line per group.

	item_name and description are editable per line, and stock_uom is a stored fetch_from snapshot
	that an item's stock UOM change leaves behind, so the same secondary item across a work order's
	job cards can carry several values per group. Aggregating them sorts text, and MariaDB folds
	case while PostgreSQL orders by byte value, so the engines pick differently.
	"""
	job_cards = frappe.get_all(
		"Job Card",
		filters={"work_order": work_order, "docstatus": 1, **({"name": jc_name} if jc_name else {})},
		pluck="name",
	)

	representative = {}
	if job_cards:
		for line in frappe.get_all(
			"Job Card Secondary Item",
			filters={"parent": ("in", job_cards)},
			# idx first, so the rule really is "first by idx"; creation breaks ties across job cards.
			# Never order by parent -- the Job Card name is text, and sorting text is the divergence
			# this is here to avoid.
			fields=[*SECONDARY_GROUP_KEY, "stock_uom", "item_name", "description"],
			order_by="idx, creation",
		):
			representative.setdefault(tuple(line.get(field) for field in SECONDARY_GROUP_KEY), line)

	for row in rows:
		line = representative.get(tuple(row.get(field) for field in SECONDARY_GROUP_KEY))
		row.item_name = line.item_name if line else None
		row.description = line.description if line else None
		row.stock_uom = line.stock_uom if line else None


def get_previous_operation_output_sn_batch(work_order, item_code, warehouse):
	"""Serial nos / batches that an earlier operation produced for ``item_code`` (a
	semi-finished good) and are still available in ``warehouse`` -- i.e. produced by a
	prior operation's Manufacture entry or received from its subcontractor, minus whatever
	later entries already pulled out of that warehouse. Returns an empty result for ordinary
	raw materials."""
	result = frappe._dict(serial_nos=[], batches=defaultdict(float))
	if not (work_order and item_code and warehouse):
		return result

	# Only items that are the output (finished_good) of some operation qualify.
	if not frappe.db.exists("Work Order Operation", {"parent": work_order, "finished_good": item_code}):
		return result

	item_details = frappe.get_cached_value("Item", item_code, ["has_serial_no", "has_batch_no"], as_dict=1)
	if not item_details or not (item_details.has_serial_no or item_details.has_batch_no):
		return result

	produced = _get_operation_sn_batch(work_order, item_code, warehouse, produced=True)
	consumed = _get_operation_sn_batch(work_order, item_code, warehouse, produced=False)
	batches_in_stock = _get_batches_in_stock(item_code, warehouse, list(produced.batches))

	if item_details.has_serial_no:
		# counted, as a serial no can be received again after a return to the subcontractor
		serial_nos = list(Counter(produced.serial_nos) - Counter(consumed.serial_nos))
		result.serial_nos = _get_serial_nos_in_stock(serial_nos, warehouse, batches_in_stock)
		return result

	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	for batch_no, qty in produced.batches.items():
		unused_qty = qty - flt(consumed.batches.get(batch_no))
		available = flt(min(unused_qty, flt(batches_in_stock.get(batch_no))), precision)
		if available > 0:
			result.batches[batch_no] = available

	return result


def _get_batches_in_stock(item_code, warehouse, batch_nos):
	"""Qty per batch in ``warehouse``, without expired and disabled batches."""
	if not batch_nos:
		return {}

	batches = get_auto_batch_nos(
		frappe._dict(item_code=item_code, warehouse=warehouse, batch_no=batch_nos, ignore_reserved_stock=True)
	)
	return {row.batch_no: row.qty for row in batches}


def _get_serial_nos_in_stock(serial_nos, warehouse, batches_in_stock):
	rows = frappe.get_all(
		"Serial No",
		filters={"name": ("in", serial_nos), "warehouse": warehouse},
		fields=["name", "batch_no"],
	)
	in_stock = {row.name for row in rows if not row.batch_no or row.batch_no in batches_in_stock}
	return [serial_no for serial_no in serial_nos if serial_no in in_stock]


def _get_operation_sn_batch(work_order, item_code, warehouse, produced=True):
	bundles = _get_operation_bundles(work_order, item_code, warehouse, produced)
	bundles += _get_subcontracted_operation_bundles(work_order, item_code, warehouse, produced)
	result = frappe._dict(serial_nos=[], batches=defaultdict(float))
	if not bundles:
		return result

	sbe = frappe.qb.DocType("Serial and Batch Entry")
	entries = (
		frappe.qb.from_(sbe)
		.select(sbe.serial_no, sbe.batch_no, sbe.qty)
		.where((sbe.parent.isin(bundles)) & (sbe.is_cancelled == 0))
		.orderby(sbe.parent)
		.orderby(sbe.idx)
	).run(as_dict=True)

	for row in entries:
		if row.serial_no:
			result.serial_nos.append(row.serial_no)
		if row.batch_no:
			result.batches[row.batch_no] += abs(flt(row.qty))

	return result


def _get_operation_bundles(work_order, item_code, warehouse, produced):
	se = frappe.qb.DocType("Stock Entry")
	sed = frappe.qb.DocType("Stock Entry Detail")
	warehouse_field = sed.t_warehouse if produced else sed.s_warehouse

	query = (
		frappe.qb.from_(se)
		.inner_join(sed)
		.on(sed.parent == se.name)
		.select(sed.serial_and_batch_bundle)
		.where(
			(se.work_order == work_order)
			& (se.docstatus == 1)
			& (sed.item_code == item_code)
			& (warehouse_field == warehouse)
			& (sed.serial_and_batch_bundle.isnotnull())
		)
	)
	if produced:
		query = query.where((se.purpose == "Manufacture") & (sed.is_finished_item == 1))

	return [row[0] for row in query.run()]


def _get_subcontracted_operation_bundles(work_order, item_code, warehouse, produced):
	"""Bundles received from the subcontractor, or returned to them when not ``produced``."""
	scr = frappe.qb.DocType("Subcontracting Receipt")
	scr_item = frappe.qb.DocType("Subcontracting Receipt Item")
	job_card = frappe.qb.DocType("Job Card")

	query = (
		frappe.qb.from_(scr)
		.inner_join(scr_item)
		.on(scr_item.parent == scr.name)
		.inner_join(job_card)
		.on(job_card.name == scr_item.job_card)
		.select(scr_item.serial_and_batch_bundle)
		.where(
			(job_card.work_order == work_order)
			& (scr.docstatus == 1)
			& (scr.is_return == (0 if produced else 1))
			& (scr_item.return_qty_from_rejected_warehouse == 0)
			& (scr_item.item_code == item_code)
			& (scr_item.warehouse == warehouse)
			& (scr_item.serial_and_batch_bundle.isnotnull())
		)
	)

	if not produced:
		# stock received in another warehouse was never part of this warehouse's output
		received_item = scr_item.as_("received_item")
		query = (
			query.inner_join(received_item)
			.on(received_item.name == scr_item.subcontracting_receipt_item)
			.where(received_item.warehouse == warehouse)
		)

	return [row[0] for row in query.run()]


def _cap_pool_to_qty(pool, qty):
	"""Trim the available serial/batch pool to at most ``qty`` (fill what's available)."""
	serial_nos, batches = [], frappe._dict()
	if pool.serial_nos:
		serial_nos = pool.serial_nos[: cint(qty)]
	elif pool.batches:
		remaining = flt(qty)
		for batch_no, batch_qty in pool.batches.items():
			if remaining <= 0:
				break
			use = min(flt(batch_qty), remaining)
			batches[batch_no] = use
			remaining -= use
	return serial_nos, batches


def set_previous_operation_serial_batch(parent_doc, row):
	"""Auto-pull serial nos / batches produced by a previous operation onto a
	consumption / transfer-out ``row`` of a Stock Entry. Left blank for the user when they
	do not cover the full qty, as a bundle must match the qty of its row. No-op for ordinary
	raw materials or when the row already carries serial/batch."""
	warehouse = row.get("s_warehouse")
	qty = flt(row.get("qty")) * flt(row.get("conversion_factor") or 1)

	if not parent_doc.get("work_order") or not warehouse or qty <= 0:
		return
	if row.get("serial_and_batch_bundle") or row.get("serial_no") or row.get("batch_no"):
		return

	pool = get_previous_operation_output_sn_batch(parent_doc.work_order, row.item_code, warehouse)
	serial_nos, batches = _cap_pool_to_qty(pool, qty)
	picked_qty = len(serial_nos) or sum(batches.values())
	if flt(qty - picked_qty, frappe.get_precision("Serial and Batch Entry", "qty")) > 0:
		return

	bundle = SerialBatchCreation(
		{
			"item_code": row.item_code,
			"warehouse": warehouse,
			"posting_datetime": get_combine_datetime(parent_doc.posting_date, parent_doc.posting_time),
			"voucher_type": "Stock Entry",
			"company": parent_doc.company,
			"type_of_transaction": "Outward",
			"qty": flt(qty),
			"serial_nos": serial_nos,
			"batches": batches,
			"do_not_submit": True,
		}
	).make_serial_and_batch_bundle()

	if bundle and bundle.get("name"):
		row.serial_and_batch_bundle = bundle.name
		row.use_serial_batch_fields = 0


def get_secondary_item_qty(row, fg_qty):
	"""Qty of a BOM secondary row for fg_qty, net of the BOM's rounded loss qty as BOM costing counts it.
	Rounding the loss of a fractional qty here instead can add a whole unit."""
	qty = flt(row.qty) * flt(fg_qty)
	if flt(row.stock_qty):
		qty = qty * (row.stock_qty - flt(row.process_loss_qty)) / row.stock_qty

	qty = ceil_qty_if_uom_has_whole_number(qty, row.stock_uom)
	# at the row's precision, so a qty that saves as 0 is left out
	return flt(qty, frappe.get_precision("Stock Entry Detail", "qty"))


def ceil_qty_if_uom_has_whole_number(qty, stock_uom):
	if cint(frappe.get_cached_value("UOM", stock_uom, "must_be_whole_number")):
		# rounding to 9 decimals first keeps float noise (0.07 * 100) from adding a unit
		qty = ceil(flt(qty, 9))

	return qty


@frappe.whitelist()
def move_sample_to_retention_warehouse(company: str, items: str | list):
	items = frappe.parse_json(items)

	retention_warehouse = get_sample_retention_warehouse(company)
	stock_entry = frappe.new_doc("Stock Entry")
	stock_entry.company = company
	stock_entry.purpose = "Material Transfer"
	stock_entry.set_stock_entry_type()

	for item in items:
		if item.get("sample_quantity") and item.get("serial_and_batch_bundle"):
			_process_sample_item(stock_entry, item, retention_warehouse)

	if stock_entry.get("items"):
		return stock_entry.as_dict()


def _process_sample_item(stock_entry, item, retention_warehouse):
	warehouse = item.get("t_warehouse") or item.get("warehouse")
	sabb = _duplicate_sample_bundle(item, warehouse)
	total_qty, sabe_list = _collect_sample_batches(sabb, item, warehouse, stock_entry.company)
	if total_qty:
		_append_sample_entry(stock_entry, sabb, item, warehouse, retention_warehouse, total_qty, sabe_list)


def _duplicate_sample_bundle(item, warehouse):
	return SerialBatchCreation(
		{
			"type_of_transaction": "Outward",
			"serial_and_batch_bundle": item.get("serial_and_batch_bundle"),
			"item_code": item.get("item_code"),
			"warehouse": warehouse,
			"do_not_save": True,
		}
	).duplicate_package()


def _collect_sample_batches(sabb, item, warehouse, company):
	batches = get_batch_nos(item.get("serial_and_batch_bundle"))
	sabe_list, total_qty = [], 0
	for batch_no in batches.keys():
		qty, entries = _process_sample_batch(sabb, item, warehouse, batch_no, company)
		total_qty += qty
		sabe_list.extend(entries)
	return total_qty, sabe_list


def _process_sample_batch(sabb, item, warehouse, batch_no, company):
	sample_quantity = validate_sample_quantity(
		item.get("item_code"),
		item.get("sample_quantity"),
		item.get("transfer_qty") or item.get("qty"),
		company,
		batch_no,
	)
	sabe = next(entry for entry in sabb.entries if entry.batch_no == batch_no)
	if not sample_quantity:
		sabb.entries.remove(sabe)
		return 0, []
	return _apply_sample_quantity(sabb, sabe, warehouse, batch_no, sample_quantity)


def _apply_sample_quantity(sabb, sabe, warehouse, batch_no, sample_quantity):
	if sabb.has_serial_no:
		batch_entries = [e for e in sabb.entries if e.batch_no == batch_no]
		serial_nos_in_warehouse = set(
			frappe.get_all(
				"Serial No",
				filters={"name": ("in", [e.serial_no for e in batch_entries]), "warehouse": warehouse},
				pluck="name",
			)
		)
		entries = [e for e in batch_entries if e.serial_no in serial_nos_in_warehouse][: int(sample_quantity)]
		return len(entries), entries
	sabe.qty = sample_quantity
	return sample_quantity, []


def _append_sample_entry(stock_entry, sabb, item, warehouse, retention_warehouse, total_qty, sabe_list):
	if sabe_list:
		sabb.entries = sabe_list
	sabb.save()
	stock_entry.append(
		"items",
		{
			"item_code": item.get("item_code"),
			"s_warehouse": warehouse,
			"t_warehouse": retention_warehouse,
			"qty": total_qty,
			"basic_rate": item.get("valuation_rate"),
			"uom": item.get("uom"),
			"stock_uom": item.get("stock_uom"),
			"conversion_factor": item.get("conversion_factor") or 1.0,
			"serial_and_batch_bundle": sabb.name,
		},
	)


@frappe.whitelist()
def validate_sample_quantity(
	item_code: str, sample_quantity: int, qty: float, company: str, batch_no: str | None = None
):
	from erpnext.stock.doctype.batch.batch import get_batch_qty

	if cint(qty) < cint(sample_quantity):
		frappe.throw(
			_("Sample quantity {0} cannot be more than received quantity {1}").format(sample_quantity, qty)
		)

	retention_warehouse = get_sample_retention_warehouse(company)
	return _adjust_sample_quantity(item_code, sample_quantity, batch_no, get_batch_qty, retention_warehouse)


def get_sample_retention_warehouse(company: str) -> str:
	# `company` arrives from whitelisted callers, so it decides which company's stock gets read.
	frappe.has_permission("Company", "read", company, throw=True)

	warehouse = frappe.get_cached_value("Company", company, "sample_retention_warehouse")
	if not warehouse:
		frappe.throw(
			_("Please set {0} in Company {1} to retain samples.").format(
				bold(_("Sample Retention Warehouse")), bold(company)
			),
			title=_("Sample Retention Warehouse Missing"),
		)
	return warehouse


def _adjust_sample_quantity(item_code, sample_quantity, batch_no, get_batch_qty, retention_warehouse):
	retainted_qty = get_batch_qty(batch_no, retention_warehouse, item_code) if batch_no else 0
	max_retain_qty = frappe.get_value("Item", item_code, "sample_quantity")
	if retainted_qty >= max_retain_qty:
		_warn_max_retained(retainted_qty, batch_no, item_code)
		return 0
	return _cap_sample_quantity(sample_quantity, max_retain_qty, retainted_qty, batch_no, item_code)


def _warn_max_retained(retainted_qty, batch_no, item_code):
	batch_label = SerialBatchIdentity("Batch").get_label(batch_no)
	frappe.msgprint(
		_("Maximum Samples - {0} have already been retained for Batch {1} and Item {2} in Batch {3}.").format(
			retainted_qty, batch_label, item_code, batch_label
		),
		alert=True,
	)


def _cap_sample_quantity(sample_quantity, max_retain_qty, retainted_qty, batch_no, item_code):
	qty_diff = max_retain_qty - retainted_qty
	if cint(sample_quantity) > cint(qty_diff):
		if batch_no:
			message = _("Maximum Samples - {0} can be retained for Batch {1} and Item {2}.").format(
				max_retain_qty, SerialBatchIdentity("Batch").get_label(batch_no), item_code
			)
		else:
			message = _("Maximum Samples - {0} can be retained for Item {1}.").format(
				max_retain_qty, item_code
			)
		frappe.msgprint(message, alert=True)
		return qty_diff
	return sample_quantity


def get_alternative_finished_goods(production_item):
	alternatives = frappe.get_all(
		"Item Alternative", filters={"item_code": production_item}, pluck="alternative_item_code"
	)
	alternatives += frappe.get_all(
		"Item Alternative",
		filters={"alternative_item_code": production_item, "two_way": 1},
		pluck="item_code",
	)
	return list(dict.fromkeys(alternatives))


def get_available_fg_qty(work_order, exclude=None, for_update=False):
	"""Produced qty of the Work Order not yet disassembled or converted to an alternative item."""
	produced_qty, disassembled_qty = frappe.db.get_value(
		"Work Order", work_order, ["produced_qty", "disassembled_qty"], for_update=for_update
	)
	converted_qty = get_converted_fg_qty(work_order, exclude=exclude, for_update=for_update)
	return flt(
		flt(produced_qty) - flt(disassembled_qty) - converted_qty,
		frappe.get_precision("Work Order", "produced_qty"),
	)


def get_converted_fg_qty(work_order, exclude=None, for_update=False):
	production_item = frappe.db.get_value("Work Order", work_order, "production_item")

	se = frappe.qb.DocType("Stock Entry")
	sed = frappe.qb.DocType("Stock Entry Detail")
	query = (
		frappe.qb.from_(se)
		.inner_join(sed)
		.on(sed.parent == se.name)
		.select(sed.transfer_qty)
		.where(
			(se.work_order == work_order)
			& (se.is_fg_conversion == 1)
			& (se.docstatus == 1)
			& (sed.item_code == production_item)
			& sed.s_warehouse.notnull()
			& (sed.s_warehouse != "")
		)
	)

	if exclude:
		query = query.where(se.name != exclude)

	if for_update:
		query = query.for_update()

	return sum(flt(row[0]) for row in query.run())
