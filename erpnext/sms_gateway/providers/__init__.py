"""Provider layer. Nothing outside this package names a provider [R-044].

Every adapter exposes:
  send(provider, numbers, text) -> list[dict(number, ok, message_id, error, retryable)]
  get_status(provider, message_id) -> "Delivered" | "Undelivered" | "Pending"
  get_balance(provider) -> float
"""
import importlib
import os
import pkgutil

import frappe

# Built-in adapters. More are found automatically (any module in this package that has
# send/get_status/get_balance, name = file name) or registered by other apps in hooks.py:
#   sms_gateway_adapters = {"beem": "my_app.sms.beem"}
ADAPTERS = {"nextsms": "erpnext.sms_gateway.providers.nextsms", "stand_in": "erpnext.sms_gateway.providers.stand_in"}
_REQUIRED = ("send", "get_status", "get_balance")
MAX_PER_REQUEST = 500


class ProviderError(Exception):
	def __init__(self, message, retryable=True):
		super().__init__(message)
		self.retryable = retryable


def env_value(name):
	"""A secret from the process environment, else from <bench>/.env (KEY=value lines)."""
	if os.environ.get(name):
		return os.environ[name]
	path = os.path.join(frappe.utils.get_bench_path(), ".env")
	if os.path.exists(path):
		with open(path) as f:
			for line in f:
				k, sep, v = line.strip().partition("=")
				if sep and k.strip() == name:
					return v.strip().strip("\"'")
	return None


def stand_in_allowed() -> bool:
	return bool(frappe.conf.get("sms_gateway_stand_in"))


def get_adapters() -> dict:
	"""name -> module path, from built-ins, drop-in modules and the sms_gateway_adapters hook."""
	found = dict(ADAPTERS)
	for m in pkgutil.iter_modules(__path__):
		if not m.name.startswith("_"):
			found.setdefault(m.name, f"{__name__}.{m.name}")
	for hooked in frappe.get_hooks("sms_gateway_adapters"):
		if isinstance(hooked, dict):
			found.update(hooked)
	return found


def _key(name) -> str:
	return "".join(ch for ch in (name or "").lower() if ch.isalnum())


def adapter_names() -> list:
	return sorted(n for n in get_adapters() if n != "stand_in" or stand_in_allowed())


def adapter_name_for(adapter) -> str | None:
	"""Match the Adapter text to an adapter: 'NextSMS' -> nextsms, 'Stand-in' -> stand_in
	(case, spaces and dashes are ignored)."""
	for n in get_adapters():
		if _key(n) == _key(adapter):
			return n
	return None


def get_adapter(provider):
	name = adapter_name_for(provider.adapter or provider.provider_name)
	if name == "stand_in" and not stand_in_allowed():
		frappe.throw("The stand-in provider is not allowed on this site.")
	if not name:
		frappe.throw(f"No SMS adapter for provider '{provider.name}'. Set Adapter to one of: "
			f"{', '.join(adapter_names())}")
	module = importlib.import_module(get_adapters()[name])
	missing = [f for f in _REQUIRED if not callable(getattr(module, f, None))]
	if missing:
		frappe.throw(f"SMS adapter '{name}' is missing: {', '.join(missing)}")
	return module
