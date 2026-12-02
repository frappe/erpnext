from unittest.mock import patch

import frappe
from frappe.core.doctype.user.user import User

from erpnext.tests.utils import ERPNextTestSuite


class TestSetDefaultRole(ERPNextTestSuite):
	def make_party_user(self, email, party_doctype, party, **user_fields):
		frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "Portal",
				"email_ids": [{"email_id": email, "is_primary": 1}],
				"links": [{"link_doctype": party_doctype, "link_name": party}],
			}
		).insert()
		return frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Portal",
				"send_welcome_email": 0,
				**user_fields,
			}
		).insert()

	def test_every_user_saved_in_a_request_gets_party_role(self):
		supplier_user = self.make_party_user("test_portal_supplier@example.com", "Supplier", "_Test Supplier")
		customer_user = self.make_party_user("test_portal_customer@example.com", "Customer", "_Test Customer")

		self.assertIn("Supplier", frappe.get_roles(supplier_user.name))
		self.assertIn("Customer", frappe.get_roles(customer_user.name))

	def test_role_profile_user_keeps_profile_roles(self):
		role_profile = frappe.get_doc(
			{
				"doctype": "Role Profile",
				"role_profile": "_Test Portal Profile",
				"roles": [{"role": "Accounts User"}],
			}
		).insert()
		with patch.object(User, "add_roles") as add_roles:
			user = self.make_party_user(
				"test_portal_profile@example.com",
				"Supplier",
				"_Test Supplier",
				role_profiles=[{"role_profile": role_profile.name}],
			)

		add_roles.assert_not_called()
		self.assertIn("Accounts User", frappe.get_roles(user.name))
		self.assertNotIn("Supplier", frappe.get_roles(user.name))
