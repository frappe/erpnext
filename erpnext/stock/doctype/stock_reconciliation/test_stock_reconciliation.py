# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

# ERPNext - web based ERP (http://erpnext.com)
# For license information, please see license.txt

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days, cstr, flt, nowdate, nowtime

from erpnext.accounts.default_accounts import STOCK_ADJUSTMENT, get_default_account
from erpnext.accounts.utils import get_stock_and_account_balance
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
	get_serial_numbers_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import (
	EmptyStockReconciliationItemsError,
	StockReconciliation,
	get_difference_account,
	get_items,
	get_stock_balance_for,
)
from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.stock_ledger import get_previous_sle, update_entries_after
from erpnext.stock.tests.test_utils import StockTestMixin
from erpnext.stock.utils import (
	_get_incoming_rate,
	get_combine_datetime,
	get_stock_balance,
	get_stock_value_on,
	get_valuation_method,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestStockReconciliation(ERPNextTestSuite, StockTestMixin):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# Creating the dimension alters tables, which commits the open transaction,
		# so do it before setUp changes Stock Settings.
		make_plant_dimension()

	def setUp(self):
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		frappe.local.future_sle = {}
		frappe.flags.pop("dont_execute_stock_reposts", None)

	def test_reco_for_fifo(self):
		self._test_reco_sle_gle("FIFO")

	def test_reco_for_moving_average(self):
		self._test_reco_sle_gle("Moving Average")

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 1})
	def _test_reco_sle_gle(self, valuation_method):
		item_code = self.make_item(properties={"valuation_method": valuation_method}).name

		insert_existing_sle(warehouse="Stores - TCP1", item_code=item_code)
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")
		# [[qty, valuation_rate, posting_date,
		# 		posting_time, expected_stock_value, bin_qty, bin_valuation]]

		input_data = [
			[50, 1000, "2012-12-26", "12:00"],
			[25, 900, "2012-12-26", "12:00"],
			["", 1000, "2012-12-20", "12:05"],
			[20, "", "2012-12-26", "12:05"],
			[0, "", "2012-12-31", "12:10"],
		]

		for d in input_data:
			last_sle = get_previous_sle(
				{
					"item_code": item_code,
					"warehouse": "Stores - TCP1",
					"posting_date": d[2],
					"posting_time": d[3],
				}
			)

			# submit stock reconciliation
			stock_reco = create_stock_reconciliation(
				item_code=item_code,
				qty=d[0],
				rate=d[1],
				posting_date=d[2],
				posting_time=d[3],
				warehouse="Stores - TCP1",
				company=company,
				expense_account="Stock Adjustment - TCP1",
			)

			# check stock value
			sle = frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_type": "Stock Reconciliation", "voucher_no": stock_reco.name},
				fields=["qty_after_transaction", "stock_value"],
			)

			qty_after_transaction = flt(d[0]) if d[0] != "" else flt(last_sle.get("qty_after_transaction"))

			valuation_rate = flt(d[1]) if d[1] != "" else flt(last_sle.get("valuation_rate"))

			if qty_after_transaction == last_sle.get(
				"qty_after_transaction"
			) and valuation_rate == last_sle.get("valuation_rate"):
				self.assertFalse(sle)
			else:
				self.assertEqual(flt(sle[0].qty_after_transaction, 1), flt(qty_after_transaction, 1))
				self.assertEqual(flt(sle[0].stock_value, 1), flt(qty_after_transaction * valuation_rate, 1))

				# no gl entries
				self.assertTrue(
					frappe.db.get_value(
						"Stock Ledger Entry",
						{"voucher_type": "Stock Reconciliation", "voucher_no": stock_reco.name},
					)
				)

				acc_bal, stock_bal, wh_list = get_stock_and_account_balance(
					"Stock In Hand - TCP1", stock_reco.posting_date, stock_reco.company
				)
				self.assertEqual(flt(acc_bal, 1), flt(stock_bal, 1))

				stock_reco.cancel()

	def test_get_items(self):
		create_warehouse(
			"_Test Warehouse Group 1",
			{"is_group": 1, "company": "_Test Company", "parent_warehouse": "All Warehouses - _TC"},
		)
		create_warehouse(
			"_Test Warehouse Ledger 1",
			{
				"is_group": 0,
				"parent_warehouse": "_Test Warehouse Group 1 - _TC",
				"company": "_Test Company",
			},
		)

		create_item(
			"_Test Stock Reco Item",
			is_stock_item=1,
			valuation_rate=100,
			stock_uom="_Test UOM",
			warehouse="_Test Warehouse Ledger 1 - _TC",
			opening_stock=100,
		)

		items = get_items("_Test Warehouse Group 1 - _TC", nowdate(), nowtime(), "_Test Company")

		self.assertEqual(
			["_Test Stock Reco Item", "_Test Warehouse Ledger 1 - _TC", 100, "_Test UOM"],
			[items[0]["item_code"], items[0]["warehouse"], items[0]["qty"], items[0]["stock_uom"]],
		)

	def test_difference_account_needs_company_and_reconciliation_access(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		users = {}
		for company in ("_Test Company 1", "_Test Company"):
			users[company] = create_user(
				f"reco-account-{frappe.scrub(company)}@example.com", "Stock Manager"
			).name
			if not frappe.db.exists("User Permission", {"user": users[company], "allow": "Company"}):
				add_user_permission("Company", company, users[company])
		projects_user = create_user("reco-account-projects@example.com", "Projects User").name
		self.addCleanup(frappe.set_user, "Administrator")

		for user in (projects_user, users["_Test Company 1"]):
			frappe.set_user(user)
			self.assertRaises(
				frappe.PermissionError, get_difference_account, "Opening Stock", "_Test Company"
			)

		frappe.set_user(users["_Test Company"])
		self.assertEqual(get_difference_account("Opening Stock", "_Test Company"), "Temporary Opening - _TC")

	def test_difference_account_applies_company_permission_for_stock_reconciliation(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		user = create_user("reco-account-scoped@example.com", "Stock Manager").name
		if not frappe.db.exists("User Permission", {"user": user, "allow": "Company"}):
			add_user_permission("Company", "_Test Company 1", user, applicable_for="Stock Reconciliation")
		self.addCleanup(frappe.set_user, "Administrator")

		frappe.set_user(user)
		self.assertRaises(frappe.PermissionError, get_difference_account, "Opening Stock", "_Test Company")
		self.assertEqual(
			get_difference_account("Opening Stock", "_Test Company 1"), "Temporary Opening - _TC1"
		)

	def test_stock_reco_for_serialized_item(self):
		to_delete_records = []

		# Add new serial nos
		serial_item_code = "Stock-Reco-Serial-Item-1"
		serial_warehouse = "_Test Warehouse for Stock Reco1 - _TC"

		sr = create_stock_reconciliation(
			item_code=serial_item_code, warehouse=serial_warehouse, qty=5, rate=200
		)

		serial_nos = frappe.get_doc(
			"Serial and Batch Bundle", sr.items[0].serial_and_batch_bundle
		).get_serial_nos()
		self.assertEqual(len(serial_nos), 5)

		args = {
			"item_code": serial_item_code,
			"warehouse": serial_warehouse,
			"qty": -5,
			"posting_date": add_days(sr.posting_date, 1),
			"posting_time": nowtime(),
			"serial_and_batch_bundle": sr.items[0].serial_and_batch_bundle,
		}

		valuation_rate = _get_incoming_rate(args)
		self.assertEqual(valuation_rate, 200)

		to_delete_records.append(sr.name)

		sr = create_stock_reconciliation(
			item_code=serial_item_code, warehouse=serial_warehouse, qty=5, rate=300, serial_no=serial_nos
		)

		sn_doc = frappe.get_doc("Serial and Batch Bundle", sr.items[0].serial_and_batch_bundle)

		self.assertEqual(len(sn_doc.get_serial_nos()), 5)

		args = {
			"item_code": serial_item_code,
			"warehouse": serial_warehouse,
			"qty": -5,
			"posting_date": add_days(sr.posting_date, 1),
			"posting_time": nowtime(),
			"serial_and_batch_bundle": sr.items[0].serial_and_batch_bundle,
		}

		valuation_rate = _get_incoming_rate(args)
		self.assertEqual(valuation_rate, 300)

		to_delete_records.append(sr.name)
		to_delete_records.reverse()

		for d in to_delete_records:
			stock_doc = frappe.get_doc("Stock Reconciliation", d)
			stock_doc.cancel()

	def test_stock_reco_for_batch_item(self):
		to_delete_records = []

		# Add new serial nos
		item_code = "Stock-Reco-batch-Item-123"
		warehouse = "_Test Warehouse for Stock Reco2 - _TC"
		self.make_item(
			item_code,
			frappe._dict(
				{
					"is_stock_item": 1,
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": "SRBI123-.#####",
				}
			),
		)

		sr = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=5, rate=200, do_not_save=1
		)
		sr.save()
		sr.submit()
		sr.load_from_db()

		batch_no = get_batch_from_bundle(sr.items[0].serial_and_batch_bundle)
		self.assertTrue(batch_no)
		to_delete_records.append(sr.name)

		sr1 = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=6, rate=300, batch_no=batch_no
		)

		args = {
			"item_code": item_code,
			"warehouse": warehouse,
			"posting_date": nowdate(),
			"posting_time": nowtime(),
			"serial_and_batch_bundle": sr1.items[0].serial_and_batch_bundle,
		}

		valuation_rate = _get_incoming_rate(args)
		self.assertEqual(valuation_rate, 300)
		to_delete_records.append(sr1.name)

		sr2 = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=0, rate=0, batch_no=batch_no
		)

		stock_value = get_stock_value_on(warehouse, nowdate(), item_code)
		self.assertEqual(stock_value, 0)
		to_delete_records.append(sr2.name)

		to_delete_records.reverse()
		for d in to_delete_records:
			stock_doc = frappe.get_doc("Stock Reconciliation", d)
			stock_doc.cancel()

	def test_stock_reco_for_serial_and_batch_item(self):
		item = create_item("_TestBatchSerialItemReco")
		item.has_batch_no = 1
		item.create_new_batch = 1
		item.has_serial_no = 1
		item.batch_number_series = "TBS-BATCH-.##"
		item.serial_no_series = "TBS-.####"
		item.save()

		warehouse = "_Test Warehouse for Stock Reco2 - _TC"

		sr = create_stock_reconciliation(item_code=item.item_code, warehouse=warehouse, qty=1, rate=100)

		batch_no = get_batch_from_bundle(sr.items[0].serial_and_batch_bundle)

		serial_nos = get_serial_nos_from_bundle(sr.items[0].serial_and_batch_bundle)
		self.assertEqual(len(serial_nos), 1)
		self.assertEqual(frappe.db.get_value("Serial No", serial_nos[0], "batch_no"), batch_no)

		sr.cancel()

		self.assertEqual(frappe.db.get_value("Serial No", serial_nos[0], "warehouse"), None)

	def test_stock_reco_for_serial_and_batch_item_with_future_dependent_entry(self):
		"""
		Behaviour: 1) Create Stock Reconciliation, which will be the origin document
		of a new batch having a serial no
		2) Create a Stock Entry that adds a serial no to the same batch following this
		Stock Reconciliation
		3) Cancel Stock Entry
		Expected Result: 3) Serial No only in the Stock Entry is Inactive and Batch qty decreases
		"""
		from erpnext.stock.doctype.batch.batch import get_batch_qty
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = create_item("_TestBatchSerialItemDependentReco")
		item.has_batch_no = 1
		item.create_new_batch = 1
		item.has_serial_no = 1
		item.batch_number_series = "TBSD-BATCH-.##"
		item.serial_no_series = "TBSD-.####"
		item.save()

		warehouse = "_Test Warehouse for Stock Reco2 - _TC"

		stock_reco = create_stock_reconciliation(
			item_code=item.item_code, warehouse=warehouse, qty=1, rate=100
		)
		batch_no = get_batch_from_bundle(stock_reco.items[0].serial_and_batch_bundle)
		reco_serial_no = get_serial_nos_from_bundle(stock_reco.items[0].serial_and_batch_bundle)[0]

		stock_entry = make_stock_entry(
			item_code=item.item_code, target=warehouse, qty=1, basic_rate=100, batch_no=batch_no
		)
		serial_no_2 = get_serial_nos_from_bundle(stock_entry.items[0].serial_and_batch_bundle)[0]

		# Check Batch qty after 2 transactions
		batch_qty = get_batch_qty(batch_no, warehouse, item.item_code)
		self.assertEqual(batch_qty, 2)

		# Cancel latest stock document
		stock_entry.cancel()

		# Check Batch qty after cancellation
		batch_qty = get_batch_qty(batch_no, warehouse, item.item_code)
		self.assertEqual(batch_qty, 1)

		# Check if Serial No from Stock Reconcilation is intact
		self.assertEqual(frappe.db.get_value("Serial No", reco_serial_no, "batch_no"), batch_no)
		self.assertTrue(frappe.db.get_value("Serial No", reco_serial_no, "warehouse"))

		# Check if Serial No from Stock Entry is Unlinked and Inactive
		self.assertFalse(frappe.db.get_value("Serial No", serial_no_2, "warehouse"))

		stock_reco.cancel()

	def test_customer_provided_items(self):
		item_code = "Stock-Reco-customer-Item-100"
		create_item(item_code, is_customer_provided_item=1, customer="_Test Customer", is_purchase_item=0)

		sr = create_stock_reconciliation(item_code=item_code, qty=10, rate=420)

		self.assertEqual(sr.get("items")[0].allow_zero_valuation_rate, 1)
		self.assertEqual(sr.get("items")[0].valuation_rate, 0)
		self.assertEqual(sr.get("items")[0].amount, 0)

	def test_backdated_stock_reco_qty_reposting(self):
		"""
		Test if a backdated stock reco recalculates future qty until next reco.
		-------------------------------------------
		Var		| Doc	|	Qty	| Balance
		-------------------------------------------
		PR5     | PR    |   10  |  10   (posting date: today-4) [backdated]
		SR5		| Reco	|	0	|	8	(posting date: today-4) [backdated]
		PR1		| PR	|	10	|	18	(posting date: today-3)
		PR2		| PR	|	1	|	19	(posting date: today-2)
		SR4		| Reco	|	0	|	6	(posting date: today-1) [backdated]
		PR3		| PR	|	1	|	7	(posting date: today) # can't post future PR
		"""
		item_code = self.make_item().name
		warehouse = "_Test Warehouse - _TC"

		frappe.flags.dont_execute_stock_reposts = True

		def assertBalance(doc, qty_after_transaction):
			sle_balance = frappe.db.get_value(
				"Stock Ledger Entry", {"voucher_no": doc.name, "is_cancelled": 0}, "qty_after_transaction"
			)
			self.assertEqual(sle_balance, qty_after_transaction)

		pr1 = make_purchase_receipt(
			item_code=item_code, warehouse=warehouse, qty=10, rate=100, posting_date=add_days(nowdate(), -3)
		)
		pr2 = make_purchase_receipt(
			item_code=item_code, warehouse=warehouse, qty=1, rate=100, posting_date=add_days(nowdate(), -2)
		)
		pr3 = make_purchase_receipt(
			item_code=item_code, warehouse=warehouse, qty=1, rate=100, posting_date=nowdate()
		)
		assertBalance(pr1, 10)
		assertBalance(pr3, 12)

		# post backdated stock reco in between
		sr4 = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=6, rate=100, posting_date=add_days(nowdate(), -1)
		)
		assertBalance(pr3, 7)

		# post backdated stock reco at the start
		sr5 = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=8, rate=100, posting_date=add_days(nowdate(), -4)
		)
		assertBalance(pr1, 18)
		assertBalance(pr2, 19)
		assertBalance(sr4, 6)  # check if future stock reco is unaffected

		# Make a backdated receipt and check only entries till first SR are affected
		pr5 = make_purchase_receipt(
			item_code=item_code, warehouse=warehouse, qty=10, rate=100, posting_date=add_days(nowdate(), -5)
		)
		assertBalance(pr5, 10)
		# check if future stock reco is unaffected
		assertBalance(sr4, 6)
		assertBalance(sr5, 8)

		# cancel backdated stock reco and check future impact
		sr5.cancel()
		assertBalance(pr1, 10)
		assertBalance(pr2, 11)
		assertBalance(sr4, 6)  # check if future stock reco is unaffected

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_backdated_stock_reco_future_negative_stock(self):
		"""
		Test if a backdated stock reco causes future negative stock and is blocked.
		-------------------------------------------
		Var		| Doc	|	Qty	| Balance
		-------------------------------------------
		PR1		| PR	|	10	|	10		(posting date: today-2)
		SR3		| Reco	|	0	|	1		(posting date: today-1) [backdated & blocked]
		DN2		| DN	|	-2	|	8(-1)	(posting date: today)
		"""
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.stock_ledger import NegativeStockError

		item_code = self.make_item().name
		warehouse = "_Test Warehouse - _TC"

		pr1 = make_purchase_receipt(
			item_code=item_code, warehouse=warehouse, qty=10, rate=100, posting_date=add_days(nowdate(), -2)
		)
		dn2 = create_delivery_note(
			item_code=item_code, warehouse=warehouse, qty=2, rate=120, posting_date=nowdate()
		)

		pr1_balance = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": pr1.name, "is_cancelled": 0}, "qty_after_transaction"
		)
		dn2_balance = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": dn2.name, "is_cancelled": 0}, "qty_after_transaction"
		)
		self.assertEqual(pr1_balance, 10)
		self.assertEqual(dn2_balance, 8)

		# check if stock reco is blocked
		sr3 = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=1,
			rate=100,
			posting_date=add_days(nowdate(), -1),
			do_not_submit=True,
		)
		self.assertRaises(NegativeStockError, sr3.submit)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_backdated_stock_reco_cancellation_future_negative_stock(self):
		"""
		Test if a backdated stock reco cancellation that causes future negative stock is blocked.
		-------------------------------------------
		Var | Doc  | Qty | Balance
		-------------------------------------------
		SR  | Reco | 100 | 100     (posting date: today-1) (shouldn't be cancelled after DN)
		DN  | DN   | 100 |   0     (posting date: today)
		"""
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.stock_ledger import NegativeStockError

		item_code = self.make_item().name
		warehouse = "_Test Warehouse - _TC"

		sr = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=100,
			rate=100,
			posting_date=add_days(nowdate(), -1),
		)

		dn = create_delivery_note(
			item_code=item_code, warehouse=warehouse, qty=100, rate=120, posting_date=nowdate()
		)

		dn_balance = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": dn.name, "is_cancelled": 0}, "qty_after_transaction"
		)
		self.assertEqual(dn_balance, 0)

		# check if cancellation of stock reco is blocked
		self.assertRaises(NegativeStockError, sr.cancel)

		repost_exists = bool(
			frappe.db.exists("Repost Item Valuation", {"voucher_no": sr.name, "status": "Queued"})
		)
		self.assertFalse(repost_exists, msg="Negative stock validation not working on reco cancellation")

	def test_intermediate_sr_bin_update(self):
		"""Bin should show correct qty even for backdated entries.

		-------------------------------------------
		| creation | Var | Doc  | Qty | balance qty
		-------------------------------------------
		|  1       | SR  | Reco | 10  | 10     (posting date: today+10)
		|  3       | SR2 | Reco | 11  | 11     (posting date: today+11)
		|  2       | DN  | DN   | 5   | 6 <-- assert in BIN  (posting date: today+12)
		"""
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		# repost will make this test useless, qty should update in realtime without reposts
		frappe.flags.dont_execute_stock_reposts = True

		item_code = self.make_item().name
		warehouse = "_Test Warehouse - _TC"

		create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=10, rate=100, posting_date=add_days(nowdate(), 10)
		)

		create_delivery_note(
			item_code=item_code, warehouse=warehouse, qty=5, rate=120, posting_date=add_days(nowdate(), 12)
		)
		old_bin_qty = frappe.db.get_value(
			"Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"
		)

		create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=11, rate=100, posting_date=add_days(nowdate(), 11)
		)
		new_bin_qty = frappe.db.get_value(
			"Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"
		)

		self.assertEqual(old_bin_qty + 1, new_bin_qty)

	def test_valid_batch(self):
		create_batch_item_with_batch("Testing Batch Item 1", "001")
		create_batch_item_with_batch("Testing Batch Item 2", "002")

		doc = frappe.get_doc(
			{
				"doctype": "Serial and Batch Bundle",
				"item_code": "Testing Batch Item 1",
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Stock Reconciliation",
				"entries": [
					{
						"batch_no": "002",
						"qty": 1,
						"incoming_rate": 100,
					}
				],
			}
		)

		self.assertRaises(frappe.ValidationError, doc.save)

	def test_serial_no_cancellation(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = create_item("Stock-Reco-Serial-Item-9", is_stock_item=1)
		if not item.has_serial_no:
			item.has_serial_no = 1
			item.serial_no_series = "PSRS9.####"
			item.save()

		item_code = item.name
		warehouse = "_Test Warehouse - _TC"

		se1 = make_stock_entry(item_code=item_code, target=warehouse, qty=10, basic_rate=700)
		serial_nos = get_serial_nos_from_bundle(se1.items[0].serial_and_batch_bundle)
		# reduce 1 item
		serial_nos.pop()
		new_serial_nos = serial_nos

		sr = create_stock_reconciliation(
			item_code=item.name, warehouse=warehouse, serial_no=new_serial_nos, qty=9
		)
		sr.cancel()

		active_sr_no = frappe.get_all(
			"Serial No", filters={"item_code": item_code, "warehouse": warehouse, "status": "Active"}
		)

		self.assertEqual(len(active_sr_no), 10)

	def test_cancel_blocked_when_removed_serial_no_is_received_again(self):
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			SerialNoExistsInFutureTransactionError,
		)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		warehouse = "_Test Warehouse - _TC"
		for later_warehouse in ("_Test Warehouse 1 - _TC", warehouse):
			with self.subTest(later_warehouse=later_warehouse):
				item, serial_nos = self.receive_serial_nos(warehouse, 3)
				sr = create_stock_reconciliation(
					item_code=item,
					warehouse=warehouse,
					qty=2,
					rate=150,
					serial_no=serial_nos[:2],
					posting_date=add_days(nowdate(), -5),
				)
				make_stock_entry(
					item_code=item,
					target=later_warehouse,
					qty=1,
					rate=100,
					serial_no=serial_nos[2:],
					posting_date=add_days(nowdate(), -3),
				)

				frappe.local.request_cache.clear()
				with self.assertRaises(SerialNoExistsInFutureTransactionError) as error:
					sr.cancel()

				self.assertIn("You cannot cancel this transaction", str(error.exception))

	def test_cancel_allowed_when_kept_serial_no_is_issued_later(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		warehouse = "_Test Warehouse - _TC"
		item, serial_nos = self.receive_serial_nos(warehouse, 3)
		sr = create_stock_reconciliation(
			item_code=item,
			warehouse=warehouse,
			qty=2,
			rate=150,
			serial_no=serial_nos[:2],
			posting_date=add_days(nowdate(), -5),
		)
		make_stock_entry(
			item_code=item,
			source=warehouse,
			qty=1,
			serial_no=serial_nos[:1],
			posting_date=add_days(nowdate(), -3),
		)

		frappe.local.request_cache.clear()
		sr.cancel()

		self.assertEqual(get_stock_balance(item, warehouse), 2)
		active_serial_nos = frappe.get_all(
			"Serial No", {"item_code": item, "warehouse": warehouse, "status": "Active"}, pluck="name"
		)
		self.assertEqual(sorted(active_serial_nos), sorted(serial_nos[1:]))

	def test_backdated_entry_before_later_serial_no_movement_is_blocked(self):
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			SerialNoExistsInFutureTransactionError,
		)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		warehouse = "_Test Warehouse - _TC"
		item, serial_nos = self.receive_serial_nos(warehouse, 1)
		make_stock_entry(
			item_code=item,
			source=warehouse,
			target="_Test Warehouse 1 - _TC",
			qty=1,
			serial_no=serial_nos,
			posting_date=add_days(nowdate(), -3),
		)

		with self.assertRaises(SerialNoExistsInFutureTransactionError) as error:
			make_stock_entry(
				item_code=item,
				source=warehouse,
				qty=1,
				serial_no=serial_nos,
				posting_date=add_days(nowdate(), -5),
			)

		self.assertIn("You cannot post this backdated transaction", str(error.exception))

	def test_backdated_entry_before_reconciliation_names_the_reconciliation(self):
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			SerialNoExistsInFutureTransactionError,
		)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		warehouse = "_Test Warehouse - _TC"
		item, serial_nos = self.receive_serial_nos(warehouse, 2)
		create_stock_reconciliation(
			item_code=item,
			warehouse=warehouse,
			qty=2,
			rate=150,
			serial_no=serial_nos,
			posting_date=add_days(nowdate(), -3),
		)

		with self.assertRaises(SerialNoExistsInFutureTransactionError) as error:
			make_stock_entry(
				item_code=item,
				source=warehouse,
				qty=1,
				serial_no=serial_nos[:1],
				posting_date=add_days(nowdate(), -5),
			)

		self.assertIn("Since the stock reconciliation exists for future dates", str(error.exception))

	def receive_serial_nos(self, warehouse, qty):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = make_item(
			properties={
				"has_serial_no": 1,
				"serial_no_series": f"{frappe.generate_hash(length=6)}-.###",
			}
		).name
		receipt = make_stock_entry(
			item_code=item,
			target=warehouse,
			qty=qty,
			rate=100,
			posting_date=add_days(nowdate(), -10),
		)

		return item, get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)

	def test_serial_no_creation_and_inactivation(self):
		item = create_item("_TestItemCreatedWithStockReco", is_stock_item=1)
		if not item.has_serial_no:
			item.has_serial_no = 1
			item.save()

		item_code = item.name
		warehouse = "_Test Warehouse - _TC"

		if not frappe.db.exists("Serial No", {"item_code": item_code, "serial_no": "SR-CREATED-SR-NO"}):
			frappe.get_doc(
				{
					"doctype": "Serial No",
					"item_code": item_code,
					"serial_no": "SR-CREATED-SR-NO",
					"company": "_Test Company",
				}
			).insert()

		sr = create_stock_reconciliation(
			item_code=item.name,
			warehouse=warehouse,
			serial_no=[
				frappe.db.get_value(
					"Serial No", {"item_code": item_code, "serial_no": "SR-CREATED-SR-NO"}, "name"
				)
			],
			qty=1,
			do_not_submit=True,
			rate=100,
		)
		sr.save()
		self.assertEqual(cstr(sr.items[0].current_serial_no), "")
		sr.submit()

		active_sr_no = frappe.get_all(
			"Serial No", filters={"item_code": item_code, "warehouse": warehouse, "status": "Active"}
		)
		self.assertEqual(len(active_sr_no), 1)

		sr.cancel()
		active_sr_no = frappe.get_all(
			"Serial No", filters={"item_code": item_code, "warehouse": warehouse, "status": "Active"}
		)
		self.assertEqual(len(active_sr_no), 0)

	def test_serial_no_batch_no_item(self):
		item = self.make_item(
			"Test Serial No Batch No Item",
			{
				"is_stock_item": 1,
				"has_serial_no": 1,
				"has_batch_no": 1,
				"serial_no_series": "SRS9.####",
				"batch_number_series": "BNS90.####",
				"create_new_batch": 1,
			},
		)

		warehouse = "_Test Warehouse - _TC"

		sr = create_stock_reconciliation(
			item_code=item.name,
			warehouse=warehouse,
			qty=1,
			rate=100,
		)

		sl_entry = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Stock Reconciliation", "voucher_no": sr.name},
			["actual_qty", "qty_after_transaction"],
			as_dict=1,
		)

		self.assertEqual(flt(sl_entry.actual_qty), 1.0)
		self.assertEqual(flt(sl_entry.qty_after_transaction), 1.0)

	@ERPNextTestSuite.change_settings("Stock Reposting Settings", {"item_based_reposting": 0})
	def test_backdated_stock_reco_entry(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self.make_item(
			"Test New Batch Item ABCV",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "BNS91.####",
				"create_new_batch": 1,
			},
		).name

		warehouse = "_Test Warehouse - _TC"

		# Added 100 Qty, Balace Qty 100
		se1 = make_stock_entry(
			item_code=item_code, posting_time="09:00:00", target=warehouse, qty=100, basic_rate=700
		)

		batch_no = get_batch_from_bundle(se1.items[0].serial_and_batch_bundle)

		# Removed 50 Qty, Balace Qty 50
		make_stock_entry(
			item_code=item_code,
			batch_no=batch_no,
			posting_time="10:00:00",
			source=warehouse,
			qty=50,
			basic_rate=700,
		)

		# Stock Reco for 100, Balace Qty 100
		stock_reco = create_stock_reconciliation(
			item_code=item_code,
			posting_time="11:00:00",
			warehouse=warehouse,
			batch_no=batch_no,
			qty=100,
			rate=100,
		)

		stock_reco.reload()
		stock_reco_sabb = stock_reco.items[0].serial_and_batch_bundle
		posting_datetime = frappe.db.get_value("Serial and Batch Bundle", stock_reco_sabb, "posting_datetime")
		self.assertEqual(
			posting_datetime, get_combine_datetime(stock_reco.posting_date, stock_reco.posting_time)
		)

		sle = frappe.get_all(
			"Stock Ledger Entry",
			filters={"is_cancelled": 0, "voucher_no": stock_reco.name, "actual_qty": ("<", 0)},
			fields=["actual_qty"],
		)

		self.assertEqual(flt(sle[0].actual_qty), flt(-50.0))

		# Removed 50 Qty, Balace Qty 50
		make_stock_entry(
			item_code=item_code,
			batch_no=batch_no,
			posting_time="12:00:00",
			source=warehouse,
			qty=52,
			basic_rate=700,
		)

		self.assertFalse(frappe.db.exists("Repost Item Valuation", {"voucher_no": stock_reco.name}))

		self.assertRaises(frappe.ValidationError, stock_reco.cancel)

	def test_update_stock_reconciliation_while_reposting(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self.make_item().name
		warehouse = "_Test Warehouse - _TC"

		# Stock Value => 100 * 100 = 10000
		make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=100,
			basic_rate=100,
			posting_time="10:00:00",
		)

		# Stock Value => 100 * 200 = 20000
		# Value Change => 20000 - 10000 = 10000
		sr1 = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=100,
			rate=200,
			posting_time="12:00:00",
		)
		self.assertEqual(sr1.difference_amount, 10000)

		# Stock Value => 50 * 50 = 2500
		# Value Change => 2500 - 10000 = -7500
		sr2 = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=50,
			rate=50,
			posting_time="11:00:00",
		)
		self.assertEqual(sr2.difference_amount, -7500)

		sr1.load_from_db()
		self.assertEqual(sr1.difference_amount, 17500)

		sr2.cancel()
		sr1.load_from_db()
		self.assertEqual(sr1.difference_amount, 10000)

	def assert_reco_difference_matches_gl(self, reco_name):
		"""The displayed Difference Amount (doc and per-row) must equal the reposted GL impact,
		i.e. the sum of the reconciliation's Stock Ledger Entry ``stock_value_difference``."""
		from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import (
			get_row_stock_value_difference,
		)

		reco = frappe.get_doc("Stock Reconciliation", reco_name)
		total_difference = 0.0

		for row in reco.items:
			row_difference = flt(
				get_row_stock_value_difference("Stock Reconciliation", reco_name, row.name),
				row.precision("amount_difference"),
			)

			self.assertEqual(flt(row.amount_difference), row_difference)
			total_difference += row_difference

		self.assertEqual(
			flt(reco.difference_amount, reco.precision("difference_amount")),
			flt(total_difference, reco.precision("difference_amount")),
		)

	def test_batch_in_a_batch_no_row_and_a_bundle_row_is_refused(self):
		item_code = self.make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "RTW-.#####"}
		).name
		batches = []
		for _receipt in range(2):
			receipt = make_purchase_receipt(item_code=item_code, warehouse="_Test Warehouse - _TC", qty=10)
			batches.append(get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle))

		def reconcile(bundle_batch):
			args = {"item_code": item_code, "rate": 100, "reconcile_all_serial_batch": 0, "do_not_save": 1}
			reconciliation = create_stock_reconciliation(
				qty=8, batch_no=batches[0], use_serial_batch_fields=1, **args
			)
			bundle_row = create_stock_reconciliation(qty=12, batch_no=bundle_batch, **args).items[0]
			reconciliation.append("items", bundle_row.as_dict(no_default_fields=True))
			return reconciliation.insert()

		self.assertRaisesRegex(
			frappe.ValidationError, "is already entered in another row", reconcile, batches[0]
		)
		self.assertEqual(len(reconcile(batches[1]).items), 2)

	def test_recreate_stock_ledgers(self):
		reco = create_stock_reconciliation(
			item_code=self.make_item().name, warehouse="_Test Warehouse - _TC", qty=10, rate=100
		)

		frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Transaction",
				"voucher_type": reco.doctype,
				"voucher_no": reco.name,
				"posting_date": reco.posting_date,
				"posting_time": reco.posting_time,
				"company": reco.company,
				"recreate_stock_ledgers": 1,
			}
		).submit()

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": reco.doctype, "voucher_no": reco.name, "is_cancelled": 0},
			fields=["qty_after_transaction", "valuation_rate"],
		)
		self.assertEqual(sles, [{"qty_after_transaction": 10, "valuation_rate": 100}])

	def test_difference_amount_synced_with_gl_after_repost_non_serialized(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self.make_item().name
		warehouse = "_Test Warehouse - _TC"

		# Opening stock => 100 * 100 = 10000
		make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=100,
			basic_rate=100,
			posting_date=add_days(nowdate(), -5),
			posting_time="10:00:00",
		)

		# Reconcile to 100 @ 200 => difference 20000 - 10000 = 10000
		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=100,
			rate=200,
			posting_date=add_days(nowdate(), -2),
		)
		self.assertEqual(reco.difference_amount, 10000)
		self.assert_reco_difference_matches_gl(reco.name)

		# Backdated reconciliation lowers the pre-reco stock value to 50 * 50 = 2500
		create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=50,
			rate=50,
			posting_date=add_days(nowdate(), -3),
		)

		reco.load_from_db()
		# Current is now 2500 => difference 20000 - 2500 = 17500
		self.assertEqual(reco.difference_amount, 17500)
		self.assert_reco_difference_matches_gl(reco.name)

	def test_repost_refreshes_only_the_reposted_row(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry
		from erpnext.stock.doctype.stock_reconciliation import stock_reconciliation

		warehouse = "_Test Warehouse - _TC"
		reposted_item, other_item = self.make_item().name, self.make_item().name
		for item_code in (reposted_item, other_item):
			make_stock_entry(
				item_code=item_code,
				target=warehouse,
				qty=100,
				basic_rate=100,
				posting_date=add_days(nowdate(), -5),
			)

		reco = create_stock_reconciliation(
			item_code=reposted_item,
			warehouse=warehouse,
			qty=100,
			rate=200,
			posting_date=add_days(nowdate(), -2),
			do_not_save=True,
		)
		reco.append(
			"items", {"item_code": other_item, "warehouse": warehouse, "qty": 100, "valuation_rate": 300}
		)
		reco.submit()
		reposted_row = next(row.name for row in reco.items if row.item_code == reposted_item)

		with patch.object(
			stock_reconciliation,
			"get_row_stock_value_difference",
			wraps=stock_reconciliation.get_row_stock_value_difference,
		) as get_row_difference:
			make_stock_entry(
				item_code=reposted_item,
				target=warehouse,
				qty=50,
				basic_rate=40,
				posting_date=add_days(nowdate(), -3),
			)

		self.assertEqual({call.args[2] for call in get_row_difference.call_args_list}, {reposted_row})
		reco.load_from_db()
		self.assertEqual(reco.difference_amount, (20000 - 12000) + (30000 - 10000))
		self.assert_reco_difference_matches_gl(reco.name)

	def test_row_qty_is_rounded_to_its_precision(self):
		item_code = self.make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-RECO-ROUND-.###",
			},
		).name
		warehouse = "_Test Warehouse - _TC"
		pr = make_purchase_receipt(item_code=item_code, warehouse=warehouse, qty=2, rate=100)
		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)

		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=3.004,
			rate=100,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)

		inward_qty = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": reco.name, "actual_qty": (">", 0)}, "actual_qty"
		)
		self.assertEqual(reco.items[0].qty, 3)
		self.assertEqual(inward_qty, 3)

	def test_negative_row_qty_is_rejected_before_rounding(self):
		reco = create_stock_reconciliation(qty=-0.004, rate=100, do_not_save=True)
		self.assertRaisesRegex(frappe.ValidationError, "Negative Quantity is not allowed", reco.insert)

	def test_difference_amount_synced_with_gl_after_repost_batched(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)

		item_code = self.make_item(
			"Test Batch Item Reco Difference Sync",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-BATCH-DIFFSYNC-.###",
			},
		).name
		warehouse = "_Test Warehouse - _TC"

		# Receive 10 @ 100 (batch value 1000)
		pr = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=10,
			rate=100,
			posting_date=add_days(nowdate(), -5),
		)
		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)

		# Reconcile the batch to 10 @ 500 => difference 5000 - 1000 = 4000
		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=10,
			rate=500,
			batch_no=batch_no,
			use_serial_batch_fields=1,
			posting_date=add_days(nowdate(), -2),
		)
		difference_on_submit = reco.difference_amount
		self.assert_reco_difference_matches_gl(reco.name)

		# Landed cost retroactively raises the receipt (and batch) valuation, reposting the reco
		make_landed_cost_voucher(
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=1000,
			company="_Test Company",
		)

		reco.load_from_db()
		self.assertNotEqual(reco.difference_amount, difference_on_submit)
		self.assert_reco_difference_matches_gl(reco.name)

	def test_difference_amount_synced_with_gl_after_repost_serialized(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)

		item_code = self.make_item(
			"Test Serial Item Reco Difference Sync",
			{
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TSIRDS.####",
			},
		).name
		warehouse = "_Test Warehouse - _TC"

		# Receive 5 serial nos @ 100 (value 500)
		pr = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=5,
			rate=100,
			posting_date=add_days(nowdate(), -5),
		)
		serial_nos = get_serial_numbers_from_bundle(pr.items[0].serial_and_batch_bundle)

		# Reconcile the serial nos to 5 @ 500 => difference 2500 - 500 = 2000
		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=5,
			rate=500,
			serial_no="\n".join(serial_nos),
			use_serial_batch_fields=1,
			posting_date=add_days(nowdate(), -2),
		)
		difference_on_submit = reco.difference_amount
		self.assert_reco_difference_matches_gl(reco.name)

		# Landed cost retroactively raises the receipt (and serial) valuation, reposting the reco
		make_landed_cost_voucher(
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=1000,
			company="_Test Company",
		)

		reco.load_from_db()
		self.assertNotEqual(reco.difference_amount, difference_on_submit)
		self.assert_reco_difference_matches_gl(reco.name)

	def test_make_stock_zero_for_serial_batch_item(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		serial_item = self.make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "DJJ.####"}
		).name
		batch_item = self.make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "BDJJ.####",
				"create_new_batch": 1,
			}
		).name

		serial_batch_item = self.make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "ADJJ.####",
				"create_new_batch": 1,
				"has_serial_no": 1,
				"serial_no_series": "SN-ADJJ.####",
			}
		).name

		warehouse = "_Test Warehouse - _TC"

		for item_code in [serial_item, batch_item, serial_batch_item]:
			make_stock_entry(
				item_code=item_code,
				target=warehouse,
				qty=10,
				basic_rate=100,
			)

			_reco = create_stock_reconciliation(
				item_code=item_code,
				warehouse=warehouse,
				qty=0.0,
			)

			serial_batch_bundle = frappe.get_all(
				"Stock Ledger Entry",
				{"item_code": item_code, "warehouse": warehouse, "is_cancelled": 0, "voucher_no": _reco.name},
				"serial_and_batch_bundle",
			)

			self.assertEqual(len(serial_batch_bundle), 1)

			_reco.cancel()

			serial_batch_bundle = frappe.get_all(
				"Stock Ledger Entry",
				{"item_code": item_code, "warehouse": warehouse, "is_cancelled": 0, "voucher_no": _reco.name},
				"serial_and_batch_bundle",
			)

			self.assertEqual(len(serial_batch_bundle), 0)

	def test_backdated_purchase_receipt_with_stock_reco(self):
		item_code = self.make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TEST-SERIAL-.###",
			}
		).name

		warehouse = "_Test Warehouse - _TC"

		# Step - 1: Create a Backdated Purchase Receipt

		pr1 = make_purchase_receipt(
			item_code=item_code, warehouse=warehouse, qty=10, rate=100, posting_date=add_days(nowdate(), -3)
		)
		pr1.reload()

		serial_nos = sorted(get_serial_nos_from_bundle(pr1.items[0].serial_and_batch_bundle))[:5]

		# Step - 2: Create a Stock Reconciliation
		sr1 = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=5,
			serial_no=serial_nos,
		)

		data = frappe.get_all(
			"Stock Ledger Entry",
			fields=["serial_no", "actual_qty", "stock_value_difference"],
			filters={"voucher_no": sr1.name, "is_cancelled": 0},
			order_by="creation",
		)

		for d in data:
			if d.actual_qty < 0:
				self.assertEqual(d.actual_qty, -10.0)
				self.assertAlmostEqual(d.stock_value_difference, -1000.0)
			else:
				self.assertEqual(d.actual_qty, 5.0)
				self.assertAlmostEqual(d.stock_value_difference, 500.0)

		# Step - 3: Create a Purchase Receipt before the first Purchase Receipt
		pr = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=10,
			rate=200,
			posting_date=add_days(nowdate(), -5),
			do_not_submit=True,
		)

		self.assertRaises(frappe.ValidationError, pr.submit)

	def test_balance_qty_for_batch_with_backdated_stock_reco_and_future_entries(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = self.make_item(
			"Test Batch Item Original Test",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-BATCH-SRWFEE-.###",
			},
		)

		warehouse = "_Test Warehouse - _TC"
		se1 = make_stock_entry(
			item_code=item.name,
			target=warehouse,
			qty=50,
			basic_rate=100,
			posting_date=add_days(nowdate(), -2),
		)
		batch1 = get_batch_from_bundle(se1.items[0].serial_and_batch_bundle)

		se2 = make_stock_entry(
			item_code=item.name,
			target=warehouse,
			qty=50,
			basic_rate=100,
			posting_date=add_days(nowdate(), -2),
		)
		batch2 = get_batch_from_bundle(se2.items[0].serial_and_batch_bundle)

		se3 = make_stock_entry(
			item_code=item.name,
			target=warehouse,
			qty=100,
			basic_rate=100,
			posting_date=add_days(nowdate(), -2),
		)
		batch3 = get_batch_from_bundle(se3.items[0].serial_and_batch_bundle)

		se3 = make_stock_entry(
			item_code=item.name,
			target=warehouse,
			qty=100,
			basic_rate=100,
			posting_date=nowdate(),
		)

		sle = frappe.get_all(
			"Stock Ledger Entry",
			filters={
				"item_code": item.name,
				"warehouse": warehouse,
				"is_cancelled": 0,
				"voucher_no": se3.name,
			},
			fields=["qty_after_transaction"],
			order_by="posting_time desc, creation desc",
		)

		self.assertEqual(flt(sle[0].qty_after_transaction), flt(300.0))

		sr = create_stock_reconciliation(
			item_code=item.name,
			warehouse=warehouse,
			qty=0,
			batch_no=batch1,
			posting_date=add_days(nowdate(), -1),
			use_serial_batch_fields=1,
			do_not_save=1,
		)

		for batch in [batch2, batch3]:
			sr.append(
				"items",
				{
					"item_code": item.name,
					"warehouse": warehouse,
					"qty": 0,
					"batch_no": batch,
					"use_serial_batch_fields": 1,
				},
			)

		sr.save()
		sr.submit()

		sle = frappe.get_all(
			"Stock Ledger Entry",
			filters={
				"item_code": item.name,
				"warehouse": warehouse,
				"is_cancelled": 0,
				"voucher_no": se3.name,
			},
			fields=["qty_after_transaction"],
			order_by="posting_time desc, creation desc",
		)

		self.assertEqual(flt(sle[0].qty_after_transaction), flt(100.0))

	def test_stock_reco_and_backdated_purchase_receipt(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = self.make_item(
			"Test Batch Item Original STOCK RECO Test",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-BATCH-SRCOSRWFEE-.###",
			},
		)

		warehouse = "_Test Warehouse - _TC"

		sr = create_stock_reconciliation(
			item_code=item.name,
			warehouse=warehouse,
			qty=100,
			rate=100,
		)

		sr.reload()
		self.assertTrue(sr.items[0].serial_and_batch_bundle)
		self.assertFalse(sr.items[0].current_serial_and_batch_bundle)
		batch = get_batch_from_bundle(sr.items[0].serial_and_batch_bundle)

		se1 = make_stock_entry(
			item_code=item.name,
			target=warehouse,
			qty=50,
			basic_rate=100,
			posting_date=add_days(nowdate(), -2),
		)

		batch1 = get_batch_from_bundle(se1.items[0].serial_and_batch_bundle)
		self.assertNotEqual(batch1, batch)

		sr.reload()
		self.assertTrue(sr.items[0].serial_and_batch_bundle)
		self.assertFalse(sr.items[0].current_serial_and_batch_bundle)

	def make_item_with_reserved_stock(self, properties):
		"""Receive 3 units of a new item and reserve 1 for a Sales Order."""
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = self.make_item(properties={"is_stock_item": 1, **properties}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=3, basic_rate=100)
		sales_order = make_sales_order(
			item_code=item, warehouse="_Test Warehouse - _TC", qty=1, do_not_submit=True
		)
		sales_order.reserve_stock = 1
		sales_order.items[0].reserve_stock = 1
		sales_order.submit()
		return item, sales_order

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reconcile_all_serial_batch_counts_reserved_stock(self):
		warehouse = "_Test Warehouse - _TC"
		for properties in (
			{"has_serial_no": 1, "serial_no_series": "TRRS-.#####"},
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TRRB-.#####"},
		):
			with self.subTest(properties=properties):
				item, sales_order = self.make_item_with_reserved_stock(properties)

				sr = create_stock_reconciliation(item_code=item, warehouse=warehouse, qty=3, rate=150)

				self.assertEqual(sr.items[0].current_qty, 3)
				self.assertEqual(
					frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty"), 3
				)
				self.assertEqual(
					frappe.db.get_value(
						"Stock Reservation Entry", {"voucher_no": sales_order.name}, "status"
					),
					"Reserved",
				)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "use_serial_batch_fields": 1}
	)
	def test_serial_batch_fields_reconciliation_counts_reserved_serial_nos(self):
		item, _sales_order = self.make_item_with_reserved_stock(
			{"has_serial_no": 1, "serial_no_series": "TRRF-.#####"}
		)

		sr = create_stock_reconciliation(
			item_code=item,
			warehouse="_Test Warehouse - _TC",
			qty=3,
			rate=150,
			use_serial_batch_fields=1,
			reconcile_all_serial_batch=0,
		)

		self.assertEqual(sr.docstatus, 1)
		self.assertEqual(len(get_serial_nos_from_bundle(sr.items[0].current_serial_and_batch_bundle)), 3)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "use_serial_batch_fields": 1}
	)
	def test_serial_batch_fields_reconciliation_of_a_batch_keeps_reserved_serial_nos(self):
		item, sales_order = self.make_item_with_reserved_stock(
			{
				"has_serial_no": 1,
				"serial_no_series": "TRRSB-.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRRSBB-.#####",
			}
		)

		sr = create_stock_reconciliation(
			item_code=item,
			warehouse="_Test Warehouse - _TC",
			qty=3,
			rate=150,
			batch_no=frappe.db.get_value("Batch", {"item": item}),
			use_serial_batch_fields=1,
			reconcile_all_serial_batch=0,
		)

		self.assertEqual(sr.docstatus, 1)
		self.assertEqual(
			frappe.db.get_value("Stock Reservation Entry", {"voucher_no": sales_order.name}, "status"),
			"Reserved",
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reconciliation_cannot_move_stock_out_of_a_reserved_batch(self):
		item, _sales_order = self.make_item_with_reserved_stock(
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TRRM-.#####"}
		)
		new_batch = frappe.get_doc({"doctype": "Batch", "item": item, "batch_id": "TRRM-NEW"}).insert().name

		self.assertRaises(
			frappe.ValidationError,
			create_stock_reconciliation,
			item_code=item,
			warehouse="_Test Warehouse - _TC",
			qty=3,
			rate=100,
			batch_no=new_batch,
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_batch_wise_reconciliation_counts_reserved_batch_qty(self):
		item, _sales_order = self.make_item_with_reserved_stock(
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TRRW-.#####"}
		)
		batch_no = frappe.db.get_value("Batch", {"item": item}, "name")

		sr = create_stock_reconciliation(
			item_code=item,
			warehouse="_Test Warehouse - _TC",
			qty=3,
			rate=150,
			batch_no=batch_no,
			reconcile_all_serial_batch=0,
		)

		self.assertEqual(sr.docstatus, 1)
		self.assertEqual(sr.items[0].current_qty, 3)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_reconcile_all_serial_nos_of_an_item_allowing_negative_stock_with_reserved_stock(self):
		item, _sales_order = self.make_item_with_reserved_stock(
			{"has_serial_no": 1, "serial_no_series": "TRRN-.#####", "allow_negative_stock": 1}
		)

		sr = create_stock_reconciliation(item_code=item, warehouse="_Test Warehouse - _TC", qty=3, rate=150)

		self.assertEqual(sr.docstatus, 1)

	def test_not_reconcile_all_batch(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = self.make_item(
			"Test Batch Item Not Reconcile All Serial Batch",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-BATCH-NRALL-SRCOSRWFEE-.###",
			},
		)

		warehouse = "_Test Warehouse - _TC"

		batches = []
		for qty in [10, 20, 30]:
			se = make_stock_entry(
				item_code=item.name,
				target=warehouse,
				qty=qty,
				basic_rate=100 + qty,
				posting_date=nowdate(),
			)

			batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
			batches.append(frappe._dict({"batch_no": batch_no, "qty": qty}))

		sr = create_stock_reconciliation(
			item_code=item.name,
			warehouse=warehouse,
			qty=100,
			rate=1000,
			reconcile_all_serial_batch=0,
			batch_no=batches[0].batch_no,
		)

		sr.reload()
		self.assertEqual(sr.difference_amount, 98900.0)

		self.assertTrue(sr.items[0].current_valuation_rate)
		current_sabb = sr.items[0].current_serial_and_batch_bundle
		doc = frappe.get_doc("Serial and Batch Bundle", current_sabb)
		for row in doc.entries:
			self.assertEqual(row.batch_no, batches[0].batch_no)
			self.assertEqual(row.qty, batches[0].qty * -1)

		batch_qty = get_batch_qty(batches[0].batch_no, warehouse, item.name)
		self.assertEqual(batch_qty, 100)

		for row in frappe.get_all("Repost Item Valuation", filters={"voucher_no": sr.name}):
			rdoc = frappe.get_doc("Repost Item Valuation", row.name)
			rdoc.cancel()
			rdoc.delete()

		sr.cancel()

		for row in frappe.get_all(
			"Serial and Batch Bundle", fields=["docstatus"], filters={"voucher_no": sr.name}
		):
			self.assertEqual(row.docstatus, 2)

	def test_not_reconcile_all_serial_nos(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = self.make_item(
			"Test Serial NO Item Not Reconcile All Serial Batch",
			{
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SNN-TEST-BATCH-NRALL-S-.###",
			},
		)

		warehouse = "_Test Warehouse - _TC"

		serial_nos = []
		for qty in [5, 5, 5]:
			se = make_stock_entry(
				item_code=item.name,
				target=warehouse,
				qty=qty,
				basic_rate=100 + qty,
				posting_date=nowdate(),
			)

			serial_nos.extend(get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle))

		sr = create_stock_reconciliation(
			item_code=item.name,
			warehouse=warehouse,
			qty=5,
			rate=1000,
			reconcile_all_serial_batch=0,
			serial_no=serial_nos[0:5],
		)

		sr.reload()
		current_sabb = sr.items[0].current_serial_and_batch_bundle
		doc = frappe.get_doc("Serial and Batch Bundle", current_sabb)
		for row in doc.entries:
			self.assertEqual(row.serial_no, serial_nos[row.idx - 1])

		sabb = sr.items[0].serial_and_batch_bundle
		doc = frappe.get_doc("Serial and Batch Bundle", sabb)
		for row in doc.entries:
			self.assertEqual(row.qty, 1)
			self.assertAlmostEqual(row.incoming_rate, 1000.00)
			self.assertEqual(row.serial_no, serial_nos[row.idx - 1])

	def test_opening_stock_reco_for_serial_nos_without_stock(self):
		item = self.make_item(
			"Test Serial No Item Opening Stock Not Reconcile All",
			{
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SNN-TEST-OPENING-NRALL-S-.###",
			},
		)

		warehouse = "_Test Warehouse - _TC"
		serial_nos = [f"SNN-TEST-OPENING-NRALL-{idx}" for idx in range(1, 6)]
		serial_ids = SerialBatchIdentity("Serial No").resolve(
			item.name, serial_nos, create=True, defaults={"company": "_Test Company"}
		)

		with self.change_settings("Stock Settings", {"allow_negative_stock": 0}):
			sr = create_stock_reconciliation(
				item_code=item.name,
				warehouse=warehouse,
				qty=5,
				rate=100,
				purpose="Opening Stock",
				expense_account="Temporary Opening - _TC",
				reconcile_all_serial_batch=0,
				serial_no=serial_ids,
			)

		self.assertEqual(sr.docstatus, 1)
		self.assertEqual(sr.items[0].current_qty, 0)
		self.assertFalse(sr.items[0].current_serial_and_batch_bundle)
		self.assertEqual(get_stock_balance(item.name, warehouse), 5)

	def test_stock_reco_with_legacy_batch(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		batch_item_code = self.make_item(
			"Test Batch Item Legacy Batch 1",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BH1-NRALL-S-.###",
			},
		).name

		warehouse = "_Test Warehouse - _TC"

		with patch.dict(
			frappe.flags, {"ignore_serial_batch_bundle_validation": True, "use_serial_and_batch_fields": True}
		):
			batch_id = "BH1-NRALL-S-0001"
			if not frappe.db.exists("Batch", batch_id):
				batch_doc = frappe.get_doc(
					{
						"doctype": "Batch",
						"batch_id": batch_id,
						"item": batch_item_code,
						"use_batchwise_valuation": 0,
					}
				).insert(ignore_permissions=True, set_name=batch_id)

				self.assertTrue(batch_doc.use_batchwise_valuation)

			stock_queue = []
			qty_after_transaction = 0
			balance_value = 0
			i = 0
			for qty, valuation in {10: 100, 20: 200}.items():
				i += 1
				stock_queue.append([qty, valuation])
				qty_after_transaction += qty
				balance_value += qty_after_transaction * valuation

				doc = frappe.get_doc(
					{
						"doctype": "Stock Ledger Entry",
						"posting_date": add_days(nowdate(), -2 * i),
						"posting_time": nowtime(),
						"batch_no": batch_id,
						"incoming_rate": valuation,
						"qty_after_transaction": qty_after_transaction,
						"stock_value_difference": valuation * qty,
						"balance_value": balance_value,
						"valuation_rate": balance_value / qty_after_transaction,
						"actual_qty": qty,
						"item_code": batch_item_code,
						"warehouse": "_Test Warehouse - _TC",
						"stock_queue": json.dumps(stock_queue),
					}
				)

				doc.set_posting_datetime()
				doc.flags.ignore_permissions = True
				doc.flags.ignore_mandatory = True
				doc.flags.ignore_links = True
				doc.flags.ignore_validate = True
				doc.submit()
				doc.reload()

		batch_doc = frappe.get_doc("Batch", batch_id)

		qty = get_batch_qty(batch_id, warehouse, batch_item_code)
		self.assertEqual(qty, 30)

		sr = create_stock_reconciliation(
			item_code=batch_item_code,
			posting_date=add_days(nowdate(), -3),
			posting_time=nowtime(),
			warehouse=warehouse,
			qty=100,
			rate=1000,
			reconcile_all_serial_batch=0,
			batch_no=batch_id,
			use_serial_batch_fields=1,
		)

		self.assertEqual(sr.items[0].current_qty, 20)
		self.assertEqual(sr.items[0].qty, 100)

		qty = get_batch_qty(batch_id, warehouse, batch_item_code)
		self.assertEqual(qty, 110)

	def test_skip_reposting_for_entries_after_stock_reco(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = create_item("Test Item For Skip Reposting After Stock Reco", is_stock_item=1).name

		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(
			posting_date="2024-11-01",
			posting_time="11:00",
			item_code=item_code,
			target=warehouse,
			qty=10,
			basic_rate=100,
		)

		create_stock_reconciliation(
			posting_date="2024-11-02",
			posting_time="11:00",
			item_code=item_code,
			warehouse=warehouse,
			qty=20,
			rate=100,
		)

		se = make_stock_entry(
			posting_date="2024-11-03",
			posting_time="11:00",
			item_code=item_code,
			source=warehouse,
			qty=15,
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": se.name, "is_cancelled": 0}, "stock_value_difference"
		)

		self.assertEqual(stock_value_difference, 1500.00 * -1)

		make_stock_entry(
			posting_date="2024-10-29",
			posting_time="11:00",
			item_code=item_code,
			target=warehouse,
			qty=10,
			basic_rate=100,
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": se.name, "is_cancelled": 0}, "stock_value_difference"
		)

		self.assertEqual(stock_value_difference, 1500.00 * -1)

	def test_stock_reco_for_negative_batch(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self.make_item(
			"Test Item For Negative Batch",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-BATCH-NB-.###",
			},
		).name

		warehouse = "_Test Warehouse - _TC"

		se = make_stock_entry(
			posting_date="2024-11-01",
			posting_time="11:00",
			item_code=item_code,
			target=warehouse,
			qty=10,
			basic_rate=100,
		)

		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		se = make_stock_entry(
			posting_date="2024-11-01",
			posting_time="11:00",
			item_code=item_code,
			source=warehouse,
			qty=10,
			basic_rate=100,
			use_serial_batch_fields=1,
			batch_no=batch_no,
		)

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": se.name, "is_cancelled": 0},
		)

		# intentionally setting negative qty
		doc = frappe.get_doc("Stock Ledger Entry", sles[0].name)
		doc.db_set(
			{
				"actual_qty": -20,
				"qty_after_transaction": -10,
			}
		)

		sabb_doc = frappe.get_doc("Serial and Batch Bundle", doc.serial_and_batch_bundle)
		for row in sabb_doc.entries:
			row.db_set("qty", -20)

		batch_qty = get_batch_qty(batch_no, warehouse, item_code, consider_negative_batches=True)
		self.assertEqual(batch_qty, -10)

		sr = create_stock_reconciliation(
			posting_date="2024-11-02",
			posting_time="11:00",
			item_code=item_code,
			warehouse=warehouse,
			use_serial_batch_fields=1,
			batch_no=batch_no,
			qty=0,
			rate=100,
			do_not_submit=True,
		)

		self.assertEqual(sr.items[0].current_qty, -10)
		sr.submit()
		sr.reload()

		self.assertTrue(sr.items[0].current_serial_and_batch_bundle)
		self.assertFalse(sr.items[0].serial_and_batch_bundle)

	def test_stock_reco_batch_item_current_valuation(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		# Add new serial nos
		item_code = "Stock-Reco-batch-Item-1234"
		warehouse = "_Test Warehouse - _TC"
		self.make_item(
			item_code,
			frappe._dict(
				{
					"is_stock_item": 1,
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": "JJ-SRI1234-.#####",
				}
			),
		)

		se = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=1,
			basic_rate=100,
		)

		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		sr = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=0, rate=100, do_not_save=1
		)

		sr.items[0].batch_no = batch_no
		sr.items[0].use_serial_batch_fields = 1
		sr.save()
		self.assertEqual(sr.items[0].current_valuation_rate, 100)
		self.assertEqual(sr.difference_amount, 100 * -1)
		self.assertEqual(sr.items[0].qty, 0)

	def test_difference_amount_for_zero_valuation_rate(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self.make_item("Test Item Stock Reco Zero Valuation Rate").name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(item_code=item_code, target=warehouse, qty=5, basic_rate=100)

		sr = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=5, rate=0, do_not_save=1
		)
		sr.items[0].allow_zero_valuation_rate = 1
		sr.save()

		# qty is unchanged, the stock is revalued from 5 x 100 to 5 x 0
		self.assertEqual(sr.items[0].current_valuation_rate, 100)
		self.assertEqual(sr.items[0].valuation_rate, 0)
		self.assertEqual(sr.difference_amount, -500)

		sr.submit()
		sr.reload()

		self.assertEqual(sr.difference_amount, -500)
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": sr.name, "is_cancelled": 0},
				"stock_value_difference",
			),
			-500,
		)

	def test_no_change_row_removed_when_valuation_rate_is_blank(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self.make_item("Test Item Stock Reco Blank Valuation Rate").name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(item_code=item_code, target=warehouse, qty=5, basic_rate=100)

		sr = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=5, rate=None, do_not_save=1
		)

		# a blank rate means "keep the current rate", so nothing changed on this row
		self.assertRaises(EmptyStockReconciliationItemsError, sr.save)

	def test_set_existing_stock_valuation_to_zero(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self.make_item("Test Item Stock Reco Set Valuation Zero").name
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(item_code=item_code, target=warehouse, qty=10, basic_rate=50)

		sr = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=10, rate=0, do_not_save=1
		)
		sr.items[0].allow_zero_valuation_rate = 1

		# only the rate changes, the row must not be dropped as "no change"
		sr.save()
		self.assertEqual(len(sr.items), 1)

		sr.submit()

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": sr.name, "is_cancelled": 0},
			["qty_after_transaction", "valuation_rate", "stock_value"],
			as_dict=True,
		)

		self.assertEqual(sle.qty_after_transaction, 10)
		self.assertEqual(sle.valuation_rate, 0)
		self.assertEqual(sle.stock_value, 0)

		self.assertEqual(get_stock_balance(item_code, warehouse, with_valuation_rate=True), (10, 0.0))

	def test_stock_reco_recalculate_qty_for_backdated_entry(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self.make_item(
			"Test Batch Item Stock Reco Recalculate Qty",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-BATCH-RRQ-.###",
			},
		).name

		warehouse = "_Test Warehouse - _TC"

		sr = create_stock_reconciliation(
			item_code=item_code,
			posting_date=add_days(nowdate(), -2),
			warehouse=warehouse,
			qty=10,
			rate=100,
			use_serial_batch_fields=1,
			purpose="Opening Stock",
		)

		sr.reload()
		self.assertEqual(sr.items[0].current_qty, 0)
		self.assertEqual(sr.items[0].current_valuation_rate, 0)

		batch_no = get_batch_from_bundle(sr.items[0].serial_and_batch_bundle)
		stock_ledgers = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": sr.name, "is_cancelled": 0},
			pluck="name",
		)

		self.assertEqual(len(stock_ledgers), 1)

		se = make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=10,
			basic_rate=100,
			use_serial_batch_fields=1,
			batch_no=batch_no,
		)

		# Make backdated stock reconciliation entry
		create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=10,
			rate=200,
			use_serial_batch_fields=1,
			batch_no=batch_no,
			posting_date=add_days(nowdate(), -1),
		)

		stock_ledger = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": se.name, "is_cancelled": 0},
			fields=["stock_value_difference"],
		)

		self.assertEqual(stock_ledger[0].stock_value_difference, 2000.0 * -1)

	def test_serial_no_backdated_stock_reco(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		serial_item = self.make_item(
			"Test Serial Item Stock Reco Backdated",
			{
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TSISRB.####",
			},
		).name

		warehouse = "_Test Warehouse - _TC"

		se = make_stock_entry(
			item_code=serial_item,
			target=warehouse,
			qty=1,
			basic_rate=100,
			use_serial_batch_fields=1,
		)

		serial_no = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)[0]
		status = frappe.get_value(
			"Serial No",
			serial_no,
			"status",
		)

		self.assertEqual(status, "Active")

		sr = create_stock_reconciliation(
			item_code=serial_item,
			warehouse=warehouse,
			qty=1,
			rate=200,
			use_serial_batch_fields=1,
			serial_no=frappe.db.get_value("Serial No", serial_no, "serial_no"),
		)

		sr.reload()

		status = frappe.get_value(
			"Serial No",
			serial_no,
			"status",
		)

		self.assertEqual(status, "Active")

		se = make_stock_entry(
			item_code=serial_item,
			source=warehouse,
			qty=1,
			basic_rate=100,
			use_serial_batch_fields=1,
		)

		status = frappe.get_value(
			"Serial No",
			serial_no,
			"status",
		)

		self.assertNotEqual(status, "Active")

		sr.cancel()

		status = frappe.get_value(
			"Serial No",
			serial_no,
			"status",
		)

		self.assertNotEqual(status, "Active")

	def test_serial_nos_scoped_to_selected_batch(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty
		from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import get_stock_balance_for

		item_code = self.make_item(
			"Test Multi Batch Serial Item Reco",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TMBSIR-BATCH-.###",
				"has_serial_no": 1,
				"serial_no_series": "TMBSIR-SN-.####",
			},
		).name
		warehouse = "_Test Warehouse - _TC"

		batch_wise_serial_nos = {}
		for qty in (5, 3):
			pr = make_purchase_receipt(
				item_code=item_code,
				warehouse=warehouse,
				qty=qty,
				rate=100,
				posting_date=add_days(nowdate(), -3),
			)
			bundle = pr.items[0].serial_and_batch_bundle
			batch_wise_serial_nos[get_batch_from_bundle(bundle)] = get_serial_nos_from_bundle(bundle)

		first_batch, second_batch = batch_wise_serial_nos
		serial_nos = batch_wise_serial_nos[second_batch]
		serial_numbers = [frappe.get_cached_value("Serial No", name, "serial_no") for name in serial_nos]

		data = get_stock_balance_for(
			item_code,
			warehouse,
			nowdate(),
			nowtime(),
			batch_no=second_batch,
			row={
				"use_serial_batch_fields": 1,
				"item_code": item_code,
				"warehouse": warehouse,
				"batch_no": second_batch,
			},
			company="_Test Company",
		)

		self.assertEqual(data["qty"], 3)
		self.assertEqual(sorted(data["serial_nos"].split("\n")), sorted(serial_numbers))

		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=2,
			rate=100,
			batch_no=second_batch,
			serial_no="\n".join(serial_numbers[:2]),
			use_serial_batch_fields=1,
			reconcile_all_serial_batch=0,
		)

		reco.load_from_db()
		self.assertEqual(reco.items[0].current_qty, 3)
		self.assertEqual(
			sorted(get_serial_nos_from_bundle(reco.items[0].current_serial_and_batch_bundle)),
			sorted(serial_nos),
		)
		self.assertEqual(get_batch_qty(second_batch, warehouse, item_code), 2)
		self.assertEqual(get_batch_qty(first_batch, warehouse, item_code), 5)

		# Backdated fetch: the reco above already pulled serial_nos[2] out of the warehouse,
		# but on the day before the reco all three batch serials were still in stock.
		data = get_stock_balance_for(
			item_code,
			warehouse,
			add_days(nowdate(), -1),
			nowtime(),
			batch_no=second_batch,
			row={
				"use_serial_batch_fields": 1,
				"item_code": item_code,
				"warehouse": warehouse,
				"batch_no": second_batch,
			},
			company="_Test Company",
		)

		self.assertEqual(data["qty"], 3)
		self.assertEqual(sorted(data["serial_nos"].split("\n")), sorted(serial_numbers))

	def test_change_valuation_of_batch_using_backdated_stock_reco(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self.make_item(
			"Test Item Change Valuation of Batch",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-BATCH-CVB-.###",
			},
		).name

		warehouse = "_Test Warehouse - _TC"

		reco = create_stock_reconciliation(
			item_code=item_code,
			posting_date=add_days(nowdate(), -6),
			warehouse=warehouse,
			qty=10,
			rate=80,
			use_serial_batch_fields=1,
			purpose="Opening Stock",
		)

		batch_no = get_batch_from_bundle(reco.items[0].serial_and_batch_bundle)

		make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=2,
			posting_date=add_days(nowdate(), -4),
			use_serial_batch_fields=1,
			batch_no=batch_no,
		)

		make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=2,
			posting_date=add_days(nowdate(), -3),
			use_serial_batch_fields=1,
			batch_no=batch_no,
		)

		se4 = make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=2,
			posting_date=add_days(nowdate(), -2),
			use_serial_batch_fields=1,
			batch_no=batch_no,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": se4.name, "is_cancelled": 0},
			["actual_qty", "stock_value_difference"],
			as_dict=1,
		)

		valuation_rate = sle.stock_value_difference / sle.actual_qty
		self.assertEqual(valuation_rate, 80)

		create_stock_reconciliation(
			item_code=item_code,
			posting_date=add_days(nowdate(), -5),
			warehouse=warehouse,
			qty=10,
			rate=100,
			use_serial_batch_fields=1,
			batch_no=batch_no,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": se4.name, "is_cancelled": 0},
			["actual_qty", "stock_value_difference"],
			as_dict=1,
		)

		valuation_rate = sle.stock_value_difference / sle.actual_qty

		self.assertEqual(valuation_rate, 100)

		batch_qty = get_batch_qty(batch_no, warehouse, item_code)
		self.assertEqual(batch_qty, 4)

	def test_sabb_cancel_on_stock_reco_cancellation(self):
		item_code = self.make_item(
			"Test Item for SABB Cancel on Stock Reco Cancellation",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-BATCH-SABBCANC-.###",
			},
		).name

		warehouse = "_Test Warehouse - _TC"

		sr = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=10,
			rate=100,
			use_serial_batch_fields=1,
			purpose="Opening Stock",
		)

		sr.reload()

		batch_no = get_batch_from_bundle(sr.items[0].serial_and_batch_bundle)

		sr1 = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=20,
			rate=100,
			use_serial_batch_fields=1,
			batch_no=batch_no,
		)

		sr1.reload()

		current_serial_and_batch_bundle = sr1.items[0].current_serial_and_batch_bundle
		serial_and_batch_bundle = sr1.items[0].serial_and_batch_bundle

		self.assertTrue(current_serial_and_batch_bundle)
		self.assertTrue(serial_and_batch_bundle)

		sr1.cancel()

		for sabb in [serial_and_batch_bundle, current_serial_and_batch_bundle]:
			docstatus = frappe.db.get_value(
				"Serial and Batch Bundle",
				sabb,
				"docstatus",
			)

			self.assertEqual(docstatus, 2)

	def test_stock_reco_with_opening_stock_with_diff_inventory(self):
		plant_a, plant_b = make_plant_dimension()
		warehouse = "_Test Warehouse - _TC"

		item_code = "Item-Test"
		item = self.make_item(item_code, {"is_stock_item": 1})

		sr = frappe.new_doc("Stock Reconciliation")
		sr.purpose = "Opening Stock"
		sr.posting_date = nowdate()
		sr.posting_time = nowtime()
		sr.company = "_Test Company"

		sr.append(
			"items",
			{
				"item_code": item.name,
				"warehouse": warehouse,
				"qty": 5,
				"valuation_rate": 100,
				"id_plant": plant_a,
			},
		)

		sr.append(
			"items",
			{
				"item_code": item.name,
				"warehouse": warehouse,
				"qty": 3,
				"valuation_rate": 110,
				"id_plant": plant_b,
			},
		)

		sr.insert()
		sr.submit()

		self.assertEqual(len(sr.items), 2)
		sle_count = frappe.db.count(
			"Stock Ledger Entry",
			{"voucher_type": "Stock Reconciliation", "voucher_no": sr.name, "is_cancelled": 0},
		)
		self.assertEqual(sle_count, 2)
		sle = frappe.get_all(
			"Stock Ledger Entry",
			{"voucher_type": "Stock Reconciliation", "voucher_no": sr.name, "is_cancelled": 0},
			["item_code", "id_plant", "actual_qty", "valuation_rate"],
		)
		self.assertEqual(
			{row.id_plant: row.actual_qty for row in sle},
			{plant_a: 5, plant_b: 3},
		)

	def test_serial_no_status_with_backdated_stock_reco(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item_code = self.make_item(
			"Test Item",
			{
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SERIAL.###",
			},
		).name

		warehouse = "_Test Warehouse - _TC"

		reco = create_stock_reconciliation(
			item_code=item_code,
			posting_date=add_days(nowdate(), -2),
			warehouse=warehouse,
			qty=1,
			rate=80,
			purpose="Opening Stock",
		)

		serial_no = get_serial_nos_from_bundle(reco.items[0].serial_and_batch_bundle)[0]

		create_delivery_note(
			item_code=item_code, warehouse=warehouse, qty=1, rate=100, posting_date=nowdate()
		)

		self.assertEqual(frappe.get_value("Serial No", serial_no, "status"), "Delivered")

		reco = create_stock_reconciliation(
			item_code=item_code,
			posting_date=add_days(nowdate(), -1),
			warehouse=warehouse,
			qty=1,
			rate=90,
		)

		self.assertEqual(frappe.get_value("Serial No", serial_no, "status"), "Delivered")

	def test_get_items_for_stock_reco_from_bin(self):
		"""get_items_for_stock_reco Bin branch (comma-join -> inner_join, ifnull(disabled) ->
		disabled==0|isnull, warehouse-subtree EXISTS -> isin) must surface a stocked item."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import (
			get_items_for_stock_reco,
		)

		warehouse = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target=warehouse, qty=5, basic_rate=100)

		returned = {
			(d["item_code"], d["warehouse"]) for d in get_items_for_stock_reco(warehouse, "_Test Company")
		}
		self.assertIn((item, warehouse), returned)

	def test_get_items_for_stock_reco_from_item_default(self):
		"""get_items_for_stock_reco Item Default branch (EXISTS -> isin, dropped `group by i.name` —
		sound because Item Default is one-per-(item, company)) must surface an item via its
		default_warehouse even without stock."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import (
			get_items_for_stock_reco,
		)

		warehouse = "_Test Warehouse - _TC"
		item = make_item(
			properties={
				"is_stock_item": 1,
				"item_defaults": [{"company": "_Test Company", "default_warehouse": warehouse}],
			}
		).name

		returned = {
			(d["item_code"], d["warehouse"]) for d in get_items_for_stock_reco(warehouse, "_Test Company")
		}
		self.assertIn((item, warehouse), returned)

	def _make_batch_item(self, item_code, series):
		return self.make_item(
			item_code,
			frappe._dict(
				{
					"is_stock_item": 1,
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": series,
				}
			),
		).name

	def _save_zero_rate_reco_with_batch_bundle(self, allow_zero_valuation_rate):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self._make_batch_item("Test Stock Reco Zero Rate Batch Bundle", "TSRZRBB-.#####")
		warehouse = "_Test Warehouse - _TC"

		se = make_stock_entry(item_code=item_code, target=warehouse, qty=5, basic_rate=50)
		sr = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=5,
			rate=0,
			batch_no=get_batch_from_bundle(se.items[0].serial_and_batch_bundle),
			reconcile_all_serial_batch=0,
			do_not_save=1,
		)
		sr.items[0].allow_zero_valuation_rate = allow_zero_valuation_rate
		sr.save()
		return sr.items[0]

	def test_zero_rate_kept_on_a_row_with_a_selected_batch_bundle(self):
		row = self._save_zero_rate_reco_with_batch_bundle(allow_zero_valuation_rate=1)

		self.assertEqual(row.valuation_rate, 0)
		self.assertEqual(row.amount_difference, -250)

	def test_form_filled_zero_rate_takes_the_bundle_rate(self):
		"""The form fills a zero rate for batch items; without Allow Zero Valuation Rate it is not a write-down."""
		row = self._save_zero_rate_reco_with_batch_bundle(allow_zero_valuation_rate=0)

		self.assertEqual(row.valuation_rate, 50)
		self.assertEqual(row.amount_difference, 0)

	def test_zeroing_a_batch_does_not_make_an_adjustment_entry(self):
		"""Emptying a batch that holds stock is an ordinary outward entry, not a value write-off."""
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self._make_batch_item("Test Stock Reco Zero Batch Qty", "TSRZBQ-.#####")
		warehouse = "_Test Warehouse - _TC"

		se = make_stock_entry(item_code=item_code, target=warehouse, qty=5, basic_rate=50)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		sr = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=0, rate=0, do_not_save=1
		)
		sr.items[0].batch_no = batch_no
		sr.items[0].use_serial_batch_fields = 1
		sr.items[0].allow_zero_valuation_rate = 1
		sr.save()
		sr.submit()

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": sr.name, "is_cancelled": 0},
			fields=["actual_qty", "qty_after_transaction", "stock_value", "is_adjustment_entry"],
		)

		self.assertEqual(len(sles), 1)
		self.assertEqual(sles[0].is_adjustment_entry, 0)
		self.assertEqual(sles[0].actual_qty, -5)
		self.assertEqual(sles[0].qty_after_transaction, 0)
		self.assertEqual(sles[0].stock_value, 0)

	def test_no_adjustment_entry_while_other_batches_hold_stock(self):
		"""An adjustment entry writes the whole item + warehouse value off, so it must not be
		emitted for a row that only points at an empty batch: the value it would strand belongs
		to the batches that still hold stock."""
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self._make_batch_item("Test Stock Reco Empty Batch Row", "TSREBR-.#####")
		warehouse = "_Test Warehouse - _TC"

		emptied = make_stock_entry(item_code=item_code, target=warehouse, qty=5, basic_rate=50)
		emptied_batch = get_batch_from_bundle(emptied.items[0].serial_and_batch_bundle)
		make_stock_entry(item_code=item_code, target=warehouse, qty=5, basic_rate=50)
		make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=5,
			batch_no=emptied_batch,
			use_serial_batch_fields=1,
		)

		self.assertEqual(get_stock_balance(item_code, warehouse, with_valuation_rate=True), (5.0, 50.0))

		sr = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=0, rate=0, do_not_save=1
		)
		sr.items[0].batch_no = emptied_batch
		sr.items[0].use_serial_batch_fields = 1
		sr.items[0].allow_zero_valuation_rate = 1
		sr.items[0].current_qty = 0
		sr.items[0].current_valuation_rate = 0
		sr.save()

		# nothing is stranded while stock is on hand, so there is nothing for the row to post
		self.assertRaises(frappe.ValidationError, sr.submit)

		self.assertFalse(
			frappe.db.exists("Stock Ledger Entry", {"voucher_no": sr.name, "is_adjustment_entry": 1})
		)
		self.assertEqual(get_stock_balance(item_code, warehouse, with_valuation_rate=True), (5.0, 50.0))

	def test_adjustment_entry_writes_off_stranded_stock_value(self):
		"""The write-off itself still happens once the item + warehouse has no quantity left."""
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self._make_batch_item("Test Stock Reco Stranded Value", "TSRSV-.#####")
		warehouse = "_Test Warehouse - _TC"

		receipt = make_stock_entry(item_code=item_code, target=warehouse, qty=10, basic_rate=100)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		issue = make_stock_entry(
			item_code=item_code, source=warehouse, qty=10, batch_no=batch_no, use_serial_batch_fields=1
		)

		# strand 100 of value on the ledger: qty nets out, stock_value_difference does not
		outgoing_sle = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": issue.name, "is_cancelled": 0}, "name"
		)
		frappe.db.set_value(
			"Stock Ledger Entry",
			outgoing_sle,
			"stock_value_difference",
			flt(frappe.db.get_value("Stock Ledger Entry", outgoing_sle, "stock_value_difference")) + 100,
			update_modified=False,
		)

		sr = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=0, rate=0, do_not_save=1
		)
		sr.items[0].batch_no = batch_no
		sr.items[0].use_serial_batch_fields = 1
		sr.items[0].allow_zero_valuation_rate = 1
		sr.save()
		sr.submit()

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": sr.name, "is_cancelled": 0},
			fields=["actual_qty", "qty_after_transaction", "stock_value_difference", "is_adjustment_entry"],
		)

		self.assertEqual(len(sles), 1)
		self.assertEqual(sles[0].is_adjustment_entry, 1)
		self.assertEqual(sles[0].actual_qty, 0)
		self.assertEqual(sles[0].qty_after_transaction, 0)
		self.assertEqual(flt(sles[0].stock_value_difference), -100.0)

	def test_adjustment_entry_clears_value_stranded_at_zero_qty(self):
		"""bal_qty 0 with bal_val 500: the write-off has to bring the reported value to zero."""
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry
		from erpnext.stock.report.stock_balance.stock_balance import execute

		item_code = self.make_item("Test Stock Reco Stranded Value Non Batch").name
		warehouse = "_Test Warehouse - _TC"

		receipt = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=10,
			basic_rate=100,
			posting_date=add_days(nowdate(), -3),
		)
		make_stock_entry(item_code=item_code, source=warehouse, qty=10, posting_date=add_days(nowdate(), -2))

		# strand 500 of value: qty nets out, stock_value_difference does not
		receipt_sle = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": receipt.name, "is_cancelled": 0}, "name"
		)
		frappe.db.set_value(
			"Stock Ledger Entry",
			receipt_sle,
			"stock_value_difference",
			flt(frappe.db.get_value("Stock Ledger Entry", receipt_sle, "stock_value_difference")) + 500,
			update_modified=False,
		)

		report_filters = frappe._dict(
			{"item_code": [item_code], "warehouse": [warehouse], "company": "_Test Company"}
		)

		# this is what the user sees before the reconciliation
		_columns, data = execute(filters=report_filters)
		self.assertEqual(flt(data[0].get("bal_qty")), 0.0)
		self.assertEqual(flt(data[0].get("bal_val")), 500.0)

		sr = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=0, rate=0, do_not_save=1
		)
		sr.items[0].allow_zero_valuation_rate = 1
		sr.save()
		sr.submit()

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": sr.name, "is_cancelled": 0},
			fields=["actual_qty", "qty_after_transaction", "stock_value_difference", "is_adjustment_entry"],
		)

		self.assertEqual(len(sles), 1)
		self.assertEqual(sles[0].is_adjustment_entry, 1)
		self.assertEqual(flt(sles[0].actual_qty), 0.0)
		self.assertEqual(flt(sles[0].qty_after_transaction), 0.0)
		self.assertEqual(flt(sles[0].stock_value_difference), -500.0)

		# the report, and the GL basis behind it, both land on zero
		# (the row drops out entirely once every figure on it is zero)
		_columns, data = execute(filters=report_filters)
		self.assertEqual(flt(data[0].get("bal_val")) if data else 0.0, 0.0)
		self.assertEqual(
			flt(get_stock_value_on(warehouses=warehouse, posting_date=nowdate(), item_code=item_code)),
			0.0,
		)

	def _make_backdated_adjustment_scenario(self, item_name, valuation_method, backdated_qty=4):
		"""Strand 100 of value at zero qty, write it off, then backdate a receipt before the write-off."""
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self.make_item(item_name, {"valuation_method": valuation_method}).name
		warehouse = "_Test Warehouse - _TC"

		receipt = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=10,
			basic_rate=100,
			posting_date=add_days(nowdate(), -10),
		)
		make_stock_entry(item_code=item_code, source=warehouse, qty=10, posting_date=add_days(nowdate(), -9))

		# strand 100 of value on the ledger: qty nets out, stock_value_difference does not
		receipt_sle = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": receipt.name, "is_cancelled": 0}, "name"
		)
		frappe.db.set_value(
			"Stock Ledger Entry",
			receipt_sle,
			"stock_value_difference",
			flt(frappe.db.get_value("Stock Ledger Entry", receipt_sle, "stock_value_difference")) + 100,
			update_modified=False,
		)

		sr = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=0,
			rate=0,
			posting_date=add_days(nowdate(), -5),
			do_not_save=1,
		)
		sr.items[0].allow_zero_valuation_rate = 1
		sr.save()
		sr.submit()

		self.assertTrue(
			frappe.db.exists("Stock Ledger Entry", {"voucher_no": sr.name, "is_adjustment_entry": 1})
		)

		# a backdated receipt lands before the write-off
		if backdated_qty:
			make_stock_entry(
				item_code=item_code,
				target=warehouse,
				qty=backdated_qty,
				basic_rate=50,
				posting_date=add_days(nowdate(), -7),
			)

		return item_code, warehouse, sr

	def _assert_backdated_stock_survives(self, item_code, warehouse, sr):
		adjustment_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": sr.name, "is_cancelled": 0},
			["qty_after_transaction", "stock_value", "stock_value_difference", "valuation_rate"],
			as_dict=True,
		)

		# the backdated stock is carried through the adjustment entry, not wiped out by it
		self.assertEqual(flt(adjustment_sle.qty_after_transaction), 4.0)
		self.assertEqual(flt(adjustment_sle.stock_value), 200.0)
		self.assertEqual(flt(adjustment_sle.valuation_rate), 50.0)

		# and the write-off still lands the running ledger value on the stock value it holds
		self.assertEqual(
			flt(get_stock_value_on(warehouses=warehouse, posting_date=nowdate(), item_code=item_code)),
			200.0,
		)
		self.assertEqual(get_stock_balance(item_code, warehouse), 4.0)

	def test_adjustment_entry_does_not_zero_out_backdated_stock(self):
		"""An adjustment entry restates value, so a backdated receipt posted before it must survive."""
		item_code, warehouse, sr = self._make_backdated_adjustment_scenario(
			"Test Stock Reco Backdated Adjustment", "FIFO"
		)
		self._assert_backdated_stock_survives(item_code, warehouse, sr)

	def test_adjustment_entry_does_not_zero_out_backdated_stock_moving_average(self):
		"""Same, through the moving average path rather than the queue."""
		item_code, warehouse, sr = self._make_backdated_adjustment_scenario(
			"Test Stock Reco Backdated Adjustment MA", "Moving Average"
		)
		self._assert_backdated_stock_survives(item_code, warehouse, sr)

	def test_adjustment_row_amount_is_not_distorted_by_rate_rounding(self):
		"""The refreshed amount comes from the ledger's stock value, not from a rounded rate."""
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code, warehouse, sr = self._make_backdated_adjustment_scenario(
			"Test Stock Reco Adjustment Rounding", "FIFO", backdated_qty=0
		)

		# a backdated receipt whose value does not divide evenly into a 2 decimal rate
		make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=10000,
			basic_rate=1.2345,
			posting_date=add_days(nowdate(), -7),
		)

		sr.reload()
		row = sr.items[0]

		self.assertEqual(flt(row.current_qty), 10000.0)
		self.assertEqual(flt(row.current_amount), 12345.0)

	def test_cancelling_adjustment_entry_shifts_no_qty(self):
		"""Reversing a value-only entry must not push the preserved quantity into later entries."""
		from erpnext.stock.stock_ledger import get_stock_reco_qty_shift

		_item_code, _warehouse, sr = self._make_backdated_adjustment_scenario(
			"Test Stock Reco Adjustment Cancel", "FIFO"
		)

		sr.reload()
		row = sr.items[0]

		# the refreshed document reports the balance the ledger carries and no quantity movement
		self.assertEqual(flt(row.current_qty), 4.0)
		self.assertEqual(flt(row.quantity_difference), 0.0)
		self.assertEqual(flt(row.current_valuation_rate), 50.0)
		self.assertEqual(flt(row.current_amount), 200.0)
		self.assertEqual(flt(row.amount_difference), -100.0)

		# the reversal built on cancellation moves nothing, so later entries are not shifted
		sr.docstatus = 2
		args = sr.get_sle_for_items(row)
		args.actual_qty = -flt(args.actual_qty)  # as make_sl_entries flips it for a cancellation

		self.assertEqual(flt(args.actual_qty), 0.0)
		self.assertEqual(flt(get_stock_reco_qty_shift(args)), 0.0)

	def test_backdated_batch_transfer_into_a_reconciled_warehouse_is_blocked(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			SerialNoExistsInFutureTransactionError,
		)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = make_item(properties={"valuation_method": "Moving Average", "has_batch_no": 1}).name
		batch = frappe.get_doc(
			{"doctype": "Batch", "batch_id": frappe.generate_hash(length=10), "item": item}
		).insert()
		source, target = "_Test Warehouse 1 - _TC", "_Test Warehouse - _TC"

		make_stock_entry(
			item_code=item,
			target=source,
			qty=10,
			rate=100,
			batch_no=batch.name,
			use_serial_batch_fields=1,
			posting_date=add_days(nowdate(), -5),
		)
		create_stock_reconciliation(
			item_code=item,
			warehouse=target,
			qty=3,
			rate=207,
			batch_no=batch.name,
			use_serial_batch_fields=1,
			reconcile_all_serial_batch=0,
			posting_date=add_days(nowdate(), -1),
		)

		transfer = make_stock_entry(
			item_code=item,
			source=source,
			target=target,
			qty=10,
			batch_no=batch.name,
			use_serial_batch_fields=1,
			posting_date=add_days(nowdate(), -3),
			do_not_submit=True,
		)
		self.assertRaises(SerialNoExistsInFutureTransactionError, transfer.submit)

	def test_backdated_entry_shifts_balance_across_batch_reconciliation(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)
		item = make_item(
			properties={
				"valuation_method": "FIFO",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": f"{frappe.generate_hash(length=6)}-.###",
			}
		).name
		warehouse = "_Test Warehouse - _TC"

		receipt = make_stock_entry(
			item_code=item, target=warehouse, qty=10, basic_rate=100, posting_date=add_days(nowdate(), -10)
		)
		first_batch = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		reconciliation = create_stock_reconciliation(
			item_code=item,
			warehouse=warehouse,
			qty=15,
			rate=120,
			batch_no=first_batch,
			posting_date=add_days(nowdate(), -7),
		)
		issue = make_stock_entry(
			item_code=item,
			source=warehouse,
			qty=3,
			batch_no=first_batch,
			use_serial_batch_fields=1,
			posting_date=add_days(nowdate(), -6),
		)

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			backdated_receipt = make_stock_entry(
				item_code=item, target=warehouse, qty=4, basic_rate=200, posting_date=add_days(nowdate(), -9)
			)
			second_batch = get_batch_from_bundle(backdated_receipt.items[0].serial_and_batch_bundle)

			balances = frappe.get_all(
				"Stock Ledger Entry",
				filters={
					"voucher_no": ("in", [reconciliation.name, issue.name]),
					"item_code": item,
					"is_cancelled": 0,
				},
				fields=["qty_after_transaction", "stock_value"],
				order_by="posting_datetime, creation",
			)
			self.assertEqual(
				[(flt(row.qty_after_transaction), flt(row.stock_value)) for row in balances],
				[(4.0, 800.0), (19.0, 2600.0), (16.0, 2240.0)],
			)

			for batch_no, qty in ((second_batch, 4), (first_batch, 12)):
				make_stock_entry(
					item_code=item, source=warehouse, qty=qty, batch_no=batch_no, use_serial_batch_fields=1
				)

		last_entry = frappe.get_all(
			"Stock Ledger Entry",
			filters={"item_code": item, "warehouse": warehouse, "is_cancelled": 0},
			fields=["qty_after_transaction", "stock_value"],
			order_by="posting_datetime desc, creation desc",
			limit=1,
		)[0]
		self.assertEqual((flt(last_entry.qty_after_transaction), flt(last_entry.stock_value)), (0.0, 0.0))

	def test_landed_cost_before_batch_reconciliation_keeps_later_balances(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		item = make_item(
			properties={
				"valuation_method": "FIFO",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": f"{frappe.generate_hash(length=6)}-.###",
			}
		).name
		warehouse = "_Test Warehouse - _TC"

		receipt = make_purchase_receipt(
			item_code=item, warehouse=warehouse, qty=6, rate=80, posting_date=add_days(nowdate(), -12)
		)
		reconciliation = create_stock_reconciliation(
			item_code=item,
			warehouse=warehouse,
			qty=4,
			rate=120,
			batch_no=get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle),
			posting_date=add_days(nowdate(), -7),
		)

		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			create_landed_cost_voucher("Purchase Receipt", receipt.name, receipt.company, charges=60)

			balances = frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": reconciliation.name, "item_code": item, "is_cancelled": 0},
				fields=["qty_after_transaction", "stock_value"],
				order_by="posting_datetime, creation",
			)
			self.assertEqual(
				[(flt(row.qty_after_transaction), flt(row.stock_value)) for row in balances],
				[(0.0, 0.0), (4.0, 480.0)],
			)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_backdated_reconciliation_cannot_take_batch_qty_a_later_entry_used(self):
		from erpnext.stock.doctype.batch.test_batch import make_new_batch
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		from erpnext.stock.stock_ledger import NegativeStockError

		item = make_item(properties={"has_batch_no": 1}).name
		batch = make_new_batch(item_code=item, batch_id=frappe.generate_hash(length=10)).name
		other_batch = make_new_batch(item_code=item, batch_id=frappe.generate_hash(length=10)).name
		warehouse = "_Test Warehouse - _TC"
		batch_args = {"item_code": item, "batch_no": batch, "use_serial_batch_fields": 1}

		# the other batch keeps the warehouse total positive and the second warehouse keeps the batch total
		# positive, so only the batch in this warehouse goes negative
		for batch_no, target in (
			(batch, warehouse),
			(other_batch, warehouse),
			(batch, "_Test Warehouse 1 - _TC"),
		):
			make_stock_entry(
				**{**batch_args, "batch_no": batch_no},
				target=target,
				qty=10,
				rate=100,
				posting_date=add_days(nowdate(), -3),
			)
		make_stock_entry(**batch_args, source=warehouse, qty=6, posting_date=add_days(nowdate(), -1))

		reconcile = {
			**batch_args,
			"warehouse": warehouse,
			"rate": 100,
			"reconcile_all_serial_batch": 0,
			"posting_date": add_days(nowdate(), -2),
		}
		create_stock_reconciliation(**reconcile, qty=6)

		reco = create_stock_reconciliation(**reconcile, qty=5, do_not_submit=True)
		self.assertRaises(NegativeStockError, reco.submit)

	def test_stock_balance_lookup_needs_reconciliation_write(self):
		user = "reco-accounts-user@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": user,
					"first_name": "Reco Accounts",
					"send_welcome_email": 0,
					"roles": [{"role": "Accounts User"}],
				}
			).insert(ignore_permissions=True)

		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(user)
		self.assertRaises(
			frappe.PermissionError,
			get_stock_balance_for,
			"_Test Item",
			"_Test Warehouse - _TC",
			nowdate(),
			nowtime(),
		)

	def test_stock_balance_lookup_without_valuation_rate(self):
		item_code = create_item("_Test Reco Balance Without Rate").name
		create_stock_reconciliation(item_code=item_code, qty=7, rate=100)

		balance = get_stock_balance_for(
			item_code, "_Test Warehouse - _TC", nowdate(), nowtime(), with_valuation_rate=0
		)
		self.assertEqual((balance["qty"], balance["rate"]), (7, 0))

	def test_stock_account_is_refused_as_difference_account(self):
		self.assertRaises(
			frappe.ValidationError,
			create_stock_reconciliation,
			item_code="_Test Item",
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			expense_account="Stock In Hand - TCP1",
			qty=20,
			rate=100,
		)

	def test_opening_stock_is_refused_after_existing_transactions(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item_code = create_item("_Test Reco Opening After Ledger").name
		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			posting_date=add_days(nowdate(), -3),
		)

		self.assertRaises(
			frappe.ValidationError,
			create_stock_reconciliation,
			item_code=item_code,
			purpose="Opening Stock",
			expense_account="Temporary Opening - _TC",
			qty=2,
			rate=100,
		)
		create_stock_reconciliation(
			item_code=item_code,
			purpose="Opening Stock",
			expense_account="Temporary Opening - _TC",
			posting_date=add_days(nowdate(), -5),
			qty=2,
			rate=100,
		)

	def test_opening_stock_is_checked_per_inventory_dimension(self):
		plant_a, plant_b = make_plant_dimension()
		item_code = create_item("_Test Reco Opening Per Plant").name

		def make_opening(plant, days, qty):
			sr = create_stock_reconciliation(
				item_code=item_code,
				purpose="Opening Stock",
				expense_account="Temporary Opening - _TC",
				posting_date=add_days(nowdate(), days),
				qty=qty,
				rate=100,
				do_not_save=True,
			)
			sr.items[0].id_plant = plant
			sr.submit()
			return sr

		make_opening(plant_a, -3, 5)
		self.assertEqual(make_opening(plant_b, -2, 3).docstatus, 1)
		self.assertRaises(frappe.ValidationError, make_opening, plant_a, -1, 7)
		self.assertRaises(frappe.ValidationError, make_opening, None, -1, 7)

	def test_later_opening_stock_overrides_earlier_opening_stock(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item_code = create_item("_Test Reco Opening Override").name
		opening_date = add_days(nowdate(), -5)

		def make_opening(posting_date, posting_time, rate):
			return create_stock_reconciliation(
				item_code=item_code,
				purpose="Opening Stock",
				company="_Test Company with perpetual inventory",
				warehouse="Stores - TCP1",
				expense_account="Temporary Opening - TCP1",
				posting_date=posting_date,
				posting_time=posting_time,
				qty=10,
				rate=rate,
			)

		make_opening(opening_date, "10:00:00", 100)
		issue = make_stock_entry(
			item_code=item_code,
			company="_Test Company with perpetual inventory",
			source="Stores - TCP1",
			qty=4,
			posting_date=add_days(nowdate(), -3),
		)

		self.assertRaises(frappe.ValidationError, make_opening, add_days(nowdate(), -2), "10:00:00", 200)
		correction = make_opening(opening_date, "10:00:01", 200)

		issue_value = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": issue.name, "is_cancelled": 0}, "stock_value_difference"
		)
		self.assertEqual(issue_value, -800)
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": correction.name, "is_cancelled": 0},
			fields=["account", "debit", "credit", "is_opening"],
		)
		self.assertEqual(
			{(row.account, row.debit, row.credit, row.is_opening) for row in gl_entries},
			{("Stock In Hand - TCP1", 1000, 0, "Yes"), ("Temporary Opening - TCP1", 0, 1000, "Yes")},
		)

	def test_new_item_without_rate_takes_the_item_valuation_rate(self):
		item_code = create_item("_Test Reco Item Valuation Fallback", valuation_rate=50).name

		sr = create_stock_reconciliation(item_code=item_code, qty=10, do_not_submit=True)
		self.assertEqual(sr.difference_amount, 500)

		sr.submit()
		self.assertEqual(sr.items[0].valuation_rate, 50)

	def test_blank_rate_on_a_bundle_row_keeps_the_draft_difference(self):
		item = create_item("_Test Reco Bundle Blank Rate")
		item.update({"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TRBBR-.###"})
		item.save()
		first = create_stock_reconciliation(
			item_code=item.name, qty=10, rate=100, posting_date=add_days(nowdate(), -2)
		)
		batch_no = get_batch_from_bundle(first.items[0].serial_and_batch_bundle)

		sr = create_stock_reconciliation(item_code=item.name, batch_no=batch_no, qty=5, do_not_submit=True)

		self.assertEqual(sr.difference_amount, -500)

	def make_draft_count_of_a_received_batch(self, warehouse):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = self._make_batch_item("_Test Reco Draft Batches", "TRDB-.###")
		receipt = make_stock_entry(
			item_code=item_code, target=warehouse, qty=10, rate=100, posting_date=add_days(nowdate(), -3)
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		reconciliation = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			batch_no=batch_no,
			qty=8,
			rate=100,
			reconcile_all_serial_batch=0,
			do_not_submit=True,
		)
		return reconciliation, batch_no

	def test_draft_counts_the_batch_stock_at_submit(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		warehouse = "_Test Warehouse - _TC"
		reconciliation, batch_no = self.make_draft_count_of_a_received_batch(warehouse)
		item_code = reconciliation.items[0].item_code
		make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=5,
			rate=100,
			batch_no=batch_no,
			use_serial_batch_fields=1,
			posting_date=add_days(nowdate(), -2),
		)

		reconciliation.submit()
		self.assertEqual(reconciliation.items[0].current_qty, 15)
		self.assertEqual(get_batch_qty(batch_no, warehouse, item_code), 8)

	def test_draft_row_switched_from_a_bundle_to_another_batch(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		warehouse = "_Test Warehouse - _TC"
		_other_reconciliation, other_batch = self.make_draft_count_of_a_received_batch(warehouse)
		reconciliation, batch_no = self.make_draft_count_of_a_received_batch(warehouse)
		row = reconciliation.items[0]
		row.update({"use_serial_batch_fields": 1, "serial_and_batch_bundle": None, "batch_no": other_batch})

		reconciliation.submit()
		self.assertEqual(get_batch_qty(batch_no, warehouse, row.item_code), 10)
		self.assertEqual(get_batch_qty(other_batch, warehouse, row.item_code), 8)

	def test_draft_row_changed_to_an_item_without_batches(self):
		reconciliation, _batch_no = self.make_draft_count_of_a_received_batch("_Test Warehouse - _TC")
		row = reconciliation.items[0]
		row.update({"item_code": "_Test Item", "qty": 37, "serial_and_batch_bundle": None})

		reconciliation.submit()
		self.assertFalse(row.current_serial_and_batch_bundle)
		self.assertEqual(get_stock_balance("_Test Item", row.warehouse), 37)

	def test_get_items_reads_batch_balance_at_the_posting_time(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = create_item("_Test Reco Batch At Posting Time")
		item.has_batch_no = 1
		item.create_new_batch = 1
		item.batch_number_series = "TRBPT-.###"
		item.save()
		posting_date = add_days(nowdate(), -1)

		receipt = make_stock_entry(
			item_code=item.name,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			posting_date=posting_date,
			posting_time="09:00:00",
		)
		make_stock_entry(
			item_code=item.name,
			source="_Test Warehouse - _TC",
			qty=4,
			batch_no=get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle),
			posting_date=posting_date,
			posting_time="17:00:00",
		)

		rows = get_items("_Test Warehouse - _TC", posting_date, "12:00:00", "_Test Company", item.name)
		self.assertEqual([row["qty"] for row in rows], [10])

	def test_fifo_batch_keeps_its_own_rate_without_batchwise_setting(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		frappe.db.set_single_value("Stock Settings", "do_not_use_batchwise_valuation", 1)
		item = create_item("_Test Reco FIFO Batch Own Rate")
		item.update({"has_batch_no": 1, "valuation_method": "FIFO"})
		item.save()
		first, second = (create_batch_item_with_batch(item.name, f"TRFBOR-{i}") for i in (1, 2))
		posting_date = add_days(nowdate(), -5)
		for batch_no, rate in ((first, 100), (second, 200)):
			make_stock_entry(
				item_code=item.name,
				target="_Test Warehouse - _TC",
				qty=10,
				basic_rate=rate,
				batch_no=batch_no,
				posting_date=add_days(posting_date, -1),
			)

		sr = create_stock_reconciliation(
			item_code=item.name, batch_no=first, qty=4, use_serial_batch_fields=1, posting_date=posting_date
		)

		self.assertEqual((sr.items[0].current_valuation_rate, sr.items[0].valuation_rate), (100, 100))

	def test_reconcile_all_keeps_the_entered_qty_and_rate(self):
		item = create_item("_Test Reco All Batches Entered Values")
		item.update({"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "TRABEV-.###"})
		item.save()
		create_stock_reconciliation(
			item_code=item.name, qty=10, rate=100, posting_date=add_days(nowdate(), -2)
		)

		self.assertRaises(
			frappe.ValidationError, create_stock_reconciliation, item_code=item.name, qty=5, rate=120
		)

		sr = create_stock_reconciliation(item_code=item.name, rate=120)
		self.assertEqual((sr.items[0].qty, sr.items[0].valuation_rate), (10, 120))
		self.assertEqual(get_stock_value_on("_Test Warehouse - _TC", nowdate(), item.name), 1200)

	def test_queued_submit_saves_the_current_version(self):
		items = [self.make_item(properties={"is_stock_item": 1}).name for _ in range(11)]
		warehouses = [create_warehouse(f"_Test Queued Reco Warehouse {i}") for i in range(10)]
		sr = create_stock_reconciliation(item_code=items[0], warehouse=warehouses[0], do_not_save=True)
		sr.set(
			"items",
			[
				{"item_code": item_code, "warehouse": warehouse, "qty": 10, "valuation_rate": 100}
				for item_code in items
				for warehouse in warehouses
			],
		)
		# the desk sets docstatus before it calls submit
		sr.docstatus = 1

		with patch.object(StockReconciliation, "queue_action") as queue_action:
			sr.submit()
			sr.items[0].qty = 20
			sr.submit()

		self.assertEqual(queue_action.call_count, 2)
		self.assertEqual(frappe.db.get_value("Stock Reconciliation", sr.name, "docstatus"), 0)
		self.assertEqual(frappe.db.get_value("Stock Reconciliation Item", sr.items[0].name, "qty"), 20)

	def test_quantity_difference_is_rounded_for_fractional_qty(self):
		item_code = self.make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		create_stock_reconciliation(item_code=item_code, qty=10.1, rate=100)

		sr = create_stock_reconciliation(item_code=item_code, qty=10.3, rate=100, do_not_submit=True)

		self.assertEqual(flt(sr.items[0].quantity_difference), 0.2)

	def test_rate_from_buying_price_in_another_uom_is_per_stock_uom(self):
		"""A row without a rate for an item without stock takes the buying price per stock UOM."""
		from erpnext.stock.doctype.item.test_item import make_item

		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"valuation_rate": 0,
				"uoms": [{"uom": "Box", "conversion_factor": 1000}],
			}
		).name
		price_list = frappe.get_doc(
			{
				"doctype": "Price List",
				"price_list_name": "_Test Buying Price List Default Currency",
				"currency": frappe.db.get_default("currency"),
				"buying": 1,
				"enabled": 1,
			}
		).insert(ignore_if_duplicate=True)
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": item_code,
				"price_list": price_list.name,
				"uom": "Box",
				"price_list_rate": 1,
			}
		).insert()

		sr = frappe.get_doc(
			{
				"doctype": "Stock Reconciliation",
				"company": "_Test Company",
				"purpose": "Stock Reconciliation",
				"items": [{"item_code": item_code, "warehouse": "_Test Warehouse - _TC", "qty": 10}],
			}
		).insert()

		self.assertEqual(sr.items[0].valuation_rate, 0.001)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_save_get_items_rows_with_use_serial_batch_fields_disabled(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		warehouse = create_warehouse("_Test Fetch Items SABB Wh")
		batch_item = self.make_item(
			"_Test Fetch SABB Batch",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TFSB-.###",
			},
		)
		empty_batch_item = self.make_item(
			"_Test Fetch SABB Empty Batch",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TFSEB-.###",
			},
		)
		serial_item = self.make_item(
			"_Test Fetch SABB Serial",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TFSS-.###"},
		)

		posting_date = add_days(nowdate(), -2)
		make_stock_entry(
			item_code=batch_item.name,
			target=warehouse,
			qty=10,
			basic_rate=100,
			posting_date=posting_date,
			posting_time="09:00:00",
		)
		empty_receipt = make_stock_entry(
			item_code=empty_batch_item.name,
			target=warehouse,
			qty=5,
			basic_rate=100,
			posting_date=posting_date,
			posting_time="09:00:00",
		)
		make_stock_entry(
			item_code=empty_batch_item.name,
			source=warehouse,
			qty=5,
			batch_no=get_batch_from_bundle(empty_receipt.items[0].serial_and_batch_bundle),
			posting_date=posting_date,
			posting_time="10:00:00",
		)
		make_stock_entry(
			item_code=serial_item.name,
			target=warehouse,
			qty=2,
			basic_rate=100,
			posting_date=posting_date,
			posting_time="09:00:00",
		)

		single_item_rows = get_items(
			warehouse, nowdate(), nowtime(), "_Test Company", item_code=empty_batch_item.name
		)
		self.assertEqual([(r["qty"], r["valuation_rate"]) for r in single_item_rows], [(0.0, 0)])

		rows = get_items(warehouse, nowdate(), nowtime(), "_Test Company")
		for row in rows:
			row["use_serial_batch_fields"] = 0
			if row["item_code"] == batch_item.name:
				row["qty"] = 12
			elif row["item_code"] == serial_item.name:
				row["valuation_rate"] = 110

		sr = frappe.get_doc(
			{
				"doctype": "Stock Reconciliation",
				"company": "_Test Company",
				"purpose": "Stock Reconciliation",
				"posting_date": nowdate(),
				"posting_time": nowtime(),
				"items": rows,
			}
		)
		sr.insert()
		self.assertCountEqual([d.item_code for d in sr.items], [batch_item.name, serial_item.name])
		self.assertEqual([d.use_serial_batch_fields for d in sr.items], [1, 1])

		sr.submit()
		self.assertEqual(get_stock_balance(batch_item.name, warehouse), 12)
		self.assertEqual(
			get_stock_balance(serial_item.name, warehouse, with_valuation_rate=True), (2.0, 110.0)
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_changed_serial_row_requires_bundle_when_use_serial_batch_fields_disabled(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		warehouse = create_warehouse("_Test Require SABB Wh")
		serial_item = self.make_item(
			"_Test Require SABB Serial",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRSS-.###"},
		)
		make_stock_entry(item_code=serial_item.name, target=warehouse, qty=2, basic_rate=100)

		sr = frappe.get_doc(
			{
				"doctype": "Stock Reconciliation",
				"company": "_Test Company",
				"purpose": "Stock Reconciliation",
				"items": [
					{
						"item_code": serial_item.name,
						"warehouse": warehouse,
						"qty": 0,
						"use_serial_batch_fields": 0,
					}
				],
			}
		)
		self.assertRaisesRegex(frappe.ValidationError, "Please add Serial and Batch Bundle", sr.insert)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_zero_qty_batch_row_requires_bundle_when_warehouse_has_stock(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		warehouse = create_warehouse("_Test Require Batch SABB Wh")
		batch_item = self.make_item(
			"_Test Require Batch SABB",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRBS-.###",
			},
		)
		plain_item = self.make_item("_Test Plain For Batch SABB", {"is_stock_item": 1})
		make_stock_entry(item_code=batch_item.name, target=warehouse, qty=10, basic_rate=100)

		sr = frappe.get_doc(
			{
				"doctype": "Stock Reconciliation",
				"company": "_Test Company",
				"purpose": "Stock Reconciliation",
				"items": [
					{
						"item_code": batch_item.name,
						"warehouse": warehouse,
						"qty": 0,
						"valuation_rate": 0,
						"use_serial_batch_fields": 0,
					},
					{
						"item_code": plain_item.name,
						"warehouse": warehouse,
						"qty": 5,
						"valuation_rate": 10,
					},
				],
			}
		)
		self.assertRaisesRegex(frappe.ValidationError, "Please add Serial and Batch Bundle", sr.insert)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 0})
	def test_empty_serial_standard_cost_row_from_get_items_is_removed(self):
		from erpnext.stock.doctype.item_standard_cost.test_item_standard_cost import (
			create_item_standard_cost,
		)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		warehouse = create_warehouse("_Test Serial Std Cost SABB Wh")
		batch_item = self.make_item(
			"_Test Serial Std Cost Batch",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TSSB-.###",
			},
		)
		serial_std_item = self.make_item(
			"_Test Empty Serial Std Cost",
			{
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TESS-.###",
				"valuation_method": "Standard Cost",
				"item_defaults": [{"company": "_Test Company", "default_warehouse": warehouse}],
			},
		)
		create_item_standard_cost(serial_std_item.name, rate=100, company="_Test Company")

		make_stock_entry(item_code=batch_item.name, target=warehouse, qty=5, basic_rate=50)

		rows = get_items(warehouse, nowdate(), nowtime(), "_Test Company")
		std_row = next(r for r in rows if r["item_code"] == serial_std_item.name)
		self.assertEqual((std_row["qty"], std_row["valuation_rate"]), (0.0, 0.0))

		for row in rows:
			row["use_serial_batch_fields"] = 0
			if row["item_code"] == batch_item.name:
				row["qty"] = 7

		sr = frappe.get_doc(
			{
				"doctype": "Stock Reconciliation",
				"company": "_Test Company",
				"purpose": "Stock Reconciliation",
				"posting_date": nowdate(),
				"posting_time": nowtime(),
				"items": rows,
			}
		)
		sr.insert()
		self.assertEqual([d.item_code for d in sr.items], [batch_item.name])

		# Matching standard_rate (100) with qty 0 is also removed when no ledger exists
		sr_only_std = frappe.get_doc(
			{
				"doctype": "Stock Reconciliation",
				"company": "_Test Company",
				"purpose": "Stock Reconciliation",
				"posting_date": nowdate(),
				"posting_time": nowtime(),
				"items": [
					{
						"item_code": serial_std_item.name,
						"warehouse": warehouse,
						"qty": 0,
						"valuation_rate": 100,
						"use_serial_batch_fields": 0,
					}
				],
			}
		)
		self.assertRaises(EmptyStockReconciliationItemsError, sr_only_std.insert)

		# Explicit rate change on qty 0 is not exempted as unchanged
		sr_changed_rate = frappe.get_doc(
			{
				"doctype": "Stock Reconciliation",
				"company": "_Test Company",
				"purpose": "Stock Reconciliation",
				"posting_date": nowdate(),
				"posting_time": nowtime(),
				"items": [
					{
						"item_code": serial_std_item.name,
						"warehouse": warehouse,
						"qty": 0,
						"valuation_rate": 50,
						"use_serial_batch_fields": 0,
					}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, sr_changed_rate.insert)

	def test_removing_serial_no_from_saved_bundle_updates_current_bundle(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = self.make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRSB-.####"}
		)
		warehouse = "_Test Warehouse - _TC"
		se = make_stock_entry(item_code=item.name, target=warehouse, qty=2, basic_rate=100)
		sn1, sn2 = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)
		sr = create_stock_reconciliation(
			item_code=item.name,
			warehouse=warehouse,
			serial_no=[sn1, sn2],
			qty=2,
			rate=120,
			reconcile_all_serial_batch=0,
			do_not_submit=True,
		)
		row = sr.items[0]
		self.assertEqual(row.current_qty, 2)

		bundle = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
		bundle.set("entries", [entry for entry in bundle.entries if entry.serial_no == sn1])
		bundle.save()
		row.qty = 1
		sr.save()
		self.assertEqual(row.current_qty, 1)
		self.assertEqual(get_serial_nos_from_bundle(row.current_serial_and_batch_bundle), [sn1])

		sr.submit()
		self.assertEqual(sr.difference_amount, 20)
		self.assertEqual(frappe.db.get_value("Serial No", sn2, "status"), "Active")
		self.assertEqual(frappe.db.get_value("Serial No", sn2, "warehouse"), warehouse)

	def test_removing_batch_from_saved_bundle_updates_current_bundle(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = self.make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRBREM-.####",
			}
		)
		warehouse = "_Test Warehouse - _TC"
		batches = {}
		for qty in (2, 3):
			receipt = make_stock_entry(item_code=item.name, target=warehouse, qty=qty, basic_rate=100)
			batches[get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)] = qty
		kept_batch, removed_batch = batches

		bundle = make_serial_batch_bundle(
			{
				"item_code": item.name,
				"warehouse": warehouse,
				"company": "_Test Company",
				"qty": 5,
				"rate": 120,
				"voucher_type": "Stock Reconciliation",
				"batches": batches,
				"do_not_submit": True,
			}
		)
		sr = create_stock_reconciliation(
			item_code=item.name,
			warehouse=warehouse,
			qty=5,
			rate=120,
			reconcile_all_serial_batch=0,
			do_not_save=True,
		)
		row = sr.items[0]
		row.serial_and_batch_bundle = bundle.name
		sr.insert()
		self.assertEqual(row.current_qty, 5)

		bundle.reload()
		bundle.set("entries", [entry for entry in bundle.entries if entry.batch_no == kept_batch])
		bundle.save()
		row.qty = 2
		sr.save()
		self.assertEqual(row.current_qty, 2)
		current_bundle = frappe.get_doc("Serial and Batch Bundle", row.current_serial_and_batch_bundle)
		self.assertEqual(
			[(entry.batch_no, entry.qty) for entry in current_bundle.entries], [(kept_batch, -2)]
		)

		sr.submit()
		self.assertEqual(sr.difference_amount, 40)
		self.assertEqual(get_batch_qty(removed_batch, warehouse, item.name), 3)

	def test_specific_serial_no_without_serial_no_wise_valuation_moves_stock(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = self.make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TSSM-.####",
				"use_serial_no_wise_valuation": 0,
			}
		).name
		warehouse = "_Test Warehouse - _TC"
		receipt = make_stock_entry(
			item_code=item, target=warehouse, qty=2, basic_rate=100, posting_date=add_days(nowdate(), -3)
		)
		make_stock_entry(
			item_code=item, target=warehouse, qty=1, basic_rate=100, posting_date=add_days(nowdate(), -1)
		)

		# back-dated, so the later receipt is reposted through it
		create_stock_reconciliation(
			item_code=item,
			warehouse=warehouse,
			qty=1,
			rate=120,
			serial_no=get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)[:1],
			reconcile_all_serial_batch=0,
			posting_date=add_days(nowdate(), -2),
		)

		balance = frappe.get_all(
			"Stock Ledger Entry",
			filters={"item_code": item, "warehouse": warehouse, "is_cancelled": 0},
			fields=["qty_after_transaction", "stock_value"],
			order_by="posting_datetime desc, creation desc",
			limit=1,
		)[0]
		self.assertEqual((balance.qty_after_transaction, balance.stock_value), (3, 320))

	def test_selected_serial_no_out_of_stock_has_zero_current_qty(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = self.make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TSOOS-.####",
				"use_serial_no_wise_valuation": 0,
			}
		).name
		warehouse = "_Test Warehouse - _TC"
		receipt = make_stock_entry(item_code=item, target=warehouse, qty=2, basic_rate=100)
		issued_serial_no = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)[0]
		make_stock_entry(item_code=item, source=warehouse, qty=1, serial_no=[issued_serial_no])

		sr = create_stock_reconciliation(
			item_code=item,
			warehouse=warehouse,
			qty=1,
			rate=120,
			serial_no=[issued_serial_no],
			reconcile_all_serial_batch=0,
		)

		self.assertEqual(sr.items[0].current_qty, 0)
		self.assertEqual(sr.difference_amount, 120)
		balance = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": sr.name, "is_cancelled": 0},
			["qty_after_transaction", "stock_value"],
			as_dict=True,
		)
		self.assertEqual((balance.qty_after_transaction, balance.stock_value), (2, 220))

	def test_cancelling_a_specific_serial_no_selection_reverses_its_movement(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = self.make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TSCSM-.####"}
		).name
		warehouse = "_Test Warehouse - _TC"
		receipt = make_stock_entry(
			item_code=item, target=warehouse, qty=2, basic_rate=100, posting_date=add_days(nowdate(), -3)
		)
		serial_a, serial_b = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		found_serial = (
			frappe.get_doc(
				{
					"doctype": "Serial No",
					"item_code": item,
					"serial_no": "TSCSM-FOUND",
					"company": "_Test Company",
				}
			)
			.insert()
			.name
		)

		sr = create_stock_reconciliation(
			item_code=item,
			warehouse=warehouse,
			qty=2,
			rate=100,
			serial_no=[serial_a, found_serial],
			reconcile_all_serial_batch=0,
			posting_date=add_days(nowdate(), -2),
		)
		issue = make_stock_entry(
			item_code=item,
			source=warehouse,
			qty=1,
			serial_no=[serial_b],
			posting_date=add_days(nowdate(), -1),
		)

		# without the queued repost, which would correct later entries on its own
		with patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			sr.cancel()

		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry", {"voucher_no": issue.name, "is_cancelled": 0}, "qty_after_transaction"
			),
			1,
		)
		self.assertEqual(
			frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty"), 1
		)


def create_batch_item_with_batch(item_name, batch_id):
	batch_item_doc = create_item(item_name, is_stock_item=1)
	if not batch_item_doc.has_batch_no:
		batch_item_doc.has_batch_no = 1
		batch_item_doc.create_new_batch = 1
		batch_item_doc.save(ignore_permissions=True)

	if batch_name := frappe.db.get_value("Batch", {"item": item_name, "batch_id": batch_id}, "name"):
		return batch_name

	b = frappe.new_doc("Batch")
	b.item = item_name
	b.batch_id = batch_id
	b.save()
	return b.name


def insert_existing_sle(warehouse, item_code="_Test Item"):
	from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

	se1 = make_stock_entry(
		posting_date="2012-12-15",
		posting_time="02:00",
		item_code=item_code,
		target=warehouse,
		qty=10,
		basic_rate=700,
	)

	se2 = make_stock_entry(
		posting_date="2012-12-25", posting_time="03:00", item_code=item_code, source=warehouse, qty=15
	)

	se3 = make_stock_entry(
		posting_date="2013-01-05",
		posting_time="07:00",
		item_code=item_code,
		target=warehouse,
		qty=15,
		basic_rate=1200,
	)

	return se1, se2, se3


def create_stock_reconciliation(**args):
	args = frappe._dict(args)
	sr = frappe.new_doc("Stock Reconciliation")
	sr.purpose = args.purpose or "Stock Reconciliation"
	sr.posting_date = args.posting_date or nowdate()
	sr.posting_time = args.posting_time or nowtime()
	sr.set_posting_time = 1
	sr.company = args.company or "_Test Company"
	sr.expense_account = args.expense_account or (
		(
			get_default_account(sr.company, STOCK_ADJUSTMENT)
			or frappe.get_cached_value(
				"Account", {"account_type": "Stock Adjustment", "company": sr.company}, "name"
			)
		)
		if frappe.get_all("Stock Ledger Entry", {"company": sr.company})
		else frappe.get_cached_value("Account", {"account_type": "Temporary", "company": sr.company}, "name")
	)
	sr.cost_center = (
		args.cost_center
		or frappe.get_cached_value("Company", sr.company, "cost_center")
		or frappe.get_cached_value("Cost Center", filters={"is_group": 0, "company": sr.company})
	)

	bundle_id = None
	if not args.use_serial_batch_fields and (args.batch_no or args.serial_no) and args.qty:
		batches = frappe._dict({})
		if args.batch_no:
			batches[args.batch_no] = args.qty

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": args.item_code or "_Test Item",
					"warehouse": args.warehouse or "_Test Warehouse - _TC",
					"qty": args.qty,
					"voucher_type": "Stock Reconciliation",
					"batches": batches,
					"rate": args.rate,
					"serial_nos": args.serial_no,
					"posting_date": sr.posting_date,
					"posting_time": sr.posting_time,
					"type_of_transaction": "Inward" if args.qty > 0 else "Outward",
					"company": args.company or "_Test Company",
					"do_not_submit": True,
				}
			)
		).name

	if args.reconcile_all_serial_batch is None:
		args.reconcile_all_serial_batch = 1

	sr.append(
		"items",
		{
			"item_code": args.item_code or "_Test Item",
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"qty": args.qty,
			"reconcile_all_serial_batch": args.reconcile_all_serial_batch,
			"valuation_rate": args.rate,
			"serial_no": args.serial_no if args.use_serial_batch_fields else None,
			"batch_no": args.batch_no if args.use_serial_batch_fields else None,
			"serial_and_batch_bundle": bundle_id,
			"use_serial_batch_fields": args.use_serial_batch_fields,
		},
	)

	if not args.do_not_save:
		sr.insert()
		try:
			if not args.do_not_submit:
				sr.submit()
		except EmptyStockReconciliationItemsError:
			pass

		sr.load_from_db()

	return sr


def set_valuation_method(item_code, valuation_method):
	existing_valuation_method = get_valuation_method(item_code)
	if valuation_method == existing_valuation_method:
		return

	frappe.db.set_value("Item", item_code, "valuation_method", valuation_method)

	for warehouse in frappe.get_all(
		"Warehouse", filters={"company": "_Test Company"}, fields=["name", "is_group"]
	):
		if not warehouse.is_group:
			update_entries_after(
				{"item_code": item_code, "warehouse": warehouse.name}, allow_negative_stock=1
			)


def make_plant_dimension():
	from erpnext.stock.doctype.inventory_dimension.test_inventory_dimension import (
		create_inventory_dimension,
	)

	if not frappe.db.exists("DocType", "Plant"):
		frappe.get_doc(
			{
				"doctype": "DocType",
				"name": "Plant",
				"module": "Stock",
				"custom": 1,
				"fields": [
					{"fieldname": "plant_name", "fieldtype": "Data", "label": "Plant Name", "reqd": 1}
				],
				"autoname": "field:plant_name",
			}
		).insert(ignore_permissions=True)
	create_inventory_dimension(dimension_name="ID-Plant", reference_document="Plant")

	return [
		frappe.get_doc({"doctype": "Plant", "plant_name": name}).insert(ignore_if_duplicate=True).name
		for name in ("Plant A", "Plant B")
	]
