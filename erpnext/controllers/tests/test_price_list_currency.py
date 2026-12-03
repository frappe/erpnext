# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# For license information, please see license.txt

from unittest.mock import Mock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from erpnext.controllers.accounts_controller import AccountsController


class TestPriceListCurrency(FrappeTestCase):
	def test_price_list_rate_follows_document_rate_for_same_currency(self):
		cases = (
			("CDF", 0, 0.0004, False),
			("CDF", 0.0005, 0.0004, False),
			("EUR", 0, 0.000444444, True),
		)
		for currency, previous_rate, expected_rate, fetch_rate in cases:
			with self.subTest(currency=currency, previous_rate=previous_rate):
				doc = frappe._dict(
					meta=Mock(),
					posting_date="2026-09-18",
					selling_price_list="New Selling Price List",
					plc_conversion_rate=previous_rate,
					company_currency="USD",
					currency="CDF",
					conversion_rate=0.0004,
				)
				with (
					patch("erpnext.controllers.accounts_controller.frappe") as mock_frappe,
					patch(
						"erpnext.controllers.accounts_controller.get_exchange_rate",
						return_value=0.000444444,
					) as exchange_rate,
				):
					mock_frappe.db.get_value.return_value = currency
					AccountsController.set_price_list_currency(doc, "Selling")
					self.assertEqual(doc.plc_conversion_rate, expected_rate)
					self.assertEqual(doc.conversion_rate, 0.0004)
					self.assertEqual(exchange_rate.called, fetch_rate)

	def test_price_list_rate_side_follows_doctype(self):
		from erpnext.stock.get_item_details import get_price_list_currency_and_exchange_rate

		cases = {
			"Supplier Quotation": "for_buying",
			"Material Request": "for_buying",
			"POS Invoice": "for_selling",
			"Sales Invoice": "for_selling",
		}
		for doctype, expected_side in cases.items():
			with self.subTest(doctype=doctype):
				args = frappe._dict(
					doctype=doctype,
					price_list="Any",
					company="Any",
					transaction_date="2026-09-18",
				)
				with (
					patch(
						"erpnext.stock.get_item_details.get_price_list_details",
						return_value={"currency": "EUR"},
					),
					patch("erpnext.stock.get_item_details.get_company_currency", return_value="USD"),
					patch("erpnext.stock.get_item_details.get_exchange_rate", return_value=1.1) as rate,
				):
					get_price_list_currency_and_exchange_rate(args)
					rate.assert_called_once_with("EUR", "USD", "2026-09-18", expected_side)
