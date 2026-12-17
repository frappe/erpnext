# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class BOMCreatorSecondaryItem(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		assembly: DF.Data | None
		bom_node_id: DF.Int
		cost: DF.Currency
		cost_allocation_per: DF.Percent
		item_code: DF.Link
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		process_loss_per: DF.Percent
		qty: DF.Float
		secondary_item_type: DF.Literal["Co-Product", "By-Product", "Scrap", "Additional Finished Good"]
		uom: DF.Link | None
		valuation_type: DF.Literal["Valuation Rate", "% of Component Cost", "Manual"]
	# end: auto-generated types

	pass
