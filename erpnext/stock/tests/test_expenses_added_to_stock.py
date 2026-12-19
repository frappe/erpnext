# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe

from erpnext.accounts.default_accounts import (
	EXPENSES_ADDED_TO_STOCK,
	EXPENSES_ADDED_TO_STOCK_CONTRA,
	PURCHASE_EXPENSE,
	PURCHASE_EXPENSE_CONTRA,
	set_default_account,
)
from erpnext.accounts.doctype.account.test_account import create_account
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite

COMPANY = "_Test Company with perpetual inventory"
WAREHOUSE = "Stores - TCP1"


class TestExpensesAddedToStock(ERPNextTestSuite):
	def setUp(self):
		self.eats_account = create_account(
			account_name="Expenses Added To Stock",
			parent_account="Expenses - TCP1",
			company=COMPANY,
		)
		self.eats_contra_account = create_account(
			account_name="Expenses Added To Stock Contra",
			parent_account="Expenses - TCP1",
			company=COMPANY,
		)
		self.purchase_expense_account = create_account(
			account_name="Test Purchase Expense EATS",
			parent_account="Expenses - TCP1",
			company=COMPANY,
		)
		self.purchase_expense_contra_account = create_account(
			account_name="Test Purchase Expense Contra EATS",
			parent_account="Expenses - TCP1",
			company=COMPANY,
		)
		set_default_account(COMPANY, EXPENSES_ADDED_TO_STOCK, self.eats_account)
		set_default_account(COMPANY, EXPENSES_ADDED_TO_STOCK_CONTRA, self.eats_contra_account)
		set_default_account(COMPANY, PURCHASE_EXPENSE, self.purchase_expense_account)
		set_default_account(COMPANY, PURCHASE_EXPENSE_CONTRA, self.purchase_expense_contra_account)
		frappe.db.set_single_value("Accounts Settings", "book_stock_expense_gl_entries", 1)
		self.item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name

	def get_gl_balances(self, voucher_type, voucher_no):
		entries = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_type": voucher_type,
				"voucher_no": voucher_no,
				"is_cancelled": 0,
				"account": ("in", [self.eats_account, self.eats_contra_account]),
			},
			fields=["account", "debit", "credit"],
		)

		balances = frappe._dict({self.eats_account: 0.0, self.eats_contra_account: 0.0})
		debits = frappe._dict({self.eats_account: 0.0, self.eats_contra_account: 0.0})
		credits = frappe._dict({self.eats_account: 0.0, self.eats_contra_account: 0.0})
		for entry in entries:
			balances[entry.account] += entry.debit - entry.credit
			debits[entry.account] += entry.debit
			credits[entry.account] += entry.credit

		return balances, debits, credits

	def test_material_receipt_books_expenses_added_to_stock(self):
		se = make_stock_entry(item_code=self.item, to_warehouse=WAREHOUSE, qty=10, rate=100, company=COMPANY)

		_balances, debits, credits = self.get_gl_balances("Stock Entry", se.name)
		self.assertEqual(debits[self.eats_account], 1000)
		self.assertEqual(credits[self.eats_contra_account], 1000)

	def test_material_issue_books_reverse_pair(self):
		make_stock_entry(item_code=self.item, to_warehouse=WAREHOUSE, qty=10, rate=100, company=COMPANY)
		se = make_stock_entry(item_code=self.item, from_warehouse=WAREHOUSE, qty=5, company=COMPANY)

		_balances, debits, credits = self.get_gl_balances("Stock Entry", se.name)
		self.assertEqual(credits[self.eats_account], 500)
		self.assertEqual(debits[self.eats_contra_account], 500)

	def test_material_transfer_books_nothing(self):
		make_stock_entry(item_code=self.item, to_warehouse=WAREHOUSE, qty=10, rate=100, company=COMPANY)
		se = make_stock_entry(
			item_code=self.item,
			from_warehouse=WAREHOUSE,
			to_warehouse="Finished Goods - TCP1",
			qty=5,
			company=COMPANY,
		)

		_balances, debits, credits = self.get_gl_balances("Stock Entry", se.name)
		self.assertEqual(debits[self.eats_account], 0)
		self.assertEqual(credits[self.eats_account], 0)

	def test_stock_reconciliation_books_pair(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		make_stock_entry(item_code=self.item, to_warehouse=WAREHOUSE, qty=10, rate=100, company=COMPANY)
		sr = create_stock_reconciliation(
			item_code=self.item, warehouse=WAREHOUSE, qty=15, rate=100, company=COMPANY
		)

		_balances, debits, credits = self.get_gl_balances("Stock Reconciliation", sr.name)
		self.assertEqual(debits[self.eats_account], 500)
		self.assertEqual(credits[self.eats_contra_account], 500)

	def test_landed_cost_voucher_books_pair(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		pr = make_purchase_receipt(
			company=COMPANY, warehouse=WAREHOUSE, item_code=self.item, qty=10, rate=100
		)

		_balances, debits, credits = self.get_gl_balances("Purchase Receipt", pr.name)
		self.assertEqual(debits[self.eats_account], 0)

		create_landed_cost_voucher("Purchase Receipt", pr.name, COMPANY, charges=200)

		_balances, debits, credits = self.get_gl_balances("Purchase Receipt", pr.name)
		self.assertEqual(debits[self.eats_account], 200)
		self.assertEqual(credits[self.eats_contra_account], 200)

	def test_landed_cost_voucher_books_pair_on_purchase_invoice_with_update_stock(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		pi = make_purchase_invoice(
			company=COMPANY,
			warehouse=WAREHOUSE,
			item_code=self.item,
			qty=10,
			rate=100,
			update_stock=1,
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		create_landed_cost_voucher("Purchase Invoice", pi.name, COMPANY, charges=200)

		_balances, debits, credits = self.get_gl_balances("Purchase Invoice", pi.name)
		self.assertEqual(debits[self.eats_account], 200)
		self.assertEqual(credits[self.eats_contra_account], 200)

		transaction_amounts = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_no": pi.name,
				"is_cancelled": 0,
				"account": ("in", [self.eats_account, self.eats_contra_account]),
			},
			fields=["account", "debit_in_transaction_currency", "credit_in_transaction_currency"],
		)
		self.assertEqual(
			{
				(row.account, row.debit_in_transaction_currency, row.credit_in_transaction_currency)
				for row in transaction_amounts
			},
			{(self.eats_account, 200, 0), (self.eats_contra_account, 0, 200)},
		)

	def test_no_entries_when_feature_disabled(self):
		frappe.db.set_single_value("Accounts Settings", "book_stock_expense_gl_entries", 0)

		se = make_stock_entry(item_code=self.item, to_warehouse=WAREHOUSE, qty=10, rate=100, company=COMPANY)

		_balances, debits, credits = self.get_gl_balances("Stock Entry", se.name)
		self.assertEqual(debits[self.eats_account], 0)
		self.assertEqual(credits[self.eats_contra_account], 0)

	def test_missing_contra_account_raises_when_feature_enabled(self):
		set_default_account(COMPANY, EXPENSES_ADDED_TO_STOCK_CONTRA, None)

		self.assertRaises(
			frappe.ValidationError,
			make_stock_entry,
			item_code=self.item,
			to_warehouse=WAREHOUSE,
			qty=10,
			rate=100,
			company=COMPANY,
		)

	def test_service_item_books_nothing_on_purchase_invoice_with_update_stock(self):
		"""A service item carries no stock value, so booking it produced a GL row with neither a
		debit nor a credit, which GL Entry rejects outright."""
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		service_item = make_item(properties={"is_stock_item": 0}).name

		pi = make_purchase_invoice(
			company=COMPANY,
			warehouse=WAREHOUSE,
			item_code=service_item,
			qty=1,
			rate=500,
			update_stock=1,
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		self.assertEqual(pi.docstatus, 1)

		_balances, debits, credits = self.get_gl_balances("Purchase Invoice", pi.name)
		self.assertEqual(debits[self.eats_account], 0)
		self.assertEqual(credits[self.eats_contra_account], 0)

		booked = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_type": "Purchase Invoice",
				"voucher_no": pi.name,
				"is_cancelled": 0,
				"account": self.purchase_expense_account,
			},
		)
		self.assertFalse(booked)

	def test_opening_stock_entry_books_nothing(self):
		se = make_stock_entry(
			item_code=self.item,
			to_warehouse=WAREHOUSE,
			qty=3,
			rate=100,
			company=COMPANY,
			is_opening="Yes",
			expense_account="Temporary Opening - TCP1",
		)

		_balances, debits, credits = self.get_gl_balances("Stock Entry", se.name)
		self.assertEqual(debits[self.eats_account], 0)
		self.assertEqual(credits[self.eats_contra_account], 0)

	def test_opening_stock_reconciliation_books_nothing(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		sr = create_stock_reconciliation(
			item_code=self.item,
			warehouse=WAREHOUSE,
			qty=4,
			rate=100,
			company=COMPANY,
			purpose="Opening Stock",
			expense_account="Temporary Opening - TCP1",
		)

		_balances, debits, credits = self.get_gl_balances("Stock Reconciliation", sr.name)
		self.assertEqual(debits[self.eats_account], 0)
		self.assertEqual(credits[self.eats_contra_account], 0)
