# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import (
	add_days,
	add_months,
	add_years,
	cint,
	date_diff,
	flt,
	get_first_day,
	get_last_day,
	get_link_to_form,
	getdate,
	is_last_day_of_the_month,
	month_diff,
)

import erpnext
from erpnext.accounts.utils import get_fiscal_year


class AssetDepreciationSchedule(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.assets.doctype.depreciation_schedule.depreciation_schedule import (
			DepreciationSchedule,
		)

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
		gross_purchase_amount: DF.Currency
		naming_series: DF.Literal["ACC-ADS-.YYYY.-"]
		notes: DF.SmallText | None
		opening_number_of_booked_depreciations: DF.Int
		opening_accumulated_depreciation: DF.Currency
		rate_of_depreciation: DF.Percent
		shift_based: DF.Check
		status: DF.Literal["Draft", "Active", "Cancelled"]
		total_number_of_depreciations: DF.Int
	# end: auto-generated types

	def before_save(self):
		if not self.finance_book_id:
			self.prepare_draft_asset_depr_schedule_data_from_asset_name_and_fb_name(
				self.asset, self.finance_book
			)
		self.update_shift_depr_schedule()

	def validate(self):
		self.validate_another_asset_depr_schedule_does_not_exist()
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
		# rows of a schedule built from the asset are checked; rescheduled rows are system computed
		if self.depreciation_method != "Manual" or not self.finance_book_id or self.flags.is_rescheduled:
			return

		available_for_use_date = frappe.db.get_value("Asset", self.asset, "available_for_use_date")
		for row in self.get("depreciation_schedule"):
			self.validate_manual_row(row, available_for_use_date)

		self.validate_manual_total()
		self.set_manual_accumulated_depreciation()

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
		precision = self.precision("gross_purchase_amount")
		pending_amount = sum(
			flt(row.depreciation_amount) for row in self.depreciation_schedule if not row.journal_entry
		)
		booked_amount = sum(
			flt(row.depreciation_amount) for row in self.depreciation_schedule if row.journal_entry
		)
		depreciable_amount = (
			flt(self.gross_purchase_amount)
			- flt(self.opening_accumulated_depreciation)
			- booked_amount
			- flt(self.expected_value_after_useful_life)
		)

		if flt(pending_amount, precision) != flt(depreciable_amount, precision):
			frappe.throw(
				_("Total Depreciation Amount {0} must be equal to the depreciable value {1}").format(
					frappe.bold(frappe.format(pending_amount, "Currency")),
					frappe.bold(frappe.format(depreciable_amount, "Currency")),
				)
			)

	def set_manual_accumulated_depreciation(self):
		accumulated_depreciation = flt(self.opening_accumulated_depreciation)
		for row in self.get("depreciation_schedule"):
			accumulated_depreciation += flt(row.depreciation_amount)
			row.accumulated_depreciation_amount = flt(
				accumulated_depreciation, row.precision("accumulated_depreciation_amount")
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
		if not self.shift_based or self.docstatus != 0:
			return

		asset_doc = frappe.get_doc("Asset", self.asset)
		fb_row = asset_doc.finance_books[self.finance_book_id - 1]

		self.make_depr_schedule(asset_doc, fb_row)
		self.set_accumulated_depreciation(asset_doc, fb_row)

	def prepare_draft_asset_depr_schedule_data_from_asset_name_and_fb_name(self, asset_name, fb_name):
		asset_doc = frappe.get_doc("Asset", asset_name)

		finance_book_filter = ["finance_book", "is", "not set"]
		if fb_name:
			finance_book_filter = ["finance_book", "=", fb_name]

		asset_finance_book_name = frappe.db.get_value(
			doctype="Asset Finance Book",
			filters=[["parent", "=", asset_name], finance_book_filter],
		)
		asset_finance_book_doc = frappe.get_doc("Asset Finance Book", asset_finance_book_name)

		self.prepare_draft_asset_depr_schedule_data(asset_doc, asset_finance_book_doc)

	def prepare_draft_asset_depr_schedule_data(
		self,
		asset_doc,
		row,
		date_of_disposal=None,
		date_of_return=None,
		update_asset_finance_book_row=True,
	):
		have_asset_details_been_modified = self.have_asset_details_been_modified(asset_doc)
		not_manual_depr_or_have_manual_depr_details_been_modified = (
			self.not_manual_depr_or_have_manual_depr_details_been_modified(row)
		)

		self.set_draft_asset_depr_schedule_details(asset_doc, row)

		# schedule must always be truncated at the disposal date, even for unchanged manual schedules
		if date_of_disposal or self.should_prepare_depreciation_schedule(
			have_asset_details_been_modified, not_manual_depr_or_have_manual_depr_details_been_modified
		):
			self.make_depr_schedule(asset_doc, row, date_of_disposal, update_asset_finance_book_row)
			self.set_accumulated_depreciation(asset_doc, row, date_of_disposal, date_of_return)

	def have_asset_details_been_modified(self, asset_doc):
		return (
			asset_doc.gross_purchase_amount != self.gross_purchase_amount
			or asset_doc.opening_accumulated_depreciation != self.opening_accumulated_depreciation
			or asset_doc.opening_number_of_booked_depreciations != self.opening_number_of_booked_depreciations
		)

	def not_manual_depr_or_have_manual_depr_details_been_modified(self, row):
		return (
			self.depreciation_method != "Manual"
			or row.total_number_of_depreciations != self.total_number_of_depreciations
			or row.frequency_of_depreciation != self.frequency_of_depreciation
			or getdate(row.depreciation_start_date) != self.get("depreciation_schedule")[0].schedule_date
			or row.expected_value_after_useful_life != self.expected_value_after_useful_life
		)

	def should_prepare_depreciation_schedule(
		self, have_asset_details_been_modified, not_manual_depr_or_have_manual_depr_details_been_modified
	):
		if not self.get("depreciation_schedule"):
			return True

		old_asset_depr_schedule_doc = self.get_doc_before_save()

		if self.docstatus != 0 and not old_asset_depr_schedule_doc:
			return True

		if have_asset_details_been_modified or not_manual_depr_or_have_manual_depr_details_been_modified:
			return True

		return False

	def set_draft_asset_depr_schedule_details(self, asset_doc, row):
		self.asset = asset_doc.name
		self.finance_book = row.finance_book
		self.finance_book_id = row.idx
		self.opening_accumulated_depreciation = asset_doc.opening_accumulated_depreciation or 0
		self.opening_number_of_booked_depreciations = asset_doc.opening_number_of_booked_depreciations or 0
		self.gross_purchase_amount = asset_doc.gross_purchase_amount
		self.depreciation_method = row.depreciation_method
		self.total_number_of_depreciations = row.total_number_of_depreciations
		self.frequency_of_depreciation = row.frequency_of_depreciation
		self.rate_of_depreciation = row.rate_of_depreciation
		self.expected_value_after_useful_life = row.expected_value_after_useful_life
		self.daily_prorata_based = row.daily_prorata_based
		self.shift_based = row.shift_based
		self.status = "Draft"

	def make_depr_schedule(
		self,
		asset_doc,
		row,
		date_of_disposal=None,
		update_asset_finance_book_row=True,
		value_after_depreciation=None,
	):
		if not self.get("depreciation_schedule"):
			self.depreciation_schedule = []

		if not asset_doc.available_for_use_date:
			return

		start = self.clear_depr_schedule()

		if date_of_disposal and row.depreciation_method == "Manual":
			self.truncate_manual_depr_schedule(asset_doc, row, date_of_disposal)
			self.add_remaining_booked_rows()
			return

		self._make_depr_schedule(
			asset_doc, row, start, date_of_disposal, update_asset_finance_book_row, value_after_depreciation
		)
		self.add_remaining_booked_rows()

	def truncate_manual_depr_schedule(self, asset_doc, row, date_of_disposal):
		start = len(self.depreciation_schedule)
		for idx, schedule in enumerate(self.schedules_before_clearing[start:], start):
			if schedule.journal_entry:
				self.booked_rows_after_gap.remove(schedule)
				self.append("depreciation_schedule", schedule)
				continue

			if getdate(schedule.schedule_date) < getdate(date_of_disposal):
				self.add_depr_schedule_row(schedule.schedule_date, schedule.depreciation_amount, idx)
				continue

			from_date = self.get_disposal_period_start_date(asset_doc, row)
			depreciation_amount = flt(
				schedule.depreciation_amount
				* (date_diff(date_of_disposal, from_date) + 1)
				/ (date_diff(schedule.schedule_date, from_date) + 1),
				asset_doc.precision("gross_purchase_amount"),
			)

			if depreciation_amount > 0:
				self.add_depr_schedule_row(date_of_disposal, depreciation_amount, idx)

			break

	def get_disposal_period_start_date(self, asset_doc, row):
		if self.depreciation_schedule:
			return add_days(self.depreciation_schedule[-1].schedule_date, 1)

		if asset_doc.opening_number_of_booked_depreciations:
			# day after the period of the last opening depreciation, which ends one
			# frequency before depreciation_start_date (not on the purchase anniversary)
			prev_schedule_date = add_months(
				row.depreciation_start_date, -1 * cint(row.frequency_of_depreciation)
			)
			if is_last_day_of_the_month(row.depreciation_start_date):
				prev_schedule_date = get_last_day(prev_schedule_date)
			return add_days(prev_schedule_date, 1)

		return getdate(asset_doc.available_for_use_date)

	def clear_depr_schedule(self):
		"""Keep the booked rows; rows booked after an unbooked one are put back in place later."""
		rows = self.get("depreciation_schedule")
		self.schedules_before_clearing = rows
		gap_idx = next((idx for idx, row in enumerate(rows) if not row.journal_entry), None)

		self.depreciation_schedule = list(rows) if gap_idx is None else rows[:gap_idx]
		self.booked_rows_after_gap = (
			[] if gap_idx is None else [row for row in rows[gap_idx:] if row.journal_entry]
		)

		return len(rows) if gap_idx is None else gap_idx

	def add_booked_row(self, schedule_date, schedule_idx: int) -> bool:
		"""Keep a row booked after an unbooked one in place of regenerating it.

		The row is matched by its date, or by its position for a shortened (pro rata) row."""
		booked_rows = self.get("booked_rows_after_gap") or []
		booked_row = next(
			(row for row in booked_rows if getdate(row.schedule_date) == getdate(schedule_date)),
			None,
		)
		if not booked_row and len(self.schedules_before_clearing) > schedule_idx:
			row_at_idx = self.schedules_before_clearing[schedule_idx]
			booked_row = row_at_idx if row_at_idx in booked_rows else None
		if not booked_row:
			return False

		self.booked_rows_after_gap.remove(booked_row)
		self.append("depreciation_schedule", booked_row)
		return True

	def add_remaining_booked_rows(self):
		rows = self.depreciation_schedule + (self.get("booked_rows_after_gap") or [])
		self.booked_rows_after_gap = []
		self.depreciation_schedule = []
		for idx, row in enumerate(sorted(rows, key=lambda row: getdate(row.schedule_date)), 1):
			row.idx = idx
			self.append("depreciation_schedule", row)

	def _make_depr_schedule(
		self,
		asset_doc,
		row,
		start,
		date_of_disposal,
		update_asset_finance_book_row,
		value_after_depreciation,
	):
		asset_doc.validate_asset_finance_books(row)
		if (
			not value_after_depreciation
			and not asset_doc.flags.decrease_in_asset_value_due_to_value_adjustment
		):
			value_after_depreciation = _get_value_after_depreciation_for_making_schedule(asset_doc, row)
		row.value_after_depreciation = value_after_depreciation

		if update_asset_finance_book_row:
			row.db_update()

		final_number_of_depreciations = cint(row.total_number_of_depreciations) - cint(
			self.opening_number_of_booked_depreciations
		)

		has_pro_rata = _check_is_pro_rata(asset_doc, row)
		if has_pro_rata:
			final_number_of_depreciations += 1

		has_wdv_or_dd_non_yearly_pro_rata = False
		if (
			row.depreciation_method in ("Written Down Value", "Double Declining Balance")
			and cint(row.frequency_of_depreciation) != 12
		):
			has_wdv_or_dd_non_yearly_pro_rata = _check_is_pro_rata(asset_doc, row, wdv_or_dd_non_yearly=True)

		skip_row = False
		should_get_last_day = is_last_day_of_the_month(row.depreciation_start_date)

		depreciation_amount = 0

		number_of_pending_depreciations = (
			final_number_of_depreciations - start - len(self.get("booked_rows_after_gap") or [])
		)
		yearly_opening_wdv = value_after_depreciation
		current_fiscal_year_end_date = None
		prev_per_day_depr = True
		for n in range(start, final_number_of_depreciations):
			# If depreciation is already completed (for double declining balance)
			if skip_row:
				continue

			schedule_date = get_last_day(
				add_months(row.depreciation_start_date, n * cint(row.frequency_of_depreciation))
			)
			if not current_fiscal_year_end_date:
				current_fiscal_year_end_date = get_fiscal_year(
					row.depreciation_start_date, company=asset_doc.company
				)[2]
			elif getdate(schedule_date) > getdate(current_fiscal_year_end_date):
				current_fiscal_year_end_date = add_years(current_fiscal_year_end_date, 1)
				yearly_opening_wdv = value_after_depreciation

			if n > 0 and len(self.get("depreciation_schedule")) > n - 1:
				prev_depreciation_amount = self.get("depreciation_schedule")[n - 1].depreciation_amount
			else:
				prev_depreciation_amount = 0

			booked_row_date = add_months(row.depreciation_start_date, n * cint(row.frequency_of_depreciation))
			if should_get_last_day:
				booked_row_date = get_last_day(booked_row_date)
			if self.add_booked_row(booked_row_date, n):
				continue

			depreciation_amount, prev_per_day_depr = get_depreciation_amount(
				self,
				asset_doc,
				value_after_depreciation,
				yearly_opening_wdv,
				row,
				n,
				prev_depreciation_amount,
				has_wdv_or_dd_non_yearly_pro_rata,
				number_of_pending_depreciations,
				prev_per_day_depr,
			)
			if not has_pro_rata or (
				n < (cint(final_number_of_depreciations) - 1) or final_number_of_depreciations == 2
			):
				schedule_date = add_months(
					row.depreciation_start_date, n * cint(row.frequency_of_depreciation)
				)

				if should_get_last_day:
					schedule_date = get_last_day(schedule_date)

			# if asset is being sold or scrapped
			if date_of_disposal and getdate(schedule_date) >= getdate(date_of_disposal):
				from_date = self.get_disposal_period_start_date(asset_doc, row)

				depreciation_amount, days, months = _get_pro_rata_amt(
					row,
					depreciation_amount,
					from_date,
					date_of_disposal,
					original_schedule_date=schedule_date,
				)
				depreciation_amount = flt(depreciation_amount, asset_doc.precision("gross_purchase_amount"))

				if depreciation_amount > row.value_after_depreciation - row.expected_value_after_useful_life:
					depreciation_amount = row.value_after_depreciation - row.expected_value_after_useful_life

				if depreciation_amount > 0:
					self.add_depr_schedule_row(date_of_disposal, depreciation_amount, n)

				break

			# For first row
			if (
				n == 0
				and (has_pro_rata or has_wdv_or_dd_non_yearly_pro_rata)
				and not self.opening_accumulated_depreciation
				and not self.flags.wdv_it_act_applied
			):
				from_date = asset_doc.available_for_use_date
				# needed to calc depr amount for available_for_use_date too
				depreciation_amount, days, months = _get_pro_rata_amt(
					row,
					depreciation_amount,
					from_date,
					row.depreciation_start_date,
					has_wdv_or_dd_non_yearly_pro_rata,
				)
				if flt(depreciation_amount, asset_doc.precision("gross_purchase_amount")) <= 0:
					frappe.throw(
						_(
							"Gross Purchase Amount Too Low: {0} cannot be depreciated over {1} cycles with a frequency of {2} depreciations."
						).format(
							frappe.bold(asset_doc.gross_purchase_amount),
							frappe.bold(row.total_number_of_depreciations),
							frappe.bold(row.frequency_of_depreciation),
						)
					)
			elif n == 0 and has_wdv_or_dd_non_yearly_pro_rata and self.opening_accumulated_depreciation:
				if not is_first_day_of_the_month(getdate(asset_doc.available_for_use_date)):
					from_date = get_last_day(
						add_months(
							getdate(asset_doc.available_for_use_date),
							(
								(self.opening_number_of_booked_depreciations - 1)
								* row.frequency_of_depreciation
							),
						)
					)
				else:
					from_date = add_months(
						getdate(add_days(asset_doc.available_for_use_date, -1)),
						(self.opening_number_of_booked_depreciations * row.frequency_of_depreciation),
					)
				depreciation_amount, days, months = _get_pro_rata_amt(
					row,
					depreciation_amount,
					from_date,
					row.depreciation_start_date,
					has_wdv_or_dd_non_yearly_pro_rata,
				)

			# For last row
			elif has_pro_rata and n == cint(final_number_of_depreciations) - 1:
				if not asset_doc.flags.increase_in_asset_life:
					# In case of increase_in_asset_life, the asset.to_date is already set on asset_repair submission
					asset_doc.to_date = add_months(
						asset_doc.available_for_use_date,
						(n + self.opening_number_of_booked_depreciations)
						* cint(row.frequency_of_depreciation),
					)
					if is_last_day_of_the_month(getdate(asset_doc.available_for_use_date)):
						asset_doc.to_date = get_last_day(asset_doc.to_date)

				depreciation_amount_without_pro_rata = depreciation_amount

				depreciation_amount, days, months = _get_pro_rata_amt(
					row,
					depreciation_amount,
					schedule_date,
					asset_doc.to_date,
					has_wdv_or_dd_non_yearly_pro_rata,
				)

				depreciation_amount = self.get_adjusted_depreciation_amount(
					depreciation_amount_without_pro_rata, depreciation_amount
				)

				schedule_date = add_days(schedule_date, days - 1)

			if not depreciation_amount:
				continue
			depreciation_amount = flt(depreciation_amount, asset_doc.precision("gross_purchase_amount"))
			value_after_depreciation = flt(
				flt(value_after_depreciation) - flt(depreciation_amount),
				asset_doc.precision("gross_purchase_amount"),
			)

			# Adjust depreciation amount in the last period based on the expected value after useful life
			if (
				n == cint(final_number_of_depreciations) - 1
				and flt(value_after_depreciation) != flt(row.expected_value_after_useful_life)
			) or flt(value_after_depreciation) < flt(row.expected_value_after_useful_life):
				depreciation_amount += flt(value_after_depreciation) - flt(
					row.expected_value_after_useful_life
				)
				depreciation_amount = flt(depreciation_amount, asset_doc.precision("gross_purchase_amount"))
				skip_row = True

			if flt(depreciation_amount, asset_doc.precision("gross_purchase_amount")) > 0:
				self.add_depr_schedule_row(schedule_date, depreciation_amount, n)

	# to ensure that final accumulated depreciation amount is accurate
	def get_adjusted_depreciation_amount(
		self, depreciation_amount_without_pro_rata, depreciation_amount_for_last_row
	):
		if not self.opening_accumulated_depreciation:
			depreciation_amount_for_first_row = self.get_depreciation_amount_for_first_row()

			if (
				depreciation_amount_for_first_row + depreciation_amount_for_last_row
				!= depreciation_amount_without_pro_rata
			):
				depreciation_amount_for_last_row = (
					depreciation_amount_without_pro_rata - depreciation_amount_for_first_row
				)

		return depreciation_amount_for_last_row

	def get_depreciation_amount_for_first_row(self):
		return self.get("depreciation_schedule")[0].depreciation_amount

	def add_depr_schedule_row(self, schedule_date, depreciation_amount, schedule_idx):
		if self.shift_based:
			shift = (
				self.schedules_before_clearing[schedule_idx].shift
				if self.schedules_before_clearing and len(self.schedules_before_clearing) > schedule_idx
				else None
			) or get_default_shift_name()
		else:
			shift = None

		self.append(
			"depreciation_schedule",
			{
				"schedule_date": schedule_date,
				"depreciation_amount": depreciation_amount,
				"shift": shift,
			},
		)

	def set_accumulated_depreciation(
		self,
		asset_doc,
		row,
		date_of_disposal=None,
		date_of_return=None,
		ignore_booked_entry=False,
	):
		straight_line_idx = [
			d.idx
			for d in self.get("depreciation_schedule")
			if self.depreciation_method == "Straight Line" or self.depreciation_method == "Manual"
		]

		accumulated_depreciation = None
		value_after_depreciation = flt(row.value_after_depreciation)

		for i, d in enumerate(self.get("depreciation_schedule")):
			if ignore_booked_entry and d.journal_entry:
				# a row booked after an unbooked one still adds to the running total
				if accumulated_depreciation is not None:
					accumulated_depreciation += d.depreciation_amount
					d.accumulated_depreciation_amount = flt(
						accumulated_depreciation, d.precision("accumulated_depreciation_amount")
					)
				continue

			if not accumulated_depreciation:
				if i > 0 and (
					asset_doc.flags.decrease_in_asset_value_due_to_value_adjustment
					or asset_doc.flags.increase_in_asset_value_due_to_repair
				):
					accumulated_depreciation = self.get("depreciation_schedule")[
						i - 1
					].accumulated_depreciation_amount
				else:
					accumulated_depreciation = flt(
						self.opening_accumulated_depreciation,
						asset_doc.precision("opening_accumulated_depreciation"),
					)

			value_after_depreciation -= flt(d.depreciation_amount)
			value_after_depreciation = flt(value_after_depreciation, d.precision("depreciation_amount"))

			# for the last row, if depreciation method = Straight Line
			if (
				straight_line_idx
				and i == max(straight_line_idx) - 1
				and not date_of_disposal
				and not date_of_return
				and not row.shift_based
				and not d.journal_entry
			):
				d.depreciation_amount += flt(
					value_after_depreciation - flt(row.expected_value_after_useful_life),
					d.precision("depreciation_amount"),
				)

			accumulated_depreciation += d.depreciation_amount
			d.accumulated_depreciation_amount = flt(
				accumulated_depreciation, d.precision("accumulated_depreciation_amount")
			)


def _get_value_after_depreciation_for_making_schedule(asset_doc, fb_row):
	# a value of 0 is real once depreciation is booked: the book is fully depreciated
	if asset_doc.docstatus == 1 and (
		fb_row.value_after_depreciation or cint(fb_row.total_number_of_booked_depreciations)
	):
		value_after_depreciation = flt(fb_row.value_after_depreciation)
	else:
		value_after_depreciation = flt(asset_doc.gross_purchase_amount) - flt(
			asset_doc.opening_accumulated_depreciation
		)

	return value_after_depreciation


# if it returns True, depreciation_amount will not be equal for the first and last rows
def _check_is_pro_rata(asset_doc, row, wdv_or_dd_non_yearly=False):
	has_pro_rata = False
	days, total_days = _get_first_period_days(asset_doc, row)
	if days <= 0:
		frappe.throw(
			_(
				"""Error: This asset already has {0} depreciation periods booked.
				The `depreciation start` date must be at least {1} periods after the `available for use` date.
				Please correct the dates accordingly."""
			).format(
				asset_doc.opening_number_of_booked_depreciations,
				asset_doc.opening_number_of_booked_depreciations,
			)
		)
	if days < total_days:
		has_pro_rata = True
	return has_pro_rata


def _get_first_period_days(asset_doc, row):
	# if not existing asset, from_date = available_for_use_date
	# otherwise, if opening_number_of_booked_depreciations = 2, available_for_use_date = 01/01/2020 and frequency_of_depreciation = 12
	# from_date = 01/01/2022
	if row.depreciation_method in ("Straight Line", "Manual"):
		prev_depreciation_start_date = add_months(
			row.depreciation_start_date,
			(row.frequency_of_depreciation * -1) * asset_doc.opening_number_of_booked_depreciations,
		)
		# booked periods are counted as months of use, so keep the month end for existing assets
		if asset_doc.opening_number_of_booked_depreciations:
			prev_depreciation_start_date = get_last_day(prev_depreciation_start_date)
		from_date = asset_doc.available_for_use_date
		days = date_diff(prev_depreciation_start_date, from_date) + 1
		total_days = get_total_days(prev_depreciation_start_date, row.frequency_of_depreciation)
	else:
		from_date = _get_modified_available_for_use_date(asset_doc, row, wdv_or_dd_non_yearly=False)
		days = date_diff(row.depreciation_start_date, from_date) + 1
		total_days = get_total_days(row.depreciation_start_date, row.frequency_of_depreciation)
	return days, total_days


def _get_modified_available_for_use_date(asset_doc, row, wdv_or_dd_non_yearly=False):
	"""
	if Asset has opening booked depreciations = 9,
	available for use date = 17-07-2023,
	depreciation start date = 30-04-2024
	then from date should be 01-04-2024
	"""
	if asset_doc.opening_number_of_booked_depreciations > 0:
		from_date = add_months(
			asset_doc.available_for_use_date,
			(asset_doc.opening_number_of_booked_depreciations * row.frequency_of_depreciation) - 1,
		)
		if is_last_day_of_the_month(row.depreciation_start_date):
			return add_days(get_last_day(from_date), 1)

		# get from date when depreciation start date is not last day of the month
		months_difference = month_diff(row.depreciation_start_date, from_date) - 1
		return add_days(add_months(row.depreciation_start_date, -1 * months_difference), 1)
	else:
		return asset_doc.available_for_use_date


def _get_pro_rata_amt(
	row,
	depreciation_amount,
	from_date,
	to_date,
	has_wdv_or_dd_non_yearly_pro_rata=False,
	original_schedule_date=None,
):
	days = date_diff(to_date, from_date) + 1
	months = month_diff(to_date, from_date)
	if has_wdv_or_dd_non_yearly_pro_rata:
		total_days = get_total_days(original_schedule_date or to_date, 12)
	else:
		total_days = get_total_days(original_schedule_date or to_date, row.frequency_of_depreciation)

	return (depreciation_amount * flt(days)) / flt(total_days), days, months


def get_total_days(date, frequency):
	period_start_date = add_months(date, cint(frequency) * -1)
	if is_last_day_of_the_month(date):
		period_start_date = get_last_day(period_start_date)
	return date_diff(date, period_start_date)


def get_depreciation_amount(
	asset_depr_schedule,
	asset,
	depreciable_value,
	yearly_opening_wdv,
	fb_row,
	schedule_idx=0,
	prev_depreciation_amount=0,
	has_wdv_or_dd_non_yearly_pro_rata=False,
	number_of_pending_depreciations=0,
	prev_per_day_depr=0,
):
	if fb_row.depreciation_method in ("Straight Line", "Manual"):
		return get_straight_line_or_manual_depr_amount(
			asset_depr_schedule, asset, fb_row, schedule_idx, number_of_pending_depreciations
		), None
	else:
		return get_wdv_or_dd_depr_amount(
			asset,
			fb_row,
			depreciable_value,
			yearly_opening_wdv,
			schedule_idx,
			prev_depreciation_amount,
			has_wdv_or_dd_non_yearly_pro_rata,
			asset_depr_schedule,
			prev_per_day_depr,
		)


def get_straight_line_or_manual_depr_amount(
	asset_depr_schedule, asset, row, schedule_idx, number_of_pending_depreciations
):
	if row.shift_based:
		return get_shift_depr_amount(asset_depr_schedule, asset, row, schedule_idx)

	# if the Depreciation Schedule is being modified after Asset Repair due to increase in asset life and value
	if asset.flags.increase_in_asset_life:
		return (flt(row.value_after_depreciation) - flt(row.expected_value_after_useful_life)) / (
			date_diff(asset.to_date, asset.available_for_use_date) / 365
		)
	# if the Depreciation Schedule is being modified after Asset Repair due to increase in asset value
	elif asset.flags.increase_in_asset_value_due_to_repair:
		return (flt(row.value_after_depreciation) - flt(row.expected_value_after_useful_life)) / flt(
			number_of_pending_depreciations
		)
	# if the Depreciation Schedule is being modified after Asset Value Adjustment due to decrease in asset value
	elif asset.flags.decrease_in_asset_value_due_to_value_adjustment:
		if row.daily_prorata_based:
			amount = flt(row.value_after_depreciation) - flt(row.expected_value_after_useful_life)

			return get_daily_prorata_based_straight_line_depr(
				asset,
				row,
				schedule_idx,
				number_of_pending_depreciations,
				amount,
			)
		else:
			return (
				flt(row.value_after_depreciation) - flt(row.expected_value_after_useful_life)
			) / number_of_pending_depreciations
	# if the Depreciation Schedule is being prepared for the first time
	else:
		if row.daily_prorata_based:
			amount = flt(asset.gross_purchase_amount) - flt(row.expected_value_after_useful_life)
			return get_daily_prorata_based_straight_line_depr(
				asset, row, schedule_idx, number_of_pending_depreciations, amount
			)
		else:
			depreciation_amount = (
				flt(asset.gross_purchase_amount) - flt(row.expected_value_after_useful_life)
			) / flt(row.total_number_of_depreciations)
			return depreciation_amount


def get_daily_prorata_based_straight_line_depr(
	asset, row, schedule_idx, number_of_pending_depreciations, amount
):
	daily_depr_amount = get_daily_depr_amount(asset, row, schedule_idx, amount)

	from_date, total_depreciable_days = _get_total_days(
		row.depreciation_start_date, schedule_idx, row.frequency_of_depreciation
	)
	return daily_depr_amount * total_depreciable_days


def get_daily_depr_amount(asset, row, schedule_idx, amount):
	if cint(frappe.db.get_single_value("Accounts Settings", "calculate_depr_using_total_days")):
		total_days = (
			date_diff(
				get_last_day(
					add_months(
						row.depreciation_start_date,
						flt(
							row.total_number_of_depreciations
							- asset.opening_number_of_booked_depreciations
							- 1
						)
						* row.frequency_of_depreciation,
					)
				),
				add_days(
					get_last_day(
						add_months(
							row.depreciation_start_date,
							(
								row.frequency_of_depreciation
								* (asset.opening_number_of_booked_depreciations + 1)
							)
							* -1,
						),
					),
					1,
				),
			)
			+ 1
		)

		return amount / total_days
	else:
		total_years = (
			flt(
				(row.total_number_of_depreciations - row.total_number_of_booked_depreciations)
				* row.frequency_of_depreciation
			)
			/ 12
		)

		every_year_depr = amount / total_years

		depr_period_start_date = add_days(
			get_last_day(add_months(row.depreciation_start_date, row.frequency_of_depreciation * -1)), 1
		)

		year_start_date = add_years(
			depr_period_start_date, ((row.frequency_of_depreciation * schedule_idx) // 12)
		)
		year_end_date = add_days(add_years(year_start_date, 1), -1)

		return every_year_depr / (date_diff(year_end_date, year_start_date) + 1)


def get_shift_depr_amount(asset_depr_schedule, asset, row, schedule_idx):
	if asset_depr_schedule.get("__islocal") and not asset.flags.shift_allocation:
		return (
			flt(asset.gross_purchase_amount)
			- flt(asset.opening_accumulated_depreciation)
			- flt(row.expected_value_after_useful_life)
		) / flt(row.total_number_of_depreciations - asset.opening_number_of_booked_depreciations)

	asset_shift_factors_map = get_asset_shift_factors_map()
	shift_factor = flt(asset_shift_factors_map.get(get_row_shift(asset_depr_schedule, asset, schedule_idx)))

	# a draft takes only the shifts from its old rows, its rows follow the current dates
	row_count = (
		get_final_number_of_depreciations(asset, row)
		if asset.docstatus == 0
		else len(asset_depr_schedule.schedules_before_clearing)
	)
	shift_factors_sum = sum(
		flt(asset_shift_factors_map.get(get_row_shift(asset_depr_schedule, asset, idx)))
		* get_period_share(asset, row, idx)
		for idx in range(row_count)
	)

	return (
		(
			flt(asset.gross_purchase_amount)
			- flt(asset.opening_accumulated_depreciation)
			- flt(row.expected_value_after_useful_life)
		)
		/ flt(shift_factors_sum)
	) * shift_factor


def get_period_share(asset, row, schedule_idx):
	# the pro-rata first and last rows together cover one period
	first_period_share = get_first_period_share(asset, row)
	if first_period_share == 1:
		return 1

	if schedule_idx == 0:
		return first_period_share

	if schedule_idx == cint(row.total_number_of_depreciations) - cint(
		asset.opening_number_of_booked_depreciations
	):
		return 1 - first_period_share

	return 1


def get_final_number_of_depreciations(asset, row):
	return (
		cint(row.total_number_of_depreciations)
		- cint(asset.opening_number_of_booked_depreciations)
		+ (1 if get_first_period_share(asset, row) < 1 else 0)
	)


def get_first_period_share(asset, row):
	# an existing asset's first row is not pro-rated, so its pending value is spread over full periods
	if asset.opening_accumulated_depreciation:
		return 1

	days, total_days = _get_first_period_days(asset, row)
	return min(flt(days) / flt(total_days), 1)


def get_row_shift(asset_depr_schedule, asset, schedule_idx):
	rows = asset_depr_schedule.schedules_before_clearing or []
	shift = rows[schedule_idx].shift if schedule_idx < len(rows) else None

	# a shift allocation on a submitted asset drops rows to end the schedule early
	if not shift and asset.docstatus == 0:
		return get_default_shift_name()

	return shift


def get_asset_shift_factors_map():
	return dict(frappe.db.get_all("Asset Shift Factor", ["shift_name", "shift_factor"], as_list=True))


def get_default_shift_name() -> str:
	shift_name = frappe.get_cached_value("Asset Shift Factor", {"default": 1}, "shift_name")
	if not shift_name:
		frappe.throw(_("Please set a default Asset Shift Factor to use shift based depreciation."))
	return shift_name


@erpnext.allow_regional
def get_wdv_or_dd_depr_amount(
	asset,
	fb_row,
	depreciable_value,
	yearly_opening_wdv,
	schedule_idx,
	prev_depreciation_amount,
	has_wdv_or_dd_non_yearly_pro_rata,
	asset_depr_schedule,
	prev_per_day_depr,
):
	return get_default_wdv_or_dd_depr_amount(
		asset,
		fb_row,
		depreciable_value,
		schedule_idx,
		prev_depreciation_amount,
		has_wdv_or_dd_non_yearly_pro_rata,
		asset_depr_schedule,
		prev_per_day_depr,
	)


def get_default_wdv_or_dd_depr_amount(
	asset,
	fb_row,
	depreciable_value,
	schedule_idx,
	prev_depreciation_amount,
	has_wdv_or_dd_non_yearly_pro_rata,
	asset_depr_schedule,
	prev_per_day_depr,
):
	if not fb_row.daily_prorata_based or cint(fb_row.frequency_of_depreciation) == 12:
		return _get_default_wdv_or_dd_depr_amount(
			asset,
			fb_row,
			depreciable_value,
			schedule_idx,
			prev_depreciation_amount,
			has_wdv_or_dd_non_yearly_pro_rata,
			asset_depr_schedule,
		), None
	else:
		return _get_daily_prorata_based_default_wdv_or_dd_depr_amount(
			asset,
			fb_row,
			depreciable_value,
			schedule_idx,
			prev_depreciation_amount,
			has_wdv_or_dd_non_yearly_pro_rata,
			asset_depr_schedule,
			prev_per_day_depr,
		)


def _get_default_wdv_or_dd_depr_amount(
	asset,
	fb_row,
	depreciable_value,
	schedule_idx,
	prev_depreciation_amount,
	has_wdv_or_dd_non_yearly_pro_rata,
	asset_depr_schedule,
):
	if cint(fb_row.frequency_of_depreciation) == 12:
		return flt(depreciable_value) * (flt(fb_row.rate_of_depreciation) / 100)
	else:
		if has_wdv_or_dd_non_yearly_pro_rata:
			if schedule_idx == 0:
				return flt(depreciable_value) * (flt(fb_row.rate_of_depreciation) / 100)
			elif schedule_idx % (12 / cint(fb_row.frequency_of_depreciation)) == 1:
				return (
					flt(depreciable_value)
					* flt(fb_row.frequency_of_depreciation)
					* (flt(fb_row.rate_of_depreciation) / 1200)
				)
			else:
				return prev_depreciation_amount
		else:
			if schedule_idx % (12 / cint(fb_row.frequency_of_depreciation)) == 0:
				return (
					flt(depreciable_value)
					* flt(fb_row.frequency_of_depreciation)
					* (flt(fb_row.rate_of_depreciation) / 1200)
				)
			else:
				return prev_depreciation_amount


def _get_daily_prorata_based_default_wdv_or_dd_depr_amount(
	asset,
	fb_row,
	depreciable_value,
	schedule_idx,
	prev_depreciation_amount,
	has_wdv_or_dd_non_yearly_pro_rata,
	asset_depr_schedule,
	prev_per_day_depr,
):
	if has_wdv_or_dd_non_yearly_pro_rata:  # If applicable days for ther first month is less than full month
		if schedule_idx == 0:
			return flt(depreciable_value) * (flt(fb_row.rate_of_depreciation) / 100), None

		elif schedule_idx % (12 / cint(fb_row.frequency_of_depreciation)) == 1:  # Year changes
			return get_monthly_depr_amount(fb_row, schedule_idx, depreciable_value)
		else:
			return get_monthly_depr_amount_based_on_prev_per_day_depr(fb_row, schedule_idx, prev_per_day_depr)
	else:
		if schedule_idx % (12 / cint(fb_row.frequency_of_depreciation)) == 0:  # year changes
			return get_monthly_depr_amount(fb_row, schedule_idx, depreciable_value)
		else:
			return get_monthly_depr_amount_based_on_prev_per_day_depr(fb_row, schedule_idx, prev_per_day_depr)


def get_monthly_depr_amount(fb_row, schedule_idx, depreciable_value):
	"""
	Returns monthly depreciation amount when year changes
	1. Calculate per day depr based on new year
	2. Calculate monthly amount based on new per day amount
	"""
	from_date, days_in_month = _get_total_days(
		fb_row.depreciation_start_date, schedule_idx, cint(fb_row.frequency_of_depreciation)
	)
	per_day_depr = get_per_day_depr(fb_row, depreciable_value, from_date)
	return (per_day_depr * days_in_month), per_day_depr


def get_monthly_depr_amount_based_on_prev_per_day_depr(fb_row, schedule_idx, prev_per_day_depr):
	""" "
	Returns monthly depreciation amount based on prev per day depr
	Calculate per day depr only for the first month
	"""
	from_date, days_in_month = _get_total_days(
		fb_row.depreciation_start_date, schedule_idx, cint(fb_row.frequency_of_depreciation)
	)
	return (prev_per_day_depr * days_in_month), prev_per_day_depr


def get_per_day_depr(
	fb_row,
	depreciable_value,
	from_date,
):
	to_date = add_days(add_years(from_date, 1), -1)
	total_days = date_diff(to_date, from_date) + 1
	per_day_depr = (flt(depreciable_value) * (flt(fb_row.rate_of_depreciation) / 100)) / total_days
	return per_day_depr


def _get_total_days(depreciation_start_date, schedule_idx, frequency_of_depreciation):
	from_date = add_months(depreciation_start_date, (schedule_idx - 1) * frequency_of_depreciation)
	to_date = add_months(from_date, frequency_of_depreciation)
	if is_last_day_of_the_month(depreciation_start_date):
		to_date = get_last_day(to_date)
		from_date = add_days(get_last_day(from_date), 1)
	return from_date, date_diff(to_date, from_date) + 1


def make_draft_asset_depr_schedules_if_not_present(asset_doc):
	asset_depr_schedules_names = []

	for row in asset_doc.get("finance_books"):
		asset_depr_schedule = get_asset_depr_schedule_name(
			asset_doc.name, ["Draft", "Active"], row.finance_book
		)

		if not asset_depr_schedule:
			name = make_draft_asset_depr_schedule(asset_doc, row)
			asset_depr_schedules_names.append(name)

	return asset_depr_schedules_names


def make_draft_asset_depr_schedules(asset_doc):
	asset_depr_schedules_names = []

	for row in asset_doc.get("finance_books"):
		name = make_draft_asset_depr_schedule(asset_doc, row)
		asset_depr_schedules_names.append(name)

	return asset_depr_schedules_names


def make_draft_asset_depr_schedule(asset_doc, row):
	asset_depr_schedule_doc = frappe.new_doc("Asset Depreciation Schedule")

	asset_depr_schedule_doc.prepare_draft_asset_depr_schedule_data(asset_doc, row)

	asset_depr_schedule_doc.insert()

	return asset_depr_schedule_doc.name


def update_draft_asset_depr_schedules(asset_doc):
	for row in asset_doc.get("finance_books"):
		asset_depr_schedule_doc = get_asset_depr_schedule_doc(asset_doc.name, "Draft", row.finance_book)

		if not asset_depr_schedule_doc:
			continue

		asset_depr_schedule_doc.prepare_draft_asset_depr_schedule_data(asset_doc, row)

		asset_depr_schedule_doc.save()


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


def make_new_active_asset_depr_schedules_and_cancel_current_ones(
	asset_doc,
	notes,
	date_of_disposal=None,
	date_of_return=None,
	value_after_depreciation=None,
	ignore_booked_entry=False,
	difference_amount=None,
	finance_book_rows=None,
):
	if finance_book_rows is None:
		finance_book_rows = asset_doc.get("finance_books")

	for row in finance_book_rows:
		current_asset_depr_schedule_doc = get_asset_depr_schedule_doc(
			asset_doc.name, "Active", row.finance_book
		)

		if not current_asset_depr_schedule_doc:
			frappe.throw(
				_("Asset Depreciation Schedule not found for Asset {0} and Finance Book {1}").format(
					get_link_to_form("Asset", asset_doc.name), row.finance_book
				)
			)

		new_asset_depr_schedule_doc = frappe.copy_doc(current_asset_depr_schedule_doc)

		if (
			asset_doc.flags.increase_in_asset_value_due_to_repair
			and row.depreciation_method in ("Written Down Value", "Double Declining Balance")
			and not is_depreciation_rate_entered(asset_doc, row)
		):
			new_rate_of_depreciation = flt(
				asset_doc.get_depreciation_rate(row), row.precision("rate_of_depreciation")
			)
			row.rate_of_depreciation = new_rate_of_depreciation
			new_asset_depr_schedule_doc.rate_of_depreciation = new_rate_of_depreciation

		new_asset_depr_schedule_doc.make_depr_schedule(
			asset_doc, row, date_of_disposal, value_after_depreciation=value_after_depreciation
		)
		new_asset_depr_schedule_doc.set_accumulated_depreciation(
			asset_doc, row, date_of_disposal, date_of_return, ignore_booked_entry
		)

		new_asset_depr_schedule_doc.notes = notes
		new_asset_depr_schedule_doc.flags.is_rescheduled = True

		current_asset_depr_schedule_doc.flags.should_not_cancel_depreciation_entries = True
		current_asset_depr_schedule_doc.flags.ignore_permissions = True
		current_asset_depr_schedule_doc.cancel()

		new_asset_depr_schedule_doc.flags.ignore_permissions = True
		new_asset_depr_schedule_doc.submit()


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


def get_temp_asset_depr_schedule_doc(
	asset_doc,
	row,
	date_of_disposal=None,
	date_of_return=None,
	update_asset_finance_book_row=False,
	new_depr_schedule=None,
):
	current_asset_depr_schedule_doc = get_asset_depr_schedule_doc(asset_doc.name, "Active", row.finance_book)

	if not current_asset_depr_schedule_doc:
		frappe.throw(
			_("Asset Depreciation Schedule not found for Asset {0} and Finance Book {1}").format(
				get_link_to_form("Asset", asset_doc.name), row.finance_book
			)
		)

	temp_asset_depr_schedule_doc = frappe.copy_doc(current_asset_depr_schedule_doc)

	if new_depr_schedule:
		temp_asset_depr_schedule_doc.depreciation_schedule = []

		for schedule in new_depr_schedule:
			temp_asset_depr_schedule_doc.append(
				"depreciation_schedule",
				{
					"schedule_date": schedule.schedule_date,
					"depreciation_amount": schedule.depreciation_amount,
					"accumulated_depreciation_amount": schedule.accumulated_depreciation_amount,
					"journal_entry": schedule.journal_entry,
					"shift": schedule.shift,
				},
			)

	temp_asset_depr_schedule_doc.prepare_draft_asset_depr_schedule_data(
		asset_doc,
		row,
		date_of_disposal,
		date_of_return,
		update_asset_finance_book_row,
	)

	return temp_asset_depr_schedule_doc


@frappe.whitelist()
def get_asset_depreciation_schedule(asset_name, status, finance_book=None):
	frappe.has_permission("Asset", "read", asset_name, throw=True)
	return get_asset_depr_schedule_doc(asset_name, status, finance_book)


def get_depr_schedule(asset_name, status, finance_book=None):
	asset_depr_schedule_doc = get_asset_depr_schedule_doc(asset_name, status, finance_book)

	if not asset_depr_schedule_doc:
		return

	return asset_depr_schedule_doc.get("depreciation_schedule")


def get_asset_depr_schedule_doc(asset_name, status, finance_book=None):
	asset_depr_schedule = get_asset_depr_schedule_name(asset_name, status, finance_book)

	if not asset_depr_schedule:
		return

	asset_depr_schedule_doc = frappe.get_doc("Asset Depreciation Schedule", asset_depr_schedule[0].name)

	return asset_depr_schedule_doc


def get_asset_depr_schedule_name(asset_name, status, finance_book=None):
	if isinstance(status, str):
		status = [status]

	filters = [
		["asset", "=", asset_name],
		["status", "in", status],
		["docstatus", "<", 2],
	]

	if finance_book:
		filters.append(["finance_book", "=", finance_book])
	else:
		filters.append(["finance_book", "is", "not set"])

	return frappe.get_all(
		doctype="Asset Depreciation Schedule",
		filters=filters,
		limit=1,
	)


def is_first_day_of_the_month(date):
	first_day_of_the_month = get_first_day(date)

	return getdate(first_day_of_the_month) == getdate(date)
