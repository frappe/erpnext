# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
import frappe.defaults
from frappe import _, msgprint, qb
from frappe.contacts.address_and_contact import (
	delete_contact_and_address,
	load_address_and_contact,
)
from frappe.contacts.doctype.address.address import render_address
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.model.naming import set_name_by_naming_series, set_name_from_naming_options
from frappe.model.utils.rename_doc import update_linked_doctypes
from frappe.query_builder import Criterion, CustomFunction, Field, functions
from frappe.query_builder.functions import Coalesce, IfNull, Sum
from frappe.utils import cint, cstr, flt, fmt_money, get_formatted_email, get_link_to_form, getdate, today
from frappe.utils.user import get_users_with_role

from erpnext import get_company_currency
from erpnext.accounts.party import (
	get_dashboard_info,
	validate_party_accounts,
	validate_party_currency_before_merging,
)
from erpnext.controllers.website_list_for_contact import (
	add_role_for_portal_user,
	link_portal_users_to_contacts,
)
from erpnext.stock.doctype.price_list.price_list import validate_default_price_list_side
from erpnext.utilities.transaction_base import TransactionBase


class Customer(TransactionBase):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.allowed_to_transact_with.allowed_to_transact_with import (
			AllowedToTransactWith,
		)
		from erpnext.accounts.doctype.party_account.party_account import PartyAccount
		from erpnext.selling.doctype.customer_credit_limit.customer_credit_limit import CustomerCreditLimit
		from erpnext.selling.doctype.sales_team.sales_team import SalesTeam
		from erpnext.selling.doctype.supplier_number_at_customer.supplier_number_at_customer import (
			SupplierNumberAtCustomer,
		)
		from erpnext.stock.doctype.company_restriction.company_restriction import CompanyRestriction
		from erpnext.utilities.doctype.portal_user.portal_user import PortalUser

		account_manager: DF.Link | None
		accounts: DF.Table[PartyAccount]
		alias: DF.Data | None
		allowed_companies: DF.TableMultiSelect[CompanyRestriction]
		companies: DF.Table[AllowedToTransactWith]
		credit_limits: DF.Table[CustomerCreditLimit]
		customer_details: DF.Text | None
		customer_group: DF.Link | None
		customer_name: DF.Data
		customer_pos_id: DF.Data | None
		customer_primary_address: DF.Link | None
		customer_primary_contact: DF.Link | None
		customer_type: DF.Literal["Company", "Individual", "Partnership"]
		default_bank_account: DF.Link | None
		default_commission_rate: DF.Float
		default_currency: DF.Link | None
		default_price_list: DF.Link | None
		default_sales_partner: DF.Link | None
		disabled: DF.Check
		dn_required: DF.Check
		email_id: DF.ReadOnly | None
		first_name: DF.ReadOnly | None
		gender: DF.Link | None
		image: DF.AttachImage | None
		industry: DF.Link | None
		is_frozen: DF.Check
		is_internal_customer: DF.Check
		language: DF.Link | None
		last_name: DF.ReadOnly | None
		lead_name: DF.Link | None
		loyalty_program: DF.Link | None
		loyalty_program_tier: DF.Data | None
		market_segment: DF.Link | None
		mobile_no: DF.ReadOnly | None
		naming_series: DF.Literal["CUST-.YYYY.-"]
		on_hold: DF.Check
		opportunity_name: DF.Link | None
		payment_terms: DF.Link | None
		portal_users: DF.Table[PortalUser]
		primary_address: DF.TextEditor | None
		prospect_name: DF.Link | None
		release_date: DF.Date | None
		represents_company: DF.Link | None
		restrict_to_companies: DF.Check
		sales_team: DF.Table[SalesTeam]
		so_required: DF.Check
		supplier_numbers: DF.Table[SupplierNumberAtCustomer]
		tax_category: DF.Link | None
		tax_id: DF.Data | None
		tax_withholding_category: DF.Link | None
		tax_withholding_group: DF.Link | None
		territory: DF.Link | None
		website: DF.Data | None
	# end: auto-generated types

	def onload(self):
		"""Load address and contacts in `__onload`"""
		load_address_and_contact(self)
		self.load_dashboard_info()

	def load_dashboard_info(self):
		info = get_dashboard_info(self.doctype, self.name, self.loyalty_program)
		self.set_onload("dashboard_info", info)

	def before_save(self):
		if not self.on_hold:
			self.release_date = None

	def autoname(self):
		cust_master_name = frappe.defaults.get_global_default("cust_master_name")
		if cust_master_name == "Customer Name":
			self.name = self.get_customer_name()
		elif cust_master_name == "Naming Series":
			set_name_by_naming_series(self)
		else:
			set_name_from_naming_options(frappe.get_meta(self.doctype).autoname, self)

	def get_customer_name(self):
		self.customer_name = cstr(self.customer_name).strip()
		if not self.customer_name:
			frappe.throw(_("Customer Name is mandatory"), frappe.MandatoryError)

		if frappe.db.get_value("Customer", self.customer_name) and not frappe.flags.in_import:
			name_prefix = f"{self.customer_name} - %"

			if frappe.db.db_type == "postgres":
				# Postgres: extract trailing digits (e.g. "Customer - 3") and cast to int.
				# NOTE: PostgreSQL is strict about types; MySQL's UNSIGNED cast does not exist.
				count = frappe.db.sql(
					"""
					SELECT COALESCE(
						MAX(CAST(SUBSTRING(name FROM '\\d+$') AS INTEGER)),
						0
					)
					FROM tabCustomer
					WHERE name LIKE %(name_prefix)s
					""",
					{"name_prefix": name_prefix},
					as_list=1,
				)[0][0]
			else:
				# MariaDB/MySQL: keep existing behavior.
				count = frappe.db.sql(
					"""
					SELECT COALESCE(
						MAX(CAST(SUBSTRING_INDEX(name, ' ', -1) AS UNSIGNED)),
						0
					)
					FROM tabCustomer
					WHERE name LIKE %(name_prefix)s
					""",
					{"name_prefix": name_prefix},
					as_list=1,
				)[0][0]
			count = cint(count) + 1

			new_customer_name = f"{self.customer_name} - {cstr(count)}"

			msgprint(
				_("Changed customer name to '{}' as '{}' already exists.").format(
					new_customer_name, self.customer_name
				),
				title=_("Note"),
				indicator="yellow",
				alert=True,
			)

			return new_customer_name

		return self.customer_name

	def after_insert(self):
		"""If customer created from Lead, update customer id in quotations, opportunities"""
		self.update_lead_status()

	def validate(self):
		self.flags.is_new_doc = self.is_new()
		self.flags.old_lead = self.lead_name
		self.validate_customer_group()
		if self.has_value_changed("customer_primary_address"):
			self.primary_address = render_address(
				self.customer_primary_address, check_permissions=not self.flags.ignore_permissions
			)
		self.validate_lead_not_converted()
		validate_party_accounts(self)
		self.validate_duplicate_credit_limit_company()
		self.validate_credit_limit_on_change()
		self.set_loyalty_program()
		self.check_customer_group_change()
		self.validate_default_bank_account()
		self.validate_internal_customer()
		self.validate_primary_contact_and_address()
		self.validate_prospect_not_converted()
		self.add_role_for_user()
		self.validate_currency_for_receivable_payable_and_advance_account()
		validate_default_price_list_side(self.default_price_list, "selling")

		# set loyalty program tier
		if not self.is_new() and (customer := self.get_doc_before_save()):
			if self.loyalty_program == customer.loyalty_program and not self.loyalty_program_tier:
				self.loyalty_program_tier = customer.loyalty_program_tier

		if self.sales_team:
			total = sum(flt(member.allocated_percentage) for member in self.sales_team)
			if flt(total, self.precision("allocated_percentage", "sales_team")) != 100:
				frappe.throw(_("Total contribution percentage should be equal to 100"))

	def validate_lead_not_converted(self):
		if not (self.is_new() and self.lead_name):
			return

		if customer := frappe.db.exists("Customer", {"lead_name": self.lead_name}):
			frappe.throw(
				_("Lead {0} is already converted to Customer {1}").format(
					frappe.bold(self.lead_name), get_link_to_form("Customer", customer)
				),
				frappe.DuplicateEntryError,
			)

	@frappe.whitelist(methods=["POST"])
	def get_customer_group_details(self):
		doc = frappe.get_doc("Customer Group", self.customer_group)
		self.accounts = []
		self.credit_limits = []
		self.payment_terms = self.default_price_list = ""

		tables = [
			["accounts", ["account", "advance_account"]],
			["credit_limits", ["credit_limit", "overdue_billing_threshold", "bypass_credit_limit_check"]],
		]
		fields = ["payment_terms", "default_price_list"]

		for row in tables:
			table, table_fields = row[0], row[1]
			if not doc.get(table):
				continue

			for entry in doc.get(table):
				child = self.append(table)
				child.update({"company": entry.company})
				child.update({field: entry.get(field) for field in table_fields})

		for field in fields:
			if not doc.get(field):
				continue
			self.update({field: doc.get(field)})

		self.save()

	def check_customer_group_change(self):
		frappe.flags.customer_group_changed = False

		if not self.get("__islocal"):
			if self.customer_group != frappe.db.get_value("Customer", self.name, "customer_group"):
				frappe.flags.customer_group_changed = True

	def validate_default_bank_account(self):
		if self.default_bank_account:
			is_company_account = frappe.db.get_value(
				"Bank Account", self.default_bank_account, "is_company_account"
			)
			if not is_company_account:
				frappe.throw(
					_("{0} is not a company bank account").format(frappe.bold(self.default_bank_account))
				)

	def validate_internal_customer(self):
		if not self.is_internal_customer:
			self.represents_company = ""
			return

		if self.disabled:
			return

		internal_customer = frappe.db.get_value(
			"Customer",
			{
				"is_internal_customer": 1,
				"represents_company": self.represents_company,
				"disabled": 0,
				"name": ("!=", self.name),
			},
			"name",
		)

		if internal_customer:
			internal_customer_link = get_link_to_form("Customer", internal_customer)
			frappe.throw(
				_(
					"Internal Customer {0} already exists for {1}. Disable it to make this Customer internal."
				).format(
					internal_customer_link,
					frappe.bold(self.represents_company),
				),
				title=_("Internal Customer Already Exists"),
			)

	def validate_primary_contact_and_address(self):
		for fieldname, doctype in (
			("customer_primary_contact", "Contact"),
			("customer_primary_address", "Address"),
		):
			name = self.get(fieldname)
			if name and self.has_value_changed(fieldname) and not self.is_linked_to_self(doctype, name):
				frappe.throw(
					_("{0} {1} is not linked to Customer {2}").format(
						_(doctype), frappe.bold(name), frappe.bold(self.name)
					)
				)

	def is_linked_to_self(self, doctype, name):
		allowed_links = {("Customer", self.name)}
		if self.is_new():
			# Lead, Opportunity and Prospect contacts and addresses get linked to the customer on insert.
			allowed_links |= {
				("Lead", self.lead_name),
				("Opportunity", self.opportunity_name),
				("Prospect", self.prospect_name),
			}

		links = frappe.get_all(
			"Dynamic Link",
			filters={"parenttype": doctype, "parent": name},
			fields=["link_doctype", "link_name"],
		)
		return any((link.link_doctype, link.link_name) in allowed_links for link in links)

	def on_update(self):
		self.validate_name_with_customer_group()
		self.create_primary_contact()
		self.create_primary_address()

		if self.flags.old_lead != self.lead_name:
			self.update_lead_status()

		if self.flags.is_new_doc:
			self.link_address_and_contact()
			self.copy_communication()

		self.update_customer_groups()

		link_portal_users_to_contacts(self)

	def add_role_for_user(self):
		for portal_user in self.portal_users:
			add_role_for_portal_user(portal_user, "Customer")

	def update_customer_groups(self):
		ignore_doctypes = ["Lead", "Opportunity", "POS Profile", "Tax Rule", "Pricing Rule"]
		if frappe.flags.customer_group_changed:
			update_linked_doctypes(
				"Customer", self.name, "Customer Group", self.customer_group, ignore_doctypes
			)

	def create_primary_contact(self):
		if not self.customer_primary_contact and not self.lead_has_contact():
			if self.mobile_no or self.email_id or self.first_name or self.last_name:
				contact = make_contact(self)
				self.db_set("customer_primary_contact", contact.name)
				self.db_set("mobile_no", self.mobile_no)
				self.db_set("email_id", self.email_id)
		elif self.customer_primary_contact:
			frappe.set_value("Contact", self.customer_primary_contact, "is_primary_contact", 1)  # ensure

	def lead_has_contact(self) -> bool:
		"""The lead's contacts are linked to the customer instead of making a new one."""
		return bool(
			self.lead_name
			and frappe.db.exists(
				"Dynamic Link", {"parenttype": "Contact", "link_doctype": "Lead", "link_name": self.lead_name}
			)
		)

	def create_primary_address(self):
		from frappe.contacts.doctype.address.address import get_address_display

		if self.flags.is_new_doc and self.get("address_line1"):
			address = make_address(self)
			address_display = get_address_display(address.name)

			self.db_set("customer_primary_address", address.name)
			self.db_set("primary_address", address_display)
		elif self.customer_primary_address:
			frappe.set_value("Address", self.customer_primary_address, "is_primary_address", 1)  # ensure

	def update_lead_status(self):
		"""If Customer created from Lead, update lead status to "Converted"
		update Customer link in Quotation, Opportunity"""
		if not self.lead_name:
			return

		lead = frappe.get_doc("Lead", self.lead_name)
		lead.db_set("status", "Converted")
		lead.update_prospect()
		for doctype, party_type_field in (("Quotation", "quotation_to"), ("Opportunity", "opportunity_from")):
			self.link_lead_records(doctype, party_type_field)

	def link_lead_records(self, doctype: str, party_type_field: str):
		names = [
			name
			for name in frappe.get_all(
				doctype, {party_type_field: "Lead", "party_name": self.lead_name}, pluck="name"
			)
			if frappe.has_permission(doctype, "write", name)
		]
		if names:
			frappe.db.set_value(
				doctype,
				{"name": ("in", names), party_type_field: "Lead", "party_name": self.lead_name},
				{party_type_field: "Customer", "party_name": self.name},
			)

	def link_address_and_contact(self):
		linked_documents = {
			"Lead": self.lead_name,
			"Opportunity": self.opportunity_name,
			"Prospect": self.prospect_name,
		}
		for doctype, docname in linked_documents.items():
			# assign lead, opportunity and prospect address and contact to customer (if already not set)
			if not docname:
				continue

			linked_contacts_and_addresses = frappe.get_all(
				"Dynamic Link",
				filters=[
					["parenttype", "in", ["Contact", "Address"]],
					["link_doctype", "=", doctype],
					["link_name", "=", docname],
				],
				fields=["parent as name", "parenttype as doctype"],
			)

			for row in linked_contacts_and_addresses:
				linked_doc = frappe.get_doc(row.doctype, row.name)
				if not linked_doc.has_link("Customer", self.name):
					linked_doc.append("links", dict(link_doctype="Customer", link_name=self.name))
					linked_doc.save(ignore_permissions=self.flags.ignore_permissions)

	def copy_communication(self):
		if not self.lead_name or not frappe.db.get_single_value(
			"CRM Settings", "carry_forward_communication_and_comments"
		):
			return

		from erpnext.crm.utils import copy_comments, link_communications

		copy_comments("Lead", self.lead_name, self, self.flags.ignore_permissions)
		link_communications("Lead", self.lead_name, self, self.flags.ignore_permissions)

	def validate_name_with_customer_group(self, name=None):
		if frappe.db.exists("Customer Group", name or self.name):
			frappe.throw(
				_(
					"A Customer Group exists with same name please change the Customer name or rename the Customer Group"
				),
				frappe.NameError,
			)

	def validate_prospect_not_converted(self):
		if not (self.is_new() and self.prospect_name):
			return

		customer = frappe.db.exists("Customer", {"prospect_name": self.prospect_name})
		if not customer:
			return

		message = _("Prospect {0} is already converted to a Customer").format(frappe.bold(self.prospect_name))
		if frappe.has_permission("Customer", "read", customer):
			message = _("Prospect {0} is already converted to Customer {1}").format(
				frappe.bold(self.prospect_name), get_link_to_form("Customer", customer)
			)
		frappe.throw(message, frappe.DuplicateEntryError)

	def validate_customer_group(self):
		if not self.customer_group:
			return

		is_group = frappe.db.get_value("Customer Group", self.customer_group, "is_group")
		if is_group:
			frappe.throw(
				_("Cannot select a Group type Customer Group. Please select a non-group Customer Group."),
				title=_("Invalid Customer Group"),
			)

	def validate_duplicate_credit_limit_company(self):
		companies = set()
		for limit in self.credit_limits:
			if limit.company in companies:
				frappe.throw(_("Credit limit is already defined for the Company {0}").format(limit.company))
			companies.add(limit.company)

	def validate_credit_limit_on_change(self):
		if self.get("__islocal") or not self.credit_limits:
			return

		past_credit_limits = [
			d.credit_limit
			for d in frappe.db.get_all(
				"Customer Credit Limit",
				filters={"parent": self.name},
				fields=["credit_limit"],
				order_by="company",
			)
		]

		current_credit_limits = [d.credit_limit for d in sorted(self.credit_limits, key=lambda k: k.company)]

		if past_credit_limits == current_credit_limits:
			return

		for limit in self.credit_limits:
			if not flt(limit.credit_limit):
				continue

			outstanding_amt = get_customer_outstanding(
				self.name, limit.company, ignore_outstanding_sales_order=limit.bypass_credit_limit_check
			)
			if flt(limit.credit_limit) < outstanding_amt:
				frappe.throw(
					_(
						"""New credit limit is less than current outstanding amount for the customer. Credit limit has to be atleast {0}"""
					).format(outstanding_amt)
				)

	def on_trash(self):
		if self.customer_primary_contact:
			self.db_set("customer_primary_contact", None)
		if self.customer_primary_address:
			self.db_set("customer_primary_address", None)

		delete_contact_and_address("Customer", self.name)
		if self.lead_name:
			frappe.db.sql("update `tabLead` set status='Interested' where name=%s", self.lead_name)

	def before_rename(self, olddn, newdn, merge=False):
		self.validate_name_with_customer_group(newdn)
		if merge:
			validate_party_currency_before_merging("Customer", olddn, newdn)

	def after_rename(self, olddn, newdn, merge=False):
		if frappe.defaults.get_global_default("cust_master_name") == "Customer Name":
			self.db_set("customer_name", newdn)

	def set_loyalty_program(self):
		if self.loyalty_program:
			return

		loyalty_program = get_loyalty_programs(self)
		if not loyalty_program:
			return

		if len(loyalty_program) == 1:
			self.loyalty_program = loyalty_program[0]
		else:
			frappe.msgprint(
				_("Multiple Loyalty Programs found for Customer {}. Please select manually.").format(
					frappe.bold(self.customer_name)
				)
			)


@frappe.whitelist()
def make_quotation(source_name: str, target_doc: str | Document | None = None) -> Document:
	target_doc = get_mapped_doc(
		"Customer",
		source_name,
		{"Customer": {"doctype": "Quotation", "field_map": {"name": "party_name"}}},
		target_doc,
	)

	target_doc.quotation_to = "Customer"

	price_list, currency = frappe.db.get_value(
		"Customer", {"name": source_name}, ["default_price_list", "default_currency"]
	)
	if price_list:
		target_doc.selling_price_list = price_list
	if currency:
		target_doc.currency = currency

	target_doc.run_method("set_missing_values")
	target_doc.run_method("set_other_charges")
	target_doc.run_method("calculate_taxes_and_totals")

	return target_doc


@frappe.whitelist()
def make_opportunity(source_name, target_doc=None):
	def set_missing_values(source, target):
		_set_missing_values(source, target)

	target_doc = get_mapped_doc(
		"Customer",
		source_name,
		{
			"Customer": {
				"doctype": "Opportunity",
				"field_map": {
					"name": "party_name",
					"doctype": "opportunity_from",
				},
			}
		},
		target_doc,
		set_missing_values,
	)

	return target_doc


@frappe.whitelist()
def make_payment_entry(source_name, target_doc=None):
	def set_missing_values(source, target):
		_set_missing_values(source, target)

	target_doc = get_mapped_doc(
		"Customer",
		source_name,
		{
			"Customer": {
				"doctype": "Payment Entry",
				"field_map": {
					"name": "party",
				},
			}
		},
		target_doc,
		set_missing_values,
	)
	target_doc.party_type = "Customer"
	target_doc.party_name = target_doc.party

	return target_doc


def _set_missing_values(source, target):
	from frappe.contacts.doctype.address.address import get_default_address
	from frappe.contacts.doctype.contact.contact import get_default_contact

	address = source.customer_primary_address
	if not address or frappe.db.get_value("Address", address, "disabled"):
		address = get_default_address(source.doctype, source.name)
	contact = source.customer_primary_contact or get_default_contact(source.doctype, source.name)

	if address:
		target.customer_address = address

	if contact:
		target.contact_person = contact
		target.contact_display, target.contact_email, target.contact_mobile = frappe.get_value(
			"Contact", contact, ["full_name", "email_id", "mobile_no"]
		)


@frappe.whitelist()
def get_loyalty_programs(doc):
	"""returns applicable loyalty programs for a customer"""

	lp_details = []
	loyalty_programs = frappe.get_all(
		"Loyalty Program",
		fields=["name", "customer_group", "customer_territory"],
		filters=[
			["auto_opt_in", "=", 1],
			["from_date", "<=", today()],
			[functions.IfNull(Field("to_date"), "2500-01-01"), ">=", today()],
		],
	)

	for loyalty_program in loyalty_programs:
		if (
			not loyalty_program.customer_group
			or doc.customer_group in get_nested_links("Customer Group", loyalty_program.customer_group)
		) and (
			not loyalty_program.customer_territory
			or doc.territory in get_nested_links("Territory", loyalty_program.customer_territory)
		):
			lp_details.append(loyalty_program.name)

	return lp_details


def get_nested_links(link_doctype, link_name, ignore_permissions=False):
	# ignore_permissions is kept for existing callers; eligibility must not depend on the viewer
	return [link_name, *frappe.db.get_descendants(link_doctype, link_name)]


def is_customer_blocked(customer: str) -> bool:
	on_hold, release_date = frappe.db.get_value("Customer", customer, ["on_hold", "release_date"])
	if not on_hold:
		return False
	return not release_date or getdate(today()) < getdate(release_date)


def check_credit_limit(customer, company, ignore_outstanding_sales_order=False, extra_amount=0):
	credit_limit = get_credit_limit(customer, company)
	if not credit_limit:
		return

	customer_outstanding = get_customer_outstanding(customer, company, ignore_outstanding_sales_order)
	if extra_amount > 0:
		customer_outstanding += flt(extra_amount)
	customer_outstanding = flt(
		customer_outstanding,
		frappe.get_precision("Customer Credit Limit", "credit_limit", get_company_currency(company)),
	)

	if credit_limit > 0 and customer_outstanding > credit_limit:
		message = _("Credit limit has been crossed for customer {0} ({1}/{2})").format(
			customer, customer_outstanding, credit_limit
		)

		message += "<br><br>"

		# If not authorized person raise exception
		credit_controller_role = frappe.get_single_value("Accounts Settings", "credit_controller")
		if not credit_controller_role or credit_controller_role not in frappe.get_roles():
			credit_controller_users = get_credit_controller_users()

			# form a list of emails and names to show to the user
			credit_controller_users_formatted = [
				get_formatted_email(user).replace("<", "(").replace(">", ")")
				for user in credit_controller_users
			]
			if not credit_controller_users_formatted:
				frappe.throw(
					_("Please contact your administrator to extend the credit limits for {0}.").format(
						customer
					)
				)

			user_list = "<br><br><ul><li>{}</li></ul>".format("<li>".join(credit_controller_users_formatted))

			message += _(
				"Please contact any of the following users to extend the credit limits for {0}: {1}"
			).format(customer, user_list)

			# if the current user does not have permissions to override credit limit,
			# prompt them to send out an email to the controller users
			primary_action = (
				{
					"label": "Send Email",
					"server_action": "erpnext.selling.doctype.customer.customer.send_emails",
					"hide_on_success": True,
					"args": {"customer": customer, "company": company},
				}
				if frappe.has_permission("Customer", ptype="email", doc=customer)
				else None
			)

			frappe.msgprint(
				message,
				title=_("Credit Limit Crossed"),
				raise_exception=1,
				primary_action=primary_action,
			)


@frappe.whitelist(methods=["POST"])
def send_emails(customer: str, company: str):
	frappe.has_permission("Customer", ptype="email", doc=customer, throw=True)
	currency = get_company_currency(company)
	outstanding = get_customer_outstanding(
		customer, company, is_sales_order_credit_check_bypassed(customer, company)
	)
	subject = _("Credit limit reached for customer {0}").format(customer)
	message = _(
		"A transaction for customer {0} is blocked by its credit limit. Current outstanding: {1}, credit limit: {2}"
	).format(
		customer,
		fmt_money(outstanding, currency=currency),
		fmt_money(get_credit_limit(customer, company), currency=currency),
	)
	frappe.sendmail(recipients=get_credit_controller_users(), subject=subject, message=message)


def get_credit_controller_users():
	credit_controller_role = frappe.get_single_value("Accounts Settings", "credit_controller")
	return get_users_with_role(credit_controller_role or "Sales Master Manager")


def check_overdue_billing_threshold(customer: str, company: str) -> None:
	if not frappe.get_single_value("Accounts Settings", "enable_overdue_billing_threshold"):
		return

	threshold = get_overdue_billing_threshold(customer, company)
	if not threshold:
		return

	overdue_amount = get_customer_overdue_amount(customer, company)
	if overdue_amount <= threshold:
		return

	bypass_role = frappe.get_single_value("Accounts Settings", "role_allowed_to_bypass_overdue_billing")
	if bypass_role and bypass_role in frappe.get_roles():
		return

	company_currency = frappe.get_cached_value("Company", company, "default_currency")
	frappe.throw(
		_("Overdue Limit crossed for customer {0}. Overdue amount {1} exceeds the allowed limit {2}.").format(
			customer,
			fmt_money(overdue_amount, currency=company_currency),
			fmt_money(threshold, currency=company_currency),
		),
		title=_("Overdue Limit Crossed"),
	)


def get_overdue_billing_threshold(customer: str, company: str) -> float:
	"""Overdue limit set on the customer, falling back to its customer group."""
	threshold = frappe.db.get_value(
		"Customer Credit Limit",
		{"parent": customer, "parenttype": "Customer", "company": company},
		"overdue_billing_threshold",
	)

	if not threshold:
		customer_group = frappe.get_cached_value("Customer", customer, "customer_group")
		threshold = frappe.db.get_value(
			"Customer Credit Limit",
			{"parent": customer_group, "parenttype": "Customer Group", "company": company},
			"overdue_billing_threshold",
		)

	return flt(threshold)


def get_customer_overdue_amount(customer: str, company: str) -> float:
	"""Amount the customer owes past its due date, in company currency.

	Reads the Payment Ledger, the same source as `outstanding_amount`, so this agrees
	with the Overdue status the invoice list already shows.
	"""
	invoices = get_outstanding_invoices_for_customer(customer, company)
	if not invoices:
		return 0.0

	payable_amounts = get_past_due_payable_amounts([d.name for d in invoices])
	return flt(sum(get_overdue_portion(d, payable_amounts.get(d.name)) for d in invoices))


def get_outstanding_invoices_for_customer(customer: str, company: str) -> list[frappe._dict]:
	from frappe.query_builder.functions import Sum

	ple = frappe.qb.DocType("Payment Ledger Entry")
	sales_invoice = frappe.qb.DocType("Sales Invoice")

	# the Payment Ledger, not the GL, carries allocations made after submit (reconciled advances).
	# `amount` is booked in company currency, so this is comparable to the overdue limit.
	outstanding = Sum(ple.amount)

	return (
		frappe.qb.from_(ple)
		.inner_join(sales_invoice)
		.on(sales_invoice.name == ple.against_voucher_no)
		.select(
			sales_invoice.name,
			sales_invoice.due_date,
			sales_invoice.base_grand_total,
			outstanding.as_("outstanding"),
		)
		.where(ple.party_type == "Customer")
		.where(ple.party == customer)
		.where(ple.company == company)
		.where(ple.delinked == 0)
		.where(ple.against_voucher_type == "Sales Invoice")
		.groupby(sales_invoice.name, sales_invoice.due_date, sales_invoice.base_grand_total)
		.having(outstanding > 0)
	).run(as_dict=True)


def get_past_due_payable_amounts(invoices: list[str]) -> dict[str, float]:
	from frappe.query_builder.functions import Sum

	payment_schedule = frappe.qb.DocType("Payment Schedule")

	rows = (
		frappe.qb.from_(payment_schedule)
		.select(payment_schedule.parent, Sum(payment_schedule.base_payment_amount).as_("payable"))
		.where(payment_schedule.parenttype == "Sales Invoice")
		.where(payment_schedule.parent.isin(invoices))
		.where(payment_schedule.due_date < getdate())
		.groupby(payment_schedule.parent)
	).run(as_dict=True)

	return {d.parent: flt(d.payable) for d in rows}


def get_overdue_portion(invoice: frappe._dict, payable_amount: float | None) -> float:
	outstanding = flt(invoice.outstanding)

	# No payable amount means either a schedule-less invoice (POS, opening) or one whose terms are
	# all still in the future. Both are answered by the invoice due date, which is the last term.
	if payable_amount is None:
		return outstanding if invoice.due_date and getdate(invoice.due_date) < getdate() else 0.0

	paid = flt(invoice.base_grand_total) - outstanding
	return min(max(payable_amount - paid, 0.0), outstanding)


def get_customer_outstanding(customer, company, ignore_outstanding_sales_order=False, cost_center=None):
	# Outstanding based on GL Entries
	cond = ""
	if cost_center:
		lft, rgt = frappe.get_cached_value("Cost Center", cost_center, ["lft", "rgt"])

		cond = f""" and cost_center in (select name from `tabCost Center` where
			lft >= {lft} and rgt <= {rgt})"""

	outstanding_based_on_gle = frappe.db.sql(
		f"""
		select sum(debit) - sum(credit)
		from `tabGL Entry` where party_type = 'Customer'
		and is_cancelled = 0 and party = %s
		and company=%s {cond}""",
		(customer, company),
	)

	outstanding_based_on_gle = flt(outstanding_based_on_gle[0][0]) if outstanding_based_on_gle else 0

	outstanding_based_on_so = get_sales_order_outstanding(
		customer, company, delivered_only=ignore_outstanding_sales_order
	)

	DeliveryNote = frappe.qb.DocType("Delivery Note")
	DeliveryNoteItem = frappe.qb.DocType("Delivery Note Item")
	SalesInvoice = frappe.qb.DocType("Sales Invoice")
	SalesInvoiceItem = frappe.qb.DocType("Sales Invoice Item")

	returned_items = (
		frappe.qb.from_(DeliveryNoteItem)
		.join(DeliveryNote)
		.on(DeliveryNote.name == DeliveryNoteItem.parent)
		.select(DeliveryNoteItem.name, DeliveryNoteItem.dn_detail)
		.where(DeliveryNote.customer == customer)
		.where(DeliveryNote.company == company)
		.where(DeliveryNote.docstatus == 1)
		.where(DeliveryNote.is_return == 1)
	).as_("returned_items")
	# Credits against a return delivery reduce the original delivery row's billed quantity.
	billed_dn_detail = Coalesce(returned_items.dn_detail, SalesInvoiceItem.dn_detail)

	si_subquery = (
		frappe.qb.from_(SalesInvoiceItem)
		.join(SalesInvoice)
		.on(SalesInvoice.name == SalesInvoiceItem.parent)
		.left_join(returned_items)
		.on((returned_items.name == SalesInvoiceItem.dn_detail) & (SalesInvoice.is_return == 1))
		.select(billed_dn_detail.as_("dn_detail"), Sum(SalesInvoiceItem.stock_qty).as_("billed_qty"))
		.where(SalesInvoiceItem.docstatus == 1)
		.where(SalesInvoice.customer == customer)
		.where(SalesInvoice.company == company)
		.where((SalesInvoice.is_return == 0) | (SalesInvoice.update_billed_amount_in_delivery_note == 1))
		.groupby(billed_dn_detail)
	)
	returned_qty = IfNull(DeliveryNoteItem.returned_qty, 0.0)

	dn_query = (
		frappe.qb.from_(DeliveryNote)
		.join(DeliveryNoteItem)
		.on(DeliveryNote.name == DeliveryNoteItem.parent)
		.left_join(si_subquery)
		.on(DeliveryNoteItem.name == si_subquery.dn_detail)
		.select(
			Sum(
				(
					DeliveryNoteItem.base_net_amount
					* (DeliveryNoteItem.stock_qty - IfNull(si_subquery.billed_qty, 0.0) - returned_qty)
					/ DeliveryNoteItem.stock_qty
					/ DeliveryNote.base_net_total
				)
				* DeliveryNote.base_grand_total
			)
		)
		.where(DeliveryNote.customer == customer)
		.where(DeliveryNote.company == company)
		.where(DeliveryNote.docstatus == 1)
		.where(DeliveryNote.base_net_total > 0)
		.where(DeliveryNote.status.notin(["Closed", "Stopped"]))
		.where(DeliveryNoteItem.stock_qty > IfNull(si_subquery.billed_qty, 0.0) + returned_qty)
		.where(
			Criterion.any(
				[DeliveryNoteItem.against_sales_order.isnull(), DeliveryNoteItem.against_sales_order == ""]
			)
		)
		.where(
			Criterion.any(
				[
					DeliveryNoteItem.against_sales_invoice.isnull(),
					DeliveryNoteItem.against_sales_invoice == "",
				]
			)
		)
	)

	dn_res = dn_query.run()
	outstanding_based_on_dn = flt(dn_res[0][0]) if dn_res and dn_res[0][0] is not None else 0.0

	return outstanding_based_on_gle + outstanding_based_on_so + outstanding_based_on_dn


def get_sales_order_outstanding(customer, company, delivered_only=False):
	SalesOrder = frappe.qb.DocType("Sales Order")
	query = (
		frappe.qb.from_(SalesOrder)
		.where(SalesOrder.customer == customer)
		.where(SalesOrder.company == company)
		.where(SalesOrder.docstatus == 1)
		.where(SalesOrder.per_billed < 100)
		.where(SalesOrder.status != "Closed")
	)

	if delivered_only:
		SalesOrderItem = frappe.qb.DocType("Sales Order Item")
		Greatest = CustomFunction("GREATEST", ["a", "b"])
		# Billing ahead of delivery is already in the ledger, so only the delivered excess counts.
		unbilled_delivered_share = Greatest(
			SalesOrderItem.delivered_qty / SalesOrderItem.qty
			- SalesOrderItem.billed_amt / SalesOrderItem.amount,
			0,
		)
		query = (
			query.join(SalesOrderItem)
			.on(SalesOrderItem.parent == SalesOrder.name)
			.select(
				Sum(
					unbilled_delivered_share
					* SalesOrderItem.base_net_amount
					/ SalesOrder.base_net_total
					* SalesOrder.base_grand_total
				)
			)
			.where(SalesOrder.base_net_total > 0)
			.where(SalesOrderItem.amount > 0)
			.where(SalesOrderItem.delivered_qty > 0)
		)
	else:
		query = query.select(Sum(SalesOrder.base_grand_total * (100 - SalesOrder.per_billed) / 100))

	res = query.run()
	return flt(res[0][0]) if res and res[0][0] is not None else 0.0


def get_credit_limit(customer, company):
	return get_credit_limit_settings(customer, company)[0]


def is_sales_order_credit_check_bypassed(customer, company):
	return get_credit_limit_settings(customer, company)[1]


def get_credit_limit_settings(customer, company):
	credit_limit, bypass = 0.0, False

	if customer:
		customer_limit = frappe.db.get_value(
			"Customer Credit Limit",
			{"parent": customer, "parenttype": "Customer", "company": company},
			["credit_limit", "bypass_credit_limit_check"],
			as_dict=True,
		)
		if customer_limit:
			credit_limit = flt(customer_limit.credit_limit)
			bypass = bool(customer_limit.bypass_credit_limit_check)

		if not credit_limit:
			customer_group = frappe.get_cached_value("Customer", customer, "customer_group")
			group_limit = frappe.db.get_value(
				"Customer Credit Limit",
				{"parent": customer_group, "parenttype": "Customer Group", "company": company},
				["credit_limit", "bypass_credit_limit_check"],
				as_dict=True,
			)
			if group_limit:
				credit_limit = flt(group_limit.credit_limit)
				bypass = bypass or bool(group_limit.bypass_credit_limit_check)

	if not credit_limit:
		credit_limit = flt(frappe.get_cached_value("Company", company, "credit_limit"))

	return credit_limit, bypass


def make_contact(args, is_primary_contact=1):
	values = {
		"doctype": "Contact",
		"is_primary_contact": is_primary_contact,
		"links": [{"link_doctype": args.get("doctype"), "link_name": args.get("name")}],
	}

	party_type = args.customer_type if args.doctype == "Customer" else args.supplier_type
	party_name_key = "customer_name" if args.doctype == "Customer" else "supplier_name"

	if party_type == "Individual":
		first, middle, last = parse_full_name(args.get(party_name_key))
		values.update(
			{
				"first_name": first,
				"middle_name": middle,
				"last_name": last,
			}
		)
	else:
		values.update(
			{
				"company_name": args.get(party_name_key),
			}
		)

	contact = frappe.get_doc(values)

	if args.get("email_id"):
		contact.add_email(args.get("email_id"), is_primary=True)
	if args.get("mobile_no"):
		contact.add_phone(args.get("mobile_no"), is_primary_mobile_no=True)
	if args.get("first_name"):
		contact.first_name = args.get("first_name")
	if args.get("last_name"):
		contact.last_name = args.get("last_name")

	if flags := args.get("flags"):
		contact.insert(ignore_permissions=flags.get("ignore_permissions"))
	else:
		contact.insert()

	return contact


def make_address(args, is_primary_address=1, is_shipping_address=1):
	reqd_fields = []
	for field in ["city", "country"]:
		if not args.get(field):
			reqd_fields.append("<li>" + field.title() + "</li>")

	if reqd_fields:
		msg = _("Following fields are mandatory to create address:")
		frappe.throw(
			"{} <br><br> <ul>{}</ul>".format(msg, "\n".join(reqd_fields)),
			title=_("Missing Values Required"),
		)

	party_name_key = "customer_name" if args.doctype == "Customer" else "supplier_name"

	address = frappe.get_doc(
		{
			"doctype": "Address",
			"address_title": args.get(party_name_key),
			"address_line1": args.get("address_line1"),
			"address_line2": args.get("address_line2"),
			"city": args.get("city"),
			"state": args.get("state"),
			"pincode": args.get("pincode"),
			"country": args.get("country"),
			"is_primary_address": is_primary_address,
			"is_shipping_address": is_shipping_address,
			"links": [{"link_doctype": args.get("doctype"), "link_name": args.get("name")}],
		}
	)

	if flags := args.get("flags"):
		address.insert(ignore_permissions=flags.get("ignore_permissions"))
	else:
		address.insert()

	return address


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_customer_primary(doctype, txt, searchfield, start, page_len, filters):
	customer = filters.get("customer")
	type = filters.get("type")

	# `type` is caller-supplied and reaches qb.DocType(), so any doctype could be joined to Dynamic
	# Link. The two pickers that call this send only these two values.
	if type not in ("Contact", "Address"):
		frappe.throw(_("Invalid type"), frappe.PermissionError)

	# authorise the party, not Contact/Address: the `if_owner` row on Address would empty the picker rather than error
	frappe.has_permission("Customer", doc=customer, throw=True)

	type_doctype = qb.DocType(type)
	dlink = qb.DocType("Dynamic Link")

	query = (
		qb.from_(type_doctype)
		.join(dlink)
		.on(type_doctype.name == dlink.parent)
		.select(type_doctype.name)
		.where(
			(dlink.link_name == customer)
			& (type_doctype.name.like(f"%{txt}%"))
			& (dlink.link_doctype == "Customer")
		)
	)

	if type == "Contact":
		query = query.select(type_doctype.email_id)

	return query.run()


def parse_full_name(full_name: str) -> tuple[str, str | None, str | None]:
	"""Parse full name into first name, middle name and last name"""
	names = full_name.split()
	first_name = names[0]
	middle_name = " ".join(names[1:-1]) if len(names) > 2 else None
	last_name = names[-1] if len(names) > 1 else None

	return first_name, middle_name, last_name
