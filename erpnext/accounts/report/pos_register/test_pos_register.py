# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from erpnext.accounts.doctype.pos_profile.test_pos_profile import make_pos_profile
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.report.pos_register.pos_register import execute
from erpnext.selling.doctype.customer.test_customer import make_customer

PAYMENT_ACCOUNTS = {
	"Cash": "Cash - _TC",
	"_Test POS Register Card": "_Test Bank - _TC",
	"_Test POS Register Drawer": "Cash - _TC",
}


class TestPOSRegister(FrappeTestCase):
	def setUp(self):
		self.pos_profile = make_pos_profile().name
		make_card_mode_of_payment()
		make_cash_drawer_mode_of_payment()

	def tearDown(self):
		frappe.db.rollback()

	def test_report_executes(self):
		# Smoke-guards the raw-SQL -> query-builder port: the report's POS Invoice query must
		# compile and run on both MariaDB and postgres (it returns columns + a row list either way).
		company = frappe.db.get_value("Company", {}, "name")
		columns, data = execute(
			frappe._dict({"company": company, "from_date": add_days(today(), -365), "to_date": today()})
		)
		self.assertTrue(columns)
		self.assertIsInstance(data, list)

	def test_sales_invoices_made_at_the_pos_are_listed(self):
		invoice = self.make_pos_sales_invoice({"Cash": 1000})
		consolidated = self.make_pos_sales_invoice({"Cash": 1000})
		frappe.db.set_value("Sales Invoice", consolidated.name, "is_consolidated", 1)

		rows = self.run_report(group_by="")
		self.assertEqual(
			[(row.invoice_type, row.pos_invoice) for row in rows], [("Sales Invoice", invoice.name)]
		)

	def test_payment_method_grouping_counts_each_grand_total_once(self):
		self.make_pos_sales_invoice({"Cash": 600, "_Test POS Register Card": 400})
		self.make_pos_sales_invoice({"Cash": 500}, rate=500)

		subtotals = [row for row in self.run_report(group_by="Payment Method") if row.get("bold")]
		self.assertEqual(
			[(row["mode_of_payment"], row["grand_total"], row["paid_amount"]) for row in subtotals],
			[("Cash", 1500, 1100), ("_Test POS Register Card", 0, 400)],
		)

	def test_change_is_deducted_in_company_currency(self):
		self.make_pos_sales_invoice(
			{"Cash": 15},
			rate=10,
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)

		for group_by in ("Customer", "Payment Method"):
			row = self.run_report(group_by=group_by)[0]
			self.assertEqual((row.grand_total, row.paid_amount), (500, 500))

	def test_change_is_deducted_once_with_two_cash_payments(self):
		self.make_pos_sales_invoice({"Cash": 600, "_Test POS Register Drawer": 500})

		rows = self.run_report(group_by="Payment Method")
		paid = {row.mode_of_payment: row.paid_amount for row in rows if not row.get("bold") and row}
		self.assertEqual(paid, {"Cash": 500, "_Test POS Register Drawer": 500})

	def test_subtotals_include_only_permitted_invoices(self):
		self.make_pos_sales_invoice({"Cash": 1000})
		self.make_pos_sales_invoice(
			{"Cash": 7000}, rate=7000, customer=make_customer("_Test POS Register Customer")
		)
		user = make_user_restricted_to_customer("_Test Customer")

		frappe.set_user(user)
		try:
			rows = self.run_report(group_by="POS Profile", pos_profile=None)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual([row.get("grand_total") for row in rows if row], [1000, 1000])

	def test_report_runs_for_user_without_system_manager(self):
		from frappe.desk.query_report import generate_report_result

		invoice = self.make_pos_sales_invoice({"Cash": 1000})
		user = make_user_restricted_to_customer("_Test Customer")
		filters = {"company": "_Test Company", "from_date": today(), "to_date": today(), "group_by": ""}

		frappe.set_user(user)
		try:
			result = generate_report_result(frappe.get_doc("Report", "POS Register"), filters)["result"]
		finally:
			frappe.set_user("Administrator")
		self.assertIn(invoice.name, [row.get("pos_invoice") for row in result])

	def test_if_owner_role_lists_only_own_invoices(self):
		self.make_pos_sales_invoice({"Cash": 1000})
		own_invoice = self.make_pos_sales_invoice({"Cash": 3000}, rate=3000)
		user = make_user_with_if_owner_access("Sales Invoice")
		frappe.db.set_value("Sales Invoice", own_invoice.name, "owner", user)
		self.addCleanup(frappe.clear_cache, doctype="Sales Invoice")

		frappe.set_user(user)
		try:
			rows = self.run_report(group_by="")
		finally:
			frappe.set_user("Administrator")
		self.assertEqual([row.pos_invoice for row in rows], [own_invoice.name])

	def make_pos_sales_invoice(self, payments, rate=1000, **args):
		si = create_sales_invoice(rate=rate, do_not_save=True, **args)
		si.update({"is_pos": 1, "pos_profile": self.pos_profile, "account_for_change_amount": "Cash - _TC"})
		for mode_of_payment, amount in payments.items():
			si.append(
				"payments",
				{
					"mode_of_payment": mode_of_payment,
					"account": PAYMENT_ACCOUNTS[mode_of_payment],
					"amount": amount,
				},
			)
		si.insert()
		si.submit()
		return si

	def run_report(self, **filters):
		filters = {
			"company": "_Test Company",
			"from_date": today(),
			"to_date": today(),
			"pos_profile": self.pos_profile,
			**filters,
		}
		return execute(frappe._dict(filters))[1]


def make_card_mode_of_payment():
	if not frappe.db.exists("Mode of Payment", "_Test POS Register Card"):
		frappe.get_doc(
			{
				"doctype": "Mode of Payment",
				"mode_of_payment": "_Test POS Register Card",
				"type": "Bank",
				"accounts": [{"company": "_Test Company", "default_account": "_Test Bank - _TC"}],
			}
		).insert()


def make_cash_drawer_mode_of_payment():
	if not frappe.db.exists("Mode of Payment", "_Test POS Register Drawer"):
		frappe.get_doc(
			{
				"doctype": "Mode of Payment",
				"mode_of_payment": "_Test POS Register Drawer",
				"type": "Cash",
				"accounts": [{"company": "_Test Company", "default_account": "Cash - _TC"}],
			}
		).insert()


def make_user_restricted_to_customer(customer):
	user = "test_pos_register@example.com"
	if not frappe.db.exists("User", user):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": user,
				"first_name": "POS Register",
				"send_welcome_email": 0,
				"roles": [{"role": "Accounts User"}],
			}
		).insert()
	frappe.permissions.add_user_permission("Customer", customer, user)
	return user


def make_user_with_if_owner_access(doctype):
	from frappe.permissions import add_permission, update_permission_property

	role = "_Test POS Register Owner Role"
	if not frappe.db.exists("Role", role):
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
	add_permission(doctype, role)
	update_permission_property(doctype, role, 0, "if_owner", 1)

	user = "test_pos_register_owner@example.com"
	if not frappe.db.exists("User", user):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": user,
				"first_name": "POS Register Owner",
				"send_welcome_email": 0,
				"roles": [{"role": role}],
			}
		).insert()
	return user
