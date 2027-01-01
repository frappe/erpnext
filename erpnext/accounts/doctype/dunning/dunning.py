# Copyright (c) 2023, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt
"""
# Accounting

1. Payment of outstanding invoices with dunning amount

		- Debit full amount to bank
		- Credit invoiced amount to receivables
		- Credit dunning amount to interest and similar revenue

		-> Resolves dunning automatically
"""

import json
from collections import Counter, defaultdict

import frappe
from frappe import _
from frappe.contacts.doctype.address.address import get_address_display
from frappe.query_builder import Order
from frappe.query_builder.functions import Sum
from frappe.utils import flt, getdate

from erpnext.controllers.accounts_controller import AccountsController
from erpnext.setup.utils import get_exchange_rate
from erpnext.utilities.message_template import render_message_template


class Dunning(AccountsController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.overdue_payment.overdue_payment import OverduePayment

		address_display: DF.TextEditor | None
		amended_from: DF.Link | None
		base_dunning_amount: DF.Currency
		body_text: DF.TextEditor | None
		closing_text: DF.TextEditor | None
		company: DF.Link
		company_address: DF.Link | None
		company_address_display: DF.TextEditor | None
		contact_display: DF.SmallText | None
		contact_email: DF.Data | None
		contact_mobile: DF.SmallText | None
		contact_person: DF.Link | None
		conversion_rate: DF.Float
		cost_center: DF.Link | None
		currency: DF.Link | None
		customer: DF.Link
		customer_address: DF.Link | None
		customer_name: DF.Data | None
		dunning_amount: DF.Currency
		dunning_fee: DF.Currency
		dunning_type: DF.Link | None
		grand_total: DF.Currency
		income_account: DF.Link | None
		language: DF.Link | None
		letter_head: DF.Link | None
		naming_series: DF.Literal["DUNN-.MM.-.YY.-"]
		overdue_payments: DF.Table[OverduePayment]
		posting_date: DF.Date
		posting_time: DF.Time | None
		rate_of_interest: DF.Float
		spacer: DF.Data | None
		status: DF.Literal["Draft", "Resolved", "Unresolved", "Cancelled"]
		superseded_by: DF.Link | None
		total_interest: DF.Currency
		total_outstanding: DF.Currency
	# end: auto-generated types

	def validate(self):
		self.validate_currency()
		self.set_dunning_fee()
		self.validate_overdue_payment_references()
		self.validate_overdue_payments()
		self.validate_totals()
		if self.docstatus == 0:
			self.status = "Draft"
			self.superseded_by = None
		self.set_party_details()
		self.set_dunning_level()

	def validate_currency(self):
		self.currency = self.currency or self.company_currency
		if self.currency == self.company_currency:
			self.conversion_rate = 1
		elif not self.conversion_rate or (
			self.get_doc_before_save()
			and not self.has_value_changed("conversion_rate")
			and any(self.has_value_changed(field) for field in ("currency", "company", "posting_date"))
		):
			self.conversion_rate = get_exchange_rate(
				self.currency, self.company_currency, self.posting_date, "for_selling"
			)

		if flt(self.conversion_rate) <= 0:
			frappe.throw(
				_("Conversion Rate from {0} to {1} must be greater than zero.").format(
					self.currency, self.company_currency
				)
			)

	def before_submit(self):
		if self.dunning_amount and not self.income_account:
			frappe.throw(_("Income Account is required to collect dunning fees or interest."))
		self.status = "Unresolved"
		self.superseded_by = None

	def set_dunning_fee(self):
		if not self.dunning_type:
			self.dunning_fee = flt(self.dunning_fee)
			return

		default_fee = flt(frappe.get_cached_value("Dunning Type", self.dunning_type, "dunning_fee"))
		previous = self.get_doc_before_save()
		if self.dunning_fee is None or (
			previous
			and previous.dunning_type == self.dunning_type
			and previous.dunning_fee == self.dunning_fee
			and flt(previous.conversion_rate) > 0
			and previous.conversion_rate != self.conversion_rate
			and previous.dunning_fee
			== flt(default_fee / previous.conversion_rate, self.precision("dunning_fee"))
		):
			if flt(self.conversion_rate) <= 0:
				frappe.throw(_("Conversion Rate must be greater than zero."))
			self.dunning_fee = flt(default_fee / self.conversion_rate, self.precision("dunning_fee"))

	def validate_overdue_payment_references(self):
		if not self.overdue_payments:
			return

		invoices = {
			invoice.name: invoice
			for invoice in frappe.get_list(
				"Sales Invoice",
				filters={"name": ("in", {row.sales_invoice for row in self.overdue_payments})},
				fields=[
					"name",
					"customer",
					"company",
					"currency",
					"party_account_currency",
					"docstatus",
					"is_return",
					"is_opening",
					"due_date",
					"conversion_rate",
					"grand_total",
					"rounded_total",
					"outstanding_amount",
				],
				limit_page_length=0,
				ignore_permissions=self.flags.ignore_permissions,
			)
		}
		schedules = (
			{
				schedule.name: schedule
				for schedule in frappe.get_all(
					"Payment Schedule",
					filters={
						"parent": ("in", list(invoices)),
						"parenttype": "Sales Invoice",
						"parentfield": "payment_schedule",
					},
					fields=[
						"name",
						"idx",
						"parent",
						"due_date",
						"outstanding",
						"payment_term",
						"payment_amount",
						"invoice_portion",
						"mode_of_payment",
					],
				)
			}
			if invoices
			else {}
		)
		invoice_schedules = {name: [] for name in invoices}
		for schedule in schedules.values():
			invoice_schedules[schedule.parent].append(schedule)
		schedule_outstanding = {}
		for name, invoice in invoices.items():
			schedule_outstanding.update(get_payment_schedule_outstanding(invoice, invoice_schedules[name]))

		seen_references = set()
		invoice_outstanding = {}

		for row in self.overdue_payments:
			invoice = invoices.get(row.sales_invoice)
			if not invoice or invoice.docstatus != 1 or invoice.is_return:
				frappe.throw(_("Row #{0}: Select an accessible, submitted Sales Invoice.").format(row.idx))

			for field in ("customer", "company", "currency"):
				if invoice.get(field) != self.get(field):
					frappe.throw(
						_("Row #{0}: Sales Invoice {1} must have the same {2} as this Dunning.").format(
							row.idx, row.sales_invoice, _(self.meta.get_label(field))
						)
					)

			schedule = schedules.get(row.payment_schedule)
			if row.payment_schedule or invoice.is_opening != "Yes" or invoice_schedules[invoice.name]:
				if not schedule or schedule.parent != row.sales_invoice:
					frappe.throw(
						_("Row #{0}: Payment Schedule must belong to the selected Sales Invoice.").format(
							row.idx
						)
					)

			reference = schedule or invoice
			reference_type = _("Payment Schedule") if schedule else _("Sales Invoice")
			reference_key = (row.sales_invoice, row.payment_schedule or "")
			if reference_key in seen_references:
				frappe.throw(
					_("Row #{0}: {1} is already included in this Dunning.").format(row.idx, reference_type)
				)
			seen_references.add(reference_key)

			if schedule:
				for field in ("payment_term", "mode_of_payment", "payment_amount", "invoice_portion"):
					if field in ("payment_amount", "invoice_portion"):
						matches = flt(row.get(field), row.precision(field)) == flt(
							schedule.get(field), row.precision(field)
						)
					else:
						matches = (row.get(field) or "") == (schedule.get(field) or "")
					if not matches:
						frappe.throw(
							_("Row #{0}: {1} must match the Payment Schedule.").format(
								row.idx, _(row.meta.get_label(field))
							)
						)
			else:
				row.payment_term = None
				row.mode_of_payment = None
				row.payment_amount = invoice.rounded_total or invoice.grand_total
				row.invoice_portion = 100

			if (
				not row.due_date
				or not reference.due_date
				or getdate(row.due_date) != getdate(reference.due_date)
			):
				frappe.throw(_("Row #{0}: Due Date must match the {1}.").format(row.idx, reference_type))
			if getdate(reference.due_date) >= getdate(self.posting_date):
				frappe.throw(
					_("Row #{0}: Payment must be overdue on the Dunning Posting Date.").format(row.idx)
				)

			outstanding = (
				schedule_outstanding[schedule.name] if schedule else get_invoice_outstanding(invoice)
			)

			invoice_outstanding[row.sales_invoice] = invoice_outstanding.get(row.sales_invoice, 0) + flt(
				row.outstanding
			)
			if (
				flt(row.outstanding, row.precision("outstanding")) <= 0
				or flt(invoice.outstanding_amount) <= 0
				or flt(row.outstanding, row.precision("outstanding"))
				> flt(outstanding, row.precision("outstanding"))
				or (
					invoice.party_account_currency == invoice.currency
					and flt(invoice_outstanding[row.sales_invoice], row.precision("outstanding"))
					> flt(invoice.outstanding_amount, row.precision("outstanding"))
				)
			):
				frappe.throw(
					_(
						"Row #{0}: Outstanding must be positive and cannot exceed the unpaid invoice or installment amount."
					).format(row.idx)
				)

	def validate_overdue_payments(self):
		daily_interest = self.rate_of_interest / 100 / 365
		paid_dunning_dates = self.get_paid_dunning_dates()

		for row in self.overdue_payments:
			row.overdue_days = (getdate(self.posting_date) - getdate(row.due_date)).days or 0
			row.interest_from = paid_dunning_dates.get(
				(row.sales_invoice, row.payment_schedule or None), row.due_date
			)
			interest_days = max((getdate(self.posting_date) - getdate(row.interest_from)).days, 0)
			row.interest = flt(row.outstanding * daily_interest * interest_days, row.precision("interest"))

	def get_paid_dunning_dates(self) -> dict:
		# interest up to a paid dunning's date has already been collected
		invoices = {row.sales_invoice for row in self.overdue_payments if row.sales_invoice}
		earlier_rows = get_earlier_dunning_rows(invoices, exclude_dunning=self.name or "") if invoices else []
		if not earlier_rows:
			return {}

		paid_amounts = get_paid_dunning_amounts({row.parent for row in earlier_rows})
		precision = self.precision("base_dunning_amount")
		paid_dunning_dates = {}
		# rows come latest dunning first, so the first paid one per installment wins
		for row in earlier_rows:
			key = (row.sales_invoice, row.payment_schedule or None)
			if key not in paid_dunning_dates and flt(paid_amounts.get(row.parent), precision) >= flt(
				row.base_dunning_amount, precision
			):
				paid_dunning_dates[key] = row.posting_date

		return paid_dunning_dates

	def validate_totals(self):
		total_outstanding = sum(row.outstanding for row in self.overdue_payments)
		total_interest = sum(row.interest for row in self.overdue_payments)
		dunning_amount = total_interest + self.dunning_fee

		self.total_outstanding = flt(total_outstanding, self.precision("total_outstanding"))
		self.total_interest = flt(total_interest, self.precision("total_interest"))
		self.dunning_amount = flt(dunning_amount, self.precision("dunning_amount"))
		self.base_dunning_amount = flt(
			self.dunning_amount * self.conversion_rate, self.precision("base_dunning_amount")
		)
		self.grand_total = flt(total_outstanding + dunning_amount, self.precision("grand_total"))

	def set_party_details(self):
		from erpnext.accounts.party import _get_party_details

		party_details = _get_party_details(
			self.customer,
			ignore_permissions=self.flags.ignore_permissions,
			doctype=self.doctype,
			company=self.company,
			posting_date=self.get("posting_date"),
			fetch_payment_terms_template=False,
			party_address=self.customer_address,
			company_address=self.get("company_address"),
		)
		for field in [
			"customer_address",
			"address_display",
			"company_address",
			"contact_person",
			"contact_display",
			"contact_mobile",
		]:
			self.set(field, party_details.get(field))

		self.set("company_address_display", get_address_display(self.company_address))

	def set_dunning_level(self):
		if not self.overdue_payments:
			return

		past_dunnings = Counter(
			(row.sales_invoice, row.payment_schedule or None)
			for row in frappe.get_all(
				"Overdue Payment",
				filters={
					"sales_invoice": ("in", {row.sales_invoice for row in self.overdue_payments}),
					"parent": ("!=", self.name),
					"docstatus": 1,
				},
				fields=["sales_invoice", "payment_schedule"],
			)
		)
		for row in self.overdue_payments:
			row.dunning_level = past_dunnings[(row.sales_invoice, row.payment_schedule or None)] + 1

	def get_unpaid_base_dunning_amount(self, ignore_successors=False):
		"""Interest and dunning fee that is still to be collected, in company currency."""
		if not self.base_dunning_amount:
			return 0.0

		unpaid_amount = flt(
			flt(self.base_dunning_amount) - get_paid_dunning_amount(self.name),
			self.precision("base_dunning_amount"),
		)
		if unpaid_amount > 0 and not ignore_successors and self.get_settled_successor():
			return 0.0
		return unpaid_amount

	def get_settled_successor(self):
		"""Find a paid later notice covering every installment and the earlier charges."""
		payment_schedules = {row.payment_schedule for row in self.overdue_payments}
		if self.docstatus != 1 or not payment_schedules or not all(payment_schedules):
			return

		precision = self.precision("dunning_amount")

		for row in frappe.get_all(
			"Dunning",
			filters=[
				["Dunning", "docstatus", "=", 1],
				["Dunning", "customer", "=", self.customer],
				["Dunning", "company", "=", self.company],
				["Dunning", "currency", "=", self.currency],
				["Dunning", "posting_date", ">=", self.posting_date],
				["Overdue Payment", "payment_schedule", "in", list(payment_schedules)],
			],
			or_filters=[
				["Dunning", "posting_date", ">", self.posting_date],
				["Dunning", "creation", ">", self.creation],
			],
			# creation is selected so postgres keeps the default oldest-first order under DISTINCT
			fields=["name", "creation"],
			distinct=True,
		):
			successor = frappe.get_doc("Dunning", row.name)
			if flt(successor.dunning_amount, precision) < flt(self.dunning_amount, precision):
				continue
			if not payment_schedules.issubset(
				{payment.payment_schedule for payment in successor.overdue_payments}
			):
				continue
			if successor.get_unpaid_overdue_payments():
				continue
			if successor.get_unpaid_base_dunning_amount(ignore_successors=True) <= 0:
				return successor.name

	def get_unpaid_dunning_amount(self):
		"""Interest and dunning fee that is still to be collected, in the dunning currency."""
		return flt(
			self.get_unpaid_base_dunning_amount() / (flt(self.conversion_rate) or 1),
			self.precision("dunning_amount"),
		)

	def get_unpaid_overdue_payments(self, in_account_currency=False):
		"""Overdue payments with their outstanding as of now, not as of dunning creation."""
		if not self.overdue_payments:
			return []

		invoices, payment_schedules = get_invoices_with_payment_schedules(self.overdue_payments)
		return [
			(row, outstanding)
			for row in self.overdue_payments
			if (
				outstanding := get_current_outstanding(
					row,
					invoices.get(row.sales_invoice),
					payment_schedules[row.sales_invoice],
					in_account_currency=in_account_currency,
				)
			)
			> 0
		]

	def before_cancel(self):
		super().before_cancel()
		self.status = "Cancelled"

	def on_cancel(self):
		super().on_cancel()
		self.ignore_linked_doctypes = [
			"GL Entry",
			"Stock Ledger Entry",
			"Repost Item Valuation",
			"Repost Payment Ledger",
			"Repost Payment Ledger Items",
			"Repost Accounting Ledger",
			"Repost Accounting Ledger Items",
			"Unreconcile Payment",
			"Unreconcile Payment Entries",
			"Payment Ledger Entry",
			"Serial and Batch Bundle",
		]

	@frappe.whitelist()
	def get_dunning_letter_text(self):
		DOCTYPE = "Dunning Letter Text"
		FIELDS = ["body_text", "closing_text", "language"]

		if not self.dunning_type:
			return

		filters = {"parent": self.dunning_type, "is_default_language": 1}

		if self.language:
			filters.pop("is_default_language")
			filters["language"] = self.language

		letter_text = frappe.db.get_value(DOCTYPE, filters, FIELDS, as_dict=True)

		if not letter_text:
			msg = (
				_("Dunning Letter for Dunning Type {0} in language '{1}' not found.").format(
					frappe.bold(self.dunning_type), frappe.bold(self.language)
				)
				if self.language
				else _("Dunning Letter for Dunning Type {0} not found.").format(
					frappe.bold(self.dunning_type)
				)
			)
			frappe.msgprint(msg, alert=True, indicator="yellow")

		source = _("Dunning Letter Text of Dunning Type {0}").format(frappe.bold(self.dunning_type))
		self.body_text = (
			render_message_template(letter_text.body_text, self.as_dict(), source) if letter_text else None
		)
		self.closing_text = (
			render_message_template(letter_text.closing_text, self.as_dict(), source) if letter_text else None
		)
		self.language = letter_text.language if letter_text else self.language


def get_invoice_outstanding(invoice):
	"""Return the invoice balance in its transaction currency."""
	if invoice.party_account_currency != invoice.currency:
		return flt(invoice.outstanding_amount) / flt(invoice.conversion_rate)
	return flt(invoice.outstanding_amount)


def get_payment_schedule_outstanding(invoice, payment_schedule, in_account_currency=False):
	"""Apply payments without term allocations to the oldest installments first."""
	outstanding = {row.name: flt(row.outstanding) for row in payment_schedule}
	invoice_outstanding = flt(invoice.outstanding_amount)
	if invoice.party_account_currency != invoice.currency:
		if in_account_currency:
			outstanding = {
				name: amount * flt(invoice.conversion_rate) for name, amount in outstanding.items()
			}
		else:
			invoice_outstanding = get_invoice_outstanding(invoice)

	unallocated_payment = max(sum(outstanding.values()) - invoice_outstanding, 0)
	for row in sorted(payment_schedule, key=lambda row: (getdate(row.due_date), row.idx)):
		paid_amount = min(outstanding[row.name], unallocated_payment)
		unallocated_payment -= paid_amount
		outstanding[row.name] -= paid_amount

	return outstanding


def update_linked_dunnings(doc, previous_outstanding_amount):
	if (
		doc.doctype != "Sales Invoice"
		or doc.is_return
		or previous_outstanding_amount == doc.outstanding_amount
	):
		return

	dunnings = frappe.get_all(
		"Overdue Payment", filters={"sales_invoice": doc.name, "docstatus": 1}, pluck="parent"
	)
	if not dunnings:
		return

	dunnings = frappe.get_all(
		"Dunning",
		filters={
			"name": ("in", get_related_dunnings(dunnings)),
			"docstatus": 1,
			"status": "Unresolved" if doc.outstanding_amount < previous_outstanding_amount else "Resolved",
		},
		pluck="name",
	)
	for name in dunnings:
		dunning = frappe.get_doc("Dunning", name)
		set_dunning_status(
			dunning, bool(dunning.get_unpaid_overdue_payments()), respect_manual_resolution=True
		)


def update_dunnings_linked_to_payment(payment_entry):
	"""Refresh dunnings whose interest and fee are settled by this payment."""
	referenced_dunnings = {row.dunning for row in payment_entry.get("deductions") if row.dunning}
	if not referenced_dunnings:
		return

	for name in get_related_dunnings(referenced_dunnings):
		dunning = frappe.get_doc("Dunning", name)
		if dunning.docstatus != 1:
			continue

		set_dunning_status(
			dunning,
			bool(dunning.get_unpaid_overdue_payments()),
			respect_manual_resolution=name not in referenced_dunnings,
		)


def update_superseded_dunnings():
	for name in frappe.get_all("Dunning", filters={"docstatus": 1, "status": "Unresolved"}, pluck="name"):
		dunning = frappe.get_doc("Dunning", name)
		if not dunning.get_unpaid_overdue_payments():
			set_dunning_status(dunning, False)


def set_dunning_status(dunning, has_outstanding_payments: bool, respect_manual_resolution: bool = False):
	"""A dunning is only resolved once the invoiced sum *and* its interest and fee are paid."""
	# resolving by hand waives the interest, only an invoice that is owed again reopens it
	if (
		respect_manual_resolution
		and dunning.status == "Resolved"
		and not dunning.superseded_by
		and not has_outstanding_payments
	):
		return

	has_unpaid_dunning_amount = dunning.get_unpaid_base_dunning_amount(ignore_successors=True) > 0
	superseded_by = (
		dunning.get_settled_successor()
		if has_unpaid_dunning_amount and not has_outstanding_payments
		else None
	)
	new_status = (
		"Unresolved"
		if has_outstanding_payments or (has_unpaid_dunning_amount and not superseded_by)
		else "Resolved"
	)
	if dunning.status != new_status or dunning.superseded_by != superseded_by:
		dunning.db_set({"status": new_status, "superseded_by": superseded_by}, notify=True)


def get_paid_dunning_amount(dunning: str) -> float:
	"""Interest and fee collected for this dunning, in company currency."""
	return get_paid_dunning_amounts([dunning]).get(dunning, 0.0)


def get_paid_dunning_amounts(dunnings) -> dict:
	deduction = frappe.qb.DocType("Payment Entry Deduction")
	payment_entry = frappe.qb.DocType("Payment Entry")
	dunning_doc = frappe.qb.DocType("Dunning")

	paid = (
		frappe.qb.from_(deduction)
		.join(payment_entry)
		.on(payment_entry.name == deduction.parent)
		.join(dunning_doc)
		.on(dunning_doc.name == deduction.dunning)
		.select(deduction.dunning, Sum(deduction.amount))
		.where(
			(deduction.dunning.isin(list(dunnings)))
			& (payment_entry.docstatus == 1)
			& (payment_entry.payment_type == "Receive")
			& (payment_entry.party_type == "Customer")
			& (payment_entry.party == dunning_doc.customer)
			& (payment_entry.company == dunning_doc.company)
			& (deduction.account == dunning_doc.income_account)
			& (deduction.amount < 0)
		)
		.groupby(deduction.dunning)
	).run()

	# the dunning amount is booked as a negative deduction, against the income account
	return {dunning: -flt(amount) for dunning, amount in paid}


def get_earlier_dunning_rows(invoices, exclude_dunning: str) -> list:
	overdue_payment = frappe.qb.DocType("Overdue Payment")
	dunning = frappe.qb.DocType("Dunning")

	return (
		frappe.qb.from_(overdue_payment)
		.join(dunning)
		.on(dunning.name == overdue_payment.parent)
		.select(
			overdue_payment.parent,
			overdue_payment.sales_invoice,
			overdue_payment.payment_schedule,
			dunning.posting_date,
			dunning.base_dunning_amount,
		)
		.where(
			(overdue_payment.parenttype == "Dunning")
			& (overdue_payment.sales_invoice.isin(list(invoices)))
			& (overdue_payment.parent != exclude_dunning)
			& (overdue_payment.interest > 0)
			& (dunning.docstatus == 1)
		)
		.orderby(dunning.posting_date, order=Order.desc)
		.orderby(dunning.creation, order=Order.desc)
	).run(as_dict=True)


def get_invoices_with_payment_schedules(overdue_payments) -> tuple[dict, defaultdict]:
	"""Live invoice balances and payment schedules of the overdue payments' invoices."""
	invoices = {
		invoice.name: invoice
		for invoice in frappe.get_all(
			"Sales Invoice",
			filters={"name": ("in", {row.sales_invoice for row in overdue_payments})},
			fields=["name", "outstanding_amount", "currency", "party_account_currency", "conversion_rate"],
		)
	}

	payment_schedules = defaultdict(list)
	if invoices_with_schedule := {row.sales_invoice for row in overdue_payments if row.payment_schedule}:
		for row in frappe.get_all(
			"Payment Schedule",
			filters={"parent": ("in", invoices_with_schedule), "parenttype": "Sales Invoice"},
			fields=["parent", "name", "idx", "due_date", "outstanding"],
		):
			payment_schedules[row.parent].append(row)

	return invoices, payment_schedules


def get_current_outstanding(overdue_payment, invoice, payment_schedule, in_account_currency=False) -> float:
	"""Return the live outstanding in transaction currency, or in receivable-account currency."""
	outstanding = flt(overdue_payment.outstanding)
	if in_account_currency and invoice.currency != invoice.party_account_currency:
		outstanding = flt(
			outstanding * flt(invoice.conversion_rate), overdue_payment.precision("outstanding")
		)
	if overdue_payment.payment_schedule:
		schedule_outstanding = get_payment_schedule_outstanding(
			invoice, payment_schedule, in_account_currency=in_account_currency
		)
		outstanding = min(outstanding, schedule_outstanding.get(overdue_payment.payment_schedule, 0))
	elif not in_account_currency:
		outstanding = min(outstanding, get_invoice_outstanding(invoice))

	if flt(invoice.outstanding_amount) <= 0 or outstanding <= 0:
		return 0.0

	if in_account_currency or invoice.currency == invoice.party_account_currency:
		outstanding = min(outstanding, flt(invoice.outstanding_amount))

	return outstanding


def get_related_dunnings(dunnings):
	payment_schedules = frappe.get_all(
		"Overdue Payment",
		filters={"parent": ("in", dunnings), "docstatus": 1},
		pluck="payment_schedule",
	)
	return set(dunnings) | set(
		frappe.get_all(
			"Overdue Payment",
			filters={"payment_schedule": ("in", payment_schedules), "docstatus": 1},
			pluck="parent",
		)
	)
