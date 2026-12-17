# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors

# For license information, please see license.txt


import json
import re

import frappe
from frappe import _, throw
from frappe.model.document import Document
from frappe.utils import cint, flt, get_link_to_form
from frappe.utils.nestedset import get_ancestors_of

import erpnext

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

PRICING_HEADER_FIELDS = frozenset(
	{
		"company",
		"customer",
		"party_name",
		"ignore_party",
		"quotation_to",
		"customer_group",
		"territory",
		"supplier",
		"supplier_group",
		"currency",
		"conversion_rate",
		"price_list",
		"selling_price_list",
		"buying_price_list",
		"price_list_currency",
		"price_list_uom_dependant",
		"plc_conversion_rate",
		"transaction_date",
		"posting_date",
		"campaign",
		"utm_campaign",
		"sales_partner",
		"ignore_pricing_rule",
		"doctype",
		"name",
		"is_return",
		"return_against",
		"update_stock",
		"pos_profile",
		"coupon_code",
		"is_internal_supplier",
		"is_internal_customer",
		"transaction_type",
	}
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
def apply_pricing_rule(args: str | dict, doc: str | dict | Document | None = None):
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

	from erpnext.accounts.doctype.pricing_rule.utils import add_removed_free_item_rules

	args = frappe._dict(frappe.parse_json(args))
	validate_pricing_context(args)

	set_transaction_type(args)

	# list of dictionaries
	out = []

	if args.get("doctype") == "Material Request":
		return out

	if doc and not isinstance(doc, Document):
		doc = frappe.parse_json(doc) if isinstance(doc, str) else doc
		try:
			doc = frappe.get_doc(doc)
		except Exception:
			doc = frappe._dict(doc)

	item_list = args.get("items")
	args.pop("items")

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
		args_copy = get_pricing_row_args(args, item)
		args_copy.child_docname = item.get("child_docname") or item.get("name")
		set_transaction_type(args_copy)
		data = _get_rate_locked_row_data(args_copy, doc, item) or get_pricing_rule_for_item(
			args_copy, doc=doc
		)
		out.append(data)

	if doc:
		reprice_mixed_conditions_sibling_items(args, doc, item_list, out, check_row_permissions=True)

	for item, result in zip(item_list, out, strict=False):
		add_removed_free_item_rules(result, item.get("pricing_rules"))

	return out


def _get_row_field(row_dict, field, item_cache=None):
	val = row_dict.get(field)
	if val:
		return val
	item_code = row_dict.get("item_code")
	if item_cache is not None and item_code in item_cache:
		return item_cache[item_code].get(field)
	return frappe.get_cached_value("Item", item_code, field)


class _EffectivePricingDoc:
	def __init__(self, doc, items):
		self._doc = doc
		self.items = [frappe._dict(r) for r in items]

	def get(self, key, default=None):
		return self.items if key == "items" else self._doc.get(key, default)

	def as_dict(self):
		data = self._doc.as_dict() if hasattr(self._doc, "as_dict") else dict(self._doc)
		data["items"] = [dict(r) for r in self.items]
		return data

	def __getattr__(self, name):
		return getattr(self._doc, name)


def has_non_target_other_rate_rule(row_out, row_args) -> bool:
	"""Return True when `row_out` applied a provisional `Rate` rule meant only for another item."""
	if not row_out or not row_out.get("has_pricing_rule_for_rate"):
		return False

	from erpnext.accounts.doctype.pricing_rule.utils import (
		get_applied_pricing_rules,
		is_non_target_other_rule,
		is_other_item_rule,
	)

	for rule_name in get_applied_pricing_rules(row_out.get("pricing_rules")):
		if not rule_name:
			continue
		try:
			pr_doc = frappe.get_cached_doc("Pricing Rule", rule_name)
		except frappe.DoesNotExistError:
			continue
		if (
			is_other_item_rule(pr_doc)
			and pr_doc.rate_or_discount == "Rate"
			and is_non_target_other_rule(pr_doc, row_args)
		):
			return True

	return False


def _build_effective_pricing_doc(doc, item_list, out):
	doc_items = doc.get("items") or []
	synced = [row.as_dict() if hasattr(row, "as_dict") else dict(row) for row in doc_items]
	by_name = {(r.get("child_docname") or r.get("name") or f"row_{idx}"): idx for idx, r in enumerate(synced)}
	for idx, item in enumerate(item_list):
		row_name = item.get("child_docname") or item.get("name")
		target_idx = by_name.get(row_name)
		item_out = out[idx] if idx < len(out) else {}
		updates = {
			k: item[k]
			for k in (
				"item_code",
				"item_group",
				"brand",
				"uom",
				"qty",
				"stock_qty",
				"conversion_factor",
				"warehouse",
			)
			if item.get(k) is not None
		}
		rate_check_row = None
		if item_out.get("price_list_rate") is not None and item_out.get("has_pricing_rule_for_rate"):
			base_row = synced[target_idx] if target_idx is not None else {}
			rate_check_row = {**base_row, **updates}
			for field in ("item_group", "brand"):
				if not rate_check_row.get(field) and rate_check_row.get("item_code"):
					rate_check_row[field] = _get_row_field(rate_check_row, field)
		if item_out.get("price_list_rate") is not None and not (
			rate_check_row is not None and has_non_target_other_rate_rule(item_out, rate_check_row)
		):
			updates["price_list_rate"] = item_out["price_list_rate"]
		elif item.get("price_list_rate") is not None:
			updates["price_list_rate"] = item["price_list_rate"]
		for field in (
			"pricing_rules",
			"discount_percentage",
			"discount_amount",
			"margin_type",
			"margin_rate_or_amount",
		):
			if field in item_out:
				updates[field] = item_out[field]
			elif field == "pricing_rules" and field in item:
				updates[field] = item[field]
		if target_idx is None:
			if row_name:
				synced.append({**item, **updates, "name": row_name})
		else:
			synced[target_idx].update(updates)
	return _EffectivePricingDoc(doc, synced)


def _has_pricing_changed(row_dict, new_data, doc_items):
	from erpnext.accounts.doctype.pricing_rule.utils import get_applied_pricing_rules

	if get_applied_pricing_rules(row_dict.get("pricing_rules")) != get_applied_pricing_rules(
		new_data.get("pricing_rules")
	):
		return True

	if "price_list_rate" in new_data and flt(new_data.get("price_list_rate"), 9) != flt(
		row_dict.get("price_list_rate"), 9
	):
		return True

	for field in ("discount_percentage", "discount_amount"):
		if field in new_data and flt(new_data.get(field), 9) != flt(row_dict.get(field), 9):
			return True

	old_margin = flt(row_dict.get("margin_rate_or_amount"), 9)
	new_margin = (
		flt(new_data.get("margin_rate_or_amount"), 9) if "margin_rate_or_amount" in new_data else old_margin
	)
	if new_margin != old_margin or (
		new_margin
		and "margin_type" in new_data
		and (new_data.get("margin_type") or "") != (row_dict.get("margin_type") or "")
	):
		return True

	if cint(new_data.get("validate_applied_rule")) != cint(row_dict.get("validate_applied_rule")):
		return True

	if new_data.get("remove_free_item") and any(
		r.get("is_free_item") and r.get("item_code") == new_data.get("remove_free_item") for r in doc_items
	):
		return True

	if new_data.get("free_item_data"):
		existing_free = {
			(r.get("item_code"), r.get("pricing_rules"), flt(r.get("qty"), 9))
			for r in doc_items
			if r.get("is_free_item")
		}
		for fi in new_data["free_item_data"]:
			if (fi.get("item_code"), fi.get("pricing_rules"), flt(fi.get("qty"), 9)) not in existing_free:
				return True

	return False


def get_pricing_row_args(header_args, row):
	# Item rows carry their own identity and quantities. The transaction authorizes pricing context.
	args = frappe._dict(header_args)
	args.update(
		{
			key: value
			for key, value in row.items()
			if key not in PRICING_HEADER_FIELDS or key in ("doctype", "name")
		}
	)
	return args


def _build_row_pricing_args(base_args, doc, row_dict, row_name, item_cache=None):
	row_args = get_pricing_row_args(base_args, row_dict)
	row_args["ignore_party"] = False
	parent_dt = base_args.get("doctype") or (doc.get("doctype") if hasattr(doc, "get") else None)
	row_args["doctype"] = row_dict.get("doctype") or (
		f"{parent_dt} Item" if parent_dt and not parent_dt.endswith(" Item") else parent_dt
	)
	row_args["name"] = row_dict.get("child_docname") or row_dict.get("name") or row_name
	row_args["child_docname"] = row_dict.get("child_docname") or row_args["name"]
	row_args["parenttype"] = parent_dt or row_dict.get("parenttype")
	row_args["parent"] = (
		row_dict.get("parent") or base_args.get("name") or (doc.get("name") if hasattr(doc, "get") else None)
	)
	row_args["conversion_factor"] = flt(row_args.get("conversion_factor")) or 1.0
	item_code = row_args.get("item_code")
	if item_cache is not None and item_code in item_cache:
		meta = item_cache[item_code]
		if not row_args.get("item_group"):
			row_args["item_group"] = meta.get("item_group")
		if not row_args.get("brand"):
			row_args["brand"] = meta.get("brand")
		if "variant_of" not in row_args:
			row_args["variant_of"] = meta.get("variant_of")
		row_args["_prefetched_item"] = True
	set_transaction_type(row_args)
	return row_args


def _get_rate_locked_row_data(args, doc, row_dict=None):
	"""Return locked source-row pricing when Maintain Same Rate applies to a mapped row."""
	if not doc:
		return None

	from erpnext.stock.get_item_details import get_rate_locked_source_row, lock_source_rate

	lock_args = frappe._dict(args)
	if row_dict is not None and not (row_dict.get("name") or row_dict.get("child_docname")):
		lock_args["child_docname"] = None
	for field in ("is_return", "is_internal_customer", "is_internal_supplier"):
		if lock_args.get(field) is None and doc.get(field) is not None:
			lock_args[field] = doc.get(field)

	source_row = get_rate_locked_source_row(lock_args, doc)
	if not source_row:
		return None

	row_data = frappe._dict(
		{
			"doctype": args.get("doctype"),
			"name": args.get("name"),
			"parent": args.get("parent"),
			"parenttype": args.get("parenttype"),
			"child_docname": args.get("child_docname"),
		}
	)
	lock_source_rate(row_data, source_row)
	existing_rules = (row_dict or args).get("pricing_rules")
	if existing_rules:
		row_data["pricing_rules"] = existing_rules
	return row_data


def _evaluate_independent_row(
	base_args,
	doc,
	row_dict,
	row_name,
	*,
	initial_data=None,
	extra_pricing_rules=None,
	pricing_cache,
):
	"""Price a row independently through the standard pipeline without forwarding other-item triggers."""
	from erpnext.accounts.doctype.pricing_rule.utils import (
		get_applied_pricing_rules,
		is_non_target_other_rule,
		is_other_item_rule,
	)

	row_args = _build_row_pricing_args(base_args, doc, row_dict, row_name, item_cache=pricing_cache["items"])
	eval_args = frappe._dict(row_args)
	if locked_data := _get_rate_locked_row_data(eval_args, doc, row_dict):
		return locked_data, []
	if initial_data is None:
		initial_data = get_pricing_rule_for_item(
			eval_args, doc=doc, extra_pricing_rules=extra_pricing_rules, pricing_cache=pricing_cache
		)
	else:
		update_args_for_pricing_rule(eval_args)

	applied_other_rules = [
		pr_doc
		for r in get_applied_pricing_rules(initial_data.get("pricing_rules"))
		if r and is_other_item_rule(pr_doc := frappe.get_cached_doc("Pricing Rule", r))
	]
	non_target_rules = {pr.name for pr in applied_other_rules if is_non_target_other_rule(pr, eval_args)}

	if non_target_rules:
		clean_args = frappe._dict(row_args)
		if clean_args.get("pricing_rules"):
			remaining = [
				r for r in get_applied_pricing_rules(clean_args["pricing_rules"]) if r not in non_target_rules
			]
			clean_args["pricing_rules"] = frappe.as_json(remaining) if remaining else ""

		row_data = get_pricing_rule_for_item(
			clean_args,
			doc=doc,
			exclude_other_trigger_rules=True,
			extra_pricing_rules=extra_pricing_rules,
			pricing_cache=pricing_cache,
		)
		# Clear stale target rule names if Desk previously stored them on this trigger row.
		if row_data.get("pricing_rules") is None and row_dict.get("pricing_rules"):
			row_data["pricing_rules"] = ""
		if (
			initial_data
			and initial_data.get("has_pricing_rule_for_rate")
			and not row_data.get("has_pricing_rule_for_rate")
		):
			if row_data.get("price_list_rate") is None and clean_args.get("price_list_rate") is not None:
				row_data["price_list_rate"] = clean_args["price_list_rate"]
			row_data["has_pricing_rule_for_rate"] = 0
	else:
		row_data = initial_data

	for field in ("applied_on_items", "apply_on", "apply_rule_on_other_items"):
		if row_data.get(field):
			row_data[field] = ""
	return row_data, applied_other_rules


def reprice_mixed_conditions_sibling_items(args, doc, item_list, out, *, check_row_permissions=False):
	"""Reprice sibling rows in `doc.items` matching any affected mixed conditions pricing rules."""
	doc_items = doc.get("items") if doc else None
	if not doc_items or len(item_list) >= len(doc_items):
		return

	initial_out_len = len(out)
	out_index_by_row_name = {
		d.get("child_docname") or d.get("name"): idx
		for idx, d in enumerate(out)
		if (d.get("child_docname") or d.get("name"))
	}
	edited_rows = {
		rn: item_list[idx]
		for rn, idx in out_index_by_row_name.items()
		if idx < len(item_list) and not item_list[idx].get("is_free_item")
	}
	unpriced_rows = {}
	for idx, row in enumerate(doc_items):
		row_dict = row.as_dict() if hasattr(row, "as_dict") else dict(row)
		row_name = row_dict.get("child_docname") or row_dict.get("name") or f"row_{idx}"
		if not row_dict.get("is_free_item") and row_name not in out_index_by_row_name:
			unpriced_rows[row_name] = row_dict

	if not unpriced_rows:
		return

	from erpnext.accounts.doctype.pricing_rule.utils import (
		add_removed_free_item_rules,
		get_applied_pricing_rules,
		get_matching_mixed_rule_names,
		get_pricing_rule_items,
		get_product_discount_rule,
		is_other_item_rule,
		prefetch_pricing_rules_cache,
	)

	header_args = frappe._dict(args)
	set_transaction_type(header_args)

	candidate_rules = {
		r
		for row in (out + item_list + list(unpriced_rows.values()))
		for r in get_applied_pricing_rules(row.get("pricing_rules"))
		if r
	}

	candidate_docs = {}
	for rule_name in candidate_rules:
		try:
			candidate_docs[rule_name] = frappe.get_cached_doc("Pricing Rule", rule_name)
		except frappe.DoesNotExistError:
			pass

	for rule_name in get_matching_mixed_rule_names(header_args, item_list, exclude=candidate_docs):
		try:
			candidate_docs[rule_name] = frappe.get_cached_doc("Pricing Rule", rule_name)
		except frappe.DoesNotExistError:
			pass

	if not candidate_docs:
		return

	rule_items_cache = {}
	mixed_rule_criteria = []
	for rule_name, pr_doc in candidate_docs.items():
		# Include disabled mixed rules so editing one row still clears stale sibling discounts.
		if pr_doc.mixed_conditions:
			items = set(get_pricing_rule_items(pr_doc) or [])
			rule_items_cache[rule_name] = items
			mixed_rule_criteria.append((rule_name, frappe.scrub(pr_doc.apply_on), items))

	if not mixed_rule_criteria:
		return

	effective_doc = _build_effective_pricing_doc(doc, item_list, out)
	coupon_pricing_rule = (
		frappe.get_cached_value("Coupon Code", header_args.coupon_code, "pricing_rule")
		if header_args.get("coupon_code")
		else None
	)

	# Identify matching siblings (plus edited rows) and prefetch all rules & mixed totals in one pass.
	sibling_rows_to_eval = []
	for row_name, row_dict in unpriced_rows.items():
		row_rules = set(get_applied_pricing_rules(row_dict.get("pricing_rules")))
		if any(
			rn in row_rules or _get_row_field(row_dict, fld) in r_items
			for rn, fld, r_items in mixed_rule_criteria
		):
			sibling_rows_to_eval.append((row_name, row_dict))

	# Other-item rules may target any row, so include those rows in the same lookup.
	prefetch_rows = [*unpriced_rows.values(), *edited_rows.values()]
	populate_pricing_party_fields(header_args)
	pricing_cache = prefetch_pricing_rules_cache(
		header_args, effective_doc, prefetch_rows, coupon_pricing_rule=coupon_pricing_rule
	)
	pricing_cache["rule_items"].update(rule_items_cache)
	item_meta_map = pricing_cache.get("items") or {}
	for eff_row in effective_doc.items:
		meta = item_meta_map.get(eff_row.get("item_code"))
		if meta:
			if not eff_row.get("item_group"):
				eff_row["item_group"] = meta.get("item_group")
			if not eff_row.get("brand"):
				eff_row["brand"] = meta.get("brand")

	pending_target_rules = []
	triggered_other_rule_names = set()
	cross_dim_rules_by_name = {}
	checked_warehouses = set()
	readable_items = None

	def _evaluate_and_record(row_dict, row_name, *, idx=None, **kwargs):
		nonlocal readable_items

		if check_row_permissions and idx is None:
			try:
				if frappe.session.user != "Administrator" and (item_code := row_dict.get("item_code")):
					if readable_items is None:
						readable_items = set()
						if not frappe.only_has_select_perm("Item"):
							item_codes = {
								row["item_code"] for row in unpriced_rows.values() if row.get("item_code")
							}
							readable_items.update(
								frappe.get_list(
									"Item", filters={"name": ("in", item_codes)}, pluck="name", limit=0
								)
							)
					if item_code not in readable_items:
						frappe.get_cached_doc("Item", item_code).check_permission()
						readable_items.add(item_code)
				if (warehouse := row_dict.get("warehouse")) and warehouse not in checked_warehouses:
					erpnext.require_user_permission("Warehouse", warehouse)
					checked_warehouses.add(warehouse)
			except frappe.PermissionError:
				frappe.throw(
					_("Pricing requires access to the Item and Warehouse on every affected row."),
					frappe.PermissionError,
				)
		data, other_rules = _evaluate_independent_row(
			header_args,
			effective_doc,
			row_dict,
			row_name,
			pricing_cache=pricing_cache,
			**kwargs,
		)
		if idx is None:
			out_index_by_row_name[row_name] = len(out)
			out.append(data)
		else:
			out[idx] = data
		pending_target_rules.extend(other_rules)
		triggered_other_rule_names.update(pr.name for pr in other_rules)

	# Strip non-target `apply_rule_on_other` rules from edited rows so mixed + target discounts never compound.
	for idx, item_data in enumerate(list(out)):
		if any(
			r and is_other_item_rule(frappe.get_cached_doc("Pricing Rule", r))
			for r in get_applied_pricing_rules(item_data.get("pricing_rules"))
		):
			_evaluate_and_record(
				item_list[idx] if idx < len(item_list) else {},
				item_data.get("child_docname") or item_data.get("name"),
				idx=idx,
				initial_data=item_data,
			)

	for row_name, row_dict in sibling_rows_to_eval:
		if row_name not in out_index_by_row_name:
			_evaluate_and_record(row_dict, row_name)

	# Queue stale `apply_rule_on_other` rules carried on unpriced rows when their triggers changed.
	evaluated_rows = list(item_list) + [
		unpriced_rows[rn] for rn in out_index_by_row_name if rn in unpriced_rows
	]
	item_cache = pricing_cache.get("items")
	for rule_name, pr_doc in candidate_docs.items():
		if rule_name not in triggered_other_rule_names and is_other_item_rule(pr_doc):
			trigger_field = frappe.scrub(pr_doc.apply_on)
			trigger_items = rule_items_cache.get(rule_name)
			if trigger_items is None:
				trigger_items = set(get_pricing_rule_items(pr_doc) or [])
				rule_items_cache[rule_name] = trigger_items
			if any(_get_row_field(r, trigger_field, item_cache) in trigger_items for r in evaluated_rows):
				pending_target_rules.append(pr_doc)

	processed_target_rules = set()
	while pending_target_rules:
		target_pr = pending_target_rules.pop(0)
		if target_pr.name in processed_target_rules:
			continue
		processed_target_rules.add(target_pr.name)

		target_apply_on = frappe.scrub(target_pr.apply_rule_on_other)
		target_items = set(get_pricing_rule_items(target_pr, other_items=True) or [])
		if not target_items:
			continue

		is_actively_triggered = target_pr.name in triggered_other_rule_names
		is_cross_dim = is_actively_triggered and target_pr.apply_on != target_pr.apply_rule_on_other
		if is_cross_dim:
			cross_dim_rules_by_name[target_pr.name] = (
				target_apply_on,
				target_items,
				frappe._dict(target_pr.as_dict(), uom=None),
			)

		for row_name, row_dict in {**edited_rows, **unpriced_rows}.items():
			if _get_row_field(row_dict, target_apply_on, item_cache) not in target_items:
				continue

			existing_idx = out_index_by_row_name.get(row_name)
			if existing_idx is not None and (
				not is_cross_dim
				or target_pr.name in get_applied_pricing_rules(out[existing_idx].get("pricing_rules"))
			):
				continue

			extra_for_row = [
				cand
				for fld, t_items, cand in cross_dim_rules_by_name.values()
				if _get_row_field(row_dict, fld, item_cache) in t_items
			]
			_evaluate_and_record(
				row_dict,
				row_name,
				idx=existing_idx,
				extra_pricing_rules=extra_for_row or None,
			)

		# Keep triggered free-item product rules active even if no target row exists in doc.items yet.
		if (
			is_actively_triggered
			and target_pr.price_or_product_discount == "Product"
			and not any(
				not r.get("is_free_item") and _get_row_field(r, target_apply_on, item_cache) in target_items
				for r in doc_items
			)
		):
			trigger_items = set(get_pricing_rule_items(target_pr) or [])
			trigger_field = frappe.scrub(target_pr.apply_on)
			for idx, item_data in enumerate(out):
				row_name = item_data.get("child_docname") or item_data.get("name")
				row_dict = unpriced_rows.get(row_name) or (item_list[idx] if idx < len(item_list) else {})
				if _get_row_field(
					row_dict, trigger_field, item_cache
				) in trigger_items and target_pr.name not in {
					f.get("pricing_rules") for f in (item_data.get("free_item_data") or [])
				}:
					get_product_discount_rule(
						target_pr,
						item_data,
						_build_row_pricing_args(header_args, effective_doc, row_dict, row_name, item_cache),
						effective_doc,
					)
					break

	# Keep all caller-requested rows in out[:initial_out_len], and return only changed sibling rows.
	if len(out) > initial_out_len:
		changed_siblings = []
		for row_data in out[initial_out_len:]:
			row_name = row_data.get("child_docname") or row_data.get("name")
			old_row = unpriced_rows.get(row_name)
			if old_row and not _has_pricing_changed(old_row, row_data, doc_items):
				continue
			if old_row:
				add_removed_free_item_rules(row_data, old_row.get("pricing_rules"))
			changed_siblings.append(row_data)
		del out[initial_out_len:]
		out.extend(changed_siblings)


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


def get_pricing_rule_for_item(
	args,
	doc=None,
	for_validate=False,
	*,
	exclude_other_trigger_rules=False,
	extra_pricing_rules=None,
	pricing_cache=None,
):
	from erpnext.accounts.doctype.pricing_rule.utils import (
		get_applied_pricing_rules,
		get_pricing_rule_items,
		get_product_discount_rule,
		is_other_item_rule,
	)

	if doc and not isinstance(doc, Document | _EffectivePricingDoc):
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

	update_args_for_pricing_rule(args)

	applied_rules = get_applied_pricing_rules(args.get("pricing_rules"))
	coupon_pricing_rule = (
		frappe.get_cached_value("Coupon Code", args.coupon_code, "pricing_rule")
		if args.get("coupon_code")
		else None
	)
	pricing_rules = select_pricing_rules(
		args,
		doc,
		for_validate,
		exclude_other_trigger_rules=exclude_other_trigger_rules,
		extra_pricing_rules=extra_pricing_rules,
		pricing_cache=pricing_cache,
	)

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

		for pricing_rule in pricing_rules:
			if not pricing_rule:
				continue

			if isinstance(pricing_rule, str):
				pricing_rule = frappe.get_cached_doc("Pricing Rule", pricing_rule)
				update_pricing_rule_uom(pricing_rule, args)
				fetch_other_item = is_other_item_rule(pricing_rule)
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

			item_details.validate_applied_rule = pricing_rule.get("validate_applied_rule", 0)
			item_details.price_or_product_discount = pricing_rule.get("price_or_product_discount")

			rules.append(get_pricing_rule_details(args, pricing_rule))

			if is_other_item_rule(pricing_rule):
				item_details.update(
					{
						"price_or_product_discount": pricing_rule.price_or_product_discount,
						"apply_rule_on": frappe.scrub(pricing_rule.apply_rule_on_other),
					}
				)

				if pricing_rule.apply_rule_on_other_items:
					item_details["apply_rule_on_other_items"] = json.dumps(
						pricing_rule.apply_rule_on_other_items
					)

			if not pricing_rule.validate_applied_rule:
				if pricing_rule.price_or_product_discount == "Price":
					price_rules.append(pricing_rule)
				else:
					get_product_discount_rule(pricing_rule, item_details, args, doc)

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

		if not item_details.get("has_margin"):
			item_details.margin_type = None
			item_details.margin_rate_or_amount = 0.0

		item_details.has_pricing_rule = 1

		item_details.pricing_rules = frappe.as_json([d.pricing_rule for d in rules])

	if removed_rate_rules and item_details.get("price_list_rate") is None:
		if any(
			frappe.get_cached_value("Pricing Rule", rule, "coupon_code_based") for rule in removed_rate_rules
		):
			frappe.throw(
				_(
					"Set an Item Price for item {0} before removing or replacing its Rate pricing rule."
				).format(args.item_code)
			)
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

	return item_details


def select_pricing_rules(
	args,
	doc,
	for_validate,
	*,
	exclude_other_trigger_rules=False,
	extra_pricing_rules=None,
	pricing_cache=None,
):
	from erpnext.accounts.doctype.pricing_rule.utils import get_applied_pricing_rules, get_pricing_rules

	if for_validate and args.get("pricing_rules") and is_row_unchanged_since_save(args, doc):
		return get_applied_pricing_rules(args.get("pricing_rules"))

	return get_pricing_rules(
		args,
		doc,
		exclude_other_trigger_rules=exclude_other_trigger_rules,
		extra_pricing_rules=extra_pricing_rules,
		pricing_cache=pricing_cache,
	)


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


def update_args_for_pricing_rule(args):
	if not (args.item_group and args.brand) and not args.get("_prefetched_item") and args.get("item_code"):
		item = frappe.get_cached_value("Item", args.item_code, ("item_group", "brand"))
		if not item:
			return

		args.item_group, args.brand = item

		if not args.item_group:
			frappe.throw(_("Item Group not mentioned in item master for item {0}").format(args.item_code))

	populate_pricing_party_fields(args)


def populate_pricing_party_fields(args):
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

	discount_rate = flt(item_details.get("price_list_rate", args.price_list_rate))
	if item_details.get("margin_type") == "Percentage":
		discount_rate *= 1 + flt(item_details.margin_rate_or_amount) / 100
	elif item_details.get("margin_type") == "Amount":
		discount_rate += flt(item_details.margin_rate_or_amount)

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
):
	item_details = frappe._dict(frappe.parse_json(item_details))
	validate_pricing_context(frappe._dict(doctype=item_details.parenttype, name=item_details.parent))

	return reset_pricing_rule_details(pricing_rules, item_details, item_code=item_code, rate=rate)


def reset_pricing_rule_details(pricing_rules, item_details, item_code=None, rate=None):
	from erpnext.accounts.doctype.pricing_rule.utils import (
		get_applied_pricing_rules,
		get_pricing_rule_items,
		is_other_item_rule,
	)

	for d in get_applied_pricing_rules(pricing_rules):
		if not d:
			continue
		try:
			pricing_rule = frappe.get_cached_doc("Pricing Rule", d)
		except frappe.DoesNotExistError:
			continue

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

		if is_other_item_rule(pricing_rule):
			items = get_pricing_rule_items(pricing_rule, other_items=True)
			item_details.apply_on = frappe.scrub(pricing_rule.apply_rule_on_other)
			item_details.applied_on_items = ",".join(items)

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
