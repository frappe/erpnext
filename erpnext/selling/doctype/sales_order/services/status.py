# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Status computation and progress tracking for Sales Order."""

import frappe
from frappe import _
from frappe.desk.notifications import clear_doctype_notifications
from frappe.query_builder.functions import Sum
from frappe.utils import cint, cstr, flt

from erpnext.controllers.item_close import validate_parent_reopen
from erpnext.manufacturing.doctype.blanket_order.blanket_order import validate_reopen_against_blanket_order
from erpnext.selling.doctype.sales_order.services.subcontracting import SubcontractingService


class StatusService:
	def __init__(self, doc):
		self.doc = doc

	def set_default_statuses(self) -> None:
		doc = self.doc
		if not doc.billing_status:
			doc.billing_status = "Not Billed"
		if not doc.delivery_status:
			doc.delivery_status = "Not Delivered"
		if not doc.advance_payment_status:
			doc.advance_payment_status = "Not Requested"

	def update_status(self, status: str) -> None:
		doc = self.doc
		self.check_modified_date()

		if status == "Closed":
			self._validate_no_reserved_stock()

		if status != "Closed" and doc.status == "Closed":
			validate_parent_reopen(doc)
			validate_reopen_against_blanket_order(doc)

		doc.set_status(update=True, status=status)
		# Upon Sales Order Re-open, check for credit limit.
		# Limit should be checked after the 'Hold/Closed' status is reset.
		if status == "Draft" and doc.docstatus == 1:
			doc.check_credit_limit()
		doc.update_reserved_qty()
		# hold and reopen leave the inward orders as they are: a user may have closed them on purpose
		if status == "Closed":
			SubcontractingService(doc).close_inward_orders()
		doc.notify_update()
		clear_doctype_notifications(doc)
		doc.update_blanket_order()

	def _validate_no_reserved_stock(self) -> None:
		"""Closing must not strand reserved stock; the user unreserves it deliberately (like row close)."""
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import has_reserved_stock

		if has_reserved_stock(self.doc.doctype, self.doc.name):
			frappe.throw(
				_("Sales Order {0} has reserved stock. Unreserve it before closing.").format(
					frappe.bold(self.doc.name)
				)
			)

	def recalculate_after_item_close(self) -> None:
		"""Refresh progress after row flags changed.

		Billing runs last because it reloads the parent and writes the final
		status from both percentages.
		"""
		doc = self.doc
		doc.update_reserved_qty()
		self.update_picking_status()
		self.update_delivery_percentage()
		self.update_billing_percentage()

	def update_delivery_percentage(self, update_modified: bool = True) -> None:
		self.doc._update_percent_field(
			{
				"target_dt": "Sales Order Item",
				"target_parent_dt": "Sales Order",
				"target_parent_field": "per_delivered",
				"target_ref_field": "qty",
				"target_field": "delivered_qty",
				"exclude_field": "skip_delivery",
				"status_field": "delivery_status",
				"keyword": "Delivered",
				"name": self.doc.name,
			},
			update_modified,
		)

	def update_billing_percentage(self, update_modified: bool = True) -> None:
		self.doc._update_percent_field(
			{
				"target_dt": "Sales Order Item",
				"target_parent_dt": "Sales Order",
				"target_parent_field": "per_billed",
				"target_ref_field": "amount",
				"target_field": "billed_amt",
				"status_field": "billing_status",
				"keyword": "Billed",
				"name": self.doc.name,
			},
			update_modified,
		)

	def check_modified_date(self) -> None:
		doc = self.doc
		mod_db = frappe.db.get_value("Sales Order", doc.name, "modified")
		if mod_db and cstr(mod_db) != cstr(doc.modified):
			frappe.throw(_("{0} {1} has been modified. Please refresh.").format(doc.doctype, doc.name))

	def update_delivery_status(self) -> None:
		"""Update delivery status from Purchase Order for drop shipping"""
		doc = self.doc
		tot_qty, delivered_qty = 0.0, 0.0

		deliverable_items = [item for item in doc.items if not item.skip_delivery]
		drop_ship_items = [item for item in deliverable_items if item.delivered_by_supplier]
		received_stock_qty = self.get_drop_ship_received_stock_qty(drop_ship_items)
		for item in drop_ship_items:
			drop_ship_delivered_qty = flt(
				flt(received_stock_qty.get(item.name)) / flt(item.conversion_factor or 1),
				item.precision("delivered_qty"),
			)
			item.db_set("delivered_qty", drop_ship_delivered_qty, update_modified=False)

		# Refresh closed rows too, but exclude them from progress while open rows remain.
		for item in [item for item in deliverable_items if not item.closed] or deliverable_items:
			delivered_qty += min(item.delivered_qty, item.qty)
			tot_qty += item.qty

		if tot_qty != 0:
			doc.db_set("per_delivered", flt(delivered_qty / tot_qty) * 100, update_modified=False)

	def get_drop_ship_received_stock_qty(self, items) -> dict:
		"""Stock qty received against the drop-ship Purchase Orders of `items`, keyed by Sales Order Item."""
		if not items:
			return {}

		po_item = frappe.qb.DocType("Purchase Order Item")
		return dict(
			frappe.qb.from_(po_item)
			.select(po_item.sales_order_item, Sum(po_item.received_qty * po_item.conversion_factor))
			.where((po_item.sales_order_item.isin([item.name for item in items])) & (po_item.docstatus == 1))
			.groupby(po_item.sales_order_item)
			.run()
		)

	def update_picking_status(self) -> None:
		doc = self.doc
		total_picked_qty = 0.0
		total_qty = 0.0
		per_picked = 0.0

		for so_item in [item for item in doc.items if not item.closed] or doc.items:
			if cint(
				frappe.get_cached_value("Item", so_item.item_code, "is_stock_item")
			) or doc.has_product_bundle(so_item.item_code):
				total_picked_qty += flt(so_item.picked_qty)
				total_qty += flt(so_item.stock_qty)

		if total_picked_qty and total_qty:
			per_picked = total_picked_qty / total_qty * 100

			pick_percentage = frappe.get_single_value("Stock Settings", "over_picking_allowance")
			if pick_percentage:
				total_qty += flt(total_qty) * (pick_percentage / 100)

			if total_picked_qty > total_qty:
				frappe.throw(
					_(
						"Total Picked Quantity {0} is more than ordered qty {1}. You can set the Over Picking Allowance in Stock Settings."
					).format(total_picked_qty, total_qty)
				)

		doc.db_set("per_picked", flt(per_picked), update_modified=False)

	def set_indicator(self) -> None:
		"""Set indicator for portal"""
		doc = self.doc
		doc.indicator_color = {
			"Draft": "red",
			"On Hold": "orange",
			"To Deliver and Bill": "orange",
			"To Bill": "orange",
			"To Deliver": "orange",
			"Completed": "green",
			"Cancelled": "red",
		}.get(doc.status, "blue")

		doc.indicator_title = _(doc.status)
