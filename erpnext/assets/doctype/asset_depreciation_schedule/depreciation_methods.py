import frappe
from frappe.model.document import Document
from frappe.utils import (
	cint,
	flt,
)

import erpnext
from erpnext.accounts.utils import get_fiscal_year

# from erpnext.assets.doctype.asset_depreciation_schedule.deppreciation_schedule_controller import (
#     _get_total_days,
# )


class StraightLineMethod(Document):
	def get_straight_line_depr_amount(self, row_idx):
		self.depreciable_value = flt(self.fb_row.value_after_depreciation) - flt(
			self.fb_row.expected_value_after_useful_life
		)

		if self.fb_row.shift_based:
			return self.get_shift_depr_amount(row_idx)

		if self.fb_row.daily_prorata_based:
			return self.get_daily_prorata_based_depr_amount(row_idx)
		else:
			return self.get_fixed_depr_amount()

	def get_fixed_depr_amount(self):
		pending_periods = flt(self.pending_months) / flt(self.fb_row.frequency_of_depreciation)
		return self.depreciable_value / pending_periods

	def get_daily_prorata_based_depr_amount(self, row_idx):
		daily_depr_amount = self.get_daily_depr_amount()

		from_date, total_depreciable_days = self._get_total_days(self.fb_row.depreciation_start_date, row_idx)
		return daily_depr_amount * total_depreciable_days

	def get_daily_depr_amount(self):
		if cint(frappe.get_single_value("Accounts Settings", "calculate_depr_using_total_days")):
			return self.depreciable_value / self.total_pending_days
		else:
			yearly_depr_amount = self.depreciable_value / self.total_pending_years
			total_days_in_current_depr_year = self.get_total_days_in_current_depr_year()
			return yearly_depr_amount / total_days_in_current_depr_year

	def get_shift_depr_amount(self, row_idx):
		if not self.schedules_before_clearing:
			pending_periods = flt(self.pending_months) / flt(self.fb_row.frequency_of_depreciation)
			return self.depreciable_value / pending_periods

		asset_shift_factors_map = self.get_asset_shift_factors_map()
		rows = self.schedules_before_clearing
		# a draft takes only the shifts from its old rows, its rows follow the current dates
		row_count = cint(self.final_number_of_depreciations) if self.asset_doc.docstatus == 0 else len(rows)
		shift_factors_sum = sum(
			flt(asset_shift_factors_map.get(self.get_row_shift(idx))) * self.get_period_share(idx)
			for idx in range(row_count)
			if idx >= len(rows) or not rows[idx].journal_entry
		)

		shift_factor = flt(asset_shift_factors_map.get(self.get_row_shift(row_idx)))
		return (self.depreciable_value / shift_factors_sum) * shift_factor

	def get_period_share(self, row_idx):
		# the pro-rata first and last rows together cover one period
		if not self.has_pro_rata:
			return 1

		if row_idx == 0 and not self.opening_accumulated_depreciation:
			return self.first_period_share

		if row_idx == cint(self.final_number_of_depreciations) - 1:
			return 1 - self.first_period_share

		return 1

	def get_asset_shift_factors_map(self):
		return dict(frappe.db.get_all("Asset Shift Factor", ["shift_name", "shift_factor"], as_list=True))


class WDVMethod(Document):
	@erpnext.allow_regional
	def get_wdv_or_dd_depr_amount(self, row_idx):
		return WDVMethod.calculate_wdv_or_dd_based_depreciation_amount(self, row_idx)

	@staticmethod
	def calculate_wdv_or_dd_based_depreciation_amount(self, row_idx):
		if self.fb_row.daily_prorata_based:
			return self.get_daily_prorata_based_wdv_depr_amount(row_idx)
		else:
			return self.get_wdv_depr_amount()

	def get_wdv_depr_amount(self):
		if self.is_fiscal_year_changed():
			yearly_amount = self.get_yearly_wdv_depr_amount()
			depreciation_amount = (yearly_amount * self.fb_row.frequency_of_depreciation) / 12
			self.prev_depreciation_amount = depreciation_amount

			return depreciation_amount
		else:
			return self.prev_depreciation_amount

	def get_yearly_wdv_depr_amount(self):
		return flt(self.yearly_opening_wdv) * flt(self.fb_row.rate_of_depreciation) / 100

	def is_fiscal_year_changed(self):
		fy_start_date, fy_end_date = self.get_fiscal_year(self.schedule_date)
		if fy_start_date != self.get("prev_fy_start_date"):
			self.prev_fy_start_date = fy_start_date
			return True

	def get_daily_prorata_based_wdv_depr_amount(self, row_idx):
		daily_depr_amount = self.get_daily_wdv_depr_amount()

		from_date, total_depreciable_days = self._get_total_days(self.fb_row.depreciation_start_date, row_idx)
		return daily_depr_amount * total_depreciable_days

	def get_daily_wdv_depr_amount(self):
		if self.is_fiscal_year_changed():
			self.yearly_wdv_depr_amount = self.get_yearly_wdv_depr_amount()

		total_days_in_current_depr_year = self.get_total_days_in_current_depr_year()
		return self.yearly_wdv_depr_amount / total_days_in_current_depr_year
