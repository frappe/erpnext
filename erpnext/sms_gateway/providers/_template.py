"""Template for a new SMS adapter (e.g. Beem, Briq). Copy to providers/<name>.py (lower-case,
no leading underscore) and then create an SMS Provider with Adapter = <name>. Use provider.get_password("secret_key") for the secret. Or keep it in
another app and register it in that app's hooks.py:
    sms_gateway_adapters = {"beem": "my_app.sms.beem"}
Raise ProviderError(msg, retryable=True/False) for failures."""
from erpnext.sms_gateway.providers import ProviderError  # noqa: F401


def send(provider, numbers, text):
	"""-> [{"number", "ok", "message_id", "error", "retryable"}] one per number.
	Use provider.get_password("api_token") and provider.sender_id."""
	raise NotImplementedError


def get_status(provider, message_id):
	"""-> "Delivered" | "Undelivered" | "Pending" """
	raise NotImplementedError


def get_balance(provider) -> float:
	raise NotImplementedError
