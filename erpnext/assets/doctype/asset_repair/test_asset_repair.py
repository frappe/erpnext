# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe import qb
from frappe.query_builder.functions import Sum
from frappe.utils import (
	add_days,
	add_months,
	cint,
	flt,
	get_first_day,
	getdate,
	now_datetime,
	nowdate,
	nowtime,
	today,
)

from erpnext.accounts.default_accounts import COST_OF_GOODS_SOLD, get_default_account, set_default_account
from erpnext.assets.doctype.asset.asset import (
	get_asset_account,
	get_asset_value_after_depreciation,
)
from erpnext.assets.doctype.asset.depreciation import post_depreciation_entries
from erpnext.assets.doctype.asset.mapper import (
	make_sales_invoice,
)
from erpnext.assets.doctype.asset.test_asset import (
	create_asset,
	set_depreciation_settings_in_company,
)
from erpnext.assets.doctype.asset_depreciation_schedule.asset_depreciation_schedule import (
	get_asset_depr_schedule_doc,
)
from erpnext.assets.doctype.asset_repair import asset_repair as asset_repair_module
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_serial_nos_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.tests.permission_test_utils import as_user, make_fenced_user
from erpnext.tests.utils import ERPNextTestSuite


class TestAssetRepair(ERPNextTestSuite):
	def setUp(self):
		self.load_test_records("Stock Entry")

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

		si = make_sales_invoice(
			asset=asset.name, item_code="Macbook Pro", company="_Test Company", sell_qty=asset.asset_quantity
		)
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
		asset_repair.completion_date = nowdate()
		asset_repair.save()
		asset_status = frappe.db.get_value("Asset", asset_repair.asset, "status")
		self.assertEqual(asset_status, initial_status)

	def test_repair_events_are_logged_without_capitalization(self):
		asset = create_asset(submit=1)
		asset_repair = create_asset_repair(asset=asset)
		asset_repair.repair_status = "Completed"
		asset_repair.completion_date = now_datetime()
		asset_repair.cost_center = frappe.db.get_value("Company", asset.company, "cost_center")
		asset_repair.save()
		asset_repair.submit()
		asset_repair.cancel()

		subjects = frappe.get_all(
			"Asset Activity", {"asset": asset.name}, pluck="subject", order_by="creation"
		)
		self.assertIn(f"{asset_repair.name}</a> marked as Completed", subjects[-3])
		self.assertIn("submission", subjects[-2])
		self.assertIn("cancellation", subjects[-1])

	def test_resaving_pending_repair_does_not_log_again(self):
		asset = create_asset(submit=1)
		asset_repair = create_asset_repair(asset=asset)
		asset_repair.save()

		repair_logs = frappe.get_all(
			"Asset Activity", {"asset": asset.name, "subject": ("like", f"%{asset_repair.name}%")}
		)
		self.assertEqual(len(repair_logs), 1)

	def test_repair_events_are_logged_when_completed_before_status_jobs_run(self):
		asset = create_asset(submit=1)

		with patch(f"{asset_repair_module.__name__}.update_asset_status_after_repair") as deferred_job:
			asset_repair = create_asset_repair(asset=asset)
			asset_repair.repair_status = "Completed"
			asset_repair.completion_date = now_datetime()
			asset_repair.save()

		subjects = frappe.get_all(
			"Asset Activity", {"asset": asset.name}, pluck="subject", order_by="creation"
		)
		self.assertIn("Asset out of order due to Asset Repair", subjects[-2])
		self.assertIn(f"{asset_repair.name}</a> marked as Completed", subjects[-1])

		for call in deferred_job.call_args_list:
			asset_repair_module.update_asset_status_after_repair(**call.kwargs)
		self.assertEqual(deferred_job.call_count, 2)
		self.assertNotEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")

	def test_asset_stays_out_of_order_while_another_repair_is_pending(self):
		asset = create_asset(submit=1)
		first_repair = create_asset_repair(asset=asset)
		second_repair = create_asset_repair(asset=asset)

		first_repair.repair_status = "Completed"
		first_repair.completion_date = now_datetime()
		first_repair.save()

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")

		second_repair.repair_status = "Completed"
		second_repair.completion_date = now_datetime()
		second_repair.save()

		self.assertNotEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")

	def test_status_job_restores_asset_after_both_repairs_complete(self):
		asset = create_asset(submit=1)
		repairs = [create_asset_repair(asset=asset), create_asset_repair(asset=asset)]

		with patch(f"{asset_repair_module.__name__}.update_asset_status_after_repair") as deferred_job:
			for repair in repairs:
				repair.repair_status = "Completed"
				repair.completion_date = now_datetime()
				repair.save()

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")
		for call in deferred_job.call_args_list:
			asset_repair_module.update_asset_status_after_repair(**call.kwargs)

		self.assertEqual(deferred_job.call_count, 2)
		self.assertNotEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")

	def test_status_job_keeps_asset_out_of_order_for_repair_pending_before_it_runs(self):
		asset = create_asset(submit=1)
		first_repair = create_asset_repair(asset=asset)

		with patch(f"{asset_repair_module.__name__}.update_asset_status_after_repair") as deferred_job:
			first_repair.repair_status = "Completed"
			first_repair.completion_date = now_datetime()
			first_repair.save()
			create_asset_repair(asset=asset)

		asset_repair_module.update_asset_status_after_repair(**deferred_job.call_args_list[0].kwargs)

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")

	def test_failed_save_of_pending_repair_keeps_asset_out_of_order(self):
		asset = create_asset(submit=1)
		completed_repair = create_asset_repair(asset=asset)
		pending_repair = create_asset_repair(asset=asset)

		with patch(f"{asset_repair_module.__name__}.update_asset_status_after_repair") as deferred_job:
			completed_repair.repair_status = "Completed"
			completed_repair.completion_date = now_datetime()
			completed_repair.save()

			pending_repair.repair_status = "Completed"
			pending_repair.completion_date = add_days(pending_repair.failure_date, -1)
			self.assertRaises(frappe.ValidationError, pending_repair.save)

		self.assertEqual(deferred_job.call_count, 1)
		asset_repair_module.update_asset_status_after_repair(**deferred_job.call_args.kwargs)

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")
		self.assertEqual(frappe.db.get_value("Asset Repair", pending_repair.name, "repair_status"), "Pending")

	def test_discarding_or_deleting_pending_repair_logs_closing_entry(self):
		asset = create_asset(submit=1)
		discarded_repair = create_asset_repair(asset=asset)
		deleted_repair = create_asset_repair(asset=asset)

		discarded_repair.discard()
		deleted_repair.delete()

		subjects = frappe.get_all("Asset Activity", {"asset": asset.name}, pluck="subject")
		self.assertTrue(
			[subject for subject in subjects if f"{discarded_repair.name}</a> discarded" in subject]
		)
		self.assertTrue([subject for subject in subjects if f"{deleted_repair.name}</a> deleted" in subject])
		self.assertNotEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")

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

		stock_entry = make_serialized_item(self)
		bundle_id = stock_entry.get("items")[0].serial_and_batch_bundle
		serial_nos = get_serial_nos_from_bundle(bundle_id)
		serial_no = serial_nos[0]

		# should not raise any error
		create_asset_repair(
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
		asset_repair.completion_date = nowdate()
		self.assertRaises(frappe.ValidationError, asset_repair.submit)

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
			opening_accumulated_depreciation=500,
			opening_number_of_booked_depreciations=1,
			depreciation_start_date="2021-12-31",
			submit=1,
		)
		initial_asset_value = get_asset_value_after_depreciation(asset.name)
		asset_repair = create_asset_repair(
			asset=asset,
			capitalize_repair_cost=1,
			item="_Test Non Stock Item",
			submit=1,
			increase_in_asset_value=1,
		)
		asset.reload()

		increase_in_asset_value = get_asset_value_after_depreciation(asset.name) - initial_asset_value
		self.assertEqual(asset_repair.repair_cost, increase_in_asset_value)
		self.assertEqual(asset.value_after_depreciation, asset.finance_books[0].value_after_depreciation)
		# repair lifts the value above the purchase amount, but the asset is still partly depreciated
		self.assertEqual(asset.status, "Partially Depreciated")

		asset_repair.cancel()
		asset.reload()
		self.assertEqual(asset.value_after_depreciation, asset.finance_books[0].value_after_depreciation)

	def test_purchase_invoice(self):
		asset_repair = create_asset_repair(
			capitalize_repair_cost=1, item="_Test Non Stock Item", submit=1, increase_in_asset_value=1
		)
		self.assertTrue(asset_repair.invoices)

	def test_repair_cost_exceeds_available_amount(self):
		"""Test that repair cost cannot exceed available amount from Purchase Invoice."""
		asset_repair1 = create_asset_repair(
			capitalize_repair_cost=1,
			item="_Test Non Stock Item",
			submit=1,
		)

		pi_name = asset_repair1.invoices[0].purchase_invoice
		expense_account = asset_repair1.invoices[0].expense_account

		asset_repair2 = frappe.new_doc("Asset Repair")
		asset_repair2.update(
			{
				"asset": asset_repair1.asset,
				"asset_name": asset_repair1.asset_name,
				"failure_date": nowdate(),
				"description": "Second Repair",
				"company": asset_repair1.company,
				"capitalize_repair_cost": 1,
			}
		)
		asset_repair2.append(
			"invoices",
			{
				"purchase_invoice": pi_name,
				"expense_account": expense_account,
				"repair_cost": 10,  # PI already fully used, so this should fail
			},
		)

		self.assertRaises(frappe.ValidationError, asset_repair2.save)

	def test_repair_cost_uses_exact_remaining_available_amount(self):
		"""Test that repair cost can use the exact remaining amount from Purchase Invoice with fractional values."""
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		asset = create_asset(item_code="Macbook Pro", submit=1)
		pi = make_purchase_invoice(
			company=asset.company,
			item="_Test Non Stock Item",
			expense_account="Administrative Expenses - _TC",
			cost_center="Main - _TC",
			qty=1,
			rate=1000.30,
		)

		asset_repair1 = frappe.new_doc("Asset Repair")
		asset_repair1.update(
			{
				"asset": asset.name,
				"asset_name": asset.item_name,
				"failure_date": nowdate(),
				"description": "First Repair",
				"company": asset.company,
				"capitalize_repair_cost": 1,
				"repair_status": "Completed",
				"completion_date": nowdate(),
			}
		)
		asset_repair1.append(
			"invoices",
			{
				"purchase_invoice": pi.name,
				"expense_account": "Administrative Expenses - _TC",
				"repair_cost": 250.10,
			},
		)
		asset_repair1.submit()

		asset_repair2 = frappe.new_doc("Asset Repair")
		asset_repair2.update(
			{
				"asset": asset.name,
				"asset_name": asset.item_name,
				"failure_date": nowdate(),
				"description": "Second Repair",
				"company": asset.company,
				"capitalize_repair_cost": 1,
			}
		)
		# 1000.30 - 250.10 produces 750.1999999999999 in binary float representation
		asset_repair2.append(
			"invoices",
			{
				"purchase_invoice": pi.name,
				"expense_account": "Administrative Expenses - _TC",
				"repair_cost": 750.20,
			},
		)

		asset_repair2.repair_status = "Completed"
		asset_repair2.completion_date = nowdate()
		asset_repair2.submit()
		self.assertEqual(
			asset_repair_module.get_unallocated_repair_cost(pi.name, "Administrative Expenses - _TC"), 0
		)

	def test_repair_cost_excludes_returned_amount(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		expense_account = "Administrative Expenses - _TC"
		asset = create_asset(item_code="Macbook Pro", submit=1)
		pi = make_purchase_invoice(
			company=asset.company,
			item="_Test Non Stock Item",
			expense_account=expense_account,
			cost_center="Main - _TC",
			qty=2,
			rate=1000,
		)

		debit_note = make_return_doc("Purchase Invoice", pi.name)
		debit_note.items[0].qty = -1
		debit_note.submit()
		self.assertEqual(asset_repair_module.get_unallocated_repair_cost(pi.name, expense_account), 1000)

		asset_repair = frappe.new_doc("Asset Repair")
		asset_repair.update(
			{
				"asset": asset.name,
				"failure_date": nowdate(),
				"company": asset.company,
				"capitalize_repair_cost": 1,
				"repair_status": "Completed",
				"completion_date": nowdate(),
			}
		)
		asset_repair.append(
			"invoices", {"purchase_invoice": pi.name, "expense_account": expense_account, "repair_cost": 1500}
		)
		self.assertRaises(frappe.ValidationError, asset_repair.submit)

		asset_repair.invoices[0].repair_cost = 1000
		asset_repair.submit()

		debit_note = make_return_doc("Purchase Invoice", pi.name)
		debit_note.items[0].qty = -1
		self.assertRaises(frappe.ValidationError, debit_note.submit)

		# a repair that doesn't capitalize leaves the expense in place, so it doesn't limit returns
		other_pi = make_purchase_invoice(
			item="_Test Non Stock Item", expense_account=expense_account, cost_center="Main - _TC"
		)
		asset_repair = frappe.copy_doc(asset_repair)
		asset_repair.capitalize_repair_cost = 0
		asset_repair.invoices[0].purchase_invoice = other_pi.name
		asset_repair.invoices[0].repair_cost = other_pi.items[0].amount
		asset_repair.submit()

		make_return_doc("Purchase Invoice", other_pi.name).submit()

		# with no repair on the invoice, a debit note that nets an account below 0 must still pass
		other_pi = make_purchase_invoice(
			item="_Test Non Stock Item", expense_account=expense_account, cost_center="Main - _TC"
		)
		debit_note = make_return_doc("Purchase Invoice", other_pi.name)
		debit_note.items[0].expense_account = "Miscellaneous Expenses - _TC"
		debit_note.submit()

	def test_gl_entries_with_perpetual_inventory(self):
		company = "_Test Company with perpetual inventory"
		set_depreciation_settings_in_company(company)

		asset_category = frappe.get_doc("Asset Category", "Computers")

		if not any(row.company_name == company for row in asset_category.accounts):
			asset_category.append(
				"accounts",
				{
					"company_name": company,
					"fixed_asset_account": "_Test Fixed Asset - TCP1",
					"accumulated_depreciation_account": "_Test Accumulated Depreciations - TCP1",
					"depreciation_expense_account": "_Test Depreciations - TCP1",
					"capital_work_in_progress_account": "CWIP Account - TCP1",
				},
			)
			asset_category.save()

		asset_repair = create_asset_repair(
			capitalize_repair_cost=1,
			stock_consumption=1,
			warehouse="Stores - TCP1",
			company=company,
			pi_expense_account1="Administrative Expenses - TCP1",
			pi_expense_account2="Legal Expenses - TCP1",
			item="_Test Non Stock Item",
			increase_in_asset_life=12,
			submit=1,
		)

		gle = frappe.qb.DocType("GL Entry")
		gl_entries = (
			frappe.qb.from_(gle)
			.select(gle.account, Sum(gle.debit).as_("debit"), Sum(gle.credit).as_("credit"))
			.where((gle.voucher_type == "Asset Repair") & (gle.voucher_no == asset_repair.name))
			.groupby(gle.account)
		).run(as_dict=True)

		self.assertTrue(gl_entries)

		fixed_asset_account = get_asset_account(
			"fixed_asset_account", asset=asset_repair.asset, company=asset_repair.company
		)
		pi_expense_accounts = [pi.expense_account for pi in asset_repair.invoices]
		pi_repair_costs = [pi.repair_cost for pi in asset_repair.invoices]
		stock_entry_expense_account = (
			frappe.get_doc("Stock Entry", {"asset_repair": asset_repair.name}).get("items")[0].expense_account
		)

		expected_values = {
			fixed_asset_account: [asset_repair.total_repair_cost, 0],
			pi_expense_accounts[0]: [0, pi_repair_costs[0]],
			pi_expense_accounts[1]: [0, pi_repair_costs[1]],
			stock_entry_expense_account: [0, 100],
		}

		for d in gl_entries:
			self.assertEqual(expected_values[d.account][0], d.debit)
			self.assertEqual(expected_values[d.account][1], d.credit)

	def test_gl_entries_with_periodical_inventory(self):
		set_default_account("_Test Company", COST_OF_GOODS_SOLD, "Cost of Goods Sold - _TC")
		asset_repair = create_asset_repair(
			capitalize_repair_cost=1,
			stock_consumption=1,
			increase_in_asset_life=12,
			item="_Test Non Stock Item",
			submit=1,
		)

		gle = frappe.qb.DocType("GL Entry")
		gl_entries = (
			frappe.qb.from_(gle)
			.select(gle.account, Sum(gle.debit).as_("debit"), Sum(gle.credit).as_("credit"))
			.where((gle.voucher_type == "Asset Repair") & (gle.voucher_no == asset_repair.name))
			.groupby(gle.account)
		).run(as_dict=True)

		self.assertTrue(gl_entries)

		fixed_asset_account = get_asset_account(
			"fixed_asset_account", asset=asset_repair.asset, company=asset_repair.company
		)
		default_expense_account = get_default_account(asset_repair.company, COST_OF_GOODS_SOLD)
		pi_expense_accounts = [pi.expense_account for pi in asset_repair.invoices]

		expected_values = {
			fixed_asset_account: [650, 0],
			pi_expense_accounts[0]: [0, 250],
			default_expense_account: [0, 100],
			pi_expense_accounts[1]: [0, 300],
		}

		for d in gl_entries:
			self.assertEqual(expected_values[d.account][0], d.debit)
			self.assertEqual(expected_values[d.account][1], d.credit)

	def test_increase_in_asset_life(self):
		# rows stop at the end of the extended life; a part period gives a short last row
		for asset_args, increase, booked_until, row_count, last_date, last_row_share in (
			(("2025-04-01", "2025-04-30", 12, 1), 12, None, 24, "2027-03-31", 1),
			(("2025-04-15", "2025-04-30", 12, 1), 12, None, 25, "2027-04-15", None),
			(("2025-04-01", "2025-04-30", 12, 1), 2, "2025-05-31", 14, "2026-05-31", 1),
			(("2025-04-01", "2026-03-31", 5, 12), 6, None, 6, "2030-09-30", 1 / 2),
			(("2025-04-01", "2025-06-30", 4, 3), 4, None, 6, "2026-07-31", 1 / 3),
			(("2025-06-30", "2025-06-30", 12, 1), 2, None, 15, "2026-08-31", None),
			(("2025-03-01", "2025-03-30", 12, 1), 2, None, 14, "2026-04-30", 1),
		):
			with self.subTest(asset_args=asset_args, increase=increase):
				(
					available_for_use_date,
					depreciation_start_date,
					number_of_depreciations,
					frequency,
				) = asset_args
				asset = create_asset(
					calculate_depreciation=1,
					purchase_date=available_for_use_date,
					available_for_use_date=available_for_use_date,
					depreciation_start_date=depreciation_start_date,
					total_number_of_depreciations=number_of_depreciations,
					frequency_of_depreciation=frequency,
					submit=1,
				)
				if booked_until:
					post_depreciation_entries(date=booked_until)

				first_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
				create_asset_repair(
					asset=asset,
					capitalize_repair_cost=1,
					item="_Test Non Stock Item",
					submit=1,
					increase_in_asset_life=increase,
				)

				asset.reload()
				first_asset_depr_schedule.load_from_db()
				self.assertEqual(first_asset_depr_schedule.status, "Cancelled")

				schedule = get_asset_depr_schedule_doc(asset.name, "Active").get("depreciation_schedule")
				self.assertEqual(len(schedule), row_count)
				self.assertEqual(getdate(schedule[-1].schedule_date), getdate(last_date))

				booked_amount = sum(row.depreciation_amount for row in schedule if row.journal_entry)
				self.assertAlmostEqual(
					schedule[-1].accumulated_depreciation_amount,
					asset.finance_books[0].value_after_depreciation + booked_amount,
					places=2,
				)
				if last_row_share:
					self.assertAlmostEqual(
						schedule[-1].depreciation_amount,
						schedule[-2].depreciation_amount * last_row_share,
						delta=1,
					)

	def test_increase_in_asset_life_of_existing_asset(self):
		# the extended life ends on a month end after a February end, and the last row takes the rest
		for number_of_depreciations, increase, last_date in ((18, 1, "2028-03-31"), (17, 2, "2028-03-30")):
			with self.subTest(number_of_depreciations=number_of_depreciations, increase=increase):
				asset = create_asset(
					calculate_depreciation=1,
					purchase_date="2026-08-30",
					available_for_use_date="2026-08-30",
					net_purchase_amount=180000,
					opening_accumulated_depreciation=10000,
					opening_number_of_booked_depreciations=2,
					depreciation_start_date="2026-10-31",
					total_number_of_depreciations=number_of_depreciations,
					frequency_of_depreciation=1,
					submit=1,
				)
				create_asset_repair(
					asset=asset,
					capitalize_repair_cost=1,
					item="_Test Non Stock Item",
					submit=1,
					increase_in_asset_life=increase,
				)

				schedule = get_asset_depr_schedule_doc(asset.name, "Active").get("depreciation_schedule")
				self.assertEqual(len(schedule), 18)
				self.assertEqual(getdate(schedule[-1].schedule_date), getdate(last_date))
				# the repair adds 550 to the 180,000
				self.assertEqual(schedule[-1].accumulated_depreciation_amount, 180550)

	def test_asset_repiar_link_in_stock_entry(self):
		asset = create_asset(calculate_depreciation=1, submit=1)
		asset_repair = create_asset_repair(asset=asset, stock_consumption=1, submit=1)
		stock_entry = frappe.get_last_doc("Stock Entry")
		self.assertEqual(stock_entry.asset_repair, asset_repair.name)

	def test_gl_entries_with_capitalized_asset_repair(self):
		asset = create_asset(asset_type="Existing Asset", calculate_depreciation=1, submit=1)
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

	def test_capitalized_stock_items_are_valued_at_the_stock_ledger_rate(self):
		from erpnext.stock.doctype.item.test_item import create_item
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

	def test_discarded_repair_does_not_keep_asset_out_of_order(self):
		asset = create_asset(submit=1)
		asset_repair = create_asset_repair(asset=asset)
		self.assertEqual(asset.db_get("status"), "Out of Order")

		asset_repair.discard()
		self.assertNotEqual(asset.db_get("status"), "Out of Order")

		asset.reload()
		asset.set_status()
		self.assertNotEqual(asset.db_get("status"), "Out of Order")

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

	def test_repair_with_cancelled_status_cannot_be_submitted(self):
		asset_repair = create_asset_repair()
		asset_repair.update({"repair_status": "Cancelled", "completion_date": nowdate()})

		self.assertRaises(frappe.ValidationError, asset_repair.submit)

	def test_daily_status_update_finds_pending_repair_by_asset(self):
		from erpnext.assets.doctype.asset.asset import update_maintenance_status

		asset = create_asset(maintenance_required=1, submit=1)
		create_asset_repair(asset=asset)
		frappe.get_doc(
			{
				"doctype": "Asset Maintenance Task",
				"parent": asset.name,
				"parenttype": "Asset Maintenance",
				"parentfield": "asset_maintenance_tasks",
				"maintenance_task": "Inspection",
				"next_due_date": nowdate(),
			}
		).db_insert()

		update_maintenance_status()

		self.assertNotEqual(asset.asset_name, asset.name)
		self.assertEqual(asset.db_get("status"), "Out of Order")

	def test_completed_repair_requires_completion_date(self):
		asset_repair = create_asset_repair()
		asset_repair.repair_status = "Completed"

		self.assertRaises(frappe.ValidationError, asset_repair.save)

	def test_repair_roles_use_invoices_and_capitalize_spares(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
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
			self.assertRaises(
				frappe.PermissionError,
				asset_repair_module.get_unallocated_repair_cost,
				purchase_invoice,
				"Administrative Expenses - _TC",
			)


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
		}
	)
	asset_repair.append(
		"invoices",
		{
			"purchase_invoice": purchase_invoice,
			"expense_account": "Administrative Expenses - _TC",
			"repair_cost": 50,
		},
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


def create_asset_repair(**args):
	from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
	from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

	args = frappe._dict(args)

	if args.asset:
		asset = args.asset
	else:
		asset = create_asset(asset_type=args.asset_type or "Existing Asset", submit=1, company=args.company)
	asset_repair = frappe.new_doc("Asset Repair")
	asset_repair.update(
		{
			"asset": asset.name,
			"asset_name": asset.asset_name,
			"failure_date": args.failure_date or nowdate(),
			"description": "Test Description",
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
			if asset.calculate_depreciation and args.increase_in_asset_life:
				asset_repair.increase_in_asset_life = cint(args.increase_in_asset_life)
			pi1 = make_purchase_invoice(
				company=asset.company,
				item=args.item or "_Test Item",
				expense_account=args.pi_expense_account1 or "Administrative Expenses - _TC",
				cost_center=asset_repair.cost_center,
				warehouse=args.warehouse or create_warehouse("Test Warehouse", company=asset.company),
				rate="50",
			)
			pi2 = make_purchase_invoice(
				company=asset.company,
				item=args.item or "_Test Item",
				expense_account=args.pi_expense_account2 or "Legal Expenses - _TC",
				cost_center=asset_repair.cost_center,
				warehouse=args.warehouse or create_warehouse("Test Warehouse", company=asset.company),
				rate="60",
			)
			invoices = [
				{
					"purchase_invoice": pi1.name,
					"expense_account": args.pi_expense_account1 or "Administrative Expenses - _TC",
					"repair_cost": args.pi_repair_cost1 or 250,
				},
				{
					"purchase_invoice": pi2.name,
					"expense_account": args.pi_expense_account2 or "Legal Expenses - _TC",
					"repair_cost": args.pi_repair_cost2 or 300,
				},
			]

			for invoice in invoices:
				asset_repair.append("invoices", invoice)
		asset_repair.submit()
	return asset_repair
