# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe.utils import getdate, now_datetime
from freezegun import freeze_time

from erpnext.accounts.doctype.fiscal_year.fiscal_year import auto_create_fiscal_year
from erpnext.startup.boot import boot_session
from erpnext.tests.utils import ERPNextTestSuite


class TestFiscalYear(ERPNextTestSuite):
	@freeze_time("1901-07-01")
	def test_replacing_fiscal_year_invalidates_cached_bootinfo(self):
		fiscal_year = frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": "_Test Fiscal Year Original 1901",
				"year_start_date": "1901-01-01",
				"year_end_date": "1901-12-31",
			}
		).insert()
		bootinfo = frappe._dict(sysdefaults=frappe._dict(), page_info=frappe._dict(), docs=[])
		boot_session(bootinfo)
		self.assertEqual(bootinfo.current_fiscal_year[0], fiscal_year.name)
		frappe.cache.hset("bootinfo", "test@example.com", bootinfo)
		self.addCleanup(frappe.cache.delete_value, "bootinfo")

		frappe.delete_doc("Fiscal Year", fiscal_year.name)
		self.assertIsNone(frappe.cache.hget("bootinfo", "test@example.com"))

		fiscal_year.year = "_Test Fiscal Year Replacement 1901"
		fiscal_year.name = None
		fiscal_year.insert()
		boot_session(bootinfo)
		self.assertEqual(bootinfo.current_fiscal_year[0], fiscal_year.name)

	def test_fiscal_year_insert_and_update_invalidate_cached_bootinfo(self):
		fiscal_year = frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": "_Test Fiscal Year Cache 1902",
				"year_start_date": "1902-01-01",
				"year_end_date": "1902-12-31",
			}
		)
		self.addCleanup(frappe.cache.delete_value, "bootinfo")
		for operation in (fiscal_year.insert, fiscal_year.save):
			with self.subTest(operation=operation.__name__):
				frappe.cache.hset("bootinfo", "test@example.com", {"current_fiscal_year": None})
				operation()
				self.assertIsNone(frappe.cache.hget("bootinfo", "test@example.com"))

				# Another request can populate bootinfo before this transaction commits.
				frappe.cache.hset("bootinfo", "test@example.com", {"current_fiscal_year": None})
				frappe.db.after_commit.run()
				self.assertIsNone(frappe.cache.hget("bootinfo", "test@example.com"))

	def test_extra_year(self):
		if frappe.db.exists("Fiscal Year", "_Test Fiscal Year 2000"):
			frappe.delete_doc("Fiscal Year", "_Test Fiscal Year 2000")

		fy = frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": "_Test Fiscal Year 2000",
				"year_end_date": "2002-12-31",
				"year_start_date": "2000-04-01",
			}
		)

		self.assertRaises(frappe.exceptions.InvalidDates, fy.insert)

	def test_company_fiscal_year_overlap(self):
		for name in ["_Test Global FY 2001", "_Test Company FY 2001"]:
			if frappe.db.exists("Fiscal Year", name):
				frappe.delete_doc("Fiscal Year", name)

		global_fy = frappe.new_doc("Fiscal Year")
		global_fy.year = "_Test Global FY 2001"
		global_fy.year_start_date = "2001-04-01"
		global_fy.year_end_date = "2002-03-31"
		global_fy.insert()

		company_fy = frappe.new_doc("Fiscal Year")
		company_fy.year = "_Test Company FY 2001"
		company_fy.year_start_date = "2001-01-01"
		company_fy.year_end_date = "2001-12-31"
		company_fy.append("companies", {"company": "_Test Company"})

		company_fy.insert()
		self.assertTrue(frappe.db.exists("Fiscal Year", global_fy.name))
		self.assertTrue(frappe.db.exists("Fiscal Year", company_fy.name))

	@freeze_time("1925-12-23")
	def test_auto_create_does_not_backfill_past_years(self):
		# Global 1916-17 with a company-specific successor under a short name
		self.make_fiscal_year("_Test 1617", 1916)
		self.make_fiscal_year("_Test 1718", 1917, ["_Test Company"])

		auto_create_fiscal_year()
		self.assertFalse(frappe.db.exists("Fiscal Year", "1917-1918"))

	@freeze_time("1925-12-23")
	def test_auto_create_catches_up_on_current_year(self):
		self.make_fiscal_year("_Test 2425", 1924)

		auto_create_fiscal_year()
		self.assertEqual(
			frappe.db.get_value(
				"Fiscal Year", "1925-1926", ["year_start_date", "year_end_date", "auto_created"]
			),
			(getdate("1925-04-01"), getdate("1926-03-31"), 1),
		)

	@freeze_time("1926-03-28")
	def test_auto_create_upcoming_year(self):
		self.make_fiscal_year("_Test 2526", 1925, ["_Test Company"])

		auto_create_fiscal_year()
		fiscal_year = frappe.get_doc("Fiscal Year", "1926-1927")
		self.assertEqual([row.company for row in fiscal_year.companies], ["_Test Company"])

	@freeze_time("1925-12-23")
	def test_auto_create_skips_global_year_when_all_companies_are_covered(self):
		self.make_fiscal_year("_Test 2425", 1924)
		companies = frappe.get_all("Company", pluck="name")
		covering_year = self.make_fiscal_year("_Test 2526", 1925, companies)

		auto_create_fiscal_year()
		self.assertFalse(frappe.db.exists("Fiscal Year", "1925-1926"))

		# The global year is still the fallback for a company without its own year
		covering_year.companies = [row for row in covering_year.companies if row.company != "_Test Company"]
		covering_year.save()

		auto_create_fiscal_year()
		self.assertTrue(frappe.db.exists("Fiscal Year", "1925-1926"))

	def make_fiscal_year(self, year, start_year, companies=None):
		return frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": year,
				"year_start_date": f"{start_year}-04-01",
				"year_end_date": f"{start_year + 1}-03-31",
				"companies": [{"company": company} for company in companies or []],
			}
		).insert()


def test_record_generator():
	test_records = [
		{
			"doctype": "Fiscal Year",
			"year": "_Test Short Fiscal Year 2011",
			"is_short_year": 1,
			"year_start_date": "2011-04-01",
			"year_end_date": "2011-12-31",
		}
	]

	start = 2012
	this_year = now_datetime().year
	end = now_datetime().year + 25
	# The current year fails to load with the following error:
	# Year start date or end date is overlapping with 2024. To avoid please set company
	# This is a quick-fix: if current FY is needed, please refactor test data properly
	for year in range(start, this_year):
		test_records.append(
			{
				"doctype": "Fiscal Year",
				"year": f"_Test Fiscal Year {year}",
				"year_start_date": f"{year}-01-01",
				"year_end_date": f"{year}-12-31",
			}
		)
	for year in range(this_year + 1, end):
		test_records.append(
			{
				"doctype": "Fiscal Year",
				"year": f"_Test Fiscal Year {year}",
				"year_start_date": f"{year}-01-01",
				"year_end_date": f"{year}-12-31",
			}
		)

	return test_records


test_records = test_record_generator()
