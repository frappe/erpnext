"""Gateway core: queue, send, retry, status checks, balance, send_sms hook."""
import ipaddress
import re
import secrets

import frappe
from frappe.utils import add_to_date, cint, now_datetime

from erpnext.sms_gateway import numbers as nums
from erpnext.sms_gateway.providers import MAX_PER_REQUEST, ProviderError, get_adapter

RETRY_MINUTES = [1, 4, 16, 16, 16]  # after try 1..5 [R-056]
CHECK_MINUTES = [5, 10, 20, 40, 80, 160]  # after sending [R-009]
LOW_CREDIT_ROLES = ["System Manager"]  # system managers only


def settings():
	return frappe.get_cached_doc("SMS Gateway Settings")


def is_on() -> bool:
	return bool(cint(settings().enabled))


def _providers_in_order():
	rows = settings().providers or []
	ordered = sorted(rows, key=lambda r: 0 if r.usage == "Default" else 1)
	out = []
	for r in ordered:
		p = frappe.get_doc("SMS Provider", r.provider)
		if p.active:
			out.append(p)
	return out


def pick_provider(attempt: int = 0):
	"""Default first; the Fallback is used on later tries."""
	provs = _providers_in_order()
	if not provs:
		return None
	return provs[attempt % len(provs)] if attempt else provs[0]


# ------------------------------------------------------------------ queue
def customer_for(recipient_type, recipient, reference_doctype=None, reference_name=None):
	"""Name to show in the list: the customer if we can tell, else the recipient's own name."""
	try:
		if recipient_type == "Customer" and recipient:
			return frappe.db.get_value("Customer", recipient, "customer_name") or recipient
		if recipient_type == "Contact" and recipient:
			cust = frappe.db.get_value("Dynamic Link", {"parent": recipient, "parenttype": "Contact",
				"link_doctype": "Customer"}, "link_name")
			if cust:
				return frappe.db.get_value("Customer", cust, "customer_name") or cust
		if reference_doctype and reference_name and frappe.get_meta(reference_doctype).has_field("customer"):
			cust = frappe.db.get_value(reference_doctype, reference_name, "customer")
			if cust:
				return frappe.db.get_value("Customer", cust, "customer_name") or cust
		if recipient_type and recipient:
			meta = frappe.get_meta(recipient_type)
			for f in ("employee_name", "supplier_name", "full_name", "first_name"):
				if meta.has_field(f):
					return frappe.db.get_value(recipient_type, recipient, f)
	except Exception:
		frappe.log_error("SMS Gateway: customer name")
	return None


_URL_RE = re.compile(r"https?://([^/\s:?#]+)", re.I)


def unreachable_link(text):
	"""The host of a link the recipient's phone could never open (localhost, private IP, .local/.dev), or None."""
	for host in _URL_RE.findall(text or ""):
		h = host.lower()
		if h == "localhost" or h.endswith((".localhost", ".local", ".test", ".internal")):
			return host
		try:
			ip = ipaddress.ip_address(h)
		except ValueError:
			continue
		if ip.is_private or ip.is_loopback or ip.is_link_local:
			return host
	return None


def queue_sms(recipients, text, *, reference_doctype=None, reference_name=None, how_made="Free text",
		template=None, link_kind=None, reply_link=None, batch=None):
	"""recipients: list of dict(number, recipient_type, recipient, typed). Returns list of SMS List names."""
	if not is_on():
		frappe.throw("The SMS gateway is switched off.")
	batch = batch or secrets.token_hex(6)
	names = []
	seen = set()
	for r in recipients:
		number, _ = nums.normalize(r.get("number"))
		if not number or number in seen:
			continue
		seen.add(number)
		doc = frappe.get_doc({
			"doctype": "SMS List", "send_batch": batch, "number": number, "text": text,
			"recipient_type": r.get("recipient_type"), "recipient": r.get("recipient"),
			"typed_number": cint(r.get("typed")),
			"customer_name": customer_for(r.get("recipient_type"), r.get("recipient"), reference_doctype, reference_name), "how_made": how_made, "template": template,
			"reference_doctype": reference_doctype, "reference_name": reference_name,
			"link_kind": link_kind, "reply_link": reply_link, "status": "Queued",
			"next_try_at": now_datetime(), "sent_by": frappe.session.user,
		})
		doc.flags.gateway_write = True
		doc.insert(ignore_permissions=True)
		names.append(doc.name)
		bad = unreachable_link(text)
		if bad:  # fail now with a clear reason; the provider would refuse it and nobody could open the link anyway
			_fail(doc.name, f"The message has a link to {bad}, which a phone cannot open. "
				"Set the site's host_name to its public URL.")
	if names and not frappe.flags.in_test:
		frappe.enqueue("erpnext.sms_gateway.gateway.send_due", queue="short", enqueue_after_commit=True)
	return names


def _set(name, **vals):
	frappe.db.set_value("SMS List", name, vals, update_modified=False)


def _timeline(msg):
	if not (msg.reference_doctype and msg.reference_name):
		return
	try:
		frappe.get_doc({
			"doctype": "Communication", "communication_type": "Communication", "communication_medium": "SMS",
			"sent_or_received": "Sent", "subject": f"SMS to {msg.number}", "content": msg.text,
			"phone_no": msg.number, "reference_doctype": msg.reference_doctype,
			"reference_name": msg.reference_name, "delivery_status": "Sent",
		}).insert(ignore_permissions=True)
	except Exception:
		frappe.log_error("SMS Gateway: could not add timeline entry")


# ------------------------------------------------------------------ sending
def send_due():
	"""Scheduler, every minute: send SMS that are due, then check statuses."""
	if not is_on():
		return
	due = frappe.get_all("SMS List", filters={"status": "Queued", "next_try_at": ["<=", now_datetime()]},
		fields=["name", "send_batch", "text", "tries"], order_by="creation asc", limit=2000)
	groups = {}
	for d in due:
		groups.setdefault((d.send_batch, d.text, d.tries), []).append(d.name)
	for (_, text, tries), names in groups.items():
		for i in range(0, len(names), MAX_PER_REQUEST):
			try:
				_send_group(names[i : i + MAX_PER_REQUEST], text, tries)
			except Exception:  # one bad group must not stop the rest or hide what went wrong
				frappe.log_error("SMS Gateway: send group failed")
				frappe.db.rollback()
	check_due()


def _send_group(names, text, tries):
	provider = pick_provider(tries)
	msgs = [frappe.db.get_value("SMS List", n, ["name", "number", "status", "provider_message_id"], as_dict=True)
		for n in names]
	# never a second send once the provider accepted it [R-056]
	msgs = [m for m in msgs if m.status == "Queued" and not m.provider_message_id]
	if not msgs:
		return
	if not provider:
		for m in msgs:
			_fail(m.name, "no active provider")
		return
	try:
		results = get_adapter(provider).send(provider, [m.number for m in msgs], text)
	except ProviderError as e:
		for m in msgs:
			_handle_error(m.name, str(e), e.retryable)
		return
	except Exception as e:
		frappe.log_error("SMS Gateway send")
		for m in msgs:
			_handle_error(m.name, "provider unreachable", True)
		return
	by_number = {r["number"]: r for r in results}
	for m in msgs:
		r = by_number.get(m.number) or {"ok": False, "error": "no result", "retryable": True}
		if r["ok"]:
			now = now_datetime()
			_set(m.name, status="Sent", provider=provider.name, provider_message_id=r["message_id"],
				sent_at=now, tries=tries + 1, next_try_at=None, error=None,
				next_check_at=add_to_date(now, minutes=CHECK_MINUTES[0]), checks_made=0)
			_timeline(frappe.get_doc("SMS List", m.name))
		else:
			_handle_error(m.name, r["error"], r.get("retryable", False))


def _handle_error(name, error, retryable):
	if not retryable:
		return _fail(name, error)
	tries = cint(frappe.db.get_value("SMS List", name, "tries")) + 1
	if tries > cint(settings().retries):
		return _fail(name, error, tries=tries)
	_set(name, tries=tries, error=error,
		next_try_at=add_to_date(now_datetime(), minutes=RETRY_MINUTES[min(tries, len(RETRY_MINUTES)) - 1]))


def _fail(name, error, tries=None):
	vals = {"status": "Failed", "error": error, "next_try_at": None}
	if tries is not None:
		vals["tries"] = tries
	_set(name, **vals)
	from erpnext.sms_gateway.order_confirmation import on_sms_final_status
	on_sms_final_status(name)


# ------------------------------------------------------------------ status checks
def check_due():
	rows = frappe.get_all("SMS List", filters={"status": "Sent", "next_check_at": ["<=", now_datetime()]},
		fields=["name", "provider", "provider_message_id", "checks_made", "sent_at"], limit=2000)
	limit = min(max(cint(settings().status_checks), 1), 8)
	for r in rows:
		try:
			provider = frappe.get_doc("SMS Provider", r.provider)
			status = get_adapter(provider).get_status(provider, r.provider_message_id)
		except Exception:
			status = "Pending"
		checks = cint(r.checks_made) + 1
		if status in ("Delivered", "Undelivered"):
			_set(r.name, status=status, checks_made=checks, next_check_at=None)
			if status == "Undelivered":
				from erpnext.sms_gateway.order_confirmation import on_sms_final_status
				on_sms_final_status(r.name)
		elif checks >= limit:
			_set(r.name, status="Unknown", checks_made=checks, next_check_at=None)
			from erpnext.sms_gateway.order_confirmation import on_sms_final_status
			on_sms_final_status(r.name)
		else:
			_set(r.name, checks_made=checks,
				next_check_at=add_to_date(r.sent_at, minutes=CHECK_MINUTES[min(checks, len(CHECK_MINUTES) - 1)]))


# ------------------------------------------------------------------ balance
def read_balances():
	"""Hourly. One alert per fall below the level [R-012]."""
	level = float(settings().low_credit_level or 0)
	for p in _providers_in_order():
		try:
			bal = get_adapter(p).get_balance(p)
		except Exception:
			frappe.log_error("SMS Gateway balance")
			continue
		below = bal < level
		frappe.db.set_value("SMS Provider", p.name, {"balance": bal, "balance_read_at": now_datetime()},
			update_modified=False)
		if below and not p.low_credit_alerted:
			frappe.db.set_value("SMS Provider", p.name, "low_credit_alerted", 1, update_modified=False)
			alert_users(LOW_CREDIT_ROLES, f"SMS credit is low on {p.name}: {bal:g} left (level {level:g}). Top up soon.")
		elif not below and p.low_credit_alerted:
			frappe.db.set_value("SMS Provider", p.name, "low_credit_alerted", 0, update_modified=False)


def alert_users(roles, text, doctype=None, name=None):
	"""Bell notification for holders of roles, plus a Raven message when Raven is installed."""
	users = set()
	for role in roles:
		users |= {u for u in frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"},
			pluck="parent") if u not in ("Administrator", "Guest")}
	for u in users:
		if not frappe.db.get_value("User", u, "enabled"):
			continue
		frappe.get_doc({"doctype": "Notification Log", "for_user": u, "subject": text, "type": "Alert",
			"document_type": doctype, "document_name": name}).insert(ignore_permissions=True)
	raven_post(text)


def raven_post(text):
	"""Post to Raven when installed. Spike result: Raven is not installed on this site, so this is a no-op here."""
	if "raven" not in frappe.get_installed_apps():
		return
	try:
		channel = frappe.db.get_value("Raven Channel", {"channel_name": "sms-gateway"}, "name")
		if channel:
			frappe.get_doc({"doctype": "Raven Message", "channel_id": channel, "text": text,
				"message_type": "Text"}).insert(ignore_permissions=True)
	except Exception:
		frappe.log_error("SMS Gateway raven post")


# ------------------------------------------------------------------ Frappe send_sms hook [R-001]
def send_sms_hook(receiver_list, msg, sender_name="", success_msg=True):
	"""Receives numbers and text, not the document."""
	if isinstance(receiver_list, str):
		import json
		try:
			receiver_list = json.loads(receiver_list)
		except ValueError:
			receiver_list = [receiver_list]
	if not is_on():
		return _send_with_sms_settings(receiver_list, msg, success_msg)
	names = queue_sms([{"number": n, "typed": 1} for n in receiver_list], msg, how_made="Automatic")
	if success_msg and names:
		frappe.msgprint(f"{len(names)} SMS queued.", alert=True)
	return names


def _send_with_sms_settings(receiver_list, msg, success_msg):
	"""Gateway switched off: behave as if this hook did not exist and use Frappe's SMS Settings."""
	from frappe.core.doctype.sms_settings.sms_settings import send_via_gateway, validate_receiver_nos

	receiver_list = validate_receiver_nos(receiver_list)
	arg = {"receiver_list": receiver_list, "message": frappe.safe_decode(msg).encode("utf-8"), "success_msg": success_msg}
	if frappe.db.get_single_value("SMS Settings", "sms_gateway_url"):
		send_via_gateway(arg)
	else:
		frappe.msgprint(frappe._("Please Update SMS Settings"))
