# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.utils import flt, get_link_to_form

from erpnext.accounts.party import get_party_account
from erpnext.controllers.mapper import add_mapped_qty, get_rows_already_mapped
from erpnext.controllers.sales_and_purchase_return import fits_in_uom, map_in_stock_uom
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.stock.doctype.item.item import get_item_defaults
from erpnext.stock.doctype.purchase_receipt.services.billing_status import get_invoiced_qty_against_po_items


def set_missing_values(source, target):
	target.set_transaction_date_exchange_rate()
	target.run_method("set_missing_values")
	target.run_method("calculate_taxes_and_totals")
	target.run_method("set_use_serial_batch_fields")


def is_unit_price_row(po_item, has_unit_price_items) -> bool:
	return bool(has_unit_price_items) and po_item.qty == 0


def set_pending_qty(target, pending_qty):
	"""Map the pending qty, in the stock UOM when the order's UOM does not hold it exactly."""
	target.qty = pending_qty
	pending_stock_qty = pending_qty * flt(target.conversion_factor)
	if not fits_in_uom(target, pending_stock_qty):
		map_in_stock_uom(target)
		target.qty = flt(pending_stock_qty, target.precision("qty"))


def set_allowance_qty(target, allowance_qty):
	"""Map the qty left in the over receipt allowance, rounded when the order's UOM can hold a fraction."""
	target.qty = flt(allowance_qty, target.precision("qty"))
	if not fits_in_uom(target, target.qty * flt(target.conversion_factor)):
		set_pending_qty(target, allowance_qty)


@frappe.whitelist()
def make_purchase_receipt(
	source_name: str, target_doc: str | dict | Document | None = None, args: str | dict | None = None
):
	if args is None:
		args = {}
	args = frappe.parse_json(args)

	has_unit_price_items = frappe.db.get_value("Purchase Order", source_name, "has_unit_price_items")
	mapped_rows = get_rows_already_mapped(target_doc, "purchase_order_item")

	def get_received_and_mapped_qty(obj):
		# a row that is not saved yet has no received_qty
		return add_mapped_qty(obj.received_qty, obj, mapped_rows.get(obj.name), ("qty", "rejected_qty"))

	def update_item(obj, target, source_parent):
		received_qty = get_received_and_mapped_qty(obj)
		qty = flt(obj.qty)
		pending_qty = qty - received_qty

		if is_unit_price_row(obj, has_unit_price_items):
			target.qty = qty
		elif pending_qty > 0:
			set_pending_qty(target, pending_qty)
		else:
			set_allowance_qty(target, max(obj.max_receivable_qty - received_qty, 0))

		target.stock_qty = target.qty * flt(target.conversion_factor)
		target.amount = target.qty * flt(target.rate)
		target.base_amount = target.qty * flt(target.rate) * flt(source_parent.conversion_rate)

	def select_item(d):
		filtered_items = args.get("filtered_children", [])
		child_filter = d.name in filtered_items if filtered_items else True
		return child_filter

	doc = get_mapped_doc(
		"Purchase Order",
		source_name,
		{
			"Purchase Order": {
				"doctype": "Purchase Receipt",
				"field_map": {"supplier_warehouse": "supplier_warehouse"},
				"validation": {
					"docstatus": ["=", 1],
				},
			},
			"Purchase Order Item": {
				"doctype": "Purchase Receipt Item",
				"field_map": {
					"name": "purchase_order_item",
					"parent": "purchase_order",
					"bom": "bom",
					"material_request": "material_request",
					"material_request_item": "material_request_item",
					"sales_order": "sales_order",
					"sales_order_item": "sales_order_item",
					"wip_composite_asset": "wip_composite_asset",
				},
				"postprocess": update_item,
				"condition": lambda doc: (
					doc.name not in mapped_rows
					if is_unit_price_row(doc, has_unit_price_items)
					else abs(get_received_and_mapped_qty(doc)) < abs(doc.max_receivable_qty)
				)
				and doc.delivered_by_supplier != 1
				and not doc.closed
				and select_item(doc),
			},
			"Purchase Taxes and Charges": {"doctype": "Purchase Taxes and Charges", "reset_value": True},
		},
		target_doc,
		set_missing_values,
	)

	return doc


@frappe.whitelist()
def make_purchase_invoice(
	source_name: str, target_doc: str | dict | Document | None = None, args: str | dict | None = None
):
	return get_mapped_purchase_invoice(source_name, target_doc, args=args)


def get_mapped_purchase_invoice(source_name, target_doc=None, ignore_permissions=False, args=None):
	if args is None:
		args = {}
	args = frappe.parse_json(args)

	def postprocess(source, target):
		from erpnext.accounts.services.advances import set_advances

		target.flags.ignore_permissions = ignore_permissions
		set_missing_values(source, target)

		# Get the advance paid Journal Entries in Purchase Invoice Advance
		if target.get("allocate_advances_automatically"):
			set_advances(target)

		from erpnext.accounts.services.payment_schedule import PaymentScheduleService

		PaymentScheduleService(target).set_payment_schedule()
		target.credit_to = get_party_account("Supplier", source.supplier, source.company)

	has_unit_price_items = frappe.db.get_value("Purchase Order", source_name, "has_unit_price_items")
	mapped_rows = get_rows_already_mapped(target_doc, "po_detail")
	po_items = frappe.get_all("Purchase Order Item", filters={"parent": source_name}, pluck="name")
	billed_qty_by_item = get_invoiced_qty_against_po_items(po_items) if po_items else {}

	def get_billed_and_mapped_qty(po_item):
		billed_qty = flt(billed_qty_by_item.get(po_item.name), po_item.precision("qty"))
		return add_mapped_qty(billed_qty, po_item, mapped_rows.get(po_item.name))

	def is_qty_billed_below_amount(po_item):
		return (
			po_item.name not in mapped_rows
			and po_item.qty <= get_billed_and_mapped_qty(po_item)
			and abs(flt(po_item.billed_amt)) < abs(flt(po_item.amount))
		)

	def update_item(obj, target, source_parent):
		target.qty = (
			0
			if is_unit_price_row(obj, has_unit_price_items)
			else max(flt(obj.qty) - get_billed_and_mapped_qty(obj), 0)
		)

		item = get_item_defaults(target.item_code, source_parent.company)
		item_group = get_item_group_defaults(target.item_code, source_parent.company)
		target.cost_center = (
			obj.cost_center
			or frappe.db.get_value("Project", obj.project, "cost_center")
			or item.get("buying_cost_center")
			or item_group.get("buying_cost_center")
		)

	def select_item(d):
		filtered_items = args.get("filtered_children", [])
		child_filter = d.name in filtered_items if filtered_items else True
		return child_filter

	fields = {
		"Purchase Order": {
			"doctype": "Purchase Invoice",
			"field_map": {
				"party_account_currency": "party_account_currency",
				"supplier_warehouse": "supplier_warehouse",
			},
			"field_no_map": ["payment_terms_template"],
			"validation": {
				"docstatus": ["=", 1],
			},
		},
		"Purchase Order Item": {
			"doctype": "Purchase Invoice Item",
			"field_map": {
				"name": "po_detail",
				"parent": "purchase_order",
				"material_request": "material_request",
				"material_request_item": "material_request_item",
				"wip_composite_asset": "wip_composite_asset",
			},
			"postprocess": update_item,
			"condition": lambda doc: (
				doc.name not in mapped_rows
				if is_unit_price_row(doc, has_unit_price_items)
				else doc.qty > get_billed_and_mapped_qty(doc) or is_qty_billed_below_amount(doc)
			)
			and not doc.closed
			and select_item(doc),
		},
		"Purchase Taxes and Charges": {"doctype": "Purchase Taxes and Charges", "reset_value": True},
	}

	doc = get_mapped_doc(
		"Purchase Order",
		source_name,
		fields,
		target_doc,
		postprocess,
		ignore_permissions=ignore_permissions,
	)

	return doc


@frappe.whitelist()
def make_inter_company_sales_order(source_name: str, target_doc: str | dict | Document | None = None):
	from erpnext.accounts.doctype.sales_invoice.mapper import make_inter_company_transaction

	return make_inter_company_transaction("Purchase Order", source_name, target_doc)


@frappe.whitelist()
def make_subcontracting_order(
	source_name: str,
	target_doc: str | dict | Document | None = None,
	save: bool = False,
	submit: bool = False,
	notify: bool = False,
):
	if not is_po_fully_subcontracted(source_name):
		target_doc = get_mapped_subcontracting_order(source_name, target_doc)

		if (save or submit) and frappe.has_permission(target_doc.doctype, "create"):
			target_doc.save()

			if submit and frappe.has_permission(target_doc.doctype, "submit", target_doc):
				frappe.db.savepoint("submit_subcontracting_order")
				try:
					target_doc.submit()
				except Exception as e:
					frappe.db.rollback(save_point="submit_subcontracting_order")
					target_doc.add_comment("Comment", _("Submit Action Failed") + "<br><br>" + str(e))

			if notify:
				frappe.msgprint(
					_("Subcontracting Order {0} created.").format(
						get_link_to_form(target_doc.doctype, target_doc.name)
					),
					indicator="green",
					alert=True,
				)

		return target_doc
	else:
		frappe.throw(_("This Purchase Order has been fully subcontracted."))


def is_po_fully_subcontracted(po_name: str) -> bool:
	table = frappe.qb.DocType("Purchase Order Item")
	query = (
		frappe.qb.from_(table)
		.select(table.name)
		.where((table.parent == po_name) & (table.qty > table.subcontracted_qty) & (table.closed == 0))
	)
	return not query.run(as_dict=True)


def get_mapped_subcontracting_order(
	source_name: str, target_doc: str | dict | Document | None = None
) -> Document:
	def post_process(source_doc, target_doc):
		target_doc.populate_items_table()
		source_rows = {row.name: row for row in source_doc.items}

		if target_doc.set_warehouse:
			for item in target_doc.items:
				item.warehouse = target_doc.set_warehouse
		else:
			if source_doc.set_warehouse:
				for item in target_doc.items:
					item.warehouse = source_doc.set_warehouse
			else:
				for item in target_doc.items:
					item.warehouse = source_rows[item.purchase_order_item].warehouse

		for item in target_doc.items:
			item.job_card = source_rows[item.purchase_order_item].job_card
			if not target_doc.supplier_warehouse:
				# WIP warehouse is set as Supplier Warehouse in Job Card
				target_doc.supplier_warehouse = frappe.get_cached_value(
					"Job Card", item.job_card, "wip_warehouse"
				)

		production_plan = set([item.production_plan for item in source_doc.items if item.production_plan])
		if production_plan:
			target_doc.production_plan = production_plan.pop()
		target_doc.reserve_stock = frappe.get_single_value(
			"Stock Settings", "auto_reserve_stock"
		) or frappe.get_value("Production Plan", target_doc.production_plan, "reserve_stock")

	if target_doc and isinstance(target_doc, str):
		target_doc = frappe.parse_json(target_doc)
		for key in ["service_items", "items", "supplied_items"]:
			if key in target_doc:
				del target_doc[key]
		target_doc = json.dumps(target_doc)

	target_doc = get_mapped_doc(
		"Purchase Order",
		source_name,
		{
			"Purchase Order": {
				"doctype": "Subcontracting Order",
				"field_map": {},
				"field_no_map": ["total_qty", "total", "net_total"],
				"validation": {
					"docstatus": ["=", 1],
				},
			},
			"Purchase Order Item": {
				"doctype": "Subcontracting Order Service Item",
				"field_map": {
					"name": "purchase_order_item",
					"material_request": "material_request",
					"material_request_item": "material_request_item",
				},
				"field_no_map": ["qty", "fg_item_qty", "amount"],
				"condition": lambda item: not item.closed and item.qty > item.subcontracted_qty,
			},
		},
		target_doc,
		post_process,
	)

	return target_doc
