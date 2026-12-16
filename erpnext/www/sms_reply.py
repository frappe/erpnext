import re

import frappe

from erpnext.sms_gateway.links import link_for_page

no_cache = 1


def get_context(context):
	context.no_cache = 1
	context.show_sidebar = False
	link = link_for_page(frappe.form_dict.get("k"))
	if link:
		link["text"] = re.sub(r"https?://\S+", "", link["text"] or "").strip()
		choices = link["choices"]
		link["yes_no"] = [c.lower() for c in choices] == ["confirm", "deny"]
	context.link = link
	context.key = frappe.form_dict.get("k") or ""
	context.title = "Reply"
