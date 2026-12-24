# Copyright (c) 2016, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import json
import math

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import (
	DateTimeLikeObject,
	add_months,
	cint,
	flt,
	get_datetime,
	get_last_day,
	get_link_to_form,
	getdate,
	is_last_day_of_the_month,
	nowdate,
	today,
)

import erpnext
from erpnext.accounts.default_accounts import (
	ACCUMULATED_DEPRECIATION,
	CAPITAL_WORK_IN_PROGRESS,
	DEPRECIATION_EXPENSE,
	get_default_account,
)
from erpnext.accounts.general_ledger import make_reverse_gl_entries
from erpnext.assets.doctype.asset.depreciation import (
	get_comma_separated_links,
	get_depreciation_accounts,
	get_disposal_account_and_cost_center,
)
from erpnext.assets.doctype.asset_activity.asset_activity import add_asset_activity
from erpnext.assets.doctype.asset_category.asset_category import get_asset_category_account
from erpnext.assets.doctype.asset_depreciation_schedule.asset_depreciation_schedule import (
	cancel_asset_depr_schedules,
	convert_draft_asset_depr_schedules_into_active,
	get_asset_depr_schedule_doc,
	get_depr_schedule,
)
from erpnext.controllers.accounts_controller import AccountsController
from erpnext.controllers.buying_controller import get_linked_asset_qty


class Asset(AccountsController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.assets.doctype.asset_finance_book.asset_finance_book import AssetFinanceBook

		additional_asset_cost: DF.Currency
		amended_from: DF.Link | None
		asset_category: DF.Link | None
		asset_name: DF.Data
		asset_owner: DF.Literal["", "Company", "Supplier", "Customer"]
		asset_owner_company: DF.Link | None
		asset_quantity: DF.Int
		asset_type: DF.Literal["", "Existing Asset", "Composite Asset", "Composite Component"]
		available_for_use_date: DF.Date | None
		booked_fixed_asset: DF.Check
		calculate_depreciation: DF.Check
		company: DF.Link
		comprehensive_insurance: DF.Data | None
		cost_center: DF.Link | None
		custodian: DF.Link | None
		customer: DF.Link | None
		default_finance_book: DF.Link | None
		department: DF.Link | None
		depr_entry_posting_status: DF.Literal["", "Successful", "Failed"]
		depreciation_method: DF.Literal[
			"", "Straight Line", "Double Declining Balance", "Written Down Value", "Manual"
		]
		disposal_date: DF.Date | None
		finance_books: DF.Table[AssetFinanceBook]
		frequency_of_depreciation: DF.Int
		image: DF.AttachImage | None
		insurance_end_date: DF.Date | None
		insurance_start_date: DF.Date | None
		insured_value: DF.Data | None
		insurer: DF.Data | None
		is_fully_depreciated: DF.Check
		item_code: DF.Link
		item_name: DF.ReadOnly | None
		journal_entry_for_scrap: DF.Link | None
		location: DF.Link
		maintenance_required: DF.Check
		naming_series: DF.Literal["ACC-ASS-.YYYY.-"]
		net_purchase_amount: DF.Currency
		next_depreciation_date: DF.Date | None
		opening_accumulated_depreciation: DF.Currency
		opening_number_of_booked_depreciations: DF.Int
		policy_number: DF.Data | None
		purchase_amount: DF.Currency
		purchase_date: DF.Date
		purchase_invoice: DF.Link | None
		purchase_invoice_item: DF.Data | None
		purchase_receipt: DF.Link | None
		purchase_receipt_item: DF.Data | None
		split_from: DF.Link | None
		status: DF.Literal[
			"Draft",
			"Submitted",
			"Cancelled",
			"Partially Depreciated",
			"Fully Depreciated",
			"Sold",
			"Scrapped",
			"In Maintenance",
			"Out of Order",
			"Issue",
			"Receipt",
			"Capitalized",
			"Work In Progress",
		]
		supplier: DF.Link | None
		total_asset_cost: DF.Currency
		total_number_of_depreciations: DF.Int
		value_adjustment_amount: DF.Currency
		value_after_depreciation: DF.Currency
	# end: auto-generated types

	def validate(self):
		self.validate_category()
		self.validate_precision()
		self.validate_linked_purchase_documents()
		self.set_purchase_doc_row_item()
		self.validate_asset_values()
		self.validate_opening_accumulated_depreciation()
		self.validate_asset_and_reference()
		self.validate_item()
		self.validate_cost_center()
		self.set_missing_values(check_category_access=True)
		self.validate_gross_and_purchase_amount()
		self.validate_finance_books()
		self.sync_salvage_values()
		self.set_depr_rate_and_value_after_depreciation()

		if self.calculate_depreciation:
			# Is Fully Depreciated is only applicable to manually entered existing assets
			self.is_fully_depreciated = 0

	def before_save(self):
		self.total_asset_cost = self.net_purchase_amount + self.additional_asset_cost
		self.status = self.get_status()

	def create_asset_depreciation_schedule(self):
		if self.split_from or not self.calculate_depreciation:
			return

		created_schedules = []
		for fb_row in self.get("finance_books"):
			existing_schedule = get_asset_depr_schedule_doc(self.name, "Draft", fb_row.finance_book)

			if not existing_schedule:
				new_schedule = frappe.new_doc("Asset Depreciation Schedule")
				new_schedule.asset = self.name
				new_schedule.create_depreciation_schedule(fb_row)
				new_schedule.save()
				created_schedules.append(new_schedule.name)
				continue

			self.evaluate_and_recreate_depreciation_schedule(existing_schedule, fb_row)
			created_schedules.append(existing_schedule.name)

		self.show_schedule_creation_message(created_schedules)

	def evaluate_and_recreate_depreciation_schedule(self, existing_doc, fb_row):
		"""Determine if depreciation schedule needs to be regenerated and recreate if necessary"""

		asset_details_changed = self.has_asset_details_changed(existing_doc)
		depreciation_settings_changed = self.has_depreciation_settings_changed(existing_doc, fb_row)
		if self.should_regenerate_depreciation_schedule(
			existing_doc, asset_details_changed, depreciation_settings_changed
		):
			existing_doc.create_depreciation_schedule(fb_row)
			existing_doc.save()

	def has_asset_details_changed(self, existing_doc):
		"""Check if core asset details that affect depreciation have changed"""
		return (
			self.net_purchase_amount != existing_doc.net_purchase_amount
			or self.opening_accumulated_depreciation != existing_doc.opening_accumulated_depreciation
			or self.opening_number_of_booked_depreciations
			!= existing_doc.opening_number_of_booked_depreciations
		)

	def has_depreciation_settings_changed(self, existing_doc, fb_row):
		"""Check if depreciation calculation settings have changed"""

		if not existing_doc.get("depreciation_schedule") or fb_row.depreciation_method != "Manual":
			return True

		return (
			fb_row.depreciation_method != existing_doc.depreciation_method
			or fb_row.total_number_of_depreciations != existing_doc.total_number_of_depreciations
			or fb_row.frequency_of_depreciation != existing_doc.frequency_of_depreciation
			or getdate(fb_row.depreciation_start_date)
			!= existing_doc.get("depreciation_schedule")[0].schedule_date
			or fb_row.expected_value_after_useful_life != existing_doc.expected_value_after_useful_life
		)

	def should_regenerate_depreciation_schedule(
		self, existing_doc, asset_details_changed, depreciation_settings_changed
	):
		"""Check all conditions to determine if schedule regeneration is required"""

		# Schedule doesn't exist yet
		if not existing_doc.get("depreciation_schedule"):
			return True

		# Either asset details or depreciation settings have changed
		if asset_details_changed or depreciation_settings_changed:
			return True

		return False

	def set_depr_rate_and_value_after_depreciation(self):
		if self.split_from:
			return

		self.value_after_depreciation = (
			flt(self.net_purchase_amount)
			- flt(self.opening_accumulated_depreciation)
			+ flt(self.additional_asset_cost)
		)
		if self.calculate_depreciation:
			self.set_depreciation_rate()
			for d in self.finance_books:
				d.value_after_depreciation = self.value_after_depreciation
		else:
			self.finance_books = []

	def show_schedule_creation_message(self, schedules):
		if schedules:
			asset_depr_schedules_links = get_comma_separated_links(schedules, "Asset Depreciation Schedule")
			frappe.msgprint(
				_(
					"Asset Depreciation Schedules created/updated:<br>{0}<br><br>Please check, edit if needed, and submit the Asset."
				).format(asset_depr_schedules_links)
			)

	def on_update(self):
		self.create_asset_depreciation_schedule()
		self.validate_expected_value_after_useful_life()
		self.set_total_booked_depreciations()

	def before_submit(self):
		if self.asset_type == "Composite Asset" and not has_active_capitalization(self.name):
			if self.split_from and has_active_capitalization(self.split_from):
				return
			frappe.throw(_("Please capitalize this asset before submitting."))

	def on_submit(self):
		self.validate_in_use_date()
		self.make_asset_movement()
		self.reload()
		if (
			not self.booked_fixed_asset
			and self.asset_type != "Composite Component"
			and self.validate_make_gl_entry()
		):
			self.make_gl_entries()
		if self.calculate_depreciation and not self.split_from:
			convert_draft_asset_depr_schedules_into_active(self)
		self.set_status()
		add_asset_activity(self.name, _("Asset submitted"))

	def on_cancel(self):
		self.validate_cancellation()
		self.cancel_movement_entries()
		self.reload()
		self.delete_depreciation_entries()
		cancel_asset_depr_schedules(self)
		self.set_status()
		self.cancel_asset_capitalizations()
		self.ignore_linked_doctypes = ("GL Entry", "Stock Ledger Entry")
		if self.flags.cancelled_by_asset_capitalization:
			self.ignore_linked_doctypes += ("Asset Capitalization",)
		if self.asset_type != "Composite Component":
			make_reverse_gl_entries(voucher_type="Asset", voucher_no=self.name)
			self.db_set("booked_fixed_asset", 0)
		add_asset_activity(self.name, _("Asset cancelled"))

	def after_insert(self):
		add_asset_activity(self.name, _("Asset created"))

	def on_trash(self):
		super().on_trash()
		self.delete_draft_depreciation_schedules()

	def after_delete(self):
		frappe.db.delete("Asset Activity", {"asset": self.name})

	def delete_draft_depreciation_schedules(self):
		# draft schedules are created on save and their link would block the delete
		for schedule in frappe.get_all(
			"Asset Depreciation Schedule", filters={"asset": self.name, "docstatus": 0}, pluck="name"
		):
			frappe.delete_doc("Asset Depreciation Schedule", schedule)

	def set_purchase_doc_row_item(self):
		if self.asset_type == "Existing Asset" or self.asset_type == "Composite Asset":
			return

		self.purchase_amount = self.net_purchase_amount
		purchase_doc_type = "Purchase Receipt" if self.purchase_receipt else "Purchase Invoice"
		purchase_doc_name = self.purchase_receipt or self.purchase_invoice

		if not purchase_doc_name:
			return

		purchase_doc = frappe.get_doc(purchase_doc_type, purchase_doc_name)
		fieldname = frappe.scrub(purchase_doc_type) + "_item"
		linked_item = self.get_linked_item(purchase_doc_type, purchase_doc)
		self.set(fieldname, linked_item.name if linked_item else None)

		if linked_item:
			self.purchase_amount = self.get_purchase_row_amount(linked_item)

	def get_purchase_row_amount(self, item):
		precision = self.precision("net_purchase_amount")
		base_net_amount = flt(item.base_net_rate) * self.asset_quantity
		valuation_amount = flt(item.valuation_rate) * flt(item.conversion_factor or 1) * self.asset_quantity

		for amount in (base_net_amount, valuation_amount):
			if flt(amount, precision) == flt(self.net_purchase_amount, precision):
				return self.net_purchase_amount

		return valuation_amount

	def get_linked_item(self, purchase_doc_type, purchase_doc):
		fieldname = frappe.scrub(purchase_doc_type) + "_item"
		matching_items = purchase_doc.get("items", {"item_code": self.item_code})

		for item in matching_items:
			if item.name == self.get(fieldname) and (not self.is_new() or self.flags.is_split_asset):
				return item

		linked_asset_qty = get_linked_asset_qty(fieldname, [item.name for item in matching_items], self.name)
		matching_items = [
			item
			for item in matching_items
			if flt(item.qty) - flt(linked_asset_qty.get(item.name)) >= self.asset_quantity
		]
		for item in matching_items:
			if item.name == self.get(fieldname):
				return item

		precision = self.precision("net_purchase_amount")
		for item in matching_items:
			for rate in (
				flt(item.base_net_rate),
				flt(item.valuation_rate) * flt(item.conversion_factor or 1),
			):
				if flt(rate * self.asset_quantity, precision) == flt(self.net_purchase_amount, precision):
					return item

		if len(matching_items) == 1:
			return matching_items[0]

	def validate_asset_and_reference(self):
		if self.purchase_invoice or self.purchase_receipt:
			reference_doc = "Purchase Invoice" if self.purchase_invoice else "Purchase Receipt"
			reference_name = self.purchase_invoice or self.purchase_receipt
			reference_doc = frappe.get_doc(reference_doc, reference_name)
			if reference_doc.get("company") != self.company:
				frappe.throw(
					_("Company of asset {0} and purchase document {1} does not match.").format(
						self.name, reference_doc.get("name")
					)
				)

		if self.asset_type == "Existing Asset" and self.purchase_invoice:
			frappe.throw(_("Purchase Invoice cannot be made against an existing asset {0}").format(self.name))

	def validate_item(self):
		item = frappe.get_cached_value(
			"Item", self.item_code, ["is_fixed_asset", "is_stock_item", "disabled"], as_dict=1
		)
		if not item:
			frappe.throw(_("Item {0} does not exist").format(self.item_code))
		elif item.disabled:
			frappe.throw(_("Item {0} has been disabled").format(self.item_code))
		elif not item.is_fixed_asset:
			frappe.throw(_("Item {0} must be a Fixed Asset Item").format(self.item_code))
		elif item.is_stock_item:
			frappe.throw(_("Item {0} must be a non-stock item").format(self.item_code))

	def validate_cost_center(self):
		if self.cost_center:
			cost_center_company, cost_center_is_group = frappe.db.get_value(
				"Cost Center", self.cost_center, ["company", "is_group"]
			)
			if cost_center_company != self.company:
				frappe.throw(
					_("Cost Center {0} does not belong to Company {1}").format(
						frappe.bold(self.cost_center), frappe.bold(self.company)
					),
					title=_("Invalid Cost Center"),
				)
			if cost_center_is_group:
				frappe.throw(
					_(
						"Cost Center {0} is a group cost center and group cost centers cannot be used in transactions"
					).format(frappe.bold(self.cost_center)),
					title=_("Invalid Cost Center"),
				)

		else:
			if not frappe.get_cached_value("Company", self.company, "depreciation_cost_center"):
				frappe.throw(
					_(
						"Please set a Cost Center for the Asset or set an Asset Depreciation Cost Center for the Company {0}"
					).format(frappe.bold(self.company)),
					title=_("Missing Cost Center"),
				)

	def validate_in_use_date(self):
		if not self.available_for_use_date and self.asset_type != "Composite Component":
			frappe.throw(_("Available for use date is required"))

		for d in self.finance_books:
			if getdate(d.depreciation_start_date) < getdate(self.available_for_use_date):
				frappe.throw(
					_(
						"Depreciation Row {0}: Depreciation Posting Date cannot be before Available-for-use Date"
					).format(d.idx),
					title=_("Incorrect Date"),
				)

	def set_missing_values(self, check_category_access=False):
		if not self.asset_category:
			self.asset_category = frappe.get_cached_value("Item", self.item_code, "asset_category")

		if self.item_code and not self.get("finance_books"):
			# the category may come from the Item after the create permission check, so the
			# user's save checks it here; the Purchase Receipt's auto-created asset skips it
			if check_category_access and not self.flags.ignore_permissions:
				check_asset_category_access(self.asset_category)
			finance_books = get_finance_books_from_category(
				self.asset_category, self.net_purchase_amount, self.available_for_use_date
			)
			self.set("finance_books", finance_books)

		if self.asset_owner == "Company" and not self.asset_owner_company:
			self.asset_owner_company = self.company

	def validate_finance_books(self):
		if not self.calculate_depreciation or len(self.finance_books) == 1:
			return

		finance_books = set()

		for d in self.finance_books:
			if d.finance_book in finance_books:
				frappe.throw(
					_("Row #{0}: Please use a different Finance Book.").format(d.idx),
					title=_("Duplicate Finance Book"),
				)
			else:
				finance_books.add(d.finance_book)

			if not d.finance_book:
				frappe.throw(
					_("Row #{0}: Finance Book should not be empty since you're using multiple.").format(
						d.idx
					),
					title=_("Missing Finance Book"),
				)

	def sync_salvage_values(self):
		"""Derive salvage percentage or expected value from the other when only one changed, as the form does."""
		if self.split_from or not self.calculate_depreciation or not flt(self.net_purchase_amount):
			return

		before = self.get_doc_before_save()
		purchase_amount_changed = self.has_value_changed("net_purchase_amount")
		precision = self.precision("net_purchase_amount")
		for row in self.finance_books:
			previous = before and next((d for d in before.finance_books if d.name == row.name), None)
			value_changed = _has_changed(row, previous, "expected_value_after_useful_life")
			percentage_changed = _has_changed(row, previous, "salvage_value_percentage")
			if value_changed and percentage_changed:
				continue

			# Same operation order as asset.js, so a form recalculation rounds alike
			value_from_percentage = flt(
				flt(self.net_purchase_amount) * (flt(row.salvage_value_percentage) / 100), precision
			)
			if (
				value_changed
				and flt(row.expected_value_after_useful_life, precision) != value_from_percentage
			):
				row.salvage_value_percentage = flt(
					flt(row.expected_value_after_useful_life) * 100 / flt(self.net_purchase_amount),
					row.precision("salvage_value_percentage"),
				)
			elif percentage_changed or (purchase_amount_changed and flt(row.salvage_value_percentage)):
				row.expected_value_after_useful_life = value_from_percentage

	def validate_category(self):
		non_depreciable_category = frappe.db.get_value(
			"Asset Category", self.asset_category, "non_depreciable_category"
		)
		if self.calculate_depreciation:
			if non_depreciable_category:
				frappe.throw(
					_(
						"This asset category is marked as non-depreciable. Please disable depreciation calculation or choose a different category."
					)
				)
			# validate accounts required for asset depreciation
			get_depreciation_accounts(self.asset_category, self.company)

	def validate_precision(self):
		if self.net_purchase_amount:
			self.net_purchase_amount = flt(self.net_purchase_amount, self.precision("net_purchase_amount"))

		if self.opening_accumulated_depreciation:
			self.opening_accumulated_depreciation = flt(
				self.opening_accumulated_depreciation, self.precision("opening_accumulated_depreciation")
			)

	def validate_asset_values(self):
		if not self.asset_category:
			self.asset_category = frappe.get_cached_value("Item", self.item_code, "asset_category")

		if not flt(self.net_purchase_amount) and self.asset_type != "Composite Asset":
			frappe.throw(_("Net Purchase Amount is mandatory"), frappe.MandatoryError)

		if is_cwip_accounting_enabled(self.asset_category):
			if (
				not self.asset_type == "Existing Asset"
				and not self.asset_type == "Composite Asset"
				and not self.purchase_receipt
				and not self.purchase_invoice
			):
				frappe.throw(
					_("Please create purchase receipt or purchase invoice for the item {0}").format(
						self.item_code
					)
				)

			if (
				not self.purchase_receipt
				and self.purchase_invoice
				and not frappe.db.get_value("Purchase Invoice", self.purchase_invoice, "update_stock")
			):
				frappe.throw(
					_("Update stock must be enabled for the purchase invoice {0}").format(
						self.purchase_invoice
					)
				)

		if not self.calculate_depreciation:
			return
		else:
			if not self.finance_books:
				frappe.throw(_("Enter depreciation details"))
			if self.is_fully_depreciated:
				frappe.throw(_("Depreciation cannot be calculated for fully depreciated assets"))
			if not self.available_for_use_date:
				frappe.throw(_("Available for use date is required"), frappe.MandatoryError)

		if self.asset_type == "Existing Asset":
			return

		if self.available_for_use_date and getdate(self.available_for_use_date) < getdate(self.purchase_date):
			frappe.throw(_("Available-for-use Date should be after purchase date"))

	def validate_opening_accumulated_depreciation(self):
		if self.asset_type != "Existing Asset":
			self.opening_accumulated_depreciation = 0
			self.opening_number_of_booked_depreciations = 0
		elif not self.calculate_depreciation and flt(self.opening_accumulated_depreciation) > flt(
			self.net_purchase_amount
		):
			frappe.throw(
				_("Opening Accumulated Depreciation must be less than or equal to {0}").format(
					self.net_purchase_amount
				)
			)

	def validate_linked_purchase_documents(self):
		if self.flags.is_split_asset:
			return

		for fieldname, doctype in [
			("purchase_receipt", "Purchase Receipt"),
			("purchase_invoice", "Purchase Invoice"),
		]:
			purchase_doc = getattr(self, fieldname, None)

			if not purchase_doc:
				continue

			if frappe.db.get_value(doctype, purchase_doc, "docstatus") == 0:
				frappe.throw(
					_("{0} is in Draft. Submit it before creating the Asset.").format(
						get_link_to_form(doctype, purchase_doc)
					)
				)

			self.validate_asset_qty_with_purchase_doc(doctype, purchase_doc)

	def validate_asset_qty_with_purchase_doc(self, doctype, purchase_doc):
		Asset = frappe.qb.DocType("Asset")

		if doctype == "Purchase Invoice":
			asset_filter = Asset.purchase_invoice == purchase_doc
		else:
			asset_filter = Asset.purchase_receipt == purchase_doc

		existing_asset_qty = (
			frappe.qb.from_(Asset)
			.select(IfNull(Sum(Asset.asset_quantity), 0))
			.where((Asset.item_code == self.item_code) & (Asset.name != self.name) & (Asset.docstatus != 2))
			.where(asset_filter)
		).run()[0][0]

		PurchaseDoc = frappe.qb.DocType(doctype)
		PurchaseDocItems = frappe.qb.DocType(f"{doctype} Item")

		purchased_qty = (
			frappe.qb.from_(PurchaseDoc)
			.join(PurchaseDocItems)
			.on(PurchaseDoc.name == PurchaseDocItems.parent)
			.select(IfNull(Sum(PurchaseDocItems.qty), 0))
			.where(PurchaseDoc.name == purchase_doc)
			.where(PurchaseDocItems.item_code == self.item_code)
		).run()[0][0]

		if (existing_asset_qty + self.asset_quantity) > purchased_qty:
			frappe.throw(
				_(
					"<b>Cannot create asset.</b><br><br>"
					"You're trying to create <b>{0} asset(s)</b> from {2} {3}.<br>"
					"However, only <b>{1} item(s)</b> were purchased and <b>{4} asset(s)</b> already exist against {5}."
				).format(
					self.asset_quantity,
					purchased_qty,
					doctype,
					get_link_to_form(doctype, purchase_doc),
					existing_asset_qty,
					purchase_doc,
				)
			)

	def validate_gross_and_purchase_amount(self):
		if self.asset_type == "Existing Asset":
			return

		if self.net_purchase_amount and self.net_purchase_amount != self.purchase_amount:
			error_message = _(
				"Net Purchase Amount should be <b>equal</b> to purchase amount of one single Asset."
			)
			error_message += "<br>"
			error_message += _("Please do not book expense of multiple assets against one single Asset.")
			frappe.throw(error_message, title=_("Invalid Net Purchase Amount"))

	def make_asset_movement(self):
		reference_doctype = "Purchase Receipt" if self.purchase_receipt else "Purchase Invoice"
		reference_docname = self.purchase_receipt or self.purchase_invoice
		transaction_date = getdate(self.purchase_date)
		if reference_docname:
			posting_date, posting_time = frappe.db.get_value(
				reference_doctype, reference_docname, ["posting_date", "posting_time"]
			)
			transaction_date = get_datetime(f"{posting_date} {posting_time}")
		assets = [
			{
				"asset": self.name,
				"asset_name": self.asset_name,
				"target_location": self.location,
				"to_employee": self.custodian,
				"company": self.company,
			}
		]
		asset_movement = frappe.get_doc(
			{
				"doctype": "Asset Movement",
				"assets": assets,
				"purpose": "Receipt",
				"company": self.company,
				"transaction_date": transaction_date,
				"reference_doctype": reference_doctype,
				"reference_name": reference_docname,
			}
		).insert(ignore_permissions=True)
		asset_movement.submit()

	def set_depreciation_rate(self):
		for d in self.get("finance_books"):
			self.validate_asset_finance_books(d)
			if self.is_derived_rate_unchanged(d):
				# the stored rate came from the old values, so derive it again from the new ones
				d.rate_of_depreciation = self.get_initial_depreciation_rate(d)

			d.is_rate_of_depreciation_entered = self.is_entered_depreciation_rate(d)
			d.rate_of_depreciation = self.get_depreciation_rate(d, on_validate=True)

	def validate_asset_finance_books(self, row):
		row.expected_value_after_useful_life = flt(
			row.expected_value_after_useful_life, self.precision("net_purchase_amount")
		)

		if flt(row.expected_value_after_useful_life) < 0:
			frappe.throw(_("Row {0}: Expected Value After Useful Life cannot be negative").format(row.idx))
		if flt(row.expected_value_after_useful_life) >= flt(self.net_purchase_amount):
			frappe.throw(
				_("Row {0}: Expected Value After Useful Life must be less than Net Purchase Amount").format(
					row.idx
				)
			)

		if not row.depreciation_start_date:
			row.depreciation_start_date = get_last_day(self.available_for_use_date)
		self.validate_depreciation_start_date(row)
		self.validate_total_number_of_depreciations_and_frequency(row)
		self.validate_written_down_value_rate(row)

		if self.asset_type != "Existing Asset":
			self.opening_accumulated_depreciation = 0
			self.opening_number_of_booked_depreciations = 0
		else:
			self.validate_opening_depreciation_values(row)

		self.validate_first_depreciation_period(row)

	def validate_first_depreciation_period(self, row):
		if not self.available_for_use_date or cint(self.opening_number_of_booked_depreciations):
			return

		# a first period longer than one frequency is booked as one period, stretching the asset's life
		previous_period_end = add_months(row.depreciation_start_date, -cint(row.frequency_of_depreciation))
		if is_last_day_of_the_month(row.depreciation_start_date):
			previous_period_end = get_last_day(previous_period_end)

		if getdate(self.available_for_use_date) < getdate(previous_period_end):
			frappe.throw(
				_(
					"Row #{0}: Depreciation Posting Date is more than one depreciation period after the Available-for-use Date"
				).format(row.idx),
				title=_("Invalid Schedule"),
			)

	def validate_written_down_value_rate(self, row):
		if (
			row.depreciation_method == "Written Down Value"
			and not flt(row.rate_of_depreciation)
			and not flt(row.expected_value_after_useful_life)
		):
			frappe.throw(
				_(
					"Row #{0}: Set a Rate of Depreciation or an Expected Value After Useful Life for the Written Down Value method"
				).format(row.idx)
			)

	def validate_opening_depreciation_values(self, row):
		row.expected_value_after_useful_life = flt(
			row.expected_value_after_useful_life, self.precision("net_purchase_amount")
		)
		depreciable_amount = flt(
			flt(self.net_purchase_amount) - flt(row.expected_value_after_useful_life),
			self.precision("net_purchase_amount"),
		)
		if flt(self.opening_accumulated_depreciation) > depreciable_amount:
			frappe.throw(
				_("Row #{0}: Opening Accumulated Depreciation must be less than or equal to {1}").format(
					row.idx, depreciable_amount
				)
			)

		if self.opening_accumulated_depreciation:
			if not self.opening_number_of_booked_depreciations:
				frappe.throw(_("Please set opening number of booked depreciations"))
		else:
			self.opening_number_of_booked_depreciations = 0

		if flt(row.total_number_of_depreciations) <= cint(self.opening_number_of_booked_depreciations):
			frappe.throw(
				_(
					"Row #{0}: Total Number of Depreciations cannot be less than or equal to Opening Number of Booked Depreciations"
				).format(row.idx),
				title=_("Invalid Schedule"),
			)

	def validate_total_number_of_depreciations_and_frequency(self, row):
		if row.total_number_of_depreciations <= 0:
			frappe.throw(
				_("Row #{0}: Total Number of Depreciations must be greater than zero").format(row.idx)
			)

		if row.frequency_of_depreciation <= 0:
			frappe.throw(_("Row #{0}: Frequency of Depreciation must be greater than zero").format(row.idx))

	def validate_depreciation_start_date(self, row):
		if row.depreciation_start_date:
			if getdate(row.depreciation_start_date) < getdate(self.purchase_date):
				frappe.throw(
					_("Row #{0}: Next Depreciation Date cannot be before Purchase Date").format(row.idx)
				)

			if getdate(row.depreciation_start_date) < getdate(self.available_for_use_date):
				frappe.throw(
					_("Row #{0}: Next Depreciation Date cannot be before Available-for-use Date").format(
						row.idx
					)
				)
		else:
			frappe.throw(
				_("Row #{0}: Depreciation Start Date is required").format(row.idx),
				title=_("Invalid Schedule"),
			)

	def set_total_booked_depreciations(self):
		# set value of total number of booked depreciations field
		for fb_row in self.get("finance_books"):
			total_number_of_booked_depreciations = self.opening_number_of_booked_depreciations
			depr_schedule = get_depr_schedule(self.name, "Active", fb_row.finance_book)
			if depr_schedule:
				for je in depr_schedule:
					if je.journal_entry:
						total_number_of_booked_depreciations += 1
			fb_row.db_set("total_number_of_booked_depreciations", total_number_of_booked_depreciations)

	def validate_expected_value_after_useful_life(self):
		for row in self.get("finance_books"):
			depr_schedule = get_depr_schedule(self.name, "Draft", row.finance_book)
			if not depr_schedule:
				continue

			accumulated_depreciation_after_full_schedule = max(
				[d.accumulated_depreciation_amount for d in depr_schedule]
			)

			if accumulated_depreciation_after_full_schedule:
				asset_value_after_full_schedule = flt(
					flt(self.net_purchase_amount) - flt(accumulated_depreciation_after_full_schedule),
					self.precision("net_purchase_amount"),
				)

				if (
					row.expected_value_after_useful_life
					and row.expected_value_after_useful_life < asset_value_after_full_schedule
				):
					frappe.throw(
						_(
							"Depreciation Row {0}: Expected value after useful life must be greater than or equal to {1}"
						).format(row.idx, asset_value_after_full_schedule)
					)
				elif not row.expected_value_after_useful_life:
					row.expected_value_after_useful_life = asset_value_after_full_schedule

	def validate_cancellation(self):
		if self.status in ("In Maintenance", "Out of Order"):
			frappe.throw(
				_(
					"There are active maintenance or repairs against the asset. You must complete all of them before cancelling the asset."
				)
			)
		if self.status not in ("Submitted", "Partially Depreciated", "Fully Depreciated"):
			frappe.throw(_("Asset cannot be cancelled, as it is already {0}").format(self.status))

	def cancel_asset_capitalizations(self):
		"""Cancel the submitted capitalizations into this asset, as the asset holds their value."""
		capitalizations = frappe.get_all(
			"Asset Capitalization", filters={"target_asset": self.name, "docstatus": 1}, pluck="name"
		)
		for capitalization in capitalizations:
			if capitalization != self.flags.cancelled_by_asset_capitalization:
				frappe.get_doc("Asset Capitalization", capitalization).cancel()

	def cancel_movement_entries(self):
		# filter the parent Asset Movement's docstatus (as the original SQL did), not the child row's
		asm = frappe.qb.DocType("Asset Movement")
		asm_item = frappe.qb.DocType("Asset Movement Item")
		movements = (
			frappe.qb.from_(asm_item)
			.inner_join(asm)
			.on(asm_item.parent == asm.name)
			.select(asm.name)
			.where((asm_item.asset == self.name) & (asm.docstatus == 1))
			.run(as_dict=True)
		)

		for movement in movements:
			movement = frappe.get_doc("Asset Movement", movement.get("name"))
			if movement.purpose == "Receipt" and {d.asset for d in movement.assets} == {self.name}:
				movement.flags.ignore_permissions = True
			movement.cancel()

	def delete_depreciation_entries(self):
		if self.calculate_depreciation:
			for row in self.get("finance_books"):
				depr_schedule = get_depr_schedule(self.name, "Active", row.finance_book)

				for d in depr_schedule or []:
					if d.journal_entry:
						frappe.get_doc("Journal Entry", d.journal_entry).cancel()
		else:
			depr_entries = self.get_manual_depreciation_entries()

			for depr_entry in depr_entries or []:
				frappe.get_doc("Journal Entry", depr_entry.name).cancel()

			self.db_set(
				"value_after_depreciation",
				(flt(self.net_purchase_amount) - flt(self.opening_accumulated_depreciation)),
			)

	def set_status(self, status=None):
		"""Get and update status"""
		if not status:
			status = self.get_maintenance_status(self.get_status())
		self.db_set("status", status)

	def get_maintenance_status(self, status: str) -> str:
		"""Out of Order during a pending repair, In Maintenance while maintenance is due."""
		if self.has_pending_repair():
			return "Out of Order"
		# a fully depreciated asset has nothing left to depreciate, so it keeps that status
		if status != "Fully Depreciated" and self.has_due_maintenance():
			return "In Maintenance"
		return status

	def has_due_maintenance(self) -> bool:
		if self.docstatus != 1 or self.disposal_date or not self.maintenance_required:
			return False

		return has_due_maintenance(self.name)

	def has_pending_repair(self) -> bool:
		if self.docstatus != 1 or self.disposal_date:
			return False

		return bool(
			frappe.db.exists(
				"Asset Repair", {"asset": self.name, "repair_status": "Pending", "docstatus": ("<", 2)}
			)
		)

	def get_status(self):
		"""Returns status based on whether it is draft, submitted, scrapped or depreciated"""
		if self.docstatus == 0:
			if self.asset_type == "Composite Asset":
				status = "Work In Progress"
			else:
				status = "Draft"
		elif self.docstatus == 1:
			status = "Submitted"

			if self.journal_entry_for_scrap:
				status = "Scrapped"
			elif self.is_sold():
				status = "Sold"
			else:
				expected_value_after_useful_life = 0
				value_after_depreciation = self.value_after_depreciation

				if self.calculate_depreciation:
					idx = self.get_default_finance_book_idx() or 0
					expected_value_after_useful_life = self.finance_books[
						idx
					].expected_value_after_useful_life
					value_after_depreciation = self.finance_books[idx].value_after_depreciation

					if flt(value_after_depreciation) <= expected_value_after_useful_life:
						status = "Fully Depreciated"
					elif flt(value_after_depreciation) < flt(self.net_purchase_amount):
						status = "Partially Depreciated"
				elif self.is_fully_depreciated:
					status = "Fully Depreciated"
		elif self.docstatus == 2:
			status = "Cancelled"
		return status

	def is_sold(self) -> bool:
		if not self.disposal_date:
			return False

		return bool(
			frappe.get_all(
				"Sales Invoice",
				filters=[
					["Sales Invoice Item", "asset", "=", self.name],
					["docstatus", "=", 1],
					["is_return", "=", 0],
				],
				limit=1,
			)
		)

	def get_value_after_depreciation(self, finance_book=None):
		if not self.calculate_depreciation:
			return flt(self.value_after_depreciation, self.precision("net_purchase_amount"))

		if not finance_book:
			return flt(
				self.get("finance_books")[0].value_after_depreciation, self.precision("net_purchase_amount")
			)

		for row in self.get("finance_books"):
			if finance_book == row.finance_book:
				return flt(row.value_after_depreciation, self.precision("net_purchase_amount"))

	def sync_value_after_depreciation(self) -> None:
		"""Set the header value after depreciation to the default finance book's value."""
		if not self.calculate_depreciation or not self.get("finance_books"):
			return

		row = self.finance_books[self.get_default_finance_book_idx() or 0]
		self.db_set(
			"value_after_depreciation",
			frappe.db.get_value("Asset Finance Book", row.name, "value_after_depreciation"),
		)

	def get_default_finance_book_idx(self):
		if not self.get("default_finance_book") and self.company:
			self.default_finance_book = erpnext.get_default_finance_book(self.company)

		if self.get("default_finance_book"):
			for d in self.get("finance_books"):
				if d.finance_book == self.default_finance_book:
					return cint(d.idx) - 1

	@frappe.whitelist()
	def get_manual_depreciation_entries(self):
		(_, _, depreciation_expense_account) = get_depreciation_accounts(self.asset_category, self.company)

		gle = frappe.qb.DocType("GL Entry")

		records = (
			frappe.qb.from_(gle)
			.select(gle.voucher_no.as_("name"), gle.debit.as_("value"), gle.posting_date)
			.where(gle.against_voucher == self.name)
			.where(gle.account == depreciation_expense_account)
			.where(gle.debit != 0)
			.where(gle.is_cancelled == 0)
			.orderby(gle.posting_date)
			.orderby(gle.creation)
		).run(as_dict=True)

		return records

	def validate_make_gl_entry(self):
		if self.asset_type == "Composite Asset":
			return True

		purchase_document = self.get_purchase_document()
		if not purchase_document:
			return False

		asset_bought_with_invoice = purchase_document == self.purchase_invoice
		fixed_asset_account = self.get_fixed_asset_account()

		cwip_enabled = is_cwip_accounting_enabled(self.asset_category)
		cwip_account = self.get_cwip_account(cwip_enabled=cwip_enabled)

		if asset_bought_with_invoice:
			# with invoice purchase either expense or cwip has been booked
			expense_booked = frappe.db.exists(
				"GL Entry", {"voucher_no": purchase_document, "account": fixed_asset_account}
			)
			if expense_booked:
				# if expense is already booked from invoice then do not make gl entries regardless of cwip enabled/disabled
				return False

			cwip_booked = frappe.db.exists(
				"GL Entry", {"voucher_no": purchase_document, "account": cwip_account}
			)
			if cwip_booked:
				# if cwip is booked from invoice then make gl entries regardless of cwip enabled/disabled
				return True
		else:
			# with receipt purchase either cwip has been booked or no entries have been made
			if not cwip_account:
				# if cwip account isn't available do not make gl entries
				return False

			# if cwip is not booked from receipt then do not make gl entries
			# if cwip is booked from receipt then make gl entries
			return bool(
				frappe.db.exists("GL Entry", {"voucher_no": purchase_document, "account": cwip_account})
			)

	def get_purchase_document(self):
		asset_bought_with_invoice = self.purchase_invoice and frappe.db.get_value(
			"Purchase Invoice", self.purchase_invoice, "update_stock"
		)
		purchase_document = self.purchase_invoice if asset_bought_with_invoice else self.purchase_receipt

		return purchase_document

	def get_fixed_asset_account(self):
		fixed_asset_account = get_asset_category_account(
			"fixed_asset_account", None, self.name, None, self.asset_category, self.company
		)
		if not fixed_asset_account:
			frappe.throw(
				_("Set {0} in asset category {1} for company {2}").format(
					frappe.bold(_("Fixed Asset Account")),
					frappe.bold(self.asset_category),
					frappe.bold(self.company),
				),
				title=_("Account not Found"),
			)
		return fixed_asset_account

	def get_cwip_account(self, cwip_enabled=False):
		cwip_account = None
		try:
			cwip_account = get_asset_account(
				"capital_work_in_progress_account", self.name, self.asset_category, self.company
			)
		except Exception:
			# if no cwip account found in category or company and "cwip is enabled" then raise else silently pass
			if cwip_enabled:
				raise

		return cwip_account

	def make_gl_entries(self):
		if self.check_asset_capitalization_gl_entries():
			return

		gl_entries = []

		purchase_document = self.get_purchase_document()
		fixed_asset_account, cwip_account = self.get_fixed_asset_account(), self.get_cwip_account()

		if (self.asset_type == "Composite Asset" or (purchase_document and self.purchase_amount)) and getdate(
			self.available_for_use_date
		) <= getdate():
			cwip_credits = self.get_cwip_credits(cwip_account)
			# A component booked into the same fixed asset account has nothing left to move
			booked_amount = cwip_credits.pop(fixed_asset_account, 0)
			if not cwip_credits:
				self.db_set("booked_fixed_asset", 1)
				return

			amount_to_book = flt(self.purchase_amount - booked_amount, self.precision("purchase_amount"))
			for account, amount in cwip_credits.items():
				gl_entries.append(
					self.get_gl_dict(
						{
							"account": account,
							"against": fixed_asset_account,
							"remarks": self.get("remarks") or _("Accounting Entry for Asset"),
							"posting_date": self.available_for_use_date,
							"credit": amount,
							"credit_in_account_currency": amount,
							"cost_center": self.cost_center,
						},
						item=self,
					)
				)

			gl_entries.append(
				self.get_gl_dict(
					{
						"account": fixed_asset_account,
						"against": ", ".join(cwip_credits),
						"remarks": self.get("remarks") or _("Accounting Entry for Asset"),
						"posting_date": self.available_for_use_date,
						"debit": amount_to_book,
						"debit_in_account_currency": amount_to_book,
						"cost_center": self.cost_center,
					},
					item=self,
				)
			)

		if gl_entries:
			from erpnext.accounts.general_ledger import make_gl_entries

			make_gl_entries(gl_entries)
			self.db_set("booked_fixed_asset", 1)

	def get_cwip_credits(self, cwip_account):
		"""Credit this asset's share of each capitalized component to the account holding its value."""
		precision = self.precision("purchase_amount")
		credits = {}
		capitalizations = self.get_capitalizations_with_split_source()
		capitalized_value = sum(flt(d.total_value) for d in capitalizations)

		if capitalized_value:
			# A split asset carries only part of the capitalized value
			share = min(flt(self.purchase_amount) / capitalized_value, 1)
			components = frappe.get_all(
				"Asset Capitalization Asset Item",
				filters={
					"parenttype": "Asset Capitalization",
					"parent": ["in", [d.name for d in capitalizations]],
				},
				fields=["asset", "asset_value"],
			)
			for row in components:
				component = frappe.get_doc("Asset", row.asset)
				if component.asset_type != "Composite Component":
					continue

				# A component booked out of CWIP earlier holds its value in its fixed asset account
				if component.booked_fixed_asset:
					account = component.get_booked_fixed_asset_account()
				else:
					account = component.get_purchase_cwip_account()
					if not account and component.validate_make_gl_entry():
						account = component.get_cwip_account()

				if not account:
					continue

				credits[account] = flt(credits.get(account, 0) + flt(row.asset_value) * share, precision)

		# Rounding each share can overshoot the debit by a paisa
		excess = flt(sum(credits.values()) - flt(self.purchase_amount), precision)
		if excess > 0:
			largest = max(credits, key=credits.get)
			credits[largest] = flt(credits[largest] - excess, precision)

		own_amount = flt(flt(self.purchase_amount) - sum(credits.values()), precision)
		if own_amount > 0:
			credits[cwip_account] = flt(credits.get(cwip_account, 0) + own_amount, precision)

		return credits

	def get_booked_fixed_asset_account(self):
		"""The account this asset was booked into, which outlives a change of the category's account."""
		return (
			frappe.db.get_value(
				"GL Entry",
				{"voucher_type": "Asset", "voucher_no": self.name, "is_cancelled": 0, "debit": (">", 0)},
				"account",
			)
			or self.get_fixed_asset_account()
		)

	def get_purchase_cwip_account(self):
		"""The CWIP account the purchase row debited, which outlives a change of the category's account."""
		doctype, row = (
			("Purchase Receipt Item", self.purchase_receipt_item)
			if self.purchase_receipt_item
			else ("Purchase Invoice Item", self.purchase_invoice_item)
		)
		account = row and frappe.db.get_value(doctype, row, "expense_account")
		if (
			account
			and frappe.get_cached_value("Account", account, "account_type") == "Capital Work in Progress"
			and frappe.db.exists(
				"GL Entry",
				{"voucher_no": self.get_purchase_document(), "account": account, "is_cancelled": 0},
			)
		):
			return account

	def get_capitalizations_with_split_source(self):
		if self.asset_type != "Composite Asset":
			return []

		targets, split_from = [self.name], self.split_from
		while split_from and split_from not in targets:
			targets.append(split_from)
			split_from = frappe.db.get_value("Asset", split_from, "split_from")

		return frappe.get_all(
			"Asset Capitalization",
			filters={"target_asset": ["in", targets], "docstatus": 1},
			fields=["name", "total_value", "target_fixed_asset_account"],
		)

	def check_asset_capitalization_gl_entries(self):
		if self.asset_type == "Composite Asset":
			# A split asset is booked from the capitalization of the asset it was split from
			capitalizations = self.get_capitalizations_with_split_source()

			if capitalizations:
				# Check GL entries for the retrieved Asset Capitalization and target fixed asset account
				return has_gl_entries(
					"Asset Capitalization",
					capitalizations[0].name,
					capitalizations[0].target_fixed_asset_account,
				)
			# return if there are no submitted capitalization for given asset
			return True
		return False

	@frappe.whitelist()
	def get_depreciation_rate(self, args: str | dict | Document, on_validate: bool = False):
		args = frappe.parse_json(args)

		rate_field_precision = frappe.get_single_value("System Settings", "float_precision") or 2

		if args.get("depreciation_method") == "Double Declining Balance":
			return self.get_double_declining_balance_rate(args, rate_field_precision)
		elif args.get("depreciation_method") == "Written Down Value":
			return self.get_written_down_value_rate(args, rate_field_precision, on_validate)

	def is_derived_rate_unchanged(self, row) -> bool:
		"""A rate that was derived from the old values, not entered, and that this save did not change."""
		before = self.get_doc_before_save()
		previous = before and before.get("finance_books", {"name": row.name})
		precision = row.precision("rate_of_depreciation")
		return bool(
			previous
			and row.depreciation_method == "Written Down Value"
			and flt(row.expected_value_after_useful_life)
			and not row.is_rate_of_depreciation_entered
			and flt(previous[0].rate_of_depreciation, precision) == flt(row.rate_of_depreciation, precision)
			# rows saved before the entered flag existed have it unset, so judge by the old values
			and not before.is_entered_depreciation_rate(previous[0])
		)

	def is_entered_depreciation_rate(self, settings: Document | dict) -> bool:
		"""A Written Down Value rate is entered when it differs from the rate derived from the salvage value.

		`settings` is a finance book row or a depreciation schedule that recorded its original values."""
		rate = flt(settings.get("rate_of_depreciation"))
		if settings.get("depreciation_method") != "Written Down Value" or not rate:
			return False
		if not flt(settings.get("expected_value_after_useful_life")):
			return True

		precision = frappe.get_precision("Asset Finance Book", "rate_of_depreciation")
		return flt(rate, precision) != flt(self.get_initial_depreciation_rate(settings), precision)

	def get_initial_depreciation_rate(self, settings: Document | dict) -> float:
		fieldnames = (
			"depreciation_method",
			"expected_value_after_useful_life",
			"total_number_of_depreciations",
			"frequency_of_depreciation",
		)
		return self.get_depreciation_rate({fieldname: settings.get(fieldname) for fieldname in fieldnames})

	def get_double_declining_balance_rate(self, args, rate_field_precision):
		return flt(
			200.0
			/ (
				(
					flt(args.get("total_number_of_depreciations"), 2)
					* flt(args.get("frequency_of_depreciation"))
				)
				/ 12
			),
			rate_field_precision,
		)

	def get_written_down_value_rate(self, args, rate_field_precision, on_validate):
		if args.get("rate_of_depreciation") and on_validate:
			return args.get("rate_of_depreciation")

		if args.get("rate_of_depreciation") and not flt(args.get("expected_value_after_useful_life")):
			return args.get("rate_of_depreciation")

		if flt(args.get("value_after_depreciation")):
			current_asset_value = flt(args.get("value_after_depreciation"))
		else:
			current_asset_value = flt(self.net_purchase_amount) - flt(self.opening_accumulated_depreciation)

		value = flt(args.get("expected_value_after_useful_life")) / current_asset_value

		pending_number_of_depreciations = (
			flt(args.get("total_number_of_depreciations"), 2)
			- flt(self.opening_number_of_booked_depreciations)
			- flt(args.get("total_number_of_booked_depreciations"))
		)
		pending_years = (
			pending_number_of_depreciations * flt(args.get("frequency_of_depreciation"))
			+ cint(args.get("increase_in_asset_life"))
		) / 12

		depreciation_rate = 100 * (1 - math.pow(value, 1.0 / pending_years))
		return flt(depreciation_rate, rate_field_precision)


def has_gl_entries(doctype, docname, target_account):
	gl_entry = frappe.qb.DocType("GL Entry")
	gl_entries = (
		frappe.qb.from_(gl_entry)
		.select(gl_entry.account)
		.where(
			(gl_entry.voucher_type == doctype)
			& (gl_entry.voucher_no == docname)
			& (gl_entry.debit != 0)
			& (gl_entry.account == target_account)
		)
		.run(as_dict=True)
	)
	return len(gl_entries) > 0


def update_maintenance_status():
	assets = frappe.get_all(
		"Asset", filters={"docstatus": 1, "maintenance_required": 1, "disposal_date": ("is", "not set")}
	)

	for asset in assets:
		frappe.get_doc("Asset", asset.name).set_status()


def has_due_maintenance(asset_name: str) -> bool:
	return bool(
		frappe.db.exists(
			"Asset Maintenance Log",
			{
				"asset_name": asset_name,
				"docstatus": 0,
				"maintenance_status": ("in", ["Planned", "Overdue"]),
				"due_date": ("<=", today()),
			},
		)
	)


def make_post_gl_entry():
	asset_categories = frappe.db.get_all("Asset Category", fields=["name", "enable_cwip_accounting"])

	for asset_category in asset_categories:
		if cint(asset_category.enable_cwip_accounting):
			assets = frappe.get_all(
				"Asset",
				filters={
					"asset_category": asset_category.name,
					"booked_fixed_asset": 0,
					"available_for_use_date": ("<=", nowdate()),
					"docstatus": 1,
				},
				fields=["name", "asset_type"],
			)

			for asset in assets:
				if asset.asset_type != "Composite Component" or not is_cleared_by_composite(asset.name):
					post_cwip_gl_entry(asset.name)


def is_cleared_by_composite(asset_name: str) -> bool:
	"""A composite clears its components' CWIP, unless its capitalization booked it instead."""
	capitalization = frappe.db.get_value(
		"Asset Capitalization Asset Item",
		{"asset": asset_name, "parenttype": "Asset Capitalization", "docstatus": 1},
		"parent",
	)
	target_asset = capitalization and frappe.db.get_value(
		"Asset Capitalization", capitalization, "target_asset"
	)
	if not target_asset:
		return False

	composite = frappe.get_doc("Asset", target_asset)
	# The daily job books a composite later only when its category has CWIP on
	if not (composite.booked_fixed_asset or is_cwip_accounting_enabled(composite.asset_category)):
		return False

	return not composite.check_asset_capitalization_gl_entries()


def post_cwip_gl_entry(asset_name: str) -> None:
	"""Move an asset out of CWIP; a failure is logged so that the other assets are still posted."""
	frappe.db.savepoint("cwip_gl_entry")
	try:
		asset = frappe.get_doc("Asset", asset_name)
		if asset.validate_make_gl_entry():
			asset.make_gl_entries()
	except Exception:
		frappe.db.rollback(save_point="cwip_gl_entry")
		frappe.log_error(
			title=_("Could not move asset {0} out of CWIP").format(asset_name),
			reference_doctype="Asset",
			reference_name=asset_name,
		)


def get_asset_naming_series():
	meta = frappe.get_meta("Asset")
	return meta.get_field("naming_series").options


@frappe.whitelist()
def get_item_details(
	item_code: str,
	asset_category: str,
	net_purchase_amount: float,
	available_for_use_date: DateTimeLikeObject | None = None,
):
	check_asset_category_access(asset_category)
	return get_finance_books_from_category(asset_category, net_purchase_amount, available_for_use_date)


def check_asset_category_access(asset_category):
	# the rule link search uses: other companies' account rows don't hide the category
	if not frappe.get_list("Asset Category", filters={"name": asset_category}, pluck="name", limit=1):
		frappe.throw(
			_("You do not have permission to access Asset Category {0}").format(frappe.bold(asset_category)),
			frappe.PermissionError,
		)


def get_finance_books_from_category(asset_category, net_purchase_amount, available_for_use_date=None):
	asset_category_doc = frappe.get_cached_doc("Asset Category", asset_category)
	books = []
	for d in asset_category_doc.finance_books:
		books.append(
			{
				"finance_book": d.finance_book,
				"depreciation_method": d.depreciation_method,
				"total_number_of_depreciations": d.total_number_of_depreciations,
				"frequency_of_depreciation": d.frequency_of_depreciation,
				"daily_prorata_based": d.daily_prorata_based,
				"shift_based": d.shift_based,
				"salvage_value_percentage": d.salvage_value_percentage,
				"expected_value_after_useful_life": flt(net_purchase_amount)
				* flt(d.salvage_value_percentage / 100),
				"depreciation_start_date": d.depreciation_start_date
				or get_last_day(available_for_use_date or nowdate()),
				"rate_of_depreciation": d.rate_of_depreciation,
			}
		)

	return books


# Company default account to use when the asset category has no account
COMPANY_DEFAULT_ACCOUNT_PURPOSES = {
	"accumulated_depreciation_account": ACCUMULATED_DEPRECIATION,
	"depreciation_expense_account": DEPRECIATION_EXPENSE,
	"capital_work_in_progress_account": CAPITAL_WORK_IN_PROGRESS,
}


def get_asset_account(account_name, asset=None, asset_category=None, company=None):
	account = None
	if asset:
		account = get_asset_category_account(
			account_name, asset=asset, asset_category=asset_category, company=company
		)

	if not asset and not account:
		account = get_asset_category_account(account_name, asset_category=asset_category, company=company)

	if not account and account_name in COMPANY_DEFAULT_ACCOUNT_PURPOSES:
		account = get_default_account(company, COMPANY_DEFAULT_ACCOUNT_PURPOSES[account_name])

	if not account:
		if not asset_category:
			frappe.throw(_("Set {0} in company {1}").format(account_name.replace("_", " ").title(), company))
		else:
			frappe.throw(
				_("Set {0} in asset category {1} or company {2}").format(
					account_name.replace("_", " ").title(), asset_category, company
				)
			)

	return account


def is_cwip_accounting_enabled(asset_category):
	return cint(frappe.db.get_value("Asset Category", asset_category, "enable_cwip_accounting"))


@frappe.whitelist()
def get_asset_value_after_depreciation(
	asset_name: str,
	finance_book: str | None = None,
):
	# one of the three calling forms is the boundary; Asset itself excludes the roles holding Asset Value Adjustment write
	if not any(
		frappe.has_permission(dt, "write")
		for dt in ("Asset Value Adjustment", "Asset Capitalization", "Asset Repair")
	):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	asset = frappe.get_doc("Asset", asset_name)

	_check_asset_company(asset.company)

	if not asset.calculate_depreciation:
		return flt(asset.value_after_depreciation)

	return asset.get_value_after_depreciation(finance_book)


def _check_asset_company(company: str | None) -> None:
	"""Keep a company-restricted caller inside their own companies; a no-op for everyone else."""
	from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_companies

	allowed_companies = get_allowed_companies(frappe.session.user, "Asset")
	if allowed_companies and company and company not in allowed_companies:
		frappe.throw(_("Not permitted for {0}").format(company), frappe.PermissionError)


@frappe.whitelist()
def has_active_capitalization(asset: str):
	frappe.has_permission("Asset", doc=asset, throw=True)

	active_capitalizations = frappe.db.count(
		"Asset Capitalization", filters={"target_asset": asset, "docstatus": 1}
	)
	return active_capitalizations > 0


@frappe.whitelist()
def get_values_from_purchase_doc(
	purchase_doc_name: str,
	item_code: str,
	doctype: str,
	asset: str | None = None,
):
	# `doctype` is caller-supplied and reaches frappe.get_doc() as the doctype itself, so without
	# this list any document with an `items` table could be read for its valuation rates. The two
	# values below are the only ones this function handles — see the branches further down.
	if doctype not in ("Purchase Receipt", "Purchase Invoice"):
		frappe.throw(_("Invalid document type"), frappe.PermissionError)

	# The caller is filling in an Asset, and the values come from the purchase document, so both
	# Asset write and read on that document are needed.
	frappe.has_permission("Asset", "write", throw=True)

	purchase_doc = frappe.get_doc(doctype, purchase_doc_name, check_permission="read")

	_check_asset_company(purchase_doc.company)

	matching_items = purchase_doc.get("items", {"item_code": item_code})

	if not matching_items:
		frappe.throw(_("Selected {0} does not contain the Item Code {1}").format(doctype, item_code))

	if asset:
		asset = frappe.get_doc("Asset", asset, check_permission="write")

	fieldname = frappe.scrub(doctype)
	linked_asset_qty = get_linked_asset_qty(
		fieldname + "_item", [item.name for item in matching_items], asset.name if asset else None
	)
	if asset and asset.get(fieldname) == purchase_doc_name:
		matching_items.sort(key=lambda item: item.name != asset.get(fieldname + "_item"))

	for item in matching_items:
		asset_quantity = flt(item.qty) - flt(linked_asset_qty.get(item.name))
		if asset_quantity > 0:
			break
	else:
		frappe.throw(
			_("All quantities of Item {0} in {1} are already linked to Assets.").format(
				frappe.bold(item_code), get_link_to_form(doctype, purchase_doc_name)
			),
			title=_("No Available Purchase Row"),
		)

	return {
		"company": purchase_doc.company,
		"purchase_date": purchase_doc.get("posting_date"),
		"net_purchase_amount": flt(item.valuation_rate) * flt(item.conversion_factor or 1) * asset_quantity,
		"asset_quantity": asset_quantity,
		"cost_center": item.cost_center or purchase_doc.get("cost_center"),
		"asset_location": item.get("asset_location"),
		"purchase_receipt_item": item.name if doctype == "Purchase Receipt" else None,
		"purchase_invoice_item": item.name if doctype == "Purchase Invoice" else None,
	}


def _has_changed(row, previous, fieldname):
	"""A new row counts as changed from zero."""
	return flt(previous.get(fieldname) if previous else 0) != flt(row.get(fieldname))
