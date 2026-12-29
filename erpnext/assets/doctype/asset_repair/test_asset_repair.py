# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import unittest

import frappe
from frappe import qb
from frappe.query_builder.functions import Sum
from frappe.utils import (
	add_days,
	add_months,
	flt,
	get_first_day,
	get_last_day,
	getdate,
	now_datetime,
	nowdate,
	nowtime,
	today,
)

from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.assets.doctype.asset.asset import (
	get_asset_account,
	get_asset_value_after_depreciation,
	make_sales_invoice,
)
from erpnext.assets.doctype.asset.depreciation import restore_asset, scrap_asset
from erpnext.assets.doctype.asset.test_asset import (
	create_asset,
	create_asset_data,
	set_depreciation_settings_in_company,
)
from erpnext.assets.doctype.asset_depreciation_schedule.asset_depreciation_schedule import (
	get_asset_depr_schedule_doc,
	get_depr_schedule,
)
from erpnext.assets.doctype.asset_repair.asset_repair import get_repair_cost_for_purchase_invoice
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_serial_nos_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.tests.permission_test_utils import as_user, make_fenced_user


class TestAssetRepair(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		set_depreciation_settings_in_company()
		create_asset_data()
		create_item("_Test Stock Item")
		frappe.db.sql("delete from `tabTax Rule`")

	@classmethod
	def tearDownClass(cls):
		frappe.db.rollback()

	def test_asset_status(self):
		date = nowdate()
		purchase_date = add_months(get_first_day(date), -2)

		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date=purchase_date,
			purchase_date=purchase_date,
			expected_value_after_useful_life=10000,
			total_number_of_depreciations=10,
			frequency_of_depreciation=1,
			submit=1,
		)

		si = make_sales_invoice(asset=asset.name, item_code="Macbook Pro", company="_Test Company")
		si.customer = "_Test Customer"
		si.due_date = date
		si.get("items")[0].rate = 25000
		si.insert()
		si.submit()

		asset.reload()
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Sold")
		asset_repair = frappe.new_doc("Asset Repair")
		asset_repair.update({"company": "_Test Company", "asset": asset.name, "asset_name": asset.asset_name})
		self.assertRaises(frappe.ValidationError, asset_repair.save)

	def test_draft_asset_cannot_be_repaired(self):
		asset = create_asset()

		asset_repair = frappe.new_doc("Asset Repair")
		asset_repair.update({"company": asset.company, "asset": asset.name, "failure_date": nowdate()})
		self.assertRaisesRegex(frappe.ValidationError, "must be submitted", asset_repair.save)

	def test_capitalized_asset_cannot_be_repaired(self):
		asset = create_asset(submit=1)
		# Set as on consumption by an Asset Capitalization; a repair would reset it via set_status()
		asset.db_set("status", "Capitalized")

		asset_repair = frappe.new_doc("Asset Repair")
		asset_repair.update({"company": asset.company, "asset": asset.name, "failure_date": nowdate()})
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be repaired"):
			asset_repair.save()
		self.assertEqual(asset.db_get("status"), "Capitalized")

	def test_update_status(self):
		asset = create_asset(submit=1)
		initial_status = asset.status
		asset_repair = create_asset_repair(asset=asset)

		if asset_repair.repair_status == "Pending":
			asset.reload()
			self.assertEqual(asset.status, "Out of Order")

		asset_repair.repair_status = "Completed"
		asset_repair.save()
		asset_status = frappe.db.get_value("Asset", asset_repair.asset, "status")
		self.assertEqual(asset_status, initial_status)

	def test_stock_item_total_value(self):
		asset_repair = create_asset_repair(stock_consumption=1)

		for item in asset_repair.stock_items:
			total_value = flt(item.valuation_rate) * flt(item.consumed_quantity)
			self.assertEqual(item.total_value, total_value)

	def test_total_repair_cost(self):
		asset_repair = create_asset_repair(stock_consumption=1)

		total_repair_cost = asset_repair.repair_cost
		self.assertEqual(total_repair_cost, asset_repair.repair_cost)
		for item in asset_repair.stock_items:
			total_repair_cost += item.total_value

		self.assertEqual(total_repair_cost, asset_repair.total_repair_cost)

	def test_repair_status_after_submit(self):
		asset_repair = create_asset_repair(submit=1)
		self.assertNotEqual(asset_repair.repair_status, "Pending")

	def test_downtime_stays_in_sync_with_dates(self):
		asset = create_asset(submit=1)
		asset_repair = create_asset_repair(asset=asset)

		asset_repair.failure_date = "2026-07-31 09:00:00"
		asset_repair.completion_date = "2026-07-31 11:00:00"
		asset_repair.repair_status = "Completed"
		asset_repair.save()
		self.assertEqual(asset_repair.downtime, "2.0 Hrs")

		# editing a date must refresh downtime, not leave a stale value
		asset_repair.completion_date = "2026-07-31 14:30:00"
		asset_repair.save()
		self.assertEqual(asset_repair.downtime, "5.5 Hrs")

	def test_stock_items(self):
		asset_repair = create_asset_repair(stock_consumption=1)
		self.assertTrue(asset_repair.stock_consumption)
		self.assertTrue(asset_repair.stock_items)

	def test_warehouse(self):
		asset_repair = create_asset_repair(stock_consumption=1)
		self.assertTrue(asset_repair.stock_consumption)
		self.assertTrue(asset_repair.stock_items[0].warehouse)

	def test_decrease_stock_quantity(self):
		asset_repair = create_asset_repair(stock_consumption=1, submit=1)
		stock_entry = frappe.get_last_doc("Stock Entry")

		self.assertEqual(stock_entry.stock_entry_type, "Material Issue")
		self.assertEqual(stock_entry.items[0].s_warehouse, asset_repair.stock_items[0].warehouse)
		self.assertEqual(stock_entry.items[0].item_code, asset_repair.stock_items[0].item_code)
		self.assertEqual(stock_entry.items[0].qty, asset_repair.stock_items[0].consumed_quantity)

	def test_serialized_item_consumption(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		stock_entry = make_serialized_item()
		bundle_id = stock_entry.get("items")[0].serial_and_batch_bundle
		serial_nos = get_serial_nos_from_bundle(bundle_id)
		serial_no = serial_nos[0]

		# should not raise any error
		consumed_repair = create_asset_repair(
			stock_consumption=1,
			item_code=stock_entry.get("items")[0].item_code,
			warehouse="_Test Warehouse - _TC",
			serial_no=[serial_no],
			submit=1,
		)

		# should raise error
		asset_repair = create_asset_repair(
			stock_consumption=1,
			warehouse="_Test Warehouse - _TC",
			item_code=stock_entry.get("items")[0].item_code,
		)

		asset_repair.repair_status = "Completed"
		self.assertRaises(frappe.ValidationError, asset_repair.submit)

		# cancelling the repair cancels its stock entry and the consumed bundle
		consumed_bundle = consumed_repair.stock_items[0].serial_and_batch_bundle
		consumed_repair.cancel()
		repair_stock_entry = frappe.db.get_value(
			"Stock Entry", {"asset_repair": consumed_repair.name}, "docstatus"
		)
		self.assertEqual(repair_stock_entry, 2)
		self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", consumed_bundle, "docstatus"), 2)

	def test_no_increase_in_asset_value_when_not_capitalized(self):
		asset = create_asset(calculate_depreciation=1, submit=1)
		initial_asset_value = get_asset_value_after_depreciation(asset.name)
		create_asset_repair(asset=asset, stock_consumption=1, submit=1)
		asset.reload()

		increase_in_asset_value = get_asset_value_after_depreciation(asset.name) - initial_asset_value
		self.assertEqual(increase_in_asset_value, 0)

	def test_increase_in_asset_value_due_to_repair_cost_capitalisation(self):
		asset = create_asset(
			calculate_depreciation=1,
			opening_accumulated_depreciation=20,
			opening_number_of_booked_depreciations=1,
			depreciation_start_date="2021-12-31",
			submit=1,
		)
		initial_asset_value = get_asset_value_after_depreciation(asset.name)
		asset_repair = create_asset_repair(asset=asset, capitalize_repair_cost=1, submit=1)
		asset.reload()

		increase_in_asset_value = get_asset_value_after_depreciation(asset.name) - initial_asset_value
		self.assertEqual(asset_repair.repair_cost, increase_in_asset_value)
		# repair lifts the value above the purchase amount, but the asset is still partly depreciated
		self.assertEqual(asset.status, "Partially Depreciated")

	def test_purchase_invoice(self):
		asset_repair = create_asset_repair(capitalize_repair_cost=1, submit=1)
		self.assertTrue(asset_repair.purchase_invoice)

	def test_gl_entries_with_perpetual_inventory(self):
		set_depreciation_settings_in_company(company="_Test Company with perpetual inventory")

		asset_category = frappe.get_doc("Asset Category", "Computers")
		asset_category.append(
			"accounts",
			{
				"company_name": "_Test Company with perpetual inventory",
				"fixed_asset_account": "_Test Fixed Asset - TCP1",
				"accumulated_depreciation_account": "_Test Accumulated Depreciations - TCP1",
				"depreciation_expense_account": "_Test Depreciations - TCP1",
			},
		)
		asset_category.save()

		asset_repair = create_asset_repair(
			capitalize_repair_cost=1,
			stock_consumption=1,
			warehouse="Stores - TCP1",
			company="_Test Company with perpetual inventory",
			submit=1,
		)

		gl_entries = frappe.db.sql(
			"""
			select
				account,
				sum(debit) as debit,
				sum(credit) as credit
			from `tabGL Entry`
			where
				voucher_type='Asset Repair'
				and voucher_no=%s
			group by
				account
		""",
			asset_repair.name,
			as_dict=1,
		)

		self.assertTrue(gl_entries)

		fixed_asset_account = get_asset_account(
			"fixed_asset_account", asset=asset_repair.asset, company=asset_repair.company
		)
		pi_expense_account = (
			frappe.get_doc("Purchase Invoice", asset_repair.purchase_invoice).items[0].expense_account
		)
		stock_entry_expense_account = (
			frappe.get_doc("Stock Entry", {"asset_repair": asset_repair.name}).get("items")[0].expense_account
		)

		expected_values = {
			fixed_asset_account: [asset_repair.total_repair_cost, 0],
			pi_expense_account: [0, asset_repair.repair_cost],
			stock_entry_expense_account: [0, 100],
		}

		for d in gl_entries:
			self.assertEqual(expected_values[d.account][0], d.debit)
			self.assertEqual(expected_values[d.account][1], d.credit)

	def test_gl_entries_with_periodical_inventory(self):
		frappe.db.set_value("Company", "_Test Company", "default_expense_account", "Cost of Goods Sold - _TC")
		asset_repair = create_asset_repair(
			capitalize_repair_cost=1,
			stock_consumption=1,
			submit=1,
		)

		gl_entries = frappe.db.sql(
			"""
			select
				account,
				sum(debit) as debit,
				sum(credit) as credit
			from `tabGL Entry`
			where
				voucher_type='Asset Repair'
				and voucher_no=%s
			group by
				account
		""",
			asset_repair.name,
			as_dict=1,
		)

		self.assertTrue(gl_entries)

		fixed_asset_account = get_asset_account(
			"fixed_asset_account", asset=asset_repair.asset, company=asset_repair.company
		)
		default_expense_account = frappe.get_cached_value(
			"Company", asset_repair.company, "default_expense_account"
		)

		expected_values = {fixed_asset_account: [1100, 0], default_expense_account: [0, 1100]}

		for d in gl_entries:
			self.assertEqual(expected_values[d.account][0], d.debit)
			self.assertEqual(expected_values[d.account][1], d.credit)

	def test_increase_in_asset_life(self):
		asset = create_asset(calculate_depreciation=1, submit=1)

		first_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Active")

		initial_num_of_depreciations = num_of_depreciations(asset)
		create_asset_repair(asset=asset, capitalize_repair_cost=1, submit=1)

		asset.reload()
		first_asset_depr_schedule.load_from_db()

		second_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		self.assertEqual(second_asset_depr_schedule.status, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Cancelled")

		self.assertEqual((initial_num_of_depreciations + 1), num_of_depreciations(asset))
		self.assertEqual(
			second_asset_depr_schedule.get("depreciation_schedule")[-1].accumulated_depreciation_amount,
			asset.finance_books[0].value_after_depreciation,
		)

	def test_restore_keeps_increase_in_asset_life(self):
		asset = create_monthly_asset_for_restore()
		create_asset_repair(asset=asset, capitalize_repair_cost=1, submit=1)
		asset.reload()
		self.assertEqual(num_of_depreciations(asset), 18)

		for _ in range(2):
			scrap_asset(asset.name)
			restore_asset(asset.name)
			asset.reload()

			self.assertEqual(num_of_depreciations(asset), 18)
			self.assert_total_depreciation(asset, 7000)

	def test_restore_ignores_cancelled_asset_repair(self):
		asset = create_monthly_asset_for_restore()
		asset_repair = create_asset_repair(asset=asset, capitalize_repair_cost=1, submit=1)
		asset_repair.cancel()

		scrap_asset(asset.name)
		restore_asset(asset.name)
		asset.reload()

		self.assertEqual(num_of_depreciations(asset), 6)
		self.assert_total_depreciation(asset, 6000)

	def test_restore_keeps_last_schedule_date_when_repair_adds_a_period(self):
		available_for_use_date = get_last_day(add_months(nowdate(), -2))
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date=available_for_use_date,
			purchase_date=available_for_use_date,
			depreciation_start_date=get_last_day(add_months(available_for_use_date, 9)),
			frequency_of_depreciation=12,
			total_number_of_depreciations=5,
			gross_purchase_amount=6000,
			purchase_amount=6000,
			submit=1,
		)
		# 10 months push the last schedule date into a new year, so the repair adds one depreciation
		create_asset_repair(asset=asset, capitalize_repair_cost=1, increase_in_asset_life=10, submit=1)
		asset.reload()
		self.assertEqual(num_of_depreciations(asset), 6)
		last_schedule_date = get_depr_schedule(asset.name, "Active")[-1].schedule_date

		scrap_asset(asset.name)
		restore_asset(asset.name)
		asset.reload()

		self.assertEqual(num_of_depreciations(asset), 6)
		self.assertEqual(get_depr_schedule(asset.name, "Active")[-1].schedule_date, last_schedule_date)

	def test_restore_keeps_leap_day_last_schedule_date(self):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2019-01-31",
			purchase_date="2019-01-31",
			depreciation_start_date="2019-01-31",
			frequency_of_depreciation=12,
			total_number_of_depreciations=5,
			gross_purchase_amount=6000,
			purchase_amount=6000,
			submit=1,
		)
		create_asset_repair(
			asset=asset,
			capitalize_repair_cost=1,
			increase_in_asset_life=1,
			failure_date="2019-06-10",
			submit=1,
		)
		self.assertEqual(get_depr_schedule(asset.name, "Active")[-1].schedule_date, getdate("2024-02-29"))

		scrap_asset(asset.name, "2019-07-15")
		restore_asset(asset.name)

		self.assertEqual(get_depr_schedule(asset.name, "Active")[-1].schedule_date, getdate("2024-02-29"))

	def assert_total_depreciation(self, asset, expected):
		depr_schedule = get_depr_schedule(asset.name, "Active")
		self.assertEqual(flt(sum(d.depreciation_amount for d in depr_schedule), 2), expected)

	def test_asset_repiar_link_in_stock_entry(self):
		asset = create_asset(calculate_depreciation=1, submit=1)
		asset_repair = create_asset_repair(asset=asset, stock_consumption=1, submit=1)
		stock_entry = frappe.get_last_doc("Stock Entry")
		self.assertEqual(stock_entry.asset_repair, asset_repair.name)

	def test_gl_entries_with_capitalized_asset_repair(self):
		asset = create_asset(is_existing_asset=1, calculate_depreciation=1, submit=1)
		asset_repair = create_asset_repair(
			asset=asset, capitalize_repair_cost=1, item="_Test Non Stock Item", submit=1
		)
		asset.reload()

		GLEntry = qb.DocType("GL Entry")
		res = (
			qb.from_(GLEntry)
			.select(Sum(GLEntry.debit_in_account_currency).as_("total_debit"))
			.where(
				(GLEntry.voucher_type == "Asset Repair")
				& (GLEntry.voucher_no == asset_repair.name)
				& (GLEntry.against_voucher_type == "Asset")
				& (GLEntry.against_voucher == asset.name)
				& (GLEntry.company == asset.company)
				& (GLEntry.is_cancelled == 0)
			)
		).run(as_dict=True)
		booked_value = res[0].total_debit if res else 0

		self.assertEqual(asset.additional_asset_cost, asset_repair.repair_cost)
		self.assertEqual(booked_value, asset_repair.repair_cost)

	def test_repair_cost_fetches_only_service_item_amount(self):
		"""Test that repair cost only includes service (non-stock) item amounts from purchase invoice."""

		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"

		service_item = create_item(
			"_Test Service Item for Repair",
			is_stock_item=0,
			warehouse=warehouse,
			company=company,
		)

		stock_item = create_item(
			"_Test Stock Item for Repair",
			is_stock_item=1,
			warehouse=warehouse,
			company=company,
		)

		service_expense_account = "Miscellaneous Expenses - TCP1"
		cost_center = frappe.db.get_value("Company", company, "cost_center")

		pi = make_purchase_invoice(
			item_code=service_item.name,
			qty=1,
			rate=500,
			expense_account=service_expense_account,
			cost_center=cost_center,
			warehouse=warehouse,
			update_stock=0,
			do_not_submit=1,
			company=company,
		)

		pi.update_stock = 1
		pi.append(
			"items",
			{
				"item_code": stock_item.name,
				"qty": 2,
				"rate": 300,
				"warehouse": warehouse,
				"cost_center": cost_center,
			},
		)
		pi.save()
		pi.submit()

		repair_cost = get_repair_cost_for_purchase_invoice(pi.name)

		self.assertEqual(repair_cost, 500)

	def test_capitalized_stock_items_are_valued_at_the_stock_ledger_rate(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		asset = create_asset(calculate_depreciation=1, submit=1)
		spare_part = create_item("_Test Asset Repair Spare Part").name
		asset_repair = create_asset_repair(
			asset=asset, stock_consumption=1, item_code=spare_part, rate=500, qty=2
		)
		make_stock_entry(
			item_code=spare_part, target=asset_repair.stock_items[0].warehouse, qty=2, basic_rate=100
		)

		asset_repair.update(
			{
				"repair_status": "Completed",
				"completion_date": now_datetime(),
				"capitalize_repair_cost": 1,
				"cost_center": "Main - _TC",
			}
		)
		asset_repair.submit()
		asset.reload()

		self.assertEqual(asset_repair.stock_items[0].total_value, 200)
		self.assertEqual(asset_repair.total_repair_cost, 200)
		self.assertEqual(asset.additional_asset_cost, 200)

	def test_stock_entry_is_cancelled_only_with_its_repair(self):
		asset_repair = create_asset_repair(stock_consumption=1, submit=1)
		stock_entry = frappe.get_doc("Stock Entry", {"asset_repair": asset_repair.name})

		self.assertRaises(frappe.ValidationError, stock_entry.cancel)

		asset_repair.cancel()
		self.assertEqual(stock_entry.db_get("docstatus"), 2)

	def test_stock_entry_is_posted_on_the_completion_date(self):
		asset_repair = create_asset_repair(stock_consumption=1, failure_date=add_days(nowdate(), -5))
		frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": asset_repair.company,
				"set_posting_time": 1,
				"posting_date": add_days(nowdate(), -5),
				"items": [
					{
						"t_warehouse": asset_repair.stock_items[0].warehouse,
						"item_code": asset_repair.stock_items[0].item_code,
						"qty": 1,
						"basic_rate": 100,
					}
				],
			}
		).submit()

		asset_repair.repair_status = "Completed"
		asset_repair.completion_date = add_days(nowdate(), -3)
		asset_repair.submit()

		posting_date = frappe.db.get_value("Stock Entry", {"asset_repair": asset_repair.name}, "posting_date")
		self.assertEqual(str(posting_date), add_days(nowdate(), -3))

	def test_asset_stays_out_of_order_while_a_repair_is_pending(self):
		asset = create_asset(submit=1)
		create_asset_repair(asset=asset)
		completed_repair = create_asset_repair(asset=asset)
		completed_repair.update({"repair_status": "Completed", "completion_date": nowdate()})
		completed_repair.save()
		self.assertEqual(asset.db_get("status"), "Out of Order")

		asset.reload()
		asset.set_status()
		self.assertEqual(asset.db_get("status"), "Out of Order")

	def test_capitalized_repair_raises_value_of_asset_without_depreciation(self):
		asset = create_asset(submit=1)
		asset_repair = create_asset_repair(
			asset=asset, capitalize_repair_cost=1, item="_Test Non Stock Item", submit=1
		)
		self.assertEqual(asset.db_get("value_after_depreciation"), 100000 + asset_repair.repair_cost)
		self.assertTrue(asset_repair.db_get("asset_value_updated"))

		asset_repair.cancel()
		self.assertEqual(asset.db_get("value_after_depreciation"), 100000)

	def test_cancelling_old_repair_does_not_lower_value_of_asset_without_depreciation(self):
		asset = create_asset(submit=1)
		asset_repair = create_asset_repair(
			asset=asset, capitalize_repair_cost=1, item="_Test Non Stock Item", submit=1
		)
		# simulate a repair submitted before its cost was added to the value after depreciation
		asset_repair.db_set("asset_value_updated", 0)
		asset.db_set("value_after_depreciation", 100000)

		asset_repair.cancel()
		self.assertEqual(asset.db_get("value_after_depreciation"), 100000)

	def test_repair_roles_capitalize_spares(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		purchase_invoice = make_purchase_invoice(
			item="_Test Non Stock Item", expense_account="Administrative Expenses - _TC", rate=100
		).name
		make_stock_entry(item_code="_Test Stock Item", target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		repairs = {}
		for role in ("Manufacturing Manager", "Quality Manager", "Accounts User"):
			with self.subTest(role=role):
				asset = create_asset(calculate_depreciation=1, submit=1)
				user = make_fenced_user(f"repair-{frappe.scrub(role)}@example.com", [role])
				with as_user(user):
					asset_repair = make_capitalized_repair(asset, purchase_invoice)
					asset_repair.submit()

				self.assertEqual(asset.db_get("additional_asset_cost"), asset_repair.total_repair_cost)
				self.assertTrue(
					frappe.db.exists("Stock Entry", {"asset_repair": asset_repair.name, "docstatus": 1})
				)
				repairs[role] = (user, asset_repair)

		for role in ("Manufacturing Manager", "Quality Manager"):
			user, asset_repair = repairs[role]
			with self.subTest(role=role), as_user(user):
				asset_repair.cancel()
			self.assertEqual(frappe.db.get_value("Asset", asset_repair.asset, "additional_asset_cost"), 0)

		asset = create_asset(calculate_depreciation=1, submit=1)
		with as_user(make_fenced_user("repair-manufacturing-user@example.com", ["Manufacturing User"])):
			asset_repair = make_capitalized_repair(asset, purchase_invoice)
			self.assertRaises(frappe.PermissionError, asset_repair.submit)

		with as_user(make_fenced_user("repair-sales-user@example.com", ["Sales User"])):
			self.assertRaises(frappe.PermissionError, get_repair_cost_for_purchase_invoice, purchase_invoice)


def create_monthly_asset_for_restore():
	return create_asset(
		calculate_depreciation=1,
		available_for_use_date=get_last_day(add_months(nowdate(), -2)),
		purchase_date=get_last_day(add_months(nowdate(), -2)),
		depreciation_start_date=get_last_day(add_months(nowdate(), -1)),
		frequency_of_depreciation=1,
		total_number_of_depreciations=6,
		gross_purchase_amount=6000,
		purchase_amount=6000,
		submit=1,
	)


def num_of_depreciations(asset):
	return asset.finance_books[0].total_number_of_depreciations


def create_asset_repair(**args):
	from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
	from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

	args = frappe._dict(args)

	if args.asset:
		asset = args.asset
	else:
		asset = create_asset(is_existing_asset=1, submit=1, company=args.company)
	asset_repair = frappe.new_doc("Asset Repair")
	asset_repair.update(
		{
			"asset": asset.name,
			"asset_name": asset.asset_name,
			"failure_date": args.failure_date or nowdate(),
			"description": "Test Description",
			"repair_cost": 0,
			"company": asset.company,
		}
	)

	if args.stock_consumption:
		asset_repair.stock_consumption = 1
		warehouse = args.warehouse or create_warehouse("Test Warehouse", company=asset.company)

		bundle = None
		if args.serial_no:
			bundle = make_serial_batch_bundle(
				frappe._dict(
					{
						"item_code": args.item_code,
						"warehouse": warehouse,
						"company": frappe.get_cached_value("Warehouse", warehouse, "company"),
						"qty": (flt(args.stock_qty) or 1) * -1,
						"voucher_type": "Asset Repair",
						"type_of_transaction": "Asset Repair",
						"serial_nos": args.serial_no,
						"posting_date": today(),
						"posting_time": nowtime(),
						"do_not_submit": 1,
					}
				)
			).name

		asset_repair.append(
			"stock_items",
			{
				"item_code": args.item_code or "_Test Stock Item",
				"warehouse": warehouse,
				"valuation_rate": args.rate if args.get("rate") is not None else 100,
				"consumed_quantity": args.qty or 1,
				"serial_and_batch_bundle": bundle,
			},
		)

	asset_repair.insert(ignore_if_duplicate=True)

	if args.submit:
		asset_repair.repair_status = "Completed"
		asset_repair.completion_date = add_days(args.failure_date, 1)
		asset_repair.cost_center = frappe.db.get_value("Company", asset.company, "cost_center")

		if args.stock_consumption:
			stock_entry = frappe.get_doc(
				{
					"doctype": "Stock Entry",
					"stock_entry_type": "Material Receipt",
					"company": asset.company,
					"posting_date": getdate(asset_repair.failure_date),
					"set_posting_time": 1,
				}
			)
			stock_entry.append(
				"items",
				{
					"t_warehouse": asset_repair.stock_items[0].warehouse,
					"item_code": asset_repair.stock_items[0].item_code,
					"qty": asset_repair.stock_items[0].consumed_quantity,
					"basic_rate": args.rate if args.get("rate") is not None else 100,
					"cost_center": asset_repair.cost_center,
				},
			)
			stock_entry.submit()

		if args.capitalize_repair_cost:
			asset_repair.capitalize_repair_cost = 1
			asset_repair.repair_cost = 1000
			if asset.calculate_depreciation:
				asset_repair.increase_in_asset_life = args.increase_in_asset_life or 12
			pi = make_purchase_invoice(
				item=args.item or "_Test Non Stock Item",
				company=asset.company,
				expense_account=frappe.db.get_value("Company", asset.company, "default_expense_account"),
				cost_center=asset_repair.cost_center,
				warehouse=args.warehouse or create_warehouse("Test Warehouse", company=asset.company),
			)
			asset_repair.purchase_invoice = pi.name

		asset_repair.submit()
	return asset_repair


def make_capitalized_repair(asset, purchase_invoice: str):
	asset_repair = frappe.new_doc("Asset Repair")
	asset_repair.update(
		{
			"asset": asset.name,
			"company": asset.company,
			"failure_date": nowdate(),
			"completion_date": now_datetime(),
			"repair_status": "Completed",
			"capitalize_repair_cost": 1,
			"cost_center": "Main - _TC",
			"description": "Test Description",
			"purchase_invoice": purchase_invoice,
			"repair_cost": 50,
			"stock_consumption": 1,
		}
	)
	asset_repair.append(
		"stock_items",
		{
			"item_code": "_Test Stock Item",
			"warehouse": "_Test Warehouse - _TC",
			"valuation_rate": 100,
			"consumed_quantity": 1,
		},
	)
	return asset_repair.insert()
