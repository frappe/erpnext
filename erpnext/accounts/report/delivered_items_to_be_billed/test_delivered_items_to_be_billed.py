# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe

from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_delivery_note as make_dn_from_si
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return
from erpnext.accounts.report.delivered_items_to_be_billed.delivered_items_to_be_billed import execute
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice as make_si_from_so
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite


class TestDeliveredItemsToBeBilled(ERPNextTestSuite):
	def run_report(self, **extra):
		filters = frappe._dict(
			{
				"company": "_Test Company",
				"posting_date": "2026-06-30",
			}
		)
		filters.update(extra)
		return execute(filters)[1]

	def stock_up_item(self):
		make_stock_entry(
			item_code="_Test Item",
			target="Stores - _TC",
			qty=20,
			basic_rate=100,
			posting_date="2026-05-25",
		)

	def test_unbilled_delivery_note_appears(self):
		self.stock_up_item()
		dn = create_delivery_note(
			item_code="_Test Item",
			warehouse="Stores - _TC",
			qty=5,
			rate=300,
			customer="_Test Customer",
			posting_date="2026-06-01",
		)

		rows = self.run_report(delivery_note=dn.name)
		self.assertEqual(len(rows), 1)

		row = rows[0]
		self.assertEqual(row.name, dn.name)
		self.assertEqual(row.customer, "_Test Customer")
		self.assertEqual(row.item_code, "_Test Item")
		self.assertEqual(row.amount, 1500)
		self.assertEqual(row.billed_amount, 0)
		self.assertEqual(row.returned_amount, 0)
		self.assertEqual(row.pending_amount, 1500)

	def test_fully_billed_delivery_note_drops_out(self):
		self.stock_up_item()
		dn = create_delivery_note(
			item_code="_Test Item",
			warehouse="Stores - _TC",
			qty=5,
			rate=300,
			customer="_Test Customer",
			posting_date="2026-06-01",
		)

		self.assertEqual(len(self.run_report(delivery_note=dn.name)), 1)

		si = make_sales_invoice(dn.name)
		si.posting_date = "2026-06-02"
		si.set_posting_time = 1
		si.insert()
		si.submit()

		self.assertEqual(self.run_report(delivery_note=dn.name), [])

	def test_date_filter_excludes_later_delivery_notes(self):
		self.stock_up_item()
		dn = create_delivery_note(
			item_code="_Test Item",
			warehouse="Stores - _TC",
			qty=5,
			rate=300,
			customer="_Test Customer",
			posting_date="2026-07-15",
		)

		rows = self.run_report(delivery_note=dn.name, posting_date="2026-06-30")
		self.assertEqual(rows, [])

	def test_delivery_note_billed_in_full_at_a_lower_rate_drops_out(self):
		self.stock_up_item()
		dn = create_delivery_note(
			item_code="_Test Item",
			warehouse="Stores - _TC",
			qty=10,
			rate=100,
			customer="_Test Customer",
			posting_date="2026-06-01",
		)
		si = make_sales_invoice(dn.name)
		si.posting_date = "2026-06-05"
		si.set_posting_time = 1
		si.items[0].rate = 80
		si.insert()
		si.submit()

		self.assertEqual(
			self.run_report(delivery_note=dn.name, posting_date="2026-06-03")[0].pending_amount, 1000
		)
		self.assertEqual(self.run_report(delivery_note=dn.name), [])

		credit_note = make_sales_return(si.name)
		credit_note.posting_date = "2026-06-20"
		credit_note.set_posting_time = 1
		credit_note.update_billed_amount_in_delivery_note = 1
		credit_note.items[0].qty = -1
		credit_note.submit()

		self.assertEqual(self.run_report(delivery_note=dn.name, posting_date="2026-06-10"), [])
		self.assertEqual(self.run_report(delivery_note=dn.name)[0].pending_amount, 280)

	def test_later_credit_note_not_updating_billing_is_ignored(self):
		self.stock_up_item()
		dn = create_delivery_note(
			item_code="_Test Item",
			warehouse="Stores - _TC",
			qty=10,
			rate=100,
			customer="_Test Customer",
			posting_date="2026-06-01",
		)
		si = make_sales_invoice(dn.name)
		si.posting_date = "2026-06-05"
		si.set_posting_time = 1
		si.items[0].qty = 4
		si.insert()
		si.submit()

		credit_note = make_sales_return(si.name)
		credit_note.posting_date = "2026-06-20"
		credit_note.set_posting_time = 1
		credit_note.update_billed_amount_in_delivery_note = 0
		credit_note.items[0].qty = -1
		credit_note.submit()

		row = self.run_report(delivery_note=dn.name, posting_date="2026-06-10")[0]
		self.assertEqual((row.billed_amount, row.pending_amount), (400, 600))

	def test_order_billing_after_the_as_on_date_is_not_deducted(self):
		self.stock_up_item()
		so = make_sales_order(qty=10, rate=100, warehouse="Stores - _TC", transaction_date="2026-05-25")
		first_dn = make_delivery_from_order(so.name, qty=4, posting_date="2026-06-01")
		second_dn = make_delivery_from_order(so.name, qty=6, posting_date="2026-06-02")
		make_invoice_from_order(so.name, qty=5, posting_date="2026-06-05")
		make_invoice_from_order(so.name, qty=5, posting_date="2026-06-20")

		data = self.run_report(posting_date="2026-06-10")
		self.assertNotIn(first_dn.name, [row.name for row in data])
		row = next(row for row in data if row.name == second_dn.name)
		self.assertEqual((row.billed_amount, row.pending_amount), (100, 500))
		self.assertEqual(self.run_report(delivery_note=second_dn.name), [])

	def test_order_billing_beyond_deliveries_after_the_as_on_date_is_not_deducted(self):
		self.stock_up_item()
		so = make_sales_order(qty=20, rate=100, warehouse="Stores - _TC", transaction_date="2026-05-25")
		dn = make_delivery_from_order(so.name, qty=10, posting_date="2026-06-01")
		make_invoice_from_order(so.name, qty=10, posting_date="2026-06-05")
		make_invoice_from_order(so.name, qty=10, posting_date="2026-06-20")

		self.assertEqual(self.run_report(delivery_note=dn.name, posting_date="2026-06-10"), [])
		self.assertEqual(
			self.run_report(delivery_note=dn.name, posting_date="2026-06-03")[0].pending_amount, 1000
		)

	def test_credit_note_after_the_as_on_date_is_not_deducted_from_a_later_delivery(self):
		self.stock_up_item()
		so = make_sales_order(qty=10, rate=100, warehouse="Stores - _TC", transaction_date="2026-05-25")
		si = make_invoice_from_order(so.name, qty=5, posting_date="2026-06-01")
		dn_from_si = make_dn_from_si(si.name)
		dn_from_si.posting_date = "2026-06-01"
		dn_from_si.set_posting_time = 1
		dn_from_si.submit()
		dn = make_delivery_from_order(so.name, qty=5, posting_date="2026-06-02")

		credit_note = make_sales_return(si.name)
		credit_note.posting_date = "2026-06-20"
		credit_note.set_posting_time = 1
		credit_note.items[0].qty = -2
		credit_note.submit()

		row = self.run_report(delivery_note=dn.name, posting_date="2026-06-10")[0]
		self.assertEqual((row.billed_amount, row.pending_amount), (0, 500))

	def test_later_invoice_does_not_reserve_earlier_order_billing(self):
		self.stock_up_item()
		so = make_sales_order(qty=10, rate=100, warehouse="Stores - _TC", transaction_date="2026-05-25")
		dn = make_delivery_from_order(so.name, qty=5, posting_date="2026-06-01")
		make_invoice_from_order(so.name, qty=5, posting_date="2026-06-03")
		later_invoice = make_invoice_from_order(so.name, qty=5, posting_date="2026-06-15")
		later_delivery = make_dn_from_si(later_invoice.name)
		later_delivery.posting_date = "2026-06-15"
		later_delivery.set_posting_time = 1
		later_delivery.submit()

		self.assertEqual(self.run_report(delivery_note=dn.name, posting_date="2026-06-10"), [])

	def test_later_delivery_from_an_invoice_does_not_reserve_earlier_order_billing(self):
		"""Before an invoice makes its delivery, it bills the earlier deliveries of the order."""
		self.stock_up_item()
		so = make_sales_order(qty=10, rate=100, warehouse="Stores - _TC", transaction_date="2026-05-25")
		dn = make_delivery_from_order(so.name, qty=5, posting_date="2026-06-01")
		si = make_invoice_from_order(so.name, qty=5, posting_date="2026-06-03")
		later_delivery = make_dn_from_si(si.name)
		later_delivery.posting_date = "2026-06-15"
		later_delivery.set_posting_time = 1
		later_delivery.submit()

		self.assertEqual(self.run_report(delivery_note=dn.name, posting_date="2026-06-10"), [])
		row = self.run_report(delivery_note=dn.name)[0]
		self.assertEqual((row.billed_amount, row.pending_amount), (0, 500))

		make_invoice_from_order(so.name, qty=5, posting_date="2026-06-20")

		self.assertEqual(self.run_report(delivery_note=dn.name, posting_date="2026-06-10"), [])
		row = self.run_report(delivery_note=dn.name, posting_date="2026-06-17")[0]
		self.assertEqual((row.billed_amount, row.pending_amount), (0, 500))
		self.assertEqual(self.run_report(delivery_note=dn.name), [])

	def test_order_billing_as_on_date_bills_a_delivery_from_an_invoice_first(self):
		"""An invoice that made a delivery bills that delivery, not an earlier delivery of the order."""
		self.stock_up_item()
		so = make_sales_order(qty=10, rate=100, warehouse="Stores - _TC", transaction_date="2026-05-25")
		dn = make_delivery_from_order(so.name, qty=5, posting_date="2026-06-01")
		si = make_invoice_from_order(so.name, qty=5, posting_date="2026-06-05")
		dn_from_si = make_dn_from_si(si.name)
		dn_from_si.posting_date = "2026-06-05"
		dn_from_si.set_posting_time = 1
		dn_from_si.submit()

		row = self.run_report(delivery_note=dn.name, posting_date="2026-06-10")[0]
		self.assertEqual((row.billed_amount, row.pending_amount), (0, 500))

		make_invoice_from_order(so.name, qty=5, posting_date="2026-06-20")

		row = self.run_report(delivery_note=dn.name, posting_date="2026-06-10")[0]
		self.assertEqual((row.billed_amount, row.pending_amount), (0, 500))
		self.assertEqual(self.run_report(delivery_note=dn.name), [])

		credit = make_sales_return(si.name)
		credit.posting_date = "2026-06-25"
		credit.set_posting_time = 1
		credit.items[0].qty = -2
		credit.update_billed_amount_in_sales_order = 1
		credit.update_billed_amount_in_delivery_note = 1
		credit.submit()

		self.assertEqual(self.run_report(delivery_note=dn.name), [])
		self.assertEqual(self.run_report(delivery_note=dn_from_si.name, posting_date="2026-06-21"), [])
		row = self.run_report(delivery_note=dn_from_si.name)[0]
		self.assertEqual((row.billed_amount, row.pending_amount), (300, 200))


def make_delivery_from_order(sales_order, qty, posting_date):
	dn = make_delivery_note(sales_order)
	dn.posting_date = posting_date
	dn.set_posting_time = 1
	dn.items[0].qty = qty
	dn.submit()
	return dn


def make_invoice_from_order(sales_order, qty, posting_date):
	si = make_si_from_so(sales_order)
	si.posting_date = posting_date
	si.set_posting_time = 1
	si.items[0].qty = qty
	si.insert()
	si.submit()
	return si
