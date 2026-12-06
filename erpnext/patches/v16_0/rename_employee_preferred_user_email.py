import frappe


def execute():
	# the "User ID" option is now "User Email"
	frappe.db.set_value(
		"Employee",
		{"prefered_contact_email": "User ID"},
		"prefered_contact_email",
		"User Email",
		update_modified=False,
	)

	# older saves stored the user ID, or an email the user has since changed
	rows = frappe.get_all(
		"Employee",
		filters={"prefered_contact_email": "User Email"},
		fields=["name", "user_id.email"],
		as_list=True,
	)

	frappe.db.bulk_update(
		"Employee",
		{name: {"prefered_email": email} for name, email in rows if email},
		update_modified=False,
	)
