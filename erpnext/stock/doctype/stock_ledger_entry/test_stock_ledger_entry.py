# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import json
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.query_builder.functions import CombineDatetime
from frappe.utils import add_days, add_to_date, flt, today

from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
	create_landed_cost_voucher,
)
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_serial_nos_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_ledger_entry.stock_ledger_entry import BackDatedStockTransaction
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.stock.stock_ledger import NegativeStockError, get_previous_sle
from erpnext.stock.tests.test_utils import StockTestMixin
from erpnext.stock.utils import get_stock_balance, get_stock_value_on
from erpnext.tests.utils import ERPNextTestSuite, get_query_texts


class TestStockLedgerEntry(ERPNextTestSuite, StockTestMixin):
	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_fifo_rate_survives_a_balance_below_qty_precision(self):
		frappe.get_doc({"doctype": "UOM", "uom_name": "_Test Third"}).insert(ignore_if_duplicate=True)
		item = make_item(
			properties={"stock_uom": "Kg", "valuation_method": "FIFO"},
			uoms=[{"uom": "_Test Third", "conversion_factor": 0.3333333}],
		).name
		for _ in range(4):
			make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=0.5, basic_rate=10.01)

		dn = create_delivery_note(item_code=item, qty=6, rate=50, do_not_save=True)
		dn.items[0].update({"uom": "_Test Third", "conversion_factor": 0.3333333})
		dn.submit()

		rate = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": dn.name, "is_cancelled": 0}, "valuation_rate"
		)
		self.assertAlmostEqual(rate, 10.01, delta=0.01)

	def test_negative_stock_fallback_rate_ignores_later_entries(self):
		item = make_item(properties={"allow_negative_stock": 1, "valuation_rate": 80}).name
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(
			item_code=item, target=warehouse, qty=10, rate=300, posting_date=add_days(today(), -5)
		)

		issue = make_stock_entry(item_code=item, source=warehouse, qty=5, posting_date=add_days(today(), -10))

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": issue.name, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, -400)

	def test_incoming_value_for_transferred_serial_no_is_deterministic(self):
		"""get_incoming_value_for_serial_nos picks the latest SLE (posting_date desc, limit 1) for a
		serial transferred to another company. posting_date alone is non-total, so two same-date SLEs
		with different incoming_rate could be resolved differently on MariaDB vs Postgres. creation/name
		tie-breaks make the latest SLE win identically on both engines."""
		from erpnext.stock.stock_ledger import update_entries_after

		item = "_Test Serialized Item"
		serial = "_Test SN Tie 9"
		company_a, company_b = "_Test Company", "_Test Company 1"
		if frappe.db.exists("Serial No", serial):
			frappe.delete_doc("Serial No", serial, force=1)
		serial_doc = frappe.get_doc(
			{"doctype": "Serial No", "serial_no": serial, "item_code": item, "company": company_b}
		).insert(ignore_permissions=True)

		def mk_sle(name, rate):
			if frappe.db.exists("Stock Ledger Entry", name):
				frappe.delete_doc("Stock Ledger Entry", name, force=1)
			doc = frappe.get_doc(
				{
					"doctype": "Stock Ledger Entry",
					"item_code": item,
					"warehouse": "_Test Warehouse - _TC",
					"company": company_a,
					"posting_date": "2026-06-01",
					"posting_time": "10:00:00",
					"actual_qty": 1,
					"incoming_rate": rate,
					"is_cancelled": 0,
					"serial_no": serial_doc.name,
					"voucher_type": "Stock Entry",
					"voucher_no": "TEST-TIE",
				}
			)
			doc.name = name
			doc.flags.name_set = True
			doc.db_insert()

		mk_sle("MAT-SLE-TIE-A", 100)
		mk_sle("MAT-SLE-TIE-B", 200)  # later/larger name -> deterministic winner

		value = update_entries_after.get_incoming_value_for_serial_nos(
			frappe._dict(company=company_a), [serial_doc.name]
		)
		# the latest (creation/name desc) same-date SLE wins -> 200 on both engines
		self.assertEqual(value, 200.0)

	def test_item_cost_reposting(self):
		company = "_Test Company"

		# _Test Item for Reposting at Stores warehouse on 10-04-2020: Qty = 50, Rate = 100
		create_stock_reconciliation(
			item_code="_Test Item for Reposting",
			warehouse="Stores - _TC",
			qty=50,
			rate=100,
			company=company,
			expense_account="Stock Adjustment - _TC"
			if frappe.get_all("Stock Ledger Entry")
			else "Temporary Opening - _TC",
			posting_date="2020-04-10",
			posting_time="14:00",
		)

		# _Test Item for Reposting at FG warehouse on 20-04-2020: Qty = 10, Rate = 200
		create_stock_reconciliation(
			item_code="_Test Item for Reposting",
			warehouse="Finished Goods - _TC",
			qty=10,
			rate=200,
			company=company,
			expense_account="Stock Adjustment - _TC"
			if frappe.get_all("Stock Ledger Entry")
			else "Temporary Opening - _TC",
			posting_date="2020-04-20",
			posting_time="14:00",
		)

		# _Test Item for Reposting transferred from Stores to FG warehouse on 30-04-2020
		se = make_stock_entry(
			item_code="_Test Item for Reposting",
			source="Stores - _TC",
			target="Finished Goods - _TC",
			company=company,
			qty=10,
			expense_account="Stock Adjustment - _TC"
			if frappe.get_all("Stock Ledger Entry")
			else "Temporary Opening - _TC",
			posting_date="2020-04-30",
			posting_time="14:00",
		)
		target_wh_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"item_code": "_Test Item for Reposting",
				"warehouse": "Finished Goods - _TC",
				"voucher_type": "Stock Entry",
				"voucher_no": se.name,
			},
			["valuation_rate"],
			as_dict=1,
		)

		self.assertEqual(target_wh_sle.get("valuation_rate"), 150)

		# Repack entry on 5-5-2020
		repack = create_repack_entry(company=company, posting_date="2020-05-05", posting_time="14:00")

		finished_item_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"item_code": "_Test Finished Item for Reposting",
				"warehouse": "Finished Goods - _TC",
				"voucher_type": "Stock Entry",
				"voucher_no": repack.name,
			},
			["incoming_rate", "valuation_rate"],
			as_dict=1,
		)
		self.assertEqual(finished_item_sle.get("incoming_rate"), 540)
		self.assertEqual(finished_item_sle.get("valuation_rate"), 540)

		# Reconciliation for _Test Item for Reposting at Stores on 12-04-2020: Qty = 50, Rate = 150
		create_stock_reconciliation(
			item_code="_Test Item for Reposting",
			warehouse="Stores - _TC",
			qty=50,
			rate=150,
			company=company,
			expense_account="Stock Adjustment - _TC"
			if frappe.get_all("Stock Ledger Entry")
			else "Temporary Opening - _TC",
			posting_date="2020-04-12",
			posting_time="14:00",
		)

		# Check valuation rate of finished goods warehouse after back-dated entry at Stores
		target_wh_sle = get_previous_sle(
			{
				"item_code": "_Test Item for Reposting",
				"warehouse": "Finished Goods - _TC",
				"posting_date": "2020-04-30",
				"posting_time": "14:00",
			}
		)
		self.assertEqual(target_wh_sle.get("incoming_rate"), 150)
		self.assertEqual(target_wh_sle.get("valuation_rate"), 175)

		# Check valuation rate of repacked item after back-dated entry at Stores
		finished_item_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"item_code": "_Test Finished Item for Reposting",
				"warehouse": "Finished Goods - _TC",
				"voucher_type": "Stock Entry",
				"voucher_no": repack.name,
			},
			["incoming_rate", "valuation_rate"],
			as_dict=1,
		)
		self.assertEqual(finished_item_sle.get("incoming_rate"), 790)
		self.assertEqual(finished_item_sle.get("valuation_rate"), 790)

		# Check updated rate in Repack entry
		repack.reload()
		self.assertEqual(repack.items[0].get("basic_rate"), 150)
		self.assertEqual(repack.items[1].get("basic_rate"), 750)

	def test_purchase_return_valuation_reposting(self):
		pr = make_purchase_receipt(
			company="_Test Company",
			posting_date="2020-04-10",
			warehouse="Stores - _TC",
			item_code="_Test Item for Reposting",
			qty=5,
			rate=100,
		)

		return_pr = make_purchase_receipt(
			company="_Test Company",
			posting_date="2020-04-15",
			warehouse="Stores - _TC",
			item_code="_Test Item for Reposting",
			is_return=1,
			return_against=pr.name,
			qty=-2,
		)

		# check sle
		outgoing_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": return_pr.name},
			["outgoing_rate", "stock_value_difference"],
		)

		self.assertEqual(outgoing_rate, 100)
		self.assertEqual(stock_value_difference, -200)

		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company)

		outgoing_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": return_pr.name},
			["outgoing_rate", "stock_value_difference"],
		)

		self.assertEqual(outgoing_rate, 110)
		self.assertEqual(stock_value_difference, -220)

	def test_sales_return_valuation_reposting(self):
		company = "_Test Company"
		item_code = "_Test Item for Reposting"

		# Purchase Return: Qty = 5, Rate = 100
		pr = make_purchase_receipt(
			company=company,
			posting_date="2020-04-10",
			warehouse="Stores - _TC",
			item_code=item_code,
			qty=5,
			rate=100,
		)

		# Delivery Note: Qty = 5, Rate = 150
		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=150,
			warehouse="Stores - _TC",
			company=company,
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
		)

		# check outgoing_rate for DN
		outgoing_rate = abs(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Delivery Note", "voucher_no": dn.name},
				"stock_value_difference",
			)
			/ 5
		)

		self.assertEqual(dn.items[0].incoming_rate, 100)
		self.assertEqual(outgoing_rate, 100)

		# Return Entry: Qty = -2, Rate = 150
		return_dn = create_delivery_note(
			is_return=1,
			return_against=dn.name,
			item_code=item_code,
			qty=-2,
			rate=150,
			company=company,
			warehouse="Stores - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
		)

		# check incoming rate for Return entry
		incoming_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Delivery Note", "voucher_no": return_dn.name},
			["incoming_rate", "stock_value_difference"],
		)

		self.assertEqual(return_dn.items[0].incoming_rate, 100)
		self.assertEqual(incoming_rate, 100)
		self.assertEqual(stock_value_difference, 200)

		# -------------------------------

		# Landed Cost Voucher to update the rate of incoming Purchase Return: Additional cost = 50
		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company)

		# check outgoing_rate for DN after reposting
		outgoing_rate = abs(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Delivery Note", "voucher_no": dn.name},
				"stock_value_difference",
			)
			/ 5
		)
		self.assertEqual(outgoing_rate, 110)

		dn.reload()
		self.assertEqual(dn.items[0].incoming_rate, 110)

		# check incoming rate for Return entry after reposting
		incoming_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Delivery Note", "voucher_no": return_dn.name},
			["incoming_rate", "stock_value_difference"],
		)

		self.assertEqual(incoming_rate, 110)
		self.assertEqual(stock_value_difference, 220)

		return_dn.reload()
		self.assertEqual(return_dn.items[0].incoming_rate, 110)

	def test_reposting_of_sales_return_for_packed_item(self):
		company = "_Test Company"
		packed_item_code = "_Test Item for Reposting"
		bundled_item = "_Test Bundled Item for Reposting"
		create_product_bundle_item(bundled_item, [[packed_item_code, 4]])

		# Purchase Return: Qty = 50, Rate = 100
		pr = make_purchase_receipt(
			company=company,
			posting_date="2020-04-10",
			warehouse="Stores - _TC",
			item_code=packed_item_code,
			qty=50,
			rate=100,
		)

		# Delivery Note: Qty = 5, Rate = 150
		dn = create_delivery_note(
			item_code=bundled_item,
			qty=5,
			rate=150,
			warehouse="Stores - _TC",
			company=company,
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
		)

		# check outgoing_rate for DN
		outgoing_rate = abs(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Delivery Note", "voucher_no": dn.name},
				"stock_value_difference",
			)
			/ 20
		)

		self.assertEqual(dn.packed_items[0].incoming_rate, 100)
		self.assertEqual(outgoing_rate, 100)

		# Return Entry: Qty = -2, Rate = 150
		return_dn = create_delivery_note(
			is_return=1,
			return_against=dn.name,
			item_code=bundled_item,
			qty=-2,
			rate=150,
			company=company,
			warehouse="Stores - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
		)

		# check incoming rate for Return entry
		incoming_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Delivery Note", "voucher_no": return_dn.name},
			["incoming_rate", "stock_value_difference"],
		)

		self.assertEqual(return_dn.packed_items[0].incoming_rate, 100)
		self.assertEqual(incoming_rate, 100)
		self.assertEqual(stock_value_difference, 800)

		# -------------------------------

		# Landed Cost Voucher to update the rate of incoming Purchase Return: Additional cost = 50
		create_landed_cost_voucher("Purchase Receipt", pr.name, pr.company)

		# check outgoing_rate for DN after reposting
		outgoing_rate = abs(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Delivery Note", "voucher_no": dn.name},
				"stock_value_difference",
			)
			/ 20
		)
		self.assertEqual(outgoing_rate, 101)

		dn.reload()
		self.assertEqual(dn.packed_items[0].incoming_rate, 101)

		# check incoming rate for Return entry after reposting
		incoming_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Delivery Note", "voucher_no": return_dn.name},
			["incoming_rate", "stock_value_difference"],
		)

		self.assertEqual(incoming_rate, 101)
		self.assertEqual(stock_value_difference, 808)

		return_dn.reload()
		self.assertEqual(return_dn.packed_items[0].incoming_rate, 101)

	def test_back_dated_entry_not_allowed(self):
		# Back dated stock transactions are only allowed to stock managers
		frappe.db.set_single_value(
			"Stock Settings", "role_allowed_to_create_edit_back_dated_transactions", "Stock Manager"
		)

		# Set User with Stock User role but not Stock Manager
		try:
			user = frappe.get_doc("User", "test@example.com")
			user.add_roles("Stock User")
			user.remove_roles("Stock Manager")

			with self.set_user(user.name):
				stock_entry_on_today = make_stock_entry(
					target="_Test Warehouse - _TC", qty=10, basic_rate=100
				)
				back_dated_se_1 = make_stock_entry(
					target="_Test Warehouse - _TC",
					qty=10,
					basic_rate=100,
					posting_date=add_days(today(), -1),
					do_not_submit=True,
				)

				# Block back-dated entry
				self.assertRaises(BackDatedStockTransaction, back_dated_se_1.submit)

			user.add_roles("Stock Manager")
			with self.set_user(user.name):
				# Back dated entry allowed to Stock Manager
				back_dated_se_2 = make_stock_entry(
					target="_Test Warehouse - _TC", qty=10, basic_rate=100, posting_date=add_days(today(), -1)
				)

				back_dated_se_2.cancel()
				stock_entry_on_today.cancel()

		finally:
			frappe.db.set_single_value(
				"Stock Settings", "role_allowed_to_create_edit_back_dated_transactions", None
			)
			user.remove_roles("Stock Manager")

	def test_batchwise_item_valuation_fifo(self):
		item, warehouses, batches = setup_item_valuation_test(valuation_method="FIFO")

		# Incoming Entries for Stock Value check
		pr_entry_list = [
			(item, warehouses[0], batches[0], 1, 100),
			(item, warehouses[0], batches[1], 1, 50),
			(item, warehouses[0], batches[0], 1, 150),
			(item, warehouses[0], batches[1], 1, 100),
		]
		prs = create_purchase_receipt_entries_for_batchwise_item_valuation_test(pr_entry_list)
		sle_details = fetch_sle_details_for_doc_list(prs, ["stock_value"])
		sv_list = [d["stock_value"] for d in sle_details]
		expected_sv = [100, 150, 300, 400]
		self.assertEqual(expected_sv, sv_list, "Incorrect 'Stock Value' values")

		# Outgoing Entries for Stock Value Difference check
		dn_entry_list = [
			(item, warehouses[0], batches[1], 1, 200),
			(item, warehouses[0], batches[0], 1, 200),
			(item, warehouses[0], batches[1], 1, 200),
			(item, warehouses[0], batches[0], 1, 200),
		]

		frappe.flags.use_serial_and_batch_fields = True
		dns = create_delivery_note_entries_for_batchwise_item_valuation_test(dn_entry_list)
		sle_details = fetch_sle_details_for_doc_list(dns, ["stock_value_difference"])
		svd_list = [-1 * d["stock_value_difference"] for d in sle_details]
		expected_incoming_rates = expected_abs_svd = [75.0, 125.0, 75.0, 125.0]

		self.assertEqual(expected_abs_svd, svd_list, "Incorrect 'Stock Value Difference' values")
		for dn, _incoming_rate in zip(dns, expected_incoming_rates, strict=False):
			self.assertTrue(
				dn.items[0].incoming_rate in expected_abs_svd,
				"Incorrect 'Incoming Rate' values fetched for DN items",
			)

		frappe.flags.use_serial_and_batch_fields = False

	def test_batchwise_item_valuation_moving_average(self):
		item, warehouses, batches = setup_item_valuation_test(valuation_method="Moving Average")

		# Incoming Entries for Stock Value check
		pr_entry_list = [
			(item, warehouses[0], batches[0], 1, 100),
			(item, warehouses[0], batches[1], 1, 50),
			(item, warehouses[0], batches[0], 1, 150),
			(item, warehouses[0], batches[1], 1, 100),
		]
		prs = create_purchase_receipt_entries_for_batchwise_item_valuation_test(pr_entry_list)
		sle_details = fetch_sle_details_for_doc_list(prs, ["stock_value"])
		sv_list = [d["stock_value"] for d in sle_details]
		expected_sv = [100, 150, 300, 400]
		self.assertEqual(expected_sv, sv_list, "Incorrect 'Stock Value' values")

		# Outgoing Entries for Stock Value Difference check
		dn_entry_list = [
			(item, warehouses[0], batches[1], 1, 200),
			(item, warehouses[0], batches[0], 1, 200),
			(item, warehouses[0], batches[1], 1, 200),
			(item, warehouses[0], batches[0], 1, 200),
		]

		frappe.flags.use_serial_and_batch_fields = True
		dns = create_delivery_note_entries_for_batchwise_item_valuation_test(dn_entry_list)
		sle_details = fetch_sle_details_for_doc_list(dns, ["stock_value_difference"])
		svd_list = [-1 * d["stock_value_difference"] for d in sle_details]
		expected_incoming_rates = expected_abs_svd = [75.0, 125.0, 75.0, 125.0]

		self.assertEqual(expected_abs_svd, svd_list, "Incorrect 'Stock Value Difference' values")
		for dn, _incoming_rate in zip(dns, expected_incoming_rates, strict=False):
			self.assertTrue(
				dn.items[0].incoming_rate in expected_abs_svd,
				"Incorrect 'Incoming Rate' values fetched for DN items",
			)

		frappe.flags.use_serial_and_batch_fields = False

	def test_batchwise_item_valuation_stock_reco(self):
		item, warehouses, batches = setup_item_valuation_test()
		state = {"stock_value": 0.0, "qty": 0.0}

		def update_invariants(exp_sles):
			for sle in exp_sles:
				state["stock_value"] += sle["stock_value_difference"]
				state["qty"] += sle["actual_qty"]
				sle["stock_value"] = state["stock_value"]
				sle["qty_after_transaction"] = state["qty"]

		osr1 = create_stock_reconciliation(
			warehouse=warehouses[0], item_code=item, qty=10, rate=100, batch_no=batches[1]
		)
		expected_sles = [
			{"actual_qty": 10, "stock_value_difference": 1000},
		]
		update_invariants(expected_sles)
		self.assertSLEs(osr1, expected_sles)

		osr2 = create_stock_reconciliation(
			warehouse=warehouses[0], item_code=item, qty=13, rate=200, batch_no=batches[0]
		)

		expected_sles = [
			{"actual_qty": -10, "stock_value_difference": -10 * 100},
			{"actual_qty": 13, "stock_value_difference": 200 * 13},
		]

		update_invariants(expected_sles)
		self.assertSLEs(osr2, expected_sles)

		sr1 = create_stock_reconciliation(
			warehouse=warehouses[0], item_code=item, qty=5, rate=50, batch_no=batches[1]
		)

		expected_sles = [
			{"actual_qty": -13, "stock_value_difference": -13 * 200},
			{"actual_qty": 5, "stock_value_difference": 250},
		]
		update_invariants(expected_sles)
		self.assertSLEs(sr1, expected_sles)

		sr2 = create_stock_reconciliation(
			warehouse=warehouses[0], item_code=item, qty=20, rate=75, batch_no=batches[0]
		)
		expected_sles = [
			{"actual_qty": -5, "stock_value_difference": -5 * 50},
			{"actual_qty": 20, "stock_value_difference": 20 * 75},
		]
		update_invariants(expected_sles)
		self.assertSLEs(sr2, expected_sles)

	def test_batch_wise_valuation_across_warehouse(self):
		item_code, warehouses, batches = setup_item_valuation_test()
		source = warehouses[0]
		target = warehouses[1]

		unrelated_batch = make_stock_entry(
			item_code=item_code, target=source, batch_no=batches[1], qty=5, rate=10
		)
		self.assertSLEs(
			unrelated_batch,
			[
				{"actual_qty": 5, "stock_value_difference": 10 * 5},
			],
		)

		reciept = make_stock_entry(item_code=item_code, target=source, batch_no=batches[0], qty=5, rate=10)
		self.assertSLEs(
			reciept,
			[
				{"actual_qty": 5, "stock_value_difference": 10 * 5},
			],
		)

		transfer = make_stock_entry(
			item_code=item_code, source=source, target=target, batch_no=batches[0], qty=5
		)
		self.assertSLEs(
			transfer,
			[
				{"actual_qty": -5, "stock_value_difference": -10 * 5, "warehouse": source},
				{"actual_qty": 5, "stock_value_difference": 10 * 5, "warehouse": target},
			],
		)

		backdated_receipt = make_stock_entry(
			item_code=item_code,
			target=source,
			batch_no=batches[0],
			qty=5,
			rate=20,
			posting_date=add_days(today(), -1),
		)
		self.assertSLEs(
			backdated_receipt,
			[
				{"actual_qty": 5, "stock_value_difference": 20 * 5},
			],
		)

		# check reposted average rate in *future* transfer
		self.assertSLEs(
			transfer,
			[
				{
					"actual_qty": -5,
					"stock_value_difference": -15 * 5,
					"warehouse": source,
					"stock_value": 15 * 5 + 10 * 5,
				},
				{
					"actual_qty": 5,
					"stock_value_difference": 15 * 5,
					"warehouse": target,
					"stock_value": 15 * 5,
				},
			],
		)

		transfer_unrelated = make_stock_entry(
			item_code=item_code, source=source, target=target, batch_no=batches[1], qty=5
		)
		self.assertSLEs(
			transfer_unrelated,
			[
				{
					"actual_qty": -5,
					"stock_value_difference": -10 * 5,
					"warehouse": source,
					"stock_value": 15 * 5,
				},
				{
					"actual_qty": 5,
					"stock_value_difference": 10 * 5,
					"warehouse": target,
					"stock_value": 15 * 5 + 10 * 5,
				},
			],
		)

	def test_intermediate_average_batch_wise_valuation(self):
		"""A batch has moving average up until posting time,
		check if same is respected when backdated entry is inserted in middle"""
		item_code, warehouses, batches = setup_item_valuation_test()
		warehouse = warehouses[0]

		batch = batches[0]

		yesterday = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			batch_no=batch,
			qty=1,
			rate=10,
			posting_date=add_days(today(), -1),
		)
		self.assertSLEs(
			yesterday,
			[
				{"actual_qty": 1, "stock_value_difference": 10},
			],
		)

		tomorrow = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			batch_no=batches[0],
			qty=1,
			rate=30,
			posting_date=add_days(today(), 1),
		)
		self.assertSLEs(
			tomorrow,
			[
				{"actual_qty": 1, "stock_value_difference": 30},
			],
		)

		create_today = make_stock_entry(
			item_code=item_code, target=warehouse, batch_no=batches[0], qty=1, rate=20
		)
		self.assertSLEs(
			create_today,
			[
				{"actual_qty": 1, "stock_value_difference": 20},
			],
		)

		consume_today = make_stock_entry(item_code=item_code, source=warehouse, batch_no=batches[0], qty=1)
		self.assertSLEs(
			consume_today,
			[
				{"actual_qty": -1, "stock_value_difference": -15},
			],
		)

		consume_tomorrow = make_stock_entry(
			item_code=item_code,
			source=warehouse,
			batch_no=batches[0],
			qty=2,
			posting_date=add_days(today(), 2),
		)
		self.assertSLEs(
			consume_tomorrow,
			[
				{"stock_value_difference": -(30 + 15), "stock_value": 0, "qty_after_transaction": 0},
			],
		)

	def test_legacy_item_valuation_stock_entry(self):
		columns = [
			"stock_value_difference",
			"stock_value",
			"actual_qty",
			"qty_after_transaction",
			"stock_queue",
		]
		item, warehouses, batches = setup_item_valuation_test()

		def check_sle_details_against_expected(sle_details, expected_sle_details, detail, columns):
			for i, (sle_vals, ex_sle_vals) in enumerate(zip(sle_details, expected_sle_details, strict=False)):
				for col, sle_val, ex_sle_val in zip(columns, sle_vals, ex_sle_vals, strict=False):
					if col == "stock_queue":
						sle_val = get_stock_value_from_q(sle_val)
						ex_sle_val = get_stock_value_from_q(ex_sle_val)
					self.assertEqual(
						sle_val, ex_sle_val, f"Incorrect {col} value on transaction #: {i} in {detail}"
					)

		# List used to defer assertions to prevent commits cause of error skipped rollback
		details_list = []

		# Test Material Receipt Entries
		se_entry_list_mr = [
			(item, None, warehouses[0], batches[0], 1, 50, "2021-01-21"),
			(item, None, warehouses[0], batches[1], 1, 100, "2021-01-23"),
		]
		ses = create_stock_entry_entries_for_batchwise_item_valuation_test(
			se_entry_list_mr, "Material Receipt"
		)
		sle_details = fetch_sle_details_for_doc_list(ses, columns=columns, as_dict=0)
		expected_sle_details = [
			(50.0, 50.0, 1.0, 1.0, "[]"),
			(100.0, 150.0, 1.0, 2.0, "[]"),
		]
		details_list.append((sle_details, expected_sle_details, "Material Receipt Entries", columns))

		# Test Material Issue Entries
		se_entry_list_mi = [
			(item, warehouses[0], None, batches[1], 1, None, "2021-01-29"),
		]
		ses = create_stock_entry_entries_for_batchwise_item_valuation_test(se_entry_list_mi, "Material Issue")
		sle_details = fetch_sle_details_for_doc_list(ses, columns=columns, as_dict=0)
		expected_sle_details = [(-100.0, 50.0, -1.0, 1.0, "[]")]
		details_list.append((sle_details, expected_sle_details, "Material Issue Entries", columns))

		# Run assertions
		for details in details_list:
			check_sle_details_against_expected(*details)

	# def test_mixed_valuation_batches_fifo(self):
	# 	item_code, warehouses, batches = setup_item_valuation_test(use_batchwise_valuation=0)
	# 	warehouse = warehouses[0]

	# 	state = {"qty": 0.0, "stock_value": 0.0}

	# 	def update_invariants(exp_sles):
	# 		for sle in exp_sles:
	# 			state["stock_value"] += sle["stock_value_difference"]
	# 			state["qty"] += sle["actual_qty"]
	# 			sle["stock_value"] = state["stock_value"]
	# 			sle["qty_after_transaction"] = state["qty"]
	# 		return exp_sles

	# 	old1 = make_stock_entry(
	# 		item_code=item_code, target=warehouse, batch_no=batches[0], qty=10, rate=10
	# 	)
	# 	self.assertSLEs(
	# 		old1,
	# 		update_invariants(
	# 			[
	# 				{"actual_qty": 10, "stock_value_difference": 10 * 10, "stock_queue": [[10, 10]]},
	# 			]
	# 		),
	# 	)
	# 	old2 = make_stock_entry(
	# 		item_code=item_code, target=warehouse, batch_no=batches[1], qty=10, rate=20
	# 	)
	# 	self.assertSLEs(
	# 		old2,
	# 		update_invariants(
	# 			[
	# 				{"actual_qty": 10, "stock_value_difference": 10 * 20, "stock_queue": [[10, 10], [10, 20]]},
	# 			]
	# 		),
	# 	)
	# 	old3 = make_stock_entry(
	# 		item_code=item_code, target=warehouse, batch_no=batches[0], qty=5, rate=15
	# 	)

	# 	self.assertSLEs(
	# 		old3,
	# 		update_invariants(
	# 			[
	# 				{
	# 					"actual_qty": 5,
	# 					"stock_value_difference": 5 * 15,
	# 					"stock_queue": [[10, 10], [10, 20], [5, 15]],
	# 				},
	# 			]
	# 		),
	# 	)

	# 	new1 = make_stock_entry(item_code=item_code, target=warehouse, qty=10, rate=40)
	# 	batches.append(new1.items[0].batch_no)
	# 	# assert old queue remains
	# 	self.assertSLEs(
	# 		new1,
	# 		update_invariants(
	# 			[
	# 				{
	# 					"actual_qty": 10,
	# 					"stock_value_difference": 10 * 40,
	# 					"stock_queue": [[10, 10], [10, 20], [5, 15]],
	# 				},
	# 			]
	# 		),
	# 	)

	# 	new2 = make_stock_entry(item_code=item_code, target=warehouse, qty=10, rate=42)
	# 	batches.append(new2.items[0].batch_no)
	# 	self.assertSLEs(
	# 		new2,
	# 		update_invariants(
	# 			[
	# 				{
	# 					"actual_qty": 10,
	# 					"stock_value_difference": 10 * 42,
	# 					"stock_queue": [[10, 10], [10, 20], [5, 15]],
	# 				},
	# 			]
	# 		),
	# 	)

	# 	# consume old batch as per FIFO
	# 	consume_old1 = make_stock_entry(
	# 		item_code=item_code, source=warehouse, qty=15, batch_no=batches[0]
	# 	)
	# 	self.assertSLEs(
	# 		consume_old1,
	# 		update_invariants(
	# 			[
	# 				{
	# 					"actual_qty": -15,
	# 					"stock_value_difference": -10 * 10 - 5 * 20,
	# 					"stock_queue": [[5, 20], [5, 15]],
	# 				},
	# 			]
	# 		),
	# 	)

	# 	# consume new batch as per batch
	# 	consume_new2 = make_stock_entry(
	# 		item_code=item_code, source=warehouse, qty=10, batch_no=batches[-1]
	# 	)
	# 	self.assertSLEs(
	# 		consume_new2,
	# 		update_invariants(
	# 			[
	# 				{"actual_qty": -10, "stock_value_difference": -10 * 42, "stock_queue": [[5, 20], [5, 15]]},
	# 			]
	# 		),
	# 	)

	# 	# finish all old batches
	# 	consume_old2 = make_stock_entry(
	# 		item_code=item_code, source=warehouse, qty=10, batch_no=batches[1]
	# 	)
	# 	self.assertSLEs(
	# 		consume_old2,
	# 		update_invariants(
	# 			[
	# 				{"actual_qty": -10, "stock_value_difference": -5 * 20 - 5 * 15, "stock_queue": []},
	# 			]
	# 		),
	# 	)

	# 	# finish all new batches
	# 	consume_new1 = make_stock_entry(
	# 		item_code=item_code, source=warehouse, qty=10, batch_no=batches[-2]
	# 	)
	# 	self.assertSLEs(
	# 		consume_new1,
	# 		update_invariants(
	# 			[
	# 				{"actual_qty": -10, "stock_value_difference": -10 * 40, "stock_queue": []},
	# 			]
	# 		),
	# 	)

	def test_fifo_dependent_consumption(self):
		item = make_item("_TestFifoTransferRates")
		source = "_Test Warehouse - _TC"
		target = "Stores - _TC"

		rates = [10 * i for i in range(1, 20)]

		receipt = make_stock_entry(item_code=item.name, target=source, qty=10, do_not_save=True, rate=10)
		for rate in rates[1:]:
			row = frappe.copy_doc(receipt.items[0], ignore_no_copy=False)
			row.basic_rate = rate
			receipt.append("items", row)

		receipt.save()
		receipt.submit()

		expected_queues = []
		for idx in range(1, len(rates) + 1):
			expected_queues.append({"stock_queue": [[10, 10 * i] for i in range(1, idx + 1)]})
		self.assertSLEs(receipt, expected_queues)

		transfer = make_stock_entry(
			item_code=item.name, source=source, target=target, qty=10, do_not_save=True, rate=10
		)
		for _ in rates[1:]:
			row = frappe.copy_doc(transfer.items[0], ignore_no_copy=False)
			transfer.append("items", row)

		transfer.save()
		transfer.submit()

		# same exact queue should be transferred
		self.assertSLEs(transfer, expected_queues, sle_filters={"warehouse": target})

	def test_fifo_multi_item_repack_consumption(self):
		rm = make_item("_TestFifoRepackRM")
		packed = make_item("_TestFifoRepackFinished")
		warehouse = "_Test Warehouse - _TC"

		rates = [10 * i for i in range(1, 5)]

		receipt = make_stock_entry(item_code=rm.name, target=warehouse, qty=10, do_not_save=True, rate=10)
		for rate in rates[1:]:
			row = frappe.copy_doc(receipt.items[0], ignore_no_copy=False)
			row.basic_rate = rate
			receipt.append("items", row)

		receipt.save()
		receipt.submit()

		repack = make_stock_entry(
			item_code=rm.name, source=warehouse, qty=10, do_not_save=True, rate=10, purpose="Repack"
		)
		for _ in rates[1:]:
			row = frappe.copy_doc(repack.items[0], ignore_no_copy=False)
			repack.append("items", row)

		repack.append(
			"items",
			{
				"item_code": packed.name,
				"t_warehouse": warehouse,
				"qty": 1,
				"transfer_qty": 1,
			},
		)

		repack.save()
		repack.submit()

		# same exact queue should be transferred
		self.assertSLEs(repack, [{"incoming_rate": sum(rates) * 10}], sle_filters={"item_code": packed.name})

	def test_repost_values_dependant_item_with_its_own_valuation_method(self):
		rm = make_item(properties={"valuation_method": "FIFO"}).name
		fg = make_item(properties={"valuation_method": "Moving Average"}).name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(item_code=fg, target=warehouse, qty=10, rate=10, posting_date=add_days(today(), -3))
		make_stock_entry(item_code=rm, target=warehouse, qty=10, rate=100, posting_date=add_days(today(), -3))
		repack = make_stock_entry(
			item_code=rm,
			source=warehouse,
			qty=1,
			purpose="Repack",
			posting_date=add_days(today(), -2),
			do_not_save=True,
		)
		repack.append(
			"items",
			{"item_code": fg, "t_warehouse": warehouse, "qty": 1, "transfer_qty": 1, "is_finished_item": 1},
		)
		repack.save()
		repack.submit()

		issue = make_stock_entry(item_code=fg, source=warehouse, qty=10, posting_date=add_days(today(), -1))
		self.assertSLEs(issue, [{"stock_value_difference": -181.82}])

		make_stock_entry(item_code=rm, target=warehouse, qty=10, rate=50, posting_date=add_days(today(), -4))

		self.assertSLEs(issue, [{"stock_value_difference": -136.36}])

	def test_negative_fifo_valuation(self):
		"""
		When stock goes negative discard FIFO queue.
		Only pervailing valuation rate should be used for making transactions in such cases.
		"""
		item = make_item(properties={"allow_negative_stock": 1}).name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(item_code=item, target=warehouse, qty=10, rate=10)
		consume1 = make_stock_entry(item_code=item, source=warehouse, qty=15)

		self.assertSLEs(consume1, [{"stock_value": -5 * 10, "stock_queue": [[-5, 10]]}])

		consume2 = make_stock_entry(item_code=item, source=warehouse, qty=5)
		self.assertSLEs(consume2, [{"stock_value": -10 * 10, "stock_queue": [[-10, 10]]}])

		receipt2 = make_stock_entry(item_code=item, target=warehouse, qty=15, rate=15)
		self.assertSLEs(receipt2, [{"stock_queue": [[5, 15]], "stock_value_difference": 175}])

	def test_purchase_return_on_short_stock_keeps_shortfall_rate(self):
		warehouse = "_Test Warehouse - _TC"
		for valuation_method in ("FIFO", "LIFO"):
			with self.subTest(valuation_method=valuation_method):
				item = make_item(
					properties={"allow_negative_stock": 1, "valuation_method": valuation_method}
				).name
				make_stock_entry(item_code=item, target=warehouse, qty=5, rate=100)
				make_stock_entry(item_code=item, source=warehouse, qty=9)
				receipt = make_purchase_receipt(item_code=item, warehouse=warehouse, qty=3, rate=300)
				purchase_return = make_purchase_receipt(
					item_code=item,
					warehouse=warehouse,
					qty=-2,
					rate=300,
					is_return=1,
					return_against=receipt.name,
				)

				self.assertSLEs(
					purchase_return,
					[
						{
							"qty_after_transaction": -3,
							"stock_value": -300,
							"stock_value_difference": -200,
							"stock_queue": [[-3, 100]],
						}
					],
				)

	def test_receipt_on_zero_rated_moving_average_shortfall_keeps_its_rate(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"allow_negative_stock": 1, "valuation_method": "Moving Average"}).name
		issue = make_stock_entry(item_code=item, source=warehouse, qty=10, do_not_submit=True)
		issue.items[0].allow_zero_valuation_rate = 1
		issue.submit()

		receipt_while_short = make_stock_entry(item_code=item, target=warehouse, qty=3, rate=100)
		self.assertSLEs(
			receipt_while_short,
			[
				{
					"qty_after_transaction": -7,
					"valuation_rate": 0,
					"stock_value": 0,
					"stock_value_difference": 0,
				}
			],
		)

		receipt = make_stock_entry(item_code=item, target=warehouse, qty=10, rate=100)
		self.assertSLEs(
			receipt,
			[
				{
					"qty_after_transaction": 3,
					"valuation_rate": 100,
					"stock_value": 300,
					"stock_value_difference": 300,
				}
			],
		)

	def test_dependent_gl_entry_reposting(self):
		def _get_stock_credit(doc):
			return frappe.db.get_value(
				"GL Entry",
				{
					"voucher_no": doc.name,
					"voucher_type": doc.doctype,
					"is_cancelled": 0,
					"account": "Stock In Hand - TCP1",
				},
				[{"SUM": "credit"}],
			)

		def _day(days):
			return add_to_date(date=today(), days=days)

		item = make_item().name
		A = "Stores - TCP1"
		B = "Work In Progress - TCP1"
		C = "Finished Goods - TCP1"

		make_stock_entry(item_code=item, to_warehouse=A, qty=5, rate=10, posting_date=_day(0))
		make_stock_entry(item_code=item, from_warehouse=A, to_warehouse=B, qty=5, posting_date=_day(1))
		depdendent_consumption = make_stock_entry(
			item_code=item, from_warehouse=B, qty=5, posting_date=_day(2)
		)
		self.assertEqual(50, _get_stock_credit(depdendent_consumption))

		# backdated receipt - should trigger GL repost of all previous stock entries
		bd_receipt = make_stock_entry(item_code=item, to_warehouse=A, qty=5, rate=20, posting_date=_day(-1))
		self.assertEqual(100, _get_stock_credit(depdendent_consumption))

		# cancelling receipt should reset it back
		bd_receipt.cancel()
		self.assertEqual(50, _get_stock_credit(depdendent_consumption))

		bd_receipt2 = make_stock_entry(item_code=item, to_warehouse=A, qty=2, rate=20, posting_date=_day(-2))
		# total as per FIFO -> 2 * 20 + 3 * 10 = 70
		self.assertEqual(70, _get_stock_credit(depdendent_consumption))

		# transfer WIP material to final destination and consume it all
		depdendent_consumption.cancel()
		make_stock_entry(item_code=item, from_warehouse=B, to_warehouse=C, qty=5, posting_date=_day(3))
		final_consumption = make_stock_entry(item_code=item, from_warehouse=C, qty=5, posting_date=_day(4))
		# exact amount gets consumed
		self.assertEqual(70, _get_stock_credit(final_consumption))

		# cancel original backdated receipt - should repost A -> B -> C
		bd_receipt2.cancel()
		# original amount
		self.assertEqual(50, _get_stock_credit(final_consumption))

	@patch.dict(frappe.flags, {"dont_execute_stock_reposts": True})
	def test_tie_breaking(self):
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost_entries

		item = make_item().name
		warehouse = "_Test Warehouse - _TC"

		posting_date = "2022-01-01"
		posting_time = "00:00:01"
		sle = frappe.qb.DocType("Stock Ledger Entry")

		def ordered_qty_after_transaction():
			return (
				frappe.qb.from_(sle)
				.select("qty_after_transaction")
				.where((sle.item_code == item) & (sle.warehouse == warehouse) & (sle.is_cancelled == 0))
				.orderby(sle.posting_datetime)
				.orderby(sle.creation)
			).run(pluck=True)

		first = make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=10,
			posting_time=posting_time,
			posting_date=posting_date,
			do_not_submit=True,
		)
		second = make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=1,
			posting_date=posting_date,
			posting_time=posting_time,
			do_not_submit=True,
		)

		first.submit()
		second.submit()

		self.assertEqual([10, 11], ordered_qty_after_transaction())

		first.cancel()
		repost_entries()
		self.assertEqual([1], ordered_qty_after_transaction())

		backdated = make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=1,
			posting_date="2021-01-01",
			posting_time=posting_time,
		)
		self.assertEqual([1, 2], ordered_qty_after_transaction())

		backdated.cancel()
		self.assertEqual([1], ordered_qty_after_transaction())

	@patch.dict(frappe.flags, {"dont_execute_stock_reposts": True})
	def test_same_time_entries_keep_bin_value_without_repost(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		warehouse = "_Test Warehouse - _TC"
		posting = {"posting_date": add_days(today(), -1), "posting_time": "10:00:00"}

		vouchers = [
			make_stock_entry(item_code=item, target=warehouse, qty=10, basic_rate=5, **posting).name,
			make_stock_entry(item_code=item, source=warehouse, qty=4, **posting).name,
			make_stock_entry(item_code=item, target=warehouse, qty=2, basic_rate=7, **posting).name,
		]

		bin = frappe.db.get_value(
			"Bin", {"item_code": item, "warehouse": warehouse}, ["actual_qty", "stock_value"], as_dict=True
		)
		self.assertEqual((bin.actual_qty, bin.stock_value), (8, 44))
		self.assertFalse(
			frappe.get_all(
				"Repost Item Valuation", or_filters={"item_code": item, "voucher_no": ["in", vouchers]}
			)
		)

	def test_repost_does_not_revive_entry_cancelled_midway(self):
		from erpnext.stock.stock_ledger import update_entries_after

		item_code = make_item().name
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=item_code, target=warehouse, qty=10, rate=100)
		second = make_stock_entry(item_code=item_code, target=warehouse, qty=5, rate=120)
		sle_name = frappe.db.get_value("Stock Ledger Entry", {"voucher_no": second.name, "is_cancelled": 0})

		process_sle = update_entries_after.process_sle

		def cancel_while_reposting(obj, sle):
			# the repost has already read this entry as active; the user cancels it now
			if sle.name == sle_name:
				frappe.db.set_value("Stock Ledger Entry", sle_name, "is_cancelled", 1)
			return process_sle(obj, sle)

		with patch.object(update_entries_after, "process_sle", cancel_while_reposting):
			update_entries_after(
				{
					"item_code": item_code,
					"warehouse": warehouse,
					"posting_date": "1900-01-01",
					"posting_time": "00:01",
				}
			)

		self.assertEqual(frappe.db.get_value("Stock Ledger Entry", sle_name, "is_cancelled"), 1)

	def test_timestamp_clash(self):
		item = make_item().name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=100,
			rate=10,
			posting_date="2021-01-01",
			posting_time="01:00:00",
		)

		make_stock_entry(
			item_code=item,
			from_warehouse=warehouse,
			qty=50,
			posting_date="2021-01-01",
			posting_time="02:00:00.1234",  # ms are possible when submitted without editing posting time
		)

		backdated_receipt = make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=100,
			posting_date="2021-01-01",
			rate=10,
			posting_time="02:00:00",  # same posting time as consumption but ms part stripped
		)

		try:
			backdated_receipt.cancel()
		except Exception:
			self.fail("Double processing of qty for clashing timestamp.")

	def test_previous_sle_with_clashed_timestamp(self):
		item = make_item().name
		warehouse = "_Test Warehouse - _TC"

		reciept1 = make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=100,
			rate=10,
			posting_date="2021-01-01",
			posting_time="02:00:00",
		)

		reciept2 = make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=5,
			posting_date="2021-01-01",
			rate=10,
			posting_time="02:00:00.1234",
		)

		sle = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": reciept1.name},
			fields=["qty_after_transaction", "actual_qty"],
		)
		self.assertEqual(sle[0].qty_after_transaction, 100)
		self.assertEqual(sle[0].actual_qty, 100)

		sle = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": reciept2.name},
			fields=["qty_after_transaction", "actual_qty"],
		)
		self.assertEqual(sle[0].qty_after_transaction, 105)
		self.assertEqual(sle[0].actual_qty, 5)

	def test_update_qty_in_future_sle_shifts_same_timestamp_later_entry(self):
		# update_qty_in_future_sle treats "future" as strictly after the current entry in the
		# (posting_datetime, creation) order. An entry sharing the exact posting timestamp but created
		# later must still have its running balance shifted; comparing posting_datetime alone would skip
		# it. The current entry itself (same timestamp, same creation) must not be shifted.
		from erpnext.stock.stock_ledger import update_qty_in_future_sle

		item = make_item().name
		warehouse = "_Test Warehouse - _TC"

		receipt1 = make_purchase_receipt(
			item_code=item,
			warehouse=warehouse,
			qty=10,
			rate=10,
			posting_date="2021-01-01",
			posting_time="02:00:00",
		)
		receipt2 = make_purchase_receipt(
			item_code=item,
			warehouse=warehouse,
			qty=20,
			rate=10,
			posting_date="2021-01-01",
			posting_time="02:00:00",  # identical timestamp, later creation
		)

		def sle(voucher):
			return frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": voucher.name, "is_cancelled": 0},
				["name", "posting_date", "posting_time", "creation", "qty_after_transaction"],
				as_dict=True,
			)

		sle1, sle2 = sle(receipt1), sle(receipt2)
		self.assertEqual(sle1.qty_after_transaction, 10)
		self.assertEqual(sle2.qty_after_transaction, 30)

		# Simulate a +5 qty shift originating at receipt1's ledger position.
		args = frappe._dict(
			{
				"item_code": item,
				"warehouse": warehouse,
				"voucher_type": "Purchase Receipt",
				"voucher_no": receipt1.name,
				"posting_date": sle1.posting_date,
				"posting_time": sle1.posting_time,
				"creation": sle1.creation,
				"actual_qty": 5,
			}
		)
		update_qty_in_future_sle(args, allow_negative_stock=True)

		# receipt2 (same timestamp, later creation) is shifted; receipt1 (the current entry) is not.
		self.assertEqual(frappe.db.get_value("Stock Ledger Entry", sle2.name, "qty_after_transaction"), 35)
		self.assertEqual(frappe.db.get_value("Stock Ledger Entry", sle1.name, "qty_after_transaction"), 10)

	def test_cancel_shifts_same_timestamp_delivery_notes(self):
		item = make_item().name
		warehouse = "_Test Warehouse - _TC"
		posting_date = today()
		posting_time = "10:00:00"

		make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=100,
			rate=10,
			posting_date=posting_date,
			posting_time="09:00:00",
		)

		dns = []
		for i in range(5):
			dns.append(
				create_delivery_note(
					item_code=item,
					warehouse=warehouse,
					qty=20,
					rate=10 * i,
					posting_date=posting_date,
					posting_time=posting_time,
				)
			)
		dn = dns[2]
		dn.cancel()

		expected_qty_after_transaction_of_dns3 = 40
		qty_after_transaction_of_dns3 = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": dns[3].name, "is_cancelled": 0},
			"qty_after_transaction",
		)

		self.assertEqual(expected_qty_after_transaction_of_dns3, qty_after_transaction_of_dns3)

	def test_get_next_stock_reco_respects_creation_order(self):
		# A stock reco sharing the exact posting timestamp of the current entry must only count as the
		# "next" reco when it was created after that entry. A reco created before it actually precedes
		# the entry and must not bound (truncate) the qty-shift range.
		from erpnext.stock.stock_ledger import get_next_stock_reco

		item = make_item().name
		warehouse = "_Test Warehouse - _TC"

		reco = create_stock_reconciliation(
			item_code=item,
			warehouse=warehouse,
			qty=10,
			rate=100,
			posting_date="2021-01-01",
			posting_time="02:00:00",
		)
		reco_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": reco.name, "is_cancelled": 0},
			["posting_date", "posting_time", "creation"],
			as_dict=True,
		)

		base_kwargs = {
			"item_code": item,
			"warehouse": warehouse,
			"voucher_no": "SOME-OTHER-VOUCHER",
			"posting_date": reco_sle.posting_date,
			"posting_time": reco_sle.posting_time,
		}

		# Current entry created AFTER the reco at the same timestamp -> reco precedes it -> not returned.
		after = {**base_kwargs, "creation": add_to_date(reco_sle.creation, seconds=5)}
		self.assertFalse(get_next_stock_reco(after))

		# Current entry created BEFORE the reco at the same timestamp -> reco follows it -> returned.
		before = {**base_kwargs, "creation": add_to_date(reco_sle.creation, seconds=-5)}
		result = get_next_stock_reco(before)
		self.assertTrue(result)
		self.assertEqual(result[0].voucher_no, reco.name)

	def test_get_next_stock_reco_uses_locking_read(self):
		# A plain read uses the snapshot, which misses a reco committed meanwhile by another session.
		from erpnext.stock.stock_ledger import get_next_stock_reco

		item = make_item().name
		warehouse = "_Test Warehouse - _TC"
		reco = create_stock_reconciliation(
			item_code=item, warehouse=warehouse, qty=10, rate=100, posting_date=add_days(today(), -1)
		)

		result = get_next_stock_reco(
			{
				"item_code": item,
				"warehouse": warehouse,
				"voucher_no": "SOME-OTHER-VOUCHER",
				"posting_date": add_days(today(), -2),
				"posting_time": "00:00:00",
			}
		)
		self.assertEqual(result[0].voucher_no, reco.name)
		if frappe.db.db_type == "mariadb":
			self.assertIn("for update", frappe.db.last_query.lower())

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 3, "currency_precision": 2})
	def test_transfer_invariants(self):
		"""Extact stock value should be transferred."""

		item = make_item(
			properties={
				"valuation_method": "Moving Average",
				"stock_uom": "Kg",
			}
		).name
		source_warehouse = "Stores - TCP1"
		target_warehouse = "Finished Goods - TCP1"

		make_purchase_receipt(
			item=item,
			warehouse=source_warehouse,
			qty=20,
			conversion_factor=1000,
			uom="Tonne",
			rate=156_526.0,
			company="_Test Company with perpetual inventory",
		)
		transfer = make_stock_entry(
			item=item, from_warehouse=source_warehouse, to_warehouse=target_warehouse, qty=1_728.0
		)

		sle = frappe.qb.DocType("Stock Ledger Entry")
		sles = (
			frappe.qb.from_(sle)
			.select("*")
			.where(sle.voucher_no == transfer.name)
			.where(sle.voucher_type == transfer.doctype)
			.where(sle.is_cancelled == 0)
			.orderby(CombineDatetime(sle.posting_date, sle.posting_time))
			.orderby(sle.creation)
			.run(as_dict=True)
		)
		self.assertEqual(abs(sles[0].stock_value_difference), sles[1].stock_value_difference)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 4, "currency_precision": 2})
	def test_zero_quantity_clears_residual_stock_value(self):
		warehouse = "_Test Warehouse - _TC"
		receipts = []
		for valuation_method in ("FIFO", "Moving Average"):
			for receipt_qty in (100.004, 99.996):
				item = make_item(properties={"valuation_method": valuation_method, "stock_uom": "Kg"}).name
				receipt = make_stock_entry(
					item_code=item, target=warehouse, qty=receipt_qty, rate=1000, posting_time="10:00:00"
				)
				receipt_value = frappe.db.get_value(
					"Stock Ledger Entry", {"voucher_no": receipt.name, "is_cancelled": 0}, "stock_value"
				)
				self.assertEqual(receipt_value, receipt_qty * 1000)
				receipts.append((valuation_method, receipt_qty, item, receipt_value))

		# Keep a fractional balance that rounds to zero at the new quantity precision.
		settings = frappe.get_doc("System Settings")
		settings.float_precision = 2
		settings.save()
		for valuation_method, receipt_qty, item, receipt_value in receipts:
			with self.subTest(valuation_method=valuation_method, receipt_qty=receipt_qty):
				issue = make_stock_entry(item_code=item, source=warehouse, qty=100, posting_time="11:00:00")
				sle = frappe.db.get_value(
					"Stock Ledger Entry",
					{"voucher_no": issue.name, "is_cancelled": 0},
					["qty_after_transaction", "stock_value", "stock_value_difference"],
					as_dict=True,
				)
				self.assertEqual(sle.qty_after_transaction, 0)
				self.assertEqual(sle.stock_value, 0)
				self.assertEqual(sle.stock_value_difference, -receipt_value)
				self.assertEqual(
					get_stock_balance(item, warehouse, issue.posting_date, issue.posting_time), 0
				)
				self.assertEqual(get_stock_value_on(warehouses=warehouse, item_code=item), 0)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 6, "currency_precision": 2})
	def test_queue_rate_for_small_leftover(self):
		"""A small leftover keeps its queue rate, not the rounding remainder of the stock value."""
		warehouse = "_Test Warehouse - _TC"
		for valuation_method in ("FIFO", "LIFO"):
			with self.subTest(valuation_method=valuation_method):
				item = make_item(properties={"valuation_method": valuation_method, "stock_uom": "Kg"}).name
				make_stock_entry(item_code=item, target=warehouse, qty=532.804521, rate=2)
				issue = make_stock_entry(item_code=item, source=warehouse, qty=532.804518)

				valuation_rate = frappe.db.get_value(
					"Stock Ledger Entry", {"voucher_no": issue.name, "is_cancelled": 0}, "valuation_rate"
				)
				self.assertEqual(valuation_rate, 2)

				receipt = make_stock_entry(item_code=item, target=warehouse, qty=40)
				self.assertEqual(receipt.items[0].basic_rate, 2)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 4})
	def test_negative_qty_with_precision(self):
		"Test if system precision is respected while validating negative qty."
		from erpnext.stock.doctype.item.test_item import create_item
		from erpnext.stock.utils import get_stock_balance

		item_code = "ItemPrecisionTest"
		warehouse = "_Test Warehouse - _TC"
		create_item(item_code, is_stock_item=1, stock_uom="Kg")

		create_stock_reconciliation(item_code=item_code, warehouse=warehouse, qty=559.8327, rate=100)

		make_stock_entry(item_code=item_code, source=warehouse, qty=470.84, rate=100)
		self.assertEqual(get_stock_balance(item_code, warehouse), 88.9927)

		settings = frappe.get_doc("System Settings")
		settings.float_precision = 3
		settings.save()

		# To deliver 100 qty we fall short of 11.0073 qty (11.007 with precision 3)
		# Stock up with 11.007 (balance in db becomes 99.9997, on UI it will show as 100)
		make_stock_entry(item_code=item_code, target=warehouse, qty=11.007, rate=100)
		self.assertEqual(get_stock_balance(item_code, warehouse), 100.0)

		# See if delivery note goes through
		# Negative qty error should not be raised as 99.9997 is 100 with precision 3 (system precision)
		dn = create_delivery_note(
			item_code=item_code,
			qty=100,
			rate=150,
			warehouse=warehouse,
			company="_Test Company",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			do_not_submit=True,
		)
		dn.submit()

		self.assertEqual(flt(get_stock_balance(item_code, warehouse), 3), 0.000)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 4})
	def test_future_negative_qty_with_precision(self):
		"""
		Ledger:
		| Voucher | Qty		| Balance
		-------------------
		| Reco	  | 559.8327| 559.8327
		| SE	  | -470.84	| [Backdated] (new bal: 88.9927)
		| SE	  | 11.007	| 570.8397 (new bal: 99.9997)
		| DN	  | -100	| 470.8397 (new bal: -0.0003)

		Check if future negative qty is asserted as per precision 3.
		-0.0003 should be considered as 0.000
		"""
		from erpnext.stock.doctype.item.test_item import create_item

		item_code = "ItemPrecisionTest"
		warehouse = "_Test Warehouse - _TC"
		create_item(item_code, is_stock_item=1, stock_uom="Kg")

		create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=559.8327,
			rate=100,
			posting_date=add_days(today(), -2),
		)
		make_stock_entry(item_code=item_code, target=warehouse, qty=11.007, rate=100)
		create_delivery_note(
			item_code=item_code,
			qty=100,
			rate=150,
			warehouse=warehouse,
			company="_Test Company",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
		)

		settings = frappe.get_doc("System Settings")
		settings.float_precision = 3
		settings.save()

		# Make backdated SE and make sure SE goes through as per precision (no negative qty error)
		make_stock_entry(
			item_code=item_code, source=warehouse, qty=470.84, rate=100, posting_date=add_days(today(), -1)
		)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 4})
	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_one_unit_shortfall_at_precision_is_negative_stock(self):
		item = make_item(properties={"stock_uom": "Kg"}).name
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=item, target=warehouse, qty=10.6323, rate=100)

		issue = make_stock_entry(item_code=item, source=warehouse, qty=10.6324, do_not_submit=True)
		self.assertRaises(NegativeStockError, issue.submit)

	def test_zero_qty_row_is_skipped(self):
		"""A zero-qty non-reconciliation row must be skipped entirely: no SLE,
		no crash, no reprocessing of the previous row's entry."""
		from erpnext.stock.stock_ledger import make_sl_entries

		item = make_item(properties={"is_stock_item": 1})
		voucher_no = f"zero-qty-{uuid4()}"

		make_sl_entries(
			[
				frappe._dict(
					item_code=item.name,
					warehouse="_Test Warehouse - _TC",
					company="_Test Company",
					posting_date=today(),
					posting_time="12:00:00",
					voucher_type="Stock Entry",
					voucher_no=voucher_no,
					actual_qty=0,
					stock_uom=item.stock_uom,
				)
			]
		)

		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"voucher_no": voucher_no}))

	def test_repost_with_diverged_posting_datetime(self):
		"""Reposting must use the stored posting_datetime, not one rebuilt from posting_date and posting_time."""
		from erpnext.stock.stock_ledger import get_sle_against_current_voucher

		raw = make_item().name
		fg = make_item().name
		warehouse = "_Test Warehouse - _TC"
		clash_time = "09:04:25.784069"

		make_stock_entry(
			item_code=fg,
			to_warehouse=warehouse,
			qty=123,
			rate=2,
			posting_date="2026-08-20",
			posting_time="10:00:00",
		)
		make_stock_entry(
			item_code=fg,
			to_warehouse=warehouse,
			qty=500,
			rate=2,
			posting_date="2026-08-22",
			posting_time="10:00:00",
		)
		make_stock_entry(
			item_code=raw,
			to_warehouse=warehouse,
			qty=500,
			rate=2,
			posting_date="2026-08-21",
			posting_time="10:00:00",
		)

		# issue posted first, then a repack producing the same item at the same posting time
		make_stock_entry(
			item_code=fg,
			from_warehouse=warehouse,
			qty=500,
			posting_date="2026-08-24",
			posting_time=clash_time,
		)

		repack = make_stock_entry(
			item_code=raw, source=warehouse, qty=500, rate=2, purpose="Repack", do_not_save=True
		)
		repack.set_posting_time = 1
		repack.posting_date = "2026-08-24"
		repack.posting_time = clash_time
		repack.append(
			"items", {"item_code": fg, "t_warehouse": warehouse, "qty": 500, "conversion_factor": 1}
		)
		repack.save()
		repack.submit()

		make_stock_entry(
			item_code=fg, from_warehouse=warehouse, qty=8, posting_date="2026-08-25", posting_time="10:00:00"
		)

		# mimic a repair that backdates the stored value and leaves posting_time untouched
		incoming = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": repack.name, "item_code": fg, "actual_qty": (">", 0)},
			["name", "posting_date", "posting_time", "creation"],
			as_dict=True,
		)
		frappe.db.set_value(
			"Stock Ledger Entry",
			incoming.name,
			"posting_datetime",
			"2026-08-24 09:04:25.784068",
			update_modified=False,
		)

		# the row must stay reachable through its own voucher
		found = get_sle_against_current_voucher(
			frappe._dict(
				{
					"item_code": fg,
					"warehouse": warehouse,
					"posting_date": incoming.posting_date,
					"posting_time": incoming.posting_time,
					"creation": incoming.creation,
					"name": incoming.name,
				}
			)
		)
		self.assertEqual([d.name for d in found], [incoming.name])

		riv = frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Item and Warehouse",
				"item_code": raw,
				"warehouse": warehouse,
				"posting_date": "2026-08-21",
				"posting_time": "00:00:00",
				"company": "_Test Company",
				"allow_negative_stock": 1,
			}
		).insert()
		riv.submit()

		# the backdated row is replayed instead of contributing a stale balance
		sle = frappe.qb.DocType("Stock Ledger Entry")
		balances = (
			frappe.qb.from_(sle)
			.select(sle.qty_after_transaction)
			.where((sle.item_code == fg) & (sle.warehouse == warehouse) & (sle.is_cancelled == 0))
			.orderby(sle.posting_datetime)
			.orderby(sle.creation)
		).run(pluck=True)

		self.assertEqual([flt(b) for b in balances], [123.0, 623.0, 1123.0, 623.0, 615.0])
		self.assertEqual(
			flt(frappe.db.get_value("Bin", {"item_code": fg, "warehouse": warehouse}, "actual_qty")), 615.0
		)

	def test_previous_sle_includes_backdated_entry_created_later(self):
		"""A backdated SLE created after a later-posted one (concurrent submits) must still be its previous SLE."""
		from erpnext.stock.stock_ledger import get_previous_sle_of_current_voucher

		item = make_item().name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=100,
			rate=10,
			posting_date="2026-01-06",
			posting_time="10:00:00",
		)
		issue = make_stock_entry(
			item_code=item,
			from_warehouse=warehouse,
			qty=5,
			posting_date="2026-01-06",
			posting_time="10:17:20",
		)
		# posted before the issue but created after it, as when both are submitted at the same moment
		receipt = make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=10,
			rate=10,
			posting_date="2026-01-06",
			posting_time="10:17:09",
		)

		issue_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": issue.name, "is_cancelled": 0},
			[
				"name",
				"item_code",
				"warehouse",
				"posting_date",
				"posting_time",
				"posting_datetime",
				"creation",
			],
			as_dict=True,
		)
		receipt_sle = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": receipt.name, "is_cancelled": 0}
		)
		self.assertGreater(
			frappe.db.get_value("Stock Ledger Entry", receipt_sle, "creation"), issue_sle.creation
		)

		previous_sle = get_previous_sle_of_current_voucher(
			frappe._dict(
				{
					"item_code": item,
					"warehouse": warehouse,
					"posting_date": issue_sle.posting_date,
					"posting_time": issue_sle.posting_time,
					"posting_datetime": issue_sle.posting_datetime,
					"creation": issue_sle.creation,
					"sle_id": issue_sle.name,
				}
			)
		)
		self.assertEqual(previous_sle.name, receipt_sle)
		self.assertEqual(previous_sle.qty_after_transaction, 110)

	def test_repost_decision_ignores_stale_future_sle_result(self):
		"""A concurrent later-posted SLE committed after this voucher's snapshot must still trigger a repost."""
		from erpnext.controllers.stock_controller import future_sle_exists

		item = make_item().name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=100,
			rate=10,
			posting_date="2026-01-06",
			posting_time="10:00:00",
		)
		make_stock_entry(
			item_code=item,
			from_warehouse=warehouse,
			qty=5,
			posting_date="2026-01-06",
			posting_time="10:17:20",
		)
		receipt = make_stock_entry(
			item_code=item,
			to_warehouse=warehouse,
			qty=10,
			rate=10,
			posting_date="2026-01-06",
			posting_time="10:17:09",
		)

		def repost_entries():
			return frappe.get_all(
				"Repost Item Valuation",
				filters={"docstatus": 1},
				or_filters={"voucher_no": receipt.name, "item_code": item},
				pluck="name",
			)

		existing = set(repost_entries())

		# the snapshot read taken before the later entry committed left "no future SLE" in the cache
		frappe.local.future_sle = {(receipt.doctype, receipt.name): frappe._dict({})}
		receipt.repost_future_sle_and_gle()

		self.assertTrue(set(repost_entries()) - existing)

		args = frappe._dict(
			{
				"voucher_type": receipt.doctype,
				"voucher_no": receipt.name,
				"posting_date": receipt.posting_date,
				"posting_time": receipt.posting_time,
			}
		)
		self.assertTrue(future_sle_exists(args, for_update=True))
		if frappe.db.db_type == "mariadb":
			self.assertIn("for update", frappe.db.last_query.lower())

	def test_locking_future_sle_read_scans_only_item_warehouse_ranges(self):
		from erpnext.controllers.stock_controller import future_sle_exists

		if frappe.db.db_type != "mariadb":
			return

		warehouse = "_Test Warehouse - _TC"
		items = [make_item().name for _ in range(20)]
		for item in items:
			make_stock_entry(
				item_code=item, to_warehouse=warehouse, qty=10, rate=10, posting_date="2026-01-06"
			)
			make_stock_entry(item_code=item, from_warehouse=warehouse, qty=5, posting_date="2026-01-08")

		receipt = make_stock_entry(
			item_code=items[0],
			to_warehouse=warehouse,
			qty=10,
			rate=10,
			posting_date="2026-01-07",
			do_not_save=True,
		)
		for item in items[1:]:
			receipt.append(
				"items", {"item_code": item, "t_warehouse": warehouse, "qty": 10, "basic_rate": 10}
			)
		receipt.submit()

		args = frappe._dict(
			voucher_type=receipt.doctype,
			voucher_no=receipt.name,
			posting_date=receipt.posting_date,
			posting_time=receipt.posting_time,
		)
		self.assertEqual(future_sle_exists(args, for_update=True), 20)

		plan = frappe.db.sql(f"explain {frappe.db.last_query}", as_dict=True)
		self.assertEqual(
			[(row.type, row.key) for row in plan],
			[("range", "item_code_warehouse_posting_datetime_creation_index")],
		)

	def test_locking_read_of_current_voucher_sle_scans_only_its_item_warehouse(self):
		from erpnext.stock.stock_ledger import get_sle_against_current_voucher

		if frappe.db.db_type != "mariadb":
			return

		receipt = make_stock_entry(
			item_code=make_item().name, to_warehouse="_Test Warehouse - _TC", qty=5, rate=10
		)
		sle = frappe.get_last_doc("Stock Ledger Entry", filters={"voucher_no": receipt.name})

		rows = get_sle_against_current_voucher(
			frappe._dict(
				item_code=sle.item_code,
				warehouse=sle.warehouse,
				posting_datetime=sle.posting_datetime,
				creation=sle.creation,
			)
		)
		self.assertEqual([row.name for row in rows], [sle.name])

		plan = frappe.db.sql(f"explain {frappe.db.last_query}", as_dict=True)
		self.assertEqual([row.key for row in plan], ["item_code_warehouse_posting_datetime_creation_index"])

	def test_locking_read_of_next_stock_reco_scans_only_its_item_warehouse(self):
		from erpnext.stock.stock_ledger import get_next_stock_reco

		if frappe.db.db_type != "mariadb":
			return

		item = make_item().name
		warehouse = "_Test Warehouse - _TC"
		make_stock_entry(item_code=item, to_warehouse=warehouse, qty=5, rate=10, posting_date="2026-01-06")
		reco = create_stock_reconciliation(
			item_code=item, warehouse=warehouse, qty=8, rate=10, posting_date="2026-01-08"
		)

		next_reco = get_next_stock_reco(
			frappe._dict(
				item_code=item,
				warehouse=warehouse,
				voucher_no="",
				posting_date="2026-01-07",
				posting_time="10:00:00",
			)
		)
		self.assertEqual([row.voucher_no for row in next_reco], [reco.name])

		plan = frappe.db.sql(f"explain {frappe.db.last_query}", as_dict=True)
		self.assertEqual(
			[row.possible_keys for row in plan], ["item_code_warehouse_posting_datetime_creation_index"]
		)

	def test_internal_transfer_check_reads_only_the_receipt_header(self):
		from erpnext.stock.stock_ledger import is_internal_transfer

		receipt = make_purchase_receipt(item_code=make_item().name, qty=5, rate=10)
		sle = frappe.get_last_doc("Stock Ledger Entry", filters={"voucher_no": receipt.name})
		frappe.clear_document_cache("Purchase Receipt", receipt.name)

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			self.assertFalse(is_internal_transfer(sle))

		self.assertFalse(
			[query for query in get_query_texts(queries) if "`tabPurchase Receipt Item`" in query]
		)

	def test_repost_keeps_the_fifo_lot_of_a_serial_finished_good(self):
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost_entries

		company = "_Test Company with perpetual inventory"
		source, warehouse = "Finished Goods - TCP1", "Stores - TCP1"
		rm = make_item(properties={"valuation_method": "FIFO"}).name
		fg = make_item(
			properties={
				"valuation_method": "FIFO",
				"has_serial_no": 1,
				"use_serial_no_wise_valuation": 0,
				"serial_no_series": "RFL-.#####",
			}
		).name
		make_stock_entry(
			item_code=rm, target=source, qty=19, rate=121, company=company, posting_date=add_days(today(), -6)
		)
		repack = make_stock_entry(
			item_code=rm,
			source=source,
			qty=2,
			purpose="Repack",
			company=company,
			posting_date=add_days(today(), -2),
			do_not_save=True,
		)
		repack.append(
			"items",
			{"item_code": fg, "t_warehouse": warehouse, "qty": 5, "transfer_qty": 5, "is_finished_item": 1},
		)
		repack.save()
		repack.submit()

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			receipt = make_stock_entry(
				item_code=fg,
				target=warehouse,
				qty=2,
				rate=113,
				company=company,
				posting_date=add_days(today(), -3),
				do_not_save=True,
			)
			receipt.append(
				"items",
				{
					"item_code": rm,
					"t_warehouse": source,
					"qty": 14,
					"transfer_qty": 14,
					"basic_rate": 19,
					"set_basic_rate_manually": 1,
				},
			)
			receipt.save()
			receipt.submit()
			make_stock_entry(
				item_code=fg,
				target=warehouse,
				qty=4,
				rate=108,
				company=company,
				posting_date=add_days(today(), -4),
			)
		repost_entries()

		issue = make_stock_entry(
			item_code=fg, source=warehouse, qty=8, company=company, posting_date=add_days(today(), -1)
		)
		self.assertSLEs(issue, [{"stock_value_difference": -(4 * 108 + 2 * 113 + 2 * 48.4)}])

	def test_rate_with_no_earlier_stock_ignores_later_entries(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = make_item(properties={"valuation_method": "Moving Average", "valuation_rate": 50}).name
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		make_stock_entry(
			item_code=item,
			target=warehouse,
			qty=5,
			rate=300,
			company=company,
			posting_date=add_days(today(), -1),
		)

		dn_return = create_delivery_note(
			item_code=item,
			qty=-3,
			rate=500,
			company=company,
			warehouse=warehouse,
			is_return=1,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			posting_date=add_days(today(), -3),
		)
		self.assertSLEs(dn_return, [{"stock_value_difference": 150}])

		make_stock_entry(item_code=item, target=warehouse, qty=5, rate=1000, company=company)
		frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Item and Warehouse",
				"item_code": item,
				"warehouse": warehouse,
				"company": company,
				"posting_date": add_days(today(), -7),
				"posting_time": "00:00:00",
			}
		).submit()

		self.assertSLEs(dn_return, [{"stock_value_difference": 150}])

	def test_undated_rate_lookup_reads_the_latest_entry(self):
		from erpnext.stock.utils import _get_incoming_rate

		item = make_item(properties={"valuation_method": "FIFO", "valuation_rate": 50}).name
		company = "_Test Company with perpetual inventory"
		make_stock_entry(item_code=item, target="Stores - TCP1", qty=5, rate=300, company=company)

		rate = _get_incoming_rate(
			{"item_code": item, "warehouse": "Stores - TCP1", "qty": 1, "company": company}
		)

		self.assertEqual(rate, 300)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_bin_after_a_failed_submit_reuses_its_name(self):
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		item_a = make_item(properties={"valuation_method": "FIFO"}).name
		item_b = make_item(properties={"valuation_method": "FIFO"}).name

		make_stock_entry(
			item_code=item_a,
			target=warehouse,
			qty=5,
			rate=10,
			company=company,
			posting_date=add_days(today(), -5),
		)
		make_stock_entry(
			item_code=item_a, source=warehouse, qty=5, company=company, posting_date=add_days(today(), -1)
		)
		make_stock_entry(
			item_code=item_b,
			target=warehouse,
			qty=2,
			rate=10,
			company=company,
			posting_date=add_days(today(), -1),
		)

		frappe.db.savepoint("failed_submit")
		failed = make_stock_entry(
			item_code=item_a,
			source=warehouse,
			qty=2,
			company=company,
			posting_date=add_days(today(), -3),
			do_not_submit=True,
		)
		self.assertRaises(frappe.ValidationError, failed.submit)
		frappe.db.rollback(save_point="failed_submit")

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			receipt = make_stock_entry(
				item_code=item_b,
				target=warehouse,
				qty=3,
				rate=20,
				company=company,
				posting_date=add_days(today(), -2),
			)

		self.assertEqual(receipt.name, failed.name)
		self.assertEqual(
			frappe.db.get_value("Bin", {"item_code": item_b, "warehouse": warehouse}, "actual_qty"), 5
		)

	@patch.dict(frappe.flags, {"dont_execute_stock_reposts": True})
	def test_transfer_after_cancel_with_pending_repost(self):
		item, transfer = make_transfer_with_later_receipts("Moving Average")
		transfer.cancel()

		new_transfer = make_stock_entry(
			item_code=item, source="Stores - TCP1", target="Work In Progress - TCP1", qty=100
		)

		self.assertSLEs(
			new_transfer,
			[
				{"warehouse": "Stores - TCP1", "stock_value": 50, "stock_value_difference": -1000},
				{"warehouse": "Work In Progress - TCP1", "stock_value": 1100, "stock_value_difference": 1000},
			],
		)
		self.assertFalse(frappe.get_all("GL Entry", {"voucher_no": new_transfer.name, "is_cancelled": 0}))

	@patch.dict(frappe.flags, {"dont_execute_stock_reposts": True})
	def test_fifo_transfer_after_cancel_with_pending_repost(self):
		item, transfer = make_transfer_with_later_receipts("FIFO")
		transfer.cancel()

		new_transfer = make_stock_entry(
			item_code=item, source="Stores - TCP1", target="Work In Progress - TCP1", qty=100
		)

		self.assertSLEs(
			new_transfer,
			[
				{"stock_value_difference": -1000, "valuation_rate": 10, "stock_queue": [[5, 10]]},
				{"stock_value_difference": 1000, "valuation_rate": 10, "stock_queue": [[110, 10]]},
			],
		)

	@patch.dict(frappe.flags, {"dont_execute_stock_reposts": True})
	def test_issue_after_backdated_receipt_with_pending_repost(self):
		item = make_item(properties={"valuation_method": "Moving Average"}).name
		posting_date = add_days(today(), -1)
		for posting_time, qty, rate in (("06:00:00", 10, 10), ("08:00:00", 10, 10), ("07:00:00", 20, 25)):
			make_stock_entry(
				item_code=item,
				target="Stores - TCP1",
				qty=qty,
				rate=rate,
				posting_date=posting_date,
				posting_time=posting_time,
			)

		issue = make_stock_entry(item_code=item, source="Stores - TCP1", qty=40)

		self.assertSLEs(
			issue, [{"qty_after_transaction": 0, "stock_value": 0, "stock_value_difference": -700}]
		)

	def test_last_inward_dimensions_with_many_serial_nos(self):
		item_code = make_item(properties={"has_serial_no": 1, "serial_no_series": "TEST-LIDSN-.#####"}).name
		receipt = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=1, rate=100)
		serial_no = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)[0]
		sle = frappe.get_doc("Stock Ledger Entry", {"voucher_no": receipt.name, "is_cancelled": 0})
		sle.db_set({"serial_and_batch_bundle": None, "serial_no": f"OTHER-SN\n{serial_no}"})

		# over 48 KB of serial nos for the legacy serial_no regex
		serial_nos = [f"DUMMY-SN-{i:08d}" for i in range(4000)] + [serial_no]
		last_inward = sle.get_last_inward_dimensions(serial_nos, [frappe._dict(fieldname="warehouse")])
		self.assertEqual(last_inward[serial_no].warehouse, "_Test Warehouse - _TC")


def make_transfer_with_later_receipts(valuation_method):
	item = make_item(properties={"valuation_method": valuation_method}).name
	posting_date = add_days(today(), -1)
	make_stock_entry(
		item_code=item,
		target="Stores - TCP1",
		qty=100,
		rate=10,
		posting_date=posting_date,
		posting_time="06:00:00",
	)
	transfer = make_stock_entry(
		item_code=item,
		source="Stores - TCP1",
		target="Work In Progress - TCP1",
		qty=100,
		posting_date=posting_date,
		posting_time="07:00:00",
	)
	make_stock_entry(
		item_code=item,
		target="Stores - TCP1",
		qty=5,
		rate=10,
		posting_date=posting_date,
		posting_time="08:00:00",
	)
	make_stock_entry(
		item_code=item,
		target="Work In Progress - TCP1",
		qty=10,
		rate=10,
		posting_date=posting_date,
		posting_time="09:00:00",
	)

	return item, transfer


def create_repack_entry(**args):
	args = frappe._dict(args)
	repack = frappe.new_doc("Stock Entry")
	repack.stock_entry_type = "Repack"
	repack.company = args.company or "_Test Company"
	repack.posting_date = args.posting_date
	repack.set_posting_time = 1
	repack.append(
		"items",
		{
			"item_code": "_Test Item for Reposting",
			"s_warehouse": "Stores - _TC",
			"qty": 5,
			"conversion_factor": 1,
			"expense_account": "Stock Adjustment - _TC",
			"cost_center": "Main - _TC",
		},
	)

	repack.append(
		"items",
		{
			"item_code": "_Test Finished Item for Reposting",
			"t_warehouse": "Finished Goods - _TC",
			"qty": 1,
			"conversion_factor": 1,
			"expense_account": "Stock Adjustment - _TC",
			"cost_center": "Main - _TC",
		},
	)

	repack.append(
		"additional_costs",
		{
			"expense_account": "Freight and Forwarding Charges - _TC",
			"description": "transport cost",
			"amount": 40,
		},
	)

	repack.save()
	repack.submit()

	return repack


def create_product_bundle_item(new_item_code, packed_items):
	from erpnext.selling.doctype.product_bundle.product_bundle import get_active_product_bundle

	if not get_active_product_bundle(new_item_code):
		item = frappe.new_doc("Product Bundle")
		item.new_item_code = new_item_code

		for d in packed_items:
			item.append("items", {"item_code": d[0], "qty": d[1]})

		item.insert()
		item.submit()


def create_items(items, uoms=None):
	for d in items:
		make_item(d, properties={"valuation_method": "FIFO"}, uoms=uoms)

	return items


def setup_item_valuation_test(
	valuation_method="FIFO", suffix=None, use_batchwise_valuation=1, batches_list=None
):
	from erpnext.stock.doctype.item.test_item import make_item

	if batches_list is None:
		batches_list = ["X", "Y"]
	if not suffix:
		suffix = get_unique_suffix()

	item = make_item(
		f"IV - Test Item {valuation_method} {suffix}",
		dict(valuation_method=valuation_method, has_batch_no=1, create_new_batch=1),
	)
	warehouses = [f"IV - Test Warehouse {i} - _TC" for i in ["J", "K"]]
	batches = [f"IV - Test Batch {i} {valuation_method} {suffix}" for i in batches_list]

	for i, batch_id in enumerate(batches):
		if batch_name := frappe.db.get_value("Batch", {"item": item.item_code, "batch_id": batch_id}, "name"):
			batches[i] = batch_name
		else:
			ubw = use_batchwise_valuation
			if isinstance(use_batchwise_valuation, list | tuple):
				ubw = use_batchwise_valuation[i]
			batch = frappe.get_doc(
				frappe._dict(
					doctype="Batch", batch_id=batch_id, item=item.item_code, use_batchwise_valuation=ubw
				)
			).insert()
			batch.use_batchwise_valuation = ubw
			batch.db_update()
			batches[i] = batch.name

	return item.item_code, warehouses, batches


def create_purchase_receipt_entries_for_batchwise_item_valuation_test(pr_entry_list):
	from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

	prs = []

	for item, warehouse, batch_no, qty, rate in pr_entry_list:
		pr = make_purchase_receipt(item=item, warehouse=warehouse, qty=qty, rate=rate, batch_no=batch_no)
		prs.append(pr)

	return prs


def create_delivery_note_entries_for_batchwise_item_valuation_test(dn_entry_list):
	dns = []
	for item, warehouse, batch_no, qty, rate in dn_entry_list:
		dn = create_delivery_note(item=item, warehouse=warehouse, qty=qty, rate=rate, do_not_save=True)

		dn.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": dn.items[0].item_code,
					"qty": dn.items[0].qty * (-1 if not dn.is_return else 1),
					"batches": frappe._dict({batch_no: qty}),
					"type_of_transaction": "Outward",
					"warehouse": dn.items[0].warehouse,
					"posting_date": dn.posting_date,
					"posting_time": dn.posting_time,
					"voucher_type": "Delivery Note",
					"do_not_submit": 1,
				}
			)
		).name

		dn.items[0].batch_no = batch_no
		dn.insert()
		dn.submit()
		dns.append(dn)
	return dns


def fetch_sle_details_for_doc_list(doc_list, columns, as_dict=1):
	return frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_no": ["in", [doc.name for doc in doc_list]], "docstatus": 1},
		fields=columns,
		order_by="posting_datetime asc, creation asc",
		as_list=not as_dict,
	)


def get_stock_value_from_q(q):
	return sum(r * q for r, q in json.loads(q))


def create_stock_entry_entries_for_batchwise_item_valuation_test(se_entry_list, purpose):
	ses = []
	for item, source, target, batch, qty, rate, posting_date in se_entry_list:
		args = dict(
			item_code=item,
			qty=qty,
			company="_Test Company",
			batch_no=batch,
			posting_date=posting_date,
			purpose=purpose,
		)

		if purpose == "Material Receipt":
			args.update(dict(to_warehouse=target, rate=rate))

		elif purpose == "Material Issue":
			args.update(dict(from_warehouse=source))

		elif purpose == "Material Transfer":
			args.update(dict(from_warehouse=source, to_warehouse=target))

		else:
			raise ValueError(f"Invalid purpose: {purpose}")
		ses.append(make_stock_entry(**args))

	return ses


def get_unique_suffix():
	# Used to isolate valuation sensitive
	# tests to prevent future tests from failing.
	return str(uuid4())[:8].upper()
