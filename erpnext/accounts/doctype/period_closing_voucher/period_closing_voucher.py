# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import copy
import math

import frappe
from frappe import _, qb
from frappe.model.meta import get_field_precision
from frappe.query_builder.custom import ConstantColumn
from frappe.query_builder.functions import Count, Max, Min, Sum
from frappe.utils import (
	add_days,
	ceil,
	cint,
	flt,
	fmt_money,
	formatdate,
	get_datetime,
	get_link_to_form,
	getdate,
)

from erpnext import is_perpetual_inventory_enabled
from erpnext.accounts.doctype.account_closing_balance.account_closing_balance import (
	make_closing_entries,
)
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
)
from erpnext.accounts.doctype.gl_entry.gl_entry import validate_frozen_account
from erpnext.accounts.general_ledger import check_freezing_date
from erpnext.accounts.utils import get_account_currency
from erpnext.controllers.accounts_controller import AccountsController
from erpnext.stock.doctype.stock_closing_entry.stock_closing_entry import apply_unscoped_filters
from erpnext.stock.utils import get_stock_value_on

STOCK_VALUE_TOLERANCE_PERCENT = 1


class PeriodClosingVoucher(AccountsController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		closing_account_head: DF.Link
		company: DF.Link
		error_message: DF.Text | None
		fiscal_year: DF.Link
		gle_processing_status: DF.Literal["In Progress", "Completed", "Failed"]
		period_end_date: DF.Date
		period_start_date: DF.Date
		remarks: DF.SmallText
		stock_value_difference: DF.Currency
		transaction_date: DF.Date | None
	# end: auto-generated types

	def validate(self):
		self.validate_start_and_end_date()
		self.check_if_previous_period_closed()
		self.block_if_future_closing_voucher_exists()
		self.check_closing_account()
		self.check_closing_account_currency()
		self.validate_accounts_not_frozen()

	def validate_accounts_not_frozen(self):
		check_freezing_date(self.period_end_date, self.company)

	def validate_start_and_end_date(self):
		self.fy_start_date, self.fy_end_date = frappe.db.get_value(
			"Fiscal Year", self.fiscal_year, ["year_start_date", "year_end_date"]
		)

		prev_closed_period_end_date = get_previous_closed_period_in_current_year(
			self.fiscal_year, self.company
		)
		valid_start_date = (
			add_days(prev_closed_period_end_date, 1) if prev_closed_period_end_date else self.fy_start_date
		)

		if getdate(self.period_start_date) != getdate(valid_start_date):
			frappe.throw(_("Period Start Date must be {0}").format(formatdate(valid_start_date)))

		if getdate(self.period_start_date) > getdate(self.period_end_date):
			frappe.throw(_("Period Start Date cannot be greater than Period End Date"))

		if getdate(self.period_end_date) > getdate(self.fy_end_date):
			frappe.throw(_("Period End Date cannot be greater than Fiscal Year End Date"))

	def check_if_previous_period_closed(self):
		last_closing = self.get_last_closing()
		if last_closing and last_closing.gle_processing_status != "Completed":
			frappe.throw(
				_(
					"Period Closing Voucher {0} has GL Entry Processing Status {1}. Complete or cancel it before closing the next period."
				).format(
					get_link_to_form(self.doctype, last_closing.name), _(last_closing.gle_processing_status)
				)
			)

		last_closed_date = last_closing.period_end_date if last_closing else None
		if last_closed_date and getdate(add_days(last_closed_date, 1)) == getdate(self.period_start_date):
			return

		first_unclosed_date = self.get_first_unclosed_date(last_closed_date)
		if first_unclosed_date:
			open_from = add_days(last_closed_date, 1) if last_closed_date else first_unclosed_date
			frappe.throw(
				_("Previous period is not closed. Close the period from {0} first.").format(
					frappe.bold(formatdate(open_from))
				)
			)

	def get_last_closing(self):
		return frappe.db.get_value(
			"Period Closing Voucher",
			{"company": self.company, "docstatus": 1, "period_end_date": ("<", self.period_start_date)},
			["name", "period_end_date", "gle_processing_status"],
			order_by="period_end_date desc",
			as_dict=True,
		)

	def get_first_unclosed_date(self, last_closed_date):
		posting_date = ("<", self.period_start_date)
		if last_closed_date:
			posting_date = ("between", [add_days(last_closed_date, 1), add_days(self.period_start_date, -1)])

		return frappe.db.get_value(
			"GL Entry",
			{
				"company": self.company,
				"posting_date": posting_date,
				"is_cancelled": 0,
				"is_opening": "No",
				"voucher_type": ("!=", "Period Closing Voucher"),
			},
			"posting_date",
			order_by="posting_date asc",
		)

	def block_if_future_closing_voucher_exists(self):
		future_closing_voucher = self.get_future_closing_voucher()
		if future_closing_voucher:
			action = "cancel" if self.docstatus == 2 else "create"
			frappe.throw(
				_(
					"You cannot {0} this document because another Period Closing Entry {1} exists after {2}"
				).format(action, future_closing_voucher, self.period_end_date)
			)

	def get_future_closing_voucher(self):
		return frappe.db.get_value(
			"Period Closing Voucher",
			{"period_end_date": (">", self.period_end_date), "docstatus": 1, "company": self.company},
			"name",
		)

	def check_closing_account(self):
		account = frappe.get_cached_value(
			"Account",
			self.closing_account_head,
			["root_type", "company", "is_group", "disabled"],
			as_dict=True,
		)

		if account.root_type not in ["Liability", "Equity"]:
			frappe.throw(
				_("Closing Account {0} must be of type Liability / Equity").format(self.closing_account_head)
			)

		if account.company != self.company:
			frappe.throw(
				_("Closing Account {0} does not belong to Company {1}").format(
					self.closing_account_head, self.company
				)
			)

		if account.is_group:
			frappe.throw(_("Closing Account {0} cannot be a group account").format(self.closing_account_head))

		if account.disabled:
			frappe.throw(_("Closing Account {0} is disabled").format(self.closing_account_head))

		validate_frozen_account(self.company, self.closing_account_head)

	def check_closing_account_currency(self):
		account_currency = get_account_currency(self.closing_account_head)
		company_currency = frappe.get_cached_value("Company", self.company, "default_currency")
		if account_currency != company_currency:
			frappe.throw(_("Currency of the Closing Account must be {0}").format(company_currency))

	def before_submit(self):
		if not self.has_stock_transactions():
			return

		self.validate_stock_accounts_balance()
		self.validate_stock_closing_entry()

	def has_stock_transactions(self):
		if not is_perpetual_inventory_enabled(self.company):
			return False

		return bool(
			frappe.db.exists(
				"Stock Ledger Entry",
				{
					"company": self.company,
					"is_cancelled": 0,
					"posting_date": ("<=", self.period_end_date),
				},
			)
		)

	def validate_stock_accounts_balance(self):
		account_balance, stock_value, difference = self.get_stock_value_mismatch()
		if not difference:
			self.stock_value_difference = 0
			return

		if self.is_stock_value_difference_accepted(stock_value, difference):
			return

		currency = frappe.get_cached_value("Company", self.company, "default_currency")
		frappe.throw(
			_(
				"The closing balance {0} of the Stock Asset accounts does not match the closing value {1} of the Stock Balance report as on {2}. Resolve the difference using the Stock Ledger Variance report before closing the period."
			).format(
				frappe.bold(fmt_money(account_balance, currency=currency)),
				frappe.bold(fmt_money(stock_value, currency=currency)),
				frappe.bold(formatdate(self.period_end_date)),
			),
			title=_("Stock Value Mismatch"),
		)

	def is_stock_value_difference_accepted(self, stock_value, difference):
		precision = frappe.get_precision("GL Entry", "debit")
		return is_within_stock_value_tolerance(stock_value, difference) and (
			flt(self.stock_value_difference, precision) == difference
		)

	def get_stock_value_mismatch(self):
		precision = frappe.get_precision("GL Entry", "debit")
		account_balance = flt(self.get_stock_accounts_balance(), precision)
		stock_value = flt(
			get_stock_value_on(posting_date=self.period_end_date, company=self.company), precision
		)

		return account_balance, stock_value, flt(account_balance - stock_value, precision)

	@frappe.whitelist()
	def get_stock_value_difference(self) -> dict:
		if not self.has_stock_transactions():
			return {}

		account_balance, stock_value, difference = self.get_stock_value_mismatch()
		return {
			"account_balance": account_balance,
			"stock_value": stock_value,
			"difference": difference,
			"tolerance": STOCK_VALUE_TOLERANCE_PERCENT,
			"within_tolerance": bool(difference) and is_within_stock_value_tolerance(stock_value, difference),
		}

	def get_stock_accounts_balance(self):
		gle = frappe.qb.DocType("GL Entry")
		account = frappe.qb.DocType("Account")

		stock_accounts = (
			frappe.qb.from_(account)
			.select(account.name)
			.where(
				(account.account_type == "Stock")
				& (account.company == self.company)
				& (account.is_group == 0)
			)
		)

		balance = (
			frappe.qb.from_(gle)
			.select(Sum(gle.debit - gle.credit))
			.where(
				(gle.company == self.company)
				& (gle.is_cancelled == 0)
				& (gle.posting_date <= self.period_end_date)
				& gle.account.isin(stock_accounts)
			)
		).run()

		return flt(balance[0][0]) if balance else 0.0

	def validate_stock_closing_entry(self):
		closing_entry = frappe.db.get_value(
			"Stock Closing Entry",
			apply_unscoped_filters(
				{"company": self.company, "to_date": self.period_end_date, "docstatus": 1}
			),
			["name", "status", "modified"],
			as_dict=True,
		)

		if not closing_entry:
			frappe.throw(
				_(
					"Create a Stock Closing Entry for the entire company with To Date as {0} before submitting the Period Closing Voucher."
				).format(frappe.bold(formatdate(self.period_end_date))),
				title=_("Stock Closing Entry Required"),
			)

		if closing_entry.status == "Outdated":
			self.throw_outdated_stock_closing_entry(closing_entry)

		if closing_entry.status != "Completed":
			frappe.throw(
				_(
					"The Stock Closing Entry for {0} is not completed yet. Wait for it to complete before submitting the Period Closing Voucher."
				).format(frappe.bold(formatdate(self.period_end_date))),
				title=_("Stock Closing Entry In Progress"),
			)

		self.validate_stock_closing_entry_is_fresh(closing_entry)

	def validate_stock_closing_entry_is_fresh(self, closing_entry):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		last_change = (
			frappe.qb.from_(sle)
			.select(Max(sle.modified))
			.where((sle.company == self.company) & (sle.posting_date <= self.period_end_date))
		).run()

		if last_change and last_change[0][0] and last_change[0][0] > closing_entry.modified:
			self.throw_outdated_stock_closing_entry(closing_entry)

	def throw_outdated_stock_closing_entry(self, closing_entry):
		frappe.throw(
			_(
				"Stock transactions were created or modified after the Stock Closing Entry {0} was generated. Regenerate it before submitting the Period Closing Voucher."
			).format(get_link_to_form("Stock Closing Entry", closing_entry.name)),
			title=_("Stock Closing Entry Outdated"),
		)

	def on_submit(self):
		self.db_set("gle_processing_status", "In Progress")
		if frappe.get_single_value("Accounts Settings", "use_legacy_controller_for_pcv"):
			self.make_gl_entries()
		else:
			from frappe.utils.background_jobs import mapreduce

			data = self.get_data_for_mapreduce()
			mapreduce(
				"erpnext.accounts.doctype.period_closing_voucher.period_closing_voucher.process_date_range",
				"erpnext.accounts.doctype.period_closing_voucher.period_closing_voucher.aggregate_partial_result",
				"erpnext.accounts.doctype.period_closing_voucher.period_closing_voucher.summarize_and_post_ledger",
				data,
				self.doctype,
				self.name,
				f"Closing FY {self.fiscal_year}",
			)

	def on_cancel(self):
		self.ignore_linked_doctypes = (
			"GL Entry",
			"Stock Ledger Entry",
			"Payment Ledger Entry",
			"Account Closing Balance",
			"Process Period Closing Voucher",
			"MapReduce Job",
		)

		self.block_if_future_closing_voucher_exists()
		self.validate_accounts_not_frozen()

		if not frappe.get_single_value("Accounts Settings", "use_legacy_controller_for_pcv"):
			from frappe.utils.background_jobs import cancel_mapreduce_job

			cancel_mapreduce_job(self.doctype, self.name)
			self.cancel_process_pcv_docs()

		self.db_set("gle_processing_status", "In Progress")
		self.cancel_gl_entries()

	def cancel_process_pcv_docs(self):
		ppcvs = frappe.db.get_all("Process Period Closing Voucher", {"parent_pcv": self.name, "docstatus": 1})
		for x in ppcvs:
			frappe.get_doc("Process Period Closing Voucher", x.name).cancel()

	def on_trash(self):
		super().on_trash()
		if not frappe.get_single_value("Accounts Settings", "use_legacy_controller_for_pcv"):
			from frappe.utils.background_jobs import remove_mapreduce_job

			remove_mapreduce_job(self.doctype, self.name)

		ppcvs = frappe.db.get_all(
			"Process Period Closing Voucher", {"parent_pcv": self.name, "docstatus": ["in", [1, 2]]}
		)
		for x in ppcvs:
			frappe.delete_doc("Process Period Closing Voucher", x.name, force=True, ignore_permissions=True)

	def make_gl_entries(self):
		if frappe.db.estimate_count("GL Entry") > 100_000:
			frappe.enqueue_task(
				method=process_gl_and_closing_entries,
				doc=self,
				timeout=1800,
			)
			frappe.msgprint(
				_(
					"The GL Entries and closing balances will be processed in the background, it can take a few minutes."
				),
				alert=True,
			)
		else:
			self.post_closing_entries()

	def post_closing_entries(self):
		from erpnext.accounts.general_ledger import make_gl_entries

		gl_entries = self.get_pcv_gl_entries()
		if gl_entries:
			make_gl_entries(gl_entries, merge_entries=False)

		closing_entries = self.get_account_closing_balances()
		make_closing_entries(closing_entries, self.name, self.company, self.period_end_date)
		self.db_set("gle_processing_status", "Completed")

	def reverse_closing_entries(self):
		from erpnext.accounts.general_ledger import make_reverse_gl_entries

		make_reverse_gl_entries(
			voucher_type=self.doctype, voucher_no=self.name, posting_date=self.period_end_date
		)
		delete_closing_entries(self.name)
		self.db_set("gle_processing_status", "Completed")

	def get_pcv_gl_entries(self):
		self.pl_accounts_reverse_gle = []
		self.closing_account_gle = []

		pl_account_balances = self.get_account_balances_based_on_dimensions(report_type="Profit and Loss")
		for dimensions, account_balances in pl_account_balances.items():
			pl_entries = [
				self.get_gle_for_pl_account(acc, balances, dimensions)
				for acc, balances in account_balances.items()
				if acc != "balances" and has_balance(balances)
			]
			if not pl_entries:
				continue

			self.pl_accounts_reverse_gle.extend(pl_entries)
			self.closing_account_gle.append(
				self.get_gle_for_closing_account(get_closing_balance(pl_entries, self.company), dimensions)
			)

		return self.pl_accounts_reverse_gle + self.closing_account_gle

	def get_gle_for_pl_account(self, acc, balances, dimensions):
		balance_in_account_currency = flt(balances.debit_in_account_currency) - flt(
			balances.credit_in_account_currency
		)
		balance_in_company_currency = flt(balances.debit) - flt(balances.credit)
		gl_entry = frappe._dict(
			{
				"company": self.company,
				"posting_date": self.period_end_date,
				"account": acc,
				"account_currency": balances.account_currency,
				"debit_in_account_currency": abs(balance_in_account_currency)
				if balance_in_account_currency < 0
				else 0,
				"debit": abs(balance_in_company_currency) if balance_in_company_currency < 0 else 0,
				"credit_in_account_currency": abs(balance_in_account_currency)
				if balance_in_account_currency > 0
				else 0,
				"credit": abs(balance_in_company_currency) if balance_in_company_currency > 0 else 0,
				"is_period_closing_voucher_entry": 1,
				"voucher_type": "Period Closing Voucher",
				"voucher_no": self.name,
				"fiscal_year": self.fiscal_year,
				"remarks": self.remarks,
				"is_opening": "No",
			}
		)
		self.update_default_dimensions(gl_entry, dimensions)
		return gl_entry

	def get_gle_for_closing_account(self, dimension_balance, dimensions):
		balance_in_company_currency = flt(dimension_balance.balance_in_company_currency)
		debit = balance_in_company_currency if balance_in_company_currency > 0 else 0
		credit = abs(balance_in_company_currency) if balance_in_company_currency < 0 else 0

		gl_entry = frappe._dict(
			{
				"company": self.company,
				"posting_date": self.period_end_date,
				"account": self.closing_account_head,
				"account_currency": frappe.db.get_value(
					"Account", self.closing_account_head, "account_currency"
				),
				"debit_in_account_currency": debit,
				"debit": debit,
				"credit_in_account_currency": credit,
				"credit": credit,
				"is_period_closing_voucher_entry": 1,
				"voucher_type": "Period Closing Voucher",
				"voucher_no": self.name,
				"fiscal_year": self.fiscal_year,
				"remarks": self.remarks,
				"is_opening": "No",
			}
		)
		self.update_default_dimensions(gl_entry, dimensions)
		return gl_entry

	def update_default_dimensions(self, gl_entry, dimensions):
		for i, dimension in enumerate(self.accounting_dimension_fields):
			gl_entry[dimension] = dimensions[i]

	def get_account_balances_based_on_dimensions(self, report_type):
		"""Get balance for dimension-wise pl accounts"""
		self.get_accounting_dimension_fields()
		acc_bal_dict = frappe._dict()
		gl_entries = []

		with frappe.db.unbuffered_cursor():
			gl_entries = self.get_gl_entries_for_current_period(report_type, as_iterator=True)
			for gle in gl_entries:
				acc_bal_dict = self.set_account_balance_dict(gle, acc_bal_dict)

		if report_type == "Balance Sheet" and self.is_first_period_closing_voucher():
			opening_entries = self.get_gl_entries_for_current_period(report_type, only_opening_entries=True)
			for gle in opening_entries:
				acc_bal_dict = self.set_account_balance_dict(gle, acc_bal_dict)

		return acc_bal_dict

	def get_accounting_dimension_fields(self):
		default_dimensions = ["cost_center", "finance_book", "project"]
		self.accounting_dimension_fields = default_dimensions + get_accounting_dimensions()

	def get_gl_entries_for_current_period(self, report_type, only_opening_entries=False, as_iterator=False):
		gle = frappe.qb.DocType("GL Entry")
		account = frappe.qb.DocType("Account")

		group_by_fields = [gle.account]
		group_by_fields += [gle[dimension] for dimension in self.accounting_dimension_fields]

		query = (
			frappe.qb.from_(gle)
			.select(
				*group_by_fields,
				Max(gle.account_currency).as_("account_currency"),
				Sum(gle.debit_in_account_currency).as_("debit_in_account_currency"),
				Sum(gle.credit_in_account_currency).as_("credit_in_account_currency"),
				Sum(gle.debit).as_("debit"),
				Sum(gle.credit).as_("credit"),
			)
			.where(
				(gle.company == self.company)
				& (gle.voucher_type != "Period Closing Voucher")
				& (gle.is_cancelled == 0)
				& gle.account.isin(
					frappe.qb.from_(account).select(account.name).where(account.report_type == report_type)
				)
			)
			.groupby(*group_by_fields)
		)

		if only_opening_entries:
			query = query.where(gle.is_opening == "Yes")
		else:
			query = query.where(
				gle.posting_date.between(self.period_start_date, self.period_end_date)
				& (gle.is_opening == "No")
			)

		return query.run(as_dict=1, as_iterator=as_iterator)

	def set_account_balance_dict(self, gle, acc_bal_dict):
		key = self.get_key(gle)

		acc_bal_dict.setdefault(key, frappe._dict()).setdefault(
			gle.account,
			frappe._dict(
				{
					"debit_in_account_currency": 0,
					"credit_in_account_currency": 0,
					"debit": 0,
					"credit": 0,
					"account_currency": gle.account_currency,
				}
			),
		)

		acc_bal_dict[key][gle.account].debit_in_account_currency += flt(gle.debit_in_account_currency)
		acc_bal_dict[key][gle.account].credit_in_account_currency += flt(gle.credit_in_account_currency)
		acc_bal_dict[key][gle.account].debit += flt(gle.debit)
		acc_bal_dict[key][gle.account].credit += flt(gle.credit)

		# dimension-wise total balances
		acc_bal_dict[key].setdefault(
			"balances",
			frappe._dict(
				{
					"balance_in_account_currency": 0,
					"balance_in_company_currency": 0,
				}
			),
		)

		balance_in_account_currency = flt(gle.debit_in_account_currency) - flt(gle.credit_in_account_currency)
		balance_in_company_currency = flt(gle.debit) - flt(gle.credit)

		acc_bal_dict[key]["balances"].balance_in_account_currency += balance_in_account_currency
		acc_bal_dict[key]["balances"].balance_in_company_currency += balance_in_company_currency

		return acc_bal_dict

	def get_key(self, gle):
		return tuple([gle.get(dimension) for dimension in self.accounting_dimension_fields])

	def get_account_closing_balances(self):
		pl_closing_entries = self.get_closing_entries_for_pl_accounts()
		bs_closing_entries = self.get_closing_entries_for_balance_sheet_accounts()
		closing_entries_for_closing_account = self.get_closing_entries_for_closing_account()
		closing_entries = pl_closing_entries + bs_closing_entries + closing_entries_for_closing_account
		return closing_entries

	def get_closing_entries_for_pl_accounts(self):
		closing_entries = copy.deepcopy(self.pl_accounts_reverse_gle)
		for d in self.pl_accounts_reverse_gle:
			# reverse debit and credit
			gle_copy = copy.deepcopy(d)
			gle_copy.debit = d.credit
			gle_copy.credit = d.debit
			gle_copy.debit_in_account_currency = d.credit_in_account_currency
			gle_copy.credit_in_account_currency = d.debit_in_account_currency
			gle_copy.is_period_closing_voucher_entry = 0
			gle_copy.period_closing_voucher = self.name
			closing_entries.append(gle_copy)

		return closing_entries

	def get_closing_entries_for_balance_sheet_accounts(self):
		closing_entries = []
		balance_sheet_account_balances = self.get_account_balances_based_on_dimensions(
			report_type="Balance Sheet"
		)

		for dimensions, account_balances in balance_sheet_account_balances.items():
			for acc, balances in account_balances.items():
				balance_in_company_currency = flt(balances.debit) - flt(balances.credit)
				if acc != "balances" and balance_in_company_currency:
					closing_entries.append(self.get_closing_entry(acc, balances, dimensions))

		return closing_entries

	def get_closing_entry(self, account, balances, dimensions):
		closing_entry = frappe._dict(
			{
				"company": self.company,
				"closing_date": self.period_end_date,
				"period_closing_voucher": self.name,
				"account": account,
				"account_currency": balances.account_currency,
				"debit_in_account_currency": flt(balances.debit_in_account_currency),
				"debit": flt(balances.debit),
				"credit_in_account_currency": flt(balances.credit_in_account_currency),
				"credit": flt(balances.credit),
				"is_period_closing_voucher_entry": 0,
			}
		)
		self.update_default_dimensions(closing_entry, dimensions)
		return closing_entry

	def get_closing_entries_for_closing_account(self):
		closing_entries = copy.deepcopy(self.closing_account_gle)
		for d in closing_entries:
			d.period_closing_voucher = self.name

		return closing_entries

	def is_first_period_closing_voucher(self):
		first_pcv = frappe.db.get_value(
			"Period Closing Voucher",
			{"company": self.company, "docstatus": 1},
			"name",
			order_by="period_end_date asc",
		)

		if not first_pcv or first_pcv == self.name:
			return True

	def cancel_gl_entries(self):
		if self.get_gle_count_against_current_pcv() > 5000:
			frappe.enqueue(
				process_cancellation,
				voucher_type="Period Closing Voucher",
				voucher_no=self.name,
				queue="long",
				enqueue_after_commit=True,
			)
			frappe.msgprint(
				_("The GL Entries will be cancelled in the background, it can take a few minutes."),
				alert=True,
			)
		else:
			self.reverse_closing_entries()

	def get_gle_count_against_current_pcv(self):
		return frappe.db.count(
			"GL Entry",
			{"voucher_type": "Period Closing Voucher", "voucher_no": self.name, "is_cancelled": 0},
		)

	def get_data_for_mapreduce(self):
		return self.generate_tasks_for_normal_balance() + self.generate_tasks_for_opening_balance()

	def get_period_range_for_tasks(self, start_date, end_date, step_size, report_type, balance_type):
		start_date = getdate(start_date)
		end_date = getdate(end_date)

		# split period into date ranges
		curr_date = getdate(start_date)
		date_splits = []
		while True:
			next_date = getdate(add_days(curr_date, step_size))
			if next_date < end_date:
				date_splits.append(
					{
						"from_date": str(curr_date),
						"to_date": str(next_date),
						"pcv": self.name,
						"report_type": report_type,
						"balance_type": balance_type,
					}
				)
				curr_date = getdate(add_days(next_date, 1))
			else:
				date_splits.append(
					{
						"from_date": str(curr_date),
						"to_date": str(end_date),
						"pcv": self.name,
						"report_type": report_type,
						"balance_type": balance_type,
					}
				)
				break

		return date_splits

	def generate_tasks_for_normal_balance(self):
		# estimation can be wrong by a factor of 2
		gl = qb.DocType("GL Entry")
		raw_query = (
			qb.from_(gl)
			.select(Count(gl.star))
			.where(
				gl.is_cancelled.eq(0) & gl.posting_date.between(self.period_start_date, self.period_end_date)
			)
			.get_sql()
		)

		# estimation can be wrong by a factor of 2
		correction_factor = 2
		if frappe.db.db_type == "postgres":
			analyzer = frappe.json.loads(
				# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- explains a query built with frappe.qb
				(
					frappe.db.sql(
						f"explain (format json) {raw_query}",
					)
				)[0][0]
			)

			estimated_count = analyzer[0].get("Plan").get("Plans")[0].get("Plan Rows") * correction_factor
		else:
			estimated_count = (
				cint(
					# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- explains a query built with frappe.qb
					frappe.db.sql(
						f"explain {raw_query}",
						as_dict=True,
					)[0].rows
				)
				* correction_factor
			)

		job_count = (
			1 if estimated_count / 2000000 < 1 else ceil(estimated_count / 2000000)
		)  # conservative chunk size
		days = (getdate(self.period_end_date) - getdate(self.period_start_date)).days
		step_size = 1 if days / job_count < 1 else ceil(days / job_count)
		return self.get_period_range_for_tasks(
			self.period_start_date, self.period_end_date, step_size, "Balance Sheet", "Normal Balance"
		) + self.get_period_range_for_tasks(
			self.period_start_date, self.period_end_date, step_size, "Profit and Loss", "Normal Balance"
		)

	def generate_tasks_for_opening_balance(self):
		tasks = []
		if self.is_first_period_closing_voucher():
			gl = qb.DocType("GL Entry")
			min = qb.from_(gl).select(Min(gl.posting_date)).run()[0][0]
			max = qb.from_(gl).select(Max(gl.posting_date)).run()[0][0]

			raw_query = (
				qb.from_(gl)
				.select(Count(gl.star))
				.where(gl.is_cancelled.eq(0) & gl.is_opening.eq("Yes") & gl.posting_date.between(min, max))
				.get_sql()
			)

			# estimation can be wrong by a factor of 2
			correction_factor = 2
			if frappe.db.db_type == "postgres":
				analyzer = frappe.json.loads(
					# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- explains a query built with frappe.qb
					(
						frappe.db.sql(
							f"explain (format json) {raw_query}",
						)
					)[0][0]
				)

				estimated_count = analyzer[0].get("Plan").get("Plans")[0].get("Plan Rows") * correction_factor
			else:
				estimated_count = (
					cint(
						# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- explains a query built with frappe.qb
						frappe.db.sql(
							f"explain {raw_query};",
							as_dict=True,
						)[0].rows
					)
					* correction_factor
				)

			job_count = (
				1 if estimated_count / 2000000 < 1 else ceil(estimated_count / 2000000)
			)  # conservative chunk size
			days = (getdate(self.period_end_date) - getdate(self.period_start_date)).days
			step_size = 1 if days / job_count < 1 else ceil(days / job_count)
			tasks = self.get_period_range_for_tasks(min, max, step_size, "Balance Sheet", "Opening Balance")

		return tasks


def process_gl_and_closing_entries(doc):
	run_and_record_failure(
		doc.name,
		_("Period Closing Voucher {0} GL Entry Processing Failed").format(doc.name),
		doc.post_closing_entries,
	)


def process_cancellation(voucher_type, voucher_no):
	run_and_record_failure(
		voucher_no,
		_("Period Closing Voucher {0} GL Entry Cancellation Failed").format(voucher_no),
		frappe.get_doc(voucher_type, voucher_no).reverse_closing_entries,
	)


def run_and_record_failure(pcv_name, title, method, *args):
	frappe.db.savepoint("period_closing")
	try:
		method(*args)
	except Exception as e:
		frappe.db.rollback(save_point="period_closing")
		frappe.log_error(title=title)
		frappe.db.set_value(
			"Period Closing Voucher",
			pcv_name,
			{"error_message": str(e), "gle_processing_status": "Failed"},
		)


def delete_closing_entries(voucher_no):
	closing_balance = frappe.qb.DocType("Account Closing Balance")
	frappe.qb.from_(closing_balance).delete().where(
		closing_balance.period_closing_voucher == voucher_no
	).run()


@frappe.whitelist()
def get_period_start_end_date(fiscal_year: str, company: str):
	frappe.get_doc(
		{"doctype": "Period Closing Voucher", "company": company, "fiscal_year": fiscal_year}
	).check_permission("read")
	fy_start_date, fy_end_date = frappe.db.get_value(
		"Fiscal Year", fiscal_year, ["year_start_date", "year_end_date"]
	)
	prev_closed_period_end_date = get_previous_closed_period_in_current_year(fiscal_year, company)
	period_start_date = (
		add_days(prev_closed_period_end_date, 1) if prev_closed_period_end_date else fy_start_date
	)
	return period_start_date, fy_end_date


def get_previous_closed_period_in_current_year(fiscal_year, company):
	prev_closed_period_end_date = frappe.db.get_value(
		"Period Closing Voucher",
		filters={
			"company": company,
			"fiscal_year": fiscal_year,
			"docstatus": 1,
		},
		fieldname=["period_end_date"],
		order_by="period_end_date desc",
	)
	return prev_closed_period_end_date


def process_date_range(val):
	start_date = val.from_date
	end_date = val.to_date
	pcv = val.pcv
	report_type = val.report_type
	balance_type = val.balance_type
	company = frappe.db.get_value("Period Closing Voucher", pcv, "company")
	dimensions = get_dimensions()

	accounts = frappe.db.get_all(
		"Account", filters={"company": company, "report_type": report_type}, pluck="name"
	)

	gle = qb.DocType("GL Entry")
	query = qb.from_(gle).select(gle.account)
	for dim in dimensions:
		query = query.select(gle[dim])
	query = query.select(
		Sum(gle.debit).as_("debit"),
		Sum(gle.credit).as_("credit"),
		Sum(gle.debit_in_account_currency).as_("debit_in_account_currency"),
		Sum(gle.credit_in_account_currency).as_("credit_in_account_currency"),
		# account_currency is constant per grouped account -> Max() keeps the GROUP BY postgres-valid
		Max(gle.account_currency).as_("account_currency"),
		ConstantColumn(balance_type).as_("balance_type"),
		ConstantColumn(report_type).as_("report_type"),
	).where(
		(gle.company.eq(company))
		& (gle.voucher_type != "Period Closing Voucher")
		& (gle.is_cancelled.eq(0))
		& (gle.posting_date.between(start_date, end_date))
		& (gle.account.isin(accounts))
	)

	if balance_type == "Opening Balance":
		query = query.where(gle.is_opening.eq("Yes"))
	else:
		# Keep balances aligned with legacy PCV logic (non-opening transactions only)
		query = query.where(gle.is_opening.eq("No"))

	query = query.groupby(gle.account)
	for dim in dimensions:
		query = query.groupby(gle[dim])

	res = query.run(as_dict=True)
	return res


def aggregate_partial_result(final, partial_res):
	if final is None:
		final = []

	if partial_res:
		final.extend([frappe._dict(x) for x in partial_res])

	return final


def get_dimensions():
	from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
		get_accounting_dimensions,
	)

	default_dimensions = ["cost_center", "finance_book", "project"]
	dimensions = default_dimensions + get_accounting_dimensions()
	return dimensions


def summarize_and_post_ledger(result, ref_dt, ref_dn):
	run_and_record_failure(
		ref_dn,
		_("Period Closing Voucher {0} GL Entry Processing Failed").format(ref_dn),
		post_summarized_ledger,
		frappe.get_doc(ref_dt, ref_dn),
		result,
	)


def post_summarized_ledger(pcv, result):
	from erpnext.accounts.doctype.process_period_closing_voucher.process_period_closing_voucher import (
		build_dimension_wise_balance_dict,
		get_bs_closing_entries,
		get_closing_account_closing_entry,
		get_gle_for_closing_account,
		get_gle_for_pl_account,
		get_p_l_closing_entries,
	)

	result = [frappe._dict(x) for x in result]

	# generate and post closing entries for P&L accounts
	pl_entries = [x for x in result if x.report_type == "Profit and Loss"]
	pl_dimension_wise_acc_balance = build_dimension_wise_balance_dict(pl_entries)

	# build gl map
	pl_accounts_reverse_gle = []
	closing_account_gle = []

	for dimensions, account_balances in pl_dimension_wise_acc_balance.items():
		pl_entries = [
			get_gle_for_pl_account(pcv, acc, balances, dimensions)
			for acc, balances in account_balances.items()
			if acc != "balances" and has_balance(balances)
		]
		if not pl_entries:
			continue

		pl_accounts_reverse_gle.extend(pl_entries)
		closing_account_gle.append(
			get_gle_for_closing_account(pcv, get_closing_balance(pl_entries, pcv.company), dimensions)
		)

	gl_entries = pl_accounts_reverse_gle + closing_account_gle
	if gl_entries:
		from erpnext.accounts.general_ledger import make_gl_entries

		make_gl_entries(gl_entries, merge_entries=False)

	# generate and post account closing balance for balance sheet accounts
	bs_entries = [x for x in result if x.report_type == "Balance Sheet"]
	bs_dimension_wise_acc_balance = build_dimension_wise_balance_dict(bs_entries)
	pl_closing_entries = get_p_l_closing_entries(pl_accounts_reverse_gle, pcv)
	bs_closing_entries = get_bs_closing_entries(bs_dimension_wise_acc_balance, pcv)
	closing_entries_for_closing_account = get_closing_account_closing_entry(closing_account_gle, pcv)
	closing_entries = pl_closing_entries + bs_closing_entries + closing_entries_for_closing_account

	make_closing_entries(closing_entries, pcv.name, pcv.company, pcv.period_end_date)

	frappe.db.set_value("Period Closing Voucher", pcv.name, "gle_processing_status", "Completed")


def has_balance(balances):
	return bool(
		flt(balances.debit) - flt(balances.credit)
		or flt(balances.debit_in_account_currency) - flt(balances.credit_in_account_currency)
	)


def get_closing_balance(pl_entries, company):
	precision = get_field_precision(
		frappe.get_meta("GL Entry").get_field("debit"),
		currency=frappe.get_cached_value("Company", company, "default_currency"),
	)
	for entry in pl_entries:
		entry.debit = flt(entry.debit, precision)
		entry.credit = flt(entry.credit, precision)

	balance = math.fsum(entry.credit - entry.debit for entry in pl_entries)
	return frappe._dict(balance_in_company_currency=flt(balance, precision))


def is_within_stock_value_tolerance(stock_value, difference):
	return abs(difference) <= abs(stock_value) * STOCK_VALUE_TOLERANCE_PERCENT / 100
