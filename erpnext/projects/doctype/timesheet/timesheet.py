# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import Coalesce, Concat, Date, Round
from frappe.utils import add_to_date, cint, cstr, flt, formatdate, get_datetime, getdate
from frappe.utils.deprecations import deprecated

import erpnext
from erpnext import _refuse, require_permission
from erpnext.setup.utils import get_exchange_rate


class OverlapError(frappe.ValidationError):
	pass


class OverWorkLoggedError(frappe.ValidationError):
	pass


class Timesheet(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.projects.doctype.timesheet_detail.timesheet_detail import TimesheetDetail

		amended_from: DF.Link | None
		base_total_billable_amount: DF.Currency
		base_total_billed_amount: DF.Currency
		base_total_costing_amount: DF.Currency
		company: DF.Link | None
		currency: DF.Link | None
		customer: DF.Link | None
		department: DF.Link | None
		employee: DF.Link | None
		employee_name: DF.Data | None
		end_date: DF.Date | None
		exchange_rate: DF.Float
		naming_series: DF.Literal["TS-.YYYY.-"]
		note: DF.TextEditor | None
		parent_project: DF.Link | None
		per_billed: DF.Percent
		sales_invoice: DF.Link | None
		start_date: DF.Date | None
		status: DF.Literal[
			"Draft", "Submitted", "Partially Billed", "Billed", "Payslip", "Completed", "Cancelled"
		]
		time_logs: DF.Table[TimesheetDetail]
		title: DF.Data | None
		total_billable_amount: DF.Currency
		total_billable_hours: DF.Float
		total_billed_amount: DF.Currency
		total_billed_hours: DF.Float
		total_costing_amount: DF.Currency
		total_hours: DF.Float
		user: DF.Link | None
	# end: auto-generated types

	def validate(self):
		self.set_status()
		self.set_user()
		self.set_missing_from_time()
		self.validate_dates()
		self.calculate_hours()
		self.validate_time_logs()
		self.check_task_and_project_access(self.time_logs)
		self.validate_tasks_not_cancelled()
		self.set_dates()
		self.set_exchange_rate()
		self.keep_rates_on_currency_change()
		self.update_cost()
		self.calculate_total_amounts()
		self.calculate_percentage_billed()

	def set_exchange_rate(self):
		"""A company currency Timesheet always has rate 1. A foreign one without a rate gets
		the rate on its start date. A set rate is kept, but 1 only while a rate exists:
		drafts used to get 1 when none was found."""
		company_currency = self.get_company_currency()
		if not self.currency or self.currency == company_currency:
			self.exchange_rate = 1
		elif self.is_currency_changed():
			self.exchange_rate = get_exchange_rate(self.currency, company_currency, self.start_date)
		elif flt(self.exchange_rate) in (0, 1):
			rate = get_exchange_rate(self.currency, company_currency, self.start_date)
			if not rate or not flt(self.exchange_rate):
				self.exchange_rate = rate

	def is_currency_changed(self):
		"""Currency changed but the exchange rate did not, e.g. through the API."""
		before = self.get_doc_before_save()
		return bool(before) and (
			before.currency != self.currency and flt(before.exchange_rate) == flt(self.exchange_rate)
		)

	def validate_exchange_rate(self):
		if not flt(self.exchange_rate):
			frappe.throw(
				_(
					"No exchange rate was found for {0} to {1} on {2}. Please set the Exchange Rate, or create a Currency Exchange record for a rate of 1."
				).format(self.currency, self.get_company_currency(), formatdate(self.start_date)),
				title=_("Exchange Rate Missing"),
			)

	def keep_rates_on_currency_change(self):
		"""When the currency changes, a rate that was left untouched keeps its worth in
		company currency. The form sends its rates with their new base rates, so they are kept."""
		previous = self.get_doc_before_save()
		if not previous or not previous.currency or previous.currency == self.currency:
			return

		previous_logs = {row.name: row for row in previous.time_logs}
		to_convert = []
		for time_log in self.time_logs:
			previous_log = previous_logs.get(time_log.name)
			if not previous_log:
				continue

			for fieldname in ("billing_rate", "costing_rate"):
				untouched = all(
					flt(time_log.get(field)) == flt(previous_log.get(field))
					for field in (fieldname, f"base_{fieldname}")
				)
				if untouched and flt(previous_log.get(fieldname)):
					to_convert.append((time_log, fieldname, flt(previous_log.get(fieldname))))

		if not to_convert:
			return

		self.validate_exchange_rate()
		conversion = (flt(previous.exchange_rate) or 1.0) / flt(self.exchange_rate)
		for time_log, fieldname, rate in to_convert:
			time_log.set(fieldname, rate * conversion)

	def get_company_currency(self):
		if self.company:
			return erpnext.get_company_currency(self.company)
		return erpnext.get_default_currency() or frappe.defaults.get_global_default("currency")

	def validate_tasks_not_cancelled(self):
		tasks = [log.task for log in self.time_logs if log.task]
		if not tasks:
			return

		cancelled_tasks = frappe.get_all(
			"Task", filters={"name": ["in", tasks], "status": "Cancelled"}, pluck="name"
		)
		if cancelled_tasks:
			frappe.throw(_("Cannot log time against cancelled Tasks: {0}").format(", ".join(cancelled_tasks)))

	def on_discard(self):
		self.db_set("status", "Cancelled")

	def before_update_after_submit(self):
		self.check_task_and_project_access(self.get_time_logs_that_change_totals())

	def on_update_after_submit(self):
		self.validate_mandatory_fields()
		self.update_task_and_project()
		self.validate_time_logs()

	def calculate_hours(self):
		for row in self.time_logs:
			if row.to_time and row.from_time:
				row.calculate_hours()
				row.update_billing_hours()
				row.validate_billing_hours()

	def calculate_total_amounts(self):
		self.total_hours = 0.0
		self.total_billable_hours = 0.0
		self.total_billed_hours = 0.0
		self.total_billable_amount = self.base_total_billable_amount = 0.0
		self.total_costing_amount = self.base_total_costing_amount = 0.0
		self.total_billed_amount = self.base_total_billed_amount = 0.0

		for d in self.get("time_logs"):
			d.update_billing_hours()
			self.update_time_rates(d)

			self.total_hours += flt(d.hours)
			self.total_costing_amount += flt(d.costing_amount)
			self.base_total_costing_amount += flt(d.base_costing_amount)
			if d.is_billable:
				self.total_billable_hours += flt(d.billing_hours)
				self.total_billable_amount += flt(d.billing_amount)
				self.base_total_billable_amount += flt(d.base_billing_amount)
				self.total_billed_amount += flt(d.billing_amount) if d.sales_invoice else 0.0
				self.base_total_billed_amount += flt(d.base_billing_amount) if d.sales_invoice else 0.0
				self.total_billed_hours += flt(d.billing_hours) if d.sales_invoice else 0.0

	def calculate_percentage_billed(self):
		self.per_billed = 0
		if self.total_billed_amount > 0 and self.total_billable_amount > 0:
			self.per_billed = (self.total_billed_amount * 100) / self.total_billable_amount
		elif self.total_billed_hours > 0 and self.total_billable_hours > 0:
			self.per_billed = (self.total_billed_hours * 100) / self.total_billable_hours

	@deprecated
	def update_billing_hours(self, args: "TimesheetDetail"):
		args.update_billing_hours()

	def set_status(self):
		self.status = {"0": "Draft", "1": "Submitted", "2": "Cancelled"}[str(self.docstatus or 0)]

		if flt(self.per_billed, self.precision("per_billed")) >= 100.0:
			self.status = "Billed"

		if 0.0 < flt(self.per_billed, self.precision("per_billed")) < 100.0:
			self.status = "Partially Billed"

		if self.sales_invoice:
			self.status = "Completed"

	def set_user(self):
		self.user = frappe.db.get_value("Employee", self.employee, "user_id") if self.employee else self.owner

	def set_dates(self):
		if self.docstatus < 2 and self.time_logs:
			start_date = min(getdate(d.from_time) for d in self.time_logs)
			end_date = max(getdate(d.to_time) for d in self.time_logs)

			if start_date and end_date:
				self.start_date = getdate(start_date)
				self.end_date = getdate(end_date)

	def before_cancel(self):
		self.set_status()
		# cancel does not run validate, but still saves the rows it is sent
		if self.get_time_logs_that_change_totals():
			frappe.throw(
				_("Time logs cannot be changed when a Timesheet is cancelled."),
				title=_("Cannot Cancel Timesheet"),
			)
		self.check_task_and_project_access(self.time_logs)

	def on_cancel(self):
		self.update_task_and_project()

	def before_submit(self):
		self.validate_exchange_rate()

	def on_submit(self):
		self.validate_mandatory_fields(require_from_time=True)
		self.update_task_and_project()

	def validate_mandatory_fields(self, require_from_time=False):
		for data in self.time_logs:
			# From Time is set from To Time and Hours on save, so a row still without it has no
			# Hours. Rows submitted before From Time was required may lack it, so later saves accept either.
			if not data.from_time and (require_from_time or not data.to_time):
				frappe.throw(_("Row {0}: From Time and To Time is mandatory.").format(data.idx))

			if not data.activity_type and self.employee:
				frappe.throw(_("Row {0}: Activity Type is mandatory.").format(data.idx))

			if flt(data.hours) == 0.0:
				frappe.throw(_("Row {0}: Hours value must be greater than zero.").format(data.idx))

	def update_task_and_project(self):
		tasks, projects = [], []

		for data in self.time_logs:
			if data.task and data.task not in tasks:
				task = frappe.get_doc("Task", data.task)
				task.update_time_and_costing()
				status = get_task_status(task)
				if status == "Completed" and task.status != "Completed" and not task.completed_on:
					# the work ended on the last completed time log, not when this timesheet is submitted
					task.completed_on = min(getdate(get_last_completed_log_time(task.name)), getdate())
				task.status = status
				task.save(ignore_permissions=True)
				tasks.append(data.task)

			if data.project and data.project not in projects:
				projects.append(data.project)

		for project in projects:
			project_doc = frappe.get_doc("Project", project)
			project_doc.update_project()
			project_doc.save(ignore_permissions=True)

	def set_missing_from_time(self):
		# a log with To Time and Hours but no From Time, as the API or Data Import can add, starts
		# Hours before To Time, so its dates and the overlap check use the real start
		for time_log in self.time_logs:
			if not time_log.from_time and time_log.to_time and flt(time_log.hours) > 0:
				time_log.from_time = add_to_date(
					time_log.to_time, hours=-flt(time_log.hours), as_datetime=True
				)

	def validate_dates(self):
		for time_log in self.time_logs:
			time_log.validate_dates()

	def validate_time_logs(self):
		previous = self.get_doc_before_save()
		saved_activity_types = (
			{row.name: row.activity_type for row in previous.time_logs}
			if previous and previous.docstatus == 1
			else {}
		)
		for time_log in self.time_logs:
			time_log.set_to_time()
			self.validate_overlap(time_log)
			time_log.set_project()
			time_log.validate_parent_project(self.parent_project)
			time_log.validate_task_project()
			if time_log.activity_type != saved_activity_types.get(time_log.name):
				time_log.validate_activity_type()

	def get_time_logs_that_change_totals(self):
		"""Saved and new versions of the rows whose values used in totals change, and the removed rows."""
		previous = self.get_doc_before_save()
		saved_rows = {row.name: row for row in previous.time_logs} if previous else {}
		changed = []
		for row in self.time_logs:
			saved_row = saved_rows.pop(row.name, None)
			if get_values_used_in_totals(row) != get_values_used_in_totals(saved_row):
				changed.extend(log for log in (row, saved_row) if log)
		return changed + list(saved_rows.values())

	def check_task_and_project_access(self, time_logs):
		"""update_task_and_project saves the Task and Project of these rows ignoring permissions,
		so the user must be allowed to pick them."""
		if self.flags.ignore_permissions:
			return

		tasks = {log.task for log in time_logs if log.task}
		projects = {log.project for log in time_logs if log.project}
		# saving a task also recalculates the project it is in now
		if tasks:
			projects.update(
				project
				for project in frappe.get_all("Task", filters={"name": ["in", list(tasks)]}, pluck="project")
				if project
			)

		for task in tasks:
			require_permission("Task", task, "select")
		for project in projects:
			require_permission("Project", project, "select")

	def validate_overlap(self, data):
		settings = frappe.get_single("Projects Settings")
		self.validate_overlap_for("user", data, self.user, settings.ignore_user_time_overlap)
		self.validate_overlap_for("employee", data, self.employee, settings.ignore_employee_time_overlap)

	@deprecated
	def set_project(self, data: "TimesheetDetail"):
		data.set_project()

	@deprecated
	def validate_project(self, data: "TimesheetDetail"):
		data.validate_parent_project(self.parent_project)

	def validate_overlap_for(self, fieldname, args, value, ignore_validation=False):
		if not value or ignore_validation:
			return

		existing = self.get_overlap_for(fieldname, args, value)
		if existing:
			frappe.throw(
				_("Row {0}: From Time and To Time of {1} is overlapping with {2}").format(
					args.idx, self.name, existing.name
				),
				OverlapError,
			)

	def get_overlap_for(self, fieldname, args, value):
		timesheet = frappe.qb.DocType("Timesheet")
		timelog = frappe.qb.DocType("Timesheet Detail")

		from_time = get_datetime(args.from_time)
		to_time = get_datetime(args.to_time)

		existing = (
			frappe.qb.from_(timesheet)
			.join(timelog)
			.on(timelog.parent == timesheet.name)
			.select(
				timesheet.name.as_("name"), timelog.from_time.as_("from_time"), timelog.to_time.as_("to_time")
			)
			.where(
				(timelog.name != (args.name or "No Name"))
				& (timesheet.name != (args.parent or "No Name"))
				& (timesheet.docstatus < 2)
				& (timesheet[fieldname] == value)
				& (
					((from_time > timelog.from_time) & (from_time < timelog.to_time))
					| ((to_time > timelog.from_time) & (to_time < timelog.to_time))
					| ((from_time <= timelog.from_time) & (to_time >= timelog.to_time))
				)
			)
		).run(as_dict=True)

		if self.check_internal_overlap(fieldname, args):
			return self

		return existing[0] if existing else None

	def check_internal_overlap(self, fieldname, args):
		for time_log in self.time_logs:
			if not (time_log.from_time and time_log.to_time and args.from_time and args.to_time):
				continue

			from_time = get_datetime(time_log.from_time)
			to_time = get_datetime(time_log.to_time)
			args_from_time = get_datetime(args.from_time)
			args_to_time = get_datetime(args.to_time)

			if (
				(args.get(fieldname) == time_log.get(fieldname))
				and (args.idx != time_log.idx)
				and (
					(args_from_time > from_time and args_from_time < to_time)
					or (args_to_time > from_time and args_to_time < to_time)
					or (args_from_time <= from_time and args_to_time >= to_time)
				)
			):
				return True
		return False

	def update_cost(self):
		employee_changed = self.employee and not self.is_new() and self.has_value_changed("employee")
		for time_log in self.time_logs:
			if employee_changed and time_log.activity_type:
				self.clear_unchanged_rates(time_log)
			time_log.update_cost(self.employee, self.currency, self.exchange_rate, self.start_date)

	def clear_unchanged_rates(self, time_log):
		"""Rates kept from the previous employee are fetched again for the new one."""
		previous = time_log.get_doc_before_save()
		if not previous:
			return

		for field in ("billing_rate", "costing_rate"):
			if flt(previous.get(field)) == flt(time_log.get(field)):
				time_log.set(field, 0)

	def update_time_rates(self, ts_detail):
		if not ts_detail.is_billable:
			ts_detail.billing_rate = 0.0

	def unlink_sales_invoice(self, sales_invoice: str):
		"""Remove link to Sales Invoice from all time logs."""
		for time_log in self.time_logs:
			if time_log.sales_invoice == sales_invoice:
				time_log.sales_invoice = None

		self.calculate_total_amounts()
		self.calculate_percentage_billed()
		self.set_status()


def get_values_used_in_totals(time_log: Document | None) -> tuple | None:
	"""The values of a time log that Task and Project totals use, unrounded so that any change counts."""
	if not time_log:
		return None

	return (
		time_log.task or None,
		time_log.project or None,
		get_datetime(time_log.from_time) if time_log.from_time else None,
		get_datetime(time_log.to_time) if time_log.to_time else None,
		*(
			flt(time_log.get(fieldname))
			for fieldname in (
				"hours",
				"costing_amount",
				"billing_amount",
				"base_costing_amount",
				"base_billing_amount",
			)
		),
		cint(time_log.completed),
	)


def get_task_status(task: Document) -> str:
	"""Status from the task's submitted time logs; a Completed or Cancelled task is never reopened."""
	if task.status in ("Completed", "Cancelled"):
		return task.status

	completed = frappe.get_all(
		"Timesheet Detail",
		filters={"task": task.name, "docstatus": 1, "parenttype": "Timesheet"},
		pluck="completed",
	)
	if not completed:
		return "Open"
	return "Completed" if any(completed) else "Working"


def get_last_completed_log_time(task: str):
	return frappe.db.get_value(
		"Timesheet Detail",
		{"task": task, "docstatus": 1, "parenttype": "Timesheet", "completed": 1},
		[{"MAX": "to_time"}],
	)


@frappe.whitelist()
def get_projectwise_timesheet_data(
	project: str | None = None,
	parent: str | None = None,
	from_time: str | None = None,
	to_time: str | None = None,
	customer: str | None = None,
):
	tsd = frappe.qb.DocType("Timesheet Detail")
	ts = frappe.qb.DocType("Timesheet")

	allowed_timesheets = frappe.get_list("Timesheet", pluck="name")
	allowed_projects = frappe.get_list("Project", pluck="name")

	if not allowed_timesheets:
		return []

	query = (
		frappe.qb.from_(tsd)
		.inner_join(ts)
		.on(ts.name == tsd.parent)
		.select(
			tsd.name.as_("name"),
			tsd.parent.as_("time_sheet"),
			tsd.from_time.as_("from_time"),
			tsd.to_time.as_("to_time"),
			tsd.billing_hours.as_("billing_hours"),
			tsd.billing_amount.as_("billing_amount"),
			tsd.activity_type.as_("activity_type"),
			tsd.description.as_("description"),
			ts.currency.as_("currency"),
			tsd.project_name.as_("project_name"),
		)
		.where(
			(tsd.parenttype == "Timesheet")
			& (tsd.docstatus == 1)
			& (tsd.is_billable == 1)
			& (Coalesce(tsd.sales_invoice, "") == "")
			& (tsd.parent.isin(allowed_timesheets))
		)
	)

	if allowed_projects:
		query = query.where((tsd.project.isin(allowed_projects)) | (Coalesce(tsd.project, "") == ""))
	else:
		query = query.where(Coalesce(tsd.project, "") == "")

	if project:
		query = query.where(tsd.project == project)
	if parent:
		query = query.where(tsd.parent == parent)
	if customer:
		query = query.where((ts.customer == customer) | (Coalesce(ts.customer, "") == ""))
	if from_time and to_time:
		query = query.where(Date(tsd.from_time).between(from_time, to_time))

	# rows without a start time first, where MariaDB sorts NULLs
	return query.orderby(tsd.from_time.isnotnull()).orderby(tsd.from_time).run(as_dict=1)


@frappe.whitelist()
def get_timesheet_detail_rate(timelog: str, currency: str):
	allowed_timesheets = frappe.get_list("Timesheet", pluck="name")

	if not allowed_timesheets:
		return 0.0

	ts = frappe.qb.DocType("Timesheet")
	ts_detail = frappe.qb.DocType("Timesheet Detail")

	timelog_detail = (
		frappe.qb.from_(ts_detail)
		.inner_join(ts)
		.on(ts.name == ts_detail.parent)
		.select(
			ts_detail.billing_amount.as_("billing_amount"),
			ts.currency.as_("currency"),
			ts.name.as_("timesheet"),
		)
		.where((ts_detail.name == timelog) & ts_detail.parent.isin(allowed_timesheets))
		.limit(1)
		.run(as_dict=1)
	)

	if not timelog_detail:
		return 0.0

	timelog_detail = timelog_detail[0]

	if timelog_detail.currency:
		exchange_rate = get_exchange_rate(timelog_detail.currency, currency)

		return timelog_detail.billing_amount * exchange_rate
	return timelog_detail.billing_amount


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_timesheet(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	if not filters:
		filters = {}

	allowed_timesheets = frappe.get_list("Timesheet", pluck="name")

	if not allowed_timesheets:
		return []

	tsd = frappe.qb.DocType("Timesheet Detail")
	ts = frappe.qb.DocType("Timesheet")

	query = (
		frappe.qb.from_(tsd)
		.inner_join(ts)
		.on(tsd.parent == ts.name)
		.select(tsd.parent)
		.distinct()
		.where(
			ts.status.isin(["Submitted", "Payslip"])
			& (tsd.docstatus == 1)
			& (ts.total_billable_amount > 0)
			& tsd.parent.like(f"%{txt}%")
			& tsd.parent.isin(allowed_timesheets)
		)
	)

	if filters.get("project"):
		query = query.where(tsd.project == filters.get("project"))

	return query.orderby(tsd.parent).limit(page_len).offset(start).run()


@frappe.whitelist()
def get_timesheet_data(name: str, project: str | None = None):
	data = None
	if project:
		data = get_projectwise_timesheet_data(project, name)
	else:
		data = frappe.get_list(
			"Timesheet",
			fields=[
				{"SUB": ["total_billable_amount", "total_billed_amount"], "as": "billing_amt"},
				"total_billable_hours as billing_hours",
			],
			filters={"name": name},
		)
	return {
		"billing_hours": data[0].billing_hours if data else None,
		"billing_amount": data[0].billing_amt if data else None,
		"timesheet_detail": data[0].name if data and project and project != "" else None,
	}


@frappe.whitelist()
def make_sales_invoice(
	source_name: str, item_code: str | None = None, customer: str | None = None, currency: str | None = None
):
	target = frappe.new_doc("Sales Invoice")
	timesheet = frappe.get_doc("Timesheet", source_name)
	timesheet.check_permission("read")

	if not timesheet.total_billable_hours:
		frappe.throw(_("Invoice can't be made for zero billing hour"))

	if timesheet.total_billable_hours == timesheet.total_billed_hours:
		frappe.throw(_("Invoice already created for all billing hours"))

	hours = flt(timesheet.total_billable_hours) - flt(timesheet.total_billed_hours)
	billing_amount = flt(timesheet.total_billable_amount) - flt(timesheet.total_billed_amount)
	billing_rate = billing_amount / hours

	projects = {log.project for log in timesheet.time_logs if log.is_billable and not log.sales_invoice}

	target.company = timesheet.company
	target.project = timesheet.parent_project or (projects.pop() if len(projects) == 1 else None)
	if customer:
		target.customer = customer
		default_price_list = frappe.get_value("Customer", customer, "default_price_list")
		if default_price_list:
			target.selling_price_list = default_price_list

	if currency:
		target.currency = currency

	if item_code:
		target.append("items", {"item_code": item_code, "qty": hours, "rate": billing_rate})

	for time_log in timesheet.time_logs:
		if time_log.is_billable and not time_log.sales_invoice:
			target.append(
				"timesheets",
				{
					"time_sheet": timesheet.name,
					"project_name": time_log.project_name,
					"from_time": time_log.from_time,
					"to_time": time_log.to_time,
					"billing_hours": time_log.billing_hours,
					"billing_amount": time_log.billing_amount,
					"timesheet_detail": time_log.name,
					"activity_type": time_log.activity_type,
					"description": time_log.description,
				},
			)

	target.run_method("calculate_billing_amount_for_timesheet")
	target.run_method("set_missing_values")

	return target


@frappe.whitelist()
def get_activity_cost(
	employee: str | None = None,
	activity_type: str | None = None,
	currency: str | None = None,
	transaction_date: str | None = None,
):
	if not frappe.has_permission("Timesheet", "read"):
		_refuse()
	activity_type = cstr(activity_type)
	if not activity_type or not frappe.has_permission("Activity Type", "select", doc=activity_type):
		_refuse()
	if employee:
		employee = cstr(employee)
		if not frappe.has_permission("Employee", "select", doc=employee):
			_refuse()
	return _get_activity_cost(employee, activity_type, currency, transaction_date)


def _get_activity_cost(
	employee: str | None = None,
	activity_type: str | None = None,
	currency: str | None = None,
	transaction_date: str | None = None,
):
	base_currency = frappe.defaults.get_global_default("currency")
	rate = frappe.db.get_values(
		"Activity Cost",
		{"employee": employee, "activity_type": activity_type},
		["costing_rate", "billing_rate"],
		as_dict=True,
	)
	if not rate and employee:
		rate = frappe.db.get_values(
			"Activity Cost",
			{"employee": ("is", "not set"), "activity_type": activity_type},
			["costing_rate", "billing_rate"],
			as_dict=True,
		)
	if not rate:
		rate = frappe.db.get_values(
			"Activity Type",
			{"activity_type": activity_type},
			["costing_rate", "billing_rate"],
			as_dict=True,
		)
	if rate and currency and currency != base_currency:
		exchange_rate = get_exchange_rate(base_currency, currency, transaction_date)
		if not exchange_rate:
			frappe.throw(
				_(
					"Unable to find exchange rate for {0} to {1} for key date {2}. Please create a Currency Exchange record manually."
				).format(base_currency, currency, getdate(transaction_date))
			)

		rate[0]["costing_rate"] = rate[0]["costing_rate"] * exchange_rate
		rate[0]["billing_rate"] = rate[0]["billing_rate"] * exchange_rate

	return rate[0] if rate else {}


@frappe.whitelist()
def get_events(start: str, end: str, filters: str | list | dict | None = None):
	"""Returns events for Gantt / Calendar view rendering.
	:param start: Start date-time.
	:param end: End date-time.
	:param filters: Filters (JSON).
	"""
	from erpnext.utilities.query import get_event_conditions_qb

	filters = frappe.parse_json(filters) if filters else {}

	tsd = frappe.qb.DocType("Timesheet Detail")
	ts = frappe.qb.DocType("Timesheet")

	query = (
		frappe.qb.from_(tsd)
		.inner_join(ts)
		.on(tsd.parent == ts.name)
		.select(
			tsd.name.as_("name"),
			tsd.docstatus.as_("status"),
			tsd.parent.as_("parent"),
			tsd.from_time.as_("start_date"),
			tsd.hours,
			tsd.activity_type,
			tsd.project,
			tsd.to_time.as_("end_date"),
			Concat(tsd.parent, " (", Round(tsd.hours, 2), " hrs)").as_("title"),
		)
		.where((ts.docstatus < 2) & (tsd.from_time <= end) & (tsd.to_time >= start))
	)

	# user-permission match conditions + calendar filters on Timesheet (query-builder form)
	for condition in get_event_conditions_qb("Timesheet", filters):
		query = query.where(condition)

	return query.run(as_dict=True, update={"allDay": 0})


def get_timesheets_list(doctype, txt, filters, limit_start, limit_page_length=20, order_by="creation"):
	from frappe.utils.user import is_website_user

	from erpnext.controllers.website_list_for_contact import get_parents_for_user

	customers = get_parents_for_user("Customer") if is_website_user() else []
	if customers:
		sales_invoices = frappe.get_all(
			"Sales Invoice",
			filters={"customer": ["in", customers], "docstatus": ["!=", 2]},
			pluck="name",
		)
		projects = frappe.get_all("Project", filters={"customer": ["in", customers]}, pluck="name")
		if not (sales_invoices or projects):
			return []

		# Return timesheet related data to web portal.
		table = frappe.qb.DocType("Timesheet")
		child_table = frappe.qb.DocType("Timesheet Detail")
		query = (
			frappe.qb.from_(table)
			.join(child_table)
			.on(table.name == child_table.parent)
			.select(
				table.name,
				child_table.activity_type,
				table.status,
				child_table.billing_hours,
				Coalesce(table.sales_invoice, child_table.sales_invoice).as_("sales_invoice"),
				child_table.project,
			)
			.where(table.docstatus == 1)
			.orderby(table.end_date)
			.limit(limit_page_length)
			.offset(limit_start)
		)

		conditions = []
		if sales_invoices:
			conditions.extend(
				[table.sales_invoice.isin(sales_invoices), child_table.sales_invoice.isin(sales_invoices)]
			)
		if projects:
			conditions.append(child_table.project.isin(projects))

		return query.where(frappe.qb.terms.Criterion.any(conditions)).run(as_dict=True)
	else:
		return {}


def get_list_context(context=None):
	return {
		"show_sidebar": True,
		"show_search": True,
		"no_breadcrumbs": True,
		"title": _("Timesheets"),
		"get_list": get_timesheets_list,
	}
