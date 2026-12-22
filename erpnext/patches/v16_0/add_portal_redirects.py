import frappe


def execute():
	website_settings = frappe.get_single("Website Settings")
	website_settings.append("route_redirects", {"source": "addresses", "target": "address/list"})
	website_settings.append("route_redirects", {"source": "projects", "target": "project"})
	website_settings.save()
