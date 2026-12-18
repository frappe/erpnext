# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json
import os

import frappe
from frappe import N_ as _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.desk.page.setup_wizard.setup_wizard import add_all_roles_to
from frappe.permissions import (
	add_permission,
	get_all_perms,
	get_doctypes_with_custom_docperms,
	update_permission_property,
)
from frappe.utils import cint

from erpnext.manufacturing.doctype.workstation_type.workstation_type import create_default_workstation_types
from erpnext.setup.doctype.incoterm.incoterm import create_incoterms
from erpnext.stock.ledger_key_migration import convert_empty_stock_ledger_key

from .default_success_action import get_default_success_action

default_mail_footer = """<div style="padding: 7px; text-align: right; color: #888"><small>Sent via
	<a style="color: #888" href="http://frappe.io/erpnext">ERPNext</a></div>"""


def after_install():
	if not frappe.db.exists("Role", "Analytics"):
		frappe.get_doc({"doctype": "Role", "role_name": "Analytics"}).insert()

	create_shop_floor_roles()

	set_single_defaults()
	setup_repost_defaults()
	create_print_setting_custom_fields()
	create_marketing_campaign_custom_fields()
	create_address_and_contact_custom_fields()
	setup_company_address_permissions()
	create_custom_company_links()
	add_all_roles_to("Administrator")
	create_default_success_action()
	create_incoterms()
	create_default_workstation_types()
	create_default_role_profiles()
	add_company_to_session_defaults()
	add_standard_navbar_items()
	add_app_name()
	update_roles()
	make_default_operations()
	update_pegged_currencies()
	set_default_print_formats()
	toggle_hidden_fields()
	convert_empty_stock_ledger_key()
	# nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- after_install
	frappe.db.commit()

	if "payments" in frappe.get_installed_apps():
		frappe.get_attr("payments.utils.make_payments_erpnext_custom_fields")()


def grant_address_read_to_accounts_manager():
	if not frappe.db.exists("Role", "Accounts Manager"):
		return
	has_disabled_column = frappe.db.has_column("Custom DocPerm", "is_app_disabled")
	if (
		has_disabled_column
		and "Address" in get_doctypes_with_custom_docperms()
		and not frappe.db.exists("Custom DocPerm", {"parent": "Address", "is_app_disabled": 0})
	):
		print("Address / Accounts Manager: skipped, the site's Address rules are disabled with their app")
		return
	has_disabled_rule = False
	has_rule = False
	for rule in get_role_rules("Address", "Accounts Manager"):
		if not cint(rule.get("is_app_disabled")):
			has_rule = True
		elif not cint(rule.permlevel):
			has_disabled_rule = True
	if has_disabled_rule:
		print("Address / Accounts Manager: kept, the role's rule is disabled with its app")
		return
	if has_rule:
		print("Address / Accounts Manager: kept, the role already has a rule")
		return
	logs = frappe.get_all(
		"Permission Log",
		filters={"for_doctype": "DocType", "for_document": "Address", "reference_type": "Custom DocPerm"},
		fields=["name", "status", "reference", "changes"],
	)
	changed_rules = set()
	for log in logs:
		if log.status in ("Removed", "Updated"):
			changed_rules.add(log.reference or log.name)
	changed_roles = set()
	if changed_rules:
		changed_roles.update(
			frappe.get_all("Custom DocPerm", filters={"name": ("in", list(changed_rules))}, pluck="role")
		)
	for log in logs:
		if (log.reference or log.name) not in changed_rules:
			continue
		try:
			logged = json.loads(log.changes) or {}
		except (TypeError, ValueError):
			continue
		changed_roles.update(((logged.get("from") or {}).get("role"), (logged.get("to") or {}).get("role")))
	if "Accounts Manager" in changed_roles:
		print("Address / Accounts Manager: skipped, this site changed the rule")
		return
	add_permission("Address", "Accounts Manager", 0, "read")
	update_permission_property("Address", "Accounts Manager", 0, "export", 0)
	frappe.clear_cache(doctype="Address")
	print("Address / Accounts Manager: granted read")


def get_role_rules(doctype: str, role: str) -> list:
	# frappe.get_meta reads only shipped rules while a patch or install runs; get_all_perms reads the site's.
	rules = []
	for rule in get_all_perms(role):
		if rule.parent == doctype:
			rules.append(rule)
	return rules


def make_default_operations():
	for operation in ["Assembly"]:
		if not frappe.db.exists("Operation", operation):
			doc = frappe.get_doc({"doctype": "Operation", "name": operation})
			doc.flags.ignore_mandatory = True
			doc.insert(ignore_permissions=True)


def create_shop_floor_roles():
	"""Roles that drive the Shop Floor page's two experiences (manager board vs operator view)."""
	for role_name in ("Shop Floor Manager", "Shop Floor User"):
		if not frappe.db.exists("Role", role_name):
			frappe.get_doc({"doctype": "Role", "role_name": role_name, "desk_access": 1}).insert(
				ignore_permissions=True
			)


def set_single_defaults():
	for dt in (
		"Accounts Settings",
		"Print Settings",
		"Buying Settings",
		"Selling Settings",
		"Stock Settings",
	):
		default_values = frappe.get_all(
			"DocField", filters={"parent": dt}, fields=["fieldname", "default"], as_list=True
		)
		if default_values:
			try:
				doc = frappe.get_doc(dt, dt)
				for fieldname, value in default_values:
					doc.set(fieldname, value)
				doc.flags.ignore_mandatory = True
				doc.save()
			except frappe.ValidationError:
				pass

	setup_currency_exchange()


def setup_repost_defaults():
	accounts_settings = frappe.get_doc("Accounts Settings")
	for x in frappe.get_hooks("repost_allowed_doctypes"):
		accounts_settings.append("repost_allowed_types", {"document_type": x})
	accounts_settings.save()


def setup_currency_exchange():
	ces = frappe.get_single("Currency Exchange Settings")
	try:
		ces.service_provider = "frankfurter.dev - v2"
		ces.save()
	except frappe.ValidationError:
		pass


def create_print_setting_custom_fields():
	create_custom_fields(
		{
			"Print Settings": [
				{
					"label": _("Compact Item Print"),
					"fieldname": "compact_item_print",
					"fieldtype": "Check",
					"default": "1",
					"insert_after": "with_letterhead",
				},
				{
					"label": _("Print UOM after Quantity"),
					"fieldname": "print_uom_after_quantity",
					"fieldtype": "Check",
					"default": "0",
					"insert_after": "compact_item_print",
				},
				{
					"label": _("Print taxes with zero amount"),
					"fieldname": "print_taxes_with_zero_amount",
					"fieldtype": "Check",
					"default": "0",
					"insert_after": "allow_print_for_cancelled",
				},
			]
		}
	)


def create_marketing_campaign_custom_fields():
	create_custom_fields(
		{
			"UTM Campaign": [
				{
					"label": _("Messaging CRM Campaign"),
					"fieldname": "crm_campaign",
					"fieldtype": "Link",
					"options": "Campaign",
					"insert_after": "campaign_description",
				},
			]
		}
	)


def create_address_and_contact_custom_fields():
	create_custom_fields(
		{
			"Address": [
				{
					"label": _("Tax Category"),
					"fieldname": "tax_category",
					"fieldtype": "Link",
					"options": "Tax Category",
					"insert_after": "fax",
				},
				{
					"label": _("Is Your Company Address"),
					"fieldname": "is_your_company_address",
					"fieldtype": "Check",
					"default": "0",
					"insert_after": "linked_with",
					"permlevel": 1,
				},
			],
			"Contact": [
				{
					"label": _("Is Billing Contact"),
					"fieldname": "is_billing_contact",
					"fieldtype": "Check",
					"insert_after": "is_primary_contact",
				},
			],
		}
	)


def setup_company_address_permissions():
	"""Only Accounts Manager and System Manager may mark an address as the company's own (permlevel 1)."""
	grant_address_read_to_accounts_manager()

	for role in ("System Manager", "Accounts Manager"):
		add_permission("Address", role, 1)
		update_permission_property("Address", role, 1, "write", 1)


def create_default_success_action():
	for success_action in get_default_success_action():
		if not frappe.db.exists("Success Action", success_action.get("ref_doctype")):
			doc = frappe.get_doc(success_action)
			doc.insert(ignore_permissions=True)


def create_custom_company_links():
	"""Add link fields to Company in Email Account and Communication.

	These DocTypes are provided by the Frappe Framework but need to be associated
	with a company in ERPNext to allow for multitenancy. I.e. one company should
	not be able to access emails and communications from another company.
	"""
	create_custom_fields(
		{
			"Email Account": [
				{
					"label": _("Company"),
					"fieldname": "company",
					"fieldtype": "Link",
					"options": "Company",
					"insert_after": "email_id",
				},
			],
			"Communication": [
				{
					"label": _("Company"),
					"fieldname": "company",
					"fieldtype": "Link",
					"options": "Company",
					"insert_after": "email_account",
					"fetch_from": "email_account.company",
					"read_only": 1,
				},
			],
		},
	)


def add_company_to_session_defaults():
	settings = frappe.get_single("Session Default Settings")
	settings.append("session_defaults", {"ref_doctype": "Company"})
	settings.save()


def add_standard_navbar_items():
	navbar_settings = frappe.get_single("Navbar Settings")
	erpnext_navbar_items = [
		{
			"item_label": _("Documentation"),
			"item_type": "Route",
			"route": "https://docs.erpnext.com/",
			"is_standard": 1,
		},
		{
			"item_label": _("User Forum"),
			"item_type": "Route",
			"route": "https://discuss.frappe.io",
			"is_standard": 1,
		},
		{
			"item_label": _("Frappe School"),
			"item_type": "Route",
			"route": "https://frappe.io/school?utm_source=in_app",
			"is_standard": 1,
		},
		{
			"item_label": _("Report an Issue"),
			"item_type": "Route",
			"route": "https://github.com/frappe/erpnext/issues",
			"is_standard": 1,
		},
	]

	current_navbar_items = navbar_settings.help_dropdown
	navbar_settings.set("help_dropdown", [])

	for item in erpnext_navbar_items:
		current_labels = [item.get("item_label") for item in current_navbar_items]
		if item.get("item_label") not in current_labels:
			navbar_settings.append("help_dropdown", item)

	for item in current_navbar_items:
		navbar_settings.append(
			"help_dropdown",
			{
				"item_label": item.item_label,
				"item_type": item.item_type,
				"route": item.route,
				"action": item.action,
				"is_standard": item.is_standard,
				"hidden": item.hidden,
			},
		)

	navbar_settings.save()


def add_app_name():
	frappe.db.set_single_value("System Settings", "app_name", "ERPNext")


def update_roles():
	website_user_roles = ("Customer", "Supplier")
	for role in website_user_roles:
		if frappe.db.exists("Role", role):
			frappe.db.set_value("Role", role, "desk_access", 0)
		else:
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 0}).insert(
				ignore_permissions=True
			)


def create_default_role_profiles():
	for role_profile_name, roles in DEFAULT_ROLE_PROFILES.items():
		if frappe.db.exists("Role Profile", role_profile_name):
			role_profile = frappe.get_doc("Role Profile", role_profile_name)
			existing_roles = [row.role for row in role_profile.roles]

			role_profile.roles = [row for row in role_profile.roles if row.role in roles]

			for role in roles:
				if role not in existing_roles:
					role_profile.append("roles", {"role": role})

			role_profile.save(ignore_permissions=True)

			continue

		role_profile = frappe.new_doc("Role Profile")
		role_profile.role_profile = role_profile_name
		for role in roles:
			role_profile.append("roles", {"role": role})

		role_profile.insert(ignore_permissions=True)


def update_pegged_currencies():
	doc = frappe.get_doc("Pegged Currencies", "Pegged Currencies")

	existing_sources = {item.source_currency for item in doc.pegged_currency_item}

	currencies_to_add = [
		{"source_currency": "AED", "pegged_against": "USD", "pegged_exchange_rate": 3.6725},
		{"source_currency": "BHD", "pegged_against": "USD", "pegged_exchange_rate": 0.376},
		{"source_currency": "JOD", "pegged_against": "USD", "pegged_exchange_rate": 0.709},
		{"source_currency": "OMR", "pegged_against": "USD", "pegged_exchange_rate": 0.3845},
		{"source_currency": "QAR", "pegged_against": "USD", "pegged_exchange_rate": 3.64},
		{"source_currency": "SAR", "pegged_against": "USD", "pegged_exchange_rate": 3.75},
	]

	# Add items on pegged_currency_item if source_currency and pegged_against currency doc exist.

	currencies_exist = frappe.db.get_list(
		"Currency", {"name": ["in", ["AED", "BHD", "JOD", "OMR", "QAR", "SAR", "USD"]]}, pluck="name"
	)

	if "USD" not in currencies_exist:
		return

	for currency in currencies_to_add:
		if (
			currency["source_currency"] in currencies_exist
			and currency["source_currency"] not in existing_sources
		):
			doc.append("pegged_currency_item", currency)

	doc.save()


def set_default_print_formats():
	doctypes = (
		"Sales Order",
		"Sales Invoice",
		"Delivery Note",
		"Purchase Order",
		"Purchase Invoice",
		"POS Invoice",
		"Quotation",
		"Request for Quotation",
	)

	for doctype in doctypes:
		if frappe.get_meta(doctype).default_print_format:
			continue

		print_format = f"{doctype} Classic"
		if not frappe.db.exists("Print Format", print_format):
			continue

		frappe.make_property_setter(
			{
				"doctype": doctype,
				"doctype_or_field": "DocType",
				"property": "default_print_format",
				"value": print_format,
				"property_type": "Link",
			},
			validate_fields_for_doctype=False,
		)


def toggle_hidden_fields():
	from erpnext.accounts.doctype.accounts_settings.accounts_settings import (
		toggle_accounting_dimension_sections,
		toggle_loyalty_point_program_section,
		toggle_sales_discount_section,
		toggle_subscription_sections,
	)
	from erpnext.selling.doctype.selling_settings.selling_settings import (
		toggle_tracking_sales_commissions_section,
		toggle_utm_analytics_section,
	)

	acc_settings = frappe.get_doc("Accounts Settings")
	toggle_accounting_dimension_sections(not acc_settings.enable_accounting_dimensions)
	toggle_sales_discount_section(not acc_settings.enable_discounts_and_margin)
	toggle_subscription_sections(not acc_settings.enable_subscription)
	toggle_loyalty_point_program_section(not acc_settings.enable_loyalty_point_program)

	selling_settings = frappe.get_doc("Selling Settings")
	toggle_tracking_sales_commissions_section(not selling_settings.enable_tracking_sales_commissions)
	toggle_utm_analytics_section(not selling_settings.enable_utm)


DEFAULT_ROLE_PROFILES = {
	_("Inventory"): [
		"Stock User",
		"Stock Manager",
		"Item Manager",
	],
	_("Manufacturing"): [
		"Stock User",
		"Manufacturing User",
		"Manufacturing Manager",
	],
	_("Accounts"): [
		"Accounts User",
		"Accounts Manager",
	],
	_("Sales"): [
		"Sales User",
		"Stock User",
		"Sales Manager",
	],
	_("Purchase"): [
		"Item Manager",
		"Stock User",
		"Purchase User",
		"Purchase Manager",
	],
}


def after_app_install(app_name=None):
	if app_name == "crm":
		from erpnext.crm.frappe_crm_api import remove_allowed_users_on_crm_install

		remove_allowed_users_on_crm_install()


def after_app_uninstall(app_name=None):
	if app_name == "crm":
		from erpnext.crm.frappe_crm_api import disable_frappe_crm_data_synchronization_on_crm_uninstall

		disable_frappe_crm_data_synchronization_on_crm_uninstall()

		frappe.db.commit()  # nosemgrep

	if app_name == "mint":
		delete_mint_rule_link_fields()
		frappe.db.commit()  # nosemgrep


def delete_mint_rule_link_fields():
	# Mint leaves its rule link field on Bank Transaction after uninstall, breaking saves and list views
	if frappe.db.exists("DocType", "Mint Bank Transaction Rule"):
		return

	for name in frappe.get_all(
		"Custom Field", filters={"options": "Mint Bank Transaction Rule"}, pluck="name"
	):
		frappe.delete_doc("Custom Field", name, ignore_permissions=True)
