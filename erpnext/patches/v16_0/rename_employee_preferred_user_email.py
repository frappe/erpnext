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
	users = frappe.get_all(
		"Employee",
		filters={"prefered_contact_email": "User Email", "user_id": ("is", "set")},
		pluck="user_id",
		distinct=True,
	)
	if not users:
		return

	for user, email in frappe.get_all(
		"User", filters={"name": ("in", users)}, fields=["name", "email"], as_list=True
	):
		frappe.db.set_value(
			"Employee",
			{"user_id": user, "prefered_contact_email": "User Email"},
			"prefered_email",
			email,
			update_modified=False,
		)
