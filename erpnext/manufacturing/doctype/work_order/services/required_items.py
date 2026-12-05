# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Required-items (raw material) management for Work Order.

Extracted from work_order.py. ``RequiredItemsService`` wraps a Work Order
document (composition); work_order.py keeps thin delegating stubs so external
callers and the whitelisted entry point keep working unchanged.
"""

import frappe
from frappe import _
from frappe.query_builder import Case
from frappe.query_builder.functions import IfNull
from frappe.utils import cint, flt
from pypika import functions as fn

from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict
from erpnext.manufacturing.doctype.work_order.mapper import (
	check_if_scrap_warehouse_mandatory,
	get_raw_material_rate,
)
from erpnext.manufacturing.doctype.work_order.services.reservation import (
	CONSUMPTION_PURPOSES,
	WorkOrderStockReservation,
	get_row_wise_serial_batch,
)
from erpnext.manufacturing.doctype.work_order.services.status import StatusService
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.stock.utils import get_bin, get_latest_stock_qty_for_items


class RequiredItemsService:
	def __init__(self, doc):
		self.doc = doc
		self._item_group_warehouses = {}

	def update_required_items(self):
		"""
		update bin reserved_qty_for_production
		called from Stock Entry for production, after submit, cancel
		"""
		if self.doc.docstatus == 1:
			self.update_returned_qty()

		# calculate consumed qty based on submitted stock entries
		self.update_consumed_qty_for_required_items()

		if self.doc.docstatus == 1:
			# calculate transferred qty based on submitted stock entries
			self.update_transferred_qty_for_required_items()

			# update in bin
			self.update_reserved_qty_for_production()

		WorkOrderStockReservation(self.doc).validate_reserved_qty()

	def update_reserved_qty_for_production(self, items=None):
		"""update reserved_qty_for_production in bins"""
		for d in self.doc.required_items:
			if d.source_warehouse:
				stock_bin = get_bin(d.item_code, d.source_warehouse)
				stock_bin.update_reserved_qty_for_production()

	def get_items_and_operations_from_bom(self):
		if not self.doc.fg_warehouse:
			self.doc.fg_warehouse = self.doc.get_default_fg_warehouse()

		self.set_required_items()
		self.doc.set_work_order_operations()

		return check_if_scrap_warehouse_mandatory(self.doc.bom_no)

	def set_available_qty(self):
		items_by_warehouse = {}
		for d in self.doc.get("required_items"):
			for warehouse in (d.source_warehouse, self.doc.wip_warehouse):
				if warehouse:
					items_by_warehouse.setdefault(warehouse, set()).add(d.item_code)

		available_qty = get_latest_stock_qty_for_items(items_by_warehouse)
		for d in self.doc.get("required_items"):
			if d.source_warehouse:
				d.available_qty_at_source_warehouse = available_qty.get(
					(d.item_code, d.source_warehouse), 0.0
				)

			if self.doc.wip_warehouse:
				d.available_qty_at_wip_warehouse = available_qty.get(
					(d.item_code, self.doc.wip_warehouse), 0.0
				)

	def set_required_items(self, reset_only_qty=False, reset_source_warehouse=False):
		"""set required_items for production to keep track of reserved qty"""
		if not reset_only_qty:
			self.doc.required_items = []

		if not (self.doc.bom_no and self.doc.qty):
			return

		operations = self.doc.get("operations") or []
		operation = operations[0].operation if len(operations) == 1 else None
		item_dict = get_bom_items_as_dict(
			self.doc.bom_no, self.doc.company, qty=self.doc.qty, fetch_exploded=self.doc.use_multi_level_bom
		)

		if reset_only_qty:
			self._reset_required_qty(item_dict, operation)
		else:
			self._append_required_items(item_dict, operation, reset_source_warehouse)
		self.set_available_qty()

	def _reset_required_qty(self, item_dict, operation):
		for d in self.doc.get("required_items"):
			if bom_item := _find_bom_item(item_dict, d):
				d.required_qty = bom_item.get("qty")

			if not d.operation:
				d.operation = operation

	def _append_required_items(self, item_dict, operation, reset_source_warehouse):
		for item in sorted(item_dict.values(), key=lambda d: d["idx"] or float("inf")):
			source_warehouse = self._item_source_warehouse(item, reset_source_warehouse)
			self.doc.append("required_items", self._required_item_row(item, operation, source_warehouse))

			if self.doc.subcontracting_inward_order and not frappe.get_cached_value(
				"Item", item.item_code, "is_customer_provided_item"
			):
				self.doc.required_items[-1].source_warehouse = item.default_warehouse

			if not self.doc.project:
				self.doc.project = item.get("project")

	def _item_source_warehouse(self, item, reset_source_warehouse):
		if reset_source_warehouse:
			return self.doc.source_warehouse
		return (
			self.doc.source_warehouse
			or item.source_warehouse
			or item.default_warehouse
			or self._item_group_warehouse(item)
		)

	def _item_group_warehouse(self, item):
		# components of a bom commonly share a group, look it up once for all of them
		if item.item_group not in self._item_group_warehouses:
			self._item_group_warehouses[item.item_group] = get_item_group_defaults(
				item.item_code, self.doc.company
			).get("default_warehouse")

		return self._item_group_warehouses[item.item_group]

	def _required_item_row(self, item, operation, source_warehouse):
		return {
			"rate": item.rate,
			"amount": item.rate * item.qty,
			"operation": item.operation or operation,
			"item_code": item.item_code,
			"item_name": item.item_name,
			"stock_uom": item.stock_uom,
			"description": item.description,
			"allow_alternative_item": item.allow_alternative_item,
			"required_qty": item.qty,
			"source_warehouse": source_warehouse,
			"include_item_in_manufacturing": item.include_item_in_manufacturing,
			"operation_row_id": item.operation_row_id,
		}

	def set_details_for_edited_items(self):
		"""Fetch item details and rate afresh for rows whose item was added or changed by hand."""
		previous = self.doc.get_doc_before_save()
		previous_rows = {d.name: d for d in previous.required_items} if previous else {}
		bom_items = get_bom_items_as_dict(
			self.doc.bom_no, self.doc.company, fetch_exploded=self.doc.use_multi_level_bom
		)
		edited_rows = [
			d for d in self.doc.get("required_items") if _is_edited_item(d, previous_rows, bom_items)
		]
		if not edited_rows:
			return

		bom_doc = frappe.get_cached_doc("BOM", self.doc.bom_no)
		for d in edited_rows:
			if d.item_code:
				_set_item_details(d, previous_rows.get(d.name))
			d.rate = flt(get_raw_material_rate(d, self.doc, bom_doc), d.precision("rate"))

	def set_required_item_amounts(self):
		for d in self.doc.get("required_items"):
			d.amount = flt(flt(d.rate) * flt(d.required_qty), d.precision("amount"))

	def update_transferred_qty_for_required_items(self):
		if self.doc.skip_transfer:
			return

		transferred_items = self._material_transfer_qty_by_item(is_return=0)
		reservation = WorkOrderStockReservation(self.doc)
		row_wise_serial_batch = frappe._dict({})
		sent_to_subcontractor = {}
		if self.doc.reserve_stock:
			row_wise_serial_batch = get_row_wise_serial_batch(self.doc.name)
			sent_to_subcontractor = reservation.get_subcontract_transferred_qty_by_item()

		transferred_by_row = distribute_transfers_over_rows(
			self.doc.required_items, self._material_transfer_qty_by_item_warehouse_and_operation()
		)
		for row in self.doc.required_items:
			transferred_qty = transferred_by_row[row.name]
			row.db_set("transferred_qty", transferred_qty, update_modified=False)
			if self.doc.reserve_stock:
				# stock sent to a subcontractor uses the reservation too; rows of the same item share it
				key = (row.item_code, row.source_warehouse)
				sent_qty = sent_to_subcontractor.get(key, 0.0)
				unused_qty = reservation.update_qty_in_stock_reservation(
					row, transferred_qty + sent_qty, row_wise_serial_batch
				)
				# a serial and batch reservation can match more than the row's share and return less than 0
				sent_to_subcontractor[key] = max(min(sent_qty, unused_qty), 0.0)

		self.recompute_material_transferred_for_manufacturing(transferred_items)

	def refresh_material_transferred_for_manufacturing(self):
		"""Recompute material_transferred_for_manufacturing only, without touching per-row
		transferred_qty or stock reservations. Used to get a status decision (Not Started vs
		In Process) based on fresh data, ahead of the fuller update_required_items() pass.
		"""
		if self.doc.skip_transfer:
			return
		transferred_items = self._material_transfer_qty_by_item(is_return=0)
		self.recompute_material_transferred_for_manufacturing(transferred_items)

	def recompute_material_transferred_for_manufacturing(self, transferred_items):
		"""Set material_transferred_for_manufacturing based on actual item-level transfers, not fg_completed_qty."""
		# Job Card transfers use the minimum completed quantity across operations.
		if self.doc.operations and self.doc.transfer_material_against == "Job Card":
			return

		# When only direct stock entries (fg_completed_qty > 0) transferred, preserve the
		# SUM(fg_completed_qty) approach so excess-transfer tracking works correctly.
		sum_fg_completed_qty = StatusService(self.doc).get_transferred_or_manufactured_qty(
			"Material Transfer for Manufacture", "material_transferred_for_manufacturing"
		)
		if sum_fg_completed_qty and not self._has_transfer_without_for_quantity():
			self.doc.db_set("material_transferred_for_manufacturing", sum_fg_completed_qty)
			return

		# Pick list flow sets fg_completed_qty=0; use min-fraction of actual item transfers
		# so partial availability does not prematurely mark the work order as fully transferred.
		required_by_item = {}
		for row in self.doc.required_items:
			if not row.include_item_in_manufacturing or flt(row.required_qty) <= 0:
				continue
			required_by_item[row.item_code] = required_by_item.get(row.item_code, 0.0) + flt(row.required_qty)

		if not required_by_item:
			return

		min_fraction = min(
			flt(transferred_items.get(item_code) or 0) / required_qty
			for item_code, required_qty in required_by_item.items()
		)
		material_transferred = max(
			min(min_fraction * flt(self.doc.qty), self.doc.target_qty), sum_fg_completed_qty
		)
		self.doc.db_set(
			"material_transferred_for_manufacturing",
			flt(material_transferred, self.doc.precision("material_transferred_for_manufacturing")),
		)

	def _has_transfer_without_for_quantity(self):
		return frappe.db.exists(
			"Stock Entry",
			{
				"work_order": self.doc.name,
				"docstatus": 1,
				"purpose": "Material Transfer for Manufacture",
				"is_return": 0,
				"is_additional_transfer_entry": 0,
				"fg_completed_qty": 0,
				"job_card": ("is", "not set"),
			},
		)

	def update_returned_qty(self):
		returned_by_row = distribute_over_rows(
			self.doc.required_items, self._material_transfer_qty_by_item(is_return=1)
		)
		for row in self.doc.required_items:
			row.db_set("returned_qty", returned_by_row[row.name], update_modified=False)

	def validate_incoming_material_demand(self, incoming_qty_by_item):
		"""Reject demand exceeding the pending requirement; callers must hold the
		work order row lock (for_update=True)."""
		required_by_item = {}
		uom_by_item = {}
		for row in self.doc.required_items:
			required_by_item[row.item_code] = required_by_item.get(row.item_code, 0.0) + flt(row.required_qty)
			uom_by_item.setdefault(row.item_code, row.stock_uom)

		transferred = self._material_transfer_qty_by_item(is_return=0)
		requested = self._material_request_pending_qty_by_item()
		picked = self._pick_list_pending_qty_by_item()
		precision = frappe.get_precision("Work Order Item", "required_qty")

		for item_code, incoming_qty in incoming_qty_by_item.items():
			if item_code not in required_by_item:
				continue

			pending = flt(
				get_allowed_transfer_qty(required_by_item[item_code], self.doc)
				- flt(transferred.get(item_code))
				- flt(requested.get(item_code))
				- flt(picked.get(item_code)),
				precision,
			)
			if flt(incoming_qty, precision) > pending:
				frappe.throw(
					_("Only {0} {1} of {2} is pending in Work Order {3}.").format(
						max(pending, 0.0), uom_by_item[item_code], item_code, self.doc.name
					),
					title=_("Exceeds Pending Qty"),
				)

	def update_requested_qty_for_required_items(self):
		"""Refresh per-row qty requested via open Material Requests but not yet transferred."""
		requested_items = self._material_request_pending_qty_by_item()
		for row in self.doc.required_items:
			row.db_set("requested_qty", (requested_items.get(row.item_code) or 0.0), update_modified=False)

	def _material_request_pending_qty_by_item(self):
		mr = frappe.qb.DocType("Material Request")
		mr_item = frappe.qb.DocType("Material Request Item")
		query = (
			frappe.qb.from_(mr)
			.inner_join(mr_item)
			.on(mr_item.parent == mr.name)
			.select(mr_item.item_code, fn.Sum(mr_item.stock_qty - mr_item.ordered_qty).as_("qty"))
			.where(
				(mr.docstatus == 1)
				& (mr.work_order == self.doc.name)
				& (fn.Coalesce(mr.job_card, "") == "")
				& (mr.material_request_type == "Material Transfer")
				& (mr.status != "Stopped")
				& (mr_item.stock_qty > mr_item.ordered_qty)
			)
			.groupby(mr_item.item_code)
		)
		return frappe._dict({d.item_code: flt(d.qty) for d in query.run(as_dict=1)})

	def update_picked_qty_for_required_items(self):
		"""Refresh per-row qty picked but not yet transferred. Rows of a live material
		request count as requested_qty instead, until that request stops or cancels."""
		picked_items = self._pick_list_pending_qty_by_item()
		for row in self.doc.required_items:
			row.db_set("picked_qty", (picked_items.get(row.item_code) or 0.0), update_modified=False)

	def _pick_list_pending_qty_by_item(self):
		pick_list = frappe.qb.DocType("Pick List")
		pick_list_item = frappe.qb.DocType("Pick List Item")
		mr = frappe.qb.DocType("Material Request")
		query = (
			frappe.qb.from_(pick_list)
			.inner_join(pick_list_item)
			.on(pick_list_item.parent == pick_list.name)
			.left_join(mr)
			.on(pick_list_item.material_request == mr.name)
			.select(
				pick_list_item.item_code,
				fn.Sum(pick_list_item.picked_qty - pick_list_item.transferred_qty).as_("qty"),
			)
			.where(
				(pick_list.docstatus == 1)
				& (pick_list.work_order == self.doc.name)
				& (pick_list_item.picked_qty > pick_list_item.transferred_qty)
				& (
					(fn.Coalesce(pick_list_item.material_request_item, "") == "")
					| (mr.docstatus != 1)
					| (mr.status == "Stopped")
				)
			)
			.groupby(pick_list_item.item_code)
		)
		return frappe._dict({d.item_code: flt(d.qty) for d in query.run(as_dict=1)})

	def _material_transfer_qty_by_item(self, is_return):
		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")
		job_card = frappe.qb.DocType("Job Card")
		query = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.left_join(job_card)
			.on(ste.job_card == job_card.name)
			# original_item becomes the output dict key below, so it must stay coherent per row: the
			# same item_code can be transferred both for itself (original_item NULL) and as a substitute
			# for another required item (original_item set). Max() over a single item_code group could
			# pick the substitute's original_item and misattribute the item's own transfer to it. Group
			# by (item_code, original_item) so each pair sums separately, then accumulate into the keyed
			# dict (two distinct rows can resolve to the same key, e.g. A's own transfer and B-for-A).
			.select(
				ste_child.item_code,
				ste_child.original_item,
				fn.Sum(self._signed_transfer_qty(ste, ste_child)).as_("qty"),
			)
			.where(self._material_transfer_filter(ste, is_return))
			.where(fn.Coalesce(job_card.is_corrective_job_card, 0) == 0)
			.groupby(ste_child.item_code, ste_child.original_item)
		)
		qty_by_item = frappe._dict()
		for d in query.run(as_dict=1) or []:
			key = d.original_item or d.item_code
			qty_by_item[key] = (qty_by_item.get(key) or 0.0) + flt(d.qty)

		if is_return:
			return self._cap_returned_qty_to_transferred(qty_by_item)

		return qty_by_item

	def _material_transfer_qty_by_item_warehouse_and_operation(self):
		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")
		job_card = frappe.qb.DocType("Job Card")
		query = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.left_join(job_card)
			.on(ste.job_card == job_card.name)
			.select(
				ste_child.item_code,
				ste_child.original_item,
				ste_child.s_warehouse,
				ste_child.t_warehouse,
				ste.is_return,
				job_card.operation_row_id,
				job_card.operation,
				fn.Sum(self._signed_transfer_qty(ste, ste_child)).as_("qty"),
			)
			.where(self._material_transfer_filter(ste, 0))
			.where(fn.Coalesce(job_card.is_corrective_job_card, 0) == 0)
			.groupby(
				ste_child.item_code,
				ste_child.original_item,
				ste_child.s_warehouse,
				ste_child.t_warehouse,
				ste.is_return,
				job_card.operation_row_id,
				job_card.operation,
			)
		)
		qty_by_key = {}
		for d in query.run(as_dict=1) or []:
			warehouse = d.t_warehouse if d.is_return else d.s_warehouse
			key = (d.original_item or d.item_code, warehouse, d.operation_row_id, d.operation)
			qty_by_key[key] = qty_by_key.get(key, 0.0) + flt(d.qty)

		return qty_by_key

	def _cap_returned_qty_to_transferred(self, returned_qty_by_item):
		# Work Order returns combine regular and corrective stock without a Job Card link.
		# Cap each return at the regular transfer total so corrective quantities stay neutral.
		transferred_qty_by_item = self._material_transfer_qty_by_item(is_return=0)
		return frappe._dict(
			{
				item_code: min(flt(returned_qty), flt(transferred_qty_by_item.get(item_code)))
				for item_code, returned_qty in returned_qty_by_item.items()
			}
		)

	def _material_transfer_filter(self, ste, is_return):
		has_job_card = IfNull(ste.job_card, "") != ""
		if is_return:
			return_filter = (ste.is_return == 1) & ~has_job_card
		else:
			return_filter = (ste.is_return == 0) | has_job_card

		return (
			(ste.docstatus == 1)
			& (ste.work_order == self.doc.name)
			& (ste.purpose == "Material Transfer for Manufacture")
			& return_filter
		)

	def _signed_transfer_qty(self, ste, ste_child):
		is_job_card_return = (ste.is_return == 1) & (IfNull(ste.job_card, "") != "")
		return Case().when(is_job_card_return, -ste_child.transfer_qty).else_(ste_child.transfer_qty)

	def update_consumed_qty_for_required_items(self):
		"""
		Update consumed qty from submitted stock entries
		against a work order for each stock item
		"""
		wip_warehouse = self.doc.wip_warehouse
		if self.doc.skip_transfer and not self.doc.from_wip_warehouse:
			wip_warehouse = None

		consumed_by_item = self._consumed_qty_by_item()
		consumed_by_row = distribute_over_rows(self.doc.required_items, consumed_by_item)
		reserved_consumption = (
			self._split_consumption_over_reservations(consumed_by_item, wip_warehouse)
			if self.doc.reserve_stock
			else {}
		)
		for item in self.doc.required_items:
			consumed_qty = consumed_by_row[item.name] + flt(item.returned_qty)
			item.db_set("consumed_qty", flt(consumed_qty), update_modified=False)

			if not self.doc.reserve_stock:
				continue

			warehouse = wip_warehouse or item.source_warehouse
			WorkOrderStockReservation(self.doc).update_consumed_qty_in_stock_reservation(
				item, flt(reserved_consumption.get(item.name)) + flt(item.returned_qty), warehouse
			)

	def _split_consumption_over_reservations(self, consumed_by_item, wip_warehouse):
		"""Cap each row's consumption by the reservations that hold it, including those a closed Work Order keeps."""
		filters = {"voucher_type": "Work Order", "voucher_no": self.doc.name}
		if not self.doc.skip_transfer:
			filters["from_voucher_no"] = ("is", "set")
		filters, or_filters = WorkOrderStockReservation(self.doc).get_holding_filters(filters, "consumed_qty")

		sre = frappe.qb.DocType("Stock Reservation Entry")
		reserved = {
			(row.voucher_detail_no, row.warehouse): flt(row.qty)
			for row in frappe.qb.get_query(
				"Stock Reservation Entry",
				fields=[sre.voucher_detail_no, sre.warehouse, fn.Sum(sre.reserved_qty).as_("qty")],
				filters=filters,
				or_filters=or_filters,
				group_by="voucher_detail_no, warehouse",
			).run(as_dict=True)
		}
		reserved_by_row = {
			row.name: reserved.get((row.name, wip_warehouse or row.source_warehouse), 0.0)
			for row in self.doc.required_items
		}

		remaining = {item_code: flt(qty) for item_code, qty in consumed_by_item.items()}
		consumption_by_row = {}
		for row in self.doc.required_items:
			qty = min(flt(reserved_by_row.get(row.name)), remaining.get(row.item_code, 0.0))
			consumption_by_row[row.name] = qty
			remaining[row.item_code] = remaining.get(row.item_code, 0.0) - qty

		return consumption_by_row

	def _consumed_qty_by_item(self):
		return get_consumed_qty_by_work_order([self.doc.name]).get(self.doc.name, frappe._dict())

	def remove_additional_items(self, stock_entry):
		for row in stock_entry.items:
			for item in self.doc.required_items:
				if row.item_code == item.item_code and row.name == item.voucher_detail_reference:
					item.delete()

	def add_additional_items(self, stock_entry):
		if frappe.db.get_single_value("Manufacturing Settings", "validate_components_quantities_per_bom"):
			return

		if stock_entry.purpose != "Material Transfer for Manufacture":
			return

		if stock_entry.job_card and frappe.get_cached_value(
			"Job Card", stock_entry.job_card, "is_corrective_job_card"
		):
			return

		additional_items = self._additional_items_by_code(stock_entry)
		self.doc.flags.ignore_validate_update_after_submit = True
		for rows in additional_items.values():
			for row in rows:
				self.doc.append("required_items", self._additional_item_row(row))

		self.doc.save()
		stock_entry.reload()

	def _additional_items_by_code(self, stock_entry):
		required_items = [d.item_code for d in self.doc.required_items]
		additional_items = frappe._dict()
		for row in stock_entry.items:
			item_code = row.original_item if row.original_item else row.item_code
			if item_code not in required_items:
				additional_items.setdefault(item_code, []).append(row)
		return additional_items

	@staticmethod
	def _additional_item_row(row):
		return {
			"item_code": row.original_item or row.item_code,
			"source_warehouse": row.s_warehouse,
			"item_name": row.item_name,
			"required_qty": row.transfer_qty,
			"stock_uom": row.stock_uom,
			"rate": row.basic_rate,
			"amount": row.amount,
			"description": row.description,
			"is_additional_item": 1,
			"voucher_detail_reference": row.name,
		}


def _set_item_details(row, previous_row):
	details = frappe.get_cached_value(
		"Item",
		row.item_code,
		["item_name", "description", "allow_alternative_item", "include_item_in_manufacturing"],
		as_dict=True,
	)
	# details the form fetched for the new item are kept, the user may have changed its checks
	if row.item_name != details.item_name or (previous_row and previous_row.item_name == row.item_name):
		row.update(details)


def _is_edited_item(row, previous_rows, bom_items):
	if row.name in previous_rows:
		return previous_rows[row.name].item_code != row.item_code
	return not row.rate or not row.item_name or not _find_bom_item(bom_items, row)


def _find_bom_item(item_dict, row):
	for key in ((row.item_code, row.operation), (row.item_code, row.operation_row_id), row.item_code):
		if key in item_dict:
			return item_dict[key]


def distribute_transfers_over_rows(rows, qty_by_item_warehouse_and_operation):
	"""Split each transfer over the rows of its item, keeping a Job Card's transfer on its operation."""
	rows_by_item = {}
	for row in rows:
		rows_by_item.setdefault(row.item_code, []).append(row)

	qty_by_row = {row.name: 0.0 for row in rows}
	for key, qty in qty_by_item_warehouse_and_operation.items():
		item_code, warehouse, operation_row_id, operation = key
		item_rows = rows_by_item.get(item_code)
		if not item_rows:
			continue

		if operation:
			job_card_operation = frappe._dict(operation_row_id=operation_row_id, operation=operation)
			item_rows = [
				row for row in item_rows if is_row_of_operation(row, job_card_operation)
			] or item_rows

		share_by_row = {}
		matching_rows = [row for row in item_rows if row.source_warehouse == warehouse] or item_rows
		_split_item_qty(matching_rows, flt(qty), share_by_row)
		for name, share in share_by_row.items():
			qty_by_row[name] += share

	return qty_by_row


def get_allowed_transfer_qty(required_qty, work_order=None):
	"""Required qty for the Work Order's target qty, plus the Transfer Extra Materials Percentage allowance."""
	extra_pct = flt(
		frappe.db.get_single_value("Manufacturing Settings", "transfer_extra_materials_percentage")
	)
	target_qty = work_order.get_required_qty_for_target(required_qty) if work_order else flt(required_qty)
	return target_qty + flt(required_qty) * extra_pct / 100


def is_row_of_operation(row, operation):
	"""Whether a required item row belongs to a Job Card's operation."""
	if cint(row.operation_row_id) and cint(operation.operation_row_id):
		return cint(row.operation_row_id) == cint(operation.operation_row_id)

	return not row.operation or row.operation == operation.operation


def get_consumed_qty_by_work_order(work_orders):
	"""Return {work_order: {item_code: qty}} consumed by submitted stock entries, returns excluded."""
	ste = frappe.qb.DocType("Stock Entry")
	ste_child = frappe.qb.DocType("Stock Entry Detail")
	item_code = fn.Coalesce(ste_child.original_item, ste_child.item_code)
	query = (
		frappe.qb.from_(ste)
		.inner_join(ste_child)
		.on(ste_child.parent == ste.name)
		.select(ste.work_order, item_code.as_("item_code"), fn.Sum(ste_child.transfer_qty).as_("qty"))
		.where(
			(ste.work_order.isin(work_orders))
			& (ste.purpose.isin(CONSUMPTION_PURPOSES))
			& (ste.docstatus == 1)
			& (IfNull(ste_child.s_warehouse, "") != "")
		)
		.groupby(ste.work_order, item_code)
	)

	consumed = {}
	for d in query.run(as_dict=1):
		consumed.setdefault(d.work_order, frappe._dict())[d.item_code] = flt(d.qty)
	return consumed


def distribute_over_rows(rows, qty_by_item):
	rows_by_item = {}
	for row in rows:
		rows_by_item.setdefault(row.item_code, []).append(row)

	qty_by_row = {}
	for item_code, item_rows in rows_by_item.items():
		_split_item_qty(item_rows, flt(qty_by_item.get(item_code)), qty_by_row)
	return qty_by_row


def _split_item_qty(rows, qty, qty_by_row):
	required_qty = sum(flt(row.required_qty) for row in rows)
	remaining_qty = qty
	for row in rows[:-1]:
		share = qty * flt(row.required_qty) / required_qty if required_qty else 0.0
		qty_by_row[row.name] = share
		remaining_qty -= share
	qty_by_row[rows[-1].name] = remaining_qty
