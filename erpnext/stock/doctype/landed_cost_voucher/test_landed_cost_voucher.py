# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_to_date, flt, now, nowtime, today

from erpnext.accounts.doctype.account.test_account import create_account, get_inventory_account
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.accounts.utils import update_gl_entries_after
from erpnext.assets.doctype.asset.test_asset import create_asset_category, create_fixed_asset_item
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
	get_gl_entries,
	make_purchase_receipt,
)
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_serial_nos_from_bundle,
)
from erpnext.stock.serial_batch_bundle import SerialNoValuation


class TestLandedCostVoucher(FrappeTestCase):
	def test_landed_cost_uses_discounted_purchase_values(self):
		for make_purchase in (make_purchase_receipt, make_purchase_invoice):
			for apply_discount_on in ("Net Total", "Grand Total"):
				with self.subTest(purchase=make_purchase.__name__, apply_discount_on=apply_discount_on):
					lcv = frappe.new_doc("Landed Cost Voucher")
					lcv.company = "_Test Company"
					lcv.distribute_charges_based_on = "Amount"
					for discount in (40, 0, 100):
						purchase = make_purchase(qty=2, rate=100, update_stock=1, do_not_save=True)
						purchase.apply_discount_on = apply_discount_on
						purchase.additional_discount_percentage = discount
						purchase.items[0].allow_zero_valuation_rate = 1
						purchase.insert()
						purchase.submit()
						lcv.append(
							"purchase_receipts",
							{
								"receipt_document_type": purchase.doctype,
								"receipt_document": purchase.name,
							},
						)

					lcv.get_items_from_purchase_receipts()
					self.assertEqual([item.amount for item in lcv.items], [120, 200, 0])
					self.assertEqual([item.rate for item in lcv.items], [60, 100, 0])
					lcv.append("taxes", {"amount": 80})
					lcv.total_taxes_and_charges = 80
					lcv.set_applicable_charges_on_item()
					self.assertEqual([item.applicable_charges for item in lcv.items], [30, 50, 0])

	def test_landed_cost_rejects_offsetting_purchase_and_return_amounts(self):
		for make_purchase in (make_purchase_receipt, make_purchase_invoice):
			with self.subTest(purchase=make_purchase.__name__):
				purchase = make_purchase(qty=2, rate=100, update_stock=1, do_not_save=True)
				purchase.apply_discount_on = "Grand Total"
				purchase.additional_discount_percentage = 50
				purchase.insert()
				purchase.submit()
				original = make_purchase(qty=1, rate=100, update_stock=1)
				purchase_return = make_purchase(
					qty=-1, rate=100, update_stock=1, is_return=1, return_against=original.name
				)
				lcv = make_landed_cost_voucher(
					receipt_document_type=purchase.doctype,
					receipt_document=purchase.name,
					charges=80,
					do_not_save=True,
				)
				lcv.append(
					"purchase_receipts",
					{
						"receipt_document_type": purchase_return.doctype,
						"receipt_document": purchase_return.name,
					},
				)
				lcv.get_items_from_purchase_receipts()
				self.assertEqual([item.amount for item in lcv.items], [100, -100])
				with self.assertRaisesRegex(frappe.ValidationError, "of all items is zero"):
					lcv.insert()
				lcv.distribute_charges_based_on = "Qty"
				lcv.insert()
				self.assertEqual([item.applicable_charges for item in lcv.items], [160, -80])

	def test_landed_cost_rejects_fully_discounted_purchase(self):
		for make_purchase in (make_purchase_receipt, make_purchase_invoice):
			with self.subTest(purchase=make_purchase.__name__):
				purchase = make_purchase(qty=2, rate=100, update_stock=1, do_not_save=True)
				purchase.apply_discount_on = "Net Total"
				purchase.additional_discount_percentage = 100
				purchase.items[0].allow_zero_valuation_rate = 1
				purchase.insert()
				purchase.submit()
				lcv = make_landed_cost_voucher(
					receipt_document_type=purchase.doctype,
					receipt_document=purchase.name,
					charges=80,
					do_not_save=True,
				)
				with self.assertRaisesRegex(frappe.ValidationError, "of all items is zero"):
					lcv.insert()
				lcv.distribute_charges_based_on = "Qty"
				lcv.insert()
				self.assertEqual([item.applicable_charges for item in lcv.items], [80])

	def test_landed_cost_rejects_amounts_that_cancel_to_float_residue(self):
		lcv = frappe.new_doc("Landed Cost Voucher")
		lcv.company = "_Test Company"
		lcv.distribute_charges_based_on = "Amount"
		for amount in (100.10, 200.20, -300.30):
			lcv.append("items", {"item_code": "_Test Item", "qty": 1, "amount": amount})
		lcv.append("taxes", {"amount": 80})
		lcv.total_taxes_and_charges = 80

		self.assertNotEqual(sum(item.amount for item in lcv.items), 0)
		with self.assertRaisesRegex(frappe.ValidationError, "of all items is zero"):
			lcv.set_applicable_charges_on_item()

<<<<<<< HEAD
=======
	def test_get_vendor_invoices_runs(self):
		# get_vendor_invoice_query filters unclaimed vendor invoices; the threshold moved from a HAVING
		# (which referenced a SELECT alias with no GROUP BY -- invalid on Postgres) to a WHERE.
		from erpnext.stock.doctype.landed_cost_voucher.landed_cost_voucher import get_vendor_invoices

		pi = make_purchase_invoice(item_code="_Test Non Stock Item", qty=1, rate=100)

		rows = get_vendor_invoices(
			"Purchase Invoice", "", "name", 0, 20, {"company": "_Test Company", "name": pi.name}
		)
		self.assertTrue(any(r[0] == pi.name for r in rows))

	def test_vendor_invoice_search_applies_company_user_permission(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		from erpnext.stock.doctype.landed_cost_voucher.landed_cost_voucher import get_vendor_invoices

		vendor_invoice = make_purchase_invoice(item_code="_Test Non Stock Item", qty=1, rate=100).name
		filters = {"company": "_Test Company", "name": vendor_invoice}
		self.addCleanup(frappe.set_user, "Administrator")

		for company, expected in (("_Test Company 1", []), ("_Test Company", [vendor_invoice])):
			user = create_user(f"lcv-vendor-{frappe.scrub(company)}@example.com", "Purchase User")
			if not frappe.db.exists("User Permission", {"user": user.name, "allow": "Company"}):
				add_user_permission("Company", company, user.name)
			frappe.set_user(user.name)
			rows = get_vendor_invoices("Purchase Invoice", "", "name", 0, 20, filters)
			self.assertEqual([row[0] for row in rows], expected)
			frappe.set_user("Administrator")

	def make_claiming_voucher(self, receipt, vendor_invoice, amount):
		lcv = make_landed_cost_voucher(
			receipt_document_type=receipt.doctype,
			receipt_document=receipt.name,
			charges=amount,
			do_not_save=True,
		)
		lcv.append("vendor_invoices", {"vendor_invoice": vendor_invoice, "amount": amount})
		return lcv

	def test_vendor_invoice_claims_add_up_and_are_capped(self):
		receipt = make_purchase_receipt(qty=10, rate=100)
		vendor_invoice = make_purchase_invoice(item_code="_Test Non Stock Item", qty=1, rate=1000).name

		first = self.make_claiming_voucher(receipt, vendor_invoice, 400)
		first.insert()
		first.submit()
		second = self.make_claiming_voucher(receipt, vendor_invoice, 600)
		second.insert()
		second.submit()
		self.assertEqual(
			frappe.db.get_value("Purchase Invoice", vendor_invoice, "claimed_landed_cost_amount"), 1000
		)

		first.cancel()
		self.assertEqual(
			frappe.db.get_value("Purchase Invoice", vendor_invoice, "claimed_landed_cost_amount"), 600
		)

		self.assertRaises(
			frappe.ValidationError, self.make_claiming_voucher(receipt, vendor_invoice, 5000).insert
		)

	def test_vendor_invoice_row_without_amount_claims_unclaimed_amount(self):
		receipt = make_purchase_receipt(qty=10, rate=100)
		vendor_invoice = make_purchase_invoice(item_code="_Test Non Stock Item", qty=1, rate=1000).name

		lcv = self.make_claiming_voucher(receipt, vendor_invoice, 1000)
		lcv.vendor_invoices[0].amount = 0
		lcv.insert()
		self.assertEqual(lcv.vendor_invoices[0].amount, 1000)

<<<<<<< HEAD
>>>>>>> 22c60e0 (test: landed cost vendor invoice row without amount claims the unclaimed amount)
=======
	def test_vendor_invoice_change_refetches_amount_left_unchanged(self):
		receipt = make_purchase_receipt(qty=10, rate=100)
		first = make_purchase_invoice(item_code="_Test Non Stock Item", qty=1, rate=1000).name
		second = make_purchase_invoice(item_code="_Test Non Stock Item", qty=1, rate=600).name

		lcv = self.make_claiming_voucher(receipt, first, 1000)
		lcv.insert()
		lcv.vendor_invoices[0].vendor_invoice = second
		lcv.save()
		self.assertEqual(lcv.vendor_invoices[0].amount, 600)

		lcv.vendor_invoices[0].vendor_invoice = first
		lcv.vendor_invoices[0].amount = 400
		lcv.save()
		self.assertEqual(lcv.vendor_invoices[0].amount, 400)

>>>>>>> 832801c (test: landed cost claim follows a changed vendor invoice)
	def test_stock_account_cannot_be_charge_account(self):
		receipt = make_purchase_receipt(qty=10, rate=100)
		stock_account = frappe.db.get_value(
			"Account", {"company": receipt.company, "account_type": "Stock", "is_group": 0}, "name"
		)

		lcv = make_landed_cost_voucher(
			receipt_document_type=receipt.doctype,
			receipt_document=receipt.name,
			charges=100,
			expense_account=stock_account,
			do_not_save=True,
		)
		self.assertRaises(frappe.ValidationError, lcv.insert)

	def test_purchase_and_return_with_qty_based_charges_can_be_submitted(self):
		purchase = make_purchase_receipt(qty=2, rate=100)
		original = make_purchase_receipt(qty=1, rate=100)
		purchase_return = make_purchase_receipt(qty=-1, rate=100, is_return=1, return_against=original.name)
		lcv = make_landed_cost_voucher(
			receipt_document_type=purchase.doctype,
			receipt_document=purchase.name,
			charges=80,
			distribute_charges_based_on="Qty",
			do_not_save=True,
		)
		lcv.append(
			"purchase_receipts",
			{"receipt_document_type": purchase_return.doctype, "receipt_document": purchase_return.name},
		)
		lcv.get_items_from_purchase_receipts()
		lcv.insert()
		lcv.submit()

		self.assertEqual(sorted(item.applicable_charges for item in lcv.items), sorted([160, -80]))

	def test_return_only_voucher_with_qty_based_charges_can_be_submitted(self):
		original = make_purchase_receipt(qty=1, rate=100)
		purchase_return = make_purchase_receipt(qty=-1, rate=100, is_return=1, return_against=original.name)
		lcv = make_landed_cost_voucher(
			receipt_document_type=purchase_return.doctype,
			receipt_document=purchase_return.name,
			charges=80,
			distribute_charges_based_on="Qty",
			do_not_save=True,
		)
		lcv.get_items_from_purchase_receipts()
		lcv.insert()
		lcv.submit()

		self.assertEqual([item.applicable_charges for item in lcv.items], [80])

	def test_rounding_difference_stays_off_return_rows(self):
		purchase = make_purchase_receipt(qty=10000, rate=1, do_not_save=True)
		for _i in range(2):
			purchase.append("items", purchase.items[0].as_dict().copy().update({"name": None}))
		purchase.insert()
		purchase.submit()
		original = make_purchase_receipt(qty=1, rate=1)
		purchase_return = make_purchase_receipt(qty=-1, rate=1, is_return=1, return_against=original.name)
		lcv = make_landed_cost_voucher(
			receipt_document_type=purchase.doctype,
			receipt_document=purchase.name,
			charges=100,
			distribute_charges_based_on="Qty",
			do_not_save=True,
		)
		lcv.append(
			"purchase_receipts",
			{"receipt_document_type": purchase_return.doctype, "receipt_document": purchase_return.name},
		)
		lcv.get_items_from_purchase_receipts()
		lcv.insert()
		lcv.submit()

		charges = sorted(item.applicable_charges for item in lcv.items)
		self.assertEqual(charges, [0, 33.33, 33.33, 33.34])

	def test_manual_distribution_refuses_negative_charges(self):
		receipt = make_purchase_receipt(qty=10, rate=100, do_not_save=True)
		receipt.append(
			"items",
			receipt.items[0]
			.as_dict()
			.copy()
			.update({"name": None, "qty": 1, "received_qty": 1, "stock_qty": 1}),
		)
		receipt.insert()
		receipt.submit()

		lcv = make_landed_cost_voucher(
			receipt_document_type=receipt.doctype,
			receipt_document=receipt.name,
			charges=100,
			distribute_charges_based_on="Distribute Manually",
			do_not_save=True,
		)
		lcv.get_items_from_purchase_receipts()
		lcv.items[0].applicable_charges = 300
		lcv.items[1].applicable_charges = -200
		lcv.insert()
		self.assertRaises(frappe.ValidationError, lcv.submit)

	def make_receipt_with_rows(self, row_count):
		receipt = make_purchase_receipt(qty=1, rate=100, do_not_save=True)
		for _i in range(row_count - 1):
			receipt.append("items", receipt.items[0].as_dict().copy().update({"name": None}))
		receipt.insert()
		receipt.submit()
		return receipt

	def test_small_charge_distribution_has_no_negative_share(self):
		receipt = self.make_receipt_with_rows(7)
		lcv = make_landed_cost_voucher(
			receipt_document_type=receipt.doctype,
			receipt_document=receipt.name,
			charges=0.04,
			distribute_charges_based_on="Qty",
			do_not_save=True,
		)
		lcv.insert()
		lcv.submit()

		shares = [flt(row.applicable_charges) for row in lcv.items]
		self.assertTrue(all(share >= 0 for share in shares))
		self.assertEqual(flt(sum(shares), 2), 0.04)

	def test_manual_rounding_difference_keeps_shares_non_negative(self):
		receipt = self.make_receipt_with_rows(2)
		lcv = make_landed_cost_voucher(
			receipt_document_type=receipt.doctype,
			receipt_document=receipt.name,
			charges=100,
			distribute_charges_based_on="Distribute Manually",
			do_not_save=True,
		)
		lcv.get_items_from_purchase_receipts()
		lcv.items[0].applicable_charges = 100.01
		lcv.items[1].applicable_charges = 0
		lcv.insert()
		lcv.submit()

		self.assertEqual([flt(row.applicable_charges) for row in lcv.items], [100.0, 0.0])

<<<<<<< HEAD
=======
	def test_receipt_reads_need_document_access(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		vendor_invoice = make_purchase_invoice(item_code="_Test Non Stock Item", qty=1, rate=1000).name
		lcv = frappe.new_doc("Landed Cost Voucher")
		lcv.company = "_Test Company"

		self.assertRaises(frappe.ValidationError, lcv.get_receipt_document_details, "Sales Invoice", "X")

		user = create_user("test_lcv_reader@example.com", "Stock Manager")
		stock_user = create_user("test_lcv_stock_user@example.com", "Stock User")
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(stock_user.name)
		self.assertRaises(
			frappe.PermissionError, lcv.get_receipt_document_details, "Purchase Invoice", vendor_invoice
		)

		frappe.set_user(user.name)
		details = lcv.get_receipt_document_details("Purchase Invoice", vendor_invoice)
		self.assertEqual(details.grand_total, 1000)
		self.assertRaises(frappe.PermissionError, lcv.get_vendor_invoice_amount, vendor_invoice)
		lcv.append("vendor_invoices", {"vendor_invoice": vendor_invoice})
		self.assertRaises(frappe.PermissionError, lcv.set_vendor_invoice_amounts)

>>>>>>> 48eee04 (test: a blank landed cost claim needs invoice read access)
	def test_get_items_needs_receipt_access(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		receipt = make_purchase_receipt(qty=2, rate=100)
		lcv = frappe.new_doc("Landed Cost Voucher")
		lcv.company = "_Test Company"
		lcv.append("purchase_receipts", {"receipt_document_type": "Sales Invoice", "receipt_document": "X"})
		self.assertRaises(frappe.ValidationError, lcv.get_items_from_purchase_receipts)

		lcv.purchase_receipts[0].update(
			{"receipt_document_type": "Purchase Receipt", "receipt_document": receipt.name}
		)
		users = {}
		for company in ("_Test Company 1", "_Test Company"):
			users[company] = create_user(
				f"lcv-items-{frappe.scrub(company)}@example.com", "Stock Manager"
			).name
			if not frappe.db.exists("User Permission", {"user": users[company], "allow": "Company"}):
				add_user_permission("Company", company, users[company])

		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(users["_Test Company 1"])
		self.assertRaises(frappe.PermissionError, lcv.get_items_from_purchase_receipts)

		frappe.set_user(users["_Test Company"])
		lcv.get_items_from_purchase_receipts()
		self.assertEqual([item.item_code for item in lcv.items], ["_Test Item"])

	def test_stock_manager_gets_items_from_purchase_invoice(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		invoice = make_purchase_invoice(qty=2, rate=100, update_stock=1)
		lcv = frappe.new_doc("Landed Cost Voucher")
		lcv.company = "_Test Company"
		lcv.append(
			"purchase_receipts",
			{"receipt_document_type": "Purchase Invoice", "receipt_document": invoice.name},
		)

		stock_manager = create_user("lcv-invoice-stock-manager@example.com", "Stock Manager", "Stock User")
		other_company_user = create_user(
			"lcv-invoice-other-company@example.com", "Stock Manager", "Stock User"
		)
		if not frappe.db.exists("User Permission", {"user": other_company_user.name, "allow": "Company"}):
			add_user_permission("Company", "_Test Company 1", other_company_user.name)
		stock_user = create_user("lcv-invoice-stock-user@example.com", "Stock User")

		self.addCleanup(frappe.set_user, "Administrator")
		for user in (other_company_user, stock_user):
			frappe.set_user(user.name)
			self.assertRaises(frappe.PermissionError, lcv.get_items_from_purchase_receipts)

		frappe.set_user(stock_manager.name)
		lcv.get_items_from_purchase_receipts()
		self.assertEqual([(item.item_code, item.qty) for item in lcv.items], [("_Test Item", 2)])

	def test_landed_cost_voucher(self):
		frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 1)

		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			get_multiple_items=True,
			get_taxes_and_charges=True,
		)

		last_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": pr.doctype,
				"voucher_no": pr.name,
				"item_code": "_Test Item",
				"warehouse": "Stores - TCP1",
				"is_cancelled": 0,
			},
			fieldname=["qty_after_transaction", "stock_value"],
			as_dict=1,
		)

		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company)

		pr_lc_value = frappe.db.get_value(
			"Purchase Receipt Item", {"parent": pr.name}, "landed_cost_voucher_amount"
		)
		self.assertEqual(pr_lc_value, 25.0)

		last_sle_after_landed_cost = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": pr.doctype,
				"voucher_no": pr.name,
				"item_code": "_Test Item",
				"warehouse": "Stores - TCP1",
				"is_cancelled": 0,
			},
			fieldname=["qty_after_transaction", "stock_value"],
			as_dict=1,
		)

		self.assertEqual(last_sle.qty_after_transaction, last_sle_after_landed_cost.qty_after_transaction)
		self.assertEqual(last_sle_after_landed_cost.stock_value - last_sle.stock_value, 25.0)

		# assert after submit
		self.assertPurchaseReceiptLCVGLEntries(pr)

		# Mess up cancelled SLE modified timestamp to check
		# if they aren't effective in any business logic.
		frappe.db.set_value(
			"Stock Ledger Entry",
			{"is_cancelled": 1, "voucher_type": pr.doctype, "voucher_no": pr.name},
			"is_cancelled",
			1,
			modified=add_to_date(now(), hours=1, as_datetime=True, as_string=True),
		)

		items, warehouses = pr.get_items_and_warehouses()
		update_gl_entries_after(pr.posting_date, pr.posting_time, warehouses, items, company=pr.company)

		# reassert after reposting
		self.assertPurchaseReceiptLCVGLEntries(pr)

	def assertPurchaseReceiptLCVGLEntries(self, pr):
		gl_entries = get_gl_entries("Purchase Receipt", pr.name)

		self.assertTrue(gl_entries)

		stock_in_hand_account = get_inventory_account(pr.company, pr.get("items")[0].warehouse)
		fixed_asset_account = get_inventory_account(pr.company, pr.get("items")[1].warehouse)

		if stock_in_hand_account == fixed_asset_account:
			expected_values = {
				stock_in_hand_account: [800.0, 0.0],
				"Stock Received But Not Billed - TCP1": [0.0, 500.0],
				"Expenses Included In Valuation - TCP1": [0.0, 50.0],
				"_Test Account Customs Duty - TCP1": [0.0, 150],
				"_Test Account Shipping Charges - TCP1": [0.0, 100.00],
			}
		else:
			expected_values = {
				stock_in_hand_account: [400.0, 0.0],
				fixed_asset_account: [400.0, 0.0],
				"Stock Received But Not Billed - TCP1": [0.0, 500.0],
				"Expenses Included In Valuation - TCP1": [0.0, 300.0],
			}

		for gle in gl_entries:
			if not gle.get("is_cancelled"):
				self.assertEqual(
					expected_values[gle.account][0], gle.debit, msg=f"incorrect debit for {gle.account}"
				)
				self.assertEqual(
					expected_values[gle.account][1], gle.credit, msg=f"incorrect credit for {gle.account}"
				)

	def test_landed_cost_voucher_stock_impact(self):
		"Test impact of LCV on future stock balances."
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item("LCV Stock Item", {"is_stock_item": 1})
		warehouse = "Stores - _TC"

		pr1 = make_purchase_receipt(
			item_code=item.name,
			warehouse=warehouse,
			qty=500,
			rate=80,
			posting_date=add_days(frappe.utils.nowdate(), -2),
		)
		pr2 = make_purchase_receipt(
			item_code=item.name,
			warehouse=warehouse,
			qty=100,
			rate=80,
			posting_date=frappe.utils.nowdate(),
		)

		last_sle = frappe.db.get_value(  # SLE of second PR
			"Stock Ledger Entry",
			{
				"voucher_type": pr2.doctype,
				"voucher_no": pr2.name,
				"item_code": item.name,
				"warehouse": warehouse,
				"is_cancelled": 0,
			},
			fieldname=["qty_after_transaction", "stock_value"],
			as_dict=1,
		)

		create_landed_cost_voucher("Purchase Receipt", pr1.name, pr1.company)

		last_sle_after_landed_cost = frappe.db.get_value(  # SLE of second PR after LCV's effect
			"Stock Ledger Entry",
			{
				"voucher_type": pr2.doctype,
				"voucher_no": pr2.name,
				"item_code": item.name,
				"warehouse": warehouse,
				"is_cancelled": 0,
			},
			fieldname=["qty_after_transaction", "stock_value"],
			as_dict=1,
		)

		self.assertEqual(last_sle.qty_after_transaction, last_sle_after_landed_cost.qty_after_transaction)
		self.assertEqual(last_sle_after_landed_cost.stock_value - last_sle.stock_value, 50.0)

	def test_lcv_validates_company(self):
		from erpnext import is_perpetual_inventory_enabled
		from erpnext.accounts.doctype.account.test_account import create_account
		from erpnext.stock.doctype.landed_cost_voucher.landed_cost_voucher import (
			IncorrectCompanyValidationError,
		)

		company_a = "_Test Company"
		company_b = "_Test Company with perpetual inventory"

		srbnb = create_account(
			account_name="Stock Received But Not Billed",
			account_type="Stock Received But Not Billed",
			parent_account="Stock Liabilities - _TC",
			company=company_a,
			account_currency="INR",
		)

		epi = is_perpetual_inventory_enabled(company_a)
		company_doc = frappe.get_doc("Company", company_a)
		old_inventory_account = company_doc.default_inventory_account
		company_doc.enable_perpetual_inventory = 1
		company_doc.stock_received_but_not_billed = srbnb
		company_doc.default_inventory_account = "Stock In Hand - _TC"
		company_doc.save()

		pr = make_purchase_receipt(
			company=company_a,
			warehouse="Stores - _TC",
			qty=1,
			rate=100,
		)

		lcv = make_landed_cost_voucher(
			company=company_b,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=50,
			do_not_save=True,
		)

		self.assertRaises(IncorrectCompanyValidationError, lcv.validate_receipt_documents)
		lcv.company = company_a

		self.assertRaises(IncorrectCompanyValidationError, lcv.validate_expense_accounts)
		lcv.taxes[0].expense_account = get_expense_account(company_a)

		lcv.save()
		distribute_landed_cost_on_items(lcv)
		lcv.submit()

		frappe.db.set_value(
			"Company",
			company_a,
			{"enable_perpetual_inventory": epi, "default_inventory_account": old_inventory_account},
		)
		frappe.local.enable_perpetual_inventory = {}

	def test_landed_cost_voucher_for_zero_purchase_rate(self):
		"Test impact of LCV on future stock balances."
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item("LCV Stock Item", {"is_stock_item": 1})
		warehouse = "Stores - _TC"

		pr = make_purchase_receipt(
			item_code=item.name,
			warehouse=warehouse,
			qty=10,
			rate=0,
			posting_date=add_days(frappe.utils.nowdate(), -2),
		)

		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "is_cancelled": 0},
				"stock_value_difference",
			),
			0,
		)

		lcv = make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=100,
			distribute_charges_based_on="Distribute Manually",
			do_not_save=True,
		)

		lcv.get_items_from_purchase_receipts()
		lcv.items[0].applicable_charges = 100
		lcv.save()
		lcv.submit()

		self.assertTrue(
			frappe.db.exists(
				"Stock Ledger Entry",
				{"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "is_cancelled": 0},
			)
		)
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "is_cancelled": 0},
				"stock_value_difference",
			),
			100,
		)

	def test_landed_cost_voucher_against_purchase_invoice(self):
		pi = make_purchase_invoice(
			update_stock=1,
			posting_date=frappe.utils.nowdate(),
			posting_time=frappe.utils.nowtime(),
			cash_bank_account="Cash - TCP1",
			company="_Test Company with perpetual inventory",
			supplier_warehouse="Work In Progress - TCP1",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
		)

		last_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": pi.doctype,
				"voucher_no": pi.name,
				"item_code": "_Test Item",
				"warehouse": "Stores - TCP1",
			},
			fieldname=["qty_after_transaction", "stock_value"],
			as_dict=1,
		)

		create_landed_cost_voucher("Purchase Invoice", pi.name, pi.company)

		pi_lc_value = frappe.db.get_value(
			"Purchase Invoice Item", {"parent": pi.name}, "landed_cost_voucher_amount"
		)

		self.assertEqual(pi_lc_value, 50.0)

		last_sle_after_landed_cost = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": pi.doctype,
				"voucher_no": pi.name,
				"item_code": "_Test Item",
				"warehouse": "Stores - TCP1",
			},
			fieldname=["qty_after_transaction", "stock_value"],
			as_dict=1,
		)

		self.assertEqual(last_sle.qty_after_transaction, last_sle_after_landed_cost.qty_after_transaction)

		self.assertEqual(last_sle_after_landed_cost.stock_value - last_sle.stock_value, 50.0)

		gl_entries = get_gl_entries("Purchase Invoice", pi.name)

		self.assertTrue(gl_entries)
		stock_in_hand_account = get_inventory_account(pi.company, pi.get("items")[0].warehouse)

		expected_values = {
			stock_in_hand_account: [300.0, 0.0],
			"Creditors - TCP1": [0.0, 250.0],
			"Expenses Included In Valuation - TCP1": [0.0, 50.0],
		}

		for gle in gl_entries:
			if not gle.get("is_cancelled"):
				self.assertEqual(expected_values[gle.account][0], gle.debit)
				self.assertEqual(expected_values[gle.account][1], gle.credit)

	def test_landed_cost_voucher_for_serialized_item(self):
		frappe.db.set_value("Item", "_Test Serialized Item", "serial_no_series", "SNJJ.###")

		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			get_multiple_items=True,
			get_taxes_and_charges=True,
			do_not_submit=True,
		)

		pr.items[0].item_code = "_Test Serialized Item"
		pr.submit()
		pr.load_from_db()

		serial_no = get_serial_nos_from_bundle(pr.items[0].serial_and_batch_bundle)[0]

		sn_obj = SerialNoValuation(
			sle=frappe._dict(
				{
					"posting_date": today(),
					"posting_time": nowtime(),
					"item_code": "_Test Serialized Item",
					"warehouse": "Stores - TCP1",
					"serial_nos": [serial_no],
				}
			)
		)

		serial_no_rate = sn_obj.get_incoming_rate_of_serial_no(serial_no)

		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company)

		sn_obj = SerialNoValuation(
			sle=frappe._dict(
				{
					"posting_date": today(),
					"posting_time": nowtime(),
					"item_code": "_Test Serialized Item",
					"warehouse": "Stores - TCP1",
					"serial_nos": [serial_no],
				}
			)
		)

		new_serial_no_rate = sn_obj.get_incoming_rate_of_serial_no(serial_no)

		self.assertEqual(new_serial_no_rate - serial_no_rate, 5.0)

	def test_serialized_lcv_delivered(self):
		"""In some cases you'd want to deliver before you can know all the
		landed costs, this should be allowed for serial nos too.

		Case:
		                - receipt a serial no @ X rate
		                - delivery the serial no @ X rate
		                - add LCV to receipt X + Y
		                - LCV should be successful
		                - delivery should reflect X+Y valuation.
		"""
		serial_no = "LCV_TEST_SR_NO"
		item_code = "_Test Serialized Item"
		warehouse = "Stores - TCP1"

		if not frappe.db.exists("Serial No", serial_no):
			frappe.get_doc(
				{
					"doctype": "Serial No",
					"item_code": item_code,
					"serial_no": serial_no,
				}
			).insert()

		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse=warehouse,
			qty=1,
			rate=200,
			item_code=item_code,
			serial_no=[serial_no],
		)

		sn_obj = SerialNoValuation(
			sle=frappe._dict(
				{
					"posting_date": today(),
					"posting_time": nowtime(),
					"item_code": "_Test Serialized Item",
					"warehouse": "Stores - TCP1",
					"serial_nos": [serial_no],
				}
			)
		)

		serial_no_rate = sn_obj.get_incoming_rate_of_serial_no(serial_no)

		# deliver it before creating LCV
		dn = create_delivery_note(
			item_code=item_code,
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			serial_no=[serial_no],
			qty=1,
			rate=500,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
		)

		charges = 10
		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company, charges=charges)
		new_purchase_rate = serial_no_rate + charges

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			filters={
				"voucher_no": dn.name,
				"voucher_type": dn.doctype,
				"is_cancelled": 0,  # LCV cancels with same name.
			},
			fieldname="stock_value_difference",
		)

		# reposting should update the purchase rate in future delivery
		self.assertEqual(stock_value_difference, -new_purchase_rate)

	def test_landed_cost_voucher_for_odd_numbers(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			do_not_save=True,
		)
		pr.items[0].cost_center = "Main - TCP1"
		for _x in range(2):
			pr.append(
				"items",
				{
					"item_code": "_Test Item",
					"warehouse": "Stores - TCP1",
					"cost_center": "Main - TCP1",
					"qty": 5,
					"rate": 50,
				},
			)
		pr.submit()

		lcv = create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company, 123.22)

		self.assertEqual(flt(lcv.items[0].applicable_charges, 2), 41.07)
		self.assertEqual(flt(lcv.items[2].applicable_charges, 2), 41.08)

	def test_landed_cost_remainder_never_turns_an_item_negative(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			qty=1,
			rate=100,
			do_not_save=True,
		)
		pr.items[0].cost_center = "Main - TCP1"
		for rate in (100, 100, 1):
			pr.append(
				"items",
				{
					"item_code": "_Test Item",
					"warehouse": "Stores - TCP1",
					"cost_center": "Main - TCP1",
					"qty": 1,
					"rate": rate,
				},
			)
		pr.submit()

		lcv = create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company, 0.2)

		self.assertEqual([flt(item.applicable_charges, 2) for item in lcv.items], [0.07, 0.07, 0.06, 0.0])

	def test_multiple_landed_cost_voucher_against_pr(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Stores - TCP1",
			do_not_save=True,
		)

		pr.append(
			"items",
			{
				"item_code": "_Test Item",
				"warehouse": "Stores - TCP1",
				"cost_center": "Main - TCP1",
				"qty": 5,
				"rate": 100,
			},
		)

		pr.submit()

		lcv1 = make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=100,
			do_not_save=True,
		)

		lcv1.insert()
		lcv1.set("items", [lcv1.get("items")[0]])
		distribute_landed_cost_on_items(lcv1)

		lcv1.submit()

		lcv2 = make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=100,
			do_not_save=True,
		)

		lcv2.insert()
		lcv2.set("items", [lcv2.get("items")[1]])
		distribute_landed_cost_on_items(lcv2)

		lcv2.submit()

		pr.load_from_db()

		self.assertEqual(pr.items[0].landed_cost_voucher_amount, 100)
		self.assertEqual(pr.items[1].landed_cost_voucher_amount, 100)

	def test_landed_cost_of_all_receipt_rows_read_in_one_query(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Stores - TCP1",
			do_not_save=True,
		)
		for qty in (5, 10):
			pr.append(
				"items",
				{
					"item_code": "_Test Item",
					"warehouse": "Stores - TCP1",
					"cost_center": "Main - TCP1",
					"qty": qty,
					"rate": 100,
				},
			)
		pr.submit()

		make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=350,
		)

		pr.load_from_db()
		for row in pr.items:
			row.landed_cost_voucher_amount = 0

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			pr.set_landed_cost_voucher_amount()

		landed_cost_queries = [
			call for call in queries.call_args_list if "tabLanded Cost Item" in str(call.args[0])
		]
		self.assertEqual(len(landed_cost_queries), 1)
		self.assertEqual([row.landed_cost_voucher_amount for row in pr.items], [50, 100, 200])

	def test_multi_currency_lcv(self):
		from erpnext.setup.doctype.currency_exchange.test_currency_exchange import (
			save_new_records,
			test_records,
		)

		save_new_records(test_records)

		## Create USD Shipping charges_account
		usd_shipping = create_account(
			account_name="Shipping Charges USD",
			parent_account="Duties and Taxes - TCP1",
			company="_Test Company with perpetual inventory",
			account_currency="USD",
		)

		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			supplier_warehouse="Stores - TCP1",
		)
		pr.submit()

		lcv = make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=100,
			do_not_save=True,
		)

		lcv.append(
			"taxes", {"description": "Shipping Charges", "expense_account": usd_shipping, "amount": 10}
		)

		lcv.save()
		lcv.submit()
		pr.load_from_db()

		# Considering exchange rate from USD to INR as 62.9
		self.assertEqual(lcv.total_taxes_and_charges, 729)
		self.assertEqual(pr.items[0].landed_cost_voucher_amount, 729)

		gl_entries = frappe.get_all(
			"GL Entry",
			fields=["account", "credit", "credit_in_account_currency"],
			filters={
				"voucher_no": pr.name,
				"account": ("in", ["Shipping Charges USD - TCP1", "Expenses Included In Valuation - TCP1"]),
			},
		)

		expected_gl_entries = {
			"Shipping Charges USD - TCP1": [629, 10],
			"Expenses Included In Valuation - TCP1": [100, 100],
		}

		for entry in gl_entries:
			amounts = expected_gl_entries.get(entry.account)
			self.assertEqual(entry.credit, amounts[0])
			self.assertEqual(entry.credit_in_account_currency, amounts[1])

	def test_asset_lcv(self):
		"Check if LCV for an Asset updates the Assets Gross Purchase Amount correctly."
		frappe.db.set_value(
			"Company", "_Test Company", "capital_work_in_progress_account", "CWIP Account - _TC"
		)

		if not frappe.db.exists("Asset Category", "Computers"):
			create_asset_category()

		if not frappe.db.exists("Item", "Macbook Pro"):
			create_fixed_asset_item()

		pr = make_purchase_receipt(item_code="Macbook Pro", qty=1, rate=50000)

		# check if draft asset was created
		assets = frappe.db.get_all("Asset", filters={"purchase_receipt": pr.name})
		self.assertEqual(len(assets), 1)

		lcv = make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=80,
			expense_account="Expenses Included In Valuation - _TC",
		)

		lcv.save()
		lcv.submit()

		# lcv updates amount in draft asset
		self.assertEqual(frappe.db.get_value("Asset", assets[0].name, "gross_purchase_amount"), 50080)

		# tear down
		lcv.cancel()
		pr.cancel()

	def test_landed_cost_voucher_with_serial_batch_for_legacy_pr(self):
		from erpnext.stock.doctype.item.test_item import make_item

		frappe.flags.ignore_serial_batch_bundle_validation = True
		frappe.flags.use_serial_and_batch_fields = True
		sn_item = "Test Landed Cost Voucher Serial NO for Legacy PR"
		batch_item = "Test Landed Cost Voucher Batch NO for Legacy PR"
		sn_item_doc = make_item(
			sn_item,
			{
				"has_serial_no": 1,
				"serial_no_series": "SN-TLCVSNO-.####",
				"is_stock_item": 1,
			},
		)

		batch_item_doc = make_item(
			batch_item,
			{
				"has_batch_no": 1,
				"batch_number_series": "BATCH-TLCVSNO-.####",
				"create_new_batch": 1,
				"is_stock_item": 1,
			},
		)

		serial_nos = [
			"SN-TLCVSNO-0001",
			"SN-TLCVSNO-0002",
			"SN-TLCVSNO-0003",
			"SN-TLCVSNO-0004",
			"SN-TLCVSNO-0005",
		]

		for sn in serial_nos:
			if not frappe.db.exists("Serial No", sn):
				sn_doc = frappe.get_doc(
					{
						"doctype": "Serial No",
						"item_code": sn_item,
						"serial_no": sn,
					}
				)
				sn_doc.insert()

		if not frappe.db.exists("Batch", "BATCH-TLCVSNO-0001"):
			batch_doc = frappe.get_doc(
				{
					"doctype": "Batch",
					"item": batch_item,
					"batch_id": "BATCH-TLCVSNO-0001",
				}
			)
			batch_doc.insert()

		warehouse = "_Test Warehouse - _TC"
		company = frappe.db.get_value("Warehouse", warehouse, "company")

		pr = make_purchase_receipt(
			company=company,
			warehouse=warehouse,
			item_code=sn_item,
			qty=5,
			rate=100,
			uom=sn_item_doc.stock_uom,
			stock_uom=sn_item_doc.stock_uom,
			do_not_submit=True,
		)

		pr.append(
			"items",
			{
				"item_code": batch_item,
				"item_name": batch_item,
				"description": "Test Batch Item",
				"uom": batch_item_doc.stock_uom,
				"stock_uom": batch_item_doc.stock_uom,
				"qty": 5,
				"rate": 100,
				"warehouse": warehouse,
			},
		)

		pr.submit()
		pr.reload()

		for row in pr.items:
			self.assertEqual(row.valuation_rate, 100)
			self.assertFalse(row.serial_no)
			self.assertFalse(row.batch_no)
			self.assertFalse(row.serial_and_batch_bundle)

			if row.item_code == sn_item:
				row.db_set("serial_no", ", ".join(serial_nos))
			else:
				row.db_set("batch_no", "BATCH-TLCVSNO-0001")

		for sn in serial_nos:
			sn_doc = frappe.get_doc("Serial No", sn)
			sn_doc.db_set(
				{
					"warehouse": warehouse,
					"status": "Active",
				}
			)

		batch_doc.db_set(
			{
				"batch_qty": 5,
			}
		)

		frappe.flags.ignore_serial_batch_bundle_validation = False
		frappe.flags.use_serial_and_batch_fields = False

		lcv = make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=20,
			distribute_charges_based_on="Qty",
			do_not_save=True,
		)

		lcv.get_items_from_purchase_receipts()
		lcv.save()
		lcv.submit()

		pr.reload()

		for row in pr.items:
			self.assertEqual(row.valuation_rate, 102)
			self.assertTrue(row.serial_and_batch_bundle)
			self.assertEqual(
				row.valuation_rate,
				frappe.db.get_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "avg_rate"),
			)

		lcv.cancel()
		pr.reload()

		for row in pr.items:
			self.assertEqual(row.valuation_rate, 100)
			self.assertTrue(row.serial_and_batch_bundle)
			self.assertEqual(
				row.valuation_rate,
				frappe.db.get_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "avg_rate"),
			)

	def test_do_not_validate_landed_cost_voucher_with_serial_batch_for_legacy_pr(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import get_auto_batch_nos

		frappe.flags.ignore_serial_batch_bundle_validation = True
		frappe.flags.use_serial_and_batch_fields = True
		sn_item = "Test Don't Validate Landed Cost Voucher Serial NO for Legacy PR"
		batch_item = "Test Don't Validate Landed Cost Voucher Batch NO for Legacy PR"
		sn_item_doc = make_item(
			sn_item,
			{
				"has_serial_no": 1,
				"serial_no_series": "SN-TDVLCVSNO-.####",
				"is_stock_item": 1,
			},
		)

		batch_item_doc = make_item(
			batch_item,
			{
				"has_batch_no": 1,
				"batch_number_series": "BATCH-TDVLCVSNO-.####",
				"create_new_batch": 1,
				"is_stock_item": 1,
			},
		)

		serial_nos = [
			"SN-TDVLCVSNO-0001",
			"SN-TDVLCVSNO-0002",
			"SN-TDVLCVSNO-0003",
			"SN-TDVLCVSNO-0004",
			"SN-TDVLCVSNO-0005",
		]

		for sn in serial_nos:
			if not frappe.db.exists("Serial No", sn):
				sn_doc = frappe.get_doc(
					{
						"doctype": "Serial No",
						"item_code": sn_item,
						"serial_no": sn,
					}
				)
				sn_doc.insert()

		if not frappe.db.exists("Batch", "BATCH-TDVLCVSNO-0001"):
			batch_doc = frappe.get_doc(
				{
					"doctype": "Batch",
					"item": batch_item,
					"batch_id": "BATCH-TDVLCVSNO-0001",
				}
			)
			batch_doc.insert()

		warehouse = "_Test Warehouse - _TC"
		company = frappe.db.get_value("Warehouse", warehouse, "company")

		pr = make_purchase_receipt(
			company=company,
			warehouse=warehouse,
			item_code=sn_item,
			qty=5,
			rate=100,
			uom=sn_item_doc.stock_uom,
			stock_uom=sn_item_doc.stock_uom,
			do_not_submit=True,
		)

		pr.append(
			"items",
			{
				"item_code": batch_item,
				"item_name": batch_item,
				"description": "Test Batch Item",
				"uom": batch_item_doc.stock_uom,
				"stock_uom": batch_item_doc.stock_uom,
				"qty": 5,
				"rate": 100,
				"warehouse": warehouse,
			},
		)

		pr.submit()
		pr.reload()

		for sn in serial_nos:
			sn_doc = frappe.get_doc("Serial No", sn)
			sn_doc.db_set(
				{
					"warehouse": warehouse,
					"status": "Active",
				}
			)

		batch_doc.db_set(
			{
				"batch_qty": 5,
			}
		)

		for row in pr.items:
			if row.item_code == sn_item:
				row.db_set("serial_no", ", ".join(serial_nos))
			else:
				row.db_set("batch_no", "BATCH-TDVLCVSNO-0001")

		stock_ledger_entries = frappe.get_all("Stock Ledger Entry", filters={"voucher_no": pr.name})
		for sle in stock_ledger_entries:
			doc = frappe.get_doc("Stock Ledger Entry", sle.name)
			if doc.item_code == sn_item:
				doc.db_set("serial_no", ", ".join(serial_nos))
			else:
				doc.db_set("batch_no", "BATCH-TDVLCVSNO-0001")

		dn = create_delivery_note(
			company=company,
			warehouse=warehouse,
			item_code=sn_item,
			qty=5,
			rate=100,
			uom=sn_item_doc.stock_uom,
			stock_uom=sn_item_doc.stock_uom,
			do_not_submit=True,
		)

		dn.append(
			"items",
			{
				"item_code": batch_item,
				"item_name": batch_item,
				"description": "Test Batch Item",
				"uom": batch_item_doc.stock_uom,
				"stock_uom": batch_item_doc.stock_uom,
				"qty": 5,
				"rate": 100,
				"warehouse": warehouse,
			},
		)

		dn.submit()

		stock_ledger_entries = frappe.get_all("Stock Ledger Entry", filters={"voucher_no": dn.name})
		for sle in stock_ledger_entries:
			doc = frappe.get_doc("Stock Ledger Entry", sle.name)
			if doc.item_code == sn_item:
				doc.db_set("serial_no", ", ".join(serial_nos))
			else:
				doc.db_set("batch_no", "BATCH-TDVLCVSNO-0001")

		available_batches = get_auto_batch_nos(
			frappe._dict(
				{
					"item_code": batch_item,
					"warehouse": warehouse,
					"batch_no": ["BATCH-TDVLCVSNO-0001"],
					"consider_negative_batches": True,
				}
			)
		)[0]

		self.assertFalse(available_batches.get("qty"))

		frappe.flags.ignore_serial_batch_bundle_validation = False
		frappe.flags.use_serial_and_batch_fields = False

		lcv = make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=20,
			distribute_charges_based_on="Qty",
			do_not_save=True,
		)

		lcv.get_items_from_purchase_receipts()
		lcv.save()
		lcv.submit()

		pr.reload()

		for row in pr.items:
			self.assertEqual(row.valuation_rate, 102)
			self.assertTrue(row.serial_and_batch_bundle)
			self.assertEqual(
				row.valuation_rate,
				frappe.db.get_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "avg_rate"),
			)

		lcv.cancel()
		pr.reload()

		for row in pr.items:
			self.assertEqual(row.valuation_rate, 100)
			self.assertTrue(row.serial_and_batch_bundle)
			self.assertEqual(
				row.valuation_rate,
				frappe.db.get_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "avg_rate"),
			)

	def test_do_not_validate_against_landed_cost_voucher_for_serial_for_legacy_pr(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import get_auto_batch_nos

		frappe.flags.ignore_serial_batch_bundle_validation = True
		frappe.flags.use_serial_and_batch_fields = True
		sn_item = "Test Don't Validate Against LCV For Serial NO for Legacy PR"
		sn_item_doc = make_item(
			sn_item,
			{
				"has_serial_no": 1,
				"serial_no_series": "SN-ALCVTDVLCVSNO-.####",
				"is_stock_item": 1,
			},
		)

		serial_nos = [
			"SN-ALCVTDVLCVSNO-0001",
			"SN-ALCVTDVLCVSNO-0002",
			"SN-ALCVTDVLCVSNO-0003",
			"SN-ALCVTDVLCVSNO-0004",
			"SN-ALCVTDVLCVSNO-0005",
		]

		for sn in serial_nos:
			if not frappe.db.exists("Serial No", sn):
				sn_doc = frappe.get_doc(
					{
						"doctype": "Serial No",
						"item_code": sn_item,
						"serial_no": sn,
					}
				)
				sn_doc.insert()

		warehouse = "_Test Warehouse - _TC"
		company = frappe.db.get_value("Warehouse", warehouse, "company")

		pr = make_purchase_receipt(
			company=company,
			warehouse=warehouse,
			item_code=sn_item,
			qty=5,
			rate=100,
			uom=sn_item_doc.stock_uom,
			stock_uom=sn_item_doc.stock_uom,
		)

		pr.reload()

		for sn in serial_nos:
			sn_doc = frappe.get_doc("Serial No", sn)
			sn_doc.db_set(
				{
					"warehouse": warehouse,
					"status": "Active",
				}
			)

		for row in pr.items:
			if row.item_code == sn_item:
				row.db_set("serial_no", ", ".join(serial_nos))

		stock_ledger_entries = frappe.get_all("Stock Ledger Entry", filters={"voucher_no": pr.name})
		for sle in stock_ledger_entries:
			doc = frappe.get_doc("Stock Ledger Entry", sle.name)
			if doc.item_code == sn_item:
				doc.db_set("serial_no", ", ".join(serial_nos))

		dn = create_delivery_note(
			company=company,
			warehouse=warehouse,
			item_code=sn_item,
			qty=5,
			rate=100,
			uom=sn_item_doc.stock_uom,
			stock_uom=sn_item_doc.stock_uom,
		)

		stock_ledger_entries = frappe.get_all("Stock Ledger Entry", filters={"voucher_no": dn.name})
		for sle in stock_ledger_entries:
			doc = frappe.get_doc("Stock Ledger Entry", sle.name)
			if doc.item_code == sn_item:
				doc.db_set("serial_no", ", ".join(serial_nos))

		frappe.flags.ignore_serial_batch_bundle_validation = False
		frappe.flags.use_serial_and_batch_fields = False

		lcv = make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=20,
			distribute_charges_based_on="Qty",
			do_not_save=True,
		)

		lcv.get_items_from_purchase_receipts()
		lcv.save()
		lcv.submit()

		pr.reload()

		for row in pr.items:
			self.assertEqual(row.valuation_rate, 104)
			self.assertTrue(row.serial_and_batch_bundle)
			self.assertEqual(
				row.valuation_rate,
				frappe.db.get_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "avg_rate"),
			)

		lcv.cancel()
		pr.reload()

		for row in pr.items:
			self.assertEqual(row.valuation_rate, 100)
			self.assertTrue(row.serial_and_batch_bundle)
			self.assertEqual(
				row.valuation_rate,
				frappe.db.get_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "avg_rate"),
			)

	def test_landed_cost_voucher_does_not_change_qty_across_stock_reco(self):
		"""LCV cost updates must not change quantity after a batch stock reconciliation."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		item = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "LCVRECO-.####"}
		).name
		first_batch = frappe.get_doc({"doctype": "Batch", "item": item}).insert().name
		second_batch = frappe.get_doc({"doctype": "Batch", "item": item}).insert().name

		# Inspect the immediate LCV result before a queued repost repairs it.
		frappe.flags.dont_execute_stock_reposts = True
		self.addCleanup(frappe.flags.pop, "dont_execute_stock_reposts", None)

		receipt = make_purchase_receipt(
			company=company,
			warehouse=warehouse,
			item_code=item,
			qty=100,
			rate=10,
			use_serial_batch_fields=1,
			batch_no=first_batch,
			posting_date=add_days(today(), -30),
		)
		make_purchase_receipt(
			company=company,
			warehouse=warehouse,
			item_code=item,
			qty=60,
			rate=10,
			use_serial_batch_fields=1,
			batch_no=second_batch,
			posting_date=add_days(today(), -28),
		)
		create_stock_reconciliation(
			company=company,
			warehouse=warehouse,
			item_code=item,
			qty=55,
			rate=10,
			use_serial_batch_fields=1,
			batch_no=second_batch,
			posting_date=add_days(today(), -20),
		)

		def closing_balance():
			return frappe.get_all(
				"Stock Ledger Entry",
				filters={"item_code": item, "warehouse": warehouse, "is_cancelled": 0},
				fields=["qty_after_transaction"],
				order_by="posting_datetime desc, creation desc",
				limit=1,
			)[0].qty_after_transaction

		balance_before = closing_balance()
		create_landed_cost_voucher("Purchase Receipt", receipt.name, company)

		self.assertEqual(closing_balance(), balance_before)


def make_landed_cost_voucher(**args):
	args = frappe._dict(args)
	ref_doc = frappe.get_doc(args.receipt_document_type, args.receipt_document)

	lcv = frappe.new_doc("Landed Cost Voucher")
	lcv.company = args.company or "_Test Company"
	lcv.distribute_charges_based_on = args.distribute_charges_based_on or "Amount"
	expense_account = get_expense_account(args.company or "_Test Company")

	lcv.set(
		"purchase_receipts",
		[
			{
				"receipt_document_type": args.receipt_document_type,
				"receipt_document": args.receipt_document,
				"supplier": ref_doc.supplier,
				"posting_date": ref_doc.posting_date,
				"grand_total": ref_doc.grand_total,
			}
		],
	)

	if args.charges:
		lcv.set(
			"taxes",
			[
				{
					"description": "Shipping Charges",
					"expense_account": args.expense_account or expense_account,
					"amount": args.charges,
				}
			],
		)

	if not args.do_not_save:
		lcv.insert()
		if not args.do_not_submit:
			lcv.submit()

	return lcv


def create_landed_cost_voucher(receipt_document_type, receipt_document, company, charges=50):
	ref_doc = frappe.get_doc(receipt_document_type, receipt_document)

	lcv = frappe.new_doc("Landed Cost Voucher")
	lcv.company = company
	lcv.distribute_charges_based_on = "Amount"
	expense_account = get_expense_account(company)

	lcv.set(
		"purchase_receipts",
		[
			{
				"receipt_document_type": receipt_document_type,
				"receipt_document": receipt_document,
				"supplier": ref_doc.supplier,
				"posting_date": ref_doc.posting_date,
				"grand_total": ref_doc.base_grand_total,
			}
		],
	)

	lcv.set(
		"taxes",
		[
			{
				"description": "Insurance Charges",
				"expense_account": expense_account,
				"amount": charges,
			}
		],
	)

	lcv.insert()

	distribute_landed_cost_on_items(lcv)

	lcv.submit()

	return lcv


def get_expense_account(company):
	company_abbr = frappe.get_cached_value("Company", company, "abbr")
	return f"Expenses Included In Valuation - {company_abbr}"


def distribute_landed_cost_on_items(lcv):
	based_on = lcv.distribute_charges_based_on.lower()
	total = sum(flt(d.get(based_on)) for d in lcv.get("items"))

	for item in lcv.get("items"):
		item.applicable_charges = flt(item.get(based_on)) * flt(lcv.total_taxes_and_charges) / flt(total)
		item.applicable_charges = flt(item.applicable_charges, lcv.precision("applicable_charges", item))


test_records = frappe.get_test_records("Landed Cost Voucher")
