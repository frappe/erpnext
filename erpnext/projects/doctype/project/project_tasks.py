# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from bisect import bisect_left

import frappe
from frappe import _
from frappe.model import default_fields, get_permitted_fields, optional_fields
from frappe.model.document import Document
from frappe.permissions import get_role_permissions

from erpnext.projects.doctype.project.project_overview import check_access

# loaded at once: the tab groups, sorts and searches in the browser
TASK_LIMIT = 2000

TASK_FIELDS = (
	"subject",
	"status",
	"priority",
	"exp_start_date",
	"exp_end_date",
	"progress",
	"_assign",
	"parent_task",
	"is_group",
	"lft",
	"rgt",
	"creation",
)
# edited inline in the list
EDITABLE_FIELDS = ("status", "priority")


@frappe.whitelist(methods=["GET"])
def get_project_task_list(project: str) -> dict:
	"""Tasks of `project` the user can read, for the Project form's Tasks tab.

	Fields the user can't read are left out of the rows, `fields` and `editable`.
	"""
	check_access(project)

	# optional fields such as `_assign` are readable by anyone who can read the task
	readable = {*get_permitted_fields("Task", permission_type="read"), *optional_fields}
	fields = [field for field in TASK_FIELDS if field in readable]
	rows = frappe.qb.get_query(
		"Task",
		# for "only if owner" write access
		fields=["name", "owner", *fields],
		filters={"project": project},
		# newest first, so new tasks are always within the limit
		order_by="creation desc",
		limit=TASK_LIMIT,
		ignore_permissions=False,
	).run(as_dict=True)

	set_top_parents(rows)
	set_write_access(rows)
	for row in rows:
		row.assigned_to = frappe.parse_json(row.pop("_assign", None) or "[]")
		row.pop("lft", None)
		row.pop("rgt", None)
		row.pop("owner", None)

	meta = frappe.get_meta("Task")
	# permlevel 0 is writable wherever the task is, shared tasks included
	write_levels = {0, *meta.get_permlevel_access("write")}
	return {
		"project": project,
		"tasks": rows,
		"fields": [
			"assigned_to" if field == "_assign" else field for field in fields if field not in ("lft", "rgt")
		],
		"editable": [
			field
			for field in EDITABLE_FIELDS
			if field in readable and meta.get_field(field).permlevel in write_levels
		],
		"can_create": bool(frappe.has_permission("Task", "create")),
		# the sort order of Select fields
		"options": {
			field: (meta.get_field(field).options or "").split("\n")
			for field in ("status", "priority")
			if field in readable
		},
	}


def set_top_parents(rows: list[dict]) -> None:
	"""Set `top_parent` on each row, skipping parents the user can't read."""
	# top-level tasks don't overlap, so only the last one starting before a task can hold it
	tops = sorted(
		(
			row
			for row in rows
			if row.get("is_group") and not row.get("parent_task") and row.get("lft") is not None
		),
		key=lambda top: top.lft,
	)
	starts = [top.lft for top in tops]
	for row in rows:
		row.top_parent = None
		if not row.get("parent_task") or row.get("lft") is None:
			continue
		before = bisect_left(starts, row.lft) - 1
		if before >= 0 and row.rgt <= tops[before].rgt:
			row.top_parent = tops[before].name


def set_write_access(rows: list[dict]) -> None:
	"""Set `can_write` on each row.

	Decided once for all rows, unless a permission hook or a User Permission can make it differ
	per task; then each task is checked, one query each.
	"""
	user = frappe.session.user
	if user == "Administrator":
		for row in rows:
			row.can_write = True
		return

	every_task = frappe.has_permission("Task", "write", ignore_share_permissions=True)
	own_tasks = "write" in get_role_permissions(frappe.get_meta("Task"), user=user).get("if_owner", {})

	if write_access_differs_per_task(user):
		# without a task, has_permission ignores "only if owner", so it can't rule out own tasks
		if not (every_task or own_tasks or frappe.share.get_shared("Task", user, ["write"], limit=1)):
			for row in rows:
				row.can_write = False
			return
		for row in rows:
			row.can_write = bool(frappe.has_permission("Task", "write", doc=row.name))
		return

	shared = set() if every_task else set(frappe.share.get_shared("Task", user, ["write"]))
	for row in rows:
		row.can_write = bool(
			every_task
			or (own_tasks and (row.get("owner") or "").lower() == user.lower())
			or row.name in shared
		)


# on every doctype, but only applies where it links to a company-restricted master
INHERITED_PERMISSION = (
	"erpnext.stock.doctype.company_restriction.company_restriction.has_inherited_permission"
)


def write_access_differs_per_task(user: str) -> bool:
	"""Whether a task's write access can depend on more than its owner and its shares."""
	from frappe.core.doctype.user_permission.user_permission import get_user_permissions

	from erpnext.stock.doctype.company_restriction.company_restriction import get_inherited_master_links

	hooks = frappe.get_hooks("has_permission")
	for method in [*hooks.get("Task", []), *hooks.get("*", [])]:
		if method != INHERITED_PERMISSION or get_inherited_master_links("Task"):
			return True

	restricted = set(get_user_permissions(user))
	if not restricted:
		return False
	# User Permissions apply through the links of Task and its child tables
	linked = {"Task"}
	meta = frappe.get_meta("Task")
	for each in [meta, *(frappe.get_meta(df.options) for df in meta.get_table_fields())]:
		linked.update(df.options for df in each.get_link_fields() if not df.ignore_user_permissions)
	return bool(restricted & linked)


# nested set fields, kept by the system
SYSTEM_FIELDS = {"lft", "rgt", "old_parent"}
# each subtask saves its parent's whole Depends On, so saving grows with the square of their number
MAX_SUBTASKS = 50


@frappe.whitelist(methods=["POST"])
def create_task(
	task: dict | str,
	assign_to: list | str | None = None,
	subtasks: list | str | None = None,
	new_parent: str | None = None,
) -> dict:
	"""Create a task from the task dialog and assign it in one request.

	Takes any Task field except system ones, inserts with the user's permissions, and returns the
	fields the user can read. `new_parent` is the subject of a parent task to create and put the task
	under; a `parent_task` that isn't a group becomes one, as Task needs its parent to be a group.
	Each of `subtasks` becomes a task under this one, which makes it a group (see `get_subtasks`). A
	refused step, such as an assignee, leaves nothing behind.
	"""
	values = frappe.parse_json(task) or {}
	assign_to = frappe.parse_json(assign_to) or []
	subtasks = get_subtasks(subtasks)

	values["parent_task"] = get_parent_task(values, (new_parent or "").strip())
	if subtasks:
		values["is_group"] = 1
	doc = insert_task(values)
	add_subtasks(doc, subtasks)

	if assign_to:
		assign(doc, assign_to)
	return doc.copy_with_fieldlevel_read_permissions().as_dict()


@frappe.whitelist(methods=["POST"])
def update_task(task: dict | str, subtasks: list | str | None = None) -> dict:
	"""Save an edit from the task dialog and add `subtasks` under the task, in one request.

	Saves as `frappe.client.save` does. Each of `subtasks` becomes a task under this one, which makes
	it a group (see `get_subtasks`); a finished task takes none. A refused step leaves nothing behind.
	Returns the fields the user can read.
	"""
	subtasks = get_subtasks(subtasks)
	doc = frappe.get_doc(frappe.parse_json(task))
	if subtasks and doc.status in FINISHED_STATUSES:
		frappe.throw(
			_("Subtasks can't be added to a task that is {0}.").format(_(doc.status)),
			title=_("Subtasks not added"),
		)
	if subtasks:
		doc.is_group = 1
	doc.save()
	add_subtasks(doc, subtasks)
	return doc.copy_with_fieldlevel_read_permissions().as_dict()


def get_subtasks(subtasks: list | str | None) -> list[dict]:
	"""`subtasks` as Task field values, leaving out those without a subject.

	A subtask is a subject, or a dict of Task fields with an optional `assign_to` list. Refuses more
	than MAX_SUBTASKS.
	"""
	rows = [as_subtask(row) for row in frappe.parse_json(subtasks) or []]
	rows = [row for row in rows if row["subject"]]
	if len(rows) > MAX_SUBTASKS:
		frappe.throw(
			_("A task can get up to {0} subtasks at a time.").format(MAX_SUBTASKS),
			title=_("Too many subtasks"),
		)
	return rows


def as_subtask(row: dict | str | None) -> dict:
	"""A subtask's field values, from its subject or a dict of fields."""
	values = dict(row) if isinstance(row, dict) else {"subject": row}
	values["subject"] = (values.get("subject") or "").strip()
	return values


def add_subtasks(doc: Document, subtasks: list[dict]) -> None:
	"""Insert and assign a task under `doc` for each of `subtasks`, in its project.

	A mandatory field a subtask leaves empty takes `doc`'s value, as the dialog asks only for the
	parent's.
	"""
	inherited = get_mandatory_values(doc)
	for values in subtasks:
		assign_to = frappe.parse_json(values.get("assign_to")) or []
		given = {field: value for field, value in values.items() if value not in (None, "")}
		subtask = insert_task({**inherited, **given, "project": doc.project, "parent_task": doc.name})
		if assign_to:
			assign(subtask, assign_to)
	if subtasks:
		# each subtask saved its parent's Depends On
		doc.reload()


# set for a subtask by its parent, or from the subtask's own values
OWN_FIELDS = {"subject", "project", "parent_task", "is_group"}


def get_mandatory_values(doc: Document) -> dict:
	"""`doc`'s values for Task's mandatory fields that have no default, such as a custom Department."""
	return {
		df.fieldname: doc.get(df.fieldname)
		for df in frappe.get_meta("Task").fields
		if df.reqd
		and not df.default
		and df.fieldname not in OWN_FIELDS
		and df.fieldtype not in frappe.model.table_fields
		and doc.get(df.fieldname) not in (None, "")
	}


def get_parent_task(values: dict, new_parent: str) -> str | None:
	"""The task to put a new task under: a new group task, or the chosen one made a group."""
	if new_parent:
		return insert_task({"subject": new_parent, "project": values.get("project"), "is_group": 1}).name

	parent_task = values.get("parent_task")
	if parent_task and not frappe.db.get_value("Task", parent_task, "is_group"):
		parent = frappe.get_doc("Task", parent_task)
		parent.is_group = 1
		parent.save()
	return parent_task


def insert_task(values: dict) -> Document:
	"""Insert a Task with the user's permissions, from any of its fields except system ones."""
	fields = set(frappe.get_meta("Task").get_valid_columns()) - set(default_fields) - SYSTEM_FIELDS
	return frappe.get_doc(
		{
			"doctype": "Task",
			**{
				field: value for field, value in values.items() if field in fields and value not in (None, "")
			},
		}
	).insert()


# not offered as parents: a finished task can't hold open ones, and a template isn't work
FINISHED_STATUSES = ("Completed", "Cancelled", "Template")
PARENT_PAGE_SIZE = 20
# rows read at a time while looking for tasks the user can edit
PARENT_SCAN_SIZE = 100


@frappe.whitelist(methods=["GET"])
def get_parent_task_options(project: str, search: str | None = None, start: int = 0) -> dict:
	"""Tasks of `project` a new task can go under, for the task dialog's Parent task picker.

	Parent tasks first, then the others, each in plan order. Leaves out finished tasks and those the
	user can't edit, as a new subtask is saved into its parent's Depends On. `start` counts options,
	so a page skips the options of the pages before it. Returns `{rows, has_more}`; a row's
	`has_logged_time` says whether time is logged on it.
	"""
	check_access(project)
	start = int(start or 0)
	options = get_writable_tasks(project, (search or "").strip(), wanted=start + PARENT_PAGE_SIZE + 1)
	return {
		"rows": [
			{
				"name": row.name,
				"subject": row.subject,
				"is_group": row.is_group,
				"has_logged_time": bool(row.get("actual_time")),
			}
			for row in options[start : start + PARENT_PAGE_SIZE]
		],
		"has_more": len(options) > start + PARENT_PAGE_SIZE,
	}


def get_writable_tasks(project: str, search: str, wanted: int) -> list[dict]:
	"""Up to `wanted` unfinished tasks of `project` the user can edit, matching `search`."""
	filters = {"project": project, "status": ["not in", FINISHED_STATUSES]}
	if search:
		filters["subject"] = ["like", f"%{search}%"]

	writable, scanned = [], 0
	while len(writable) < wanted:
		rows = frappe.get_list(
			"Task",
			fields=["name", "subject", "is_group", "owner", "actual_time"],
			filters=filters,
			order_by="is_group desc, lft asc",
			offset=scanned,
			limit=PARENT_SCAN_SIZE,
		)
		set_write_access(rows)
		writable += [row for row in rows if row.can_write]
		scanned += len(rows)
		if len(rows) < PARENT_SCAN_SIZE:
			break
	return writable[:wanted]


@frappe.whitelist(methods=["POST"])
def assign_task(task: str, assign_to: list | str) -> None:
	"""Assign a task first saved in its full form, as `create_task` does."""
	if assign_to := frappe.parse_json(assign_to):
		# `_add` checks read access; read_doc would hide fields unassign_todo needs, such as status
		assign(frappe.get_doc("Task", task), assign_to)


def assign(doc, assign_to: list) -> None:
	from frappe.desk.form.assign_to import _add

	# `add` validates assignees only when called as an endpoint
	_add(
		{"doctype": "Task", "name": doc.name, "assign_to": assign_to, "description": doc.subject},
		ignore_permissions=False,
		validate_assignees=True,
	)
	# a task closes or clears its assignments when completed or cancelled, but only on save
	doc.unassign_todo()
