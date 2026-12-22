# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from contextlib import contextmanager

import frappe
from frappe.utils import flt

import erpnext
from erpnext.accounts.default_accounts import INVENTORY, STOCK_ADJUSTMENT, set_default_account
from erpnext.accounts.doctype.account.test_account import create_account
from erpnext.accounts.doctype.coupon_code.test_coupon_code import test_create_test_data
from erpnext.accounts.doctype.mode_of_payment.test_mode_of_payment import (
	set_default_account_for_mode_of_payment,
)
from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import (
	make_closing_entry_from_opening,
)
from erpnext.accounts.doctype.pos_closing_entry.test_pos_closing_entry import init_user_and_profile
from erpnext.accounts.doctype.pos_invoice.pos_invoice import get_stock_availability, make_sales_return
from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.controllers.status_updater import OverAllowanceError
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_serial_nos_from_bundle,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.assertions import assert_raises_with_savepoint
from erpnext.tests.permission_test_utils import make_fenced_user
from erpnext.tests.utils import ERPNextTestSuite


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


class TestPOSInvoiceMergeLog(ERPNextTestSuite):
	def setUp(self):
		mode_of_payment = frappe.get_doc("Mode of Payment", "Bank Draft")
		self.test_user, self.pos_profile = init_user_and_profile()
		self.opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		set_default_account_for_mode_of_payment(mode_of_payment, "_Test Company", "_Test Bank - _TC")
		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")
		frappe.db.set_single_value("Selling Settings", "validate_selling_price", 0)

	def make_closing_entry(self):
		closing_entry = make_closing_entry_from_opening(self.opening_entry)
		closing_entry.insert().submit()
		return closing_entry

	def test_consolidated_invoice_creation(self):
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
		pos_inv3.append("payments", {"mode_of_payment": mode.name, "account": "Cash - _TC", "amount": 2300})
		pos_inv3.save()
		pos_inv3.submit()

		mode.enabled = 0
		mode.save()

		self.make_closing_entry()

		pos_inv.load_from_db()
		self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv.consolidated_invoice))

		pos_inv3.load_from_db()
		self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv3.consolidated_invoice))

		self.assertNotEqual(pos_inv.consolidated_invoice, pos_inv3.consolidated_invoice)

		consolidated = frappe.get_doc("Sales Invoice", pos_inv3.consolidated_invoice)
		self.assertEqual(consolidated.docstatus, 1)
		self.assertTrue(any(payment.mode_of_payment == mode.name for payment in consolidated.payments))

	def test_consolidation_preserves_stock_returned_before_resale(self):
		for customer in ("_Test Customer", "_Test Customer 2"):
			with (
				self.subTest(customer=customer),
				self.change_settings("Stock Settings", {"allow_negative_stock": 0}),
				perpetual_inventory("_Test Company"),
			):
				with self.set_user("Administrator"):
					company = frappe.get_doc("Company", "_Test Company")
					company.enable_perpetual_inventory = 1
					company.set_default_account(INVENTORY, "Stock In Hand - _TC")
					company.set_default_account(STOCK_ADJUSTMENT, "Stock Adjustment - _TC")
					company.save()
					item = make_item("_Test POS Returned Stock", {"is_stock_item": 1})
					stock_entry = make_stock_entry(
						item_code=item.name,
						qty=2,
						rate=50,
						to_warehouse="_Test Warehouse - _TC",
						expense_account="Stock Adjustment - _TC",
					)

				first_sale = sell_over_the_counter([(item.name, 1, 100)], customer=customer)
				second_sale = sell_over_the_counter([(item.name, 1, 100)])
				credit_note = refund_over_the_counter(second_sale)
				last_sale = sell_over_the_counter([(item.name, 1, 100)], customer=customer)

				closing_entry = self.make_closing_entry()
				for invoice in (first_sale, second_sale, credit_note, last_sale):
					invoice.reload()
					self.assertTrue(invoice.consolidated_invoice)
				self.assertEqual(
					first_sale.consolidated_invoice == second_sale.consolidated_invoice,
					customer == second_sale.customer,
				)
				self.assertNotEqual(first_sale.consolidated_invoice, last_sale.consolidated_invoice)
				consolidated_return = frappe.get_doc("Sales Invoice", credit_note.consolidated_invoice)
				self.assertEqual(consolidated_return.return_against, second_sale.consolidated_invoice)
				self.assertEqual(consolidated_return.posting_time, credit_note.posting_time)
				self.assertEqual(
					frappe.db.get_value(
						"Bin",
						{"item_code": item.name, "warehouse": "_Test Warehouse - _TC"},
						"actual_qty",
					),
					0,
				)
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
				self.assertEqual(
					frappe.db.get_value(
						"Bin",
						{"item_code": item.name, "warehouse": "_Test Warehouse - _TC"},
						"actual_qty",
					),
					2,
				)
				for invoice in (credit_note, last_sale, second_sale, first_sale):
					invoice.reload().cancel()
				with self.set_user("Administrator"):
					stock_entry.cancel()

	def test_consolidation_without_sales_invoice_permissions(self):
		role = "_Test POS Consolidation " + frappe.generate_hash(length=10)
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
		for doctype, ptypes in {
			"POS Invoice": ("read", "create", "write", "submit"),
			"POS Closing Entry": ("read", "create", "write", "submit", "cancel"),
			"POS Opening Entry": ("read", "write", "submit"),
			"POS Profile": ("read",),
			"Sales Invoice": ("read",),
		}.items():
			frappe.permissions.add_permission(doctype, role)
			for ptype in ptypes:
				frappe.permissions.update_permission_property(doctype, role, 0, ptype, 1)
		self.addCleanup(frappe.clear_cache)
		user = make_fenced_user("pos-consolidation@example.com", [role, "Sales User"])

		sale = sell_over_the_counter([("_Test Item", 1, 300)])
		credit_note = refund_over_the_counter(sale)
		for invoice in (sale, credit_note):
			frappe.db.set_value("POS Invoice", invoice.name, "owner", user)
		frappe.db.set_value("POS Opening Entry", self.opening_entry.name, "user", user)
		self.opening_entry.user = user

		with self.set_user(user):
			self.assertTrue(frappe.has_permission("POS Invoice", "submit"))
			self.assertFalse(frappe.has_permission("Sales Invoice", "submit"))

			closing_entry = make_closing_entry_from_opening(self.opening_entry)
			self.assertEqual(len(closing_entry.pos_invoices), 2)
			closing_entry.insert()
			closing_entry.submit()

			for invoice in (sale, credit_note):
				invoice.reload()
				self.assertTrue(invoice.consolidated_invoice)
				consolidated = frappe.get_doc("Sales Invoice", invoice.consolidated_invoice)
				self.assertEqual(consolidated.docstatus, 1)
				self.assertEqual(consolidated.is_return, invoice.is_return)

			consolidated_invoices = [invoice.consolidated_invoice for invoice in (sale, credit_note)]
			with self.set_user("Administrator"):
				unrelated_invoice = create_sales_invoice()
			frappe.db.set_value(
				"POS Invoice", credit_note.name, "consolidated_invoice", unrelated_invoice.name
			)
			with assert_raises_with_savepoint(self, frappe.PermissionError):
				closing_entry.reload().cancel()
			self.assertEqual(frappe.db.get_value("Sales Invoice", unrelated_invoice.name, "docstatus"), 1)

			frappe.db.set_value(
				"POS Invoice", credit_note.name, "consolidated_invoice", consolidated_invoices[1]
			)
			closing_entry.reload().cancel()
			for name in consolidated_invoices:
				self.assertEqual(frappe.db.get_value("Sales Invoice", name, "docstatus"), 2)

	def make_linked_pos_invoice(self, so, qty, customer=None, do_not_save=False):
		pos_inv = create_pos_invoice(
			item=so.items[0].item_code, qty=qty, rate=300, customer=customer, do_not_save=1
		)
		pos_inv.items[0].sales_order = so.name
		pos_inv.items[0].so_detail = so.items[0].name
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 300 * qty})
		if not do_not_save:
			pos_inv.insert().submit()
		return pos_inv

	def consolidate(self, pos_inv):
		frappe.get_doc(
			{
				"doctype": "POS Invoice Merge Log",
				"company": pos_inv.company,
				"customer": pos_inv.customer,
				"posting_date": pos_inv.posting_date,
				"posting_time": pos_inv.posting_time,
				"pos_invoices": [{"pos_invoice": pos_inv.name}],
			}
		).insert().submit()

	def make_sales_order_with_stock(self, reserve_stock=0):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item = make_item("_Test POS Sales Order Link Item", {"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		so = make_sales_order(item_code=item, qty=2, rate=300, do_not_submit=True)
		so.reserve_stock = reserve_stock
		so.submit()
		return so

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"enable_stock_reservation": 1,
			"auto_reserve_serial_and_batch": 1,
			"auto_create_serial_and_batch_bundle_for_outward": 1,
			"allow_negative_stock": 0,
		},
	)
	def test_linked_pos_invoice_delivers_the_stock_its_sales_order_reserved(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		def reserved_entries(so):
			sre = frappe.db.get_value("Stock Reservation Entry", {"voucher_no": so.name})
			return sre, frappe.get_all("Serial and Batch Entry", {"parent": sre}, pluck="batch_no")

		def picked(pos_inv, field):
			return sorted(
				frappe.get_all(
					"Serial and Batch Entry",
					{"parent": pos_inv.items[0].serial_and_batch_bundle},
					pluck=field,
				)
			)

		plain = make_item("_Test POS Reserved Plain Item", {"is_stock_item": 1}).name
		batched = make_item(
			"_Test POS Reserved Batch Item",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PRB-.#####",
			},
		).name
		serial = make_item(
			"_Test POS Reserved Serial Item",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "PRS-.#####"},
		).name

		orders = {}
		for item in (plain, batched, serial):
			make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=2, basic_rate=100)
			so = make_sales_order(item_code=item, qty=2, rate=300, do_not_submit=True)
			so.reserve_stock = 1
			orders[item] = so.submit()

		# a free batch received later must not be picked before the reserved one
		make_stock_entry(item_code=batched, target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		reserved_serials = sorted(frappe.get_all("Serial No", {"item_code": serial}, pluck="name"))

		sales = {item: self.make_linked_pos_invoice(so, qty=2) for item, so in orders.items()}
		self.assertEqual(picked(sales[batched], "batch_no"), reserved_entries(orders[batched])[1])
		self.assertEqual(picked(sales[serial], "serial_no"), reserved_serials)

		self.make_closing_entry()
		for so in orders.values():
			sre = reserved_entries(so)[0]
			self.assertEqual(frappe.db.get_value("Stock Reservation Entry", sre, "delivered_qty"), 2)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"enable_stock_reservation": 1,
			"auto_reserve_serial_and_batch": 1,
			"auto_create_serial_and_batch_bundle_for_outward": 1,
			"allow_negative_stock": 0,
		},
	)
	def test_sale_picks_the_batch_qty_its_order_row_reserved(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos

		def make_order(item, qty):
			so = make_sales_order(item_code=item, qty=qty, rate=300, do_not_submit=True)
			so.reserve_stock = 1
			return so.submit()

		def picked(pos_inv):
			return frappe.get_all(
				"Serial and Batch Entry",
				{"parent": pos_inv.items[0].serial_and_batch_bundle},
				["batch_no", "qty"],
				order_by="batch_no",
			)

		def make_batch_item(name, series):
			return make_item(
				name,
				{"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1, "batch_number_series": series},
			).name

		# a pending sale of one order is not counted twice against another order's share of the batch
		item = make_batch_item("_Test POS Shared Batch Item", "PSH-.#####")
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=4, basic_rate=100)
		batch = frappe.db.get_value("Batch", {"item": item})
		first, second = make_order(item, 2), make_order(item, 2)
		self.make_linked_pos_invoice(first, qty=2)

		# a reservation left out of what is subtracted gives no credit either
		first_reservation = frappe.db.get_value("Stock Reservation Entry", {"voucher_no": first.name})
		free_batches = get_auto_batch_nos(
			frappe._dict(
				item_code=item, warehouse="_Test Warehouse - _TC", ignore_voucher_nos=[first_reservation]
			)
		)
		self.assertEqual(free_batches, [])

		self.assertEqual(
			picked(self.make_linked_pos_invoice(second, qty=2)), [{"batch_no": batch, "qty": -2}]
		)

		# an older pending sale whose order row belongs to another order holds no part of that reservation
		item = make_batch_item("_Test POS Mismatched Batch Item", "PSM-.#####")
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=4, basic_rate=100)
		reserved_order = make_order(item, 2)
		other_order = make_sales_order(item_code=item, qty=2, rate=300)
		sale = self.make_linked_pos_invoice(other_order, qty=2)
		frappe.db.set_value("POS Invoice Item", sale.items[0].name, "so_detail", reserved_order.items[0].name)
		free_batches = get_auto_batch_nos(frappe._dict(item_code=item, warehouse="_Test Warehouse - _TC"))
		self.assertEqual(free_batches, [])

		# a row that reserved one unit in each of two batches takes those units, not a free one
		item = make_batch_item("_Test POS Split Batch Item", "PSP-.#####")
		for _i in range(2):
			make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		batches = sorted(frappe.get_all("Batch", {"item": item}, pluck="name"))
		so = make_order(item, 2)
		make_stock_entry(
			item_code=item, target="_Test Warehouse - _TC", qty=1, basic_rate=100, batch_no=batches[0]
		)
		picked_batches = get_auto_batch_nos(
			frappe._dict(
				item_code=item,
				warehouse="_Test Warehouse - _TC",
				qty=2,
				sabb_voucher_type="Delivery Note",
				sales_order_item=so.items[0].name,
				pick_reserved_items=True,
			)
		)
		self.assertEqual(
			sorted((d.batch_no, d.qty) for d in picked_batches), [(batches[0], 1), (batches[1], 1)]
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_consolidated_invoice_delivers_and_bills_linked_sales_order(self):
		so = self.make_sales_order_with_stock(reserve_stock=1)
		pos_inv = self.make_linked_pos_invoice(so, qty=2)

		closing_entry = self.make_closing_entry()

		pos_inv.load_from_db()
		row = frappe.db.get_value(
			"Sales Invoice Item",
			{"parent": pos_inv.consolidated_invoice},
			["sales_order", "so_detail"],
			as_dict=True,
		)
		self.assertEqual((row.sales_order, row.so_detail), (so.name, so.items[0].name))

		so.load_from_db()
		self.assertEqual((so.items[0].delivered_qty, so.per_delivered, so.per_billed), (2, 100, 100))
		reservation = {"voucher_detail_no": so.items[0].name, "docstatus": 1}
		self.assertEqual(frappe.db.get_value("Stock Reservation Entry", reservation, "delivered_qty"), 2)

		# cancelling the closing hands the order and its reservation back
		closing_entry.cancel()
		so.load_from_db()
		self.assertEqual((so.items[0].delivered_qty, so.per_billed), (0, 0))
		self.assertEqual(frappe.db.get_value("Stock Reservation Entry", reservation, "delivered_qty"), 0)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_consolidated_bundle_sale_delivers_its_component_reservation(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.packed_item.test_packed_item import create_product_bundle

		with self.set_user("Administrator"):
			bundle, _components = create_product_bundle(quantities=[2], warehouse="_Test Warehouse - _TC")
		so = make_sales_order(item_code=bundle, qty=2, rate=300, do_not_submit=True)
		so.reserve_stock = so.packed_items[0].reserve_stock = 1
		so.submit()
		reservation = {"voucher_detail_no": so.packed_items[0].name, "docstatus": 1}

		self.make_linked_pos_invoice(so, qty=2)
		closing_entry = self.make_closing_entry()

		so.load_from_db()
		self.assertEqual((so.items[0].delivered_qty, so.per_delivered, so.per_billed), (2, 100, 100))
		self.assertEqual(frappe.db.get_value("Stock Reservation Entry", reservation, "delivered_qty"), 4)

		closing_entry.cancel()
		so.load_from_db()
		self.assertEqual((so.items[0].delivered_qty, so.per_billed), (0, 0))
		self.assertEqual(frappe.db.get_value("Stock Reservation Entry", reservation, "delivered_qty"), 0)

	def test_consolidated_return_reverses_sales_order_delivery(self):
		so = self.make_sales_order_with_stock()
		pos_inv = self.make_linked_pos_invoice(so, qty=2)
		pos_return = make_sales_return(pos_inv.name)
		pos_return.paid_amount = pos_return.payments[0].amount = -600
		pos_return.submit()

		self.make_closing_entry()

		so.load_from_db()
		self.assertEqual((so.items[0].delivered_qty, so.items[0].returned_qty, so.per_delivered), (0, 2, 0))

	def test_return_made_in_sales_invoice_mode_reverses_sales_order_delivery(self):
		so = self.make_sales_order_with_stock()
		pos_inv = self.make_linked_pos_invoice(so, qty=2)
		self.consolidate(pos_inv)

		frappe.db.set_single_value("POS Settings", "invoice_type", "Sales Invoice")
		pos_return = make_sales_return(pos_inv.name)
		pos_return.paid_amount = pos_return.payments[0].amount = -600
		pos_return.submit()

		so.load_from_db()
		self.assertEqual((so.items[0].delivered_qty, so.items[0].returned_qty), (0, 2))

	def test_return_of_a_sale_consolidated_without_its_order_link_leaves_the_order_alone(self):
		so = self.make_sales_order_with_stock()
		pos_inv = create_pos_invoice(item=so.items[0].item_code, qty=2, rate=300, do_not_save=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 600})
		pos_inv.insert().submit()
		self.consolidate(pos_inv)
		# a link that consolidation dropped before order links were kept
		frappe.db.set_value(
			"POS Invoice Item", pos_inv.items[0].name, {"sales_order": so.name, "so_detail": so.items[0].name}
		)

		pos_return = make_sales_return(pos_inv.name)
		pos_return.paid_amount = pos_return.payments[0].amount = -600
		pos_return.submit()
		self.make_closing_entry()

		so.load_from_db()
		self.assertEqual((so.items[0].delivered_qty, so.items[0].returned_qty), (0, 0))

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "allow_negative_stock": 0}
	)
	def test_return_of_a_consolidated_sale_keeps_another_pending_sale_on_the_reservation(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item = make_item("_Test POS Return Hold Item", {"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		so = make_sales_order(item_code=item, qty=2, rate=300, do_not_submit=True)
		so.reserve_stock = 1
		so.submit()

		first = self.make_linked_pos_invoice(so, qty=1)
		self.consolidate(first)
		self.make_linked_pos_invoice(so, qty=1)
		refund_over_the_counter(first.reload())

		# the second sale takes the last reserved unit, so the returned unit is free
		self.assertEqual(get_stock_availability(item, "_Test Warehouse - _TC")[0], 1)
		sell_over_the_counter([(item, 1, 300)])

	def test_returns_with_different_billed_amount_flags_get_their_own_credit_notes(self):
		so = self.make_sales_order_with_stock()
		pos_inv = self.make_linked_pos_invoice(so, qty=2)
		for update_billed_amount in (1, 0):
			pos_return = make_sales_return(pos_inv.name)
			pos_return.items[0].qty = -1
			pos_return.update_billed_amount_in_sales_order = update_billed_amount
			pos_return.paid_amount = pos_return.payments[0].amount = -300
			pos_return.submit()

		self.make_closing_entry()

		# only the return set to update the billed amount lowers it
		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "billed_amt"), 300)

	def test_pos_invoice_refuses_sales_order_rows_consolidation_would_refuse(self):
		so = self.make_sales_order_with_stock()
		with self.subTest(case="another customer"):
			pos_inv = self.make_linked_pos_invoice(so, qty=1, customer="_Test Customer 2", do_not_save=True)
			self.assertRaises(frappe.ValidationError, pos_inv.insert)

		with self.subTest(case="closed order"):
			so.update_status("Closed")
			pos_inv = self.make_linked_pos_invoice(so, qty=1, do_not_save=True)
			self.assertRaises(frappe.ValidationError, pos_inv.insert)
			so.update_status("Draft")

		with self.subTest(case="row of another order"):
			other_so = self.make_sales_order_with_stock()
			pos_inv = self.make_linked_pos_invoice(so, qty=1, do_not_save=True)
			pos_inv.items[0].so_detail = other_so.items[0].name
			self.assertRaises(frappe.ValidationError, pos_inv.insert)

		with self.subTest(case="closed order row"):
			from erpnext.controllers.item_close import update_closed_status
			from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

			two_row_so = make_sales_order(
				item_code=so.items[0].item_code, qty=2, rate=300, do_not_submit=True
			)
			two_row_so.append(
				"items",
				{
					**two_row_so.items[0].as_dict(no_default_fields=True),
					"name": None,
					"item_code": "_Test Item",
				},
			)
			two_row_so.submit()
			update_closed_status("Sales Order", two_row_so.name, [two_row_so.items[0].name], 1)
			pos_inv = self.make_linked_pos_invoice(two_row_so, qty=1, do_not_save=True).insert()
			self.assertRaises(frappe.ValidationError, pos_inv.submit)

		with self.subTest(case="subcontracted order"):
			from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

			subcontracted_so = make_sales_order(
				is_subcontracted=1,
				item_list=[
					{"item_code": "Service Item 1", "qty": 1, "fg_item": "Basic FG Item", "fg_item_qty": 1}
				],
			)
			pos_inv = self.make_linked_pos_invoice(subcontracted_so, qty=1, do_not_save=True)
			self.assertRaisesRegex(frappe.ValidationError, "subcontracted", pos_inv.insert)

		with self.subTest(case="more than the order row has left"):
			self.make_linked_pos_invoice(so, qty=2)
			pos_inv = self.make_linked_pos_invoice(so, qty=1, do_not_save=True).insert()
			self.assertRaises(OverAllowanceError, pos_inv.submit)

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": 1})
	def test_pos_invoice_refuses_a_warehouse_the_order_did_not_reserve(self):
		so = self.make_sales_order_with_stock(reserve_stock=1)
		make_stock_entry(
			item_code=so.items[0].item_code, target="_Test Warehouse 1 - _TC", qty=2, basic_rate=100
		)

		pos_inv = self.make_linked_pos_invoice(so, qty=2, do_not_save=True)
		pos_inv.items[0].warehouse = "_Test Warehouse 1 - _TC"
		self.assertRaises(frappe.ValidationError, pos_inv.insert)

	def test_pending_pos_invoices_count_what_consolidation_delivers_and_bills(self):
		so = self.make_sales_order_with_stock()

		# the merge applies one update stock flag to all rows, so this invoice still delivers
		without_stock = self.make_linked_pos_invoice(so, qty=2, do_not_save=True)
		without_stock.update_stock = 0
		without_stock.items[0].rate = 50
		without_stock.payments[0].amount = 100
		without_stock.insert().submit()
		pos_inv = self.make_linked_pos_invoice(so, qty=1, do_not_save=True).insert()
		self.assertRaises(OverAllowanceError, pos_inv.submit)

		# and a sale without stock update still delivers what a pending stock sale left
		so = self.make_sales_order_with_stock()
		with_stock = self.make_linked_pos_invoice(so, qty=2, do_not_save=True)
		with_stock.items[0].rate = 50
		with_stock.payments[0].amount = 100
		with_stock.insert().submit()
		without_stock = self.make_linked_pos_invoice(so, qty=1, do_not_save=True)
		without_stock.update_stock = 0
		without_stock.items[0].rate = 50
		without_stock.payments[0].amount = 50
		without_stock.insert()
		self.assertRaises(OverAllowanceError, without_stock.submit)

		# a pending return frees nothing until its closing posts it
		so = self.make_sales_order_with_stock()
		sale = self.make_linked_pos_invoice(so, qty=2)
		pos_return = make_sales_return(sale.name)
		pos_return.update_billed_amount_in_sales_order = 1
		pos_return.paid_amount = pos_return.payments[0].amount = -600
		pos_return.submit()
		pos_inv = self.make_linked_pos_invoice(so, qty=2, do_not_save=True).insert()
		self.assertRaises(OverAllowanceError, pos_inv.submit)

	def test_order_link_without_its_row_is_not_carried_to_the_consolidated_invoice(self):
		so = self.make_sales_order_with_stock()
		pos_inv = self.make_linked_pos_invoice(so, qty=1, do_not_save=True)
		pos_inv.items[0].so_detail = None
		pos_inv.insert().submit()

		self.make_closing_entry()

		consolidated_invoice = frappe.db.get_value("POS Invoice", pos_inv.name, "consolidated_invoice")
		self.assertFalse(
			frappe.db.get_value("Sales Invoice Item", {"parent": consolidated_invoice}, "sales_order")
		)

	def test_subcontracted_order_link_of_a_legacy_sale_is_not_carried_to_the_consolidated_invoice(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		subcontracted_so = make_sales_order(
			is_subcontracted=1,
			item_list=[
				{"item_code": "Service Item 1", "qty": 1, "fg_item": "Basic FG Item", "fg_item_qty": 1}
			],
		)
		legacy_sale = self.make_linked_pos_invoice(subcontracted_so, qty=1, do_not_save=True)
		legacy_sale.items[0].sales_order = legacy_sale.items[0].so_detail = None
		legacy_sale.insert().submit()
		# a link set before POS refused subcontracted orders
		frappe.db.set_value(
			"POS Invoice Item",
			legacy_sale.items[0].name,
			{"sales_order": subcontracted_so.name, "so_detail": subcontracted_so.items[0].name},
		)
		so = self.make_sales_order_with_stock()
		linked_sale = self.make_linked_pos_invoice(so, qty=1)

		self.make_closing_entry()

		consolidated_invoice = frappe.db.get_value("POS Invoice", legacy_sale.name, "consolidated_invoice")
		links = frappe.get_all(
			"Sales Invoice Item",
			filters={"parent": consolidated_invoice},
			fields=["pos_invoice", "sales_order", "so_detail"],
		)
		self.assertEqual(
			{d.pos_invoice: (d.sales_order, d.so_detail) for d in links},
			{legacy_sale.name: (None, None), linked_sale.name: (so.name, so.items[0].name)},
		)

	def test_consolidation_keeps_order_link_with_invoice_discount_and_same_rate_rule(self):
		so = self.make_sales_order_with_stock()
		with self.change_settings(
			"Selling Settings", {"maintain_same_sales_rate": 1, "maintain_same_rate_action": "Stop"}
		):
			pos_inv = self.make_linked_pos_invoice(so, qty=2, do_not_save=True)
			pos_inv.additional_discount_percentage = 10
			pos_inv.payments[0].amount = 540
			pos_inv.insert().submit()

			self.make_closing_entry()

		so.load_from_db()
		self.assertEqual((so.per_delivered, so.items[0].billed_amt), (100, 540))

	def test_consolidation_for_customer_on_hold(self):
		pos_inv = create_pos_invoice(rate=300, do_not_submit=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 300})
		pos_inv.save()
		pos_inv.submit()
		frappe.db.set_value("Customer", pos_inv.customer, "on_hold", 1)

		self.make_closing_entry()

		pos_inv.load_from_db()
		self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv.consolidated_invoice))

	def test_consolidation_and_return_do_not_consume_coupon_again(self):
		test_create_test_data()
		frappe.db.set_value("Coupon Code", "SAVE30", {"used": 0, "maximum_use": 1})
		invoice = create_pos_invoice(rate=300, do_not_submit=1)
		invoice.coupon_code = "SAVE30"
		invoice.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 300})
		invoice.save().submit()
		self.assertEqual(frappe.db.get_value("Coupon Code", "SAVE30", "used"), 1)

		credit_note = make_sales_return(invoice.name)
		credit_note.insert().submit()
		self.assertEqual(credit_note.coupon_code, "SAVE30")
		self.assertEqual(frappe.db.get_value("Coupon Code", "SAVE30", "used"), 1)

		closing_entry = self.make_closing_entry()
		invoice.reload()
		self.assertEqual(
			frappe.db.get_value("Sales Invoice", invoice.consolidated_invoice, "coupon_code"), "SAVE30"
		)
		self.assertEqual(frappe.db.get_value("Coupon Code", "SAVE30", "used"), 1)

		closing_entry.cancel()
		self.assertEqual(frappe.db.get_value("Coupon Code", "SAVE30", "used"), 1)
		credit_note.reload().cancel()
		self.assertEqual(frappe.db.get_value("Coupon Code", "SAVE30", "used"), 1)
		invoice.reload().cancel()
		self.assertEqual(frappe.db.get_value("Coupon Code", "SAVE30", "used"), 0)

	def test_consolidated_credit_note_creation(self):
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
		pos_inv_cn.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": -100})
		pos_inv_cn.append(
			"payments", {"mode_of_payment": "Bank Draft", "account": "_Test Bank - _TC", "amount": -200}
		)
		pos_inv_cn.paid_amount = -300
		pos_inv_cn.submit()

		self.make_closing_entry()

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

	def test_consolidated_invoice_item_taxes(self):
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

		self.make_closing_entry()

		inv.load_from_db()

		consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)

		expected_item_wise_tax_details = [
			{
				"item_row": consolidated_invoice.items[0].name,
				"tax_row": consolidated_invoice.taxes[0].name,
				"rate": 9.0,
				"amount": 9.0,
				"taxable_amount": 100.0,
			},
			{
				"item_row": consolidated_invoice.items[1].name,
				"tax_row": consolidated_invoice.taxes[0].name,
				"rate": 5.0,
				"amount": 5.0,
				"taxable_amount": 100.0,
			},
		]

		actual = [
			{
				"item_row": d.item_row,
				"tax_row": d.tax_row,
				"rate": d.rate,
				"amount": d.amount,
				"taxable_amount": d.taxable_amount,
			}
			for d in consolidated_invoice.get("item_wise_tax_details")
		]

		self.assertEqual(actual, expected_item_wise_tax_details)

	def test_consolidated_invoice_keeps_pos_invoice_without_taxes(self):
		self.pos_profile.taxes_and_charges = "_Test Sales Taxes and Charges Template - _TC"
		self.pos_profile.save()

		pos_inv = create_pos_invoice(qty=1, rate=100, do_not_save=True)
		pos_inv.set("taxes", [])
		pos_inv.taxes_and_charges = None
		pos_inv.run_method("calculate_taxes_and_totals")
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
		pos_inv.paid_amount = pos_inv.base_paid_amount = 100
		pos_inv.insert()
		pos_inv.submit()

		self.make_closing_entry()

		pos_inv.load_from_db()
		consolidated_invoice = frappe.get_doc("Sales Invoice", pos_inv.consolidated_invoice)

		self.assertFalse(consolidated_invoice.get("taxes"))
		self.assertEqual(consolidated_invoice.grand_total, 100)
		self.assertEqual(consolidated_invoice.outstanding_amount, 0)

	def test_consolidation_round_off_error_1(self):
		"""
		Test round off error in consolidated invoice creation if POS Invoice has inclusive tax
		"""

		make_stock_entry(
			to_warehouse="_Test Warehouse - _TC",
			item_code="_Test Item",
			rate=8000,
			qty=10,
		)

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

		self.make_closing_entry()

		inv.load_from_db()
		consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
		self.assertEqual(consolidated_invoice.outstanding_amount, 0)
		self.assertEqual(consolidated_invoice.status, "Paid")

	def test_consolidation_round_off_error_2(self):
		"""
		Test the same case as above but with an Unpaid POS Invoice
		"""
		make_stock_entry(
			to_warehouse="_Test Warehouse - _TC",
			item_code="_Test Item",
			rate=8000,
			qty=10,
		)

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

		self.make_closing_entry()

		inv.load_from_db()
		consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
		self.assertNotEqual(consolidated_invoice.outstanding_amount, 800)
		self.assertEqual(consolidated_invoice.status, "Paid")

	@ERPNextTestSuite.change_settings("Accounts Settings", {"round_row_wise_tax": 0})
	@ERPNextTestSuite.change_settings(
		"System Settings", {"number_format": "#,###.###", "currency_precision": 3, "float_precision": 3}
	)
	def test_consolidation_round_off_error_3(self):
		make_stock_entry(
			to_warehouse="_Test Warehouse - _TC",
			item_code="_Test Item",
			rate=8000,
			qty=10,
		)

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

		self.make_closing_entry()

		inv.load_from_db()
		consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
		self.assertEqual(consolidated_invoice.status, "Return")
		self.assertEqual(consolidated_invoice.net_total, -273.044)
		self.assertEqual(consolidated_invoice.total_taxes_and_charges, -40.956)
		self.assertEqual(consolidated_invoice.grand_total, -314)
		self.assertEqual(consolidated_invoice.rounding_adjustment, 0)
		self.assertEqual(consolidated_invoice.outstanding_amount, 0)

	def test_consolidation_rounding_adjustment(self):
		"""
		Test if the rounding adjustment is calculated correctly
		"""
		make_stock_entry(
			to_warehouse="_Test Warehouse - _TC",
			item_code="_Test Item",
			rate=8000,
			qty=10,
		)

		inv = create_pos_invoice(qty=1, rate=69.5, do_not_save=True)
		inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 70})
		inv.insert()
		inv.submit()

		inv2 = create_pos_invoice(qty=1, rate=59.5, do_not_save=True)
		inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 60})
		inv2.insert()
		inv2.submit()

		self.make_closing_entry()

		inv.load_from_db()
		consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
		self.assertEqual(consolidated_invoice.rounding_adjustment, 1)

	def test_consolidation_keeps_change_adjustment(self):
		account = create_account(
			account_name="_Test Change Adjustment",
			parent_account="Indirect Income - _TC",
			company="_Test Company",
		)
		frappe.db.set_value("POS Profile", self.pos_profile.name, "change_adjustment_account", account)
		make_stock_entry(to_warehouse="_Test Warehouse - _TC", item_code="_Test Item", rate=100, qty=10)

		# 195 paid with 200, and the customer leaves the change
		inv = create_pos_invoice(qty=1, rate=195, do_not_save=True)
		inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 200})
		inv.change_adjustment = 5
		inv.insert()
		self.assertEqual(inv.change_amount, 0)
		inv.submit()

		self.make_closing_entry()

		inv.load_from_db()
		consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
		self.assertEqual(consolidated_invoice.change_amount, 0)
		self.assertEqual(consolidated_invoice.change_adjustment, 5)
		self.assertEqual(consolidated_invoice.outstanding_amount, 0)
		self.assertEqual(
			frappe.db.get_value(
				"GL Entry",
				{"voucher_no": consolidated_invoice.name, "account": account, "is_cancelled": 0},
				"credit",
			),
			5,
		)

	def test_consolidation_splits_change_adjustment_accounts(self):
		accounts = [
			create_account(account_name=name, parent_account="Indirect Income - _TC", company="_Test Company")
			for name in ("_Test Change Adjustment", "_Test Change Adjustment 2")
		]
		make_stock_entry(to_warehouse="_Test Warehouse - _TC", item_code="_Test Item", rate=100, qty=10)

		invoices = []
		for account, change_adjustment in zip(accounts, (5, 2), strict=True):
			inv = create_pos_invoice(qty=1, rate=195, do_not_save=True)
			inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 200})
			inv.change_adjustment = change_adjustment
			inv.change_adjustment_account = account
			inv.insert()
			inv.submit()
			invoices.append(inv)

		self.make_closing_entry()

		# each account keeps its own adjustment instead of the last account taking both
		for inv, account, change_adjustment in zip(invoices, accounts, (5, 2), strict=True):
			inv.load_from_db()
			consolidated_invoice = frappe.get_doc("Sales Invoice", inv.consolidated_invoice)
			self.assertEqual(consolidated_invoice.change_adjustment_account, account)
			self.assertEqual(consolidated_invoice.change_adjustment, change_adjustment)
		self.assertNotEqual(invoices[0].consolidated_invoice, invoices[1].consolidated_invoice)

	def test_merge_log_refuses_mixed_change_adjustment_accounts(self):
		accounts = [
			create_account(account_name=name, parent_account="Indirect Income - _TC", company="_Test Company")
			for name in ("_Test Change Adjustment", "_Test Change Adjustment 2")
		]
		make_stock_entry(to_warehouse="_Test Warehouse - _TC", item_code="_Test Item", rate=100, qty=10)

		invoices = []
		for account, change_adjustment in zip(accounts, (5, 2), strict=True):
			inv = create_pos_invoice(qty=1, rate=195, do_not_save=True)
			inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 200})
			inv.change_adjustment = change_adjustment
			inv.change_adjustment_account = account
			inv.insert()
			inv.submit()
			invoices.append(inv)

		merge_log = frappe.get_doc(
			{
				"doctype": "POS Invoice Merge Log",
				"company": "_Test Company",
				"posting_date": frappe.utils.nowdate(),
				"posting_time": frappe.utils.nowtime(),
				"customer": invoices[0].customer,
				"pos_invoices": [{"pos_invoice": inv.name} for inv in invoices],
			}
		)
		self.assertRaisesRegex(frappe.ValidationError, "different accounts", merge_log.insert)

	def test_serial_no_case_1(self):
		"""
		Create a POS Invoice with serial no
		Create a Return Invoice with serial no
		Create a POS Invoice with serial no again
		Consolidate the invoices

		The first POS Invoice should be consolidated with a separate single Merge Log
		The second and third POS Invoice should be consolidated with a single Merge Log
		"""

		self.load_test_records("Stock Entry")
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item

		se = make_serialized_item(self)
		serial_no = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)[0]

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

		self.make_closing_entry()

		pos_inv.load_from_db()
		pos_inv2.load_from_db()

		self.assertNotEqual(pos_inv.consolidated_invoice, pos_inv2.consolidated_invoice)

	def test_separate_consolidated_invoice_for_different_accounting_dimensions(self):
		"""
		Creating 3 POS Invoices where first POS Invoice has different Cost Center than the other two.
		Consolidate the Invoices.
		Check whether the first POS Invoice is consolidated with a separate Sales Invoice than the other two.
		Check whether the second and third POS Invoice are consolidated with the same Sales Invoice.
		"""
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center

		create_cost_center(cost_center_name="_Test POS Cost Center 1", is_group=0)

		pos_inv = create_pos_invoice(rate=300, do_not_submit=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 300})
		pos_inv.cost_center = "_Test POS Cost Center 1 - _TC"
		pos_inv.save()
		pos_inv.submit()

		pos_inv2 = create_pos_invoice(rate=3200, do_not_submit=1)
		pos_inv2.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 3200})
		pos_inv2.save()
		pos_inv2.submit()

		pos_inv3 = create_pos_invoice(rate=2300, do_not_submit=1)
		pos_inv3.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 2300})
		pos_inv3.save()
		pos_inv3.submit()

		self.make_closing_entry()

		pos_inv.load_from_db()
		self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv.consolidated_invoice))

		pos_inv2.load_from_db()
		self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv2.consolidated_invoice))

		pos_inv3.load_from_db()
		self.assertTrue(frappe.db.exists("Sales Invoice", pos_inv3.consolidated_invoice))

		self.assertNotEqual(pos_inv.consolidated_invoice, pos_inv3.consolidated_invoice)

		self.assertEqual(pos_inv2.consolidated_invoice, pos_inv3.consolidated_invoice)

	def test_company_in_pos_invoice_merge_log(self):
		"""
		Test if the company is fetched from POS Closing Entry
		"""
		pos_inv = create_pos_invoice(rate=300, do_not_submit=1)
		pos_inv.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 300})
		pos_inv.save()
		pos_inv.submit()

		closing_entry = self.make_closing_entry()

		self.assertTrue(frappe.db.exists("POS Invoice Merge Log", {"pos_closing_entry": closing_entry.name}))

		pos_merge_log_company = frappe.db.get_value(
			"POS Invoice Merge Log", {"pos_closing_entry": closing_entry.name}, "company"
		)
		self.assertEqual(pos_merge_log_company, closing_entry.company)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_consolidating_returns_priced_off_a_rounded_invoice_discount(self):
		"""A return works out its own share of an invoice-level discount, so rounding can leave
		it a minor unit above the sale's, and validate_returned_items then refuses it.

		Every shape that reaches a consolidated credit note goes through one closing entry:
		a split landing on a half minor unit, the same item on two rows so the rows can only
		be paired through sales_invoice_item, fewer units coming back than went out, and — as
		a control — a sale with no invoice-level discount to split at all.
		"""
		for item_code in ("_Test Item", "_Test Item 2"):
			make_stock_entry(to_warehouse="_Test Warehouse - _TC", item_code=item_code, rate=100, qty=40)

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

			self.make_closing_entry()

		for pos_invoice in [tied, repeated, oversold, undiscounted, *returns]:
			pos_invoice.load_from_db()
			self.assertTrue(
				frappe.db.exists("Sales Invoice", pos_invoice.consolidated_invoice),
				f"{pos_invoice.name} was not consolidated",
			)
			self.assertEqual(
				frappe.db.get_value("Sales Invoice", pos_invoice.consolidated_invoice, "outstanding_amount"),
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

	def test_consolidating_standalone_return_without_stock_history(self):
		set_default_account("_Test Company", INVENTORY, "Stock In Hand - _TC")
		item_code = make_item("_Test Standalone POS Return Item", {"is_stock_item": 1}).name
		pos_return = create_pos_invoice(item_code=item_code, qty=-1, rate=100, is_return=1, do_not_save=1)
		pos_return.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": -100})
		pos_return.paid_amount = pos_return.base_paid_amount = -100

		with perpetual_inventory("_Test Company"):
			self.assertRaises(frappe.ValidationError, pos_return.insert)

			pos_return.items[0].incoming_rate = 80
			pos_return.insert().submit()
			self.make_closing_entry()

		pos_return.load_from_db()
		credit_note = frappe.get_doc("Sales Invoice", pos_return.consolidated_invoice)
		self.assertEqual(credit_note.items[0].incoming_rate, 80)

	def test_consolidated_invoice_posts_redeemed_loyalty_amount(self):
		customer = "Test Loyalty Customer"
		frappe.db.set_value("Customer", customer, "loyalty_program", "Test Single Loyalty")

		earning_sale = create_pos_invoice(customer=customer, rate=10000, do_not_save=1)
		earning_sale.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 10000})
		earning_sale.insert().submit()

		redeeming_sale = create_pos_invoice(customer=customer, rate=10000, do_not_save=1)
		redeeming_sale.redeem_loyalty_points = 1
		redeeming_sale.loyalty_points = 10
		redeeming_sale.loyalty_amount = 10
		redeeming_sale.append(
			"payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 9990}
		)
		redeeming_sale.paid_amount = 10000
		redeeming_sale.submit()
		self.assertEqual(redeeming_sale.loyalty_amount, 10)

		self.make_closing_entry()

		consolidated_invoice = frappe.get_doc(
			"Sales Invoice", frappe.db.get_value("POS Invoice", redeeming_sale.name, "consolidated_invoice")
		)
		self.assertEqual(consolidated_invoice.loyalty_amount, 10)
		self.assertEqual(consolidated_invoice.outstanding_amount, 0)
		self.assertEqual(consolidated_invoice.status, "Paid")
		redemption_debit = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_no": consolidated_invoice.name,
				"account": consolidated_invoice.loyalty_redemption_account,
				"is_cancelled": 0,
			},
			pluck="debit",
		)
		self.assertEqual(redemption_debit, [10])
		self.assertEqual(
			sum(
				frappe.get_all(
					"Payment Ledger Entry",
					filters={"against_voucher_no": consolidated_invoice.name, "delinked": 0},
					pluck="amount",
				)
			),
			0,
		)

	def test_cancel_cancels_every_consolidated_credit_note(self):
		first_sale = sell_over_the_counter([("_Test Item", 2, 500)])
		self.make_closing_entry()
		self.opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		second_sale = sell_over_the_counter([("_Test Item", 2, 500)])
		self.make_closing_entry()
		self.opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		refund_over_the_counter(first_sale, qty=-1)
		refund_over_the_counter(second_sale, qty=-1)
		closing_entry = self.make_closing_entry()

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
		first_sale = sell_over_the_counter([("_Test Item", 2, 500)])
		self.make_closing_entry()
		self.opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		second_sale = sell_over_the_counter([("_Test Item", 2, 500)])
		self.make_closing_entry()
		self.opening_entry = create_opening_entry(self.pos_profile, self.test_user.name)

		refunds = [refund_over_the_counter(sale, qty=-1) for sale in (first_sale, second_sale)]
		self.make_closing_entry()

		for refund in refunds:
			credit_note = frappe.get_doc(
				"Sales Invoice", frappe.db.get_value("POS Invoice", refund.name, "consolidated_invoice")
			)
			self.assertRaisesRegex(
				frappe.ValidationError, "you need to cancel the POS Closing Entry", credit_note.cancel
			)

	def test_change_on_one_sale_is_not_netted_against_another_sale(self):
		self.pos_profile.allow_partial_payment = 1
		self.pos_profile.save()

		overpaid_sale = create_pos_invoice(rate=900, do_not_submit=1)
		overpaid_sale.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 1000})
		overpaid_sale.save().submit()
		self.assertEqual(overpaid_sale.change_amount, 100)

		underpaid_sale = create_pos_invoice(rate=500, do_not_submit=1)
		underpaid_sale.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 100})
		underpaid_sale.save().submit()

		self.make_closing_entry()

		consolidated_invoice = frappe.get_doc(
			"Sales Invoice", frappe.db.get_value("POS Invoice", overpaid_sale.name, "consolidated_invoice")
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
		self.pos_profile.allow_partial_payment = 1
		self.pos_profile.save()

		sales = []
		for _ in range(2):
			sale = create_pos_invoice(rate=1000, do_not_submit=1)
			sale.write_off_amount = 10
			sale.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 990})
			sale.save().submit()
			sales.append(sale)

		self.make_closing_entry()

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
		self.pos_profile.allow_partial_payment = 1
		self.pos_profile.save()

		part_paid_sale = create_pos_invoice(rate=100, do_not_submit=1)
		part_paid_sale.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 50})
		part_paid_sale.save().submit()
		self.assertEqual(part_paid_sale.outstanding_amount, 50)

		written_off_sale = create_pos_invoice(rate=100, do_not_submit=1)
		# the POS form sets the write-off from the flag
		written_off_sale.write_off_outstanding_amount_automatically = 1
		written_off_sale.write_off_amount = 0.5
		written_off_sale.append(
			"payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 99.5}
		)
		written_off_sale.save().submit()
		self.assertEqual(written_off_sale.outstanding_amount, 0)

		self.make_closing_entry()

		consolidated_invoice = frappe.get_doc(
			"Sales Invoice", frappe.db.get_value("POS Invoice", part_paid_sale.name, "consolidated_invoice")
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
		self.assertRaisesRegex(frappe.ValidationError, "Customer Group is mandatory", merge_log.insert)

		merge_log.customer_group = "_Test Customer Group 1"
		self.assertRaisesRegex(frappe.ValidationError, "is not in Customer Group", merge_log.insert)

		merge_log.customer_group = "All Customer Groups"
		merge_log.insert()

	def test_copy_of_consolidated_invoice_computes_its_own_change_amount(self):
		sale = create_pos_invoice(rate=900, do_not_submit=1)
		sale.append("payments", {"mode_of_payment": "Cash", "account": "Cash - _TC", "amount": 1000})
		sale.save().submit()
		self.make_closing_entry()

		consolidated_invoice = frappe.get_doc(
			"Sales Invoice", frappe.db.get_value("POS Invoice", sale.name, "consolidated_invoice")
		)
		self.assertEqual(consolidated_invoice.change_amount, 100)

		copied_invoice = frappe.copy_doc(consolidated_invoice)
		copied_invoice.change_amount = copied_invoice.base_change_amount = 0
		copied_invoice.calculate_taxes_and_totals()
		self.assertEqual(copied_invoice.change_amount, 100)
