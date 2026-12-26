# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
from frappe import _
from frappe.contacts.address_and_contact import load_address_and_contact
from frappe.model.document import Document
from frappe.query_builder import DocType, Interval
from frappe.query_builder.functions import Now
from frappe.utils import comma_or, flt, get_fullname, today
from pypika.terms import Criterion

from erpnext.accounts.party import validate_party_frozen_disabled
from erpnext.crm.doctype.lead.mapper import validate_lead_is_enabled
from erpnext.crm.utils import (
	CRMNote,
	copy_comments,
	link_communications,
	link_open_events,
	link_open_tasks,
)
from erpnext.setup.utils import get_exchange_rate
from erpnext.utilities.transaction_base import TransactionBase

PARTY_DOCTYPES = ("Lead", "Customer", "Prospect")
PARTY_DERIVED_FIELDS = ("territory", "customer_group")


class Opportunity(TransactionBase, CRMNote):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.crm.doctype.competitor_detail.competitor_detail import CompetitorDetail
		from erpnext.crm.doctype.crm_note.crm_note import CRMNote
		from erpnext.crm.doctype.opportunity_item.opportunity_item import OpportunityItem
		from erpnext.crm.doctype.opportunity_lost_reason_detail.opportunity_lost_reason_detail import (
			OpportunityLostReasonDetail,
		)

		address_display: DF.TextEditor | None
		amended_from: DF.Link | None
		annual_revenue: DF.Currency
		base_opportunity_amount: DF.Currency
		base_total: DF.Currency
		city: DF.Data | None
		company: DF.Link
		competitors: DF.TableMultiSelect[CompetitorDetail]
		contact_display: DF.SmallText | None
		contact_email: DF.Data | None
		contact_mobile: DF.Data | None
		contact_person: DF.Link | None
		conversion_rate: DF.Float
		country: DF.Link | None
		currency: DF.Link | None
		customer_address: DF.Link | None
		customer_group: DF.Link | None
		customer_name: DF.Data | None
		expected_closing: DF.Date | None
		first_response_time: DF.Duration | None
		industry: DF.Link | None
		items: DF.Table[OpportunityItem]
		job_title: DF.Data | None
		language: DF.Link | None
		lost_on: DF.Date | None
		lost_reasons: DF.TableMultiSelect[OpportunityLostReasonDetail]
		market_segment: DF.Link | None
		naming_series: DF.Literal["CRM-OPP-.YYYY.-"]
		no_of_employees: DF.Literal["1-10", "11-50", "51-200", "201-500", "501-1000", "1000+"]
		notes: DF.Table[CRMNote]
		opportunity_amount: DF.Currency
		opportunity_from: DF.Link
		opportunity_owner: DF.Link | None
		opportunity_type: DF.Link | None
		order_lost_reason: DF.SmallText | None
		party_name: DF.DynamicLink
		phone: DF.Data | None
		phone_ext: DF.Data | None
		probability: DF.Percent
		sales_stage: DF.Link | None
		state: DF.Data | None
		status: DF.Literal["Open", "Quotation", "Converted", "Lost", "Replied", "Closed"]
		territory: DF.Link | None
		title: DF.Data | None
		total: DF.Currency
		transaction_date: DF.Date
		utm_campaign: DF.Link | None
		utm_content: DF.Data | None
		utm_medium: DF.Link | None
		utm_source: DF.Link | None
		website: DF.Data | None
		whatsapp: DF.Data | None
	# end: auto-generated types

	def onload(self):
		load_address_and_contact(self)
		if self.party_name and frappe.has_permission(self.opportunity_from, "read", self.party_name):
			self.add_party_address_and_contact()

	def add_party_address_and_contact(self):
		"""Show the party's contacts and addresses first, followed by the ones linked to this Opportunity."""
		party = frappe.get_doc(self.opportunity_from, self.party_name)
		load_address_and_contact(party)

		for key in ("contact_list", "addr_list"):
			party_list = party.get("__onload").get(key)
			party_list.extend(entry for entry in self.get("__onload").get(key) if entry not in party_list)
			self.set_onload(key, party_list)

	def after_insert(self):
		if self.opportunity_from == "Lead":
			frappe.get_doc("Lead", self.party_name).set_status(update=True)

			ignore_permissions = self.flags.ignore_permissions
			link_open_tasks(self.opportunity_from, self.party_name, self, ignore_permissions)
			link_open_events(self.opportunity_from, self.party_name, self, ignore_permissions)

		if self.opportunity_from in ("Lead", "Prospect"):
			self.carry_forward_communication()

	def carry_forward_communication(self):
		if frappe.db.get_single_value("CRM Settings", "carry_forward_communication_and_comments"):
			ignore_permissions = self.flags.ignore_permissions
			copy_comments(self.opportunity_from, self.party_name, self, ignore_permissions)
			link_communications(self.opportunity_from, self.party_name, self, ignore_permissions)

	def validate(self):
		self.set_opportunity_type()
		self.validate_lead()
		self.make_new_lead_if_required()
		self.validate_opportunity_from()
		self.validate_item_details()
		self.validate_uom_is_integer("uom", "qty")
		self.validate_cust_name()
		self.validate_party()
		self.validate_party_specific_items()
		self.set_party_address_and_contact(self.opportunity_from, "party_name")
		self.validate_party_contact_and_address()
		self.refresh_party_fields()
		self.map_fields()
		self.validate_qty()
		self.validate_status()
		self.set_lost_on()
		self.set_exchange_rate()
		self.set_note_authors()

		if not self.title:
			self.title = self.customer_name

		self.calculate_totals()

	def on_update(self):
		self.update_prospect()
		if self.has_value_changed("status"):
			self.update_lead_status()

	def after_delete(self):
		self.update_lead_status()

	def get_source_leads(self) -> list[str]:
		if self.opportunity_from == "Lead" and self.party_name:
			return [self.party_name]
		return []

	def update_lead_status(self):
		if self.opportunity_from == "Lead" and frappe.db.exists("Lead", self.party_name):
			frappe.get_doc("Lead", self.party_name).set_status(update=True)

	def on_trash(self):
		frappe.db.delete("Prospect Opportunity", {"opportunity": self.name})

	def validate_party_specific_items(self):
		from erpnext.accounts.services.party_validation import PartyValidator

		PartyValidator(self).validate_party_specific_items()

	def validate_opportunity_from(self):
		if self.opportunity_from not in PARTY_DOCTYPES:
			frappe.throw(
				_("Opportunity From must be one of {0}").format(comma_or([_(d) for d in PARTY_DOCTYPES]))
			)

	def validate_qty(self):
		for item in self.items:
			if flt(item.qty) <= 0:
				frappe.throw(
					_("Row #{0}: Quantity must be greater than 0 for Item {1}").format(
						item.idx, item.item_code
					)
				)

	def validate_status(self):
		"""Refuse a status set by hand only where it contradicts the linked quotations."""
		if self.is_new() or not self.has_value_changed("status"):
			return

		self.validate_status_against_quotations(self.get_quotation_status())
		previous = self.get_doc_before_save()
		if previous and previous.status == "Lost":
			self.lost_reasons = []
			self.order_lost_reason = None

	def validate_status_against_quotations(self, quotation_status: str | None) -> None:
		if self.status == "Lost" and quotation_status:
			frappe.throw(_("Cannot declare as Lost because an active Quotation exists."))

		if self.status in ("Quotation", "Converted") and self.status != quotation_status:
			frappe.throw(
				_("Status {0} is set from the Opportunity's Quotations").format(frappe.bold(_(self.status)))
			)

		if quotation_status == "Converted" and self.status != "Converted":
			frappe.throw(_("Status cannot be changed because an ordered Quotation exists."))

	def get_quotation_status(self) -> str | None:
		if self.has_ordered_quotation():
			return "Converted"
		if self.has_active_quotation():
			return "Quotation"

	def set_lost_on(self) -> None:
		if self.has_value_changed("status"):
			self.lost_on = self.get_lost_on()

	def get_lost_on(self) -> str | None:
		return today() if self.status == "Lost" else None

	def set_status(self, update: bool = False, status: str | None = None, update_modified: bool = True):
		"""Also keep Lost On in step when the status is changed from a linked Quotation."""
		previous_status = self.status
		super().set_status(update=update, status=status, update_modified=update_modified)
		if update and self.status != previous_status:
			self.db_set("lost_on", self.get_lost_on(), update_modified=update_modified)

	def map_fields(self):
		"""Fill empty columns from the party's standard fields of the same name."""
		party_meta = frappe.get_meta(self.opportunity_from)
		party_columns = set(party_meta.get_valid_columns()).intersection(
			df.fieldname for df in party_meta.fields if not df.get("is_custom_field")
		)
		fields = [f for f in self.meta.get_valid_columns() if not self.get(f) and f in party_columns]
		if not fields:
			return

		values = frappe.db.get_value(self.opportunity_from, self.party_name, fields, as_dict=True) or {}
		for field in fields:
			self.set(field, values.get(field))

	def set_opportunity_type(self):
		if self.is_new() and not self.opportunity_type:
			self.opportunity_type = "Sales"

	def set_exchange_rate(self):
		company_currency = frappe.get_cached_value("Company", self.company, "default_currency")
		if self.currency == company_currency:
			self.conversion_rate = 1.0
			return

		if not self.conversion_rate or self.conversion_rate == 1.0 or self.is_currency_changed_alone():
			self.conversion_rate = get_exchange_rate(
				self.currency, company_currency, self.transaction_date, "for_selling"
			)

	def is_currency_changed_alone(self) -> bool:
		return (
			not self.is_new()
			and self.has_value_changed("currency")
			and not self.has_value_changed("conversion_rate")
		)

	def calculate_totals(self):
		total = base_total = 0
		for item in self.get("items"):
			item.amount = flt(item.rate) * flt(item.qty)
			item.base_rate = flt(self.conversion_rate) * flt(item.rate)
			item.base_amount = flt(self.conversion_rate) * flt(item.amount)
			total += item.amount
			base_total += item.base_amount

		self.total = flt(total)
		self.base_total = flt(base_total)
		self.base_opportunity_amount = flt(self.opportunity_amount) * flt(self.conversion_rate)

	def update_prospect(self):
		prospect_name = get_party_prospect(self.opportunity_from, self.party_name)
		self.remove_from_previous_prospect(prospect_name)
		if prospect_name:
			prospect = frappe.get_doc("Prospect", prospect_name)

			opportunity_values = {
				"opportunity": self.name,
				"amount": self.opportunity_amount,
				"stage": self.sales_stage,
				"deal_owner": self.opportunity_owner,
				"probability": self.probability,
				"expected_closing": self.expected_closing,
				"currency": self.currency,
				"contact_person": self.contact_person,
			}

			opportunity_already_added = False
			for d in prospect.get("opportunities", []):
				if d.opportunity == self.name:
					opportunity_already_added = True
					d.update(opportunity_values)
					d.db_update()

			if not opportunity_already_added:
				prospect.append("opportunities", opportunity_values)
				prospect.flags.ignore_permissions = True
				prospect.flags.ignore_mandatory = True
				prospect.save()

	def remove_from_previous_prospect(self, prospect_name: str | None):
		"""Remove the row added for the previous party; rows added by hand on other Prospects stay."""
		previous = self.get_doc_before_save()
		if not previous:
			return

		previous_prospect = get_party_prospect(previous.opportunity_from, previous.party_name)
		if previous_prospect and previous_prospect != prospect_name:
			frappe.db.delete(
				"Prospect Opportunity",
				{"opportunity": self.name, "parenttype": "Prospect", "parent": previous_prospect},
			)

	def make_new_lead_if_required(self):
		"""Set lead against new opportunity"""
		if (not self.get("party_name")) and self.contact_email:
			# check if customer is already created agains the self.contact_email
			dynamic_link, contact = DocType("Dynamic Link"), DocType("Contact")
			customer = (
				frappe.qb.from_(dynamic_link)
				.join(contact)
				.on(
					(contact.name == dynamic_link.parent)
					& (dynamic_link.link_doctype == "Customer")
					& (contact.email_id == self.contact_email)
				)
				.select(dynamic_link.link_name)
				.distinct()
				.run(as_dict=True)
			)

			if customer and customer[0].link_name:
				self.party_name = customer[0].link_name
				self.opportunity_from = "Customer"
				return

			lead_name = frappe.db.get_value("Lead", {"email_id": self.contact_email})
			if not lead_name:
				sender_name = get_fullname(self.contact_email)
				if sender_name == self.contact_email:
					sender_name = None

				if not sender_name and ("@" in self.contact_email):
					email_name = self.contact_email.split("@")[0]

					email_split = email_name.split(".")
					sender_name = ""
					for s in email_split:
						sender_name += s.capitalize() + " "

				lead = frappe.get_doc(
					{"doctype": "Lead", "email_id": self.contact_email, "lead_name": sender_name or "Unknown"}
				)

				lead.flags.ignore_email_validation = True
				lead.insert(ignore_permissions=True)
				lead_name = lead.name

			self.opportunity_from = "Lead"
			self.party_name = lead_name

	@frappe.whitelist()
	def declare_enquiry_lost(
		self, lost_reasons_list: list, competitors: list, detailed_reason: str | None = None
	):
		if not self.has_active_quotation():
			if not lost_reasons_list:
				frappe.throw(_("Please select at least one Lost Reason"))

			self.status = "Lost"
			self.lost_reasons = []
			self.competitors = []

			if detailed_reason:
				self.order_lost_reason = detailed_reason

			for reason in lost_reasons_list:
				self.append("lost_reasons", reason)

			for competitor in competitors:
				self.append("competitors", competitor)

			self.save()

		else:
			frappe.throw(_("Cannot declare as Lost because an active Quotation exists."))

	def has_active_quotation(self) -> list[str]:
		quotation = frappe.qb.DocType("Quotation")
		return self.get_linked_quotations(
			(quotation.docstatus == 1)
			& (quotation.is_active == 1)
			& quotation.status.notin(["Lost", "Cancelled", "Expired"])
		)

	def has_ordered_quotation(self) -> list[str]:
		quotation = frappe.qb.DocType("Quotation")
		return self.get_linked_quotations(
			(quotation.docstatus == 1) & quotation.status.isin(["Ordered", "Partially Ordered"])
		)

	def get_linked_quotations(self, condition: Criterion) -> list[str]:
		"""Quotations made from this Opportunity, linked in the header or in the items."""
		quotation = frappe.qb.DocType("Quotation")
		quotation_item = frappe.qb.DocType("Quotation Item")
		return (
			frappe.qb.from_(quotation)
			.left_join(quotation_item)
			.on(quotation_item.parent == quotation.name)
			.select(quotation.name)
			.distinct()
			.where(
				condition
				& ((quotation.opportunity == self.name) | (quotation_item.prevdoc_docname == self.name))
			)
			.run(pluck=True)
		)

	def has_lost_quotation(self):
		lost_quotation = frappe.get_all(
			"Quotation", filters={"docstatus": 1, "opportunity": self.name, "status": "Lost"}
		)
		if lost_quotation:
			if self.has_active_quotation():
				return False
			return True

	def validate_party(self) -> None:
		if self.opportunity_from == "Customer":
			validate_party_frozen_disabled(self.company, "Customer", self.party_name)

	def validate_lead(self) -> None:
		"""Runs before make_new_lead_if_required, so an inbound email from a disabled lead still gets its Opportunity."""
		if self.opportunity_from == "Lead" and self.party_name and self.has_party_changed():
			validate_lead_is_enabled(self.party_name, "Opportunity")

	def validate_party_contact_and_address(self):
		"""Contact and address must be linked to the party, as the form's filters require."""
		if not self.party_name:
			return

		for fieldname, doctype in (("contact_person", "Contact"), ("customer_address", "Address")):
			value = self.get(fieldname)
			if not value or not (self.has_value_changed(fieldname) or self.has_party_changed()):
				continue

			if not self.is_linked_to_party(doctype, value):
				frappe.throw(
					_("{0} {1} is not linked to {2} {3}").format(
						_(doctype), frappe.bold(value), _(self.opportunity_from), frappe.bold(self.party_name)
					)
				)

	def is_linked_to_party(self, doctype: str, name: str) -> bool:
		return bool(
			frappe.db.exists(
				"Dynamic Link",
				{
					"parenttype": doctype,
					"parent": name,
					"link_doctype": self.opportunity_from,
					"link_name": self.party_name,
				},
			)
		)

	def refresh_party_fields(self):
		"""On a party change, replace the title and party fields still holding the previous party's values."""
		if self.is_new() or not self.has_party_changed():
			return

		previous = self.get_doc_before_save()
		if not self.has_value_changed("title") and self.title == previous.customer_name:
			self.title = self.customer_name

		party_meta = frappe.get_meta(self.opportunity_from)
		for fieldname in PARTY_DERIVED_FIELDS:
			if party_meta.has_field(fieldname) and self.holds_previous_party_value(previous, fieldname):
				self.set(fieldname, frappe.db.get_value(self.opportunity_from, self.party_name, fieldname))

	def holds_previous_party_value(self, previous: "Opportunity", fieldname: str) -> bool:
		"""True if `fieldname` was not edited in this save and still matches what the previous party supplies."""
		if self.has_value_changed(fieldname):
			return False

		return self.get(fieldname) == get_party_field_value(previous, fieldname)

	def has_party_changed(self) -> bool:
		return self.has_value_changed("party_name") or self.has_value_changed("opportunity_from")

	def validate_cust_name(self):
		if self.party_name:
			if self.opportunity_from == "Customer":
				self.customer_name = frappe.db.get_value("Customer", self.party_name, "customer_name")
			elif self.opportunity_from == "Lead":
				customer_name = frappe.db.get_value("Prospect Lead", {"lead": self.party_name}, "parent")
				if not customer_name:
					lead_name, company_name = frappe.db.get_value(
						"Lead", self.party_name, ["lead_name", "company_name"]
					)
					customer_name = company_name or lead_name

				self.customer_name = customer_name
			elif self.opportunity_from == "Prospect":
				self.customer_name = self.party_name

	def validate_item_details(self):
		item_codes = list({d.item_code for d in self.items if d.item_code})
		if not item_codes:
			return

		# set missing values
		item_fields = ("item_name", "description", "item_group", "brand", "stock_uom as uom")
		items = {
			item.pop("name"): item
			for item in frappe.get_all(
				"Item", filters={"name": ("in", item_codes)}, fields=["name", *item_fields]
			)
		}

		for d in self.items:
			if not d.item_code:
				continue

			for key, value in items.get(d.item_code, {}).items():
				if not d.get(key):
					d.set(key, value)

	def get_notification_email(self):
		"""Hook to return the target email address for notifications."""
		if self.opportunity_owner:
			return frappe.db.get_value("User", self.opportunity_owner, "email")

		return None


def get_party_prospect(opportunity_from: str, party_name: str | None) -> str | None:
	if opportunity_from == "Prospect":
		return party_name
	if opportunity_from == "Lead":
		return frappe.db.get_value("Prospect Lead", {"lead": party_name}, "parent")


def get_party_field_value(opportunity: "Opportunity", fieldname: str) -> str | None:
	"""Return the value the opportunity's party supplies for `fieldname`, if the party has that field."""
	if not opportunity.party_name or not frappe.get_meta(opportunity.opportunity_from).has_field(fieldname):
		return None

	return frappe.db.get_value(opportunity.opportunity_from, opportunity.party_name, fieldname)


@frappe.whitelist()
def get_item_details(item_code: str):
	if frappe.db.exists("Item", item_code):
		frappe.has_permission("Item", "read", item_code, throw=True)

	item = frappe.db.get_value(
		"Item",
		item_code,
		["item_name", "stock_uom", "image", "description", "item_group", "brand"],
		as_dict=True,
	)
	return {
		"item_name": item and item.item_name or "",
		"uom": item and item.stock_uom or "",
		"description": item and item.description or "",
		"image": item and item.image or "",
		"item_group": item and item.item_group or "",
		"brand": item and item.brand or "",
	}


@frappe.whitelist(methods=["POST"])
def set_multiple_status(names: str | list[str], status: str):
	names = frappe.parse_json(names)
	for name in names:
		opp = frappe.get_doc("Opportunity", name)
		opp.status = status
		opp.save()


def auto_close_opportunity():
	"""Auto close `Replied` Opportunities inactive for the days configured in CRM Settings."""
	auto_close_after_days = frappe.db.get_single_value("CRM Settings", "close_opportunity_after_days")

	table = frappe.qb.DocType("Opportunity")
	opportunities = (
		frappe.qb.from_(table)
		.select(table.name)
		.where(
			(table.modified < (Now() - Interval(days=auto_close_after_days))) & (table.status == "Replied")
		)
	).run(pluck=True)

	if opportunities:
		frappe.db.set_value("Opportunity", {"name": ("in", opportunities)}, "status", "Closed")
