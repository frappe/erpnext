# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt
import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.permissions import add_user_permission
from frappe.utils.response import json_handler

from erpnext.erpnext_integrations.doctype.plaid_settings.plaid_connector import PlaidConnector
from erpnext.erpnext_integrations.doctype.plaid_settings.plaid_settings import (
	add_account_subtype,
	add_account_type,
	add_bank_accounts,
	add_institution,
	enqueue_synchronization,
	get_link_token_for_update,
	get_plaid_accounts_to_link,
	get_plaid_configuration,
	get_transactions,
	link_bank_accounts,
	new_bank_transaction,
	sync_transactions,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestPlaidSettings(ERPNextTestSuite):
	def test_plaid_disabled(self):
		frappe.db.set_single_value("Plaid Settings", "enabled", 0)
		self.assertEqual(get_plaid_configuration(), "disabled")

	def test_add_account_type(self):
		add_account_type("brokerage")
		self.assertEqual(frappe.get_doc("Bank Account Type", "brokerage").name, "brokerage")

	def test_add_account_subtype(self):
		add_account_subtype("loan")
		self.assertEqual(frappe.get_doc("Bank Account Subtype", "loan").name, "loan")

	def test_new_transaction(self):
		if not frappe.db.exists("Bank", "Citi"):
			frappe.get_doc({"doctype": "Bank", "bank_name": "Citi"}).insert()

		bank_accounts = {
			"account": {
				"subtype": "checking",
				"mask": "0000",
				"type": "depository",
				"id": "6GbM6RRQgdfy3lAqGz4JUnpmR948WZFg8DjQK",
				"name": "Plaid Checking",
			},
			"account_id": "6GbM6RRQgdfy3lAqGz4JUnpmR948WZFg8DjQK",
			"link_session_id": "db673d75-61aa-442a-864f-9b3f174f3725",
			"accounts": [
				{
					"type": "depository",
					"subtype": "checking",
					"mask": "0000",
					"id": "6GbM6RRQgdfy3lAqGz4JUnpmR948WZFg8DjQK",
					"name": "Plaid Checking",
				}
			],
			"institution": {"institution_id": "ins_6", "name": "Citi"},
		}

		bank = json.dumps(frappe.get_doc("Bank", "Citi").as_dict(), default=json_handler)
		company = "_Test Company"

		add_bank_accounts(bank_accounts, bank, company)

		transactions = {
			"account_owner": None,
			"category": ["Food and Drink", "Restaurants"],
			"account_id": "b4Jkp1LJDZiPgojpr1ansXJrj5Q6w9fVmv6ov",
			"pending_transaction_id": None,
			"transaction_id": "x374xPa7DvUewqlR5mjNIeGK8r8rl3Sn647LM",
			"unofficial_currency_code": None,
			"name": "INTRST PYMNT",
			"transaction_type": "place",
			"transaction_code": "direct debit",
			"check_number": "3456789",
			"amount": -4.22,
			"location": {
				"city": None,
				"zip": None,
				"store_number": None,
				"lon": None,
				"state": None,
				"address": None,
				"lat": None,
			},
			"payment_meta": {
				"reference_number": None,
				"payer": None,
				"payment_method": None,
				"reason": None,
				"payee": None,
				"ppd_id": None,
				"payment_processor": None,
				"by_order_of": None,
			},
			"date": "2017-12-22",
			"category_id": "13005000",
			"pending": False,
			"iso_currency_code": "USD",
		}

		new_bank_transaction(transactions)

		self.assertEqual(len(frappe.get_all("Bank Transaction")), 1)

	def test_get_transactions_keeps_the_account_filter_on_every_page(self):
		rows = {
			account_id: [
				{"account_id": account_id, "transaction_id": f"{account_id}-{n}"} for n in range(150)
			]
			for account_id in ("acc-1", "acc-2")
		}

		def get_page(access_token, start_date, end_date, account_ids=None, offset=0):
			matching = [row for account_id in account_ids or rows for row in rows[account_id]]
			return {"transactions": matching[offset : offset + 100], "total_transactions": len(matching)}

		connector = PlaidConnector.__new__(PlaidConnector)
		connector.access_token = "access-test"
		connector.client = MagicMock()
		connector.client.Transactions.get.side_effect = get_page

		transactions = connector.get_transactions("2026-01-01", "2026-06-30", account_id="acc-1")
		self.assertEqual(transactions, rows["acc-1"])

	def test_get_transactions_stops_when_transactions_are_removed_between_pages(self):
		rows = [{"account_id": "acc-1", "transaction_id": f"acc-1-{n}"} for n in range(150)]

		def get_page(access_token, start_date, end_date, offset=0):
			if connector.client.Transactions.get.call_count > 5:
				raise RuntimeError("Transactions.get called repeatedly")
			total = 150 if offset == 0 else 149
			return {"transactions": rows[:total][offset : offset + 100], "total_transactions": total}

		connector = PlaidConnector.__new__(PlaidConnector)
		connector.access_token = "access-test"
		connector.client = MagicMock()
		connector.client.Transactions.get.side_effect = get_page

		transactions = connector.get_transactions("2026-01-01", "2026-06-30")
		self.assertEqual(transactions, rows[:149])

	def test_sync_skips_a_failing_transaction(self):
		bank_account = link_test_bank_account("plaid-sync-test")
		rows = [
			make_plaid_transaction("plaid-sync-test", f"plaid-sync-test-{n}", currency)
			for n, currency in enumerate(["INR", "INR", "USD"])
		]

		with (
			patch(f"{PLAID_SETTINGS}.get_transactions", return_value=rows),
			patch("frappe.log_error") as log_error,
		):
			sync_transactions("Citi", bank_account)

		imported = frappe.get_all("Bank Transaction", {"bank_account": bank_account}, pluck="transaction_id")
		self.assertCountEqual(imported, ["plaid-sync-test-0", "plaid-sync-test-1"])
		log_error.assert_called_once()

	def test_linking_does_not_take_over_a_party_bank_account(self):
		if not frappe.db.exists("Bank", "Citi"):
			frappe.get_doc({"doctype": "Bank", "bank_name": "Citi"}).insert()
		party_account = frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": "Plaid plaid-link-test",
				"bank": "Citi",
				"party_type": "Customer",
				"party": "_Test Customer",
			}
		).insert()

		bank_account = link_test_bank_account("plaid-link-test")

		self.assertNotEqual(bank_account, party_account.name)
		self.assertEqual(frappe.db.get_value("Bank Account", bank_account, "company"), "_Test Company")
		self.assertFalse(frappe.db.get_value("Bank Account", party_account.name, "integration_id"))

	def test_scheduled_sync_skips_disabled_accounts(self):
		active_account = link_test_bank_account("plaid-active-test")
		disabled_account = link_test_bank_account("plaid-disabled-test")
		frappe.db.set_value("Bank Account", disabled_account, "disabled", 1)

		with patch("frappe.enqueue") as enqueue:
			enqueue_synchronization()

		synced = [call.kwargs["bank_account"] for call in enqueue.call_args_list]
		self.assertIn(active_account, synced)
		self.assertNotIn(disabled_account, synced)

	def test_access_token_is_kept_out_of_the_bank_record(self):
		token = "access-sandbox-plaid-token-test"
		response = {"institution": {"institution_id": "ins_7", "name": "Plaid Token Test Bank"}}
		with patch(f"{PLAID_SETTINGS}.PlaidConnector") as connector:
			connector.return_value.get_access_token.return_value = token
			add_institution("public-token", response)

		bank = frappe.get_doc("Bank", "Plaid Token Test Bank")
		self.assertNotEqual(frappe.db.get_value("Bank", bank.name, "plaid_access_token"), token)
		self.assertNotIn(token, frappe.as_json(bank.as_dict()))
		self.assertEqual(bank.get_password("plaid_access_token"), token)

		with patch(f"{PLAID_SETTINGS}.PlaidConnector") as connector:
			get_link_token_for_update(bank.name)
			get_transactions(bank.name)

		self.assertEqual([call.args for call in connector.call_args_list], [(token,), (token,)])

	def test_each_account_is_linked_to_its_own_company(self):
		response = make_link_response("Plaid Company Test Bank", ["plaid-company-a", "plaid-company-b"])
		accounts = [
			{"id": "plaid-company-a", "company": "_Test Company"},
			{"id": "plaid-company-b", "company": "_Test Company 1"},
		]

		with patch(f"{PLAID_SETTINGS}.PlaidConnector") as connector:
			connector.return_value.get_access_token.return_value = "access-new"
			bank_accounts = link_bank_accounts("public-token", response, accounts)

		companies = [frappe.db.get_value("Bank Account", name, "company") for name in bank_accounts]
		self.assertEqual(companies, ["_Test Company", "_Test Company 1"])

	def test_relinking_updates_the_existing_bank_account_of_another_company(self):
		existing = link_test_bank_account("plaid-old-id", mask="4321", company="_Test Company 1")
		response = make_link_response("Citi", ["plaid-new-id"], mask="4321")

		data = get_plaid_accounts_to_link(response)
		self.assertEqual(data["accounts"][0]["bank_account"], existing)
		self.assertEqual(data["accounts"][0]["company"], "_Test Company 1")
		self.assertIn(existing, data["linked_bank_accounts"])

		with patch(f"{PLAID_SETTINGS}.PlaidConnector") as connector:
			connector.return_value.get_access_token.return_value = "access-new"
			bank_accounts = link_bank_accounts("public-token", response, data["accounts"])

		self.assertEqual(bank_accounts, [existing])
		self.assertEqual(frappe.db.get_value("Bank Account", existing, "integration_id"), "plaid-new-id")
		self.assertEqual(frappe.db.count("Bank Account", {"mask": "4321"}), 1)

	def test_failed_link_keeps_the_previous_connection(self):
		bank = frappe.get_doc({"doctype": "Bank", "bank_name": "Plaid Keep Test Bank"})
		bank.plaid_access_token = "access-old"
		bank.insert()
		frappe.db.set_value(
			"Account", {"company": "_Test Company 1", "account_type": "Bank", "is_group": 1}, "disabled", 1
		)
		response = make_link_response("Plaid Keep Test Bank", ["plaid-keep-id"])

		with patch(f"{PLAID_SETTINGS}.PlaidConnector") as connector:
			with self.assertRaises(frappe.ValidationError):
				link_bank_accounts(
					"public-token", response, [{"id": "plaid-keep-id", "company": "_Test Company 1"}]
				)

		connector.return_value.get_access_token.assert_not_called()
		self.assertEqual(bank.get_password("plaid_access_token"), "access-old")

	def test_accounts_with_the_same_name_are_linked_separately(self):
		response = make_link_response("Citi", ["plaid-same-1", "plaid-same-2"])
		for account, mask in zip(response["accounts"], ["5551", "5552"], strict=True):
			account.update(name="Plaid Same Name", mask=mask)
		if not frappe.db.exists("Bank", "Citi"):
			frappe.get_doc({"doctype": "Bank", "bank_name": "Citi"}).insert()
		bank = frappe.get_doc("Bank", "Citi").as_dict()
		existing = add_bank_accounts(
			{**response, "accounts": response["accounts"][:1]}, bank, "_Test Company"
		)[0]
		accounts = [
			{"id": "plaid-same-1", "bank_account": existing},
			{"id": "plaid-same-2", "company": "_Test Company"},
		]

		with patch(f"{PLAID_SETTINGS}.PlaidConnector") as connector:
			connector.return_value.get_access_token.return_value = "access-new"
			bank_accounts = link_bank_accounts("public-token", response, accounts)

		self.assertEqual(bank_accounts[0], existing)
		integration_ids = [
			frappe.db.get_value("Bank Account", name, "integration_id") for name in bank_accounts
		]
		self.assertEqual(integration_ids, ["plaid-same-1", "plaid-same-2"])
		gl_accounts = {frappe.db.get_value("Bank Account", name, "account") for name in bank_accounts}
		self.assertEqual(len(gl_accounts), 2)

	def test_bank_accounts_of_other_companies_are_not_listed(self):
		hidden = link_test_bank_account("plaid-hidden", mask="7777", company="_Test Company 1")
		user = "test2@example.com"
		frappe.get_doc("User", user).add_roles("System Manager", "Accounts Manager")
		if not frappe.db.exists("User Permission", {"user": user, "allow": "Company"}):
			add_user_permission("Company", "_Test Company", user)
		self.addCleanup(frappe.cache.hdel, "roles", user)
		self.addCleanup(frappe.set_user, "Administrator")

		frappe.set_user(user)
		data = get_plaid_accounts_to_link(make_link_response("Citi", ["plaid-new-hidden"], mask="7777"))

		self.assertNotIn(hidden, data["linked_bank_accounts"])
		self.assertIsNone(data["accounts"][0].get("bank_account"))


PLAID_SETTINGS = "erpnext.erpnext_integrations.doctype.plaid_settings.plaid_settings"


def link_test_bank_account(account_id: str, mask: str = "", company: str = "_Test Company") -> str:
	if not frappe.db.exists("Bank", "Citi"):
		frappe.get_doc({"doctype": "Bank", "bank_name": "Citi"}).insert()

	response = make_link_response("Citi", [account_id], mask)
	bank = json.dumps(frappe.get_doc("Bank", "Citi").as_dict(), default=json_handler)
	return add_bank_accounts(response, bank, company)[0]


def make_link_response(bank_name: str, account_ids: list, mask: str = "") -> dict:
	accounts = [
		{
			"id": account_id,
			"name": f"Plaid {account_id}",
			"mask": mask,
			"type": "depository",
			"subtype": "checking",
		}
		for account_id in account_ids
	]
	return {"accounts": accounts, "institution": {"institution_id": "ins_6", "name": bank_name}}


def make_plaid_transaction(account_id: str, transaction_id: str, currency: str) -> dict:
	return {
		"account_id": account_id,
		"transaction_id": transaction_id,
		"amount": 10.0,
		"date": "2026-01-15",
		"iso_currency_code": currency,
		"pending": False,
		"category": None,
		"name": transaction_id,
		"transaction_code": None,
		"check_number": None,
		"payment_meta": {"payment_method": None, "reference_number": None},
	}
