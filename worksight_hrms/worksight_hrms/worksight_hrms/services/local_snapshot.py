from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import frappe
from frappe.utils import cint

DEFAULT_WEBHOOK_SECRET = "worksight-local-test-secret"

_META_KEYS = {
	"owner",
	"creation",
	"modified",
	"modified_by",
	"idx",
	"lft",
	"rgt",
	"old_parent",
	"_user_tags",
	"_comments",
	"_assign",
	"_liked_by",
	"doctype",
}

_CHILD_META_KEYS = _META_KEYS | {"name", "parent", "parentfield", "parenttype"}

_SECRET_SETTINGS_FIELDS = {
	"api_key",
	"webhook_secret",
	"bearer_token",
	"public_webhook_url",
	"worksight_webhook_id",
}


def _default_snapshot_path() -> Path:
	return Path(__file__).resolve().parents[3] / "local_test_data" / "erpnext_worksight_snapshot.json"


def _serialize_value(val: Any) -> Any:
	if isinstance(val, (dt.datetime, dt.date)):
		return val.isoformat()
	if isinstance(val, dt.timedelta):
		total_seconds = int(val.total_seconds())
		hours, rem = divmod(total_seconds, 3600)
		minutes, seconds = divmod(rem, 60)
		return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
	return val


def _clean_doc_dict(doc_dict: dict[str, Any], child_tables: tuple[str, ...] = ()) -> dict[str, Any]:
	cleaned: dict[str, Any] = {}
	for key, val in doc_dict.items():
		if key in _META_KEYS or val is None:
			continue
		if key in child_tables and isinstance(val, list):
			rows = []
			for row in val:
				if isinstance(row, dict):
					rows.append(
						{
							ck: _serialize_value(cv)
							for ck, cv in row.items()
							if ck not in _CHILD_META_KEYS and cv is not None
						}
					)
			cleaned[key] = rows
		elif not isinstance(val, list):
			cleaned[key] = _serialize_value(val)
	return cleaned


def _fetch_docs(
	doctype: str,
	filters: dict[str, Any] | None = None,
	child_tables: tuple[str, ...] = (),
	order_by: str = "creation asc",
) -> list[dict[str, Any]]:
	names = frappe.get_all(doctype, filters=filters or {}, pluck="name", order_by=order_by)
	return [
		_clean_doc_dict(frappe.get_doc(doctype, name).as_dict(), child_tables=child_tables) for name in names
	]


@frappe.whitelist(methods=["POST"])
def configure_local_test_defaults(
	webhook_secret: str = DEFAULT_WEBHOOK_SECRET,
	admin_password: str | None = None,
	company: str | None = None,
) -> dict[str, Any]:
	"""Reset WorkSight Settings secrets for safe local webhook testing (e.g. after DB restore)."""
	frappe.only_for(("System Manager", "Administrator"))

	settings = frappe.get_single("WorkSight Settings")
	settings.enabled = 1
	settings.enable_api_polling_sync = 0
	settings.api_key = ""
	settings.bearer_token = ""
	settings.public_webhook_url = ""
	settings.worksight_webhook_id = ""
	settings.webhook_secret = webhook_secret or DEFAULT_WEBHOOK_SECRET
	if not settings.default_timezone:
		settings.default_timezone = "Asia/Colombo"
	if company:
		settings.default_company = company
	settings.save(ignore_permissions=True)

	if admin_password:
		from frappe.utils.password import update_password

		update_password("Administrator", admin_password)

	# Required so CLI `bench execute` persists local test settings when no HTTP request commits.
	frappe.db.commit()  # nosemgrep
	return {
		"ok": True,
		"enabled": cint(settings.enabled),
		"default_company": settings.default_company,
		"default_timezone": settings.default_timezone,
		"webhook_secret_set": bool(settings.webhook_secret),
		"enable_api_polling_sync": cint(settings.enable_api_polling_sync),
	}


@frappe.whitelist(methods=["POST"])
def export_snapshot(output_path: str | None = None) -> dict[str, Any]:
	"""Export a sanitized portable JSON snapshot of all WorkSight + HRMS test records."""
	frappe.only_for(("System Manager", "Administrator"))

	target_path = Path(output_path) if output_path else _default_snapshot_path()
	target_path.parent.mkdir(parents=True, exist_ok=True)

	companies = _fetch_docs("Company")
	employees = _fetch_docs("Employee")

	holiday_lists_needed = {
		c.get("default_holiday_list") for c in companies if c.get("default_holiday_list")
	} | {e.get("holiday_list") for e in employees if e.get("holiday_list")}
	holiday_lists = [
		_clean_doc_dict(frappe.get_doc("Holiday List", hl).as_dict(), child_tables=("holidays",))
		for hl in sorted(holiday_lists_needed)
		if frappe.db.exists("Holiday List", hl)
	]

	designations_needed = sorted({e.get("designation") for e in employees if e.get("designation")})
	designations = [
		_clean_doc_dict(frappe.get_doc("Designation", d).as_dict())
		for d in designations_needed
		if frappe.db.exists("Designation", d)
	]

	departments = _fetch_docs("Department", filters={"is_group": 0})
	shift_types = _fetch_docs("Shift Type")
	salary_components = _fetch_docs("Salary Component")
	salary_structures = _fetch_docs("Salary Structure", child_tables=("earnings", "deductions"))
	salary_assignments = _fetch_docs("Salary Structure Assignment")
	employee_checkins = _fetch_docs("Employee Checkin")
	checkin_logs = _fetch_docs("WorkSight Checkin Log")
	daily_timesheets = _fetch_docs("WorkSight Daily Timesheet")
	attendances = _fetch_docs("Attendance")
	late_records = _fetch_docs("WorkSight Late Record")
	overtime_records = _fetch_docs("WorkSight Overtime Record")
	additional_salaries = _fetch_docs("Additional Salary")
	payroll_entries = _fetch_docs("Payroll Entry", child_tables=("employees",))
	salary_slips = _fetch_docs("Salary Slip", child_tables=("earnings", "deductions"))

	ws_raw = frappe.get_single("WorkSight Settings").as_dict()
	ws_clean = {
		k: _serialize_value(v)
		for k, v in ws_raw.items()
		if k not in _META_KEYS and k not in _SECRET_SETTINGS_FIELDS and v is not None
	}
	ws_clean["enabled"] = 1
	ws_clean["enable_api_polling_sync"] = 0

	snapshot = {
		"schema_version": 1,
		"exported_at": dt.datetime.now(dt.timezone.utc).isoformat(),
		"source_company": companies[0]["name"] if companies else None,
		"source_company_abbr": companies[0].get("abbr") if companies else None,
		"company": [
			{
				k: c[k]
				for k in (
					"name",
					"company_name",
					"abbr",
					"default_currency",
					"country",
					"default_holiday_list",
				)
				if k in c
			}
			for c in companies
		],
		"holiday_list": holiday_lists,
		"designation": designations,
		"department": departments,
		"shift_type": shift_types,
		"salary_component": salary_components,
		"salary_structure": salary_structures,
		"employee": employees,
		"salary_structure_assignment": salary_assignments,
		"employee_checkin": employee_checkins,
		"worksight_checkin_log": checkin_logs,
		"worksight_daily_timesheet": daily_timesheets,
		"attendance": attendances,
		"worksight_late_record": late_records,
		"worksight_overtime_record": overtime_records,
		"additional_salary": additional_salaries,
		"payroll_entry": payroll_entries,
		"salary_slip": salary_slips,
		"worksight_settings": ws_clean,
	}

	target_path.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
	counts = {k: len(v) for k, v in snapshot.items() if isinstance(v, list)}
	return {"output_path": str(target_path), "counts": counts}


def _resolve_target_company(snapshot: dict[str, Any], target_company: str | None) -> tuple[str, str, str]:
	src_company = snapshot.get("source_company") or "Hashnate"
	src_abbr = snapshot.get("source_company_abbr") or "H"

	if target_company:
		if not frappe.db.exists("Company", target_company):
			frappe.throw(f"Target Company {target_company!r} does not exist.")
		abbr = frappe.db.get_value("Company", target_company, "abbr") or src_abbr
		return (
			target_company,
			abbr,
			frappe.db.get_value("Company", target_company, "default_currency") or "LKR",
		)

	if frappe.db.exists("Company", src_company):
		abbr = frappe.db.get_value("Company", src_company, "abbr") or src_abbr
		curr = frappe.db.get_value("Company", src_company, "default_currency") or "LKR"
		return src_company, abbr, curr

	comp_meta = (snapshot.get("company") or [{}])[0]
	comp_doc = frappe.get_doc(
		{
			"doctype": "Company",
			"name": src_company,
			"company_name": src_company,
			"abbr": src_abbr,
			"default_currency": comp_meta.get("default_currency") or "LKR",
			"country": comp_meta.get("country") or "Sri Lanka",
		}
	)
	comp_doc.flags.name_set = True
	comp_doc.insert(ignore_permissions=True)
	return comp_doc.name, comp_doc.abbr, comp_doc.default_currency


def _remap_company_refs(
	payload: dict[str, Any],
	src_company: str,
	src_abbr: str,
	dst_company: str,
	dst_abbr: str,
	dst_currency: str,
	dept_map: dict[str, str],
) -> dict[str, Any]:
	out = dict(payload)
	if "company" in out and out["company"] == src_company:
		out["company"] = dst_company
	if "currency" in out:
		out["currency"] = dst_currency
	if out.get("department") and out["department"] in dept_map:
		out["department"] = dept_map[out["department"]]
	if src_company != dst_company:
		for acct_field in ("payroll_payable_account", "cost_center"):
			if out.get(acct_field) and out[acct_field].endswith(f" - {src_abbr}"):
				candidate = out[acct_field][: -(len(src_abbr) + 3)] + f" - {dst_abbr}"
				doctype = "Account" if acct_field == "payroll_payable_account" else "Cost Center"
				if frappe.db.exists(doctype, candidate):
					out[acct_field] = candidate
				else:
					fallback = frappe.db.get_value(
						"Company",
						dst_company,
						"default_payroll_payable_account" if doctype == "Account" else "cost_center",
					)
					if fallback:
						out[acct_field] = fallback
	for key in ("employees", "earnings", "deductions"):
		if isinstance(out.get(key), list):
			new_rows = []
			for r in out[key]:
				nr = dict(r)
				if nr.get("department") and nr["department"] in dept_map:
					nr["department"] = dept_map[nr["department"]]
				new_rows.append(nr)
			out[key] = new_rows
	return out


def _insert_preserved_doc(
	doctype: str,
	data: dict[str, Any],
	stats: dict[str, dict[str, int]],
	*,
	preserve_name: bool = True,
	submit_if_submitted: bool = True,
	ignore_links: bool = False,
	drop_fields: tuple[str, ...] = (),
) -> str | None:
	bucket = stats.setdefault(doctype, {"created": 0, "skipped": 0})
	orig_name = data.get("name")
	if preserve_name and orig_name and frappe.db.exists(doctype, orig_name):
		bucket["skipped"] += 1
		return orig_name

	payload = {k: v for k, v in data.items() if k not in drop_fields}
	target_docstatus = cint(payload.pop("docstatus", 0))
	payload["doctype"] = doctype
	if not preserve_name:
		payload.pop("name", None)

	doc = frappe.get_doc(payload)
	doc.flags.ignore_permissions = True
	doc.flags.ignore_mandatory = True
	if ignore_links:
		doc.flags.ignore_links = True
	if preserve_name and orig_name:
		doc.name = orig_name
		doc.flags.name_set = True

	doc.insert(ignore_permissions=True, ignore_links=ignore_links)
	if submit_if_submitted and target_docstatus == 1:
		try:
			doc.submit()
		except Exception:
			frappe.db.set_value(doctype, doc.name, "docstatus", 1, update_modified=False)

	bucket["created"] += 1
	return doc.name


@frappe.whitelist(methods=["POST"])
def import_snapshot(
	snapshot_path: str | None = None,
	target_company: str | None = None,
	webhook_secret: str = DEFAULT_WEBHOOK_SECRET,
) -> dict[str, Any]:
	"""Idempotently import all portable WorkSight + HRMS records from a JSON snapshot."""
	frappe.only_for(("System Manager", "Administrator"))

	src_file = Path(snapshot_path) if snapshot_path else _default_snapshot_path()
	if not src_file.exists():
		frappe.throw(f"Snapshot file not found: {src_file}")

	snapshot = json.loads(src_file.read_text(encoding="utf-8"))
	src_company = snapshot.get("source_company") or "Hashnate"
	src_abbr = snapshot.get("source_company_abbr") or "H"
	dst_company, dst_abbr, dst_currency = _resolve_target_company(snapshot, target_company)

	stats: dict[str, dict[str, int]] = {}
	frappe.flags.in_import = True

	# Temporarily disable WorkSight hooks while replaying exact historical records
	ws_settings = frappe.get_single("WorkSight Settings")
	ws_settings.enabled = 0
	ws_settings.save(ignore_permissions=True)

	try:
		for hl in snapshot.get("holiday_list", []):
			_insert_preserved_doc("Holiday List", hl, stats)

		if frappe.db.exists("Holiday List", "WS 2026 Holiday List") and not frappe.db.get_value(
			"Company", dst_company, "default_holiday_list"
		):
			frappe.db.set_value("Company", dst_company, "default_holiday_list", "WS 2026 Holiday List")

		for des in snapshot.get("designation", []):
			_insert_preserved_doc("Designation", des, stats)

		dept_map: dict[str, str] = {}
		root_dept = frappe.db.get_value("Department", {"is_group": 1}, "name") or "All Departments"
		for dept in snapshot.get("department", []):
			orig_dept_name = dept["name"]
			dept_title = dept.get("department_name") or orig_dept_name
			existing_dept = frappe.db.get_value(
				"Department", {"department_name": dept_title, "company": dst_company}, "name"
			)
			if existing_dept:
				dept_map[orig_dept_name] = existing_dept
				stats.setdefault("Department", {"created": 0, "skipped": 0})["skipped"] += 1
				continue
			d_payload = dict(dept)
			d_payload["company"] = dst_company
			d_payload["parent_department"] = root_dept
			created_name = _insert_preserved_doc(
				"Department", d_payload, stats, preserve_name=(src_company == dst_company)
			)
			dept_map[orig_dept_name] = created_name or orig_dept_name

		for st in snapshot.get("shift_type", []):
			_insert_preserved_doc("Shift Type", st, stats)

		for sc in snapshot.get("salary_component", []):
			_insert_preserved_doc("Salary Component", sc, stats)

		for ss in snapshot.get("salary_structure", []):
			remapped = _remap_company_refs(
				ss, src_company, src_abbr, dst_company, dst_abbr, dst_currency, dept_map
			)
			_insert_preserved_doc("Salary Structure", remapped, stats, ignore_links=True)

		for emp in snapshot.get("employee", []):
			remapped = _remap_company_refs(
				emp, src_company, src_abbr, dst_company, dst_abbr, dst_currency, dept_map
			)
			_insert_preserved_doc("Employee", remapped, stats, ignore_links=True)

		for ssa in snapshot.get("salary_structure_assignment", []):
			remapped = _remap_company_refs(
				ssa, src_company, src_abbr, dst_company, dst_abbr, dst_currency, dept_map
			)
			_insert_preserved_doc("Salary Structure Assignment", remapped, stats, ignore_links=True)

		checkin_att_links: list[tuple[str, str]] = []
		for chk in snapshot.get("employee_checkin", []):
			if chk.get("attendance"):
				checkin_att_links.append((chk["name"], chk["attendance"]))
			_insert_preserved_doc(
				"Employee Checkin", chk, stats, ignore_links=True, drop_fields=("attendance",)
			)

		for att in snapshot.get("attendance", []):
			remapped = _remap_company_refs(
				att, src_company, src_abbr, dst_company, dst_abbr, dst_currency, dept_map
			)
			_insert_preserved_doc("Attendance", remapped, stats, ignore_links=True)

		for chk_name, att_name in checkin_att_links:
			if frappe.db.exists("Employee Checkin", chk_name) and frappe.db.exists("Attendance", att_name):
				frappe.db.set_value(
					"Employee Checkin", chk_name, "attendance", att_name, update_modified=False
				)

		for log in snapshot.get("worksight_checkin_log", []):
			if frappe.db.exists("WorkSight Checkin Log", {"event_id": log.get("event_id")}):
				stats.setdefault("WorkSight Checkin Log", {"created": 0, "skipped": 0})["skipped"] += 1
				continue
			_insert_preserved_doc("WorkSight Checkin Log", log, stats, ignore_links=True)

		for ts in snapshot.get("worksight_daily_timesheet", []):
			remapped = _remap_company_refs(
				ts, src_company, src_abbr, dst_company, dst_abbr, dst_currency, dept_map
			)
			_insert_preserved_doc("WorkSight Daily Timesheet", remapped, stats, ignore_links=True)

		for add_sal in snapshot.get("additional_salary", []):
			remapped = _remap_company_refs(
				add_sal, src_company, src_abbr, dst_company, dst_abbr, dst_currency, dept_map
			)
			_insert_preserved_doc("Additional Salary", remapped, stats, ignore_links=True)

		for late in snapshot.get("worksight_late_record", []):
			remapped = _remap_company_refs(
				late, src_company, src_abbr, dst_company, dst_abbr, dst_currency, dept_map
			)
			_insert_preserved_doc("WorkSight Late Record", remapped, stats, ignore_links=True)

		for ot in snapshot.get("worksight_overtime_record", []):
			remapped = _remap_company_refs(
				ot, src_company, src_abbr, dst_company, dst_abbr, dst_currency, dept_map
			)
			_insert_preserved_doc("WorkSight Overtime Record", remapped, stats, ignore_links=True)

		for pe in snapshot.get("payroll_entry", []):
			remapped = _remap_company_refs(
				pe, src_company, src_abbr, dst_company, dst_abbr, dst_currency, dept_map
			)
			_insert_preserved_doc("Payroll Entry", remapped, stats, ignore_links=True)

		for slip in snapshot.get("salary_slip", []):
			remapped = _remap_company_refs(
				slip, src_company, src_abbr, dst_company, dst_abbr, dst_currency, dept_map
			)
			_insert_preserved_doc("Salary Slip", remapped, stats, ignore_links=True)

		ws_snap = snapshot.get("worksight_settings") or {}
		ws_settings = frappe.get_single("WorkSight Settings")
		for key, val in ws_snap.items():
			if key not in _SECRET_SETTINGS_FIELDS:
				ws_settings.set(key, val)
		ws_settings.enabled = 1
		ws_settings.enable_api_polling_sync = 0
		ws_settings.default_company = dst_company
		ws_settings.api_key = ""
		ws_settings.bearer_token = ""
		ws_settings.public_webhook_url = ""
		ws_settings.worksight_webhook_id = ""
		ws_settings.webhook_secret = webhook_secret or DEFAULT_WEBHOOK_SECRET
		ws_settings.save(ignore_permissions=True)

		# Required so CLI `bench execute` persists local test settings when no HTTP request commits.
		frappe.db.commit()  # nosemgrep
	finally:
		frappe.flags.in_import = False

	return {
		"ok": True,
		"company": dst_company,
		"stats": stats,
	}
