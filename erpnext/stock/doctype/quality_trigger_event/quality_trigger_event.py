# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

# import frappe
from frappe.model.document import Document


class QualityTriggerEvent(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		action: DF.Literal["Quarantine", "Block", "Warn"]
		direction: DF.Literal["Inbound", "Outbound"]
		document_type: DF.Literal[
			"Purchase Receipt",
			"Purchase Invoice",
			"Subcontracting Receipt",
			"Goods Inward Note",
			"Delivery Note",
			"Sales Invoice",
			"Stock Entry",
		]
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		stock_entry_type: DF.Link | None
	# end: auto-generated types

	_DOCTYPE_NAME = "Quality Trigger Event"
