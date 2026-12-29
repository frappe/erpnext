import frappe


def execute():
	accounts_settings = frappe.get_doc("Accounts Settings")
	allowed_types = [row.document_type for row in accounts_settings.repost_allowed_types]
	# an empty table means that the site does not allow reposts
	if not allowed_types or "Stock Entry" in allowed_types:
		return

	accounts_settings.append("repost_allowed_types", {"document_type": "Stock Entry"})
	accounts_settings.flags.ignore_mandatory = True
	accounts_settings.save()
