"""Server side of the Send SMS dialog. The server re-checks everything the dialog sends."""
import json

import frappe
from frappe.utils import cint

from erpnext.sms_gateway import gateway, links
from erpnext.sms_gateway import numbers as nums


def _require_sender():
	if not ({"SMS Sender", "System Manager"} & set(frappe.get_roles())):
		frappe.throw("You need the SMS Sender role to send SMS.", frappe.PermissionError)


def _sources() -> dict:
	return {r.source_doctype: r for r in gateway.settings().recipient_sources}


def _party(doctype, name, typed_number=None, override=False):
	"""Resolve one recipient. A number typed into the dialog is marked typed by the server [R-051]."""
	src = _sources().get(doctype)
	if not src:
		frappe.throw(f"{doctype} is not an allowed recipient source.")
	if not frappe.has_permission(doctype, "read", name):
		frappe.throw(f"You may not read {doctype} {name}.", frappe.PermissionError)
	own = frappe.db.get_value(doctype, name, src.mobile_field)
	use_typed = bool(override and (typed_number or "").strip())
	number = typed_number if use_typed else (own or typed_number)
	return {"number": number, "recipient_type": doctype, "recipient": name, "typed": 1 if (use_typed or not own) else 0,
		"reply_ok": cint(src.reply_link_allowed)}


@frappe.whitelist()
def get_parties(doctype: str, name: str):
	"""Parties on the document first (its link fields to allowed recipient doctypes)."""
	if not frappe.has_permission(doctype, "read", name):
		frappe.throw("Not permitted", frappe.PermissionError)
	doc = frappe.get_doc(doctype, name)
	sources = _sources()
	out = []
	if doctype in sources:
		out.append(_label(doctype, name, sources[doctype]))
	for df in doc.meta.get_link_fields():
		if df.options in sources and doc.get(df.fieldname):
			out.append(_label(df.options, doc.get(df.fieldname), sources[df.options]))
	# Dynamic Links too: Payment Entry party, Quotation and Opportunity party, and the links table on Address and Contact
	rows = [(doc, df) for df in doc.meta.get_dynamic_link_fields()]
	for tdf in doc.meta.get_table_fields():
		child = frappe.get_meta(tdf.options)
		for row in doc.get(tdf.fieldname) or []:
			rows += [(row, df) for df in child.get_dynamic_link_fields()]
	for holder, df in rows:
		target, value = holder.get(df.options), holder.get(df.fieldname)
		if target in sources and value and frappe.db.exists(target, value):
			out.append(_label(target, value, sources[target]))
	seen, res = set(), []
	for o in out:
		if (o["doctype"], o["name"]) not in seen:
			seen.add((o["doctype"], o["name"]))
			res.append(o)
	return res


def _label(doctype, name, src):
	number = frappe.db.get_value(doctype, name, src.mobile_field)
	return {"doctype": doctype, "name": name, "number": number or "", "reply_ok": cint(src.reply_link_allowed)}


@frappe.whitelist()
def get_link_refs(doctype: str, name: str):
	"""Documents a link may point to: this document first, then submittable documents it links to."""
	if not frappe.has_permission(doctype, "read", name):
		frappe.throw("Not permitted", frappe.PermissionError)
	doc = frappe.get_doc(doctype, name)
	out = [{"doctype": doctype, "name": name}]
	for df in doc.meta.get_link_fields():
		val = doc.get(df.fieldname)
		if val and df.options != doctype and frappe.get_meta(df.options).is_submittable \
				and frappe.has_permission(df.options, "read", val):
			out.append({"doctype": df.options, "name": val})
	for tdf in doc.meta.get_table_fields():
		child = frappe.get_meta(tdf.options)
		for row in doc.get(tdf.fieldname) or []:
			for df in child.get_link_fields():
				val = row.get(df.fieldname)
				if val and frappe.get_meta(df.options).is_submittable and frappe.has_permission(df.options, "read", val):
					out.append({"doctype": df.options, "name": val})
	seen, res = set(), []
	for o in out:
		if (o["doctype"], o["name"]) not in seen:
			seen.add((o["doctype"], o["name"]))
			res.append(o)
	return res


@frappe.whitelist()
def search_recipients(txt: str = ""):
	_require_sender()
	res = []
	for doctype, src in _sources().items():
		if not frappe.has_permission(doctype, "read"):
			continue
		for r in frappe.get_list(doctype, or_filters=[["name", "like", f"%{txt}%"]],
				fields=["name", src.mobile_field + " as number"], limit=10):
			res.append({"doctype": doctype, "name": r.name, "number": r.number or "",
				"reply_ok": cint(src.reply_link_allowed)})
	return res


@frappe.whitelist()
def send(doctype: str | None, name: str | None, recipients: str, text: str = "", template: str | None = None,
		link: str = "none", reply_kind: str | None = None, attachment: str | None = None):
	"""recipients: JSON list of {doctype, name, number?} or {number}.
	link: none | document | reply | "doc:<doctype>::<name>" (link to a related document).
	attachment: URL of a file uploaded with the Attach button."""
	_require_sender()
	return _send_one_document(doctype, name, json.loads(recipients), text, template, link, reply_kind,
		attachment=attachment)


def _send_one_document(doctype, name, recipients, text, template, link, reply_kind, batch=None, attachment=None):
	if doctype and name and not frappe.has_permission(doctype, "read", name):
		frappe.throw("You may not read this document.", frappe.PermissionError)
	doc = frappe.get_doc(doctype, name) if doctype and name else None
	how_made = "Free text"
	if template:
		tpl = frappe.get_doc("SMS Template", template)
		text = tpl.render(doc)
		how_made = "Template"
		if tpl.kind != "Plain" and link != "reply":
			frappe.throw("This template needs a reply link.")
	text = (text or "").strip()
	if not text:
		frappe.throw("The message is empty.")
	ref_url = None
	if link.startswith("doc:"):
		ref_dt, _, ref_name = link[4:].partition("::")
		if not (ref_dt and ref_name and frappe.has_permission(ref_dt, "read", ref_name)):
			frappe.throw("You may not link to that document.", frappe.PermissionError)
		ref_url = links.document_url(ref_dt, ref_name)
		link = "document"
	elif link == "document" and doc:
		ref_url = links.document_url(doctype, name)
	if attachment:
		attachment = frappe.utils.get_url(attachment) if attachment.startswith("/") else attachment
	resolved = []
	for r in recipients:
		if r.get("doctype") and r.get("name"):
			p = _party(r["doctype"], r["name"], r.get("number"), cint(r.get("override")))
		else:
			p = {"number": r.get("number"), "recipient_type": None, "recipient": None, "typed": 1, "reply_ok": 0}
		if not (p["number"] or "").strip():
			continue  # no mobile and none typed: skipped [R-055]
		resolved.append(p)
	if not resolved:
		frappe.throw("No recipient has a number.")
	if link == "reply" and not all(p["reply_ok"] for p in resolved):
		frappe.throw("A reply link is not allowed for one of these recipient types.")
	names = []
	batch = batch or frappe.generate_hash(length=10)
	for p in resolved:
		body = text
		reply_link = None
		link_kind = {"none": "Plain", "document": "Document", "reply": "Reply"}.get(link, "Plain")
		if ref_url:
			body += " " + ref_url
		if attachment:
			body += " " + attachment
		if link == "reply":
			kind = "Choice" if (template and tpl.kind == "Choice") else "Free text"
			lk = links.make_link(kind=kind, reference_doctype=doctype, reference_name=name,
				person_type=p["recipient_type"], person=p["recipient"],
				number=nums.normalize(p["number"])[0], choices=tpl.choices if template and tpl.kind == "Choice" else "")
			body += " " + links.link_url(lk)
			reply_link = lk.name
		made = gateway.queue_sms([p], body, reference_doctype=doctype, reference_name=name, how_made=how_made,
			template=template, link_kind=link_kind, reply_link=reply_link, batch=batch)
		if reply_link and made:
			frappe.db.set_value("SMS Link", reply_link, "sms_message", made[0], update_modified=False)
		names += made
	return {"batch": batch, "messages": names}


@frappe.whitelist()
def send_list(doctype: str, names: str, text: str = "", template: str | None = None, link: str = "none",
		attachment: str | None = None):
	"""List action: one SMS per selected document's first party with a mobile."""
	_require_sender()
	names = json.loads(names)
	limit = cint(gateway.settings().list_send_limit)
	if limit and len(names) > limit:
		frappe.throw(f"You may send to at most {limit} documents at once.")
	batch = frappe.generate_hash(length=10)
	made, skipped = [], []
	for n in names:
		parties = [p for p in get_parties(doctype, n) if p["number"]]
		if not parties:
			skipped.append(n)
			continue
		p = parties[0]
		r = _send_one_document(doctype, n, [{"doctype": p["doctype"], "name": p["name"]}], text, template,
			link, None, batch=batch, attachment=attachment)
		made += r["messages"]
	return {"batch": batch, "messages": made, "skipped": skipped}


@frappe.whitelist()
def resend_link(sms_message: str):
	"""A new SMS and link; the old link is closed [R-061]."""
	_require_sender()
	m = frappe.get_doc("SMS List", sms_message)
	if not m.reply_link:
		frappe.throw("This SMS has no link.")
	old = frappe.get_doc("SMS Link", m.reply_link)
	if old.purpose == "Order confirmation":
		from erpnext.sms_gateway.order_confirmation import resend
		return resend(old)
	if not frappe.has_permission(m.reference_doctype, "read", m.reference_name):
		frappe.throw("Not permitted", frappe.PermissionError)
	links.close_link(old.name, "Resent")
	lk = links.make_link(kind=old.kind, reference_doctype=old.reference_doctype, reference_name=old.reference_name,
		person_type=old.person_type, person=old.person, number=old.sent_to_number, choices=old.choices)
	base = m.text.rsplit(" ", 1)[0]
	made = gateway.queue_sms([{"number": m.number, "recipient_type": m.recipient_type, "recipient": m.recipient,
		"typed": m.typed_number}], base + " " + links.link_url(lk), reference_doctype=m.reference_doctype,
		reference_name=m.reference_name, how_made=m.how_made, template=m.template, link_kind="Reply",
		reply_link=lk.name)
	frappe.db.set_value("SMS Link", lk.name, "sms_message", made[0], update_modified=False)
	return {"messages": made}


RESENDABLE = ("Failed", "Undelivered", "Unknown", "Cancelled")


@frappe.whitelist()
def resend_sms(names: str):
	"""Queue a new SMS with the same text for each selected one that did not arrive. The old row is kept."""
	_require_sender()
	made, skipped = [], []
	for name in json.loads(names):
		m = frappe.get_doc("SMS List", name)
		if m.status not in RESENDABLE:
			skipped.append(name)
			continue
		if m.reference_doctype and not frappe.has_permission(m.reference_doctype, "read", m.reference_name):
			skipped.append(name)
			continue
		made += gateway.queue_sms([{"number": m.number, "recipient_type": m.recipient_type,
			"recipient": m.recipient, "typed": m.typed_number}], m.text, reference_doctype=m.reference_doctype,
			reference_name=m.reference_name, how_made=m.how_made, template=m.template,
			link_kind=m.link_kind, reply_link=m.reply_link)
	return {"messages": made, "skipped": skipped}


@frappe.whitelist()
def cancel_sms(names: str):
	"""Stop SMS that are still waiting to be sent. Anything the provider already took cannot be called back."""
	_require_sender()
	cancelled, skipped = [], []
	for name in json.loads(names):
		m = frappe.db.get_value("SMS List", name, ["status", "provider_message_id"], as_dict=True)
		if not m or m.status != "Queued" or m.provider_message_id:
			skipped.append(name)
			continue
		gateway._set(name, status="Cancelled", next_try_at=None)
		cancelled.append(name)
	return {"cancelled": cancelled, "skipped": skipped}


@frappe.whitelist()
def send_test():
	"""System Manager test SMS goes only to their own mobile, fixed wording [R-059]."""
	frappe.only_for("System Manager")
	mobile = frappe.db.get_value("User", frappe.session.user, "mobile_no")
	if not mobile:
		frappe.throw("Your user has no mobile number.")
	return gateway.queue_sms([{"number": mobile, "recipient_type": "User", "recipient": frappe.session.user}],
		"Test message from the SMS gateway.", how_made="Test")


@frappe.whitelist()
def can_send() -> bool:
	return bool({"SMS Sender", "System Manager"} & set(frappe.get_roles())) and gateway.is_on()
