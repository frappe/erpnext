"""One-time reply / confirmation links (B-03)."""
import json
import secrets

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import add_to_date, cint, get_url, now_datetime

from erpnext.sms_gateway.gateway import alert_users, settings


def make_link(*, kind, purpose="Reply", reference_doctype=None, reference_name=None, person_type=None,
		person=None, number=None, choices=None, hours=None):
	s = settings()
	max_answers = 1 if kind == "Choice" else min(max(cint(s.free_text_answers), 1), 5)
	link = frappe.get_doc({
		"doctype": "SMS Link", "key": secrets.token_urlsafe(10), "kind": kind, "purpose": purpose,
		"reference_doctype": reference_doctype, "reference_name": reference_name,
		"person_type": person_type, "person": person, "sent_to_number": number, "sent_by": frappe.session.user,
		"state": "Open", "valid_until": add_to_date(now_datetime(), hours=cint(hours or s.link_time_hours or 6)),
		"max_answers": max_answers, "choices": choices or "",
	})
	link.flags.gateway_write = True
	link.insert(ignore_permissions=True)
	return link


def link_url(link) -> str:
	return get_url(f"/sms-reply?k={link.key}")


def _link_db(key):
	return frappe.db.get_value("SMS Link", {"key": key}, "*", as_dict=True) if key else None


def current_state(link) -> str:
	if link.state == "Open" and link.valid_until < now_datetime():
		return "Expired"
	return link.state


def link_for_page(key):
	"""Only what the public page may show: the SMS text, the choices, the state."""
	link = _link_db(key)
	if not link:
		return None
	state = current_state(link)
	if state == "Expired" and link.state == "Open":
		frappe.db.set_value("SMS Link", link.name, "state", "Expired", update_modified=False)
	text = frappe.db.get_value("SMS List", link.sms_message, "text") if link.sms_message else ""
	return {"state": state, "kind": link.kind, "text": text,
		"choices": [c.strip() for c in (link.choices or "").splitlines() if c.strip()]}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=60)
def submit_answer(key: str, answer: str, note: str = ""):
	link = _link_db(key)
	if not link:
		frappe.throw("This link is not valid.", frappe.PermissionError)
	state = current_state(link)
	if state != "Open":
		frappe.throw(f"This link is {state.lower()}.")
	answer = (answer or "").strip()
	if not answer:
		frappe.throw("Please give an answer.")
	if link.kind == "Choice":
		choices = [c.strip() for c in (link.choices or "").splitlines() if c.strip()]
		if answer not in choices:
			frappe.throw("That is not one of the choices.")
	else:
		answer = answer[:500]
	# claim the answer atomically: one answer for a choice link, up to the setting for free text
	count = cint(link.answer_count)
	if count >= cint(link.max_answers):
		frappe.throw("This link has already been used.")
	answers = [json.loads(a) for a in (link.answers or "").splitlines() if a.strip()]
	note = " ".join((note or "").split())[:300]
	entry = {"answer": answer, "at": str(now_datetime())}
	if note:
		entry["note"] = note
	answers.append(entry)
	new_state = "Answered" if len(answers) >= cint(link.max_answers) else "Open"
	updated = frappe.db.sql(
		"update `tabSMS Link` set answer_count=%s, answers=%s, state=%s, last_answered_from=%s "
		"where name=%s and answer_count=%s and state='Open'",
		(len(answers), "\n".join(json.dumps(a) for a in answers), new_state,
		 (frappe.local.request_ip or "")[:140], link.name, count))
	if not frappe.db.sql("select row_count()")[0][0]:
		frappe.throw("This link has already been used.")
	_after_answer(link, answer, note)
	return {"ok": True}


def _after_answer(link, answer, note=""):
	shown = answer + (f' - "{note}"' if note else "")
	if link.reference_doctype and link.reference_name:
		try:
			frappe.get_doc({"doctype": "Communication", "communication_type": "Communication",
				"communication_medium": "SMS", "sent_or_received": "Received",
				"subject": f"SMS reply from {link.sent_to_number}", "content": shown,
				"phone_no": link.sent_to_number, "reference_doctype": link.reference_doctype,
				"reference_name": link.reference_name}).insert(ignore_permissions=True)
		except Exception:
			frappe.log_error("SMS Gateway: reply timeline")
	if link.sent_by:
		frappe.get_doc({"doctype": "Notification Log", "for_user": link.sent_by, "type": "Alert",
			"subject": f"SMS reply from {link.sent_to_number}: {shown[:160]}",
			"document_type": link.reference_doctype, "document_name": link.reference_name}
		).insert(ignore_permissions=True)
		from erpnext.sms_gateway.gateway import raven_post
		raven_post(f"SMS reply from {link.sent_to_number}: {shown[:160]}")
	if link.sms_message:
		old = frappe.db.get_value("SMS List", link.sms_message, "response")
		frappe.db.set_value("SMS List", link.sms_message, "response",
			((old + "\n") if old else "") + shown, update_modified=False)
	if link.purpose == "Order confirmation":
		from erpnext.sms_gateway.order_confirmation import on_order_answer
		on_order_answer(link, answer, note)


def close_link(name, reason):
	frappe.db.set_value("SMS Link", name, {"state": "Closed", "closed_reason": reason}, update_modified=False)


# ------------------------------------------------------------------ document links
def document_link_row(doctype):
	for r in settings().document_links or []:
		if r.reference_doctype == doctype:
			return r
	return None


def document_url(doctype, name):
	"""The link a phone can open for this document. A document type with a row in the settings gets a short
	/sms-doc link that opens its print format with the letter head; any other gets the plain form link."""
	row = document_link_row(doctype)
	if not row:
		return frappe.utils.get_url_to_form(doctype, name)
	days = cint(row.valid_days) or 30
	today = frappe.utils.getdate()
	key = frappe.db.get_value("Document Share Key", {"reference_doctype": doctype, "reference_docname": name,
		"expires_on": [">=", add_to_date(today, days=days - 1)]}, "key")
	if not key:
		share = frappe.get_doc({"doctype": "Document Share Key", "reference_doctype": doctype, "reference_docname": name,
			"expires_on": add_to_date(today, days=days)})
		share.flags.no_expiry = True
		share.insert(ignore_permissions=True)
		key = share.key
	return get_url(f"/sms-doc?k={key}")


def document_target(key):
	"""Where /sms-doc?k= goes, or None when the key is unknown, expired, or its document type has no row."""
	if not key:
		return None
	share = frappe.db.get_value("Document Share Key", {"key": key}, ["reference_doctype", "reference_docname", "expires_on"], as_dict=True)
	if not share or (share.expires_on and share.expires_on < frappe.utils.getdate()):
		return None
	row = document_link_row(share.reference_doctype)
	if not row:
		return None
	from urllib.parse import urlencode
	args = {"doctype": share.reference_doctype, "name": share.reference_docname, "format": row.print_format, "key": key}
	if row.letter_head:
		args["letterhead"] = row.letter_head
	if row.open_as == "Web page":
		return "/printview?" + urlencode(args)
	return "/api/method/frappe.utils.print_format.download_pdf?" + urlencode(args)
