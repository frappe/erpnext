from __future__ import annotations

import importlib
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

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


class TestPluginSetup(unittest.TestCase):
	def test_after_install_creates_default_components_and_settings_idempotently(self):
		if HAS_REAL_FRAPPE:
			self.skipTest("Runs with standalone in-memory stub")

		db = install_frappe_stub()
		import frappe

		from worksight_hrms.worksight_hrms.install import after_install, initialize_defaults

		db.set_single("System Settings", {"time_zone": "Asia/Colombo"})
		db.insert_doc(
			frappe.get_doc(
				{
					"doctype": "Company",
					"name": "Hashnate",
					"company_name": "Hashnate",
					"abbr": "H",
				}
			)
		)

		after_install()

		self.assertTrue(db.exists("Salary Component", "Late Deduction"))
		self.assertTrue(db.exists("Salary Component", "Overtime"))
		self.assertEqual(db.tables["Salary Component"]["Late Deduction"]["type"], "Deduction")
		self.assertEqual(db.tables["Salary Component"]["Overtime"]["type"], "Earning")

		settings = db.singles["WorkSight Settings"]
		self.assertEqual(settings["enabled"], 1)
		self.assertEqual(settings["default_company"], "Hashnate")
		self.assertEqual(settings["default_timezone"], "Asia/Colombo")
		self.assertEqual(settings["late_salary_component"], "Late Deduction")
		self.assertEqual(settings["overtime_salary_component"], "Overtime")

		# Preserve user-customized values and remain idempotent on subsequent calls
		settings["default_timezone"] = "UTC"
		res = initialize_defaults()
		self.assertTrue(res["ok"])
		self.assertEqual(res["created_components"], [])
		self.assertEqual(res["updated_settings_fields"], [])
		self.assertEqual(db.singles["WorkSight Settings"]["default_timezone"], "UTC")

	def test_after_install_handles_abbr_collision(self):
		if HAS_REAL_FRAPPE:
			self.skipTest("Runs with standalone in-memory stub")

		db = install_frappe_stub()
		import frappe

		from worksight_hrms.worksight_hrms.install import after_install

		db.insert_doc(
			frappe.get_doc(
				{
					"doctype": "Salary Component",
					"name": "Existing Deduction",
					"salary_component": "Existing Deduction",
					"salary_component_abbr": "WSLD",
					"type": "Deduction",
				}
			)
		)

		after_install()
		late_comp = db.tables["Salary Component"]["Late Deduction"]
		self.assertEqual(late_comp["salary_component_abbr"], "WSLD1")

	def test_plugin_metadata_hooks_workspace_and_desk_js(self):
		if not HAS_REAL_FRAPPE:
			install_frappe_stub()

		self.assertTrue((REPO_ROOT / "pyproject.toml").is_file())
		self.assertTrue((REPO_ROOT / "LICENSE").is_file())

		pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
		for dep in (
			'frappe = ">=14.0.0-dev"',
			'erpnext = ">=14.0.0-dev"',
		):
			self.assertIn(dep, pyproject_text)
		self.assertNotIn("hrms =", pyproject_text)

		from worksight_hrms import hooks

		self.assertEqual(hooks.app_name, "worksight_hrms")
		self.assertIn("erpnext", hooks.required_apps)
		self.assertNotIn("hrms", hooks.required_apps)

		# Verify dotted hook targets resolve cleanly
		dotted_targets = [hooks.after_install, hooks.after_migrate]
		for events in hooks.doc_events.values():
			dotted_targets.extend(events.values())
		for items in hooks.scheduler_events.values():
			dotted_targets.extend(items)

		for dotted in dotted_targets:
			mod_path, attr = dotted.rsplit(".", 1)
			mod = importlib.import_module(mod_path)
			self.assertTrue(callable(getattr(mod, attr)), f"Missing callable hook target: {dotted}")

		# Verify Employee JS and WorkSight Settings JS exist and expose expected actions
		emp_js = REPO_ROOT / "worksight_hrms" / hooks.doctype_js["Employee"]
		self.assertTrue(emp_js.is_file())

		settings_json = json.loads(
			(
				REPO_ROOT
				/ "worksight_hrms"
				/ "worksight_hrms"
				/ "doctype"
				/ "worksight_settings"
				/ "worksight_settings.json"
			).read_text(encoding="utf-8")
		)
		away_field = next(f for f in settings_json["fields"] if f["fieldname"] == "away_after_minutes")
		self.assertEqual(away_field["default"], "1")

		settings_js = (
			REPO_ROOT
			/ "worksight_hrms"
			/ "worksight_hrms"
			/ "doctype"
			/ "worksight_settings"
			/ "worksight_settings.js"
		)
		js_text = settings_js.read_text(encoding="utf-8")
		for label in (
			"Sync All",
			"Sync Timesheets",
			"Register Live Webhook",
			"Test Webhook Delivery",
			"View Webhook Deliveries",
			"Live Office Presence",
			"Sync Payroll Inputs",
			"Initialize Default Components",
		):
			self.assertIn(label, js_text)

		# Verify Workspace JSON structure and card link counts
		ws_path = (
			REPO_ROOT
			/ "worksight_hrms"
			/ "worksight_hrms"
			/ "workspace"
			/ "worksight_hrms"
			/ "worksight_hrms.json"
		)
		ws = json.loads(ws_path.read_text(encoding="utf-8"))
		self.assertEqual(ws["doctype"], "Workspace")
		self.assertEqual(ws["module"], "WorkSight HRMS")
		self.assertEqual(ws["app"], "worksight_hrms")
		content_blocks = json.loads(ws["content"])
		self.assertGreaterEqual(len(content_blocks), 6)

		# Verify each Card Break link_count matches the following Link rows
		links = ws["links"]
		i = 0
		while i < len(links):
			row = links[i]
			if row["type"] == "Card Break":
				expected = row["link_count"]
				actual = 0
				j = i + 1
				while j < len(links) and links[j]["type"] == "Link":
					actual += 1
					j += 1
				self.assertEqual(actual, expected, f"Card '{row['label']}' link_count mismatch")
				i = j
			else:
				i += 1

	def test_company_after_insert_and_env_site_config_auto_plug(self):
		if HAS_REAL_FRAPPE:
			self.skipTest("Runs with standalone in-memory stub")

		db = install_frappe_stub()
		import frappe

		from worksight_hrms.worksight_hrms.install import (
			after_install,
			after_migrate,
			on_company_insert,
			verify_plugin_setup,
		)

		# Simulate fresh install BEFORE Setup Wizard creates any Company
		after_install()
		settings = db.singles["WorkSight Settings"]
		self.assertIsNone(settings.get("default_company"))

		# First Company created -> automatically bound to WorkSight Settings
		first_co = frappe.get_doc({"doctype": "Company", "name": "Acme Ltd", "company_name": "Acme Ltd"})
		db.insert_doc(first_co)
		on_company_insert(first_co)
		self.assertEqual(settings["default_company"], "Acme Ltd")

		# Second Company created -> does NOT overwrite existing default_company
		second_co = frappe.get_doc({"doctype": "Company", "name": "Beta Ltd", "company_name": "Beta Ltd"})
		db.insert_doc(second_co)
		on_company_insert(second_co)
		self.assertEqual(settings["default_company"], "Acme Ltd")

		# Env vars and site_config.json (frappe.conf) apply cleanly on migrate
		frappe.conf = {
			"worksight_api_key": "ws_live_conf_key",
			"worksight_default_timezone": "UTC",
		}
		try:
			with patch.dict(
				os.environ,
				{
					"WORKSIGHT_DEFAULT_COMPANY": "Beta Ltd",
					"WORKSIGHT_PUBLIC_WEBHOOK_URL": "https://erp.example.com/",
					"WORKSIGHT_WEBHOOK_SECRET": "whsec_env_secret",
					"WORKSIGHT_AWAY_AFTER_MINUTES": "5",
				},
				clear=False,
			):
				after_migrate()
		finally:
			frappe.conf = {}

		self.assertEqual(settings["default_company"], "Beta Ltd")
		self.assertEqual(settings["default_timezone"], "UTC")
		self.assertEqual(settings["api_key"], "ws_live_conf_key")
		self.assertEqual(settings["public_webhook_url"], "https://erp.example.com")
		self.assertEqual(settings["webhook_secret"], "whsec_env_secret")
		self.assertEqual(settings["away_after_minutes"], 5)

		# Verify readiness diagnostics
		db.insert_doc(frappe.get_doc({"doctype": "Workspace", "name": "WorkSight HRMS"}))
		status = verify_plugin_setup()
		self.assertTrue(status["ok"])
		self.assertTrue(status["salary_components_ready"])
		self.assertTrue(status["workspace_ready"])
		self.assertTrue(status["settings_ready"])
		self.assertTrue(status["ready_for_sync"])
		self.assertTrue(status["ready_for_webhook"])

	def test_auto_plug_scripts_and_env_template_exist(self):
		plug_script = REPO_ROOT / "scripts" / "plug_into_erpnext.sh"
		setup_script = REPO_ROOT / "scripts" / "setup_local_bench.sh"
		env_example = REPO_ROOT / ".env.example"
		gitignore = REPO_ROOT / ".gitignore"

		self.assertTrue(plug_script.is_file())
		self.assertTrue(setup_script.is_file())
		self.assertTrue(env_example.is_file())

		plug_text = plug_script.read_text(encoding="utf-8")
		for token in (
			"install-app worksight_hrms",
			"migrate",
			"enable-scheduler",
			"verify_plugin_setup",
			"version-16",
		):
			self.assertIn(token, plug_text)

		self.assertIn(
			'"$MODE" == "app-only" || "$MODE" == "plugin"', setup_script.read_text(encoding="utf-8")
		)
		self.assertIn("WORKSIGHT_API_KEY=", env_example.read_text(encoding="utf-8"))
		self.assertIn(".env", gitignore.read_text(encoding="utf-8"))


if __name__ == "__main__":
	unittest.main()
