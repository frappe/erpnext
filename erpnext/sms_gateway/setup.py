import json
import os

import frappe
from frappe.permissions import add_permission, update_permission_property

ROLES = ["SMS Sender", "SMS Template Approver"]

DEFAULT_SOURCES = [("Customer", "mobile_no", 1), ("Supplier", "mobile_no", 0), ("Contact", "mobile_no", 1),
	("Employee", "cell_number", 1), ("User", "mobile_no", 0),
	# HR and sales people who are not yet customers or staff
	("Lead", "mobile_no", 1), ("Job Applicant", "phone_number", 0)]


FIXTURES = ("workflow_state", "workflow_action_master", "workflow", "custom_field", "print_format")


def after_install():
	_ensure_roles()
	sync_fixtures()
	_level_one_permissions()
	_default_settings()


def after_migrate():
	_ensure_roles()
	sync_fixtures()
	_level_one_permissions()
	_ensure_sources()
	_ensure_document_links()


def _ensure_roles():
	for r in ROLES:
		if not frappe.db.exists("Role", r):
			frappe.get_doc({"doctype": "Role", "role_name": r, "desk_access": 1}).insert(ignore_permissions=True)


def sync_fixtures():
	"""Create the workflow, custom fields and print formats shipped with the module. Existing ones are left alone."""
	folder = os.path.join(os.path.dirname(__file__), "fixtures")
	for name in FIXTURES:
		with open(os.path.join(folder, f"{name}.json")) as f:
			docs = json.load(f)
		for d in docs:
			if frappe.db.exists(d["doctype"], d.get("name")):
				continue
			doc = frappe.get_doc(d)
			doc.flags.ignore_permissions = True
			doc.insert(ignore_if_duplicate=True)


def _ensure_sources():
	"""Add any default recipient source the settings lack, and drop one whose mobile field does not exist."""
	if not frappe.db.exists("DocType", "SMS Gateway Settings"):
		return
	s = frappe.get_doc("SMS Gateway Settings")
	have = {r.source_doctype for r in s.recipient_sources}
	changed = False
	for dt, fld, reply in DEFAULT_SOURCES:
		if dt not in have and frappe.db.exists("DocType", dt) and frappe.get_meta(dt).has_field(fld):
			s.append("recipient_sources", {"source_doctype": dt, "mobile_field": fld, "reply_link_allowed": reply})
			changed = True
	for r in list(s.recipient_sources):
		if not frappe.db.exists("DocType", r.source_doctype) or not frappe.get_meta(r.source_doctype).has_field(r.mobile_field):
			meta = frappe.get_meta(r.source_doctype) if frappe.db.exists("DocType", r.source_doctype) else None
			alt = next((f for f in ("contact_mobile", "mobile_no", "phone") if meta and meta.has_field(f)), None)
			if alt:
				r.mobile_field = alt
			else:
				s.remove(r)
			changed = True
	if changed:
		s.flags.ignore_permissions = True
		s.save()


DEFAULT_DOCUMENT_LINKS = [("Sales Order", "SMS Sales Order"), ("Sales Invoice", "SMS Sales Invoice")]


def _ensure_document_links():
	"""A row per document type that has an SMS print format. Existing rows are the user's to edit and are left alone."""
	if not frappe.db.exists("DocType", "SMS Document Link"):
		return
	s = frappe.get_doc("SMS Gateway Settings")
	have = {r.reference_doctype for r in s.document_links}
	letter_head = frappe.db.get_value("Letter Head", {"disabled": 0, "is_default": 1}) \
		or frappe.db.get_value("Letter Head", "Company Letterhead")
	changed = False
	for dt, fmt in DEFAULT_DOCUMENT_LINKS:
		if dt not in have and frappe.db.exists("Print Format", fmt):
			s.append("document_links", {"reference_doctype": dt, "print_format": fmt, "letter_head": letter_head,
				"open_as": "PDF", "valid_days": 30})
			changed = True
	if changed:
		s.flags.ignore_permissions = True
		s.save()


def _level_one_permissions():
	"""Permission level 1 holds the restricted fields (order confirmation, approving contact)."""
	for dt, writers in (("Sales Order", ["Accounts Manager", "System Manager"]),
			("Customer", ["Accounts Manager", "Accounts User", "System Manager"])):
		for role in {"Sales User", "Sales Manager", "Accounts User", "Accounts Manager", "System Manager"}:
			if not frappe.db.exists("Role", role):
				continue
			add_permission(dt, role, 1)
			update_permission_property(dt, role, 1, "read", 1)
			update_permission_property(dt, role, 1, "write", 1 if role in writers else 0)


def _default_settings():
	if not frappe.conf.get("sms_gateway_stand_in"):
		return
	if not frappe.db.exists("SMS Provider", "Stand-in"):
		frappe.get_doc({"doctype": "SMS Provider", "provider_name": "Stand-in", "adapter": "stand_in",
			"sender_id": "TESTCO", "active": 1}).insert(ignore_permissions=True)
	s = frappe.get_doc("SMS Gateway Settings")
	if not s.providers:
		s.append("providers", {"provider": "Stand-in", "usage": "Default"})
	if not s.recipient_sources:
		for dt, fld, reply in DEFAULT_SOURCES:
			s.append("recipient_sources", {"source_doctype": dt, "mobile_field": fld, "reply_link_allowed": reply})
	s.flags.ignore_permissions = True
	s.save()


def check_app_permission():
	return bool({"SMS Sender", "SMS Template Approver", "System Manager"} & set(frappe.get_roles()))
