# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from unittest.mock import patch

import frappe
from frappe.database.database import Database
from frappe.utils import add_days, flt, nowdate, today

from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.patches.v16_0 import set_outstanding_for_zero_portion_payment_terms
from erpnext.tests.utils import ERPNextTestSuite

PARENT_TYPES = ("Sales Invoice", "Purchase Invoice", "Sales Order", "Purchase Order")
TERM_FIELDS = (
	"parenttype",
	"invoice_portion",
	"payment_amount",
	"paid_amount",
	"discounted_amount",
	"outstanding",
	"base_payment_amount",
	"base_outstanding",
)


class TestSetOutstandingForZeroPortionPaymentTerms(ERPNextTestSuite):
	def test_repairs_zero_portion_terms_without_join(self):
		invoice = create_sales_invoice(do_not_submit=True)
		invoice.set(
			"payment_schedule",
			[
				{"due_date": add_days(nowdate(), 1), "invoice_portion": 30},
				{"due_date": add_days(nowdate(), 2), "invoice_portion": 30},
				{"due_date": add_days(nowdate(), 3), "invoice_portion": 40},
			],
		)
		invoice.submit()
		invoice.reload()
		frappe.db.set_value("Sales Invoice", invoice.name, "conversion_rate", 3)

		updated, already_settled, non_zero_portion = invoice.payment_schedule
		payment_amount = flt(updated.payment_amount, 2)
		paid_amount, discounted_amount = 10, 5

		frappe.db.set_value(
			"Payment Schedule",
			updated.name,
			{
				"invoice_portion": 0,
				"outstanding": 0,
				"base_payment_amount": 0,
				"base_outstanding": 0,
				"paid_amount": paid_amount,
				"discounted_amount": discounted_amount,
			},
		)
		frappe.db.set_value(
			"Payment Schedule",
			already_settled.name,
			{
				"invoice_portion": 0,
				"outstanding": flt(already_settled.payment_amount, 2),
				"base_payment_amount": 111,
				"base_outstanding": 222,
			},
		)
		frappe.db.set_value(
			"Payment Schedule",
			non_zero_portion.name,
			{"outstanding": 0, "base_payment_amount": 333, "base_outstanding": 444},
		)

		statements = self._run_patch()

		self.assertEqual(len(statements), len(PARENT_TYPES))
		for statement in statements:
			self.assertIn("UPDATE", statement.upper())
			self.assertNotIn(" JOIN ", statement.upper())

		expected_outstanding = flt(payment_amount - paid_amount - discounted_amount, 2)
		row = self._get_term(updated.name)
		self.assertEqual(flt(row.outstanding, 2), expected_outstanding)
		self.assertEqual(flt(row.base_payment_amount, 2), flt(payment_amount * 3, 2))
		self.assertEqual(flt(row.base_outstanding, 2), flt(expected_outstanding * 3, 2))
		self.assertEqual(flt(row.paid_amount, 2), paid_amount)
		self.assertEqual(flt(row.discounted_amount, 2), discounted_amount)
		self.assertEqual(row.invoice_portion, 0)

		settled_row = self._get_term(already_settled.name)
		self.assertEqual(flt(settled_row.outstanding, 2), flt(already_settled.payment_amount, 2))
		self.assertEqual(flt(settled_row.base_payment_amount, 2), 111)
		self.assertEqual(flt(settled_row.base_outstanding, 2), 222)

		non_zero_row = self._get_term(non_zero_portion.name)
		self.assertEqual(flt(non_zero_row.outstanding, 2), 0)
		self.assertEqual(flt(non_zero_row.base_payment_amount, 2), 333)
		self.assertEqual(flt(non_zero_row.base_outstanding, 2), 444)

		self._run_patch()
		self.assertEqual(self._get_term(updated.name), row)

	def test_repairs_all_parent_types(self):
		terms = []
		for parenttype in PARENT_TYPES:
			parent = self._make_parent(parenttype, conversion_rate=2)
			term = self._make_term(parent, paid_amount=100)
			terms.append((term.name, parenttype))

		draft_term = self._make_term(
			self._make_parent("Sales Invoice", docstatus=0), paid_amount=100, base_payment_amount=555
		)

		statements = self._run_patch()

		self.assertEqual(len(statements), len(PARENT_TYPES))
		for name, parenttype in terms:
			row = self._get_term(name)
			self.assertEqual(row.parenttype, parenttype)
			self.assertEqual(flt(row.outstanding, 2), 900)
			self.assertEqual(flt(row.base_payment_amount, 2), 2000)
			self.assertEqual(flt(row.base_outstanding, 2), 1800)

		self.assertEqual(flt(self._get_term(draft_term.name).base_payment_amount, 2), 555)

	def _run_patch(self):
		statements = []
		original_sql = Database.sql

		def capture(db, query, *args, **kwargs):
			statements.append(query)
			return original_sql(db, query, *args, **kwargs)

		with patch.object(Database, "sql", capture):
			set_outstanding_for_zero_portion_payment_terms.execute()

		return statements

	def _get_term(self, name):
		return frappe.db.get_value("Payment Schedule", name, TERM_FIELDS, as_dict=True)

	def _make_parent(self, parenttype, docstatus=1, conversion_rate=2):
		parent = frappe.new_doc(parenttype)
		parent.update(
			{
				"name": frappe.generate_hash(length=10),
				"docstatus": docstatus,
				"conversion_rate": conversion_rate,
			}
		)
		parent.db_insert()
		return parent

	def _make_term(self, parent, **values):
		term = parent.append(
			"payment_schedule",
			{
				"due_date": today(),
				"invoice_portion": 0,
				"payment_amount": 1000,
				"paid_amount": 0,
				"discounted_amount": 0,
				"outstanding": 0,
				"base_payment_amount": 0,
				"base_outstanding": 0,
				**values,
			},
		)
		term.db_insert()
		return term
