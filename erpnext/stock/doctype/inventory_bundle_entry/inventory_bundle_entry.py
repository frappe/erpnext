# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from frappe.model.document import Document
from frappe.utils import flt


def make_rate_property(fieldname):
	"""Rates live in Serial and Batch Valuation, the bundle loads and saves them with its entries."""

	def get_rate(self):
		return self.__dict__.get(fieldname)

	def set_rate(self, value):
		self.__dict__[fieldname] = value

	return property(get_rate, set_rate)


class InventoryBundleEntry(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		batch_no: DF.Link | None
		bin: DF.Link | None
		delivered_qty: DF.Float
		fg_batch_no: DF.Link | None
		fg_serial_no: DF.Link | None
		incoming_rate: DF.Float
		is_cancelled: DF.Check
		is_outward: DF.Check
		item_code: DF.Link | None
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		posting_datetime: DF.Datetime | None
		qty: DF.Float
		rack: DF.Link | None
		reference_for_reservation: DF.Data | None
		serial_no: DF.Link | None
		stock_queue: DF.SmallText | None
		stock_value_difference: DF.Float
		type_of_transaction: DF.Data | None
		voucher_detail_no: DF.Data | None
		voucher_no: DF.Data | None
		voucher_type: DF.Data | None
		warehouse: DF.Link | None
	# end: auto-generated types

	insert_in_bulk = True

	incoming_rate = make_rate_property("incoming_rate")
	stock_value_difference = make_rate_property("stock_value_difference")
	stock_queue = make_rate_property("stock_queue")

	def get_valid_dict(self, *args, ignore_virtual=False, **kwargs):
		"""Keep the rates in copies made for users without permission on the bundle.
		The framework leaves virtual fields out for them, but never leaves out stored fields."""
		values = super().get_valid_dict(*args, ignore_virtual=ignore_virtual, **kwargs)
		if not ignore_virtual:
			values.incoming_rate = flt(self.incoming_rate)
			values.stock_value_difference = flt(self.stock_value_difference)
			values.stock_queue = self.stock_queue

		return values


def on_doctype_update():
	from erpnext.stock.serial_batch_bundle.tracking_indexes import add_indexes_for_enabled_settings

	add_indexes_for_enabled_settings("Inventory Bundle Entry")
