# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class SerialandBatchValuation(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		batch_no: DF.Link | None
		company: DF.Link | None
		incoming_rate: DF.Float
		inventory_bundle: DF.Link | None
		is_cancelled: DF.Check
		item_code: DF.Link | None
		posting_datetime: DF.Datetime | None
		qty: DF.Float
		serial_no: DF.Link | None
		stock_queue: DF.SmallText | None
		stock_value_difference: DF.Float
		type_of_transaction: DF.Data | None
		voucher_detail_no: DF.Data | None
		voucher_no: DF.Data | None
		voucher_type: DF.Data | None
		warehouse: DF.Link | None
	# end: auto-generated types

	"""Value of one Inventory Bundle Entry, which has the same name.
	Written only by erpnext.stock.serial_batch_bundle.entry_valuation."""


def on_doctype_update():
	frappe.db.add_index("Serial and Batch Valuation", ["warehouse", "batch_no", "posting_datetime"])
	frappe.db.add_index("Serial and Batch Valuation", ["serial_no", "posting_datetime"])
