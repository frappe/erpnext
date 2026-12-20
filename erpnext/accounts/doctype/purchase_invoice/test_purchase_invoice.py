# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe.core.doctype.user_permission.test_user_permission import create_user
from frappe.utils import add_days, cint, flt, getdate, nowdate, today

import erpnext
from erpnext.accounts.doctype.account.test_account import create_account, get_inventory_account
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.buying.doctype.purchase_order.purchase_order import get_mapped_purchase_invoice
from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice as make_pi_from_po
from erpnext.buying.doctype.purchase_order.purchase_order import (
	make_purchase_receipt as create_purchase_receipt_from_order,
)
from erpnext.buying.doctype.purchase_order.test_purchase_order import (
	create_pr_against_po,
	create_purchase_order,
)
from erpnext.buying.doctype.supplier.test_supplier import create_supplier
from erpnext.controllers.accounts_controller import InvalidQtyError, get_payment_terms
from erpnext.controllers.buying_controller import QtyMismatchError
from erpnext.controllers.sales_and_purchase_return import make_return_doc
from erpnext.exceptions import InvalidCurrency
from erpnext.projects.doctype.project.test_project import make_project
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.stock.doctype.material_request.material_request import make_purchase_order
from erpnext.stock.doctype.material_request.test_material_request import make_material_request
from erpnext.stock.doctype.purchase_receipt.purchase_receipt import (
	make_purchase_invoice as create_purchase_invoice_from_receipt,
)
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
	get_taxes,
	make_purchase_receipt,
)
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.stock_entry.test_stock_entry import get_qty_after_transaction
from erpnext.stock.tests.test_utils import StockTestMixin
from erpnext.tests.utils import ERPNextTestSuite


class TestPurchaseInvoice(ERPNextTestSuite, StockTestMixin):
	def setUp(self):
		unlink_payment_on_cancel_of_invoice()
		frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 1)
		self.load_test_records("Purchase Invoice")
		self.load_test_records("Journal Entry")

	def test_invoice_qty_below_stock_qty_precision_is_valued(self):
		from erpnext.stock.doctype.item.test_item import make_item

		frappe.get_doc({"doctype": "UOM", "uom_name": "_Test Lb"}).insert(ignore_if_duplicate=True)
		item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "Kg"},
			uoms=[{"uom": "_Test Lb", "conversion_factor": 0.4}],
		).name
		pi = make_purchase_invoice(item_code=item, qty=1, rate=10, uom="Kg", do_not_save=True)
		qty = 1 / 10 ** pi.items[0].precision("qty")
		pi.items[0].update({"uom": "_Test Lb", "conversion_factor": 0.4, "qty": qty})
		pi.save()

		self.assertEqual(flt(pi.items[0].valuation_rate * qty * 0.4, 2), flt(pi.items[0].base_net_amount, 2))

	def test_stock_updating_invoice_values_the_stock_qty_the_ledger_posts(self):
		from erpnext.stock.doctype.item.test_item import make_item

		frappe.get_doc({"doctype": "UOM", "uom_name": "_Test Lb"}).insert(ignore_if_duplicate=True)
		item = make_item(
			properties={"is_stock_item": 1, "stock_uom": "Kg"},
			uoms=[{"uom": "_Test Lb", "conversion_factor": 0.4536}],
		).name
		pi = make_purchase_invoice(
			item_code=item,
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
			update_stock=1,
			qty=7,
			rate=1234,
			uom="Kg",
			do_not_save=True,
		)
		pi.items[0].update({"uom": "_Test Lb", "conversion_factor": 0.4536})
		pi.submit()

		stock_value = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": pi.name, "is_cancelled": 0}, "stock_value_difference"
		)
		gl_debits = frappe.get_all(
			"GL Entry", filters={"voucher_no": pi.name, "is_cancelled": 0, "debit": (">", 0)}, pluck="debit"
		)
		self.assertEqual((stock_value, gl_debits), (pi.items[0].base_net_amount, [stock_value]))

	def test_purchase_invoice_qty(self):
		pi = make_purchase_invoice(qty=0, do_not_save=True)
		with self.assertRaises(InvalidQtyError):
			pi.save()

		# No error with qty=1
		pi.items[0].qty = 1
		pi.save()
		self.assertEqual(pi.items[0].qty, 1)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 0})
	def test_duplicate_items_without_update_stock(self):
		pi = make_purchase_invoice(do_not_save=True)
		pi.append("items", pi.items[0].as_dict(no_default_fields=True))
		self.assertRaisesRegex(frappe.ValidationError, "Same item cannot be entered", pi.save)

	def test_same_item_from_different_receipts(self):
		first_receipt = make_purchase_receipt()
		second_receipt = make_purchase_receipt()
		pi = create_purchase_invoice_from_receipt(first_receipt.name)
		pi = create_purchase_invoice_from_receipt(second_receipt.name, target_doc=pi)

		with self.change_settings("Buying Settings", {"allow_multiple_items": 0}):
			pi.save()

		self.assertEqual(
			[row.purchase_receipt for row in pi.items], [first_receipt.name, second_receipt.name]
		)

	def test_same_item_from_different_orders_in_one_receipt(self):
		orders = [create_purchase_order(), create_purchase_order()]
		receipt = create_purchase_receipt_from_order(orders[0].name)
		receipt = create_purchase_receipt_from_order(orders[1].name, target_doc=receipt)

		with self.change_settings("Buying Settings", {"allow_multiple_items": 0}):
			receipt.submit()
			pi = create_purchase_invoice_from_receipt(receipt.name)
			pi.save()

		self.assertEqual([row.purchase_order for row in pi.items], [order.name for order in orders])

	def test_purchase_invoice_received_qty(self):
		"""
		1. Test if received qty is validated against accepted + rejected
		2. Test if received qty is auto set on save
		"""
		pi = make_purchase_invoice(
			qty=1,
			rejected_qty=1,
			received_qty=3,
			item_code="_Test Item Home Desktop 200",
			rejected_warehouse="_Test Rejected Warehouse - _TC",
			update_stock=True,
			do_not_save=True,
		)
		self.assertRaises(QtyMismatchError, pi.save)

		pi.items[0].received_qty = 0
		pi.save()
		self.assertEqual(pi.items[0].received_qty, 2)

		# teardown
		pi.delete()

	def test_update_received_qty_in_material_request(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice

		"""
		Test if the received_qty in Material Request is updated correctly when
		a Purchase Invoice with update_stock=True is submitted.
		"""
		mr = make_material_request(item_code="_Test Item", qty=10)
		mr.save()
		mr.submit()
		po = make_purchase_order(mr.name)
		po.supplier = "_Test Supplier"
		po.save()
		po.submit()

		# Create a Purchase Invoice with update_stock=True
		pi = make_purchase_invoice(po.name)
		pi.update_stock = True
		pi.insert()
		pi.submit()

		# Check if the received quantity is updated in Material Request
		mr.reload()
		self.assertEqual(mr.items[0].received_qty, 10)

	@ERPNextTestSuite.change_settings("Buying Settings", {"over_order_allowance": 20})
	@ERPNextTestSuite.change_settings("Stock Settings", {"over_delivery_receipt_allowance": 0})
	def test_material_request_received_qty_with_mixed_receipts(self):
		frappe.db.set_value("Item", "_Test Item", "over_delivery_receipt_allowance", 0)
		for invoice_first, order_qty in ((False, 10), (True, 10), (False, 12), (True, 12)):
			with self.subTest(invoice_first=invoice_first, order_qty=order_qty):
				mr = make_material_request(item_code="_Test Item", qty=10)
				po = make_purchase_order(mr.name)
				po.supplier = "_Test Supplier"
				po.items[0].qty = order_qty
				po.insert()
				po.submit()

				billing_invoice = make_pi_from_po(po.name)
				billing_invoice.update_stock = 0
				billing_invoice.items[0].qty = 1
				billing_invoice.insert()
				billing_invoice.submit()

				receipt = create_purchase_receipt_from_order(po.name)
				receipt.items[0].qty = order_qty - 6
				receipt.insert()
				invoice = make_pi_from_po(po.name)
				invoice.update_stock = 1
				invoice.items[0].qty = 6
				invoice.insert()
				documents = [invoice, receipt] if invoice_first else [receipt, invoice]

				received_qty = 0
				for document in documents:
					document.submit()
					received_qty += document.items[0].stock_qty
					mr.reload()
					self.assertEqual(mr.items[0].received_qty, received_qty)
					self.assertEqual(mr.per_received, min(received_qty * 10, 100))
				self.assertEqual(mr.status, "Received")

				for document in documents:
					document.cancel()
					received_qty -= document.items[0].stock_qty
					mr.reload()
					self.assertEqual(mr.items[0].received_qty, received_qty)
					self.assertEqual(mr.per_received, min(received_qty * 10, 100))
					self.assertNotEqual(mr.status, "Received")

	def test_gl_entries_without_perpetual_inventory(self):
		frappe.db.set_value("Company", "_Test Company", "round_off_account", "Round Off - _TC")
		pi = frappe.copy_doc(self.globalTestRecords["Purchase Invoice"][0])
		self.assertTrue(not cint(erpnext.is_perpetual_inventory_enabled(pi.company)))
		pi.insert()
		pi.submit()

		expected_gl_entries = {
			"_Test Payable - _TC": [0, 1512.0],
			"_Test Account Cost for Goods Sold - _TC": [1250, 0],
			"_Test Account Shipping Charges - _TC": [100, 0],
			"_Test Account Excise Duty - _TC": [140, 0],
			"_Test Account Education Cess - _TC": [2.8, 0],
			"_Test Account S&H Education Cess - _TC": [1.4, 0],
			"_Test Account CST - _TC": [29.88, 0],
			"_Test Account VAT - _TC": [156.25, 0],
			"_Test Account Discount - _TC": [0, 168.03],
			"Round Off - _TC": [0, 0.3],
		}
		gl_entries = frappe.db.sql(
			"""select account, debit, credit from `tabGL Entry`
			where voucher_type = 'Purchase Invoice' and voucher_no = %s""",
			pi.name,
			as_dict=1,
		)
		for d in gl_entries:
			self.assertEqual([d.debit, d.credit], expected_gl_entries.get(d.account))

	def test_gl_entries_with_perpetual_inventory(self):
		pi = make_purchase_invoice(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
			get_taxes_and_charges=True,
			qty=10,
		)

		self.assertTrue(cint(erpnext.is_perpetual_inventory_enabled(pi.company)), 1)

		self.check_gle_for_pi(pi.name)

	def test_terms_added_after_save(self):
		pi = frappe.copy_doc(self.globalTestRecords["Purchase Invoice"][1])
		pi.insert()
		self.assertTrue(pi.payment_schedule)
		self.assertEqual(pi.payment_schedule[0].due_date, pi.due_date)

	def test_update_after_submit_with_company_default_terms(self):
		pi = make_purchase_invoice()
		terms = frappe.get_doc(
			{"doctype": "Terms and Conditions", "title": "_Test Default Buying Terms", "terms": "Terms"}
		).insert()
		frappe.db.set_value("Company", pi.company, "default_buying_terms", terms.name)

		pi.reload()
		pi.run_method("onload")
		self.assertFalse(pi.tc_name)
		pi.save()

	def test_payment_entry_unlink_against_purchase_invoice(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		unlink_payment_on_cancel_of_invoice(0)

		pi_doc = make_purchase_invoice()

		pe = get_payment_entry("Purchase Invoice", pi_doc.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = pi_doc.currency
		pe.paid_to_account_currency = pi_doc.currency
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 1
		pe.paid_amount = pi_doc.grand_total
		pe.save(ignore_permissions=True)
		pe.submit()

		pi_doc = frappe.get_doc("Purchase Invoice", pi_doc.name)
		pi_doc.load_from_db()
		self.assertTrue(pi_doc.status, "Paid")

		self.assertRaises(frappe.LinkExistsError, pi_doc.cancel)
		unlink_payment_on_cancel_of_invoice()

	def test_purchase_invoice_for_blocked_supplier(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.save()

		self.assertRaises(frappe.ValidationError, make_purchase_invoice)

		supplier.on_hold = 0
		supplier.save()

	def test_purchase_invoice_for_blocked_supplier_invoice(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.hold_type = "Invoices"
		supplier.save()

		self.assertRaises(frappe.ValidationError, make_purchase_invoice)

		supplier.on_hold = 0
		supplier.save()

	def test_purchase_invoice_for_blocked_supplier_payment(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.hold_type = "Payments"
		supplier.save()

		pi = make_purchase_invoice()

		self.assertRaises(
			frappe.ValidationError,
			get_payment_entry,
			dt="Purchase Invoice",
			dn=pi.name,
			bank_account="_Test Bank - _TC",
		)

		supplier.on_hold = 0
		supplier.save()

	def test_purchase_invoice_for_supplier_released_today(self):
		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		supplier.on_hold = 1
		supplier.hold_type = "Payments"
		supplier.release_date = nowdate()
		supplier.save()

		pi = make_purchase_invoice()

		pe = get_payment_entry(dt="Purchase Invoice", dn=pi.name, bank_account="_Test Bank - _TC")
		self.assertEqual(pe.party, supplier.name)

		supplier.on_hold = 0
		supplier.save()

	def test_purchase_invoice_for_blocked_supplier_payment_past_date(self):
		# this test is meant to fail only if something fails in the try block
		with self.assertRaises(Exception):
			try:
				supplier = frappe.get_doc("Supplier", "_Test Supplier")
				supplier.on_hold = 1
				supplier.hold_type = "Payments"
				supplier.release_date = "2018-03-01"
				supplier.save()

				pi = make_purchase_invoice()

				get_payment_entry("Purchase Invoice", dn=pi.name, bank_account="_Test Bank - _TC")

				supplier.on_hold = 0
				supplier.save()
			except Exception:
				pass
			else:
				raise Exception

	def test_purchase_invoice_blocked_invoice_must_be_in_future(self):
		pi = make_purchase_invoice(do_not_save=True)
		pi.release_date = nowdate()

		self.assertRaises(frappe.ValidationError, pi.save)
		pi.release_date = ""
		pi.save()

	def test_purchase_invoice_temporary_blocked(self):
		pi = make_purchase_invoice(do_not_save=True)
		pi.release_date = add_days(nowdate(), 10)
		pi.save()
		pi.submit()

		pe = get_payment_entry("Purchase Invoice", dn=pi.name, bank_account="_Test Bank - _TC")

		self.assertRaises(frappe.ValidationError, pe.save)

	def test_purchase_invoice_explicit_block(self):
		pi = make_purchase_invoice()
		release_date = add_days(nowdate(), 10)

		pi.block_invoice(hold_comment="Waiting for the goods", release_date=release_date)

		self.assertEqual(pi.on_hold, 1)

		on_hold, hold_comment, saved_release_date = frappe.db.get_value(
			"Purchase Invoice", pi.name, ["on_hold", "hold_comment", "release_date"]
		)
		self.assertEqual(on_hold, 1)
		self.assertEqual(hold_comment, "Waiting for the goods")
		self.assertEqual(getdate(saved_release_date), getdate(release_date))

		pi.unblock_invoice()

		self.assertEqual(pi.on_hold, 0)

		on_hold, saved_release_date = frappe.db.get_value(
			"Purchase Invoice", pi.name, ["on_hold", "release_date"]
		)
		self.assertEqual(on_hold, 0)
		self.assertIsNone(saved_release_date)

	def test_purchase_invoice_cannot_be_held_before_submission(self):
		pi = make_purchase_invoice(do_not_save=True)
		pi.on_hold = 1

		self.assertRaises(frappe.ValidationError, pi.save)

		pi.on_hold = 0
		pi.save()
		pi.submit()

		pi.block_invoice()
		self.assertEqual(frappe.db.get_value("Purchase Invoice", pi.name, "on_hold"), 1)

	def test_return_purchase_invoice_cannot_be_held(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		pi = make_purchase_invoice()

		return_pi = make_return_doc(pi.doctype, pi.name)
		return_pi.on_hold = 1
		self.assertRaisesRegex(frappe.ValidationError, "cannot be held", return_pi.save)

		return_pi.on_hold = 0
		return_pi.save()
		return_pi.submit()

		self.assertRaisesRegex(frappe.ValidationError, "cannot be held", return_pi.block_invoice)

	def test_return_purchase_invoice_is_not_affected_by_hold_validations(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		pi = make_purchase_invoice()

		# a return has a negative outstanding amount, which must not be mistaken
		# for an invalid hold on a document that was never held
		return_pi = make_return_doc(pi.doctype, pi.name)
		return_pi.save()
		return_pi.submit()

		self.assertEqual(return_pi.docstatus, 1)
		self.assertEqual(return_pi.on_hold, 0)
		self.assertLess(return_pi.outstanding_amount, 0)

	def test_stock_return_after_a_debit_note_without_update_stock_takes_back_its_own_qty(self):
		"""A debit note without Update Stock moves no stock, so it does not count towards the stock left to return."""
		pi = make_purchase_invoice(qty=10, update_stock=1)
		debit_note = make_return_doc(pi.doctype, pi.name)
		debit_note.update_stock = 0
		debit_note.items[0].update({"qty": -5, "received_qty": -5})
		debit_note.submit()

		stock_return = make_return_doc(pi.doctype, pi.name)
		stock_return.submit()

		actual_qty = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": stock_return.name, "is_cancelled": 0}, "actual_qty"
		)
		self.assertEqual(actual_qty, -5)

	def test_partial_debit_note_against_a_receipt_sets_received_qty_from_its_qty(self):
		pr = make_purchase_receipt(qty=60, rate=4)
		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.submit()

		debit_note = make_return_doc(pi.doctype, pi.name)
		debit_note.items[0].qty = -10
		debit_note.submit()

		self.assertEqual(debit_note.items[0].received_qty, -10)
		self.assertEqual(debit_note.per_received, 100)

	def test_settled_purchase_invoice_cannot_be_held(self):
		pi = make_purchase_invoice()

		pe = get_payment_entry("Purchase Invoice", dn=pi.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.save()
		pe.submit()

		pi.reload()
		self.assertEqual(pi.outstanding_amount, 0)

		self.assertRaises(frappe.ValidationError, pi.block_invoice)
		self.assertEqual(frappe.db.get_value("Purchase Invoice", pi.name, "on_hold"), 0)

	def test_release_date_of_held_invoice_must_be_in_future(self):
		pi = make_purchase_invoice()

		self.assertRaises(frappe.ValidationError, pi.block_invoice, "Hold", add_days(nowdate(), -1))
		self.assertRaises(frappe.ValidationError, pi.block_invoice, "Hold", nowdate())

	def test_rejected_hold_does_not_partially_update_invoice(self):
		pi = make_purchase_invoice()

		self.assertRaises(frappe.ValidationError, pi.block_invoice, "Hold", add_days(nowdate(), -1))

		pi.reload()
		self.assertEqual(pi.on_hold, 0)
		self.assertIsNone(pi.release_date)

	def test_change_release_date_of_held_invoice(self):
		pi = make_purchase_invoice()
		pi.block_invoice(hold_comment="Hold", release_date=add_days(nowdate(), 10))

		new_release_date = add_days(nowdate(), 20)
		pi.change_release_date(new_release_date)

		self.assertEqual(
			getdate(frappe.db.get_value("Purchase Invoice", pi.name, "release_date")),
			getdate(new_release_date),
		)

		self.assertRaises(frappe.ValidationError, pi.change_release_date, add_days(nowdate(), -1))

	def test_release_date_cannot_be_changed_on_an_invoice_that_is_not_held(self):
		pi = make_purchase_invoice()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Invoice is not blocked",
			pi.change_release_date,
			add_days(nowdate(), 10),
		)

		self.assertIsNone(frappe.db.get_value("Purchase Invoice", pi.name, "release_date"))

	def test_hold_methods_are_whitelisted_document_methods(self):
		import erpnext.accounts.doctype.purchase_invoice.purchase_invoice as purchase_invoice_module

		pi = frappe.new_doc("Purchase Invoice")

		for method in ("block_invoice", "unblock_invoice", "change_release_date"):
			# raises if the method is not whitelisted for client side calls
			pi.is_whitelisted(method)

			self.assertFalse(
				hasattr(purchase_invoice_module, method),
				f"{method} should only be exposed as a document method",
			)

	def test_hold_methods_require_write_permission(self):
		pi = make_purchase_invoice()
		user = "test_pi_hold_permission@example.com"

		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": user,
					"first_name": "Test PI Hold",
					"roles": [{"role": "Employee"}],
				}
			).insert(ignore_permissions=True)

		frappe.set_user(user)
		try:
			self.assertRaises(frappe.PermissionError, pi.block_invoice)
			self.assertRaises(frappe.PermissionError, pi.unblock_invoice)
			self.assertRaises(frappe.PermissionError, pi.change_release_date, add_days(nowdate(), 10))
		finally:
			frappe.set_user("Administrator")

		self.assertEqual(frappe.db.get_value("Purchase Invoice", pi.name, "on_hold"), 0)

	def test_gl_entries_with_perpetual_inventory_against_pr(self):
		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			supplier_warehouse="Work In Progress - TCP1",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			get_taxes_and_charges=True,
		)

		pi = make_purchase_invoice(
			company="_Test Company with perpetual inventory",
			supplier_warehouse="Work In Progress - TCP1",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
			get_taxes_and_charges=True,
			qty=10,
			do_not_save="True",
		)

		for d in pi.items:
			d.purchase_receipt = pr.name

		pi.insert()
		pi.submit()
		pi.load_from_db()

		self.assertTrue(pi.status, "Unpaid")
		self.check_gle_for_pi(pi.name)

	def check_gle_for_pi(self, pi):
		gl_entries = frappe.db.sql(
			"""select account, sum(debit) as debit, sum(credit) as credit
			from `tabGL Entry` where voucher_type='Purchase Invoice' and voucher_no=%s
			group by account""",
			pi,
			as_dict=1,
		)

		self.assertTrue(gl_entries)

		expected_values = dict(
			(d[0], d)
			for d in [
				["Creditors - TCP1", 0, 720],
				["Stock Received But Not Billed - TCP1", 500.0, 0],
				["_Test Account Shipping Charges - TCP1", 100.0, 0.0],
				["_Test Account VAT - TCP1", 120.0, 0],
			]
		)

		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_values[gle.account][0], gle.account)
			self.assertEqual(expected_values[gle.account][1], gle.debit)
			self.assertEqual(expected_values[gle.account][2], gle.credit)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_purchase_invoice_with_exchange_rate_difference(self):
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import (
			make_purchase_invoice as create_purchase_invoice,
		)

		original_value = frappe.db.get_single_value(
			"Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate"
		)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 0)
		self.addCleanup(
			frappe.db.set_single_value,
			"Buying Settings",
			"set_landed_cost_based_on_purchase_invoice_rate",
			original_value,
		)

		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			currency="USD",
			conversion_rate=70,
		)

		pi = create_purchase_invoice(pr.name)
		pi.conversion_rate = 80

		self.assertRaises(frappe.ValidationError, pi.insert)

		pi.conversion_rate = 70
		pi.insert()
		pi.submit()

		exchange_gain_loss_account = frappe.db.get_value("Company", pi.company, "exchange_gain_loss_account")
		self.assertFalse(
			frappe.db.exists("GL Entry", {"account": exchange_gain_loss_account, "voucher_no": pi.name})
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 0}
	)
	def test_order_invoice_validates_exchange_rate_of_pending_receipts(self):
		po = create_purchase_order(
			company="_Test Company with perpetual inventory",
			supplier="_Test Supplier USD",
			warehouse="Stores - TCP1",
			currency="USD",
			qty=2,
			rate=100,
			do_not_save=True,
		)
		po.conversion_rate = 70
		po.insert().submit()

		invoice = make_pi_from_po(po.name)
		invoice.credit_to = "_Test Payable USD - TCP1"
		invoice.conversion_rate = 80
		invoice.insert().submit()
		invoice.cancel()

		receipts = []
		for exchange_rate in (70, 90):
			receipt = create_purchase_receipt_from_order(po.name)
			receipt.items[0].qty = 1
			receipt.conversion_rate = exchange_rate
			receipt.insert().submit()
			receipts.append(receipt)

		invoice = make_pi_from_po(po.name)
		invoice.credit_to = "_Test Payable USD - TCP1"
		invoice.items[0].rate = 40
		invoice.conversion_rate = 70
		self.assertRaisesRegex(frappe.ValidationError, receipts[1].name, invoice.insert)

		invoices = []
		for receipt in receipts:
			invoice = make_pi_from_po(po.name)
			invoice.credit_to = "_Test Payable USD - TCP1"
			invoice.items[0].qty = 1
			invoice.conversion_rate = 80
			self.assertFalse(invoice.items[0].purchase_receipt)
			self.assertRaisesRegex(frappe.ValidationError, receipt.name, invoice.insert)
			invoice.conversion_rate = receipt.conversion_rate
			invoice.insert().submit()
			invoices.append(invoice)
			self.assertEqual(receipt.reload().per_billed, 100)

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_no": ("in", [doc.name for doc in receipts + invoices]),
				"account": "Stock Received But Not Billed - TCP1",
				"is_cancelled": 0,
			},
			fields=["debit", "credit"],
		)
		self.assertEqual(len(gl_entries), 4)
		self.assertEqual(sum(row.debit - row.credit for row in gl_entries), 0)

		for invoice in reversed(invoices):
			invoice.cancel()
		for receipt in reversed(receipts):
			self.assertEqual(receipt.reload().per_billed, 0)
			receipt.cancel()
		po.reload().cancel()

	def test_purchase_invoice_with_exchange_rate_difference_for_non_stock_item(self):
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import (
			make_purchase_invoice as create_purchase_invoice,
		)

		original_value = frappe.db.get_single_value(
			"Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate"
		)
		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 0)
		self.addCleanup(
			frappe.db.set_single_value,
			"Buying Settings",
			"set_landed_cost_based_on_purchase_invoice_rate",
			original_value,
		)

		pr = frappe.new_doc("Purchase Receipt")
		pr.currency = "USD"
		pr.company = "_Test Company with perpetual inventory"
		pr.conversion_rate = 80
		pr.supplier = "_Test Supplier USD"
		pr.append(
			"items",
			{
				"item_code": "_Test Non Stock Item",
				"qty": 1,
				"rate": 100,
			},
		)
		pr.insert()
		pr.submit()

		pi = create_purchase_invoice(pr.name)
		pi.conversion_rate = 70
		pi.credit_to = "_Test Payable USD - TCP1"
		pi.insert()
		pi.submit()

		exchange_gain_loss_account = frappe.db.get_value("Company", pi.company, "exchange_gain_loss_account")
		self.assertFalse(
			frappe.db.exists("GL Entry", {"account": exchange_gain_loss_account, "voucher_no": pi.name})
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{"use_transaction_date_exchange_rate": 1, "set_landed_cost_based_on_purchase_invoice_rate": 0},
	)
	def test_transaction_date_exchange_rate_applies_only_when_mapping_from_purchase_order(self):
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import (
			make_purchase_invoice as create_purchase_invoice,
		)

		pr = make_purchase_receipt(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			currency="USD",
			conversion_rate=70,
		)
		pi = create_purchase_invoice(pr.name)
		pi.credit_to = "_Test Payable USD - TCP1"
		pi.insert()
		self.assertEqual(pi.conversion_rate, 70)

		po = create_purchase_order(supplier="_Test Supplier USD", currency="USD")
		pi = make_pi_from_po(po.name)
		self.assertTrue(pi.use_transaction_date_exchange_rate)
		pi.conversion_rate = 75
		pi.credit_to = "_Test Payable USD - _TC"
		pi.insert()
		self.assertEqual(pi.conversion_rate, 75)

	@ERPNextTestSuite.change_settings("Buying Settings", {"pr_required": "Yes"})
	def test_purchase_receipt_not_required_when_invoice_updates_stock(self):
		self.assertRaises(frappe.ValidationError, make_purchase_invoice)

		pi = make_purchase_invoice(update_stock=1)
		self.assertEqual(pi.docstatus, 1)

	def test_purchase_invoice_change_naming_series(self):
		pi = frappe.copy_doc(self.globalTestRecords["Purchase Invoice"][1])
		pi.insert()
		pi.naming_series = "TEST-"

		self.assertRaises(frappe.CannotChangeConstantError, pi.save)

		pi = frappe.copy_doc(self.globalTestRecords["Purchase Invoice"][0])
		pi.insert()
		pi.load_from_db()

		self.assertTrue(pi.status, "Draft")
		pi.naming_series = "TEST-"

		self.assertRaises(frappe.CannotChangeConstantError, pi.save)

	def test_gl_entries_for_non_stock_items_with_perpetual_inventory(self):
		pi = make_purchase_invoice(
			item_code="_Test Non Stock Item",
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
		)

		self.assertTrue(pi.status, "Unpaid")

		gl_entries = frappe.db.sql(
			"""select account, debit, credit
			from `tabGL Entry` where voucher_type='Purchase Invoice' and voucher_no=%s
			order by account asc""",
			pi.name,
			as_dict=1,
		)
		self.assertTrue(gl_entries)

		expected_values = [
			["_Test Account Cost for Goods Sold - TCP1", 250.0, 0],
			["Creditors - TCP1", 0, 250],
		]

		for i, gle in enumerate(gl_entries):
			self.assertEqual(expected_values[i][0], gle.account)
			self.assertEqual(expected_values[i][1], gle.debit)
			self.assertEqual(expected_values[i][2], gle.credit)

	def test_purchase_invoice_calculation(self):
		pi = frappe.copy_doc(self.globalTestRecords["Purchase Invoice"][0])
		pi.insert()
		pi.load_from_db()

		expected_values = [
			["_Test Item Home Desktop 100", 90, 59],
			["_Test Item Home Desktop 200", 135, 177],
		]
		for i, item in enumerate(pi.get("items")):
			self.assertEqual(item.item_code, expected_values[i][0])
			self.assertEqual(item.item_tax_amount, expected_values[i][1])
			self.assertEqual(item.valuation_rate, expected_values[i][2])

		self.assertEqual(pi.base_net_total, 1250)

		# tax amounts
		expected_values = [
			["_Test Account Shipping Charges - _TC", 100, 1350],
			["_Test Account Customs Duty - _TC", 125, 1350],
			["_Test Account Excise Duty - _TC", 140, 1490],
			["_Test Account Education Cess - _TC", 2.8, 1492.8],
			["_Test Account S&H Education Cess - _TC", 1.4, 1494.2],
			["_Test Account CST - _TC", 29.88, 1524.08],
			["_Test Account VAT - _TC", 156.25, 1680.33],
			["_Test Account Discount - _TC", 168.03, 1512.30],
		]

		for i, tax in enumerate(pi.get("taxes")):
			self.assertEqual(tax.account_head, expected_values[i][0])
			self.assertEqual(tax.tax_amount, expected_values[i][1])
			self.assertEqual(tax.total, expected_values[i][2])

	@ERPNextTestSuite.change_settings("Accounts Settings", {"unlink_payment_on_cancellation_of_invoice": 1})
	def test_purchase_invoice_with_advance(self):
		jv = frappe.copy_doc(self.globalTestRecords["Journal Entry"][1])
		jv.insert()
		jv.submit()

		pi = frappe.copy_doc(self.globalTestRecords["Purchase Invoice"][0])
		pi.disable_rounded_total = 1
		pi.allocate_advances_automatically = 0
		pi.append(
			"advances",
			{
				"reference_type": "Journal Entry",
				"reference_name": jv.name,
				"reference_row": jv.get("accounts")[0].name,
				"advance_amount": 400,
				"allocated_amount": 300,
				"remarks": jv.remark,
			},
		)
		pi.insert()

		self.assertEqual(pi.outstanding_amount, 1212.30)

		pi.disable_rounded_total = 0
		pi.get("payment_schedule")[0].payment_amount = 1512.0
		pi.save()
		self.assertEqual(pi.outstanding_amount, 1212.0)

		pi.submit()
		pi.load_from_db()

		self.assertTrue(
			frappe.db.sql(
				"""select name from `tabJournal Entry Account`
			where reference_type='Purchase Invoice'
			and reference_name=%s and debit_in_account_currency=300""",
				pi.name,
			)
		)

		pi.cancel()

		self.assertFalse(
			frappe.db.sql(
				"""select name from `tabJournal Entry Account`
			where reference_type='Purchase Invoice' and reference_name=%s""",
				pi.name,
			)
		)

	def test_set_advances_needs_read_permission_on_advance_vouchers(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry

		payment_entry = create_payment_entry(paid_amount=500, save=True, submit=True)
		invoice = {
			"doctype": "Purchase Invoice",
			"company": "_Test Company",
			"supplier": "_Test Supplier",
			"grand_total": 0,
		}

		for role in ("Purchase User", "Auditor"):
			with self.set_user(create_user(f"advance-{frappe.scrub(role)}@example.com", role).name):
				self.assertRaises(frappe.PermissionError, frappe.get_doc(dict(invoice)).set_advances)

		with self.set_user(create_user("advance-accounts-user@example.com", "Accounts User").name):
			purchase_invoice = frappe.get_doc(dict(invoice))
			purchase_invoice.set_advances()

		self.assertIn(payment_entry.name, [row.reference_name for row in purchase_invoice.advances])

	def test_set_advances_rejects_credit_to_of_another_company(self):
		invoice = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": "_Test Company",
				"supplier": "_Test Supplier",
				"credit_to": "Creditors - TCP1",
				"grand_total": 0,
			}
		)

		with self.set_user(create_user("advance-accounts-user@example.com", "Accounts User").name):
			self.assertRaisesRegex(frappe.ValidationError, "does not belong to company", invoice.set_advances)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"unlink_payment_on_cancellation_of_invoice": 1})
	def test_invoice_with_advance_and_multi_payment_terms(self):
		jv = frappe.copy_doc(self.globalTestRecords["Journal Entry"][1])
		jv.insert()
		jv.submit()

		pi = frappe.copy_doc(self.globalTestRecords["Purchase Invoice"][0])
		pi.disable_rounded_total = 1
		pi.allocate_advances_automatically = 0
		pi.append(
			"advances",
			{
				"reference_type": "Journal Entry",
				"reference_name": jv.name,
				"reference_row": jv.get("accounts")[0].name,
				"advance_amount": 400,
				"allocated_amount": 300,
				"remarks": jv.remark,
			},
		)
		pi.insert()

		pi.update(
			{
				"payment_schedule": get_payment_terms(
					"_Test Payment Term Template", pi.posting_date, pi.grand_total, pi.base_grand_total
				)
			}
		)

		pi.save()
		pi.submit()
		self.assertEqual(pi.payment_schedule[0].payment_amount, 606.15)
		self.assertEqual(pi.payment_schedule[0].due_date, pi.posting_date)
		self.assertEqual(pi.payment_schedule[1].payment_amount, 606.15)
		self.assertEqual(pi.payment_schedule[1].due_date, add_days(pi.posting_date, 30))

		pi.load_from_db()

		self.assertTrue(
			frappe.db.sql(
				"select name from `tabJournal Entry Account` where reference_type='Purchase Invoice' and "
				"reference_name=%s and debit_in_account_currency=300",
				pi.name,
			)
		)

		self.assertEqual(pi.outstanding_amount, 1212.30)

		pi.cancel()

		self.assertFalse(
			frappe.db.sql(
				"select name from `tabJournal Entry Account` where reference_type='Purchase Invoice' and "
				"reference_name=%s",
				pi.name,
			)
		)

	def test_total_purchase_cost_for_project(self):
		project = make_project(
			{"project_name": f"_Test Project for Purchase {frappe.generate_hash(length=6)}"}
		)

		pi = make_purchase_invoice(
			item_code="_Test Non Stock Item",
			supplier="_Test Supplier USD",
			currency="USD",
			conversion_rate=60,
			project=project.name,
		)
		self.assertEqual(frappe.db.get_value("Project", project.name, "total_purchase_cost"), 15000)

		pi1 = make_purchase_invoice(item_code="_Test Non Stock Item", qty=10, project=project.name)
		self.assertEqual(frappe.db.get_value("Project", project.name, "total_purchase_cost"), 15500)

		pi1.reload()
		pi1.cancel()
		self.assertEqual(frappe.db.get_value("Project", project.name, "total_purchase_cost"), 15000)

		pi.reload()
		pi.cancel()
		self.assertEqual(frappe.db.get_value("Project", project.name, "total_purchase_cost"), 0)

	def test_return_purchase_invoice_with_perpetual_inventory(self):
		pi = make_purchase_invoice(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
		)

		return_pi = make_purchase_invoice(
			is_return=1,
			return_against=pi.name,
			qty=-2,
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
		)

		# check gl entries for return
		gl_entries = frappe.db.sql(
			"""select account, debit, credit
			from `tabGL Entry` where voucher_type=%s and voucher_no=%s
			order by account desc""",
			("Purchase Invoice", return_pi.name),
			as_dict=1,
		)

		self.assertTrue(gl_entries)

		expected_values = {
			"Creditors - TCP1": [100.0, 0.0],
			"Stock Received But Not Billed - TCP1": [0.0, 100.0],
		}

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account][0], gle.debit)
			self.assertEqual(expected_values[gle.account][1], gle.credit)

	def test_standalone_return_using_pi(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = self.make_item().name
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"

		make_stock_entry(item_code=item, target=warehouse, qty=50, rate=120)

		return_pi = make_purchase_invoice(
			is_return=1,
			item=item,
			qty=-10,
			update_stock=1,
			rate=100,
			company=company,
			warehouse=warehouse,
			cost_center="Main - TCP1",
		)

		# assert that stock consumption is with actual rate
		self.assertGLEs(
			return_pi,
			[{"credit": 1200, "debit": 0}],
			gle_filters={"account": "Stock In Hand - TCP1"},
		)

	def test_return_with_lcv(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		item = self.make_item().name
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		cost_center = "Main - TCP1"

		pi = make_purchase_invoice(
			item=item,
			company=company,
			warehouse=warehouse,
			cost_center=cost_center,
			update_stock=1,
			qty=10,
			rate=100,
		)

		# Create landed cost voucher - will increase valuation of received item by 10
		create_landed_cost_voucher("Purchase Invoice", pi.name, pi.company, charges=100)
		return_pi = make_return_doc(pi.doctype, pi.name)
		return_pi.save().submit()

		# assert that stock consumption is with actual in rate
		self.assertGLEs(
			return_pi,
			[{"credit": 1100, "debit": 0}],
			gle_filters={"account": "Stock In Hand - TCP1"},
		)

		# assert loss booked in COGS
		self.assertGLEs(
			return_pi,
			[{"credit": 0, "debit": 100}],
			gle_filters={"account": "Cost of Goods Sold - TCP1"},
		)

	def test_debit_note_reverses_only_the_valuation_charge_it_carried(self):
		pi = make_purchase_invoice(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			update_stock=1,
			qty=3,
			rate=100,
			do_not_save=True,
		)
		pi.append(
			"taxes",
			{
				"category": "Valuation and Total",
				"charge_type": "Actual",
				"account_head": "Expenses Included In Valuation - TCP1",
				"cost_center": "Main - TCP1",
				"description": "Freight",
				"tax_amount": 30,
			},
		)
		pi.insert().submit()

		return_pi = make_return_doc(pi.doctype, pi.name)
		return_pi.items[0].update({"qty": -1, "received_qty": -1})
		return_pi.submit()

		self.assertEqual(return_pi.taxes[0].tax_amount, -10)
		self.assertFalse(
			frappe.db.exists(
				"GL Entry",
				{"voucher_no": return_pi.name, "account": "Cost of Goods Sold - TCP1", "is_cancelled": 0},
			)
		)

	def test_multi_currency_gle(self):
		pi = make_purchase_invoice(
			supplier="_Test Supplier USD",
			credit_to="_Test Payable USD - _TC",
			currency="USD",
			conversion_rate=50,
		)

		gl_entries = frappe.db.sql(
			"""select account, account_currency, debit, credit,
			debit_in_account_currency, credit_in_account_currency
			from `tabGL Entry` where voucher_type='Purchase Invoice' and voucher_no=%s
			order by account asc""",
			pi.name,
			as_dict=1,
		)

		self.assertTrue(gl_entries)

		expected_values = {
			"_Test Payable USD - _TC": {
				"account_currency": "USD",
				"debit": 0,
				"debit_in_account_currency": 0,
				"credit": 12500,
				"credit_in_account_currency": 250,
			},
			"_Test Account Cost for Goods Sold - _TC": {
				"account_currency": "INR",
				"debit": 12500,
				"debit_in_account_currency": 12500,
				"credit": 0,
				"credit_in_account_currency": 0,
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

		# Check for valid currency
		pi1 = make_purchase_invoice(
			supplier="_Test Supplier USD", credit_to="_Test Payable USD - _TC", do_not_save=True
		)

		self.assertRaises(InvalidCurrency, pi1.save)

		# cancel
		pi.cancel()

		gle = frappe.db.sql(
			"""select name from `tabGL Entry`
			where voucher_type='Sales Invoice' and voucher_no=%s""",
			pi.name,
		)

		self.assertFalse(gle)

	def test_purchase_invoice_update_stock_gl_entry_with_perpetual_inventory(self):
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

		gl_entries = frappe.db.sql(
			"""select account, account_currency, debit, credit,
			debit_in_account_currency, credit_in_account_currency
			from `tabGL Entry` where voucher_type='Purchase Invoice' and voucher_no=%s
			order by account asc""",
			pi.name,
			as_dict=1,
		)

		self.assertTrue(gl_entries)
		stock_in_hand_account = get_inventory_account(pi.company, pi.get("items")[0].warehouse)

		expected_gl_entries = dict(
			(d[0], d) for d in [[pi.credit_to, 0.0, 250.0], [stock_in_hand_account, 250.0, 0.0]]
		)

		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gl_entries[gle.account][0], gle.account)
			self.assertEqual(expected_gl_entries[gle.account][1], gle.debit)
			self.assertEqual(expected_gl_entries[gle.account][2], gle.credit)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_is_paid_default_paid_amount_is_in_invoice_currency(self):
		# qty -1 is a standalone debit note, refunded in cash
		for currency, conversion_rate in (("INR", 1), ("USD", 83)):
			for qty in (1, -1):
				pi = make_purchase_invoice(
					currency=currency,
					conversion_rate=conversion_rate,
					qty=qty,
					rate=100,
					is_return=qty < 0,
					do_not_save=True,
				)
				pi.credit_to = "Creditors - _TC"
				pi.disable_rounded_total = 1
				pi.is_paid = 1
				pi.mode_of_payment = "Cash"
				pi.cash_bank_account = "Cash - _TC"
				pi.insert()

				self.assertEqual(pi.paid_amount, 100 * qty)
				self.assertEqual(pi.base_paid_amount, 100 * qty * conversion_rate)
				self.assertEqual(pi.outstanding_amount, 0)

				pi.submit()
				pi.reload()
				self.assertEqual(pi.outstanding_amount, 0)
				self.assertEqual(pi.status, "Paid" if qty > 0 else "Return")

	def test_purchase_invoice_for_is_paid_and_update_stock_gl_entry_with_perpetual_inventory(self):
		pi = make_purchase_invoice(
			update_stock=1,
			posting_date=frappe.utils.nowdate(),
			posting_time=frappe.utils.nowtime(),
			cash_bank_account="Cash - TCP1",
			is_paid=1,
			company="_Test Company with perpetual inventory",
			supplier_warehouse="Work In Progress - TCP1",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
		)

		gl_entries = frappe.db.sql(
			"""select account, account_currency, sum(debit) as debit,
				sum(credit) as credit, debit_in_account_currency, credit_in_account_currency
			from `tabGL Entry` where voucher_type='Purchase Invoice' and voucher_no=%s
			group by account, voucher_no order by account asc;""",
			pi.name,
			as_dict=1,
		)

		stock_in_hand_account = get_inventory_account(pi.company, pi.get("items")[0].warehouse)
		self.assertTrue(gl_entries)

		expected_gl_entries = dict(
			(d[0], d)
			for d in [
				[pi.credit_to, 250.0, 250.0],
				[stock_in_hand_account, 250.0, 0.0],
				["Cash - TCP1", 0.0, 250.0],
			]
		)

		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gl_entries[gle.account][0], gle.account)
			self.assertEqual(expected_gl_entries[gle.account][1], gle.debit)
			self.assertEqual(expected_gl_entries[gle.account][2], gle.credit)

	def test_auto_batch(self):
		item_code = frappe.db.get_value("Item", {"has_batch_no": 1, "create_new_batch": 1}, "name")

		if not item_code:
			doc = frappe.get_doc(
				{
					"doctype": "Item",
					"is_stock_item": 1,
					"item_code": "test batch item",
					"item_group": "Products",
					"has_batch_no": 1,
					"create_new_batch": 1,
				}
			).insert(ignore_permissions=True)
			item_code = doc.name

		pi = make_purchase_invoice(
			update_stock=1,
			posting_date=frappe.utils.nowdate(),
			posting_time=frappe.utils.nowtime(),
			item_code=item_code,
		)

		self.assertTrue(frappe.db.get_value("Batch", {"item": item_code, "reference_name": pi.name}))

	def test_update_stock_and_purchase_return(self):
		actual_qty_0 = get_qty_after_transaction()

		pi = make_purchase_invoice(
			update_stock=1, posting_date=frappe.utils.nowdate(), posting_time=frappe.utils.nowtime()
		)

		actual_qty_1 = get_qty_after_transaction()
		self.assertEqual(actual_qty_0 + 5, actual_qty_1)

		# return entry
		pi1 = make_purchase_invoice(is_return=1, return_against=pi.name, qty=-2, rate=50, update_stock=1)

		pi.load_from_db()
		self.assertTrue(pi.status, "Debit Note Issued")
		pi1.load_from_db()
		self.assertTrue(pi1.status, "Return")

		actual_qty_2 = get_qty_after_transaction()
		self.assertEqual(actual_qty_1 - 2, actual_qty_2)

		pi1.cancel()
		self.assertEqual(actual_qty_1, get_qty_after_transaction())

		pi.reload()
		pi.cancel()
		self.assertEqual(actual_qty_0, get_qty_after_transaction())

	def test_rejected_serial_no(self):
		pi = make_purchase_invoice(
			item_code="_Test Serialized Item With Series",
			received_qty=2,
			qty=1,
			rejected_qty=1,
			rate=500,
			update_stock=1,
			rejected_warehouse="_Test Rejected Warehouse - _TC",
			allow_zero_valuation_rate=1,
		)
		pi.load_from_db()

		serial_no = get_serial_nos_from_bundle(pi.get("items")[0].serial_and_batch_bundle)[0]
		rejected_serial_no = get_serial_nos_from_bundle(pi.get("items")[0].rejected_serial_and_batch_bundle)[
			0
		]

		self.assertEqual(
			frappe.db.get_value("Serial No", serial_no, "warehouse"),
			pi.get("items")[0].warehouse,
		)

		self.assertEqual(
			frappe.db.get_value("Serial No", rejected_serial_no, "warehouse"),
			pi.get("items")[0].rejected_warehouse,
		)

	def test_outstanding_amount_after_advance_jv_cancelation(self):
		jv = frappe.copy_doc(self.globalTestRecords["Journal Entry"][1])
		jv.accounts[0].is_advance = "Yes"
		jv.insert()
		jv.submit()

		pi = frappe.copy_doc(self.globalTestRecords["Purchase Invoice"][0])
		pi.append(
			"advances",
			{
				"reference_type": "Journal Entry",
				"reference_name": jv.name,
				"reference_row": jv.get("accounts")[0].name,
				"advance_amount": 400,
				"allocated_amount": 300,
				"remarks": jv.remark,
			},
		)
		pi.insert()
		pi.submit()
		pi.load_from_db()

		# check outstanding after advance allocation
		self.assertEqual(flt(pi.outstanding_amount), flt(pi.rounded_total - pi.total_advance))

		# added to avoid Document has been modified exception
		jv = frappe.get_doc("Journal Entry", jv.name)
		jv.cancel()

		pi.load_from_db()
		# check outstanding after advance cancellation
		self.assertEqual(flt(pi.outstanding_amount), flt(pi.rounded_total + pi.total_advance))

	def test_outstanding_amount_after_advance_payment_entry_cancelation(self):
		pe = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Pay",
				"party_type": "Supplier",
				"party": "_Test Supplier",
				"company": "_Test Company",
				"paid_from_account_currency": "INR",
				"paid_to_account_currency": "INR",
				"source_exchange_rate": 1,
				"target_exchange_rate": 1,
				"reference_no": "1",
				"reference_date": nowdate(),
				"received_amount": 300,
				"paid_amount": 300,
				"paid_from": "_Test Cash - _TC",
				"paid_to": "_Test Payable - _TC",
			}
		)
		pe.insert()
		pe.submit()

		pi = frappe.copy_doc(self.globalTestRecords["Purchase Invoice"][0])
		pi.is_pos = 0
		pi.append(
			"advances",
			{
				"doctype": "Purchase Invoice Advance",
				"reference_type": "Payment Entry",
				"reference_name": pe.name,
				"advance_amount": 300,
				"allocated_amount": 300,
				"remarks": pe.remarks,
			},
		)
		pi.insert()
		pi.submit()

		pi.load_from_db()

		# check outstanding after advance allocation
		self.assertEqual(flt(pi.outstanding_amount), flt(pi.rounded_total - pi.total_advance))

		# added to avoid Document has been modified exception
		pe = frappe.get_doc("Payment Entry", pe.name)
		pe.cancel()

		pi.load_from_db()
		# check outstanding after advance cancellation
		self.assertEqual(flt(pi.outstanding_amount), flt(pi.rounded_total + pi.total_advance))

	def test_purchase_invoice_with_shipping_rule(self):
		from erpnext.accounts.doctype.shipping_rule.test_shipping_rule import create_shipping_rule

		shipping_rule = create_shipping_rule(
			shipping_rule_type="Buying", shipping_rule_name="Shipping Rule - Purchase Invoice Test"
		)

		pi = frappe.copy_doc(self.globalTestRecords["Purchase Invoice"][0])

		pi.shipping_rule = shipping_rule.name
		pi.insert()
		pi.save()

		self.assertEqual(pi.net_total, 1250)

		self.assertEqual(pi.total_taxes_and_charges, 354.1)
		self.assertEqual(pi.grand_total, 1604.1)

	def test_make_pi_without_terms(self):
		pi = make_purchase_invoice(do_not_save=1)

		self.assertFalse(pi.get("payment_schedule"))

		pi.insert()

		self.assertTrue(pi.get("payment_schedule"))

	def test_duplicate_due_date_in_terms(self):
		pi = make_purchase_invoice(do_not_save=1)
		pi.append("payment_schedule", dict(due_date="2017-01-01", invoice_portion=50.00, payment_amount=50))
		pi.append("payment_schedule", dict(due_date="2017-01-01", invoice_portion=50.00, payment_amount=50))

		self.assertRaises(frappe.ValidationError, pi.insert)

	def test_standalone_return_updates_paid_invoice_status(self):
		invoice = make_purchase_invoice(qty=2, rate=100)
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
		self.assertEqual(invoice.status, "Debit Note Issued")
		self.assertEqual(invoice.outstanding_amount, 0)
		self.assertEqual(return_invoice.outstanding_amount, -invoice.grand_total)

		return_invoice.cancel()
		invoice.reload()
		self.assertEqual(invoice.status, "Paid")
		self.assertEqual(invoice.outstanding_amount, 0)

	def test_payment_term_outstanding_without_invoice_portion(self):
		pi = make_purchase_invoice(qty=1, rate=1000, do_not_save=1)
		pi.append("payment_schedule", dict(due_date=nowdate(), invoice_portion=0, payment_amount=1000))
		pi.insert()

		term = pi.payment_schedule[0]
		self.assertEqual(term.payment_amount, pi.grand_total)
		self.assertEqual(term.outstanding, term.payment_amount)
		self.assertEqual(term.base_outstanding, term.base_payment_amount)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"automatically_fetch_payment_terms": 1})
	def test_payment_term_outstanding_fetched_from_order_without_invoice_portion(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import (
			create_payment_terms_template,
		)

		create_payment_terms_template()
		po = create_purchase_order(qty=1, rate=1000, do_not_save=1)
		po.payment_terms_template = "Test Receivable Template"
		po.append("payment_schedule", dict(due_date=nowdate(), invoice_portion=0, payment_amount=1000))
		po.insert()
		po.submit()

		pi = make_pi_from_po(po.name)
		pi.insert()

		term = pi.payment_schedule[0]
		self.assertEqual(term.invoice_portion, 0)
		self.assertEqual(term.payment_amount, pi.grand_total)
		self.assertEqual(term.base_payment_amount, pi.base_grand_total)
		self.assertEqual(term.outstanding, term.payment_amount)
		self.assertEqual(term.base_outstanding, term.base_payment_amount)

	def test_debit_note(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import get_outstanding_amount

		pi = make_purchase_invoice(item_code="_Test Item", qty=(5 * -1), rate=500, is_return=1)
		pi.load_from_db()
		self.assertTrue(pi.status, "Return")

		outstanding_amount = get_outstanding_amount(
			pi.doctype, pi.name, "Creditors - _TC", pi.supplier, "Supplier"
		)

		self.assertEqual(pi.outstanding_amount, outstanding_amount)

		pe = get_payment_entry("Purchase Invoice", pi.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = pi.currency
		pe.paid_to_account_currency = pi.currency
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 1
		pe.paid_amount = pi.grand_total * -1
		pe.insert()
		pe.submit()

		pi_doc = frappe.get_doc("Purchase Invoice", pi.name)
		self.assertEqual(pi_doc.outstanding_amount, 0)

	def test_purchase_invoice_with_cost_center(self):
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center

		cost_center = "_Test Cost Center for BS Account - _TC"
		create_cost_center(cost_center_name="_Test Cost Center for BS Account", company="_Test Company")

		pi = make_purchase_invoice_against_cost_center(cost_center=cost_center, credit_to="Creditors - _TC")
		self.assertEqual(pi.cost_center, cost_center)

		expected_values = {
			"Creditors - _TC": {"cost_center": cost_center},
			"_Test Account Cost for Goods Sold - _TC": {"cost_center": cost_center},
		}

		gl_entries = frappe.db.sql(
			"""select account, cost_center, account_currency, debit, credit,
			debit_in_account_currency, credit_in_account_currency
			from `tabGL Entry` where voucher_type='Purchase Invoice' and voucher_no=%s
			order by account asc""",
			pi.name,
			as_dict=1,
		)

		self.assertTrue(gl_entries)

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account]["cost_center"], gle.cost_center)

	def test_purchase_invoice_without_cost_center(self):
		cost_center = "_Test Cost Center - _TC"
		pi = make_purchase_invoice(credit_to="Creditors - _TC")

		expected_values = {
			"Creditors - _TC": {"cost_center": None},
			"_Test Account Cost for Goods Sold - _TC": {"cost_center": cost_center},
		}

		gl_entries = frappe.db.sql(
			"""select account, cost_center, account_currency, debit, credit,
			debit_in_account_currency, credit_in_account_currency
			from `tabGL Entry` where voucher_type='Purchase Invoice' and voucher_no=%s
			order by account asc""",
			pi.name,
			as_dict=1,
		)

		self.assertTrue(gl_entries)

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account]["cost_center"], gle.cost_center)

	def test_purchase_invoice_with_project_link(self):
		project = make_project(
			{
				"project_name": "Purchase Invoice Project",
				"project_template_name": "Test Project Template",
				"start_date": "2020-01-01",
			}
		)
		item_project = make_project(
			{
				"project_name": "Purchase Invoice Item Project",
				"project_template_name": "Test Project Template",
				"start_date": "2019-06-01",
			}
		)

		pi = make_purchase_invoice(credit_to="Creditors - _TC", do_not_save=1)
		pi.items[0].project = item_project.name
		pi.project = project.name

		pi.submit()

		expected_values = {
			"Creditors - _TC": {"project": project.name},
			"_Test Account Cost for Goods Sold - _TC": {"project": item_project.name},
		}

		gl_entries = frappe.db.sql(
			"""select account, cost_center, project, account_currency, debit, credit,
			debit_in_account_currency, credit_in_account_currency
			from `tabGL Entry` where voucher_type='Purchase Invoice' and voucher_no=%s
			order by account asc""",
			pi.name,
			as_dict=1,
		)

		self.assertTrue(gl_entries)

		for gle in gl_entries:
			self.assertEqual(expected_values[gle.account]["project"], gle.project)

	def test_deferred_expense_via_journal_entry(self):
		deferred_account = create_account(
			account_name="Deferred Expense", parent_account="Current Assets - _TC", company="_Test Company"
		)

		acc_settings = frappe.get_doc("Accounts Settings", "Accounts Settings")
		acc_settings.book_deferred_entries_via_journal_entry = 1
		acc_settings.submit_journal_entries = 1
		acc_settings.save()

		item = create_item("_Test Item for Deferred Accounting", is_purchase_item=True)
		item.enable_deferred_expense = 1
		item.item_defaults[0].deferred_expense_account = deferred_account
		item.save()

		pi = make_purchase_invoice(item=item.name, qty=1, rate=100, do_not_save=True)
		pi.set_posting_time = 1
		pi.posting_date = "2019-01-10"
		pi.items[0].enable_deferred_expense = 1
		pi.items[0].service_start_date = "2019-01-10"
		pi.items[0].service_end_date = "2019-03-15"
		pi.items[0].deferred_expense_account = deferred_account
		pi.save()
		pi.submit()

		pda1 = frappe.get_doc(
			doctype="Process Deferred Accounting",
			posting_date=nowdate(),
			start_date="2019-01-01",
			end_date="2019-03-31",
			type="Expense",
			company="_Test Company",
		)

		pda1.insert()
		pda1.submit()

		expected_gle = [
			["_Test Account Cost for Goods Sold - _TC", 0.0, 33.85, "2019-01-31"],
			[deferred_account, 33.85, 0.0, "2019-01-31"],
			["_Test Account Cost for Goods Sold - _TC", 0.0, 43.08, "2019-02-28"],
			[deferred_account, 43.08, 0.0, "2019-02-28"],
			["_Test Account Cost for Goods Sold - _TC", 0.0, 23.07, "2019-03-15"],
			[deferred_account, 23.07, 0.0, "2019-03-15"],
		]

		gl_entries = gl_entries = frappe.db.sql(
			"""select account, debit, credit, posting_date
			from `tabGL Entry`
			where voucher_type='Journal Entry' and voucher_detail_no=%s and posting_date <= %s
			order by posting_date asc, account asc""",
			(pi.items[0].name, pi.posting_date),
			as_dict=1,
		)

		for i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gle[i][0], gle.account)
			self.assertEqual(expected_gle[i][1], gle.credit)
			self.assertEqual(expected_gle[i][2], gle.debit)
			self.assertEqual(getdate(expected_gle[i][3]), gle.posting_date)

		acc_settings = frappe.get_doc("Accounts Settings", "Accounts Settings")
		acc_settings.book_deferred_entries_via_journal_entry = 0
		acc_settings.submit_journal_entriessubmit_journal_entries = 0
		acc_settings.save()

	@ERPNextTestSuite.change_settings("Accounts Settings", {"unlink_payment_on_cancellation_of_invoice": 1})
	def test_gain_loss_with_advance_entry(self):
		unlink_enabled = frappe.db.get_single_value(
			"Accounts Settings", "unlink_payment_on_cancellation_of_invoice"
		)

		frappe.db.set_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice", 1)

		original_account = frappe.db.get_value("Company", "_Test Company", "exchange_gain_loss_account")
		frappe.db.set_value(
			"Company", "_Test Company", "exchange_gain_loss_account", "Exchange Gain/Loss - _TC"
		)

		pay = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"company": "_Test Company",
				"payment_type": "Pay",
				"party_type": "Supplier",
				"party": "_Test Supplier USD",
				"paid_to": "_Test Payable USD - _TC",
				"paid_from": "Cash - _TC",
				"paid_amount": 70000,
				"target_exchange_rate": 70,
				"received_amount": 1000,
			}
		)
		pay.insert()
		pay.submit()

		pi = make_purchase_invoice(
			supplier="_Test Supplier USD",
			currency="USD",
			conversion_rate=75,
			rate=500,
			do_not_save=1,
			qty=1,
		)
		pi.cost_center = "_Test Cost Center - _TC"
		pi.advances = []
		pi.append(
			"advances",
			{
				"reference_type": "Payment Entry",
				"reference_name": pay.name,
				"advance_amount": 1000,
				"remarks": pay.remarks,
				"allocated_amount": 500,
				"ref_exchange_rate": 70,
			},
		)
		pi.save()
		pi.submit()

		creditors_account = pi.credit_to

		expected_gle = [
			["_Test Account Cost for Goods Sold - _TC", 37500.0],
			["_Test Payable USD - _TC", -37500.0],
		]

		gl_entries = frappe.db.sql(
			"""
			select account, sum(debit - credit) as balance from `tabGL Entry`
			where voucher_no=%s
			group by account
			order by account asc""",
			(pi.name),
			as_dict=1,
		)

		for i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gle[i][0], gle.account)
			self.assertEqual(expected_gle[i][1], gle.balance)

		pi.reload()
		self.assertEqual(pi.outstanding_amount, 0)

		total_debit_amount = frappe.db.get_all(
			"Journal Entry Account",
			{"account": creditors_account, "docstatus": 1, "reference_name": pi.name},
			[{"SUM": "debit", "as": "amount"}],
			group_by="reference_name",
		)[0].amount
		self.assertEqual(flt(total_debit_amount, 2), 2500)
		jea_parent = frappe.db.get_all(
			"Journal Entry Account",
			filters={
				"account": creditors_account,
				"docstatus": 1,
				"reference_name": pi.name,
				"debit": 2500,
				"debit_in_account_currency": 0,
			},
			fields=["parent"],
		)[0]
		self.assertEqual(
			frappe.db.get_value("Journal Entry", jea_parent.parent, "voucher_type"), "Exchange Gain Or Loss"
		)

		pi_2 = make_purchase_invoice(
			supplier="_Test Supplier USD",
			currency="USD",
			conversion_rate=73,
			rate=500,
			do_not_save=1,
			qty=1,
		)
		pi_2.cost_center = "_Test Cost Center - _TC"
		pi_2.advances = []
		pi_2.append(
			"advances",
			{
				"reference_type": "Payment Entry",
				"reference_name": pay.name,
				"advance_amount": 500,
				"remarks": pay.remarks,
				"allocated_amount": 500,
				"ref_exchange_rate": 70,
			},
		)
		pi_2.save()
		pi_2.submit()

		pi_2.reload()
		self.assertEqual(pi_2.outstanding_amount, 0)

		expected_gle = [
			["_Test Account Cost for Goods Sold - _TC", 36500.0],
			["_Test Payable USD - _TC", -36500.0],
		]

		gl_entries = frappe.db.sql(
			"""
			select account, sum(debit - credit) as balance from `tabGL Entry`
			where voucher_no=%s
			group by account order by account asc""",
			(pi_2.name),
			as_dict=1,
		)

		for i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gle[i][0], gle.account)
			self.assertEqual(expected_gle[i][1], gle.balance)

		expected_gle = [["_Test Payable USD - _TC", 70000.0], ["Cash - _TC", -70000.0]]

		gl_entries = frappe.db.sql(
			"""
			select account, sum(debit - credit) as balance from `tabGL Entry`
			where voucher_no=%s and is_cancelled=0
			group by account order by account asc""",
			(pay.name),
			as_dict=1,
		)

		for i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gle[i][0], gle.account)
			self.assertEqual(expected_gle[i][1], gle.balance)

		total_debit_amount = frappe.db.get_all(
			"Journal Entry Account",
			{"account": creditors_account, "docstatus": 1, "reference_name": pi_2.name},
			[{"SUM": "debit", "as": "amount"}],
			group_by="reference_name",
		)[0].amount
		self.assertEqual(flt(total_debit_amount, 2), 1500)
		jea_parent_2 = frappe.db.get_all(
			"Journal Entry Account",
			filters={
				"account": creditors_account,
				"docstatus": 1,
				"reference_name": pi_2.name,
				"debit": 1500,
				"debit_in_account_currency": 0,
			},
			fields=["parent"],
		)[0]
		self.assertEqual(
			frappe.db.get_value("Journal Entry", jea_parent_2.parent, "voucher_type"),
			"Exchange Gain Or Loss",
		)

		pi.reload()
		pi.cancel()

		self.assertEqual(frappe.db.get_value("Journal Entry", jea_parent.parent, "docstatus"), 2)

		pi_2.reload()
		pi_2.cancel()

		self.assertEqual(frappe.db.get_value("Journal Entry", jea_parent_2.parent, "docstatus"), 2)

		pay.reload()
		pay.cancel()

		frappe.db.set_single_value(
			"Accounts Settings", "unlink_payment_on_cancellation_of_invoice", unlink_enabled
		)
		frappe.db.set_value("Company", "_Test Company", "exchange_gain_loss_account", original_account)

	def test_stock_adjustment_account_fallbacks_when_default_expense_account_unset(self):
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import PurchaseInvoice

		class StockAdjustmentInvoice:
			company = "_Test Company"
			conversion_rate = 1
			update_stock = 1
			is_internal_supplier = 0
			return_against = None
			project = None
			get_transit_stock_value = PurchaseInvoice.get_transit_stock_value
			get_stock_variance_account = PurchaseInvoice.get_stock_variance_account

			def __init__(self, is_return, defaults):
				self.is_return = is_return
				self.defaults = defaults

			def get(self, fieldname):
				return None

			def get_company_default(self, fieldname, ignore_validation=False):
				return self.defaults.get(fieldname)

			def get_gl_dict(self, args, *unused_args, **unused_kwargs):
				return frappe._dict(args)

		def make_invoice(is_return, defaults):
			return StockAdjustmentInvoice(is_return, defaults)

		def make_item(is_fixed_asset=0, expense_account="Item Expense - _TC"):
			return frappe._dict(
				{
					"name": "row-1",
					"warehouse": "Stores - _TC",
					"valuation_rate": 10,
					"qty": 10,
					"conversion_factor": 1,
					"base_net_amount": 100,
					"item_tax_amount": 0,
					"landed_cost_voucher_amount": 0,
					"sales_incoming_rate": 0,
					"is_fixed_asset": is_fixed_asset,
					"expense_account": expense_account,
					"cost_center": "Main - _TC",
					"project": None,
					"precision": lambda fieldname: 2,
				}
			)

		defaults = {
			"default_expense_account": None,
			"stock_received_but_not_billed": "Stock Received But Not Billed - _TC",
			"asset_received_but_not_billed": "Asset Received But Not Billed - _TC",
		}
		test_cases = (
			(
				"company default expense",
				0,
				make_item(),
				{**defaults, "default_expense_account": "Default Expense - _TC"},
				"Default Expense - _TC",
			),
			("stock rbnb", 0, make_item(), defaults, "Stock Received But Not Billed - _TC"),
			(
				"asset rbnb",
				0,
				make_item(is_fixed_asset=1),
				defaults,
				"Asset Received But Not Billed - _TC",
			),
			("return item expense", 1, make_item(), defaults, "Item Expense - _TC"),
			(
				"return without item expense",
				1,
				make_item(expense_account=None),
				defaults,
				"Stock Received But Not Billed - _TC",
			),
		)

		for label, is_return, item, company_defaults, expected_account in test_cases:
			with self.subTest(label=label):
				invoice = make_invoice(is_return, company_defaults)
				gl_entries = []
				PurchaseInvoice.make_stock_adjustment_entry(
					invoice, gl_entries, item, {(item.name, item.warehouse): 90}, "INR"
				)

				self.assertEqual(gl_entries[0].account, expected_account)
				self.assertEqual(gl_entries[0].debit, 10)
				self.assertEqual(gl_entries[0].debit_in_transaction_currency, 10)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"unlink_payment_on_cancellation_of_invoice": 1})
	def test_purchase_invoice_advance_taxes(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		frappe.db.set_single_value("Accounts Settings", "merge_similar_account_heads", 1)

		company = "_Test Company"

		tds_account_args = {
			"doctype": "Account",
			"account_name": "TDS Payable",
			"account_type": "Tax",
			"parent_account": frappe.db.get_value(
				"Account", {"account_name": "Duties and Taxes", "company": company}
			),
			"company": company,
		}

		tds_account = create_account(**tds_account_args)
		tax_withholding_category = "Test TDS - 194 - Dividends - Individual"

		# Update tax withholding category with current fiscal year and rate details
		create_tax_witholding_category(tax_withholding_category, company, tds_account)

		# create a new supplier to test
		supplier = create_supplier(
			supplier_name="_Test TDS Advance Supplier",
			tax_withholding_category=tax_withholding_category,
		)

		# Create Purchase Order with TDS applied
		po = create_purchase_order(
			do_not_save=1,
			supplier=supplier.name,
			rate=3000,
			item="_Test Non Stock Item",
			posting_date="2021-09-15",
		)
		po.save()
		po.submit()

		# Create Payment Entry Against the order
		payment_entry = get_payment_entry(dt="Purchase Order", dn=po.name)
		payment_entry.paid_from = "Cash - _TC"
		payment_entry.apply_tds = 1
		payment_entry.tax_withholding_category = tax_withholding_category
		payment_entry.save()
		payment_entry.submit()

		# Check GLE for Payment Entry
		expected_gle = [
			["Cash - _TC", 0, 27000],
			["Creditors - _TC", 30000, 0],
			[tds_account, 0, 3000],
		]

		gl_entries = frappe.db.sql(
			"""select account, debit, credit
			from `tabGL Entry`
			where voucher_type='Payment Entry' and voucher_no=%s
			order by account asc""",
			(payment_entry.name),
			as_dict=1,
		)

		for i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gle[i][0], gle.account)
			self.assertEqual(expected_gle[i][1], gle.debit)
			self.assertEqual(expected_gle[i][2], gle.credit)

		# Create Purchase Invoice against Purchase Order
		purchase_invoice = get_mapped_purchase_invoice(po.name)
		purchase_invoice.allocate_advances_automatically = 1
		purchase_invoice.items[0].item_code = "_Test Non Stock Item"
		purchase_invoice.items[0].expense_account = "_Test Account Cost for Goods Sold - _TC"
		purchase_invoice.save()
		purchase_invoice.submit()

		# Check GLE for Purchase Invoice
		# Zero net effect on final TDS payable on invoice
		expected_gle = [["_Test Account Cost for Goods Sold - _TC", 30000], ["Creditors - _TC", -30000]]

		gl_entries = frappe.db.sql(
			"""select account, sum(debit - credit) as amount
			from `tabGL Entry`
			where voucher_type='Purchase Invoice' and voucher_no=%s
			group by account
			order by account asc""",
			(purchase_invoice.name),
			as_dict=1,
		)

		for i, gle in enumerate(gl_entries):
			self.assertEqual(expected_gle[i][0], gle.account)
			self.assertEqual(expected_gle[i][1], gle.amount)

		payment_entry.load_from_db()
		tax_allocated = sum(
			[
				entry.withholding_amount
				for entry in payment_entry.get("tax_withholding_entries", [])
				if entry.taxable_name
			]
		)
		self.assertEqual(tax_allocated, 3000)

		purchase_invoice.cancel()

		payment_entry.load_from_db()
		tax_allocated = sum(
			[
				entry.withholding_amount
				for entry in payment_entry.get("tax_withholding_entries", [])
				if entry.taxable_name
			]
		)
		self.assertEqual(tax_allocated, 0)

	def test_purchase_gl_with_tax_withholding_tax(self):
		company = "_Test Company"

		tds_account_args = {
			"doctype": "Account",
			"account_name": "TDS Payable",
			"account_type": "Tax",
			"parent_account": frappe.db.get_value(
				"Account", {"account_name": "Duties and Taxes", "company": company}
			),
			"company": company,
		}

		tds_account = create_account(**tds_account_args)
		tax_withholding_category = "Test TDS - 194 - Dividends - Individual"

		# Update tax withholding category with current fiscal year and rate details
		create_tax_witholding_category(tax_withholding_category, company, tds_account)

		# create a new supplier to test
		supplier = create_supplier(
			supplier_name="_Test TDS Advance Supplier",
			tax_withholding_category=tax_withholding_category,
		)

		pi = make_purchase_invoice(
			supplier=supplier.name,
			rate=3000,
			qty=1,
			item="_Test Non Stock Item",
			do_not_submit=1,
		)
		pi.apply_tds = 1
		pi.save()
		pi.submit()

		self.assertEqual(pi.taxes[0].tax_amount, 300)
		self.assertEqual(pi.taxes[0].account_head, tds_account)

		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": pi.name, "voucher_type": "Purchase Invoice", "account": "Creditors - _TC"},
			fields=["account", "against", "debit", "credit"],
		)

		for gle in gl_entries:
			if gle.debit:
				# GL Entry with TDS Amount
				self.assertEqual(gle.against, tds_account)
				self.assertEqual(gle.debit, 300)
			else:
				# GL Entry with Purchase Invoice Amount
				self.assertEqual(gle.credit, 3000)

	def test_provisional_accounting_entry(self):
		setup_provisional_accounting()

		pr = make_purchase_receipt(item_code="_Test Non Stock Item", posting_date=add_days(nowdate(), -2))

		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.set_posting_time = 1
		pi.posting_date = add_days(pr.posting_date, 1)
		pi.items[0].expense_account = "Cost of Goods Sold - _TC"
		pi.save()
		pi.submit()

		self.assertEqual(pr.items[0].provisional_expense_account, "Provision Account - _TC")

		# Check GLE for Purchase Invoice
		expected_gle = [
			["_Test Account Cost for Goods Sold - _TC", 0, 250, pi.posting_date],
			["Cost of Goods Sold - _TC", 250, 0, add_days(pr.posting_date, 1)],
			["Creditors - _TC", 0, 250, add_days(pr.posting_date, 1)],
			["Provision Account - _TC", 250, 0, pi.posting_date],
		]

		check_gl_entries(self, pi.name, expected_gle, pi.posting_date)

		expected_gle_for_purchase_receipt = [
			["_Test Account Cost for Goods Sold - _TC", 250, 0, pr.posting_date],
			["Provision Account - _TC", 0, 250, pr.posting_date],
		]

		check_gl_entries(
			self, pr.name, expected_gle_for_purchase_receipt, pr.posting_date, voucher_type="Purchase Receipt"
		)

		# Cancel purchase invoice to check reverse provisional entry cancellation
		pi.cancel()

		expected_gle_for_purchase_receipt_post_pi_cancel = [
			["_Test Account Cost for Goods Sold - _TC", 250, 0, pi.posting_date],
			["Provision Account - _TC", 0, 250, pi.posting_date],
		]

		check_gl_entries(
			self,
			pr.name,
			expected_gle_for_purchase_receipt_post_pi_cancel,
			pi.posting_date,
			voucher_type="Purchase Receipt",
		)

		toggle_provisional_accounting_setting()

	def test_provisional_accounting_entry_for_over_billing(self):
		setup_provisional_accounting()

		# Configure Buying Settings to allow rate change
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)

		# Configure Accounts Settings to allow 300% over billing
		frappe.db.set_single_value("Accounts Settings", "over_billing_allowance", 300)

		# Create PR: rate = 1000, qty = 5
		pr = make_purchase_receipt(
			item_code="_Test Non Stock Item", rate=1000, posting_date=add_days(nowdate(), -2)
		)

		# Overbill PR: rate = 2000, qty = 10
		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.set_posting_time = 1
		pi.posting_date = add_days(pr.posting_date, 1)
		pi.items[0].qty = 10
		pi.items[0].rate = 2000
		pi.items[0].expense_account = "Cost of Goods Sold - _TC"
		pi.save()
		pi.submit()

		expected_gle = [
			["_Test Account Cost for Goods Sold - _TC", 0, 5000, pi.posting_date],
			["Cost of Goods Sold - _TC", 20000, 0, add_days(pr.posting_date, 1)],
			["Creditors - _TC", 0, 20000, add_days(pr.posting_date, 1)],
			["Provision Account - _TC", 5000, 0, pi.posting_date],
		]

		check_gl_entries(self, pi.name, expected_gle, pi.posting_date)

		expected_gle_for_purchase_receipt = [
			["_Test Account Cost for Goods Sold - _TC", 5000, 0, pr.posting_date],
			["Provision Account - _TC", 0, 5000, pr.posting_date],
		]

		check_gl_entries(
			self, pr.name, expected_gle_for_purchase_receipt, pr.posting_date, voucher_type="Purchase Receipt"
		)

		# Cancel purchase invoice to check reverse provisional entry cancellation
		pi.cancel()

		expected_gle_for_purchase_receipt_post_pi_cancel = [
			["_Test Account Cost for Goods Sold - _TC", 5000, 0, pi.posting_date],
			["Provision Account - _TC", 0, 5000, pi.posting_date],
		]

		check_gl_entries(
			self,
			pr.name,
			expected_gle_for_purchase_receipt_post_pi_cancel,
			pi.posting_date,
			voucher_type="Purchase Receipt",
		)

		toggle_provisional_accounting_setting()

	def test_provisional_accounting_entry_for_partial_billing(self):
		setup_provisional_accounting()

		# Configure Buying Settings to allow rate change
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)

		# Create PR: rate = 1000, qty = 5
		pr = make_purchase_receipt(
			item_code="_Test Non Stock Item", rate=1000, posting_date=add_days(nowdate(), -2)
		)

		# Partially bill PR: rate = 500, qty = 2
		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.set_posting_time = 1
		pi.posting_date = add_days(pr.posting_date, -1)
		pi.items[0].qty = 2
		pi.items[0].rate = 500
		pi.items[0].expense_account = "Cost of Goods Sold - _TC"
		pi.save()
		pi.submit()

		expected_gle = [
			["_Test Account Cost for Goods Sold - _TC", 0, 2000, pi.posting_date],
			["Cost of Goods Sold - _TC", 1000, 0, add_days(pr.posting_date, -1)],
			["Creditors - _TC", 0, 1000, add_days(pr.posting_date, -1)],
			["Provision Account - _TC", 2000, 0, pi.posting_date],
		]

		check_gl_entries(self, pi.name, expected_gle, pi.posting_date)

		expected_gle_for_purchase_receipt = [
			["_Test Account Cost for Goods Sold - _TC", 5000, 0, pr.posting_date],
			["Provision Account - _TC", 0, 5000, pr.posting_date],
		]

		check_gl_entries(
			self, pr.name, expected_gle_for_purchase_receipt, pr.posting_date, voucher_type="Purchase Receipt"
		)

		toggle_provisional_accounting_setting()

	def test_provisional_accounting_entry_multi_currency(self):
		setup_provisional_accounting()

		pr = make_purchase_receipt(
			item_code="_Test Non Stock Item",
			posting_date=add_days(nowdate(), -2),
			qty=1000,
			rate=111.11,
			currency="USD",
			do_not_save=1,
			supplier="_Test Supplier USD",
		)
		pr.conversion_rate = 0.014783000
		pr.save()
		pr.submit()

		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.set_posting_time = 1
		pi.posting_date = add_days(pr.posting_date, 1)
		pi.items[0].expense_account = "Cost of Goods Sold - _TC"
		pi.save()
		pi.submit()

		self.assertEqual(pr.items[0].provisional_expense_account, "Provision Account - _TC")

		# Check GLE for Purchase Invoice
		expected_gle = [
			["_Test Account Cost for Goods Sold - _TC", 0, 1642.54, pi.posting_date],
			["_Test Payable USD - _TC", 0, 1642.54, add_days(pr.posting_date, 1)],
			["Cost of Goods Sold - _TC", 1642.54, 0, add_days(pr.posting_date, 1)],
			["Provision Account - _TC", 1642.54, 0, pi.posting_date],
		]

		check_gl_entries(self, pi.name, expected_gle, pi.posting_date)

		expected_gle_for_purchase_receipt = [
			["_Test Account Cost for Goods Sold - _TC", 1642.54, 0, pr.posting_date],
			["Provision Account - _TC", 0, 1642.54, pr.posting_date],
		]
		check_gl_entries(
			self, pr.name, expected_gle_for_purchase_receipt, pr.posting_date, voucher_type="Purchase Receipt"
		)

		# Cancel purchase invoice to check reverse provisional entry cancellation
		pi.cancel()

		expected_gle_for_purchase_receipt_post_pi_cancel = [
			["_Test Account Cost for Goods Sold - _TC", 1642.54, 0, pi.posting_date],
			["Provision Account - _TC", 0, 1642.54, pi.posting_date],
		]

		check_gl_entries(
			self,
			pr.name,
			expected_gle_for_purchase_receipt_post_pi_cancel,
			pi.posting_date,
			voucher_type="Purchase Receipt",
		)

		toggle_provisional_accounting_setting()

	def test_adjust_incoming_rate(self):
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 1)

		# Cost of Item is zero in Purchase Receipt
		pr = make_purchase_receipt(qty=1, rate=0)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 0)

		pi = create_purchase_invoice_from_receipt(pr.name)
		for row in pi.items:
			row.rate = 150

		pi.save()
		pi.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 150)

		# Increase the cost of the item

		pr = make_purchase_receipt(qty=1, rate=100)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 100)

		pi = create_purchase_invoice_from_receipt(pr.name)
		for row in pi.items:
			row.rate = 150

		pi.save()
		pi.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 150)

		# Reduce the cost of the item

		pr = make_purchase_receipt(qty=1, rate=100)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 100)

		pi = create_purchase_invoice_from_receipt(pr.name)
		for row in pi.items:
			row.rate = 50

		pi.save()
		pi.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 50)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 0)

		# Don't adjust incoming rate

		pr = make_purchase_receipt(qty=1, rate=100)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 100)

		pi = create_purchase_invoice_from_receipt(pr.name)
		for row in pi.items:
			row.rate = 50

		pi.save()
		pi.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 100)

		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 1)

	def test_adjust_incoming_rate_for_rejected_item(self):
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 1)

		# Cost of Item is zero in Purchase Receipt
		pr = make_purchase_receipt(qty=1, rejected_qty=1, rate=0)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 0)

		pi = create_purchase_invoice_from_receipt(pr.name)
		for row in pi.items:
			row.qty = 1
			row.rate = 150

		pi.save()
		pi.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name, "warehouse": pi.items[0].warehouse},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 150)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": pr.name,
				"warehouse": pi.items[0].rejected_warehouse,
			},
			"stock_value_difference",
		)

		self.assertFalse(stock_value_difference)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 0)

		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 1)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_adjust_incoming_rate_keeps_discounted_pr_value(self):
		pr = make_purchase_receipt(qty=10, rate=100, do_not_submit=True)
		pr.apply_discount_on = "Net Total"
		pr.additional_discount_percentage = 10
		pr.submit()

		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.submit()
		pr.reload()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": pr.name, "is_cancelled": 0}, "stock_value_difference"
		)
		self.assertEqual(pr.items[0].amount_difference_with_purchase_invoice, 0)
		self.assertEqual(stock_value_difference, 900)

	def test_item_less_defaults(self):
		pi = frappe.new_doc("Purchase Invoice")
		pi.supplier = "_Test Supplier"
		pi.company = "_Test Company"
		pi.append(
			"items",
			{
				"item_name": "Opening item",
				"qty": 1,
				"uom": "Tonne",
				"stock_uom": "Kg",
				"rate": 1000,
				"expense_account": "Stock Received But Not Billed - _TC",
			},
		)

		pi.save()
		self.assertEqual(pi.items[0].conversion_factor, 1000)

	def test_batch_expiry_for_purchase_invoice(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		item = self.make_item(
			"_Test Batch Item For Return Check",
			{
				"is_purchase_item": 1,
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBIRC.#####",
			},
		)

		pi = make_purchase_invoice(
			qty=1,
			item_code=item.name,
			update_stock=True,
		)

		pi.load_from_db()
		batch_no = get_batch_from_bundle(pi.items[0].serial_and_batch_bundle)
		self.assertTrue(batch_no)

		frappe.db.set_value("Batch", batch_no, "expiry_date", add_days(nowdate(), -1))

		return_pi = make_return_doc(pi.doctype, pi.name)
		return_pi.save().submit()

		self.assertTrue(return_pi.docstatus == 1)

	def test_advance_entries_as_asset(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry

		account = create_account(
			parent_account="Current Assets - _TC",
			account_name="Advances Paid",
			company="_Test Company",
			account_type="Receivable",
		)

		set_advance_flag(company="_Test Company", flag=1, default_account=account)

		pe = create_payment_entry(
			company="_Test Company",
			payment_type="Pay",
			party_type="Supplier",
			party="_Test Supplier",
			paid_from="Cash - _TC",
			paid_to="Creditors - _TC",
			paid_amount=500,
		)
		pe.save()  # save trigger is needed for set_liability_account() to be executed
		pe.submit()

		pi = make_purchase_invoice(
			company="_Test Company",
			do_not_save=True,
			do_not_submit=True,
			rate=1000,
			price_list_rate=1000,
			qty=1,
		)
		pi.base_grand_total = 1000
		pi.grand_total = 1000
		pi.set_advances()
		for advance in pi.advances:
			advance.allocated_amount = 500 if advance.reference_name == pe.name else 0
		pi.save()
		pi.submit()

		self.assertEqual(pi.advances[0].allocated_amount, 500)

		# Check GL Entry against payment doctype
		expected_gle = [
			["Advances Paid - _TC", 500.0, 0.0, nowdate()],
			["Advances Paid - _TC", 0.0, 500.0, nowdate()],
			["Cash - _TC", 0.0, 500, nowdate()],
			["Creditors - _TC", 500, 0.0, nowdate()],
		]

		check_gl_entries(self, pe.name, expected_gle, nowdate(), voucher_type="Payment Entry")

		pi.load_from_db()
		self.assertEqual(pi.outstanding_amount, 500)

		set_advance_flag(company="_Test Company", flag=0, default_account="")

	def test_auto_allocated_advance_leaves_room_for_write_off(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry

		supplier = create_supplier().name
		create_payment_entry(party=supplier, paid_amount=100, save=True, submit=True)

		pi = make_purchase_invoice(supplier=supplier, rate=100, qty=1, do_not_save=True)
		pi.disable_rounded_total = 1
		pi.write_off_amount = 10
		pi.write_off_account = "_Test Write Off - _TC"
		pi.write_off_cost_center = "_Test Cost Center - _TC"
		pi.allocate_advances_automatically = 1
		pi.save()
		pi.submit()

		self.assertEqual(pi.total_advance, 90)
		self.assertEqual(pi.outstanding_amount, 0)

	def test_gl_entries_for_standalone_debit_note(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item_code = make_item(properties={"is_stock_item": 1}).name
		make_purchase_invoice(item_code=item_code, qty=5, rate=500, update_stock=True)

		returned_inv = make_purchase_invoice(
			item_code=item_code, qty=-5, rate=5, update_stock=True, is_return=True
		)

		# override the rate with valuation rate
		sle = frappe.get_all(
			"Stock Ledger Entry",
			fields=["stock_value_difference", "actual_qty"],
			filters={"voucher_no": returned_inv.name},
		)[0]

		rate = flt(sle.stock_value_difference) / flt(sle.actual_qty)
		self.assertAlmostEqual(rate, 500)

	def test_standalone_debit_note_rate_is_in_the_row_uom(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(
			properties={
				"is_stock_item": 1,
				"valuation_method": "FIFO",
				"uoms": [{"uom": "Box", "conversion_factor": 12}],
				"purchase_uom": "Box",
			}
		)
		make_purchase_invoice(item_code=item.name, qty=6, rate=100, uom=item.stock_uom, update_stock=True)
		make_purchase_invoice(item_code=item.name, qty=18, rate=200, uom=item.stock_uom, update_stock=True)

		# a Box takes 6 at 100 and 6 at 200; a missing factor comes from the item
		for uom, conversion_factor, stock_uom, rate in (
			("Box", 12, item.stock_uom, 1800),
			("Box", 0, item.stock_uom, 1800),
			(item.stock_uom, 1, item.stock_uom, 100),
			(item.stock_uom, 12, item.stock_uom, 100),  # a stale factor on the stock UOM is reset
			("Box", 12, "Box", 1800),  # the stock UOM comes from the item, not the row
			(None, 0, item.stock_uom, 1800),  # a missing UOM is the item's purchase UOM
			(None, 1, item.stock_uom, 1800),  # with its own factor, not the one sent without a UOM
		):
			returned_inv = make_purchase_invoice(
				item_code=item.name,
				qty=-1,
				uom=stock_uom,
				update_stock=True,
				is_return=True,
				do_not_save=True,
			)
			returned_inv.items[0].update({"uom": uom, "conversion_factor": conversion_factor, "rate": 0})
			returned_inv.insert()
			self.assertEqual(returned_inv.items[0].rate, rate)

		self.assertEqual(returned_inv.items[0].stock_qty, -12)

	def test_standalone_debit_note_rate_rounding_to_zero_is_rejected(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item_code = make_item(properties={"is_stock_item": 1}).name
		make_purchase_invoice(item_code=item_code, qty=1, rate=1, update_stock=True)

		returned_inv = make_purchase_invoice(
			item_code=item_code,
			qty=-1,
			supplier="_Test Supplier USD",
			currency="USD",
			update_stock=True,
			is_return=True,
			do_not_save=True,
		)
		returned_inv.credit_to = "_Test Payable USD - _TC"
		returned_inv.items[0].rate = 0
		# 1 in company currency is a tenth of the smallest rate
		returned_inv.conversion_rate = 10 ** (returned_inv.items[0].precision("rate") + 1)
		self.assertRaisesRegex(frappe.ValidationError, "rounds to 0", returned_inv.insert)

	def test_standalone_debit_note_rate_is_in_the_invoice_currency(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item_code = make_item(properties={"is_stock_item": 1}).name
		make_purchase_invoice(item_code=item_code, qty=1, rate=500, update_stock=True)

		returned_inv = make_purchase_invoice(
			item_code=item_code,
			qty=-1,
			supplier="_Test Supplier USD",
			currency="USD",
			conversion_rate=50,
			update_stock=True,
			is_return=True,
			do_not_save=True,
		)
		returned_inv.credit_to = "_Test Payable USD - _TC"
		returned_inv.items[0].rate = 0
		returned_inv.insert()
		self.assertEqual(returned_inv.items[0].rate, 10)

		# a missing exchange rate is fetched before pricing
		frappe.get_doc(
			{
				"doctype": "Currency Exchange",
				"date": nowdate(),
				"from_currency": "USD",
				"to_currency": "INR",
				"exchange_rate": 62.9,
				"for_buying": 1,
				"for_selling": 1,
			}
		).insert(ignore_if_duplicate=True)
		returned_inv = frappe.copy_doc(returned_inv)
		returned_inv.conversion_rate = 0
		returned_inv.items[0].rate = 0
		returned_inv.insert()
		self.assertEqual(
			returned_inv.items[0].rate,
			flt(500 / returned_inv.conversion_rate, returned_inv.items[0].precision("rate")),
		)

		# a stale exchange rate on a company currency return is ignored
		returned_inv = make_purchase_invoice(
			item_code=item_code,
			qty=-1,
			conversion_rate=50,
			update_stock=True,
			is_return=True,
			do_not_save=True,
		)
		returned_inv.items[0].rate = 0
		returned_inv.insert()
		self.assertEqual(returned_inv.items[0].rate, 500)

		# so is a stale price list rate on a return saved without a currency and price list
		returned_inv.update(
			{
				"currency": None,
				"buying_price_list": None,
				"price_list_currency": None,
				"plc_conversion_rate": 50,
			}
		)
		returned_inv.items[0].rate = 0
		returned_inv.save()
		self.assertEqual(returned_inv.items[0].rate, 500)

		# so is a supplier set later from the item default, here in USD
		item = frappe.get_doc("Item", item_code)
		item.set(
			"item_defaults",
			[
				{
					"company": "_Test Company",
					"default_warehouse": "_Test Warehouse - _TC",
					"default_supplier": "_Test Supplier USD",
				}
			],
		)
		item.save()
		returned_inv.credit_to = "_Test Payable USD - _TC"
		returned_inv.update(
			{
				"supplier": None,
				"currency": None,
				"buying_price_list": None,
				"price_list_currency": None,
				"plc_conversion_rate": 50,
			}
		)
		returned_inv.items[0].rate = 0
		returned_inv.save()
		self.assertEqual(returned_inv.supplier, "_Test Supplier USD")
		self.assertEqual(returned_inv.items[0].rate, 10)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"automatically_fetch_payment_terms": 1})
	def test_payment_allocation_for_payment_terms(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import (
			create_pr_against_po,
			create_purchase_order,
		)
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import (
			make_purchase_invoice as make_pi_from_pr,
		)

		frappe.db.set_value(
			"Payment Terms Template",
			"_Test Payment Term Template",
			"allocate_payment_based_on_payment_terms",
			0,
		)

		po = create_purchase_order(do_not_save=1)
		po.payment_terms_template = "_Test Payment Term Template"
		po.save()
		po.submit()

		pr = create_pr_against_po(po.name, received_qty=4)
		pi = make_pi_from_pr(pr.name)
		self.assertEqual(pi.payment_schedule[0].payment_amount, 1000)

		frappe.db.set_value(
			"Payment Terms Template",
			"_Test Payment Term Template",
			"allocate_payment_based_on_payment_terms",
			1,
		)
		pi = make_pi_from_pr(pr.name)
		self.assertEqual(pi.payment_schedule[0].payment_amount, 1000)

		frappe.db.set_value(
			"Payment Terms Template",
			"_Test Payment Term Template",
			"allocate_payment_based_on_payment_terms",
			0,
		)

	def make_branch_offset_invoice(self, **args):
		from erpnext.accounts.doctype.account.test_account import create_account

		create_account(
			account_name="Offsetting",
			company="_Test Company",
			parent_account="Temporary Accounts - _TC",
		)

		dim = frappe.get_doc("Accounting Dimension", "Branch")
		dim.append(
			"dimension_defaults",
			{
				"company": "_Test Company",
				"reference_document": "Branch",
				"automatically_post_balancing_accounting_entry": 1,
				"offsetting_account": "Offsetting - _TC",
			},
		)
		dim.save()

		branch1 = frappe.new_doc("Branch")
		branch1.branch = "Location 1"
		branch1.insert(ignore_if_duplicate=True)
		branch2 = frappe.new_doc("Branch")
		branch2.branch = "Location 2"
		branch2.insert(ignore_if_duplicate=True)

		pi = make_purchase_invoice(
			company="_Test Company",
			do_not_save=True,
			do_not_submit=True,
			qty=1,
			**args,
		)
		pi.branch = branch1.branch
		pi.items[0].branch = branch2.branch
		pi.save()
		pi.submit()
		return pi, branch1, branch2

	def test_offsetting_entries_for_accounting_dimensions(self):
		pi, branch1, branch2 = self.make_branch_offset_invoice(rate=1000, price_list_rate=1000)

		expected_gle = [
			["_Test Account Cost for Goods Sold - _TC", 1000, 0.0, nowdate(), branch2.branch],
			["Creditors - _TC", 0.0, 1000, nowdate(), branch1.branch],
			["Offsetting - _TC", 1000, 0.0, nowdate(), branch1.branch],
			["Offsetting - _TC", 0.0, 1000, nowdate(), branch2.branch],
		]

		check_gl_entries(
			self,
			pi.name,
			expected_gle,
			nowdate(),
			voucher_type="Purchase Invoice",
			additional_columns=["branch"],
		)

	def test_offsetting_entries_swap_transaction_currency_amounts(self):
		pi, branch1, branch2 = self.make_branch_offset_invoice(
			supplier="_Test Supplier USD",
			credit_to="_Test Payable USD - _TC",
			currency="USD",
			conversion_rate=50,
			rate=20,
			price_list_rate=20,
		)

		offsets = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": pi.name, "account": "Offsetting - _TC", "is_cancelled": 0},
			fields=[
				"branch",
				"debit",
				"credit",
				"debit_in_transaction_currency",
				"credit_in_transaction_currency",
			],
		)
		offsets = {row.branch: row for row in offsets}

		self.assertEqual(offsets[branch1.branch].debit, 1000)
		self.assertEqual(offsets[branch1.branch].debit_in_transaction_currency, 20)
		self.assertEqual(offsets[branch1.branch].credit_in_transaction_currency, 0)
		self.assertEqual(offsets[branch2.branch].credit, 1000)
		self.assertEqual(offsets[branch2.branch].credit_in_transaction_currency, 20)
		self.assertEqual(offsets[branch2.branch].debit_in_transaction_currency, 0)

	def test_repost_accounting_entries(self):
		# update repost settings
		settings = frappe.get_doc("Accounts Settings")
		if "Purchase Invoice" not in [x.document_type for x in settings.repost_allowed_types]:
			settings.append("repost_allowed_types", {"document_type": "Purchase Invoice"})
		settings.save()

		pi = make_purchase_invoice(
			rate=1000,
			price_list_rate=1000,
			qty=1,
		)
		expected_gle = [
			["_Test Account Cost for Goods Sold - _TC", 1000, 0.0, nowdate()],
			["Creditors - _TC", 0.0, 1000, nowdate()],
		]
		check_gl_entries(self, pi.name, expected_gle, nowdate())

		pi.items[0].expense_account = "Service - _TC"
		# Ledger reposted implicitly upon 'Update After Submit'
		pi.save()
		pi.load_from_db()

		expected_gle = [
			["Creditors - _TC", 0.0, 1000, nowdate()],
			["Service - _TC", 1000, 0.0, nowdate()],
		]
		check_gl_entries(self, pi.name, expected_gle, nowdate())

	def test_create_purchase_invoice_without_mandatory(self):
		pi = frappe.new_doc("Purchase Invoice")
		pi.company = "_Test Company"
		pi.flags.ignore_mandatory = True
		pi.insert(ignore_permissions=True)

		self.assertTrue(pi.name)
		self.assertEqual(pi.docstatus, 0)

		pi.delete()

	@ERPNextTestSuite.change_settings("Buying Settings", {"supplier_group": None})
	def test_purchase_invoice_without_supplier_group(self):
		# Create a Supplier
		test_supplier_name = "_Test Supplier Without Supplier Group"
		if not frappe.db.exists("Supplier", test_supplier_name):
			supplier = frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": test_supplier_name,
				}
			).insert(ignore_permissions=True)

			self.assertEqual(supplier.supplier_group, None)

		po = create_purchase_order(
			supplier=test_supplier_name,
			rate=3000,
			item="_Test Non Stock Item",
			posting_date="2021-09-15",
		)

		pi = make_purchase_invoice(supplier=test_supplier_name)

		self.assertEqual(po.docstatus, 1)
		self.assertEqual(pi.docstatus, 1)

	def test_default_cost_center_for_purchase(self):
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center

		for c_center in ["_Test Cost Center Selling", "_Test Cost Center Buying"]:
			create_cost_center(cost_center_name=c_center)

		item = create_item(
			"_Test Cost Center Item For Purchase",
			is_stock_item=1,
			buying_cost_center="_Test Cost Center Buying - _TC",
			selling_cost_center="_Test Cost Center Selling - _TC",
		)

		pi = make_purchase_invoice(
			item=item.name, qty=1, rate=1000, update_stock=True, do_not_submit=True, cost_center=""
		)

		pi.items[0].cost_center = ""
		pi.set_missing_values()
		pi.calculate_taxes_and_totals()
		pi.save()

		self.assertEqual(pi.items[0].cost_center, "_Test Cost Center Buying - _TC")

	def test_debit_note_with_account_mismatch(self):
		new_creditors = create_account(
			parent_account="Accounts Payable - _TC",
			account_name="Creditors 2",
			company="_Test Company",
			account_type="Payable",
		)
		pi = make_purchase_invoice(qty=1, rate=1000)
		dr_note = make_purchase_invoice(
			qty=-1, rate=1000, is_return=1, return_against=pi.name, do_not_save=True
		)
		dr_note.credit_to = new_creditors

		self.assertRaises(frappe.ValidationError, dr_note.save)

	def test_debit_note_without_item(self):
		pi = make_purchase_invoice(item_name="_Test Item", qty=10, do_not_submit=True)
		pi.items[0].item_code = ""
		pi.save()

		self.assertFalse(pi.items[0].item_code)
		pi.submit()

		return_pi = make_purchase_invoice(
			item_name="_Test Item",
			is_return=1,
			return_against=pi.name,
			qty=-10,
			do_not_save=True,
		)
		return_pi.items[0].item_code = ""
		return_pi.save()
		return_pi.submit()
		self.assertEqual(return_pi.docstatus, 1)

	def test_internal_transfer_invoice_with_rejected_qty(self):
		"""An invoice that updates stock moves rejected material out of the in-transit warehouse and
		books it, like a receipt does."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.stock.doctype.item.test_item import create_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			get_gl_entries,
			make_purchase_receipt,
			prepare_data_for_internal_transfer,
		)
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		prepare_data_for_internal_transfer()
		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Invoice Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Invoice Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Invoice Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Invoice Transfer Rejected", company=company)

		item_doc = create_item("Test Invoice Internal Transfer Item")

		make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)

		si = create_sales_invoice(
			company=company,
			customer="_Test Internal Customer 2",
			item_code=item_doc.name,
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			update_stock=1,
			cost_center="Main - TCP1",
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			do_not_save=1,
		)
		si.items[0].target_warehouse = transit_warehouse
		si.insert()
		si.submit()

		pi = make_inter_company_purchase_invoice(si.name)
		pi.update_stock = 1
		pi.items[0].warehouse = to_warehouse
		pi.items[0].qty = 7
		pi.items[0].rejected_qty = 3
		pi.items[0].received_qty = 10
		pi.items[0].rejected_warehouse = rejected_warehouse
		pi.items[0].expense_account = "Cost of Goods Sold - TCP1"
		pi.submit()

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pi.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "stock_value_difference"],
		)

		stock_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		self.assertEqual(stock_qty[transit_warehouse], -10)
		self.assertEqual(stock_qty[to_warehouse], 7)
		self.assertEqual(stock_qty[rejected_warehouse], 3)

		booked_value = {}
		for entry in get_gl_entries("Purchase Invoice", pi.name, skip_cancelled=True):
			booked_value.setdefault(entry.account, 0)
			booked_value[entry.account] += flt(entry.debit) - flt(entry.credit)

		self.assertEqual(flt(sum(booked_value.values()), 2), 0)
		self.assertEqual(booked_value[get_inventory_account(company, transit_warehouse)], -1000)
		self.assertEqual(booked_value[get_inventory_account(company, to_warehouse)], 700)
		self.assertEqual(booked_value[get_inventory_account(company, rejected_warehouse)], 300)

	def test_internal_transfer_invoice_cannot_be_posted_before_sales_invoice(self):
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			prepare_data_for_internal_transfer,
		)
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		prepare_data_for_internal_transfer()
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item,
			target="Stores - TCP1",
			qty=7,
			basic_rate=13.37,
			posting_date=add_days(today(), -3),
		)
		si = create_sales_invoice(
			company="_Test Company with perpetual inventory",
			customer="_Test Internal Customer 2",
			item_code=item,
			qty=3,
			warehouse="Stores - TCP1",
			update_stock=1,
			cost_center="Main - TCP1",
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			posting_date=add_days(today(), -1),
			do_not_save=1,
		)
		si.posting_time = "10:30:00"
		si.items[0].target_warehouse = "Work In Progress - TCP1"
		si.submit()

		pi = make_inter_company_purchase_invoice(si.name)
		pi.update({"update_stock": 1, "set_posting_time": 1, "posting_date": add_days(today(), -2)})
		pi.items[0].warehouse = "Finished Goods - TCP1"
		pi.items[0].expense_account = "Cost of Goods Sold - TCP1"
		self.assertRaisesRegex(frappe.ValidationError, "cannot be before", pi.save)

		# received after the sale
		pi.update({"posting_date": si.posting_date, "posting_time": "10:30:01"})
		pi.submit()
		self.assertEqual(pi.items[0].valuation_rate, 13.37)

	def test_internal_transfer_invoice_with_rejected_batch_qty(self):
		"""Batch material rejected on a stock updating internal transfer invoice gets its own package."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			make_purchase_receipt,
			prepare_data_for_internal_transfer,
		)
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		prepare_data_for_internal_transfer()
		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Batch Invoice Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Batch Invoice Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Batch Invoice Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Batch Invoice Transfer Rejected", company=company)

		item = make_item(
			"Test Invoice Internal Transfer Batch Item",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TIITB-.####",
			},
		)

		make_purchase_receipt(
			item_code=item.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)

		si = create_sales_invoice(
			company=company,
			customer="_Test Internal Customer 2",
			item_code=item.name,
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			update_stock=1,
			cost_center="Main - TCP1",
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			do_not_save=1,
		)
		si.items[0].target_warehouse = transit_warehouse
		si.insert()
		si.submit()

		pi = make_inter_company_purchase_invoice(si.name)
		pi.update_stock = 1
		pi.items[0].warehouse = to_warehouse
		pi.items[0].qty = 7
		pi.items[0].rejected_qty = 3
		pi.items[0].received_qty = 10
		pi.items[0].rejected_warehouse = rejected_warehouse
		pi.items[0].expense_account = "Cost of Goods Sold - TCP1"
		pi.submit()

		row = pi.items[0]
		self.assertEqual(
			frappe.db.get_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "total_qty"), 7
		)
		self.assertEqual(
			frappe.db.get_value("Serial and Batch Bundle", row.rejected_serial_and_batch_bundle, "total_qty"),
			3,
		)

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pi.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "stock_value_difference"],
		)
		moved_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		moved_value = {d.warehouse: d.stock_value_difference for d in sl_entries}

		self.assertEqual(moved_qty[transit_warehouse], -10)
		self.assertEqual(moved_qty[to_warehouse], 7)
		self.assertEqual(moved_qty[rejected_warehouse], 3)
		self.assertEqual(flt(moved_value[transit_warehouse]), -1000)
		self.assertEqual(flt(moved_value[to_warehouse]), 700)
		self.assertEqual(flt(moved_value[rejected_warehouse]), 300)

	def test_internal_transfer_invoice_credits_transit_with_its_stock_value(self):
		"""A stock updating internal transfer invoice in a non-stock UOM, and its return, book the
		in-transit account with the stock value that moved through the in-transit warehouse."""
		pi = make_internal_transfer_invoice()
		returned = make_return_doc("Purchase Invoice", pi.name)
		returned.update_stock = 1
		returned.submit()

		for invoice in (pi, returned):
			self.assert_warehouse_accounts_match_stock(invoice)

	def test_landed_cost_on_an_internal_transfer_invoice(self):
		"""Landed cost on a stock updating internal transfer invoice goes into the accepted warehouse."""
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		pi = make_internal_transfer_invoice()
		create_landed_cost_voucher("Purchase Invoice", pi.name, pi.company, charges=50)

		self.assert_warehouse_accounts_match_stock(pi)

	def assert_warehouse_accounts_match_stock(self, invoice):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import get_gl_entries

		booked_value = {}
		for entry in get_gl_entries("Purchase Invoice", invoice.name, skip_cancelled=True):
			booked_value.setdefault(entry.account, 0)
			booked_value[entry.account] += flt(entry.debit) - flt(entry.credit)

		self.assertEqual(flt(sum(booked_value.values()), 2), 0)
		for stock_entry in frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": invoice.name, "is_cancelled": 0},
			fields=["warehouse", "stock_value_difference"],
		):
			self.assertEqual(
				flt(booked_value[get_inventory_account(invoice.company, stock_entry.warehouse)], 2),
				flt(stock_entry.stock_value_difference, 2),
			)

	def test_internal_transfer_invoice_with_every_unit_rejected(self):
		"""An invoice may reject a whole row, and the in-transit warehouse is emptied all the same."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.stock.doctype.item.test_item import create_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			make_purchase_receipt,
			prepare_data_for_internal_transfer,
		)
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		prepare_data_for_internal_transfer()
		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Rejected Invoice From", company=company)
		transit_warehouse = create_warehouse("_Test Rejected Invoice Transit", company=company)
		to_warehouse = create_warehouse("_Test Rejected Invoice To", company=company)
		rejected_warehouse = create_warehouse("_Test Rejected Invoice Rejected", company=company)

		item_doc = create_item("Test Fully Rejected Transfer Item")

		make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)

		si = create_sales_invoice(
			company=company,
			customer="_Test Internal Customer 2",
			item_code=item_doc.name,
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			update_stock=1,
			cost_center="Main - TCP1",
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			do_not_save=1,
		)
		si.items[0].target_warehouse = transit_warehouse
		si.insert()
		si.submit()

		pi = make_inter_company_purchase_invoice(si.name)
		pi.update_stock = 1
		pi.items[0].warehouse = to_warehouse
		pi.items[0].qty = 0
		pi.items[0].rejected_qty = 10
		pi.items[0].received_qty = 10
		pi.items[0].rejected_warehouse = rejected_warehouse
		pi.items[0].expense_account = "Cost of Goods Sold - TCP1"
		pi.submit()

		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pi.name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "stock_value_difference"],
		)
		moved_qty = {d.warehouse: d.actual_qty for d in sl_entries}
		moved_value = {d.warehouse: d.stock_value_difference for d in sl_entries}

		self.assertNotIn(to_warehouse, moved_qty)
		self.assertEqual(moved_qty[transit_warehouse], -10)
		self.assertEqual(moved_qty[rejected_warehouse], 10)
		self.assertEqual(flt(moved_value[transit_warehouse]), -1000)
		self.assertEqual(flt(moved_value[rejected_warehouse]), 1000)

	def make_transfer_invoice(self, tag, item_doc, qty, rejected):
		"""Unsaved stock updating invoice of an internal transfer, received from an in-transit warehouse."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			make_purchase_receipt,
			prepare_data_for_internal_transfer,
		)
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		prepare_data_for_internal_transfer()
		company = "_Test Company with perpetual inventory"
		wh = frappe._dict(
			source=create_warehouse(f"_Test {tag} Transfer From", company=company),
			transit=create_warehouse(f"_Test {tag} Transfer Transit", company=company),
			accepted=create_warehouse(f"_Test {tag} Transfer To", company=company),
			rejected=create_warehouse(f"_Test {tag} Transfer Rejected", company=company),
		)

		make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=wh.source, qty=qty + rejected, rate=100
		)

		si = create_sales_invoice(
			company=company,
			customer="_Test Internal Customer 2",
			item_code=item_doc.name,
			qty=qty + rejected,
			rate=100,
			warehouse=wh.source,
			update_stock=1,
			cost_center="Main - TCP1",
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			do_not_save=1,
		)
		si.items[0].target_warehouse = wh.transit
		si.insert()
		si.submit()

		pi = make_inter_company_purchase_invoice(si.name)
		pi.update_stock = 1
		pi.items[0].update(
			{
				"warehouse": wh.accepted,
				"qty": qty,
				"rejected_qty": rejected,
				"received_qty": qty + rejected,
				"rejected_warehouse": wh.rejected,
				"expense_account": "Cost of Goods Sold - TCP1",
			}
		)
		return pi, wh

	def test_internal_transfer_invoice_keeps_the_cost_of_each_batch(self):
		"""Batches that leave in one internal sales invoice row keep their own cost in the receiving warehouse."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			get_package_rates,
			get_stock_value_by_warehouse,
			make_internal_delivery_of_lots,
			prepare_data_for_internal_transfer,
			receive_lots,
		)

		prepare_data_for_internal_transfer()
		item = make_item(properties={"has_batch_no": 1, "create_new_batch": 1}).name
		batches = [get_batch_from_bundle(bundle) for bundle in receive_lots(item, (101, 133))]
		si = make_internal_delivery_of_lots(
			item, {"batches": {batches[0]: 1, batches[1]: 2}}, doctype="Sales Invoice"
		)

		pi = make_inter_company_purchase_invoice(si.name)
		pi.update_stock = 1
		pi.items[0].warehouse = "Finished Goods - TCP1"
		pi.items[0].expense_account = "Cost of Goods Sold - TCP1"
		pi.submit()

		self.assertEqual(
			get_stock_value_by_warehouse(pi.name),
			{"Work In Progress - TCP1": -367.0, "Finished Goods - TCP1": 367.0},
		)
		self.assertEqual(
			get_package_rates(pi.name, "Finished Goods - TCP1"), {batches[0]: 101.0, batches[1]: 133.0}
		)

	def test_internal_transfer_invoice_resizes_package_without_package_permission(self):
		"""A user who may not write packages can still change the rejected qty of a draft transfer
		invoice."""
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(
			"_Test Batch Item For Invoice Package Resize",
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "BT-BIIPR-.####"},
		)
		user = "test_pi_package_resize@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": user,
					"first_name": "Test PI Package Resize",
					"roles": [{"role": "Accounts User"}],
				}
			).insert(ignore_permissions=True)

		pi, _ = self.make_transfer_invoice("Package Resize", item, 1, 2)
		with self.set_user(user):
			pi.insert()
			pi.items[0].update({"rejected_qty": 1, "received_qty": 2})
			pi.save()

		total_qty = frappe.db.get_value(
			"Serial and Batch Bundle", pi.items[0].rejected_serial_and_batch_bundle, "total_qty"
		)
		self.assertEqual(total_qty, 1)

	def test_return_of_an_internal_transfer_invoice_that_rejected_everything(self):
		"""Material rejected in full goes back to the in-transit warehouse at the rate it came in
		with, and the entries say the same as the stock."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.item.test_item import create_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			make_purchase_receipt,
			prepare_data_for_internal_transfer,
		)
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		prepare_data_for_internal_transfer()
		company = "_Test Company with perpetual inventory"

		from_warehouse = create_warehouse("_Test Returned Transfer From", company=company)
		transit_warehouse = create_warehouse("_Test Returned Transfer Transit", company=company)
		to_warehouse = create_warehouse("_Test Returned Transfer To", company=company)
		rejected_warehouse = create_warehouse("_Test Returned Transfer Rejected", company=company)

		item_doc = create_item("Test Returned Fully Rejected Transfer Item")

		make_purchase_receipt(
			item_code=item_doc.name, company=company, warehouse=from_warehouse, qty=10, rate=100
		)

		si = create_sales_invoice(
			company=company,
			customer="_Test Internal Customer 2",
			item_code=item_doc.name,
			qty=10,
			rate=100,
			warehouse=from_warehouse,
			update_stock=1,
			cost_center="Main - TCP1",
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			do_not_save=1,
		)
		si.items[0].target_warehouse = transit_warehouse
		si.insert()
		si.submit()

		pi = make_inter_company_purchase_invoice(si.name)
		pi.update_stock = 1
		pi.items[0].warehouse = to_warehouse
		pi.items[0].qty = 0
		pi.items[0].rejected_qty = 10
		pi.items[0].received_qty = 10
		pi.items[0].rejected_warehouse = rejected_warehouse
		pi.items[0].expense_account = "Cost of Goods Sold - TCP1"
		pi.submit()

		returned = make_return_doc("Purchase Invoice", pi.name)
		returned.update_stock = 1
		returned.submit()

		moved = {
			d.warehouse: flt(d.stock_value_difference)
			for d in frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": returned.name, "is_cancelled": 0},
				fields=["warehouse", "stock_value_difference"],
			)
		}
		self.assertEqual(moved[transit_warehouse], 1000)
		self.assertEqual(moved[rejected_warehouse], -1000)

		booked = {}
		for entry in frappe.get_all(
			"GL Entry",
			filters={"voucher_no": returned.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		):
			booked.setdefault(entry.account, 0)
			booked[entry.account] += flt(entry.debit) - flt(entry.credit)

		self.assertEqual(flt(sum(booked.values()), 2), 0)
		self.assertEqual(booked[get_inventory_account(company, transit_warehouse)], 1000)
		self.assertEqual(booked[get_inventory_account(company, rejected_warehouse)], -1000)

	def test_return_of_an_internal_transfer_invoice_in_another_uom(self):
		"""A return takes back the stock value the invoice moved, when the stock qty is rounded."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			prepare_data_for_internal_transfer,
		)

		prepare_data_for_internal_transfer()
		company = "_Test Company with perpetual inventory"
		item = make_item(
			"_Test Kg Item For Returned Transfer",
			{
				"stock_uom": "Kg",
				"uoms": [{"uom": "Kg", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 0.3356}],
			},
		).name
		make_purchase_receipt(
			item_code=item, company=company, warehouse="Stores - TCP1", qty=20, rate=100, uom="Kg"
		)

		si = create_sales_invoice(
			company=company,
			customer="_Test Internal Customer 2",
			item_code=item,
			qty=4,
			rate=100,
			warehouse="Stores - TCP1",
			update_stock=1,
			cost_center="Main - TCP1",
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			do_not_save=1,
		)
		si.items[0].update(
			{"uom": "Box", "conversion_factor": 0.3356, "target_warehouse": "Work In Progress - TCP1"}
		)
		si.submit()

		pi = make_inter_company_purchase_invoice(si.name)
		pi.update_stock = 1
		pi.items[0].warehouse = "Finished Goods - TCP1"
		pi.items[0].expense_account = "Cost of Goods Sold - TCP1"
		pi.submit()

		returned = make_return_doc("Purchase Invoice", pi.name)
		returned.update_stock = 1
		returned.submit()

		self.assertFalse(
			frappe.db.exists(
				"GL Entry",
				{"voucher_no": returned.name, "account": "Cost of Goods Sold - TCP1", "is_cancelled": 0},
			)
		)

	def test_return_of_an_internal_transfer_invoice_takes_back_the_lot_it_received(self):
		"""A return takes back the stock at the rate it came in at, not another lot of the warehouse."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			prepare_data_for_internal_transfer,
		)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		prepare_data_for_internal_transfer()
		company = "_Test Company with perpetual inventory"
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		make_stock_entry(item_code=item, qty=3, rate=100, to_warehouse="Stores - TCP1", company=company)
		make_stock_entry(
			item_code=item, qty=10, rate=300, to_warehouse="Finished Goods - TCP1", company=company
		)

		si = create_sales_invoice(
			company=company,
			customer="_Test Internal Customer 2",
			item_code=item,
			qty=3,
			rate=100,
			warehouse="Stores - TCP1",
			update_stock=1,
			cost_center="Main - TCP1",
			debit_to="Debtors - TCP1",
			income_account="Sales - TCP1",
			do_not_save=1,
		)
		si.items[0].target_warehouse = "Goods In Transit - TCP1"
		si.submit()

		pi = make_inter_company_purchase_invoice(si.name)
		pi.update_stock = 1
		pi.items[0].warehouse = "Finished Goods - TCP1"
		pi.items[0].expense_account = "Cost of Goods Sold - TCP1"
		pi.submit()

		returned = make_return_doc("Purchase Invoice", pi.name)
		returned.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": returned.name, "warehouse": "Finished Goods - TCP1", "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, -300)

	def test_stock_updating_invoice_rejects_every_unit_of_a_row(self):
		"""A row of a stock updating invoice may be rejected in full."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		company = "_Test Company with perpetual inventory"
		item = make_item(properties={"is_stock_item": 1}).name
		rejected_warehouse = create_warehouse("_Test Fully Rejected Invoice Warehouse", company=company)

		pi = make_purchase_invoice(
			company=company,
			item_code=item,
			warehouse="Stores - TCP1",
			qty=0,
			rejected_qty=10,
			received_qty=10,
			rate=100,
			rejected_warehouse=rejected_warehouse,
			update_stock=1,
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			do_not_save=True,
		)
		pi.submit()

		moved_qty = {
			d.warehouse: d.actual_qty
			for d in frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": pi.name, "is_cancelled": 0},
				fields=["warehouse", "actual_qty"],
			)
		}
		self.assertEqual(moved_qty, {rejected_warehouse: 10})

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"bill_for_rejected_quantity_in_purchase_invoice": 1,
			"set_valuation_rate_for_rejected_materials": 1,
		},
	)
	def test_return_of_a_stock_updating_invoice_that_rejected_every_unit(self):
		"""The return bills the rejected qty the invoice billed, not one unit's rate."""
		pi = make_fully_rejected_stock_invoice()
		rejected_warehouse = pi.items[0].rejected_warehouse

		returned = make_return_doc("Purchase Invoice", pi.name)
		returned.submit()

		self.assertEqual(returned.grand_total, -200)
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": returned.name, "warehouse": rejected_warehouse, "is_cancelled": 0},
				["actual_qty", "stock_value_difference"],
			),
			(-2, -200),
		)

		booked = {}
		for entry in frappe.get_all(
			"GL Entry",
			filters={"voucher_no": returned.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		):
			booked.setdefault(entry.account, 0)
			booked[entry.account] += flt(entry.debit) - flt(entry.credit)

		self.assertEqual(
			booked,
			{returned.credit_to: 200, get_inventory_account(pi.company, rejected_warehouse): -200},
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"bill_for_rejected_quantity_in_purchase_invoice": 1,
			"set_valuation_rate_for_rejected_materials": 0,
		},
	)
	def test_return_of_an_unvalued_fully_rejected_invoice(self):
		"""Rejected material the invoice neither billed nor valued goes back with no amount."""
		pi = make_fully_rejected_stock_invoice()
		rejected_warehouse = pi.items[0].rejected_warehouse

		returned = make_return_doc("Purchase Invoice", pi.name)
		returned.submit()

		self.assertEqual(returned.grand_total, 0)
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": returned.name, "warehouse": rejected_warehouse, "is_cancelled": 0},
				["actual_qty", "stock_value_difference"],
			),
			(-2, 0),
		)
		self.assertFalse(frappe.db.exists("GL Entry", {"voucher_no": returned.name, "is_cancelled": 0}))

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"bill_for_rejected_quantity_in_purchase_invoice": 1,
			"set_valuation_rate_for_rejected_materials": 1,
		},
	)
	def test_stock_updating_invoice_bills_the_rejected_quantity(self):
		"""With the rejected quantity billed and valued, the invoice pays for every unit received and
		the stock it moves matches the entries it books."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		company = "_Test Company with perpetual inventory"
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		rejected_warehouse = create_warehouse("_Test Invoice Billed Rejected Warehouse", company=company)

		pi = make_purchase_invoice(
			item_code=item,
			company=company,
			warehouse="Stores - TCP1",
			rejected_warehouse=rejected_warehouse,
			cost_center="Main - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
			update_stock=1,
			received_qty=10,
			qty=6,
			rejected_qty=4,
			rate=100,
		)

		self.assertEqual(pi.items[0].amount, 1000)
		self.assertEqual(pi.items[0].valuation_rate, 100)

		stock_value = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pi.name, "is_cancelled": 0},
			fields=["warehouse", "stock_value_difference"],
		)
		by_warehouse = {d.warehouse: d.stock_value_difference for d in stock_value}

		self.assertEqual(by_warehouse["Stores - TCP1"], 600)
		self.assertEqual(by_warehouse[rejected_warehouse], 400)

		booked = frappe.get_all(
			"GL Entry", filters={"voucher_no": pi.name, "is_cancelled": 0}, fields=["debit"]
		)
		self.assertEqual(sum(flt(d.debit) for d in booked), 1000)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"bill_for_rejected_quantity_in_purchase_invoice": 1,
			"set_valuation_rate_for_rejected_materials": 1,
		},
	)
	def test_rejected_material_is_reposted_after_the_setting_changes(self):
		"""The entries an invoice books follow the stock it moved, so they can be built again once
		the settings have moved on."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		company = "_Test Company with perpetual inventory"
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		rejected_warehouse = create_warehouse("_Test Invoice Repost Rejected", company=company)

		pi = make_purchase_invoice(
			company=company,
			item_code=item,
			warehouse="Stores - TCP1",
			qty=6,
			rejected_qty=4,
			received_qty=10,
			rate=100,
			rejected_warehouse=rejected_warehouse,
			update_stock=1,
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		frappe.db.set_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", 0)
		frappe.db.set_single_value("Buying Settings", "set_valuation_rate_for_rejected_materials", 0)

		rebuilt = pi.get_gl_entries()
		rejected_account = get_inventory_account(company, rejected_warehouse)

		self.assertEqual(
			flt(sum(flt(entry.get("debit")) - flt(entry.get("credit")) for entry in rebuilt), 2), 0
		)
		self.assertEqual(
			flt(
				sum(flt(entry.get("debit")) for entry in rebuilt if entry.get("account") == rejected_account)
			),
			400,
		)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"bill_for_rejected_quantity_in_purchase_invoice": 1,
			"set_valuation_rate_for_rejected_materials": 1,
		},
	)
	def test_return_without_a_reference_books_both_warehouses(self):
		"""A return that stands on its own gives back the rejected material too, and books it once."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		company = "_Test Company with perpetual inventory"
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		accepted_warehouse = create_warehouse("_Test Invoice Return Accepted", company=company)
		rejected_warehouse = create_warehouse("_Test Invoice Return Rejected", company=company)

		def make_invoice(sign):
			return make_purchase_invoice(
				company=company,
				item_code=item,
				warehouse=accepted_warehouse,
				qty=6 * sign,
				rejected_qty=4 * sign,
				received_qty=10 * sign,
				rate=100,
				rejected_warehouse=rejected_warehouse,
				update_stock=1,
				is_return=1 if sign < 0 else 0,
				expense_account="Cost of Goods Sold - TCP1",
				cost_center="Main - TCP1",
			)

		make_invoice(1)
		returned = make_invoice(-1)

		booked = {}
		for entry in frappe.get_all(
			"GL Entry",
			filters={"voucher_no": returned.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		):
			booked.setdefault(entry.account, 0)
			booked[entry.account] += flt(entry.debit) - flt(entry.credit)

		self.assertEqual(flt(sum(booked.values()), 2), 0)
		self.assertEqual(booked[get_inventory_account(company, accepted_warehouse)], -600)
		self.assertEqual(booked[get_inventory_account(company, rejected_warehouse)], -400)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"bill_for_rejected_quantity_in_purchase_invoice": 1,
			"set_valuation_rate_for_rejected_materials": 1,
		},
	)
	def test_discount_on_an_invoice_that_bills_the_rejected_quantity(self):
		"""A discount is spread over every unit the invoice pays for, not the accepted ones alone."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		company = "_Test Company with perpetual inventory"
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		rejected_warehouse = create_warehouse("_Test Invoice Discount Rejected", company=company)

		pi = make_purchase_invoice(
			company=company,
			item_code=item,
			warehouse="Stores - TCP1",
			qty=6,
			rejected_qty=4,
			received_qty=10,
			rate=100,
			rejected_warehouse=rejected_warehouse,
			update_stock=1,
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			do_not_save=True,
		)
		pi.apply_discount_on = "Net Total"
		pi.additional_discount_percentage = 10
		pi.submit()

		self.assertEqual(pi.items[0].amount, 1000)
		self.assertEqual(pi.items[0].net_rate, 90)
		self.assertEqual(pi.grand_total, 900)
		self.assertEqual(frappe.db.get_value("Item", item, "last_purchase_rate"), 90)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"set_valuation_rate_for_rejected_materials": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_rejected_material_is_not_valued_on_a_stock_updating_invoice(self):
		"""An invoice that does not bill the rejected quantity has nothing to pay for that material,
		so it carries no cost and the stock the invoice moves matches the entries it books."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		company = "_Test Company with perpetual inventory"
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		rejected_warehouse = create_warehouse("_Test Invoice Rejected Warehouse", company=company)

		pi = make_purchase_invoice(
			item_code=item,
			company=company,
			warehouse="Stores - TCP1",
			rejected_warehouse=rejected_warehouse,
			cost_center="Main - TCP1",
			supplier_warehouse="Work In Progress - TCP1",
			expense_account="_Test Account Cost for Goods Sold - TCP1",
			update_stock=1,
			received_qty=10,
			qty=6,
			rejected_qty=4,
			rate=100,
		)

		self.assertEqual(pi.items[0].amount, 600)

		stock_value = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pi.name, "is_cancelled": 0},
			fields=["warehouse", "stock_value_difference"],
		)
		by_warehouse = {d.warehouse: d.stock_value_difference for d in stock_value}

		self.assertEqual(by_warehouse["Stores - TCP1"], 600)
		self.assertEqual(by_warehouse[rejected_warehouse], 0)

		booked = frappe.get_all(
			"GL Entry", filters={"voucher_no": pi.name, "is_cancelled": 0}, fields=["debit"]
		)
		self.assertEqual(sum(flt(d.debit) for d in booked), sum(by_warehouse.values()))

	def test_purchase_invoice_with_use_serial_batch_field_for_rejected_qty(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		batch_item = make_item(
			"_Test Purchase Invoice Batch Item For Rejected Qty",
			properties={"has_batch_no": 1, "create_new_batch": 1, "is_stock_item": 1},
		).name

		serial_item = make_item(
			"_Test Purchase Invoice Serial Item for Rejected Qty",
			properties={"has_serial_no": 1, "is_stock_item": 1},
		).name

		rej_warehouse = create_warehouse("_Test Purchase INV Warehouse For Rejected Qty")

		batch_no = "BATCH-PI-BNU-TPRBI-0001"
		serial_nos = ["SNU-PI-TPRSI-0001", "SNU-PI-TPRSI-0002", "SNU-PI-TPRSI-0003"]

		if not frappe.db.exists("Batch", batch_no):
			frappe.get_doc(
				{
					"doctype": "Batch",
					"batch_id": batch_no,
					"item": batch_item,
				}
			).insert()

		for serial_no in serial_nos:
			if not frappe.db.exists("Serial No", serial_no):
				frappe.get_doc(
					{
						"doctype": "Serial No",
						"item_code": serial_item,
						"serial_no": serial_no,
						"company": "_Test Company",
					}
				).insert()

		pi = make_purchase_invoice(
			item_code=batch_item,
			received_qty=10,
			qty=8,
			rejected_qty=2,
			update_stock=1,
			rejected_warehouse=rej_warehouse,
			use_serial_batch_fields=1,
			batch_no=batch_no,
			rate=100,
			do_not_submit=1,
		)

		pi.append(
			"items",
			{
				"item_code": serial_item,
				"qty": 2,
				"rate": 100,
				"base_rate": 100,
				"item_name": serial_item,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"rejected_qty": 1,
				"warehouse": pi.items[0].warehouse,
				"rejected_warehouse": rej_warehouse,
				"use_serial_batch_fields": 1,
				"serial_no": "\n".join(serial_nos[:2]),
				"rejected_serial_no": serial_nos[2],
			},
		)

		pi.save()
		pi.submit()

		pi.reload()

		for row in pi.items:
			self.assertTrue(row.serial_and_batch_bundle)
			self.assertTrue(row.rejected_serial_and_batch_bundle)

			if row.item_code == batch_item:
				self.assertEqual(row.batch_no, batch_no)
			else:
				self.assertEqual(row.serial_no, "\n".join(serial_nos[:2]))
				self.assertEqual(row.rejected_serial_no, serial_nos[2])

	def test_make_pr_and_pi_from_po(self):
		item = create_item(
			item_code="_Test_Item", is_stock_item=0, is_fixed_asset=1, asset_category="Computers"
		)
		po = create_purchase_order(item_code=item.item_code)
		pr = create_pr_against_po(po.name, 10)
		pi = make_pi_from_po(po.name)
		pi.insert()
		pi.submit()

		pr_gl_entries = frappe.db.sql(
			"""select account, debit, credit
			from `tabGL Entry` where voucher_type='Purchase Receipt' and voucher_no=%s
			order by account asc""",
			pr.name,
			as_dict=1,
		)

		pr_expected_values = [
			["Asset Received But Not Billed - _TC", 0, 5000],
			["CWIP Account - _TC", 5000, 0],
		]

		for i, gle in enumerate(pr_gl_entries):
			self.assertEqual(pr_expected_values[i][0], gle.account)
			self.assertEqual(pr_expected_values[i][1], gle.debit)
			self.assertEqual(pr_expected_values[i][2], gle.credit)

		pi_gl_entries = frappe.db.sql(
			"""select account, debit, credit
			from `tabGL Entry` where voucher_type='Purchase Invoice' and voucher_no=%s
			order by account asc""",
			pi.name,
			as_dict=1,
		)
		pi_expected_values = [
			["Asset Received But Not Billed - _TC", 5000, 0],
			["Creditors - _TC", 0, 5000],
		]

		for i, gle in enumerate(pi_gl_entries):
			self.assertEqual(pi_expected_values[i][0], gle.account)
			self.assertEqual(pi_expected_values[i][1], gle.debit)
			self.assertEqual(pi_expected_values[i][2], gle.credit)

	def test_adjust_incoming_rate_from_pi_with_multi_currency(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			make_landed_cost_voucher,
		)

		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 1)

		# Increase the cost of the item

		pr = make_purchase_receipt(
			qty=10, rate=1, currency="USD", do_not_save=1, supplier="_Test Supplier USD"
		)
		pr.conversion_rate = 6300
		pr.plc_conversion_rate = 1
		pr.save()
		pr.submit()

		self.assertEqual(pr.conversion_rate, 6300)
		self.assertEqual(pr.plc_conversion_rate, 1)
		self.assertEqual(pr.base_grand_total, 6300 * 10)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 6300 * 10)

		make_landed_cost_voucher(
			company=pr.company,
			receipt_document_type="Purchase Receipt",
			receipt_document=pr.name,
			charges=3000,
			distribute_charges_based_on="Qty",
		)

		pi = create_purchase_invoice_from_receipt(pr.name)
		for row in pi.items:
			row.rate = 1.1

		pi.save()
		pi.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"stock_value_difference",
		)
		self.assertEqual(stock_value_difference, 7230 * 10)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 0)

		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 1)

	def test_adjust_incoming_rate_from_pi_with_multi_currency_and_partial_billing(self):
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 1)

		pr = make_purchase_receipt(
			qty=10, rate=10, currency="USD", do_not_save=1, supplier="_Test Supplier USD"
		)
		pr.conversion_rate = 5300
		pr.save()
		pr.submit()

		incoming_rate = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"incoming_rate",
		)
		self.assertEqual(incoming_rate, 53000)  # Asserting to confirm if the default calculation is correct

		pi = create_purchase_invoice_from_receipt(pr.name)
		for row in pi.items:
			row.qty = 1

		pi.save()
		pi.submit()

		incoming_rate = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"incoming_rate",
		)
		# Test 1 : Incoming rate should not change as only the qty has changed and not the rate (this was not the case before)
		self.assertEqual(incoming_rate, 53000)

		pi = create_purchase_invoice_from_receipt(pr.name)
		for row in pi.items:
			row.qty = 1
			row.rate = 9

		pi.save()
		pi.submit()

		incoming_rate = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"incoming_rate",
		)
		# Test 2 : Rate in new PI is lower than PR, so incoming rate should also be lower
		self.assertEqual(incoming_rate, 50350)

		pi = create_purchase_invoice_from_receipt(pr.name)
		for row in pi.items:
			row.qty = 1
			row.rate = 12

		pi.save()
		pi.submit()

		incoming_rate = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Purchase Receipt", "voucher_no": pr.name},
			"incoming_rate",
		)
		# Test 3 : Rate in new PI is higher than PR, so incoming rate should also be higher
		self.assertEqual(incoming_rate, 54766.667)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 0)

		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 1)

	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}
	)
	def test_pr_status_rate_adjusted_from_pi(self):
		pr = make_purchase_receipt(qty=5, rate=100)
		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.submit()
		pr.reload()

		# Inital check
		self.assertEqual(pr.status, "Completed")

		pi.reload()
		pi.cancel()
		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.items[0].rate = 80
		pi.submit()
		pr.reload()

		# Test 1 : Adjustment amount is negative
		self.assertEqual(pr.status, "Completed")

		pi.reload()
		pi.cancel()
		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.items[0].rate = 120
		pi.submit()
		pr.reload()

		# Test 2 : Adjustment amount is positive
		self.assertEqual(pr.status, "Completed")

	def test_opening_invoice_rounding_adjustment_validation(self):
		pi = make_purchase_invoice(do_not_save=1)
		pi.items[0].rate = 99.98
		pi.items[0].qty = 1
		pi.items[0].expense_account = "Temporary Opening - _TC"
		pi.is_opening = "Yes"
		pi.save()
		self.assertRaises(frappe.ValidationError, pi.submit)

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
			frappe.db.set_value("Company", company_name, "round_off_for_opening", acc)
		else:
			acc = frappe.new_doc("Account")
			acc.company = company_name
			acc.parent_account = liability_root.name
			acc.account_name = "Round Off for Opening"
			acc.account_type = "Round Off for Opening"
			acc.save()
			frappe.db.set_value("Company", company_name, "round_off_for_opening", acc.name)

	def test_rounding_adjustment_in_foreign_currency(self):
		"""The payable is posted at the base rounded total and the round off row, on a company
		currency account, carries the base adjustment in both amounts."""
		frappe.db.set_value("Currency", "JPY", "enabled", 1)
		credit_to = create_account(
			account_name="_Test Payable JPY",
			parent_account="Accounts Payable - _TC",
			company="_Test Company",
			account_currency="JPY",
			account_type="Payable",
		)
		if not frappe.db.exists("Supplier", "_Test Supplier JPY"):
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": "_Test Supplier JPY",
					"supplier_group": "_Test Supplier Group",
					"default_currency": "JPY",
				}
			).insert()
		frappe.get_doc(
			{
				"doctype": "Currency Exchange",
				"date": today(),
				"from_currency": "JPY",
				"to_currency": "INR",
				"exchange_rate": 0.567,
			}
		).insert()

		pi = make_purchase_invoice(
			supplier="_Test Supplier JPY",
			currency="JPY",
			conversion_rate=0.567,
			qty=1,
			rate=1701.4,
			do_not_save=1,
		)
		pi.credit_to = credit_to
		pi.save()
		pi.submit()

		self.assertEqual(pi.rounded_total, 1701)
		self.assertEqual(pi.base_grand_total, 964.69)
		self.assertEqual(pi.base_rounding_adjustment, -0.22)
		self.assertEqual(pi.base_rounded_total, 964.47)

		round_off_account = frappe.get_cached_value("Company", pi.company, "round_off_account")
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Purchase Invoice", "voucher_no": pi.name},
			fields=[
				"account",
				"debit",
				"credit",
				"debit_in_transaction_currency",
				"credit_in_transaction_currency",
				"credit_in_account_currency",
			],
		)
		by_account = {gle.account: gle for gle in gl_entries}
		self.assertEqual([by_account[credit_to].debit, by_account[credit_to].credit], [0.0, 964.47])
		self.assertEqual(
			[by_account[round_off_account].credit, by_account[round_off_account].credit_in_account_currency],
			[0.22, 0.22],
		)
		self.assertEqual(by_account[round_off_account].debit_in_transaction_currency, 0)
		self.assertEqual(by_account[round_off_account].credit_in_transaction_currency, 0.4)
		self.assertEqual(sum(gle.debit for gle in gl_entries), sum(gle.credit for gle in gl_entries))

		payment = get_payment_entry(
			pi.doctype,
			pi.name,
			bank_account="_Test Cash - _TC",
			bank_amount=964.47,
		)
		payment.target_exchange_rate = pi.conversion_rate
		payment.insert()
		payment.submit()
		pi.reload()
		self.assertEqual(pi.outstanding_amount, 0)
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"account": credit_to, "voucher_no": ["in", [pi.name, payment.name]], "is_cancelled": 0},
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
					filters={"against_voucher_no": pi.name, "delinked": 0},
					pluck="amount",
				)
			),
			0,
			places=2,
		)
		payment.cancel()
		pi.reload()
		self.assertEqual(pi.outstanding_amount, 1701)
		pi.cancel()

	def test_ledger_entries_of_opening_invoice_with_rounding_adjustment(self):
		pi = make_purchase_invoice(do_not_save=1)
		pi.items[0].rate = 99.98
		pi.items[0].qty = 1
		pi.items[0].expense_account = "Temporary Opening - _TC"
		pi.is_opening = "Yes"
		pi.save()
		self._create_opening_roundoff_account(pi.company)
		pi.submit()
		actual = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pi.name, "is_opening": "Yes", "is_cancelled": False},
			fields=["account", "debit", "credit", "is_opening"],
			order_by="account,debit",
		)
		expected = [
			{"account": "Creditors - _TC", "debit": 0.0, "credit": 100.0, "is_opening": "Yes"},
			{"account": "Round Off for Opening - _TC", "debit": 0.02, "credit": 0.0, "is_opening": "Yes"},
			{"account": "Temporary Opening - _TC", "debit": 99.98, "credit": 0.0, "is_opening": "Yes"},
		]
		self.assertEqual(len(actual), 3)
		self.assertEqual(expected, actual)

	def test_last_purchase_rate(self):
		item = create_item("_Test Item For Last Purchase Rate from PI", is_stock_item=1)
		pi1 = make_purchase_invoice(item_code=item.item_code, qty=10, rate=100)
		item.reload()
		self.assertEqual(item.last_purchase_rate, 100)

		pi2 = make_purchase_invoice(item_code=item.item_code, qty=10, rate=200)
		item.reload()
		self.assertEqual(item.last_purchase_rate, 200)

		pi2.cancel()
		item.reload()
		self.assertEqual(item.last_purchase_rate, 100)

		pi1.cancel()
		item.reload()
		self.assertEqual(item.last_purchase_rate, 0)

	def test_invoice_against_returned_pr(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import (
			make_purchase_invoice as make_purchase_invoice_from_pr,
		)
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import (
			make_purchase_return_against_rejected_warehouse,
		)

		item = make_item("_Test Item For Invoice Against Returned PR", properties={"is_stock_item": 1}).name

		original_value = frappe.db.get_single_value(
			"Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"
		)
		frappe.db.set_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", 0)

		pr = make_purchase_receipt(item_code=item, qty=5, rejected_qty=5, rate=100)
		pr_return = make_purchase_return_against_rejected_warehouse(pr.name)
		pr_return.submit()

		pi = make_purchase_invoice_from_pr(pr.name)
		pi.save()
		self.assertEqual(pi.items[0].qty, 5.0)

		frappe.db.set_single_value(
			"Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", original_value
		)

	def test_trx_currency_debit_credit_for_high_precision(self):
		exc_rate = 0.737517516
		pi = make_purchase_invoice(
			currency="USD", conversion_rate=exc_rate, qty=1, rate=2000, do_not_save=True
		)
		pi.supplier = "_Test Supplier USD"
		pi.save().submit()

		expected = (
			("_Test Account Cost for Goods Sold - _TC", 1475.04, 0.0, 2000.0, 0.0, "USD", exc_rate),
			("_Test Payable USD - _TC", 0.0, 1475.04, 0.0, 2000.0, "USD", exc_rate),
		)

		actual = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": pi.name},
			fields=[
				"account",
				"debit",
				"credit",
				"debit_in_transaction_currency",
				"credit_in_transaction_currency",
				"transaction_currency",
				"transaction_exchange_rate",
			],
			order_by="account",
			as_list=1,
		)
		self.assertEqual(actual, expected)

	def test_prevents_fully_returned_invoice_with_zero_quantity(self):
		from erpnext.controllers.sales_and_purchase_return import StockOverReturnError, make_return_doc

		invoice = make_purchase_invoice(qty=10)

		return_doc = make_return_doc(invoice.doctype, invoice.name)
		return_doc.items[0].qty = -10
		return_doc.save().submit()

		return_doc = make_return_doc(invoice.doctype, invoice.name)
		return_doc.items[0].qty = 0

		self.assertRaises(StockOverReturnError, return_doc.save)

	def test_partial_returns_ignore_received_qty_without_update_stock(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		invoice = make_purchase_invoice(qty=10, received_qty=10)

		first_return = make_return_doc(invoice.doctype, invoice.name)
		first_return.items[0].qty = -4
		first_return.save().submit()

		self.assertEqual(first_return.items[0].received_qty, 0)

		# received_qty left on rows saved before it was reset without Update Stock
		frappe.db.set_value("Purchase Invoice Item", first_return.items[0].name, "received_qty", -10)

		second_return = make_return_doc(invoice.doctype, invoice.name)
		second_return.items[0].qty = -6
		second_return.save().submit()

		self.assertEqual(second_return.docstatus, 1)

	def test_apply_discount_on_grand_total(self):
		"""
		To test if after applying discount on grand total,
		the grand total is calculated correctly without any rounding errors
		"""
		invoice = make_purchase_invoice(qty=3, rate=100, do_not_save=True, do_not_submit=True)
		invoice.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 3,
				"rate": 50.3,
			},
		)
		invoice.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account VAT - _TC",
				"description": "VAT",
				"rate": 15,
			},
		)

		# the grand total here will be 518.54
		invoice.disable_rounded_total = 1
		# apply discount on grand total to adjust the grand total to 518
		invoice.discount_amount = 0.54

		invoice.save()

		# check if grand total is 518 and not something like 517.99 due to rounding errors
		self.assertEqual(invoice.grand_total, 518)

	def test_apply_discount_on_grand_total_with_previous_row_total_tax(self):
		"""
		To test if after applying discount on grand total,
		where the tax is calculated on previous row total, the grand total is calculated correctly
		"""

		invoice = make_purchase_invoice(qty=2, rate=100, do_not_save=True, do_not_submit=True)
		invoice.extend(
			"taxes",
			[
				{
					"charge_type": "Actual",
					"account_head": "_Test Account VAT - _TC",
					"description": "VAT",
					"tax_amount": 100,
				},
				{
					"charge_type": "On Previous Row Amount",
					"account_head": "_Test Account VAT - _TC",
					"description": "VAT",
					"row_id": 1,
					"rate": 10,
				},
				{
					"charge_type": "On Previous Row Total",
					"account_head": "_Test Account VAT - _TC",
					"description": "VAT",
					"row_id": 1,
					"rate": 10,
				},
			],
		)

		# the total here will be 340, so applying 40 discount
		invoice.discount_amount = 40
		invoice.save()

		self.assertEqual(invoice.grand_total, 300)

	def test_pr_pi_over_billing(self):
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import (
			make_purchase_invoice as make_purchase_invoice_from_pr,
		)

		# Configure Buying Settings to allow rate change
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)

		pr = make_purchase_receipt(qty=10, rate=10)
		pi = make_purchase_invoice_from_pr(pr.name)

		pi.items[0].rate = 12

		# Test 1 - This will fail because over billing is not allowed
		self.assertRaises(frappe.ValidationError, pi.submit)

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 1)
		# Test 2 - This will now submit because over billing allowance is ignored when set_landed_cost_based_on_purchase_invoice_rate is checked
		pi.submit()

		frappe.db.set_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate", 0)
		frappe.db.set_single_value("Accounts Settings", "over_billing_allowance", 20)
		pi.cancel()
		pi = make_purchase_invoice_from_pr(pr.name)
		pi.items[0].rate = 12

		# Test 3 - This will now submit because over billing is allowed upto 20%
		pi.submit()

		pi.reload()
		pi.cancel()
		pi = make_purchase_invoice_from_pr(pr.name)
		pi.items[0].rate = 13

		# Test 4 - Since this PI is overbilled by 130% and only 120% is allowed, it will fail
		self.assertRaises(frappe.ValidationError, pi.submit)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 10})
	def test_pr_pi_billing_exactly_the_over_billing_allowance(self):
		pr = make_purchase_receipt(qty=10, rate=1000)
		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.items[0].qty = 11
		pi.submit()

		self.assertEqual(pi.docstatus, 1)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_receipt_over_billing_by_qty_when_landed_cost_follows_invoice_rate(self):
		pr = make_purchase_receipt(qty=100, rate=50)
		for qty in (25, 75):
			pi = create_purchase_invoice_from_receipt(pr.name)
			pi.items[0].qty = qty
			pi.items[0].rate = 200
			pi.submit()

		pr.reload()
		self.assertEqual(pr.status, "Completed")

		extra_invoice = frappe.copy_doc(pi)
		extra_invoice.items[0].qty = 100
		self.assertRaisesRegex(frappe.ValidationError, "Cannot overbill", extra_invoice.submit)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 1,
		},
	)
	def test_qty_over_billing_counts_billed_rejected_qty(self):
		pr = make_purchase_receipt(received_qty=100, qty=90, rejected_qty=10, rate=50)
		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.submit()
		self.assertEqual(pi.items[0].qty, 100)

		extra_invoice = frappe.copy_doc(pi)
		extra_invoice.items[0].qty = 50
		self.assertRaisesRegex(frappe.ValidationError, "Cannot overbill", extra_invoice.submit)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_non_updating_debit_note_gives_no_qty_billing_room(self):
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import make_debit_note

		pr = make_purchase_receipt(qty=100, rate=50)
		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -20
		debit_note.update_billed_amount_in_purchase_receipt = 0
		debit_note.submit()

		extra_invoice = frappe.copy_doc(pi)
		extra_invoice.items[0].qty = 20
		self.assertRaisesRegex(frappe.ValidationError, "Cannot overbill", extra_invoice.submit)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings(
		"Buying Settings", {"maintain_same_rate": 0, "bill_for_rejected_quantity_in_purchase_invoice": 0}
	)
	def test_non_updating_debit_note_capped_by_purchase_return(self):
		pr = make_purchase_receipt(qty=10, rate=100)
		purchase_return = make_purchase_receipt(qty=-2, rate=100, is_return=1, return_against=pr.name)
		debit_note = create_purchase_invoice_from_receipt(purchase_return.name)
		debit_note.update_billed_amount_in_purchase_receipt = 0

		debit_note.items[0].qty = -3
		self.assert_overbilled_in_both_billing_modes(debit_note)

		debit_note.items[0].qty = -2
		debit_note.submit()

		debit_note.items[0].qty = -1
		self.assert_overbilled_in_both_billing_modes(debit_note)

	def assert_overbilled_in_both_billing_modes(self, invoice):
		for qty_billing in (0, 1):
			with self.change_settings(
				"Buying Settings", {"set_landed_cost_based_on_purchase_invoice_rate": qty_billing}
			):
				self.assertRaisesRegex(
					frappe.ValidationError, "Cannot overbill", frappe.copy_doc(invoice).submit
				)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"maintain_same_rate": 0,
			"set_landed_cost_based_on_purchase_invoice_rate": 1,
			"bill_for_rejected_quantity_in_purchase_invoice": 0,
		},
	)
	def test_rate_only_debit_note_gives_no_qty_billing_room(self):
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import make_debit_note

		pr = make_purchase_receipt(qty=100, rate=50)
		pi = create_purchase_invoice_from_receipt(pr.name)
		pi.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -20
		debit_note.items[0].rate = 5
		debit_note.submit()

		extra_invoice = frappe.copy_doc(pi)
		extra_invoice.items[0].qty = 20
		self.assertRaisesRegex(frappe.ValidationError, "Cannot overbill", extra_invoice.submit)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"over_billing_allowance": 0})
	def test_non_stock_item_over_billing_against_po_is_blocked(self):
		service_item = create_item(
			"_Test Service Item Non Stock PI",
			is_stock_item=0,
			is_purchase_item=1,
		).name

		po = create_purchase_order(item_code=service_item, qty=5, rate=100, do_not_save=False)
		po.submit()

		pi = make_pi_from_po(po.name)
		pi.items[0].qty = 10  # overbill by 100 %
		pi.save()

		with self.assertRaises(frappe.ValidationError):
			pi.submit()

	def test_discount_percentage_not_set_when_amount_is_manually_set(self):
		pi = make_purchase_invoice(do_not_save=True)
		discount_amount = 7
		pi.discount_amount = discount_amount
		pi.save()
		self.assertEqual(pi.additional_discount_percentage, None)
		pi.set_posting_time = 1
		pi.posting_date = add_days(today(), -1)
		pi.save()
		self.assertEqual(pi.discount_amount, discount_amount)

	def test_returned_item_purchase_receipt(self):
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import (
			make_purchase_receipt as make_purchase_receipt_from_pi,
		)

		item = create_item("_Test Returned Item Purchase Receipt", is_stock_item=1)

		pi = make_purchase_invoice(item_code=item.name, qty=5, rate=100)

		return_pi = make_purchase_invoice(
			item_code=item.name,
			is_return=1,
			return_against=pi.name,
			qty=-5,
			do_not_submit=True,
		)

		return_pi.items[0].purchase_invoice_item = pi.items[0].name
		return_pi.submit()

		pr = make_purchase_receipt_from_pi(pi.name)
		self.assertFalse(pr.items)

	def test_receipt_is_net_of_debit_notes_at_a_fractional_conversion_factor(self):
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import make_debit_note
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import (
			make_purchase_receipt as make_purchase_receipt_from_pi,
		)
		from erpnext.stock.doctype.item.test_item import make_item

		conversion_factor = 0.083333333
		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "_Test UOM 1",
				"uoms": [{"uom": "Nos", "conversion_factor": conversion_factor}],
			}
		).name
		pi = make_purchase_invoice(item_code=item_code, update_stock=0, do_not_submit=True)
		pi.items[0].update({"uom": "Nos", "conversion_factor": conversion_factor, "qty": 12})
		pi.submit()
		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = -5
		debit_note.submit()

		receipt = make_purchase_receipt_from_pi(pi.name)
		self.assertEqual((receipt.items[0].qty, receipt.items[0].received_qty), (7, 7))

	def test_purchase_receipt_maps_qty_left_after_receipt_and_debit_note(self):
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import make_debit_note
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import (
			make_purchase_receipt as make_purchase_receipt_from_pi,
		)

		item = create_item("_Test Over Received Item Purchase Receipt", is_stock_item=1)
		pi = make_purchase_invoice(item_code=item.name, qty=10, rate=100)

		pr = make_purchase_receipt_from_pi(pi.name)
		pr.items[0].qty = pr.items[0].received_qty = 3
		pr.submit()

		debit_note = make_debit_note(pi.name)
		debit_note.items[0].qty = debit_note.items[0].received_qty = -4
		debit_note.submit()

		pr = make_purchase_receipt_from_pi(pi.name)
		self.assertEqual((pr.items[0].qty, pr.items[0].received_qty), (3, 3))

		pr.items[0].qty = pr.items[0].received_qty = 4
		pr.submit()
		self.assertFalse(make_purchase_receipt_from_pi(pi.name).items)

	def test_purchase_receipt_from_invoice_after_update_stock_turned_off(self):
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import (
			make_purchase_receipt as make_purchase_receipt_from_pi,
		)

		pi = make_purchase_invoice(update_stock=1, qty=5, do_not_submit=True)
		self.assertEqual(pi.items[0].received_qty, 5)

		pi.update_stock = 0
		pi.save()
		pi.submit()

		pr = make_purchase_receipt_from_pi(pi.name)
		self.assertEqual(pr.items[0].qty, 5)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"enable_common_party_accounting": True})
	def test_purchase_invoice_return_common_party_je_has_no_negative_amounts(self):
		from erpnext.accounts.doctype.opening_invoice_creation_tool.test_opening_invoice_creation_tool import (
			make_customer,
		)
		from erpnext.accounts.doctype.party_link.party_link import create_party_link
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		customer = make_customer(customer="_Test Common Party Return PI")
		supplier = create_supplier(supplier_name="_Test Common Party Return PI").name
		# Supplier must be secondary so get_common_party_link finds it via the PI's party_type
		party_link = create_party_link("Customer", customer, supplier)

		pi = make_purchase_invoice(supplier=supplier, parent_cost_center="_Test Cost Center - _TC")

		return_pi = make_return_doc(pi.doctype, pi.name)
		return_pi.submit()

		# JE for the return should credit the supplier (secondary/reconciliation) account
		# and debit the customer (primary) account — all positive amounts
		jv_accounts = frappe.get_all(
			"Journal Entry Account",
			filters={"reference_type": return_pi.doctype, "reference_name": return_pi.name, "docstatus": 1},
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

		# Supplier (secondary) account must be credited, not debited
		supplier_row = next(r for r in jv_accounts if r.account == pi.credit_to)
		self.assertGreater(supplier_row.credit_in_account_currency, 0)
		self.assertEqual(supplier_row.debit_in_account_currency, 0)

		party_link.delete()

	def test_purchase_invoice_cancellation_post_account_freezing_date(self):
		pi = make_purchase_invoice()
		frappe.db.set_value("Company", "_Test Company", "accounts_frozen_till_date", add_days(getdate(), 1))
		try:
			self.assertRaises(frappe.ValidationError, pi.cancel)
		finally:
			frappe.db.set_value("Company", "_Test Company", "accounts_frozen_till_date", None)


def set_advance_flag(company, flag, default_account):
	frappe.db.set_value(
		"Company",
		company,
		{
			"book_advance_payments_in_separate_party_account": flag,
			"default_advance_paid_account": default_account,
		},
	)


def check_gl_entries(
	doc,
	voucher_no,
	expected_gle,
	posting_date,
	voucher_type="Purchase Invoice",
	additional_columns=None,
):
	gl = frappe.qb.DocType("GL Entry")
	query = (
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

	if additional_columns:
		for col in additional_columns:
			query = query.select(gl[col])

	gl_entries = query.run(as_dict=True)

	for i, gle in enumerate(gl_entries):
		doc.assertEqual(expected_gle[i][0], gle.account)
		doc.assertEqual(expected_gle[i][1], gle.debit)
		doc.assertEqual(expected_gle[i][2], gle.credit)
		doc.assertEqual(getdate(expected_gle[i][3]), gle.posting_date)

		if additional_columns:
			j = 4
			for col in additional_columns:
				doc.assertEqual(expected_gle[i][j], gle[col])
				j += 1


def create_tax_witholding_category(category_name, company, account):
	from erpnext.accounts.utils import get_fiscal_year

	fiscal_year = get_fiscal_year(date=nowdate())

	return frappe.get_doc(
		{
			"doctype": "Tax Withholding Category",
			"name": category_name,
			"category_name": category_name,
			"accounts": [{"company": company, "account": account}],
			"rates": [
				{
					"from_date": fiscal_year[1],
					"to_date": fiscal_year[2],
					"tax_withholding_rate": 10,
					"single_threshold": 2500,
					"cumulative_threshold": 0,
				}
			],
		}
	).insert(ignore_if_duplicate=True)


def unlink_payment_on_cancel_of_invoice(enable=1):
	accounts_settings = frappe.get_doc("Accounts Settings")
	accounts_settings.unlink_payment_on_cancellation_of_invoice = enable
	accounts_settings.save()


def make_purchase_invoice(**args):
	pi = frappe.new_doc("Purchase Invoice")
	args = frappe._dict(args)
	pi.posting_date = args.posting_date or today()
	if args.posting_time:
		pi.posting_time = args.posting_time
	if args.update_stock:
		pi.update_stock = 1
	if args.is_paid:
		pi.is_paid = 1

	if args.cash_bank_account:
		pi.cash_bank_account = args.cash_bank_account

	pi.company = args.company or "_Test Company"
	pi.supplier = args.supplier or "_Test Supplier"
	pi.currency = args.currency or "INR"
	pi.conversion_rate = args.conversion_rate or 1
	pi.is_return = args.is_return
	pi.return_against = args.return_against
	pi.is_subcontracted = args.is_subcontracted or 0
	pi.supplier_warehouse = args.supplier_warehouse or "_Test Warehouse 1 - _TC"
	pi.cost_center = args.parent_cost_center

	bundle_id = None
	if not args.use_serial_batch_fields and (args.get("batch_no") or args.get("serial_no")):
		batches = {}
		qty = args.qty if args.qty is not None else 5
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
					"voucher_type": "Purchase Invoice",
					"serial_nos": serial_nos,
					"type_of_transaction": "Inward",
					"posting_date": args.posting_date or today(),
					"posting_time": args.posting_time,
				}
			)
		).name

	pi.append(
		"items",
		{
			"item_code": args.item or args.item_code or "_Test Item",
			"item_name": args.item_name,
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"qty": args.qty if args.qty is not None else 5,
			"received_qty": args.received_qty or 0,
			"rejected_qty": args.rejected_qty or 0,
			"rate": args.rate or 50,
			"price_list_rate": args.price_list_rate or 50,
			"expense_account": args.expense_account or "_Test Account Cost for Goods Sold - _TC",
			"discount_account": args.discount_account or None,
			"discount_amount": args.discount_amount or 0,
			"conversion_factor": 1.0,
			"serial_and_batch_bundle": bundle_id,
			"stock_uom": args.uom or "_Test UOM",
			"cost_center": args.cost_center or "_Test Cost Center - _TC",
			"project": args.project,
			"rejected_warehouse": args.rejected_warehouse or "",
			"asset_location": args.location or "",
			"allow_zero_valuation_rate": args.get("allow_zero_valuation_rate") or 0,
			"use_serial_batch_fields": args.get("use_serial_batch_fields") or 0,
			"batch_no": args.get("batch_no") if args.get("use_serial_batch_fields") else "",
			"serial_no": args.get("serial_no") if args.get("use_serial_batch_fields") else "",
		},
	)

	if args.get_taxes_and_charges:
		taxes = get_taxes()
		for tax in taxes:
			pi.append("taxes", tax)

	if not args.do_not_save:
		pi.insert()
		if not args.do_not_submit:
			pi.submit()
	return pi


def make_fully_rejected_stock_invoice():
	"""A stock updating invoice that rejects both units of its only row, at 100 each."""
	from erpnext.stock.doctype.item.test_item import make_item
	from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

	company = "_Test Company with perpetual inventory"
	rejected_warehouse = create_warehouse("_Test Fully Rejected Invoice Warehouse", company=company)
	pi = make_purchase_invoice(
		company=company,
		item_code=make_item(properties={"is_stock_item": 1}).name,
		warehouse="Stores - TCP1",
		qty=0,
		rejected_qty=2,
		received_qty=2,
		rate=100,
		rejected_warehouse=rejected_warehouse,
		update_stock=1,
		cost_center="Main - TCP1",
		do_not_save=True,
	)
	pi.submit()
	return pi


def make_internal_transfer_invoice():
	"""A stock updating internal transfer invoice of 6 Box (0.3356 Kg each, 100 per Kg), received
	from an in-transit warehouse."""
	from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_purchase_invoice
	from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
	from erpnext.stock.doctype.item.test_item import make_item
	from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
		prepare_data_for_internal_transfer,
	)
	from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

	prepare_data_for_internal_transfer()
	company = "_Test Company with perpetual inventory"
	from_warehouse = create_warehouse("_Test Invoice Transfer From", company=company)
	item = make_item(
		properties={"is_stock_item": 1, "stock_uom": "Kg"},
		uoms=[{"uom": "Box", "conversion_factor": 0.3356}],
	).name
	make_purchase_receipt(
		item_code=item, company=company, warehouse=from_warehouse, qty=10, rate=100, uom="Kg"
	)

	si = create_sales_invoice(
		company=company,
		customer="_Test Internal Customer 2",
		item_code=item,
		qty=6,
		rate=33.56,
		warehouse=from_warehouse,
		update_stock=1,
		cost_center="Main - TCP1",
		debit_to="Debtors - TCP1",
		income_account="Sales - TCP1",
		do_not_save=1,
	)
	si.items[0].update(
		{
			"uom": "Box",
			"conversion_factor": 0.3356,
			"target_warehouse": create_warehouse("_Test Invoice Transfer Transit", company=company),
		}
	)
	si.insert()
	si.submit()

	pi = make_inter_company_purchase_invoice(si.name)
	pi.update_stock = 1
	pi.items[0].warehouse = create_warehouse("_Test Invoice Transfer To", company=company)
	pi.items[0].expense_account = "Cost of Goods Sold - TCP1"
	pi.submit()
	return pi


def make_purchase_invoice_against_cost_center(**args):
	pi = frappe.new_doc("Purchase Invoice")
	args = frappe._dict(args)
	pi.posting_date = args.posting_date or today()
	if args.posting_time:
		pi.posting_time = args.posting_time
	if args.update_stock:
		pi.update_stock = 1
	if args.is_paid:
		pi.is_paid = 1

	if args.cash_bank_account:
		pi.cash_bank_account = args.cash_bank_account

	pi.company = args.company or "_Test Company"
	pi.cost_center = args.cost_center or "_Test Cost Center - _TC"
	pi.supplier = args.supplier or "_Test Supplier"
	pi.currency = args.currency or "INR"
	pi.conversion_rate = args.conversion_rate or 1
	pi.is_return = args.is_return
	pi.is_return = args.is_return
	pi.credit_to = args.return_against or "Creditors - _TC"
	pi.is_subcontracted = args.is_subcontracted or 0
	if args.supplier_warehouse:
		pi.supplier_warehouse = "_Test Warehouse 1 - _TC"

	bundle_id = None
	if args.get("batch_no") or args.get("serial_no"):
		batches = {}
		qty = args.qty or 5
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
					"voucher_type": "Purchase Receipt",
					"serial_nos": serial_nos,
					"posting_date": args.posting_date or today(),
					"posting_time": args.posting_time,
				}
			)
		).name

	pi.append(
		"items",
		{
			"item_code": args.item or args.item_code or "_Test Item",
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"qty": args.qty or 5,
			"received_qty": args.received_qty or 0,
			"rejected_qty": args.rejected_qty or 0,
			"rate": args.rate or 50,
			"conversion_factor": 1.0,
			"serial_and_batch_bundle": bundle_id,
			"stock_uom": "_Test UOM",
			"cost_center": args.cost_center or "_Test Cost Center - _TC",
			"project": args.project,
			"rejected_warehouse": args.rejected_warehouse or "",
		},
	)
	if not args.do_not_save:
		pi.insert()
		if not args.do_not_submit:
			pi.submit()
	return pi


def setup_provisional_accounting(**args):
	args = frappe._dict(args)
	create_item("_Test Non Stock Item", is_stock_item=0)
	company = args.company or "_Test Company"
	provisional_account = create_account(
		account_name=args.account_name or "Provision Account",
		parent_account=args.parent_account or "Current Liabilities - _TC",
		company=company,
	)
	toggle_provisional_accounting_setting(enable=1, company=company, provisional_account=provisional_account)


def toggle_provisional_accounting_setting(**args):
	args = frappe._dict(args)
	company = frappe.get_doc("Company", args.company or "_Test Company")
	company.enable_provisional_accounting_for_non_stock_items = args.enable or 0
	company.default_provisional_account = args.provisional_account
	company.save()
