# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json
from datetime import datetime

import frappe
from frappe import _, throw
from frappe.desk.form.assign_to import clear, close_all_assignments
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder.functions import Max, Min, Sum
from frappe.utils import add_days, add_to_date, date_diff, flt, get_datetime, get_link_to_form, getdate, today
from frappe.utils.data import format_date
from frappe.utils.nestedset import NestedSet

from erpnext import require_permission


class CircularReferenceError(frappe.ValidationError):
	pass


class ParentIsGroupError(frappe.ValidationError):
	pass


class Task(NestedSet):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.projects.doctype.task_depends_on.task_depends_on import TaskDependsOn

		act_end_date: DF.Date | None
		act_start_date: DF.Date | None
		actual_time: DF.Float
		closing_date: DF.Date | None
		color: DF.Color | None
		company: DF.Link | None
		completed_by: DF.Link | None
		completed_on: DF.Date | None
		department: DF.Link | None
		depends_on: DF.Table[TaskDependsOn]
		depends_on_tasks: DF.Code | None
		description: DF.TextEditor | None
		duration: DF.Int
		exp_end_date: DF.Datetime | None
		exp_start_date: DF.Datetime | None
		expected_time: DF.Float
		is_group: DF.Check
		is_milestone: DF.Check
		is_template: DF.Check
		issue: DF.Link | None
		lft: DF.Int
		old_parent: DF.Data | None
		parent_task: DF.Link | None
		priority: DF.Literal["Low", "Medium", "High", "Urgent"]
		progress: DF.Percent
		project: DF.Link | None
		review_date: DF.Date | None
		rgt: DF.Int
		start: DF.Int
		status: DF.Literal[
			"Open", "Working", "Pending Review", "Overdue", "Template", "Completed", "Cancelled"
		]
		subject: DF.Data
		task_weight: DF.Float
		template_task: DF.Data | None
		total_billing_amount: DF.Currency
		total_costing_amount: DF.Currency
		type: DF.Link | None
	# end: auto-generated types

	nsm_parent_field = "parent_task"

	def get_customer_details(self):
		customer_name = frappe.db.get_value("Customer", self.customer, "customer_name")
		if customer_name:
			return {"customer_name": customer_name or ""}

	def validate(self):
		self.validate_parent_project()
		self.validate_children_project()
		self.validate_group_has_no_children()
		self.set_default_end_date_if_missing()
		self.validate_dates()
		self.validate_progress()
		self.validate_status()
		self.clear_completion_on_reopen()
		self.update_depends_on()
		self.validate_dependencies_for_template_task()
		self.validate_completed_on()
		self.set_default_weight()
		self.validate_parent_is_group()
		self.validate_parent_not_completed()
		self.validate_web_form_project_permission()
		self.validate_project_access()

	def validate_dates(self):
		self.validate_from_to_dates("exp_start_date", "exp_end_date")
		self.validate_from_to_dates("act_start_date", "act_end_date")
		self.validate_parent_expected_end_date()
		self.validate_children_expected_end_date()
		self.validate_parent_project_dates()

	def set_default_weight(self):
		type_changed_alone = self.has_value_changed("type") and not self.has_value_changed("task_weight")
		if self.type and (self.task_weight is None or type_changed_alone):
			self.task_weight = frappe.get_cached_value("Task Type", self.type, "weight")

	def set_default_end_date_if_missing(self):
		if self.exp_start_date and self.expected_time and not self.exp_end_date:
			self.exp_end_date = add_to_date(self.exp_start_date, hours=self.expected_time)

	def validate_parent_expected_end_date(self):
		if not self.parent_task or not self.exp_end_date:
			return

		parent_exp_end_date = frappe.db.get_value("Task", self.parent_task, "exp_end_date")
		if not parent_exp_end_date or getdate(self.exp_end_date) <= getdate(parent_exp_end_date):
			return

		self.report_date_conflict(
			self.parent_end_date_message(parent_exp_end_date), "exp_end_date", "parent_task"
		)

	def parent_end_date_message(self, parent_exp_end_date: str) -> str:
		"""Name the parent task by its subject only to users who can read it."""
		end_date = format_date(parent_exp_end_date)
		if not frappe.has_permission("Task", "read", doc=self.parent_task):
			return _(
				"Expected End Date should be less than or equal to parent task's Expected End Date {0}."
			).format(end_date)

		parent_subject = frappe.db.get_value("Task", self.parent_task, "subject")
		return _("Expected End Date cannot be after {0}, the Expected End Date of parent task {1}.").format(
			end_date, frappe.bold(frappe.utils.escape_html(parent_subject))
		)

	def validate_children_expected_end_date(self):
		if self.is_new() or not self.exp_end_date or not self.has_value_changed("exp_end_date"):
			return

		later_children = frappe.get_all(
			"Task",
			filters={
				"parent_task": self.name,
				"status": ["!=", "Cancelled"],
				"exp_end_date": [">=", add_days(getdate(self.exp_end_date), 1)],
			},
			pluck="name",
		)
		if later_children:
			self.report_date_conflict(
				_("Expected End Date cannot be before the Expected End Date of child tasks {0}.").format(
					", ".join(get_link_to_form("Task", task) for task in later_children)
				),
				"exp_end_date",
			)

	def validate_parent_project_dates(self):
		if not self.project or frappe.in_test:
			return

		project_start_date, project_end_date = frappe.db.get_value(
			"Project", self.project, ["expected_start_date", "expected_end_date"]
		)
		# a new task's name isn't saved yet
		task_label = (
			frappe.bold(frappe.utils.escape_html(self.subject))
			if self.is_new()
			else get_link_to_form("Task", self.name)
		)

		for fieldname in ("exp_start_date", "exp_end_date"):
			task_date = self.get(fieldname)
			if not task_date:
				continue
			task_date = getdate(task_date)

			if project_end_date and date_diff(getdate(project_end_date), task_date) < 0:
				self.report_date_conflict(
					_("{0}'s {1} cannot be after {2}'s Expected End Date.").format(
						task_label,
						self.meta.get_translated_label(fieldname),
						get_link_to_form("Project", self.project),
					),
					fieldname,
					"project",
				)

			if project_start_date and date_diff(task_date, getdate(project_start_date)) < 0:
				self.report_date_conflict(
					_("{0}'s {1} cannot be before {2}'s Expected Start Date.").format(
						task_label,
						self.meta.get_translated_label(fieldname),
						get_link_to_form("Project", self.project),
					),
					fieldname,
					"project",
				)

	def report_date_conflict(self, message: str, *fieldnames: str):
		"""Refuse a date conflict this save causes; warn when a reschedule causes it."""
		if not self.flags.rescheduled:
			if self.is_new() or any(self.has_value_changed(fieldname) for fieldname in fieldnames):
				frappe.throw(message, frappe.exceptions.InvalidDates)
			return

		frappe.msgprint(
			_("{0} was moved after the task it depends on. {1}").format(
				get_link_to_form("Task", self.name), message
			),
			title=_("Schedule Conflict"),
			indicator="orange",
		)

	def validate_status(self):
		if self.is_template and self.status != "Template":
			self.status = "Template"
		if self.status == "Template" and not self.is_template:
			self.status = "Open"
		if self.status == "Overdue" and not self.is_overdue:
			self.status = "Working" if self.actual_time else "Open"
		if self.status != self.get_db_value("status") and self.status == "Completed":
			for d in self.depends_on:
				if frappe.db.get_value("Task", d.task, "status") not in ("Completed", "Cancelled"):
					frappe.throw(
						_(
							"Cannot complete task {0} as its dependent task {1} is not completed / cancelled."
						).format(frappe.bold(self.name), frappe.bold(d.task))
					)

			# the form asks for it, but the list's bulk action and the Kanban board don't
			if not self.completed_on:
				self.completed_on = today()

			close_all_assignments(self.doctype, self.name, ignore_permissions=True)

	def validate_progress(self):
		if not 0 <= flt(self.progress) <= 100:
			frappe.throw(_("Progress % for a task must be between 0 and 100."))

		if self.status == "Completed":
			self.progress = 100

	def clear_completion_on_reopen(self):
		if self.get_value_before_save("status") != "Completed" or self.status in ("Completed", "Cancelled"):
			return

		self.completed_on = None
		self.completed_by = None
		if not self.has_value_changed("progress"):
			self.progress = 0

	def validate_dependencies_for_template_task(self):
		if self.is_template:
			self.validate_parent_template_task()
			self.validate_depends_on_tasks()

	def validate_parent_template_task(self):
		if self.parent_task:
			if not frappe.db.get_value("Task", self.parent_task, "is_template"):
				frappe.throw(
					_("Parent Task {0} is not a Template Task").format(
						get_link_to_form("Task", self.parent_task)
					)
				)

	def validate_depends_on_tasks(self):
		if self.depends_on:
			for task in self.depends_on:
				if not frappe.db.get_value("Task", task.task, "is_template"):
					frappe.throw(
						_("Dependent Task {0} is not a Template Task").format(
							get_link_to_form("Task", task.task)
						)
					)

	def validate_completed_on(self):
		if self.completed_on and getdate(self.completed_on) > getdate():
			frappe.throw(_("Completed On cannot be greater than Today"))

	def validate_parent_is_group(self):
		if self.parent_task:
			if not frappe.db.get_value("Task", self.parent_task, "is_group"):
				frappe.throw(
					_("Parent Task {0} must be a Group Task").format(
						get_link_to_form("Task", self.parent_task)
					),
					ParentIsGroupError,
				)

	def validate_group_has_no_children(self):
		if self.is_group or self.is_new() or not self.has_value_changed("is_group"):
			return

		if child_tasks := frappe.get_all("Task", filters={"parent_task": self.name}, pluck="name"):
			frappe.throw(
				_("Cannot convert Task to non-group because the following child Tasks exist: {0}.").format(
					", ".join(get_link_to_form("Task", task) for task in child_tasks)
				)
			)

	def validate_parent_project(self):
		"""Keep a task in its parent task's project."""
		if not self.parent_task or not (
			self.has_value_changed("parent_task") or self.has_value_changed("project")
		):
			return

		parent_project, parent_company = frappe.db.get_value("Task", self.parent_task, ["project", "company"])
		if not self.project and parent_project:
			self.project, self.company = parent_project, parent_company
		elif (self.project or None) != (parent_project or None):
			frappe.throw(
				_("Parent Task {0} is not in Project {1}. Pick a group task of the same project.").format(
					get_link_to_form("Task", self.parent_task), frappe.bold(self.project)
				),
				title=_("Invalid Parent Task"),
			)

	def validate_project_access(self):
		"""Saving this task recalculates its project, and the project it leaves, with no permission check.
		So the user must be allowed to pick each project whose figures the save changes."""
		if self.has_value_changed("project"):
			projects = [self.get_value_before_save("project")]
			# validate_web_form_project_permission checks the project a web form task joins
			if not frappe.flags.in_web_form:
				projects.append(self.project)
		elif any(self.has_value_changed(fieldname) for fieldname in ("status", "progress", "task_weight")):
			projects = [self.project]
		else:
			return

		if frappe.flags.in_web_form:
			self.check_project_access(*projects, allow_project_users=True)
		elif not self.flags.ignore_permissions:
			self.check_project_access(*projects)

	def check_project_access(self, *projects, allow_project_users=False):
		for project in {project for project in projects if project}:
			if not (allow_project_users and self.has_webform_permission(project)):
				require_permission("Project", project, "select")

	def validate_children_project(self):
		if self.is_new() or not self.has_value_changed("project"):
			return

		child_projects = frappe.get_all(
			"Task", filters={"parent_task": self.name}, pluck="project", distinct=True
		)
		if any((project or None) != (self.project or None) for project in child_projects):
			frappe.throw(
				_("Task {0} has child tasks in another project. Move them out of this group first.").format(
					get_link_to_form("Task", self.name)
				),
				title=_("Invalid Project"),
			)

	def validate_parent_not_completed(self):
		if not self.parent_task or self.status in ("Completed", "Cancelled"):
			return

		if (
			self.has_value_changed("parent_task")
			and frappe.db.get_value("Task", self.parent_task, "status") == "Completed"
		):
			frappe.throw(
				_("Cannot add an open task under completed Parent Task {0}.").format(
					get_link_to_form("Task", self.parent_task)
				)
			)

	def update_depends_on(self):
		depends_on_tasks = ""
		for d in self.depends_on:
			if d.task and d.task not in depends_on_tasks:
				depends_on_tasks += d.task + ","
		self.depends_on_tasks = depends_on_tasks

	def update_nsm_model(self):
		frappe.utils.nestedset.update_nsm(self)

	def on_update(self):
		self.update_nsm_model()
		self.check_recursion()
		self.remove_from_previous_parent_depends_on()
		self.reschedule_dependent_tasks()
		self.update_project()
		self.update_previous_project()
		self.unassign_todo()
		self.populate_depends_on()

	def unassign_todo(self):
		if self.status == "Completed":
			close_all_assignments(self.doctype, self.name, ignore_permissions=True)
		if self.status == "Cancelled":
			clear(self.doctype, self.name, ignore_permissions=True)

	def update_time_and_costing(self):
		TimesheetDetail = frappe.qb.DocType("Timesheet Detail")
		tl = (
			frappe.qb.from_(TimesheetDetail)
			.select(
				Min(TimesheetDetail.from_time).as_("start_date"),
				Max(TimesheetDetail.to_time).as_("end_date"),
				Sum(TimesheetDetail.billing_amount).as_("total_billing_amount"),
				Sum(TimesheetDetail.costing_amount).as_("total_costing_amount"),
				Sum(TimesheetDetail.hours).as_("time"),
				Sum(TimesheetDetail.base_costing_amount).as_("base_costing_amount"),
				Sum(TimesheetDetail.base_billing_amount).as_("base_billing_amount"),
			)
			.where((TimesheetDetail.task == self.name) & (TimesheetDetail.docstatus == 1))
		).run(as_dict=True)[0]
		self.total_costing_amount = tl.base_costing_amount
		self.total_billing_amount = tl.base_billing_amount
		self.actual_time = tl.time
		self.act_start_date = tl.start_date
		self.act_end_date = tl.end_date

	def update_project(self):
		if self.project and not self.flags.from_project:
			frappe.get_cached_doc("Project", self.project).update_project()

	def update_previous_project(self):
		previous_project = self.get_value_before_save("project")
		if previous_project and previous_project != self.project:
			frappe.get_cached_doc("Project", previous_project).update_project()

	def check_recursion(self):
		if self.flags.ignore_recursion_check:
			return
		# "Task Depends On" is a directed edge (parent depends on `task`); a cycle exists if this
		# task is reachable from itself along either direction. One recursive CTE per direction
		# fetches the whole reachable set in a single query -- UNION makes it cycle-safe at any
		# depth, so unlike the old per-node BFS it needs no arbitrary depth cap.
		for select_field, filter_field in (("task", "parent"), ("parent", "task")):
			if self._reaches_self(select_field, filter_field):
				frappe.throw(_("Circular Reference Error"), CircularReferenceError)

	def _reaches_self(self, select_field: str, filter_field: str) -> bool:
		depends_on = frappe.qb.DocType("Task Depends On")
		tree = frappe.qb.Table("dependency_tree")
		seed = (
			frappe.qb.from_(depends_on)
			.select(depends_on[select_field].as_("node"))
			.where(depends_on[filter_field] == self.name)
		)
		recursion = (
			frappe.qb.from_(depends_on)
			.join(tree)
			.on(depends_on[filter_field] == tree.node)
			.select(depends_on[select_field])
		)
		reachable = (
			frappe.qb.with_(seed + recursion, "dependency_tree", recursive=True).from_(tree).select(tree.node)
		).run(pluck=True)
		return self.name in reachable

	def reschedule_dependent_tasks(self):
		end_date = self.get_schedule_end_date()
		if not end_date or self.flags.ignore_reschedule:
			return

		dependent_parents = frappe.get_all(
			"Task Depends On",
			filters={"task": self.name, "parent": ["!=", self.parent_task or ""]},
			pluck="parent",
		)
		if not dependent_parents:
			return

		previous_end_date = self.get_previous_end_date_if_moved_earlier(end_date)
		other_end_dates = self.get_other_predecessor_end_dates(dependent_parents) if previous_end_date else {}
		day_after_previous_end = add_days(getdate(previous_end_date), 1) if previous_end_date else None

		for task_name in frappe.get_all(
			"Task",
			filters={"project": self.project, "name": ["in", dependent_parents]},
			pluck="name",
		):
			task = frappe.get_doc("Task", task_name)
			if not task.exp_start_date or task.status not in ("Open", "Working", "Overdue"):
				continue

			if get_datetime(task.exp_start_date) <= end_date:
				task.move_to_start_after(end_date)
			elif getdate(task.exp_start_date) == day_after_previous_end:
				# It was scheduled from the old end: move it back, but not before another predecessor ends.
				new_end_date = get_latest_date(end_date, other_end_dates.get(task_name))
				if getdate(new_end_date) >= getdate(previous_end_date):
					continue
				task.move_to_start_after(new_end_date)
			else:
				continue

			task.flags.ignore_recursion_check = True
			task.flags.rescheduled = True
			task.save(ignore_permissions=self.flags.ignore_permissions)

	def get_schedule_end_date(self):
		"""The later of the expected and actual end, as a task that overruns still blocks its dependents."""
		return get_latest_date(self.exp_end_date, self.act_end_date)

	def get_previous_end_date_if_moved_earlier(self, end_date):
		doc_before_save = self.get_doc_before_save()
		previous_end_date = doc_before_save and doc_before_save.get_schedule_end_date()
		if previous_end_date and getdate(previous_end_date) > getdate(end_date):
			return previous_end_date

	def get_other_predecessor_end_dates(self, dependents: list[str]) -> dict:
		"""Latest end of the tasks each dependent waits for, other than this one."""
		depends_on = frappe.qb.DocType("Task Depends On")
		task = frappe.qb.DocType("Task")
		rows = (
			frappe.qb.from_(depends_on)
			.join(task)
			.on(task.name == depends_on.task)
			.select(depends_on.parent, task.exp_end_date, task.act_end_date)
			.where(depends_on.parent.isin(dependents) & (depends_on.task != self.name))
		).run(as_dict=True)

		end_dates = {}
		for row in rows:
			end_dates[row.parent] = get_latest_date(
				end_dates.get(row.parent), row.exp_end_date, row.act_end_date
			)
		return end_dates

	def move_to_start_after(self, end_date):
		"""Start on the day after `end_date`, keeping this task's time of day and duration."""
		start_date = get_datetime(self.exp_start_date)
		new_start_date = datetime.combine(add_days(getdate(end_date), 1), start_date.time())
		shift = new_start_date - start_date
		self.exp_start_date = new_start_date
		if self.exp_end_date:
			self.exp_end_date = get_datetime(self.exp_end_date) + shift

	def has_webform_permission(self, project=None):
		project_user = frappe.db.get_value(
			"Project User", {"parent": project or self.project, "user": frappe.session.user}, "user"
		)
		if project_user:
			return True

	def validate_web_form_project_permission(self):
		project_unchanged = not self.is_new() and self.project == self.get_db_value("project")

		if (
			not frappe.flags.in_web_form
			or not self.project
			or project_unchanged
			or frappe.has_permission("Project", "write", doc=self.project)
			or self.has_webform_permission()
		):
			return

		frappe.throw(
			_("You are not permitted to create a Task for Project {0}").format(self.project),
			frappe.PermissionError,
		)

	def populate_depends_on(self):
		if self.parent_task:
			parent = frappe.get_doc("Task", self.parent_task)
			if self.name not in [row.task for row in parent.depends_on]:
				parent.append(
					"depends_on", {"doctype": "Task Depends On", "task": self.name, "subject": self.subject}
				)
				parent.save()

	def remove_from_previous_parent_depends_on(self):
		previous_parent = self.get_value_before_save("parent_task")
		if previous_parent != self.parent_task:
			self.remove_from_parent_depends_on(previous_parent)

	def remove_from_parent_depends_on(self, parent_task: str | None):
		if not parent_task:
			return

		parent = frappe.get_doc("Task", parent_task)
		rows = [row for row in parent.depends_on if row.task != self.name]
		if len(rows) != len(parent.depends_on):
			parent.set("depends_on", rows)
			parent.save(ignore_permissions=True)

	def on_trash(self):
		if frappe.db.exists("Task", {"parent_task": self.name}):
			throw(_("Child Task exists for this Task. You cannot delete this Task."))

		# after_delete recalculates the project, and web forms delete with ignore_permissions
		self.check_project_access(self.project, allow_project_users=True)
		self.remove_from_parent_depends_on(self.parent_task)
		self.update_nsm_model()

	def after_delete(self):
		self.update_project()

	@property
	def is_overdue(self) -> bool:
		return bool(self.exp_end_date) and getdate(self.exp_end_date) < getdate()

	def update_status(self):
		if self.status not in ("Cancelled", "Completed") and self.is_overdue:
			self.db_set("status", "Overdue", update_modified=False)
			self.update_project()


@frappe.whitelist()
def check_if_child_exists(name: str):
	frappe.get_doc("Task", name).check_permission("read")
	child_tasks = frappe.get_all("Task", filters={"parent_task": name})
	child_tasks = [get_link_to_form("Task", task.name) for task in child_tasks]
	return child_tasks


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_project(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	from frappe.query_builder import Criterion

	searchfields = frappe.get_meta(doctype).get_search_fields()

	Project = frappe.qb.DocType("Project")
	search_str = f"%{txt}%"
	search_fields = list(dict.fromkeys([searchfield, *searchfields]))
	search_conditions = [Project[field].like(search_str) for field in search_fields]

	query = frappe.qb.get_query("Project", fields=["name", *searchfields], ignore_permissions=False)

	return (
		query.where(Criterion.any(search_conditions))
		.orderby(Project.name)
		.limit(page_len)
		.offset(start)
		.run()
	)


@frappe.whitelist(methods=["POST"])
def set_multiple_status(names: str | list, status: str):
	names = frappe.parse_json(names)
	for name in names:
		task = frappe.get_doc("Task", name)
		task.status = status
		task.save()


def set_tasks_as_overdue():
	tasks = frappe.get_all(
		"Task",
		filters={
			"status": ["not in", ["Cancelled", "Completed", "Template"]],
			"exp_end_date": ["<", today()],
		},
		fields=["name", "status", "review_date"],
	)
	for task in tasks:
		if task.status == "Pending Review":
			if getdate(task.review_date) > getdate(today()):
				continue
		frappe.get_doc("Task", task.name).update_status()


@frappe.whitelist()
def make_timesheet(source_name: str, target_doc: str | dict | Document | None = None):
	def set_missing_values(source: dict, target: dict) -> None:
		target.parent_project = source.project
		target.append(
			"time_logs",
			{
				"hours": source.actual_time,
				"completed": source.status == "Completed",
				"project": source.project,
				"task": source.name,
			},
		)

	doclist = get_mapped_doc(
		"Task",
		source_name,
		{"Task": {"doctype": "Timesheet"}},
		target_doc,
		postprocess=set_missing_values,
	)

	return doclist


@frappe.whitelist()
def get_children(
	doctype: str,
	parent: str | None = None,
	task: str | None = None,
	project: str | None = None,
	is_root: bool = False,
):
	filters = [["docstatus", "<", "2"]]

	if task:
		filters.append(["parent_task", "=", task])
	elif parent and not is_root:
		# via expand child
		filters.append(["parent_task", "=", parent])
	else:
		from frappe.query_builder import Field, functions

		filters.append(functions.IfNull(Field("parent_task"), "") == "")

	if project:
		filters.append(["project", "=", project])

	tasks = frappe.get_list(
		doctype,
		fields=["name as value", "subject as title", "is_group as expandable"],
		filters=filters,
		order_by="name",
	)

	# return tasks
	return tasks


@frappe.whitelist(methods=["POST"])
def add_node():
	from frappe.desk.treeview import make_tree_args

	args = frappe.form_dict
	args.update({"name_field": "subject"})
	args = make_tree_args(**args)

	if args.parent_task == "All Tasks" or args.parent_task == args.project:
		args.parent_task = None

	frappe.get_doc(args).insert()


@frappe.whitelist(methods=["POST"])
def add_multiple_tasks(data: str | list, parent: str, project: str | None = None):
	data = frappe.parse_json(data)
	is_root = parent in ("All Tasks", project)
	new_doc = {
		"doctype": "Task",
		"parent_task": None if is_root else parent,
		"project": project if is_root else frappe.db.get_value("Task", parent, "project"),
	}

	for d in data:
		if not d.get("subject"):
			continue
		new_doc["subject"] = d.get("subject")
		new_task = frappe.get_doc(new_doc)
		new_task.insert()


def get_latest_date(*dates):
	return max((get_datetime(d) for d in dates if d), default=None)


def on_doctype_update():
	frappe.db.add_index("Task", ["lft", "rgt"])
