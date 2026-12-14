# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe.utils import add_days, flt, nowdate

from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.patches.v16_0 import set_outstanding_for_zero_portion_payment_terms
from erpnext.tests.utils import ERPNextTestSuite


class TestSetOutstandingForZeroPortionPaymentTerms(ERPNextTestSuite):
	def test_repairs_zero_portion_terms(self):
		invoice = create_sales_invoice(do_not_submit=True)
		invoice.set(
			"payment_schedule",
			[
				{"due_date": add_days(nowdate(), idx), "invoice_portion": portion}
				for idx, portion in ((1, 30), (2, 30), (3, 40))
			],
		)
		invoice.submit()
		invoice.reload()
		frappe.db.set_value("Sales Invoice", invoice.name, "conversion_rate", 3)

		repaired, settled, non_zero = invoice.payment_schedule
		payment_amount = flt(repaired.payment_amount, 2)
		untouched = {
			term.name: (term.outstanding, term.base_payment_amount, term.base_outstanding)
			for term in (settled, non_zero)
		}
		frappe.db.set_value("Payment Schedule", settled.name, "invoice_portion", 0)
		frappe.db.set_value(
			"Payment Schedule",
			repaired.name,
			{
				"invoice_portion": 0,
				"outstanding": 0,
				"base_payment_amount": 0,
				"base_outstanding": 0,
				"paid_amount": 10,
				"discounted_amount": 5,
			},
		)

		set_outstanding_for_zero_portion_payment_terms.execute()

		fields = ["outstanding", "base_payment_amount", "base_outstanding"]
		rows = {
			term.name: frappe.db.get_value("Payment Schedule", term.name, fields, as_dict=True)
			for term in (repaired, settled, non_zero)
		}
		outstanding = payment_amount - 15
		self.assertEqual(flt(rows[repaired.name].outstanding, 2), outstanding)
		self.assertEqual(flt(rows[repaired.name].base_payment_amount, 2), payment_amount * 3)
		self.assertEqual(flt(rows[repaired.name].base_outstanding, 2), outstanding * 3)
		for name, values in untouched.items():
			row = rows[name]
			actual = (row.outstanding, row.base_payment_amount, row.base_outstanding)
			self.assertEqual(tuple(flt(value, 2) for value in actual), tuple(flt(v, 2) for v in values))
