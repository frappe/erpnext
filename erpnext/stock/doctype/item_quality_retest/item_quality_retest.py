# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


class ItemQualityRetest(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		inspection_basis: DF.Literal["Sample", "Each Quantity"]
		inspection_template: DF.Link | None
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		retest_interval_days: DF.Int
		sample_size: DF.Float
		sample_size_is_percentage: DF.Check
	# end: auto-generated types

	def describe(self):
		return _("Re-test every {0} days").format(cint(self.retest_interval_days))
