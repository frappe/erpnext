import copy

import frappe
from frappe.model import default_fields
from frappe.utils import flt

from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import get_accounting_dimensions

KEY_FIELDS = (
	"account",
	"cost_center",
	"party_type",
	"party",
	"against_voucher_type",
	"against_voucher",
	"project",
	"finance_book",
)
AMOUNT_FIELDS = (
	("debit", "credit"),
	("debit_in_account_currency", "credit_in_account_currency"),
	("debit_in_transaction_currency", "credit_in_transaction_currency"),
)


class GLDifference:
	def __init__(self, voucher, existing_entries, precision):
		self.voucher = voucher
		self.existing_entries = existing_entries or []
		self.precision = precision
		self.key_fields = (*KEY_FIELDS, *get_accounting_dimensions())

	def post(self):
		from erpnext.accounts.general_ledger import save_entries
		from erpnext.accounts.services.gl_validator import validate_accounting_period

		entries = self.get_difference_entries()
		if not entries:
			return []

		validate_accounting_period(entries)
		save_entries(entries, adv_adj=False, update_outstanding="No", from_repost=True)
		return entries

	def get_difference_entries(self):
		expected = self.get_totals(self.get_expected_entries())
		existing = self.get_totals(self.existing_entries)
		entries = []
		for key in [*expected, *(key for key in existing if key not in expected)]:
			template = (expected.get(key) or existing[key]).template
			amounts = self.get_amount_differences(expected.get(key), existing.get(key))
			if any(amounts):
				entries.append(self.make_entry(template, amounts))

		return entries

	def get_expected_entries(self):
		from erpnext.accounts.general_ledger import (
			make_acc_dimensions_offsetting_entry,
			process_debit_credit_difference,
			process_gl_map,
		)

		entries = self.voucher.get_gl_entries(self.voucher.get_inventory_account_map())
		if not entries:
			return []

		make_acc_dimensions_offsetting_entry(entries)
		entries = process_gl_map(entries, from_repost=True)
		if entries:
			process_debit_credit_difference(entries)

		return entries

	def get_totals(self, entries):
		totals = {}
		for entry in entries:
			key = tuple(entry.get(field) or None for field in self.key_fields)
			total = totals.setdefault(key, frappe._dict(template=entry, amounts=[0.0] * len(AMOUNT_FIELDS)))
			for index, (debit_field, credit_field) in enumerate(AMOUNT_FIELDS):
				total.amounts[index] += flt(entry.get(debit_field)) - flt(entry.get(credit_field))

		return totals

	def get_amount_differences(self, expected, existing):
		return [
			flt(
				flt(expected.amounts[index] if expected else 0)
				- flt(existing.amounts[index] if existing else 0),
				self.precision,
			)
			for index in range(len(AMOUNT_FIELDS))
		]

	def make_entry(self, template, amounts):
		entry = frappe._dict(
			{
				field: value
				for field, value in copy.deepcopy(dict(template)).items()
				if field not in default_fields
			}
		)
		entry.update(is_cancelled=0, posting_date=self.voucher.posting_date)
		for (debit_field, credit_field), amount in zip(AMOUNT_FIELDS, amounts, strict=True):
			entry[debit_field] = amount if amount > 0 else 0.0
			entry[credit_field] = -amount if amount < 0 else 0.0

		return entry
