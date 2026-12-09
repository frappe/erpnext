# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import json

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import add_days, flt, getdate, nowdate

import erpnext
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
)
from erpnext.accounts.general_ledger import make_gl_entries
from erpnext.controllers.accounts_controller import AccountsController


class InvoiceDiscounting(AccountsController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.discounted_invoice.discounted_invoice import DiscountedInvoice

		accounts_receivable_credit: DF.Link
		accounts_receivable_discounted: DF.Link
		accounts_receivable_unpaid: DF.Link
		amended_from: DF.Link | None
		bank_account: DF.Link
		bank_charges: DF.Currency
		bank_charges_account: DF.Link
		company: DF.Link
		invoices: DF.Table[DiscountedInvoice]
		loan_end_date: DF.Date | None
		loan_period: DF.Int
		loan_start_date: DF.Date | None
		posting_date: DF.Date
		short_term_loan: DF.Link
		status: DF.Literal["Draft", "Sanctioned", "Disbursed", "Settled", "Cancelled"]
		total_amount: DF.Currency
	# end: auto-generated types

	def validate(self):
		self.validate_mandatory()
		self.validate_invoices()
		self.calculate_total_amount()
		self.set_status()
		self.set_end_date()

	def set_end_date(self):
		if self.loan_start_date and self.loan_period:
			self.loan_end_date = add_days(self.loan_start_date, self.loan_period)

	def validate_mandatory(self):
		if self.docstatus == 1 and not (self.loan_start_date and self.loan_period):
			frappe.throw(_("Loan Start Date and Loan Period are mandatory to save the Invoice Discounting"))

	def validate_invoices(self):
		discounted_invoices = [
			record.sales_invoice
			for record in frappe.get_all(
				"Discounted Invoice", fields=["sales_invoice"], filters={"docstatus": 1}
			)
		]

		invoices = self.get_sales_invoices(["outstanding_amount"])
		for record in self.invoices:
			if record.sales_invoice in discounted_invoices:
				frappe.throw(
					_("Row({0}): {1} is already discounted in {2}").format(
						record.idx, frappe.bold(record.sales_invoice), frappe.bold(record.parent)
					)
				)

			actual_outstanding = invoices[record.sales_invoice].outstanding_amount
			if record.outstanding_amount > actual_outstanding:
				frappe.throw(
					_(
						"Row({0}): Outstanding Amount cannot be greater than actual Outstanding Amount {1} in {2}"
					).format(record.idx, frappe.bold(actual_outstanding), frappe.bold(record.sales_invoice))
				)

	def get_sales_invoices(self, fields):
		"""Sales Invoice fields of the discounted invoices, keyed by name."""
		return {
			invoice.name: invoice
			for invoice in frappe.get_all(
				"Sales Invoice",
				filters={"name": ("in", list({d.sales_invoice for d in self.invoices}))},
				fields=["name", *fields],
			)
		}

	def calculate_total_amount(self):
		self.total_amount = sum(flt(d.outstanding_amount) for d in self.invoices)

	def on_submit(self):
		self.update_sales_invoice()
		self.make_gl_entries()

	def on_cancel(self):
		self.set_status(cancel=1)
		self.update_sales_invoice()
		self.make_gl_entries()

	def set_status(self, status=None, cancel=0):
		if status:
			self.status = status
			self.db_set("status", status)
			for d in self.invoices:
				frappe.get_doc("Sales Invoice", d.sales_invoice).set_status(
					update=True, update_modified=False
				)
		else:
			self.status = "Draft"
			if self.docstatus == 1:
				self.status = "Sanctioned"
			elif self.docstatus == 2:
				self.status = "Cancelled"

		if cancel:
			self.db_set("status", self.status, update_modified=True)

	def update_sales_invoice(self):
		invoices = {d.sales_invoice for d in self.invoices}
		discounted_invoices = invoices
		if self.docstatus != 1:
			# on cancel, an invoice stays discounted only if another submitted discounting has it
			discounted_invoices = set(
				frappe.get_all(
					"Discounted Invoice",
					filters={"sales_invoice": ("in", list(invoices)), "docstatus": 1},
					pluck="sales_invoice",
				)
			)

		for is_discounted, names in ((1, discounted_invoices), (0, invoices - discounted_invoices)):
			if names:
				frappe.db.set_value(
					"Sales Invoice", {"name": ("in", list(names))}, "is_discounted", is_discounted
				)

	def make_gl_entries(self):
		company_currency = frappe.get_cached_value("Company", self.company, "default_currency")

		gl_entries = []
		invoice_fields = ["debit_to", "party_account_currency", "conversion_rate", "cost_center"]
		accounting_dimensions = get_accounting_dimensions()

		invoice_fields.extend(accounting_dimensions)
		invoices = self.get_sales_invoices(invoice_fields)

		for d in self.invoices:
			inv = invoices.get(d.sales_invoice)

			if d.outstanding_amount:
				outstanding_in_company_currency = flt(
					d.outstanding_amount * inv.conversion_rate, d.precision("outstanding_amount")
				)
				ar_credit_account_currency = frappe.get_cached_value(
					"Account", self.accounts_receivable_credit, "currency"
				)

				gl_entries.append(
					self.get_gl_dict(
						{
							"account": inv.debit_to,
							"party_type": "Customer",
							"party": d.customer,
							"against": self.accounts_receivable_credit,
							"credit": outstanding_in_company_currency,
							"credit_in_account_currency": outstanding_in_company_currency
							if inv.party_account_currency == company_currency
							else d.outstanding_amount,
							"cost_center": inv.cost_center,
							"against_voucher": d.sales_invoice,
							"against_voucher_type": "Sales Invoice",
						},
						inv.party_account_currency,
						item=inv,
					)
				)

				gl_entries.append(
					self.get_gl_dict(
						{
							"account": self.accounts_receivable_credit,
							"party_type": "Customer",
							"party": d.customer,
							"against": inv.debit_to,
							"debit": outstanding_in_company_currency,
							"debit_in_account_currency": outstanding_in_company_currency
							if ar_credit_account_currency == company_currency
							else d.outstanding_amount,
							"cost_center": inv.cost_center,
							"against_voucher": d.sales_invoice,
							"against_voucher_type": "Sales Invoice",
						},
						ar_credit_account_currency,
						item=inv,
					)
				)

		make_gl_entries(gl_entries, cancel=(self.docstatus == 2), update_outstanding="No")

	@frappe.whitelist()
	def create_disbursement_entry(self):
		je = frappe.new_doc("Journal Entry")
		je.voucher_type = "Journal Entry"
		je.company = self.company
		je.remark = "Loan Disbursement entry against Invoice Discounting: " + self.name

		je.append(
			"accounts",
			{
				"account": self.bank_account,
				"debit_in_account_currency": flt(self.total_amount) - flt(self.bank_charges),
				"cost_center": erpnext.get_default_cost_center(self.company),
			},
		)

		if self.bank_charges:
			je.append(
				"accounts",
				{
					"account": self.bank_charges_account,
					"debit_in_account_currency": flt(self.bank_charges),
					"cost_center": erpnext.get_default_cost_center(self.company),
				},
			)

		je.append(
			"accounts",
			{
				"account": self.short_term_loan,
				"credit_in_account_currency": flt(self.total_amount),
				"cost_center": erpnext.get_default_cost_center(self.company),
				"reference_type": "Invoice Discounting",
				"reference_name": self.name,
			},
		)
		for d in self.invoices:
			je.append(
				"accounts",
				{
					"account": self.accounts_receivable_discounted,
					"debit_in_account_currency": flt(d.outstanding_amount),
					"cost_center": erpnext.get_default_cost_center(self.company),
					"reference_type": "Invoice Discounting",
					"reference_name": self.name,
					"party_type": "Customer",
					"party": d.customer,
				},
			)

			je.append(
				"accounts",
				{
					"account": self.accounts_receivable_credit,
					"credit_in_account_currency": flt(d.outstanding_amount),
					"cost_center": erpnext.get_default_cost_center(self.company),
					"reference_type": "Invoice Discounting",
					"reference_name": self.name,
					"party_type": "Customer",
					"party": d.customer,
				},
			)

		return je

	@frappe.whitelist()
	def close_loan(self):
		je = frappe.new_doc("Journal Entry")
		je.voucher_type = "Journal Entry"
		je.company = self.company
		je.remark = "Loan Settlement entry against Invoice Discounting: " + self.name

		je.append(
			"accounts",
			{
				"account": self.short_term_loan,
				"debit_in_account_currency": flt(self.total_amount),
				"cost_center": erpnext.get_default_cost_center(self.company),
				"reference_type": "Invoice Discounting",
				"reference_name": self.name,
			},
		)

		je.append(
			"accounts",
			{
				"account": self.bank_account,
				"credit_in_account_currency": flt(self.total_amount),
				"cost_center": erpnext.get_default_cost_center(self.company),
			},
		)

		if getdate(self.loan_end_date) > getdate(nowdate()):
			paid_amounts = self.get_amounts_paid_on_discounted_account()
			for d in self.invoices:
				outstanding_amount = flt(
					flt(d.outstanding_amount) - flt(paid_amounts.get(d.sales_invoice)),
					d.precision("outstanding_amount"),
				)
				if outstanding_amount > 0:
					je.append(
						"accounts",
						{
							"account": self.accounts_receivable_discounted,
							"credit_in_account_currency": flt(outstanding_amount),
							"cost_center": erpnext.get_default_cost_center(self.company),
							"reference_type": "Invoice Discounting",
							"reference_name": self.name,
							"party_type": "Customer",
							"party": d.customer,
						},
					)

					je.append(
						"accounts",
						{
							"account": self.accounts_receivable_unpaid,
							"debit_in_account_currency": flt(outstanding_amount),
							"cost_center": erpnext.get_default_cost_center(self.company),
							"reference_type": "Invoice Discounting",
							"reference_name": self.name,
							"party_type": "Customer",
							"party": d.customer,
						},
					)

		return je

	def get_amounts_paid_on_discounted_account(self):
		"""Payments against each invoice that were credited to the discounted receivable account.

		The discounting's own entries are left out, as the credit and discounted accounts can be the same.
		"""
		gle = frappe.qb.DocType("GL Entry")
		return frappe._dict(
			(
				frappe.qb.from_(gle)
				.select(
					gle.against_voucher, Sum(gle.credit_in_account_currency - gle.debit_in_account_currency)
				)
				.where(gle.account == self.accounts_receivable_discounted)
				.where(gle.against_voucher_type == "Sales Invoice")
				.where(gle.against_voucher.isin(list({d.sales_invoice for d in self.invoices})))
				.where(gle.voucher_type != "Invoice Discounting")
				.where(gle.is_cancelled == 0)
				.groupby(gle.against_voucher)
			).run()
		)


@frappe.whitelist()
def get_invoices(filters: str | dict):
	filters = frappe._dict(frappe.parse_json(filters))

	if not filters.get("company"):
		frappe.throw(_("Please set company on the Document before requesting for invoices."))

	frappe.has_permission("Company", doc=filters.get("company"), throw=True)
	frappe.has_permission("Invoice Discounting", throw=True)

	si = frappe.qb.DocType("Sales Invoice")
	di = frappe.qb.DocType("Discounted Invoice")

	discounted = frappe.qb.from_(di).select(di.sales_invoice).where(di.docstatus == 1)

	query = frappe.qb.get_query(
		"Sales Invoice",
		fields=["name as sales_invoice", "customer", "posting_date", "outstanding_amount", "debit_to"],
		ignore_permissions=False,
	).where(
		(si.company == filters.company)
		& (si.docstatus == 1)
		& (si.outstanding_amount > 0)
		& si.name.notin(discounted)
	)

	if filters.customer:
		query = query.where(si.customer == filters.customer)
	if filters.from_date:
		query = query.where(si.posting_date >= filters.from_date)
	if filters.to_date:
		query = query.where(si.posting_date <= filters.to_date)
	if filters.min_amount:
		query = query.where(si.base_grand_total >= filters.min_amount)
	if filters.max_amount:
		query = query.where(si.base_grand_total <= filters.max_amount)

	return query.run(as_dict=1)


def get_party_account_based_on_invoice_discounting(sales_invoice):
	party_account = None
	par = frappe.qb.DocType("Invoice Discounting")
	ch = frappe.qb.DocType("Discounted Invoice")
	invoice_discounting = (
		frappe.qb.from_(par)
		.inner_join(ch)
		.on(par.name == ch.parent)
		.select(par.accounts_receivable_discounted, par.accounts_receivable_unpaid, par.status)
		.where((par.docstatus == 1) & (ch.sales_invoice == sales_invoice))
		.run(as_dict=1)
	)
	if invoice_discounting:
		if invoice_discounting[0].status == "Disbursed":
			party_account = invoice_discounting[0].accounts_receivable_discounted
		elif invoice_discounting[0].status == "Settled":
			party_account = invoice_discounting[0].accounts_receivable_unpaid

	return party_account
