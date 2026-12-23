# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import get_link_to_form

from erpnext.stock.services.quality_events import (
	BUYING,
	DOCUMENT_DIRECTIONS,
	QUALITY_CONTROL_RELEASE,
	SELLING,
	SINGLE_ROW_TRANSFER_PURPOSES,
	TRANSFER_TYPE_DOCUMENTS,
	allowed_directions,
	default_action,
)

FILTER_FIELDS = ("warehouse", "supplier", "customer", "transfer_type")


class ItemQualityTrigger(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		action: DF.Literal["", "Quarantine", "Block", "Warn"]
		condition: DF.Code | None
		customer: DF.Link | None
		direction: DF.Literal["", "Inbound", "Outbound"]
		document_type: DF.Literal[
			"",
			"Purchase Receipt",
			"Purchase Invoice",
			"Subcontracting Receipt",
			"Goods Inward Note",
			"Delivery Note",
			"Sales Invoice",
			"Stock Entry",
		]
		inspection_basis: DF.Literal["Sample", "Each Quantity"]
		inspection_template: DF.Link | None
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		sample_size: DF.Float
		sample_size_is_percentage: DF.Check
		stock_entry_type: DF.Link | None
		supplier: DF.Link | None
		transfer_type: DF.Literal["", "External", "Internal Transfer"]
		warehouse: DF.Link | None
	# end: auto-generated types

	def row_errors(self):
		"""Fill the values the row implies and return what is wrong with it."""
		if not self.document_type:
			return [self.error(_("Select a Document."))]
		if self.document_type not in (*DOCUMENT_DIRECTIONS, "Stock Entry"):
			return [self.error(_("{0} cannot trigger an inspection.").format(self.document_type))]

		self.clear_fields_the_document_ignores()
		if self.stock_entry_purpose() == QUALITY_CONTROL_RELEASE:
			return [
				self.error(
					_("A Quality Control Release cannot trigger an inspection — it is the outcome of one.")
				)
			]

		errors = self.direction_errors()
		if not self.action:
			self.action = default_action(self.direction)
		errors.extend(self.action_errors())
		errors.extend(self.filter_errors())
		errors.extend(self.condition_errors())
		return errors

	def clear_fields_the_document_ignores(self):
		if self.document_type != "Stock Entry":
			self.stock_entry_type = None
		if self.document_type not in TRANSFER_TYPE_DOCUMENTS:
			self.transfer_type = None

	def stock_entry_purpose(self):
		if not self.stock_entry_type:
			return None
		return frappe.get_cached_value("Stock Entry Type", self.stock_entry_type, "purpose")

	def direction_errors(self):
		allowed = allowed_directions(self.document_type, self.stock_entry_type)
		event = self.event_label()
		if len(allowed) == 1:
			(only,) = tuple(allowed)
			wrong = self.direction and self.direction != only
			# auto-set so the user need not pick the only valid direction
			self.direction = only
			return [self.error(_("{0} can only be {1}.").format(event, only))] if wrong else []
		if not self.direction:
			return [self.error(_("Select a Direction (Inbound or Outbound) for {0}.").format(event))]
		if self.direction not in allowed:
			return [self.error(_("{0} cannot be {1}.").format(event, self.direction))]
		return []

	def action_errors(self):
		errors = []
		if self.action == "Quarantine" and self.direction == "Outbound":
			errors.append(
				self.error(
					_(
						"Quarantine applies only to Inbound movements — outbound stock cannot be "
						"quarantined. Use Block or Warn instead."
					)
				)
			)
		if self.document_type == "Goods Inward Note" and self.action == "Quarantine":
			errors.append(
				self.error(
					_(
						"A Goods Inward Note holds goods in custody, not stock — there is nothing to "
						"quarantine. Use Block or Warn, or trigger on the receipt instead."
					)
				)
			)
		return errors

	def filter_errors(self):
		from erpnext.stock.services.quality_warehouse import is_quality_warehouse, is_rejected_warehouse

		errors = []
		if self.warehouse and (is_quality_warehouse(self.warehouse) or is_rejected_warehouse(self.warehouse)):
			errors.append(
				self.error(
					_(
						"Warehouse {0} cannot be a Quality or Rejected warehouse. Select the store: "
						"quarantined stock moves from it into its Quality Control Warehouse."
					).format(get_link_to_form("Warehouse", self.warehouse))
				)
			)
		if self.supplier and self.document_type not in BUYING:
			errors.append(
				self.error(
					_(
						"Supplier applies only to a buying document: Purchase Receipt, Purchase Invoice, "
						"Subcontracting Receipt or Goods Inward Note. Clear the Supplier."
					)
				)
			)
		if self.customer and self.document_type not in SELLING:
			errors.append(
				self.error(
					_(
						"Customer applies only to a selling document: Delivery Note or Sales Invoice. "
						"Clear the Customer."
					)
				)
			)
		return errors

	def condition_errors(self):
		if not self.condition:
			return []
		try:
			frappe.safe_eval(self.condition, None, {"doc": frappe._dict(), "row": frappe._dict()})
		except SyntaxError as exception:
			return [
				self.error(
					_("Condition is not valid Python: {0}").format(
						frappe.bold(exception.msg or str(exception))
					)
				)
			]
		except NameError as exception:
			return [
				self.error(
					_("Condition uses a name that is not available: {0}").format(frappe.bold(str(exception)))
				)
			]
		except Exception:
			# the dummy context cannot satisfy the expression; only its syntax matters here
			pass
		return []

	def overlaps(self, other):
		"""Whether both rows can decide the same movement, so the first would silently win."""
		if self.condition or other.condition:
			return False
		return self.same_event(other) and self.same_filters(other)

	def same_event(self, other):
		# a blank Stock Entry Type matches every type, so it overlaps any other type
		return (
			self.document_type == other.document_type
			and _wildcard_equal(self.stock_entry_type, other.stock_entry_type)
			and (self.direction or "") == (other.direction or "")
		)

	def same_filters(self, other):
		# a blank filter matches every value, so it overlaps any other value
		return all(_wildcard_equal(self.get(field), other.get(field)) for field in FILTER_FIELDS)

	def blocks_same_row_as(self, other):
		"""Whether this inbound Block and an outbound Block fall on one Stock Entry row."""
		if self.document_type != "Stock Entry" or other.document_type != "Stock Entry":
			return False
		if (self.direction, self.action, other.direction, other.action) != (
			"Inbound",
			"Block",
			"Outbound",
			"Block",
		):
			return False
		if not _wildcard_equal(self.stock_entry_type, other.stock_entry_type):
			return False
		stock_entry_type = self.stock_entry_type or other.stock_entry_type
		if not stock_entry_type:
			return True
		info = frappe.get_cached_value(
			"Stock Entry Type", stock_entry_type, ["purpose", "add_to_transit"], as_dict=True
		)
		return bool(info and info.purpose in SINGLE_ROW_TRANSFER_PURPOSES and not info.add_to_transit)

	def describe(self):
		"""The rule in words, kept on the inspections and lots it asks for."""
		parts = [self.event_label(), _(self.direction or ""), _(self.action or "")]
		for label, value in (
			(_("Warehouse"), self.warehouse),
			(_("Supplier"), self.supplier),
			(_("Customer"), self.customer),
			(_("Transfer Type"), self.transfer_type and _(self.transfer_type)),
			(_("Condition"), self.condition),
		):
			if value:
				parts.append(f"{label}: {value}")
		return " · ".join(part for part in parts if part)

	def event_label(self):
		document = _(self.document_type)
		return f"{document} ({self.stock_entry_type})" if self.stock_entry_type else document

	def error(self, message):
		return _("Quality Triggers row #{0}: {1}").format(self.idx, message)


def _wildcard_equal(first, second):
	return not first or not second or first == second
