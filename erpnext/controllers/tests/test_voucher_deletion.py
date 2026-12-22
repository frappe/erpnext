# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe

from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite


class TestVoucherDeletion(ERPNextTestSuite):
	def make_cancelled_vouchers(self):
		invoice = create_sales_invoice()
		entry = make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=1, basic_rate=100
		)
		for voucher in (invoice, entry):
			voucher.cancel()

		return invoice, entry

	def get_ledger_rows(self, voucher):
		filters = {"voucher_type": voucher.doctype, "voucher_no": voucher.name}
		return frappe.db.count("GL Entry", filters) + frappe.db.count("Stock Ledger Entry", filters)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"delete_linked_ledger_entries": 0})
	def test_cancelled_voucher_with_ledger_rows_is_not_deleted(self):
		for voucher in self.make_cancelled_vouchers():
			rows = self.get_ledger_rows(voucher)
			self.assertTrue(rows)
			with self.assertRaisesRegex(
				frappe.ValidationError,
				f"Cannot delete {voucher.doctype} .*{voucher.name}.* because it is linked to ledger entries",
			):
				frappe.delete_doc(voucher.doctype, voucher.name)

			self.assertTrue(frappe.db.exists(voucher.doctype, voucher.name))
			self.assertEqual(self.get_ledger_rows(voucher), rows)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"delete_linked_ledger_entries": 1})
	def test_cancelled_voucher_is_deleted_with_its_ledger_rows(self):
		for voucher in self.make_cancelled_vouchers():
			frappe.delete_doc(voucher.doctype, voucher.name)

			self.assertFalse(frappe.db.exists(voucher.doctype, voucher.name))
			self.assertEqual(self.get_ledger_rows(voucher), 0)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"delete_linked_ledger_entries": 0})
	def test_cancelled_voucher_without_ledger_rows_is_deleted(self):
		order = make_sales_order()
		order.cancel()

		frappe.delete_doc(order.doctype, order.name)
		self.assertFalse(frappe.db.exists(order.doctype, order.name))
