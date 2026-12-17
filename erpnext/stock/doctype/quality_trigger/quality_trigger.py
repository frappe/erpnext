# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import get_link_to_form

from erpnext.stock.services.quality_events import (
	BUYING,
	QUALITY_CONTROL_RELEASE,
	SELLING,
	SINGLE_ROW_TRANSFER_PURPOSES,
	allowed_directions,
	default_action,
)
from erpnext.stock.services.quality_scope import validate_apply_on


class QualityTrigger(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.quality_trigger_customer.quality_trigger_customer import (
			QualityTriggerCustomer,
		)
		from erpnext.stock.doctype.quality_trigger_event.quality_trigger_event import QualityTriggerEvent
		from erpnext.stock.doctype.quality_trigger_supplier.quality_trigger_supplier import (
			QualityTriggerSupplier,
		)
		from erpnext.stock.doctype.quality_trigger_warehouse.quality_trigger_warehouse import (
			QualityTriggerWarehouse,
		)

		apply_on: DF.Literal["Item", "Item Group"]
		condition: DF.Code | None
		customers: DF.Table[QualityTriggerCustomer]
		enabled: DF.Check
		events: DF.Table[QualityTriggerEvent]
		inspection_basis: DF.Literal["Sample", "Each Quantity"]
		inspection_template: DF.Link | None
		item_code: DF.Link | None
		item_group: DF.Link | None
		sample_size: DF.Float
		sample_size_is_percentage: DF.Check
		suppliers: DF.Table[QualityTriggerSupplier]
		title: DF.Data | None
		transfer_type: DF.Literal["", "External", "Internal Transfer"]
		warehouses: DF.Table[QualityTriggerWarehouse]

	# end: auto-generated types

	def validate(self):
		validate_apply_on(self)
		self.validate_condition()

		errors = self.event_errors()
		errors.extend(self.filter_errors())
		if errors:
			frappe.throw("<br><br>".join(errors), title=_("Invalid Quality Trigger"))

		self.validate_no_duplicates()
		self.warn_missing_quality_warehouse()
		self.warn_same_row_events()

		if not self.title and self.events:
			self.title = f"{self.item_code or self.item_group} – {self.events[0].document_type}"

	def validate_condition(self):
		if not self.condition:
			return
		try:
			frappe.safe_eval(self.condition, None, {"doc": frappe._dict(), "row": frappe._dict()})
		except SyntaxError as exception:
			frappe.throw(
				_("Condition is not valid Python: {0}").format(frappe.bold(exception.msg or str(exception))),
				title=_("Invalid Condition"),
			)
		except NameError as exception:
			frappe.throw(
				_("Condition uses a name that is not available: {0}").format(frappe.bold(str(exception))),
				title=_("Invalid Condition"),
			)
		except Exception:
			# the dummy context cannot satisfy the expression; only its syntax matters here
			pass

	def event_errors(self):
		if not self.events:
			return [_("Add at least one event to Inspect On.")]
		errors = []
		for row in self.events:
			errors.extend(self.validate_event_row(row))
		for index, row in enumerate(self.events):
			if any(_same_event(row, earlier) for earlier in self.events[:index]):
				errors.append(_row_error(row, _("This event is already in Inspect On.")))
		return errors

	def validate_event_row(self, row):
		errors = []
		document = row.document_type
		if not document:
			return [_row_error(row, _("Select a Document."))]

		if document != "Stock Entry":
			row.stock_entry_type = None
		else:
			purpose = (
				frappe.db.get_value("Stock Entry Type", row.stock_entry_type, "purpose")
				if row.stock_entry_type
				else None
			)
			if purpose == QUALITY_CONTROL_RELEASE:
				return [
					_row_error(
						row,
						_(
							"A Quality Control Release cannot trigger an inspection — it is the outcome of one."
						),
					)
				]

		allowed = allowed_directions(document, row.stock_entry_type)
		context = f" ({row.stock_entry_type})" if row.stock_entry_type else ""
		if len(allowed) == 1:
			(only,) = tuple(allowed)
			if row.direction and row.direction != only:
				errors.append(_row_error(row, _("{0}{1} can only be {2}.").format(document, context, only)))
			# auto-set so the user need not pick the only valid direction
			row.direction = only
		elif not row.direction:
			errors.append(
				_row_error(
					row,
					_("Select a Direction (Inbound or Outbound) for {0}{1}.").format(document, context),
				)
			)
		elif row.direction not in allowed:
			errors.append(
				_row_error(row, _("{0}{1} cannot be {2}.").format(document, context, row.direction))
			)

		if not row.action:
			row.action = default_action(row.direction)

		if row.action == "Quarantine" and row.direction == "Outbound":
			errors.append(
				_row_error(
					row,
					_(
						"Quarantine applies only to Inbound movements — outbound stock cannot be "
						"quarantined. Use Block or Warn instead."
					),
				)
			)
		if document == "Goods Inward Note" and row.action == "Quarantine":
			errors.append(
				_row_error(
					row,
					_(
						"A Goods Inward Note holds goods in custody, not stock — there is nothing to "
						"quarantine. Use Block or Warn, or trigger on the receipt instead."
					),
				)
			)
		return errors

	def filter_errors(self):
		from erpnext.stock.services.quality_warehouse import is_quality_warehouse, is_rejected_warehouse

		documents = {row.document_type for row in self.events}
		errors = []
		for warehouse in sorted(_filter_values(self, "warehouses")):
			if is_quality_warehouse(warehouse) or is_rejected_warehouse(warehouse):
				errors.append(
					_(
						"Warehouse {0} cannot be a Quality or Rejected warehouse. Select the store: "
						"quarantined stock moves from it into its Quality Control Warehouse."
					).format(get_link_to_form("Warehouse", warehouse))
				)
		if _filter_values(self, "suppliers") and not documents & BUYING:
			errors.append(
				_(
					"Supplier is set, but no event inspects a buying document. Add a Purchase Receipt, "
					"Purchase Invoice, Subcontracting Receipt or Goods Inward Note event, or clear the Supplier."
				)
			)
		if _filter_values(self, "customers") and not documents & SELLING:
			errors.append(
				_(
					"Customer is set, but no event inspects a selling document. Add a Delivery Note or "
					"Sales Invoice event, or clear the Customer."
				)
			)
		return errors

	def validate_no_duplicates(self):
		if not self.enabled or self.condition:
			return

		link_field = "item_code" if self.apply_on == "Item" else "item_group"
		others = frappe.get_all(
			"Quality Trigger",
			filters={
				"enabled": 1,
				"apply_on": self.apply_on,
				link_field: self.get(link_field),
				"name": ("!=", self.name),
			},
			pluck="name",
		)
		for name in others:
			other = frappe.get_doc("Quality Trigger", name)
			if other.condition or not _same_filters(self, other):
				continue
			for event in self.events:
				if any(_same_event(event, other_event) for other_event in other.events):
					frappe.throw(
						_(
							"{0} can already match the same {1} movement with the same filters. "
							"Narrow this trigger or turn one of them off."
						).format(
							get_link_to_form("Quality Trigger", other.name),
							frappe.bold(event.document_type),
						),
						title=_("Duplicate Quality Trigger"),
					)

	def warn_same_row_events(self):
		inbound = [
			row
			for row in self.events
			if row.document_type == "Stock Entry" and row.direction == "Inbound" and row.action == "Block"
		]
		outbound = [
			row
			for row in self.events
			if row.document_type == "Stock Entry" and row.direction == "Outbound" and row.action == "Block"
		]
		if not any(_same_row_transfer(in_row, out_row) for in_row in inbound for out_row in outbound):
			return
		frappe.msgprint(
			_(
				"Both Block events fall on the same Stock Entry row, which holds one Quality "
				"Inspection, so one inspection answers both directions. To inspect each leg "
				"separately, use a Stock Entry Type with Add to Transit."
			),
			title=_("Same Row Inspected Twice"),
			indicator="orange",
		)

	def warn_missing_quality_warehouse(self):
		if not any(row.action == "Quarantine" for row in self.events):
			return
		for warehouse in sorted(_filter_values(self, "warehouses")):
			if frappe.db.get_value("Warehouse", warehouse, "quality_warehouse"):
				continue
			frappe.msgprint(
				_(
					"{0} has no Quality Control warehouse. A Quarantine event cannot route stock there "
					"until one is set."
				).format(get_link_to_form("Warehouse", warehouse)),
				title=_("No Quality Control Warehouse"),
				indicator="orange",
			)


def _row_error(row, message):
	return _("Row #{0}: {1}").format(row.idx, message)


def _same_row_transfer(in_event, out_event):
	in_type = in_event.stock_entry_type or ""
	out_type = out_event.stock_entry_type or ""
	if in_type and out_type and in_type != out_type:
		return False
	stock_entry_type = in_type or out_type
	if not stock_entry_type:
		return True
	info = frappe.db.get_value(
		"Stock Entry Type", stock_entry_type, ["purpose", "add_to_transit"], as_dict=True
	)
	return bool(info and info.purpose in SINGLE_ROW_TRANSFER_PURPOSES and not info.add_to_transit)


def _same_event(first, second):
	# a blank Stock Entry Type matches every type, so it overlaps any other type
	first_type, second_type = first.stock_entry_type or "", second.stock_entry_type or ""
	return (
		first.document_type == second.document_type
		and (not first_type or not second_type or first_type == second_type)
		and (first.direction or "") == (second.direction or "")
	)


FILTER_CHILD_FIELDS = {"warehouses": "warehouse", "suppliers": "supplier", "customers": "customer"}


def _filter_values(trigger, fieldname):
	child_field = FILTER_CHILD_FIELDS[fieldname]
	return {row.get(child_field) for row in trigger.get(fieldname) or [] if row.get(child_field)}


def _same_filters(first, second):
	# a blank filter matches every value, so it overlaps any other value
	for fieldname in FILTER_CHILD_FIELDS:
		first_values = _filter_values(first, fieldname)
		second_values = _filter_values(second, fieldname)
		if first_values and second_values and not (first_values & second_values):
			return False
	first_transfer = first.get("transfer_type") or ""
	second_transfer = second.get("transfer_type") or ""
	if first_transfer and second_transfer and first_transfer != second_transfer:
		return False
	return True
