# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import escape_html, strip_html, validate_email_address


# nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method -- reviewed: public Contact Us form; only parses the sender and sets lead ownership
@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3 * 60)
def send_message(sender: str, message: str, subject: str = "Website Query"):
	from frappe.www.contact import send_message as website_send_message

	if frappe.get_single_value("Contact Us Settings", "is_disabled"):
		return

	website_send_message(sender, message, subject)
	sender = validate_email_address(sender, throw=True)

	message = escape_html(message)
	subject = strip_html(subject)

	oppotunity_creation = frappe.get_single_value(
		"CRM Settings", "enable_opportunity_creation_from_contact_us"
	)

	if not oppotunity_creation:
		# Meant to silently fail instead of throwing error.
		return

	lead = customer = None
	# a guest's address is unverified, so only a signed-in sender is matched to a customer
	if frappe.session.user.lower() == sender.lower():
		customer = frappe.db.sql(
			"""select distinct dl.link_name from `tabDynamic Link` dl
			left join `tabContact` c on dl.parent=c.name where dl.link_doctype='Customer'
			and c.email_id = %s""",
			sender,
		)

	if not customer:
		lead = frappe.db.get_value("Lead", dict(email_id=sender))
		if lead and frappe.db.get_value("Lead", lead, "disabled"):
			# a disabled lead gets no new opportunity; a timeline link leaves its status and assignment alone
			add_communication(
				sender, subject, message, timeline_links=[{"link_doctype": "Lead", "link_name": lead}]
			)
			return

		if not lead:
			new_lead = frappe.get_doc(
				doctype="Lead", email_id=sender, lead_name=sender.split("@")[0].title()
			).insert(ignore_permissions=True)

	opportunity = frappe.get_doc(
		doctype="Opportunity",
		opportunity_from="Customer" if customer else "Lead",
		status="Open",
		title=subject,
		contact_email=sender,
	)

	if customer:
		opportunity.party_name = customer[0][0]
	elif lead:
		opportunity.party_name = lead
	else:
		opportunity.party_name = new_lead.name

	opportunity.insert(ignore_permissions=True)

	add_communication(
		sender, subject, message, reference_doctype="Opportunity", reference_name=opportunity.name
	)


def add_communication(sender: str, subject: str, message: str, **links):
	frappe.get_doc(
<<<<<<< HEAD
		{
			"doctype": "Communication",
			"subject": subject,
			"content": message,
			"sender": sender,
			"sent_or_received": "Received",
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
		}
<<<<<<< HEAD
	)
	comm.insert(ignore_permissions=True)
=======
=======
		doctype="Communication",
		subject=subject,
		content=message,
		sender=sender,
		sent_or_received="Received",
		**links,
>>>>>>> 0184a49 (fix: link a disabled lead's Contact Us message on its timeline)
	).insert(ignore_permissions=True)


def get_customer_from_contact_email(sender: str):
	dl = frappe.qb.DocType("Dynamic Link")
	contact = frappe.qb.DocType("Contact")
	return (
		frappe.qb.from_(dl)
		.left_join(contact)
		.on(dl.parent == contact.name)
		.select(dl.link_name)
		.distinct()
		.where((dl.link_doctype == "Customer") & (Lower(contact.email_id) == sender.lower()))
		.run()
	)
>>>>>>> 9c9a0ae (fix: keep the Contact Us subject for a disabled lead)
