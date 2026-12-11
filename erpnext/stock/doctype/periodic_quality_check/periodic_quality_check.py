# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_link_to_form

from erpnext.stock.services.quality_scope import validate_apply_on


class PeriodicQualityCheck(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		apply_on: DF.Literal["Item", "Item Group"]
		enabled: DF.Check
		inspection_template: DF.Link | None
		item_code: DF.Link | None
		item_group: DF.Link | None
		retest_interval_days: DF.Int
		sample_size: DF.Float
		sample_size_is_percentage: DF.Check
		title: DF.Data | None
	# end: auto-generated types

	def validate(self):
		validate_apply_on(self)
		self.validate_interval()
		self.validate_batch_item()
		self.validate_no_duplicates()

		if not self.title and self.retest_interval_days:
			self.title = f"{self.item_code or self.item_group} – every {cint(self.retest_interval_days)} days"

	def validate_interval(self):
		if cint(self.retest_interval_days) <= 0:
			frappe.throw(_("Re-test Every (Days) must be more than 0."), title=_("Invalid Interval"))

	def validate_batch_item(self):
		if self.apply_on != "Item":
			return
		if not frappe.get_cached_value("Item", self.item_code, "has_batch_no"):
			frappe.throw(
				_(
					"{0} is not a batch item. A re-test is scheduled per batch, because the next "
					"re-test date lives on the batch."
				).format(get_link_to_form("Item", self.item_code)),
				title=_("Not a Batch Item"),
			)

	def validate_no_duplicates(self):
		if not self.enabled:
			return

		link_field = "item_code" if self.apply_on == "Item" else "item_group"
		existing = frappe.get_all(
			"Periodic Quality Check",
			filters={
				"enabled": 1,
				"apply_on": self.apply_on,
				link_field: self.get(link_field),
				"name": ("!=", self.name),
			},
			pluck="name",
			limit=1,
		)
		if existing:
			frappe.throw(
				_(
					"{0} already has an enabled Periodic Quality Check. Turn it off or edit it "
					"instead of adding a second."
				).format(get_link_to_form("Periodic Quality Check", existing[0])),
				title=_("Duplicate Periodic Quality Check"),
			)
