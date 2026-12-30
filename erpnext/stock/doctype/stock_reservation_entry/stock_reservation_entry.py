# Copyright (c) 2023, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict
from typing import Literal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import Case, Order
from frappe.query_builder.functions import Max, Min, Sum
from frappe.utils import ceil, cint, floor, flt, now_datetime, nowdate, nowtime, parse_json

from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.utils import _get_stock_balance, get_or_make_bin

# a reservation from these is limited to its own source row
SOURCE_ROW_LIMITED_VOUCHER_TYPES = ("Stock Entry", "Production Plan")


class StockReservationEntry(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.serial_and_batch_entry.serial_and_batch_entry import SerialandBatchEntry

		amended_from: DF.Link | None
		available_qty: DF.Float
		company: DF.Link | None
		consumed_qty: DF.Float
		delivered_qty: DF.Float
		from_voucher_detail_no: DF.Data | None
		from_voucher_no: DF.DynamicLink | None
		from_voucher_type: DF.Literal[
			"",
			"Pick List",
			"Purchase Receipt",
			"Purchase Invoice",
			"Stock Entry",
			"Work Order",
			"Production Plan",
			"Subcontracting Inward Order",
		]
		has_batch_no: DF.Check
		has_serial_no: DF.Check
		item_code: DF.Link | None
		project: DF.Link | None
		reservation_based_on: DF.Literal["Qty", "Serial and Batch"]
		reserved_qty: DF.Float
		sb_entries: DF.Table[SerialandBatchEntry]
		status: DF.Literal[
			"Draft",
			"Partially Reserved",
			"Reserved",
			"Partially Delivered",
			"Partially Used",
			"Delivered",
			"Cancelled",
			"Closed",
		]
		stock_uom: DF.Link | None
		transferred_qty: DF.Float
		voucher_detail_no: DF.Data | None
		voucher_no: DF.DynamicLink | None
		voucher_qty: DF.Float
		voucher_type: DF.Literal[
			"",
			"Sales Order",
			"Work Order",
			"Subcontracting Inward Order",
			"Production Plan",
			"Subcontracting Order",
		]
		warehouse: DF.Link | None
	# end: auto-generated types

	def validate(self) -> None:
		from erpnext.stock.utils import validate_disabled_warehouse, validate_warehouse_company

		self.validate_amended_doc()
		self.validate_mandatory()
		self.validate_voucher()
		self.validate_group_warehouse()
		validate_disabled_warehouse(self.warehouse)
		validate_warehouse_company(self.warehouse, self.company)
		self.validate_uom_is_integer()

	def before_insert(self) -> None:
		self.delivered_qty = self.consumed_qty = self.transferred_qty = 0

	def validate_voucher(self) -> None:
		if self.voucher_type == "Sales Order" and not frappe.get_single_value(
			"Stock Settings", "enable_stock_reservation"
		):
			frappe.throw(
				_("Please enable {0} in the {1}.").format(
					frappe.bold(_("Stock Reservation")), frappe.bold(_("Stock Settings"))
				)
			)

		if frappe.db.get_value(self.voucher_type, self.voucher_no, "docstatus") != 1:
			frappe.throw(
				_("{0} {1} must be submitted to reserve stock against it.").format(
					_(self.voucher_type), frappe.bold(self.voucher_no)
				)
			)

		if self.voucher_type == "Sales Order" and not self.is_row_of_voucher():
			frappe.throw(
				_("Item {0} is not a row of {1} {2}.").format(
					frappe.bold(self.item_code), _(self.voucher_type), frappe.bold(self.voucher_no)
				)
			)

	def is_row_of_voucher(self) -> bool:
		filters = {"name": self.voucher_detail_no, "parent": self.voucher_no, "item_code": self.item_code}
		return bool(frappe.db.exists("Sales Order Item", filters) or frappe.db.exists("Packed Item", filters))

	def before_submit(self) -> None:
		self.set_reservation_based_on()
		self.validate_reservation_based_on_qty()
		self.auto_reserve_serial_and_batch()
		self.validate_reservation_based_on_serial_and_batch()

	def on_submit(self) -> None:
		self.update_reserved_qty_in_voucher()
		self.update_reserved_qty_in_pick_list()
		self.update_status()
		self.update_reserved_stock_in_bin()

	def on_update_after_submit(self) -> None:
		self.can_be_updated()
		self.validate_uom_is_integer()
		self.set_reservation_based_on()
		self.validate_reservation_based_on_qty()
		self.validate_reservation_based_on_serial_and_batch()
		self.update_reserved_qty_in_voucher()
		self.update_status()
		self.update_reserved_stock_in_bin()
		self.reload()

	def on_cancel(self) -> None:
		self.update_reserved_qty_in_voucher()
		self.update_unreserved_qty_in_sre()
		self.update_reserved_qty_in_pick_list()
		self.update_status()
		self.update_reserved_stock_in_bin()

	def before_cancel(self) -> None:
		self.validate_reserved_entries()
		self.validate_order_usage()

	def validate_order_usage(self) -> None:
		"""Stock an order has transferred or consumed is released by closing the order, not by cancelling its reservation."""
		if self.voucher_type not in ("Work Order", "Subcontracting Order") or not (
			flt(self.transferred_qty) or flt(self.consumed_qty)
		):
			return

		status = frappe.db.get_value(self.voucher_type, self.voucher_no, "status")
		# a closed Subcontracting Order keeps its used reservations and can be re-opened
		if status == "Cancelled" or (status == "Closed" and self.voucher_type == "Work Order"):
			return

		if (
			self.from_voucher_type == "Stock Entry"
			and frappe.db.get_value("Stock Entry", self.from_voucher_no, "docstatus") == 2
		):
			return

		frappe.throw(
			_(
				"Stock Reservation Entry {0} is already used by {1} {2}. Close the {1} to release the unused stock."
			).format(frappe.bold(self.name), _(self.voucher_type), frappe.bold(self.voucher_no))
		)

	def validate_reserved_entries(self):
		if self.from_voucher_type not in ("Purchase Receipt", "Purchase Invoice"):
			return

		entries = frappe.get_all(
			"Stock Reservation Entry",
			fields=["voucher_no as name"],
			filters={
				"status": "Closed",
				"docstatus": 1,
				"from_voucher_type": self.from_voucher_type,
				"from_voucher_no": self.from_voucher_no,
			},
		)

		if entries:
			work_orders = frappe.get_all(
				"Work Order",
				fields=["name"],
				filters={"production_plan": ("in", [entry.name for entry in entries])},
			)

			frappe.throw(
				_(
					"Cannot cancel Stock Reservation Entry {0}, as it has been used in the work order {1}. Please cancel the work order first or unreserve the stock"
				).format(
					", ".join([frappe.bold(entry.name) for entry in entries]),
					", ".join([frappe.bold(wo.name) for wo in work_orders]),
				)
			)

	def update_unreserved_qty_in_sre(self):
		if self.voucher_type != "Delivery Note":
			self.give_back_to_from_voucher(self.get_serial_batch_entries())

	def give_back_to_from_voucher(self, released: frappe._dict) -> None:
		"""Return `released` serial and batch qty to the reservations this one was taken from and recount them."""
		if not (self.from_voucher_type and self.from_voucher_detail_no):
			return

		if self.has_batch_no or self.has_serial_no:
			self.give_back_serial_batch(released)

		self.update_delivered_qty_in_from_voucher_reservations()

	def update_delivered_qty_in_from_voucher_reservations(self):
		"""Recount the delivered qty of the reservations this one was taken from, each by its own reservation mode."""
		sres = self.get_from_voucher_reservation_entries()
		open_qty = get_serial_batch_open_qty([row.name for row in sres])
		counted_qty = 0.0
		for row in sres:
			if row.name in open_qty:
				delivered_qty = row.reserved_qty - open_qty[row.name]
				set_delivered_qty(row, delivered_qty)
				counted_qty += delivered_qty

		self.spread_used_qty([row for row in sres if row.name not in open_qty], counted_qty)

		for warehouse in {row.warehouse for row in sres}:
			frappe.get_cached_doc(
				"Inventory Level", get_or_make_bin(self.item_code, warehouse)
			).update_reserved_stock()

	def spread_used_qty(self, sres: list, counted_qty: float = 0) -> None:
		"""Spread the used qty of reservations taken from the source row, less `counted_qty`, over these reservations oldest first."""
		if not sres:
			return

		sre = frappe.qb.DocType("Stock Reservation Entry")
		used_qty = sre.delivered_qty + sre.transferred_qty + sre.consumed_qty
		delivered_qty = (
			frappe.qb.from_(sre)
			.select(Sum(Case().when(sre.docstatus == 1, sre.reserved_qty).else_(used_qty)))
			.where(
				(sre.docstatus.isin([1, 2]))
				& (sre.item_code == self.item_code)
				& (sre.from_voucher_type == self.from_voucher_type)
				& (sre.from_voucher_no == self.from_voucher_no)
				& (sre.from_voucher_detail_no == self.from_voucher_detail_no)
			)
		).run(as_list=True)[0][0] or 0
		delivered_qty = max(delivered_qty - counted_qty, 0)

		for row in sres:
			qty = min(row.reserved_qty, delivered_qty)
			set_delivered_qty(row, qty)
			delivered_qty -= qty

	def release_reversed_usage(self, field: str, row_wise_serial_batch: dict) -> None:
		"""Give the source reservations back the transfer or consumption a cancelled entry reversed on this cancelled reservation."""
		if (self.has_batch_no or self.has_serial_no) and self.reservation_based_on == "Serial and Batch":
			before = self.get_delivered_serial_batch_entries()
			self.consume_serial_batch_for_material_transfer(row_wise_serial_batch)
			self.db_set(field, self.matched_serial_batch_qty, update_modified=False)
			after = self.get_delivered_serial_batch_entries()
			released = frappe._dict(
				serial_nos=[
					serial_no for serial_no in before.serial_nos if serial_no not in after.serial_nos
				],
				batches={batch_no: qty - after.batches[batch_no] for batch_no, qty in before.batches.items()},
			)
			self.give_back_serial_batch(released)

		self.update_delivered_qty_in_from_voucher_reservations()

	def give_back_serial_batch(self, released: frappe._dict) -> None:
		"""Lower the delivered serial and batch qty of the source reservations by `released` once."""
		sources = self.get_from_voucher_reservation_entries()
		move_serial_batch_delivered_qty(
			{row.name: row.delivered_qty for row in sources}, released, release=True
		)

	def get_delivered_serial_batch_entries(self) -> frappe._dict:
		serial_nos = []
		batches = defaultdict(float)
		for entry in self.sb_entries:
			if entry.serial_no and flt(entry.delivered_qty):
				serial_nos.append(entry.serial_no)
			elif entry.batch_no:
				batches[entry.batch_no] += flt(entry.delivered_qty)

		return frappe._dict({"serial_nos": serial_nos, "batches": batches})

	def get_serial_batch_entries(self):
		serial_nos = []
		batches = defaultdict(float)
		for entry in self.sb_entries:
			if entry.serial_no:
				if flt(entry.qty) and not flt(entry.delivered_qty):
					serial_nos.append(entry.serial_no)
			elif entry.batch_no:
				batches[entry.batch_no] += flt(entry.qty) - flt(entry.delivered_qty)

		return frappe._dict(
			{
				"serial_nos": serial_nos,
				"batches": batches,
			}
		)

	def get_from_voucher_reservation_entries(self):
		"""Submitted reservations this one was taken from, oldest first, locked until the transaction ends."""
		sre = frappe.qb.DocType("Stock Reservation Entry")
		return (
			frappe.qb.from_(sre)
			.select(
				sre.name,
				sre.docstatus,
				sre.voucher_qty,
				sre.reserved_qty,
				sre.delivered_qty,
				sre.transferred_qty,
				sre.consumed_qty,
				sre.warehouse,
			)
			.where(
				(sre.docstatus == 1)
				& (sre.voucher_type == self.from_voucher_type)
				& (sre.voucher_no == self.from_voucher_no)
				& (sre.voucher_detail_no == self.from_voucher_detail_no)
				& (sre.item_code == self.item_code)
			)
			.orderby(sre.creation)
			.for_update()
		).run(as_dict=True)

	def validate_amended_doc(self) -> None:
		"""Raises an exception if document is amended."""

		if self.amended_from:
			msg = _("Cannot amend {0} {1}, please create a new one instead.").format(
				self.doctype, frappe.bold(self.amended_from)
			)
			frappe.throw(msg)

	def validate_mandatory(self) -> None:
		"""Raises an exception if mandatory fields are not set."""

		mandatory = [
			"item_code",
			"warehouse",
			"voucher_type",
			"voucher_no",
			"voucher_detail_no",
			"available_qty",
			"voucher_qty",
			"stock_uom",
			"reserved_qty",
			"company",
		]
		for d in mandatory:
			if not self.get(d):
				msg = _("{0} is required").format(self.meta.get_translated_label(d))
				frappe.throw(msg)

	def validate_group_warehouse(self) -> None:
		"""Raises an exception if `Warehouse` is a Group Warehouse."""

		if frappe.get_cached_value("Warehouse", self.warehouse, "is_group"):
			msg = _("Stock cannot be reserved in group warehouse {0}.").format(frappe.bold(self.warehouse))
			frappe.throw(msg, title=_("Invalid Warehouse"))

	def validate_uom_is_integer(self) -> None:
		"""Validates `Reserved Qty` with Stock UOM."""

		if cint(frappe.db.get_value("UOM", self.stock_uom, "must_be_whole_number", cache=True)):
			if cint(self.reserved_qty) != flt(self.reserved_qty, self.precision("reserved_qty")):
				msg = _(
					"Reserved Qty ({0}) cannot be a fraction. To allow this, disable '{1}' in UOM {2}."
				).format(
					flt(self.reserved_qty, self.precision("reserved_qty")),
					frappe.bold(_("Must be Whole Number")),
					frappe.bold(self.stock_uom),
				)
				frappe.throw(msg)

	def set_reservation_based_on(self) -> None:
		"""Sets `Reservation Based On` based on `Has Serial No` and `Has Batch No`."""

		if (self.reservation_based_on == "Serial and Batch") and (
			not self.has_serial_no and not self.has_batch_no
		):
			self.db_set("reservation_based_on", "Qty")

	def validate_reservation_based_on_qty(self) -> None:
		"""Validates `Reserved Qty` when `Reservation Based On` is `Qty`."""

		if self.reservation_based_on == "Qty" and self.voucher_type != "Subcontracting Inward Order":
			self.validate_with_allowed_qty(self.reserved_qty)

	def auto_reserve_serial_and_batch(self, based_on: str | None = None) -> None:
		"""Auto pick Serial and Batch Nos to reserve when `Reservation Based On` is `Serial and Batch`."""
		if (
			not self.from_voucher_type
			and (self.get("_action") == "submit")
			and (self.has_serial_no or self.has_batch_no)
			and frappe.get_single_value("Stock Settings", "auto_reserve_serial_and_batch")
			and not self.sb_entries
		):
			from erpnext.stock.doctype.batch.batch import get_available_batches
			from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos_for_outward
			from erpnext.stock.serial_batch_bundle import get_serial_nos_batch

			self.reservation_based_on = "Serial and Batch"
			self.sb_entries.clear()

			kwargs = frappe._dict(
				{
					"item_code": self.item_code,
					"warehouse": self.warehouse,
					"qty": abs(self.reserved_qty) or 0,
					"posting_datetime": now_datetime(),
					"based_on": based_on
					or frappe.get_single_value("Stock Settings", "pick_serial_and_batch_based_on"),
				}
			)

			serial_nos, batch_nos = [], []
			if self.has_serial_no:
				serial_nos = get_serial_nos_for_outward(kwargs)
			if self.has_batch_no:
				batch_nos = get_available_batches(kwargs)

			if serial_nos:
				serial_no_wise_batch = frappe._dict({})

				if self.has_batch_no:
					serial_no_wise_batch = get_serial_nos_batch(serial_nos)

				for serial_no in serial_nos:
					self.append(
						"sb_entries",
						{
							"serial_no": serial_no,
							"qty": 1,
							"batch_no": serial_no_wise_batch.get(serial_no),
							"warehouse": self.warehouse,
						},
					)
			elif batch_nos:
				for batch_no, batch_qty in batch_nos.items():
					self.append(
						"sb_entries",
						{
							"batch_no": batch_no,
							"qty": batch_qty,
							"warehouse": self.warehouse,
						},
					)

	def validate_reservation_based_on_serial_and_batch(self) -> None:
		"""Validates `Reserved Qty`, `Serial and Batch Nos` when `Reservation Based On` is `Serial and Batch`."""
		is_production_voucher = self.voucher_type in ["Work Order", "Subcontracting Order"]
		if is_production_voucher:
			if self.from_voucher_type:
				return

			self.validate_with_allowed_qty(self.reserved_qty)
			if not self.sb_entries:
				return

		if self.reservation_based_on == "Serial and Batch":
			allow_partial_reservation = frappe.get_single_value("Stock Settings", "allow_partial_reservation")

			available_serial_nos = []
			if self.has_serial_no:
				available_serial_nos = get_available_serial_nos_to_reserve(
					self.item_code, self.warehouse, self.has_batch_no, ignore_sre=self.name
				)

				if not available_serial_nos:
					msg = _("Stock not available for Item {0} in Warehouse {1}.").format(
						frappe.bold(self.item_code), frappe.bold(self.warehouse)
					)
					frappe.throw(msg)

			qty_to_be_reserved = 0
			selected_batch_nos, selected_serial_nos = [], []
			serial_label = SerialBatchIdentity("Serial No").get_label
			batch_label = SerialBatchIdentity("Batch").get_label
			for entry in self.sb_entries:
				entry.warehouse = self.warehouse

				if self.has_serial_no:
					entry.qty = 1

					key = (
						(entry.serial_no, self.warehouse, entry.batch_no)
						if self.has_batch_no
						else (entry.serial_no, self.warehouse)
					)
					if key not in available_serial_nos:
						msg = _(
							"Row #{0}: Serial No {1} for Item {2} is not available in {3} {4} or might be reserved in another {5}."
						).format(
							entry.idx,
							frappe.bold(serial_label(entry.serial_no)),
							frappe.bold(self.item_code),
							_("Batch {0} and Warehouse").format(frappe.bold(batch_label(entry.batch_no)))
							if self.has_batch_no
							else _("Warehouse"),
							frappe.bold(self.warehouse),
							frappe.bold(_("Stock Reservation Entry")),
						)

						frappe.throw(msg)

					if entry.serial_no in selected_serial_nos:
						msg = _("Row #{0}: Serial No {1} is already selected.").format(
							entry.idx, frappe.bold(serial_label(entry.serial_no))
						)
						frappe.throw(msg)
					else:
						selected_serial_nos.append(entry.serial_no)

				elif self.has_batch_no:
					if cint(frappe.db.get_value("Batch", entry.batch_no, "disabled")):
						msg = _(
							"Row #{0}: Stock cannot be reserved for Item {1} against a disabled Batch {2}."
						).format(
							entry.idx, frappe.bold(self.item_code), frappe.bold(batch_label(entry.batch_no))
						)
						frappe.throw(msg)

					available_qty_to_reserve = get_available_qty_to_reserve(
						self.item_code, self.warehouse, entry.batch_no, ignore_sre=self.name
					)

					if available_qty_to_reserve <= 0:
						msg = _(
							"Row #{0}: Stock not available to reserve for Item {1} against Batch {2} in Warehouse {3}."
						).format(
							entry.idx,
							frappe.bold(self.item_code),
							frappe.bold(batch_label(entry.batch_no)),
							frappe.bold(self.warehouse),
						)
						frappe.throw(msg)

					if entry.qty > available_qty_to_reserve:
						if allow_partial_reservation:
							entry.qty = available_qty_to_reserve
							if self.get("_action") == "update_after_submit":
								entry.db_update()
						else:
							msg = _(
								"Row #{0}: Qty should be less than or equal to Available Qty to Reserve (Actual Qty - Reserved Qty) {1} for Item {2} against Batch {3} in Warehouse {4}."
							).format(
								entry.idx,
								frappe.bold(available_qty_to_reserve),
								frappe.bold(self.item_code),
								frappe.bold(batch_label(entry.batch_no)),
								frappe.bold(self.warehouse),
							)
							frappe.throw(msg)

					if entry.batch_no in selected_batch_nos:
						msg = _("Row #{0}: Batch No {1} is already selected.").format(
							entry.idx, frappe.bold(batch_label(entry.batch_no))
						)
						frappe.throw(msg)
					else:
						selected_batch_nos.append(entry.batch_no)

				qty_to_be_reserved += entry.qty

			if not qty_to_be_reserved:
				msg = _("Please select Serial/Batch Nos to reserve or change Reservation Based On to Qty.")
				frappe.throw(msg)

			if is_production_voucher:
				return

			# Should be called after validating Serial and Batch Nos.
			if self.voucher_type != "Subcontracting Inward Order":
				self.validate_with_allowed_qty(qty_to_be_reserved)
			self.db_set("reserved_qty", qty_to_be_reserved)

	def update_reserved_qty_in_voucher(
		self, reserved_qty_field: str = "stock_reserved_qty", update_modified: bool = True
	) -> None:
		"""Updates total reserved qty in the voucher."""

		item_doctype = {
			"Sales Order": "Sales Order Item",
			"Work Order": "Work Order Item",
			"Production Plan": "Production Plan Sub Assembly Item",
			"Subcontracting Order": "Subcontracting Order Supplied Item",
		}.get(self.voucher_type, None)

		if item_doctype:
			sre = frappe.qb.DocType("Stock Reservation Entry")
			reserved_qty = (
				frappe.qb.from_(sre)
				.select(Sum(sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty))
				.where(
					(sre.docstatus == 1)
					& (sre.voucher_type == self.voucher_type)
					& (sre.voucher_no == self.voucher_no)
					& (sre.voucher_detail_no == self.voucher_detail_no)
				)
			).run(as_list=True)[0][0] or 0

			if self.voucher_type == "Production Plan" and frappe.db.exists(
				"Material Request Plan Item", self.voucher_detail_no
			):
				item_doctype = "Material Request Plan Item"

			frappe.db.set_value(
				item_doctype,
				self.voucher_detail_no,
				reserved_qty_field,
				reserved_qty,
				update_modified=update_modified,
			)

	def update_reserved_qty_in_pick_list(
		self, reserved_qty_field: str = "stock_reserved_qty", update_modified: bool = True
	) -> None:
		"""Updates total reserved qty in the Pick List."""

		if self.from_voucher_type == "Pick List" and self.from_voucher_no and self.from_voucher_detail_no:
			sre = frappe.qb.DocType("Stock Reservation Entry")
			reserved_qty = (
				frappe.qb.from_(sre)
				.select(Sum(sre.reserved_qty))
				.where(
					(sre.docstatus == 1)
					& (sre.from_voucher_type == "Pick List")
					& (sre.from_voucher_no == self.from_voucher_no)
					& (sre.from_voucher_detail_no == self.from_voucher_detail_no)
				)
			).run(as_list=True)[0][0] or 0

			frappe.db.set_value(
				"Pick List Item",
				self.from_voucher_detail_no,
				reserved_qty_field,
				reserved_qty,
				update_modified=update_modified,
			)

	def update_reserved_stock_in_bin(self) -> None:
		"""Updates `Reserved Stock` in Inventory Level."""

		bin_name = get_or_make_bin(self.item_code, self.warehouse)
		bin_doc = frappe.get_cached_doc("Inventory Level", bin_name)
		bin_doc.update_reserved_stock()

	def update_status(self, status: str | None = None, update_modified: bool = True) -> None:
		"""Updates status based on Voucher Qty, Reserved Qty and Delivered Qty."""
		frappe.db.set_value(
			self.doctype, self.name, "status", status or get_status(self), update_modified=update_modified
		)

	def can_be_updated(self) -> None:
		"""Raises an exception if `Stock Reservation Entry` is not allowed to be updated."""

		if self.status in ("Partially Delivered", "Delivered"):
			msg = _(
				"{0} {1} cannot be updated. If you need to make changes, we recommend canceling the existing entry and creating a new one."
			).format(self.status, self.doctype)
			frappe.throw(msg)

		if self.from_voucher_type == "Pick List":
			msg = _(
				"Stock Reservation Entry created against a Pick List cannot be updated. If you need to make changes, we recommend canceling the existing entry and creating a new one."
			)
			frappe.throw(msg)

		used_qty = flt(self.delivered_qty) + flt(self.consumed_qty) + flt(self.transferred_qty)
		if flt(used_qty, self.precision("reserved_qty")) > 0 and not self.is_child_table_same("sb_entries"):
			msg = _(
				"Serial and Batch Reservation cannot be updated as the Stock Reservation Entry has already been delivered, consumed or transferred."
			)
			frappe.throw(msg)

	def validate_with_allowed_qty(self, qty_to_be_reserved: float) -> None:
		"""Validates `Reserved Qty` with `Max Reserved Qty`."""

		self.db_set(
			"available_qty",
			get_available_qty_to_reserve(self.item_code, self.warehouse, ignore_sre=self.name),
		)

		total_reserved_qty = self.get_total_reserved_qty()

		voucher_delivered_qty = 0
		# the row's deliveries do not reduce a limit set by the source row
		if (
			self.voucher_type == "Sales Order"
			and self.from_voucher_type not in SOURCE_ROW_LIMITED_VOUCHER_TYPES
		):
			voucher_detail_no = self.voucher_detail_no
			is_packed_item = not frappe.db.exists("Sales Order Item", self.voucher_detail_no)
			if is_packed_item:
				voucher_detail_no = frappe.get_value(
					"Packed Item", self.voucher_detail_no, "parent_detail_docname"
				)

			delivered_qty, conversion_factor, stock_qty = frappe.db.get_value(
				"Sales Order Item", voucher_detail_no, ["delivered_qty", "conversion_factor", "stock_qty"]
			)
			voucher_delivered_qty = flt(delivered_qty) * flt(conversion_factor)
			if is_packed_item:
				# the row's delivered qty is in bundle units; scale it to component units
				voucher_delivered_qty *= flt(self.voucher_qty) / (flt(stock_qty) or 1)
		elif (
			self.voucher_type == "Work Order"
			and not self.from_voucher_type
			and self.get("_action") == "submit"
		):
			voucher_delivered_qty = self.get_work_order_row_used_qty()

		allowed_qty = min(self.available_qty, (self.voucher_qty - voucher_delivered_qty - total_reserved_qty))
		if self.voucher_type == "Sales Order" and self.from_voucher_type in SOURCE_ROW_LIMITED_VOUCHER_TYPES:
			allowed_qty = min(allowed_qty, self.get_sales_order_row_pending_qty())
		allowed_qty = flt(allowed_qty, self.precision("reserved_qty"))
		qty_to_be_reserved = flt(qty_to_be_reserved, self.precision("reserved_qty"))

		if self.get("_action") != "submit" and self.voucher_type == "Sales Order" and allowed_qty <= 0:
			msg = _("Item {0} is already reserved/delivered against Sales Order {1}.").format(
				frappe.bold(self.item_code), frappe.bold(self.voucher_no)
			)

			if self.docstatus == 1:
				self.cancel()
				return frappe.msgprint(msg)
			else:
				frappe.throw(msg)

		if qty_to_be_reserved > allowed_qty:
			actual_qty = _get_stock_balance(self.item_code, self.warehouse)
			msg = _(
				"Cannot reserve more than Allowed Qty {0} {1} for Item {2} against {3} {4}.<br /><br />"
				"The <b>Allowed Qty</b> is calculated as follows:<br />"
				"<ul>"
				"<li>Actual Qty [Available Qty at Warehouse] = {5}</li>"
				"<li>Reserved Stock [Ignore current SRE] = {6}</li>"
				"<li>Available Qty To Reserve [Actual Qty - Reserved Stock] = {7}</li>"
				"<li>Voucher Qty [Voucher Item Qty] = {8}</li>"
				"<li>Delivered Qty [Qty delivered against the Voucher Item] = {9}</li>"
				"<li>Total Reserved Qty [Qty reserved against the Voucher Item] = {10}</li>"
				"<li>Allowed Qty [Minimum of (Available Qty To Reserve, (Voucher Qty - Delivered Qty - Total Reserved Qty))] = {11}</li>"
				"</ul>"
			).format(
				frappe.bold(allowed_qty),
				self.stock_uom,
				frappe.bold(self.item_code),
				self.voucher_type,
				frappe.bold(self.voucher_no),
				actual_qty,
				actual_qty - self.available_qty,
				self.available_qty,
				self.voucher_qty,
				voucher_delivered_qty,
				total_reserved_qty,
				allowed_qty,
			)
			frappe.throw(msg)

		if qty_to_be_reserved <= self.delivered_qty:
			msg = _("Reserved Qty should be greater than Delivered Qty.")
			frappe.throw(msg)

	def get_sales_order_row_pending_qty(self) -> float:
		"""Stock qty of the Sales Order row not delivered yet and not held by other entries."""
		if frappe.db.exists("Sales Order Item", self.voucher_detail_no):
			stock_qty, delivered_qty, conversion_factor = frappe.db.get_value(
				"Sales Order Item",
				self.voucher_detail_no,
				["stock_qty", "delivered_qty", "conversion_factor"],
			)
			pending_qty = flt(stock_qty) - flt(delivered_qty) * flt(conversion_factor)
		else:
			from erpnext.stock.doctype.packed_item.packed_item import get_delivered_qty_of_packed_items

			delivered_qty = get_delivered_qty_of_packed_items([self.voucher_detail_no])
			pending_qty = flt(frappe.db.get_value("Packed Item", self.voucher_detail_no, "qty")) - flt(
				delivered_qty.get(self.voucher_detail_no)
			)

		reserved_qty = get_sre_reserved_qty_for_voucher_detail_no(
			self.item_code, self.voucher_type, self.voucher_no, self.voucher_detail_no, ignore_sre=self.name
		)
		return pending_qty - reserved_qty

	def get_work_order_row_used_qty(self) -> float:
		"""Qty of the Work Order row a Subcontracting Order took over or moved to WIP without a reservation."""
		subcontracted_qty, transferred_qty = frappe.db.get_value(
			"Work Order Item", self.voucher_detail_no, ["subcontracted_qty", "transferred_qty"]
		)
		if not flt(transferred_qty):
			return flt(subcontracted_qty)

		return flt(subcontracted_qty) + max(flt(transferred_qty) - self.get_qty_reserved_in_wip(), 0)

	def get_qty_reserved_in_wip(self) -> float:
		"""Qty of the row item reserved in WIP, by its Material Transfers for Manufacture or by hand."""
		wip_warehouse = frappe.db.get_value("Work Order", self.voucher_no, "wip_warehouse")
		sre = frappe.qb.DocType("Stock Reservation Entry")
		ste = frappe.qb.DocType("Stock Entry")
		reserved_qty = (
			frappe.qb.from_(sre)
			.left_join(ste)
			.on((sre.from_voucher_type == "Stock Entry") & (ste.name == sre.from_voucher_no))
			.select(Sum(sre.reserved_qty))
			.where(
				(sre.docstatus == 1)
				& (sre.item_code == self.item_code)
				& (sre.voucher_type == self.voucher_type)
				& (sre.voucher_no == self.voucher_no)
				& (sre.voucher_detail_no == self.voucher_detail_no)
				& ((sre.warehouse == wip_warehouse) | (ste.purpose == "Material Transfer for Manufacture"))
			)
		).run()

		return flt(reserved_qty[0][0])

	def get_total_reserved_qty(self) -> float:
		"""Returns the qty other entries hold against the voucher row."""
		if self.voucher_type in ["Work Order", "Subcontracting Order"] and not self.from_voucher_type:
			return self.get_row_reserved_qty()

		from_voucher_detail_no = None
		if self.from_voucher_type in SOURCE_ROW_LIMITED_VOUCHER_TYPES:
			from_voucher_detail_no = self.from_voucher_detail_no

		return get_sre_reserved_qty_for_voucher_detail_no(
			self.item_code,
			self.voucher_type,
			self.voucher_no,
			self.voucher_detail_no,
			ignore_sre=self.name,
			warehouse=None if self.voucher_type == "Sales Order" else self.warehouse,
			from_voucher_detail_no=from_voucher_detail_no,
		)

	def get_row_reserved_qty(self) -> float:
		"""Returns the qty reserved for the row in any warehouse. Transferred stock stays counted in
		the entry it moved to, and consumed stock stays counted."""
		sre = frappe.qb.DocType("Stock Reservation Entry")
		reserved_qty = (
			frappe.qb.from_(sre)
			.select(Sum(sre.reserved_qty - sre.transferred_qty - sre.delivered_qty))
			.where(
				(sre.docstatus == 1)
				& (sre.name != self.name)
				& (sre.item_code == self.item_code)
				& (sre.voucher_type == self.voucher_type)
				& (sre.voucher_no == self.voucher_no)
				& (sre.voucher_detail_no == self.voucher_detail_no)
			)
		).run()

		return flt(reserved_qty[0][0])

	def consume_serial_batch_for_material_transfer(self, row_wise_serial_batch):
		for entry in self.sb_entries:
			entry.delivered_qty = 0

		for entry in self.sb_entries:
			for row in row_wise_serial_batch:
				data = row_wise_serial_batch[row]

				if entry.serial_no in data.serial_nos:
					entry.delivered_qty = flt(1)
					data.serial_nos.remove(entry.serial_no)

				elif not entry.serial_no and entry.batch_no in data.batch_nos:
					entry.delivered_qty = min(flt(entry.qty), data.batch_nos[entry.batch_no])
					data.batch_nos[entry.batch_no] -= entry.delivered_qty

			entry.db_update()

	@property
	def matched_serial_batch_qty(self):
		return sum(min(flt(entry.delivered_qty), flt(entry.qty)) for entry in self.sb_entries)


def clear_reserve_stock_if_disabled(doc: Document) -> None:
	"""Uncheck Reserve Stock on a voucher when stock reservation is disabled."""
	if not frappe.get_single_value("Stock Settings", "enable_stock_reservation"):
		doc.reserve_stock = 0


def validate_stock_reservation_settings(voucher: object) -> None:
	"""Raises an exception if `Stock Reservation` is not enabled or `Voucher Type` is not allowed."""

	if not frappe.get_single_value("Stock Settings", "enable_stock_reservation"):
		msg = _("Please enable {0} in the {1}.").format(
			frappe.bold(_("Stock Reservation")),
			frappe.bold(_("Stock Settings")),
		)
		frappe.throw(msg)

	# Voucher types allowed for stock reservation
	allowed_voucher_types = ["Sales Order"]

	if voucher.doctype not in allowed_voucher_types:
		msg = _("Stock Reservation can only be created against {0}.").format(", ".join(allowed_voucher_types))
		frappe.throw(msg)


def get_available_qty_to_reserve(
	item_code: str, warehouse: str, batch_no: str | None = None, ignore_sre=None
) -> float:
	"""Returns `Available Qty to Reserve (Actual Qty - Reserved Qty)` for Item, Warehouse and Batch combination."""

	from erpnext.stock.serial_batch_bundle.availability.batches import get_batch_qty_for_stock

	if batch_no:
		return get_batch_qty_for_stock(
			item_code=item_code,
			warehouse=warehouse,
			batch_no=batch_no,
			ignore_voucher_nos=[ignore_sre] if ignore_sre else None,
		)

	available_qty = _get_stock_balance(item_code, warehouse)

	if available_qty:
		sre = frappe.qb.DocType("Stock Reservation Entry")
		conditions = (
			(sre.docstatus == 1)
			& (sre.item_code == item_code)
			& (sre.warehouse == warehouse)
			& (sre.delivered_qty < sre.reserved_qty)
		)
		if ignore_sre:
			conditions &= sre.name != ignore_sre

		# Lock the rows being aggregated so a concurrent reservation can't change them mid-transaction.
		# MariaDB carries the lock on the aggregate query itself (its gap locks also serialize two
		# FIRST reservations, when no SRE rows exist yet); postgres has no gap locks, so gate on the
		# Inventory Level row (exists once there is stock), then lock the matching SREs in a plain SELECT.
		if frappe.db.db_type == "postgres":
			bin_table = frappe.qb.DocType("Inventory Level")
			(
				frappe.qb.from_(bin_table)
				.select(bin_table.name)
				.where((bin_table.item_code == item_code) & (bin_table.warehouse == warehouse))
				.for_update()
				.run()
			)
			frappe.qb.from_(sre).select(sre.name).where(conditions).orderby(sre.name).for_update().run()

		query = (
			frappe.qb.from_(sre)
			.select(Sum(sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty))
			.where(conditions)
		)
		if frappe.db.db_type != "postgres":
			query = query.for_update()

		reserved_qty = query.run()[0][0] or 0.0

		if reserved_qty:
			return available_qty - reserved_qty

	return available_qty


def get_available_serial_nos_to_reserve(
	item_code: str, warehouse: str, has_batch_no: bool = False, ignore_sre=None
) -> list[tuple]:
	"""Returns Available Serial Nos to Reserve (Available Serial Nos - Reserved Serial Nos)` for Item, Warehouse and Batch combination."""

	from erpnext.stock.serial_batch_bundle.availability.serial_nos import get_available_serial_nos

	available_serial_nos = get_available_serial_nos(
		frappe._dict(
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"has_batch_no": has_batch_no,
				"ignore_voucher_nos": [ignore_sre],
			}
		)
	)

	available_serial_nos_list = []
	if available_serial_nos:
		available_serial_nos_list = [tuple(d.values()) for d in available_serial_nos]

		sre = frappe.qb.DocType("Stock Reservation Entry")
		sb_entry = frappe.qb.DocType("Serial and Batch Entry")
		query = (
			frappe.qb.from_(sre)
			.left_join(sb_entry)
			.on(sre.name == sb_entry.parent)
			.select(sb_entry.serial_no, sre.warehouse)
			.where(
				(sre.docstatus == 1)
				& (sre.item_code == item_code)
				& (sre.warehouse == warehouse)
				& (sre.delivered_qty < sre.reserved_qty)
				& (sb_entry.delivered_qty < sb_entry.qty)
				& (sre.reservation_based_on == "Serial and Batch")
			)
		)

		if has_batch_no:
			query = query.select(sb_entry.batch_no)

		if ignore_sre:
			query = query.where(sre.name != ignore_sre)

		reserved_serial_nos = query.run()

		if reserved_serial_nos:
			return list(set(available_serial_nos_list) - set(reserved_serial_nos))

	return available_serial_nos_list


def get_sre_reserved_qty_for_item_and_warehouse(item_code: str, warehouse: str | None = None) -> float:
	"""Returns current `Reserved Qty` for Item and Warehouse combination."""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	query = (
		frappe.qb.from_(sre)
		.select(
			Sum(sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty).as_(
				"reserved_qty"
			)
		)
		.where((sre.docstatus == 1) & (sre.item_code == item_code) & (sre.delivered_qty < sre.reserved_qty))
		.groupby(sre.item_code, sre.warehouse)
	)

	if warehouse:
		query = query.where(sre.warehouse == warehouse)

	reserved_qty = query.run(as_list=True)

	return flt(reserved_qty[0][0]) if reserved_qty else 0.0


def get_sre_reserved_qty_for_items_and_warehouses(
	item_code_list: list, warehouse_list: list | None = None
) -> dict:
	"""Returns a dict like {("item_code", "warehouse"): "reserved_qty", ... }."""

	if not item_code_list:
		return {}

	sre = frappe.qb.DocType("Stock Reservation Entry")
	query = (
		frappe.qb.from_(sre)
		.select(
			sre.item_code,
			sre.warehouse,
			Sum(sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty).as_(
				"reserved_qty"
			),
		)
		.where(
			(sre.docstatus == 1)
			& sre.item_code.isin(item_code_list)
			& (sre.delivered_qty < sre.reserved_qty)
			& (sre.status.notin(["Closed", "Delivered"]))
		)
		.groupby(sre.item_code, sre.warehouse)
	)

	if warehouse_list:
		query = query.where(sre.warehouse.isin(warehouse_list))

	data = query.run(as_dict=True)

	return {(d["item_code"], d["warehouse"]): d["reserved_qty"] for d in data} if data else {}


def get_sre_reserved_qty_details_for_voucher(voucher_type: str, voucher_no: str) -> dict:
	"""Returns a dict like {"voucher_detail_no": "reserved_qty", ... }."""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	data = (
		frappe.qb.from_(sre)
		.select(
			sre.voucher_detail_no,
			(Sum(sre.reserved_qty) - Sum(sre.delivered_qty)).as_("reserved_qty"),
		)
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == voucher_type)
			& (sre.voucher_no == voucher_no)
			& (sre.delivered_qty < sre.reserved_qty)
		)
		.groupby(sre.voucher_detail_no)
	).run(as_list=True)

	return frappe._dict(data)


def get_undelivered_picked_qty_details(sales_order: str) -> dict:
	"""Returns the undelivered picked qty per Sales Order Item from submitted Pick Lists."""

	pick_list_item = frappe.qb.DocType("Pick List Item")
	data = (
		frappe.qb.from_(pick_list_item)
		.select(
			pick_list_item.sales_order_item,
			Sum(pick_list_item.picked_qty - pick_list_item.delivered_qty),
		)
		.where(
			(pick_list_item.docstatus == 1)
			& (pick_list_item.sales_order == sales_order)
			& (pick_list_item.picked_qty > pick_list_item.delivered_qty)
		)
		.groupby(pick_list_item.sales_order_item)
	).run(as_list=True)

	return frappe._dict(data)


def get_sre_reserved_warehouses_for_voucher(
	voucher_type: str, voucher_no: str, voucher_detail_no: str | None = None
) -> list:
	"""Returns a list of warehouses where the stock is reserved for the provided voucher."""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	query = (
		frappe.qb.from_(sre)
		.select(sre.warehouse)
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == voucher_type)
			& (sre.voucher_no == voucher_no)
			& (sre.delivered_qty < sre.reserved_qty)
		)
		# distinct warehouses, earliest reservation first (postgres can't ORDER BY a
		# non-selected column under SELECT DISTINCT, so group + Min instead)
		.groupby(sre.warehouse)
		.orderby(Min(sre.creation))
	)

	if voucher_detail_no:
		query = query.where(sre.voucher_detail_no == voucher_detail_no)

	warehouses = query.run(as_list=True)

	return [d[0] for d in warehouses] if warehouses else []


def get_sre_reserved_qty_for_voucher_detail_no(
	item_code: str,
	voucher_type: str,
	voucher_no: str,
	voucher_detail_no: str,
	ignore_sre=None,
	warehouse=None,
	from_voucher_detail_no=None,
) -> float:
	"""Returns `Reserved Qty` against the Voucher."""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	query = (
		frappe.qb.from_(sre)
		.select(
			(
				Sum(sre.reserved_qty)
				- Sum(sre.delivered_qty)
				- Sum(sre.transferred_qty)
				- Sum(sre.consumed_qty)
			),
		)
		.where(
			(sre.docstatus == 1)
			& (sre.item_code == item_code)
			& (sre.voucher_type == voucher_type)
			& (sre.voucher_no == voucher_no)
			& (sre.voucher_detail_no == voucher_detail_no)
			& (sre.delivered_qty < sre.reserved_qty)
		)
	)

	if ignore_sre:
		query = query.where(sre.name != ignore_sre)

	if warehouse:
		query = query.where(sre.warehouse == warehouse)

	if from_voucher_detail_no:
		query = query.where(sre.from_voucher_detail_no == from_voucher_detail_no)

	reserved_qty = query.run(as_list=True)

	return flt(reserved_qty[0][0])


def get_sre_held_qty_for_voucher_detail_nos(voucher_detail_nos: list[str]) -> dict[str, float]:
	"""Qty the reservations of each voucher row still hold in any warehouse; consumed stock stays counted."""
	sre = frappe.qb.DocType("Stock Reservation Entry")
	data = (
		frappe.qb.from_(sre)
		.select(sre.voucher_detail_no, Sum(sre.reserved_qty - sre.transferred_qty - sre.delivered_qty))
		.where((sre.docstatus == 1) & sre.voucher_detail_no.isin(voucher_detail_nos))
		.groupby(sre.voucher_detail_no)
	).run(as_list=True)

	return {voucher_detail_no: flt(qty) for voucher_detail_no, qty in data}


def get_sre_reserved_serial_nos_details(
	item_code: str, warehouse: str, serial_nos: list | None = None
) -> dict:
	"""Returns a dict of `Serial No` reserved in Stock Reservation Entry. The dict is like {serial_no: sre_name, ...}"""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	sb_entry = frappe.qb.DocType("Serial and Batch Entry")
	query = (
		frappe.qb.from_(sre)
		.inner_join(sb_entry)
		.on(sre.name == sb_entry.parent)
		.select(sb_entry.serial_no, sre.name)
		.where(
			(sre.docstatus == 1)
			& (sre.item_code == item_code)
			& (sre.warehouse == warehouse)
			& (sre.delivered_qty < sre.reserved_qty)
			& (sre.reservation_based_on == "Serial and Batch")
		)
		.orderby(sb_entry.creation)
	)

	if serial_nos:
		query = query.where(sb_entry.serial_no.isin(serial_nos))

	return frappe._dict(query.run())


def get_sre_reserved_batch_nos_details(item_code: str, warehouse: str, batch_nos: list | None = None) -> dict:
	"""Returns a dict of `Batch Qty` reserved in Stock Reservation Entry. The dict is like {batch_no: qty, ...}"""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	sb_entry = frappe.qb.DocType("Serial and Batch Entry")
	query = (
		frappe.qb.from_(sre)
		.inner_join(sb_entry)
		.on(sre.name == sb_entry.parent)
		.select(
			sb_entry.batch_no,
			Sum(sb_entry.qty - sb_entry.delivered_qty),
		)
		.where(
			(sre.docstatus == 1)
			& (sre.item_code == item_code)
			& (sre.warehouse == warehouse)
			& ((sre.reserved_qty - sre.delivered_qty) > 0)
			& (sre.delivered_qty < sre.reserved_qty)
			& (sre.reservation_based_on == "Serial and Batch")
		)
		.groupby(sb_entry.batch_no)
		# result is collapsed into a dict below, so ordering is irrelevant; dropping the (non-grouped)
		# ORDER BY creation keeps the GROUP BY valid on postgres.
	)

	if batch_nos:
		query = query.where(sb_entry.batch_no.isin(batch_nos))

	return frappe._dict(query.run())


def get_sre_details_for_voucher(voucher_type: str, voucher_no: str) -> list[dict]:
	"""Returns a list of SREs for the provided voucher."""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	return (
		frappe.qb.from_(sre)
		.select(
			sre.name,
			sre.item_code,
			sre.warehouse,
			sre.voucher_type,
			sre.voucher_no,
			sre.voucher_detail_no,
			(sre.reserved_qty - sre.delivered_qty).as_("reserved_qty"),
			sre.has_serial_no,
			sre.has_batch_no,
			sre.reservation_based_on,
		)
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == voucher_type)
			& (sre.voucher_no == voucher_no)
			& (sre.delivered_qty < sre.reserved_qty)
		)
		.orderby(sre.creation)
	).run(as_dict=True)


def get_serial_batch_entries_for_voucher(sre_names: list[str]) -> list[dict]:
	"""Returns a list of `Serial and Batch Entries` for the provided voucher."""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	sb_entry = frappe.qb.DocType("Serial and Batch Entry")

	return (
		frappe.qb.from_(sre)
		.inner_join(sb_entry)
		.on(sre.name == sb_entry.parent)
		.select(
			sb_entry.serial_no,
			sb_entry.batch_no,
			(sb_entry.qty - sb_entry.delivered_qty).as_("qty"),
		)
		.where((sre.docstatus == 1) & (sre.name.isin(sre_names)) & (sre.delivered_qty < sre.reserved_qty))
		.where(sb_entry.qty > sb_entry.delivered_qty)
		.orderby(sb_entry.creation)
	).run(as_dict=True)


def get_ssb_bundle_for_voucher(sre_list) -> object:
	"""Returns a new `Serial and Batch Bundle` against the provided SRE."""

	sb_entries = get_serial_batch_entries_for_voucher([sre.name for sre in sre_list])

	if sb_entries:
		bundle = frappe.new_doc("Serial and Batch Bundle")
		bundle.type_of_transaction = "Outward"
		bundle.voucher_type = "Delivery Note"
		bundle.posting_date = nowdate()
		bundle.posting_time = nowtime()

		for field in ("item_code", "warehouse", "has_serial_no", "has_batch_no"):
			setattr(bundle, field, sre_list[0][field])

		bundle.company = sre_list[0].get("company") or frappe.get_cached_value(
			"Stock Reservation Entry", sre_list[0]["name"], "company"
		)

		for sb_entry in merge_batch_entries(round_to_ledger_qty(sb_entries)):
			bundle.append("entries", sb_entry)

		if frappe.flags.in_test:
			bundle.flags.ignore_mandatory = True

		bundle.save()

		return bundle


def merge_batch_entries(sb_entries: list[dict]) -> list[dict]:
	"""One entry per batch, as a bundle holds a batch once; several reservations can hold the same batch."""
	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	merged = {}
	for entry in sb_entries:
		key = (entry.serial_no or None, entry.batch_no)
		if key in merged:
			merged[key].qty = flt(merged[key].qty + entry.qty, precision)
		else:
			merged[key] = entry

	return list(merged.values())


def round_to_ledger_qty(sb_entries: list[dict]) -> list[dict]:
	"""Round each entry as the stock ledger posts it, keeping the rounded total, and drop the ones left at zero.

	Each entry is the step between rounded running totals, so it stays within one unit of its reserved qty.
	"""
	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	running_qty = rounded_before = 0
	for entry in sb_entries:
		running_qty += flt(entry.qty)
		rounded_qty = flt(running_qty, precision)
		entry.qty = flt(rounded_qty - rounded_before, precision)
		rounded_before = rounded_qty

	return [entry for entry in sb_entries if entry.qty]


def get_qty_up_to_rounding(qty: float, full_qty: float) -> float:
	"""``full_qty`` when ``qty`` falls short of it by less than one unit of its precision."""
	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	# rounded to the stored decimals, so float noise does not make a full unit look smaller
	return full_qty if flt(full_qty - qty, 9) < 10**-precision else qty


def get_whole_sales_unit_qty(item, stock_qty: float, max_qty: float | None = None) -> float:
	conversion_factor = flt(item.get("conversion_factor")) or 1
	if conversion_factor == 1 or not frappe.get_cached_value("UOM", item.get("uom"), "must_be_whole_number"):
		return stock_qty

	if max_qty is not None:
		stock_qty = min(ceil(flt(flt(stock_qty) / conversion_factor, 6)) * conversion_factor, max_qty)

	return floor(flt(flt(stock_qty) / conversion_factor, 6)) * conversion_factor


def has_reserved_stock(voucher_type: str, voucher_no: str, voucher_detail_no: str | None = None) -> bool:
	"""Returns True if any Stock Reservation Entry of the given voucher still holds stock."""

	if _get_stock_reservation_entries_for_voucher(
		voucher_type, voucher_no, voucher_detail_no, fields=["name"], ignore_status=True
	):
		return True

	return False


class StockReservation:
	def __init__(self, doc, items=None, table_name=None, qty_field=None, warehouse_field=None):
		if isinstance(doc, str):
			doc = parse_json(doc)
			doc = frappe.get_doc("Work Order", doc.get("name"))

		self.doc = doc
		self.items = items
		self.initialize_fields()
		self.table_name = table_name or self.table_name
		self.qty_field = qty_field or self.qty_field
		self.warehouse_field = warehouse_field or self.warehouse_field

	def initialize_fields(self) -> None:
		self.table_name = "items"
		self.qty_field = "stock_qty"
		self.warehouse_field = "warehouse"
		self.warehouse = None

		if self.doc.doctype == "Work Order":
			self.table_name = "required_items"
			self.qty_field = "required_qty"
			self.warehouse_field = "source_warehouse"
			if self.doc.skip_transfer and self.doc.from_wip_warehouse:
				self.warehouse = self.doc.wip_warehouse
		elif self.doc.doctype == "Subcontracting Order":
			self.table_name = "supplied_items"
			self.qty_field = "required_qty"

	def cancel_stock_reservation_entries(self, names=None) -> None:
		"""Cancels Stock Reservation Entries for the Voucher."""

		if isinstance(names, str):
			names = parse_json(names)

		sre = frappe.qb.DocType("Stock Reservation Entry")
		query = (
			frappe.qb.from_(sre)
			.select(sre.name)
			.where(
				(sre.docstatus == 1)
				& (sre.voucher_type == self.doc.doctype)
				& (sre.voucher_no == self.doc.name)
			)
		)

		if names:
			query = query.where(sre.name.isin(names))
		elif self.warehouse:
			query = query.where(sre.warehouse == self.warehouse)

		sre_names = query.run(as_dict=True)

		if sre_names:
			for sre_name in sre_names:
				sre_doc = frappe.get_doc("Stock Reservation Entry", sre_name.name)
				sre_doc.flags.ignore_permissions = True
				sre_doc.cancel()

		if sre_names and names:
			frappe.msgprint(
				_("Stock has been unreserved for work order {0}.").format(frappe.bold(self.doc.name)),
				alert=True,
			)

	def make_stock_reservation_entries(self):
		items = self.items
		if not items:
			items = self.doc.get(self.table_name)

		child_doctype = frappe.scrub(self.doc.doctype + " Item")
		allow_partial_reservation = frappe.get_single_value("Stock Settings", "allow_partial_reservation")
		precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")

		is_sre_created = False
		# a bundle can be split over several entries, so each takes what the earlier ones left
		picked_qty = defaultdict(float)
		for item in items:
			sre = frappe.new_doc("Stock Reservation Entry")
			sre.flags.ignore_permissions = True
			if isinstance(item, dict):
				item = frappe._dict(item)

			item_code = item.get("item_code") or item.get("production_item")

			item_details = frappe.get_cached_value(
				"Item", item_code, ["has_serial_no", "has_batch_no", "stock_uom"], as_dict=True
			)

			warehouse = self.warehouse or item.get(self.warehouse_field) or item.get("warehouse")
			if self.doc.doctype == "Production Plan" and item.get("from_warehouse"):
				warehouse = item.get("from_warehouse")

			if (
				not warehouse
				and self.doc.doctype == "Work Order"
				and (not self.doc.skip_transfer or not self.doc.from_wip_warehouse)
			):
				frappe.throw(
					_("Source Warehouse is mandatory for the Item {0}.").format(frappe.bold(item.item_code))
				)

			qty = item.get(self.qty_field) or item.get("stock_qty")
			if not qty:
				continue

			self.available_qty_to_reserve = self.get_available_qty_to_reserve(item_code, warehouse)
			if not self.available_qty_to_reserve:
				self.throw_stock_not_exists_error(item.get("idx"), item_code, warehouse)

			self.qty_to_be_reserved = (
				qty
				if flt(self.available_qty_to_reserve, precision) >= flt(qty, precision)
				else self.available_qty_to_reserve
			)

			if not self.qty_to_be_reserved:
				continue

			if self.qty_to_be_reserved < qty and not allow_partial_reservation:
				frappe.msgprint(
					_("Enable Allow Partial Reservation in the Stock Settings to reserve partial stock."),
					title=_("Partial Stock Reservation"),
					indicator="yellow",
				)
				continue

			sre.item_code = item_code
			sre.warehouse = warehouse
			sre.has_serial_no = item_details.has_serial_no
			sre.has_batch_no = item_details.has_batch_no
			sre.voucher_type = item.get("voucher_type") or self.doc.doctype
			sre.voucher_no = item.get("voucher_no") or self.doc.name
			sre.voucher_detail_no = item.get(child_doctype) or item.name or item.get("voucher_detail_no")
			sre.available_qty = self.available_qty_to_reserve
			sre.voucher_qty = self.get_voucher_qty(item, sre.voucher_detail_no) or qty
			sre.reserved_qty = self.qty_to_be_reserved
			sre.company = self.doc.company
			sre.stock_uom = item_details.stock_uom
			sre.project = self.doc.project
			sre.from_voucher_no = item.get("from_voucher_no")
			sre.from_voucher_detail_no = item.get("from_voucher_detail_no")
			sre.from_voucher_type = item.get("from_voucher_type")
			sre.reservation_based_on = sre.reservation_based_on or "Qty"

			sre.save()

			if item.get("serial_and_batch_bundles"):
				sre.reservation_based_on = "Serial and Batch"
				self.set_serial_batch(sre, item.serial_and_batch_bundles, picked_qty)

			sre.submit()
			is_sre_created = True

		return is_sre_created

	def get_voucher_qty(self, item, voucher_detail_no):
		"""Returns the voucher row's full requirement, unless the limit is scoped to the source row."""
		if item.get("from_voucher_type") in SOURCE_ROW_LIMITED_VOUCHER_TYPES:
			return None

		rows = self.doc.get(self.table_name, {"name": voucher_detail_no})
		return rows[0].get(self.qty_field) if rows else None

	def set_serial_batch(self, sre, serial_batch_bundles, picked_qty):
		bundle_details = frappe.get_all(
			"Serial and Batch Entry",
			fields=["name", "serial_no", "batch_no", "qty"],
			filters={"parent": ("in", serial_batch_bundles)},
			order_by="creation",
		)

		qty_to_reserve = sre.reserved_qty
		for detail in bundle_details:
			qty = flt(
				min(abs(detail.qty) - picked_qty[detail.name], qty_to_reserve), sre.precision("reserved_qty")
			)
			if qty <= 0:
				continue

			picked_qty[detail.name] += qty
			qty_to_reserve -= qty
			sre.append(
				"sb_entries",
				{
					"serial_no": detail.serial_no,
					"batch_no": detail.batch_no,
					"qty": qty,
					"warehouse": sre.warehouse,
				},
			)

	def throw_stock_not_exists_error(self, idx, item_code, warehouse):
		if idx:
			msg = _("Row #{0}: Stock not available to reserve for the Item {1} in Warehouse {2}.").format(
				idx, frappe.bold(item_code), frappe.bold(warehouse)
			)
		else:
			msg = _("Stock not available to reserve for the Item {0} in Warehouse {1}.").format(
				frappe.bold(item_code), frappe.bold(warehouse)
			)

		frappe.msgprint(msg, title=_("Stock Reservation"), indicator="orange")

	def get_available_qty_to_reserve(self, item_code, warehouse, ignore_sre=None):
		available_qty = _get_stock_balance(item_code, warehouse)

		if available_qty:
			sre = frappe.qb.DocType("Stock Reservation Entry")
			query = (
				frappe.qb.from_(sre)
				.select(Sum(sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty))
				.where(
					(sre.docstatus == 1)
					& (sre.item_code == item_code)
					& (sre.warehouse == warehouse)
					& (sre.delivered_qty < sre.reserved_qty)
				)
			)

			if ignore_sre:
				query = query.where(sre.name != ignore_sre)

			reserved_qty = query.run()[0][0] or 0.0

			if reserved_qty:
				return available_qty - reserved_qty

		return available_qty

	def transfer_reservation_entries_to(
		self, docnames, from_doctype, to_doctype, against_fg_item=None, qty_change=None
	):
		if isinstance(docnames, str):
			docnames = [docnames]

		items_to_reserve = self.get_items_to_reserve(docnames, from_doctype, to_doctype)

		if qty_change:
			for key, value in qty_change.items():
				row = next((item for item in items_to_reserve if item.voucher_detail_no == key), None)
				if row:
					row.qty += value
					row.required_qty += value

		if not items_to_reserve:
			return

		reservation_entries = self.get_reserved_entries(from_doctype, docnames, against_fg_item)
		if not reservation_entries:
			return

		entries_to_reserve = frappe._dict()
		for row in reservation_entries:
			reserved_qty_field = "reserved_qty" if row.reservation_based_on == "Qty" else "sabb_qty"
			delivered_qty_field = (
				"delivered_qty" if row.reservation_based_on == "Qty" else "sabb_delivered_qty"
			)
			available_qty = row.get(reserved_qty_field) - row.get(delivered_qty_field)

			for entry in items_to_reserve:
				if not (
					row.item_code == entry.item_code and row.warehouse == entry.warehouse and entry.qty > 0
				):
					continue

				if available_qty <= 0:
					continue

				key = (row.item_code, row.warehouse, entry.voucher_detail_no, row.reservation_based_on)

				if key not in entries_to_reserve:
					entries_to_reserve.setdefault(
						key,
						frappe._dict(
							{
								"qty_to_reserve": 0.0,
								"item_code": row.item_code,
								"warehouse": row.warehouse,
								"voucher_type": entry.voucher_type or to_doctype,
								"voucher_no": entry.voucher_no,
								"voucher_detail_no": entry.voucher_detail_no,
								"voucher_qty": entry.get("required_qty"),
								"stock_uom": entry.stock_uom,
								"serial_nos": [],
								"sre_names": defaultdict(float),
								"batches": defaultdict(float),
								"against_row": row,
								"company": self.doc.company,
							}
						),
					)

				# transfer qty
				if available_qty > entry.qty:
					qty_to_reserve = entry.qty
				else:
					qty_to_reserve = available_qty

				available_qty -= qty_to_reserve
				entry.qty -= qty_to_reserve

				entries_to_reserve[key]["qty_to_reserve"] += qty_to_reserve
				if row.batch_no:
					entries_to_reserve[key]["batches"][row.batch_no] += qty_to_reserve

				if row.serial_no:
					entries_to_reserve[key]["serial_nos"].append(row.serial_no)

				if row.name:
					entries_to_reserve[key]["sre_names"][row.name] += qty_to_reserve

		for key in entries_to_reserve:
			data = entries_to_reserve[key]
			self.update_delivered_qty(data)
			self.make_stock_reservation_entry(data)

		extra_items = set((entry.item_code, entry.warehouse) for entry in items_to_reserve) - set(
			(row.item_code, row.warehouse) for row in reservation_entries
		)
		for entry in [
			entry for entry in items_to_reserve if (entry.item_code, entry.warehouse) in extra_items
		]:
			available_qty = get_available_qty_to_reserve(entry.item_code, entry.warehouse)
			if not available_qty:
				frappe.msgprint(
					_("No available quantity to reserve for item {0} in warehouse {1}").format(
						frappe.bold(entry.item_code), frappe.bold(entry.warehouse)
					),
					alert=True,
				)
				continue
			sre = frappe.new_doc("Stock Reservation Entry")
			sre.flags.ignore_permissions = True
			sre.company = self.doc.company
			sre.voucher_type = entry.voucher_type
			sre.voucher_no = entry.voucher_no
			sre.voucher_detail_no = entry.voucher_detail_no
			sre.available_qty = available_qty
			sre.voucher_qty = entry.required_qty
			sre.item_code = entry.item_code
			sre.warehouse = entry.warehouse
			sre.stock_uom = entry.stock_uom
			sre.reserved_qty = min(sre.available_qty, entry.qty)
			sre.has_serial_no = frappe.get_value("Item", sre.item_code, "has_serial_no")
			sre.has_batch_no = frappe.get_value("Item", sre.item_code, "has_batch_no")
			sre.insert()
			sre.submit()

	def update_delivered_qty(self, data):
		for name, qty in data.get("sre_names").items():
			sre = frappe.get_doc("Stock Reservation Entry", name, for_update=True)
			delivered_qty = flt(sre.delivered_qty + qty, sre.precision("delivered_qty"))
			sre.db_set(
				{
					"delivered_qty": delivered_qty,
					"status": "Closed" if delivered_qty >= sre.reserved_qty else "Reserved",
				}
			)
			sre.update_reserved_qty_in_voucher()

		if data.serial_nos or data.batches:
			move_serial_batch_delivered_qty(data.get("sre_names"), data)

	def make_stock_reservation_entry(self, row):
		fields = [
			"item_code",
			"warehouse",
			"voucher_type",
			"voucher_no",
			"voucher_detail_no",
			"company",
			"stock_uom",
		]

		sre = frappe.new_doc("Stock Reservation Entry")
		sre.flags.ignore_permissions = True
		for row_field in fields:
			sre.set(row_field, row.get(row_field))

		sre.available_qty = row.get("qty_to_reserve")
		sre.reserved_qty = row.get("qty_to_reserve")
		sre.voucher_qty = row.get("voucher_qty") or row.get("qty_to_reserve")

		against_row = row.get("against_row")
		sre.from_voucher_no = against_row.voucher_no
		sre.from_voucher_detail_no = against_row.voucher_detail_no
		sre.from_voucher_type = against_row.voucher_type
		sre.reservation_based_on = against_row.reservation_based_on
		sre.has_serial_no = against_row.has_serial_no
		sre.has_batch_no = against_row.has_batch_no

		if row.serial_nos:
			serial_batches = {}
			if row.batches:
				serial_batches = dict(
					frappe.get_all(
						"Serial No",
						filters={"name": ("in", row.serial_nos)},
						fields=["name", "batch_no"],
						as_list=True,
					)
				)

			for serial_no in row.serial_nos:
				sre.append(
					"sb_entries",
					{
						"serial_no": serial_no,
						"warehouse": row.warehouse,
						"batch_no": serial_batches.get(serial_no),
						"qty": 1,
					},
				)

		elif row.batches:
			for batch_no, qty in row.batches.items():
				sre.append(
					"sb_entries",
					{"batch_no": batch_no, "warehouse": row.warehouse, "qty": qty},
				)

		sre.save()
		sre.submit()

	def get_reserved_entries(self, doctype, docnames, against_fg_item=None):
		if isinstance(docnames, str):
			docnames = [docnames]

		sre = frappe.qb.DocType("Stock Reservation Entry")
		sabb_entry = frappe.qb.DocType("Serial and Batch Entry")

		query = (
			frappe.qb.from_(sre)
			.left_join(sabb_entry)
			.on(sre.name == sabb_entry.parent)
			.select(
				sre.name,
				sre.item_code,
				sre.warehouse,
				sre.voucher_type,
				sre.voucher_no,
				sre.voucher_detail_no,
				sre.reserved_qty,
				sre.delivered_qty,
				sre.transferred_qty,
				sre.consumed_qty,
				sre.has_serial_no,
				sre.has_batch_no,
				sre.reservation_based_on,
				sabb_entry.serial_no,
				sabb_entry.batch_no,
				sabb_entry.qty.as_("sabb_qty"),
				sabb_entry.delivered_qty.as_("sabb_delivered_qty"),
			)
			.where(
				(sre.docstatus == 1)
				& (sre.delivered_qty < sre.reserved_qty)
				& (sre.voucher_type == doctype)
				& (sre.voucher_no.isin(docnames))
			)
			.orderby(sre.creation)
			.orderby(sabb_entry.idx)
		)

		if self.items and (data := [item.from_voucher_detail_no for item in self.items]):
			query = query.where(sre.voucher_detail_no.isin(data))

		if against_fg_item:
			query = query.where(
				sre.voucher_detail_no.isin(
					frappe.get_all(
						"Subcontracting Inward Order Received Item",
						{"reference_name": against_fg_item, "docstatus": 1},
						pluck="name",
					)
				)
			)

		return query.run(as_dict=True)

	def get_items_to_reserve(self, docnames, from_doctype, to_doctype):
		field = frappe.scrub(from_doctype)
		item_code_fieldname, child_table_suffix = (
			("rm_item_code", " Supplied Item")
			if to_doctype == "Subcontracting Order"
			else ("item_code", " Item")
		)

		doctype = frappe.qb.DocType(to_doctype)
		child_doctype = frappe.qb.DocType(to_doctype + child_table_suffix)

		query = (
			frappe.qb.from_(doctype)
			.inner_join(child_doctype)
			.on(doctype.name == child_doctype.parent)
			.select(
				# grouped by the child PK (name), so child columns are valid on postgres via functional
				# dependency; the parent (doctype) columns aren't, so Max() them -- constant per child row.
				Max(doctype.name).as_("voucher_no"),
				child_doctype.name.as_("voucher_detail_no"),
				child_doctype[item_code_fieldname].as_("item_code"),
				Max(doctype.company).as_("company"),
				child_doctype.stock_uom,
			)
			.where((doctype.docstatus == 1) & (doctype[field].isin(docnames)))
			.groupby(child_doctype.name)
		)

		if to_doctype == "Work Order":
			query = query.select(
				child_doctype.source_warehouse,
				Max(doctype.wip_warehouse).as_("wip_warehouse"),
				Max(doctype.skip_transfer).as_("skip_transfer"),
				Max(doctype.from_wip_warehouse).as_("from_wip_warehouse"),
				child_doctype.required_qty,
				(child_doctype.required_qty - child_doctype.transferred_qty).as_("qty"),
				child_doctype.stock_reserved_qty,
			)

			query = query.where(
				(doctype.qty > doctype.material_transferred_for_manufacturing)
				& (doctype.status != "Completed")
			)
		elif to_doctype == "Subcontracting Order":
			query = query.select(
				child_doctype.stock_reserved_qty,
				child_doctype.required_qty,
				child_doctype.required_qty.as_("qty"),
				child_doctype.reserve_warehouse.as_("source_warehouse"),
			)

		if self.items and (data := [item.voucher_detail_no for item in self.items]):
			query = query.where(child_doctype.name.isin(data))

		data = query.run(as_dict=True)
		items = []

		for row in data:
			if row.qty > row.stock_reserved_qty:
				row.qty -= flt(row.stock_reserved_qty)
				row.warehouse = row.source_warehouse
				if row.skip_transfer and row.from_wip_warehouse:
					row.warehouse = row.wip_warehouse

				if to_doctype == "Work Order":
					row.voucher_type = "Work Order"

				items.append(row)

		return items


def create_stock_reservation_entries_for_so_items(
	sales_order: object,
	items_details: list[dict] | None = None,
	from_voucher_type: Literal["Pick List", "Purchase Receipt"] = None,
	notify=True,
):
	"""Creates Stock Reservation Entries for Sales Order Items."""

	from erpnext.selling.doctype.sales_order.services.reservation import get_unreserved_qty

	if not from_voucher_type and (
		sales_order.get("_action") == "submit"
		and sales_order.set_warehouse
		and cint(frappe.get_cached_value("Warehouse", sales_order.set_warehouse, "is_group"))
	):
		return frappe.msgprint(
			_("Stock cannot be reserved in the group warehouse {0}.").format(
				frappe.bold(sales_order.set_warehouse)
			)
		)

	validate_stock_reservation_settings(sales_order)

	allow_partial_reservation = frappe.get_single_value("Stock Settings", "allow_partial_reservation")

	items = []
	if items_details:
		for item in items_details:
			so_item = frappe.get_doc("Sales Order Item", item.get("sales_order_item"))
			if so_item.parent != sales_order.name:
				frappe.throw(
					_("Sales Order Item {0} does not belong to {1}").format(so_item.name, sales_order.name)
				)

			so_item.warehouse = item.get("warehouse")
			so_item.qty_to_reserve = (
				flt(item.get("qty_to_reserve"))
				if from_voucher_type in ["Pick List", "Purchase Receipt"]
				else (
					flt(item.get("qty_to_reserve"))
					* (flt(item.get("conversion_factor")) or flt(so_item.conversion_factor) or 1)
				)
			)
			so_item.from_voucher_no = item.get("from_voucher_no")
			so_item.from_voucher_detail_no = item.get("from_voucher_detail_no")
			so_item.serial_and_batch_bundle = item.get("serial_and_batch_bundle")

			items.append(so_item)

	sre_count = 0
	reserved_qty_details = get_sre_reserved_qty_details_for_voucher("Sales Order", sales_order.name)
	undelivered_picked_qty = (
		{} if from_voucher_type == "Pick List" else get_undelivered_picked_qty_details(sales_order.name)
	)

	for item in items if items_details else sales_order.get("items"):
		# Skip if `Reserved Stock` is not checked for the item.
		if not item.get("reserve_stock"):
			continue

		# Stock should be reserved from the Pick List while it has undelivered Picked Qty.
		if flt(undelivered_picked_qty.get(item.name), item.precision("picked_qty")) > 0:
			frappe.throw(
				_("Row #{0}: Item {1} has been picked, please reserve stock from the Pick List.").format(
					item.idx, frappe.bold(item.item_code)
				)
			)

		is_stock_item, has_serial_no, has_batch_no = frappe.get_cached_value(
			"Item", item.item_code, ["is_stock_item", "has_serial_no", "has_batch_no"]
		)

		# Skip if Non-Stock Item.
		if not is_stock_item:
			if not from_voucher_type:
				frappe.msgprint(
					_("Row #{0}: Stock cannot be reserved for a non-stock Item {1}").format(
						item.idx, frappe.bold(item.item_code)
					),
					title=_("Stock Reservation"),
					indicator="yellow",
				)

			item.db_set("reserve_stock", 0)
			continue

		# Skip if Group Warehouse.
		if frappe.get_cached_value("Warehouse", item.warehouse, "is_group"):
			frappe.msgprint(
				_("Row #{0}: Stock cannot be reserved in group warehouse {1}.").format(
					item.idx, frappe.bold(item.warehouse)
				),
				title=_("Stock Reservation"),
				indicator="yellow",
			)
			continue

		unreserved_qty = get_unreserved_qty(item, reserved_qty_details)

		# Stock is already reserved for the item, notify the user and skip the item.
		if unreserved_qty <= 0:
			if not from_voucher_type:
				frappe.msgprint(
					_("Row #{0}: Stock is already reserved for the Item {1}.").format(
						item.idx, frappe.bold(item.item_code)
					),
					title=_("Stock Reservation"),
					indicator="yellow",
				)

			continue

		available_qty_to_reserve = get_available_qty_to_reserve(item.item_code, item.warehouse)

		# No stock available to reserve, notify the user and skip the item.
		if available_qty_to_reserve <= 0:
			frappe.msgprint(
				_("Row #{0}: Stock not available to reserve for the Item {1} in Warehouse {2}.").format(
					item.idx, frappe.bold(item.item_code), frappe.bold(item.warehouse)
				),
				title=_("Stock Reservation"),
				indicator="orange",
			)
			continue

		# The quantity which can be reserved.
		qty_to_be_reserved = min(unreserved_qty, available_qty_to_reserve)

		if hasattr(item, "qty_to_reserve"):
			if item.qty_to_reserve <= 0:
				frappe.msgprint(
					_("Row #{0}: Quantity to reserve for the Item {1} should be greater than 0.").format(
						item.idx, frappe.bold(item.item_code)
					),
					title=_("Stock Reservation"),
					indicator="orange",
				)
				continue
			else:
				qty_to_be_reserved = min(qty_to_be_reserved, item.qty_to_reserve)

		qty_to_be_reserved = get_whole_sales_unit_qty(
			item,
			qty_to_be_reserved,
			min(unreserved_qty, available_qty_to_reserve)
			if from_voucher_type == "Purchase Receipt"
			else None,
		)
		if not qty_to_be_reserved:
			continue

		# Partial Reservation
		if flt(unreserved_qty - qty_to_be_reserved, item.precision("stock_qty")) > 0:
			if not from_voucher_type and (
				not item.get("qty_to_reserve") or qty_to_be_reserved < flt(item.get("qty_to_reserve"))
			):
				msg = _("Row #{0}: Only {1} available to reserve for the Item {2}").format(
					item.idx,
					frappe.bold(str(qty_to_be_reserved / item.conversion_factor) + " " + item.uom),
					frappe.bold(item.item_code),
				)
				frappe.msgprint(msg, title=_("Stock Reservation"), indicator="orange")

			# Skip the item if `Partial Reservation` is disabled in the Stock Settings.
			if not allow_partial_reservation:
				if qty_to_be_reserved == flt(item.get("qty_to_reserve")):
					msg = _(
						"Enable Allow Partial Reservation in the Stock Settings to reserve partial stock."
					)
					frappe.msgprint(msg, title=_("Partial Stock Reservation"), indicator="yellow")

				continue

		sre = frappe.new_doc("Stock Reservation Entry")

		sre.item_code = item.item_code
		sre.warehouse = item.warehouse
		sre.has_serial_no = has_serial_no
		sre.has_batch_no = has_batch_no
		sre.voucher_type = sales_order.doctype
		sre.voucher_no = sales_order.name
		sre.voucher_detail_no = item.name
		sre.available_qty = available_qty_to_reserve
		sre.voucher_qty = item.stock_qty
		sre.reserved_qty = qty_to_be_reserved
		sre.company = sales_order.company
		sre.stock_uom = item.stock_uom
		sre.project = sales_order.project

		if from_voucher_type:
			sre.from_voucher_type = from_voucher_type
			sre.from_voucher_no = item.from_voucher_no
			sre.from_voucher_detail_no = item.from_voucher_detail_no

		if item.get("serial_and_batch_bundle"):
			sre.reservation_based_on = "Serial and Batch"
			set_reserved_serial_batch_entries(
				sre, item.serial_and_batch_bundle, qty_to_be_reserved, has_serial_no, has_batch_no
			)

		sre.save()
		sre.submit()

		sre_count += 1

	if sre_count and notify:
		frappe.msgprint(_("Stock Reservation Entries Created"), alert=True, indicator="green")

	return sre_count


def set_reserved_serial_batch_entries(sre, bundle, qty_to_reserve, has_serial_no, has_batch_no):
	picked_qty = 0
	for entry in frappe.get_doc("Serial and Batch Bundle", bundle).entries:
		if picked_qty >= qty_to_reserve:
			break

		qty = 1 if has_serial_no else min(abs(entry.qty), qty_to_reserve - picked_qty)
		sre.append(
			"sb_entries",
			{
				"serial_no": entry.serial_no,
				"batch_no": entry.batch_no,
				"qty": qty,
				"warehouse": entry.warehouse,
			},
		)
		picked_qty += qty

	if picked_qty < qty_to_reserve:
		add_available_serial_batch_entries(sre, qty_to_reserve - picked_qty, has_serial_no, has_batch_no)


def add_available_serial_batch_entries(sre, qty_needed, has_serial_no, has_batch_no):
	if has_serial_no:
		add_available_serial_entries(sre, qty_needed, has_batch_no)
	else:
		add_available_batch_entries(sre, qty_needed)


def add_available_serial_entries(sre, qty_needed, has_batch_no):
	taken = {row.serial_no for row in sre.sb_entries}
	for serial in get_available_serial_nos_to_reserve(sre.item_code, sre.warehouse, has_batch_no):
		if qty_needed <= 0:
			return
		if serial[0] in taken:
			continue

		batch_no = serial[2] if has_batch_no and len(serial) > 2 else None
		sre.append(
			"sb_entries", {"serial_no": serial[0], "batch_no": batch_no, "qty": 1, "warehouse": sre.warehouse}
		)
		qty_needed -= 1


def add_available_batch_entries(sre, qty_needed):
	from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos

	taken = {}
	for row in sre.sb_entries:
		taken[row.batch_no] = taken.get(row.batch_no, 0) + flt(row.qty)

	for batch in get_auto_batch_nos(frappe._dict(item_code=sre.item_code, warehouse=sre.warehouse)):
		qty = min(flt(batch.qty) - taken.get(batch.batch_no, 0), qty_needed)
		if qty <= 0:
			continue

		if existing := next((row for row in sre.sb_entries if row.batch_no == batch.batch_no), None):
			existing.qty = flt(existing.qty) + qty
		else:
			sre.append("sb_entries", {"batch_no": batch.batch_no, "qty": qty, "warehouse": sre.warehouse})
		qty_needed -= qty
		if qty_needed <= 0:
			return


def cancel_stock_reservation_entries(
	voucher_type: str | None = None,
	voucher_no: str | None = None,
	voucher_detail_no: str | None = None,
	from_voucher_type: Literal["Pick List", "Purchase Receipt", "Purchase Invoice"] = None,
	from_voucher_no: str | None = None,
	from_voucher_detail_no: str | None = None,
	sre_list: list | None = None,
	notify: bool = True,
) -> None:
	"""Cancel Stock Reservation Entries."""

	if not sre_list:
		sre_list = {}

		if voucher_type and voucher_no:
			sre_list = _get_stock_reservation_entries_for_voucher(
				voucher_type, voucher_no, voucher_detail_no, fields=["name"]
			)
		elif from_voucher_type and from_voucher_no:
			sre = frappe.qb.DocType("Stock Reservation Entry")
			query = (
				frappe.qb.from_(sre)
				.select(sre.name)
				.where(
					(sre.docstatus == 1)
					& (sre.from_voucher_type == from_voucher_type)
					& (sre.from_voucher_no == from_voucher_no)
					& (sre.delivered_qty < sre.reserved_qty)
				)
				.orderby(sre.creation)
			)

			if from_voucher_detail_no:
				query = query.where(sre.from_voucher_detail_no == from_voucher_detail_no)

			sre_list = query.run(as_dict=True)

		sre_list = [d.name for d in sre_list]

	if sre_list:
		for sre in sre_list:
			frappe.get_doc("Stock Reservation Entry", sre).cancel()

		if notify:
			msg = _("Stock Reservation Entries Cancelled")
			frappe.msgprint(msg, alert=True, indicator="red")


@frappe.whitelist()
def get_stock_reservation_entries_for_voucher(
	voucher_type: str,
	voucher_no: str,
	voucher_detail_no: str | None = None,
	fields: list[str] | None = None,
	ignore_status: bool = False,
) -> list[dict]:
	"""Returns list of Stock Reservation Entries against a Voucher."""

	return _get_stock_reservation_entries_for_voucher(
		voucher_type, voucher_no, voucher_detail_no, fields, ignore_status, ignore_permissions=False
	)


def _get_stock_reservation_entries_for_voucher(
	voucher_type: str,
	voucher_no: str,
	voucher_detail_no: str | None = None,
	fields: list[str] | None = None,
	ignore_status: bool = False,
	ignore_permissions: bool = True,
) -> list[dict]:
	"""Returns list of Stock Reservation Entries against a Voucher."""

	if not fields or not isinstance(fields, list):
		fields = [
			"name",
			"item_code",
			"warehouse",
			"voucher_detail_no",
			"reserved_qty",
			"delivered_qty",
			"transferred_qty",
			"consumed_qty",
			"stock_uom",
		]

	sre = frappe.qb.DocType("Stock Reservation Entry")
	query = (
		frappe.get_query(sre, fields=fields, ignore_permissions=ignore_permissions)
		.where((sre.docstatus == 1) & (sre.voucher_type == voucher_type) & (sre.voucher_no == voucher_no))
		.orderby(sre.creation)
	)

	if voucher_detail_no:
		query = query.where(sre.voucher_detail_no == voucher_detail_no)

	if ignore_status:
		query = query.where(sre.delivered_qty + sre.transferred_qty + sre.consumed_qty < sre.reserved_qty)

	return query.run(as_dict=True)


def get_serial_batch_open_qty(sre_names: list[str]) -> dict[str, float]:
	"""Undelivered serial and batch qty of each reservation that has serial and batch entries, read under a lock."""
	if not sre_names:
		return {}

	sb_entry = frappe.qb.DocType("Serial and Batch Entry")
	open_qty = defaultdict(float)
	for parent, qty in (
		frappe.qb.from_(sb_entry)
		.select(sb_entry.parent, sb_entry.qty - sb_entry.delivered_qty)
		.where((sb_entry.parenttype == "Stock Reservation Entry") & sb_entry.parent.isin(sre_names))
		.for_update()
	).run():
		open_qty[parent] += flt(qty)

	return open_qty


def set_delivered_qty(sre: frappe._dict, delivered_qty: float) -> None:
	sre.delivered_qty = delivered_qty
	frappe.db.set_value(
		"Stock Reservation Entry", sre.name, {"delivered_qty": delivered_qty, "status": get_status(sre)}
	)


def get_status(sre) -> str:
	"""Status of a reservation from its docstatus and quantities."""
	if sre.docstatus == 2:
		return "Cancelled"
	if sre.docstatus != 1:
		return "Draft"
	precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
	if sre.transferred_qty:
		# a supplier warehouse reservation is both consumed and returned
		used_qty = flt(flt(sre.transferred_qty) + flt(sre.consumed_qty), precision)
		return "Partially Used" if used_qty < flt(sre.reserved_qty, precision) else "Closed"
	if flt(sre.delivered_qty) + flt(sre.consumed_qty) >= flt(sre.reserved_qty):
		return "Delivered"
	precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
	# float residue of serial / batch qty arithmetic is not a delivery
	if flt(sre.delivered_qty, precision):
		return "Partially Delivered"
	if sre.consumed_qty:
		return "Partially Used"
	if flt(sre.reserved_qty, precision) >= flt(sre.voucher_qty, precision):
		return "Reserved"
	return "Partially Reserved"


def move_serial_batch_delivered_qty(
	limits: dict[str, float], serial_batch: frappe._dict, release: bool = False
) -> None:
	"""Mark serial and batch qty delivered on these reservations once, oldest first, or give it back newest first.

	`limits` holds the most each reservation may take or give back.
	"""
	if not limits:
		return

	entries = get_open_serial_batch_entries(list(limits), release)
	moved_qty = allocate_serial_batch_qty(entries, limits, serial_batch)
	add_serial_batch_delivered_qty({name: -qty if release else qty for name, qty in moved_qty.items()})


def get_open_serial_batch_entries(sre_names: list[str], release: bool) -> list[dict]:
	"""Rows of these reservations with qty still to deliver, oldest reservation first, or to give back, newest first, locked until the transaction ends."""
	sre = frappe.qb.DocType("Stock Reservation Entry")
	sb_entry = frappe.qb.DocType("Serial and Batch Entry")
	open_qty = sb_entry.delivered_qty if release else sb_entry.qty - sb_entry.delivered_qty
	return (
		frappe.qb.from_(sb_entry)
		.inner_join(sre)
		.on(sre.name == sb_entry.parent)
		.select(
			sb_entry.name,
			sb_entry.parent,
			sb_entry.serial_no,
			sb_entry.batch_no,
			open_qty.as_("open_qty"),
		)
		.where(
			(sb_entry.parenttype == "Stock Reservation Entry")
			& sb_entry.parent.isin(sre_names)
			& (open_qty > 0)
		)
		.orderby(sre.creation, order=Order.desc if release else Order.asc)
		.orderby(sb_entry.idx)
		.for_update()
	).run(as_dict=True)


def allocate_serial_batch_qty(
	entries: list[dict], limits: dict[str, float], serial_batch: frappe._dict
) -> dict[str, float]:
	"""Qty to move on each row, within its open qty, the serial and batch qty to move and its reservation's limit."""
	limits = defaultdict(float, limits)
	serial_nos = set(serial_batch.get("serial_nos") or [])
	batches = defaultdict(float, serial_batch.get("batches") or {})
	moved_qty = {}
	for entry in entries:
		qty = 0
		if entry.serial_no and entry.serial_no in serial_nos and limits[entry.parent] >= entry.open_qty:
			qty = entry.open_qty
			serial_nos.remove(entry.serial_no)
		elif not entry.serial_no and entry.batch_no:
			qty = min(entry.open_qty, batches[entry.batch_no], limits[entry.parent])
			batches[entry.batch_no] -= qty

		limits[entry.parent] -= qty
		if qty > 0:
			moved_qty[entry.name] = qty

	return moved_qty


def add_serial_batch_delivered_qty(deltas: dict[str, float]) -> None:
	"""Add each delta to its row's delivered qty, one statement per distinct delta."""
	rows_by_delta = defaultdict(list)
	for name, delta in deltas.items():
		rows_by_delta[delta].append(name)

	sb_entry = frappe.qb.DocType("Serial and Batch Entry")
	for delta, names in rows_by_delta.items():
		frappe.qb.update(sb_entry).set(sb_entry.delivered_qty, sb_entry.delivered_qty + delta).where(
			sb_entry.name.isin(names)
		).run()


def get_reserved_materials(voucher_no):
	doctype = frappe.qb.DocType("Stock Reservation Entry")
	serial_batch_doc = frappe.qb.DocType("Serial and Batch Entry")
	serial_no = frappe.qb.DocType("Serial No")

	query = (
		frappe.qb.from_(doctype)
		.inner_join(serial_batch_doc)
		.on(doctype.name == serial_batch_doc.parent)
		.left_join(serial_no)
		.on((serial_no.name == serial_batch_doc.serial_no) & (serial_no.item_code == doctype.item_code))
		.select(
			serial_batch_doc.serial_no,
			serial_no.serial_no.as_("serial_number"),
			serial_batch_doc.batch_no,
			(serial_batch_doc.qty - serial_batch_doc.delivered_qty).as_("qty"),
			doctype.item_code,
			doctype.warehouse,
			doctype.name,
			doctype.transferred_qty,
			doctype.consumed_qty,
		)
		.where(
			(doctype.docstatus == 1)
			& (doctype.voucher_no == voucher_no)
			& (serial_batch_doc.delivered_qty < serial_batch_doc.qty)
		)
		.orderby(serial_batch_doc.idx)
	)

	return query.run(as_dict=True)
