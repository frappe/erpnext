# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from datetime import date

import frappe
from frappe import _, msgprint, qb, scrub
from frappe.contacts.doctype.address.address import get_company_address, get_default_address
from frappe.core.doctype.user_permission.user_permission import get_user_permissions
from frappe.model.utils import get_fetch_values
from frappe.permissions import get_allowed_docs_for_doctype
from frappe.query_builder.functions import Abs, Date, Sum
from frappe.utils import (
	add_days,
	add_months,
	cint,
	cstr,
	date_diff,
	flt,
	formatdate,
	get_last_day,
	getdate,
	nowdate,
)

import erpnext
from erpnext import get_company_currency
from erpnext.accounts.default_accounts import (
	ADVANCE_PAID,
	ADVANCE_RECEIVED,
	PAYABLE,
	RECEIVABLE,
	get_default_account,
)
from erpnext.accounts.services.taxes import get_default_tax_template
from erpnext.accounts.utils import get_fiscal_year
from erpnext.exceptions import InvalidAccountCurrency, PartyDisabled, PartyFrozen
from erpnext.stock.doctype.price_list.price_list import is_price_list_enabled
from erpnext.utilities.regional import temporary_flag

try:
	from frappe.contacts.doctype.address.address import render_address as _render_address
except ImportError:
	# Older frappe versions where this function is not available
	from frappe.contacts.doctype.address.address import get_address_display as _render_address

PURCHASE_TRANSACTION_TYPES = {
	"Supplier Quotation",
	"Purchase Order",
	"Purchase Receipt",
	"Purchase Invoice",
}
SALES_TRANSACTION_TYPES = {
	"Quotation",
	"Sales Order",
	"Delivery Note",
	"Sales Invoice",
	"POS Invoice",
}
TRANSACTION_TYPES = PURCHASE_TRANSACTION_TYPES | SALES_TRANSACTION_TYPES

# Party-derived fields that must NOT be auto-copied by `get_mapped_doc` when the
# source and target documents belong to different parties (e.g. Sales Order →
# Purchase Order or inter-company Sales Invoice → Purchase Invoice).
CROSS_PARTY_FIELD_NO_MAP = [
	"tax_category",
	"tax_id",
	"tax_withholding_category",
	"taxes_and_charges",
	"address_display",
	"contact_display",
	"contact_mobile",
	"contact_email",
	"contact_person",
	"shipping_address",
	"dispatch_address",
	"payment_terms_template",
	"language",
]


class DuplicatePartyAccountError(frappe.ValidationError):
	pass


@frappe.whitelist()
def get_party_details(
	party: str | None = None,
	account: str | None = None,
	party_type: str = "Customer",
	company: str | None = None,
	posting_date: str | None = None,
	bill_date: str | None = None,
	price_list: str | None = None,
	currency: str | None = None,
	doctype: str | None = None,
	fetch_payment_terms_template: bool = True,
	party_address: str | None = None,
	company_address: str | None = None,
	shipping_address: str | None = None,
	dispatch_address: str | None = None,
	pos_profile: str | None = None,
	fallback_tax_template: bool = False,
):
	if not party:
		return frappe._dict()
	party_details = _get_party_details(
		party,
		account,
		party_type,
		company,
		posting_date,
		bill_date,
		price_list,
		currency,
		doctype,
		False,
		fetch_payment_terms_template,
		party_address,
		company_address,
		shipping_address,
		dispatch_address,
		pos_profile,
	)
	# on a party change, the form would otherwise keep the previous party's template
	if cint(fallback_tax_template) and "taxes_and_charges" not in party_details:
		party_details["taxes_and_charges"] = get_fallback_tax_template(doctype, company, pos_profile)

	return party_details


def get_fallback_tax_template(
	doctype: str | None, company: str | None, pos_profile: str | None
) -> str | None:
	if pos_profile and (template := frappe.db.get_value("POS Profile", pos_profile, "taxes_and_charges")):
		return template

	if doctype in TRANSACTION_TYPES and company:
		master_doctype = frappe.get_meta(doctype).get_field("taxes_and_charges").options
		return get_default_tax_template(master_doctype, company)


def _get_party_details(
	party=None,
	account=None,
	party_type="Customer",
	company=None,
	posting_date=None,
	bill_date=None,
	price_list=None,
	currency=None,
	doctype=None,
	ignore_permissions=False,
	fetch_payment_terms_template=True,
	party_address=None,
	company_address=None,
	shipping_address=None,
	dispatch_address=None,
	pos_profile=None,
	contact_person=None,
):
	party_details = frappe._dict(
		set_account_and_due_date(party, account, party_type, company, posting_date, bill_date, doctype)
	)
	party = party_details[party_type.lower()]
	party = frappe.get_doc(party_type, party)

	if not ignore_permissions:
		ptype = "select" if frappe.only_has_select_perm(party_type) else "read"
		frappe.has_permission(party_type, ptype, party, throw=True)
		validate_party_company(party_type, party.name, company)

	currency = (
		party.get("default_currency")
		or currency
		or (pos_profile and frappe.get_cached_value("POS Profile", pos_profile, "currency"))
		or get_company_currency(company)
	)

	party_address, shipping_address = set_address_details(
		party_details,
		party,
		party_type,
		doctype,
		company,
		party_address,
		company_address,
		shipping_address,
		dispatch_address,
		ignore_permissions=ignore_permissions,
	)
	set_contact_details(party_details, party, party_type, doctype, contact_person)
	set_other_values(party_details, party, party_type)
	set_price_list(party_details, party, party_type, price_list, pos_profile, doctype)

	tax_template = set_taxes(
		party.name,
		party_type,
		posting_date,
		company,
		customer_group=party_details.customer_group,
		supplier_group=party_details.supplier_group,
		tax_category=party_details.tax_category,
		billing_address=party_address,
		shipping_address=shipping_address,
	)

	if tax_template:
		party_details["taxes_and_charges"] = tax_template

	if cint(fetch_payment_terms_template):
		party_details["payment_terms_template"] = get_payment_terms_template(party.name, party_type, company)

	if not party_details.get("currency"):
		party_details["currency"] = currency

	# sales team
	if party_type == "Customer":
		party_details["sales_team"] = [
			{
				"sales_person": d.sales_person,
				"allocated_percentage": d.allocated_percentage or None,
				"commission_rate": d.commission_rate,
			}
			for d in party.get("sales_team")
		]

	if not party_details.get("tax_category") and pos_profile:
		party_details["tax_category"] = frappe.get_value("POS Profile", pos_profile, "tax_category")

	return party_details


def validate_party_company(party_type, party, company):
	if not company or party_type not in ("Customer", "Supplier"):
		return

	from erpnext.stock.doctype.company_restriction.company_restriction import (
		validate_masters_for_company,
	)

	validate_masters_for_company(party_type, [party], company)


def set_address_details(
	party_details,
	party,
	party_type,
	doctype=None,
	company=None,
	party_address=None,
	company_address=None,
	shipping_address=None,
	dispatch_address=None,
	*,
	ignore_permissions=False,
):
	# party_billing
	party_billing_field = (
		"customer_address" if party_type in ["Lead", "Prospect"] else party_type.lower() + "_address"
	)

	party_details[party_billing_field] = party_address or get_default_address(party_type, party.name)
	if doctype:
		party_details.update(
			get_fetch_values(doctype, party_billing_field, party_details[party_billing_field])
		)

	party_details.address_display = render_address(
		party_details[party_billing_field], check_permissions=not ignore_permissions
	)

	# party_shipping
	if party_type in ["Customer", "Lead"]:
		party_shipping_field = "shipping_address_name"
		party_shipping_display = "shipping_address"
		default_shipping = shipping_address

	else:
		# Supplier
		party_shipping_field = "dispatch_address"
		party_shipping_display = "dispatch_address_display"
		default_shipping = dispatch_address

	party_details[party_shipping_field] = default_shipping or get_party_shipping_address(
		party_type, party.name
	)

	party_details[party_shipping_display] = render_address(
		party_details[party_shipping_field], check_permissions=not ignore_permissions
	)

	if doctype:
		party_details.update(
			get_fetch_values(doctype, party_shipping_field, party_details[party_shipping_field])
		)

	# company_address
	if company_address:
		party_details.company_address = company_address
	else:
		party_details.update(get_company_address(company))

	if doctype in SALES_TRANSACTION_TYPES and party_details.company_address:
		party_details.update(get_fetch_values(doctype, "company_address", party_details.company_address))

	if doctype in PURCHASE_TRANSACTION_TYPES:
		if shipping_address:
			party_details.update(
				shipping_address=shipping_address,
				shipping_address_display=render_address(
					shipping_address, check_permissions=not ignore_permissions
				),
				**get_fetch_values(doctype, "shipping_address", shipping_address),
			)

		if party_details.company_address:
			# billing address
			party_details.update(
				billing_address=party_details.company_address,
				billing_address_display=(
					party_details.company_address_display
					or render_address(
						party_details.company_address,
						check_permissions=not ignore_permissions
						and not is_company_address(party_details.company_address, company),
					)
				),
				**get_fetch_values(doctype, "billing_address", party_details.company_address),
			)

			# shipping address - if not already set
			if not party_details.shipping_address:
				party_details.update(
					shipping_address=party_details.billing_address,
					shipping_address_display=party_details.billing_address_display,
					**get_fetch_values(doctype, "shipping_address", party_details.billing_address),
				)

	party_billing, party_shipping = (
		party_details.get(party_billing_field),
		party_details.get(party_shipping_field),
	)

	party_details["tax_category"] = get_address_tax_category(
		party.get("tax_category"), party_billing, party_shipping
	)

	if doctype in TRANSACTION_TYPES:
		with temporary_flag("company", company):
			get_regional_address_details(party_details, doctype, company)

	return party_billing, party_shipping


@erpnext.allow_regional
def get_regional_address_details(party_details, doctype, company):
	pass


def complete_contact_details(party_details):
	contact_details = frappe._dict()

	if party_details.party_type == "Employee":
		from erpnext.setup.doctype.employee.employee import _get_contact_details as get_employee_contact

		contact_details = get_employee_contact(party_details.party)
		contact_details.update({"contact_person": None, "contact_phone": None})
	elif party_details.contact_person:
		contact_details = frappe.db.get_value(
			"Contact",
			party_details.contact_person,
			[
				"name as contact_person",
				"full_name as contact_display",
				"email_id as contact_email",
				"mobile_no as contact_mobile",
				"phone as contact_phone",
				"designation as contact_designation",
				"department as contact_department",
			],
			as_dict=True,
		)
	else:
		contact_details = {
			"contact_person": None,
			"contact_display": None,
			"contact_email": None,
			"contact_mobile": None,
			"contact_phone": None,
			"contact_designation": None,
			"contact_department": None,
		}

	party_details.update(contact_details)


def set_contact_details(party_details, party, party_type, doctype=None, contact_person=None):
	party_details.contact_person = contact_person or get_default_contact(party_type, party.name)
	complete_contact_details(party_details)

	# the shipping contact is picked by the user, so it has no default to fall back on;
	# blank it instead of carrying the previous party's contact over
	if doctype and frappe.get_meta(doctype).has_field("shipping_contact_person"):
		party_details.update(
			{
				"shipping_contact_person": None,
				"shipping_contact_display": None,
				"shipping_contact_mobile": None,
				"shipping_contact_email": None,
			}
		)


def set_other_values(party_details, party, party_type):
	# copy
	to_copy = ["tax_withholding_category", "tax_withholding_group", "language"]

	if party_type == "Customer":
		to_copy.extend(["customer_name", "customer_group", "territory"])
	else:
		to_copy.extend(["supplier_name", "supplier_group"])

	for f in to_copy:
		party_details[f] = party.get(f)

	# fields prepended with default in Customer doctype
	for f in ["currency"] + (["sales_partner", "commission_rate"] if party_type == "Customer" else []):
		if party.get("default_" + f):
			party_details[f] = party.get("default_" + f)


def get_default_price_list(party):
	"""Return the first enabled default price list for party (Document object)"""
	price_list = party.get("default_price_list")
	if is_price_list_enabled(price_list):
		return price_list

	if party.doctype != "Customer":
		return

	price_list = frappe.get_cached_value("Customer Group", party.customer_group, "default_price_list")
	if is_price_list_enabled(price_list):
		return price_list


def get_permitted_price_lists(doctype=None):
	permissions = sorted(
		get_user_permissions().get("Price List", []), key=lambda p: p.get("is_default"), reverse=True
	)

	# a permission applicable for another doctype doesn't restrict this transaction
	return get_allowed_docs_for_doctype(permissions, doctype)


def get_usable_price_list(price_lists, party_doctype):
	transaction_side = "selling" if party_doctype == "Customer" else "buying"

	for price_list in price_lists:
		details = frappe.get_cached_value(
			"Price List", price_list, ["enabled", transaction_side], as_dict=True
		)
		if details.enabled and details[transaction_side]:
			return price_list


def set_price_list(party_details, party, party_type, given_price_list, pos=None, doctype=None):
	# price list
	permitted_price_lists = get_permitted_price_lists(doctype)

	# if there is only one permitted document based on user permissions, set it
	if len(permitted_price_lists) == 1:
		price_list = get_usable_price_list(permitted_price_lists, party.doctype)
	elif pos and party_type == "Customer":
		customer_price_list = frappe.get_value("Customer", party.name, "default_price_list")

		if is_price_list_enabled(customer_price_list):
			price_list = customer_price_list
		else:
			pos_price_list = frappe.get_value("POS Profile", pos, "selling_price_list")
			price_list = pos_price_list or given_price_list
	else:
		price_list = get_default_price_list(party) or given_price_list

		# don't set a price list the user has no permission for, the transaction can't be saved with it
		if price_list and permitted_price_lists and price_list not in permitted_price_lists:
			price_list = get_usable_price_list(permitted_price_lists, party.doctype)

	if price_list and not is_price_list_enabled(price_list):
		price_list = None

	if price_list:
		party_details.price_list_currency = frappe.db.get_value(
			"Price List", price_list, "currency", cache=True
		)

	party_details["selling_price_list" if party.doctype == "Customer" else "buying_price_list"] = price_list


def set_account_and_due_date(party, account, party_type, company, posting_date, bill_date, doctype):
	if doctype not in ["POS Invoice", "Sales Invoice", "Purchase Invoice"]:
		# not an invoice
		return {party_type.lower(): party}

	if party:
		account = get_party_account(party_type, party, company)

	account_fieldname = "debit_to" if party_type == "Customer" else "credit_to"
	out = {
		party_type.lower(): party,
		account_fieldname: account,
		"due_date": get_due_date(posting_date, party_type, party, company, bill_date),
	}

	return out


@frappe.whitelist()
def get_party_account(
	party_type: str, party: str | None = None, company: str | None = None, include_advance: bool = False
):
	"""Returns the account for the given `party`.
	Will first search in party (Customer / Supplier) record, if not found,
	will search in group (Customer Group / Supplier Group),
	finally will return default."""
	account = find_party_account(party_type, party, company)
	if account:
		check_account_permission(account)

	if include_advance and party and party_type in ["Customer", "Supplier", "Student"]:
		advance_account = get_party_advance_account(party_type, party, company)

		if advance_account:
			check_account_permission(advance_account)
			return [account, advance_account]

		return [account]

	return account


def find_party_account(party_type: str, party: str | None, company: str | None) -> str | None:
	"""Return the account of `party` without checking the user's permission on it.

	Use it only when the caller has already checked that the user may act for the party."""
	if not party_type:
		frappe.throw(_("Party Type is mandatory"))
	if not company:
		frappe.throw(_("Please select a Company"))

	if not party and party_type in ["Customer", "Supplier"]:
		purpose = RECEIVABLE if party_type == "Customer" else PAYABLE
		account = get_default_account(company, purpose)
	else:
		account = get_configured_party_account(party_type, party, company)

		existing_gle_currency = get_party_gle_currency(party_type, party, company)
		if existing_gle_currency:
			if account:
				account_currency = frappe.get_cached_value("Account", account, "account_currency")
			if (account and account_currency != existing_gle_currency) or not account:
				account = get_party_gle_account(party_type, party, company)

		# get default account on the basis of party type
		if not account:
			account_type = frappe.get_cached_value("Party Type", party_type, "account_type")
			purpose = RECEIVABLE if account_type == "Receivable" else PAYABLE
			account = get_default_account(company, purpose)

	return account


def get_configured_party_account(party_type, party, company):
	"""Return the account set on `party`, its group or the company, whatever its ledger holds."""
	account = get_party_account_from_settings(party_type, party, company)

	if not account and party_type in ["Customer", "Supplier"]:
		party_group_doctype = "Customer Group" if party_type == "Customer" else "Supplier Group"
		group = frappe.get_cached_value(party_type, party, scrub(party_group_doctype))
		account = get_party_account_from_settings(party_group_doctype, group, company)

	if not account and party_type in ["Customer", "Supplier"]:
		purpose = RECEIVABLE if party_type == "Customer" else PAYABLE
		account = get_default_account(company, purpose)

	return account


def check_account_permission(account: str) -> None:
	ptype = "select" if frappe.only_has_select_perm("Account") else "read"
	if frappe.has_permission("Account", ptype, account):
		return

	# Using custom message to prevent data leak in case of `apply_strict_permission` is enabled.
	frappe.throw(_("User don't have permissions to select/read this account."), exc=frappe.PermissionError)


def get_party_advance_account(party_type, party, company):
	account = get_party_account_from_settings(party_type, party, company, "advance_account")

	if not account:
		party_group_doctype = "Customer Group" if party_type == "Customer" else "Supplier Group"
		group = frappe.get_cached_value(party_type, party, scrub(party_group_doctype))
		account = get_party_account_from_settings(party_group_doctype, group, company, "advance_account")

	if not account:
		purpose = ADVANCE_RECEIVED if party_type == "Customer" else ADVANCE_PAID
		account = get_default_account(company, purpose)

	return account


def get_separate_advance_account(party_type, party, company):
	"""The party's advance account, unless it is also its party account."""
	advance_account = party and get_party_advance_account(party_type, party, company)
	if advance_account and advance_account != get_configured_party_account(party_type, party, company):
		return advance_account


def get_party_account_from_settings(party_type, party, company, fieldname="account"):
	cache = frappe.db.value_cache[party_type]
	account_cache = frappe.db.value_cache["Party Account"]
	cache_key = ("party_account", party_type, party, company)
	# Parent saves and direct child updates must both invalidate the account mapping.
	if cache_key not in cache or cache[cache_key] is not account_cache.get(cache_key):
		cache[cache_key] = account_cache[cache_key] = frappe.db.get_values(
			"Party Account",
			{"parenttype": party_type, "parent": party, "company": company},
			["account", "advance_account"],
			as_dict=True,
			limit=1,
		)

	return cache[cache_key][0].get(fieldname) if cache[cache_key] else None


def get_party_account_currency(party_type, party, company):
	def generator():
		party_account = find_party_account(party_type, party, company)
		return frappe.get_cached_value("Account", party_account, "account_currency")

	return frappe.local_cache("party_account_currency", (party_type, party, company), generator)


def get_party_gle_currency(party_type, party, company):
	return frappe.local_cache(
		"party_gle_currency",
		(party_type, party, company),
		lambda: get_party_gle_value(party_type, party, company, "account_currency"),
		regenerate_if_none=True,
	)


def get_party_gle_account(party_type, party, company):
	return frappe.local_cache(
		"party_gle_account",
		(party_type, party, company),
		lambda: get_party_gle_value(party_type, party, company, "account"),
		regenerate_if_none=True,
	)


def get_party_gle_value(party_type, party, company, fieldname):
	gl = qb.DocType("GL Entry")
	query = (
		qb.from_(gl)
		.select(gl[fieldname])
		.where(
			(gl.docstatus == 1)
			& (gl.company == company)
			& (gl.party_type == party_type)
			& (gl.party == party)
			& (gl.is_cancelled == 0)
		)
		.limit(1)
	)
	if party_type in ("Customer", "Supplier"):
		account = qb.DocType("Account")
		# Separate advances use the same account type but the opposite balance sheet root.
		query = (
			query.inner_join(account)
			.on(gl.account == account.name)
			.where(
				(account.account_type == erpnext.get_party_account_type(party_type))
				& (account.root_type == ("Asset" if party_type == "Customer" else "Liability"))
			)
		)
		# An advance account under the same root is excluded by name.
		advance_account = get_separate_advance_account(party_type, party, company)
		if advance_account:
			query = query.where(gl.account != advance_account)

	result = query.run()
	return result[0][0] if result else None


def validate_party_gle_currency(party_type, party, company, party_account_currency=None):
	"""Validate party account currency with existing GL Entry's currency"""
	if not party_account_currency:
		party_account_currency = get_party_account_currency(party_type, party, company)

	existing_gle_currency = get_party_gle_currency(party_type, party, company)

	if existing_gle_currency and party_account_currency != existing_gle_currency:
		frappe.throw(
			_(
				"{0} {1} has accounting entries in currency {2} for company {3}. Please select a receivable or payable account with currency {2}."
			).format(
				frappe.bold(party_type),
				frappe.bold(party),
				frappe.bold(existing_gle_currency),
				frappe.bold(company),
			),
			InvalidAccountCurrency,
		)


def validate_party_accounts(doc):
	validate_party_account_rows(doc, "Customer" if doc.doctype == "Customer Group" else doc.doctype)

	for account in doc.get("accounts"):
		party_account_currency = frappe.get_cached_value("Account", account.account, "account_currency")
		if frappe.db.get_default("Company"):
			company_default_currency = frappe.get_cached_value(
				"Company", frappe.db.get_default("Company"), "default_currency"
			)
		else:
			company_default_currency = frappe.get_cached_value("Company", account.company, "default_currency")

		validate_party_gle_currency(doc.doctype, doc.name, account.company, party_account_currency)

		if doc.get("default_currency") and party_account_currency and company_default_currency:
			if (
				doc.default_currency != party_account_currency
				and doc.default_currency != company_default_currency
			):
				frappe.throw(
					_(
						"Billing currency must be equal to either default company's currency or party account currency"
					)
				)


def validate_party_account_rows(doc, party_type):
	from erpnext.controllers.accounts_controller import validate_account_head

	companies = set()
	for row in doc.get("accounts"):
		if row.company in companies:
			frappe.throw(
				_("There can only be 1 Account per Company in {0} {1}").format(doc.doctype, doc.name),
				DuplicatePartyAccountError,
			)
		companies.add(row.company)

		for account, context in (
			(row.account, _("Debtor/Creditor")),
			(row.advance_account, _("Debtor/Creditor Advance")),
		):
			if not account:
				continue
			validate_account_head(row.idx, account, row.company, context)
			if frappe.get_cached_value("Account", account, "disabled"):
				frappe.throw(
					_("Row {0}: Account {1} is disabled").format(row.idx, frappe.bold(account)),
					title=_("Invalid Account"),
				)

		validate_party_account_type(party_type, row)


def validate_party_account_type(party_type, row):
	account_type = erpnext.get_party_account_type(party_type)
	for account in (row.account, row.advance_account):
		if account and frappe.get_cached_value("Account", account, "account_type") != account_type:
			frappe.throw(
				_("Row {0}: Account {1} must be a {2} account").format(
					row.idx, frappe.bold(account), _(account_type)
				),
				title=_("Invalid Account"),
			)


@frappe.whitelist()
def get_due_date(
	posting_date: str | date | None,
	party_type: str | None,
	party: str | None,
	company: str | None = None,
	bill_date: str | date | None = None,
	template_name: str | None = None,
):
	"""Get due date from `Payment Terms Template`"""
	due_date = None
	if (bill_date or posting_date) and party:
		due_date = bill_date or posting_date
		if not template_name:
			template_name = get_payment_terms_template(party, party_type, company)

		if template_name:
			due_date = get_due_date_from_template(template_name, posting_date, bill_date).strftime("%Y-%m-%d")
		else:
			if party_type == "Supplier":
				supplier_group = frappe.get_cached_value(party_type, party, "supplier_group")
				template_name = frappe.get_cached_value("Supplier Group", supplier_group, "payment_terms")
				if template_name:
					due_date = get_due_date_from_template(template_name, posting_date, bill_date).strftime(
						"%Y-%m-%d"
					)
	return due_date


def get_due_date_from_template(template_name, posting_date, bill_date):
	"""
	Inspects all `Payment Term`s from the a `Payment Terms Template` and returns the due
	date after considering all the `Payment Term`s requirements.
	:param template_name: Name of the `Payment Terms Template`
	:return: String representing the calculated due date
	"""
	due_date = getdate(bill_date or posting_date)

	template = frappe.get_doc("Payment Terms Template", template_name)

	for term in template.terms:
		if term.due_date_based_on == "Day(s) after invoice date":
			due_date = max(due_date, add_days(due_date, term.credit_days))
		elif term.due_date_based_on == "Day(s) after the end of the invoice month":
			due_date = max(due_date, add_days(get_last_day(due_date), term.credit_days))
		else:
			due_date = max(due_date, get_last_day(add_months(due_date, term.credit_months)))
	return due_date


def validate_due_date(posting_date, due_date, bill_date=None, template_name=None, doctype=None):
	if getdate(due_date) < getdate(posting_date):
		doctype_date = "Date"
		if doctype == "Purchase Invoice":
			doctype_date = "Supplier Invoice Date"

		if doctype == "Sales Invoice":
			doctype_date = "Posting Date"

		frappe.throw(_("Due Date cannot be before {0}").format(doctype_date))
	else:
		validate_due_date_with_template(posting_date, due_date, bill_date, template_name, doctype)


def validate_due_date_with_template(posting_date, due_date, bill_date, template_name, doctype=None):
	if not template_name:
		return

	default_due_date = format(get_due_date_from_template(template_name, posting_date, bill_date))

	if not default_due_date:
		return

	if getdate(due_date) > getdate(default_due_date):
		if frappe.get_single_value("Accounts Settings", "credit_controller") in frappe.get_roles():
			party_type = "supplier" if doctype == "Purchase Invoice" else "customer"

			msgprint(
				_("Note: Due Date exceeds allowed {0} credit days by {1} day(s)").format(
					party_type, date_diff(due_date, default_due_date)
				)
			)
		else:
			frappe.throw(_("Due Date cannot be after {0}").format(formatdate(default_due_date)))


@frappe.whitelist()
def get_address_tax_category(
	tax_category: str | None = None,
	billing_address: str | None = None,
	shipping_address: str | None = None,
	party_type: str | None = None,
	party: str | None = None,
	pos_profile: str | None = None,
):
	if party and not tax_category:
		tax_category = get_party_tax_category(party_type, party, pos_profile)

	addr_tax_category_from = frappe.get_single_value(
		"Accounts Settings", "determine_address_tax_category_from"
	)
	if addr_tax_category_from == "Shipping Address":
		if shipping_address:
			tax_category = frappe.db.get_value("Address", shipping_address, "tax_category") or tax_category
	else:
		if billing_address:
			tax_category = frappe.db.get_value("Address", billing_address, "tax_category") or tax_category

	return cstr(tax_category)


def get_party_tax_category(party_type: str | None, party: str, pos_profile: str | None = None):
	tax_category = None
	if party_type in ("Customer", "Supplier"):
		frappe.has_permission(party_type, "select", party, throw=True)
		tax_category = frappe.db.get_value(party_type, party, "tax_category")

	if not tax_category and pos_profile:
		tax_category = frappe.db.get_value("POS Profile", pos_profile, "tax_category")

	return tax_category


@frappe.whitelist()
def set_taxes(
	party: str | None,
	party_type: str,
	posting_date: str | date | None,
	company: str | None,
	customer_group: str | None = None,
	supplier_group: str | None = None,
	tax_category: str | None = None,
	billing_address: str | None = None,
	shipping_address: str | None = None,
	use_for_shopping_cart: int | None = None,
):
	from erpnext.accounts.doctype.tax_rule.tax_rule import get_tax_rule_party_details, get_tax_template

	args = {frappe.scrub(party_type): party, "company": company}

	if tax_category:
		args["tax_category"] = tax_category

	if customer_group:
		args["customer_group"] = customer_group

	if party_type == "Supplier" and party and not supplier_group:
		# Purchase Receipt and Supplier Quotation have no Supplier Group field to send
		supplier_group = frappe.get_cached_value("Supplier", party, "supplier_group")

	if supplier_group:
		args["supplier_group"] = supplier_group

	if billing_address or shipping_address:
		args.update(
			get_tax_rule_party_details(
				party, party_type, {"billing_address": billing_address, "shipping_address": shipping_address}
			)
		)
	else:
		args.update(get_tax_rule_party_details(party, party_type))

	if party_type in ("Customer", "Lead", "Prospect", "CRM Deal"):
		args.update({"tax_type": "Sales"})

		if party_type in ["Lead", "Prospect", "CRM Deal"]:
			args["customer"] = None
			del args[frappe.scrub(party_type)]
	else:
		args.update({"tax_type": "Purchase"})

	if use_for_shopping_cart:
		args.update({"use_for_shopping_cart": cint(use_for_shopping_cart)})

	return get_tax_template(posting_date, args)


@frappe.whitelist()
def get_payment_terms_template(party_name: str, party_type: str, company: str | None = None):
	if party_type not in ("Customer", "Supplier"):
		return
	template = None

	if party_type == "Customer":
		customer = frappe.get_cached_value(
			"Customer", party_name, fieldname=["payment_terms", "customer_group"], as_dict=1
		)
		template = customer.payment_terms

		if not template and customer.customer_group:
			template = frappe.get_cached_value("Customer Group", customer.customer_group, "payment_terms")
	else:
		supplier = frappe.get_cached_value(
			"Supplier", party_name, fieldname=["payment_terms", "supplier_group"], as_dict=1
		)
		template = supplier.payment_terms
		if not template and supplier.supplier_group:
			template = frappe.get_cached_value("Supplier Group", supplier.supplier_group, "payment_terms")

	if not template and company:
		template = frappe.get_cached_value("Company", company, fieldname="payment_terms")
	return template


def validate_party_frozen_disabled(company, party_type, party_name):
	if frappe.flags.ignore_party_validation:
		return

	if party_type and party_name:
		if party_type in ("Customer", "Supplier"):
			party = frappe.get_cached_value(party_type, party_name, ["is_frozen", "disabled"], as_dict=True)
			if party.disabled:
				frappe.throw(_("{0} {1} is disabled").format(party_type, party_name), PartyDisabled)
			elif party.get("is_frozen"):
				role_allowed_for_frozen_entries = frappe.get_cached_value(
					"Company", company, "role_allowed_for_frozen_entries"
				)
				if role_allowed_for_frozen_entries not in frappe.get_roles():
					frappe.throw(_("{0} {1} is frozen").format(party_type, party_name), PartyFrozen)

		elif party_type == "Employee":
			if frappe.db.get_value("Employee", party_name, "status") != "Active":
				frappe.msgprint(_("{0} {1} is not active").format(party_type, party_name), alert=True)


def validate_account_party_type(self):
	if self.is_cancelled:
		return

	if (
		not self.flags.from_reversal
		and self.party_type
		and not frappe.db.exists("Party Type", self.party_type)
	):
		frappe.throw(_("{0} is not a valid Party Type").format(self.party_type))

	if self.party_type and self.party:
		account_type = frappe.get_cached_value("Account", self.account, "account_type")
		if account_type and (account_type not in ["Receivable", "Payable", "Equity"]):
			frappe.throw(
				_("Party Type and Party can only be set for Receivable / Payable account<br><br>{0}").format(
					self.account
				)
			)


def get_dashboard_info(party_type, party, loyalty_program=None):
	doctype = "Sales Invoice" if party_type == "Customer" else "Purchase Invoice"
	# totals cover all of the party's invoices, so a shared invoice is not enough
	if not frappe.has_permission(doctype, "read", ignore_share_permissions=True):
		return None

	current_fiscal_year = get_fiscal_year(nowdate(), as_dict=True)

	companies = frappe.get_list(
		doctype, filters={"docstatus": 1, party_type.lower(): party}, distinct=1, fields=["company"]
	)

	company_wise_info = []

	company_wise_grand_total = frappe.get_all(
		doctype,
		filters={
			"docstatus": 1,
			party_type.lower(): party,
			"posting_date": (
				"between",
				[current_fiscal_year.year_start_date, current_fiscal_year.year_end_date],
			),
		},
		group_by="company",
		fields=[
			"company",
			{"SUM": "grand_total", "as": "grand_total"},
			{"SUM": "base_grand_total", "as": "base_grand_total"},
		],
	)

	loyalty_point_details = []

	if party_type == "Customer":
		loyalty_point_details = frappe._dict(
			frappe.get_all(
				"Loyalty Point Entry",
				filters={
					"customer": party,
					"expiry_date": (">=", getdate()),
				},
				group_by="company",
				fields=["company", {"SUM": "loyalty_points", "as": "loyalty_points"}],
				as_list=1,
			)
		)

	company_wise_billing_this_year = frappe._dict()

	for d in company_wise_grand_total:
		company_wise_billing_this_year.setdefault(
			d.company, {"grand_total": d.grand_total, "base_grand_total": d.base_grand_total}
		)

	gle = frappe.qb.DocType("GL Entry")
	company_wise_total_unpaid = frappe._dict(
		frappe.qb.from_(gle)
		.select(gle.company, Sum(gle.debit_in_account_currency) - Sum(gle.credit_in_account_currency))
		.where((gle.party_type == party_type) & (gle.party == party) & (gle.is_cancelled == 0))
		.groupby(gle.company)
		.run()
	)

	for d in companies:
		company_default_currency = frappe.get_cached_value("Company", d.company, "default_currency")
		party_account_currency = get_party_account_currency(party_type, party, d.company)

		if party_account_currency == company_default_currency:
			billing_this_year = flt(company_wise_billing_this_year.get(d.company, {}).get("base_grand_total"))
		else:
			billing_this_year = flt(company_wise_billing_this_year.get(d.company, {}).get("grand_total"))

		total_unpaid = flt(company_wise_total_unpaid.get(d.company))

		if loyalty_point_details:
			loyalty_points = loyalty_point_details.get(d.company)

		info = {}
		info["billing_this_year"] = flt(billing_this_year) if billing_this_year else 0
		info["currency"] = party_account_currency
		info["total_unpaid"] = flt(total_unpaid) if total_unpaid else 0
		info["company"] = d.company

		if party_type == "Customer" and loyalty_point_details:
			info["loyalty_points"] = loyalty_points

		if party_type == "Supplier":
			info["total_unpaid"] = -1 * info["total_unpaid"]

		if info["total_unpaid"] < 0:
			info["balance_label"] = (
				"Total Advance Paid" if party_type == "Supplier" else "Total Advance Received"
			)
			info["balance_amount"] = abs(info["total_unpaid"])
		else:
			info["balance_label"] = "Total Unpaid"
			info["balance_amount"] = info["total_unpaid"]

		company_wise_info.append(info)

	return company_wise_info


def get_party_shipping_address(doctype: str, name: str) -> str | None:
	"""
	Returns an Address name (best guess) for the given doctype and name for which `address_type == 'Shipping'` is true.
	and/or `is_shipping_address = 1`.

	It returns an empty string if there is no matching record.

	:param doctype: Party Doctype
	:param name: Party name
	:return: String
	"""
	shipping_addresses = frappe.get_all(
		"Address",
		filters=[
			["Dynamic Link", "link_doctype", "=", doctype],
			["Dynamic Link", "link_name", "=", name],
			["disabled", "=", 0],
		],
		or_filters=[
			["is_shipping_address", "=", 1],
			["address_type", "=", "Shipping"],
		],
		fields=["name", "is_shipping_address"],
		order_by="is_shipping_address DESC",
	)

	if shipping_addresses and shipping_addresses[0].is_shipping_address == 1:
		return shipping_addresses[0].name
	if len(shipping_addresses) == 1:
		return shipping_addresses[0].name
	else:
		return None


def get_partywise_advanced_payment_amount(
	party_type, posting_date=None, future_payment=0, company=None, party=None
):
	account_type = frappe.get_cached_value("Party Type", party_type, "account_type")

	ple = frappe.qb.DocType("Payment Ledger Entry")
	acc = frappe.qb.DocType("Account")

	query = (
		frappe.qb.from_(ple)
		.inner_join(acc)
		.on(ple.account == acc.name)
		.select(ple.party)
		.where((ple.party_type.isin(party_type)) & (acc.account_type == account_type) & (ple.delinked == 0))
		.groupby(ple.party)
	)

	if posting_date:
		if future_payment:
			query = query.where((ple.posting_date <= posting_date) | (Date(ple.creation) <= posting_date))
		else:
			query = query.where(ple.posting_date <= posting_date)

	if company:
		query = query.where(ple.company == company)

	if party:
		query = query.where(ple.party == party)

	if invoice_doctypes := frappe.get_hooks("invoice_doctypes"):
		query = query.where(ple.voucher_type.notin(invoice_doctypes))

	# Get advance amount from Receivable / Payable Account
	party_ledger = query.select(Abs(Sum(ple.amount).as_("amount")))
	party_ledger = party_ledger.where(ple.amount < 0)
	party_ledger = party_ledger.where(ple.against_voucher_no == ple.voucher_no)
	party_ledger = party_ledger.where(
		acc.root_type == ("Liability" if account_type == "Payable" else "Asset")
	)

	data = party_ledger.run()
	data = frappe._dict(data or {})

	# Get advance amount from Advance Account
	advance_ledger = query.select(Sum(ple.amount).as_("amount"), ple.account)
	advance_ledger = advance_ledger.where(
		acc.root_type == ("Asset" if account_type == "Payable" else "Liability")
	)
	advance_ledger = advance_ledger.groupby(ple.account)
	advance_ledger = advance_ledger.having(Sum(ple.amount) < 0)

	advance_data = advance_ledger.run()

	for row in advance_data:
		data.setdefault(row[0], 0)
		data[row[0]] += abs(row[1])

	return data


def get_default_contact(doctype: str, name: str) -> str | None:
	"""
	Returns contact name only if there is a primary contact for given doctype and name.

	Else returns None

	:param doctype: Party Doctype
	:param name: Party name
	:return: String
	"""
	contacts = frappe.get_all(
		"Contact",
		filters=[
			["Dynamic Link", "link_doctype", "=", doctype],
			["Dynamic Link", "link_name", "=", name],
		],
		or_filters=[
			["is_primary_contact", "=", 1],
			["is_billing_contact", "=", 1],
		],
		pluck="name",
		limit=1,
		order_by="is_primary_contact DESC, is_billing_contact DESC",
	)

	return contacts[0] if contacts else None


def add_party_account(party_type, party, company, account):
	doc = frappe.get_doc(party_type, party)
	account_exists = False
	for d in doc.get("accounts"):
		if d.account == account:
			account_exists = True

	if not account_exists:
		accounts = {"company": company, "account": account}

		doc.append("accounts", accounts)

		doc.save()


def render_address(address, check_permissions=True):
	# nosemgrep: frappe-semgrep-rules.rules.security.frappe-codeinjection-eval -- calls a local function
	return frappe.call(_render_address, address, check_permissions=check_permissions)


def is_company_address(address, company):
	# the company's own addresses render without Address read, as in frappe's get_company_address
	return bool(company) and frappe.db.exists(
		"Dynamic Link",
		{"parenttype": "Address", "parent": address, "link_doctype": "Company", "link_name": company},
	)


def validate_party_currency_before_merging(party_type, old_party, new_party):
	for company in frappe.get_all("Company"):
		old_party_currency = get_party_gle_currency(party_type, old_party, company.name)
		new_party_currency = get_party_gle_currency(party_type, new_party, company.name)

		if old_party_currency and new_party_currency and old_party_currency != new_party_currency:
			frappe.throw(
				_(
					"Cannot merge {0} '{1}' into '{2}' as both have existing accounting entries in different currencies for company '{3}'."
				).format(
					party_type,
					old_party,
					new_party,
					company.name,
				)
			)
