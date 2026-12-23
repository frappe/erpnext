# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import json
import unittest
from contextlib import contextmanager

import frappe
from frappe.tests.utils import change_settings
from frappe.utils import flt

import erpnext
from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import (
	make_closing_entry_from_opening,
)
from erpnext.accounts.doctype.pos_closing_entry.test_pos_closing_entry import init_user_and_profile
from erpnext.accounts.doctype.pos_invoice.pos_invoice import make_sales_return
from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
from erpnext.accounts.doctype.pos_invoice_merge_log.pos_invoice_merge_log import (
	consolidate_pos_invoices,
)
from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_serial_nos_from_bundle,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry


@contextmanager
def rounding_method(method):
	"""System Settings is also cached on frappe.local, so that copy has to go as well."""
	previous = frappe.db.get_single_value("System Settings", "rounding_method")
	try:
		frappe.db.set_single_value("System Settings", "rounding_method", method)
		frappe.local.system_settings = None
		yield
	finally:
		frappe.db.set_single_value("System Settings", "rounding_method", previous)
		frappe.local.system_settings = None


@contextmanager
def perpetual_inventory(company):
	previous = erpnext.is_perpetual_inventory_enabled(company)
	frappe.local.enable_perpetual_inventory[company] = 1
	try:
		yield
	finally:
		frappe.local.enable_perpetual_inventory[company] = previous


@contextmanager
def pos_session():
	frappe.db.sql("delete from `tabPOS Invoice`")
	try:
		test_user, pos_profile = init_user_and_profile()
		opening_entry = create_opening_entry(pos_profile, test_user.name)
		yield frappe._dict(user=test_user, pos_profile=pos_profile, opening_entry=opening_entry)
	finally:
		frappe.set_user("Administrator")
		frappe.db.sql("delete from `tabPOS Profile`")
		frappe.db.sql("delete from `tabPOS Invoice`")


def close_pos_session(session):
	closing_entry = make_closing_entry_from_opening(session.opening_entry)
	closing_entry.insert().submit()
	session.opening_entry = create_opening_entry(session.pos_profile, session.user.name)
	return closing_entry


def sell_over_the_counter(lines, discount_percentage=0, customer="_Test Customer"):
	item_code, qty, rate = lines[0]
	sale = create_pos_invoice(item_code=item_code, qty=qty, rate=rate, customer=customer, do_not_save=True)
	for item_code, qty, rate in lines[1:]:
		sale.append(
			"items",
			{
				"item_code": item_code,
				"qty": qty,
				"rate": rate,
				"price_list_rate": rate,
				"warehouse": "_Test Warehouse - _TC",
				"income_account": "Sales - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)

	if discount_percentage:
		sale.apply_discount_on = "Net Total"
		sale.additional_discount_percentage = discount_percentage

	sale.run_method("calculate_taxes_and_totals")
	payable = sale.rounded_total or sale.grand_total
	sale.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": payable})
	sale.paid_amount = sale.base_paid_amount = payable
	sale.insert()
	sale.submit()
	return sale


def refund_over_the_counter(sale, qty=None):
	"""Hand back every line of `sale`, `qty` of each when fewer units come back."""
	note = make_sales_return(sale.name)
	if qty is not None:
		for item in note.items:
			item.qty = qty

	note.run_method("calculate_taxes_and_totals")
	refundable = note.rounded_total or note.grand_total
	note.payments[0].amount = refundable
	for spare in note.payments[1:]:
		spare.amount = 0
	note.paid_amount = note.base_paid_amount = refundable
	note.insert()
	note.submit()
	return note


class TestPOSInvoiceMergeLog(unittest.TestCase):
	def test_consolidated_invoice_creation(self):
		frappe.db.sql("delete from `tabPOS Invoice`")

		try:
			test_user, pos_profile = init_user_and_profile()

			pos_inv = create_pos_invoice(rate=300, do_not_submit=1)
			pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 300})
			pos_inv.save()
			pos_inv.submit()

			pos_inv2 = create_pos_invoice(rate=3200, do_not_submit=1)
			pos_inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3200})
			pos_inv2.save()
			pos_inv2.submit()

			mode = frappe.get_doc(
				{
					"doctype": "Mode of Payment",
					"mode_of_payment": "_Test Retired Payment Mode",
					"type": "Cash",
					"enabled": 1,
					"accounts": [{"company": "_Test Company", "default_account": "Cash - _TC"}],
				}
			).insert()
			pos_inv3 = create_pos_invoice(customer="_Test Customer 2", rate=2300, do_not_submit=1)
			pos_inv3.append(
				"payments", {"mode_of_payment": mode.name, "account": "Cash - _TC", "amount": 2300}
			)
			pos_inv3.save()
			pos_inv3.submit()

			mode.enabled = 0
			mode.save()

			consolidate_pos_invoices()

			pos_inv.load_from_db()
			self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv.consolidated_invoice))

			pos_inv3.load_from_db()
			self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv3.consolidated_invoice))

			self.assertFalse(pos_inv.consolidated_invoice == pos_inv3.consolidated_invoice)

			consolidated = frappe.get_doc("Sales Invoice", pos_inv3.consolidated_invoice)
			self.assertEqual(consolidated.docstatus, 1)
			self.assertTrue(any(payment.mode_of_payment == mode.name for payment in consolidated.payments))

		finally:
			frappe.set_user("Administrator")
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	def test_consolidation_preserves_stock_returned_before_resale(self):
		accounts = {
			"default_inventory_account": "Stock In Hand - _TC",
			"stock_adjustment_account": "Stock Adjustment - _TC",
		}
		previous = frappe.db.get_value("Company", "_Test Company", list(accounts), as_dict=True)
		frappe.db.set_value("Company", "_Test Company", accounts)
		item = make_item("_Test POS Returned Stock", {"is_stock_item": 1})
		bin_filters = {"item_code": item.name, "warehouse": "_Test Warehouse - _TC"}

		try:
			for customer in ("_Test Customer", "_Test Customer 2"):
				with (
					self.subTest(customer=customer),
					change_settings("Stock Settings", {"allow_negative_stock": 0}),
					perpetual_inventory("_Test Company"),
				):
					stock_entry = make_stock_entry(
						item_code=item.name,
						qty=2,
						rate=50,
						to_warehouse="_Test Warehouse - _TC",
						expense_account="Stock Adjustment - _TC",
					)

					with pos_session() as session:
						first_sale = sell_over_the_counter([(item.name, 1, 100)], customer=customer)
						second_sale = sell_over_the_counter([(item.name, 1, 100)])
						credit_note = refund_over_the_counter(second_sale)
						last_sale = sell_over_the_counter([(item.name, 1, 100)], customer=customer)

						closing_entry = close_pos_session(session)
						for invoice in (first_sale, second_sale, credit_note, last_sale):
							invoice.reload()
							self.assertTrue(invoice.consolidated_invoice)
						self.assertEqual(
							first_sale.consolidated_invoice == second_sale.consolidated_invoice,
							customer == second_sale.customer,
						)
						self.assertNotEqual(first_sale.consolidated_invoice, last_sale.consolidated_invoice)
						consolidated_return = frappe.get_doc(
							"Sales Invoice", credit_note.consolidated_invoice
						)
						self.assertEqual(consolidated_return.return_against, second_sale.consolidated_invoice)
						self.assertEqual(consolidated_return.posting_time, credit_note.posting_time)
						self.assertEqual(frappe.db.get_value("Bin", bin_filters, "actual_qty"), 0)
						ledger = frappe.get_all(
							"GL Entry",
							filters={
								"voucher_type": "Sales Invoice",
								"voucher_no": [
									"in",
									[
										doc.consolidated_invoice
										for doc in (first_sale, second_sale, credit_note, last_sale)
									],
								],
								"is_cancelled": 0,
							},
							fields=["account", "debit", "credit"],
						)
						self.assertEqual(sum(row.debit - row.credit for row in ledger), 0)
						self.assertEqual(
							sum(row.debit - row.credit for row in ledger if row.account == "Cash - _TC"), 200
						)
						self.assertEqual(
							sum(
								row.debit - row.credit
								for row in ledger
								if row.account == first_sale.items[0].expense_account
							),
							100,
						)
						closing_entry.cancel()
						self.assertEqual(frappe.db.get_value("Bin", bin_filters, "actual_qty"), 2)
						for invoice in (credit_note, last_sale, second_sale, first_sale):
							invoice.reload().cancel()

					stock_entry.cancel()
		finally:
			frappe.db.set_value("Company", "_Test Company", previous)

	def test_consolidated_credit_note_creation(self):
		frappe.db.sql("delete from `tabPOS Invoice`")

		try:
			test_user, pos_profile = init_user_and_profile()

			pos_inv = create_pos_invoice(rate=300, do_not_submit=1)
			pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 300})
			pos_inv.save()
			pos_inv.submit()

			pos_inv2 = create_pos_invoice(rate=3200, do_not_submit=1)
			pos_inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3200})
			pos_inv2.save()
			pos_inv2.submit()

			pos_inv3 = create_pos_invoice(customer="_Test Customer 2", rate=2300, do_not_submit=1)
			pos_inv3.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 2300})
			pos_inv3.save()
			pos_inv3.submit()

			pos_inv_cn = make_sales_return(pos_inv.name)
			pos_inv_cn.set("payments", [])
			pos_inv_cn.append(
				"payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": -100}
			)
			pos_inv_cn.append(
				"payments", {"mode_of_payment": "Bank Draft", "account": "_Test Bank - _TC", "amount": -200}
			)
			pos_inv_cn.paid_amount = -300
			pos_inv_cn.submit()

			consolidate_pos_invoices()

			pos_inv.load_from_db()
			self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv.consolidated_invoice))

			pos_inv3.load_from_db()
			self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv3.consolidated_invoice))

			pos_inv_cn.load_from_db()
			self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv_cn.consolidated_invoice))
			consolidated_credit_note = frappe.get_doc("Sales Invoice", pos_inv_cn.consolidated_invoice)
			self.assertEqual(consolidated_credit_note.is_return, 1)
			self.assertEqual(consolidated_credit_note.payments[0].mode_of_payment, "Cash")
			self.assertEqual(consolidated_credit_note.payments[0].amount, -100)
			self.assertEqual(consolidated_credit_note.payments[1].mode_of_payment, "Bank Draft")
			self.assertEqual(consolidated_credit_note.payments[1].amount, -200)

		finally:
			frappe.set_user("Administrator")
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	def test_consolidated_invoice_item_taxes(self):
		frappe.db.sql("delete from `tabPOS Invoice`")

		try:
			inv = create_pos_invoice(qty=1, rate=100, do_not_save=True)

			inv.append(
				"taxes",
				{
					"account_head": "_Test Account VAT - _TC",
					"charge_type": "On Net Total",
					"cost_center": "_Test Cost Center - _TC",
					"description": "VAT",
					"doctype": "Sales Taxes and Charges",
					"rate": 9,
				},
			)
			inv.insert()
			inv.payments[0].amount = inv.grand_total
			inv.save()
			inv.submit()

			inv2 = create_pos_invoice(qty=1, rate=100, do_not_save=True)
			inv2.get("items")[0].item_code = "_Test Item 2"
			inv2.append(
				"taxes",
				{
					"account_head": "_Test Account VAT - _TC",
					"charge_type": "On Net Total",
					"cost_center": "_Test Cost Center - _TC",
					"description": "VAT",
					"doctype": "Sales Taxes and Charges",
					"rate": 5,
				},
			)
			inv2.insert()
			inv2.payments[0].amount = inv.grand_total
			inv2.save()
			inv2.submit()

			consolidate_pos_invoices()
			inv.load_from_db()

			consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
			item_wise_tax_detail = json.loads(consolidated_invoice.get("taxes")[0].item_wise_tax_detail)

			tax_rate, amount = item_wise_tax_detail.get("_Test Item")
			self.assertEqual(tax_rate, 9)
			self.assertEqual(amount, 9)

			tax_rate2, amount2 = item_wise_tax_detail.get("_Test Item 2")
			self.assertEqual(tax_rate2, 5)
			self.assertEqual(amount2, 5)
		finally:
			frappe.set_user("Administrator")
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	def test_consolidation_round_off_error_1(self):
		"""
		Test round off error in consolidated invoice creation if POS Invoice has inclusive tax
		"""

		frappe.db.sql("delete from `tabPOS Invoice`")

		try:
			make_stock_entry(
				to_warehouse="_Test Warehouse - _TC",
				item_code="_Test Item",
				rate=8000,
				qty=10,
			)

			init_user_and_profile()

			inv = create_pos_invoice(qty=3, rate=10000, do_not_save=True)
			inv.append(
				"taxes",
				{
					"account_head": "_Test Account VAT - _TC",
					"charge_type": "On Net Total",
					"cost_center": "_Test Cost Center - _TC",
					"description": "VAT",
					"doctype": "Sales Taxes and Charges",
					"rate": 7.5,
					"included_in_print_rate": 1,
				},
			)
			inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 30000})
			inv.insert()
			inv.submit()

			inv2 = create_pos_invoice(qty=3, rate=10000, do_not_save=True)
			inv2.append(
				"taxes",
				{
					"account_head": "_Test Account VAT - _TC",
					"charge_type": "On Net Total",
					"cost_center": "_Test Cost Center - _TC",
					"description": "VAT",
					"doctype": "Sales Taxes and Charges",
					"rate": 7.5,
					"included_in_print_rate": 1,
				},
			)
			inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 30000})
			inv2.insert()
			inv2.submit()

			consolidate_pos_invoices()

			inv.load_from_db()
			consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
			self.assertEqual(consolidated_invoice.outstanding_amount, 0)
			self.assertEqual(consolidated_invoice.status, "Paid")

		finally:
			frappe.set_user("Administrator")
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	def test_consolidation_round_off_error_2(self):
		"""
		Test the same case as above but with an Unpaid POS Invoice
		"""
		frappe.db.sql("delete from `tabPOS Invoice`")

		try:
			make_stock_entry(
				to_warehouse="_Test Warehouse - _TC",
				item_code="_Test Item",
				rate=8000,
				qty=10,
			)

			init_user_and_profile()

			inv = create_pos_invoice(qty=6, rate=10000, do_not_save=True)
			inv.append(
				"taxes",
				{
					"account_head": "_Test Account VAT - _TC",
					"charge_type": "On Net Total",
					"cost_center": "_Test Cost Center - _TC",
					"description": "VAT",
					"doctype": "Sales Taxes and Charges",
					"rate": 7.5,
					"included_in_print_rate": 1,
				},
			)
			inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 60000})
			inv.insert()
			inv.submit()

			inv2 = create_pos_invoice(qty=6, rate=10000, do_not_save=True)
			inv2.append(
				"taxes",
				{
					"account_head": "_Test Account VAT - _TC",
					"charge_type": "On Net Total",
					"cost_center": "_Test Cost Center - _TC",
					"description": "VAT",
					"doctype": "Sales Taxes and Charges",
					"rate": 7.5,
					"included_in_print_rate": 1,
				},
			)
			inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 60000})
			inv2.insert()
			inv2.submit()

			inv3 = create_pos_invoice(qty=3, rate=600, do_not_save=True)
			inv3.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 1800})
			inv3.insert()
			inv3.submit()

			consolidate_pos_invoices()

			inv.load_from_db()
			consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
			self.assertNotEqual(consolidated_invoice.outstanding_amount, 800)
			self.assertEqual(consolidated_invoice.status, "Paid")

		finally:
			frappe.set_user("Administrator")
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	@change_settings(
		"System Settings", {"number_format": "#,###.###", "currency_precision": 3, "float_precision": 3}
	)
	@change_settings("Accounts Settings", {"round_row_wise_tax": 0})
	def test_consolidation_round_off_error_3(self):
		frappe.db.sql("delete from `tabPOS Invoice`")

		try:
			make_stock_entry(
				to_warehouse="_Test Warehouse - _TC",
				item_code="_Test Item",
				rate=8000,
				qty=10,
			)
			init_user_and_profile()

			item_rates = [69, 59, 29]
			for _i in [1, 2]:
				inv = create_pos_invoice(is_return=1, do_not_save=1)
				inv.items = []
				for rate in item_rates:
					inv.append(
						"items",
						{
							"item_code": "_Test Item",
							"warehouse": "_Test Warehouse - _TC",
							"qty": -1,
							"rate": rate,
							"income_account": "Sales - _TC",
							"expense_account": "Cost of Goods Sold - _TC",
							"cost_center": "_Test Cost Center - _TC",
						},
					)
				inv.append(
					"taxes",
					{
						"account_head": "_Test Account VAT - _TC",
						"charge_type": "On Net Total",
						"cost_center": "_Test Cost Center - _TC",
						"description": "VAT",
						"doctype": "Sales Taxes and Charges",
						"rate": 15,
						"included_in_print_rate": 1,
					},
				)
				inv.payments = []
				inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": -157})
				inv.paid_amount = -157
				inv.save()
				inv.submit()
				self.assertEqual(inv.net_total, -136.522)
				self.assertEqual(inv.total_taxes_and_charges, -20.478)
				self.assertEqual(inv.grand_total, -157)
				self.assertEqual(inv.rounding_adjustment, 0)

			consolidate_pos_invoices()

			inv.load_from_db()
			consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
			self.assertEqual(consolidated_invoice.status, "Return")
			self.assertEqual(consolidated_invoice.net_total, -273.044)
			self.assertEqual(consolidated_invoice.total_taxes_and_charges, -40.956)
			self.assertEqual(consolidated_invoice.grand_total, -314)
			self.assertEqual(consolidated_invoice.rounding_adjustment, 0)
			self.assertEqual(consolidated_invoice.outstanding_amount, 0)

		finally:
			frappe.set_user("Administrator")
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	def test_consolidation_rounding_adjustment(self):
		"""
		Test if the rounding adjustment is calculated correctly
		"""
		frappe.db.sql("delete from `tabPOS Invoice`")

		try:
			make_stock_entry(
				to_warehouse="_Test Warehouse - _TC",
				item_code="_Test Item",
				rate=8000,
				qty=10,
			)

			init_user_and_profile()

			inv = create_pos_invoice(qty=1, rate=69.5, do_not_save=True)
			inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 70})
			inv.insert()
			inv.submit()

			inv2 = create_pos_invoice(qty=1, rate=59.5, do_not_save=True)
			inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 60})
			inv2.insert()
			inv2.submit()

			consolidate_pos_invoices()

			inv.load_from_db()
			consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
			self.assertEqual(consolidated_invoice.rounding_adjustment, 1)

		finally:
			frappe.set_user("Administrator")
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	def test_serial_no_case_1(self):
		"""
		Create a POS Invoice with serial no
		Create a Return Invoice with serial no
		Create a POS Invoice with serial no again
		Consolidate the invoices

		The first POS Invoice should be consolidated with a separate single Merge Log
		The second and third POS Invoice should be consolidated with a single Merge Log
		"""

		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		frappe.db.sql("delete from `tabPOS Invoice`")

		try:
			se = make_serialized_item()
			serial_no = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)[0]

			init_user_and_profile()

			pos_inv = create_pos_invoice(
				item_code="_Test Serialized Item With Series",
				serial_no=[serial_no],
				qty=1,
				rate=100,
				do_not_submit=1,
			)
			pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
			pos_inv.save()
			pos_inv.submit()

			pos_inv_cn = make_sales_return(pos_inv.name)
			pos_inv_cn.paid_amount = -100
			pos_inv_cn.submit()

			pos_inv2 = create_pos_invoice(
				item_code="_Test Serialized Item With Series",
				serial_no=[serial_no],
				qty=1,
				rate=100,
				do_not_submit=1,
			)
			pos_inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
			pos_inv2.save()
			pos_inv2.submit()

			consolidate_pos_invoices()

			pos_inv.load_from_db()
			pos_inv2.load_from_db()

			self.assertNotEqual(pos_inv.consolidated_invoice, pos_inv2.consolidated_invoice)

		finally:
			frappe.set_user("Administrator")
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	def test_separate_consolidated_invoice_for_different_accounting_dimensions(self):
		"""
		Creating 3 POS Invoices where first POS Invoice has different Cost Center than the other two.
		Consolidate the Invoices.
		Check whether the first POS Invoice is consolidated with a separate Sales Invoice than the other two.
		Check whether the second and third POS Invoice are consolidated with the same Sales Invoice.
		"""
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center

		frappe.db.sql("delete from `tabPOS Invoice`")

		create_cost_center(cost_center_name="_Test POS Cost Center 1", is_group=0)
		create_cost_center(cost_center_name="_Test POS Cost Center 2", is_group=0)

		try:
			test_user, pos_profile = init_user_and_profile()

			pos_inv = create_pos_invoice(rate=300, do_not_submit=1)
			pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 300})
			pos_inv.cost_center = "_Test POS Cost Center 1 - _TC"
			pos_inv.save()
			pos_inv.submit()

			pos_inv2 = create_pos_invoice(rate=3200, do_not_submit=1)
			pos_inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3200})
			pos_inv.cost_center = "_Test POS Cost Center 2 - _TC"
			pos_inv2.save()
			pos_inv2.submit()

			pos_inv3 = create_pos_invoice(rate=2300, do_not_submit=1)
			pos_inv3.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 2300})
			pos_inv.cost_center = "_Test POS Cost Center 2 - _TC"
			pos_inv3.save()
			pos_inv3.submit()

			consolidate_pos_invoices()

			pos_inv.load_from_db()
			self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv.consolidated_invoice))

			pos_inv2.load_from_db()
			self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv2.consolidated_invoice))

			self.assertFalse(pos_inv.consolidated_invoice == pos_inv3.consolidated_invoice)

			pos_inv3.load_from_db()
			self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv3.consolidated_invoice))

			self.assertTrue(pos_inv2.consolidated_invoice == pos_inv3.consolidated_invoice)

		finally:
			frappe.set_user("Administrator")
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_consolidating_returns_priced_off_a_rounded_invoice_discount(self):
		"""A return works out its own share of an invoice-level discount, so rounding can leave
		it a minor unit above the sale's, and validate_returned_items then refuses it.

		Every shape that reaches a consolidated credit note goes through one consolidation:
		a split landing on a half minor unit, the same item on two rows so the rows can only
		be paired through sales_invoice_item, fewer units coming back than went out, and — as
		a control — a sale with no invoice-level discount to split at all.
		"""
		frappe.db.sql("delete from `tabPOS Invoice`")

		try:
			for item_code in ("_Test Item", "_Test Item 2"):
				make_stock_entry(to_warehouse="_Test Warehouse - _TC", item_code=item_code, rate=100, qty=40)
			init_user_and_profile()

			with rounding_method("Banker's Rounding (legacy)"):
				tied = sell_over_the_counter(
					[("_Test Item", 1, 42.86), ("_Test Item 2", 1, 57.14)], discount_percentage=25
				)
				repeated = sell_over_the_counter(
					[("_Test Item", 1, 42.86), ("_Test Item", 1, 57.14)], discount_percentage=25
				)
				oversold = sell_over_the_counter(
					[("_Test Item", 3, 42.86), ("_Test Item 2", 3, 57.14)], discount_percentage=25
				)
				undiscounted = sell_over_the_counter([("_Test Item", 1, 42.86), ("_Test Item 2", 1, 57.14)])

				# the sale and the return really do round the split apart
				self.assertEqual(
					{item.item_code: item.net_rate for item in tied.items},
					{"_Test Item": 32.15, "_Test Item 2": 42.85},
				)
				returns = [
					refund_over_the_counter(tied),
					refund_over_the_counter(repeated),
					refund_over_the_counter(oversold, qty=-1),
					refund_over_the_counter(undiscounted),
				]
				self.assertEqual(
					{item.item_code: item.net_rate for item in returns[0].items},
					{"_Test Item": 32.14, "_Test Item 2": 42.86},
				)

				consolidate_pos_invoices()

			for pos_invoice in [tied, repeated, oversold, undiscounted, *returns]:
				pos_invoice.load_from_db()
				self.assertTrue(
					frappe.db.exists("Sales Invoice", pos_invoice.consolidated_invoice),
					f"{pos_invoice.name} was not consolidated",
				)
				self.assertEqual(
					frappe.db.get_value(
						"Sales Invoice", pos_invoice.consolidated_invoice, "outstanding_amount"
					),
					0,
				)

			for note in returns:
				# no returned row may be priced above the row it reverses
				for row in frappe.get_all(
					"Sales Invoice Item",
					filters={"parent": note.consolidated_invoice},
					fields=["item_code", "rate", "sales_invoice_item"],
				):
					self.assertTrue(row.sales_invoice_item, f"{row.item_code} lost its link to the sale")
					sold_rate = frappe.db.get_value("Sales Invoice Item", row.sales_invoice_item, "rate")
					self.assertLessEqual(row.rate, sold_rate)

			# returns for one customer land on a single credit note, which still adds up to
			# everything handed back over the counter
			refunded = {}
			for note in returns:
				refunded[note.consolidated_invoice] = refunded.get(note.consolidated_invoice, 0) + flt(
					note.grand_total
				)
			for consolidated_name, handed_back in refunded.items():
				self.assertEqual(
					flt(frappe.db.get_value("Sales Invoice", consolidated_name, "grand_total"), 2),
					flt(handed_back, 2),
				)

		finally:
			frappe.set_user("Administrator")
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	def test_consolidating_standalone_return_without_stock_history(self):
		from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry

		frappe.db.sql("delete from `tabPOS Invoice`")
		inventory_account = frappe.db.get_value("Company", "_Test Company", "default_inventory_account")

		try:
			frappe.db.set_value(
				"Company", "_Test Company", "default_inventory_account", "Stock In Hand - _TC"
			)
			item_code = make_item("_Test Standalone POS Return Item", {"is_stock_item": 1}).name
			test_user, pos_profile = init_user_and_profile()
			create_opening_entry(pos_profile, test_user.name)
			pos_return = create_pos_invoice(item_code=item_code, qty=-1, rate=100, is_return=1, do_not_save=1)
			pos_return.append(
				"payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": -100}
			)
			pos_return.paid_amount = pos_return.base_paid_amount = -100

			with perpetual_inventory("_Test Company"):
				self.assertRaises(frappe.ValidationError, pos_return.insert)

				pos_return.items[0].incoming_rate = 80
				pos_return.insert().submit()
				consolidate_pos_invoices()

			pos_return.load_from_db()
			credit_note = frappe.get_doc("Sales Invoice", pos_return.consolidated_invoice)
			self.assertEqual(credit_note.items[0].incoming_rate, 80)

		finally:
			frappe.set_user("Administrator")
			frappe.db.set_value("Company", "_Test Company", "default_inventory_account", inventory_account)
			frappe.db.sql("delete from `tabPOS Profile`")
			frappe.db.sql("delete from `tabPOS Invoice`")

	def test_cancel_cancels_every_consolidated_credit_note(self):
		with pos_session() as session:
			first_sale = sell_over_the_counter([("_Test Item", 2, 500)])
			close_pos_session(session)

			second_sale = sell_over_the_counter([("_Test Item", 2, 500)])
			close_pos_session(session)

			refund_over_the_counter(first_sale, qty=-1)
			refund_over_the_counter(second_sale, qty=-1)
			closing_entry = close_pos_session(session)

			consolidated_invoices = [
				frappe.db.get_value("POS Invoice", sale.name, "consolidated_invoice")
				for sale in (first_sale, second_sale)
			]
			credit_notes = frappe.get_all(
				"Sales Invoice",
				filters={"is_return": 1, "return_against": ["in", consolidated_invoices]},
				pluck="name",
			)
			self.assertEqual(len(credit_notes), 2)

			closing_entry.reload()
			closing_entry.cancel()

			for credit_note in credit_notes:
				self.assertEqual(frappe.db.get_value("Sales Invoice", credit_note, "docstatus"), 2)

	def test_every_consolidated_credit_note_needs_the_closing_entry_cancelled(self):
		with pos_session() as session:
			first_sale = sell_over_the_counter([("_Test Item", 2, 500)])
			close_pos_session(session)

			second_sale = sell_over_the_counter([("_Test Item", 2, 500)])
			close_pos_session(session)

			refunds = [refund_over_the_counter(sale, qty=-1) for sale in (first_sale, second_sale)]
			close_pos_session(session)

			for refund in refunds:
				credit_note = frappe.get_doc(
					"Sales Invoice", frappe.db.get_value("POS Invoice", refund.name, "consolidated_invoice")
				)
				self.assertRaisesRegex(
					frappe.ValidationError, "you need to cancel the POS Closing Entry", credit_note.cancel
				)

	def test_change_on_one_sale_is_not_netted_against_another_sale(self):
		with pos_session() as session:
			session.pos_profile.allow_partial_payment = 1
			session.pos_profile.save()

			overpaid_sale = create_pos_invoice(
				pos_profile=session.pos_profile.name, rate=900, do_not_submit=1
			)
			overpaid_sale.append(
				"payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 1000}
			)
			overpaid_sale.save().submit()
			self.assertEqual(overpaid_sale.change_amount, 100)

			underpaid_sale = create_pos_invoice(
				pos_profile=session.pos_profile.name, rate=500, do_not_submit=1
			)
			underpaid_sale.append(
				"payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100}
			)
			underpaid_sale.save().submit()

			close_pos_session(session)

			consolidated_invoice = frappe.get_doc(
				"Sales Invoice",
				frappe.db.get_value("POS Invoice", overpaid_sale.name, "consolidated_invoice"),
			)
			self.assertEqual(consolidated_invoice.grand_total, 1400)
			self.assertEqual(consolidated_invoice.change_amount, 100)
			self.assertEqual(consolidated_invoice.outstanding_amount, 400)

			cash_entries = frappe.get_all(
				"GL Entry",
				filters={"voucher_no": consolidated_invoice.name, "account": "Cash - _TC", "is_cancelled": 0},
				fields=["debit", "credit"],
			)
			self.assertEqual(sum(entry.debit - entry.credit for entry in cash_entries), 1000)
			self.assertEqual(
				sum(
					frappe.get_all(
						"Payment Ledger Entry",
						filters={"against_voucher_no": consolidated_invoice.name, "delinked": 0},
						pluck="amount",
					)
				),
				400,
			)

	def test_consolidated_invoice_keeps_pos_invoice_write_off(self):
		with pos_session() as session:
			session.pos_profile.allow_partial_payment = 1
			session.pos_profile.save()

			sales = []
			for _ in range(2):
				sale = create_pos_invoice(pos_profile=session.pos_profile.name, rate=1000, do_not_submit=1)
				sale.write_off_amount = 10
				sale.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 990})
				sale.save().submit()
				sales.append(sale)

			close_pos_session(session)

			consolidated_invoice = frappe.get_doc(
				"Sales Invoice", frappe.db.get_value("POS Invoice", sales[0].name, "consolidated_invoice")
			)
			self.assertEqual(consolidated_invoice.write_off_amount, 20)
			self.assertEqual(consolidated_invoice.outstanding_amount, 0)
			self.assertEqual(consolidated_invoice.status, "Paid")
			self.assertEqual(
				frappe.get_all(
					"GL Entry",
					filters={
						"voucher_no": consolidated_invoice.name,
						"account": "_Test Write Off - _TC",
						"is_cancelled": 0,
					},
					pluck="debit",
				),
				[20],
			)

	def test_write_off_flag_of_last_pos_invoice_does_not_write_off_other_sales(self):
		with pos_session() as session:
			session.pos_profile.allow_partial_payment = 1
			session.pos_profile.save()

			part_paid_sale = create_pos_invoice(
				pos_profile=session.pos_profile.name, rate=100, do_not_submit=1
			)
			part_paid_sale.append(
				"payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 50}
			)
			part_paid_sale.save().submit()

			written_off_sale = create_pos_invoice(
				pos_profile=session.pos_profile.name, rate=100, do_not_submit=1
			)
			# the POS form sets the write-off from the flag
			written_off_sale.write_off_outstanding_amount_automatically = 1
			written_off_sale.write_off_amount = 0.5
			written_off_sale.append(
				"payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 99.5}
			)
			written_off_sale.save().submit()

			close_pos_session(session)

			consolidated_invoice = frappe.get_doc(
				"Sales Invoice",
				frappe.db.get_value("POS Invoice", part_paid_sale.name, "consolidated_invoice"),
			)
			self.assertEqual(consolidated_invoice.write_off_outstanding_amount_automatically, 0)
			self.assertEqual(consolidated_invoice.write_off_amount, 0.5)
			self.assertEqual(consolidated_invoice.outstanding_amount, 50)
			self.assertEqual(
				frappe.get_all(
					"GL Entry",
					filters={
						"voucher_no": consolidated_invoice.name,
						"account": "_Test Write Off - _TC",
						"is_cancelled": 0,
					},
					pluck="debit",
				),
				[0.5],
			)

	def test_customer_group_merge_refuses_invoice_of_customer_outside_group(self):
		with pos_session():
			sale = create_pos_invoice(rate=700, do_not_submit=1)
			sale.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 700})
			sale.save().submit()

			merge_log = frappe.get_doc(
				{
					"doctype": "POS Invoice Merge Log",
					"company": "_Test Company",
					"posting_date": frappe.utils.nowdate(),
					"posting_time": frappe.utils.nowtime(),
					"merge_invoices_based_on": "Customer Group",
					"customer": "_Test Customer 2",
					"pos_invoices": [{"pos_invoice": sale.name}],
				}
			)
			with change_settings("Selling Settings", {"customer_group": None}):
				self.assertRaisesRegex(
					frappe.ValidationError, "Customer Group is mandatory", merge_log.insert
				)

			merge_log.customer_group = "_Test Customer Group 1"
			self.assertRaisesRegex(frappe.ValidationError, "is not in Customer Group", merge_log.insert)

			merge_log.customer_group = "All Customer Groups"
			merge_log.insert()

	def test_copy_of_consolidated_invoice_computes_its_own_change_amount(self):
		with pos_session() as session:
			sale = create_pos_invoice(rate=900, do_not_submit=1)
			sale.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 1000})
			sale.save().submit()
			close_pos_session(session)

			consolidated_invoice = frappe.get_doc(
				"Sales Invoice", frappe.db.get_value("POS Invoice", sale.name, "consolidated_invoice")
			)
			self.assertEqual(consolidated_invoice.change_amount, 100)

			copied_invoice = frappe.copy_doc(consolidated_invoice)
			copied_invoice.change_amount = copied_invoice.base_change_amount = 0
			copied_invoice.calculate_taxes_and_totals()
			self.assertEqual(copied_invoice.change_amount, 100)
