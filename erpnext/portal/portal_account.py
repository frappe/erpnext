# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""The signed-in portal user's own name, phone numbers and password."""

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, validate_phone_number

# the only User fields a portal user may change
EDITABLE_FIELDS = ("first_name", "last_name", "phone", "mobile_no")

NAME_LENGTH = 140


@frappe.whitelist(allow_website_user=True)
def get_account() -> dict:
	"""The signed-in user's own name, email and phone numbers."""
	user = _signed_in_user()
	values = frappe.db.get_value("User", user, ["email", *EDITABLE_FIELDS], as_dict=True)
	return {**values, "user": user}


@frappe.whitelist(methods=["POST"], allow_website_user=True)
@rate_limit(limit=30, seconds=60 * 60, user_based=True, ip_based=False)
def update_account(
	first_name: str, last_name: str | None = None, phone: str | None = None, mobile_no: str | None = None
) -> dict:
	"""Change the signed-in user's own name and phone numbers."""
	user = _signed_in_user()
	values = {
		"first_name": (first_name or "").strip(),
		"last_name": (last_name or "").strip(),
		"phone": (phone or "").strip(),
		"mobile_no": (mobile_no or "").strip(),
	}
	if not values["first_name"]:
		frappe.throw(_("Enter your first name."))
	for field in ("first_name", "last_name"):
		if len(values[field]) > NAME_LENGTH:
			frappe.throw(_("Your name is too long."))
	for field, label in (("phone", _("Phone")), ("mobile_no", _("Mobile"))):
		if values[field] and not validate_phone_number(values[field]):
			frappe.throw(_("{0} is not a valid phone number.").format(label))

	doc = frappe.get_doc("User", user)
	doc.update(values)
	doc.save(ignore_permissions=True)
	return get_account()


@frappe.whitelist(methods=["POST"], allow_website_user=True)
@rate_limit(limit=10, seconds=60 * 60, user_based=True, ip_based=False)
def change_password(old_password: str, new_password: str, logout_other_sessions: int = 0) -> None:
	"""Change the signed-in user's password; Frappe checks the current one and the password policy."""
	from frappe.core.doctype.user.user import update_password

	_signed_in_user()
	if not old_password:
		frappe.throw(_("Enter your current password."))
	update_password(new_password, logout_all_sessions=cint(logout_other_sessions), old_password=old_password)


def _signed_in_user() -> str:
	user = frappe.session.user
	if user in (None, "", "Guest"):
		raise frappe.PermissionError
	return user
