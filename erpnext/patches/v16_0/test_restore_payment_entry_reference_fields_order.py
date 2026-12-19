# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

from erpnext.patches.v16_0 import restore_payment_entry_reference_fields_order
from erpnext.tests.utils import ERPNextTestSuite

REFERENCE_FIELDS = ("reference_no", "reference_date", "clearance_date")

# Payment Entry field order saved from Customize Form before v16.54
OLD_FIELD_ORDER = [
	"type_of_payment", "naming_series", "payment_type", "payment_order_status", "column_break_5",
	"posting_date", "company", "mode_of_payment", "party_section", "party_type", "party", "party_name",
	"book_advance_payments_in_separate_party_account", "reconcile_on_advance_payment_date", "apply_tds",
	"tax_withholding_category", "column_break_11", "bank_account", "party_bank_account", "contact_person",
	"contact_email", "payment_accounts_section", "paid_from", "paid_from_account_type",
	"paid_from_account_currency", "paid_from_bank_account", "column_break_18", "paid_to",
	"paid_to_account_type", "paid_to_account_currency", "paid_to_bank_account", "payment_amounts_section",
	"paid_amount", "paid_amount_after_tax", "source_exchange_rate", "base_paid_amount",
	"base_paid_amount_after_tax", "column_break_21", "received_amount", "received_amount_after_tax",
	"target_exchange_rate", "base_received_amount", "base_received_amount_after_tax", "section_break_14",
	"get_outstanding_invoices", "get_outstanding_orders", "references", "payment_term_discounts_calculated",
	"section_break_34", "total_allocated_amount", "base_total_allocated_amount", "column_break_36",
	"unallocated_amount", "difference_amount", "write_off_difference_amount", "taxes_and_charges_section",
	"purchase_taxes_and_charges_template", "sales_taxes_and_charges_template", "taxes", "section_break_60",
	"base_total_taxes_and_charges", "column_break_61", "total_taxes_and_charges", "deductions_or_loss_section",
	"deductions", "section_tax_withholding_entry", "tax_withholding_group", "ignore_tax_withholding_threshold",
	"override_tax_withholding_entries", "tax_withholding_entries", "transaction_references", "reference_no",
	"column_break_23", "reference_date", "clearance_date", "accounting_dimensions_section", "project",
	"dimension_col_break", "cost_center", "section_break_12", "status", "custom_remarks", "remarks",
	"base_in_words", "is_opening", "title", "column_break_16", "letter_head", "print_heading", "bank",
	"bank_account_no", "payment_order", "in_words", "amended_from", "auto_repeat_section", "auto_repeat",
]  # fmt: skip


class TestRestorePaymentEntryReferenceFieldsOrder(ERPNextTestSuite):
	def set_field_order(self, field_order):
		frappe.db.delete("Property Setter", {"doc_type": "Payment Entry", "property": "field_order"})
		make_property_setter(
			"Payment Entry", None, "field_order", json.dumps(field_order), "Data", for_doctype=True
		)
		frappe.clear_cache(doctype="Payment Entry")
		self.addCleanup(frappe.clear_cache, doctype="Payment Entry")

	def get_saved_field_order(self):
		value = frappe.db.get_value(
			"Property Setter", {"doc_type": "Payment Entry", "property": "field_order"}, "value"
		)
		return json.loads(value)

	def get_section_depends_on(self, fieldname):
		depends_on = None
		for df in frappe.get_meta("Payment Entry").fields:
			if df.fieldtype in ("Section Break", "Tab Break"):
				depends_on = df.depends_on
			if df.fieldname == fieldname:
				return depends_on or ""

	def test_reference_fields_leave_tax_withholding_section(self):
		self.set_field_order(OLD_FIELD_ORDER)

		restore_payment_entry_reference_fields_order.execute()

		meta_order = [df.fieldname for df in frappe.get_meta("Payment Entry").fields]
		stock_position = meta_order.index("base_received_amount_after_tax") + 1
		self.assertEqual(meta_order[stock_position : stock_position + 3], list(REFERENCE_FIELDS))
		for fieldname in REFERENCE_FIELDS:
			self.assertNotIn("apply_tds", self.get_section_depends_on(fieldname))

		saved_order = self.get_saved_field_order()
		self.assertFalse(set(REFERENCE_FIELDS) & set(saved_order))
		self.assertNotIn("transaction_references", saved_order)
		self.assertNotIn("column_break_23", saved_order)
		# other saved positions are kept
		self.assertLess(saved_order.index("posting_date"), saved_order.index("company"))

	def test_reference_fields_in_visible_section_are_kept(self):
		field_order = [df.fieldname for df in frappe.get_meta("Payment Entry").fields]
		for fieldname in reversed(REFERENCE_FIELDS):
			field_order.remove(fieldname)
			field_order.insert(field_order.index("paid_from_bank_account") + 1, fieldname)
		self.set_field_order(field_order)

		restore_payment_entry_reference_fields_order.execute()

		self.assertEqual(self.get_saved_field_order(), field_order)
