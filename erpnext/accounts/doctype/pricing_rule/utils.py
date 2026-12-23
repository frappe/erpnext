# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# MIT License. See license.txt

# For license information, please see license.txt


import copy
import json
from collections import defaultdict

import frappe
from frappe import _, bold
from frappe.query_builder.functions import Sum
from frappe.utils import cint, flt, fmt_money, get_link_to_form, getdate, today
from frappe.utils.caching import request_cache
from frappe.utils.nestedset import get_descendants_of

from erpnext.setup.doctype.item_group.item_group import get_child_item_groups
from erpnext.stock.doctype.warehouse.warehouse import get_child_warehouses
from erpnext.stock.get_item_details import get_conversion_factor


class MultiplePricingRuleConflict(frappe.ValidationError):
	pass


apply_on_table = {"Item Code": "items", "Item Group": "item_groups", "Brand": "brands"}

CUMULATIVE_APPLICABLE_FOR_FIELDS = {
	"Customer": "customer",
	"Customer Group": "customer_group",
	"Territory": "territory",
	"Sales Partner": "sales_partner",
	"Campaign": "utm_campaign",
	"Supplier": "supplier",
	"Supplier Group": "supplier_group",
}


def has_enabled_pricing_rules(transaction_type):
	if transaction_type not in ("buying", "selling"):
		return bool(frappe.db.count("Pricing Rule", cache=True))

	cache = frappe.db.value_cache["Pricing Rule"]
	cache_key = ("has_enabled_pricing_rules", transaction_type)
	if cache_key not in cache:
		cache[cache_key] = bool(frappe.db.exists("Pricing Rule", {"disable": 0, transaction_type: 1}))

	return cache[cache_key]


def get_pricing_rules(args, doc=None, *, batch=None):
	pricing_rules = []
	values = {}

	if not has_enabled_pricing_rules(args.transaction_type):
		return

	coupon_pricing_rule = (
		frappe.get_cached_value("Coupon Code", args.coupon_code, "pricing_rule")
		if args.get("coupon_code")
		else None
	)
	applied_rules = set(get_applied_pricing_rules(args.get("pricing_rules"))) if batch is not None else set()
	for apply_on in apply_on_table:
		matches = (
			_get_pricing_rules(apply_on, args, values)
			if batch is None
			else batch.candidates[args.child_docname].get(apply_on, ())
		)
		if batch is not None:
			matches = (
				rule
				for rule in matches
				if can_price_sibling(rule, args)
				and (rule.name in applied_rules or not batch.withholds_gift(rule))
			)
		candidates = [
			copy.copy(rule) if batch is not None else rule
			for rule in matches
			if not rule.coupon_code_based or rule.name == coupon_pricing_rule
		]
		pricing_rules.extend(filter_pricing_rule_based_on_condition(candidates, doc))
		if pricing_rules and pricing_rules[0].has_priority:
			continue

		if pricing_rules and not apply_multiple_pricing_rules(pricing_rules):
			break

	rules = []

	if not pricing_rules:
		return []

	if apply_multiple_pricing_rules(pricing_rules):
		pricing_rules = sorted_by_priority(pricing_rules, args, doc, batch=batch)
		for pricing_rule in pricing_rules:
			if isinstance(pricing_rule, list):
				rules.extend(pricing_rule)
			else:
				rules.append(pricing_rule)
	else:
		pricing_rule = filter_pricing_rules(args, pricing_rules, doc, batch=batch)
		if pricing_rule:
			rules.append(pricing_rule)

	return rules


def can_price_sibling(rule, args):
	if rule.price_or_product_discount != "Price" or not rule.apply_rule_on_other:
		return True
	target = args.get(frappe.scrub(rule.apply_rule_on_other))
	return bool(target and target in get_pricing_rule_items(rule, other_items=True))


def sorted_by_priority(pricing_rules, args, doc=None, *, batch=None):
	# If more than one pricing rules, then sort by priority
	pricing_rules_list = []
	pricing_rule_dict = {}

	for pricing_rule in pricing_rules:
		pricing_rule = filter_pricing_rules(args, pricing_rule, doc, batch=batch)
		if pricing_rule:
			if not pricing_rule.get("priority"):
				pricing_rule["priority"] = 1

			if pricing_rule.get("apply_multiple_pricing_rules"):
				pricing_rule_dict.setdefault(cint(pricing_rule.get("priority")), []).append(pricing_rule)

	for key in sorted(pricing_rule_dict):
		pricing_rules_list.extend(pricing_rule_dict.get(key))

	return pricing_rules_list


def filter_pricing_rule_based_on_condition(pricing_rules, doc=None):
	filtered_pricing_rules = []
	if doc:
		for pricing_rule in pricing_rules:
			if pricing_rule.condition:
				try:
					if frappe.safe_eval(pricing_rule.condition, None, doc.as_dict()):
						filtered_pricing_rules.append(pricing_rule)
				except Exception:
					frappe.log_error(
						title=f"Pricing Rule condition failed to evaluate: {pricing_rule.name}",
						reference_doctype="Pricing Rule",
						reference_name=pricing_rule.name,
					)
			else:
				filtered_pricing_rules.append(pricing_rule)
	else:
		filtered_pricing_rules = pricing_rules

	return filtered_pricing_rules


class PricingRuleBatch:
	def __init__(self, doc, items):
		self.candidates = get_pricing_rule_candidates_for_items(items)
		self.unreadable_gift_items = set()
		self.mixed_totals = {}
		self.shared_total_fields = set()
		paid_rows = [row for row in doc.items if not row.is_free_item]
		rows = {row.name: row for row in paid_rows}
		# Incomplete rows use the current item's values as fallbacks in the totals.
		if (
			len(rows) == len(paid_rows)
			and all(row.stock_qty and row.price_list_rate for row in paid_rows)
			and all(
				item.child_docname in rows
				and item.qty is not None
				and item.price_list_rate is not None
				and item.qty * item.price_list_rate
				== flt(rows[item.child_docname].qty) * flt(rows[item.child_docname].price_list_rate)
				for item in items
			)
		):
			self.shared_total_fields = {
				field
				for field in ("item_code", "item_group", "brand")
				if all(row.get(field) for row in paid_rows)
			}

	def withholds_gift(self, rule):
		return (
			rule.free_item in self.unreadable_gift_items
			and rule.price_or_product_discount == "Product"
			and not rule.same_item
			and not rule.validate_applied_rule
		)

	def get_mixed_totals(self, doc, rule, args):
		if frappe.scrub(rule.apply_on) not in self.shared_total_fields:
			return get_qty_and_rate_for_mixed_conditions(doc, rule, args)
		if rule.name not in self.mixed_totals:
			self.mixed_totals[rule.name] = get_qty_and_rate_for_mixed_conditions(doc, rule, args)
		return self.mixed_totals[rule.name]


def get_pricing_rule_candidates_for_items(items):
	"""Fetch candidates for rows in the same transaction, retaining rule order for each row."""
	candidates = {item.child_docname: defaultdict(list) for item in items}
	by_context = defaultdict(list)
	for item in items:
		by_context[item.doctype, item.warehouse, item.uom].append(item)

	for rows in by_context.values():
		by_group = defaultdict(list)
		for row in rows:
			if row.item_group:
				by_group[row.item_group].append(row)
		for group_rows in by_group.values():
			matches = _get_pricing_rules("Item Group", group_rows[0], {})
			for row in group_rows:
				candidates[row.child_docname]["Item Group"] = matches

		for apply_on, field in (("Item Code", "item_code"), ("Brand", "brand")):
			by_value, by_variant = defaultdict(set), defaultdict(set)
			for row in rows:
				if row.get(field):
					by_value[row.get(field)].add(row.child_docname)
				if apply_on == "Item Code" and row.variant_of:
					by_variant[row.variant_of].add(row.child_docname)
			if not by_value:
				continue

			other_field = f"other_{field}"
			matches = _get_pricing_rules(
				apply_on, rows[0], {}, item_values=tuple(by_value), variant_values=tuple(by_variant)
			)
			for rule in matches:
				value = rule.get(field)
				names = by_variant[value].copy()
				if apply_on == "Brand" or not rows[0].uom or not rule.uom or rule.uom == rows[0].uom:
					names.update(by_value[value])
				if rule.apply_rule_on_other is not None:
					names.update(by_value[rule.get(other_field)])
				for name in names:
					candidates[name][apply_on].append(rule)
	return candidates


def _get_pricing_rules(apply_on, args, values, *, item_values=(), variant_values=()):
	apply_on_field = frappe.scrub(apply_on)

	if not item_values and not args.get(apply_on_field):
		return []

	# interpolated into the query below as a column name
	if args.transaction_type not in ("buying", "selling"):
		frappe.throw(_("Invalid Transaction Type"))

	child_doc = f"`tabPricing Rule {apply_on}`"

	conditions = item_variant_condition = item_conditions = ""
	values[apply_on_field] = item_values or args.get(apply_on_field)
	operator = "in" if item_values else "="
	if apply_on_field in ["item_code", "brand"]:
		item_conditions = f"{child_doc}.{apply_on_field} {operator} %({apply_on_field})s"

		if apply_on_field == "item_code":
			if args.get("uom", None):
				item_conditions += (
					" and ({child_doc}.uom={item_uom} or COALESCE({child_doc}.uom, '')='')".format(
						child_doc=child_doc, item_uom=frappe.db.escape(args.get("uom"))
					)
				)
			if not item_values and "variant_of" not in args:
				args.variant_of = frappe.get_cached_value("Item", args.item_code, "variant_of")

			variant_of = variant_values if item_values else args.variant_of
			if variant_of:
				item_variant_condition = f" or {child_doc}.item_code {operator} %(variant_of)s "
				values["variant_of"] = variant_of
	elif apply_on_field == "item_group":
		item_conditions = _get_tree_conditions(args, "Item Group", child_doc, False)
		if args.get("uom", None):
			item_conditions += " and ({child_doc}.uom={item_uom} or COALESCE({child_doc}.uom, '')='')".format(
				child_doc=child_doc, item_uom=frappe.db.escape(args.get("uom"))
			)

	conditions += get_other_conditions(conditions, values, args)
	warehouse_conditions = _get_tree_conditions(args, "Warehouse", "`tabPricing Rule`")
	if warehouse_conditions:
		warehouse_conditions = f" and {warehouse_conditions}"

	if not args.price_list:
		args.price_list = None

	conditions += " and coalesce(`tabPricing Rule`.for_price_list, '') in (%(price_list)s, '')"
	values["price_list"] = args.get("price_list")

	pricing_rules = (
		# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- transaction_type is validated; values use placeholders or are escaped
		frappe.db.sql(
			"""select `tabPricing Rule`.*,
			{child_doc}.{apply_on_field}, {child_doc}.uom
		from `tabPricing Rule`, {child_doc}
		where ({item_conditions} or (`tabPricing Rule`.apply_rule_on_other is not null
			and `tabPricing Rule`.{apply_on_other_field} {operator} %({apply_on_field})s) {item_variant_condition})
			and {child_doc}.parent = `tabPricing Rule`.name
			and `tabPricing Rule`.disable = 0 and
			`tabPricing Rule`.{transaction_type} = 1 {warehouse_cond} {conditions}
		order by coalesce(`tabPricing Rule`.priority, '') desc,
			`tabPricing Rule`.name desc""".format(
				child_doc=child_doc,
				apply_on_field=apply_on_field,
				operator=operator,
				item_conditions=item_conditions,
				item_variant_condition=item_variant_condition,
				transaction_type=args.transaction_type,
				warehouse_cond=warehouse_conditions,
				apply_on_other_field=f"other_{apply_on_field}",
				conditions=conditions,
			),
			values,
			as_dict=1,
		)
		or []
	)

	return pricing_rules


def apply_multiple_pricing_rules(pricing_rules):
	for d in pricing_rules:
		if not d.apply_multiple_pricing_rules:
			return False

	return True


def _get_tree_conditions(args, parenttype, table, allow_blank=True):
	field = frappe.scrub(parenttype)
	condition = ""
	if args.get(field):
		if not frappe.flags.tree_conditions:
			frappe.flags.tree_conditions = {}
		key = (parenttype, args.get(field))
		if key in frappe.flags.tree_conditions:
			return frappe.flags.tree_conditions[key]

		try:
			lft, rgt = frappe.db.get_value(parenttype, args.get(field), ["lft", "rgt"])
		except TypeError:
			frappe.throw(_("Invalid {0}").format(args.get(field)))

		parent_groups = frappe.get_all(
			parenttype, filters={"lft": ["<=", lft], "rgt": [">=", rgt]}, pluck="name"
		)

		if parenttype in ["Customer Group", "Item Group", "Territory"]:
			parent_field = f"parent_{frappe.scrub(parenttype)}"
			root_name = frappe.db.get_list(
				parenttype,
				{"is_group": 1, parent_field: ("is", "not set")},
				"name",
				as_list=1,
				ignore_permissions=True,
			)

			if root_name and root_name[0][0]:
				parent_groups.append(root_name[0][0])

		if parent_groups:
			if allow_blank:
				parent_groups.append("")
			condition = "coalesce({table}.{field}, '') in ({parent_groups})".format(
				table=table, field=field, parent_groups=", ".join(frappe.db.escape(d) for d in parent_groups)
			)

			frappe.flags.tree_conditions[key] = condition

	elif allow_blank:
		condition = f"coalesce({table}.{field}, '') = ''"

	return condition


def get_other_conditions(conditions, values, args):
	for field in ["company", "customer", "supplier", "campaign", "sales_partner"]:
		value = args.get(field)
		if field == "campaign":
			# transactions carry the campaign in utm_campaign
			value = value or args.get("utm_campaign")

		if value:
			conditions += f" and coalesce(`tabPricing Rule`.{field}, '') in (%({field})s, '')"
			values[field] = value
		else:
			conditions += f" and coalesce(`tabPricing Rule`.{field}, '') = ''"

	for parenttype in ["Customer Group", "Territory", "Supplier Group"]:
		group_condition = _get_tree_conditions(args, parenttype, "`tabPricing Rule`")
		if group_condition:
			conditions += " and " + group_condition

	date = (
		args.get("transaction_date")
		or args.get("posting_date")
		or frappe.get_value(args.get("doctype"), args.get("name"), "posting_date", ignore=True)
	)
	if date:
		conditions += """ and %(transaction_date)s between coalesce(`tabPricing Rule`.valid_from, '2000-01-01')
			and coalesce(`tabPricing Rule`.valid_upto, '2500-12-31')"""
		values["transaction_date"] = date

	if args.get("doctype") in [
		"Quotation",
		"Quotation Item",
		"Sales Order",
		"Sales Order Item",
		"Delivery Note",
		"Delivery Note Item",
		"Sales Invoice",
		"Sales Invoice Item",
		"POS Invoice",
		"POS Invoice Item",
	]:
		conditions += """ and coalesce(`tabPricing Rule`.selling, 0) = 1"""
	else:
		conditions += """ and coalesce(`tabPricing Rule`.buying, 0) = 1"""

	return conditions


def filter_pricing_rules(args, pricing_rules, doc=None, *, batch=None):
	if not isinstance(pricing_rules, list):
		pricing_rules = [pricing_rules]

	original_pricing_rule = copy.copy(pricing_rules)

	# filter for qty
	if pricing_rules:
		stock_qty = flt(args.get("stock_qty"))
		amount = flt(args.get("price_list_rate")) * flt(args.get("qty"))

		pr_doc = frappe.get_cached_doc("Pricing Rule", pricing_rules[0].name)

		if pricing_rules[0].mixed_conditions and doc:
			stock_qty, amount, items = (
				batch.get_mixed_totals(doc, pr_doc, args)
				if batch is not None
				else get_qty_and_rate_for_mixed_conditions(doc, pr_doc, args)
			)
			for pricing_rule_args in pricing_rules:
				pricing_rule_args.apply_rule_on_other_items = items

		elif pricing_rules[0].is_cumulative:
			cumulative_qty, cumulative_amount = get_cumulative_qty_and_amount_for_row(pr_doc, args, doc)
			stock_qty += cumulative_qty
			amount += cumulative_amount

		if pricing_rules[0].apply_rule_on_other and not pricing_rules[0].mixed_conditions and doc:
			pricing_rules = get_qty_and_rate_for_other_item(doc, pr_doc, pricing_rules, args) or []
		else:
			pricing_rules = filter_pricing_rules_for_qty_amount(stock_qty, amount, pricing_rules, args)

		if not pricing_rules:
			for d in original_pricing_rule:
				if not d.threshold_percentage:
					continue

				msg = validate_quantity_and_amount_for_suggestion(
					d, stock_qty, amount, args.get("item_code"), args.get("transaction_type")
				)

				if msg:
					return {"suggestion": msg, "item_code": args.get("item_code")}

		# add variant_of property in pricing rule
		for p in pricing_rules:
			if p.item_code and args.variant_of:
				p.variant_of = args.variant_of
			else:
				p.variant_of = None

	if len(pricing_rules) > 1:
		filtered_rules = list(filter(lambda x: x.currency == args.get("currency"), pricing_rules))
		if filtered_rules:
			pricing_rules = filtered_rules

	# find pricing rule with highest priority
	if pricing_rules:
		max_priority = max(cint(p.priority) for p in pricing_rules)
		if max_priority:
			pricing_rules = list(filter(lambda x: cint(x.priority) == max_priority, pricing_rules))

	if pricing_rules and not isinstance(pricing_rules, list):
		pricing_rules = list(pricing_rules)

	if len(pricing_rules) > 1:
		rate_or_discount = list(set(d.rate_or_discount for d in pricing_rules))
		if len(rate_or_discount) == 1 and rate_or_discount[0] == "Discount Percentage":
			pricing_rules = (
				list(filter(lambda x: x.for_price_list == args.price_list, pricing_rules)) or pricing_rules
			)

	if len(pricing_rules) > 1 and not args.for_shopping_cart:
		message = _(
			"Multiple Price Rules exist with same criteria, please resolve conflict by assigning priority. Price Rules: {0}"
		).format("\n".join(d.name for d in pricing_rules))
		if batch is not None:
			# The sibling repricer reports this conflict as a warning.
			raise MultiplePricingRuleConflict(message)
		frappe.throw(message, MultiplePricingRuleConflict)
	elif pricing_rules:
		return pricing_rules[0]


def validate_quantity_and_amount_for_suggestion(args, qty, amount, item_code, transaction_type):
	fieldname, msg = "", ""
	type_of_transaction = "purchase" if transaction_type == "buying" else "sale"

	for field, value in {"min_qty": qty, "min_amt": amount}.items():
		if (
			args.get(field)
			and value < args.get(field)
			and (args.get(field) - cint(args.get(field) * args.threshold_percentage * 0.01)) <= value
		):
			fieldname = field

	for field, value in {"max_qty": qty, "max_amt": amount}.items():
		if (
			args.get(field)
			and value > args.get(field)
			and (args.get(field) + cint(args.get(field) * args.threshold_percentage * 0.01)) >= value
		):
			fieldname = field

	if fieldname:
		msg = _(
			"If you {0} {1} quantities of the item {2}, the scheme {3} will be applied on the item."
		).format(type_of_transaction, args.get(fieldname), bold(item_code), bold(args.title))

		if fieldname in ["min_amt", "max_amt"]:
			msg = _("If you {0} {1} worth item {2}, the scheme {3} will be applied on the item.").format(
				type_of_transaction,
				fmt_money(args.get(fieldname), currency=args.get("currency")),
				bold(item_code),
				bold(args.title),
			)

		frappe.msgprint(msg)

	return msg


def filter_pricing_rules_for_qty_amount(qty, rate, pricing_rules, args=None):
	rules = []
	# strip float noise only: Float and Currency columns hold 9 decimals, so no stored value is cut
	precision = 9
	qty = flt(qty, precision)
	rate = flt(rate, precision)

	for rule in pricing_rules:
		status = False
		conversion_factor = 1

		if rule.get("uom"):
			conversion_factor = get_conversion_factor(rule.item_code, rule.uom).get("conversion_factor", 1)

		if qty >= flt(flt(rule.min_qty) * conversion_factor, precision) and (
			qty <= flt(rule.max_qty * conversion_factor, precision) if rule.max_qty else True
		):
			status = True

		# if user has created item price against the transaction UOM
		if args and rule.get("uom") == args.get("uom"):
			conversion_factor = 1.0

		if status and (
			rate >= flt(flt(rule.min_amt) * conversion_factor, precision)
			and (rate <= flt(rule.max_amt * conversion_factor, precision) if rule.max_amt else True)
		):
			status = True
		else:
			status = False

		if status:
			rules.append(rule)

	return rules


def if_all_rules_same(pricing_rules, fields):
	all_rules_same = True
	val = [pricing_rules[0].get(k) for k in fields]
	for p in pricing_rules[1:]:
		if val != [p.get(k) for k in fields]:
			all_rules_same = False
			break

	return all_rules_same


def apply_internal_priority(pricing_rules, field_set, args):
	filtered_rules = []
	for field in field_set:
		if args.get(field):
			# filter function always returns a filter object even if empty
			# list conversion is necessary to check for an empty result
			filtered_rules = list(filter(lambda x: x.get(field) == args.get(field), pricing_rules))
			if filtered_rules:
				break

	return filtered_rules or pricing_rules


def get_qty_and_rate_for_mixed_conditions(doc, pr_doc, args):
	sum_qty, sum_amt = [0, 0]
	items = get_pricing_rule_items(pr_doc) or []
	apply_on = frappe.scrub(pr_doc.get("apply_on"))

	if items and doc.get("items"):
		for row in doc.get("items"):
			if row.get("is_free_item") or (row.get(apply_on) or args.get(apply_on)) not in items:
				continue

			if pr_doc.mixed_conditions:
				amt = args.get("qty") * args.get("price_list_rate")
				if not is_row_being_priced(row, args):
					amt = flt(row.get("qty")) * flt(row.get("price_list_rate") or args.get("rate"))

				sum_qty += flt(row.get("stock_qty")) or flt(args.get("stock_qty")) or flt(args.get("qty"))
				sum_amt += amt

		if pr_doc.is_cumulative:
			data = get_qty_amount_data_for_cumulative(pr_doc, doc, items)

			if data and data[0]:
				sum_qty += data[0]
				sum_amt += data[1]

	return sum_qty, sum_amt, items


def is_row_being_priced(row, args):
	if args.get("child_docname"):
		return row.get("name") == args.get("child_docname")

	return row.get("item_code") == args.get("item_code")


def get_qty_and_rate_for_other_item(doc, pr_doc, pricing_rules, row_item):
	other_items = get_pricing_rule_items(pr_doc, other_items=True)
	pricing_rule_apply_on = apply_on_table.get(pr_doc.get("apply_on"))
	apply_on = frappe.scrub(pr_doc.get("apply_on"))

	items = []
	for d in pr_doc.get(pricing_rule_apply_on):
		if apply_on == "item_group":
			items.extend(get_child_item_groups(d.get(apply_on)))
		else:
			items.append(d.get(apply_on))

	for row in doc.items:
		if row.get(apply_on) in items:
			if not row.get("qty"):
				continue

			stock_qty = row.get("qty") * (row.get("conversion_factor") or 1.0)
			amount = stock_qty * (flt(row.get("price_list_rate")) or flt(row.get("rate")))
			pricing_rules = filter_pricing_rules_for_qty_amount(stock_qty, amount, pricing_rules, row)

			if pricing_rules and pricing_rules[0]:
				pricing_rules[0].apply_rule_on_other_items = other_items
				return pricing_rules


def get_qty_amount_data_for_cumulative(pr_doc, doc, items=None):
	totals = get_cumulative_totals(pr_doc, doc, items).values()
	return [sum(d[0] for d in totals), sum(d[1] for d in totals)]


def get_cumulative_qty_and_amount_for_row(pr_doc, args, doc=None):
	apply_on = frappe.scrub(pr_doc.get("apply_on"))
	value = args.get(apply_on)
	if not value:
		return (0, 0)

	rows = doc.get("items") if doc else None
	values = {value, *(row.get(apply_on) for row in rows or [] if row.get(apply_on))}
	return get_cumulative_totals(pr_doc, args, values).get(value, (0, 0))


def get_cumulative_totals(pr_doc, doc, items=None):
	return get_cumulative_qty_and_amount(
		pr_doc.name,
		doc.get("parenttype") or doc.doctype,
		doc.get("company"),
		tuple(sorted(set(items or []))),
		doc.get("name"),
		str(doc.get("modified")),
	)


@request_cache
def get_cumulative_qty_and_amount(pricing_rule, doctype, company, items, transaction, transaction_modified):
	pr_doc = frappe.get_cached_doc("Pricing Rule", pricing_rule)
	parent = frappe.qb.DocType(doctype)
	child = frappe.qb.DocType(f"{doctype} Item")
	apply_on = child[frappe.scrub(pr_doc.get("apply_on"))]
	date_field = (
		"transaction_date" if frappe.get_meta(doctype).has_field("transaction_date") else "posting_date"
	)

	query = (
		frappe.qb.from_(child)
		.inner_join(parent)
		.on(child.parent == parent.name)
		.select(apply_on, Sum(child.stock_qty), Sum(child.amount))
		.where(parent.docstatus == 1)
		.where(parent[date_field][pr_doc.valid_from : pr_doc.valid_upto])
		.groupby(apply_on)
	)

	if company:
		query = query.where(parent.company == company)

	if pr_doc.warehouse:
		query = query.where(child.warehouse.isin(get_child_warehouses(pr_doc.warehouse)))

	if items:
		query = query.where(apply_on.isin(items))

	query = filter_cumulative_query_by_applicable_for(query, parent, pr_doc, doctype)
	return {value: (flt(qty), flt(amount)) for value, qty, amount in query.run()}


def filter_cumulative_query_by_applicable_for(query, parent, pr_doc, doctype):
	if not pr_doc.applicable_for:
		return query

	fieldname = CUMULATIVE_APPLICABLE_FOR_FIELDS[pr_doc.applicable_for]
	if doctype == "Quotation" and fieldname == "customer":
		fieldname = "party_name"

	if not frappe.get_meta(doctype).has_field(fieldname):
		return query

	values = get_applicable_for_values(pr_doc.applicable_for, pr_doc.get(frappe.scrub(pr_doc.applicable_for)))
	return query.where(parent[fieldname].isin(values))


@request_cache
def get_applicable_for_values(applicable_for, value):
	if applicable_for in ("Customer Group", "Territory", "Supplier Group", "Item Group"):
		return [value, *get_descendants_of(applicable_for, value, ignore_permissions=True)]

	return [value]


def apply_pricing_rule_on_transaction(doc):
	conditions = "apply_on = 'Transaction'"

	values = {"price_list": doc.get("selling_price_list") or doc.get("buying_price_list") or ""}
	conditions = get_other_conditions(conditions, values, doc)
	conditions += " and coalesce(`tabPricing Rule`.for_price_list, '') in (%(price_list)s, '')"

	# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- transaction_type is validated; values use placeholders or are escaped
	pricing_rules = frappe.db.sql(
		f""" Select `tabPricing Rule`.* from `tabPricing Rule`
		where  {conditions} and `tabPricing Rule`.disable = 0
	""",
		values,
		as_dict=1,
	)

	grand_total = doc.get("grand_total")
	previously_applied_rules = get_transaction_pricing_rules(doc)
	has_rule_discount = bool(previously_applied_rules) and not is_transaction_discount_changed(doc)
	applied_rules = []

	if pricing_rules:
		pricing_rules = filter_pricing_rules_for_qty_amount(doc.total_qty, doc.total, pricing_rules)
		pricing_rules = filter_pricing_rule_based_on_condition(pricing_rules, doc)

	remove_free_item(doc, {d.name for d in pricing_rules})

	for d in pricing_rules:
		if d.price_or_product_discount == "Price":
			if d.coupon_code_based and not is_coupon_of_pricing_rule(doc, d.name):
				continue

			coupon_rule_applied = False
			fields_set = set()

			for field in ["additional_discount_percentage", "discount_amount"]:
				pr_field = "discount_percentage" if field == "additional_discount_percentage" else field

				if not d.get(pr_field):
					continue

				if (
					d.validate_applied_rule
					and doc.get(field) is not None
					and doc.get(field) < d.get(pr_field)
				):
					frappe.msgprint(_("User has not applied rule on the invoice {0}").format(doc.name))
				else:
					if d.apply_discount_on:
						doc.set("apply_discount_on", d.apply_discount_on)
					doc.set(field, d.get(pr_field))
					fields_set.add(field)
					applied_rules.append(d.name)

					if d.coupon_code_based:
						coupon_rule_applied = True
						break

			if has_rule_discount and fields_set:
				# clear the discount set by the previously applied rule which this rule does not set
				for field in {"additional_discount_percentage", "discount_amount"} - fields_set:
					doc.set(field, 0)

			doc.calculate_taxes_and_totals()

			if coupon_rule_applied:
				break
		elif d.price_or_product_discount == "Product":
			item_details = frappe._dict({"parenttype": doc.doctype, "free_item_data": []})
			get_product_discount_rule(d, item_details, doc=doc)
			apply_pricing_rule_for_free_items(doc, item_details.free_item_data)
			doc.set_missing_values()
			doc.calculate_taxes_and_totals()

	if has_rule_discount and not applied_rules:
		remove_transaction_discount(doc, previously_applied_rules)

	set_transaction_pricing_rules(doc, applied_rules)

	if flt(doc.get("grand_total")) != flt(grand_total):
		# payment schedule is validated before pricing rules are applied, so it has to be reset as per the new total
		from erpnext.accounts.services.payment_schedule import PaymentScheduleService

		PaymentScheduleService(doc).validate_all_documents_schedule()


def is_coupon_of_pricing_rule(doc, pricing_rule):
	coupon_code = doc.get("coupon_code")
	return (
		bool(coupon_code) and frappe.db.get_value("Coupon Code", coupon_code, "pricing_rule") == pricing_rule
	)


def get_transaction_pricing_rules(doc):
	"""Transaction level pricing rules are tracked as rows without an item in the pricing rules table"""
	rows = list(doc.get("pricing_rules") or [])
	if doc_before_save := doc.get_doc_before_save():
		rows += doc_before_save.get("pricing_rules") or []

	pricing_rules = {
		d.pricing_rule for d in rows if d.pricing_rule and not d.item_code and not d.child_docname
	}
	if (
		pricing_rules
		or not doc_before_save
		or not doc_before_save.get("coupon_code")
		or doc_before_save.coupon_code == doc.get("coupon_code")
		or doc_before_save.ignore_pricing_rule
	):
		return pricing_rules

	# Older documents did not track transaction rules. Check the saved coupon before removing its discount.
	values = {"pricing_rule": frappe.db.get_value("Coupon Code", doc_before_save.coupon_code, "pricing_rule")}
	conditions = get_other_conditions(
		"name = %(pricing_rule)s and apply_on = 'Transaction' and price_or_product_discount = 'Price'"
		" and coupon_code_based = 1 and disable = 0",
		values,
		doc_before_save,
	)
	# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- transaction_type is validated; values use placeholders or are escaped
	coupon_rules = frappe.db.sql(f"select * from `tabPricing Rule` where {conditions}", values, as_dict=True)
	coupon_rules = filter_pricing_rules_for_qty_amount(
		doc_before_save.total_qty, doc_before_save.total, coupon_rules
	)
	for rule in filter_pricing_rule_based_on_condition(coupon_rules, doc_before_save):
		field = "additional_discount_percentage" if rule.discount_percentage else "discount_amount"
		discount = rule.discount_percentage or rule.discount_amount
		if (
			discount
			and doc_before_save.apply_discount_on == rule.apply_discount_on
			and doc_before_save.get(field) == flt(discount, doc_before_save.precision(field))
		):
			pricing_rules.add(rule.name)

	return pricing_rules


def set_transaction_pricing_rules(doc, applied_rules):
	if not doc.meta.has_field("pricing_rules"):
		return

	doc.set(
		"pricing_rules",
		[d for d in doc.get("pricing_rules") if d.item_code or d.child_docname],
	)

	for pricing_rule in dict.fromkeys(applied_rules):
		doc.append("pricing_rules", {"pricing_rule": pricing_rule, "rule_applied": 1})


def is_transaction_discount_changed(doc):
	"""Check if the user has changed the discount in this save"""
	doc_before_save = doc.get_doc_before_save()
	if not doc_before_save:
		return False

	if flt(doc.additional_discount_percentage) != flt(doc_before_save.additional_discount_percentage):
		return True

	return not doc.additional_discount_percentage and flt(doc.discount_amount) != flt(
		doc_before_save.discount_amount
	)


def remove_transaction_discount(doc, pricing_rules):
	"""Reset the discount set by a transaction level pricing rule which is no longer applicable"""
	if not flt(doc.additional_discount_percentage) and not flt(doc.discount_amount):
		return

	doc.additional_discount_percentage = 0
	doc.discount_amount = 0
	doc.calculate_taxes_and_totals()

	frappe.msgprint(
		_("Additional Discount has been removed as Pricing Rule {0} is no longer applicable").format(
			", ".join(get_link_to_form("Pricing Rule", d) for d in sorted(pricing_rules))
		),
		title=_("Discount Removed"),
		indicator="orange",
	)


def remove_free_item(doc, matched_rules):
	free_item_rules = {d.pricing_rules for d in doc.items if d.is_free_item and d.pricing_rules}
	if not free_item_rules - matched_rules:
		return

	pricing_rule = frappe.qb.DocType("Pricing Rule")
	transaction_rules = set(
		frappe.qb.from_(pricing_rule)
		.select(pricing_rule.name)
		.where(pricing_rule.name.isin(list(free_item_rules - matched_rules)))
		.where(pricing_rule.apply_on == "Transaction")
		.run(pluck=True)
	)

	for d in list(doc.items):
		if d.is_free_item and d.pricing_rules in transaction_rules:
			doc.remove(d)


def get_applied_pricing_rules(pricing_rules):
	if pricing_rules:
		if pricing_rules.startswith("["):
			return frappe.parse_json(pricing_rules)
		else:
			return pricing_rules.split(",")

	return []


def get_product_discount_rule(pricing_rule, item_details, args=None, doc=None):
	free_item = pricing_rule.free_item
	if pricing_rule.same_item and pricing_rule.get("apply_on") != "Transaction":
		free_item = item_details.item_code or args.item_code

	if not free_item:
		frappe.throw(
			_("Free item not set in the pricing rule {0}").format(
				get_link_to_form("Pricing Rule", pricing_rule.name)
			)
		)

	qty = pricing_rule.free_qty or 1
	if pricing_rule.is_recursive and pricing_rule.get("apply_on") != "Transaction":
		transaction_qty = sum(
			[
				flt(row.qty)
				for row in doc.items
				if not row.is_free_item
				and row.item_code == args.item_code
				and row.pricing_rules == args.pricing_rules
			]
		)
		transaction_qty = transaction_qty - pricing_rule.apply_recursion_over
		if transaction_qty and transaction_qty > 0:
			free_qty = qty
			qty = flt(transaction_qty) * free_qty / pricing_rule.recurse_for
			if pricing_rule.round_free_qty:
				qty = (flt(transaction_qty) // pricing_rule.recurse_for) * free_qty

			recursion_over = flt(pricing_rule.apply_recursion_over)
			if recursion_over and recursion_over == flt(pricing_rule.min_qty):
				qty += free_qty

	if not qty:
		return

	free_item_data_args = {
		"item_code": free_item,
		"qty": qty,
		"pricing_rules": pricing_rule.name,
		"rate": pricing_rule.free_item_rate or 0,
		"price_list_rate": pricing_rule.free_item_rate or 0,
		"is_free_item": 1,
	}

	item_data = frappe.get_cached_value(
		"Item", free_item, ["item_name", "description", "stock_uom"], as_dict=1
	)

	free_item_data_args.update(item_data)
	free_item_data_args["uom"] = pricing_rule.free_item_uom or item_data.stock_uom
	free_item_data_args["conversion_factor"] = get_conversion_factor(
		free_item, free_item_data_args["uom"]
	).get("conversion_factor", 1)

	if item_details.get("parenttype") == "Purchase Order":
		free_item_data_args["schedule_date"] = doc.schedule_date if doc else today()

	if item_details.get("parenttype") == "Sales Order":
		free_item_data_args["delivery_date"] = doc.delivery_date if doc else today()

	item_details.free_item_data.append(free_item_data_args)


def apply_pricing_rule_for_free_items(doc, pricing_rule_args):
	if pricing_rule_args:
		args = {(d["item_code"], d["pricing_rules"]): d for d in pricing_rule_args}

		for item in doc.items:
			if not item.is_free_item:
				continue

			free_item_data = args.get((item.item_code, item.pricing_rules))
			if free_item_data:
				free_item_data.pop("item_name")
				free_item_data.pop("description")
				item.update(free_item_data)
				args.pop((item.item_code, item.pricing_rules))

		for free_item in args.values():
			if doc.is_new() or not frappe.get_value(
				"Pricing Rule", free_item["pricing_rules"], "dont_enforce_free_item_qty"
			):
				doc.append("items", free_item)


def get_pricing_rule_items(pr_doc, other_items=False) -> list:
	apply_on_data = []
	apply_on = frappe.scrub(pr_doc.get("apply_on"))

	pricing_rule_apply_on = apply_on_table.get(pr_doc.get("apply_on"))

	if pr_doc.apply_rule_on_other and other_items:
		apply_on = frappe.scrub(pr_doc.apply_rule_on_other)
		apply_on_data.append(pr_doc.get("other_" + apply_on))
	else:
		for d in pr_doc.get(pricing_rule_apply_on):
			if apply_on == "item_group":
				apply_on_data.extend(get_applicable_for_values("Item Group", d.get(apply_on)))
			else:
				apply_on_data.append(d.get(apply_on))

	return list(set(apply_on_data))


def validate_coupon_code(coupon_name, customer=None):
	coupon = frappe.get_doc("Coupon Code", coupon_name)
	if coupon.coupon_type == "Gift Card" and coupon.customer != customer:
		frappe.throw(_("This Gift Card cannot be used by this customer"))

	if coupon.valid_from and coupon.valid_from > getdate(today()):
		frappe.throw(_("Sorry, this coupon code's validity has not started"))
	elif coupon.valid_upto and coupon.valid_upto < getdate(today()):
		frappe.throw(_("Sorry, this coupon code's validity has expired"))
	elif coupon.maximum_use and coupon.used >= coupon.maximum_use:
		frappe.throw(_("Sorry, this coupon code is no longer valid"))


def update_coupon_code_count(coupon_name, transaction_type):
	coupon = frappe.get_doc("Coupon Code", coupon_name)
	if transaction_type == "used":
		if coupon.maximum_use and coupon.used >= coupon.maximum_use:
			frappe.throw(
				_("{0} Coupon used are {1}. Allowed quantity is exhausted").format(
					coupon.coupon_code, coupon.used
				)
			)
		coupon.used = coupon.used + 1
		coupon.save(ignore_permissions=True)
	elif transaction_type == "cancelled":
		if coupon.used > 0:
			coupon.used = coupon.used - 1
			coupon.save(ignore_permissions=True)
