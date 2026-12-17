# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Status transitions and receiving progress for Purchase Order."""

import frappe
from frappe import _
from frappe.desk.notifications import clear_doctype_notifications
from frappe.utils import cstr, flt

from erpnext.buying.doctype.purchase_order.services.subcontracting import SubcontractingService
from erpnext.controllers.item_close import validate_parent_reopen
from erpnext.manufacturing.doctype.blanket_order.blanket_order import validate_reopen_against_blanket_order
from erpnext.manufacturing.doctype.job_card.mapper import validate_reopen_of_purchase_order_rows
from erpnext.stock.doctype.purchase_receipt.services.billing_status import (
	get_invoiced_qty_against_po_items,
	get_qty_based_percent_billed,
)


class StatusService:
	def __init__(self, doc):
		self.doc = doc

	def update_status(self, status: str) -> None:
		doc = self.doc
		self.check_modified_date()

		was_closed = doc.status == "Closed"
		if status != "Closed" and was_closed:
			validate_parent_reopen(doc)
			validate_reopen_against_blanket_order(doc)
			if doc.is_subcontracted:
				validate_reopen_of_purchase_order_rows([d for d in doc.items if not d.closed])

		doc.set_status(update=True, status=status)
		doc.update_requested_qty()
		doc.update_ordered_qty()
		# reopening leaves the Subcontracting Orders closed: a user may have closed them on purpose
		if status == "Closed":
			SubcontractingService(doc).close_subcontracting_orders()
		doc.update_blanket_order()
		doc.notify_update()
		clear_doctype_notifications(doc)

	def recalculate_after_item_close(self) -> None:
		"""Refresh progress after row flags changed.

		`update_billing_percentage` runs last because it reloads the parent and
		writes the final status from both percentages.
		"""
		doc = self.doc
		self.update_receiving_percentage()
		doc.update_ordered_qty()
		doc.update_billing_percentage()

	def check_modified_date(self) -> None:
		doc = self.doc
		modified_in_db = frappe.db.get_value("Purchase Order", doc.name, "modified")

		if modified_in_db and cstr(modified_in_db) != cstr(doc.modified):
			frappe.msgprint(
				_("{0} {1} has been modified. Please refresh.").format(doc.doctype, doc.name),
				raise_exception=True,
			)

	def update_receiving_percentage(self) -> None:
		doc = self.doc
		total_qty, received_qty = 0.0, 0.0
		for item in [item for item in doc.items if not item.closed] or doc.items:
			received_qty += min(item.received_qty, item.qty)
			total_qty += item.qty

		per_received = flt(received_qty / total_qty) * 100 if total_qty else 0
		doc.db_set("per_received", per_received, update_modified=False)

	def get_percent_billed_by_qty(self) -> float:
		items = [item for item in self.doc.items if not item.closed] or self.doc.items
		billable_qty = {item.name: flt(item.qty) for item in items}
		invoiced_qty = get_invoiced_qty_against_po_items(list(billable_qty))
		return get_qty_based_percent_billed(items, billable_qty, invoiced_qty)
