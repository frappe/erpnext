# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from frappe.model.document import Document


class PurchaseTaxesandCharges(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		account_currency: DF.Link | None
		account_head: DF.Link
		add_deduct_tax: DF.Literal["Add", "Deduct"]
		allocate_by_item_wise_tax: DF.Check
		allocate_full_amount_to_stock_items: DF.Check
		base_net_amount: DF.Currency
		base_tax_amount: DF.Currency
		base_tax_amount_after_discount_amount: DF.Currency
		base_total: DF.Currency
		category: DF.Literal["Valuation and Total", "Valuation", "Total"]
		charge_type: DF.Literal[
			"",
			"Actual",
			"On Net Total",
			"On Previous Row Amount",
			"On Previous Row Total",
			"On Item Quantity",
		]
		cost_center: DF.Link | None
		description: DF.SmallText
		dont_recompute_tax: DF.Check
		included_in_paid_amount: DF.Check
		included_in_print_rate: DF.Check
		is_tax_withholding_account: DF.Check
		net_amount: DF.Currency
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		project: DF.Link | None
		purchase_order_charges: DF.SmallText | None
		rate: DF.Float
		row_id: DF.Data | None
		set_by_item_tax_template: DF.Check
		set_by_shipping_rule: DF.Check
		tax_amount: DF.Currency
		tax_amount_after_discount_amount: DF.Currency
		total: DF.Currency
	# end: auto-generated types

	pass
