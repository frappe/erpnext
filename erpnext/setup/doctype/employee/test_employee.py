# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from unittest.mock import MagicMock, patch

import frappe
import frappe.utils
from frappe.query_builder import Criterion

import erpnext
from erpnext.accounts.utils import build_qb_match_conditions
from erpnext.setup.doctype.employee.employee import (
	InactiveEmployeeStatusError,
	get_employee_emails,
	is_holiday,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestEmployee(ERPNextTestSuite):
	def test_employee_status_left(self):
		employee1 = make_employee("test_employee_1@company.com", company="_Test Company")
		employee2 = make_employee("test_employee_2@company.com", company="_Test Company")
		employee1_doc = frappe.get_doc("Employee", employee1)
		employee2_doc = frappe.get_doc("Employee", employee2)
		employee2_doc.reload()
		employee2_doc.reports_to = employee1_doc.name
		employee2_doc.save()
		employee1_doc.reload()
		employee1_doc.status = "Left"
		self.assertRaises(InactiveEmployeeStatusError, employee1_doc.save)

	def test_department_must_belong_to_employee_company(self):
		department = frappe.get_doc(
			doctype="Department", department_name="Employee Other Company", company="_Test Company 1"
		).insert()
		employee = new_employee("company-department@example.com")
		employee.user_id = None
		employee.department = department.name
		with self.assertRaises(frappe.ValidationError):
			employee.insert()

		employee.department = None
		employee.insert()
		employee.department = department.name
		with self.assertRaises(frappe.ValidationError):
			employee.save()

	def test_unknown_employee_holiday_list_and_existing_user_email(self):
		from unittest.mock import patch

		from erpnext.setup.doctype.employee.employee import create_user, get_holiday_list_for_employee

		get_hooks = frappe.get_hooks
		with patch(
			"frappe.get_hooks",
			side_effect=lambda key, *args: [] if key == "employee_holiday_list" else get_hooks(key, *args),
		):
			with self.assertRaisesRegex(frappe.DoesNotExistError, "Employee .* not found"):
				get_holiday_list_for_employee("NONEXISTENT-EMPLOYEE")

		existing_email = "employee-existing-email@example.com"
		make_employee(existing_email, company="_Test Company")
		employee = new_employee("employee-new@example.com")
		employee.user_id = None
		employee.insert()
		with self.assertRaisesRegex(frappe.ValidationError, "already exists"):
			create_user(employee.name, existing_email)
		self.assertFalse(employee.reload().user_id)

	def test_missing_employee_without_holiday_exception(self):
		from unittest.mock import patch

		from erpnext.setup.doctype.employee.employee import get_holiday_list_for_employee, is_holiday

		get_hooks = frappe.get_hooks
		with patch(
			"frappe.get_hooks",
			side_effect=lambda key, *args: [] if key == "employee_holiday_list" else get_hooks(key, *args),
		):
			self.assertFalse(get_holiday_list_for_employee("NONEXISTENT-EMPLOYEE", raise_exception=False))
			self.assertFalse(is_holiday("NONEXISTENT-EMPLOYEE", raise_exception=False))

	def test_active_employee_requires_active_manager(self):
		manager = frappe.get_doc(
			"Employee", make_employee("manager-tree@example.com", company="_Test Company")
		)
		reportee = frappe.get_doc(
			"Employee", make_employee("reportee-tree@example.com", company="_Test Company")
		)
		reportee.reports_to = manager.name
		reportee.save()
		manager.reload()
		manager.status = "Inactive"
		self.assertRaises(InactiveEmployeeStatusError, manager.save)
		reportee.status = "Inactive"
		reportee.save()
		manager.reload()
		manager.status = "Left"
		manager.relieving_date = "2020-01-01"
		manager.save()

		reportee.status = "Active"
		self.assertRaises(frappe.ValidationError, reportee.save)
		new_reportee = new_employee("reportee-tree-new@example.com")
		new_reportee.user_id = None
		new_reportee.reports_to = manager.name
		self.assertRaises(frappe.ValidationError, new_reportee.insert)

	def test_existing_employee_with_inactive_manager_can_be_edited(self):
		from unittest.mock import patch

		manager = frappe.get_doc(
			"Employee", make_employee("legacy-manager@example.com", company="_Test Company")
		)
		reportee = frappe.get_doc(
			"Employee", make_employee("legacy-reportee@example.com", company="_Test Company")
		)
		reportee.reports_to = manager.name
		reportee.save()
		manager.reload()
		manager.status = "Inactive"
		# This transition was allowed before the new reporting validation.
		with patch.object(type(manager), "validate_status"):
			manager.save()

		reportee.reload()
		reportee.cell_number = "1234567890"
		reportee.save()
		self.assertEqual(reportee.reload().cell_number, "1234567890")
		reportee.status = "Inactive"
		reportee.save()
		reportee.status = "Active"
		with self.assertRaisesRegex(frappe.ValidationError, "must report to an Active employee"):
			reportee.save()

	def test_sales_person_disabled_only_after_employee_leaves(self):
		from erpnext.setup.doctype.employee.employee import deactivate_sales_person

		employee = frappe.get_doc(
			"Employee", make_employee("employee-sales@example.com", company="_Test Company")
		)
		person = frappe.get_doc(
			doctype="Sales Person", sales_person_name="Employee Sales Test", employee=employee.name
		).insert()
		deactivate_sales_person("Left", employee.name)
		self.assertEqual(person.reload().enabled, 1)

		employee.status = "Left"
		employee.relieving_date = "2020-01-01"
		employee.save()
		self.assertEqual(person.reload().enabled, 0)

	def test_sales_person_with_open_sales_stays_enabled_when_employee_leaves(self):
		employee = frappe.get_doc(
			"Employee", make_employee("employee-sales-kept@example.com", company="_Test Company")
		)
		free = frappe.get_doc(
			doctype="Sales Person", sales_person_name="Employee Sales Free", employee=employee.name
		).insert()
		kept = frappe.get_doc(doctype="Sales Person", sales_person_name="Employee Sales Kept").insert()
		# Legacy data: a second Sales Person for the same Employee.
		frappe.db.set_value("Sales Person", kept.name, "employee", employee.name)
		frappe.get_doc(
			doctype="Customer",
			customer_name="Employee Sales Customer",
			sales_team=[{"sales_person": kept.name, "allocated_percentage": 100}],
		).insert()

		frappe.clear_messages()
		employee.status = "Left"
		employee.relieving_date = "2020-01-01"
		employee.save()

		self.assertEqual(frappe.db.get_value("Employee", employee.name, "status"), "Left")
		self.assertEqual(free.reload().enabled, 0)
		self.assertEqual(kept.reload().enabled, 1)
		messages = [frappe.parse_json(m) for m in frappe.message_log]
		warning = next(m for m in messages if m.get("title") == "Sales Persons Not Disabled")
		self.assertIn(kept.name, warning.message)
		self.assertNotIn(free.name, warning.message)

	def test_edit_left_employee_after_rehire(self):
		user = "employee-rehire@example.com"
		old = frappe.get_doc("Employee", make_employee(user, company="_Test Company"))
		old.status = "Left"
		old.relieving_date = "2020-01-01"
		old.save()
		rehire = new_employee(user).insert()

		old.reason_for_leaving = "Changed after rehire"
		old.date_of_birth = "1989-05-08"
		old.save()
		self.assertEqual(str(frappe.db.get_value("User", user, "birth_date")), "1990-05-08")
		old.status = "Inactive"
		old.save()
		self.assertEqual(frappe.db.get_value("User", user, "enabled"), 1)
		self.assertEqual(old.reload().reason_for_leaving, "Changed after rehire")
		self.assertEqual(rehire.status, "Active")
		old.status = "Active"
		self.assertRaises(frappe.DuplicateEntryError, old.save)

	def test_inactive_employee_cannot_link_user_of_active_employee(self):
		user = "employee-active-owner@example.com"
		make_employee(user, company="_Test Company")
		other = frappe.get_doc(
			"Employee", make_employee("employee-left-other@example.com", company="_Test Company")
		)
		other.status = "Left"
		other.relieving_date = "2020-01-01"
		other.save()

		other.user_id = user
		self.assertRaises(frappe.DuplicateEntryError, other.save)

	def test_user_has_employee(self):
		employee = make_employee("test_emp_user_creation@company.com", company="_Test Company")
		employee_doc = frappe.get_doc("Employee", employee)
		user = employee_doc.user_id
		self.assertIn("Employee", frappe.get_roles(user))
		employee_doc.user_id = ""
		employee_doc.save()
		self.assertNotIn("Employee", frappe.get_roles(user))

	def test_hr_user_cannot_unlink_or_reenable_admin_users(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		hr_user = make_fenced_user("employee-hr@example.com", ["HR User"])
		manager = make_fenced_user("employee-linked-manager@example.com", ["System Manager", "Employee"])
		frappe.db.set_value("User", manager, "enabled", 1)
		frappe.db.delete("Employee", {"user_id": manager})
		employee = make_employee(manager, company="_Test Company")

		with as_user(hr_user):
			linked = frappe.get_doc("Employee", employee)
			linked.user_id = ""
			self.assertRaises(frappe.PermissionError, linked.save)
		self.assertEqual(frappe.db.get_value("Employee", employee, "user_id"), manager)
		self.assertIn("Employee", frappe.get_roles(manager))

		frappe.db.set_value("User", manager, "enabled", 0)
		with as_user(hr_user):
			linked = frappe.get_doc("Employee", employee)
			linked.cell_number = "9999999999"
			linked.save()
		self.assertEqual(frappe.db.get_value("User", manager, "enabled"), 0)

	def test_hr_user_cannot_reenable_user_through_employee_status(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		hr_user = make_fenced_user("employee-hr@example.com", ["HR User"])
		staff = make_fenced_user("employee-disabled-staff@example.com", ["Employee"])
		frappe.db.delete("Employee", {"user_id": staff})
		employee = make_employee(staff, company="_Test Company")
		frappe.db.set_value("User", staff, "enabled", 0)

		with as_user(hr_user):
			linked = frappe.get_doc("Employee", employee)
			linked.status = "Inactive"
			linked.save()
			linked.status = "Active"
			linked.save()
		self.assertEqual(frappe.db.get_value("User", staff, "enabled"), 0)

		linked = frappe.get_doc("Employee", employee)
		linked.status = "Inactive"
		linked.save()
		linked.status = "Active"
		linked.save()
		self.assertEqual(frappe.db.get_value("User", staff, "enabled"), 1)

		with as_user(hr_user):
			linked = frappe.get_doc("Employee", employee)
			linked.status = "Inactive"
			linked.save()
		self.assertEqual(frappe.db.get_value("User", staff, "enabled"), 0)

	def test_hr_user_reenables_only_users_disabled_through_employee_status(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		hr_user = make_fenced_user("employee-hr@example.com", ["HR User"])
		staff = make_fenced_user("employee-returning-staff@example.com", ["Employee"])
		frappe.db.delete("Employee", {"user_id": staff})
		employee = make_employee(staff, company="_Test Company")

		def set_status_as_hr(status):
			with as_user(hr_user):
				linked = frappe.get_doc("Employee", employee)
				linked.status = status
				linked.save()

		set_status_as_hr("Inactive")
		self.assertEqual(frappe.db.get_value("User", staff, "enabled"), 0)
		set_status_as_hr("Active")
		self.assertEqual(frappe.db.get_value("User", staff, "enabled"), 1)

		user = frappe.get_doc("User", staff)
		user.enabled = 0
		user.save(ignore_version=False)
		set_status_as_hr("Inactive")
		set_status_as_hr("Active")
		self.assertEqual(frappe.db.get_value("User", staff, "enabled"), 0)

	def test_hr_roles_link_any_user_except_admins(self):
		from frappe.permissions import add_permission, reset_perms

		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		user_admin_role = "_Test User Administrator"
		if not frappe.db.exists("Role", user_admin_role):
			frappe.get_doc({"doctype": "Role", "role_name": user_admin_role}).insert()
		if not frappe.db.exists("Custom DocPerm", {"parent": "User"}):
			self.addCleanup(reset_perms, "User")
		add_permission("User", user_admin_role, ptype="write")
		self.addCleanup(frappe.clear_cache, doctype="User")

		admins = [
			make_fenced_user("employee-manager@example.com", ["System Manager"]),
			make_fenced_user("employee-user-admin@example.com", [user_admin_role]),
		]
		sales_user = make_fenced_user("employee-sales@example.com", ["Sales User"])
		for hr_role in ("HR User", "HR Manager"):
			frappe.db.delete("Employee", {"user_id": ("in", [*admins, sales_user])})
			hr_user = make_fenced_user(f"employee-{frappe.scrub(hr_role)}@example.com", [hr_role])
			with as_user(hr_user):
				for admin in admins:
					self.assertRaises(frappe.PermissionError, new_employee(admin).insert)
				new_employee(sales_user).insert()

	def test_hr_user_toggles_user_permission_only_for_non_admin_users(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		hr_user = make_fenced_user("employee-hr@example.com", ["HR User"])
		manager = make_fenced_user("employee-manager@example.com", ["System Manager"])
		staff = make_fenced_user("employee-staff@example.com", ["Employee"])
		employees = {}
		for user in (manager, staff):
			frappe.db.set_value("User", user, "enabled", 1)
			frappe.db.delete("Employee", {"user_id": user})
			employees[user] = make_employee(user, company="_Test Company", create_user_permission=1)

		with as_user(hr_user):
			manager_employee = frappe.get_doc("Employee", employees[manager])
			manager_employee.create_user_permission = 0
			self.assertRaises(frappe.PermissionError, manager_employee.save)

			staff_employee = frappe.get_doc("Employee", employees[staff])
			staff_employee.create_user_permission = 0
			staff_employee.save()

		for user, expected in ((manager, True), (staff, False)):
			has_permission = frappe.db.exists(
				"User Permission", {"allow": "Employee", "for_value": employees[user], "user": user}
			)
			self.assertEqual(bool(has_permission), expected)

	def test_hr_user_sets_image_of_employee_linked_to_user(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		hr_user = make_fenced_user("employee-hr@example.com", ["HR User"])
		staff = make_fenced_user("employee-staff@example.com", ["Employee"])
		frappe.db.delete("Employee", {"user_id": staff})
		employee = make_employee(staff, company="_Test Company")
		image = frappe.get_doc(doctype="File", file_name="employee-image.png", content=b"image").insert()

		with as_user(hr_user):
			employee_doc = frappe.get_doc("Employee", employee)
			employee_doc.image = image.file_url
			employee_doc.save()

		self.assertEqual(frappe.db.get_value("User", staff, "user_image"), image.file_url)

	def test_employee_user_permission(self):
		employee1 = make_employee(
			"employee_1_test@company.com", create_user_permission=1, company="_Test Company"
		)
		employee2 = make_employee(
			"employee_2_test@company.com", create_user_permission=1, company="_Test Company"
		)
		make_employee("employee_3_test@company.com", create_user_permission=1, company="_Test Company")

		employee1_doc = frappe.get_doc("Employee", employee1)
		employee2_doc = frappe.get_doc("Employee", employee2)

		employee2_doc.reload()
		employee2_doc.reports_to = employee1_doc.name
		employee2_doc.save()

		frappe.set_user(employee1_doc.user_id)

		Employee = frappe.qb.DocType("Employee")
		qb_employee_list = (
			frappe.qb.from_(Employee)
			.select(Employee.name)
			.where(Criterion.all(build_qb_match_conditions("Employee")))
			.orderby(Employee.name)
		).run(pluck=Employee.name)
		employee_list = frappe.db.get_list("Employee", pluck="name", order_by="name")

		self.assertEqual(qb_employee_list, employee_list)
		frappe.set_user("Administrator")

	def test_employee_role_reads_only_linked_employee(self):
		from frappe.www.printview import validate_print_permission

		from erpnext.tests.permission_test_utils import as_user

		user = "employee-read-own@example.com"
		employee = make_employee(user, company="_Test Company", create_user_permission=0)
		other_employee = make_employee(
			"employee-read-other@example.com", company="_Test Company", create_user_permission=0
		)

		reportee = make_employee(
			"employee-read-reportee@example.com",
			company="_Test Company",
			create_user_permission=0,
			reports_to=employee,
		)

		with as_user(user):
			self.assertTrue(frappe.has_permission("Employee", "read", employee))
			self.assertTrue(frappe.has_permission("Employee", "read", reportee))
			for ptype in ("read", "print", "email"):
				self.assertFalse(frappe.has_permission("Employee", ptype, other_employee))
			# Print view accepts read or print access.
			self.assertRaises(
				frappe.PermissionError, validate_print_permission, frappe.get_doc("Employee", other_employee)
			)
			# A document sent from the client has no tree position.
			self.assertFalse(frappe.has_permission("Employee", "read", frappe.new_doc("Employee")))
			self.assertEqual(sorted(frappe.get_list("Employee", pluck="name")), sorted([employee, reportee]))

	def test_other_employee_roles_keep_employee_access(self):
		from erpnext.tests.permission_test_utils import as_user

		other_employee = make_employee("employee-lookup-other@example.com", company="_Test Company")
		for role in ("Accounts User", "HR User"):
			user = f"employee-lookup-{frappe.scrub(role)}@example.com"
			make_employee(user, company="_Test Company", create_user_permission=0)
			frappe.get_doc("User", user).add_roles(role)

			with as_user(user):
				# Select-only roles pick other employees in link fields, e.g. on a Journal Entry.
				self.assertTrue(frappe.has_permission("Employee", "select", other_employee))
				self.assertIn(other_employee, frappe.get_list("Employee", pluck="name"))

	def test_changing_or_clearing_user_removes_previous_user_access(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		for case, new_user in (("changed", "employee-replacement-user@example.com"), ("cleared", "")):
			old_user = f"employee-previous-user-{case}@example.com"
			employee = make_employee(old_user, company="_Test Company", create_user_permission=1)
			if new_user:
				make_fenced_user(new_user, ["Employee"])

			employee_doc = frappe.get_doc("Employee", employee)
			employee_doc.user_id = new_user
			employee_doc.save()

			for allow, for_value in (("Employee", employee), ("Company", "_Test Company")):
				self.assertFalse(
					frappe.db.exists(
						"User Permission", {"allow": allow, "for_value": for_value, "user": old_user}
					)
				)
			self.assertNotIn("Employee", frappe.get_roles(old_user))
			with as_user(old_user):
				self.assertFalse(frappe.has_permission("Employee", "read", employee))

	def test_hr_user_cannot_replace_admin_user(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		hr_user = make_fenced_user("employee-hr@example.com", ["HR User"])
		manager = make_fenced_user("employee-replaced-manager@example.com", ["System Manager"])
		staff = make_fenced_user("employee-replacing-staff@example.com", ["Employee"])
		frappe.db.delete("Employee", {"user_id": ("in", [manager, staff])})
		employee = make_employee(manager, company="_Test Company")

		with as_user(hr_user):
			employee_doc = frappe.get_doc("Employee", employee)
			employee_doc.user_id = staff
			self.assertRaises(frappe.PermissionError, employee_doc.save)

	def test_removing_one_employee_keeps_company_permission_of_another(self):
		user = "employee-shared-company@example.com"
		former_employee = make_employee(user, company="_Test Company", create_user_permission=1)
		former_employee_doc = frappe.get_doc("Employee", former_employee)
		former_employee_doc.status = "Left"
		former_employee_doc.relieving_date = "2024-01-01"
		former_employee_doc.save()
		rehire = new_employee(user)
		rehire.create_user_permission = 1
		rehire.insert()

		former_employee_doc.reload()
		former_employee_doc.user_id = ""
		former_employee_doc.save()

		self.assertTrue(
			frappe.db.exists(
				"User Permission", {"allow": "Company", "for_value": "_Test Company", "user": user}
			)
		)
		self.assertTrue(
			frappe.db.exists("User Permission", {"allow": "Employee", "for_value": rehire.name, "user": user})
		)

	def test_unlinking_left_employee_keeps_role_of_rehire(self):
		user = "employee-rehire-role@example.com"
		former_employee = make_employee(user, company="_Test Company")
		former_employee_doc = frappe.get_doc("Employee", former_employee)
		former_employee_doc.status = "Left"
		former_employee_doc.relieving_date = "2024-01-01"
		former_employee_doc.save()
		new_employee(user).insert()

		former_employee_doc.reload()
		former_employee_doc.user_id = ""
		former_employee_doc.save()

		self.assertIn("Employee", frappe.get_roles(user))

	def test_changing_company_replaces_company_user_permission(self):
		user = "employee-company-change@example.com"
		employee = make_employee(user, company="_Test Company", create_user_permission=1)

		employee_doc = frappe.get_doc("Employee", employee)
		employee_doc.company = "_Test Company 1"
		employee_doc.department = None
		employee_doc.save()

		def has_company_permission(company):
			return frappe.db.exists(
				"User Permission", {"allow": "Company", "for_value": company, "user": user}
			)

		self.assertFalse(has_company_permission("_Test Company"))
		self.assertTrue(has_company_permission("_Test Company 1"))
		# The Employee restriction also limits HR documents of other doctypes to this employee.
		self.assertTrue(
			frappe.db.exists(
				"User Permission",
				{"allow": "Employee", "for_value": employee, "user": user, "apply_to_all_doctypes": 1},
			)
		)

	def test_unticking_user_permission_keeps_company_permission_made_by_hand(self):
		from frappe.permissions import add_user_permission

		user = "employee-manual-company-permission@example.com"
		make_user(user)
		add_user_permission("Company", "_Test Company", user)
		employee = make_employee(user, company="_Test Company", create_user_permission=1)

		employee_doc = frappe.get_doc("Employee", employee)
		employee_doc.create_user_permission = 0
		employee_doc.save()

		self.assertFalse(
			frappe.db.exists("User Permission", {"allow": "Employee", "for_value": employee, "user": user})
		)
		self.assertTrue(
			frappe.db.exists(
				"User Permission", {"allow": "Company", "for_value": "_Test Company", "user": user}
			)
		)

	def test_message_when_user_permissions_limit_an_hr_user(self):
		from frappe.permissions import remove_user_permission

		def messages():
			"""Messages about the limit since the last call."""
			shown = [d for d in frappe.local.message_log if d.get("title") == "Limited by User Permissions"]
			frappe.clear_messages()
			return len(shown)

		def permissions(user):
			return sorted(
				frappe.get_all("User Permission", {"user": user}, ["allow", "for_value"], as_list=True)
			)

		def limit(employee):
			return [("Company", "_Test Company"), ("Employee", employee.name)]

		role_first, link_first = "employee-role-first@example.com", "employee-link-first@example.com"
		make_user(role_first)
		make_user(link_first)
		frappe.get_doc("User", role_first).add_roles("HR User")

		with patch.object(frappe.local, "request", frappe._dict(method="POST"), create=True):
			frappe.clear_messages()
			employee = new_employee(role_first).insert()
			self.assertEqual(messages(), 1)
			self.assertEqual(permissions(role_first), limit(employee))
			employee.save()
			frappe.get_doc("User", role_first).add_roles("HR Manager")
			self.assertEqual(messages(), 0)

			employee = new_employee(link_first).insert()
			frappe.get_doc("User", link_first).add_roles("Stock User")
			self.assertEqual(messages(), 0)
			# The User is saved again while HR Manager is added, to add the Customer role.
			contact = frappe.get_doc({"doctype": "Contact", "first_name": link_first})
			contact.add_email(link_first, is_primary=True)
			contact.append("links", {"link_doctype": "Customer", "link_name": "_Test Customer"})
			contact.insert()
			frappe.get_doc("User", link_first).add_roles("HR Manager")
			self.assertEqual(messages(), 1)
			self.assertIn("Customer", frappe.get_roles(link_first))
			self.assertEqual(permissions(link_first), limit(employee))

			frappe.get_doc("User", link_first).remove_roles("HR Manager")
			with patch.dict(frappe.flags, in_import=True):
				frappe.get_doc("User", link_first).add_roles("HR Manager")
			self.assertEqual(messages(), 0)

			# What the message advises. Later saves keep it.
			remove_user_permission("Employee", employee.name, link_first)
			frappe.get_doc("User", link_first).remove_roles("HR Manager")
			frappe.get_doc("User", link_first).add_roles("HR Manager")
			employee.reload().save()
			self.assertEqual(messages(), 0)
			self.assertEqual(permissions(link_first), [("Company", "_Test Company")])

		# Not in patches and background jobs.
		frappe.get_doc("User", role_first).remove_roles("HR User", "HR Manager")
		frappe.get_doc("User", role_first).add_roles("HR User")
		self.assertEqual(messages(), 0)

	def test_deleting_employee_removes_user_permissions_and_role(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		hr_user = make_fenced_user("employee-hr@example.com", ["HR User"])
		user = "employee-deleted@example.com"
		employee = make_employee(user, company="_Test Company", create_user_permission=1)

		with as_user(hr_user):
			frappe.delete_doc("Employee", employee)

		self.assertFalse(frappe.db.exists("Employee", employee))
		self.assertFalse(frappe.db.exists("User Permission", {"user": user}))
		self.assertNotIn("Employee", frappe.get_roles(user))

	def test_hr_user_cannot_delete_employee_of_admin_user(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		hr_user = make_fenced_user("employee-hr@example.com", ["HR User"])
		manager = make_fenced_user("employee-deleted-manager@example.com", ["System Manager"])
		frappe.db.delete("Employee", {"user_id": manager})
		employee = make_employee(manager, company="_Test Company", create_user_permission=1)

		with as_user(hr_user):
			self.assertRaises(frappe.PermissionError, frappe.delete_doc, "Employee", employee)

		self.assertTrue(frappe.db.exists("Employee", employee))
		self.assertTrue(
			frappe.db.exists("User Permission", {"allow": "Employee", "for_value": employee, "user": manager})
		)

	def test_hr_user_cannot_move_admin_user_restrictions_to_another_company(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		hr_user = make_fenced_user("employee-hr@example.com", ["HR User"])
		manager = make_fenced_user("employee-moved-manager@example.com", ["System Manager"])
		frappe.db.delete("Employee", {"user_id": manager})
		employee = make_employee(manager, company="_Test Company", create_user_permission=1)

		with as_user(hr_user):
			employee_doc = frappe.get_doc("Employee", employee)
			employee_doc.company = "_Test Company 1"
			employee_doc.department = None
			self.assertRaises(frappe.PermissionError, employee_doc.save)

	def test_create_user_for_left_employee_is_disabled(self):
		from erpnext.setup.doctype.employee.employee import create_user

		employee = new_employee("")
		employee.update({"first_name": "Former Employee", "status": "Left", "relieving_date": "2024-01-01"})
		employee.insert()

		user = create_user(employee.name, "employee-left-created@example.com", create_user_permission=1)

		self.assertEqual(frappe.db.get_value("User", user, "enabled"), 0)
		self.assertIn("Employee", frappe.get_roles(user))
		self.assertTrue(
			frappe.db.exists(
				"User Permission", {"allow": "Employee", "for_value": employee.name, "user": user}
			)
		)

	def test_hr_roles_create_employee_users(self):
		from erpnext.setup.doctype.employee.employee import create_user
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		for role in ("HR User", "HR Manager"):
			hr_user = make_fenced_user(f"employee-create-{frappe.scrub(role)}@example.com", [role])
			employee = new_employee("")
			employee.first_name = role
			employee.insert()

			with as_user(hr_user):
				user = create_user(
					employee.name,
					f"employee-created-by-{frappe.scrub(role)}@example.com",
					create_user_permission=1,
				)

				automatic = new_employee("")
				automatic.update(
					{
						"first_name": f"Auto {role}",
						"personal_email": f"employee-auto-created-by-{frappe.scrub(role)}@example.com",
						"create_user_automatically": 1,
						"create_user_permission": 1,
					}
				)
				automatic.insert()

			for created_user in (user, automatic.reload().user_id):
				self.assertIn("Employee", frappe.get_roles(created_user))

	def test_disabled_department_cannot_be_assigned(self):
		department = frappe.get_doc(
			{
				"doctype": "Department",
				"department_name": "Employee Disabled Department",
				"company": "_Test Company",
			}
		).insert()
		employee = frappe.get_doc(
			"Employee",
			make_employee(
				"test_disabled_department@company.com",
				company="_Test Company",
				department=department.name,
			),
		)
		other_doc = frappe.get_doc(
			"Employee",
			make_employee(
				"test_other_department@company.com", company="_Test Company", department=department.name
			),
		)
		department.disabled = 1
		department.save()

		# Existing assignments remain valid until the department link changes.
		employee.save()
		other_doc.department = None
		other_doc.save()
		other_doc.department = department.name
		with self.assertRaisesRegex(frappe.ValidationError, "disabled Department"):
			other_doc.save()

		with self.assertRaisesRegex(frappe.ValidationError, "disabled Department"):
			frappe.get_doc(
				{
					"doctype": "Employee",
					"first_name": "Disabled Department Test",
					"company": "_Test Company",
					"department": department.name,
					"gender": "Female",
					"date_of_birth": "1990-05-08",
					"date_of_joining": "2013-01-01",
				}
			).insert()

	def test_salary_currency_set_from_company(self):
		employee = make_employee("test_emp_salary_currency@company.com", company="_Test Company 1")
		self.assertEqual(frappe.db.get_value("Employee", employee, "salary_currency"), "USD")

	def test_salary_currency_not_overridden_if_set(self):
		employee = make_employee(
			"test_emp_salary_currency_set@company.com",
			company="_Test Company 1",
			salary_currency="EUR",
		)
		self.assertEqual(frappe.db.get_value("Employee", employee, "salary_currency"), "EUR")

	def test_create_user_automatically(self):
		def get_new_employee(email: str, create_user_permission: int):
			return frappe.get_doc(
				{
					"doctype": "Employee",
					"first_name": "Test Auto User 1",
					"company": "_Test Company",
					"date_of_birth": "2000-05-08",
					"date_of_joining": "2013-01-01",
					"gender": "Female",
					"personal_email": email,
					"status": "Active",
					"create_user_automatically": 1,
					"create_user_permission": create_user_permission,
				}
			).insert()

		employee1 = get_new_employee("test_auto_user1@example.com", True)
		user = frappe.db.get_value("User", "test_auto_user1@example.com")
		self.assertTrue(user)
		self.assertEqual(employee1.user_id, user)

		# Verify user permissions are created
		self.assertTrue(
			frappe.db.exists(
				"User Permission", {"allow": "Employee", "for_value": employee1.name, "user": user}
			)
		)
		self.assertTrue(
			frappe.db.exists(
				"User Permission", {"allow": "Company", "for_value": employee1.company, "user": user}
			)
		)

		# Test disabled create_user_permission
		employee2 = get_new_employee("test_auto_user2@example.com", False)
		user2 = frappe.db.get_value("User", "test_auto_user2@example.com")
		self.assertTrue(user2)
		self.assertEqual(employee2.user_id, user2)

		# Verify user permissions are not created
		self.assertFalse(
			frappe.db.exists(
				"User Permission", {"allow": "Employee", "for_value": employee2.name, "user": user2}
			)
		)
		self.assertFalse(
			frappe.db.exists(
				"User Permission", {"allow": "Company", "for_value": employee2.company, "user": user2}
			)
		)

	def test_is_holiday_passes_date_to_holiday_list_override(self):
		override = MagicMock(return_value=None)
		with (
			patch("frappe.get_hooks", return_value=["holiday_list.override"]),
			patch("frappe.get_attr", return_value=override),
		):
			is_holiday("_T-Employee-00001", date="2026-01-01")

		override.assert_called_once_with("_T-Employee-00001", True, "2026-01-01")

	def test_get_employee_emails_returns_user_email(self):
		from frappe.core.doctype.user.test_user import test_user

		with test_user(roles=["Employee"], generated_id=True) as user:
			employee = new_employee(user.email)
			employee.user_id = None
			employee.insert()
			# linking through on_update re-saves the user, which a generated-ID user can't survive
			employee.db_set("user_id", user.name)

			self.assertEqual(get_employee_emails([employee.name]), [user.email])

	def test_preferred_email_of_user_id_is_the_user_email(self):
		from frappe.core.doctype.user.test_user import test_user

		with test_user(roles=["Employee"], generated_id=True) as user:
			employee = new_employee(user.name)
			employee.prefered_contact_email = "User Email"
			employee.set_preferred_email()

			self.assertEqual(employee.prefered_email, user.email)

	def test_create_user_refuses_email_of_user_with_generated_id(self):
		from frappe.core.doctype.user.test_user import test_user

		from erpnext.setup.doctype.employee.employee import create_user

		with test_user(roles=["Employee"], generated_id=True) as user:
			employee = new_employee(user.email)
			employee.user_id = None
			employee.insert()

			with self.assertRaisesRegex(frappe.ValidationError, "Link that user"):
				create_user(employee.name, user.email)

	def test_contact_details_fall_back_to_the_users_email(self):
		from frappe.core.doctype.user.test_user import test_user

		from erpnext.setup.doctype.employee.employee import _get_contact_details

		with test_user(roles=["Employee"], generated_id=True) as user:
			employee = new_employee(user.email)
			employee.user_id = None
			employee.insert()
			# linking through on_update re-saves the user, which a generated-ID user can't survive
			employee.db_set("user_id", user.name)

			self.assertEqual(_get_contact_details(employee.name)["contact_email"], user.email)

	def test_employee_emails_of_administrator_fall_back_to_company_email(self):
		employee = new_employee("_test_admin_employee@example.com")
		employee.user_id = None
		employee.company_email = "_test_admin_employee@example.com"
		employee.insert()
		employee.db_set("user_id", "Administrator")

		self.assertEqual(get_employee_emails([employee.name]), ["_test_admin_employee@example.com"])

	def test_changing_a_users_email_updates_their_preferred_email(self):
		from frappe.core.doctype.user.test_user import test_user

		from erpnext.setup.doctype.employee.employee import update_preferred_email

		with test_user(roles=["Employee"], generated_id=True) as user:
			employee = new_employee(user.email)
			employee.user_id = None
			employee.insert()
			# linking through on_update re-saves the user, which a generated-ID user can't survive
			employee.db_set({"user_id": user.name, "prefered_contact_email": "User Email"})

			user_doc = frappe.get_doc("User", user.name)
			user_doc.load_doc_before_save()
			user_doc.email = "_test_changed_email@example.com"
			update_preferred_email(user_doc)

			self.assertEqual(
				frappe.db.get_value("Employee", employee.name, "prefered_email"),
				"_test_changed_email@example.com",
			)


def new_employee(user_id: str):
	return frappe.get_doc(
		doctype="Employee",
		first_name=user_id,
		company="_Test Company",
		user_id=user_id,
		date_of_birth="1990-05-08",
		date_of_joining="2013-01-01",
		gender="Female",
	)


def make_user(user):
	if not frappe.db.get_value("User", user):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": user,
				"first_name": user,
				"new_password": "password",
				"send_welcome_email": 0,
				"roles": [{"doctype": "Has Role", "role": "Employee"}],
			}
		).insert()


def make_employee(user, company=None, **kwargs):
	make_user(user)

	if not frappe.db.get_value("Employee", {"user_id": user}):
		employee = frappe.get_doc(
			{
				"doctype": "Employee",
				"naming_series": "EMP-",
				"first_name": user,
				"company": company or erpnext.get_default_company(),
				"user_id": user,
				"date_of_birth": "1990-05-08",
				"date_of_joining": "2013-01-01",
				"department": frappe.db.get_value(
					"Department", {"company": company or erpnext.get_default_company()}
				),
				"gender": "Female",
				"company_email": user,
				"prefered_contact_email": "Company Email",
				"prefered_email": user,
				"status": "Active",
				"employment_type": "Intern",
			}
		)
		if kwargs:
			employee.update(kwargs)
		employee.insert()
		return employee.name
	else:
		employee = frappe.get_doc("Employee", {"employee_name": user})
		employee.update(kwargs)
		employee.status = "Active"
		employee.save()
		return employee.name
