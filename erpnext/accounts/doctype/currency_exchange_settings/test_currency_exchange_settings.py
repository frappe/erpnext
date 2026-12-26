# Copyright (c) 2021, Wahni Green Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt
from fnmatch import fnmatch
from unittest.mock import Mock, patch

import frappe
from frappe.tests import UnitTestCase
from frappe.utils import CallbackManager
from frappe.utils.redis_wrapper import RedisWrapper

from erpnext.accounts.doctype.currency_exchange_settings.currency_exchange_settings import (
	CurrencyExchangeSettings,
)
from erpnext.setup.utils import get_exchange_rate


class TestCurrencyExchangeSettings(UnitTestCase):
	def test_clear_provider_rates_after_commit(self):
		with patch(
			"erpnext.accounts.doctype.currency_exchange_settings.currency_exchange_settings.frappe"
		) as mock_frappe:
			mock_frappe.db.after_commit = CallbackManager()
			rates = {"currency_exchange_rate_USD_INR": 80}
			mock_frappe.cache.delete_keys.side_effect = lambda *args, **kwargs: rates.clear()

			CurrencyExchangeSettings.on_update(None)

			self.assertEqual(rates, {})
			mock_frappe.cache.delete_keys.assert_called_once_with("currency_exchange_rate_")

			# A concurrent lookup still sees the old settings until the save commits.
			rates["currency_exchange_rate_USD_INR"] = 80
			mock_frappe.db.after_commit.run()

			self.assertEqual(rates, {})
			self.assertEqual(mock_frappe.cache.delete_keys.call_count, 2)
			mock_frappe.cache.delete_keys.assert_called_with("currency_exchange_rate_")

	def test_website_user_can_use_local_rates_but_not_request_provider(self):
		with (
			patch("erpnext.setup.utils.frappe") as mock_frappe,
			patch("erpnext.setup.utils.is_system_user", return_value=False),
			patch("requests.get") as request,
		):
			mock_frappe.PermissionError = frappe.PermissionError
			mock_frappe.throw.side_effect = frappe.PermissionError
			mock_frappe.get_cached_doc.return_value = frappe._dict(allow_stale=1)
			mock_frappe.get_single_value.return_value = 0
			mock_frappe.get_all.return_value = [frappe._dict(exchange_rate=80)]
			self.assertEqual(get_exchange_rate("USD", "INR", "2026-01-01"), 80)
			self.assertEqual(get_exchange_rate("USD", "USD", "2026-01-01"), 1)

			mock_frappe.get_all.return_value = []
			mock_frappe.cache.return_value.get_value.return_value = 81
			self.assertEqual(get_exchange_rate("USD", "INR", "2026-01-01"), 81)

			mock_frappe.cache.return_value.get_value.return_value = None
			with self.assertRaises(frappe.PermissionError):
				get_exchange_rate("USD", "INR", "2026-01-01")
			request.assert_not_called()

	def test_provider_cache_is_isolated_between_sites(self):
		cache = RedisWrapper()
		rates = {}
		settings = frappe._dict(
			allow_stale=1,
			api_endpoint="https://example.com/rates",
			req_params=[],
			result_key=[],
		)
		with (
			patch.object(frappe.local, "conf", frappe._dict(db_name="site_one")),
			patch.object(frappe.local, "cache", {}),
			patch.object(frappe, "cache", cache),
			patch.object(frappe, "db", Mock()) as database,
			patch.object(frappe, "get_all", return_value=[]),
			patch.object(frappe, "get_single_value", return_value=0),
			patch.object(frappe, "get_cached_doc", return_value=settings),
			patch("erpnext.setup.utils.is_system_user", return_value=True),
			patch("requests.get") as request,
			patch.object(cache, "get", side_effect=rates.get),
			patch.object(cache, "set") as store,
			patch.object(
				cache, "keys", side_effect=lambda pattern: [key for key in rates if fnmatch(key, pattern)]
			),
			patch.object(cache, "unlink", side_effect=lambda *keys: [rates.pop(key, None) for key in keys]),
		):
			store.side_effect = lambda name, value, ex: rates.update({name: value})
			request.return_value.json.side_effect = [80, 90]
			self.assertEqual(get_exchange_rate("USD", "INR", "2026-01-01"), 80)
			self.assertEqual(store.call_args.kwargs["ex"], 21600)

			frappe.local.conf.db_name = "site_two"
			self.assertEqual(get_exchange_rate("USD", "INR", "2026-01-01"), 90)
			self.assertEqual(request.call_count, 2)

			frappe.local.conf.db_name = "site_one"
			self.assertEqual(get_exchange_rate("USD", "INR", "2026-01-01"), 80)
			database.after_commit = CallbackManager()
			CurrencyExchangeSettings.on_update(None)
			database.after_commit.run()
			self.assertIsNone(cache.get_value("currency_exchange_rate_2026-01-01:USD:INR"))

			frappe.local.conf.db_name = "site_two"
			self.assertEqual(get_exchange_rate("USD", "INR", "2026-01-01"), 90)
			self.assertEqual(request.call_count, 2)

	def test_validation_uses_default_company_currency_and_list_result_keys(self):
		# Bank of Canada style provider: only quotes rates into CAD and returns them inside a list.
		settings = frappe.get_doc(
			{
				"doctype": "Currency Exchange Settings",
				"service_provider": "Custom",
				"api_endpoint": "https://example.com/FX{from_currency}{to_currency}/json",
				"req_params": [{"key": "start_date", "value": "{transaction_date}"}],
				"result_key": [
					{"key": "observations"},
					{"key": "0"},
					{"key": "FX{from_currency}{to_currency}"},
					{"key": "v"},
				],
			}
		)
		module = "erpnext.accounts.doctype.currency_exchange_settings.currency_exchange_settings"
		with (
			patch(f"{module}.erpnext.get_default_currency", return_value="CAD"),
			patch("requests.get") as request,
		):
			request.return_value.url = "https://example.com/FXUSDCAD/json"
			request.return_value.json.return_value = {"observations": [{"FXUSDCAD": {"v": "1.4257"}}]}
			response, value = settings.validate_parameters()
			settings.validate_result(response, value)

		self.assertEqual(request.call_args.args[0], "https://example.com/FXUSDCAD/json")

		with patch(f"{module}.erpnext.get_default_currency", return_value="USD"):
			args = settings.get_test_args()
		self.assertEqual((args["from_currency"], args["to_currency"]), ("EUR", "USD"))

	def get_custom_settings(self, **kwargs):
		return frappe.get_doc(
			{
				"doctype": "Currency Exchange Settings",
				"service_provider": "Custom",
				"api_endpoint": "https://example.com/json",
				"req_params": [],
				"result_key": [{"key": "observations"}, {"key": "0"}, {"key": "v"}],
				"url": "https://example.com/old",
				**kwargs,
			}
		)

	def test_failed_provider_check_warns_without_blocking_save(self):
		import requests

		not_found = requests.Response()
		not_found.status_code = 404
		not_found.reason = "Not Found"
		not_found.url = "https://example.com/json?access_key=secret"
		no_rate_today = Mock(text='{"observations": []}')
		no_rate_today.json.return_value = {"observations": []}

		for case in (
			{"return_value": no_rate_today},
			{"return_value": not_found},
			{"side_effect": requests.ConnectionError("https://example.com/json?access_key=secret")},
		):
			with (
				self.subTest(case=case),
				patch.object(frappe, "in_test", False),
				patch.object(frappe, "msgprint") as msgprint,
				patch("requests.get", **case),
			):
				settings = self.get_custom_settings()
				settings.validate()
				msgprint.assert_called_once()
				self.assertNotIn("secret", msgprint.call_args.args[0])
				self.assertFalse(settings.url)

	def test_disabled_settings_skip_provider_check(self):
		with patch.object(frappe, "in_test", False), patch("requests.get") as request:
			self.get_custom_settings(disabled=1).validate()
		request.assert_not_called()
