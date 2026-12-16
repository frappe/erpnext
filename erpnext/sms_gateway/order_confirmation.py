"""B-04: order confirmation by link and the delivery hold."""
import frappe
from frappe.utils import cint, now_datetime

from erpnext.sms_gateway import gateway, links
from erpnext.sms_gateway import numbers as nums

HELD = ("Awaiting", "Denied")


def _approver_mobile(customer):
	contact = frappe.db.get_value("Customer", customer, "sms_approving_contact")
	if not contact:
		return None, None
	return contact, frappe.db.get_value("Contact", contact, "mobile_no")


def check_approver_number(contact_mobile, customer=None):
	"""C-19: the number may not be a staff number (setting)."""
	if not cint(gateway.settings().refuse_staff_approver_number) or not contact_mobile:
		return
	n = nums.normalize(contact_mobile)[0]
	for dt, fld in (("Employee", "cell_number"), ("User", "mobile_no")):
		for v in frappe.get_all(dt, filters={fld: ["is", "set"]}, pluck=fld):
			if nums.normalize(v)[0] == n:
				frappe.throw(f"The approver's number matches a {dt} number and is refused.")


def validate_customer(doc, method=None):
	if not doc.get("sms_approving_contact"):
		return
	linked = frappe.db.exists("Dynamic Link", {"parent": doc.sms_approving_contact, "parenttype": "Contact",
		"link_doctype": "Customer", "link_name": doc.name})
	if not linked and not doc.is_new():
		frappe.throw("The approving contact must be a contact of this customer.")
	mobile = frappe.db.get_value("Contact", doc.sms_approving_contact, "mobile_no")
	if not mobile:
		frappe.throw("The approving contact has no mobile number.")
	check_approver_number(mobile, doc.name)
	other = frappe.db.get_value("Customer", {"sms_approving_contact": doc.sms_approving_contact,
		"name": ["!=", doc.name]}, "name")
	if other:
		frappe.throw(f"This contact is already the approver of {other}.")


def on_submit_sales_order(doc, method=None):
	s = gateway.settings()
	if not cint(s.enabled) or not s.order_template:
		return
	contact, mobile = _approver_mobile(doc.customer)
	check_approver_number(mobile)
	send_confirmation(doc, contact, mobile)


def before_submit_sales_order(doc, method=None):
	"""R-066: refused before anything is written."""
	s = gateway.settings()
	if not cint(s.enabled) or not s.order_template:
		return
	contact, mobile = _approver_mobile(doc.customer)
	if not contact or not mobile:
		frappe.throw("The customer has no approving contact with a mobile number. "
			"Set one on the customer before submitting this order.")


def send_confirmation(doc, contact, mobile):
	tpl = frappe.get_doc("SMS Template", gateway.settings().order_template)
	text = tpl.render(doc)
	lk = links.make_link(kind="Choice", purpose="Order confirmation", reference_doctype="Sales Order",
		reference_name=doc.name, person_type="Contact", person=contact, number=nums.normalize(mobile)[0],
		choices="Confirm\nDeny")
	names = gateway.queue_sms([{"number": mobile, "recipient_type": "Contact", "recipient": contact}],
		text + " " + links.link_url(lk), reference_doctype="Sales Order", reference_name=doc.name,
		how_made="Automatic", template=tpl.name, link_kind="Reply", reply_link=lk.name)
	frappe.db.set_value("SMS Link", lk.name, "sms_message", names[0], update_modified=False)
	frappe.db.set_value("Sales Order", doc.name, {
		"sms_confirmation_status": "Awaiting", "sms_confirmation_by": None,
		"sms_confirmation_note": None, "sms_confirmation_time": None}, update_modified=False)
	doc.sms_confirmation_status = "Awaiting"
	return names


def resend(old_link):
	if old_link.reference_doctype != "Sales Order":
		frappe.throw("Not an order link.")
	links.close_link(old_link.name, "Resent")
	so = frappe.get_doc("Sales Order", old_link.reference_name)
	contact, mobile = _approver_mobile(so.customer)
	return {"messages": send_confirmation(so, contact, mobile)}


def on_order_answer(link, answer, note=""):
	so = frappe.get_doc("Sales Order", link.reference_name)
	if so.get("sms_confirmation_status") != "Awaiting":
		return
	if answer == "Confirm":
		frappe.db.set_value("Sales Order", so.name, {"sms_confirmation_status": "Confirmed by link",
			"sms_confirmation_by": link.person, "sms_confirmation_note": note or None,
			"sms_confirmation_time": now_datetime()}, update_modified=False)
		return
	frappe.db.set_value("Sales Order", so.name, {"sms_confirmation_status": "Denied",
		"sms_confirmation_by": link.person, "sms_confirmation_note": note or None, "sms_confirmation_time": now_datetime()}, update_modified=False)
	_cancel_or_hold(so)


def _cancel_or_hold(so):
	so.reload()
	outcome = "cancelled"
	try:
		so.flags.ignore_permissions = True
		so.cancel()
	except Exception:
		try:
			from erpnext.selling.doctype.sales_order.sales_order import update_status
			so.reload()
			update_status("Hold", so.name)
			outcome = "put On Hold (it could not be cancelled)"
		except Exception:
			outcome = "denied; it could be neither cancelled nor held"
			frappe.log_error("SMS Gateway: deny handling")
	gateway.alert_users(["Accounts Manager", "Accounts User"],
		f"Sales Order {so.name}: the customer did not approve; the order was {outcome}.", "Sales Order", so.name)


def on_sms_final_status(sms_name):
	"""A failed or undelivered order SMS leaves the order on the call list [R-067]."""
	m = frappe.db.get_value("SMS List", sms_name, ["reference_doctype", "reference_name", "how_made", "link_kind"],
		as_dict=True)
	if not m or m.reference_doctype != "Sales Order":
		return
	if frappe.db.get_value("SMS List", sms_name, "status") in ("Failed", "Undelivered", "Unknown"):
		gateway.alert_users(["Accounts Manager"], f"The confirmation SMS for {m.reference_name} was not delivered; "
			"please call the customer.", "Sales Order", m.reference_name)


@frappe.whitelist()
def confirm_by_phone(order: str, note: str):
	"""OQ-106: any Accounts User except the order's creator, with a note."""
	if "Accounts User" not in frappe.get_roles() and "Accounts Manager" not in frappe.get_roles():
		frappe.throw("Only Accounts can record a phone confirmation.", frappe.PermissionError)
	so = frappe.get_doc("Sales Order", order)
	if so.owner == frappe.session.user:
		frappe.throw("The person who created the order cannot confirm it by phone.", frappe.PermissionError)
	if not (note or "").strip():
		frappe.throw("A note is required.")
	if so.sms_confirmation_status not in HELD:
		frappe.throw("This order is not waiting for confirmation.")
	frappe.db.set_value("Sales Order", order, {"sms_confirmation_status": "Confirmed by phone",
		"sms_confirmation_by": frappe.session.user, "sms_confirmation_note": note,
		"sms_confirmation_time": now_datetime()})


# ----------------------------------------------------------------- the hold [R-063]
def _held_orders(doc, so_field, item_table):
	s = gateway.settings()
	if not cint(s.delivery_hold):
		return
	rows = doc.get(item_table) or []
	for r in rows:
		so = r.get(so_field)
		if so and frappe.db.get_value("Sales Order", so, "sms_confirmation_status") in HELD:
			frappe.throw(f"Row {r.idx}: Sales Order {so} is not confirmed by the customer yet.")


def validate_delivery_note(doc, method=None):
	_held_orders(doc, "against_sales_order", "items")


def validate_sales_invoice(doc, method=None):
	if cint(doc.get("update_stock")) and cint(gateway.settings().hold_sales_invoice):
		_held_orders(doc, "sales_order", "items")


def validate_pick_list(doc, method=None):
	if cint(gateway.settings().hold_sales_invoice):
		_held_orders(doc, "sales_order", "locations")


def validate_contact(doc, method=None):
	"""The approver's mobile is locked while the contact is an approver [R-046]."""
	if doc.is_new():
		return
	cust = frappe.db.get_value("Customer", {"sms_approving_contact": doc.name}, "name")
	if not cust:
		return
	before = doc.get_doc_before_save()
	if before and before.mobile_no != doc.mobile_no and "Accounts Manager" not in frappe.get_roles() \
			and "System Manager" not in frappe.get_roles():
		frappe.throw(f"This contact is the approver of {cust}; its mobile cannot be changed here.")
	if doc.mobile_no:
		check_approver_number(doc.mobile_no)
