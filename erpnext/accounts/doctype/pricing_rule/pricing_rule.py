# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors

# For license information, please see license.txt


import copy
import json
import re

import frappe
from frappe import _, throw
from frappe.model.document import Document
from frappe.share import get_shared
from frappe.utils import cint, flt, get_link_to_form
from frappe.utils.nestedset import get_ancestors_of

# the transactions the pricing engine is called for, from transaction.js and the POS
PRICING_TRANSACTION_DOCTYPES = frozenset(
	{
		"Quotation",
		"Sales Order",
		"Delivery Note",
		"Sales Invoice",
		"POS Invoice",
		"Supplier Quotation",
		"Purchase Order",
		"Purchase Receipt",
		"Purchase Invoice",
		"Material Request",
		# these two also extend a controller that calls the pricing engine: BOM through
		# TransactionController, Request for Quotation through BuyingController
		"BOM",
		"Request for Quotation",
		# no client sends this one, but set_transaction_type below still branches on it
		"Opportunity",
	}
)

PRICING_ROW_FIELDS = (
	"item_code",
	"qty",
	"uom",
	"conversion_factor",
	"price_list_rate",
	"warehouse",
	"pricing_rules",
)

PRICING_PARENT_FIELDS = (
	"company",
	"currency",
	"coupon_code",
	"customer",
	"supplier",
	"party_name",
	"customer_group",
	"supplier_group",
	"territory",
	"campaign",
	"sales_partner",
	"selling_price_list",
	"buying_price_list",
	"posting_date",
	"transaction_date",
)

apply_on_dict = {"Item Code": "items", "Item Group": "item_groups", "Brand": "brands"}

other_fields = ["other_item_code", "other_item_group", "other_brand"]


class PricingRule(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.pricing_rule_brand.pricing_rule_brand import PricingRuleBrand
		from erpnext.accounts.doctype.pricing_rule_item_code.pricing_rule_item_code import PricingRuleItemCode
		from erpnext.accounts.doctype.pricing_rule_item_group.pricing_rule_item_group import (
			PricingRuleItemGroup,
		)

		applicable_for: DF.Literal[
			"",
			"Customer",
			"Customer Group",
			"Territory",
			"Sales Partner",
			"Campaign",
			"Supplier",
			"Supplier Group",
		]
		apply_discount_on: DF.Literal["Grand Total", "Net Total"]
		apply_discount_on_rate: DF.Check
		apply_multiple_pricing_rules: DF.Check
		apply_on: DF.Literal["Item Code", "Item Group", "Brand", "Transaction"]
		apply_recursion_over: DF.Float
		apply_rule_on_other: DF.Literal["", "Item Code", "Item Group", "Brand"]
		brands: DF.Table[PricingRuleBrand]
		buying: DF.Check
		campaign: DF.Link | None
		company: DF.Link | None
		condition: DF.Code | None
		coupon_code_based: DF.Check
		currency: DF.Link
		customer: DF.Link | None
		customer_group: DF.Link | None
		disable: DF.Check
		discount_amount: DF.Currency
		discount_percentage: DF.Float
		dont_enforce_free_item_qty: DF.Check
		for_price_list: DF.Link | None
		free_item: DF.Link | None
		free_item_rate: DF.Currency
		free_item_uom: DF.Link | None
		free_qty: DF.Float
		has_priority: DF.Check
		is_cumulative: DF.Check
		is_recursive: DF.Check
		item_groups: DF.Table[PricingRuleItemGroup]
		items: DF.Table[PricingRuleItemCode]
		margin_rate_or_amount: DF.Float
		margin_type: DF.Literal["", "Percentage", "Amount"]
		max_amt: DF.Currency
		max_qty: DF.Float
		min_amt: DF.Currency
		min_qty: DF.Float
		mixed_conditions: DF.Check
		naming_series: DF.Literal["PRLE-.####"]
		other_brand: DF.Link | None
		other_item_code: DF.Link | None
		other_item_group: DF.Link | None
		price_or_product_discount: DF.Literal["Price", "Product"]
		priority: DF.Literal[
			"",
			"1",
			"2",
			"3",
			"4",
			"5",
			"6",
			"7",
			"8",
			"9",
			"10",
			"11",
			"12",
			"13",
			"14",
			"15",
			"16",
			"17",
			"18",
			"19",
			"20",
		]
		promotional_scheme: DF.Link | None
		promotional_scheme_id: DF.Data | None
		rate: DF.Currency
		rate_or_discount: DF.Literal["", "Rate", "Discount Percentage", "Discount Amount"]
		recurse_for: DF.Float
		round_free_qty: DF.Check
		rule_description: DF.SmallText | None
		sales_partner: DF.Link | None
		same_item: DF.Check
		selling: DF.Check
		supplier: DF.Link | None
		supplier_group: DF.Link | None
		territory: DF.Link | None
		threshold_percentage: DF.Percent
		title: DF.Data
		valid_from: DF.Date | None
		valid_upto: DF.Date | None
		validate_applied_rule: DF.Check
		warehouse: DF.Link | None
	# end: auto-generated types

	def validate(self):
		self.validate_mandatory()
		self.validate_duplicate_apply_on()
		self.validate_applicable_for_selling_or_buying()
		self.validate_min_max_amt()
		self.validate_min_max_qty()
		self.validate_recursion()
		self.cleanup_fields_value()
		self.validate_rate_or_discount()
		self.validate_max_discount()
		self.validate_price_list_with_currency()
		self.validate_dates()
		self.validate_condition()
		self.validate_mixed_with_recursion()

		if not self.margin_type:
			self.margin_rate_or_amount = 0.0

	def validate_duplicate_apply_on(self):
		if self.apply_on != "Transaction":
			apply_on_table = apply_on_dict.get(self.apply_on)
			if not apply_on_table:
				return

			apply_on_field = frappe.scrub(self.apply_on)
			values = [d.get(apply_on_field) for d in self.get(apply_on_table) if d.get(apply_on_field)]
			if len(values) != len(set(values)):
				frappe.throw(_("Duplicate {0} found in the table").format(self.apply_on))

			if self.apply_on == "Item Code":
				self.validate_template_with_variant(values)

	def validate_template_with_variant(self, item_codes):
		# throws if a template and its variant both exist in one rule
		variants = frappe.get_all(
			"Item",
			filters={"name": ("in", item_codes), "variant_of": ("in", item_codes)},
			fields=["name", "variant_of"],
		)
		if variants:
			variant = variants[0]
			frappe.throw(
				_("Variant {0} and its template {1} cannot both be added to the same Pricing Rule").format(
					frappe.bold(variant.name), frappe.bold(variant.variant_of)
				)
			)

	def validate_mandatory(self):
		if self.has_priority and not self.priority:
			throw(_("Priority is mandatory"), frappe.MandatoryError, _("Please Set Priority"))

		if self.priority and not self.has_priority:
			self.has_priority = 1

		for apply_on, field in apply_on_dict.items():
			if self.apply_on == apply_on and len(self.get(field) or []) < 1:
				throw(_("{0} is not added in the table").format(apply_on), frappe.MandatoryError)

		tocheck = frappe.scrub(self.get("applicable_for", ""))
		if tocheck and not self.get(tocheck):
			throw(
				_("{0} is required").format(self.meta.get_translated_label(tocheck)),
				frappe.MandatoryError,
			)

		if self.apply_rule_on_other:
			o_field = "other_" + frappe.scrub(self.apply_rule_on_other)
			if not self.get(o_field) and o_field in other_fields:
				frappe.throw(
					_("For the 'Apply Rule On Other' condition the field {0} is mandatory").format(
						frappe.bold(self.apply_rule_on_other)
					)
				)

		if self.price_or_product_discount == "Price" and not self.rate_or_discount:
			throw(_("Rate or Discount is required for the price discount."), frappe.MandatoryError)

		if self.apply_discount_on_rate:
			if not self.priority:
				throw(
					_("As the field {0} is enabled, the field {1} is mandatory.").format(
						frappe.bold(_("Apply Discount on Discounted Rate")),
						frappe.bold(_("Priority")),
					)
				)

			if self.priority and cint(self.priority) == 1:
				throw(
					_(
						"As the field {0} is enabled, the value of the field {1} should be more than 1."
					).format(frappe.bold(_("Apply Discount on Discounted Rate")), frappe.bold(_("Priority")))
				)

	def validate_applicable_for_selling_or_buying(self):
		if not self.selling and not self.buying:
			throw(_("At least one of the Selling or Buying must be selected"))

		if not self.selling and self.applicable_for in [
			"Customer",
			"Customer Group",
			"Territory",
			"Sales Partner",
			"Campaign",
		]:
			throw(
				_("Selling must be checked, if Applicable For is selected as {0}").format(self.applicable_for)
			)

		if not self.buying and self.applicable_for in ["Supplier", "Supplier Group"]:
			throw(
				_("Buying must be checked, if Applicable For is selected as {0}").format(self.applicable_for)
			)

	def validate_min_max_qty(self):
		if self.min_qty and self.max_qty and flt(self.min_qty) > flt(self.max_qty):
			throw(_("Min Qty can not be greater than Max Qty"))

	def validate_min_max_amt(self):
		if self.min_amt and self.max_amt and flt(self.min_amt) > flt(self.max_amt):
			throw(_("Min Amt can not be greater than Max Amt"))

	def validate_recursion(self):
		if self.price_or_product_discount != "Product":
			return
		if self.free_item or self.same_item:
			if flt(self.recurse_for) <= 0:
				self.recurse_for = 1
		if self.is_recursive:
			if self.apply_on == "Transaction":
				throw(
					_("{0} is not supported when {1} is {2}").format(
						frappe.bold(_("Is Recursive")),
						frappe.bold(_("Apply On")),
						frappe.bold(_("Transaction")),
					)
				)
			if flt(self.apply_recursion_over) > flt(self.min_qty):
				throw(_("Min Qty should be greater than Recurse Over Qty"))
			if flt(self.apply_recursion_over) < 0:
				throw(_("Recurse Over Qty cannot be less than 0"))

	def cleanup_fields_value(self):
		for logic_field in ["apply_on", "applicable_for", "rate_or_discount"]:
			fieldname = frappe.scrub(self.get(logic_field) or "")

			# reset all values except for the logic field
			options = (self.meta.get_options(logic_field) or "").split("\n")
			for f in options:
				if not f:
					continue

				scrubbed_f = frappe.scrub(f)

				if logic_field == "apply_on":
					apply_on_f = apply_on_dict.get(f, f)
				else:
					apply_on_f = scrubbed_f

				if scrubbed_f != fieldname:
					self.set(apply_on_f, None)

		if self.mixed_conditions and self.get("same_item"):
			self.same_item = 0

		apply_rule_on_other = frappe.scrub(self.apply_rule_on_other or "")

		cleanup_other_fields = (
			other_fields
			if not apply_rule_on_other
			else [o_field for o_field in other_fields if o_field != "other_" + apply_rule_on_other]
		)

		for other_field in cleanup_other_fields:
			self.set(other_field, None)

	def validate_rate_or_discount(self):
		for field in ["Rate"]:
			if flt(self.get(frappe.scrub(field))) < 0:
				throw(_("{0} can not be negative").format(field))

		if self.price_or_product_discount == "Product" and not self.free_item:
			if self.mixed_conditions:
				frappe.throw(_("Free item code is not selected"))
			else:
				self.same_item = 1

	def validate_max_discount(self):
		if self.rate_or_discount == "Discount Percentage" and self.get("items"):
			for d in self.items:
				max_discount = frappe.get_cached_value("Item", d.item_code, "max_discount")
				if max_discount and flt(self.discount_percentage) > flt(max_discount):
					throw(_("Max discount allowed for item: {0} is {1}%").format(d.item_code, max_discount))

	def validate_price_list_with_currency(self):
		if self.currency and self.for_price_list:
			price_list_currency = frappe.db.get_value("Price List", self.for_price_list, "currency", True)
			if self.currency != price_list_currency:
				throw(_("Currency should be same as Price List Currency: {0}").format(price_list_currency))

	def validate_dates(self):
		if self.is_cumulative and not (self.valid_from and self.valid_upto):
			frappe.throw(_("Valid from and valid upto fields are mandatory for the cumulative"))

		self.validate_from_to_dates("valid_from", "valid_upto")

	def validate_condition(self):
		if (
			self.condition
			and ("=" in self.condition)
			and re.match(r'[\w\.:_]+\s*={1}\s*[\w\.@\'"]+', self.condition)
		):
			frappe.throw(_("Invalid condition expression"))

	def validate_mixed_with_recursion(self):
		if self.mixed_conditions and self.is_recursive:
			frappe.throw(_("Recursive Discounts with Mixed condition is not supported by the system"))


# --------------------------------------------------------------------------------


@frappe.whitelist()
def apply_pricing_rule(
	args: str | dict, doc: str | dict | Document | None = None, reprice_applied_mixed_rules: bool = False
):
	"""
	args = {
	        "items": [{"doctype": "", "name": "", "item_code": "", "brand": "", "item_group": ""}, ...],
	        "customer": "something",
	        "customer_group": "something",
	        "territory": "something",
	        "supplier": "something",
	        "supplier_group": "something",
	        "currency": "something",
	        "conversion_rate": "something",
	        "price_list": "something",
	        "plc_conversion_rate": "something",
	        "company": "something",
	        "transaction_date": "something",
	        "campaign": "something",
	        "sales_partner": "something",
	        "ignore_pricing_rule": "something"
	}
	"""

	args = frappe._dict(frappe.parse_json(args))
	validate_pricing_context(args)

	set_transaction_type(args)

	# list of dictionaries
	out = []

	if args.get("doctype") == "Material Request":
		return out

	item_list = args.get("items")
	args.pop("items")
	if not item_list:
		return get_mixed_rule_updates(
			args, [], [], doc, reprice_applied_mixed_rules=reprice_applied_mixed_rules
		)

	item_code_list = tuple(item.get("item_code") for item in item_list)
	query_items = frappe.get_all(
		"Item",
		fields=["item_code", "has_serial_no"],
		filters=[["item_code", "in", item_code_list]],
		as_list=1,
	)
	serialized_items = dict()
	for item_code, val in query_items:
		serialized_items.setdefault(item_code, val)

	for item in item_list:
		args_copy = copy.deepcopy(args)
		args_copy.update(item)
		set_transaction_type(args_copy)
		data = get_pricing_rule_for_item(args_copy, doc=doc)
		out.append(data)

	return out + get_mixed_rule_updates(
		args, item_list, out, doc, reprice_applied_mixed_rules=reprice_applied_mixed_rules
	)


def get_mixed_rule_updates(args, items, priced, doc, *, reprice_applied_mixed_rules=False):
	"""Reprice sibling rows with their own rules when a mixed rule covers them."""
	from erpnext.accounts.doctype.pricing_rule.utils import (
		MultiplePricingRuleConflict,
		PricingRuleBatch,
		get_applied_pricing_rules,
		get_pricing_rule_items,
	)
	from erpnext.stock.get_item_details import get_rate_lock_source_fields

	doc = frappe.parse_json(doc)
	rows = doc.get("items") if doc else None
	if args.get("ignore_pricing_rule") or not rows or len(rows) <= len(items):
		return []

	priced_names = {item.get("child_docname") or item.get("name") for item in items}
	edited_rows = [row for row in rows if not row.get("is_free_item") and row.get("name") in priced_names]
	# After deletion, there is no selected row. Recheck the surviving mixed groups.
	check_all_mixed_groups = reprice_applied_mixed_rules and not items
	if not edited_rows and not check_all_mixed_groups:
		return []

	known_rules = set()
	for item, details in zip(items, priced, strict=True):
		if not item.get("is_free_item"):
			previous_rules = item.get("previous_pricing_rules", item.get("pricing_rules"))
			known_rules.update(get_applied_pricing_rules(previous_rules))
			known_rules.update(get_applied_pricing_rules(details.get("pricing_rules")))
	if reprice_applied_mixed_rules:
		# Replacing an item can remove a contribution even when only a sibling had the mixed rule.
		for row in rows:
			if not row.get("is_free_item"):
				known_rules.update(get_applied_pricing_rules(row.get("pricing_rules")))
	active_rules = frappe.get_all(
		"Pricing Rule",
		filters={"disable": 0, "mixed_conditions": 1, args.transaction_type: 1},
		or_filters=[["company", "is", "not set"], ["company", "=", args.get("company") or ""]],
		pluck="name",
	)
	if not active_rules and not known_rules:
		return []

	rules = frappe.get_docs(
		"Pricing Rule", filters={"name": ("in", known_rules.union(active_rules)), "mixed_conditions": 1}
	)
	variant_templates = {}
	if any(rule.apply_on == "Item Code" and not rule.apply_rule_on_other for rule in rules):
		item_codes = {
			row.get("item_code") for row in rows if row.get("item_code") and not row.get("is_free_item")
		}
		variant_templates = dict(
			frappe.get_all(
				"Item",
				filters={"name": ("in", item_codes), "variant_of": ("is", "set")},
				fields=["name", "variant_of"],
				as_list=True,
			)
		)

	def matches_coverage(row, field, values):
		value = row.get(field)
		return value in values or (field == "item_code" and variant_templates.get(value, value) in values)

	coverage = []
	for rule in rules:
		if rule.apply_rule_on_other or rule.apply_on not in apply_on_dict:
			continue
		field = frappe.scrub(rule.apply_on)
		values = set(get_pricing_rule_items(rule))
		# A row can contribute to the mixed total even when a different rule wins on that row.
		if (
			check_all_mixed_groups
			or rule.name in known_rules
			or any(matches_coverage(row, field, values) for row in edited_rows)
		):
			coverage.append((field, values))
	if not coverage:
		return []

	siblings = []
	source_fields = get_rate_lock_source_fields(args, doc)
	for row in rows:
		if not row.get("item_code") or row.get("is_free_item") or row.get("name") in priced_names:
			continue
		if not any(matches_coverage(row, field, values) for field, values in coverage):
			continue
		if any(row.get(field) for field in source_fields):
			continue
		row_args = frappe._dict(args)
		row_args.pop("previous_pricing_rules", None)
		row_args.pop("previous_item_code", None)
		for field in (
			"doctype",
			"name",
			"parenttype",
			"parent",
			"item_code",
			"item_group",
			"brand",
			"qty",
			"stock_qty",
			"uom",
			"stock_uom",
			"price_list_rate",
			"discount_percentage",
			"discount_amount",
			"pricing_rules",
			"warehouse",
			"serial_no",
			"batch_no",
		):
			row_args[field] = row.get(field)
		row_args.update(child_docname=row.get("name"), conversion_factor=row.get("conversion_factor") or 1)
		siblings.append(row_args)
	if not siblings:
		return []

	item_filters = {"name": ("in", {row.item_code for row in siblings})}
	if frappe.session.user != "Administrator":
		item_metadata = get_readable_items_for_pricing(item_filters)
		siblings = [row for row in siblings if row.item_code in item_metadata]
		if not siblings:
			return []
	else:
		item_metadata = {
			item.name: item
			for item in frappe.get_all(
				"Item", filters=item_filters, fields=["name", "item_group", "brand", "variant_of"]
			)
		}
	doc = get_pricing_doc_with_refreshed_rates(doc, items, priced)
	transaction_date = doc.get("transaction_date") or doc.get("posting_date")
	for row_args in siblings:
		row_args.transaction_date = row_args.transaction_date or row_args.posting_date or transaction_date
		item = item_metadata.get(row_args.item_code, {})
		row_args.variant_of = item.get("variant_of")
		update_args_for_pricing_rule(row_args, item_metadata=item)

	batch = PricingRuleBatch(doc, siblings)
	if frappe.session.user != "Administrator":
		gift_items = {
			rule.free_item
			for candidates in batch.candidates.values()
			for rules in candidates.values()
			for rule in rules
			if rule.price_or_product_discount == "Product"
			and not rule.same_item
			and not rule.validate_applied_rule
			and rule.free_item
		} - item_metadata.keys()
		if gift_items:
			readable_gifts = get_readable_items_for_pricing({"name": ("in", gift_items)})
			batch.unreadable_gift_items = gift_items - readable_gifts.keys()
	updates = []
	for row_args in siblings:
		try:
			details = get_pricing_rule_for_item(row_args, doc=doc, batch=batch)
		except MultiplePricingRuleConflict as exc:
			frappe.msgprint(str(exc), indicator="orange")
			continue
		if details and get_applied_pricing_rules(details.pricing_rules) != get_applied_pricing_rules(
			row_args.pricing_rules
		):
			details.priced_item_code = row_args.item_code
			updates.append(details)
	return updates


def get_pricing_doc_with_refreshed_rates(doc, items, priced):
	"""Use the refreshed price-list amounts without changing the caller's draft."""
	if not (doc := frappe.parse_json(doc)):
		return doc

	refreshed_rates = {}
	for item, details in zip(items, priced, strict=True):
		name = item.get("child_docname") or item.get("name")
		if name and not item.get("is_free_item") and details.get("price_list_rate") is not None:
			refreshed_rates[name] = details["price_list_rate"]
	if refreshed_rates and any(
		row.get("name") in refreshed_rates and row.get("price_list_rate") != refreshed_rates[row.get("name")]
		for row in doc.get("items") or []
	):
		doc = doc.as_dict() if isinstance(doc, Document) else dict(doc)
		doc["items"] = [
			dict(row, price_list_rate=refreshed_rates[row.get("name")])
			if row.get("name") in refreshed_rates
			else row
			for row in doc["items"]
		]
	return frappe.get_doc(doc)


def get_readable_items_for_pricing(filters):
	items = {item.name: item for item in frappe.get_docs("Item", filters=filters)}
	readable_items = {
		name: item
		for name, item in items.items()
		if frappe.has_permission("Item", doc=item, ignore_share_permissions=True)
	}
	# Check shares for all remaining items together, as the document check falls back to sharing.
	if denied_items := items.keys() - readable_items.keys():
		readable_items.update(
			(name, items[name]) for name in get_shared("Item", filters=[["share_name", "in", denied_items]])
		)
	return readable_items


def update_pricing_rule_uom(pricing_rule, args):
	child_doc = {"Item Code": "items", "Item Group": "item_groups", "Brand": "brands"}.get(
		pricing_rule.apply_on
	)

	apply_on_field = frappe.scrub(pricing_rule.apply_on)

	values = {args.get(apply_on_field)}
	if apply_on_field == "item_group":
		values.update(get_ancestors_of("Item Group", args.item_group))
	elif apply_on_field == "item_code":
		values.add(args.get("variant_of") or frappe.get_cached_value("Item", args.item_code, "variant_of"))

	pricing_rule.uom = None
	for row in pricing_rule.get(child_doc):
		if row.get(apply_on_field) in values and row.uom == args.get("uom"):
			pricing_rule.uom = row.uom


def get_pricing_rule_for_item(args, doc=None, for_validate=False, *, batch=None):
	from erpnext.accounts.doctype.pricing_rule.utils import (
		get_applied_pricing_rules,
		get_pricing_rule_items,
		get_product_discount_rule,
	)

	doc = frappe.parse_json(doc)

	if doc:
		doc = frappe.get_doc(doc)

	if args.get("is_free_item") or args.get("parenttype") == "Material Request":
		return {}

	item_details = frappe._dict(
		{
			"doctype": args.doctype,
			"has_margin": False,
			"name": args.name,
			"free_item_data": [],
			"parent": args.parent,
			"parenttype": args.parenttype,
			"child_docname": args.get("child_docname"),
		}
	)

	if args.ignore_pricing_rule or not args.item_code:
		if frappe.db.exists(args.doctype, args.name) and args.get("pricing_rules"):
			item_details = reset_pricing_rule_details(
				args.get("pricing_rules"),
				item_details,
				item_code=args.get("item_code"),
				rate=args.get("price_list_rate"),
			)
		return item_details

	if batch is None:
		update_args_for_pricing_rule(args)

	applied_rules = get_applied_pricing_rules(args.get("pricing_rules"))
	previous_rules = (
		get_applied_pricing_rules(args.previous_pricing_rules)
		if "previous_pricing_rules" in args
		else applied_rules
	)
	coupon_pricing_rule = (
		frappe.get_cached_value("Coupon Code", args.coupon_code, "pricing_rule")
		if args.get("coupon_code")
		else None
	)
	pricing_rules = select_pricing_rules(args, doc, for_validate, batch=batch)

	selected_rules = {
		rule if isinstance(rule, str) else rule.get("name") for rule in (pricing_rules or []) if rule
	}
	removed_rules = [rule for rule in applied_rules if rule not in selected_rules]
	if for_validate:
		notify_removed_pricing_rules(args, removed_rules)

	removed_rate_rules = [
		rule
		for rule in removed_rules
		if frappe.get_cached_value("Pricing Rule", rule, "rate_or_discount") == "Rate"
	]
	if removed_rate_rules:
		get_price_list_rate = frappe.get_attr("erpnext.stock.get_item_details.get_price_list_rate")
		# A rate rule overwrites the row's price-list rate. Do not reuse it for the next coupon.
		price_args = args.copy()
		price_args.update(price_list_rate=0, rate=0)
		item = frappe.get_cached_doc("Item", args.item_code)
		price = get_price_list_rate(price_args, item)
		if (
			price.get("price_list_rate") is None
			and args.transaction_type == "selling"
			and frappe.get_single_value("Selling Settings", "fallback_to_default_price_list")
		):
			price_args.price_list = frappe.get_single_value("Selling Settings", "selling_price_list")
			price_args.price_list_uom_dependant = None
			price = get_price_list_rate(price_args, item)
		if price.get("price_list_rate") is not None:
			args.price_list_rate = item_details.price_list_rate = flt(price.get("price_list_rate"))

	rules = []

	if pricing_rules:
		if removed_rules:
			item_details = reset_pricing_rule_details(
				frappe.as_json(removed_rules),
				item_details,
				item_code=args.item_code,
				rate=args.price_list_rate,
			)

		price_rules = []
		has_rule_to_apply = False

		for pricing_rule in pricing_rules:
			if not pricing_rule:
				continue

			if isinstance(pricing_rule, str):
				pricing_rule = frappe.get_cached_doc("Pricing Rule", pricing_rule)
				update_pricing_rule_uom(pricing_rule, args)
				fetch_other_item = True if pricing_rule.apply_rule_on_other else False
				pricing_rule.apply_rule_on_other_items = (
					get_pricing_rule_items(pricing_rule, other_items=fetch_other_item) or []
				)

			if pricing_rule.get("coupon_code_based") == 1:
				if not args.coupon_code:
					continue
				if coupon_pricing_rule != pricing_rule.name:
					continue

			if pricing_rule.get("suggestion"):
				continue

			if batch is not None and batch.withholds_gift(pricing_rule):
				# Keep an earned gift without returning any Item details the caller cannot read.
				if pricing_rule.name in applied_rules:
					rules.append(get_pricing_rule_details(args, pricing_rule))
				continue

			item_details.validate_applied_rule = pricing_rule.get("validate_applied_rule", 0)
			item_details.price_or_product_discount = pricing_rule.get("price_or_product_discount")

			rules.append(get_pricing_rule_details(args, pricing_rule))

			# Sibling responses carry only that row's price. Targets get their own response.
			if batch is None and pricing_rule.apply_rule_on_other:
				item_details.apply_rule_on = frappe.scrub(pricing_rule.apply_rule_on_other)
				if pricing_rule.apply_rule_on_other_items:
					item_details["apply_rule_on_other_items"] = json.dumps(
						pricing_rule.apply_rule_on_other_items
					)

			if not pricing_rule.validate_applied_rule:
				has_rule_to_apply = True
				if pricing_rule.price_or_product_discount == "Price":
					price_rules.append(pricing_rule)
				else:
					get_product_discount_rule(pricing_rule, item_details, args, doc)
					set_product_gift_details(pricing_rule, item_details, args, doc, previous_rules)

		for pricing_rule in price_rules:
			if pricing_rule.rate_or_discount == "Rate":
				apply_price_discount_rule(pricing_rule, item_details, args)

		for pricing_rule in price_rules:
			apply_pricing_rule_margin(pricing_rule, item_details, args)

		for pricing_rule in price_rules:
			if pricing_rule.rate_or_discount != "Rate":
				apply_price_discount_rule(pricing_rule, item_details, args)

		# Preserve flat discounts instead of recalculating them from a rounded percentage.
		if any(rule.rate_or_discount == "Discount Amount" and rule.discount_amount for rule in price_rules):
			item_details.discount_percentage = 0.0
			if item_details.pricing_rule_for == "Discount Percentage":
				item_details.pricing_rule_for = "Discount Amount"

		# a validate-only rule leaves the margin typed in the row alone
		if has_rule_to_apply and not item_details.get("has_margin"):
			item_details.margin_type = None
			item_details.margin_rate_or_amount = 0.0

		item_details.has_pricing_rule = 1

		item_details.pricing_rules = frappe.as_json([d.pricing_rule for d in rules])

	if removed_rate_rules and item_details.get("price_list_rate") is None:
		if any(
			frappe.get_cached_value("Pricing Rule", rule, "coupon_code_based") for rule in removed_rate_rules
		):
			message = _(
				"Set an Item Price for item {0} before removing or replacing its Rate pricing rule."
			).format(args.item_code)
			if batch is not None:
				# Leave this sibling's pricing intact so the selected item can still be priced.
				frappe.msgprint(message, indicator="orange")
				return None
			frappe.throw(message)
		# Keep the base rate available to replacement discount rules.
		item_details.price_list_rate = args.price_list_rate

	# "[]" means no rule was applied, so keep the manually entered rate.
	if not rules and applied_rules:
		item_details = reset_pricing_rule_details(
			args.get("pricing_rules"),
			item_details,
			item_code=args.get("item_code"),
			rate=args.get("price_list_rate"),
		)
	if item_details.get("apply_rule_on_other_items"):
		from erpnext.stock.get_item_details import get_rate_lock_source_fields

		item_details.rate_lock_source_fields = list(get_rate_lock_source_fields(args, doc))

	return item_details


def set_product_gift_details(rule, item_details, args, doc, previous_rules):
	from erpnext.accounts.doctype.pricing_rule.utils import get_applied_pricing_rules

	if rule.dont_enforce_free_item_qty:
		item_details.setdefault("optional_gift_rules", []).append(rule.name)
	if rule.name not in previous_rules:
		return

	if rule.same_item and "previous_item_code" in args and args.previous_item_code != args.item_code:
		rows = (doc.get(args.get("parentfield") or "items") if doc else None) or []
		paid_items = {
			row.item_code
			for row in rows
			if not row.get("is_free_item")
			and rule.name in get_applied_pricing_rules(row.get("pricing_rules"))
		}
		obsolete_gifts = {
			row.item_code
			for row in rows
			if row.get("is_free_item")
			and row.pricing_rules == rule.name
			and row.item_code != args.item_code
			and row.item_code not in paid_items
			and (not args.previous_item_code or row.item_code == args.previous_item_code)
		}
		if obsolete_gifts:
			item_details.setdefault("obsolete_gifts", {})[rule.name] = sorted(obsolete_gifts)
		if args.previous_item_code or obsolete_gifts:
			return

	if rule.dont_enforce_free_item_qty:
		item_details.setdefault("retained_optional_gift_rules", []).append(rule.name)


def select_pricing_rules(args, doc, for_validate, *, batch=None):
	from erpnext.accounts.doctype.pricing_rule.utils import get_applied_pricing_rules, get_pricing_rules

	if for_validate and args.get("pricing_rules") and is_row_unchanged_since_save(args, doc):
		return get_applied_pricing_rules(args.get("pricing_rules"))

	return get_pricing_rules(args, doc, batch=batch)


def is_row_unchanged_since_save(args, doc):
	if not doc or doc.get("_action") != "submit" or not doc.get_doc_before_save():
		return False

	row = next((d for d in doc.get("items") or [] if d.name == args.child_docname), None)
	if not row or not row.get_doc_before_save():
		return False

	return not any(row.has_value_changed(field) for field in PRICING_ROW_FIELDS) and not any(
		doc.has_value_changed(field) for field in PRICING_PARENT_FIELDS if doc.meta.has_field(field)
	)


def notify_removed_pricing_rules(args, removed_rules):
	for pricing_rule in removed_rules:
		frappe.msgprint(
			_("Row {0}: Pricing Rule {1} no longer applies to item {2} and has been removed").format(
				args.idx, get_link_to_form("Pricing Rule", pricing_rule), frappe.bold(args.item_code)
			),
			title=_("Pricing Rule Removed"),
			indicator="orange",
		)


def update_args_for_pricing_rule(args, *, item_metadata=None):
	if not (args.item_group and args.brand):
		if item_metadata is None:
			item = frappe.get_cached_value("Item", args.item_code, ("item_group", "brand"))
		elif item_metadata:
			item = (item_metadata.get("item_group"), item_metadata.get("brand"))
		else:
			return
		if not item:
			return

		args.item_group, args.brand = item

		if not args.item_group:
			frappe.throw(_("Item Group not mentioned in item master for item {0}").format(args.item_code))

	if args.transaction_type == "selling":
		if args.customer and not (args.customer_group and args.territory):
			if args.quotation_to and args.quotation_to != "Customer":
				customer = frappe._dict()
			else:
				customer = frappe.get_cached_value("Customer", args.customer, ["customer_group", "territory"])

			if customer:
				args.customer_group, args.territory = customer

		args.supplier = args.supplier_group = None

	elif args.supplier and not args.supplier_group:
		args.supplier_group = frappe.get_cached_value("Supplier", args.supplier, "supplier_group")
		args.customer = args.customer_group = args.territory = None


def get_pricing_rule_details(args, pricing_rule):
	return frappe._dict(
		{
			"pricing_rule": pricing_rule.name,
			"rate_or_discount": pricing_rule.rate_or_discount,
			"margin_type": pricing_rule.margin_type,
			"item_code": args.get("item_code"),
			"child_docname": args.get("child_docname"),
		}
	)


def apply_price_discount_rule(pricing_rule, item_details, args):
	item_details.pricing_rule_for = pricing_rule.rate_or_discount

	if pricing_rule.rate_or_discount == "Rate":
		pricing_rule_rate = 0.0
		if pricing_rule.currency == args.currency:
			pricing_rule_rate = pricing_rule.rate

		# TODO https://github.com/frappe/erpnext/pull/23636 solve this in some other way.
		if pricing_rule_rate:
			is_blank_uom = pricing_rule.get("uom") != args.get("uom")
			# Override already set price list rate (from item price)
			# if pricing_rule_rate > 0
			item_details.update(
				{
					"price_list_rate": pricing_rule_rate
					* (args.get("conversion_factor", 1) if is_blank_uom else 1),
				}
			)
			item_details.has_pricing_rule_for_rate = True
		item_details.discount_percentage = 0.0
		# keep a discount the user typed; drop only the one carried from the last purchase
		if args.get("has_last_purchase_discount"):
			item_details.discount_amount = 0.0

	discount_rate = get_rate_with_rule_margin(item_details, args)

	for apply_on in ["Discount Amount", "Discount Percentage"]:
		if pricing_rule.rate_or_discount != apply_on:
			continue

		field = frappe.scrub(apply_on)
		if discount_rate:
			value = pricing_rule.get(field, 0)
			calculate_discount_percentage = False
			if field == "discount_percentage":
				field = "discount_amount"
				discount_base = discount_rate
				if pricing_rule.apply_discount_on_rate:
					discount_base -= flt(item_details.get("discount_amount"))
				value = discount_base * (value / 100)
				calculate_discount_percentage = True

			if field not in item_details:
				item_details.setdefault(field, 0)

			item_details[field] += value if pricing_rule else args.get(field, 0)
			# Keep an existing percentage in sync when a later rule adds a flat discount.
			if calculate_discount_percentage or item_details.get("discount_percentage"):
				item_details.discount_percentage = flt(
					(flt(item_details.discount_amount) / discount_rate) * 100
				)
		else:
			if field not in item_details:
				item_details.setdefault(field, 0)

			item_details[field] += pricing_rule.get(field, 0) if pricing_rule else args.get(field, 0)


def get_rate_with_rule_margin(item_details, args):
	rate = flt(item_details.get("price_list_rate", args.price_list_rate))
	if item_details.get("margin_type") == "Percentage":
		rate *= 1 + flt(item_details.margin_rate_or_amount) / 100
	elif item_details.get("margin_type") == "Amount":
		rate += flt(item_details.margin_rate_or_amount)

	return rate


def get_rate_by_pricing_rule(pricing_rule, args):
	# the rate the rule would give the row, applied in the order get_pricing_rule_for_item uses
	update_pricing_rule_uom(pricing_rule, args)
	item_details = frappe._dict()
	if pricing_rule.rate_or_discount == "Rate":
		apply_price_discount_rule(pricing_rule, item_details, args)

	apply_pricing_rule_margin(pricing_rule, item_details, args)
	if pricing_rule.rate_or_discount != "Rate":
		apply_price_discount_rule(pricing_rule, item_details, args)

	rate_with_margin = get_rate_with_rule_margin(item_details, args)
	# without a price list rate the rule has nothing to work on
	if not rate_with_margin:
		return None

	return rate_with_margin - flt(item_details.get("discount_amount"))


def apply_pricing_rule_margin(pricing_rule, item_details, args):
	if (pricing_rule.margin_type in ["Amount", "Percentage"] and pricing_rule.currency == args.currency) or (
		pricing_rule.margin_type == "Percentage"
	):
		margin_type = pricing_rule.margin_type
		margin = flt(pricing_rule.margin_rate_or_amount)
		if pricing_rule.apply_multiple_pricing_rules and item_details.margin_rate_or_amount is not None:
			existing_margin = item_details.margin_rate_or_amount
			if item_details.margin_type and item_details.margin_type != margin_type:
				price_list_rate = flt(item_details.get("price_list_rate", args.get("price_list_rate")))
				if item_details.margin_type == "Percentage":
					existing_margin *= price_list_rate / 100
				else:
					margin *= price_list_rate / 100
				margin_type = "Amount"
			margin += existing_margin

		item_details.margin_type = margin_type
		item_details.margin_rate_or_amount = margin
		item_details.has_margin = True


@frappe.whitelist()
def remove_pricing_rule_for_item(
	pricing_rules: str | None,
	item_details: str | dict,
	item_code: str | None = None,
	rate: float | None = None,
	doc: str | dict | None = None,
):
	item_details = frappe._dict(frappe.parse_json(item_details))
	validate_pricing_context(frappe._dict(doctype=item_details.parenttype, name=item_details.parent))

	item_details = reset_pricing_rule_details(pricing_rules, item_details, item_code=item_code, rate=rate)
	if item_details.get("applied_on_items") and doc:
		from erpnext.stock.get_item_details import get_rate_lock_source_fields

		doc = frappe._dict(frappe.parse_json(doc))
		ctx = frappe._dict(doc, parenttype=item_details.parenttype)
		item_details.rate_lock_source_fields = list(get_rate_lock_source_fields(ctx, doc))
	return item_details


def reset_pricing_rule_details(pricing_rules, item_details, item_code=None, rate=None):
	from erpnext.accounts.doctype.pricing_rule.utils import (
		get_applied_pricing_rules,
		get_pricing_rule_items,
	)

	removed_free_item_rules = []
	for d in get_applied_pricing_rules(pricing_rules):
		if not d or not frappe.db.exists("Pricing Rule", d):
			continue
		pricing_rule = frappe.get_cached_doc("Pricing Rule", d)

		if pricing_rule.price_or_product_discount == "Price":
			if pricing_rule.rate_or_discount in ["Rate", "Discount Percentage", "Discount Amount"]:
				item_details.discount_percentage = 0.0
				item_details.discount_amount = 0.0
				item_details.rate = rate or 0.0

			if pricing_rule.margin_type in ["Percentage", "Amount"]:
				item_details.margin_rate_or_amount = 0.0
				item_details.margin_type = None
		elif (pricing_rule.get("free_item") or pricing_rule.get("same_item")) and not pricing_rule.get(
			"dont_enforce_free_item_qty"
		):
			item_details.remove_free_item = (
				item_code if pricing_rule.get("same_item") else pricing_rule.get("free_item")
			)
			removed_free_item_rules.append(pricing_rule.name)
			if pricing_rule.same_item and pricing_rule.apply_on != "Transaction":
				item_details.setdefault("removed_same_item_gift_rules", []).append(pricing_rule.name)

		if pricing_rule.apply_rule_on_other:
			items = get_pricing_rule_items(pricing_rule, other_items=True)
			item_details.apply_on = frappe.scrub(pricing_rule.apply_rule_on_other)
			item_details.applied_on_items = ",".join(items)

	if removed_free_item_rules:
		item_details.removed_free_item_rules = removed_free_item_rules
	item_details.pricing_rules = ""
	item_details.pricing_rule_removed = True

	return item_details


@frappe.whitelist()
def remove_pricing_rules(item_list: str | list):
	item_list = [frappe._dict(item) for item in frappe.parse_json(item_list)]
	for doctype, name in {(item.parenttype, item.parent) for item in item_list}:
		validate_pricing_context(frappe._dict(doctype=doctype, name=name))

	out = []
	for item in item_list:
		if item.get("pricing_rules"):
			out.append(
				reset_pricing_rule_details(
					item.get("pricing_rules"), item, item.item_code, item.get("price_list_rate")
				)
			)

	return out


def validate_pricing_context(ctx: frappe._dict) -> None:
	"""Authorise the transaction, company, parties and price lists that a client-supplied pricing context names."""
	# `ctx` is caller supplied, and what comes back is pricing: matched Pricing Rules, discounts
	# and rates. The transaction being priced is what decides who may price it, so authorise that
	# — and the document itself where the caller named an existing one, so User Permissions apply.
	# an allow-list, not just a type check: `doctype` is caller-chosen, and any doctype the caller can
	# read would otherwise satisfy has_permission below while the pricing engine still ran
	transaction_doctype = ctx.get("doctype")
	if transaction_doctype not in PRICING_TRANSACTION_DOCTYPES:
		frappe.throw(_("Invalid doctype"), frappe.PermissionError)

	transaction_name = ctx.get("name")
	if not isinstance(transaction_name, str) or not frappe.db.exists(transaction_doctype, transaction_name):
		transaction_name = None

	frappe.has_permission(transaction_doctype, doc=transaction_name, throw=True)

	# scope by the caller's own Company restrictions, not a Company read: several roles that fill these forms hold none
	company = ctx.get("company")
	if company:
		from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_companies

		allowed_companies = get_allowed_companies(frappe.session.user, transaction_doctype)
		if allowed_companies and company not in allowed_companies:
			frappe.throw(_("Not permitted for {0}").format(company), frappe.PermissionError)

	ctx.transaction_type = None
	validate_pricing_parties(ctx)
	validate_pricing_price_lists(ctx, transaction_doctype)


def validate_pricing_parties(ctx: frappe._dict) -> None:
	for party_type in ("Customer", "Supplier"):
		party = ctx.get(frappe.scrub(party_type))
		if party and frappe.db.exists(party_type, party):
			frappe.has_permission(party_type, "select", doc=party, throw=True)


def validate_pricing_price_lists(ctx: frappe._dict, doctype: str) -> None:
	if doctype == "BOM":
		return

	meta = frappe.get_meta(doctype)
	side = None
	if meta.has_field("selling_price_list"):
		side = "selling"
	elif meta.has_field("buying_price_list"):
		side = "buying"

	for price_list in {ctx.get("price_list"), ctx.get("selling_price_list"), ctx.get("buying_price_list")}:
		if price_list and not (side and fits_price_list_side(ctx, price_list, side)):
			frappe.throw(
				_("Price List {0} cannot be used in {1}").format(price_list, _(doctype)),
				frappe.PermissionError,
			)


def fits_price_list_side(ctx: frappe._dict, price_list: str, side: str) -> bool:
	if frappe.get_cached_value("Price List", price_list, side):
		return True

	if is_return_against_price_list(ctx, price_list, side):
		return True

	if side == "selling":
		return bool(
			ctx.get("customer") and frappe.get_cached_value("Customer", ctx.customer, "is_internal_customer")
		)
	return bool(
		ctx.get("supplier") and frappe.get_cached_value("Supplier", ctx.supplier, "is_internal_supplier")
	)


def is_return_against_price_list(ctx: frappe._dict, price_list: str, side: str) -> bool:
	return_against = ctx.get("return_against")
	if not (
		ctx.get("is_return")
		and isinstance(return_against, str)
		and frappe.get_meta(ctx.doctype).has_field("return_against")
	):
		return False

	party_field = "customer" if side == "selling" else "supplier"
	voucher = frappe.db.get_value(
		ctx.doctype,
		{"name": return_against, "docstatus": 1},
		[f"{side}_price_list", party_field],
		as_dict=True,
	)
	return bool(
		voucher
		and voucher[f"{side}_price_list"] == price_list
		and voucher[party_field] == ctx.get(party_field)
		and frappe.has_permission(ctx.doctype, doc=return_against)
	)


def set_transaction_type(pricing_ctx: frappe._dict) -> None:
	if pricing_ctx.transaction_type in ["buying", "selling"]:
		return
	if pricing_ctx.doctype in ("Opportunity", "Quotation", "Sales Order", "Delivery Note", "Sales Invoice"):
		pricing_ctx.transaction_type = "selling"
	elif pricing_ctx.doctype in (
		"Material Request",
		"Supplier Quotation",
		"Purchase Order",
		"Purchase Receipt",
		"Purchase Invoice",
	):
		pricing_ctx.transaction_type = "buying"
	elif pricing_ctx.customer:
		pricing_ctx.transaction_type = "selling"
	else:
		pricing_ctx.transaction_type = "buying"


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_item_uoms(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	if filters.get("apply_on") == "Item Code":
		item_filters = [["name", "=", filters.get("value")]]
	else:
		item_filters = [[frappe.scrub(filters.get("apply_on")), "=", filters.get("value")]]

	items = frappe.get_list("Item", filters=item_filters, pluck="name")
	if not items:
		return []

	return frappe.get_all(
		"UOM Conversion Detail",
		filters={"parent": ("in", items), "parenttype": "Item", "uom": ("like", f"{txt}%")},
		fields=["uom"],
		as_list=1,
		distinct=True,
	)
