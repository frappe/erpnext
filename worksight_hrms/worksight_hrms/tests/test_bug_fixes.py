from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
	sys.path.insert(0, str(REPO_ROOT))

from worksight_hrms.tests.frappe_stub import install_frappe_stub


def _make_settings_doc(overrides: dict | None = None):
	from worksight_hrms.worksight_hrms.doctype.worksight_settings.worksight_settings import WorkSightSettings

	doc = WorkSightSettings()
	defaults = {
		"doctype": "WorkSight Settings",
		"name": "WorkSight Settings",
		"timestamp_tolerance_seconds": 300,
		"deduplication_window_seconds": 30,
		"standard_working_days_per_month": 26,
		"standard_working_hours_per_day": 8.0,
		"overtime_threshold_minutes": 30,
		"overtime_rounding_minutes": 15,
		"late_grace_minutes": 15,
		"away_after_minutes": 1,
		"late_hourly_multiplier": 1.0,
		"overtime_multiplier": 1.5,
		"holiday_overtime_multiplier": 2.0,
		"late_rate_per_minute": 0.0,
		"late_rate_per_hour": 0.0,
		"late_fixed_amount": 0.0,
		"fixed_overtime_hourly_rate": 0.0,
		"default_timezone": "Asia/Colombo",
		"public_webhook_url": "https://erp.example.com/api/method/worksight",
		"api_base_url": "https://api.work-sight.com",
		"api_key": "",
		"employee_match_field": "Attendance Device ID",
	}
	defaults.update(overrides or {})
	for key, val in defaults.items():
		setattr(doc, key, val)
	return doc


class TestBugFixes(unittest.TestCase):
	def setUp(self):
		self.db = install_frappe_stub()
		self.frappe = sys.modules["frappe"]
		self.db.set_single(
			"WorkSight Settings",
			{
				"standard_working_days_per_month": 26,
				"standard_working_hours_per_day": 8.0,
				"overtime_threshold_minutes": 30,
				"overtime_rounding_minutes": 15,
				"overtime_multiplier": 1.5,
				"holiday_overtime_multiplier": 2.0,
				"late_grace_minutes": 15,
				"late_deduction_mode": "Hourly Rate",
				"late_hourly_multiplier": 1.0,
				"employee_match_field": "Attendance Device ID",
				"default_timezone": "UTC",
			},
		)

	def test_bug_003_employee_match_field_mapping(self):
		from worksight_hrms.worksight_hrms.doctype.worksight_settings.worksight_settings import (
			resolve_employee_match_field,
		)

		self.assertEqual(resolve_employee_match_field("Attendance Device ID"), "attendance_device_id")
		self.assertEqual(resolve_employee_match_field("Employee ID"), "name")
		self.assertEqual(resolve_employee_match_field("Employee Number"), "employee_number")
		self.assertEqual(resolve_employee_match_field("name"), "name")
		self.assertEqual(resolve_employee_match_field(None), "attendance_device_id")

	def test_bug_004_away_threshold_validation(self):
		for bad_value in (None, "", 0, -5, 121):
			doc = _make_settings_doc({"away_after_minutes": bad_value})
			with self.assertRaises(self.frappe.ValidationError, msg=f"Expected failure for {bad_value!r}"):
				doc.validate()

		valid = _make_settings_doc({"away_after_minutes": 5})
		valid.validate()

	def test_bug_005_negative_multipliers_rejected(self):
		for field in ("late_hourly_multiplier", "overtime_multiplier", "holiday_overtime_multiplier"):
			for bad in (-1.0, 0.0):
				doc = _make_settings_doc({field: bad})
				with self.assertRaises(self.frappe.ValidationError, msg=f"{field}={bad}"):
					doc.validate()

	def test_bug_006_timezone_and_https_url_validation(self):
		bad_tz = _make_settings_doc({"default_timezone": "Invalid/Zone"})
		with self.assertRaises(self.frappe.ValidationError):
			bad_tz.validate()

		for bad_url in ("not-a-url", "http://example.com/webhook", "ftp://example.com/hook", "https://bad url.com"):
			doc = _make_settings_doc({"public_webhook_url": bad_url})
			with self.assertRaises(self.frappe.ValidationError, msg=f"url={bad_url}"):
				doc.validate()

		valid = _make_settings_doc(
			{
				"default_timezone": "Asia/Colombo",
				"public_webhook_url": "https://erp.example.com/hook",
			}
		)
		valid.validate()

	def test_bug_007_overtime_record_calculations_and_submit_guards(self):
		from worksight_hrms.worksight_hrms.doctype.worksight_overtime_record.worksight_overtime_record import (
			WorkSightOvertimeRecord,
		)

		emp = self.frappe.get_doc(
			{
				"doctype": "Employee",
				"name": "EMP-0001",
				"employee_name": "Alice",
				"company": "Test Co",
				"default_shift": "Day Shift",
			}
		)
		self.db.insert_doc(emp)
		ssa1 = self.frappe.get_doc(
			{
				"doctype": "Salary Structure Assignment",
				"name": "SSA-0001",
				"employee": "EMP-0001",
				"from_date": "2026-01-01",
				"base": 208000,  # 208000 / (26 * 8) = 1000/hr
				"docstatus": 1,
			}
		)
		self.db.insert_doc(ssa1)

		ot = WorkSightOvertimeRecord()
		ot.doctype = "WorkSight Overtime Record"
		ot.employee = "EMP-0001"
		ot.attendance_date = "2026-12-01"
		ot.overtime_minutes = 50  # rounds down to 45 mins = 0.75 hrs
		ot.is_holiday = 0
		ot.status = "Pending"
		ot.validate()

		self.assertEqual(ot.shift, "Day Shift")
		self.assertEqual(ot.overtime_minutes, 45)
		self.assertEqual(ot.overtime_hours, 0.75)
		self.assertEqual(ot.hourly_rate, 1000.0)
		self.assertEqual(ot.multiplier, 1.5)
		self.assertEqual(ot.overtime_amount, 1125.0)

		# Switching to holiday updates multiplier & amount and submit approves Pending -> Approved
		ot.is_holiday = 1
		ot.before_submit()
		self.assertEqual(ot.multiplier, 2.0)
		self.assertEqual(ot.overtime_amount, 1500.0)
		self.assertEqual(ot.status, "Approved")

		# Missing shift/salary blocks submit unless Rejected/Cancelled
		emp_no_cfg = self.frappe.get_doc(
			{
				"doctype": "Employee",
				"name": "EMP-NO-CFG",
				"employee_name": "Bob",
				"company": "Test Co",
			}
		)
		self.db.insert_doc(emp_no_cfg)

		blocked = WorkSightOvertimeRecord()
		blocked.doctype = "WorkSight Overtime Record"
		blocked.employee = "EMP-NO-CFG"
		blocked.attendance_date = "2026-12-01"
		blocked.overtime_minutes = 30
		blocked.status = "Pending"
		with self.assertRaises(self.frappe.ValidationError):
			blocked.before_submit()

		rejected = WorkSightOvertimeRecord()
		rejected.doctype = "WorkSight Overtime Record"
		rejected.employee = "EMP-NO-CFG"
		rejected.attendance_date = "2026-12-01"
		rejected.overtime_minutes = 30
		rejected.status = "Rejected"
		rejected.before_submit()

	def test_bug_008_late_record_rate_and_deduction(self):
		from worksight_hrms.worksight_hrms.doctype.worksight_late_record.worksight_late_record import (
			WorkSightLateRecord,
		)

		emp = self.frappe.get_doc(
			{
				"doctype": "Employee",
				"name": "EMP-0002",
				"employee_name": "Cara",
				"company": "Test Co",
				"default_shift": "Day Shift",
			}
		)
		self.db.insert_doc(emp)
		ssa2 = self.frappe.get_doc(
			{
				"doctype": "Salary Structure Assignment",
				"name": "SSA-0002",
				"employee": "EMP-0002",
				"from_date": "2026-01-01",
				"base": 124800,  # 124800 / (26 * 8) = 600/hr
				"docstatus": 1,
			}
		)
		self.db.insert_doc(ssa2)

		late = WorkSightLateRecord()
		late.doctype = "WorkSight Late Record"
		late.employee = "EMP-0002"
		late.attendance_date = "2026-12-01"
		late.late_minutes = 45
		late.grace_minutes = 15
		late.status = "Pending"
		late.validate()

		self.assertEqual(late.shift, "Day Shift")
		self.assertEqual(late.billable_late_minutes, 30)
		self.assertEqual(late.hourly_rate, 600.0)
		self.assertEqual(late.deduction_amount, 300.0)

		late.before_submit()
		self.assertEqual(late.status, "Approved")

	def test_bug_009_daily_timesheet_validation_and_sync_reconciliation(self):
		from worksight_hrms.worksight_hrms.doctype.worksight_daily_timesheet.worksight_daily_timesheet import (
			WorkSightDailyTimesheet,
		)
		from worksight_hrms.worksight_hrms.services.worksight_client import (
			WorkSightAPIError,
			sync_timesheets_from_worksight,
		)

		bad_ts = WorkSightDailyTimesheet()
		bad_ts.doctype = "WorkSight Daily Timesheet"
		bad_ts.inside_minutes = 120
		bad_ts.away_minutes = 0
		bad_ts.span_minutes = 100
		with self.assertRaises(self.frappe.ValidationError):
			bad_ts.validate()

		bad_sum = WorkSightDailyTimesheet()
		bad_sum.doctype = "WorkSight Daily Timesheet"
		bad_sum.inside_minutes = 60
		bad_sum.away_minutes = 50
		bad_sum.span_minutes = 100
		with self.assertRaises(self.frappe.ValidationError):
			bad_sum.validate()

		bad_order = WorkSightDailyTimesheet()
		bad_order.doctype = "WorkSight Daily Timesheet"
		bad_order.check_in = "2026-12-01 09:00:00"
		bad_order.last_seen = "2026-12-01 08:30:00"
		bad_order.inside_minutes = 0
		bad_order.away_minutes = 0
		bad_order.span_minutes = 0
		with self.assertRaises(self.frappe.ValidationError):
			bad_order.validate()

		emp = self.frappe.get_doc(
			{
				"doctype": "Employee",
				"name": "EMP-0003",
				"employee_name": "Dan",
				"company": "Test Co",
				"attendance_device_id": "WS-003",
			}
		)
		self.db.insert_doc(emp)

		class _MockClient:
			def list_timesheets(self, from_date=None, to_date=None, **kwargs):
				return [
					{
						"employeeCode": "WS-003",
						"scheduledMinutesPerDay": 480,
						"days": [
							{
								"date": "2026-12-01",
								"checkIn": "2026-12-01T08:00:00Z",
								"lastSeen": "2026-12-01T09:00:00Z",
								"insideMinutes": 62,
								"awayMinutes": 5,
								"timesAway": 1,
								"spanMinutes": 60,
								"lateByMinutes": 0,
								"present": True,
								"measured": True,
							}
						],
					}
				]

		sync_timesheets_from_worksight(
			from_date="2026-12-01",
			to_date="2026-12-01",
			client=_MockClient(),
		)
		saved = next(iter(self.db.tables["WorkSight Daily Timesheet"].values()))
		self.assertEqual(saved["span_minutes"], 60)
		self.assertEqual(saved["inside_minutes"], 60)
		self.assertEqual(saved["away_minutes"], 0)

		class _BadDurationClient:
			def list_timesheets(self, from_date=None, to_date=None, **kwargs):
				return [
					{
						"employeeCode": "WS-003",
						"scheduledMinutesPerDay": 480,
						"days": [
							{
								"date": "2026-12-02",
								"checkIn": "2026-12-02T09:00:00Z",
								"lastSeen": "2026-12-02T08:00:00Z",
								"insideMinutes": -5,
								"awayMinutes": 0,
								"spanMinutes": 0,
							}
						],
					}
				]

		with self.assertRaises(WorkSightAPIError):
			sync_timesheets_from_worksight(
				from_date="2026-12-02",
				to_date="2026-12-02",
				client=_BadDurationClient(),
			)


if __name__ == "__main__":
	unittest.main()
