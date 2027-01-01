# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt
import datetime
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, get_datetime, getdate, now_datetime, nowdate

from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.projects.doctype.task.test_task import create_task
from erpnext.projects.doctype.timesheet.timesheet import (
	OverlapError,
	get_projectwise_timesheet_data,
	make_sales_invoice,
)
from erpnext.setup.doctype.employee.test_employee import make_employee
from erpnext.tests.permission_test_utils import (
	OTHER_COMPANY,
	as_user,
	assert_refused,
	assert_refused_for_names,
	make_company_fenced_user,
	make_fenced_user,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestTimesheet(ERPNextTestSuite):
	def test_get_projectwise_timesheet_data_without_allowed_projects(self):
		with patch("frappe.get_list", side_effect=[["TS-0001"], []]):
			self.assertEqual(get_projectwise_timesheet_data(), [])

	def test_time_log_with_empty_project_and_sales_invoice_is_unbilled(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1)
		time_log = timesheet.time_logs[0].name
		frappe.db.set_value("Timesheet Detail", time_log, {"project": "", "sales_invoice": ""})

		self.assertEqual(
			[log.name for log in get_projectwise_timesheet_data(parent=timesheet.name)], [time_log]
		)

	def test_timesheet_post_update(self):
		frappe.get_doc(
			{
				"doctype": "Property Setter",
				"doctype_or_field": "DocField",
				"doc_type": "Timesheet",
				"field_name": "time_logs",
				"property": "allow_on_submit",
				"property_type": "Check",
				"value": "1",
			}
		).insert(ignore_permissions=True)

		task = create_task("Test Task 1")

		timesheet = frappe.new_doc("Timesheet")
		timesheet.append(
			"time_logs",
			{
				"task": task.name,
				"from_time": now_datetime(),
				"to_time": now_datetime() + datetime.timedelta(hours=1),
				"company": "_Test Company",
			},
		)

		timesheet.save()
		timesheet.submit()
		task.reload()
		self.assertEqual(task.actual_time, 1)
		timesheet.append(
			"time_logs",
			{
				"task": task.name,
				"from_time": now_datetime() + datetime.timedelta(hours=1),
				"to_time": now_datetime() + datetime.timedelta(hours=3),
				"hours": 2,
			},
		)

		timesheet.save()
		task.reload()
		self.assertEqual(task.actual_time, 3)

		frappe.db.delete(
			"Property Setter",
			{"doc_type": "Timesheet", "field_name": "time_logs", "property": "allow_on_submit"},
		)

	def test_task_status_follows_its_remaining_time_logs(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		task = create_task("_Test Timesheet Status Task")

		def log_time(completed=0):
			timesheet = make_timesheet(emp, simulate=True, task=task.name, do_not_submit=True)
			timesheet.time_logs[0].completed = completed
			return timesheet.submit()

		def task_status():
			return frappe.db.get_value("Task", task.name, "status")

		log_time().cancel()
		self.assertEqual(task_status(), "Open")

		completed = log_time(completed=1)
		later = log_time()
		self.assertEqual(task_status(), "Completed")
		later.cancel()
		self.assertEqual(task_status(), "Completed")

		frappe.db.set_value("Task", task.name, "status", "Cancelled")
		completed.cancel()
		self.assertEqual(task_status(), "Cancelled")

	def test_task_completed_by_a_time_log_is_completed_on_the_log_date(self):
		emp = make_employee("test_employee_completed_on@salary.com", company="_Test Company")
		task = create_task("_Test Timesheet Completed On Task")

		log = log_task_time(emp, task.name, days_ago=10, completed=1)

		task.reload()
		self.assertEqual(task.status, "Completed")
		self.assertEqual(getdate(task.completed_on), getdate(log.to_time))

	def test_task_completed_on_ignores_later_unchecked_time_logs(self):
		emp = make_employee("test_employee_completed_on@salary.com", company="_Test Company")
		task = create_task("_Test Timesheet Completed On Backdated Task")

		log_task_time(emp, task.name, days_ago=5)
		completed_log = log_task_time(emp, task.name, days_ago=10, completed=1)

		task.reload()
		self.assertEqual(task.status, "Completed")
		self.assertEqual(getdate(task.completed_on), getdate(completed_log.to_time))

	def test_timesheet_base_amount(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1)

		self.assertEqual(timesheet.time_logs[0].base_billing_rate, 50)
		self.assertEqual(timesheet.time_logs[0].base_costing_rate, 20)
		self.assertEqual(timesheet.time_logs[0].base_billing_amount, 100)
		self.assertEqual(timesheet.time_logs[0].base_costing_amount, 40)

	def test_base_amounts_use_the_exchange_rate_being_saved(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		with patch_usd_rate(2):
			timesheet = make_timesheet(
				emp,
				simulate=True,
				is_billable=1,
				exchange_rate=3,
				do_not_submit=True,
				timesheet_currency="USD",
			)

		# 50 INR is billed as 25 USD a hour and kept at the typed rate of 3
		self.assertEqual(timesheet.exchange_rate, 3)
		self.assertEqual(timesheet.time_logs[0].base_billing_amount, 150)
		self.assertEqual(timesheet.base_total_billable_amount, 150)

	def test_exchange_rate_follows_a_changed_currency(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		with patch_usd_rate(80):
			timesheet = make_timesheet(
				emp, simulate=True, is_billable=1, do_not_submit=True, timesheet_currency="USD"
			)

		with patch("erpnext.projects.doctype.timesheet.timesheet.get_exchange_rate", return_value=90):
			timesheet.currency = "EUR"
			timesheet.save()

		self.assertEqual(timesheet.exchange_rate, 90)

	def test_billing_hours_follow_changed_hours(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True)

		row = timesheet.time_logs[0]
		row.to_time = add_to_date(row.from_time, hours=3)
		timesheet.save()

		self.assertEqual(timesheet.time_logs[0].billing_hours, 3)

	def test_billing_hours_follow_hours_sent_without_to_time(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True)

		row = timesheet.time_logs[0]
		row.hours = 3
		row.to_time = None
		timesheet.save()

		self.assertEqual(timesheet.time_logs[0].billing_hours, 3)

	def test_billing_hours_are_kept_when_a_log_moves(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = frappe.get_doc(
			{
				"doctype": "Timesheet",
				"company": "_Test Company",
				"employee": emp,
				"time_logs": [
					{"is_billable": 1, "from_time": now_datetime(), "hours": 1 / 3, "billing_hours": 0.25}
				],
			}
		).insert()

		row = timesheet.time_logs[0]
		row.from_time = add_to_date(row.from_time, days=1)
		row.to_time = add_to_date(row.to_time, days=1)
		timesheet.save()

		self.assertEqual(timesheet.time_logs[0].billing_hours, 0.25)

	def test_rates_follow_a_changed_employee(self):
		timesheet, other = make_timesheet_and_employee_with_rates()

		timesheet.employee = other
		timesheet.save()

		row = timesheet.time_logs[0]
		self.assertEqual((row.billing_rate, row.costing_rate), (70, 30))

	def test_rate_changed_with_the_employee_is_kept(self):
		timesheet, other = make_timesheet_and_employee_with_rates()

		timesheet.employee = other
		timesheet.time_logs[0].billing_rate = 55
		timesheet.save()

		row = timesheet.time_logs[0]
		self.assertEqual((row.billing_rate, row.costing_rate), (55, 30))

	def test_company_currency_timesheet_resets_a_foreign_exchange_rate(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(
			emp, simulate=True, is_billable=1, exchange_rate=83, do_not_submit=True, timesheet_currency="INR"
		)

		self.assertEqual(timesheet.exchange_rate, 1)
		self.assertEqual(timesheet.base_total_billable_amount, 100)
		self.assertEqual(timesheet.base_total_costing_amount, 40)

	def test_foreign_currency_timesheet_fetches_a_missing_exchange_rate(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		with patch_usd_rate(2):
			timesheet = make_timesheet(
				emp, simulate=True, is_billable=1, do_not_submit=True, timesheet_currency="USD"
			)

		self.assertEqual(timesheet.exchange_rate, 2)
		self.assertEqual(timesheet.total_billable_amount, 50)
		self.assertEqual(timesheet.base_total_billable_amount, 100)
		self.assertEqual(timesheet.base_total_costing_amount, 40)

	def test_foreign_currency_timesheet_keeps_an_exchange_rate_of_one(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		with patch_usd_rate(80):
			timesheet = make_timesheet(
				emp, simulate=True, exchange_rate=1, do_not_submit=True, timesheet_currency="USD"
			)
			timesheet.save()

		self.assertEqual(timesheet.exchange_rate, 1)
		self.assertEqual(timesheet.base_total_costing_amount, timesheet.total_costing_amount)

	def test_currency_change_keeps_the_worth_of_the_rates(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True)
		self.assertEqual(timesheet.base_total_billable_amount, 100)

		# 50 and 20 INR a hour become 25 and 10 USD at 2 INR a USD
		timesheet.currency = "USD"
		timesheet.exchange_rate = 2
		timesheet.save()

		self.assertEqual(timesheet.time_logs[0].billing_rate, 25)
		self.assertEqual(timesheet.time_logs[0].costing_rate, 10)
		self.assertEqual(timesheet.total_billable_amount, 50)
		self.assertEqual(timesheet.base_total_billable_amount, 100)
		self.assertEqual(timesheet.base_total_costing_amount, 40)

		# and the same INR rates again on the way back
		timesheet.currency = "INR"
		timesheet.save()

		self.assertEqual(timesheet.time_logs[0].billing_rate, 50)
		self.assertEqual(timesheet.time_logs[0].costing_rate, 20)
		self.assertEqual(timesheet.base_total_billable_amount, 100)

	def test_currency_change_keeps_a_rate_set_in_the_new_currency(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True)

		timesheet.currency = "USD"
		timesheet.exchange_rate = 2
		timesheet.time_logs[0].billing_rate = 30
		timesheet.save()

		# only the costing rate was left as it was
		self.assertEqual(timesheet.time_logs[0].billing_rate, 30)
		self.assertEqual(timesheet.time_logs[0].costing_rate, 10)
		self.assertEqual(timesheet.base_total_billable_amount, 120)
		self.assertEqual(timesheet.base_total_costing_amount, 40)

	def test_currency_change_keeps_the_same_number_entered_in_the_new_currency(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True)

		# 50 a hour is typed again as USD on the form, which sends the new base rate with it
		timesheet.currency = "USD"
		timesheet.exchange_rate = 2
		timesheet.time_logs[0].base_billing_rate = 100
		timesheet.save()

		self.assertEqual(timesheet.time_logs[0].billing_rate, 50)
		self.assertEqual(timesheet.time_logs[0].costing_rate, 10)
		self.assertEqual(timesheet.base_total_billable_amount, 200)

	def test_currency_change_without_an_exchange_rate_does_not_convert_the_rates(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True)

		# an API save changes only the currency, and no rate is found for it
		timesheet.currency = "USD"
		with patch("erpnext.projects.doctype.timesheet.timesheet.get_exchange_rate", return_value=0):
			self.assertRaises(frappe.ValidationError, timesheet.save)

		timesheet.reload()
		self.assertEqual(timesheet.currency, "INR")
		self.assertEqual(timesheet.time_logs[0].billing_rate, 50)

	def test_foreign_currency_timesheet_gets_the_exchange_rate_on_its_start_date(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = frappe.get_doc(
			{
				"doctype": "Timesheet",
				"company": "_Test Company",
				"employee": emp,
				"currency": "USD",
				"time_logs": [
					{
						"activity_type": "_Test Activity Type",
						"from_time": "2026-09-25 10:00:00",
						"hours": 2,
						"costing_rate": 6,
					}
				],
			}
		)

		def get_exchange_rate(from_currency, to_currency, transaction_date=None, *args):
			return 80 if str(transaction_date) == "2026-09-25" else 62.9

		with patch("erpnext.projects.doctype.timesheet.timesheet.get_exchange_rate", get_exchange_rate):
			timesheet.insert()

		self.assertEqual(timesheet.exchange_rate, 80)
		self.assertEqual(timesheet.base_total_costing_amount, 960)

	def test_foreign_currency_timesheet_without_an_exchange_rate_cannot_be_submitted(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_usd_timesheet(emp, costing_rate=6)
		# submit looks the rate up again, so it stays under the patch
		with patch("erpnext.projects.doctype.timesheet.timesheet.get_exchange_rate", return_value=0):
			timesheet.insert()
			self.assertEqual(timesheet.exchange_rate, 0)
			self.assertEqual(timesheet.base_total_costing_amount, 0)
			self.assertRaises(frappe.ValidationError, timesheet.submit)

	def test_draft_with_the_old_fallback_rate_of_one_cannot_be_submitted(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_usd_timesheet(emp, exchange_rate=1, costing_rate=6)
		with patch("erpnext.projects.doctype.timesheet.timesheet.get_exchange_rate", return_value=0):
			timesheet.insert()
			self.assertEqual(timesheet.exchange_rate, 0)
			self.assertEqual(timesheet.base_total_costing_amount, 0)
			self.assertRaises(frappe.ValidationError, timesheet.submit)

	def test_draft_needing_an_activity_cost_saves_without_an_exchange_rate(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		update_activity_type("_Test Activity Type")
		timesheet = make_usd_timesheet(emp)
		with patch("erpnext.projects.doctype.timesheet.timesheet.get_exchange_rate", return_value=0):
			timesheet.insert()
			self.assertEqual(timesheet.time_logs[0].costing_rate, 0)
			self.assertRaises(frappe.ValidationError, timesheet.submit)

	def test_amounts_follow_the_rates_without_an_activity_type(self):
		from_time = now_datetime()
		timesheet = frappe.get_doc(
			{
				"doctype": "Timesheet",
				"company": "_Test Company",
				"time_logs": [
					{
						"from_time": from_time,
						"to_time": add_to_date(from_time, hours=2),
						"is_billable": 1,
						"billing_rate": 100,
						"billing_amount": 50000,
						"costing_rate": 10,
						"costing_amount": 1,
					}
				],
			}
		).insert()

		self.assertEqual(timesheet.total_billable_amount, 200)
		self.assertEqual(timesheet.total_costing_amount, 20)

	def test_billing_fields_cannot_change_after_submit(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1)

		timesheet.time_logs[0].billing_hours = 10
		self.assertRaises(frappe.UpdateAfterSubmitError, timesheet.save)

	def test_timesheet_billing_amount(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1)

		self.assertEqual(timesheet.total_hours, 2)
		self.assertEqual(timesheet.total_billable_hours, 2)
		self.assertEqual(timesheet.time_logs[0].billing_rate, 50)
		self.assertEqual(timesheet.time_logs[0].billing_amount, 100)
		self.assertEqual(timesheet.total_billable_amount, 100)

	def test_timesheet_billing_amount_not_billable(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=0)

		self.assertEqual(timesheet.total_hours, 2)
		self.assertEqual(timesheet.total_billable_hours, 0)
		self.assertEqual(timesheet.time_logs[0].billing_rate, 0)
		self.assertEqual(timesheet.time_logs[0].billing_amount, 0)
		self.assertEqual(timesheet.total_billable_amount, 0)

	def test_sales_invoice_from_timesheet(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")

		timesheet = make_timesheet(emp, simulate=True, is_billable=1)
		sales_invoice = make_sales_invoice(timesheet.name, "_Test Item", "_Test Customer", currency="INR")
		sales_invoice.due_date = nowdate()
		sales_invoice.submit()
		timesheet = frappe.get_doc("Timesheet", timesheet.name)
		self.assertEqual(sales_invoice.total_billing_amount, 100)
		self.assertEqual(timesheet.status, "Billed")
		self.assertEqual(sales_invoice.customer, "_Test Customer")

		item = sales_invoice.items[0]
		self.assertEqual(item.item_code, "_Test Item")
		self.assertEqual(item.qty, 2.00)
		self.assertEqual(item.rate, 50.00)

	def test_sales_invoice_from_timesheet_needs_timesheet_read(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1)
		sales_user = make_fenced_user("timesheet-invoice-sales@example.com", ["Sales User"])

		with as_user(sales_user):
			self.assertRaises(frappe.PermissionError, make_sales_invoice, timesheet.name)

	@ERPNextTestSuite.change_settings("Projects Settings", {"fetch_timesheet_in_sales_invoice": 1})
	def test_timesheet_billing_based_on_project(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		project = frappe.get_value("Project", {"project_name": "_Test Project"})

		timesheet = make_timesheet(
			emp, simulate=True, is_billable=1, project=project, company="_Test Company"
		)
		sales_invoice = create_sales_invoice(do_not_save=True)
		sales_invoice.project = project
		sales_invoice.add_timesheet_data()
		sales_invoice.submit()

		ts = frappe.get_doc("Timesheet", timesheet.name)
		self.assertEqual(ts.per_billed, 100)
		self.assertEqual(ts.time_logs[0].sales_invoice, sales_invoice.name)

	def _bill_timesheet_into_invoice(self, emp):
		"""Submit a billable timesheet into a Sales Invoice; return (timesheet, invoice)."""
		timesheet = make_timesheet(emp, simulate=True, is_billable=1)
		sales_invoice = make_sales_invoice(timesheet.name, "_Test Item", "_Test Customer", currency="INR")
		sales_invoice.due_date = nowdate()
		sales_invoice.submit()
		timesheet.reload()
		# Submitting links the timesheet detail to the invoice and marks it billed
		self.assertEqual(timesheet.time_logs[0].sales_invoice, sales_invoice.name)
		self.assertEqual(timesheet.status, "Billed")
		return timesheet, sales_invoice

	def test_timesheet_billing_link_lifecycle(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")

		with self.subTest("link released on cancel"):
			timesheet, sales_invoice = self._bill_timesheet_into_invoice(emp)
			sales_invoice.reload()
			sales_invoice.cancel()
			timesheet.reload()
			self.assertFalse(timesheet.time_logs[0].sales_invoice)
			self.assertNotEqual(timesheet.status, "Billed")

		with self.subTest("link released on sales return"):
			timesheet, sales_invoice = self._bill_timesheet_into_invoice(emp)
			sales_return = make_sales_return(sales_invoice.name)
			sales_return.insert()
			sales_return.submit()
			timesheet.reload()
			self.assertFalse(timesheet.time_logs[0].sales_invoice)

	def test_timesheet_billing_validations(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")

		with self.subTest("unsubmitted timesheet is rejected"):
			draft = make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True)
			sales_invoice = self._invoice_with_timesheet_row(draft.name, draft.time_logs[0].name)
			self.assertRaises(frappe.ValidationError, sales_invoice.save)

		with self.subTest("already invoiced detail is rejected"):
			timesheet, _ = self._bill_timesheet_into_invoice(emp)
			sales_invoice = self._invoice_with_timesheet_row(timesheet.name, timesheet.time_logs[0].name)
			self.assertRaises(frappe.ValidationError, sales_invoice.save)

	@ERPNextTestSuite.change_settings("Projects Settings", {"fetch_timesheet_in_sales_invoice": 1})
	def test_timesheet_billing_data_population(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")

		with self.subTest("blank hours/amount are back-filled from the timesheet"):
			timesheet = make_timesheet(emp, simulate=True, is_billable=1)
			sales_invoice = self._invoice_with_timesheet_row(
				timesheet.name, timesheet.time_logs[0].name, with_amounts=False
			)
			sales_invoice.save()
			self.assertEqual(sales_invoice.timesheets[0].billing_hours, 2)
			self.assertEqual(sales_invoice.timesheets[0].billing_amount, 100)

		with self.subTest("project invoice auto-fetches the project's timesheets"):
			project = frappe.get_value("Project", {"project_name": "_Test Project"})
			make_timesheet(emp, simulate=True, is_billable=1, project=project, company="_Test Company")
			sales_invoice = create_sales_invoice(do_not_save=True)
			sales_invoice.project = project
			sales_invoice.set("timesheets", [])
			sales_invoice.save()
			self.assertTrue(sales_invoice.timesheets)

	def test_invoice_row_without_time_log_bills_the_unbilled_logs(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1)

		sales_invoice = self._invoice_with_timesheet_row(timesheet.name, None, with_amounts=False)
		sales_invoice.submit()
		timesheet.reload()
		self.assertEqual(sales_invoice.timesheets[0].timesheet_detail, timesheet.time_logs[0].name)
		self.assertEqual(sales_invoice.total_billing_amount, 100)
		self.assertEqual(timesheet.status, "Billed")

		second_invoice = self._invoice_with_timesheet_row(timesheet.name, None, with_amounts=False)
		self.assertRaises(frappe.ValidationError, second_invoice.save)

	def test_other_customers_timesheets_are_not_fetched_or_billed(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheets = {}
		for customer in ("_Test Customer", "_Test Customer 1"):
			timesheet = make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True)
			timesheet.customer = customer
			timesheets[customer] = timesheet.submit()

		fetched = {d.time_sheet for d in get_projectwise_timesheet_data(customer="_Test Customer")}
		self.assertIn(timesheets["_Test Customer"].name, fetched)
		self.assertNotIn(timesheets["_Test Customer 1"].name, fetched)

		other = timesheets["_Test Customer 1"]
		sales_invoice = self._invoice_with_timesheet_row(other.name, other.time_logs[0].name)
		self.assertRaises(frappe.ValidationError, sales_invoice.save)

	def test_invoice_from_timesheet_carries_the_project_of_its_logs(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		project = frappe.get_value("Project", {"project_name": "_Test Project"})
		timesheet = make_timesheet(emp, simulate=True, is_billable=1, project=project)

		sales_invoice = make_sales_invoice(timesheet.name, "_Test Item", "_Test Customer", currency="INR")
		self.assertEqual(sales_invoice.project, project)

	def test_zero_rate_log_can_be_invoiced_after_the_priced_logs(self):
		update_activity_type("_Test Activity Type")
		from_time = now_datetime()
		timesheet = frappe.get_doc(
			{
				"doctype": "Timesheet",
				"company": "_Test Company",
				"time_logs": [
					{
						"activity_type": "_Test Activity Type",
						"is_billable": 1,
						"from_time": from_time,
						"to_time": add_to_date(from_time, hours=2),
					},
					{
						"is_billable": 1,
						"from_time": add_to_date(from_time, hours=2),
						"to_time": add_to_date(from_time, hours=5),
					},
				],
			}
		).insert()
		timesheet.submit()

		sales_invoice = make_sales_invoice(timesheet.name, "_Test Item", "_Test Customer", currency="INR")
		sales_invoice.due_date = nowdate()
		sales_invoice.timesheets.pop()
		sales_invoice.submit()
		self.assertEqual(frappe.db.get_value("Timesheet", timesheet.name, "status"), "Billed")

		sales_invoice = make_sales_invoice(timesheet.name, "_Test Item", "_Test Customer", currency="INR")
		sales_invoice.due_date = nowdate()
		sales_invoice.submit()
		timesheet.reload()
		self.assertEqual(timesheet.time_logs[1].sales_invoice, sales_invoice.name)

	def test_same_time_log_twice_in_an_invoice_is_refused(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1)

		sales_invoice = make_sales_invoice(timesheet.name, "_Test Item", "_Test Customer", currency="INR")
		sales_invoice.due_date = nowdate()
		sales_invoice.append("timesheets", sales_invoice.timesheets[0].as_dict(no_default_fields=True))
		self.assertRaises(frappe.ValidationError, sales_invoice.save)

	def test_invoice_row_without_time_log_keeps_its_amount(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True, is_billable=1)

		sales_invoice = create_sales_invoice(do_not_save=True)
		sales_invoice.append("timesheets", {"time_sheet": timesheet.name, "billing_amount": 70})
		sales_invoice.save()
		self.assertEqual(len(sales_invoice.timesheets), 1)
		self.assertEqual(sales_invoice.timesheets[0].timesheet_detail, timesheet.time_logs[0].name)
		self.assertEqual(sales_invoice.timesheets[0].billing_amount, 70)

		two_logs = make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True)
		log = two_logs.time_logs[0]
		two_logs.append(
			"time_logs",
			{
				"activity_type": log.activity_type,
				"is_billable": 1,
				"from_time": log.to_time,
				"to_time": add_to_date(log.to_time, hours=1),
				"hours": 1,
			},
		)
		two_logs.submit()
		sales_invoice = create_sales_invoice(do_not_save=True)
		sales_invoice.append("timesheets", {"time_sheet": two_logs.name, "billing_amount": 70})
		self.assertRaises(frappe.ValidationError, sales_invoice.save)

	def test_invoice_converts_time_log_amount_to_invoice_currency(self):
		from_time = add_to_date(now_datetime(), days=400)
		timesheet = frappe.get_doc(
			{
				"doctype": "Timesheet",
				"company": "_Test Company",
				"currency": "USD",
				"exchange_rate": 80,
				"time_logs": [
					{
						"is_billable": 1,
						"from_time": from_time,
						"to_time": add_to_date(from_time, hours=2),
						"hours": 2,
						"billing_hours": 2,
						"billing_rate": 50,
					}
				],
			}
		).submit()

		sales_invoice = create_sales_invoice(do_not_save=True)
		sales_invoice.append(
			"timesheets", {"time_sheet": timesheet.name, "timesheet_detail": timesheet.time_logs[0].name}
		)
		with patch(
			"erpnext.accounts.doctype.sales_invoice.services.timesheet_billing.get_exchange_rate",
			return_value=0,
		):
			self.assertRaises(frappe.ValidationError, sales_invoice.save)

		with patch(
			"erpnext.accounts.doctype.sales_invoice.services.timesheet_billing.get_exchange_rate",
			return_value=80,
		):
			sales_invoice.save()

		self.assertEqual(sales_invoice.timesheets[0].billing_amount, 8000)

	def _invoice_with_timesheet_row(self, time_sheet, timesheet_detail, with_amounts=True):
		sales_invoice = create_sales_invoice(do_not_save=True)
		row = {"time_sheet": time_sheet, "timesheet_detail": timesheet_detail}
		if with_amounts:
			row.update({"billing_hours": 2, "billing_amount": 100})
		sales_invoice.append("timesheets", row)
		return sales_invoice

	@ERPNextTestSuite.change_settings("Projects Settings", {"ignore_user_time_overlap": 0})
	def test_employees_without_a_user_do_not_overlap_each_other(self):
		from erpnext.patches.v16_0.set_user_on_timesheets import execute

		from_time = now_datetime()
		for first_name in ("_Test Userless One", "_Test Userless Two"):
			employee = frappe.get_doc(
				{
					"doctype": "Employee",
					"first_name": first_name,
					"company": "_Test Company",
					"gender": "Male",
					"date_of_birth": "1990-01-01",
					"date_of_joining": "2020-01-01",
				}
			).insert()
			timesheet = make_timesheet_without_employee(from_time, 1)
			timesheet.employee = employee.name
			timesheet.insert()
			self.assertFalse(timesheet.user)

		execute()
		self.assertFalse(frappe.db.get_value("Timesheet", timesheet.name, "user"))

	@ERPNextTestSuite.change_settings("Projects Settings", {"ignore_user_time_overlap": 0})
	def test_user_time_overlap(self):
		from_time = now_datetime()

		timesheet = make_timesheet_without_employee(from_time, 3).insert()
		self.assertEqual(timesheet.user, "Administrator")
		self.assertRaises(
			OverlapError, make_timesheet_without_employee(add_to_date(from_time, hours=1), 1).insert
		)

	def test_patch_sets_the_user_of_older_timesheets(self):
		from erpnext.patches.v16_0.set_user_on_timesheets import execute

		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		timesheet = make_timesheet(emp, simulate=True)
		timesheet.db_set("user", None)

		without_employee = make_timesheet_without_employee(now_datetime(), 1).insert()
		without_employee.db_set("user", None)

		execute()
		self.assertEqual(
			frappe.db.get_value("Timesheet", timesheet.name, "user"), "test_employee_6@salary.com"
		)
		self.assertEqual(frappe.db.get_value("Timesheet", without_employee.name, "user"), "Administrator")

	@ERPNextTestSuite.change_settings("Projects Settings", {"ignore_user_time_overlap": 1})
	def test_timesheet_time_overlap(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")

		settings = frappe.get_single("Projects Settings")
		initial_setting = settings.ignore_employee_time_overlap
		settings.ignore_employee_time_overlap = 0
		settings.save()

		update_activity_type("_Test Activity Type")
		timesheet = frappe.new_doc("Timesheet")
		timesheet.employee = emp
		timesheet.append(
			"time_logs",
			{
				"billable": 1,
				"activity_type": "_Test Activity Type",
				"from_time": now_datetime(),
				"to_time": now_datetime() + datetime.timedelta(hours=3),
				"company": "_Test Company",
			},
		)
		timesheet.append(
			"time_logs",
			{
				"billable": 1,
				"activity_type": "_Test Activity Type",
				"from_time": now_datetime(),
				"to_time": now_datetime() + datetime.timedelta(hours=3),
				"company": "_Test Company",
			},
		)

		self.assertRaises(frappe.ValidationError, timesheet.save)

		settings.ignore_employee_time_overlap = 1
		settings.save()
		timesheet.save()  # should not throw an error
		timesheet.submit()  # should not throw an error
		settings.ignore_employee_time_overlap = 0
		settings.save()

		timesheet.append(
			"time_logs",
			{
				"billable": 1,
				"activity_type": "_Test Activity Type",
				"from_time": now_datetime(),
				"to_time": now_datetime() + datetime.timedelta(hours=3),
				"company": "_Test Company",
			},
		)
		self.assertRaises(frappe.ValidationError, timesheet.submit)

		settings.ignore_employee_time_overlap = initial_setting
		settings.save()

	def test_timesheet_not_overlapping_with_continuous_timelogs(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")

		update_activity_type("_Test Activity Type")
		timesheet = frappe.new_doc("Timesheet")
		timesheet.employee = emp
		timesheet.append(
			"time_logs",
			{
				"billable": 1,
				"activity_type": "_Test Activity Type",
				"from_time": now_datetime(),
				"to_time": now_datetime() + datetime.timedelta(hours=3),
				"company": "_Test Company",
			},
		)
		timesheet.append(
			"time_logs",
			{
				"billable": 1,
				"activity_type": "_Test Activity Type",
				"from_time": now_datetime() + datetime.timedelta(hours=3),
				"to_time": now_datetime() + datetime.timedelta(hours=4),
				"company": "_Test Company",
			},
		)

		timesheet.save()  # should not throw an error

	def test_to_time(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		from_time = now_datetime()

		timesheet = frappe.new_doc("Timesheet")
		timesheet.employee = emp
		timesheet.append(
			"time_logs",
			{
				"billable": 1,
				"activity_type": "_Test Activity Type",
				"from_time": from_time,
				"hours": 2,
				"company": "_Test Company",
			},
		)
		timesheet.save()

		to_time = timesheet.time_logs[0].to_time
		self.assertEqual(to_time, add_to_date(from_time, hours=2, as_datetime=True))

	def test_time_log_without_from_time(self):
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		update_activity_type("_Test Activity Type")

		# To Time and Hours are enough: From Time is set Hours before To Time on save
		to_time = get_datetime(now_datetime().replace(microsecond=0))
		timesheet = frappe.get_doc(
			{
				"doctype": "Timesheet",
				"company": "_Test Company",
				"employee": emp,
				"time_logs": [{"activity_type": "_Test Activity Type", "to_time": to_time, "hours": 3}],
			}
		).insert()
		timesheet.submit()
		self.assertEqual(get_datetime(timesheet.time_logs[0].from_time), add_to_date(to_time, hours=-3))

		# without Hours there is no From Time to set, so it is refused on submit
		timesheet = frappe.get_doc(
			{
				"doctype": "Timesheet",
				"company": "_Test Company",
				"employee": emp,
				"time_logs": [
					{"activity_type": "_Test Activity Type", "to_time": add_to_date(to_time, hours=-20)}
				],
			}
		).insert()
		self.assertRaisesRegex(frappe.ValidationError, "From Time and To Time is mandatory", timesheet.submit)

		# From Time and Hours are enough: To Time is filled in on save
		timesheet = frappe.get_doc(
			{
				"doctype": "Timesheet",
				"company": "_Test Company",
				"employee": emp,
				"time_logs": [
					{
						"activity_type": "_Test Activity Type",
						"from_time": add_to_date(now_datetime(), hours=-10),
						"hours": 3,
					}
				],
			}
		).insert()
		timesheet.submit()
		self.assertEqual(timesheet.docstatus, 1)

		# a row submitted before From Time was required keeps only To Time, later saves still work
		frappe.db.set_value("Timesheet Detail", timesheet.time_logs[0].name, "from_time", None)
		timesheet.reload()
		timesheet.title = "Legacy Timesheet"
		timesheet.save()

		# a row with From Time but no hours is refused for its hours, it starts after
		# the log above as the overlap check runs a row without To Time until now
		timesheet = frappe.get_doc(
			{
				"doctype": "Timesheet",
				"company": "_Test Company",
				"employee": emp,
				"time_logs": [
					{
						"activity_type": "_Test Activity Type",
						"from_time": add_to_date(now_datetime(), hours=10),
						"hours": 0,
					}
				],
			}
		).insert()
		self.assertRaisesRegex(
			frappe.ValidationError, "Hours value must be greater than zero", timesheet.submit
		)

	def test_logs_entered_with_hours(self):
		update_activity_type("_Test Activity Type")
		time_log = {
			"activity_type": "_Test Activity Type",
			"is_billable": 1,
			"from_time": now_datetime(),
			"hours": 2,
		}

		timesheet = frappe.get_doc(
			{"doctype": "Timesheet", "company": "_Test Company", "time_logs": [time_log]}
		).insert()
		self.assertEqual(timesheet.total_billable_amount, 100)

		time_log.update({"from_time": add_to_date(now_datetime(), hours=5), "hours": -3})
		timesheet = frappe.get_doc(
			{"doctype": "Timesheet", "company": "_Test Company", "time_logs": [time_log]}
		)
		self.assertRaises(frappe.ValidationError, timesheet.insert)

	def test_per_billed_hours(self):
		"""If amounts are 0, per_billed should be calculated based on hours."""
		ts = frappe.new_doc("Timesheet")
		ts.total_billable_amount = 0
		ts.total_billed_amount = 0
		ts.total_billable_hours = 2

		ts.total_billed_hours = 0.5
		ts.calculate_percentage_billed()
		self.assertEqual(ts.per_billed, 25)

		ts.total_billed_hours = 2
		ts.calculate_percentage_billed()
		self.assertEqual(ts.per_billed, 100)

	def test_per_billed_amount(self):
		"""If amounts are > 0, per_billed should be calculated based on amounts, regardless of hours."""
		ts = frappe.new_doc("Timesheet")
		ts.total_billable_hours = 2
		ts.total_billed_hours = 1
		ts.total_billable_amount = 200
		ts.total_billed_amount = 50
		ts.calculate_percentage_billed()
		self.assertEqual(ts.per_billed, 25)

		ts.total_billed_hours = 3
		ts.total_billable_amount = 200
		ts.total_billed_amount = 200
		ts.calculate_percentage_billed()
		self.assertEqual(ts.per_billed, 100)

	def test_partial_billing_and_return(self):
		"""
		Test Timesheet status transitions during partial billing, full billing,
		sales return, and return cancellation.

		Scenario:
		1. Create a Timesheet with two billable time logs.
		2. Create a Sales Invoice billing only one time log → Timesheet becomes Partially Billed.
		3. Create another Sales Invoice billing the remaining time log → Timesheet becomes Billed.
		4. Create a Sales Return against the second invoice → Timesheet reverts to Partially Billed.
		5. Cancel the Sales Return → Timesheet returns to Billed status.

		This test ensures Timesheet status is recalculated correctly
		across billing and return lifecycle events.
		"""
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")

		timesheet = make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True)
		timesheet_detail = timesheet.append("time_logs", {})
		timesheet_detail.is_billable = 1
		timesheet_detail.activity_type = "_Test Activity Type"
		timesheet_detail.from_time = timesheet.time_logs[0].to_time + datetime.timedelta(minutes=1)
		timesheet_detail.hours = 2
		timesheet_detail.to_time = timesheet_detail.from_time + datetime.timedelta(
			hours=timesheet_detail.hours
		)
		timesheet.save().submit()

		sales_invoice = make_sales_invoice(timesheet.name, "_Test Item", "_Test Customer", currency="INR")
		sales_invoice.due_date = nowdate()
		sales_invoice.timesheets.pop()
		sales_invoice.submit()

		timesheet_status = frappe.get_value("Timesheet", timesheet.name, "status")
		self.assertEqual(timesheet_status, "Partially Billed")

		sales_invoice2 = make_sales_invoice(timesheet.name, "_Test Item", "_Test Customer", currency="INR")
		sales_invoice2.due_date = nowdate()
		sales_invoice2.submit()

		timesheet_status = frappe.get_value("Timesheet", timesheet.name, "status")
		self.assertEqual(timesheet_status, "Billed")

		sales_return = make_sales_return(sales_invoice2.name).submit()
		timesheet_status = frappe.get_value("Timesheet", timesheet.name, "status")
		self.assertEqual(timesheet_status, "Partially Billed")

		sales_return.load_from_db()
		sales_return.cancel()

		timesheet.load_from_db()
		self.assertEqual(timesheet.time_logs[1].sales_invoice, sales_invoice2.name)
		self.assertEqual(timesheet.status, "Billed")

	def test_get_timesheets_list_portal_sales_invoice(self):
		# get_timesheets_list selects COALESCE(timesheet.sales_invoice, detail.sales_invoice). The earlier
		# `timesheet.sales_invoice | detail.sales_invoice` bitwise-ORed two varchars -- it errored on
		# Postgres and returned 0 (names cast to int) on MariaDB.
		from erpnext.projects.doctype.timesheet.timesheet import get_timesheets_list

		customer = "_Test Customer"

		portal_user = make_portal_user(customer)

		si = create_sales_invoice(customer=customer)

		employee = make_employee("_test_timesheet_portal@example.com", company="_Test Company")
		timesheet = make_timesheet(employee, is_billable=0)
		frappe.db.set_value("Timesheet", timesheet.name, "sales_invoice", si.name)

		with as_user(portal_user):
			rows = get_timesheets_list("Timesheet", None, {}, 0, 500)

		row = next((r for r in rows if r.name == timesheet.name), None)
		self.assertIsNotNone(row, "billed timesheet not returned by portal list")
		self.assertEqual(row.sales_invoice, si.name)

	def test_portal_lists_only_submitted_timesheets(self):
		from erpnext.projects.doctype.timesheet.timesheet import get_timesheets_list

		portal_user = make_portal_user("_Test Customer")
		project = frappe.get_doc(
			{
				"doctype": "Project",
				"project_name": "_Test Timesheet Portal Project",
				"company": "_Test Company",
				"customer": "_Test Customer",
			}
		).insert()
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		draft = make_timesheet(emp, simulate=True, project=project.name, do_not_submit=True)
		submitted = make_timesheet(emp, simulate=True, project=project.name)

		with as_user(portal_user):
			names = [row.name for row in get_timesheets_list("Timesheet", None, {}, 0, 500)]
		self.assertIn(submitted.name, names)
		self.assertNotIn(draft.name, names)

	def test_get_activity_cost_falls_back_to_activity_type(self):
		from erpnext.projects.doctype.timesheet.timesheet import get_activity_cost

		update_activity_type("_Test Activity Type")
		# no employee-specific Activity Cost row, so the Activity Type rates are used
		rate = get_activity_cost(employee=None, activity_type="_Test Activity Type")
		self.assertEqual(rate["billing_rate"], 50.0)
		self.assertEqual(rate["costing_rate"], 20.0)

		# an unknown activity type yields an empty dict, not an error
		self.assertEqual(get_activity_cost(activity_type="__Nonexistent Activity__"), {})

	def test_employee_activity_cost_is_converted_to_the_timesheet_currency(self):
		from erpnext.projects.doctype.timesheet.timesheet import get_activity_cost

		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		frappe.get_doc(
			{
				"doctype": "Activity Cost",
				"employee": emp,
				"activity_type": "_Test Activity Type",
				"billing_rate": 1000,
				"costing_rate": 600,
			}
		).insert()
		timesheet = frappe.get_doc(
			{
				"doctype": "Timesheet",
				"company": "_Test Company",
				"employee": emp,
				"currency": "USD",
				"exchange_rate": 2,
				"time_logs": [
					{
						"activity_type": "_Test Activity Type",
						"is_billable": 1,
						"from_time": now_datetime(),
						"hours": 2,
					}
				],
			}
		)

		with patch("erpnext.projects.doctype.timesheet.timesheet.get_exchange_rate", return_value=0.5):
			self.assertEqual(get_activity_cost(emp, "_Test Activity Type", "USD")["billing_rate"], 500)
			timesheet.insert()

		self.assertEqual(timesheet.time_logs[0].billing_rate, 500)
		self.assertEqual(timesheet.time_logs[0].costing_rate, 300)

	def test_activity_cost_refuses_a_missing_exchange_rate(self):
		from erpnext.projects.doctype.timesheet.timesheet import get_activity_cost

		with patch("erpnext.projects.doctype.timesheet.timesheet.get_exchange_rate", return_value=0):
			self.assertRaises(frappe.ValidationError, get_activity_cost, None, "_Test Activity Type", "USD")

			timesheet = frappe.get_doc(
				{
					"doctype": "Timesheet",
					"company": "_Test Company",
					"currency": "USD",
					"exchange_rate": 80,
					"time_logs": [
						{
							"activity_type": "_Test Activity Type",
							"is_billable": 1,
							"from_time": now_datetime(),
							"hours": 2,
							"billing_rate": 50,
							"costing_rate": 20,
						}
					],
				}
			).insert()

		self.assertEqual(timesheet.time_logs[0].billing_rate, 50)

	def test_default_activity_cost_applies_to_employees_without_their_own(self):
		from erpnext.projects.doctype.timesheet.timesheet import get_activity_cost

		update_activity_type("_Test Activity Type")
		emp = make_employee("test_employee_6@salary.com", company="_Test Company")
		frappe.get_doc(
			{
				"doctype": "Activity Cost",
				"activity_type": "_Test Activity Type",
				"billing_rate": 80,
				"costing_rate": 40,
			}
		).insert()

		rate = get_activity_cost(emp, "_Test Activity Type")
		self.assertEqual(rate["billing_rate"], 80)
		self.assertEqual(rate["costing_rate"], 40)

	def test_billing_helpers_for_timesheet_detail(self):
		from erpnext.projects.doctype.timesheet.timesheet import (
			get_timesheet_data,
			get_timesheet_detail_rate,
		)

		employee = make_employee("_test_timesheet_billing_helpers@example.com", company="_Test Company")
		timesheet = make_timesheet(employee, is_billable=1, simulate=True)
		detail = timesheet.time_logs[0]

		# 2 billable hours at a billing rate of 50
		data = get_timesheet_data(timesheet.name, project="")
		self.assertEqual(data["billing_hours"], 2)
		self.assertEqual(data["billing_amount"], 100)

		# same currency on both sides, so the rate is the raw billing amount
		rate = get_timesheet_detail_rate(detail.name, timesheet.currency)
		self.assertEqual(rate, detail.billing_amount)

	def test_get_activity_cost_requires_timesheet_access_and_the_employee(self):
		from erpnext.projects.doctype.timesheet.timesheet import get_activity_cost

		inside_employee = make_employee("activity-in@example.com", company="_Test Company")
		outside_employee = make_employee("activity-out@example.com", company="_Test Company")

		def activity_kwargs(name):
			return {"employee": name, "activity_type": "_Test Activity Type"}

		user = make_fenced_user(
			"activity-fenced@example.com", ["Projects User"], [("Employee", inside_employee)]
		)
		with as_user(user):
			assert_refused_for_names(
				self,
				get_activity_cost,
				activity_kwargs,
				[outside_employee],
				type_gated=True,
				caller_supplied=True,
			)
			self.assertIn("billing_rate", get_activity_cost(inside_employee, "_Test Activity Type"))
		stock_manager = make_fenced_user("activity-stock@example.com", ["Stock Manager"])
		with as_user(stock_manager):
			assert_refused(self, get_activity_cost, inside_employee, "_Test Activity Type")

	def test_get_activity_cost_checks_the_activity_type_on_the_employee_path(self):
		from erpnext.projects.doctype.timesheet.timesheet import get_activity_cost

		employee = make_employee("activity-type-in@example.com", company="_Test Company")
		hidden = (
			frappe.db.exists("Activity Type", "UP Hidden Activity")
			or frappe.get_doc(
				{"doctype": "Activity Type", "activity_type": "UP Hidden Activity", "billing_rate": 999}
			)
			.insert()
			.name
		)
		frappe.get_doc(
			{
				"doctype": "Activity Cost",
				"employee": employee,
				"activity_type": "_Test Activity Type",
				"billing_rate": 150,
				"costing_rate": 90,
			}
		).insert()

		def activity_kwargs(name):
			return {"employee": employee, "activity_type": name}

		user = make_fenced_user(
			"activity-type-fenced@example.com",
			["Projects User"],
			[("Employee", employee), ("Activity Type", "_Test Activity Type")],
		)
		with as_user(user):
			assert_refused_for_names(
				self,
				get_activity_cost,
				activity_kwargs,
				[hidden],
				type_gated=True,
				caller_supplied=True,
			)
			self.assertEqual(get_activity_cost(employee, "_Test Activity Type")["billing_rate"], 150)

	def test_time_logs_need_access_to_their_task_and_project(self):
		f = make_timesheet_access_fixtures("Timesheet Fenced")

		def tracked_figures():
			return (
				frappe.db.get_value("Project", f.other_project, "actual_time"),
				frappe.db.get_value("Task", f.other_task, ["actual_time", "status"]),
			)

		start = add_to_date(now_datetime(), days=-30)
		untouched = tracked_figures()
		with as_user(f.user):
			for links in (
				{"project": f.other_project, "task": f.other_task},
				{"task": f.other_task},
				{"project": f.other_project},
			):
				assert_refused(self, make_logged_timesheet(start, **links).insert)

			make_logged_timesheet(start, project=f.own_project, task=f.own_task).submit()
		self.assertEqual(tracked_figures(), untouched)
		self.assertEqual(frappe.db.get_value("Project", f.own_project, "actual_time"), 2)

		submitted = make_logged_timesheet(
			add_to_date(start, hours=4), project=f.other_project, task=f.other_task
		).submit()
		logged = tracked_figures()
		with as_user(f.user):
			submitted = frappe.get_doc("Timesheet", submitted.name)
			# saves after submit, as Salary Slip makes them, do not re-check the existing rows
			submitted.flags.ignore_validate_update_after_submit = True
			submitted.save()
			assert_refused(self, submitted.cancel)
		self.assertEqual(tracked_figures(), logged)

	def test_submitted_timesheet_changes_need_access(self):
		f = make_timesheet_access_fixtures("Timesheet Submitted")
		start = add_to_date(now_datetime(), days=-60)

		def submitted_timesheet(hours_from_start, task):
			return make_logged_timesheet(add_to_date(start, hours=hours_from_start), task=task).submit().name

		emptied = submitted_timesheet(0, f.own_task)
		moved = submitted_timesheet(4, f.own_task)
		edited = submitted_timesheet(8, f.other_task)
		with as_user(f.user):
			# cancel does not validate, so it must not save rows it was sent
			timesheet = frappe.get_doc("Timesheet", emptied)
			timesheet.set("time_logs", [])
			self.assertRaises(frappe.ValidationError, timesheet.cancel)

			# a change after submit is checked again, even one that rounding would hide
			timesheet = frappe.get_doc("Timesheet", edited)
			timesheet.flags.ignore_validate_update_after_submit = True
			timesheet.time_logs[0].hours = 2.0000000005
			assert_refused(self, timesheet.save)

		self.assertEqual(frappe.db.get_value("Timesheet Detail", {"parent": emptied}, "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("Task", f.other_task, "actual_time"), 2)

		# cancel also checks the project the task is in now
		frappe.db.set_value("Task", f.own_task, "project", f.other_project)
		with as_user(f.user):
			assert_refused(self, frappe.get_doc("Timesheet", moved).cancel)


def make_portal_user(customer):
	user = make_fenced_user("_test_timesheet_portal_user@example.com", ["Customer"])
	customer = frappe.get_doc("Customer", customer)
	customer.append("portal_users", {"user": user})
	customer.save()
	return user


def log_task_time(employee, task, days_ago, completed=0):
	"""Submit a 2 hour time log on the task, `days_ago` days back."""
	timesheet = make_timesheet(employee, simulate=True, task=task, do_not_submit=True)
	log = timesheet.time_logs[0]
	log.from_time = add_to_date(now_datetime(), days=-days_ago)
	log.to_time = add_to_date(log.from_time, hours=2)
	log.completed = completed
	timesheet.submit()
	return log


def make_timesheet_without_employee(start, hours):
	return frappe.get_doc(
		{
			"doctype": "Timesheet",
			"company": "_Test Company",
			"time_logs": [{"from_time": start, "to_time": add_to_date(start, hours=hours)}],
		}
	)


def make_timesheet_access_fixtures(label):
	"""A project and task of _Test Company, a project and task of another company,
	and a Projects User limited to _Test Company."""
	from erpnext.projects.doctype.project.test_project import make_project

	fixtures = frappe._dict()
	for side, company in (("own", "_Test Company"), ("other", OTHER_COMPANY)):
		project = make_project({"project_name": f"_Test Project {label} {side}", "company": company}).name
		task = create_task(f"_Test {label} {side} Task", save=False)
		task.project = project
		task.save()
		fixtures[f"{side}_project"], fixtures[f"{side}_task"] = project, task.name

	email = f"{label.lower().replace(' ', '-')}@example.com"
	fixtures.user = make_company_fenced_user(email, ["Projects User"], "_Test Company")
	return fixtures


def make_logged_timesheet(start, **links):
	timesheet = make_timesheet_without_employee(start, 2)
	timesheet.time_logs[0].update(links)
	return timesheet


def make_timesheet(
	employee,
	simulate=False,
	is_billable=0,
	activity_type="_Test Activity Type",
	project=None,
	task=None,
	company=None,
	currency=None,
	exchange_rate=None,
	do_not_submit=False,
	timesheet_currency=None,
):
	update_activity_type(activity_type)
	timesheet = frappe.new_doc("Timesheet")
	timesheet.employee = employee
	timesheet.company = company or "_Test Company"
	timesheet.currency = timesheet_currency
	timesheet.exchange_rate = exchange_rate
	timesheet_detail = timesheet.append("time_logs", {})
	timesheet_detail.is_billable = is_billable
	timesheet_detail.activity_type = activity_type
	timesheet_detail.from_time = now_datetime()
	timesheet_detail.hours = 2
	timesheet_detail.to_time = timesheet_detail.from_time + datetime.timedelta(hours=timesheet_detail.hours)
	timesheet_detail.project = project
	timesheet_detail.task = task
	timesheet_detail.currency = currency

	for data in timesheet.get("time_logs"):
		if simulate:
			while True:
				try:
					timesheet.save(ignore_permissions=True)
					break
				except OverlapError:
					data.from_time = data.from_time + datetime.timedelta(minutes=10)
					data.to_time = data.from_time + datetime.timedelta(hours=data.hours)
		else:
			timesheet.save(ignore_permissions=True)

	if not do_not_submit:
		timesheet.submit()

	return timesheet


def make_usd_timesheet(employee, exchange_rate=None, **time_log):
	"""An unsaved USD Timesheet with one 2 hour time log."""
	return frappe.get_doc(
		{
			"doctype": "Timesheet",
			"company": "_Test Company",
			"employee": employee,
			"currency": "USD",
			"exchange_rate": exchange_rate,
			"time_logs": [
				{"activity_type": "_Test Activity Type", "from_time": now_datetime(), "hours": 2, **time_log}
			],
		}
	)


def patch_usd_rate(inr_per_usd):
	"""Patch the Timesheet exchange rate lookup with one USD to INR rate, both ways."""

	def get_exchange_rate(from_currency, to_currency, *args, **kwargs):
		if from_currency == to_currency:
			return 1
		return inr_per_usd if from_currency == "USD" else 1 / inr_per_usd

	return patch("erpnext.projects.doctype.timesheet.timesheet.get_exchange_rate", get_exchange_rate)


def make_timesheet_and_employee_with_rates():
	"""A draft timesheet, and another employee with an Activity Cost of 70 billing and 30 costing."""
	emp = make_employee("test_employee_6@salary.com", company="_Test Company")
	other = make_employee("test_employee_7@salary.com", company="_Test Company")
	if not frappe.db.exists("Activity Cost", {"employee": other, "activity_type": "_Test Activity Type"}):
		frappe.get_doc(
			{
				"doctype": "Activity Cost",
				"employee": other,
				"activity_type": "_Test Activity Type",
				"billing_rate": 70,
				"costing_rate": 30,
			}
		).insert()
	return make_timesheet(emp, simulate=True, is_billable=1, do_not_submit=True), other


def update_activity_type(activity_type):
	activity_type = frappe.get_doc("Activity Type", activity_type)
	activity_type.billing_rate = 50.0
	activity_type.costing_rate = 20.0
	activity_type.save(ignore_permissions=True)
