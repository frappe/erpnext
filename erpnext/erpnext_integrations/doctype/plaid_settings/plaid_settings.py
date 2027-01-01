# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json

import frappe
from frappe import _
from frappe.desk.doctype.tag.tag import add_tag
from frappe.model.document import Document
from frappe.model.naming import append_number_if_name_exists
from frappe.utils import add_months, formatdate, getdate, sbool, today
from frappe.utils.password import get_decrypted_password

from erpnext.accounts.doctype.account.account import get_account_autoname
from erpnext.erpnext_integrations.doctype.plaid_settings.plaid_connector import PlaidConnector


class PlaidSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		automatic_sync: DF.Check
		enable_european_access: DF.Check
		enabled: DF.Check
		plaid_client_id: DF.Data | None
		plaid_env: DF.Literal["sandbox", "development", "production"]
		plaid_secret: DF.Password | None
	# end: auto-generated types

	@staticmethod
	@frappe.whitelist()
	def get_link_token():
		plaid = PlaidConnector()
		return plaid.get_link_token()


@frappe.whitelist(methods=["POST"])
def get_plaid_configuration():
	# Returns plaid_env and a freshly minted Plaid link_token. Plaid Settings is a System-Manager-only
	# single doctype and every caller reaches this from its own form, so that is the boundary.
	frappe.has_permission("Plaid Settings", throw=True)

	if frappe.db.get_single_value("Plaid Settings", "enabled"):
		plaid_settings = frappe.get_single("Plaid Settings")
		return {
			"plaid_env": plaid_settings.plaid_env,
			"link_token": plaid_settings.get_link_token(),
			"client_name": frappe.local.site,
		}

	return "disabled"


@frappe.whitelist(methods=["POST"])
def get_plaid_accounts_to_link(response: str | dict):
	frappe.has_permission("Plaid Settings", throw=True)

	response = frappe.parse_json(response)
	bank_name = response["institution"]["name"]
	bank_accounts = frappe.get_list(
		"Bank Account",
		filters={"bank": bank_name, "is_company_account": 1, "disabled": 0},
		fields=["name", "company", "mask", "integration_id"],
	)
	companies = frappe.get_all("Company", pluck="name", limit=2)
	default_company = companies[0] if len(companies) == 1 else None

	return {
		"accounts": [
			{
				"id": account["id"],
				"name": account["name"],
				"mask": account.get("mask"),
				"company": default_company,
			}
			| get_matching_bank_account(account, bank_accounts)
			for account in response["accounts"]
		],
		"is_linked": bool(
			get_decrypted_password("Bank", bank_name, "plaid_access_token", raise_exception=False)
		),
		"linked_bank_accounts": [row.name for row in bank_accounts if row.integration_id],
	}


def get_matching_bank_account(account: dict, bank_accounts: list) -> dict:
	matches = [row for row in bank_accounts if row.integration_id == account["id"]]
	if not matches and account.get("mask"):
		matches = [row for row in bank_accounts if row.mask == account["mask"]]
	if len(matches) != 1:
		return {}
	return {"bank_account": matches[0].name, "company": matches[0].company}


@frappe.whitelist(methods=["POST"])
def link_bank_accounts(token: str, response: str | dict, accounts: str | list):
	frappe.has_permission("Plaid Settings", throw=True)

	response = frappe.parse_json(response)
	targets = get_link_targets(response["accounts"], frappe.parse_json(accounts))
	bank = add_institution(token, response)
	result = [
		link_plaid_account(account, bank.name, response["institution"]["name"], **targets[account["id"]])
		for account in response["accounts"]
	]
	return [name for name in result if name]


def get_link_targets(plaid_accounts: list, selections: list) -> dict:
	selections = {row.get("id"): row for row in selections}
	targets = {}
	for account in plaid_accounts:
		selection = selections.get(account["id"]) or {}
		bank_account = selection.get("bank_account") or frappe.db.get_value(
			"Bank Account", {"integration_id": account["id"]}
		)
		company = selection.get("company")
		if bank_account:
			company = frappe.db.get_value(
				"Bank Account", {"name": bank_account, "is_company_account": 1}, "company"
			)
		if not company:
			frappe.throw(
				_("Please select a Company or an existing company Bank Account for {0}").format(
					frappe.bold(account["name"])
				)
			)
		targets[account["id"]] = {"company": company, "bank_account": bank_account}

	selected = [target["bank_account"] for target in targets.values() if target["bank_account"]]
	if len(selected) != len(set(selected)):
		frappe.throw(_("Each existing Bank Account can be selected for only one account"))

	for company in {target["company"] for target in targets.values() if not target["bank_account"]}:
		get_parent_bank_account(company)
	return targets


def add_institution(token: str, response: dict):
	access_token = PlaidConnector().get_access_token(token)
	bank_name = response["institution"]["name"]

	if frappe.db.exists("Bank", bank_name):
		bank = frappe.get_doc("Bank", bank_name)
	else:
		bank = frappe.new_doc("Bank")
		bank.bank_name = bank_name

	bank.plaid_access_token = access_token
	bank.save()
	return bank


def add_bank_accounts(response: str | dict, bank: str | dict, company: str):
	response = frappe.parse_json(response)
	bank = frappe.parse_json(bank)
	result = []
	for account in response["accounts"]:
		bank_account_name = "{} - {}".format(account["name"], bank["bank_name"])
		bank_account = get_existing_bank_account(account["id"], bank_account_name, company)
		result.append(
			link_plaid_account(
				account, bank["bank_name"], response["institution"]["name"], company, bank_account
			)
		)
	return [name for name in result if name]


def link_plaid_account(
	account: dict, bank_name: str, institution_name: str, company: str, bank_account: str | None = None
) -> str | None:
	if not frappe.db.get_value("Bank Account Type", account["type"]):
		add_account_type(account["type"])

	if not frappe.db.get_value("Bank Account Subtype", account["subtype"]):
		add_account_subtype(account["subtype"])

	if bank_account:
		return update_bank_account(bank_account, account, bank_name)

	return create_bank_account(account, bank_name, institution_name, company)


def get_parent_bank_account(company: str) -> str:
	parent_gl_account = frappe.db.get_value(
		"Account", {"company": company, "account_type": "Bank", "is_group": 1, "disabled": 0}
	)
	if not parent_gl_account:
		frappe.throw(
			_(
				"Please setup and enable a group account with the Account Type - {0} for the company {1}"
			).format(frappe.bold(_("Bank")), company)
		)
	return parent_gl_account


def create_bank_account(account: dict, bank_name: str, institution_name: str, company: str) -> str | None:
	parent_gl_account = get_parent_bank_account(company)
	bank_account_name = "{} - {}".format(account["name"], bank_name)
	try:
		frappe.db.savepoint("plaid_bank_account")
		gl_account = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": get_gl_account_name(account, institution_name, company),
				"parent_account": parent_gl_account,
				"account_type": "Bank",
				"company": company,
			}
		)
		gl_account.insert(ignore_if_duplicate=True)

		new_account = frappe.get_doc(
			{
				"doctype": "Bank Account",
				"bank": bank_name,
				"account": gl_account.name,
				"account_name": account["name"],
				"account_type": account.get("type", ""),
				"account_subtype": account.get("subtype", ""),
				"mask": account.get("mask", ""),
				"integration_id": account["id"],
				"is_company_account": 1,
				"company": company,
			}
		)
		new_account.insert(set_name=append_number_if_name_exists("Bank Account", bank_account_name))
		return new_account.name
	except frappe.UniqueValidationError:
		frappe.db.rollback(save_point="plaid_bank_account")
		frappe.msgprint(
			_("Bank account {0} already exists and could not be created again").format(account["name"])
		)
	except Exception:
		frappe.db.rollback(save_point="plaid_bank_account")
		frappe.log_error("Plaid Link Error")
		frappe.throw(
			_("There was an error creating Bank Account while linking with Plaid."),
			title=_("Plaid Link Failed"),
		)


def get_gl_account_name(account: dict, institution_name: str, company: str) -> str:
	account_name = "{} - {}".format(account["name"], institution_name)
	is_used = frappe.db.exists("Bank Account", {"account": get_account_autoname(None, account_name, company)})
	if is_used and account.get("mask"):
		return "{} {} - {}".format(account["name"], account["mask"], institution_name)
	return account_name


def update_bank_account(bank_account: str, account: dict, bank_name: str) -> str:
	frappe.db.savepoint("plaid_update_account")
	try:
		existing_account = frappe.get_doc("Bank Account", bank_account)
		existing_account.update(
			{
				"bank": bank_name,
				"account_name": account["name"],
				"account_type": account.get("type", ""),
				"account_subtype": account.get("subtype", ""),
				"mask": account.get("mask", ""),
				"integration_id": account["id"],
			}
		)
		existing_account.save()
		return bank_account
	except Exception:
		frappe.db.rollback(save_point="plaid_update_account")
		frappe.log_error("Plaid Link Error")
		frappe.throw(
			_("There was an error updating Bank Account {0} while linking with Plaid.").format(bank_account),
			title=_("Plaid Link Failed"),
		)


def get_existing_bank_account(integration_id: str, bank_account_name: str, company: str) -> str | None:
	return frappe.db.get_value("Bank Account", {"integration_id": integration_id}) or frappe.db.get_value(
		"Bank Account", {"name": bank_account_name, "is_company_account": 1, "company": company}
	)


def add_account_type(account_type):
	try:
		frappe.get_doc({"doctype": "Bank Account Type", "account_type": account_type}).insert()
	except Exception:
		frappe.throw(frappe.get_traceback())


def add_account_subtype(account_subtype):
	try:
		frappe.get_doc({"doctype": "Bank Account Subtype", "account_subtype": account_subtype}).insert()
	except Exception:
		frappe.throw(frappe.get_traceback())


def sync_transactions(bank, bank_account):
	"""Sync transactions based on the last integration date as the start date, after sync is completed
	add the transaction date of the oldest transaction as the last integration date."""
	last_transaction_date = frappe.db.get_value("Bank Account", bank_account, "last_integration_date")
	if last_transaction_date:
		start_date = formatdate(last_transaction_date, "YYYY-MM-dd")
	else:
		start_date = formatdate(add_months(today(), -12), "YYYY-MM-dd")
	end_date = formatdate(today(), "YYYY-MM-dd")

	try:
		transactions = get_transactions(
			bank=bank, bank_account=bank_account, start_date=start_date, end_date=end_date
		)

		result = []
		if transactions:
			for transaction in reversed(transactions):
				# per-transaction savepoint: a failed insert/submit must not discard the Bank
				# Transactions already synced this run (MariaDB keeps them) nor poison the txn on Postgres
				frappe.db.savepoint("plaid_sync_txn")
				try:
					result += new_bank_transaction(transaction)
				except Exception:
					# skip the row so one bad transaction does not block the rest of the account's sync
					frappe.db.rollback(save_point="plaid_sync_txn")
					frappe.log_error(
						_("Plaid transaction {0} could not be imported").format(
							transaction.get("transaction_id")
						),
						reference_doctype="Bank Account",
						reference_name=bank_account,
					)

		if result:
			last_transaction_date = frappe.db.get_value("Bank Transaction", result.pop(), "date")

			frappe.logger().info(
				f"Plaid added {len(result)} new Bank Transactions from '{bank_account}' between {start_date} and {end_date}"
			)

			frappe.db.set_value("Bank Account", bank_account, "last_integration_date", last_transaction_date)
	except Exception:
		frappe.log_error(frappe.get_traceback(), _("Plaid transactions sync error"))


def get_transactions(bank, bank_account=None, start_date=None, end_date=None):
	from plaid.errors import ItemError

	access_token = None

	if bank_account:
		related_bank = frappe.db.get_values(
			"Bank Account", bank_account, ["bank", "integration_id"], as_dict=True
		)
		access_token = get_decrypted_password(
			"Bank", related_bank[0].bank, "plaid_access_token", raise_exception=False
		)
		account_id = related_bank[0].integration_id
	else:
		access_token = get_decrypted_password("Bank", bank, "plaid_access_token", raise_exception=False)
		account_id = None

	plaid = PlaidConnector(access_token)

	transactions = []
	try:
		transactions = plaid.get_transactions(start_date=start_date, end_date=end_date, account_id=account_id)
	except ItemError as e:
		if e.code == "ITEM_LOGIN_REQUIRED":
			msg = _("There was an error syncing transactions.") + " "
			msg += _("Please refresh or reset the Plaid linking of the Bank {}.").format(bank) + " "
			frappe.log_error(message=msg, title=_("Plaid Link Refresh Required"))

	return transactions


def new_bank_transaction(transaction):
	result = []

	bank_account = frappe.db.get_value("Bank Account", dict(integration_id=transaction["account_id"]))

	amount = float(transaction["amount"])
	if amount >= 0.0:
		deposit = 0.0
		withdrawal = amount
	else:
		deposit = abs(amount)
		withdrawal = 0.0

	tags = []
	if transaction["category"]:
		try:
			tags += transaction["category"]
			tags += [f'Plaid Cat. {transaction["category_id"]}']
		except KeyError:
			pass

	if not frappe.db.exists(
		"Bank Transaction", dict(transaction_id=transaction["transaction_id"])
	) and not sbool(transaction["pending"]):
		try:
			new_transaction = frappe.get_doc(
				{
					"doctype": "Bank Transaction",
					"date": getdate(transaction["date"]),
					"bank_account": bank_account,
					"deposit": deposit,
					"withdrawal": withdrawal,
					"currency": transaction["iso_currency_code"],
					"transaction_id": transaction["transaction_id"],
					"transaction_type": (
						transaction["transaction_code"] or transaction["payment_meta"]["payment_method"]
					),
					"reference_number": (
						transaction["check_number"]
						or transaction["payment_meta"]["reference_number"]
						or transaction["name"]
					),
					"description": transaction["name"],
				}
			)
			new_transaction.insert()
			new_transaction.submit()

			for tag in tags:
				add_tag(tag, "Bank Transaction", new_transaction.name)

			result.append(new_transaction.name)

		except Exception:
			frappe.throw(_("Bank transaction creation error"))

	return result


def automatic_synchronization():
	settings = frappe.get_doc("Plaid Settings", "Plaid Settings")
	if settings.enabled == 1 and settings.automatic_sync == 1:
		enqueue_synchronization()


@frappe.whitelist(methods=["POST"])
def enqueue_synchronization():
	frappe.has_permission("Plaid Settings", throw=True)

	plaid_accounts = frappe.get_all(
		"Bank Account",
		filters={"integration_id": ["!=", ""], "disabled": 0, "is_company_account": 1},
		fields=["name", "bank"],
	)

	for plaid_account in plaid_accounts:
		frappe.enqueue(
			"erpnext.erpnext_integrations.doctype.plaid_settings.plaid_settings.sync_transactions",
			bank=plaid_account.bank,
			bank_account=plaid_account.name,
		)


@frappe.whitelist(methods=["POST"])
def get_link_token_for_update(bank: str):
	# mints a link token at Plaid, so this creates state at the provider even though it writes
	# nothing here.
	frappe.has_permission("Plaid Settings", throw=True)
	frappe.has_permission("Bank", "read", bank, throw=True)

	access_token = get_decrypted_password("Bank", bank, "plaid_access_token", raise_exception=False)
	if not access_token:
		frappe.throw(_("Bank {0} is not linked with Plaid").format(bank))

	plaid = PlaidConnector(access_token)
	return plaid.get_link_token(update_mode=True)


def get_company(bank_account_name):
	from frappe.defaults import get_user_default

	company_names = frappe.db.get_all("Company", pluck="name")
	if len(company_names) == 1:
		return company_names[0]
	if frappe.db.exists("Bank Account", bank_account_name):
		return frappe.db.get_value("Bank Account", bank_account_name, "company")
	company_default = get_user_default("Company")
	if company_default:
		return company_default
	frappe.throw(_("Could not detect the Company for updating Bank Accounts"))


@frappe.whitelist(methods=["POST"])
def update_bank_account_ids(response: str | dict):
	frappe.has_permission("Plaid Settings", throw=True)

	data = frappe.parse_json(response)
	institution_name = data["institution"]["name"]
	bank = frappe.get_doc("Bank", institution_name).as_dict()
	bank_account_name = f"{data['account']['name']} - {institution_name}"
	return add_bank_accounts(response, bank, get_company(bank_account_name))
