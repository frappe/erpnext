# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json
from collections import OrderedDict, defaultdict
from itertools import groupby

import frappe
from frappe import _, bold
from frappe.model.document import Document
from frappe.model.mapper import map_child_doc
from frappe.query_builder import Case
from frappe.query_builder.custom import GROUP_CONCAT
from frappe.query_builder.functions import Coalesce, Locate, Replace, Round, Sum
from frappe.utils import ceil, cint, cstr, floor, flt, get_link_to_form
from frappe.utils.nestedset import get_descendants_of
from pypika.terms import ExistsCriterion

from erpnext.selling.doctype.sales_order.sales_order import (
	make_delivery_note as create_delivery_note_from_sales_order,
)
from erpnext.selling.doctype.sales_order.sales_order import (
	make_sales_invoice as create_sales_invoice_from_sales_order,
)
from erpnext.stock.doctype.packed_item.packed_item import (
	get_component_stock_qty_per_unit,
	get_ordered_qty_per_unit,
	get_packed_items_of_order_rows,
	get_product_bundle_items,
	pop_order_packed_item,
)
from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
	get_auto_batch_nos,
	get_batch_qty_for_stock,
	get_reserved_serial_nos_for_sre,
)
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.get_item_details import get_company_total_stock, get_conversion_factor
from erpnext.stock.serial_batch_bundle import (
	SerialBatchCreation,
	get_batches_from_bundle,
	get_serial_nos_from_bundle,
)
from erpnext.utilities.query import get_user_permission_conditions_qb
from erpnext.utilities.transaction_base import TransactionBase


class MissingWarehouseValidationError(frappe.ValidationError):
	pass


class IncorrectWarehouseValidationError(frappe.ValidationError):
	pass


# TODO: Prioritize SO or WO group warehouse


class PickList(TransactionBase):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.pick_list_item.pick_list_item import PickListItem

		amended_from: DF.Link | None
		company: DF.Link
		consider_rejected_warehouses: DF.Check
		customer: DF.Link | None
		customer_name: DF.Data | None
		delivery_status: DF.Literal["Not Delivered", "Fully Delivered", "Partly Delivered"]
		for_qty: DF.Float
		group_same_items: DF.Check
		ignore_pricing_rule: DF.Check
		locations: DF.Table[PickListItem]
		material_request: DF.Link | None
		naming_series: DF.Literal["STO-PICK-.YYYY.-"]
		parent_warehouse: DF.Link | None
		per_delivered: DF.Percent
		pick_manually: DF.Check
		prompt_qty: DF.Check
		purpose: DF.Literal["Material Transfer for Manufacture", "Material Transfer", "Delivery"]
		scan_barcode: DF.Data | None
		scan_mode: DF.Check
		status: DF.Literal[
			"Draft", "Open", "Partly Delivered", "Partially Transferred", "Completed", "Cancelled"
		]
		work_order: DF.Link | None
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.status_updater = [
			{
				"source_dt": "Pick List Item",
				"target_dt": "Material Request Item",
				"target_field": "picked_qty",
				"target_parent_dt": "Material Request",
				"target_parent_field": "",
				"join_field": "material_request_item",
				"target_ref_field": "stock_qty",
				"source_field": "picked_qty",
				"validate_overflow": False,
			}
		]

	def onload(self) -> None:
		if frappe.get_cached_value("Stock Settings", None, "enable_stock_reservation"):
			if self.has_unreserved_stock():
				self.set_onload("has_unreserved_stock", True)

		if self.has_reserved_stock():
			self.set_onload("has_reserved_stock", True)

		if self.docstatus.is_draft() and not hasattr(self, "_action"):
			company = self.company

			for item in self.get("locations"):
				details = get_item_details(item.item_code, item.uom, item.warehouse, company)
				# validate sets it, from the ordered row when there is one
				details.pop("conversion_factor", None)
				item.update(details)

	def validate(self):
		self.set_stock_qty()
		self.validate_uom_is_integer("uom", "qty", "Pick List Item")
		self.validate_uom_is_integer("stock_uom", ["stock_qty", "picked_qty"], "Pick List Item")
		self.validate_expired_batches()
		self.validate_for_qty()
		self.validate_stock_qty()
		self.check_serial_no_status()
		self.validate_with_previous_doc()

	def set_stock_qty(self):
		if not self.docstatus.is_draft() and getattr(self, "_action", None) != "submit":
			return

		conversion_factors = get_uom_conversion_factors(
			{row.item_code for row in self.locations if row.item_code}
		)
		ordered_conversion_factors = self.get_ordered_conversion_factors()
		for row in self.locations:
			if not row.item_code:
				continue

			stock_uom = frappe.get_cached_value("Item", row.item_code, "stock_uom")
			row.stock_uom = stock_uom
			row.uom = row.uom or stock_uom
			ordered_row = not row.product_bundle_item and (row.sales_order_item or row.material_request_item)
			if row.uom == stock_uom:
				row.conversion_factor = 1
			elif (ordered_row, row.item_code, row.uom) in ordered_conversion_factors:
				row.conversion_factor = ordered_conversion_factors[(ordered_row, row.item_code, row.uom)]
			elif (row.item_code, row.uom) in conversion_factors:
				row.conversion_factor = conversion_factors[(row.item_code, row.uom)]

			row.stock_qty = flt(flt(row.qty) * flt(row.conversion_factor), row.precision("stock_qty"))

	def get_ordered_conversion_factors(self) -> dict:
		"""Conversion factors of the Sales Order and Material Request rows, keyed by row name, item and UOM."""
		conversion_factors = {}
		for doctype, field in (
			("Sales Order Item", "sales_order_item"),
			("Material Request Item", "material_request_item"),
		):
			names = {row.get(field) for row in self.locations if row.get(field)}
			if not names:
				continue

			for row in frappe.get_all(
				doctype,
				filters={"name": ("in", list(names))},
				fields=["name", "item_code", "uom", "conversion_factor"],
			):
				conversion_factors[(row.name, row.item_code, row.uom)] = flt(row.conversion_factor)

		return conversion_factors

	def before_save(self):
		self.update_status()
		if not self.pick_manually:
			self.set_item_locations()

		if self.get("locations"):
			self.validate_sales_order_percentage()
			self.validate_warehouses()

	def validate_stock_qty(self):
		for row in self.get("locations"):
			row_qty = self.get_qty_to_pick(row)
			if not row_qty:
				continue

			if row.batch_no:
				batch_qty = get_batch_qty_for_stock(row.batch_no, row.warehouse, item_code=row.item_code)

				if row_qty > batch_qty:
					frappe.throw(
						_(
							"At Row #{0}: The picked quantity {1} for the item {2} is greater than available stock {3} for the batch {4} in the warehouse {5}. Please restock the item."
						).format(
							row.idx,
							row_qty,
							row.item_code,
							batch_qty,
							row.batch_no,
							bold(row.warehouse),
						),
						title=_("Insufficient Stock"),
					)

				continue

			bin_qty = flt(
				frappe.db.get_value(
					"Bin",
					{"item_code": row.item_code, "warehouse": row.warehouse},
					"actual_qty",
				)
			)

			if row_qty > bin_qty:
				frappe.throw(
					_(
						"At Row #{0}: The picked quantity {1} for the item {2} is greater than available stock {3} in the warehouse {4}."
					).format(row.idx, row_qty, bold(row.item_code), bin_qty, bold(row.warehouse)),
					title=_("Insufficient Stock"),
				)

	def get_qty_to_pick(self, row):
		if row.picked_qty or self.scan_mode or not self.docstatus.is_submitted():
			return flt(row.picked_qty)

		return flt(row.stock_qty)

	def validate_warehouses(self):
		for location in self.locations:
			if not location.warehouse:
				frappe.throw(
					_("Row {0}: Warehouse is required").format(location.idx),
					title=_("Missing Warehouse"),
					exc=MissingWarehouseValidationError,
				)

			company = frappe.get_cached_value("Warehouse", location.warehouse, "company")

			if company != self.company:
				frappe.throw(
					_(
						"Row {0}: Warehouse {1} is linked to company {2}. Please select a warehouse belonging to company {3}."
					).format(
						location.idx,
						frappe.bold(location.warehouse),
						frappe.bold(company),
						frappe.bold(self.company),
					),
					title=_("Incorrect Warehouse"),
					exc=IncorrectWarehouseValidationError,
				)

	def check_serial_no_status(self):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		for row in self.get("locations"):
			if not row.serial_no:
				continue

			picked_serial_nos = get_serial_nos(row.serial_no)
			validated_serial_nos = frappe.get_all(
				"Serial No",
				filters={"name": ("in", picked_serial_nos), "warehouse": row.warehouse},
				pluck="name",
			)

			incorrect_serial_nos = set(picked_serial_nos) - set(validated_serial_nos)
			if incorrect_serial_nos:
				frappe.throw(
					_("The Serial No at Row #{0}: {1} is not available in warehouse {2}.").format(
						row.idx, ", ".join(incorrect_serial_nos), row.warehouse
					),
					title=_("Incorrect Warehouse"),
				)

	def validate_with_previous_doc(self):
		super().validate_with_previous_doc(
			{
				"Sales Order": {
					"ref_dn_field": "sales_order",
					"compare_fields": [
						["company", "="],
					],
				},
			}
		)

	def validate_sales_order_percentage(self):
		# set percentage picked in SO
		for location in self.get("locations"):
			if (
				location.sales_order
				and frappe.db.get_value("Sales Order", location.sales_order, "per_picked", cache=True) == 100
			):
				frappe.throw(
					_("Row #{}: item {} has been picked already.").format(location.idx, location.item_code)
				)

	def before_submit(self):
		self.validate_sales_order()
		self.validate_picked_items()
		self.validate_picked_serial_and_batch()
		self.validate_pending_qty_in_work_order()

	def validate_pending_qty_in_work_order(self):
		"""Rows covered by a live material request must stay within that request;
		every other row must fit the work order's pending requirement."""
		if not self.work_order:
			return

		work_order = frappe.get_doc("Work Order", self.work_order, for_update=True)
		live_requests = {}
		request_pending = {}
		incoming = {}

		for row in self.locations:
			if row.material_request not in live_requests:
				live_requests[row.material_request] = is_live_material_request(row.material_request)

			if not (row.material_request_item and live_requests[row.material_request]):
				incoming[row.item_code] = incoming.get(row.item_code, 0.0) + flt(row.picked_qty)
				continue

			if row.material_request_item not in request_pending:
				stock_qty, ordered_qty = frappe.db.get_value(
					"Material Request Item", row.material_request_item, ["stock_qty", "ordered_qty"]
				)
				request_pending[row.material_request_item] = flt(stock_qty) - flt(ordered_qty)

			if flt(row.picked_qty - request_pending[row.material_request_item], 6) > 0:
				frappe.throw(
					_("Row #{0}: picked qty {1} {2} exceeds the pending qty in Material Request {3}.").format(
						row.idx, row.picked_qty, row.stock_uom, row.material_request
					),
					title=_("Exceeds Requested Qty"),
				)
			request_pending[row.material_request_item] -= flt(row.picked_qty)

		work_order.validate_incoming_material_demand(incoming)

	def validate_sales_order(self):
		"""Raises an exception if the `Sales Order` has reserved stock."""

		if self.purpose != "Delivery":
			return

		for so in {location.sales_order for location in self.locations if location.sales_order}:
			validate_no_reserved_stock(so)

	def validate_picked_items(self):
		for item in self.locations:
			if self.scan_mode and item.picked_qty < item.stock_qty:
				frappe.throw(
					_(
						"Row {0} picked quantity is less than the required quantity, additional {1} {2} required."
					).format(item.idx, item.stock_qty - item.picked_qty, item.stock_uom),
					title=_("Pick List Incomplete"),
				)

			if not self.scan_mode and not item.picked_qty:
				# if the user has not entered any picked qty, set it to stock_qty, before submit
				item.picked_qty = item.stock_qty

	def validate_picked_serial_and_batch(self):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		bundle_qty = self.get_bundle_qty()
		for row in self.locations:
			selected_qty = bundle_qty.get(row.serial_and_batch_bundle) or len(get_serial_nos(row.serial_no))
			precision = row.precision("picked_qty")
			if selected_qty and flt(selected_qty, precision) != flt(row.picked_qty, precision):
				frappe.throw(
					_(
						"Row #{0}: the selected serial / batch qty is {1} but the picked qty is {2}. Select only what was picked."
					).format(row.idx, selected_qty, row.picked_qty),
					title=_("Selected Qty Does Not Match Picked Qty"),
				)

	def get_bundle_qty(self):
		bundles = [row.serial_and_batch_bundle for row in self.locations if row.serial_and_batch_bundle]
		if not bundles:
			return {}

		return {
			bundle.name: abs(bundle.total_qty)
			for bundle in frappe.get_all(
				"Serial and Batch Bundle",
				filters={"name": ("in", bundles)},
				fields=["name", "total_qty"],
			)
		}

	def on_submit(self):
		self.validate_serial_and_batch_bundle()
		self.make_bundle_using_old_serial_batch_fields()
		self.update_status()
		self.update_reference_qty()
		self.update_bundle_picked_qty()
		self.update_sales_order_picking_status()
		self.update_picked_qty_in_work_order()
		self.update_prevdoc_status()

	def validate_expired_batches(self):
		batches = []
		for row in self.get("locations"):
			if row.get("batch_no") and (row.get("picked_qty") or self.pick_manually):
				batches.append(row.batch_no)

		if batches:
			batch = frappe.qb.DocType("Batch")
			query = (
				frappe.qb.from_(batch)
				.select(batch.name)
				.where(
					(batch.name.isin(batches))
					& (batch.expiry_date < frappe.utils.nowdate())
					& (batch.expiry_date.isnotnull())
				)
			)

			expired_batches = query.run(as_dict=True)
			if expired_batches:
				msg = "<ul>" + "".join(f"<li>{batch.name}</li>" for batch in expired_batches) + "</ul>"

				frappe.throw(
					_("The following batches are expired, please restock them: <br> {0}").format(msg),
					title=_("Expired Batches"),
				)

	def make_bundle_using_old_serial_batch_fields(self):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		for row in self.locations:
			if not row.serial_no and not row.batch_no:
				continue

			if not row.use_serial_batch_fields and (row.serial_no or row.batch_no):
				frappe.throw(_("Please enable Use Old Serial / Batch Fields to make_bundle"))

			if row.use_serial_batch_fields and (not row.serial_and_batch_bundle):
				sn_doc = SerialBatchCreation(
					{
						"item_code": row.item_code,
						"warehouse": row.warehouse,
						"voucher_type": self.doctype,
						"voucher_no": self.name,
						"voucher_detail_no": row.name,
						"qty": row.picked_qty,
						"type_of_transaction": "Outward",
						"company": self.company,
						"serial_nos": get_serial_nos(row.serial_no) if row.serial_no else None,
						"batches": frappe._dict({row.batch_no: row.picked_qty}) if row.batch_no else None,
						"batch_no": row.batch_no,
					}
				).make_serial_and_batch_bundle()

				row.serial_and_batch_bundle = sn_doc.name
				row.db_set("serial_and_batch_bundle", sn_doc.name)

	def on_update_after_submit(self) -> None:
		if self.has_reserved_stock():
			msg = _(
				"The Pick List having Stock Reservation Entries cannot be updated. If you need to make changes, we recommend canceling the existing Stock Reservation Entries before updating the Pick List."
			)
			frappe.throw(msg)

	def on_cancel(self):
		self.ignore_linked_doctypes = [
			"Serial and Batch Bundle",
			"Stock Reservation Entry",
			"Delivery Note",
		]

		self.cancel_open_stock_reservation_entries()
		self.update_status()
		self.update_reference_qty()
		self.update_bundle_picked_qty()
		self.update_sales_order_picking_status()
		self.update_picked_qty_in_work_order()
		self.delink_serial_and_batch_bundle()
		self.update_prevdoc_status()

	def cancel_open_stock_reservation_entries(self):
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			cancel_stock_reservation_entries,
		)

		cancel_stock_reservation_entries(
			from_voucher_type="Pick List", from_voucher_no=self.name, notify=False
		)

	def delink_serial_and_batch_bundle(self):
		for row in self.locations:
			if (
				row.serial_and_batch_bundle
				and frappe.db.get_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "docstatus")
				== 1
			):
				frappe.db.set_value(
					"Serial and Batch Bundle",
					row.serial_and_batch_bundle,
					{"is_cancelled": 1, "voucher_no": ""},
				)

				frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle).cancel()
				row.db_set("serial_and_batch_bundle", None)

	def on_update(self):
		if self.get("locations"):
			self.linked_serial_and_batch_bundle()

	def linked_serial_and_batch_bundle(self):
		for row in self.get("locations"):
			if row.serial_and_batch_bundle:
				frappe.get_doc(
					"Serial and Batch Bundle", row.serial_and_batch_bundle
				).set_serial_and_batch_values(self, row)

	def on_trash(self):
		self.remove_serial_and_batch_bundle()

	def remove_serial_and_batch_bundle(self):
		for row in self.locations:
			if row.serial_and_batch_bundle:
				frappe.delete_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)

	def validate_serial_and_batch_bundle(self):
		for row in self.locations:
			if row.serial_and_batch_bundle:
				doc = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
				if doc.docstatus == 0:
					doc.submit()

	def update_status(self, status=None, update_modified=True):
		if not status:
			status = self.get_status().get("status")

		if status:
			self.db_set("status", status)

	def stock_entry_exists(self):
		if self.docstatus != 1:
			return False

		if self.purpose == "Delivery":
			return False

		return stock_entry_exists(self.name)

	def get_transfer_status(self):
		"""Return the pick list's transfer progress based on how much of the picked qty has been
		moved into submitted Stock Entries (tracked on Pick List Item.transferred_qty).

		Only applies to purposes that move stock via Stock Entry; the Delivery purpose is tracked
		via delivery_status instead. Returns "Completed", "Partially Transferred" or None."""
		if self.purpose == "Delivery":
			return None

		total_picked = sum(flt(row.picked_qty) for row in self.locations)
		if not total_picked:
			return None

		total_transferred = sum(flt(row.transferred_qty) for row in self.locations)
		if total_transferred <= 0:
			return None

		if all(flt(row.transferred_qty) >= flt(row.picked_qty) for row in self.locations):
			return "Completed"

		return "Partially Transferred"

	def is_fully_transferred(self):
		return self.get_transfer_status() == "Completed"

	def is_partially_transferred(self):
		return self.get_transfer_status() == "Partially Transferred"

	def update_reference_qty(self):
		packed_items = []
		so_items = []

		for item in self.locations:
			if item.product_bundle_item:
				packed_items.append(item.product_bundle_item)
			elif item.sales_order_item:
				so_items.append(item.sales_order_item)

		if packed_items:
			self.update_packed_items_qty(packed_items)

		if so_items:
			self.update_sales_order_item_qty(so_items)

	def update_packed_items_qty(self, packed_items):
		picked_items = get_picked_items_qty(packed_items, contains_packed_items=True)
		self.validate_picked_qty(picked_items, "Packed Item")

		doc_updates = {item: {"picked_qty": 0} for item in set(packed_items)}
		for d in picked_items:
			doc_updates[d.product_bundle_item] = {"picked_qty": flt(d.picked_qty)}

		if doc_updates:
			frappe.db.bulk_update("Packed Item", doc_updates, update_modified=False)

	def update_sales_order_item_qty(self, so_items):
		picked_items = get_picked_items_qty(so_items)
		self.validate_picked_qty(picked_items)

		doc_updates = {item: {"picked_qty": 0} for item in set(so_items)}
		for d in picked_items:
			doc_updates[d.sales_order_item] = {"picked_qty": flt(d.picked_qty)}

		if doc_updates:
			frappe.db.bulk_update("Sales Order Item", doc_updates, update_modified=False)

	def update_sales_order_picking_status(self) -> None:
		sales_orders = []
		for row in self.locations:
			if row.sales_order and row.sales_order not in sales_orders:
				sales_orders.append(row.sales_order)

		for sales_order in sales_orders:
			frappe.get_doc("Sales Order", sales_order, for_update=True).update_picking_status()

	def update_picked_qty_in_work_order(self):
		if not self.work_order:
			return

		frappe.get_doc("Work Order", self.work_order).update_picked_qty_for_required_items()

	@frappe.whitelist(methods=["POST"])
	def create_stock_reservation_entries(self, notify=True) -> None:
		"""Creates Stock Reservation Entries for Sales Order Items against Pick List.

		A bundle component reserves against its Packed Item, because the bundle itself
		is a non-stock Sales Order Item and can never hold reserved stock.
		"""
		self.check_permission("write")

		so_items_details_map = {}
		for location in self.locations:
			if location.warehouse and location.sales_order and location.sales_order_item:
				item_details = {
					"sales_order_item": location.product_bundle_item or location.sales_order_item,
					"item_code": location.item_code,
					"warehouse": location.warehouse,
					"qty_to_reserve": (flt(location.picked_qty) - flt(location.stock_reserved_qty)),
					"from_voucher_no": location.parent,
					"from_voucher_detail_no": location.name,
					"serial_and_batch_bundle": location.serial_and_batch_bundle,
				}
				so_items_details_map.setdefault(location.sales_order, []).append(item_details)

		if so_items_details_map:
			for so, items_details in so_items_details_map.items():
				so_doc = frappe.get_doc("Sales Order", so)
				so_doc._create_stock_reservation_entries(
					items_details=items_details,
					from_voucher_type="Pick List",
					notify=notify,
				)

	@frappe.whitelist(methods=["POST"])
	def cancel_stock_reservation_entries(self, notify=True) -> None:
		"""Cancel Stock Reservation Entries for Sales Order Items created against Pick List."""
		self.check_permission("write")

		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			cancel_stock_reservation_entries,
		)

		cancel_stock_reservation_entries(
			from_voucher_type="Pick List", from_voucher_no=self.name, notify=notify
		)

	def validate_picked_qty(self, data, ordered_doctype="Sales Order Item"):
		allowance = 1 + flt(frappe.get_single_value("Stock Settings", "over_picking_allowance")) / 100
		qty_field = "qty" if ordered_doctype == "Packed Item" else "stock_qty"
		reference_field = "product_bundle_item" if ordered_doctype == "Packed Item" else "sales_order_item"
		ordered_qty = dict(
			frappe.get_all(
				ordered_doctype,
				filters={"name": ("in", [row.get(reference_field) for row in data])},
				fields=["name", qty_field],
				as_list=True,
			)
		)

		for row in data:
			ordered = flt(ordered_qty.get(row.get(reference_field)))
			if ordered and flt(row.picked_qty, 6) > flt(ordered * allowance, 6):
				frappe.throw(
					_(
						"You are picking more than required quantity for the item {0}. Check if there is any other pick list created for the sales order {1}."
					).format(row.item_code, row.sales_order)
				)

	@frappe.whitelist(methods=["POST"])
	def set_item_locations(self, save: bool = False):
		# gate up front, but only for a saved list: the mappers reach this on an unsaved one.
		# Test the record, not is_new() -- `__islocal` arrives in the client's own JSON.
		if self.name and frappe.db.exists("Pick List", self.name):
			self.check_permission("write")
		self.validate_for_qty()
		items = self.aggregate_item_qty()
		picked_items_details = self.get_picked_items_details(items)
		self.item_location_map = frappe._dict()

		from_warehouses = []
		if self.parent_warehouse:
			from_warehouses = [self.parent_warehouse]

		elif self.work_order:
			root_warehouse = frappe.db.get_value(
				"Warehouse", {"company": self.company, "parent_warehouse": ["IS", "NOT SET"], "is_group": 1}
			)

			from_warehouses = [root_warehouse]

		if from_warehouses:
			from_warehouses.extend(get_descendants_of("Warehouse", from_warehouses[0]))

		item_warehouse_dict = frappe._dict()
		if self.work_order:
			item_warehouse_list = frappe.get_all(
				"Work Order Item",
				filters={"parent": self.work_order},
				fields=["item_code", "source_warehouse"],
			)
			if item_warehouse_list:
				item_warehouse_dict = {item.item_code: item.source_warehouse for item in item_warehouse_list}

		# Create replica before resetting, to handle empty table on update after submit.
		locations_replica = self.get("locations")
		own_vouchers = self.get_own_vouchers()

		# reset
		reset_rows = []
		for row in self.get("locations"):
			if not row.picked_qty:
				reset_rows.append(row)

		for row in reset_rows:
			self.remove(row)

		updated_locations = frappe._dict()
		len_idx = len(self.get("locations")) or 0
		excluded_warehouses = self.get_excluded_warehouses()
		for item_doc in items:
			item_code = item_doc.item_code
			priority_warehouses = [item_doc.warehouse] if item_doc.warehouse and not self.work_order else []

			if self.work_order and item_warehouse_dict.get(item_code):
				source_warehouse = item_warehouse_dict.get(item_code)
				priority_warehouses = [source_warehouse]
				priority_warehouses.extend(get_descendants_of("Warehouse", source_warehouse))
				from_warehouses = list(dict.fromkeys(priority_warehouses + from_warehouses))

			if item_code not in self.item_location_map:
				self.item_location_map[item_code] = get_available_item_locations(
					item_code,
					from_warehouses,
					self.item_count_map.get(item_code),
					self.company,
					picked_item_details=picked_items_details.get(item_code),
					consider_rejected_warehouses=self.consider_rejected_warehouses,
					priority_warehouses=priority_warehouses,
					keep_all_locations=bool(
						frappe.get_cached_value("UOM", item_doc.uom, "must_be_whole_number")
					),
					exclude_warehouses=excluded_warehouses,
					own_vouchers=own_vouchers,
				)

			locations = get_items_with_location_and_quantity(item_doc, self.item_location_map, self.docstatus)

			item_doc.idx = None
			item_doc.name = None

			for row in locations:
				location = item_doc.as_dict()
				location.update(row)
				key = (
					location.item_code,
					location.warehouse,
					location.uom,
					location.batch_no,
					location.serial_no,
					location.sales_order_item or location.material_request_item,
					location.product_bundle_item,
				)

				if key not in updated_locations:
					updated_locations.setdefault(key, location)
				else:
					updated_locations[key].qty += location.qty
					updated_locations[key].stock_qty += location.stock_qty

		for location in updated_locations.values():
			if location.picked_qty > location.stock_qty:
				location.picked_qty = location.stock_qty

			len_idx += 1
			location.idx = len_idx
			self.append("locations", location)

		# If table is empty on update after submit, set stock_qty, picked_qty to 0 so that indicator is red
		# and give feedback to the user. This is to avoid empty Pick Lists.
		if not self.get("locations") and self.docstatus == 1:
			for location in locations_replica:
				location.stock_qty = 0
				location.picked_qty = 0

				len_idx += 1
				location.idx = len_idx
				self.append("locations", location)

			frappe.msgprint(
				_(
					"Please Restock Items and Update the Pick List to continue. To discontinue, cancel the Pick List."
				),
				title=_("Out of Stock"),
				indicator="red",
			)

		if save:
			self.save()

	def get_excluded_warehouses(self) -> set:
		excluded = set(
			frappe.get_all(
				"Warehouse", filters={"company": self.company, "warehouse_type": "Transit"}, pluck="name"
			)
		)
		if self.work_order and (
			wip_warehouse := frappe.db.get_value("Work Order", self.work_order, "wip_warehouse")
		):
			excluded.add(wip_warehouse)

		return excluded

	def aggregate_item_qty(self):
		locations = self.get("locations")
		self.item_count_map = {}
		# aggregate qty for same item
		item_map = OrderedDict()
		for item in locations:
			if item.picked_qty:
				continue

			if not item.item_code:
				frappe.throw(f"Row #{item.idx}: Item Code is Mandatory")
			if not cint(
				frappe.get_cached_value("Item", item.item_code, "is_stock_item")
			) and not frappe.db.exists("Product Bundle", {"new_item_code": item.item_code, "disabled": 0}):
				continue
			item_code = item.item_code
			reference = item.sales_order_item or item.material_request_item
			key = (item_code, item.uom, item.warehouse, item.batch_no, reference, item.product_bundle_item)

			item.idx = None
			item.name = None

			if item_map.get(key):
				item_map[key].qty += item.qty
				item_map[key].stock_qty += flt(item.stock_qty, item.precision("stock_qty"))
			else:
				item_map[key] = item

			# maintain count of each item (useful to limit get query)
			self.item_count_map.setdefault(item_code, 0)
			self.item_count_map[item_code] += flt(item.stock_qty, item.precision("stock_qty"))
		return item_map.values()

	def validate_for_qty(self):
		if self.purpose == "Material Transfer for Manufacture" and (
			self.for_qty is None or self.for_qty == 0
		):
			frappe.throw(_("Qty of Finished Goods Item should be greater than 0."))

	def before_print(self, settings=None):
		if self.group_same_items:
			self.group_similar_items()

	def group_similar_items(self):
		grouped_rows = {}
		for item in self.locations:
			key = (item.item_code, item.warehouse, item.uom, item.batch_no or "")
			if key not in grouped_rows:
				grouped_rows[key] = item
				continue

			grouped_row = grouped_rows[key]
			grouped_row.qty = flt(grouped_row.qty) + flt(item.qty)
			grouped_row.stock_qty = flt(grouped_row.stock_qty) + flt(item.stock_qty)
			grouped_row.picked_qty = flt(grouped_row.picked_qty) + flt(item.picked_qty)

		self.set("locations", list(grouped_rows.values()))
		for idx, item in enumerate(self.locations, start=1):
			item.idx = idx

	def update_bundle_picked_qty(self):
		"""Set each bundle's Picked Qty to the whole bundles that all Pick Lists picked of its stock components."""
		product_bundles = self._get_product_bundles()
		product_bundle_qty_map = self._get_product_bundle_qty_map(product_bundles)
		for so_row, packed_items in get_packed_items_of_order_rows(product_bundles).items():
			picked_qty = defaultdict(float)
			for row in packed_items:
				picked_qty[row.item_code] += flt(row.picked_qty)

			bundle_qty = min(
				(
					get_whole_bundle_count(picked_qty[item_code], qty_per_bundle)
					for item_code, qty_per_bundle in product_bundle_qty_map[so_row].items()
				),
				default=0,
			)
			frappe.db.set_value("Sales Order Item", so_row, "picked_qty", bundle_qty)

	def get_own_vouchers(self):
		"""Vouchers whose stock reservations this pick list may pick."""
		vouchers = {row.sales_order for row in self.locations if row.sales_order}
		if self.work_order:
			vouchers.add(self.work_order)

		return vouchers

	def get_picked_items_details(self, items):
		picked_items = frappe._dict()

		if not items:
			return picked_items

		items_data = self._get_pick_list_items(items)

		for item_data in items_data:
			key = (item_data.warehouse, item_data.batch_no) if item_data.batch_no else item_data.warehouse
			serial_no = [x for x in item_data.serial_no.split("\n") if x] if item_data.serial_no else None

			if item_data.item_code not in picked_items:
				picked_items[item_data.item_code] = {}

			if item_data.serial_and_batch_bundle:
				if not serial_no:
					serial_no = get_serial_nos_from_bundle(item_data.serial_and_batch_bundle)

				if not item_data.batch_no and not serial_no:
					bundle_batches = get_batches_from_bundle(item_data.serial_and_batch_bundle)
					if item_data.hold_capped:
						bundle_batches = cap_bundle_batches(bundle_batches, item_data)

					for batch_no, batch_qty in bundle_batches.items():
						key = (item_data.warehouse, batch_no)
						if key not in picked_items[item_data.item_code]:
							picked_items[item_data.item_code][key] = {"picked_qty": 0}
						picked_items[item_data.item_code][key]["picked_qty"] += abs(batch_qty)

					continue

			if key not in picked_items[item_data.item_code]:
				picked_items[item_data.item_code][key] = frappe._dict(
					{
						"picked_qty": 0,
						"serial_no": [],
						"batch_no": item_data.batch_no or "",
						"warehouse": item_data.warehouse,
					}
				)

			picked_items[item_data.item_code][key]["picked_qty"] += item_data.picked_qty
			if serial_no:
				picked_items[item_data.item_code][key]["serial_no"].extend(serial_no)

		self.update_picked_item_from_current_pick_list(picked_items)
		return picked_items

	def update_picked_item_from_current_pick_list(self, picked_items):
		for row in self.locations:
			if flt(row.picked_qty) > 0:
				key = (row.warehouse, row.batch_no) if row.batch_no else row.warehouse
				serial_no = [x for x in row.serial_no.split("\n") if x] if row.serial_no else None
				if row.item_code not in picked_items:
					picked_items[row.item_code] = {}

				if key not in picked_items[row.item_code]:
					picked_items[row.item_code][key] = frappe._dict(
						{
							"picked_qty": 0,
							"serial_no": [],
							"batch_no": row.batch_no or "",
							"warehouse": row.warehouse,
						}
					)

				picked_items[row.item_code][key]["picked_qty"] += flt(row.stock_qty) or flt(row.picked_qty)
				if serial_no:
					picked_items[row.item_code][key]["serial_no"].extend(serial_no)

	def _get_pick_list_items(self, items):
		pi = frappe.qb.DocType("Pick List")
		pi_item = frappe.qb.DocType("Pick List Item")
<<<<<<< HEAD
		pending_qty = pi_item.picked_qty - pi_item.delivered_qty - pi_item.transferred_qty
		is_picked = (pi_item.picked_qty > 0) & (pi_item.docstatus == 1)
		query = (
			frappe.qb.from_(pi)
			.inner_join(pi_item)
			.on(pi.name == pi_item.parent)
			.select(
=======
		query = (
			get_open_pick_list_items_query([x.item_code for x in items], exclude_pick_list=self.name)
			.select(
<<<<<<< HEAD
				pi.name.as_("pick_list"),
>>>>>>> 2c50452 (fix(stock): pick list holds only what a partly delivered order row still needs)
=======
>>>>>>> 6ca14ae (fix(stock): pick list hold cap leaves out the pick list being saved)
				pi_item.item_code,
				pi_item.warehouse,
				pi_item.batch_no,
				pi_item.serial_and_batch_bundle,
				pi_item.serial_no,
<<<<<<< HEAD
				(
					Case()
					.when(is_picked & (pending_qty > 0), pending_qty)
					.when(is_picked, 0)
					.else_(pi_item.stock_qty)
				).as_("picked_qty"),
			)
			.where(
				(pi_item.item_code.isin([x.item_code for x in items]))
				& ((pi_item.picked_qty > 0) | (pi_item.stock_qty > 0))
				& (pi.status != "Completed")
				& (pi.status != "Cancelled")
				& (pi_item.docstatus != 2)
				& ExistsCriterion(get_settled_sales_order_item_query(pi_item)).negate()
				& ExistsCriterion(get_settled_material_request_item_query(pi_item)).negate()
			)
		)

		if self.name:
			query = query.where(pi_item.parent != self.name)

		query = query.for_update()

		return query.run(as_dict=True)
=======
				pi_item.sales_order_item,
				pi_item.product_bundle_item,
				get_holding_qty_case(pi_item).as_("picked_qty"),
			)
			.orderby(pi.creation)
			.orderby(pi_item.idx)
		)

		rows = cap_holds_to_pending_order_qty(query.for_update().run(as_dict=True), "picked_qty")
<<<<<<< HEAD
		return [row for row in rows if row.pick_list != self.name]
>>>>>>> 2c50452 (fix(stock): pick list holds only what a partly delivered order row still needs)
=======
		# a row holding nothing keeps its serial nos only when its hold was capped
<<<<<<< HEAD
		return [row for row in rows if row.pick_list != self.name and (row.picked_qty or row.hold_capped)]
>>>>>>> ad15ecf (fix(stock): pick list row capped to no hold keeps its serial nos from other picks)
=======
		return [row for row in rows if row.picked_qty or row.hold_capped]
>>>>>>> 6ca14ae (fix(stock): pick list hold cap leaves out the pick list being saved)

	def _get_product_bundles(self) -> list[str]:
		"""Sales Order rows of the bundles picked in this list, in location order."""
		so_item_names = list(
			dict.fromkeys(item.sales_order_item for item in self.locations if item.product_bundle_item)
		)
		if not so_item_names:
			return []

		existing = set(
			frappe.get_all("Sales Order Item", filters={"name": ("in", so_item_names)}, pluck="name")
		)
		return [name for name in so_item_names if name in existing]

	def _get_product_bundle_qty_map(self, so_rows) -> dict[str, dict[str, list[float]]]:
		"""Stock component qty per bundle of each packed row, by Sales Order row and item, as a delivery packs it."""
		bundles = get_packed_items_of_order_rows(so_rows)
		if not bundles:
			return {}

		item_codes = {row.item_code for packed_items in bundles.values() for row in packed_items}
		stock_items = set(
			frappe.get_all(
				"Item", filters={"name": ("in", list(item_codes)), "is_stock_item": 1}, pluck="name"
			)
		)
		components = {}
		qty_map = defaultdict(lambda: defaultdict(list))
		for so_row, packed_items in bundles.items():
			parent_item = packed_items[0].parent_item
			if parent_item not in components:
				components[parent_item] = [
					(component, get_component_stock_qty_per_unit(component, None))
					for component in get_product_bundle_items(parent_item)
				]

			for component, qty_per_unit in components[parent_item]:
				packed_item = pop_order_packed_item(packed_items, parent_item, component.item_code)
				if packed_item and component.item_code in stock_items:
					qty_map[so_row][component.item_code].append(
						get_ordered_qty_per_unit(qty_per_unit, packed_item)
					)

		return qty_map

	def _compute_picked_qty_for_bundle(self, bundle_row, bundle_items, pending_only=False) -> int:
		"""Whole bundles this Pick List's own rows picked (or left undelivered) of every stock component."""
		picked_qty = defaultdict(float)
		for item in self.locations:
			if item.sales_order_item == bundle_row:
				picked_qty[item.item_code] += flt(item.picked_qty) - (
					flt(item.delivered_qty) if pending_only else 0
				)

		return min(
			(get_whole_bundle_count(picked_qty[item_code], qty) for item_code, qty in bundle_items.items()),
			default=0,
		)

	def update_bundle_delivered_qty(self):
		bundle_locations = defaultdict(list)
		for location in self.locations:
			if location.product_bundle_item:
				bundle_locations[
					(
						location.sales_order_item,
						location.item_code,
						location.warehouse,
						location.batch_no or "",
					)
				].append(location)

		if not bundle_locations:
			return

		delivered_qty_by_key, delivered_serial_nos = get_delivered_bundle_component_qty(
			self.name, {bundle_key[0] for bundle_key in bundle_locations}
		)
		updates = {}
		for bundle_key, locations in bundle_locations.items():
			qty_by_location = self._get_bundle_location_delivered_qty(
				locations, delivered_qty_by_key.get(bundle_key, 0), delivered_serial_nos[bundle_key]
			)
			for location in locations:
				precision = location.precision("delivered_qty")
				delivered_qty = flt(qty_by_location[location.name], precision)
				if flt(location.delivered_qty, precision) == delivered_qty:
					continue

				location.delivered_qty = delivered_qty
				updates[location.name] = {"delivered_qty": delivered_qty}

		if updates:
			frappe.db.bulk_update("Pick List Item", updates, update_modified=False)

		self._set_delivery_status_from_items()

	@staticmethod
	def _get_bundle_location_delivered_qty(locations, delivered_qty, delivered_serial_nos):
		"""Rows take their picked serial nos that were delivered, then the rest of the delivered qty by picked qty."""
		qty_by_location = {
			location.name: len(
				{number.lower() for number in get_serial_nos(location.serial_no)} & delivered_serial_nos
			)
			for location in locations
		}
		remaining_qty = max(delivered_qty - sum(qty_by_location.values()), 0)
		for location in locations:
			qty = min(flt(location.picked_qty) - qty_by_location[location.name], remaining_qty)
			qty_by_location[location.name] += qty
			remaining_qty -= qty

		return qty_by_location

	def _set_delivery_status_from_items(self):
		per_delivered = self._calculate_target_parent_percentage(
			self.name, "Pick List", "Pick List Item", "picked_qty", "delivered_qty"
		)
		delivery_status = self._determine_status(per_delivered, "Delivered")
		self.per_delivered = per_delivered
		self.delivery_status = delivery_status
		self.db_set(
			{"per_delivered": per_delivered, "delivery_status": delivery_status},
			update_modified=False,
		)

	def has_unreserved_stock(self):
		if self.purpose == "Delivery":
			for location in self.locations:
				if (
					location.sales_order
					and location.sales_order_item
					and (flt(location.picked_qty) - flt(location.stock_reserved_qty)) > 0
				):
					return True

		return False

	def has_reserved_stock(self):
		if self.purpose == "Delivery":
			for location in self.locations:
				if (
					location.sales_order
					and location.sales_order_item
					and flt(location.stock_reserved_qty) > 0
				):
					return True

		return False


def validate_no_reserved_stock(sales_order: str) -> None:
	"""Raise if the Sales Order has reserved stock, on its rows or on bundle components."""
	from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
		get_sre_reserved_qty_details_for_voucher,
	)

	if get_sre_reserved_qty_details_for_voucher("Sales Order", sales_order):
		frappe.throw(
			_(
				"Cannot create a pick list for Sales Order {0} because it has reserved stock. Please unreserve the stock in order to create a pick list."
			).format(frappe.bold(sales_order))
		)


def update_pick_list_status(pick_list):
	if pick_list:
		doc = frappe.get_doc("Pick List", pick_list)
		doc.update_bundle_delivered_qty()
		doc.run_method("update_status")
		doc.update_picked_qty_in_work_order()


def is_live_material_request(material_request):
	if not material_request:
		return False

	docstatus, status = frappe.db.get_value("Material Request", material_request, ["docstatus", "status"])
	return docstatus == 1 and status != "Stopped"


def get_picked_items_qty(items, contains_packed_items=False) -> list[dict]:
	pi_item = frappe.qb.DocType("Pick List Item")

	query = (
		frappe.qb.from_(pi_item)
		.select(
			pi_item.sales_order_item,
			pi_item.product_bundle_item,
			pi_item.item_code,
			pi_item.sales_order,
			Sum(pi_item.stock_qty).as_("stock_qty"),
			Sum(pi_item.picked_qty).as_("picked_qty"),
		)
		.where(pi_item.docstatus == 1)
		.for_update()
	)

	if contains_packed_items:
		query = query.groupby(
			pi_item.product_bundle_item,
			pi_item.sales_order,
		).where(pi_item.product_bundle_item.isin(items))
	else:
		query = query.groupby(
			pi_item.sales_order_item,
			pi_item.sales_order,
		).where(pi_item.sales_order_item.isin(items))

	return query.run(as_dict=True)


<<<<<<< HEAD
def validate_item_locations(pick_list):
	if not pick_list.locations:
		frappe.throw(_("Add items in the Item Locations table"))
=======
def get_uom_conversion_factors(item_codes) -> dict:
	if not item_codes:
		return {}

	return {
		(row.parent, row.uom): flt(row.conversion_factor)
		for row in frappe.get_all(
			"UOM Conversion Detail",
			filters={"parent": ("in", list(item_codes)), "parenttype": "Item"},
			fields=["parent", "uom", "conversion_factor"],
		)
	}


def get_open_pick_list_items_query(item_codes, exclude_pick_list=None):
	pi = frappe.qb.DocType("Pick List")
	pi_item = frappe.qb.DocType("Pick List Item")

	query = (
		frappe.qb.from_(pi)
		.inner_join(pi_item)
		.on(pi.name == pi_item.parent)
		.where(
			(pi_item.item_code.isin(item_codes))
			& ((pi_item.picked_qty > 0) | (pi_item.stock_qty > 0))
			& (pi.status != "Completed")
			& (pi.status != "Cancelled")
			& (pi_item.docstatus != 2)
			& ExistsCriterion(get_settled_sales_order_item_query(pi_item)).negate()
			& ExistsCriterion(get_settled_material_request_item_query(pi_item)).negate()
		)
	)

	if exclude_pick_list:
		query = query.where(pi_item.parent != exclude_pick_list)

	return query


def get_settled_sales_order_item_query(pi_item):
	"""Sales Order rows delivered in full or closed, whose pick list rows no longer hold stock."""
	so = frappe.qb.DocType("Sales Order")
	so_item = frappe.qb.DocType("Sales Order Item")
	return (
		frappe.qb.from_(so_item)
		.inner_join(so)
		.on(so.name == so_item.parent)
		.select(so_item.name)
		.where(
			(so_item.name == pi_item.sales_order_item)
			& ((so_item.delivered_qty >= so_item.qty) | (so_item.closed == 1) | (so.status == "Closed"))
		)
	)


def get_settled_material_request_item_query(pi_item):
	"""Material Request rows fully transferred or of a stopped request, whose pick list rows no longer hold stock."""
	mr = frappe.qb.DocType("Material Request")
	mr_item = frappe.qb.DocType("Material Request Item")
	precision = frappe.get_precision("Material Request Item", "ordered_qty")
	return (
		frappe.qb.from_(mr_item)
		.inner_join(mr)
		.on(mr.name == mr_item.parent)
		.select(mr_item.name)
		.where(
			(mr_item.name == pi_item.material_request_item)
			& (
				(Round(mr_item.ordered_qty, precision) >= Round(mr_item.stock_qty, precision))
				| (mr.status == "Stopped")
			)
		)
	)


def get_holding_qty_case(pi_item):
	pending_qty = pi_item.picked_qty - pi_item.delivered_qty - pi_item.transferred_qty
	is_picked = (pi_item.picked_qty > 0) & (pi_item.docstatus == 1)
	return Case().when(is_picked & (pending_qty > 0), pending_qty).when(is_picked, 0).else_(pi_item.stock_qty)


def get_pick_list_holders(item_codes, warehouses=None, exclude_pick_list=None):
	pi = frappe.qb.DocType("Pick List")
	pi_item = frappe.qb.DocType("Pick List Item")
	batch = frappe.qb.DocType("Batch")

	rows = (
		get_open_pick_list_items_query(item_codes, exclude_pick_list=exclude_pick_list)
		.left_join(batch)
		.on(batch.name == pi_item.batch_no)
		.select(
			pi.name.as_("pick_list"),
			pi.status,
			pi_item.item_code,
			pi_item.warehouse,
			pi_item.batch_no,
			batch.batch_id,
			pi_item.sales_order_item,
			pi_item.product_bundle_item,
			get_holding_qty_case(pi_item).as_("holding_qty"),
		)
		.orderby(pi.creation)
		.orderby(pi_item.idx)
	).run(as_dict=True)

	# cap before filtering by warehouse, so every pick row of an order row counts against what it still needs
	holders = {}
	for row in cap_holds_to_pending_order_qty(rows, "holding_qty"):
		if warehouses and row.warehouse not in warehouses:
			continue

		key = (row.pick_list, row.item_code, row.warehouse, row.batch_no)
		if key not in holders:
			holders[key] = frappe._dict(
				pick_list=row.pick_list,
				status=row.status,
				item_code=row.item_code,
				warehouse=row.warehouse,
				batch_no=row.batch_no,
				batch_id=row.batch_id,
				holding_qty=0.0,
			)
		holders[key].holding_qty += flt(row.holding_qty)

	return list(holders.values())


def cap_holds_to_pending_order_qty(rows, qty_field):
	"""Pick rows of a Sales Order row that hold more than it still needs are cut to that, plus the
	over-picking allowance on its ordered qty, oldest pick first. They hold only stock left at their
	location after every other open pick row there took its own hold."""
	rows_by_order_item = defaultdict(list)
	for row in rows:
		if row.sales_order_item and not row.product_bundle_item:
			rows_by_order_item[row.sales_order_item].append(row)

	to_hold = get_qty_to_hold(rows_by_order_item, qty_field)
	if not to_hold:
		return rows

	reduced_rows = [row for order_item in to_hold for row in rows_by_order_item[order_item]]
	other_rows = [row for row in rows if row.sales_order_item not in to_hold or row.product_bundle_item]
	stock_left = get_stock_left(reduced_rows, other_rows, qty_field)
	precision = frappe.get_precision("Pick List Item", "stock_qty")
	for order_item, qty_to_hold in to_hold.items():
		for row in rows_by_order_item[order_item]:
			location = (row.item_code, row.warehouse, row.batch_no)
			held_qty = flt(max(min(flt(row[qty_field]), stock_left[location], qty_to_hold), 0), precision)
			row.hold_capped = held_qty < flt(row[qty_field])
			row[qty_field] = held_qty
			stock_left[location] -= held_qty
			qty_to_hold -= held_qty

	return rows


def get_qty_to_hold(rows_by_order_item, qty_field):
	"""Qty each Sales Order row still needs, for the rows whose pick rows hold more than that."""
	if not rows_by_order_item:
		return {}

	order_qty = get_order_stock_qty(list(rows_by_order_item))
	allowance = flt(frappe.db.get_single_value("Stock Settings", "over_picking_allowance")) / 100
	precision = frappe.get_precision("Pick List Item", "stock_qty")
	to_hold = {}
	for order_item, group in rows_by_order_item.items():
		if order_item not in order_qty:
			continue

		# same allowance validate_picked_qty grants: a share of the ordered qty on top of what is pending
		ordered_qty, pending_qty = order_qty[order_item]
		qty = flt(max(pending_qty + ordered_qty * allowance, 0), precision)
		if flt(sum(flt(row[qty_field]) for row in group), precision) > qty:
			to_hold[order_item] = qty

	return to_hold


def get_stock_left(reduced_rows, other_rows, qty_field):
	"""Stock at each location of the reduced rows, less what the other open pick rows hold there."""
	location_qty = get_location_stock_qty(reduced_rows)
	stock_left = {(row.item_code, row.warehouse, row.batch_no): location_qty(row) for row in reduced_rows}
	for row in other_rows:
		location = (row.item_code, row.warehouse, row.batch_no)
		if location in stock_left:
			stock_left[location] -= flt(row[qty_field])

	return stock_left


def get_order_stock_qty(order_items):
	"""Ordered and still pending stock qty of Sales Order rows."""
	precision = frappe.get_precision("Sales Order Item", "stock_qty")
	return {
		row.name: (
			flt(row.stock_qty),
			flt(flt(row.stock_qty) - flt(row.delivered_qty) * flt(row.conversion_factor), precision),
		)
		for row in frappe.get_all(
			"Sales Order Item",
			filters={"name": ("in", order_items)},
			fields=["name", "stock_qty", "delivered_qty", "conversion_factor"],
		)
	}


def get_location_stock_qty(rows):
	"""Returns a lookup of the stock still at a pick row's warehouse, or at its batch in that warehouse."""
	item_codes = list({row.item_code for row in rows})
	warehouses = list({row.warehouse for row in rows})
	bin_qty = {
		(row.item_code, row.warehouse): flt(row.actual_qty)
		for row in frappe.get_all(
			"Bin",
			filters={"item_code": ("in", item_codes), "warehouse": ("in", warehouses)},
			fields=["item_code", "warehouse", "actual_qty"],
		)
	}

	batch_qty = {}
	if batch_nos := list({row.batch_no for row in rows if row.batch_no}):
		batch_qty = get_batch_stock_qty(batch_nos, warehouses)

	def location_qty(row):
		qty = bin_qty.get((row.item_code, row.warehouse), 0.0)
		if row.batch_no:
			qty = min(qty, batch_qty.get((row.batch_no, row.warehouse), 0.0))
		return max(qty, 0)

	return location_qty


def get_batch_stock_qty(batch_nos, warehouses):
	"""Stock qty of batches by (batch, warehouse), with batches received before bundles."""
	batches = get_auto_batch_nos(
		frappe._dict(
			batch_no=batch_nos,
			warehouse=warehouses,
			for_stock_levels=True,
			ignore_reserved_stock=True,
			consider_negative_batches=True,
		)
	)
	return {(row.batch_no, row.warehouse): flt(row.qty) for row in batches}


def cap_bundle_batches(bundle_batches, row):
	"""Spreads the reduced hold of a multi-batch bundle row over its batches still in stock."""
	batch_stock = get_batch_stock_qty(list(bundle_batches), [row.warehouse])
	precision = frappe.get_precision("Pick List Item", "stock_qty")
	hold_left = flt(row.picked_qty)
	held = {}
	for batch_no, qty in bundle_batches.items():
		stock_qty = batch_stock.get((batch_no, row.warehouse), 0.0)
		held[batch_no] = flt(max(min(abs(qty), stock_qty, hold_left), 0), precision)
		hold_left -= held[batch_no]

	return held


def get_remaining_pick_list_reservations(pick_lists):
	if not pick_lists:
		return {}

	sre = frappe.qb.DocType("Stock Reservation Entry")
	sb_entry = frappe.qb.DocType("Serial and Batch Entry")
	rows = (
		frappe.qb.from_(sre)
		.inner_join(sb_entry)
		.on((sb_entry.parent == sre.name) & (sb_entry.parenttype == "Stock Reservation Entry"))
		.select(
			sre.from_voucher_no,
			sre.item_code,
			sre.warehouse,
			sb_entry.batch_no,
			Sum(sb_entry.qty - sb_entry.delivered_qty).as_("qty"),
		)
		.where(
			(sre.docstatus == 1)
			& (sre.from_voucher_type == "Pick List")
			& (sre.from_voucher_no.isin(list(pick_lists)))
			& (sre.status.notin(["Closed", "Delivered", "Cancelled"]))
		)
		.groupby(sre.from_voucher_no, sre.item_code, sre.warehouse, sb_entry.batch_no)
	).run(as_dict=True)

	return {
		(row.from_voucher_no, row.item_code, row.warehouse, row.batch_no or ""): flt(row.qty) for row in rows
	}


def get_reservation_holders(item_codes, warehouses):
	sre = frappe.qb.DocType("Stock Reservation Entry")

	reservations = (
		frappe.qb.from_(sre)
		.select(
			sre.name,
			sre.status,
			sre.item_code,
			sre.warehouse,
			sre.voucher_type,
			sre.voucher_no,
			(sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty).as_(
				"reserved_qty"
			),
		)
		.where(
			(sre.docstatus == 1)
			& (sre.item_code.isin(item_codes))
			& (sre.warehouse.isin(warehouses))
			& (sre.delivered_qty < sre.reserved_qty)
			& (sre.status.notin(["Closed", "Delivered"]))
			& (Coalesce(sre.from_voucher_type, "") != "Pick List")
		)
	).run(as_dict=True)

	# stock picked for a work order is counted as a pick list hold, not as reserved
	held_qty = get_work_order_pick_list_holds(item_codes, warehouses)
	precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
	for row in reservations:
		key = (row.voucher_no, row.item_code, row.warehouse)
		if row.voucher_type == "Work Order" and held_qty.get(key):
			released_qty = min(flt(row.reserved_qty), held_qty[key])
			row.reserved_qty = flt(flt(row.reserved_qty) - released_qty, precision)
			held_qty[key] -= released_qty

	return reservations


def get_work_order_pick_list_holds(item_codes, warehouses):
	pi = frappe.qb.DocType("Pick List")
	pi_item = frappe.qb.DocType("Pick List Item")

	rows = (
		get_open_pick_list_items_query(item_codes)
		.select(
			pi.work_order,
			pi_item.item_code,
			pi_item.warehouse,
			Sum(get_holding_qty_case(pi_item)).as_("holding_qty"),
		)
		.where(pi.work_order.isnotnull() & pi_item.warehouse.isin(warehouses))
		.groupby(pi.work_order, pi_item.item_code, pi_item.warehouse)
	).run(as_dict=True)

	return {(row.work_order, row.item_code, row.warehouse): flt(row.holding_qty) for row in rows}


def get_bin_qty_map(item_codes, warehouses):
	bin = frappe.qb.DocType("Bin")

	data = (
		frappe.qb.from_(bin)
		.select(bin.item_code, bin.warehouse, bin.actual_qty)
		.where((bin.item_code.isin(item_codes)) & (bin.warehouse.isin(warehouses)))
	).run(as_dict=True)

	return {(d.item_code, d.warehouse): flt(d.actual_qty) for d in data}


@frappe.whitelist()
def get_stock_availability(items: str | list, pick_list: str | None = None) -> list[dict]:
	frappe.has_permission("Pick List", throw=True)

	items = frappe.parse_json(items)
	keys = {(d.get("item_code"), d.get("warehouse")) for d in items}
	keys = {key for key in keys if all(key)}
	if not keys:
		return []

	item_codes = list({key[0] for key in keys})
	warehouses = list({key[1] for key in keys})

	holders = get_pick_list_holders(item_codes, warehouses=warehouses, exclude_pick_list=pick_list)
	reservations = get_reservation_holders(item_codes, warehouses)
	bin_qty_map = get_bin_qty_map(item_codes, warehouses)

	return [get_availability_row(key, bin_qty_map, holders, reservations) for key in sorted(keys)]


def get_availability_row(key, bin_qty_map, holders, reservations):
	item_code, warehouse = key
	row_holders = [d for d in holders if (d.item_code, d.warehouse) == key]
	row_reservations = [d for d in reservations if (d.item_code, d.warehouse) == key]

	actual_qty = flt(bin_qty_map.get(key))
	picked_qty = flt(sum(flt(d.holding_qty) for d in row_holders))
	reserved_qty = flt(sum(flt(d.reserved_qty) for d in row_reservations))

	return frappe._dict(
		item_code=item_code,
		warehouse=warehouse,
		actual_qty=actual_qty,
		picked_qty=picked_qty,
		reserved_qty=reserved_qty,
		free_qty=flt(
			actual_qty - picked_qty - reserved_qty, frappe.get_precision("Pick List Item", "stock_qty")
		),
		pick_lists=row_holders,
		reservations=row_reservations,
	)
>>>>>>> 2c50452 (fix(stock): pick list holds only what a partly delivered order row still needs)


def get_whole_bundle_count(qty: float, qty_per_bundle: list[float]) -> int:
	"""Most whole bundles that fit in ``qty``, with each packed row's qty rounded the way a delivery packs it."""
	precision = frappe.get_precision("Packed Item", "qty")
	qty = flt(qty, precision)
	bundles = int(qty / sum(qty_per_bundle))
	while get_packed_bundle_qty(bundles + 1, qty_per_bundle, precision) <= qty:
		bundles += 1

	while bundles and get_packed_bundle_qty(bundles, qty_per_bundle, precision) > qty:
		bundles -= 1

	return bundles


def get_packed_bundle_qty(bundles: int, qty_per_bundle: list[float], precision: int) -> float:
	return sum(flt(bundles * qty_per_unit, precision) for qty_per_unit in qty_per_bundle)


def get_items_with_location_and_quantity(item_doc, item_location_map, docstatus):
	available_locations = item_location_map.get(item_doc.item_code)
	locations = []

	# if stock qty is zero on submitted entry, show positive remaining qty to recalculate in case of restock.
	remaining_stock_qty = item_doc.qty if (docstatus == 1 and item_doc.stock_qty == 0) else item_doc.stock_qty

	precision = frappe.get_precision("Pick List Item", "qty")
	while flt(remaining_stock_qty, precision) > 0 and available_locations:
		item_location = available_locations.pop(0)
		item_location = frappe._dict(item_location)

		stock_qty = remaining_stock_qty if item_location.qty >= remaining_stock_qty else item_location.qty
		qty = stock_qty / (item_doc.conversion_factor or 1)

		uom_must_be_whole_number = frappe.get_cached_value("UOM", item_doc.uom, "must_be_whole_number")
		if uom_must_be_whole_number:
			qty = floor(qty)
			stock_qty = qty * item_doc.conversion_factor
			if not stock_qty:
				continue

		serial_nos = None
		if item_location.serial_nos:
			serial_nos = "\n".join(item_location.serial_nos[0 : cint(stock_qty)])

		locations.append(
			frappe._dict(
				{
					"qty": qty,
					"stock_qty": stock_qty,
					"warehouse": item_location.warehouse,
					"serial_no": serial_nos,
					"batch_no": item_location.batch_no,
					"use_serial_batch_fields": 1,
				}
			)
		)

		remaining_stock_qty -= stock_qty

		qty_diff = item_location.qty - stock_qty
		# if extra quantity is available push current warehouse to available locations
		if qty_diff > 0:
			item_location.qty = qty_diff
			if item_location.serial_nos:
				# set remaining serial numbers
				item_location.serial_nos = item_location.serial_nos[cint(stock_qty) :]
			available_locations = [item_location, *available_locations]

	# update available locations for the item
	item_location_map[item_doc.item_code] = available_locations
	return locations


def get_settled_sales_order_item_query(pi_item):
	"""Sales Order rows delivered in full or of a closed order, whose pick list rows no longer hold stock."""
	so = frappe.qb.DocType("Sales Order")
	so_item = frappe.qb.DocType("Sales Order Item")
	return (
		frappe.qb.from_(so_item)
		.inner_join(so)
		.on(so.name == so_item.parent)
		.select(so_item.name)
		.where(
			(so_item.name == pi_item.sales_order_item)
			& ((so_item.delivered_qty >= so_item.qty) | (so.status == "Closed"))
		)
	)


def get_settled_material_request_item_query(pi_item):
	"""Material Request rows fully transferred or of a stopped request, whose pick list rows no longer hold stock."""
	mr = frappe.qb.DocType("Material Request")
	mr_item = frappe.qb.DocType("Material Request Item")
	precision = frappe.get_precision("Material Request Item", "ordered_qty")
	return (
		frappe.qb.from_(mr_item)
		.inner_join(mr)
		.on(mr.name == mr_item.parent)
		.select(mr_item.name)
		.where(
			(mr_item.name == pi_item.material_request_item)
			& (
				(Round(mr_item.ordered_qty, precision) >= Round(mr_item.stock_qty, precision))
				| (mr.status == "Stopped")
			)
		)
	)


def get_uom_conversion_factors(item_codes) -> dict:
	if not item_codes:
		return {}

	return {
		(row.parent, row.uom): flt(row.conversion_factor)
		for row in frappe.get_all(
			"UOM Conversion Detail",
			filters={"parent": ("in", list(item_codes)), "parenttype": "Item"},
			fields=["parent", "uom", "conversion_factor"],
		)
	}


def get_available_item_locations(
	item_code,
	from_warehouses,
	required_qty,
	company,
	ignore_validation=False,
	picked_item_details=None,
	consider_rejected_warehouses=False,
	priority_warehouses=None,
	keep_all_locations=False,
	exclude_warehouses=None,
	own_vouchers=None,
):
	locations = []

	has_serial_no = frappe.get_cached_value("Item", item_code, "has_serial_no")
	has_batch_no = frappe.get_cached_value("Item", item_code, "has_batch_no")

	if has_batch_no and has_serial_no:
		locations = get_available_item_locations_for_serial_and_batched_item(
			item_code,
			from_warehouses,
			required_qty,
			company,
			consider_rejected_warehouses=consider_rejected_warehouses,
		)
	elif has_serial_no:
		locations = get_available_item_locations_for_serialized_item(
			item_code,
			from_warehouses,
			company,
			consider_rejected_warehouses=consider_rejected_warehouses,
		)
	elif has_batch_no:
		locations = get_available_item_locations_for_batched_item(
			item_code,
			from_warehouses,
			company,
			consider_rejected_warehouses=consider_rejected_warehouses,
		)
	else:
		locations = get_available_item_locations_for_other_item(
			item_code,
			from_warehouses,
			company,
			consider_rejected_warehouses=consider_rejected_warehouses,
		)

	if exclude_warehouses:
		locations = [location for location in locations if location.warehouse not in exclude_warehouses]

	if picked_item_details:
		locations = filter_locations_by_picked_materials(locations, picked_item_details)

	# after picked serials are removed, so a reserved pick is not deducted twice
	if has_serial_no:
		locations = remove_serial_nos_reserved_for_others(item_code, locations, own_vouchers)

	if locations and keep_all_locations:
		locations = prioritize_locations(locations, priority_warehouses)
	elif locations:
		locations = get_locations_based_on_required_qty(locations, required_qty, priority_warehouses)

	if not ignore_validation:
		validate_picked_materials(item_code, required_qty, locations, picked_item_details)

	return locations


def prioritize_locations(locations, priority_warehouses):
	if not priority_warehouses:
		return locations

	priority_locations = [loc for loc in locations if loc.warehouse in priority_warehouses]
	fallback_locations = [loc for loc in locations if loc.warehouse not in priority_warehouses]
	return priority_locations + fallback_locations


def get_locations_based_on_required_qty(locations, required_qty, priority_warehouses):
	filtered_locations = []

	for location in prioritize_locations(locations, priority_warehouses):
		if location.qty >= required_qty:
			location.qty = required_qty
			filtered_locations.append(location)
			break

		required_qty -= location.qty
		filtered_locations.append(location)

	return filtered_locations


def validate_picked_materials(item_code, required_qty, locations, picked_item_details=None):
	for location in list(locations):
		if location["qty"] < 0:
			locations.remove(location)

	total_qty_available = sum(location.get("qty") for location in locations)
	remaining_qty = required_qty - total_qty_available

	if remaining_qty > 0:
		if picked_item_details:
			frappe.msgprint(
				_(
					"{0} units of Item {1} is not available in any of the warehouses. Other Pick Lists exist for this item."
				).format(remaining_qty, get_link_to_form("Item", item_code)),
				title=_("Already Picked"),
			)
		else:
			frappe.msgprint(
				_("{0} units of Item {1} is not available in any of the warehouses.").format(
					remaining_qty, get_link_to_form("Item", item_code)
				),
				title=_("Insufficient Stock"),
			)


def filter_locations_by_picked_materials(locations, picked_item_details) -> list[dict]:
	filterd_locations = []
	precision = frappe.get_precision("Pick List Item", "qty")
	for row in locations:
		key = row.warehouse
		if row.batch_no:
			key = (row.warehouse, row.batch_no)

		if key not in picked_item_details:
			filterd_locations.append(row)
			continue

		# a reduced hold of 0 still keeps its picked serial nos away from other picks
		picked_qty = picked_item_details[key]["picked_qty"]
		if picked_qty > row.qty:
			picked_item_details[key]["picked_qty"] -= row.qty
			row.qty = 0
		else:
			row.qty -= picked_qty
			picked_item_details[key]["picked_qty"] = 0.0
			if row.serial_nos:
				picked_serial_nos = set(picked_item_details[key].get("serial_no") or [])
				row.serial_nos = [
					serial_no for serial_no in row.serial_nos if serial_no not in picked_serial_nos
				]
				# a partly moved pick list row can still list more serial nos than it holds
				row.qty = min(row.qty, len(row.serial_nos))

		if flt(row.qty, precision) > 0:
			filterd_locations.append(row)

	return filterd_locations


def remove_serial_nos_reserved_for_others(item_code, locations, own_vouchers=None):
	reserved_serial_nos = {
		row.serial_no
		for row in get_reserved_serial_nos_for_sre(frappe._dict(item_code=item_code))
		if row.voucher_no not in (own_vouchers or ())
	}
	if not reserved_serial_nos:
		return locations

	for location in locations:
		serial_nos = [sn for sn in location.serial_nos if sn not in reserved_serial_nos]
		location.qty -= len(location.serial_nos) - len(serial_nos)
		location.serial_nos = serial_nos

	return [location for location in locations if location.qty > 0]


def get_available_item_locations_for_serial_and_batched_item(
	item_code,
	from_warehouses,
	required_qty,
	company,
	consider_rejected_warehouses=False,
):
	# Get batch nos by FIFO
	locations = get_available_item_locations_for_batched_item(
		item_code,
		from_warehouses,
		company,
		consider_rejected_warehouses=consider_rejected_warehouses,
	)

	if locations:
		sn = frappe.qb.DocType("Serial No")
		conditions = (sn.item_code == item_code) & (sn.company == company)

		for location in locations:
			location.qty = (
				required_qty if location.qty > required_qty else location.qty
			)  # if extra qty in batch

			serial_nos = (
				frappe.qb.from_(sn)
				.select(sn.name)
				.where(
					(conditions) & (sn.batch_no == location.batch_no) & (sn.warehouse == location.warehouse)
				)
				.orderby(sn.creation)
			).run(as_dict=True)

			serial_nos = [sn.name for sn in serial_nos]
			location.serial_nos = serial_nos
			location.qty = len(serial_nos)

	return locations


def get_available_item_locations_for_serialized_item(
	item_code,
	from_warehouses,
	company,
	consider_rejected_warehouses=False,
):
	sn = frappe.qb.DocType("Serial No")
	query = (
		frappe.qb.from_(sn)
		.select(sn.name, sn.warehouse)
		.where(sn.item_code == item_code)
		.orderby(sn.creation)
	)

	if from_warehouses:
		query = query.where(sn.warehouse.isin(from_warehouses))
	else:
		query = query.where(Coalesce(sn.warehouse, "") != "")
		query = query.where(sn.company == company)

	if not consider_rejected_warehouses:
		if rejected_warehouses := get_rejected_warehouses():
			query = query.where(sn.warehouse.notin(rejected_warehouses))

	serial_nos = query.run(as_list=True)

	warehouse_serial_nos_map = frappe._dict()
	for serial_no, warehouse in serial_nos:
		warehouse_serial_nos_map.setdefault(warehouse, []).append(serial_no)

	locations = []

	for warehouse, serial_nos in warehouse_serial_nos_map.items():
		qty = len(serial_nos)

		locations.append(
			frappe._dict(
				{
					"qty": qty,
					"warehouse": warehouse,
					"item_code": item_code,
					"serial_nos": serial_nos,
				}
			)
		)

	return locations


def get_available_item_locations_for_batched_item(
	item_code,
	from_warehouses,
	company,
	consider_rejected_warehouses=False,
):
	locations = []
	data = get_auto_batch_nos(
		frappe._dict(
			{
				"item_code": item_code,
				"warehouse": from_warehouses,
				"company": company,
				"based_on": frappe.get_single_value("Stock Settings", "pick_serial_and_batch_based_on"),
			}
		)
	)

	warehouse_wise_batches = frappe._dict()
	rejected_warehouses = get_rejected_warehouses()

	for d in data:
		if not consider_rejected_warehouses and rejected_warehouses and d.warehouse in rejected_warehouses:
			continue

		if d.warehouse not in warehouse_wise_batches:
			warehouse_wise_batches.setdefault(d.warehouse, defaultdict(float))

		warehouse_wise_batches[d.warehouse][d.batch_no] += d.qty

	for warehouse, batches in warehouse_wise_batches.items():
		for batch_no, qty in batches.items():
			locations.append(
				frappe._dict(
					{
						"qty": qty,
						"warehouse": warehouse,
						"item_code": item_code,
						"batch_no": batch_no,
					}
				)
			)

	return locations


def get_available_item_locations_for_other_item(
	item_code,
	from_warehouses,
	company,
	consider_rejected_warehouses=False,
):
	bin = frappe.qb.DocType("Bin")
	query = (
		frappe.qb.from_(bin)
		.select(bin.warehouse, bin.actual_qty.as_("qty"))
		.where((bin.item_code == item_code) & (bin.actual_qty > 0))
		.orderby(bin.creation)
	)

	if from_warehouses:
		query = query.where(bin.warehouse.isin(from_warehouses))
	else:
		wh = frappe.qb.DocType("Warehouse")
		query = query.from_(wh).where((bin.warehouse == wh.name) & (wh.company == company))

	if not consider_rejected_warehouses:
		if rejected_warehouses := get_rejected_warehouses():
			query = query.where(bin.warehouse.notin(rejected_warehouses))

	item_locations = query.run(as_dict=True)

	return item_locations


@frappe.whitelist()
def create_delivery_note(source_name, target_doc=None):
	return create_delivery(source_name, target_doc, "Delivery Note")


@frappe.whitelist()
def get_existing_drafts(source_name: str, target_doctype: str) -> list[str]:
	if target_doctype not in {"Delivery Note", "Sales Invoice"}:
		frappe.throw(_("Unsupported target document type"))

	pick_list = frappe.get_doc("Pick List", source_name)
	pick_list.check_permission("read")

	return frappe.get_list(
		target_doctype,
		filters={"docstatus": 0, "against_pick_list": source_name},
		pluck="name",
		order_by="name",
	)


@frappe.whitelist()
def create_delivery(
	source_name: str, target_doc: str | dict | Document | None = None, target: str | None = None
):
	pick_list = frappe.get_doc("Pick List", source_name)
	pick_list.check_permission("read")
	target = target or (frappe.flags.args or {}).get("target") or "Delivery Note"
	validate_item_locations(pick_list)
	sales_dict = dict()
	documents = []
	sales_orders = get_sales_order_headers({location.sales_order for location in pick_list.locations})

	for key, rows in groupby(sorted(sales_orders, key=get_header_key), key=get_header_key):
		sales_dict[key] = {row.sales_order for row in rows}

	if sales_dict:
		documents.extend(create_delivery_with_so(sales_dict, pick_list, target))

	if any(
		not row.sales_order and flt(row.picked_qty) > flt(row.delivered_qty) for row in pick_list.locations
	):
		documents.append(create_delivery_wo_so(pick_list, target, target_doc).save())

	if not documents:
		frappe.throw(_("Nothing picked in this Pick List is left to deliver."))

	if len(documents) == 1:
		return documents[0]
	else:
		from frappe.utils import comma_and

		doc_list = [get_link_to_form(target, p.name) for p in documents]
		frappe.msgprint(_("{0} created").format(comma_and(doc_list)))


SALES_ORDER_HEADER_FIELDS = (
	"customer",
	"company_address",
	"dispatch_address_name",
	"shipping_address_name",
	"customer_address",
	"currency",
	"selling_price_list",
	"taxes_and_charges",
	"apply_discount_on",
	"additional_discount_percentage",
	"discount_amount",
	"tc_name",
	"terms",
	"payment_terms_template",
)

SALES_ORDER_TAX_KEY_FIELDS = (
	"charge_type",
	"account_head",
	"rate",
	"row_id",
	"included_in_print_rate",
	"cost_center",
)


def get_header_key(sales_order):
	key = tuple(cstr(sales_order.get(field)) for field in SALES_ORDER_HEADER_FIELDS)
	key += (
		tuple(
			tuple(cstr(tax.get(field)) for field in SALES_ORDER_TAX_KEY_FIELDS) for tax in sales_order.taxes
		),
	)
	if has_order_specific_amounts(sales_order):
		key += (sales_order.sales_order,)

	return key


def has_order_specific_amounts(sales_order):
	if flt(sales_order.discount_amount) and not flt(sales_order.additional_discount_percentage):
		return True

	return any(tax.charge_type == "Actual" for tax in sales_order.taxes)


def get_sales_order_headers(sales_orders):
	sales_orders = [so for so in sales_orders if so]
	if not sales_orders:
		return []

	headers = frappe.get_all(
		"Sales Order",
		filters={"name": ("in", sales_orders)},
		fields=["name as sales_order", *SALES_ORDER_HEADER_FIELDS],
	)
	taxes = get_sales_order_taxes(sales_orders)
	for header in headers:
		header.taxes = taxes.get(header.sales_order, [])

	return headers


def get_sales_order_taxes(sales_orders):
	tax = frappe.qb.DocType("Sales Taxes and Charges")
	rows = (
		frappe.qb.from_(tax)
		.select(tax.parent, *[tax[field] for field in SALES_ORDER_TAX_KEY_FIELDS])
		.where((tax.parenttype == "Sales Order") & (tax.parent.isin(sales_orders)))
		.orderby(tax.parent)
		.orderby(tax.idx)
	).run(as_dict=True)

	taxes = {}
	for row in rows:
		taxes.setdefault(row.parent, []).append(row)

	return taxes


def create_dn_wo_so(pick_list, delivery_note=None):
	return create_delivery_wo_so(pick_list, "Delivery Note", delivery_note).save()


def create_delivery_wo_so(pick_list, target, target_doc=None, selected_locations=None):
	if not target_doc:
		# currency comes from the customer or company, not the global default
		target_doc = frappe.new_doc(target, currency=None)

	target_doc.company = pick_list.company

	if not target_doc.customer:
		target_doc.customer = pick_list.customer

	item_table_mapper_without_so = {
		"doctype": f"{target} Item",
		"field_map": {
			"rate": "rate",
			"name": "name",
			"parent": "",
		},
	}
	map_pl_locations(
		pick_list, item_table_mapper_without_so, target_doc, selected_locations=selected_locations
	)
	target_doc.flags.ignore_mandatory = True
	if target == "Sales Invoice":
		target_doc.update_stock = 1

	return target_doc


@frappe.whitelist()
def create_dn_for_pick_lists(
	source_name: str, target_doc: str | dict | Document | None = None, kwargs: str | dict | None = None
):
	"""Get Items from Multiple Pick Lists and create a Delivery Note for filtered customer"""
	if kwargs is None:
		kwargs = {}
	if isinstance(kwargs, str):
		kwargs = json.loads(kwargs)

	pick_list = frappe.get_doc("Pick List", source_name)
	pick_list.check_permission("read")
	validate_item_locations(pick_list)

	sales_order_arg = kwargs.get("sales_order")
	customer_arg = kwargs.get("customer")

	if sales_order_arg:
		sales_orders = {sales_order_arg}
	else:
		sales_orders = {row.sales_order for row in pick_list.locations if row.sales_order}

		if customer_arg:
			sales_orders = frappe.get_all(
				"Sales Order",
				filters={"customer": customer_arg, "name": ["in", list(sales_orders)]},
				pluck="name",
			)

	delivery_note = create_delivery_from_so(
		pick_list, sales_orders, "Delivery Note", target_doc=target_doc, kwargs=kwargs
	)

	# rows without a Sales Order belong to the Pick List's own customer, if it has one
	is_other_customer = customer_arg and pick_list.customer and customer_arg != pick_list.customer
	if (
		not sales_order_arg
		and not is_other_customer
		and not all(item.sales_order for item in pick_list.locations)
	):
		if isinstance(delivery_note, str | dict):
			delivery_note = frappe.get_doc(frappe.parse_json(delivery_note))

		delivery_note = create_delivery_wo_so(
			pick_list, "Delivery Note", delivery_note, set(kwargs.get("filtered_children") or [])
		)

	return delivery_note


def create_dn_with_so(sales_dict, pick_list):
	return create_delivery_with_so(sales_dict, pick_list, "Delivery Note")


def create_delivery_with_so(sales_dict, pick_list, target):
	"""Create target document for each customer (based on SO) in a Pick List."""
	documents = []

	for key in sales_dict:
		document = create_delivery_from_so(pick_list, sales_dict[key], target)
		# e.g. less than one product bundle is picked
		if document and document.get("items"):
			document.flags.ignore_mandatory = True
			# updates packed_items on save
			# save as multiple customers are possible
			if target == "Sales Invoice":
				document.update_stock = 1
			document.save()
			documents.append(document)

	return documents


def create_dn_from_so(pick_list, sales_order_list, delivery_note=None, kwargs=None):
	return create_delivery_from_so(
		pick_list, sales_order_list, "Delivery Note", target_doc=delivery_note, kwargs=kwargs
	)


def create_delivery_from_so(pick_list, sales_order_list, target, target_doc=None, kwargs=None):
	if not sales_order_list:
		return target_doc

	if kwargs is None:
		kwargs = {}

	item_table_mapper = {
		"doctype": f"{target} Item",
		"field_map": {
			"rate": "rate",
			"name": "so_detail",
			"parent": "against_sales_order" if target == "Delivery Note" else "sales_order",
		},
		"condition": lambda doc: abs(doc.delivered_qty) < abs(doc.qty) and doc.delivered_by_supplier != 1,
	}
	selected_locations = set(kwargs.get("filtered_children") or [])

	mapper_kwargs = {"skip_item_mapping": True, "ignore_pricing_rule": pick_list.ignore_pricing_rule}

	target_doc = (
		create_delivery_note_from_sales_order(next(iter(sales_order_list)), target_doc, kwargs=mapper_kwargs)
		if target == "Delivery Note"
		else create_sales_invoice_from_sales_order(
			next(iter(sales_order_list)), target_doc, args=mapper_kwargs
		)
	)

	if not target_doc:
		return

	for so in sales_order_list:
		map_pl_locations(pick_list, item_table_mapper, target_doc, so, selected_locations)

	return target_doc


def map_pl_locations(pick_list, item_mapper, target_doc, sales_order=None, selected_locations=None):
	sales_order_items = (
		{d.name: d for d in frappe.get_doc("Sales Order", sales_order).items} if sales_order else {}
	)
	condition = item_mapper.get("condition")
	# an emptied Sales Order link is stored as ""
	locations = [row for row in pick_list.locations if (row.sales_order or None) == sales_order]
	moved_serial_nos = get_moved_serial_nos(locations)

	for location in locations:
		if location.product_bundle_item:
			continue

		if flt(location.picked_qty) - flt(location.delivered_qty) <= 0:
			continue

		if selected_locations and location.name not in selected_locations:
			continue

		sales_order_item = sales_order_items.get(location.sales_order_item)
		if sales_order_item and condition and not condition(sales_order_item):
			continue

		source_doc = sales_order_item or location

		child_item = map_child_doc(source_doc, target_doc, item_mapper)

		if child_item:
			child_item.against_pick_list = pick_list.name
			child_item.pick_list_item = location.name
			child_item.warehouse = location.warehouse
			child_item.qty = flt(location.picked_qty - location.delivered_qty) / (
				flt(child_item.conversion_factor) or 1
			)
			child_item.batch_no = location.batch_no
			child_item.serial_no = get_pending_serial_nos(location, moved_serial_nos)
			child_item.use_serial_batch_fields = location.use_serial_batch_fields

			if not child_item.qty:
				target_doc.items.remove(child_item)
				continue

			update_child_item(source_doc, child_item, target_doc)

	if sales_order:
		add_product_bundles_to_target(pick_list, target_doc, item_mapper, sales_order, selected_locations)

	set_target_missing_values(target_doc)

	target_doc.company = pick_list.company
	if sales_order:
		target_doc.customer = frappe.get_value("Sales Order", sales_order, "customer")


def get_moved_serial_nos(locations, moved_qty_field="delivered_qty"):
	"""Return the lower-cased serial nos that earlier deliveries or transfers of the partly moved rows took."""
	moved = get_moved_entries([row.name for row in locations if row.serial_no and row.get(moved_qty_field)])
	return {
		row: {entry.serial_no.lower() for entry in entries if entry.serial_no}
		for row, entries in moved.items()
	}


def get_pending_serial_nos(location, moved_serial_nos, moved_qty_field="delivered_qty"):
	"""Return the serial nos a partly moved row still has to move, capped at its pending qty."""
	if not location.get(moved_qty_field):
		return location.serial_no

	moved = moved_serial_nos.get(location.name, set())
	pending_serial_nos = [
		number for number in get_serial_nos(location.serial_no) if number.lower() not in moved
	]
	pending_qty = max(cint(flt(location.picked_qty) - flt(location.get(moved_qty_field))), 0)
	return "\n".join(pending_serial_nos[:pending_qty])


def get_moved_entries(pick_list_items):
	"""Return the serial and batch entries that submitted vouchers of the pick list rows took, by row."""
	if not pick_list_items:
		return {}

	pick_list_item_by_voucher_detail = {}
	for doctype in ("Delivery Note Item", "Sales Invoice Item", "Stock Entry Detail"):
		pick_list_item_by_voucher_detail.update(
			frappe.get_all(
				doctype,
				filters={"pick_list_item": ("in", pick_list_items), "docstatus": 1},
				fields=["name", "pick_list_item"],
				as_list=True,
			)
		)
	if not pick_list_item_by_voucher_detail:
		return {}

	bundle = frappe.qb.DocType("Serial and Batch Bundle")
	entry = frappe.qb.DocType("Serial and Batch Entry")
	entries = (
		frappe.qb.from_(entry)
		.join(bundle)
		.on(entry.parent == bundle.name)
		.select(bundle.voucher_detail_no, entry.serial_no, entry.batch_no, entry.qty)
		.where(
			bundle.voucher_detail_no.isin(list(pick_list_item_by_voucher_detail))
			& (bundle.type_of_transaction == "Outward")
			& (bundle.docstatus == 1)
			& (bundle.is_cancelled == 0)
		)
	).run(as_dict=True)

	moved = defaultdict(list)
	for row in entries:
		moved[pick_list_item_by_voucher_detail[row.voucher_detail_no]].append(row)

	return moved


def add_product_bundles_to_delivery_note(
	pick_list: "PickList", delivery_note, item_mapper, sales_order=None
) -> None:
	return add_product_bundles_to_target(pick_list, delivery_note, item_mapper, sales_order)


def add_product_bundles_to_target(
	pick_list, target_doc, item_mapper, sales_order=None, selected_locations=None
) -> None:
	"""Add product bundles found in pick list to target document.

	When mapping pick list items, the bundle item itself isn't part of the
	locations. Dynamically fetch and add parent bundle item into target document."""
	product_bundles = pick_list._get_product_bundles()
	if selected_locations:
		selected_bundles = {
			row.sales_order_item
			for row in pick_list.locations
			if row.product_bundle_item and row.name in selected_locations
		}
		product_bundles = [so_row for so_row in product_bundles if so_row in selected_bundles]

	product_bundle_qty_map = pick_list._get_product_bundle_qty_map(product_bundles)

	for so_row in product_bundles:
		sales_order_item = frappe.get_doc("Sales Order Item", so_row)
		if sales_order and sales_order_item.parent != sales_order:
			continue

		pending_qty = pick_list._compute_picked_qty_for_bundle(
			so_row, product_bundle_qty_map.get(so_row, {}), pending_only=True
		)
		if not pending_qty:
			continue

		target_bundle_item = map_child_doc(sales_order_item, target_doc, item_mapper)
		target_bundle_item.qty = flt(
			pending_qty / (flt(target_bundle_item.conversion_factor) or 1),
			target_bundle_item.precision("qty"),
		)
		target_bundle_item.against_pick_list = pick_list.name
		update_child_item(sales_order_item, target_bundle_item, target_doc)


@frappe.whitelist()
def create_stock_entry(pick_list: str | dict):
	pick_list = frappe.get_doc(frappe.parse_json(pick_list))
	pick_list.check_permission("read")
	validate_item_locations(pick_list)

	stock_entry = frappe.new_doc("Stock Entry")
	stock_entry.pick_list = pick_list.get("name")
	stock_entry.purpose = pick_list.get("purpose")
	stock_entry.company = pick_list.get("company")

	job_card = pick_list.get("material_request") and frappe.db.get_value(
		"Material Request", pick_list.get("material_request"), "job_card"
	)

	if job_card:
		stock_entry = update_stock_entry_based_on_job_card(pick_list, stock_entry, job_card)
	elif pick_list.get("work_order"):
		stock_entry = update_stock_entry_based_on_work_order(pick_list, stock_entry)
	elif pick_list.get("material_request"):
		stock_entry = update_stock_entry_based_on_material_request(pick_list, stock_entry)
	else:
		stock_entry = update_stock_entry_items_with_no_reference(pick_list, stock_entry)

	stock_entry.set_stock_entry_type()

	if not stock_entry.get("items"):
		return frappe.msgprint(_("All picked items have already been transferred against this Pick List"))

	stock_entry.set_missing_values()

	return stock_entry.as_dict()


@frappe.whitelist()
def get_pending_work_orders(doctype, txt, searchfield, start, page_length, filters, as_dict):
	# same guard as the sibling get_pick_list_query; a Work Order guard would lose Stock and Manufacturing Manager
	frappe.has_permission("Pick List", throw=True)
	check_pick_list_company(filters.get("company"))

	wo = frappe.qb.DocType("Work Order")
	return (
		frappe.qb.from_(wo)
		.select(wo.name, wo.company, wo.planned_start_date)
		.where(
			(wo.status.notin(["Completed", "Stopped"]))
			& (wo.qty > wo.material_transferred_for_manufacturing)
			& (wo.docstatus == 1)
			& (wo.company == filters.get("company"))
			& (wo.name.like(f"%{txt}%"))
		)
		.orderby(Case().when(Locate(txt, wo.name) > 0, Locate(txt, wo.name)).else_(99999))
		.orderby(wo.name)
		.limit(cint(page_length))
		.offset(start)
	).run(as_dict=as_dict)


@frappe.whitelist()
def get_item_details(item_code, uom=None, warehouse=None, company=None):
	frappe.has_permission("Pick List", throw=True)
	details = frappe.db.get_value("Item", item_code, "stock_uom", as_dict=1)
	details.uom = uom or details.stock_uom
	if uom:
		details.update(get_conversion_factor(item_code, uom))

	if warehouse:
		details.actual_qty = flt(get_actual_qty(item_code, warehouse))

	if company:
		details.company_total_stock = get_company_total_stock(item_code, company)

	return details


def get_actual_qty(item_code, warehouse):
	return frappe.db.get_value(
		"Bin",
		{"item_code": item_code, "warehouse": warehouse},
		"actual_qty",
	)


def update_delivery_note_item(source, target, delivery_note):
	return update_child_item(source, target, delivery_note)


def update_child_item(source, target, target_doc):
	cost_center = frappe.db.get_value("Project", target_doc.project, "cost_center")
	if not cost_center:
		cost_center = get_cost_center(source.item_code, "Item", target_doc.company)

	if not cost_center:
		cost_center = get_cost_center(source.item_group, "Item Group", target_doc.company)

	target.cost_center = cost_center


def get_cost_center(for_item, from_doctype, company):
	"""Returns Cost Center for Item or Item Group"""
	return frappe.db.get_value(
		"Item Default",
		fieldname=["buying_cost_center"],
		filters={"parent": for_item, "parenttype": from_doctype, "company": company},
	)


def set_delivery_note_missing_values(target):
	return set_target_missing_values(target)


def set_target_missing_values(target):
	target.run_method("set_missing_values")
	target.run_method("set_po_nos")
	target.run_method("calculate_taxes_and_totals")


def stock_entry_exists(pick_list_name):
	return frappe.db.exists("Stock Entry", {"pick_list": pick_list_name})


def update_stock_entry_based_on_job_card(pick_list, stock_entry, job_card):
	job_card = frappe.db.get_value(
		"Job Card",
		job_card,
		[
			"name",
			"work_order",
			"bom_no",
			"semi_fg_bom",
			"for_quantity",
			"transferred_qty",
			"wip_warehouse",
			"project",
		],
		as_dict=True,
	)

	stock_entry.purpose = "Material Transfer for Manufacture"
	stock_entry.job_card = job_card.name
	stock_entry.work_order = job_card.work_order
	stock_entry.from_bom = 1
	stock_entry.bom_no = job_card.semi_fg_bom or job_card.bom_no
	stock_entry.fg_completed_qty = max(flt(job_card.for_quantity) - flt(job_card.transferred_qty), 0)
	stock_entry.to_warehouse = job_card.wip_warehouse
	stock_entry.project = job_card.project

	job_card_items = get_job_card_items_by_material_request_item(pick_list)

	moved_serial_nos = get_moved_serial_nos(pick_list.locations, "transferred_qty")
	for location in pick_list.locations:
		if get_pending_transfer_stock_qty(location) <= 0:
			continue
		item = frappe._dict()
		update_common_item_properties(item, location, moved_serial_nos)
		item.t_warehouse = job_card.wip_warehouse
		item.job_card_item = job_card_items.get(location.material_request_item)
		stock_entry.append("items", item)

	return stock_entry


def get_job_card_items_by_material_request_item(pick_list):
	material_request_items = [
		location.material_request_item for location in pick_list.locations if location.material_request_item
	]
	if not material_request_items:
		return {}

	return dict(
		frappe.get_all(
			"Material Request Item",
			filters={"name": ["in", material_request_items]},
			fields=["name", "job_card_item"],
			as_list=True,
		)
	)


def update_stock_entry_based_on_work_order(pick_list, stock_entry):
	work_order = frappe.get_doc("Work Order", pick_list.get("work_order"))

	stock_entry.purpose = "Material Transfer for Manufacture"
	stock_entry.work_order = work_order.name
	stock_entry.company = work_order.company
	stock_entry.from_bom = 1
	stock_entry.bom_no = work_order.bom_no
	stock_entry.use_multi_level_bom = work_order.use_multi_level_bom
	stock_entry.fg_completed_qty = 0
	if work_order.bom_no:
		stock_entry.inspection_required = frappe.db.get_value("BOM", work_order.bom_no, "inspection_required")

	is_wip_warehouse_group = frappe.db.get_value("Warehouse", work_order.wip_warehouse, "is_group")
	if not (is_wip_warehouse_group and work_order.skip_transfer):
		wip_warehouse = work_order.wip_warehouse
	else:
		wip_warehouse = None
	stock_entry.to_warehouse = wip_warehouse

	stock_entry.project = work_order.project

	moved_serial_nos = get_moved_serial_nos(pick_list.locations, "transferred_qty")
	for location in pick_list.locations:
		if get_pending_transfer_stock_qty(location) <= 0:
			continue
		item = frappe._dict()
		update_common_item_properties(item, location, moved_serial_nos)
		item.t_warehouse = wip_warehouse

		stock_entry.append("items", item)

	return stock_entry


def update_stock_entry_based_on_material_request(pick_list, stock_entry):
	moved_serial_nos = get_moved_serial_nos(pick_list.locations, "transferred_qty")
	for location in pick_list.locations:
		if get_pending_transfer_stock_qty(location) <= 0:
			continue
		target_warehouse = None
		if location.material_request_item:
			target_warehouse = frappe.get_value(
				"Material Request Item", location.material_request_item, "warehouse"
			)
		item = frappe._dict()
		update_common_item_properties(item, location, moved_serial_nos)
		item.t_warehouse = target_warehouse
		stock_entry.append("items", item)

	return stock_entry


def update_stock_entry_items_with_no_reference(pick_list, stock_entry):
	moved_serial_nos = get_moved_serial_nos(pick_list.locations, "transferred_qty")
	for location in pick_list.locations:
		if get_pending_transfer_stock_qty(location) <= 0:
			continue
		item = frappe._dict()
		update_common_item_properties(item, location, moved_serial_nos)

		stock_entry.append("items", item)

	return stock_entry


def get_pending_transfer_stock_qty(location):
	"""Stock qty of this pick list row still to be moved into a Stock Entry."""
	return flt(location.picked_qty) - flt(location.transferred_qty)


def update_common_item_properties(item, location, moved_serial_nos):
	pending_stock_qty = get_pending_transfer_stock_qty(location)
	item.item_code = location.item_code
	item.item_name = location.item_name
	item.s_warehouse = location.warehouse
	item.transfer_qty = pending_stock_qty
	item.qty = flt(pending_stock_qty / (location.conversion_factor or 1), location.precision("qty"))
	item.uom = location.uom
	item.conversion_factor = location.conversion_factor
	item.stock_uom = location.stock_uom
	item.material_request = location.material_request
	item.serial_no = get_pending_serial_nos(location, moved_serial_nos, "transferred_qty")
	item.batch_no = location.batch_no
	item.use_serial_batch_fields = location.use_serial_batch_fields
	item.material_request_item = location.material_request_item
	item.pick_list_item = location.name


def get_rejected_warehouses():
	if not hasattr(frappe.local, "rejected_warehouses"):
		frappe.local.rejected_warehouses = []

	if not frappe.local.rejected_warehouses:
		frappe.local.rejected_warehouses = frappe.get_all(
			"Warehouse", filters={"is_rejected_warehouse": 1}, pluck="name"
		)

	return frappe.local.rejected_warehouses


def check_pick_list_company(company: str | None) -> None:
	if company is not None and not isinstance(company, str):
		frappe.throw(_("Company must be text"), frappe.ValidationError)

	if not company:
		return

	from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_companies

	allowed_companies = get_allowed_companies(frappe.session.user, "Pick List")
	if allowed_companies and company not in allowed_companies:
		frappe.throw(_("Not permitted for {0}").format(company), frappe.PermissionError)


@frappe.whitelist()
def get_pick_list_query(doctype, txt, searchfield, start, page_len, filters):
	frappe.has_permission("Pick List", throw=True)

	if not filters.get("company"):
		frappe.throw(_("Please select a Company"))

	check_pick_list_company(filters.get("company"))

	PICK_LIST = frappe.qb.DocType("Pick List")
	PICK_LIST_ITEM = frappe.qb.DocType("Pick List Item")
	SALES_ORDER = frappe.qb.DocType("Sales Order")

	# rows without a Sales Order belong to the Pick List's own customer
	customer = Coalesce(SALES_ORDER.customer, PICK_LIST.customer)
	query = (
		frappe.qb.from_(PICK_LIST)
		.join(PICK_LIST_ITEM)
		.on(PICK_LIST.name == PICK_LIST_ITEM.parent)
		.left_join(SALES_ORDER)
		.on(PICK_LIST_ITEM.sales_order == SALES_ORDER.name)
		.select(
			PICK_LIST.name,
			customer.as_("customer"),
			Replace(GROUP_CONCAT(PICK_LIST_ITEM.sales_order).distinct(), ",", "<br>").as_("sales_order"),
		)
		.where(PICK_LIST.docstatus == 1)
		.where(PICK_LIST.purpose == "Delivery")
		.where(PICK_LIST.status.isin(["Open", "Partly Delivered"]))
		.where(PICK_LIST.company == filters.get("company"))
		.where(customer == filters.get("customer"))
		.groupby(PICK_LIST.name)
	)

	for permission_doctype, table in (("Pick List", PICK_LIST), ("Sales Order", SALES_ORDER)):
		for condition in get_user_permission_conditions_qb(permission_doctype, table):
			query = query.where(condition)

	if filters.get("sales_order"):
		query = query.where(PICK_LIST_ITEM.sales_order == filters.get("sales_order"))

	if txt:
		meta = frappe.get_meta("Pick List")
		search_fields = meta.get_search_fields()

		txt = f"%{txt}%"
		txt_condition = PICK_LIST[search_fields[-1]].like(txt)

		for field in search_fields[:-1]:
			txt_condition |= PICK_LIST[field].like(txt)

		query = query.where(txt_condition)

	return query.run(as_dict=True)


def get_delivered_bundle_component_qty(pick_list, sales_order_items):
	"""Return the delivered qty and the lower-cased delivered serial nos by bundle location key."""
	delivered_qty, delivered_serial_nos = defaultdict(float), defaultdict(set)
	for parenttype in ("Delivery Note", "Sales Invoice"):
		for row in get_delivered_packed_items(pick_list, parenttype, sales_order_items):
			key = (row.so_detail, row.item_code, row.warehouse, row.batch_no or "")
			delivered_qty[key] += flt(row.delivered_qty)
			delivered_serial_nos[key].update(number.lower() for number in get_serial_nos(row.serial_no))

	return delivered_qty, delivered_serial_nos


def get_delivered_packed_items(pick_list, parenttype, sales_order_items):
	packed_item = frappe.qb.DocType("Packed Item")
	transaction_item = frappe.qb.DocType(f"{parenttype} Item")
	query = (
		frappe.qb.from_(transaction_item)
		.inner_join(packed_item)
		.on(
			(packed_item.parent == transaction_item.parent)
			& (packed_item.parent_detail_docname == transaction_item.name)
			& (packed_item.parenttype == parenttype)
		)
	)
	conditions = (
		(transaction_item.docstatus == 1)
		& (transaction_item.against_pick_list == pick_list)
		& transaction_item.so_detail.isin(sales_order_items)
	)

	if parenttype == "Sales Invoice":
		transaction = frappe.qb.DocType(parenttype)
		query = query.inner_join(transaction).on(transaction.name == transaction_item.parent)
		conditions &= transaction.update_stock == 1

	return (
		query.select(
			transaction_item.so_detail,
			packed_item.item_code,
			packed_item.warehouse,
			packed_item.batch_no,
			packed_item.serial_no,
			Sum(packed_item.qty).as_("delivered_qty"),
		)
		.where(conditions)
		.groupby(
			transaction_item.so_detail,
			packed_item.item_code,
			packed_item.warehouse,
			packed_item.batch_no,
			packed_item.serial_no,
		)
	).run(as_dict=True)
