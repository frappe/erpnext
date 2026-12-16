"""Test-only stand-in provider. Records requests, returns made-up IDs, and can be scripted.
State is kept in DefaultValue rows so it is shared across workers and rolled back by tests."""
import json

import frappe

from erpnext.sms_gateway.providers import ProviderError

KEY = "sms_gateway_stand_in_state"
DEFAULT = {"down": 0, "refuse_sender": False, "refuse_numbers": [], "pending": False,
	"undelivered": [], "balance": 5000.0, "requests": [], "counter": 0}


def state() -> dict:
	raw = frappe.db.get_default(KEY)
	s = json.loads(raw) if raw else {}
	return {**json.loads(json.dumps(DEFAULT)), **s}


def save(s: dict):
	s["requests"] = s["requests"][-200:]
	frappe.db.set_default(KEY, json.dumps(s))


def configure(**kw):
	s = state()
	s.update(kw)
	save(s)


def reset():
	save(json.loads(json.dumps(DEFAULT)))


def requests() -> list:
	return state()["requests"]


def send(provider, numbers, text):
	s = state()
	s["requests"].append({"kind": "send", "numbers": list(numbers), "text": text, "sender": provider.sender_id})
	if s["down"] > 0:
		s["down"] -= 1
		save(s)
		raise ProviderError("provider unreachable", retryable=True)
	if s["refuse_sender"]:
		save(s)
		raise ProviderError("sender ID refused", retryable=False)
	out = []
	for n in numbers:
		if n in s["refuse_numbers"] or n.lstrip("+") in s["refuse_numbers"]:
			out.append({"number": n, "ok": False, "message_id": None, "error": "number refused", "retryable": False})
		else:
			s["counter"] += 1
			out.append({"number": n, "ok": True, "message_id": f"STANDIN-{s['counter']:06d}", "error": None, "retryable": False})
	save(s)
	return out


def get_status(provider, message_id):
	s = state()
	s["requests"].append({"kind": "status", "message_id": message_id})
	save(s)
	if message_id in s["undelivered"]:
		return "Undelivered"
	return "Pending" if s["pending"] else "Delivered"


def get_balance(provider):
	return float(state()["balance"])
