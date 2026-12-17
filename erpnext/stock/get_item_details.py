# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import datetime
import json
from collections import defaultdict
from typing import Any

import frappe
from frappe import _, throw
from frappe.core.doctype.user_permission.user_permission import get_user_permissions
from frappe.model import child_table_fields, default_fields
from frappe.model.document import Document
from frappe.model.meta import get_field_precision
from frappe.model.utils import get_fetch_values
from frappe.query_builder.functions import IfNull, NullIf, Sum
from frappe.utils import add_days, add_months, cint, cstr, flt, get_link_to_form, getdate, parse_json

import erpnext
from erpnext import get_company_currency
from erpnext.accounts.default_accounts import (
	COST_OF_GOODS_SOLD,
	DEFERRED_EXPENSE,
	DEFERRED_REVENUE,
	INCOME,
	SERVICE_EXPENSE,
	STOCK_DELIVERED_BUT_NOT_BILLED,
	STOCK_RECEIVED_BUT_NOT_BILLED,
	get_default_account,
)
from erpnext.accounts.doctype.pricing_rule.pricing_rule import (
	PRICING_HEADER_FIELDS,
	get_pricing_row_args,
	get_pricing_rule_for_item,
	reprice_mixed_conditions_sibling_items,
	set_transaction_type,
	validate_pricing_context,
)
from erpnext.selling.doctype.quotation.mapper import get_existing_customer_name
from erpnext.setup.doctype.brand.brand import get_brand_defaults
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.setup.utils import get_exchange_rate
from erpnext.stock.doctype.item.item import get_item_defaults, get_uom_conv_factor
from erpnext.stock.doctype.item_manufacturer.item_manufacturer import _get_item_manufacturer_part_no
from erpnext.stock.doctype.price_list.price_list import get_price_list_details
from erpnext.stock.serial_batch_identity import SerialBatchIdentity

ItemDetailsCtx = frappe._dict

sales_doctypes = ["Quotation", "Sales Order", "Delivery Note", "Sales Invoice", "POS Invoice"]
purchase_doctypes = [
	"Material Request",
	"Supplier Quotation",
	"Purchase Order",
	"Purchase Receipt",
	"Purchase Invoice",
]
SUPPLIER_PRICE_DOCTYPES = ("Purchase Order", "Purchase Receipt", "Purchase Invoice")

NOT_APPLICABLE_TAX = "N/A"

# For each transaction, the child-row link field(s) that point to the source
# document item, mapped to that source item doctype. When "maintain same rate" is
# on, a mapped row keeps the persisted source pricing (read straight from that row),
# so an unsaved edit on the target row can never lock in a non-source rate.
maintain_same_rate_source_fields = {
	"Purchase Order": {"supplier_quotation_item": "Supplier Quotation Item"},
	"Purchase Receipt": {"purchase_order_item": "Purchase Order Item"},
	"Purchase Invoice": {"po_detail": "Purchase Order Item", "pr_detail": "Purchase Receipt Item"},
	"Sales Order": {"quotation_item": "Quotation Item"},
	"Delivery Note": {"so_detail": "Sales Order Item", "si_detail": "Sales Invoice Item"},
	"Sales Invoice": {"so_detail": "Sales Order Item", "dn_detail": "Delivery Note Item"},
}

LOCKED_RATE_FIELDS = [
	"price_list_rate",
	"rate",
	"discount_percentage",
	"discount_amount",
	"margin_type",
	"margin_rate_or_amount",
]


def _preprocess_ctx(ctx):
	if not ctx.price_list:
		ctx.price_list = ctx.selling_price_list or ctx.buying_price_list

	if not ctx.item_code and ctx.barcode:
		ctx.item_code = get_item_code(barcode=ctx.barcode)
	elif not ctx.item_code and ctx.serial_no:
		ctx.item_code = get_item_code(serial_no=ctx.serial_no)

	set_transaction_type(ctx)


_PRICING_RESULT_DEFAULTS = {
	"pricing_rules": "",
	"discount_percentage": 0,
	"discount_amount": 0,
	"margin_type": "",
	"margin_rate_or_amount": 0,
	"has_margin": 0,
	"has_pricing_rule": 0,
	"has_pricing_rule_for_rate": 0,
	"pricing_rule_for": "",
	"apply_rule_on": None,
	"apply_rule_on_other_items": "",
	"applied_on_items": "",
	"apply_on": "",
	"validate_applied_rule": 0,
	"price_or_product_discount": "",
	"pricing_rule_removed": None,
	"remove_free_item": "",
}


def _prepare_independent_base_price(row_input, row_out, base_price_list_rate):
	from erpnext.accounts.doctype.pricing_rule.pricing_rule import has_non_target_other_rate_rule

	if base_price_list_rate is not None and has_non_target_other_rate_rule(row_out, row_input):
		row_input["price_list_rate"] = base_price_list_rate


def _sync_pricing_result(target, source, base_price_list_rate):
	if "price_list_rate" in source:
		target["price_list_rate"] = source["price_list_rate"]
	elif target.get("has_pricing_rule_for_rate") and base_price_list_rate is not None:
		target["price_list_rate"] = base_price_list_rate
	for field, default in _PRICING_RESULT_DEFAULTS.items():
		if field in source:
			target[field] = source[field]
		elif field in target and default is not None:
			target[field] = default
	if "free_item_data" in source or "free_item_data" in target:
		target["free_item_data"] = source.get("free_item_data", [])


def _coerce_doc_for_pricing(doc):
	if not doc or isinstance(doc, Document):
		return doc
	parsed = parse_json(doc) if isinstance(doc, str) else doc
	if isinstance(parsed, dict):
		try:
			return frappe.get_doc(parsed)
		except Exception:
			return frappe._dict(parsed)
	return parsed


def _header_pricing_args(ctx, doc_obj):
	header = frappe._dict({k: v for k, v in ctx.items() if k in PRICING_HEADER_FIELDS})
	if not header.get("price_list"):
		header["price_list"] = header.get("selling_price_list") or header.get("buying_price_list")
	if doc_obj:
		if not header.get("transaction_date"):
			header["transaction_date"] = doc_obj.get("transaction_date") or doc_obj.get("posting_date")
		if not header.get("posting_date") and doc_obj.get("posting_date") is not None:
			header["posting_date"] = doc_obj.get("posting_date")
	return header


def _reprice_mixed_conditions_from_item_details(
	ctx,
	doc,
	out,
	*,
	row_idx=None,
	item_code=None,
	base_price_list_rate=None,
	check_row_permissions=False,
):
	doc_obj = _coerce_doc_for_pricing(doc)
	if not doc_obj or not doc_obj.get("items"):
		return

	row_name = ctx.get("child_docname") or (f"row_{row_idx - 1}" if row_idx else None)
	if not row_name:
		return

	row_doctype = ctx.get("child_doctype") or (
		f"{doc_obj.get('doctype')} Item" if doc_obj.get("doctype") else None
	)
	qty = flt(ctx.get("qty")) or 1.0
	cf = flt(out.get("conversion_factor") or ctx.get("conversion_factor")) or 1.0
	row_input = frappe._dict(
		{
			"doctype": row_doctype,
			"name": row_name,
			"child_docname": row_name,
			"item_code": item_code or ctx.get("item_code"),
			"item_group": ctx.get("item_group") or out.get("item_group"),
			"brand": ctx.get("brand") or out.get("brand"),
			"uom": ctx.get("uom") or out.get("uom"),
			"qty": qty,
			"conversion_factor": cf,
			"stock_qty": flt(out.get("stock_qty") or ctx.get("stock_qty")) or (qty * cf),
			"price_list_rate": (
				out.get("price_list_rate")
				if out.get("price_list_rate") is not None
				else ctx.get("price_list_rate")
			),
			"warehouse": out.get("warehouse") or ctx.get("warehouse"),
			"pricing_rules": ctx.get("pricing_rules") if ctx.get("pricing_rules") is not None else "",
		}
	)
	out_copy = frappe._dict(out)
	out_copy["name"] = row_name
	out_copy["child_docname"] = row_name
	if row_doctype:
		out_copy["doctype"] = row_doctype

	_prepare_independent_base_price(row_input, out_copy, base_price_list_rate)

	out_list = [out_copy]
	reprice_mixed_conditions_sibling_items(
		_header_pricing_args(ctx, doc_obj),
		doc_obj,
		[row_input],
		out_list,
		check_row_permissions=check_row_permissions,
	)

	if out_list[0] is not out_copy:
		_sync_pricing_result(out, out_list[0], base_price_list_rate)

	if len(out_list) > 1:
		out["mixed_conditions_siblings"] = out_list[1:]


@frappe.whitelist()
@erpnext.normalize_ctx_input(ItemDetailsCtx)
def get_item_details(
	ctx: ItemDetailsCtx,
	doc: Document | str | dict | None = None,
	for_validate: bool | None = False,
	overwrite_warehouse: bool = True,
	reset_item_details: bool = False,
):
	from erpnext.accounts.doctype.pricing_rule.utils import (
		get_applied_pricing_rules,
		get_enforced_free_item_rules,
	)

	validate_pricing_context(ctx)
	previous_rules = None
	if reset_item_details and doc and ctx.get("child_docname"):
		doc = frappe._dict(doc.as_dict() if isinstance(doc, Document) else frappe.parse_json(doc))
		doc["items"] = [dict(row) for row in doc.get("items") or []]
		for row in doc["items"]:
			if ctx.child_docname == (row.get("child_docname") or row.get("name")):
				previous_rules = row.get("pricing_rules")
				row["pricing_rules"] = None
				break

	base_capture = {}
	out = _get_item_details(ctx, doc, for_validate, overwrite_warehouse, _out_base=base_capture)
	for warehouse in (out.warehouse, ctx.warehouse):
		if warehouse:
			erpnext.require_user_permission("Warehouse", warehouse)

	resolved_item_code = ctx.get("item_code") or base_capture.get("item_code")
	if (
		doc
		and not for_validate
		and resolved_item_code
		and not ctx.get("is_free_item")
		and not ctx.get("ignore_pricing_rule")
	):
		_reprice_mixed_conditions_from_item_details(
			ctx,
			doc,
			out,
			item_code=resolved_item_code,
			base_price_list_rate=base_capture.get("price_list_rate"),
			check_row_permissions=True,
		)

	if previous_rules and (
		removed_free_items := get_enforced_free_item_rules(get_applied_pricing_rules(previous_rules))
	):
		out["removed_free_item_rules"] = removed_free_items

	return out


@erpnext.normalize_ctx_input(ItemDetailsCtx)
def _get_item_details(
	ctx: ItemDetailsCtx,
	doc: Document | str | dict | None = None,
	for_validate: bool | None = False,
	overwrite_warehouse: bool = True,
	*,
	_out_base: dict | None = None,
):
	"""
	ctx = {
	        "item_code": "",
	        "warehouse": None,
	        "customer": "",
	        "conversion_rate": 1.0,
	        "selling_price_list": None,
	        "price_list_currency": None,
	        "plc_conversion_rate": 1.0,
	        "doctype": "",
	        "name": "",
	        "supplier": None,
	        "transaction_date": None,
	        "conversion_rate": 1.0,
	        "buying_price_list": None,
	        "is_subcontracted": 0/1,
	        "ignore_pricing_rule": 0/1
	        "project": ""
	        "set_warehouse": ""
	}
	"""
	_preprocess_ctx(ctx)
	for_validate = parse_json(for_validate)
	overwrite_warehouse = parse_json(overwrite_warehouse)
	item = frappe.get_cached_doc("Item", ctx.item_code)
	# the supplier portal saves a Supplier Quotation with ignore_permissions
	is_portal_quotation = (
		isinstance(doc, Document) and doc.doctype == "Supplier Quotation" and doc.flags.ignore_permissions
	)
	if not is_portal_quotation:
		item.check_permission()
	validate_item_details(ctx, item)

	doc = frappe.parse_json(doc)

	if doc:
		ctx.transaction_date = doc.get("transaction_date") or doc.get("posting_date")

		if doc.get("doctype") == "Purchase Invoice":
			ctx.bill_date = doc.get("bill_date")

	out: frappe._dict = get_basic_details(ctx, item, overwrite_warehouse)

	get_item_tax_template(ctx, item, out)
	out.item_tax_rate = _get_item_tax_map(
		doc=doc or ctx,
		tax_template=out.item_tax_template or ctx.item_tax_template,
		as_json=True,
	)

	get_party_item_code(ctx, item, out)

	if ctx.doctype in ["Sales Invoice", "Purchase Invoice"]:
		get_tax_withholding_category(ctx, item, out)

	if ctx.doctype in ["Sales Order", "Quotation"]:
		set_valuation_rate(out, ctx)

	update_party_blanket_order(ctx, out)

	# Never try to find a customer price if customer is set in these Doctype
	current_customer = ctx.customer
	if ctx.doctype in SUPPLIER_PRICE_DOCTYPES:
		ctx.customer = None

	source_row = get_rate_locked_source_row(ctx, doc)
	if source_row:
		lock_source_rate(out, source_row)
	else:
		out.update(get_price_list_rate(ctx, item))

		if (
			not out.price_list_rate
			and ctx.transaction_type == "selling"
			and frappe.get_single_value("Selling Settings", "fallback_to_default_price_list")
		):
			fallback_args = ctx.copy()
			fallback_args.price_list = frappe.get_single_value("Selling Settings", "selling_price_list")
			fallback_args.price_list_uom_dependant = None
			out.update(get_price_list_rate(fallback_args, item))

	ctx.customer = current_customer

	if ctx.customer and cint(ctx.is_pos):
		out.update(get_pos_profile_item_details_(ctx, ctx.company, update_data=True))

	if item.is_stock_item:
		update_bin_details(ctx, out, doc)

	# update ctx with out, if key or value not exists
	for key, value in out.items():
		if ctx.get(key) is None:
			ctx[key] = value

	if not ctx.price_list_rate:
		ctx.price_list_rate = out.price_list_rate

	if _out_base is not None:
		_out_base["item_code"] = ctx.get("item_code")
		_out_base["price_list_rate"] = out.get("price_list_rate")

	if not source_row:
		out.update(get_pricing_rule_for_item(ctx, doc=doc, for_validate=for_validate))

	if (
		frappe.get_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward")
		and not ctx.get("serial_and_batch_bundle")
		and (ctx.get("use_serial_batch_fields") or ctx.get("doctype") == "POS Invoice")
	):
		update_stock(ctx, out, doc, has_locked_rate=bool(source_row))

	if ctx.transaction_date and item.lead_time_days:
		out.schedule_date = out.lead_time_date = add_days(ctx.transaction_date, item.lead_time_days)

	if ctx.is_subcontracted:
		out.bom = ctx.bom or get_default_bom(ctx.item_code)

	from erpnext.selling.doctype.product_bundle.product_bundle import get_active_product_bundle

	active_bundle = get_active_product_bundle(ctx.item_code)
	# flag bundle rows so the version field stays visible regardless of its value
	out.is_product_bundle = 1 if active_bundle else 0
	if not active_bundle:
		out.product_bundle = None
	elif not ctx.get("product_bundle"):
		# prefill the active version so a freshly added bundle row defaults to it
		# (guarded so re-fetches never overwrite a version the user picked)
		out.product_bundle = active_bundle

	if ctx.doctype == "Material Request":
		out.rate = ctx.rate or out.price_list_rate
		out.amount = flt(ctx.qty) * flt(out.rate)

	out = remove_standard_fields(out)
	return out


def remove_standard_fields(out: frappe._dict):
	for key in child_table_fields + default_fields:
		out.pop(key, None)
	return out


@frappe.request_cache
def has_source_doc_permission(doctype: str, docname: str, user: str) -> bool:
	return frappe.has_permission(doctype, doc=docname, user=user)


def get_rate_locked_source_row(ctx: ItemDetailsCtx, doc) -> frappe._dict | None:
	"""Return the persisted source-document row a mapped target row is locked to.

	The rate is read from the linked source row in the database (not the mutable
	target row), so a re-fetch always restores the source pricing the maintain-same-
	rate validator checks against, even after an unsaved edit on the target row.
	"""
	if isinstance(doc, str):
		doc = json.loads(doc)

	source_fields = maintain_same_rate_source_fields.get(ctx.parenttype or ctx.doctype)
	if not source_fields or not doc or ctx.get("is_return") or not maintain_same_rate_enabled(ctx, doc):
		return None

	row = (
		next((d for d in doc.get("items") or [] if d.get("name") == ctx.child_docname), None)
		if ctx.child_docname
		else ctx
	)
	if not row:
		return None

	for link_field, source_doctype in source_fields.items():
		if source_name := row.get(link_field):
			# a direct read would bypass permissions; only return source pricing to a
			# caller allowed to read the source document
			source = frappe.db.get_value(
				source_doctype, source_name, [*LOCKED_RATE_FIELDS, "parent", "parenttype"], as_dict=True
			)
			if source and has_source_doc_permission(source.parenttype, source.parent, frappe.session.user):
				return source
			return None
	return None


def maintain_same_rate_enabled(ctx: ItemDetailsCtx, doc) -> bool:
	is_internal_transfer = doc.get("represents_company") == doc.get("company")
	if (ctx.parenttype or ctx.doctype) in purchase_doctypes:
		if ctx.get("is_internal_supplier") and is_internal_transfer:
			return False
		return bool(cint(frappe.get_cached_value("Buying Settings", "Buying Settings", "maintain_same_rate")))

	if ctx.get("is_internal_customer") and is_internal_transfer:
		return False
	return bool(
		cint(frappe.get_cached_value("Selling Settings", "Selling Settings", "maintain_same_sales_rate"))
	)


def lock_source_rate(out: frappe._dict, source_row) -> None:
	"""Copy the source row's whole pricing block onto out so a mapped row keeps its
	exact rate. Pricing rules are skipped for these rows, so nothing re-derives it and
	the manual discount or margin that made rate differ from price_list_rate survives.
	"""
	out.price_list_rate = flt(source_row.get("price_list_rate")) or flt(source_row.get("rate"))
	out.rate = flt(source_row.get("rate"))
	out.discount_percentage = flt(source_row.get("discount_percentage"))
	out.discount_amount = flt(source_row.get("discount_amount"))
	out.margin_type = source_row.get("margin_type")
	out.margin_rate_or_amount = flt(source_row.get("margin_rate_or_amount"))


def set_valuation_rate(out: frappe._dict, ctx: frappe._dict):
	from erpnext.stock.doctype.packed_item.packed_item import (
		get_bundle_version_for_row,
		get_component_stock_qty_per_unit,
	)

	bundle = get_bundle_version_for_row(ctx)
	if bundle:
		valuation_rate = 0.0
		bundled_items = frappe.get_doc("Product Bundle", bundle)

		for bundle_item in bundled_items.items:
			valuation_rate += flt(
				_get_valuation_rate(bundle_item.item_code, ctx.company, out.get("warehouse")).get(
					"valuation_rate"
				)
				* get_component_stock_qty_per_unit(bundle_item, None)
			)

		out.update({"valuation_rate": valuation_rate})

	else:
		out.update(_get_valuation_rate(ctx.item_code, ctx.company, out.get("warehouse")))


def update_stock(ctx, out, doc=None, has_locked_rate=False):
	if (
		(
			ctx.get("doctype") in ["Delivery Note", "POS Invoice"]
			or (ctx.get("doctype") == "Sales Invoice" and ctx.get("update_stock"))
		)
		and out.warehouse
		and out.stock_qty > 0
	):
		if doc and isinstance(doc, dict):
			doc = frappe._dict(doc)

		out.stock_qty = flt(out.stock_qty, frappe.get_precision(f"{ctx.doctype} Item", "stock_qty"))
		kwargs = frappe._dict(
			{
				"item_code": ctx.item_code,
				"warehouse": ctx.warehouse,
				"based_on": frappe.get_single_value("Stock Settings", "pick_serial_and_batch_based_on"),
				"sabb_voucher_no": doc.get("name") if doc else None,
				"sabb_voucher_detail_no": ctx.child_docname,
				"sabb_voucher_type": ctx.doctype,
				"pick_reserved_items": True,
				"qty": out.stock_qty,
			}
		)

		if ctx.get("doctype") == "Delivery Note":
			kwargs["against_sales_order"] = ctx.get("against_sales_order")
		elif ctx.get("doctype") == "Sales Invoice":
			kwargs["against_sales_order"] = ctx.get("sales_order")

		kwargs["sales_order_item"] = ctx.get("so_detail")

		if ctx.get("ignore_serial_nos"):
			kwargs["ignore_serial_nos"] = ctx.get("ignore_serial_nos")

		if out.has_batch_no and not ctx.get("batch_no"):
			batch_no = get_batch_no_covering_qty(kwargs, doc, out.stock_qty)
			if batch_no:
				out.update({"batch_no": batch_no, "actual_batch_qty": out.stock_qty})
				if not has_locked_rate:
					rate = _get_batch_based_item_price(
						{
							"price_list": doc.get("selling_price_list") if doc else ctx.price_list,
							"uom": out.uom,
							"batch_no": batch_no,
						},
						out.item_code,
					)
					if rate:
						out.update({"rate": rate, "price_list_rate": rate})

		if out.has_serial_no and needs_serial_nos(ctx, out):
			set_serial_nos_for_outward(ctx, out, kwargs, doc)


def needs_serial_nos(ctx, out):
	if not out.has_batch_no:
		return not ctx.get("serial_no")

	if ctx.get("use_serial_batch_fields"):
		return False

	return has_incorrect_serial_nos(ctx, out)


def set_serial_nos_for_outward(ctx, out, kwargs, doc):
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos_for_outward

	batch_no = ctx.get("batch_no") or out.get("batch_no")
	if out.has_batch_no and batch_no:
		kwargs["batches"] = [batch_no]

	used_serial_nos = get_used_serial_nos(doc) if doc else []
	kwargs["ignore_serial_nos"] = [*(kwargs.get("ignore_serial_nos") or []), *used_serial_nos]
	serial_nos = get_serial_nos_for_outward(kwargs)
	out["serial_no"] = "\n".join(
		SerialBatchIdentity("Serial No").get_numbers(ctx.item_code, serial_nos[: cint(out.stock_qty)])
	)


def has_incorrect_serial_nos(ctx, out):
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	if not ctx.get("serial_no"):
		return True

	serial_nos = get_serial_nos(ctx.get("serial_no"))
	if len(serial_nos) != out.get("stock_qty"):
		return True

	return False


def get_batch_no_covering_qty(kwargs, doc, qty):
	from erpnext.stock.doctype.batch.batch import get_available_batches

	batches = get_available_batches(frappe._dict(kwargs, qty=0))
	if doc:
		filter_batches(batches, doc, kwargs.item_code, kwargs.warehouse)

	batch_no = next(iter(batches), None)
	if batch_no and flt(batches[batch_no]) >= flt(qty, frappe.get_precision("Serial and Batch Entry", "qty")):
		return batch_no

	return None


def filter_batches(batches, doc, item_code, warehouse):
	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	for batch_no, stock_qty in get_batch_qty_taken_by_rows(doc, item_code, warehouse):
		if batch_no in batches:
			batches[batch_no] = flt(batches[batch_no] - flt(stock_qty, precision), precision)
			if batches[batch_no] <= 0:
				del batches[batch_no]


def get_batch_qty_taken_by_rows(doc, item_code, warehouse):
	"""(batch_no, stock_qty) the warehouse's rows take by batch_no or, without one, by Serial and Batch Bundle."""
	# a later row without a warehouse yet may get this one from set_warehouse, item or POS defaults
	rows = [
		row
		for row in [*doc.get("items"), *get_current_packed_items(doc)]
		if row.get("warehouse") in (None, "", warehouse)
	]
	taken = [(row.get("batch_no"), get_row_stock_qty(row, item_code)) for row in rows if row.get("batch_no")]

	bundles = [
		row.get("serial_and_batch_bundle")
		for row in rows
		if not row.get("batch_no") and row.get("serial_and_batch_bundle")
	]
	if bundles:
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": ["in", bundles], "batch_no": ["is", "set"]},
			fields=["batch_no", "qty"],
		)
		taken.extend((entry.batch_no, abs(entry.qty)) for entry in entries)

	return taken


def get_current_packed_items(doc):
	"""Packed rows as this save re-packs them; the rows of a removed bundle row are left out."""
	from erpnext.stock.doctype.packed_item.packed_item import get_kept_packed_items

	if not doc.get("packed_items"):
		return []

	if not isinstance(doc, Document):
		doc = frappe.get_doc(doc)

	return list(get_kept_packed_items(doc))


def get_bundle_row_stock_qty(item_row):
	"""The stock_qty set_qty_as_per_stock_uom gives a bundle row, which packing scales its components by."""
	stock_qty = get_row_stock_qty(item_row, item_row.item_code)
	if frappe.get_single_value("Stock Settings", "allow_to_edit_stock_uom_qty_for_sales"):
		return flt(stock_qty, item_row.precision("stock_qty"))

	return stock_qty


def get_row_stock_qty(row, item_code):
	"""A row's stock_qty and conversion_factor can be missing or stale until validate resets them."""
	item = frappe.get_cached_value("Item", item_code, ["stock_uom", "sales_uom"], as_dict=True)
	# a row without uom gets the Default Sales UOM in get_basic_details
	uom = row.get("uom") or item.sales_uom or item.stock_uom
	if uom == item.stock_uom:
		return flt(row.get("qty"))

	conversion_factor = row.get("conversion_factor") or get_uom_conversion_factor(item_code, uom)
	return flt(row.get("qty")) * flt(conversion_factor)


@frappe.request_cache
def get_uom_conversion_factor(item_code, uom):
	return get_conversion_factor(item_code, uom)["conversion_factor"]


def get_filtered_serial_nos(serial_nos, doc, table=None):
	used = get_used_serial_nos(doc, table)
	return [serial_no for serial_no in serial_nos if serial_no not in used]


def get_used_serial_nos(doc, table=None):
	"""Serial No records held by the rows of ``table``, or of the items and packed items."""
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	rows = doc.get(table) if table else [*doc.get("items"), *get_current_packed_items(doc)]
	numbers_by_item = defaultdict(list)
	for row in rows:
		item_code = row.get("item_code") or row.get("rm_item_code")
		if item_code and row.get("serial_no"):
			numbers_by_item[item_code].extend(get_serial_nos(row.get("serial_no")))

	used = set()
	for item_code, numbers in numbers_by_item.items():
		records = SerialBatchIdentity("Serial No").get_records(item_code, numbers, ["name"])
		used.update(record.name for record in records)

	return used


def update_bin_details(ctx: frappe._dict, out: frappe._dict, doc):
	if ctx.doctype == "Material Request" and ctx.material_request_type == "Material Transfer":
		# Source Warehouse ignores user permissions, so hide only the stock of one the user cannot see
		is_permitted = erpnext._is_within_user_permissions("Warehouse", ctx.from_warehouse)
		out.update(_get_bin_details(ctx.item_code, ctx.from_warehouse if is_permitted else None))

	elif out.get("warehouse"):
		company = ctx.company if needs_company_total_stock(ctx) else None
		bin_details = _get_bin_details(ctx.item_code, out.warehouse, company, include_child_warehouses=True)

		out.update(bin_details)


def needs_company_total_stock(ctx: frappe._dict):
	return not ctx.child_doctype or frappe.get_meta(ctx.child_doctype).has_field("company_total_stock")


def get_item_code(barcode=None, serial_no=None):
	if barcode:
		item_code = frappe.db.get_value("Item Barcode", {"barcode": barcode}, fieldname=["parent"])
		if not item_code:
			frappe.throw(_("No Item with Barcode {0}").format(barcode))
	elif serial_no:
		item_codes = get_permitted_items_for_serial_number(serial_no)
		if not item_codes:
			frappe.throw(_("No Item with Serial No {0}").format(frappe.utils.escape_html(serial_no)))
		if len(item_codes) > 1:
			frappe.throw(
				_("Serial No {0} belongs to multiple items. Please select an Item first.").format(
					frappe.utils.escape_html(serial_no)
				)
			)
		item_code = item_codes[0]

	return item_code


def get_permitted_items_for_serial_number(serial_no):
	"""The Item entitles serial work: match the number first, then keep the Items the user may select."""
	records = SerialBatchIdentity("Serial No").get_records(None, [serial_no.strip()], ["item_code"])
	if not records:
		return []
	return frappe.get_list(
		"Item", filters={"name": ("in", [record.item_code for record in records])}, pluck="name"
	)


def validate_item_details(ctx: frappe._dict, item):
	if not ctx.company:
		throw(_("Please specify Company"))

	from erpnext.stock.doctype.item.item import validate_end_of_life

	validate_end_of_life(item.name, item.end_of_life, item.disabled)

	if cint(item.has_variants):
		throw(
			_("Item {0} is a template, please select one of its variants").format(item.name),
			title=_("Template Item Selected"),
		)

	elif ctx.doctype != "Material Request":
		if ctx.is_subcontracted and item.is_stock_item:
			throw(_("Item {0} must be a Non-Stock Item").format(item.name))


def get_basic_details(ctx: frappe._dict, item, overwrite_warehouse=True) -> frappe._dict:
	"""
	:param ctx: {
	                "item_code": "",
	                "warehouse": None,
	                "customer": "",
	                "conversion_rate": 1.0,
	                "selling_price_list": None,
	                "price_list_currency": None,
	                "price_list_uom_dependant": None,
	                "plc_conversion_rate": 1.0,
	                "doctype": "",
	                "name": "",
	                "supplier": None,
	                "transaction_date": None,
	                "conversion_rate": 1.0,
	                "buying_price_list": None,
	                "is_subcontracted": 0/1,
	                "ignore_pricing_rule": 0/1
	                "project": "",
	                barcode: "",
	                serial_no: "",
	                currency: "",
	                update_stock: "",
	                price_list: "",
	                company: "",
	                order_type: "",
	                is_pos: "",
	                project: "",
	                qty: "",
	                stock_qty: "",
	                conversion_factor: "",
	                against_blanket_order: 0/1
	        }
	:param item: `item_code` of Item object
	:return: frappe._dict
	"""

	if not item:
		item = frappe.get_cached_doc("Item", ctx.item_code)

	item_defaults = get_item_defaults(item.name, ctx.company)
	item_group_defaults = get_item_group_defaults(item.name, ctx.company)
	brand_defaults = get_brand_defaults(item.name, ctx.company)

	defaults = frappe._dict(
		{
			"item_defaults": item_defaults,
			"item_group_defaults": item_group_defaults,
			"brand_defaults": brand_defaults,
		}
	)

	warehouse = get_item_warehouse_(ctx, item, overwrite_warehouse, defaults)

	if ctx.doctype == "Material Request" and not ctx.material_request_type:
		ctx["material_request_type"] = frappe.db.get_value(
			"Material Request", ctx.name, "material_request_type", cache=True
		)

	expense_account = None

	if item.is_fixed_asset:
		from erpnext.assets.doctype.asset.asset import get_asset_account, is_cwip_accounting_enabled

		if is_cwip_accounting_enabled(item.asset_category):
			expense_account = get_asset_account(
				"capital_work_in_progress_account",
				asset_category=item.asset_category,
				company=ctx.company,
			)
		elif ctx.doctype in (
			"Purchase Invoice",
			"Purchase Receipt",
			"Purchase Order",
			"Material Request",
		):
			from erpnext.assets.doctype.asset_category.asset_category import get_asset_category_account

			expense_account = get_asset_category_account(
				fieldname="fixed_asset_account", item=ctx.item_code, company=ctx.company
			)

	company_values = frappe.get_cached_value(
		"Company",
		ctx.company,
		[
			"disable_sdbnb_in_sr",
			"enable_stock_delivered_but_not_billed",
		],
		as_dict=True,
	)

	if (
		ctx.doctype == "Delivery Note"
		and ctx.is_stock_item
		and company_values
		and company_values.enable_stock_delivered_but_not_billed
		and not ctx.get("is_fixed_asset")
		and not ctx.get("is_subcontracted")
	):
		if not (ctx.get("is_return") and company_values.disable_sdbnb_in_sr):
			expense_account = (
				get_default_account(ctx.company, STOCK_DELIVERED_BUT_NOT_BILLED) or expense_account
			)

	# Set the UOM to the Default Sales UOM or Default Purchase UOM if configured in the Item Master
	if not ctx.uom:
		if ctx.doctype in sales_doctypes:
			ctx.uom = item.sales_uom if item.sales_uom else item.stock_uom
		elif (
			(ctx.doctype in ["Purchase Order", "Purchase Receipt", "Purchase Invoice"])
			or (ctx.doctype == "Material Request" and ctx.material_request_type == "Purchase")
			or (ctx.doctype == "Supplier Quotation")
		):
			ctx.uom = item.purchase_uom if item.purchase_uom else item.stock_uom
		else:
			ctx.uom = item.stock_uom

	# Set stock UOM in ctx, so that it can be used while fetching item price
	ctx.stock_uom = item.stock_uom

	if ctx.batch_no and item.name != frappe.get_cached_value("Batch", ctx.batch_no, "item"):
		ctx.batch_no = ""

	out = frappe._dict(
		{
			"item_code": item.name,
			"item_name": item.item_name,
			"description": cstr(item.description).strip(),
			"image": cstr(item.image).strip(),
			"warehouse": warehouse,
			"income_account": get_default_income_account(
				ctx, item_defaults, item_group_defaults, brand_defaults
			),
			"expense_account": expense_account
			or get_default_expense_account(ctx, item_defaults, item_group_defaults, brand_defaults),
			"discount_account": get_default_discount_account(
				ctx, item_defaults, item_group_defaults, brand_defaults
			),
			"provisional_expense_account": get_provisional_account(
				ctx, item_defaults, item_group_defaults, brand_defaults
			),
			"cost_center": get_default_cost_center(ctx, item_defaults, item_group_defaults, brand_defaults),
			"has_serial_no": item.has_serial_no,
			"has_batch_no": item.has_batch_no,
			"batch_no": ctx.batch_no,
			"uom": ctx.uom,
			"stock_uom": item.stock_uom,
			"min_order_qty": flt(item.min_order_qty) if ctx.doctype == "Material Request" else "",
			"qty": flt(ctx.qty) or 1.0,
			"stock_qty": flt(ctx.qty) or 1.0,
			"price_list_rate": 0.0,
			"base_price_list_rate": 0.0,
			"rate": 0.0,
			"base_rate": 0.0,
			"amount": 0.0,
			"base_amount": 0.0,
			"net_rate": 0.0,
			"net_amount": 0.0,
			"discount_percentage": 0.0,
			"discount_amount": flt(ctx.discount_amount) or 0.0,
			"update_stock": ctx.update_stock if ctx.doctype in ["Sales Invoice", "Purchase Invoice"] else 0,
			"delivered_by_supplier": item.delivered_by_supplier,
			"is_fixed_asset": item.is_fixed_asset,
			"last_purchase_rate": item.last_purchase_rate if ctx.doctype in ["Purchase Order"] else 0,
			"transaction_date": ctx.transaction_date,
			"against_blanket_order": ctx.against_blanket_order,
			"bom_no": item.get("default_bom"),
			"weight_per_unit": ctx.weight_per_unit or item.get("weight_per_unit"),
			"weight_uom": ctx.weight_uom or item.get("weight_uom"),
			"grant_commission": item.get("grant_commission"),
		}
	)

	if not item.is_stock_item and not out.expense_account:
		out.expense_account = get_default_account(ctx.company, SERVICE_EXPENSE)

	default_supplier = get_default_supplier(ctx, item_defaults, item_group_defaults, brand_defaults)
	if default_supplier:
		out.supplier = default_supplier

	if item.get("enable_deferred_revenue") or item.get("enable_deferred_expense"):
		out.update(calculate_service_end_date(ctx, item))

	# calculate conversion factor
	if item.stock_uom == ctx.uom:
		out.conversion_factor = 1.0
	else:
		out.conversion_factor = ctx.conversion_factor or get_conversion_factor(
			item.name, ctx.uom, throw_if_missing=True
		).get("conversion_factor")

	ctx.conversion_factor = out.conversion_factor
	out.stock_qty = flt(
		out.qty * out.conversion_factor, frappe.get_precision(f"{ctx.doctype} Item", "stock_qty")
	)
	ctx.stock_qty = out.stock_qty

	# calculate last purchase rate
	if ctx.doctype in purchase_doctypes and not frappe.db.get_single_value(
		"Buying Settings", "disable_last_purchase_rate"
	):
		from erpnext.buying.doctype.purchase_order.purchase_order import item_last_purchase_rate

		out.last_purchase_rate = item_last_purchase_rate(
			ctx.name, ctx.conversion_rate, item.name, out.conversion_factor
		)

	expense_account_purpose = COST_OF_GOODS_SOLD
	if (
		item.is_stock_item
		and erpnext.is_perpetual_inventory_enabled(ctx.company)
		and (
			ctx.doctype == "Purchase Receipt"
			or (ctx.doctype == "Purchase Invoice" and ctx.get("update_stock"))
		)
	):
		expense_account_purpose = STOCK_RECEIVED_BUT_NOT_BILLED

	# if default specified in item is for another company, fetch from company
	if not out.income_account:
		out.income_account = get_default_account(ctx.company, INCOME)
	if not out.expense_account:
		out.expense_account = get_default_account(ctx.company, expense_account_purpose)
	if not out.cost_center:
		out.cost_center = frappe.get_cached_value("Company", ctx.company, "cost_center")
	if not out.warehouse:
		out.warehouse = None

	for fieldname in ("item_name", "item_group", "brand", "stock_uom"):
		out[fieldname] = item.get(fieldname)

	if ctx.manufacturer:
		part_no = _get_item_manufacturer_part_no(ctx.item_code, ctx.manufacturer)
		if part_no:
			out.manufacturer_part_no = part_no
		else:
			out.manufacturer_part_no = None
			out.manufacturer = None
	else:
		data = frappe.get_cached_value(
			"Item", item.name, ["default_item_manufacturer", "default_manufacturer_part_no"], as_dict=True
		)

		if data:
			out.update(
				{
					"manufacturer": data.default_item_manufacturer,
					"manufacturer_part_no": data.default_manufacturer_part_no,
				}
			)

	child_doctype = ctx.doctype + " Item"
	meta = frappe.get_meta(child_doctype)
	if meta.get_field("barcode"):
		update_barcode_value(out)

	if out.weight_per_unit:
		out.total_weight = out.weight_per_unit * out.stock_qty

	return out


@erpnext.normalize_ctx_input(ItemDetailsCtx)
def get_item_warehouse_(ctx: ItemDetailsCtx, item, overwrite_warehouse, defaults=None):
	if not defaults:
		defaults = frappe._dict(
			{
				"item_defaults": get_item_defaults(item.name, ctx.company),
				"item_group_defaults": get_item_group_defaults(item.name, ctx.company),
				"brand_defaults": get_brand_defaults(item.name, ctx.company),
			}
		)

	if overwrite_warehouse or not ctx.warehouse:
		warehouse = (
			ctx.set_warehouse
			or get_accessible_warehouse(
				defaults.item_defaults.get("default_warehouse"),
				defaults.item_group_defaults.get("default_warehouse"),
				defaults.brand_defaults.get("default_warehouse"),
			)
			or ctx.warehouse
		)

	else:
		warehouse = ctx.warehouse

	if not warehouse and ctx.company:
		return get_accessible_warehouse(frappe.get_cached_value("Company", ctx.company, "default_warehouse"))

	return warehouse


def get_accessible_warehouse(*warehouses: str | None) -> str | None:
	"""First of `warehouses` the user's Warehouse User Permissions allow."""
	warehouses = [warehouse for warehouse in warehouses if warehouse]
	if not get_user_permissions().get("Warehouse"):
		return next(iter(warehouses), None)

	return next(
		(
			warehouse
			for warehouse in warehouses
			if erpnext._is_within_user_permissions("Warehouse", warehouse)
		),
		None,
	)


def update_barcode_value(out):
	barcode_data = get_barcode_data([out])

	# If item has one barcode then update the value of the barcode field
	if barcode_data and len(barcode_data.get(out.item_code)) == 1:
		out["barcode"] = barcode_data.get(out.item_code)[0]


def get_barcode_data(items_list=None, item_code=None):
	# get item-wise batch no data
	# example: {'LED-GRE': [Batch001, Batch002]}
	# where LED-GRE is item code, SN0001 is serial no and Pune is warehouse

	itemwise_barcode = {}
	if not items_list and item_code:
		_dict_item_code = frappe._dict(
			{
				"item_code": item_code,
			}
		)

		items_list = [frappe._dict(_dict_item_code)]

	for item in items_list:
		barcodes = frappe.db.get_all("Item Barcode", filters={"parent": item.item_code}, fields="barcode")

		for barcode in barcodes:
			if item.item_code not in itemwise_barcode:
				itemwise_barcode.setdefault(item.item_code, [])
			itemwise_barcode[item.item_code].append(barcode.get("barcode"))

	return itemwise_barcode


@frappe.whitelist()
def get_item_tax_info(
	doc: Document | dict | str | None,
	tax_category: str,
	item_codes: list | str,
	item_rates: dict | str | None = None,
	item_tax_templates: dict | str | None = None,
):
	out = {}

	if item_tax_templates is None:
		item_tax_templates = {}

	if item_rates is None:
		item_rates = {}

	doc = parse_json(doc)
	item_codes = parse_json(item_codes)
	item_rates = parse_json(item_rates)
	item_tax_templates = parse_json(item_tax_templates)

	for item_code in item_codes:
		if not item_code or item_code[1] in out or not item_tax_templates.get(item_code[1]):
			continue

		if not isinstance(item_code[0], str):
			frappe.throw(_("Invalid Item Code"))

		out[item_code[1]] = frappe._dict()
		item = frappe.get_cached_doc("Item", item_code[0])
		ctx: frappe._dict = {
			"company": doc.company,
			"tax_category": tax_category,
			"base_net_rate": item_rates.get(item_code[1]),
		}

		if item_tax_templates:
			ctx.update({"item_tax_template": item_tax_templates.get(item_code[1])})

		get_item_tax_template(ctx, item, out[item_code[1]])
		out[item_code[1]]["item_tax_rate"] = _get_item_tax_map(
			doc=doc,
			tax_template=out[item_code[1]].get("item_tax_template"),
			as_json=True,
		)

	for item_tax_template in {row.item_tax_template for row in out.values() if row.item_tax_template}:
		erpnext.require_permission("Item Tax Template", item_tax_template, "select")

	return out


@frappe.whitelist()
@erpnext.normalize_ctx_input(ItemDetailsCtx)
def get_item_tax_template(ctx: ItemDetailsCtx, item: Document | None = None, out: frappe._dict | None = None):
	"""
	Determines item_tax template from item or parent item groups.

	Accesses:
	        ctx = {
	        "child_doctype": str
	        }
	Passes:
	        ctx = {
	                "company": str
	                "bill_date": str
	                "transaction_date": str
	        "tax_category": None
	        "item_tax_template": None
	        "base_net_rate": float
	        }
	"""
	if not item:
		if not ctx.get("item_code") or not isinstance(ctx.item_code, str):
			frappe.throw(_("Item/Item Code required to get Item Tax Template."))
		else:
			item = frappe.get_cached_doc("Item", ctx.item_code)

	item_tax_template = None
	if item.taxes:
		item_tax_template = _get_item_tax_template(ctx, item.taxes, out)

	if not item_tax_template:
		item_tax_template = _get_item_tax_template_from_item_group(ctx, item.item_group, out)

	if out and ctx.get("child_doctype") and item_tax_template:
		out.update(get_fetch_values(ctx.get("child_doctype"), "item_tax_template", item_tax_template))

	return item_tax_template


def _get_item_tax_template_from_item_group(ctx, item_group, out=None):
	"""Return the first tax template found walking up from `item_group` to the root."""
	while item_group:
		group_doc = frappe.get_cached_doc("Item Group", item_group)
		item_tax_template = _get_item_tax_template(ctx, group_doc.taxes, out)
		if item_tax_template:
			return item_tax_template
		item_group = group_doc.parent_item_group
	return None


@erpnext.normalize_ctx_input(ItemDetailsCtx)
def _get_item_tax_template(
	ctx: ItemDetailsCtx, taxes, out: frappe._dict | None = None, for_validate=False
) -> None | str | list[str]:
	"""
	Accesses:
	        ctx = {
	                "company": str
	                "bill_date": str
	                "transaction_date": str
	        "tax_category": None
	        "item_tax_template": None
	        }
	Passes:
	        ctx = {
	        "base_net_rate": float
	        }
	"""
	if out is None:
		out = frappe._dict()
	taxes = get_latest_item_taxes(get_applicable_item_taxes(ctx, taxes))
	category_templates = [
		tax.item_tax_template for tax in taxes if cstr(tax.tax_category) == cstr(ctx.get("tax_category"))
	]

	if for_validate:
		return category_templates

	# do not change if already a valid template
	if ctx.get("item_tax_template") in (category_templates or {t.item_tax_template for t in taxes}):
		out.item_tax_template = ctx.get("item_tax_template")
		return ctx.get("item_tax_template")

	if category_templates:
		out.item_tax_template = category_templates[0]
		return category_templates[0]
	return None


def get_applicable_item_taxes(ctx, taxes) -> list:
	validation_date = getdate(ctx.get("bill_date") or ctx.get("posting_date") or ctx.get("transaction_date"))
	applicable_taxes = []
	for tax in taxes:
		disabled, tax_company = frappe.get_cached_value(
			"Item Tax Template", tax.item_tax_template, ["disabled", "company"]
		)
		if (
			not disabled
			and tax_company == ctx["company"]
			and get_item_tax_valid_from(tax) <= validation_date
			and is_within_valid_range(ctx, tax)
		):
			applicable_taxes.append(tax)

	return applicable_taxes


def get_latest_item_taxes(taxes) -> list:
	latest_priority = {}
	latest_taxes = []
	for tax in sorted(taxes, key=get_item_tax_priority, reverse=True):
		priority = get_item_tax_priority(tax)
		key = (tax.get("parenttype"), tax.get("parent"), cstr(tax.tax_category))
		if latest_priority.setdefault(key, priority) == priority:
			latest_taxes.append(tax)

	return latest_taxes


def get_item_tax_priority(tax) -> tuple:
	return get_item_tax_valid_from(tax), flt(tax.maximum_net_rate) > 0


def get_item_tax_valid_from(tax) -> datetime.date:
	return getdate(tax.valid_from) if tax.valid_from else datetime.date.min


@erpnext.normalize_ctx_input(ItemDetailsCtx)
def is_within_valid_range(ctx: ItemDetailsCtx, tax) -> bool:
	"""
	Accesses:
	        ctx = {
	        "base_net_rate": float
	        }
	"""

	if not flt(tax.maximum_net_rate):
		# No range specified, just ignore
		return True
	elif flt(tax.minimum_net_rate) <= flt(ctx.get("base_net_rate")) <= flt(tax.maximum_net_rate):
		return True

	return False


@frappe.whitelist()
def get_item_tax_map(*, doc: str | dict | Document, tax_template: str | None = None, as_json: bool = True):
	if tax_template:
		erpnext.require_permission("Item Tax Template", tax_template, "select")

	return _get_item_tax_map(doc=doc, tax_template=tax_template, as_json=as_json)


def _get_item_tax_map(*, doc: str | dict | Document, tax_template: str | None = None, as_json: bool = True):
	doc = parse_json(doc)
	item_tax_map = {}
	for t in (t for t in (doc.get("taxes") or []) if not t.get("set_by_item_tax_template")):
		item_tax_map[t.get("account_head")] = t.get("rate")

	if tax_template:
		template = frappe.get_cached_doc("Item Tax Template", tax_template)
		for d in template.taxes:
			if frappe.get_cached_value("Account", d.tax_type, "company") == doc.get("company"):
				if d.get("not_applicable"):
					item_tax_map[d.tax_type] = NOT_APPLICABLE_TAX
				else:
					item_tax_map[d.tax_type] = d.tax_rate

	return json.dumps(item_tax_map) if as_json else item_tax_map


@frappe.whitelist()
@erpnext.normalize_ctx_input(ItemDetailsCtx)
def calculate_service_end_date(ctx: ItemDetailsCtx, item: Document | None = None):
	_preprocess_ctx(ctx)
	if not item:
		if not isinstance(ctx.item_code, str):
			frappe.throw(_("Invalid Item Code"))
		item = frappe.get_cached_doc("Item", ctx.item_code)

	doctype = ctx.parenttype or ctx.doctype
	if doctype == "Sales Invoice":
		enable_deferred = "enable_deferred_revenue"
		no_of_months = "no_of_months"
		account = "deferred_revenue_account"
	else:
		enable_deferred = "enable_deferred_expense"
		no_of_months = "no_of_months_exp"
		account = "deferred_expense_account"

	service_start_date = ctx.service_start_date if ctx.service_start_date else ctx.transaction_date
	months = cint(item.get(no_of_months))
	service_end_date = add_months(service_start_date, months)
	# The end date is inclusive, so 12 months from 1 Apr end on 31 Mar.
	if months > 0:
		service_end_date = add_days(service_end_date, -1)
	deferred_detail = {"service_start_date": service_start_date, "service_end_date": service_end_date}
	deferred_detail[enable_deferred] = item.get(enable_deferred)
	deferred_detail[account] = get_default_deferred_account(ctx, item, fieldname=account)

	return deferred_detail


def get_default_income_account(ctx: frappe._dict, item, item_group, brand):
	return (
		item.get("income_account")
		or item_group.get("income_account")
		or brand.get("income_account")
		or ctx.income_account
	)


def get_default_inventory_account(ctx: frappe._dict, item, item_group, brand):
	if not frappe.get_cached_value("Company", ctx.company, "enable_item_wise_inventory_account"):
		return None

	return (
		ctx.inventory_account
		or item.get("default_inventory_account")
		or item_group.get("default_inventory_account")
		or brand.get("default_inventory_account")
	)


def get_default_expense_account(ctx: frappe._dict, item, item_group, brand):
	if ctx.get("doctype") in ["Sales Invoice", "Delivery Note"]:
		expense_account = (
			item.get("default_cogs_account")
			or item_group.get("default_cogs_account")
			or brand.get("default_cogs_account")
		)

		if not expense_account:
			expense_account = get_default_account(ctx.company, COST_OF_GOODS_SOLD)

		if expense_account:
			return expense_account

	return (
		item.get("expense_account")
		or item_group.get("expense_account")
		or brand.get("expense_account")
		or ctx.expense_account
	)


def get_provisional_account(ctx: frappe._dict, item, item_group, brand):
	return (
		item.get("default_provisional_account")
		or item_group.get("default_provisional_account")
		or brand.get("default_provisional_account")
		or ctx.default_provisional_account
	)


def get_default_discount_account(ctx: frappe._dict, item, item_group, brand):
	return (
		item.get("default_discount_account")
		or item_group.get("default_discount_account")
		or brand.get("default_discount_account")
		or ctx.discount_account
	)


def get_default_deferred_account(ctx: frappe._dict, item, fieldname=None):
	if item.get("enable_deferred_revenue") or item.get("enable_deferred_expense"):
		purpose = DEFERRED_REVENUE if fieldname == "deferred_revenue_account" else DEFERRED_EXPENSE
		return (
			get_item_defaults(ctx.item_code, ctx.company).get(fieldname)
			or get_item_group_defaults(ctx.item_code, ctx.company).get(fieldname)
			or get_brand_defaults(ctx.item_code, ctx.company).get(fieldname)
			or ctx.get(fieldname)
			# calculate_service_end_date gets a child row from the form, without a company
			or (ctx.company and get_default_account(ctx.company, purpose))
		)
	else:
		return None


@erpnext.normalize_ctx_input(ItemDetailsCtx)
def get_default_cost_center(ctx: ItemDetailsCtx, item=None, item_group=None, brand=None, company=None):
	cost_center = None

	if not company and ctx.get("company"):
		company = ctx.get("company")

	if ctx.get("project"):
		cost_center = frappe.db.get_value("Project", ctx.get("project"), "cost_center", cache=True)

	if not cost_center and (item and item_group and brand):
		if ctx.get("customer"):
			cost_center = (
				item.get("selling_cost_center")
				or item_group.get("selling_cost_center")
				or brand.get("selling_cost_center")
			)
		else:
			cost_center = (
				item.get("buying_cost_center")
				or item_group.get("buying_cost_center")
				or brand.get("buying_cost_center")
			)

	elif not cost_center and ctx.get("item_code") and company:
		for method in ["get_item_defaults", "get_item_group_defaults", "get_brand_defaults"]:
			path = f"erpnext.stock.get_item_details.{method}"
			data = frappe.get_attr(path)(ctx.get("item_code"), company)

			if data and (data.selling_cost_center or data.buying_cost_center):
				if ctx.get("customer") and data.selling_cost_center:
					return data.selling_cost_center

				elif ctx.get("supplier") and data.buying_cost_center:
					return data.buying_cost_center

				return data.selling_cost_center or data.buying_cost_center

	if not cost_center and ctx.get("cost_center"):
		cost_center = ctx.get("cost_center")

	if company and cost_center and frappe.get_cached_value("Cost Center", cost_center, "company") != company:
		return None

	if not cost_center and company:
		cost_center = frappe.get_cached_value("Company", company, "cost_center")

	return cost_center


def get_default_supplier(_ctx: frappe._dict, item, item_group, brand):
	return item.get("default_supplier") or item_group.get("default_supplier") or brand.get("default_supplier")


def get_price_list_rate(ctx: frappe._dict, item_doc, out: frappe._dict = None):
	if out is None:
		out = frappe._dict()

	meta = frappe.get_meta(ctx.parenttype or ctx.doctype)

	if meta.get_field("currency") or ctx.get("currency"):
		if not ctx.price_list_currency or not ctx.plc_conversion_rate:
			# if currency and plc_conversion_rate exist then
			# `get_price_list_currency_and_exchange_rate` has already been called
			pl_details = get_price_list_currency_and_exchange_rate(ctx)
			ctx.update(pl_details)

		if meta.get_field("currency"):
			validate_conversion_rate(ctx, meta)

		# Transactions have no field for this flag, so item rows must read it from the Price List
		if ctx.get("price_list_uom_dependant") is None and ctx.price_list:
			ctx.price_list_uom_dependant = frappe.get_cached_value(
				"Price List", ctx.price_list, "price_not_uom_dependent"
			)

		price_list_rate = get_price_list_rate_for(ctx, item_doc.name)

		# variant
		if price_list_rate is None and item_doc.variant_of:
			price_list_rate = get_price_list_rate_for(ctx, item_doc.variant_of)

		# insert in database
		if price_list_rate is None or frappe.get_cached_value(
			"Stock Settings", "Stock Settings", "update_existing_price_list_rate"
		):
			insert_item_price(ctx)

		if price_list_rate is None:
			return out

		# the price list exchange rate is needed only once a price comes from the list
		if meta.get_field("currency"):
			validate_price_list_conversion_rate(ctx, meta)

		out.price_list_rate = flt(price_list_rate) * flt(ctx.plc_conversion_rate) / flt(ctx.conversion_rate)

		if frappe.db.get_single_value("Buying Settings", "disable_last_purchase_rate"):
			return out

		if not ctx.is_internal_supplier and not out.price_list_rate and ctx.transaction_type == "buying":
			from erpnext.stock.doctype.item.item import get_last_purchase_details

			out.update(
				get_last_purchase_details(item_doc.name, ctx.name, ctx.conversion_rate, ctx.conversion_factor)
			)
			# a Rate pricing rule replaces this price list rate, so it drops the discount carried with it
			ctx.has_last_purchase_discount = bool(out.get("discount_amount"))

	return out


def get_item_prices_to_auto_update(ctx):
	ip = frappe.qb.DocType("Item Price")
	query = (
		frappe.qb.from_(ip)
		.select(ip.name, ip.price_list_rate, ip.valid_from, ip.valid_upto)
		.where(
			(ip.item_code == ctx.item_code)
			& (ip.price_list == ctx.price_list)
			& (ip.currency == ctx.currency)
			& (ip.uom == ctx.stock_uom)
		)
	)

	for fieldname in ("customer", "supplier", "batch_no"):
		query = query.where(IfNull(ip[fieldname], "").isin(["", cstr(ctx.get(fieldname))]))
		query = query.orderby(IfNull(ip[fieldname], ""), order=frappe.qb.desc)

	return (
		query.orderby(ip.valid_from.isnull(), order=frappe.qb.asc)
		.orderby(ip.valid_from, order=frappe.qb.desc)
		.orderby(ip.creation, order=frappe.qb.desc)
	).run(as_dict=True)


def insert_item_price(ctx: frappe._dict):
	"""Insert Item Price if Price List and Price List Rate are specified and currency is the same"""
	if not ctx.price_list or not ctx.rate or ctx.is_internal_supplier or ctx.is_internal_customer:
		return

	stock_settings = frappe.get_cached_doc("Stock Settings")

	if (
		not frappe.db.get_value("Price List", ctx.price_list, "currency", cache=True) == ctx.currency
		or not stock_settings.auto_insert_price_list_rate_if_missing
		or not frappe.has_permission("Item Price", "write")
	):
		return

	transaction_date = (
		getdate(ctx.get("posting_date") or ctx.get("transaction_date") or ctx.get("posting_datetime"))
		or getdate()
	)

	item_prices = get_item_prices_to_auto_update(ctx)
	item_price = next(
		(
			row
			for row in item_prices
			if (not row.valid_from or getdate(row.valid_from) <= transaction_date)
			and (not row.valid_upto or getdate(row.valid_upto) >= transaction_date)
		),
		item_prices[0] if item_prices else None,
	)

	update_based_on_price_list_rate = stock_settings.update_price_list_based_on == "Price List Rate"

	if item_price and item_price.name:
		if not stock_settings.update_existing_price_list_rate:
			return

		rate_to_consider = flt(ctx.price_list_rate) if update_based_on_price_list_rate else flt(ctx.rate)
		price_list_rate = _get_stock_uom_rate(rate_to_consider, ctx)

		if not price_list_rate or item_price.price_list_rate == price_list_rate:
			return

		is_price_valid_for_transaction = (
			not item_price.valid_from or getdate(item_price.valid_from) <= transaction_date
		) and (not item_price.valid_upto or getdate(item_price.valid_upto) >= transaction_date)
		if is_price_valid_for_transaction:
			frappe.db.set_value("Item Price", item_price.name, "price_list_rate", price_list_rate)
			frappe.msgprint(
				_("Item Price updated for {0} in Price List {1}").format(ctx.item_code, ctx.price_list),
				alert=True,
			)
		else:
			# if price is not valid for the transaction date, insert a new price list rate with updated price and future validity

			item_price = frappe.new_doc(
				"Item Price",
				item_code=ctx.item_code,
				price_list_rate=price_list_rate,
				currency=ctx.currency,
				uom=ctx.stock_uom,
				price_list=ctx.price_list,
				valid_from=transaction_date,
			)
			item_price.insert()
			frappe.msgprint(
				_("Item Price added for {0} in Price List - {1}").format(
					get_link_to_form("Item", ctx.item_code), ctx.price_list
				),
				alert=True,
			)
	else:
		rate_to_consider = (
			(flt(ctx.price_list_rate) or flt(ctx.rate)) if update_based_on_price_list_rate else flt(ctx.rate)
		)
		price_list_rate = _get_stock_uom_rate(rate_to_consider, ctx)

		item_price = frappe.get_doc(
			{
				"doctype": "Item Price",
				"price_list": ctx.price_list,
				"item_code": ctx.item_code,
				"currency": ctx.currency,
				"price_list_rate": price_list_rate,
				"uom": ctx.stock_uom,
				"valid_from": transaction_date,
			}
		)
		item_price.insert()
		frappe.msgprint(
			_("Item Price added for {0} in Price List - {1}").format(
				get_link_to_form("Item", ctx.item_code), ctx.price_list
			),
			alert=True,
		)


def _get_stock_uom_rate(rate: float, ctx: frappe._dict):
	return rate / ctx.conversion_factor if ctx.conversion_factor else rate


def get_item_price(
	pctx: frappe._dict, item_code, ignore_party=False, force_batch_no=False, limit=1
) -> list[dict]:
	"""
	Get name, price_list_rate from Item Price based on conditions
	        Check if the desired qty is within the increment of the packing list.
	:param pctx: dict (or frappe._dict) with mandatory fields price_list, uom
	        optional fields transaction_date, customer, supplier
	:param item_code: str, Item Doctype field item_code
	"""
	ip = frappe.qb.DocType("Item Price")
	query = (
		frappe.qb.from_(ip)
		.select(ip.name, ip.price_list_rate, ip.uom, ip.packing_unit, ip.customer, ip.supplier)
		.where(
			(ip.item_code == item_code)
			& (ip.price_list == pctx.price_list)
			& (IfNull(ip.uom, "").isin(["", pctx.uom]))
		)
	)

	if limit:
		query = query.limit(limit)

	if force_batch_no:
		query = query.where(ip.batch_no == pctx.batch_no)
	else:
		query = query.where(IfNull(ip.batch_no, "").isin(["", pctx.batch_no]))

	if not ignore_party:
		query = apply_item_price_party_filter(query, ip, pctx)

	if pctx.transaction_date:
		query = query.where(
			(IfNull(ip.valid_from, "2000-01-01") <= pctx.transaction_date)
			& (IfNull(ip.valid_upto, "2500-12-31") >= pctx.transaction_date)
		)

	return apply_item_price_order(query, ip).run(as_dict=True)


def apply_item_price_party_filter(query, ip, pctx):
	without_party = (IfNull(ip.customer, "") == "") & (IfNull(ip.supplier, "") == "")

	if pctx.customer:
		return query.where((ip.customer == pctx.customer) | without_party).orderby(
			IfNull(ip.customer, ""), order=frappe.qb.desc
		)

	if pctx.supplier:
		return query.where((ip.supplier == pctx.supplier) | without_party).orderby(
			IfNull(ip.supplier, ""), order=frappe.qb.desc
		)

	return query.where(without_party)


def apply_item_price_order(query, ip):
	# Final unique tiebreaker: rows tied on every sort key above (same valid_from/batch/uom/party)
	# would otherwise be picked arbitrarily -- MariaDB and Postgres can differ. Pin the pick.
	return (
		query.orderby(IfNull(ip.batch_no, ""), order=frappe.qb.desc)
		.orderby(ip.valid_from.isnull(), order=frappe.qb.asc)
		.orderby(ip.valid_from, order=frappe.qb.desc)
		.orderby(ip.uom, order=frappe.qb.desc)
		.orderby(ip.name, order=frappe.qb.desc)
	)


@frappe.whitelist()
@erpnext.normalize_ctx_input(ItemDetailsCtx)
def get_batch_based_item_price(ctx: ItemDetailsCtx, item_code: str):
	validate_pricing_context(ctx)
	return _get_batch_based_item_price(ctx, item_code)


@erpnext.normalize_ctx_input(ItemDetailsCtx)
def _get_batch_based_item_price(ctx: ItemDetailsCtx, item_code: str):
	item_price = get_item_price(ctx, item_code, force_batch_no=True)
	if not item_price:
		item_price = get_item_price(ctx, item_code, ignore_party=True, force_batch_no=True)

	is_free_item = ctx.get("items", [{}])[0].get("is_free_item")

	if item_price and item_price[0].uom == ctx.uom and not is_free_item:
		return item_price[0].price_list_rate

	return 0.0


@erpnext.normalize_ctx_input(ItemDetailsCtx)
def get_price_list_rate_for(ctx: ItemDetailsCtx, item_code: str):
	"""
	:param customer: link to Customer DocType
	:param supplier: link to Supplier DocType
	:param price_list: str (Standard Buying or Standard Selling)
	:param item_code: str, Item Doctype field item_code
	:param qty: Desired Qty
	:param transaction_date: Date of the price
	"""
	doctype = ctx.get("parenttype") or (ctx.get("doctype") or "").removesuffix(" Item")
	pctx = frappe._dict(
		{
			"item_code": item_code,
			"price_list": ctx.get("price_list"),
			"customer": None if doctype in SUPPLIER_PRICE_DOCTYPES else ctx.get("customer"),
			"supplier": ctx.get("supplier"),
			"uom": ctx.get("uom"),
			"transaction_date": ctx.get("transaction_date"),
			"batch_no": ctx.get("batch_no"),
		}
	)

	item_price_data = 0
	price_list_rate = get_item_price(pctx, item_code, limit=None)
	if price_list_rate:
		if desired_qty := ctx.get("qty"):
			item_price_data = get_prices_fitting_packing_unit(price_list_rate, desired_qty)
			if not is_party_price(item_price_data):
				item_price_data = get_party_price_in_stock_uom(ctx, pctx, item_code) or item_price_data
	else:
		# Without ignore_party this repeats the query above, which found nothing
		general_price_list_rate = ctx.get("ignore_party") and get_item_price(
			pctx, item_code, ignore_party=True
		)

		if not general_price_list_rate and ctx.get("uom") != ctx.get("stock_uom"):
			pctx.uom = ctx.get("stock_uom")
			general_price_list_rate = get_item_price(pctx, item_code, ignore_party=ctx.get("ignore_party"))

		if general_price_list_rate:
			item_price_data = general_price_list_rate

	if item_price_data:
		if item_price_data[0].uom == ctx.get("uom"):
			return item_price_data[0].price_list_rate
		elif not ctx.get("price_list_uom_dependant"):
			return flt(item_price_data[0].price_list_rate * flt(ctx.get("conversion_factor", 1)))
		else:
			return item_price_data[0].price_list_rate


def get_party_price_in_stock_uom(ctx, pctx, item_code):
	"""A party's own price in the stock UOM comes before a general price in the row UOM."""
	if not (pctx.customer or pctx.supplier) or ctx.get("uom") == ctx.get("stock_uom"):
		return None

	prices = get_item_price(frappe._dict(pctx, uom=ctx.get("stock_uom")), item_code, limit=None)
	stock_qty = flt(flt(ctx.get("qty")) * flt(ctx.get("conversion_factor", 1)), get_stock_qty_precision(ctx))
	prices = get_prices_fitting_packing_unit(prices, stock_qty)
	return prices if is_party_price(prices) else None


def get_stock_qty_precision(ctx) -> int:
	# apply_price_list passes the row doctype, get_item_details the parent
	doctype = ctx.get("doctype")
	if doctype and not frappe.get_meta(doctype).istable:
		doctype = f"{doctype} Item"

	if (
		doctype
		and frappe.db.exists("DocType", doctype, cache=True)
		and frappe.get_meta(doctype).has_field("stock_qty")
	):
		return frappe.get_precision(doctype, "stock_qty")
	return frappe.get_precision("Item Price", "packing_unit")


def is_party_price(item_prices):
	return bool(item_prices) and bool(item_prices[0].customer or item_prices[0].supplier)


def get_prices_fitting_packing_unit(item_prices, desired_qty):
	for item_price in item_prices:
		# a qty that rounds to 0 fits no packing unit
		if not item_price.packing_unit or (
			flt(desired_qty) and flt(desired_qty) % flt(item_price.packing_unit) == 0
		):
			return [item_price]

	return []


def check_packing_list(price_list_rate_name, desired_qty, item_code):
	"""
	Check if the desired qty is within the increment of the packing list.
	:param price_list_rate_name: Name of Item Price
	:param desired_qty: Desired Qt
	:param item_code: str, Item Doctype field item_code
	:param qty: Desired Qt
	"""

	flag = True
	if packing_unit := frappe.db.get_value("Item Price", price_list_rate_name, "packing_unit", cache=True):
		packing_increment = desired_qty % packing_unit

		if packing_increment != 0:
			flag = False

	return flag


def validate_conversion_rate(ctx: frappe._dict, meta):
	from erpnext.controllers.accounts_controller import validate_conversion_rate

	company_currency = frappe.get_cached_value("Company", ctx.company, "default_currency")
	if not ctx.conversion_rate and ctx.currency == company_currency:
		ctx.conversion_rate = 1.0

	if not ctx.ignore_conversion_rate and ctx.conversion_rate == 1 and ctx.currency != company_currency:
		exchange_rate_side = (
			"for_selling" if (ctx.parenttype or ctx.doctype) in sales_doctypes else "for_buying"
		)
		ctx.conversion_rate = (
			get_exchange_rate(ctx.currency, company_currency, ctx.transaction_date, exchange_rate_side) or 1.0
		)

	# validate currency conversion rate
	validate_conversion_rate(
		ctx.currency,
		ctx.conversion_rate,
		meta.get_translated_label("conversion_rate"),
		ctx.company,
	)

	ctx.conversion_rate = flt(
		ctx.conversion_rate,
		get_field_precision(meta.get_field("conversion_rate"), frappe._dict({"fields": ctx})),
	)


def validate_price_list_conversion_rate(ctx: frappe._dict, meta):
	from erpnext.controllers.accounts_controller import validate_conversion_rate

	if not ctx.price_list_currency:
		throw(_("Price List Currency not selected"))

	validate_conversion_rate(
		ctx.price_list_currency,
		ctx.plc_conversion_rate,
		meta.get_translated_label("plc_conversion_rate"),
		ctx.company,
	)

	if meta.get_field("plc_conversion_rate"):
		ctx.plc_conversion_rate = flt(
			ctx.plc_conversion_rate,
			get_field_precision(meta.get_field("plc_conversion_rate"), frappe._dict({"fields": ctx})),
		)


def get_party_item_code(ctx: frappe._dict, item_doc, out: frappe._dict):
	if ctx.transaction_type == "selling" and ctx.customer:
		out.customer_item_code = None

		if ctx.quotation_to and ctx.quotation_to != "Customer":
			return

		customer_item_code = item_doc.get("customer_items", {"customer_name": ctx.customer})

		if customer_item_code:
			out.customer_item_code = customer_item_code[0].ref_code
		else:
			customer_group = frappe.get_cached_value("Customer", ctx.customer, "customer_group")
			customer_group_item_code = item_doc.get("customer_items", {"customer_group": customer_group})
			if customer_group_item_code and not customer_group_item_code[0].customer_name:
				out.customer_item_code = customer_group_item_code[0].ref_code

	if ctx.transaction_type == "buying" and ctx.supplier:
		item_supplier = item_doc.get("supplier_items", {"supplier": ctx.supplier})
		out.supplier_part_no = item_supplier[0].supplier_part_no if item_supplier else None


def get_tax_withholding_category(ctx: frappe._dict, item_doc, out: frappe._dict):
	"""
	Get tax withholding category for the item based on the transaction type and party.
	"""

	tax_withholding_category = None
	field = (
		"sales_tax_withholding_category"
		if ctx.transaction_type == "selling"
		else "purchase_tax_withholding_category"
	)

	if item_doc.get(field):
		tax_withholding_category = item_doc.get(field)
	elif ctx.transaction_type == "buying" and ctx.supplier:
		tax_withholding_category = frappe.get_cached_value(
			"Supplier", ctx.supplier, "tax_withholding_category"
		)
	elif ctx.transaction_type == "selling" and ctx.customer:
		tax_withholding_category = frappe.get_cached_value(
			"Customer", ctx.customer, "tax_withholding_category"
		)

	out.tax_withholding_category = tax_withholding_category


@erpnext.normalize_ctx_input(ItemDetailsCtx)
def get_pos_profile_item_details_(ctx: ItemDetailsCtx, company, pos_profile=None, update_data=False):
	res = frappe._dict()

	if not frappe.flags.pos_profile and not pos_profile:
		pos_profile = frappe.flags.pos_profile = get_pos_profile(company, ctx.pos_profile)

	if pos_profile:
		for fieldname in ("income_account", "cost_center", "warehouse", "expense_account"):
			if (not ctx.get(fieldname) or update_data) and pos_profile.get(fieldname):
				res[fieldname] = pos_profile.get(fieldname)

		if res.get("warehouse"):
			res.actual_qty = _get_bin_details(
				ctx.item_code, res.warehouse, include_child_warehouses=True
			).get("actual_qty")

	return res


@frappe.whitelist()
def get_pos_profile(company: str, pos_profile: str | None = None, user: str | None = None):
	if pos_profile:
		frappe.has_permission("POS Profile", "read", doc=pos_profile, throw=True)
		return frappe.get_cached_doc("POS Profile", pos_profile)

	if not user:
		user = frappe.session["user"]

	allowed_pos_profiles = frappe.get_list("POS Profile", pluck="name")

	if not allowed_pos_profiles:
		return None

	pf = frappe.qb.DocType("POS Profile")
	pfu = frappe.qb.DocType("POS Profile User")

	query = (
		frappe.qb.from_(pf)
		.left_join(pfu)
		.on(pf.name == pfu.parent)
		.select(pf.star)
		.where((pfu.user == user) & (pfu.default == 1))
		.where(pf.name.isin(allowed_pos_profiles))
	)

	if company:
		query = query.where(pf.company == company)

	pos_profile = query.run(as_dict=True)

	if not pos_profile and company:
		pos_profile = (
			frappe.qb.from_(pf)
			.left_join(pfu)
			.on(pf.name == pfu.parent)
			.select(pf.star)
			.where((pf.company == company) & (pf.disabled == 0))
			.where(pf.name.isin(allowed_pos_profiles))
		).run(as_dict=True)

	return pos_profile and pos_profile[0] or None


@frappe.whitelist()
def get_conversion_factor(item_code: str | None, uom: str, throw_if_missing: bool = False):
	item = frappe.get_cached_value(
		"Item", item_code, ["variant_of", "stock_uom", "is_stock_item"], as_dict=True
	)
	if not item_code or not item or uom == item.stock_uom:
		return {"conversion_factor": 1.0}

	item_codes = [item_code]
	if item.variant_of:
		item_codes.append(item.variant_of)

	parent = frappe.qb.DocType("Item")
	child = frappe.qb.DocType("UOM Conversion Detail")
	query = (
		frappe.qb.from_(parent)
		.join(child)
		.on(parent.name == child.parent)
		.select(child.conversion_factor)
		.where(parent.name.isin(item_codes) & (parent.stock_uom == item.stock_uom) & (child.uom == uom))
		.orderby(parent.has_variants)
		.limit(1)
	)
	conversion_factor = query.run(pluck="conversion_factor")

	if not conversion_factor:
		conversion_factor = get_uom_conv_factor(uom, item.stock_uom)
	else:
		conversion_factor = conversion_factor[0]

	if throw_if_missing and not conversion_factor and item.is_stock_item:
		throw(_("UOM {0} has no conversion factor in Item {1}.").format(uom, item_code))

	return {"conversion_factor": conversion_factor or 1.0}


@frappe.whitelist()
def get_projected_qty(item_code: str, warehouse: str):
	# record-level read on the item, matching what get_item_details() in this file already does.
	# Nothing in the tree calls this, so there is no caller whose roles constrain the choice.
	frappe.has_permission("Item", doc=item_code, throw=True)
	erpnext.require_user_permission("Warehouse", warehouse)

	return {
		"projected_qty": frappe.db.get_value(
			"Bin", {"item_code": item_code, "warehouse": warehouse}, "projected_qty"
		)
	}


@frappe.whitelist()
def get_bin_details(
	item_code: str, warehouse: str | None, company: str | None = None, include_child_warehouses: bool = False
):
	# `select`, not `read`: the selling/buying rows reach this with no Item read row
	frappe.has_permission("Item", ptype="select", throw=True)
	if warehouse:
		erpnext.require_user_permission("Warehouse", warehouse)

	return _get_bin_details(item_code, warehouse, company, include_child_warehouses)


def _get_bin_details(
	item_code: str, warehouse: str | None, company: str | None = None, include_child_warehouses: bool = False
):
	# no guard here: internal callers read the warehouse already on the document
	bin_details = {"projected_qty": 0, "actual_qty": 0, "reserved_qty": 0}

	if warehouse:
		from frappe.query_builder.functions import Coalesce, Sum

		from erpnext.stock.doctype.warehouse.warehouse import get_child_warehouses

		warehouses = get_child_warehouses(warehouse) if include_child_warehouses else [warehouse]

		bin = frappe.qb.DocType("Bin")
		bin_details = (
			frappe.qb.from_(bin)
			.select(
				Coalesce(Sum(bin.projected_qty), 0).as_("projected_qty"),
				Coalesce(Sum(bin.actual_qty), 0).as_("actual_qty"),
				Coalesce(Sum(bin.reserved_qty), 0).as_("reserved_qty"),
			)
			.where((bin.item_code == item_code) & (bin.warehouse.isin(warehouses)))
		).run(as_dict=True)[0]

	if company:
		bin_details["company_total_stock"] = get_company_total_stock(item_code, company)

	return bin_details


def get_company_total_stock(item_code, company):
	return get_company_total_stock_of_items([item_code], company).get(item_code)


def get_company_total_stock_of_items(item_codes, company):
	bin = frappe.qb.DocType("Bin")
	wh = frappe.qb.DocType("Warehouse")

	return dict(
		frappe.qb.from_(bin)
		.inner_join(wh)
		.on(bin.warehouse == wh.name)
		.select(bin.item_code, Sum(bin.actual_qty))
		.where((wh.company == company) & (bin.item_code.isin(item_codes)))
		.groupby(bin.item_code)
		.run()
	)


@frappe.whitelist()
def get_batch_qty(batch_no: str, warehouse: str, item_code: str):
	from erpnext.stock.doctype.batch import batch

	erpnext.require_user_permission("Warehouse", warehouse)
	if batch_no:
		return {"actual_batch_qty": batch.get_batch_qty(batch_no, warehouse)}


@frappe.whitelist()
@erpnext.normalize_ctx_input(ItemDetailsCtx)
def apply_price_list(ctx: ItemDetailsCtx, as_doc: bool = False, doc: Document | str | dict | None = None):
	validate_pricing_context(ctx)
	return _apply_price_list(ctx, as_doc, doc)


@erpnext.normalize_ctx_input(ItemDetailsCtx)
def _apply_price_list(ctx: ItemDetailsCtx, as_doc: bool = False, doc: Document | str | dict | None = None):
	"""Apply pricelist on a document-like dict object and return as
	{'parent': dict, 'children': list}

	:param ctx: See below
	:param as_doc: Updates value in the passed dict

	        ctx = {
	                "doctype": "",
	                "name": "",
	                "items": [{"doctype": "", "name": "", "item_code": "", "brand": "", "item_group": ""}, ...],
	                "conversion_rate": 1.0,
	                "selling_price_list": None,
	                "price_list_currency": None,
	                "price_list_uom_dependant": None,
	                "plc_conversion_rate": 1.0,
	                "doctype": "",
	                "name": "",
	                "supplier": None,
	                "transaction_date": None,
	                "conversion_rate": 1.0,
	                "buying_price_list": None,
	                "ignore_pricing_rule": 0/1
	        }
	"""
	from erpnext.accounts.doctype.pricing_rule.utils import add_removed_free_item_rules

	_preprocess_ctx(ctx)
	parent = get_price_list_currency_and_exchange_rate(ctx)
	ctx.update(parent)

	children = []

	if "items" in ctx:
		item_list = ctx.get("items")
		ctx.update(parent)
		ctx_copies = []

		for item in item_list:
			ctx_copy = get_pricing_row_args(ctx, item)
			row_name = item.get("child_docname") or item.get("name")
			if row_name:
				ctx_copy.child_docname = row_name
			item_details = apply_price_list_on_item(ctx_copy, doc=doc)
			if row_name:
				item_details["name"] = row_name
				item_details["child_docname"] = row_name
			children.append(item_details)
			ctx_copies.append(ctx_copy)

	if doc and not as_doc and ctx.get("items") and not ctx.get("ignore_pricing_rule"):
		doc_obj = _coerce_doc_for_pricing(doc)
		if doc_obj and doc_obj.get("items"):
			effective_items = []
			original_children = children.copy()
			for item, row_ctx, result in zip(item_list, ctx_copies, original_children, strict=True):
				row = frappe._dict(item)
				for field in (
					"price_list_rate",
					"uom",
					"conversion_factor",
					"stock_qty",
					"item_group",
					"brand",
				):
					value = result.get(field)
					if value is None:
						value = row_ctx.get(field)
					if value is not None:
						row[field] = value
				if row_ctx.child_docname:
					row.name = row.child_docname = row_ctx.child_docname
				if not row.stock_qty and row.qty:
					row.stock_qty = flt(row.qty) * (flt(row.conversion_factor) or 1)
				_prepare_independent_base_price(row, result, row_ctx.get("_pre_rule_price_list_rate"))
				effective_items.append(row)
			reprice_mixed_conditions_sibling_items(
				_header_pricing_args(ctx, doc_obj),
				doc_obj,
				effective_items,
				children,
				check_row_permissions=True,
			)
			for i, result in enumerate(original_children):
				if children[i] is not result:
					_sync_pricing_result(result, children[i], ctx_copies[i].get("_pre_rule_price_list_rate"))
					children[i] = result

	if as_doc:
		ctx.price_list_currency = (parent.price_list_currency,)
		ctx.plc_conversion_rate = parent.plc_conversion_rate
		if ctx.get("items"):
			for i, item in enumerate(ctx.get("items")):
				for fieldname in children[i]:
					# if the field exists in the original doc
					# update the value
					if fieldname in item and fieldname not in ("name", "doctype"):
						item[fieldname] = children[i][fieldname]
		return ctx
	else:
		for item, result in zip(ctx.get("items") or [], children, strict=False):
			add_removed_free_item_rules(result, item.get("pricing_rules"))
		return {"parent": parent, "children": children}


def apply_price_list_on_item(ctx, doc=None):
	item_doc = frappe.get_cached_doc("Item", ctx.item_code)
	ctx.conversion_factor = flt(ctx.conversion_factor) or get_conversion_factor(ctx.item_code, ctx.uom).get(
		"conversion_factor", 1
	)
	ctx.stock_qty = flt(ctx.qty) * flt(ctx.conversion_factor)

	source_row = get_rate_locked_source_row(ctx, doc)
	if source_row:
		item_details = frappe._dict()
		lock_source_rate(item_details, source_row)
	else:
		item_details = get_price_list_rate(ctx, item_doc)

	if not source_row:
		ctx["_pre_rule_price_list_rate"] = item_details.get("price_list_rate")
		if ctx["_pre_rule_price_list_rate"] is not None:
			ctx.price_list_rate = ctx["_pre_rule_price_list_rate"]
		item_details.update(get_pricing_rule_for_item(ctx, doc=doc))

	return item_details


def get_price_list_currency_and_exchange_rate(ctx: frappe._dict):
	if not ctx.price_list:
		return {}

	if ctx.doctype in sales_doctypes:
		ctx.update({"exchange_rate": "for_selling"})
	elif ctx.doctype in purchase_doctypes:
		ctx.update({"exchange_rate": "for_buying"})

	price_list_details = get_price_list_details(ctx.price_list)

	price_list_currency = price_list_details.get("currency")
	price_list_uom_dependant = price_list_details.get("price_not_uom_dependent")

	plc_conversion_rate = ctx.plc_conversion_rate
	company_currency = get_company_currency(ctx.company)

	if (not plc_conversion_rate) or (
		price_list_currency and ctx.price_list_currency and price_list_currency != ctx.price_list_currency
	):
		# cksgb 19/09/2016: added args.transaction_date as posting_date argument for get_exchange_rate
		plc_conversion_rate = (
			get_exchange_rate(price_list_currency, company_currency, ctx.transaction_date, ctx.exchange_rate)
			or plc_conversion_rate
		)

	if not plc_conversion_rate and price_list_currency == ctx.currency:
		plc_conversion_rate = ctx.conversion_rate

	return frappe._dict(
		{
			"price_list_currency": price_list_currency,
			"price_list_uom_dependant": price_list_uom_dependant,
			# left at 0 when no rate is found, so that validate_price_list_conversion_rate asks for it
			"plc_conversion_rate": flt(plc_conversion_rate),
		}
	)


@frappe.whitelist()
def get_default_bom(item_code: str | None = None):
	def _get_bom(item):
		bom = frappe.get_all("BOM", dict(item=item, is_active=True, is_default=True, docstatus=1), limit=1)
		return bom[0].name if bom else None

	if not item_code:
		return

	bom_name = _get_bom(item_code)

	template_item = frappe.db.get_value("Item", item_code, "variant_of")
	if not bom_name and template_item:
		bom_name = _get_bom(template_item)

	return bom_name


@frappe.whitelist()
def get_valuation_rate(item_code: str, company: str, warehouse: str | None = None):
	"""Whitelisted entry point: authorise the item, then return its cost price."""
	frappe.has_permission("Item", doc=item_code, throw=True)
	frappe.has_permission("Company", doc=company, ptype="select", throw=True)

	if frappe.get_cached_value("Item", item_code, "is_stock_item"):
		warehouse = warehouse or get_default_warehouse(item_code, company)
		if warehouse:
			erpnext.require_user_permission("Warehouse", warehouse)

	return _get_valuation_rate(item_code, company, warehouse)


def get_default_warehouse(item_code: str, company: str) -> str | None:
	return (
		get_item_defaults(item_code, company).get("default_warehouse")
		or get_item_group_defaults(item_code, company).get("default_warehouse")
		or get_brand_defaults(item_code, company).get("default_warehouse")
	)


def _get_valuation_rate(item_code: str, company: str, warehouse: str | None = None):
	# no guard here: set_valuation_rate calls this for the item AND for every Product Bundle
	# component, and a caller entitled to the bundle is not necessarily entitled to each component
	if frappe.get_cached_value("Warehouse", warehouse, "is_group"):
		return {"valuation_rate": 0.0}

	item = get_item_defaults(item_code, company)
	if item.get("is_stock_item"):
		warehouse = warehouse or get_accessible_warehouse(get_default_warehouse(item_code, company))
		return frappe.db.get_value(
			"Bin", {"item_code": item_code, "warehouse": warehouse}, ["valuation_rate"], as_dict=True
		) or {"valuation_rate": item.get("valuation_rate") or 0}

	elif not item.get("is_stock_item"):
		pi_item = frappe.qb.DocType("Purchase Invoice Item")
		valuation_rate = (
			frappe.qb.from_(pi_item)
			.select(Sum(pi_item.base_net_amount) / NullIf(Sum(pi_item.qty * pi_item.conversion_factor), 0))
			.where((pi_item.docstatus == 1) & (pi_item.item_code == item_code))
		).run()

		if valuation_rate:
			return {"valuation_rate": valuation_rate[0][0] or 0.0}
	else:
		return {"valuation_rate": 0.0}


@frappe.whitelist()
def get_serial_no(_args: Any, serial_nos: list | None = None, sales_order: str | None = None):
	serial_nos = serial_nos or []
	return serial_nos


def update_party_blanket_order(ctx: frappe._dict, out: frappe._dict):
	if out["against_blanket_order"]:
		out.update(_get_blanket_order_details(ctx) or {"blanket_order": None, "blanket_order_rate": 0})


@frappe.whitelist()
@erpnext.normalize_ctx_input(ItemDetailsCtx)
def get_blanket_order_details(ctx: ItemDetailsCtx):
	validate_pricing_context(ctx)
	return _get_blanket_order_details(ctx)


@erpnext.normalize_ctx_input(ItemDetailsCtx)
def _get_blanket_order_details(ctx: ItemDetailsCtx):
	blanket_order_details = None

	if ctx.item_code:
		bo = frappe.qb.DocType("Blanket Order")
		bo_item = frappe.qb.DocType("Blanket Order Item")
		allowance = flt(
			frappe.db.get_single_value(
				"Selling Settings" if ctx.doctype in ("Sales Order", "Quotation") else "Buying Settings",
				"blanket_order_allowance",
			)
		)

		query = (
			frappe.qb.from_(bo)
			.from_(bo_item)
			.select(bo_item.rate.as_("blanket_order_rate"), bo.name.as_("blanket_order"))
			.where(
				(bo.company == ctx.company)
				& (bo_item.item_code == ctx.item_code)
				& (bo.docstatus == 1)
				& (bo.status != "Closed")
				& (bo_item.closed == 0)
				& (bo.name == bo_item.parent)
				& (bo_item.ordered_qty < bo_item.qty * (1 + allowance / 100))
			)
			.orderby(bo.to_date)
			.orderby(bo.name)
			.limit(1)
		)

		if ctx.doctype in ("Sales Order", "Quotation"):
			customer = ctx.customer
			if ctx.doctype == "Quotation":
				customer = get_existing_customer_name(ctx.quotation_to, ctx.party_name or ctx.customer)
			query = query.where((bo.blanket_order_type == "Selling") & (bo.customer == customer))
		elif ctx.doctype == "Purchase Order":
			query = query.where((bo.blanket_order_type == "Purchasing") & (bo.supplier == ctx.supplier))
		if ctx.blanket_order:
			query = query.where(bo.name == ctx.blanket_order)
		if ctx.currency:
			query = query.where(bo.currency == ctx.currency)
		if ctx.transaction_date:
			query = query.where((bo.from_date <= ctx.transaction_date) & (bo.to_date >= ctx.transaction_date))

		blanket_order_details = query.run(as_dict=True)
		blanket_order_details = blanket_order_details[0] if blanket_order_details else ""

	return blanket_order_details
