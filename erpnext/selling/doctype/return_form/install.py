# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import os

import frappe

WORKFLOW = "Return Form Approval"

# (state, docstatus, allow_edit role, style)
STATES = [
	("Draft", 0, "Store Person", ""),
	("Pending Store Manager", 0, "Store Manager", "Warning"),
	("Pending CFO", 0, "CFO", "Warning"),
	("Approved", 0, "System Manager", "Success"),
	("Not Approved", 0, "Store Person", "Danger"),
]
# (from, action, to, role, condition)
TRANSITIONS = [
	("Draft", "Approve", "Pending Store Manager", "Store Person", ""),
	("Draft", "Reject", "Not Approved", "Store Person", ""),
	("Pending Store Manager", "Approve", "Pending CFO", "Store Manager", ""),
	("Pending Store Manager", "Reject", "Not Approved", "Store Manager", ""),
	("Pending CFO", "Approve", "Approved", "CFO", ""),
	("Pending CFO", "Reject", "Not Approved", "CFO", ""),
	*[("Not Approved", "Reopen", "Draft", r, "") for r in ("Store Person", "Store Manager", "CFO")],
	*[
		("Approved", "Reopen", "Draft", r, "not doc.delivery_note_return and not doc.credit_note")
		for r in ("Store Person", "Store Manager", "CFO")
	],
]


def after_install():
	make_workflow()
	make_print_format()


def make_workflow():
	"""Store Person -> Store Manager -> CFO approval chain for Return Form."""
	for role in {t[3] for t in TRANSITIONS} | {s[2] for s in STATES}:
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(ignore_permissions=True)
	for state, _docstatus, _role, style in STATES:
		if not frappe.db.exists("Workflow State", state):
			frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state, "style": style}).insert(
				ignore_permissions=True
			)
	for action in {t[1] for t in TRANSITIONS}:
		if not frappe.db.exists("Workflow Action Master", action):
			frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert(
				ignore_permissions=True
			)

	wf = frappe.get_doc("Workflow", WORKFLOW) if frappe.db.exists("Workflow", WORKFLOW) else frappe.new_doc("Workflow")
	wf.update(
		{
			"workflow_name": WORKFLOW,
			"document_type": "Return Form",
			"is_active": 1,
			"workflow_state_field": "workflow_state",
			"send_email_alert": 0,
			"states": [],
			"transitions": [],
		}
	)
	for state, docstatus, role, _style in STATES:
		wf.append("states", {"state": state, "doc_status": str(docstatus), "allow_edit": role})
	for state, action, next_state, role, condition in TRANSITIONS:
		wf.append(
			"transitions",
			{
				"state": state,
				"action": action,
				"next_state": next_state,
				"allowed": role,
				"allow_self_approval": 1,
				"condition": condition,
			},
		)
	wf.flags.ignore_permissions = True
	wf.insert() if wf.is_new() else wf.save()


def make_print_format():
	name = "Returned Goods Form"
	with open(os.path.join(os.path.dirname(__file__), "return_form_print.html")) as f:
		html = f.read()
	doc = frappe.get_doc("Print Format", name) if frappe.db.exists("Print Format", name) else frappe.new_doc("Print Format")
	doc.update(
		{
			"name": name,
			"doc_type": "Return Form",
			"module": "Selling",
			"standard": "No",
			"custom_format": 1,
			"print_format_type": "Jinja",
			"disabled": 0,
			"html": html,
		}
	)
	doc.flags.ignore_permissions = True
	doc.insert() if doc.is_new() else doc.save()
	frappe.make_property_setter(
		{"doctype": "Return Form", "property": "default_print_format", "value": name, "property_type": "Data"},
		validate_fields_for_doctype=False,
	)
