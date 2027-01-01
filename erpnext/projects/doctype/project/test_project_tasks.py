# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
from unittest.mock import patch

import frappe
from frappe.core.doctype.user_permission.test_user_permission import create_user
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.permissions import add_permission, add_user_permission, setup_custom_perms
from frappe.tests.classes.context_managers import patch_hooks
from frappe.utils import get_user_by_email, getdate

from erpnext.projects.doctype.project import project_tasks
from erpnext.projects.doctype.project.project_tasks import (
	assign_task,
	create_task,
	get_project_task_list,
	update_task,
)
from erpnext.projects.doctype.project.test_project import make_project
from erpnext.tests.utils import ERPNextTestSuite

SHARED_USER = "tasks-board-shared@example.com"
PROJECTS_USER = "tasks-board-projects-user@example.com"


def user_id(email: str) -> str:
	"""The ID of the test user with `email`; Users are named at random, not by email."""
	return get_user_by_email(email)


def refuse_loose_task(doc, ptype=None, user=None):
	"""A `has_permission` hook that refuses the task named "Loose"."""
	return doc.subject != "Loose"


class TestProjectTasks(ERPNextTestSuite):
	def setUp(self):
		self.project = make_project({"project_name": "_Test Tasks Board"}).name
		self.phase = self.make_task("Phase", is_group=1)
		self.stage = self.make_task("Stage", is_group=1, parent_task=self.phase)
		self.deep = self.make_task("Deep", parent_task=self.stage)
		self.child = self.make_task("Child", parent_task=self.phase)
		self.loose = self.make_task("Loose")
		self.other_phase = self.make_task("Other phase", is_group=1)
		self.other_child = self.make_task("Other child", parent_task=self.other_phase)

	def make_task(self, subject, project=None, **values):
		return (
			frappe.get_doc(doctype="Task", subject=subject, project=project or self.project, **values)
			.insert()
			.name
		)

	def as_projects_user(self):
		"""Run as a desk user with the Projects User role, as people using the task dialog are."""
		create_user(PROJECTS_USER, "Projects User")
		return self.set_user(PROJECTS_USER)

	def board(self, user="Administrator"):
		with self.set_user(user):
			data = get_project_task_list(self.project)
		return data, {row.name: row for row in data["tasks"]}

	def test_returns_the_project_tasks_with_their_top_parent(self):
		self.make_task("In another project", project=make_project({"project_name": "_Test Tasks Other"}).name)
		frappe.db.set_value("Task", self.child, "_assign", json.dumps(["test@example.com"]))

		data, rows = self.board()

		self.assertEqual(
			set(rows),
			{
				self.phase,
				self.stage,
				self.deep,
				self.child,
				self.loose,
				self.other_phase,
				self.other_child,
			},
		)
		self.assertEqual(rows[self.deep].top_parent, self.phase)
		self.assertEqual(rows[self.child].top_parent, self.phase)
		self.assertEqual(rows[self.other_child].top_parent, self.other_phase)
		self.assertIsNone(rows[self.loose].top_parent)
		self.assertIsNone(rows[self.phase].top_parent)

		self.assertEqual(rows[self.child].assigned_to, ["test@example.com"])
		self.assertEqual(rows[self.loose].assigned_to, [])
		self.assertNotIn("_assign", rows[self.child])
		self.assertNotIn("lft", rows[self.child])
		self.assertIn("assigned_to", data["fields"])
		self.assertNotIn("_assign", data["fields"])

		self.assertEqual(data["options"]["priority"], ["Low", "Medium", "High", "Urgent"])
		self.assertEqual(data["editable"], ["status", "priority"])
		self.assertTrue(data["can_create"])
		self.assertTrue(all(row.can_write for row in rows.values()))

	def test_shows_only_shared_tasks_and_no_hidden_parent(self):
		create_user(SHARED_USER, "Desk User")
		frappe.share.add_docshare("Project", self.project, user=user_id(SHARED_USER), read=1)
		frappe.share.add_docshare("Task", self.deep, user=user_id(SHARED_USER), read=1)
		frappe.share.add_docshare("Task", self.loose, user=user_id(SHARED_USER), read=1, write=1)
		frappe.share.add_docshare("Task", self.other_phase, user=user_id(SHARED_USER), read=1)
		frappe.share.add_docshare("Task", self.other_child, user=user_id(SHARED_USER), read=1)

		data, rows, task_loads = self.task_loads(SHARED_USER)

		self.assertEqual(set(rows), {self.deep, self.loose, self.other_phase, self.other_child})
		# Deep's top-level parent isn't shared
		self.assertIsNone(rows[self.deep].top_parent)
		self.assertEqual(rows[self.other_child].top_parent, self.other_phase)

		self.assertTrue(rows[self.loose].can_write)
		self.assertFalse(rows[self.deep].can_write)
		# decided once, not per task
		self.assertEqual(task_loads, 0)
		self.assertEqual(data["editable"], ["status", "priority"])
		self.assertFalse(data["can_create"])

	def task_loads(self, user):
		"""The tab's data for `user`, and the number of write checks that load their task, one query each."""
		with patch("frappe.has_permission", wraps=frappe.has_permission) as check:
			data, rows = self.board(user)
		loads = [
			call
			for call in check.call_args_list
			if call.args[:1] == ("Task",) and isinstance(call.kwargs.get("doc"), str)
		]
		return data, rows, len(loads)

	def make_own_tasks_only_writable(self):
		"""Projects Users write only their own tasks; returns one they made."""
		create_user(PROJECTS_USER, "Projects User")
		self.addCleanup(frappe.clear_cache, doctype="Task")
		setup_custom_perms("Task")
		frappe.db.set_value(
			"Custom DocPerm",
			{"parent": "Task", "role": "Projects User", "permlevel": 0, "if_owner": 0},
			"write",
			0,
		)
		frappe.get_doc(
			doctype="Custom DocPerm",
			parent="Task",
			parenttype="DocType",
			parentfield="permissions",
			role="Projects User",
			permlevel=0,
			if_owner=1,
			read=1,
			write=1,
		).insert()
		frappe.clear_cache(doctype="Task")
		with self.set_user(PROJECTS_USER):
			return self.make_task("Made by the user")

	def test_writes_only_own_tasks_where_the_role_says_so(self):
		own = self.make_own_tasks_only_writable()

		_, rows, task_loads = self.task_loads(PROJECTS_USER)

		self.assertEqual(task_loads, 0)
		self.assertTrue(rows[own].can_write)
		self.assertFalse(rows[self.loose].can_write)

	def test_writes_own_tasks_when_a_user_permission_applies_too(self):
		own = self.make_own_tasks_only_writable()
		add_user_permission("Project", self.project, user_id(PROJECTS_USER))

		_, rows, task_loads = self.task_loads(PROJECTS_USER)

		self.assertEqual(task_loads, 0)
		self.assertTrue(rows[own].can_write)
		self.assertFalse(rows[self.loose].can_write)

	def test_user_permissions_decide_write_access_as_on_each_task(self):
		for task_type in ("Design", "Build"):
			if not frappe.db.exists("Task Type", task_type):
				frappe.get_doc(doctype="Task Type", __newname=task_type).insert()
		create_user(PROJECTS_USER, "Projects User")
		user = user_id(PROJECTS_USER)
		add_user_permission("Task Type", "Design", user)
		frappe.db.set_value("Task", self.deep, "type", "Design")
		for task in (self.loose, self.child, self.other_child):
			frappe.db.set_value("Task", task, "type", "Build")
		# refused by the User Permission, visible through a share; one share writes
		frappe.share.add_docshare("Task", self.loose, user=user, read=1)
		frappe.share.add_docshare("Task", self.child, user=user, read=1, write=1)

		for strict in (0, 1):
			with self.subTest(strict=strict), self.change_settings(
				"System Settings", apply_strict_user_permissions=strict
			):
				_, rows, task_loads = self.task_loads(PROJECTS_USER)

				self.assertEqual(task_loads, 0)
				self.assertTrue(rows[self.deep].can_write)
				self.assertFalse(rows[self.loose].can_write)
				self.assertTrue(rows[self.child].can_write)
				self.assertNotIn(self.other_child, rows)
				with self.set_user(PROJECTS_USER):
					for name, row in rows.items():
						self.assertEqual(
							row.can_write, frappe.has_permission("Task", "write", doc=name), name
						)

	def test_loads_tasks_in_bulk_for_a_permission_hook(self):
		create_user(PROJECTS_USER, "Projects User")
		hook = "erpnext.projects.doctype.project.test_project_tasks.refuse_loose_task"

		with patch_hooks({"has_permission": {"Task": [hook]}}):
			_, rows, task_loads = self.task_loads(PROJECTS_USER)

		# the hook reads the subject, which a User Permission check wouldn't load
		self.assertEqual(task_loads, 0)
		self.assertFalse(rows[self.loose].can_write)
		self.assertTrue(rows[self.child].can_write)

	def test_refuses_a_project_the_user_cannot_read(self):
		create_user(SHARED_USER, "Desk User")
		with self.set_user(SHARED_USER):
			self.assertRaises(frappe.PermissionError, get_project_task_list, self.project)

	def test_leaves_out_fields_the_user_cannot_read_or_write(self):
		create_user(PROJECTS_USER, "Projects User")
		# runs after the rollback, to match the cached meta to the database
		self.addCleanup(frappe.clear_cache, doctype="Task")
		make_property_setter("Task", "priority", "permlevel", 1, "Int")
		frappe.clear_cache(doctype="Task")

		data, rows = self.board(PROJECTS_USER)
		self.assertNotIn("priority", data["fields"])
		self.assertNotIn("priority", data["options"])
		self.assertNotIn("priority", rows[self.loose])
		self.assertEqual(data["editable"], ["status"])

		# nor in a created task, though it is saved
		with self.set_user(PROJECTS_USER):
			task = create_task({"subject": "Made by a Projects User", "project": self.project})
		self.assertIsNone(task.priority)
		self.assertTrue(frappe.db.get_value("Task", task.name, "priority"))

		# readable at permlevel 1, still not writable
		add_permission("Task", "Projects User", permlevel=1)
		frappe.clear_cache(doctype="Task")

		data, rows = self.board(PROJECTS_USER)
		self.assertIn("priority", data["fields"])
		self.assertIn("priority", rows[self.loose])
		self.assertEqual(data["editable"], ["status"])

	def test_keeps_the_newest_tasks_at_the_limit(self):
		with patch.object(project_tasks, "TASK_LIMIT", 2):
			data, rows = self.board()

		# the two newest from setUp
		self.assertEqual(set(rows), {self.other_phase, self.other_child})

	def test_creates_a_task_and_assigns_it(self):
		with self.as_projects_user():
			task = create_task(
				# owner is ignored
				{
					"subject": "Made in the dialog",
					"project": self.project,
					"status": "Working",
					"priority": "High",
					"parent_task": self.phase,
					"owner": "someone@example.com",
				},
				["test@example.com"],
			)

		self.assertEqual(
			(task.project, task.status, task.priority, task.parent_task),
			(self.project, "Working", "High", self.phase),
		)
		self.assertEqual(task.owner, user_id(PROJECTS_USER))
		# as_dict() leaves out `_assign`
		self.assertEqual(
			frappe.parse_json(frappe.db.get_value("Task", task.name, "_assign")), ["test@example.com"]
		)

	def test_creates_subtasks_under_the_new_task(self):
		with self.as_projects_user():
			task = create_task(
				{"subject": "With subtasks", "project": self.project, "parent_task": self.phase},
				["test@example.com"],
				# blank lines are skipped
				subtasks=[" Count stock ", "", "  ", "Check UOMs"],
			)

		subtasks = frappe.get_all(
			"Task", filters={"parent_task": task.name}, fields=["subject", "project"], order_by="lft"
		)
		self.assertEqual(
			[(row.subject, row.project) for row in subtasks],
			[("Count stock", self.project), ("Check UOMs", self.project)],
		)
		self.assertTrue(task.is_group)
		self.assertEqual(task.parent_task, self.phase)
		# returned after the subtasks were added to its Depends On
		self.assertEqual(len(task.depends_on), 2)
		self.assertEqual(
			frappe.parse_json(frappe.db.get_value("Task", task.name, "_assign")), ["test@example.com"]
		)

	def test_creates_subtasks_with_their_own_fields_and_assignees(self):
		with self.as_projects_user():
			task = create_task(
				{"subject": "With detailed subtasks", "project": self.project},
				subtasks=[
					{
						"subject": " Count stock ",
						"description": "<p>Both stores</p>",
						"priority": "High",
						"exp_start_date": "2026-01-05",
						"exp_end_date": "2026-01-09",
						"assign_to": ["test@example.com"],
						# set by the parent, whatever the dialog sends
						"project": None,
						"parent_task": self.loose,
					},
					{"subject": "  "},
					"Check UOMs",
				],
			)

		rows = frappe.get_all(
			"Task",
			filters={"parent_task": task.name},
			fields=[
				"name",
				"subject",
				"description",
				"priority",
				"exp_start_date",
				"exp_end_date",
				"project",
			],
			order_by="lft",
		)
		self.assertEqual([row.subject for row in rows], ["Count stock", "Check UOMs"])
		count = rows[0]
		self.assertEqual(
			(count.description, count.priority, getdate(count.exp_start_date), getdate(count.exp_end_date)),
			("<p>Both stores</p>", "High", getdate("2026-01-05"), getdate("2026-01-09")),
		)
		self.assertEqual(count.project, self.project)
		self.assertEqual(
			frappe.parse_json(frappe.db.get_value("Task", count.name, "_assign")), ["test@example.com"]
		)
		self.assertFalse(frappe.db.get_value("Task", rows[1].name, "_assign"))

	def test_subtasks_take_the_parents_value_for_a_mandatory_field(self):
		department = frappe.get_all("Department", pluck="name", limit=2)
		make_property_setter("Task", "department", "reqd", 1, "Check")
		frappe.clear_cache(doctype="Task")

		task = create_task(
			{"subject": "With a mandatory field", "project": self.project, "department": department[0]},
			subtasks=["Inherits", {"subject": "Own value", "department": department[-1]}],
		)

		rows = frappe.get_all(
			"Task", filters={"parent_task": task.name}, fields=["subject", "department"], order_by="lft"
		)
		self.assertEqual(
			[(row.subject, row.department) for row in rows],
			[("Inherits", department[0]), ("Own value", department[-1])],
		)

	def test_refuses_more_subtasks_than_a_save_takes(self):
		with patch.object(project_tasks, "MAX_SUBTASKS", 2):
			self.assertRaises(
				frappe.ValidationError,
				create_task,
				{"subject": "Too many", "project": self.project},
				subtasks=["One", "Two", "Three"],
			)
			# blank lines don't count
			create_task({"subject": "Enough", "project": self.project}, subtasks=["One", " ", "Two"])
		self.assertFalse(frappe.db.exists("Task", {"subject": "Too many"}))

	def test_a_refused_subtask_leaves_nothing_behind(self):
		# the request rolls back on an error, which fails here if a step commits on its way
		frappe.db.savepoint("before_create_task")
		self.assertRaises(
			frappe.CharacterLengthExceededError,
			create_task,
			{"subject": "Half made", "project": self.project, "parent_task": self.loose},
			subtasks=["First subtask", "x" * 200],
		)
		frappe.db.rollback(save_point="before_create_task")

		for subject in ("Half made", "First subtask"):
			self.assertFalse(frappe.db.exists("Task", {"subject": subject}))
		self.assertFalse(frappe.db.get_value("Task", self.loose, "is_group"))

	def edited(self, task, **changes):
		# as the dialog sends it: the task as loaded, with its changes
		return frappe.as_json({**frappe.get_doc("Task", task).as_dict(), **changes})

	def test_adds_subtasks_when_editing_a_task(self):
		with self.as_projects_user():
			task = update_task(self.edited(self.loose, priority="High"), [" Count stock ", "", "Check UOMs"])

		self.assertEqual((task.priority, task.is_group), ("High", 1))
		self.assertEqual(
			frappe.get_all("Task", filters={"parent_task": self.loose}, pluck="subject", order_by="lft"),
			["Count stock", "Check UOMs"],
		)
		# returned after the subtasks were added to its Depends On
		self.assertEqual(len(task.depends_on), 2)

	def test_adds_no_subtasks_to_a_finished_task(self):
		done = self.make_task("Done", status="Completed")
		self.assertRaises(frappe.ValidationError, update_task, self.edited(done), ["Late subtask"])
		# an edit alone still saves
		self.assertEqual(update_task(self.edited(done, priority="High")).priority, "High")

	def test_creates_no_finished_task_with_subtasks(self):
		# a template task is saved as Template, whatever status it is sent with
		for subject, values in (
			("New Completed parent", {"status": "Completed"}),
			("New Cancelled parent", {"status": "Cancelled"}),
			("New template parent", {"is_template": 1}),
		):
			# the request rolls back on an error, which undoes the task's insert
			frappe.db.savepoint("before_create_task")
			self.assertRaisesRegex(
				frappe.ValidationError,
				"Subtasks can't be added",
				create_task,
				{"subject": subject, "project": self.project, **values},
				subtasks=["Open subtask"],
			)
			frappe.db.rollback(save_point="before_create_task")
			self.assertFalse(frappe.db.exists("Task", {"subject": subject}))
		self.assertFalse(frappe.db.exists("Task", {"subject": "Open subtask"}))
		# without subtasks it is created as before
		created = create_task({"subject": "Cancelled alone", "project": self.project, "status": "Cancelled"})
		self.assertEqual(created.status, "Cancelled")

	def test_checks_the_saved_status_of_a_task_the_user_cannot_set(self):
		cancelled = self.make_task("Cancelled, status hidden", status="Cancelled")
		self.addCleanup(frappe.clear_cache, doctype="Task")
		make_property_setter("Task", "status", "permlevel", 1, "Int")
		frappe.clear_cache(doctype="Task")
		# as the dialog sends it: without the status the user can't read
		task = frappe.parse_json(self.edited(cancelled))
		task.pop("status")

		frappe.db.savepoint("before_update_task")
		with self.as_projects_user():
			self.assertRaisesRegex(
				frappe.ValidationError, "Subtasks can't be added", update_task, task, ["Hidden status sub"]
			)
		frappe.db.rollback(save_point="before_update_task")

		self.assertFalse(frappe.db.exists("Task", {"subject": "Hidden status sub"}))
		self.assertEqual(frappe.db.get_value("Task", cancelled, ["status", "is_group"]), ("Cancelled", 0))

	def test_edits_only_a_saved_task_and_keeps_its_place_in_the_tree(self):
		saved = frappe.db.get_value("Task", self.loose, ["lft", "rgt"], as_dict=True)
		self.assertRaises(
			frappe.DoesNotExistError, update_task, {"doctype": "ToDo", "name": self.loose}, ["Stray"]
		)
		self.assertRaises(frappe.DoesNotExistError, update_task, {"doctype": "Task", "subject": "New"})
		# the sent name is shown escaped
		with self.assertRaises(frappe.DoesNotExistError) as refused:
			update_task({"doctype": "Task", "name": "<img src=x>"})
		self.assertNotIn("<img", str(refused.exception))

		update_task(self.edited(self.loose, priority="High", lft=1, rgt=2))
		self.assertEqual(frappe.db.get_value("Task", self.loose, ["lft", "rgt"], as_dict=True), saved)

	def test_refuses_a_filter_in_place_of_a_task_name(self):
		self.assertRaises(
			frappe.DoesNotExistError,
			update_task,
			{"doctype": "Task", "name": {"subject": "Loose"}, "priority": "High"},
		)
		self.assertRaises(
			frappe.ValidationError,
			create_task,
			{"subject": "Under a filter", "project": self.project, "parent_task": {"subject": "Loose"}},
		)
		self.assertFalse(frappe.db.get_value("Task", self.loose, "is_group"))
		self.assertFalse(frappe.db.exists("Task", {"subject": "Under a filter"}))

	def test_a_refused_subtask_leaves_the_edit_unsaved(self):
		before = frappe.db.get_value("Task", self.loose, ["priority", "is_group"], as_dict=True)
		frappe.db.savepoint("before_update_task")
		self.assertRaises(
			frappe.CharacterLengthExceededError,
			update_task,
			self.edited(self.loose, priority="High"),
			["First subtask", "x" * 200],
		)
		frappe.db.rollback(save_point="before_update_task")

		self.assertNotEqual(before.priority, "High")
		self.assertEqual(
			frappe.db.get_value("Task", self.loose, ["priority", "is_group"], as_dict=True), before
		)
		self.assertFalse(frappe.db.exists("Task", {"subject": "First subtask"}))

	def test_makes_an_ordinary_parent_task_a_group(self):
		task = create_task(
			{"subject": "Under a loose task", "project": self.project, "parent_task": self.loose}
		)

		self.assertEqual(task.parent_task, self.loose)
		self.assertTrue(frappe.db.get_value("Task", self.loose, "is_group"))

		# Task refuses an open task under a completed one
		done = self.make_task("Done", status="Completed")
		self.assertRaises(
			frappe.ValidationError,
			create_task,
			{"subject": "Under a done task", "project": self.project, "parent_task": done},
		)

	def test_names_the_parent_task_whose_end_date_is_passed(self):
		frappe.db.set_value("Task", self.phase, "exp_end_date", "2026-05-10")

		with self.assertRaisesRegex(frappe.exceptions.InvalidDates, "<strong>Phase</strong>"):
			create_task(
				{
					"subject": "Ends too late",
					"project": self.project,
					"parent_task": self.phase,
					"exp_start_date": "2026-05-01",
					"exp_end_date": "2026-05-20",
				}
			)

	def test_makes_a_group_only_of_a_task_the_user_can_edit(self):
		own = self.make_own_tasks_only_writable()

		with self.set_user(PROJECTS_USER):
			create_task({"subject": "Under my task", "project": self.project, "parent_task": own})
			self.assertRaises(
				frappe.PermissionError,
				create_task,
				{"subject": "Under another's task", "project": self.project, "parent_task": self.loose},
			)

		self.assertTrue(frappe.db.get_value("Task", own, "is_group"))
		self.assertFalse(frappe.db.get_value("Task", self.loose, "is_group"))

	def test_closes_the_assignments_of_a_finished_task(self):
		for status, todo_status in (("Completed", "Closed"), ("Cancelled", "Cancelled")):
			task = create_task(
				{"subject": f"{status} from the board", "status": status}, ["test@example.com"]
			)
			self.assertEqual(
				frappe.db.get_value(
					"ToDo", {"reference_type": "Task", "reference_name": task.name}, "status"
				),
				todo_status,
			)

	def test_assigns_a_task_whose_status_the_user_cannot_read(self):
		create_user(PROJECTS_USER, "Projects User")
		self.addCleanup(frappe.clear_cache, doctype="Task")
		make_property_setter("Task", "status", "permlevel", 1, "Int")
		frappe.clear_cache(doctype="Task")

		with self.set_user(PROJECTS_USER):
			assign_task(self.loose, ["test@example.com"])

		self.assertEqual(
			frappe.parse_json(frappe.db.get_value("Task", self.loose, "_assign")), ["test@example.com"]
		)

		# a user who can't read the task is still refused
		create_user(SHARED_USER, "Desk User")
		with self.set_user(SHARED_USER):
			self.assertRaises(frappe.PermissionError, assign_task, self.deep, ["test@example.com"])

	def test_refuses_an_assignee_the_assign_dialog_refuses(self):
		website_user = "tasks-board-website-user@example.com"
		if not frappe.db.exists("User", website_user):
			frappe.get_doc(
				doctype="User",
				email=website_user,
				first_name="Website",
				user_type="Website User",
				send_welcome_email=0,
			).insert()

		self.assertRaises(
			frappe.ValidationError, create_task, {"subject": "Assigned outside desk"}, [website_user]
		)
		self.assertFalse(frappe.db.exists("ToDo", {"allocated_to": website_user}))

	def test_keeps_what_the_opening_page_filled_in(self):
		# as from the "+" on an Issue's dashboard
		issue = frappe.get_doc(doctype="Issue", subject="Task from an issue").insert().name
		task = create_task(
			# system fields are ignored
			{"subject": "From an issue", "issue": issue, "lft": 999999, "name": "TASK-FROM-ISSUE"}
		)

		self.assertFalse(task.project)
		self.assertEqual(task.issue, issue)
		self.assertNotEqual(task.name, "TASK-FROM-ISSUE")
		self.assertNotEqual(task.lft, 999999)

	def test_refuses_a_user_who_cannot_create_tasks(self):
		create_user(SHARED_USER, "Desk User")
		frappe.share.add_docshare("Project", self.project, user=user_id(SHARED_USER), read=1)

		with self.set_user(SHARED_USER):
			self.assertRaises(
				frappe.PermissionError, create_task, {"subject": "Not allowed", "project": self.project}
			)
		self.assertFalse(frappe.db.exists("Task", {"subject": "Not allowed"}))
