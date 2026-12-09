import frappe
from frappe.query_builder.functions import Abs, Sum

# Advance accounts were Receivable or Payable accounts. Each one now gets the advance type of its
# side. Its payment ledger entries keep their Receivable or Payable side, so nothing is reposted.
# An account that cannot take the advance type keeps its type, and the links that use it as an
# advance account are cleared, so those parties book their payments in the party account.
SIDES = {
	"Advance Received": {
		"account_type": "Receivable",
		"root_type": "Liability",
		"company_field": "default_advance_received_account",
		"party_doctypes": ("Customer", "Customer Group"),
		"party_type": "Customer",
	},
	"Advance Paid": {
		"account_type": "Payable",
		"root_type": "Asset",
		"company_field": "default_advance_paid_account",
		"party_doctypes": ("Supplier", "Supplier Group"),
		"party_type": "Supplier",
	},
}
PARTY_ACCOUNT_FIELD = {"Receive": "paid_from", "Pay": "paid_to"}


def execute():
	candidates = {advance_type: get_advance_accounts(side) for advance_type, side in SIDES.items()}
	both_sides = set.intersection(*candidates.values())
	regular_accounts = get_regular_party_accounts()

	for advance_type, accounts in candidates.items():
		side = SIDES[advance_type]
		for account in sorted(accounts):
			details = frappe.db.get_value("Account", account, ["account_type", "root_type"], as_dict=True)
			if not details or details.account_type != side["account_type"]:
				continue

			reason = get_reason_to_keep_type(account, details, side, both_sides, regular_accounts)
			if reason:
				unlink_advance_account(account, side, reason)
			else:
				frappe.db.set_value("Account", account, "account_type", advance_type, update_modified=False)


def get_advance_accounts(side: dict) -> set[str]:
	"""Accounts set up or used for the advances of one side."""
	accounts = set(
		frappe.get_all("Company", pluck=side["company_field"], filters={side["company_field"]: ["is", "set"]})
	)
	accounts.update(
		frappe.get_all(
			"Party Account",
			filters={"parenttype": ["in", side["party_doctypes"]], "advance_account": ["is", "set"]},
			pluck="advance_account",
			distinct=True,
		)
	)
	# The party account of a payment is paid_from when money is received, paid_to when it is paid.
	for payment_type, fieldname in PARTY_ACCOUNT_FIELD.items():
		accounts.update(
			frappe.get_all(
				"Payment Entry",
				filters={
					"docstatus": 1,
					"payment_type": payment_type,
					"party_type": side["party_type"],
					"book_advance_payments_in_separate_party_account": 1,
				},
				pluck=fieldname,
				distinct=True,
			)
		)
	accounts.discard(None)
	return accounts


def get_regular_party_accounts() -> set[str]:
	"""Accounts set up as the regular account of a company or a party. They stay Receivable or Payable."""
	accounts = set()
	for fieldname in ("default_receivable_account", "default_payable_account"):
		accounts.update(frappe.get_all("Company", pluck=fieldname, filters={fieldname: ["is", "set"]}))
	accounts.update(
		frappe.get_all("Party Account", filters={"account": ["is", "set"]}, pluck="account", distinct=True)
	)
	return accounts


def get_reason_to_keep_type(account, details, side, both_sides, regular_accounts) -> str | None:
	if account in both_sides:
		return "it is used for the advances of customers and of suppliers"
	if account in regular_accounts:
		return "it is the regular account of a company or a party"
	if details.root_type != side["root_type"]:
		return f"it is under {details.root_type}, and this advance account type must be under {side['root_type']}"
	if open_document := get_open_non_advance_document(account):
		return f"{open_document[0]} {open_document[1]} is still open in it"
	return None


def get_open_non_advance_document(account: str) -> tuple[str, str] | None:
	"""An open invoice, journal entry or regular payment in the account. A Payment Entry cannot settle
	it once the account is an advance account. Settled history does not matter."""
	ple = frappe.qb.DocType("Payment Ledger Entry")
	open_documents = (
		frappe.qb.from_(ple)
		.select(ple.against_voucher_type, ple.against_voucher_no)
		.where((ple.account == account) & (ple.delinked == 0))
		.groupby(ple.against_voucher_type, ple.against_voucher_no)
		.having(Abs(Sum(ple.amount)) >= 0.01)
		.run()
	)
	open_payments = [no for doctype, no in open_documents if doctype == "Payment Entry"]
	advance_payments = set(
		frappe.get_all(
			"Payment Entry",
			filters={"name": ["in", open_payments], "book_advance_payments_in_separate_party_account": 1},
			pluck="name",
		)
		if open_payments
		else []
	)
	return next(
		(
			(doctype, no)
			for doctype, no in open_documents
			if not (doctype == "Payment Entry" and no in advance_payments)
		),
		None,
	)


def unlink_advance_account(account: str, side: dict, reason: str):
	"""Clear the links that use `account` as an advance account, so the advances of those parties are
	booked in the party account, and note it on the company."""
	company_field = side["company_field"]
	for company in frappe.get_all("Company", filters={company_field: account}, pluck="name"):
		frappe.db.set_value("Company", company, company_field, None, update_modified=False)

	party_account = frappe.qb.DocType("Party Account")
	condition = (party_account.advance_account == account) & (
		party_account.parenttype.isin(side["party_doctypes"])
	)
	parties = (
		frappe.qb.from_(party_account).select(party_account.parenttype, party_account.parent).where(condition)
	).run()
	frappe.qb.update(party_account).set(party_account.advance_account, None).where(condition).run()

	parties_text = ", ".join(f"{doctype} {name}" for doctype, name in parties) or "none"
	message = (
		f"Account {account} keeps its {side['account_type']} type because {reason}. "
		f"It is no longer the advance account of the company or of these parties: {parties_text}. "
		"Their payments are booked in the party account until an advance account is set again."
	)
	frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Comment",
			"reference_doctype": "Company",
			"reference_name": frappe.db.get_value("Account", account, "company"),
			"content": message,
		}
	).insert(ignore_permissions=True)
	print(message)
