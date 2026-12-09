# Copyright (c) 2015, Frappe Technologies Pvt. Ltd.
# License: GNU General Public License v3. See license.txt


from collections import OrderedDict

import frappe
from frappe import _, qb, query_builder, scrub
from frappe.permissions import get_allowed_docs_for_doctype
from frappe.query_builder import Criterion
from frappe.query_builder.functions import Substring, Sum
from frappe.utils import cint, cstr, flt, getdate, nowdate

import erpnext
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	BLANK_ACCOUNTING_DIMENSION,
	get_accounting_dimensions,
	get_dimension_filter_condition,
	get_dimension_filter_values,
)
from erpnext.accounts.utils import (
	build_qb_match_conditions,
	get_advance_payment_doctypes,
	get_currency_precision,
	get_party_types_from_account_type,
)

#  This report gives a summary of all Outstanding Invoices considering the following

#  1. Invoice can be booked via Sales/Purchase Invoice or Journal Entry
#  2. Report handles both receivable and payable
#  3. Key balances for each row are "Invoiced Amount", "Paid Amount", "Credit/Debit Note Amount", "Oustanding Amount"
#  4. For explicit payment terms in invoice (example: 30% advance, 30% on delivery, 40% post delivery),
#     the invoice will be broken up into multiple rows, one for each payment term
#  5. If there are payments after the report date (post dated), these will be updated in additional columns
#     for future amount
#  6. Configurable Ageing Groups (0-30, 30-60 etc) can be set via filters
#  7. For overpayment against an invoice with payment terms, there will be an additional row
#  8. Invoice details like Sales Persons, Delivery Notes are also fetched comma separated
#  9. Report amounts are in party currency if in_party_currency is selected, otherwise company currency
# 10. This report is based on Payment Ledger Entries


def execute(filters=None):
	args = {
		"account_type": "Receivable",
		"naming_by": ["Selling Settings", "cust_master_name"],
	}
	return ReceivablePayableReport(filters).run(args)


class ReceivablePayableReport:
	def __init__(self, filters=None):
		self.filters = frappe._dict(filters or {})
		self.qb_selection_filter = []
		self.ple = qb.DocType("Payment Ledger Entry")
		self.sales_person_records = None
		self.filters.report_date = getdate(self.filters.report_date or nowdate())
		self.age_as_on = (
			getdate(nowdate())
			if "age_as_on" not in self.filters or self.filters.age_as_on == "Today"
			else self.filters.report_date
		)

		if not self.filters.range:
			self.filters.range = "30, 60, 90, 120"
		self.ranges = [num.strip() for num in self.filters.range.split(",") if num.strip().isdigit()]
		self.range_numbers = [num for num in range(1, len(self.ranges) + 2)]
		self.ple_fetch_method = (
			frappe.get_single_value("Accounts Settings", "receivable_payable_fetch_method")
			or "Buffered Cursor"
		)  # Fail Safe
		self.advance_payment_doctypes = frappe.get_hooks(
			"advance_payment_receivable_doctypes"
		) + frappe.get_hooks("advance_payment_payable_doctypes")

	def run(self, args):
		self.filters.update(args)
		self.set_defaults()
		self.party_naming_by = frappe.db.get_single_value(args.get("naming_by")[0], args.get("naming_by")[1])
		self.get_columns()
		self.get_data()
		self.get_chart_data()
		return self.columns, self.data, None, self.chart, None, self.skip_total_row

	def set_defaults(self):
		if not self.filters.get("company"):
			self.filters.company = frappe.db.get_single_value("Global Defaults", "default_company")
		self.company_currency = frappe.get_cached_value(
			"Company", self.filters.get("company"), "default_currency"
		)
		self.currency_precision = get_currency_precision() or 2
		self.dr_or_cr = "debit" if self.filters.account_type == "Receivable" else "credit"
		self.account_type = self.filters.account_type
		self.party_type = get_party_types_from_account_type(self.account_type)
		self.party_details = {}
		self.invoices = set()
		self.sales_person_records = None
		self.skip_total_row = 0
		self.advance_payment_doctypes = get_advance_payment_doctypes()

		if self.filters.get("group_by_party"):
			self.previous_party = ""
			self.total_row_map = {}
			self.skip_total_row = 1

		if self.filters.get("in_party_currency"):
			if self.filters.get("party") and len(self.filters.get("party")) == 1:
				self.skip_total_row = 0
			else:
				self.skip_total_row = 1

	def get_data(self):
		self.get_sales_invoices_or_customers_based_on_sales_person()
		self.get_invoices_based_on_sales_partner()

		# Get invoice details like bill_no, due_date etc for all invoices
		self.get_invoice_details()

		# fetch future payments against invoices
		self.get_future_payments()

		# Get return entries
		if not self.filters.party_type or self.filters.party_type in ["Customer", "Supplier"]:
			self.get_return_entries()

		# Get Exchange Rate Revaluations
		self.get_exchange_rate_revaluations()

		self.prepare_ple_query()
		self.data = []
		self.voucher_balance = OrderedDict()

		if self.ple_fetch_method == "Buffered Cursor":
			self.fetch_ple_in_buffered_cursor()
		elif self.ple_fetch_method == "UnBuffered Cursor":
			self.fetch_ple_in_unbuffered_cursor()

		# Build delivery note map against all sales invoices
		self.build_delivery_note_map()

		self.build_data()

	def fetch_ple_in_buffered_cursor(self):
		self.ple_entries = self.ple_query.run(as_dict=True)

		for ple in self.ple_entries:
			self.init_voucher_balance(ple)  # invoiced, paid, credit_note, outstanding

		self.set_applied_separate_account_advances()
		# This is unavoidable. Initialization and allocation cannot happen in same loop
		for ple in self.ple_entries:
			self.update_voucher_balance(ple)

		delattr(self, "ple_entries")

	def fetch_ple_in_unbuffered_cursor(self):
		self.ple_entries = []
		with frappe.db.unbuffered_cursor():
			for ple in self.ple_query.run(as_dict=True, as_iterator=True):
				self.init_voucher_balance(ple)  # invoiced, paid, credit_note, outstanding
				self.ple_entries.append(ple)

		self.set_applied_separate_account_advances()
		# This is unavoidable. Initialization and allocation cannot happen in same loop
		for ple in self.ple_entries:
			self.update_voucher_balance(ple)
		delattr(self, "ple_entries")

	def set_applied_separate_account_advances(self):
		"""Advances booked in a separate account whose rows move an applied part out of that account.

		When such an advance is allocated, the Payment Entry posts the allocated amount back to its
		advance account against itself. That row lowers what is left of the advance: it is not an
		amount invoiced. A refund booked in the advance account also posts against itself, so only
		advances in the direction of the report's side are listed."""
		candidates = {
			ple.voucher_no
			for ple in self.ple_entries
			if ple.voucher_type == "Payment Entry"
			and ple.voucher_no == ple.against_voucher_no
			and ple.amount > 0
		}
		self.applied_separate_account_advances = set()
		if candidates:
			self.applied_separate_account_advances = set(
				frappe.get_all(
					"Payment Entry",
					filters={
						"name": ["in", list(candidates)],
						"book_advance_payments_in_separate_party_account": 1,
						"payment_type": "Receive" if self.account_type == "Receivable" else "Pay",
					},
					pluck="name",
				)
			)

	def build_voucher_dict(self, ple):
		return frappe._dict(
			voucher_type=ple.voucher_type,
			voucher_no=ple.voucher_no,
			party=ple.party,
			party_account=ple.account,
			posting_date=ple.posting_date,
			account_currency=ple.account_currency,
			cost_center=ple.cost_center,
			remarks=ple.remarks,
			invoiced=0.0,
			paid=0.0,
			credit_note=0.0,
			outstanding=0.0,
			invoiced_in_account_currency=0.0,
			paid_in_account_currency=0.0,
			credit_note_in_account_currency=0.0,
			outstanding_in_account_currency=0.0,
		)

	def init_voucher_balance(self, ple):
		if self.filters.get("ignore_accounts"):
			key = (ple.voucher_type, ple.voucher_no, ple.party)
		else:
			key = (ple.account, ple.voucher_type, ple.voucher_no, ple.party)

		if key not in self.voucher_balance:
			self.voucher_balance[key] = self.build_voucher_dict(ple)

		if (ple.voucher_type == ple.against_voucher_type and ple.voucher_no == ple.against_voucher_no) or (
			ple.voucher_type in ("Payment Entry", "Journal Entry")
			and ple.against_voucher_type in self.advance_payment_doctypes
		):
			self.voucher_balance[key].cost_center = ple.cost_center
			self.voucher_balance[key].project = ple.project

		self.get_invoices(ple)

		if self.filters.get("group_by_party"):
			self.init_subtotal_row(ple.party)

		if self.filters.get("group_by_party") and not self.filters.get("in_party_currency"):
			self.init_subtotal_row("Total")

	def get_invoices(self, ple):
		if ple.voucher_type in ("Sales Invoice", "Purchase Invoice"):
			if self.sales_person_records is not None:
				if ple.voucher_no in self.sales_person_records.get(
					"Sales Invoice", []
				) or ple.party in self.sales_person_records.get("Customer", []):
					self.invoices.add(ple.voucher_no)
			else:
				self.invoices.add(ple.voucher_no)

	def init_subtotal_row(self, party):
		if not self.total_row_map.get(party):
			self.total_row_map.setdefault(party, {"party": party, "bold": 1})

			for field in self.get_currency_fields():
				self.total_row_map[party][field] = 0.0

	def get_currency_fields(self):
		return [
			"invoiced",
			"paid",
			"credit_note",
			"outstanding",
			*[f"range{i}" for i in [0, *self.range_numbers]],
			"future_amount",
			"remaining_balance",
		]

	def get_voucher_balance(self, ple):
		if self.sales_person_records is not None:
			if not (
				ple.party in self.sales_person_records.get("Customer", [])
				or ple.against_voucher_no in self.sales_person_records.get("Sales Invoice", [])
			):
				return

		if self.filters.get("sales_partner"):
			# a return is folded onto the invoice it settles, so match that invoice's
			# partner (like the sales_person filter above), not the return's own
			if ple.against_voucher_no not in self.sales_partner_invoices:
				return

		if self.filters.get("ignore_accounts"):
			key = (ple.against_voucher_type, ple.against_voucher_no, ple.party)
		else:
			key = (ple.account, ple.against_voucher_type, ple.against_voucher_no, ple.party)

		# If payment is made against credit note
		# and credit note is made against a Sales Invoice
		# then consider the payment against original sales invoice.
		if ple.against_voucher_type in ("Sales Invoice", "Purchase Invoice"):
			if ple.against_voucher_no in self.return_entries:
				return_against = self.return_entries.get(ple.against_voucher_no)
				if return_against:
					if self.filters.get("ignore_accounts"):
						key = (ple.against_voucher_type, return_against, ple.party)
					else:
						key = (ple.account, ple.against_voucher_type, return_against, ple.party)

		row = self.voucher_balance.get(key)

		# Build and use a separate row for Employee Advances.
		# This allows Payments or Journals made against Emp Advance to be processed.
		if not row and (
			ple.against_voucher_type == "Payroll Entry"
			or (ple.against_voucher_type == "Employee Advance" and self.filters.handle_employee_advances)
			or (
				ple.against_voucher_type == "Exchange Rate Revaluation"
				and self.filters.for_revaluation_journals
			)
		):
			_d = self.build_voucher_dict(ple)
			_d.voucher_type = ple.against_voucher_type
			_d.voucher_no = ple.against_voucher_no
			row = self.voucher_balance[key] = _d

		if not row:
			# no invoice, this is an invoice / stand-alone payment / credit note
			if self.filters.get("ignore_accounts"):
				row = self.voucher_balance.get((ple.voucher_type, ple.voucher_no, ple.party))
			else:
				row = self.voucher_balance.get((ple.account, ple.voucher_type, ple.voucher_no, ple.party))

		row.party_type = ple.party_type
		return row

	def update_voucher_balance(self, ple):
		# get the row where this balance needs to be updated
		# if its a payment, it will return the linked invoice or will be considered as advance
		row = self.get_voucher_balance(ple)
		if not row:
			return

		if self.filters.get("in_party_currency") or self.filters.get("party_account"):
			amount = ple.amount_in_account_currency
		else:
			amount = ple.amount
		amount_in_account_currency = ple.amount_in_account_currency

		# update voucher
		if ple.amount > 0:
			if (
				ple.voucher_type in ["Journal Entry", "Payment Entry"]
				and (
					ple.voucher_no != ple.against_voucher_no
					or ple.voucher_no in self.applied_separate_account_advances
				)
				and ple.against_voucher_type != "Payroll Entry"
			):
				row.paid -= amount
				row.paid_in_account_currency -= amount_in_account_currency
			else:
				row.invoiced += amount
				row.invoiced_in_account_currency += amount_in_account_currency
		else:
			if self.is_invoice(ple):
				if row.voucher_no == ple.voucher_no == ple.against_voucher_no and not self.is_return(ple):
					row.paid -= amount
					row.paid_in_account_currency -= amount_in_account_currency
				else:
					row.credit_note -= amount
					row.credit_note_in_account_currency -= amount_in_account_currency
			else:
				row.paid -= amount
				row.paid_in_account_currency -= amount_in_account_currency

	def update_sub_total_row(self, row, party):
		total_row = self.total_row_map.get(party)

		if total_row:
			for field in self.get_currency_fields():
				total_row[field] += row.get(field, 0.0)
			total_row["currency"] = row.get("currency", "")

	def append_subtotal_row(self, party):
		sub_total_row = self.total_row_map.get(party)

		if sub_total_row:
			self.data.append(sub_total_row)
			self.data.append({})
			self.update_sub_total_row(sub_total_row, "Total")

	def build_data(self):
		# set outstanding for all the accumulated balances
		# as we can use this to filter out invoices without outstanding
		for _key, row in self.voucher_balance.items():
			row.outstanding = flt(row.invoiced - row.paid - row.credit_note, self.currency_precision)
			row.outstanding_in_account_currency = flt(
				row.invoiced_in_account_currency
				- row.paid_in_account_currency
				- row.credit_note_in_account_currency,
				self.currency_precision,
			)

			row.invoice_grand_total = row.invoiced

			must_consider = False
			if self.filters.get("for_revaluation_journals"):
				if (abs(row.outstanding) >= 1.0 / 10**self.currency_precision) or (
					abs(row.outstanding_in_account_currency) >= 1.0 / 10**self.currency_precision
				):
					must_consider = True
			else:
				if (abs(row.outstanding) >= 1.0 / 10**self.currency_precision) and (
					(abs(row.outstanding_in_account_currency) >= 1.0 / 10**self.currency_precision)
					or (row.voucher_no in self.err_journals)
				):
					must_consider = True

			if must_consider:
				# non-zero oustanding, we must consider this row

				if self.is_invoice(row) and self.filters.based_on_payment_terms:
					# is an invoice, allocate based on fifo
					# adds a list `payment_terms` which contains new rows for each term
					self.allocate_outstanding_based_on_payment_terms(row)

					if row.payment_terms:
						# make separate rows for each payment term
						for d in row.payment_terms:
							if d.outstanding > 0:
								self.append_row(d)

						# if there is overpayment, add another row
						self.allocate_extra_payments_or_credits(row)
					else:
						self.append_row(row)
				else:
					self.append_row(row)

		if self.filters.get("group_by_party"):
			self.append_subtotal_row(self.previous_party)
			if self.data:
				self.data.append(self.total_row_map.get("Total", {}))

	def append_row(self, row):
		self.allocate_future_payments(row)
		self.set_invoice_details(row)
		self.set_party_details(row)
		self.set_ageing(row)

		if self.filters.get("group_by_party"):
			self.update_sub_total_row(row, row.party)
			if self.previous_party and (self.previous_party != row.party):
				self.append_subtotal_row(self.previous_party)
			self.previous_party = row.party

		self.data.append(row)

	def set_invoice_details(self, row):
		invoice_details = self.invoice_details.get(row.voucher_no, {})
		if row.due_date:
			invoice_details.pop("due_date", None)
		row.update(invoice_details)

		if row.voucher_type == "Sales Invoice":
			if self.filters.show_delivery_notes:
				self.set_delivery_notes(row)

			if self.filters.show_sales_person and row.sales_team:
				row.sales_person = ", ".join(row.sales_team)
				del row["sales_team"]

	def set_delivery_notes(self, row):
		delivery_notes = self.delivery_notes.get(row.voucher_no, [])
		if delivery_notes:
			row.delivery_notes = ", ".join(delivery_notes)

	def build_delivery_note_map(self):
		if self.invoices and self.filters.show_delivery_notes:
			self.delivery_notes = frappe._dict()

			# delivery note link inside sales invoice
			si_against_dn = frappe.get_all(
				"Sales Invoice Item",
				filters={"docstatus": 1, "parent": ["in", list(self.invoices)]},
				fields=["parent", "delivery_note"],
			)

			for d in si_against_dn:
				if d.delivery_note:
					self.delivery_notes.setdefault(d.parent, set()).add(d.delivery_note)

			dn_against_si = frappe.get_all(
				"Delivery Note Item",
				filters={"against_sales_invoice": ["in", list(self.invoices)]},
				fields=["parent", "against_sales_invoice"],
				distinct=True,
			)

			for d in dn_against_si:
				self.delivery_notes.setdefault(d.against_sales_invoice, set()).add(d.parent)

	def get_invoice_details(self):
		self.invoice_details = frappe._dict()
		if self.account_type == "Receivable":
			# nosemgrep
			si_list = frappe.get_list(
				"Sales Invoice",
				filters={
					"posting_date": ("<=", self.filters.report_date),
					"company": self.filters.company,
					"docstatus": 1,
				},
				fields=["name", "due_date", "po_no", "sales_partner", "is_return"],
			)
			for d in si_list:
				self.invoice_details.setdefault(d.name, d)

			# Get Sales Team
			if self.filters.show_sales_person:
				sales_team = frappe.get_all(
					"Sales Team",
					filters={"parenttype": "Sales Invoice"},
					fields=["parent", "sales_person"],
				)
				for d in sales_team:
					self.invoice_details.setdefault(d.parent, {}).setdefault("sales_team", []).append(
						d.sales_person
					)

		if self.account_type == "Payable":
			# nosemgrep
			invoices = frappe.get_list(
				"Purchase Invoice",
				filters={
					"posting_date": ("<=", self.filters.report_date),
					"company": self.filters.company,
					"docstatus": 1,
				},
				fields=["name", "due_date", "bill_no", "bill_date", "is_return"],
			)

			for pi in invoices:
				self.invoice_details.setdefault(pi.name, pi)

		# Invoices booked via Journal Entries
		# nosemgrep
		journal_entries = frappe.get_list(
			"Journal Entry",
			filters={
				"posting_date": ("<=", self.filters.report_date),
				"company": self.filters.company,
				"docstatus": 1,
			},
			fields=["name", "due_date", "bill_no", "bill_date"],
		)

		for je in journal_entries:
			if je.bill_no:
				self.invoice_details.setdefault(je.name, je)

	def set_party_details(self, row):
		if row.party:
			# customer / supplier name
			row.update(self.get_party_details(row.party) or {})

		if self.filters.get("in_party_currency") or self.filters.get("party_account"):
			row.currency = row.account_currency
		else:
			row.currency = self.company_currency

	def allocate_outstanding_based_on_payment_terms(self, row):
		self.get_payment_terms(row)
		for term in row.payment_terms:
			# update "paid" and "outstanding" for this term
			if not term.paid:
				self.allocate_closing_to_term(row, term, "paid")

			# update "credit_note" and "outstanding" for this term
			if term.outstanding:
				self.allocate_closing_to_term(row, term, "credit_note")

		row.payment_terms = sorted(row.payment_terms, key=lambda x: x["due_date"])

	def get_payment_terms(self, row):
		# build payment_terms for row
		si = frappe.qb.DocType(row.voucher_type)
		ps = frappe.qb.DocType("Payment Schedule")
		query = (
			frappe.qb.from_(si)
			.inner_join(ps)
			.on(si.name == ps.parent)
			.select(
				si.name,
				si.party_account_currency,
				si.currency,
				si.conversion_rate,
				si.total_advance,
				ps.due_date,
				ps.payment_term,
				ps.payment_amount,
				ps.base_payment_amount,
				ps.description,
				ps.paid_amount,
				ps.base_paid_amount,
				ps.discounted_amount,
			)
			.where((ps.parenttype == row.voucher_type) & (si.name == row.voucher_no) & (si.is_return == 0))
		)
		if not self.is_historical_report():
			query = query.orderby(ps.paid_amount, order=frappe.qb.desc)
		payment_terms_details = query.orderby(ps.due_date).run(as_dict=1)

		original_row = frappe._dict(row)
		row.payment_terms = []

		# Cr Note's don't have Payment Terms
		if not payment_terms_details:
			return

		company_currency = frappe.get_value("Company", self.filters.get("company"), "default_currency")

		# Advance allocated during invoicing is not considered in payment terms
		# Deduct that from paid amount pre allocation
		row.paid -= self.get_advance_in_report_currency(payment_terms_details[0], company_currency)

		# If single payment terms, no need to split the row
		if len(payment_terms_details) == 1 and payment_terms_details[0].payment_term:
			self.append_payment_term(row, payment_terms_details[0], original_row, company_currency)
			return

		for d in payment_terms_details:
			term = frappe._dict(original_row)
			self.append_payment_term(row, d, term, company_currency)

	def get_advance_in_report_currency(self, invoice, company_currency):
		"""The invoice's total advance is in the party account currency."""
		advance = flt(invoice.total_advance)
		if (
			self.filters.get("in_party_currency")
			or self.filters.get("party_account")
			or invoice.party_account_currency == company_currency
		):
			return advance

		return advance * flt(invoice.conversion_rate)

	def append_payment_term(self, row, d, term, company_currency):
		invoiced = d.base_payment_amount
		paid_amount = d.base_paid_amount

		in_party_currency = self.filters.get("in_party_currency")
		# company, billing, and party account currencies are the same
		if company_currency == d.currency and company_currency == d.party_account_currency:
			in_party_currency = False

		# When filtered by party currency and the billing currency not matches the party account currency
		if in_party_currency and d.currency != d.party_account_currency:
			in_party_currency = False

		if in_party_currency:
			invoiced = d.payment_amount
			paid_amount = d.paid_amount

		discounted_amount = d.discounted_amount
		if self.is_historical_report():
			# the schedule's paid and discounted amounts are as of today, so spread only the ledger up to the report date
			paid_amount = discounted_amount = 0.0

		row.payment_terms.append(
			term.update(
				{
					"due_date": d.due_date,
					"invoiced": invoiced,
					"invoice_grand_total": row.invoiced,
					"payment_term": d.description or d.payment_term,
					"paid": paid_amount + discounted_amount,
					"credit_note": 0.0,
					"outstanding": invoiced - paid_amount - discounted_amount,
				}
			)
		)

		if paid_amount:
			row["paid"] -= paid_amount + discounted_amount

	def is_historical_report(self) -> bool:
		return self.filters.report_date < getdate(nowdate())

	def allocate_closing_to_term(self, row, term, key):
		if row[key]:
			if row[key] > term.outstanding:
				term[key] = term.outstanding
				row[key] -= term.outstanding
			else:
				term[key] = row[key]
				row[key] = 0
		term.outstanding -= term[key]

	def allocate_extra_payments_or_credits(self, row):
		# allocate extra payments / credits
		additional_row = None
		for key in ("paid", "credit_note"):
			if row[key] > 0:
				if not additional_row:
					additional_row = frappe._dict(row)
				additional_row.invoiced = 0.0
				additional_row[key] = row[key]

		if additional_row:
			additional_row.outstanding = (
				additional_row.invoiced - additional_row.paid - additional_row.credit_note
			)
			self.append_row(additional_row)

	def get_future_payments(self):
		if self.filters.show_future_payments:
			self.future_payments = frappe._dict()
			future_payments = list(self.get_future_payments_from_payment_entry())
			future_payments += list(self.get_future_payments_from_journal_entry())
			if future_payments:
				for d in future_payments:
					if d.future_amount and d.invoice_no:
						self.future_payments.setdefault((d.invoice_no, d.party), []).append(d)

	def get_future_payments_from_payment_entry(self):
		pe = frappe.qb.DocType("Payment Entry")
		pe_ref = frappe.qb.DocType("Payment Entry Reference")

		return (
			frappe.qb.from_(pe)
			.inner_join(pe_ref)
			.on(pe_ref.parent == pe.name)
			.select(
				(pe_ref.reference_name).as_("invoice_no"),
				pe.party,
				pe.party_type,
				(pe.posting_date).as_("future_date"),
				(pe_ref.allocated_amount).as_("future_amount"),
				(pe.reference_no).as_("future_ref"),
				# CASE is portable; MySQL's IF() does not exist on postgres
				query_builder.Case()
				.when(
					pe.payment_type == "Receive",
					pe.source_exchange_rate * pe_ref.allocated_amount,
				)
				.else_(pe.target_exchange_rate * pe_ref.allocated_amount)
				.as_("future_amount_in_base_currency"),
			)
			.where(
				(pe.docstatus == 1)
				& (pe.posting_date > self.filters.report_date)
				& (pe.party_type.isin(self.party_type))
			)
		).run(as_dict=True)

	def get_future_payments_from_journal_entry(self):
		je = frappe.qb.DocType("Journal Entry")
		jea = frappe.qb.DocType("Journal Entry Account")
		query = (
			frappe.qb.from_(je)
			.inner_join(jea)
			.on(jea.parent == je.name)
			.select(
				jea.reference_name.as_("invoice_no"),
				jea.party,
				jea.party_type,
				je.posting_date.as_("future_date"),
				je.cheque_no.as_("future_ref"),
			)
			.where(
				(je.docstatus == 1)
				& (je.posting_date > self.filters.report_date)
				& (jea.party_type.isin(self.party_type))
				& (jea.reference_name.isnotnull())
				& (jea.reference_name != "")
			)
		)

		if self.filters.get("party"):
			if self.account_type == "Payable":
				future_amount = Sum(jea.debit_in_account_currency - jea.credit_in_account_currency)
				future_amount_in_base_currency = Sum(jea.debit - jea.credit)
			else:
				future_amount = Sum(jea.credit_in_account_currency - jea.debit_in_account_currency)
				future_amount_in_base_currency = Sum(jea.credit - jea.debit)
		else:
			future_amount_in_base_currency = Sum(jea.debit if self.account_type == "Payable" else jea.credit)
			future_amount = Sum(
				jea.debit_in_account_currency
				if self.account_type == "Payable"
				else jea.credit_in_account_currency
			)

		query = query.select(
			future_amount.as_("future_amount"),
			future_amount_in_base_currency.as_("future_amount_in_base_currency"),
		)
		# One row per (future-payment JE, invoice, party): group by the JE name (primary key, so the
		# JE-level posting_date/cheque_no are deterministic) plus the per-reference dimensions, summing
		# amounts across JE Account rows that hit the same invoice. Without this GROUP BY the implicit
		# single-group aggregate collapsed every future JE payment into one row keyed by an arbitrary
		# invoice, mis-allocating the whole sum.
		group_by = (je.name, jea.reference_name, jea.party, jea.party_type, je.posting_date, je.cheque_no)
		query = query.groupby(*group_by).orderby(*group_by)
		# use the aggregate expression in HAVING; postgres can't reference a SELECT alias there
		query = query.having(future_amount > 0)
		return query.run(as_dict=True)

	def allocate_future_payments(self, row):
		# future payments are captured in additional columns
		# this method allocates pending future payments against a voucher to
		# the current row (which could be generated from payment terms)
		if not self.filters.show_future_payments:
			return

		row.remaining_balance = row.outstanding
		row.future_amount = 0.0
		for future in self.future_payments.get((row.voucher_no, row.party), []):
			if self.filters.in_party_currency:
				future_amount_field = "future_amount"
			else:
				future_amount_field = "future_amount_in_base_currency"

			if row.remaining_balance != 0 and future.get(future_amount_field):
				amount = min(future.get(future_amount_field), row.remaining_balance)
				row.future_amount += amount
				future[future_amount_field] -= amount
				row.remaining_balance = row.outstanding - row.future_amount

				row.setdefault("future_ref", []).append(
					cstr(future.future_ref) + "/" + cstr(future.future_date)
				)

		if row.future_ref:
			row.future_ref = ", ".join(row.future_ref)

	def get_return_entries(self):
		doctype = "Sales Invoice" if self.account_type == "Receivable" else "Purchase Invoice"
		filters = {
			"posting_date": ("<=", self.filters.report_date),
			"is_return": 1,
			"docstatus": 1,
			"company": self.filters.company,
			"update_outstanding_for_self": 0,
		}

		or_filters = {}
		if party_type := self.filters.party_type:
			party_field = scrub(party_type)
			if parties := self.filters.get("party"):
				or_filters.update({party_field: ["in", parties]})

		self.return_entries = frappe._dict(
			frappe.get_all(
				doctype, filters=filters, or_filters=or_filters, fields=["name", "return_against"], as_list=1
			)
		)

	def set_ageing(self, row):
		if self.filters.ageing_based_on == "Due Date":
			# use posting date as a fallback for advances posted via journal and payment entry
			# when ageing viewed by due date
			entry_date = row.due_date or row.posting_date
		elif self.filters.ageing_based_on == "Supplier Invoice Date":
			# advances, journal entries and invoices without a bill date have none
			entry_date = row.bill_date or row.posting_date
		else:
			entry_date = row.posting_date

		row.range0 = 0.0

		self.get_ageing_data(entry_date, row)

		if getdate(entry_date) > getdate(self.age_as_on):
			row.range0 = row.outstanding
			[setattr(row, f"range{i}", 0.0) for i in self.range_numbers]
			row.total_due = 0
			return

		row.total_due = sum(row[f"range{i}"] for i in self.range_numbers)

	def get_ageing_data(self, entry_date, row):
		# [0-30, 30-60, 60-90, 90-120, 120-above]
		[setattr(row, f"range{i}", 0.0) for i in self.range_numbers]

		if not (self.age_as_on and entry_date):
			return

		row.age = (getdate(self.age_as_on) - getdate(entry_date)).days or 0

		index = next(
			(i for i, days in enumerate(self.ranges) if cint(row.age) <= cint(days)), len(self.ranges)
		)
		row["range" + str(index + 1)] = row.outstanding

	def prepare_ple_query(self):
		# get all the GL entries filtered by the given filters

		self.prepare_conditions()
		self.qb_selection_filter.append(self.ple.posting_date.lte(self.filters.report_date))

		ple = qb.DocType("Payment Ledger Entry")
		query = (
			qb.from_(ple)
			.select(
				ple.name,
				ple.account,
				ple.voucher_type,
				ple.voucher_no,
				ple.against_voucher_type,
				ple.against_voucher_no,
				ple.party_type,
				ple.cost_center,
				ple.project,
				ple.party,
				ple.posting_date,
				ple.due_date,
				ple.account_currency,
				ple.amount,
				ple.amount_in_account_currency,
			)
			.where(ple.delinked == 0)
			.where(Criterion.all(self.qb_selection_filter))
			.where(Criterion.any(self.or_filters))
		)

		if self.filters.get("show_remarks"):
			if remarks_length := frappe.get_single_value(
				"Accounts Settings", "receivable_payable_remarks_length"
			):
				query = query.select(Substring(ple.remarks, 1, remarks_length).as_("remarks"))
			else:
				query = query.select(ple.remarks)

		if match_conditions := build_qb_match_conditions("Payment Ledger Entry"):
			query = query.where(Criterion.all(match_conditions))

		if self.filters.get("group_by_party"):
			query = query.orderby(self.ple.party, self.ple.posting_date)
		else:
			query = query.orderby(self.ple.posting_date, self.ple.party)

		self.ple_query = query

	def get_permitted_sales_persons(self, parenttype):
		if self.account_type != "Receivable":
			return None

		permissions = frappe.permissions.get_user_permissions(frappe.session.user).get("Sales Person", [])
		if not permissions:
			return None

		return get_allowed_docs_for_doctype(permissions, parenttype)

	def get_sales_invoices_or_customers_based_on_sales_person(self):
		parenttypes = ["Customer", "Sales Invoice"]
		permitted = {p: self.get_permitted_sales_persons(p) for p in parenttypes}

		if not (self.filters.get("sales_person") or any(p is not None for p in permitted.values())):
			return

		steam = frappe.qb.DocType("Sales Team")

		scope = []
		for parenttype in parenttypes:
			criterion = steam.parenttype == parenttype
			if parenttype == "Customer" and self.filters.get("sales_person"):
				# Only an explicitly selected sales person may match all of a customer's invoices.
				criterion &= steam.sales_person.isnotnull() & (steam.sales_person != "")
			if (allowed := permitted[parenttype]) is not None:
				criterion &= steam.sales_person.isin(allowed or [""])
			scope.append(criterion)

		conditions = [Criterion.any(scope)]

		if self.filters.get("sales_person"):
			conditions.append(
				get_dimension_filter_condition(steam.sales_person, self.filters.sales_person, "Sales Person")
			)

		records = (
			frappe.qb.from_(steam)
			.select(steam.parent, steam.parenttype)
			.distinct()
			.where(Criterion.all(conditions))
			.run(as_dict=1)
		)

		self.sales_person_records = frappe._dict()
		for d in records:
			self.sales_person_records.setdefault(d.parenttype, set()).add(d.parent)

		if get_dimension_filter_values(self.filters.sales_person)[1] and permitted["Sales Invoice"] is None:
			sales_invoice = frappe.qb.DocType("Sales Invoice")
			invoices_without_sales_team = (
				frappe.qb.from_(sales_invoice)
				.select(sales_invoice.name)
				.where(sales_invoice.company == self.filters.company)
				.where(
					sales_invoice.name.notin(
						frappe.qb.from_(steam).select(steam.parent).where(steam.parenttype == "Sales Invoice")
					)
				)
				.run(pluck=True)
			)
			self.sales_person_records.setdefault("Sales Invoice", set()).update(invoices_without_sales_team)

	def get_invoices_based_on_sales_partner(self):
		if not self.filters.get("sales_partner"):
			return

		sales_invoice = qb.DocType("Sales Invoice")
		self.sales_partner_invoices = set(
			qb.from_(sales_invoice)
			.select(sales_invoice.name)
			.where(sales_invoice.docstatus == 1)
			.where(sales_invoice.company == self.filters.company)
			.where(get_dimension_filter_condition(sales_invoice.sales_partner, self.filters.sales_partner))
			.run(pluck=True)
		)

	def prepare_conditions(self):
		self.qb_selection_filter = []
		self.or_filters = []

		for _party_type in self.party_type:
			self.add_common_filters()

			if self.account_type == "Receivable":
				self.add_customer_filters()
				self.exclude_employee_transaction()

			elif self.account_type == "Payable":
				self.add_supplier_filters()

		if self.filters.cost_center:
			self.get_cost_center_conditions()

		if self.filters.project:
			self.qb_selection_filter.append(
				get_dimension_filter_condition(self.ple.project, self.filters.project, "Project")
			)

		self.add_user_permission_filters()

		self.add_accounting_dimensions_filters()

	def add_user_permission_filters(self):
		# Party is a dynamic link, so match conditions cannot auto-apply Customer/Supplier user permissions
		from frappe.core.doctype.user_permission.user_permission import get_user_permissions
		from frappe.permissions import get_allowed_docs_for_doctype

		user_permissions = get_user_permissions()
		if not user_permissions:
			return

		for party_type in self.party_type:
			if party_type not in user_permissions:
				continue

			allowed_parties = get_allowed_docs_for_doctype(user_permissions[party_type], party_type)
			self.qb_selection_filter.append(
				(self.ple.party_type != party_type) | self.ple.party.isin(allowed_parties or [""])
			)

	def get_cost_center_conditions(self):
		self.qb_selection_filter.append(
			get_dimension_filter_condition(self.ple.cost_center, self.filters.cost_center, "Cost Center")
		)

	def add_common_filters(self):
		if self.filters.company:
			self.qb_selection_filter.append(self.ple.company == self.filters.company)

		if self.filters.finance_book:
			self.qb_selection_filter.append(self.ple.finance_book == self.filters.finance_book)

		if self.filters.get("party_type"):
			self.qb_selection_filter.append(self.filters.party_type == self.ple.party_type)

		if self.filters.get("party"):
			self.qb_selection_filter.append(self.ple.party.isin(self.filters.party))

		if self.filters.party_account:
			self.qb_selection_filter.append(self.ple.account == self.filters.party_account)
		else:
			# get GL with "receivable" or "payable" account_type
			accounts = [
				d.name
				for d in frappe.get_all(
					"Account",
					filters={
						"account_type": ["in", erpnext.get_side_account_types(self.account_type)],
						"company": self.filters.company,
					},
				)
			]

			if accounts:
				self.qb_selection_filter.append(self.ple.account.isin(accounts))

	def add_customer_filters(
		self,
	):
		self.customer = qb.DocType("Customer")
		if self.filters.get("customer_group"):
			groups = get_party_group_with_children("Customer", self.filters.customer_group)
			customers = (
				qb.from_(self.customer)
				.select(self.customer.name)
				.where(get_dimension_filter_condition(self.customer.customer_group, groups))
			)
			self.qb_selection_filter.append(self.ple.party.isin(customers))

		if self.filters.get("territory"):
			territories, include_blank = get_dimension_filter_values(self.filters.territory)
			if territories or not include_blank:
				territories = get_nested_set_children(
					"Territory", territories if include_blank else self.filters.territory
				)
			if include_blank:
				territories.append(BLANK_ACCOUNTING_DIMENSION)
			customers = (
				qb.from_(self.customer)
				.select(self.customer.name)
				.where(get_dimension_filter_condition(self.customer.territory, territories))
			)
			self.qb_selection_filter.append(self.ple.party.isin(customers))

		if self.filters.get("payment_terms_template"):
			customer_ptt = self.ple.party.isin(
				qb.from_(self.customer)
				.select(self.customer.name)
				.where(
					get_dimension_filter_condition(
						self.customer.payment_terms, self.filters.payment_terms_template
					)
				)
			)

			si_ptt = self.add_payment_term_template_filters("Sales Invoice")

			sales_ptt = self.ple.against_voucher_no.isin(si_ptt)

			self.qb_selection_filter.append(Criterion.any([customer_ptt, sales_ptt]))

	def exclude_employee_transaction(self):
		self.qb_selection_filter.append(self.ple.party_type != "Employee")

	def add_supplier_filters(self):
		supplier = qb.DocType("Supplier")
		if self.filters.get("supplier_group"):
			groups = get_party_group_with_children("Supplier", self.filters.supplier_group)
			self.qb_selection_filter.append(
				self.ple.party.isin(
					qb.from_(supplier)
					.select(supplier.name)
					.where(get_dimension_filter_condition(supplier.supplier_group, groups))
				)
			)

		if self.filters.get("payment_terms_template"):
			supplier_ptt = self.ple.party.isin(
				qb.from_(supplier)
				.select(supplier.name)
				.where(
					get_dimension_filter_condition(
						supplier.payment_terms, self.filters.payment_terms_template
					)
				)
			)

			pi_ptt = self.add_payment_term_template_filters("Purchase Invoice")

			purchase_ptt = self.ple.against_voucher_no.isin(pi_ptt)

			self.qb_selection_filter.append(Criterion.any([supplier_ptt, purchase_ptt]))

	def add_payment_term_template_filters(self, dtype):
		voucher_type = qb.DocType(dtype)

		ptt = (
			qb.from_(voucher_type)
			.select(voucher_type.name)
			.where(
				get_dimension_filter_condition(
					voucher_type.payment_terms_template, self.filters.payment_terms_template
				)
			)
			.where(voucher_type.company == self.filters.company)
		)

		if dtype == "Purchase Invoice":
			party = "Supplier"
			party_group_type = "supplier_group"
			acc_type = "credit_to"
		else:
			party = "Customer"
			party_group_type = "customer_group"
			acc_type = "debit_to"

		if self.filters.get(party_group_type):
			party_groups = get_party_group_with_children(party, self.filters.get(party_group_type))
			ptt = ptt.where(get_dimension_filter_condition(voucher_type[party_group_type], party_groups))

		if self.filters.party:
			ptt = ptt.where((voucher_type[party.lower()]).isin(self.filters.party))

		if self.filters.cost_center:
			ptt = ptt.where(
				get_dimension_filter_condition(
					voucher_type.cost_center, self.filters.cost_center, "Cost Center"
				)
			)

		if self.filters.party_account:
			ptt = ptt.where(voucher_type[acc_type] == self.filters.party_account)

		return ptt

	def add_accounting_dimensions_filters(self):
		accounting_dimensions = get_accounting_dimensions(as_list=False)

		if accounting_dimensions:
			for dimension in accounting_dimensions:
				if self.filters.get(dimension.fieldname):
					self.qb_selection_filter.append(
						get_dimension_filter_condition(
							self.ple[dimension.fieldname],
							self.filters[dimension.fieldname],
							dimension.document_type,
						)
					)

	def is_return(self, ple):
		return (self.invoice_details.get(ple.voucher_no) or {}).get("is_return")

	def is_invoice(self, ple):
		if ple.voucher_type in ("Sales Invoice", "Purchase Invoice"):
			return True

	def get_party_details(self, party):
		if party not in self.party_details:
			if self.account_type == "Receivable":
				fields = ["customer_name", "territory", "customer_group", "customer_primary_contact"]

				self.party_details[party] = frappe.db.get_value(
					"Customer",
					party,
					fields,
					as_dict=True,
				)
			else:
				self.party_details[party] = frappe.db.get_value(
					"Supplier", party, ["supplier_name", "supplier_group"], as_dict=True
				)

		return self.party_details[party]

	def get_columns(self):
		self.columns = []
		self.add_column(_("Posting Date"), fieldname="posting_date", fieldtype="Date")
		self.add_column(
			label=_("Party Type"),
			fieldname="party_type",
			fieldtype="Link",
			options="DocType",
			width=100,
		)
		self.add_column(
			label=_("Party"),
			fieldname="party",
			fieldtype="Dynamic Link",
			options="party_type",
			width=180,
			sticky=(self.party_naming_by not in ["Naming Series", "Auto Name"]),
		)
		if self.account_type == "Receivable":
			label = _("Receivable Account")
		elif self.account_type == "Payable":
			label = _("Payable Account")
		else:
			label = _("Party Account")

		self.add_column(
			label=label,
			fieldname="party_account",
			fieldtype="Link",
			options="Account",
			width=180,
			sticky=True,
		)

		if self.party_naming_by == "Naming Series":
			if self.account_type == "Payable":
				label = _("Supplier Name")
				fieldname = "supplier_name"
			else:
				label = _("Customer Name")
				fieldname = "customer_name"
			self.add_column(
				label=label,
				fieldname=fieldname,
				fieldtype="Data",
				sticky=True,
			)

		if self.account_type == "Receivable":
			self.add_column(
				_("Customer Contact"),
				fieldname="customer_primary_contact",
				fieldtype="Link",
				options="Contact",
			)

		self.add_column(label=_("Cost Center"), fieldname="cost_center", fieldtype="Data")
		self.add_column(label=_("Project"), fieldname="project", fieldtype="Link", options="Project")
		self.add_column(
			label=_("Voucher Type"), fieldname="voucher_type", fieldtype="Link", options="DocType"
		)
		self.add_column(
			label=_("Voucher No"),
			fieldname="voucher_no",
			fieldtype="Dynamic Link",
			options="voucher_type",
			width=180,
		)

		self.add_column(label=_("Due Date"), fieldname="due_date", fieldtype="Date")

		if self.account_type == "Payable":
			self.add_column(label=_("Bill No"), fieldname="bill_no", fieldtype="Data")
			self.add_column(label=_("Bill Date"), fieldname="bill_date", fieldtype="Date")

		if self.filters.based_on_payment_terms:
			self.add_column(label=_("Payment Term"), fieldname="payment_term", fieldtype="Data")
			self.add_column(label=_("Invoice Grand Total"), fieldname="invoice_grand_total")

		self.add_column(_("Invoiced Amount"), fieldname="invoiced")
		self.add_column(_("Paid Amount"), fieldname="paid")
		if self.account_type == "Receivable":
			self.add_column(_("Credit Note"), fieldname="credit_note")
		else:
			# note: fieldname is still `credit_note`
			self.add_column(_("Debit Note"), fieldname="credit_note")
		self.add_column(_("Outstanding Amount"), fieldname="outstanding")

		self.add_column(label=_("Age (Days)"), fieldname="age", fieldtype="Int", width=80)
		self.setup_ageing_columns()

		self.add_column(
			label=_("Currency"), fieldname="currency", fieldtype="Link", options="Currency", width=80
		)

		if self.filters.show_future_payments:
			self.add_column(label=_("Future Payment Ref"), fieldname="future_ref", fieldtype="Data")
			self.add_column(label=_("Future Payment Amount"), fieldname="future_amount")
			self.add_column(label=_("Remaining Balance"), fieldname="remaining_balance")

		if self.filters.account_type == "Receivable":
			self.add_column(label=_("Customer LPO"), fieldname="po_no", fieldtype="Data")

			# comma separated list of linked delivery notes
			if self.filters.show_delivery_notes:
				self.add_column(label=_("Delivery Notes"), fieldname="delivery_notes", fieldtype="Data")
			self.add_column(
				label=_("Territory"), fieldname="territory", fieldtype="Link", options="Territory"
			)
			self.add_column(
				label=_("Customer Group"),
				fieldname="customer_group",
				fieldtype="Link",
				options="Customer Group",
			)
			if self.filters.show_sales_person:
				self.add_column(label=_("Sales Person"), fieldname="sales_person", fieldtype="Data")

			if self.filters.sales_partner:
				self.add_column(label=_("Sales Partner"), fieldname="sales_partner", fieldtype="Data")

		if self.filters.account_type == "Payable":
			self.add_column(
				label=_("Supplier Group"),
				fieldname="supplier_group",
				fieldtype="Link",
				options="Supplier Group",
			)

		if self.filters.show_remarks:
			self.add_column(label=_("Remarks"), fieldname="remarks", fieldtype="Text", width=200)

	def add_column(self, label, fieldname=None, fieldtype="Currency", options=None, width=120, sticky=False):
		if not fieldname:
			fieldname = scrub(label)
		if fieldtype == "Currency":
			options = "currency"
		if fieldtype == "Date":
			width = 90

		self.columns.append(
			dict(
				label=label,
				fieldname=fieldname,
				fieldtype=fieldtype,
				options=options,
				width=width,
				sticky=sticky,
			)
		)

	def setup_ageing_columns(self):
		# for charts
		self.ageing_column_labels = []
		ranges = [*self.ranges, _("Above")]

		prev_range_value = 0
		self.add_column(label=_("<0"), fieldname="range0", fieldtype="Currency")
		self.ageing_column_labels.append(_("<0"))
		for idx, curr_range_value in enumerate(ranges):
			label = f"{prev_range_value}-{curr_range_value}"
			self.add_column(label=label, fieldname="range" + str(idx + 1))

			self.ageing_column_labels.append(label)

			if curr_range_value.isdigit():
				prev_range_value = cint(curr_range_value) + 1

	def get_chart_data(self):
		precision = cint(frappe.db.get_default("float_precision")) or 2
		rows = []
		for row in self.data:
			row = frappe._dict(row)
			if not cint(row.bold):
				values = [flt(row.get("range0", 0), precision)] + [
					flt(row.get(f"range{i}", 0), precision) for i in self.range_numbers
				]
				rows.append({"values": values})

		self.chart = {
			"data": {"labels": self.ageing_column_labels, "datasets": rows},
			"type": "percentage",
		}

	def get_exchange_rate_revaluations(self):
		je = qb.DocType("Journal Entry")
		results = (
			qb.from_(je)
			.select(je.name)
			.where(
				(je.company == self.filters.company)
				& (je.posting_date.lte(self.filters.report_date))
				& (
					(je.voucher_type == "Exchange Rate Revaluation")
					| (je.voucher_type == "Exchange Gain Or Loss")
				)
			)
			.run()
		)
		self.err_journals = [x[0] for x in results] if results else []


def get_party_group_with_children(party, party_groups):
	if party not in ("Customer", "Supplier"):
		return []

	groups, include_blank = get_dimension_filter_values(party_groups)
	if groups or not include_blank:
		groups = get_nested_set_children(f"{party} Group", groups if include_blank else party_groups)
	if include_blank:
		groups.append(BLANK_ACCOUNTING_DIMENSION)
	return groups


def get_nested_set_children(doctype, values):
	if not isinstance(values, list):
		values = [d.strip() for d in values.split(",") if d.strip()]

	if not values:
		frappe.throw(_("Please select a valid {0}").format(_(doctype)))

	all_values = []
	for d in values:
		if frappe.db.exists(doctype, d):
			lft, rgt = frappe.db.get_value(doctype, d, ["lft", "rgt"])
			children = frappe.get_all(doctype, filters={"lft": [">=", lft], "rgt": ["<=", rgt]}, pluck="name")
			all_values += children
		else:
			frappe.throw(_("{0}: {1} does not exist").format(doctype, d))

	return list(set(all_values))
