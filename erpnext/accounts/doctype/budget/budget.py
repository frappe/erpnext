# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import Case, Criterion
from frappe.query_builder.functions import Coalesce, Sum
from frappe.utils import add_months, flt, fmt_money, get_last_day, getdate
from frappe.utils.data import get_first_day
from pypika.terms import ExistsCriterion

from erpnext.accounts.default_accounts import COST_OF_GOODS_SOLD, get_default_account
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
)
from erpnext.accounts.utils import get_fiscal_year


class BudgetError(frappe.ValidationError):
	pass


class DuplicateBudgetError(frappe.ValidationError):
	pass


class BudgetCheckConflictError(frappe.QueryDeadlockError, frappe.RetryBackgroundJobError):
	# Frappe v15 and v16 do not set this on QueryDeadlockError
	http_status_code = 508


# A category that does not apply still has hidden actions, which are often Stop by default.
CATEGORY_ACTION_FIELDS = {
	"applicable_on_material_request": (
		"action_if_annual_budget_exceeded_on_mr",
		"action_if_accumulated_monthly_budget_exceeded_on_mr",
	),
	"applicable_on_purchase_order": (
		"action_if_annual_budget_exceeded_on_po",
		"action_if_accumulated_monthly_budget_exceeded_on_po",
	),
	"applicable_on_booking_actual_expenses": (
		"action_if_annual_budget_exceeded",
		"action_if_accumulated_monthly_budget_exceeded",
	),
	"applicable_on_cumulative_expense": (
		"action_if_annual_exceeded_on_cumulative_expense",
		"action_if_accumulated_monthly_exceeded_on_cumulative_expense",
	),
}


class Budget(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.budget_distribution.budget_distribution import BudgetDistribution

		account: DF.Link
		action_if_accumulated_monthly_budget_exceeded: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_accumulated_monthly_budget_exceeded_on_mr: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_accumulated_monthly_budget_exceeded_on_po: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_accumulated_monthly_exceeded_on_cumulative_expense: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_annual_budget_exceeded: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_annual_budget_exceeded_on_mr: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_annual_budget_exceeded_on_po: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_annual_exceeded_on_cumulative_expense: DF.Literal["", "Stop", "Warn", "Ignore"]
		amended_from: DF.Link | None
		applicable_on_booking_actual_expenses: DF.Check
		applicable_on_cumulative_expense: DF.Check
		applicable_on_material_request: DF.Check
		applicable_on_purchase_order: DF.Check
		budget_against: DF.Literal["", "Cost Center", "Project"]
		budget_amount: DF.Currency
		budget_distribution: DF.Table[BudgetDistribution]
		budget_distribution_total: DF.Currency
		budget_end_date: DF.Date | None
		budget_start_date: DF.Date | None
		commitment_version: DF.Int
		company: DF.Link
		cost_center: DF.Link | None
		distribute_equally: DF.Check
		distribution_frequency: DF.Literal["Monthly", "Quarterly", "Half-Yearly", "Yearly"]
		from_fiscal_year: DF.Link
		naming_series: DF.Literal["BUDGET-.########"]
		project: DF.Link | None
		revision_of: DF.Data | None
		to_fiscal_year: DF.Link
	# end: auto-generated types

	def validate(self):
		if not self.get(frappe.scrub(self.budget_against)):
			frappe.throw(_("{0} is mandatory").format(self.budget_against))
		self.validate_budget_amount()
		self.validate_fiscal_year()
		self.set_fiscal_year_dates()
		self.validate_duplicate()
		self.validate_account()
		self.set_null_value()
		self.validate_applicable_for()
		self.validate_existing_expenses()

	def validate_budget_amount(self):
		if self.budget_amount <= 0:
			frappe.throw(_("Budget Amount can not be {0}.").format(self.budget_amount))

	def validate_fiscal_year(self):
		if self.from_fiscal_year:
			self.validate_fiscal_year_company(self.from_fiscal_year, self.company)
		if self.to_fiscal_year:
			self.validate_fiscal_year_company(self.to_fiscal_year, self.company)

	def validate_fiscal_year_company(self, fiscal_year, company):
		linked_companies = frappe.get_all(
			"Fiscal Year Company", filters={"parent": fiscal_year}, pluck="company"
		)
		if linked_companies and company not in linked_companies:
			frappe.throw(_("Fiscal Year {0} is not available for Company {1}.").format(fiscal_year, company))

	def set_fiscal_year_dates(self):
		if self.from_fiscal_year:
			self.budget_start_date = frappe.get_cached_value(
				"Fiscal Year", self.from_fiscal_year, "year_start_date"
			)
		if self.to_fiscal_year:
			self.budget_end_date = frappe.get_cached_value(
				"Fiscal Year", self.to_fiscal_year, "year_end_date"
			)

		if self.budget_start_date > self.budget_end_date:
			frappe.throw(_("From Fiscal Year cannot be greater than To Fiscal Year"))

	def validate_duplicate(self):
		budget_against_field = frappe.scrub(self.budget_against)
		budget_against = self.get(budget_against_field)
		account = self.account

		if not account:
			return

		budget = frappe.qb.DocType("Budget")
		fy_from = frappe.qb.DocType("Fiscal Year").as_("fy_from")
		fy_to = frappe.qb.DocType("Fiscal Year").as_("fy_to")
		existing_budget = (
			frappe.qb.from_(budget)
			.inner_join(fy_from)
			.on(fy_from.name == budget.from_fiscal_year)
			.inner_join(fy_to)
			.on(fy_to.name == budget.to_fiscal_year)
			.select(budget.name, budget.account)
			.where(
				(budget.docstatus < 2)
				& (budget.company == self.company)
				& (budget[budget_against_field] == budget_against)
				& (budget.account == account)
				& (budget.name != self.name)
				& (fy_from.year_start_date <= self.budget_end_date)
				& (fy_to.year_end_date >= self.budget_start_date)
			)
			.run(as_dict=True)
		)

		if existing_budget:
			d = existing_budget[0]
			frappe.throw(
				_(
					"Another Budget record '{0}' already exists against {1} '{2}' and account '{3}' with overlapping fiscal years."
				).format(d.name, self.budget_against, budget_against, d.account),
				DuplicateBudgetError,
			)

	def validate_account(self):
		if not self.account:
			frappe.throw(_("Account is mandatory"))

		account_details = frappe.get_cached_value(
			"Account", self.account, ["is_group", "company", "report_type"], as_dict=1
		)

		if account_details.is_group:
			frappe.throw(_("Budget cannot be assigned against Group Account {0}").format(self.account))
		elif account_details.company != self.company:
			frappe.throw(_("Account {0} does not belong to company {1}").format(self.account, self.company))
		elif account_details.report_type != "Profit and Loss":
			frappe.throw(
				_(
					"Budget cannot be assigned against {0}, as its Root Type is not of Income or Expense"
				).format(self.account)
			)

	def set_null_value(self):
		if self.budget_against == "Cost Center":
			self.project = None
		else:
			self.cost_center = None

	def validate_applicable_for(self):
		if self.applicable_on_material_request and not (
			self.applicable_on_purchase_order and self.applicable_on_booking_actual_expenses
		):
			frappe.throw(
				_("Please enable Applicable on Purchase Order and Applicable on Booking Actual Expenses")
			)

		elif self.applicable_on_purchase_order and not (self.applicable_on_booking_actual_expenses):
			frappe.throw(_("Please enable Applicable on Booking Actual Expenses"))

		elif not (
			self.applicable_on_material_request
			or self.applicable_on_purchase_order
			or self.applicable_on_booking_actual_expenses
		):
			self.applicable_on_booking_actual_expenses = 1

	def validate_existing_expenses(self):
		if self.is_new() and self.revision_of:
			return

		params = frappe._dict(
			{
				"company": self.company,
				"account": self.account,
				"budget_start_date": self.budget_start_date,
				"budget_end_date": self.budget_end_date,
				"budget_against_field": frappe.scrub(self.budget_against),
				"budget_against_doctype": frappe.unscrub(self.budget_against),
			}
		)

		params[params.budget_against_field] = self.get(params.budget_against_field)

		if frappe.get_cached_value("DocType", params.budget_against_doctype, "is_tree"):
			params.is_tree = True
		else:
			params.is_tree = False

		actual_spent = get_actual_expense(params)

		if actual_spent > self.budget_amount:
			frappe.throw(
				_(
					"Spending for Account {0} ({1}) between {2} and {3} "
					"has already exceeded the new allocated budget. "
					"Spent: {4}, Budget: {5}"
				).format(
					frappe.bold(self.account),
					frappe.bold(self.company),
					frappe.bold(self.budget_start_date),
					frappe.bold(self.budget_end_date),
					frappe.bold(frappe.utils.fmt_money(actual_spent)),
					frappe.bold(frappe.utils.fmt_money(self.budget_amount)),
				),
				title=_("Budget Limit Exceeded"),
			)

	def before_save(self):
		self.allocate_budget()
		self.budget_distribution_total = sum(flt(row.amount) for row in self.budget_distribution)

	def before_update_after_submit(self):
		self.keep_commitment_version()

	def before_cancel(self):
		self.keep_commitment_version()

	def keep_commitment_version(self):
		self.commitment_version = self.get_doc_before_save().commitment_version

	def on_update(self):
		self.validate_distribution_totals()

	def allocate_budget(self):
		if self._should_skip_allocation():
			return

		if self._should_recalculate_manual_distribution():
			self._recalculate_manual_distribution()
			return

		if not self.should_regenerate_budget_distribution():
			return

		self._regenerate_distribution()

	def _should_skip_allocation(self):
		return self.revision_of and not self.distribute_equally

	def _should_recalculate_manual_distribution(self):
		return (
			not self.distribute_equally
			and bool(self.budget_distribution)
			and self._is_only_budget_amount_changed()
		)

	def _is_only_budget_amount_changed(self):
		old = self.get_doc_before_save()
		if not old:
			return False

		return (
			old.budget_amount != self.budget_amount
			and old.distribution_frequency == self.distribution_frequency
			and old.budget_start_date == self.budget_start_date
			and old.budget_end_date == self.budget_end_date
		)

	def _recalculate_manual_distribution(self):
		for row in self.budget_distribution:
			row.amount = flt((row.percent / 100) * self.budget_amount, 3)

	def should_regenerate_budget_distribution(self):
		"""Check whether budget distribution should be recalculated."""
		old_doc = self.get_doc_before_save() if not self.is_new() else None
		if not old_doc or not self.budget_distribution:
			return True

		if old_doc:
			changed_fields = [
				"from_fiscal_year",
				"to_fiscal_year",
				"budget_amount",
				"distribution_frequency",
			]
			for field in changed_fields:
				if old_doc.get(field) != self.get(field):
					return True

		return bool(self.distribute_equally)

	def _regenerate_distribution(self):
		self.set("budget_distribution", [])

		periods = self.get_budget_periods()
		total_periods = len(periods)
		row_percent = 100 / total_periods if total_periods else 0

		for start_date, end_date in periods:
			row = self.append("budget_distribution", {})
			row.start_date = start_date
			row.end_date = end_date
			self.add_allocated_amount(row, row_percent)

		self.budget_distribution_total = self.budget_amount

	def get_budget_periods(self):
		"""Return list of (start_date, end_date) tuples based on frequency."""
		frequency = self.distribution_frequency
		periods = []

		start_date = getdate(self.budget_start_date)
		end_date = getdate(self.budget_end_date)

		while start_date <= end_date:
			period_start = get_first_day(start_date)
			period_end = self.get_period_end(period_start, frequency)
			period_end = min(period_end, end_date)

			periods.append((period_start, period_end))
			start_date = add_months(period_start, self.get_month_increment(frequency))

		return periods

	def get_period_end(self, start_date, frequency):
		"""Return the correct end date for a given frequency."""
		if frequency == "Monthly":
			return get_last_day(start_date)
		elif frequency == "Quarterly":
			return get_last_day(add_months(start_date, 2))
		elif frequency == "Half-Yearly":
			return get_last_day(add_months(start_date, 5))
		else:  # Yearly
			return get_last_day(add_months(start_date, 11))

	def get_month_increment(self, frequency):
		"""Return how many months to move forward for the next period."""
		return {
			"Monthly": 1,
			"Quarterly": 3,
			"Half-Yearly": 6,
			"Yearly": 12,
		}.get(frequency, 1)

	def add_allocated_amount(self, row, row_percent):
		row.amount = flt(self.budget_amount * row_percent / 100, 3)
		row.percent = flt(row_percent, 3)

	def validate_distribution_totals(self):
		if self.should_regenerate_budget_distribution():
			return

		total_amount = sum(flt(d.amount) for d in self.budget_distribution)
		total_percent = sum(flt(d.percent) for d in self.budget_distribution)

		if flt(abs(total_amount - self.budget_amount), 2) > 0.10:
			frappe.throw(
				_("Total distributed amount {0} must be equal to Budget Amount {1}").format(
					flt(total_amount, 2), self.budget_amount
				)
			)

		if flt(abs(total_percent - 100), 2) > 0.10:
			frappe.throw(
				_("Total distribution percent must equal 100 (currently {0})").format(round(total_percent, 2))
			)


def validate_expense_against_budget(params, expense_amount=0):
	params = frappe._dict(params)
	if not frappe.db.count("Budget", cache=True):
		return

	# A ledger credit lowers the expense, so allow it even when the budget is already exceeded
	if flt(params.get("credit")) > flt(params.get("debit")):
		return

	if not params.fiscal_year:
		params.fiscal_year = get_fiscal_year(params.get("posting_date"), company=params.get("company"))[0]

	posting_date = getdate(params.get("posting_date"))
	posting_fiscal_year = get_fiscal_year(posting_date, company=params.get("company"))[0]
	year_start_date, year_end_date = get_fiscal_year_date_range(posting_fiscal_year, posting_fiscal_year)

	budget = frappe.qb.DocType("Budget")
	fy_from = frappe.qb.DocType("Fiscal Year").as_("fy_from")
	fy_to = frappe.qb.DocType("Fiscal Year").as_("fy_to")
	budget_exists = (
		frappe.qb.from_(budget)
		.inner_join(fy_from)
		.on(fy_from.name == budget.from_fiscal_year)
		.inner_join(fy_to)
		.on(fy_to.name == budget.to_fiscal_year)
		.select(budget.name)
		.where(
			(budget.company == params.company)
			& (budget.docstatus == 1)
			& (fy_from.year_start_date <= year_end_date)
			& (fy_to.year_end_date >= year_start_date)
		)
		.limit(1)
		.run()
	)

	if not budget_exists:
		return

	if params.get("company"):
		frappe.flags.exception_approver_role = frappe.get_cached_value(
			"Company", params.get("company"), "exception_budget_approver_role"
		)

	if not params.account:
		params.account = params.get("expense_account")

	if not params.get("expense_account") and params.get("account"):
		params.expense_account = params.account

	if not (params.get("account") and params.get("cost_center")) and params.item_code:
		params.cost_center, params.account = get_item_details(params)

	if not params.account:
		return

	default_dimensions = [
		{
			"fieldname": "project",
			"document_type": "Project",
		},
		{
			"fieldname": "cost_center",
			"document_type": "Cost Center",
		},
	]

	for dimension in default_dimensions + get_accounting_dimensions(as_list=False):
		budget_against = dimension.get("fieldname")

		if (
			params.get(budget_against)
			and params.account
			and (frappe.get_cached_value("Account", params.account, "root_type") == "Expense")
		):
			doctype = dimension.get("document_type")
			params.is_tree = bool(frappe.get_cached_value("DocType", doctype, "is_tree"))
			params.budget_against_field = budget_against
			params.budget_against_doctype = doctype

			b = frappe.qb.DocType("Budget")
			query = (
				frappe.qb.from_(b)
				.select(
					b.name,
					getattr(b, budget_against).as_("budget_against"),
					b.budget_amount,
					b.from_fiscal_year,
					b.to_fiscal_year,
					b.budget_start_date,
					b.budget_end_date,
					Coalesce(b.applicable_on_material_request, 0).as_("for_material_request"),
					Coalesce(b.applicable_on_purchase_order, 0).as_("for_purchase_order"),
					Coalesce(b.applicable_on_booking_actual_expenses, 0).as_("for_actual_expenses"),
					b.action_if_annual_budget_exceeded,
					b.action_if_accumulated_monthly_budget_exceeded,
					b.action_if_annual_budget_exceeded_on_mr,
					b.action_if_accumulated_monthly_budget_exceeded_on_mr,
					b.action_if_annual_budget_exceeded_on_po,
					b.action_if_accumulated_monthly_budget_exceeded_on_po,
				)
				.where(b.company == params.company)
				.where(b.docstatus == 1)
				.where(b.budget_against == doctype)
				.where(b.budget_start_date <= params.posting_date)
				.where(b.budget_end_date >= params.posting_date)
				.where(b.account == params.account)
			)

			if params.is_tree:
				lft, rgt = frappe.get_cached_value(doctype, params.get(budget_against), ["lft", "rgt"])
				dim = frappe.qb.DocType(doctype)
				query = query.where(
					ExistsCriterion(
						frappe.qb.from_(dim)
						.select(dim.name)
						.where((dim.lft <= lft) & (dim.rgt >= rgt) & (dim.name == getattr(b, budget_against)))
					)
				)
			else:
				query = query.where(getattr(b, budget_against) == params.get(budget_against))

			budget_records = query.run(as_dict=True)

			if budget_records:
				validate_budget_records(params, budget_records, expense_amount)


def validate_budget_records(params, budget_records, expense_amount):
	claim_budgets([budget for budget in budget_records if "Stop" in get_actions(params, budget)])
	for budget in budget_records:
		if flt(budget.budget_amount):
			yearly_action, monthly_action = get_actions(params, budget)
			params["for_material_request"] = budget.for_material_request
			params["for_purchase_order"] = budget.for_purchase_order
			params["from_fiscal_year"], params["to_fiscal_year"] = (
				budget.from_fiscal_year,
				budget.to_fiscal_year,
			)
			params["budget_start_date"], params["budget_end_date"] = (
				budget.budget_start_date,
				budget.budget_end_date,
			)

			if yearly_action in ("Stop", "Warn"):
				compare_expense_with_budget(
					params,
					flt(budget.budget_amount),
					_("Annual"),
					yearly_action,
					budget.budget_against,
					expense_amount,
				)

			if monthly_action in ["Stop", "Warn"]:
				budget_amount = get_accumulated_monthly_budget(budget.name, params.posting_date)

				params["month_end_date"] = get_last_day(params.posting_date)

				compare_expense_with_budget(
					params,
					budget_amount,
					_("Accumulated Monthly"),
					monthly_action,
					budget.budget_against,
					expense_amount,
				)


def claim_budgets(budget_rows: list) -> None:
	if not budget_rows:
		return

	# A row lock does not refresh the snapshot that the spend queries read, so compare versions.
	filters = {"name": ("in", {row.name for row in budget_rows})}
	fields = ["name", "commitment_version"]
	snapshot = dict(frappe.db.get_values("Budget", filters, fields, order_by="name"))
	locked = dict(frappe.db.get_values("Budget", filters, fields, order_by="name", for_update=True))
	changed = [name for name, version in snapshot.items() if locked.get(name) != version]
	if changed:
		raise BudgetCheckConflictError(
			_("Another transaction changed the committed amount of Budget {0}. Please try again.").format(
				", ".join(changed)
			)
		)

	frappe.db.bulk_update(
		"Budget",
		{name: {"commitment_version": version + 1} for name, version in locked.items()},
		update_modified=False,
	)


def has_stop_action(budget) -> bool:
	return any(
		budget.get(applicable) and "Stop" in (budget.get(field) for field in action_fields)
		for applicable, action_fields in CATEGORY_ACTION_FIELDS.items()
	)


def compare_expense_with_budget(params, budget_amount, action_for, action, budget_against, amount=0):
	params.actual_expense, params.requested_amount, params.ordered_amount = get_actual_expense(params), 0, 0
	if not amount:
		params.requested_amount, params.ordered_amount = (
			get_requested_amount(params),
			get_ordered_amount(params),
		)

		if params.get("doctype") == "Material Request" and params.for_material_request:
			amount = params.requested_amount + params.ordered_amount

		elif params.get("doctype") == "Purchase Order" and params.for_purchase_order:
			amount = params.ordered_amount

	total_expense = params.actual_expense + amount

	if flt(total_expense - budget_amount, frappe.get_precision("Budget", "budget_amount")) > 0:
		if params.actual_expense > budget_amount:
			diff = params.actual_expense - budget_amount
			_msg = _("{0} Budget for Account {1} against {2} {3} is {4}. It is already exceeded by {5}.")
		else:
			diff = total_expense - budget_amount
			_msg = _("{0} Budget for Account {1} against {2} {3} is {4}. It will be exceeded by {5}.")

		currency = frappe.get_cached_value("Company", params.company, "default_currency")
		msg = _msg.format(
			_(action_for),
			frappe.bold(params.account),
			frappe.unscrub(params.budget_against_field),
			frappe.bold(budget_against),
			frappe.bold(fmt_money(budget_amount, currency=currency)),
			frappe.bold(fmt_money(diff, currency=currency)),
		)

		msg += get_expense_breakup(params, currency, budget_against)

		if frappe.flags.exception_approver_role and frappe.flags.exception_approver_role in frappe.get_roles(
			frappe.session.user
		):
			action = "Warn"

		if action == "Stop":
			frappe.throw(msg, BudgetError, title=_("Budget Exceeded"))
		else:
			frappe.msgprint(msg, indicator="orange", title=_("Budget Exceeded"))


def get_expense_breakup(params, currency, budget_against):
	msg = "<hr> {} - <ul>".format(_("Total Expenses booked through"))

	common_filters = frappe._dict(
		{
			params.budget_against_field: budget_against,
			"account": params.account,
			"company": params.company,
		}
	)

	from_date = frappe.get_cached_value("Fiscal Year", params.from_fiscal_year, "year_start_date")
	to_date = frappe.get_cached_value("Fiscal Year", params.to_fiscal_year, "year_end_date")
	gl_filters = common_filters.copy()
	gl_filters.update(
		{
			"from_date": from_date,
			"to_date": to_date,
			"is_cancelled": 0,
		}
	)

	msg += (
		"<li>"
		+ frappe.utils.get_link_to_report(
			"General Ledger",
			label=_("Actual Expenses"),
			filters=gl_filters,
		)
		+ " - "
		+ frappe.bold(fmt_money(params.actual_expense, currency=currency))
		+ "</li>"
	)
	mr_filters = common_filters.copy()
	mr_filters.update(
		{
			"status": [["!=", "Stopped"]],
			"docstatus": 1,
			"material_request_type": "Purchase",
			"schedule_date": [["between", [from_date, to_date]]],
			"per_ordered": [["<", 100]],
		}
	)

	msg += (
		"<li>"
		+ frappe.utils.get_link_to_report(
			"Material Request",
			label=_("Material Requests"),
			report_type="Report Builder",
			doctype="Material Request",
			filters=mr_filters,
		)
		+ " - "
		+ frappe.bold(fmt_money(params.requested_amount, currency=currency))
		+ "</li>"
	)

	po_filters = common_filters.copy()
	po_filters.update(
		{
			"status": [["!=", "Closed"]],
			"docstatus": 1,
			"transaction_date": [["between", [from_date, to_date]]],
			"per_billed": [["<", 100]],
		}
	)

	msg += (
		"<li>"
		+ frappe.utils.get_link_to_report(
			"Purchase Order",
			label=_("Unbilled Orders"),
			report_type="Report Builder",
			doctype="Purchase Order",
			filters=po_filters,
		)
		+ " - "
		+ frappe.bold(fmt_money(params.ordered_amount, currency=currency))
		+ "</li></ul>"
	)

	return msg


def get_actions(params, budget):
	yearly_action = budget.action_if_annual_budget_exceeded
	monthly_action = budget.action_if_accumulated_monthly_budget_exceeded

	if params.get("doctype") == "Material Request" and budget.for_material_request:
		yearly_action = budget.action_if_annual_budget_exceeded_on_mr
		monthly_action = budget.action_if_accumulated_monthly_budget_exceeded_on_mr

	elif params.get("doctype") == "Purchase Order" and budget.for_purchase_order:
		yearly_action = budget.action_if_annual_budget_exceeded_on_po
		monthly_action = budget.action_if_accumulated_monthly_budget_exceeded_on_po

	return yearly_action, monthly_action


def get_requested_amount(params):
	child = frappe.qb.DocType("Material Request Item")
	parent = frappe.qb.DocType("Material Request")

	data = (
		frappe.qb.from_(child)
		.join(parent)
		.on(parent.name == child.parent)
		.select(
			# rate inside the aggregate: Sum(qty * rate) is the correct requested amount and is PG-valid
			Coalesce(
				Sum((child.stock_qty - child.ordered_qty) * child.rate / child.conversion_factor), 0
			).as_("amount")
		)
		.where(
			(parent.docstatus == 1)
			& (child.stock_qty > child.ordered_qty)
			& Criterion.all(get_other_condition(params, child, parent, "Material Request"))
			& (parent.material_request_type == "Purchase")
			& (parent.status != "Stopped")
		)
		.run(as_list=1)
	)

	return data[0][0] if data else 0


def get_ordered_amount(params):
	child = frappe.qb.DocType("Purchase Order Item")
	parent = frappe.qb.DocType("Purchase Order")

	data = (
		frappe.qb.from_(child)
		.join(parent)
		.on(parent.name == child.parent)
		.select(Coalesce(Sum(get_unbilled_order_amount(child, parent)), 0).as_("amount"))
		.where(
			(parent.docstatus == 1)
			& (child.amount > child.billed_amt)
			& (child.closed == 0)
			& (parent.status != "Closed")
			& Criterion.all(get_other_condition(params, child, parent, "Purchase Order"))
		)
		.run(as_list=1)
	)

	return data[0][0] if data else 0


def get_unbilled_order_amount(item, order):
	"""Unbilled share of a Purchase Order row's net amount in company currency, as the invoice books
	the expense after the order's additional discount. A row without amount, which a return can leave
	billed below zero, keeps its unbilled amount at the order's exchange rate."""
	unbilled = item.amount - Coalesce(item.billed_amt, 0)
	return (
		Case()
		.when(item.amount == 0, unbilled * Coalesce(order.conversion_rate, 1))
		.else_(unbilled * Coalesce(item.base_net_amount, 0) / item.amount)
	)


def get_other_condition(params, child, parent, for_doc):
	conditions = [child.expense_account == params.expense_account]
	budget_against_field = params.get("budget_against_field")

	if budget_against_field and params.get(budget_against_field):
		conditions.append(child[budget_against_field] == params.get(budget_against_field))

	date_field = "schedule_date" if for_doc == "Material Request" else "transaction_date"

	start_date = frappe.get_cached_value("Fiscal Year", params.from_fiscal_year, "year_start_date")
	end_date = frappe.get_cached_value("Fiscal Year", params.to_fiscal_year, "year_end_date")

	conditions.append(parent[date_field][str(start_date) : str(end_date)])

	return conditions


def get_actual_expense(params):
	if not params.budget_against_doctype:
		params.budget_against_doctype = frappe.unscrub(params.budget_against_field)

	budget_against_field = params.get("budget_against_field")

	gle = frappe.qb.DocType("GL Entry")

	conditions = [
		gle.is_cancelled == 0,
		gle.account == params.get("account"),
		gle.posting_date[str(params.budget_start_date) : str(params.budget_end_date)],
		gle.company == params.get("company"),
		gle.docstatus == 1,
	]

	if params.get("month_end_date"):
		conditions.append(gle.posting_date <= params.get("month_end_date"))

	if params.is_tree:
		lft_rgt = frappe.db.get_value(
			params.budget_against_doctype, params.get(budget_against_field), ["lft", "rgt"], as_dict=1
		)
		params.update(lft_rgt)

		tree = frappe.qb.DocType(params.budget_against_doctype)
		conditions.append(
			ExistsCriterion(
				frappe.qb.from_(tree)
				.select(tree.name)
				.where(
					(tree.lft >= params.get("lft"))
					& (tree.rgt <= params.get("rgt"))
					& (tree.name == gle[budget_against_field])
				)
			)
		)
	else:
		conditions.append(gle[budget_against_field] == params.get(budget_against_field))

	amount = flt(
		frappe.qb.from_(gle)
		.select(Sum(gle.debit) - Sum(gle.credit))
		.where(Criterion.all(conditions))
		.run()[0][0]
	)

	return amount


def get_accumulated_monthly_budget(budget_name, posting_date):
	posting_date = getdate(posting_date)

	bd = frappe.qb.DocType("Budget Distribution")
	b = frappe.qb.DocType("Budget")

	result = (
		frappe.qb.from_(bd)
		.join(b)
		.on(bd.parent == b.name)
		.select(Sum(bd.amount).as_("accumulated_amount"))
		.where(b.name == budget_name)
		.where(bd.start_date <= posting_date)
		.run(as_dict=True)
	)

	return flt(result[0]["accumulated_amount"]) if result else 0.0


def get_item_details(params):
	cost_center, expense_account = None, None

	if not params.get("company"):
		return cost_center, expense_account

	if params.item_code:
		item_defaults = frappe.db.get_value(
			"Item Default",
			{"parent": params.item_code, "company": params.get("company")},
			["buying_cost_center", "expense_account"],
		)
		if item_defaults:
			cost_center, expense_account = item_defaults

	if not (cost_center and expense_account):
		for doctype in ["Item Group", "Company"]:
			data = get_expense_cost_center(doctype, params)

			if not cost_center and data:
				cost_center = data[0]

			if not expense_account and data:
				expense_account = data[1]

			if cost_center and expense_account:
				return cost_center, expense_account

	return cost_center, expense_account


def get_expense_cost_center(doctype, params):
	if doctype == "Item Group":
		return frappe.db.get_value(
			"Item Default",
			{"parent": params.get(frappe.scrub(doctype)), "company": params.get("company")},
			["buying_cost_center", "expense_account"],
		)
	else:
		company = params.get("company")
		cost_center = frappe.db.get_value("Company", company, "cost_center")
		return cost_center, get_default_account(company, COST_OF_GOODS_SOLD)


def get_fiscal_year_date_range(from_fiscal_year, to_fiscal_year):
	from_year = frappe.get_cached_value(
		"Fiscal Year", from_fiscal_year, ["year_start_date", "year_end_date"], as_dict=True
	)
	to_year = frappe.get_cached_value(
		"Fiscal Year", to_fiscal_year, ["year_start_date", "year_end_date"], as_dict=True
	)
	return from_year.year_start_date, to_year.year_end_date


@frappe.whitelist(methods=["POST"])
def revise_budget(budget_name: str):
	old_budget = frappe.get_doc("Budget", budget_name)

	if old_budget.docstatus == 1:
		old_budget.cancel()

	new_budget = frappe.copy_doc(old_budget)
	new_budget.docstatus = 0
	new_budget.revision_of = old_budget.name
	new_budget.insert()

	return new_budget.name
