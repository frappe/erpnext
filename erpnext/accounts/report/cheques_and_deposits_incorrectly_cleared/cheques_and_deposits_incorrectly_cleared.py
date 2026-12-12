# Copyright (c) 2024, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _, qb
from frappe.query_builder import Case
from frappe.query_builder.custom import ConstantColumn
from frappe.utils import flt

from erpnext.accounts.report.bank_reconciliation_statement.bank_reconciliation_statement import (
	get_amount_in_bank_currency,
	get_finance_book_condition,
)


def execute(filters=None):
	validate_account(filters)
	columns = get_columns()
	data = build_data(filters)
	return columns, data


def validate_account(filters):
	"""Allow only the accounts the Desk picker offers: enabled Bank or Cash ledgers of the Company."""
	if not filters.get("account"):
		return

	account = frappe.get_cached_value(
		"Account", filters.account, ["account_type", "is_group", "disabled", "company"], as_dict=True
	)
	if (
		account.account_type not in ("Bank", "Cash")
		or account.is_group
		or account.disabled
		or (filters.get("company") and account.company != filters.company)
	):
		frappe.throw(
			_("{0} must be an enabled Bank or Cash account of Company {1} that is not a group").format(
				frappe.bold(filters.account), frappe.bold(filters.get("company") or account.company)
			),
			title=_("Invalid Filters"),
		)


def build_data(filters):
	vouchers = get_amounts_not_reflected_in_system_for_bank_reconciliation_statement(filters)
	return [build_voucher_dict(voucher) for voucher in vouchers]


def build_voucher_dict(row: dict) -> dict:
	return frappe._dict(
		{
			"payment_document": row.get("doctype"),
			"payment_entry": row.get("name"),
			"posting_date": row.get("posting_date"),
			"clearance_date": row.get("clearance_date"),
			"debit": flt(row.get("debit")),
			"credit": flt(row.get("credit")),
		}
	)


def get_amounts_not_reflected_in_system_for_bank_reconciliation_statement(filters):
	je = qb.DocType("Journal Entry")
	jea = qb.DocType("Journal Entry Account")
	doctype_name = ConstantColumn("Journal Entry")

	journals = (
		qb.from_(je)
		.inner_join(jea)
		.on(je.name == jea.parent)
		.select(
			doctype_name.as_("doctype"),
			je.name,
			jea.debit_in_account_currency.as_("debit"),
			jea.credit_in_account_currency.as_("credit"),
			je.posting_date,
			je.clearance_date,
		)
		.where(
			je.docstatus.eq(1)
			& jea.account.eq(filters.account)
			& get_finance_book_condition(je, filters)
			& je.posting_date.gt(filters.report_date)
			& je.clearance_date.lte(filters.report_date)
			& (je.is_opening.isnull() | je.is_opening.eq("No"))
		)
		.run(as_dict=1)
	)

	pe = qb.DocType("Payment Entry")
	doctype_name = ConstantColumn("Payment Entry")
	payments = (
		qb.from_(pe)
		.select(
			doctype_name.as_("doctype"),
			pe.name,
			Case().when(pe.paid_to.eq(filters.account), pe.received_amount_after_tax).else_(0).as_("debit"),
			Case().when(pe.paid_from.eq(filters.account), pe.paid_amount_after_tax).else_(0).as_("credit"),
			pe.posting_date,
			pe.clearance_date,
		)
		.where(
			pe.docstatus.eq(1)
			& (pe.paid_from.eq(filters.account) | pe.paid_to.eq(filters.account))
			& pe.posting_date.gt(filters.report_date)
			& pe.clearance_date.lte(filters.report_date)
		)
		.run(as_dict=1)
	)

	return journals + payments + get_paid_purchase_invoices(filters)


def get_paid_purchase_invoices(filters) -> list[dict]:
	pi = qb.DocType("Purchase Invoice")
	paid_amount = get_amount_in_bank_currency(filters, pi.paid_amount, pi.base_paid_amount)
	return (
		qb.from_(pi)
		.select(
			ConstantColumn("Purchase Invoice").as_("doctype"),
			pi.name,
			Case().when(paid_amount < 0, paid_amount * -1).else_(0).as_("debit"),
			Case().when(paid_amount > 0, paid_amount).else_(0).as_("credit"),
			pi.posting_date,
			pi.clearance_date,
		)
		.where(
			pi.docstatus.eq(1)
			& pi.is_paid.eq(1)
			& pi.cash_bank_account.eq(filters.account)
			& pi.posting_date.gt(filters.report_date)
			& pi.clearance_date.lte(filters.report_date)
		)
		.run(as_dict=1)
	)


def get_columns():
	return [
		{
			"fieldname": "payment_document",
			"label": _("Payment Document Type"),
			"fieldtype": "Link",
			"options": "DocType",
			"width": 220,
		},
		{
			"fieldname": "payment_entry",
			"label": _("Payment Document"),
			"fieldtype": "Dynamic Link",
			"options": "payment_document",
			"width": 220,
		},
		{
			"fieldname": "debit",
			"label": _("Debit"),
			"fieldtype": "Currency",
			"options": "account_currency",
			"width": 120,
		},
		{
			"fieldname": "credit",
			"label": _("Credit"),
			"fieldtype": "Currency",
			"options": "account_currency",
			"width": 120,
		},
		{"fieldname": "posting_date", "label": _("Posting Date"), "fieldtype": "Date", "width": 110},
		{"fieldname": "clearance_date", "label": _("Clearance Date"), "fieldtype": "Date", "width": 110},
	]
