# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import Criterion
from frappe.query_builder.functions import Coalesce, Sum
from frappe.utils import add_months, flt, fmt_money, get_last_day, getdate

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

		from erpnext.accounts.doctype.budget_account.budget_account import BudgetAccount

		accounts: DF.Table[BudgetAccount]
		action_if_accumulated_monthly_budget_exceeded: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_accumulated_monthly_budget_exceeded_on_mr: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_accumulated_monthly_budget_exceeded_on_po: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_annual_budget_exceeded: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_annual_budget_exceeded_on_mr: DF.Literal["", "Stop", "Warn", "Ignore"]
		action_if_annual_budget_exceeded_on_po: DF.Literal["", "Stop", "Warn", "Ignore"]
		amended_from: DF.Link | None
		applicable_on_booking_actual_expenses: DF.Check
		applicable_on_material_request: DF.Check
		applicable_on_purchase_order: DF.Check
		budget_against: DF.Literal["", "Cost Center", "Project"]
<<<<<<< HEAD
=======
		budget_amount: DF.Currency
		budget_distribution: DF.Table[BudgetDistribution]
		budget_distribution_total: DF.Currency
		budget_end_date: DF.Date | None
		budget_start_date: DF.Date | None
		commitment_version: DF.Int
>>>>>>> 9cac7f2 (fix(accounts): lock matched Stop budgets during the budget check)
		company: DF.Link
		cost_center: DF.Link | None
		fiscal_year: DF.Link
		monthly_distribution: DF.Link | None
		naming_series: DF.Literal["BUDGET-.YYYY.-"]
		project: DF.Link | None
	# end: auto-generated types

	def validate(self):
		if not self.get(frappe.scrub(self.budget_against)):
			frappe.throw(_("{0} is mandatory").format(self.budget_against))
		self.validate_duplicate()
		self.validate_accounts()
		self.set_null_value()
		self.validate_applicable_for()

	def validate_duplicate(self):
		budget_against_field = frappe.scrub(self.budget_against)
		budget_against = self.get(budget_against_field)

		accounts = [d.account for d in self.accounts] or []
		existing_budget = frappe.db.sql(
			"""
			select
				b.name, ba.account from `tabBudget` b, `tabBudget Account` ba
			where
				ba.parent = b.name and b.docstatus < 2 and b.company = {} and {}={} and
				b.fiscal_year={} and b.name != {} and ba.account in ({}) """.format(
				"%s", budget_against_field, "%s", "%s", "%s", ",".join(["%s"] * len(accounts))
			),
			(self.company, budget_against, self.fiscal_year, self.name, *tuple(accounts)),
			as_dict=1,
		)

		for d in existing_budget:
			frappe.throw(
				_(
					"Another Budget record '{0}' already exists against {1} '{2}' and account '{3}' for fiscal year {4}"
				).format(d.name, self.budget_against, budget_against, d.account, self.fiscal_year),
				DuplicateBudgetError,
			)

	def validate_accounts(self):
		account_list = []
		for d in self.get("accounts"):
			if d.account:
				account_details = frappe.get_cached_value(
					"Account", d.account, ["is_group", "company", "report_type"], as_dict=1
				)

				if account_details.is_group:
					frappe.throw(_("Budget cannot be assigned against Group Account {0}").format(d.account))
				elif account_details.company != self.company:
					frappe.throw(
						_("Account {0} does not belong to company {1}").format(d.account, self.company)
					)
				elif account_details.report_type != "Profit and Loss":
					frappe.throw(
						_(
							"Budget cannot be assigned against {0}, as its Root Type is not of Income or Expense"
						).format(d.account)
					)

				if d.account in account_list:
					frappe.throw(_("Account {0} has been entered multiple times").format(d.account))
				else:
					account_list.append(d.account)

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


<<<<<<< HEAD
def validate_expense_against_budget(args, expense_amount=0):
	args = frappe._dict(args)
	if not frappe.get_all("Budget", limit=1):
=======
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
>>>>>>> 9cac7f2 (fix(accounts): lock matched Stop budgets during the budget check)
		return

	if not args.fiscal_year:
		args.fiscal_year = get_fiscal_year(args.get("posting_date"), company=args.get("company"))[0]

	if args.get("company"):
		frappe.flags.exception_approver_role = frappe.get_cached_value(
			"Company", args.get("company"), "exception_budget_approver_role"
		)

	if not frappe.get_cached_value("Budget", {"fiscal_year": args.fiscal_year, "company": args.company}):  # nosec
		return

	if not args.account:
		args.account = args.get("expense_account")

	if not (args.get("account") and args.get("cost_center")) and args.item_code:
		args.cost_center, args.account = get_item_details(args)

	if not args.account:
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
			args.get(budget_against)
			and args.account
			and (frappe.get_cached_value("Account", args.account, "root_type") == "Expense")
		):
			doctype = dimension.get("document_type")

			if frappe.get_cached_value("DocType", doctype, "is_tree"):
				lft, rgt = frappe.get_cached_value(doctype, args.get(budget_against), ["lft", "rgt"])
				condition = f"""and exists(select name from `tab{doctype}`
					where lft<={lft} and rgt>={rgt} and name=b.{budget_against})"""  # nosec
				args.is_tree = True
			else:
				condition = f"and b.{budget_against}={frappe.db.escape(args.get(budget_against))}"
				args.is_tree = False

			args.budget_against_field = budget_against
			args.budget_against_doctype = doctype

			budget_records = frappe.db.sql(
				f"""
				select
					b.{budget_against} as budget_against, ba.budget_amount, b.monthly_distribution,
					ifnull(b.applicable_on_material_request, 0) as for_material_request,
					ifnull(applicable_on_purchase_order, 0) as for_purchase_order,
					ifnull(applicable_on_booking_actual_expenses,0) as for_actual_expenses,
					b.action_if_annual_budget_exceeded, b.action_if_accumulated_monthly_budget_exceeded,
					b.action_if_annual_budget_exceeded_on_mr, b.action_if_accumulated_monthly_budget_exceeded_on_mr,
					b.action_if_annual_budget_exceeded_on_po, b.action_if_accumulated_monthly_budget_exceeded_on_po
				from
					`tabBudget` b, `tabBudget Account` ba
				where
					b.name=ba.parent and b.fiscal_year=%s
					and ba.account=%s and b.docstatus=1
					{condition}
			""",
				(args.fiscal_year, args.account),
				as_dict=True,
			)  # nosec

			if budget_records:
				validate_budget_records(args, budget_records, expense_amount)


<<<<<<< HEAD
def validate_budget_records(args, budget_records, expense_amount):
=======
def validate_budget_records(params, budget_records, expense_amount):
	claim_budgets([budget for budget in budget_records if "Stop" in get_actions(params, budget)])
>>>>>>> 9cac7f2 (fix(accounts): lock matched Stop budgets during the budget check)
	for budget in budget_records:
		if flt(budget.budget_amount):
			yearly_action, monthly_action = get_actions(args, budget)
			args["for_material_request"] = budget.for_material_request
			args["for_purchase_order"] = budget.for_purchase_order

			if yearly_action in ("Stop", "Warn"):
				compare_expense_with_budget(
					args,
					flt(budget.budget_amount),
					_("Annual"),
					yearly_action,
					budget.budget_against,
					expense_amount,
				)

			if monthly_action in ["Stop", "Warn"]:
				budget_amount = get_accumulated_monthly_budget(
					budget.monthly_distribution, args.posting_date, args.fiscal_year, budget.budget_amount
				)

				args["month_end_date"] = get_last_day(args.posting_date)

				compare_expense_with_budget(
					args,
					budget_amount,
					_("Accumulated Monthly"),
					monthly_action,
					budget.budget_against,
					expense_amount,
				)


<<<<<<< HEAD
def compare_expense_with_budget(args, budget_amount, action_for, action, budget_against, amount=0):
	args.actual_expense, args.requested_amount, args.ordered_amount = get_actual_expense(args), 0, 0
=======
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
>>>>>>> 9cac7f2 (fix(accounts): lock matched Stop budgets during the budget check)
	if not amount:
		args.requested_amount, args.ordered_amount = get_requested_amount(args), get_ordered_amount(args)

		if args.get("doctype") == "Material Request" and args.for_material_request:
			amount = args.requested_amount + args.ordered_amount

		elif args.get("doctype") == "Purchase Order" and args.for_purchase_order:
			amount = args.ordered_amount

	total_expense = args.actual_expense + amount

	if flt(total_expense - budget_amount, frappe.get_precision("Budget Account", "budget_amount")) > 0:
		if args.actual_expense > budget_amount:
			error_tense = _("is already")
			diff = args.actual_expense - budget_amount
		else:
			error_tense = _("will be")
			diff = total_expense - budget_amount

		currency = frappe.get_cached_value("Company", args.company, "default_currency")

		msg = _("{0} Budget for Account {1} against {2} {3} is {4}. It {5} exceed by {6}").format(
			_(action_for),
			frappe.bold(args.account),
			frappe.unscrub(args.budget_against_field),
			frappe.bold(budget_against),
			frappe.bold(fmt_money(budget_amount, currency=currency)),
			error_tense,
			frappe.bold(fmt_money(diff, currency=currency)),
		)

		msg += get_expense_breakup(args, currency, budget_against)

		if frappe.flags.exception_approver_role and frappe.flags.exception_approver_role in frappe.get_roles(
			frappe.session.user
		):
			action = "Warn"

		if action == "Stop":
			frappe.throw(msg, BudgetError, title=_("Budget Exceeded"))
		else:
			frappe.msgprint(msg, indicator="orange", title=_("Budget Exceeded"))


def get_expense_breakup(args, currency, budget_against):
	msg = "<hr>Total Expenses booked through - <ul>"

	common_filters = frappe._dict(
		{
			args.budget_against_field: budget_against,
			"account": args.account,
			"company": args.company,
		}
	)

	msg += (
		"<li>"
		+ frappe.utils.get_link_to_report(
			"General Ledger",
			label="Actual Expenses",
			filters=common_filters.copy().update(
				{
					"from_date": frappe.get_cached_value("Fiscal Year", args.fiscal_year, "year_start_date"),
					"to_date": frappe.get_cached_value("Fiscal Year", args.fiscal_year, "year_end_date"),
					"is_cancelled": 0,
				}
			),
		)
		+ " - "
		+ frappe.bold(fmt_money(args.actual_expense, currency=currency))
		+ "</li>"
	)

	msg += (
		"<li>"
		+ frappe.utils.get_link_to_report(
			"Material Request",
			label="Material Requests",
			report_type="Report Builder",
			doctype="Material Request",
			filters=common_filters.copy().update(
				{
					"status": [["!=", "Stopped"]],
					"docstatus": 1,
					"material_request_type": "Purchase",
					"schedule_date": [["fiscal year", "2023-2024"]],
					"per_ordered": [["<", 100]],
				}
			),
		)
		+ " - "
		+ frappe.bold(fmt_money(args.requested_amount, currency=currency))
		+ "</li>"
	)

	msg += (
		"<li>"
		+ frappe.utils.get_link_to_report(
			"Purchase Order",
			label="Unbilled Orders",
			report_type="Report Builder",
			doctype="Purchase Order",
			filters=common_filters.copy().update(
				{
					"status": [["!=", "Closed"]],
					"docstatus": 1,
					"transaction_date": [["fiscal year", "2023-2024"]],
					"per_billed": [["<", 100]],
				}
			),
		)
		+ " - "
		+ frappe.bold(fmt_money(args.ordered_amount, currency=currency))
		+ "</li></ul>"
	)

	return msg


def get_actions(args, budget):
	yearly_action = budget.action_if_annual_budget_exceeded
	monthly_action = budget.action_if_accumulated_monthly_budget_exceeded

	if args.get("doctype") == "Material Request" and budget.for_material_request:
		yearly_action = budget.action_if_annual_budget_exceeded_on_mr
		monthly_action = budget.action_if_accumulated_monthly_budget_exceeded_on_mr

	elif args.get("doctype") == "Purchase Order" and budget.for_purchase_order:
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

	conditions = [
		parent.docstatus == 1,
		child.amount > child.billed_amt,
		parent.status != "Closed",
		child.expense_account == params.expense_account,
	]

	budget_against_field = params.get("budget_against_field")
	if budget_against_field and params.get(budget_against_field):
		conditions.append(child[budget_against_field] == params.get(budget_against_field))

	if params.get("fiscal_year"):
		start_date, end_date = frappe.get_cached_value(
			"Fiscal Year", params.get("fiscal_year"), ["year_start_date", "year_end_date"]
		)
		conditions.append(parent.transaction_date[str(start_date) : str(end_date)])

	data = (
		frappe.qb.from_(child)
		.join(parent)
		.on(parent.name == child.parent)
		.select(
			Coalesce(Sum((child.amount - child.billed_amt) * Coalesce(parent.conversion_rate, 1)), 0).as_(
				"amount"
			)
		)
		.where(Criterion.all(conditions))
		.run(as_list=1)
	)

	return data[0][0] if data else 0


def get_other_condition(params, child, parent, for_doc):
	conditions = [child.expense_account == params.expense_account]
	budget_against_field = params.get("budget_against_field")

	if budget_against_field and params.get(budget_against_field):
		conditions.append(child[budget_against_field] == params.get(budget_against_field))

	date_field = "schedule_date" if for_doc == "Material Request" else "transaction_date"

	if params.get("fiscal_year"):
		start_date, end_date = frappe.get_cached_value(
			"Fiscal Year", params.fiscal_year, ["year_start_date", "year_end_date"]
		)
		conditions.append(parent[date_field][str(start_date) : str(end_date)])

	return conditions


def get_actual_expense(args):
	if not args.budget_against_doctype:
		args.budget_against_doctype = frappe.unscrub(args.budget_against_field)

	budget_against_field = args.get("budget_against_field")
	condition1 = " and gle.posting_date <= %(month_end_date)s" if args.get("month_end_date") else ""

	if args.is_tree:
		lft_rgt = frappe.db.get_value(
			args.budget_against_doctype, args.get(budget_against_field), ["lft", "rgt"], as_dict=1
		)

		args.update(lft_rgt)

		condition2 = f"""and exists(select name from `tab{args.budget_against_doctype}`
			where lft>=%(lft)s and rgt<=%(rgt)s
			and name=gle.{budget_against_field})"""
	else:
		condition2 = f"""and exists(select name from `tab{args.budget_against_doctype}`
		where name=gle.{budget_against_field} and
		gle.{budget_against_field} = %({budget_against_field})s)"""

	amount = flt(
		frappe.db.sql(
			f"""
		select sum(gle.debit) - sum(gle.credit)
		from `tabGL Entry` gle
		where
			is_cancelled = 0
			and gle.account=%(account)s
			{condition1}
			and gle.fiscal_year=%(fiscal_year)s
			and gle.company=%(company)s
			and gle.docstatus=1
			{condition2}
	""",
			(args),
		)[0][0]
	)  # nosec

	return amount


def get_accumulated_monthly_budget(monthly_distribution, posting_date, fiscal_year, annual_budget):
	distribution = {}
	if monthly_distribution:
		mdp = frappe.qb.DocType("Monthly Distribution Percentage")
		md = frappe.qb.DocType("Monthly Distribution")

		res = (
			frappe.qb.from_(mdp)
			.join(md)
			.on(mdp.parent == md.name)
			.select(mdp.month, mdp.percentage_allocation)
			.where(md.fiscal_year == fiscal_year)
			.where(md.name == monthly_distribution)
			.run(as_dict=True)
		)

		for d in res:
			distribution.setdefault(d.month, d.percentage_allocation)

	dt = frappe.get_cached_value("Fiscal Year", fiscal_year, "year_start_date")
	accumulated_percentage = 0.0

	while dt <= getdate(posting_date):
		if monthly_distribution:
			accumulated_percentage += distribution.get(getdate(dt).strftime("%B"), 0)
		else:
			accumulated_percentage += 100.0 / 12

		dt = add_months(dt, 1)

	return annual_budget * accumulated_percentage / 100


def get_item_details(args):
	cost_center, expense_account = None, None

	if not args.get("company"):
		return cost_center, expense_account

	if args.item_code:
		item_defaults = frappe.db.get_value(
			"Item Default",
			{"parent": args.item_code, "company": args.get("company")},
			["buying_cost_center", "expense_account"],
		)
		if item_defaults:
			cost_center, expense_account = item_defaults

	if not (cost_center and expense_account):
		for doctype in ["Item Group", "Company"]:
			data = get_expense_cost_center(doctype, args)

			if not cost_center and data:
				cost_center = data[0]

			if not expense_account and data:
				expense_account = data[1]

			if cost_center and expense_account:
				return cost_center, expense_account

	return cost_center, expense_account


def get_expense_cost_center(doctype, args):
	if doctype == "Item Group":
		return frappe.db.get_value(
			"Item Default",
			{"parent": args.get(frappe.scrub(doctype)), "company": args.get("company")},
			["buying_cost_center", "expense_account"],
		)
	else:
		return frappe.db.get_value(
			doctype, args.get(frappe.scrub(doctype)), ["cost_center", "default_expense_account"]
		)
