# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_days, now

from erpnext.accounts.default_accounts import CAPITAL_WORK_IN_PROGRESS, set_default_account
from erpnext.assets.doctype.asset.test_asset import create_asset
from erpnext.setup.doctype.employee.test_employee import make_employee
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.tests.utils import ERPNextTestSuite


class TestAssetMovement(ERPNextTestSuite):
	def setUp(self):
		set_default_account("_Test Company", CAPITAL_WORK_IN_PROGRESS, "CWIP Account - _TC")

	def test_movement(self):
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=100000.0, location="Test Location")

		asset_name = frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name")
		asset = frappe.get_doc("Asset", asset_name)
		asset.calculate_depreciation = 1
		asset.available_for_use_date = "2020-06-06"
		asset.purchase_date = "2020-06-06"
		asset.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 10000,
				"next_depreciation_date": "2020-12-31",
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 3,
				"frequency_of_depreciation": 10,
			},
		)

		if asset.docstatus == 0:
			asset.submit()

		create_asset_movement(
			purpose="Transfer",
			company=asset.company,
			assets=[
				{
					"asset": asset.name,
					"source_location": "Test Location",
					"target_location": "Test Location 2",
				}
			],
			reference_doctype="Purchase Receipt",
			reference_name=pr.name,
		)
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "location"), "Test Location 2")

		movement1 = create_asset_movement(
			purpose="Transfer",
			company=asset.company,
			assets=[
				{
					"asset": asset.name,
					"source_location": "Test Location 2",
					"target_location": "Test Location",
				}
			],
			reference_doctype="Purchase Receipt",
			reference_name=pr.name,
		)
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "location"), "Test Location")

		movement1.cancel()
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "location"), "Test Location 2")

		employee = make_employee("testassetmovemp@example.com", company="_Test Company")
		# an asset without a custodian is issued with no From Employee
		create_asset_movement(
			purpose="Transfer and Issue",
			company=asset.company,
			assets=[
				{
					"asset": asset.name,
					"source_location": "Test Location 2",
					"target_location": "Test Location",
					"to_employee": employee,
				}
			],
			reference_doctype="Purchase Receipt",
			reference_name=pr.name,
		)
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "location"), "Test Location")
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "custodian"), employee)

		movement = create_asset_movement(
			purpose="Transfer and Issue",
			company=asset.company,
			assets=[{"asset": asset.name, "target_location": "Test Location 2", "to_employee": employee}],
			do_not_save=1,
		)
		self.assertRaisesRegex(frappe.ValidationError, "From Employee is required", movement.insert)

		create_asset_movement(
			purpose="Receipt",
			company=asset.company,
			assets=[{"asset": asset.name, "from_employee": employee, "target_location": "Test Location 2"}],
			reference_doctype="Purchase Receipt",
			reference_name=pr.name,
		)

		# after receiving, asset should belong to a location not at an employee
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "location"), "Test Location 2")

	def test_last_movement_cancellation(self):
		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=100000.0, location="Test Location")

		asset_name = frappe.db.get_value("Asset", {"purchase_receipt": pr.name}, "name")
		asset = frappe.get_doc("Asset", asset_name)
		asset.calculate_depreciation = 1
		asset.available_for_use_date = "2020-06-06"
		asset.purchase_date = "2020-06-06"
		asset.append(
			"finance_books",
			{
				"expected_value_after_useful_life": 10000,
				"next_depreciation_date": "2020-12-31",
				"depreciation_method": "Straight Line",
				"total_number_of_depreciations": 3,
				"frequency_of_depreciation": 10,
			},
		)
		if asset.docstatus == 0:
			asset.submit()

		movement = frappe.get_doc({"doctype": "Asset Movement", "reference_name": pr.name})
		self.assertRaises(frappe.ValidationError, movement.cancel)

		movement1 = create_asset_movement(
			purpose="Transfer",
			company=asset.company,
			assets=[
				{
					"asset": asset.name,
					"source_location": "Test Location",
					"target_location": "Test Location 2",
				}
			],
			reference_doctype="Purchase Receipt",
			reference_name=pr.name,
		)
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "location"), "Test Location 2")

		movement1.cancel()
		self.assertEqual(frappe.db.get_value("Asset", asset.name, "location"), "Test Location")

	def test_location_and_custodian_are_resolved_separately(self):
		employee = make_employee("testassetmovemp@example.com", company="_Test Company")
		asset = create_asset(location="Test Location", submit=1)
		issue_and_transfer = [
			("Issue", {"to_employee": employee}),
			("Transfer", {"source_location": "Test Location", "target_location": "Test Location 2"}),
		]
		for purpose, row in issue_and_transfer:
			create_asset_movement(
				purpose=purpose, company=asset.company, assets=[{"asset": asset.name, **row}]
			)

		self.assertEqual(get_location_and_custodian(asset.name), ("Test Location 2", employee))

		asset = create_asset(location="Test Location", submit=1)
		movements = [
			create_asset_movement(
				purpose=purpose, company=asset.company, assets=[{"asset": asset.name, **row}]
			)
			for purpose, row in reversed(issue_and_transfer)
		]
		movements[0].cancel()

		self.assertEqual(get_location_and_custodian(asset.name), ("Test Location", employee))

	def test_return_to_current_location_logs_custodian_removal(self):
		employee = make_employee("testassetmovemp@example.com", company="_Test Company")
		asset = create_asset(location="Test Location", submit=1)
		for purpose, row in (
			("Issue", {"to_employee": employee}),
			("Receipt", {"target_location": "Test Location"}),
		):
			create_asset_movement(
				purpose=purpose, company=asset.company, assets=[{"asset": asset.name, **row}]
			)

		self.assertFalse(frappe.db.get_value("Asset", asset.name, "custodian"))
		latest_activity = frappe.get_all(
			"Asset Activity",
			filters={"asset": asset.name},
			pluck="subject",
			order_by="creation desc",
			limit=1,
		)
		self.assertIn("returned by Employee", latest_activity[0])

	def test_movement_of_disposed_asset_is_refused(self):
		employee = make_employee("testassetmovemp@example.com", company="_Test Company")
		asset = create_asset(location="Test Location", submit=1)
		asset.db_set("status", "Scrapped")

		for purpose, row in (
			("Issue", {"to_employee": employee}),
			("Receipt", {"target_location": "Test Location 2"}),
		):
			movement = create_asset_movement(
				purpose=purpose, company=asset.company, assets=[{"asset": asset.name, **row}], do_not_save=1
			)
			self.assertRaisesRegex(frappe.ValidationError, "cannot be moved", movement.insert)

	def test_same_asset_twice_is_refused(self):
		asset = create_asset(location="Test Location", submit=1)
		movement = create_asset_movement(
			purpose="Transfer",
			company=asset.company,
			assets=[
				{
					"asset": asset.name,
					"source_location": "Test Location",
					"target_location": "Test Location 2",
				}
			]
			* 2,
			do_not_save=1,
		)
		self.assertRaisesRegex(frappe.ValidationError, "already added", movement.insert)

	def test_movement_transaction_date(self):
		asset = create_asset(item_code="Macbook Pro", do_not_save=1)
		asset.save().submit()

		asset_creation_date = frappe.db.get_value(
			"Asset Movement",
			[["Asset Movement Item", "asset", "=", asset.name], ["docstatus", "=", 1]],
			"transaction_date",
		)
		asset_movement = create_asset_movement(
			purpose="Transfer",
			company=asset.company,
			assets=[
				{
					"asset": asset.name,
					"source_location": "Test Location",
					"target_location": "Test Location 2",
				}
			],
			transaction_date=add_days(asset_creation_date, -1),
			do_not_save=True,
		)
		self.assertRaises(frappe.ValidationError, asset_movement.save)


def create_asset_movement(**args):
	args = frappe._dict(args)

	if not args.transaction_date:
		args.transaction_date = now()

	movement = frappe.new_doc("Asset Movement")
	movement.update(
		{
			"assets": args.assets,
			"transaction_date": args.transaction_date,
			"company": args.company,
			"purpose": args.purpose or "Receipt",
			"reference_doctype": args.reference_doctype,
			"reference_name": args.reference_name,
		}
	)
	if not args.do_not_save:
		movement.insert(ignore_if_duplicate=True)
		if not args.do_not_submit:
			movement.submit()

	return movement


def get_location_and_custodian(asset: str) -> tuple[str, str]:
	return tuple(frappe.db.get_value("Asset", asset, ["location", "custodian"]))
