import frappe
from frappe.utils import flt

from erpnext.patches.v16_0.recalculate_purchase_receipt_billing_status import (
	exclude_purchase_order_items_with_invoice_created_receipts,
)
from erpnext.stock.doctype.purchase_receipt.services.billing_status import (
	get_billed_amount_against_pr,
	update_billed_amount_based_on_po,
	update_billing_percentage,
)


def execute():
	"""Receipt billing used to count debit notes with Update Billed Amount in Purchase Receipt off."""
	receipt_items = get_receipt_items_with_neutral_debit_notes()
	purchase_order_items = get_purchase_order_items(receipt_items)
	directly_billed_items = [
		item
		for item in receipt_items
		if not item.purchase_invoice_item
		and (item.is_return or item.purchase_order_item not in purchase_order_items)
	]

	updated_purchase_receipts = update_directly_billed_amounts(directly_billed_items)
	if purchase_order_items:
		updated_purchase_receipts += update_billed_amount_based_on_po(list(purchase_order_items))

	for purchase_receipt in set(updated_purchase_receipts):
		update_billing_percentage(
			frappe.get_doc("Purchase Receipt", purchase_receipt), validate_over_billing=False
		)


def get_purchase_order_items(receipt_items: list) -> set[str]:
	"""Order lines whose billing is spread over their receipts, as the v16 billing repair picks them."""
	purchase_order_items = set(get_purchase_order_items_with_neutral_debit_notes())
	purchase_order_items.update(
		item.purchase_order_item for item in receipt_items if item.purchase_order_item and not item.is_return
	)
	if not purchase_order_items:
		return set()

	return set(exclude_purchase_order_items_with_invoice_created_receipts(list(purchase_order_items)))


def update_directly_billed_amounts(receipt_items: list) -> list[str]:
	"""Same as a Purchase Invoice does for the receipt rows it bills."""
	billed_amounts = get_billed_amount_against_pr([item.name for item in receipt_items])
	updates = {}
	for item in receipt_items:
		billed_amount = flt(billed_amounts.get(item.name))
		if billed_amount != flt(item.billed_amt):
			updates[item.name] = {"billed_amt": billed_amount}

	frappe.db.bulk_update("Purchase Receipt Item", updates)
	return [item.parent for item in receipt_items if item.name in updates]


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
