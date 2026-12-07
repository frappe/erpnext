from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
	sys.path.insert(0, str(REPO_ROOT))

try:
	import frappe  # noqa: F401

	HAS_REAL_FRAPPE = True
except ImportError:
	HAS_REAL_FRAPPE = False

if not HAS_REAL_FRAPPE:
	from worksight_hrms.tests.frappe_stub import install_frappe_stub


class TestLocalSnapshot(unittest.TestCase):
	def test_bundled_snapshot_is_sanitized_and_complete(self):
		snapshot_path = REPO_ROOT / "local_test_data" / "erpnext_worksight_snapshot.json"
		if not snapshot_path.exists():
			self.skipTest("Bundled local_test_data snapshot is not present in standalone repository")

		raw_text = snapshot_path.read_text(encoding="utf-8")
		self.assertIsNone(re.search(r"(?:ws_live_|whsec_)[A-Za-z0-9_-]{8,}", raw_text))

		data = json.loads(raw_text)
		self.assertEqual(data["source_company"], "Hashnate")
		self.assertGreaterEqual(len(data["employee"]), 12)
		self.assertGreaterEqual(len(data["employee_checkin"]), 60)
		self.assertGreaterEqual(len(data["attendance"]), 40)
		self.assertGreaterEqual(len(data["worksight_daily_timesheet"]), 60)
		self.assertGreaterEqual(len(data["worksight_late_record"]), 14)
		self.assertGreaterEqual(len(data["additional_salary"]), 4)
		self.assertGreaterEqual(len(data["payroll_entry"]), 3)
		self.assertGreaterEqual(len(data["salary_slip"]), 3)
		self.assertEqual(data["worksight_settings"]["enable_api_polling_sync"], 0)
		self.assertNotIn("api_key", data["worksight_settings"])
		self.assertNotIn("webhook_secret", data["worksight_settings"])

	def test_import_snapshot_is_idempotent_and_configures_local_secret(self):
		if HAS_REAL_FRAPPE:
			self.skipTest("Runs with standalone in-memory stub")

		db = install_frappe_stub()
		db.set_single("WorkSight Settings", {"enabled": 1})
		db.insert_doc(
			__import__("frappe").get_doc(
				{
					"doctype": "Department",
					"name": "All Departments",
					"is_group": 1,
				}
			)
		)

		from worksight_hrms.worksight_hrms.services.local_snapshot import (
			configure_local_test_defaults,
			import_snapshot,
		)

		bundled_snapshot = REPO_ROOT / "local_test_data" / "erpnext_worksight_snapshot.json"
		if bundled_snapshot.exists():
			res1 = import_snapshot()
			self.assertTrue(res1["ok"])
			self.assertEqual(res1["company"], "Hashnate")
			self.assertGreaterEqual(len(db.tables.get("Employee", {})), 12)
			self.assertGreaterEqual(len(db.tables.get("Attendance", {})), 40)
			self.assertGreaterEqual(len(db.tables.get("Salary Slip", {})), 3)

			res2 = import_snapshot()
			self.assertEqual(res2["stats"]["Employee"]["created"], 0)
			self.assertGreaterEqual(res2["stats"]["Employee"]["skipped"], 12)
		else:
			sample_snapshot = {
				"source_company": "Hashnate",
				"source_company_abbr": "H",
				"company": [
					{
						"name": "Hashnate",
						"company_name": "Hashnate",
						"abbr": "H",
						"default_currency": "LKR",
					}
				],
				"employee": [
					{
						"name": "HR-EMP-00001",
						"employee_name": "Sample Employee",
						"company": "Hashnate",
						"status": "Active",
						"attendance_device_id": "WS-1001",
					}
				],
				"worksight_settings": {
					"default_timezone": "Asia/Colombo",
					"enable_api_polling_sync": 1,
				},
			}
			with tempfile.TemporaryDirectory() as tmpdir:
				tmp_path = Path(tmpdir) / "snapshot.json"
				tmp_path.write_text(json.dumps(sample_snapshot), encoding="utf-8")
				res1 = import_snapshot(snapshot_path=str(tmp_path))
				self.assertTrue(res1["ok"])
				self.assertEqual(res1["company"], "Hashnate")
				self.assertEqual(res1["stats"]["Employee"]["created"], 1)

				res2 = import_snapshot(snapshot_path=str(tmp_path))
				self.assertEqual(res2["stats"]["Employee"]["created"], 0)
				self.assertEqual(res2["stats"]["Employee"]["skipped"], 1)

		settings = db.singles["WorkSight Settings"]
		self.assertEqual(settings["enabled"], 1)
		self.assertEqual(settings["enable_api_polling_sync"], 0)
		self.assertEqual(settings["webhook_secret"], "worksight-local-test-secret")
		self.assertEqual(settings["api_key"], "")

		cfg = configure_local_test_defaults(webhook_secret="custom-local-secret")
		self.assertTrue(cfg["ok"])
		self.assertEqual(db.singles["WorkSight Settings"]["webhook_secret"], "custom-local-secret")


if __name__ == "__main__":
	unittest.main()
