from __future__ import annotations

from urllib.parse import urlparse

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

try:
	from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover - Python < 3.9 fallback
	ZoneInfo = None
	ZoneInfoNotFoundError = Exception

EMPLOYEE_MATCH_FIELD_MAP = {
	"Attendance Device ID": "attendance_device_id",
	"Employee ID": "name",
	"Employee Number": "employee_number",
	"attendance_device_id": "attendance_device_id",
	"name": "name",
	"employee_number": "employee_number",
}


def resolve_employee_match_field(raw_value: str | None) -> str:
	"""Map human-readable or internal Employee Match Field setting to Employee fieldname."""
	val = (raw_value or "").strip()
	return EMPLOYEE_MATCH_FIELD_MAP.get(val, "attendance_device_id")


def _validate_iana_timezone(tz_name: str) -> None:
	if any(ch.isspace() for ch in tz_name):
		frappe.throw(_("Invalid IANA timezone: {0}.").format(tz_name))
	if ZoneInfo is not None:
		try:
			ZoneInfo(tz_name)
			return
		except (ZoneInfoNotFoundError, KeyError, ValueError):
			frappe.throw(_("Invalid IANA timezone: {0}.").format(tz_name))
	try:
		import pytz

		pytz.timezone(tz_name)
	except Exception:
		frappe.throw(_("Invalid IANA timezone: {0}.").format(tz_name))


def _validate_https_url(url: str, label: str) -> None:
	if any(ch.isspace() for ch in url):
		frappe.throw(_("{0} must be a valid HTTPS URL without spaces.").format(label))
	parsed = urlparse(url)
	if parsed.scheme.lower() != "https" or not parsed.netloc:
		frappe.throw(_("{0} must be a valid HTTPS URL starting with https://.").format(label))


class WorkSightSettings(Document):
	def validate(self) -> None:
		if self.timestamp_tolerance_seconds is not None and self.timestamp_tolerance_seconds < 0:
			frappe.throw(_("Timestamp Tolerance (Seconds) cannot be negative."))
		if self.deduplication_window_seconds is not None and self.deduplication_window_seconds < 0:
			frappe.throw(_("Deduplication Window (Seconds) cannot be negative."))
		if self.standard_working_days_per_month is not None and self.standard_working_days_per_month <= 0:
			frappe.throw(_("Standard Working Days Per Month must be greater than zero."))
		if self.standard_working_hours_per_day is not None and self.standard_working_hours_per_day <= 0:
			frappe.throw(_("Standard Working Hours Per Day must be greater than zero."))
		if self.overtime_threshold_minutes is not None and self.overtime_threshold_minutes < 0:
			frappe.throw(_("Overtime Threshold (Minutes) cannot be negative."))
		if self.overtime_rounding_minutes is not None and self.overtime_rounding_minutes < 0:
			frappe.throw(_("Overtime Rounding Interval (Minutes) cannot be negative."))
		if self.late_grace_minutes is not None and self.late_grace_minutes < 0:
			frappe.throw(_("Default Grace Minutes cannot be negative."))
		if self.away_after_minutes in (None, "") or not (1 <= cint(self.away_after_minutes) <= 120):
			frappe.throw(_("Away Threshold (Minutes) must be between 1 and 120."))

		for fieldname, label in (
			("late_hourly_multiplier", "Late Hourly Multiplier"),
			("overtime_multiplier", "Overtime Multiplier"),
			("holiday_overtime_multiplier", "Holiday Overtime Multiplier"),
		):
			val = getattr(self, fieldname, None)
			if val is not None and flt(val) <= 0:
				frappe.throw(_("{0} must be greater than zero.").format(label))

		for fieldname, label in (
			("late_rate_per_minute", "Late Rate Per Minute"),
			("late_rate_per_hour", "Late Rate Per Hour"),
			("late_fixed_amount", "Late Fixed Deduction Amount"),
			("fixed_overtime_hourly_rate", "Fixed Overtime Hourly Rate"),
		):
			val = getattr(self, fieldname, None)
			if val is not None and flt(val) < 0:
				frappe.throw(_("{0} cannot be negative.").format(label))

		tz_name = (self.default_timezone or "").strip()
		if tz_name:
			_validate_iana_timezone(tz_name)
			self.default_timezone = tz_name

		webhook_url = (getattr(self, "public_webhook_url", None) or "").strip()
		if webhook_url:
			_validate_https_url(webhook_url, _("Public Webhook URL"))
			self.public_webhook_url = webhook_url

		api_url = (getattr(self, "api_base_url", None) or "").strip()
		if api_url:
			_validate_https_url(api_url, _("WorkSight API Base URL"))
			self.api_base_url = api_url

		raw_key = (self.api_key or "").strip()
		if raw_key and set(raw_key) != {"*"}:
			if any(ch.isspace() for ch in raw_key) or not raw_key.startswith("ws_live_"):
				frappe.throw(
					_("Invalid WorkSight API Key. Keys must start with 'ws_live_' and contain no spaces or newlines.")
				)
