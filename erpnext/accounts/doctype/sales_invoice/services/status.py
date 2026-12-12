# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Status computation and display helpers for Sales Invoice."""

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import cint, flt, getdate, nowdate


class StatusService:
	def __init__(self, doc):
		self.doc = doc

	def set_status(
		self, update: bool = False, status: str | None = None, update_modified: bool = True
	) -> None:
		doc = self.doc
		if doc.is_new():
			if doc.get("amended_from"):
				doc.status = "Draft"
			return

		if not status:
			if doc.docstatus == 2:
				status = "Cancelled"
			elif doc.docstatus == 1:
				doc.status = self._get_submitted_status()
			else:
				doc.status = "Draft"

		if update:
			doc.db_set("status", doc.status, update_modified=update_modified)

	def _get_submitted_status(self) -> str:
		"""Status of a submitted invoice, with the invoice-discounting suffix applied."""
		doc = self.doc
		outstanding_amount = flt(doc.outstanding_amount, doc.precision("outstanding_amount"))
		total = get_total_in_party_account_currency(doc)

		status = self._get_payment_status(outstanding_amount, total)
		if (
			status in ("Unpaid", "Partly Paid", "Overdue")
			and doc.is_discounted
			and get_discounting_status(doc.name) == "Disbursed"
		):
			status += " and Discounted"
		return status

	def _get_payment_status(self, outstanding_amount: float, total: float) -> str:
		doc = self.doc
		if doc.is_internal_transfer():
			return "Internal Transfer"
		if is_overdue(doc, total):
			return "Overdue"
		if 0 < outstanding_amount < total:
			return "Partly Paid"
		if outstanding_amount > 0 and getdate(doc.due_date) >= getdate():
			return "Unpaid"
		if doc.is_return == 0 and is_fully_returned(doc):
			return "Credit Note Issued"
		if doc.is_return == 1:
			return "Return"
		if outstanding_amount <= 0:
			return "Paid"
		return "Submitted"

	def set_indicator(self) -> None:
		doc = self.doc
		if doc.outstanding_amount < 0:
			doc.indicator_title = _("Credit Note Issued")
			doc.indicator_color = "gray"
		elif doc.outstanding_amount > 0 and getdate(doc.due_date) >= getdate(nowdate()):
			doc.indicator_color = "orange"
			doc.indicator_title = _("Unpaid")
		elif doc.outstanding_amount > 0 and getdate(doc.due_date) < getdate(nowdate()):
			doc.indicator_color = "red"
			doc.indicator_title = _("Overdue")
		elif cint(doc.is_return) == 1:
			doc.indicator_title = _("Return")
			doc.indicator_color = "gray"
		else:
			doc.indicator_color = "green"
			doc.indicator_title = _("Paid")


def is_fully_returned(doc) -> bool:
	total_fieldname = "grand_total"
	if doc.party_account_currency != doc.currency:
		total_fieldname = "base_grand_total"

	precision = doc.precision(total_fieldname)
	returned_amount = flt(get_returned_total(doc, total_fieldname), precision)
	if returned_amount and abs(returned_amount) >= flt(doc.get(total_fieldname), precision):
		return True

	return all_item_qty_returned(doc)


def get_returned_total(doc, fieldname) -> float:
	returned_invoice = frappe.qb.DocType(doc.doctype)
	return (
		frappe.qb.from_(returned_invoice)
		.select(Sum(returned_invoice[fieldname]))
		.where(
			(returned_invoice.is_return == 1)
			& (returned_invoice.return_against == doc.name)
			& (returned_invoice.docstatus == 1)
		)
		.run()[0][0]
		or 0
	)


def all_item_qty_returned(doc) -> bool:
	from erpnext.controllers.sales_and_purchase_return import get_already_returned_items

	returned_items = get_already_returned_items(frappe._dict(doctype=doc.doctype, return_against=doc.name))
	if not returned_items:
		return False

	for row in doc.get("items"):
		stock_qty = flt(row.qty) * flt(row.conversion_factor or 1)
		if stock_qty <= 0:
			continue

		returned = returned_items.get((row.item_code, row.name))
		if not returned or flt(returned.stock_qty, row.precision("stock_qty")) < flt(
			stock_qty, row.precision("stock_qty")
		):
			return False

	return True


def get_total_in_party_account_currency(doc) -> float:
	total_fieldname = "grand_total" if doc.disable_rounded_total else "rounded_total"
	if doc.party_account_currency != doc.currency:
		total_fieldname = "base_" + total_fieldname
	return flt(doc.get(total_fieldname), doc.precision(total_fieldname))


def is_overdue(doc, total: float) -> bool | None:
	outstanding_amount = flt(doc.outstanding_amount, doc.precision("outstanding_amount"))
	if outstanding_amount <= 0:
		return

	today = getdate()
	if doc.get("is_pos") or not doc.get("payment_schedule"):
		return getdate(doc.due_date) < today

	payment_amount_field = (
		"base_payment_amount" if doc.party_account_currency != doc.currency else "payment_amount"
	)
	payable_amount = flt(
		sum(
			payment.get(payment_amount_field)
			for payment in doc.payment_schedule
			if getdate(payment.due_date) < today
		),
		doc.precision("outstanding_amount"),
	)
	return flt(total - outstanding_amount, doc.precision("outstanding_amount")) < payable_amount


def get_discounting_status(sales_invoice: str) -> str | None:
	status = None

	InvoiceDiscounting = frappe.qb.DocType("Invoice Discounting")
	DiscountedInvoice = frappe.qb.DocType("Discounted Invoice")

	query = (
		frappe.qb.from_(InvoiceDiscounting)
		.join(DiscountedInvoice)
		.on(InvoiceDiscounting.name == DiscountedInvoice.parent)
		.select(InvoiceDiscounting.status)
		.where(DiscountedInvoice.sales_invoice == sales_invoice)
		.where(InvoiceDiscounting.docstatus == 1)
		.where(InvoiceDiscounting.status.isin(["Disbursed", "Settled"]))
	)

	invoice_discounting_list = query.run()

	for d in invoice_discounting_list:
		status = d[0]
		if status == "Disbursed":
			break
	return status
