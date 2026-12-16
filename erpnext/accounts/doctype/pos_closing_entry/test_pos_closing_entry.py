# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import add_days, get_time, getdate, nowdate

from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import (
	get_invoices,
	make_closing_entry_from_opening,
)
from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
from erpnext.accounts.doctype.pos_invoice_merge_log.pos_invoice_merge_log import consolidate_pos_invoices
from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
from erpnext.accounts.doctype.pos_profile.test_pos_profile import make_pos_profile
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.selling.page.point_of_sale.point_of_sale import get_items
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
)
from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite


class TestPOSClosingEntry(ERPNextTestSuite):
	def setUp(self):
		self.test_user, self.pos_profile = init_user_and_profile()
		make_stock_entry(target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")

	def test_pos_closing_entry(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		pos_inv1 = create_pos_invoice(rate=3500, do_not_submit=1)
		pos_inv1.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3500})
		pos_inv1.save()
		pos_inv1.submit()

		pos_inv2 = create_pos_invoice(rate=3200, do_not_submit=1)
		pos_inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3200})
		pos_inv2.save()
		pos_inv2.submit()

		pcv_doc = make_closing_entry_from_opening(opening_entry)
		pcv_doc.flags.in_test = True
		payment = pcv_doc.payment_reconciliation[0]

		self.assertEqual(payment.mode_of_payment, "Cash")

		for d in pcv_doc.payment_reconciliation:
			if d.mode_of_payment == "Cash":
				d.closing_amount = 6700

		pcv_doc.flags.in_test = True
		pcv_doc.submit()

		self.assertEqual(pcv_doc.total_quantity, 2)
		self.assertEqual(pcv_doc.net_total, 6700)

	def test_closing_with_disabled_sales_person(self):
		opening = create_opening_entry(self.pos_profile, self.test_user.name)
		frappe.set_user("Administrator")
		person = frappe.get_doc(
			doctype="Sales Person",
			sales_person_name=f"_Test Closing {frappe.generate_hash(length=10)}",
			commission_rate=10,
			enabled=1,
		).insert()
		invoice = create_pos_invoice(rate=100, do_not_submit=1)
		invoice.append("payments", {"mode_of_payment": "Cash", "amount": 100})
		invoice.append("sales_team", {"sales_person": person.name, "allocated_percentage": 100})
		invoice.save()
		invoice.submit()
		person.enabled = 0
		person.save()

		closing = make_closing_entry_from_opening(opening)
		closing.flags.in_test = True
		closing.submit()
		invoice.reload()
		self.assertTrue(invoice.consolidated_invoice)
		self.assertEqual(invoice.sales_team[0].incentives, 10)
		closing.cancel()
		invoice.reload()
		self.assertFalse(invoice.consolidated_invoice)
		self.assertEqual(invoice.sales_team[0].incentives, 10)

	def test_backdated_pos_session(self):
		posting_date = add_days(nowdate(), -5)
		make_stock_entry(
			target="_Test Warehouse - _TC",
			qty=2,
			basic_rate=100,
			posting_date=posting_date,
			posting_time="07:00:00",
		)

		for invoice_type in ("POS Invoice", "Sales Invoice"):
			with self.subTest(invoice_type=invoice_type):
				frappe.db.set_single_value("POS Settings", "invoice_type", invoice_type)
				opening = frappe.get_doc(
					doctype="POS Opening Entry",
					company=self.pos_profile.company,
					pos_profile=self.pos_profile.name,
					user=frappe.session.user,
					posting_date=posting_date,
					period_start_date=f"{posting_date} 08:00:00",
					balance_details=[{"mode_of_payment": "Cash", "opening_amount": 0}],
				).insert()
				opening.submit()

				make_invoice = create_pos_invoice if invoice_type == "POS Invoice" else create_sales_invoice
				invoice = make_invoice(
					pos_profile=self.pos_profile.name,
					is_created_using_pos=1,
					update_stock=1,
					rate=100,
					do_not_save=1,
				)
				invoice.set("payments", [{"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100}])
				with self.assertRaisesRegex(frappe.ValidationError, "is outdated"):
					invoice.insert()

				invoice.set_posting_time = 1
				invoice.posting_date = posting_date
				invoice.posting_time = "09:00:00"
				invoice.insert()
				invoice.submit()

				invalid_invoice = frappe.copy_doc(invoice)
				invalid_invoice.set_posting_time = 1
				invalid_invoice.posting_date = nowdate()
				with self.assertRaisesRegex(frappe.ValidationError, "Posting date and time"):
					invalid_invoice.insert()
				invalid_invoice.posting_date = posting_date
				invalid_invoice.posting_time = "07:59:59"
				with self.assertRaisesRegex(frappe.ValidationError, "Posting date and time"):
					invalid_invoice.insert()

				closing = make_closing_entry_from_opening(opening)
				closing.posting_date = add_days(posting_date, 1)
				closing.posting_time = "00:00:00"
				closing.period_end_date = f"{closing.posting_date} 00:00:00"
				invoices = get_invoices(
					closing.period_start_date, closing.period_end_date, closing.pos_profile, closing.user
				)["invoices"]
				self.assertEqual([row.name for row in invoices], [invoice.name])
				self.assertEqual(
					[row.pos_invoice for row in closing.pos_invoices]
					+ [row.sales_invoice for row in closing.sales_invoices],
					[invoice.name],
				)
				closing.flags.in_test = True
				closing.insert()
				closing.reload()
				closing.submit()
				self.assertEqual(getdate(closing.posting_date), getdate(add_days(posting_date, 1)))
				self.assertEqual(get_time(closing.posting_time), get_time("00:00:00"))
				self.assertEqual(opening.reload().status, "Closed")

				invoice.reload()
				sales_invoice = (
					frappe.get_doc("Sales Invoice", invoice.consolidated_invoice)
					if invoice_type == "POS Invoice"
					else invoice
				)
				self.assertEqual(sales_invoice.docstatus, 1)
				self.assertEqual(getdate(sales_invoice.posting_date), getdate(posting_date))
				self.assertEqual(get_time(sales_invoice.posting_time), get_time("09:00:00"))
				for doctype in ("GL Entry", "Stock Ledger Entry"):
					self.assertEqual(
						set(
							frappe.get_all(
								doctype,
								filters={"voucher_type": "Sales Invoice", "voucher_no": sales_invoice.name},
								pluck="posting_date",
							)
						),
						{getdate(posting_date)},
					)

				closing.reload().cancel()
				self.assertEqual(opening.reload().status, "Open")
				invoice.reload().cancel()
				opening.cancel()

	def test_amounts_use_pos_profile_currency(self):
		from frappe.model.meta import get_field_currency

		company_currency = frappe.get_cached_value("Company", self.pos_profile.company, "default_currency")
		self.assertNotEqual(company_currency, "CDF")
		self.pos_profile.db_set("currency", "CDF")
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name, get_obj=True)
		self.assertEqual(opening_entry.currency, "CDF")

		closing_entry = make_closing_entry_from_opening(opening_entry)
		self.assertEqual(closing_entry.currency, "CDF")
		closing_entry.append(
			"payment_reconciliation", {"mode_of_payment": "Cash", "opening_amount": 0, "closing_amount": 0}
		)
		closing_entry.insert()

		meta = frappe.get_meta("POS Closing Entry")
		self.assertEqual(get_field_currency(meta.get_field("grand_total"), closing_entry), "CDF")
		row = closing_entry.payment_reconciliation[0]
		row_meta = frappe.get_meta("POS Closing Entry Detail")
		self.assertEqual(get_field_currency(row_meta.get_field("closing_amount"), row), "CDF")

	def test_closing_keeps_opening_currency_after_profile_change(self):
		self.pos_profile.db_set("currency", "CDF")
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name, get_obj=True)
		self.pos_profile.db_set("currency", "USD")

		closing_entry = make_closing_entry_from_opening(opening_entry)
		self.assertEqual(closing_entry.currency, "CDF")
		closing_entry.append(
			"payment_reconciliation", {"mode_of_payment": "Cash", "opening_amount": 0, "closing_amount": 0}
		)
		closing_entry.insert()
		closing_entry.save()
		self.assertEqual(closing_entry.reload().currency, "CDF")

	def test_invoice_rows_keep_invoice_currency(self):
		from frappe.model.meta import get_field_currency

		self.pos_profile.db_set("currency", "CDF")
		frappe.db.set_value("Customer", "_Test Customer", "default_currency", "INR")
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name, get_obj=True)
		pos_inv = create_pos_invoice(rate=100, do_not_submit=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
		pos_inv.submit()
		self.assertEqual(pos_inv.currency, "INR")

		closing_entry = make_closing_entry_from_opening(opening_entry)
		row = closing_entry.pos_invoices[0]
		self.assertEqual(row.currency, pos_inv.currency)

		closing_entry.payment_reconciliation[0].closing_amount = 100
		closing_entry.insert()

		row = closing_entry.pos_invoices[0]
		grand_total = frappe.get_meta(row.doctype).get_field("grand_total")
		self.assertEqual(closing_entry.currency, "CDF")
		self.assertEqual(get_field_currency(grand_total, row), pos_inv.currency)

	def test_currency_patch_uses_open_session_invoices(self):
		from erpnext.patches.v16_0.set_currency_in_pos_opening_and_closing_entries import execute

		company_currency = frappe.get_cached_value("Company", self.pos_profile.company, "default_currency")
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name, get_obj=True)
		pos_inv = create_pos_invoice(rate=100, do_not_submit=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
		pos_inv.submit()

		# entry made before the currency field existed, profile currency changed while the session is open
		opening_entry.db_set("currency", None)
		self.pos_profile.db_set("currency", "CDF")
		execute()

		self.assertEqual(opening_entry.reload().currency, company_currency)

	def test_currency_patch_ignores_customer_currency_invoices(self):
		from erpnext.patches.v16_0.set_currency_in_pos_opening_and_closing_entries import execute

		company_currency = frappe.get_cached_value("Company", self.pos_profile.company, "default_currency")
		frappe.db.set_value("Customer", "_Test Customer", "default_currency", "CDF")
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name, get_obj=True)
		pos_inv = create_pos_invoice(rate=100, do_not_submit=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
		pos_inv.submit()
		self.assertEqual(pos_inv.currency, "CDF")

		opening_entry.db_set("currency", None)
		execute()

		self.assertEqual(opening_entry.reload().currency, company_currency)

	def test_currency_patch_sets_invoice_reference_currency(self):
		from erpnext.patches.v16_0.set_currency_in_pos_opening_and_closing_entries import execute

		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		pos_inv = create_pos_invoice(rate=100, do_not_submit=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
		pos_inv.submit()
		closing_entry = make_closing_entry_from_opening(opening_entry)
		closing_entry.payment_reconciliation[0].closing_amount = 100
		closing_entry.flags.in_test = True
		closing_entry.submit()

		reference = frappe.db.get_value(
			"POS Invoice Reference", {"pos_invoice": pos_inv.name, "parenttype": "POS Invoice Merge Log"}
		)
		frappe.db.set_value("POS Invoice Reference", reference, "currency", None)
		execute()

		self.assertEqual(
			frappe.db.get_value("POS Invoice Reference", reference, "currency"), pos_inv.currency
		)

	def test_pos_closing_without_item_code(self):
		"""
		Test if POS Closing Entry is created without item code
		"""
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		pos_inv = create_pos_invoice(rate=3500, do_not_submit=1, item_name="Test Item", without_item_code=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3500})
		pos_inv.save()
		pos_inv.submit()

		pcv_doc = make_closing_entry_from_opening(opening_entry)
		pcv_doc.flags.in_test = True
		pcv_doc.submit()

		self.assertTrue(pcv_doc.name)

	def test_pos_qty_for_item(self):
		"""
		Test if quantity is calculated correctly for an item in POS Closing Entry
		"""
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import make_sales_return

		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		test_item_qty = get_test_item_qty(self.pos_profile)

		pos_inv1 = create_pos_invoice(rate=3500, do_not_submit=1)
		pos_inv1.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3500})
		pos_inv1.save()
		pos_inv1.submit()

		pos_inv2 = create_pos_invoice(rate=3200, do_not_submit=1)
		pos_inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3200})
		pos_inv2.save()
		pos_inv2.submit()

		# make return entry of pos_inv2
		pos_return = make_sales_return(pos_inv2.name)
		pos_return.paid_amount = pos_return.grand_total
		pos_return.save()
		pos_return.submit()

		pcv_doc = make_closing_entry_from_opening(opening_entry)
		pcv_doc.flags.in_test = True
		pcv_doc.submit()

		test_item_qty_after_sales = get_test_item_qty(self.pos_profile)
		self.assertEqual(test_item_qty_after_sales, test_item_qty - 1)

	def test_cancelling_of_pos_closing_entry(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		pos_inv1 = create_pos_invoice(rate=3500, do_not_submit=1)
		pos_inv1.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3500})
		pos_inv1.save()
		pos_inv1.submit()

		pos_inv2 = create_pos_invoice(rate=3200, do_not_submit=1)
		pos_inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3200})
		pos_inv2.save()
		pos_inv2.submit()

		pcv_doc = make_closing_entry_from_opening(opening_entry)
		payment = pcv_doc.payment_reconciliation[0]

		self.assertEqual(payment.mode_of_payment, "Cash")

		for d in pcv_doc.payment_reconciliation:
			if d.mode_of_payment == "Cash":
				d.closing_amount = 6700

		pcv_doc.flags.in_test = True
		pcv_doc.submit()

		pos_inv1.load_from_db()
		self.assertRaises(frappe.ValidationError, pos_inv1.cancel)

		si_doc = frappe.get_doc("Sales Invoice", pos_inv1.consolidated_invoice)
		self.assertRaises(frappe.ValidationError, si_doc.cancel)

		pcv_doc.load_from_db()
		pcv_doc.cancel()

		cancelled_invoice = frappe.db.get_value(
			"POS Invoice Merge Log", {"pos_closing_entry": pcv_doc.name}, "consolidated_invoice"
		)
		docstatus = frappe.db.get_value("Sales Invoice", cancelled_invoice, "docstatus")
		self.assertEqual(docstatus, 2)

		pos_inv1.load_from_db()
		self.assertEqual(pos_inv1.status, "Paid")

	def test_pos_closing_for_required_accounting_dimension_in_pos_profile(self):
		"""
		test case to check whether we can create POS Closing Entry without mandatory accounting dimension
		"""

		location = frappe.get_doc("Accounting Dimension", "Location")
		location.dimension_defaults[0].mandatory_for_bs = True
		location.save()

		pos_profile = make_pos_profile(do_not_insert=1, do_not_set_accounting_dimension=1)

		self.assertRaises(frappe.ValidationError, pos_profile.insert)

		pos_profile.location = "Block 1"
		pos_profile.insert()
		self.assertTrue(frappe.db.exists("POS Profile", pos_profile.name))

		opening_entry = create_opening_entry(pos_profile, self.test_user.name)
		pos_inv1 = create_pos_invoice(rate=350, do_not_submit=1, pos_profile=pos_profile.name)
		pos_inv1.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3500})
		pos_inv1.save()
		pos_inv1.submit()

		# if in between a mandatory accounting dimension is added to the POS Profile then
		accounting_dimension_department = frappe.get_doc("Accounting Dimension", {"name": "Department"})
		accounting_dimension_department.dimension_defaults[0].mandatory_for_bs = 1
		accounting_dimension_department.save()

		pcv_doc = make_closing_entry_from_opening(opening_entry)
		# will assert coz the new mandatory accounting dimension bank is not set in POS Profile
		pcv_doc.flags.in_test = True
		self.assertRaises(frappe.ValidationError, pcv_doc.submit)

	def test_merging_into_sales_invoice_for_batched_item(self):
		frappe.flags.print_message = False
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		item_doc = make_item(
			"_Test Item With Batch FOR POS Merge Test",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "BATCH-PM-POS-MERGE-.####",
				"create_new_batch": 1,
			},
		)

		item_code = item_doc.name
		se = make_stock_entry(
			target="_Test Warehouse - _TC",
			item_code=item_code,
			qty=10,
			basic_rate=100,
			use_serial_batch_fields=0,
		)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		pos_inv = create_pos_invoice(
			item_code=item_code,
			qty=5,
			rate=300,
			use_serial_batch_fields=1,
			batch_no=batch_no,
			do_not_submit=True,
		)
		pos_inv.payments[0].amount = pos_inv.grand_total
		pos_inv.save()
		pos_inv.submit()
		pos_inv2 = create_pos_invoice(
			item_code=item_code,
			qty=5,
			rate=300,
			use_serial_batch_fields=1,
			batch_no=batch_no,
			do_not_submit=True,
		)
		pos_inv2.payments[0].amount = pos_inv2.grand_total
		pos_inv2.save()
		pos_inv2.submit()

		batch_qty_with_pos = get_batch_qty(batch_no, "_Test Warehouse - _TC", item_code)
		self.assertEqual(batch_qty_with_pos, 0.0)

		pcv_doc = make_closing_entry_from_opening(opening_entry)
		pcv_doc.flags.in_test = True
		pcv_doc.submit()

		piv_merge = frappe.db.get_value("POS Invoice Merge Log", {"pos_closing_entry": pcv_doc.name}, "name")

		self.assertTrue(piv_merge)
		piv_merge_doc = frappe.get_doc("POS Invoice Merge Log", piv_merge)
		self.assertTrue(piv_merge_doc.pos_invoices[0].pos_invoice)
		self.assertTrue(piv_merge_doc.pos_invoices[1].pos_invoice)

		pos_inv.load_from_db()
		self.assertTrue(pos_inv.consolidated_invoice)
		pos_inv2.load_from_db()
		self.assertTrue(pos_inv2.consolidated_invoice)

		batch_qty = frappe.db.get_value("Batch", batch_no, "batch_qty")
		self.assertEqual(batch_qty, 0.0)

		batch_qty_with_pos = get_batch_qty(batch_no, "_Test Warehouse - _TC", item_code)
		self.assertEqual(batch_qty_with_pos, 0.0)

		frappe.flags.print_message = True

		pcv_doc.reload()
		pcv_doc.flags.in_test = True
		pcv_doc.cancel()

		batch_qty_with_pos = get_batch_qty(batch_no, "_Test Warehouse - _TC", item_code)
		self.assertEqual(batch_qty_with_pos, 0.0)

		pos_inv.reload()
		pos_inv2.reload()

		pos_inv.cancel()
		pos_inv2.cancel()

		batch_qty_with_pos = get_batch_qty(batch_no, "_Test Warehouse - _TC", item_code)
		self.assertEqual(batch_qty_with_pos, 10.0)

	def test_closing_consolidates_sale_of_batch_disabled_after_sale(self):
		item_code = make_item(
			"_Test POS Closing Batch Item",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "BATCH-POS-CLOSING-.####",
				"create_new_batch": 1,
			},
		).name
		se = make_stock_entry(target="_Test Warehouse - _TC", item_code=item_code, qty=10, basic_rate=100)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		pos_inv = create_pos_invoice(
			item_code=item_code,
			qty=2,
			rate=300,
			use_serial_batch_fields=1,
			batch_no=batch_no,
			do_not_submit=1,
		)
		pos_inv.payments[0].amount = pos_inv.grand_total
		pos_inv.save()
		pos_inv.submit()
		frappe.db.set_value("Batch", batch_no, "disabled", 1)

		make_closing_entry_from_opening(opening_entry).submit()

		pos_inv.load_from_db()
		self.assertTrue(pos_inv.consolidated_invoice)

	def test_cancelling_pos_closing_entry_restores_batch_qty(self):
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import make_sales_return
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		item_code = make_item(
			"_Test Item With Batch For POS Closing Cancel",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "BATCH-POS-CLOSING-CANCEL-.####",
				"create_new_batch": 1,
			},
		).name
		se = make_stock_entry(target="_Test Warehouse - _TC", item_code=item_code, qty=10, basic_rate=100)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		pos_inv = create_pos_invoice(
			item_code=item_code,
			qty=2,
			rate=300,
			use_serial_batch_fields=1,
			batch_no=batch_no,
			do_not_submit=True,
		)
		pos_inv.payments[0].amount = pos_inv.grand_total
		pos_inv.submit()

		pos_return = make_sales_return(pos_inv.name)
		pos_return.items[0].qty = -1
		pos_return.payments[0].amount = -300
		pos_return.submit()

		pcv_doc = make_closing_entry_from_opening(opening_entry)
		pcv_doc.submit()
		self.assertEqual(frappe.db.get_value("Batch", batch_no, "batch_qty"), 9)

		pcv_doc.reload()
		pcv_doc.cancel()
		self.assertEqual(frappe.db.get_value("Batch", batch_no, "batch_qty"), 10)

		bundle = frappe.db.get_value(
			"Serial and Batch Bundle",
			pos_inv.items[0].serial_and_batch_bundle,
			["voucher_type", "voucher_no", "docstatus", "is_cancelled"],
			as_dict=True,
		)
		self.assertEqual(
			bundle,
			{"voucher_type": "POS Invoice", "voucher_no": pos_inv.name, "docstatus": 1, "is_cancelled": 0},
		)

		make_closing_entry_from_opening(opening_entry).submit()
		self.assertEqual(frappe.db.get_value("Batch", batch_no, "batch_qty"), 9)
		self.assertEqual(get_batch_qty(batch_no, "_Test Warehouse - _TC", item_code), 9)

	def test_closing_again_after_cancel_keeps_bundle_entries_in_sync(self):
		from erpnext.stock.report.serial_and_batch_summary.serial_and_batch_summary import get_data

		item_code = make_item(
			"_Test Item With Batch For POS Closing Again",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "BATCH-POS-CLOSING-AGAIN-.####",
				"create_new_batch": 1,
			},
		).name
		se = make_stock_entry(target="_Test Warehouse - _TC", item_code=item_code, qty=10, basic_rate=100)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		pos_inv = create_pos_invoice(
			item_code=item_code,
			qty=2,
			rate=300,
			use_serial_batch_fields=1,
			batch_no=batch_no,
			do_not_submit=True,
		)
		pos_inv.payments[0].amount = pos_inv.grand_total
		pos_inv.submit()

		closing_entry = make_closing_entry_from_opening(opening_entry)
		closing_entry.submit()
		closing_entry.reload()
		closing_entry.cancel()
		make_closing_entry_from_opening(opening_entry).submit()

		pos_inv.reload()
		fields = ["voucher_type", "voucher_no", "voucher_detail_no", "posting_datetime", "is_cancelled"]
		bundle = frappe.db.get_value(
			"Serial and Batch Bundle", pos_inv.items[0].serial_and_batch_bundle, fields, as_dict=True
		)
		entry = frappe.db.get_value(
			"Serial and Batch Entry",
			{"parent": pos_inv.items[0].serial_and_batch_bundle},
			fields,
			as_dict=True,
		)
		self.assertEqual(bundle.voucher_no, pos_inv.consolidated_invoice)
		self.assertEqual(entry, bundle)

		rows = get_data(frappe._dict(item_code=item_code))
		self.assertEqual(
			sorted((row.voucher_no, row.qty) for row in rows),
			sorted([(se.name, 10), (pos_inv.consolidated_invoice, -2)]),
		)

	@ERPNextTestSuite.change_settings("POS Settings", {"invoice_type": "Sales Invoice"})
	def test_closing_entries_with_sales_invoice(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		pos_si = create_sales_invoice(
			qty=10, is_created_using_pos=1, pos_profile=self.pos_profile.name, do_not_save=1
		)
		pos_si.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 1000})
		pos_si.save()
		pos_si.submit()

		pos_si2 = create_sales_invoice(
			qty=5, is_created_using_pos=1, pos_profile=self.pos_profile.name, do_not_save=11
		)
		pos_si2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 1000})
		pos_si2.save()
		pos_si2.submit()

		pcv_doc = make_closing_entry_from_opening(opening_entry)
		payment = pcv_doc.payment_reconciliation[0]

		self.assertEqual(payment.mode_of_payment, "Cash")

		for d in pcv_doc.payment_reconciliation:
			if d.mode_of_payment == "Cash":
				d.closing_amount = 1500

		pcv_doc.flags.in_test = True
		pcv_doc.submit()

		self.assertEqual(pcv_doc.total_quantity, 15)
		self.assertEqual(pcv_doc.net_total, 1500)

		pos_si2.reload()
		self.assertEqual(pos_si2.pos_closing_entry, pcv_doc.name)

	def test_sales_invoice_in_pos_invoice_mode(self):
		"""
		Test Sales Invoice and Return Sales Invoice creation during POS Invoice mode.
		"""
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		with self.change_settings("POS Settings", {"invoice_type": "Sales Invoice"}):
			opening_entry1 = create_opening_entry(self.pos_profile, self.test_user.name)

			pos_si1, pos_si2 = create_multiple_sales_invoices(self.pos_profile)

			pos_inv = create_pos_invoice(rate=100, do_not_save=1)
			pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
			self.assertRaises(frappe.ValidationError, pos_inv.save)

			pcv_doc1 = make_closing_entry_from_opening(opening_entry1)
			for d in pcv_doc1.payment_reconciliation:
				if d.mode_of_payment == "Cash":
					d.closing_amount = 300

			pcv_doc1.submit()
			self.assertTrue(pcv_doc1.name)

			pos_si1.reload()
			pos_si2.reload()
			self.assertEqual(pos_si1.pos_closing_entry, pcv_doc1.name)
			self.assertEqual(pos_si2.pos_closing_entry, pcv_doc1.name)

		with self.change_settings("POS Settings", {"invoice_type": "POS Invoice"}):
			opening_entry2 = create_opening_entry(self.pos_profile, self.test_user.name)

			pos_inv1, pos_inv2 = create_multiple_pos_invoices(self.pos_profile)

			# Trying to create Sales Invoice when invoice_type is set to POS Invoice.
			pos_si3 = create_sales_invoice(
				qty=1, is_created_using_pos=1, pos_profile=self.pos_profile.name, do_not_save=1
			)
			pos_si3.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
			self.assertRaises(frappe.ValidationError, pos_si3.save)

			# Trying to create Return Sales Invoice.
			pos_rsi1 = make_sales_return(pos_si1.name)
			pos_rsi1.save()
			pos_rsi1.submit()

			self.assertEqual(pos_rsi1.paid_amount, -100)

			pcv_doc2 = make_closing_entry_from_opening(opening_entry2)
			pcv_doc2.submit()

			self.assertTrue(pcv_doc2.name)

			pos_rsi1.reload()
			self.assertEqual(pos_rsi1.pos_closing_entry, pcv_doc2.name)

			self.assertIn(pos_inv1.name, [d.pos_invoice for d in pcv_doc2.pos_invoices])
			self.assertNotIn(pos_inv2.name, [d.sales_invoice for d in pcv_doc2.sales_invoices])
			self.assertIn(pos_rsi1.name, [d.sales_invoice for d in pcv_doc2.sales_invoices])
			self.assertEqual(pcv_doc2.grand_total, 200)

	def test_invoice_type_switch_requires_all_pos_invoices_to_be_consolidated(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		pos_inv1, pos_inv2 = create_multiple_pos_invoices(self.pos_profile)
		closing_entry = make_closing_entry_from_opening(opening_entry)
		closing_entry.flags.in_test = True
		closing_entry.submit()

		self.assertEqual(frappe.db.get_value("POS Opening Entry", opening_entry.name, "status"), "Closed")
		merge_log = frappe.get_doc("POS Invoice Merge Log", {"pos_closing_entry": closing_entry.name})
		merge_log.cancel()
		self.assertFalse(pos_inv1.reload().consolidated_invoice)
		self.assertFalse(pos_inv2.reload().consolidated_invoice)

		settings = frappe.get_doc("POS Settings")
		settings.invoice_type = "Sales Invoice"
		with self.assertRaisesRegex(frappe.ValidationError, "are not consolidated"):
			settings.save()

		consolidate_pos_invoices(closing_entry=closing_entry)
		self.assertTrue(pos_inv1.reload().consolidated_invoice)
		self.assertTrue(pos_inv2.reload().consolidated_invoice)
		settings.reload()
		settings.invoice_type = "Sales Invoice"
		settings.save()

	def test_pos_invoice_in_sales_invoice_mode(self):
		"""
		Test POS Invoice and Return POS Invoice creation during Sales Invoice mode.
		"""
		from erpnext.accounts.doctype.pos_invoice.pos_invoice import make_sales_return

		with self.change_settings("POS Settings", {"invoice_type": "POS Invoice"}):
			opening_entry1 = create_opening_entry(self.pos_profile, self.test_user.name)

			pos_inv1, pos_inv2 = create_multiple_pos_invoices(self.pos_profile)

			# Trying to create Sales Invoice when invoice_type is set to POS Invoice.
			pos_sinv = create_sales_invoice(
				qty=1, is_created_using_pos=1, pos_profile=self.pos_profile.name, do_not_save=1
			)
			pos_sinv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
			self.assertRaises(frappe.ValidationError, pos_sinv.save)

			pcv_doc1 = make_closing_entry_from_opening(opening_entry1)
			for d in pcv_doc1.payment_reconciliation:
				if d.mode_of_payment == "Cash":
					d.closing_amount = 300

			pcv_doc1.submit()

			self.assertTrue(pcv_doc1.name)

			self.assertIn(pos_inv1.name, [d.pos_invoice for d in pcv_doc1.pos_invoices])
			self.assertEqual(pcv_doc1.grand_total, 300)

		with self.change_settings("POS Settings", {"invoice_type": "Sales Invoice"}):
			opening_entry2 = create_opening_entry(self.pos_profile, self.test_user.name)

			pos_si1, pos_si2 = create_multiple_sales_invoices(self.pos_profile)

			pos_inv3 = create_pos_invoice(rate=100, do_not_save=1)
			pos_inv3.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
			self.assertRaises(frappe.ValidationError, pos_inv3.save)

			# Creating Return POS Invoice
			with self.change_settings("POS Settings", {"invoice_fields": []}):
				settings = frappe.get_doc("POS Settings")
				settings.append("invoice_fields", {"fieldname": "named_place", "reqd": 1})
				settings.save()
				pos_rinv2 = make_sales_return(pos_inv2.name)
				pos_rinv2.save()
				pos_rinv2.submit()

			pos_rinv2.reload()
			self.assertIsNotNone(pos_rinv2.consolidated_invoice)

			# Getting Sales Invoice created during POS Invoice submission.
			pos_rinv2_si = frappe.get_doc("Sales Invoice", pos_rinv2.consolidated_invoice)
			self.assertEqual(pos_rinv2_si.is_return, 1)
			self.assertEqual(pos_rinv2_si.paid_amount, -200)

			pcv_doc2 = make_closing_entry_from_opening(opening_entry2)
			for d in pcv_doc1.payment_reconciliation:
				if d.mode_of_payment == "Cash":
					d.closing_amount = 100

			pcv_doc2.submit()
			self.assertTrue(pcv_doc2.name)

			pos_si1.reload()
			pos_si2.reload()
			pos_rinv2_si.reload()
			self.assertEqual(pos_si2.pos_closing_entry, pcv_doc2.name)
			self.assertEqual(pos_rinv2_si.pos_closing_entry, pcv_doc2.name)

	def test_change_is_taken_once_from_modes_sharing_an_account(self):
		with self.set_user("Administrator"):
			add_wallet_mode_of_payment(self.pos_profile, "Cash - _TC")

		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		make_paid_pos_invoice([("Cash", 50), ("_Test Wallet", 50)])

		self.assertEqual(get_expected_amounts(opening_entry), {"Cash": 40, "_Test Wallet": 50})

	def test_change_is_taken_from_the_mode_on_the_change_account(self):
		with self.set_user("Administrator"):
			wallet_account = make_cash_account("_Test Wallet Cash")
			add_wallet_mode_of_payment(self.pos_profile, wallet_account)

		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		make_paid_pos_invoice([("Cash", 40), ("_Test Wallet", 60)], account_for_change_amount=wallet_account)

		self.assertEqual(get_expected_amounts(opening_entry), {"Cash": 40, "_Test Wallet": 50})

	def test_change_is_taken_after_the_cash_account_changes(self):
		with self.set_user("Administrator"):
			new_cash_account = make_cash_account("Zz Test Cash")

		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		make_paid_pos_invoice([("Cash", 100)])
		frappe.db.set_value(
			"Mode of Payment Account",
			{"parent": "Cash", "company": "_Test Company"},
			"default_account",
			new_cash_account,
		)
		make_paid_pos_invoice([("Cash", 90)])

		self.assertEqual(get_expected_amounts(opening_entry), {"Cash": 180})

	def test_change_is_taken_when_the_change_account_differs(self):
		with self.set_user("Administrator"):
			change_account = make_cash_account("_Test Change Cash")

		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		make_paid_pos_invoice([("Cash", 100)], account_for_change_amount=change_account)

		self.assertEqual(get_expected_amounts(opening_entry), {"Cash": 90})

	def test_closing_refuses_session_invoices_left_out(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		make_paid_pos_invoice([("Cash", 90)])

		closing_entry = make_closing_entry_from_opening(opening_entry)
		late_sale = make_paid_pos_invoice([("Cash", 90)])
		self.assertRaises(frappe.ValidationError, closing_entry.submit)

		closing_entry = make_closing_entry_from_opening(opening_entry)
		closing_entry.submit()
		self.assertTrue(frappe.db.get_value("POS Invoice", late_sale.name, "consolidated_invoice"))

	def test_cancel_with_ten_invoices_unconsolidates_after_commit(self):
		make_stock_entry(target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		for _ in range(10):
			make_paid_pos_invoice([("Cash", 90)])

		closing_entry = make_closing_entry_from_opening(opening_entry)
		closing_entry.submit()
		closing_entry.reload()

		with patch("erpnext.accounts.doctype.pos_invoice_merge_log.pos_invoice_merge_log.enqueue") as enqueue:
			closing_entry.cancel()

		self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])
		self.assertEqual(closing_entry.ignore_linked_doctypes, ("POS Invoice Merge Log", "Sales Invoice"))
		merge_logs = enqueue.call_args.kwargs["merge_logs"]
		enqueue.call_args.args[0](
			merge_logs=merge_logs, closing_entry=enqueue.call_args.kwargs["closing_entry"]
		)

		for merge_log in merge_logs:
			self.assertEqual(frappe.db.get_value("POS Invoice Merge Log", merge_log, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("POS Opening Entry", opening_entry.name, "status"), "Open")

	def test_retry_runs_only_on_failed_closing_entry(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		make_paid_pos_invoice([("Cash", 90)])
		closing_entry = make_closing_entry_from_opening(opening_entry)
		closing_entry.submit()

		consolidate = "erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry.consolidate_pos_invoices"
		with patch(consolidate) as consolidate_pos_invoices:
			self.assertRaises(frappe.ValidationError, closing_entry.retry)
			consolidate_pos_invoices.assert_not_called()

			closing_entry.db_set("status", "Failed")
			closing_entry.status = "Submitted"
			closing_entry.retry()
			consolidate_pos_invoices.assert_called_once()

	def test_retry_refuses_session_invoices_sold_after_failed_consolidation(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		make_paid_pos_invoice([("Cash", 90)])
		closing_entry = make_closing_entry_from_opening(opening_entry)

		consolidate = "erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry.consolidate_pos_invoices"
		with patch(consolidate):
			closing_entry.submit()
		closing_entry.db_set("status", "Failed")
		late_sale = make_paid_pos_invoice([("Cash", 90)])

		with patch(consolidate) as consolidate_pos_invoices:
			with self.assertRaises(frappe.ValidationError) as context:
				closing_entry.retry()
			consolidate_pos_invoices.assert_not_called()

		self.assertIn(late_sale.name, str(context.exception))

	def test_failed_cancel_keeps_closing_entry_submitted(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		make_paid_pos_invoice([("Cash", 90)])
		closing_entry = make_closing_entry_from_opening(opening_entry)
		closing_entry.submit()

		with (
			failures_handled_outside_tests(),
			patch(f"{MERGE_LOG_CLASS}.cancel", side_effect=frappe.ValidationError),
		):
			self.assertRaises(frappe.ValidationError, closing_entry.cancel)

		self.assertEqual(
			frappe.db.get_value("POS Closing Entry", closing_entry.name, ["docstatus", "status"]),
			(1, "Submitted"),
		)

	def test_failed_submit_keeps_closing_entry_draft(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		make_paid_pos_invoice([("Cash", 90)])
		closing_entry = make_closing_entry_from_opening(opening_entry).insert()

		with (
			failures_handled_outside_tests(),
			patch(f"{MERGE_LOG_CLASS}.submit", side_effect=frappe.ValidationError),
		):
			self.assertRaises(frappe.ValidationError, closing_entry.submit)

		self.assertEqual(
			frappe.db.get_value("POS Closing Entry", closing_entry.name, ["docstatus", "status"]),
			(0, "Draft"),
		)

	def test_failed_background_cancel_is_marked_failed_and_can_be_retried(self):
		make_stock_entry(target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		for _ in range(10):
			make_paid_pos_invoice([("Cash", 90)])
		closing_entry = make_closing_entry_from_opening(opening_entry)
		closing_entry.submit()
		closing_entry.reload()

		with patch("erpnext.accounts.doctype.pos_invoice_merge_log.pos_invoice_merge_log.enqueue") as enqueue:
			closing_entry.cancel()

		job, job_arguments = enqueue.call_args.args[0], enqueue.call_args.kwargs
		with (
			failures_handled_outside_tests(),
			patch(f"{MERGE_LOG_CLASS}.cancel", side_effect=frappe.ValidationError),
		):
			self.assertRaises(
				frappe.ValidationError,
				job,
				merge_logs=job_arguments["merge_logs"],
				closing_entry=job_arguments["closing_entry"],
			)

		self.assertEqual(
			frappe.db.get_value("POS Closing Entry", closing_entry.name, ["docstatus", "status"]),
			(2, "Failed"),
		)

		new_opening_entry = create_opening_entry(self.pos_profile, self.test_user.name, get_obj=True)
		self.assertRaises(frappe.ValidationError, closing_entry.retry)
		new_opening_entry.cancel()

		with patch("erpnext.accounts.doctype.pos_invoice_merge_log.pos_invoice_merge_log.enqueue") as enqueue:
			closing_entry.retry()
		enqueue.call_args.args[0](
			merge_logs=enqueue.call_args.kwargs["merge_logs"],
			closing_entry=enqueue.call_args.kwargs["closing_entry"],
		)

		for merge_log in job_arguments["merge_logs"]:
			self.assertEqual(frappe.db.get_value("POS Invoice Merge Log", merge_log, "docstatus"), 2)
		self.assertEqual(
			frappe.db.get_value("POS Closing Entry", closing_entry.name, ["docstatus", "status"]),
			(2, "Cancelled"),
		)
		self.assertEqual(frappe.db.get_value("POS Opening Entry", opening_entry.name, "status"), "Open")

	def test_cancel_without_queue_keeps_back_link_check(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		make_paid_pos_invoice([("Cash", 90)])
		closing_entry = make_closing_entry_from_opening(opening_entry)
		closing_entry.submit()
		closing_entry.reload()

		closing_entry.cancel()
		self.assertFalse(closing_entry.get("ignore_linked_doctypes"))

	def test_missing_invoices_message_lists_first_ten(self):
		make_stock_entry(target="_Test Warehouse - _TC", qty=11, basic_rate=100)
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		closing_entry = make_closing_entry_from_opening(opening_entry)
		late_sales = [make_paid_pos_invoice([("Cash", 90)]).name for _ in range(11)]

		with self.assertRaises(frappe.ValidationError) as context:
			closing_entry.submit()

		message = str(context.exception)
		self.assertIn("and 1 more", message)
		self.assertEqual(sum(name in message for name in late_sales), 10)

	def test_invoice_of_another_user_names_the_cashier(self):
		opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)
		invoice = make_paid_pos_invoice([("Cash", 90)])
		closing_entry = make_closing_entry_from_opening(opening_entry)
		# a manager closes the cashier's shift, and one invoice was made by someone else
		closing_entry.owner = "Administrator"
		invoice.db_set("owner", "Guest")

		with self.assertRaises(frappe.ValidationError) as context:
			closing_entry.validate_pos_invoices()

		message = str(context.exception)
		self.assertIn(frappe.utils.get_user_display_id(self.test_user.name), message)
		self.assertNotIn("Administrator", message)


MERGE_LOG_CLASS = "erpnext.accounts.doctype.pos_invoice_merge_log.pos_invoice_merge_log.POSInvoiceMergeLog"


@contextmanager
def failures_handled_outside_tests():
	frappe.db.savepoint("before_failure")
	rollback = frappe.db.rollback
	with (
		patch.object(frappe, "in_test", False),
		patch.dict(frappe.flags, {"in_test": False}),
		patch.object(frappe.db, "rollback", lambda **kwargs: rollback(save_point="before_failure")),
		patch.object(frappe.db, "commit"),
	):
		yield


def init_user_and_profile(**args):
	user = "test-pos@example.com"
	test_user = frappe.get_doc("User", user)
	frappe.set_user(user)

	if args.get("do_not_create_pos_profile"):
		return test_user

	pos_profile = make_pos_profile(**args)
	pos_profile.append("applicable_for_users", {"default": 1, "user": user})

	pos_profile.save()

	return test_user, pos_profile


def get_test_item_qty(pos_profile):
	test_item_pos = get_items(
		start=0,
		page_length=5,
		price_list="Standard Selling",
		pos_profile=pos_profile.name,
		search_term="_Test Item",
		item_group="All Item Groups",
	)

	test_item_qty = next(item for item in test_item_pos["items"] if item["item_code"] == "_Test Item").get(
		"actual_qty"
	)
	return test_item_qty


def create_multiple_sales_invoices(pos_profile):
	pos_si1 = create_sales_invoice(qty=1, is_created_using_pos=1, pos_profile=pos_profile.name, do_not_save=1)
	pos_si1.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
	pos_si1.save()
	pos_si1.submit()

	pos_si2 = create_sales_invoice(qty=2, is_created_using_pos=1, pos_profile=pos_profile.name, do_not_save=1)
	pos_si2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 200})
	pos_si2.save()
	pos_si2.submit()

	return pos_si1, pos_si2


def create_multiple_pos_invoices(pos_profile):
	pos_inv1 = create_pos_invoice(pos_profile=pos_profile.name, rate=100, do_not_save=1)
	pos_inv1.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
	pos_inv1.save()
	pos_inv1.submit()

	pos_inv2 = create_pos_invoice(pos_profile=pos_profile.name, qty=2, do_not_save=1)
	pos_inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 200})
	pos_inv2.save()
	pos_inv2.submit()

	return pos_inv1, pos_inv2


def make_paid_pos_invoice(payments, **args):
	pos_invoice = create_pos_invoice(rate=90, do_not_submit=1, **args)
	for mode_of_payment, amount in payments:
		pos_invoice.append("payments", {"mode_of_payment": mode_of_payment, "amount": amount})
	pos_invoice.save()
	pos_invoice.submit()
	return pos_invoice


def get_expected_amounts(opening_entry):
	closing_entry = make_closing_entry_from_opening(opening_entry)
	return {row.mode_of_payment: row.expected_amount for row in closing_entry.payment_reconciliation}


def make_cash_account(account_name):
	return (
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": account_name,
				"parent_account": frappe.db.get_value("Account", "Cash - _TC", "parent_account"),
				"company": "_Test Company",
				"account_type": "Cash",
			}
		)
		.insert()
		.name
	)


def add_wallet_mode_of_payment(pos_profile, account):
	frappe.get_doc(
		{
			"doctype": "Mode of Payment",
			"mode_of_payment": "_Test Wallet",
			"type": "General",
			"accounts": [{"company": "_Test Company", "default_account": account}],
		}
	).insert()
	pos_profile.append("payments", {"mode_of_payment": "_Test Wallet"})
	pos_profile.save()
