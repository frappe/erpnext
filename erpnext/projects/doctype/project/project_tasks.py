# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from bisect import bisect_left

import frappe
from frappe.model import default_fields, get_permitted_fields, optional_fields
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


@frappe.whitelist(methods=["POST"])
def create_task(task: dict | str, assign_to: list | str | None = None) -> dict:
	"""Create a task from the task dialog and assign it in one request.

	Takes any Task field except system ones, inserts with the user's permissions, and returns the
	fields the user can read. A refused assignee leaves no task behind.
	"""
	values = frappe.parse_json(task) or {}
	assign_to = frappe.parse_json(assign_to) or []

	fields = set(frappe.get_meta("Task").get_valid_columns()) - set(default_fields) - SYSTEM_FIELDS
	doc = frappe.get_doc(
		{
			"doctype": "Task",
			**{
				field: value for field, value in values.items() if field in fields and value not in (None, "")
			},
		}
	)
	doc.insert()

	if assign_to:
		assign(doc, assign_to)
	return doc.copy_with_fieldlevel_read_permissions().as_dict()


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
