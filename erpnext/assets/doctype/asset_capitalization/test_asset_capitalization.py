# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.query_builder.functions import Sum
from frappe.utils import add_days, cint, flt, now_datetime, today

from erpnext.accounts.default_accounts import COST_OF_GOODS_SOLD, get_default_account
from erpnext.assets.doctype.asset.depreciation import post_depreciation_entries
from erpnext.assets.doctype.asset.test_asset import (
	create_asset,
	create_fixed_asset_item,
	set_depreciation_settings_in_company,
)
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.permission_test_utils import (
	as_user,
	assert_refused_for_names,
	assert_refused_without,
	make_company_fenced_user,
	make_fenced_user,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestAssetCapitalization(ERPNextTestSuite):
	def setUp(self):
		create_asset_capitalization_data()

	def test_capitalization_with_perpetual_inventory(self):
		company = "_Test Company with perpetual inventory"
		set_depreciation_settings_in_company(company=company)
		name = frappe.db.get_value(
			"Asset Category Account",
			filters={"parent": "Computers", "company_name": company},
			fieldname=["name"],
		)
		frappe.db.set_value("Asset Category Account", name, "capital_work_in_progress_account", "")

		# Variables
		consumed_asset_value = 100000

		stock_rate = 1000
		stock_qty = 2
		stock_amount = 2000

		service_rate = 500
		service_qty = 2
		service_amount = 1000

		total_amount = 103000

		consumed_asset = create_asset(
			asset_name="Asset Capitalization Consumable Asset",
			asset_value=consumed_asset_value,
			submit=1,
			warehouse="Stores - TCP1",
			company=company,
		)

		wip_composite_asset = create_asset(
			asset_name="Asset Capitalization WIP Composite Asset",
			asset_type="Composite Asset",
			warehouse="Stores - TCP1",
			company=company,
		)

		# Create and submit Asset Captitalization
		asset_capitalization = create_asset_capitalization(
			target_asset=wip_composite_asset.name,
			target_asset_location="Test Location",
			stock_qty=stock_qty,
			stock_rate=stock_rate,
			consumed_asset=consumed_asset.name,
			service_qty=service_qty,
			service_rate=service_rate,
			service_expense_account="Expenses Included In Asset Valuation - TCP1",
			company=company,
			submit=1,
		)

		# Test Asset Capitalization values

		self.assertEqual(asset_capitalization.stock_items[0].valuation_rate, stock_rate)
		self.assertEqual(asset_capitalization.stock_items[0].amount, stock_amount)
		self.assertEqual(asset_capitalization.stock_items_total, stock_amount)

		self.assertEqual(asset_capitalization.asset_items[0].asset_value, consumed_asset_value)
		self.assertEqual(asset_capitalization.asset_items_total, consumed_asset_value)

		self.assertEqual(asset_capitalization.service_items[0].amount, service_amount)
		self.assertEqual(asset_capitalization.service_items_total, service_amount)

		self.assertEqual(asset_capitalization.total_value, total_amount)
		self.assertEqual(asset_capitalization.target_incoming_rate, total_amount)

		# Test Target Asset values
		target_asset = frappe.get_doc("Asset", asset_capitalization.target_asset)
		self.assertEqual(target_asset.net_purchase_amount, total_amount)
		self.assertEqual(target_asset.purchase_amount, total_amount)
		self.assertEqual(target_asset.status, "Work In Progress")

		# Test Consumed Asset values
		self.assertEqual(consumed_asset.db_get("status"), "Capitalized")

		# Test General Ledger Entries
		expected_gle = {
			"_Test Fixed Asset - TCP1": 3000,
			"Expenses Included In Asset Valuation - TCP1": -1000,
			"_Test Warehouse - TCP1": -2000,
		}
		actual_gle = get_actual_gle_dict(asset_capitalization.name)

		self.assertEqual(actual_gle, expected_gle)

		# Test Stock Ledger Entries
		expected_sle = {
			("Capitalization Source Stock Item", "_Test Warehouse - TCP1"): {
				"actual_qty": -stock_qty,
				"stock_value_difference": -stock_amount,
			}
		}
		actual_sle = get_actual_sle_dict(asset_capitalization.name)
		self.assertEqual(actual_sle, expected_sle)

		# Cancel Asset Capitalization and make test entries and status are reversed
		asset_capitalization.cancel()
		self.assertEqual(consumed_asset.db_get("status"), "Submitted")
		self.assertFalse(get_actual_gle_dict(asset_capitalization.name))
		self.assertFalse(get_actual_sle_dict(asset_capitalization.name))

	def test_capitalization_with_periodical_inventory(self):
		company = "_Test Company"
		# Variables
		consumed_asset_value = 100000

		stock_rate = 1000
		stock_qty = 2
		stock_amount = 2000

		service_rate = 500
		service_qty = 2
		service_amount = 1000

		total_amount = 103000

		consumed_asset = create_asset(
			asset_name="Asset Capitalization Consumable Asset",
			asset_value=consumed_asset_value,
			submit=1,
			warehouse="Stores - _TC",
			company=company,
		)

		wip_composite_asset = create_asset(
			asset_name="Asset Capitalization WIP Composite Asset",
			asset_type="Composite Asset",
			warehouse="Stores - TCP1",
			company=company,
		)

		# Create and submit Asset Captitalization
		asset_capitalization = create_asset_capitalization(
			target_asset=wip_composite_asset.name,
			target_asset_location="Test Location",
			stock_qty=stock_qty,
			stock_rate=stock_rate,
			consumed_asset=consumed_asset.name,
			service_qty=service_qty,
			service_rate=service_rate,
			service_expense_account="Expenses Included In Asset Valuation - _TC",
			company=company,
			submit=1,
		)

		# Test Asset Capitalization values
		self.assertEqual(asset_capitalization.stock_items[0].valuation_rate, stock_rate)
		self.assertEqual(asset_capitalization.stock_items[0].amount, stock_amount)
		self.assertEqual(asset_capitalization.stock_items_total, stock_amount)

		self.assertEqual(asset_capitalization.asset_items[0].asset_value, consumed_asset_value)
		self.assertEqual(asset_capitalization.asset_items_total, consumed_asset_value)

		self.assertEqual(asset_capitalization.service_items[0].amount, service_amount)
		self.assertEqual(asset_capitalization.service_items_total, service_amount)

		self.assertEqual(asset_capitalization.total_value, total_amount)
		self.assertEqual(asset_capitalization.target_incoming_rate, total_amount)

		# Test Target Asset values
		target_asset = frappe.get_doc("Asset", asset_capitalization.target_asset)
		self.assertEqual(target_asset.net_purchase_amount, total_amount)
		self.assertEqual(target_asset.purchase_amount, total_amount)

		# Test Consumed Asset values
		self.assertEqual(consumed_asset.db_get("status"), "Capitalized")

		# Test General Ledger Entries
		default_expense_account = get_default_account(company, COST_OF_GOODS_SOLD)
		expected_gle = {
			"_Test Fixed Asset - _TC": -100000.0,
			default_expense_account: -2000.0,
			"CWIP Account - _TC": 103000.0,
			"Expenses Included In Asset Valuation - _TC": -1000.0,
		}
		actual_gle = get_actual_gle_dict(asset_capitalization.name)

		self.assertEqual(actual_gle, expected_gle)

		# Test Stock Ledger Entries
		expected_sle = {
			("Capitalization Source Stock Item", "_Test Warehouse - _TC"): {
				"actual_qty": -stock_qty,
				"stock_value_difference": -stock_amount,
			}
		}
		actual_sle = get_actual_sle_dict(asset_capitalization.name)
		self.assertEqual(actual_sle, expected_sle)

		# Cancel Asset Capitalization and make test entries and status are reversed
		asset_capitalization.cancel()
		self.assertEqual(consumed_asset.db_get("status"), "Submitted")
		self.assertFalse(get_actual_gle_dict(asset_capitalization.name))
		self.assertFalse(get_actual_sle_dict(asset_capitalization.name))

	def test_capitalization_with_wip_composite_asset(self):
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
		stock_amount = 2000

		total_amount = 2000

		wip_composite_asset = create_asset(
			asset_name="Asset Capitalization WIP Composite Asset",
			asset_type="Composite Asset",
			warehouse="Stores - TCP1",
			company=company,
		)

		# Create and submit Asset Captitalization
		asset_capitalization = create_asset_capitalization(
			target_asset=wip_composite_asset.name,
			target_asset_location="Test Location",
			stock_qty=stock_qty,
			stock_rate=stock_rate,
			service_expense_account="Expenses Included In Asset Valuation - TCP1",
			company=company,
			submit=1,
		)

		# Test Asset Capitalization values
		self.assertEqual(asset_capitalization.stock_items[0].valuation_rate, stock_rate)
		self.assertEqual(asset_capitalization.stock_items[0].amount, stock_amount)
		self.assertEqual(asset_capitalization.stock_items_total, stock_amount)

		self.assertEqual(asset_capitalization.total_value, total_amount)
		self.assertEqual(asset_capitalization.target_incoming_rate, total_amount)

		# Test Target Asset values
		target_asset = frappe.get_doc("Asset", asset_capitalization.target_asset)
		self.assertEqual(target_asset.net_purchase_amount, total_amount)
		self.assertEqual(target_asset.purchase_amount, total_amount)
		self.assertEqual(target_asset.status, "Work In Progress")

		# Test General Ledger Entries
		expected_gle = {
			"_Test Fixed Asset - TCP1": 2000,
			"_Test Warehouse - TCP1": -2000,
		}
		actual_gle = get_actual_gle_dict(asset_capitalization.name)

		self.assertEqual(actual_gle, expected_gle)

		# Test Stock Ledger Entries
		expected_sle = {
			("Capitalization Source Stock Item", "_Test Warehouse - TCP1"): {
				"actual_qty": -stock_qty,
				"stock_value_difference": -stock_amount,
			}
		}
		actual_sle = get_actual_sle_dict(asset_capitalization.name)
		self.assertEqual(actual_sle, expected_sle)

		# Cancel Asset Capitalization and make test entries and status are reversed
		asset_capitalization.cancel()
		self.assertFalse(get_actual_gle_dict(asset_capitalization.name))
		self.assertFalse(get_actual_sle_dict(asset_capitalization.name))

	def test_capitalize_only_service_item(self):
		company = "_Test Company"
		# Variables

		service_rate = 500
		service_qty = 2
		service_amount = 1000

		total_amount = 1000

		wip_composite_asset = create_asset(
			asset_name="Asset Capitalization WIP Composite Asset",
			asset_type="Composite Asset",
			warehouse="Stores - TCP1",
			company=company,
		)

		# Create and submit Asset Captitalization
		asset_capitalization = create_asset_capitalization(
			target_asset=wip_composite_asset.name,
			target_asset_location="Test Location",
			service_qty=service_qty,
			service_rate=service_rate,
			service_expense_account="Expenses Included In Asset Valuation - _TC",
			company=company,
			submit=1,
		)

		self.assertEqual(asset_capitalization.service_items[0].amount, service_amount)
		self.assertEqual(asset_capitalization.service_items_total, service_amount)

		target_asset = frappe.get_doc("Asset", asset_capitalization.target_asset)
		self.assertEqual(target_asset.net_purchase_amount, total_amount)
		self.assertEqual(target_asset.purchase_amount, total_amount)

		expected_gle = {
			"CWIP Account - _TC": 1000.0,
			"Expenses Included In Asset Valuation - _TC": -1000.0,
		}

		actual_gle = get_actual_gle_dict(asset_capitalization.name)
		self.assertEqual(actual_gle, expected_gle)

		# Cancel Asset Capitalization and make test entries and status are reversed
		asset_capitalization.cancel()
		self.assertFalse(get_actual_gle_dict(asset_capitalization.name))
		self.assertFalse(get_actual_sle_dict(asset_capitalization.name))

	def test_capitalize_composite_component(self):
		company = "_Test Company with perpetual inventory"
		set_depreciation_settings_in_company(company=company)
		name = frappe.db.get_value(
			"Asset Category Account",
			filters={"parent": "Computers", "company_name": company},
			fieldname=["name"],
		)
		frappe.db.set_value("Asset Category Account", name, "capital_work_in_progress_account", "")

		wip_composite_asset = create_asset(
			asset_name="Asset Capitalization WIP Composite Asset",
			asset_type="Composite Asset",
			warehouse="Stores - TCP1",
			company=company,
		)

		consumed_asset_value = 100000

		item = create_fixed_asset_item("Asset Capitalization Consumable Asset")

		pr = make_purchase_receipt(
			item_code=item.item_code,
			qty=1,
			rate=consumed_asset_value,
			company=company,
			warehouse="Stores - TCP1",
		)
		consumed_asset_name = frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name")
		consumed_asset_doc = frappe.get_doc("Asset", consumed_asset_name)

		consumed_asset_doc.update(
			{
				"asset_type": "Composite Component",
				"purchase_date": pr.posting_date,
				"available_for_use_date": pr.posting_date,
				"location": "Test Location",
			}
		)
		consumed_asset_doc.save()
		consumed_asset_doc.submit()

		# Create and submit Asset Captitalization
		asset_capitalization = create_asset_capitalization(
			target_asset=wip_composite_asset.name,
			target_asset_location="Test Location",
			consumed_asset=consumed_asset_doc.name,
			company=company,
			submit=1,
		)

		# Test Asset Capitalization values
		self.assertEqual(asset_capitalization.asset_items[0].asset_value, consumed_asset_value)

		actual_gle = get_actual_gle_dict(asset_capitalization.name)
		self.assertEqual(actual_gle, {})

	def make_composite_with_component(
		self, asset_quantity=1, available_for_use_date=None, composite_cwip=1, service_rate=0
	):
		"""A composite asset capitalized from one 10,000 component bought into its own CWIP account"""
		from erpnext.accounts.doctype.account.test_account import create_account
		from erpnext.assets.doctype.asset.test_asset import enable_cwip_accounting

		company = "_Test Company"
		enable_cwip_accounting("Computers", enable=composite_cwip)
		component_cwip, component_fixed_asset = (
			create_account(
				account_name=account_name,
				parent_account=frappe.db.get_value("Account", parent, "parent_account"),
				account_type=account_type,
				company=company,
			)
			for account_name, parent, account_type in (
				("_Test Component CWIP", "CWIP Account - _TC", "Capital Work in Progress"),
				("_Test Component Fixed Asset", "_Test Fixed Asset - _TC", "Fixed Asset"),
			)
		)
		category = frappe.get_doc(
			doctype="Asset Category",
			asset_category_name="_Test Component CWIP Category",
			enable_cwip_accounting=1,
			accounts=[
				{
					"company_name": company,
					"fixed_asset_account": component_fixed_asset,
					"capital_work_in_progress_account": component_cwip,
				}
			],
		).insert()
		item = create_fixed_asset_item("_Test Composite Component Item", asset_category=category.name)

		pr = make_purchase_receipt(item_code=item.item_code, qty=1, rate=10000, company=company)
		component = frappe.get_doc("Asset", {"purchase_receipt": pr.name})
		component.update(
			{
				"asset_type": "Composite Component",
				"purchase_date": pr.posting_date,
				"available_for_use_date": pr.posting_date,
				"location": "Test Location",
			}
		)
		component.submit()

		composite = create_asset(
			asset_name="_Test Composite With Component",
			asset_type="Composite Asset",
			asset_quantity=asset_quantity,
			available_for_use_date=available_for_use_date,
		)
		create_asset_capitalization(
			target_asset=composite.name,
			target_asset_location="Test Location",
			consumed_asset=component.name,
			service_rate=service_rate,
			service_expense_account="Expenses Included In Asset Valuation - _TC",
			submit=1,
		)
		composite.reload()
		return composite, component, component_cwip, component_fixed_asset

	def get_asset_gle(self, asset):
		gle = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Asset", "voucher_no": asset, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		)
		return sorted((d.account, d.debit, d.credit) for d in gle)

	def test_composite_asset_clears_cwip_of_its_components(self):
		composite, _component, component_cwip, _fixed_asset = self.make_composite_with_component()

		composite.submit()

		self.assertEqual(
			self.get_asset_gle(composite.name),
			[(component_cwip, 0, 10000), ("_Test Fixed Asset - _TC", 10000, 0)],
		)

	def test_composite_asset_credits_the_cwip_its_component_was_bought_into(self):
		from erpnext.accounts.doctype.account.test_account import create_account

		composite, component, component_cwip, _fixed_asset = self.make_composite_with_component()
		# Allowed once the category's only asset is capitalized
		category = frappe.get_doc("Asset Category", component.asset_category)
		category.accounts[0].capital_work_in_progress_account = create_account(
			account_name="_Test Component CWIP New",
			parent_account=frappe.db.get_value("Account", component_cwip, "parent_account"),
			account_type="Capital Work in Progress",
			company="_Test Company",
		)
		category.save()

		composite.submit()

		self.assertEqual(
			self.get_asset_gle(composite.name),
			[(component_cwip, 0, 10000), ("_Test Fixed Asset - _TC", 10000, 0)],
		)

	def test_daily_cwip_job_leaves_composite_components(self):
		from erpnext.assets.doctype.asset.asset import make_post_gl_entry

		_composite, component, _cwip, _fixed_asset = self.make_composite_with_component()

		make_post_gl_entry()

		self.assertFalse(frappe.db.get_value("Asset", component.name, "booked_fixed_asset"))
		self.assertEqual(self.get_asset_gle(component.name), [])

	def test_daily_cwip_job_books_components_of_a_composite_booked_by_its_capitalization(self):
		from erpnext.assets.doctype.asset.asset import make_post_gl_entry

		# Without CWIP the capitalization books the composite, which then leaves its components alone
		composite, component, component_cwip, component_fixed_asset = self.make_composite_with_component(
			composite_cwip=0, service_rate=500
		)
		composite.submit()

		make_post_gl_entry()

		self.assertEqual(
			self.get_asset_gle(component.name),
			[(component_cwip, 0, 10000), (component_fixed_asset, 10000, 0)],
		)

	def test_daily_cwip_job_books_components_when_it_will_not_book_their_composite(self):
		from erpnext.assets.doctype.asset.asset import make_post_gl_entry

		composite, component, component_cwip, component_fixed_asset = self.make_composite_with_component(
			composite_cwip=0, available_for_use_date=add_days(today(), 1)
		)
		composite.submit()

		make_post_gl_entry()

		self.assertEqual(
			self.get_asset_gle(component.name),
			[(component_cwip, 0, 10000), (component_fixed_asset, 10000, 0)],
		)

	def test_composite_asset_credits_a_booked_component_from_its_fixed_asset(self):
		from erpnext.accounts.doctype.account.test_account import create_account

		composite, component, _cwip, component_fixed_asset = self.make_composite_with_component()
		# Components were booked out of CWIP by the daily job before it skipped them
		component.reload()
		component.make_gl_entries()
		category = frappe.get_doc("Asset Category", component.asset_category)
		category.accounts[0].fixed_asset_account = create_account(
			account_name="_Test Component Fixed Asset New",
			parent_account=frappe.db.get_value("Account", component_fixed_asset, "parent_account"),
			account_type="Fixed Asset",
			company="_Test Company",
		)
		category.save()

		composite.submit()

		self.assertEqual(
			self.get_asset_gle(composite.name),
			[(component_fixed_asset, 0, 10000), ("_Test Fixed Asset - _TC", 10000, 0)],
		)

	def test_composite_asset_posts_nothing_for_a_component_booked_into_its_own_account(self):
		composite, component, _cwip, component_fixed_asset = self.make_composite_with_component()
		component.reload()
		component.make_gl_entries()
		self.set_fixed_asset_account(composite.asset_category, component_fixed_asset)

		composite.submit()

		self.assertEqual(self.get_asset_gle(composite.name), [])
		self.assertTrue(frappe.db.get_value("Asset", composite.name, "booked_fixed_asset"))

	def test_composite_asset_posts_only_the_value_outside_its_own_account(self):
		composite, component, _cwip, component_fixed_asset = self.make_composite_with_component(
			service_rate=500
		)
		component.reload()
		component.make_gl_entries()
		self.set_fixed_asset_account(composite.asset_category, component_fixed_asset)

		composite.submit()

		self.assertEqual(
			self.get_asset_gle(composite.name),
			[("CWIP Account - _TC", 0, 500), (component_fixed_asset, 500, 0)],
		)

	def set_fixed_asset_account(self, asset_category, account):
		category = frappe.get_doc("Asset Category", asset_category)
		row = next(d for d in category.accounts if d.company_name == "_Test Company")
		row.db_set("fixed_asset_account", account)

	def test_split_composite_asset_clears_its_share_of_component_cwip(self):
		from erpnext.assets.doctype.asset.asset import make_post_gl_entry
		from erpnext.assets.doctype.asset.mapper import split_asset

		composite, _component, component_cwip, _fixed_asset = self.make_composite_with_component(
			asset_quantity=2, available_for_use_date=add_days(today(), 1)
		)
		composite.submit()
		splitted_asset = split_asset(composite.name, 1)
		for asset in (composite.name, splitted_asset.name):
			frappe.db.set_value("Asset", asset, "available_for_use_date", today())

		make_post_gl_entry()

		for asset in (composite.name, splitted_asset.name):
			self.assertEqual(
				self.get_asset_gle(asset), [(component_cwip, 0, 5000), ("_Test Fixed Asset - _TC", 5000, 0)]
			)

	def test_grouped_stock_item_rows_split_fifo_rate(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		company = "_Test Company"
		warehouse = create_warehouse("_Test Warehouse for Grouped FIFO Rows", company=company)
		item = create_item(
			"_Test Grouped FIFO Rows Item", is_stock_item=1, is_fixed_asset=0, is_purchase_item=1
		)
		target_asset = create_asset(asset_type="Composite Asset", warehouse="Stores - _TC")

		make_purchase_receipt(item_code=item.item_code, qty=1, rate=100, company=company, warehouse=warehouse)
		make_purchase_receipt(item_code=item.item_code, qty=1, rate=200, company=company, warehouse=warehouse)

		asset_capitalization = frappe.new_doc("Asset Capitalization")
		asset_capitalization.company = company
		asset_capitalization.target_asset = target_asset.name
		asset_capitalization.target_item_code = target_asset.item_code
		asset_capitalization.append(
			"stock_items", {"item_code": item.item_code, "warehouse": warehouse, "stock_qty": 1}
		)
		asset_capitalization.append(
			"stock_items", {"item_code": item.item_code, "warehouse": warehouse, "stock_qty": 1}
		)
		asset_capitalization.insert()

		rates = [d.valuation_rate for d in asset_capitalization.stock_items]
		self.assertEqual(rates, [100, 200])

	def test_grouped_serial_no_rows_split_fifo_rate_without_serial_no_wise_valuation(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
		from erpnext.stock.serial_batch_bundle.bundle_entries import get_serial_nos

		company = "_Test Company"
		warehouse = create_warehouse("_Test Warehouse for Grouped Serial FIFO Rows", company=company)
		item = create_item(
			"_Test Grouped Serial FIFO Rows Item", is_stock_item=1, is_fixed_asset=0, is_purchase_item=1
		)
		item.update(
			{
				"valuation_method": "FIFO",
				"has_serial_no": 1,
				"serial_no_series": "GSFR-.####",
				"use_serial_no_wise_valuation": 0,
			}
		)
		item.save()
		target_asset = create_asset(asset_type="Composite Asset", warehouse="Stores - _TC")

		serial_nos = []
		for rate in (100, 500):
			receipt = make_purchase_receipt(
				item_code=item.item_code, qty=2, rate=rate, company=company, warehouse=warehouse
			)
			names = get_serial_nos(receipt.items[0].serial_and_batch_bundle)
			serial_nos.append(
				"\n".join(frappe.db.get_value("Serial No", name, "serial_no") for name in names)
			)

		with self.change_settings("Stock Settings", {"use_serial_batch_fields": 1}):
			asset_capitalization = frappe.new_doc("Asset Capitalization")
			asset_capitalization.company = company
			asset_capitalization.target_asset = target_asset.name
			asset_capitalization.target_item_code = target_asset.item_code
			for serial_no in serial_nos:
				asset_capitalization.append(
					"stock_items",
					{
						"item_code": item.item_code,
						"warehouse": warehouse,
						"stock_qty": 2,
						"serial_no": serial_no,
						"use_serial_batch_fields": 1,
					},
				)
			asset_capitalization.insert()
			asset_capitalization.submit()

		self.assertEqual([d.valuation_rate for d in asset_capitalization.stock_items], [100, 500])
		self.assertEqual(asset_capitalization.stock_items_total, 1200)
		# the rows agree with what the stock ledger posted, and the target asset gets the same cost
		posted = frappe.get_all(
			"Stock Ledger Entry",
			{"voucher_no": asset_capitalization.name, "is_cancelled": 0},
			pluck="stock_value_difference",
		)
		self.assertEqual(sorted(posted), [-1000, -200])
		self.assertEqual(frappe.db.get_value("Asset", target_asset.name, "net_purchase_amount"), 1200)

	def test_rebuilding_gl_entries_does_not_dispose_the_consumed_asset_again(self):
		consumed_asset = create_depreciation_asset(submit=1, total_number_of_depreciations=10)
		target_asset = create_asset(asset_type="Composite Asset", warehouse="Stores - _TC")
		asset_capitalization = create_asset_capitalization(
			target_asset=target_asset.name, consumed_asset=consumed_asset.name, submit=1
		)

		schedule_count = frappe.db.count("Asset Depreciation Schedule", {"asset": consumed_asset.name})
		value_after_depreciation = consumed_asset.db_get("value_after_depreciation")
		gl_before = get_actual_gle_dict(asset_capitalization.name)

		# a repost of the voucher rebuilds its GL entries
		rebuilt_gl = {}
		for gle in asset_capitalization.get_gl_entries():
			rebuilt_gl[gle.account] = rebuilt_gl.get(gle.account, 0) + gle.debit - gle.credit

		self.assertEqual(rebuilt_gl, gl_before)
		self.assertEqual(
			frappe.db.count("Asset Depreciation Schedule", {"asset": consumed_asset.name}), schedule_count
		)
		self.assertEqual(consumed_asset.db_get("value_after_depreciation"), value_after_depreciation)

	def test_backdated_receipt_revalues_consumed_stock_on_repost(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		company = "_Test Company with perpetual inventory"
		warehouse = create_warehouse("_Test Warehouse for Capitalization Repost", company=company)
		item = create_item("_Test Capitalization Repost Item", is_stock_item=1, is_fixed_asset=0)
		item.db_set("valuation_method", "FIFO")
		receipt_args = {"item_code": item.name, "warehouse": warehouse, "company": company}
		make_purchase_receipt(qty=10, rate=100, posting_date=add_days(today(), -2), **receipt_args)

		target_asset = create_asset(asset_type="Composite Asset", warehouse=warehouse, company=company)
		asset_capitalization = frappe.new_doc("Asset Capitalization")
		asset_capitalization.update(
			{
				"company": company,
				"target_asset": target_asset.name,
				"target_item_code": target_asset.item_code,
			}
		)
		asset_capitalization.append(
			"stock_items", {"item_code": item.name, "warehouse": warehouse, "stock_qty": 4}
		)
		asset_capitalization.submit()
		self.assertEqual(asset_capitalization.total_value, 400)

		make_purchase_receipt(qty=5, rate=200, posting_date=add_days(today(), -3), **receipt_args)

		asset_capitalization.reload()
		target_account = asset_capitalization.get_target_account()
		self.assertEqual(asset_capitalization.stock_items[0].amount, 800)
		self.assertEqual(asset_capitalization.total_value, 800)
		self.assertEqual(get_actual_gle_dict(asset_capitalization.name)[target_account], 800)
		self.assertEqual(target_asset.db_get("net_purchase_amount"), 800)

		target_asset.reload()
		target_asset.submit()
		self.assertRaises(
			frappe.ValidationError,
			make_purchase_receipt,
			qty=5,
			rate=300,
			posting_date=add_days(today(), -4),
			**receipt_args,
		)
		self.assertEqual(target_asset.db_get("net_purchase_amount"), 800)
		self.assertEqual(asset_capitalization.db_get("total_value"), 800)

	def test_capitalization_and_submitted_target_asset_are_cancelled_together(self):
		for cancel_target_first in (False, True):
			with self.subTest(cancel_target_first=cancel_target_first):
				consumed_asset = create_asset(submit=1, warehouse="Stores - _TC")
				target_asset = create_asset(asset_type="Composite Asset", warehouse="Stores - _TC")
				asset_capitalization = create_asset_capitalization(
					target_asset=target_asset.name, consumed_asset=consumed_asset.name, submit=1
				)
				target_asset.reload()
				target_asset.submit()

				if cancel_target_first:
					target_asset.cancel()
				else:
					asset_capitalization.cancel()

				self.assertEqual(asset_capitalization.db_get("docstatus"), 2)
				self.assertEqual(target_asset.db_get("docstatus"), 2)
				self.assertNotEqual(consumed_asset.db_get("status"), "Capitalized")

	def test_consumed_asset_cannot_be_added_twice(self):
		consumed_asset = create_asset(submit=1, warehouse="Stores - _TC")
		target_asset = create_asset(asset_type="Composite Asset", warehouse="Stores - _TC")
		asset_capitalization = create_asset_capitalization(
			target_asset=target_asset.name, consumed_asset=consumed_asset.name
		)
		asset_capitalization.append("asset_items", {"asset": consumed_asset.name})

		self.assertRaises(frappe.ValidationError, asset_capitalization.save)

	def test_capitalization_before_the_last_booked_depreciation_is_refused(self):
		consumed_asset = create_depreciation_asset(submit=1)
		target_asset = create_asset(asset_type="Composite Asset", warehouse="Stores - _TC")

		self.assertRaises(
			frappe.ValidationError,
			create_asset_capitalization,
			target_asset=target_asset.name,
			consumed_asset=consumed_asset.name,
			posting_date="2020-06-30",
		)

	def test_capitalization_roles_consume_stock_and_depreciating_assets(self):
		make_stock_entry(
			item_code="Capitalization Source Stock Item",
			target="_Test Warehouse - _TC",
			qty=3,
			basic_rate=1000,
		)
		capitalizations = {}
		for role in ("Manufacturing Manager", "Quality Manager", "Accounts User"):
			with self.subTest(role=role):
				consumed_asset = create_depreciation_asset(submit=1, total_number_of_depreciations=10)
				target_asset = create_asset(asset_type="Composite Asset", warehouse="Stores - _TC")
				user = make_fenced_user(f"capitalization-{frappe.scrub(role)}@example.com", [role])
				with as_user(user):
					asset_capitalization = create_asset_capitalization(
						target_asset=target_asset.name, consumed_asset=consumed_asset.name, stock_rate=1000
					)
					asset_capitalization.submit()

				self.assertTrue(asset_capitalization.stock_items[0].valuation_rate)
				self.assertEqual(consumed_asset.db_get("status"), "Capitalized")
				capitalizations[role] = (user, asset_capitalization)

		user, asset_capitalization = capitalizations["Manufacturing Manager"]
		with as_user(user):
			asset_capitalization.cancel()
		consumed_asset = asset_capitalization.asset_items[0].asset
		self.assertNotEqual(frappe.db.get_value("Asset", consumed_asset, "status"), "Capitalized")

	def test_stock_lookups_still_need_stock_ledger_access(self):
		from erpnext.assets.doctype.asset_capitalization.asset_capitalization import (
			get_consumed_stock_item_details,
			get_warehouse_details,
		)

		ctx = {
			"item_code": "Capitalization Source Stock Item",
			"warehouse": "_Test Warehouse - _TC",
			"company": "_Test Company",
		}
		with as_user(make_fenced_user("capitalization-sales-user@example.com", ["Sales User"])):
			self.assertRaises(frappe.PermissionError, get_consumed_stock_item_details, ctx)
			self.assertRaises(frappe.PermissionError, get_warehouse_details, ctx)

	def test_items_tagged_to_wip_composite_asset(self):
		from erpnext.assets.doctype.asset_capitalization.asset_capitalization import (
			get_items_tagged_to_wip_composite_asset,
		)

		target_asset = create_asset(asset_type="Composite Asset", warehouse="Stores - _TC")
		pr = make_purchase_receipt(do_not_save=1)
		pr.items[0].wip_composite_asset = target_asset.name
		pr.insert()
		pr.submit()

		def build_kwargs(name):
			return {"params": {"target_asset": name}}

		with as_user(
			make_company_fenced_user(
				"capitalization-other-company@example.com", ["Accounts User"], "_Test Company 1"
			)
		):
			assert_refused_for_names(
				self, get_items_tagged_to_wip_composite_asset, build_kwargs, [target_asset.name]
			)

		with as_user(make_fenced_user("capitalization-quality_manager@example.com", ["Quality Manager"])):
			assert_refused_without(
				self, [pr.name], get_items_tagged_to_wip_composite_asset, **build_kwargs(target_asset.name)
			)

		with as_user(make_fenced_user("capitalization-accounts_user@example.com", ["Accounts User"])):
			stock_items, _asset_items = get_items_tagged_to_wip_composite_asset(
				**build_kwargs(target_asset.name)
			)
		self.assertEqual(stock_items[0].purchase_receipt, pr.name)


def create_asset_capitalization_data():
	create_item("Capitalization Target Stock Item", is_stock_item=1, is_fixed_asset=0, is_purchase_item=0)
	create_item("Capitalization Source Stock Item", is_stock_item=1, is_fixed_asset=0, is_purchase_item=0)
	create_item("Capitalization Source Service Item", is_stock_item=0, is_fixed_asset=0, is_purchase_item=0)


def create_asset_capitalization(**args):
	from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

	args = frappe._dict(args)

	now = now_datetime()
	target_asset = frappe.get_doc("Asset", args.target_asset) if args.target_asset else frappe._dict()
	target_item_code = target_asset.item_code or args.target_item_code
	company = target_asset.company or args.company or "_Test Company"
	warehouse = args.warehouse or (
		"_Test Warehouse - _TC"
		if company == "_Test Company"
		else create_warehouse("_Test Warehouse", company=company)
	)
	source_warehouse = args.source_warehouse or warehouse

	asset_capitalization = frappe.new_doc("Asset Capitalization")
	asset_capitalization.update(
		{
			"company": company,
			"posting_date": args.posting_date or now.strftime("%Y-%m-%d"),
			"posting_time": args.posting_time or now.strftime("%H:%M:%S.%f"),
			"target_item_code": target_item_code,
			"target_asset": target_asset.name,
			"target_asset_location": "Test Location",
			"finance_book": args.finance_book,
		}
	)

	if args.posting_date or args.posting_time:
		asset_capitalization.set_posting_time = 1

	if flt(args.stock_rate):
		bundle = None
		if args.stock_batch_no or args.stock_serial_no:
			bundle = make_serial_batch_bundle(
				frappe._dict(
					{
						"item_code": args.stock_item,
						"warehouse": source_warehouse,
						"company": frappe.get_cached_value("Warehouse", source_warehouse, "company"),
						"qty": (flt(args.stock_qty) or 1) * -1,
						"voucher_type": "Asset Capitalization",
						"type_of_transaction": "Outward",
						"serial_nos": args.stock_serial_no,
						"posting_date": asset_capitalization.posting_date,
						"posting_time": asset_capitalization.posting_time,
						"do_not_submit": True,
					}
				)
			).name

		asset_capitalization.append(
			"stock_items",
			{
				"item_code": args.stock_item or "Capitalization Source Stock Item",
				"warehouse": source_warehouse,
				"stock_qty": flt(args.stock_qty) or 1,
				"serial_and_batch_bundle": bundle,
			},
		)

	if args.consumed_asset:
		asset_capitalization.append(
			"asset_items",
			{
				"asset": args.consumed_asset,
			},
		)

	if flt(args.service_rate):
		asset_capitalization.append(
			"service_items",
			{
				"item_code": args.service_item or "Capitalization Source Service Item",
				"expense_account": args.service_expense_account,
				"qty": flt(args.service_qty) or 1,
				"rate": flt(args.service_rate),
			},
		)

	if args.submit:
		create_stock_reconciliation(asset_capitalization, stock_rate=args.stock_rate)

	asset_capitalization.insert()

	if args.submit:
		asset_capitalization.submit()

	return asset_capitalization


def create_stock_reconciliation(asset_capitalization, stock_rate=0):
	from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
		EmptyStockReconciliationItemsError,
		create_stock_reconciliation,
	)

	if not asset_capitalization.get("stock_items"):
		return

	try:
		create_stock_reconciliation(
			item_code=asset_capitalization.stock_items[0].item_code,
			warehouse=asset_capitalization.stock_items[0].warehouse,
			qty=flt(asset_capitalization.stock_items[0].stock_qty),
			rate=flt(stock_rate),
			company=asset_capitalization.company,
		)
	except EmptyStockReconciliationItemsError:
		pass


def create_depreciation_asset(**args):
	args = frappe._dict(args)

	asset = frappe.new_doc("Asset")
	asset.asset_type = args.asset_type or "Existing Asset"
	asset.calculate_depreciation = 1
	asset.asset_owner = "Company"

	asset.company = args.company or "_Test Company"
	asset.item_code = args.item_code or "Macbook Pro"
	asset.asset_name = args.asset_name or asset.item_code
	asset.location = args.location or "Test Location"

	asset.purchase_date = args.purchase_date or "2020-01-01"
	asset.available_for_use_date = args.available_for_use_date or asset.purchase_date

	asset.net_purchase_amount = args.asset_value or 100000
	asset.purchase_amount = asset.net_purchase_amount

	finance_book = asset.append("finance_books")
	finance_book.depreciation_start_date = args.depreciation_start_date or "2020-12-31"
	finance_book.depreciation_method = args.depreciation_method or "Straight Line"
	finance_book.total_number_of_depreciations = cint(args.total_number_of_depreciations) or 3
	finance_book.frequency_of_depreciation = cint(args.frequency_of_depreciation) or 12
	finance_book.expected_value_after_useful_life = flt(args.expected_value_after_useful_life)

	if args.submit:
		asset.submit()

		frappe.db.set_value("Company", "_Test Company", "series_for_depreciation_entry", "DEPR-")
		post_depreciation_entries(date=finance_book.depreciation_start_date)
		asset.load_from_db()

	return asset


def get_actual_gle_dict(name):
	gle = frappe.qb.DocType("GL Entry")
	diff = Sum(gle.debit - gle.credit)
	return dict(
		frappe.qb.from_(gle)
		.select(gle.account, diff.as_("diff"))
		.where((gle.voucher_type == "Asset Capitalization") & (gle.voucher_no == name))
		.groupby(gle.account)
		.having(diff != 0)
		.run()
	)


def get_actual_sle_dict(name):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	actual_qty = Sum(sle.actual_qty)
	sles = (
		frappe.qb.from_(sle)
		.select(
			sle.item_code,
			sle.warehouse,
			actual_qty.as_("actual_qty"),
			Sum(sle.stock_value_difference).as_("stock_value_difference"),
		)
		.where((sle.voucher_type == "Asset Capitalization") & (sle.voucher_no == name))
		.groupby(sle.item_code, sle.warehouse)
		.having(actual_qty != 0)
		.run(as_dict=1)
	)

	sle_dict = {}
	for d in sles:
		sle_dict[(d.item_code, d.warehouse)] = {
			"actual_qty": d.actual_qty,
			"stock_value_difference": d.stock_value_difference,
		}

	return sle_dict


class TestAssetCapitalizationValidation(ERPNextTestSuite):
	"""Row-level validations for the consumed/target items. Exercised on the document
	directly (the integration tests above cover the full capitalization posting)."""

	def make_capitalization(self, **fields):
		doc = frappe.new_doc("Asset Capitalization")
		doc.company = "_Test Company"
		doc.update(fields)
		return doc

	def test_source_items_are_mandatory(self):
		doc = self.make_capitalization()
		self.assertRaises(frappe.ValidationError, doc.validate_source_mandatory)

	def test_target_item_must_be_a_fixed_asset(self):
		# _Test Item is a stock item, not a fixed asset
		doc = self.make_capitalization(target_item_code="_Test Item")
		self.assertRaises(frappe.ValidationError, doc.validate_target_item)

	def test_target_asset_is_mandatory(self):
		doc = self.make_capitalization(target_item_code="Macbook Pro")
		self.assertRaises(frappe.MandatoryError, doc.validate_target_asset)

	def test_consumed_stock_row_rejects_a_non_stock_item(self):
		doc = self.make_capitalization()
		doc.append("stock_items", {"item_code": "_Test Non Stock Item", "stock_qty": 1})
		self.assertRaises(frappe.ValidationError, doc.validate_consumed_stock_item)

	def test_consumed_stock_row_requires_positive_qty(self):
		doc = self.make_capitalization()
		doc.append("stock_items", {"item_code": "_Test Item", "stock_qty": 0})
		self.assertRaises(frappe.ValidationError, doc.validate_consumed_stock_item)

	def test_service_row_rejects_a_stock_item(self):
		doc = self.make_capitalization()
		doc.append("service_items", {"item_code": "_Test Item", "qty": 1, "rate": 100})
		self.assertRaises(frappe.ValidationError, doc.validate_service_item)

	def test_service_row_requires_positive_qty_and_rate(self):
		zero_qty = self.make_capitalization()
		zero_qty.append("service_items", {"item_code": "_Test Non Stock Item", "qty": 0, "rate": 100})
		self.assertRaises(frappe.ValidationError, zero_qty.validate_service_item)

		zero_rate = self.make_capitalization()
		zero_rate.append("service_items", {"item_code": "_Test Non Stock Item", "qty": 1, "rate": 0})
		self.assertRaises(frappe.ValidationError, zero_rate.validate_service_item)
