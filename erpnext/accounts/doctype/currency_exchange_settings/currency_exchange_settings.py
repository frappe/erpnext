# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from math import isfinite
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import escape_html, flt, nowdate

import erpnext


class CurrencyExchangeSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.currency_exchange_settings_details.currency_exchange_settings_details import (
			CurrencyExchangeSettingsDetails,
		)
		from erpnext.accounts.doctype.currency_exchange_settings_result.currency_exchange_settings_result import (
			CurrencyExchangeSettingsResult,
		)

		access_key: DF.Password | None
		api_endpoint: DF.Data
		disabled: DF.Check
		req_params: DF.Table[CurrencyExchangeSettingsDetails]
		result_key: DF.Table[CurrencyExchangeSettingsResult]
		service_provider: DF.Literal["frankfurter.dev", "exchangerate.host", "frankfurter.dev - v2", "Custom"]
		url: DF.Data | None
		use_http: DF.Check
	# end: auto-generated types

	def validate(self):
		self.set_parameters_and_result()
		if frappe.in_test or frappe.flags.in_install or frappe.flags.in_setup_wizard:
			return
		self.check_provider()

	def on_update(self):
		def clear_rates():
			frappe.cache.delete_keys("currency_exchange_rate_")

		clear_rates()
		# Concurrent lookups can cache old provider rates before this save commits.
		frappe.db.after_commit.add(clear_rates)

	def set_parameters_and_result(self):
		if self.service_provider == "exchangerate.host":
			if not self.access_key:
				frappe.throw(
					_("Access Key is required for Service Provider: {0}").format(
						frappe.bold(self.service_provider)
					)
				)

			self.set("result_key", [])
			self.set("req_params", [])

			self.api_endpoint = get_api_endpoint(self.service_provider, self.use_http)
			self.append("result_key", {"key": "result"})
			self.append("req_params", {"key": "amount", "value": "1"})
			self.append("req_params", {"key": "date", "value": "{transaction_date}"})
			self.append("req_params", {"key": "from", "value": "{from_currency}"})
			self.append("req_params", {"key": "to", "value": "{to_currency}"})
		elif self.service_provider in ("frankfurter.dev", "frankfurter.app"):
			self.set("result_key", [])
			self.set("req_params", [])

			self.api_endpoint = get_api_endpoint(self.service_provider, self.use_http)
			self.append("result_key", {"key": "rates"})
			self.append("result_key", {"key": "{to_currency}"})
			self.append("req_params", {"key": "base", "value": "{from_currency}"})
			self.append("req_params", {"key": "symbols", "value": "{to_currency}"})

		elif self.service_provider == "frankfurter.dev - v2":
			self.set("result_key", [])
			self.set("req_params", [])

			self.api_endpoint = get_api_endpoint(self.service_provider, self.use_http)
			self.append("result_key", {"key": "rate"})
			self.append("req_params", {"key": "date", "value": "{transaction_date}"})

	def check_provider(self):
		"""Warn, but still save: a provider may have no rate for this pair or for today."""
		if self.disabled:
			return

		import requests

		self.url = None
		try:
			response, value = self.validate_parameters()
			self.validate_result(response, value)
		except (requests.exceptions.RequestException, ValueError) as e:
			args = self.get_test_args()
			frappe.msgprint(
				_("Settings are saved, but no exchange rate was found for {0} to {1} on {2}: {3}").format(
					args["from_currency"], args["to_currency"], args["transaction_date"], get_error_reason(e)
				),
				title=_("Exchange Rate Check Failed"),
				indicator="orange",
			)

	def get_test_args(self):
		"""Test the provider with a pair the default company actually needs, not a fixed USD to INR."""
		to_currency = erpnext.get_default_currency() or "INR"
		from_currency = "EUR" if to_currency == "USD" else "USD"
		return {"transaction_date": nowdate(), "from_currency": from_currency, "to_currency": to_currency}

	def validate_parameters(self):
		import requests

		args = self.get_test_args()
		params = {}
		for row in self.req_params:
			params[row.key] = row.value.format(**args)
		params.update(get_auth_params(self))

		api_url = self.api_endpoint.format(**args)

		response = requests.get(
			api_url, params=params, timeout=frappe.conf.get("currency_exchange_request_timeout") or 10
		)
		response.raise_for_status()
		value = response.json()

		return response, value

	def validate_result(self, response, value):
		args = self.get_test_args()
		try:
			for key in self.result_key:
				value = get_result_value(value, str(key.key).format(**args))
		except Exception as e:
			raise ValueError(_("Invalid result key. Response:") + " " + response.text) from e
		# Same conversion as the real lookup, so numeric text like "1.4257" is accepted.
		rate = 0 if isinstance(value, bool) else flt(value)
		if not isfinite(rate) or rate <= 0:
			raise ValueError(_("Returned exchange rate must be a positive finite number."))

		self.url = remove_access_key(response.url)


def get_error_reason(error: Exception) -> str:
	"""Describe a failed check without the request URL, which can contain the access key."""
	import requests

	if isinstance(error, requests.exceptions.HTTPError):
		return f"{error.response.status_code} {escape_html(error.response.reason or '')}"
	if isinstance(error, requests.exceptions.RequestException):
		return type(error).__name__
	return escape_html(str(error))


def get_result_value(value, key: str):
	"""Step into the response by one result key; a number picks an item from a list."""
	if isinstance(value, list):
		return value[int(key)]
	return value[key]


def get_auth_params(settings: "CurrencyExchangeSettings") -> dict:
	"""Return the provider's access key, which is kept out of the stored request parameters."""
	if settings.service_provider == "exchangerate.host":
		return {"access_key": settings.get_password("access_key")}
	return {}


def remove_access_key(url: str) -> str:
	parts = urlsplit(url)
	query = [
		(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "access_key"
	]
	return urlunsplit(parts._replace(query=urlencode(query)))


@frappe.whitelist()
def get_api_endpoint(service_provider: str | None = None, use_http: bool = False):
	if service_provider and service_provider in [
		"exchangerate.host",
		"frankfurter.dev",
		"frankfurter.app",
		"frankfurter.dev - v2",
	]:
		if service_provider == "exchangerate.host":
			api = "api.exchangerate.host/convert"
		elif service_provider == "frankfurter.app":
			api = "api.frankfurter.app/{transaction_date}"
		elif service_provider == "frankfurter.dev":
			api = "api.frankfurter.dev/v1/{transaction_date}"
		elif service_provider == "frankfurter.dev - v2":
			api = "api.frankfurter.dev/v2/rate/{from_currency}/{to_currency}"

		protocol = "https://"
		if use_http:
			protocol = "http://"

		return protocol + api
	return None
