# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# For license information, please see license.txt


from frappe.model.document import Document


class LandedCostTaxesandCharges(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		account_currency: DF.Link | None
		amount: DF.Currency
		base_amount: DF.Currency
		description: DF.SmallText
		exchange_rate: DF.Float
		expense_account: DF.Link | None
		has_carried_cost: DF.Check
		has_corrective_cost: DF.Check
		has_operating_cost: DF.Check
		item_row: DF.Data | None
		operating_component: DF.Data | None
		operation_id: DF.Data | None
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		qty: DF.Float
		subcontracting_order_cost: DF.Data | None
		work_order: DF.Link | None
	# end: auto-generated types

	pass
