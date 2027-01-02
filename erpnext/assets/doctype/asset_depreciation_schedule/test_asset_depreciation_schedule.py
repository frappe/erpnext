# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_months, cstr, flt, get_last_day, getdate

from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.assets.doctype.asset.asset import split_asset
from erpnext.assets.doctype.asset.depreciation import (
	_make_depreciation_entry,
	post_depreciation_entries,
)
from erpnext.assets.doctype.asset.test_asset import create_asset, get_gl_entries
from erpnext.assets.doctype.asset_depreciation_schedule.asset_depreciation_schedule import (
	get_asset_depr_schedule_doc,
	get_asset_depreciation_schedule,
	get_depr_schedule,
	reschedule_depreciation,
)
from erpnext.assets.doctype.asset_repair.test_asset_repair import create_asset_repair
from erpnext.assets.doctype.asset_value_adjustment.test_asset_value_adjustment import (
	make_asset_value_adjustment,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestAssetDepreciationSchedule(ERPNextTestSuite):
	def test_wdv_schedule_uses_asset_company_fiscal_year(self):
		self.addCleanup(frappe.cache.delete_value, "fiscal_years")

		india_fiscal_year = frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": "_Test Asset India FY 2032",
				"year_start_date": "2032-04-01",
				"year_end_date": "2033-03-31",
				"companies": [{"company": "_Test Company"}],
			}
		).insert()
		australia_fiscal_year = frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": "_Test Asset Australia FY 2032",
				"year_start_date": "2032-07-01",
				"year_end_date": "2033-06-30",
				"companies": [{"company": "_Test Company 1"}],
			}
		).insert()

		self.assertEqual(india_fiscal_year.disabled, 0)
		self.assertEqual(australia_fiscal_year.disabled, 0)

		asset = create_asset(
			company="_Test Company",
			calculate_depreciation=1,
			purchase_date="2032-11-01",
			available_for_use_date="2032-11-01",
			depreciation_start_date="2032-11-30",
			depreciation_method="Written Down Value",
			net_purchase_amount=100000,
			rate_of_depreciation=40,
			total_number_of_depreciations=12,
			frequency_of_depreciation=1,
		)

		schedule = get_depr_schedule(asset.name, "Draft")
		self.assertEqual(getdate(schedule[5].schedule_date), getdate("2033-04-30"))
		self.assertEqual(flt(schedule[5].depreciation_amount, 2), 2777.78)

	def test_complete_opening_periods(self):
		for available in ("2026-08-01", "2024-02-01"):
			for frequency in (1, 3, 6, 12):
				for opening in (1, 4):
					with self.subTest(available=available, frequency=frequency, opening=opening):
						start = get_last_day(add_months(available, (opening + 1) * frequency - 1))
						asset = create_asset(
							calculate_depreciation=1,
							available_for_use_date=available,
							depreciation_start_date=start,
							frequency_of_depreciation=frequency,
							total_number_of_depreciations=12,
							net_purchase_amount=13200,
							expected_value_after_useful_life=1200,
							opening_number_of_booked_depreciations=opening,
							opening_accumulated_depreciation=1000 * opening,
						)
						schedule = get_depr_schedule(asset.name, "Draft")
						self.assertEqual(
							[row.depreciation_amount for row in schedule], [1000] * (12 - opening)
						)
						self.assertEqual(schedule[-1].accumulated_depreciation_amount, 12000)
						self.assertEqual(getdate(schedule[0].schedule_date), start)

	def test_throw_error_if_another_asset_depr_schedule_exist(self):
		asset = create_asset(item_code="Macbook Pro", calculate_depreciation=1, submit=1)

		first_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Active")

		second_asset_depr_schedule = frappe.get_doc(
			{"doctype": "Asset Depreciation Schedule", "asset": asset.name, "finance_book": None}
		)

		self.assertRaises(frappe.ValidationError, second_asset_depr_schedule.insert)

	def test_daily_prorata_based_depr_on_sl_method(self):
		frappe.db.set_single_value("Accounts Settings", "calculate_depr_using_total_days", 0)
		asset = create_asset(
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			daily_prorata_based=1,
			available_for_use_date="2020-01-01",
			depreciation_start_date="2020-01-31",
			frequency_of_depreciation=1,
			total_number_of_depreciations=24,
		)

		expected_schedules = [
			["2020-01-31", 4234.97, 4234.97],
			["2020-02-29", 3961.75, 8196.72],
			["2020-03-31", 4234.97, 12431.69],
			["2020-04-30", 4098.36, 16530.05],
			["2020-05-31", 4234.97, 20765.02],
			["2020-06-30", 4098.36, 24863.38],
			["2020-07-31", 4234.97, 29098.35],
			["2020-08-31", 4234.97, 33333.32],
			["2020-09-30", 4098.36, 37431.68],
			["2020-10-31", 4234.97, 41666.65],
			["2020-11-30", 4098.36, 45765.01],
			["2020-12-31", 4234.97, 49999.98],
			["2021-01-31", 4246.58, 54246.56],
			["2021-02-28", 3835.62, 58082.18],
			["2021-03-31", 4246.58, 62328.76],
			["2021-04-30", 4109.59, 66438.35],
			["2021-05-31", 4246.58, 70684.93],
			["2021-06-30", 4109.59, 74794.52],
			["2021-07-31", 4246.58, 79041.1],
			["2021-08-31", 4246.58, 83287.68],
			["2021-09-30", 4109.59, 87397.27],
			["2021-10-31", 4246.58, 91643.85],
			["2021-11-30", 4109.59, 95753.44],
			["2021-12-31", 4246.56, 100000.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]
		self.assertEqual(schedules, expected_schedules)

	def test_schedule_for_slm_for_existing_asset_daily_pro_rata_enabled(self):
		frappe.db.set_single_value("Accounts Settings", "calculate_depr_using_total_days", 1)
		asset = create_asset(
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2023-10-10",
			asset_type="Existing Asset",
			opening_number_of_booked_depreciations=9,
			opening_accumulated_depreciation=265,
			depreciation_start_date="2024-07-31",
			total_number_of_depreciations=24,
			frequency_of_depreciation=1,
			net_purchase_amount=731,
			daily_prorata_based=1,
		)

		expected_schedules = [
			["2024-07-31", 31.0, 296.0],
			["2024-08-31", 31.0, 327.0],
			["2024-09-30", 30.0, 357.0],
			["2024-10-31", 31.0, 388.0],
			["2024-11-30", 30.0, 418.0],
			["2024-12-31", 31.0, 449.0],
			["2025-01-31", 31.0, 480.0],
			["2025-02-28", 28.0, 508.0],
			["2025-03-31", 31.0, 539.0],
			["2025-04-30", 30.0, 569.0],
			["2025-05-31", 31.0, 600.0],
			["2025-06-30", 30.0, 630.0],
			["2025-07-31", 31.0, 661.0],
			["2025-08-31", 31.0, 692.0],
			["2025-09-30", 30.0, 722.0],
			["2025-10-10", 9.0, 731.0],
		]
		schedules = [
			[cstr(d.schedule_date), flt(d.depreciation_amount, 2), d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]
		self.assertEqual(schedules, expected_schedules)
		frappe.db.set_single_value("Accounts Settings", "calculate_depr_using_total_days", 0)

	def test_schedule_for_slm_for_existing_asset(self):
		asset = create_asset(
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2023-10-10",
			asset_type="Existing Asset",
			opening_number_of_booked_depreciations=9,
			opening_accumulated_depreciation=265.30,
			depreciation_start_date="2024-07-31",
			total_number_of_depreciations=24,
			frequency_of_depreciation=1,
			net_purchase_amount=731,
		)

		expected_schedules = [
			["2024-07-31", 30.46, 295.76],
			["2024-08-31", 30.46, 326.22],
			["2024-09-30", 30.46, 356.68],
			["2024-10-31", 30.46, 387.14],
			["2024-11-30", 30.46, 417.6],
			["2024-12-31", 30.46, 448.06],
			["2025-01-31", 30.46, 478.52],
			["2025-02-28", 30.46, 508.98],
			["2025-03-31", 30.46, 539.44],
			["2025-04-30", 30.46, 569.9],
			["2025-05-31", 30.46, 600.36],
			["2025-06-30", 30.46, 630.82],
			["2025-07-31", 30.46, 661.28],
			["2025-08-31", 30.46, 691.74],
			["2025-09-30", 30.46, 722.2],
			["2025-10-10", 8.8, 731.0],
		]
		schedules = [
			[cstr(d.schedule_date), flt(d.depreciation_amount, 2), d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]
		self.assertEqual(schedules, expected_schedules)

	def test_existing_asset_partial_first_period_with_month_end_posting_date(self):
		cases = (
			("2024-04-15", "2026-04-30", 1, 60, 24, 46000, 2029.25, "2029-04-15"),
			("2025-05-16", "2026-06-30", 3, 8, 4, 55000, 14462.1, "2027-05-16"),
		)
		for available, start, frequency, total, opening, opening_depr, amount, last_date in cases:
			with self.subTest(frequency=frequency):
				asset = create_asset(
					calculate_depreciation=1,
					available_for_use_date=available,
					depreciation_start_date=start,
					frequency_of_depreciation=frequency,
					total_number_of_depreciations=total,
					net_purchase_amount=120000,
					opening_number_of_booked_depreciations=opening,
					opening_accumulated_depreciation=opening_depr,
				)
				schedule = get_depr_schedule(asset.name, "Draft")
				self.assertEqual(flt(schedule[0].depreciation_amount, 2), amount)
				self.assertEqual(flt(schedule[1].depreciation_amount, 2), amount)
				self.assertEqual(getdate(schedule[-1].schedule_date), getdate(last_date))
				self.assertEqual(schedule[-1].accumulated_depreciation_amount, 120000)

	def test_schedule_sl_method_for_existing_asset_with_frequency_of_3_months(self):
		asset = create_asset(
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2023-11-01",
			asset_type="Existing Asset",
			opening_number_of_booked_depreciations=4,
			opening_accumulated_depreciation=223.15,
			depreciation_start_date="2024-12-31",
			total_number_of_depreciations=12,
			frequency_of_depreciation=3,
			net_purchase_amount=731,
		)

		expected_schedules = [
			["2024-12-31", 60.92, 284.07],
			["2025-03-31", 60.92, 344.99],
			["2025-06-30", 60.92, 405.91],
			["2025-09-30", 60.92, 466.83],
			["2025-12-31", 60.92, 527.75],
			["2026-03-31", 60.92, 588.67],
			["2026-06-30", 60.92, 649.59],
			["2026-09-30", 60.92, 710.51],
			["2026-11-01", 20.49, 731.0],
		]
		schedules = [
			[cstr(d.schedule_date), flt(d.depreciation_amount, 2), d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]
		self.assertEqual(schedules, expected_schedules)

	# Enable Checkbox to Calculate depreciation using total days in depreciation period
	def test_daily_prorata_based_depr_after_enabling_configuration(self):
		frappe.db.set_single_value("Accounts Settings", "calculate_depr_using_total_days", 1)

		asset = create_asset(
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			daily_prorata_based=1,
			net_purchase_amount=1096,
			available_for_use_date="2020-01-15",
			depreciation_start_date="2020-01-31",
			frequency_of_depreciation=1,
			total_number_of_depreciations=36,
		)

		expected_schedule = [
			["2020-01-31", 17.0, 17.0],
			["2020-02-29", 29.0, 46.0],
			["2020-03-31", 31.0, 77.0],
			["2020-04-30", 30.0, 107.0],
			["2020-05-31", 31.0, 138.0],
			["2020-06-30", 30.0, 168.0],
			["2020-07-31", 31.0, 199.0],
			["2020-08-31", 31.0, 230.0],
			["2020-09-30", 30.0, 260.0],
			["2020-10-31", 31.0, 291.0],
			["2020-11-30", 30.0, 321.0],
			["2020-12-31", 31.0, 352.0],
			["2021-01-31", 31.0, 383.0],
			["2021-02-28", 28.0, 411.0],
			["2021-03-31", 31.0, 442.0],
			["2021-04-30", 30.0, 472.0],
			["2021-05-31", 31.0, 503.0],
			["2021-06-30", 30.0, 533.0],
			["2021-07-31", 31.0, 564.0],
			["2021-08-31", 31.0, 595.0],
			["2021-09-30", 30.0, 625.0],
			["2021-10-31", 31.0, 656.0],
			["2021-11-30", 30.0, 686.0],
			["2021-12-31", 31.0, 717.0],
			["2022-01-31", 31.0, 748.0],
			["2022-02-28", 28.0, 776.0],
			["2022-03-31", 31.0, 807.0],
			["2022-04-30", 30.0, 837.0],
			["2022-05-31", 31.0, 868.0],
			["2022-06-30", 30.0, 898.0],
			["2022-07-31", 31.0, 929.0],
			["2022-08-31", 31.0, 960.0],
			["2022-09-30", 30.0, 990.0],
			["2022-10-31", 31.0, 1021.0],
			["2022-11-30", 30.0, 1051.0],
			["2022-12-31", 31.0, 1082.0],
			["2023-01-15", 14.0, 1096.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]
		self.assertEqual(schedules, expected_schedule)
		frappe.db.set_single_value("Accounts Settings", "calculate_depr_using_total_days", 0)

	# Test for Written Down Value Method
	# Frequency of deprciation = 3
	def test_for_daily_prorata_based_depreciation_wdv_method_frequency_3_months(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			depreciation_method="Written Down Value",
			daily_prorata_based=1,
			available_for_use_date="2021-02-20",
			depreciation_start_date="2021-03-31",
			frequency_of_depreciation=3,
			total_number_of_depreciations=6,
			rate_of_depreciation=40,
		)

		expected_schedules = [
			["2021-03-31", 4383.56, 4383.56],
			["2021-06-30", 9972.6, 14356.16],
			["2021-09-30", 10082.19, 24438.35],
			["2021-12-31", 10082.19, 34520.54],
			["2022-03-31", 6458.25, 40978.79],
			["2022-06-30", 6530.01, 47508.8],
			["2022-08-20", 52491.2, 100000.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]
		self.assertEqual(schedules, expected_schedules)

	# Frequency of deprciation = 6
	def test_for_daily_prorata_based_depreciation_wdv_method_frequency_6_months(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			depreciation_method="Written Down Value",
			daily_prorata_based=1,
			available_for_use_date="2020-02-20",
			depreciation_start_date="2020-02-29",
			frequency_of_depreciation=6,
			total_number_of_depreciations=6,
			rate_of_depreciation=40,
		)

		expected_schedules = [
			["2020-02-29", 1092.9, 1092.9],
			["2020-08-31", 20109.29, 21202.19],
			["2021-02-28", 15630.03, 36832.22],
			["2021-08-31", 15889.09, 52721.31],
			["2022-02-28", 9378.02, 62099.33],
			["2022-08-31", 9533.46, 71632.79],
			["2023-02-20", 28367.21, 100000.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]
		self.assertEqual(schedules, expected_schedules)

	# Frequency of deprciation = 12
	def test_for_daily_prorata_based_depreciation_wdv_method_frequency_12_months(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			depreciation_method="Written Down Value",
			daily_prorata_based=1,
			available_for_use_date="2020-02-20",
			depreciation_start_date="2020-03-31",
			frequency_of_depreciation=12,
			total_number_of_depreciations=4,
			rate_of_depreciation=40,
		)

		expected_schedules = [
			["2020-03-31", 4480.87, 4480.87],
			["2021-03-31", 38207.65, 42688.52],
			["2022-03-31", 22924.59, 65613.11],
			["2023-03-31", 13754.76, 79367.87],
			["2024-02-20", 20632.13, 100000],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]
		self.assertEqual(schedules, expected_schedules)

	def test_update_total_number_of_booked_depreciations(self):
		# check if updates total number of booked depreciations when depreciation gets booked
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			opening_accumulated_depreciation=2000,
			opening_number_of_booked_depreciations=2,
			depreciation_method="Straight Line",
			available_for_use_date="2020-01-01",
			depreciation_start_date="2020-03-31",
			frequency_of_depreciation=1,
			total_number_of_depreciations=24,
			submit=1,
		)

		post_depreciation_entries(date="2021-03-31")
		asset.reload()
		"""
		opening_number_of_booked_depreciations = 2
		number_of_booked_depreciations till 2021-03-31 = 13
		total_number_of_booked_depreciations = 15
		"""
		self.assertEqual(asset.finance_books[0].total_number_of_booked_depreciations, 15)

		# cancel depreciation entry
		depr_entry = get_depr_schedule(asset.name, "Active")[0].journal_entry

		frappe.get_doc("Journal Entry", depr_entry).cancel()
		asset.reload()

		self.assertEqual(asset.finance_books[0].total_number_of_booked_depreciations, 14)

	def test_depreciation_schedule_after_cancelling_asset_repair(self):
		asset = create_asset(
			item_code="Macbook Pro",
			net_purchase_amount=500,
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2023-01-01",
			depreciation_start_date="2023-01-31",
			frequency_of_depreciation=1,
			total_number_of_depreciations=12,
			submit=1,
		)

		expected_depreciation_before_repair = [
			["2023-01-31", 41.67, 41.67],
			["2023-02-28", 41.67, 83.34],
			["2023-03-31", 41.67, 125.01],
			["2023-04-30", 41.67, 166.68],
			["2023-05-31", 41.67, 208.35],
			["2023-06-30", 41.67, 250.02],
			["2023-07-31", 41.67, 291.69],
			["2023-08-31", 41.67, 333.36],
			["2023-09-30", 41.67, 375.03],
			["2023-10-31", 41.67, 416.7],
			["2023-11-30", 41.67, 458.37],
			["2023-12-31", 41.63, 500.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_repair)
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 500)

		asset_repair = create_asset_repair(
			asset=asset,
			capitalize_repair_cost=1,
			item="_Test Non Stock Item",
			failure_date="2023-04-01",
			pi_repair_cost1=60,
			pi_repair_cost2=40,
			increase_in_asset_life=0,
			submit=1,
		)
		self.assertEqual(asset_repair.total_repair_cost, 100)

		expected_depreciation_after_repair = [
			["2023-01-31", 50.0, 50.0],
			["2023-02-28", 50.0, 100.0],
			["2023-03-31", 50.0, 150.0],
			["2023-04-30", 50.0, 200.0],
			["2023-05-31", 50.0, 250.0],
			["2023-06-30", 50.0, 300.0],
			["2023-07-31", 50.0, 350.0],
			["2023-08-31", 50.0, 400.0],
			["2023-09-30", 50.0, 450.0],
			["2023-10-31", 50.0, 500.0],
			["2023-11-30", 50.0, 550.0],
			["2023-12-31", 50.0, 600.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_repair)
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 600)

		asset_repair.cancel()

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_repair)
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 500)

	def test_depreciation_schedule_after_cancelling_asset_repair_for_6_months_frequency(self):
		asset = create_asset(
			item_code="Macbook Pro",
			net_purchase_amount=500,
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2023-01-01",
			depreciation_start_date="2023-06-30",
			frequency_of_depreciation=6,
			total_number_of_depreciations=4,
			submit=1,
		)

		expected_depreciation_before_repair = [
			["2023-06-30", 125.0, 125.0],
			["2023-12-31", 125.0, 250.0],
			["2024-06-30", 125.0, 375.0],
			["2024-12-31", 125.0, 500.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]

		self.assertEqual(schedules, expected_depreciation_before_repair)

		asset_repair = create_asset_repair(
			asset=asset,
			capitalize_repair_cost=1,
			item="_Test Non Stock Item",
			failure_date="2023-04-01",
			pi_repair_cost1=60,
			pi_repair_cost2=40,
			increase_in_asset_life=0,
			submit=1,
		)
		self.assertEqual(asset_repair.total_repair_cost, 100)

		expected_depreciation_after_repair = [
			["2023-06-30", 150.0, 150.0],
			["2023-12-31", 150.0, 300.0],
			["2024-06-30", 150.0, 450.0],
			["2024-12-31", 150.0, 600.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]

		self.assertEqual(schedules, expected_depreciation_after_repair)
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 600)

		asset_repair.cancel()

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_repair)
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 500)

	def test_depreciation_schedule_after_cancelling_asset_repair_for_existing_asset(self):
		asset = create_asset(
			item_code="Macbook Pro",
			net_purchase_amount=500,
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2023-01-15",
			depreciation_start_date="2023-03-31",
			frequency_of_depreciation=1,
			total_number_of_depreciations=12,
			asset_type="Existing Asset",
			opening_accumulated_depreciation=64.52,
			opening_number_of_booked_depreciations=2,
			submit=1,
		)

		expected_depreciation_before_repair = [
			["2023-03-31", 41.67, 106.19],
			["2023-04-30", 41.67, 147.86],
			["2023-05-31", 41.67, 189.53],
			["2023-06-30", 41.67, 231.2],
			["2023-07-31", 41.67, 272.87],
			["2023-08-31", 41.67, 314.54],
			["2023-09-30", 41.67, 356.21],
			["2023-10-31", 41.67, 397.88],
			["2023-11-30", 41.67, 439.55],
			["2023-12-31", 41.67, 481.22],
			["2024-01-15", 18.78, 500.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_repair)

		asset_repair = create_asset_repair(
			asset=asset,
			capitalize_repair_cost=1,
			item="_Test Non Stock Item",
			failure_date="2023-04-01",
			pi_repair_cost1=60,
			pi_repair_cost2=40,
			increase_in_asset_life=0,
			submit=1,
		)
		self.assertEqual(asset_repair.total_repair_cost, 100)

		expected_depreciation_after_repair = [
			["2023-03-31", 51.23, 115.75],
			["2023-04-30", 51.23, 166.98],
			["2023-05-31", 51.23, 218.21],
			["2023-06-30", 51.23, 269.44],
			["2023-07-31", 51.23, 320.67],
			["2023-08-31", 51.23, 371.9],
			["2023-09-30", 51.23, 423.13],
			["2023-10-31", 51.23, 474.36],
			["2023-11-30", 51.23, 525.59],
			["2023-12-31", 51.23, 576.82],
			["2024-01-15", 23.18, 600.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_repair)

		asset_repair.cancel()

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]

		self.assertEqual(schedules, expected_depreciation_before_repair)
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 435.48)

	def test_wdv_depreciation_schedule_after_cancelling_asset_repair(self):
		asset = create_asset(
			item_code="Macbook Pro",
			net_purchase_amount=500,
			calculate_depreciation=1,
			depreciation_method="Written Down Value",
			available_for_use_date="2023-04-01",
			depreciation_start_date="2023-12-31",
			frequency_of_depreciation=12,
			total_number_of_depreciations=4,
			rate_of_depreciation=40,
			submit=1,
		)

		expected_depreciation_before_repair = [
			["2023-12-31", 150.68, 150.68],
			["2024-12-31", 139.73, 290.41],
			["2025-12-31", 83.84, 374.25],
			["2026-12-31", 50.3, 424.55],
			["2027-04-01", 75.45, 500.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_repair)

		asset_repair = create_asset_repair(
			asset=asset,
			capitalize_repair_cost=1,
			item="_Test Non Stock Item",
			failure_date="2024-01-01",
			pi_repair_cost1=60,
			pi_repair_cost2=40,
			increase_in_asset_life=0,
			submit=1,
		)

		expected_depreciation_after_repair = [
			["2023-12-31", 180.82, 180.82],
			["2024-12-31", 167.67, 348.49],
			["2025-12-31", 100.6, 449.09],
			["2026-12-31", 60.36, 509.45],
			["2027-04-01", 90.55, 600.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_repair)

		asset_repair.cancel()
		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]

		self.assertEqual(schedules, expected_depreciation_before_repair)

	def test_daily_prorata_based_depreciation_schedule_after_cancelling_asset_repair(self):
		asset = create_asset(
			item_code="Macbook Pro",
			net_purchase_amount=500,
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2023-01-01",
			depreciation_start_date="2023-01-31",
			daily_prorata_based=1,
			frequency_of_depreciation=1,
			total_number_of_depreciations=12,
			submit=1,
		)

		expected_depreciation_before_repair = [
			["2023-01-31", 42.47, 42.47],
			["2023-02-28", 38.36, 80.83],
			["2023-03-31", 42.47, 123.3],
			["2023-04-30", 41.1, 164.4],
			["2023-05-31", 42.47, 206.87],
			["2023-06-30", 41.1, 247.97],
			["2023-07-31", 42.47, 290.44],
			["2023-08-31", 42.47, 332.91],
			["2023-09-30", 41.1, 374.01],
			["2023-10-31", 42.47, 416.48],
			["2023-11-30", 41.1, 457.58],
			["2023-12-31", 42.42, 500.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_repair)

		asset_repair = create_asset_repair(
			asset=asset,
			capitalize_repair_cost=1,
			item="_Test Non Stock Item",
			failure_date="2023-04-01",
			pi_repair_cost1=60,
			pi_repair_cost2=40,
			increase_in_asset_life=0,
			submit=1,
		)
		self.assertEqual(asset_repair.total_repair_cost, 100)

		expected_depreciation_after_repair = [
			["2023-01-31", 50.96, 50.96],
			["2023-02-28", 46.03, 96.99],
			["2023-03-31", 50.96, 147.95],
			["2023-04-30", 49.32, 197.27],
			["2023-05-31", 50.96, 248.23],
			["2023-06-30", 49.32, 297.55],
			["2023-07-31", 50.96, 348.51],
			["2023-08-31", 50.96, 399.47],
			["2023-09-30", 49.32, 448.79],
			["2023-10-31", 50.96, 499.75],
			["2023-11-30", 49.32, 549.07],
			["2023-12-31", 50.93, 600.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_repair)
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 600)

		asset_repair.cancel()

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_repair)
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 500)

	def test_depreciation_schedule_after_cancelling_asset_value_adjustent(self):
		asset = create_asset(
			item_code="Macbook Pro",
			net_purchase_amount=1000,
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2023-01-01",
			depreciation_start_date="2023-01-31",
			frequency_of_depreciation=1,
			total_number_of_depreciations=12,
			submit=1,
		)

		expected_depreciation_before_adjustment = [
			["2023-01-31", 83.33, 83.33],
			["2023-02-28", 83.33, 166.66],
			["2023-03-31", 83.33, 249.99],
			["2023-04-30", 83.33, 333.32],
			["2023-05-31", 83.33, 416.65],
			["2023-06-30", 83.33, 499.98],
			["2023-07-31", 83.33, 583.31],
			["2023-08-31", 83.33, 666.64],
			["2023-09-30", 83.33, 749.97],
			["2023-10-31", 83.33, 833.3],
			["2023-11-30", 83.33, 916.63],
			["2023-12-31", 83.37, 1000.0],
		]
		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_adjustment)

		current_asset_value = asset.finance_books[0].value_after_depreciation
		asset_value_adjustment = make_asset_value_adjustment(
			asset=asset.name,
			date="2023-01-15",
			current_asset_value=current_asset_value,
			new_asset_value=1200,
		)
		asset_value_adjustment.submit()

		expected_depreciation_after_adjustment = [
			["2023-01-31", 100.0, 100.0],
			["2023-02-28", 100.0, 200.0],
			["2023-03-31", 100.0, 300.0],
			["2023-04-30", 100.0, 400.0],
			["2023-05-31", 100.0, 500.0],
			["2023-06-30", 100.0, 600.0],
			["2023-07-31", 100.0, 700.0],
			["2023-08-31", 100.0, 800.0],
			["2023-09-30", 100.0, 900.0],
			["2023-10-31", 100.0, 1000.0],
			["2023-11-30", 100.0, 1100.0],
			["2023-12-31", 100.0, 1200.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_adjustment)

		asset_value_adjustment.cancel()
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 1000)

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_adjustment)

	def test_depreciation_on_return_of_sold_asset(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		asset = create_asset(item_code="Macbook Pro", calculate_depreciation=1, submit=1)
		post_depreciation_entries(getdate("2021-09-30"))

		si = create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=90000, posting_date=getdate("2021-09-30")
		)
		return_si = make_return_doc("Sales Invoice", si.name)
		return_si.submit()
		asset.load_from_db()

		expected_values = [
			["2020-06-30", 1366.12, 1366.12, True],
			["2021-06-30", 20000.0, 21366.12, True],
			["2022-06-30", 20000.0, 41366.12, False],
			["2023-06-30", 20000.0, 61366.12, False],
			["2024-06-30", 20000.0, 81366.12, False],
			["2025-06-06", 18633.88, 100000.0, False],
		]

		for i, schedule in enumerate(get_depr_schedule(asset.name, "Active")):
			self.assertEqual(getdate(expected_values[i][0]), schedule.schedule_date)
			self.assertEqual(expected_values[i][1], schedule.depreciation_amount)
			self.assertEqual(expected_values[i][2], schedule.accumulated_depreciation_amount)
			self.assertEqual(schedule.journal_entry, schedule.journal_entry)

	def test_depreciation_schedule_after_cancelling_asset_value_adjustent_for_existing_asset(self):
		asset = create_asset(
			item_code="Macbook Pro",
			net_purchase_amount=500,
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2023-01-15",
			depreciation_start_date="2023-03-31",
			frequency_of_depreciation=1,
			total_number_of_depreciations=12,
			asset_type="Existing Asset",
			opening_accumulated_depreciation=64.52,
			opening_number_of_booked_depreciations=2,
			submit=1,
		)

		expected_depreciation_before_adjustment = [
			["2023-03-31", 41.67, 106.19],
			["2023-04-30", 41.67, 147.86],
			["2023-05-31", 41.67, 189.53],
			["2023-06-30", 41.67, 231.2],
			["2023-07-31", 41.67, 272.87],
			["2023-08-31", 41.67, 314.54],
			["2023-09-30", 41.67, 356.21],
			["2023-10-31", 41.67, 397.88],
			["2023-11-30", 41.67, 439.55],
			["2023-12-31", 41.67, 481.22],
			["2024-01-15", 18.78, 500.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_adjustment)

		current_asset_value = asset.finance_books[0].value_after_depreciation
		asset_value_adjustment = make_asset_value_adjustment(
			asset=asset.name,
			date="2023-03-01",
			current_asset_value=current_asset_value,
			new_asset_value=600,
		)
		asset_value_adjustment.submit()

		expected_depreciation_after_adjustment = [
			["2023-03-31", 57.41, 121.93],
			["2023-04-30", 57.41, 179.34],
			["2023-05-31", 57.41, 236.75],
			["2023-06-30", 57.41, 294.16],
			["2023-07-31", 57.41, 351.57],
			["2023-08-31", 57.41, 408.98],
			["2023-09-30", 57.41, 466.39],
			["2023-10-31", 57.41, 523.8],
			["2023-11-30", 57.41, 581.21],
			["2023-12-31", 57.41, 638.62],
			["2024-01-15", 25.9, 664.52],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_adjustment)

		asset_value_adjustment.cancel()

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]

		self.assertEqual(schedules, expected_depreciation_before_adjustment)

	def test_depreciation_schedule_for_parallel_adjustment_and_repair(self):
		asset = create_asset(
			item_code="Macbook Pro",
			net_purchase_amount=600,
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2021-01-01",
			depreciation_start_date="2021-12-31",
			frequency_of_depreciation=12,
			total_number_of_depreciations=3,
			asset_type="Existing Asset",
			submit=1,
		)
		post_depreciation_entries(date="2021-12-31")
		asset.reload()

		expected_depreciation_before_adjustment = [
			["2021-12-31", 200, 200],
			["2022-12-31", 200, 400],
			["2023-12-31", 200, 600],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_adjustment)

		current_asset_value = asset.finance_books[0].value_after_depreciation
		asset_value_adjustment = make_asset_value_adjustment(
			asset=asset.name,
			date="2022-01-15",
			current_asset_value=current_asset_value,
			new_asset_value=500,
		)
		asset_value_adjustment.submit()

		expected_depreciation_after_adjustment = [
			["2021-12-31", 200, 200],
			["2022-12-31", 250, 450],
			["2023-12-31", 250, 700],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_adjustment)

		asset_repair = create_asset_repair(
			asset=asset,
			capitalize_repair_cost=1,
			item="_Test Non Stock Item",
			failure_date="2022-01-20",
			pi_repair_cost1=60,
			pi_repair_cost2=40,
			increase_in_asset_life=0,
			submit=1,
		)
		self.assertEqual(asset_repair.total_repair_cost, 100)

		expected_depreciation_after_repair = [
			["2021-12-31", 200, 200],
			["2022-12-31", 300, 500],
			["2023-12-31", 300, 800],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_repair)
		asset.reload()

		asset_value_adjustment.cancel()

		expected_depreciation_after_cancelling_adjustment = [
			["2021-12-31", 200, 200],
			["2022-12-31", 250, 450],
			["2023-12-31", 250, 700],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]

		self.assertEqual(schedules, expected_depreciation_after_cancelling_adjustment)

	def test_depreciation_schedule_after_sale_of_asset(self):
		asset = create_asset(
			item_code="Macbook Pro",
			net_purchase_amount=600,
			calculate_depreciation=1,
			depreciation_method="Straight Line",
			available_for_use_date="2021-01-01",
			depreciation_start_date="2021-12-31",
			frequency_of_depreciation=12,
			total_number_of_depreciations=3,
			asset_type="Existing Asset",
			submit=1,
		)
		post_depreciation_entries(date="2021-12-31")
		asset.reload()

		expected_depreciation_before_adjustment = [
			["2021-12-31", 200, 200],
			["2022-12-31", 200, 400],
			["2023-12-31", 200, 600],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_adjustment)

		current_asset_value = asset.finance_books[0].value_after_depreciation
		asset_value_adjustment = make_asset_value_adjustment(
			asset=asset.name,
			date="2022-01-15",
			current_asset_value=current_asset_value,
			new_asset_value=500,
		)
		asset_value_adjustment.submit()

		expected_depreciation_after_adjustment = [
			["2021-12-31", 200, 200],
			["2022-12-31", 250, 450],
			["2023-12-31", 250, 700],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_adjustment)

		si = create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=300, posting_date=getdate("2022-04-01")
		)
		asset.load_from_db()

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Sold")

		expected_depreciation_after_sale = [
			["2021-12-31", 200.0, 200.0],
			["2022-04-01", 62.33, 262.33],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_sale)

		si.cancel()
		asset.reload()

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Partially Depreciated")

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_adjustment)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"calculate_depr_using_total_days": 0})
	def test_asset_sale_in_final_partial_period(self):
		disposal_account = frappe.get_cached_value("Company", "_Test Company", "disposal_account")
		for salvage_value, partial_depreciation, full_depreciation in (
			(0, 12444.45, 18666.67),
			(12000, 11200, 16800),
		):
			asset = create_asset(
				net_purchase_amount=120000,
				calculate_depreciation=1,
				available_for_use_date="2026-04-15",
				depreciation_start_date="2026-04-30",
				frequency_of_depreciation=1,
				total_number_of_depreciations=3,
				expected_value_after_useful_life=salvage_value,
				submit=1,
			)
			schedule = get_asset_depr_schedule_doc(asset.name, "Active")
			_make_depreciation_entry(schedule.name, "2026-06-30")
			asset.reload()
			original_value = asset.finance_books[0].value_after_depreciation
			original_schedule = [
				(row.schedule_date, row.depreciation_amount)
				for row in get_depr_schedule(asset.name, "Active")
			]

			for sale_date, depreciation in (
				("2026-07-10", partial_depreciation),
				("2026-07-15", full_depreciation),
				("2026-07-25", full_depreciation),
			):
				invoice = create_sales_invoice(
					item_code=asset.item_code,
					asset=asset.name,
					qty=1,
					rate=10000,
					posting_date=sale_date,
				)
				with self.subTest(salvage_value=salvage_value, sale_date=sale_date):
					asset.reload()
					schedule = get_depr_schedule(asset.name, "Active")
					self.assertEqual(schedule[-1].depreciation_amount, depreciation)
					self.assertEqual(
						asset.finance_books[0].value_after_depreciation, flt(original_value - depreciation, 2)
					)
					gain = flt(10000 - original_value + depreciation, 2)
					self.assertCountEqual(
						get_gl_entries("Sales Invoice", invoice.name),
						[
							("Debtors - _TC", 10000, 0),
							("_Test Fixed Asset - _TC", 0, 120000),
							(
								"_Test Accumulated Depreciations - _TC",
								flt(120000 - original_value + depreciation, 2),
								0,
							),
							(disposal_account, max(-gain, 0), max(gain, 0)),
						],
					)

				invoice.cancel()
				asset.reload()
				self.assertEqual(asset.finance_books[0].value_after_depreciation, original_value)
				self.assertEqual(
					[
						(row.schedule_date, row.depreciation_amount)
						for row in get_depr_schedule(asset.name, "Active")
					],
					original_schedule,
				)

	def test_depreciation_schedule_after_sale_of_asset_wdv_method(self):
		asset = create_asset(
			item_code="Macbook Pro",
			net_purchase_amount=500,
			calculate_depreciation=1,
			depreciation_method="Written Down Value",
			available_for_use_date="2021-01-01",
			depreciation_start_date="2021-12-31",
			rate_of_depreciation=50,
			frequency_of_depreciation=12,
			total_number_of_depreciations=3,
			asset_type="Existing Asset",
			submit=1,
		)
		post_depreciation_entries(date="2021-12-31")
		asset.reload()

		expected_depreciation_before_repair = [
			["2021-12-31", 250.0, 250.0],
			["2022-12-31", 125.0, 375.0],
			["2023-12-31", 125.0, 500.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_before_repair)

		create_asset_repair(
			asset=asset,
			capitalize_repair_cost=1,
			item="_Test Non Stock Item",
			failure_date="2022-03-01",
			pi_repair_cost1=60,
			pi_repair_cost2=40,
			increase_in_asset_life=0,
			submit=1,
		)

		expected_depreciation_after_repair = [
			["2021-12-31", 250.0, 250.0],
			["2022-12-31", 175.0, 425.0],
			["2023-12-31", 175.0, 600.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_repair)

		si = create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=300, posting_date=getdate("2022-04-01")
		)
		asset.load_from_db()

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Sold")

		expected_depreciation_after_sale = [
			["2021-12-31", 250.0, 250.0],
			["2022-04-01", 43.63, 293.63],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_sale)

		si.cancel()
		asset.reload()
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Partially Depreciated")

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, expected_depreciation_after_repair)

	def test_index_range_does_not_repost_booked_or_future_rows(self):
		asset = create_monthly_asset()
		schedule_name = get_asset_depr_schedule_doc(asset.name, "Active").name
		_make_depreciation_entry(schedule_name, "2023-05-31")
		cancel_depreciation_entry(asset.name, "2023-02-28")

		# indexes as passed by the scheduler for the unbooked due rows (Feb to Jun)
		_make_depreciation_entry(schedule_name, "2023-06-30", 1, 6)
		_make_depreciation_entry(schedule_name, "2023-06-30", 1, 12)

		self.assertEqual(get_depreciation_entry_count(asset.name), 6)
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "value_after_depreciation"), 600)

	def test_reschedule_keeps_rows_booked_after_a_cancelled_entry(self):
		asset = create_monthly_asset()
		_make_depreciation_entry(get_asset_depr_schedule_doc(asset.name, "Active").name, "2023-05-31")
		cancel_depreciation_entry(asset.name, "2023-02-28")

		asset.reload()
		reschedule_depreciation(asset, "Rescheduled")

		schedule = get_depr_schedule(asset.name, "Active")
		booked_dates = [cstr(d.schedule_date) for d in schedule if d.journal_entry]
		self.assertEqual(booked_dates, ["2023-01-31", "2023-03-31", "2023-04-30", "2023-05-31"])
		self.assertEqual(len({d.schedule_date for d in schedule}), 12)
		self.assertEqual(sum(d.depreciation_amount for d in schedule if not d.journal_entry), 800)
		self.assertEqual(schedule[-1].accumulated_depreciation_amount, 1200)

	def test_manual_schedule_rows_are_validated(self):
		asset = create_monthly_asset(depreciation_method="Manual", submit=0)

		def edit_schedule(second_row_amount, third_row_amount):
			schedule = get_asset_depr_schedule_doc(asset.name, "Draft")
			schedule.depreciation_schedule[1].depreciation_amount = second_row_amount
			schedule.depreciation_schedule[2].depreciation_amount = third_row_amount
			schedule.save()
			return schedule

		self.assertRaises(frappe.ValidationError, edit_schedule, -100, 300)
		self.assertRaises(frappe.ValidationError, edit_schedule, 150, 100)

		schedule = edit_schedule(150, 50)
		self.assertEqual(
			[row.accumulated_depreciation_amount for row in schedule.depreciation_schedule[:3]],
			[100, 250, 300],
		)

	def test_manual_schedule_is_validated_on_submit(self):
		asset = create_monthly_asset(depreciation_method="Manual", submit=0)
		schedule = get_asset_depr_schedule_doc(asset.name, "Draft")
		schedule.depreciation_schedule[1].db_set("depreciation_amount", 500)

		asset.reload()
		self.assertRaises(frappe.ValidationError, asset.submit)

		schedule.depreciation_schedule[1].db_set("depreciation_amount", 100)
		asset.reload()
		asset.submit()

		post_depreciation_entries(getdate("2023-03-31"))
		create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=500, posting_date=getdate("2023-05-15")
		)
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Sold")

	def test_manual_rows_on_same_date_link_their_own_entries(self):
		asset = create_monthly_asset(depreciation_method="Manual", submit=0)
		schedule = get_asset_depr_schedule_doc(asset.name, "Draft")
		schedule.depreciation_schedule[1].schedule_date = "2023-01-31"
		schedule.save()
		asset.reload()
		asset.submit()

		post_depreciation_entries(getdate("2023-01-31"))
		same_date_rows = get_depr_schedule(asset.name, "Active")[:2]
		self.assertEqual(len({d.journal_entry for d in same_date_rows if d.journal_entry}), 2)

	def test_wdv_requires_rate_or_salvage_value(self):
		args = {
			"depreciation_method": "Written Down Value",
			"frequency_of_depreciation": 12,
			"total_number_of_depreciations": 5,
			"depreciation_start_date": "2023-12-31",
			"submit": 0,
		}
		self.assertRaises(frappe.ValidationError, create_monthly_asset, **args)

		asset = create_monthly_asset(**args, expected_value_after_useful_life=100)
		self.assertLess(asset.finance_books[0].rate_of_depreciation, 100)

	def test_schedule_is_read_only_with_asset_permission(self):
		asset = create_monthly_asset()

		for method in (get_depr_schedule, get_asset_depr_schedule_doc):
			self.assertRaises(frappe.PermissionError, frappe.is_whitelisted, method)

		self.assertEqual(get_asset_depreciation_schedule(asset.name, "Active").asset, asset.name)
		with self.set_user("Guest"):
			self.assertRaises(frappe.PermissionError, get_asset_depreciation_schedule, asset.name, "Active")

	def test_reschedule_counts_booked_months_by_period(self):
		asset = create_monthly_asset()
		_make_depreciation_entry(get_asset_depr_schedule_doc(asset.name, "Active").name, "2023-05-31")

		make_asset_value_adjustment(
			asset=asset.name, date="2023-06-01", current_asset_value=700, new_asset_value=630
		).submit()

		schedule = get_depr_schedule(asset.name, "Active")
		self.assertEqual([d.depreciation_amount for d in schedule if not d.journal_entry], [90] * 7)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"calculate_depr_using_total_days": 0})
	def test_daily_prorata_reschedule_counts_booked_days(self):
		asset = create_monthly_asset(
			net_purchase_amount=120000,
			available_for_use_date="2026-04-16",
			depreciation_start_date="2026-04-30",
			daily_prorata_based=1,
		)
		_make_depreciation_entry(get_asset_depr_schedule_doc(asset.name, "Active").name, "2026-06-30")
		original_schedule = [
			(d.schedule_date, d.depreciation_amount) for d in get_depr_schedule(asset.name, "Active")
		]

		adjustment = make_asset_value_adjustment(
			asset=asset.name, date="2026-07-01", current_asset_value=95013.70, new_asset_value=94913.70
		)
		adjustment.submit()
		adjustment.cancel()

		schedule = [(d.schedule_date, d.depreciation_amount) for d in get_depr_schedule(asset.name, "Active")]
		self.assertEqual(schedule, original_schedule)
		self.assertEqual(schedule[3][1], 10191.78)

	def test_reschedule_of_fully_booked_schedule_adds_no_rows(self):
		asset = create_monthly_asset(expected_value_after_useful_life=200)
		_make_depreciation_entry(get_asset_depr_schedule_doc(asset.name, "Active").name, "2023-12-31")

		adjust_asset_value(asset.name, "2024-01-01", 200, 260)

		schedule = get_depr_schedule(asset.name, "Active")
		self.assertEqual(len(schedule), 12)
		self.assertEqual(len({d.schedule_date for d in schedule}), 12)
		self.assertTrue(all(d.journal_entry for d in schedule))

	def test_reschedule_counts_partial_rows_booked_after_a_cancelled_entry(self):
		asset = create_monthly_asset(available_for_use_date="2023-01-16")
		_make_depreciation_entry(get_asset_depr_schedule_doc(asset.name, "Active").name, "2024-01-31")
		cancel_depreciation_entry(asset.name, "2023-01-31")
		asset.reload()
		reschedule_depreciation(asset, "Rescheduled")

		schedule = get_depr_schedule(asset.name, "Active")
		pending = [d.depreciation_amount for d in schedule if not d.journal_entry]
		self.assertEqual(flt(sum(pending), 2), flt(asset.value_after_depreciation, 2))

	def test_reschedule_counts_short_month_rows_booked_after_a_cancelled_entry(self):
		asset = create_monthly_asset(
			available_for_use_date="2022-12-31", depreciation_start_date="2023-01-30"
		)
		_make_depreciation_entry(get_asset_depr_schedule_doc(asset.name, "Active").name, "2023-02-28")
		cancel_depreciation_entry(asset.name, "2023-01-30")

		asset.reload()
		reschedule_depreciation(asset, "Rescheduled")

		schedule = get_depr_schedule(asset.name, "Active")
		self.assertEqual(schedule[2].depreciation_amount, flt(1100 / 11, 2))

	def test_manual_asset_split_with_rounded_rows(self):
		asset = create_monthly_asset(depreciation_method="Manual", asset_quantity=3)

		new_asset = split_asset(asset.name, 1)

		schedule = get_depr_schedule(new_asset.name, "Active")
		self.assertEqual(schedule[0].depreciation_amount, 33.33)

	def test_active_schedule_is_cancelled_only_with_asset(self):
		asset = create_monthly_asset()
		schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		self.assertRaises(frappe.ValidationError, schedule.cancel)

		asset.reload()
		asset.cancel()
		self.assertEqual(frappe.db.get_value(schedule.doctype, schedule.name, "status"), "Cancelled")

	def test_asset_value_follows_default_finance_book(self):
		asset = create_asset(
			item_code="Macbook Pro", net_purchase_amount=1200, purchase_amount=1200, do_not_save=1
		)
		asset.available_for_use_date = "2023-01-01"
		asset.calculate_depreciation = 1
		for finance_book, number_of_depreciations in (
			("Test Finance Book 1", 12),
			("Test Finance Book 2", 6),
		):
			asset.append(
				"finance_books",
				{
					"finance_book": finance_book,
					"depreciation_method": "Straight Line",
					"frequency_of_depreciation": 1,
					"total_number_of_depreciations": number_of_depreciations,
					"depreciation_start_date": "2023-01-31",
				},
			)
		asset.submit()

		for finance_book in ("Test Finance Book 1", "Test Finance Book 2"):
			schedule_name = get_asset_depr_schedule_doc(asset.name, "Active", finance_book).name
			schedule = _make_depreciation_entry(schedule_name, "2023-06-30")
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "value_after_depreciation"), 600)

		frappe.get_doc("Journal Entry", schedule.depreciation_schedule[-1].journal_entry).cancel()
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "value_after_depreciation"), 600)

	def test_reschedule_keeps_entered_wdv_rate(self):
		asset = create_yearly_wdv_asset(rate_of_depreciation=40)
		finance_book = asset.finance_books[0]
		self.assertTrue(finance_book.is_rate_of_depreciation_entered)

		adjust_asset_value(asset.name, "2023-03-31", 120000, 110000)
		self.assertEqual(get_depr_schedule(asset.name, "Active")[0].depreciation_amount, 44000)

		# Finance books saved before the flag existed are judged by their first schedule
		finance_book.db_set("is_rate_of_depreciation_entered", 0)
		adjust_asset_value(asset.name, "2023-06-30", 110000, 100000)
		self.assertEqual(get_depr_schedule(asset.name, "Active")[0].depreciation_amount, 40000)
		self.assertEqual(
			frappe.db.get_value(finance_book.doctype, finance_book.name, "rate_of_depreciation"), 40
		)

	def test_reschedule_recomputes_derived_wdv_rate(self):
		asset = create_yearly_wdv_asset()
		finance_book = asset.finance_books[0]
		# A salvage value without a percentage stays fixed on adjustment
		finance_book.db_set("salvage_value_percentage", 0)
		self.assertFalse(finance_book.is_rate_of_depreciation_entered)

		rates = []
		for date, current_value, new_value in (
			("2023-03-31", 120000, 110000),
			("2023-06-30", 110000, 100000),
		):
			adjust_asset_value(asset.name, date, current_value, new_value)
			rate = frappe.db.get_value(finance_book.doctype, finance_book.name, "rate_of_depreciation")
			rates.append(flt(rate, 2))

		self.assertEqual(rates, [38.1, 36.9])

	def test_reschedule_recomputes_derived_wdv_rate_after_salvage_adjustment(self):
		asset = create_yearly_wdv_asset(expected_value_after_useful_life=12000, salvage_value_percentage=10)
		finance_book = asset.finance_books[0]
		initial_rate = finance_book.rate_of_depreciation
		_make_depreciation_entry(get_asset_depr_schedule_doc(asset.name, "Active").name, "2023-12-31")
		current_value = frappe.db.get_value("Asset", asset.name, "value_after_depreciation")

		adjust_asset_value(asset.name, "2024-01-15", current_value, 70000)

		rate = frappe.db.get_value(finance_book.doctype, finance_book.name, "rate_of_depreciation")
		self.assertNotEqual(flt(rate, 2), flt(initial_rate, 2))

	def test_wdv_reschedule_mid_year_keeps_fiscal_year_opening_value(self):
		asset = create_monthly_asset(
			net_purchase_amount=120000,
			depreciation_method="Written Down Value",
			rate_of_depreciation=40,
			depreciation_start_date="2023-03-31",
			frequency_of_depreciation=3,
			total_number_of_depreciations=20,
		)
		_make_depreciation_entry(get_asset_depr_schedule_doc(asset.name, "Active").name, "2023-03-31")

		def get_rows_of_2023():
			return [
				d.depreciation_amount
				for d in get_depr_schedule(asset.name, "Active")
				if getdate(d.schedule_date).year == 2023
			]

		self.assertEqual(get_rows_of_2023(), [12000, 12000, 12000, 12000])

		adjustment = make_asset_value_adjustment(
			asset=asset.name, date="2023-04-01", current_asset_value=108000, new_asset_value=107000
		)
		adjustment.submit()
		self.assertEqual(get_rows_of_2023(), [12000, 11900, 11900, 11900])

		adjustment.cancel()
		self.assertEqual(get_rows_of_2023(), [12000, 12000, 12000, 12000])

	def test_wdv_reschedule_mid_year_derives_rate_from_fiscal_year_opening_value(self):
		asset = create_monthly_asset(
			net_purchase_amount=120000,
			depreciation_method="Written Down Value",
			expected_value_after_useful_life=20000,
			depreciation_start_date="2023-03-31",
			frequency_of_depreciation=3,
			total_number_of_depreciations=20,
		)
		finance_book = asset.finance_books[0]
		_make_depreciation_entry(get_asset_depr_schedule_doc(asset.name, "Active").name, "2023-03-31")
		rows_before = [d.depreciation_amount for d in get_depr_schedule(asset.name, "Active")]

		adjustment = make_asset_value_adjustment(
			asset=asset.name,
			date="2023-04-01",
			current_asset_value=flt(120000 - rows_before[0], 2),
			new_asset_value=flt(119000 - rows_before[0], 2),
		)
		adjustment.submit()
		adjustment.cancel()

		rate = frappe.db.get_value(finance_book.doctype, finance_book.name, "rate_of_depreciation")
		self.assertEqual(rate, finance_book.rate_of_depreciation)
		self.assertEqual(
			[d.depreciation_amount for d in get_depr_schedule(asset.name, "Active")], rows_before
		)


def create_monthly_asset(**args):
	defaults = {
		"item_code": "Macbook Pro",
		"net_purchase_amount": 1200,
		"calculate_depreciation": 1,
		"depreciation_method": "Straight Line",
		"available_for_use_date": "2023-01-01",
		"depreciation_start_date": "2023-01-31",
		"frequency_of_depreciation": 1,
		"total_number_of_depreciations": 12,
		"submit": 1,
	}
	return create_asset(**{**defaults, **args})


def cancel_depreciation_entry(asset_name: str, schedule_date: str):
	schedule = get_asset_depr_schedule_doc(asset_name, "Active")
	row = next(d for d in schedule.depreciation_schedule if cstr(d.schedule_date) == schedule_date)
	frappe.get_doc("Journal Entry", row.journal_entry).cancel()


def get_depreciation_entry_count(asset_name: str) -> int:
	return frappe.db.count(
		"Journal Entry Account",
		{"reference_type": "Asset", "reference_name": asset_name, "docstatus": 1, "debit": [">", 0]},
	)


def create_yearly_wdv_asset(**args):
	defaults = {
		"net_purchase_amount": 120000,
		"depreciation_method": "Written Down Value",
		"expected_value_after_useful_life": 10000,
		"depreciation_start_date": "2023-12-31",
		"frequency_of_depreciation": 12,
		"total_number_of_depreciations": 5,
	}
	return create_monthly_asset(**{**defaults, **args})


def adjust_asset_value(asset_name: str, date: str, current_value: float, new_value: float):
	make_asset_value_adjustment(
		asset=asset_name, date=date, current_asset_value=current_value, new_asset_value=new_value
	).submit()
