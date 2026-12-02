# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# For license information, please see license.txt

from unittest.mock import Mock, patch

import frappe
from frappe.tests import UnitTestCase

from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice
from erpnext.controllers.accounts_controller import AccountsController


class TestPriceListCurrency(UnitTestCase):
	def test_pos_profile_refreshes_invoice_rate_when_currency_changes(self):
		invoice = Mock(
			is_pos=1,
			account_for_change_amount="Cash Account",
			pos_profile="CDF POS",
			customer=None,
			company="Test Company",
			meta=Mock(),
			posting_date="2026-09-18",
			selling_price_list="USD Price List",
			price_list_currency="USD",
			plc_conversion_rate=1,
			company_currency="USD",
			currency="USD",
			conversion_rate=1,
			items=[],
			taxes=[],
			tc_name=None,
			terms=None,
			taxes_and_charges=None,
		)
		invoice.flags.ignore_pos_profile = False
		invoice.get.side_effect = lambda field: getattr(invoice, field)
		invoice.set.side_effect = lambda field, value: setattr(invoice, field, value)
		profile = frappe._dict(
			name="CDF POS",
			currency="CDF",
			company="Test Company",
			selling_price_list="CDF Price List",
		)

		with (
			patch(
				"erpnext.accounts.doctype.sales_invoice.sales_invoice.frappe.get_doc", return_value=profile
			),
			patch("erpnext.accounts.doctype.sales_invoice.sales_invoice.update_multi_mode_option"),
			patch("erpnext.controllers.accounts_controller.frappe") as mock_frappe,
			patch(
				"erpnext.controllers.accounts_controller.get_exchange_rate", return_value=0.000444444
			) as exchange_rate,
		):
			mock_frappe.db.get_value.return_value = "CDF"
			SalesInvoice.set_pos_fields(invoice)
			AccountsController.set_price_list_currency(invoice, "Selling")
			self.assertEqual(invoice.currency, "CDF")
			self.assertEqual(invoice.price_list_currency, "CDF")
			self.assertEqual(invoice.plc_conversion_rate, 0.000444444)
			self.assertEqual(invoice.conversion_rate, 0.000444444)
			self.assertEqual(exchange_rate.call_count, 1)

			invoice.conversion_rate = 0.0005
			exchange_rate.reset_mock()
			SalesInvoice.set_pos_fields(invoice)
			AccountsController.set_price_list_currency(invoice, "Selling")
			self.assertEqual(invoice.conversion_rate, 0.0005)
			exchange_rate.assert_not_called()

			profile.currency = "USD"
			SalesInvoice.set_pos_fields(invoice)
			AccountsController.set_price_list_currency(invoice, "Selling")
			self.assertEqual(invoice.currency, "USD")
			self.assertEqual(invoice.conversion_rate, 1)
			self.assertEqual(invoice.plc_conversion_rate, 0.0005)

	def test_price_list_currency_transition(self):
		cases = (
			("USD", "CDF", 1, 0.0004, False),
			("EUR", "CDF", 1.2, 0.0004, False),
			("USD", "EUR", 1, 0.000444444, True),
			("CDF", "USD", 0.000444444, 1, False),
			("CDF", "CDF", 0.0005, 0.0004, False),
			("CDF", "CDF", 0, 0.0004, False),
			(None, "CDF", 0.0005, 0.0004, False),
		)
		for direction in ("Selling", "Buying"):
			for previous_currency, currency, previous_rate, expected_rate, fetch_rate in cases:
				with self.subTest(
					direction=direction,
					previous_currency=previous_currency,
					currency=currency,
					previous_rate=previous_rate,
				):
					doc = frappe._dict(
						meta=Mock(),
						posting_date="2026-09-18",
						selling_price_list="New Selling Price List",
						buying_price_list="New Buying Price List",
						price_list_currency=previous_currency,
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
						mock_frappe.db.get_single_value.return_value = False
						AccountsController.set_price_list_currency(doc, direction)
						self.assertEqual(doc.price_list_currency, currency)
						self.assertEqual(doc.plc_conversion_rate, expected_rate)
						self.assertEqual(doc.conversion_rate, 0.0004)
						if fetch_rate:
							exchange_rate.assert_called_once_with(
								currency, "USD", "2026-09-18", f"for_{direction.lower()}"
							)
						else:
							exchange_rate.assert_not_called()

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
				ctx = frappe._dict(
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
					get_price_list_currency_and_exchange_rate(ctx)
					rate.assert_called_once_with("EUR", "USD", "2026-09-18", expected_side)
