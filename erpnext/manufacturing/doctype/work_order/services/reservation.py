# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Stock reservation logic for Work Order.

Extracted from work_order.py. ``WorkOrderStockReservation`` wraps a Work Order
document (composition) and owns the reservation-related behaviour; the
module-level helpers are reused by the controller and by Production Plan.
work_order.py re-exports them to preserve whitelist dotted-paths and imports.
"""

from collections import defaultdict
from functools import cached_property

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import Case, CustomFunction, Order
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import cint, flt, parse_json
from frappe.utils.nestedset import get_descendants_of
from pypika import functions as fn
from pypika.terms import ExistsCriterion

from erpnext.controllers.item_close import is_bundle_of_closed_row
from erpnext.manufacturing.doctype.production_plan.services.reservation import hand_off_reserved_stock
from erpnext.stock.doctype.packed_item.packed_item import get_delivered_qty_of_packed_items
from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
	StockReservation,
	clear_reserve_stock_if_disabled,
	get_sre_reserved_qty_details_for_voucher,
	has_reserved_stock,
)
from erpnext.stock.utils import is_group_warehouse

_SCIO_FIELDS = [
	"item_code",
	"name",
	"qty as stock_qty",
	# the produced qty already counts what was delivered
	"produced_qty as stock_reserved_qty",
	"delivery_warehouse as warehouse",
	"parent as voucher_no",
	"parenttype as voucher_type",
]
_SO_FIELDS = [
	"item_code",
	"name",
	"stock_qty",
	"stock_reserved_qty",
	"warehouse",
	"parent as voucher_no",
	"parenttype as voucher_type",
	"delivered_qty",
	"conversion_factor",
]
_PACKED_ITEM_FIELDS = [
	"item_code",
	"name",
	"qty",
	"warehouse",
	"parent_detail_docname",
	"parenttype",
	"parent as voucher_no",
	"parenttype as voucher_type",
]
_SERIAL_BATCH_FIELDS = [
	"`tabSerial and Batch Entry`.`serial_no`",
	"`tabSerial and Batch Entry`.`batch_no`",
	"`tabSerial and Batch Entry`.`qty`",
	"`tabSerial and Batch Bundle`.`warehouse`",
	"`tabSerial and Batch Bundle`.`item_code`",
	"`tabSerial and Batch Bundle`.`voucher_detail_no`",
]
CONSUMPTION_PURPOSES = ("Manufacture", "Material Consumption for Manufacture")


class WorkOrderStockReservation:
	def __init__(self, doc):
		self.doc = doc

	def validate_fg_warehouse_for_reservation(self):
		if not (
			self.doc.reserve_stock
			and self.doc.sales_order
			and not self.doc.subcontracting_inward_order
			and not self.doc.production_plan_sub_assembly_item
		):
			return

		so_items, packed_items = self.get_sales_order_rows(
			["warehouse", "closed"],
			["warehouse", "parenttype", "parent_detail_docname"],
			keep_closed_selected_row=True,
		)
		warehouses = [d.warehouse for d in so_items + packed_items if d.warehouse]
		# an order row on a group warehouse is produced in any warehouse under it, chosen on the work order
		allowed, on_group = set(warehouses), False
		for warehouse in warehouses:
			if frappe.get_cached_value("Warehouse", warehouse, "is_group"):
				on_group = True
				allowed.update(get_descendants_of("Warehouse", warehouse, ignore_permissions=True))

		if on_group:
			if not self.doc.fg_warehouse:
				return
			is_group_warehouse(self.doc.fg_warehouse)

		if warehouses and self.doc.fg_warehouse not in allowed:
			self._throw_warehouse_not_allowed(warehouses)

	def _throw_warehouse_not_allowed(self, warehouses):
		frappe.throw(
			_("Warehouse {0} is not allowed for Sales Order {1}, it should be {2}").format(
				self.doc.fg_warehouse, self.doc.sales_order, warehouses[0]
			),
			title=_("Target Warehouse Reservation Error"),
		)

	def clear_reserve_stock_if_disabled(self):
		"""Subcontracting Inward Work Orders always reserve the customer's materials."""
		if not self.doc.subcontracting_inward_order:
			clear_reserve_stock_if_disabled(self.doc)

	def set_reserve_stock(self):
		for row in self.doc.required_items:
			row.reserve_stock = self.doc.reserve_stock

	def enable_auto_reserve_stock(self):
		if self.doc.is_new() and frappe.db.get_single_value("Stock Settings", "auto_reserve_stock"):
			self.doc.reserve_stock = 1

	def update_stock_reservation(self):
		reserve_stock_for_work_order(self.doc)
		self.doc.db_set("status", self.doc.get_status())

	def update_qty_in_stock_reservation(self, row, transferred_qty, row_wise_serial_batch):
		# `transferred_qty` is the absolute qty transferred to WIP recomputed from submitted stock
		# entries, so this method must also be able to *lower* it (e.g. when a transfer is cancelled).
		# A fully-transferred entry is "Closed"; it must stay eligible here, otherwise cancelling the
		# transfer can never reset its transferred_qty and the Store reservation is lost. Only truly
		# cancelled entries (docstatus 2) are excluded.
		filters = {
			"voucher_no": self.doc.name,
			"item_code": row.item_code,
			"voucher_detail_no": row.name,
			"warehouse": row.source_warehouse,
		}
		for name in self.get_reservations_to_update(filters, "transferred_qty"):
			if name in self.reservations_made_by_transfer:
				self._limit_transferred_qty_to_pending(name)
				continue

			transferred_qty = self._apply_transferred_qty(name, transferred_qty, row_wise_serial_batch)

	def restore_reservations_made_by_transfer(self):
		source_warehouses = {row.name: row.source_warehouse for row in self.doc.required_items}
		released = frappe.get_all(
			"Stock Reservation Entry",
			filters={
				"name": ("in", list(self.reservations_made_by_transfer)),
				"docstatus": 1,
				"transferred_qty": (">", 0),
			},
			fields=["name", "item_code", "warehouse", "voucher_detail_no"],
			order_by="creation",
		)
		released = [d for d in released if d.warehouse == source_warehouses.get(d.voucher_detail_no)]
		sent_to_subcontractor = self._subcontract_transferred_qty_by_item() if released else {}
		for entry in released:
			if (entry.item_code, entry.warehouse) not in sent_to_subcontractor:
				self._restore_unreserved_stock(entry.name)

	def _restore_unreserved_stock(self, name):
		doc = frappe.get_doc("Stock Reservation Entry", name)
		stock = frappe.db.get_value(
			"Bin",
			{"item_code": doc.item_code, "warehouse": doc.warehouse},
			["actual_qty", "reserved_stock"],
			as_dict=True,
		)
		unreserved_qty = max(flt(stock.actual_qty) - flt(stock.reserved_stock), 0)
		transferred_qty = flt(doc.transferred_qty - unreserved_qty, doc.precision("transferred_qty"))
		self._set_transferred_qty(doc, max(transferred_qty, 0))

	def _limit_transferred_qty_to_pending(self, name):
		doc = frappe.get_doc("Stock Reservation Entry", name)
		pending_qty = max(flt(doc.reserved_qty - doc.consumed_qty), 0)
		if doc.docstatus == 1 and flt(doc.transferred_qty) > pending_qty:
			self._set_transferred_qty(doc, pending_qty)

	@staticmethod
	def _set_transferred_qty(doc, transferred_qty):
		doc.db_set("transferred_qty", transferred_qty, update_modified=False)
		doc.update_status()
		doc.update_reserved_stock_in_bin()
		doc.update_reserved_qty_in_voucher()

	@cached_property
	def reservations_made_by_transfer(self) -> set[str]:
		sre = frappe.qb.DocType("Stock Reservation Entry")
		stock_entry = frappe.qb.DocType("Stock Entry")
		return set(
			frappe.qb.from_(sre)
			.inner_join(stock_entry)
			.on((sre.from_voucher_type == "Stock Entry") & (sre.from_voucher_no == stock_entry.name))
			.select(sre.name)
			.where(
				(sre.voucher_type == "Work Order")
				& (sre.voucher_no == self.doc.name)
				& (stock_entry.purpose == "Material Transfer for Manufacture")
			)
			.run(pluck=True)
		)

	def get_reservations_to_update(self, filters: dict, field: str) -> list[str]:
		"""Submitted reservations; on a closed Work Order also the cancelled ones that still hold `field`.

		Serial and batch reservations come first, so a qty one only takes what they did not match.
		"""
		filters, or_filters = self.get_holding_filters(filters, field)
		return frappe.get_all(
			"Stock Reservation Entry",
			filters=filters,
			or_filters=or_filters,
			pluck="name",
			order_by="reservation_based_on desc, creation",
		)

	def get_holding_filters(self, filters: dict, field: str) -> tuple[dict, dict | None]:
		"""Filters for submitted reservations; on a closed Work Order also the cancelled ones that still hold `field`."""
		if self.doc.status == "Closed":
			return {**filters, "docstatus": ("in", [1, 2])}, {"docstatus": 1, field: (">", 0)}

		return {**filters, "docstatus": 1}, None

	def _apply_transferred_qty(self, name, transferred_qty, row_wise_serial_batch):
		if transferred_qty < 0:
			return transferred_qty

		doc = frappe.get_doc("Stock Reservation Entry", name)
		qty_to_update, remaining_qty = self._split_transferred_qty(doc, transferred_qty)
		if qty_to_update < 0:
			return remaining_qty

		if doc.docstatus == 2:
			doc.db_set("transferred_qty", flt(qty_to_update), update_modified=False)
			doc.release_reversed_usage("transferred_qty", row_wise_serial_batch)
		else:
			self._apply_reservation_transfer(doc, qty_to_update, row_wise_serial_batch)

		# a serial and batch reservation keeps only what it matched
		return flt(transferred_qty - doc.transferred_qty, doc.precision("transferred_qty"))

	@staticmethod
	def _split_transferred_qty(doc, transferred_qty):
		qty_to_update = min(flt(transferred_qty), flt(doc.reserved_qty - doc.consumed_qty))
		return qty_to_update, flt(transferred_qty) - qty_to_update

	@staticmethod
	def _apply_reservation_transfer(doc, qty_to_update, row_wise_serial_batch):
		if (doc.has_batch_no or doc.has_serial_no) and doc.reservation_based_on == "Serial and Batch":
			doc.consume_serial_batch_for_material_transfer(row_wise_serial_batch)
			qty_to_update = doc.matched_serial_batch_qty

		doc.db_set("transferred_qty", flt(qty_to_update), update_modified=False)
		if doc.transferred_qty >= doc.reserved_qty:
			doc.db_set("status", "Closed", update_modified=False)

		doc.update_status()
		doc.update_reserved_stock_in_bin()
		doc.update_reserved_qty_in_voucher()

	def update_consumed_qty_in_stock_reservation(self, item, consumed_qty, wip_warehouse):
		filters = {
			"voucher_no": self.doc.name,
			"voucher_detail_no": item.name,
			"warehouse": wip_warehouse,
		}
		if not self.doc.skip_transfer:
			filters["from_voucher_no"] = ("is", "set")

		row_wise_serial_batch = get_row_wise_serial_batch(self.doc.name, CONSUMPTION_PURPOSES)
		names = self.get_reservations_to_update(filters, "consumed_qty")
		for name in sorted(names, key=lambda name: name not in self.reservations_made_by_transfer):
			consumed_qty = self._apply_consumed_qty(name, consumed_qty, row_wise_serial_batch)

	@staticmethod
	def _apply_consumed_qty(name, consumed_qty, row_wise_serial_batch):
		consumed_qty = max(consumed_qty, 0)
		doc = frappe.get_doc("Stock Reservation Entry", name)
		qty_to_update = consumed_qty if consumed_qty < doc.reserved_qty else doc.reserved_qty
		if qty_to_update >= 0:
			doc.db_set("consumed_qty", flt(qty_to_update), update_modified=False)

		if doc.docstatus == 2:
			doc.release_reversed_usage("consumed_qty", row_wise_serial_batch)
		else:
			if (doc.has_batch_no or doc.has_serial_no) and doc.reservation_based_on == "Serial and Batch":
				doc.consume_serial_batch_for_material_transfer(row_wise_serial_batch)
				doc.db_set("consumed_qty", doc.matched_serial_batch_qty, update_modified=False)

			doc.update_status()
			doc.update_reserved_stock_in_bin()
			doc.update_reserved_qty_in_voucher()

		# a serial and batch reservation keeps only what it matched
		return flt(consumed_qty - doc.consumed_qty, doc.precision("consumed_qty"))

	def validate_reserved_qty(self):
		sre_details = get_sre_details(self.doc.name)
		for item in self.doc.required_items:
			if details := sre_details.get(item.name):
				if details.reserved_qty < details.consumed_qty:
					frappe.throw(
						_("Consumed Qty {0} cannot be greater than Reserved Qty {1} for item {2}").format(
							details.consumed_qty, details.reserved_qty, item.item_code
						)
					)

	def set_reserved_qty_for_wip_and_fg(self, stock_entry):
		if stock_entry.is_return:
			return

		stock_entry.reload()
		items = self._reservation_items_for(stock_entry)
		if not items:
			return

		reserve_stock_for_work_order(self.doc, list(items.values()), is_transfer=False, notify=True)

	def _reservation_items_for(self, stock_entry):
		is_finished_good = stock_entry.purpose == "Manufacture" and (
			self.doc.sales_order
			or self.doc.production_plan_sub_assembly_item
			or self.doc.subcontracting_inward_order
			or stock_entry.job_card
		)
		if is_finished_good:
			return self.get_finished_goods_for_reservation(stock_entry)
		if stock_entry.purpose == "Material Transfer for Manufacture":
			return self.get_list_of_materials_for_reservation(stock_entry)
		return frappe._dict()

	def get_list_of_materials_for_reservation(self, stock_entry):
		items = frappe._dict()
		voucher_detail_no = {d.item_code: d.name for d in self.doc.required_items}

		for row in stock_entry.items:
			if row.item_code not in items:
				items[row.item_code] = self._material_reservation_row(stock_entry, row, voucher_detail_no)
			else:
				items[row.item_code]["stock_qty"] += row.transfer_qty
				if row.serial_and_batch_bundle:
					items[row.item_code]["serial_and_batch_bundles"].append(row.serial_and_batch_bundle)

		return items

	def _material_reservation_row(self, stock_entry, row, voucher_detail_no):
		return frappe._dict(
			{
				"voucher_no": self.doc.name,
				"voucher_type": self.doc.doctype,
				"voucher_detail_no": voucher_detail_no.get(row.original_item or row.item_code),
				"item_code": row.item_code,
				"warehouse": row.t_warehouse,
				"stock_qty": row.transfer_qty,
				"from_voucher_no": stock_entry.name,
				"from_voucher_type": stock_entry.doctype,
				"from_voucher_detail_no": row.name,
				"serial_and_batch_bundles": [row.serial_and_batch_bundle],
			}
		)

	def get_finished_goods_for_reservation(self, stock_entry):
		item_details = self._finished_goods_item_details(stock_entry)
		if item_details is None:
			return

		items = frappe._dict()
		unreserved_qty = {row.name: row.transfer_qty for row in stock_entry.items}
		for item in item_details:
			self._reserve_finished_good(items, item, stock_entry, unreserved_qty)
		return items

	def _finished_goods_item_details(self, stock_entry):
		if self.doc.production_plan_sub_assembly_item:
			# Reserve the sub-assembly item for the final product for the work order.
			return self.get_wo_details()
		if self.doc.subcontracting_inward_order:
			return self.get_scio_details()
		if stock_entry.job_card:
			# Reserve the final product for the job card.
			finished_good = frappe.db.get_value("Job Card", stock_entry.job_card, "finished_good")
			if finished_good == self.doc.production_item:
				return None
			return self.get_items_to_reserve_for_job_card(stock_entry, finished_good)
		# Reserve the final product for the sales order.
		return self.get_so_details()

	def _reserve_finished_good(self, items, item, stock_entry, unreserved_qty):
		"""Reserve the voucher row's open qty from finished goods no other row took."""
		precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
		qty_to_reserve = flt(
			flt(item.stock_qty)
			- flt(item.stock_reserved_qty)
			- flt(item.get("delivered_qty")) * flt(item.get("conversion_factor") or 1),
			precision,
		)
		if qty_to_reserve <= 0:
			return

		warehouse = self._reservation_warehouse(item)
		for row in stock_entry.items:
			reserved_qty = min(qty_to_reserve, unreserved_qty[row.name])
			if reserved_qty <= 0 or not self._is_reservable_fg_row(row, item, warehouse):
				continue

			unreserved_qty[row.name] = flt(unreserved_qty[row.name] - reserved_qty, precision)
			qty_to_reserve = flt(qty_to_reserve - reserved_qty, precision)
			if item.name not in items:
				items[item.name] = self._fg_reservation_row(item, row, reserved_qty, stock_entry)
			else:
				items[item.name]["stock_qty"] += reserved_qty

	@staticmethod
	def _is_reservable_fg_row(row, item, warehouse):
		return bool(
			row.t_warehouse
			and row.is_finished_item
			and row.t_warehouse == warehouse
			and row.item_code == item.item_code
		)

	@staticmethod
	def _reservation_warehouse(item):
		if (
			item.get("parenttype") == "Work Order"
			and item.get("skip_transfer")
			and item.get("from_wip_warehouse")
		):
			return item.wip_warehouse
		return item.warehouse

	@staticmethod
	def _fg_reservation_row(item, row, reserved_qty, stock_entry):
		return frappe._dict(
			{
				"voucher_no": item.voucher_no,
				"voucher_type": item.voucher_type,
				"voucher_detail_no": item.name,
				"item_code": row.item_code,
				"warehouse": row.t_warehouse,
				"stock_qty": reserved_qty,
				"from_voucher_no": stock_entry.name,
				"from_voucher_type": stock_entry.doctype,
				"from_voucher_detail_no": row.name,
				"serial_and_batch_bundles": [row.serial_and_batch_bundle],
			}
		)

	def get_items_to_reserve_for_job_card(self, stock_entry, finished_good):
		for row in stock_entry.items:
			if row.item_code == finished_good:
				return self._job_card_reservation_details(stock_entry, row, finished_good)
		return []

	def _job_card_reservation_details(self, stock_entry, row, finished_good):
		name = frappe.db.get_value(
			"Work Order Item", {"item_code": finished_good, "parent": self.doc.name}, "name"
		)
		pending_qty = row.qty - self._reserved_qty_for_job_card(finished_good, name, row.t_warehouse)
		if pending_qty <= 0:
			return []

		return [
			frappe._dict(
				{
					"item_code": row.item_code,
					"stock_qty": pending_qty,
					"stock_reserved_qty": 0,
					"warehouse": row.t_warehouse,
					"voucher_no": stock_entry.work_order,
					"voucher_type": "Work Order",
					"name": name,
					"delivered_qty": 0,
				}
			)
		]

	def _reserved_qty_for_job_card(self, finished_good, name, warehouse):
		sres = frappe.get_all(
			"Stock Reservation Entry",
			fields=["reserved_qty"],
			filters={
				"voucher_no": self.doc.name,
				"item_code": finished_good,
				"voucher_detail_no": name,
				"warehouse": warehouse,
				"docstatus": 1,
				"status": "Reserved",
			},
		)
		return sum(d.reserved_qty for d in sres)

	def get_wo_details(self):
		wo = frappe.qb.DocType("Work Order")
		item = frappe.qb.DocType("Work Order Item")
		query = (
			frappe.qb.from_(wo)
			.inner_join(item)
			.on(wo.name == item.parent)
			.select(
				item.name,
				item.required_qty.as_("stock_qty"),
				item.transferred_qty.as_("delivered_qty"),
				item.stock_reserved_qty,
				item.source_warehouse.as_("warehouse"),
				wo.wip_warehouse,
				wo.skip_transfer,
				wo.from_wip_warehouse,
				item.parenttype,
				item.item_code,
				item.parent.as_("voucher_no"),
				item.parenttype.as_("voucher_type"),
			)
			.where(self._wo_details_filter(wo, item))
		)
		return query.run(as_dict=1)

	def _wo_details_filter(self, wo, item):
		return (
			(item.item_code == self.doc.production_item)
			& (wo.docstatus == 1)
			& (wo.status != "Closed")
			& (wo.production_plan == self.doc.production_plan)
			& (IfNull(wo.production_plan_sub_assembly_item, "") != self.doc.production_plan_sub_assembly_item)
		)

	def get_scio_details(self):
		return frappe.get_all(
			"Subcontracting Inward Order Item",
			filters={"name": self.doc.subcontracting_inward_order_item, "docstatus": 1},
			fields=_SCIO_FIELDS,
		)

	def get_so_details(self):
		if frappe.db.get_value("Sales Order", self.doc.sales_order, "status") == "Closed":
			return []

		so_items, packed_items = self.get_sales_order_rows([*_SO_FIELDS, "closed"], _PACKED_ITEM_FIELDS)
		return so_items + self.set_packed_item_qty(packed_items)

	def get_sales_order_rows(self, so_item_fields, packed_item_fields, keep_closed_selected_row=False):
		filters = {"parent": self.doc.sales_order, "item_code": self.doc.production_item, "docstatus": 1}
		row = self.get_sales_order_row()
		so_items = frappe.get_all(
			"Sales Order Item",
			filters={**filters, "name": row} if row else filters,
			fields=so_item_fields,
			order_by="idx",
		)
		packed_items = frappe.get_all(
			"Packed Item",
			filters={**filters, "parenttype": "Sales Order"},
			or_filters={"name": row, "parent_detail_docname": row} if row else None,
			fields=packed_item_fields,
			order_by="idx",
		)
		if not (keep_closed_selected_row and row):
			so_items = [d for d in so_items if not d.closed]
			packed_items = [d for d in packed_items if not is_bundle_of_closed_row(d)]
		return so_items, packed_items

	def get_sales_order_row(self):
		if self.doc.production_plan_item:
			packed_item = frappe.db.get_value(
				"Production Plan Item", self.doc.production_plan_item, "sales_order_packed_item"
			)
			if packed_item:
				return packed_item
		return self.doc.sales_order_item

	def set_packed_item_qty(self, packed_items):
		if not packed_items:
			return packed_items

		reserved = get_sre_reserved_qty_details_for_voucher("Sales Order", self.doc.sales_order)
		delivered_qty = get_delivered_qty_of_packed_items([d.name for d in packed_items])
		for packed_item in packed_items:
			packed_item.stock_qty = packed_item.qty
			packed_item.stock_reserved_qty = flt(reserved.get(packed_item.name))
			packed_item.delivered_qty = delivered_qty[packed_item.name]
		return packed_items

	def get_voucher_details(self, stock_entry):
		if stock_entry.purpose == "Manufacture" and self.doc.sales_order:
			return frappe._dict({self.doc.production_item: self._so_voucher_detail()})
		return frappe._dict({d.item_code: d.name for d in self.doc.required_items})

	def _so_voucher_detail(self):
		return frappe.db.get_value(
			"Sales Order Item",
			{
				"parent": self.doc.sales_order,
				"item_code": self.doc.production_item,
				"docstatus": 1,
				"stock_reserved_qty": 0,
			},
			["name", "stock_qty", "stock_reserved_qty"],
			as_dict=1,
		)

	def cancel_reserved_qty_for_wip_and_fg(self, ste_doc):
		# Reservations created by this stock entry are identified by `from_voucher_no`. They can be
		# held against the Work Order *or* against another voucher -- e.g. the finished good of an
		# SO-linked Work Order is reserved against the Sales Order. They must be cancelled directly:
		# routing through the Work-Order-scoped `cancel_stock_reservation_entries` would silently skip
		# any entry whose `voucher_type`/`voucher_no` is not the Work Order, leaving the finished good
		# reserved and making the manufacture impossible to cancel (NegativeStockError).
		cancelled = False
		sres_by_row = {}
		for sre in frappe.get_all(
			"Stock Reservation Entry",
			filters={
				"from_voucher_no": ste_doc.name,
				"from_voucher_detail_no": ["in", [row.name for row in ste_doc.items]],
				"docstatus": 1,
			},
			fields=["name", "from_voucher_detail_no"],
		):
			sres_by_row.setdefault(sre.from_voucher_detail_no, []).append(sre.name)

		for row in ste_doc.items:
			for name in sres_by_row.get(row.name, []):
				frappe.get_doc("Stock Reservation Entry", name).cancel()
				cancelled = True

		if cancelled:
			self.doc.reload()
			self.doc.db_set("status", self.doc.get_status())

	def release_reserved_qty_for_subcontract_transfer(self):
		"""Free this Work Order's own reservation for items sent to a subcontractor.

		A ``Send to Subcontractor`` Stock Entry raised against a Work Order consumes stock that
		the same Work Order reserved (e.g. the semi-finished item of a subcontracted operation).
		The sent qty is recorded as ``transferred_qty`` on the matching Stock Reservation Entries
		so the negative-stock guard stops treating it as reserved for "other transactions". The
		figure is recomputed from every submitted ``Send to Subcontractor`` entry for the Work
		Order, so it self-corrects on cancellation / reposting.

		Note: only qty-based reservations are handled here; serial/batch reservations are left to
		the existing material-transfer machinery.
		"""
		sent = self._subcontract_transferred_qty_by_item()

		entries = frappe.get_all(
			"Stock Reservation Entry",
			filters={"voucher_no": self.doc.name, "voucher_type": "Work Order", "docstatus": 1},
			fields=["name", "item_code", "warehouse", "reservation_based_on"],
			order_by="creation",
		)

		for entry in entries:
			if entry.reservation_based_on == "Serial and Batch":
				continue

			key = (entry.item_code, entry.warehouse)
			sre = frappe.get_doc("Stock Reservation Entry", entry.name)

			# Cap at what is still reservable (qty not already delivered/consumed). Always set the
			# value -- including back to 0 when nothing (or less) is now sent -- so cancelling a
			# transfer restores the reservation.
			available = flt(sre.reserved_qty) - flt(sre.consumed_qty) - flt(sre.delivered_qty)
			qty_to_set = max(min(flt(sent.get(key, 0.0)), available), 0.0)
			if key in sent:
				sent[key] = flt(sent[key]) - qty_to_set

			if flt(sre.transferred_qty) == qty_to_set:
				continue

			sre.db_set("transferred_qty", qty_to_set, update_modified=False)
			sre.update_status()
			sre.update_reserved_stock_in_bin()
			sre.update_reserved_qty_in_voucher()

		self.doc.reload()
		self.doc.refresh_status()

	def _subcontract_transferred_qty_by_item(self):
		"""Qty sent to subcontractors for this Work Order, keyed by (item_code, source warehouse).

		The transfer Stock Entries are linked to the Work Order through its subcontracted Job Cards
		(Job Card -> Subcontracting Order / Purchase Order -> Send to Subcontractor entry), since the
		entry itself does not retain ``work_order``. Only submitted (docstatus 1) entries contribute,
		so a cancelled transfer drops out and the reservation is restored on the next recompute.
		"""
		job_cards = frappe.get_all(
			"Job Card", filters={"work_order": self.doc.name, "is_subcontracted": 1}, pluck="name"
		)
		if not job_cards:
			return {}

		sco_names = frappe.get_all(
			"Subcontracting Order Item", filters={"job_card": ["in", job_cards]}, pluck="parent"
		)
		po_names = frappe.get_all(
			"Purchase Order Item", filters={"job_card": ["in", job_cards]}, pluck="parent"
		)
		if not sco_names and not po_names:
			return {}

		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")

		link = None
		if sco_names:
			link = ste.subcontracting_order.isin(list(set(sco_names)))
		if po_names:
			po_link = ste.purchase_order.isin(list(set(po_names)))
			link = po_link if link is None else (link | po_link)

		rows = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.select(ste_child.item_code, ste_child.s_warehouse, fn.Sum(ste_child.transfer_qty).as_("qty"))
			.where(
				(ste.docstatus == 1)
				& (ste.purpose == "Send to Subcontractor")
				& (ste_child.s_warehouse.isnotnull())
				& link
			)
			.groupby(ste_child.item_code, ste_child.s_warehouse)
		).run(as_dict=1)
		return {(d.item_code, d.s_warehouse): flt(d.qty) for d in rows}


@frappe.whitelist()
def make_stock_reservation_entries(
	doc: str | dict, items: str | list | None = None, is_transfer: bool = True, notify: bool = False
):
	"""Whitelisted entry point: verify Work Order write access, then reserve stock."""
	if isinstance(doc, str | dict):
		doc = parse_json(doc)
		doc = frappe.get_doc("Work Order", doc.get("name"))

	frappe.has_permission("Work Order", "write", doc=doc, throw=True)
	reserve_stock_for_work_order(doc, items=items, is_transfer=is_transfer, notify=notify)


def reserve_stock_for_work_order(
	doc: Document, items: str | list | None = None, is_transfer: bool = True, notify: bool = False
):
	"""Reserve (or transfer/cancel) stock for a Work Order. Internal: no permission check.

	Called both by the whitelisted entry point above and from the Work Order /
	Stock Entry lifecycle, where the triggering user may legitimately lack direct
	Work Order write access.
	"""
	is_transfer = cint(is_transfer)
	if items and isinstance(items, str):
		items = parse_json(items)

	sre = StockReservation(doc, items=items)
	if doc.docstatus == 2 or doc.status == "Closed":
		sre.cancel_stock_reservation_entries()
	elif doc.docstatus == 1:
		_reserve_or_transfer(sre, doc, is_transfer)

	doc.reload()
	doc.db_set("status", doc.get_status())


def _reserve_or_transfer(sre, doc, is_transfer):
	if doc.production_plan and is_transfer and has_reserved_stock("Production Plan", doc.production_plan):
		hand_off_reserved_stock(doc.production_plan, "Work Order", sre.items)
	elif doc.subcontracting_inward_order and is_transfer:
		doc.set_qty_change()
		sre.transfer_reservation_entries_to(
			doc.subcontracting_inward_order,
			from_doctype="Subcontracting Inward Order",
			to_doctype="Work Order",
			against_fg_item=doc.subcontracting_inward_order_item,
			qty_change=doc.get("qty_change"),
		)
	elif sre.make_stock_reservation_entries():
		frappe.msgprint(_("Stock Reservation Entries Created"), alert=True)


@frappe.whitelist()
def cancel_stock_reservation_entries(doc: str | dict, sre_list: str | list):
	"""Whitelisted entry point: verify Work Order write access, then cancel reservations."""
	if isinstance(doc, str | dict):
		doc = parse_json(doc)
		doc = frappe.get_doc("Work Order", doc.get("name"))

	frappe.has_permission("Work Order", "write", doc=doc, throw=True)
	unreserve_stock_for_work_order(doc, sre_list)


def unreserve_stock_for_work_order(doc: Document, sre_list: str | list):
	"""Cancel stock reservation entries for a Work Order. Internal: no permission check."""
	sre = StockReservation(doc)
	sre.cancel_stock_reservation_entries(sre_list)

	doc.reload()
	doc.db_set("status", doc.get_status())


def get_sre_details(work_order):
	sre_details = frappe._dict()
	data = frappe.get_all(
		"Stock Reservation Entry",
		filters={"voucher_no": work_order, "docstatus": 1},
		fields=[
			"item_code",
			"warehouse",
			"reserved_qty",
			"transferred_qty",
			"consumed_qty",
			"voucher_detail_no",
		],
	)
	for row in data:
		_accumulate_sre_details(sre_details, row)
	return sre_details


def _accumulate_sre_details(sre_details, row):
	existing = sre_details.get(row.voucher_detail_no)
	if not existing:
		sre_details[row.voucher_detail_no] = row
		return

	existing.reserved_qty += row.reserved_qty
	existing.transferred_qty += row.transferred_qty
	existing.consumed_qty += row.consumed_qty


def get_consumed_qty(work_order, item_code):
	stock_entry = frappe.qb.DocType("Stock Entry")
	stock_entry_detail = frappe.qb.DocType("Stock Entry Detail")
	result = (
		frappe.qb.from_(stock_entry)
		.inner_join(stock_entry_detail)
		.on(stock_entry_detail.parent == stock_entry.name)
		.select(fn.Sum(stock_entry_detail.transfer_qty).as_("qty"))
		.where(_consumed_qty_filter(stock_entry, stock_entry_detail, work_order, item_code))
	).run()
	return flt(result[0][0]) if result else 0


def _consumed_qty_filter(stock_entry, stock_entry_detail, work_order, item_code):
	return (
		(stock_entry.work_order == work_order)
		& (stock_entry.purpose.isin(CONSUMPTION_PURPOSES))
		& (stock_entry.docstatus == 1)
		& (IfNull(stock_entry_detail.s_warehouse, "") != "")
		# An attributed row belongs to its original requirement, not both item codes.
		& (fn.Coalesce(stock_entry_detail.original_item, stock_entry_detail.item_code) == item_code)
	)


def get_reserved_qty_for_production(item_code: str, warehouse: str) -> float:
	"""Get total reserved quantity for any item in specified warehouse"""
	wo = frappe.qb.DocType("Work Order")
	wo_item = frappe.qb.DocType("Work Order Item")
	stock_uom = frappe.get_cached_value("Item", item_code, "stock_uom")
	round_up = cint(frappe.get_cached_value("UOM", stock_uom, "must_be_whole_number"))
	required_qty = _target_required_qty(wo, wo_item, round_up)

	query = (
		frappe.qb.from_(wo)
		.from_(wo_item)
		.select(Sum(_production_reserved_qty_field(wo, wo_item, required_qty)))
		.where(
			(wo_item.item_code == item_code)
			& (wo_item.parent == wo.name)
			& (wo.docstatus == 1)
			& (wo_item.source_warehouse == warehouse)
			& (wo.status.notin(["Stopped", "Completed", "Closed"]))
			& ((required_qty > wo_item.transferred_qty) | (required_qty > wo_item.consumed_qty))
			& ExistsCriterion(_earlier_operation_making_item(wo, wo_item)).negate()
		)
	)
	return query.run()[0][0] or 0.0


def _earlier_operation_making_item(wo, wo_item):
	"""An earlier operation of the Work Order that makes the row's item for the operation using it."""
	operation = frappe.qb.DocType("Work Order Operation")
	return (
		frappe.qb.from_(operation)
		.select(operation.name)
		.where(
			(operation.parent == wo.name)
			& (operation.finished_good == wo_item.item_code)
			& (operation.idx < wo_item.operation_row_id)
		)
	)


def _target_required_qty(wo, wo_item, round_up):
	"""Required qty for the Work Order's target qty, which includes lost qty it makes again.
	A whole number UOM rounds it up, as `WorkOrder.get_required_qty_for_target` does."""
	target_required_qty = wo_item.required_qty * (wo.qty + wo.process_loss_qty) / wo.qty
	if round_up:
		target_required_qty = CustomFunction("CEIL", ["qty"])(target_required_qty)

	return (
		Case()
		.when(
			(wo.complete_work_order_based_on == "Manufactured Qty") & (wo.process_loss_qty > 0),
			target_required_qty,
		)
		.else_(wo_item.required_qty)
	)


def _production_reserved_qty_field(wo, wo_item, required_qty):
	qty_field = Case()
	qty_field = qty_field.when((wo.skip_transfer == 0) & (wo_item.transferred_qty > required_qty), 0.0)
	qty_field = qty_field.when(wo.skip_transfer == 0, required_qty - wo_item.transferred_qty)
	qty_field = qty_field.when(wo_item.consumed_qty > required_qty, 0.0)
	qty_field = qty_field.else_(required_qty - wo_item.consumed_qty)
	# what Subcontracting Orders took over is their demand, not the Work Order's, even when they
	# send what the Work Order already transferred
	not_subcontracted = required_qty - wo_item.subcontracted_qty
	return (
		Case()
		.when(not_subcontracted <= 0, 0.0)
		.when(not_subcontracted < qty_field, not_subcontracted)
		.else_(qty_field)
	)


def get_row_wise_serial_batch(work_order, purpose=None):
	purpose = purpose or "Material Transfer for Manufacture"
	purposes = [purpose] if isinstance(purpose, str) else purpose
	stock_entries = frappe.get_all(
		"Stock Entry",
		filters={"work_order": work_order, "purpose": ("in", purposes), "docstatus": 1},
		pluck="name",
	)

	row_wise_serial_batch = {}
	for entry in _serial_batch_entries(stock_entries):
		_accumulate_serial_batch(row_wise_serial_batch, entry)
	return row_wise_serial_batch


def _serial_batch_entries(stock_entries):
	return frappe.get_all(
		"Serial and Batch Bundle",
		fields=_SERIAL_BATCH_FIELDS,
		filters=[
			["Serial and Batch Bundle", "voucher_type", "=", "Stock Entry"],
			["Serial and Batch Bundle", "voucher_no", "in", stock_entries],
			["Serial and Batch Bundle", "voucher_detail_no", "is", "set"],
			["Serial and Batch Bundle", "docstatus", "<", 2],
			["Serial and Batch Bundle", "is_cancelled", "=", 0],
			["Serial and Batch Entry", "qty", "<", 0],
		],
	)


def _accumulate_serial_batch(row_wise_serial_batch, entry):
	key = (entry.item_code, entry.warehouse)
	details = row_wise_serial_batch.setdefault(
		key, frappe._dict({"serial_nos": set(), "batch_nos": defaultdict(float)})
	)
	if entry.serial_no:
		details.serial_nos.add(entry.serial_no)
	if entry.batch_no:
		details.batch_nos[entry.batch_no] += abs(entry.qty)


def release_unused_inward_reservations(
	scio: str, short_qty: dict[str, float], lower_voucher_qty: bool = False
) -> None:
	"""Give each inward order row back, up to its `short_qty`, the customer material Work Orders hold beyond their required or used qty; `lower_voucher_qty` when that material is gone for good."""
	precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
	sres = get_inward_reservations(scio, list(short_qty))
	unused_qty = get_unused_inward_qty(sres)
	for sre in sres:
		release_qty = flt(
			min(
				sre.reserved_qty - sre.used_qty,
				unused_qty[sre.voucher_detail_no],
				short_qty[sre.from_voucher_detail_no],
			),
			precision,
		)
		if release_qty <= 0:
			continue

		released_qty = release_inward_reservation(sre, release_qty, lower_voucher_qty)
		unused_qty[sre.voucher_detail_no] -= released_qty
		short_qty[sre.from_voucher_detail_no] -= released_qty


def restore_inward_reservations(scio: str, return_qty: dict[str, float]) -> None:
	"""Give Work Orders back, up to `return_qty` per inward order row, the customer material a return released from them."""
	precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
	free_qty = get_sre_reserved_qty_details_for_voucher("Subcontracting Inward Order", scio)
	for sre in get_inward_reservations(scio, list(return_qty)):
		restore_qty = flt(
			min(
				sre.voucher_qty - sre.reserved_qty,
				flt(free_qty.get(sre.from_voucher_detail_no)),
				return_qty[sre.from_voucher_detail_no],
			),
			precision,
		)
		if restore_qty <= 0:
			continue

		release_inward_reservation(sre, -restore_qty)
		free_qty[sre.from_voucher_detail_no] -= restore_qty
		return_qty[sre.from_voucher_detail_no] -= restore_qty


def get_unused_inward_qty(sres: list[dict]) -> dict[str, float]:
	"""Reserved qty of each Work Order row beyond its need."""
	sres_by_row = defaultdict(list)
	for sre in sres:
		sres_by_row[sre.voucher_detail_no].append(sre)

	unused_qty = {}
	for voucher_detail_no, rows in sres_by_row.items():
		needed_qty = max(rows[0].required_qty, sum(row.used_qty for row in rows))
		unused_qty[voucher_detail_no] = sum(row.reserved_qty for row in rows) - needed_qty

	return unused_qty


def get_inward_reservations(scio: str, scio_details: list[str]) -> list[dict]:
	"""Qty based Work Order reservations taken from these inward order rows, newest first, locked for update."""
	sre = frappe.qb.DocType("Stock Reservation Entry")
	wo_item = frappe.qb.DocType("Work Order Item")
	return (
		frappe.qb.from_(sre)
		.inner_join(wo_item)
		.on(wo_item.name == sre.voucher_detail_no)
		.select(
			sre.name,
			sre.voucher_detail_no,
			sre.from_voucher_detail_no,
			sre.reserved_qty,
			sre.voucher_qty,
			(sre.delivered_qty + sre.transferred_qty + sre.consumed_qty).as_("used_qty"),
			wo_item.required_qty,
		)
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == "Work Order")
			& (sre.from_voucher_type == "Subcontracting Inward Order")
			& (sre.reservation_based_on == "Qty")
			& (sre.from_voucher_no == scio)
			& (sre.from_voucher_detail_no.isin(scio_details))
		)
		.orderby(sre.creation, order=Order.desc)
		.for_update()
	).run(as_dict=True)


def release_inward_reservation(sre: dict, qty: float, lower_voucher_qty: bool = False) -> float:
	"""Lower a Work Order reservation by `qty` (raise it when negative), not below what it used, and give the change back to the inward order reservation it came from."""
	doc = frappe.get_doc("Stock Reservation Entry", sre.name, for_update=True)
	used_qty = doc.delivered_qty + doc.transferred_qty + doc.consumed_qty
	reserved_qty = flt(max(doc.reserved_qty - qty, used_qty), doc.precision("reserved_qty"))
	released_qty = doc.reserved_qty - reserved_qty
	doc.db_set("reserved_qty", reserved_qty, update_modified=False)
	if lower_voucher_qty:
		doc.db_set(
			"voucher_qty",
			flt(doc.voucher_qty - released_qty, doc.precision("voucher_qty")),
			update_modified=False,
		)
	doc.update_status()
	doc.update_reserved_qty_in_voucher()
	doc.update_delivered_qty_in_from_voucher_reservations()
	doc.update_reserved_stock_in_bin()
	return released_qty
