# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import get_link_to_form


class ProjectTemplate(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.projects.doctype.project_template_task.project_template_task import (
			ProjectTemplateTask,
		)

		disabled: DF.Check
		project_type: DF.Link | None
		tasks: DF.Table[ProjectTemplateTask]
	# end: auto-generated types

	def validate(self):
		self.validate_template_tasks()
		self.validate_dependencies()

	def validate_template_tasks(self):
		tasks = {
			task.name: task
			for task in frappe.get_all(
				"Task",
				filters={"name": ["in", [row.task for row in self.tasks]]},
				fields=["name", "is_template", "parent_task", "start", "duration"],
			)
		}
		for row in self.tasks:
			task = tasks[row.task]
			if not task.is_template:
				frappe.throw(
					_("Row {0}: Task {1} is not a Template Task").format(
						row.idx, get_link_to_form("Task", task.name)
					)
				)

			parent = tasks.get(task.parent_task)
			if parent and task.start + task.duration > parent.start + parent.duration:
				frappe.throw(
					_("Row {0}: Task {1} ends after its parent task {2}").format(
						row.idx, get_link_to_form("Task", task.name), get_link_to_form("Task", parent.name)
					)
				)

	def validate_dependencies(self):
		template_tasks = [row.task for row in self.tasks]
		dependencies = defaultdict(list)
		for d in frappe.get_all(
			"Task Depends On",
			filters={"parenttype": "Task", "parentfield": "depends_on", "parent": ["in", template_tasks]},
			fields=["parent", "task"],
			order_by="idx",
		):
			dependencies[d.parent].append(d.task)

		for task in template_tasks:
			for dependency_task in dependencies[task]:
				if dependency_task not in template_tasks:
					task_details_format = get_link_to_form("Task", task)
					dependency_task_format = get_link_to_form("Task", dependency_task)
					frappe.throw(
						_("Task {0} depends on Task {1}. Please add Task {1} to the Tasks list.").format(
							frappe.bold(task_details_format), frappe.bold(dependency_task_format)
						)
					)
