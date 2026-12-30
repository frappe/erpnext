# Copyright (c) 2016, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import json
import math

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import (
	add_months,
	cint,
	cstr,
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
from erpnext import _refuse
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import get_dimensions
from erpnext.accounts.general_ledger import make_reverse_gl_entries
from erpnext.assets.doctype.asset.depreciation import (
	_get_disposal_account_and_cost_center,
	get_comma_separated_links,
	get_depreciation_accounts,
	get_gross_asset_value,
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
from erpnext.controllers.buying_controller import get_linked_asset_qty, get_purchase_row_balance

SPLIT_ASSET_AMOUNT_FIELDS = (
	"net_purchase_amount",
	"additional_asset_cost",
	"opening_accumulated_depreciation",
	"value_after_depreciation",
	"value_adjustment_amount",
)
SPLIT_FINANCE_BOOK_AMOUNT_FIELDS = (
	"value_after_depreciation",
	"expected_value_after_useful_life",
	"value_adjustment_amount",
)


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

		if self.calculate_depreciation:
			# Is Fully Depreciated is only applicable to manually entered existing assets
			self.is_fully_depreciated = 0

	def before_save(self):
		self.total_asset_cost = self.net_purchase_amount + self.additional_asset_cost
		self.status = self.get_status()

	def create_asset_depreciation_schedule(self):
		self.set_depr_rate_and_value_after_depreciation()

		if self.split_from or not self.calculate_depreciation:
			return

		created_schedules = []
		for fb_row in self.get("finance_books"):
			if not fb_row.rate_of_depreciation:
				fb_row.rate_of_depreciation = self.get_depreciation_rate(fb_row, on_validate=True)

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

		self.db_set(
			"value_after_depreciation",
			flt(self.net_purchase_amount)
			- flt(self.opening_accumulated_depreciation)
			+ flt(self.additional_asset_cost),
			update_modified=False,
		)
		if self.calculate_depreciation:
			self.set_depreciation_rate()
			for d in self.finance_books:
				d.db_set("value_after_depreciation", self.value_after_depreciation)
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
		purchase_doc = self.purchase_receipt or self.purchase_invoice

		if not purchase_doc:
			return

		self.set(
			frappe.scrub(purchase_doc_type) + "_item", self.get_linked_item(purchase_doc_type, purchase_doc)
		)

	def get_linked_item(self, purchase_doc_type, purchase_doc):
		purchase_doc = frappe.get_doc(purchase_doc_type, purchase_doc)
		fieldname = frappe.scrub(purchase_doc_type) + "_item"
		matching_items = purchase_doc.get("items", {"item_code": self.item_code})

		for item in matching_items:
			if item.name == self.get(fieldname) and (not self.is_new() or self.flags.is_split_asset):
				return item.name

		linked_asset_qty = get_linked_asset_qty(fieldname, [item.name for item in matching_items], self.name)
		matching_items = [
			item
			for item in matching_items
			if flt(item.qty) - flt(linked_asset_qty.get(item.name)) >= self.asset_quantity
		]
		for item in matching_items:
			if item.name == self.get(fieldname):
				return item.name

		precision = self.precision("net_purchase_amount")
		for item in matching_items:
			for rate in (
				flt(item.base_net_rate),
				flt(item.valuation_rate) * flt(item.conversion_factor or 1),
			):
				if flt(rate * self.asset_quantity, precision) == flt(self.net_purchase_amount, precision):
					return item.name

		if len(matching_items) == 1:
			return matching_items[0].name

	def validate_asset_and_reference(self):
		if self.purchase_invoice or self.purchase_receipt:
			reference_doc = "Purchase Invoice" if self.purchase_invoice else "Purchase Receipt"
			reference_name = self.purchase_invoice or self.purchase_receipt
			reference_doc = frappe.get_doc(reference_doc, reference_name)
			if reference_doc.get("company") != self.company:
				frappe.throw(
					_("Company of asset {0} and purchase document {1} doesn't matches.").format(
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
					_("Cost Center {} doesn't belong to Company {}").format(
						frappe.bold(self.cost_center), frappe.bold(self.company)
					),
					title=_("Invalid Cost Center"),
				)
			if cost_center_is_group:
				frappe.throw(
					_(
						"Cost Center {} is a group cost center and group cost centers cannot be used in transactions"
					).format(frappe.bold(self.cost_center)),
					title=_("Invalid Cost Center"),
				)

		else:
			if not frappe.get_cached_value("Company", self.company, "depreciation_cost_center"):
				frappe.throw(
					_(
						"Please set a Cost Center for the Asset or set an Asset Depreciation Cost Center for the Company {}"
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
					_("Row #{}: Please use a different Finance Book.").format(d.idx),
					title=_("Duplicate Finance Book"),
				)
			else:
				finance_books.add(d.finance_book)

			if not d.finance_book:
				frappe.throw(
					_("Row #{}: Finance Book should not be empty since you're using multiple.").format(d.idx),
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
		if self.calculate_depreciation and non_depreciable_category:
			frappe.throw(
				_(
					"This asset category is marked as non-depreciable. Please disable depreciation calculation or choose a different category."
				)
			)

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
				d.db_set("rate_of_depreciation", self.get_initial_depreciation_rate(d), update_modified=False)

			d.db_set(
				"is_rate_of_depreciation_entered",
				self.is_entered_depreciation_rate(d),
				update_modified=False,
			)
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
		movements = frappe.db.sql(
			"""SELECT asm.name, asm.docstatus
			FROM `tabAsset Movement` asm, `tabAsset Movement Item` asm_item
			WHERE asm_item.parent=asm.name and asm_item.asset=%s and asm.docstatus=1""",
			self.name,
			as_dict=1,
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
					row = self.finance_books[self.get_default_finance_book_idx() or 0]
					expected_value_after_useful_life = row.expected_value_after_useful_life
					value_after_depreciation = row.value_after_depreciation
					precision = self.precision("net_purchase_amount")
					depreciated_amount = get_gross_asset_value(self, row.finance_book) - flt(
						value_after_depreciation
					)

					if flt(value_after_depreciation) <= expected_value_after_useful_life:
						status = "Fully Depreciated"
					# a split rounds only the purchase amount, so allow two units of drift
					elif flt(depreciated_amount, precision) > 2 / 10**precision:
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

		query = """SELECT name FROM `tabGL Entry` WHERE voucher_no = %s and account = %s"""
		if asset_bought_with_invoice:
			# with invoice purchase either expense or cwip has been booked
			expense_booked = frappe.db.sql(query, (purchase_document, fixed_asset_account), as_dict=1)
			if expense_booked:
				# if expense is already booked from invoice then do not make gl entries regardless of cwip enabled/disabled
				return False

			cwip_booked = frappe.db.sql(query, (purchase_document, cwip_account), as_dict=1)
			if cwip_booked:
				# if cwip is booked from invoice then make gl entries regardless of cwip enabled/disabled
				return True
		else:
			# with receipt purchase either cwip has been booked or no entries have been made
			if not cwip_account:
				# if cwip account isn't available do not make gl entries
				return False

			cwip_booked = frappe.db.sql(query, (purchase_document, cwip_account), as_dict=1)
			# if cwip is not booked from receipt then do not make gl entries
			# if cwip is booked from receipt then make gl entries
			return cwip_booked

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
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": cwip_account,
						"against": fixed_asset_account,
						"remarks": self.get("remarks") or _("Accounting Entry for Asset"),
						"posting_date": self.available_for_use_date,
						"credit": self.purchase_amount,
						"credit_in_account_currency": self.purchase_amount,
						"cost_center": self.cost_center,
					},
					item=self,
				)
			)

			gl_entries.append(
				self.get_gl_dict(
					{
						"account": fixed_asset_account,
						"against": cwip_account,
						"remarks": self.get("remarks") or _("Accounting Entry for Asset"),
						"posting_date": self.available_for_use_date,
						"debit": self.purchase_amount,
						"debit_in_account_currency": self.purchase_amount,
						"cost_center": self.cost_center,
					},
					item=self,
				)
			)

		if gl_entries:
			from erpnext.accounts.general_ledger import make_gl_entries

			make_gl_entries(gl_entries)
			self.db_set("booked_fixed_asset", 1)

	def check_asset_capitalization_gl_entries(self):
		if self.asset_type == "Composite Asset":
			result = frappe.db.get_value(
				"Asset Capitalization",
				{"target_asset": self.name, "docstatus": 1},
				["name", "target_fixed_asset_account"],
			)

			if result:
				asset_capitalization, target_fixed_asset_account = result
				# Check GL entries for the retrieved Asset Capitalization and target fixed asset account
				return has_gl_entries(
					"Asset Capitalization", asset_capitalization, target_fixed_asset_account
				)
			# return if there are no submitted capitalization for given asset
			return True
		return False

	@frappe.whitelist()
	def get_depreciation_rate(self, args, on_validate=False):
		if isinstance(args, str):
			args = json.loads(args)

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
			assets = frappe.db.get_all(
				"Asset",
				filters={
					"asset_category": asset_category.name,
					"booked_fixed_asset": 0,
					"available_for_use_date": ("<=", nowdate()),
					"docstatus": 1,
				},
				pluck="name",
			)

			for asset in assets:
				post_cwip_gl_entry(asset)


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
def make_sales_invoice(asset, item_code, company, sell_qty, serial_no=None):
	asset_doc = frappe.get_doc("Asset", asset)
	si = frappe.new_doc("Sales Invoice")
	si.company = company
	si.currency = frappe.get_cached_value("Company", company, "default_currency")
	disposal_account, depreciation_cost_center = _get_disposal_account_and_cost_center(company)
	si.append(
		"items",
		{
			"item_code": item_code,
			"is_fixed_asset": 1,
			"asset": asset,
			"income_account": disposal_account,
			"serial_no": serial_no,
			"cost_center": depreciation_cost_center,
			"qty": sell_qty,
		},
	)

	accounting_dimensions = get_dimensions(with_cost_center_and_project=True)
	for dimension in accounting_dimensions[0]:
		si.update(
			{
				dimension["fieldname"]: asset_doc.get(dimension["fieldname"])
				or dimension.get("default_dimension")
			}
		)

	si.set_missing_values()
	return si


@frappe.whitelist()
def create_asset_maintenance(asset, item_code, item_name, asset_category, company):
	asset_maintenance = frappe.new_doc("Asset Maintenance")
	asset_maintenance.update(
		{
			"asset_name": asset,
			"company": company,
			"item_code": item_code,
			"item_name": item_name,
			"asset_category": asset_category,
		}
	)
	return asset_maintenance


@frappe.whitelist()
def create_asset_repair(company, asset, asset_name):
	asset_repair = frappe.new_doc("Asset Repair")
	asset_repair.update({"company": company, "asset": asset, "asset_name": asset_name})
	return asset_repair


@frappe.whitelist()
def create_asset_capitalization(company, asset, asset_name, item_code):
	asset_capitalization = frappe.new_doc("Asset Capitalization")
	asset_capitalization.update(
		{
			"target_asset": asset,
			"company": company,
			"target_asset_name": asset_name,
			"target_item_code": item_code,
		}
	)
	return asset_capitalization


@frappe.whitelist()
def create_asset_value_adjustment(asset, asset_category, company):
	asset_value_adjustment = frappe.new_doc("Asset Value Adjustment")
	asset_value_adjustment.update({"asset": asset, "company": company, "asset_category": asset_category})
	return asset_value_adjustment


@frappe.whitelist(methods=["POST"])
def transfer_asset(args):
	args = json.loads(args)

	if args.get("serial_no"):
		args["quantity"] = len(args.get("serial_no").split("\n"))

	movement_entry = frappe.new_doc("Asset Movement")
	movement_entry.update(args)
	movement_entry.insert()
	movement_entry.submit()

	frappe.db.commit()

	frappe.msgprint(
		_("Asset Movement record {0} created")
		.format("<a href='/app/Form/Asset Movement/{0}'>{0}</a>")
		.format(movement_entry.name)
	)


@frappe.whitelist()
def get_item_details(item_code, asset_category, net_purchase_amount, available_for_use_date=None):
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


def get_asset_account(account_name, asset=None, asset_category=None, company=None):
	account = None
	if asset:
		account = get_asset_category_account(
			account_name, asset=asset, asset_category=asset_category, company=company
		)

	if not asset and not account:
		account = get_asset_category_account(account_name, asset_category=asset_category, company=company)

	if not account:
		account = frappe.get_cached_value("Company", company, account_name)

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


@frappe.whitelist()
def make_journal_entry(asset_name):
	frappe.has_permission("Asset", "read", asset_name, throw=True)
	asset = frappe.get_doc("Asset", asset_name)
	(
		fixed_asset_account,
		accumulated_depreciation_account,
		depreciation_expense_account,
	) = get_depreciation_accounts(asset.asset_category, asset.company)

	depreciation_cost_center, depreciation_series = frappe.get_cached_value(
		"Company", asset.company, ["depreciation_cost_center", "series_for_depreciation_entry"]
	)
	depreciation_cost_center = asset.cost_center or depreciation_cost_center

	je = frappe.new_doc("Journal Entry")
	je.voucher_type = "Depreciation Entry"
	je.naming_series = depreciation_series
	je.company = asset.company
	je.remark = _("Depreciation Entry against asset {0}").format(asset_name)

	je.append(
		"accounts",
		{
			"account": depreciation_expense_account,
			"reference_type": "Asset",
			"reference_name": asset.name,
			"cost_center": depreciation_cost_center,
		},
	)

	je.append(
		"accounts",
		{
			"account": accumulated_depreciation_account,
			"reference_type": "Asset",
			"reference_name": asset.name,
		},
	)

	return je


@frappe.whitelist()
def make_asset_movement(assets: str | list, purpose: str | None = None):
	import json

	if isinstance(assets, str):
		assets = json.loads(assets)

	if len(assets) == 0:
		frappe.throw(_("At least one asset has to be selected."))

	asset_movement = frappe.new_doc("Asset Movement")
	asset_movement.quantity = len(assets)
	for asset in assets:
		asset["name"] = cstr(asset.get("name"))
		if not asset["name"] or not frappe.has_permission("Asset", "select", doc=asset["name"]):
			_refuse()

		asset = frappe.get_doc("Asset", asset.get("name"))
		asset_movement.company = asset.get("company")
		asset_movement.append(
			"assets",
			{
				"asset": asset.get("name"),
				"source_location": asset.get("location"),
				"from_employee": asset.get("custodian"),
			},
		)

	if asset_movement.get("assets"):
		return asset_movement.as_dict()


def is_cwip_accounting_enabled(asset_category):
	return cint(frappe.db.get_value("Asset Category", asset_category, "enable_cwip_accounting"))


@frappe.whitelist()
def get_asset_value_after_depreciation(asset_name, finance_book=None):
	"""Whitelisted entry point: authorise the caller, then return the value."""
	# one of the three calling forms is the boundary; Asset itself excludes the roles holding Asset Value Adjustment write
	if not any(
		frappe.has_permission(dt, "write")
		for dt in ("Asset Value Adjustment", "Asset Capitalization", "Asset Repair")
	):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	# select-or-read: these roles hold `select` on Asset, which does not satisfy a `read` check.
	# Guard only here -- the in-process callers use _get_asset_value_after_depreciation() below.
	ptype = "select" if frappe.only_has_select_perm("Asset") else "read"
	frappe.has_permission("Asset", ptype, doc=asset_name, throw=True)

	return _get_asset_value_after_depreciation(asset_name, finance_book)


def _get_asset_value_after_depreciation(asset_name, finance_book=None):
	asset = frappe.get_doc("Asset", asset_name)

	if not asset.calculate_depreciation:
		return flt(asset.value_after_depreciation)

	return asset.get_value_after_depreciation(finance_book)


@frappe.whitelist()
def has_active_capitalization(asset):
	frappe.has_permission("Asset", doc=asset, throw=True)

	active_capitalizations = frappe.db.count(
		"Asset Capitalization", filters={"target_asset": asset, "docstatus": 1}
	)
	return active_capitalizations > 0


@frappe.whitelist()
def get_values_from_purchase_doc(
	purchase_doc_name: str, item_code: str, doctype: str, asset: str | None = None
):
	# `doctype` is caller-supplied and reaches frappe.get_doc(), so without this list any document with
	# an `items` table could be read for its valuation rates.
	if doctype not in ("Purchase Receipt", "Purchase Invoice"):
		frappe.throw(_("Invalid document type"), frappe.PermissionError)

	# The Asset form is the boundary: Quality Manager writes Assets but reads neither Purchase Receipt
	# nor Purchase Invoice, so the purchase document cannot be it.
	frappe.has_permission("Asset", "write", throw=True)

	# and the purchase document itself, whose company, posting date and amount are returned below.
	# Asset write is not authority to read a Purchase Receipt or Invoice.
	purchase_doc = frappe.get_doc(doctype, purchase_doc_name, check_permission="read")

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
		"net_purchase_amount": get_purchase_row_balance(
			fieldname + "_item", item, asset.name if asset else None, asset_quantity
		),
		"asset_quantity": asset_quantity,
		"cost_center": item.cost_center or purchase_doc.get("cost_center"),
		"asset_location": item.get("asset_location"),
		"purchase_receipt_item": item.name if doctype == "Purchase Receipt" else None,
		"purchase_invoice_item": item.name if doctype == "Purchase Invoice" else None,
	}


@frappe.whitelist()
def split_asset(asset_name, split_qty):
	"""Split an asset into two based on the given quantity."""
	existing_asset = frappe.get_doc("Asset", asset_name)
	split_qty = cint(split_qty)

	validate_asset_split(existing_asset, split_qty)
	remaining_qty = existing_asset.asset_quantity - split_qty

	# Create new asset and update existing one
	splitted_asset = create_new_asset_from_split(existing_asset, split_qty)
	update_existing_asset_after_split(existing_asset, remaining_qty, splitted_asset)

	return splitted_asset


def validate_asset_split(existing_asset, split_qty):
	if existing_asset.docstatus != 1 or existing_asset.status in ("Sold", "Scrapped", "Capitalized"):
		frappe.throw(
			_("Asset {0} cannot be split, as it is {1}").format(existing_asset.name, existing_asset.status)
		)

	if split_qty <= 0:
		frappe.throw(_("Split Quantity must be greater than zero"))
	if split_qty >= existing_asset.asset_quantity:
		frappe.throw(_("Split Quantity must be less than Asset Quantity"))


def create_new_asset_from_split(existing_asset, split_qty):
	"""Create a new asset from the split quantity."""
	return process_asset_split(existing_asset, split_qty, is_new_asset=True)


def update_existing_asset_after_split(existing_asset, remaining_qty, splitted_asset):
	"""Update the existing asset with the remaining quantity."""
	process_asset_split(existing_asset, remaining_qty, splitted_asset=splitted_asset)


def process_asset_split(existing_asset, split_qty, splitted_asset=None, is_new_asset=False):
	"""Handle asset creation or update during the split."""
	scaling_factor = flt(split_qty) / flt(existing_asset.asset_quantity)
	new_asset = frappe.copy_doc(existing_asset) if is_new_asset else splitted_asset
	asset_doc = new_asset if is_new_asset else existing_asset
	asset_doc.flags.is_split_asset = True

	set_split_asset_values(asset_doc, scaling_factor, split_qty, existing_asset, splitted_asset, is_new_asset)
	log_asset_activity(existing_asset, asset_doc, splitted_asset, is_new_asset)

	# Update finance books and depreciation schedules
	update_finance_books(asset_doc, existing_asset, new_asset, scaling_factor, is_new_asset)
	return new_asset


def set_split_asset_values(
	asset_doc, scaling_factor, split_qty, existing_asset, splitted_asset, is_new_asset
):
	split_amounts(asset_doc, SPLIT_ASSET_AMOUNT_FIELDS, scaling_factor, splitted_asset)
	asset_doc.purchase_amount = asset_doc.net_purchase_amount
	asset_doc.total_asset_cost = flt(
		asset_doc.net_purchase_amount + asset_doc.additional_asset_cost,
		asset_doc.precision("total_asset_cost"),
	)
	asset_doc.asset_quantity = split_qty
	asset_doc.split_from = existing_asset.name if is_new_asset else None

	for idx, row in enumerate(asset_doc.get("finance_books")):
		split_row = None if is_new_asset else splitted_asset.finance_books[idx]
		split_amounts(row, SPLIT_FINANCE_BOOK_AMOUNT_FIELDS, scaling_factor, split_row)

	if is_new_asset:
		set_split_values_after_depreciation(asset_doc, existing_asset, scaling_factor)
	else:
		asset_doc.flags.ignore_validate_update_after_submit = True
		asset_doc.save()


def split_amounts(doc, fieldnames, scaling_factor, split_doc=None):
	for fieldname in fieldnames:
		amount = flt(doc.get(fieldname))
		# the remaining part takes what the split part did not, so both add up to the original
		amount = amount - flt(split_doc.get(fieldname)) if split_doc else amount * scaling_factor
		doc.set(fieldname, flt(amount, doc.precision(fieldname)))


def set_split_values_after_depreciation(asset_doc, existing_asset, scaling_factor):
	# scale what was depreciated, not what is left, so the value matches the scaled schedule rows
	docs = [(asset_doc, existing_asset, existing_asset.default_finance_book)]
	for row, existing_row in zip(asset_doc.finance_books, existing_asset.finance_books, strict=True):
		docs.append((row, existing_row, existing_row.finance_book))

	for doc, existing_doc, finance_book in docs:
		precision = doc.precision("value_after_depreciation")
		gross_value = get_gross_asset_value(asset_doc, finance_book)
		depreciated = get_gross_asset_value(existing_asset, finance_book) - flt(
			existing_doc.value_after_depreciation
		)
		doc.value_after_depreciation = flt(
			gross_value - flt(depreciated * scaling_factor, precision), precision
		)


def log_asset_activity(existing_asset, asset_doc, splitted_asset, is_new_asset):
	if is_new_asset:
		asset_doc.insert()
		add_asset_activity(
			asset_doc.name,
			_("Asset created after being split from Asset {0}").format(
				get_link_to_form("Asset", existing_asset.name)
			),
		)
		asset_doc.submit()
		asset_doc.set_status()
	else:
		add_asset_activity(
			existing_asset.name,
			_("Asset updated after being split into Asset {0}").format(
				get_link_to_form("Asset", splitted_asset.name)
			),
		)


def update_finance_books(asset_doc, existing_asset, new_asset, scaling_factor, is_new_asset):
	"""Update finance books and depreciation schedules for the asset."""
	for fb_row in asset_doc.get("finance_books"):
		reschedule_depr_for_updated_asset(existing_asset, new_asset, fb_row, scaling_factor, is_new_asset)

	# Add references in journal entries for new asset
	if is_new_asset:
		for row in new_asset.get("finance_books"):
			depr_schedule_doc = get_depr_schedule(new_asset.name, "Active", row.finance_book)
			for schedule in depr_schedule_doc:
				if schedule.journal_entry:
					add_reference_in_jv_on_split(
						schedule.journal_entry,
						new_asset.name,
						existing_asset.name,
						schedule.depreciation_amount,
					)


def reschedule_depr_for_updated_asset(existing_asset, new_asset, fb_row, scaling_factor, is_new_asset):
	"""Reschedule depreciation for an asset after a split."""
	current_depr_schedule_doc = get_asset_depr_schedule_doc(
		existing_asset.name, "Active", fb_row.finance_book
	)
	if not current_depr_schedule_doc:
		return

	# Create a new depreciation schedule based on the current one
	new_depr_schedule_doc = create_new_depr_schedule(
		current_depr_schedule_doc, existing_asset, new_asset, is_new_asset, fb_row
	)

	if is_new_asset:
		accumulated_amounts = get_split_accumulated_amounts(
			new_depr_schedule_doc, existing_asset, new_asset, fb_row, scaling_factor
		)
	else:
		split_schedule_doc = get_asset_depr_schedule_doc(new_asset.name, "Active", fb_row.finance_book)
		accumulated_amounts = get_remaining_accumulated_amounts(new_depr_schedule_doc, split_schedule_doc)

	update_depreciation_terms(new_depr_schedule_doc, accumulated_amounts)
	add_depr_schedule_notes(new_depr_schedule_doc, existing_asset, new_asset, is_new_asset)
	new_depr_schedule_doc.flags.is_rescheduled = True

	if not is_new_asset:
		current_depr_schedule_doc.flags.should_not_cancel_depreciation_entries = True
		current_depr_schedule_doc.cancel()

	new_depr_schedule_doc.submit()


def create_new_depr_schedule(current_depr_schedule_doc, existing_asset, new_asset, is_new_asset, fb_row):
	"""Create a new depreciation schedule based on the current one."""
	new_depr_schedule_doc = frappe.copy_doc(current_depr_schedule_doc)
	new_depr_schedule_doc.asset_doc = new_asset if is_new_asset else existing_asset
	new_depr_schedule_doc.fb_row = fb_row
	new_depr_schedule_doc.fetch_asset_details()
	return new_depr_schedule_doc


def get_split_accumulated_amounts(depr_schedule_doc, existing_asset, new_asset, fb_row, scaling_factor):
	# scale accumulated amounts, not rows, so per-row rounding does not pile up
	terms = depr_schedule_doc.get("depreciation_schedule")
	accumulated_amounts = [term.accumulated_depreciation_amount * scaling_factor for term in terms]
	if not terms or terms[-1].journal_entry:
		return accumulated_amounts

	# the part's cost and salvage are rounded on their own, so its unbooked last row takes the difference
	existing_row = existing_asset.finance_books[fb_row.idx - 1]
	depreciable_value = get_depreciable_value(existing_asset, existing_row)
	split_depreciable_value = get_depreciable_value(new_asset, fb_row)
	accumulated_amounts[-1] += split_depreciable_value - depreciable_value * scaling_factor
	return accumulated_amounts


def get_depreciable_value(asset_doc, fb_row):
	return get_gross_asset_value(asset_doc, fb_row.finance_book) - flt(
		fb_row.expected_value_after_useful_life
	)


def get_remaining_accumulated_amounts(depr_schedule_doc, split_schedule_doc):
	# the remaining part keeps what the split part did not take, matching the split JEs
	return [
		term.accumulated_depreciation_amount - split_term.accumulated_depreciation_amount
		for term, split_term in zip(
			depr_schedule_doc.get("depreciation_schedule"),
			split_schedule_doc.get("depreciation_schedule"),
			strict=True,
		)
	]


def update_depreciation_terms(depr_schedule_doc, accumulated_amounts):
	previous_accumulated = flt(depr_schedule_doc.opening_accumulated_depreciation)
	for term, accumulated in zip(
		depr_schedule_doc.get("depreciation_schedule"), accumulated_amounts, strict=True
	):
		precision = term.precision("depreciation_amount")
		term.accumulated_depreciation_amount = flt(accumulated, precision)
		term.depreciation_amount = flt(term.accumulated_depreciation_amount - previous_accumulated, precision)
		previous_accumulated = term.accumulated_depreciation_amount


def add_depr_schedule_notes(new_depr_schedule_doc, existing_asset, new_asset, is_new_asset):
	notes = _("This schedule was created when Asset {0} was {1} into new Asset {2}.").format(
		get_link_to_form(existing_asset.doctype, existing_asset.name),
		"split" if is_new_asset else "updated after being split",
		get_link_to_form(new_asset.doctype, new_asset.name),
	)
	new_depr_schedule_doc.notes = notes


def add_reference_in_jv_on_split(entry_name, new_asset_name, old_asset_name, depreciation_amount):
	"""Add a reference to a new asset in a journal entry after a split."""
	journal_entry = frappe.get_doc("Journal Entry", entry_name)
	entries_to_add = []

	adjust_existing_accounts(journal_entry, old_asset_name, depreciation_amount, entries_to_add)
	add_new_entries(journal_entry, entries_to_add, new_asset_name, depreciation_amount)

	# Save and repost the journal entry
	journal_entry.flags.ignore_validate_update_after_submit = True
	journal_entry.save()

	journal_entry.docstatus = 2
	journal_entry.make_gl_entries(1)
	journal_entry.docstatus = 1
	journal_entry.make_gl_entries()


def adjust_existing_accounts(journal_entry, old_asset_name, depreciation_amount, entries_to_add):
	"""Adjust existing accounts and prepare new entries for the new asset."""
	for account in journal_entry.get("accounts"):
		if account.reference_name == old_asset_name:
			entries_to_add.append(frappe.copy_doc(account).as_dict())
			adjust_account_balance(account, depreciation_amount)


def adjust_account_balance(account, depreciation_amount):
	"""Adjust the balance of an account based on the depreciation amount."""
	if account.credit:
		account.credit -= depreciation_amount
		account.credit_in_account_currency -= account.exchange_rate * depreciation_amount
	elif account.debit:
		account.debit -= depreciation_amount
		account.debit_in_account_currency -= account.exchange_rate * depreciation_amount


def add_new_entries(journal_entry, entries_to_add, new_asset_name, depreciation_amount):
	"""Add new entries for the new asset to the journal entry."""
	idx = len(journal_entry.get("accounts")) + 1
	for entry in entries_to_add:
		entry.reference_name = new_asset_name
		if entry.credit:
			entry.credit = depreciation_amount
			entry.credit_in_account_currency = entry.exchange_rate * depreciation_amount
		elif entry.debit:
			entry.debit = depreciation_amount
			entry.debit_in_account_currency = entry.exchange_rate * depreciation_amount
		entry.idx = idx
		idx += 1
		journal_entry.append("accounts", entry)


def _has_changed(row, previous, fieldname):
	"""A new row counts as changed from zero."""
	return flt(previous.get(fieldname) if previous else 0) != flt(row.get(fieldname))
