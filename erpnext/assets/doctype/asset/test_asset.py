# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from collections import defaultdict
from itertools import product
from unittest.mock import patch

import frappe
from frappe.utils import (
	add_days,
	add_months,
	cstr,
	flt,
	get_first_day,
	get_last_day,
	getdate,
	is_last_day_of_the_month,
	now,
	nowdate,
)
from frappe.utils.data import add_to_date
from frappe.utils.logging import get_log_db

from erpnext.accounts.default_accounts import (
	ACCUMULATED_DEPRECIATION,
	ASSET_DISPOSAL,
	DEPRECIATION_EXPENSE,
	get_default_account,
	set_default_account,
)
from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.assets.doctype.asset.asset import (
	get_values_from_purchase_doc,
	update_maintenance_status,
)
from erpnext.assets.doctype.asset.depreciation import (
	notify_depr_entry_posting_error,
	post_depreciation_entries,
	restore_asset,
	scrap_asset,
)
from erpnext.assets.doctype.asset.mapper import (
	make_sales_invoice,
	split_asset,
)
from erpnext.assets.doctype.asset_depreciation_schedule.asset_depreciation_schedule import (
	get_asset_depr_schedule_doc,
	get_depr_schedule,
)
from erpnext.controllers.sales_and_purchase_return import make_return_doc
from erpnext.stock.doctype.purchase_receipt.mapper import (
	make_purchase_invoice as make_invoice,
)
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.tests.permission_test_utils import (
	as_user,
	assert_refused_for_names,
	make_company_fenced_user,
	make_fenced_user,
)
from erpnext.tests.utils import ERPNextTestSuite


class AssetSetup(ERPNextTestSuite):
	def setUp(self):
		enable_cwip_accounting("Computers")
		make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=100000.0, location="Test Location")


class TestAsset(AssetSetup):
	def test_asset_sold_must_belong_to_the_invoiced_item(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		create_fixed_asset_item("_Test Other Sold Asset Item")
		asset = create_asset(item_code="Macbook Pro", submit=1)
		sale = create_sales_invoice(
			item_code="_Test Other Sold Asset Item", asset=asset.name, qty=1, rate=100, do_not_save=1
		)
		self.assertRaises(frappe.ValidationError, sale.insert)

	def test_salvage_percentage_and_value_stay_in_step(self):
		asset = create_asset(
			calculate_depreciation=1,
			net_purchase_amount=100000,
			expected_value_after_useful_life=10000,
			available_for_use_date="2026-01-01",
			purchase_date="2026-01-01",
			depreciation_start_date="2026-12-31",
		)
		self.assertEqual(asset.finance_books[0].salvage_value_percentage, 10)

		asset.finance_books[0].salvage_value_percentage = 20
		asset.save()
		self.assertEqual(asset.finance_books[0].expected_value_after_useful_life, 20000)

		asset.finance_books[0].salvage_value_percentage = 0
		asset.save()
		self.assertEqual(asset.finance_books[0].expected_value_after_useful_life, 0)

		asset.finance_books[0].salvage_value_percentage = 12.34
		asset.finance_books[0].expected_value_after_useful_life = 12345
		asset.save()
		self.assertEqual(asset.finance_books[0].salvage_value_percentage, 12.34)

		asset.net_purchase_amount = asset.purchase_amount = 10
		asset.finance_books[0].expected_value_after_useful_life = 1.23
		asset.save()
		self.assertEqual(asset.finance_books[0].salvage_value_percentage, 12.34)

		asset.net_purchase_amount = asset.purchase_amount = 20
		asset.finance_books[0].expected_value_after_useful_life = 3
		asset.save()
		self.assertEqual(asset.finance_books[0].salvage_value_percentage, 15)

		asset.net_purchase_amount = asset.purchase_amount = 30
		asset.finance_books[0].expected_value_after_useful_life = 0
		asset.save()
		self.assertEqual(asset.finance_books[0].salvage_value_percentage, 0)

	def test_written_down_value_rate_follows_a_changed_salvage_value(self):
		asset = create_written_down_value_asset(rate=53.58)
		asset.finance_books[0].expected_value_after_useful_life = 30000
		asset.save()

		asset.reload()
		row = asset.finance_books[0]
		self.assertEqual((row.rate_of_depreciation, row.is_rate_of_depreciation_entered), (33.06, 0))

	def test_written_down_value_rate_follows_a_changed_net_purchase_amount(self):
		asset = create_written_down_value_asset(rate=53.58)
		asset.net_purchase_amount = asset.purchase_amount = 200000
		# keep the salvage value at 10000, else it scales with the net amount and the rate stays the same
		asset.finance_books[0].salvage_value_percentage = 5
		asset.save()

		self.assertEqual(asset.finance_books[0].rate_of_depreciation, 63.16)

	def test_typed_rate_saved_before_the_entered_flag_existed_is_kept(self):
		# the entered flag stays unset, as on rows saved before it existed
		asset = create_written_down_value_asset(rate=40)
		asset.finance_books[0].expected_value_after_useful_life = 30000
		asset.save()

		self.assertEqual(asset.finance_books[0].rate_of_depreciation, 40)

	def test_rate_entered_with_a_changed_salvage_value_is_kept(self):
		asset = create_written_down_value_asset(rate=53.58)
		row = asset.finance_books[0]
		row.expected_value_after_useful_life = 30000
		row.is_rate_of_depreciation_entered = 1
		asset.save()

		self.assertEqual(row.rate_of_depreciation, 53.58)

	def test_derived_rate_of_existing_asset_is_kept_on_save(self):
		asset = create_written_down_value_asset(
			rate=50,
			total_number_of_depreciations=5,
			opening_accumulated_depreciation=20000,
			opening_number_of_booked_depreciations=2,
		)
		asset.save()

		self.assertEqual(asset.finance_books[0].rate_of_depreciation, 50)

	def test_written_down_value_rate_is_kept_when_salvage_value_is_cleared(self):
		asset = create_written_down_value_asset(rate=53.58)
		asset.finance_books[0].expected_value_after_useful_life = 0
		asset.save()

		self.assertEqual(asset.finance_books[0].rate_of_depreciation, 53.58)

	def test_asset_category_is_fetched(self):
		"""Tests if the Item's Asset Category value is assigned to the Asset, if the field is empty."""

		asset = create_asset(item_code="Macbook Pro", do_not_save=1)
		asset.asset_category = None
		asset.save()

		self.assertEqual(asset.asset_category, "Computers")

	def test_net_purchase_amount_is_mandatory(self):
		asset = create_asset(item_code="Macbook Pro", do_not_save=1)
		asset.net_purchase_amount = 0

		self.assertRaises(frappe.MandatoryError, asset.save)

	def test_pr_or_pi_mandatory_if_not_existing_asset(self):
		"""Tests if either PI or PR is present if CWIP is enabled and asset_type == Existing Asset."""

		asset = create_asset(item_code="Macbook Pro", do_not_save=1)
		asset.asset_type = ""

		self.assertRaises(frappe.ValidationError, asset.save)

	def test_available_for_use_date_is_after_purchase_date(self):
		asset = create_asset(item_code="Macbook Pro", calculate_depreciation=1, do_not_save=1)
		asset.asset_type = ""
		asset.purchase_date = getdate("2021-10-10")
		asset.available_for_use_date = getdate("2021-10-1")

		self.assertRaises(frappe.ValidationError, asset.save)

	def test_available_for_use_date_is_mandatory_if_calculate_depreciation_is_enabled(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			purchase_date=nowdate(),
			total_number_of_depreciations=12,
			frequency_of_depreciation=1,
			depreciation_start_date=get_last_day(add_months(nowdate(), 1)),
			do_not_save=1,
		)
		asset.available_for_use_date = None

		self.assertRaises(frappe.MandatoryError, asset.save)

	def test_item_exists(self):
		asset = create_asset(item_code="MacBook", do_not_save=1)

		self.assertRaises(frappe.ValidationError, asset.save)

	def test_validate_item(self):
		asset = create_asset(item_code="Macbook Pro", do_not_save=1)
		item = frappe.get_doc("Item", "Macbook Pro")

		item.disabled = 1
		item.save()
		self.assertRaises(frappe.ValidationError, asset.save)
		item.disabled = 0

		item.is_fixed_asset = 0
		self.assertRaises(frappe.ValidationError, asset.save)
		item.is_fixed_asset = 1

		item.is_stock_item = 1
		self.assertRaises(frappe.ValidationError, asset.save)

	def test_purchase_asset(self):
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=100000.0, location="Test Location")

		asset_name = frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name")
		asset = frappe.get_doc("Asset", asset_name)
		asset.calculate_depreciation = 1

		month_end_date = get_last_day(nowdate())
		purchase_date = nowdate() if nowdate() != month_end_date else add_days(nowdate(), -15)

		asset.available_for_use_date = purchase_date
		asset.purchase_date = purchase_date
		asset.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 10000,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 3,
				"frequency_of_depreciation": 10,
				"depreciation_start_date": month_end_date,
			},
		)
		asset.submit()

		pi = make_invoice(pr.name)
		pi.supplier = "_Test Supplier"
		pi.insert()
		pi.submit()
		asset.load_from_db()
		self.assertEqual(asset.supplier, "_Test Supplier")
		self.assertEqual(asset.purchase_date, getdate(purchase_date))
		# Asset won't have reference to PI when purchased through PR
		self.assertEqual(asset.purchase_receipt, pr.name)

		expected_gle = (
			("Asset Received But Not Billed - _TC", 100000.0, 0.0),
			("Creditors - _TC", 0.0, 100000.0),
		)

		gle = get_gl_entries("Purchase Invoice", pi.name)
		self.assertCountEqual(gle, expected_gle)

		pi.cancel()
		asset.cancel()
		asset.load_from_db()
		pr.load_from_db()
		pr.cancel()
		self.assertEqual(asset.docstatus, 2)

	def test_purchase_of_grouped_asset(self):
		create_fixed_asset_item("Rack", is_grouped_asset=1)
		pr = make_purchase_receipt(item_code="Rack", qty=3, rate=100000.0, location="Test Location")

		asset_name = frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name")
		asset = frappe.get_doc("Asset", asset_name)
		self.assertEqual(asset.asset_quantity, 3)
		asset.calculate_depreciation = 1

		month_end_date = get_last_day(nowdate())
		purchase_date = nowdate() if nowdate() != month_end_date else add_days(nowdate(), -15)

		asset.available_for_use_date = purchase_date
		asset.purchase_date = purchase_date
		asset.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 10000,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 3,
				"frequency_of_depreciation": 10,
				"depreciation_start_date": month_end_date,
			},
		)
		asset.submit()

	def test_purchase_row_is_preserved_when_saving_assets(self):
		create_fixed_asset_item("_Test Other Asset Purchase")
		for doctype in ("Purchase Receipt", "Purchase Invoice"):
			with self.subTest(doctype=doctype):
				purchase_doc = self.make_asset_purchase(
					doctype, [("Macbook Pro", 1, 100000)] * 2 + [("_Test Other Asset Purchase", 1, 100000)]
				)
				fieldname = frappe.scrub(doctype)
				assets = frappe.get_all("Asset", filters={fieldname: purchase_doc.name}, pluck="name")
				self.assertEqual(len(assets), 3)
				rows = []
				for name in assets:
					asset = frappe.get_doc("Asset", name)
					row = asset.get(fieldname + "_item")
					asset.available_for_use_date = purchase_doc.posting_date
					asset.save()
					asset.submit()
					self.assertEqual(asset.get(fieldname + "_item"), row)
					rows.append(row)
				self.assertCountEqual(rows, [item.name for item in purchase_doc.items])

	def test_purchase_amount_matches_linked_purchase_row(self):
		for doctype in ("Purchase Receipt", "Purchase Invoice"):
			with self.subTest(doctype=doctype):
				purchase_doc = self.make_asset_purchase(doctype, [("Macbook Pro", 1, 100000)])
				fieldname = frappe.scrub(doctype)
				asset = frappe.get_doc("Asset", {fieldname: purchase_doc.name})

				asset.net_purchase_amount = 600000
				with self.assertRaisesRegex(frappe.ValidationError, "Net Purchase Amount should be"):
					asset.save()
				self.assertEqual(asset.purchase_amount, 100000)

	def test_partial_purchase_return_keeps_other_submitted_assets(self):
		for doctype, separate_rows, cancel_asset in product(
			("Purchase Receipt", "Purchase Invoice"), (False, True), (False, True)
		):
			with self.subTest(doctype=doctype, separate_rows=separate_rows, cancel_asset=cancel_asset):
				items = (
					[("Macbook Pro", 1, 100000), ("Macbook Pro", 2, 120000)]
					if separate_rows
					else [("Macbook Pro", 3, 100000)]
				)
				purchase = self.make_asset_purchase(doctype, items)
				fieldname = frappe.scrub(doctype)
				assets = frappe.get_all(
					"Asset", filters={fieldname: purchase.name}, pluck="name", order_by="creation, name"
				)
				kept_asset = frappe.get_doc("Asset", assets[0])
				kept_asset.available_for_use_date = purchase.posting_date
				kept_asset.submit()
				returned_asset = frappe.get_doc("Asset", assets[-1])
				if cancel_asset:
					returned_asset.available_for_use_date = purchase.posting_date
					returned_asset.submit().cancel()
				else:
					returned_asset.delete()

				purchase_return = make_return_doc(doctype, purchase.name)
				if separate_rows:
					purchase_return.remove(purchase_return.items[0])
				purchase_return.items[0].update({"qty": -1, "received_qty": -1})
				purchase_return.insert().submit()
				self.assertEqual(kept_asset.reload().docstatus, 1)
				self.assertEqual(purchase_return.docstatus, 1)
				remaining_return = make_return_doc(doctype, purchase.name)
				if separate_rows:
					remaining_return.remove(remaining_return.items[0])
				remaining_return.items[0].update({"qty": -1, "received_qty": -1})
				with self.assertRaisesRegex(frappe.ValidationError, "assets of"):
					remaining_return.insert()
				remaining_return.items[0].set(fieldname + "_item", None)
				with self.assertRaisesRegex(frappe.ValidationError, "submitted assets"):
					remaining_return.insert()
				purchase_return.cancel()
				self.assertEqual(kept_asset.reload().docstatus, 1)

	def test_manual_assets_use_remaining_purchase_row_quantities(self):
		item = create_fixed_asset_item("_Test Manual Asset Purchase", auto_create_assets=0)
		for doctype in ("Purchase Receipt", "Purchase Invoice"):
			with self.subTest(doctype=doctype):
				purchase_doc = self.make_asset_purchase(
					doctype, [(item.name, 2, 100000), (item.name, 1, 120000)]
				)
				fieldname = frappe.scrub(doctype)
				for row, remaining_qty in [
					(purchase_doc.items[0], 2),
					(purchase_doc.items[0], 1),
					(purchase_doc.items[1], 1),
				]:
					values = get_values_from_purchase_doc(purchase_doc.name, item.name, doctype)
					self.assertEqual(values[fieldname + "_item"], row.name)
					self.assertEqual(values["asset_quantity"], remaining_qty)
					self.assertEqual(values["net_purchase_amount"], row.valuation_rate * remaining_qty)
					asset = create_asset(item_code=item.name, do_not_save=True)
					asset.update(values)
					asset.update({"asset_type": "", fieldname: purchase_doc.name, "asset_quantity": 1})
					asset.set(fieldname + "_item", None)
					asset.net_purchase_amount = row.valuation_rate
					asset.available_for_use_date = purchase_doc.posting_date
					asset.insert()
					self.assertEqual(asset.get(fieldname + "_item"), row.name)

				with self.assertRaisesRegex(frappe.ValidationError, "already linked to Assets"):
					get_values_from_purchase_doc(purchase_doc.name, item.name, doctype)
				values = get_values_from_purchase_doc(purchase_doc.name, item.name, doctype, asset.name)
				self.assertEqual(values[fieldname + "_item"], purchase_doc.items[1].name)

				purchase_doc = self.make_asset_purchase(doctype, [(item.name, 1, 100000)] * 2)
				values = get_values_from_purchase_doc(purchase_doc.name, item.name, doctype)
				for row in purchase_doc.items:
					asset = create_asset(item_code=item.name, do_not_save=True)
					asset.update(values)
					asset.update({"asset_type": "", fieldname: purchase_doc.name})
					asset.available_for_use_date = purchase_doc.posting_date
					asset.insert()
					self.assertEqual(asset.get(fieldname + "_item"), row.name)

	def test_assets_spanning_purchase_rows_can_be_saved_and_split(self):
		item = create_fixed_asset_item("_Test Grouped Manual Asset", auto_create_assets=0, is_grouped_asset=1)
		for doctype in ("Purchase Receipt", "Purchase Invoice"):
			with self.subTest(doctype=doctype):
				purchase_doc = self.make_asset_purchase(doctype, [(item.name, 3, 100000)] * 2)
				fieldname = frappe.scrub(doctype)
				asset = create_asset(
					item_code=item.name,
					asset_quantity=4,
					net_purchase_amount=400000,
					purchase_date=purchase_doc.posting_date,
					available_for_use_date=purchase_doc.posting_date,
					do_not_save=True,
				)
				asset.update({"asset_type": "", fieldname: purchase_doc.name})
				asset.insert()
				self.assertFalse(asset.get(fieldname + "_item"))

				asset.asset_quantity = 6
				asset.net_purchase_amount = 600000
				asset.save()
				asset.submit()
				self.assertFalse(asset.get(fieldname + "_item"))

				new_asset = split_asset(asset.name, 4)
				self.assertFalse(new_asset.get(fieldname + "_item"))
				self.assertEqual(new_asset.asset_quantity, 4)
				self.assertEqual(asset.reload().asset_quantity, 2)

	def test_is_fixed_asset_set(self):
		asset = create_asset(asset_type="Existing Asset")
		doc = frappe.new_doc("Purchase Invoice")
		doc.company = "_Test Company"
		doc.supplier = "_Test Supplier"
		doc.append("items", {"item_code": "Macbook Pro", "qty": 1, "asset": asset.name})

		doc.set_missing_values()
		self.assertEqual(doc.items[0].is_fixed_asset, 1)

	def test_scrap_asset(self):
		date = "2025-05-05"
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

		first_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Active")

		post_depreciation_entries(date=add_months(purchase_date, 2))
		asset.load_from_db()

		accumulated_depr_amount = flt(
			asset.net_purchase_amount - asset.finance_books[0].value_after_depreciation,
			asset.precision("net_purchase_amount"),
		)
		self.assertEqual(accumulated_depr_amount, 18000.0)

		asset_depreciation = frappe.db.get_value(
			"Asset Depreciation Schedule", {"asset": asset.name, "docstatus": 1}, "name"
		)
		last_booked_depreciation_date = frappe.db.get_value(
			"Depreciation Schedule",
			{
				"parent": asset_depreciation,
				"docstatus": 1,
				"journal_entry": ["!=", ""],
			},
			"schedule_date",
			order_by="schedule_date desc",
		)

		before_purchase_date = add_to_date(asset.purchase_date, days=-1)
		future_date = add_to_date(nowdate(), days=1)
		if last_booked_depreciation_date:
			before_last_booked_depreciation_date = add_to_date(last_booked_depreciation_date, days=-1)

		self.assertRaises(frappe.ValidationError, scrap_asset, asset.name, scrap_date=before_purchase_date)
		self.assertRaises(frappe.ValidationError, scrap_asset, asset.name, scrap_date=future_date)
		self.assertRaises(
			frappe.ValidationError, scrap_asset, asset.name, scrap_date=before_last_booked_depreciation_date
		)

		scrap_asset(asset.name, date)
		asset.load_from_db()
		first_asset_depr_schedule.load_from_db()

		second_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		self.assertEqual(second_asset_depr_schedule.status, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Cancelled")

		accumulated_depr_amount = flt(
			asset.net_purchase_amount - asset.finance_books[0].value_after_depreciation,
			asset.precision("net_purchase_amount"),
		)

		second_asset_depr_schedule.depreciation_amount = 9000
		second_asset_depr_schedule.asset_doc = asset
		second_asset_depr_schedule.get_finance_book_row()
		second_asset_depr_schedule.fetch_asset_details()

		pro_rata_amount, _, _ = second_asset_depr_schedule._get_pro_rata_amt(
			add_days(get_last_day(add_months(purchase_date, 1)), 1),
			date,
			original_schedule_date=get_last_day(date),
		)
		pro_rata_amount = flt(pro_rata_amount, asset.precision("net_purchase_amount"))
		self.assertEqual(
			accumulated_depr_amount,
			flt(18000.0 + pro_rata_amount, asset.precision("net_purchase_amount")),
		)

		self.assertEqual(asset.status, "Scrapped")
		self.assertTrue(asset.journal_entry_for_scrap)

		expected_gle = (
			(
				"_Test Accumulated Depreciations - _TC",
				flt(18000.0 + pro_rata_amount, asset.precision("net_purchase_amount")),
				0.0,
			),
			("_Test Fixed Asset - _TC", 0.0, 100000.0),
			(
				"_Test Gain/Loss on Asset Disposal - _TC",
				flt(82000.0 - pro_rata_amount, asset.precision("net_purchase_amount")),
				0.0,
			),
		)

		gle = get_gl_entries("Journal Entry", asset.journal_entry_for_scrap)
		self.assertCountEqual(gle, expected_gle)

		restore_asset(asset.name)
		second_asset_depr_schedule.load_from_db()

		third_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		self.assertEqual(third_asset_depr_schedule.status, "Active")
		self.assertEqual(second_asset_depr_schedule.status, "Cancelled")

		asset.load_from_db()
		self.assertFalse(asset.journal_entry_for_scrap)
		self.assertEqual(asset.status, "Partially Depreciated")

		accumulated_depr_amount = flt(
			asset.net_purchase_amount - asset.finance_books[0].value_after_depreciation,
			asset.precision("net_purchase_amount"),
		)
		this_month_depr_amount = 9000.0 if is_last_day_of_the_month(date) else 0

		self.assertEqual(accumulated_depr_amount, 18000.0 + this_month_depr_amount)

	def test_invoice_paid_after_asset_restore(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		date = "2025-05-05"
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
		post_depreciation_entries(date=add_months(purchase_date, 2))

		# scrapping mid-month books a depreciation entry that restore reverses
		scrap_asset(asset.name, date)
		restore_asset(asset.name)
		self.assertFalse(frappe.flags.is_reverse_depr_entry)

		si = create_sales_invoice()
		pe = get_payment_entry("Sales Invoice", si.name)
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.submit()

		si.reload()
		self.assertEqual(si.outstanding_amount, 0)
		self.assertEqual(si.status, "Paid")

	def test_gle_made_by_asset_sale(self):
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

		first_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Active")

		post_depreciation_entries(date=add_months(purchase_date, 2))

		si = make_sales_invoice(
			asset=asset.name, item_code="Macbook Pro", company="_Test Company", sell_qty=asset.asset_quantity
		)
		si.customer = "_Test Customer"
		si.due_date = date
		si.get("items")[0].rate = 25000
		si.insert()
		si.submit()

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Sold")

		first_asset_depr_schedule.load_from_db()

		second_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		self.assertEqual(second_asset_depr_schedule.status, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Cancelled")

		asset.load_from_db()
		accumulated_depr_amount = flt(
			asset.net_purchase_amount - asset.finance_books[0].value_after_depreciation,
			asset.precision("net_purchase_amount"),
		)
		pro_rata_amount = flt(accumulated_depr_amount - 18000)

		expected_gle = (
			(
				"_Test Accumulated Depreciations - _TC",
				flt(accumulated_depr_amount, asset.precision("net_purchase_amount")),
				0.0,
			),
			("_Test Fixed Asset - _TC", 0.0, 100000.0),
			(
				"_Test Gain/Loss on Asset Disposal - _TC",
				flt(57000.0 - pro_rata_amount, asset.precision("net_purchase_amount")),
				0.0,
			),
			("Debtors - _TC", 25000.0, 0.0),
		)
		gle = get_gl_entries("Sales Invoice", si.name)
		self.assertCountEqual(gle, expected_gle)

		si.cancel()
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Partially Depreciated")

	def test_gle_made_by_asset_sale_for_existing_asset(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2020-04-01",
			purchase_date="2020-04-01",
			expected_value_after_useful_life=0,
			total_number_of_depreciations=5,
			opening_number_of_booked_depreciations=2,
			frequency_of_depreciation=12,
			depreciation_start_date="2023-03-31",
			opening_accumulated_depreciation=24000,
			net_purchase_amount=60000,
			submit=1,
		)

		expected_depr_values = [
			["2023-03-31", 12000, 36000],
			["2024-03-31", 12000, 48000],
			["2025-03-31", 12000, 60000],
		]

		first_asset_depr_schedule = get_depr_schedule(asset.name, "Active")

		for i, schedule in enumerate(first_asset_depr_schedule):
			self.assertEqual(getdate(expected_depr_values[i][0]), schedule.schedule_date)
			self.assertEqual(expected_depr_values[i][1], schedule.depreciation_amount)
			self.assertEqual(expected_depr_values[i][2], schedule.accumulated_depreciation_amount)

		post_depreciation_entries(date="2023-03-31")

		si = create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=40000, posting_date=getdate("2023-05-23")
		)
		asset.load_from_db()

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Sold")

		expected_values = [["2023-03-31", 12000, 36000], ["2023-05-23", 1737.7, 37737.7]]

		second_asset_depr_schedule = get_depr_schedule(asset.name, "Active")

		for i, schedule in enumerate(second_asset_depr_schedule):
			self.assertEqual(getdate(expected_values[i][0]), schedule.schedule_date)
			self.assertEqual(expected_values[i][1], schedule.depreciation_amount)
			self.assertEqual(expected_values[i][2], schedule.accumulated_depreciation_amount)
			self.assertTrue(schedule.journal_entry)

		expected_gle = (
			(
				"_Test Accumulated Depreciations - _TC",
				37737.7,
				0.0,
			),
			(
				"_Test Fixed Asset - _TC",
				0.0,
				60000.0,
			),
			(
				"_Test Gain/Loss on Asset Disposal - _TC",
				0.0,
				17737.7,
			),
			("Debtors - _TC", 40000.0, 0.0),
		)

		gle = get_gl_entries("Sales Invoice", si.name)
		self.assertCountEqual(gle, expected_gle)

	def test_existing_asset_sale_before_first_month_end_row(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2025-03-31",
			purchase_date="2025-03-31",
			total_number_of_depreciations=36,
			opening_number_of_booked_depreciations=12,
			opening_accumulated_depreciation=120000,
			frequency_of_depreciation=1,
			depreciation_start_date="2026-04-30",
			net_purchase_amount=360000,
			submit=1,
		)

		create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=230000, posting_date="2026-04-20"
		)

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount] for d in get_depr_schedule(asset.name, "Active")
		]
		self.assertEqual(schedules, [["2026-04-20", 6666.67]])

	def test_sale_on_last_schedule_date_takes_the_last_row(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		asset = create_asset(
			calculate_depreciation=1,
			purchase_date="2026-04-01",
			available_for_use_date="2026-04-01",
			depreciation_start_date="2026-04-30",
			depreciation_method="Written Down Value",
			rate_of_depreciation=40,
			total_number_of_depreciations=4,
			frequency_of_depreciation=1,
			expected_value_after_useful_life=10000,
			submit=1,
		)
		self.assertEqual(get_depr_schedule(asset.name, "Active")[-1].depreciation_amount, 80000.01)
		post_depreciation_entries(date="2026-06-30")

		sale = create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=10000, posting_date="2026-07-31"
		)

		asset.load_from_db()
		last_row = get_depr_schedule(asset.name, "Active")[-1]
		self.assertEqual(
			(getdate(last_row.schedule_date), last_row.depreciation_amount), (getdate("2026-07-31"), 80000.01)
		)
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 10000)
		self.assertCountEqual(
			get_gl_entries("Sales Invoice", sale.name),
			(
				("_Test Accumulated Depreciations - _TC", 90000.0, 0.0),
				("_Test Fixed Asset - _TC", 0.0, 100000.0),
				("Debtors - _TC", 10000.0, 0.0),
			),
		)

	def test_asset_with_maintenance_required_status_after_sale(self):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2020-06-06",
			purchase_date="2020-01-01",
			expected_value_after_useful_life=10000,
			total_number_of_depreciations=3,
			frequency_of_depreciation=10,
			maintenance_required=1,
			depreciation_start_date="2020-12-31",
			submit=1,
		)

		post_depreciation_entries(date="2021-01-01")

		si = make_sales_invoice(
			asset=asset.name, item_code="Macbook Pro", company="_Test Company", sell_qty=asset.asset_quantity
		)
		si.customer = "_Test Customer"
		si.due_date = nowdate()
		si.get("items")[0].rate = 25000
		si.insert()
		si.submit()

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Sold")

		update_maintenance_status()

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Sold")

	def test_asset_under_maintenance_or_repair_keeps_depreciating(self):
		from erpnext.assets.doctype.asset_repair.test_asset_repair import create_asset_repair

		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2020-06-06",
			purchase_date="2020-01-01",
			expected_value_after_useful_life=10000,
			total_number_of_depreciations=3,
			frequency_of_depreciation=10,
			maintenance_required=1,
			depreciation_start_date="2020-12-31",
			submit=1,
		)
		# an overdue maintenance log stays open
		with patch("erpnext.assets.doctype.asset.asset.has_due_maintenance", return_value=True):
			update_maintenance_status()
			self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "In Maintenance")

			post_depreciation_entries(date="2021-01-01")

		self.assertTrue(
			frappe.db.get_value(
				"Depreciation Schedule",
				{"parent": get_asset_depr_schedule_doc(asset.name, "Active").name, "idx": 1},
				"journal_entry",
			)
		)
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "In Maintenance")

		create_asset_repair(asset=asset)
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")

		post_depreciation_entries(date="2021-11-01")

		self.assertTrue(
			frappe.db.get_value(
				"Depreciation Schedule",
				{"parent": get_asset_depr_schedule_doc(asset.name, "Active").name, "idx": 2},
				"journal_entry",
			)
		)
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")

	def test_asset_splitting(self):
		asset = create_asset(
			calculate_depreciation=1,
			asset_quantity=10,
			available_for_use_date="2023-01-01",
			purchase_date="2023-01-01",
			expected_value_after_useful_life=0,
			total_number_of_depreciations=6,
			opening_number_of_booked_depreciations=1,
			frequency_of_depreciation=12,
			depreciation_start_date="2024-03-31",
			opening_accumulated_depreciation=493.15,
			net_purchase_amount=12000,
			submit=1,
		)

		first_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Active")

		post_depreciation_entries(date="2024-03-31")

		self.assertEqual(asset.asset_quantity, 10)
		self.assertEqual(asset.net_purchase_amount, 12000)
		self.assertEqual(asset.opening_accumulated_depreciation, 493.15)

		new_asset = split_asset(asset.name, 2)
		asset.load_from_db()
		first_asset_depr_schedule.load_from_db()

		second_asset_depr_schedule = get_asset_depr_schedule_doc(asset.name, "Active")
		first_asset_depr_schedule_of_new_asset = get_asset_depr_schedule_doc(new_asset.name, "Active")
		self.assertEqual(second_asset_depr_schedule.status, "Active")
		self.assertEqual(first_asset_depr_schedule_of_new_asset.status, "Active")
		self.assertEqual(first_asset_depr_schedule.status, "Cancelled")

		depr_schedule_of_asset = second_asset_depr_schedule.get("depreciation_schedule")
		depr_schedule_of_new_asset = first_asset_depr_schedule_of_new_asset.get("depreciation_schedule")

		self.assertEqual(new_asset.asset_quantity, 2)
		self.assertEqual(new_asset.net_purchase_amount, 2400)
		self.assertEqual(new_asset.purchase_amount, 2400)
		self.assertEqual(new_asset.opening_accumulated_depreciation, 98.63)
		self.assertEqual(new_asset.split_from, asset.name)
		self.assertEqual(depr_schedule_of_new_asset[0].depreciation_amount, 400)
		self.assertEqual(depr_schedule_of_new_asset[1].depreciation_amount, 400)
		self.assertEqual(depr_schedule_of_new_asset[0].accumulated_depreciation_amount, 498.63)

		self.assertEqual(asset.asset_quantity, 8)
		self.assertEqual(asset.net_purchase_amount, 9600)
		self.assertEqual(asset.purchase_amount, 9600)
		self.assertEqual(asset.opening_accumulated_depreciation, 394.52)
		self.assertEqual(depr_schedule_of_asset[0].depreciation_amount, 1600)
		self.assertEqual(depr_schedule_of_asset[1].depreciation_amount, 1600)
		self.assertEqual(depr_schedule_of_asset[0].accumulated_depreciation_amount, 1994.52)

		journal_entry = depr_schedule_of_asset[0].journal_entry

		jv = frappe.get_doc("Journal Entry", journal_entry)
		self.assertEqual(jv.accounts[0].credit_in_account_currency, 1600)
		self.assertEqual(jv.accounts[1].debit_in_account_currency, 1600)
		self.assertEqual(jv.accounts[2].credit_in_account_currency, 400)
		self.assertEqual(jv.accounts[3].debit_in_account_currency, 400)

		self.assertEqual(jv.accounts[0].reference_name, asset.name)
		self.assertEqual(jv.accounts[1].reference_name, asset.name)
		self.assertEqual(jv.accounts[2].reference_name, new_asset.name)
		self.assertEqual(jv.accounts[3].reference_name, new_asset.name)

	def test_asset_splitting_keeps_parts_whole(self):
		assets = [
			# thirds with salvage value and opening depreciation
			create_asset(
				calculate_depreciation=1,
				asset_quantity=3,
				available_for_use_date="2023-01-01",
				purchase_date="2023-01-01",
				total_number_of_depreciations=6,
				opening_number_of_booked_depreciations=1,
				frequency_of_depreciation=12,
				depreciation_start_date="2024-03-31",
				opening_accumulated_depreciation=493.15,
				expected_value_after_useful_life=5000,
				submit=1,
			),
			# halves that land on half a paisa
			create_asset(
				calculate_depreciation=1,
				asset_quantity=2,
				available_for_use_date="2024-02-01",
				purchase_date="2024-02-01",
				total_number_of_depreciations=12,
				frequency_of_depreciation=1,
				depreciation_start_date="2024-02-29",
				net_purchase_amount=100000.01,
				purchase_amount=100000.01,
				submit=1,
			),
		]
		post_depreciation_entries(date="2024-03-31")

		for asset in assets:
			net_purchase_amount = asset.net_purchase_amount
			new_asset = split_asset(asset.name, 1)
			asset.load_from_db()
			self.assertEqual(
				flt(asset.net_purchase_amount + new_asset.net_purchase_amount, 2), net_purchase_amount
			)
			self.assert_split_part_is_whole(asset.name)
			self.assert_split_part_is_whole(new_asset.name)

	def assert_split_part_is_whole(self, asset_name):
		asset = frappe.get_doc("Asset", asset_name)
		fb_row = asset.finance_books[0]
		cost = asset.net_purchase_amount + asset.additional_asset_cost
		schedule = get_asset_depr_schedule_doc(asset.name, "Active").get("depreciation_schedule")
		self.assertEqual(
			schedule[-1].accumulated_depreciation_amount,
			flt(cost - fb_row.expected_value_after_useful_life, 2),
		)

		last_booked = [row for row in schedule if row.journal_entry][-1]
		self.assertEqual(
			fb_row.value_after_depreciation, flt(cost - last_booked.accumulated_depreciation_amount, 2)
		)

		jv = frappe.get_doc("Journal Entry", last_booked.journal_entry)
		booked = sum(row.credit for row in jv.accounts if row.reference_name == asset.name)
		self.assertEqual(booked, last_booked.depreciation_amount)

	def test_expense_head(self):
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=2, rate=200000.0, location="Test Location")
		doc = make_invoice(pr.name)

		self.assertEqual("Asset Received But Not Billed - _TC", doc.items[0].expense_account)

	# Capital Work In Progress
	def test_cwip_accounting(self):
		pr = make_purchase_receipt(
			item_code="Macbook Pro", qty=1, rate=5000, do_not_submit=True, location="Test Location"
		)

		pr.set(
			"taxes",
			[
				{
					"category": "Total",
					"add_deduct_tax": "Add",
					"charge_type": "On Net Total",
					"account_head": "_Test Account Service Tax - _TC",
					"description": "_Test Account Service Tax",
					"cost_center": "Main - _TC",
					"rate": 5.0,
				},
				{
					"category": "Valuation and Total",
					"add_deduct_tax": "Add",
					"charge_type": "On Net Total",
					"account_head": "_Test Account Shipping Charges - _TC",
					"description": "_Test Account Shipping Charges",
					"cost_center": "Main - _TC",
					"rate": 5.0,
				},
			],
		)

		pr.submit()

		expected_gle = (
			("_Test Account Shipping Charges - _TC", 0.0, 250.0),
			("Asset Received But Not Billed - _TC", 0.0, 5000.0),
			("CWIP Account - _TC", 5250.0, 0.0),
		)

		pr_gle = get_gl_entries("Purchase Receipt", pr.name)
		self.assertCountEqual(pr_gle, expected_gle)

		pi = make_invoice(pr.name)
		pi.submit()

		expected_gle = (
			("_Test Account Service Tax - _TC", 250.0, 0.0),
			("_Test Account Shipping Charges - _TC", 250.0, 0.0),
			("Asset Received But Not Billed - _TC", 5000.0, 0.0),
			("Creditors - _TC", 0.0, 5500.0),
		)

		pi_gle = get_gl_entries("Purchase Invoice", pi.name)
		self.assertCountEqual(pi_gle, expected_gle)

		asset = frappe.db.get_value("Asset", {"purchase_receipt": pr.name, "docstatus": 0}, "name")

		asset_doc = frappe.get_doc("Asset", asset)

		month_end_date = get_last_day(nowdate())
		asset_doc.available_for_use_date = (
			nowdate() if nowdate() != month_end_date else add_days(nowdate(), -15)
		)
		self.assertEqual(asset_doc.net_purchase_amount, 5250.0)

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

		expected_gle = (("_Test Fixed Asset - _TC", 5250.0, 0.0), ("CWIP Account - _TC", 0.0, 5250.0))

		gle = get_gl_entries("Asset", asset_doc.name)
		self.assertCountEqual(gle, expected_gle)

	def test_asset_received_after_its_order_is_invoiced(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice as make_invoice_from_order,
		)
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_receipt as make_receipt_from_order,
		)
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		for cwip_enabled, redo_first_invoice in product((0, 1), (0, 1)):
			with self.subTest(cwip_enabled=cwip_enabled, redo_first_invoice=redo_first_invoice):
				enable_cwip_accounting("Computers", cwip_enabled)
				po = create_purchase_order(item_code="Macbook Pro", qty=3, rate=1000)

				first_invoice = make_invoice_from_order(po.name)
				first_invoice.items[0].qty = 1
				first_invoice.submit()

				receipt = make_receipt_from_order(po.name)
				receipt.items[0].asset_location = "Test Location"
				receipt.submit()
				received_not_billed = ("Asset Received But Not Billed - _TC", 0.0, 2000.0)
				self.assertIn(received_not_billed, get_gl_entries("Purchase Receipt", receipt.name))

				if redo_first_invoice:
					first_invoice.reload()
					first_invoice.cancel()
					first_invoice = make_invoice_from_order(po.name)
					first_invoice.items[0].qty = 1
					first_invoice.submit()

				second_invoice = make_invoice_from_order(po.name)
				second_invoice.submit()

				assets = frappe.get_all("Asset", {"purchase_receipt": receipt.name}, pluck="name")
				self.assertEqual(len(assets), 3)
				for name in assets:
					asset = frappe.get_doc("Asset", name)
					asset.update({"available_for_use_date": nowdate(), "calculate_depreciation": 0})
					asset.submit()

				balance = defaultdict(float)
				vouchers = [first_invoice.name, receipt.name, second_invoice.name, *assets]
				for entry in frappe.get_all(
					"GL Entry",
					{"voucher_no": ["in", vouchers], "is_cancelled": 0},
					["account", "debit", "credit"],
				):
					balance[entry.account] += entry.debit - entry.credit

				self.assertEqual(
					{account: amount for account, amount in balance.items() if amount},
					{"_Test Fixed Asset - _TC": 3000.0, "Creditors - _TC": -3000.0},
				)

	def test_asset_cwip_toggling_cases(self):
		cwip = frappe.db.get_value("Asset Category", "Computers", "enable_cwip_accounting")
		name = frappe.db.get_value(
			"Asset Category Account", filters={"parent": "Computers"}, fieldname=["name"]
		)
		cwip_acc = "CWIP Account - _TC"

		frappe.db.set_value("Asset Category", "Computers", "enable_cwip_accounting", 0)
		frappe.db.set_value("Asset Category Account", name, "capital_work_in_progress_account", "")

		# case 0 -- PI with cwip disable, Asset with cwip disabled, No cwip account set
		pi = make_purchase_invoice(
			item_code="Macbook Pro", qty=1, rate=200000.0, location="Test Location", update_stock=1
		)
		asset = frappe.db.get_value("Asset", {"purchase_invoice": pi.name, "docstatus": 0}, "name")
		asset_doc = frappe.get_doc("Asset", asset)
		asset_doc.available_for_use_date = nowdate()
		asset_doc.calculate_depreciation = 0
		asset_doc.submit()
		gle = get_gl_entries("Asset", asset_doc.name)
		self.assertFalse(gle)

		# case 1 -- PR with cwip disabled, Asset with cwip enabled
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=200000.0, location="Test Location")
		frappe.db.set_value("Asset Category", "Computers", "enable_cwip_accounting", 1)
		frappe.db.set_value("Asset Category Account", name, "capital_work_in_progress_account", cwip_acc)
		asset = frappe.db.get_value("Asset", {"purchase_receipt": pr.name, "docstatus": 0}, "name")
		asset_doc = frappe.get_doc("Asset", asset)
		asset_doc.available_for_use_date = nowdate()
		asset_doc.calculate_depreciation = 0
		asset_doc.submit()
		gle = get_gl_entries("Asset", asset_doc.name)
		self.assertFalse(gle)

		# case 2 -- PR with cwip enabled, Asset with cwip disabled
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=200000.0, location="Test Location")
		frappe.db.set_value("Asset Category", "Computers", "enable_cwip_accounting", 0)
		asset = frappe.db.get_value("Asset", {"purchase_receipt": pr.name, "docstatus": 0}, "name")
		asset_doc = frappe.get_doc("Asset", asset)
		asset_doc.available_for_use_date = nowdate()
		asset_doc.calculate_depreciation = 0
		asset_doc.submit()
		gle = get_gl_entries("Asset", asset_doc.name)
		self.assertTrue(gle)

		# case 3 -- PI with cwip disabled, Asset with cwip enabled
		pi = make_purchase_invoice(
			item_code="Macbook Pro", qty=1, rate=200000.0, location="Test Location", update_stock=1
		)
		frappe.db.set_value("Asset Category", "Computers", "enable_cwip_accounting", 1)
		asset = frappe.db.get_value("Asset", {"purchase_invoice": pi.name, "docstatus": 0}, "name")
		asset_doc = frappe.get_doc("Asset", asset)
		asset_doc.available_for_use_date = nowdate()
		asset_doc.calculate_depreciation = 0
		asset_doc.submit()
		gle = get_gl_entries("Asset", asset_doc.name)
		self.assertFalse(gle)

		# case 4 -- PI with cwip enabled, Asset with cwip disabled
		pi = make_purchase_invoice(
			item_code="Macbook Pro", qty=1, rate=200000.0, location="Test Location", update_stock=1
		)
		frappe.db.set_value("Asset Category", "Computers", "enable_cwip_accounting", 0)
		asset = frappe.db.get_value("Asset", {"purchase_invoice": pi.name, "docstatus": 0}, "name")
		asset_doc = frappe.get_doc("Asset", asset)
		asset_doc.available_for_use_date = nowdate()
		asset_doc.calculate_depreciation = 0
		asset_doc.submit()
		gle = get_gl_entries("Asset", asset_doc.name)
		self.assertTrue(gle)

		frappe.db.set_value("Asset Category", "Computers", "enable_cwip_accounting", cwip)
		frappe.db.set_value("Asset Category Account", name, "capital_work_in_progress_account", cwip_acc)

	def test_partial_asset_sale(self):
		date = nowdate()
		purchase_date = add_months(get_first_day(date), -2)
		depreciation_start_date = get_last_day(add_months(date, -2))

		# create an asset
		asset = create_asset(
			item_code="Macbook Pro",
			asset_type="Existing Asset",
			calculate_depreciation=1,
			available_for_use_date=purchase_date,
			purchase_date=purchase_date,
			depreciation_start_date=depreciation_start_date,
			net_purchase_amount=1000000.0,
			purchase_amount=1000000.0,
			asset_quantity=10,
			total_number_of_depreciations=12,
			frequency_of_depreciation=1,
			submit=1,
		)
		asset_depr_schedule_before_sale = get_asset_depr_schedule_doc(asset.name, "Active")
		post_depreciation_entries(date)
		asset.reload()

		# check asset values before sale
		self.assertEqual(asset.asset_quantity, 10)
		self.assertEqual(asset.net_purchase_amount, 1000000)
		self.assertEqual(asset.status, "Partially Depreciated")
		self.assertEqual(
			asset_depr_schedule_before_sale.depreciation_schedule[0].get("depreciation_amount"), 83333.33
		)

		# make a partial sales against the asset
		si = make_sales_invoice(
			asset=asset.name, item_code="Macbook Pro", company="_Test Company", sell_qty=5
		)
		si.customer = "_Test Customer"
		si.due_date = date
		si.get("items")[0].rate = 25000
		si.insert()
		si.submit()

		asset.reload()
		asset_depr_schedule_after_sale = get_asset_depr_schedule_doc(asset.name, "Active")

		# check asset values after sales
		self.assertEqual(asset.asset_quantity, 5)
		self.assertEqual(asset.net_purchase_amount, 500000)
		self.assertEqual(asset.status, "Sold")
		self.assertEqual(
			asset_depr_schedule_after_sale.depreciation_schedule[0].get("depreciation_amount"), 41666.67
		)

	def test_asset_splitting_for_non_existing_asset(self):
		date = nowdate()
		purchase_date = add_months(get_first_day(date), -2)
		depreciation_start_date = get_last_day(add_months(date, -2))

		asset_qty = 10
		asset_rate = 100000.0
		asset_item = "Macbook Pro"
		asset_location = "Test Location"

		frappe.db.set_value("Item", asset_item, "is_grouped_asset", 1)
		other_item = create_fixed_asset_item("_Test Other Split Asset", is_grouped_asset=1)

		# Inward asset via Purchase Receipt
		pr = make_purchase_receipt(
			item_code="Macbook Pro",
			posting_date=purchase_date,
			qty=asset_qty,
			rate=asset_rate,
			location=asset_location,
			supplier="_Test Supplier",
			do_not_submit=True,
		)
		pr.append(
			"items",
			{"item_code": other_item.name, "qty": 5, "rate": asset_rate, "asset_location": asset_location},
		)
		pr.save()
		pr.submit()

		asset = frappe.db.get_value("Asset", {"purchase_receipt": pr.name, "item_code": asset_item}, "name")
		asset_doc = frappe.get_doc("Asset", asset)
		asset_doc.calculate_depreciation = 1
		asset_doc.available_for_use_date = purchase_date
		asset_doc.location = asset_location
		asset_doc.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 0,
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 12,
				"frequency_of_depreciation": 1,
				"depreciation_start_date": depreciation_start_date,
			},
		)
		asset_doc.submit()

		# check asset values before splitting
		asset_depr_schedule_before_splitting = get_asset_depr_schedule_doc(asset_doc.name, "Active")
		self.assertEqual(asset_doc.asset_quantity, 10)
		self.assertEqual(asset_doc.net_purchase_amount, 1000000)
		self.assertEqual(
			asset_depr_schedule_before_splitting.depreciation_schedule[0].get("depreciation_amount"), 83333.33
		)

		# initate asset split
		new_asset = split_asset(asset_doc.name, 5)
		asset_doc.reload()
		self.assertEqual(asset_doc.purchase_receipt_item, pr.items[0].name)
		self.assertEqual(new_asset.purchase_receipt_item, pr.items[0].name)
		asset_depr_schedule_after_sale = get_asset_depr_schedule_doc(asset_doc.name, "Active")
		new_asset_depr_schedule = get_asset_depr_schedule_doc(new_asset.name, "Active")

		# check asset values after splitting
		self.assertEqual(asset_doc.asset_quantity, 5)
		self.assertEqual(asset_doc.net_purchase_amount, 500000)
		self.assertEqual(
			asset_depr_schedule_after_sale.depreciation_schedule[0].get("depreciation_amount"), 41666.67
		)
		self.assertEqual(
			asset_depr_schedule_after_sale.depreciation_schedule[-1].accumulated_depreciation_amount, 500000
		)

		# check new asset values after splitting
		self.assertEqual(new_asset.asset_quantity, 5)
		self.assertEqual(new_asset.net_purchase_amount, 500000)
		self.assertEqual(
			new_asset_depr_schedule.depreciation_schedule[0].get("depreciation_amount"), 41666.66
		)
		self.assertEqual(
			new_asset_depr_schedule.depreciation_schedule[-1].accumulated_depreciation_amount, 500000
		)

		frappe.db.set_value("Item", asset_item, "is_grouped_asset", 0)

	def test_is_fully_depreciated_asset_status(self):
		asset = create_asset(item_code="Macbook Pro", do_not_save=1)
		asset.is_fully_depreciated = 1
		asset.save().submit()
		self.assertEqual(asset.status, "Fully Depreciated")

	def test_depreciation_accounts_is_set_for_depreciable_assets(self):
		accumulated_depreciation_account = get_default_account("_Test Company", ACCUMULATED_DEPRECIATION)
		depreciation_expense_account = get_default_account("_Test Company", DEPRECIATION_EXPENSE)
		set_default_account("_Test Company", ACCUMULATED_DEPRECIATION, "")
		set_default_account("_Test Company", DEPRECIATION_EXPENSE, "")
		asset_category_name = "Computers"
		asset_category_account = None
		if frappe.db.exists("Asset Category", asset_category_name):
			filters = {
				"parent": asset_category_name,
				"company_name": "_Test Company",
			}
			fieldname = [
				"name",
				"accumulated_depreciation_account",
				"depreciation_expense_account",
			]
			asset_category_account = frappe.db.get_value(
				"Asset Category Account",
				filters=filters,
				fieldname=fieldname,
				as_dict=True,
			)
			if asset_category_account and (
				asset_category_account.accumulated_depreciation_account
				or asset_category_account.depreciation_expense_account
			):
				frappe.db.set_value(
					"Asset Category Account",
					asset_category_account.name,
					{
						"accumulated_depreciation_account": "",
						"depreciation_expense_account": "",
					},
				)
		else:
			asset_category = frappe.new_doc("Asset Category")
			asset_category.asset_category_name = asset_category_name
			asset_category.append(
				"accounts",
				{
					"company_name": "_Test Company",
					"fixed_asset_account": "_Test Fixed Asset - _TC",
				},
			)
			asset_category.insert()
		try:
			asset = create_asset(asset_category=asset_category_name, calculate_depreciation=1, do_not_save=1)
			with self.assertRaises(frappe.ValidationError) as err:
				asset.save()

			self.assertIn(
				"Please set Depreciation related Accounts in Asset Category Computers or Company",
				str(err.exception),
			)
		finally:
			set_default_account("_Test Company", ACCUMULATED_DEPRECIATION, accumulated_depreciation_account)
			set_default_account("_Test Company", DEPRECIATION_EXPENSE, depreciation_expense_account)
			if asset_category_account:
				frappe.db.set_value(
					"Asset Category Account",
					asset_category_account.name,
					{
						"accumulated_depreciation_account": asset_category_account.accumulated_depreciation_account,
						"depreciation_expense_account": asset_category_account.depreciation_expense_account,
					},
				)

	def test_make_asset_movement_fences_each_asset(self):
		from erpnext.assets.doctype.asset.mapper import make_asset_movement

		asset = create_asset(item_code="Macbook Pro", company="_Test Company")

		def movement_kwargs(name):
			return {"assets": [{"name": name}]}

		outside = make_company_fenced_user(
			"asset-fenced@example.com", ["Accounts Manager"], "_Test Company 1"
		)
		with as_user(outside):
			assert_refused_for_names(
				self, make_asset_movement, movement_kwargs, [asset.name], caller_supplied=True
			)
		inside = make_company_fenced_user("asset-fenced@example.com", ["Accounts Manager"], "_Test Company")
		with as_user(inside):
			movement = make_asset_movement([{"name": asset.name}])
		self.assertEqual(movement["assets"][0]["asset"], asset.name)
		system_manager = make_fenced_user("asset-sm@example.com", ["System Manager"])
		with as_user(system_manager):
			self.assertEqual(make_asset_movement([{"name": asset.name}])["assets"][0]["asset"], asset.name)

	def test_get_values_from_purchase_doc_needs_read_on_the_purchase_doc(self):
		item = create_fixed_asset_item("_Test Manual Asset Permissions", auto_create_assets=0)
		pr = make_purchase_receipt(item_code=item.name, qty=1, rate=100000.0, location="Test Location")
		pi = make_purchase_invoice(item_code=item.name, qty=1, rate=100000.0)
		other_company_asset = create_asset(company="_Test Company 1")

		quality_manager = make_fenced_user("asset-qm@example.com", ["Quality Manager"])
		accounts_user = make_company_fenced_user("asset-au@example.com", ["Accounts User"], "_Test Company")
		for doctype, name in (("Purchase Receipt", pr.name), ("Purchase Invoice", pi.name)):
			for user in (quality_manager, "Guest"):
				with as_user(user):
					with self.assertRaises(frappe.PermissionError):
						get_values_from_purchase_doc(name, item.name, doctype)
			with as_user(accounts_user):
				values = get_values_from_purchase_doc(name, item.name, doctype)
				with self.assertRaises(frappe.PermissionError):
					get_values_from_purchase_doc(name, item.name, doctype, other_company_asset.name)
			self.assertEqual(values["company"], "_Test Company")
			self.assertEqual(values["asset_quantity"], 1)

	def test_disposal_credits_revalued_asset_value(self):
		from erpnext.assets.doctype.asset_value_adjustment.test_asset_value_adjustment import (
			make_asset_value_adjustment,
		)

		for new_value in (120000, 80000):
			asset = create_asset(purchase_date="2025-04-01", available_for_use_date="2025-04-01", submit=1)
			make_asset_value_adjustment(
				asset=asset.name, date="2025-06-15", current_asset_value=100000, new_asset_value=new_value
			).submit()

			scrap_asset(asset.name, "2025-09-01")
			asset.load_from_db()

			self.assertCountEqual(
				get_gl_entries("Journal Entry", asset.journal_entry_for_scrap),
				(
					("_Test Fixed Asset - _TC", 0.0, new_value),
					("_Test Gain/Loss on Asset Disposal - _TC", new_value, 0.0),
				),
			)

	def test_value_on_disposal_date_includes_value_adjustment(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.assets.doctype.asset.depreciation import (
			calculate_value_after_depreciation_on_disposal_date,
		)
		from erpnext.assets.doctype.asset_value_adjustment.test_asset_value_adjustment import (
			make_asset_value_adjustment,
		)

		asset = create_asset(
			net_purchase_amount=120000,
			purchase_amount=120000,
			calculate_depreciation=1,
			purchase_date="2026-04-01",
			available_for_use_date="2026-04-01",
			depreciation_start_date="2026-04-30",
			total_number_of_depreciations=12,
			frequency_of_depreciation=1,
			submit=1,
		)
		post_depreciation_entries(date="2026-08-31")
		make_asset_value_adjustment(
			asset=asset.name, date="2026-08-31", current_asset_value=70000, new_asset_value=84000
		).submit()

		self.assertEqual(calculate_value_after_depreciation_on_disposal_date(asset.name, "2026-09-15"), 78000)

		create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=50000, posting_date="2026-09-15"
		)
		asset.load_from_db()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 78000)

	def test_split_shares_value_adjustment(self):
		from erpnext.assets.doctype.asset.depreciation import get_gross_asset_value
		from erpnext.assets.doctype.asset_value_adjustment.test_asset_value_adjustment import (
			make_asset_value_adjustment,
		)

		for calculate_depreciation in (0, 1):
			asset = create_asset(
				calculate_depreciation=calculate_depreciation,
				asset_quantity=2,
				purchase_date="2025-04-01",
				available_for_use_date="2025-04-01",
				depreciation_start_date="2026-03-31",
				submit=1,
			)
			make_asset_value_adjustment(
				asset=asset.name, date="2025-06-15", current_asset_value=100000, new_asset_value=120000
			).submit()

			new_asset = split_asset(asset.name, 1)
			asset.load_from_db()

			self.assertEqual(get_gross_asset_value(asset), 60000)
			self.assertEqual(get_gross_asset_value(new_asset), 60000)
			if calculate_depreciation:
				continue

			scrap_asset(new_asset.name, "2025-09-01")
			new_asset.load_from_db()
			self.assertCountEqual(
				get_gl_entries("Journal Entry", new_asset.journal_entry_for_scrap),
				(
					("_Test Fixed Asset - _TC", 0.0, 60000.0),
					("_Test Gain/Loss on Asset Disposal - _TC", 60000.0, 0.0),
				),
			)

	def test_uneven_split_keeps_undepreciated_asset_submitted(self):
		from erpnext.assets.doctype.asset_value_adjustment.test_asset_value_adjustment import (
			make_asset_value_adjustment,
		)

		asset = create_asset(
			calculate_depreciation=1,
			asset_quantity=3,
			purchase_date="2025-04-01",
			available_for_use_date="2025-04-01",
			depreciation_start_date="2026-03-31",
			submit=1,
		)
		split_asset(asset.name, 1)
		asset.load_from_db()

		# the split stores 66,666.666666667 while the gross asset value rounds to 66,666.67
		self.assertEqual(asset.get_status(), "Submitted")

		asset = create_asset(
			calculate_depreciation=1,
			asset_quantity=3,
			purchase_date="2025-04-01",
			available_for_use_date="2025-04-01",
			depreciation_start_date="2026-03-31",
			submit=1,
		)
		make_asset_value_adjustment(
			asset=asset.name, date="2025-06-15", current_asset_value=100000, new_asset_value=100010
		).submit()
		new_asset = split_asset(asset.name, 2)
		new_asset.load_from_db()

		# the split value rounds to 66,673.33, but the rounded cost and unrounded adjustment add up to 66,673.34
		self.assertEqual(new_asset.get_status(), "Submitted")

	def test_value_adjustment_before_split_cannot_be_cancelled(self):
		from erpnext.assets.doctype.asset_value_adjustment.test_asset_value_adjustment import (
			make_asset_value_adjustment,
		)

		asset = create_asset(
			asset_quantity=2, purchase_date="2025-04-01", available_for_use_date="2025-04-01", submit=1
		)
		adjustment_before_split = make_asset_value_adjustment(
			asset=asset.name, date="2025-06-15", current_asset_value=100000, new_asset_value=120000
		)
		adjustment_before_split.submit()
		split_asset(asset.name, 1)

		adjustment_after_split = make_asset_value_adjustment(
			asset=asset.name, date="2025-07-15", current_asset_value=60000, new_asset_value=70000
		)
		adjustment_after_split.submit()

		self.assertRaises(frappe.ValidationError, adjustment_before_split.cancel)
		adjustment_after_split.cancel()
		asset.load_from_db()
		self.assertEqual(asset.value_adjustment_amount, 10000)

	def test_sold_status_survives_status_recompute(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		asset = create_monthly_depreciating_asset()
		post_depreciation_entries(date="2025-08-31")
		create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=50000, posting_date="2025-09-15"
		)

		self.assertRaises(frappe.ValidationError, restore_asset, asset.name)

		first_depreciation_entry = get_depr_schedule(asset.name, "Active")[0].journal_entry
		frappe.get_doc("Journal Entry", first_depreciation_entry).cancel()
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Sold")

	def test_sale_return_reverses_sale_gl(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		asset = create_monthly_depreciating_asset()
		post_depreciation_entries(date="2025-08-31")
		sale_args = {"item_code": "Macbook Pro", "asset": asset.name, "rate": 50000}
		sale = create_sales_invoice(qty=1, posting_date="2025-09-15", **sale_args)
		sale_return = create_sales_invoice(
			qty=-1, posting_date="2025-09-20", is_return=1, return_against=sale.name, **sale_args
		)

		self.assertCountEqual(
			get_gl_entries("Sales Invoice", sale_return.name),
			[
				(account, credit, debit)
				for account, debit, credit in get_gl_entries("Sales Invoice", sale.name)
			],
		)

	def test_return_cancel_refused_after_depreciation_past_sale_date(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		asset = create_monthly_depreciating_asset(net_purchase_amount=120000, purchase_amount=120000)
		post_depreciation_entries(date="2025-07-31")
		sale_args = {"item_code": "Macbook Pro", "asset": asset.name, "rate": 50000}
		sale = create_sales_invoice(qty=1, posting_date="2025-08-15", **sale_args)
		sale_return = create_sales_invoice(
			qty=-1, posting_date="2025-08-20", is_return=1, return_against=sale.name, **sale_args
		)

		post_depreciation_entries(date="2025-09-30")
		self.assertRaises(frappe.ValidationError, sale_return.cancel)

		for row in reversed(get_depr_schedule(asset.name, "Active")):
			if row.journal_entry and getdate(row.schedule_date) > getdate("2025-08-15"):
				frappe.get_doc("Journal Entry", row.journal_entry).cancel()

		sale_return.reload()
		sale_return.cancel()
		asset.load_from_db()
		self.assertEqual((asset.status, getdate(asset.disposal_date)), ("Sold", getdate("2025-08-15")))
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 75161.29)

	def test_sale_and_return_gl_unchanged_on_repost(self):
		from erpnext.accounts.doctype.repost_accounting_ledger.test_repost_accounting_ledger import (
			update_repost_settings,
		)
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		asset = create_monthly_depreciating_asset()
		post_depreciation_entries(date="2025-08-31")
		sale_args = {"item_code": "Macbook Pro", "asset": asset.name, "rate": 50000}
		sale = create_sales_invoice(qty=1, posting_date="2025-09-15", **sale_args)
		sale_return = create_sales_invoice(
			qty=-1, posting_date="2025-09-20", is_return=1, return_against=sale.name, **sale_args
		)
		# the restored asset depreciates further, so its current values differ from the sale's
		post_depreciation_entries(date="2025-10-31")
		posted_entries = {
			name: get_gl_entries("Sales Invoice", name) for name in (sale.name, sale_return.name)
		}

		update_repost_settings()
		repost = frappe.new_doc("Repost Accounting Ledger")
		repost.company = sale.company
		repost.delete_cancelled_entries = 1
		for name in posted_entries:
			repost.append("vouchers", {"voucher_type": "Sales Invoice", "voucher_no": name})
		repost.submit()

		self.assertEqual(frappe.db.get_value(repost.doctype, repost.name, "status"), "Completed")
		for name, entries in posted_entries.items():
			self.assertCountEqual(get_gl_entries("Sales Invoice", name), entries)

	def test_split_asset_validations(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		asset = create_asset(asset_quantity=2, submit=1)
		self.assertRaises(frappe.ValidationError, split_asset, asset.name, -3)
		self.assertRaises(frappe.ValidationError, split_asset, asset.name, 0)

		create_sales_invoice(item_code="Macbook Pro", asset=asset.name, qty=2, rate=60000)
		self.assertRaises(frappe.ValidationError, split_asset, asset.name, 1)

	def test_opening_accumulated_depreciation_without_depreciation(self):
		asset = create_asset(opening_accumulated_depreciation=150000, do_not_save=1)
		self.assertRaises(frappe.ValidationError, asset.save)

		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=100000.0, location="Test Location")
		asset = frappe.get_doc("Asset", {"purchase_receipt": pr.name})
		asset.opening_accumulated_depreciation = 30000
		asset.save()

		self.assertEqual(asset.opening_accumulated_depreciation, 0)
		self.assertEqual(asset.value_after_depreciation, 100000)

	def test_asset_category_with_other_company_accounts_is_usable(self):
		from erpnext.assets.doctype.asset.asset import get_item_details

		category = create_shared_asset_category()
		item = create_fixed_asset_item("_Test Shared Category Asset", asset_category=category)

		accounts_user = make_company_fenced_user("asset-au@example.com", ["Accounts User"], "_Test Company")
		with as_user(accounts_user):
			self.assertEqual(len(get_item_details(item.name, category, 1000)), 1)

		category_fenced_user = make_fenced_user(
			"asset-category-au@example.com", ["Accounts User"], [("Asset Category", "Computers")]
		)
		stock_user = make_fenced_user("asset-stock-user@example.com", ["Stock User"])
		for user in (category_fenced_user, stock_user):
			with as_user(user):
				self.assertRaises(frappe.PermissionError, get_item_details, item.name, category, 1000)

		# saving an asset checks the category the item fills in, as the API does
		for user, allowed in ((accounts_user, True), (category_fenced_user, False)):
			asset = create_asset(item_code=item.name, do_not_save=1)
			asset.asset_category = None
			with as_user(user):
				if allowed:
					asset.insert()
				else:
					self.assertRaises(frappe.PermissionError, asset.insert)

		# a Purchase Receipt auto-creating the asset fills its finance books this way
		asset = frappe.new_doc("Asset")
		asset.update({"item_code": item.name, "asset_category": category, "net_purchase_amount": 1000})
		with as_user(stock_user):
			asset.set_missing_values()
		self.assertEqual(len(asset.finance_books), 1)

	def test_asset_mappers_need_asset_read_permission(self):
		from erpnext.assets.doctype.asset.depreciation import get_value_after_depreciation_on_disposal_date
		from erpnext.assets.doctype.asset.mapper import make_journal_entry

		asset = create_asset(submit=1)
		stock_user = make_fenced_user("asset-stock-user@example.com", ["Stock User"])
		with as_user(stock_user):
			for method, args in (
				(get_value_after_depreciation_on_disposal_date, (asset.name, nowdate())),
				(make_journal_entry, (asset.name,)),
			):
				self.assertRaises(frappe.PermissionError, method, *args)

	def test_scrap_asset_needs_journal_entry_permission(self):
		asset = create_asset(submit=1)
		quality_manager = make_fenced_user("asset-qm@example.com", ["Quality Manager"])
		with as_user(quality_manager):
			self.assertRaises(frappe.PermissionError, scrap_asset, asset.name)

		self.assertFalse(frappe.db.get_value("Asset", asset.name, "journal_entry_for_scrap"))

	def test_accounts_user_can_submit_and_cancel_asset_with_receipt_movement(self):
		from erpnext.assets.doctype.asset_movement.test_asset_movement import create_asset_movement

		accounts_user = make_fenced_user("asset-au@example.com", ["Accounts User"])
		with as_user(accounts_user):
			asset = create_asset(submit=1)
			movement = frappe.db.get_value("Asset Movement Item", {"asset": asset.name}, "parent")
			self.assertEqual(frappe.db.get_value("Asset Movement", movement, "docstatus"), 1)

			asset.cancel()

		self.assertEqual(frappe.db.get_value("Asset", asset.name, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("Asset Movement", movement, "docstatus"), 2)

		# movements made by a user still need Asset Movement rights: a Receipt shared with
		# another asset, and a Transfer of this asset alone
		for purpose, shared in (("Receipt", True), ("Transfer", False)):
			asset, other_asset = create_asset(submit=1), create_asset(submit=1)
			moved_assets = [asset.name, other_asset.name] if shared else [asset.name]
			movement = create_asset_movement(
				purpose=purpose,
				company="_Test Company",
				assets=[{"asset": name, "target_location": "Test Location 2"} for name in moved_assets],
			)
			asset.reload()
			with as_user(accounts_user):
				self.assertRaises(frappe.PermissionError, asset.cancel)

			self.assertEqual(frappe.db.get_value("Asset Movement", movement.name, "docstatus"), 1, purpose)
			for name in moved_assets:
				self.assertEqual(frappe.db.get_value("Asset", name, "location"), "Test Location 2", purpose)

	def test_cwip_asset_is_capitalised_after_a_missed_daily_run(self):
		from erpnext.assets.doctype.asset.asset import make_post_gl_entry

		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=5000, location="Test Location")
		asset = frappe.get_doc("Asset", {"purchase_receipt": pr.name})
		asset.available_for_use_date = add_days(nowdate(), 5)
		asset.submit()
		self.assertFalse(asset.booked_fixed_asset)

		# the available-for-use date has passed without a daily run on that date
		asset.db_set("available_for_use_date", add_days(nowdate(), -1))
		make_post_gl_entry()

		self.assertTrue(frappe.db.get_value("Asset", asset.name, "booked_fixed_asset"))

	def test_cwip_daily_run_continues_after_a_failing_asset(self):
		from unittest.mock import patch

		from erpnext.assets.doctype.asset.asset import Asset, make_post_gl_entry

		assets = []
		for _i in range(2):
			pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=5000, location="Test Location")
			asset = frappe.get_doc("Asset", {"purchase_receipt": pr.name})
			asset.available_for_use_date = add_days(nowdate(), 5)
			asset.submit()
			asset.db_set("available_for_use_date", add_days(nowdate(), -1))
			assets.append(asset.name)

		original_make_gl_entries = Asset.make_gl_entries

		def fail_for_first_asset(doc):
			if doc.name == assets[0]:
				raise frappe.ValidationError("Posting date is in a closed accounting period")
			return original_make_gl_entries(doc)

		# Error Logs are not rolled back between tests, so only count the ones logged here
		started = now()
		with patch.object(Asset, "make_gl_entries", fail_for_first_asset):
			make_post_gl_entry()

		self.assertFalse(frappe.db.get_value("Asset", assets[0], "booked_fixed_asset"))
		self.assertTrue(frappe.db.get_value("Asset", assets[1], "booked_fixed_asset"))
		self.assertTrue(
			get_log_db().exists("Error Log", {"reference_name": assets[0], "creation": [">=", started]})
		)

	def test_value_after_depreciation_is_stored_for_draft(self):
		for calculate_depreciation in (0, 1):
			draft_asset = create_asset(
				calculate_depreciation=calculate_depreciation,
				opening_accumulated_depreciation=10000,
				opening_number_of_booked_depreciations=1,
				depreciation_start_date="2025-04-30",
			)
			frappe.get_doc("Asset", draft_asset.name).submit()

			self.assertEqual(
				frappe.db.get_value("Asset", draft_asset.name, "value_after_depreciation"), 90000
			)

	def test_asset_sale_validations(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		draft_asset = create_asset()
		self.assertRaises(
			frappe.ValidationError,
			create_sales_invoice,
			item_code="Macbook Pro",
			asset=draft_asset.name,
			qty=1,
			rate=50000,
		)

		depreciated_asset = create_monthly_depreciating_asset()
		post_depreciation_entries(date="2025-09-30")
		self.assertRaises(
			frappe.ValidationError,
			create_sales_invoice,
			item_code="Macbook Pro",
			asset=depreciated_asset.name,
			qty=1,
			rate=80000,
			posting_date="2025-06-15",
		)

	def make_asset_purchase(self, doctype, items):
		make_purchase = make_purchase_receipt if doctype == "Purchase Receipt" else make_purchase_invoice
		purchase_doc = make_purchase(
			item_code=items[0][0],
			qty=items[0][1],
			rate=items[0][2],
			location="Test Location",
			update_stock=1,
			do_not_save=True,
		)
		for item_code, qty, rate in items[1:]:
			purchase_doc.append(
				"items", {"item_code": item_code, "qty": qty, "rate": rate, "asset_location": "Test Location"}
			)
		purchase_doc.insert()
		purchase_doc.submit()
		return purchase_doc


class TestDepreciationMethods(AssetSetup):
	def setUp(self):
		frappe.db.set_single_value("System Settings", "float_precision", 2)

	def test_schedule_for_straight_line_method(self):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2030-01-01",
			purchase_date="2030-01-01",
			expected_value_after_useful_life=10000,
			depreciation_start_date="2030-12-31",
			total_number_of_depreciations=3,
			frequency_of_depreciation=12,
		)

		self.assertEqual(asset.status, "Draft")
		expected_schedules = [
			["2030-12-31", 30000.00, 30000.00],
			["2031-12-31", 30000.00, 60000.00],
			["2032-12-31", 30000.00, 90000.00],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]

		self.assertEqual(schedules, expected_schedules)

	def test_schedule_for_straight_line_method_with_daily_prorata_based(
		self,
	):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2023-01-01",
			purchase_date="2023-01-01",
			net_purchase_amount=12000,
			depreciation_start_date="2023-01-31",
			total_number_of_depreciations=12,
			frequency_of_depreciation=1,
			daily_prorata_based=1,
		)

		expected_schedules = [
			["2023-01-31", 1019.18, 1019.18],
			["2023-02-28", 920.55, 1939.73],
			["2023-03-31", 1019.18, 2958.91],
			["2023-04-30", 986.3, 3945.21],
			["2023-05-31", 1019.18, 4964.39],
			["2023-06-30", 986.3, 5950.69],
			["2023-07-31", 1019.18, 6969.87],
			["2023-08-31", 1019.18, 7989.05],
			["2023-09-30", 986.3, 8975.35],
			["2023-10-31", 1019.18, 9994.53],
			["2023-11-30", 986.3, 10980.83],
			["2023-12-31", 1019.17, 12000.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]
		self.assertEqual(schedules, expected_schedules)

	def test_schedule_for_straight_line_method_for_existing_asset(self):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2030-06-06",
			asset_type="Existing Asset",
			opening_number_of_booked_depreciations=2,
			opening_accumulated_depreciation=47178.08,
			expected_value_after_useful_life=10000,
			depreciation_start_date="2032-12-31",
			total_number_of_depreciations=3,
			frequency_of_depreciation=12,
		)

		self.assertEqual(asset.status, "Draft")
		expected_schedules = [["2032-12-31", 30000.0, 77178.08], ["2033-06-06", 12821.92, 90000.0]]
		schedules = [
			[cstr(d.schedule_date), flt(d.depreciation_amount, 2), d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]

		self.assertEqual(schedules, expected_schedules)

		mid_month_asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2030-01-20",
			purchase_date="2030-01-20",
			asset_type="Existing Asset",
			net_purchase_amount=14000,
			purchase_amount=14000,
			opening_number_of_booked_depreciations=11,
			opening_accumulated_depreciation=11000,
			depreciation_start_date="2030-12-15",
			total_number_of_depreciations=14,
			frequency_of_depreciation=1,
		)

		schedules = get_depr_schedule(mid_month_asset.name, "Draft")
		self.assertEqual(cstr(schedules[0].schedule_date), "2030-12-15")
		self.assertEqual(flt(schedules[-1].accumulated_depreciation_amount, 2), 14000.0)

	def test_schedule_for_double_declining_method(self):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2030-01-01",
			purchase_date="2030-01-01",
			depreciation_method="Double Declining Balance",
			expected_value_after_useful_life=10000,
			depreciation_start_date="2030-12-31",
			total_number_of_depreciations=3,
			frequency_of_depreciation=12,
		)

		self.assertEqual(asset.status, "Draft")
		self.assertEqual(
			frappe.db.get_value("Asset Finance Book", asset.finance_books[0].name, "rate_of_depreciation"),
			66.67,
		)

		expected_schedules = [
			["2030-12-31", 66670.0, 66670.0],
			["2031-12-31", 22221.11, 88891.11],
			["2032-12-31", 1108.89, 90000.0],
		]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]

		self.assertEqual(schedules, expected_schedules)

	def test_schedule_for_double_declining_method_for_existing_asset(self):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2030-01-01",
			asset_type="Existing Asset",
			depreciation_method="Double Declining Balance",
			opening_number_of_booked_depreciations=1,
			opening_accumulated_depreciation=50000,
			expected_value_after_useful_life=10000,
			depreciation_start_date="2031-12-31",
			total_number_of_depreciations=3,
			frequency_of_depreciation=12,
		)

		self.assertEqual(asset.status, "Draft")

		expected_schedules = [["2031-12-31", 33335.0, 83335.0], ["2032-12-31", 6665.0, 90000.0]]

		schedules = [
			[cstr(d.schedule_date), d.depreciation_amount, d.accumulated_depreciation_amount]
			for d in get_depr_schedule(asset.name, "Draft")
		]

		self.assertEqual(schedules, expected_schedules)

	def test_schedule_for_prorated_straight_line_method(self):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2030-01-30",
			purchase_date="2030-01-30",
			depreciation_method="Straight Line",
			expected_value_after_useful_life=10000,
			depreciation_start_date="2030-12-31",
			total_number_of_depreciations=3,
			frequency_of_depreciation=12,
		)

		expected_schedules = [
			["2030-12-31", 27616.44, 27616.44],
			["2031-12-31", 30000.0, 57616.44],
			["2032-12-31", 30000.0, 87616.44],
			["2033-01-30", 2383.56, 90000.0],
		]

		schedules = [
			[
				cstr(d.schedule_date),
				flt(d.depreciation_amount, 2),
				flt(d.accumulated_depreciation_amount, 2),
			]
			for d in get_depr_schedule(asset.name, "Draft")
		]

		self.assertEqual(schedules, expected_schedules)

		mid_month_asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2030-01-01",
			purchase_date="2030-01-01",
			net_purchase_amount=93000,
			purchase_amount=93000,
			depreciation_start_date="2030-01-15",
			total_number_of_depreciations=3,
			frequency_of_depreciation=1,
		)

		expected_schedules = [
			["2030-01-15", 15000.0, 15000.0],
			["2030-02-15", 31000.0, 46000.0],
			["2030-03-15", 31000.0, 77000.0],
			["2030-04-01", 16000.0, 93000.0],
		]

		schedules = [
			[cstr(d.schedule_date), flt(d.depreciation_amount, 2), flt(d.accumulated_depreciation_amount, 2)]
			for d in get_depr_schedule(mid_month_asset.name, "Draft")
		]

		self.assertEqual(schedules, expected_schedules)

	# WDV: Written Down Value method
	def test_depreciation_entry_for_wdv_without_pro_rata(self):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2030-01-01",
			purchase_date="2030-01-01",
			depreciation_method="Written Down Value",
			expected_value_after_useful_life=12500,
			depreciation_start_date="2030-12-31",
			total_number_of_depreciations=3,
			frequency_of_depreciation=12,
		)

		self.assertEqual(
			frappe.db.get_value("Asset Finance Book", asset.finance_books[0].name, "rate_of_depreciation"),
			50.0,
		)

		expected_schedules = [
			["2030-12-31", 50000.0, 50000.0],
			["2031-12-31", 25000.0, 75000.0],
			["2032-12-31", 12500.0, 87500.0],
		]

		schedules = [
			[
				cstr(d.schedule_date),
				flt(d.depreciation_amount, 2),
				flt(d.accumulated_depreciation_amount, 2),
			]
			for d in get_depr_schedule(asset.name, "Draft")
		]

		self.assertEqual(schedules, expected_schedules)

	# WDV: Written Down Value method
	def test_pro_rata_depreciation_entry_for_wdv(self):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2030-06-06",
			purchase_date="2030-01-01",
			depreciation_method="Written Down Value",
			expected_value_after_useful_life=12500,
			depreciation_start_date="2030-12-31",
			total_number_of_depreciations=3,
			frequency_of_depreciation=12,
		)

		self.assertEqual(asset.finance_books[0].rate_of_depreciation, 50.0)

		expected_schedules = [
			["2030-12-31", 28630.14, 28630.14],
			["2031-12-31", 35684.93, 64315.07],
			["2032-12-31", 17842.46, 82157.53],
			["2033-06-06", 5342.47, 87500.00],
		]

		schedules = [
			[
				cstr(d.schedule_date),
				flt(d.depreciation_amount, 2),
				flt(d.accumulated_depreciation_amount, 2),
			]
			for d in get_depr_schedule(asset.name, "Draft")
		]

		self.assertEqual(schedules, expected_schedules)

	def test_monthly_depreciation_by_wdv_method(self):
		asset = create_asset(
			calculate_depreciation=1,
			available_for_use_date="2022-02-15",
			purchase_date="2022-02-15",
			depreciation_method="Written Down Value",
			net_purchase_amount=10000,
			expected_value_after_useful_life=5000,
			depreciation_start_date="2022-02-28",
			total_number_of_depreciations=5,
			frequency_of_depreciation=1,
		)

		expected_schedules = [
			["2022-02-28", 337.71, 337.71],
			["2022-03-31", 675.42, 1013.13],
			["2022-04-30", 675.42, 1688.55],
			["2022-05-31", 675.42, 2363.97],
			["2022-06-30", 675.42, 3039.39],
			["2022-07-15", 1960.61, 5000.0],
		]

		schedules = [
			[
				cstr(d.schedule_date),
				flt(d.depreciation_amount, 2),
				flt(d.accumulated_depreciation_amount, 2),
			]
			for d in get_depr_schedule(asset.name, "Draft")
		]
		self.assertEqual(schedules, expected_schedules)


class TestDepreciationBasics(AssetSetup):
	def test_depreciation_without_pro_rata(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date=getdate("2019-12-31"),
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			depreciation_start_date=getdate("2020-12-31"),
			submit=1,
		)

		expected_values = [
			["2020-12-31", 30000, 30000],
			["2021-12-31", 30000, 60000],
			["2022-12-31", 30000, 90000],
		]

		for i, schedule in enumerate(get_depr_schedule(asset.name, "Active")):
			self.assertEqual(getdate(expected_values[i][0]), schedule.schedule_date)
			self.assertEqual(expected_values[i][1], schedule.depreciation_amount)
			self.assertEqual(expected_values[i][2], schedule.accumulated_depreciation_amount)

	def test_depreciation_with_pro_rata(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date=getdate("2020-01-01"),
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			depreciation_start_date=getdate("2020-07-01"),
			submit=1,
		)

		expected_values = [
			["2020-07-01", 15000, 15000],
			["2021-07-01", 30000, 45000],
			["2022-07-01", 30000, 75000],
			["2023-01-01", 15000, 90000],
		]

		for i, schedule in enumerate(get_depr_schedule(asset.name, "Active")):
			self.assertEqual(getdate(expected_values[i][0]), schedule.schedule_date)
			self.assertEqual(expected_values[i][1], schedule.depreciation_amount)
			self.assertEqual(expected_values[i][2], schedule.accumulated_depreciation_amount)

	def test_get_depreciation_amount(self):
		"""Tests if get_depreciation_amount() returns the right value."""
		asset = create_asset(item_code="Macbook Pro", available_for_use_date="2019-12-31")

		asset.calculate_depreciation = 1
		asset.append(
			"finance_books",
			{
				"depreciation_method": "Straight Line",
				"frequency_of_depreciation": 12,
				"total_number_of_depreciations": 3,
				"expected_value_after_useful_life": 10000,
				"depreciation_start_date": "2020-12-31",
			},
		)
		asset.submit()

		asset_depr_schedule_doc = get_asset_depr_schedule_doc(asset.name, "Active")
		asset_depr_schedule_doc.asset_doc = asset
		asset_depr_schedule_doc.get_finance_book_row()
		asset_depr_schedule_doc.fetch_asset_details()
		asset_depr_schedule_doc.clear()
		asset_depr_schedule_doc._check_is_pro_rata()
		asset_depr_schedule_doc.initialize_variables()

		depreciation_amount = asset_depr_schedule_doc.get_depreciation_amount(0)
		self.assertEqual(depreciation_amount, 30000)

	def test_make_depr_schedule(self):
		"""Tests if make_depr_schedule() returns the right values."""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			depreciation_method="Straight Line",
			frequency_of_depreciation=12,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			depreciation_start_date="2020-12-31",
		)

		expected_values = [["2020-12-31", 30000.0], ["2021-12-31", 30000.0], ["2022-12-31", 30000.0]]

		for i, schedule in enumerate(get_depr_schedule(asset.name, "Draft")):
			self.assertEqual(getdate(expected_values[i][0]), schedule.schedule_date)
			self.assertEqual(expected_values[i][1], schedule.depreciation_amount)

	def test_set_accumulated_depreciation(self):
		"""Tests if set_accumulated_depreciation() returns the right values."""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			depreciation_method="Straight Line",
			frequency_of_depreciation=12,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			depreciation_start_date="2020-12-31",
		)

		expected_values = [30000.0, 60000.0, 90000.0]

		for i, schedule in enumerate(get_depr_schedule(asset.name, "Draft")):
			self.assertEqual(expected_values[i], schedule.accumulated_depreciation_amount)

	def test_check_is_pro_rata(self):
		"""Tests if check_is_pro_rata() returns the right value(i.e. checks if has_pro_rata is accurate)."""

		asset = create_asset(item_code="Macbook Pro", available_for_use_date="2019-12-31")

		asset.calculate_depreciation = 1
		asset.append(
			"finance_books",
			{
				"depreciation_method": "Straight Line",
				"frequency_of_depreciation": 12,
				"total_number_of_depreciations": 3,
				"expected_value_after_useful_life": 10000,
				"depreciation_start_date": "2020-12-31",
			},
		)
		asset.save()

		depr_schedule_doc = get_asset_depr_schedule_doc(asset.name, "Draft")
		depr_schedule_doc.asset_doc = asset
		depr_schedule_doc.get_finance_book_row()
		depr_schedule_doc.fetch_asset_details()
		depr_schedule_doc._check_is_pro_rata()

		self.assertFalse(depr_schedule_doc.has_pro_rata)

		asset.finance_books = []
		asset.append(
			"finance_books",
			{
				"depreciation_method": "Straight Line",
				"frequency_of_depreciation": 12,
				"total_number_of_depreciations": 3,
				"expected_value_after_useful_life": 10000,
				"depreciation_start_date": "2020-07-01",
			},
		)
		asset.save()

		depr_schedule_doc = get_asset_depr_schedule_doc(asset.name, "Draft")
		depr_schedule_doc.asset_doc = asset
		depr_schedule_doc.get_finance_book_row()
		depr_schedule_doc.fetch_asset_details()
		depr_schedule_doc._check_is_pro_rata()

		self.assertTrue(depr_schedule_doc.has_pro_rata)

	def test_expected_value_after_useful_life_greater_than_purchase_amount(self):
		"""Tests if an error is raised when expected_value_after_useful_life(110,000) > net_purchase_amount(100,000)."""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			total_number_of_depreciations=3,
			expected_value_after_useful_life=110000,
			depreciation_start_date="2020-07-01",
			do_not_save=1,
		)

		self.assertRaises(frappe.ValidationError, asset.save)

	def test_depreciation_start_date(self):
		"""Tests if an error is raised when neither depreciation_start_date nor available_for_use_date are specified."""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=110000,
			do_not_save=1,
		)

		self.assertRaises(frappe.ValidationError, asset.save)

	def test_opening_accumulated_depreciation(self):
		"""Tests if an error is raised when opening_accumulated_depreciation > (net_purchase_amount - expected_value_after_useful_life)."""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			depreciation_start_date="2020-07-01",
			opening_accumulated_depreciation=100000,
			do_not_save=1,
		)

		self.assertRaises(frappe.ValidationError, asset.save)

	def test_opening_booked_depreciations(self):
		"""Tests if an error is raised when opening_number_of_booked_depreciations is not specified when opening_accumulated_depreciation is."""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			depreciation_start_date="2020-07-01",
			opening_accumulated_depreciation=10000,
			do_not_save=1,
		)

		self.assertRaises(frappe.ValidationError, asset.save)

	def test_number_of_depreciations(self):
		"""Tests if an error is raised when opening_number_of_booked_depreciations >= total_number_of_depreciations."""

		# opening_number_of_booked_depreciations > total_number_of_depreciations
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			depreciation_start_date="2020-07-01",
			opening_accumulated_depreciation=10000,
			opening_number_of_booked_depreciations=5,
			do_not_save=1,
		)

		self.assertRaises(frappe.ValidationError, asset.save)

		# opening_number_of_booked_depreciations = total_number_of_depreciations
		asset_2 = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			total_number_of_depreciations=5,
			expected_value_after_useful_life=10000,
			depreciation_start_date="2020-07-01",
			opening_accumulated_depreciation=10000,
			opening_number_of_booked_depreciations=5,
			do_not_save=1,
		)

		self.assertRaises(frappe.ValidationError, asset_2.save)

	def test_depreciation_start_date_is_before_purchase_date(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			depreciation_start_date="2014-07-01",
			do_not_save=1,
		)

		self.assertRaises(frappe.ValidationError, asset.save)

	def test_depreciation_start_date_against_available_for_use_date(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			depreciation_start_date="2018-07-01",
			do_not_save=1,
		)

		self.assertRaises(frappe.ValidationError, asset.save)

		# more than one period after it would stretch the asset's life
		asset.finance_books[0].depreciation_start_date = "2021-06-30"
		self.assertRaises(frappe.ValidationError, asset.save)

		asset.finance_books[0].depreciation_start_date = "2020-12-31"
		asset.save()

	def test_finance_books_are_present_if_calculate_depreciation_is_enabled(self):
		asset = create_asset(item_code="Macbook Pro", do_not_save=1)
		asset.calculate_depreciation = 1

		self.assertRaises(frappe.ValidationError, asset.save)

	def test_depreciation_ignores_dimension_defaults_of_other_companies(self):
		"""A dimension default that is mandatory for another company must not be stamped on this
		company's depreciation entry, or every scheduled posting fails company validation."""
		other_company_department = set_mandatory_dimension_default_for_other_company()

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			depreciation_start_date="2020-12-31",
			frequency_of_depreciation=12,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			submit=1,
		)

		post_depreciation_entries(date="2021-06-01")
		asset.load_from_db()

		journal_entry = get_depr_schedule(asset.name, "Active")[0].journal_entry
		self.assertNotEqual(asset.depr_entry_posting_status, "Failed")
		self.assertTrue(journal_entry)
		departments = frappe.get_all("Journal Entry Account", {"parent": journal_entry}, pluck="department")
		self.assertNotIn(other_company_department, departments)

	def test_post_depreciation_entries(self):
		"""Tests if post_depreciation_entries() works as expected."""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			depreciation_start_date="2020-12-31",
			frequency_of_depreciation=12,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			submit=1,
		)
		frappe.db.set_value("Company", "_Test Company", "accounts_frozen_till_date", "2020-12-31")

		post_depreciation_entries(date="2022-06-01")
		asset.load_from_db()

		depr_schedule = get_depr_schedule(asset.name, "Active")

		# the frozen row is skipped and the later row still posts
		self.assertNotEqual(asset.depr_entry_posting_status, "Failed")
		self.assertFalse(depr_schedule[0].journal_entry)
		self.assertTrue(depr_schedule[1].journal_entry)
		self.assertFalse(depr_schedule[2].journal_entry)

	def test_depr_schedule_link_matches_at_currency_precision(self):
		"""A Depreciation Schedule row whose amount carries more decimals than the
		company currency (e.g. 25701.202 vs a JE debit of 25701.20) must still be
		matched and stamped with the Journal Entry. Comparing at exact float
		equality left the link NULL, so the scheduler treated the row as unposted
		and created a duplicate Journal Entry on every run. Regression test for
		AssetService.update_journal_entry_link_on_depr_schedule()."""
		from unittest.mock import MagicMock, patch

		from erpnext.accounts.doctype.journal_entry.services import asset_service as asset_service_module
		from erpnext.accounts.doctype.journal_entry.services.asset_service import AssetService

		posting_date = getdate("2021-06-01")
		je = frappe._dict(name="JE-DEPR-TEST", finance_book=None, posting_date=posting_date)
		service = AssetService(je)

		# JE debit is stored at company currency precision (2 dp)...
		je_row = MagicMock()
		je_row.debit = 25701.20
		je_row.precision.return_value = 2

		# ...while the schedule row amount carries a third decimal.
		schedule_row = frappe._dict(
			name="DS-ROW-1",
			schedule_date=posting_date,
			journal_entry=None,
			depreciation_amount=25701.202,
		)
		asset = frappe._dict(name="ASSET-TEST")

		with (
			patch.object(asset_service_module, "get_depr_schedule", return_value=[schedule_row]),
			patch.object(frappe.db, "set_value") as mock_set_value,
		):
			service.update_journal_entry_link_on_depr_schedule(asset, je_row)

		mock_set_value.assert_called_once_with(
			"Depreciation Schedule", "DS-ROW-1", "journal_entry", "JE-DEPR-TEST"
		)

	def test_depr_entry_posting_when_depr_expense_account_is_an_expense_account(self):
		"""Tests if the Depreciation Expense Account gets debited and the Accumulated Depreciation Account gets credited when the former's an Expense Account."""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			depreciation_start_date="2020-12-31",
			frequency_of_depreciation=12,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			submit=1,
		)

		post_depreciation_entries(date="2021-06-01")
		asset.load_from_db()

		je = frappe.get_doc("Journal Entry", get_depr_schedule(asset.name, "Active")[0].journal_entry)
		accounting_entries = [
			{"account": entry.account, "debit": entry.debit, "credit": entry.credit} for entry in je.accounts
		]

		for entry in accounting_entries:
			if entry["account"] == "_Test Depreciations - _TC":
				self.assertTrue(entry["debit"])
				self.assertFalse(entry["credit"])
			else:
				self.assertTrue(entry["credit"])
				self.assertFalse(entry["debit"])

	def test_depr_entry_posting_when_depr_expense_account_is_an_income_account(self):
		depr_expense_account = frappe.get_doc("Account", "_Test Depreciations - _TC")
		depr_expense_account.root_type = "Income"
		depr_expense_account.parent_account = "Income - _TC"
		depr_expense_account.save()

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			depreciation_start_date="2020-12-31",
			frequency_of_depreciation=12,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			submit=1,
		)

		jv = make_journal_entry(
			"_Test Depreciations - _TC",
			"_Test Accumulated Depreciations - _TC",
			100,
			posting_date="2020-01-15",
			save=False,
		)
		for d in jv.accounts:
			d.reference_type = "Asset"
			d.reference_name = asset.name
		jv.voucher_type = "Depreciation Entry"

		with self.assertRaises(frappe.ValidationError):
			jv.insert()

	def test_clear_depr_schedule(self):
		"""Tests if clear_depr_schedule() works as expected."""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			depreciation_start_date="2020-12-31",
			frequency_of_depreciation=12,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			submit=1,
		)

		post_depreciation_entries(date="2021-06-01")
		asset.load_from_db()

		asset_depr_schedule_doc = get_asset_depr_schedule_doc(asset.name, "Active")

		asset_depr_schedule_doc.clear()

		self.assertEqual(len(asset_depr_schedule_doc.get("depreciation_schedule")), 1)

	def test_clear_depr_schedule_for_multiple_finance_books(self):
		asset = create_asset(item_code="Macbook Pro", available_for_use_date="2019-12-31", do_not_save=1)

		asset.calculate_depreciation = 1
		asset.append(
			"finance_books",
			{
				"finance_book": "Test Finance Book 1",
				"depreciation_method": "Straight Line",
				"frequency_of_depreciation": 1,
				"total_number_of_depreciations": 3,
				"expected_value_after_useful_life": 10000,
				"depreciation_start_date": "2020-01-31",
			},
		)
		asset.append(
			"finance_books",
			{
				"finance_book": "Test Finance Book 2",
				"depreciation_method": "Straight Line",
				"frequency_of_depreciation": 1,
				"total_number_of_depreciations": 6,
				"expected_value_after_useful_life": 10000,
				"depreciation_start_date": "2020-01-31",
			},
		)
		asset.append(
			"finance_books",
			{
				"finance_book": "Test Finance Book 3",
				"depreciation_method": "Straight Line",
				"frequency_of_depreciation": 12,
				"total_number_of_depreciations": 3,
				"expected_value_after_useful_life": 10000,
				"depreciation_start_date": "2020-12-31",
			},
		)
		asset.submit()

		post_depreciation_entries(date="2020-04-01")
		asset.load_from_db()

		asset_depr_schedule_doc_1 = get_asset_depr_schedule_doc(asset.name, "Active", "Test Finance Book 1")
		asset_depr_schedule_doc_1.clear()
		self.assertEqual(len(asset_depr_schedule_doc_1.get("depreciation_schedule")), 3)

		asset_depr_schedule_doc_2 = get_asset_depr_schedule_doc(asset.name, "Active", "Test Finance Book 2")
		asset_depr_schedule_doc_2.clear()
		self.assertEqual(len(asset_depr_schedule_doc_2.get("depreciation_schedule")), 3)

		asset_depr_schedule_doc_3 = get_asset_depr_schedule_doc(asset.name, "Active", "Test Finance Book 3")
		asset_depr_schedule_doc_3.clear()
		self.assertEqual(len(asset_depr_schedule_doc_3.get("depreciation_schedule")), 0)

	def test_post_depreciation_entries_for_other_finance_books_after_first_book_ends(self):
		asset = create_asset(item_code="Macbook Pro", available_for_use_date="2019-12-31", do_not_save=1)

		asset.calculate_depreciation = 1
		for finance_book, total_number_of_depreciations in (
			("Test Finance Book 1", 3),
			("Test Finance Book 2", 6),
		):
			asset.append(
				"finance_books",
				{
					"finance_book": finance_book,
					"depreciation_method": "Straight Line",
					"frequency_of_depreciation": 1,
					"total_number_of_depreciations": total_number_of_depreciations,
					"expected_value_after_useful_life": 10000,
					"depreciation_start_date": "2020-01-31",
				},
			)
		asset.submit()

		post_depreciation_entries(date="2020-03-31")
		asset.load_from_db()
		self.assertEqual(asset.status, "Fully Depreciated")

		post_depreciation_entries(date="2020-06-30")

		depr_schedule = get_depr_schedule(asset.name, "Active", "Test Finance Book 2")
		self.assertEqual(len(depr_schedule), 6)
		self.assertTrue(all(d.journal_entry for d in depr_schedule))

	@ERPNextTestSuite.change_settings("Accounts Settings", {"book_asset_depreciation_entry_automatically": 1})
	def test_no_depreciation_posted_after_manual_depreciation_entry_writes_off_asset(self):
		from erpnext.assets.doctype.asset_repair.test_asset_repair import create_asset_repair

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2019-12-31",
			depreciation_start_date="2020-01-31",
			frequency_of_depreciation=1,
			total_number_of_depreciations=12,
			submit=1,
		)
		post_depreciation_entries(date="2020-06-30")
		asset.load_from_db()

		jv = make_journal_entry(
			"_Test Depreciations - _TC",
			"_Test Accumulated Depreciations - _TC",
			asset.value_after_depreciation,
			posting_date="2020-07-15",
			save=False,
		)
		for d in jv.accounts:
			d.reference_type = "Asset"
			d.reference_name = asset.name
		jv.voucher_type = "Depreciation Entry"
		jv.submit()

		asset.load_from_db()
		self.assertEqual(asset.status, "Fully Depreciated")

		post_depreciation_entries(date="2020-09-30")
		self.assertFalse(any(d.journal_entry for d in get_depr_schedule(asset.name, "Active")[6:]))

		# a pending repair hides the Fully Depreciated status
		create_asset_repair(asset=asset)
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "status"), "Out of Order")

		post_depreciation_entries(date="2020-12-31")

		asset.load_from_db()
		self.assertEqual(asset.value_after_depreciation, 0)
		self.assertFalse(any(d.journal_entry for d in get_depr_schedule(asset.name, "Active")[6:]))

	def test_depreciation_schedules_are_set_up_for_multiple_finance_books(self):
		asset = create_asset(item_code="Macbook Pro", available_for_use_date="2019-12-31", do_not_save=1)

		asset.calculate_depreciation = 1
		asset.append(
			"finance_books",
			{
				"finance_book": "Test Finance Book 1",
				"depreciation_method": "Straight Line",
				"frequency_of_depreciation": 12,
				"total_number_of_depreciations": 3,
				"expected_value_after_useful_life": 10000,
				"depreciation_start_date": "2020-12-31",
			},
		)
		asset.append(
			"finance_books",
			{
				"finance_book": "Test Finance Book 2",
				"depreciation_method": "Straight Line",
				"frequency_of_depreciation": 12,
				"total_number_of_depreciations": 6,
				"expected_value_after_useful_life": 10000,
				"depreciation_start_date": "2020-12-31",
			},
		)
		asset.save()

		asset_depr_schedule_doc_1 = get_asset_depr_schedule_doc(asset.name, "Draft", "Test Finance Book 1")
		self.assertEqual(len(asset_depr_schedule_doc_1.get("depreciation_schedule")), 3)

		asset_depr_schedule_doc_2 = get_asset_depr_schedule_doc(asset.name, "Draft", "Test Finance Book 2")
		self.assertEqual(len(asset_depr_schedule_doc_2.get("depreciation_schedule")), 6)

	def test_depreciation_entry_cancellation(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			purchase_date="2020-06-06",
			available_for_use_date="2020-06-06",
			depreciation_start_date="2020-12-31",
			frequency_of_depreciation=10,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			submit=1,
		)

		depr_expense_account = frappe.get_doc("Account", "_Test Depreciations - _TC")
		depr_expense_account.root_type = "Expense"
		depr_expense_account.parent_account = "Expenses - _TC"
		depr_expense_account.save()

		post_depreciation_entries(date="2021-01-01")

		asset.load_from_db()

		# cancel depreciation entry
		depr_entry = get_depr_schedule(asset.name, "Active")[0].journal_entry
		self.assertTrue(depr_entry)

		frappe.get_doc("Journal Entry", depr_entry).cancel()

		depr_entry = get_depr_schedule(asset.name, "Active")[0].journal_entry
		self.assertFalse(depr_entry)

	def test_asset_expected_value_after_useful_life(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date="2020-06-06",
			purchase_date="2020-06-06",
			frequency_of_depreciation=10,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
		)

		accumulated_depreciation_after_full_schedule = max(
			d.accumulated_depreciation_amount for d in get_depr_schedule(asset.name, "Draft")
		)

		asset_value_after_full_schedule = flt(asset.net_purchase_amount) - flt(
			accumulated_depreciation_after_full_schedule
		)

		self.assertGreaterEqual(
			asset.finance_books[0].expected_value_after_useful_life, asset_value_after_full_schedule
		)

	def test_gle_made_by_depreciation_entries(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			purchase_date="2020-03-01",
			available_for_use_date="2020-03-01",
			depreciation_start_date="2020-12-31",
			frequency_of_depreciation=10,
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			submit=1,
		)

		self.assertEqual(asset.status, "Submitted")

		frappe.db.set_value("Company", "_Test Company", "series_for_depreciation_entry", "DEPR-")
		post_depreciation_entries(date="2021-01-01")
		asset.load_from_db()

		# check depreciation entry series
		self.assertEqual(get_depr_schedule(asset.name, "Active")[0].journal_entry[:4], "DEPR")

		expected_gle = (
			("_Test Accumulated Depreciations - _TC", 0.0, 30000.0),
			("_Test Depreciations - _TC", 30000.0, 0.0),
		)

		gle = [
			tuple(row)
			for row in frappe.get_all(
				"GL Entry",
				filters={"against_voucher_type": "Asset", "against_voucher": asset.name},
				fields=["account", "debit", "credit"],
				order_by="account",
				as_list=True,
			)
		]

		self.assertCountEqual(gle, expected_gle)
		self.assertEqual(asset.get("value_after_depreciation"), 70000)

	def test_expected_value_change(self):
		"""
		tests if changing `expected_value_after_useful_life`
		affects `value_after_depreciation`
		"""

		asset = create_asset(calculate_depreciation=1)

		asset.finance_books[0].expected_value_after_useful_life = 100
		asset.save()
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 100000.0)

		# changing expected_value_after_useful_life shouldn't affect value_after_depreciation
		asset.finance_books[0].expected_value_after_useful_life = 200
		asset.save()
		asset.reload()
		self.assertEqual(asset.finance_books[0].value_after_depreciation, 100000.0)

	def test_asset_cost_center(self):
		asset = create_asset(asset_type="Existing Asset", do_not_save=1)
		asset.cost_center = "Main - WP"

		self.assertRaises(frappe.ValidationError, asset.submit)

		asset.cost_center = "Main - _TC"
		asset.submit()

	def test_depreciation_on_final_day_of_the_month(self):
		"""Tests if final day of the month is picked each time, if the depreciation start date is the last day of the month."""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			purchase_date="2020-01-30",
			available_for_use_date="2020-02-15",
			depreciation_start_date="2020-02-29",
			frequency_of_depreciation=1,
			total_number_of_depreciations=5,
			submit=1,
		)

		expected_dates = [
			"2020-02-29",
			"2020-03-31",
			"2020-04-30",
			"2020-05-31",
			"2020-06-30",
			"2020-07-15",
		]

		for i, schedule in enumerate(get_depr_schedule(asset.name, "Active")):
			self.assertEqual(getdate(expected_dates[i]), getdate(schedule.schedule_date))

	def test_manual_depreciation_for_existing_asset(self):
		asset = create_asset(
			item_code="Macbook Pro",
			asset_type="Existing Asset",
			purchase_date="2020-01-30",
			available_for_use_date="2020-01-30",
			submit=1,
		)

		self.assertEqual(asset.status, "Submitted")
		self.assertEqual(asset.get_value_after_depreciation(), 100000)

		jv = make_journal_entry(
			"_Test Depreciations - _TC", "_Test Accumulated Depreciations - _TC", 100, save=False
		)
		for d in jv.accounts:
			d.reference_type = "Asset"
			d.reference_name = asset.name
		jv.voucher_type = "Depreciation Entry"
		jv.insert()
		jv.submit()

		asset.reload()
		self.assertEqual(asset.get_value_after_depreciation(), 99900)

		jv.cancel()

		asset.reload()
		self.assertEqual(asset.get_value_after_depreciation(), 100000)

	def test_manual_depreciation_for_depreciable_asset(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			purchase_date="2020-01-30",
			available_for_use_date="2020-01-30",
			expected_value_after_useful_life=10000,
			total_number_of_depreciations=10,
			frequency_of_depreciation=1,
			submit=1,
		)
		depr_expense_account = frappe.get_doc("Account", "_Test Depreciations - _TC")
		depr_expense_account.root_type = "Expense"
		depr_expense_account.parent_account = "Expenses - _TC"
		depr_expense_account.save()

		self.assertEqual(asset.status, "Submitted")
		self.assertEqual(asset.get_value_after_depreciation(), 100000)

		jv = make_journal_entry(
			"_Test Depreciations - _TC", "_Test Accumulated Depreciations - _TC", 100, save=False
		)
		for d in jv.accounts:
			d.reference_type = "Asset"
			d.reference_name = asset.name
		jv.voucher_type = "Depreciation Entry"
		jv.insert()
		jv.submit()

		asset.reload()
		self.assertEqual(asset.get_value_after_depreciation(), 99900)

		jv.cancel()

		asset.reload()
		self.assertEqual(asset.get_value_after_depreciation(), 100000)

	def test_manual_depreciation_entry_links_depreciation_schedule(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			purchase_date="2020-01-30",
			available_for_use_date="2020-01-30",
			expected_value_after_useful_life=10000,
			total_number_of_depreciations=10,
			frequency_of_depreciation=1,
			submit=1,
		)
		depr_expense_account = frappe.get_doc("Account", "_Test Depreciations - _TC")
		depr_expense_account.root_type = "Expense"
		depr_expense_account.parent_account = "Expenses - _TC"
		depr_expense_account.save()

		schedule = get_depr_schedule(asset.name, "Active")[0]
		# Posting date as a string, the way it comes from the desk or the API
		jv = make_journal_entry(
			"_Test Depreciations - _TC",
			"_Test Accumulated Depreciations - _TC",
			schedule.depreciation_amount,
			posting_date=str(schedule.schedule_date),
			save=False,
		)
		for d in jv.accounts:
			d.reference_type = "Asset"
			d.reference_name = asset.name
		jv.voucher_type = "Depreciation Entry"
		jv.insert()
		jv.submit()

		self.assertEqual(
			frappe.db.get_value("Depreciation Schedule", schedule.name, "journal_entry"), jv.name
		)

	def test_manual_depreciation_with_incorrect_jv_voucher_type(self):
		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			purchase_date="2020-01-30",
			available_for_use_date="2020-01-30",
			expected_value_after_useful_life=10000,
			total_number_of_depreciations=10,
			frequency_of_depreciation=1,
			submit=1,
		)

		jv = make_journal_entry(
			"_Test Depreciations - _TC", "_Test Accumulated Depreciations - _TC", 100, save=False
		)
		for d in jv.accounts:
			d.reference_type = "Asset"
			d.reference_name = asset.name
			d.account_type = "Depreciation"
		jv.voucher_type = "Journal Entry"

		self.assertRaises(frappe.ValidationError, jv.insert)

	def test_multi_currency_asset_pr_creation(self):
		pr = make_purchase_receipt(
			item_code="Macbook Pro",
			qty=1,
			rate=100.0,
			location="Test Location",
			supplier="_Test Supplier USD",
			currency="USD",
		)

		pr.submit()
		self.assertTrue(get_gl_entries("Purchase Receipt", pr.name))

	def test_split_asset_created_via_capitalization(self):
		"""Test that assets created via Asset Capitalization can be split without capitalization error"""
		from erpnext.assets.doctype.asset_capitalization.test_asset_capitalization import (
			create_asset_capitalization,
			create_asset_capitalization_data,
		)

		# Ensure test data exists
		create_asset_capitalization_data()

		company = "_Test Company with perpetual inventory"
		set_depreciation_settings_in_company(company=company)
		name = frappe.db.get_value(
			"Asset Category Account",
			filters={"parent": "Computers", "company_name": company},
			fieldname=["name"],
		)
		frappe.db.set_value("Asset Category Account", name, "capital_work_in_progress_account", "")

		stock_rate = 1000
		stock_qty = 2
		total_amount = 2000

		# Create composite asset
		wip_composite_asset = create_asset(
			asset_name="Asset Capitalization WIP Composite Asset for Split",
			asset_type="Composite Asset",
			warehouse="Stores - TCP1",
			company=company,
			asset_quantity=2,  # Set quantity > 1 to allow splitting
		)

		# Create and submit Asset Capitalization
		asset_capitalization = create_asset_capitalization(
			target_asset=wip_composite_asset.name,
			stock_qty=stock_qty,
			stock_rate=stock_rate,
			company=company,
			submit=1,
		)

		# Verify asset was capitalized
		target_asset = frappe.get_doc("Asset", asset_capitalization.target_asset)
		self.assertEqual(target_asset.net_purchase_amount, total_amount)
		self.assertEqual(target_asset.status, "Work In Progress")

		# Submit the capitalized asset
		target_asset.submit()
		self.assertEqual(target_asset.status, "Submitted")

		# Split the asset - this should work without capitalization error
		split_qty = 1
		splitted_asset = split_asset(target_asset.name, split_qty)

		# Verify split asset was created and submitted successfully
		self.assertIsNotNone(splitted_asset)
		self.assertEqual(splitted_asset.asset_quantity, split_qty)
		self.assertEqual(splitted_asset.split_from, target_asset.name)
		self.assertEqual(splitted_asset.docstatus, 1)  # Should be submitted
		self.assertEqual(splitted_asset.status, "Submitted")

		# Verify original asset was updated
		target_asset.reload()
		self.assertEqual(target_asset.asset_quantity, 1)  # Remaining quantity

	def test_depreciation_failure_email_is_sent_to_user_email(self):
		from frappe.core.doctype.user.test_user import test_user

		with (
			self.change_settings(
				"Accounts Settings", {"role_to_notify_on_depreciation_failure": "Accounts Manager"}
			),
			test_user(roles=["Accounts Manager"], generated_id=True) as user,
			patch("frappe.sendmail") as sendmail,
		):
			notify_depr_entry_posting_error([], [])

		recipients = sendmail.call_args.kwargs["recipients"]
		self.assertIn(user.email, recipients)
		self.assertNotIn(user.name, recipients)


def get_gl_entries(doctype, docname):
	gl_entry = frappe.qb.DocType("GL Entry")
	return (
		frappe.qb.from_(gl_entry)
		.select(gl_entry.account, gl_entry.debit, gl_entry.credit)
		.where((gl_entry.voucher_type == doctype) & (gl_entry.voucher_no == docname))
		.orderby(gl_entry.account)
		.run()
	)


def create_written_down_value_asset(rate, **args):
	args = {
		"calculate_depreciation": 1,
		"depreciation_method": "Written Down Value",
		"expected_value_after_useful_life": 10000,
		"total_number_of_depreciations": 3,
		"frequency_of_depreciation": 12,
		"available_for_use_date": "2026-01-01",
		"purchase_date": "2026-01-01",
		"depreciation_start_date": "2026-12-31",
		**args,
	}
	asset = create_asset(**args)
	# the rate the form saves on the row
	asset.finance_books[0].db_set("rate_of_depreciation", rate)
	asset.reload()
	return asset


def create_asset(**args):
	args = frappe._dict(args)

	asset = frappe.get_doc(
		{
			"doctype": "Asset",
			"asset_name": args.asset_name or "Macbook Pro 1",
			"asset_category": args.asset_category or "Computers",
			"item_code": args.item_code or "Macbook Pro",
			"company": args.company or "_Test Company",
			"purchase_date": args.purchase_date or "2015-01-01",
			"calculate_depreciation": args.calculate_depreciation or 0,
			"opening_accumulated_depreciation": args.opening_accumulated_depreciation or 0,
			"opening_number_of_booked_depreciations": args.opening_number_of_booked_depreciations or 0,
			"net_purchase_amount": args.net_purchase_amount or 100000,
			"purchase_amount": args.purchase_amount or 100000,
			"maintenance_required": args.maintenance_required or 0,
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"available_for_use_date": args.available_for_use_date or "2020-06-06",
			"location": args.location or "Test Location",
			"asset_owner": args.asset_owner or "Company",
			"asset_type": args.asset_type or "Existing Asset",
			"asset_quantity": args.get("asset_quantity") or 1,
			"depr_entry_posting_status": args.depr_entry_posting_status or "",
		}
	)

	if asset.calculate_depreciation:
		asset.append(
			"finance_books",
			{
				"finance_book": args.finance_book,
				"depreciation_method": args.depreciation_method or "Straight Line",
				"frequency_of_depreciation": args.frequency_of_depreciation or 12,
				"total_number_of_depreciations": args.total_number_of_depreciations or 5,
				"expected_value_after_useful_life": args.expected_value_after_useful_life or 0,
				"salvage_value_percentage": args.salvage_value_percentage or 0,
				"depreciation_start_date": args.depreciation_start_date,
				"daily_prorata_based": args.daily_prorata_based or 0,
				"shift_based": args.shift_based or 0,
				"rate_of_depreciation": args.rate_of_depreciation or 0,
			},
		)

	if asset.asset_type == "Composite Asset":
		asset.net_purchase_amount = 0
		asset.purchase_amount = 0

	if not args.do_not_save:
		try:
			asset.insert(ignore_if_duplicate=True)
		except frappe.DuplicateEntryError:
			pass

	if args.submit:
		asset.submit()

	return asset


def create_monthly_depreciating_asset(**args):
	return create_asset(
		calculate_depreciation=1,
		purchase_date="2025-04-01",
		available_for_use_date="2025-04-01",
		depreciation_start_date="2025-04-30",
		total_number_of_depreciations=12,
		frequency_of_depreciation=1,
		submit=1,
		**args,
	)


def set_mandatory_dimension_default_for_other_company():
	"""Make Department mandatory for P&L in _Test Company 1 with a default that belongs to it."""
	department = frappe.get_doc(
		{
			"doctype": "Department",
			"department_name": "_Test Asset Dimension Department",
			"company": "_Test Company 1",
			"parent_department": "All Departments",
		}
	).insert(ignore_if_duplicate=True)

	dimension = frappe.get_doc("Accounting Dimension", "Department")
	dimension.append(
		"dimension_defaults",
		{
			"company": "_Test Company 1",
			"reference_document": "Department",
			"default_dimension": department.name,
			"mandatory_for_pl": 1,
		},
	)
	dimension.save()
	return department.name


def create_asset_category(enable_cwip=1):
	asset_category = frappe.new_doc("Asset Category")
	asset_category.asset_category_name = "Computers"
	asset_category.total_number_of_depreciations = 3
	asset_category.frequency_of_depreciation = 3
	asset_category.enable_cwip_accounting = enable_cwip
	asset_category.append(
		"accounts",
		{
			"company_name": "_Test Company",
			"fixed_asset_account": "_Test Fixed Asset - _TC",
			"accumulated_depreciation_account": "_Test Accumulated Depreciations - _TC",
			"depreciation_expense_account": "_Test Depreciations - _TC",
			"capital_work_in_progress_account": "CWIP Account - _TC",
		},
	)
	asset_category.append(
		"accounts",
		{
			"company_name": "_Test Company with perpetual inventory",
			"fixed_asset_account": "_Test Fixed Asset - TCP1",
			"accumulated_depreciation_account": "_Test Accumulated Depreciations - TCP1",
			"depreciation_expense_account": "_Test Depreciations - TCP1",
		},
	)

	asset_category.insert()


def create_shared_asset_category():
	category = "_Test Shared Asset Category"
	if frappe.db.exists("Asset Category", category):
		return category

	asset_category = frappe.new_doc("Asset Category")
	asset_category.asset_category_name = category
	for company, account in (
		("_Test Company", "_Test Fixed Asset - _TC"),
		("_Test Company with perpetual inventory", "_Test Fixed Asset - TCP1"),
	):
		asset_category.append("accounts", {"company_name": company, "fixed_asset_account": account})
	asset_category.append(
		"finance_books",
		{
			"depreciation_method": "Straight Line",
			"total_number_of_depreciations": 3,
			"frequency_of_depreciation": 12,
		},
	)
	asset_category.insert()
	return category


def create_fixed_asset_item(item_code=None, auto_create_assets=1, is_grouped_asset=0, asset_category=None):
	item_code = item_code or "Macbook Pro"
	if frappe.db.exists("Item", item_code):
		return frappe.get_doc("Item", item_code)

	meta = frappe.get_meta("Asset")
	naming_series = meta.get_field("naming_series").options.splitlines()[0] or "ACC-ASS-.YYYY.-"
	try:
		item = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": item_code,
				"item_name": "Macbook Pro",
				"description": "Macbook Pro Retina Display",
				"asset_category": asset_category or "Computers",
				"item_group": "All Item Groups",
				"stock_uom": "Nos",
				"is_stock_item": 0,
				"is_fixed_asset": 1,
				"auto_create_assets": auto_create_assets,
				"is_grouped_asset": is_grouped_asset,
				"asset_naming_series": naming_series,
			}
		)
		item.insert(ignore_if_duplicate=True)
	except frappe.DuplicateEntryError:
		pass
	return item


def set_depreciation_settings_in_company(company):
	company = frappe.get_doc("Company", company)
	company.set_default_account(ACCUMULATED_DEPRECIATION, "_Test Accumulated Depreciations - " + company.abbr)
	company.set_default_account(DEPRECIATION_EXPENSE, "_Test Depreciations - " + company.abbr)
	company.set_default_account(ASSET_DISPOSAL, "_Test Gain/Loss on Asset Disposal - " + company.abbr)
	company.depreciation_cost_center = "Main - " + company.abbr
	company.save()

	# Enable booking asset depreciation entry automatically
	frappe.db.set_single_value("Accounts Settings", "book_asset_depreciation_entry_automatically", 1)


def enable_cwip_accounting(asset_category, enable=1):
	frappe.db.set_value("Asset Category", asset_category, "enable_cwip_accounting", enable)
