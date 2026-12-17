# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Checks on the Quality Triggers and Periodic Re-tests tables of an Item or Item Group.

A child row's own validate is not called by the framework, so the parent runs these."""

import frappe
from frappe import _
from frappe.utils import cint, get_link_to_form


def validate_quality_rules(doc):
	QualityRuleValidator(doc).validate()


class QualityRuleValidator:
	def __init__(self, doc):
		self.doc = doc
		self.triggers = doc.get("quality_triggers") or []
		self.retests = doc.get("quality_retests") or []

	def validate(self):
		self.validate_triggers()
		self.validate_retests()

	def validate_triggers(self):
		errors = []
		for row in self.triggers:
			errors.extend(row.row_errors())
		if errors:
			frappe.throw("<br><br>".join(errors), title=_("Invalid Quality Trigger"))

		self.validate_no_overlaps()
		self.warn_missing_quality_warehouse()
		self.warn_same_row_blocks()

	def validate_no_overlaps(self):
		for index, row in enumerate(self.triggers):
			other = next((earlier for earlier in self.triggers[:index] if earlier.overlaps(row)), None)
			if other:
				frappe.throw(
					_(
						"Quality Triggers rows #{0} and #{1} can match the same {2} movement with the "
						"same filters, so only the first would ever apply. Narrow one of them or remove it."
					).format(other.idx, row.idx, frappe.bold(row.event_label())),
					title=_("Duplicate Quality Trigger"),
				)

	def warn_missing_quality_warehouse(self):
		warehouses = sorted(
			{row.warehouse for row in self.triggers if row.action == "Quarantine" and row.warehouse}
		)
		for warehouse in warehouses:
			if frappe.get_cached_value("Warehouse", warehouse, "quality_warehouse"):
				continue
			frappe.msgprint(
				_(
					"{0} has no Quality Control warehouse. A Quarantine trigger cannot route stock there "
					"until one is set."
				).format(get_link_to_form("Warehouse", warehouse)),
				title=_("No Quality Control Warehouse"),
				indicator="orange",
			)

	def warn_same_row_blocks(self):
		if not any(first.blocks_same_row_as(second) for first in self.triggers for second in self.triggers):
			return
		frappe.msgprint(
			_(
				"Both Block triggers fall on the same Stock Entry row, which holds one Quality "
				"Inspection, so one inspection answers both directions. To inspect each leg "
				"separately, use a Stock Entry Type with Add to Transit."
			),
			title=_("Same Row Inspected Twice"),
			indicator="orange",
		)

	def validate_retests(self):
		if len(self.retests) > 1:
			frappe.throw(
				_("Add one Periodic Re-test row at most. Edit the existing row instead of adding a second."),
				title=_("Duplicate Periodic Re-test"),
			)
		for row in self.retests:
			if cint(row.retest_interval_days) <= 0:
				frappe.throw(
					_("Periodic Re-tests row #{0}: Re-test Every (Days) must be more than 0.").format(
						row.idx
					),
					title=_("Invalid Interval"),
				)
		if self.retests and self.doc.doctype == "Item" and not self.doc.has_batch_no:
			frappe.throw(
				_(
					"{0} is not a batch item. A re-test is scheduled per batch, because the next "
					"re-test date lives on the batch. Enable Has Batch No or remove the Periodic Re-test."
				).format(frappe.bold(self.doc.name or self.doc.get("item_code"))),
				title=_("Not a Batch Item"),
			)
