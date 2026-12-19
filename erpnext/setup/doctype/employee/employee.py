# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt
import frappe
from frappe import _, throw
from frappe.model.naming import set_name_by_naming_series
from frappe.permissions import (
	add_user_permission,
	get_user_permissions,
	remove_user_permission,
)
from frappe.query_builder import Criterion
from frappe.utils import (
	cint,
	cstr,
	get_email_address,
	get_link_to_form,
	get_user_by_email,
	get_user_display_id,
	getdate,
	today,
	validate_email_address,
)
from frappe.utils.nestedset import NestedSet

import erpnext
from erpnext.utilities.transaction_base import delete_events

# Preferred Contact Email option → the field its email is taken from
PREFERRED_EMAIL_FIELDS = {
	"Company Email": "company_email",
	"Personal Email": "personal_email",
	"User Email": "user_id",
}

HR_ROLES = ("HR User", "HR Manager")


class EmployeeUserDisabledError(frappe.ValidationError):
	pass


class InactiveEmployeeStatusError(frappe.ValidationError):
	pass


class Employee(NestedSet):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.setup.doctype.employee_education.employee_education import EmployeeEducation
		from erpnext.setup.doctype.employee_external_work_history.employee_external_work_history import (
			EmployeeExternalWorkHistory,
		)
		from erpnext.setup.doctype.employee_internal_work_history.employee_internal_work_history import (
			EmployeeInternalWorkHistory,
		)

		attendance_device_id: DF.Data | None
		bank_ac_no: DF.Data | None
		bank_name: DF.Data | None
		bio: DF.TextEditor | None
		blood_group: DF.Literal["", "A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"]
		branch: DF.Link | None
		cell_number: DF.Data | None
		company: DF.Link
		company_email: DF.Data | None
		contract_end_date: DF.Date | None
		create_user_automatically: DF.Check
		create_user_permission: DF.Check
		ctc: DF.Currency
		current_accommodation_type: DF.Literal["", "Rented", "Owned"]
		current_address: DF.SmallText | None
		date_of_birth: DF.Date
		date_of_issue: DF.Date | None
		date_of_joining: DF.Date
		date_of_retirement: DF.Date | None
		department: DF.Link | None
		designation: DF.Link | None
		education: DF.Table[EmployeeEducation]
		emergency_phone_number: DF.Data | None
		employee: DF.Data | None
		employee_name: DF.Data | None
		employee_number: DF.Data | None
		encashment_date: DF.Date | None
		external_work_history: DF.Table[EmployeeExternalWorkHistory]
		family_background: DF.SmallText | None
		feedback: DF.SmallText | None
		final_confirmation_date: DF.Date | None
		first_name: DF.Data
		gender: DF.Link
		health_details: DF.SmallText | None
		held_on: DF.Date | None
		holiday_list: DF.Link | None
		iban: DF.Data | None
		image: DF.AttachImage | None
		internal_work_history: DF.Table[EmployeeInternalWorkHistory]
		last_name: DF.Data | None
		leave_encashed: DF.Literal["", "Yes", "No"]
		lft: DF.Int
		marital_status: DF.Literal["", "Single", "Married", "Divorced", "Widowed"]
		middle_name: DF.Data | None
		naming_series: DF.Literal["HR-EMP-"]
		new_workplace: DF.Data | None
		notice_number_of_days: DF.Int
		old_parent: DF.Data | None
		passport_number: DF.Data | None
		permanent_accommodation_type: DF.Literal["", "Rented", "Owned"]
		permanent_address: DF.SmallText | None
		person_to_be_contacted: DF.Data | None
		personal_email: DF.Data | None
		place_of_issue: DF.Data | None
		prefered_contact_email: DF.Literal["", "Company Email", "Personal Email", "User Email"]
		prefered_email: DF.Data | None
		reason_for_leaving: DF.SmallText | None
		relation: DF.Data | None
		relieving_date: DF.Date | None
		reports_to: DF.Link | None
		resignation_letter_date: DF.Date | None
		rgt: DF.Int
		salary_currency: DF.Link | None
		salary_mode: DF.Literal["", "Bank", "Cash", "Cheque"]
		salutation: DF.Link | None
		scheduled_confirmation_date: DF.Date | None
		status: DF.Literal["Active", "Inactive", "Suspended", "Left"]
		unsubscribed: DF.Check
		user_id: DF.Link | None
		valid_upto: DF.Date | None
	# end: auto-generated types

	nsm_parent_field = "reports_to"

	def autoname(self):
		set_name_by_naming_series(self)
		self.employee = self.name

	def validate(self):
		from erpnext.controllers.status_updater import validate_status

		validate_status(self.status, ["Active", "Inactive", "Suspended", "Left"])

		self.employee = self.name
		self.set_employee_name()
		self.set_salary_currency()
		self.validate_date()
		self.validate_email()
		self.validate_status()
		self.validate_reports_to()
		department_to_restore = self.flags.pop("department_to_restore", None)
		if (
			self.department
			and self.has_value_changed("department")
			and self.department != department_to_restore
		):
			if frappe.db.get_value("Department", self.department, "disabled"):
				frappe.throw(_("Cannot assign a disabled Department"))
		self.validate_department_company()
		self.set_preferred_email()
		self.validate_preferred_email()

		if previous_user_id := self.get_previous_user_id():
			self.validate_user_access(previous_user_id)
		if self.user_id:
			self.validate_user_details()

	def after_rename(self, old, new, merge):
		self.db_set("employee", new)

	def set_employee_name(self):
		self.employee_name = " ".join(
			filter(lambda x: x, [self.first_name, self.middle_name, self.last_name])
		)

	def set_salary_currency(self):
		if self.salary_currency:
			return

		self.salary_currency = erpnext.get_company_currency(self.company)

	def validate_user_details(self):
		if not self.user_id:
			return

		self.validate_for_enabled_user_id()
		# An old Left record keeps its link to the rehire's User, but no new link may be made.
		if self.status == "Active" or self.has_value_changed("user_id"):
			self.validate_duplicate_user_id()
		if any(
			self.has_value_changed(field) for field in ("user_id", "status", "create_user_permission")
		) or (self.create_user_permission and self.has_value_changed("company")):
			self.validate_user_access()

	def validate_user_access(self, user: str | None = None):
		"""Only a System Manager may link, unlink or update a User holding an admin role."""
		editor_roles = set(frappe.get_roles())
		if "System Manager" in editor_roles:
			return

		user = user or self.user_id
		if set(frappe.get_roles(user)) & (get_admin_roles() - editor_roles):
			frappe.throw(
				_("You are not permitted to link or update User {0}").format(
					frappe.bold(get_user_display_id(user))
				),
				frappe.PermissionError,
			)

	def validate_auto_user_creation(self):
		if self.create_user_automatically and not (
			self.prefered_email or self.company_email or self.personal_email
		):
			frappe.throw(
				_("Company or Personal Email is mandatory when 'Create User Automatically' is enabled"),
				frappe.MandatoryError,
				title=_("Auto User Creation Error"),
			)

	def update_nsm_model(self):
		frappe.utils.nestedset.update_nsm(self)

	def on_update(self):
		self.update_nsm_model()
		self.release_previous_user()
		if self.user_id:
			active_rehire = self.status != "Active" and frappe.db.exists(
				"Employee", {"user_id": self.user_id, "status": "Active", "name": ["!=", self.name]}
			)
			if not active_rehire:
				self.update_user()
			self.update_user_permissions()
			if not active_rehire:
				self.update_user_status()
		self.reset_employee_emails_cache()
		if self.status == "Left" and self.has_value_changed("status"):
			disable_sales_persons(self.name)

	def before_insert(self):
		self.validate_auto_user_creation()

	def after_insert(self):
		if not self.create_user_automatically:
			return

		if self.user_id:
			return

		create_user(
			employee=self.name,
			email=self.prefered_email or self.company_email or self.personal_email,
			create_user_permission=self.create_user_permission,
		)

	def get_previous_user_id(self):
		"""Return the User that this save unlinks or replaces."""
		previous = self.get_doc_before_save()
		if previous and previous.user_id and previous.user_id != self.user_id:
			return previous.user_id

	def release_previous_user(self):
		"""Remove the access this Employee gave the User it no longer links to."""
		if not (previous_user_id := self.get_previous_user_id()):
			return

		previous = self.get_doc_before_save()
		self.remove_user_access(previous_user_id, previous.company, previous.create_user_permission)
		# The saved Employee no longer links to the User, so this checks only other employees.
		remove_employee_role(previous_user_id)

	def remove_user_access(self, user, company, create_user_permission):
		if create_user_permission:
			self.remove_user_permissions(user, company)
		else:
			remove_user_permission("Employee", self.name, user, ignore_permissions=True)

	def remove_user_permissions(self, user, company, include_employee=True):
		"""Remove the User Permissions that Create User Permission adds."""
		company_permission = self.get_added_company_permission(user, company)
		if include_employee:
			remove_user_permission("Employee", self.name, user, ignore_permissions=True)

		# Another Employee of the same User and Company still needs the Company restriction.
		if company_permission and not frappe.db.exists(
			"Employee",
			{"user_id": user, "company": company, "create_user_permission": 1, "name": ("!=", self.name)},
		):
			frappe.delete_doc("User Permission", company_permission, force=True, ignore_permissions=True)

	def get_added_company_permission(self, user, company):
		"""Return the Company User Permission that Create User Permission added for this Employee.

		User Permission does not record who made it. Create User Permission adds the Employee permission
		first, so a Company permission made before it was set up by hand.
		"""
		employee_permission_created = frappe.db.get_value(
			"User Permission", {"allow": "Employee", "for_value": self.name, "user": user}, "creation"
		)
		if not employee_permission_created:
			return None

		return frappe.db.get_value(
			"User Permission",
			{
				"allow": "Company",
				"for_value": company,
				"user": user,
				"creation": (">=", employee_permission_created),
			},
		)

	def update_user_permissions(self):
		if not any(
			self.has_value_changed(field) for field in ("user_id", "create_user_permission", "company")
		):
			return

		previous = self.get_doc_before_save()
		if (
			previous
			and previous.user_id == self.user_id
			and previous.create_user_permission
			and previous.company != self.company
		):
			self.remove_user_permissions(self.user_id, previous.company, include_employee=False)

		employee_user_permission_exists = frappe.db.exists(
			"User Permission", {"allow": "Employee", "for_value": self.name, "user": self.user_id}
		)

		if employee_user_permission_exists and not self.create_user_permission:
			self.remove_user_permissions(self.user_id, self.company)
		elif self.create_user_permission:
			# add_user_permission skips a User Permission that exists.
			add_user_permission("Employee", self.name, self.user_id, ignore_permissions=True)
			add_user_permission("Company", self.company, self.user_id, ignore_permissions=True)
			if not employee_user_permission_exists:
				show_hr_user_limit(self.user_id)

	def update_user(self):
		# add employee role if missing
		user = frappe.get_doc("User", self.user_id)
		user.flags.ignore_permissions = True

		if "Employee" not in user.get("roles"):
			user.append_roles("Employee")

		# copy details like Fullname, DOB and Image to User
		if self.employee_name and not (user.first_name and user.last_name):
			employee_name = self.employee_name.split(" ")
			if len(employee_name) >= 3:
				user.last_name = " ".join(employee_name[2:])
				user.middle_name = employee_name[1]
			elif len(employee_name) == 2:
				user.last_name = employee_name[1]

			user.first_name = employee_name[0]

		if self.date_of_birth:
			user.birth_date = self.date_of_birth

		if self.gender:
			user.gender = self.gender

		if self.image:
			if not user.user_image or self.has_value_changed("image"):
				user.user_image = self.image

		user.save()

	def validate_date(self):
		if self.date_of_birth and getdate(self.date_of_birth) > getdate(today()):
			throw(_("Date of Birth cannot be greater than today."))

		self.validate_from_to_dates("date_of_birth", "date_of_joining")
		self.validate_from_to_dates("date_of_joining", "date_of_retirement")
		self.validate_from_to_dates("date_of_joining", "relieving_date")
		self.validate_from_to_dates("date_of_joining", "contract_end_date")

	def validate_email(self):
		if self.company_email:
			validate_email_address(self.company_email, True)
		if self.personal_email:
			validate_email_address(self.personal_email, True)

	def set_preferred_email(self):
		preferred_email_field = PREFERRED_EMAIL_FIELDS.get(self.prefered_contact_email)
		self.prefered_email = self.get(preferred_email_field) if preferred_email_field else None
		if preferred_email_field == "user_id" and self.prefered_email:
			self.prefered_email = get_email_address(self.prefered_email)

	def validate_status(self):
		if self.status != "Active" and self.has_value_changed("status"):
			reports_to = frappe.db.get_all(
				"Employee",
				filters={"reports_to": self.name, "status": "Active"},
				fields=["name", "employee_name"],
			)
			if reports_to:
				link_to_employees = [
					frappe.utils.get_link_to_form("Employee", employee.name, label=employee.employee_name)
					for employee in reports_to
				]
				message = _("The following employees are currently still reporting to {0}:").format(
					frappe.bold(self.employee_name)
				)
				message += "<br><br><ul><li>" + "</li><li>".join(link_to_employees)
				message += "</li></ul><br>"
				message += _("Please make sure the employees above report to another Active employee.")
				throw(message, InactiveEmployeeStatusError, _("Cannot Deactivate Employee"))
		if self.status == "Left" and not self.relieving_date:
			throw(_("Please enter relieving date."))

	def validate_for_enabled_user_id(self):
		if not frappe.db.exists("User", self.user_id):
			frappe.throw(_("User {0} does not exist").format(self.user_id))

	def update_user_status(self):
		if not self.user_id:
			return

		if not self.has_value_changed("status") and not self.has_value_changed("user_id"):
			return

		user = frappe.get_doc("User", self.user_id)
		enable = self.status == "Active"
		if user.enabled == enable:
			return

		if enable and not self.can_reenable_user(user):
			frappe.msgprint(
				_("User {0} is disabled. Only a user who can edit Users can enable it.").format(
					frappe.bold(user.email)
				)
			)
			return

		user.enabled = enable
		# Keep linked User status in sync from the Employee lifecycle and record the audit log,
		# which can_reenable_user reads.
		user.save(ignore_permissions=True, ignore_version=False)

	def can_reenable_user(self, user):
		"""Allow if the session user can edit the User, or if an Employee status change disabled it last."""
		if frappe.has_permission("User", "write", user):
			return True

		last_change = frappe.get_all(
			"Version",
			filters={"ref_doctype": "User", "docname": user.name, "data": ("like", '%["enabled",%')},
			pluck="owner",
			order_by="creation desc",
			limit=1,
		)
		# Without User write access, the only way to disable a User is an Employee status change.
		# Every user has their own User shared with them, so check role permissions only.
		return bool(last_change) and not frappe.has_permission(
			"User", "write", user=last_change[0], ignore_share_permissions=True
		)

	def validate_duplicate_user_id(self):
		Employee = frappe.qb.DocType("Employee")
		employee = (
			frappe.qb.from_(Employee)
			.select(Employee.name)
			.where(
				(Employee.user_id == self.user_id)
				& (Employee.status == "Active")
				& (Employee.name != self.name)
			)
		).run()
		if employee:
			throw(
				_("User {0} is already assigned to Employee {1}").format(
					get_user_display_id(self.user_id), employee[0][0]
				),
				frappe.DuplicateEntryError,
			)

	def validate_reports_to(self):
		if self.reports_to == self.name:
			throw(_("Employee cannot report to himself."))
		if (
			self.status == "Active"
			and self.reports_to
			and (self.has_value_changed("status") or self.has_value_changed("reports_to"))
		):
			if frappe.db.get_value("Employee", self.reports_to, "status") != "Active":
				throw(_("An Active employee must report to an Active employee."))

	def validate_department_company(self):
		if self.department and (self.has_value_changed("department") or self.has_value_changed("company")):
			department_company = frappe.db.get_value("Department", self.department, "company")
			if department_company and department_company != self.company:
				frappe.throw(
					_("Department {0} does not belong to Company {1}").format(
						frappe.bold(self.department), frappe.bold(self.company)
					)
				)

	def on_trash(self):
		self.update_nsm_model()
		delete_events(self.doctype, self.name)
		if self.user_id:
			self.validate_user_access()
			self.remove_user_access(self.user_id, self.company, self.create_user_permission)

	def after_delete(self):
		if self.user_id:
			remove_employee_role(self.user_id)

	def validate_preferred_email(self):
		preferred_email_field = PREFERRED_EMAIL_FIELDS.get(self.prefered_contact_email)
		if preferred_email_field and not self.get(preferred_email_field):
			frappe.msgprint(_("Please enter {0}").format(_(self.meta.get_label(preferred_email_field))))

	def reset_employee_emails_cache(self):
		prev_doc = self.get_doc_before_save() or {}
		cell_number = cstr(self.get("cell_number"))
		prev_number = cstr(prev_doc.get("cell_number"))
		if cell_number != prev_number or self.get("user_id") != prev_doc.get("user_id"):
			frappe.cache().delete_value("employees_with_number")


def get_admin_roles() -> set[str]:
	"""Roles that administer the site: System Manager, Administrator and roles that can edit users or roles."""
	roles = {"Administrator", "System Manager"}
	for doctype in ("User", "Role"):
		roles.update(
			perm.role for perm in frappe.get_meta(doctype).permissions if perm.write and not perm.permlevel
		)
	return roles


def remove_employee_role(user_id):
	"""Remove the Employee roles from the User when no Employee links to it."""
	user = frappe.get_doc("User", user_id)
	validate_employee_role(user)
	user.save(ignore_permissions=True)


def show_hr_user_limit_on_new_role(doc, method=None):
	# called via User hook
	previous = doc.get_doc_before_save()
	if previous and not any(d.role in HR_ROLES for d in previous.roles):
		show_hr_user_limit(doc.name)


def show_hr_user_limit(user):
	"""Tell who saves that User Permissions limit an HR user to their own Employee record."""
	if not frappe.request or frappe.flags.in_import or user == "Administrator":
		return
	if not frappe.db.exists("Has Role", {"parenttype": "User", "parent": user, "role": ("in", HR_ROLES)}):
		return

	# not get_user_permissions: it would cache rows that a failed save rolls back
	filters = {"user": user, "apply_to_all_doctypes": 1}
	employees = frappe.get_all("User Permission", {**filters, "allow": "Employee"}, pluck="for_value")
	companies = frappe.get_all("User Permission", {**filters, "allow": "Company"}, pluck="for_value")
	if companies and frappe.db.exists("Employee", {"name": ("in", employees), "user_id": user}):
		frappe.msgprint(
			_(
				"{0} has an HR role, but User Permissions limit them to their own Employee record and the people who report to them. To let them see all employees of {1}, a System Manager can delete their User Permissions for Employee and keep those for Company. Add them again if they leave HR."
			).format(frappe.bold(get_user_display_id(user)), frappe.bold(", ".join(sorted(companies)))),
			title=_("Limited by User Permissions"),
			indicator="orange",
		)


def update_preferred_email(doc, method=None):
	# called via User hook
	if not doc.has_value_changed("email"):
		return

	frappe.db.set_value(
		"Employee",
		{"user_id": doc.name, "prefered_contact_email": "User Email"},
		"prefered_email",
		doc.email,
		update_modified=False,
	)


def validate_employee_role(doc, method=None, ignore_emp_check=False):
	# called via User hook
	if not ignore_emp_check:
		if frappe.db.get_value("Employee", {"user_id": doc.name}):
			return

	user_roles = [d.role for d in doc.get("roles")]
	if "Employee" in user_roles:
		frappe.msgprint(
			_("User {0}: Removed Employee role as there is no mapped employee.").format(doc.email)
		)
		doc.get("roles").remove(doc.get("roles", {"role": "Employee"})[0])

	if "Employee Self Service" in user_roles:
		frappe.msgprint(
			_("User {0}: Removed Employee Self Service role as there is no mapped employee.").format(
				doc.email
			)
		)
		doc.get("roles").remove(doc.get("roles", {"role": "Employee Self Service"})[0])


def has_permission(doc, ptype=None, user=None, **kwargs):
	# Every permission type: print and email also show the whole record.
	user = user or frappe.session.user
	if doc.get("user_id") == user or not is_limited_to_linked_employee(user):
		return True

	lft, rgt = cint(doc.get("lft")), cint(doc.get("rgt"))
	return any(
		cint(linked.lft) <= lft and rgt <= cint(linked.rgt) and lft
		for linked in get_linked_employee_bounds(user)
	)


def get_permission_query_conditions(user=None, doctype=None):
	"""Show the linked Employee and its reportees, as an Employee User Permission does."""
	user = user or frappe.session.user
	if not is_limited_to_linked_employee(user):
		return None

	Employee = frappe.qb.DocType("Employee")
	return Criterion.any(
		[Employee.user_id == user]
		+ [
			(Employee.lft >= linked.lft) & (Employee.rgt <= linked.rgt)
			for linked in get_linked_employee_bounds(user)
		]
	)


def get_linked_employee_bounds(user):
	return frappe.get_all("Employee", filters={"user_id": user}, fields=["lft", "rgt"])


def is_limited_to_linked_employee(user):
	"""True when only the Employee role gives the user access to Employee records.

	Employee User Permissions (Create User Permission) already limit the user to their record and its
	reportees, so they apply unchanged.
	"""
	roles = frappe.get_roles(user)
	if "Employee" not in roles or has_employee_user_permission(user):
		return False

	# The cached meta includes Custom DocPerm.
	return not any(
		perm.role in roles
		and perm.role != "Employee"
		and (perm.read or perm.select)
		and not perm.if_owner
		and not perm.permlevel
		for perm in frappe.get_meta("Employee").permissions
	)


def has_employee_user_permission(user):
	return any(
		not permission.get("applicable_for") or permission.get("applicable_for") == "Employee"
		for permission in get_user_permissions(user).get("Employee", [])
	)


def get_linked_user_email(user: str | None) -> str | None:
	"""The email of the user linked to a record, or None for no user, Administrator and Guest."""
	if user and user not in frappe.STANDARD_USERS:
		return get_email_address(user) or None


def get_employee_email(employee_doc):
	return (
		get_linked_user_email(employee_doc.get("user_id"))
		or employee_doc.get("personal_email")
		or employee_doc.get("company_email")
	)


def get_holiday_list_for_employee(employee, raise_exception=True, as_on=None):
	hrms_override = frappe.get_hooks("employee_holiday_list")

	if hrms_override:
		return frappe.get_attr(hrms_override[-1])(employee, raise_exception, as_on)
	if employee:
		employee_details = frappe.get_cached_value("Employee", employee, ["holiday_list", "company"])
		if not employee_details:
			if raise_exception:
				frappe.throw(
					_("Employee {0} not found").format(frappe.bold(employee)), frappe.DoesNotExistError
				)
			return None
		holiday_list, company = employee_details
	else:
		holiday_list = ""
		company = frappe.db.get_single_value("Global Defaults", "default_company")

	if not holiday_list:
		holiday_list = frappe.get_cached_value("Company", company, "default_holiday_list")

	if not holiday_list and raise_exception:
		frappe.throw(
			_("Please set a default Holiday List for Employee {0} or Company {1}").format(employee, company)
		)

	return holiday_list


def is_holiday(employee, date=None, raise_exception=True, only_non_weekly=False, with_description=False):
	"""
	Returns True if given Employee has an holiday on the given date
	        :param employee: Employee `name`
	        :param date: Date to check. Will check for today if None
	        :param raise_exception: Raise an exception if no holiday list found, default is True
	        :param only_non_weekly: Check only non-weekly holidays, default is False
	"""

	if not date:
		date = today()
	holiday_list = get_holiday_list_for_employee(employee, raise_exception, as_on=date)

	if not holiday_list:
		return False

	filters = {"parent": holiday_list, "holiday_date": date}
	if only_non_weekly:
		filters["weekly_off"] = False

	holidays = frappe.get_all("Holiday", fields=["description"], filters=filters, pluck="description")

	if with_description:
		return len(holidays) > 0, holidays

	return len(holidays) > 0


@frappe.whitelist()
def deactivate_sales_person(status: str, employee: str):
	frappe.has_permission("Employee", doc=employee, ptype="write", throw=True)
	if status == "Left" and frappe.db.get_value("Employee", employee, "status") == "Left":
		disable_sales_persons(employee)


def disable_sales_persons(employee: str):
	"""Disable the Employee's Sales Persons. Keep one enabled while its open sales still need it."""
	kept = []
	for name in frappe.get_all("Sales Person", filters={"employee": employee, "enabled": 1}, pluck="name"):
		sales_person = frappe.get_doc("Sales Person", name)
		# A disabled Sales Person blocks the follow-up documents of its open sales.
		if reason := sales_person.get_disable_blocker():
			kept.append(f"<li>{get_link_to_form('Sales Person', name)}: {reason}</li>")
			continue
		sales_person.db_set("enabled", 0)

	if kept:
		frappe.msgprint(
			_("These Sales Persons stay enabled. Reassign their work, then disable them:")
			+ f"<ul>{''.join(kept)}</ul>",
			title=_("Sales Persons Not Disabled"),
			indicator="orange",
		)


@frappe.whitelist(methods=["POST"])
def create_user(employee: str, email: str | None = None, create_user_permission: int = 0) -> str:
	emp = frappe.get_doc("Employee", employee)
	emp.check_permission("write")
	if emp.user_id:
		frappe.throw(_("Employee {0} already has a linked user").format(emp.name))

	if not email:
		frappe.throw(_("Email is required to create a user"))

	email = validate_email_address(email, True)
	if get_user_by_email(email, include_standard_users=True):
		frappe.throw(
			_("A user with email {0} already exists. Link that user to the Employee instead.").format(
				frappe.bold(email)
			)
		)
	employee_name = emp.employee_name.split(" ")
	first_name = employee_name[0]
	middle_name = last_name = ""

	if len(employee_name) >= 3:
		last_name = " ".join(employee_name[2:])
		middle_name = employee_name[1]
	elif len(employee_name) == 2:
		last_name = employee_name[1]

	user = frappe.new_doc("User")
	user.update(
		{
			"email": email,
			"enabled": 1,
			"first_name": first_name,
			"middle_name": middle_name,
			"last_name": last_name,
			"gender": emp.gender,
			"birth_date": emp.date_of_birth,
			"phone": emp.cell_number,
			"bio": emp.bio,
		}
	)
	# Linking the User in emp.save() syncs its status, Employee role and user permissions.
	user.flags.no_welcome_mail = emp.status != "Active"
	# Write access to the Employee authorizes this User, which gets only the Employee role.
	user.insert(ignore_permissions=True)

	emp.user_id = user.name
	emp.create_user_permission = cint(create_user_permission)
	emp.save()

	return user.name


def get_all_employee_emails(company):
	"""Returns list of employee emails either based on user_id or company_email"""
	employee_list = frappe.get_all(
		"Employee",
		fields=["user_id", "company_email", "personal_email"],
		filters={"status": "Active", "company": company},
	)
	employee_emails = []
	for employee in employee_list:
		email = get_linked_user_email(employee.user_id) or employee.company_email or employee.personal_email
		if email:
			employee_emails.append(email)
	return employee_emails


def get_employee_emails(employee_list):
	"""Returns list of employee emails either based on user_id or company_email"""
	employee_emails = []
	for employee in employee_list:
		if not employee:
			continue
		user, company_email, personal_email = frappe.db.get_value(
			"Employee", employee, ["user_id", "company_email", "personal_email"]
		)
		email = get_linked_user_email(user) or company_email or personal_email
		if email:
			employee_emails.append(email)
	return employee_emails


@frappe.whitelist()
def get_children(
	doctype: str,
	parent: str | None = None,
	company: str | None = None,
	is_root: bool = False,
	is_tree: bool = False,
):
	filters = [["status", "=", "Active"]]
	if company and company != "All Companies":
		filters.append(["company", "=", company])

	fields = ["name as value", "employee_name as title"]

	if is_root:
		parent = ""
	if parent and company and parent != company:
		filters.append(["reports_to", "=", parent])
	else:
		filters.append(["reports_to", "=", ""])

	employees = frappe.get_list(doctype, fields=fields, filters=filters, order_by="name")

	if not employees:
		return employees

	managers = set(
		frappe.get_all(
			doctype,
			filters=[["reports_to", "in", [employee.value for employee in employees]]],
			pluck="reports_to",
			distinct=True,
		)
	)
	for employee in employees:
		employee.expandable = 1 if employee.value in managers else 0

	return employees


def on_doctype_update():
	frappe.db.add_index("Employee", ["lft", "rgt"])


def has_user_permission_for_employee(user_name, employee_name):
	return frappe.db.exists(
		{
			"doctype": "User Permission",
			"user": user_name,
			"allow": "Employee",
			"for_value": employee_name,
		}
	)


@frappe.whitelist()
def get_contact_details(employee: str) -> dict:
	"""
	Returns basic contact details for the given employee.

	Email is selected based on the following priority:
	1. Prefered Email
	2. Company Email
	3. Personal Email
	4. User ID
	"""
	if not employee:
		frappe.throw(msg=_("Employee is required"), title=_("Missing Parameter"))

	frappe.has_permission("Employee", "read", employee, throw=True)

	return _get_contact_details(employee)


def _get_contact_details(employee: str) -> dict:
	contact_data = frappe.db.get_value(
		"Employee",
		employee,
		[
			"employee_name",
			"prefered_email",
			"company_email",
			"personal_email",
			"user_id",
			"cell_number",
			"designation",
			"department",
		],
		as_dict=True,
	)

	if not contact_data:
		frappe.throw(msg=_("Employee {0} not found").format(employee), title=_("Not Found"))

	# Email with priority
	employee_email = (
		contact_data.get("prefered_email")
		or contact_data.get("company_email")
		or contact_data.get("personal_email")
		or (contact_data.user_id and get_email_address(contact_data.user_id))
	)

	return {
		"contact_display": contact_data.get("employee_name"),
		"contact_email": employee_email,
		"contact_mobile": contact_data.get("cell_number"),
		"contact_designation": contact_data.get("designation"),
		"contact_department": contact_data.get("department"),
	}
