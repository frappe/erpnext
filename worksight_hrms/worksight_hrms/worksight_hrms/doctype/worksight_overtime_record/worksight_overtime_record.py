from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, get_datetime

from worksight_hrms.worksight_hrms.services.attendance_processor import (
	get_employee_hourly_rate,
	resolve_employee_shift,
)
from worksight_hrms.worksight_hrms.services.calculator import (
	compute_overtime_amount,
	compute_overtime_metrics,
)


def _get_settings():
	return frappe.get_cached_doc("WorkSight Settings")


class WorkSightOvertimeRecord(Document):
	def _calculate_overtime_fields(self) -> None:
		settings = _get_settings()

		if not getattr(self, "shift", None) and getattr(self, "employee", None):
			self.shift = resolve_employee_shift(self.employee, getattr(self, "attendance_date", None))

		ordinary_mult = flt(getattr(settings, "overtime_multiplier", 1.5)) or 1.5
		holiday_mult = flt(getattr(settings, "holiday_overtime_multiplier", 2.0)) or 2.0
		is_holiday = bool(cint(getattr(self, "is_holiday", 0)))

		has_changed = getattr(self, "has_value_changed", None)
		holiday_changed = bool(has_changed("is_holiday")) if callable(has_changed) else False

		current_mult = flt(getattr(self, "multiplier", 0))
		if is_holiday:
			if not current_mult or current_mult == ordinary_mult or holiday_changed:
				self.multiplier = holiday_mult
		else:
			if not current_mult or holiday_changed:
				self.multiplier = ordinary_mult

		if flt(getattr(self, "hourly_rate", 0)) <= 0 and getattr(self, "employee", None):
			if getattr(settings, "overtime_rate_mode", None) == "Fixed Hourly Rate":
				self.hourly_rate = flt(getattr(settings, "fixed_overtime_hourly_rate", 0))
			else:
				self.hourly_rate = get_employee_hourly_rate(self.employee, settings)

		rounding = max(0, cint(getattr(settings, "overtime_rounding_minutes", 15)))
		ot_minutes = cint(getattr(self, "overtime_minutes", 0))
		ot_hours = flt(getattr(self, "overtime_hours", 0))

		if ot_minutes > 0:
			rounded_min = (ot_minutes // rounding) * rounding if rounding > 0 else ot_minutes
			self.overtime_minutes = rounded_min
			self.overtime_hours = round(rounded_min / 60.0, 2)
		elif ot_hours > 0:
			raw_min = round(ot_hours * 60)
			rounded_min = (raw_min // rounding) * rounding if rounding > 0 else raw_min
			self.overtime_minutes = rounded_min
			self.overtime_hours = round(rounded_min / 60.0, 2)
		elif (getattr(self, "shift_end_time", None) and getattr(self, "actual_out_time", None)) or flt(
			getattr(self, "working_hours", 0)
		) > 0:
			shift_end_dt = get_datetime(self.shift_end_time) if getattr(self, "shift_end_time", None) else None
			actual_out_dt = get_datetime(self.actual_out_time) if getattr(self, "actual_out_time", None) else None
			metrics = compute_overtime_metrics(
				shift_end_dt=shift_end_dt,
				actual_out_dt=actual_out_dt,
				working_hours=flt(getattr(self, "working_hours", 0)),
				standard_shift_hours=flt(getattr(settings, "standard_working_hours_per_day", 8.0)) or 8.0,
				threshold_minutes=cint(getattr(settings, "overtime_threshold_minutes", 30)),
				rounding_minutes=rounding,
				is_holiday=is_holiday,
			)
			self.overtime_minutes = metrics["overtime_minutes"]
			self.overtime_hours = metrics["overtime_hours"]

		self.overtime_amount = compute_overtime_amount(
			overtime_hours=flt(getattr(self, "overtime_hours", 0)),
			hourly_rate=flt(getattr(self, "hourly_rate", 0)),
			multiplier=flt(getattr(self, "multiplier", 0)),
		)

	def validate(self) -> None:
		if flt(getattr(self, "overtime_minutes", 0)) < 0:
			frappe.throw(_("Overtime Minutes cannot be negative."))
		if flt(getattr(self, "overtime_hours", 0)) < 0:
			frappe.throw(_("Overtime Hours cannot be negative."))
		if flt(getattr(self, "hourly_rate", 0)) < 0:
			frappe.throw(_("Hourly Rate cannot be negative."))
		if flt(getattr(self, "multiplier", 0)) < 0:
			frappe.throw(_("Multiplier cannot be negative."))
		if flt(getattr(self, "overtime_amount", 0)) < 0:
			frappe.throw(_("Overtime Amount cannot be negative."))
		self._calculate_overtime_fields()

	def before_submit(self) -> None:
		self._calculate_overtime_fields()
		if self.status not in ("Rejected", "Cancelled"):
			effective_shift = getattr(self, "shift", None) or resolve_employee_shift(
				self.employee, getattr(self, "attendance_date", None)
			)
			if not effective_shift:
				frappe.throw(
					_("Cannot submit Overtime Record: Employee {0} has no Shift Type configured.").format(
						self.employee
					)
				)
			if flt(getattr(self, "hourly_rate", 0)) <= 0:
				frappe.throw(
					_(
						"Cannot submit Overtime Record: Employee {0} has no active base salary or Hourly Rate configured."
					).format(self.employee)
				)
		if self.status == "Pending":
			self.status = "Approved"
