# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Billing status tracking and return invoicing for Delivery Note."""

import frappe
from frappe import _
from frappe.desk.notifications import clear_doctype_notifications
from frappe.query_builder import Case
from frappe.query_builder.functions import Abs, IfNull, Sum
from frappe.utils import flt, get_link_to_form

from erpnext.controllers.item_close import validate_parent_reopen


class BillingStatusService:
	def __init__(self, doc):
		self.doc = doc

	def update_status(self, status: str) -> None:
		doc = self.doc

		if status != "Closed" and doc.status == "Closed":
			validate_parent_reopen(doc)

		doc.set_status(update=True, status=status)
		doc.notify_update()
		clear_doctype_notifications(doc)

	def update_billing_status(self, update_modified: bool = True) -> None:
		doc = self.doc
		updated_delivery_notes = [doc.name]
		if doc.is_return and doc.return_against:
			updated_delivery_notes.append(doc.return_against)

		so_details = []
		for d in doc.get("items"):
			if d.si_detail and not d.so_detail:
				d.db_set("billed_amt", d.amount, update_modified=update_modified)
			elif d.so_detail:
				so_details.append(d.so_detail)

		updated_delivery_notes += update_billed_amount_based_on_so(so_details, update_modified)

		updated_delivery_notes = set(updated_delivery_notes)
		for dn in updated_delivery_notes:
			dn_doc = doc if (dn == doc.name) else frappe.get_lazy_doc("Delivery Note", dn)
			update_dn_modified = update_modified and dn != doc.return_against
			dn_doc.update_billing_percentage(update_modified=update_dn_modified, reuse_doc=dn_doc is not doc)

		# Deliveries and returns of the same Sales Order row can shift which returns are settled.
		update_billing_percentage_of_returns(updated_delivery_notes, already_updated=updated_delivery_notes)

		doc.load_from_db()

	def make_return_invoice(self) -> None:
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_invoice

		creditable_qty = get_creditable_qty(self.doc)
		if not any(creditable_qty.values()):
			frappe.msgprint(_("No Credit Note was created because the returned items were not invoiced"))
			return

		try:
			return_invoice = make_sales_invoice(self.doc.name)
			return_invoice.is_return = True
			limit_to_creditable_qty(return_invoice, creditable_qty)
			return_invoice.save()
			return_invoice.submit()

			credit_note_link = frappe.utils.get_link_to_form("Sales Invoice", return_invoice.name)

			frappe.msgprint(_("Credit Note {0} has been created automatically").format(credit_note_link))
		except Exception:
			frappe.throw(
				_(
					"Could not create Credit Note automatically, please uncheck 'Issue Credit Note' and submit again"
				)
			)


def get_creditable_qty(return_doc, target_doc=None) -> dict:
	stock_qty = get_creditable_stock_qty(return_doc, target_doc)
	return {
		row.name: flt(stock_qty.get(row.name, 0) / (flt(row.conversion_factor) or 1), row.precision("qty"))
		for row in return_doc.items
	}


def get_creditable_stock_qty(return_doc, target_doc=None) -> dict:
	if isinstance(target_doc, str):
		target_doc = frappe.parse_json(target_doc)
	mapped = {}
	for row in (target_doc and target_doc.get("items")) or []:
		if (ref := row.get("dn_detail")) and flt(row.get("qty")) < 0:
			mapped[ref] = mapped.get(ref, 0) + abs(flt(row.get("qty"))) * (
				flt(row.get("conversion_factor")) or 1
			)
	return get_creditable_quantities(
		{return_doc.name: return_doc.return_against}, return_doc.items, mapped=mapped
	)


def get_creditable_quantities(originals: dict, rows: list, *, mapped=None, requested=None) -> dict:
	"""Load billing and settlement once for all returns on a Credit Note."""
	deliveries = list(set(originals.values()))
	original_rows = frappe.get_all(
		"Delivery Note Item",
		filters={"parent": ("in", deliveries)},
		fields=["name", "parent", "item_code", "idx"],
		order_by="idx",
	)
	if not original_rows:
		return {}

	billed = get_billed_stock_qty({row.name for row in original_rows})
	apply_earlier_credits(billed, original_rows, deliveries)
	settled_qty = get_settled_return_qty(deliveries)
	credited_stock_qty = get_credited_stock_qty([row.name for row in rows])
	creditable_qty = {}
	if mapped:
		# Reserve the stock already on the draft, including rows from other returns.
		dn = frappe.qb.DocType("Delivery Note")
		item = frappe.qb.DocType("Delivery Note Item")
		mapped_rows = (
			frappe.qb.from_(item)
			.join(dn)
			.on(dn.name == item.parent)
			.select(item.name, item.dn_detail, item.item_code)
			.where(item.name.isin(list(mapped)) & dn.return_against.isin(deliveries) & (dn.is_return == 1))
			.orderby(item.idx)
			.run(as_dict=True)
		)
		for previous in mapped_rows:
			sources = (
				[previous.dn_detail]
				if previous.dn_detail
				else [d.name for d in original_rows if d.item_code == previous.item_code]
			)
			take_credit(billed, sources, mapped[previous.name])
			credited_stock_qty[previous.name] = (
				credited_stock_qty.get(previous.name, 0) + mapped[previous.name]
			)

	for row in sorted(rows, key=lambda row: not row.dn_detail):
		sources = (
			[row.dn_detail]
			if row.dn_detail
			else [
				d.name
				for d in original_rows
				if d.parent == originals[row.parent] and d.item_code == row.item_code
			]
		)
		factor = flt(row.conversion_factor) or 1
		returned = abs(flt(row.stock_qty) or flt(row.qty) * factor)
		settled = flt(settled_qty.get(row.name)) * factor
		needed = max(returned - settled - flt(credited_stock_qty.get(row.name)), 0)
		if requested is not None:
			needed = min(needed, requested.get(row.name, 0))
		creditable_qty[row.name] = take_credit(billed, sources, needed)

	return creditable_qty


def validate_credit_of_returns(credit_note) -> None:
	"""Reject a credit note that credits more of a return Delivery Note than is still creditable.

	After a draft credit note was made, an invoice can deduct the same return or another credit
	note can credit it. Check again against the submitted documents.
	"""
	credit_rows = [row for row in credit_note.items if row.dn_detail and flt(row.qty) < 0]
	if not credit_rows:
		return

	originals = dict(
		frappe.get_all(
			"Delivery Note",
			filters={
				"name": ("in", list({row.delivery_note for row in credit_rows})),
				"is_return": 1,
				"return_against": ("is", "set"),
			},
			fields=["name", "return_against"],
			as_list=True,
		)
	)
	if not originals:
		return

	return_rows = frappe.get_all(
		"Delivery Note Item",
		filters={"parent": ("in", list(originals))},
		fields=[
			"name",
			"parent",
			"dn_detail",
			"item_code",
			"qty",
			"stock_qty",
			"stock_uom",
			"conversion_factor",
		],
		order_by="idx",
	)
	requested = {}
	first_row = {}
	for row in credit_rows:
		requested[row.dn_detail] = requested.get(row.dn_detail, 0) + abs(flt(row.stock_qty))
		first_row.setdefault(row.dn_detail, row.idx)
	creditable_qty = get_creditable_quantities(originals, return_rows, requested=requested)
	precision = frappe.get_precision("Sales Invoice Item", "stock_qty")
	for return_row in return_rows:
		credited = requested.get(return_row.name, 0)
		creditable = flt(creditable_qty.get(return_row.name))
		if flt(credited - creditable, precision) > 0:
			frappe.throw(
				_(
					"Row #{0}: Only {1} {2} of {3} returned in {4} can still be credited. Invoices or credit notes of {5} already cover the rest."
				).format(
					first_row[return_row.name],
					flt(creditable, precision),
					return_row.stock_uom,
					frappe.bold(return_row.item_code),
					get_link_to_form("Delivery Note", return_row.parent),
					get_link_to_form("Delivery Note", originals[return_row.parent]),
				)
			)


def take_credit(available: dict, sources: list, needed: float) -> float:
	taken = 0.0
	for source in sources:
		take = min(needed - taken, max(flt(available.get(source)), 0))
		available[source] = flt(available.get(source)) - take
		taken += take

	return taken


def apply_earlier_credits(available: dict, original_rows: list, deliveries: list) -> None:
	earlier_credits = get_earlier_credits(original_rows, deliveries)
	for earlier in earlier_credits:
		if earlier.dn_detail in available:
			take_credit(available, [earlier.dn_detail], earlier.stock_qty)

	for earlier in earlier_credits:
		if not earlier.dn_detail:
			sources = [
				d.name
				for d in original_rows
				if d.parent == earlier.return_against and d.item_code == earlier.item_code
			]
			take_credit(available, sources, earlier.stock_qty)


def get_billed_stock_qty(original_rows: set) -> dict:
	si = frappe.qb.DocType("Sales Invoice")
	sii = frappe.qb.DocType("Sales Invoice Item")
	invoiced = {
		row.dn_detail: row
		for row in (
			frappe.qb.from_(sii)
			.join(si)
			.on(si.name == sii.parent)
			.select(sii.dn_detail, Sum(sii.stock_qty).as_("stock_qty"), Sum(sii.amount).as_("amount"))
			.where(
				sii.dn_detail.isin(list(original_rows))
				& (sii.docstatus == 1)
				& ((si.is_return == 0) | (si.update_billed_amount_in_delivery_note == 1))
			)
			.groupby(sii.dn_detail)
		).run(as_dict=True)
	}

	billed_qty = {}
	for row in frappe.get_all(
		"Delivery Note Item",
		filters={"name": ("in", list(original_rows))},
		fields=["name", "billed_amt", "rate", "amount", "qty", "conversion_factor"],
	):
		factor = flt(row.conversion_factor) or 1
		billed_qty[row.name] = get_row_billed_qty(row, invoiced.get(row.name)) * factor

	return billed_qty


def get_row_billed_qty(row, invoiced) -> float:
	direct_qty = flt(invoiced.stock_qty) / (flt(row.conversion_factor) or 1) if invoiced else 0.0
	if not flt(row.rate):
		return direct_qty if invoiced else flt(row.qty)

	direct_amount = flt(invoiced.amount) if invoiced else 0.0
	order_billed_amount = max(flt(row.billed_amt) - direct_amount, 0.0)
	amount_left_for_order = flt(row.amount) - direct_amount
	if 0 < amount_left_for_order <= order_billed_amount:
		# The amount is rounded, so amount / rate can be less than the qty of a fully billed row.
		return max(flt(row.qty), direct_qty)

	return direct_qty + flt(order_billed_amount / flt(row.rate), 6)


def get_earlier_credits(original_rows: list, deliveries: list) -> list:
	"""Credits made from the returns of `original_rows`."""
	dn = frappe.qb.DocType("Delivery Note")
	dni = frappe.qb.DocType("Delivery Note Item")
	sii = frappe.qb.DocType("Sales Invoice Item")
	credits = (
		frappe.qb.from_(sii)
		.join(dni)
		.on(dni.name == sii.dn_detail)
		.join(dn)
		.on(dn.name == dni.parent)
		.select(
			dni.name,
			dn.return_against,
			dni.dn_detail,
			dni.item_code,
			Abs(Sum(sii.stock_qty)).as_("stock_qty"),
		)
		.where((dn.docstatus == 1) & (dn.is_return == 1) & (sii.docstatus == 1) & (sii.qty < 0))
		.groupby(dn.return_against, dni.name, dni.dn_detail, dni.item_code)
	)
	# An OR across both tables can cause a full table scan.
	# UNION lets each branch use its own index and removes overlapping matches.
	linked_to_rows = credits.where(dni.dn_detail.isin([row.name for row in original_rows]))
	against_deliveries = credits.where(dn.return_against.isin(deliveries))
	return linked_to_rows.union(against_deliveries).run(as_dict=True)


def get_settled_return_qty(delivery_note: str | list) -> dict[str, float]:
	"""Qty of each return row against `delivery_note` that its invoices already deducted.

	An invoice made from a Delivery Note or its Sales Order leaves out the returned qty. Once the
	original row is invoiced up to its net qty, these returns are settled and need no credit note.
	Earlier returns are settled first.
	"""
	deliveries = [delivery_note] if isinstance(delivery_note, str) else delivery_note
	dn = frappe.qb.DocType("Delivery Note")
	dn_item = frappe.qb.DocType("Delivery Note Item")
	return_rows = (
		frappe.qb.from_(dn_item)
		.join(dn)
		.on(dn.name == dn_item.parent)
		.select(dn_item.name, dn_item.dn_detail, dn_item.qty, dn_item.conversion_factor)
		.where(
			dn.return_against.isin(deliveries)
			& (dn.is_return == 1)
			& (dn.docstatus == 1)
			& (IfNull(dn_item.dn_detail, "") != "")
		)
		.orderby(dn.posting_date, dn.posting_time, dn.name)
		.run(as_dict=True)
	)
	if not return_rows:
		return {}

	original_rows = {
		row.name: row
		for row in frappe.get_all(
			"Delivery Note Item",
			filters={"parent": ("in", deliveries), "parenttype": "Delivery Note"},
			fields=["name", "qty", "conversion_factor", "so_detail", "si_detail"],
		)
	}
	so_details = {row.so_detail for row in original_rows.values() if row.so_detail}
	invoice_credits = {}
	invoiced_qty = get_invoiced_qty_against_dn(dn_details=list(original_rows))
	if so_details:
		invoiced_qty.update(get_invoiced_qty_based_on_so(so_details, invoice_credits))
	overbilled_qty = get_overbilled_qty_of_delivery_rows(so_details)
	credited_stock_qty = get_credited_stock_qty([row.name for row in return_rows])
	# A return row can use another UOM than its original row: compare qty in the original's UOM.
	# Credited qty needs no deduction, so only the rest of each return can be settled.
	for row in return_rows:
		original_factor = flt(original_rows[row.dn_detail].conversion_factor) or 1
		row.to_original_uom = (flt(row.conversion_factor) or 1) / original_factor
		returned = abs(flt(row.qty)) * row.to_original_uom
		credited = flt(credited_stock_qty.get(row.name)) / original_factor
		row.original_qty = max(returned - credited, 0)

	returned_qty = {}
	for row in return_rows:
		returned_qty[row.dn_detail] = flt(returned_qty.get(row.dn_detail)) + row.original_qty

	qty_precision = frappe.get_precision("Delivery Note Item", "qty")
	settleable_qty = {}
	for original, returned in returned_qty.items():
		returned = flt(returned, qty_precision)
		net_invoiced = flt(invoiced_qty.get(original))
		uninvoiced = flt(flt(original_rows[original].qty) - net_invoiced, qty_precision)
		# Until the net qty is fully invoiced, the next invoice still deducts the returns.
		if original_rows[original].si_detail:
			# Only a credit against the linked invoice can settle this return.
			factor = flt(original_rows[original].conversion_factor) or 1
			settleable_qty[original] = flt(invoice_credits.get(original, 0) / factor, qty_precision)
			continue
		fully_invoiced = returned >= uninvoiced
		settleable = max(min(returned, uninvoiced), 0) if fully_invoiced else 0
		# Billing of the Sales Order row above its net delivered qty covers returned qty.
		overbilled = flt(overbilled_qty.get(original))
		settleable_qty[original] = max(settleable - overbilled, 0)

	settled_qty = {}
	for row in return_rows:
		settled = min(row.original_qty, settleable_qty[row.dn_detail])
		settleable_qty[row.dn_detail] -= settled
		settled_qty[row.name] = flt(settled / row.to_original_uom, qty_precision)

	return settled_qty


def get_overbilled_qty_of_delivery_rows(so_details: set) -> dict[str, float]:
	"""Share the over-billed qty of each Sales Order row between its Delivery Note rows.

	Like billing against the Sales Order, it goes to the earliest deliveries first. Each row takes
	up to its returned qty that its own invoices did not bill.
	"""
	so_overbilled_stock_qty = get_so_overbilled_stock_qty(so_details)
	if not any(so_overbilled_stock_qty.values()):
		return {}

	dn = frappe.qb.DocType("Delivery Note")
	dn_item = frappe.qb.DocType("Delivery Note Item")
	delivery_rows = (
		frappe.qb.from_(dn_item)
		.join(dn)
		.on(dn.name == dn_item.parent)
		.select(dn_item.name, dn_item.parent, dn_item.so_detail, dn_item.qty, dn_item.conversion_factor)
		.where(dn_item.so_detail.isin(list(so_details)) & (dn.docstatus == 1) & (dn.is_return == 0))
		.orderby(dn.posting_date, dn.posting_time, dn.name, dn_item.idx)
		.run(as_dict=True)
	)
	# Return rows have a negative qty. Credited returns are not left to settle.
	return_rows = (
		frappe.qb.from_(dn_item)
		.select(dn_item.name, dn_item.dn_detail, dn_item.stock_qty)
		.where(dn_item.dn_detail.isin([row.name for row in delivery_rows]) & (dn_item.docstatus == 1))
		.run(as_dict=True)
	)
	credited_stock_qty = get_credited_stock_qty([row.name for row in return_rows])
	returned_stock_qty = {}
	for row in return_rows:
		uncredited = abs(flt(row.stock_qty)) - flt(credited_stock_qty.get(row.name))
		returned_stock_qty[row.dn_detail] = flt(returned_stock_qty.get(row.dn_detail)) + max(uncredited, 0)
	invoiced_qty = get_invoiced_qty_against_dn(dn_details=[row.name for row in delivery_rows])

	# Rows, returns and invoices can use different UOMs: share in stock qty.
	qty_precision = frappe.get_precision("Delivery Note Item", "qty")
	overbilled_qty = {}
	for row in delivery_rows:
		factor = flt(row.conversion_factor) or 1
		returned = flt(returned_stock_qty.get(row.name))
		uninvoiced = (flt(row.qty) - flt(invoiced_qty.get(row.name))) * factor
		uninvoiced_returned = max(min(returned, uninvoiced), 0)
		share = min(uninvoiced_returned, so_overbilled_stock_qty[row.so_detail])
		so_overbilled_stock_qty[row.so_detail] -= share
		overbilled_qty[row.name] = flt(share / factor, qty_precision)

	return overbilled_qty


def get_so_overbilled_stock_qty(so_details: set) -> dict[str, float]:
	"""Stock qty of each Sales Order row invoiced above its net delivered stock qty (deliveries
	less returns), limited to the stock qty invoiced directly against the Sales Order."""
	if not so_details:
		return {}

	si = frappe.qb.DocType("Sales Invoice")
	si_item = frappe.qb.DocType("Sales Invoice Item")
	billed = (
		frappe.qb.from_(si_item)
		.join(si)
		.on(si.name == si_item.parent)
		.select(
			si_item.so_detail,
			Sum(si_item.stock_qty),
			Sum(Case().when(IfNull(si_item.dn_detail, "") == "", si_item.stock_qty).else_(0)),
		)
		.where(
			si_item.so_detail.isin(list(so_details))
			& (si_item.docstatus == 1)
			# Credits that update the Sales Order billing reduce the billed qty.
			& ((si.is_return == 0) | (si.update_billed_amount_in_sales_order == 1))
			& (si.update_stock == 0)
		)
		.groupby(si_item.so_detail)
		.run()
	)
	billed_qty = {so_detail: qty for so_detail, qty, _so_qty in billed}
	# Invoices made from a Delivery Note leave out its returns, so they do not cover them.
	billed_against_so_qty = {so_detail: so_qty for so_detail, _qty, so_qty in billed}

	# Return rows have a negative qty, so the sum is the net delivered qty.
	dn_item = frappe.qb.DocType("Delivery Note Item")
	delivered_qty = dict(
		frappe.qb.from_(dn_item)
		.select(dn_item.so_detail, Sum(dn_item.stock_qty))
		.where(dn_item.so_detail.isin(list(so_details)) & (dn_item.docstatus == 1))
		.groupby(dn_item.so_detail)
		.run()
	)

	qty_precision = frappe.get_precision("Delivery Note Item", "stock_qty")
	overbilled_qty = {}
	for so_detail in so_details:
		overbilled = flt(flt(billed_qty.get(so_detail)) - flt(delivered_qty.get(so_detail)), qty_precision)
		overbilled_qty[so_detail] = max(min(overbilled, flt(billed_against_so_qty.get(so_detail))), 0)

	return overbilled_qty


def get_credited_stock_qty(return_rows: list[str]) -> dict[str, float]:
	"""Stock qty that credit notes credited on each return row."""
	if not return_rows:
		return {}

	si_item = frappe.qb.DocType("Sales Invoice Item")
	credits = (
		frappe.qb.from_(si_item)
		.select(si_item.dn_detail, Sum(si_item.stock_qty))
		.where(si_item.dn_detail.isin(return_rows) & (si_item.docstatus == 1))
		.groupby(si_item.dn_detail)
		.run()
	)
	return {return_row: abs(flt(stock_qty)) for return_row, stock_qty in credits}


def update_billing_percentage_of_returns(delivery_notes: set, already_updated: set) -> None:
	"""Update the returns against `delivery_notes`, except the ones in `already_updated`."""
	if not delivery_notes:
		return

	returns = [
		sales_return
		for sales_return in frappe.get_all(
			"Delivery Note",
			filters={"return_against": ("in", list(delivery_notes)), "is_return": 1, "docstatus": 1},
			fields=["name", "return_against"],
		)
		if sales_return.name not in already_updated
	]
	if not returns:
		return

	# Settlement is per original row, so one read for all originals gives the same qty per return row.
	originals = list({sales_return.return_against for sales_return in returns})
	settled_return_qty = get_settled_return_qty(originals)
	# Side effect on other documents, like for `return_against`: keep their modified timestamp.
	for sales_return in returns:
		frappe.get_lazy_doc("Delivery Note", sales_return.name).update_billing_percentage(
			update_modified=False, settled_return_qty=settled_return_qty, reuse_doc=True
		)


def limit_to_creditable_qty(return_invoice, creditable_qty: dict) -> None:
	rows = []
	for row in return_invoice.items:
		qty = flt(creditable_qty.get(row.dn_detail))
		if qty:
			row.qty = -min(abs(flt(row.qty)), qty)
			rows.append(row)

	return_invoice.set("items", rows)


def update_billed_amount_based_on_so(so_details: list[str], update_modified: bool = True) -> list[str]:
	if not so_details:
		return []

	dn_details = get_delivery_rows_against_so(so_details)
	billed_against_so, credits = get_billed_against_so_for_fifo(so_details, dn_details, "amount")
	billed_against_dns = get_billed_amount_against_dn([dnd.name for dnd in dn_details if not dnd.si_detail])

	precision = frappe.get_precision("Delivery Note Item", "billed_amt")
	updated_dn = []
	for dnd in dn_details:
		pending_against_so = billed_against_so.get(dnd.so_detail) or 0

		# If delivered against Sales Invoice
		if dnd.si_detail:
			billed_amt_against_dn = flt(dnd.amount) - credits.get(dnd.name, 0)
		else:
			# Get billed amount directly against Delivery Note
			billed_amt_against_dn = billed_against_dns.get(dnd.name) or 0

		# Distribute billed amount directly against SO between DNs based on FIFO
		if not dnd.si_detail and pending_against_so > 0 and billed_amt_against_dn < dnd.amount:
			pending_to_bill = flt(dnd.amount) - billed_amt_against_dn
			if pending_to_bill <= pending_against_so:
				billed_amt_against_dn += pending_to_bill
				pending_against_so -= pending_to_bill
			else:
				billed_amt_against_dn += pending_against_so
				pending_against_so = 0

		billed_against_so[dnd.so_detail] = pending_against_so
		frappe.db.set_value(
			"Delivery Note Item",
			dnd.name,
			"billed_amt",
			flt(billed_amt_against_dn, precision),
			update_modified=update_modified,
		)

		updated_dn.append(dnd.parent)

	return updated_dn


def get_invoice_credits(rows: list, field: str, as_on_date=None) -> dict:
	"""Allocate each invoice item's credits once, even if it made several deliveries."""
	invoice_items = {row.si_detail for row in rows if row.si_detail}
	if not invoice_items:
		return {}

	si = frappe.qb.DocType("Sales Invoice")
	item = frappe.qb.DocType("Sales Invoice Item")
	query = (
		frappe.qb.from_(item)
		.join(si)
		.on(si.name == item.parent)
		.select(item.sales_invoice_item, Sum(item[field]))
		.where(
			item.sales_invoice_item.isin(list(invoice_items))
			& (si.docstatus == 1)
			& (si.is_return == 1)
			& (si.update_stock == 0)
			& (si.update_billed_amount_in_delivery_note == 1)
			& (si.update_billed_amount_in_sales_order == 1)
			& (IfNull(item.dn_detail, "") == "")
		)
		.groupby(item.sales_invoice_item)
	)
	if as_on_date:
		query = query.where(si.posting_date <= as_on_date)

	remaining = {name: -flt(value) for name, value in query.run()}
	credits = {}
	for row in rows:
		if remaining.get(row.si_detail, 0) > 0:
			credit = min(flt(row[field]), remaining[row.si_detail])
			credits[row.name] = credit
			remaining[row.si_detail] -= credit
	return credits


def get_billed_against_so_for_fifo(so_details, dn_details: list, field: str) -> tuple[dict, dict]:
	"""Reserve only the net billing of invoice-linked deliveries before FIFO."""
	billed = get_billed_against_so(so_details, field)
	credits = get_invoice_credits(dn_details, field)
	for row in dn_details:
		if row.si_detail:
			net = flt(row[field]) - credits.get(row.name, 0)
			billed[row.so_detail] = flt(billed.get(row.so_detail)) - net

	return {detail: max(flt(value), 0) for detail, value in billed.items()}, credits


def get_billed_against_so(so_details, field: str) -> dict:
	"""Sum of `field` per Sales Order row, invoiced directly against the Sales Order."""
	si = frappe.qb.DocType("Sales Invoice").as_("si")
	si_item = frappe.qb.DocType("Sales Invoice Item").as_("si_item")

	return dict(
		frappe.qb.from_(si_item)
		.join(si)
		.on(si.name == si_item.parent)
		.select(si_item.so_detail, Sum(si_item[field]))
		.where(
			(si_item.so_detail.isin(list(so_details)))
			& ((si_item.dn_detail.isnull()) | (si_item.dn_detail == ""))
			& (si_item.docstatus == 1)
			& (si.update_stock == 0)
		)
		.groupby(si_item.so_detail)
		.run()
	)


def get_delivery_rows_against_so(so_details) -> list:
	"""Submitted Delivery Note rows (not returns) against the Sales Order rows, oldest first."""
	dn = frappe.qb.DocType("Delivery Note").as_("dn")
	dn_item = frappe.qb.DocType("Delivery Note Item").as_("dn_item")

	return (
		frappe.qb.from_(dn)
		.from_(dn_item)
		.select(
			dn_item.name,
			dn_item.parent,
			dn_item.so_detail,
			dn_item.si_detail,
			dn_item.amount,
			dn_item.qty,
			dn_item.stock_qty,
			dn_item.returned_qty,
			dn_item.conversion_factor,
		)
		.where(
			(dn.name == dn_item.parent)
			& (dn_item.so_detail.isin(list(so_details)))
			& (dn.docstatus == 1)
			& (dn.is_return == 0)
		)
		.orderby(dn.posting_date, dn.posting_time, dn.name, dn_item.idx)
		.run(as_dict=True)
	)


def get_billed_amount_against_dn(dn_details: list[str]) -> dict:
	if not dn_details:
		return {}

	si_item = frappe.qb.DocType("Sales Invoice Item")
	return dict(
		frappe.qb.from_(si_item)
		.select(si_item.dn_detail, Sum(si_item.amount))
		.where(si_item.dn_detail.isin(dn_details) & (si_item.docstatus == 1))
		.groupby(si_item.dn_detail)
		.run()
	)


def get_invoiced_qty_against_dn(
	*, delivery_note: str | None = None, dn_details: list[str] | None = None
) -> dict[str, float]:
	"""Return directly invoiced qty in the UOM of the Delivery Note row, excluding returns that do
	not update DN billing."""
	si = frappe.qb.DocType("Sales Invoice").as_("si")
	si_item = frappe.qb.DocType("Sales Invoice Item").as_("si_item")
	dn_item = frappe.qb.DocType("Delivery Note Item").as_("dn_item")

	# Invoices and credits can use another UOM than the Delivery Note row.
	query = (
		frappe.qb.from_(si_item)
		.join(si)
		.on(si.name == si_item.parent)
		.join(dn_item)
		.on(dn_item.name == si_item.dn_detail)
		.select(si_item.dn_detail, (Sum(si_item.stock_qty) / dn_item.conversion_factor).as_("qty"))
		.where(
			(si_item.docstatus == 1) & ((si.is_return == 0) | (si.update_billed_amount_in_delivery_note == 1))
		)
		.groupby(si_item.dn_detail, dn_item.conversion_factor)
	)

	if delivery_note:
		query = query.where(si_item.delivery_note == delivery_note)
	if dn_details is not None:
		query = query.where(si_item.dn_detail.isin(dn_details))

	return {row.dn_detail: flt(row.qty) for row in query.run(as_dict=True)}


def get_invoiced_qty_of_rows(delivery_note: str, so_details: set) -> dict[str, float]:
	"""Invoiced qty per Delivery Note row, directly or through its Sales Order row."""
	qty_map = get_invoiced_qty_against_dn(delivery_note=delivery_note)
	# Use the same FIFO distribution as update_billed_amount_based_on_so.
	if so_details:
		qty_map.update(get_invoiced_qty_based_on_so(so_details))

	return qty_map


def get_invoiced_qty_based_on_so(so_details: set, invoice_credits: dict | None = None) -> dict[str, float]:
	"""Invoiced qty per Delivery Note Item, distributed FIFO like the amount side."""
	dn_details = get_delivery_rows_against_so(so_details)
	# The returns of a delivery made from an invoice stay with that invoice: credit or deduct
	# them there.
	billed_stock_qty_against_so, credits = get_billed_against_so_for_fifo(so_details, dn_details, "stock_qty")
	if invoice_credits is not None:
		invoice_credits.update(credits)

	billed_qty_against_dns = {}
	if dn_details_without_si := [dnd.name for dnd in dn_details if not dnd.si_detail]:
		billed_qty_against_dns = get_invoiced_qty_against_dn(dn_details=dn_details_without_si)

	qty_map = {}
	for dnd in dn_details:
		pending_against_so = billed_stock_qty_against_so.get(dnd.so_detail) or 0
		# Cap FIFO capacity at net delivered qty so returns free qty for later DNs.
		# Returned qty is in stock UOM: distribute in stock qty.
		factor = flt(dnd.conversion_factor) or 1
		net_stock_qty = flt(dnd.stock_qty) - flt(dnd.returned_qty)

		if dnd.si_detail:
			billed_stock_qty = min(net_stock_qty, flt(dnd.stock_qty) - credits.get(dnd.name, 0))
		else:
			billed_stock_qty = flt(billed_qty_against_dns.get(dnd.name)) * factor

		# Distribute qty billed directly against SO between DNs based on FIFO
		pending_to_bill = net_stock_qty - billed_stock_qty
		if not dnd.si_detail and pending_against_so > 0 and pending_to_bill > 0:
			share = min(pending_to_bill, pending_against_so)
			billed_stock_qty += share
			billed_stock_qty_against_so[dnd.so_detail] = pending_against_so - share

		qty_map[dnd.name] = flt(billed_stock_qty / factor)

	return qty_map


def get_returned_qty_in_row_uom(row) -> float:
	"""Delivery Note Item's returned_qty is in stock UOM; return it in the row's UOM."""
	return flt(
		flt(row.returned_qty) / (flt(row.conversion_factor) or 1),
		frappe.get_precision("Delivery Note Item", "qty"),
	)
