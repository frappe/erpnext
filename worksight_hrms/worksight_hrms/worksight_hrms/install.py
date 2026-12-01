from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import cint

_DEFAULT_COMPONENTS: tuple[tuple[str, str, str], ...] = (
	("Late Deduction", "Deduction", "WSLD"),
	("Overtime", "Earning", "WSOT"),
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


def _setup_defaults() -> dict[str, Any]:
	created_components: list[str] = []
	for name, component_type, abbr in _DEFAULT_COMPONENTS:
		if _ensure_salary_component(name, component_type, abbr):
			created_components.append(name)

	settings = frappe.get_single("WorkSight Settings")
	updated_fields: list[str] = []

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


@frappe.whitelist()
def initialize_defaults() -> dict[str, Any]:
	"""Idempotently create default Salary Components and populate empty WorkSight Settings defaults."""
	frappe.only_for(("System Manager", "HR Manager"))
	return _setup_defaults()
