# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json
from datetime import date

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.custom import ConstantColumn
from frappe.query_builder.functions import Max, Sum
from frappe.utils import cint, create_batch, cstr, flt, getdate

from erpnext import (
	_is_permitted,
	_refuse,
	get_default_cost_center,
	require_party_permission,
)
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import get_dimensions
from erpnext.accounts.doctype.bank_clearance.bank_clearance import (
	set_clearance_date,
	validate_clearance_date,
)
from erpnext.accounts.doctype.bank_transaction.bank_transaction import (
	get_doctypes_for_bank_reconciliation,
	get_total_allocated_amount,
)
from erpnext.accounts.party import get_party_account
from erpnext.accounts.report.bank_reconciliation_statement.bank_reconciliation_statement import (
	get_amounts_not_reflected_in_system,
	get_entries,
)
from erpnext.accounts.utils import get_account_currency, get_balance_on
from erpnext.setup.utils import get_exchange_rate


class BankReconciliationTool(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		account_currency: DF.Link | None
		account_opening_balance: DF.Currency
		bank_account: DF.Link | None
		bank_statement_closing_balance: DF.Currency
		bank_statement_from_date: DF.Date | None
		bank_statement_to_date: DF.Date | None
		company: DF.Link | None
		filter_by_reference_date: DF.Check
		from_reference_date: DF.Date | None
		to_reference_date: DF.Date | None
	# end: auto-generated types

	pass


@frappe.whitelist()
def get_bank_transactions(
	bank_account: str,
	from_date: str | date | None = None,
	to_date: str | date | None = None,
	all_transactions: bool = False,
):
	# returns bank transactions for a bank account
	validate_date_range(from_date, to_date)

	filters = []
	filters.append(["bank_account", "=", bank_account])
	filters.append(["docstatus", "=", 1])
	if not all_transactions:
		filters.append(["unallocated_amount", ">", 0.0])
	if to_date:
		filters.append(["date", "<=", to_date])
	if from_date:
		filters.append(["date", ">=", from_date])
	transactions = frappe.get_list(
		"Bank Transaction",
		fields=[
			"date",
			"deposit",
			"withdrawal",
			"currency",
			"description",
			"transaction_type",
			"name",
			"bank_account",
			"company",
			"allocated_amount",
			"unallocated_amount",
			"reference_number",
			"party_type",
			"party",
			"status",
			"matched_transaction_rule",
		],
		filters=filters,
		order_by="date",
	)
	return transactions


@frappe.whitelist()
def get_account_balance(bank_account: str, till_date: str | date, company: str):
	# returns account balance till the specified date
	frappe.has_permission("Bank Account", "read", bank_account, throw=True)
	account = frappe.db.get_value("Bank Account", bank_account, "account")
	filters = frappe._dict(
		{
			"account": account,
			"report_date": till_date,
			"include_pos_transactions": 1,
			"company": company,
		}
	)
	data = get_entries(filters)

	balance_as_per_system = get_balance_on(
		filters["account"], filters["report_date"], company=filters["company"]
	)

	total_debit, total_credit = 0.0, 0.0
	for d in data:
		total_debit += flt(d.debit)
		total_credit += flt(d.credit)

	amounts_not_reflected_in_system = get_amounts_not_reflected_in_system(filters)

	return flt(balance_as_per_system) - flt(total_debit) + flt(total_credit) + amounts_not_reflected_in_system


@frappe.whitelist()
def get_account_opening_balance(bank_account: str, till_date: str | date):
	# returns the GL balance of the bank account till the specified date, cleared or not
	frappe.has_permission("Bank Account", "read", bank_account, throw=True)
	account = frappe.db.get_value("Bank Account", bank_account, "account")
	return get_balance_on(account, till_date)


@frappe.whitelist(methods=["POST"])
def update_bank_transaction(
	bank_transaction_name: str, reference_number: str, party_type: str | None = None, party: str | None = None
):
	# updates bank transaction based on the new parameters provided by the user from Vouchers
	bank_transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
	bank_transaction.reference_number = reference_number
	bank_transaction.party_type = party_type
	bank_transaction.party = party
	bank_transaction.save()
	return frappe.db.get_all(
		"Bank Transaction",
		filters={"name": bank_transaction_name},
		fields=[
			"date",
			"deposit",
			"withdrawal",
			"currency",
			"description",
			"name",
			"bank_account",
			"company",
			"unallocated_amount",
			"reference_number",
			"party_type",
			"party",
		],
	)[0]


@frappe.whitelist(methods=["POST"])
def create_journal_entry_bts(
	bank_transaction_name: str,
	reference_number: str | None = None,
	reference_date: str | None = None,
	posting_date: str | date | None = None,
	entry_type: str | None = None,
	second_account: str | None = None,
	mode_of_payment: str | None = None,
	party_type: str | None = None,
	party: str | None = None,
	allow_edit: bool | None = None,
):
	# Create a new journal entry based on the bank transaction
	bank_transaction_name = cstr(bank_transaction_name)
	if not bank_transaction_name or not frappe.has_permission(
		"Bank Transaction", "write", doc=bank_transaction_name
	):
		_refuse()
	party = require_party_permission(party_type, party)

	bank_transaction = frappe.db.get_values(
		"Bank Transaction",
		bank_transaction_name,
		fieldname=["name", "deposit", "withdrawal", "bank_account", "currency"],
		as_dict=True,
	)[0]
	company_account = frappe.get_value("Bank Account", bank_transaction.bank_account, "account")
	if not second_account:
		frappe.throw(_("Please select an Account"))

	account_type = frappe.db.get_value("Account", second_account, "account_type")
	if account_type in ["Receivable", "Payable"]:
		if not (party_type and party):
			frappe.throw(
				_("Party Type and Party is required for Receivable / Payable account {0}").format(
					second_account
				)
			)

	company = frappe.get_value("Account", company_account, "company")
	company_default_currency = frappe.get_cached_value("Company", company, "default_currency")
	company_account_currency = frappe.get_cached_value("Account", company_account, "account_currency")
	second_account_currency = frappe.get_cached_value("Account", second_account, "account_currency")

	# determine if multi-currency Journal or not
	is_multi_currency = (
		True
		if company_default_currency != company_account_currency
		or company_default_currency != second_account_currency
		or company_default_currency != bank_transaction.currency
		else False
	)

	accounts = []
	second_account_dict = {
		"account": second_account,
		"account_currency": second_account_currency,
		"credit_in_account_currency": bank_transaction.deposit,
		"debit_in_account_currency": bank_transaction.withdrawal,
		"party_type": party_type,
		"party": party,
		"cost_center": get_default_cost_center(company),
	}

	company_account_dict = {
		"account": company_account,
		"account_currency": company_account_currency,
		"bank_account": bank_transaction.bank_account,
		"credit_in_account_currency": bank_transaction.withdrawal,
		"debit_in_account_currency": bank_transaction.deposit,
		"cost_center": get_default_cost_center(company),
	}

	# convert transaction amount to company currency
	if is_multi_currency:
		exc_rate = get_exchange_rate(bank_transaction.currency, company_default_currency, posting_date)
		withdrawal_in_company_currency = flt(exc_rate * abs(bank_transaction.withdrawal))
		deposit_in_company_currency = flt(exc_rate * abs(bank_transaction.deposit))
	else:
		withdrawal_in_company_currency = bank_transaction.withdrawal
		deposit_in_company_currency = bank_transaction.deposit

	# if second account is of foreign currency, convert and set debit and credit fields.
	if second_account_currency != company_default_currency:
		exc_rate = get_exchange_rate(second_account_currency, company_default_currency, posting_date)
		if not exc_rate:
			if frappe.get_single_value("Currency Exchange Settings", "disabled"):
				frappe.throw(
					_(
						"No exchange rate found for {0} to {1} on {2}. Create a Currency Exchange record, or enable live rates in Currency Exchange Settings."
					).format(
						second_account_currency,
						company_default_currency,
						frappe.utils.formatdate(posting_date),
					)
				)
			# get_exchange_rate has already shown that the live rate could not be fetched
			raise frappe.ValidationError

		precision = frappe.get_precision(
			"Journal Entry Account", "credit_in_account_currency", second_account_currency
		)
		credit = flt(deposit_in_company_currency / exc_rate, precision)
		debit = flt(withdrawal_in_company_currency / exc_rate, precision)
		if credit or debit:
			# Journal Entry recalculates the base amount, so use the rate that gives back the bank amount
			exc_rate = (deposit_in_company_currency + withdrawal_in_company_currency) / (credit + debit)

		second_account_dict.update(
			{
				"exchange_rate": exc_rate,
				"credit": deposit_in_company_currency,
				"debit": withdrawal_in_company_currency,
				"credit_in_account_currency": credit,
				"debit_in_account_currency": debit,
			}
		)
	else:
		second_account_dict.update(
			{
				"exchange_rate": 1,
				"credit": deposit_in_company_currency,
				"debit": withdrawal_in_company_currency,
				"credit_in_account_currency": deposit_in_company_currency,
				"debit_in_account_currency": withdrawal_in_company_currency,
			}
		)

	# if company account is of foreign currency, convert and set debit and credit fields.
	if company_account_currency != company_default_currency:
		exc_rate = get_exchange_rate(company_account_currency, company_default_currency, posting_date)
		company_account_dict.update(
			{
				"exchange_rate": exc_rate,
				"credit": withdrawal_in_company_currency,
				"debit": deposit_in_company_currency,
			}
		)
	else:
		company_account_dict.update(
			{
				"exchange_rate": 1,
				"credit": withdrawal_in_company_currency,
				"debit": deposit_in_company_currency,
				"credit_in_account_currency": withdrawal_in_company_currency,
				"debit_in_account_currency": deposit_in_company_currency,
			}
		)

	accounts.append(second_account_dict)
	accounts.append(company_account_dict)

	journal_entry_dict = {
		"voucher_type": entry_type,
		"company": company,
		"posting_date": posting_date,
		"cheque_date": reference_date,
		"cheque_no": reference_number,
		"mode_of_payment": mode_of_payment,
	}
	if is_multi_currency:
		journal_entry_dict.update({"multi_currency": True})

	journal_entry = frappe.new_doc("Journal Entry")
	journal_entry.update(journal_entry_dict)
	journal_entry.set("accounts", accounts)

	if allow_edit:
		return journal_entry

	journal_entry.insert()
	journal_entry.submit()

	if bank_transaction.deposit > 0.0:
		paid_amount = bank_transaction.deposit
	else:
		paid_amount = bank_transaction.withdrawal

	vouchers = json.dumps(
		[
			{
				"payment_doctype": "Journal Entry",
				"payment_name": journal_entry.name,
				"amount": paid_amount,
			}
		]
	)

	return _reconcile_vouchers(bank_transaction_name, vouchers, is_new_voucher=True)


@frappe.whitelist(methods=["POST"])
def create_payment_entry_bts(
	bank_transaction_name: str,
	reference_number: str | None = None,
	reference_date: str | None = None,
	party_type: str | None = None,
	party: str | None = None,
	posting_date: str | None = None,
	mode_of_payment: str | None = None,
	project: str | None = None,
	cost_center: str | None = None,
	allow_edit: bool | None = None,
	company_bank_account: str | None = None,
):
	# Create a new payment entry based on the bank transaction
	bank_transaction_name = cstr(bank_transaction_name)
	if not bank_transaction_name or not frappe.has_permission(
		"Bank Transaction", "write", doc=bank_transaction_name
	):
		_refuse()
	party = require_party_permission(party_type, party)

	bank_transaction = frappe.db.get_values(
		"Bank Transaction",
		bank_transaction_name,
		fieldname=["name", "unallocated_amount", "deposit", "bank_account"],
		as_dict=True,
	)[0]

	payment_type = "Receive" if bank_transaction.deposit > 0.0 else "Pay"

	bank_account = frappe.get_cached_value("Bank Account", bank_transaction.bank_account, "account")
	company = frappe.get_cached_value("Account", bank_account, "company")
	party_account = get_party_account(party_type, party, company)

	amt_in_bank_acc_currency = bank_transaction.unallocated_amount

	pe = frappe.new_doc("Payment Entry")
	pe.payment_type = payment_type
	pe.company = company
	pe.reference_no = reference_number
	pe.reference_date = reference_date
	pe.party_type = party_type
	pe.party = party
	pe.posting_date = posting_date
	pe.paid_from = party_account if payment_type == "Receive" else bank_account
	pe.paid_to = party_account if payment_type == "Pay" else bank_account
	pe.paid_amount = amt_in_bank_acc_currency if payment_type == "Pay" else 0
	pe.received_amount = amt_in_bank_acc_currency if payment_type == "Receive" else 0
	pe.mode_of_payment = mode_of_payment
	pe.project = project
	pe.cost_center = cost_center
	set_multi_currency_amounts(pe)

	if company_bank_account:
		pe.bank_account = company_bank_account

	pe.validate()

	if allow_edit:
		return pe

	pe.insert()
	pe.submit()

	vouchers = json.dumps(
		[
			{
				"payment_doctype": "Payment Entry",
				"payment_name": pe.name,
				"amount": amt_in_bank_acc_currency,
			}
		]
	)
	return _reconcile_vouchers(bank_transaction_name, vouchers, is_new_voucher=True)


# APIs for new bank reconciliation tool (/banking)


@frappe.whitelist(methods=["GET"])
def get_older_unreconciled_transactions(bank_account: str, from_date: str):
	"""
	Get number of unreconciled transactions before a given date for a bank account
	"""
	count = frappe.db.count(
		"Bank Transaction",
		filters={
			"bank_account": bank_account,
			"date": ["<", from_date],
			"docstatus": 1,
			"unallocated_amount": [">", 0.0],
		},
	)

	if count > 0:
		oldest_transaction = frappe.db.get_list(
			"Bank Transaction",
			filters={
				"bank_account": bank_account,
				"date": ["<", from_date],
				"docstatus": 1,
				"unallocated_amount": [">", 0.0],
			},
			fields=["date"],
			order_by="date",
			limit=1,
		)

		return {"count": count, "oldest_date": oldest_transaction[0].date}
	return {"count": 0, "oldest_date": None}


@frappe.whitelist(methods=["POST"])
def update_clearance_date(
	payment_document: str, payment_entry: str, account: str, clearance_date: str | None
):
	"""
	Update the clearance date of a voucher
	"""

	if not clearance_date:
		clearance_date = None

	# Check for permissions
	frappe.has_permission("Bank Clearance", ptype="write", throw=True)

	if payment_document not in get_doctypes_for_bank_reconciliation():
		frappe.throw(_("{0} is not a voucher this tool can clear").format(payment_document))

	payment_entry = cstr(payment_entry)
	if not payment_entry or not frappe.has_permission(payment_document, "write", doc=payment_entry):
		_refuse()

	frappe.get_doc("Account", account).check_permission("read")
	voucher = frappe.get_doc(payment_document, payment_entry)
	validate_clearance_date(voucher, clearance_date, account)
	set_clearance_date(
		voucher, clearance_date, "Bank Reconciliation Tool", "Bank Reconciliation Tool", account=account
	)


@frappe.whitelist(methods=["POST"])
def clear_clearing_date(voucher_type: str, voucher_name: str):
	"""
	Clear the clearing date of a voucher
	"""
	frappe.has_permission("Bank Clearance", ptype="write", throw=True)
	if voucher_type not in get_doctypes_for_bank_reconciliation():
		frappe.throw(
			_("{0} is not a voucher this tool can clear").format(voucher_type), title=_("Invalid Voucher")
		)

	payment_entry = frappe.get_doc(voucher_type, voucher_name)
	validate_clearance_date(payment_entry, None, None)
	set_clearance_date(payment_entry, None, "Bank Reconciliation Tool", "Bank Reconciliation Tool")


@frappe.whitelist(methods=["POST"])
def create_bulk_internal_transfer(bank_transaction_names: list[str | int], bank_account: str):
	"""
	Create an internal transfer for multiple bank transactions
	"""
	for index in range(len(bank_transaction_names)):
		bank_transaction_names[index] = cstr(bank_transaction_names[index])
		if not bank_transaction_names[index] or not frappe.has_permission(
			"Bank Transaction", "write", doc=bank_transaction_names[index]
		):
			_refuse()
	output = []

	for bank_transaction_name in bank_transaction_names:
		bank_transaction = frappe.db.get_value(
			"Bank Transaction",
			bank_transaction_name,
			["name", "withdrawal", "bank_account", "date", "reference_number", "description"],
			as_dict=True,
		)

		transaction_account = frappe.get_cached_value(
			"Bank Account", bank_transaction.bank_account, "account"
		)

		is_withdrawal = bank_transaction.withdrawal > 0.0

		if is_withdrawal:
			paid_from = transaction_account
			paid_to = bank_account
		else:
			paid_from = bank_account
			paid_to = transaction_account

		reference_no = (bank_transaction.reference_number or bank_transaction.description or "")[:140]

		final_transaction = create_internal_transfer(
			bank_transaction_name=bank_transaction.name,
			posting_date=bank_transaction.date,
			reference_date=bank_transaction.date,
			reference_no=reference_no,
			paid_from=paid_from,
			paid_to=paid_to,
		)

		output.append(final_transaction)

	return output


@frappe.whitelist(methods=["POST"])
def create_internal_transfer(
	bank_transaction_name: str | int,
	posting_date: str | date,
	reference_date: str | date,
	reference_no: str,
	paid_from: str,
	paid_to: str,
	custom_remarks: bool = False,
	remarks: str | None = None,
	mirror_transaction_name: str | int | None = None,
	dimensions: dict | None = None,
):
	"""
	Create an internal transfer payment entry
	"""
	bank_transaction_name = cstr(bank_transaction_name)
	if not bank_transaction_name or not frappe.has_permission(
		"Bank Transaction", "write", doc=bank_transaction_name
	):
		_refuse()
	if mirror_transaction_name:
		mirror_transaction_name = cstr(mirror_transaction_name)
		if not mirror_transaction_name or not frappe.has_permission(
			"Bank Transaction", "write", doc=mirror_transaction_name
		):
			_refuse()

	bank_transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)

	bank_account = frappe.get_cached_value("Bank Account", bank_transaction.bank_account, "account")
	company = frappe.get_cached_value("Account", bank_account, "company")

	is_withdrawal = bank_transaction.withdrawal > 0.0
	counterpart_account = paid_to if is_withdrawal else paid_from
	if counterpart_account:
		counterpart_account = cstr(counterpart_account)
		if is_withdrawal:
			paid_to = counterpart_account
		else:
			paid_from = counterpart_account
		if not frappe.has_permission("Account", "select", doc=counterpart_account):
			_refuse()
	if dimensions:
		dimension_fieldnames = []
		for dimension in get_dimensions(with_cost_center_and_project=True)[0]:
			dimension_fieldnames.append(dimension.fieldname)
		for fieldname in dimensions:
			if fieldname not in dimension_fieldnames:
				_refuse()

	pe = frappe.new_doc("Payment Entry")

	pe.company = company
	pe.payment_type = "Internal Transfer"
	pe.posting_date = posting_date
	pe.reference_date = reference_date
	pe.reference_no = reference_no
	pe.custom_remarks = custom_remarks
	pe.paid_amount = bank_transaction.unallocated_amount
	pe.received_amount = bank_transaction.unallocated_amount

	# TODO: Support multi-currency transactions
	pe.target_exchange_rate = 1.0

	if custom_remarks:
		pe.remarks = remarks

	if dimensions:
		pe.update(dimensions)

	if is_withdrawal:
		pe.paid_to = paid_to
		pe.paid_from = bank_account
	else:
		pe.paid_from = paid_from
		pe.paid_to = bank_account

	pe.insert()
	pe.submit()

	vouchers = json.dumps(
		[
			{
				"payment_doctype": "Payment Entry",
				"payment_name": pe.name,
				"amount": bank_transaction.unallocated_amount,
			}
		]
	)

	transaction_id = _reconcile_vouchers(bank_transaction_name, vouchers, is_new_voucher=True)

	if mirror_transaction_name:
		# Reconcile the mirror transaction
		_reconcile_vouchers(mirror_transaction_name, vouchers, is_new_voucher=False)

	return {
		"transaction": transaction_id,
		"payment_entry": pe,
	}


@frappe.whitelist(methods=["POST"])
def create_bulk_bank_entry_and_reconcile(bank_transactions: list[str | int], account: str):
	"""
	Create bank entries for all transactions and reconcile them
	"""
	for index in range(len(bank_transactions)):
		bank_transactions[index] = cstr(bank_transactions[index])
		if not bank_transactions[index] or not frappe.has_permission(
			"Bank Transaction", "write", doc=bank_transactions[index]
		):
			_refuse()

	output = []

	for bank_transaction in bank_transactions:
		transactions_details = frappe.db.get_value(
			"Bank Transaction",
			bank_transaction,
			[
				"name",
				"deposit",
				"withdrawal",
				"bank_account",
				"currency",
				"unallocated_amount",
				"date",
				"reference_number",
				"description",
			],
			as_dict=True,
		)

		is_credit_card = frappe.get_cached_value(
			"Bank Account", transactions_details.bank_account, "is_credit_card"
		)

		# Check Number will be limited to 140 characters
		cheque_no = (transactions_details.reference_number or transactions_details.description or "")[:140]

		is_withdrawal = transactions_details.withdrawal > 0.0

		entries = []

		gl_account = frappe.get_cached_value("Bank Account", transactions_details.bank_account, "account")

		if is_withdrawal:
			entries.append(
				{
					"account": gl_account,
					"bank_account": transactions_details.bank_account,
					"credit_in_account_currency": transactions_details.unallocated_amount,
					"credit": transactions_details.unallocated_amount,
					"debit_in_account_currency": 0,
					"debit": 0,
				}
			)

			entries.append(
				{
					"account": account,
					"credit": 0,
					"debit": transactions_details.unallocated_amount,
				}
			)
		else:
			entries.append(
				{
					"account": gl_account,
					"bank_account": transactions_details.bank_account,
					"debit_in_account_currency": transactions_details.unallocated_amount,
					"debit": transactions_details.unallocated_amount,
					"credit_in_account_currency": 0,
					"credit": 0,
				}
			)

			entries.append(
				{
					"account": account,
					"debit": 0,
					"credit": transactions_details.unallocated_amount,
				}
			)

		final_transaction = create_bank_entry_and_reconcile(
			bank_transaction_name=bank_transaction,
			cheque_date=transactions_details.date,
			posting_date=transactions_details.date,
			cheque_no=cheque_no,
			user_remark=transactions_details.description,
			entries=entries,
			voucher_type=("Credit Card Entry" if is_credit_card else "Bank Entry"),
		)

		output.append(final_transaction)

	return output


@frappe.whitelist(methods=["POST"])
def create_bank_entry_and_reconcile(
	bank_transaction_name: str | int,
	cheque_date: str | date,
	posting_date: str | date,
	cheque_no: str,
	entries: list,
	user_remark: str | None = None,
	voucher_type: str = "Bank Entry",
	dimensions: dict | None = None,
):
	"""
	Create a bank entry and reconcile it with the bank transaction
	"""
	bank_transaction_name = cstr(bank_transaction_name)
	if not bank_transaction_name or not frappe.has_permission(
		"Bank Transaction", "write", doc=bank_transaction_name
	):
		_refuse()
	for entry in entries:
		entry["party"] = require_party_permission(entry.get("party_type"), entry.get("party"))

	# Create a new journal entry based on the bank transaction
	bank_transaction = frappe.db.get_values(
		"Bank Transaction",
		bank_transaction_name,
		fieldname=["name", "deposit", "withdrawal", "bank_account", "currency", "unallocated_amount"],
		as_dict=True,
	)[0]

	bank_account = frappe.get_cached_value("Bank Account", bank_transaction.bank_account, "account")
	company = frappe.get_cached_value("Account", bank_account, "company")

	default_cost_center = get_default_cost_center(company)

	bank_entry = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"voucher_type": voucher_type,
			"company": company,
			"cheque_date": cheque_date,
			"posting_date": posting_date,
			"cheque_no": cheque_no,
			"user_remark": user_remark,
		}
	)

	if not dimensions:
		dimensions = {}

	for entry in entries:
		# Check if this account is a Income or Expense Account
		# If it is, and no cost center is added, select the company default cost center
		cost_center = entry.get("cost_center")

		if not cost_center:
			report_type = frappe.get_cached_value("Account", entry["account"], "report_type")
			if report_type == "Profit and Loss":
				# Cost center is required
				cost_center = default_cost_center

		bank_entry.append(
			"accounts",
			{
				"account": entry["account"],
				"debit_in_account_currency": entry.get("debit"),
				"credit_in_account_currency": entry.get("credit"),
				"debit": entry.get("debit"),
				"credit": entry.get("credit"),
				"party_type": entry.get("party_type") if entry.get("party") else None,
				"party": entry.get("party"),
				"user_remark": entry.get("user_remark"),
				**entry,
				"cost_center": cost_center,
			},
		)

	set_multi_currency_bank_entry(bank_entry, get_account_currency(bank_account))

	bank_entry.insert()
	bank_entry.submit()

	if bank_transaction.deposit > 0.0:
		paid_amount = bank_transaction.deposit
	else:
		paid_amount = bank_transaction.withdrawal

	transaction = _reconcile_vouchers(
		bank_transaction_name,
		json.dumps(
			[
				{
					"payment_doctype": "Journal Entry",
					"payment_name": bank_entry.name,
					"amount": paid_amount,
				}
			]
		),
		is_new_voucher=True,
	)

	return {
		"transaction": transaction,
		"journal_entry": bank_entry,
	}


def set_multi_currency_bank_entry(bank_entry, bank_currency):
	# the rows come with their amounts in the bank account's currency
	company_currency = frappe.get_cached_value("Company", bank_entry.company, "default_currency")
	for row in bank_entry.accounts:
		row.account_currency = get_account_currency(row.account) or company_currency

	rates = {bank_currency: 1, **{row.account_currency: 1 for row in bank_entry.accounts}}
	if set(rates) == {company_currency}:
		return

	bank_entry.multi_currency = 1
	for currency in rates:
		rates[currency] = get_bank_entry_exchange_rate(currency, company_currency, bank_entry.posting_date)

	bank_amounts = [(flt(row.debit), flt(row.credit)) for row in bank_entry.accounts]
	set_bank_entry_base_amounts(bank_entry, bank_amounts, rates[bank_currency])

	for row, (debit, credit) in zip(bank_entry.accounts, bank_amounts, strict=True):
		if row.account_currency != bank_currency:
			rate = rates[row.account_currency]
			debit = flt(row.debit / rate, row.precision("debit_in_account_currency"))
			credit = flt(row.credit / rate, row.precision("credit_in_account_currency"))

		row.debit_in_account_currency = debit
		row.credit_in_account_currency = credit
		if debit or credit:
			# Journal Entry recalculates the base amount, so use the rate that gives it back
			row.exchange_rate = (row.debit + row.credit) / (debit + credit)


def set_bank_entry_base_amounts(bank_entry, bank_amounts, bank_rate):
	for row, (debit, credit) in zip(bank_entry.accounts, bank_amounts, strict=True):
		row.debit = flt(debit * bank_rate, row.precision("debit"))
		row.credit = flt(credit * bank_rate, row.precision("credit"))

	if flt(sum(debit - credit for debit, credit in bank_amounts), 9):
		return

	# rounding each row can leave a balanced entry off by a few cents
	precision = bank_entry.precision("total_debit")
	last_row = bank_entry.accounts[-1]
	difference = flt(sum(row.debit - row.credit for row in bank_entry.accounts), precision)
	if last_row.debit:
		last_row.debit = flt(last_row.debit - difference, precision)
	else:
		last_row.credit = flt(last_row.credit + difference, precision)


def get_bank_entry_exchange_rate(from_currency, to_currency, posting_date):
	rate = get_exchange_rate(from_currency, to_currency, posting_date)
	if not rate:
		frappe.throw(
			_(
				"Unable to find exchange rate for {0} to {1} for key date {2}. Please create a Currency Exchange record manually"
			).format(from_currency, to_currency, posting_date)
		)
	return rate


@frappe.whitelist(methods=["POST"])
def create_bulk_payment_entry_and_reconcile(
	bank_transaction_names: list[str | int],
	party_type: str,
	party: str | int,
	account: str,
	mode_of_payment: str | None = None,
):
	"""
	Create a payment entry and reconcile it with the bank transaction
	"""
	for index in range(len(bank_transaction_names)):
		bank_transaction_names[index] = cstr(bank_transaction_names[index])
		if not bank_transaction_names[index] or not frappe.has_permission(
			"Bank Transaction", "write", doc=bank_transaction_names[index]
		):
			_refuse()
	party = require_party_permission(party_type, party)
	output = []

	for bank_transaction_name in bank_transaction_names:
		bank_transaction = frappe.db.get_value(
			"Bank Transaction",
			bank_transaction_name,
			[
				"name",
				"deposit",
				"withdrawal",
				"bank_account",
				"company",
				"currency",
				"unallocated_amount",
				"date",
				"reference_number",
				"description",
			],
			as_dict=True,
		)

		transaction_account = frappe.get_cached_value(
			"Bank Account", bank_transaction.bank_account, "account"
		)

		is_withdrawal = bank_transaction.withdrawal > 0.0

		if is_withdrawal:
			paid_from = transaction_account
			paid_to = account
		else:
			paid_from = account
			paid_to = transaction_account

		payment_entry_doc = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Pay" if is_withdrawal else "Receive",
				"bank_account": bank_transaction.bank_account,
				"company": bank_transaction.company,
				"mode_of_payment": mode_of_payment,
				"party_type": party_type,
				"party": party,
				"paid_from": paid_from,
				"paid_to": paid_to,
				"paid_amount": bank_transaction.unallocated_amount,
				"received_amount": bank_transaction.unallocated_amount,
				"reference_date": bank_transaction.date,
				"posting_date": bank_transaction.date,
				"reference_no": (bank_transaction.reference_number or bank_transaction.description or "")[
					:140
				],
			}
		)

		set_multi_currency_amounts(payment_entry_doc)

		payment_entry_doc.insert()
		payment_entry_doc.submit()

		final_transaction = _reconcile_vouchers(
			bank_transaction_name,
			json.dumps(
				[
					{
						"payment_doctype": "Payment Entry",
						"payment_name": payment_entry_doc.name,
						"amount": payment_entry_doc.paid_amount,
					}
				]
			),
			is_new_voucher=True,
		)

		output.append(
			{
				"transaction": final_transaction,
				"payment_entry": payment_entry_doc,
			}
		)

	return output


@frappe.whitelist(methods=["POST"])
def create_payment_entry_and_reconcile(bank_transaction_name: str | int, payment_entry_doc: dict):
	"""
	Create a payment entry and reconcile it with the bank transaction
	"""
	bank_transaction_name = cstr(bank_transaction_name)
	if not bank_transaction_name or not frappe.has_permission(
		"Bank Transaction", "write", doc=bank_transaction_name
	):
		_refuse()
	payment_entry_doc["party"] = require_party_permission(
		payment_entry_doc.get("party_type"), payment_entry_doc.get("party")
	)
	payment_entry = frappe.get_doc(
		{
			**payment_entry_doc,
			"doctype": "Payment Entry",
		}
	)
	set_multi_currency_amounts(payment_entry)
	payment_entry.insert()
	payment_entry.submit()
	transaction = _reconcile_vouchers(
		bank_transaction_name,
		json.dumps(
			[
				{
					"payment_doctype": "Payment Entry",
					"payment_name": payment_entry.name,
					"amount": payment_entry.paid_amount,
				}
			]
		),
		is_new_voucher=True,
	)

	return {
		"transaction": transaction,
		"payment_entry": payment_entry,
	}


def set_multi_currency_amounts(pe):
	"""Set real exchange rates when the bank and party accounts differ in currency."""
	company_currency = frappe.get_cached_value("Company", pe.company, "default_currency")
	pe.paid_from_account_currency = frappe.get_cached_value("Account", pe.paid_from, "account_currency")
	pe.paid_to_account_currency = frappe.get_cached_value("Account", pe.paid_to, "account_currency")

	pe.source_exchange_rate = (
		1.0
		if pe.paid_from_account_currency == company_currency
		else get_exchange_rate(pe.paid_from_account_currency, company_currency, pe.posting_date)
	)
	pe.target_exchange_rate = (
		1.0
		if pe.paid_to_account_currency == company_currency
		else get_exchange_rate(pe.paid_to_account_currency, company_currency, pe.posting_date)
	)

	# derive the party-side amount from the authoritative bank-side amount; Payment Entry books any
	# rounding residual to Exchange Gain/Loss during validation (set_exchange_gain_loss)
	if pe.payment_type == "Receive" and pe.source_exchange_rate:
		base_amount = flt(pe.received_amount) * pe.target_exchange_rate
		pe.paid_amount = flt(base_amount / pe.source_exchange_rate, pe.precision("paid_amount"))
	elif pe.payment_type == "Pay" and pe.target_exchange_rate:
		base_amount = flt(pe.paid_amount) * pe.source_exchange_rate
		pe.received_amount = flt(base_amount / pe.target_exchange_rate, pe.precision("received_amount"))


@frappe.whitelist(methods=["GET"])
def search_for_transfer_transaction(transaction_id: str | int):
	"""
	When users try to create a transfer, we could help them by searching for the mirror transaction.

	So for a withdrawal of 1000, we could search for a deposit of 1000 on the same date.

	If the mirror transaction is found, we return the bank account and account details.
	"""
	company, withdrawal, deposit, date, bank_account = frappe.db.get_value(
		"Bank Transaction", transaction_id, ["company", "withdrawal", "deposit", "date", "bank_account"]
	)

	days = frappe.db.get_single_value("Accounts Settings", "transfer_match_days")

	if days is None:
		days = 3

	min_date = frappe.utils.add_days(date, -days)
	max_date = frappe.utils.add_days(date, days)
	mirror_tx = frappe.db.get_list(
		"Bank Transaction",
		filters={
			"company": company,
			"date": ["between", [min_date, max_date]],
			"withdrawal": deposit,
			"bank_account": ["!=", bank_account],
			"deposit": withdrawal,
			"docstatus": 1,
			"status": "Unreconciled",
		},
		fields=[
			"name",
			"bank_account",
			"reference_number",
			"date",
			"description",
			"withdrawal",
			"deposit",
			"currency",
		],
	)

	if len(mirror_tx) == 1:
		return {
			"name": mirror_tx[0].name,
			"reference_number": mirror_tx[0].reference_number,
			"description": mirror_tx[0].description,
			"currency": mirror_tx[0].currency,
			"withdrawal": mirror_tx[0].withdrawal,
			"deposit": mirror_tx[0].deposit,
			"date": mirror_tx[0].date,
			"bank_account": mirror_tx[0].bank_account,
			"account": frappe.get_cached_value("Bank Account", mirror_tx[0].bank_account, "account"),
		}

	return None


@frappe.whitelist(methods=["POST"])
def auto_reconcile_vouchers(
	bank_account: str,
	from_date: str | date | None = None,
	to_date: str | date | None = None,
	filter_by_reference_date: bool | None = None,
	from_reference_date: str | date | None = None,
	to_reference_date: str | date | None = None,
):
	bank_account = cstr(bank_account)
	if not bank_account or not frappe.has_permission("Bank Account", "read", doc=bank_account):
		_refuse()
	validate_date_range(from_date, to_date, filter_by_reference_date, from_reference_date, to_reference_date)
	bank_transactions = get_bank_transactions(bank_account)
	writable_transactions = []
	for transaction in bank_transactions:
		if _is_permitted("Bank Transaction", transaction.name, "write"):
			writable_transactions.append(transaction)
	bank_transactions = writable_transactions

	if len(bank_transactions) > 10:
		for bank_transaction_batch in create_batch(bank_transactions, 1000):
			frappe.enqueue(
				method="erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.start_auto_reconcile",
				queue="long",
				bank_transactions=bank_transaction_batch,
				from_date=from_date,
				to_date=to_date,
				filter_by_reference_date=filter_by_reference_date,
				from_reference_date=from_reference_date,
				to_reference_date=to_reference_date,
			)
		frappe.msgprint(_("Auto Reconciliation has started in the background"))
	else:
		start_auto_reconcile(
			bank_transactions,
			from_date,
			to_date,
			filter_by_reference_date,
			from_reference_date,
			to_reference_date,
		)


def start_auto_reconcile(
	bank_transactions, from_date, to_date, filter_by_reference_date, from_reference_date, to_reference_date
):
	"""Reconcile matched vouchers the user may write. This filter is the one check outside a whitelisted
	body, because the vouchers exist only after the request and the job runs as the enqueuing user."""
	frappe.flags.auto_reconcile_vouchers = True

	reconciled, partially_reconciled = set(), set()
	for transaction in bank_transactions:
		linked_payments = _get_linked_payments(
			transaction.name,
			["payment_entry", "journal_entry", "sales_invoice"],
			from_date,
			to_date,
			filter_by_reference_date,
			from_reference_date,
			to_reference_date,
		)

		if not linked_payments:
			continue

		vouchers = get_writable_linked_vouchers(linked_payments)
		if not vouchers:
			continue

		updated_transaction = _reconcile_vouchers(transaction.name, json.dumps(vouchers))

		if updated_transaction.status == "Reconciled":
			reconciled.add(updated_transaction.name)
		elif flt(transaction.unallocated_amount) != flt(updated_transaction.unallocated_amount):
			# Partially reconciled (status = Unreconciled & unallocated amount changed)
			partially_reconciled.add(updated_transaction.name)

	alert_message, indicator = get_auto_reconcile_message(partially_reconciled, reconciled)
	frappe.msgprint(title=_("Auto Reconciliation"), msg=alert_message, indicator=indicator)

	frappe.flags.auto_reconcile_vouchers = False


def get_writable_linked_vouchers(linked_payments) -> list:
	vouchers = []
	for entry in linked_payments:
		if entry.get("doctype") and _is_permitted(entry.get("doctype"), entry.get("name"), "write"):
			vouchers.append(
				{
					"payment_doctype": entry.get("doctype"),
					"payment_name": entry.get("name"),
					"amount": entry.get("paid_amount"),
				}
			)
	return vouchers


def get_auto_reconcile_message(partially_reconciled, reconciled):
	"""Returns alert message and indicator for auto reconciliation depending on result state."""
	alert_message, indicator = "", "blue"
	if not partially_reconciled and not reconciled:
		alert_message = _("No matches occurred via auto reconciliation")
		return alert_message, indicator

	indicator = "green"
	if reconciled:
		alert_message += _("{0} Transaction(s) Reconciled").format(len(reconciled))
		alert_message += "<br>"

	if partially_reconciled:
		alert_message += _("{0} {1} Partially Reconciled").format(
			len(partially_reconciled),
			_("Transactions") if len(partially_reconciled) > 1 else _("Transaction"),
		)

	return alert_message, indicator


@frappe.whitelist(methods=["POST"])
def reconcile_vouchers(bank_transaction_name: str | int, vouchers: str | list, is_new_voucher: bool = False):
	bank_transaction_name = cstr(bank_transaction_name)
	if not bank_transaction_name or not frappe.has_permission(
		"Bank Transaction", "write", doc=bank_transaction_name
	):
		_refuse()
	vouchers = frappe.parse_json(vouchers)
	reconcilable_doctypes = get_reconcilable_doctypes()
	for voucher in vouchers:
		payment_doctype = voucher.get("payment_doctype")
		if payment_doctype not in reconcilable_doctypes:
			frappe.throw(_("{0} cannot be reconciled against a bank transaction").format(payment_doctype))
		voucher["payment_name"] = cstr(voucher.get("payment_name"))
		if not voucher["payment_name"] or not frappe.has_permission(
			payment_doctype, "write", doc=voucher["payment_name"]
		):
			_refuse()
	return _reconcile_vouchers(bank_transaction_name, vouchers, is_new_voucher)


def get_reconcilable_doctypes() -> list:
	return [*get_doctypes_for_bank_reconciliation(), "Bank Transaction"]


def _reconcile_vouchers(bank_transaction_name: str | int, vouchers: str | list, is_new_voucher: bool = False):
	# updated clear date of all the vouchers based on the bank transaction
	vouchers = frappe.parse_json(vouchers)
	transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
	transaction.add_payment_entries(vouchers, is_new_voucher)
	transaction.validate_duplicate_references()
	transaction.allocate_payment_entries()
	transaction.update_allocated_amount()
	transaction.set_status()
	transaction.save()

	return transaction


@frappe.whitelist()
def get_linked_payments(
	bank_transaction_name: str,
	document_types: str | list[str] | None = None,
	from_date: str | date | None = None,
	to_date: str | date | None = None,
	filter_by_reference_date: bool | None = None,
	from_reference_date: str | date | None = None,
	to_reference_date: str | date | None = None,
):
	bank_transaction_name = cstr(bank_transaction_name)
	if not bank_transaction_name or not frappe.has_permission(
		"Bank Transaction", "read", doc=bank_transaction_name
	):
		_refuse()
	vouchers = _get_linked_payments(
		bank_transaction_name,
		document_types,
		from_date,
		to_date,
		filter_by_reference_date,
		from_reference_date,
		to_reference_date,
	)
	# matching queries skip permissions, so drop the vouchers the user may not read
	return [
		voucher
		for voucher in vouchers
		if voucher.get("doctype") and _is_permitted(voucher["doctype"], voucher.get("name"), "read")
	]


def _get_linked_payments(
	bank_transaction_name: str,
	document_types: str | list[str] | None = None,
	from_date: str | date | None = None,
	to_date: str | date | None = None,
	filter_by_reference_date: bool | None = None,
	from_reference_date: str | date | None = None,
	to_reference_date: str | date | None = None,
):
	# get all matching payments for a bank transaction
	validate_date_range(from_date, to_date, filter_by_reference_date, from_reference_date, to_reference_date)
	transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
	bank_account = frappe.db.get_values(
		"Bank Account", transaction.bank_account, ["account", "company"], as_dict=True
	)[0]
	(gl_account, company) = (bank_account.account, bank_account.company)
	matching = check_matching(
		gl_account,
		company,
		transaction,
		document_types,
		from_date,
		to_date,
		filter_by_reference_date,
		from_reference_date,
		to_reference_date,
	)
	return subtract_allocations(gl_account, matching)


def validate_date_range(
	from_date,
	to_date,
	filter_by_reference_date=False,
	from_reference_date=None,
	to_reference_date=None,
):
	if cint(filter_by_reference_date):
		from_date, to_date = from_reference_date, to_reference_date
		message = _("From Reference Date cannot be greater than To Reference Date")
	else:
		message = _("From Date cannot be greater than To Date")

	if from_date and to_date and getdate(from_date) > getdate(to_date):
		frappe.throw(message)


def subtract_allocations(gl_account, vouchers):
	"Look up & subtract any existing Bank Transaction allocations"
	copied = []

	voucher_docs = [(voucher.get("doctype"), voucher.get("name")) for voucher in vouchers]
	voucher_allocated_amounts = get_total_allocated_amount(voucher_docs)

	for voucher in vouchers:
		if amount := get_allocated_amount(voucher_allocated_amounts, voucher, gl_account):
			voucher["paid_amount"] -= amount

		copied.append(voucher)
	return copied


def get_allocated_amount(voucher_allocated_amounts, voucher, gl_account):
	if not (voucher_details := voucher_allocated_amounts.get((voucher.get("doctype"), voucher.get("name")))):
		return

	if not (row := voucher_details.get(gl_account)):
		return

	return row.get("total")


def check_matching(
	bank_account,
	company,
	transaction,
	document_types=None,
	from_date=None,
	to_date=None,
	filter_by_reference_date=None,
	from_reference_date=None,
	to_reference_date=None,
):
	document_types = document_types or []
	exact_match = True if "exact_match" in document_types else False

	common_filters = frappe._dict(
		{
			"amount": transaction.unallocated_amount,
			"payment_type": "Receive" if transaction.deposit > 0.0 else "Pay",
			"reference_no": transaction.reference_number,
			"party_type": transaction.party_type,
			"party": transaction.party,
			"bank_account": bank_account,
		}
	)

	queries = get_queries(
		bank_account,
		company,
		transaction,
		document_types,
		from_date,
		to_date,
		filter_by_reference_date,
		from_reference_date,
		to_reference_date,
		exact_match,
		common_filters,
	)

	matching_vouchers = []
	for query in queries:
		matching_vouchers.extend(query.run(as_dict=True))

	return sorted(matching_vouchers, key=lambda x: x["rank"], reverse=True) if matching_vouchers else []


def get_queries(
	bank_account,
	company,
	transaction,
	document_types=None,
	from_date=None,
	to_date=None,
	filter_by_reference_date=None,
	from_reference_date=None,
	to_reference_date=None,
	exact_match=None,
	common_filters=None,
):
	# get queries to get matching vouchers
	account_from_to = "paid_to" if transaction.deposit > 0.0 else "paid_from"
	queries = []

	# get matching queries from all the apps
	for method_name in frappe.get_hooks("get_matching_queries"):
		queries.extend(
			frappe.get_attr(method_name)(
				bank_account,
				company,
				transaction,
				document_types,
				exact_match,
				account_from_to,
				from_date,
				to_date,
				filter_by_reference_date,
				from_reference_date,
				to_reference_date,
				common_filters,
			)
			or []
		)

	return queries


def get_matching_queries(
	bank_account,
	company,
	transaction,
	document_types=None,
	exact_match=None,
	account_from_to=None,
	from_date=None,
	to_date=None,
	filter_by_reference_date=None,
	from_reference_date=None,
	to_reference_date=None,
	common_filters=None,
):
	queries = []
	currency = get_account_currency(bank_account)

	if "payment_entry" in document_types:
		query = get_pe_matching_query(
			exact_match,
			account_from_to,
			transaction,
			from_date,
			to_date,
			filter_by_reference_date,
			from_reference_date,
			to_reference_date,
			common_filters,
		)
		queries.append(query)

	if "journal_entry" in document_types:
		query = get_je_matching_query(
			exact_match,
			transaction,
			from_date,
			to_date,
			filter_by_reference_date,
			from_reference_date,
			to_reference_date,
			common_filters,
		)
		queries.append(query)

	if transaction.deposit > 0.0 and "sales_invoice" in document_types:
		query = get_si_matching_query(exact_match, currency, common_filters, transaction)
		queries.append(query)

	if transaction.withdrawal > 0.0:
		if "purchase_invoice" in document_types:
			query = get_pi_matching_query(exact_match, currency, common_filters)
			queries.append(query)

	if "bank_transaction" in document_types:
		query = get_bt_matching_query(exact_match, transaction)
		queries.append(query)

	return queries


def get_bt_matching_query(exact_match, transaction):
	# get matching bank transaction query
	# find bank transactions in the same bank account with opposite sign
	# same bank account must have same company and currency
	bt = frappe.qb.DocType("Bank Transaction")

	field = "deposit" if transaction.withdrawal > 0.0 else "withdrawal"
	amount_equality = getattr(bt, field) == transaction.unallocated_amount
	amount_rank = frappe.qb.terms.Case().when(amount_equality, 1).else_(0)
	amount_condition = amount_equality if exact_match else getattr(bt, field) > 0.0

	ref_rank = frappe.qb.terms.Case().when(bt.reference_number == transaction.reference_number, 1).else_(0)
	unallocated_rank = (
		frappe.qb.terms.Case().when(bt.unallocated_amount == transaction.unallocated_amount, 1).else_(0)
	)

	party_condition = (
		(bt.party_type == transaction.party_type) & (bt.party == transaction.party) & bt.party.isnotnull()
	)
	party_rank = frappe.qb.terms.Case().when(party_condition, 1).else_(0)

	query = (
		frappe.qb.from_(bt)
		.select(
			(ref_rank + amount_rank + party_rank + unallocated_rank + 1).as_("rank"),
			ConstantColumn("Bank Transaction").as_("doctype"),
			bt.name,
			bt.unallocated_amount.as_("paid_amount"),
			bt.reference_number.as_("reference_no"),
			bt.date.as_("reference_date"),
			bt.party,
			bt.party_type,
			bt.date.as_("posting_date"),
			bt.currency,
		)
		.where(bt.status != "Reconciled")
		.where(bt.name != transaction.name)
		.where(bt.bank_account == transaction.bank_account)
		.where(amount_condition)
		.where(bt.docstatus == 1)
	)
	return query


def get_pe_matching_query(
	exact_match,
	account_from_to,
	transaction,
	from_date,
	to_date,
	filter_by_reference_date,
	from_reference_date,
	to_reference_date,
	common_filters,
):
	# get matching payment entries query
	to_from = "to" if transaction.deposit > 0.0 else "from"
	currency_field = f"paid_{to_from}_account_currency"
	payment_type = "Receive" if transaction.deposit > 0.0 else "Pay"
	pe = frappe.qb.DocType("Payment Entry")

	ref_condition = pe.reference_no == transaction.reference_number
	ref_rank = frappe.qb.terms.Case().when(ref_condition, 1).else_(0)

	amount_field = pe.received_amount_after_tax if account_from_to == "paid_to" else pe.paid_amount_after_tax

	amount_equality = amount_field == transaction.unallocated_amount
	amount_rank = frappe.qb.terms.Case().when(amount_equality, 1).else_(0)
	amount_condition = amount_equality if exact_match else amount_field > 0.0

	party_condition = (
		(pe.party_type == transaction.party_type) & (pe.party == transaction.party) & pe.party.isnotnull()
	)
	party_rank = frappe.qb.terms.Case().when(party_condition, 1).else_(0)

	filter_by_date = pe.posting_date.between(from_date, to_date)
	if cint(filter_by_reference_date):
		filter_by_date = pe.reference_date.between(from_reference_date, to_reference_date)

	query = (
		frappe.qb.from_(pe)
		.select(
			(ref_rank + amount_rank + party_rank + 1).as_("rank"),
			ConstantColumn("Payment Entry").as_("doctype"),
			pe.name,
			amount_field.as_("paid_amount"),
			pe.reference_no,
			pe.reference_date,
			pe.party,
			pe.party_type,
			pe.posting_date,
			getattr(pe, currency_field).as_("currency"),
		)
		.where(pe.docstatus == 1)
		.where(pe.payment_type.isin([payment_type, "Internal Transfer"]))
		.where(pe.clearance_date.isnull())
		.where(getattr(pe, account_from_to) == common_filters.bank_account)
		.where(amount_condition)
		.where(filter_by_date)
		.orderby(pe.reference_date if cint(filter_by_reference_date) else pe.posting_date)
	)

	if frappe.flags.auto_reconcile_vouchers is True:
		query = query.where(ref_condition)

	return query


def get_je_matching_query(
	exact_match,
	transaction,
	from_date,
	to_date,
	filter_by_reference_date,
	from_reference_date,
	to_reference_date,
	common_filters,
):
	# get matching journal entry query
	# We have mapping at the bank level
	# So one bank could have both types of bank accounts like asset and liability
	# So cr_or_dr should be judged only on basis of withdrawal and deposit and not account type
	cr_or_dr = "credit" if transaction.withdrawal > 0.0 else "debit"
	je = frappe.qb.DocType("Journal Entry")
	jea = frappe.qb.DocType("Journal Entry Account")

	amount_field = f"{cr_or_dr}_in_account_currency"

	filter_by_date = je.posting_date.between(from_date, to_date)
	if cint(filter_by_reference_date):
		filter_by_date = je.cheque_date.between(from_reference_date, to_reference_date)

	subquery = (
		frappe.qb.from_(jea)
		.join(je)
		.on(jea.parent == je.name)
		.select(
			Sum(getattr(jea, amount_field)).as_("paid_amount"),
			ConstantColumn("Journal Entry").as_("doctype"),
			je.name,
			# non-grouped columns are constant per grouped JE name (party_type/currency come from the
			# single bank-account line) -> Max() keeps the GROUP BY valid on postgres with the same value
			Max(je.cheque_no).as_("reference_no"),
			Max(je.cheque_date).as_("reference_date"),
			Max(je.pay_to_recd_from).as_("party"),
			Max(jea.party_type).as_("party_type"),
			Max(je.posting_date).as_("posting_date"),
			Max(jea.account_currency).as_("currency"),
		)
		.where(je.docstatus == 1)
		.where(je.voucher_type != "Opening Entry")
		.where(je.clearance_date.isnull())
		.where(jea.account == common_filters.bank_account)
		.where(filter_by_date)
		.groupby(je.name)
		.orderby(Max(je.cheque_date) if cint(filter_by_reference_date) else Max(je.posting_date))
	)

	if frappe.flags.auto_reconcile_vouchers is True:
		subquery = subquery.where(je.cheque_no == transaction.reference_number)

	ref_rank = frappe.qb.terms.Case().when(subquery.reference_no == transaction.reference_number, 1).else_(0)
	amount_equality = subquery.paid_amount == transaction.unallocated_amount
	amount_rank = frappe.qb.terms.Case().when(amount_equality, 1).else_(0)

	query = (
		frappe.qb.from_(subquery)
		.select(
			"*",
			(ref_rank + amount_rank + 1).as_("rank"),
		)
		.where(amount_equality if exact_match else subquery.paid_amount > 0.0)
	)

	return query


def get_si_matching_query(exact_match, currency, common_filters, transaction):
	# get matching sales invoice query
	si = frappe.qb.DocType("Sales Invoice")
	sip = frappe.qb.DocType("Sales Invoice Payment")

	ref_condition = sip.reference_no == transaction.reference_number
	ref_rank = frappe.qb.terms.Case().when(ref_condition, 1).else_(0)

	amount_equality = sip.amount == common_filters.amount
	amount_rank = frappe.qb.terms.Case().when(amount_equality, 1).else_(0)
	amount_condition = amount_equality if exact_match else sip.amount > 0.0

	party_condition = si.customer == common_filters.party
	party_rank = frappe.qb.terms.Case().when(party_condition, 1).else_(0)

	query = (
		frappe.qb.from_(sip)
		.join(si)
		.on(sip.parent == si.name)
		.select(
			(ref_rank + party_rank + amount_rank + 1).as_("rank"),
			ConstantColumn("Sales Invoice").as_("doctype"),
			si.name,
			sip.amount.as_("paid_amount"),
			sip.reference_no,
			ConstantColumn("").as_("reference_date"),
			si.customer.as_("party"),
			ConstantColumn("Customer").as_("party_type"),
			si.posting_date,
			si.currency,
		)
		.where(si.docstatus == 1)
		.where(sip.clearance_date.isnull())
		.where(sip.account == common_filters.bank_account)
		.where(amount_condition)
		.where(si.currency == currency)
	)

	if frappe.flags.auto_reconcile_vouchers is True:
		query = query.where(ref_condition)

	return query


def get_pi_matching_query(exact_match, currency, common_filters):
	# get matching purchase invoice query when they are also used as payment entries (is_paid)
	purchase_invoice = frappe.qb.DocType("Purchase Invoice")

	amount_equality = purchase_invoice.paid_amount == common_filters.amount
	amount_rank = frappe.qb.terms.Case().when(amount_equality, 1).else_(0)
	amount_condition = amount_equality if exact_match else purchase_invoice.paid_amount > 0.0

	party_condition = purchase_invoice.supplier == common_filters.party
	party_rank = frappe.qb.terms.Case().when(party_condition, 1).else_(0)

	query = (
		frappe.qb.from_(purchase_invoice)
		.select(
			(party_rank + amount_rank + 1).as_("rank"),
			ConstantColumn("Purchase Invoice").as_("doctype"),
			purchase_invoice.name,
			purchase_invoice.paid_amount,
			ConstantColumn("").as_("reference_no"),
			ConstantColumn("").as_("reference_date"),
			purchase_invoice.supplier.as_("party"),
			ConstantColumn("Supplier").as_("party_type"),
			purchase_invoice.posting_date,
			purchase_invoice.currency,
		)
		.where(purchase_invoice.docstatus == 1)
		.where(purchase_invoice.is_paid == 1)
		.where(purchase_invoice.clearance_date.isnull())
		.where(purchase_invoice.cash_bank_account == common_filters.bank_account)
		.where(amount_condition)
		.where(purchase_invoice.currency == currency)
	)

	return query
