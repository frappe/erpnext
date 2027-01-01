# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.handler import execute_cmd
from frappe.utils import set_request

from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	BLANK_ACCOUNTING_DIMENSION,
	get_accounting_dimensions,
	get_checks_for_pl_and_bs_accounts,
	get_dimension_filter_sql_condition,
	get_dimension_filter_values,
	get_dimensions,
	get_dimensions_for_user,
)
from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.tests.permission_test_utils import as_user, make_fenced_user
from erpnext.tests.utils import ERPNextTestSuite

GET_DIMENSIONS = "erpnext.accounts.doctype.accounting_dimension.accounting_dimension.get_dimensions"


class TestAccountingDimension(ERPNextTestSuite):
	def test_dimension_lookups_refresh_after_changes(self):
		dimension = frappe.get_doc("Accounting Dimension", "Location")
		original_disabled = dimension.disabled
		original_mandatory = dimension.dimension_defaults[0].mandatory_for_bs
		try:
			dimension.disabled = 0
			dimension.save()
			dimensions = get_accounting_dimensions(as_list=False)
			checks = get_checks_for_pl_and_bs_accounts()
			with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
				self.assertEqual(get_accounting_dimensions(), [d.fieldname for d in dimensions])
				self.assertEqual(get_checks_for_pl_and_bs_accounts(), checks)
				self.assertEqual(queries.call_count, 0)

			dimensions[0].fieldname = "changed"
			checks[0].mandatory_for_bs = "changed"
			self.assertNotIn("changed", get_accounting_dimensions())
			self.assertNotIn("changed", [d.mandatory_for_bs for d in get_checks_for_pl_and_bs_accounts()])

			dimension.dimension_defaults[0].mandatory_for_bs = not original_mandatory
			dimension.save()
			self.assertEqual(
				next(
					d.mandatory_for_bs
					for d in get_checks_for_pl_and_bs_accounts()
					if d.fieldname == dimension.fieldname
					and d.company == dimension.dimension_defaults[0].company
				),
				not original_mandatory,
			)

			dimension.disabled = 1
			dimension.save()
			self.assertNotIn(dimension.fieldname, get_accounting_dimensions())
			self.assertNotIn(dimension.fieldname, [d.fieldname for d in get_checks_for_pl_and_bs_accounts()])
		finally:
			dimension.disabled = original_disabled
			dimension.dimension_defaults[0].mandatory_for_bs = original_mandatory
			dimension.save()

	def test_blank_dimension_filter_sql_condition(self):
		condition, values = get_dimension_filter_sql_condition(
			"department",
			f'["_Test Department - _TC", "{BLANK_ACCOUNTING_DIMENSION}"]',
		)

		self.assertEqual(
			condition,
			"(department IN (?) OR (department IS NULL OR department = ''))",
		)
		self.assertEqual(values, ["_Test Department - _TC"])

	def test_dimension_filter_values_preserve_plain_string_names(self):
		values, include_blank = get_dimension_filter_values("null")

		self.assertEqual(values, ["null"])
		self.assertFalse(include_blank)

		values, include_blank = get_dimension_filter_values("__blank__")

		self.assertEqual(values, ["__blank__"])
		self.assertFalse(include_blank)

	def test_client_dimension_defaults_only_for_companies_the_user_can_see(self):
		add_dimension_default("Department", "_Test Company 1", "_Test Department 1 - _TC1")
		limited_user = make_fenced_user(
			"_test_dimension_limited@example.com", ["Accounts User"], [("Company", "_Test Company")]
		)
		stock_user = make_fenced_user("_test_dimension_stock@example.com", ["Stock User"])
		dimensions = get_dimensions()[0]

		self.addCleanup(setattr, frappe.local, "request", None)
		with as_user(limited_user):
			limited_dimensions, limited_defaults = get_dimensions_for_user()
			# client scripts call the old path, which the hooks send to get_dimensions_for_user
			set_request(method="GET", path=f"/api/method/{GET_DIMENSIONS}")
			self.assertEqual(execute_cmd(GET_DIMENSIONS)[1], limited_defaults)
		self.assertEqual(limited_dimensions, dimensions)
		self.assertEqual(set(limited_defaults), {"_Test Company"})

		with as_user(stock_user):
			stock_dimensions, stock_defaults = get_dimensions_for_user(with_cost_center_and_project="true")
		self.assertEqual(stock_defaults["_Test Company 1"], {"department": "_Test Department 1 - _TC1"})
		self.assertEqual(
			[d.fieldname for d in stock_dimensions][-2:],
			["cost_center", "project"],
		)

	def test_client_dimension_lookup_refuses_website_users(self):
		website_user = make_fenced_user("_test_dimension_website@example.com", [])
		self.addCleanup(setattr, frappe.local, "request", None)

		with as_user(website_user):
			self.assertRaises(frappe.PermissionError, get_dimensions_for_user)

			set_request(method="GET", path=f"/api/method/{GET_DIMENSIONS}")
			self.assertRaises(frappe.PermissionError, execute_cmd, GET_DIMENSIONS)

			# server code keeps the unscoped lookup for any user
			self.assertIn("_Test Company", get_dimensions()[1])

	def test_dimension_against_sales_invoice(self):
		si = create_sales_invoice(do_not_save=1)

		si.location = "Block 1"
		si.append(
			"items",
			{
				"item_code": "_Test Item",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"rate": 100,
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"department": "_Test Department - _TC",
				"location": "Block 1",
			},
		)

		si.save()
		si.submit()

		gle = frappe.get_doc("GL Entry", {"voucher_no": si.name, "account": "Sales - _TC"})

		self.assertEqual(gle.get("department"), "_Test Department - _TC")

	def test_dimension_against_journal_entry(self):
		je = make_journal_entry("Sales - _TC", "Sales Expenses - _TC", 500, save=False)
		je.accounts[0].update({"department": "_Test Department - _TC"})
		je.accounts[1].update({"department": "_Test Department - _TC"})

		je.accounts[0].update({"location": "Block 1"})
		je.accounts[1].update({"location": "Block 1"})

		je.save()
		je.submit()

		gle = frappe.get_doc("GL Entry", {"voucher_no": je.name, "account": "Sales - _TC"})
		gle1 = frappe.get_doc("GL Entry", {"voucher_no": je.name, "account": "Sales Expenses - _TC"})
		self.assertEqual(gle.get("department"), "_Test Department - _TC")
		self.assertEqual(gle1.get("department"), "_Test Department - _TC")

	def test_dimension_filter_options_follow_dimensions(self):
		def filter_options():
			meta = frappe.get_meta("Accounting Dimension Filter")
			return meta.get_field("accounting_dimension").options.split("\n")

		dimension = frappe.get_doc({"doctype": "Accounting Dimension", "document_type": "Driver"}).insert()
		self.assertIn("Driver", filter_options())

		dimension.disabled = 1
		dimension.save()
		self.assertIn("Driver", filter_options())

		frappe.get_doc(
			{
				"doctype": "Accounting Dimension Filter",
				"accounting_dimension": "Driver",
				"allow_or_restrict": "Restrict",
				"apply_restriction_on_values": 0,
				"company": "_Test Company",
				"accounts": [{"applicable_on_account": "Sales - _TC"}],
			}
		).insert()

		dimension.delete()
		self.assertNotIn("Driver", filter_options())
		self.assertFalse(frappe.db.exists("Accounting Dimension Filter", {"accounting_dimension": "Driver"}))

	def test_child_table_not_allowed_as_dimension(self):
		dimension = frappe.get_doc({"doctype": "Accounting Dimension", "document_type": "Sales Team"})
		self.assertRaises(frappe.ValidationError, dimension.insert)

	def test_dimension_not_allowed_when_disabled(self):
		frappe.db.set_single_value("Accounts Settings", "enable_accounting_dimensions", 0)
		dimension = frappe.get_doc({"doctype": "Accounting Dimension", "document_type": "Customer Group"})
		self.assertRaisesRegex(frappe.ValidationError, "Accounting Dimensions are disabled", dimension.insert)

	def test_patch_enables_dimensions_if_in_use(self):
		from erpnext.accounts.doctype.accounts_settings.accounts_settings import (
			create_property_setter_for_hiding_field,
		)
		from erpnext.patches.v16_0.enable_accounting_dimensions import execute

		def run_patch():
			frappe.db.set_single_value("Accounts Settings", "enable_accounting_dimensions", 0)
			execute()
			return frappe.db.get_single_value("Accounts Settings", "enable_accounting_dimensions")

		# sections hidden by the toggle
		create_property_setter_for_hiding_field("GL Entry", "accounting_dimensions_section", 1)
		self.assertFalse(run_patch())

		# upgraded site: sections were never hidden
		frappe.db.delete(
			"Property Setter", {"doc_type": "GL Entry", "field_name": "accounting_dimensions_section"}
		)
		self.assertTrue(run_patch())

		frappe.db.delete("Accounting Dimension")
		self.assertFalse(run_patch())

	def test_single_doctype_not_allowed_as_dimension(self):
		dimension = frappe.get_doc({"doctype": "Accounting Dimension", "document_type": "Selling Settings"})
		self.assertRaises(frappe.ValidationError, dimension.insert)

	def test_non_scalar_dimension_value_skipped_in_gl_dict(self):
		si = create_sales_invoice(do_not_save=1)

		si.department = "_Test Department - _TC"
		self.assertEqual(si.get_gl_dict({}).get("department"), "_Test Department - _TC")

		si.department = ["_Test Department - _TC"]
		self.assertNotIn("department", si.get_gl_dict({}))

	def test_resave_does_not_warn_about_its_own_fields(self):
		frappe.clear_messages()
		frappe.get_doc("Accounting Dimension", "Location").save()
		self.assertFalse([m for m in frappe.message_log if m.get("title") == "Fieldname Conflict"])

	def test_mandatory(self):
		location = frappe.get_doc("Accounting Dimension", "Location")
		location.dimension_defaults[0].mandatory_for_bs = True
		location.save()

		si = create_sales_invoice(do_not_save=1)
		si.append(
			"items",
			{
				"item_code": "_Test Item",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"rate": 100,
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"location": "",
			},
		)

		si.save()
		self.assertRaises(frappe.ValidationError, si.submit)


def add_dimension_default(dimension, company, default_dimension):
	dimension_doc = frappe.get_doc("Accounting Dimension", dimension)
	frappe.get_doc(
		{
			"doctype": "Accounting Dimension Detail",
			"parent": dimension_doc.name,
			"parenttype": "Accounting Dimension",
			"parentfield": "dimension_defaults",
			"idx": len(dimension_doc.dimension_defaults) + 1,
			"company": company,
			"reference_document": dimension_doc.document_type,
			"default_dimension": default_dimension,
		}
	).db_insert()
