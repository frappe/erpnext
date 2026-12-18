import re

import frappe

from erpnext.accounts.doctype.payment_request.payment_request import get_default_message

# version 15 saved the link's label as text, later versions as a template
PAYMENT_LINK = re.compile(r"<a [^>]*{{ payment_url }}[^>]*>.*?</a>", re.DOTALL)
# the old default of a gateway account, which never had the link
MESSAGE_WITHOUT_LINK = "Please click on the link below to make your payment"


def execute():
	# unpaid requests can still be emailed, so their old messages must show how to pay
	fields = ["name", "message"]
	if frappe.db.has_column("Payment Request", "payment_gateway"):
		fields.append("payment_gateway")

	for request in frappe.get_all(
		"Payment Request",
		filters={"payment_request_type": "Inward", "docstatus": ["<", 2], "status": ["!=", "Paid"]},
		or_filters=[["message", "like", "%{{ payment_url }}%"], ["message", "=", MESSAGE_WITHOUT_LINK]],
		fields=fields,
	):
		if request.message == MESSAGE_WITHOUT_LINK:
			message = get_default_message(request.payment_gateway)
		elif not request.payment_gateway:
			message = PAYMENT_LINK.sub("{{ bank_details }}", request.message)
		else:
			continue

		frappe.db.set_value("Payment Request", request.name, "message", message, update_modified=False)
