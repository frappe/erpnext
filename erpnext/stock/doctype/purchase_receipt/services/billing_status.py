# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Billing status tracking and PR↔PI billed-amount allocation for Purchase Receipt.

Purchase Invoice imports the module-level allocation helpers from here —
Purchase Receipt owns the shared buying billing logic.
"""

import frappe
from frappe import _
from frappe.query_builder import Case
from frappe.query_builder.functions import CombineDatetime
from frappe.utils import flt
from pypika import functions as fn

from erpnext import is_perpetual_inventory_enabled
from erpnext.stock.utils import get_valuation_method


class BillingStatusService:
	def __init__(self, doc):
		self.doc = doc

	def update_billing_status(self, update_modified: bool = True) -> None:
		doc = self.doc
		updated_pr = [doc.name]
		po_details = []
		for d in doc.get("items"):
			if d.get("purchase_invoice") and d.get("purchase_invoice_item"):
				d.db_set("billed_amt", d.amount, update_modified=update_modified)
			elif d.purchase_order_item:
				po_details.append(d.purchase_order_item)

		if po_details:
			updated_pr += update_billed_amount_based_on_po(po_details, update_modified, doc)

		for pr in set(updated_pr):
			pr_doc = doc if (pr == doc.name) else frappe.get_lazy_doc("Purchase Receipt", pr)
			update_billing_percentage(pr_doc, update_modified=update_modified)

		self.update_landed_cost_of_order_receipts(update_modified)

	def update_landed_cost_of_order_receipts(self, update_modified: bool) -> None:
		"""A return or a cancelled receipt moves the order's invoices to its other receipts."""
		is_invoice_moved = self.doc.is_return or self.doc.docstatus == 2
		if not is_invoice_moved or not is_billed_by_qty():
			return

		update_billing_status_from_one_split(
			self.get_receipts_sharing_order_invoices()
			| set(get_returned_receipts_with_invoice_debit_notes([self.doc.name])),
			update_modified,
		)

	def set_landed_cost_from_order_invoices(self) -> None:
		"""A receipt of an invoiced order takes the invoice rate before it is posted."""
		doc = self.doc
		if doc.is_return or not is_billed_by_qty() or not self.get_receipts_sharing_order_invoices():
			return

		bill_for_rejected = frappe.db.get_single_value(
			"Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"
		)
		if not set_amount_difference_with_purchase_invoice(
			doc, get_invoiced_qty_and_amount(doc.items, bill_for_rejected)
		):
			return

		set_valuation_rate(doc)
		if doc.subcontracting_receipt:
			adjust_incoming_rate_for_scr(frappe.get_doc("Subcontracting Receipt", doc.subcontracting_receipt))

	def update_landed_cost_of_other_order_receipts(self) -> None:
		"""A receipt takes invoices made against its order line from later receipts."""
		if self.doc.is_return or not is_billed_by_qty():
			return

		update_billing_status_from_one_split(self.get_receipts_sharing_order_invoices() - {self.doc.name})

	def get_receipts_sharing_order_invoices(self) -> set:
		"""Receipts on this receipt's order lines that have invoices made against the order."""
		po_details = list({item.purchase_order_item for item in self.doc.items if item.purchase_order_item})
		invoiced_po_details = list(get_po_invoices(po_details)) if po_details else []
		if not invoiced_po_details:
			return set()

		return {pr_item.parent for pr_item in get_purchase_receipts_against_po_details(invoiced_po_details)}


def update_billing_status_from_one_split(receipts: set, update_modified: bool = True) -> None:
	"""Refresh the billing % and invoice rate of receipts, with the invoices spread over them once."""
	if not receipts:
		return

	pr_docs = frappe.get_docs("Purchase Receipt", {"name": ("in", list(receipts))})
	billing_data = get_receipt_billing_data(
		[item for pr_doc in pr_docs for item in pr_doc.items],
		frappe.db.get_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"),
	)
	for pr_doc in pr_docs:
		update_billing_percentage(
			pr_doc,
			update_modified=update_modified,
			adjust_incoming_rate=True,
			billing_data=billing_data,
			is_refresh=True,
		)


def update_billed_amount_based_on_po(po_details: list, update_modified: bool = True, pr_doc=None) -> list:
	pr_details, allocated_amounts = get_billed_amounts_based_on_po(po_details)
	updated_pr = []
	for pr_item in pr_details:
		billed_amt_against_pr = allocated_amounts[pr_item.name]

		if pr_item.billed_amt != billed_amt_against_pr:
			# update existing doc if possible
			if pr_doc and pr_item.parent == pr_doc.name:
				pr_item = next((item for item in pr_doc.items if item.name == pr_item.name), None)
				pr_item.db_set("billed_amt", billed_amt_against_pr, update_modified=update_modified)

			else:
				frappe.db.set_value(
					"Purchase Receipt Item",
					pr_item.name,
					"billed_amt",
					billed_amt_against_pr,
					update_modified=update_modified,
				)

			updated_pr.append(pr_item.parent)

	return updated_pr


def get_billed_amounts_based_on_po(po_details: list) -> tuple[list, dict]:
	"""Receipt rows on the order lines, and the billed amount of each row."""
	po_billed_amt_details = get_billed_amount_against_po(po_details)

	# Get all Purchase Receipt Item rows against the Purchase Order Items
	pr_details = get_purchase_receipts_against_po_details(po_details)

	pr_items = [pr_detail.name for pr_detail in pr_details]
	pr_items_billed_amount = get_billed_amount_against_pr(pr_items)
	set_qty_and_amount_net_of_returns(pr_details)

	return pr_details, get_billed_amounts(pr_details, po_billed_amt_details, pr_items_billed_amount)


def get_billed_amounts(pr_details, po_billed_amt_details, pr_items_billed_amount):
	billed_amounts = {}
	for pr_item in pr_details:
		billed_amt_against_po, billed_qty_against_po = 0, 0
		if billed_details := po_billed_amt_details.get(pr_item.purchase_order_item):
			billed_amt_against_po = flt(billed_details["billed_amt"])
			billed_qty_against_po = flt(billed_details["billed_qty"])

		# Get billed amount directly against Purchase Receipt
		billed_amt_against_pr = flt(pr_items_billed_amount.get(pr_item.name, 0))

		# Distribute billed amount directly against PO between PRs based on FIFO
		if billed_amt_against_po and billed_amt_against_pr < pr_item.net_amount:
			if (
				not billed_amt_against_pr
				and billed_qty_against_po
				and billed_qty_against_po > pr_item.net_qty
			):
				billed_amt_against_pr = flt(flt(billed_amt_against_po) * flt(pr_item.net_qty)) / flt(
					billed_qty_against_po
				)

				# Deduct the amount and qty consumed by this PR so that the next PR
				# against the same PO Item does not get billed for the same amount again.
				po_billed_amt_details[pr_item.purchase_order_item]["billed_amt"] = (
					billed_amt_against_po - billed_amt_against_pr
				)
				po_billed_amt_details[pr_item.purchase_order_item]["billed_qty"] = (
					billed_qty_against_po - pr_item.net_qty
				)
			else:
				pending_to_bill = flt(pr_item.net_amount) - billed_amt_against_pr
				consumed_amt_against_po = min(pending_to_bill, billed_amt_against_po)
				billed_amt_against_pr += consumed_amt_against_po

				po_billed_amt_details[pr_item.purchase_order_item]["billed_amt"] = (
					billed_amt_against_po - consumed_amt_against_po
				)
				po_billed_amt_details[pr_item.purchase_order_item]["billed_qty"] = billed_qty_against_po * (
					1 - consumed_amt_against_po / billed_amt_against_po
				)

		billed_amounts[pr_item.name] = billed_amt_against_pr

	return billed_amounts


def set_qty_and_amount_net_of_returns(pr_details: list) -> None:
	returned_qty_map = {}
	if not frappe.db.get_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"):
		returned_qty_map = get_item_wise_returned_qty([pr_detail.name for pr_detail in pr_details])

	for pr_detail in pr_details:
		returned_qty = flt(returned_qty_map.get(pr_detail.name))
		pr_detail.net_qty = flt(pr_detail.qty) - returned_qty
		pr_detail.net_amount = flt(pr_detail.amount) - returned_qty * flt(pr_detail.rate)


def get_purchase_receipts_against_po_details(po_details: list) -> list[dict]:
	# Get Purchase Receipts against Purchase Order Items

	purchase_receipt = frappe.qb.DocType("Purchase Receipt")
	purchase_receipt_item = frappe.qb.DocType("Purchase Receipt Item")

	query = (
		frappe.qb.from_(purchase_receipt)
		.inner_join(purchase_receipt_item)
		.on(purchase_receipt.name == purchase_receipt_item.parent)
		.select(
			purchase_receipt_item.name,
			purchase_receipt_item.qty,
			purchase_receipt_item.rejected_qty,
			purchase_receipt_item.conversion_factor,
			purchase_receipt_item.parent,
			purchase_receipt_item.amount,
			purchase_receipt_item.rate,
			purchase_receipt_item.billed_amt,
			purchase_receipt_item.purchase_order_item,
			purchase_receipt_item.purchase_invoice_item,
		)
		.where(
			(purchase_receipt_item.purchase_order_item.isin(po_details))
			& (purchase_receipt.docstatus == 1)
			& (purchase_receipt.is_return == 0)
		)
		.orderby(CombineDatetime(purchase_receipt.posting_date, purchase_receipt.posting_time))
		.orderby(purchase_receipt.name)
		.orderby(purchase_receipt_item.idx)
	)

	return query.run(as_dict=True)


def get_billed_amount_against_pr(pr_items: list) -> dict:
	"""Billed amount directly against Purchase Receipt; debit notes that do not update the receipt are left out."""
	if not pr_items:
		return {}

	purchase_invoice = frappe.qb.DocType("Purchase Invoice")
	purchase_invoice_item = frappe.qb.DocType("Purchase Invoice Item")

	query = (
		frappe.qb.from_(purchase_invoice_item)
		.inner_join(purchase_invoice)
		.on(purchase_invoice_item.parent == purchase_invoice.name)
		.select(fn.Sum(purchase_invoice_item.amount).as_("billed_amt"), purchase_invoice_item.pr_detail)
		.where(
			(purchase_invoice_item.pr_detail.isin(pr_items))
			& (purchase_invoice.docstatus == 1)
			& updates_receipt_billing(purchase_invoice)
		)
		.groupby(purchase_invoice_item.pr_detail)
	).run(as_dict=1)

	return {d.pr_detail: flt(d.billed_amt) for d in query}


def get_billed_amount_against_po(po_items: list) -> dict:
	"""Billed amount directly against Purchase Order; debit notes that do not update the receipt are left out."""
	if not po_items:
		return {}

	purchase_invoice = frappe.qb.DocType("Purchase Invoice")
	purchase_invoice_item = frappe.qb.DocType("Purchase Invoice Item")

	query = (
		frappe.qb.from_(purchase_invoice_item)
		.inner_join(purchase_invoice)
		.on(purchase_invoice_item.parent == purchase_invoice.name)
		.select(
			fn.Sum(purchase_invoice_item.amount).as_("billed_amt"),
			fn.Sum(purchase_invoice_item.qty).as_("qty"),
			purchase_invoice_item.po_detail,
		)
		.where(
			(purchase_invoice_item.po_detail.isin(po_items))
			& (purchase_invoice.docstatus == 1)
			& (purchase_invoice_item.pr_detail.isnull())
			& (purchase_invoice.update_stock == 0)
			& updates_receipt_billing(purchase_invoice)
		)
		.groupby(purchase_invoice_item.po_detail)
	).run(as_dict=1)

	return {d.po_detail: {"billed_amt": flt(d.billed_amt), "billed_qty": flt(d.qty)} for d in query}


def update_billing_percentage(
	pr_doc,
	update_modified: bool = True,
	adjust_incoming_rate: bool = False,
	billing_data: frappe._dict | None = None,
	is_refresh: bool = False,
	validate_over_billing: bool = True,
) -> None:
	"""`billing_data` from get_receipt_billing_data lets receipts on one order line share one fetch.
	A refresh leaves the receipt alone when its billing % did not move.
	Repair patches turn off `validate_over_billing`, so receipts billed over their allowance do not stop them."""
	if billing_data is None and is_billed_by_qty():
		billing_data = get_receipt_billing_data(
			pr_doc.items,
			frappe.db.get_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"),
		)

	percent_billed = get_percent_billed(pr_doc, billing_data, validate_over_billing)
	precision = pr_doc.precision("per_billed")
	if not is_refresh or flt(percent_billed, precision) != flt(pr_doc.per_billed, precision):
		pr_doc.db_set("per_billed", percent_billed)
		if update_modified:
			pr_doc.set_status(update=True)
			pr_doc.notify_update()

	if adjust_incoming_rate:
		changed_rows = set_amount_difference_with_purchase_invoice(pr_doc, billing_data.invoiced)
		if changed_rows:
			adjust_incoming_rate_for_pr(pr_doc)
			repost_returns(changed_rows, pr_doc.company)


def get_percent_billed(
	pr_doc, billing_data: frappe._dict | None, validate_over_billing: bool = True
) -> float:
	"""Billing by qty needs `billing_data` from get_receipt_billing_data."""
	bill_for_rejected = frappe.db.get_single_value(
		"Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"
	)
	items = get_items_to_bill(pr_doc)
	if is_billed_by_qty():
		return get_percent_billed_by_qty(pr_doc, items, bill_for_rejected, billing_data)

	return get_percent_billed_by_amount(pr_doc, items, bill_for_rejected, validate_over_billing)


def get_items_to_bill(pr_doc) -> list:
	"""Closed rows are left out, unless every row is closed."""
	return [item for item in pr_doc.items if not item.closed] or pr_doc.items


def get_receipt_billing_data(pr_items: list, bill_for_rejected: bool) -> frappe._dict:
	"""Invoice split and returned qty for a set of receipt rows, fetched once for all of them."""
	return frappe._dict(
		invoiced=get_invoiced_qty_and_amount(pr_items, bill_for_rejected),
		returned_qty=get_item_wise_returned_qty([item.name for item in pr_items]),
	)


def get_percent_billed_by_amount(
	pr_doc, items: list, bill_for_rejected: bool, validate_over_billing: bool
) -> float:
	over_billing_allowance, role_allowed_to_over_bill = frappe.get_single_value(
		"Accounts Settings", ["over_billing_allowance", "role_allowed_to_over_bill"]
	)

	total_amount, total_billed_amount = 0, 0
	item_wise_returned_qty = get_item_wise_returned_qty([item.name for item in pr_doc.items])

	for item in items:
		returned_qty = flt(item_wise_returned_qty.get(item.name))
		returned_amount = flt(returned_qty) * flt(item.rate)
		pending_amount = flt(item.amount) - returned_amount

		# When rejected qty is billable, its value is part of the billable base too
		rejected_amount = 0.0
		if bill_for_rejected:
			rejected_amount = flt(item.rejected_qty * item.rate, item.precision("amount"))
			pending_amount = flt(item.amount) + rejected_amount

		total_billable_amount = abs(flt(item.amount) + rejected_amount)
		if pending_amount > 0:
			total_billable_amount = pending_amount if item.billed_amt <= pending_amount else item.billed_amt

		total_amount += total_billable_amount
		total_billed_amount += abs(flt(item.billed_amt))

		if pr_doc.get("is_return") and not total_amount and total_billed_amount:
			total_amount = total_billed_amount

		amount = flt(item.amount) + rejected_amount

		if validate_over_billing and amount and item.billed_amt > amount:
			per_over_billed = flt(item.billed_amt / amount * 100 - 100, 2)
			if (
				per_over_billed > over_billing_allowance
				and role_allowed_to_over_bill not in frappe.get_roles()
			):
				frappe.throw(
					_("Over Billing Allowance exceeded for Purchase Receipt Item {0} ({1}) by {2}%").format(
						item.name,
						frappe.bold(item.item_code),
						flt(per_over_billed - over_billing_allowance, 2),
					)
				)

	return round(100 * (total_billed_amount / (total_amount or 1)), 6)


def is_billed_by_qty() -> bool:
	"""Invoice-rate landed cost leaves qty as the only stable measure of billing."""
	return bool(
		frappe.db.get_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate")
	)


def get_percent_billed_by_qty(
	pr_doc, items: list, bill_for_rejected: bool, billing_data: frappe._dict
) -> float:
	billable_qty = get_billable_qty_by_row(items, billing_data.returned_qty, bill_for_rejected)
	return get_qty_based_percent_billed(items, billable_qty, get_invoiced_qty(pr_doc, billing_data.invoiced))


def get_qty_based_percent_billed(items: list, billable_qty: dict, invoiced_qty: dict) -> float:
	"""Share of each row's billable qty that is invoiced, weighted by the row's value, or by qty when no row has one."""
	weigh_by_value = any(flt(item.rate) for item in items)

	total_weight, billed_weight = 0.0, 0.0
	for item in items:
		qty = flt(billable_qty.get(item.name))
		if not qty:
			continue

		weight = abs(qty * flt(item.rate)) if weigh_by_value else abs(qty)
		total_weight += weight
		billed_weight += weight * min(flt(invoiced_qty.get(item.name)) / qty, 1)

	return round(100 * (billed_weight / (total_weight or 1)), 6)


def get_billable_qty_by_row(items: list, returned_qty: dict, bill_for_rejected: bool) -> dict:
	"""Qty left to bill per row; a receipt returned in full is measured against what it received."""
	billable_qty = {
		item.name: get_billable_qty(item, returned_qty.get(item.name), bill_for_rejected) for item in items
	}
	if any(qty > 0 for qty in billable_qty.values()):
		return billable_qty

	return {item.name: flt(item.qty) for item in items}


def get_billable_qty(item, returned_qty: float | None, bill_for_rejected: bool) -> float:
	if bill_for_rejected:
		return flt(item.qty) + flt(item.rejected_qty)

	return flt(item.qty) - flt(returned_qty)


def get_invoiced_qty(pr_doc, invoiced: dict) -> dict:
	"""Invoiced qty of this receipt's rows; `invoiced` can hold rows of other receipts too."""
	return {
		item.name: flt(item.qty) if item.purchase_invoice_item else invoiced[item.name].qty
		for item in pr_doc.items
		if item.purchase_invoice_item or item.name in invoiced
	}


def get_invoiced_qty_and_amount(pr_items: list, bill_for_rejected: bool) -> dict:
	"""Invoiced qty and base amount per Purchase Receipt Item, direct and through the Purchase Order."""
	billed = get_billed_qty_amount_against_purchase_receipt([item.name for item in pr_items])
	invoiced = {
		pr_detail: frappe._dict(qty=flt(row["qty"]), amount=flt(row["amount"]))
		for pr_detail, row in billed.items()
	}

	po_details = list({item.purchase_order_item for item in pr_items if item.purchase_order_item})
	po_invoice_share = get_po_invoice_share(po_details, bill_for_rejected) if po_details else {}

	for item in pr_items:
		share = po_invoice_share.get(item.name)
		# a receipt made from an invoice is already at its rate, unless the user changed the rate
		if not share or (item.purchase_invoice_item and item.net_rate == share.net_rate):
			continue

		row = invoiced.setdefault(item.name, frappe._dict(qty=0.0, amount=0.0))
		row.qty += share.qty
		row.amount += share.amount

	return invoiced


def get_po_invoice_share(po_details: list, bill_for_rejected: bool) -> dict:
	"""Split invoices made against the Purchase Order over its receipts, oldest invoice to oldest receipt."""
	po_invoices = get_po_invoices(po_details)

	pr_items = get_purchase_receipts_against_po_details(po_details)
	pr_item_names = [pr_item.name for pr_item in pr_items]
	billed_against_pr = get_billed_qty_amount_against_purchase_receipt(pr_item_names)
	returned_qty = get_item_wise_returned_qty(pr_item_names)

	share = {}
	# a receipt made from an invoice takes the qty of its own invoice row first
	for pr_item in sorted(pr_items, key=lambda row: not row.purchase_invoice_item):
		direct_qty = flt(billed_against_pr.get(pr_item.name, {}).get("qty"))
		billable_qty = get_billable_qty(pr_item, returned_qty.get(pr_item.name), bill_for_rejected)
		invoices = po_invoices.get(pr_item.purchase_order_item, [])
		if pr_item.purchase_invoice_item:
			invoices = [invoice for invoice in invoices if invoice.name == pr_item.purchase_invoice_item]
		conversion_factor = flt(pr_item.conversion_factor) or 1
		taken = take_from_invoices(invoices, (billable_qty - direct_qty) * conversion_factor)
		taken.qty /= conversion_factor
		share[pr_item.name] = taken

	return share


def take_from_invoices(invoices: list, pending_qty: float) -> frappe._dict:
	"""Take stock qty from the oldest invoices first, each at its own rate."""
	taken = frappe._dict(qty=0.0, amount=0.0, net_rate=None)
	for invoice in invoices:
		qty = min(invoice.qty, pending_qty - taken.qty)
		# unit conversion can leave a float residue
		if flt(qty, 6) <= 0:
			continue

		amount = invoice.amount * qty / invoice.qty
		invoice.qty -= qty
		invoice.amount -= amount
		taken.qty += qty
		taken.amount += amount
		taken.net_rate = invoice.net_rate

	return taken


def get_po_invoices(po_details: list) -> dict:
	"""Net stock qty and base amount of each invoice row made against the Purchase Order, oldest first.
	Debit note rows net against the row they return; notes that do not update receipt billing are left out."""
	purchase_invoice = frappe.qb.DocType("Purchase Invoice")
	purchase_invoice_item = frappe.qb.DocType("Purchase Invoice Item")

	rows = (
		frappe.qb.from_(purchase_invoice_item)
		.inner_join(purchase_invoice)
		.on(purchase_invoice_item.parent == purchase_invoice.name)
		.select(
			purchase_invoice_item.name,
			purchase_invoice_item.po_detail,
			purchase_invoice_item.qty,
			purchase_invoice_item.conversion_factor,
			purchase_invoice_item.net_rate,
			purchase_invoice_item.base_net_amount,
			purchase_invoice_item.purchase_invoice_item,
			purchase_invoice.is_return,
		)
		.where(
			(purchase_invoice_item.po_detail.isin(po_details))
			& ((purchase_invoice_item.pr_detail.isnull()) | (purchase_invoice_item.pr_detail == ""))
			& (purchase_invoice.docstatus == 1)
			& (purchase_invoice.update_stock == 0)
			& updates_receipt_billing(purchase_invoice)
		)
		.orderby(CombineDatetime(purchase_invoice.posting_date, purchase_invoice.posting_time))
		.orderby(purchase_invoice.name)
		.orderby(purchase_invoice_item.idx)
	).run(as_dict=True)

	po_invoices = {}
	for row in rows:
		invoice_row = row.purchase_invoice_item if row.is_return else row.name
		invoices = po_invoices.setdefault(row.po_detail, {})
		invoice = invoices.setdefault(
			invoice_row, frappe._dict(name=invoice_row, net_rate=row.net_rate, qty=0.0, amount=0.0)
		)
		invoice.qty += flt(row.qty) * (flt(row.conversion_factor) or 1)
		invoice.amount += flt(row.base_net_amount)

	for invoices in po_invoices.values():
		for invoice in invoices.values():
			# drop float residue of a row that its debit notes took back
			if not flt(invoice.qty, 6):
				invoice.qty = 0.0

	return {
		po_detail: get_open_invoices(list(invoices.values())) for po_detail, invoices in po_invoices.items()
	}


def get_open_invoices(invoices: list) -> list:
	"""Debit notes without an invoice row of their own take qty back from the newest rows first, at their own rate."""
	open_invoices = [invoice for invoice in invoices if invoice.qty > 0]
	qty_to_take_back = -sum(invoice.qty for invoice in invoices if invoice.qty < 0)
	amount_to_take_back = -sum(invoice.amount for invoice in invoices if invoice.qty < 0)

	for invoice in reversed(open_invoices):
		qty = min(invoice.qty, qty_to_take_back)
		if qty <= 0:
			break

		amount = amount_to_take_back * qty / qty_to_take_back
		invoice.qty -= qty
		invoice.amount -= amount
		qty_to_take_back -= qty
		amount_to_take_back -= amount

	return keep_value_of_emptied_invoices(invoices)


def keep_value_of_emptied_invoices(invoices: list) -> list:
	"""A row returned in full at another rate leaves value behind; the newest remaining row keeps it."""
	remaining = [invoice for invoice in invoices if invoice.qty > 0]
	leftover = sum(invoice.amount for invoice in invoices if invoice.qty == 0)
	if remaining and leftover:
		remaining[-1].amount += leftover

	return remaining


def get_invoiced_qty_against_po_items(po_items: list) -> dict:
	"""Invoiced qty per Purchase Order Item, leaving out returns that do not touch the order."""
	purchase_invoice = frappe.qb.DocType("Purchase Invoice")
	purchase_invoice_item = frappe.qb.DocType("Purchase Invoice Item")
	purchase_order_item = frappe.qb.DocType("Purchase Order Item")

	query = (
		frappe.qb.from_(purchase_invoice_item)
		.inner_join(purchase_invoice)
		.on(purchase_invoice_item.parent == purchase_invoice.name)
		.inner_join(purchase_order_item)
		.on(purchase_order_item.name == purchase_invoice_item.po_detail)
		.select(
			purchase_order_item.name,
			fn.Sum(purchase_invoice_item.qty * purchase_invoice_item.conversion_factor)
			/ purchase_order_item.conversion_factor,
		)
		.where(
			(purchase_order_item.name.isin(po_items))
			& (purchase_invoice.docstatus == 1)
			& (
				(purchase_invoice.is_return == 0)
				| (purchase_invoice.update_billed_amount_in_purchase_order == 1)
			)
		)
		.groupby(purchase_order_item.name)
	)

	return frappe._dict(query.run())


def set_amount_difference_with_purchase_invoice(pr_doc, invoiced: dict) -> list[str]:
	"""Store each row's gap to its invoiced value; returns the rows that moved."""
	is_internal_transfer = pr_doc.is_internal_transfer()
	changed_rows = []
	for item in get_items_to_bill(pr_doc):
		adjusted_amt = 0.0
		row = invoiced.get(item.name)
		# assets and internal transfers keep their own value
		if row and row.qty and not (item.is_fixed_asset or is_internal_transfer):
			adjusted_amt = flt(row.amount / row.qty) * flt(item.qty) - flt(item.base_net_amount)

		adjusted_amt = flt(adjusted_amt, item.precision("amount"))
		if adjusted_amt == flt(item.amount_difference_with_purchase_invoice, item.precision("amount")):
			continue

		item.db_set("amount_difference_with_purchase_invoice", adjusted_amt, update_modified=False)
		changed_rows.append(item.name)

	return changed_rows


def get_returned_amounts_at_invoice_rate(pr_doc) -> dict:
	"""Amount of each return row at the invoice rate of its received row, if an invoice or a debit note changed its rate."""
	if not pr_doc.is_return or pr_doc.is_internal_transfer():
		return {}

	returned_rows = [item.purchase_receipt_item for item in pr_doc.items if item.purchase_receipt_item]
	received_rows = frappe.get_all(
		"Purchase Receipt Item",
		filters={
			"name": ["in", returned_rows],
			"stock_qty": ["!=", 0],
		},
		fields=[
			"name",
			"qty",
			"conversion_factor",
			"stock_qty",
			"base_net_amount",
			"amount_difference_with_purchase_invoice",
		],
	)
	received_rows = {row.name: row for row in received_rows}

	amounts = {}
	for item in pr_doc.items:
		received_row = received_rows.get(item.purchase_receipt_item)
		if (
			received_row
			and (
				received_row.amount_difference_with_purchase_invoice
				or item.amount_difference_with_purchase_invoice
			)
			and is_posted_at_received_rate(item, pr_doc.company)
		):
			invoiced_amount = (
				received_row.base_net_amount + received_row.amount_difference_with_purchase_invoice
			)
			amounts[item.name] = invoiced_amount * get_returned_share(item, received_row)

	return amounts


def get_returned_share(return_row, received_row) -> float:
	"""By unrounded qty, as invoices bill it. Rows in the stock UOM and rejected stock count by rounded stock qty."""
	is_in_stock_uom = 1 in (return_row.conversion_factor, received_row.conversion_factor)
	if is_in_stock_uom or return_row.return_qty_from_rejected_warehouse:
		return return_row.stock_qty / received_row.stock_qty

	return (return_row.qty * return_row.conversion_factor) / (
		received_row.qty * received_row.conversion_factor
	)


def get_returned_invoice_amounts(pr_doc) -> dict:
	"""Amount that each return row sends back, less its own Amount Difference with Purchase Invoice."""
	amounts = get_returned_amounts_without_debit_notes(pr_doc)
	debit_notes = get_debit_notes_of_returns(list(amounts))
	return {
		item.name: get_debited_amount(item, amounts[item.name], debit_notes.get(item.name))
		- flt(item.amount_difference_with_purchase_invoice)
		for item in pr_doc.items
		if item.name in amounts
	}


def get_debited_amount(return_row, amount: float, debit_notes) -> float:
	"""The qty on the debit notes follows those notes, the rest follows the amount without them."""
	if not debit_notes or not debit_notes.qty:
		return amount

	returned_qty = return_row.qty * return_row.conversion_factor
	# both quantities are negative
	debited_qty = max(debit_notes.qty, returned_qty)
	return amount * (1 - debited_qty / returned_qty) + debit_notes.amount * debited_qty / debit_notes.qty


def get_rejected_stock_amount(item, stock_value_differences: dict) -> float:
	"""Value of the rejected stock of a row that its ledger entry adds to the row's amount."""
	if not item.rejected_qty or not frappe.db.get_single_value(
		"Buying Settings", "set_valuation_rate_for_rejected_materials"
	):
		return 0.0

	amount = flt(stock_value_differences.get((item.name, item.rejected_warehouse)))
	if not flt(item.qty):
		# Valuation charges are in the rejected stock value; the tax accounts are credited for them.
		amount -= flt(item.item_tax_amount)

	return amount


def get_returned_amounts_without_debit_notes(pr_doc) -> dict:
	"""Full amount of the return rows that an invoice or a debit note of their own gives another rate."""
	if not pr_doc.is_return or pr_doc.is_internal_transfer():
		return {}

	own_amounts = {
		item.name: item.base_net_amount
		for item in pr_doc.items
		if item.amount_difference_with_purchase_invoice and is_posted_at_received_rate(item, pr_doc.company)
	}
	return own_amounts | get_returned_amounts_at_invoice_rate(pr_doc)


def get_debit_notes_of_returns(return_rows: list[str], with_note: str = "", without_note: str = "") -> dict:
	"""Unrounded stock qty and amount on the submitted debit notes of each return row, both negative."""
	if not return_rows:
		return {}

	invoice_item = frappe.qb.DocType("Purchase Invoice Item")
	rows = (
		frappe.qb.from_(invoice_item)
		.select(
			invoice_item.pr_detail,
			fn.Sum(invoice_item.qty * invoice_item.conversion_factor).as_("qty"),
			fn.Sum(invoice_item.base_net_amount).as_("amount"),
		)
		.where(
			invoice_item.pr_detail.isin(return_rows)
			& ((invoice_item.docstatus == 1) | (invoice_item.parent == with_note))
			& (invoice_item.parent != without_note)
		)
		.groupby(invoice_item.pr_detail)
		.run(as_dict=True)
	)
	return {row.pr_detail: row for row in rows}


def is_posted_at_received_rate(item, company: str) -> bool:
	"""Whether the ledger entry of a return row without a debit note follows the rate of its received row."""
	return bool(
		flt(item.stock_qty)
		and is_perpetual_inventory_enabled(company)
		and frappe.get_cached_value("Item", item.item_code, "is_stock_item")
		and not is_rejected_without_invoice_rate(item, company)
	)


def is_rejected_without_invoice_rate(item, company: str) -> bool:
	"""Rejected stock does not take the invoice rate at Standard Cost, or if the settings give it no value."""
	return bool(item.return_qty_from_rejected_warehouse) and (
		not frappe.db.get_single_value("Buying Settings", "set_valuation_rate_for_rejected_materials")
		or get_valuation_method(item.item_code, company) == "Standard Cost"
	)


def get_billed_qty_amount_against_purchase_receipt(pr_names: list) -> dict:
	if not pr_names:
		return frappe._dict()

	parent_table = frappe.qb.DocType("Purchase Invoice")
	table = frappe.qb.DocType("Purchase Invoice Item")
	is_debit_note = is_invoice_debit_note(parent_table, table)
	query = (
		frappe.qb.from_(parent_table)
		.inner_join(table)
		.on(parent_table.name == table.parent)
		.select(
			table.pr_detail,
			fn.Sum(table.base_net_amount).as_("amount"),
			fn.Sum(Case().when(is_debit_note, 0).else_(table.qty)).as_("qty"),
			fn.Sum(Case().when(is_debit_note, -table.qty).else_(0)).as_("debit_note_qty"),
		)
		.where(
			(table.pr_detail.isin(pr_names)) & (table.docstatus == 1) & updates_receipt_billing(parent_table)
		)
		.groupby(table.pr_detail)
	)
	invoice_data = query.run(as_dict=1)

	billed_qty_amt = frappe._dict(
		(row.pr_detail, {"amount": flt(row.amount), "qty": flt(row.qty)}) for row in invoice_data
	)
	debit_note_qty = {row.pr_detail: flt(row.debit_note_qty) for row in invoice_data if row.debit_note_qty}
	if debit_note_qty:
		returned_qty = get_returned_qty_left_for_invoice_debit_notes(list(debit_note_qty))
		for pr_detail, qty in debit_note_qty.items():
			billed = billed_qty_amt[pr_detail]
			billed["qty"] -= min(qty, flt(returned_qty.get(pr_detail)))
			# drop float residue, keep every other qty exact
			if not flt(billed["qty"], 9):
				billed["qty"] = 0

	return billed_qty_amt


def updates_receipt_billing(invoice):
	"""Invoices that count as billing of a receipt: debit notes count only with Update Billed Amount in Purchase Receipt."""
	return (invoice.is_return == 0) | (invoice.update_billed_amount_in_purchase_receipt == 1)


def is_invoice_debit_note(invoice, invoice_item):
	return (
		(invoice.is_return == 1)
		& (invoice.update_stock == 0)
		& invoice_item.purchase_invoice_item.isnotnull()
		& (invoice_item.purchase_invoice_item != "")
	)


def get_returned_receipts_with_invoice_debit_notes(return_receipts: list | set) -> list:
	if not return_receipts:
		return []

	receipt = frappe.qb.DocType("Purchase Receipt")
	return_item = frappe.qb.DocType("Purchase Receipt Item")
	invoice = frappe.qb.DocType("Purchase Invoice")
	invoice_item = frappe.qb.DocType("Purchase Invoice Item")
	return (
		frappe.qb.from_(receipt)
		.inner_join(return_item)
		.on(return_item.parent == receipt.name)
		.inner_join(invoice_item)
		.on(invoice_item.pr_detail == return_item.purchase_receipt_item)
		.inner_join(invoice)
		.on(invoice.name == invoice_item.parent)
		.select(receipt.return_against)
		.distinct()
		.where(
			(receipt.name.isin(list(return_receipts)))
			& (receipt.is_return == 1)
			& (return_item.purchase_receipt_item != "")
			& (invoice_item.docstatus == 1)
			& is_invoice_debit_note(invoice, invoice_item)
		)
		.run(pluck=True)
	)


def get_returned_qty_left_for_invoice_debit_notes(pr_names: list) -> dict:
	receipt = frappe.qb.DocType("Purchase Receipt")
	return_item = frappe.qb.DocType("Purchase Receipt Item")
	receipt_item = frappe.qb.DocType("Purchase Receipt Item").as_("receipt_item")
	invoice_item = frappe.qb.DocType("Purchase Invoice Item")
	billed_on_returns = frappe._dict(
		frappe.qb.from_(invoice_item)
		.inner_join(return_item)
		.on(return_item.name == invoice_item.pr_detail)
		.inner_join(receipt)
		.on(receipt.name == return_item.parent)
		.inner_join(receipt_item)
		.on(receipt_item.name == return_item.purchase_receipt_item)
		.select(
			return_item.purchase_receipt_item,
			fn.Sum(fn.Abs(invoice_item.qty) * invoice_item.conversion_factor)
			/ receipt_item.conversion_factor,
		)
		.where(
			(return_item.purchase_receipt_item.isin(pr_names))
			& (receipt.is_return == 1)
			& (receipt.docstatus == 1)
			& (return_item.return_qty_from_rejected_warehouse == 0)
			& (invoice_item.docstatus == 1)
		)
		.groupby(return_item.purchase_receipt_item, receipt_item.conversion_factor)
		.run()
	)

	return {
		pr_detail: max(flt(qty) - flt(billed_on_returns.get(pr_detail)), 0)
		for pr_detail, qty in get_item_wise_returned_qty(pr_names).items()
	}


def set_valuation_rate(doc) -> None:
	doc.update_valuation_rate(reset_outgoing_rate=False)

	for item in doc.get("items"):
		item.db_update()


def adjust_incoming_rate_for_pr(doc) -> None:
	set_valuation_rate(doc)

	if doc.doctype == "Purchase Receipt":
		doc.enable_recalculate_rate_in_sles()

	doc.repost_future_sle_and_gle(force=True)

	if doc.get("subcontracting_receipt"):
		adjust_incoming_rate_for_scr(frappe.get_doc("Subcontracting Receipt", doc.subcontracting_receipt))


def repost_returns(received_rows: list[str], company: str) -> None:
	"""The repost of a receipt can miss its returns, such as those of Standard Cost items or from another warehouse."""
	from erpnext.controllers.stock_controller import create_accounting_repost_entry

	returned_rows = frappe.get_all(
		"Purchase Receipt Item",
		filters={"purchase_receipt_item": ["in", received_rows], "docstatus": 1},
		fields=[
			"name",
			"parent",
			"item_code",
			"qty",
			"conversion_factor",
			"stock_qty",
			"base_net_amount",
			"amount_difference_with_purchase_invoice",
			"return_qty_from_rejected_warehouse",
		],
	)
	debit_notes = get_debit_notes_of_returns([row.name for row in returned_rows])
	returns = {
		row.parent
		for row in returned_rows
		if is_posted_at_received_rate(row, company)
		and not is_posted_at_debit_notes(row, debit_notes.get(row.name))
	}
	for name in sorted(returns):
		create_accounting_repost_entry("Purchase Receipt", name)


def is_posted_at_debit_notes(return_row, debit_notes) -> bool:
	"""Whether debit notes cover exactly the qty and amount of a return row, so an invoice does not change it."""
	if not debit_notes:
		return False

	precision = frappe.get_precision("Purchase Receipt Item", "base_net_amount")
	returned_qty = return_row.qty * return_row.conversion_factor
	amount = return_row.base_net_amount + return_row.amount_difference_with_purchase_invoice
	# more debited than returned is posted in proportion; 9 decimals drop only the float residue
	return flt(debit_notes.qty - returned_qty, 9) == 0 and (
		flt(amount, precision) == flt(debit_notes.amount, precision)
	)


def repost_debited_returns(debit_note) -> None:
	"""A debit note replaces the rate that its qty of the return was posted at."""
	from erpnext.controllers.stock_controller import create_accounting_repost_entry

	receipts = [item.purchase_receipt for item in debit_note.items if item.pr_detail]
	returns = frappe.get_all(
		"Purchase Receipt", filters={"name": ["in", receipts], "is_return": 1}, pluck="name", order_by="name"
	)
	for name in returns:
		if is_return_amount_changed(frappe.get_lazy_doc("Purchase Receipt", name), debit_note):
			create_accounting_repost_entry("Purchase Receipt", name)


def is_return_amount_changed(pr_doc, debit_note) -> bool:
	"""Whether the submission or cancellation of a debit note changes the posted amount of a return row."""
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import get_stock_value_differences

	amounts = get_returned_amounts_without_debit_notes(pr_doc)
	debit_notes_by_state = (
		get_debit_notes_of_returns(list(amounts), without_note=debit_note.name),
		get_debit_notes_of_returns(list(amounts), with_note=debit_note.name),
	)
	stock_value_differences = get_stock_value_differences(pr_doc.name)
	for item in pr_doc.items:
		if item.name not in amounts:
			continue

		rejected_amount = get_rejected_stock_amount(item, stock_value_differences)
		# rounded once, with the amounts that the ledger entry adds
		amount_without_note, amount_with_note = (
			flt(
				get_debited_amount(item, amounts[item.name], debit_notes.get(item.name))
				- flt(item.amount_difference_with_purchase_invoice)
				+ rejected_amount,
				item.precision("base_net_amount"),
			)
			for debit_notes in debit_notes_by_state
		)
		if amount_without_note != amount_with_note:
			return True

	return False


def adjust_incoming_rate_for_scr(scr) -> None:
	"""Revalue the finished goods with the service's Amount Difference with Purchase Invoice."""
	scr.calculate_items_qty_and_amount()
	scr.db_update()
	for item in scr.items:
		item.db_update()

	scr.repost_future_sle_and_gle(force=True)


def get_item_wise_returned_qty(items: list) -> dict:
	"""Qty returned per Purchase Receipt Item, in the receipt row's UOM."""
	if not items:
		return frappe._dict()

	receipt = frappe.qb.DocType("Purchase Receipt")
	return_item = frappe.qb.DocType("Purchase Receipt Item")
	receipt_item = frappe.qb.DocType("Purchase Receipt Item").as_("receipt_item")

	return frappe._dict(
		frappe.qb.from_(return_item)
		.inner_join(receipt)
		.on(receipt.name == return_item.parent)
		.inner_join(receipt_item)
		.on(receipt_item.name == return_item.purchase_receipt_item)
		.select(
			return_item.purchase_receipt_item,
			fn.Sum(fn.Abs(return_item.qty) * return_item.conversion_factor) / receipt_item.conversion_factor,
		)
		.where(
			(receipt.docstatus == 1)
			& (receipt.is_return == 1)
			& (return_item.purchase_receipt_item.isin(items))
			& (return_item.return_qty_from_rejected_warehouse == 0)
		)
		.groupby(return_item.purchase_receipt_item, receipt_item.conversion_factor)
		.run()
	)
