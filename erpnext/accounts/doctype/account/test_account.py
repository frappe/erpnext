# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe.test_runner import make_test_records
from frappe.tests.utils import FrappeTestCase, change_settings
from frappe.utils import nowdate
from frappe.utils.nestedset import get_ancestors_of

from erpnext.accounts.doctype.account.account import (
	InvalidAccountMergeError,
	merge_account,
	update_account_number,
)
from erpnext.stock import get_company_default_inventory_account, get_warehouse_account

test_dependencies = ["Company"]


class TestAccount(FrappeTestCase):
	def test_rename_account(self):
		if not frappe.db.exists("Account", "1210 - Debtors - _TC"):
			acc = frappe.new_doc("Account")
			acc.account_name = "Debtors"
			acc.parent_account = "Accounts Receivable - _TC"
			acc.account_number = "1210"
			acc.company = "_Test Company"
			acc.insert()

		account_number, account_name = frappe.db.get_value(
			"Account", "1210 - Debtors - _TC", ["account_number", "account_name"]
		)
		self.assertEqual(account_number, "1210")
		self.assertEqual(account_name, "Debtors")

		new_account_number = "1211-11-4 - 6 - "
		new_account_name = "Debtors 1 - Test - "

		update_account_number("1210 - Debtors - _TC", new_account_name, new_account_number)

		new_acc = frappe.db.get_value(
			"Account",
			"1211-11-4 - 6 - - Debtors 1 - Test - - _TC",
			["account_name", "account_number"],
			as_dict=1,
		)

		self.assertEqual(new_acc.account_name, "Debtors 1 - Test -")
		self.assertEqual(new_acc.account_number, "1211-11-4 - 6 -")

		frappe.delete_doc("Account", "1211-11-4 - 6 - Debtors 1 - Test - - _TC")

	def test_merge_account(self):
		create_account(
			account_name="Current Assets",
			is_group=1,
			parent_account="Application of Funds (Assets) - _TC",
			company="_Test Company",
		)

		create_account(
			account_name="Securities and Deposits",
			is_group=1,
			parent_account="Current Assets - _TC",
			company="_Test Company",
		)

		create_account(
			account_name="Earnest Money",
			parent_account="Securities and Deposits - _TC",
			company="_Test Company",
		)

		create_account(
			account_name="Cash In Hand",
			is_group=1,
			parent_account="Current Assets - _TC",
			company="_Test Company",
		)

		create_account(
			account_name="Receivable INR",
			parent_account="Current Assets - _TC",
			company="_Test Company",
			account_currency="INR",
		)

		create_account(
			account_name="Receivable USD",
			parent_account="Current Assets - _TC",
			company="_Test Company",
			account_currency="USD",
		)

		parent = frappe.db.get_value("Account", "Earnest Money - _TC", "parent_account")

		self.assertEqual(parent, "Securities and Deposits - _TC")

		merge_account("Securities and Deposits - _TC", "Cash In Hand - _TC")

		parent = frappe.db.get_value("Account", "Earnest Money - _TC", "parent_account")

		# Parent account of the child account changes after merging
		self.assertEqual(parent, "Cash In Hand - _TC")

		# Old account doesn't exist after merging
		self.assertFalse(frappe.db.exists("Account", "Securities and Deposits - _TC"))

		# Raise error as is_group property doesn't match
		self.assertRaises(
			InvalidAccountMergeError,
			merge_account,
			"Current Assets - _TC",
			"Accumulated Depreciation - _TC",
		)

		# Raise error as root_type property doesn't match
		self.assertRaises(
			InvalidAccountMergeError,
			merge_account,
			"Capital Stock - _TC",
			"Softwares - _TC",
		)

		# Raise error as currency doesn't match
		self.assertRaises(
			InvalidAccountMergeError,
			merge_account,
			"Receivable INR - _TC",
			"Receivable USD - _TC",
		)

	def test_account_sync(self):
		frappe.local.flags.pop("ignore_root_company_validation", None)

		acc = frappe.new_doc("Account")
		acc.account_name = "Test Sync Account"
		acc.parent_account = "Temporary Accounts - _TC3"
		acc.company = "_Test Company 3"
		acc.insert()

		acc_tc_4 = frappe.db.get_value(
			"Account", {"account_name": "Test Sync Account", "company": "_Test Company 4"}
		)
		acc_tc_5 = frappe.db.get_value(
			"Account", {"account_name": "Test Sync Account", "company": "_Test Company 5"}
		)
		self.assertEqual(acc_tc_4, "Test Sync Account - _TC4")
		self.assertEqual(acc_tc_5, "Test Sync Account - _TC5")

	def test_add_account_to_a_group(self):
		frappe.db.set_value("Account", "Office Rent - _TC3", "is_group", 1)

		acc = frappe.new_doc("Account")
		acc.account_name = "Test Group Account"
		acc.parent_account = "Office Rent - _TC3"
		acc.company = "_Test Company 3"
		self.assertRaises(frappe.ValidationError, acc.insert)

		frappe.db.set_value("Account", "Office Rent - _TC3", "is_group", 0)

	def test_account_rename_sync(self):
		frappe.local.flags.pop("ignore_root_company_validation", None)

		acc = frappe.new_doc("Account")
		acc.account_name = "Test Rename Account"
		acc.parent_account = "Temporary Accounts - _TC3"
		acc.company = "_Test Company 3"
		acc.insert()

		# Rename account in parent company
		update_account_number(acc.name, "Test Rename Sync Account", "1234")

		# Check if renamed in children
		self.assertTrue(
			frappe.db.exists(
				"Account",
				{
					"account_name": "Test Rename Sync Account",
					"company": "_Test Company 4",
					"account_number": "1234",
				},
			)
		)
		self.assertTrue(
			frappe.db.exists(
				"Account",
				{
					"account_name": "Test Rename Sync Account",
					"company": "_Test Company 5",
					"account_number": "1234",
				},
			)
		)

		frappe.delete_doc("Account", "1234 - Test Rename Sync Account - _TC3")
		frappe.delete_doc("Account", "1234 - Test Rename Sync Account - _TC4")
		frappe.delete_doc("Account", "1234 - Test Rename Sync Account - _TC5")

	def test_account_currency_sync(self):
		"""
		In a parent->child company setup, child should inherit parent account currency if explicitly specified.
		"""

		make_test_records("Company")

		frappe.local.flags.pop("ignore_root_company_validation", None)

		def create_bank_account():
			acc = frappe.new_doc("Account")
			acc.account_name = "_Test Bank JPY"

			acc.parent_account = "Temporary Accounts - _TC6"
			acc.company = "_Test Company 6"
			return acc

		acc = create_bank_account()
		# Explicitly set currency
		acc.account_currency = "JPY"
		acc.insert()
		self.assertTrue(
			frappe.db.exists(
				{
					"doctype": "Account",
					"account_name": "_Test Bank JPY",
					"account_currency": "JPY",
					"company": "_Test Company 7",
				}
			)
		)

		frappe.delete_doc("Account", "_Test Bank JPY - _TC6")
		frappe.delete_doc("Account", "_Test Bank JPY - _TC7")

		acc = create_bank_account()
		# default currency is used
		acc.insert()
		self.assertTrue(
			frappe.db.exists(
				{
					"doctype": "Account",
					"account_name": "_Test Bank JPY",
					"account_currency": "USD",
					"company": "_Test Company 7",
				}
			)
		)

		frappe.delete_doc("Account", "_Test Bank JPY - _TC6")
		frappe.delete_doc("Account", "_Test Bank JPY - _TC7")

	def test_child_company_account_rename_sync(self):
		frappe.local.flags.pop("ignore_root_company_validation", None)

		acc = frappe.new_doc("Account")
		acc.account_name = "Test Group Account"
		acc.parent_account = "Temporary Accounts - _TC3"
		acc.is_group = 1
		acc.company = "_Test Company 3"
		acc.insert()

		self.assertTrue(
			frappe.db.exists("Account", {"account_name": "Test Group Account", "company": "_Test Company 4"})
		)
		self.assertTrue(
			frappe.db.exists("Account", {"account_name": "Test Group Account", "company": "_Test Company 5"})
		)

		# Try renaming child company account
		acc_tc_5 = frappe.db.get_value(
			"Account", {"account_name": "Test Group Account", "company": "_Test Company 5"}
		)
		self.assertRaises(frappe.ValidationError, update_account_number, acc_tc_5, "Test Modified Account")

		# Rename child company account with allow_account_creation_against_child_company enabled
		frappe.db.set_value("Company", "_Test Company 5", "allow_account_creation_against_child_company", 1)

		update_account_number(acc_tc_5, "Test Modified Account")
		self.assertTrue(
			frappe.db.exists(
				"Account", {"name": "Test Modified Account - _TC5", "company": "_Test Company 5"}
			)
		)

		frappe.db.set_value("Company", "_Test Company 5", "allow_account_creation_against_child_company", 0)

		to_delete = [
			"Test Group Account - _TC3",
			"Test Group Account - _TC4",
			"Test Modified Account - _TC5",
		]
		for doc in to_delete:
			frappe.delete_doc("Account", doc)

	def test_validate_account_currency(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		if not frappe.db.get_value("Account", "Test Currency Account - _TC"):
			acc = frappe.new_doc("Account")
			acc.account_name = "Test Currency Account"
			acc.parent_account = "Tax Assets - _TC"
			acc.company = "_Test Company"
			acc.insert()
		else:
			acc = frappe.get_doc("Account", "Test Currency Account - _TC")

		self.assertEqual(acc.account_currency, "INR")

		# Make a JV against this account
		make_journal_entry("Test Currency Account - _TC", "Miscellaneous Expenses - _TC", 100, submit=True)

		acc.account_currency = "USD"
		self.assertRaises(frappe.ValidationError, acc.save)

	def test_stock_account_type_change_with_ledger_entries(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		stock_account = get_warehouse_account(frappe.get_doc("Warehouse", warehouse))

		make_stock_entry(
			item_code="_Test Item",
			target=warehouse,
			company=company,
			qty=5,
			basic_rate=100,
		)

		account = frappe.get_doc("Account", stock_account)
		self.assertEqual(account.account_type, "Stock")

		account.account_type = ""
		self.assertRaises(frappe.ValidationError, account.save)

		account.reload()
		account.account_name = f"{account.account_name} Updated"
		account.save()  # non-type change stays allowed

	def test_account_balance(self):
		from erpnext.accounts.utils import get_balance_on

		if not frappe.db.exists("Account", "Test Percent Account %5 - _TC"):
			acc = frappe.new_doc("Account")
			acc.account_name = "Test Percent Account %5"
			acc.parent_account = "Tax Assets - _TC"
			acc.company = "_Test Company"
			acc.insert()

		balance = get_balance_on(account="Test Percent Account %5 - _TC", date=nowdate())
		self.assertEqual(balance, 0)

	def test_merge_group_into_its_grandchild(self):
		company = "_Test Company"
		top = create_account(
			account_name="Merge Top", is_group=1, parent_account="Current Assets - _TC", company=company
		)
		middle = create_account(account_name="Merge Middle", is_group=1, parent_account=top, company=company)
		bottom = create_account(
			account_name="Merge Bottom", is_group=1, parent_account=middle, company=company
		)
		ledger = create_account(account_name="Merge Ledger", parent_account=bottom, company=company)

		merge_account(top, bottom)

		self.assertEqual(frappe.db.get_value("Account", bottom, "parent_account"), "Current Assets - _TC")
		self.assertEqual(frappe.db.get_value("Account", middle, "parent_account"), bottom)
		self.assertEqual(get_ancestors_of("Account", middle)[0], bottom)
		self.assertEqual(
			get_ancestors_of("Account", ledger)[:3],
			[bottom, "Current Assets - _TC", "Application of Funds (Assets) - _TC"],
		)

	def test_move_account_with_ledger_entries_to_another_report_type(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		company = "_Test Company"
		group = create_account(
			account_name="Root Type Group", is_group=1, parent_account="Current Assets - _TC", company=company
		)
		ledger = create_account(account_name="Root Type Ledger", parent_account=group, company=company)
		make_journal_entry(ledger, "Cash - _TC", 500, submit=True)

		account = frappe.get_doc("Account", group)
		account.parent_account = "Indirect Expenses - _TC"
		account.save()
		self.assertEqual(
			frappe.db.get_value("Account", ledger, ["root_type", "report_type"]),
			("Expense", "Profit and Loss"),
		)

	@change_settings("Accounts Settings", {"use_legacy_controller_for_pcv": 1})
	def test_move_account_with_ledger_entries_in_closed_period(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
		from erpnext.accounts.doctype.period_closing_voucher.test_period_closing_voucher import (
			create_company,
			create_cost_center,
		)

		company = create_company()
		cost_center = create_cost_center("Test Cost Center 1")
		group = create_account(
			account_name="Closed Period Group",
			is_group=1,
			parent_account="Current Assets - TPC",
			company=company,
		)
		ledger = create_account(account_name="Closed Period Ledger", parent_account=group, company=company)
		open_ledger = create_account(
			account_name="Open Period Ledger", parent_account="Current Assets - TPC", company=company
		)
		for account, posting_date in ((ledger, "2021-03-15"), (open_ledger, "2022-03-15")):
			make_journal_entry(
				account, "Cash - TPC", 500, cost_center, posting_date, company=company, submit=True
			)
		closing_voucher = make_period_closing_voucher(company, "2021-12-31", cost_center)

		account = frappe.get_doc("Account", group)
		account.parent_account = "Indirect Income - TPC"
		self.assertRaisesRegex(frappe.ValidationError, closing_voucher.name, account.save)

		account = frappe.get_doc("Account", group)
		account.parent_account = "Current Liabilities - TPC"
		account.save()
		self.assertEqual(frappe.db.get_value("Account", ledger, "root_type"), "Liability")

		account = frappe.get_doc("Account", open_ledger)
		account.parent_account = "Indirect Income - TPC"
		account.save()
		self.assertEqual(frappe.db.get_value("Account", open_ledger, "report_type"), "Profit and Loss")

		closing_voucher.cancel()
		account = frappe.get_doc("Account", group)
		account.parent_account = "Indirect Income - TPC"
		account.save()
		self.assertEqual(frappe.db.get_value("Account", ledger, "report_type"), "Profit and Loss")

	@change_settings("Accounts Settings", {"use_legacy_controller_for_pcv": 1})
	def test_move_account_with_opening_entry_dated_after_closed_period(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
		from erpnext.accounts.doctype.period_closing_voucher.test_period_closing_voucher import (
			create_company,
			create_cost_center,
		)

		company = create_company()
		cost_center = create_cost_center("Test Cost Center 1")
		ledger = create_account(
			account_name="Opening Balance Ledger", parent_account="Current Assets - TPC", company=company
		)
		opening_entry = make_journal_entry(
			ledger, "Cash - TPC", 500, cost_center, "2022-01-15", company=company, save=False
		)
		opening_entry.is_opening = "Yes"
		opening_entry.submit()
		closing_voucher = make_period_closing_voucher(company, "2021-12-31", cost_center)
		self.assertTrue(
			frappe.db.exists(
				"Account Closing Balance", {"period_closing_voucher": closing_voucher.name, "account": ledger}
			)
		)

		account = frappe.get_doc("Account", ledger)
		account.parent_account = "Indirect Income - TPC"
		self.assertRaisesRegex(frappe.ValidationError, closing_voucher.name, account.save)
		closing_voucher.cancel()

	@change_settings("Accounts Settings", {"use_legacy_controller_for_pcv": 1})
	def test_move_account_with_closed_entries_that_net_to_zero(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
		from erpnext.accounts.doctype.period_closing_voucher.test_period_closing_voucher import (
			create_company,
			create_cost_center,
		)

		company = create_company()
		cost_center = create_cost_center("Test Cost Center 1")
		ledger = create_account(
			account_name="Zero Balance Ledger", parent_account="Current Assets - TPC", company=company
		)
		for debit_account, credit_account in ((ledger, "Cash - TPC"), ("Cash - TPC", ledger)):
			make_journal_entry(
				debit_account, credit_account, 500, cost_center, "2021-03-15", company=company, submit=True
			)
		closing_voucher = make_period_closing_voucher(company, "2021-12-31", cost_center)

		account = frappe.get_doc("Account", ledger)
		account.parent_account = "Indirect Income - TPC"
		account.save()
		self.assertEqual(frappe.db.get_value("Account", ledger, "report_type"), "Profit and Loss")
		closing_voucher.cancel()

	@change_settings("Accounts Settings", {"use_legacy_controller_for_pcv": 1})
	def test_move_account_while_period_closing_failed(self):
		from erpnext.accounts.doctype.period_closing_voucher.test_period_closing_voucher import (
			create_company,
			create_cost_center,
		)

		company = create_company()
		cost_center = create_cost_center("Test Cost Center 1")
		ledger = create_account(
			account_name="Failed Closing Ledger", parent_account="Current Assets - TPC", company=company
		)
		closing_voucher = make_period_closing_voucher(company, "2021-12-31", cost_center)
		closing_voucher.db_set("gle_processing_status", "Failed")

		account = frappe.get_doc("Account", ledger)
		account.parent_account = "Indirect Income - TPC"
		self.assertRaisesRegex(frappe.ValidationError, "GL Entry Processing Status", account.save)
		closing_voucher.db_set("gle_processing_status", "Completed")
		closing_voucher.cancel()

	def test_company_of_account_cannot_be_changed(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		ledger = create_account(
			account_name="Company Change Ledger",
			parent_account="Current Assets - _TC",
			company="_Test Company",
		)
		make_journal_entry(ledger, "Cash - _TC", 300, submit=True)

		account = frappe.get_doc("Account", ledger)
		account.company = "_Test Company 1"
		account.parent_account = "Current Assets - _TC1"
		self.assertRaises(frappe.CannotChangeConstantError, account.save)

	def test_merge_ledgers_with_different_account_type(self):
		company = "_Test Company"
		receivable = create_account(
			account_name="Merge Receivable",
			parent_account="Accounts Receivable - _TC",
			company=company,
			account_type="Receivable",
		)
		deposit = create_account(
			account_name="Merge Deposit", parent_account="Current Assets - _TC", company=company
		)

		self.assertRaises(InvalidAccountMergeError, merge_account, receivable, deposit)
		self.assertTrue(frappe.db.exists("Account", receivable))

	def test_child_company_account_rename_from_request_ignores_from_descendant(self):
		frappe.local.flags.pop("ignore_root_company_validation", None)

		acc = frappe.new_doc("Account")
		acc.account_name = "Test Request Rename Account"
		acc.parent_account = "Temporary Accounts - _TC3"
		acc.company = "_Test Company 3"
		acc.insert()

		child_account = frappe.db.get_value(
			"Account", {"account_name": "Test Request Rename Account", "company": "_Test Company 4"}
		)
		self.assertRaises(
			frappe.ValidationError,
			frappe.call,
			update_account_number,
			name=child_account,
			account_name="Local Name",
			from_descendant=1,
		)
		self.assertTrue(frappe.db.exists("Account", child_account))

	def test_update_account_number_with_deprecated_from_descendant(self):
		account = create_account(
			account_name="Deprecated Argument Account",
			parent_account="Current Assets - _TC",
			company="_Test Company",
		)

		with self.assertWarns(Warning):
			new_name = update_account_number(account, "Deprecated Argument Renamed", from_descendant=True)

		self.assertEqual(new_name, "Deprecated Argument Renamed - _TC")

	def test_parent_company_account_checks_run_before_child_company_rename(self):
		frappe.local.flags.pop("ignore_root_company_validation", None)

		number_holder = frappe.new_doc("Account")
		number_holder.account_name = "Test Number Holder Account"
		number_holder.account_number = "8800"
		number_holder.parent_account = "Temporary Accounts - _TC3"
		number_holder.company = "_Test Company 3"
		number_holder.flags.ignore_root_company_validation = True
		number_holder.insert()

		account = frappe.new_doc("Account")
		account.account_name = "Test Rename Order Account"
		account.parent_account = "Temporary Accounts - _TC3"
		account.company = "_Test Company 3"
		account.insert()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"already used",
			update_account_number,
			account.name,
			"Test Rename Order Account",
			"8800",
		)
		self.assertFalse(
			frappe.db.exists("Account", {"account_number": "8800", "company": "_Test Company 4"})
		)

	def test_update_account_number_with_spaces(self):
		company = "_Test Company"
		owner = create_account(
			account_name="Number Owner", parent_account="Current Assets - _TC", company=company
		)
		owner = update_account_number(owner, "Number Owner", "9627011")
		other = create_account(
			account_name="Number Taker", parent_account="Current Assets - _TC", company=company
		)

		self.assertRaises(frappe.ValidationError, update_account_number, other, "Number Taker", " 9627011")
		self.assertRaises(frappe.ValidationError, update_account_number, other, "   ")
		self.assertEqual(frappe.get_all("Account", {"account_number": "9627011"}, pluck="name"), [owner])
		self.assertEqual(frappe.db.get_value("Account", other, "account_name"), "Number Taker")

	def test_freeze_account_without_frozen_entries_role(self):
		with change_settings("Accounts Settings", {"frozen_accounts_modifier": None}):
			account = frappe.get_doc("Account", "Cash - _TC")
			account.run_method("onload")
			self.assertFalse((account.get_onload() or {}).get("can_freeze_account"))

		with change_settings("Accounts Settings", {"frozen_accounts_modifier": "Accounts Manager"}):
			account = frappe.get_doc("Account", "Cash - _TC")
			account.run_method("onload")
			self.assertTrue(account.get_onload().get("can_freeze_account"))

	def test_merge_into_account_with_balance_must_be(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		company = "_Test Company"
		source = create_account(
			account_name="Merge Debit Source", parent_account="Current Assets - _TC", company=company
		)
		target = create_account(
			account_name="Merge Credit Target", parent_account="Current Assets - _TC", company=company
		)
		frappe.db.set_value("Account", target, "balance_must_be", "Credit")
		make_journal_entry(source, "Cash - _TC", 100, submit=True)

		self.assertRaises(InvalidAccountMergeError, merge_account, source, target)
		self.assertTrue(frappe.db.exists("Account", source))

		frappe.db.set_value("Account", target, "balance_must_be", "Debit")
		merge_account(source, target)
		self.assertFalse(frappe.db.exists("Account", source))


def _make_test_records(verbose=None):
	from frappe.test_runner import make_test_objects

	accounts = [
		# [account_name, parent_account, is_group]
		["_Test Bank", "Bank Accounts", 0, "Bank", None],
		["_Test Bank USD", "Bank Accounts", 0, "Bank", "USD"],
		["_Test Bank EUR", "Bank Accounts", 0, "Bank", "EUR"],
		["_Test Cash", "Cash In Hand", 0, "Cash", None],
		["_Test Account Stock Expenses", "Direct Expenses", 1, None, None],
		["_Test Account Shipping Charges", "_Test Account Stock Expenses", 0, "Chargeable", None],
		["_Test Account Customs Duty", "_Test Account Stock Expenses", 0, "Tax", None],
		["_Test Account Insurance Charges", "_Test Account Stock Expenses", 0, "Chargeable", None],
		["_Test Account Stock Adjustment", "_Test Account Stock Expenses", 0, "Stock Adjustment", None],
		["_Test Employee Advance", "Current Liabilities", 0, None, None],
		["_Test Account Tax Assets", "Current Assets", 1, None, None],
		["_Test Account VAT", "_Test Account Tax Assets", 0, "Tax", None],
		["_Test Account Service Tax", "_Test Account Tax Assets", 0, "Tax", None],
		["_Test Account Reserves and Surplus", "Current Liabilities", 0, None, None],
		["_Test Account Cost for Goods Sold", "Expenses", 0, None, None],
		["_Test Account Excise Duty", "_Test Account Tax Assets", 0, "Tax", None],
		["_Test Account Education Cess", "_Test Account Tax Assets", 0, "Tax", None],
		["_Test Account S&H Education Cess", "_Test Account Tax Assets", 0, "Tax", None],
		["_Test Account CST", "Direct Expenses", 0, "Tax", None],
		["_Test Account Discount", "Direct Expenses", 0, None, None],
		["_Test Write Off", "Indirect Expenses", 0, None, None],
		["_Test Exchange Gain/Loss", "Indirect Expenses", 0, None, None],
		["_Test Account Sales", "Direct Income", 0, None, None],
		# related to Account Inventory Integration
		["_Test Account Stock In Hand", "Current Assets", 0, None, None],
		# fixed asset depreciation
		["_Test Fixed Asset", "Current Assets", 0, "Fixed Asset", None],
		["_Test Accumulated Depreciations", "Current Assets", 0, "Accumulated Depreciation", None],
		["_Test Depreciations", "Expenses", 0, "Depreciation", None],
		["_Test Gain/Loss on Asset Disposal", "Expenses", 0, None, None],
		# Receivable / Payable Account
		["_Test Receivable", "Current Assets", 0, "Receivable", None],
		["_Test Payable", "Current Liabilities", 0, "Payable", None],
		["_Test Receivable USD", "Current Assets", 0, "Receivable", "USD"],
		["_Test Payable USD", "Current Liabilities", 0, "Payable", "USD"],
	]

	for company, abbr in [
		["_Test Company", "_TC"],
		["_Test Company 1", "_TC1"],
		["_Test Company with perpetual inventory", "TCP1"],
	]:
		test_objects = make_test_objects(
			"Account",
			[
				{
					"doctype": "Account",
					"account_name": account_name,
					"parent_account": parent_account + " - " + abbr,
					"company": company,
					"is_group": is_group,
					"account_type": account_type,
					"account_currency": currency,
				}
				for account_name, parent_account, is_group, account_type, currency in accounts
			],
		)

	return test_objects


def get_inventory_account(company, warehouse=None):
	account = None
	if warehouse:
		account = get_warehouse_account(frappe.get_doc("Warehouse", warehouse))
	else:
		account = get_company_default_inventory_account(company)

	return account


def create_account(**kwargs):
	account = frappe.db.get_value(
		"Account", filters={"account_name": kwargs.get("account_name"), "company": kwargs.get("company")}
	)
	if account:
		account = frappe.get_doc("Account", account)
		account.update(
			dict(
				is_group=kwargs.get("is_group", 0),
				parent_account=kwargs.get("parent_account"),
			)
		)
		account.save()
		return account.name
	else:
		account = frappe.get_doc(
			dict(
				doctype="Account",
				is_group=kwargs.get("is_group", 0),
				account_name=kwargs.get("account_name"),
				account_type=kwargs.get("account_type"),
				parent_account=kwargs.get("parent_account"),
				company=kwargs.get("company"),
				account_currency=kwargs.get("account_currency"),
			)
		)

		account.save()
		return account.name


def make_period_closing_voucher(company, period_end_date, cost_center):
	from erpnext.accounts.doctype.period_closing_voucher.test_period_closing_voucher import (
		create_account as create_closing_account,
	)
	from erpnext.accounts.utils import get_fiscal_year

	fiscal_year, start_date, end_date = get_fiscal_year(period_end_date, company=company)
	return frappe.get_doc(
		{
			"doctype": "Period Closing Voucher",
			"transaction_date": period_end_date,
			"period_start_date": start_date,
			"period_end_date": end_date,
			"company": company,
			"fiscal_year": fiscal_year,
			"cost_center": cost_center,
			"closing_account_head": create_closing_account(),
			"remarks": "test",
		}
	).submit()
