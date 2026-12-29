# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_days, cstr, get_last_day, getdate, nowdate

from erpnext.accounts.default_accounts import CAPITAL_WORK_IN_PROGRESS, set_default_account
from erpnext.assets.doctype.asset.asset import get_asset_value_after_depreciation
from erpnext.assets.doctype.asset.depreciation import post_depreciation_entries, scrap_asset
from erpnext.assets.doctype.asset.test_asset import set_mandatory_dimension_default_for_other_company
from erpnext.assets.doctype.asset_depreciation_schedule.asset_depreciation_schedule import (
	get_asset_depr_schedule_doc,
)
from erpnext.assets.doctype.asset_repair.test_asset_repair import create_asset_repair
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.tests.utils import ERPNextTestSuite


class TestAssetValueAdjustment(ERPNextTestSuite):
	def setUp(self):
		set_default_account("_Test Company", CAPITAL_WORK_IN_PROGRESS, "CWIP Account - _TC")

	def test_asset_must_be_submitted(self):
		from erpnext.assets.doctype.asset.test_asset import create_asset

		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2026-01-01",
			purchase_date="2026-01-01",
			depreciation_start_date="2026-12-31",
		)
		self.assertRaises(
			frappe.ValidationError,
			make_asset_value_adjustment,
			asset=asset.name,
			new_asset_value=50000,
			date=nowdate(),
		)

	def test_current_asset_value(self):
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=100000.0, location="Test Location")

		asset_name = frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name")
		asset_doc = frappe.get_doc("Asset", asset_name)

		month_end_date = get_last_day(nowdate())
		purchase_date = nowdate() if nowdate() != month_end_date else add_days(nowdate(), -15)

		asset_doc.available_for_use_date = purchase_date
		asset_doc.purchase_date = purchase_date
		asset_doc.calculate_depreciation = 1
		asset_doc.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 200,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 3,
				"frequency_of_depreciation": 10,
				"depreciation_start_date": month_end_date,
			},
		)
		asset_doc.submit()

		current_value = get_asset_value_after_depreciation(asset_doc.name)
		self.assertEqual(current_value, 100000.0)

	def test_asset_depreciation_value_adjustment(self):
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=120000.0, location="Test Location")

		asset_name = frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name")
		asset_doc = frappe.get_doc("Asset", asset_name)
		asset_doc.calculate_depreciation = 1
		asset_doc.available_for_use_date = "2023-01-15"
		asset_doc.purchase_date = "2023-01-15"
		asset_doc.cost_center = "_Test Cost Center - _TC"

		asset_doc.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 200,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 12,
				"frequency_of_depreciation": 1,
				"depreciation_start_date": "2023-01-31",
			},
		)
		asset_doc.submit()
		# A salvage value without a percentage stays fixed on adjustment
		asset_doc.finance_books[0].db_set("salvage_value_percentage", 0)

		first_asset_depr_schedule = get_asset_depr_schedule_doc(asset_doc.name, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Active")

		post_depreciation_entries(getdate("2023-08-21"))

		current_value = get_asset_value_after_depreciation(asset_doc.name)

		adj_doc = make_asset_value_adjustment(
			asset=asset_doc.name,
			current_asset_value=current_value,
			new_asset_value=50000.0,
			date="2023-08-21",
			cost_center=None,
		)
		self.assertEqual(adj_doc.cost_center, "_Test Cost Center - _TC")
		adj_doc.submit()

		first_asset_depr_schedule.load_from_db()

		second_asset_depr_schedule = get_asset_depr_schedule_doc(asset_doc.name, "Active")
		self.assertEqual(second_asset_depr_schedule.status, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Cancelled")

		expected_gle = (
			("_Test Difference Account - _TC", 4625.29, 0.0, "_Test Cost Center - _TC"),
			("_Test Fixed Asset - _TC", 0.0, 4625.29, "_Test Cost Center - _TC"),
		)

		gle = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Journal Entry", "voucher_no": adj_doc.journal_entry},
			fields=["account", "debit", "credit", "cost_center"],
			order_by="account",
			as_list=True,
		)

		self.assertSequenceEqual(gle, expected_gle)

		expected_schedules = [
			["2023-01-31", 5474.73, 5474.73],
			["2023-02-28", 9983.33, 15458.06],
			["2023-03-31", 9983.33, 25441.39],
			["2023-04-30", 9983.33, 35424.72],
			["2023-05-31", 9983.33, 45408.05],
			["2023-06-30", 9983.33, 55391.38],
			["2023-07-31", 9983.33, 65374.71],
			["2023-08-31", 9134.91, 74509.62],
			["2023-09-30", 9134.91, 83644.53],
			["2023-10-31", 9134.91, 92779.44],
			["2023-11-30", 9134.91, 101914.35],
			["2023-12-31", 9134.91, 111049.26],
			["2024-01-15", 4125.45, 115174.71],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in second_asset_depr_schedule.get("depreciation_schedule")
		]

		self.assertEqual(schedules, expected_schedules)

	def test_adjustment_ignores_dimension_defaults_of_other_companies(self):
		"""The adjustment's Journal Entry must only take dimension defaults of its own company."""
		other_company_department = set_mandatory_dimension_default_for_other_company()
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=120000.0, location="Test Location")
		asset_doc = frappe.get_doc("Asset", frappe.db.get_value("Asset", {"purchase_receipt": pr.name}))
		asset_doc.calculate_depreciation = 1
		asset_doc.available_for_use_date = "2023-01-15"
		asset_doc.purchase_date = "2023-01-15"
		asset_doc.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 200,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 12,
				"frequency_of_depreciation": 1,
				"depreciation_start_date": "2023-01-31",
			},
		)
		asset_doc.submit()

		adjustment = make_asset_value_adjustment(
			asset=asset_doc.name,
			current_asset_value=get_asset_value_after_depreciation(asset_doc.name),
			new_asset_value=50000.0,
			date="2023-01-20",
		)
		adjustment.submit()

		departments = frappe.get_all(
			"Journal Entry Account", {"parent": adjustment.journal_entry}, pluck="department"
		)
		self.assertNotIn(other_company_department, departments)

	def test_adjustment_keeps_explicit_dimension_mandatory_only_in_other_company(self):
		"""An explicit dimension on the adjustment must reach its Journal Entry even when only
		another company marks that dimension mandatory."""
		set_mandatory_dimension_default_for_other_company()
		department = frappe.get_doc(
			{
				"doctype": "Department",
				"department_name": "_Test Adjustment Department",
				"company": "_Test Company",
				"parent_department": "All Departments",
			}
		).insert(ignore_if_duplicate=True)

		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=120000.0, location="Test Location")
		asset_doc = frappe.get_doc("Asset", frappe.db.get_value("Asset", {"purchase_receipt": pr.name}))
		asset_doc.calculate_depreciation = 1
		asset_doc.available_for_use_date = "2023-01-15"
		asset_doc.purchase_date = "2023-01-15"
		asset_doc.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 200,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 12,
				"frequency_of_depreciation": 1,
				"depreciation_start_date": "2023-01-31",
			},
		)
		asset_doc.submit()

		adjustment = make_asset_value_adjustment(
			asset=asset_doc.name,
			current_asset_value=get_asset_value_after_depreciation(asset_doc.name),
			new_asset_value=50000.0,
			date="2023-01-20",
		)
		adjustment.department = department.name
		adjustment.save()
		adjustment.submit()

		departments = frappe.get_all(
			"Journal Entry Account", {"parent": adjustment.journal_entry}, pluck="department"
		)
		self.assertIn(department.name, departments)

	def test_depreciation_after_cancelling_asset_repair(self):
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=120000.0, location="Test Location")

		asset_name = frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name")
		asset_doc = frappe.get_doc("Asset", asset_name)
		asset_doc.calculate_depreciation = 1
		asset_doc.available_for_use_date = "2023-01-15"
		asset_doc.purchase_date = "2023-01-15"

		asset_doc.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 200,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 12,
				"frequency_of_depreciation": 1,
				"depreciation_start_date": "2023-01-31",
			},
		)
		asset_doc.submit()
		# A salvage value without a percentage stays fixed on adjustment
		asset_doc.finance_books[0].db_set("salvage_value_percentage", 0)

		post_depreciation_entries(getdate("2023-08-21"))

		# create asset repair
		asset_repair = create_asset_repair(
			asset=asset_doc,
			capitalize_repair_cost=1,
			item="_Test Non Stock Item",
			submit=1,
			increase_in_asset_life=12,
		)

		first_asset_depr_schedule = get_asset_depr_schedule_doc(asset_doc.name, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Active")

		# create asset value adjustment
		current_value = get_asset_value_after_depreciation(asset_doc.name)

		adj_doc = make_asset_value_adjustment(
			asset=asset_doc.name,
			current_asset_value=current_value,
			new_asset_value=50000.0,
			date="2023-08-21",
		)
		adj_doc.submit()

		first_asset_depr_schedule.load_from_db()

		second_asset_depr_schedule = get_asset_depr_schedule_doc(asset_doc.name, "Active")
		self.assertEqual(second_asset_depr_schedule.status, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Cancelled")

		# Test gl entry creted from asset value adjustemnet
		expected_gle = (
			("_Test Difference Account - _TC", 5175.29, 0.0),
			("_Test Fixed Asset - _TC", 0.0, 5175.29),
		)

		gle = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Journal Entry", "voucher_no": adj_doc.journal_entry},
			fields=["account", "debit", "credit"],
			order_by="account",
			as_list=True,
		)

		self.assertSequenceEqual(gle, expected_gle)

		# test depreciation schedule after asset repair and asset value adjustemnet
		expected_schedules = [
			["2023-01-31", 5474.73, 5474.73],
			["2023-02-28", 9983.33, 15458.06],
			["2023-03-31", 9983.33, 25441.39],
			["2023-04-30", 9983.33, 35424.72],
			["2023-05-31", 9983.33, 45408.05],
			["2023-06-30", 9983.33, 55391.38],
			["2023-07-31", 9983.33, 65374.71],
			["2023-08-31", 2853.6, 68228.31],
			["2023-09-30", 2853.6, 71081.91],
			["2023-10-31", 2853.6, 73935.51],
			["2023-11-30", 2853.6, 76789.11],
			["2023-12-31", 2853.6, 79642.71],
			["2024-01-31", 2853.6, 82496.31],
			["2024-02-29", 2853.6, 85349.91],
			["2024-03-31", 2853.6, 88203.51],
			["2024-04-30", 2853.6, 91057.11],
			["2024-05-31", 2853.6, 93910.71],
			["2024-06-30", 2853.6, 96764.31],
			["2024-07-31", 2853.6, 99617.91],
			["2024-08-31", 2853.6, 102471.51],
			["2024-09-30", 2853.6, 105325.11],
			["2024-10-31", 2853.6, 108178.71],
			["2024-11-30", 2853.6, 111032.31],
			["2024-12-31", 2853.6, 113885.91],
			["2025-01-15", 1288.8, 115174.71],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in second_asset_depr_schedule.get("depreciation_schedule")
		]

		self.assertEqual(schedules, expected_schedules)

		# Cancel asset repair
		asset_repair.cancel()
		asset_repair.load_from_db()
		second_asset_depr_schedule.load_from_db()

		third_asset_depr_schedule = get_asset_depr_schedule_doc(asset_doc.name, "Active")
		self.assertEqual(third_asset_depr_schedule.status, "Active")
		self.assertEqual(second_asset_depr_schedule.status, "Cancelled")

		# After cancelling asset repair asset life will be decreased and new depreciation schedule should be calculated
		expected_schedules = [
			["2023-01-31", 5474.73, 5474.73],
			["2023-02-28", 9983.33, 15458.06],
			["2023-03-31", 9983.33, 25441.39],
			["2023-04-30", 9983.33, 35424.72],
			["2023-05-31", 9983.33, 45408.05],
			["2023-06-30", 9983.33, 55391.38],
			["2023-07-31", 9983.33, 65374.71],
			["2023-08-31", 9034.02, 74408.73],
			["2023-09-30", 9034.02, 83442.75],
			["2023-10-31", 9034.02, 92476.77],
			["2023-11-30", 9034.02, 101510.79],
			["2023-12-31", 9034.02, 110544.81],
			["2024-01-15", 4079.9, 114624.71],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in third_asset_depr_schedule.get("depreciation_schedule")
		]

		self.assertEqual(schedules, expected_schedules)

	def test_difference_amount(self):
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=100000.0, location="Test Location")

		asset_name = frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name")
		asset_doc = frappe.get_doc("Asset", asset_name)
		asset_doc.calculate_depreciation = 1
		asset_doc.available_for_use_date = "2023-01-15"
		asset_doc.purchase_date = "2023-01-15"

		asset_doc.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 200,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 12,
				"frequency_of_depreciation": 1,
				"depreciation_start_date": "2023-01-31",
			},
		)
		asset_doc.submit()

		current_asset_value = get_asset_value_after_depreciation(asset_doc.name)
		adj_doc = make_asset_value_adjustment(
			asset=asset_doc.name,
			current_asset_value=current_asset_value,
			new_asset_value=40000,
			date="2023-01-20",
		)
		adj_doc.submit()
		difference_amount = adj_doc.new_asset_value - adj_doc.current_asset_value
		self.assertEqual(difference_amount, -60000)
		asset_doc.load_from_db()
		self.assertEqual(asset_doc.finance_books[0].value_after_depreciation, 40000.0)

	def test_expected_value_after_useful_life(self):
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=100000.0, location="Test Location")

		asset_name = frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name")
		asset_doc = frappe.get_doc("Asset", asset_name)
		asset_doc.calculate_depreciation = 1
		asset_doc.available_for_use_date = "2023-01-15"
		asset_doc.purchase_date = "2023-01-15"

		asset_doc.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 5000,
				"salvage_value_percentage": 5,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 12,
				"frequency_of_depreciation": 1,
				"depreciation_start_date": "2023-01-31",
			},
		)
		asset_doc.submit()
		self.assertEqual(asset_doc.finance_books[0].expected_value_after_useful_life, 5000.0)

		current_asset_value = get_asset_value_after_depreciation(asset_doc.name)
		adj_doc = make_asset_value_adjustment(
			asset=asset_doc.name,
			current_asset_value=current_asset_value,
			new_asset_value=40000,
			date="2023-01-20",
		)
		adj_doc.submit()
		difference_amount = adj_doc.new_asset_value - adj_doc.current_asset_value
		self.assertEqual(difference_amount, -60000)
		asset_doc.load_from_db()
		self.assertEqual(asset_doc.finance_books[0].value_after_depreciation, 40000.0)
		self.assertEqual(asset_doc.finance_books[0].expected_value_after_useful_life, 2000.0)

	def test_current_asset_value_is_recomputed_on_submit(self):
		asset = create_asset_for_value_adjustment()
		with self.change_settings("Accounts Settings", {"book_asset_depreciation_entry_automatically": 0}):
			self.assertRaisesRegex(
				frappe.ValidationError,
				"Post the depreciation entries",
				make_asset_value_adjustment,
				asset=asset.name,
				new_asset_value=30000,
				date="2023-08-21",
			)

		adjustment = make_asset_value_adjustment(
			asset=asset.name, current_asset_value=10000, new_asset_value=30000, date="2023-08-21"
		)
		# January to July are due on the adjustment date, though none is posted yet
		self.assertEqual(adjustment.current_asset_value, 50000)

		post_depreciation_entries(getdate("2023-01-31"))
		adjustment.submit()

		self.assertEqual(adjustment.current_asset_value, 50000)
		self.assertEqual(get_asset_value_after_depreciation(asset.name), 30000)
		schedule = get_asset_depr_schedule_doc(asset.name, "Active").depreciation_schedule
		self.assertTrue(all(row.journal_entry for row in schedule if cstr(row.schedule_date) < "2023-08-21"))

	def test_value_of_a_disposed_asset_cannot_be_adjusted(self):
		asset = create_asset_for_value_adjustment()
		adjustment = make_asset_value_adjustment(asset=asset.name, new_asset_value=100000, date="2023-01-15")
		adjustment.submit()
		scrap_asset(asset.name, "2023-09-30")

		self.assertRaises(frappe.ValidationError, adjustment.cancel)
		self.assertRaises(
			frappe.ValidationError,
			make_asset_value_adjustment,
			asset=asset.name,
			new_asset_value=50000,
			date="2023-10-15",
		)

	def test_cancel_restores_the_salvage_value(self):
		asset = create_asset_for_value_adjustment(
			expected_value_after_useful_life=12000, salvage_value_percentage=10
		)
		adjustment = make_asset_value_adjustment(asset=asset.name, new_asset_value=150000, date="2023-01-15")
		adjustment.submit()
		asset.reload()
		self.assertEqual(asset.finance_books[0].expected_value_after_useful_life, 15000)

		adjustment.cancel()
		asset.reload()
		self.assertEqual(asset.finance_books[0].expected_value_after_useful_life, 12000)

		adjustment = make_asset_value_adjustment(asset=asset.name, new_asset_value=0, date="2023-01-15")
		adjustment.submit()
		asset.reload()
		self.assertEqual(asset.finance_books[0].expected_value_after_useful_life, 0)

		adjustment.cancel()
		asset.reload()
		self.assertEqual(asset.finance_books[0].expected_value_after_useful_life, 12000)

	def test_adjustment_before_the_last_booked_depreciation_is_refused(self):
		asset = create_asset_for_value_adjustment()
		post_depreciation_entries(getdate("2023-03-31"))

		self.assertRaises(
			frappe.ValidationError,
			make_asset_value_adjustment,
			asset=asset.name,
			new_asset_value=100000,
			date="2023-02-15",
		)

	def test_last_booked_depreciation_of_another_finance_book_is_ignored(self):
		yearly_book = {
			"finance_book": "Test Finance Book 2",
			"depreciation_method": "Straight Line",
			"total_number_of_depreciations": 2,
			"frequency_of_depreciation": 12,
			"depreciation_start_date": "2023-01-31",
		}
		asset = create_asset_for_value_adjustment(
			extra_finance_books=[yearly_book], finance_book="Test Finance Book 1"
		)
		post_depreciation_entries(getdate("2023-03-31"))

		adjustment = make_asset_value_adjustment(
			asset=asset.name, finance_book="Test Finance Book 2", new_asset_value=100000, date="2023-02-15"
		)
		self.assertEqual(getdate(adjustment.date), getdate("2023-02-15"))

		default_book_value = frappe.db.get_value("Asset", asset.name, "value_after_depreciation")
		adjustment.submit()
		self.assertEqual(
			frappe.db.get_value("Asset", asset.name, "value_after_depreciation"), default_book_value
		)
		adjustment.cancel()
		self.assertEqual(
			frappe.db.get_value("Asset", asset.name, "value_after_depreciation"), default_book_value
		)

	def test_negative_new_asset_value_is_refused(self):
		asset = create_asset_for_value_adjustment()
		self.assertRaises(
			frappe.ValidationError,
			make_asset_value_adjustment,
			asset=asset.name,
			new_asset_value=-50000,
			date="2023-01-15",
		)

	def test_unchanged_value_and_missing_finance_book_are_refused(self):
		asset = create_asset_for_value_adjustment()
		self.assertRaises(
			frappe.ValidationError,
			make_asset_value_adjustment,
			asset=asset.name,
			new_asset_value=120000,
			date="2023-01-15",
		)

		adjustment = frappe.get_doc(
			{
				"doctype": "Asset Value Adjustment",
				"company": "_Test Company",
				"asset": asset.name,
				"finance_book": "Test Finance Book 1",
				"date": "2023-01-15",
				"new_asset_value": 100000,
				"difference_account": make_difference_account(),
			}
		)
		self.assertRaises(frappe.ValidationError, adjustment.insert)

	def test_adjustment_without_finance_book_is_refused_for_named_finance_books(self):
		other_book = {
			"finance_book": "Test Finance Book 2",
			"depreciation_method": "Straight Line",
			"total_number_of_depreciations": 6,
			"frequency_of_depreciation": 1,
			"depreciation_start_date": "2023-01-31",
		}
		asset = create_asset_for_value_adjustment(
			extra_finance_books=[other_book], finance_book="Test Finance Book 1"
		)
		other_book_schedule = get_asset_depr_schedule_doc(asset.name, "Active", "Test Finance Book 2").name
		self.assertRaises(
			frappe.ValidationError,
			make_asset_value_adjustment,
			asset=asset.name,
			new_asset_value=100000,
			date="2023-01-15",
		)

		adjusted_book_schedule = get_asset_depr_schedule_doc(asset.name, "Active", "Test Finance Book 1").name
		adjustment = make_asset_value_adjustment(
			asset=asset.name, finance_book="Test Finance Book 1", new_asset_value=100000, date="2023-01-15"
		)
		adjustment.submit()
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 100000)
		self.assertNotEqual(
			get_asset_depr_schedule_doc(asset.name, "Active", "Test Finance Book 1").name,
			adjusted_book_schedule,
		)
		self.assertEqual(
			get_asset_depr_schedule_doc(asset.name, "Active", "Test Finance Book 2").name, other_book_schedule
		)
		adjustment.cancel()
		self.assertEqual(
			get_asset_depr_schedule_doc(asset.name, "Active", "Test Finance Book 2").name, other_book_schedule
		)


def make_asset_value_adjustment(**args):
	args = frappe._dict(args)

	doc = frappe.get_doc(
		{
			"doctype": "Asset Value Adjustment",
			"company": args.company or "_Test Company",
			"asset": args.asset,
			"finance_book": args.finance_book,
			"date": args.date or nowdate(),
			"new_asset_value": args.new_asset_value,
			"current_asset_value": args.current_asset_value,
			"cost_center": args.get("cost_center", "Main - _TC"),
			"difference_account": make_difference_account(),
		}
	).insert()

	return doc


def make_difference_account(**args):
	account = "_Test Difference Account - _TC"
	if not frappe.db.exists("Account", account):
		acc = frappe.new_doc("Account")
		acc.account_name = "_Test Difference Account"
		acc.parent_account = "Direct Income - _TC"
		acc.company = "_Test Company"
		acc.is_group = 0
		acc.insert()
		return acc.name
	else:
		return account


def create_asset_for_value_adjustment(extra_finance_books: list | None = None, **finance_book):
	pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=120000.0, location="Test Location")
	asset = frappe.get_doc("Asset", frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name"))
	asset.calculate_depreciation = 1
	asset.available_for_use_date = "2023-01-01"
	asset.purchase_date = "2023-01-01"
	asset.append(
		"finance_books",
		{
			"depreciation_method": "Straight Line",
			"total_number_of_depreciations": 12,
			"frequency_of_depreciation": 1,
			"depreciation_start_date": "2023-01-31",
			**finance_book,
		},
	)
	for row in extra_finance_books or []:
		asset.append("finance_books", row)
	asset.submit()
	return asset
