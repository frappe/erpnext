import frappe
from frappe import _
from frappe.utils import (
	add_days,
	add_months,
	add_years,
	cint,
	date_diff,
	flt,
	get_last_day,
	getdate,
	is_last_day_of_the_month,
	month_diff,
	nowdate,
)

from erpnext.accounts.utils import get_fiscal_year
from erpnext.assets.doctype.asset_depreciation_schedule.depreciation_methods import (
	StraightLineMethod,
	WDVMethod,
)


class DepreciationScheduleController(StraightLineMethod, WDVMethod):
	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)

	def create_depreciation_schedule(self, fb_row=None, disposal_date=None):
		self.disposal_date = disposal_date
		self.asset_doc = frappe.get_doc("Asset", self.asset)

		self.get_finance_book_row(fb_row)
		self.fetch_asset_details()
		self.clear()
		self.create()
		self.set_accumulated_depreciation()

	def clear(self):
		rows = self.get("depreciation_schedule")
		self.schedules_before_clearing = rows
		gap_idx = next((idx for idx, row in enumerate(rows) if not row.journal_entry), None)

		self.first_non_depreciated_row_idx = len(rows) if gap_idx is None else gap_idx
		self.depreciation_schedule = list(rows) if gap_idx is None else rows[:gap_idx]
		self.booked_rows_after_gap = (
			[] if gap_idx is None else [row for row in rows[gap_idx:] if row.journal_entry]
		)

	def create(self):
		self.initialize_variables()
		for row_idx in range(self.first_non_depreciated_row_idx, self.final_number_of_depreciations):
			# If depreciation is already completed (for double declining balance)
			if self.skip_row:
				continue

			self.set_yearly_opening_wdv(row_idx)
			self.get_prev_depreciation_amount(row_idx)

			self.schedule_date = self.get_next_schedule_date(row_idx)
			if self.add_booked_row(self.schedule_date):
				continue

			self.depreciation_amount = self.get_depreciation_amount(row_idx)

			# if asset is being sold or scrapped
			if self.is_disposed_within_period(row_idx):
				self.set_depreciation_amount_for_disposal(row_idx)
				break

			is_disposed_on_schedule_date = self.is_disposed_on_schedule_date()

			if row_idx == 0:
				self.set_depreciation_amount_for_first_row(row_idx)
			elif self.has_short_last_row(row_idx):
				self.set_depreciation_amount_for_last_row(row_idx)

			self.depreciation_amount = flt(
				self.depreciation_amount, self.asset_doc.precision("net_purchase_amount")
			)
			if not self.depreciation_amount:
				break

			self.pending_depreciation_amount = flt(
				self.pending_depreciation_amount - self.depreciation_amount,
				self.asset_doc.precision("net_purchase_amount"),
			)

			self.adjust_depr_amount_for_salvage_value(row_idx)

			if flt(self.depreciation_amount, self.asset_doc.precision("net_purchase_amount")) > 0:
				self.add_depr_schedule_row(row_idx)

			if is_disposed_on_schedule_date:
				break

		self.add_remaining_booked_rows()

	def is_disposed_within_period(self, row_idx) -> bool:
		"""Whether the disposal falls inside this row's period, so the row is pro-rated to it."""
		if not self.disposal_date:
			return False

		if self.is_disposed_on_schedule_date():
			# the short last row ends before its regular schedule date, so it is still pro-rated
			return self.has_short_last_row(row_idx)

		return getdate(self.schedule_date) > getdate(self.disposal_date)

	def is_disposed_on_schedule_date(self) -> bool:
		return bool(self.disposal_date) and getdate(self.schedule_date) == getdate(self.disposal_date)

	def add_booked_row(self, schedule_date) -> bool:
		"""Keep a row booked after an unbooked one in place of regenerating it."""
		booked_row = next(
			(
				row
				for row in self.booked_rows_after_gap
				if getdate(row.schedule_date) == getdate(schedule_date)
			),
			None,
		)
		if not booked_row:
			return False

		self.booked_rows_after_gap.remove(booked_row)
		self.append("depreciation_schedule", booked_row)
		return True

	def add_remaining_booked_rows(self):
		if not self.booked_rows_after_gap:
			return

		rows = self.depreciation_schedule + self.booked_rows_after_gap
		self.booked_rows_after_gap = []
		self.depreciation_schedule = []
		for row in sorted(rows, key=lambda row: getdate(row.schedule_date)):
			self.append("depreciation_schedule", row)

	def initialize_variables(self):
		self.pending_depreciation_amount = self.fb_row.value_after_depreciation
		self.should_get_last_day = is_last_day_of_the_month(self.fb_row.depreciation_start_date)
		self.skip_row = False
		self.depreciation_amount = 0
		self.prev_per_day_depr = True
		self.prev_depreciation_amount = 0
		self.current_fiscal_year_start_date = None
		self.yearly_opening_wdv = self.pending_depreciation_amount
		self.get_number_of_pending_months()
		self.get_final_number_of_depreciations()
		self.is_wdv_or_dd_non_yearly_pro_rata()
		self.get_total_pending_days_or_years()

	def get_final_number_of_depreciations(self):
		self.final_number_of_depreciations = cint(self.fb_row.total_number_of_depreciations) - cint(
			self.opening_number_of_booked_depreciations
		)

		self._check_is_pro_rata()
		if self.has_pro_rata:
			self.final_number_of_depreciations += 1

		self.set_final_number_of_depreciations_considering_increase_in_asset_life()

	def set_final_number_of_depreciations_considering_increase_in_asset_life(self):
		# final schedule date after increasing asset life
		self.final_schedule_date = add_months(
			self.asset_doc.available_for_use_date,
			(self.fb_row.total_number_of_depreciations * cint(self.fb_row.frequency_of_depreciation))
			+ cint(self.fb_row.increase_in_asset_life),
		)

		self.end_of_extended_life = None
		increase_in_asset_life = cint(self.fb_row.increase_in_asset_life)
		if not increase_in_asset_life:
			return

		# add rows until the last one reaches the end of the extended life
		self.end_of_extended_life = self.get_end_of_extended_life(increase_in_asset_life)
		while (
			getdate(self.get_next_schedule_date(self.final_number_of_depreciations - 1))
			< self.end_of_extended_life
		):
			self.final_number_of_depreciations += 1

	def get_end_of_extended_life(self, increase_in_asset_life):
		if self.has_pro_rata:
			# extend from the original end, keeping it on a month end if it ended on one (even 29 February)
			original_end_of_life = self.get_original_end_of_pro_rata_life()
			end_of_life = add_months(original_end_of_life, increase_in_asset_life)
			at_month_end = is_last_day_of_the_month(original_end_of_life)
		else:
			# without a pro-rata last row, the life is extended from the last regular schedule date
			end_of_life = add_months(
				self.fb_row.depreciation_start_date,
				(self.final_number_of_depreciations - 1) * cint(self.fb_row.frequency_of_depreciation)
				+ increase_in_asset_life,
			)
			at_month_end = self.should_get_last_day

		return getdate(get_last_day(end_of_life) if at_month_end else end_of_life)

	def get_original_end_of_pro_rata_life(self):
		end_of_life = add_months(
			self.asset_doc.available_for_use_date,
			cint(self.fb_row.total_number_of_depreciations) * cint(self.fb_row.frequency_of_depreciation),
		)
		if is_last_day_of_the_month(getdate(self.asset_doc.available_for_use_date)):
			end_of_life = get_last_day(end_of_life)

		return getdate(end_of_life)

	def has_short_last_row(self, row_idx) -> bool:
		if row_idx != cint(self.final_number_of_depreciations) - 1:
			return False

		if self.has_pro_rata:
			return True

		# an increase that is not a whole number of periods ends the life between two schedule dates
		return bool(self.end_of_extended_life) and (
			getdate(self.get_next_schedule_date(row_idx)) > self.end_of_extended_life
		)

	def is_wdv_or_dd_non_yearly_pro_rata(self):
		if (
			self.fb_row.depreciation_method in ("Written Down Value", "Double Declining Balance")
			and cint(self.fb_row.frequency_of_depreciation) != 12
		):
			self._check_is_pro_rata()

	def _check_is_pro_rata(self):
		self.has_pro_rata = False

		# if not existing asset, from_date = available_for_use_date
		# otherwise, if opening_number_of_booked_depreciations = 2, available_for_use_date = 01/01/2020 and frequency_of_depreciation = 12
		# from_date = 01/01/2022
		if self.fb_row.depreciation_method in ("Straight Line", "Manual"):
			prev_depreciation_start_date = add_months(
				self.fb_row.depreciation_start_date,
				(self.fb_row.frequency_of_depreciation * -1)
				* self.asset_doc.opening_number_of_booked_depreciations,
			)
			# booked periods are counted as months of use, so keep the month end for existing assets
			if self.asset_doc.opening_number_of_booked_depreciations:
				prev_depreciation_start_date = get_last_day(prev_depreciation_start_date)
			from_date = self.asset_doc.available_for_use_date
			days = date_diff(prev_depreciation_start_date, from_date) + 1
			total_days = self.get_total_days(prev_depreciation_start_date)
		else:
			from_date = self._get_modified_available_for_use_date_for_existing_assets()
			days = date_diff(self.fb_row.depreciation_start_date, from_date) + 1
			total_days = self.get_total_days(self.fb_row.depreciation_start_date)

		if days <= 0:
			frappe.throw(
				_(
					"Error: This asset already has {0} depreciation periods booked. "
					"The `depreciation start` date must be at least {1} periods after the `available for use` date. "
					"Please correct the dates accordingly."
				).format(
					self.asset_doc.opening_number_of_booked_depreciations,
					self.asset_doc.opening_number_of_booked_depreciations,
				)
			)
		self.first_period_share = flt(days) / flt(total_days)
		if days < total_days:
			self.has_pro_rata = True
			self.has_wdv_or_dd_non_yearly_pro_rata = True

	def _get_modified_available_for_use_date_for_existing_assets(self):
		"""
		if Asset has opening booked depreciations = 3,
		frequency of depreciation = 3,
		available for use date = 17-07-2023,
		depreciation start date = 30-06-2024
		then from date should be 01-04-2024
		"""
		if self.asset_doc.opening_number_of_booked_depreciations > 0:
			return add_days(self.get_next_schedule_date(-1), 1)
		else:
			return self.asset_doc.available_for_use_date

	def get_total_days(self, date):
		period_start_date = add_months(date, cint(self.fb_row.frequency_of_depreciation) * -1)
		if is_last_day_of_the_month(date):
			period_start_date = get_last_day(period_start_date)
		return date_diff(date, period_start_date)

	def _get_pro_rata_amt(self, from_date, to_date, original_schedule_date=None):
		days = date_diff(to_date, from_date) + 1
		months = month_diff(to_date, from_date)
		total_days = self.get_total_days(original_schedule_date or to_date)
		return (self.depreciation_amount * flt(days)) / flt(total_days), days, months

	def get_number_of_pending_months(self):
		total_months = cint(self.fb_row.total_number_of_depreciations) * cint(
			self.fb_row.frequency_of_depreciation
		) + cint(self.fb_row.increase_in_asset_life)
		last_depr_date = self.get_last_booked_depreciation_date()
		depr_booked_for_months = (
			self.get_booked_depr_for_months_count(last_depr_date) + self.get_months_booked_after_gap()
		)

		self.pending_months = total_months - depr_booked_for_months

	def get_months_booked_after_gap(self) -> float:
		"""Months covered by rows booked after an unbooked one, partial rows by the days they cover."""
		if not self.booked_rows_after_gap:
			return 0

		rows = self.schedules_before_clearing
		return sum(
			self.get_months_covered(rows[idx - 1].schedule_date, rows[idx].schedule_date)
			for idx in range(self.first_non_depreciated_row_idx + 1, len(rows))
			if rows[idx].journal_entry
		)

	def get_months_covered(self, previous_date, schedule_date) -> float:
		from_date = add_days(previous_date, 1)
		if self.counts_booked_days():
			return self.get_elapsed_years_by_days(from_date, schedule_date) * 12

		if self.is_full_period(previous_date, schedule_date):
			return cint(self.fb_row.frequency_of_depreciation)

		return get_elapsed_months(from_date, schedule_date, cint(self.fb_row.frequency_of_depreciation))

	def counts_booked_days(self) -> bool:
		# daily pro-rata rows are charged per day, but shift based rows by their shift factor
		return self.fb_row.daily_prorata_based and not self.fb_row.shift_based

	def is_full_period(self, previous_date, schedule_date) -> bool:
		"""Whether both dates are consecutive dates of the regular schedule."""
		start_date, schedule_date = getdate(self.fb_row.depreciation_start_date), getdate(schedule_date)
		frequency = cint(self.fb_row.frequency_of_depreciation)
		months = (schedule_date.year - start_date.year) * 12 + schedule_date.month - start_date.month
		if months % frequency:
			return False

		row_idx = months // frequency
		return getdate(self.get_next_schedule_date(row_idx)) == schedule_date and getdate(
			self.get_next_schedule_date(row_idx - 1)
		) == getdate(previous_date)

	def get_last_booked_depreciation_date(self):
		last_depr_date = None
		if self.first_non_depreciated_row_idx > 0:
			last_depr_date = self.depreciation_schedule[self.first_non_depreciated_row_idx - 1].schedule_date
		elif self.asset_doc.opening_number_of_booked_depreciations > 0:
			last_depr_date = self.get_next_schedule_date(-1)
		return last_depr_date

	def get_booked_depr_for_months_count(self, last_depr_date):
		if last_depr_date and self.has_complete_opening_periods():
			first_period_end = self.get_next_schedule_date(
				-cint(self.asset_doc.opening_number_of_booked_depreciations)
			)
			return month_diff(last_depr_date, first_period_end) - 1 + self.fb_row.frequency_of_depreciation

		if not last_depr_date:
			return 0

		from_date = self.get_computed_available_for_use_date()
		if not self.counts_booked_days():
			return get_elapsed_months(from_date, last_depr_date, cint(self.fb_row.frequency_of_depreciation))

		# opening depreciation is counted in months, only the rows booked by this schedule in days
		rows_from_date = max(
			getdate(self._get_modified_available_for_use_date_for_existing_assets()), getdate(from_date)
		)
		opening_months = 0
		if getdate(from_date) < rows_from_date:
			opening_months = get_elapsed_months(
				from_date,
				min(add_days(rows_from_date, -1), getdate(last_depr_date)),
				cint(self.fb_row.frequency_of_depreciation),
			)

		return opening_months + self.get_elapsed_years_by_days(rows_from_date, last_depr_date) * 12

	def get_computed_available_for_use_date(self):
		computed_available_for_use_date = add_days(
			self.get_next_schedule_date(-cint(self.asset_doc.opening_number_of_booked_depreciations) - 1),
			1,
		)
		return max(getdate(computed_available_for_use_date), getdate(self.asset_doc.available_for_use_date))

	def has_complete_opening_periods(self):
		if (
			self.fb_row.depreciation_method not in ("Straight Line", "Manual")
			or self.fb_row.daily_prorata_based
			or self.fb_row.shift_based
			or not self.asset_doc.opening_number_of_booked_depreciations
		):
			return False

		first_period_start = add_days(
			self.get_next_schedule_date(-cint(self.asset_doc.opening_number_of_booked_depreciations) - 1), 1
		)
		return first_period_start == getdate(self.asset_doc.available_for_use_date)

	def get_total_pending_days_or_years(self):
		if cint(frappe.get_single_value("Accounts Settings", "calculate_depr_using_total_days")):
			last_depr_date = self.get_last_booked_depreciation_date()
			if last_depr_date:
				self.total_pending_days = date_diff(self.final_schedule_date, last_depr_date) - 1
			else:
				self.total_pending_days = date_diff(
					self.final_schedule_date, self.asset_doc.available_for_use_date
				)
		else:
			self.total_pending_years = self.pending_months / 12

	def set_yearly_opening_wdv(self, row_idx):
		fy_start_date = self.get_fiscal_year(self.get_next_schedule_date(row_idx))[0]
		if fy_start_date == self.current_fiscal_year_start_date:
			return

		self.current_fiscal_year_start_date = fy_start_date
		self.yearly_opening_wdv = self.get_fiscal_year_opening_value(fy_start_date)

	def get_fiscal_year_opening_value(self, fy_start_date):
		# a reschedule can start mid-year: add back what is already booked since the year start
		booked_rows = get_rows_booked_since(self.schedules_before_clearing, fy_start_date)
		return flt(self.pending_depreciation_amount) + sum(
			flt(row.depreciation_amount) for row in booked_rows
		)

	def get_prev_depreciation_amount(self, row_idx):
		if row_idx > 1:
			self.prev_depreciation_amount = 0
			if len(self.get("depreciation_schedule")) > row_idx - 1:
				self.prev_depreciation_amount = self.get("depreciation_schedule")[
					row_idx - 1
				].depreciation_amount

	def get_next_schedule_date(self, row_idx):
		schedule_date = add_months(
			self.fb_row.depreciation_start_date, row_idx * cint(self.fb_row.frequency_of_depreciation)
		)
		if self.should_get_last_day:
			schedule_date = get_last_day(schedule_date)

		return schedule_date

	def set_depreciation_amount_for_disposal(self, row_idx):
		if self.depreciation_schedule:  # if there are already booked depreciations
			from_date = add_days(self.depreciation_schedule[-1].schedule_date, 1)
		else:
			from_date = self._get_modified_available_for_use_date_for_existing_assets()

		remaining_depreciation = self.pending_depreciation_amount - flt(
			self.fb_row.expected_value_after_useful_life
		)
		if self.has_short_last_row(row_idx):
			self.set_depreciation_amount_for_last_row(row_idx)
			total_days = date_diff(self.schedule_date, from_date) + 1
			days = min(date_diff(self.disposal_date, from_date) + 1, total_days)
			self.depreciation_amount = remaining_depreciation * days / total_days
		else:
			self.depreciation_amount, days, months = self._get_pro_rata_amt(
				from_date,
				self.disposal_date,
				original_schedule_date=self.schedule_date,
			)

		self.depreciation_amount = flt(
			min(self.depreciation_amount, remaining_depreciation),
			self.asset_doc.precision("net_purchase_amount"),
		)
		if self.depreciation_amount > 0:
			self.schedule_date = self.disposal_date
			self.add_depr_schedule_row(row_idx)

	def set_depreciation_amount_for_first_row(self, row_idx):
		"""
		For the first row, if available for use date is mid of the month, then pro rata amount is needed
		"""
		pro_rata_amount_applicable = False
		if (
			self.has_pro_rata
			and not self.opening_accumulated_depreciation
			and not self.flags.wdv_it_act_applied
		):  # if not existing asset
			from_date = self.asset_doc.available_for_use_date
			pro_rata_amount_applicable = True
		elif self.has_pro_rata and self.opening_accumulated_depreciation:  # if existing asset
			from_date = self._get_modified_available_for_use_date_for_existing_assets()
			pro_rata_amount_applicable = True

		if pro_rata_amount_applicable:
			self.depreciation_amount, days, months = self._get_pro_rata_amt(
				from_date,
				self.fb_row.depreciation_start_date,
			)

			self.validate_depreciation_amount_for_low_value_assets()

	def set_depreciation_amount_for_last_row(self, row_idx):
		if self.end_of_extended_life:
			self.final_schedule_date = self.end_of_extended_life
		else:
			self.final_schedule_date = self.get_original_end_of_pro_rata_life()

		if self.opening_accumulated_depreciation:
			# the row can end before its regular date, so count from the day after the previous row
			period_start = add_days(self.get_next_schedule_date(row_idx - 1), 1)
			self.depreciation_amount, days, months = self._get_pro_rata_amt(
				period_start,
				self.final_schedule_date,
			)
		elif not self.fb_row.increase_in_asset_life:
			self.depreciation_amount -= self.get("depreciation_schedule")[0].depreciation_amount

		self.schedule_date = self.final_schedule_date

	def adjust_depr_amount_for_salvage_value(self, row_idx):
		"""
		Adjust depreciation amount in the last period based on the expected value after useful life
		"""
		if (
			row_idx == cint(self.final_number_of_depreciations) - 1
			and flt(self.pending_depreciation_amount) != flt(self.fb_row.expected_value_after_useful_life)
		) or flt(self.pending_depreciation_amount) < flt(self.fb_row.expected_value_after_useful_life):
			self.depreciation_amount += flt(self.pending_depreciation_amount) - flt(
				self.fb_row.expected_value_after_useful_life
			)
			self.depreciation_amount = flt(
				self.depreciation_amount, self.precision("value_after_depreciation")
			)
			self.skip_row = True

	def validate_depreciation_amount_for_low_value_assets(self):
		"""
		If net purchase amount is too low, then depreciation amount
		can come zero sometimes based on the frequency and number of depreciations.
		"""
		if flt(self.depreciation_amount, self.asset_doc.precision("net_purchase_amount")) <= 0:
			frappe.throw(
				_("Net Purchase Amount {0} cannot be depreciated over {1} cycles.").format(
					frappe.bold(self.asset_doc.net_purchase_amount),
					frappe.bold(self.fb_row.total_number_of_depreciations),
				)
			)

	def add_depr_schedule_row(self, row_idx):
		shift = None
		if self.shift_based:
			shift = self.get_row_shift(row_idx) or get_default_shift_name()

		self.append(
			"depreciation_schedule",
			{
				"schedule_date": self.schedule_date,
				"depreciation_amount": self.depreciation_amount,
				"shift": shift,
			},
		)

	def get_row_shift(self, row_idx):
		rows = self.schedules_before_clearing
		shift = rows[row_idx].shift if row_idx < len(rows) else None

		# a shift allocation on a submitted asset drops rows to end the schedule early
		if not shift and self.asset_doc.docstatus == 0:
			return get_default_shift_name()

		return shift

	def set_accumulated_depreciation(self):
		accumulated_depreciation = flt(self.opening_accumulated_depreciation)
		for d in self.get("depreciation_schedule"):
			accumulated_depreciation += d.depreciation_amount
			d.accumulated_depreciation_amount = flt(
				accumulated_depreciation, d.precision("accumulated_depreciation_amount")
			)

	def get_depreciation_amount(self, row_idx):
		if self.fb_row.depreciation_method in ("Straight Line", "Manual"):
			return self.get_straight_line_depr_amount(row_idx)
		else:
			return self.get_wdv_or_dd_depr_amount(row_idx)

	def _get_total_days(self, depreciation_start_date, row_idx):
		from_date = add_months(depreciation_start_date, (row_idx - 1) * self.frequency_of_depreciation)
		to_date = add_months(from_date, self.frequency_of_depreciation)
		if is_last_day_of_the_month(depreciation_start_date):
			to_date = get_last_day(to_date)
			from_date = add_days(get_last_day(from_date), 1)
		return from_date, date_diff(to_date, from_date) + 1

	def get_total_days_in_current_depr_year(self):
		fy_start_date, fy_end_date = self.get_fiscal_year(self.schedule_date)
		return date_diff(fy_end_date, fy_start_date) + 1

	def get_elapsed_years_by_days(self, from_date, to_date) -> float:
		# each row is charged per day of its schedule date's fiscal year, so count it the same way
		years, from_date, to_date = 0, getdate(from_date), getdate(to_date)
		while from_date <= to_date:
			period_end = min(self.get_period_end_date(from_date), to_date)
			fy_start_date, fy_end_date = self.get_fiscal_year(period_end)
			years += (date_diff(period_end, from_date) + 1) / (date_diff(fy_end_date, fy_start_date) + 1)
			from_date = getdate(add_days(period_end, 1))

		return years

	def get_period_end_date(self, date):
		start_date = getdate(self.fb_row.depreciation_start_date)
		frequency = cint(self.fb_row.frequency_of_depreciation)
		row_idx = ((date.year - start_date.year) * 12 + date.month - start_date.month) // frequency
		schedule_date = getdate(self.get_next_schedule_date(row_idx))
		if schedule_date < date:
			schedule_date = getdate(self.get_next_schedule_date(row_idx + 1))

		return schedule_date

	def get_fiscal_year(self, date):
		return get_fiscal_year_dates(date, self.asset_doc.company)


def get_fiscal_year_dates(date, company):
	fy = get_fiscal_year(date, company=company, as_dict=True, raise_on_missing=False)
	if fy:
		return fy.year_start_date, fy.year_end_date

	current_fy = get_fiscal_year(nowdate(), company=company, as_dict=True)
	# get fiscal year start date of the year in which the schedule date falls
	months = month_diff(date, current_fy.year_start_date)
	if months % 12:
		years = months // 12
	else:
		years = months // 12 - 1

	fy_start_date = add_years(current_fy.year_start_date, years)
	return fy_start_date, add_days(add_years(fy_start_date, 1), -1)


def get_rows_booked_since(rows, date) -> list:
	return [row for row in rows if row.journal_entry and getdate(row.schedule_date) >= getdate(date)]


def get_default_shift_name() -> str:
	shift_name = frappe.get_cached_value("Asset Shift Factor", {"default": 1}, "shift_name")
	if not shift_name:
		frappe.throw(_("Please set a default Asset Shift Factor to use shift based depreciation."))
	return shift_name


def get_elapsed_months(from_date, to_date, frequency: int) -> float:
	"""Months from from_date to to_date: whole periods counted back from to_date, plus the first
	partial period as a fraction of its days, as the pro-rata first row is computed."""
	from_date, period_end = getdate(from_date), getdate(add_days(to_date, 1))
	periods = 0
	while getdate(add_months(period_end, -frequency * (periods + 1))) >= from_date:
		periods += 1

	partial_period_end = add_months(period_end, -frequency * periods)
	partial_period_days = date_diff(partial_period_end, add_months(partial_period_end, -frequency))
	return (periods + date_diff(partial_period_end, from_date) / partial_period_days) * frequency
