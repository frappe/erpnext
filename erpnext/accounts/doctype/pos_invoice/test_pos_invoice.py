# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt
import copy

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, nowdate, nowtime

from erpnext.accounts.doctype.mode_of_payment.test_mode_of_payment import (
	set_default_account_for_mode_of_payment,
)
from erpnext.accounts.doctype.pos_invoice.pos_invoice import make_sales_return
from erpnext.accounts.doctype.pos_profile.test_pos_profile import make_pos_profile
from erpnext.accounts.doctype.sales_invoice.sales_invoice import PartialPaymentValidationError
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos
from erpnext.tests.permission_test_utils import (
	as_user,
	assert_not_found,
	assert_refused,
	assert_refused_for_names,
	make_fenced_user,
)
from erpnext.tests.utils import ERPNextTestSuite


class POSInvoiceTestMixin(ERPNextTestSuite):
	def setUp(self):
		from erpnext.accounts.doctype.pos_closing_entry.test_pos_closing_entry import init_user_and_profile

		self.load_test_records("Stock Entry")
		self.test_user, self.pos_profile = init_user_and_profile()

		if frappe.session.user != "Administrator":
			frappe.set_user("Administrator")

		frappe.db.set_single_value("Selling Settings", "validate_selling_price", 0)
		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")
		make_stock_entry(target="_Test Warehouse - _TC", item_code="_Test Item", qty=800, basic_rate=100)

		mode_of_payment = frappe.get_doc("Mode of Payment", "Bank Draft")
		set_default_account_for_mode_of_payment(mode_of_payment, "_Test Company", "_Test Bank - _TC")


class TestPOSInvoice(POSInvoiceTestMixin):
	def setUp(self):
		super().setUp()
		from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry

		self.opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

	def test_draft_save_does_not_warn_about_zero_incoming_rate(self):
		pos_inv = create_pos_invoice(do_not_submit=1)
		pos_inv.reload()
		frappe.clear_messages()
		pos_inv.save()
		self.assertFalse([msg for msg in frappe.get_message_log() if "has zero rate" in str(msg)])

	def test_partner_change_preserves_explicit_commission_rate(self):
		partners = [
			frappe.get_doc(
				{
					"doctype": "Sales Partner",
					"partner_name": "Test POS Commission " + frappe.generate_hash(length=10),
					"territory": "All Territories",
					"commission_rate": rate,
				}
			).insert()
			for rate in (5, 8)
		]
		frappe.db.set_value("Item", "_Test Item", "grant_commission", 1)
		for rate in (6, 0):
			with self.subTest(rate=rate):
				doc = create_pos_invoice(qty=10, rate=100, do_not_save=True)
				doc.sales_partner = partners[0].name
				self.assertIsNone(doc.commission_rate)
				doc.save()
				self.assertEqual(doc.commission_rate, 5)
				self.assertEqual(doc.total_commission, 50)

				doc.commission_rate = 7
				doc.save()
				doc.sales_partner = partners[1].name
				doc.commission_rate = rate
				doc.save()
				doc.reload()
				self.assertEqual(doc.commission_rate, rate)
				self.assertEqual(doc.total_commission, 1000 * rate / 100)

	def test_timestamp_change(self):
		w = create_pos_invoice(do_not_save=1)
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

	def test_drop_ship_item_not_allowed(self):
		inv = create_pos_invoice(qty=1, rate=100, do_not_save=1)
		inv.items[0].delivered_by_supplier = 1
		with self.assertRaisesRegex(frappe.ValidationError, "drop shipping"):
			inv.insert()

		inv.update_stock = 0
		inv.insert()

	def test_change_naming_series(self):
		inv = create_pos_invoice(do_not_submit=1)
		inv.naming_series = "TEST-"

		self.assertRaises(frappe.CannotChangeConstantError, inv.save)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"round_row_wise_tax": 0})
	@ERPNextTestSuite.change_settings("System Settings", {"currency_precision": 2})
	def test_discount_and_inclusive_tax(self):
		inv = create_pos_invoice(qty=100, rate=50, do_not_save=1)
		inv.append(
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
		inv.insert()

		self.assertEqual(inv.net_total, 4385.96)
		self.assertEqual(inv.grand_total, 5000)

		inv.reload()

		inv.discount_amount = 100
		inv.apply_discount_on = "Net Total"
		inv.payment_schedule = []

		inv.save()

		self.assertEqual(inv.net_total, 4285.96)
		self.assertEqual(inv.grand_total, 4885.99)

		inv.reload()

		inv.discount_amount = 100
		inv.apply_discount_on = "Grand Total"
		inv.payment_schedule = []

		inv.save()

		self.assertEqual(inv.net_total, 4298.25)
		self.assertEqual(inv.taxes[0].tax_amount_after_discount_amount, 601.75)
		self.assertEqual(inv.taxes[0].total, 4900)
		self.assertEqual(inv.grand_total, 4900.00)

	def test_tax_calculation_with_multiple_items(self):
		inv = create_pos_invoice(qty=84, rate=4.6, do_not_save=True)
		item_row = inv.get("items")[0]
		for qty in (54, 288, 144, 430):
			item_row_copy = copy.deepcopy(item_row)
			item_row_copy.qty = qty
			inv.append("items", item_row_copy)

		inv.append(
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
		inv.insert()

		self.assertEqual(inv.net_total, 4600)

		self.assertEqual(inv.get("taxes")[0].tax_amount, 874.0)
		self.assertEqual(inv.get("taxes")[0].total, 5474.0)

		self.assertEqual(inv.grand_total, 5474.0)

	def test_tax_calculation_with_item_tax_template(self):
		inv = create_pos_invoice(qty=84, rate=4.6, do_not_save=1)
		item_row = inv.get("items")[0]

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
			inv.append("items", item_row_copy)

		inv.append(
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
		inv.append(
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
		inv.append(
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
		inv.insert()

		self.assertEqual(inv.net_total, 4600)

		self.assertEqual(inv.get("taxes")[0].tax_amount, 502.41)
		self.assertEqual(inv.get("taxes")[0].total, 5102.41)

		self.assertEqual(inv.get("taxes")[1].tax_amount, 197.80)
		self.assertEqual(inv.get("taxes")[1].total, 5300.21)

		self.assertEqual(inv.get("taxes")[2].tax_amount, 375.36)
		self.assertEqual(inv.get("taxes")[2].total, 5675.57)

		self.assertEqual(inv.grand_total, 5675.57)
		self.assertEqual(inv.rounding_adjustment, 0.43)
		self.assertEqual(inv.rounded_total, 5676.0)

	def test_tax_calculation_with_multiple_items_and_discount(self):
		inv = create_pos_invoice(qty=1, rate=75, do_not_save=True)
		item_row = inv.get("items")[0]
		for rate in (500, 200, 100, 50, 50):
			item_row_copy = copy.deepcopy(item_row)
			item_row_copy.price_list_rate = rate
			item_row_copy.rate = rate
			inv.append("items", item_row_copy)

		inv.apply_discount_on = "Net Total"
		inv.discount_amount = 75.0

		inv.append(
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
		inv.insert()

		self.assertEqual(inv.total, 975)
		self.assertEqual(inv.net_total, 900)

		self.assertEqual(inv.get("taxes")[0].tax_amount, 216.0)
		self.assertEqual(inv.get("taxes")[0].total, 1116.0)

		self.assertEqual(inv.grand_total, 1116.0)

	def test_pos_returns_with_repayment(self):
		pos = create_pos_invoice(qty=10, do_not_save=True)

		pos.set("payments", [])
		pos.append("payments", {"mode_of_payment": "Bank Draft", "amount": 500})
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 500, "default": 1})
		pos.insert()
		pos.submit()

		pos_return = make_sales_return(pos.name)

		pos_return.insert()
		pos_return.submit()

		self.assertEqual(pos_return.get("payments")[0].amount, -500)
		self.assertEqual(pos_return.get("payments")[1].amount, -500)

	def test_pos_return_with_disabled_sales_person(self):
		sales_person = "_Test Sales Person 2"
		other_sales_person = "_Test Sales Person 1"

		pos = create_pos_invoice(qty=1, rate=1000, do_not_save=True)
		pos.append("sales_team", {"sales_person": sales_person, "allocated_percentage": 100})
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 1000, "default": 1})
		pos.insert()
		pos.submit()

		frappe.db.set_value("Sales Person", sales_person, "enabled", 0)
		frappe.db.set_value("Sales Person", other_sales_person, "enabled", 0)
		try:
			with self.subTest("sales person newly assigned on the return is rejected"):
				pos_return = make_sales_return(pos.name)
				pos_return.sales_team = []
				pos_return.append(
					"sales_team", {"sales_person": other_sales_person, "allocated_percentage": 100}
				)
				self.assertRaisesRegex(frappe.ValidationError, "is disabled", pos_return.save)

			with self.subTest("return against the pos invoice is allowed"):
				pos_return = make_sales_return(pos.name)
				pos_return.submit()
				self.assertEqual([d.sales_person for d in pos_return.sales_team], [sales_person])
		finally:
			frappe.db.set_value("Sales Person", sales_person, "enabled", 1)
			frappe.db.set_value("Sales Person", other_sales_person, "enabled", 1)

	def test_pos_return_for_serialized_item(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		se = make_serialized_item(
			self,
			company="_Test Company",
			target_warehouse="Stores - _TC",
			cost_center="Main - _TC",
			expense_account="Cost of Goods Sold - _TC",
		)

		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)

		pos = create_pos_invoice(
			company="_Test Company",
			debit_to="Debtors - _TC",
			account_for_change_amount="Cash - _TC",
			warehouse="Stores - _TC",
			income_account="Sales - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			item=se.get("items")[0].item_code,
			serial_no=[serial_nos[0]],
			rate=1000,
			do_not_save=1,
		)

		pos.append("payments", {"mode_of_payment": "Cash", "amount": 1000, "default": 1})

		pos.insert()
		pos.submit()

		pos_return = make_sales_return(pos.name)

		pos_return.insert()
		pos_return.submit()
		self.assertEqual(
			get_serial_nos_from_bundle(pos_return.get("items")[0].serial_and_batch_bundle)[0], serial_nos[0]
		)

	def test_duplicate_serial_no_in_open_pos_invoice(self):
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			SerialNoDuplicateError,
		)

		item_code = make_item(properties={"is_stock_item": 1, "has_serial_no": 1}).name
		serial_nos = [f"{item_code}-SN1", f"{item_code}-SN2"]
		make_stock_entry(
			item_code=item_code,
			to_warehouse="_Test Warehouse - _TC",
			qty=2,
			rate=100,
			serial_no="\n".join(serial_nos),
			use_serial_batch_fields=1,
		)

		pos = create_pos_invoice(
			item=item_code, serial_no=serial_nos[0], use_serial_batch_fields=1, rate=100, do_not_save=1
		)
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 100, "default": 1})
		pos.insert()
		pos.submit()

		for serial_no in serial_nos:
			receipt = make_stock_entry(
				item_code=item_code,
				to_warehouse="Stores - _TC",
				qty=1,
				rate=100,
				serial_no=serial_no,
				use_serial_batch_fields=1,
				do_not_submit=True,
			)
			self.assertRaises(SerialNoDuplicateError, receipt.submit)

	def test_partial_pos_returns(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		se = make_serialized_item(
			self,
			company="_Test Company",
			target_warehouse="Stores - _TC",
			cost_center="Main - _TC",
			expense_account="Cost of Goods Sold - _TC",
		)

		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)

		pos = create_pos_invoice(
			company="_Test Company",
			debit_to="Debtors - _TC",
			account_for_change_amount="Cash - _TC",
			warehouse="Stores - _TC",
			income_account="Sales - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			item=se.get("items")[0].item_code,
			serial_no=serial_nos,
			qty=2,
			rate=1000,
			do_not_save=1,
		)

		pos.append("payments", {"mode_of_payment": "Cash", "amount": 2000, "default": 1})

		pos.insert()
		pos.submit()
		pos.reload()

		pos_return1 = make_sales_return(pos.name)

		# partial return 1
		pos_return1.get("items")[0].qty = -1
		pos_return1.set("payments", [])
		pos_return1.append("payments", {"mode_of_payment": "Cash", "amount": -1000, "default": 1})
		pos_return1.paid_amount = -1000
		pos_return1.submit()
		pos_return1.reload()

		bundle_id = frappe.get_doc(
			"Serial and Batch Bundle", pos_return1.get("items")[0].serial_and_batch_bundle
		)

		bundle_id.load_from_db()

		serial_no = bundle_id.entries[0].serial_no
		self.assertEqual(serial_no, serial_nos[0])

		# partial return 2
		pos_return2 = make_sales_return(pos.name)
		pos_return2.set("payments", [])
		pos_return2.append("payments", {"mode_of_payment": "Cash", "amount": -1000, "default": 1})
		pos_return2.paid_amount = -1000
		pos_return2.submit()

		self.assertEqual(pos_return2.get("items")[0].qty, -1)
		serial_no = get_serial_nos_from_bundle(pos_return2.get("items")[0].serial_and_batch_bundle)[0]
		self.assertEqual(serial_no, serial_nos[1])

	def test_pos_change_amount(self):
		pos = create_pos_invoice(
			company="_Test Company",
			debit_to="Debtors - _TC",
			income_account="Sales - _TC",
			expense_account="Cost of Goods Sold - _TC",
			rate=105,
			cost_center="Main - _TC",
			do_not_save=True,
		)

		pos.set("payments", [])
		pos.append("payments", {"mode_of_payment": "Bank Draft", "amount": 108})
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 2, "default": 1})

		pos.insert()
		pos.submit()

		self.assertEqual(pos.grand_total, 105.0)
		self.assertEqual(pos.change_amount, 5.0)

		pos_return = make_sales_return(pos.name).insert()
		self.assertEqual([row.amount for row in pos_return.payments], [-105, 0])

	def test_without_payment(self):
		inv = create_pos_invoice(do_not_save=1)
		# Check that the invoice cannot be submitted without payments
		inv.payments = []
		self.assertRaises(frappe.ValidationError, inv.insert)

	def test_partial_payment(self):
		pos_inv = create_pos_invoice(rate=10000, do_not_save=1)
		pos_inv.append(
			"payments",
			{"mode_of_payment": "Cash", "amount": 9000},
		)
		pos_inv.insert()
		self.assertRaises(PartialPaymentValidationError, pos_inv.submit)

	def test_partly_paid_invoices(self):
		set_allow_partial_payment(self.pos_profile, 1)

		pos_inv = create_pos_invoice(pos_profile=self.pos_profile.name, rate=100, do_not_save=1)
		pos_inv.append(
			"payments",
			{"mode_of_payment": "Cash", "amount": 90},
		)
		pos_inv.save()
		pos_inv.submit()

		self.assertEqual(pos_inv.paid_amount, 90)
		self.assertEqual(pos_inv.status, "Partly Paid")

		pos_inv.update_payments(payments=[{"mode_of_payment": "Cash", "amount": 10}])
		self.assertEqual(pos_inv.paid_amount, 100)
		self.assertEqual(pos_inv.status, "Paid")

		set_allow_partial_payment(self.pos_profile, 0)

	def test_collecting_more_than_outstanding_updates_change_amounts(self):
		set_allow_partial_payment(self.pos_profile, 1)
		pos_inv = create_pos_invoice(pos_profile=self.pos_profile.name, rate=110, do_not_save=True)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "amount": 40})
		pos_inv.insert().submit()

		pos_inv.update_payments(payments=[{"mode_of_payment": "Cash", "amount": 80}])
		pos_inv.reload()

		self.assertEqual((pos_inv.paid_amount, pos_inv.outstanding_amount), (120, 0))
		self.assertEqual((pos_inv.change_amount, pos_inv.base_change_amount), (10, 10))

	def test_discounted_invoice_status(self):
		set_allow_partial_payment(self.pos_profile, 1)
		pos_inv = create_pos_invoice(
			pos_profile=self.pos_profile.name, rate=100, is_discounted=1, do_not_save=1
		)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "amount": 90})
		pos_inv.insert()

		# Seed the lookup records because Invoice Discounting only accepts Sales Invoice links.
		discounting = frappe.get_doc(
			doctype="Invoice Discounting",
			name=frappe.generate_hash(length=10),
			company=pos_inv.company,
			docstatus=1,
			status="Disbursed",
		)
		discounting.db_insert()
		frappe.get_doc(
			doctype="Discounted Invoice",
			parent=discounting.name,
			parenttype=discounting.doctype,
			parentfield="invoices",
			sales_invoice=pos_inv.name,
			docstatus=1,
		).db_insert()

		pos_inv.submit()
		pos_inv.reload()
		self.assertEqual(pos_inv.docstatus, 1)
		self.assertEqual(pos_inv.outstanding_amount, 10)
		self.assertEqual(pos_inv.status, "Partly Paid and Discounted")

		for outstanding_amount, due_date, expected_status in (
			(10, add_days(nowdate(), -1), "Overdue"),
			(10, nowdate(), "Partly Paid"),
			(100, nowdate(), "Unpaid"),
		):
			with self.subTest(status=expected_status):
				pos_inv.outstanding_amount = outstanding_amount
				pos_inv.due_date = due_date
				discounting.db_set("status", "Disbursed")
				pos_inv.set_status()
				self.assertEqual(pos_inv.status, f"{expected_status} and Discounted")

				discounting.db_set("status", "Settled")
				pos_inv.set_status()
				self.assertEqual(pos_inv.status, expected_status)

	def test_multi_payment_for_partly_paid_invoices(self):
		set_allow_partial_payment(self.pos_profile, 1)

		pos_inv = create_pos_invoice(pos_profile=self.pos_profile.name, rate=100, do_not_save=1)
		pos_inv.append(
			"payments",
			{"mode_of_payment": "Cash", "amount": 90},
		)
		pos_inv.save()
		pos_inv.submit()

		self.assertEqual(pos_inv.paid_amount, 90)
		self.assertEqual(pos_inv.status, "Partly Paid")

		pos_inv.update_payments(payments=[{"mode_of_payment": "Cash", "amount": 5}])
		self.assertEqual(pos_inv.paid_amount, 95)
		self.assertEqual(pos_inv.status, "Partly Paid")

		pos_inv.update_payments(payments=[{"mode_of_payment": "Cash", "amount": 5}])
		self.assertEqual(pos_inv.paid_amount, 100)
		self.assertEqual(pos_inv.status, "Paid")

		set_allow_partial_payment(self.pos_profile, 0)

	def test_serialized_item_transaction(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		se = make_serialized_item(
			self,
			company="_Test Company",
			target_warehouse="Stores - _TC",
			cost_center="Main - _TC",
			expense_account="Cost of Goods Sold - _TC",
		)

		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)

		pos = create_pos_invoice(
			company="_Test Company",
			debit_to="Debtors - _TC",
			account_for_change_amount="Cash - _TC",
			warehouse="Stores - _TC",
			income_account="Sales - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			item=se.get("items")[0].item_code,
			rate=1000,
			serial_no=[serial_nos[0]],
			do_not_save=1,
		)

		pos.append("payments", {"mode_of_payment": "Bank Draft", "amount": 1000})

		pos.insert()
		pos.submit()

		pos2 = create_pos_invoice(
			company="_Test Company",
			debit_to="Debtors - _TC",
			account_for_change_amount="Cash - _TC",
			warehouse="Stores - _TC",
			income_account="Sales - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			item=se.get("items")[0].item_code,
			rate=1000,
			serial_no=[serial_nos[0]],
			do_not_save=1,
		)

		pos2.append("payments", {"mode_of_payment": "Bank Draft", "amount": 1000})

		pos2.insert()
		self.assertRaises(frappe.ValidationError, pos2.submit)

	def test_delivered_serialized_item_transaction(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		se = make_serialized_item(
			self,
			company="_Test Company",
			target_warehouse="Stores - _TC",
			cost_center="Main - _TC",
			expense_account="Cost of Goods Sold - _TC",
		)

		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)

		si = create_sales_invoice(
			company="_Test Company",
			debit_to="Debtors - _TC",
			account_for_change_amount="Cash - _TC",
			warehouse="Stores - _TC",
			income_account="Sales - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			item=se.get("items")[0].item_code,
			rate=1000,
			update_stock=1,
			serial_no=[serial_nos[0]],
			do_not_save=1,
		)

		si.insert()
		si.submit()

		pos2 = create_pos_invoice(
			company="_Test Company",
			debit_to="Debtors - _TC",
			account_for_change_amount="Cash - _TC",
			warehouse="Stores - _TC",
			income_account="Sales - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			item=se.get("items")[0].item_code,
			rate=1000,
			serial_no=[serial_nos[0]],
			do_not_save=1,
			ignore_sabb_validation=True,
		)

		pos2.append("payments", {"mode_of_payment": "Bank Draft", "amount": 1000})

		pos2.insert()
		self.assertRaises(frappe.ValidationError, pos2.submit)

	def test_invalid_serial_no_validation(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		se = make_serialized_item(
			self,
			company="_Test Company",
			target_warehouse="Stores - _TC",
			cost_center="Main - _TC",
			expense_account="Cost of Goods Sold - _TC",
		)
		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)[0] + "wrong"

		pos = create_pos_invoice(
			company="_Test Company",
			debit_to="Debtors - _TC",
			account_for_change_amount="Cash - _TC",
			warehouse="Stores - _TC",
			income_account="Sales - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			item=se.get("items")[0].item_code,
			rate=1000,
			qty=2,
			serial_nos=[serial_nos],
			do_not_save=1,
		)

		pos.get("items")[0].has_serial_no = 1

		self.assertRaises(frappe.ValidationError, pos.insert)

	def test_value_error_on_serial_no_validation(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		se = make_serialized_item(
			self,
			company="_Test Company",
			target_warehouse="Stores - _TC",
			cost_center="Main - _TC",
			expense_account="Cost of Goods Sold - _TC",
		)
		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)

		# make a pos invoice
		pos = create_pos_invoice(
			company="_Test Company",
			debit_to="Debtors - _TC",
			account_for_change_amount="Cash - _TC",
			warehouse="Stores - _TC",
			income_account="Sales - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			item=se.get("items")[0].item_code,
			rate=1000,
			serial_no=[serial_nos[0]],
			qty=1,
			do_not_save=1,
		)
		pos.get("items")[0].has_serial_no = 1
		pos.set("payments", [])
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 1000, "default": 1})
		pos = pos.save().submit()

		# make a return
		pos_return = make_sales_return(pos.name)
		pos_return.paid_amount = pos_return.grand_total
		pos_return.save()
		pos_return.submit()

		# set docstatus to 2 for pos to trigger this issue
		frappe.db.set_value("POS Invoice", pos.name, "docstatus", 2)

		pos2 = create_pos_invoice(
			company="_Test Company",
			debit_to="Debtors - _TC",
			account_for_change_amount="Cash - _TC",
			warehouse="Stores - _TC",
			income_account="Sales - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			item=se.get("items")[0].item_code,
			rate=1000,
			serial_no=[serial_nos[0]],
			qty=1,
			do_not_save=1,
		)

		pos2.get("items")[0].has_serial_no = 1
		# Value error should not be triggered on validation
		pos2.save()

	def test_loyalty_points(self):
		from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
			get_loyalty_program_details_with_points,
		)

		frappe.db.set_value("Customer", "Test Loyalty Customer", "loyalty_program", "Test Single Loyalty")
		before_lp_details = get_loyalty_program_details_with_points(
			"Test Loyalty Customer", company="_Test Company", loyalty_program="Test Single Loyalty"
		)

		inv = create_pos_invoice(customer="Test Loyalty Customer", rate=10000, do_not_save=1)
		inv.append(
			"payments",
			{"mode_of_payment": "Cash", "amount": 10000},
		)
		inv.insert()
		inv.submit()

		lpe = frappe.get_doc(
			"Loyalty Point Entry",
			{"invoice_type": "POS Invoice", "invoice": inv.name, "customer": inv.customer},
		)
		after_lp_details = get_loyalty_program_details_with_points(
			inv.customer, company=inv.company, loyalty_program=inv.loyalty_program
		)

		self.assertEqual(inv.get("loyalty_program"), "Test Single Loyalty")
		self.assertEqual(lpe.loyalty_points, 10)
		self.assertEqual(after_lp_details.loyalty_points, before_lp_details.loyalty_points + 10)

		inv.cancel()
		after_cancel_lp_details = get_loyalty_program_details_with_points(
			inv.customer, company=inv.company, loyalty_program=inv.loyalty_program
		)
		self.assertEqual(after_cancel_lp_details.loyalty_points, before_lp_details.loyalty_points)

	def test_loyalty_points_redeemption(self):
		from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
			get_loyalty_program_details_with_points,
		)

		frappe.db.set_value("Customer", "Test Loyalty Customer", "loyalty_program", "Test Single Loyalty")
		# add 10 loyalty points
		pos_inv = create_pos_invoice(customer="Test Loyalty Customer", rate=10000, do_not_save=1)
		pos_inv.append(
			"payments",
			{"mode_of_payment": "Cash", "amount": 10000},
		)
		pos_inv.paid_amount = 10000
		pos_inv.submit()

		before_lp_details = get_loyalty_program_details_with_points(
			"Test Loyalty Customer", company="_Test Company", loyalty_program="Test Single Loyalty"
		)

		inv = create_pos_invoice(customer="Test Loyalty Customer", rate=10000, do_not_save=1)
		inv.redeem_loyalty_points = 1
		inv.loyalty_points = before_lp_details.loyalty_points
		inv.loyalty_amount = inv.loyalty_points * before_lp_details.conversion_factor
		inv.append(
			"payments",
			{"mode_of_payment": "Cash", "amount": 10000 - inv.loyalty_amount},
		)
		inv.paid_amount = 10000
		inv.submit()

		after_redeem_lp_details = get_loyalty_program_details_with_points(
			inv.customer, company=inv.company, loyalty_program=inv.loyalty_program
		)
		self.assertEqual(after_redeem_lp_details.loyalty_points, 9)

	def test_cross_doctype_loyalty_points_redemption(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		customer_name = "Test Loyalty Customer"
		frappe.db.set_value("Customer", customer_name, "loyalty_program", "Test Single Loyalty")

		# 1. Earn loyalty points on POS Invoice
		pos_inv = create_pos_invoice(customer=customer_name, rate=10000, do_not_save=1)
		pos_inv.append(
			"payments",
			{"mode_of_payment": "Cash", "amount": 10000},
		)
		pos_inv.paid_amount = 10000
		pos_inv.submit()

		pos_lpe = frappe.get_doc(
			"Loyalty Point Entry",
			{"invoice_type": "POS Invoice", "invoice": pos_inv.name, "customer": customer_name},
		)
		self.assertEqual(pos_lpe.loyalty_points, 10)

		# 2. Redeem loyalty points on Sales Invoice
		si = create_sales_invoice(customer=customer_name, qty=1, rate=100, do_not_save=True)
		si.redeem_loyalty_points = True
		si.loyalty_points = 5
		si.insert().submit()

		si_lpe = frappe.get_doc(
			"Loyalty Point Entry",
			{"invoice_type": "Sales Invoice", "invoice": si.name, "loyalty_points": ("<", 0)},
		)
		self.assertEqual(si_lpe.loyalty_points, -5)
		self.assertEqual(si_lpe.redeem_against, pos_lpe.name)

	def test_pos_batch_reservation(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_batch_item_with_batch,
		)
		from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos

		create_batch_item_with_batch("_BATCH ITEM Test For Reserve", "TestBatch-RS 02")
		se = make_stock_entry(
			target="_Test Warehouse - _TC",
			item_code="_BATCH ITEM Test For Reserve",
			qty=30,
			basic_rate=100,
		)

		se.reload()

		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		# POS Invoice 1, for the batch without bundle
		pos_inv1 = create_pos_invoice(item="_BATCH ITEM Test For Reserve", rate=300, qty=15, do_not_save=1)
		pos_inv1.append(
			"payments",
			{"mode_of_payment": "Cash", "amount": 4500},
		)
		pos_inv1.items[0].batch_no = batch_no
		pos_inv1.save()
		pos_inv1.submit()
		pos_inv1.reload()

		batches = get_auto_batch_nos(
			frappe._dict({"item_code": "_BATCH ITEM Test For Reserve", "warehouse": "_Test Warehouse - _TC"})
		)

		for batch in batches:
			if batch.batch_no == batch_no and batch.warehouse == "_Test Warehouse - _TC":
				self.assertEqual(batch.qty, 15)

		# POS Invoice 2, for the batch with bundle
		pos_inv2 = create_pos_invoice(
			item="_BATCH ITEM Test For Reserve", rate=300, qty=10, batch_no=batch_no, do_not_save=1
		)
		pos_inv2.append(
			"payments",
			{"mode_of_payment": "Cash", "amount": 3000},
		)
		pos_inv2.save()
		pos_inv2.submit()
		pos_inv2.reload()
		self.assertTrue(pos_inv2.items[0].serial_and_batch_bundle)

		batches = get_auto_batch_nos(
			frappe._dict({"item_code": "_BATCH ITEM Test For Reserve", "warehouse": "_Test Warehouse - _TC"})
		)

		for batch in batches:
			if batch.batch_no == batch_no and batch.warehouse == "_Test Warehouse - _TC":
				self.assertEqual(batch.qty, 5)

	def test_pos_batch_reservation_with_return_qty(self):
		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1})
		batch_nos = []
		for qty in (10, 10):
			se = make_stock_entry(
				target="_Test Warehouse - _TC", item_code=item.name, qty=qty, basic_rate=100
			)
			batch_nos.append(get_batch_from_bundle(se.items[0].serial_and_batch_bundle))
		self.assertNotEqual(batch_nos[0], batch_nos[1])

		pos_inv = create_pos_invoice(
			item=item.name, batch_no=batch_nos[0], use_serial_batch_fields=1, do_not_save=1
		)
		pos_inv.append("items", copy.deepcopy(pos_inv.items[0])).batch_no = batch_nos[1]
		pos_inv.append("payments", {"mode_of_payment": "Cash", "amount": 200})
		pos_inv.insert().submit()

		batch_args = frappe._dict(item_code=item.name, warehouse="_Test Warehouse - _TC")
		self.assertEqual(
			{batch.batch_no: batch.qty for batch in get_auto_batch_nos(batch_args)},
			dict.fromkeys(batch_nos, 9),
		)
		pos_return = make_sales_return(pos_inv.name)
		pos_return.insert().submit()
		self.assertEqual(
			{batch.batch_no: batch.qty for batch in get_auto_batch_nos(batch_args)},
			dict.fromkeys(batch_nos, 10),
		)

		pos_return.cancel()
		self.assertEqual(
			{batch.batch_no: batch.qty for batch in get_auto_batch_nos(batch_args)},
			dict.fromkeys(batch_nos, 9),
		)

	def test_pos_batch_reservation_in_stock_uom(self):
		item = make_item(
			properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1, "stock_uom": "Nos"},
			uoms=[{"uom": "Box", "conversion_factor": 12}],
		)
		se = make_stock_entry(target="_Test Warehouse - _TC", item_code=item.name, qty=24, basic_rate=100)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		# 1 Box and 3 Nos of the same batch reserve 15 Nos
		pos_inv = create_pos_invoice(
			item=item.name, batch_no=batch_no, use_serial_batch_fields=1, rate=100, do_not_save=1
		)
		pos_inv.items[0].update({"uom": "Box", "conversion_factor": 12})
		pos_inv.append("items", copy.deepcopy(pos_inv.items[0])).update(
			{"uom": "Nos", "conversion_factor": 1, "qty": 3}
		)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "amount": 400})
		pos_inv.insert().submit()

		batch_args = frappe._dict(item_code=item.name, warehouse="_Test Warehouse - _TC")
		self.assertEqual(
			{batch.batch_no: batch.qty for batch in get_auto_batch_nos(batch_args)}, {batch_no: 9}
		)

		# returning the Box frees 12 Nos
		pos_return = make_sales_return(pos_inv.name)
		pos_return.items = [row for row in pos_return.items if row.uom == "Box"]
		pos_return.payments[0].amount = -100
		pos_return.insert().submit()
		self.assertEqual(
			{batch.batch_no: batch.qty for batch in get_auto_batch_nos(batch_args)}, {batch_no: 21}
		)

	def test_credit_note_for_batch_sold_out_by_unconsolidated_pos_invoice(self):
		item_code = make_item(
			"_Test Item Sold Out By POS Batch",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BATCH-TSOPB.####"},
		).name
		warehouse = "_Test Warehouse - _TC"
		se = make_stock_entry(
			item_code=item_code, target=warehouse, qty=1, basic_rate=10, posting_date=add_days(nowdate(), -2)
		)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=1,
			basic_rate=30,
			batch_no=batch_no,
			posting_date=add_days(nowdate(), -1),
		)

		pos_inv = create_pos_invoice(item=item_code, rate=57, qty=2, batch_no=batch_no, do_not_submit=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "amount": pos_inv.grand_total})
		pos_inv.submit()

		# the POS Invoice has no stock ledger entry until it is consolidated, but its batch went out at 20
		si = create_sales_invoice(
			item=item_code, qty=-1, rate=57, is_return=1, update_stock=1, batch_no=batch_no
		)
		self.assertEqual(si.items[0].incoming_rate, 20)

	def test_pos_batch_item_qty_validation(self):
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			BatchNegativeStockError,
		)
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_batch_item_with_batch,
		)
		from erpnext.stock.serial_batch_bundle import SerialBatchCreation

		batch_no = create_batch_item_with_batch("_BATCH ITEM", "TestBatch 01")
		item = frappe.get_doc("Item", "_BATCH ITEM")

		make_stock_entry(
			target="_Test Warehouse - _TC",
			item_code="_BATCH ITEM",
			qty=2,
			basic_rate=100,
			batch_no=batch_no,
		)

		pos_inv1 = create_pos_invoice(item=item.name, rate=300, qty=1, do_not_submit=1, batch_no=batch_no)
		pos_inv1.append(
			"payments",
			{"mode_of_payment": "Cash", "amount": 300},
		)
		pos_inv1.save()
		pos_inv1.submit()

		pos_inv2 = create_pos_invoice(item=item.name, rate=300, qty=2, do_not_submit=1)

		sn_doc = SerialBatchCreation(
			{
				"item_code": item.name,
				"warehouse": pos_inv2.items[0].warehouse,
				"voucher_type": "POS Invoice",
				"voucher_no": pos_inv2.name,
				"qty": 2,
				"avg_rate": 300,
				"batches": frappe._dict({batch_no: 2}),
				"type_of_transaction": "Outward",
				"company": pos_inv2.company,
			}
		)

		self.assertRaises(BatchNegativeStockError, sn_doc.make_serial_and_batch_bundle)

	def test_ignore_pricing_rule(self):
		from erpnext.accounts.doctype.pricing_rule.test_pricing_rule import make_pricing_rule

		if not frappe.db.exists(
			"Item Price",
			{"item_code": "_Test Item", "price_list": "_Test Price List", "price_list_rate": "450"},
		):
			item_price = frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": "_Test Item",
					"price_list": "_Test Price List",
					"price_list_rate": "450",
				}
			)
			item_price.insert()

		pr = make_pricing_rule(selling=1, priority=5, discount_percentage=10)
		pr.save()

		pos_inv = create_pos_invoice(qty=1, do_not_submit=1)
		pos_inv.items[0].rate = 300
		pos_inv.save()
		self.assertEqual(pos_inv.items[0].discount_percentage, 10)
		# rate shouldn't change
		self.assertEqual(pos_inv.items[0].rate, 405)

		pos_inv.ignore_pricing_rule = 1
		pos_inv.save()
		self.assertEqual(pos_inv.ignore_pricing_rule, 1)
		# rate should reset since pricing rules are ignored
		self.assertEqual(pos_inv.items[0].rate, 450)

		pos_inv.items[0].rate = 300
		pos_inv.save()
		self.assertEqual(pos_inv.items[0].rate, 300)

	def test_delivered_serial_no_case(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		se = make_serialized_item(self)
		serial_no = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)[0]

		dn = create_delivery_note(item_code="_Test Serialized Item With Series", serial_no=[serial_no])
		delivered_serial_no = get_serial_nos_from_bundle(dn.get("items")[0].serial_and_batch_bundle)[0]

		self.assertEqual(serial_no, delivered_serial_no)

		pos_inv = create_pos_invoice(
			item_code="_Test Serialized Item With Series",
			serial_no=[serial_no],
			qty=1,
			rate=100,
			do_not_submit=True,
			ignore_sabb_validation=True,
		)

		self.assertRaises(frappe.ValidationError, pos_inv.submit)

	def test_bundle_stock_availability_validation(self):
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import ProductBundleStockValidationError
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.item.test_item import create_item
		from erpnext.stock.utils import get_stock_balance

		frappe.set_user("Administrator")

		warehouse = "_Test Warehouse - _TC"
		company = "_Test Company"

		# Create stock sub-items
		sub_item_a = "_Test Bundle SubA"
		if not frappe.db.exists("Item", sub_item_a):
			create_item(
				item_code=sub_item_a,
				is_stock_item=1,
			)

		sub_item_b = "_Test Bundle SubB"
		if not frappe.db.exists("Item", sub_item_b):
			create_item(
				item_code=sub_item_b,
				is_stock_item=1,
			)

		# Set initial stock to SubA=5 and SubB=2, even when this test is rerun on the same site.
		for item_code, target_qty in ((sub_item_a, 5), (sub_item_b, 2)):
			balance = get_stock_balance(item_code, warehouse)
			difference = target_qty - balance
			if difference:
				make_stock_entry(
					item_code=item_code,
					to_warehouse=warehouse if difference > 0 else None,
					from_warehouse=warehouse if difference < 0 else None,
					qty=abs(difference),
					company=company,
				)

		# Create Product Bundle: Test Bundle (SubA x2 + SubB x1)
		bundle_item = "_Test Bundle"
		if not frappe.db.exists("Item", bundle_item):
			create_item(
				item_code=bundle_item,
				is_stock_item=0,
			)

		if not frappe.db.exists("Product Bundle", bundle_item):
			make_product_bundle(parent=bundle_item, items=[sub_item_a, sub_item_b])

		# Test Case 1: Sufficient stock (bundle qty=1: requires SubA=2 (<=5), SubB=1 (<=2)) -> No error
		pos_inv_sufficient = create_pos_invoice(
			item=bundle_item,
			qty=1,
			rate=100,
			warehouse=warehouse,
			pos_profile=self.pos_profile.name,
			do_not_save=1,
		)
		pos_inv_sufficient.append("payments", {"mode_of_payment": "Cash", "amount": 100, "default": 1})
		pos_inv_sufficient.insert()
		pos_inv_sufficient.submit()

		pos_inv_sufficient.cancel()
		pos_inv_sufficient.delete()

		# Test Case 2: Insufficient stock (reduce SubB to 1, bundle qty=2: requires SubB=2 >1) -> Error with details
		make_stock_entry(item_code=sub_item_b, from_warehouse=warehouse, qty=1, company=company)

		pos_inv_insufficient = create_pos_invoice(
			item=bundle_item,
			qty=2,
			rate=100,
			warehouse=warehouse,
			pos_profile=self.pos_profile.name,
			do_not_save=1,
		)
		pos_inv_insufficient.append("payments", {"mode_of_payment": "Cash", "amount": 200, "default": 1})
		pos_inv_insufficient.save()
		self.assertRaises(ProductBundleStockValidationError, pos_inv_insufficient.submit)

		frappe.set_user(self.test_user.name)

	def test_item_query_checks_pos_profile(self):
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import item_query

		def query(pos_profile):
			return item_query("Item", "", "name", 0, 5, {"pos_profile": ["=", pos_profile]})

		self.assertTrue(query(self.pos_profile.name))
		assert_refused(self, query, {"warehouse": ["like", "%"]})
		with as_user(make_fenced_user("pos-items@example.com", ["Sales User"])):
			assert_refused(self, query, self.pos_profile.name)
			assert_refused(self, query, "_Test Missing POS Profile")

	def test_make_merge_log_refuses_empty_and_malformed_names(self):
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import make_merge_log

		with as_user(make_fenced_user("pos-names@example.com", ["Sales User"])):
			for value in ("", None):
				assert_refused(self, make_merge_log, [{"name": value}])
			for value in (0, False, {"name": ["like", "%"]}, ["like", "%"]):
				assert_not_found(self, make_merge_log, [{"name": value}])

	def test_make_merge_log_fences_each_invoice(self):
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import make_merge_log

		invoice = create_pos_invoice(rate=100, do_not_submit=1)
		invoice.append("payments", {"mode_of_payment": "Cash", "amount": 100})
		invoice.save()

		def merge_log_kwargs(name):
			return {"invoices": [{"name": name}]}

		outside = make_fenced_user(
			"pos-fenced@example.com", ["Sales User"], [("Customer", "_Test Customer 1")]
		)
		with as_user(outside):
			assert_refused_for_names(
				self, make_merge_log, merge_log_kwargs, [invoice.name], caller_supplied=True
			)
		inside = make_fenced_user("pos-fenced@example.com", ["Sales User"], [("Customer", "_Test Customer")])
		with as_user(inside):
			merge_log = make_merge_log([{"name": invoice.name}])
		self.assertEqual(merge_log["pos_invoices"][0]["pos_invoice"], invoice.name)

	def test_resending_phone_payment_request_needs_email_permission(self):
		from unittest.mock import patch

		from erpnext.accounts.doctype.payment_request.payment_request import PaymentRequest
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import POSInvoice

		invoice = frappe.new_doc("POS Invoice")
		invoice.contact_mobile = "9999900000"
		invoice.append("payments", {"type": "Phone", "amount": 100})
		sales_user = make_fenced_user("pos-resend-sales@example.com", ["Sales User"])
		accounts_user = make_fenced_user("pos-resend-accounts@example.com", ["Accounts User"])

		with (
			patch.object(
				POSInvoice, "get_existing_payment_request", return_value=frappe.new_doc("Payment Request")
			),
			patch.object(PaymentRequest, "request_phone_payment") as request_phone_payment,
		):
			with as_user(sales_user):
				self.assertRaises(frappe.PermissionError, invoice.create_payment_request)
			request_phone_payment.assert_not_called()

			with as_user(accounts_user):
				invoice.create_payment_request()
			request_phone_payment.assert_called_once()

	def test_serial_and_batch_item_with_only_batch_in_fields(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
			get_batch_from_bundle,
		)

		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PSB-.#####",
				"has_serial_no": 1,
				"serial_no_series": "PSS-.#####",
			}
		).name
		se = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		with self.change_settings("Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}):
			pos = create_pos_invoice(
				item=item_code, qty=2, rate=100, use_serial_batch_fields=1, batch_no=batch_no, do_not_save=1
			)
			pos.items[0].update({"has_serial_no": 1, "has_batch_no": 1})
			pos.append("payments", {"mode_of_payment": "Cash", "amount": 200, "default": 1})
			pos.insert()
			self.assertFalse(pos.items[0].serial_no)

			pos.submit()
			pos.reload()
			entries = frappe.get_all(
				"Serial and Batch Entry",
				{"parent": pos.items[0].serial_and_batch_bundle},
				["serial_no", "batch_no"],
			)
			self.assertEqual(len({d.serial_no for d in entries if d.serial_no}), 2)
			self.assertEqual({d.batch_no for d in entries}, {batch_no})

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_packed_row_counts_batch_qty_of_an_item_row_once(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PPB-.#####",
			}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component], qty=2)
		se = make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=3, basic_rate=100)

		pos = create_pos_invoice(
			item=component,
			rate=100,
			use_serial_batch_fields=1,
			batch_no=get_batch_from_bundle(se.items[0].serial_and_batch_bundle),
			do_not_save=1,
		)
		pos.append(
			"items",
			{
				"item_code": bundle,
				"qty": 1,
				"rate": 100,
				"warehouse": "_Test Warehouse - _TC",
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 200, "default": 1})
		pos.insert()
		pos.submit()

		self.assertEqual(pos.docstatus, 1)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_packed_row_gets_a_bundle_at_submit(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PPS-.#####",
			}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		pos = create_pos_invoice(item=bundle, qty=2, rate=100, do_not_save=1)
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 200, "default": 1})
		pos.insert()
		pos.submit()

		self.assertEqual(
			frappe.db.get_value(
				"Serial and Batch Bundle", pos.packed_items[0].serial_and_batch_bundle, "total_qty"
			),
			-2,
		)

	def test_stock_check_adds_up_rows_of_same_item(self):
		item_code = make_stock_item_with_qty(20)
		pos = create_pos_invoice(item=item_code, qty=15, rate=100, do_not_save=1)
		pos.append("items", copy.deepcopy(pos.items[0]))
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 3000})
		pos.insert()
		self.assertRaisesRegex(frappe.ValidationError, "Needed <strong>30.0</strong>", pos.submit)

		pos.reload()
		pos.items[1].qty = 5
		pos.payments[-1].amount = 2000
		pos.submit()
		self.assertEqual(pos.docstatus, 1)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_pending_pos_invoices_of_reserved_orders_are_counted_once(self):
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import get_stock_availability
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		warehouse = "_Test Warehouse - _TC"
		item_code = make_stock_item_with_qty(4)
		for _i in range(2):
			so = make_sales_order(item_code=item_code, qty=2, rate=100, warehouse=warehouse)
			so.create_stock_reservation_entries()

			pos = create_pos_invoice(item=item_code, qty=2, rate=100, do_not_save=1)
			pos.items[0].update({"sales_order": so.name, "so_detail": so.items[0].name})
			pos.append("payments", {"mode_of_payment": "Cash", "amount": 200, "default": 1})
			pos.insert()
			pos.submit()

		# both orders' pending invoices hold all 4 units, counted once
		self.assertEqual(get_stock_availability(item_code, warehouse)[0], 0)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_unlinked_row_cannot_use_stock_reserved_for_the_order(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		warehouse = "_Test Warehouse - _TC"
		item_code = make_stock_item_with_qty(2)
		so = make_sales_order(item_code=item_code, qty=2, rate=100, warehouse=warehouse)
		so.create_stock_reservation_entries()

		pos = create_pos_invoice(item=item_code, qty=1, rate=100, do_not_save=1)
		pos.append("items", {**pos.items[0].as_dict(), "name": None, "idx": None})
		pos.items[0].update({"sales_order": so.name, "so_detail": so.items[0].name})
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 200, "default": 1})
		pos.insert()
		self.assertRaisesRegex(frappe.ValidationError, "Available", pos.submit)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_fractional_qty_left_on_a_reservation_can_be_delivered(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		warehouse = "_Test Warehouse - _TC"
		item_code = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		make_stock_entry(item_code=item_code, target=warehouse, qty=0.3, basic_rate=100)
		so = make_sales_order(item_code=item_code, qty=0.3, rate=100, warehouse=warehouse)
		so.create_stock_reservation_entries()

		for qty in (0.1, 0.2):
			pos = create_pos_invoice(item=item_code, qty=qty, rate=100, do_not_save=1)
			pos.items[0].update({"sales_order": so.name, "so_detail": so.items[0].name})
			pos.append("payments", {"mode_of_payment": "Cash", "amount": qty * 100, "default": 1})
			pos.insert()
			pos.submit()

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"enable_stock_reservation": 1,
			"auto_reserve_serial_and_batch": 1,
			"auto_create_serial_and_batch_bundle_for_outward": 1,
		},
	)
	def test_reserved_serial_no_held_by_another_pos_invoice_is_not_picked(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.serial_batch_bundle.availability.serial_nos import get_available_serial_nos

		warehouse = "_Test Warehouse - _TC"
		item_code = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PSR-SP-.#####"}
		).name
		make_stock_entry(item_code=item_code, target=warehouse, qty=2, basic_rate=100)
		so = make_sales_order(item_code=item_code, qty=2, rate=100, warehouse=warehouse)
		so.create_stock_reservation_entries()
		reserved = frappe.get_all(
			"Serial No", {"item_code": item_code}, ["name", "serial_no"], order_by="creation, name"
		)

		first = create_pos_invoice(
			item=item_code,
			qty=1,
			rate=100,
			use_serial_batch_fields=1,
			serial_no=reserved[0].serial_no,
			do_not_save=1,
		)
		first.items[0].update({"sales_order": so.name, "so_detail": so.items[0].name})
		first.append("payments", {"mode_of_payment": "Cash", "amount": 100, "default": 1})
		first.insert()
		first.submit()

		serial_nos = get_available_serial_nos(
			frappe._dict(
				item_code=item_code,
				warehouse=warehouse,
				qty=1,
				sabb_voucher_type="POS Invoice",
				sales_order_item=so.items[0].name,
				pick_reserved_items=True,
			)
		)

		self.assertEqual([d.serial_no for d in serial_nos], [reserved[1].name])

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0})
	def test_pending_return_of_an_order_row_leaves_returned_stock_sellable(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		warehouse = "_Test Warehouse - _TC"
		item_code = make_stock_item_with_qty(2)
		so = make_sales_order(item_code=item_code, qty=2, rate=100, warehouse=warehouse)

		sale = create_pos_invoice(item=item_code, qty=2, rate=100, do_not_save=1)
		sale.items[0].update({"sales_order": so.name, "so_detail": so.items[0].name})
		sale.append("payments", {"mode_of_payment": "Cash", "amount": 200, "default": 1})
		sale.insert()
		sale.submit()

		merge_log = frappe.new_doc("POS Invoice Merge Log")
		merge_log.update(
			{
				"company": sale.company,
				"customer": sale.customer,
				"posting_date": sale.posting_date,
				"posting_time": sale.posting_time,
			}
		)
		merge_log.append("pos_invoices", {"pos_invoice": sale.name})
		merge_log.insert().submit()

		pos_return = make_sales_return(sale.name)
		pos_return.payments[0].amount = -200
		pos_return.insert()
		pos_return.submit()
		self.assertEqual(pos_return.items[0].so_detail, so.items[0].name)

		resale = create_pos_invoice(item=item_code, qty=2, rate=100, do_not_save=1)
		resale.append("payments", {"mode_of_payment": "Cash", "amount": 200, "default": 1})
		resale.insert()
		resale.submit()

	def test_stock_check_excludes_reserved_stock(self):
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import get_stock_availability

		warehouse = "_Test Warehouse - _TC"
		item_code = make_stock_item_with_qty(20)
		frappe.db.set_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "reserved_stock", 15)
		self.assertEqual(get_stock_availability(item_code, warehouse)[0], 5)

		pos = create_pos_invoice(item=item_code, qty=10, rate=100, do_not_save=1)
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 1000})
		pos.insert()
		self.assertRaisesRegex(frappe.ValidationError, "Available <strong>5.0</strong>", pos.submit)

	def test_reserved_stock_is_checked_for_item_allowing_negative_stock(self):
		warehouse = "_Test Warehouse - _TC"
		item_code = make_stock_item_with_qty(20)
		frappe.db.set_value("Item", item_code, "allow_negative_stock", 1)
		frappe.db.set_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "reserved_stock", 15)

		pos = create_pos_invoice(item=item_code, qty=10, rate=100, do_not_save=1)
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 1000})
		pos.insert()
		self.assertRaisesRegex(frappe.ValidationError, "Available <strong>5.0</strong>", pos.submit)

	def test_pos_screen_checks_reserved_stock_for_item_allowing_negative_stock(self):
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import get_stock_availability

		warehouse = "_Test Warehouse - _TC"
		item_code = make_stock_item_with_qty(20)
		frappe.db.set_value("Item", item_code, "allow_negative_stock", 1)
		self.assertEqual(get_stock_availability(item_code, warehouse), (20, True, True))

		frappe.db.set_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "reserved_stock", 15)
		self.assertEqual(get_stock_availability(item_code, warehouse), (5, True, False))

	def test_paid_and_change_amount_are_recomputed_on_submit(self):
		pos = create_pos_invoice(rate=1000, do_not_save=1)
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 100})
		pos.insert()
		pos.paid_amount = pos.base_paid_amount = 1000
		self.assertRaises(PartialPaymentValidationError, pos.submit)

		pos = create_pos_invoice(rate=900, do_not_save=1)
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 1000})
		pos.insert()
		pos.change_amount = pos.base_change_amount = 600
		pos.submit()
		self.assertEqual((pos.paid_amount, pos.change_amount, pos.base_change_amount), (1000, 100, 100))

	def test_loyalty_amount_is_recomputed_and_negative_points_refused(self):
		customer = "Test Loyalty Customer"
		frappe.db.set_value("Customer", customer, "loyalty_program", "Test Single Loyalty")
		conversion_factor = frappe.db.get_value("Loyalty Program", "Test Single Loyalty", "conversion_factor")
		earning = create_pos_invoice(customer=customer, rate=10000, do_not_save=1)
		earning.append("payments", {"mode_of_payment": "Cash", "amount": 10000})
		earning.insert().submit()

		pos = create_pos_invoice(customer=customer, rate=1000, do_not_save=1)
		pos.redeem_loyalty_points = 1
		pos.loyalty_points = 1
		pos.loyalty_amount = 900
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 100})
		pos.insert()
		self.assertEqual(pos.loyalty_amount, conversion_factor)
		self.assertRaises(PartialPaymentValidationError, pos.submit)

		pos.reload()
		pos.loyalty_points = -5
		self.assertRaisesRegex(frappe.ValidationError, "must be greater than 0", pos.save)

	def test_consolidation_does_not_count_coupon_again(self):
		rule = frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": "_Test POS Coupon Rule",
				"apply_on": "Item Code",
				"items": [{"item_code": "_Test Item"}],
				"selling": 1,
				"company": "_Test Company",
				"coupon_code_based": 1,
				"rate_or_discount": "Discount Percentage",
				"discount_percentage": 10,
				"currency": "INR",
			}
		).insert()
		coupon = frappe.get_doc(
			{
				"doctype": "Coupon Code",
				"coupon_name": "POSONCE",
				"coupon_code": "POSONCE",
				"coupon_type": "Promotional",
				"pricing_rule": rule.name,
				"maximum_use": 1,
			}
		).insert()

		pos = create_pos_invoice(rate=1000, do_not_save=1)
		pos.coupon_code = coupon.name
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 1000})
		pos.insert().submit()
		self.assertEqual(frappe.db.get_value("Coupon Code", coupon.name, "used"), 1)

		make_merge_log_for(pos)
		self.assertEqual(frappe.db.get_value("Coupon Code", coupon.name, "used"), 1)

	def test_write_off_counts_as_paid(self):
		pos = create_pos_invoice(rate=1000, do_not_save=1)
		pos.write_off_amount = 10
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 990})
		pos.insert()
		pos.submit()
		self.assertEqual((pos.outstanding_amount, pos.status), (0, "Paid"))

		set_allow_partial_payment(self.pos_profile, 1)
		pos = create_pos_invoice(rate=1000, do_not_save=1)
		pos.write_off_amount = 10
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 900})
		pos.insert().submit()
		self.assertEqual(pos.outstanding_amount, 90)

		pos.update_payments(payments=[{"mode_of_payment": "Cash", "amount": 90}])
		self.assertEqual((pos.outstanding_amount, pos.change_amount, pos.status), (0, 0, "Paid"))

	def test_write_off_comparisons_are_rounded(self):
		set_allow_partial_payment(self.pos_profile, 1)
		pos = create_pos_invoice(rate=100, do_not_save=1)
		pos.write_off_amount = 8.04
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 91.96})
		pos.insert().submit()
		self.assertEqual((pos.outstanding_amount, pos.status), (0, "Paid"))
		self.assertRaisesRegex(
			frappe.ValidationError,
			"already been paid",
			pos.update_payments,
			payments=[{"mode_of_payment": "Cash", "amount": 1}],
		)

		set_allow_partial_payment(self.pos_profile, 0)
		with self.change_settings("Global Defaults", {"disable_rounded_total": 1}):
			pos = create_pos_invoice(rate=10.80, do_not_save=1)
			pos.write_off_amount = 0.10
			pos.append("payments", {"mode_of_payment": "Cash", "amount": 10.70})
			pos.insert().submit()
			self.assertEqual((pos.outstanding_amount, pos.status), (0, "Paid"))

	def test_payment_and_write_off_above_total_gives_change(self):
		pos = create_pos_invoice(rate=1000, do_not_save=1)
		pos.write_off_amount = 10
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 995})
		pos.insert().submit()
		self.assertEqual((pos.change_amount, pos.base_change_amount, pos.outstanding_amount), (5, 5, 0))

	def test_return_updates_status_of_original(self):
		pos = create_pos_invoice(qty=2, rate=100, do_not_save=1)
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 200})
		pos.insert().submit()

		pos_return = make_sales_return(pos.name)
		pos_return.insert().submit()
		self.assertEqual(frappe.db.get_value("POS Invoice", pos.name, "status"), "Credit Note Issued")

		pos_return.cancel()
		self.assertEqual(frappe.db.get_value("POS Invoice", pos.name, "status"), "Paid")

	def test_cancel_return_made_in_sales_invoice_mode(self):
		pos = create_pos_invoice(qty=2, rate=100, do_not_save=1)
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 200})
		pos.insert().submit()
		make_merge_log_for(pos)

		frappe.db.set_single_value("POS Settings", "invoice_type", "Sales Invoice")
		pos_return = make_sales_return(pos.name)
		pos_return.items[0].qty = -1
		for payment in pos_return.payments:
			payment.amount = -100 if payment.idx == 1 else 0
		pos_return.paid_amount = pos_return.base_paid_amount = -100
		pos_return.insert().submit()
		pos_return.reload()

		self.assertRaisesRegex(frappe.ValidationError, pos_return.consolidated_invoice, pos_return.cancel)

	def test_update_payments_refuses_negative_amount_and_other_modes(self):
		set_allow_partial_payment(self.pos_profile, 1)
		pos = create_pos_invoice(rate=1000, do_not_save=1)
		pos.append("payments", {"mode_of_payment": "Cash", "amount": 400})
		pos.insert().submit()

		for payment, message in (
			({"mode_of_payment": "Cash", "amount": -300}, "must be greater than 0"),
			({"mode_of_payment": "Bank Draft", "amount": 200}, "is not allowed in POS Profile"),
		):
			with self.subTest(payment=payment):
				self.assertRaisesRegex(
					frappe.ValidationError, message, pos.update_payments, payments=[payment]
				)
				self.assertEqual(frappe.db.get_value("POS Invoice", pos.name, "paid_amount"), 400)

	def test_split_payment_matching_total_is_full_payment(self):
		with self.change_settings("Global Defaults", {"disable_rounded_total": 1}):
			pos = create_pos_invoice(rate=10.80, do_not_save=1)
			pos.set("payments", [])
			pos.append("payments", {"mode_of_payment": "Cash", "amount": 10.70, "default": 1})
			pos.append("payments", {"mode_of_payment": "Bank Draft", "amount": 0.10})
			pos.insert()
			pos.submit()
			self.assertEqual((pos.paid_amount, pos.outstanding_amount), (10.80, 0))


def make_stock_item_with_qty(qty):
	item_code = make_item(properties={"is_stock_item": 1}).name
	make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=qty, basic_rate=100)
	return item_code


def make_merge_log_for(pos_invoice):
	merge_log = frappe.get_doc(
		{
			"doctype": "POS Invoice Merge Log",
			"company": pos_invoice.company,
			"customer": pos_invoice.customer,
			"posting_date": nowdate(),
			"posting_time": nowtime(),
			"pos_invoices": [{"pos_invoice": pos_invoice.name, "customer": pos_invoice.customer}],
		}
	).insert()
	merge_log.submit()
	return merge_log


def create_pos_invoice(**args):
	args = frappe._dict(args)
	pos_profile_name = args.pos_profile
	if not pos_profile_name:
		pos_profile_name = frappe.db.exists("POS Profile", "_Test POS Profile")
		if not pos_profile_name:
			pos_profile = make_pos_profile()
			pos_profile.save()
			pos_profile_name = pos_profile.name

	pos_inv = frappe.new_doc("POS Invoice")
	pos_inv.update(args)
	pos_inv.update_stock = 1
	pos_inv.is_pos = 1
	pos_inv.pos_profile = pos_profile_name

	if args.posting_date:
		pos_inv.set_posting_time = 1
	pos_inv.posting_date = args.posting_date or frappe.utils.nowdate()

	pos_inv.company = args.company or "_Test Company"
	pos_inv.customer = args.customer or "_Test Customer"
	pos_inv.debit_to = args.debit_to or "Debtors - _TC"
	pos_inv.is_return = args.is_return
	pos_inv.return_against = args.return_against
	pos_inv.currency = args.currency or "INR"
	pos_inv.conversion_rate = args.conversion_rate or 1
	pos_inv.account_for_change_amount = args.account_for_change_amount or "Cash - _TC"

	pos_inv.set_missing_values()

	bundle_id = None
	if not args.use_serial_batch_fields and (args.get("batch_no") or args.get("serial_no")):
		type_of_transaction = args.type_of_transaction or "Outward"

		if pos_inv.is_return:
			type_of_transaction = "Inward"

		qty = args.get("qty") or 1
		qty *= -1 if type_of_transaction == "Outward" else 1
		batches = {}
		if args.get("batch_no"):
			batches = frappe._dict({args.batch_no: qty})

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": args.item or args.item_code or "_Test Item",
					"warehouse": args.warehouse or "_Test Warehouse - _TC",
					"qty": qty,
					"batches": batches,
					"voucher_type": "Delivery Note",
					"serial_nos": args.serial_no,
					"posting_date": pos_inv.posting_date,
					"posting_time": pos_inv.posting_time,
					"type_of_transaction": type_of_transaction,
					"do_not_submit": True,
					"ignore_sabb_validation": args.ignore_sabb_validation,
				}
			)
		).name

		if not bundle_id:
			msg = f"Serial No {args.serial_no} not available for Item {args.item}"
			frappe.throw(_(msg))

	pos_invoice_item = {
		"warehouse": args.warehouse or "_Test Warehouse - _TC",
		"qty": args.qty or 1,
		"rate": args.rate if args.get("rate") is not None else 100,
		"income_account": args.income_account or "Sales - _TC",
		"expense_account": args.expense_account or "Cost of Goods Sold - _TC",
		"cost_center": args.cost_center or "_Test Cost Center - _TC",
		"serial_and_batch_bundle": bundle_id,
		"use_serial_batch_fields": args.use_serial_batch_fields,
		"serial_no": args.serial_no if args.use_serial_batch_fields else None,
		"batch_no": args.batch_no if args.use_serial_batch_fields else None,
	}
	# append in pos invoice items without item_code by checking flag without_item_code
	if args.without_item_code:
		pos_inv.append(
			"items",
			{
				**pos_invoice_item,
				"item_name": args.item_name or "_Test Item",
				"description": args.item_name or "_Test Item",
			},
		)

	else:
		pos_inv.append(
			"items",
			{
				**pos_invoice_item,
				"item_code": args.item or args.item_code or "_Test Item",
			},
		)

	if not args.do_not_save:
		pos_inv.insert()
		if not args.do_not_submit:
			pos_inv.submit()
			if args.use_serial_batch_fields:
				pos_inv.reload()
		else:
			pos_inv.payment_schedule = []
	else:
		pos_inv.payment_schedule = []

	return pos_inv


def set_allow_partial_payment(pos_profile, value):
	pos_profile.reload()
	pos_profile.allow_partial_payment = value
	pos_profile.save()
