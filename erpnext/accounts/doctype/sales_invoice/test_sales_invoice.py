# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import copy
import json
from itertools import product
from unittest.mock import patch

import frappe
from frappe import qb
from frappe.core.doctype.user_permission.test_user_permission import create_user
from frappe.model.dynamic_links import get_dynamic_link_map
from frappe.utils import add_days, add_to_date, cint, flt, format_date, getdate, nowdate, today

import erpnext
from erpnext.accounts.default_accounts import (
	ADVANCE_RECEIVED,
	ASSET_DISPOSAL,
	INVENTORY,
	ROUND_OFF,
	ROUND_OFF_FOR_OPENING,
	STOCK_RECEIVED_BUT_NOT_BILLED,
	UNREALIZED_PROFIT_LOSS,
	get_default_account,
	set_default_account,
)
from erpnext.accounts.deferred_revenue import (
	book_deferred_income_or_expense,
	get_already_booked_amount,
	get_deferred_revenue_returns,
)
from erpnext.accounts.doctype.account.test_account import create_account, get_inventory_account
from erpnext.accounts.doctype.mode_of_payment.test_mode_of_payment import (
	set_default_account_for_mode_of_payment,
)
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.pos_profile.test_pos_profile import make_pos_profile
from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import WarehouseMissingError
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import (
	unlink_payment_on_cancel_of_invoice,
)
from erpnext.accounts.doctype.sales_invoice.mapper import make_inter_company_transaction
from erpnext.accounts.doctype.sales_invoice.services.fixed_assets import FixedAssetService
from erpnext.accounts.doctype.sales_invoice.services.gl_composer import SalesInvoiceGLComposer
from erpnext.accounts.doctype.sales_invoice.services.pos import (
	POSService,
	get_all_mode_of_payments,
	get_mode_of_payment_info,
	get_mode_of_payments_info,
)
from erpnext.accounts.report.payment_period_based_on_invoice_date.payment_period_based_on_invoice_date import (
	get_paid_invoice_entries,
)
from erpnext.accounts.report.sales_register.sales_register import execute as sales_register
from erpnext.accounts.utils import PaymentEntryUnlinkError
from erpnext.assets.doctype.asset.depreciation import post_depreciation_entries
from erpnext.assets.doctype.asset.test_asset import create_asset
from erpnext.assets.doctype.asset_depreciation_schedule.asset_depreciation_schedule import (
	get_depr_schedule,
)
from erpnext.controllers.accounts_controller import InvalidQtyError, update_invoice_status
from erpnext.controllers.sales_and_purchase_return import make_return_doc
from erpnext.controllers.status_updater import OverAllowanceError
from erpnext.controllers.taxes_and_totals import get_itemised_tax_breakup_data
from erpnext.exceptions import InvalidAccountCurrency, InvalidCurrency
from erpnext.selling.doctype.customer.test_customer import get_customer_dict
from erpnext.stock.doctype.delivery_note.mapper import make_sales_invoice
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.stock_entry.test_stock_entry import (
	get_qty_after_transaction,
	make_stock_entry,
)
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.stock.get_item_details import get_item_tax_map
from erpnext.stock.utils import _get_incoming_rate, get_stock_balance
from erpnext.tests.utils import ERPNextTestSuite


class TestSalesInvoice(ERPNextTestSuite):
	def setUp(self):
		self.load_test_records("Journal Entry")
		self.load_test_records("Stock Entry")
		self.load_test_records("Sales Invoice")
		unlink_payment_on_cancel_of_invoice()

		from erpnext.stock.doctype.stock_ledger_entry.test_stock_ledger_entry import create_items

		create_items(["_Test Internal Transfer Item"], uoms=[{"uom": "Box", "conversion_factor": 10}])
		create_internal_parties()
		setup_accounts()
		mode_of_payment = frappe.get_doc("Mode of Payment", "Bank Draft")
		set_default_account_for_mode_of_payment(mode_of_payment, "_Test Company", "_Test Bank - _TC")
		set_default_account_for_mode_of_payment(
			mode_of_payment, "_Test Company with perpetual inventory", "_Test Bank - TCP1"
		)
		for company in frappe.get_all("Company", pluck="name"):
			frappe.db.set_value("Company", company, "accounts_frozen_till_date", None)
		frappe.db.set_single_value("Selling Settings", "validate_selling_price", 0)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"maintain_same_internal_transaction_rate": 1, "maintain_same_rate_action": "Stop"},
	)
	def test_invalid_rate_without_override(self):
		from frappe import ValidationError

		from erpnext.accounts.doctype.sales_invoice.mapper import make_inter_company_purchase_invoice

		si = create_sales_invoice(
			customer="_Test Internal Customer 3", company="_Test Company", is_internal_customer=1, rate=100
		)
		pi = make_inter_company_purchase_invoice(si.name)
		pi.items[0].rate = 120

		with self.assertRaises(ValidationError) as e:
			pi.insert()
			pi.submit()
		self.assertIn("Rate must be same", str(e.exception))

	def make(self):
		w = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][0])
		w.is_pos = 0
		w.insert()
		w.submit()
		return w

	def test_sales_invoice_qty(self):
		si = create_sales_invoice(qty=0, do_not_save=True)
		with self.assertRaises(InvalidQtyError):
			si.save()

		# No error with qty=1
		si.items[0].qty = 1
		si.save()
		self.assertEqual(si.items[0].qty, 1)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_negative_rates_for_items": 1})
	def test_sales_invoice_negative_grand_total_still_blocked_with_setting(self):
		"""allow_negative_rates_for_items must not bypass the >=0 guard for a non-return
		invoice, since invoices post to the GL (unlike Sales Order)."""
		si = create_sales_invoice(qty=1, rate=100, do_not_save=True)
		si.append("items", {"item_code": "_Test Item 2", "qty": 1, "rate": -150})
		self.assertRaises(frappe.ValidationError, si.save)

	def test_timestamp_change(self):
		w = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][0])
		w.docstatus = 0
		w.insert()

		w2 = frappe.get_doc(w.doctype, w.name)

		w.save()
		frappe.db.set_value(
			w.doctype,
			w.name,
			"modified",
			add_to_date(w.modified, seconds=1),
			update_modified=False,
		)
		self.assertRaises(frappe.TimestampMismatchError, w2.save)

	def test_sales_invoice_change_naming_series(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][2])
		si.insert()
		si.naming_series = "TEST-"

		self.assertRaises(frappe.CannotChangeConstantError, si.save)

		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][1])
		si.insert()
		si.naming_series = "TEST-"

		self.assertRaises(frappe.CannotChangeConstantError, si.save)

	def test_historical_print_preserves_empty_terms_after_template_disabled(self):
		terms = frappe.get_doc(
			doctype="Terms and Conditions", title="Historical invoice terms", selling=1
		).insert()
		invoice = create_sales_invoice(do_not_save=True)
		invoice.tc_name = terms.name
		invoice.insert()
		invoice.submit()
		terms.disabled = 1
		terms.save()
		invoice.before_print(frappe._dict())
		self.assertFalse(invoice.terms)
		invoice.cancel()
		invoice.before_print(frappe._dict())
		self.assertFalse(invoice.terms)

	def test_add_terms_after_save(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][2])
		si.insert()

		self.assertTrue(si.payment_schedule)
		self.assertEqual(getdate(si.payment_schedule[0].due_date), getdate(si.due_date))

	def test_update_after_submit_with_company_default_terms(self):
		si = create_sales_invoice()
		terms = frappe.get_doc(
			{"doctype": "Terms and Conditions", "title": "_Test Default Selling Terms", "terms": "Terms"}
		).insert()
		frappe.db.set_value("Company", si.company, "default_selling_terms", terms.name)

		si.reload()
		si.run_method("onload")
		self.assertFalse(si.tc_name)
		si.save()

	def test_sales_invoice_calculation_base_currency(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][2])
		si.insert()

		expected_values = {
			"keys": [
				"price_list_rate",
				"discount_percentage",
				"rate",
				"amount",
				"base_price_list_rate",
				"base_rate",
				"base_amount",
			],
			"_Test Item Home Desktop 100": [50, 0, 50, 500, 50, 50, 500],
			"_Test Item Home Desktop 200": [150, 0, 150, 750, 150, 150, 750],
		}

		# check if children are saved
		self.assertEqual(len(si.get("items")), len(expected_values) - 1)

		# check if item values are calculated
		for d in si.get("items"):
			for i, k in enumerate(expected_values["keys"]):
				self.assertEqual(d.get(k), expected_values[d.item_code][i])

		# check net total
		self.assertEqual(si.base_net_total, 1250)
		self.assertEqual(si.net_total, 1250)

		# check tax calculation
		expected_values = {
			"keys": ["tax_amount", "total"],
			"_Test Account Shipping Charges - _TC": [100, 1350],
			"_Test Account Customs Duty - _TC": [125, 1475],
			"_Test Account Excise Duty - _TC": [140, 1615],
			"_Test Account Education Cess - _TC": [2.8, 1617.8],
			"_Test Account S&H Education Cess - _TC": [1.4, 1619.2],
			"_Test Account CST - _TC": [32.38, 1651.58],
			"_Test Account VAT - _TC": [156.25, 1807.83],
			"_Test Account Discount - _TC": [-180.78, 1627.05],
		}

		for d in si.get("taxes"):
			for i, k in enumerate(expected_values["keys"]):
				self.assertEqual(d.get(k), expected_values[d.account_head][i])

		self.assertEqual(si.base_grand_total, 1627.05)
		self.assertEqual(si.grand_total, 1627.05)

	def test_payment_entry_unlink_against_invoice(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][0])
		si.is_pos = 0
		si.insert()
		si.submit()

		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = si.currency
		pe.paid_to_account_currency = si.currency
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 1
		pe.paid_amount = si.outstanding_amount
		pe.insert()
		pe.submit()

		unlink_payment_on_cancel_of_invoice(0)
		si = frappe.get_doc("Sales Invoice", si.name)
		self.assertRaises(frappe.LinkExistsError, si.cancel)
		unlink_payment_on_cancel_of_invoice()

	@ERPNextTestSuite.change_settings("Accounts Settings", {"unlink_payment_on_cancellation_of_invoice": 1})
	def test_payment_entry_unlink_against_standalone_credit_note(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		si1 = create_sales_invoice(rate=1000)
		si2 = create_sales_invoice(rate=300)
		si3 = create_sales_invoice(qty=-1, rate=300, is_return=1)

		pe = get_payment_entry("Sales Invoice", si1.name, bank_account="_Test Bank - _TC")
		pe.append(
			"references",
			{
				"reference_doctype": "Sales Invoice",
				"reference_name": si2.name,
				"total_amount": si2.grand_total,
				"outstanding_amount": si2.outstanding_amount,
				"allocated_amount": si2.outstanding_amount,
			},
		)

		pe.append(
			"references",
			{
				"reference_doctype": "Sales Invoice",
				"reference_name": si3.name,
				"total_amount": si3.grand_total,
				"outstanding_amount": si3.outstanding_amount,
				"allocated_amount": si3.outstanding_amount,
			},
		)

		pe.reference_no = "Test001"
		pe.reference_date = nowdate()
		pe.save()
		pe.submit()

		si2.load_from_db()
		si2.cancel()

		si1.load_from_db()
		self.assertRaises(PaymentEntryUnlinkError, si1.cancel)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_sales_invoice_calculation_export_currency(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][2])
		si.currency = "USD"
		si.conversion_rate = 50
		si.get("items")[0].rate = 1
		si.get("items")[0].price_list_rate = 1
		si.get("items")[1].rate = 3
		si.get("items")[1].price_list_rate = 3

		# change shipping to $2
		si.get("taxes")[0].tax_amount = 2
		si.insert()

		expected_values = {
			"keys": [
				"price_list_rate",
				"discount_percentage",
				"rate",
				"amount",
				"base_price_list_rate",
				"base_rate",
				"base_amount",
			],
			"_Test Item Home Desktop 100": [1, 0, 1, 10, 50, 50, 500],
			"_Test Item Home Desktop 200": [3, 0, 3, 15, 150, 150, 750],
		}

		# check if children are saved
		self.assertEqual(len(si.get("items")), len(expected_values) - 1)

		# check if item values are calculated
		for d in si.get("items"):
			for i, k in enumerate(expected_values["keys"]):
				self.assertEqual(d.get(k), expected_values[d.item_code][i])

		# check net total
		self.assertEqual(si.total, 25)
		self.assertEqual(si.base_total, 1250)
		self.assertEqual(si.net_total, 25)
		self.assertEqual(si.base_net_total, 1250)

		# check tax calculation
		expected_values = {
			"keys": ["base_tax_amount", "base_total", "tax_amount", "total"],
			"_Test Account Shipping Charges - _TC": [100, 1350, 2, 27],
			"_Test Account Customs Duty - _TC": [125, 1475, 2.5, 29.5],
			"_Test Account Excise Duty - _TC": [140, 1615, 2.8, 32.3],
			"_Test Account Education Cess - _TC": [3, 1618, 0.06, 32.36],
			"_Test Account S&H Education Cess - _TC": [1.5, 1619.5, 0.03, 32.39],
			"_Test Account CST - _TC": [32.5, 1652, 0.65, 33.04],
			"_Test Account VAT - _TC": [156.0, 1808.0, 3.12, 36.16],
			"_Test Account Discount - _TC": [-181.0, 1627.0, -3.62, 32.54],
		}

		for d in si.get("taxes"):
			for i, k in enumerate(expected_values["keys"]):
				self.assertEqual(d.get(k), expected_values[d.account_head][i])

		self.assertEqual(si.base_grand_total, 1627.0)
		self.assertEqual(si.grand_total, 32.54)

	def test_sales_invoice_with_discount_and_inclusive_tax(self):
		si = create_sales_invoice(qty=100, rate=50, do_not_save=True)
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Service Tax",
				"rate": 14,
				"included_in_print_rate": 1,
			},
		)
		si.append(
			"taxes",
			{
				"charge_type": "On Item Quantity",
				"account_head": "_Test Account Education Cess - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "CESS",
				"rate": 5,
				"included_in_print_rate": 1,
			},
		)
		si.insert()

		# with inclusive tax
		self.assertEqual(si.items[0].net_amount, 3947.37)
		self.assertEqual(si.net_total, si.base_net_total)
		self.assertEqual(si.net_total, 3947.37)
		self.assertEqual(si.grand_total, 5000)

		si.reload()

		# additional discount
		si.discount_amount = 100
		si.apply_discount_on = "Net Total"
		si.payment_schedule = []

		si.save()

		# with inclusive tax and additional discount
		self.assertEqual(si.net_total, 3847.37)
		self.assertEqual(si.grand_total, 4886)

		si.reload()

		# additional discount on grand total
		si.discount_amount = 100
		si.apply_discount_on = "Grand Total"
		si.payment_schedule = []

		si.save()

		# with inclusive tax and additional discount
		self.assertEqual(si.net_total, 3859.65)
		self.assertEqual(si.grand_total, 4900.00)

	def test_grand_total_discount_with_actual_charge_in_previous_row_total(self):
		actual = {
			"charge_type": "Actual",
			"account_head": "_Test Account Customs Duty - _TC",
			"tax_amount": 100,
		}
		vat = {"charge_type": "On Net Total", "account_head": "_Test Account VAT - _TC", "rate": 10}
		cess = {
			"charge_type": "On Previous Row Total",
			"account_head": "_Test Account Service Tax - _TC",
			"rate": 10,
			"row_id": 2,
		}

		# the charge in row 1 is part of the running total of row 2, so row 3 taxes it in both orders
		for taxes, tax_amounts in (
			([actual, vat, cess], [100, 89.09, 108]),
			([vat, actual, cess], [89.09, 100, 108]),
		):
			with self.subTest(first_row=taxes[0]["charge_type"]):
				si = create_sales_invoice(qty=1, rate=1000, do_not_save=True)
				si.disable_rounded_total = 1
				si.apply_discount_on = "Grand Total"
				si.discount_amount = 132
				for tax in taxes:
					si.append("taxes", {**tax, "description": tax["charge_type"]})
				si.insert()
				si.submit()

				self.assertEqual(si.net_total, 890.91)
				self.assertEqual([tax.tax_amount_after_discount_amount for tax in si.taxes], tax_amounts)
				self.assertEqual(si.taxes[-1].total, 1188)
				self.assertEqual(si.grand_total, 1188)

	@ERPNextTestSuite.change_settings(
		"System Settings",
		{"number_format": "#,###.##", "currency_precision": 2, "rounding_method": "Commercial Rounding"},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_inclusive_tax_net_amount_rounding(self):
		for item_values, tax_rate, round_row_wise_tax, discount, net_total, tax_amount in (
			([(1, 379)] * 2, 21, 0, 0, 626.45, 131.55),
			([(1, 379)] * 20, 21, 0, 0, 6264.46, 1315.54),
			([(1, 379)] * 2, 21, 1, 0, 626.44, 131.56),
			([(1, 379)] * 2, 21, 0, 10, 563.80, 118.40),
			([(1, 379)] * 20, 21, 0, 10, 5638.02, 1183.98),
			([(1, 379)] * 2, 21, 1, 10, 563.80, 118.40),
			([(100, 50)], 14, 0, 2, 4298.25, 601.75),
			([(20, 800), (10, 1000)], 7, 0, 0, 24299.07, 1700.93),
			([(20, 800), (10, 1000)], 7, 1, 0, 24299.06, 1700.94),
		):
			with (
				self.subTest(
					items=item_values,
					tax_rate=tax_rate,
					round_row_wise_tax=round_row_wise_tax,
					discount=discount,
				),
				self.change_settings("Accounts Settings", round_row_wise_tax=round_row_wise_tax),
			):
				si = create_sales_invoice(qty=item_values[0][0], rate=item_values[0][1], do_not_save=True)
				si.disable_rounded_total = 1
				si.apply_discount_on = "Grand Total"
				si.additional_discount_percentage = discount
				for idx, (qty, rate) in enumerate(item_values[1:], start=2):
					si.append("items", {**si.items[0].as_dict(), "idx": idx, "qty": qty, "rate": rate})
				si.append(
					"taxes",
					{
						"charge_type": "On Net Total",
						"account_head": "_Test Account Service Tax - _TC",
						"description": f"Tax {tax_rate}%",
						"rate": tax_rate,
						"included_in_print_rate": 1,
					},
				)
				si.insert()
				si.submit()
				si.reload()

				self.assertEqual(si.net_total, net_total)
				self.assertEqual(flt(sum(item.net_amount for item in si.items), 2), net_total)
				grand_total = flt(sum(qty * rate for qty, rate in item_values) * (1 - discount / 100), 2)
				self.assertEqual(si.taxes[0].tax_amount_after_discount_amount, tax_amount)
				self.assertEqual(si.total_taxes_and_charges, tax_amount)
				self.assertEqual(flt(si.net_total + si.total_taxes_and_charges, 2), grand_total)
				self.assertEqual(si.taxes[0].total, grand_total)
				self.assertEqual(si.grand_total, grand_total)
				self.assertEqual(si.outstanding_amount, si.grand_total)
				self.assertEqual(si.rounding_adjustment, 0)
				if discount and not round_row_wise_tax:
					self.assertEqual(
						flt(sum(item.distributed_discount_amount for item in si.items), 2),
						flt(
							sum(qty * rate for qty, rate in item_values) / (1 + tax_rate / 100) - net_total, 2
						),
					)
				self.assertCountEqual(
					frappe.get_all(
						"GL Entry",
						filters={"voucher_type": si.doctype, "voucher_no": si.name},
						fields=["account", "debit", "credit"],
						as_list=True,
					),
					[
						("Debtors - _TC", grand_total, 0),
						("Sales - _TC", 0, net_total),
						("_Test Account Service Tax - _TC", 0, tax_amount),
					],
				)

	@ERPNextTestSuite.change_settings("System Settings", {"number_format": "#,###", "currency_precision": 0})
	def test_inclusive_tax_zero_decimal_currency(self):
		"""Tax-included prices in zero-decimal currencies (e.g. JPY) must not produce
		net + tax != gross due to double rounding of the net amount."""
		si = create_sales_invoice(qty=1, rate=50000, do_not_save=True)
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Tax 10%",
				"rate": 10,
				"included_in_print_rate": 1,
			},
		)
		si.insert()

		# With currency_precision=0 (like JPY, KRW):
		# 50,000 / 1.10 = 45,454.545... → net rounds to 45,455
		# Tax from unrounded net: 0.10 * 45,454.545 = 4,545.4545 → rounds to 4,545
		# The fix ensures net + tax = gross without double rounding error
		self.assertEqual(si.items[0].net_amount, 45455)
		self.assertEqual(si.taxes[0].tax_amount, 4545)
		self.assertEqual(si.grand_total, 50000)

	def test_net_total_discount_with_inclusive_tax(self):
		for discount, net_total, tax_amount, grand_total in (
			(0.2, 99.8, 17.96, 117.76),
			(0.25, 99.75, 17.96, 117.71),
			(1, 99, 17.82, 116.82),
		):
			with self.subTest(discount=discount):
				si = create_sales_invoice(qty=1, rate=118, do_not_save=True)
				si.disable_rounded_total = 1
				si.apply_discount_on = "Net Total"
				si.discount_amount = discount
				si.append(
					"taxes",
					{
						"charge_type": "On Net Total",
						"account_head": "_Test Account VAT - _TC",
						"description": "VAT",
						"rate": 18,
						"included_in_print_rate": 1,
					},
				)
				si.insert()
				si.submit()

				self.assertEqual(si.net_total, net_total)
				self.assertEqual(si.total_taxes_and_charges, tax_amount)
				self.assertEqual(si.grand_total, grand_total)
				self.assertCountEqual(
					frappe.get_all(
						"GL Entry",
						filters={"voucher_type": si.doctype, "voucher_no": si.name},
						fields=["account", "debit", "credit"],
						as_list=True,
					),
					[
						("Debtors - _TC", grand_total, 0),
						("Sales - _TC", 0, net_total),
						("_Test Account VAT - _TC", 0, tax_amount),
					],
				)

	def test_inclusive_tax_decimal_value_currency(self):
		"""Tax-included prices with decimal currency values must preserve gross total."""
		si = create_sales_invoice(qty=1, rate=10000.04, do_not_save=True)
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Tax 10%",
				"rate": 10,
				"included_in_print_rate": 1,
			},
		)
		si.insert()

		# 10,000.04 / 1.10 = 9,090.94545... → net rounds to 9,090.95
		# Tax from unrounded net: 0.10 * 9,090.94545... = 909.0945... → rounds to 909.09
		# If tax were calculated from rounded net instead, it would become 909.10 and grand total 10,000.05.
		self.assertEqual(si.items[0].net_amount, 9090.95)
		self.assertEqual(si.taxes[0].tax_amount, 909.09)
		self.assertEqual(si.grand_total, 10000.04)

	@ERPNextTestSuite.change_settings("System Settings", {"number_format": "#,###", "currency_precision": 0})
	def test_inclusive_tax_zero_decimal_currency_multiple_items(self):
		"""Multiple items with tax-included prices in zero-decimal currency."""
		si = create_sales_invoice(qty=1, rate=50000, do_not_save=True)
		create_item("_Test Inclusive Tax Item 2")
		si.append(
			"items",
			{
				"item_code": "_Test Inclusive Tax Item 2",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"rate": 30000,
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Tax 10%",
				"rate": 10,
				"included_in_print_rate": 1,
			},
		)
		si.insert()

		# With currency_precision=0:
		# Item 1: 50,000 / 1.10 = 45,454.545 → net 45,455, tax 4,545
		# Cumulative net: 80,000 / 1.10 = 72,727.272 → 72,727
		# Item 2 absorbs the rounding difference: 72,727 - 45,455 = 27,272
		self.assertEqual(si.items[0].net_amount, 45455)
		self.assertEqual(si.items[1].net_amount, 27272)
		self.assertEqual(si.net_total, 72727)
		self.assertEqual(si.taxes[0].tax_amount, 7273)
		self.assertEqual(si.taxes[0].total, 80000)
		self.assertEqual(si.grand_total, 80000)

	@ERPNextTestSuite.change_settings("System Settings", {"number_format": "#,###", "currency_precision": 0})
	def test_inclusive_tax_zero_decimal_currency_many_items(self):
		"""Test with 10 items (mixed 10% and 5% tax) to verify tolerance of 1 is sufficient."""
		si = create_sales_invoice(qty=1, rate=50000, do_not_save=True)

		# Add 9 more items - mix of amounts and tax rates
		# Using similar amounts to maximize same-direction rounding
		item_configs = [
			("_Test Inclusive Tax Item 2", 50100, None),  # 10% (default)
			("_Test Inclusive Tax Item 3", 50200, '{"_Test Account Service Tax - _TC": 5}'),  # 5%
			("_Test Inclusive Tax Item 4", 50300, None),  # 10%
			("_Test Inclusive Tax Item 5", 50400, '{"_Test Account Service Tax - _TC": 5}'),  # 5%
			("_Test Inclusive Tax Item 6", 50500, None),  # 10%
			("_Test Inclusive Tax Item 7", 50600, '{"_Test Account Service Tax - _TC": 5}'),  # 5%
			("_Test Inclusive Tax Item 8", 50700, None),  # 10%
			("_Test Inclusive Tax Item 9", 50800, None),  # 10%
			("_Test Inclusive Tax Item 10", 50900, '{"_Test Account Service Tax - _TC": 5}'),  # 5%
		]

		for item_code, rate, item_tax_rate in item_configs:
			create_item(item_code)
			item_dict = {
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"rate": rate,
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
			}
			if item_tax_rate:
				item_dict["item_tax_rate"] = item_tax_rate
			si.append("items", item_dict)

		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Tax 10%",
				"rate": 10,
				"included_in_print_rate": 1,
			},
		)
		si.insert()

		# Verify each item: net + tax = gross (within rounding tolerance)
		total_gross = 0
		for item in si.items:
			total_gross += item.amount

		# Grand total should match sum of gross amounts
		# This tests that the tolerance of 1 handles mixed tax rates and similar amounts
		self.assertEqual(si.grand_total, total_gross)

	def test_inclusive_tax_with_decimal_value_on_previous_row_amount(self):
		"""Inclusive tax with decimal value and On Previous Row Amount must not double-round net amount."""
		si = create_sales_invoice(qty=1, rate=50000.55, do_not_save=True)
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Tax 10%",
				"rate": 10,
				"included_in_print_rate": 1,
			},
		)
		si.append(
			"taxes",
			{
				"charge_type": "On Previous Row Amount",
				"account_head": "_Test Account Education Cess - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Cess 5% on Tax 10%",
				"rate": 5,
				"row_id": 1,
				"included_in_print_rate": 1,
			},
		)
		si.insert()

		# Tax fractions: 10% + (5% of 10%) = 10.5%
		# 50,000.55 / 1.105 = 45,249.3665... → net rounds to 45,249.37
		# Taxes are calculated from the unrounded net to keep the inclusive gross stable.
		self.assertEqual(si.items[0].net_amount, 45249.37)
		self.assertEqual(si.taxes[0].tax_amount, 4524.94)
		self.assertEqual(si.taxes[1].tax_amount, 226.25)
		self.assertEqual(si.grand_total, 50000.55)

	def test_inclusive_tax_with_decimal_value_on_previous_row_amount_non_inclusive(self):
		"""Non-inclusive previous-row tax should be added after inclusive tax extraction."""
		si = create_sales_invoice(qty=1, rate=10000.04, do_not_save=True)
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Tax 10%",
				"rate": 10,
				"included_in_print_rate": 1,
			},
		)
		si.append(
			"taxes",
			{
				"charge_type": "On Previous Row Amount",
				"account_head": "_Test Account Education Cess - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Cess 5% on Tax 10%",
				"rate": 5,
				"row_id": 1,
				"included_in_print_rate": 0,
			},
		)
		si.insert()

		# Only the first tax is inclusive:
		# 10,000.04 / 1.10 = 9,090.94545... → net rounds to 9,090.95
		# Inclusive tax = 909.09, restoring the original gross of 10,000.04
		# The non-inclusive previous-row tax is added afterward: 5% of 909.09 = 45.45
		self.assertEqual(si.items[0].net_amount, 9090.95)
		self.assertEqual(si.taxes[0].tax_amount, 909.09)
		self.assertEqual(si.taxes[1].tax_amount, 45.45)
		self.assertEqual(si.grand_total, 10045.49)

	def test_inclusive_tax_with_decimal_value_on_previous_row_total(self):
		"""Inclusive tax with decimal value and On Previous Row Total must not double-round net amount."""
		si = create_sales_invoice(qty=1, rate=50000.55, do_not_save=True)
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Tax 10%",
				"rate": 10,
				"included_in_print_rate": 1,
			},
		)
		si.append(
			"taxes",
			{
				"charge_type": "On Previous Row Total",
				"account_head": "_Test Account Education Cess - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Cess 5% on Previous Total",
				"rate": 5,
				"row_id": 1,
				"included_in_print_rate": 1,
			},
		)
		si.insert()

		# Tax fractions: 10% + (5% of 110%) = 15.5%
		# 50,000.55 / 1.155 = 43,290.5195... → net rounds to 43,290.52
		# Taxes are calculated from the unrounded net/previous total to keep the inclusive gross stable.
		self.assertEqual(si.items[0].net_amount, 43290.52)
		self.assertEqual(si.taxes[0].tax_amount, 4329.05)
		self.assertEqual(si.taxes[1].tax_amount, 2380.98)
		self.assertEqual(si.grand_total, 50000.55)

	def test_sales_invoice_discount_amount(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][3])
		si.discount_amount = 104.94
		si.append(
			"taxes",
			{
				"charge_type": "On Previous Row Amount",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Service Tax",
				"rate": 10,
				"row_id": 8,
			},
		)
		si.insert()

		expected_values = [
			{
				"item_code": "_Test Item Home Desktop 100",
				"price_list_rate": 62.5,
				"discount_percentage": 0,
				"rate": 62.5,
				"amount": 625,
				"base_price_list_rate": 62.5,
				"base_rate": 62.5,
				"base_amount": 625,
				"net_rate": 46.54,
				"net_amount": 465.37,
				"base_net_rate": 46.54,
				"base_net_amount": 465.37,
			},
			{
				"item_code": "_Test Item Home Desktop 200",
				"price_list_rate": 190.66,
				"discount_percentage": 0,
				"rate": 190.66,
				"amount": 953.3,
				"base_price_list_rate": 190.66,
				"base_rate": 190.66,
				"base_amount": 953.3,
				"net_rate": 139.62,
				"net_amount": 698.08,
				"base_net_rate": 139.62,
				"base_net_amount": 698.08,
			},
		]

		# check if children are saved
		self.assertEqual(len(si.get("items")), len(expected_values))

		# check if item values are calculated
		for i, d in enumerate(si.get("items")):
			for k, v in expected_values[i].items():
				self.assertEqual(d.get(k), v)

		# check net total
		self.assertEqual(si.base_net_total, 1163.45)
		self.assertEqual(si.total, 1578.3)

		# check tax calculation
		expected_values = {
			"keys": ["tax_amount", "tax_amount_after_discount_amount", "total"],
			"_Test Account Excise Duty - _TC": [140, 130.31, 1293.76],
			"_Test Account Education Cess - _TC": [2.8, 2.61, 1296.37],
			"_Test Account S&H Education Cess - _TC": [1.4, 1.30, 1297.67],
			"_Test Account CST - _TC": [27.88, 25.95, 1323.62],
			"_Test Account VAT - _TC": [156.25, 145.43, 1469.05],
			"_Test Account Customs Duty - _TC": [125, 116.34, 1585.39],
			"_Test Account Shipping Charges - _TC": [100, 100, 1685.39],
			"_Test Account Discount - _TC": [-180.33, -168.54, 1516.85],
			"_Test Account Service Tax - _TC": [-18.03, -16.85, 1500.00],
		}

		for d in si.get("taxes"):
			for i, k in enumerate(expected_values["keys"]):
				self.assertEqual(d.get(k), expected_values[d.account_head][i])

		self.assertEqual(si.base_grand_total, 1500)
		self.assertEqual(si.grand_total, 1500)
		self.assertEqual(si.rounding_adjustment, 0.0)

	def test_discount_amount_gl_entry(self):
		set_default_account("_Test Company", ROUND_OFF, "Round Off - _TC")
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][3])
		si.discount_amount = 104.94
		si.append(
			"taxes",
			{
				"doctype": "Sales Taxes and Charges",
				"charge_type": "On Previous Row Amount",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Service Tax",
				"rate": 10,
				"row_id": 8,
			},
		)
		si.insert()
		si.submit()

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["account", "debit", "credit"],
			order_by="account asc",
		)

		self.assertTrue(gl_entries)

		expected_values = dict(
			(d[0], d)
			for d in [
				[si.debit_to, 1500, 0.0],
				[self.globalTestRecords["Sales Invoice"][3]["items"][0]["income_account"], 0.0, 1163.45],
				[self.globalTestRecords["Sales Invoice"][3]["taxes"][0]["account_head"], 0.0, 130.31],
				[self.globalTestRecords["Sales Invoice"][3]["taxes"][1]["account_head"], 0.0, 2.61],
				[self.globalTestRecords["Sales Invoice"][3]["taxes"][2]["account_head"], 0.0, 1.30],
				[self.globalTestRecords["Sales Invoice"][3]["taxes"][3]["account_head"], 0.0, 25.95],
				[self.globalTestRecords["Sales Invoice"][3]["taxes"][4]["account_head"], 0.0, 145.43],
				[self.globalTestRecords["Sales Invoice"][3]["taxes"][5]["account_head"], 0.0, 116.34],
				[self.globalTestRecords["Sales Invoice"][3]["taxes"][6]["account_head"], 0.0, 100],
				[self.globalTestRecords["Sales Invoice"][3]["taxes"][7]["account_head"], 168.54, 0.0],
				["_Test Account Service Tax - _TC", 16.85, 0.0],
				["Round Off - _TC", 0.01, 0.0],
			]
		)

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account][0], gle.account)
			self.assertEqual(expected_values[gle.account][1], gle.debit)
			self.assertEqual(expected_values[gle.account][2], gle.credit)

		# cancel
		si.cancel()

		gle = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["*"],
		)

		self.assertTrue(gle)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_tax_calculation_with_multiple_items(self):
		si = create_sales_invoice(qty=84, rate=4.6, do_not_save=True)
		item_row = si.get("items")[0]
		for qty in (54, 288, 144, 430):
			item_row_copy = copy.deepcopy(item_row)
			item_row_copy.qty = qty
			si.append("items", item_row_copy)

		si.append(
			"taxes",
			{
				"account_head": "_Test Account VAT - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT",
				"doctype": "Sales Taxes and Charges",
				"rate": 19,
			},
		)
		si.insert()

		self.assertEqual(si.net_total, 4600)

		self.assertEqual(si.get("taxes")[0].tax_amount, 874.0)
		self.assertEqual(si.get("taxes")[0].total, 5474.0)

		self.assertEqual(si.grand_total, 5474.0)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_tax_calculation_with_item_tax_template(self):
		si = create_sales_invoice(qty=84, rate=4.6, do_not_save=True)
		item_row = si.get("items")[0]

		add_items = [
			(54, "_Test Account Excise Duty @ 12 - _TC"),
			(288, "_Test Account Excise Duty @ 15 - _TC"),
			(144, "_Test Account Excise Duty @ 20 - _TC"),
			(430, "_Test Item Tax Template 1 - _TC"),
		]
		for qty, item_tax_template in add_items:
			item_row_copy = copy.deepcopy(item_row)
			item_row_copy.qty = qty
			item_row_copy.item_tax_template = item_tax_template
			si.append("items", item_row_copy)

		si.append(
			"taxes",
			{
				"account_head": "_Test Account Excise Duty - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Excise Duty",
				"doctype": "Sales Taxes and Charges",
				"rate": 11,
			},
		)
		si.append(
			"taxes",
			{
				"account_head": "_Test Account Education Cess - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Education Cess",
				"doctype": "Sales Taxes and Charges",
				"rate": 0,
			},
		)
		si.append(
			"taxes",
			{
				"account_head": "_Test Account S&H Education Cess - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "S&H Education Cess",
				"doctype": "Sales Taxes and Charges",
				"rate": 3,
			},
		)
		si.insert()

		self.assertEqual(si.net_total, 4600)

		self.assertEqual(si.get("taxes")[0].tax_amount, 502.41)
		self.assertEqual(si.get("taxes")[0].total, 5102.41)

		self.assertEqual(si.get("taxes")[1].tax_amount, 197.80)
		self.assertEqual(si.get("taxes")[1].total, 5300.21)

		self.assertEqual(si.get("taxes")[2].tax_amount, 375.36)
		self.assertEqual(si.get("taxes")[2].total, 5675.57)

		self.assertEqual(si.grand_total, 5675.57)
		self.assertEqual(si.rounding_adjustment, 0.43)
		self.assertEqual(si.rounded_total, 5676.0)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_tax_calculation_with_multiple_items_and_discount(self):
		si = create_sales_invoice(qty=1, rate=75, do_not_save=True)
		item_row = si.get("items")[0]
		for rate in (500, 200, 100, 50, 50):
			item_row_copy = copy.deepcopy(item_row)
			item_row_copy.price_list_rate = rate
			item_row_copy.rate = rate
			si.append("items", item_row_copy)

		si.apply_discount_on = "Net Total"
		si.discount_amount = 75.0

		si.append(
			"taxes",
			{
				"account_head": "_Test Account VAT - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT",
				"doctype": "Sales Taxes and Charges",
				"rate": 24,
			},
		)
		si.insert()

		self.assertEqual(si.total, 975)
		self.assertEqual(si.net_total, 900)

		self.assertEqual(si.get("taxes")[0].tax_amount, 216.0)
		self.assertEqual(si.get("taxes")[0].total, 1116.0)

		self.assertEqual(si.grand_total, 1116.0)

	def test_inclusive_rate_validations(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][2])
		for i, tax in enumerate(si.get("taxes")):
			tax.idx = i + 1

		si.get("items")[0].price_list_rate = 62.5
		si.get("items")[0].price_list_rate = 191
		for i in range(6):
			si.get("taxes")[i].included_in_print_rate = 1

		# tax type "Actual" cannot be inclusive
		self.assertRaises(frappe.ValidationError, si.insert)

		# taxes above included type 'On Previous Row Total' should also be included
		si.get("taxes")[0].included_in_print_rate = 0
		self.assertRaises(frappe.ValidationError, si.insert)

	def test_sales_invoice_calculation_base_currency_with_tax_inclusive_price(self):
		# prepare
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][3])
		si.insert()

		expected_values = {
			"keys": [
				"price_list_rate",
				"discount_percentage",
				"rate",
				"amount",
				"base_price_list_rate",
				"base_rate",
				"base_amount",
				"net_rate",
				"net_amount",
			],
			"_Test Item Home Desktop 100": [
				62.5,
				0,
				62.5,
				625.0,
				62.5,
				62.5,
				625.0,
				50,
				499.98,
			],
			"_Test Item Home Desktop 200": [
				190.66,
				0,
				190.66,
				953.3,
				190.66,
				190.66,
				953.3,
				150,
				750,
			],
		}

		# check if children are saved
		self.assertEqual(len(si.get("items")), len(expected_values) - 1)

		# check if item values are calculated
		for d in si.get("items"):
			for i, k in enumerate(expected_values["keys"]):
				self.assertEqual(d.get(k), expected_values[d.item_code][i])

		# check net total
		self.assertEqual(si.base_net_total, si.net_total)
		self.assertEqual(si.net_total, 1249.98)
		self.assertEqual(si.total, 1578.3)

		# check tax calculation
		expected_values = {
			"keys": ["tax_amount", "total"],
			"_Test Account Excise Duty - _TC": [140, 1389.98],
			"_Test Account Education Cess - _TC": [2.8, 1392.78],
			"_Test Account S&H Education Cess - _TC": [1.4, 1394.18],
			"_Test Account CST - _TC": [27.88, 1422.06],
			"_Test Account VAT - _TC": [156.25, 1578.31],
			"_Test Account Customs Duty - _TC": [125, 1703.31],
			"_Test Account Shipping Charges - _TC": [100, 1803.31],
			"_Test Account Discount - _TC": [-180.33, 1622.98],
		}

		for d in si.get("taxes"):
			for i, k in enumerate(expected_values["keys"]):
				self.assertEqual(d.get(k), expected_values[d.account_head][i])

		self.assertEqual(si.base_grand_total, 1622.97)
		self.assertEqual(si.grand_total, 1622.97)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_sales_invoice_calculation_export_currency_with_tax_inclusive_price(self):
		# prepare
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][3])
		si.currency = "USD"
		si.conversion_rate = 50
		si.get("items")[0].price_list_rate = 55.56
		si.get("items")[0].discount_percentage = 10
		si.get("items")[1].price_list_rate = 187.5
		si.get("items")[1].discount_percentage = 20

		# change shipping to $2
		si.get("taxes")[6].tax_amount = 2

		si.insert()

		expected_values = [
			{
				"item_code": "_Test Item Home Desktop 100",
				"price_list_rate": 55.56,
				"discount_percentage": 10,
				"rate": 50,
				"amount": 500,
				"base_price_list_rate": 2778,
				"base_rate": 2500,
				"base_amount": 25000,
				"net_rate": 40,
				"net_amount": 399.98,
				"base_net_rate": 2000,
				"base_net_amount": 19999,
			},
			{
				"item_code": "_Test Item Home Desktop 200",
				"price_list_rate": 187.5,
				"discount_percentage": 20,
				"rate": 150,
				"amount": 750,
				"base_price_list_rate": 9375,
				"base_rate": 7500,
				"base_amount": 37500,
				"net_rate": 118.01,
				"net_amount": 590.05,
				"base_net_rate": 5900.5,
				"base_net_amount": 29502.5,
			},
		]

		# check if children are saved
		self.assertEqual(len(si.get("items")), len(expected_values))

		# check if item values are calculated
		for i, d in enumerate(si.get("items")):
			for key, val in expected_values[i].items():
				self.assertEqual(d.get(key), val)

		# check net total
		self.assertEqual(si.base_net_total, 49501.5)
		self.assertEqual(si.net_total, 990.03)
		self.assertEqual(si.total, 1250)

		# check tax calculation
		expected_values = {
			"keys": ["base_tax_amount", "base_total", "tax_amount", "total"],
			"_Test Account Excise Duty - _TC": [5540.0, 55041.5, 110.80, 1100.83],
			"_Test Account Education Cess - _TC": [111, 55152.5, 2.22, 1103.05],
			"_Test Account S&H Education Cess - _TC": [55.5, 55208.0, 1.11, 1104.16],
			"_Test Account CST - _TC": [1104, 56312.0, 22.08, 1126.24],
			"_Test Account VAT - _TC": [6187.5, 62499.5, 123.75, 1249.99],
			"_Test Account Customs Duty - _TC": [4950.0, 67449.5, 99.0, 1348.99],
			"_Test Account Shipping Charges - _TC": [100, 67549.5, 2, 1350.99],
			"_Test Account Discount - _TC": [-6755, 60794.5, -135.10, 1215.89],
		}

		for d in si.get("taxes"):
			for i, k in enumerate(expected_values["keys"]):
				self.assertEqual(d.get(k), expected_values[d.account_head][i])

		self.assertEqual(si.base_grand_total, 60795)
		self.assertEqual(si.grand_total, 1215.90)
		# no rounding adjustment as the Smallest Currency Fraction Value of USD is 0.01
		if frappe.db.get_value("Currency", "USD", "smallest_currency_fraction_value") < 0.01:
			self.assertEqual(si.rounding_adjustment, 0.10)
			self.assertEqual(si.base_rounding_adjustment, 5.0)
		else:
			self.assertEqual(si.rounding_adjustment, 0.0)
			self.assertEqual(si.base_rounding_adjustment, 0.0)

	def test_outstanding(self):
		w = self.make()
		self.assertEqual(w.outstanding_amount, w.base_rounded_total)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"add_taxes_from_item_tax_template": 0, "add_taxes_from_taxes_and_charges_template": 0},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"enable_discount_accounting": 0})
	def test_rounded_total_with_cash_discount(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][2])

		item = copy.deepcopy(si.get("items")[0])
		item.update(
			{
				"qty": 1,
				"rate": 14960.66,
			}
		)

		si.set("items", [item])
		si.set("taxes", [])
		si.apply_discount_on = "Grand Total"
		si.is_cash_or_non_trade_discount = 1
		si.additional_discount_account = "_Test Account Discount - _TC"
		si.discount_amount = 1
		si.insert()

		self.assertEqual(si.grand_total, 14959.66)
		self.assertEqual(si.rounded_total, 14960)
		self.assertEqual(si.rounding_adjustment, 0.34)

		# moving the discount to Net Total must clear the hidden cash discount flag
		si.apply_discount_on = "Net Total"
		si.save()
		self.assertEqual(si.is_cash_or_non_trade_discount, 0)
		si.submit()

	def test_payment(self):
		w = self.make()
		jv = frappe.get_doc(frappe.copy_doc(self.globalTestRecords["Journal Entry"][0]))
		jv.get("accounts")[0].reference_type = w.doctype
		jv.get("accounts")[0].reference_name = w.name
		jv.insert()
		jv.submit()

		self.assertEqual(frappe.db.get_value("Sales Invoice", w.name, "outstanding_amount"), 162.0)

		link_data = get_dynamic_link_map().get("Sales Invoice", [])
		link_doctypes = [d.parent for d in link_data]

		# test case for dynamic link order
		self.assertGreater(link_doctypes.index("GL Entry"), link_doctypes.index("Journal Entry Account"))

		jv.cancel()
		self.assertEqual(frappe.db.get_value("Sales Invoice", w.name, "outstanding_amount"), 562.0)

	def test_outstanding_on_cost_center_allocation(self):
		# setup cost centers
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center
		from erpnext.accounts.doctype.cost_center_allocation.test_cost_center_allocation import (
			create_cost_center_allocation,
		)

		cost_centers = [
			"Main Cost Center 1",
			"Sub Cost Center 1",
			"Sub Cost Center 2",
		]
		for cc in cost_centers:
			create_cost_center(cost_center_name=cc, company="_Test Company")

		cca = create_cost_center_allocation(
			"_Test Company",
			"Main Cost Center 1 - _TC",
			{"Sub Cost Center 1 - _TC": 60, "Sub Cost Center 2 - _TC": 40},
		)

		# make invoice
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][0])
		si.is_pos = 0
		si.insert()
		si.submit()

		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		# make payment - fully paid
		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = si.currency
		pe.paid_to_account_currency = si.currency
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 1
		pe.paid_amount = si.outstanding_amount
		pe.cost_center = cca.main_cost_center
		pe.insert()
		pe.submit()

		# cancel cost center allocation
		cca.cancel()

		si.reload()
		self.assertEqual(si.outstanding_amount, 0)

	def test_sales_invoice_gl_entry_without_perpetual_inventory(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][1])
		si.insert()
		si.submit()

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["account", "debit", "credit"],
			order_by="account asc",
		)

		self.assertTrue(gl_entries)

		expected_values = dict(
			(d[0], d)
			for d in [
				[si.debit_to, 630.0, 0.0],
				[self.globalTestRecords["Sales Invoice"][1]["items"][0]["income_account"], 0.0, 500.0],
				[self.globalTestRecords["Sales Invoice"][1]["taxes"][0]["account_head"], 0.0, 80.0],
				[self.globalTestRecords["Sales Invoice"][1]["taxes"][1]["account_head"], 0.0, 50.0],
			]
		)

		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_values[gle.account][0], gle.account)
			self.assertEqual(expected_values[gle.account][1], gle.debit)
			self.assertEqual(expected_values[gle.account][2], gle.credit)

		# cancel
		si.cancel()

		gle = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["*"],
		)

		self.assertTrue(gle)

	def test_pos_gl_entry_with_perpetual_inventory(self):
		make_pos_profile(
			company="_Test Company with perpetual inventory",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			write_off_account="_Test Write Off - TCP1",
			write_off_cost_center="Main - TCP1",
		)

		make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			item_code="_Test FG Item",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
		)

		pos = create_sales_invoice(
			company="_Test Company with perpetual inventory",
			debit_to="Debtors - TCP1",
			item_code="_Test FG Item",
			warehouse="Stores - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			do_not_save=True,
		)

		pos.is_pos = 1
		pos.update_stock = 1

		pos.append("payments", {"mode_of_payment": "Bank Draft", "amount": 50})
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 50})

		taxes = get_taxes_and_charges()
		pos.taxes = []
		for tax in taxes:
			pos.append("taxes", tax)

		si = frappe.copy_doc(pos)
		si.insert()
		si.submit()
		self.assertEqual(si.paid_amount, 100.0)

		self.validate_pos_gl_entry(si, pos, 50)

	def test_pos_returns_with_repayment(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		pos_profile = make_pos_profile()

		pos_profile.payments = []
		pos_profile.append("payments", {"default": 1, "mode_of_payment": "Cash"})

		pos_profile.save()

		pos = create_sales_invoice(qty=10, do_not_save=True)

		pos.is_pos = 1
		pos.pos_profile = pos_profile.name
		pos.account_for_change_amount = "Cash - _TC"

		pos.append("payments", {"mode_of_payment": "Bank Draft", "amount": 500})
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 512.07})
		pos.insert()
		pos.submit()

		pos_return = make_sales_return(pos.name)

		pos_return.insert()
		pos_return.submit()

		self.assertEqual(pos_return.get("payments")[0].amount, -500)
		self.assertEqual(pos_return.get("payments")[1].amount, -500)

	def test_partial_pos_return_refunds_total(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		pos_profile = make_pos_profile()
		pos_profile.payments = []
		pos_profile.append("payments", {"default": 1, "mode_of_payment": "Cash"})
		pos_profile.save()

		for payments, currency, conversion_rate, refund_mode in (
			({"Cash": 200}, "INR", 1, "Cash"),
			({"Bank Draft": 200}, "INR", 1, "Bank Draft"),
			({"Cash": 100, "Bank Draft": 100}, "INR", 1, "Cash"),
			({"Cash": 200}, "USD", 50, "Cash"),
		):
			with self.subTest(payments=payments, currency=currency):
				pos = create_sales_invoice(
					qty=2, rate=100, currency=currency, conversion_rate=conversion_rate, do_not_save=True
				)
				pos.is_pos = 1
				pos.pos_profile = pos_profile.name
				pos.disable_rounded_total = 1
				for mode_of_payment, amount in payments.items():
					pos.append("payments", {"mode_of_payment": mode_of_payment, "amount": amount})
				pos.save().submit()

				pos_return = make_sales_return(pos.name)
				pos_return.items[0].qty = -1
				pos_return.save()

				refunds = [(row.mode_of_payment, row.amount) for row in pos_return.payments if row.amount]
				self.assertEqual(refunds, [(refund_mode, -100)])
				self.assertEqual(pos_return.base_paid_amount, -100 * conversion_rate)
				self.assertEqual(pos_return.outstanding_amount, 0)

	def test_pos_change_amount(self):
		make_pos_profile(
			company="_Test Company with perpetual inventory",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			write_off_account="_Test Write Off - TCP1",
			write_off_cost_center="Main - TCP1",
		)

		make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			item_code="_Test FG Item",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
		)

		pos = create_sales_invoice(
			company="_Test Company with perpetual inventory",
			debit_to="Debtors - TCP1",
			item_code="_Test FG Item",
			warehouse="Stores - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			do_not_save=True,
		)

		pos.is_pos = 1
		pos.update_stock = 1

		pos.append("payments", {"mode_of_payment": "Bank Draft", "amount": 50})
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 60})

		pos.write_off_outstanding_amount_automatically = 1
		pos.insert()
		pos.submit()

		self.assertEqual(pos.grand_total, 100.0)
		self.assertEqual(pos.write_off_amount, 0)

	def test_set_pos_fields_populates_invoice_from_profile(self):
		terms = frappe.db.exists("Terms and Conditions", "_Test POS Terms")
		if not terms:
			terms = (
				frappe.get_doc(
					{
						"doctype": "Terms and Conditions",
						"title": "_Test POS Terms",
						"terms": "POS terms and conditions",
						"selling": 1,
					}
				)
				.insert()
				.name
			)

		profile = make_pos_profile()
		profile.customer = "_Test Customer"
		profile.tax_category = "_Test Tax Category 1"
		profile.account_for_change_amount = "Cash - _TC"
		profile.ignore_pricing_rule = 1
		profile.update_stock = 1
		profile.apply_discount_on = "Grand Total"
		profile.tc_name = terms
		profile.taxes_and_charges = "_Test Sales Taxes and Charges Template - _TC"
		profile.save()

		si = create_sales_invoice(do_not_save=True)
		si.is_pos = 1
		si.pos_profile = profile.name
		si.customer = None
		si.taxes = []

		POSService(si).set_pos_fields(for_validate=False)

		self.assertEqual(si.customer, "_Test Customer")
		self.assertEqual(si.tax_category, "_Test Tax Category 1")
		self.assertEqual(si.ignore_pricing_rule, 1)
		self.assertEqual(si.account_for_change_amount, "Cash - _TC")
		self.assertEqual(si.taxes_and_charges, "_Test Sales Taxes and Charges Template - _TC")
		self.assertEqual(si.apply_discount_on, "Grand Total")
		self.assertEqual(si.update_stock, 1)
		self.assertEqual(si.terms, "POS terms and conditions")
		self.assertTrue(si.get("payments"))
		self.assertTrue(si.get("taxes"))

	def test_set_pos_fields_for_validate_preserves_existing_values(self):
		profile = make_pos_profile()
		profile.tax_category = "_Test Tax Category 1"
		profile.save()

		si = create_sales_invoice(do_not_save=True)
		si.is_pos = 1
		si.pos_profile = profile.name
		si.apply_discount_on = "Net Total"
		existing_customer = si.customer

		POSService(si).set_pos_fields(for_validate=True)

		# for_validate must not overwrite a field the user already set
		self.assertEqual(si.apply_discount_on, "Net Total")
		# for_validate skips mode-of-payment fetch and profile-driven customer/tax_category
		self.assertFalse(si.get("payments"))
		self.assertEqual(si.customer, existing_customer)
		self.assertFalse(si.tax_category)

	def test_set_pos_fields_uses_profile_price_list_without_customer(self):
		profile = make_pos_profile(selling_price_list="_Test Price List")
		profile.customer = None
		profile.save()

		si = create_sales_invoice(do_not_save=True)
		si.is_pos = 1
		si.pos_profile = profile.name
		si.customer = None

		POSService(si).set_pos_fields(for_validate=False)

		self.assertEqual(si.selling_price_list, "_Test Price List")

	def make_pos_with_change_adjustment(self, rate, change_adjustment, paid_amount=200, submit=True):
		pos = create_sales_invoice(rate=rate, do_not_save=True)
		pos.is_pos = 1
		pos.pos_profile = "_Test POS Profile"
		# the cases below are about the last cent of the change, which rounding would hide
		pos.disable_rounded_total = 1
		pos.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": paid_amount})
		pos.change_adjustment = change_adjustment
		pos.insert()
		if submit:
			pos.submit()
		return pos

	def set_up_change_adjustment_account(self):
		make_pos_profile()
		account = create_account(
			account_name="_Test Change Adjustment",
			parent_account="Indirect Income - _TC",
			company="_Test Company",
		)
		frappe.db.set_value("POS Profile", "_Test POS Profile", "change_adjustment_account", account)
		return account

	def test_pos_change_adjustment(self):
		account = self.set_up_change_adjustment_account()

		def get_gl_balances(voucher_no):
			balances = {}
			for gle in frappe.get_all(
				"GL Entry",
				filters={"voucher_no": voucher_no, "is_cancelled": 0},
				fields=["account", "debit", "credit"],
			):
				balances[gle.account] = flt(balances.get(gle.account, 0) + gle.debit - gle.credit, 2)
			return balances

		# 195 paid with 200, and the customer leaves the change
		pos = self.make_pos_with_change_adjustment(195, 5)
		self.assertEqual(pos.change_amount, 0)
		self.assertEqual(pos.outstanding_amount, 0)
		self.assertEqual(pos.change_adjustment_account, account)
		gl = get_gl_balances(pos.name)
		self.assertEqual(gl["Cash - _TC"], 200)
		self.assertEqual(gl[account], -5)
		self.assertEqual(gl["Debtors - _TC"], 0)

		# the reports settle the invoice like its GL entries do, without the change kept
		filters = frappe._dict(
			company="_Test Company",
			from_date=pos.posting_date,
			to_date=pos.posting_date,
			customer=pos.customer,
			party=pos.customer,
			payment_type="Incoming",
			include_payments=True,
		)
		row = next(r for r in sales_register(filters)[1] if r.get("voucher_no") == pos.name)
		self.assertEqual((row["debit"], row["credit"]), (195, 195))
		entry = next(e for e in get_paid_invoice_entries(filters) if e.voucher_no == pos.name)
		self.assertEqual(entry.amount, 195)

		# 194.99 paid with 200, and there is no coin for the last cent of the change
		pos = self.make_pos_with_change_adjustment(194.99, 0.01)
		self.assertEqual(pos.change_amount, 5)
		self.assertEqual(pos.outstanding_amount, 0)
		gl = get_gl_balances(pos.name)
		self.assertEqual(gl["Cash - _TC"], 195)
		self.assertEqual(gl[account], -0.01)

		# 195.01 paid with 200, and the cashier gives 5 back
		pos = self.make_pos_with_change_adjustment(195.01, -0.01)
		self.assertEqual(pos.change_amount, 5)
		self.assertEqual(pos.outstanding_amount, 0)
		self.assertEqual(get_gl_balances(pos.name)[account], 0.01)

		# a return refunds the goods, not the change the store kept
		pos = self.make_pos_with_change_adjustment(195, 5)
		pos_return = make_return_doc("Sales Invoice", pos.name)
		pos_return.insert()
		self.assertEqual(pos_return.paid_amount, -195)
		self.assertEqual(sum(row.amount for row in pos_return.payments), -195)

	def test_pos_change_adjustment_validations(self):
		self.set_up_change_adjustment_account()

		# more than the amount paid over the grand total
		self.assertRaises(frappe.ValidationError, self.make_pos_with_change_adjustment, 195, 6, submit=False)

		# nothing was paid over the grand total
		self.assertRaises(
			frappe.ValidationError,
			self.make_pos_with_change_adjustment,
			195,
			1,
			paid_amount=195,
			submit=False,
		)

		# the change adjustment must go to a profit and loss account
		frappe.db.set_value("POS Profile", "_Test POS Profile", "change_adjustment_account", "Debtors - _TC")
		self.assertRaises(frappe.ValidationError, self.make_pos_with_change_adjustment, 195, 5, submit=False)

		# a disabled account would only fail when the POS closing posts the session
		disabled_account = create_account(
			account_name="_Test Disabled Change Adjustment",
			parent_account="Indirect Income - _TC",
			company="_Test Company",
		)
		frappe.db.set_value("Account", disabled_account, "disabled", 1)
		frappe.db.set_value("POS Profile", "_Test POS Profile", "change_adjustment_account", disabled_account)
		self.assertRaises(frappe.ValidationError, self.make_pos_with_change_adjustment, 195, 5, submit=False)

		# the consolidated invoice can only post to an account in the company or invoice currency
		usd_account = create_account(
			account_name="_Test Change Adjustment USD",
			parent_account="Indirect Income - _TC",
			company="_Test Company",
			account_currency="USD",
		)
		frappe.db.set_value("POS Profile", "_Test POS Profile", "change_adjustment_account", usd_account)
		self.assertRaises(frappe.ValidationError, self.make_pos_with_change_adjustment, 195, 5, submit=False)

		frappe.db.set_value("POS Profile", "_Test POS Profile", "change_adjustment_account", None)
		self.assertRaises(frappe.ValidationError, self.make_pos_with_change_adjustment, 195, 5, submit=False)

	def test_pos_service_mode_of_payment_queries(self):
		make_pos_profile()  # ensures a Cash mode-of-payment account for _Test Company
		si = create_sales_invoice(do_not_save=True)

		single = get_mode_of_payment_info("Cash", "_Test Company")
		self.assertTrue(single)
		self.assertEqual(single[0].parent, "Cash")

		all_modes = get_all_mode_of_payments(si)
		self.assertTrue(any(row.parent == "Cash" for row in all_modes))

		grouped = get_mode_of_payments_info(["Cash"], "_Test Company")
		self.assertIn("Cash", grouped)
		self.assertEqual(grouped["Cash"].mop, "Cash")

	def test_auto_write_off_amount(self):
		make_pos_profile(
			company="_Test Company with perpetual inventory",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			write_off_account="_Test Write Off - TCP1",
			write_off_cost_center="Main - TCP1",
		)

		make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			item_code="_Test FG Item",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
		)

		pos = create_sales_invoice(
			company="_Test Company with perpetual inventory",
			debit_to="Debtors - TCP1",
			item_code="_Test FG Item",
			warehouse="Stores - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			do_not_save=True,
		)

		pos.is_pos = 1
		pos.update_stock = 1

		pos.append("payments", {"mode_of_payment": "Bank Draft", "amount": 50})
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 40})

		pos.write_off_outstanding_amount_automatically = 1
		pos.insert()
		pos.submit()

		self.assertEqual(pos.grand_total, 100.0)
		self.assertEqual(pos.write_off_amount, 10)

	def test_ledger_entries_of_return_pos_invoice(self):
		make_pos_profile()

		pos = create_sales_invoice(do_not_save=True)
		pos.is_pos = 1
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 100})
		pos.save().submit()
		self.assertEqual(pos.outstanding_amount, 0.0)
		self.assertEqual(pos.status, "Paid")

		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		pos_return = make_sales_return(pos.name)
		pos_return.save().submit()
		pos_return.reload()
		pos.reload()
		self.assertEqual(pos_return.is_return, 1)
		self.assertEqual(pos_return.return_against, pos.name)
		self.assertEqual(pos_return.outstanding_amount, 0.0)
		self.assertEqual(pos_return.status, "Return")
		self.assertEqual(pos.outstanding_amount, 0.0)
		self.assertEqual(pos.status, "Credit Note Issued")

		expected = (
			("Cash - _TC", 0.0, 100.0, pos_return.name, None),
			("Debtors - _TC", 0.0, 100.0, pos_return.name, pos_return.name),
			("Debtors - _TC", 100.0, 0.0, pos_return.name, pos_return.name),
			("Sales - _TC", 100.0, 0.0, pos_return.name, None),
		)
		res = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pos_return.name, "is_cancelled": 0},
			fields=["account", "debit", "credit", "voucher_no", "against_voucher"],
			order_by="account, debit, credit",
			as_list=1,
		)
		self.assertEqual(expected, res)

	def test_pos_with_no_gl_entry_for_change_amount(self):
		frappe.db.set_single_value("POS Settings", "post_change_gl_entries", 0)

		make_pos_profile(
			company="_Test Company with perpetual inventory",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			write_off_account="_Test Write Off - TCP1",
			write_off_cost_center="Main - TCP1",
		)

		make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			item_code="_Test FG Item",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
		)

		pos = create_sales_invoice(
			company="_Test Company with perpetual inventory",
			debit_to="Debtors - TCP1",
			item_code="_Test FG Item",
			warehouse="Stores - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			do_not_save=True,
		)

		pos.is_pos = 1
		pos.update_stock = 1

		taxes = get_taxes_and_charges()
		pos.taxes = []
		for tax in taxes:
			pos.append("taxes", tax)

		pos.append("payments", {"mode_of_payment": "Bank Draft", "amount": 50})
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 60})

		pos.insert()
		pos.submit()

		self.assertEqual(pos.grand_total, 100.0)
		self.assertEqual(pos.change_amount, 10)

		self.validate_pos_gl_entry(pos, pos, 60, validate_without_change_gle=True)

	def test_pos_change_amount_multi_currency_gl_entry(self):
		from erpnext.accounts.doctype.sales_invoice.services.gl_composer import SalesInvoiceGLComposer

		frappe.db.set_single_value("POS Settings", "post_change_gl_entries", 0)

		si = create_sales_invoice(do_not_save=True)
		si.is_pos = 1
		si.currency = "USD"
		si.conversion_rate = 50
		si.party_account_currency = "USD"
		si.account_for_change_amount = "Cash - _TC"
		si.change_amount = 50
		si.base_change_amount = 2500
		si.append(
			"payments",
			{"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 150, "base_amount": 7500},
		)

		gl_entries = []
		SalesInvoiceGLComposer(si).make_pos_gl_entries(gl_entries)

		debtors_entry = next(entry for entry in gl_entries if entry["account"] == si.debit_to)
		cash_entry = next(entry for entry in gl_entries if entry["account"] == "Cash - _TC")

		self.assertEqual(flt(debtors_entry["credit"]), 5000.0)
		self.assertEqual(flt(cash_entry["debit"]), 5000.0)

		frappe.db.set_single_value("POS Settings", "post_change_gl_entries", 1)

	@ERPNextTestSuite.change_settings("POS Settings", {"post_change_gl_entries": 0})
	def test_pos_change_account_edited_after_submit(self):
		petty_cash = create_account(
			account_name="_Test Petty Cash",
			parent_account="Cash In Hand - _TC",
			company="_Test Company",
			account_type="Cash",
		)

		si = create_sales_invoice(do_not_save=True)
		si.is_pos = 1
		si.account_for_change_amount = "Cash - _TC"
		si.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 150})
		si.submit()
		self.assertEqual(si.change_amount, 50)

		def ledger_balances():
			balances = {}
			for gle in frappe.get_all(
				"GL Entry",
				filters={"voucher_no": si.name, "is_cancelled": 0},
				fields=["account", "debit", "credit"],
			):
				balances[gle.account] = balances.get(gle.account, 0) + gle.debit - gle.credit
			return balances

		si.reload()
		si.account_for_change_amount = petty_cash
		si.save()
		self.assertEqual(
			ledger_balances(),
			{"Cash - _TC": 150, petty_cash: -50, "Debtors - _TC": 0, "Sales - _TC": -100},
		)

		si.reload()
		si.account_for_change_amount = "Cash - _TC"
		si.save()
		self.assertEqual(ledger_balances(), {"Cash - _TC": 100, "Debtors - _TC": 0, "Sales - _TC": -100})

	def test_stock_delivered_but_not_billed_gl_on_invoice(self):
		company = "_Test SDBNB Company"
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		make_purchase_receipt(
			company=company,
			item_code="_Test FG Item",
			warehouse="Stores - _TSDBNB",
			cost_center="Main - _TSDBNB",
			qty=5,
			rate=100,
		)

		dn = create_delivery_note(
			company=company,
			item_code="_Test FG Item",
			warehouse="Stores - _TSDBNB",
			cost_center="Main - _TSDBNB",
			qty=2,
			rate=300,
		)
		# A perpetual-inventory Delivery Note books the cost to the SDBNB account
		self.assertEqual(dn.items[0].expense_account, "Stock Delivered But Not Billed - _TSDBNB")

		si = make_sales_invoice(dn.name)
		si.insert()
		si.submit()

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": si.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		)
		sdbnb_credit = sum(
			row.credit for row in gl_entries if row.account == "Stock Delivered But Not Billed - _TSDBNB"
		)
		cogs_debit = sum(row.debit for row in gl_entries if row.account == "Cost of Goods Sold - _TSDBNB")

		# Billing reverses SDBNB and recognises the cost in COGS for an equal amount
		self.assertTrue(sdbnb_credit > 0)
		self.assertEqual(sdbnb_credit, cogs_debit)

	def test_get_gle_for_change_amount(self):
		from erpnext.accounts.doctype.sales_invoice.services.gl_composer import SalesInvoiceGLComposer

		si = create_sales_invoice(do_not_save=True)
		si.is_pos = 1
		si.party_account_currency = "INR"

		# no change amount -> no entries
		si.change_amount = 0
		self.assertEqual(SalesInvoiceGLComposer(si).get_gle_for_change_amount(), [])

		# change amount without an account -> mandatory error
		si.change_amount = 10
		si.base_change_amount = 10
		si.account_for_change_amount = None
		self.assertRaises(frappe.ValidationError, SalesInvoiceGLComposer(si).get_gle_for_change_amount)

		# change amount with an account -> debit-to debited, change account credited
		si.account_for_change_amount = "Cash - _TC"
		entries = SalesInvoiceGLComposer(si).get_gle_for_change_amount()
		self.assertEqual(len(entries), 2)
		debit_entry = next(entry for entry in entries if entry["account"] == si.debit_to)
		credit_entry = next(entry for entry in entries if entry["account"] == "Cash - _TC")
		self.assertEqual(debit_entry["party"], si.customer)
		self.assertEqual(flt(debit_entry["debit"]), 10.0)
		self.assertEqual(flt(credit_entry["credit"]), 10.0)

	def validate_pos_gl_entry(self, si, pos, cash_amount, validate_without_change_gle=False):
		if validate_without_change_gle:
			cash_amount -= pos.change_amount

		# check stock ledger entries
		sle = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["*"],
		)[0]
		self.assertTrue(sle)
		self.assertEqual(
			[sle.item_code, sle.warehouse, sle.actual_qty], ["_Test FG Item", "Stores - TCP1", -1.0]
		)

		# check gl entries
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["account", "debit", "credit"],
			order_by="account asc, debit asc, credit asc",
		)
		self.assertTrue(gl_entries)

		stock_in_hand = get_inventory_account("_Test Company with perpetual inventory")
		expected_gl_entries = sorted(
			[
				[si.debit_to, 100.0, 0.0],
				[pos.items[0].income_account, 0.0, 89.09],
				["Round Off - TCP1", 0.0, 0.01],
				[pos.taxes[0].account_head, 0.0, 10.69],
				[pos.taxes[1].account_head, 0.0, 0.21],
				[stock_in_hand, 0.0, abs(sle.stock_value_difference)],
				[pos.items[0].expense_account, abs(sle.stock_value_difference), 0.0],
				[si.debit_to, 0.0, 50.0],
				[si.debit_to, 0.0, cash_amount],
				["_Test Bank - TCP1", 50, 0.0],
				["Cash - TCP1", cash_amount, 0.0],
			]
		)

		for i, gle in enumerate(sorted(gl_entries, key=lambda gle: gle.account)):
			self.assertEqual(expected_gl_entries[i][0], gle.account)
			self.assertEqual(expected_gl_entries[i][1], gle.debit)
			self.assertEqual(expected_gl_entries[i][2], gle.credit)

	def test_bin_details_of_packed_item(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.item.test_item import make_item

		# test Update Items with product bundle
		if not frappe.db.exists("Item", "_Test Product Bundle Item New"):
			bundle_item = make_item("_Test Product Bundle Item New", {"is_stock_item": 0})
			bundle_item.append(
				"item_defaults", {"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"}
			)
			bundle_item.save(ignore_permissions=True)

		make_item("_Packed Item New 1", {"is_stock_item": 1})
		make_product_bundle("_Test Product Bundle Item New", ["_Packed Item New 1"], 2)

		si = create_sales_invoice(
			item_code="_Test Product Bundle Item New",
			update_stock=1,
			warehouse="_Test Warehouse - _TC",
			transaction_date=add_days(nowdate(), -1),
			do_not_submit=1,
		)

		make_stock_entry(item="_Packed Item New 1", target="_Test Warehouse - _TC", qty=120, rate=100)

		bin_details = frappe.db.get_value(
			"Bin",
			{"item_code": "_Packed Item New 1", "warehouse": "_Test Warehouse - _TC"},
			["actual_qty", "projected_qty", "ordered_qty"],
			as_dict=1,
		)

		si.transaction_date = nowdate()
		si.save()

		packed_item = si.packed_items[0]
		self.assertEqual(flt(bin_details.actual_qty), flt(packed_item.actual_qty))
		self.assertEqual(flt(bin_details.projected_qty), flt(packed_item.projected_qty))
		self.assertEqual(flt(bin_details.ordered_qty), flt(packed_item.ordered_qty))

	def test_pos_si_without_payment(self):
		make_pos_profile()

		pos = copy.deepcopy(dict(self.globalTestRecords["Sales Invoice"][1]))
		pos["is_pos"] = 1
		pos["update_stock"] = 1

		si = frappe.copy_doc(pos)
		si.insert()

		# Check that the invoice cannot be submitted without payments
		self.assertRaises(frappe.ValidationError, si.submit)

	def test_sales_invoice_gl_entry_with_perpetual_inventory_no_item_code(self):
		si = create_sales_invoice(
			company="_Test Company with perpetual inventory",
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			cost_center="Main - TCP1",
			do_not_save=True,
		)
		si.get("items")[0].item_code = None
		si.insert()
		si.submit()

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["account", "debit", "credit"],
			order_by="account asc",
		)
		self.assertTrue(gl_entries)

		expected_values = dict(
			(d[0], d) for d in [["Debtors - TCP1", 100.0, 0.0], ["Sales - TCP1", 0.0, 100.0]]
		)
		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_values[gle.account][0], gle.account)
			self.assertEqual(expected_values[gle.account][1], gle.debit)
			self.assertEqual(expected_values[gle.account][2], gle.credit)

	def test_sales_invoice_gl_entry_with_perpetual_inventory_non_stock_item(self):
		si = create_sales_invoice(item="_Test Non Stock Item")

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["account", "debit", "credit"],
			order_by="account asc",
		)
		self.assertTrue(gl_entries)

		expected_values = dict(
			(d[0], d)
			for d in [
				[si.debit_to, 100.0, 0.0],
				[self.globalTestRecords["Sales Invoice"][1]["items"][0]["income_account"], 0.0, 100.0],
			]
		)
		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_values[gle.account][0], gle.account)
			self.assertEqual(expected_values[gle.account][1], gle.debit)
			self.assertEqual(expected_values[gle.account][2], gle.credit)

	def _insert_purchase_receipt(self):
		pr = frappe.copy_doc(self.globalTestRecords["Purchase Receipt"][0])
		pr.naming_series = "_T-Purchase Receipt-"
		pr.insert()
		pr.submit()

	def _insert_delivery_note(self):
		dn = frappe.copy_doc(self.globalTestRecords["Delivery Note"][0])
		dn.naming_series = "_T-Delivery Note-"
		dn.insert()
		dn.submit()
		return dn

	@ERPNextTestSuite.change_settings("Accounts Settings", {"unlink_payment_on_cancellation_of_invoice": 1})
	def test_sales_invoice_with_advance(self):
		jv = frappe.copy_doc(self.globalTestRecords["Journal Entry"][0])
		jv.insert()
		jv.submit()

		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][0])
		si.allocate_advances_automatically = 0
		si.append(
			"advances",
			{
				"doctype": "Sales Invoice Advance",
				"reference_type": "Journal Entry",
				"reference_name": jv.name,
				"reference_row": jv.get("accounts")[0].name,
				"advance_amount": 400,
				"allocated_amount": 300,
				"remarks": jv.remark,
			},
		)
		si.insert()
		si.submit()
		si.load_from_db()

		self.assertTrue(
			frappe.get_all(
				"Journal Entry Account",
				filters={"reference_name": si.name},
				pluck="name",
			)
		)

		self.assertTrue(
			frappe.get_all(
				"Journal Entry Account",
				filters={"reference_name": si.name, "credit_in_account_currency": 300},
				pluck="name",
			)
		)

		self.assertEqual(si.outstanding_amount, 262.0)

		si.cancel()

	def test_serialized(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		se = make_serialized_item(self)
		se.load_from_db()
		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)

		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][0])
		si.update_stock = 1
		si.get("items")[0].item_code = "_Test Serialized Item With Series"
		si.get("items")[0].qty = 1
		si.get("items")[0].warehouse = se.get("items")[0].t_warehouse
		si.get("items")[0].serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": si.get("items")[0].item_code,
					"warehouse": si.get("items")[0].warehouse,
					"company": si.company,
					"qty": 1,
					"voucher_type": "Stock Entry",
					"serial_nos": [serial_nos[0]],
					"posting_date": si.posting_date,
					"posting_time": si.posting_time,
					"type_of_transaction": "Outward",
					"do_not_submit": True,
				}
			)
		).name

		si.insert()
		si.submit()

		self.assertFalse(frappe.db.get_value("Serial No", serial_nos[0], "warehouse"))

		return si

	def test_serialized_cancel(self):
		si = self.test_serialized()
		si.reload()
		serial_nos = get_serial_nos_from_bundle(si.get("items")[0].serial_and_batch_bundle)

		si.cancel()

		self.assertEqual(
			frappe.db.get_value("Serial No", serial_nos[0], "warehouse"), "_Test Warehouse - _TC"
		)

	def test_serial_numbers_against_delivery_note(self):
		"""
		check if the sales invoice item serial numbers and the delivery note items
		serial numbers are same
		"""
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		se = make_serialized_item(self)
		se.load_from_db()
		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)[0]

		dn = create_delivery_note(item=se.get("items")[0].item_code, serial_no=[serial_nos])
		dn.submit()
		dn.load_from_db()

		serial_nos = get_serial_nos_from_bundle(dn.get("items")[0].serial_and_batch_bundle)[0]
		self.assertTrue(get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)[0])

		si = make_sales_invoice(dn.name)
		si.save()

	def test_return_sales_invoice(self):
		make_stock_entry(item_code="_Test Item", target="Stores - TCP1", qty=50, basic_rate=100)

		actual_qty_0 = get_qty_after_transaction(item_code="_Test Item", warehouse="Stores - TCP1")

		si = create_sales_invoice(
			qty=5,
			rate=500,
			update_stock=1,
			company="_Test Company with perpetual inventory",
			debit_to="Debtors - TCP1",
			item_code="_Test Item",
			warehouse="Stores - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		actual_qty_1 = get_qty_after_transaction(item_code="_Test Item", warehouse="Stores - TCP1")

		self.assertEqual(actual_qty_0 - 5, actual_qty_1)

		# outgoing_rate
		outgoing_rate = (
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Sales Invoice", "voucher_no": si.name},
				"stock_value_difference",
			)
			/ 5
		)

		# return entry
		si1 = create_sales_invoice(
			is_return=1,
			return_against=si.name,
			qty=-2,
			rate=500,
			update_stock=1,
			company="_Test Company with perpetual inventory",
			debit_to="Debtors - TCP1",
			item_code="_Test Item",
			warehouse="Stores - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		actual_qty_2 = get_qty_after_transaction(item_code="_Test Item", warehouse="Stores - TCP1")
		self.assertEqual(actual_qty_1 + 2, actual_qty_2)

		incoming_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Sales Invoice", "voucher_no": si1.name},
			["incoming_rate", "stock_value_difference"],
		)

		self.assertEqual(flt(incoming_rate, 3), abs(flt(outgoing_rate, 3)))
		stock_in_hand_account = get_inventory_account(
			"_Test Company with perpetual inventory", si1.items[0].warehouse
		)

		# Check gl entry
		gle_warehouse_amount = frappe.db.get_value(
			"GL Entry",
			{"voucher_type": "Sales Invoice", "voucher_no": si1.name, "account": stock_in_hand_account},
			"debit",
		)

		self.assertEqual(gle_warehouse_amount, stock_value_difference)

		party_credited = frappe.db.get_value(
			"GL Entry",
			{
				"voucher_type": "Sales Invoice",
				"voucher_no": si1.name,
				"account": "Debtors - TCP1",
				"party": "_Test Customer",
			},
			"credit",
		)

		self.assertEqual(party_credited, 1000)

		# Check outstanding amount
		self.assertEqual(frappe.db.get_value("Sales Invoice", si1.name, "outstanding_amount"), -1000)
		self.assertEqual(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"), 2500)

	def test_zero_qty_return_invoice_with_stock_effect(self):
		cr_note = create_sales_invoice(qty=-1, rate=300, is_return=1, do_not_submit=True)
		cr_note.update_stock = True
		cr_note.items[0].qty = 0
		self.assertRaises(frappe.ValidationError, cr_note.save)

	def test_sales_team_disabled_sales_person_carried_over(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note, make_sales_return

		sales_person = "_Test Sales Person 2"
		other_sales_person = "_Test Sales Person 1"

		si = create_sales_invoice(qty=1, rate=1000, do_not_save=True)
		si.append("sales_team", {"sales_person": sales_person, "allocated_percentage": 100})
		si.submit()

		cancelled_si = create_sales_invoice(qty=1, rate=1000, do_not_save=True)
		cancelled_si.append("sales_team", {"sales_person": sales_person, "allocated_percentage": 100})
		cancelled_si.submit()
		cancelled_si.reload()
		cancelled_si.cancel()

		frappe.db.set_value("Sales Person", sales_person, "enabled", 0)
		frappe.db.set_value("Sales Person", other_sales_person, "enabled", 0)
		try:
			with self.subTest("return against the invoice is allowed"):
				cr_note = make_sales_return(si.name)
				cr_note.submit()
				self.assertEqual([d.sales_person for d in cr_note.sales_team], [sales_person])

			with self.subTest("rate adjustment against the invoice is allowed"):
				debit_note = make_sales_return(si.name)
				debit_note.is_return = 0
				debit_note.is_debit_note = 1
				debit_note.items[0].qty = 1
				debit_note.save()
				self.assertEqual([d.sales_person for d in debit_note.sales_team], [sales_person])

			with self.subTest("sales person newly assigned on the return is rejected"):
				cr_note = make_sales_return(si.name)
				cr_note.sales_team = []
				cr_note.append(
					"sales_team", {"sales_person": other_sales_person, "allocated_percentage": 100}
				)
				self.assertRaisesRegex(frappe.ValidationError, "is disabled", cr_note.save)

			with self.subTest("amending the invoice is allowed"):
				amended = frappe.copy_doc(cancelled_si)
				amended.amended_from = cancelled_si.name
				amended.docstatus = 0
				amended.insert()
				self.assertEqual([d.sales_person for d in amended.sales_team], [sales_person])

			with self.subTest("delivery note against the invoice is rejected"):
				self.assertRaisesRegex(frappe.ValidationError, "is disabled", make_delivery_note, si.name)

			with self.subTest("standalone credit note with a disabled sales person is rejected"):
				cr_note = create_sales_invoice(qty=-1, rate=1000, is_return=1, do_not_save=True)
				cr_note.append("sales_team", {"sales_person": sales_person, "allocated_percentage": 100})
				self.assertRaisesRegex(frappe.ValidationError, "is disabled", cr_note.save)

			with self.subTest("non-return invoice linked through return_against is rejected"):
				linked_si = create_sales_invoice(qty=1, rate=1000, do_not_save=True)
				linked_si.return_against = si.name
				linked_si.append("sales_team", {"sales_person": sales_person, "allocated_percentage": 100})
				self.assertRaisesRegex(frappe.ValidationError, "is disabled", linked_si.save)

			with self.subTest("new invoice with the same sales person is still rejected"):
				new_si = create_sales_invoice(qty=1, rate=1000, do_not_save=True)
				new_si.append("sales_team", {"sales_person": sales_person, "allocated_percentage": 100})
				self.assertRaisesRegex(frappe.ValidationError, "is disabled", new_si.save)
		finally:
			frappe.db.set_value("Sales Person", sales_person, "enabled", 1)
			frappe.db.set_value("Sales Person", other_sales_person, "enabled", 1)

	def test_return_invoice_with_account_mismatch(self):
		debtors2 = create_account(
			parent_account="Accounts Receivable - _TC",
			account_name="Debtors 2",
			company="_Test Company",
			account_type="Receivable",
		)
		si = create_sales_invoice(qty=1, rate=1000)
		cr_note = create_sales_invoice(
			qty=-1, rate=1000, is_return=1, return_against=si.name, debit_to=debtors2, do_not_save=True
		)
		self.assertRaises(frappe.ValidationError, cr_note.save)

	def test_gle_made_when_asset_is_returned(self):
		asset = create_asset(item_code="Macbook Pro", submit=1)

		si = create_sales_invoice(item_code="Macbook Pro", asset=asset.name, qty=1, rate=90000)
		return_si = create_sales_invoice(
			is_return=1,
			return_against=si.name,
			item_code="Macbook Pro",
			asset=asset.name,
			qty=-1,
			rate=90000,
		)

		disposal_account = get_default_account("_Test Company", ASSET_DISPOSAL)

		# Asset value is 100,000 but it was sold for 90,000, so there should be a loss of 10,000
		loss_for_si = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": si.name, "account": disposal_account},
			fields=["credit", "debit"],
		)[0]

		loss_for_return_si = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": return_si.name, "account": disposal_account},
			fields=["credit", "debit"],
		)[0]

		self.assertEqual(loss_for_si["credit"], loss_for_return_si["debit"])
		self.assertEqual(loss_for_si["debit"], loss_for_return_si["credit"])

	def test_incoming_rate_for_stand_alone_credit_note(self):
		return_si = create_sales_invoice(
			is_return=1,
			update_stock=1,
			qty=-1,
			rate=90000,
			incoming_rate=10,
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		incoming_rate = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": return_si.name}, "incoming_rate"
		)
		debit_amount = frappe.db.get_value(
			"GL Entry", {"voucher_no": return_si.name, "account": "Stock In Hand - TCP1"}, "debit"
		)

		self.assertEqual(debit_amount, 10.0)
		self.assertEqual(incoming_rate, 10.0)

	def test_discount_on_net_total(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][2])
		si.apply_discount_on = "Net Total"
		si.discount_amount = 625
		si.insert()

		expected_values = {
			"keys": [
				"price_list_rate",
				"discount_percentage",
				"rate",
				"amount",
				"base_price_list_rate",
				"base_rate",
				"base_amount",
				"net_rate",
				"base_net_rate",
				"net_amount",
				"base_net_amount",
			],
			"_Test Item Home Desktop 100": [50, 0, 50, 500, 50, 50, 500, 25, 25, 250, 250],
			"_Test Item Home Desktop 200": [150, 0, 150, 750, 150, 150, 750, 75, 75, 375, 375],
		}

		# check if children are saved
		self.assertEqual(len(si.get("items")), len(expected_values) - 1)

		# check if item values are calculated
		for d in si.get("items"):
			for i, k in enumerate(expected_values["keys"]):
				self.assertEqual(d.get(k), expected_values[d.item_code][i])

		# check net total
		self.assertEqual(si.base_total, 1250)
		self.assertEqual(si.total, 1250)
		self.assertEqual(si.base_net_total, 625)
		self.assertEqual(si.net_total, 625)

		# check tax calculation
		expected_values = {
			"keys": [
				"tax_amount",
				"tax_amount_after_discount_amount",
				"base_tax_amount_after_discount_amount",
			],
			"_Test Account Shipping Charges - _TC": [100, 100, 100],
			"_Test Account Customs Duty - _TC": [62.5, 62.5, 62.5],
			"_Test Account Excise Duty - _TC": [70, 70, 70],
			"_Test Account Education Cess - _TC": [1.4, 1.4, 1.4],
			"_Test Account S&H Education Cess - _TC": [0.7, 0.7, 0.7],
			"_Test Account CST - _TC": [17.19, 17.19, 17.19],
			"_Test Account VAT - _TC": [78.12, 78.12, 78.12],
			"_Test Account Discount - _TC": [-95.49, -95.49, -95.49],
		}

		for d in si.get("taxes"):
			for i, k in enumerate(expected_values["keys"]):
				if expected_values.get(d.account_head):
					self.assertEqual(d.get(k), expected_values[d.account_head][i])

		self.assertEqual(si.total_taxes_and_charges, 234.42)
		self.assertEqual(si.base_grand_total, 859.42)
		self.assertEqual(si.grand_total, 859.42)

	def test_multi_currency_gle(self):
		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=[
				"account",
				"account_currency",
				"debit",
				"credit",
				"debit_in_account_currency",
				"credit_in_account_currency",
			],
			order_by="account asc",
		)

		self.assertTrue(gl_entries)

		expected_values = {
			"_Test Receivable USD - _TC": {
				"account_currency": "USD",
				"debit": 5000,
				"debit_in_account_currency": 100,
				"credit": 0,
				"credit_in_account_currency": 0,
			},
			"Sales - _TC": {
				"account_currency": "INR",
				"debit": 0,
				"debit_in_account_currency": 0,
				"credit": 5000,
				"credit_in_account_currency": 5000,
			},
		}

		for field in (
			"account_currency",
			"debit",
			"debit_in_account_currency",
			"credit",
			"credit_in_account_currency",
		):
			for _i, gle in enumerate(gl_entries):
				self.assertEqual(expected_values[gle.account][field], gle[field])

		# cancel
		si.cancel()

		gle = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			pluck="name",
		)

		self.assertTrue(gle)

	def test_gle_in_transaction_currency(self):
		# create multi currency sales invoice with 2 items with same income account
		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
			do_not_submit=True,
		)
		# add 2nd item with same income account
		si.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 1,
				"rate": 80,
				"income_account": "Sales - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)
		si.submit()

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name, "account": "Sales - _TC"},
			fields=[
				"transaction_currency",
				"transaction_exchange_rate",
				"debit_in_transaction_currency",
				"credit_in_transaction_currency",
			],
			order_by="account asc",
		)

		expected_gle = {
			"transaction_currency": "USD",
			"transaction_exchange_rate": 50,
			"debit_in_transaction_currency": 0,
			"credit_in_transaction_currency": 180,
		}

		for gle in gl_entries:
			for field in expected_gle:
				self.assertEqual(expected_gle[field], gle[field])

	def test_invalid_currency(self):
		# Customer currency = USD

		# Transaction currency cannot be INR
		si1 = create_sales_invoice(
			customer="_Test Customer USD", debit_to="_Test Receivable USD - _TC", do_not_save=True
		)

		self.assertRaises(InvalidCurrency, si1.save)

		# Transaction currency cannot be EUR
		si2 = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="EUR",
			conversion_rate=80,
			do_not_save=True,
		)

		self.assertRaises(InvalidCurrency, si2.save)

		# Transaction currency only allowed in USD
		si3 = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)

		# Party Account currency must be in USD, as there is existing GLE with USD
		si4 = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="Debtors - _TC",
			currency="USD",
			conversion_rate=50,
			do_not_submit=True,
		)

		self.assertRaises(InvalidAccountCurrency, si4.submit)

		# Party Account currency must be in USD, force customer currency as there is no GLE

		si3.cancel()
		si5 = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="Debtors - _TC",
			currency="USD",
			conversion_rate=50,
			do_not_submit=True,
		)

		self.assertRaises(InvalidAccountCurrency, si5.submit)

	def test_create_so_with_margin(self):
		si = create_sales_invoice(item_code="_Test Item", qty=1, do_not_submit=True)
		price_list_rate = flt(100) * flt(si.plc_conversion_rate)

		si.items[0].price_list_rate = price_list_rate
		si.items[0].margin_type = "Percentage"
		si.items[0].margin_rate_or_amount = 25
		si.items[0].discount_amount = 0.0
		si.items[0].discount_percentage = 0.0
		# set rate to zero, so that it is recalculated on save
		si.items[0].rate = 0
		si.save()
		self.assertEqual(si.get("items")[0].rate, flt((price_list_rate * 25) / 100 + price_list_rate))

	def test_outstanding_amount_after_advance_jv_cancellation(self):
		jv = frappe.copy_doc(self.globalTestRecords["Journal Entry"][0])
		jv.accounts[0].is_advance = "Yes"
		jv.insert()
		jv.submit()

		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][0])
		si.append(
			"advances",
			{
				"doctype": "Sales Invoice Advance",
				"reference_type": "Journal Entry",
				"reference_name": jv.name,
				"reference_row": jv.get("accounts")[0].name,
				"advance_amount": 400,
				"allocated_amount": 300,
				"remarks": jv.remark,
			},
		)
		si.insert()
		si.submit()
		si.load_from_db()

		# check outstanding after advance allocation
		self.assertEqual(
			flt(si.outstanding_amount),
			flt(si.rounded_total - si.total_advance, si.precision("outstanding_amount")),
		)

		# added to avoid Document has been modified exception
		jv = frappe.get_doc("Journal Entry", jv.name)
		jv.cancel()

		si.load_from_db()
		# check outstanding after advance cancellation
		self.assertEqual(
			flt(si.outstanding_amount),
			flt(si.rounded_total + si.total_advance, si.precision("outstanding_amount")),
		)

	def test_outstanding_amount_after_advance_payment_entry_cancellation(self):
		"""Test impact of advance PE submission/cancellation on SI and SO."""
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		sales_order = make_sales_order(item_code="138-CMS Shoe", qty=1, price_list_rate=500)
		pe = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Receive",
				"party_type": "Customer",
				"party": "_Test Customer",
				"company": "_Test Company",
				"paid_from_account_currency": "INR",
				"paid_to_account_currency": "INR",
				"source_exchange_rate": 1,
				"target_exchange_rate": 1,
				"reference_no": "1",
				"reference_date": nowdate(),
				"received_amount": 300,
				"paid_amount": 300,
				"paid_from": "Debtors - _TC",
				"paid_to": "_Test Cash - _TC",
			}
		)
		pe.append(
			"references",
			{
				"reference_doctype": "Sales Order",
				"reference_name": sales_order.name,
				"total_amount": sales_order.grand_total,
				"outstanding_amount": sales_order.grand_total,
				"allocated_amount": 300,
			},
		)
		pe.insert()
		pe.submit()

		sales_order.reload()
		self.assertEqual(sales_order.advance_paid, 300)

		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][0])
		si.items[0].sales_order = sales_order.name
		si.items[0].so_detail = sales_order.get("items")[0].name
		si.is_pos = 0
		si.append(
			"advances",
			{
				"doctype": "Sales Invoice Advance",
				"reference_type": "Payment Entry",
				"reference_name": pe.name,
				"reference_row": pe.references[0].name,
				"advance_amount": 300,
				"allocated_amount": 300,
				"remarks": pe.remarks,
			},
		)
		si.insert()
		si.submit()

		si.reload()
		pe.reload()
		sales_order.reload()

		# Check if SO is unlinked/replaced by SI in PE & if SO advance paid is 0
		self.assertEqual(pe.references[0].reference_name, si.name)
		self.assertEqual(sales_order.advance_paid, 300.0)

		# check outstanding after advance allocation
		self.assertEqual(
			flt(si.outstanding_amount),
			flt(si.rounded_total - si.total_advance, si.precision("outstanding_amount")),
		)

		pe.cancel()
		si.reload()

		# check outstanding after advance cancellation
		self.assertEqual(
			flt(si.outstanding_amount),
			flt(si.rounded_total + si.total_advance, si.precision("outstanding_amount")),
		)

	def test_multiple_uom_in_selling(self):
		item_price = frappe.new_doc("Item Price")
		item_price.price_list = "_Test Price List"
		item_price.item_code = "_Test Item"
		item_price.price_list_rate = 100
		item_price.insert()

		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][1])
		si.items[0].uom = "_Test UOM 1"
		si.items[0].conversion_factor = None
		si.items[0].price_list_rate = None
		si.save()

		expected_values = {
			"keys": [
				"price_list_rate",
				"stock_uom",
				"uom",
				"conversion_factor",
				"rate",
				"amount",
				"base_price_list_rate",
				"base_rate",
				"base_amount",
			],
			"_Test Item": [1000, "_Test UOM", "_Test UOM 1", 10.0, 1000, 1000, 1000, 1000, 1000],
		}

		# check if the conversion_factor and price_list_rate is calculated according to uom
		for d in si.get("items"):
			for i, k in enumerate(expected_values["keys"]):
				self.assertEqual(d.get(k), expected_values[d.item_code][i])

	def test_item_wise_tax_breakup(self):
		frappe.flags.country = "United States"

		si = self.create_si_to_test_tax_breakup()

		itemised_tax_data = get_itemised_tax_breakup_data(si)

		expected_itemised_tax = [
			{
				"item": "_Test Item",
				"taxable_amount": 10000.0,
				"Service Tax": {"tax_rate": 10.0, "tax_amount": 1000.0, "taxable_amount": 10000.0},
			},
			{
				"item": "_Test Item 2",
				"taxable_amount": 5000.0,
				"Service Tax": {"tax_rate": 10.0, "tax_amount": 500.0, "taxable_amount": 5000.0},
			},
		]

		self.assertEqual(itemised_tax_data, expected_itemised_tax)

		frappe.flags.country = None

	def create_si_to_test_tax_breakup(self):
		si = create_sales_invoice(qty=100, rate=50, do_not_save=True)
		si.append(
			"items",
			{
				"item_code": "_Test Item",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 100,
				"rate": 50,
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)
		si.append(
			"items",
			{
				"item_code": "_Test Item 2",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 100,
				"rate": 50,
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)

		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Service Tax",
				"rate": 10,
			},
		)
		si.insert()
		return si

	@ERPNextTestSuite.change_settings("Selling Settings", {"sales_update_frequency": "Each Transaction"})
	def test_company_monthly_sales(self):
		from erpnext.setup.doctype.company.company import update_company_current_month_sales

		company = "_Test Company"

		update_company_current_month_sales(company)
		existing_current_month_sales = frappe.db.get_value("Company", company, "total_monthly_sales")

		si = create_sales_invoice()
		current_month_sales = frappe.db.get_value("Company", company, "total_monthly_sales")
		self.assertEqual(current_month_sales, existing_current_month_sales + si.base_grand_total)

		si.cancel()
		current_month_sales = frappe.db.get_value("Company", company, "total_monthly_sales")
		self.assertEqual(current_month_sales, existing_current_month_sales)

	@ERPNextTestSuite.change_settings("Selling Settings", {"sales_update_frequency": "Daily"})
	def test_daily_frequency_updates_company_monthly_sales(self):
		from erpnext.setup.doctype.company.company import cache_companies_monthly_sales_history

		company = "_Test Company"
		frappe.db.set_value("Company", company, "total_monthly_sales", 0)

		si = create_sales_invoice()
		# "Daily" does not refresh the figure on submit
		self.assertEqual(frappe.db.get_value("Company", company, "total_monthly_sales"), 0)

		cache_companies_monthly_sales_history()
		self.assertGreaterEqual(
			frappe.db.get_value("Company", company, "total_monthly_sales"), si.base_grand_total
		)

	def test_rounding_adjustment(self):
		si = create_sales_invoice(rate=24900, do_not_save=True)
		for tax in ["Tax 1", "Tax2"]:
			si.append(
				"taxes",
				{
					"charge_type": "On Net Total",
					"account_head": "_Test Account Service Tax - _TC",
					"description": tax,
					"rate": 14,
					"cost_center": "_Test Cost Center - _TC",
					"included_in_print_rate": 1,
				},
			)
		si.save()
		si.submit()
		self.assertEqual(si.net_total, 19453.12)
		self.assertEqual(si.grand_total, 24900)
		self.assertEqual(si.total_taxes_and_charges, 5446.88)
		self.assertEqual(si.rounding_adjustment, 0.0)

		expected_values = dict(
			(d[0], d)
			for d in [
				[si.debit_to, 24900, 0.0],
				["_Test Account Service Tax - _TC", 0.0, 5446.88],
				["Sales - _TC", 0.0, 19453.12],
				["Round Off - _TC", 0.01, 0.0],
			]
		)

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["account", "debit", "credit"],
			order_by="account asc",
		)

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account][0], gle.account)
			self.assertEqual(expected_values[gle.account][1], gle.debit)
			self.assertEqual(expected_values[gle.account][2], gle.credit)

	def test_rounding_adjustment_in_foreign_currency(self):
		"""The receivable is posted at the base rounded total and the round off at the base
		adjustment, so the entries balance without a second round off."""
		frappe.db.set_value("Currency", "JPY", "enabled", 1)
		frappe.get_doc(
			{
				"doctype": "Currency Exchange",
				"date": today(),
				"from_currency": "JPY",
				"to_currency": "INR",
				"exchange_rate": 0.567,
			}
		).insert()
		debit_to = create_account(
			account_name="_Test Receivable JPY",
			parent_account="Accounts Receivable - _TC",
			company="_Test Company",
			account_currency="JPY",
			account_type="Receivable",
		)
		if not frappe.db.exists("Customer", "_Test Customer JPY"):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": "_Test Customer JPY",
					"customer_group": "_Test Customer Group",
					"territory": "_Test Territory",
					"default_currency": "JPY",
				}
			).insert()

		si = create_sales_invoice(
			customer="_Test Customer JPY",
			currency="JPY",
			conversion_rate=0.567,
			debit_to=debit_to,
			rate=1701.4,
		)

		self.assertEqual(si.rounded_total, 1701)
		self.assertEqual(si.rounding_adjustment, -0.4)
		self.assertEqual(si.base_grand_total, 964.69)
		self.assertEqual(si.base_rounding_adjustment, -0.22)
		self.assertEqual(si.base_rounded_total, 964.47)

		round_off_account = get_default_account(si.company, ROUND_OFF)
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["account", "debit", "credit", "debit_in_account_currency"],
			order_by="account asc",
		)
		expected_values = {
			debit_to: [964.47, 0.0],
			round_off_account: [0.22, 0.0],
			"Sales - _TC": [0.0, 964.69],
		}
		self.assertEqual({gle.account for gle in gl_entries}, set(expected_values))
		for gle in gl_entries:
			self.assertEqual([gle.debit, gle.credit], expected_values[gle.account])
			if gle.account == round_off_account:
				# the round off account is in company currency, so both amounts are the base adjustment
				self.assertEqual(gle.debit_in_account_currency, 0.22)

		payment = get_payment_entry(
			si.doctype,
			si.name,
			bank_account="_Test Cash - _TC",
			bank_amount=964.47,
		)
		payment.source_exchange_rate = si.conversion_rate
		payment.insert()
		payment.submit()
		si.reload()
		self.assertEqual(si.outstanding_amount, 0)
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"account": debit_to, "voucher_no": ["in", [si.name, payment.name]], "is_cancelled": 0},
			fields=["debit", "credit", "debit_in_account_currency", "credit_in_account_currency"],
		)
		self.assertAlmostEqual(sum(gle.debit - gle.credit for gle in gl_entries), 0, places=2)
		self.assertAlmostEqual(
			sum(gle.debit_in_account_currency - gle.credit_in_account_currency for gle in gl_entries),
			0,
			places=2,
		)
		self.assertAlmostEqual(
			sum(
				frappe.get_all(
					"Payment Ledger Entry",
					filters={"against_voucher_no": si.name, "delinked": 0},
					pluck="amount",
				)
			),
			0,
			places=2,
		)
		payment.cancel()
		si.reload()
		self.assertEqual(si.outstanding_amount, 1701)
		si.cancel()

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_rounding_adjustment_2(self):
		si = create_sales_invoice(rate=400, do_not_save=True)
		for rate in [400.25, 600.30, 100.65]:
			si.append(
				"items",
				{
					"item_code": "_Test Item",
					"warehouse": "_Test Warehouse - _TC",
					"qty": 1,
					"rate": rate,
					"income_account": "Sales - _TC",
					"cost_center": "_Test Cost Center - _TC",
				},
			)
		for tax_account in ["_Test Account VAT - _TC", "_Test Account Service Tax - _TC"]:
			si.append(
				"taxes",
				{
					"charge_type": "On Net Total",
					"account_head": tax_account,
					"description": tax_account,
					"rate": 9,
					"cost_center": "_Test Cost Center - _TC",
					"included_in_print_rate": 1,
				},
			)
		si.save()
		si.submit()
		self.assertEqual(si.net_total, si.base_net_total)
		self.assertEqual(si.net_total, 1272.20)
		self.assertEqual(si.grand_total, 1501.20)
		self.assertEqual(si.total_taxes_and_charges, 229)
		self.assertEqual(si.rounding_adjustment, -0.20)

		round_off_account = get_default_account("_Test Company", ROUND_OFF)
		expected_values = {
			"_Test Account Service Tax - _TC": [0.0, 114.50],
			"_Test Account VAT - _TC": [0.0, 114.50],
			si.debit_to: [1501, 0.0],
			round_off_account: [0.20, 0.0],
			"Sales - _TC": [0.0, 1272.20],
		}

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["account", {"SUM": "debit", "as": "debit"}, {"SUM": "credit", "as": "credit"}],
			group_by="account",
			order_by="account asc",
		)

		for gle in gl_entries:
			expected_account_values = expected_values[gle.account]
			self.assertEqual(expected_account_values[0], gle.debit)
			self.assertEqual(expected_account_values[1], gle.credit)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_rounding_adjustment_3(self):
		si = create_sales_invoice(do_not_save=True)
		si.items = []
		for d in [(1122, 2), (1122.01, 1), (1122.01, 1)]:
			si.append(
				"items",
				{
					"item_code": "_Test Item",
					"gst_hsn_code": "999800",
					"warehouse": "_Test Warehouse - _TC",
					"qty": d[1],
					"rate": d[0],
					"income_account": "Sales - _TC",
					"cost_center": "_Test Cost Center - _TC",
				},
			)
		for tax_account in ["_Test Account VAT - _TC", "_Test Account Service Tax - _TC"]:
			si.append(
				"taxes",
				{
					"charge_type": "On Net Total",
					"account_head": tax_account,
					"description": tax_account,
					"rate": 6,
					"cost_center": "_Test Cost Center - _TC",
					"included_in_print_rate": 1,
				},
			)

		si.cost_center = "_Test Cost Center 2 - _TC"
		si.location = "Block 1"

		si.save()
		si.submit()
		self.assertEqual(si.net_total, si.base_net_total)
		self.assertEqual(si.net_total, 4007.16)
		self.assertEqual(si.grand_total, 4488.02)
		self.assertEqual(si.total_taxes_and_charges, 480.86)
		self.assertEqual(si.rounding_adjustment, -0.02)

		round_off_account = get_default_account("_Test Company", ROUND_OFF)
		expected_values = dict(
			(d[0], d)
			for d in [
				[si.debit_to, 4488.0, 0.0],
				["_Test Account Service Tax - _TC", 0.0, 240.43],
				["_Test Account VAT - _TC", 0.0, 240.43],
				["Sales - _TC", 0.0, 4007.16],
				[round_off_account, 0.02, 0.0],
			]
		)

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["account", {"SUM": "debit", "as": "debit"}, {"SUM": "credit", "as": "credit"}],
			group_by="account",
			order_by="account asc",
		)

		debit_credit_diff = 0
		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account][0], gle.account)
			self.assertEqual(expected_values[gle.account][1], gle.debit)
			self.assertEqual(expected_values[gle.account][2], gle.credit)
			debit_credit_diff += gle.debit - gle.credit

		# Postgres returns DECIMAL columns as float (DEC2FLOAT), so a debit-credit sum carries a
		# tiny FP residue where MariaDB's DECIMAL arithmetic is exact; assert it's ~0.
		self.assertAlmostEqual(debit_credit_diff, 0)

		round_off_gle = frappe.db.get_value(
			"GL Entry",
			{"voucher_type": "Sales Invoice", "voucher_no": si.name, "account": "Round Off - _TC"},
			["cost_center", "location"],
			as_dict=1,
		)

		if round_off_gle:
			self.assertEqual(round_off_gle.cost_center, "_Test Cost Center 2 - _TC")
			self.assertEqual(round_off_gle.location, "Block 1")

	def test_sales_invoice_with_shipping_rule(self):
		from erpnext.accounts.doctype.shipping_rule.test_shipping_rule import create_shipping_rule

		shipping_rule = create_shipping_rule(
			shipping_rule_type="Selling", shipping_rule_name="Shipping Rule - Sales Invoice Test"
		)

		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][2])

		si.shipping_rule = shipping_rule.name
		si.insert()
		si.save()

		self.assertEqual(si.net_total, 1250)

		self.assertEqual(si.total_taxes_and_charges, 577.05)
		self.assertEqual(si.grand_total, 1827.05)

	def test_create_invoice_without_terms(self):
		si = create_sales_invoice(do_not_save=1)
		self.assertFalse(si.get("payment_schedule"))

		si.insert()
		self.assertTrue(si.get("payment_schedule"))

	def test_duplicate_due_date_in_terms(self):
		si = create_sales_invoice(do_not_save=1)
		si.append("payment_schedule", dict(due_date="2017-01-01", invoice_portion=50.00, payment_amount=50))
		si.append("payment_schedule", dict(due_date="2017-01-01", invoice_portion=50.00, payment_amount=50))

		self.assertRaises(frappe.ValidationError, si.insert)

	def test_standalone_return_updates_paid_invoice_status(self):
		invoice = create_sales_invoice(qty=2, rate=100)
		payment = get_payment_entry(invoice.doctype, invoice.name, bank_account="_Test Bank - _TC")
		payment.reference_no = "Return status test"
		payment.reference_date = nowdate()
		payment.insert()
		payment.submit()
		invoice.reload()
		self.assertEqual(invoice.status, "Paid")
		self.assertEqual(invoice.outstanding_amount, 0)

		return_invoice = make_return_doc(invoice.doctype, invoice.name)
		return_invoice.update_outstanding_for_self = 1
		return_invoice.insert()
		return_invoice.submit()

		invoice.reload()
		self.assertEqual(invoice.status, "Credit Note Issued")
		self.assertEqual(invoice.outstanding_amount, 0)
		self.assertEqual(return_invoice.outstanding_amount, -invoice.grand_total)

		return_invoice.cancel()
		invoice.reload()
		self.assertEqual(invoice.status, "Paid")
		self.assertEqual(invoice.outstanding_amount, 0)

	def test_credit_note(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		si = create_sales_invoice(item_code="_Test Item", qty=(5 * -1), rate=500, is_return=1)

		outstanding_amount = get_outstanding_amount(
			si.doctype, si.name, "Debtors - _TC", si.customer, "Customer"
		)

		self.assertEqual(si.outstanding_amount, outstanding_amount)

		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = si.currency
		pe.paid_to_account_currency = si.currency
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 1
		pe.paid_amount = si.grand_total * -1
		pe.insert()
		pe.submit()

		si_doc = frappe.get_doc("Sales Invoice", si.name)
		self.assertEqual(si_doc.outstanding_amount, 0)

	def test_sales_invoice_with_cost_center(self):
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center

		cost_center = "_Test Cost Center for BS Account - _TC"
		create_cost_center(cost_center_name="_Test Cost Center for BS Account", company="_Test Company")

		si = create_sales_invoice_against_cost_center(cost_center=cost_center, debit_to="Debtors - _TC")
		self.assertEqual(si.cost_center, cost_center)

		expected_values = {
			"Debtors - _TC": {"cost_center": cost_center},
			"Sales - _TC": {"cost_center": cost_center},
		}

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=[
				"account",
				"cost_center",
				"account_currency",
				"debit",
				"credit",
				"debit_in_account_currency",
				"credit_in_account_currency",
			],
			order_by="account asc",
		)

		self.assertTrue(gl_entries)

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account]["cost_center"], gle.cost_center)

	def test_sales_invoice_with_project_link(self):
		from erpnext.projects.doctype.project.test_project import make_project

		project = make_project(
			{
				"project_name": "Sales Invoice Project",
				"project_template_name": "Test Project Template",
				"start_date": "2020-01-01",
			}
		)
		item_project = make_project(
			{
				"project_name": "Sales Invoice Item Project",
				"project_template_name": "Test Project Template",
				"start_date": "2019-06-01",
			}
		)

		sales_invoice = create_sales_invoice(do_not_save=1)
		sales_invoice.items[0].project = item_project.name
		sales_invoice.project = project.name

		sales_invoice.submit()

		expected_values = {
			"Debtors - _TC": {"project": project.name},
			"Sales - _TC": {"project": item_project.name},
		}

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": sales_invoice.name},
			fields=[
				"account",
				"cost_center",
				"project",
				"account_currency",
				"debit",
				"credit",
				"debit_in_account_currency",
				"credit_in_account_currency",
			],
			order_by="account asc",
		)

		self.assertTrue(gl_entries)

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account]["project"], gle.project)

	def test_sales_invoice_without_cost_center(self):
		cost_center = "_Test Cost Center - _TC"
		si = create_sales_invoice(debit_to="Debtors - _TC")

		expected_values = {
			"Debtors - _TC": {"cost_center": None},
			"Sales - _TC": {"cost_center": cost_center},
		}

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=[
				"account",
				"cost_center",
				"account_currency",
				"debit",
				"credit",
				"debit_in_account_currency",
				"credit_in_account_currency",
			],
			order_by="account asc",
		)

		self.assertTrue(gl_entries)

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account]["cost_center"], gle.cost_center)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_on_recurring_keeps_terms_and_shifts_service_dates(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_terms_template

		create_payment_terms_template()
		reference = make_recurring_reference_invoice(
			"2025-01-01",
			"2025-01-31",
			[("2025-01-01", "2025-01-31"), ("2025-01-29", "2025-01-31"), ("2025-01-10", "2025-01-20")],
		)
		reference.payment_terms_template = "Test Receivable Template"
		reference.po_no = "PO-0001"
		reference.insert()

		new_invoice = make_recurring_invoice(reference, "2025-02-01", "2025-02-28")

		self.assertEqual(new_invoice.po_no, "PO-0001")
		self.assertEqual(new_invoice.payment_terms_template, "Test Receivable Template")
		self.assertEqual(
			[getdate(row.due_date) for row in new_invoice.payment_schedule],
			[getdate("2025-02-02"), getdate("2025-02-03")],
		)
		self.assertEqual(
			[(getdate(row.service_start_date), getdate(row.service_end_date)) for row in new_invoice.items],
			[
				(getdate("2025-02-01"), getdate("2025-02-28")),
				(getdate("2025-02-28"), getdate("2025-02-28")),
				(getdate("2025-02-10"), getdate("2025-02-20")),
			],
		)

	def test_on_recurring_keeps_service_dates_in_shorter_period(self):
		# Auto Repeat without frappe/frappe#44189 moves 30-31 Jan to 28-28 Feb, then to 28-28 Mar
		reference = make_recurring_reference_invoice(
			"2025-01-30", "2025-01-31", [("2025-01-30", "2025-01-31")]
		)
		reference.insert()

		for from_date, to_date in [("2025-02-28", "2025-02-28"), ("2025-03-28", "2025-03-28")]:
			new_invoice = make_recurring_invoice(reference, from_date, to_date)
			self.assertEqual(
				(
					getdate(new_invoice.items[0].service_start_date),
					getdate(new_invoice.items[0].service_end_date),
				),
				(getdate(from_date), getdate(to_date)),
			)

	def test_on_recurring_keeps_service_dates_after_period_end_ordered(self):
		# Auto Repeat moves the period 30 Jan-26 Feb to 27 Feb-29 Mar
		reference = make_recurring_reference_invoice(
			"2025-01-30", "2025-02-26", [("2025-02-26", "2025-02-27")]
		)
		reference.insert()

		new_invoice = make_recurring_invoice(reference, "2025-02-27", "2025-03-29")

		self.assertEqual(
			(
				getdate(new_invoice.items[0].service_start_date),
				getdate(new_invoice.items[0].service_end_date),
			),
			(getdate("2025-03-29"), getdate("2025-03-30")),
		)

	def test_on_recurring_keeps_short_service_range_after_period_end(self):
		# Auto Repeat builds the full next month after a half-month period
		reference = make_recurring_reference_invoice(
			"2025-01-01", "2025-01-15", [("2025-01-20", "2025-01-25")]
		)
		reference.insert()

		new_invoice = make_recurring_invoice(reference, "2025-02-01", "2025-02-28")

		self.assertEqual(
			(
				getdate(new_invoice.items[0].service_start_date),
				getdate(new_invoice.items[0].service_end_date),
			),
			(getdate("2025-02-20"), getdate("2025-02-25")),
		)

	def test_on_recurring_keeps_service_end_at_month_end(self):
		# Billing in advance: the January invoice covers the service in February
		reference = make_recurring_reference_invoice(
			"2025-01-01", "2025-01-31", [("2025-02-01", "2025-02-28")]
		)
		reference.insert()

		new_invoice = make_recurring_invoice(reference, "2025-02-01", "2025-02-28")

		self.assertEqual(
			(
				getdate(new_invoice.items[0].service_start_date),
				getdate(new_invoice.items[0].service_end_date),
			),
			(getdate("2025-03-01"), getdate("2025-03-31")),
		)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"allow_stale": 1})
	def test_on_recurring_refreshes_exchange_rate(self):
		for date, exchange_rate in (("2025-01-01", 80), ("2025-02-01", 85)):
			frappe.get_doc(
				{
					"doctype": "Currency Exchange",
					"date": date,
					"from_currency": "USD",
					"to_currency": "INR",
					"exchange_rate": exchange_rate,
					"for_selling": 1,
				}
			).insert()

		reference = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=80,
			posting_date="2025-01-01",
			do_not_submit=True,
		)

		new_invoice = make_recurring_invoice(reference, "2025-02-01", "2025-02-28")

		self.assertEqual(new_invoice.conversion_rate, 85)
		self.assertEqual(new_invoice.base_grand_total, new_invoice.grand_total * 85)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Days", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_deferred_revenue(self):
		deferred_account = create_account(
			account_name="Deferred Revenue",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.item_defaults[0].deferred_revenue_account = deferred_account
		item.no_of_months = 12
		item.save()

		si = create_sales_invoice(item=item.name, posting_date="2019-01-10", do_not_submit=True)
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2019-01-10"
		si.items[0].service_end_date = "2019-03-15"
		si.items[0].deferred_revenue_account = deferred_account
		si.save()
		si.submit()

		pda1 = frappe.get_doc(
			doctype="Process Deferred Accounting",
			posting_date=nowdate(),
			start_date="2019-01-01",
			end_date="2019-03-31",
			type="Income",
			company="_Test Company",
		)

		pda1.insert()
		pda1.submit()

		expected_gle = [
			[deferred_account, 33.85, 0.0, "2019-01-31"],
			["Sales - _TC", 0.0, 33.85, "2019-01-31"],
			[deferred_account, 43.08, 0.0, "2019-02-28"],
			["Sales - _TC", 0.0, 43.08, "2019-02-28"],
			[deferred_account, 23.07, 0.0, "2019-03-15"],
			["Sales - _TC", 0.0, 23.07, "2019-03-15"],
		]

		check_gl_entries(self, si.name, expected_gle, "2019-01-30")

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Days", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_deferred_revenue_with_service_stop_date_in_processed_period(self):
		deferred_account = create_account(
			account_name="Deferred Revenue",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.item_defaults[0].deferred_revenue_account = deferred_account
		item.no_of_months = 12
		item.save()

		si = create_sales_invoice(item=item.name, posting_date="2019-01-01", rate=36500, do_not_submit=True)
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2019-01-01"
		si.items[0].service_end_date = "2019-12-31"
		si.items[0].deferred_revenue_account = deferred_account
		si.save()
		si.submit()

		def process_deferred_accounting(start_date, end_date):
			frappe.get_doc(
				doctype="Process Deferred Accounting",
				posting_date=end_date,
				start_date=start_date,
				end_date=end_date,
				type="Income",
				company="_Test Company",
			).submit()

		process_deferred_accounting("2019-01-01", "2019-03-31")

		si.reload()
		si.items[0].service_stop_date = "2019-03-31"
		si.save()

		process_deferred_accounting("2019-04-01", "2019-12-31")

		expected_gle = [
			[deferred_account, 3100.0, 0.0, "2019-01-31"],
			["Sales - _TC", 0.0, 3100.0, "2019-01-31"],
			[deferred_account, 2800.0, 0.0, "2019-02-28"],
			["Sales - _TC", 0.0, 2800.0, "2019-02-28"],
			[deferred_account, 3100.0, 0.0, "2019-03-31"],
			["Sales - _TC", 0.0, 3100.0, "2019-03-31"],
			[deferred_account, 27500.0, 0.0, "2019-04-01"],
			["Sales - _TC", 0.0, 27500.0, "2019-04-01"],
		]

		check_gl_entries(self, si.name, expected_gle, "2019-01-31")

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"automatically_process_deferred_accounting_entry": 0}
	)
	def test_credit_note_for_unrecognized_deferred_revenue(self):
		for currency, discount_accounting in (("INR", 0), ("USD", 0), ("INR", 1)):
			with self.change_settings(
				"Selling Settings", {"enable_discount_accounting": discount_accounting}
			):
				for basis, (via_journal, submit_journal), returned_qty in product(
					("Days", "Months"), ((0, 0), (1, 0), (1, 1)), (1, 2)
				):
					with (
						self.subTest(
							basis=basis,
							via_journal=via_journal,
							submit_journal=submit_journal,
							returned_qty=returned_qty,
							currency=currency,
							discount_accounting=discount_accounting,
						),
						self.change_settings(
							"Accounts Settings",
							{
								"book_deferred_entries_based_on": basis,
								"book_deferred_entries_via_journal_entry": via_journal,
								"submit_journal_entries": submit_journal,
							},
						),
					):
						frappe.db.savepoint("deferred_return")
						invoice = make_recurring_reference_invoice(
							"2019-01-01", "2019-03-31", [("2019-01-01", "2019-03-31")]
						)
						invoice.items[0].qty = 2
						invoice.items[0].rate = 50
						if currency == "USD":
							invoice.customer = "_Test Customer USD"
							invoice.currency = "USD"
							invoice.conversion_rate = 60
							invoice.debit_to = "_Test Receivable USD - _TC"
						if discount_accounting:
							invoice.items[0].discount_account = create_account(
								account_name="Discount Account",
								parent_account="Indirect Expenses - _TC",
								company=invoice.company,
							)
							invoice.items[0].price_list_rate = 100
							invoice.items[0].discount_percentage = 50
						invoice.insert().submit()

						credit_note = make_return_doc("Sales Invoice", invoice.name)
						credit_note.set_posting_time = 1
						credit_note.posting_date = "2019-01-01"
						credit_note.items[0].qty = -returned_qty
						credit_note.insert().submit()

						returned_amount = 50 * returned_qty
						base_returned_amount = returned_amount * invoice.conversion_rate
						expected_entries = [
							(
								invoice.items[0].deferred_revenue_account,
								base_returned_amount,
								0,
								returned_amount,
								0,
							),
							(invoice.debit_to, 0, base_returned_amount, 0, returned_amount),
						]
						if discount_accounting:
							expected_entries += [
								(
									invoice.items[0].discount_account,
									0,
									base_returned_amount,
									0,
									returned_amount,
								),
								(
									invoice.items[0].income_account,
									base_returned_amount,
									0,
									returned_amount,
									0,
								),
							]
						self.assertCountEqual(
							frappe.get_all(
								"GL Entry",
								filters={
									"voucher_type": "Sales Invoice",
									"voucher_no": credit_note.name,
									"is_cancelled": 0,
								},
								fields=[
									"account",
									"debit",
									"credit",
									"debit_in_transaction_currency",
									"credit_in_transaction_currency",
								],
								as_list=True,
							),
							expected_entries,
						)
						returned = get_deferred_revenue_returns(invoice)[invoice.items[0].name]
						self.assertEqual(returned.base_amount, base_returned_amount)
						self.assertEqual(returned.amount, returned_amount)

						if returned_qty == 1:
							second_credit_note = make_return_doc("Sales Invoice", invoice.name)
							second_credit_note.set_posting_time = 1
							second_credit_note.posting_date = "2019-01-01"
							second_credit_note.insert().submit()
							self.assertEqual(
								get_deferred_revenue_returns(invoice)[invoice.items[0].name].amount, 100
							)
							second_credit_note.cancel()

						process = (
							frappe.get_doc(
								doctype="Process Deferred Accounting",
								company=invoice.company,
								type="Income",
								posting_date="2019-03-31",
								start_date="2019-01-01",
								end_date="2019-03-31",
							)
							.insert()
							.submit()
						)
						invoice.reload()
						self.assertEqual(
							get_already_booked_amount(invoice, invoice.items[0])[0],
							50 * (2 - returned_qty) * invoice.conversion_rate,
						)
						self.assertEqual(invoice.items[0].base_net_amount, 100 * invoice.conversion_rate)
						self.assertEqual(invoice.items[0].net_amount, 100)
						self.assertEqual(
							SalesInvoiceGLComposer(credit_note).get_item_income_account(credit_note.items[0]),
							invoice.items[0].deferred_revenue_account,
						)

						if returned_qty == 1:
							with self.assertRaisesRegex(
								frappe.ValidationError, "before cancelling this credit note"
							):
								credit_note.cancel()
							credit_note.reload()

						for name in frappe.get_all(
							"Journal Entry", {"process_deferred_accounting": process.name}, pluck="name"
						):
							journal = frappe.get_doc("Journal Entry", name)
							if journal.docstatus == 1:
								journal.cancel()
							else:
								journal.delete()
						process.cancel()
						credit_note.cancel()
						self.assertEqual(get_deferred_revenue_returns(invoice), {})
						book_deferred_income_or_expense(invoice, None, "2019-03-31")
						self.assertEqual(
							get_already_booked_amount(invoice, invoice.items[0])[0],
							100 * invoice.conversion_rate,
						)
						# Roll back each matrix case so other invoices do not enter its deferred process.
						frappe.db.rollback(save_point="deferred_return")

	@ERPNextTestSuite.change_settings("Accounts Settings", {"book_deferred_entries_based_on": "Days"})
	def test_credit_note_after_deferred_revenue_recognition(self):
		for recognition_date, (via_journal, submit_journal) in product(
			("2019-01-31", "2019-03-31"), ((0, 0), (1, 0), (1, 1))
		):
			with (
				self.subTest(
					recognition_date=recognition_date, via_journal=via_journal, submit_journal=submit_journal
				),
				self.change_settings(
					"Accounts Settings",
					{
						"book_deferred_entries_via_journal_entry": via_journal,
						"submit_journal_entries": submit_journal,
					},
				),
			):
				invoice = make_recurring_reference_invoice(
					"2019-01-01", "2019-03-31", [("2019-01-01", "2019-03-31")]
				)
				invoice.insert().submit()
				book_deferred_income_or_expense(invoice.reload(), None, recognition_date)
				credit_note = make_return_doc("Sales Invoice", invoice.name)
				credit_note.insert().submit()
				self.assertEqual(
					frappe.get_all(
						"GL Entry",
						{
							"voucher_type": "Sales Invoice",
							"voucher_no": credit_note.name,
							"is_cancelled": 0,
							"debit": [">", 0],
						},
						pluck="account",
					),
					[invoice.items[0].income_account],
				)
				self.assertEqual(get_deferred_revenue_returns(invoice), {})
				credit_note.cancel()

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{
			"automatically_process_deferred_accounting_entry": 0,
			"book_deferred_entries_based_on": "Days",
			"book_deferred_entries_via_journal_entry": 0,
		},
	)
	def test_deferred_return_account_queries(self):
		invoice = make_recurring_reference_invoice(
			"2019-01-01",
			"2019-02-28",
			[("2019-01-01", "2019-01-31")] * 5 + [("2019-02-01", "2019-02-28")] * 5,
		)
		other_account = create_account(
			account_name="Deferred Subscription Revenue",
			parent_account="Current Liabilities - _TC",
			company=invoice.company,
		)
		for index, item in enumerate(invoice.items):
			item.qty = 2
			item.rate = 50
			if index % 2:
				item.deferred_revenue_account = other_account
		invoice.insert().submit()
		credit_note = make_return_doc("Sales Invoice", invoice.name)
		for item in credit_note.items:
			item.qty = -1
		credit_note.insert()
		frappe.get_cached_doc("Sales Invoice", invoice.name)
		composer = SalesInvoiceGLComposer(credit_note)
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			for item in credit_note.items:
				self.assertEqual(composer.get_item_income_account(item), item.deferred_revenue_account)
				self.assertEqual(composer.get_item_income_account(item), item.deferred_revenue_account)
			self.assertLessEqual(queries.call_count, 5)

		book_deferred_income_or_expense(invoice.reload(), None, "2019-01-31")
		composer = SalesInvoiceGLComposer(credit_note)
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			for index, item in enumerate(credit_note.items):
				self.assertEqual(
					composer.get_item_income_account(item),
					item.income_account if index < 5 else item.deferred_revenue_account,
				)
			self.assertLessEqual(queries.call_count, 5)
		credit_note.submit()
		self.assertEqual(
			set(get_deferred_revenue_returns(invoice)), {item.name for item in invoice.items[5:]}
		)
		credit_note.cancel()

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Days", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_first_open_month_after_frozen_period_is_booked(self):
		"""Entries moved past the frozen date must not mark the next month as booked"""
		deferred_account = create_account(
			account_name="Deferred Revenue for Frozen Period",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.no_of_months = 12
		item.save()

		# 365 days at 100 a day
		si = create_sales_invoice(item=item.name, rate=36500, posting_date="2026-04-01", do_not_submit=True)
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2026-04-01"
		si.items[0].service_end_date = "2027-03-31"
		si.items[0].deferred_revenue_account = deferred_account
		si.save()
		si.submit()

		frappe.db.set_value("Company", "_Test Company", "accounts_frozen_till_date", "2026-06-30")
		for start_date, end_date in (
			("2026-04-01", "2026-06-30"),
			("2026-07-01", "2026-07-31"),
			("2026-08-01", "2026-08-31"),
		):
			frappe.get_doc(
				doctype="Process Deferred Accounting",
				posting_date=end_date,
				start_date=start_date,
				end_date=end_date,
				type="Income",
				company="_Test Company",
			).submit()

		# April to June are moved to 31 July, and July books its own 3,100
		expected_gle = [
			[deferred_account, 3000.0, 0.0, "2026-07-31"],
			["Sales - _TC", 0.0, 3000.0, "2026-07-31"],
			[deferred_account, 3100.0, 0.0, "2026-07-31"],
			["Sales - _TC", 0.0, 3100.0, "2026-07-31"],
			[deferred_account, 3000.0, 0.0, "2026-07-31"],
			["Sales - _TC", 0.0, 3000.0, "2026-07-31"],
			[deferred_account, 3100.0, 0.0, "2026-07-31"],
			["Sales - _TC", 0.0, 3100.0, "2026-07-31"],
			[deferred_account, 3100.0, 0.0, "2026-08-31"],
			["Sales - _TC", 0.0, 3100.0, "2026-08-31"],
		]
		check_gl_entries(self, si.name, expected_gle, "2026-04-02")

	def test_deferred_revenue_missing_account(self):
		si = create_sales_invoice(posting_date="2019-01-10", do_not_submit=True)
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2019-01-10"
		si.items[0].service_end_date = "2019-03-15"

		self.assertRaises(frappe.ValidationError, si.save)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Months", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_fixed_deferred_revenue(self):
		deferred_account = create_account(
			account_name="Deferred Revenue",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.deferred_revenue_account = deferred_account
		item.no_of_months = 12
		item.save()

		si = create_sales_invoice(item=item.name, posting_date="2019-01-16", rate=50000, do_not_submit=True)
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2019-01-16"
		si.items[0].service_end_date = "2019-03-31"
		si.items[0].deferred_revenue_account = deferred_account
		si.save()
		si.submit()

		pda1 = frappe.get_doc(
			doctype="Process Deferred Accounting",
			posting_date="2019-03-31",
			start_date="2019-01-01",
			end_date="2019-03-31",
			type="Income",
			company="_Test Company",
		)

		pda1.insert()
		pda1.submit()

		# 16 of 31 days in January, and March gets the rest
		expected_gle = [
			[deferred_account, 10322.58, 0.0, "2019-01-31"],
			["Sales - _TC", 0.0, 10322.58, "2019-01-31"],
			[deferred_account, 20000.0, 0.0, "2019-02-28"],
			["Sales - _TC", 0.0, 20000.0, "2019-02-28"],
			[deferred_account, 19677.42, 0.0, "2019-03-31"],
			["Sales - _TC", 0.0, 19677.42, "2019-03-31"],
		]

		check_gl_entries(self, si.name, expected_gle, "2019-01-30")

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Months", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_fixed_deferred_revenue_does_not_depend_on_run_dates(self):
		"""Two runs in one month book the same amount as one run for the month"""
		deferred_account = create_account(
			account_name="Deferred Revenue",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.no_of_months = 12
		item.save()

		si = create_sales_invoice(item=item.name, posting_date="2027-01-01", rate=12000, do_not_submit=True)
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2027-01-01"
		si.items[0].service_end_date = "2027-12-31"
		si.items[0].deferred_revenue_account = deferred_account
		si.save()
		si.submit()

		for start_date, end_date in (
			("2027-01-01", "2027-01-20"),
			("2027-01-21", "2027-01-31"),
			("2027-02-01", "2027-02-28"),
		):
			frappe.get_doc(
				doctype="Process Deferred Accounting",
				posting_date=end_date,
				start_date=start_date,
				end_date=end_date,
				type="Income",
				company="_Test Company",
			).submit()

		# 20 and 11 of 31 days of the 1,000 a month
		expected_gle = [
			[deferred_account, 645.16, 0.0, "2027-01-20"],
			["Sales - _TC", 0.0, 645.16, "2027-01-20"],
			[deferred_account, 354.84, 0.0, "2027-01-31"],
			["Sales - _TC", 0.0, 354.84, "2027-01-31"],
			[deferred_account, 1000.0, 0.0, "2027-02-28"],
			["Sales - _TC", 0.0, 1000.0, "2027-02-28"],
		]
		check_gl_entries(self, si.name, expected_gle, "2027-01-02")

	@ERPNextTestSuite.change_settings("Selling Settings", {"enable_discount_accounting": 1})
	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{"book_deferred_entries_based_on": "Days", "book_deferred_entries_via_journal_entry": 0},
	)
	def test_deferred_revenue_with_discount_accounting(self):
		deferred_account = create_account(
			account_name="Deferred Revenue",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)
		discount_account = create_account(
			account_name="Discount Account",
			parent_account="Indirect Expenses - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.item_defaults[0].deferred_revenue_account = deferred_account
		item.no_of_months = 12
		item.save()

		si = create_sales_invoice(item=item.name, posting_date="2019-01-01", rate=1000, do_not_save=True)
		si.items[0].price_list_rate = 1200
		si.items[0].discount_amount = 200
		si.items[0].discount_account = discount_account
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2019-01-01"
		si.items[0].service_end_date = "2019-03-31"
		si.items[0].deferred_revenue_account = deferred_account
		si.apply_discount_on = "Net Total"
		si.discount_amount = 100
		si.additional_discount_account = discount_account
		si.insert()
		si.submit()

		frappe.get_doc(
			doctype="Process Deferred Accounting",
			posting_date="2019-03-31",
			start_date="2019-01-01",
			end_date="2019-03-31",
			type="Income",
			company="_Test Company",
		).submit()

		balances = {}
		for gle in frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		):
			balances[gle.account] = balances.get(gle.account, 0) + gle.debit - gle.credit
		self.assertEqual(si.items[0].base_net_amount, 900)
		self.assertEqual(balances[deferred_account], 0)
		self.assertEqual(balances[discount_account], 300)
		self.assertEqual(balances[si.items[0].income_account], -1200)

	@ERPNextTestSuite.change_settings("Selling Settings", {"enable_discount_accounting": 1})
	def test_return_reverses_discount_where_original_invoice_booked_it(self):
		deferred_account = create_account(
			account_name="Deferred Revenue",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)
		discount_account = create_account(
			account_name="Discount Account",
			parent_account="Indirect Expenses - _TC",
			company="_Test Company",
		)
		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_revenue = 1
		item.item_defaults[0].deferred_revenue_account = deferred_account
		item.no_of_months = 12
		item.save()

		si = create_sales_invoice(item=item.name, posting_date="2019-01-01", rate=1000, do_not_save=True)
		si.items[0].price_list_rate = 1200
		si.items[0].discount_amount = 200
		si.items[0].discount_account = discount_account
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2019-01-01"
		si.items[0].service_end_date = "2019-03-31"
		si.items[0].deferred_revenue_account = deferred_account
		si.apply_discount_on = "Net Total"
		si.discount_amount = 100
		si.additional_discount_account = discount_account
		si.insert()
		# an invoice submitted before the discount moved to the income account
		with patch.object(SalesInvoiceGLComposer, "reverses_discount_in_deferred_revenue", return_value=True):
			si.submit()

		credit_note = make_return_doc("Sales Invoice", si.name)
		credit_note.submit()

		balances = {}
		for gle in frappe.get_all(
			"GL Entry",
			filters={
				"voucher_type": "Sales Invoice",
				"voucher_no": ["in", [si.name, credit_note.name]],
				"is_cancelled": 0,
			},
			fields=["account", "debit", "credit"],
		):
			balances[gle.account] = balances.get(gle.account, 0) + gle.debit - gle.credit
		self.assertEqual(balances[deferred_account], 0)
		self.assertEqual(balances[discount_account], 0)
		self.assertEqual(balances.get(si.items[0].income_account, 0), 0)

	def test_validate_inter_company_transaction_address_links(self):
		def _validate_address_link(address, link_doctype, link_name):
			return frappe.db.get_value(
				"Dynamic Link",
				{
					"parent": address,
					"parenttype": "Address",
					"link_doctype": link_doctype,
					"link_name": link_name,
				},
				"parent",
			)

		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			currency="USD",
			do_not_save=1,
		)

		si.selling_price_list = "_Test Price List Rest of the World"
		si.submit()

		target_doc = make_inter_company_transaction("Sales Invoice", si.name)
		target_doc.items[0].update(
			{
				"expense_account": "Cost of Goods Sold - _TC1",
				"cost_center": "Main - _TC1",
				"warehouse": "Stores - _TC1",
			}
		)
		target_doc.save()

		if target_doc.doctype in ["Purchase Invoice", "Purchase Order"]:
			for details in [
				("supplier_address", "Supplier", target_doc.supplier),
				("dispatch_address", "Company", target_doc.company),
				("shipping_address", "Company", target_doc.company),
				("billing_address", "Company", target_doc.company),
			]:
				if address := target_doc.get(details[0]):
					self.assertEqual(address, _validate_address_link(address, details[1], details[2]))
		else:
			for details in [
				("company_address", "Company", target_doc.company),
				("shipping_address_name", "Customer", target_doc.customer),
				("customer_address", "Customer", target_doc.customer),
			]:
				if address := target_doc.get(details[0]):
					self.assertEqual(address, _validate_address_link(address, details[1], details[2]))

	def test_inter_company_transaction(self):
		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			currency="USD",
			do_not_save=1,
		)

		si.selling_price_list = "_Test Price List Rest of the World"
		si.submit()

		target_doc = make_inter_company_transaction("Sales Invoice", si.name)
		target_doc.items[0].update(
			{
				"expense_account": "Cost of Goods Sold - _TC1",
				"cost_center": "Main - _TC1",
				"warehouse": "Stores - _TC1",
			}
		)
		target_doc.submit()

		self.assertEqual(target_doc.company, "_Test Company 1")
		self.assertEqual(target_doc.supplier, "_Test Internal Supplier")

	def test_no_inter_company_pi_from_si_made_from_pi(self):
		pi = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": "_Test Company 1",
				"supplier": "_Test Internal Supplier",
				"currency": "USD",
				"buying_price_list": "_Test Price List Rest of the World",
				"credit_to": "Creditors - _TC1",
				"items": [
					{
						"item_code": "_Test Item",
						"qty": 10,
						"rate": 100,
						"expense_account": "Cost of Goods Sold - _TC1",
						"cost_center": "Main - _TC1",
					}
				],
			}
		).submit()

		si = make_inter_company_transaction("Purchase Invoice", pi.name)
		si.debit_to = "Debtors - WP"
		si.items[0].update(
			{
				"income_account": "Sales - WP",
				"expense_account": "Cost of Goods Sold - WP",
				"cost_center": "Main - WP",
			}
		)
		si.submit()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"was created from",
			make_inter_company_transaction,
			"Sales Invoice",
			si.name,
		)

	def test_inter_company_purchase_invoice_drops_selling_only_terms(self):
		frappe.get_doc(
			doctype="Terms and Conditions", title="_Test Sell Only Terms", selling=1, buying=0, terms="Net 30"
		).insert()
		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			currency="USD",
			do_not_save=1,
		)
		si.selling_price_list = "_Test Price List Rest of the World"
		si.tc_name = "_Test Sell Only Terms"
		si.submit()

		pi = make_inter_company_transaction("Sales Invoice", si.name)
		pi.items[0].update(
			{
				"expense_account": "Cost of Goods Sold - _TC1",
				"cost_center": "Main - _TC1",
				"warehouse": "Stores - _TC1",
			}
		)
		pi.insert()

		self.assertFalse(pi.tc_name)
		self.assertFalse(pi.terms)

	def test_no_second_inter_company_si_from_pi(self):
		pi = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": "_Test Company 1",
				"supplier": "_Test Internal Supplier",
				"currency": "USD",
				"buying_price_list": "_Test Price List Rest of the World",
				"credit_to": "Creditors - _TC1",
				"items": [
					{
						"item_code": "_Test Item",
						"qty": 10,
						"rate": 100,
						"expense_account": "Cost of Goods Sold - _TC1",
						"cost_center": "Main - _TC1",
					}
				],
			}
		).submit()

		si = make_inter_company_transaction("Purchase Invoice", pi.name)
		si.debit_to = "Debtors - WP"
		si.items[0].update(
			{
				"income_account": "Sales - WP",
				"expense_account": "Cost of Goods Sold - WP",
				"cost_center": "Main - WP",
			}
		)
		si.submit()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"already has",
			make_inter_company_transaction,
			"Purchase Invoice",
			pi.name,
		)

	def make_cross_currency_inter_company_purchase_invoice(self):
		for doctype, party, company in (
			("Customer", "_Test Internal Customer 3", "Wind Power LLC"),
			("Supplier", "_Test Internal Supplier", "_Test Company"),
		):
			party_doc = frappe.get_doc(doctype, party)
			party_doc.append("companies", {"company": company})
			party_doc.save()

		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer 3",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			currency="USD",
			rate=100,
			do_not_save=1,
		)
		si.selling_price_list = "_Test Price List Rest of the World"
		si.submit()

		draft_pi = frappe.new_doc(
			"Purchase Invoice", company="_Test Company", conversion_rate=1, plc_conversion_rate=1
		)
		pi = make_inter_company_transaction("Sales Invoice", si.name, draft_pi)
		pi.credit_to = "_Test Payable USD - _TC"
		pi.items[0].update(
			{
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"warehouse": "Stores - _TC",
			}
		)
		return pi

	def test_inter_company_purchase_invoice_uses_buying_company_exchange_rate(self):
		pi = self.make_cross_currency_inter_company_purchase_invoice()
		pi.save()

		self.assertEqual(pi.company, "_Test Company")
		self.assertEqual(pi.currency, "USD")
		self.assertEqual(pi.conversion_rate, 62.9)
		self.assertEqual(pi.base_net_total, 6290)

	def test_inter_company_purchase_invoice_keeps_sales_invoice_currency(self):
		pi = self.make_cross_currency_inter_company_purchase_invoice()
		pi.currency = "INR"
		pi.credit_to = "Creditors - _TC"

		with self.assertRaisesRegex(frappe.ValidationError, "Currency must be"):
			pi.save()

	def test_repeat_inter_company_pi_converts_invoiced_qty_to_sales_invoice_uom(self):
		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			currency="USD",
			qty=20,
			do_not_save=1,
		)
		si.selling_price_list = "_Test Price List Rest of the World"
		si.submit()

		accounts = {"expense_account": "Cost of Goods Sold - _TC1", "cost_center": "Main - _TC1"}
		pi = make_inter_company_transaction("Sales Invoice", si.name)
		pi.items[0].update({"qty": 1, "uom": "_Test UOM 1", "conversion_factor": 10, **accounts})
		pi.submit()

		pi = make_inter_company_transaction("Sales Invoice", si.name)
		self.assertEqual(pi.items[0].qty, 10)
		pi.items[0].update(accounts)
		pi.submit()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"already been fully invoiced",
			make_inter_company_transaction,
			"Sales Invoice",
			si.name,
		)

	def test_returned_inter_company_pi_can_be_invoiced_again(self):
		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			currency="USD",
			qty=2,
			do_not_save=1,
		)
		si.selling_price_list = "_Test Price List Rest of the World"
		si.submit()

		accounts = {"expense_account": "Cost of Goods Sold - _TC1", "cost_center": "Main - _TC1"}
		pi = make_inter_company_transaction("Sales Invoice", si.name)
		pi.items[0].update(accounts)
		pi.submit()
		return_pi = make_return_doc("Purchase Invoice", pi.name).submit()

		pi = make_inter_company_transaction("Sales Invoice", si.name)
		self.assertEqual(pi.items[0].qty, 2)
		pi.items[0].update(accounts)
		pi.submit()

		self.assertRaises(OverAllowanceError, return_pi.reload().cancel)

	def test_returned_internal_pi_cannot_be_cancelled_once_invoiced_again(self):
		company = "_Test Company with perpetual inventory"
		make_stock_entry(
			item_code="_Test Item", target="Stores - TCP1", company=company, qty=1, basic_rate=100
		)
		si = create_sales_invoice(
			company=company,
			customer="_Test Internal Customer 2",
			debit_to="Debtors - TCP1",
			warehouse="Stores - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			currency="INR",
			do_not_save=1,
		)
		si.selling_price_list = "_Test Price List Rest of the World"
		si.update_stock = 1
		si.items[0].target_warehouse = "Work In Progress - TCP1"
		si.submit()

		pi = make_inter_company_transaction("Sales Invoice", si.name)
		pi.items[0].warehouse = "Finished Goods - TCP1"
		pi.submit()
		return_pi = make_return_doc("Purchase Invoice", pi.name).submit()

		pi = make_inter_company_transaction("Sales Invoice", si.name)
		pi.items[0].warehouse = "Finished Goods - TCP1"
		pi.submit()

		self.assertRaises(OverAllowanceError, return_pi.reload().cancel)

	def test_cancelling_one_partial_inter_company_pi_keeps_sales_invoice_linked_to_the_other(self):
		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			currency="USD",
			qty=2,
			do_not_save=1,
		)
		si.selling_price_list = "_Test Price List Rest of the World"
		si.submit()

		purchase_invoices = []
		for _ in range(2):
			pi = make_inter_company_transaction("Sales Invoice", si.name)
			pi.items[0].update(
				{"qty": 1, "expense_account": "Cost of Goods Sold - _TC1", "cost_center": "Main - _TC1"}
			)
			pi.submit()
			purchase_invoices.append(pi.name)

		frappe.get_doc("Purchase Invoice", purchase_invoices[1]).cancel()
		self.assertEqual(si.get_db_value("inter_company_invoice_reference"), purchase_invoices[0])

		frappe.get_doc("Purchase Invoice", purchase_invoices[0]).cancel()
		self.assertFalse(si.get_db_value("inter_company_invoice_reference"))

	def test_restrict_inter_company_pi_when_sales_invoice_qty_fully_consumed(self):
		item_code_1 = "_Test IC Item 1"
		item_code_2 = "_Test IC Item 2"

		create_item(item_code_1, is_stock_item=1)
		create_item(item_code_2, is_stock_item=1)

		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer",
			item_code=item_code_1,
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			currency="USD",
			qty=3,
			do_not_save=1,
		)
		si.selling_price_list = "_Test Price List Rest of the World"
		si.append(
			"items",
			{
				"item_code": item_code_2,
				"item_name": item_code_2,
				"description": item_code_2,
				"warehouse": "Stores - WP",
				"qty": 2,
				"uom": "Nos",
				"stock_uom": "Nos",
				"rate": 100,
				"price_list_rate": 100,
				"income_account": "Sales - WP",
				"expense_account": "Cost of Goods Sold - WP",
				"cost_center": "Main - WP",
				"conversion_factor": 1,
			},
		)

		si.submit()

		target_doc = make_inter_company_transaction("Sales Invoice", si.name)

		for item in target_doc.items:
			item.update(
				{
					"expense_account": "Cost of Goods Sold - _TC1",
					"cost_center": "Main - _TC1",
				}
			)

		target_doc.submit()
		self.assertEqual(len(target_doc.items), 2)
		self.assertEqual([item.qty for item in target_doc.items], [3, 2])
		with self.assertRaisesRegex(
			frappe.ValidationError,
			"already been fully invoiced",
		):
			make_inter_company_transaction("Sales Invoice", si.name)

	def test_inter_company_transaction_does_not_inherit_party_fields(self):
		"""
		Party-derived fields on SI (from Customer) must not leak into the mapped PI.
		"""
		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			currency="USD",
			do_not_save=1,
		)
		si.selling_price_list = "_Test Price List Rest of the World"
		si.tax_category = "_Test Tax Category 1"
		si.language = "ar"
		si.payment_terms_template = "_Test Payment Term Template"
		si.submit()

		pi = make_inter_company_transaction("Sales Invoice", si.name)

		supplier = frappe.get_doc("Supplier", "_Test Internal Supplier")
		self.assertEqual(pi.tax_category or None, supplier.tax_category or None)
		self.assertEqual(pi.language or None, supplier.language or None)
		self.assertEqual(pi.payment_terms_template or None, supplier.payment_terms or None)

	def test_inter_company_transaction_without_default_warehouse(self):
		"Check mapping (expense account) of inter company SI to PI in absence of default warehouse."
		# setup
		old_negative_stock = frappe.db.get_single_value("Stock Settings", "allow_negative_stock")
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)

		old_perpetual_inventory = erpnext.is_perpetual_inventory_enabled("_Test Company 1")
		frappe.local.enable_perpetual_inventory["_Test Company 1"] = 1
		old_inventory_account = get_default_account("_Test Company 1", INVENTORY)

		set_default_account(
			"_Test Company 1", STOCK_RECEIVED_BUT_NOT_BILLED, "Stock Received But Not Billed - _TC1"
		)
		set_default_account("_Test Company 1", INVENTORY, "Stock In Hand - _TC1")

		# companies are created with their Stores warehouse as Default Warehouse; clear it so the
		# item genuinely maps without one
		frappe.db.set_value("Company", "_Test Company 1", "default_warehouse", None)

		# begin test
		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			cost_center="Main - WP",
			currency="USD",
			update_stock=1,
			do_not_save=1,
		)
		si.selling_price_list = "_Test Price List Rest of the World"
		si.submit()

		target_doc = make_inter_company_transaction("Sales Invoice", si.name)

		# in absence of warehouse Stock Received But Not Billed is set as expense account while mapping
		# mapping is not obstructed
		self.assertIsNone(target_doc.items[0].warehouse)
		self.assertEqual(target_doc.items[0].expense_account, "Stock Received But Not Billed - _TC1")

		target_doc.items[0].update({"cost_center": "Main - _TC1"})

		# missing warehouse is validated on save, after mapping
		self.assertRaises(WarehouseMissingError, target_doc.save)

		target_doc.items[0].update({"warehouse": "Stores - _TC1"})
		target_doc.save()

		# after warehouse is set, linked account or default inventory account is set
		self.assertEqual(target_doc.items[0].expense_account, "Stock In Hand - _TC1")

		# tear down
		frappe.local.enable_perpetual_inventory["_Test Company 1"] = old_perpetual_inventory
		set_default_account("_Test Company 1", INVENTORY, old_inventory_account)
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", old_negative_stock)

	def test_sle_for_target_warehouse(self):
		make_stock_entry(
			item_code="138-CMS Shoe",
			target="Finished Goods - _TC",
			company="_Test Company",
			qty=1,
			basic_rate=500,
		)

		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][0])
		si.customer = "_Test Internal Customer 3"
		si.update_stock = 1
		si.set_warehouse = "Finished Goods - _TC"
		si.set_target_warehouse = "Stores - _TC"
		si.get("items")[0].warehouse = "Finished Goods - _TC"
		si.get("items")[0].target_warehouse = "Stores - _TC"
		si.insert()
		si.submit()

		sles = frappe.get_all(
			"Stock Ledger Entry", filters={"voucher_no": si.name}, fields=["name", "actual_qty"]
		)

		# check if both SLEs are created
		self.assertEqual(len(sles), 2)
		self.assertEqual(sum(d.actual_qty for d in sles), 0.0)

	def test_internal_transfer_gl_entry(self):
		si = create_sales_invoice(
			company="_Test Company with perpetual inventory",
			customer="_Test Internal Customer 2",
			debit_to="Debtors - TCP1",
			warehouse="Stores - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			currency="INR",
			do_not_save=1,
		)

		si.selling_price_list = "_Test Price List Rest of the World"
		si.update_stock = 1
		si.items[0].target_warehouse = "Work In Progress - TCP1"

		# Add stock to stores for successful stock transfer
		make_stock_entry(
			target="Stores - TCP1", company="_Test Company with perpetual inventory", qty=1, basic_rate=100
		)

		add_taxes(si)
		si.save()

		rate = 0.0
		for d in si.get("items"):
			rate = _get_incoming_rate(
				{
					"item_code": d.item_code,
					"warehouse": d.warehouse,
					"posting_date": si.posting_date,
					"posting_time": si.posting_time,
					"qty": -1 * flt(d.get("stock_qty")),
					"serial_and_batch_bundle": d.serial_and_batch_bundle,
					"company": si.company,
					"voucher_type": "Sales Invoice",
					"voucher_no": si.name,
					"allow_zero_valuation": d.get("allow_zero_valuation"),
					"voucher_detail_no": d.name,
				},
				raise_error_if_no_rate=False,
			)

			rate = flt(rate, 2)

		si.submit()

		target_doc = make_inter_company_transaction("Sales Invoice", si.name)
		target_doc.company = "_Test Company with perpetual inventory"
		target_doc.items[0].warehouse = "Finished Goods - TCP1"
		add_taxes(target_doc)
		target_doc.save()
		target_doc.submit()

		tax_amount = flt(rate * (12 / 100), 2)
		si_gl_entries = [
			["_Test Account Excise Duty - TCP1", 0.0, tax_amount, nowdate()],
			["Unrealized Profit - TCP1", tax_amount, 0.0, nowdate()],
		]

		check_gl_entries(self, si.name, si_gl_entries, add_days(nowdate(), -1))

		pi_gl_entries = [
			["_Test Account Excise Duty - TCP1", tax_amount, 0.0, nowdate()],
			["Unrealized Profit - TCP1", 0.0, tax_amount, nowdate()],
		]

		# Sale and Purchase both should be at valuation rate
		self.assertEqual(si.items[0].rate, rate)
		self.assertEqual(target_doc.items[0].rate, rate)

		check_gl_entries(
			self, target_doc.name, pi_gl_entries, add_days(nowdate(), -1), voucher_type="Purchase Invoice"
		)

	def test_amended_internal_purchase_invoice_keeps_its_sales_invoice(self):
		si, pi = make_internal_sales_and_purchase_invoice()
		pi.cancel()
		pi.reload()

		amended_pi = frappe.copy_doc(pi)
		amended_pi.amended_from = pi.name
		amended_pi.submit()

		self.assertEqual(amended_pi.inter_company_invoice_reference, si.name)
		self.assertEqual(si.get_db_value("inter_company_invoice_reference"), amended_pi.name)

	def test_amended_sales_invoice_drops_its_cancelled_purchase_invoice(self):
		si, pi = make_internal_sales_and_purchase_invoice()
		si.reload()
		si.cancel()
		pi.reload()
		pi.cancel()
		si.reload()

		amended_si = frappe.copy_doc(si)
		amended_si.amended_from = si.name
		amended_si.submit()

		self.assertFalse(amended_si.inter_company_invoice_reference)

	def test_internal_transfer_gl_precision_issues(self):
		# Make a stock queue of an item with two valuations

		# Remove all existing stock for this
		if get_stock_balance("_Test Internal Transfer Item", "Stores - TCP1", "2022-04-10"):
			create_stock_reconciliation(
				item_code="_Test Internal Transfer Item",
				warehouse="Stores - TCP1",
				qty=0,
				rate=0,
				company="_Test Company with perpetual inventory",
				expense_account="Stock Adjustment - TCP1"
				if frappe.get_all("Stock Ledger Entry")
				else "Temporary Opening - TCP1",
				posting_date="2020-04-10",
				posting_time="14:00",
			)

		make_stock_entry(
			item_code="_Test Internal Transfer Item",
			target="Stores - TCP1",
			qty=9000000,
			basic_rate=52.0,
			posting_date="2020-04-10",
			posting_time="14:00",
		)
		make_stock_entry(
			item_code="_Test Internal Transfer Item",
			target="Stores - TCP1",
			qty=60000000,
			basic_rate=52.349777,
			posting_date="2020-04-10",
			posting_time="14:00",
		)

		# Make an internal transfer Sales Invoice Stock in non stock uom to check
		# for rounding errors while converting to stock uom
		si = create_sales_invoice(
			company="_Test Company with perpetual inventory",
			customer="_Test Internal Customer 2",
			item_code="_Test Internal Transfer Item",
			qty=5000000,
			uom="Box",
			debit_to="Debtors - TCP1",
			warehouse="Stores - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			currency="INR",
			do_not_save=1,
		)

		# Check GL Entries with precision
		si.update_stock = 1
		si.items[0].target_warehouse = "Work In Progress - TCP1"
		si.items[0].conversion_factor = 10
		si.save()
		si.submit()

		# Check if adjustment entry is created
		self.assertFalse(
			frappe.db.exists(
				"GL Entry",
				{
					"voucher_type": "Sales Invoice",
					"voucher_no": si.name,
					"remarks": "Rounding gain/loss Entry for Stock Transfer",
				},
			)
		)

	def test_item_tax_net_range(self):
		item = create_item("T Shirt")

		item.set("taxes", [])
		item.append(
			"taxes",
			{
				"item_tax_template": "_Test Account Excise Duty @ 10 - _TC",
				"minimum_net_rate": 0,
				"maximum_net_rate": 500,
			},
		)

		item.append(
			"taxes",
			{
				"item_tax_template": "_Test Account Excise Duty @ 12 - _TC",
				"minimum_net_rate": 501,
				"maximum_net_rate": 1000,
			},
		)

		item.save()

		sales_invoice = create_sales_invoice(item="T Shirt", rate=700, do_not_submit=True)
		item_tax_map = get_item_tax_map(
			doc=sales_invoice,
			tax_template=sales_invoice.items[0].item_tax_template,
		)

		self.assertEqual(sales_invoice.items[0].item_tax_template, "_Test Account Excise Duty @ 12 - _TC")
		self.assertEqual(sales_invoice.items[0].item_tax_rate, item_tax_map)

		# Apply discount
		sales_invoice.apply_discount_on = "Net Total"
		sales_invoice.discount_amount = 300
		sales_invoice.save()

		item_tax_map = get_item_tax_map(
			doc=sales_invoice,
			tax_template=sales_invoice.items[0].item_tax_template,
		)

		self.assertEqual(sales_invoice.items[0].item_tax_template, "_Test Account Excise Duty @ 10 - _TC")
		self.assertEqual(sales_invoice.items[0].item_tax_rate, item_tax_map)

	def test_item_tax_template_change_with_grand_total_discount(self):
		"""
		Test that when item tax template changes due to discount on Grand Total,
		the tax calculations are consistent.
		"""
		item = create_item("Test Item With Multiple Tax Templates")

		item.set("taxes", [])
		item.append(
			"taxes",
			{
				"item_tax_template": "_Test Account Excise Duty @ 10 - _TC",
				"minimum_net_rate": 0,
				"maximum_net_rate": 500,
			},
		)

		item.append(
			"taxes",
			{
				"item_tax_template": "_Test Account Excise Duty @ 12 - _TC",
				"minimum_net_rate": 501,
				"maximum_net_rate": 1000,
			},
		)

		item.save()

		si = create_sales_invoice(item=item.name, rate=700, do_not_save=True)
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Excise Duty - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Excise Duty",
				"rate": 0,
			},
		)
		si.insert()

		self.assertEqual(si.items[0].item_tax_template, "_Test Account Excise Duty @ 12 - _TC")

		si.apply_discount_on = "Grand Total"
		si.discount_amount = 300
		si.save()

		# Verify template changed to 10%
		self.assertEqual(si.items[0].item_tax_template, "_Test Account Excise Duty @ 10 - _TC")
		self.assertEqual(si.taxes[0].tax_amount, 70)  # 10% of 700
		self.assertEqual(si.grand_total, 470)  # 700 + 70 - 300

		si.submit()

	@ERPNextTestSuite.change_settings("Selling Settings", {"enable_discount_accounting": 1})
	def test_sales_invoice_with_discount_accounting_enabled(self):
		discount_account = create_account(
			account_name="Discount Account",
			parent_account="Indirect Expenses - _TC",
			company="_Test Company",
		)
		si = create_sales_invoice(discount_account=discount_account, discount_percentage=10, rate=90)

		expected_gle = [
			["Debtors - _TC", 90.0, 0.0, nowdate()],
			["Discount Account - _TC", 10.0, 0.0, nowdate()],
			["Sales - _TC", 0.0, 100.0, nowdate()],
		]

		check_gl_entries(self, si.name, expected_gle, add_days(nowdate(), -1))

	@ERPNextTestSuite.change_settings("Selling Settings", {"enable_discount_accounting": 1})
	def test_additional_discount_for_sales_invoice_with_discount_accounting_enabled(self):
		from erpnext.accounts.doctype.repost_accounting_ledger.test_repost_accounting_ledger import (
			update_repost_settings,
		)

		update_repost_settings()

		additional_discount_account = create_account(
			account_name="Discount Account",
			parent_account="Indirect Expenses - _TC",
			company="_Test Company",
		)

		create_account(
			account_name="TDS Payable",
			account_type="Tax",
			parent_account="Duties and Taxes - _TC",
			company="_Test Company",
		)

		si = create_sales_invoice(parent_cost_center="Main - _TC", do_not_save=1)
		si.apply_discount_on = "Grand Total"
		si.additional_discount_account = additional_discount_account
		si.additional_discount_percentage = 20
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account VAT - _TC",
				"cost_center": "Main - _TC",
				"description": "Test",
				"rate": 10,
			},
		)
		si.submit()

		expected_gle = [
			["_Test Account VAT - _TC", 0.0, 10.0, nowdate()],
			["Debtors - _TC", 88, 0.0, nowdate()],
			["Discount Account - _TC", 22.0, 0.0, nowdate()],
			["Sales - _TC", 0.0, 100.0, nowdate()],
		]

		check_gl_entries(self, si.name, expected_gle, add_days(nowdate(), -1))

		# Update Invoice post submit and then check GL Entries again

		si.load_from_db()
		si.items[0].income_account = "Service - _TC"
		si.additional_discount_account = "_Test Account Sales - _TC"
		si.taxes[0].account_head = "TDS Payable - _TC"
		# Ledger reposted implicitly upon 'Update After Submit'
		si.save()

		expected_gle = [
			["_Test Account Sales - _TC", 22.0, 0.0, nowdate()],
			["Debtors - _TC", 88, 0.0, nowdate()],
			["Service - _TC", 0.0, 100.0, nowdate()],
			["TDS Payable - _TC", 0.0, 10.0, nowdate()],
		]

		check_gl_entries(self, si.name, expected_gle, add_days(nowdate(), -1))

		# cases where distributed discount amount is not set
		frappe.db.set_value(
			"Sales Invoice Item",
			{"name": ["in", [d.name for d in si.items]]},
			"distributed_discount_amount",
			0,
		)

		si.load_from_db()
		si.additional_discount_account = additional_discount_account
		# Ledger reposted implicitly upon 'Update After Submit'
		si.save()

		expected_gle = [
			["Debtors - _TC", 88, 0.0, nowdate()],
			["Discount Account - _TC", 22.0, 0.0, nowdate()],
			["Service - _TC", 0.0, 100.0, nowdate()],
			["TDS Payable - _TC", 0.0, 10.0, nowdate()],
		]

		check_gl_entries(self, si.name, expected_gle, add_days(nowdate(), -1))

	def test_asset_depreciation_on_sale_with_pro_rata(self):
		"""
		Tests if an Asset set to depreciate yearly on June 30, that gets sold on Sept 30, creates an additional depreciation entry on its date of sale.
		"""

		asset = create_asset(item_code="Macbook Pro", calculate_depreciation=1, submit=1)
		post_depreciation_entries(getdate("2021-09-30"))

		create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=90000, posting_date=getdate("2021-09-30")
		)
		asset.load_from_db()

		expected_values = [
			["2020-06-30", 1366.12, 1366.12],
			["2021-06-30", 20000.0, 21366.12],
			["2021-09-30", 5041.1, 26407.22],
		]

		for i, schedule in enumerate(get_depr_schedule(asset.name, "Active")):
			self.assertEqual(getdate(expected_values[i][0]), schedule.schedule_date)
			self.assertEqual(expected_values[i][1], schedule.depreciation_amount)
			self.assertEqual(expected_values[i][2], schedule.accumulated_depreciation_amount)
			self.assertTrue(schedule.journal_entry)

	def test_asset_depreciation_on_sale_without_pro_rata(self):
		"""
		Tests if an Asset set to depreciate yearly on Dec 31, that gets sold on Dec 31 after two years, created an additional depreciation entry on its date of sale.
		"""

		asset = create_asset(
			item_code="Macbook Pro",
			calculate_depreciation=1,
			available_for_use_date=getdate("2019-12-31"),
			total_number_of_depreciations=3,
			expected_value_after_useful_life=10000,
			depreciation_start_date=getdate("2020-12-31"),
			submit=1,
		)

		post_depreciation_entries(getdate("2021-09-30"))

		create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=90000, posting_date=getdate("2021-12-31")
		)
		asset.load_from_db()

		expected_values = [["2020-12-31", 30000, 30000], ["2021-12-31", 30000, 60000]]

		for i, schedule in enumerate(get_depr_schedule(asset.name, "Active")):
			self.assertEqual(getdate(expected_values[i][0]), schedule.schedule_date)
			self.assertEqual(expected_values[i][1], schedule.depreciation_amount)
			self.assertEqual(expected_values[i][2], schedule.accumulated_depreciation_amount)
			self.assertTrue(schedule.journal_entry)

	def test_fixed_asset_sale_validations(self):
		asset = create_asset(item_code="Macbook Pro", calculate_depreciation=0, submit=1)

		def asset_invoice(asset_name, **kwargs):
			si = create_sales_invoice(
				item_code="Macbook Pro", asset=asset_name, qty=1, rate=90000, do_not_save=True, **kwargs
			)
			si.items[0].is_fixed_asset = 1
			return si

		with self.subTest("item without an asset is rejected"):
			si = asset_invoice(None)
			self.assertRaises(frappe.ValidationError, FixedAssetService(si).validate_fixed_asset)

		with self.subTest("update stock on an asset sale is rejected"):
			si = asset_invoice(asset.name, update_stock=1)
			self.assertRaises(frappe.ValidationError, FixedAssetService(si).validate_fixed_asset)

		with self.subTest("return without return-against is rejected"):
			si = asset_invoice(asset.name, is_return=1)
			self.assertRaises(frappe.ValidationError, FixedAssetService(si).validate_fixed_asset)

		for bad_status in ("Sold", "Scrapped", "Cancelled", "Capitalized"):
			with self.subTest(f"selling a {bad_status} asset is rejected"):
				frappe.db.set_value("Asset", asset.name, "status", bad_status)
				si = asset_invoice(asset.name)
				self.assertRaises(frappe.ValidationError, FixedAssetService(si).validate_fixed_asset)
				frappe.db.set_value("Asset", asset.name, "status", "Submitted")

	def test_fixed_asset_cannot_be_added_to_multiple_invoice_rows(self):
		asset = create_asset(item_code="Macbook Pro", asset_quantity=2, calculate_depreciation=0, submit=1)
		si = create_sales_invoice(
			item_code="Macbook Pro", asset=asset.name, qty=1, rate=25000, do_not_save=True
		)
		si.items[0].is_fixed_asset = 1
		si.append(
			"items",
			{
				"item_code": "Macbook Pro",
				"asset": asset.name,
				"qty": 1,
				"rate": 25000,
				"income_account": "Sales - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)
		si.items[1].is_fixed_asset = 1

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Row #2: Asset .* is already added in another row",
			si.insert,
		)

	def test_return_can_reference_asset_on_multiple_rows(self):
		asset = create_asset(item_code="Macbook Pro", asset_quantity=2, calculate_depreciation=0, submit=1)
		si = create_sales_invoice(
			item_code="Macbook Pro",
			asset=asset.name,
			qty=1,
			rate=25000,
			is_return=1,
			return_against="_Test Legacy Sales Invoice",
			do_not_save=True,
		)
		si.items[0].is_fixed_asset = 1
		si.append(
			"items",
			{
				"item_code": "Macbook Pro",
				"asset": asset.name,
				"qty": 1,
				"rate": 25000,
				"income_account": "Sales - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)
		si.items[1].is_fixed_asset = 1

		FixedAssetService(si).validate_fixed_asset()

	def test_fixed_asset_restore_note_text(self):
		asset = frappe._dict(doctype="Asset", name="_Test Asset For Note")
		si = create_sales_invoice(do_not_save=True)

		si.is_return = 1
		self.assertIn("returned", FixedAssetService(si)._get_note_for_asset_return(asset))

		si.is_return = 0
		self.assertIn("restored", FixedAssetService(si)._get_note_for_asset_return(asset))

	def test_sales_invoice_against_supplier(self):
		from erpnext.accounts.doctype.opening_invoice_creation_tool.test_opening_invoice_creation_tool import (
			make_customer,
		)
		from erpnext.accounts.doctype.party_link.party_link import create_party_link
		from erpnext.buying.doctype.supplier.test_supplier import create_supplier

		# create a customer
		customer = make_customer(customer="_Test Common Supplier")
		# create a supplier
		supplier = create_supplier(supplier_name="_Test Common Supplier").name

		# create a party link between customer & supplier
		party_link = create_party_link("Supplier", supplier, customer)

		# enable common party accounting
		frappe.db.set_single_value("Accounts Settings", "enable_common_party_accounting", 1)

		# create a sales invoice
		si = create_sales_invoice(customer=customer, parent_cost_center="_Test Cost Center - _TC")

		# check outstanding of sales invoice
		si.reload()
		self.assertEqual(si.status, "Paid")
		self.assertEqual(flt(si.outstanding_amount), 0.0)

		# check creation of journal entry
		jv = frappe.get_all(
			"Journal Entry Account",
			{
				"account": si.debit_to,
				"party_type": "Customer",
				"party": si.customer,
				"reference_type": si.doctype,
				"reference_name": si.name,
			},
			pluck="credit_in_account_currency",
		)

		self.assertTrue(jv)
		self.assertEqual(jv[0], si.grand_total)

		party_link.delete()
		frappe.db.set_single_value("Accounts Settings", "enable_common_party_accounting", 0)

	def test_sales_invoice_against_supplier_usd_with_dimensions(self):
		from erpnext.accounts.doctype.opening_invoice_creation_tool.test_opening_invoice_creation_tool import (
			make_customer,
		)
		from erpnext.accounts.doctype.party_link.party_link import create_party_link
		from erpnext.buying.doctype.supplier.test_supplier import create_supplier

		# create a customer
		customer = make_customer(customer="_Test Common Supplier USD")
		cust_doc = frappe.get_doc("Customer", customer)
		cust_doc.default_currency = "USD"
		cust_doc.save()
		# create a supplier
		supplier = create_supplier(supplier_name="_Test Common Supplier USD").name
		supp_doc = frappe.get_doc("Supplier", supplier)
		supp_doc.default_currency = "USD"
		supp_doc.save()

		# create a party link between customer & supplier
		create_party_link("Supplier", supplier, customer)

		# enable common party accounting
		frappe.db.set_single_value("Accounts Settings", "enable_common_party_accounting", 1)

		# make the shared department dimension mandatory
		dim = frappe.get_doc("Accounting Dimension", {"document_type": "Department"})
		dim.disabled = False
		dim.dimension_defaults = []
		dim.append("dimension_defaults", {"company": "_Test Company", "mandatory_for_bs": True})
		dim.save()

		# create a sales invoice
		si = create_sales_invoice(
			customer=customer, parent_cost_center="_Test Cost Center - _TC", do_not_submit=True
		)
		si.department = "All Departments"
		si.save().submit()

		# check outstanding of sales invoice
		si.reload()
		self.assertEqual(si.status, "Paid")
		self.assertEqual(flt(si.outstanding_amount), 0.0)

		# check creation of journal entry
		jv = frappe.get_all(
			"Journal Entry Account",
			{
				"account": si.debit_to,
				"party_type": "Customer",
				"party": si.customer,
				"reference_type": si.doctype,
				"reference_name": si.name,
				"department": "All Departments",
			},
			pluck="credit_in_account_currency",
		)

		self.assertTrue(jv)
		self.assertEqual(jv[0], si.grand_total)

	def test_sales_invoice_cancel_with_common_party_advance_jv(self):
		from erpnext.accounts.doctype.opening_invoice_creation_tool.test_opening_invoice_creation_tool import (
			make_customer,
		)
		from erpnext.accounts.doctype.party_link.party_link import create_party_link
		from erpnext.buying.doctype.supplier.test_supplier import create_supplier

		# create a customer
		customer = make_customer(customer="_Test Common Supplier")
		# create a supplier
		supplier = create_supplier(supplier_name="_Test Common Supplier").name

		# create a party link between customer & supplier
		party_link = create_party_link("Supplier", supplier, customer)

		# enable common party accounting
		frappe.db.set_single_value("Accounts Settings", "enable_common_party_accounting", 1)

		# create a sales invoice
		si = create_sales_invoice(customer=customer)

		# check creation of journal entry
		jv = frappe.db.get_value(
			"Journal Entry Account",
			filters={
				"reference_type": si.doctype,
				"reference_name": si.name,
				"docstatus": 1,
			},
			fieldname="parent",
		)

		self.assertTrue(jv)

		# cancel sales invoice
		si.cancel()

		# check cancellation of journal entry
		jv_status = frappe.db.get_value("Journal Entry", jv, "docstatus")
		self.assertEqual(jv_status, 2)

		party_link.delete()
		frappe.db.set_single_value("Accounts Settings", "enable_common_party_accounting", 0)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"enable_common_party_accounting": True})
	def test_sales_invoice_return_common_party_je_has_no_negative_amounts(self):
		from erpnext.accounts.doctype.opening_invoice_creation_tool.test_opening_invoice_creation_tool import (
			make_customer,
		)
		from erpnext.accounts.doctype.party_link.party_link import create_party_link
		from erpnext.buying.doctype.supplier.test_supplier import create_supplier
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		customer = make_customer(customer="_Test Common Party Return SI")
		supplier = create_supplier(supplier_name="_Test Common Party Return SI").name
		create_party_link("Supplier", supplier, customer)

		si = create_sales_invoice(customer=customer, parent_cost_center="_Test Cost Center - _TC")

		return_si = make_return_doc(si.doctype, si.name)
		return_si.submit()

		# JE for the return should credit the supplier (primary/advance) account
		# and debit the customer (secondary/reconciliation) account — all positive amounts
		jv_accounts = frappe.get_all(
			"Journal Entry Account",
			filters={"reference_type": return_si.doctype, "reference_name": return_si.name, "docstatus": 1},
			fields=["debit_in_account_currency", "credit_in_account_currency", "account"],
		)

		self.assertTrue(jv_accounts, "Expected a Journal Entry for the return invoice")
		for row in jv_accounts:
			self.assertGreaterEqual(
				row.debit_in_account_currency,
				0,
				f"Negative debit on account {row.account}",
			)
			self.assertGreaterEqual(
				row.credit_in_account_currency,
				0,
				f"Negative credit on account {row.account}",
			)

		# Customer (secondary) account must be debited, not credited
		customer_row = next(r for r in jv_accounts if r.account == return_si.debit_to)
		self.assertGreater(customer_row.debit_in_account_currency, 0)
		self.assertEqual(customer_row.credit_in_account_currency, 0)

	def test_status_indicator(self):
		from erpnext.accounts.doctype.sales_invoice.services.status import StatusService

		si = create_sales_invoice(do_not_save=True)
		cases = [
			# outstanding, due_date, is_return -> indicator color, title
			(-50, nowdate(), 0, "gray", "Credit Note Issued"),
			(100, add_days(nowdate(), 5), 0, "orange", "Unpaid"),
			(100, add_days(nowdate(), -5), 0, "red", "Overdue"),
			(0, nowdate(), 1, "gray", "Return"),
			(0, nowdate(), 0, "green", "Paid"),
		]
		for outstanding, due_date, is_return, color, title in cases:
			with self.subTest(title=title):
				si.outstanding_amount = outstanding
				si.due_date = due_date
				si.is_return = is_return
				StatusService(si).set_indicator()
				self.assertEqual(si.indicator_color, color)
				self.assertEqual(si.indicator_title, title)

	def test_payment_statuses(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		today = nowdate()

		# Test Overdue
		si = create_sales_invoice(do_not_submit=True)
		si.payment_schedule = []
		si.append(
			"payment_schedule",
			{"due_date": add_days(today, -5), "invoice_portion": 50, "payment_amount": si.grand_total / 2},
		)
		si.append(
			"payment_schedule",
			{"due_date": add_days(today, 5), "invoice_portion": 50, "payment_amount": si.grand_total / 2},
		)
		si.submit()
		self.assertEqual(si.status, "Overdue")

		# Test payment less than due amount
		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_amount = 1
		pe.references[0].allocated_amount = pe.paid_amount
		pe.submit()
		si.reload()
		self.assertEqual(si.status, "Overdue")

		# Test Partly Paid
		pe = frappe.copy_doc(pe)
		pe.paid_amount = si.grand_total / 2
		pe.references[0].allocated_amount = pe.paid_amount
		pe.submit()
		si.reload()
		self.assertEqual(si.status, "Partly Paid")

		# Test Paid
		pe = get_payment_entry("Sales Invoice", si.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_amount = si.outstanding_amount
		pe.submit()
		si.reload()
		self.assertEqual(si.status, "Paid")

	def test_update_invoice_status(self):
		today = nowdate()

		# Sales Invoice without Payment Schedule
		si = create_sales_invoice(posting_date=add_days(today, -5))

		# Sales Invoice with Payment Schedule
		si_with_payment_schedule = create_sales_invoice(do_not_submit=True)
		si_with_payment_schedule.set(
			"payment_schedule",
			[
				{
					"due_date": add_days(today, -5),
					"invoice_portion": 50,
					"payment_amount": si_with_payment_schedule.grand_total / 2,
				},
				{
					"due_date": add_days(today, 5),
					"invoice_portion": 50,
					"payment_amount": si_with_payment_schedule.grand_total / 2,
				},
			],
		)
		si_with_payment_schedule.submit()

		for invoice in (si, si_with_payment_schedule):
			invoice.db_set("status", "Unpaid")
			update_invoice_status()
			invoice.reload()
			self.assertEqual(invoice.status, "Overdue")

			invoice.db_set("status", "Unpaid and Discounted")
			update_invoice_status()
			invoice.reload()
			self.assertEqual(invoice.status, "Overdue and Discounted")

	def test_sales_commission(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][2])
		si.sales_partner = (
			frappe.get_doc(
				{
					"doctype": "Sales Partner",
					"partner_name": "Test Invoice Commission " + frappe.generate_hash(length=10),
					"territory": "All Territories",
					"commission_rate": 0,
				}
			)
			.insert()
			.name
		)

		frappe.db.set_value("Item", si.get("items")[0].item_code, "grant_commission", 1)
		frappe.db.set_value("Item", si.get("items")[1].item_code, "grant_commission", 0)

		item = copy.deepcopy(si.get("items")[0])
		item.update(
			{
				"qty": 1,
				"rate": 500,
			}
		)

		item = copy.deepcopy(si.get("items")[1])
		item.update(
			{
				"qty": 1,
				"rate": 500,
			}
		)

		# Test valid values
		for commission_rate, total_commission in ((0, 0), (10, 50), (100, 500)):
			si.commission_rate = commission_rate
			si.save()
			self.assertEqual(si.amount_eligible_for_commission, 500)
			self.assertEqual(si.total_commission, total_commission)

		# Test invalid values
		for commission_rate in (101, -1):
			si.reload()
			si.commission_rate = commission_rate
			self.assertRaises(frappe.ValidationError, si.save)

	def test_sales_invoice_submission_post_account_freezing_date(self):
		frappe.db.set_value("Company", "_Test Company", "accounts_frozen_till_date", add_days(getdate(), 1))
		si = create_sales_invoice(do_not_save=True)
		si.posting_date = add_days(getdate(), 1)
		si.save()

		self.assertRaises(frappe.ValidationError, si.submit)
		si.posting_date = getdate()
		si.submit()
		frappe.db.set_value("Company", "_Test Company", "accounts_frozen_till_date", None)

	def test_sales_invoice_cancellation_post_account_freezing_date(self):
		si = create_sales_invoice()
		frappe.db.set_value("Company", "_Test Company", "accounts_frozen_till_date", add_days(getdate(), 1))
		try:
			self.assertRaises(frappe.ValidationError, si.cancel)
		finally:
			frappe.db.set_value("Company", "_Test Company", "accounts_frozen_till_date", None)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_over_billing_case_against_delivery_note(self):
		"""
		Test a case where duplicating the item with qty = 1 in the invoice
		allows overbilling even if it is disabled
		"""
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		dn = create_delivery_note()

		si = make_sales_invoice(dn.name)
		item_copy = frappe.copy_doc(si.items[0])
		si.save()

		si.items = []  # Clear existing items
		si.append("items", item_copy)
		si.save()

		si.append("items", item_copy)
		with self.assertRaises(frappe.ValidationError) as err:
			si.save()

		self.assertIn("cannot overbill", str(err.exception).lower())

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	def test_non_stock_item_over_billing_against_so_is_blocked(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		service_item = create_item(
			"_Test Service Item Non Stock SI",
			is_stock_item=0,
		).name

		so = make_sales_order(item_code=service_item, qty=5, rate=100)
		so.submit()

		si = make_si_from_so(so.name)
		si.items[0].qty = 10  # overbill by 100 %
		si.save()

		with self.assertRaises(frappe.ValidationError):
			si.submit()

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	def test_non_stock_item_over_billing_against_so_from_quotation_is_blocked(self):
		from erpnext.selling.doctype.quotation.mapper import make_sales_order as make_so_from_quotation
		from erpnext.selling.doctype.quotation.test_quotation import make_quotation
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so

		service_item = create_item(
			"_Test Service Item Non Stock SI Quot",
			is_stock_item=0,
		).name

		quotation = make_quotation(item_code=service_item, qty=5, rate=100)

		so = make_so_from_quotation(quotation.name)
		so.delivery_date = frappe.utils.add_days(frappe.utils.today(), 7)
		so.insert()
		so.submit()

		si = make_si_from_so(so.name)
		si.items[0].qty = 10  # overbill by 100 %
		si.save()

		with self.assertRaises(frappe.ValidationError):
			si.submit()

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"over_billing_allowance": 0, "role_allowed_to_over_bill": "Accounts Manager"}
	)
	def test_return_against_over_billed_so_is_not_blocked(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		so = make_sales_order(qty=10, rate=100)
		si = make_si_from_so(so.name)
		si.items[0].rate = 150
		si.insert()
		si.submit()
		so_detail = so.items[0].name
		self.assertEqual(frappe.db.get_value("Sales Order Item", so_detail, "billed_amt"), 1500)

		# from here on nobody may over bill
		frappe.db.set_single_value("Accounts Settings", "role_allowed_to_over_bill", None)

		for update_billed_amount in (0, 1):
			return_si = make_sales_return(si.name)
			return_si.items[0].qty = -1
			return_si.update_billed_amount_in_sales_order = update_billed_amount
			return_si.insert()
			return_si.submit()

		self.assertEqual(frappe.db.get_value("Sales Order Item", so_detail, "billed_amt"), 1350)

		# cancelling a return adds the billing back, so it is still checked
		with self.assertRaises(OverAllowanceError):
			return_si.cancel()

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_negative_rates_for_items": 1})
	def test_return_row_with_negative_rate_is_checked_for_over_billing(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		so = make_sales_order(qty=10, rate=100)
		si = make_si_from_so(so.name)
		si.insert()
		si.submit()

		# qty -1 at rate -100 adds 100 to the fully billed order line
		return_si = make_sales_return(si.name)
		return_si.items[0].qty = -1
		return_si.items[0].rate = -100
		return_si.update_billed_amount_in_sales_order = 1
		return_si.insert()
		with self.assertRaises(OverAllowanceError):
			return_si.submit()

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"over_billing_allowance": 0, "role_allowed_to_over_bill": "Accounts Manager"}
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_negative_rates_for_items": 1})
	def test_return_without_update_billed_amount_skips_over_billing_check(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		so = make_sales_order(qty=10, rate=100)
		si = make_si_from_so(so.name)
		si.items[0].rate = 150
		si.insert()
		si.submit()
		so_detail = so.items[0].name
		self.assertEqual(frappe.db.get_value("Sales Order Item", so_detail, "billed_amt"), 1500)

		# from here on nobody may over bill
		frappe.db.set_single_value("Accounts Settings", "role_allowed_to_over_bill", None)

		# with the flag off the return never touches the order's billing, even at a negative rate
		return_si = make_sales_return(si.name)
		return_si.items[0].qty = -1
		return_si.items[0].rate = -100
		return_si.update_billed_amount_in_sales_order = 0
		return_si.insert()
		return_si.submit()
		self.assertEqual(frappe.db.get_value("Sales Order Item", so_detail, "billed_amt"), 1500)

		return_si.cancel()
		self.assertEqual(return_si.docstatus, 2)
		self.assertEqual(frappe.db.get_value("Sales Order Item", so_detail, "billed_amt"), 1500)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"over_billing_allowance": 0, "role_allowed_to_over_bill": "Accounts Manager"}
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_negative_rates_for_items": 1})
	def test_return_rate_correction_through_set_value_is_not_blocked(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		so = make_sales_order(qty=10, rate=100)
		si = make_si_from_so(so.name)
		si.items[0].rate = 150
		si.insert()
		si.submit()

		# a user with the over billing role saves a draft return at a negative rate
		return_si = make_sales_return(si.name)
		return_si.items[0].qty = -1
		return_si.items[0].rate = -100
		return_si.insert()
		self.assertEqual(return_si.items[0].amount, 100)

		# from here on nobody may over bill
		frappe.db.set_single_value("Accounts Settings", "role_allowed_to_over_bill", None)

		# correcting the rate through the api saves the row before its amount is recomputed
		frappe.set_value("Sales Invoice Item", return_si.items[0].name, "rate", 150)
		return_si.reload()
		self.assertEqual(return_si.items[0].rate, 150)
		self.assertEqual(return_si.items[0].amount, -150)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings",
		{
			"book_deferred_entries_via_journal_entry": 1,
			"submit_journal_entries": 1,
		},
	)
	def test_multi_currency_deferred_revenue_via_journal_entry(self):
		deferred_account = create_account(
			account_name="Deferred Revenue",
			parent_account="Current Liabilities - _TC",
			company="_Test Company",
		)

		item = create_item("_Test Item for Deferred Accounting")
		item.enable_deferred_expense = 1
		item.item_defaults[0].deferred_revenue_account = deferred_account
		item.save()

		si = create_sales_invoice(
			customer="_Test Customer USD",
			currency="USD",
			item=item.name,
			qty=1,
			rate=100,
			conversion_rate=60,
			do_not_save=True,
		)

		si.set_posting_time = 1
		si.posting_date = "2019-01-01"
		si.debit_to = "_Test Receivable USD - _TC"
		si.items[0].enable_deferred_revenue = 1
		si.items[0].service_start_date = "2019-01-01"
		si.items[0].service_end_date = "2019-03-30"
		si.items[0].deferred_expense_account = deferred_account
		si.save()
		si.submit()

		frappe.db.set_value("Company", "_Test Company", "accounts_frozen_till_date", getdate("2019-01-31"))

		pda1 = frappe.get_doc(
			doctype="Process Deferred Accounting",
			posting_date=nowdate(),
			start_date="2019-01-01",
			end_date="2019-03-31",
			type="Income",
			company="_Test Company",
		)

		pda1.insert()
		pda1.submit()

		expected_gle = [
			["Sales - _TC", 0.0, 2089.89, "2019-01-28"],
			[deferred_account, 2089.89, 0.0, "2019-01-28"],
			["Sales - _TC", 0.0, 1887.64, "2019-02-28"],
			[deferred_account, 1887.64, 0.0, "2019-02-28"],
			["Sales - _TC", 0.0, 2022.47, "2019-03-15"],
			[deferred_account, 2022.47, 0.0, "2019-03-15"],
		]

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_type": "Journal Entry",
				"voucher_detail_no": si.items[0].name,
				"posting_date": ["<=", si.posting_date],
			},
			fields=["account", "debit", "credit", "posting_date"],
			order_by="posting_date asc, account asc",
		)

		for i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gle[i][0], gle.account)
			self.assertEqual(expected_gle[i][1], gle.credit)
			self.assertEqual(expected_gle[i][2], gle.debit)
			self.assertEqual(getdate(expected_gle[i][3]), gle.posting_date)

	def test_standalone_serial_no_return(self):
		si = create_sales_invoice(
			item_code="_Test Serialized Item With Series", update_stock=True, is_return=True, qty=-1
		)
		si.reload()
		self.assertTrue(get_serial_nos_from_bundle(si.items[0].serial_and_batch_bundle))

	def test_credit_note_returns_packed_serial_and_batch_items(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.item.test_item import make_item

		warehouse = "_Test Warehouse - _TC"
		batch_item = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "SI-PKD-B-.#####"}
		).name
		serial_item = make_item(properties={"has_serial_no": 1, "serial_no_series": "SI-PKD-S-.#####"}).name
		bundle_item = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle_item, [batch_item, serial_item], qty=2)
		for item_code in (batch_item, serial_item):
			make_stock_entry(item_code=item_code, target=warehouse, qty=10, basic_rate=100)

		si = create_sales_invoice(item_code=bundle_item, warehouse=warehouse, update_stock=1, qty=1)
		credit_note = make_return_doc("Sales Invoice", si.name)
		credit_note.submit()
		si.reload()
		credit_note.reload()

		for row, returned_row in zip(si.packed_items, credit_note.packed_items, strict=True):
			if row.item_code == batch_item:
				self.assertEqual(
					get_batch_from_bundle(returned_row.serial_and_batch_bundle),
					get_batch_from_bundle(row.serial_and_batch_bundle),
				)
			else:
				self.assertEqual(
					sorted(get_serial_nos_from_bundle(returned_row.serial_and_batch_bundle)),
					sorted(get_serial_nos_from_bundle(row.serial_and_batch_bundle)),
				)

	def test_sales_invoice_with_disabled_account(self):
		try:
			account_name = "Sales Expenses - _TC"
			account = frappe.get_doc("Account", account_name)
			account.disabled = 1
			account.save()

			si = create_sales_invoice(do_not_save=True)
			si.posting_date = add_days(getdate(), 1)
			si.taxes = []

			si.append(
				"taxes",
				{
					"charge_type": "On Net Total",
					"account_head": account_name,
					"cost_center": "Main - _TC",
					"description": "Commission",
					"rate": 5,
				},
			)
			si.save()

			with self.assertRaises(frappe.ValidationError) as err:
				si.submit()

			self.assertIn("Cannot create accounting entries against disabled accounts", str(err.exception))

		finally:
			account.disabled = 0
			account.save()

	@ERPNextTestSuite.change_settings("Accounts Settings", {"unlink_payment_on_cancellation_of_invoice": 1})
	def test_gain_loss_with_advance_entry(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		jv = make_journal_entry("_Test Receivable USD - _TC", "_Test Bank - _TC", -7000, save=False)

		jv.accounts[0].exchange_rate = 70
		jv.accounts[0].credit_in_account_currency = 100
		jv.accounts[0].party_type = "Customer"
		jv.accounts[0].party = "_Test Customer USD"

		jv.save()
		jv.submit()

		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=75,
			do_not_save=1,
			rate=100,
		)

		si.append(
			"advances",
			{
				"reference_type": "Journal Entry",
				"reference_name": jv.name,
				"reference_row": jv.accounts[0].name,
				"advance_amount": 100,
				"allocated_amount": 100,
				"ref_exchange_rate": 70,
			},
		)
		si.save()
		si.submit()
		expected_gle = [
			["_Test Receivable USD - _TC", 7500.0, 0.0, nowdate()],
			["Sales - _TC", 0.0, 7500.0, nowdate()],
		]
		check_gl_entries(self, si.name, expected_gle, nowdate())

		si.reload()
		self.assertEqual(si.outstanding_amount, 0)
		journals = frappe.db.get_all(
			"Journal Entry Account",
			filters={"reference_type": "Sales Invoice", "reference_name": si.name, "docstatus": 1},
			pluck="parent",
		)
		journals = [x for x in journals if x != jv.name]
		self.assertEqual(len(journals), 1)
		je_type = frappe.get_cached_value("Journal Entry", journals[0], "voucher_type")
		self.assertEqual(je_type, "Exchange Gain Or Loss")
		frappe.db.get_all(
			"Payment Ledger Entry",
			filters={"against_voucher_no": si.name, "delinked": 0},
			fields=[{"SUM": "amount"}, {"SUM": "amount_in_account_currency"}],
			as_list=1,
		)

	def test_batch_expiry_for_sales_invoice_return(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(
			"_Test Batch Item For Return Check",
			{
				"is_purchase_item": 1,
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBIRC.#####",
			},
		)

		pr = make_purchase_receipt(qty=1, item_code=item.name)

		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)
		si = create_sales_invoice(qty=1, item_code=item.name, update_stock=1, batch_no=batch_no)

		si.load_from_db()
		batch_no = get_batch_from_bundle(si.items[0].serial_and_batch_bundle)
		self.assertTrue(batch_no)

		frappe.db.set_value("Batch", batch_no, "expiry_date", add_days(today(), -1))

		return_si = make_return_doc(si.doctype, si.name)
		return_si.save().submit()

		self.assertEqual(return_si.docstatus, 1)

	def test_sales_invoice_with_payable_tax_account(self):
		si = create_sales_invoice(do_not_submit=True)
		si.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "Creditors - _TC",
				"description": "Test",
				"cost_center": "Main - _TC",
				"tax_amount": 10,
				"total": 10,
				"dont_recompute_tax": 0,
			},
		)
		self.assertRaises(frappe.ValidationError, si.submit)

	def test_advance_entries_as_liability(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry

		advance_account = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Advances Received",
			company="_Test Company",
			account_type="Receivable",
		)

		set_advance_flag(company="_Test Company", flag=1, default_account=advance_account)

		pe = create_payment_entry(
			company="_Test Company",
			payment_type="Receive",
			party_type="Customer",
			party="_Test Customer",
			paid_from=advance_account,
			paid_to="Cash - _TC",
			paid_amount=1000,
		)
		pe.submit()

		si = create_sales_invoice(
			company="_Test Company",
			customer="_Test Customer",
			do_not_save=True,
			do_not_submit=True,
			rate=500,
			price_list_rate=500,
		)
		si.base_grand_total = 500
		si.grand_total = 500
		si.set_advances()
		for advance in si.advances:
			advance.allocated_amount = 500 if advance.reference_name == pe.name else 0
		si.save()
		si.submit()

		self.assertEqual(si.advances[0].allocated_amount, 500)

		# Check GL Entry against payment doctype
		expected_gle = [
			["Advances Received - _TC", 0.0, 1000.0, nowdate()],
			["Advances Received - _TC", 500, 0.0, nowdate()],
			["Cash - _TC", 1000, 0.0, nowdate()],
			["Debtors - _TC", 0.0, 500, nowdate()],
		]

		check_gl_entries(self, pe.name, expected_gle, nowdate(), voucher_type="Payment Entry")

		si.load_from_db()
		self.assertEqual(si.outstanding_amount, 0)

		set_advance_flag(company="_Test Company", flag=0, default_account="")

	@ERPNextTestSuite.change_settings("Selling Settings", {"customer_group": None, "territory": None})
	def test_sales_invoice_without_customer_group_and_territory(self):
		# create a customer
		if not frappe.db.exists("Customer", "_Test Simple Customer"):
			customer_dict = get_customer_dict("_Test Simple Customer")
			customer_dict.pop("customer_group")
			customer_dict.pop("territory")
			customer = frappe.get_doc(customer_dict).insert(ignore_permissions=True)

			self.assertEqual(customer.customer_group, None)
			self.assertEqual(customer.territory, None)

		# create a sales invoice
		si = create_sales_invoice(customer="_Test Simple Customer")
		self.assertEqual(si.docstatus, 1)
		self.assertEqual(si.customer_group, None)
		self.assertEqual(si.territory, None)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_negative_rates_for_items": 0})
	def test_sales_return_negative_rate(self):
		si = create_sales_invoice(is_return=1, qty=-2, rate=-10, do_not_save=True)
		self.assertRaises(frappe.ValidationError, si.save)

		si.items[0].rate = 10
		si.save()

	def test_partial_allocation_on_advance_as_liability(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry

		company = "_Test Company"
		customer = "_Test Customer"
		debtors_acc = "Debtors - _TC"
		advance_account = create_account(
			parent_account="Current Liabilities - _TC",
			account_name="Advances Received",
			company="_Test Company",
			account_type="Receivable",
		)

		set_advance_flag(company="_Test Company", flag=1, default_account=advance_account)

		pe = create_payment_entry(
			company=company,
			payment_type="Receive",
			party_type="Customer",
			party=customer,
			paid_from=advance_account,
			paid_to="Cash - _TC",
			paid_amount=1000,
		)
		pe.submit()

		si = create_sales_invoice(
			company=company,
			customer=customer,
			do_not_save=True,
			do_not_submit=True,
			rate=1000,
			price_list_rate=1000,
		)
		si.base_grand_total = 1000
		si.grand_total = 1000
		si.set_advances()
		for advance in si.advances:
			advance.allocated_amount = 200 if advance.reference_name == pe.name else 0
		si.save()
		si.submit()

		self.assertEqual(si.advances[0].allocated_amount, 200)

		# Check GL Entry against partial from advance
		expected_gle = [
			[advance_account, 0.0, 1000.0, nowdate()],
			[advance_account, 200.0, 0.0, nowdate()],
			["Cash - _TC", 1000.0, 0.0, nowdate()],
			[debtors_acc, 0.0, 200.0, nowdate()],
		]
		check_gl_entries(self, pe.name, expected_gle, nowdate(), voucher_type="Payment Entry")
		si.reload()
		self.assertEqual(si.outstanding_amount, 800.0)

		pr = frappe.get_doc("Payment Reconciliation")
		pr.company = company
		pr.party_type = "Customer"
		pr.party = customer
		pr.receivable_payable_account = debtors_acc
		pr.default_advance_account = advance_account
		pr.get_unreconciled_entries()

		# allocate some more of the same advance
		# self.assertEqual(len(pr.invoices), 1)
		# self.assertEqual(len(pr.payments), 1)
		invoices = [x.as_dict() for x in pr.invoices if x.get("invoice_number") == si.name]
		payments = [x.as_dict() for x in pr.payments if x.get("reference_name") == pe.name]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.allocation[0].allocated_amount = 300
		pr.reconcile()

		si.reload()
		self.assertEqual(si.outstanding_amount, 500.0)

		# Check GL Entry against multi partial allocations from advance
		expected_gle = [
			[advance_account, 0.0, 1000.0, nowdate()],
			[advance_account, 200.0, 0.0, nowdate()],
			[advance_account, 300.0, 0.0, nowdate()],
			["Cash - _TC", 1000.0, 0.0, nowdate()],
			[debtors_acc, 0.0, 200.0, nowdate()],
			[debtors_acc, 0.0, 300.0, nowdate()],
		]
		check_gl_entries(self, pe.name, expected_gle, nowdate(), voucher_type="Payment Entry")
		set_advance_flag(company="_Test Company", flag=0, default_account="")

	def test_loyalty_points_redemption_with_shopping_cart(self):
		from erpnext.accounts.doctype.loyalty_program.test_loyalty_program import (
			create_sales_invoice_record,
		)
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		# Set up loyalty program
		loyalty_customer = frappe.get_doc("Customer", {"customer_name": "Test Loyalty Customer"}).name
		frappe.db.set_value("Customer", loyalty_customer, "loyalty_program", "Test Single Loyalty")
		create_sales_invoice_record(10).insert().submit()

		# Create a sales order
		so = make_sales_order(qty=10, do_not_save=True, customer=loyalty_customer)
		so.name = "_T-Sales Order LP-0001"
		so.order_type = "Shopping Cart"
		so.loyalty_points = 50
		so.loyalty_amount = 50
		so.insert()
		so.submit()

		# Create sales invoice from the sales order
		si = make_sales_invoice(so.name)
		from frappe.model.trace import traced_field_context

		with traced_field_context(si.__class__, "loyalty_program", forbidden_values=[None]):
			si.insert()
		self.assertEqual(si.paid_amount, 50)
		si.submit()

		# Check if loyalty points are applied correctly
		self.assertEqual(si.loyalty_program, "Test Single Loyalty")
		self.assertEqual(si.loyalty_points, 50)
		self.assertEqual(si.loyalty_amount, 50)

		# Check GL entries for loyalty points redemption
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			fields=["account", "debit", "credit"],
		)

		loyalty_account = frappe.db.get_value("Loyalty Program", "Test Single Loyalty", "expense_account")
		expected_gl_entries = [
			{"account": si.debit_to, "debit": si.grand_total, "credit": 0},
			{"account": si.items[0].income_account, "debit": 0, "credit": si.net_total},
			{"account": loyalty_account, "debit": 50, "credit": 0},
		]

		for entry in expected_gl_entries:
			self.assertTrue(
				any(
					gl_entry.account == entry["account"]
					and gl_entry.debit == entry["debit"]
					and gl_entry.credit == entry["credit"]
					for gl_entry in gl_entries
				)
			)

	def test_pulling_advance_based_on_debit_to(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry

		debtors2 = create_account(
			parent_account="Accounts Receivable - _TC",
			account_name="Debtors 2",
			company="_Test Company",
			account_type="Receivable",
		)
		si = create_sales_invoice(do_not_submit=True)
		si.debit_to = debtors2
		si.save()

		pe = create_payment_entry(
			company=si.company,
			payment_type="Receive",
			party_type="Customer",
			party=si.customer,
			paid_from=debtors2,
			paid_to="Cash - _TC",
			paid_amount=1000,
		)
		pe.submit()
		advances = si.get_advance_entries()
		self.assertEqual(1, len(advances))
		self.assertEqual(advances[0].reference_name, pe.name)

		credit_note = create_sales_invoice(qty=-1, is_return=1, debit_to=debtors2, do_not_save=True)
		credit_note.allocate_advances_automatically = 1
		credit_note.save()
		credit_note.set_advances()
		self.assertFalse(credit_note.advances)
		credit_note.save()
		self.assertEqual(credit_note.outstanding_amount, credit_note.grand_total)

	def test_set_advances_needs_read_permission_on_advance_vouchers(self):
		payment_entry = create_customer_advance()
		journal_entry = frappe.copy_doc(self.globalTestRecords["Journal Entry"][0])
		journal_entry.accounts[0].is_advance = "Yes"
		journal_entry.insert()
		journal_entry.submit()

		with self.set_user(create_user("advance-sales-user@example.com", "Sales User").name):
			self.assertRaises(frappe.PermissionError, make_unsaved_invoice("POS Invoice").set_advances)

		with self.set_user(create_user("advance-accounts-user@example.com", "Accounts User").name):
			invoice = make_unsaved_invoice("Sales Invoice")
			invoice.set_advances()

		advances = {row.reference_name for row in invoice.advances}
		self.assertTrue({payment_entry.name, journal_entry.name}.issubset(advances))

	def test_advances_come_only_from_the_invoice_company(self):
		user = create_user("advance-company-user@example.com", "Accounts User").name
		frappe.permissions.add_user_permission("Company", "_Test Company", user)

		with self.set_user(user):
			for debit_to in ("Debtors - TCP1", ["Debtors - _TC", "Debtors - TCP1"]):
				invoice = make_unsaved_invoice("Sales Invoice", debit_to=debit_to)
				self.assertRaisesRegex(
					frappe.ValidationError, "does not belong to company", invoice.set_advances
				)

			invoice = create_sales_invoice(do_not_save=True)
			invoice.debit_to = "Debtors - TCP1"
			invoice.allocate_advances_automatically = 1
			self.assertRaisesRegex(frappe.ValidationError, "does not belong to company", invoice.insert)

	def test_invoice_clerk_gets_advances_on_save_without_voucher_read(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_invoice_from_order
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		payment_entry = create_customer_advance()
		sales_order = make_sales_order()
		role = "_Test Advance Invoice Clerk"
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(
			ignore_if_duplicate=True
		)
		frappe.permissions.add_permission("Sales Invoice", role)
		for ptype in ("write", "create"):
			frappe.permissions.update_permission_property("Sales Invoice", role, 0, ptype, 1)
		self.addCleanup(frappe.clear_cache, doctype="Sales Invoice")
		user = create_user("advance-invoice-clerk@example.com", "Sales User", role).name

		with self.set_user(user):
			self.assertFalse(frappe.has_permission("Payment Entry", "read"))
			self.assertRaises(frappe.PermissionError, make_unsaved_invoice("Sales Invoice").set_advances)

			# rows with nothing allocated are dropped on save, so the total must cover the advance
			invoice = create_sales_invoice(rate=10000, do_not_save=True)
			invoice.allocate_advances_automatically = 1
			invoice.insert()

			mapped_invoice = make_invoice_from_order(
				sales_order.name,
				target_doc={"doctype": "Sales Invoice", "allocate_advances_automatically": 1},
			)

		for doc in (invoice, mapped_invoice):
			self.assertIn(payment_entry.name, [row.reference_name for row in doc.advances])

		self.assertEqual(invoice.total_advance, sum(row.allocated_amount for row in invoice.advances))
		self.assertEqual(invoice.outstanding_amount, invoice.grand_total - invoice.total_advance)

		# advances are allocated again, not kept from the previous save
		invoice.items[0].rate = 100
		invoice.save()
		self.assertEqual(sum(row.allocated_amount for row in invoice.advances), 100)
		self.assertEqual((invoice.total_advance, invoice.outstanding_amount), (100, 0))

	def test_taxes_merging_from_delivery_note(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		dn1 = create_delivery_note(do_not_submit=1)
		dn1.items[0].qty = 10
		dn1.items[0].rate = 100
		dn1.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "Freight and Forwarding Charges - _TC",
				"description": "movement charges",
				"tax_amount": 100,
			},
		)
		dn1.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "Marketing Expenses - _TC",
				"description": "marketing",
				"tax_amount": 150,
			},
		)
		dn1.save().submit()

		dn2 = create_delivery_note(do_not_submit=1)
		dn2.items[0].qty = 5
		dn2.items[0].rate = 100
		dn2.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "Freight and Forwarding Charges - _TC",
				"description": "movement charges",
				"tax_amount": 20,
			},
		)
		dn2.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "Miscellaneous Expenses - _TC",
				"description": "marketing",
				"tax_amount": 60,
			},
		)
		dn2.save().submit()

		# si = make_sales_invoice(dn1.name)
		si = create_sales_invoice(do_not_submit=True)
		si.customer = dn1.customer
		si.items.clear()

		from frappe.model.mapper import map_docs

		map_docs(
			method="erpnext.stock.doctype.delivery_note.mapper.make_sales_invoice",
			source_names=json.dumps([dn1.name, dn2.name]),
			target_doc=si,
			args=json.dumps({"customer": dn1.customer, "merge_taxes": 1, "filtered_children": []}),
		)
		si.save()

		expected = [
			{
				"charge_type": "Actual",
				"account_head": "Freight and Forwarding Charges - _TC",
				"tax_amount": 120.0,
				"total": 1620.0,
				"base_total": 1620.0,
			},
			{
				"charge_type": "Actual",
				"account_head": "Marketing Expenses - _TC",
				"tax_amount": 150.0,
				"total": 1770.0,
				"base_total": 1770.0,
			},
			{
				"charge_type": "Actual",
				"account_head": "Miscellaneous Expenses - _TC",
				"tax_amount": 60.0,
				"total": 1830.0,
				"base_total": 1830.0,
			},
		]
		actual = [
			dict(
				charge_type=x.charge_type,
				account_head=x.account_head,
				tax_amount=x.tax_amount,
				total=x.total,
				base_total=x.base_total,
			)
			for x in si.taxes
		]
		self.assertEqual(expected, actual)

	def test_pos_returns_without_update_outstanding_for_self(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		pos_profile = make_pos_profile()
		pos_profile.payments = []
		pos_profile.append("payments", {"default": 1, "mode_of_payment": "Cash"})
		pos_profile.save()

		pos = create_sales_invoice(qty=10, do_not_save=True)
		pos.is_pos = 1
		pos.pos_profile = pos_profile.name
		pos.append("payments", {"mode_of_payment": "Bank Draft", "amount": 500})
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 500})
		pos.save().submit()

		pos_return = make_sales_return(pos.name)
		pos_return.update_outstanding_for_self = False
		pos_return.save().submit()

		gle = qb.DocType("GL Entry")
		res = (
			qb.from_(gle)
			.select(gle.against_voucher)
			.distinct()
			.where(
				gle.is_cancelled.eq(0) & gle.voucher_no.eq(pos_return.name) & gle.against_voucher.notnull()
			)
			.run(as_list=1)
		)
		self.assertEqual(len(res), 1)
		self.assertEqual(res[0][0], pos_return.return_against)

	def test_validation_on_opening_invoice_with_rounding(self):
		si = create_sales_invoice(qty=1, rate=99.98, do_not_submit=True)
		si.is_opening = "Yes"
		si.items[0].income_account = "Temporary Opening - _TC"
		si.save()
		self.assertRaises(frappe.ValidationError, si.submit)

	def _create_opening_roundoff_account(self, company_name):
		liability_root = frappe.db.get_all(
			"Account",
			filters={"company": company_name, "root_type": "Liability", "disabled": 0},
			order_by="lft",
			limit=1,
		)[0]

		# setup round off account
		if acc := frappe.db.exists(
			"Account",
			{
				"account_name": "Round Off for Opening",
				"account_type": "Round Off for Opening",
				"company": company_name,
			},
		):
			set_default_account(company_name, ROUND_OFF_FOR_OPENING, acc)
		else:
			acc = frappe.new_doc("Account")
			acc.company = company_name
			acc.parent_account = liability_root.name
			acc.account_name = "Round Off for Opening"
			acc.account_type = "Round Off for Opening"
			acc.save()
			set_default_account(company_name, ROUND_OFF_FOR_OPENING, acc.name)

	def test_opening_invoice_with_rounding_adjustment(self):
		si = create_sales_invoice(qty=1, rate=99.98, do_not_submit=True)
		si.is_opening = "Yes"
		si.items[0].income_account = "Temporary Opening - _TC"
		si.save()

		self._create_opening_roundoff_account(si.company)

		si.reload()
		si.submit()
		res = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": si.name, "is_opening": "Yes"},
			fields=["account", "debit", "credit", "is_opening"],
		)
		self.assertEqual(len(res), 3)

	def _create_opening_invoice_with_inclusive_tax(self):
		si = create_sales_invoice(qty=1, rate=90, do_not_submit=True)
		si.is_opening = "Yes"
		si.items[0].income_account = "Temporary Opening - _TC"
		item_template = si.items[0].as_dict()
		item_template.name = None
		item_template.rate = 55
		si.append("items", item_template)
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Testing...",
				"rate": 5,
				"included_in_print_rate": True,
			},
		)
		si.save()
		return si

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_rounding_validation_for_opening_with_inclusive_tax(self):
		si = self._create_opening_invoice_with_inclusive_tax()
		# Cumulative net rounding avoids a loss requiring 'Round Off for Opening'.
		si.submit()
		self.assertEqual(si.net_total, 138.10)
		self.assertEqual(si.taxes[0].total, si.grand_total)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_ledger_entries_on_opening_invoice_with_rounding_loss_by_inclusive_tax(self):
		si = self._create_opening_invoice_with_inclusive_tax()
		# 'Round Off for Opening' is set in Company master
		self._create_opening_roundoff_account(si.company)

		si.submit()
		actual = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": si.name, "is_opening": "Yes", "is_cancelled": False},
			fields=["account", "debit", "credit", "is_opening"],
			order_by="account,debit",
		)
		expected = [
			{"account": "_Test Account Service Tax - _TC", "debit": 0.0, "credit": 6.9, "is_opening": "Yes"},
			{"account": "Debtors - _TC", "debit": 145.0, "credit": 0.0, "is_opening": "Yes"},
			{"account": "Temporary Opening - _TC", "debit": 0.0, "credit": 138.10, "is_opening": "Yes"},
		]
		self.assertEqual(len(actual), 3)
		# DB account collation isn't portable across MariaDB/Postgres; compare order-independently.
		self.assertCountEqual(actual, expected)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"round_row_wise_tax": 0})
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	@ERPNextTestSuite.change_settings(
		"System Settings", {"currency_precision": 2, "rounding_method": "Commercial Rounding"}
	)
	def test_opening_invoice_with_tax_group_rounding(self):
		template = frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": "_Test Opening Inclusive Tax",
				"company": "_Test Company",
				"taxes": [{"tax_type": "_Test Account Service Tax - _TC", "tax_rate": 21}],
			}
		).insert()
		set_default_account("_Test Company", ROUND_OFF_FOR_OPENING, None)

		for round_off_configured in (False, True):
			with self.subTest(round_off_configured=round_off_configured):
				si = self._create_opening_invoice_with_inclusive_tax()
				si.items[1].item_tax_template = template.name
				si.save()
				self.assertEqual(si.net_total, 131.16)
				self.assertEqual(si.taxes[0].tax_amount, 13.83)
				self.assertEqual(si.taxes[0].total, 144.99)
				self.assertEqual(si.grand_total, 145)
				self.assertEqual(si.rounding_adjustment, 0)

				if not round_off_configured:
					with self.assertRaisesRegex(frappe.ValidationError, "Please set.*Round Off for Opening"):
						si.submit()
					self.assertFalse(frappe.db.exists("GL Entry", {"voucher_no": si.name}))
					continue

				self._create_opening_roundoff_account(si.company)
				si.submit()
				self.assertCountEqual(
					frappe.get_all(
						"GL Entry",
						filters={"voucher_no": si.name, "is_cancelled": False},
						fields=["account", "debit", "credit", "is_opening"],
						as_list=True,
					),
					[
						("Debtors - _TC", 145, 0, "Yes"),
						("Temporary Opening - _TC", 0, 131.16, "Yes"),
						("_Test Account Service Tax - _TC", 0, 13.83, "Yes"),
						("Round Off for Opening - _TC", 0, 0.01, "Yes"),
					],
				)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"enable_common_party_accounting": True})
	def test_common_party_with_foreign_currency_jv(self):
		from erpnext.accounts.doctype.account.test_account import create_account
		from erpnext.accounts.doctype.opening_invoice_creation_tool.test_opening_invoice_creation_tool import (
			make_customer,
		)
		from erpnext.accounts.doctype.party_link.party_link import create_party_link
		from erpnext.buying.doctype.supplier.test_supplier import create_supplier
		from erpnext.setup.utils import get_exchange_rate

		creditors = create_account(
			account_name="Creditors USD",
			parent_account="Accounts Payable - _TC",
			company="_Test Company",
			account_currency="USD",
			account_type="Payable",
		)
		debtors = create_account(
			account_name="Debtors USD",
			parent_account="Accounts Receivable - _TC",
			company="_Test Company",
			account_currency="USD",
			account_type="Receivable",
		)

		# create a customer
		customer = make_customer(customer="_Test Common Party USD")
		cust_doc = frappe.get_doc("Customer", customer)
		cust_doc.default_currency = "USD"
		test_account_details = {
			"company": "_Test Company",
			"account": debtors,
		}
		cust_doc.append("accounts", test_account_details)
		cust_doc.save()

		# create a supplier
		supplier = create_supplier(supplier_name="_Test Common Party USD").name
		supp_doc = frappe.get_doc("Supplier", supplier)
		supp_doc.default_currency = "USD"
		test_account_details = {
			"company": "_Test Company",
			"account": creditors,
		}
		supp_doc.append("accounts", test_account_details)
		supp_doc.save()

		# create a party link between customer & supplier
		create_party_link("Supplier", supplier, customer)

		# create a sales invoice
		si = create_sales_invoice(
			customer=customer,
			currency="USD",
			conversion_rate=get_exchange_rate("USD", "INR"),
			debit_to=debtors,
			do_not_save=1,
		)
		si.party_account_currency = "USD"
		si.save()
		si.submit()

		# check outstanding of sales invoice
		si.reload()
		self.assertEqual(si.status, "Paid")
		self.assertEqual(flt(si.outstanding_amount), 0.0)

		# check creation of journal entry
		jv = frappe.get_all(
			"Journal Entry Account",
			{
				"account": si.debit_to,
				"party_type": "Customer",
				"party": si.customer,
				"reference_type": si.doctype,
				"reference_name": si.name,
			},
			pluck="credit_in_account_currency",
		)
		self.assertTrue(jv)
		self.assertEqual(jv[0], si.grand_total)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"enable_common_party_accounting": True})
	def test_common_party_with_different_currency_in_debtor_and_creditor(self):
		from erpnext.accounts.doctype.account.test_account import create_account
		from erpnext.accounts.doctype.opening_invoice_creation_tool.test_opening_invoice_creation_tool import (
			make_customer,
		)
		from erpnext.accounts.doctype.party_link.party_link import create_party_link
		from erpnext.buying.doctype.supplier.test_supplier import create_supplier
		from erpnext.setup.utils import get_exchange_rate

		creditors = create_account(
			account_name="Creditors INR",
			parent_account="Accounts Payable - _TC",
			company="_Test Company",
			account_currency="INR",
			account_type="Payable",
		)
		debtors = create_account(
			account_name="Debtors USD",
			parent_account="Accounts Receivable - _TC",
			company="_Test Company",
			account_currency="USD",
			account_type="Receivable",
		)

		# create a customer
		customer = make_customer(customer="_Test Common Party USD")
		cust_doc = frappe.get_doc("Customer", customer)
		cust_doc.default_currency = "USD"
		test_account_details = {
			"company": "_Test Company",
			"account": debtors,
		}
		cust_doc.append("accounts", test_account_details)
		cust_doc.save()

		# create a supplier
		supplier = create_supplier(supplier_name="_Test Common Party INR").name
		supp_doc = frappe.get_doc("Supplier", supplier)
		supp_doc.default_currency = "INR"
		test_account_details = {
			"company": "_Test Company",
			"account": creditors,
		}
		supp_doc.append("accounts", test_account_details)
		supp_doc.save()

		# create a party link between customer & supplier
		create_party_link("Supplier", supplier, customer)

		# create a sales invoice
		si = create_sales_invoice(
			customer=customer,
			currency="USD",
			conversion_rate=get_exchange_rate("USD", "INR"),
			debit_to=debtors,
			do_not_save=1,
		)
		si.party_account_currency = "USD"
		si.save()
		si.submit()

		# check outstanding of sales invoice
		si.reload()
		self.assertEqual(si.status, "Paid")
		self.assertEqual(flt(si.outstanding_amount), 0.0)

		# check creation of journal entry
		jv = frappe.get_all(
			"Journal Entry Account",
			{
				"account": si.debit_to,
				"party_type": "Customer",
				"party": si.customer,
				"reference_type": si.doctype,
				"reference_name": si.name,
			},
			pluck="credit_in_account_currency",
		)
		self.assertTrue(jv)
		self.assertEqual(jv[0], si.grand_total)

	def test_invoice_remarks(self):
		si = frappe.copy_doc(self.globalTestRecords["Sales Invoice"][0])
		si.po_no = "Test PO"
		si.po_date = nowdate()
		si.save()
		si.submit()
		self.assertEqual(si.remarks, f"Against Customer Order Test PO dated {format_date(nowdate())}")

	def test_gl_voucher_subtype(self):
		si = create_sales_invoice()
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			pluck="voucher_subtype",
		)

		self.assertTrue(all([x == "Sales Invoice" for x in gl_entries]))

		si = create_sales_invoice(is_return=1, qty=-1)
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": si.name},
			pluck="voucher_subtype",
		)

		self.assertTrue(all([x == "Credit Note" for x in gl_entries]))

	@ERPNextTestSuite.change_settings("Selling Settings", {"sales_update_frequency": "Each Transaction"})
	def test_total_billed_amount(self):
		si = create_sales_invoice(do_not_submit=True)

		project = frappe.new_doc("Project")
		project.company = "_Test Company"
		project.project_name = "Test Total Billed Amount"
		project.save()

		si.project = project.name
		si.save()
		si.submit()

		doc = frappe.get_doc("Project", project.name)
		self.assertEqual(doc.total_billed_amount, si.grand_total)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	@ERPNextTestSuite.change_settings("Selling Settings", {"sales_update_frequency": "Each Transaction"})
	def test_total_billed_amount_with_different_projects(self):
		# This test case is for checking the scenario where project is set at document level and for **some** child items only, not all
		from copy import copy

		si = create_sales_invoice(do_not_submit=True)

		project = frappe.new_doc("Project")
		project.company = "_Test Company"
		project.project_name = "Test Total Billed Amount"
		project.save()

		si.project = project.name
		si.items.append(copy(si.items[0]))
		si.items.append(copy(si.items[0]))
		si.items[0].project = project.name
		si.items[1].project = project.name
		# Not setting project on last item
		si.items[1].insert()
		si.items[2].insert()
		si.submit()

		project.reload()
		self.assertIsNone(si.items[2].project)
		self.assertEqual(project.total_billed_amount, 300)

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"sales_update_frequency": "Each Transaction", "allow_multiple_items": 1}
	)
	def test_total_billed_amount_with_cleared_item_project(self):
		"""A row whose project cell was cleared is saved with an empty string, and still takes the
		invoice's project."""
		from erpnext.projects.doctype.project.test_project import make_project

		project = make_project(
			{"project_name": f"_Test Cleared Row Project {frappe.generate_hash(length=6)}"}
		)
		si = create_sales_invoice(rate=3000, do_not_save=True)
		si.project = project.name
		si.append("items", {**si.items[0].as_dict(no_default_fields=True), "rate": 2000, "project": ""})
		si.items[0].project = project.name
		si.insert()
		si.submit()

		self.assertEqual(frappe.db.get_value("Sales Invoice Item", si.items[1].name, "project"), "")
		self.assertEqual(frappe.db.get_value("Project", project.name, "total_billed_amount"), 5000)

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"sales_update_frequency": "Each Transaction", "allow_multiple_items": 1}
	)
	def test_total_billed_amount_moves_with_project_changed_after_submit(self):
		from erpnext.projects.doctype.project.test_project import make_project

		old_header, new_header, old_row, new_row = (
			make_project({"project_name": f"_Test Invoice Project Move {frappe.generate_hash(length=6)}"})
			for _ in range(4)
		)
		projects = (old_header, new_header, old_row, new_row)
		si = create_sales_invoice(rate=3000, do_not_save=True)
		si.project = old_header.name
		si.append(
			"items", {**si.items[0].as_dict(no_default_fields=True), "rate": 2000, "project": old_row.name}
		)
		si.insert()
		si.submit()

		def billed_amounts():
			return [frappe.db.get_value("Project", p.name, "total_billed_amount") for p in projects]

		self.assertEqual(billed_amounts(), [3000, 0, 2000, 0])

		si.reload()
		si.project = new_header.name
		si.items[1].project = new_row.name
		si.save()
		self.assertEqual(billed_amounts(), [0, 3000, 0, 2000])

		si.reload()
		si.cancel()
		self.assertEqual(billed_amounts(), [0, 0, 0, 0])

	def test_consumed_material_cost_is_reset_on_cancel_after_project_change(self):
		from erpnext.projects.doctype.project.test_project import make_project

		old_project, new_project = (
			make_project({"project_name": f"_Test Consumed Project Move {frappe.generate_hash(length=6)}"})
			for _ in range(2)
		)
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		si = create_sales_invoice(update_stock=1, qty=1, do_not_save=True)
		si.project = old_project.name
		si.submit()
		self.assertGreater(old_project.reload().total_consumed_material_cost, 0)

		si.reload()
		si.project = new_project.name
		si.save()
		si.reload()
		si.cancel()
		self.assertEqual(old_project.reload().total_consumed_material_cost, 0)
		self.assertEqual(new_project.reload().total_consumed_material_cost, 0)

	def test_pos_returns_with_party_account_currency(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		pos_profile = make_pos_profile()
		pos_profile.payments = []
		pos_profile.append("payments", {"default": 1, "mode_of_payment": "Cash"})
		pos_profile.save()

		pos = create_sales_invoice(
			customer="_Test Customer USD",
			currency="USD",
			conversion_rate=86.595000000,
			qty=2,
			do_not_save=True,
		)
		pos.is_pos = 1
		pos.pos_profile = pos_profile.name
		pos.debit_to = "_Test Receivable USD - _TC"
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 20.35})
		pos.save().submit()

		pos_return = make_sales_return(pos.name)
		self.assertEqual(abs(pos_return.payments[0].amount), pos.payments[0].amount)

	def test_create_return_invoice_for_self_update(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		invoice = create_sales_invoice()

		payment_entry = get_payment_entry(dt=invoice.doctype, dn=invoice.name)
		payment_entry.reference_no = "test001"
		payment_entry.reference_date = getdate()

		payment_entry.save()
		payment_entry.submit()

		r_invoice = make_return_doc(invoice.doctype, invoice.name)

		r_invoice.update_outstanding_for_self = 0
		r_invoice.save()

		self.assertEqual(r_invoice.update_outstanding_for_self, 1)

		r_invoice.submit()

		self.assertNotEqual(r_invoice.outstanding_amount, 0)

		invoice.reload()

		self.assertEqual(invoice.outstanding_amount, 0)

	def test_prevents_fully_returned_invoice_with_zero_quantity(self):
		from erpnext.controllers.sales_and_purchase_return import StockOverReturnError, make_return_doc

		invoice = create_sales_invoice(qty=10)

		return_doc = make_return_doc(invoice.doctype, invoice.name)
		return_doc.items[0].qty = -10
		return_doc.save().submit()

		return_doc = make_return_doc(invoice.doctype, invoice.name)
		return_doc.items[0].qty = 0

		self.assertRaises(StockOverReturnError, return_doc.save)

	def test_pos_sales_invoice_creation_during_pos_invoice_mode(self):
		# Deleting all opening entry
		frappe.db.delete("POS Opening Entry")

		with self.change_settings("POS Settings", {"invoice_type": "POS Invoice"}):
			pos_profile = make_pos_profile()

			pos_profile.payments = []
			pos_profile.append("payments", {"default": 1, "mode_of_payment": "Cash"})

			pos_profile.save()

			pos = create_sales_invoice(qty=10, do_not_save=True)

			pos.is_pos = 1
			pos.pos_profile = pos_profile.name
			pos.is_created_using_pos = 1

			pos.append("payments", {"mode_of_payment": "Cash", "amount": 1000})
			self.assertRaises(frappe.ValidationError, pos.insert)

	def test_stand_alone_credit_note_for_batch_without_history(self):
		item_code = "_Test Item for Credit Note Valuation"
		make_item_for_si(
			item_code,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BATCH-TCNV.####",
			},
		)
		batch_no = frappe.get_doc({"doctype": "Batch", "item": item_code}).insert().name

		return_args = get_stand_alone_return_args(item_code, batch_no=batch_no)
		# the selling rate is no cost, so the user gives one
		self.assertRaisesRegex(frappe.ValidationError, "Valuation Rate", create_sales_invoice, **return_args)

		si = create_sales_invoice(**return_args, incoming_rate=100)

		incoming_rate = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_type": "Sales Invoice", "voucher_no": si.name}, "incoming_rate"
		)
		self.assertEqual(incoming_rate, 100.0)

	def test_stand_alone_credit_note_fifo_at_valuation_rate(self):
		company = "_Test Company with perpetual inventory"
		item_code = make_item_for_si(
			"_Test Item for Credit Note FIFO Rate", {"valuation_method": "FIFO"}
		).name
		make_stock_entry(item_code=item_code, target="Stores - TCP1", company=company, qty=1, basic_rate=10)
		make_stock_entry(item_code=item_code, target="Stores - TCP1", company=company, qty=1, basic_rate=20)

		for qty in (-1, -2):
			si = create_sales_invoice(**get_stand_alone_return_args(item_code, qty=qty), do_not_submit=1)
			self.assertEqual(si.items[0].incoming_rate, 15)

	def test_stand_alone_credit_note_keeps_entered_incoming_rate(self):
		item_code = make_item_for_si("_Test Item for Credit Note Entered Rate").name
		si = create_sales_invoice(
			**get_stand_alone_return_args(item_code), incoming_rate=100, do_not_submit=1
		)

		si.items[0].qty = si.items[0].stock_qty = -1
		si.save()
		self.assertEqual(si.items[0].incoming_rate, 100)

		si.items[0].warehouse = "Finished Goods - TCP1"
		si.items[0].incoming_rate = 150
		si.save()
		self.assertEqual(si.items[0].incoming_rate, 150)

	def test_sale_draft_turned_into_stand_alone_credit_note_takes_valuation_rate(self):
		company = "_Test Company with perpetual inventory"
		item_code = make_item_for_si(
			"_Test Item for Credit Note From Sale", {"valuation_method": "FIFO"}
		).name
		make_stock_entry(item_code=item_code, target="Stores - TCP1", company=company, qty=1, basic_rate=10)
		make_stock_entry(item_code=item_code, target="Stores - TCP1", company=company, qty=1, basic_rate=20)

		si = create_sales_invoice(
			**get_stand_alone_return_args(item_code, qty=1, is_return=0), do_not_submit=1
		)
		self.assertEqual(si.items[0].incoming_rate, 10)

		si.is_return = 1
		si.items[0].qty = si.items[0].stock_qty = -1
		si.save()
		self.assertEqual(si.items[0].incoming_rate, 15)

	def test_stand_alone_credit_note_zero_valuation(self):
		item_code = "_Test Item for Credit Note Zero Valuation"
		make_item_for_si(
			item_code,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BATCH-TCNZV.####",
			},
		)

		si = create_sales_invoice(
			item=item_code,
			qty=-2,
			rate=1200,
			is_return=1,
			update_stock=1,
			allow_zero_valuation_rate=1,
		)

		stock_ledger_entry = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Sales Invoice",
				"voucher_no": si.name,
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
			},
			["incoming_rate", "valuation_rate", "actual_qty as qty", "stock_value_difference"],
			as_dict=True,
		)

		self.assertEqual(stock_ledger_entry.incoming_rate, 0.0)
		self.assertEqual(stock_ledger_entry.valuation_rate, 0.0)
		self.assertEqual(stock_ledger_entry.qty, 2.0)
		self.assertEqual(stock_ledger_entry.stock_value_difference, 0.0)

	def test_stand_alone_credit_note_zero_valuation_with_stock(self):
		item_code = make_item_for_si("_Test Item for Zero Valued Return", {"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			posting_date=add_days(nowdate(), -2),
		)

		si = create_sales_invoice(
			item=item_code,
			qty=-2,
			rate=300,
			is_return=1,
			update_stock=1,
			allow_zero_valuation_rate=1,
		)

		self.assertEqual(si.items[0].incoming_rate, 0.0)
		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": si.name, "item_code": item_code},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 0.0)

	def test_return_keeps_allow_zero_valuation_rate(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		si = create_sales_invoice(allow_zero_valuation_rate=1)
		self.assertEqual(make_sales_return(si.name).items[0].allow_zero_valuation_rate, 1)

	def test_stand_alone_credit_note_for_sold_out_batch_uses_batch_rate(self):
		item_code = "_Test Item for Credit Note Sold Out Batch"
		make_item_for_si(
			item_code,
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BATCH-TCNSOB.####"},
		)
		se = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=10, basic_rate=31.09)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=10, basic_rate=50)

		# sell the whole first batch, then return part of it without a reference to the invoice
		create_sales_invoice(item=item_code, qty=10, rate=57, update_stock=1, batch_no=batch_no)
		si = create_sales_invoice(
			item=item_code, qty=-2, rate=57, is_return=1, update_stock=1, batch_no=batch_no
		)

		incoming_rate = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_type": "Sales Invoice", "voucher_no": si.name}, "incoming_rate"
		)
		self.assertEqual(incoming_rate, 31.09)

	def test_stand_alone_credit_note_for_sold_out_batch_follows_ledger_order(self):
		item_code = "_Test Item for Credit Note Same Time Batch"
		make_item_for_si(
			item_code,
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BATCH-TCNSTB.####"},
		)
		warehouse = "_Test Warehouse - _TC"
		posting_date = add_days(today(), -1)
		se = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=2,
			basic_rate=10,
			posting_date=posting_date,
			posting_time="09:00:00",
		)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		# same posting time, submitted in the reverse of the order they were drafted
		args = {
			"item_code": item_code,
			"batch_no": batch_no,
			"posting_date": posting_date,
			"posting_time": "10:00:00",
			"do_not_submit": True,
		}
		drafts = [
			make_stock_entry(source=warehouse, qty=2, **args),
			make_stock_entry(target=warehouse, qty=1, basic_rate=30, **args),
			make_stock_entry(source=warehouse, qty=1, **args),
		]
		for draft in reversed(drafts):
			draft.submit()

		# the batch's last outward, in ledger order, went out at (10 + 30) / 2
		si = create_sales_invoice(
			item=item_code, qty=-1, rate=57, is_return=1, update_stock=1, batch_no=batch_no
		)
		self.assertEqual(si.items[0].incoming_rate, 20)

	def test_stand_alone_credit_note_uses_current_valuation_rate(self):
		item_code = "_Test Item for Credit Note Current Valuation"
		make_item_for_si(item_code, {"valuation_method": "FIFO"})
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		si = create_sales_invoice(item=item_code, qty=-2, rate=1200, is_return=1, update_stock=1)

		incoming_rate = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_type": "Sales Invoice", "voucher_no": si.name}, "incoming_rate"
		)
		self.assertEqual(incoming_rate, 100.0)

	def test_system_generated_exchange_gain_or_loss_je_after_repost(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from erpnext.accounts.doctype.repost_accounting_ledger.test_repost_accounting_ledger import (
			update_repost_settings,
		)

		update_repost_settings()

		si = create_sales_invoice(
			customer="_Test Customer USD",
			debit_to="_Test Receivable USD - _TC",
			currency="USD",
			conversion_rate=80,
		)

		pe = get_payment_entry("Sales Invoice", si.name)
		pe.reference_no = "10"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = si.currency
		pe.paid_to_account_currency = "INR"
		pe.source_exchange_rate = 85
		pe.target_exchange_rate = 1
		pe.paid_amount = si.outstanding_amount
		pe.insert()
		pe.submit()

		ral = frappe.new_doc("Repost Accounting Ledger")
		ral.company = si.company
		ral.append("vouchers", {"voucher_type": si.doctype, "voucher_no": si.name})
		ral.save()
		ral.submit()

		je = frappe.qb.DocType("Journal Entry")
		jea = frappe.qb.DocType("Journal Entry Account")
		q = (
			(
				frappe.qb.from_(je)
				.join(jea)
				.on(je.name == jea.parent)
				.select(je.docstatus)
				.where(
					(je.voucher_type == "Exchange Gain Or Loss")
					& (jea.reference_name == si.name)
					& (jea.reference_type == "Sales Invoice")
					& (je.is_system_generated == 1)
				)
			)
			.limit(1)
			.run()
		)

		self.assertEqual(q[0][0], 1)

	def test_non_batchwise_valuation_for_moving_average(self):
		item_code = "_Test Item for Non Batchwise Valuation"
		make_item_for_si(
			item_code,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBATCH-TCNV.####",
				"valuation_method": "Moving Average",
			},
		)

		doc = frappe.get_doc("Stock Settings")
		original_value = cint(doc.do_not_use_batchwise_valuation)

		doc.db_set("do_not_use_batchwise_valuation", 1)

		se = make_stock_entry(
			item_code=item_code,
			qty=10,
			target="_Test Warehouse - _TC",
			rate=13.02,
			valuation_method="Moving Average",
			use_serial_batch_fields=True,
		)

		se_batch = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		# without use serial and batch fields
		si = create_sales_invoice(
			item=item_code,
			qty=1,
			rate=120,
			update_stock=1,
			use_serial_batch_fields=False,
			warehouse="_Test Warehouse - _TC",
		)

		si.reload()
		si_batch = get_batch_from_bundle(si.items[0].serial_and_batch_bundle)

		self.assertEqual(se_batch, si_batch)
		self.assertEqual(si.items[0].use_serial_batch_fields, 0)

		serial_and_batch_bundle = si.items[0].serial_and_batch_bundle
		change_in_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Sales Invoice",
				"voucher_no": si.name,
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
				"serial_and_batch_bundle": serial_and_batch_bundle,
			},
			"stock_value_difference",
		)

		self.assertEqual(change_in_value, 13.02 * -1)

		# with use serial and batch fields
		si = create_sales_invoice(
			item=item_code,
			qty=1,
			rate=120,
			update_stock=1,
			use_serial_batch_fields=True,
			warehouse="_Test Warehouse - _TC",
		)

		si.reload()

		self.assertEqual(si.items[0].use_serial_batch_fields, 1)

		serial_and_batch_bundle = si.items[0].serial_and_batch_bundle
		change_in_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Sales Invoice",
				"voucher_no": si.name,
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
				"serial_and_batch_bundle": serial_and_batch_bundle,
			},
			"stock_value_difference",
		)

		self.assertEqual(change_in_value, 13.02 * -1)

		doc.db_set("do_not_use_batchwise_valuation", original_value)

	@ERPNextTestSuite.change_settings("Selling Settings", {"set_zero_rate_for_expired_batch": True})
	def test_zero_valuation_for_standalone_credit_note_with_expired_batch(self):
		item_code = "_Test Item for Expiry Batch Zero Valuation"
		make_item_for_si(
			item_code,
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"has_expiry_date": 1,
				"shelf_life_in_days": 2,
				"create_new_batch": 1,
				"batch_number_series": "TBATCH-EBZV.####",
			},
		)

		se = make_stock_entry(
			item_code=item_code,
			qty=10,
			target="_Test Warehouse - _TC",
			rate=100,
		)

		# fetch batch no from bundle
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		si = create_sales_invoice(
			posting_date=add_days(nowdate(), 3),
			item=item_code,
			qty=-10,
			rate=100,
			is_return=1,
			update_stock=1,
			use_serial_batch_fields=1,
			do_not_save=1,
			do_not_submit=1,
		)

		si.items[0].batch_no = batch_no
		si.save()
		si.submit()

		si.reload()
		# check zero incoming rate in voucher
		self.assertEqual(si.items[0].incoming_rate, 0.0)

		# chekc zero incoming rate in stock ledger
		stock_ledger_entry = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Sales Invoice",
				"voucher_no": si.name,
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
			},
			["incoming_rate", "valuation_rate"],
			as_dict=True,
		)

		self.assertEqual(stock_ledger_entry.incoming_rate, 0.0)

	def test_inter_company_transaction_cost_center(self):
		si = create_sales_invoice(
			company="Wind Power LLC",
			customer="_Test Internal Customer",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			income_account="Sales - WP",
			expense_account="Cost of Goods Sold - WP",
			parent_cost_center="Main - WP",
			cost_center="Main - WP",
			currency="USD",
			do_not_save=1,
		)

		si.selling_price_list = "_Test Price List Rest of the World"
		si.submit()

		cost_center = frappe.db.get_value("Company", "_Test Company 1", "cost_center")
		frappe.db.set_value("Company", "_Test Company 1", "cost_center", None)

		target_doc = make_inter_company_transaction("Sales Invoice", si.name)

		self.assertEqual(target_doc.cost_center, None)
		self.assertEqual(target_doc.items[0].cost_center, None)

		frappe.db.set_value("Company", "_Test Company 1", "cost_center", cost_center)

	def test_debit_note_with_update_stock_validation(self):
		"""A Debit Note cannot update stock, and skips the selling price check."""
		si = create_sales_invoice(do_not_save=True)
		si.is_debit_note = 1
		si.update_stock = 1
		self.assertRaises(frappe.ValidationError, si.save)

		si.update_stock = 0
		frappe.db.set_value("Item", si.items[0].item_code, "last_purchase_rate", si.items[0].rate * 5)
		with self.change_settings("Selling Settings", {"validate_selling_price": 1}):
			si.save()

	def test_party_account_not_allowed_as_income_or_tax_account(self):
		si = create_sales_invoice(do_not_save=True)
		si.items[0].income_account = "Creditors - _TC"
		self.assertRaisesRegex(frappe.ValidationError, "is a Payable account", si.save)

		si = create_sales_invoice(do_not_save=True)
		si.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "Debtors - _TC",
				"description": "Test Tax",
				"rate": 10,
				"cost_center": "Main - _TC",
			},
		)
		self.assertRaisesRegex(frappe.ValidationError, "is a Receivable account", si.save)

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"maintain_same_sales_rate": 1, "maintain_same_rate_action": "Stop"}
	)
	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"over_billing_allowance": 0, "role_allowed_to_over_bill": None}
	)
	def test_rate_adjustment_does_not_bill_order_or_delivery_note(self):
		"""A rate adjustment on a partly billed delivery leaves the rest billable."""
		from erpnext.accounts.doctype.sales_invoice.mapper import (
			make_delivery_note as make_delivery_note_from_invoice,
		)
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		so = make_sales_order(rate=450, qty=2, po_no="PO-RATE-ADJ")
		dn = make_delivery_note(so.name)
		dn.submit()
		si = make_sales_invoice(dn.name)
		si.items[0].qty = 1
		si.submit()

		debit_note = frappe.copy_doc(si)
		debit_note.is_debit_note = 1
		debit_note.return_against = si.name
		debit_note.po_no = None
		debit_note.items[0].rate = debit_note.items[0].price_list_rate = 50
		debit_note.items[0].discount_percentage = debit_note.items[0].discount_amount = 0
		debit_note.submit()

		self.assertFalse(debit_note.items[0].so_detail or debit_note.items[0].dn_detail)
		self.assertEqual(debit_note.po_no, "PO-RATE-ADJ")
		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "billed_amt"), 450)
		self.assertEqual(frappe.db.get_value("Delivery Note Item", dn.items[0].name, "billed_amt"), 450)
		self.assertRaises(frappe.ValidationError, make_delivery_note_from_invoice, debit_note.name)

		rest = make_sales_invoice(dn.name)
		self.assertEqual(rest.items[0].qty, 1)
		rest.submit()
		self.assertEqual(frappe.db.get_value("Sales Order", so.name, "per_billed"), 100)


def get_stand_alone_return_args(item_code, **args):
	return {
		"company": "_Test Company with perpetual inventory",
		"debit_to": "Debtors - TCP1",
		"warehouse": "Stores - TCP1",
		"income_account": "Sales - TCP1",
		"expense_account": "Cost of Goods Sold - TCP1",
		"cost_center": "Main - TCP1",
		"item": item_code,
		"qty": -2,
		"rate": 1200,
		"is_return": 1,
		"update_stock": 1,
		**args,
	}


def make_item_for_si(item_code, properties=None):
	from erpnext.stock.doctype.item.test_item import make_item

	item = make_item(item_code, properties=properties)
	item.is_stock_item = 1
	item.save()
	return item


def set_advance_flag(company, flag, default_account):
	frappe.db.set_value("Company", company, "book_advance_payments_in_separate_party_account", flag)
	set_default_account(company, ADVANCE_RECEIVED, default_account)


def check_gl_entries(doc, voucher_no, expected_gle, posting_date, voucher_type="Sales Invoice"):
	gl = frappe.qb.DocType("GL Entry")
	q = (
		frappe.qb.from_(gl)
		.select(gl.account, gl.debit, gl.credit, gl.posting_date)
		.where(
			(gl.voucher_type == voucher_type)
			& (gl.voucher_no == voucher_no)
			& (gl.posting_date >= posting_date)
			& (gl.is_cancelled == 0)
		)
		.orderby(gl.posting_date, gl.account, gl.creation)
	)
	gl_entries = q.run(as_dict=True)

	doc.assertGreater(len(gl_entries), 0)

	# MariaDB and Postgres collate `account` differently, so the DB ordering isn't portable;
	# sort both sides identically (by the compared values) before the positional check.
	gl_entries = sorted(gl_entries, key=lambda g: (g.account, g.debit, g.credit))
	expected_gle = sorted(expected_gle, key=lambda e: (e[0], e[1], e[2]))

	for i, gle in enumerate(gl_entries):
		doc.assertEqual(expected_gle[i][0], gle.account)
		doc.assertEqual(expected_gle[i][1], gle.debit)
		doc.assertEqual(expected_gle[i][2], gle.credit)
		doc.assertEqual(getdate(expected_gle[i][3]), gle.posting_date)


def create_sales_invoice(**args):
	si = frappe.new_doc("Sales Invoice")
	args = frappe._dict(args)
	if args.posting_date:
		si.set_posting_time = 1
	si.posting_date = args.posting_date or nowdate()

	si.company = args.company or "_Test Company"
	si.customer = args.customer or "_Test Customer"
	si.debit_to = args.debit_to or "Debtors - _TC"
	si.update_stock = args.update_stock
	si.is_pos = args.is_pos
	si.is_return = args.is_return
	si.return_against = args.return_against
	si.currency = args.currency or "INR"
	si.conversion_rate = args.conversion_rate or 1
	si.naming_series = args.naming_series or "T-SINV-"
	si.cost_center = args.parent_cost_center
	si.is_internal_customer = args.is_internal_customer or 0
	if args.is_created_using_pos:
		si.is_pos = 1
		si.is_created_using_pos = 1
		pos_profile = None
		if not args.pos_profile:
			pos_profile = make_pos_profile()
			pos_profile.save()
		si.pos_profile = args.pos_profile or pos_profile.name

	bundle_id = None
	if si.update_stock and (args.get("batch_no") or args.get("serial_no")):
		batches = {}
		qty = args.qty if args.qty is not None else 1
		item_code = args.item or args.item_code or "_Test Item"
		if args.get("batch_no"):
			batches = frappe._dict({args.batch_no: qty})

		serial_nos = args.get("serial_no") or []

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": item_code,
					"warehouse": args.warehouse or "_Test Warehouse - _TC",
					"qty": qty,
					"batches": batches,
					"voucher_type": "Sales Invoice",
					"serial_nos": serial_nos,
					"type_of_transaction": "Outward" if not args.is_return else "Inward",
					"posting_date": si.posting_date or today(),
					"posting_time": si.posting_time,
					"do_not_submit": True,
				}
			)
		).name

	si.append(
		"items",
		{
			"item_code": args.item or args.item_code or "_Test Item",
			"item_name": args.item_name or "_Test Item",
			"description": args.description or "_Test Item",
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"target_warehouse": args.target_warehouse,
			"qty": args.qty if args.qty is not None else 1,
			"uom": args.uom or "Nos",
			"stock_uom": args.uom or "Nos",
			"rate": args.rate if args.get("rate") is not None else 100,
			"price_list_rate": args.price_list_rate if args.get("price_list_rate") is not None else 100,
			"income_account": args.income_account or "Sales - _TC",
			"expense_account": args.expense_account or "Cost of Goods Sold - _TC",
			"discount_account": args.discount_account or None,
			"discount_amount": args.discount_amount or 0,
			"asset": args.asset or None,
			"cost_center": args.cost_center or "_Test Cost Center - _TC",
			"conversion_factor": args.get("conversion_factor", 1),
			"incoming_rate": args.incoming_rate or 0,
			"serial_and_batch_bundle": bundle_id,
			"allow_zero_valuation_rate": args.allow_zero_valuation_rate or 0,
			"use_serial_batch_fields": args.use_serial_batch_fields or 0,
		},
	)

	if not args.do_not_save:
		si.insert()
		if not args.do_not_submit:
			si.submit()
		else:
			si.payment_schedule = []

		si.load_from_db()
	else:
		si.payment_schedule = []

	return si


def create_sales_invoice_against_cost_center(**args):
	si = frappe.new_doc("Sales Invoice")
	args = frappe._dict(args)
	if args.posting_date:
		si.set_posting_time = 1
	si.posting_date = args.posting_date or nowdate()

	si.company = args.company or "_Test Company"
	si.cost_center = args.cost_center or "_Test Cost Center - _TC"
	si.customer = args.customer or "_Test Customer"
	si.debit_to = args.debit_to or "Debtors - _TC"
	si.update_stock = args.update_stock
	si.is_pos = args.is_pos
	si.is_return = args.is_return
	si.return_against = args.return_against
	si.currency = args.currency or "INR"
	si.conversion_rate = args.conversion_rate or 1

	si.append(
		"items",
		{
			"item_code": args.item or args.item_code or "_Test Item",
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"qty": args.qty or 1,
			"rate": args.rate or 100,
			"income_account": "Sales - _TC",
			"expense_account": "Cost of Goods Sold - _TC",
			"cost_center": args.cost_center or "_Test Cost Center - _TC",
		},
	)

	if not args.do_not_save:
		si.insert()
		if not args.do_not_submit:
			si.submit()
		else:
			si.payment_schedule = []
	else:
		si.payment_schedule = []

	return si


def get_outstanding_amount(against_voucher_type, against_voucher, account, party, party_type):
	balance = frappe.get_all(
		"GL Entry",
		filters={
			"against_voucher_type": against_voucher_type,
			"against_voucher": against_voucher,
			"account": account,
			"party": party,
			"party_type": party_type,
		},
		fields=[
			{"SUM": "debit_in_account_currency", "as": "debit"},
			{"SUM": "credit_in_account_currency", "as": "credit"},
		],
	)
	bal = flt(balance[0].debit) - flt(balance[0].credit)

	if against_voucher_type == "Purchase Invoice":
		bal = bal * -1

	return bal


def get_taxes_and_charges():
	return [
		{
			"account_head": "_Test Account Excise Duty - TCP1",
			"charge_type": "On Net Total",
			"cost_center": "Main - TCP1",
			"description": "Excise Duty",
			"doctype": "Sales Taxes and Charges",
			"idx": 1,
			"included_in_print_rate": 1,
			"parentfield": "taxes",
			"rate": 12,
		},
		{
			"account_head": "_Test Account Education Cess - TCP1",
			"charge_type": "On Previous Row Amount",
			"cost_center": "Main - TCP1",
			"description": "Education Cess",
			"doctype": "Sales Taxes and Charges",
			"idx": 2,
			"included_in_print_rate": 1,
			"parentfield": "taxes",
			"rate": 2,
			"row_id": 1,
		},
	]


def create_internal_parties():
	from erpnext.selling.doctype.customer.test_customer import create_internal_customer

	create_internal_customer(
		customer_name="_Test Internal Customer",
		represents_company="_Test Company 1",
		allowed_to_interact_with="Wind Power LLC",
	)

	create_internal_customer(
		customer_name="_Test Internal Customer 3",
		represents_company="_Test Company",
		allowed_to_interact_with="_Test Company",
	)

	account = create_account(
		account_name="Unrealized Profit",
		parent_account="Current Liabilities - _TC",
		company="_Test Company",
	)

	set_default_account("_Test Company", UNREALIZED_PROFIT_LOSS, account)

	create_internal_supplier(
		supplier_name="_Test Internal Supplier",
		represents_company="Wind Power LLC",
		allowed_to_interact_with="_Test Company 1",
	)

	create_internal_supplier(
		supplier_name="_Test Internal Customer 3",
		represents_company="_Test Company",
		allowed_to_interact_with="_Test Company",
	)


def create_internal_supplier(supplier_name, represents_company, allowed_to_interact_with):
	if not frappe.db.exists("Supplier", supplier_name):
		supplier = frappe.get_doc(
			{
				"supplier_group": "_Test Supplier Group",
				"supplier_name": supplier_name,
				"doctype": "Supplier",
				"is_internal_supplier": 1,
				"represents_company": represents_company,
			}
		)

		supplier.append("companies", {"company": allowed_to_interact_with})
		supplier.insert()
		supplier_name = supplier.name
	else:
		supplier_name = frappe.db.exists("Supplier", supplier_name)

	return supplier_name


def setup_accounts():
	## Create internal transfer account
	account = create_account(
		account_name="Unrealized Profit",
		parent_account="Current Liabilities - TCP1",
		company="_Test Company with perpetual inventory",
	)

	set_default_account("_Test Company with perpetual inventory", UNREALIZED_PROFIT_LOSS, account)


def add_taxes(doc):
	doc.append(
		"taxes",
		{
			"account_head": "_Test Account Excise Duty - TCP1",
			"charge_type": "On Net Total",
			"cost_center": "Main - TCP1",
			"description": "Excise Duty",
			"rate": 12,
		},
	)


def make_internal_sales_and_purchase_invoice():
	si = create_sales_invoice(
		company="_Test Company with perpetual inventory",
		customer="_Test Internal Customer 2",
		debit_to="Debtors - TCP1",
		warehouse="Stores - TCP1",
		income_account="Sales - TCP1",
		expense_account="Cost of Goods Sold - TCP1",
		cost_center="Main - TCP1",
		currency="INR",
		do_not_save=1,
	)
	si.selling_price_list = "_Test Price List Rest of the World"
	si.update_stock = 1
	si.items[0].target_warehouse = "Work In Progress - TCP1"
	make_stock_entry(
		target="Stores - TCP1", company="_Test Company with perpetual inventory", qty=1, basic_rate=100
	)
	si.submit()

	pi = make_inter_company_transaction("Sales Invoice", si.name)
	pi.items[0].warehouse = "Finished Goods - TCP1"
	pi.submit()
	return si, pi


def make_recurring_reference_invoice(from_date, to_date, service_dates):
	"""Return an unsaved Sales Invoice for the period, with one deferred item row per service date range."""
	deferred_account = create_account(
		account_name="Deferred Revenue",
		parent_account="Current Liabilities - _TC",
		company="_Test Company",
	)
	item = create_item("_Test Item for Deferred Accounting")
	item.enable_deferred_revenue = 1
	item.item_defaults[0].deferred_revenue_account = deferred_account
	item.save()

	reference = create_sales_invoice(item=item.name, posting_date=from_date, do_not_save=True)
	reference.set_posting_time = 1
	reference.from_date = from_date
	reference.to_date = to_date
	reference.items[0].enable_deferred_revenue = 1
	reference.items[0].deferred_revenue_account = deferred_account
	first_row = reference.items[0].as_dict(no_default_fields=True)
	reference.items = []
	for service_start_date, service_end_date in service_dates:
		row = reference.append("items", first_row)
		row.service_start_date = service_start_date
		row.service_end_date = service_end_date
	return reference


def make_recurring_invoice(reference, from_date, to_date):
	"""Same steps as Auto Repeat: copy without no_copy fields, set dates and period, call on_recurring."""
	new_invoice = frappe.copy_doc(reference, ignore_no_copy=False)
	new_invoice.set_posting_time = 1
	new_invoice.posting_date = from_date
	new_invoice.from_date = from_date
	new_invoice.to_date = to_date
	auto_repeat = frappe._dict(frequency="Monthly")
	new_invoice.run_method("on_recurring", reference_doc=reference, auto_repeat_doc=auto_repeat)
	return new_invoice.insert()


def create_customer_advance():
	from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry

	return create_payment_entry(
		company="_Test Company",
		payment_type="Receive",
		party_type="Customer",
		party="_Test Customer",
		paid_from="Debtors - _TC",
		paid_to="Cash - _TC",
		paid_amount=500,
		save=True,
		submit=True,
	)


def make_unsaved_invoice(doctype, **fields):
	"""Build an invoice the way a client sends it to `run_doc_method`. `set_advances` allocates against `grand_total`."""
	return frappe.get_doc(
		{
			"doctype": doctype,
			"company": "_Test Company",
			"customer": "_Test Customer",
			"grand_total": 0,
			**fields,
		}
	)
