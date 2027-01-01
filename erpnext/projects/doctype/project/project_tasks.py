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
	per task. Then Frappe checks each task, loaded in bulk.
	"""
	if not rows:
		return
	user = frappe.session.user
	if user == "Administrator":
		for row in rows:
			row.can_write = True
		return

	every_task = frappe.has_permission("Task", "write", ignore_share_permissions=True)
	own_tasks = "write" in get_role_permissions(frappe.get_meta("Task"), user=user).get("if_owner", {})

	if differs := write_access_differs_per_task(user):
		# without a task, has_permission ignores "only if owner", so it can't rule out own tasks
		if not (every_task or own_tasks or frappe.share.get_shared("Task", user, ["write"], limit=1)):
			for row in rows:
				row.can_write = False
			return
		tasks = load_tasks(rows, all_fields=differs == "hook")
		for row in rows:
			row.can_write = bool(frappe.has_permission("Task", "write", doc=tasks.get(row.name, row.name)))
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


def write_access_differs_per_task(user: str) -> str | None:
	"""Why a task's write access can depend on more than its owner and its shares: "hook",
	"user_permission", or None when it can't."""
	from frappe.core.doctype.user_permission.user_permission import get_user_permissions

	from erpnext.stock.doctype.company_restriction.company_restriction import get_inherited_master_links

	hooks = frappe.get_hooks("has_permission")
	for method in [*hooks.get("Task", []), *hooks.get("*", [])]:
		if method != INHERITED_PERMISSION or get_inherited_master_links("Task"):
			return "hook"

	restricted = set(get_user_permissions(user))
	if not restricted:
		return None
	# User Permissions apply through the links of Task and its child tables
	linked = {"Task"}
	meta = frappe.get_meta("Task")
	for each in [meta, *(frappe.get_meta(df.options) for df in meta.get_table_fields())]:
		linked.update(df.options for df in each.get_link_fields() if not df.ignore_user_permissions)
	return "user_permission" if restricted & linked else None


def load_tasks(rows: list[dict], all_fields: bool = False) -> dict[str, Document]:
	"""The rows' tasks, built in memory from one query for the tasks and one per child table.

	With `all_fields`, for a permission hook, which may read any field. Otherwise only the owner and
	links, all a User Permission check reads.
	"""
	meta = frappe.get_meta("Task")
	names = [row.name for row in rows]

	def fields_of(doctype_meta, *always: str) -> list[str]:
		return ["*"] if all_fields else [*always, *(df.fieldname for df in doctype_meta.get_link_fields())]

	tasks = {
		task.name: task
		for task in frappe.get_all(
			"Task", filters={"name": ["in", names]}, fields=fields_of(meta, "name", "owner")
		)
	}
	for table in meta.get_table_fields():
		for task in tasks.values():
			task[table.fieldname] = []
		for child in frappe.get_all(
			table.options,
			filters={"parenttype": "Task", "parentfield": table.fieldname, "parent": ["in", names]},
			fields=fields_of(frappe.get_meta(table.options), "parent"),
			order_by="idx",
		):
			tasks[child.parent][table.fieldname].append(child)
	return {name: frappe.get_doc({"doctype": "Task", **task}) for name, task in tasks.items()}


# nested set fields, kept by the system
SYSTEM_FIELDS = {"lft", "rgt", "old_parent"}
# each subtask saves its parent's whole Depends On, so saving grows with the square of their number
MAX_SUBTASKS = 50


@frappe.whitelist(methods=["POST"])
def create_task(
	task: dict | str,
	assign_to: list | str | None = None,
	subtasks: list | str | None = None,
) -> dict:
	"""Create a task from the task dialog and assign it in one request.

	Takes any Task field except system ones, inserts with the user's permissions, and returns the
	fields the user can read. A `parent_task` that isn't a group becomes one, as Task needs its parent
	to be a group.
	Each of `subtasks` becomes a task under this one, which makes it a group (see `get_subtasks`); a
	finished task takes none. A refused step, such as an assignee, leaves nothing behind.
	"""
	values = frappe.parse_json(task) or {}
	assign_to = frappe.parse_json(assign_to) or []
	subtasks = get_subtasks(subtasks)

	make_group(values.get("parent_task"))
	if subtasks:
		values["is_group"] = 1
	doc = insert_task(values)
	if subtasks:
		check_takes_subtasks(doc)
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
	doc = frappe.get_doc(saved_task_values(task))
	if subtasks:
		doc.is_group = 1
	doc.save()
	if subtasks:
		check_takes_subtasks(doc)
	add_subtasks(doc, subtasks)
	return doc.copy_with_fieldlevel_read_permissions().as_dict()


def check_takes_subtasks(doc: Document) -> None:
	"""Refuse subtasks for a task saved as finished: Task refuses an open task under a completed
	one, and a cancelled one would hide them.

	Checks the status as saved, not as sent: a field the user can't write keeps its saved value, and a
	template task is saved as Template. The request's rollback undoes the save."""
	if doc.status in FINISHED_STATUSES:
		frappe.throw(
			_("Subtasks can't be added to a task that is {0}.").format(_(doc.status)),
			title=_("Subtasks not added"),
		)


def saved_task_values(task: dict | str) -> dict:
	"""An edited task's values, refusing anything but a saved Task. Its place in the tree stays as
	saved: Task sets it from the parent task."""
	values = frappe.parse_json(task) or {}
	name = values.get("name")
	# a filter in place of the name would match some other task
	if values.get("doctype") != "Task" or not isinstance(name, str) or not frappe.db.exists("Task", name):
		frappe.throw(
			_("Task {0} not found").format(frappe.bold(frappe.utils.escape_html(str(name)))),
			frappe.DoesNotExistError,
		)
	return {**values, **frappe.db.get_value("Task", values["name"], list(SYSTEM_FIELDS), as_dict=True)}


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


def make_group(parent_task: str | None) -> None:
	"""Make the task a new task goes under a group, if it isn't one yet."""
	if not parent_task:
		return
	# a filter in place of the name would match some other task
	if not isinstance(parent_task, str):
		frappe.throw(_("Parent Task must be the name of a task."), title=_("Invalid Parent Task"))
	if not frappe.db.get_value("Task", parent_task, "is_group"):
		parent = frappe.get_doc("Task", parent_task)
		parent.is_group = 1
		parent.save()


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


# a finished task takes no new subtasks, and a template isn't work
FINISHED_STATUSES = ("Completed", "Cancelled", "Template")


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
