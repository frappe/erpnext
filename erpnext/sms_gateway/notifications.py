import frappe


def validate_notification(doc, method=None):
	"""Automatic SMS always comes from an approved template [B-06]."""
	if doc.channel != "SMS" or not doc.get("sms_template"):
		if doc.channel == "SMS" and not doc.get("sms_template") and doc.enabled:
			frappe.throw("An SMS notification needs an approved SMS template.")
		return
	tpl = frappe.get_doc("SMS Template", doc.sms_template)
	if tpl.status != "Approved":
		frappe.throw(f"SMS Template {tpl.name} is not approved.")
	doc.message = tpl.text
