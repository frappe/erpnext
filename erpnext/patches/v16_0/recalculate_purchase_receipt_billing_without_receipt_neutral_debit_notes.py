import frappe
from frappe.utils import flt

from erpnext.patches.v16_0.recalculate_purchase_receipt_billing_status import (
	exclude_purchase_order_items_with_invoice_created_receipts,
)
from erpnext.stock.doctype.purchase_receipt.services.billing_status import (
	get_billed_amount_against_pr,
	get_billed_amounts_based_on_po,
	get_percent_billed,
	get_purchase_receipts_against_po_details,
	get_receipt_billing_data,
	is_billed_by_qty,
)


def execute():
	"""Receipt billing used to count debit notes with Update Billed Amount in Purchase Receipt off.
	Writes in batches, so large sites stay within the transaction's write limit."""
	receipt_items = get_receipt_items_with_neutral_debit_notes()
	purchase_order_items, skipped_receipts = get_repairable_purchase_order_items(receipt_items)
	receipt_items = [
		item
		for item in receipt_items
		if (item.is_return or not item.purchase_order_item) and item.parent not in skipped_receipts
	]
	billed_amounts = get_billed_amount_against_pr([item.name for item in receipt_items])
	if purchase_order_items:
		order_receipt_items, order_billed_amounts = get_billed_amounts_based_on_po(list(purchase_order_items))
		receipt_items += order_receipt_items
		billed_amounts.update(order_billed_amounts)

	update_billing_status(update_billed_amounts(receipt_items, billed_amounts))


def update_billed_amounts(receipt_items: list, billed_amounts: dict) -> set[str]:
	"""Returns the receipts of the rows that moved."""
	updates = {
		item.name: {"billed_amt": flt(billed_amounts.get(item.name))}
		for item in receipt_items
		if flt(billed_amounts.get(item.name)) != flt(item.billed_amt)
	}
	frappe.db.bulk_update("Purchase Receipt Item", updates)
	return {item.parent for item in receipt_items if item.name in updates}


def update_billing_status(purchase_receipts: set) -> None:
	"""Same as update_billing_percentage does, without the over-billing check."""
	pr_docs = [frappe.get_lazy_doc("Purchase Receipt", name) for name in purchase_receipts]
	billing_data = None
	if is_billed_by_qty():
		billing_data = get_receipt_billing_data(
			[item for pr_doc in pr_docs for item in pr_doc.items],
			frappe.db.get_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"),
		)

	updates = {}
	for pr_doc in pr_docs:
		pr_doc.per_billed = get_percent_billed(pr_doc, billing_data, validate_over_billing=False)
		pr_doc.set_status()
		updates[pr_doc.name] = {"per_billed": pr_doc.per_billed, "status": pr_doc.status}

	frappe.db.bulk_update("Purchase Receipt", updates)


def get_repairable_purchase_order_items(receipt_items: list) -> tuple[set[str], set[str]]:
	"""Order lines to repair, and receipts to leave whole as they are.
	Receipts made from an invoice and lines that have them are left out, as in the v16 billing repair,
	and so is every receipt on such a line with all its other lines, so no receipt is repaired in part."""
	candidates = set(get_purchase_order_items_with_neutral_debit_notes())
	candidates.update(
		item.purchase_order_item for item in receipt_items if item.purchase_order_item and not item.is_return
	)
	repairable = set()
	if candidates:
		repairable = set(exclude_purchase_order_items_with_invoice_created_receipts(list(candidates)))

	skipped_receipts = {item.parent for item in receipt_items if item.purchase_invoice_item}
	skipped_lines = (candidates - repairable) | (
		get_purchase_order_items_of_receipts(skipped_receipts) & repairable
	)
	repairable -= skipped_lines
	while skipped_lines:
		receipts = {row.parent for row in get_purchase_receipts_against_po_details(list(skipped_lines))}
		receipts -= skipped_receipts
		skipped_receipts |= receipts
		skipped_lines = get_purchase_order_items_of_receipts(receipts) & repairable
		repairable -= skipped_lines

	return repairable, skipped_receipts


def get_purchase_order_items_of_receipts(purchase_receipts: set) -> set[str]:
	if not purchase_receipts:
		return set()

	return set(
		frappe.get_all(
			"Purchase Receipt Item",
			filters={"parent": ("in", list(purchase_receipts)), "purchase_order_item": ("is", "set")},
			pluck="purchase_order_item",
		)
	)


def get_receipt_items_with_neutral_debit_notes() -> list[dict]:
	purchase_receipt = frappe.qb.DocType("Purchase Receipt")
	purchase_receipt_item = frappe.qb.DocType("Purchase Receipt Item")

	return (
		frappe.qb.from_(purchase_receipt_item)
		.inner_join(purchase_receipt)
		.on(purchase_receipt_item.parent == purchase_receipt.name)
		.select(
			purchase_receipt_item.name,
			purchase_receipt_item.parent,
			purchase_receipt_item.billed_amt,
			purchase_receipt_item.purchase_order_item,
			purchase_receipt_item.purchase_invoice_item,
			purchase_receipt.is_return,
		)
		.where(
			(purchase_receipt.docstatus == 1)
			& purchase_receipt_item.name.isin(get_neutral_debit_note_rows("pr_detail"))
		)
	).run(as_dict=True)


def get_purchase_order_items_with_neutral_debit_notes() -> list[str]:
	purchase_invoice = frappe.qb.DocType("Purchase Invoice")
	purchase_invoice_item = frappe.qb.DocType("Purchase Invoice Item")

	return (
		get_neutral_debit_note_rows("po_detail").where(
			purchase_invoice_item.pr_detail.isnull() & (purchase_invoice.update_stock == 0)
		)
	).run(pluck=True)


def get_neutral_debit_note_rows(reference_field: str):
	"""Reference rows of debit notes with Update Billed Amount in Purchase Receipt off.
	Cancelled ones too: their cancel did not update the receipt either."""
	purchase_invoice = frappe.qb.DocType("Purchase Invoice")
	purchase_invoice_item = frappe.qb.DocType("Purchase Invoice Item")

	return (
		frappe.qb.from_(purchase_invoice_item)
		.inner_join(purchase_invoice)
		.on(purchase_invoice_item.parent == purchase_invoice.name)
		.select(purchase_invoice_item[reference_field])
		.distinct()
		.where(
			purchase_invoice.docstatus.isin([1, 2])
			& (purchase_invoice.is_return == 1)
			& (purchase_invoice.update_billed_amount_in_purchase_receipt == 0)
			& purchase_invoice_item[reference_field].isnotnull()
			& (purchase_invoice_item[reference_field] != "")
		)
	)
