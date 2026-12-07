from __future__ import annotations

import os
from typing import Any

import frappe
from frappe.utils import cint

_DEFAULT_COMPONENTS: tuple[tuple[str, str, str], ...] = (
	("Late Deduction", "Deduction", "WSLD"),
	("Overtime", "Earning", "WSOT"),
)

_PASSWORD_FIELDS = {"api_key", "webhook_secret", "bearer_token"}

# (env_var, site_config_key, settings_fieldname, kind)
_CONFIG_OVERRIDES: tuple[tuple[str, str, str, str], ...] = (
	("WORKSIGHT_ENABLED", "worksight_enabled", "enabled", "int"),
	("WORKSIGHT_API_BASE_URL", "worksight_api_base_url", "api_base_url", "url"),
	("WORKSIGHT_API_KEY", "worksight_api_key", "api_key", "str"),
	("WORKSIGHT_DEFAULT_COMPANY", "worksight_default_company", "default_company", "company"),
	("WORKSIGHT_DEFAULT_TIMEZONE", "worksight_default_timezone", "default_timezone", "str"),
	("WORKSIGHT_AWAY_AFTER_MINUTES", "worksight_away_after_minutes", "away_after_minutes", "away"),
	("WORKSIGHT_PUBLIC_WEBHOOK_URL", "worksight_public_webhook_url", "public_webhook_url", "url"),
	("WORKSIGHT_WEBHOOK_SECRET", "worksight_webhook_secret", "webhook_secret", "str"),
	("WORKSIGHT_BEARER_TOKEN", "worksight_bearer_token", "bearer_token", "str"),
	(
		"WORKSIGHT_ENABLE_API_POLLING_SYNC",
		"worksight_enable_api_polling_sync",
		"enable_api_polling_sync",
		"int",
	),
	(
		"WORKSIGHT_AUTO_CREATE_MISSING_EMPLOYEES",
		"worksight_auto_create_missing_employees",
		"auto_create_missing_employees",
		"int",
	),
	(
		"WORKSIGHT_USE_TIMESHEETS_FOR_PAYROLL_HOURS",
		"worksight_use_timesheets_for_payroll_hours",
		"use_timesheets_for_payroll_hours",
		"int",
	),
)


def _pick_free_abbr(preferred: str) -> str:
	if not frappe.db.exists("Salary Component", {"salary_component_abbr": preferred}):
		return preferred
	for idx in range(1, 10):
		candidate = f"{preferred}{idx}"
		if not frappe.db.exists("Salary Component", {"salary_component_abbr": candidate}):
			return candidate
	return preferred


def _ensure_salary_component(name: str, component_type: str, abbr: str) -> bool:
	"""Create a Salary Component if missing. Returns True when created."""
	if hasattr(frappe.db, "table_exists") and not frappe.db.table_exists("Salary Component"):
		return False
	if frappe.db.exists("Salary Component", name):
		return False

	doc = frappe.get_doc(
		{
			"doctype": "Salary Component",
			"name": name,
			"salary_component": name,
			"salary_component_abbr": _pick_free_abbr(abbr),
			"type": component_type,
			"depends_on_payment_days": 0,
		}
	)
	doc.flags.name_set = True
	doc.insert(ignore_permissions=True)
	return True


def _resolve_default_company() -> str | None:
	defaults_mod = getattr(frappe, "defaults", None)
	if defaults_mod and hasattr(defaults_mod, "get_global_default"):
		company = defaults_mod.get_global_default("company")
		if company and frappe.db.exists("Company", company):
			return company

	companies = frappe.db.get_all("Company", pluck="name", limit=1)
	return companies[0] if companies else None


def _resolve_default_timezone() -> str:
	tz = frappe.db.get_single_value("System Settings", "time_zone")
	return str(tz).strip() if tz else "Asia/Colombo"


def _read_override_value(env_key: str, conf_key: str) -> Any:
	env_val = os.environ.get(env_key)
	if env_val is not None and env_val.strip() != "":
		return env_val.strip()
	conf = getattr(frappe, "conf", None)
	if isinstance(conf, dict):
		conf_val = conf.get(conf_key)
		if conf_val is not None and str(conf_val).strip() != "":
			return conf_val
	return None


def _coerce_override(raw: Any, kind: str) -> Any:
	if kind == "int":
		if isinstance(raw, str):
			low = raw.strip().lower()
			if low in ("true", "yes", "on"):
				return 1
			if low in ("false", "no", "off"):
				return 0
		return 1 if cint(raw) else 0
	if kind == "away":
		return max(1, min(120, cint(raw) or 1))
	text = str(raw).strip()
	if kind == "url":
		return text.rstrip("/")
	if kind == "company":
		return text if frappe.db.exists("Company", text) else None
	return text


def _apply_env_and_site_config(settings) -> list[str]:
	"""Apply optional WORKSIGHT_* env vars or site_config.json overrides to WorkSight Settings."""
	updated: list[str] = []
	for env_key, conf_key, fieldname, kind in _CONFIG_OVERRIDES:
		raw = _read_override_value(env_key, conf_key)
		if raw is None:
			continue
		val = _coerce_override(raw, kind)
		if val is None or val == "":
			continue

		if fieldname in _PASSWORD_FIELDS:
			current = (
				settings.get_password(fieldname, raise_exception=False)
				if getattr(settings, fieldname, None)
				else ""
			)
		else:
			current = getattr(settings, fieldname, None)

		if current != val:
			settings.set(fieldname, val)
			updated.append(fieldname)
	return updated


def _setup_defaults() -> dict[str, Any]:
	created_components: list[str] = []
	for name, component_type, abbr in _DEFAULT_COMPONENTS:
		if _ensure_salary_component(name, component_type, abbr):
			created_components.append(name)

	settings = frappe.get_single("WorkSight Settings")
	updated_fields = _apply_env_and_site_config(settings)

	if settings.enabled is None:
		settings.enabled = 1
		updated_fields.append("enabled")

	if not settings.default_timezone:
		settings.default_timezone = _resolve_default_timezone()
		updated_fields.append("default_timezone")

	if not settings.default_company:
		default_company = _resolve_default_company()
		if default_company:
			settings.default_company = default_company
			updated_fields.append("default_company")

	if not settings.late_salary_component and frappe.db.exists("Salary Component", "Late Deduction"):
		settings.late_salary_component = "Late Deduction"
		updated_fields.append("late_salary_component")

	if not settings.overtime_salary_component and frappe.db.exists("Salary Component", "Overtime"):
		settings.overtime_salary_component = "Overtime"
		updated_fields.append("overtime_salary_component")

	if updated_fields:
		settings.save(ignore_permissions=True)

	return {
		"ok": True,
		"created_components": created_components,
		"updated_settings_fields": updated_fields,
		"default_company": settings.default_company,
		"default_timezone": settings.default_timezone,
		"enabled": cint(settings.enabled),
	}


def after_install() -> None:
	"""Frappe after_install hook: initialize default Salary Components and WorkSight Settings."""
	_setup_defaults()


def _migrate_legacy_data() -> None:
	"""Migrate legacy WorkSight Settings match field labels and reconcile rounded Daily Timesheet spans."""
	try:
		if frappe.db.exists("DocType", "WorkSight Settings") or frappe.db.exists("WorkSight Settings"):
			label_map = {
				"attendance_device_id": "Attendance Device ID",
				"name": "Employee ID",
				"employee_number": "Employee Number",
			}
			current = frappe.db.get_single_value("WorkSight Settings", "employee_match_field")
			if current in label_map:
				frappe.db.set_single_value("WorkSight Settings", "employee_match_field", label_map[current])
	except Exception:
		pass

	try:
		if frappe.db.table_exists("WorkSight Daily Timesheet"):
			rows = frappe.db.get_all(
				"WorkSight Daily Timesheet",
				fields=["name", "inside_minutes", "away_minutes", "span_minutes"],
			)
			for row in rows:
				span_min = max(0, cint(row.get("span_minutes")))
				inside_min = max(0, cint(row.get("inside_minutes")))
				away_min = max(0, cint(row.get("away_minutes")))
				new_inside = min(inside_min, span_min)
				new_away = min(away_min, max(0, span_min - new_inside))
				if new_inside != inside_min or new_away != away_min:
					frappe.db.set_value(
						"WorkSight Daily Timesheet",
						row["name"],
						{
							"inside_minutes": new_inside,
							"inside_hours": round(new_inside / 60.0, 2),
							"away_minutes": new_away,
						},
						update_modified=False,
					)
	except Exception:
		pass


def after_migrate() -> None:
	"""Frappe after_migrate hook: keep defaults and env/site_config overrides plugged in."""
	_setup_defaults()
	_migrate_legacy_data()


def on_company_insert(doc, method=None) -> None:
	"""Automatically bind default_company when the first Company is created on a new ERPNext site."""
	if getattr(frappe.flags, "in_import", False):
		return
	settings = frappe.get_single("WorkSight Settings")
	changed = False
	if not getattr(settings, "default_company", None):
		settings.default_company = doc.name
		changed = True
	if not getattr(settings, "default_timezone", None):
		settings.default_timezone = _resolve_default_timezone()
		changed = True
	if changed:
		settings.save(ignore_permissions=True)


@frappe.whitelist()
def initialize_defaults() -> dict[str, Any]:
	"""Idempotently create default Salary Components and populate empty WorkSight Settings defaults."""
	frappe.only_for(("System Manager", "HR Manager"))
	return _setup_defaults()


@frappe.whitelist()
def verify_plugin_setup() -> dict[str, Any]:
	"""Return plugin installation and configuration readiness diagnostics."""
	frappe.only_for(("System Manager", "HR Manager"))
	settings = frappe.get_single("WorkSight Settings")

	has_api_key = bool(
		settings.get_password("api_key", raise_exception=False)
		if getattr(settings, "api_key", None)
		else False
	)
	has_webhook_secret = bool(
		settings.get_password("webhook_secret", raise_exception=False)
		if getattr(settings, "webhook_secret", None)
		else False
	)
	has_bearer_token = bool(
		settings.get_password("bearer_token", raise_exception=False)
		if getattr(settings, "bearer_token", None)
		else False
	)

	late_comp_exists = bool(frappe.db.exists("Salary Component", "Late Deduction"))
	ot_comp_exists = bool(frappe.db.exists("Salary Component", "Overtime"))
	workspace_ready = bool(frappe.db.exists("Workspace", "WorkSight HRMS"))

	installed_apps = list(frappe.get_installed_apps()) if hasattr(frappe, "get_installed_apps") else None
	required_apps_ok = (
		True if installed_apps is None else ("erpnext" in installed_apps and "hrms" in installed_apps)
	)

	salary_components_ready = late_comp_exists and ot_comp_exists
	settings_ready = bool(
		cint(settings.enabled)
		and getattr(settings, "default_company", None)
		and getattr(settings, "default_timezone", None)
		and getattr(settings, "late_salary_component", None)
		and getattr(settings, "overtime_salary_component", None)
	)

	return {
		"ok": bool(required_apps_ok and salary_components_ready and workspace_ready and settings_ready),
		"required_apps_ok": required_apps_ok,
		"salary_components_ready": salary_components_ready,
		"workspace_ready": workspace_ready,
		"settings_ready": settings_ready,
		"ready_for_sync": bool(settings_ready and has_api_key),
		"ready_for_webhook": bool(cint(settings.enabled) and (has_webhook_secret or has_bearer_token)),
		"enabled": cint(settings.enabled),
		"default_company": getattr(settings, "default_company", None),
		"default_timezone": getattr(settings, "default_timezone", None),
		"api_base_url": getattr(settings, "api_base_url", None),
		"has_api_key": has_api_key,
		"has_webhook_secret": has_webhook_secret,
		"public_webhook_url": getattr(settings, "public_webhook_url", None),
		"worksight_webhook_id": getattr(settings, "worksight_webhook_id", None),
	}
