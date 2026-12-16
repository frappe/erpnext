import frappe

from erpnext.sms_gateway.links import document_target

no_cache = 1


def get_context(context):
	context.no_cache = 1
	context.show_sidebar = False
	context.title = "Document"
	target = document_target(frappe.form_dict.get("k"))
	if target:
		frappe.local.flags.redirect_location = target
		raise frappe.Redirect
