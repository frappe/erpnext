# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# MIT License. See license.txt

# For license information, please see license.txt


import copy
import json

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


def is_other_item_rule(rule) -> bool:
	"""Return True when `rule` forwards its discount/rate to another item (non-mixed)."""
	return bool(rule and rule.get("apply_rule_on_other") and not rule.get("mixed_conditions"))


def is_non_target_other_rule(rule, args) -> bool:
	"""Return True when an `apply_rule_on_other` rule matched `args` as a trigger rather than a target."""
	if not is_other_item_rule(rule):
		return False

	apply_on_other_field = frappe.scrub(rule.get("apply_rule_on_other"))
	target_value = rule.get(f"other_{apply_on_other_field}")
	if not target_value:
		return False

	return args.get(apply_on_other_field) != target_value


def has_enabled_pricing_rules(transaction_type):
	if transaction_type not in ("buying", "selling"):
		return bool(frappe.db.count("Pricing Rule", cache=True))

	cache = frappe.db.value_cache["Pricing Rule"]
	cache_key = ("has_enabled_pricing_rules", transaction_type)
	if cache_key not in cache:
		cache[cache_key] = bool(frappe.db.exists("Pricing Rule", {"disable": 0, transaction_type: 1}))

	return cache[cache_key]


def get_enabled_mixed_pricing_rules(transaction_type):
	cache = frappe.db.value_cache["Pricing Rule"]
	cache_key = ("enabled_mixed_pricing_rules", transaction_type)
	if cache_key not in cache:
		filters = {"disable": 0, "mixed_conditions": 1}
		if transaction_type in ("buying", "selling"):
			filters[transaction_type] = 1
		cache[cache_key] = frappe.get_all("Pricing Rule", filters=filters, pluck="name")

	return cache[cache_key]


def get_matching_mixed_rule_names(args, rows, exclude=None):
	"""Return enabled mixed_conditions Pricing Rule names matching any row criteria in `rows`."""
	tx_type = args.get("transaction_type")
	if tx_type not in ("buying", "selling") or not rows:
		return set()

	rule_names = [r for r in get_enabled_mixed_pricing_rules(tx_type) if not exclude or r not in exclude]
	if not rule_names:
		return set()

	item_codes, groups, brands, variants = set(), set(), set(), set()
	for r in rows:
		item_code = r.get("item_code")
		if not item_code:
			continue
		item_codes.add(item_code)
		meta = (
			frappe.get_cached_value("Item", item_code, ["item_group", "brand", "variant_of"], as_dict=True)
			or {}
		)
		if ig := (r.get("item_group") or meta.get("item_group")):
			groups.add(ig)
		if brand := (r.get("brand") or meta.get("brand")):
			brands.add(brand)
		if variant := (r.get("variant_of") or meta.get("variant_of")):
			variants.add(variant)

	all_groups = {g for g_set in _get_tree_ancestors_map("Item Group", groups).values() for g in g_set}
	criteria = {
		"item_code": item_codes | variants,
		"item_group": all_groups,
		"brand": brands,
	}

	matched = set()
	for rule_name in rule_names:
		try:
			pr_doc = frappe.get_cached_doc("Pricing Rule", rule_name)
		except frappe.DoesNotExistError:
			continue
		field = frappe.scrub(pr_doc.apply_on)
		vals = criteria.get(field)
		if vals and set(get_pricing_rule_items(pr_doc) or []) & vals:
			matched.add(rule_name)
	return matched


def _get_tree_ancestors_map(doctype, names):
	names = [n for n in set(names or ()) if n]
	if not names:
		return {}

	if len(names) == 1:
		name = names[0]
		vals = frappe.get_cached_value(doctype, name, ["lft", "rgt"], as_dict=True)
		nodes = [frappe._dict(name=name, **vals)] if vals else []
	else:
		nodes = frappe.get_all(doctype, fields=["name", "lft", "rgt"], filters={"name": ("in", names)})
	if not nodes:
		return {}

	max_lft = max(d.lft for d in nodes)
	min_rgt = min(d.rgt for d in nodes)
	ancestors = frappe.get_all(
		doctype,
		fields=["name", "lft", "rgt"],
		filters={"lft": ("<=", max_lft), "rgt": (">=", min_rgt)},
	)
	roots = set()
	if doctype in ("Customer Group", "Item Group", "Territory"):
		cache = frappe.db.value_cache[doctype]
		cache_key = ("tree_roots", doctype)
		if cache_key not in cache:
			parent_field = f"parent_{frappe.scrub(doctype)}"
			cache[cache_key] = set(
				frappe.db.get_all(
					doctype,
					filters={"is_group": 1, parent_field: ("is", "not set")},
					pluck="name",
					ignore_permissions=True,
				)
			)
		roots = cache[cache_key]

	return {d.name: {a.name for a in ancestors if a.lft <= d.lft and a.rgt >= d.rgt} | roots for d in nodes}


def prefetch_pricing_rules_cache(header, doc, rows, coupon_pricing_rule=None):
	item_codes = {r.get("item_code") for r in rows if r.get("item_code")}
	item_meta = {}
	if item_codes:
		for d in frappe.get_all(
			"Item",
			fields=["name", "item_group", "brand", "variant_of"],
			filters={"name": ("in", list(item_codes))},
		):
			item_meta[d.name] = d

	if not header.get("price_list"):
		header.price_list = None

	groups = {
		r.get("item_group") or item_meta.get(r.get("item_code"), {}).get("item_group")
		for r in rows
		if r.get("item_code")
	}
	warehouses = {r.get("warehouse") for r in rows if r.get("warehouse")}
	group_ancestors = _get_tree_ancestors_map("Item Group", groups)
	wh_ancestors = _get_tree_ancestors_map("Warehouse", warehouses)

	rules_by_apply_on = {}
	if not has_enabled_pricing_rules(header.transaction_type) or not rows:
		return {
			"rules_by_apply_on": rules_by_apply_on,
			"items": item_meta,
			"item_group_ancestors": group_ancestors,
			"warehouse_ancestors": wh_ancestors,
			"rule_items": {},
			"mixed_totals": {},
			"coupon_pricing_rule": coupon_pricing_rule,
		}

	other_values = {"price_list": header.get("price_list")}
	other_conditions = get_other_conditions("", other_values, header)
	other_conditions += " and coalesce(`tabPricing Rule`.for_price_list, '') in (%(price_list)s, '')"

	all_wh = {w for wh_set in wh_ancestors.values() for w in wh_set}
	if all_wh:
		other_values["batch_warehouses"] = tuple(all_wh | {""})
		wh_cond = " and coalesce(`tabPricing Rule`.warehouse, '') in %(batch_warehouses)s"
	else:
		wh_cond = " and coalesce(`tabPricing Rule`.warehouse, '') = ''"

	brands = {
		r.get("brand") or item_meta.get(r.get("item_code"), {}).get("brand")
		for r in rows
		if r.get("item_code")
	} - {None, ""}
	variants = {
		r.get("variant_of") or item_meta.get(r.get("item_code"), {}).get("variant_of")
		for r in rows
		if r.get("item_code")
	} - {None, ""}
	all_group_ancestors = {g for g_set in group_ancestors.values() for g in g_set}

	batch_sets = {
		"Item Code": (item_codes | variants, item_codes),
		"Item Group": (all_group_ancestors, {g for g in groups if g}),
		"Brand": (brands, brands),
	}

	for apply_on in ("Item Code", "Item Group", "Brand"):
		child_vals, raw_vals = batch_sets[apply_on]
		if not child_vals and not raw_vals:
			rules_by_apply_on[apply_on] = []
			continue

		apply_on_field = frappe.scrub(apply_on)
		child_doc = f"`tabPricing Rule {apply_on}`"
		values = dict(other_values)
		match_parts = []
		if child_vals:
			values["child_vals"] = tuple(child_vals)
			match_parts.append(f"{child_doc}.{apply_on_field} in %(child_vals)s")
		if raw_vals:
			values["raw_vals"] = tuple(raw_vals)
			match_parts.append(
				f"(`tabPricing Rule`.apply_rule_on_other is not null and coalesce(`tabPricing Rule`.mixed_conditions, 0) = 0 and `tabPricing Rule`.other_{apply_on_field} in %(raw_vals)s)"
			)

		fetched = _query_pricing_rule_rows(
			apply_on, header.transaction_type, " or ".join(match_parts), wh_cond, other_conditions, values
		)
		fetched = [r for r in fetched if not r.coupon_code_based or r.name == coupon_pricing_rule]
		rules_by_apply_on[apply_on] = filter_pricing_rule_based_on_condition(fetched, doc)

	return {
		"rules_by_apply_on": rules_by_apply_on,
		"items": item_meta,
		"item_group_ancestors": group_ancestors,
		"warehouse_ancestors": wh_ancestors,
		"rule_items": {},
		"mixed_totals": {},
		"coupon_pricing_rule": coupon_pricing_rule,
	}


def _get_prefetched_candidates(apply_on, args, pricing_cache):
	apply_on_field = frappe.scrub(apply_on)
	row_val = args.get(apply_on_field)
	if not row_val:
		return []

	wh = args.get("warehouse")
	wh_ancestors = pricing_cache["warehouse_ancestors"].get(wh, {wh} if wh else set())
	ig_ancestors = (
		pricing_cache["item_group_ancestors"].get(row_val, {row_val}) if apply_on == "Item Group" else None
	)
	row_uom = args.get("uom")
	variant_of = args.get("variant_of") if apply_on == "Item Code" else None

	matched = []
	for rule in pricing_cache["rules_by_apply_on"].get(apply_on, ()):
		if rule.warehouse and (not wh or rule.warehouse not in wh_ancestors):
			continue

		rule_child_val = rule.get(apply_on_field)
		is_other_target = bool(is_other_item_rule(rule) and rule.get(f"other_{apply_on_field}") == row_val)
		if apply_on == "Item Code":
			is_child_match = rule_child_val == row_val and (
				not row_uom or not rule.uom or rule.uom == row_uom
			)
			is_match = is_child_match or bool(variant_of and rule_child_val == variant_of) or is_other_target
		elif apply_on == "Item Group":
			is_child_match = rule_child_val in ig_ancestors and (
				not row_uom or not rule.uom or rule.uom == row_uom
			)
			is_match = is_child_match or is_other_target
		else:
			is_match = (rule_child_val == row_val) or is_other_target

		if is_match:
			matched.append(copy.copy(rule))

	return matched


def get_pricing_rules(
	args,
	doc=None,
	*,
	exclude_other_trigger_rules=False,
	extra_pricing_rules=None,
	pricing_cache=None,
):
	pricing_rules = []
	values = {}

	if not has_enabled_pricing_rules(args.transaction_type):
		return

	if pricing_cache and "coupon_pricing_rule" in pricing_cache:
		coupon_pricing_rule = pricing_cache["coupon_pricing_rule"]
	else:
		coupon_pricing_rule = (
			frappe.get_cached_value("Coupon Code", args.coupon_code, "pricing_rule")
			if args.get("coupon_code")
			else None
		)
	use_prefetch = pricing_cache and "rules_by_apply_on" in pricing_cache
	for apply_on in ["Item Code", "Item Group", "Brand"]:
		if use_prefetch:
			candidates = [
				rule
				for rule in _get_prefetched_candidates(apply_on, args, pricing_cache)
				if not (exclude_other_trigger_rules and is_non_target_other_rule(rule, args))
			]
		else:
			candidates = [
				rule
				for rule in _get_pricing_rules(apply_on, args, values)
				if (not rule.coupon_code_based or rule.name == coupon_pricing_rule)
				and not (exclude_other_trigger_rules and is_non_target_other_rule(rule, args))
			]
			candidates = filter_pricing_rule_based_on_condition(candidates, doc)

		if extra_pricing_rules:
			existing_names = {rule.name for rule in candidates}
			extra_candidates = [
				copy.copy(extra_rule)
				for extra_rule in extra_pricing_rules
				if extra_rule.apply_on == apply_on
				and extra_rule.name not in existing_names
				and (not extra_rule.coupon_code_based or extra_rule.name == coupon_pricing_rule)
			]
			if extra_candidates:
				candidates.extend(filter_pricing_rule_based_on_condition(extra_candidates, doc))

		pricing_rules.extend(candidates)
		if pricing_rules and pricing_rules[0].has_priority:
			continue

		if pricing_rules and not apply_multiple_pricing_rules(pricing_rules):
			break

	rules = []

	if not pricing_rules:
		return []

	if apply_multiple_pricing_rules(pricing_rules):
		pricing_rules = sorted_by_priority(pricing_rules, args, doc, pricing_cache=pricing_cache)
		for pricing_rule in pricing_rules:
			if isinstance(pricing_rule, list):
				rules.extend(pricing_rule)
			else:
				rules.append(pricing_rule)
	else:
		pricing_rule = filter_pricing_rules(args, pricing_rules, doc, pricing_cache=pricing_cache)
		if pricing_rule:
			rules.append(pricing_rule)

	return rules


def sorted_by_priority(pricing_rules, args, doc=None, *, pricing_cache=None):
	# If more than one pricing rules, then sort by priority
	pricing_rules_list = []
	pricing_rule_dict = {}

	for pricing_rule in pricing_rules:
		pricing_rule = filter_pricing_rules(args, pricing_rule, doc, pricing_cache=pricing_cache)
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


def _get_pricing_rules(apply_on, args, values):
	apply_on_field = frappe.scrub(apply_on)

	if not args.get(apply_on_field):
		return []

	# interpolated into the query below as a column name
	if args.transaction_type not in ("buying", "selling"):
		frappe.throw(_("Invalid Transaction Type"))

	child_doc = f"`tabPricing Rule {apply_on}`"

	conditions = item_variant_condition = item_conditions = ""
	values[apply_on_field] = args.get(apply_on_field)
	if apply_on_field in ["item_code", "brand"]:
		item_conditions = f"{child_doc}.{apply_on_field}= %({apply_on_field})s"

		if apply_on_field == "item_code":
			if args.get("uom", None):
				item_conditions += (
					" and ({child_doc}.uom={item_uom} or COALESCE({child_doc}.uom, '')='')".format(
						child_doc=child_doc, item_uom=frappe.db.escape(args.get("uom"))
					)
				)
			if "variant_of" not in args:
				args.variant_of = frappe.get_cached_value("Item", args.item_code, "variant_of")

			if args.variant_of:
				item_variant_condition = f" or {child_doc}.item_code=%(variant_of)s "
				values["variant_of"] = args.variant_of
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

	other_item = (
		f"(`tabPricing Rule`.apply_rule_on_other is not null and coalesce(`tabPricing Rule`.mixed_conditions, 0) = 0"
		f" and `tabPricing Rule`.other_{apply_on_field}=%({apply_on_field})s)"
	)
	return _query_pricing_rule_rows(
		apply_on,
		args.transaction_type,
		f"{item_conditions} or {other_item}{item_variant_condition}",
		warehouse_conditions,
		conditions,
		values,
	)


def _query_pricing_rule_rows(apply_on, transaction_type, match, warehouse_conditions, conditions, values):
	if transaction_type not in ("buying", "selling"):
		frappe.throw(_("Invalid Transaction Type"))
	child_doc = f"`tabPricing Rule {apply_on}`"
	# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- transaction_type is validated; values use placeholders or are escaped
	return (
		frappe.db.sql(
			f"""select `tabPricing Rule`.*, {child_doc}.{frappe.scrub(apply_on)}, {child_doc}.uom
		from `tabPricing Rule`, {child_doc}
		where ({match}) and {child_doc}.parent = `tabPricing Rule`.name
			and `tabPricing Rule`.disable = 0
			and `tabPricing Rule`.{transaction_type} = 1 {warehouse_conditions} {conditions}
		order by coalesce(`tabPricing Rule`.priority, '') desc, `tabPricing Rule`.name desc""",
			values,
			as_dict=1,
		)
		or []
	)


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


def _get_cached_mixed_totals(doc, pr_doc, args, pricing_cache):
	if pricing_cache is None:
		return get_qty_and_rate_for_mixed_conditions(doc, pr_doc, args)

	cached = pricing_cache["mixed_totals"].get(pr_doc.name)
	if cached is None:
		apply_on = frappe.scrub(pr_doc.get("apply_on"))
		items = pricing_cache["rule_items"].get(pr_doc.name)
		if items is None:
			items = set(get_pricing_rule_items(pr_doc) or [])
			pricing_cache["rule_items"][pr_doc.name] = items

		total_qty, total_amt = 0.0, 0.0
		by_row = {}
		complete = True
		item_meta = pricing_cache.get("items") or {}
		if items and doc.get("items"):
			for row in doc.get("items"):
				if row.get("is_free_item"):
					continue
				item_code = row.get("item_code")
				row_val = row.get(apply_on) or item_meta.get(item_code, {}).get(apply_on)
				if (
					not row_val
					and item_code
					and item_code not in item_meta
					and apply_on in ("item_code", "item_group", "brand")
				):
					row_val = frappe.get_cached_value("Item", item_code, apply_on)
				if not row_val:
					continue
				if row_val in items:
					row_price = row.get("price_list_rate")
					if row_price is None:
						row_price = row.get("rate")
					row_name = row.get("child_docname") or row.get("name")
					if row_price is None or not row_name:
						complete = False
						break
					row_qty = _get_mixed_row_stock_qty(row)
					row_amt = flt(row.get("qty")) * flt(row_price)
					total_qty += row_qty
					total_amt += row_amt
					by_row[row_name] = (row_qty, row_amt)

			if complete and pr_doc.is_cumulative:
				data = get_qty_amount_data_for_cumulative(pr_doc, doc, list(items))
				if data and data[0]:
					total_qty += data[0]
					total_amt += data[1]

		cached = (complete, total_qty, total_amt, by_row, items, apply_on)
		pricing_cache["mixed_totals"][pr_doc.name] = cached

	complete, total_qty, total_amt, by_row, items, apply_on = cached
	if not complete:
		return get_qty_and_rate_for_mixed_conditions(doc, pr_doc, args, cached_items=list(items))

	row_name = args.get("child_docname")
	if not row_name:
		return total_qty, total_amt, list(items)

	old_qty, old_amt = by_row.get(row_name, (0.0, 0.0))
	if args.get(apply_on) in items:
		cur_qty = _get_mixed_row_stock_qty(args)
		cur_amt = flt(args.get("qty")) * flt(args.get("price_list_rate"))
		return total_qty - old_qty + cur_qty, total_amt - old_amt + cur_amt, list(items)

	return total_qty - old_qty, total_amt - old_amt, list(items)


def filter_pricing_rules(args, pricing_rules, doc=None, *, pricing_cache=None):
	if not isinstance(pricing_rules, list):
		pricing_rules = [pricing_rules]

	original_pricing_rule = copy.copy(pricing_rules)

	# filter for qty
	if pricing_rules:
		stock_qty = flt(args.get("stock_qty"))
		amount = flt(args.get("price_list_rate")) * flt(args.get("qty"))

		pr_doc = frappe.get_cached_doc("Pricing Rule", pricing_rules[0].name)

		if pricing_rules[0].mixed_conditions and doc:
			stock_qty, amount, _items = _get_cached_mixed_totals(doc, pr_doc, args, pricing_cache)

		elif pricing_rules[0].is_cumulative:
			cumulative_qty, cumulative_amount = get_cumulative_qty_and_amount_for_row(pr_doc, args, doc)
			stock_qty += cumulative_qty
			amount += cumulative_amount

		if is_other_item_rule(pricing_rules[0]) and doc:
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
		frappe.throw(
			_(
				"Multiple Price Rules exist with same criteria, please resolve conflict by assigning priority. Price Rules: {0}"
			).format("\n".join(d.name for d in pricing_rules)),
			MultiplePricingRuleConflict,
		)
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


def _get_mixed_row_conversion_factor(row):
	from erpnext.stock.get_item_details import get_conversion_factor

	if conversion_factor := flt(row.get("conversion_factor")):
		return conversion_factor
	if row.get("item_code") and row.get("uom") and row.get("uom") != row.get("stock_uom"):
		return get_conversion_factor(row.get("item_code"), row.get("uom"))["conversion_factor"]
	return 1.0


def _get_mixed_row_stock_qty(row):
	return flt(row.get("stock_qty")) or (flt(row.get("qty")) * _get_mixed_row_conversion_factor(row))


def get_qty_and_rate_for_mixed_conditions(doc, pr_doc, args, cached_items=None):
	sum_qty, sum_amt = [0, 0]
	items = cached_items if cached_items is not None else (get_pricing_rule_items(pr_doc) or [])
	apply_on = frappe.scrub(pr_doc.get("apply_on"))
	selected_name = args.get("child_docname")

	if items and doc.get("items"):
		for row in doc.get("items"):
			if row.get("is_free_item"):
				continue
			is_selected = selected_name and selected_name == (row.get("child_docname") or row.get("name"))
			row_val = args.get(apply_on, row.get(apply_on)) if is_selected else row.get(apply_on)
			if not row_val and row.get("item_code") and apply_on in ("item_code", "item_group", "brand"):
				item_code = args.get("item_code") if is_selected else row.get("item_code")
				row_val = frappe.get_cached_value("Item", item_code, apply_on)
			if row_val not in items:
				continue

			if pr_doc.mixed_conditions:
				if is_selected:
					sum_qty += _get_mixed_row_stock_qty(args)
					sum_amt += flt(args.get("qty")) * flt(args.get("price_list_rate"))
					continue

				row_stock_qty = flt(row.get("stock_qty"))
				row_qty = flt(row.get("qty"))
				row_price = row.get("price_list_rate")
				if row_price is None:
					row_price = row.get("rate")
				if row_price is None and row.get("item_code") and args.get("price_list"):
					from erpnext.stock.get_item_details import get_price_list_rate

					sib_item = frappe.get_cached_doc("Item", row.get("item_code"))
					sib_item.check_permission()
					stock_uom = row.get("stock_uom") or sib_item.stock_uom
					conversion_factor = _get_mixed_row_conversion_factor(row)
					price_args = frappe._dict(
						args,
						item_code=sib_item.name,
						batch_no=row.get("batch_no") or "",
						ignore_party=False,
						stock_uom=stock_uom,
						uom=row.get("uom") or stock_uom,
						conversion_factor=conversion_factor,
						qty=row_qty or 1,
						stock_qty=row_stock_qty or ((row_qty or 1) * conversion_factor),
						price_list_rate=None,
						rate=0,
					)
					row_price = get_price_list_rate(price_args, sib_item).get("price_list_rate")
					row_stock_qty = row_stock_qty or (row_qty * conversion_factor)
				else:
					row_stock_qty = _get_mixed_row_stock_qty(row)
				sum_qty += row_stock_qty
				sum_amt += row_qty * flt(row_price)

		if pr_doc.is_cumulative:
			data = get_qty_amount_data_for_cumulative(pr_doc, doc, items)

			if data and data[0]:
				sum_qty += data[0]
				sum_amt += data[1]

	return sum_qty, sum_amt, items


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
	if applicable_for in ("Customer Group", "Territory", "Supplier Group"):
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


def get_enforced_free_item_rules(rule_names):
	"""Map each enforced rule to its configured gift, using None for a same-item rule."""
	free_items_by_rule = {}
	for rule in rule_names:
		try:
			pr = frappe.get_cached_doc("Pricing Rule", rule)
		except frappe.DoesNotExistError:
			continue
		if (
			pr.price_or_product_discount == "Product"
			and pr.apply_on != "Transaction"
			and not pr.dont_enforce_free_item_qty
			and (pr.same_item or pr.free_item)
		):
			free_items_by_rule[rule] = None if pr.same_item else pr.free_item
	return free_items_by_rule


def add_removed_free_item_rules(result, previous_rules):
	if previous_rules and "pricing_rules" in result:
		removed_rules = set(get_applied_pricing_rules(previous_rules)).difference(
			get_applied_pricing_rules(result["pricing_rules"])
		)
		if free_items := get_enforced_free_item_rules(removed_rules):
			result["removed_free_item_rules"] = free_items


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
				apply_on_data.extend(get_child_item_groups(d.get(apply_on)))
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
