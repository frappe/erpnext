import copy

import frappe
from frappe import _
from frappe.desk.form.linked_with import capture_pending_side_effects, discard_side_effects_since
from frappe.email import sendmail_to_system_managers
from frappe.model.meta import get_field_precision
from frappe.query_builder import Criterion
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import (
	add_days,
	add_months,
	cint,
	date_diff,
	flt,
	get_first_day,
	get_last_day,
	get_link_to_form,
	getdate,
	rounded,
	today,
)
from pypika.terms import ExistsCriterion

import erpnext
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
)
from erpnext.accounts.utils import get_account_currency


def validate_service_stop_date(doc):
	"""Validates service_stop_date for Purchase Invoice and Sales Invoice"""

	enable_check = "enable_deferred_revenue" if doc.doctype == "Sales Invoice" else "enable_deferred_expense"

	old_stop_dates = {}
	old_doc = frappe.db.get_all(f"{doc.doctype} Item", {"parent": doc.name}, ["name", "service_stop_date"])

	for d in old_doc:
		old_stop_dates[d.name] = d.service_stop_date or ""

	for item in doc.items:
		if not item.get(enable_check):
			continue

		if item.service_stop_date:
			if date_diff(item.service_stop_date, item.service_start_date) < 0:
				frappe.throw(_("Service Stop Date cannot be before Service Start Date"))

			if date_diff(item.service_stop_date, item.service_end_date) > 0:
				frappe.throw(_("Service Stop Date cannot be after Service End Date"))

		if (
			old_stop_dates
			and old_stop_dates.get(item.name)
			and item.service_stop_date
			and getdate(item.service_stop_date) != getdate(old_stop_dates.get(item.name))
		):
			frappe.throw(_("Cannot change Service Stop Date for item in row {0}").format(item.idx))


def build_conditions(process_type, account, company):
	if process_type == "Income":
		item = frappe.qb.DocType("Sales Invoice Item")
		parent = frappe.qb.DocType("Sales Invoice")
		deferred_account = item.deferred_revenue_account
	else:
		item = frappe.qb.DocType("Purchase Invoice Item")
		parent = frappe.qb.DocType("Purchase Invoice")
		deferred_account = item.deferred_expense_account

	conditions = []
	if company:
		conditions.append(parent.company == company)
	if account:
		conditions.append(deferred_account == account)

	return Criterion.all(conditions) if conditions else None


def convert_deferred_expense_to_expense(deferred_process, start_date=None, end_date=None, conditions=None):
	# book the expense/income on the last day, but it will be trigger on the 1st of month at 12:00 AM

	if not start_date:
		start_date = add_months(today(), -1)
	if not end_date:
		end_date = add_days(today(), -1)

	# check for the purchase invoice for which GL entries has to be done
	item = frappe.qb.DocType("Purchase Invoice Item")
	parent = frappe.qb.DocType("Purchase Invoice")
	query = (
		frappe.qb.from_(item)
		.inner_join(parent)
		.on(item.parent == parent.name)
		.select(item.parent)
		.distinct()
		.where(
			(item.service_start_date <= end_date)
			& ((item.service_end_date >= start_date) | is_not_booked(item, "Purchase Invoice"))
			& (item.enable_deferred_expense == 1)
			& (item.docstatus == 1)
			& (IfNull(item.amount, 0) > 0)
		)
	)
	if conditions is not None:
		query = query.where(conditions)
	invoices = query.run(pluck=True)

	# For each invoice, book deferred expense
	for invoice in invoices:
		doc = frappe.get_doc("Purchase Invoice", invoice)
		book_deferred_income_or_expense(doc, deferred_process, end_date)

	if frappe.flags.deferred_accounting_error:
		send_mail(deferred_process)


def convert_deferred_revenue_to_income(deferred_process, start_date=None, end_date=None, conditions=None):
	# book the expense/income on the last day, but it will be trigger on the 1st of month at 12:00 AM

	if not start_date:
		start_date = add_months(today(), -1)
	if not end_date:
		end_date = add_days(today(), -1)

	# check for the sales invoice for which GL entries has to be done
	item = frappe.qb.DocType("Sales Invoice Item")
	parent = frappe.qb.DocType("Sales Invoice")
	query = (
		frappe.qb.from_(item)
		.inner_join(parent)
		.on(item.parent == parent.name)
		.select(item.parent)
		.distinct()
		.where(
			(item.service_start_date <= end_date)
			& ((item.service_end_date >= start_date) | is_not_booked(item, "Sales Invoice"))
			& (item.enable_deferred_revenue == 1)
			& (item.docstatus == 1)
			& (IfNull(item.amount, 0) > 0)
		)
	)
	if conditions is not None:
		query = query.where(conditions)
	invoices = query.run(pluck=True)

	for invoice in invoices:
		doc = frappe.get_doc("Sales Invoice", invoice)
		book_deferred_income_or_expense(doc, deferred_process, end_date)

	if frappe.flags.deferred_accounting_error:
		send_mail(deferred_process)


def is_not_booked(item, doctype):
	"""Condition for invoice rows with no deferred entry yet.

	The run picks rows whose service overlaps its dates. A row whose service ended
	earlier is picked too when nothing is booked for it, for example an invoice
	submitted after the run for its service month.
	"""
	if doctype == "Sales Invoice":
		deferred_account, booked_column = item.deferred_revenue_account, "debit"
	else:
		deferred_account, booked_column = item.deferred_expense_account, "credit"

	gle = frappe.qb.DocType("GL Entry")
	gl_entries = (
		frappe.qb.from_(gle)
		.select(gle.name)
		.where(
			(gle.voucher_type == doctype)
			& (gle.voucher_no == item.parent)
			& (gle.voucher_detail_no == item.name)
			& (gle.account == deferred_account)
			& (gle[booked_column] > 0)
			& (gle.is_cancelled == 0)
		)
	)

	jea = frappe.qb.DocType("Journal Entry Account")
	journal_entries = (
		frappe.qb.from_(jea)
		.select(jea.name)
		.where(
			(jea.reference_type == doctype)
			& (jea.reference_name == item.parent)
			& (jea.reference_detail_no == item.name)
			& (jea.account == deferred_account)
			& (jea.docstatus < 2)
		)
	)

	return ExistsCriterion(gl_entries).negate() & ExistsCriterion(journal_entries).negate()


def get_booking_dates(doc, item, posting_date=None, prev_posting_date=None):
	if not posting_date:
		posting_date = add_days(today(), -1)

	last_gl_entry = False

	deferred_account = (
		"deferred_revenue_account" if doc.doctype == "Sales Invoice" else "deferred_expense_account"
	)

	if not prev_posting_date:
		booked_upto = get_booked_upto_date(doc, item, item.get(deferred_account))
		if booked_upto:
			start_date = getdate(add_days(booked_upto, 1))
		else:
			start_date = item.service_start_date

	else:
		start_date = getdate(add_days(prev_posting_date, 1))
	end_date = get_last_day(start_date)
	if end_date >= item.service_end_date:
		end_date = item.service_end_date
		last_gl_entry = True
	elif item.service_stop_date and end_date >= item.service_stop_date:
		end_date = max(getdate(item.service_stop_date), start_date)
		last_gl_entry = True

	if end_date > getdate(posting_date):
		end_date = posting_date
		# The service goes on after the run's end, so this is not the last booking
		last_gl_entry = False

	if getdate(start_date) <= getdate(end_date):
		return start_date, end_date, last_gl_entry
	else:
		return None, None, None


def get_booked_upto_date(doc, item, deferred_account):
	"""Last service date booked for the item, read from its deferred entries.

	An entry for a frozen period is posted after the frozen date, so the end date
	of its Process Deferred Accounting run is taken when it is earlier.
	"""
	gle = frappe.qb.DocType("GL Entry")
	pda = frappe.qb.DocType("Process Deferred Accounting")
	gl_entries = (
		frappe.qb.from_(gle)
		.left_join(pda)
		.on((gle.against_voucher_type == "Process Deferred Accounting") & (gle.against_voucher == pda.name))
		.select(gle.posting_date, pda.end_date)
		.where(
			(gle.company == doc.company)
			& (gle.account == deferred_account)
			& (gle.voucher_type == doc.doctype)
			& (gle.voucher_no == doc.name)
			& (gle.voucher_detail_no == item.name)
			& (gle.is_cancelled == 0)
		)
		.run(as_dict=True)
	)

	je = frappe.qb.DocType("Journal Entry")
	jea = frappe.qb.DocType("Journal Entry Account")
	journal_entries = (
		frappe.qb.from_(je)
		.inner_join(jea)
		.on(je.name == jea.parent)
		.left_join(pda)
		.on(je.process_deferred_accounting == pda.name)
		.select(je.posting_date, pda.end_date)
		.where(
			(je.company == doc.company)
			& (jea.account == deferred_account)
			& (jea.reference_type == doc.doctype)
			& (jea.reference_name == doc.name)
			& (jea.reference_detail_no == item.name)
			& (jea.docstatus < 2)
		)
		.run(as_dict=True)
	)

	booked_upto_dates = [
		min(getdate(entry.posting_date), getdate(entry.end_date or entry.posting_date))
		for entry in gl_entries + journal_entries
	]
	return max(booked_upto_dates, default=None)


def calculate_monthly_amount(
	doc, item, last_gl_entry, start_date, end_date, total_days, total_booking_days, account_currency
):
	amount, base_amount = 0, 0

	if not last_gl_entry:
		total_months = (
			(item.service_end_date.year - item.service_start_date.year) * 12
			+ (item.service_end_date.month - item.service_start_date.month)
			+ 1
		)

		prorate_factor = flt(date_diff(item.service_end_date, item.service_start_date)) / flt(
			date_diff(get_last_day(item.service_end_date), get_first_day(item.service_start_date))
		)

		actual_months = rounded(total_months * prorate_factor, 1)

		already_booked_amount, already_booked_amount_in_account_currency = get_already_booked_amount(
			doc, item
		)
		# A service shorter than a month has a monthly amount above the row amount
		base_amount = min(
			flt(item.base_net_amount / actual_months, item.precision("base_net_amount")), item.base_net_amount
		)
		amount = min(flt(item.net_amount / actual_months, item.precision("net_amount")), item.net_amount)

		if get_first_day(start_date) != start_date or get_last_day(end_date) != end_date:
			partial_month = get_part_of_month(start_date, end_date)
			base_amount = flt(partial_month * base_amount, item.precision("base_net_amount"))
			amount = flt(partial_month * amount, item.precision("net_amount"))

		# Cap after the part of month, so a run that ends inside the last month
		# books its days of a full month, not the same part of the remainder
		if base_amount + already_booked_amount > item.base_net_amount:
			base_amount = item.base_net_amount - already_booked_amount

		if account_currency == doc.company_currency:
			amount = base_amount
		elif amount + already_booked_amount_in_account_currency > item.net_amount:
			amount = item.net_amount - already_booked_amount_in_account_currency
	else:
		already_booked_amount, already_booked_amount_in_account_currency = get_already_booked_amount(
			doc, item
		)
		base_amount = flt(item.base_net_amount - already_booked_amount, item.precision("base_net_amount"))
		if account_currency == doc.company_currency:
			amount = base_amount
		else:
			amount = flt(
				item.net_amount - already_booked_amount_in_account_currency, item.precision("net_amount")
			)

	return amount, base_amount


def get_part_of_month(start_date, end_date):
	"""Days from start date to end date, both included, over the days in that month.
	Both dates are in one month. The parts of a month add up to one, however many runs book it."""
	return flt(date_diff(end_date, start_date) + 1) / get_last_day(start_date).day


def calculate_amount(doc, item, last_gl_entry, total_days, total_booking_days, account_currency):
	amount, base_amount = 0, 0
	if not last_gl_entry:
		base_amount = flt(
			item.base_net_amount * total_booking_days / flt(total_days), item.precision("base_net_amount")
		)
		if account_currency == doc.company_currency:
			amount = base_amount
		else:
			amount = flt(item.net_amount * total_booking_days / flt(total_days), item.precision("net_amount"))
	else:
		already_booked_amount, already_booked_amount_in_account_currency = get_already_booked_amount(
			doc, item
		)

		base_amount = flt(item.base_net_amount - already_booked_amount, item.precision("base_net_amount"))
		if account_currency == doc.company_currency:
			amount = base_amount
		else:
			amount = flt(
				item.net_amount - already_booked_amount_in_account_currency, item.precision("net_amount")
			)

	return amount, base_amount


def get_already_booked_amount(doc, item):
	return get_already_booked_amounts(doc, [item])[item.name]


def get_already_booked_amounts(doc, items):
	"""Get recognized or reserved amounts for invoice rows in both currencies."""
	if not items:
		return {}

	if doc.doctype == "Sales Invoice":
		total_credit_debit, total_credit_debit_currency = "debit", "debit_in_account_currency"
		deferred_account = "deferred_revenue_account"
	else:
		total_credit_debit, total_credit_debit_currency = "credit", "credit_in_account_currency"
		deferred_account = "deferred_expense_account"

	accounts = {item.name: item.get(deferred_account) for item in items}
	gle = frappe.qb.DocType("GL Entry")
	gl_entries_details = (
		frappe.qb.from_(gle)
		.select(
			Sum(gle[total_credit_debit]).as_("total_credit"),
			Sum(gle[total_credit_debit_currency]).as_("total_credit_in_account_currency"),
			gle.voucher_detail_no.as_("item_name"),
			gle.account,
		)
		.where(
			(gle.company == doc.company)
			& gle.account.isin(set(accounts.values()))
			& (gle.voucher_type == doc.doctype)
			& (gle.voucher_no == doc.name)
			& gle.voucher_detail_no.isin(list(accounts))
			& (gle.is_cancelled == 0)
		)
		.groupby(gle.voucher_detail_no, gle.account)
		.run(as_dict=True)
	)

	je = frappe.qb.DocType("Journal Entry")
	jea = frappe.qb.DocType("Journal Entry Account")
	journal_entry_details = (
		frappe.qb.from_(je)
		.inner_join(jea)
		.on(je.name == jea.parent)
		.select(
			Sum(jea[total_credit_debit]).as_("total_credit"),
			Sum(jea[total_credit_debit_currency]).as_("total_credit_in_account_currency"),
			jea.reference_detail_no.as_("item_name"),
			jea.account,
		)
		.where(
			(je.company == doc.company)
			& jea.account.isin(set(accounts.values()))
			& (jea.reference_type == doc.doctype)
			& (jea.reference_name == doc.name)
			& jea.reference_detail_no.isin(list(accounts))
			& (je.docstatus < 2)
		)
		.groupby(jea.reference_detail_no, jea.account)
		.run(as_dict=True)
	)

	booked_amounts = {item.name: (0, 0) for item in items}
	for entry in gl_entries_details + journal_entry_details:
		if entry.account != accounts[entry.item_name]:
			continue
		amount, account_amount = booked_amounts[entry.item_name]
		booked_amounts[entry.item_name] = (
			amount + entry.total_credit,
			account_amount
			+ (
				entry.total_credit
				if doc.currency == doc.company_currency
				else entry.total_credit_in_account_currency
			),
		)

	return booked_amounts


def validate_deferred_revenue_return_cancellation(doc):
	if not doc.is_return or not doc.return_against:
		return

	items = [item for item in doc.items if item.enable_deferred_revenue and item.sales_invoice_item]
	if not items:
		return

	frappe.db.get_value("Sales Invoice", doc.return_against, "name", for_update=True)
	entries = {
		(entry.voucher_detail_no, entry.account)
		for entry in frappe.get_all(
			"GL Entry",
			filters={"voucher_type": doc.doctype, "voucher_no": doc.name, "is_cancelled": 0},
			fields=["voucher_detail_no", "account"],
		)
	}
	deferred_items = {
		item.sales_invoice_item for item in items if (item.name, item.deferred_revenue_account) in entries
	}
	if not deferred_items:
		return

	invoice = frappe.get_doc("Sales Invoice", doc.return_against)
	booked_amounts = get_already_booked_amounts(
		invoice, [item for item in invoice.items if item.name in deferred_items]
	)
	if any(any(amounts) for amounts in booked_amounts.values()):
		frappe.throw(
			_(
				"Cancel or delete the deferred revenue entries for Sales Invoice {0} before cancelling this credit note."
			).format(get_link_to_form("Sales Invoice", invoice.name))
		)


def get_deferred_revenue_returns(doc):
	"""Return net amounts of credit note rows posted to deferred revenue, grouped by original row."""
	if doc.doctype != "Sales Invoice":
		return {}

	invoice = frappe.qb.DocType("Sales Invoice")
	item = frappe.qb.DocType("Sales Invoice Item")
	gle = frappe.qb.DocType("GL Entry")
	returns = (
		frappe.qb.from_(invoice)
		.join(item)
		.on(item.parent == invoice.name)
		.select(
			item.sales_invoice_item,
			Sum(-item.base_net_amount).as_("base_amount"),
			Sum(-item.net_amount).as_("amount"),
		)
		.where(
			(invoice.return_against == doc.name)
			& (invoice.company == doc.company)
			& (invoice.is_return == 1)
			& (invoice.docstatus == 1)
			& item.name.isin(
				frappe.qb.from_(gle)
				.select(gle.voucher_detail_no)
				.where(
					(gle.voucher_type == "Sales Invoice")
					& (gle.voucher_no == invoice.name)
					& (gle.company == doc.company)
					& (gle.account == item.deferred_revenue_account)
					& (gle.is_cancelled == 0)
				)
			)
		)
		.groupby(item.sales_invoice_item)
		.run(as_dict=True)
	)
	return {row.sales_invoice_item: row for row in returns}


def book_deferred_income_or_expense(doc, deferred_process, posting_date=None):
	enable_check = "enable_deferred_revenue" if doc.doctype == "Sales Invoice" else "enable_deferred_expense"

	accounts_frozen_upto = frappe.db.get_value("Company", doc.company, "accounts_frozen_till_date")
	gl_precision = get_field_precision(
		frappe.get_meta("GL Entry").get_field("debit"), currency=erpnext.get_company_currency(doc.company)
	)

	def _book_deferred_revenue_or_expense(
		item,
		via_journal_entry,
		submit_journal_entry,
		book_deferred_entries_based_on,
		prev_posting_date=None,
	):
		start_date, end_date, last_gl_entry = get_booking_dates(
			doc, item, posting_date=posting_date, prev_posting_date=prev_posting_date
		)
		if not (start_date and end_date):
			return

		account_currency = get_account_currency(item.expense_account or item.income_account)
		if doc.doctype == "Sales Invoice":
			against, project = doc.customer, doc.project
			credit_account, debit_account = item.income_account, item.deferred_revenue_account
		else:
			against, project = doc.supplier, item.project
			credit_account, debit_account = item.deferred_expense_account, item.expense_account

		total_days = date_diff(item.service_end_date, item.service_start_date) + 1
		total_booking_days = date_diff(end_date, start_date) + 1

		if book_deferred_entries_based_on == "Months":
			amount, base_amount = calculate_monthly_amount(
				doc,
				item,
				last_gl_entry,
				start_date,
				end_date,
				total_days,
				total_booking_days,
				account_currency,
			)
		else:
			amount, base_amount = calculate_amount(
				doc, item, last_gl_entry, total_days, total_booking_days, account_currency
			)

		# A period whose base amount rounds to zero posts no GL entry, so move on to the next one
		if not amount or not flt(base_amount, gl_precision):
			prev_posting_date = end_date
		else:
			gl_posting_date = end_date
			prev_posting_date = None
			# check if books nor frozen till endate:
			if accounts_frozen_upto and getdate(end_date) <= getdate(accounts_frozen_upto):
				gl_posting_date = get_last_day(add_days(accounts_frozen_upto, 1))
				prev_posting_date = end_date

			if via_journal_entry:
				posted = book_revenue_via_journal_entry(
					doc,
					credit_account,
					debit_account,
					amount,
					base_amount,
					gl_posting_date,
					project,
					account_currency,
					item.cost_center,
					item,
					deferred_process,
					submit_journal_entry,
				)
			else:
				posted = make_gl_entries(
					doc,
					credit_account,
					debit_account,
					against,
					amount,
					base_amount,
					gl_posting_date,
					project,
					account_currency,
					item.cost_center,
					item,
					deferred_process,
				)

			# Stop only this row, so it is not posted again and again
			if not posted:
				return

		if getdate(end_date) < getdate(posting_date) and not last_gl_entry:
			_book_deferred_revenue_or_expense(
				item,
				via_journal_entry,
				submit_journal_entry,
				book_deferred_entries_based_on,
				prev_posting_date,
			)

	via_journal_entry = cint(
		frappe.db.get_singles_value("Accounts Settings", "book_deferred_entries_via_journal_entry")
	)
	submit_journal_entry = cint(frappe.db.get_singles_value("Accounts Settings", "submit_journal_entries"))
	book_deferred_entries_based_on = frappe.db.get_singles_value(
		"Accounts Settings", "book_deferred_entries_based_on"
	)

	if doc.doctype == "Sales Invoice":
		# Serialize the first recognition with credit notes choosing the deferred account.
		frappe.db.get_value("Sales Invoice", doc.name, "name", for_update=True)
	returned_amounts = get_deferred_revenue_returns(doc)
	for item in doc.get("items"):
		if item.get(enable_check):
			if returned_amount := returned_amounts.get(item.name):
				# Recognize only the retained sale without changing the submitted invoice.
				item = copy.copy(item)
				item.base_net_amount = max(0, flt(item.base_net_amount - returned_amount.base_amount))
				item.net_amount = max(0, flt(item.net_amount - returned_amount.amount))
			_book_deferred_revenue_or_expense(
				item, via_journal_entry, submit_journal_entry, book_deferred_entries_based_on
			)


def process_deferred_accounting(posting_date=None):
	"""Converts deferred income/expense into income/expense
	Executed via background jobs on every month end"""

	if not posting_date:
		posting_date = today()

	if not cint(
		frappe.db.get_singles_value("Accounts Settings", "automatically_process_deferred_accounting_entry")
	):
		return

	start_date = add_months(today(), -1)
	end_date = add_days(today(), -1)

	companies = frappe.get_all("Company")

	for company in companies:
		for record_type in ("Income", "Expense"):
			# Run each company and type on its own, so one failure does not stop the others
			frappe.db.savepoint("process_deferred_accounting")
			try:
				doc = frappe.get_doc(
					doctype="Process Deferred Accounting",
					company=company.name,
					posting_date=posting_date,
					start_date=start_date,
					end_date=end_date,
					type=record_type,
				)

				doc.insert()
				doc.submit()
			except Exception:
				# Booking commits per item outside tests, which releases the savepoint
				if frappe.in_test:
					try:
						frappe.db.rollback(save_point="process_deferred_accounting")
					except Exception:
						# A failed booking has already rolled back the whole transaction
						pass
				else:
					frappe.db.rollback()

				frappe.log_error(
					title=_("Process Deferred Accounting ({0}) failed for {1}").format(
						_(record_type), company.name
					),
					reference_doctype="Company",
					reference_name=company.name,
				)

			if not frappe.in_test:
				frappe.db.commit()


def make_gl_entries(
	doc,
	credit_account,
	debit_account,
	against,
	amount,
	base_amount,
	posting_date,
	project,
	account_currency,
	cost_center,
	item,
	deferred_process=None,
):
	# GL Entry for crediting the amount in the deferred expense
	from erpnext.accounts.general_ledger import make_gl_entries

	if amount == 0:
		return

	def post():
		gl_entries = [
			doc.get_gl_dict(
				{
					"account": credit_account,
					"against": against,
					"credit": base_amount,
					"credit_in_account_currency": amount,
					"cost_center": cost_center,
					"voucher_detail_no": item.name,
					"posting_date": posting_date,
					"project": project,
					"against_voucher_type": "Process Deferred Accounting",
					"against_voucher": deferred_process,
				},
				account_currency,
				item=item,
			),
			doc.get_gl_dict(
				{
					"account": debit_account,
					"against": against,
					"debit": base_amount,
					"debit_in_account_currency": amount,
					"cost_center": cost_center,
					"voucher_detail_no": item.name,
					"posting_date": posting_date,
					"project": project,
					"against_voucher_type": "Process Deferred Accounting",
					"against_voucher": deferred_process,
				},
				account_currency,
				item=item,
			),
		]
		make_gl_entries(gl_entries, cancel=(doc.docstatus == 2), merge_entries=True)

	return post_deferred_entry(doc, post)


def send_mail(deferred_process):
	title = _("Error while processing deferred accounting for {0}").format(deferred_process)
	link = get_link_to_form("Process Deferred Accounting", deferred_process)
	content = _("Deferred accounting failed for some invoices:") + "\n"
	content += _(
		"Please resolve the errors in the Error Log, then book the failed invoices with a new Process Deferred Accounting. Failed run: {0}"
	).format(link)
	sendmail_to_system_managers(title, content)


def book_revenue_via_journal_entry(
	doc,
	credit_account,
	debit_account,
	amount,
	base_amount,
	posting_date,
	project,
	account_currency,
	cost_center,
	item,
	deferred_process=None,
	submit="No",
):
	if amount == 0:
		return

	journal_entry = frappe.new_doc("Journal Entry")
	journal_entry.posting_date = posting_date
	journal_entry.company = doc.company
	journal_entry.voucher_type = "Deferred Revenue" if doc.doctype == "Sales Invoice" else "Deferred Expense"
	journal_entry.process_deferred_accounting = deferred_process

	debit_entry = {
		"account": credit_account,
		"credit": base_amount,
		"credit_in_account_currency": amount,
		"account_currency": account_currency,
		"reference_name": doc.name,
		"reference_type": doc.doctype,
		"reference_detail_no": item.name,
		"cost_center": cost_center,
		"project": project,
	}

	credit_entry = {
		"account": debit_account,
		"debit": base_amount,
		"debit_in_account_currency": amount,
		"account_currency": account_currency,
		"reference_name": doc.name,
		"reference_type": doc.doctype,
		"reference_detail_no": item.name,
		"cost_center": cost_center,
		"project": project,
	}

	for dimension in get_accounting_dimensions():
		debit_entry.update({dimension: item.get(dimension)})

		credit_entry.update({dimension: item.get(dimension)})

	journal_entry.append("accounts", debit_entry)
	journal_entry.append("accounts", credit_entry)

	def post():
		journal_entry.save()
		if submit:
			journal_entry.submit()

	return post_deferred_entry(doc, post)


def post_deferred_entry(doc, post):
	"""Run one deferred posting. On failure, undo only this posting and log the error."""
	side_effects = capture_pending_side_effects()
	frappe.db.savepoint("deferred_posting")
	try:
		post()
	except Exception:
		frappe.db.rollback(save_point="deferred_posting")
		discard_side_effects_since(side_effects)
		doc.log_error(f"Error while processing deferred accounting for Invoice {doc.name}")
		frappe.flags.deferred_accounting_error = True
		return False

	if not frappe.in_test:
		frappe.db.commit()
	return True


def get_deferred_booking_accounts(doctype, voucher_detail_no, dr_or_cr):
	if doctype == "Sales Invoice":
		credit_account, debit_account = frappe.db.get_value(
			"Sales Invoice Item",
			{"name": voucher_detail_no},
			["income_account", "deferred_revenue_account"],
		)
	else:
		credit_account, debit_account = frappe.db.get_value(
			"Purchase Invoice Item",
			{"name": voucher_detail_no},
			["deferred_expense_account", "expense_account"],
		)

	if dr_or_cr == "Debit":
		return debit_account
	else:
		return credit_account
