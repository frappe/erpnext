# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe import _, bold

from erpnext.stock.doctype.inventory_dimension.inventory_dimension import (
	get_mandatory_dimension_fields,
	get_mandatory_inventory_dimensions,
)


class InventoryDimensionMandatoryService:
	"""Enforce mandatory Inventory Dimensions on the rows of a stock transaction.

	Done on the server instead of via field-level `reqd`, so service rows are skipped
	and a document being cancelled is never blocked."""

	def __init__(self, doc) -> None:
		self.doc = doc

	def validate(self):
		from erpnext.controllers.stock_controller import STOCK_ITEM_TABLES

		if self.doc.docstatus >= 2:
			return

		# a draft saved with ignore_mandatory (e.g. mapped from a Pick List) gets its dimensions before submit
		if self.doc.docstatus == 0 and self.doc.flags.ignore_mandatory:
			return

		for table_field in STOCK_ITEM_TABLES:
			if rows := self.doc.get(table_field):
				self.validate_table(rows)

	def validate_table(self, rows):
		child_doctype = rows[0].doctype
		dimensions = get_mandatory_inventory_dimensions(child_doctype)
		if not dimensions:
			return

		child_meta = frappe.get_meta(child_doctype)
		for dimension in dimensions:
			mandatory_fields = get_mandatory_dimension_fields(child_doctype, dimension)
			for row in rows:
				if mandatory_fields and not self.is_service_item_row(row):
					self.validate_row(row, dimension, mandatory_fields, child_meta)

	def is_service_item_row(self, row) -> bool:
		item_code = row.get("item_code")
		return bool(item_code) and not frappe.get_cached_value("Item", item_code, "is_stock_item")

	def validate_row(self, row, dimension, mandatory_fields, child_meta):
		for fieldname, condition in mandatory_fields:
			if not child_meta.has_field(fieldname) or row.get(fieldname):
				continue

			if condition and not frappe.safe_eval(condition, {"doc": row, "parent": self.doc}):
				continue

			frappe.throw(
				_("Row #{0}: {1} is mandatory for the Inventory Dimension {2}.").format(
					row.idx,
					bold(_(child_meta.get_label(fieldname))),
					bold(dimension.name),
				)
			)
