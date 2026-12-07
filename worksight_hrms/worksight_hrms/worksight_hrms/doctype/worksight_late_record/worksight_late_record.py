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
	compute_late_deduction,
	compute_late_metrics,
)


def _get_settings():
	return frappe.get_cached_doc("WorkSight Settings")


class WorkSightLateRecord(Document):
	def _calculate_late_fields(self) -> None:
		settings = _get_settings()

		if not getattr(self, "shift", None) and getattr(self, "employee", None):
			self.shift = resolve_employee_shift(self.employee, getattr(self, "attendance_date", None))

		if (
			cint(getattr(self, "billable_late_minutes", 0)) <= 0
			and getattr(self, "shift_start_time", None)
			and getattr(self, "actual_in_time", None)
		):
			metrics = compute_late_metrics(
				get_datetime(self.shift_start_time),
				get_datetime(self.actual_in_time),
				grace_minutes=cint(getattr(self, "grace_minutes", 0)),
			)
			if cint(getattr(self, "late_minutes", 0)) <= 0:
				self.late_minutes = metrics["late_minutes"]
			self.billable_late_minutes = metrics["billable_late_minutes"]
		elif cint(getattr(self, "billable_late_minutes", 0)) <= 0 and cint(getattr(self, "late_minutes", 0)) > 0:
			grace = max(0, cint(getattr(self, "grace_minutes", 0)))
			self.billable_late_minutes = max(0, cint(self.late_minutes) - grace)

		if flt(getattr(self, "hourly_rate", 0)) <= 0 and getattr(self, "employee", None):
			self.hourly_rate = get_employee_hourly_rate(self.employee, settings)

		mode = getattr(settings, "late_deduction_mode", None) or "Hourly Rate"
		self.deduction_amount = compute_late_deduction(
			billable_late_minutes=cint(getattr(self, "billable_late_minutes", 0)),
			mode=mode,
			hourly_rate=flt(getattr(self, "hourly_rate", 0)),
			rate_per_minute=flt(getattr(settings, "late_rate_per_minute", 0)),
			rate_per_hour=flt(getattr(settings, "late_rate_per_hour", 0)),
			fixed_amount=flt(getattr(settings, "late_fixed_amount", 0)),
			hourly_multiplier=flt(getattr(settings, "late_hourly_multiplier", 1.0)) or 1.0,
		)

	def validate(self) -> None:
		if flt(getattr(self, "late_minutes", 0)) < 0:
			frappe.throw(_("Late Minutes cannot be negative."))
		if flt(getattr(self, "billable_late_minutes", 0)) < 0:
			frappe.throw(_("Billable Late Minutes cannot be negative."))
		if flt(getattr(self, "hourly_rate", 0)) < 0:
			frappe.throw(_("Hourly Rate cannot be negative."))
		if flt(getattr(self, "deduction_amount", 0)) < 0:
			frappe.throw(_("Deduction Amount cannot be negative."))
		self._calculate_late_fields()

	def before_submit(self) -> None:
		if self.status not in ("Waived", "Cancelled"):
			self._calculate_late_fields()
		if self.status == "Pending":
			self.status = "Approved"
