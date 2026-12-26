# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import (
	cint,
	flt,
	get_first_day,
	get_link_to_form,
	getdate,
)

from erpnext.assets.doctype.asset_depreciation_schedule.deppreciation_schedule_controller import (
	DepreciationScheduleController,
	get_fiscal_year_dates,
	get_rows_booked_since,
)


class AssetDepreciationSchedule(DepreciationScheduleController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.assets.doctype.depreciation_schedule.depreciation_schedule import DepreciationSchedule

		amended_from: DF.Link | None
		asset: DF.Link
		company: DF.Link | None
		daily_prorata_based: DF.Check
		depreciation_method: DF.Literal[
			"", "Straight Line", "Double Declining Balance", "Written Down Value", "Manual"
		]
		depreciation_schedule: DF.Table[DepreciationSchedule]
		expected_value_after_useful_life: DF.Currency
		finance_book: DF.Link | None
		finance_book_id: DF.Int
		frequency_of_depreciation: DF.Int
		naming_series: DF.Literal["ACC-ADS-.YYYY.-"]
		net_purchase_amount: DF.Currency
		notes: DF.TextEditor | None
		opening_accumulated_depreciation: DF.Currency
		opening_number_of_booked_depreciations: DF.Int
		rate_of_depreciation: DF.Percent
		shift_based: DF.Check
		status: DF.Literal["Draft", "Active", "Cancelled"]
		total_number_of_depreciations: DF.Int
		value_after_depreciation: DF.Currency
	# end: auto-generated types

	def validate(self):
		self.validate_another_asset_depr_schedule_does_not_exist()
		if not self.finance_book_id:
			self.create_depreciation_schedule()
		self.update_shift_depr_schedule()
		self.validate_manual_schedule()

	def validate_another_asset_depr_schedule_does_not_exist(self):
		finance_book_filter = ["finance_book", "is", "not set"]
		if self.finance_book:
			finance_book_filter = ["finance_book", "=", self.finance_book]

		asset_depr_schedule = frappe.db.exists(
			"Asset Depreciation Schedule",
			[
				["asset", "=", self.asset],
				finance_book_filter,
				["docstatus", "<", 2],
			],
		)

		if asset_depr_schedule and asset_depr_schedule != self.name:
			if self.finance_book:
				frappe.throw(
					_(
						"Asset Depreciation Schedule {0} for Asset {1} and Finance Book {2} already exists."
					).format(asset_depr_schedule, self.asset, self.finance_book)
				)
			else:
				frappe.throw(
					_("Asset Depreciation Schedule {0} for Asset {1} already exists.").format(
						asset_depr_schedule, self.asset
					)
				)

	def validate_manual_schedule(self):
		if self.depreciation_method != "Manual" or self.flags.is_rescheduled:
			return

		available_for_use_date = frappe.db.get_value("Asset", self.asset, "available_for_use_date")
		for row in self.get("depreciation_schedule"):
			self.validate_manual_row(row, available_for_use_date)

		self.validate_manual_total()
		self.set_accumulated_depreciation()

	def validate_manual_row(self, row, available_for_use_date):
		if flt(row.depreciation_amount) <= 0:
			frappe.throw(_("Row #{0}: Depreciation Amount must be greater than zero").format(row.idx))

		if getdate(row.schedule_date) < getdate(available_for_use_date):
			frappe.throw(
				_("Row #{0}: Schedule Date cannot be before the Available-for-use Date {1}").format(
					row.idx, frappe.format(available_for_use_date, "Date")
				)
			)

	def validate_manual_total(self):
		precision = self.precision("value_after_depreciation")
		pending_amount = sum(
			flt(row.depreciation_amount) for row in self.depreciation_schedule if not row.journal_entry
		)
		depreciable_amount = flt(self.value_after_depreciation) - flt(self.expected_value_after_useful_life)

		if flt(pending_amount, precision) != flt(depreciable_amount, precision):
			frappe.throw(
				_("Total Depreciation Amount {0} must be equal to the depreciable value {1}").format(
					frappe.bold(frappe.format(pending_amount, "Currency")),
					frappe.bold(frappe.format(depreciable_amount, "Currency")),
				)
			)

	def on_submit(self):
		self.validate_asset()
		self.db_set("status", "Active")

	def validate_asset(self):
		asset = frappe.get_doc("Asset", self.asset)
		if not asset.calculate_depreciation:
			frappe.throw(
				_("Asset {0} is not set to calculate depreciation.").format(
					get_link_to_form("Asset", self.asset)
				)
			)
		if asset.docstatus != 1:
			frappe.throw(
				_("Asset {0} is not submitted. Please submit the asset before proceeding.").format(
					get_link_to_form("Asset", self.asset)
				)
			)

	def before_cancel(self):
		if self.flags.should_not_cancel_depreciation_entries:
			return

		if frappe.db.get_value("Asset", self.asset, "docstatus") == 1:
			frappe.throw(
				_(
					"Cannot cancel the depreciation schedule of submitted Asset {0}. Cancel the Asset instead."
				).format(get_link_to_form("Asset", self.asset))
			)

	def on_cancel(self):
		self.db_set("status", "Cancelled")
		if not self.flags.should_not_cancel_depreciation_entries:
			self.cancel_depreciation_entries()

	def cancel_depreciation_entries(self):
		for d in self.get("depreciation_schedule"):
			if d.journal_entry:
				je_status = frappe.db.get_value("Journal Entry", d.journal_entry, "docstatus")
				if je_status == 0:
					frappe.throw(
						_(
							"Cannot cancel Asset Depreciation Schedule {0} as it has a draft journal entry {1}."
						).format(self.name, d.journal_entry)
					)
				frappe.get_doc("Journal Entry", d.journal_entry).cancel()

	def update_shift_depr_schedule(self):
		if not self.shift_based or self.docstatus != 0 or self.get("__islocal"):
			return
		self.create_depreciation_schedule()

	def get_finance_book_row(self, fb_row=None):
		if fb_row:
			self.fb_row = fb_row
			return

		finance_book_filter = ["finance_book", "is", "not set"]
		if self.finance_book:
			finance_book_filter = ["finance_book", "=", self.finance_book]

		asset_finance_book_name = frappe.db.get_value(
			doctype="Asset Finance Book",
			filters=[["parent", "=", self.asset], finance_book_filter],
		)
		self.fb_row = frappe.get_doc("Asset Finance Book", asset_finance_book_name)

	def fetch_asset_details(self):
		self.asset = self.asset_doc.name
		self.finance_book = self.fb_row.get("finance_book")
		self.finance_book_id = self.fb_row.idx
		self.opening_accumulated_depreciation = self.asset_doc.opening_accumulated_depreciation or 0
		self.opening_number_of_booked_depreciations = (
			self.asset_doc.opening_number_of_booked_depreciations or 0
		)
		self.net_purchase_amount = self.asset_doc.net_purchase_amount
		self.depreciation_method = self.fb_row.depreciation_method
		self.total_number_of_depreciations = self.fb_row.total_number_of_depreciations
		self.frequency_of_depreciation = self.fb_row.frequency_of_depreciation
		self.rate_of_depreciation = self.fb_row.get("rate_of_depreciation")
		self.value_after_depreciation = self.fb_row.value_after_depreciation
		self.expected_value_after_useful_life = self.fb_row.get("expected_value_after_useful_life")
		self.daily_prorata_based = self.fb_row.get("daily_prorata_based")
		self.shift_based = self.fb_row.get("shift_based")
		self.status = "Draft"


def make_draft_asset_depr_schedule(asset_doc, row):
	asset_depr_schedule_doc = frappe.new_doc("Asset Depreciation Schedule")

	asset_depr_schedule_doc.create_depreciation_schedule(asset_doc, row)

	asset_depr_schedule_doc.insert()

	return asset_depr_schedule_doc.name


def convert_draft_asset_depr_schedules_into_active(asset_doc):
	for row in asset_doc.get("finance_books"):
		asset_depr_schedule_doc = get_asset_depr_schedule_doc(asset_doc.name, "Draft", row.finance_book)

		if not asset_depr_schedule_doc:
			continue

		asset_depr_schedule_doc.submit()


def cancel_asset_depr_schedules(asset_doc):
	for row in asset_doc.get("finance_books"):
		asset_depr_schedule_doc = get_asset_depr_schedule_doc(asset_doc.name, "Active", row.finance_book)

		if not asset_depr_schedule_doc:
			continue

		asset_depr_schedule_doc.cancel()


def reschedule_depreciation(asset_doc, notes, disposal_date=None, finance_book_rows=None):
	if finance_book_rows is None:
		finance_book_rows = asset_doc.get("finance_books")

	for row in finance_book_rows:
		current_schedule = get_asset_depr_schedule_doc(asset_doc.name, None, row.finance_book)

		if disposal_date and flt(row.value_after_depreciation) <= flt(row.expected_value_after_useful_life):
			continue

		if current_schedule:
			if current_schedule.docstatus == 1:
				new_schedule = frappe.copy_doc(current_schedule)
			elif current_schedule.docstatus == 0:
				new_schedule = current_schedule
		else:
			new_schedule = frappe.new_doc("Asset Depreciation Schedule")
			new_schedule.asset = asset_doc.name

		set_modified_depreciation_rate(asset_doc, row, new_schedule)

		new_schedule.create_depreciation_schedule(row, disposal_date)
		new_schedule.notes = notes
		new_schedule.flags.is_rescheduled = True

		if current_schedule and current_schedule.docstatus == 1:
			current_schedule.flags.should_not_cancel_depreciation_entries = True
			current_schedule.flags.ignore_permissions = True
			current_schedule.cancel()

		new_schedule.flags.ignore_permissions = True
		new_schedule.submit()


def set_modified_depreciation_rate(asset_doc, row, new_schedule):
	if row.depreciation_method in (
		"Written Down Value",
		"Double Declining Balance",
	) and not is_depreciation_rate_entered(asset_doc, row):
		new_rate_of_depreciation = flt(
			asset_doc.get_depreciation_rate(get_fiscal_year_opening_rate_args(asset_doc, row, new_schedule)),
			row.precision("rate_of_depreciation"),
		)

		row.db_set("rate_of_depreciation", new_rate_of_depreciation)
		new_schedule.rate_of_depreciation = new_rate_of_depreciation


def get_fiscal_year_opening_rate_args(asset_doc, row, schedule) -> dict:
	# the schedule applies the rate to the fiscal year opening value, so derive the rate from it too
	args = row.as_dict()
	rows = schedule.get("depreciation_schedule")
	pending_row = next((d for d in rows if not d.journal_entry), None)
	if not pending_row:
		return args

	fy_start_date = get_fiscal_year_dates(pending_row.schedule_date, asset_doc.company)[0]
	booked_rows = get_rows_booked_since(rows, fy_start_date)
	args.value_after_depreciation = flt(row.value_after_depreciation) + sum(
		flt(d.depreciation_amount) for d in booked_rows
	)
	args.total_number_of_booked_depreciations = cint(row.total_number_of_booked_depreciations) - len(
		booked_rows
	)
	return args


def is_depreciation_rate_entered(asset_doc, row) -> bool:
	"""Finance books saved before the flag existed are judged by their first schedule."""
	if row.is_rate_of_depreciation_entered:
		return True

	first_schedule = get_first_depreciation_schedule(asset_doc.name, row.finance_book)
	return bool(first_schedule) and asset_doc.is_entered_depreciation_rate(first_schedule)


def get_first_depreciation_schedule(asset: str, finance_book: str | None) -> dict | None:
	schedules = frappe.get_all(
		"Asset Depreciation Schedule",
		filters={"asset": asset, "finance_book": finance_book or ["is", "not set"]},
		fields=[
			"depreciation_method",
			"rate_of_depreciation",
			"expected_value_after_useful_life",
			"total_number_of_depreciations",
			"frequency_of_depreciation",
		],
		order_by="creation asc",
		limit=1,
	)
	return schedules[0] if schedules else None


def get_temp_depr_schedule_doc(asset_doc, fb_row, disposal_date=None, updated_depr_schedule=None):
	current_schedule = get_current_asset_depr(asset_doc, fb_row)
	temp_schedule_doc = frappe.copy_doc(current_schedule)

	if updated_depr_schedule:
		modify_depreciation_dchedule(temp_schedule_doc, updated_depr_schedule)

	temp_schedule_doc.create_depreciation_schedule(fb_row, disposal_date)
	return temp_schedule_doc


def get_current_asset_depr(asset_doc, row):
	current_schedule = get_asset_depr_schedule_doc(asset_doc.name, "Active", row.finance_book)
	if not current_schedule:
		frappe.throw(
			_("Asset Depreciation Schedule not found for Asset {0} and Finance Book {1}").format(
				get_link_to_form("Asset", asset_doc.name), row.finance_book
			)
		)
	return current_schedule


def modify_depreciation_dchedule(temp_schedule_doc, updated_depr_schedule):
	temp_schedule_doc.depreciation_schedule = []

	for schedule in updated_depr_schedule:
		temp_schedule_doc.append(
			"depreciation_schedule",
			{
				"schedule_date": schedule.schedule_date,
				"depreciation_amount": schedule.depreciation_amount,
				"accumulated_depreciation_amount": schedule.accumulated_depreciation_amount,
				"journal_entry": schedule.journal_entry,
				"shift": schedule.shift,
			},
		)


def get_asset_shift_factors_map():
	return dict(frappe.db.get_all("Asset Shift Factor", ["shift_name", "shift_factor"], as_list=True))


@frappe.whitelist()
def get_asset_depreciation_schedule(
	asset_name: str, status: str | None = None, finance_book: str | None = None
):
	frappe.has_permission("Asset", "read", asset_name, throw=True)
	return get_asset_depr_schedule_doc(asset_name, status, finance_book)


def get_depr_schedule(asset_name: str, status: str, finance_book: str | None = None):
	asset_depr_schedule_doc = get_asset_depr_schedule_doc(asset_name, status, finance_book)

	if not asset_depr_schedule_doc:
		return

	return asset_depr_schedule_doc.get("depreciation_schedule")


def get_asset_depr_schedule_doc(asset_name: str, status: str | None = None, finance_book: str | None = None):
	asset_depr_schedule = get_asset_depr_schedule_name(asset_name, status, finance_book)

	if not asset_depr_schedule:
		return

	asset_depr_schedule_doc = frappe.get_doc("Asset Depreciation Schedule", asset_depr_schedule)

	return asset_depr_schedule_doc


def get_asset_depr_schedule_name(asset_name, status=None, finance_book=None):
	filters = [
		["asset", "=", asset_name],
		["docstatus", "<", 2],
	]

	if status:
		status_list = [status] if isinstance(status, str) else status
		filters.append(["status", "in", status_list])

	finance_book_filter = (
		["finance_book", "=", finance_book] if finance_book else ["finance_book", "is", "not set"]
	)
	filters.append(finance_book_filter)

	depreciation_schedules = frappe.get_all(
		doctype="Asset Depreciation Schedule",
		filters=filters,
		fields=["name"],
		limit=1,
	)

	return depreciation_schedules[0].name if depreciation_schedules else None


def is_first_day_of_the_month(date):
	first_day_of_the_month = get_first_day(date)

	return getdate(first_day_of_the_month) == getdate(date)
