from collections import defaultdict

import frappe
from frappe.query_builder.functions import CombineDatetime, IfNull
from frappe.utils import create_batch

INVOICE_REFERENCES = (
	("POS Invoice Reference", "POS Invoice", "pos_invoice"),
	("Sales Invoice Reference", "Sales Invoice", "sales_invoice"),
)


def execute():
	set_reference_currency()

	invoice_currency = get_invoice_currency_by_closing_entry()
	closing_currency = {
		name: invoice_currency.get(name) or profile_currency
		for name, profile_currency in get_entries_without_currency("POS Closing Entry")
	}
	update_currency("POS Closing Entry", closing_currency)

	opening_entries = get_entries_without_currency(
		"POS Opening Entry", "pos_closing_entry", "status", "pos_profile", "user", "period_start_date"
	)
	stored_closing_currency = get_closing_entry_currency({d[2] for d in opening_entries if d[2]})
	opening_currency = {
		name: stored_closing_currency.get(closing_entry)
		or (status == "Open" and get_open_session_currency(pos_profile, user, start))
		or profile_currency
		for name, profile_currency, closing_entry, status, pos_profile, user, start in opening_entries
	}
	update_currency("POS Opening Entry", opening_currency)


def set_reference_currency():
	for reference_doctype, invoice_doctype, invoice_field in INVOICE_REFERENCES:
		reference = frappe.qb.DocType(reference_doctype)
		invoice = frappe.qb.DocType(invoice_doctype)
		rows = (
			frappe.qb.from_(reference)
			.join(invoice)
			.on(invoice.name == reference[invoice_field])
			.select(reference.name, invoice.currency)
			.where(IfNull(reference.currency, "") == "")
			.run()
		)
		update_currency(reference_doctype, dict(rows))


def get_entries_without_currency(doctype, *fields):
	entry = frappe.qb.DocType(doctype)
	profile = frappe.qb.DocType("POS Profile")

	return (
		frappe.qb.from_(entry)
		.left_join(profile)
		.on(profile.name == entry.pos_profile)
		.select(entry.name, profile.currency, *(entry[field] for field in fields))
		.where(entry.currency.isnull() | (entry.currency == ""))
		.run()
	)


def get_invoice_currency_by_closing_entry():
	currency_by_closing_entry = {}
	for reference_doctype, invoice_doctype, invoice_field in INVOICE_REFERENCES:
		reference = frappe.qb.DocType(reference_doctype)
		invoice = frappe.qb.DocType(invoice_doctype)
		query = (
			frappe.qb.from_(reference)
			.join(invoice)
			.on(invoice.name == reference[invoice_field])
			.select(reference.parent, invoice.currency)
			.where(reference.parenttype == "POS Closing Entry")
			.distinct()
		)
		for closing_entry, currency in exclude_customer_currency(query, invoice).run():
			currency_by_closing_entry.setdefault(closing_entry, currency)

	return currency_by_closing_entry


def get_open_session_currency(pos_profile, user, start):
	for invoice_doctype in ("POS Invoice", "Sales Invoice"):
		invoice = frappe.qb.DocType(invoice_doctype)
		query = (
			frappe.qb.from_(invoice)
			.select(invoice.currency)
			.where(
				(invoice.owner == user)
				& (invoice.docstatus == 1)
				& (invoice.is_pos == 1)
				& (invoice.pos_profile == pos_profile)
				& (CombineDatetime(invoice.posting_date, invoice.posting_time) >= start)
			)
			.limit(1)
		)
		if invoice_doctype == "Sales Invoice":
			query = query.where(invoice.is_created_using_pos == 1)

		rows = exclude_customer_currency(query, invoice).run()
		if rows:
			return rows[0][0]


def exclude_customer_currency(query, invoice):
	customer = frappe.qb.DocType("Customer")
	return (
		query.left_join(customer)
		.on(customer.name == invoice.customer)
		.where(IfNull(customer.default_currency, "") != invoice.currency)
	)


def get_closing_entry_currency(closing_entries):
	if not closing_entries:
		return {}

	return dict(
		frappe.get_all(
			"POS Closing Entry",
			filters={"name": ("in", list(closing_entries))},
			fields=["name", "currency"],
			as_list=True,
		)
	)


def update_currency(doctype, currency_by_name):
	names_by_currency = defaultdict(list)
	for name, currency in currency_by_name.items():
		if currency:
			names_by_currency[currency].append(name)

	entry = frappe.qb.DocType(doctype)
	for currency, names in names_by_currency.items():
		for chunk in create_batch(names, 1000):
			frappe.qb.update(entry).set(entry.currency, currency).where(entry.name.isin(chunk)).run()
