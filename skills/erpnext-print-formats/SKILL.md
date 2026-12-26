---
name: erpnext-print-formats
description: Which ERPNext fields to print on an invoice, order, quotation, delivery note, purchase document or payment receipt, and how to print totals, taxes and discounts that add up. Use together with the print-formats skill for any print format on an ERPNext DocType.
---

# Print formats for ERPNext documents

The `print-formats` skill of Frappe explains how a layout is written and how a page should look. Read it first. This one says what to print from ERPNext.

Check every name with `frappe.get_meta(doctype)`. Sites add fields of their own.

## Fields

| Document | Party | Number and dates | Also useful |
| --- | --- | --- | --- |
| Quotation | `customer_name` | `name`, `transaction_date`, `valid_till` | `terms` |
| Sales Order | `customer_name` | `name`, `transaction_date`, `delivery_date`, `po_no` | `terms` |
| Delivery Note | `customer_name` | `name`, `posting_date`, `po_no` | `transporter_name`, `vehicle_no`, `lr_no` |
| Sales Invoice | `customer_name`, `tax_id` | `name`, `posting_date`, `due_date`, `po_no` | `outstanding_amount`, `payment_schedule`, `terms` |
| Purchase Order | `supplier_name` | `name`, `transaction_date`, `schedule_date` | `terms` |
| Purchase Receipt | `supplier_name` | `name`, `posting_date` | `transporter_name`, `lr_no` |
| Purchase Invoice | `supplier_name`, `tax_id` | `name`, `posting_date`, `bill_no`, `due_date` | `outstanding_amount` |
| Payment Entry | `party_name` | `name`, `posting_date`, `mode_of_payment`, `reference_no` | `references`: `reference_name`, `total_amount`, `allocated_amount` |

- **Addresses:** print `address_display`, not the `customer_address` link. The delivery address is `shipping_address` on sales documents and `shipping_address_display` on purchase documents. They hold HTML, so give them the `Text Editor` fieldtype.
- **Items:** `item_name` with `item_code`, `description` and `image` merged into its cell, then `qty`, `rate`, `amount`. Print `uom` when the units differ. A delivery note or a pick list prints no `rate` and no `amount`.
- **Payment Entry:** money received is `paid_amount` when `payment_type` is `Receive`, and the title is "Payment receipt". For `Pay` it is a payment voucher to a supplier.
- **Returns:** when `is_return` is set, the title is "Credit note" or "Debit note" and `return_against` is the original. Quantities are negative: set `absolute_value` on the Print Format.
- **Leave out** the naming series, cost center, price list, `base_` amounts in company currency, and a `conversion_rate` of 1.

## Totals that add up

Print these rows in this order. They add up with and without a discount, on Net Total or on Grand Total.

- `total` is the sum of the item rows.
- `net_total` already has the discount taken off, so never print a discount row below it.
- A tax row prints `tax_amount_after_discount_amount`, not `tax_amount`.
- `rounded_total` is what the customer pays, unless it is 0 or `disable_rounded_total` is set. Then it is `grand_total`. When you print `rounded_total`, print `rounding_adjustment` above it.

```json
[
	{
		"fieldname": "total", "fieldtype": "Currency", "label": "Subtotal", "show_label": "inline",
		"hide_colon": true, "label_justify": "space-between", "align": "right", "font_size": 12, "label_color": "#6b7280"
	},
	{
		"fieldname": "net_total", "fieldtype": "Currency", "label": "Net total", "show_label": "inline",
		"hide_colon": true, "label_justify": "space-between", "align": "right", "font_size": 12, "label_color": "#6b7280",
		"visible_if": "doc.net_total != doc.total"
	},
	{
		"fieldname": "tax_rows", "fieldtype": "Repeater", "custom": 1, "source": "taxes", "custom_style": "font-size: 12px;",
		"repeater_columns": [
			{"template": [{"t": "f", "v": "description"}], "color": "#6b7280", "width": 60},
			{"template": [{"t": "f", "v": "tax_amount_after_discount_amount"}], "align": "right", "width": 40}
		]
	},
	{
		"fieldname": "grand_total", "fieldtype": "Currency", "label": "Total", "show_label": "inline",
		"hide_colon": true, "label_justify": "space-between", "align": "right", "font_size": 18, "bold": true,
		"custom_style": "border-top: 1px solid #111827; padding-top: 8px; margin-top: 6px;"
	}
]
```
