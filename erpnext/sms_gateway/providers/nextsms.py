"""NextSMS v2 adapter. Built and unit-tested against recorded, made-up responses only.
The delivery callback is not used; status comes from our own reports request [R-010]."""
import frappe
import requests

from erpnext.sms_gateway.numbers import provider_form
from erpnext.sms_gateway.providers import ProviderError, env_value

HOST = "https://messaging-service.co.tz"
TIMEOUT = 20


def _headers(provider):
	token = env_value("NEXTSMS_API_KEY") or provider.get_password("api_token", raise_exception=False)
	if not token:
		raise ProviderError("NextSMS needs NEXTSMS_API_KEY in .env (or the Api Token field)", retryable=False)
	return {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"}


def _call(method, path, provider, **kw):
	try:
		r = requests.request(method, HOST + path, headers=_headers(provider), timeout=TIMEOUT, **kw)
	except requests.RequestException as e:
		raise ProviderError("provider unreachable", retryable=True) from e
	if r.status_code >= 500 or r.status_code == 429:
		raise ProviderError(f"provider error {r.status_code}", retryable=True)
	if r.status_code in (401, 403):
		raise ProviderError("provider refused the credentials", retryable=False)
	try:
		return r.status_code, r.json()
	except ValueError as e:
		raise ProviderError("provider sent an unreadable reply", retryable=True) from e


def build_send_body(provider, numbers, text):
	return {"from": provider.sender_id,
		"messages": [{"to": provider_form(n), "text": text} for n in numbers]}


def parse_send_response(numbers, data):
	"""Map the reply to one result per number."""
	by_to = {}
	for m in (data or {}).get("messages", []):
		by_to[str(m.get("to", ""))] = m
	out = []
	for n in numbers:
		m = by_to.get(provider_form(n))
		if not m:
			out.append({"number": n, "ok": False, "message_id": None, "error": "no result for number", "retryable": True})
			continue
		group = ((m.get("status") or {}).get("groupName") or "").upper()
		if group in ("REJECTED", "UNDELIVERABLE", "INVALID"):
			out.append({"number": n, "ok": False, "message_id": None,
				"error": (m.get("status") or {}).get("description") or group.title(), "retryable": False})
		else:
			out.append({"number": n, "ok": True, "message_id": str(m.get("messageId")), "error": None, "retryable": False})
	return out


def send(provider, numbers, text):
	from erpnext.sms_gateway.providers import MAX_PER_REQUEST
	results = []
	for i in range(0, len(numbers), MAX_PER_REQUEST):
		chunk = numbers[i : i + MAX_PER_REQUEST]
		_, data = _call("POST", "/api/sms/v2/text/multi", provider, json=build_send_body(provider, chunk, text))
		results += parse_send_response(chunk, data)
	return results


def parse_status(data):
	res = (data or {}).get("results") or []
	if not res:
		return "Pending"
	group = ((res[0].get("status") or {}).get("groupName") or "").upper()
	if group == "DELIVERED":
		return "Delivered"
	if group in ("UNDELIVERABLE", "REJECTED", "EXPIRED"):
		return "Undelivered"
	return "Pending"


def get_status(provider, message_id):
	_, data = _call("GET", "/api/v2/reports", provider, params={"messageId": message_id})
	return parse_status(data)


def get_balance(provider):
	_, data = _call("GET", "/api/v2/balance", provider)
	return float(data.get("sms_balance", data.get("balance", 0)))
