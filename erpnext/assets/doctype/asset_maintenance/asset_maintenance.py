# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _, throw
from frappe.desk.form import assign_to
from frappe.model.document import Document
<<<<<<< HEAD
from frappe.utils import add_days, add_months, add_years, getdate, nowdate
=======
from frappe.utils import (
	DateTimeLikeObject,
	add_days,
	add_months,
	add_years,
	cstr,
	get_email_address,
	get_user_display_id,
	getdate,
	nowdate,
)
>>>>>>> b46a89a (fix: recompute asset maintenance next due date when its schedule changes)


class AssetMaintenance(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.assets.doctype.asset_maintenance_task.asset_maintenance_task import AssetMaintenanceTask

		asset_category: DF.ReadOnly | None
		asset_maintenance_tasks: DF.Table[AssetMaintenanceTask]
		asset_name: DF.Link
		company: DF.Link
		item_code: DF.ReadOnly | None
		item_name: DF.ReadOnly | None
		maintenance_manager: DF.Data | None
		maintenance_manager_name: DF.ReadOnly | None
		maintenance_team: DF.Link
	# end: auto-generated types

	def validate(self):
		for task in self.get("asset_maintenance_tasks"):
			if task.end_date and (getdate(task.start_date) >= getdate(task.end_date)):
				throw(_("Start date should be less than end date for task {0}").format(task.maintenance_task))
			if task.periodicity and (not task.next_due_date or self.is_schedule_changed(task)):
				task.next_due_date = (
					calculate_next_due_date(
						task.periodicity, task.start_date, task.end_date, task.last_completion_date
					)
					or None
				)
<<<<<<< HEAD
			if task.maintenance_status != "Cancelled" and getdate(task.next_due_date) < getdate(nowdate()):
				task.maintenance_status = "Overdue"
			if not task.assign_to and self.docstatus == 0:
				throw(_("Row #{}: Please asign task to a member.").format(task.idx))
=======
			if task.next_due_date and getdate(task.next_due_date) < getdate(task.start_date):
				throw(_("Row #{0}: Next Due Date cannot be before the Start Date").format(task.idx))
			self.set_task_status(task)
			self.validate_assignee(task, team_members)

	def is_schedule_changed(self, task):
		"""Schedule changed but the next due date did not, e.g. through the API."""
		before = self.get_doc_before_save()
		previous = before and before.get("asset_maintenance_tasks", {"name": task.name})
		if not previous or cstr(previous[0].next_due_date) != cstr(task.next_due_date):
			return False

		fields = ("start_date", "periodicity", "end_date", "last_completion_date")
		return any(cstr(previous[0].get(field)) != cstr(task.get(field)) for field in fields)

	def validate_assignee(self, task, team_members: list[str]):
		if task.maintenance_status == "Cancelled":
			return
		if not task.assign_to and self.docstatus == 0:
			throw(_("Row #{}: Please assign task to a member.").format(task.idx))
		if task.assign_to and task.assign_to not in team_members:
			throw(
				_("Row #{0}: {1} is not a member of the maintenance team {2}").format(
					task.idx, get_user_display_id(task.assign_to), self.maintenance_team
				)
			)

	def validate_asset(self):
		if frappe.db.get_value("Asset", self.asset_name, "docstatus") != 1:
			throw(_("Asset {0} must be submitted").format(self.asset_name))

	def set_task_status(self, task):
		if task.maintenance_status == "Cancelled":
			return
		if getdate(task.next_due_date) < getdate(nowdate()):
			task.maintenance_status = "Overdue"
		elif task.maintenance_status == "Overdue":
			task.maintenance_status = "Planned"
>>>>>>> b46a89a (fix: recompute asset maintenance next due date when its schedule changes)

	def on_update(self):
		for task in self.get("asset_maintenance_tasks"):
			assign_tasks(self.name, task.assign_to, task.maintenance_task, task.next_due_date)
		self.sync_maintenance_tasks()

	def after_delete(self):
		asset = frappe.get_doc("Asset", self.asset_name)
		if asset.status == "In Maintenance":
			asset.set_status()

	def sync_maintenance_tasks(self):
		tasks_names = []
		for task in self.get("asset_maintenance_tasks"):
			if task.maintenance_status == "Cancelled":
				continue
			tasks_names.append(task.name)
			update_maintenance_log(
				asset_maintenance=self.name, item_code=self.item_code, item_name=self.item_name, task=task
			)
		asset_maintenance_logs = frappe.get_all(
			"Asset Maintenance Log",
			fields=["name"],
			filters={
				"asset_maintenance": self.name,
				"task": ("not in", tasks_names),
				"docstatus": 0,
				"maintenance_status": ("in", ["Planned", "Overdue"]),
			},
		)
		if asset_maintenance_logs:
			for asset_maintenance_log in asset_maintenance_logs:
				maintenance_log = frappe.get_doc("Asset Maintenance Log", asset_maintenance_log.name)
				maintenance_log.db_set("maintenance_status", "Cancelled")


def assign_tasks(asset_maintenance_name, assign_to_member, maintenance_task, next_due_date):
	team_member = frappe.db.get_value("User", assign_to_member, "email")
	args = {
		"doctype": "Asset Maintenance",
		"assign_to": team_member,
		"name": asset_maintenance_name,
		"description": maintenance_task,
		"date": next_due_date,
	}
	if not frappe.db.sql(
		"""select owner from `tabToDo`
		where reference_type=%(doctype)s and reference_name=%(name)s and status='Open'
		and owner=%(assign_to)s""",
		args,
	):
		# assign_to function expects a list
		args["assign_to"] = [args["assign_to"]]
		assign_to.add(args)


@frappe.whitelist()
def calculate_next_due_date(
	periodicity, start_date=None, end_date=None, last_completion_date=None, next_due_date=None
):
	if not start_date and not last_completion_date:
		start_date = frappe.utils.now()

	if last_completion_date and (
		(start_date and getdate(last_completion_date) > getdate(start_date)) or not start_date
	):
		start_date = last_completion_date
	if periodicity == "Daily":
		next_due_date = add_days(start_date, 1)
	if periodicity == "Weekly":
		next_due_date = add_days(start_date, 7)
	if periodicity == "Monthly":
		next_due_date = add_months(start_date, 1)
	if periodicity == "Quarterly":
		next_due_date = add_months(start_date, 3)
	if periodicity == "Half-yearly":
		next_due_date = add_months(start_date, 6)
	if periodicity == "Yearly":
		next_due_date = add_years(start_date, 1)
	if periodicity == "2 Yearly":
		next_due_date = add_years(start_date, 2)
	if periodicity == "3 Yearly":
		next_due_date = add_years(start_date, 3)
	if end_date and (
		(start_date and getdate(start_date) >= getdate(end_date))
		or (last_completion_date and getdate(last_completion_date) >= getdate(end_date))
		or (next_due_date and getdate(next_due_date) > getdate(end_date))
	):
		next_due_date = ""
	return next_due_date


def update_maintenance_log(asset_maintenance, item_code, item_name, task):
	asset_maintenance_log = frappe.get_value(
		"Asset Maintenance Log",
		{
			"asset_maintenance": asset_maintenance,
			"task": task.name,
			"maintenance_status": ("in", ["Planned", "Overdue"]),
		},
	)

	if not asset_maintenance_log:
		asset_maintenance_log = frappe.get_doc(
			{
				"doctype": "Asset Maintenance Log",
				"asset_maintenance": asset_maintenance,
				"asset_name": asset_maintenance,
				"item_code": item_code,
				"item_name": item_name,
				"task": task.name,
				"has_certificate": task.certificate_required,
				"description": task.description,
				"assign_to_name": task.assign_to_name,
				"task_assignee_email": task.assign_to,
				"periodicity": str(task.periodicity),
				"maintenance_type": task.maintenance_type,
				"due_date": task.next_due_date,
			}
		)
		asset_maintenance_log.insert(ignore_permissions=True)
	else:
		maintenance_log = frappe.get_doc("Asset Maintenance Log", asset_maintenance_log)
		maintenance_log.assign_to_name = task.assign_to_name
		maintenance_log.has_certificate = task.certificate_required
		maintenance_log.description = task.description
		maintenance_log.periodicity = str(task.periodicity)
		maintenance_log.maintenance_type = task.maintenance_type
		maintenance_log.due_date = task.next_due_date
		maintenance_log.save(ignore_permissions=True)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_team_members(doctype, txt, searchfield, start, page_len, filters):
	team = filters.get("maintenance_team")
	frappe.has_permission("Asset Maintenance Team", "select", team, throw=True)
	return frappe.db.get_values("Maintenance Team Member", {"parent": team}, "team_member")


@frappe.whitelist()
def get_maintenance_log(asset_name):
	return frappe.db.sql(
		"""
        select maintenance_status, count(asset_name) as count, asset_name
        from `tabAsset Maintenance Log`
        where asset_name=%s group by maintenance_status""",
		(asset_name),
		as_dict=1,
	)
