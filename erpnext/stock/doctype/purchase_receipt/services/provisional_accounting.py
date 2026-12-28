# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Provisional accounting for non-stock items received via Purchase Receipt."""

import frappe
from frappe import _
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import cint, flt

from erpnext.accounts.default_accounts import PROVISIONAL, get_default_account
from erpnext.accounts.utils import get_account_currency


class ProvisionalAccountingService:
	def __init__(self, doc):
		self.doc = doc

	def validate_provisional_expense_account(self) -> None:
		doc = self.doc
		provisional_accounting_for_non_stock_items = cint(
			frappe.db.get_value("Company", doc.company, "enable_provisional_accounting_for_non_stock_items")
		)

		if not provisional_accounting_for_non_stock_items:
			return

		default_provisional_account = get_default_account(doc.company, PROVISIONAL, required=True)
		for item in doc.get("items"):
			if not item.get("provisional_expense_account"):
				item.provisional_expense_account = default_provisional_account

	def add_provisional_gl_entry(
		self, item, gl_entries, posting_date, provisional_account, reverse=0, item_amount=None, pr_detail=None
	) -> None:
		doc = self.doc
		credit_currency = get_account_currency(provisional_account)
		expense_account = item.expense_account
		debit_currency = get_account_currency(item.expense_account)
		remarks = doc.get("remarks") or _("Accounting Entry for Service")
		multiplication_factor = 1
		# Net of taxes: the Purchase Invoice books the expense without the taxes
		# included in the rate, which go to their own tax accounts
		amount = item.base_net_amount if item_amount is None else item_amount

		if reverse:
			# Post reverse entry for previously posted amount
			multiplication_factor = -1
			expense_account = frappe.db.get_value(
				"Purchase Receipt Item", {"name": pr_detail or item.get("pr_detail")}, ["expense_account"]
			)

		doc.add_gl_entry(
			gl_entries=gl_entries,
			account=provisional_account,
			cost_center=item.cost_center,
			debit=0.0,
			credit=multiplication_factor * amount,
			remarks=remarks,
			against_account=expense_account,
			account_currency=credit_currency,
			project=item.project,
			voucher_detail_no=item.name,
			item=item,
			posting_date=posting_date,
		)

		doc.add_gl_entry(
			gl_entries=gl_entries,
			account=expense_account,
			cost_center=item.cost_center,
			debit=multiplication_factor * amount,
			credit=0.0,
			remarks=remarks,
			against_account=provisional_account,
			account_currency=debit_currency,
			project=item.project,
			voucher_detail_no=item.name,
			item=item,
			posting_date=posting_date,
		)


def get_receipt_provisions(receipt) -> dict:
	"""Provision of each receipt row, where it differs from its net amount"""
	rows = [d for d in receipt.items if d.get("provisional_expense_account") and flt(d.qty)]
	if receipt.get("is_return"):
		return get_returned_provisions(receipt, [d for d in rows if d.get("purchase_receipt_item")])

	return get_gross_provisions(receipt, rows)


def get_gross_provisions(receipt, rows) -> dict:
	"""Rows an older version booked with the taxes included in the rate. A repost keeps that amount,
	as the invoices and returns have already reversed it"""
	booked = receipt.flags.booked_provisions
	if booked is None:
		booked = get_booked_provisions(receipt)

	return {
		d.name: d.base_amount
		for d in rows
		if flt(d.base_amount) != flt(d.base_net_amount)
		and flt(booked.get(d.name), d.precision("base_amount"))
		== flt(d.base_amount, d.precision("base_amount"))
	}


def get_booked_provisions(receipt) -> dict:
	"""Amount each receipt row has booked. A cost center allocation splits it into several entries"""
	rows = [
		d.name
		for d in receipt.items
		if d.get("provisional_expense_account") and flt(d.base_amount) != flt(d.base_net_amount)
	]
	if not rows:
		return {}

	gle = frappe.qb.DocType("GL Entry")
	return frappe._dict(
		frappe.qb.from_(gle)
		.select(gle.voucher_detail_no, Sum(gle.credit))
		.where(
			(gle.voucher_type == "Purchase Receipt")
			& (gle.voucher_no == receipt.name)
			& (gle.voucher_detail_no.isin(rows))
			& (gle.is_cancelled == 0)
		)
		.groupby(gle.voucher_detail_no)
		.run()
	)


def get_returned_provisions(receipt, rows) -> dict:
	"""What the original receipt row booked (gross on older receipts) less the share of the qty kept after
	all its returns, less what they released. Invoices round the kept share, so both add up exactly"""
	if not rows:
		return {}

	accounts = {d.provisional_expense_account for d in rows}
	original_rows = {
		d.name: d
		for d in frappe.get_all(
			"Purchase Receipt Item",
			filters={"name": ("in", {d.purchase_receipt_item for d in rows})},
			fields=["name", "qty", "conversion_factor"],
		)
	}
	booked = get_provisional_balances(list(original_rows), accounts, voucher_type="Purchase Receipt")
	for name, original in original_rows.items():
		# stock_qty can be rounded, which would distort the share
		original.stock_qty = original.kept_qty = flt(original.qty) * flt(original.conversion_factor)
		original.booked = original.open = flt(booked.get(name))

	other_returns = frappe.get_all(
		"Purchase Receipt Item",
		filters={
			"purchase_receipt_item": ("in", list(original_rows)),
			"docstatus": 1,
			"parent": ("!=", receipt.name),
		},
		fields=["name", "purchase_receipt_item", "qty", "conversion_factor"],
	)
	if other_returns:
		released = get_provisional_balances(
			[d.name for d in other_returns], accounts, voucher_type="Purchase Receipt"
		)
		for d in other_returns:
			original = original_rows[d.purchase_receipt_item]
			original.kept_qty += flt(d.qty) * flt(d.conversion_factor)
			original.open += flt(released.get(d.name))

	provisions = {}
	for row in rows:
		original = original_rows.get(row.purchase_receipt_item)
		if not original or not original.stock_qty or original.name not in booked:
			continue

		precision = row.precision("base_net_amount")
		original.kept_qty += flt(row.qty) * flt(row.conversion_factor)
		kept_amount = flt(original.booked * (original.kept_qty / original.stock_qty), precision)
		provisions[row.name] = flt(kept_amount - original.open, precision)
		original.open = kept_amount

	return provisions


def get_order_billing_provisional_reversals(invoice) -> dict:
	items = [d for d in invoice.items if d.po_detail and not d.pr_detail]
	if not items:
		return {}

	receipt_rows = get_provisional_receipt_rows(invoice.company, {d.po_detail for d in items})
	if not receipt_rows:
		return {}

	unreversed_qty = get_unreversed_receipt_qty(receipt_rows, invoice)
	posted = get_posted_provision(receipt_rows, invoice)
	factors = get_posted_to_replayed_factors(receipt_rows, unreversed_qty, posted)
	reversals = {}
	for item in items:
		rows = receipt_rows.get(item.po_detail)
		if not rows:
			continue

		if flt(item.qty) < 0:
			allocations = release_receipt_rows(rows, unreversed_qty, -flt(item.qty))
			factor = get_restore_factor(item, allocations, posted, factors[item.po_detail])
		else:
			allocations = allocate_receipt_rows(rows, unreversed_qty, flt(item.qty))
			factor = factors[item.po_detail].open

		reversals[item.name] = [(row, qty * factor) for row, qty in allocations if flt(qty * factor, 9)]

	return reversals


def get_posted_to_replayed_factors(receipt_rows, unreversed_qty, posted) -> dict:
	factors = {}
	for po_detail, rows in receipt_rows.items():
		replayed_open = sum(max(unreversed_qty[row.name], 0) * get_unit_amount(row) for row in rows)
		replayed_reversal = sum(
			(flt(row.kept_qty) - unreversed_qty[row.name]) * get_unit_amount(row) for row in rows
		)
		reversed_amount = flt(posted.reversed.get(po_detail))
		factors[po_detail] = frappe._dict(
			open=get_ratio(flt(posted.booked.get(po_detail)) - reversed_amount, replayed_open),
			reversed=get_ratio(reversed_amount, replayed_reversal),
		)

	return factors


def get_restore_factor(item, allocations, posted, factors) -> float:
	original = posted.invoice_rows.get(item.purchase_invoice_item)
	if not original or not flt(original.qty):
		return factors.reversed

	returned_share = min(1, -flt(item.qty) / flt(original.qty))
	return get_ratio(original.reversed * returned_share, -get_reversal_amount(allocations))


def get_ratio(posted_amount, replayed_amount) -> float:
	if flt(posted_amount, 9) <= 0 or flt(replayed_amount, 9) <= 0:
		return 0.0

	return flt(posted_amount / replayed_amount, 9)


def get_unit_amount(row) -> float:
	"""Provision the receipt row booked per unit"""
	return flt(row.booked) / flt(row.qty) if flt(row.qty) else 0.0


def get_reversal_amount(allocations) -> float:
	return sum(flt(qty) * get_unit_amount(row) for row, qty in allocations)


def get_posted_provision(receipt_rows, invoice) -> frappe._dict:
	booking_rows = {row.name: po_detail for po_detail, rows in receipt_rows.items() for row in rows}
	booking_rows.update(get_receipt_return_rows(booking_rows))
	other_rows = get_other_invoice_rows(booking_rows, invoice)
	booking_rows.update({name: row.po_detail for name, row in other_rows.items() if row.pr_detail})
	invoice_rows = {name: row for name, row in other_rows.items() if not row.pr_detail}

	accounts = {row.provisional_expense_account for rows in receipt_rows.values() for row in rows}
	balances = get_provisional_balances(
		[*booking_rows, *invoice_rows], accounts, exclude_voucher_no=invoice.name
	)
	posted = frappe._dict(booked={}, reversed={}, invoice_rows=invoice_rows)
	for name, po_detail in booking_rows.items():
		posted.booked[po_detail] = flt(posted.booked.get(po_detail)) + flt(balances.get(name))

	for po_detail, amount in get_own_receipt_row_reversals(invoice, receipt_rows).items():
		posted.booked[po_detail] = flt(posted.booked.get(po_detail)) - amount

	for name, row in invoice_rows.items():
		row.reversed = -flt(balances.get(name))
		posted.reversed[row.po_detail] = flt(posted.reversed.get(row.po_detail)) + row.reversed

	return posted


def get_own_receipt_row_reversals(invoice, receipt_rows) -> dict:
	if cint(invoice.docstatus) != 1:
		return {}

	po_details = {row.name: po_detail for po_detail, po_rows in receipt_rows.items() for row in po_rows}
	# Same amounts the invoice reverses for its receipt rows in its GL entries
	own_reversals = get_receipt_row_reversals(invoice)
	reversals = {}
	for item in invoice.items:
		reversal = own_reversals.get(item.name)
		if reversal and item.pr_detail in po_details:
			po_detail = po_details[item.pr_detail]
			reversals[po_detail] = flt(reversals.get(po_detail)) + reversal.amount

	return reversals


def get_receipt_row_reversals(invoice) -> dict:
	"""Provision reversed by each invoice row that bills a receipt row.

	A row reverses the share of the amount the receipt row booked for the qty billed
	by all submitted invoices including it, less what the other invoices reversed.
	The reversals of a receipt row then always add up to the share of the qty billed,
	and to exactly what it booked once fully billed, whatever amount it booked, however
	the qty was split across invoices and in whichever order they were submitted.

	Rows without a net amount post no GL entries, so they neither reverse nor count.
	"""
	items = [d for d in invoice.items if d.pr_detail and flt(d.base_net_amount)]
	if not items:
		return {}

	receipt_rows = get_receipt_row_provisions(invoice.company, {d.pr_detail for d in items})
	if not receipt_rows:
		return {}

	add_other_invoice_billing(receipt_rows, invoice)
	order_lines = get_order_billed_lines(invoice, {d.po_detail for d in items if d.po_detail})
	reversals = {}
	for item in items:
		row = receipt_rows.get(item.pr_detail)
		# only a row of the receipt the invoice row names
		if not row or row.parent != item.purchase_receipt:
			continue

		precision = item.precision("base_net_amount")
		row.billed_qty += flt(item.qty)
		billed_share = min(max(row.billed_qty / flt(row.qty), 0), 1)
		amount = flt(flt(row.booked * billed_share, precision) - row.reversed, precision)
		if line := order_lines.get(item.pr_detail):
			amount = limit_to_open_provision(line, row.provisional_expense_account, item, amount, precision)

		row.reversed += amount
		if amount:
			reversals[item.name] = frappe._dict(account=row.provisional_expense_account, amount=amount)

	return reversals


def limit_to_open_provision(line, account, item, amount, precision) -> float:
	"""The row that bills the last of an order line reverses what is left, others never more than that"""
	open_amount = flt(line.open.get(account), precision)
	line.unbilled_qty -= flt(item.qty)
	if flt(line.unbilled_qty, 6) <= 0:
		amount = open_amount
	elif amount > 0:
		amount = min(amount, max(open_amount, 0))

	line.open[account] = open_amount - amount
	return amount


def get_receipt_row_provisions(company, pr_details) -> dict:
	"""Receipt rows with the provisional amount each one booked"""
	rows = frappe.get_all(
		"Purchase Receipt Item",
		filters={"name": ("in", list(pr_details)), "docstatus": 1},
		fields=["name", "parent", "qty", "provisional_expense_account"],
	)
	if not rows:
		return {}

	default_account = get_default_account(company, PROVISIONAL, required=True)
	for row in rows:
		row.provisional_expense_account = row.provisional_expense_account or default_account

	booked = get_provisional_balances(
		[row.name for row in rows],
		{row.provisional_expense_account for row in rows},
		voucher_type="Purchase Receipt",
	)
	return {
		row.name: row.update(booked=flt(booked[row.name]), billed_qty=0.0, reversed=0.0)
		for row in rows
		if row.name in booked and flt(row.qty)
	}


def get_order_billed_lines(invoice, po_details) -> dict:
	"""Unbilled qty and open provision of the order line, for the receipt rows of lines that other invoices
	bill from the order. Those invoices name no receipt row, so a row alone does not show what is left"""
	po_details = list(get_invoiced_qty("po_detail", list(po_details), invoice)) if po_details else []
	receipt_rows = {
		row.name: row
		for rows in (get_provisional_receipt_rows(invoice.company, po_details) if po_details else {}).values()
		for row in rows
	}
	if not receipt_rows:
		return {}

	lines, line_of_row = {}, {}
	for row in receipt_rows.values():
		line = lines.setdefault(row.purchase_order_item, frappe._dict(unbilled_qty=0.0, open={}))
		line.unbilled_qty += flt(row.qty)
		line.open.setdefault(row.provisional_expense_account, 0.0)
		line_of_row[row.name] = row.purchase_order_item

	return_rows = frappe.get_all(
		"Purchase Receipt Item",
		filters={"purchase_receipt_item": ("in", list(receipt_rows)), "docstatus": 1},
		fields=["name", "purchase_receipt_item", "qty", "conversion_factor"],
	)
	for d in return_rows:
		row = receipt_rows[d.purchase_receipt_item]
		returned_qty = flt(d.qty) * flt(d.conversion_factor) / (flt(row.conversion_factor) or 1)
		lines[row.purchase_order_item].unbilled_qty += returned_qty
		line_of_row[d.name] = row.purchase_order_item

	invoice_rows = get_other_invoice_rows(line_of_row, invoice)
	for d in invoice_rows.values():
		if flt(d.base_net_amount):
			lines[d.po_detail].unbilled_qty -= flt(d.qty)

	voucher_rows = {**line_of_row, **{name: d.po_detail for name, d in invoice_rows.items()}}
	for account in {account for line in lines.values() for account in line.open}:
		balances = get_provisional_balances(list(voucher_rows), {account}, exclude_voucher_no=invoice.name)
		for name, balance in balances.items():
			line = lines[voucher_rows[name]]
			line.open[account] = flt(line.open.get(account)) + flt(balance)

	return {name: lines[po_detail] for name, po_detail in line_of_row.items()}


def add_other_invoice_billing(receipt_rows, invoice) -> None:
	"""Add the qty billed and the provision reversed by the other submitted invoices"""
	pi = frappe.qb.DocType("Purchase Invoice")
	pi_item = frappe.qb.DocType("Purchase Invoice Item")
	invoice_rows = (
		frappe.qb.from_(pi_item)
		.join(pi)
		.on(pi.name == pi_item.parent)
		.select(pi_item.name, pi_item.pr_detail, pi_item.qty)
		.where(
			(pi_item.pr_detail.isin(list(receipt_rows)))
			& (pi_item.base_net_amount != 0)
			& (pi.docstatus == 1)
			& (pi.name != invoice.name)
		)
	).run(as_dict=True)
	if not invoice_rows:
		return

	# A reversal debits the provisional account. Older versions posted it under the
	# receipt, also against the invoice row, so look it up by row in any voucher.
	reversed_amounts = get_provisional_balances(
		[d.name for d in invoice_rows],
		{row.provisional_expense_account for row in receipt_rows.values()},
	)
	for d in invoice_rows:
		row = receipt_rows[d.pr_detail]
		row.billed_qty += flt(d.qty)
		row.reversed -= flt(reversed_amounts.get(d.name))


def get_provisional_balances(names, accounts, voucher_type=None, exclude_voucher_no=None) -> dict:
	"""Credit balance of the provisional accounts for each voucher row"""
	gle = frappe.qb.DocType("GL Entry")
	query = (
		frappe.qb.from_(gle)
		.select(gle.voucher_detail_no, Sum(gle.credit - gle.debit))
		.where((gle.voucher_detail_no.isin(names)) & (gle.account.isin(accounts)) & (gle.is_cancelled == 0))
		.groupby(gle.voucher_detail_no)
	)
	if voucher_type:
		query = query.where(gle.voucher_type == voucher_type)
	if exclude_voucher_no:
		query = query.where(gle.voucher_no != exclude_voucher_no)

	return frappe._dict(query.run())


def get_receipt_return_rows(booking_rows) -> dict:
	return_rows = frappe.get_all(
		"Purchase Receipt Item",
		filters={"purchase_receipt_item": ("in", list(booking_rows)), "docstatus": 1},
		fields=["name", "purchase_receipt_item"],
	)
	return {row.name: booking_rows[row.purchase_receipt_item] for row in return_rows}


def get_other_invoice_rows(booking_rows, invoice) -> dict:
	pi = frappe.qb.DocType("Purchase Invoice")
	pi_item = frappe.qb.DocType("Purchase Invoice Item")
	rows = (
		frappe.qb.from_(pi_item)
		.join(pi)
		.on(pi.name == pi_item.parent)
		.select(pi_item.name, pi_item.qty, pi_item.base_net_amount, pi_item.pr_detail, pi_item.po_detail)
		.where(
			(pi.docstatus == 1)
			& (pi.name != invoice.name)
			& (
				(pi_item.pr_detail.isin(list(booking_rows)))
				| (pi_item.po_detail.isin(set(booking_rows.values())))
			)
		)
	).run(as_dict=True)

	for row in rows:
		row.po_detail = booking_rows.get(row.pr_detail) or row.po_detail

	return {row.name: row for row in rows}


def get_provisional_receipt_rows(company, po_details) -> dict:
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")
	rows = (
		frappe.qb.from_(pr_item)
		.join(pr)
		.on(pr.name == pr_item.parent)
		.select(
			pr_item.name,
			pr_item.purchase_order_item,
			pr_item.qty,
			pr_item.conversion_factor,
			pr_item.provisional_expense_account,
		)
		.where((pr_item.purchase_order_item.isin(po_details)) & (pr.docstatus == 1) & (pr.is_return == 0))
		.orderby(pr.posting_date)
		.orderby(pr.posting_time)
		.orderby(pr.creation)
	).run(as_dict=True)

	default_account = get_default_account(company, PROVISIONAL)
	for row in rows:
		row.provisional_expense_account = row.provisional_expense_account or default_account

	return group_rows_with_provisional_entries(rows)


def group_rows_with_provisional_entries(rows) -> dict:
	if not rows:
		return {}

	# Each row is valued at what it booked, which differs from its rate when the
	# receipt has taxes included in the rate
	booked = get_provisional_balances(
		[d.name for d in rows],
		{d.provisional_expense_account for d in rows},
		voucher_type="Purchase Receipt",
	)

	grouped = {}
	for row in rows:
		if row.name in booked:
			row.booked = flt(booked[row.name])
			grouped.setdefault(row.purchase_order_item, []).append(row)

	return grouped


def get_unreversed_receipt_qty(receipt_rows, invoice) -> dict:
	rows = [row for po_rows in receipt_rows.values() for row in po_rows]
	names = [d.name for d in rows]
	billed_qty = get_invoiced_qty("pr_detail", names)
	returned_qty = get_returned_receipt_qty(names)
	for d in rows:
		d.kept_qty = flt(d.qty) + flt(returned_qty.get(d.name)) - flt(billed_qty.get(d.name))

	unreversed_qty = {d.name: d.kept_qty for d in rows}
	order_billed_qty = get_invoiced_qty("po_detail", list(receipt_rows), invoice)
	for po_detail, po_rows in receipt_rows.items():
		allocate_receipt_rows(po_rows, unreversed_qty, flt(order_billed_qty.get(po_detail)))

	return unreversed_qty


def get_returned_receipt_qty(names) -> dict:
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")
	return frappe._dict(
		frappe.qb.from_(pr_item)
		.join(pr)
		.on(pr.name == pr_item.parent)
		.select(pr_item.purchase_receipt_item, Sum(pr_item.qty))
		.where((pr_item.purchase_receipt_item.isin(names)) & (pr.docstatus == 1) & (pr.is_return == 1))
		.groupby(pr_item.purchase_receipt_item)
		.run()
	)


def get_invoiced_qty(fieldname, names, invoice=None) -> dict:
	pi = frappe.qb.DocType("Purchase Invoice")
	pi_item = frappe.qb.DocType("Purchase Invoice Item")
	query = (
		frappe.qb.from_(pi_item)
		.join(pi)
		.on(pi.name == pi_item.parent)
		.select(pi_item[fieldname], Sum(pi_item.qty))
		.where((pi_item[fieldname].isin(names)) & (pi.docstatus == 1))
		.groupby(pi_item[fieldname])
	)

	if invoice:
		query = query.where((IfNull(pi_item.pr_detail, "") == "") & (pi.name != invoice.name))

	return frappe._dict(query.run())


def allocate_receipt_rows(rows, unreversed_qty, qty) -> list:
	allocations = []
	for row in rows:
		if qty <= 0:
			break

		allocated_qty = min(qty, unreversed_qty[row.name])
		if allocated_qty > 0:
			allocations.append((row, allocated_qty))
			unreversed_qty[row.name] -= allocated_qty
			qty -= allocated_qty

	return allocations


def release_receipt_rows(rows, unreversed_qty, qty) -> list:
	allocations = []
	for row in reversed(rows):
		if qty <= 0:
			break

		released_qty = min(qty, flt(row.kept_qty) - unreversed_qty[row.name])
		if released_qty > 0:
			allocations.append((row, -released_qty))
			unreversed_qty[row.name] += released_qty
			qty -= released_qty

	return allocations
