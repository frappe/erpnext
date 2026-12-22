# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_days, today

from erpnext.accounts.doctype.loyalty_point_adjustment.test_loyalty_point_adjustment import (
	CUSTOMER,
	PROGRAM,
	get_balance,
	make_adjustment_program,
	make_lot,
	make_old_sale,
	redeem_points,
)
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.report.loyalty_ledger_variance.loyalty_ledger_variance import (
	create_loyalty_point_adjustments,
	execute,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestLoyaltyLedgerVariance(ERPNextTestSuite):
	def setUp(self):
		make_adjustment_program()
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", PROGRAM)
		self.filters = {
			"company": "_Test Company",
			"customer": CUSTOMER,
			"from_date": add_days(today(), -500),
			"to_date": today(),
		}

	def test_correct_ledger_has_no_difference(self):
		make_lot(100, add_days(today(), 100))
		invoice = redeem_points(35)
		credit_note = make_sales_return(invoice.name)
		credit_note.items[0].rate = 333
		credit_note.insert().submit()
		create_sales_invoice(customer=CUSTOMER, qty=1, rate=100, currency="USD", conversion_rate=80)

		self.assertEqual(self.get_differences(), {})

	def test_adjustments_from_the_report_correct_the_ledger(self):
		too_few = create_sales_invoice(customer=CUSTOMER, qty=1, rate=1000)
		self.set_ledger_points(too_few, "Earn", 4)
		too_many = create_sales_invoice(customer=CUSTOMER, qty=1, rate=1000)
		self.set_ledger_points(too_many, "Earn", 12)
		missing = create_sales_invoice(customer=CUSTOMER, qty=1, rate=1000)
		frappe.db.delete("Loyalty Point Entry", {"voucher_no": missing.name})
		self.assertEqual(self.get_differences(), {too_few.name: 6, too_many.name: -2, missing.name: 10})

		vouchers = [["Sales Invoice", d.name] for d in (too_few, too_many)]
		drafts = create_loyalty_point_adjustments(self.filters, vouchers)

		self.assertEqual(len(drafts), 1)
		self.assertEqual(get_balance(), 16)
		self.assertRaisesRegex(
			frappe.ValidationError, drafts[0], create_loyalty_point_adjustments, self.filters, vouchers
		)

		frappe.get_doc("Loyalty Point Adjustment", drafts[0]).submit()
		self.assertEqual(get_balance(), 20)
		self.assertEqual(self.get_differences(), {missing.name: 10})

	def test_redemption_missing_from_the_ledger_is_listed(self):
		make_lot(100, add_days(today(), 100))
		invoice = redeem_points(30)
		frappe.db.delete("Loyalty Point Entry", {"voucher_no": invoice.name, "entry_type": "Redeem"})

		self.assertEqual(self.get_differences(), {invoice.name: -30})

	def test_difference_in_expired_points_is_left_out(self):
		self.set_ledger_points(make_old_sale(), "Earn", 3)

		self.assertEqual(self.get_differences(), {})

	def get_differences(self):
		return {row.voucher_no: row.difference for row in execute(self.filters)[1]}

	def set_ledger_points(self, invoice, entry_type, points):
		frappe.db.set_value(
			"Loyalty Point Entry",
			{"voucher_no": invoice.name, "entry_type": entry_type},
			"loyalty_points",
			points,
		)
