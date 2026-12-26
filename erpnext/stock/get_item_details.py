# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import datetime
import json
from collections.abc import Iterator

import frappe
from frappe import _, throw
from frappe.core.doctype.user_permission.user_permission import get_user_permissions
from frappe.model import child_table_fields, default_fields
from frappe.model.document import Document
from frappe.model.meta import get_field_precision
from frappe.model.utils import get_fetch_values
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import add_days, add_months, cint, cstr, flt, get_link_to_form, getdate, parse_json

import erpnext
from erpnext import get_company_currency
from erpnext.accounts.doctype.pricing_rule.pricing_rule import (
	get_pricing_rule_for_item,
	set_transaction_type,
	validate_pricing_context,
)
from erpnext.setup.doctype.brand.brand import get_brand_defaults
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.setup.utils import get_exchange_rate
from erpnext.stock.doctype.item.item import get_item_defaults, get_uom_conv_factor
from erpnext.stock.doctype.item_manufacturer.item_manufacturer import _get_item_manufacturer_part_no
from erpnext.stock.doctype.price_list.price_list import get_price_list_details

sales_doctypes = ["Quotation", "Sales Order", "Delivery Note", "Sales Invoice", "POS Invoice"]
purchase_doctypes = [
	"Material Request",
	"Supplier Quotation",
	"Purchase Order",
	"Purchase Receipt",
	"Purchase Invoice",
]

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

NOT_APPLICABLE_TAX = "N/A"


@frappe.whitelist()
def get_item_details(
	args: dict | str,
	doc: Document | dict | str | None = None,
	for_validate: bool | str | None = False,
	overwrite_warehouse: bool | str = True,
):
	args = frappe._dict(frappe.parse_json(args))
	validate_pricing_context(args)
	out = _get_item_details(args, doc, for_validate, overwrite_warehouse)
	for warehouse in (out.warehouse, args.warehouse):
		if warehouse:
			erpnext.require_user_permission("Warehouse", warehouse)

	return out


def _get_item_details(
	args: dict | str,
	doc: Document | dict | str | None = None,
	for_validate: bool | str | None = False,
	overwrite_warehouse: bool | str = True,
):
	"""
	args = {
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

	args = process_args(args)
	for_validate = process_string_args(for_validate)
	overwrite_warehouse = process_string_args(overwrite_warehouse)
	item = frappe.get_cached_doc("Item", args.item_code)
	# the supplier portal saves a Supplier Quotation with ignore_permissions
	is_portal_quotation = (
		isinstance(doc, Document) and doc.doctype == "Supplier Quotation" and doc.flags.ignore_permissions
	)
	if not is_portal_quotation:
		item.check_permission()
	validate_item_details(args, item)

	if isinstance(doc, str):
		doc = json.loads(doc)

	if doc:
		args["transaction_date"] = doc.get("transaction_date") or doc.get("posting_date")

		if doc.get("doctype") == "Purchase Invoice":
			args["bill_date"] = doc.get("bill_date")

	out = get_basic_details(args, item, overwrite_warehouse)

	get_item_tax_template(args, item, out)
	out["item_tax_rate"] = _get_item_tax_map(
		args.company,
		args.get("item_tax_template")
		if out.get("item_tax_template") is None
		else out.get("item_tax_template"),
		as_json=True,
	)

	get_party_item_code(args, item, out)

	if args.get("doctype") in ["Sales Order", "Quotation"]:
		set_valuation_rate(out, args)

	update_party_blanket_order(args, out)

	# Never try to find a customer price if customer is set in these Doctype
	current_customer = args.customer
	if args.get("doctype") in ["Purchase Order", "Purchase Receipt", "Purchase Invoice"]:
		args.customer = None

	source_row = get_rate_locked_source_row(args, doc)
	if source_row:
		lock_source_rate(out, source_row)
	else:
		out.update(get_price_list_rate(args, item))

		if (
			not out.price_list_rate
			and args.transaction_type == "selling"
			and frappe.get_single_value("Selling Settings", "fallback_to_default_price_list")
		):
			fallback_args = args.copy()
			fallback_args.price_list = frappe.get_single_value("Selling Settings", "selling_price_list")
			fallback_args.price_list_uom_dependant = None
			out.update(get_price_list_rate(fallback_args, item))

	args.customer = current_customer

	if args.customer and cint(args.is_pos):
		out.update(get_pos_profile_item_details(args.company, args, update_data=True))

	if item.is_stock_item:
		update_bin_details(args, out, doc)

	# update args with out, if key or value not exists
	for key, value in out.items():
		if args.get(key) is None:
			args[key] = value

	if not source_row:
		out.update(get_pricing_rule_for_item(args, doc=doc, for_validate=for_validate))

	if (
		frappe.db.get_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward")
		and not args.get("serial_and_batch_bundle")
		and (args.get("use_serial_batch_fields") or args.get("doctype") == "POS Invoice")
	):
		update_stock(args, out, doc, has_locked_rate=bool(source_row))

	if args.transaction_date and item.lead_time_days:
		out.schedule_date = out.lead_time_date = add_days(args.transaction_date, item.lead_time_days)

	if args.get("is_subcontracted"):
		out.bom = args.get("bom") or get_default_bom(args.item_code)

	if args.doctype == "Material Request":
		out.rate = args.rate or out.price_list_rate
		out.amount = flt(args.qty) * flt(out.rate)

	out = remove_standard_fields(out)
	return out


def remove_standard_fields(details):
	for key in child_table_fields + default_fields:
		details.pop(key, None)
	return details


@frappe.request_cache
def has_source_doc_permission(doctype: str, docname: str, user: str) -> bool:
	return frappe.has_permission(doctype, doc=docname, user=user)


def get_rate_locked_source_row(args, doc):
	"""Reads the source row from the DB, not the mutable target row, so an unsaved edit can't override the locked rate."""
	if isinstance(doc, str):
		doc = json.loads(doc)

	source_fields = maintain_same_rate_source_fields.get(args.parenttype or args.doctype)
	if not source_fields or not doc or args.get("is_return") or not maintain_same_rate_enabled(args, doc):
		return None

	row = (
		next((d for d in doc.get("items") or [] if d.get("name") == args.child_docname), None)
		if args.child_docname
		else args
	)
	if not row:
		return None

	for link_field, source_doctype in source_fields.items():
		if source_name := row.get(link_field):
			# don't leak another document's pricing to a caller without read access
			source = frappe.db.get_value(
				source_doctype, source_name, [*LOCKED_RATE_FIELDS, "parent", "parenttype"], as_dict=True
			)
			if source and has_source_doc_permission(source.parenttype, source.parent, frappe.session.user):
				return source
			return None
	return None


def maintain_same_rate_enabled(transaction_args, doc):
	is_internal_transfer = doc.get("represents_company") == doc.get("company")
	if (transaction_args.parenttype or transaction_args.doctype) in purchase_doctypes:
		if transaction_args.get("is_internal_supplier") and is_internal_transfer:
			return False
		return bool(cint(frappe.get_cached_value("Buying Settings", "Buying Settings", "maintain_same_rate")))

	if transaction_args.get("is_internal_customer") and is_internal_transfer:
		return False
	return bool(
		cint(frappe.get_cached_value("Selling Settings", "Selling Settings", "maintain_same_sales_rate"))
	)


def lock_source_rate(out, source_row):
	"""Copies the full pricing block so a manual discount or margin on the source row survives."""
	out.price_list_rate = flt(source_row.get("price_list_rate")) or flt(source_row.get("rate"))
	out.rate = flt(source_row.get("rate"))
	out.discount_percentage = flt(source_row.get("discount_percentage"))
	out.discount_amount = flt(source_row.get("discount_amount"))
	out.margin_type = source_row.get("margin_type")
	out.margin_rate_or_amount = flt(source_row.get("margin_rate_or_amount"))


def set_valuation_rate(out, args):
	from erpnext.stock.doctype.packed_item.packed_item import get_component_stock_qty_per_unit

	if frappe.db.exists("Product Bundle", {"name": args.item_code, "disabled": 0}, cache=True):
		valuation_rate = 0.0
		bundled_items = frappe.get_doc("Product Bundle", args.item_code)

		for bundle_item in bundled_items.items:
			valuation_rate += flt(
				_get_valuation_rate(bundle_item.item_code, args.company, out.get("warehouse")).get(
					"valuation_rate"
				)
				* get_component_stock_qty_per_unit(bundle_item, None)
			)

		out.update({"valuation_rate": valuation_rate})

	else:
		out.update(_get_valuation_rate(args.item_code, args.company, out.get("warehouse")))


def update_bin_details(args, out, doc):
	if args.get("doctype") == "Material Request" and args.get("material_request_type") == "Material Transfer":
		# Source Warehouse ignores user permissions, so hide only the stock of one the user cannot see
		is_permitted = erpnext._is_within_user_permissions("Warehouse", args.get("from_warehouse"))
		out.update(_get_bin_details(args.item_code, args.get("from_warehouse") if is_permitted else None))

	elif out.get("warehouse"):
		company = args.company if needs_company_total_stock(args) else None
		bin_details = _get_bin_details(args.item_code, out.warehouse, company, include_child_warehouses=True)

		out.update(bin_details)


def needs_company_total_stock(args):
	if not args.get("child_doctype"):
		return True

	return frappe.get_meta(args.child_doctype).has_field("company_total_stock")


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
				"based_on": frappe.db.get_single_value("Stock Settings", "pick_serial_and_batch_based_on"),
				"qty": out.stock_qty,
			}
		)

		if out.has_serial_no:
			# the serial nos reserved for the Sales Order row, and their batch, are picked first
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

	if doc:
		kwargs["ignore_serial_nos"] = [*(kwargs.get("ignore_serial_nos") or []), *get_used_serial_nos(doc)]
	serial_nos = get_serial_nos_for_outward(kwargs)
	out["serial_no"] = "\n".join(serial_nos[: cint(out.stock_qty)])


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
	"""Packed rows at the qty this save gives them; the rows of a removed bundle row are left out."""
	from erpnext.stock.doctype.packed_item.packed_item import get_kept_packed_items

	if not doc.get("packed_items"):
		return []

	if not isinstance(doc, Document):
		doc = frappe.get_doc(doc)

	precision = frappe.get_precision("Packed Item", "qty")
	return [
		frappe._dict(
			packed_row.as_dict(),
			qty=flt(qty_per_unit * get_bundle_row_stock_qty(item_row), precision),
		)
		for packed_row, item_row, qty_per_unit in get_kept_packed_items(doc)
	]


def get_bundle_row_stock_qty(item_row):
	"""The stock_qty set_qty_as_per_stock_uom gives a bundle row, which packing scales its components by."""
	stock_qty = get_row_stock_qty(item_row, item_row.item_code)
	if frappe.db.get_single_value("Stock Settings", "allow_to_edit_stock_uom_qty_for_sales"):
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
	"""Serial nos held by the rows of ``table``, or of the items and packed items."""
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	rows = doc.get(table) if table else [*doc.get("items"), *get_current_packed_items(doc)]
	used = set()
	for row in rows:
		if row.get("serial_no"):
			used.update(get_serial_nos(row.get("serial_no")))

	return used


def process_args(args):
	if isinstance(args, str):
		args = json.loads(args)

	args = frappe._dict(args)

	if not args.get("price_list"):
		args.price_list = args.get("selling_price_list") or args.get("buying_price_list")

	if not args.item_code and args.barcode:
		args.item_code = get_item_code(barcode=args.barcode)
	elif not args.item_code and args.serial_no:
		args.item_code = get_item_code(serial_no=args.serial_no)

	set_transaction_type(args)
	return args


def process_string_args(args):
	if isinstance(args, str):
		args = json.loads(args)
	return args


def get_item_code(barcode=None, serial_no=None):
	if barcode:
		item_code = frappe.db.get_value("Item Barcode", {"barcode": barcode}, fieldname=["parent"])
		if not item_code:
			frappe.throw(_("No Item with Barcode {0}").format(barcode))
	elif serial_no:
		item_code = frappe.db.get_value("Serial No", serial_no, "item_code")
		if not item_code:
			frappe.throw(_("No Item with Serial No {0}").format(serial_no))

	return item_code


def validate_item_details(args, item):
	if not args.company:
		throw(_("Please specify Company"))

	from erpnext.stock.doctype.item.item import validate_end_of_life

	validate_end_of_life(item.name, item.end_of_life, item.disabled)

	if cint(item.has_variants):
		msg = f"Item {item.name} is a template, please select one of its variants"

		throw(_(msg), title=_("Template Item Selected"))

	elif args.transaction_type == "buying" and args.doctype != "Material Request":
		if args.get("is_subcontracted"):
			if args.get("is_old_subcontracting_flow"):
				if item.is_sub_contracted_item != 1:
					throw(_("Item {0} must be a Sub-contracted Item").format(item.name))
			else:
				if item.is_stock_item:
					throw(_("Item {0} must be a Non-Stock Item").format(item.name))


def get_basic_details(args, item, overwrite_warehouse=True):
	"""
	:param args: {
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
		item = frappe.get_doc("Item", args.get("item_code"))

<<<<<<< HEAD
	if item.variant_of and not item.taxes and frappe.db.exists("Item Tax", {"parent": item.variant_of}):
		item.update_template_tables()

	item_defaults = get_item_defaults(item.name, args.company)
	item_group_defaults = get_item_group_defaults(item.name, args.company)
	brand_defaults = get_brand_defaults(item.name, args.company)
=======
	item_defaults = get_item_defaults(item.name, ctx.company)
	item_group_defaults = get_item_group_defaults(item.name, ctx.company)
	brand_defaults = get_brand_defaults(item.name, ctx.company)
>>>>>>> 4fe26ab (fix(stock): stop inheriting template item taxes at runtime for variants)

	defaults = frappe._dict(
		{
			"item_defaults": item_defaults,
			"item_group_defaults": item_group_defaults,
			"brand_defaults": brand_defaults,
		}
	)

	warehouse = get_item_warehouse(item, args, overwrite_warehouse, defaults)

	if args.get("doctype") == "Material Request" and not args.get("material_request_type"):
		args["material_request_type"] = frappe.db.get_value(
			"Material Request", args.get("name"), "material_request_type", cache=True
		)

	expense_account = None

	if item.is_fixed_asset:
		from erpnext.assets.doctype.asset.asset import get_asset_account, is_cwip_accounting_enabled

		if is_cwip_accounting_enabled(item.asset_category):
			expense_account = get_asset_account(
				"capital_work_in_progress_account",
				asset_category=item.asset_category,
				company=args.company,
			)
		elif args.get("doctype") in (
			"Purchase Invoice",
			"Purchase Receipt",
			"Purchase Order",
			"Material Request",
		):
			from erpnext.assets.doctype.asset_category.asset_category import get_asset_category_account

			expense_account = get_asset_category_account(
				fieldname="fixed_asset_account", item=args.item_code, company=args.company
			)

	# Set the UOM to the Default Sales UOM or Default Purchase UOM if configured in the Item Master
	if not args.get("uom"):
		if args.get("doctype") in sales_doctypes:
			args.uom = item.sales_uom if item.sales_uom else item.stock_uom
		elif (
			args.get("doctype")
			in ["Purchase Order", "Purchase Receipt", "Purchase Invoice", "Supplier Quotation"]
		) or (args.get("doctype") == "Material Request" and args.get("material_request_type") == "Purchase"):
			args.uom = item.purchase_uom if item.purchase_uom else item.stock_uom
		else:
			args.uom = item.stock_uom

	# Set stock UOM in args, so that it can be used while fetching item price
	args.stock_uom = item.stock_uom

	if args.get("batch_no") and item.name != frappe.get_cached_value("Batch", args.get("batch_no"), "item"):
		args["batch_no"] = ""

	out = frappe._dict(
		{
			"item_code": item.name,
			"item_name": item.item_name,
			"description": cstr(item.description).strip(),
			"image": cstr(item.image).strip(),
			"warehouse": warehouse,
			"income_account": get_default_income_account(
				args, item_defaults, item_group_defaults, brand_defaults
			),
			"expense_account": expense_account
			or get_default_expense_account(args, item_defaults, item_group_defaults, brand_defaults),
			"discount_account": get_default_discount_account(
				args, item_defaults, item_group_defaults, brand_defaults
			),
			"provisional_expense_account": get_provisional_account(
				args, item_defaults, item_group_defaults, brand_defaults
			),
			"cost_center": get_default_cost_center(args, item_defaults, item_group_defaults, brand_defaults),
			"has_serial_no": item.has_serial_no,
			"has_batch_no": item.has_batch_no,
			"batch_no": args.get("batch_no"),
			"uom": args.uom,
			"stock_uom": item.stock_uom,
			"min_order_qty": flt(item.min_order_qty) if args.doctype == "Material Request" else "",
			"qty": flt(args.qty) or 1.0,
			"stock_qty": flt(args.qty) or 1.0,
			"price_list_rate": 0.0,
			"base_price_list_rate": 0.0,
			"rate": 0.0,
			"base_rate": 0.0,
			"amount": 0.0,
			"base_amount": 0.0,
			"net_rate": 0.0,
			"net_amount": 0.0,
			"discount_percentage": 0.0,
			"discount_amount": flt(args.discount_amount) or 0.0,
			"update_stock": args.get("update_stock")
			if args.get("doctype") in ["Sales Invoice", "Purchase Invoice"]
			else 0,
			"delivered_by_supplier": item.delivered_by_supplier
			if args.get("doctype") in ["Sales Order", "Sales Invoice"]
			else 0,
			"is_fixed_asset": item.is_fixed_asset,
			"last_purchase_rate": item.last_purchase_rate if args.get("doctype") in ["Purchase Order"] else 0,
			"transaction_date": args.get("transaction_date"),
			"against_blanket_order": args.get("against_blanket_order"),
			"bom_no": item.get("default_bom"),
			"weight_per_unit": args.get("weight_per_unit") or item.get("weight_per_unit"),
			"weight_uom": args.get("weight_uom") or item.get("weight_uom"),
			"grant_commission": item.get("grant_commission"),
		}
	)

	default_supplier = get_default_supplier(args, item_defaults, item_group_defaults, brand_defaults)
	if default_supplier:
		out.supplier = default_supplier

	if item.get("enable_deferred_revenue") or item.get("enable_deferred_expense"):
		out.update(calculate_service_end_date(args, item))

	# calculate conversion factor
	if item.stock_uom == args.uom:
		out.conversion_factor = 1.0
	else:
		out.conversion_factor = args.conversion_factor or get_conversion_factor(
			item.name, args.uom, throw_if_missing=True
		).get("conversion_factor")

	args.conversion_factor = out.conversion_factor
	out.stock_qty = flt(
		out.qty * out.conversion_factor, frappe.get_precision(f"{args.doctype} Item", "stock_qty")
	)
	args.stock_qty = out.stock_qty

	# calculate last purchase rate
	if args.get("doctype") in purchase_doctypes and not frappe.db.get_single_value(
		"Buying Settings", "disable_last_purchase_rate"
	):
		from erpnext.buying.doctype.purchase_order.purchase_order import item_last_purchase_rate

		out.last_purchase_rate = item_last_purchase_rate(
			args.name, args.conversion_rate, item.name, out.conversion_factor
		)

	expense_account_field = "default_expense_account"
	if (
		item.is_stock_item
		and erpnext.is_perpetual_inventory_enabled(args.company)
		and (
			args.doctype == "Purchase Receipt"
			or (args.doctype == "Purchase Invoice" and args.get("update_stock"))
		)
	):
		expense_account_field = "stock_received_but_not_billed"

	# if default specified in item is for another company, fetch from company
	for d in [
		["Account", "income_account", "default_income_account"],
		["Account", "expense_account", expense_account_field],
		["Cost Center", "cost_center", "cost_center"],
		["Warehouse", "warehouse", ""],
	]:
		if not out[d[1]]:
			out[d[1]] = frappe.get_cached_value("Company", args.company, d[2]) if d[2] else None

	for fieldname in ("item_name", "item_group", "brand", "stock_uom"):
		out[fieldname] = item.get(fieldname)

	if args.get("manufacturer"):
		part_no = _get_item_manufacturer_part_no(args.get("item_code"), args.get("manufacturer"))
		if part_no:
			out["manufacturer_part_no"] = part_no
		else:
			out["manufacturer_part_no"] = None
			out["manufacturer"] = None
	else:
		data = frappe.get_value(
			"Item", item.name, ["default_item_manufacturer", "default_manufacturer_part_no"], as_dict=1
		)

		if data:
			out.update(
				{
					"manufacturer": data.default_item_manufacturer,
					"manufacturer_part_no": data.default_manufacturer_part_no,
				}
			)

	child_doctype = args.doctype + " Item"
	meta = frappe.get_meta(child_doctype)
	if meta.get_field("barcode"):
		update_barcode_value(out)

	if out.get("weight_per_unit"):
		out["total_weight"] = out.weight_per_unit * out.stock_qty

	return out


def get_item_warehouse(item, args, overwrite_warehouse, defaults=None):
	if not defaults:
		defaults = frappe._dict(
			{
				"item_defaults": get_item_defaults(item.name, args.company),
				"item_group_defaults": get_item_group_defaults(item.name, args.company),
				"brand_defaults": get_brand_defaults(item.name, args.company),
			}
		)

	if overwrite_warehouse or not args.warehouse:
		warehouse = (
			args.get("set_warehouse")
			or get_accessible_warehouse(
				defaults.item_defaults.get("default_warehouse"),
				defaults.item_group_defaults.get("default_warehouse"),
				defaults.brand_defaults.get("default_warehouse"),
			)
			or args.get("warehouse")
		)

	else:
		warehouse = args.get("warehouse")

	if not warehouse:
		default_warehouse = frappe.get_single_value("Stock Settings", "default_warehouse")
		if (
			default_warehouse
			and frappe.get_cached_value("Warehouse", default_warehouse, "company") == args.company
		):
			return get_accessible_warehouse(default_warehouse)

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
def get_item_tax_info(company, tax_category, item_codes, item_rates=None, item_tax_templates=None):
	out = {}

	if item_tax_templates is None:
		item_tax_templates = {}

	if item_rates is None:
		item_rates = {}

	if isinstance(item_codes, str):
		item_codes = json.loads(item_codes)

	if isinstance(item_rates, str):
		item_rates = json.loads(item_rates)

	if isinstance(item_tax_templates, str):
		item_tax_templates = json.loads(item_tax_templates)

	for item_code in item_codes:
		if not item_code or item_code[1] in out or not item_tax_templates.get(item_code[1]):
			continue

		if not isinstance(item_code[0], str):
			frappe.throw(_("Invalid Item Code"))

		out[item_code[1]] = {}
		item = frappe.get_cached_doc("Item", item_code[0])
		args = {
			"company": company,
			"tax_category": tax_category,
			"base_net_rate": item_rates.get(item_code[1]),
		}

		if item_tax_templates:
			args.update({"item_tax_template": item_tax_templates.get(item_code[1])})

		get_item_tax_template(args, item, out[item_code[1]])
		out[item_code[1]]["item_tax_rate"] = _get_item_tax_map(
			company, out[item_code[1]].get("item_tax_template"), as_json=True
		)

	for item_tax_template in {
		row.get("item_tax_template") for row in out.values() if row.get("item_tax_template")
	}:
		erpnext.require_permission("Item Tax Template", item_tax_template, "select")

	return out


# nosemgrep: frappe-semgrep-rules.rules.security.missing-argument-type-hint
@frappe.whitelist()
def get_item_tax_template(args, item=None, out=None):
	if isinstance(args, str):
		args = json.loads(args)

	if not item:
		if not args.get("item_code") or not isinstance(args.get("item_code"), str):
			frappe.throw(_("Item/Item Code required to get Item Tax Template."))
		else:
			item = frappe.get_cached_doc("Item", args.get("item_code"))

	item_tax_template = None
	if item.taxes:
		item_tax_template = _get_item_tax_template(args, item.taxes, out)

	if not item_tax_template:
		item_tax_template = _get_item_tax_template_from_item_group(args, item.item_group, out)

	if out and args.get("child_doctype") and item_tax_template:
		out.update(get_fetch_values(args.get("child_doctype"), "item_tax_template", item_tax_template))

	return item_tax_template


def _get_item_tax_template_from_item_group(args, item_group, out=None):
	"""Return the first tax template found walking up from `item_group` to the root."""
	while item_group:
		group_doc = frappe.get_cached_doc("Item Group", item_group)
		item_tax_template = _get_item_tax_template(args, group_doc.taxes, out)
		if item_tax_template:
			return item_tax_template
		item_group = group_doc.parent_item_group
	return None


def _get_item_tax_template(args, taxes, out=None, for_validate=False):
	if out is None:
		out = {}
	taxes = get_latest_item_taxes(get_applicable_item_taxes(args, taxes))
	category_templates = [
		tax.item_tax_template for tax in taxes if cstr(tax.tax_category) == cstr(args.get("tax_category"))
	]

	if for_validate:
		return category_templates

	# do not change if already a valid template
	if args.get("item_tax_template") in (category_templates or {t.item_tax_template for t in taxes}):
		out["item_tax_template"] = args.get("item_tax_template")
		return args.get("item_tax_template")

	if category_templates:
		out["item_tax_template"] = category_templates[0]
		return category_templates[0]
	return None


def get_applicable_item_taxes(args, taxes) -> list:
	validation_date = getdate(
		args.get("bill_date") or args.get("posting_date") or args.get("transaction_date")
	)
	applicable_taxes = []
	for tax in taxes:
		disabled, tax_company = frappe.get_cached_value(
			"Item Tax Template", tax.item_tax_template, ["disabled", "company"]
		)
		if (
			not disabled
			and tax_company == args["company"]
			and get_item_tax_valid_from(tax) <= validation_date
			and is_within_valid_range(args, tax)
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


def is_within_valid_range(args, tax):
	if not flt(tax.maximum_net_rate):
		# No range specified, just ignore
		return True
	elif flt(tax.minimum_net_rate) <= flt(args.get("base_net_rate")) <= flt(tax.maximum_net_rate):
		return True

	return False


@frappe.whitelist()
def get_item_tax_map(company, item_tax_template, as_json=True):
	if item_tax_template:
		erpnext.require_permission("Item Tax Template", item_tax_template, "select")

	return _get_item_tax_map(company, item_tax_template, as_json=as_json)


def _get_item_tax_map(company, item_tax_template, as_json=True):
	item_tax_map = {}
	if item_tax_template:
		template = frappe.get_cached_doc("Item Tax Template", item_tax_template)
		for d in template.taxes:
			if frappe.get_cached_value("Account", d.tax_type, "company") == company:
				if d.get("not_applicable"):
					item_tax_map[d.tax_type] = NOT_APPLICABLE_TAX
				else:
					item_tax_map[d.tax_type] = d.tax_rate

	return json.dumps(item_tax_map) if as_json else item_tax_map


@frappe.whitelist()
def calculate_service_end_date(args, item=None):
	args = process_args(args)
	if not isinstance(args.item_code, str):
		frappe.throw(_("Invalid Item Code"))
	if not item:
		item = frappe.get_cached_doc("Item", args.item_code)

	doctype = args.get("parenttype") or args.get("doctype")
	if doctype == "Sales Invoice":
		enable_deferred = "enable_deferred_revenue"
		no_of_months = "no_of_months"
		account = "deferred_revenue_account"
	else:
		enable_deferred = "enable_deferred_expense"
		no_of_months = "no_of_months_exp"
		account = "deferred_expense_account"

	service_start_date = args.service_start_date if args.service_start_date else args.transaction_date
	months = cint(item.get(no_of_months))
	service_end_date = add_months(service_start_date, months)
	# The end date is inclusive, so 12 months from 1 Apr end on 31 Mar.
	if months > 0:
		service_end_date = add_days(service_end_date, -1)
	deferred_detail = {"service_start_date": service_start_date, "service_end_date": service_end_date}
	deferred_detail[enable_deferred] = item.get(enable_deferred)
	deferred_detail[account] = get_default_deferred_account(args, item, fieldname=account)

	return deferred_detail


def get_default_income_account(args, item, item_group, brand):
	return (
		item.get("income_account")
		or item_group.get("income_account")
		or brand.get("income_account")
		or args.income_account
	)


def get_default_expense_account(args, item, item_group, brand):
	return (
		item.get("expense_account")
		or item_group.get("expense_account")
		or brand.get("expense_account")
		or args.expense_account
	)


def get_provisional_account(args, item, item_group, brand):
	return (
		item.get("default_provisional_account")
		or item_group.get("default_provisional_account")
		or brand.get("default_provisional_account")
		or args.default_provisional_account
	)


def get_default_discount_account(args, item, item_group, brand):
	return (
		item.get("default_discount_account")
		or item_group.get("default_discount_account")
		or brand.get("default_discount_account")
		or args.discount_account
	)


def get_default_deferred_account(args, item, fieldname=None):
	if item.get("enable_deferred_revenue") or item.get("enable_deferred_expense"):
		return (
			get_item_defaults(args.item_code, args.company).get(fieldname)
			or get_item_group_defaults(args.item_code, args.company).get(fieldname)
			or get_brand_defaults(args.item_code, args.company).get(fieldname)
			or args.get(fieldname)
			or frappe.get_cached_value("Company", args.company, "default_" + fieldname)
		)
	else:
		return None


def get_default_cost_center(args, item=None, item_group=None, brand=None, company=None):
	cost_center = None

	if not company and args.get("company"):
		company = args.get("company")

	if args.get("project"):
		cost_center = frappe.db.get_value("Project", args.get("project"), "cost_center", cache=True)

	if not cost_center and (item and item_group and brand):
		if args.get("customer"):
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

	elif not cost_center and args.get("item_code") and company:
		for method in ["get_item_defaults", "get_item_group_defaults", "get_brand_defaults"]:
			path = f"erpnext.stock.get_item_details.{method}"
			data = frappe.get_attr(path)(args.get("item_code"), company)

			if data and (data.selling_cost_center or data.buying_cost_center):
				if args.get("customer") and data.selling_cost_center:
					return data.selling_cost_center

				elif args.get("supplier") and data.buying_cost_center:
					return data.buying_cost_center

				return data.selling_cost_center or data.buying_cost_center

	if not cost_center and args.get("cost_center"):
		cost_center = args.get("cost_center")

	if company and cost_center and frappe.get_cached_value("Cost Center", cost_center, "company") != company:
		return None

	if not cost_center and company:
		cost_center = frappe.get_cached_value("Company", company, "cost_center")

	return cost_center


def get_default_supplier(args, item, item_group, brand):
	return item.get("default_supplier") or item_group.get("default_supplier") or brand.get("default_supplier")


def get_price_list_rate(args, item_doc, out=None):
	if out is None:
		out = frappe._dict()

	meta = frappe.get_meta(args.parenttype or args.doctype)

	if meta.get_field("currency") or args.get("currency"):
		is_exchange_rate_looked_up = not args.price_list_currency
		if is_exchange_rate_looked_up:
			args.update(get_price_list_currency_and_exchange_rate(args))

		if meta.get_field("currency"):
			validate_conversion_rate(args, meta)

		# Transactions have no field for this flag, so item rows must read it from the Price List
		if args.get("price_list_uom_dependant") is None and args.price_list:
			args.price_list_uom_dependant = frappe.get_cached_value(
				"Price List", args.price_list, "price_not_uom_dependent"
			)

		price_list_rate = get_item_or_template_rate(args, item_doc)

		# insert in database
		if price_list_rate is None or frappe.get_cached_value(
			"Stock Settings", "Stock Settings", "update_existing_price_list_rate"
		):
			insert_item_price(args)

		if price_list_rate is None:
			return out

		# the price list exchange rate is needed only once a price comes from the list
		if not args.plc_conversion_rate and not is_exchange_rate_looked_up:
			args.update(get_price_list_currency_and_exchange_rate(args))

		if meta.get_field("currency"):
			validate_price_list_conversion_rate(args, meta)

		out.price_list_rate = flt(price_list_rate) * flt(args.plc_conversion_rate) / flt(args.conversion_rate)

		if frappe.db.get_single_value("Buying Settings", "disable_last_purchase_rate"):
			return out

		if (
			not args.get("is_internal_supplier")
			and not out.price_list_rate
			and args.transaction_type == "buying"
		):
			from erpnext.stock.doctype.item.item import get_last_purchase_details

			out.update(
				get_last_purchase_details(
					item_doc.name, args.name, args.conversion_rate, args.conversion_factor
				)
			)
			# a Rate pricing rule replaces this price list rate, so it drops the discount carried with it
			args.has_last_purchase_discount = bool(out.get("discount_amount"))

	return out


def get_item_or_template_rate(args: frappe._dict, item_doc):
	price_list_rate = get_price_list_rate_for(args, item_doc.name)
	if price_list_rate is None and item_doc.variant_of:
		price_list_rate = get_price_list_rate_for(args, item_doc.variant_of)

	return price_list_rate


def get_item_prices_to_auto_update(args):
	ip = frappe.qb.DocType("Item Price")
	query = (
		frappe.qb.from_(ip)
		.select(ip.name, ip.price_list_rate, ip.valid_from, ip.valid_upto)
		.where(
			(ip.item_code == args.item_code)
			& (ip.price_list == args.price_list)
			& (ip.currency == args.currency)
			& (ip.uom == args.stock_uom)
		)
	)

	for fieldname in ("customer", "supplier", "batch_no"):
		query = query.where(IfNull(ip[fieldname], "").isin(["", cstr(args.get(fieldname))]))
		query = query.orderby(IfNull(ip[fieldname], ""), order=frappe.qb.desc)

	return (
		query.orderby(ip.valid_from.isnull(), order=frappe.qb.asc)
		.orderby(ip.valid_from, order=frappe.qb.desc)
		.orderby(ip.creation, order=frappe.qb.desc)
	).run(as_dict=True)


def insert_item_price(args):
	"""Insert Item Price if Price List and Price List Rate are specified and currency is the same"""
	if (
		not args.price_list
		or not args.rate
		or args.get("is_internal_supplier")
		or args.get("is_internal_customer")
	):
		return

	stock_settings = frappe.get_cached_doc("Stock Settings")

	if (
		not frappe.db.get_value("Price List", args.price_list, "currency", cache=True) == args.currency
		or not stock_settings.auto_insert_price_list_rate_if_missing
		or not frappe.has_permission("Item Price", "write")
	):
		return

	transaction_date = (
		getdate(args.get("posting_date") or args.get("transaction_date") or args.get("posting_datetime"))
		or getdate()
	)

	item_prices = get_item_prices_to_auto_update(args)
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

		rate_to_consider = flt(args.price_list_rate) if update_based_on_price_list_rate else flt(args.rate)
		price_list_rate = _get_stock_uom_rate(rate_to_consider, args)

		if not price_list_rate or item_price.price_list_rate == price_list_rate:
			return

		is_price_valid_for_transaction = (
			not item_price.valid_from or getdate(item_price.valid_from) <= transaction_date
		) and (not item_price.valid_upto or getdate(item_price.valid_upto) >= transaction_date)
		if is_price_valid_for_transaction:
			frappe.db.set_value("Item Price", item_price.name, "price_list_rate", price_list_rate)
			frappe.msgprint(
				_("Item Price updated for {0} in Price List {1}").format(
					get_link_to_form("Item", args.item_code), args.price_list
				),
				alert=True,
			)
		else:
			# if price is not valid for the transaction date, insert a new price list rate with updated price and future validity

			item_price = frappe.new_doc(
				"Item Price",
				item_code=args.item_code,
				price_list_rate=price_list_rate,
				currency=args.currency,
				uom=args.stock_uom,
				price_list=args.price_list,
				valid_from=transaction_date,
			)
			item_price.insert()
			frappe.msgprint(
				_("Item Price added for {0} in Price List - {1}").format(
					get_link_to_form("Item", args.item_code), args.price_list
				),
				alert=True,
			)
	else:
		rate_to_consider = (
			(flt(args.price_list_rate) or flt(args.rate))
			if update_based_on_price_list_rate
			else flt(args.rate)
		)
		price_list_rate = _get_stock_uom_rate(rate_to_consider, args)

		item_price = frappe.get_doc(
			{
				"doctype": "Item Price",
				"price_list": args.price_list,
				"item_code": args.item_code,
				"currency": args.currency,
				"price_list_rate": price_list_rate,
				"uom": args.stock_uom,
				"valid_from": transaction_date,
			}
		)
		item_price.insert()
		frappe.msgprint(
			_("Item Price added for {0} in Price List - {1}").format(
				get_link_to_form("Item", args.item_code), args.price_list
			),
			alert=True,
		)


def _get_stock_uom_rate(rate, args):
	return rate / args.conversion_factor if args.conversion_factor else rate


def get_item_price(args, item_code, ignore_party=False, force_batch_no=False) -> list[dict]:
	"""
	Get name, price_list_rate from Item Price based on conditions
	        Check if the desired qty is within the increment of the packing list.
	:param args: dict (or frappe._dict) with mandatory fields price_list, uom
	        optional fields transaction_date, customer, supplier
	:param item_code: str, Item Doctype field item_code
	"""

	ip = frappe.qb.DocType("Item Price")
	query = (
		frappe.qb.from_(ip)
		.select(ip.name, ip.price_list_rate, ip.uom, ip.packing_unit, ip.customer, ip.supplier)
		.where(
			(ip.item_code == item_code)
			& (ip.price_list == args.get("price_list"))
			& (IfNull(ip.uom, "").isin(["", args.get("uom")]))
		)
	)

	if force_batch_no:
		query = query.where(ip.batch_no == args.get("batch_no"))
	else:
		query = query.where(IfNull(ip.batch_no, "").isin(["", args.get("batch_no")]))

	if not ignore_party:
		if args.get("customer"):
			query = query.where(
				(ip.customer == args.get("customer"))
				| ((IfNull(ip.customer, "") == "") & (IfNull(ip.supplier, "") == ""))
			).orderby(IfNull(ip.customer, ""), order=frappe.qb.desc)
		elif args.get("supplier"):
			query = query.where(
				(ip.supplier == args.get("supplier"))
				| ((IfNull(ip.customer, "") == "") & (IfNull(ip.supplier, "") == ""))
			).orderby(IfNull(ip.supplier, ""), order=frappe.qb.desc)
		else:
			query = query.where((IfNull(ip.customer, "") == "") & (IfNull(ip.supplier, "") == ""))

	if args.get("transaction_date"):
		query = query.where(
			(IfNull(ip.valid_from, "2000-01-01") <= args["transaction_date"])
			& (IfNull(ip.valid_upto, "2500-12-31") >= args["transaction_date"])
		)

	return (
		query.orderby(IfNull(ip.batch_no, ""), order=frappe.qb.desc)
		.orderby(ip.valid_from, order=frappe.qb.desc)
		.orderby(ip.uom, order=frappe.qb.desc)
		.run()
	)


@frappe.whitelist()
def get_batch_based_item_price(params, item_code) -> float:
	params = frappe._dict(frappe.parse_json(params))
	validate_pricing_context(params)
	return _get_batch_based_item_price(params, item_code)


def _get_batch_based_item_price(params, item_code) -> float:
	if isinstance(params, str):
		params = parse_json(params)

	item_price = get_item_price(params, item_code, force_batch_no=True)

	if not item_price:
		item_price = get_item_price(params, item_code, ignore_party=True, force_batch_no=True)

	if (
		item_price
		and item_price[0][2] == params.get("uom")
		and not params.get("items", [{}])[0].get("is_free_item", 0)
	):
		return item_price[0][1]

	return 0.0


def get_price_list_rate_for(args, item_code):
	"""
	:param customer: link to Customer DocType
	:param supplier: link to Supplier DocType
	:param price_list: str (Standard Buying or Standard Selling)
	:param item_code: str, Item Doctype field item_code
	:param qty: Desired Qty
	:param transaction_date: Date of the price
	"""
	item_price_args = {
		"item_code": item_code,
		"price_list": args.get("price_list"),
		"customer": args.get("customer"),
		"supplier": args.get("supplier"),
		"uom": args.get("uom"),
		"transaction_date": args.get("transaction_date"),
		"batch_no": args.get("batch_no"),
	}

	item_price_data = 0
	price_list_rate = get_item_price(item_price_args, item_code)
	if price_list_rate:
		if desired_qty := args.get("qty"):
			item_price_data = get_prices_fitting_packing_unit(price_list_rate, desired_qty)
			if not is_party_price(item_price_data):
				item_price_data = (
					get_party_price_in_stock_uom(args, item_price_args, item_code) or item_price_data
				)
	else:
		# Without ignore_party this repeats the query above, which found nothing
		general_price_list_rate = args.get("ignore_party") and get_item_price(
			item_price_args, item_code, ignore_party=True
		)

		if not general_price_list_rate and args.get("uom") != args.get("stock_uom"):
			item_price_args["uom"] = args.get("stock_uom")
			general_price_list_rate = get_item_price(
				item_price_args, item_code, ignore_party=args.get("ignore_party")
			)

		if general_price_list_rate:
			item_price_data = general_price_list_rate

	if item_price_data:
		if item_price_data[0][2] == args.get("uom"):
			return item_price_data[0][1]
		elif not args.get("price_list_uom_dependant"):
			return flt(item_price_data[0][1] * flt(args.get("conversion_factor", 1)))
		else:
			return item_price_data[0][1]


def get_party_price_in_stock_uom(args, item_price_args, item_code):
	"""A party's own price in the stock UOM comes before a general price in the row UOM."""
	has_party = item_price_args.get("customer") or item_price_args.get("supplier")
	if not has_party or args.get("uom") == args.get("stock_uom"):
		return None

	prices = get_item_price({**item_price_args, "uom": args.get("stock_uom")}, item_code)
	stock_qty = flt(
		flt(args.get("qty")) * flt(args.get("conversion_factor", 1)), get_stock_qty_precision(args)
	)
	prices = get_prices_fitting_packing_unit(prices, stock_qty)
	return prices if is_party_price(prices) else None


def get_stock_qty_precision(args) -> int:
	# apply_price_list passes the row doctype, get_item_details the parent
	doctype = args.get("doctype")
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
	# rows are (name, price_list_rate, uom, packing_unit, customer, supplier)
	return bool(item_prices) and bool(item_prices[0][4] or item_prices[0][5])


def get_prices_fitting_packing_unit(item_prices, desired_qty):
	for item_price in item_prices:
		packing_unit = flt(item_price[3])
		# a qty that rounds to 0 fits no packing unit
		if not packing_unit or (flt(desired_qty) and flt(desired_qty) % packing_unit == 0):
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
	item_price = frappe.get_doc("Item Price", price_list_rate_name)
	if item_price.packing_unit:
		packing_increment = desired_qty % item_price.packing_unit

		if packing_increment != 0:
			flag = False

	return flag


def validate_conversion_rate(args, meta):
	from erpnext.controllers.accounts_controller import validate_conversion_rate

	company_currency = frappe.get_cached_value("Company", args.company, "default_currency")
	if not args.conversion_rate and args.currency == company_currency:
		args.conversion_rate = 1.0

	if not args.ignore_conversion_rate and args.conversion_rate == 1 and args.currency != company_currency:
		exchange_rate_side = (
			"for_selling" if (args.parenttype or args.doctype) in sales_doctypes else "for_buying"
		)
		args.conversion_rate = (
			get_exchange_rate(args.currency, company_currency, args.transaction_date, exchange_rate_side)
			or 1.0
		)

	# validate currency conversion rate
	validate_conversion_rate(
		args.currency, args.conversion_rate, meta.get_label("conversion_rate"), args.company
	)

	args.conversion_rate = flt(
		args.conversion_rate,
		get_field_precision(meta.get_field("conversion_rate"), frappe._dict({"fields": args})),
	)


def validate_price_list_conversion_rate(args, meta):
	from erpnext.controllers.accounts_controller import validate_conversion_rate

	if not args.get("price_list_currency"):
		throw(_("Price List Currency not selected"))

	validate_conversion_rate(
		args.price_list_currency,
		args.plc_conversion_rate,
		meta.get_label("plc_conversion_rate"),
		args.company,
	)

	if meta.get_field("plc_conversion_rate"):
		args.plc_conversion_rate = flt(
			args.plc_conversion_rate,
			get_field_precision(meta.get_field("plc_conversion_rate"), frappe._dict({"fields": args})),
		)


def get_party_item_code(args, item_doc, out):
	if args.transaction_type == "selling" and args.customer:
		out.customer_item_code = None

		if args.quotation_to and args.quotation_to != "Customer":
			return

		customer_item_code = item_doc.get("customer_items", {"customer_name": args.customer})

		if customer_item_code:
			out.customer_item_code = customer_item_code[0].ref_code
		else:
			customer_group = frappe.get_cached_value("Customer", args.customer, "customer_group")
			customer_group_item_code = item_doc.get("customer_items", {"customer_group": customer_group})
			if customer_group_item_code and not customer_group_item_code[0].customer_name:
				out.customer_item_code = customer_group_item_code[0].ref_code

	if args.transaction_type == "buying" and args.supplier:
		item_supplier = item_doc.get("supplier_items", {"supplier": args.supplier})
		out.supplier_part_no = item_supplier[0].supplier_part_no if item_supplier else None


def get_pos_profile_item_details(company, args, pos_profile=None, update_data=False):
	res = frappe._dict()

	if not frappe.flags.pos_profile and not pos_profile:
		pos_profile = frappe.flags.pos_profile = get_pos_profile(company, args.get("pos_profile"))

	if pos_profile:
		for fieldname in ("income_account", "cost_center", "warehouse", "expense_account"):
			if (not args.get(fieldname) or update_data) and pos_profile.get(fieldname):
				res[fieldname] = pos_profile.get(fieldname)

		if res.get("warehouse"):
			res.actual_qty = _get_bin_details(
				args.item_code, res.warehouse, include_child_warehouses=True
			).get("actual_qty")

	return res


@frappe.whitelist()
def get_pos_profile(company, pos_profile=None, user=None):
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
def get_conversion_factor(item_code, uom, throw_if_missing: bool = False):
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
		.where((parent.name.isin(item_codes)) & (child.uom == uom))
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
	bin = frappe.qb.DocType("Bin")
	wh = frappe.qb.DocType("Warehouse")

	return (
		frappe.qb.from_(bin)
		.inner_join(wh)
		.on(bin.warehouse == wh.name)
		.select(Sum(bin.actual_qty))
		.where((wh.company == company) & (bin.item_code == item_code))
	).run()[0][0]


@frappe.whitelist()
def get_batch_qty(batch_no: str, warehouse: str, item_code: str):
	from erpnext.stock.doctype.batch import batch

	erpnext.require_user_permission("Warehouse", warehouse)
	if batch_no:
		return {"actual_batch_qty": batch.get_batch_qty(batch_no, warehouse)}


@frappe.whitelist()
def apply_price_list(args, as_doc=False, doc=None):
	args = frappe._dict(frappe.parse_json(args))
	validate_pricing_context(args)
	return _apply_price_list(args, as_doc, doc)


def _apply_price_list(args, as_doc=False, doc=None):
	"""Apply pricelist on a document-like dict object and return as
	{'parent': dict, 'children': list}

	:param args: See below
	:param as_doc: Updates value in the passed dict

	        args = {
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
	args = process_args(args)

	parent = get_price_list_currency_and_exchange_rate(args)
	args.update(parent)

	children = []

	if "items" in args:
		item_list = args.get("items")
		args.update(parent)

		for item in item_list:
			args_copy = frappe._dict(args.copy())
			args_copy.update(item)
			item_details = apply_price_list_on_item(args_copy, doc=doc)
			children.append(item_details)

	if as_doc:
		args.price_list_currency = (parent.price_list_currency,)
		args.plc_conversion_rate = parent.plc_conversion_rate
		if args.get("items"):
			for i, item in enumerate(args.get("items")):
				for fieldname in children[i] or {}:
					# if the field exists in the original doc
					# update the value
					if fieldname in item and fieldname not in ("name", "doctype"):
						item[fieldname] = children[i][fieldname]
		return args
	else:
		return {"parent": parent, "children": [child for child in children if child]}


def apply_price_list_on_item(args, doc=None):
	item_doc = frappe.db.get_value("Item", args.item_code, ["name", "variant_of"], as_dict=1)
	args.conversion_factor = flt(args.conversion_factor) or get_conversion_factor(
		args.item_code, args.uom
	).get("conversion_factor", 1)
	args.stock_qty = flt(args.qty) * flt(args.conversion_factor)

	source_row = get_rate_locked_source_row(args, doc)
	if source_row:
		item_details = frappe._dict()
		lock_source_rate(item_details, source_row)
	elif args.price_list and not args.plc_conversion_rate:
		if get_item_or_template_rate(args, item_doc) is not None:
			# leave the row as it is, so that the form can ask for the exchange rate
			return None

		item_details = frappe._dict()
	else:
		item_details = get_price_list_rate(args, item_doc)

	if not source_row:
		item_details.update(get_pricing_rule_for_item(args, doc=doc))

	return item_details


def get_price_list_currency_and_exchange_rate(args):
	if not args.price_list:
		return {}

	if args.doctype in sales_doctypes:
		args.update({"exchange_rate": "for_selling"})
	elif args.doctype in purchase_doctypes:
		args.update({"exchange_rate": "for_buying"})

	price_list_details = get_price_list_details(args.price_list)

	price_list_currency = price_list_details.get("currency")
	price_list_uom_dependant = price_list_details.get("price_not_uom_dependent")

	plc_conversion_rate = args.plc_conversion_rate
	company_currency = get_company_currency(args.company)

	if (not plc_conversion_rate) or (
		price_list_currency and args.price_list_currency and price_list_currency != args.price_list_currency
	):
		# cksgb 19/09/2016: added args.transaction_date as posting_date argument for get_exchange_rate
		plc_conversion_rate = (
			get_exchange_rate(
				price_list_currency, company_currency, args.transaction_date, args.exchange_rate
			)
			or plc_conversion_rate
		)

	if not plc_conversion_rate and price_list_currency == args.currency:
		plc_conversion_rate = args.conversion_rate

	return frappe._dict(
		{
			"price_list_currency": price_list_currency,
			"price_list_uom_dependant": price_list_uom_dependant,
			# left at 0 when no rate is found, so that validate_price_list_conversion_rate asks for it
			"plc_conversion_rate": flt(plc_conversion_rate),
		}
	)


@frappe.whitelist()
def get_default_bom(item_code=None):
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
def get_valuation_rate(item_code, company, warehouse=None):
	"""Whitelisted entry point: authorise the item, then return its cost price."""
	frappe.has_permission("Item", doc=item_code, throw=True)
	frappe.has_permission("Company", doc=company, ptype="select", throw=True)

	if frappe.get_cached_value("Item", item_code, "is_stock_item"):
		warehouse = warehouse or get_default_warehouse(item_code, company)
		if warehouse:
			erpnext.require_user_permission("Warehouse", warehouse)

	return _get_valuation_rate(item_code, company, warehouse)


def get_default_warehouse(item_code: str, company: str) -> str | None:
	return next(filter(None, get_default_warehouses(item_code, company)), None)


def get_default_warehouses(item_code: str, company: str) -> Iterator[str | None]:
	"""Default warehouses of the Item, its Item Group and its Brand, in that order."""
	return (
		defaults(item_code, company).get("default_warehouse")
		for defaults in (get_item_defaults, get_item_group_defaults, get_brand_defaults)
	)


def _get_valuation_rate(item_code, company, warehouse=None):
	# no guard here: set_valuation_rate calls this for the item AND for every Product Bundle
	# component, and a caller entitled to the bundle is not necessarily entitled to each component
	if frappe.get_cached_value("Warehouse", warehouse, "is_group"):
		return {"valuation_rate": 0.0}

	item = get_item_defaults(item_code, company)
	# item = frappe.get_doc("Item", item_code)
	if item.get("is_stock_item"):
		warehouse = warehouse or get_accessible_warehouse(get_default_warehouse(item_code, company))
		return frappe.db.get_value(
			"Bin", {"item_code": item_code, "warehouse": warehouse}, ["valuation_rate"], as_dict=True
		) or {"valuation_rate": item.get("valuation_rate") or 0}

	elif not item.get("is_stock_item"):
		pi_item = frappe.qb.DocType("Purchase Invoice Item")
		valuation_rate = (
			frappe.qb.from_(pi_item)
			.select(Sum(pi_item.base_net_amount) / Sum(pi_item.qty * pi_item.conversion_factor))
			.where((pi_item.docstatus == 1) & (pi_item.item_code == item_code))
		).run()

		if valuation_rate:
			return {"valuation_rate": valuation_rate[0][0] or 0.0}
	else:
		return {"valuation_rate": 0.0}


@frappe.whitelist()
def get_serial_no(args, serial_nos=None, sales_order=None):
	serial_nos = serial_nos or []
	return serial_nos


def update_party_blanket_order(args, out):
	if out["against_blanket_order"]:
		out.update(_get_blanket_order_details(args) or {"blanket_order": None, "blanket_order_rate": 0})


@frappe.whitelist()
def get_blanket_order_details(args):
	args = frappe._dict(frappe.parse_json(args))
	validate_pricing_context(args)
	return _get_blanket_order_details(args)


def _get_blanket_order_details(args):
	if isinstance(args, str):
		args = frappe._dict(json.loads(args))

	blanket_order_details = None

	if args.item_code:
		bo = frappe.qb.DocType("Blanket Order")
		bo_item = frappe.qb.DocType("Blanket Order Item")
		allowance = flt(
			frappe.db.get_single_value(
				"Selling Settings" if args.doctype in ("Sales Order", "Quotation") else "Buying Settings",
				"blanket_order_allowance",
			)
		)

		query = (
			frappe.qb.from_(bo)
			.from_(bo_item)
			.select(bo_item.rate.as_("blanket_order_rate"), bo.name.as_("blanket_order"))
			.where(
				(bo.company == args.company)
				& (bo_item.item_code == args.item_code)
				& (bo.docstatus == 1)
				& (bo.name == bo_item.parent)
				& ((bo_item.qty == 0) | (bo_item.ordered_qty < bo_item.qty * (1 + allowance / 100)))
			)
			.orderby(bo.to_date)
			.orderby(bo.name)
			.limit(1)
		)

		if args.doctype in ("Sales Order", "Quotation"):
			customer = args.customer
			if args.doctype == "Quotation":
				from erpnext.selling.doctype.quotation.quotation import get_existing_customer_name

				customer = get_existing_customer_name(args.quotation_to, args.party_name or args.customer)
			query = query.where((bo.blanket_order_type == "Selling") & (bo.customer == customer))
		elif args.doctype == "Purchase Order":
			query = query.where((bo.blanket_order_type == "Purchasing") & (bo.supplier == args.supplier))
		if args.blanket_order:
			query = query.where(bo.name == args.blanket_order)
		if args.transaction_date:
			query = query.where(
				(bo.from_date <= args.transaction_date) & (bo.to_date >= args.transaction_date)
			)

		blanket_order_details = query.run(as_dict=True)
		blanket_order_details = blanket_order_details[0] if blanket_order_details else ""

	return blanket_order_details
