# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Fill in a whole Purchase Invoice from what Flow read off a supplier's bill.

The `purchase-invoice-extraction` skill says what Flow reads. Everything the bill does not
print is filled in by the same methods that fill a Purchase Invoice in the form, so the
values agree with each other and with the supplier's and items' own settings.
"""

from collections import defaultdict

import frappe
from frappe.core.doctype.attachment_queue.extraction import coerce_values, only_match, parse_number
from frappe.utils import cstr, flt

from erpnext.accounts.services.taxes import TaxService

DOCTYPE = "Purchase Invoice"
TAX_TEMPLATE = "Purchase Taxes and Charges Template"
HEADER_FIELDS = ("bill_no", "bill_date", "due_date", "currency")


def complete_purchase_invoice(values: dict) -> dict:
	"""It takes the values extraccted by flow and converts it into a proper ERPNext Purchase Invoice document.
	It does not save the document. It returns a prepared document for the user to review..
	"""
	invoice = frappe.new_doc(DOCTYPE)
	invoice.supplier = find_supplier(text(values, "supplier_name"), text(values, "supplier_tax_id"))
	invoice.update(coerce_values(DOCTYPE, {key: values.get(key) for key in HEADER_FIELDS}))

	for item in invoice_items(values.get("items") or [], invoice.supplier):
		invoice.append("items", item)

	if invoice.supplier and invoice.items:
		invoice.set_missing_values()
		# a line with no item takes the account an item without its own would
		for row in invoice.items:
			if not row.item_code and not row.expense_account:
				row.expense_account = invoice.get_company_default(
					"default_expense_account", ignore_validation=True
				)
		invoice.discount_amount = number(values, "discount_amount")
		invoice.calculate_taxes_and_totals()
		match_tax_template(invoice, number(values, "tax_amount"))

	document = invoice.as_dict(
		no_nulls=True,
		no_default_fields=True,
		convert_dates_to_str=True,
		no_child_table_fields=True,
		no_private_properties=True,
	)
	document["doctype"] = DOCTYPE
	return document


def find_supplier(name: str | None, tax_id: str | None) -> str | None:
	"""It finds the correct existing supplier in ERPNext using the supplier's tax ID
	first and if that doesn't work it tries the supplier's name
	"""
	if tax_id and (supplier := only_match("Supplier", {"tax_id": tax_id, "disabled": 0})):
		return supplier
	if name:
		return only_match("Supplier", {"supplier_name": name, "disabled": 0})


def invoice_items(rows: list, supplier: str | None) -> list[dict]:
	"""It converts the individual item rows extracted into purchase invoice item rows that ERPNext can understand."""
	rows = [row for row in rows if isinstance(row, dict) and number(row, "qty")]
	item_codes = match_items(rows, supplier)
	units = item_units({code for code in item_codes if code})
	known_uoms = set(
		frappe.get_all("UOM", {"name": ("in", [text(row, "uom") for row in rows] or [""])}, pluck="name")
	)

	items = []
	for row, item_code in zip(rows, item_codes, strict=True):
		item = {"item_code": item_code, "qty": number(row, "qty"), **line_price(row)}
		uom = text(row, "uom")
		if item_code:
			# a unit the item has no conversion for would price the line wrong, so ERPNext picks it
			if uom in units.get(item_code, ()):
				item["uom"] = uom
		else:
			item["item_name"] = text(row, "item_name")
			item["uom"] = uom if uom in known_uoms else default_uom()
			item["conversion_factor"] = 1
		items.append(item)
	return items


def line_price(row: dict) -> dict:
	"""It handles how the price of each invoice item should be represented in ERPNext.
	especially when the supplier has applied a discount."""
	qty, rate, amount = number(row, "qty"), number(row, "rate"), number(row, "amount")
	discount = number(row, "discount_percentage")
	if not 0 < discount < 100:
		discount = 0
	if not rate and amount:
		rate = amount / qty / (1 - discount / 100)
	if not discount:
		return {"rate": rate}
	return {"price_list_rate": rate, "discount_percentage": discount, "rate": 0}


def match_items(rows: list[dict], supplier: str | None) -> list[str | None]:
	"""It is responsible for matching each item extracted from the supplier's bill
	to an existing item in ERPNext. It uses the item code, name, supplier part
	number and barcode to find the correct item."""
	codes = {code for row in rows if (code := text(row, "item_code"))}
	names = {name for row in rows if (name := text(row, "item_name"))}

	lookups = []
	if codes:
		lookups.append(("item_code", items_by("Item", "name", codes)))
		if supplier:
			supplier_filter = [["Item Supplier", "supplier", "=", supplier]]
			lookups.append(
				("item_code", items_by("Item Supplier", "supplier_part_no", codes, supplier_filter))
			)
		lookups.append(("item_code", items_by("Item Barcode", "barcode", codes)))
	if names:
		lookups.append(("item_name", items_by("Item", "item_name", names)))

	return [
		next(
			(found[key] for key_field, found in lookups if (key := fold(text(row, key_field))) in found), None
		)
		for row in rows
	]


def items_by(doctype: str, fieldname: str, values: set[str], filters=()) -> dict[str, str]:
	"""It is a helper function for match_items function searches ERPNext for Items matching
	the extracted item codes, names, barcodes, or supplier part numbers. It returns only unique matches
	and ignore ambiguous ones. It also ignores disabled items."""
	matches = frappe.get_list(
		"Item",
		filters=[[doctype, fieldname, "in", list(values)], ["Item", "disabled", "=", 0], *filters],
		fields=["name", f"`tab{doctype}`.`{fieldname}` as value"],
		limit_page_length=0,
	)
	items = defaultdict(set)
	for match in matches:
		items[fold(match.value)].add(match.name)
	return {value: names.pop() for value, names in items.items() if len(names) == 1}


def item_units(item_codes: set[str]) -> dict[str, set[str]]:
	"""The units each item has a conversion for, its stock unit among them."""
	units = defaultdict(set)
	for row in frappe.get_all(
		"UOM Conversion Detail",
		{"parenttype": "Item", "parent": ("in", list(item_codes) or [""])},
		["parent", "uom"],
	):
		units[row.parent].add(row.uom)
	return units


def default_uom() -> str:
	return frappe.db.get_single_value("Stock Settings", "stock_uom") or "Nos"


def match_tax_template(invoice, tax_amount: float) -> None:
	"""Switch to the company's tax template whose taxes come to what the bill charges, when the
	supplier's own template does not."""
	if not tax_amount or taxes_match(invoice, tax_amount):
		return

	original = invoice.taxes_and_charges
	templates = frappe.get_list(TAX_TEMPLATE, {"company": invoice.company, "disabled": 0}, pluck="name")
	for template in templates:
		if template == original:
			continue
		use_tax_template(invoice, template)
		if taxes_match(invoice, tax_amount):
			return

	use_tax_template(invoice, original)


def use_tax_template(invoice, template: str | None) -> None:
	invoice.taxes_and_charges = template
	invoice.set("taxes", [])
	TaxService(invoice).append_taxes_from_master(TAX_TEMPLATE)
	invoice.calculate_taxes_and_totals()


def taxes_match(invoice, tax_amount: float) -> bool:
	precision = invoice.precision("total_taxes_and_charges")
	return flt(invoice.total_taxes_and_charges, precision) == flt(tax_amount, precision)


def text(values: dict, key: str) -> str | None:
	return cstr(values.get(key)).strip() or None


def fold(value: str | None) -> str | None:
	"""`value` as the database compares it, ignoring case."""
	return value.casefold() if value else None


def number(values: dict, key: str) -> float:
	return flt(parse_number("Float", values.get(key)))
