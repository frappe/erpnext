# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe import _
from frappe.desk.notifications import get_open_count as get_linked_document_counts
from frappe.model.document import Document
from frappe.utils import add_days, cint, formatdate, get_datetime, getdate, nowdate
from pypika.terms import ExistsCriterion

from erpnext.accounts.doctype.pricing_rule.utils import validate_coupon_code
from erpnext.controllers.selling_controller import SellingController
from erpnext.crm.doctype.lead.mapper import validate_lead_is_enabled
from erpnext.manufacturing.doctype.blanket_order.blanket_order import (
	clear_unticked_blanket_orders,
	validate_against_blanket_order,
)

from .mapper import (
	get_existing_customer_name,
	get_ordered_items,
)

form_grid_templates = {"items": "templates/form_grid/item_grid.html"}
VERSIONS_TO_SET_AS_LOST = {"status": ["not in", ["Partially Ordered", "Ordered", "Lost"]]}


class Quotation(SellingController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.item_wise_tax_detail.item_wise_tax_detail import ItemWiseTaxDetail
		from erpnext.accounts.doctype.payment_schedule.payment_schedule import PaymentSchedule
		from erpnext.accounts.doctype.pricing_rule_detail.pricing_rule_detail import PricingRuleDetail
		from erpnext.accounts.doctype.sales_taxes_and_charges.sales_taxes_and_charges import (
			SalesTaxesandCharges,
		)
		from erpnext.crm.doctype.competitor_detail.competitor_detail import CompetitorDetail
		from erpnext.selling.doctype.quotation_item.quotation_item import QuotationItem
		from erpnext.setup.doctype.quotation_lost_reason_detail.quotation_lost_reason_detail import (
			QuotationLostReasonDetail,
		)
		from erpnext.stock.doctype.packed_item.packed_item import PackedItem

		additional_discount_percentage: DF.Float
		address_display: DF.TextEditor | None
		amended_from: DF.Link | None
		apply_discount_on: DF.Literal["", "Grand Total", "Net Total"]
		auto_repeat: DF.Link | None
		base_discount_amount: DF.Currency
		base_grand_total: DF.Currency
		base_in_words: DF.Data | None
		base_net_total: DF.Currency
		base_rounded_total: DF.Currency
		base_rounding_adjustment: DF.Currency
		base_total: DF.Currency
		base_total_taxes_and_charges: DF.Currency
		company: DF.Link
		company_address: DF.Link | None
		company_address_display: DF.TextEditor | None
		company_contact_person: DF.Link | None
		competitors: DF.TableMultiSelect[CompetitorDetail]
		contact_display: DF.SmallText | None
		contact_email: DF.Data | None
		contact_mobile: DF.SmallText | None
		contact_person: DF.Link | None
		conversion_rate: DF.Float
		coupon_code: DF.Link | None
		currency: DF.Link
		customer_address: DF.Link | None
		customer_group: DF.Link | None
		customer_name: DF.Data | None
		disable_rounded_total: DF.Check
		discount_amount: DF.Currency
		enq_det: DF.Text | None
		grand_total: DF.Currency
		group_same_items: DF.Check
		has_unit_price_items: DF.Check
		ignore_pricing_rule: DF.Check
		in_words: DF.Data | None
		incoterm: DF.Link | None
		is_active: DF.Check
		is_latest_revision: DF.Check
		item_wise_tax_details: DF.Table[ItemWiseTaxDetail]
		items: DF.Table[QuotationItem]
		language: DF.Link | None
		letter_head: DF.Link | None
		lost_reasons: DF.TableMultiSelect[QuotationLostReasonDetail]
		named_place: DF.Data | None
		naming_series: DF.Literal["SAL-QTN-.YYYY.-"]
		net_total: DF.Currency
		opportunity: DF.Link | None
		order_lost_reason: DF.SmallText | None
		order_type: DF.Literal["", "Sales", "Maintenance", "Shopping Cart"]
		other_charges_calculation: DF.TextEditor | None
		packed_items: DF.Table[PackedItem]
		party_name: DF.DynamicLink | None
		payment_schedule: DF.Table[PaymentSchedule]
		payment_terms_template: DF.Link | None
		plc_conversion_rate: DF.Float
		price_list_currency: DF.Link
		pricing_rules: DF.Table[PricingRuleDetail]
		quotation_to: DF.Link
		referral_sales_partner: DF.Link | None
		revision_of: DF.Link | None
		rounded_total: DF.Currency
		rounding_adjustment: DF.Currency
		scan_barcode: DF.Data | None
		select_print_heading: DF.Link | None
		selling_price_list: DF.Link
		shipping_address: DF.TextEditor | None
		shipping_address_name: DF.Link | None
		shipping_rule: DF.Link | None
		status: DF.Literal[
			"Draft", "Open", "Replied", "Partially Ordered", "Ordered", "Lost", "Cancelled", "Expired"
		]
		supplier_quotation: DF.Link | None
		tax_category: DF.Link | None
		taxes: DF.Table[SalesTaxesandCharges]
		taxes_and_charges: DF.Link | None
		tc_name: DF.Link | None
		terms: DF.TextEditor | None
		territory: DF.Link | None
		title: DF.Data | None
		total: DF.Currency
		total_net_weight: DF.Float
		total_qty: DF.Float
		total_taxes_and_charges: DF.Currency
		transaction_date: DF.Date
		utm_campaign: DF.Link | None
		utm_content: DF.Data | None
		utm_medium: DF.Link | None
		utm_source: DF.Link | None
		valid_till: DF.Date | None
	# end: auto-generated types

	def autoname(self):
		if self.revision_of:
			self.name = f"{self.revision_of}-R{self.get_next_revision_index()}"

	def get_next_revision_index(self):
		frappe.db.get_value("Quotation", self.revision_of, "name", for_update=True)
		revisions = frappe.get_all(
			"Quotation",
			filters={"revision_of": self.revision_of, "amended_from": ["is", "not set"]},
			pluck="name",
		)
		return max((cint(name.rsplit("-R", 1)[-1]) for name in revisions), default=0) + 1

	def onload(self):
		super().onload()
		if self.docstatus == 1:
			self.set_onload("is_latest_version", self.is_latest_version)
			self.set_onload("has_versions_to_set_as_lost", self.has_versions_to_set_as_lost)

	def set_indicator(self):
		if self.docstatus == 1:
			self.indicator_color = "blue"
			self.indicator_title = "Submitted"
		if self.valid_till and getdate(self.valid_till) < getdate(nowdate()):
			self.indicator_color = "gray"
			self.indicator_title = "Expired"

	def before_validate(self):
		self.set_has_unit_price_items()
		self.flags.allow_zero_qty = self.has_unit_price_items
		clear_unticked_blanket_orders(self)

	def validate(self):
		super().validate()
		self.set_status()
		self.validate_uom_is_integer("stock_uom", "stock_qty")
		self.validate_uom_is_integer("uom", "qty")
		self.set_default_valid_till()
		self.validate_valid_till()
		self.validate_revision()
		self.validate_lead()
		if self.coupon_code:
			customer = get_existing_customer_name(self.quotation_to, self.party_name)
			validate_coupon_code(self.coupon_code, customer)

		self.set_customer_name()
		validate_against_blanket_order(self)
		if self.items:
			self.with_items = 1

		from erpnext.stock.doctype.packed_item.packed_item import make_packing_list

		make_packing_list(self)

	def after_insert(self):
		self.carry_forward_communication()

	def before_submit(self):
		self.set_has_alternative_item()

	def set_default_valid_till(self):
		validity_days = cint(frappe.get_single_value("CRM Settings", "default_valid_till"))
		if self.is_new() and not self.valid_till and validity_days > 0:
			self.valid_till = add_days(self.transaction_date, validity_days)

	def validate_valid_till(self):
		if self.valid_till and getdate(self.valid_till) < getdate(self.transaction_date):
			frappe.throw(_("Valid till date cannot be before transaction date"))

	def validate_lead(self):
		if self.quotation_to == "Lead" and self.party_name and self.is_new() and not self.amended_from:
			validate_lead_is_enabled(self.party_name, self.doctype)

	def validate_revision(self):
		if not self.revision_of:
			return

		self.validate_revision_matches_original()

		if self.get_other_versions({"status": "Lost"}):
			frappe.throw(_("Quotation {0} is Lost and cannot be revised.").format(self.revision_of))

		later_dates = [version.transaction_date for version in self.get_newer_versions()]
		if later_dates:
			frappe.throw(
				_(
					"Transaction Date must be after {0}, the date of the latest version of this Quotation."
				).format(formatdate(max(later_dates)))
			)

	def validate_revision_matches_original(self):
		original = frappe.db.get_value(
			"Quotation", self.revision_of, ["company", "quotation_to", "party_name"], as_dict=True
		)
		if self.company != original.company:
			frappe.throw(
				_("A revision must have the same company as Quotation {0}.").format(self.revision_of)
			)

		if not self.has_party_of(original):
			frappe.throw(
				_("A revision must be for the same {0} as Quotation {1}.").format(
					_(original.quotation_to), self.revision_of
				)
			)

	def has_party_of(self, original: frappe._dict) -> bool:
		if self.quotation_to == original.quotation_to and self.party_name == original.party_name:
			return True

		return (
			original.quotation_to == "Lead"
			and self.quotation_to == "Customer"
			and frappe.db.get_value("Customer", self.party_name, "lead_name") == original.party_name
		)

	def set_has_alternative_item(self):
		"""Mark 'Has Alternative Item' for rows."""
		if not any(row.is_alternative for row in self.get("items")):
			return

		items_with_alternatives = self.get_rows_with_alternatives()
		for row in self.get("items"):
			if not row.is_alternative and row.name in items_with_alternatives:
				row.has_alternative_item = 1

	def set_has_unit_price_items(self):
		"""
		If permitted in settings and any item has 0 qty, the SO has unit price items.
		"""
		if not frappe.get_single_value("Selling Settings", "allow_zero_qty_in_quotation"):
			self.has_unit_price_items = 0
			return

		self.has_unit_price_items = any(
			not row.qty for row in self.get("items") if (row.item_code and not row.qty)
		)

	def get_ordered_status(self):
		ordered_items = get_ordered_items(self.name)

		if not ordered_items:
			return "Open"

		self._items = (
			self.get_valid_items()
			if any(row.is_alternative for row in self.get("items"))
			else self.get("items")
		)

		for row in self._items:
			if row.name not in ordered_items or row.stock_qty > ordered_items[row.name]:
				return "Partially Ordered"

		return "Ordered"

	def get_valid_items(self):
		"""Collapse each alternatives set to its ordered row, or keep the main row if none was ordered."""

		def is_in_sales_order(row):
			return bool(
				frappe.db.exists(
					"Sales Order Item",
					{"quotation_item": row.name, "item_code": row.item_code, "docstatus": 1},
				)
			)

		valid_items = []
		alternatives_set = []

		def collapse_set():
			if not alternatives_set:
				return
			ordered_rows = [row for row in alternatives_set if is_in_sales_order(row)]
			valid_items.extend(ordered_rows or alternatives_set[:1])

		for row in self.get("items"):
			if row.has_alternative_item:
				collapse_set()
				alternatives_set = [row]
			elif row.is_alternative:
				alternatives_set.append(row)
			else:
				collapse_set()
				alternatives_set = []
				valid_items.append(row)

		collapse_set()
		return valid_items

	def is_fully_ordered(self):
		return self.get_ordered_status() == "Ordered"

	def is_partially_ordered(self):
		return self.get_ordered_status() == "Partially Ordered"

	def update_lead(self):
		if self.quotation_to == "Lead" and self.party_name:
			frappe.get_doc("Lead", self.party_name).set_status(update=True)

	def set_customer_name(self):
		if self.party_name and self.quotation_to == "Customer":
			self.customer_name = frappe.db.get_value("Customer", self.party_name, "customer_name")
		elif self.party_name and self.quotation_to == "Lead":
			lead_name, company_name = frappe.db.get_value(
				"Lead", self.party_name, ["lead_name", "company_name"]
			)
			self.customer_name = company_name or lead_name
		elif self.party_name and self.quotation_to == "Prospect":
			self.customer_name = self.party_name
		elif self.party_name and self.quotation_to == "CRM Deal":
			self.customer_name = frappe.db.get_value("CRM Deal", self.party_name, "organization")

	def update_opportunity(self, status):
		for opportunity in set(d.prevdoc_docname for d in self.get("items")):
			if opportunity:
				self.update_opportunity_status(status, opportunity)

		if self.opportunity:
			self.update_opportunity_status(status)

	def update_opportunity_status(self, status, opportunity=None):
		if not opportunity:
			opportunity = self.opportunity

		opp = frappe.get_doc("Opportunity", opportunity)
		opp.set_status(status=status, update=True)

	@frappe.whitelist()
	def declare_enquiry_lost(
		self, lost_reasons_list: list, competitors: list, detailed_reason: str | None = None
	):
		self.check_permission("write")

		if self.docstatus != 1:
			frappe.throw(_("Only a submitted Quotation can be set as Lost."))

		if not (self.is_fully_ordered() or self.is_partially_ordered() or self.has_ordered_versions):
			if not lost_reasons_list:
				frappe.throw(_("Please select at least one Lost Reason"))

			get_lost_reasons = frappe.get_list("Quotation Lost Reason", fields=["name"])
			lost_reasons_lst = [reason.get("name") for reason in get_lost_reasons]
			self.db_set({"status": "Lost", "is_active": 1})

			if detailed_reason:
				self.db_set("order_lost_reason", detailed_reason)

			for reason in lost_reasons_list:
				if reason.get("lost_reason") in lost_reasons_lst:
					self.append("lost_reasons", reason)
				else:
					frappe.throw(
						_("Invalid lost reason {0}, please create a new lost reason").format(
							frappe.bold(reason.get("lost_reason"))
						)
					)

			for competitor in competitors:
				self.append("competitors", competitor)

			self.set_other_versions_as_lost()
			self.update_opportunity("Lost")
			self.update_lead()
			self.save()

		else:
			frappe.throw(_("Cannot set as Lost as Sales Order is made."))

	def before_update_after_submit(self):
		if self.status == "Lost" and self.has_value_changed("is_active"):
			frappe.throw(_("Is Active cannot be changed on a Lost Quotation."))

	def on_update_after_submit(self):
		if self.has_value_changed("is_active"):
			if self.is_active:
				self.deactivate_other_versions()
			self.update_opportunity("Quotation" if self.is_active else "Open")
			self.update_lead()

	def on_submit(self):
		# Check for Approving Authority
		frappe.get_cached_doc("Authorization Control").validate_approving_authority(
			self.doctype, self.company, self.base_grand_total, self
		)

		# update enquiry status
		self.update_opportunity("Quotation")
		self.update_lead()
		self.deactivate_other_versions()
		self.update_latest_revision()

	def deactivate_other_versions(self):
		# Only one version may be active at a time, whether this is the original or a revision.
		if not self.is_active:
			return

		self.update_other_versions({"is_active": 1}, {"is_active": 0})

	def set_other_versions_as_lost(self):
		self.update_other_versions(VERSIONS_TO_SET_AS_LOST, {"status": "Lost", "is_active": 0})

	@property
	def has_ordered_versions(self) -> bool:
		return bool(self.get_other_versions({"status": ["in", ["Partially Ordered", "Ordered"]]}))

	@property
	def has_versions_to_set_as_lost(self) -> bool:
		return bool(self.get_other_versions(VERSIONS_TO_SET_AS_LOST))

	def update_other_versions(self, filters: dict, values: dict):
		self.update_versions({version.name: values for version in self.get_other_versions(filters)})

	def update_latest_revision(self):
		versions = self.get_other_versions({})
		if not (versions or self.is_latest_revision):
			return

		if self.docstatus == 1:
			versions.append(self)

		latest = max(versions, key=get_version_order).name if len(versions) > 1 else None
		self.update_versions(
			{
				version.name: {"is_latest_revision": int(version.name == latest)}
				for version in versions
				if version.name != self.name
			},
			update_modified=False,
		)
		self.db_set("is_latest_revision", int(self.name == latest), update_modified=False)

	@staticmethod
	def update_versions(updates: dict[str, dict], update_modified: bool = True):
		frappe.db.bulk_update("Quotation", updates, update_modified=update_modified)
		for name in updates:
			frappe.clear_document_cache("Quotation", name)

	@property
	def is_latest_version(self) -> bool:
		return not self.get_newer_versions()

	def get_newer_versions(self) -> list[frappe._dict]:
		own_order = get_version_order(self)
		return [version for version in self.get_other_versions({}) if get_version_order(version) > own_order]

	def validate_can_be_revised(self):
		# Ordered qty cannot cross into a new version (orders link to the original's rows),
		# so a quotation with any ordered qty must not be revised.
		if self.status in ("Lost", "Ordered", "Partially Ordered"):
			frappe.throw(_("Cannot revise a Quotation with status {0}.").format(_(self.status)))

	def get_other_versions(self, filters: dict, ignore_permissions: bool = True) -> list[frappe._dict]:
		original = self.revision_of or self.name
		return frappe.get_list(
			"Quotation",
			filters={"docstatus": 1, "name": ["!=", self.name], **filters},
			or_filters={"name": original, "revision_of": original},
			fields=["name", "transaction_date", "creation"],
			ignore_permissions=ignore_permissions,
		)

	def before_cancel(self):
		super().before_cancel()
		# cleared before save so the removal reaches the database
		self.lost_reasons = []

	def on_cancel(self):
		super().on_cancel()

		# update enquiry status
		self.set_status(update=True)
		self.update_opportunity("Open")
		self.update_lead()
		self.update_latest_revision()
		self.reactivate_latest_version()

	def reactivate_latest_version(self):
		"""On cancel, if no version is left active, reactivate the latest remaining one."""
		original = self.revision_of or self.name
		versions = frappe.get_all(
			"Quotation",
			filters={"docstatus": 1, "name": ["!=", self.name], "status": ["!=", "Lost"]},
			or_filters={"name": original, "revision_of": original},
			fields=["name", "is_active", "transaction_date", "creation"],
		)
		if not versions or any(version.is_active for version in versions):
			return

		latest = max(versions, key=get_version_order)
		frappe.db.set_value("Quotation", latest.name, "is_active", 1)

		# refresh the reactivated version's own CRM links (not this cancelled one's),
		# so the opportunity and lead reflect the version that is active again
		latest_doc = frappe.get_doc("Quotation", latest.name)
		latest_doc.update_opportunity("Quotation")
		latest_doc.update_lead()

	def carry_forward_communication(self):
		from erpnext.crm.utils import copy_comments, link_communications

		if self.opportunity:
			source = ("Opportunity", self.opportunity)
		elif self.quotation_to == "Lead" and self.party_name:
			source = ("Lead", self.party_name)
		else:
			return

		if frappe.get_single_value("CRM Settings", "carry_forward_communication_and_comments"):
			copy_comments(*source, self, self.flags.ignore_permissions)
			link_communications(*source, self, self.flags.ignore_permissions)

	def print_other_charges(self, docname):
		print_lst = []
		for d in self.get("taxes"):
			lst1 = []
			lst1.append(d.description)
			lst1.append(d.total)
			print_lst.append(lst1)
		return print_lst

	def on_recurring(self, reference_doc, auto_repeat_doc):
		super().on_recurring(reference_doc, auto_repeat_doc)
		self.valid_till = None

	def get_rows_with_alternatives(self):
		rows_with_alternatives = []
		table_length = len(self.get("items"))

		for idx, row in enumerate(self.get("items")):
			if row.is_alternative:
				continue

			if idx == (table_length - 1):
				break

			if self.get("items")[idx + 1].is_alternative:
				rows_with_alternatives.append(row.name)

		return rows_with_alternatives


def get_version_order(version) -> tuple:
	return (getdate(version.transaction_date), get_datetime(version.creation))


def get_list_context(context=None):
	from erpnext.controllers.website_list_for_contact import get_list_context

	list_context = get_list_context(context)
	list_context.update(
		{
			"show_sidebar": True,
			"show_search": True,
			"no_breadcrumbs": True,
			"title": _("Quotations"),
			"list_template": "templates/includes/list/list.html",
		}
	)

	return list_context


@frappe.whitelist()
def get_open_count(doctype: str, name: str, items: str | list[str]) -> dict:
	items = frappe.parse_json(items)
	if not (isinstance(items, list) and all(isinstance(item, str) for item in items)):
		frappe.throw(_("Items must be a list of DocType names."))

	counts = get_linked_document_counts(doctype, name, [item for item in items if item != "Quotation"])
	versions = [
		version.name
		for version in frappe.get_doc("Quotation", name).get_other_versions(
			{"docstatus": ["!=", 2]}, ignore_permissions=False
		)
	]
	if versions and counts["count"]:
		counts["count"]["internal_links_found"].append(
			{"doctype": "Quotation", "names": versions, "count": len(versions), "open_count": 0}
		)
	return counts


def set_expired_status():
	quotation = frappe.qb.DocType("Quotation")
	so = frappe.qb.DocType("Sales Order")
	so_item = frappe.qb.DocType("Sales Order Item")

	# submitted Sales Orders raised against the quotation (correlated to the quotation being updated)
	so_against_quo = (
		frappe.qb.from_(so)
		.from_(so_item)
		.select(so.name)
		.where(
			(so_item.docstatus == 1)
			& (so.docstatus == 1)
			& (so_item.parent == so.name)
			& (so_item.prevdoc_docname == quotation.name)
		)
	)

	# expire submitted, non-expired/lost quotations whose validity has ended and that have no SO
	expiring = (
		(quotation.docstatus == 1)
		& (quotation.status.notin(["Expired", "Lost"]))
		& (quotation.valid_till < nowdate())
		& ExistsCriterion(so_against_quo).negate()
	)
	expired_quotations = frappe.qb.from_(quotation).select(quotation.name).where(expiring).run(pluck=True)
	frappe.qb.update(quotation).set(quotation.status, "Expired").where(expiring).run()

	if not expired_quotations:
		return

	opportunities = set(
		frappe.get_all(
			"Quotation Item",
			filters={"parent": ("in", expired_quotations), "prevdoc_docname": ("is", "set")},
			pluck="prevdoc_docname",
		)
	)
	opportunities.update(
		frappe.get_all(
			"Quotation",
			filters={"name": ("in", expired_quotations), "opportunity": ("is", "set")},
			pluck="opportunity",
		)
	)
	for opportunity in opportunities:
		frappe.get_doc("Opportunity", opportunity).set_status(update=True)
