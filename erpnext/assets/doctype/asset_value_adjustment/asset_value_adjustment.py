# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, cstr, flt, formatdate, get_link_to_form, getdate

from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
	get_checks_for_pl_and_bs_accounts,
)
from erpnext.assets.doctype.asset.asset import get_asset_value_after_depreciation
from erpnext.assets.doctype.asset.depreciation import (
	_make_depreciation_entry,
	get_depreciation_accounts,
	get_last_depreciation_date,
)
from erpnext.assets.doctype.asset_activity.asset_activity import add_asset_activity
from erpnext.assets.doctype.asset_depreciation_schedule.asset_depreciation_schedule import (
	get_asset_depr_schedule_doc,
	reschedule_depreciation,
)


class AssetValueAdjustment(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		asset: DF.Link
		asset_category: DF.ReadOnly | None
		company: DF.Link | None
		cost_center: DF.Link | None
		current_asset_value: DF.Currency
		date: DF.Date
		difference_account: DF.Link
		difference_amount: DF.Currency
		finance_book: DF.Link | None
		journal_entry: DF.Link | None
		new_asset_value: DF.Currency
	# end: auto-generated types

	def validate(self):
		self.validate_asset_submitted()
		self.validate_asset_not_disposed()
		self.validate_date()
		self.validate_due_depreciation_is_posted()
		self.validate_new_asset_value()
		self.validate_finance_book()
		self.set_missing_accounting_dimensions()
		self.set_current_asset_value()
		self.set_difference_amount()
		self.validate_difference_amount()

	def before_cancel(self):
		self.validate_asset_not_disposed()
		self.validate_asset_not_split()

	def validate_asset_not_split(self):
		# self.modified is already the cancel time here; the stored value is the submission time
		submitted_on = frappe.db.get_value(self.doctype, self.name, "modified")
		split_asset = frappe.db.get_value(
			"Asset", {"split_from": self.asset, "creation": (">", submitted_on)}, "name"
		)
		if split_asset:
			frappe.throw(
				_(
					"Asset {0} was split into Asset {1} after this adjustment, so it cannot be cancelled. Adjust the value of each asset instead."
				).format(get_link_to_form("Asset", self.asset), get_link_to_form("Asset", split_asset)),
				title=_("Asset Split"),
			)

	def validate_asset_submitted(self):
		if frappe.db.get_value("Asset", self.asset, "docstatus") != 1:
			frappe.throw(_("Asset {0} must be submitted").format(get_link_to_form("Asset", self.asset)))

	def validate_asset_not_disposed(self):
		status, disposal_date = frappe.db.get_value("Asset", self.asset, ["status", "disposal_date"])
		if disposal_date or status in ("Sold", "Scrapped", "Capitalized"):
			frappe.throw(
				_("Asset {0} is disposed, its value cannot be adjusted").format(
					get_link_to_form("Asset", self.asset)
				)
			)

	def validate_date(self):
		asset_purchase_date = frappe.db.get_value("Asset", self.asset, "purchase_date")
		if getdate(self.date) < getdate(asset_purchase_date):
			frappe.throw(
				_("Asset Value Adjustment cannot be posted before Asset's purchase date <b>{0}</b>.").format(
					formatdate(asset_purchase_date)
				),
				title=_("Incorrect Date"),
			)

		last_depreciation_date = get_last_depreciation_date(self.asset, self.finance_book)
		if last_depreciation_date and getdate(self.date) < last_depreciation_date:
			frappe.throw(
				_(
					"Asset Value Adjustment cannot be posted before the last depreciation entry dated {0}"
				).format(formatdate(last_depreciation_date)),
				title=_("Incorrect Date"),
			)

	def validate_due_depreciation_is_posted(self):
		# With automatic booking the due rows are posted on submit
		if not cint(
			frappe.get_single_value("Accounts Settings", "book_asset_depreciation_entry_automatically")
		):
			self.throw_if_due_depreciation_is_unposted()

	def throw_if_due_depreciation_is_unposted(self):
		if self.get_unposted_due_depreciation():
			frappe.throw(
				_("Post the depreciation entries of Asset {0} due on or before {1} first").format(
					get_link_to_form("Asset", self.asset), formatdate(self.date)
				),
				title=_("Unposted Depreciation"),
			)

	def validate_new_asset_value(self):
		if flt(self.new_asset_value) < 0:
			frappe.throw(_("New Asset Value cannot be negative"))

	def validate_finance_book(self):
		if not frappe.db.get_value("Asset", self.asset, "calculate_depreciation"):
			return

		if self.finance_book:
			self.validate_finance_book_is_set_on_asset()
		else:
			self.validate_asset_has_no_named_finance_book()

	def validate_finance_book_is_set_on_asset(self):
		if not frappe.db.exists(
			"Asset Finance Book",
			{"parent": self.asset, "parenttype": "Asset", "finance_book": self.finance_book},
		):
			frappe.throw(
				_("Finance Book {0} is not set on Asset {1}").format(
					frappe.bold(self.finance_book), get_link_to_form("Asset", self.asset)
				)
			)

	def validate_asset_has_no_named_finance_book(self):
		# The adjustment updates only the matching book row, but its GL entries without a book apply to all books
		if frappe.db.exists(
			"Asset Finance Book",
			{"parent": self.asset, "parenttype": "Asset", "finance_book": ["is", "set"]},
		):
			frappe.throw(
				_("Select a Finance Book, as Asset {0} has named finance books").format(
					get_link_to_form("Asset", self.asset)
				),
				title=_("Missing Finance Book"),
			)

	def validate_difference_amount(self):
		if not self.difference_amount:
			frappe.throw(_("New Asset Value is the same as the current asset value"))

	def set_difference_amount(self):
		self.difference_amount = flt(self.new_asset_value - self.current_asset_value)

	@frappe.whitelist()
	def set_current_asset_value(self):
		if self.asset:
			due_depreciation = sum(row.depreciation_amount for row in self.get_unposted_due_depreciation())
			self.current_asset_value = flt(
				get_asset_value_after_depreciation(self.asset, self.finance_book) - due_depreciation,
				self.precision("current_asset_value"),
			)

	def get_unposted_due_depreciation(self):
		schedule = get_asset_depr_schedule_doc(self.asset, "Active", self.finance_book)
		if not schedule:
			return []

		return [
			row
			for row in schedule.depreciation_schedule
			if not row.journal_entry and getdate(row.schedule_date) <= getdate(self.date)
		]

	def set_missing_accounting_dimensions(self):
		fieldnames = ["cost_center", *get_accounting_dimensions()]
		asset_values = frappe.db.get_value("Asset", self.asset, fieldnames, as_dict=True)
		for fieldname, value in asset_values.items():
			if not self.get(fieldname):
				self.set(fieldname, value)

	def on_submit(self):
		self.post_due_depreciation()
		self.make_asset_revaluation_entry()
		self.update_asset()
		add_asset_activity(
			self.asset,
			_("Asset's value adjusted after submission of Asset Value Adjustment {0}").format(
				get_link_to_form("Asset Value Adjustment", self.name)
			),
		)

	def on_cancel(self):
		self.cancel_asset_revaluation_entry()
		self.update_asset()
		add_asset_activity(
			self.asset,
			_("Asset's value adjusted after cancellation of Asset Value Adjustment {0}").format(
				get_link_to_form("Asset Value Adjustment", self.name)
			),
		)

	def post_due_depreciation(self):
		# As on disposal, so the due rows are not rebuilt from the new value and posted after it
		if due_rows := self.get_unposted_due_depreciation():
			_make_depreciation_entry(due_rows[0].parent, self.date)

		# A Journal Entry workflow leaves the depreciation entries in draft
		self.throw_if_due_depreciation_is_unposted()

	def make_asset_revaluation_entry(self):
		asset = frappe.get_doc("Asset", self.asset)
		(
			fixed_asset_account,
			accumulated_depreciation_account,
			depreciation_expense_account,
		) = get_depreciation_accounts(asset.asset_category, asset.company)

		depreciation_cost_center, depreciation_series = frappe.get_cached_value(
			"Company", asset.company, ["depreciation_cost_center", "series_for_depreciation_entry"]
		)

		je = frappe.new_doc("Journal Entry")
		je.voucher_type = "Journal Entry"
		je.naming_series = depreciation_series
		je.posting_date = self.date
		je.company = self.company
		je.remark = f"Revaluation Entry against {self.asset} worth {self.difference_amount}"
		je.finance_book = self.finance_book

		entry_template = {
			"cost_center": self.cost_center or depreciation_cost_center,
			"reference_type": "Asset",
			"reference_name": asset.name,
		}

		if self.difference_amount < 0:
			credit_entry, debit_entry = self.get_entry_for_asset_value_decrease(
				fixed_asset_account, entry_template
			)
		elif self.difference_amount > 0:
			credit_entry, debit_entry = self.get_entry_for_asset_value_increase(
				fixed_asset_account, entry_template
			)

		self.update_accounting_dimensions(credit_entry, debit_entry)

		je.append("accounts", credit_entry)
		je.append("accounts", debit_entry)

		je.flags.ignore_permissions = True
		je.submit()

		self.db_set("journal_entry", je.name)

	def get_entry_for_asset_value_decrease(self, fixed_asset_account, entry_template):
		credit_entry = {
			"account": fixed_asset_account,
			"credit_in_account_currency": -self.difference_amount,
			**entry_template,
		}
		debit_entry = {
			"account": self.difference_account,
			"debit_in_account_currency": -self.difference_amount,
			**entry_template,
		}

		return credit_entry, debit_entry

	def get_entry_for_asset_value_increase(self, fixed_asset_account, entry_template):
		credit_entry = {
			"account": self.difference_account,
			"credit_in_account_currency": self.difference_amount,
			**entry_template,
		}
		debit_entry = {
			"account": fixed_asset_account,
			"debit_in_account_currency": self.difference_amount,
			**entry_template,
		}

		return credit_entry, debit_entry

	def update_accounting_dimensions(self, credit_entry, debit_entry):
		accounting_dimensions = get_checks_for_pl_and_bs_accounts()

		for dimension in accounting_dimensions:
			value = self.get(dimension["fieldname"])
			# Dimension defaults and mandatory flags are set per company; explicit values always apply
			is_own_company = dimension.get("company") == self.company

			if value or (is_own_company and dimension.get("mandatory_for_bs")):
				credit_entry[dimension["fieldname"]] = value or dimension.get("default_dimension")

			if value or (is_own_company and dimension.get("mandatory_for_pl")):
				debit_entry[dimension["fieldname"]] = value or dimension.get("default_dimension")

	def cancel_asset_revaluation_entry(self):
		if not self.journal_entry:
			return

		revaluation_entry = frappe.get_doc("Journal Entry", self.journal_entry)
		if revaluation_entry.docstatus == 1:
			# Ignore permissions to match Journal Entry submission behavior
			revaluation_entry.flags.ignore_permissions = True
			revaluation_entry.flags.via_asset_value_adjustment = True
			revaluation_entry.cancel()

	def update_asset(self):
		asset = self.update_asset_value_after_depreciation()
		note = self.get_adjustment_note()
		reschedule_depreciation(asset, note, finance_book_rows=self.get_adjusted_finance_book_rows(asset))
		asset.set_status()

	def get_adjusted_finance_book_rows(self, asset):
		return [row for row in asset.finance_books if cstr(row.finance_book) == cstr(self.finance_book)]

	def update_asset_value_after_depreciation(self):
		difference_amount = self.difference_amount if self.docstatus == 1 else -1 * self.difference_amount

		asset = frappe.get_doc("Asset", self.asset)
		if asset.calculate_depreciation:
			for row in asset.finance_books:
				if cstr(row.finance_book) == cstr(self.finance_book):
					salvage_value_adjustment = self.get_adjusted_salvage_value_amount(row, difference_amount)
					row.expected_value_after_useful_life += salvage_value_adjustment
					row.value_after_depreciation = row.value_after_depreciation + flt(difference_amount)
					row.value_adjustment_amount = flt(row.value_adjustment_amount) + flt(difference_amount)
					row.db_update()
			asset.sync_value_after_depreciation()
		else:
			asset.value_adjustment_amount = flt(asset.value_adjustment_amount) + flt(difference_amount)
			asset.value_after_depreciation += flt(difference_amount)

		asset.db_update()
		return asset

	def get_adjusted_salvage_value_amount(self, row, difference_amount):
		return flt((difference_amount * row.salvage_value_percentage) / 100)

	def get_adjustment_note(self):
		if self.docstatus == 1:
			notes = _(
				"This schedule was created when Asset {0} was adjusted through Asset Value Adjustment {1}."
			).format(
				get_link_to_form("Asset", self.asset),
				get_link_to_form(self.get("doctype"), self.get("name")),
			)
		elif self.docstatus == 2:
			notes = _(
				"This schedule was created when Asset {0}'s Asset Value Adjustment {1} was cancelled."
			).format(
				get_link_to_form("Asset", self.asset),
				get_link_to_form(self.get("doctype"), self.get("name")),
			)

		return notes


@frappe.whitelist()
def get_value_of_accounting_dimensions(asset_name: str):
	dimension_fields = [*frappe.get_list("Accounting Dimension", pluck="fieldname"), "cost_center"]
	return frappe.db.get_value("Asset", asset_name, fieldname=dimension_fields, as_dict=True)
