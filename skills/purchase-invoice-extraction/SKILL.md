---
name: purchase-invoice-extraction
description: What to read off a supplier's bill so ERPNext can fill in a whole Purchase Invoice from it. Loaded by the document extraction agent for Purchase Invoice uploads.
---

# Reading a supplier's bill

Report only what the bill prints. ERPNext works out everything else (address, currency, accounts, warehouse, taxes, totals) from its own records, so leave those out.

Call `propose_extraction` once, with `values` keyed exactly like this. Leave out any key the bill does not state:

```json
{
  "supplier_name": "the seller's name as printed",
  "supplier_tax_id": "the seller's tax number: GSTIN, VAT or TIN",
  "bill_no": "the bill or invoice number",
  "bill_date": "YYYY-MM-DD",
  "due_date": "YYYY-MM-DD",
  "currency": "ISO code, like INR or USD",
  "items": [
    {
      "item_code": "the seller's item code, SKU or barcode",
      "item_name": "the line's name",
      "qty": 2,
      "uom": "the unit, like Nos or Kg",
      "rate": 150.0,
      "discount_percentage": 10,
      "amount": 270.0
    }
  ],
  "discount_amount": 0,
  "tax_amount": 54.0,
  "grand_total": 354.0
}
```

- The seller is the party the bill is **from**, not the buyer it is addressed to.
- One entry in `items` per line the bill lists, in its order. Skip subtotal, tax, freight and rounding lines.
- `rate` is the unit price as printed, before the line's discount and before tax. `discount_percentage` is the line's discount column, and `amount` is the line amount as printed. Report each of the three the line shows.
- A tax code column (HSN, SAC) is not an item code. Report `item_code` only when the line prints the seller's own code, SKU or barcode.
- `tax_amount` is the total of every tax line (CGST, SGST, IGST, VAT and the like). `grand_total` is the amount payable as printed.
- Numbers are plain: no currency symbol and no thousands separator.
- Read a date as the bill's own country writes it, then report it as YYYY-MM-DD.
- Never guess. A wrong value costs the user more than a blank one.