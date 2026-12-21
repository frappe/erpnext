# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from unittest.mock import patch

import frappe
from frappe.tests.classes.context_managers import freeze_time
from frappe.utils import add_days, getdate, nowdate

from erpnext.projects.doctype.project.project import (
	create_kanban_board_if_not_exists,
	get_cost_center_name,
	get_users_for_project,
)
from erpnext.projects.doctype.project_template.test_project_template import make_project_template
from erpnext.projects.doctype.task.test_task import create_task
from erpnext.selling.doctype.sales_order.mapper import make_project as make_project_from_so
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.setup.doctype.holiday_list.test_holiday_list import make_holiday_list
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite


class TestProject(ERPNextTestSuite):
	def test_get_timeline_data_runs(self):
		# get_timeline_data groups Timesheet Detail by Date(from_time); the selected day key must be the
		# same grouped expression (UnixTimestamp(Date(from_time))) to be valid on Postgres.
		from erpnext.projects.doctype.project.project import get_timeline_data
		from erpnext.projects.doctype.timesheet.test_timesheet import make_timesheet
		from erpnext.setup.doctype.employee.test_employee import make_employee

		project = make_project({"project_name": "_Test Timeline Project", "company": "_Test Company"})
		emp = make_employee("test_timeline@example.com", company="_Test Company")
		make_timesheet(emp, simulate=True, project=project.name)

		data = get_timeline_data("Project", project.name)
		self.assertIsInstance(data, dict)
		self.assertGreaterEqual(sum(data.values()), 1)

	def test_project_total_costing_and_billing_amount(self):
		from erpnext.projects.doctype.timesheet.test_timesheet import make_timesheet, patch_usd_rate
		from erpnext.setup.doctype.employee.test_employee import make_employee

		project_name = "Test Project Costing"
		employee = make_employee("employee@frappe.io", company="_Test Company")
		project = make_project({"project_name": project_name})
		with patch_usd_rate(80):
			timesheet = make_timesheet(
				employee=employee,
				is_billable=1,
				currency="USD",
				timesheet_currency="USD",
				project=project.name,
				simulate=True,
				exchange_rate=80,
			)
		timesheet.reload()
		project.reload()
		# 2 hours at 20 INR, logged as 0.25 USD a hour at 80
		self.assertEqual(project.total_costing_amount, 40)
		self.assertEqual(project.total_billable_amount, timesheet.base_total_billable_amount)

	def test_project_with_template_having_no_parent_and_depend_tasks(self):
		project_name = "Test Project with Template - No Parent and Dependend Tasks"
		frappe.db.delete("Task", {"project": project_name})
		frappe.delete_doc("Project", project_name)

		task1 = task_exists("Test Template Task with No Parent and Dependency")
		if not task1:
			task1 = create_task(
				subject="Test Template Task with No Parent and Dependency",
				is_template=1,
				begin=5,
				duration=3,
				priority="High",
			)

		template = make_project_template("Test Project Template - No Parent and Dependend Tasks", [task1])
		project = get_project(project_name, template)
		tasks = frappe.get_all(
			"Task",
			["subject", "exp_end_date", "depends_on_tasks", "priority"],
			dict(project=project.name),
			order_by="creation asc",
		)

		self.assertEqual(tasks[0].priority, "High")
		self.assertEqual(tasks[0].subject, "Test Template Task with No Parent and Dependency")
		self.assertEqual(getdate(tasks[0].exp_end_date), calculate_end_date(project, 5, 3))
		self.assertEqual(len(tasks), 1)

	def test_project_template_having_parent_child_tasks(self):
		project_name = "Test Project with Template - Tasks with Parent-Child Relation"

		if frappe.db.get_value("Project", {"project_name": project_name}, "name"):
			project_name = frappe.db.get_value("Project", {"project_name": project_name}, "name")

		frappe.db.delete("Task", {"project": project_name})
		frappe.delete_doc("Project", project_name)

		task1 = task_exists("Test Template Task Parent")
		if not task1:
			task1 = create_task(
				subject="Test Template Task Parent", is_group=1, is_template=1, begin=1, duration=10
			)

		task2 = task_exists("Test Template Task Child 1")
		if not task2:
			task2 = create_task(
				subject="Test Template Task Child 1",
				parent_task=task1.name,
				is_template=1,
				begin=1,
				duration=3,
			)

		task3 = task_exists("Test Template Task Child 2")
		if not task3:
			task3 = create_task(
				subject="Test Template Task Child 2",
				parent_task=task1.name,
				is_template=1,
				begin=2,
				duration=3,
			)

		template = make_project_template(
			"Test Project Template  - Tasks with Parent-Child Relation", [task1, task2, task3]
		)
		project = get_project(project_name, template)
		tasks = frappe.get_all(
			"Task",
			["subject", "exp_end_date", "depends_on_tasks", "name", "parent_task"],
			dict(project=project.name),
			order_by="creation asc",
		)

		self.assertEqual(tasks[0].subject, "Test Template Task Parent")
		self.assertEqual(getdate(tasks[0].exp_end_date), calculate_end_date(project, 1, 10))

		self.assertEqual(tasks[1].subject, "Test Template Task Child 1")
		self.assertEqual(getdate(tasks[1].exp_end_date), calculate_end_date(project, 1, 3))
		self.assertEqual(tasks[1].parent_task, tasks[0].name)

		self.assertEqual(tasks[2].subject, "Test Template Task Child 2")
		self.assertEqual(getdate(tasks[2].exp_end_date), calculate_end_date(project, 2, 3))
		self.assertEqual(tasks[2].parent_task, tasks[0].name)

		self.assertEqual(len(tasks), 3)

	def test_project_template_having_dependent_tasks(self):
		project_name = "Test Project with Template - Dependent Tasks"
		frappe.db.delete("Task", {"project": project_name})
		frappe.delete_doc("Project", project_name)

		task1 = task_exists("Test Template Task for Dependency")
		if not task1:
			task1 = create_task(
				subject="Test Template Task for Dependency", is_template=1, begin=3, duration=1
			)

		task2 = task_exists("Test Template Task with Dependency")
		if not task2:
			task2 = create_task(
				subject="Test Template Task with Dependency",
				depends_on=task1.name,
				is_template=1,
				begin=2,
				duration=2,
			)

		template = make_project_template("Test Project with Template - Dependent Tasks", [task1, task2])
		project = get_project(project_name, template)
		tasks = frappe.get_all(
			"Task",
			["subject", "exp_end_date", "depends_on_tasks", "name"],
			dict(project=project.name),
			order_by="creation asc",
		)

		self.assertEqual(tasks[1].subject, "Test Template Task with Dependency")
		self.assertEqual(getdate(tasks[1].exp_end_date), calculate_end_date(project, 2, 2))
		self.assertGreaterEqual(tasks[1].depends_on_tasks.find(tasks[0].name), 0)

		self.assertEqual(tasks[0].subject, "Test Template Task for Dependency")
		self.assertEqual(getdate(tasks[0].exp_end_date), calculate_end_date(project, 3, 1))

		self.assertEqual(len(tasks), 2)

	def test_project_from_template_without_holiday_list(self):
		template = make_project_template("_Test Template Without Holiday List")
		self.assertFalse(frappe.db.get_value("Company", "Wind Power LLC", "default_holiday_list"))

		project = frappe.get_doc(
			doctype="Project",
			project_name=f"_Test Template Without Holiday List {frappe.generate_hash(length=6)}",
			project_template=template.name,
			expected_start_date=nowdate(),
			company="Wind Power LLC",
		).insert()

		self.assertEqual(frappe.db.count("Task", {"project": project.name}), len(template.tasks))

	def test_template_task_copies_expected_time_and_milestone(self):
		template_task = create_task(
			subject="_Test Template Milestone Task", is_template=1, begin=0, duration=2, save=False
		)
		template_task.expected_time = 8
		template_task.is_milestone = 1
		template_task.save()
		template = make_project_template("_Test Template With Milestone", [template_task])

		project = get_project("_Test Project With Milestone", template)

		task = frappe.get_value(
			"Task", {"project": project.name}, ["expected_time", "is_milestone"], as_dict=True
		)
		self.assertEqual(task.expected_time, 8)
		self.assertEqual(task.is_milestone, 1)

	def test_holiday_under_child_task_extends_its_groups(self):
		start_date = getdate(nowdate())
		holiday_list = make_holiday_list(
			"_Test Holiday Under Child Task",
			from_date=start_date,
			to_date=add_days(start_date, 30),
			holiday_dates=[{"holiday_date": add_days(start_date, 2), "description": "Child start"}],
		)
		outer_group = create_task(
			subject="_Test Template Outer Group", is_template=1, is_group=1, begin=0, duration=4
		)
		inner_group = create_task(
			subject="_Test Template Inner Group",
			is_template=1,
			is_group=1,
			begin=1,
			duration=3,
			parent_task=outer_group.name,
		)
		child = create_task(
			subject="_Test Template Child Under Holiday",
			is_template=1,
			begin=2,
			duration=2,
			parent_task=inner_group.name,
		)
		template = make_project_template(
			"_Test Template With Holiday Under Child", [child, inner_group, outer_group]
		)

		project = frappe.get_doc(
			doctype="Project",
			project_name=f"_Test Holiday Under Child {frappe.generate_hash(length=6)}",
			project_template=template.name,
			expected_start_date=start_date,
			holiday_list=holiday_list.name,
			company="_Test Company",
		).insert()

		end_dates = {
			task.template_task: getdate(task.exp_end_date)
			for task in frappe.get_all(
				"Task", filters={"project": project.name}, fields=["template_task", "exp_end_date"]
			)
		}
		self.assertEqual(end_dates[child.name], add_days(start_date, 5))
		self.assertEqual(end_dates[inner_group.name], add_days(start_date, 5))
		self.assertEqual(end_dates[outer_group.name], add_days(start_date, 5))

	def test_holiday_on_template_task_moves_its_dependent(self):
		start_date = getdate(nowdate())
		holiday_list = make_holiday_list(
			"_Test Holiday On Project Start",
			from_date=start_date,
			to_date=add_days(start_date, 30),
			holiday_dates=[{"holiday_date": start_date, "description": "Project start"}],
		)
		task_a = create_task(
			subject="_Test Template Task Moved By Holiday", is_template=1, begin=0, duration=2
		)
		task_b = create_task(
			subject="_Test Template Task After Holiday Task",
			depends_on=task_a.name,
			is_template=1,
			begin=3,
			duration=1,
		)
		template = make_project_template("_Test Template With Holiday Dependency", [task_a, task_b])

		project = frappe.get_doc(
			doctype="Project",
			project_name=f"_Test Template With Holiday Dependency {frappe.generate_hash(length=6)}",
			project_template=template.name,
			expected_start_date=start_date,
			holiday_list=holiday_list.name,
			company="_Test Company",
		).insert()

		dates = {
			task.template_task: (getdate(task.exp_start_date), getdate(task.exp_end_date))
			for task in frappe.get_all(
				"Task",
				filters={"project": project.name},
				fields=["template_task", "exp_start_date", "exp_end_date"],
			)
		}
		self.assertEqual(dates[task_a.name], (add_days(start_date, 1), add_days(start_date, 3)))
		self.assertEqual(dates[task_b.name], (add_days(start_date, 4), add_days(start_date, 5)))

	def test_child_task_dependency_does_not_move_its_group(self):
		start_date = getdate("2027-01-04")
		group = create_task(subject="_Test Template Section", is_template=1, is_group=1, begin=0, duration=10)
		step_1 = create_task(
			subject="_Test Template Section Step 1",
			is_template=1,
			begin=0,
			duration=3,
			parent_task=group.name,
		)
		step_2 = create_task(
			subject="_Test Template Section Step 2",
			is_template=1,
			begin=4,
			duration=3,
			parent_task=group.name,
			depends_on=step_1.name,
		)
		template = make_project_template("_Test Template Section With Steps", [group, step_1, step_2])

		project = frappe.get_doc(
			doctype="Project",
			project_name=f"_Test Template Section With Steps {frappe.generate_hash(length=6)}",
			project_template=template.name,
			expected_start_date=start_date,
			company="Wind Power LLC",
		).insert()

		group_dates = frappe.get_value(
			"Task", {"project": project.name, "template_task": group.name}, ["exp_start_date", "exp_end_date"]
		)
		self.assertEqual(getdate(group_dates[0]), start_date)
		self.assertEqual(getdate(group_dates[1]), add_days(start_date, 10))

	def test_nested_group_after_its_child_keeps_its_dependency(self):
		start_date = getdate("2027-01-04")
		root = create_task(subject="_Test Template Root", is_template=1, is_group=1, begin=0, duration=20)
		phase_1 = create_task(
			subject="_Test Template Phase 1", is_template=1, begin=0, duration=3, parent_task=root.name
		)
		phase_2 = create_task(
			subject="_Test Template Phase 2",
			is_template=1,
			is_group=1,
			begin=4,
			duration=10,
			parent_task=root.name,
			depends_on=phase_1.name,
		)
		work = create_task(
			subject="_Test Template Phase 2 Work",
			is_template=1,
			begin=4,
			duration=3,
			parent_task=phase_2.name,
		)
		template = make_project_template("_Test Template Nested Group Last", [root, phase_1, work, phase_2])

		project = frappe.get_doc(
			doctype="Project",
			project_name=f"_Test Template Nested Group Last {frappe.generate_hash(length=6)}",
			project_template=template.name,
			expected_start_date=start_date,
			company="Wind Power LLC",
		).insert()

		tasks = {
			task.template_task: task
			for task in frappe.get_all(
				"Task",
				filters={"project": project.name},
				fields=["name", "template_task", "exp_start_date"],
			)
		}
		phase_2_depends_on = frappe.get_all(
			"Task Depends On", {"parent": tasks[phase_2.name].name}, pluck="task"
		)
		self.assertIn(tasks[phase_1.name].name, phase_2_depends_on)
		self.assertEqual(getdate(tasks[root.name].exp_start_date), start_date)

	def test_deleted_template_tasks_are_not_recreated_on_save(self):
		template = make_project_template("_Test Template Tasks Not Recreated")
		project = get_project(
			f"_Test Template Tasks Not Recreated {frappe.generate_hash(length=6)}", template
		)
		for task in frappe.get_all("Task", filters={"project": project.name}, pluck="name"):
			frappe.delete_doc("Task", task)

		project.reload()
		project.save()

		self.assertFalse(frappe.db.exists("Task", {"project": project.name}))

	def test_project_linking_with_sales_order(self):
		so = make_sales_order()
		project = make_project_from_so(so.name)

		project.save()
		self.assertEqual(project.sales_order, so.name)

		so.reload()
		self.assertEqual(so.project, project.name)

		project.delete()

		so.reload()
		self.assertFalse(so.project)

	def test_project_from_sales_order_has_its_sales_amount(self):
		so = make_sales_order()
		project = make_project_from_so(so.name).insert()

		self.assertEqual(project.total_sales_amount, so.base_net_total)
		self.assertEqual(
			frappe.db.get_value("Project", project.name, "total_sales_amount"), so.base_net_total
		)

	def test_sales_order_link_is_not_overwritten_by_second_project(self):
		so = make_sales_order()

		first_project = make_project_from_so(so.name).save()
		so.reload()
		self.assertEqual(so.project, first_project.name)

		# A second project for the same sales order must not steal the link.
		second_project = frappe.get_doc(
			doctype="Project",
			project_name="Second project for same sales order",
			company=so.company,
			sales_order=so.name,
		).insert()
		self.assertEqual(second_project.sales_order, so.name)

		so.reload()
		self.assertEqual(so.project, first_project.name)

	def test_project_with_template_tasks_having_common_name(self):
		# Step - 1: Create Template Parent Tasks
		template_parent_task1 = create_task(subject="Parent Task - 1", is_template=1, is_group=1)
		template_parent_task2 = create_task(subject="Parent Task - 2", is_template=1, is_group=1)
		template_parent_task3 = create_task(subject="Parent Task - 1", is_template=1, is_group=1)

		# Step - 2: Create Template Child Tasks
		template_task1 = create_task(
			subject="Task - 1", is_template=1, parent_task=template_parent_task1.name
		)
		template_task2 = create_task(
			subject="Task - 2", is_template=1, parent_task=template_parent_task2.name
		)
		template_task3 = create_task(
			subject="Task - 1", is_template=1, parent_task=template_parent_task3.name
		)

		# Step - 3: Create Project Template
		template_tasks = [
			template_parent_task1,
			template_task1,
			template_parent_task2,
			template_task2,
			template_parent_task3,
			template_task3,
		]
		project_template = make_project_template("Project template with common Task Subject", template_tasks)

		# Step - 4: Create Project against the Project Template
		project = get_project("Project with common Task Subject", project_template)
		project_tasks = frappe.get_all(
			"Task", {"project": project.name}, ["subject", "parent_task", "is_group"]
		)

		# Test - 1: No. of Project Tasks should be equal to No. of Template Tasks
		self.assertEqual(len(project_tasks), len(template_tasks))

		# Test - 2: All child Project Tasks should have Parent Task linked
		for pt in project_tasks:
			if not pt.is_group:
				self.assertIsNotNone(pt.parent_task)

	def test_project_having_no_tasks_complete(self):
		project_name = "Test Project - No Tasks Completion"
		frappe.db.delete("Task", {"project": project_name})
		frappe.delete_doc("Project", project_name)

		project = frappe.get_doc(
			{
				"doctype": "Project",
				"project_name": project_name,
				"status": "Open",
				"expected_start_date": nowdate(),
				"company": "_Test Company",
			}
		).insert()

		tasks = frappe.get_all(
			"Task",
			["subject", "exp_end_date", "depends_on_tasks", "name", "parent_task"],
			dict(project=project.name),
			order_by="creation asc",
		)

		self.assertEqual(project.status, "Open")
		self.assertEqual(len(tasks), 0)
		project.status = "Completed"
		project.save()
		self.assertEqual(project.status, "Completed")

	def _project_with_tasks(self, method, count):
		name = f"_Test PercentComplete {frappe.generate_hash(length=8)}"
		project = frappe.get_doc(
			{
				"doctype": "Project",
				"project_name": name,
				"status": "Open",
				"percent_complete_method": method,
				"company": "_Test Company",
				"expected_start_date": nowdate(),
			}
		).insert()
		task_names = []
		for i in range(count):
			task = frappe.get_doc(
				{
					"doctype": "Task",
					"subject": f"{name} Task {i}",
					"project": project.name,
					"status": "Open",
					"exp_start_date": nowdate(),
					"exp_end_date": nowdate(),
				}
			).insert()
			task_names.append(task.name)
		return project, task_names

	def test_percent_complete_by_task_completion(self):
		project, tasks = self._project_with_tasks("Task Completion", 4)

		frappe.db.set_value("Task", tasks[0], "status", "Completed")
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 25)  # 1 of 4

		for task in tasks:
			frappe.db.set_value("Task", task, "status", "Completed")
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 100)
		self.assertEqual(project.status, "Completed")  # 100% flips status to Completed

		# reopening a task drops below 100% and flips status back to Open
		frappe.db.set_value("Task", tasks[0], "status", "Open")
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 75)
		self.assertEqual(project.status, "Open")

		# a Cancelled project keeps its status regardless of completion
		project.status = "Cancelled"
		for task in tasks:
			frappe.db.set_value("Task", task, "status", "Completed")
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 100)
		self.assertEqual(project.status, "Cancelled")

	def test_on_hold_project_keeps_status(self):
		project, tasks = self._project_with_tasks("Task Completion", 4)

		# an On hold project is not auto-flipped to Completed even at 100%
		project.status = "On hold"
		for task in tasks:
			frappe.db.set_value("Task", task, "status", "Completed")
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 100)
		self.assertEqual(project.status, "On hold")

		# nor auto-flipped back to Open when below 100%
		frappe.db.set_value("Task", tasks[0], "status", "Open")
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 75)
		self.assertEqual(project.status, "On hold")

	def test_percent_complete_manual(self):
		project, tasks = self._project_with_tasks("Manual", 2)

		# manual value is preserved on save, even with linked tasks
		project.percent_complete = 42
		project.save()
		self.assertEqual(project.percent_complete, 42)

		# task updates do not overwrite the manual value
		frappe.db.set_value("Task", tasks[0], "status", "Completed")
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 42)

		# out-of-range values are rejected
		project.percent_complete = 150
		self.assertRaises(frappe.ValidationError, project.save)
		project.reload()

		project.percent_complete = -10
		self.assertRaises(frappe.ValidationError, project.save)
		project.reload()

		# Completed status forces 100 regardless of the manual value
		project.percent_complete = 42
		project.status = "Completed"
		project.save()
		self.assertEqual(project.percent_complete, 100)

	def test_percent_complete_by_task_progress(self):
		project, tasks = self._project_with_tasks("Task Progress", 2)

		frappe.db.set_value("Task", tasks[0], "progress", 50)
		frappe.db.set_value("Task", tasks[1], "progress", 100)
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 75)  # (50 + 100) / 2

	def test_percent_complete_by_task_weight(self):
		project, tasks = self._project_with_tasks("Task Weight", 2)

		frappe.db.set_value("Task", tasks[0], {"progress": 100, "task_weight": 3})
		frappe.db.set_value("Task", tasks[1], {"progress": 0, "task_weight": 1})
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 75)  # 100 * 3/4 + 0 * 1/4

	def test_percent_complete_counts_cancelled_tasks_and_zero_weights(self):
		for method in ("Task Progress", "Task Weight"):
			project, tasks = self._project_with_tasks(method, 2)
			frappe.db.set_value("Task", tasks[0], {"status": "Completed", "progress": 100})
			project.update_percent_complete()
			self.assertEqual(project.percent_complete, 50)

			frappe.db.set_value("Task", tasks[1], "status", "Cancelled")
			project.update_percent_complete()
			self.assertEqual(project.percent_complete, 100)
			self.assertEqual(project.status, "Completed")

	def test_unfinished_task_does_not_round_project_to_completed(self):
		project, tasks = self._project_with_tasks("Task Progress", 3)
		frappe.db.set_value("Task", tasks[0], "status", "Completed")
		frappe.db.set_value("Task", tasks[1], "status", "Completed")
		frappe.db.set_value("Task", tasks[2], {"status": "Working", "progress": 99.99})
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 99.99)  # 99.9967 is not rounded up to 100
		self.assertEqual(project.status, "Open")

		project, tasks = self._project_with_tasks("Task Weight", 2)
		frappe.db.set_value("Task", tasks[0], {"status": "Completed", "task_weight": 1000})
		frappe.db.set_value("Task", tasks[1], {"status": "Working", "progress": 50, "task_weight": 0.01})
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 99.99)  # 99.9995
		self.assertEqual(project.status, "Open")

		# 99.9999999 even at six decimals, but the small task is still Working
		frappe.db.set_value("Task", tasks[1], "progress", 99.99)
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 99.99)
		self.assertEqual(project.status, "Open")

		frappe.db.set_value("Task", tasks[1], "status", "Completed")
		project.update_percent_complete()
		self.assertEqual(project.percent_complete, 100)
		self.assertEqual(project.status, "Completed")

	def test_tasks_tab_sorts_priority_and_status_by_their_options(self):
		from erpnext.projects.doctype.project.project import get_project_tasks

		project = make_project({"project_name": "_Test Task Sorting"}).name
		for subject, priority, status in (
			("Low", "Low", "Completed"),
			("Urgent", "Urgent", "Open"),
			("None", None, "Working"),
			("High", "High", "Pending Review"),
		):
			task = frappe.get_doc(
				doctype="Task", subject=subject, project=project, priority=priority, status=status
			).insert()
			# a new task gets the first option; older or imported ones can have none
			if not priority:
				task.db_set("priority", None)

		def subjects(**sort):
			return [task.subject for task in get_project_tasks(project, **sort)]

		self.assertEqual(subjects(sort_by="priority", sort_order="desc"), ["Urgent", "High", "Low", "None"])
		self.assertEqual(subjects(sort_by="priority", sort_order="asc"), ["Low", "High", "Urgent", "None"])
		self.assertEqual(subjects(sort_by="status", sort_order="asc"), ["Urgent", "None", "High", "Low"])
		self.assertEqual(subjects(), ["Low", "Urgent", "None", "High"])
		self.assertEqual(len(get_project_tasks(project, sort_by="expected_time")), 4)
		self.assertRaises(frappe.ValidationError, get_project_tasks, project, sort_by="_assign")
		self.assertRaises(frappe.ValidationError, get_project_tasks, project, sort_by="subject; drop")

	def test_completed_status_is_refused_until_tasks_are_done(self):
		project, tasks = self._project_with_tasks("Task Progress", 1)
		project.status = "Completed"
		self.assertRaises(frappe.ValidationError, project.save)

		frappe.db.set_value("Task", tasks[0], "status", "Completed")
		project.reload()
		project.status = "Completed"
		project.save()
		self.assertEqual(project.percent_complete, 100)

	def test_create_duplicate_project_copies_tasks(self):
		from erpnext.projects.doctype.project.project import create_duplicate_project

		source, tasks = self._project_with_tasks("Task Completion", 2)
		new_name = f"{source.project_name} Copy"

		create_duplicate_project(frappe.as_json(source.as_dict()), new_name)

		# Project is named by series, so look the copy up by its project_name
		new_project = frappe.db.get_value("Project", {"project_name": new_name})
		self.assertTrue(new_project)
		copied_tasks = frappe.get_all("Task", filters={"project": new_project})
		self.assertEqual(len(copied_tasks), len(tasks))

	def test_create_duplicate_project_links_tasks_to_their_copies(self):
		from erpnext.projects.doctype.project.project import create_duplicate_project

		source, _ = self._project_with_tasks("Task Completion", 0)
		group = frappe.get_doc(doctype="Task", subject="Phase 1", project=source.name, is_group=1).insert()
		design = frappe.get_doc(
			doctype="Task", subject="Design", project=source.name, parent_task=group.name
		).insert()
		build = frappe.get_doc(
			doctype="Task",
			subject="Build",
			project=source.name,
			parent_task=group.name,
			depends_on=[{"task": design.name}],
		).insert()

		create_duplicate_project(frappe.as_json(source.as_dict()), f"{source.project_name} Copy")

		copy = frappe.db.get_value("Project", {"project_name": f"{source.project_name} Copy"})
		copied_tasks = frappe.get_all(
			"Task", filters={"project": copy}, fields=["name", "subject", "parent_task", "depends_on_tasks"]
		)
		copied = {task.subject: task.name for task in copied_tasks}
		links = {
			link
			for task in copied_tasks
			for link in [task.parent_task, *(task.depends_on_tasks or "").split(",")]
			if link
		}
		self.assertEqual(len(copied_tasks), 3)
		self.assertFalse(links & {group.name, design.name, build.name})
		self.assertEqual(
			set(frappe.get_all("Task Depends On", filters={"parent": copied["Phase 1"]}, pluck="task")),
			{copied["Design"], copied["Build"]},
		)

	def test_create_duplicate_project_detaches_parents_outside_the_project(self):
		from erpnext.projects.doctype.project.project import create_duplicate_project

		source, _ = self._project_with_tasks("Task Completion", 0)
		other, _ = self._project_with_tasks("Task Completion", 0)
		outside_group = frappe.get_doc(
			doctype="Task", subject="Other phase", project=other.name, is_group=1
		).insert()
		moved = frappe.get_doc(doctype="Task", subject="Moved", project=source.name).insert()
		frappe.db.set_value("Task", moved.name, "parent_task", outside_group.name)

		create_duplicate_project(frappe.as_json(source.as_dict()), f"{source.project_name} Copy")

		copy = frappe.db.get_value("Project", {"project_name": f"{source.project_name} Copy"})
		self.assertEqual(frappe.get_all("Task", filters={"project": copy}, pluck="parent_task"), [None])

	def test_create_duplicate_project_rejects_same_name(self):
		from erpnext.projects.doctype.project.project import create_duplicate_project

		source, _ = self._project_with_tasks("Task Completion", 1)
		self.assertRaises(
			frappe.ValidationError,
			create_duplicate_project,
			frappe.as_json(source.as_dict()),
			source.name,
		)

	def test_set_project_status_updates_project_and_tasks(self):
		from erpnext.projects.doctype.project.project import set_project_status

		project, tasks = self._project_with_tasks("Task Completion", 2)

		set_project_status(project.name, "Cancelled")

		self.assertEqual(frappe.db.get_value("Project", project.name, "status"), "Cancelled")
		for task in tasks:
			self.assertEqual(frappe.db.get_value("Task", task, "status"), "Cancelled")

	def test_set_project_status_completes_tasks_in_dependency_order(self):
		from erpnext.projects.doctype.project.project import set_project_status

		project, tasks = self._project_with_tasks("Task Progress", 2)
		dependent = frappe.get_doc("Task", tasks[1])
		dependent.append("depends_on", {"task": tasks[0]})
		dependent.save()

		set_project_status(project.name, "Completed")

		self.assertEqual(frappe.db.get_value("Project", project.name, "status"), "Completed")
		for task in tasks:
			self.assertEqual(frappe.db.get_value("Task", task, ["status", "progress"]), ("Completed", 100))

	def test_set_project_status_by_projects_manager(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.projects.doctype.project.project import set_project_status

		project, tasks = self._project_with_tasks("Task Completion", 1)
		user = create_user("projects-manager-only@example.com", "Projects Manager")

		with self.set_user(user.name):
			set_project_status(project.name, "Cancelled")

		self.assertEqual(frappe.db.get_value("Task", tasks[0], "status"), "Cancelled")

	def test_set_project_status_by_projects_manager_reschedules_dependent_task(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.projects.doctype.project.project import set_project_status

		project, tasks = self._project_with_tasks("Task Completion", 2)
		frappe.db.set_value("Task", tasks[0], "exp_end_date", add_days(nowdate(), 5))
		dependent = frappe.get_doc("Task", tasks[1])
		dependent.append("depends_on", {"task": tasks[0]})
		dependent.save()
		user = create_user("projects-manager-only@example.com", "Projects Manager")

		with self.set_user(user.name):
			set_project_status(project.name, "Cancelled")

		self.assertEqual(frappe.db.get_value("Task", tasks[1], "status"), "Cancelled")

	def test_set_project_status_keeps_dependent_task_dates(self):
		from erpnext.projects.doctype.project.project import set_project_status

		project, tasks = self._project_with_tasks("Task Completion", 2)
		frappe.db.set_value("Task", tasks[0], "exp_end_date", add_days(nowdate(), 5))
		dependent = frappe.get_doc("Task", tasks[1])
		dependent.append("depends_on", {"task": tasks[0]})
		dependent.save()
		planned = frappe.db.get_value("Task", tasks[1], ["exp_start_date", "exp_end_date"])

		set_project_status(project.name, "Completed")

		self.assertEqual(frappe.db.get_value("Task", tasks[1], ["exp_start_date", "exp_end_date"]), planned)

	def test_set_project_status_rejects_invalid_status(self):
		from erpnext.projects.doctype.project.project import set_project_status

		project, _ = self._project_with_tasks("Task Completion", 1)
		self.assertRaises(frappe.ValidationError, set_project_status, project.name, "Open")

	def _progress_project(self, **settings):
		project = frappe.get_doc(
			doctype="Project",
			project_name=f"_Test Progress {frappe.generate_hash(length=8)}",
			company="_Test Company",
			collect_progress=1,
			subject="Progress",
			message="Reply with your progress",
			**settings,
		)
		project.append("users", {"user": "test@example.com", "welcome_email_sent": 1})
		return project.insert()

	def test_hourly_reminder_is_sent_only_within_the_time_window(self):
		from erpnext.projects.doctype.project.project import hourly_reminder

		project = self._progress_project(frequency="Hourly", from_time="14:00:00", to_time="18:00:00")
		for time, updates in (("10:00:00", 0), ("15:00:00", 1)):
			with freeze_time(f"2026-01-05 {time}"), patch("frappe.sendmail"):
				hourly_reminder()
			self.assertEqual(frappe.db.count("Project Update", {"project": project.name}), updates)

	def test_twice_daily_reminder_waits_for_the_second_time(self):
		from erpnext.projects.doctype.project.project import twice_daily_reminder

		project = self._progress_project(
			frequency="Twice Daily", first_email="09:00:00", second_email="17:00:00"
		)
		for time, updates in (("10:00:00", 1), ("11:00:00", 1), ("17:30:00", 2)):
			with freeze_time(f"2026-01-05 {time}"), patch("frappe.sendmail"):
				twice_daily_reminder()
			self.assertEqual(frappe.db.count("Project Update", {"project": project.name}), updates)

	def test_twice_daily_reminder_sends_both_overdue_updates(self):
		from erpnext.projects.doctype.project.project import twice_daily_reminder

		project = self._progress_project(
			frequency="Twice Daily", first_email="22:10:00", second_email="22:40:00"
		)
		with freeze_time("2026-01-05 23:00:00"), patch("frappe.sendmail") as sendmail:
			twice_daily_reminder()

		self.assertEqual(frappe.db.count("Project Update", {"project": project.name}), 2)
		self.assertEqual(sendmail.call_count, 2)

	def test_costing_rollup_from_sales_documents(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.projects.doctype.project.project import update_costing_and_billing
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		project = make_project({"project_name": f"_Test Costing Rollup {frappe.generate_hash(length=6)}"})

		sales_order = make_sales_order(do_not_save=True)
		sales_order.project = project.name
		sales_order.insert()
		sales_order.submit()

		sales_invoice = create_sales_invoice(do_not_submit=True)
		sales_invoice.project = project.name
		sales_invoice.submit()

		update_costing_and_billing(project.name)
		project.reload()

		self.assertEqual(project.total_sales_amount, sales_order.base_net_total)
		self.assertEqual(project.total_billed_amount, sales_invoice.base_net_total)
		# with no costing/purchase/material expense, gross margin is the billed amount in full
		self.assertEqual(project.gross_margin, sales_invoice.base_net_total)
		self.assertEqual(project.per_gross_margin, 100)

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"sales_update_frequency": "Each Transaction", "allow_multiple_items": 1}
	)
	def test_sales_amount_follows_sales_order_row_project(self):
		"""Each Sales Order row counts for its own project. A row with an empty or cleared project
		counts for the order's project."""
		header, row, row_only = (
			make_project({"project_name": f"_Test SO Row Project {frappe.generate_hash(length=6)}"})
			for _ in range(3)
		)

		def order_row(rate, project):
			return {
				"item_code": "_Test Item",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"rate": rate,
				"project": project,
			}

		order = make_sales_order(
			item_list=[order_row(3000, header.name), order_row(2000, row.name), order_row(1000, "")],
			do_not_save=True,
		)
		order.project = header.name
		order.insert()
		order.submit()
		make_sales_order(item_list=[order_row(4000, row_only.name)])

		def sales_amount(project):
			return frappe.db.get_value("Project", project.name, "total_sales_amount")

		self.assertEqual(sales_amount(header), 4000)
		self.assertEqual(sales_amount(row), 2000)
		self.assertEqual(sales_amount(row_only), 4000)

		order.cancel()
		self.assertEqual(sales_amount(header), 0)
		self.assertEqual(sales_amount(row), 0)

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"sales_update_frequency": "Each Transaction", "allow_multiple_items": 1}
	)
	def test_sales_amount_moves_with_row_project_changed_after_submit(self):
		"""A row's project can change on a submitted order, and Update Items can remove a row. The
		projects the order no longer names drop the amount."""
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		header, before, after = (
			make_project({"project_name": f"_Test SO Row Move {frappe.generate_hash(length=6)}"})
			for _ in range(3)
		)
		order = make_sales_order(qty=1, rate=3000, do_not_save=True)
		order.project = header.name
		order.append(
			"items", {**order.items[0].as_dict(no_default_fields=True), "rate": 2000, "project": before.name}
		)
		order.insert()
		order.submit()

		def sales_amount(project):
			return frappe.db.get_value("Project", project.name, "total_sales_amount")

		order.items[1].project = after.name
		order.save()
		self.assertEqual((sales_amount(before), sales_amount(after)), (0, 2000))

		first = order.items[0]
		trans_items = [
			{"item_code": first.item_code, "rate": first.rate, "qty": first.qty, "docname": first.name}
		]
		update_child_qty_rate("Sales Order", frappe.as_json(trans_items), order.name)
		self.assertEqual((sales_amount(header), sales_amount(after)), (3000, 0))

	def test_consumed_material_cost_from_stock_entry(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		project = make_project({"project_name": f"_Test Consumed Cost {frappe.generate_hash(length=6)}"})

		# receive stock, then issue it against the project so it counts as consumed
		make_stock_entry(item_code="_Test Item", qty=10, to_warehouse="_Test Warehouse - _TC", rate=100)
		issue = make_stock_entry(
			item_code="_Test Item", qty=4, from_warehouse="_Test Warehouse - _TC", do_not_save=True
		)
		issue.project = project.name
		for row in issue.items:
			row.project = project.name
		issue.insert()
		issue.submit()
		issue.reload()

		project.set_consumed_material_cost()
		self.assertEqual(project.total_consumed_material_cost, sum(row.amount for row in issue.items))
		self.assertGreater(project.total_consumed_material_cost, 0)

	def test_stock_bought_for_the_project_is_counted_when_issued(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		project = make_project({"project_name": f"_Test Stock Cost {frappe.generate_hash(length=6)}"})
		item = make_item(properties={"is_stock_item": 1}).name

		make_purchase_invoice(item_code=item, qty=10, rate=100, update_stock=1, project=project.name)
		issue_to_project(item, 10, project.name)

		project.reload()
		self.assertEqual(project.total_purchase_cost, 0)
		self.assertEqual(project.total_consumed_material_cost, 1000)

	def test_landed_cost_after_delivery_reaches_consumed_cost(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		company = "_Test Company with perpetual inventory"
		project = make_project(
			{
				"project_name": f"_Test Landed After Delivery {frappe.generate_hash(length=6)}",
				"company": company,
			}
		)
		item = make_item(properties={"is_stock_item": 1}).name

		receipt = make_purchase_receipt(
			company=company, warehouse="Stores - TCP1", item_code=item, qty=10, rate=100, do_not_save=True
		)
		receipt.items[0].project = project.name
		receipt.insert()
		receipt.submit()
		delivery_note = create_delivery_note(
			company=company,
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			item_code=item,
			qty=10,
			rate=500,
			do_not_save=True,
		)
		delivery_note.project = project.name
		delivery_note.insert()
		delivery_note.submit()
		create_landed_cost_voucher("Purchase Receipt", receipt.name, company, charges=50)

		project.reload()
		self.assertEqual(project.total_purchase_cost, 0)
		self.assertEqual(project.total_consumed_material_cost, 1050)
		self.assertEqual(project.gross_margin, -1050)

	def test_landed_cost_claim_reduces_purchase_cost_on_the_vendor_invoice_project(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.projects.doctype.project.costing.drivers import CostDrivers
		from erpnext.projects.doctype.project.costing.queries import ProjectCostQueries
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		project = make_project({"project_name": f"_Test Vendor Claim {frappe.generate_hash(length=6)}"})
		other_project = make_project(
			{"project_name": f"_Test Other Vendor Claim Project {frappe.generate_hash(length=6)}"}
		)
		item = make_item(properties={"is_stock_item": 1}).name
		receipt = make_purchase_receipt(item_code=item, qty=10, rate=100)
		invoice = make_purchase_invoice(
			item_code="_Test Non Stock Item",
			qty=1,
			rate=80,
			project=project.name,
			do_not_save=True,
			do_not_submit=True,
		)
		invoice.apply_discount_on = "Net Total"
		invoice.discount_amount = 20
		other_row = invoice.append("items", invoice.items[0].as_dict(no_default_fields=True))
		other_row.project = other_project.name
		other_row.rate = 20
		invoice.submit()
		self.assertEqual(other_project.reload().total_purchase_cost, 16)
		self.assertEqual(project.reload().total_purchase_cost, 64)

		voucher = make_landed_cost_voucher(
			receipt_document_type=receipt.doctype,
			receipt_document=receipt.name,
			charges=40,
			do_not_save=True,
			do_not_submit=True,
		)
		voucher.append("vendor_invoices", {"vendor_invoice": invoice.name, "amount": 40})
		voucher.insert()
		self.assertEqual(project.reload().total_purchase_cost, 64)
		voucher.submit()

		self.assertEqual(project.reload().total_purchase_cost, 32)
		self.assertEqual(other_project.reload().total_purchase_cost, 8)
		month = getdate(invoice.posting_date).strftime("%Y-%m")
		self.assertEqual(ProjectCostQueries(project.name).purchase_cost(by_month=True), {month: 32})
		self.assertEqual(CostDrivers(project.name, {}).suppliers()[0]["amount"], 32)

		issue_to_project(item, 10, project.name)
		self.assertEqual(project.reload().total_consumed_material_cost, 1040)
		self.assertEqual(project.gross_margin, -1072)

		voucher.cancel()
		self.assertEqual(other_project.reload().total_purchase_cost, 16)
		self.assertEqual(project.reload().total_purchase_cost, 64)
		self.assertEqual(project.total_consumed_material_cost, 1000)

	def test_purchase_cost_excludes_stock_valuation_expense_accounts(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		project = make_project({"project_name": f"_Test Valuation Invoice {frappe.generate_hash(length=6)}"})
		make_purchase_invoice(item_code="_Test Non Stock Item", qty=1, rate=20, project=project.name)
		make_purchase_invoice(
			item_code="_Test Non Stock Item",
			qty=1,
			rate=50,
			project=project.name,
			expense_account="Expenses Included In Valuation - _TC",
		)

		self.assertEqual(project.reload().total_purchase_cost, 20)

	def test_landed_cost_claim_comes_first_from_valuation_rows(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		project = make_project({"project_name": f"_Test Valuation Claim {frappe.generate_hash(length=6)}"})
		receipt = make_purchase_receipt(item_code=make_item(properties={"is_stock_item": 1}).name, qty=10)
		invoice = make_purchase_invoice(
			item_code="_Test Non Stock Item",
			qty=1,
			rate=50,
			project=project.name,
			expense_account="Expenses Included In Valuation - _TC",
			do_not_save=True,
			do_not_submit=True,
		)
		service = invoice.append("items", invoice.items[0].as_dict(no_default_fields=True))
		service.rate = 100
		service.expense_account = "Cost of Goods Sold - _TC"
		invoice.submit()
		self.assertEqual(project.reload().total_purchase_cost, 100)

		voucher = make_landed_cost_voucher(
			receipt_document_type=receipt.doctype,
			receipt_document=receipt.name,
			charges=80,
			do_not_save=True,
			do_not_submit=True,
		)
		voucher.append("vendor_invoices", {"vendor_invoice": invoice.name, "amount": 80})
		voucher.insert()
		voucher.submit()

		# 50 of the claim is the valuation row; only the other 30 comes off the service row.
		self.assertEqual(project.reload().total_purchase_cost, 70)

	def test_return_takes_the_landed_cost_claim_of_its_invoice(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		project = make_project({"project_name": f"_Test Claimed Return {frappe.generate_hash(length=6)}"})
		receipt = make_purchase_receipt(item_code=make_item(properties={"is_stock_item": 1}).name, qty=10)
		invoice = make_purchase_invoice(
			item_code="_Test Non Stock Item", qty=2, rate=50, project=project.name
		)
		debit_note = make_return_doc("Purchase Invoice", invoice.name)
		debit_note.items[0].qty = -1
		debit_note.submit()
		self.assertEqual(project.reload().total_purchase_cost, 50)

		voucher = make_landed_cost_voucher(
			receipt_document_type=receipt.doctype,
			receipt_document=receipt.name,
			charges=40,
			do_not_save=True,
			do_not_submit=True,
		)
		voucher.append("vendor_invoices", {"vendor_invoice": invoice.name, "amount": 40})
		voucher.insert()
		voucher.submit()
		# 60% of the invoice stays an expense: 100 x 0.6 less the returned 50 x 0.6.
		self.assertEqual(project.reload().total_purchase_cost, 30)

		voucher.cancel()
		self.assertEqual(project.reload().total_purchase_cost, 50)

	def test_return_of_a_fully_claimed_invoice_adds_no_purchase_cost(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		project = make_project({"project_name": f"_Test Full Claim Return {frappe.generate_hash(length=6)}"})
		receipt = make_purchase_receipt(item_code=make_item(properties={"is_stock_item": 1}).name, qty=10)
		invoice = make_purchase_invoice(
			item_code="_Test Non Stock Item", qty=1, rate=100, project=project.name
		)
		voucher = make_landed_cost_voucher(
			receipt_document_type=receipt.doctype,
			receipt_document=receipt.name,
			charges=100,
			do_not_save=True,
			do_not_submit=True,
		)
		voucher.append("vendor_invoices", {"vendor_invoice": invoice.name, "amount": 100})
		voucher.insert()
		voucher.submit()
		self.assertEqual(project.reload().total_purchase_cost, 0)

		make_return_doc("Purchase Invoice", invoice.name).submit()
		self.assertEqual(project.reload().total_purchase_cost, 0)

	def test_drop_shipped_stock_is_purchase_cost(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		project = make_project({"project_name": f"_Test Drop Ship Cost {frappe.generate_hash(length=6)}"})
		item = make_item(properties={"is_stock_item": 1}).name

		invoice = make_purchase_invoice(
			item_code=item, qty=10, rate=100, project=project.name, do_not_save=True
		)
		invoice.items[0].delivered_by_supplier = 1
		invoice.insert()
		invoice.submit()

		project.reload()
		self.assertEqual(project.total_purchase_cost, 1000)

	def test_stock_delivered_for_the_project_is_consumed_material(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		project = make_project({"project_name": f"_Test Delivered Cost {frappe.generate_hash(length=6)}"})
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, qty=10, to_warehouse="_Test Warehouse - _TC", rate=100)

		delivery_note = create_delivery_note(item_code=item, qty=10, rate=500, do_not_save=True)
		delivery_note.project = project.name
		delivery_note.insert()
		delivery_note.submit()

		project.reload()
		self.assertEqual(project.total_consumed_material_cost, 1000)

		delivery_note.cancel()
		project.reload()
		self.assertEqual(project.total_consumed_material_cost, 0)

	def test_stock_delivered_on_a_project_row_is_consumed_material(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		project = make_project({"project_name": f"_Test Row Delivered Cost {frappe.generate_hash(length=6)}"})
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, qty=10, to_warehouse="_Test Warehouse - _TC", rate=100)

		delivery_note = create_delivery_note(item_code=item, qty=10, rate=500, do_not_save=True)
		delivery_note.items[0].project = project.name
		delivery_note.insert()
		delivery_note.submit()

		project.reload()
		self.assertFalse(delivery_note.project)
		self.assertEqual(project.total_consumed_material_cost, 1000)

	def test_backdated_receipt_refreshes_consumed_cost_without_perpetual_inventory(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		project = make_project({"project_name": f"_Test Repost Cost {frappe.generate_hash(length=6)}"})
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		make_stock_entry(
			item_code=item,
			qty=10,
			to_warehouse="_Test Warehouse - _TC",
			rate=100,
			posting_date=add_days(nowdate(), -2),
		)

		delivery_note = create_delivery_note(
			item_code=item, qty=10, rate=500, posting_date=add_days(nowdate(), -1), do_not_save=True
		)
		delivery_note.project = project.name
		delivery_note.insert()
		delivery_note.submit()

		make_stock_entry(
			item_code=item,
			qty=10,
			to_warehouse="_Test Warehouse - _TC",
			rate=200,
			posting_date=add_days(nowdate(), -3),
		)

		project.reload()
		self.assertEqual(project.total_consumed_material_cost, 1500)

	def test_manufactured_stock_is_counted_once(self):
		project = make_project({"project_name": f"_Test Manufactured Cost {frappe.generate_hash(length=6)}"})
		raw_material = make_item(properties={"is_stock_item": 1}).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=raw_material, qty=10, to_warehouse="_Test Warehouse - _TC", rate=100)

		manufacture = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Manufacture",
				"stock_entry_type": "Manufacture",
				"company": "_Test Company",
				"items": [
					{
						"item_code": raw_material,
						"qty": 10,
						"s_warehouse": "_Test Warehouse - _TC",
						"project": project.name,
					},
					{
						"item_code": finished_good,
						"qty": 1,
						"t_warehouse": "_Test Warehouse - _TC",
						"is_finished_item": 1,
						"project": project.name,
					},
				],
				"additional_costs": [
					{
						"expense_account": "Expenses Included In Valuation - _TC",
						"description": "Labour",
						"amount": 50,
					}
				],
			}
		)
		manufacture.insert()
		manufacture.submit()

		project.reload()
		self.assertEqual(project.total_consumed_material_cost, 0)

		issue_to_project(finished_good, 1, project.name)

		project.reload()
		self.assertEqual(project.total_consumed_material_cost, 1050)

	def test_landed_cost_on_manufactured_stock_is_counted_once(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)

		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		project = make_project(
			{
				"project_name": f"_Test Landed Manufacture {frappe.generate_hash(length=6)}",
				"company": company,
			}
		)
		raw_material = make_item(properties={"is_stock_item": 1}).name
		finished_good = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=raw_material, qty=10, to_warehouse=warehouse, rate=100, company=company)

		manufacture = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Manufacture",
				"stock_entry_type": "Manufacture",
				"company": company,
				"project": project.name,
				"items": [
					{"item_code": raw_material, "qty": 10, "s_warehouse": warehouse},
					{"item_code": finished_good, "qty": 1, "t_warehouse": warehouse, "is_finished_item": 1},
				],
			}
		)
		manufacture.insert()
		manufacture.submit()
		make_landed_cost_voucher(
			company=company,
			receipt_document_type="Stock Entry",
			receipt_document=manufacture.name,
			charges=50,
		)

		self.assertEqual(project.reload().total_purchase_cost, 0)

		issue = make_stock_entry(
			item_code=finished_good, qty=1, from_warehouse=warehouse, company=company, do_not_save=True
		)
		issue.project = project.name
		issue.insert()
		issue.submit()

		project.reload()
		self.assertEqual(project.total_consumed_material_cost, 1050)
		self.assertEqual(project.gross_margin, -1050)

	def _create_portal_user(self, email):
		"""A user with no Project-related role, so read access can only come from
		control_access_for_project_users() sharing the doc with them."""
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "Portal",
					"send_welcome_email": 0,
				}
			).insert(ignore_permissions=True)
		return email

	def test_new_project_grants_access_to_its_users(self):
		member = self._create_portal_user(f"new_proj_member_{frappe.generate_hash(length=6)}@example.com")

		project = frappe.get_doc(
			doctype="Project",
			project_name=f"_Test New Project Access {frappe.generate_hash(length=6)}",
			status="Open",
			company="_Test Company",
		)
		project.append("users", {"user": member, "welcome_email_sent": 1})
		project.insert()  # must not raise

		self.assertTrue(project.has_permission(user=member))
		shared_with = [d.user for d in frappe.share.get_users("Project", project.name)]
		self.assertIn(member, shared_with)

	def test_adding_and_removing_project_user_updates_access(self):
		stays = self._create_portal_user(f"stays_{frappe.generate_hash(length=6)}@example.com")
		leaves = self._create_portal_user(f"leaves_{frappe.generate_hash(length=6)}@example.com")

		project = frappe.get_doc(
			doctype="Project",
			project_name=f"_Test Project User Membership {frappe.generate_hash(length=6)}",
			status="Open",
			company="_Test Company",
		)
		project.append("users", {"user": stays, "welcome_email_sent": 1})
		project.insert()
		self.assertTrue(project.has_permission(user=stays))

		# adding a user on update (not insert) must also grant them access
		project.append("users", {"user": leaves, "welcome_email_sent": 1})
		project.save()
		self.assertTrue(project.has_permission(user=leaves))

		# removing a user must revoke the share that was granted for membership
		project.users = [d for d in project.users if d.user != leaves]
		project.save()
		self.assertFalse(project.has_permission(user=leaves))
		self.assertTrue(project.has_permission(user=stays))

	def test_kanban_board_needs_project_read(self):
		project = make_project({"project_name": f"_Test Kanban Access {frappe.generate_hash(length=6)}"})
		stock_user = self._create_portal_user(f"kanban_{frappe.generate_hash(length=6)}@example.com")
		frappe.get_doc("User", stock_user).add_roles("Stock User")

		with self.set_user(stock_user):
			self.assertRaises(frappe.PermissionError, create_kanban_board_if_not_exists, project.name)

		self.assertFalse(frappe.db.exists("Kanban Board", project.project_name))

	def test_kanban_board_is_found_by_project_not_by_name(self):
		from frappe.desk.doctype.kanban_board.kanban_board import quick_kanban_board

		name = f"_Test Kanban {frappe.generate_hash(length=6)}"
		renamed = make_project({"project_name": name})
		renamed_board = create_kanban_board_if_not_exists(renamed.name)
		renamed.db_set("project_name", f"{name} old")

		project = make_project({"project_name": name})
		board = create_kanban_board_if_not_exists(project.name)

		self.assertNotEqual(board, renamed_board)
		self.assertEqual(create_kanban_board_if_not_exists(renamed.name), renamed_board)
		self.assertIn(project.name, frappe.db.get_value("Kanban Board", board, "filters"))

		lead_board = quick_kanban_board("Lead", f"{name} lead", "status").name
		quick_kanban_board("Lead", f"{lead_board}-1", "status")
		lead_named_project = make_project({"project_name": lead_board})
		board = create_kanban_board_if_not_exists(lead_named_project.name)

		self.assertEqual(board, f"{lead_board}-2")
		self.assertEqual(frappe.db.get_value("Kanban Board", board, "reference_doctype"), "Task")

	def test_kanban_board_skips_another_users_private_board(self):
		from frappe.desk.doctype.kanban_board.kanban_board import quick_kanban_board

		project = make_project({"project_name": f"_Test Kanban Private {frappe.generate_hash(length=6)}"})
		private_board = quick_kanban_board("Task", f"{project.project_name} private", "status", project.name)
		private_board.db_set("private", 1)

		user = self._create_portal_user(f"kanban_private_{frappe.generate_hash(length=6)}@example.com")
		frappe.get_doc("User", user).add_roles("Projects User")
		with self.set_user(user):
			board = create_kanban_board_if_not_exists(project.name)

		self.assertNotEqual(board, private_board.name)
		self.assertEqual(frappe.db.get_value("Kanban Board", board, "owner"), user)

	def test_cost_center_name_needs_project_access(self):
		project = make_project({"project_name": f"_Test Cost Center Access {frappe.generate_hash(length=6)}"})
		project.db_set("cost_center", "_Test Cost Center - _TC")
		website_user = self._create_portal_user(f"cost_center_{frappe.generate_hash(length=6)}@example.com")
		sales_user = self._create_portal_user(f"cost_center_{frappe.generate_hash(length=6)}@example.com")
		frappe.get_doc("User", sales_user).add_roles("Sales User")

		with self.set_user(sales_user):
			self.assertEqual(get_cost_center_name(project.name), "_Test Cost Center - _TC")
		with self.set_user(website_user):
			self.assertRaises(frappe.PermissionError, get_cost_center_name, project.name)

	def test_project_user_search_matches_email(self):
		from frappe.core.doctype.user.test_user import test_user

		with test_user(roles=["Projects User"], generated_id=True) as user:
			users = get_users_for_project("User", user.email, "name", 0, 20, {})

			self.assertIn(user.name, [row[0] for row in users])

	def test_project_user_search_matches_ids_by_prefix(self):
		from frappe.core.doctype.user.test_user import test_user

		def found(txt):
			return [row[0] for row in get_users_for_project("User", txt, "name", 0, 20, {})]

		with test_user(roles=["Projects User"], generated_id=True) as user:
			self.assertIn(user.name, found(user.name[:4]))
			self.assertNotIn(user.name, found(user.name[2:8]))


def get_project(name, template):
	project = frappe.get_doc(
		doctype="Project",
		project_name=name,
		status="Open",
		project_template=template.name,
		expected_start_date=nowdate(),
		company="_Test Company",
	).insert()

	return project


def make_project(args):
	args = frappe._dict(args)

	if args.project_name and frappe.db.exists("Project", {"project_name": args.project_name}):
		return frappe.get_doc("Project", {"project_name": args.project_name})

	project = frappe.get_doc(
		doctype="Project",
		project_name=args.project_name,
		status="Open",
		expected_start_date=args.start_date,
		company=args.company or "_Test Company",
	)

	if args.project_template_name:
		template = make_project_template(args.project_template_name)
		project.project_template = template.name

	project.insert()

	return project


def issue_to_project(item_code, qty, project):
	issue = make_stock_entry(
		item_code=item_code, qty=qty, from_warehouse="_Test Warehouse - _TC", do_not_save=True
	)
	issue.project = project
	issue.insert()
	issue.submit()


def task_exists(subject):
	result = frappe.db.get_list("Task", filters={"subject": subject}, fields=["name"])
	if not len(result):
		return False
	return frappe.get_doc("Task", result[0].name)


def calculate_end_date(project, start, duration):
	start = add_days(project.expected_start_date, start)
	start = project.update_if_holiday(start)
	end = add_days(start, duration)
	end = project.update_if_holiday(end)
	return getdate(end)
