"""Beem Africa SMS adapter, written from https://docs.beem.africa (send, balance, delivery reports).
Not yet run against the live API. Keys: BEEM_API_KEY and BEEM_SECRET_KEY from the environment or <bench>/.env; if unset, the
provider's Api Token and Secret Key fields.
Beem's send reply has counts but no per-recipient result, so a batch is accepted or refused as a whole,
and the message id we keep is "<request_id>:<number>" because the status call needs both."""
import base64

import requests

from erpnext.sms_gateway.numbers import provider_form
from erpnext.sms_gateway.providers import ProviderError, env_value

SEND_URL = "https://apisms.beem.africa/v1/send"
BALANCE_URL = "https://apisms.beem.africa/public/v1/vendors/balance"
REPORT_URL = "https://dlrapi.beem.africa/public/v1/delivery-reports"
TIMEOUT = 20
GSM_ENCODING = 0

# Beem reply codes that will not get better by retrying.
FINAL_CODES = {101, 102, 104, 109, 110, 111, 112, 113, 114, 115, 116, 117, 118, 119, 120, 121, 122, 123}
ERRORS = {101: "invalid phone number", 102: "insufficient Beem balance", 109: "invalid or empty message",
	110: "message has unsupported special characters", 111: "invalid sender ID",
	114: "too many recipients in one request", 120: "provider refused the credentials"}


def _headers(provider):
	key = env_value("BEEM_API_KEY") or provider.get_password("api_token", raise_exception=False)
	secret = env_value("BEEM_SECRET_KEY") or provider.get_password("secret_key", raise_exception=False)
	if not key or not secret:
		raise ProviderError("Beem needs BEEM_API_KEY and BEEM_SECRET_KEY in .env (or the Api Token and Secret Key fields)", retryable=False)
	token = base64.b64encode(f"{key}:{secret}".encode()).decode()
	return {"Authorization": f"Basic {token}", "Content-Type": "application/json", "Accept": "application/json"}


def _call(method, url, provider, **kw):
	try:
		r = requests.request(method, url, headers=_headers(provider), timeout=TIMEOUT, **kw)
	except requests.RequestException as e:
		raise ProviderError("provider unreachable", retryable=True) from e
	if r.status_code >= 500 or r.status_code == 429:
		raise ProviderError(f"provider error {r.status_code}", retryable=True)
	try:
		data = r.json()
	except ValueError as e:
		if r.status_code == 403:
			# Beem's firewall answers with an HTML page, e.g. for a link to localhost; retrying cannot help
			raise ProviderError("Beem blocked the message (403); check it for a localhost or private link", retryable=False) from e
		if r.status_code == 404:
			return r.status_code, None
		raise ProviderError("provider sent an unreadable reply", retryable=True) from e
	if r.status_code in (401, 403) or (isinstance(data, dict) and data.get("code") == 120):
		raise ProviderError("provider refused the credentials", retryable=False)
	return r.status_code, data


def build_send_body(provider, numbers, text):
	return {"source_addr": provider.sender_id, "schedule_time": "", "encoding": GSM_ENCODING, "message": text,
		"recipients": [{"recipient_id": i + 1, "dest_addr": provider_form(n)} for i, n in enumerate(numbers)]}


def parse_send_response(numbers, data):
	"""One result per number. Beem accepts or refuses the whole request."""
	data = data if isinstance(data, dict) else {}
	code = data.get("code")
	if data.get("successful") and cint_(data.get("valid")) > 0:
		rid = str(data.get("request_id"))
		return [{"number": n, "ok": True, "message_id": f"{rid}:{provider_form(n)}", "error": None,
			"retryable": False} for n in numbers]
	if code == 103 or code is None:
		raise ProviderError(data.get("message") or "provider did not accept the request", retryable=True)
	err = ERRORS.get(code) or data.get("message") or f"provider refused the request (code {code})"
	if code in (111, 102, 120):
		raise ProviderError(err, retryable=False)
	retryable = code not in FINAL_CODES
	return [{"number": n, "ok": False, "message_id": None, "error": err, "retryable": retryable} for n in numbers]


def cint_(v):
	try:
		return int(v or 0)
	except (TypeError, ValueError):
		return 0


def send(provider, numbers, text):
	from erpnext.sms_gateway.providers import MAX_PER_REQUEST
	results = []
	for i in range(0, len(numbers), MAX_PER_REQUEST):
		chunk = numbers[i : i + MAX_PER_REQUEST]
		_, data = _call("POST", SEND_URL, provider, json=build_send_body(provider, chunk, text))
		results += parse_send_response(chunk, data)
	return results


def parse_status(data):
	rows = data if isinstance(data, list) else []
	if not rows:
		return "Pending"
	status = str((rows[0] or {}).get("status", "")).upper()
	if status == "DELIVERED":
		return "Delivered"
	if status == "UNDELIVERED":
		return "Undelivered"
	return "Pending"


def get_status(provider, message_id):
	request_id, _, dest = str(message_id).partition(":")
	code, data = _call("GET", REPORT_URL, provider, params={"request_id": request_id, "dest_addr": dest})
	if code == 404:
		return "Pending"
	return parse_status(data)


def get_balance(provider):
	_, data = _call("GET", BALANCE_URL, provider)
	try:
		return float(data["data"]["credit_balance"])
	except (KeyError, TypeError, ValueError) as e:
		raise ProviderError("provider sent an unreadable balance", retryable=True) from e
