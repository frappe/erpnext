# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder.functions import Sum
from frappe.utils import flt

from erpnext.controllers.accounts_controller import merge_taxes
from erpnext.controllers.mapper import get_qty_already_mapped


@frappe.whitelist()
def make_debit_note(source_name: str, target_doc: str | dict | Document | None = None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("Purchase Invoice", source_name, target_doc)


@frappe.whitelist()
def make_stock_entry(source_name: str, target_doc: str | dict | Document | None = None):
	doc = get_mapped_doc(
		"Purchase Invoice",
		source_name,
		{
			"Purchase Invoice": {"doctype": "Stock Entry", "validation": {"docstatus": ["=", 1]}},
			"Purchase Invoice Item": {
				"doctype": "Stock Entry Detail",
				"field_map": {"stock_qty": "transfer_qty", "batch_no": "batch_no"},
			},
		},
		target_doc,
	)

	return doc


@frappe.whitelist()
def make_inter_company_sales_invoice(source_name: str, target_doc: str | dict | Document | None = None):
	from erpnext.accounts.doctype.sales_invoice.mapper import make_inter_company_transaction

	return make_inter_company_transaction("Purchase Invoice", source_name, target_doc)


@frappe.whitelist()
def make_purchase_receipt(
	source_name: str, target_doc: str | dict | Document | None = None, args: str | dict | None = None
):
	from erpnext.controllers.sales_and_purchase_return import fits_in_uom, map_in_stock_uom

	if args is None:
		args = {}
	args = frappe.parse_json(args)

	mapped_stock_qty_by_item = get_qty_already_mapped(
		target_doc, "purchase_invoice_item", "received_qty", in_stock_uom=True
	)

	def received_and_mapped_qty(obj):
		# a mapped row may be in another UOM
		mapped_qty = flt(mapped_stock_qty_by_item.get(obj.name)) / flt(obj.conversion_factor or 1)
		return flt(obj.received_qty) + mapped_qty

	def post_parent_process(source_parent, target_parent):
		remove_items_with_zero_qty(target_parent)
		set_missing_values(source_parent, target_parent)

	def remove_items_with_zero_qty(target_parent):
		# a fully rejected row in the receipt has no qty
		target_parent.items = [
			row for row in target_parent.get("items") if row.get("qty") != 0 or row.get("rejected_qty")
		]

	def set_missing_values(source_parent, target_parent):
		target_parent.run_method("set_missing_values")
		if args and args.get("merge_taxes"):
			merge_taxes(source_parent, target_parent)
		target_parent.run_method("calculate_taxes_and_totals")

	def get_returned_qty(obj, source_parent):
		"""Qty cancelled by debit notes against the row, in the row's UOM."""
		debit_note = frappe.qb.DocType("Purchase Invoice")
		debit_note_item = frappe.qb.DocType("Purchase Invoice Item")
		returned_stock_qty = (
			frappe.qb.from_(debit_note_item)
			.join(debit_note)
			.on(debit_note.name == debit_note_item.parent)
			.select(Sum(-debit_note_item.qty * debit_note_item.conversion_factor))
			.where(
				(debit_note.return_against == source_parent.name)
				& (debit_note.is_return == 1)
				& (debit_note.docstatus == 1)
				& (debit_note_item.purchase_invoice_item == obj.name)
			)
		).run()[0][0]
		return flt(returned_stock_qty) / flt(obj.conversion_factor or 1)

	def update_item(obj, target, source_parent):
		pending_qty = flt(obj.qty) - received_and_mapped_qty(obj) - get_returned_qty(obj, source_parent)
		pending_stock_qty = pending_qty * flt(obj.conversion_factor)
		# a receipt must keep the UOM of its Purchase Order
		if not obj.po_detail and not fits_in_uom(target, pending_stock_qty):
			map_in_stock_uom(target)
			pending_qty = pending_stock_qty
			# received_qty is stored rounded in the invoice UOM
			if frappe.get_cached_value("UOM", target.uom, "must_be_whole_number"):
				pending_qty = round(pending_qty)

		pending_qty = max(flt(pending_qty, target.precision("qty")), 0)
		target.qty = target.received_qty = pending_qty
		target.stock_qty = pending_qty * flt(target.conversion_factor)
		target.amount = pending_qty * flt(target.rate)
		target.base_amount = pending_qty * flt(target.rate) * flt(source_parent.conversion_rate)

	def select_item(d):
		filtered_items = args.get("filtered_children", [])
		child_filter = d.name in filtered_items if filtered_items else True
		return child_filter

	doc = get_mapped_doc(
		"Purchase Invoice",
		source_name,
		{
			"Purchase Invoice": {
				"doctype": "Purchase Receipt",
				"validation": {
					"docstatus": ["=", 1],
				},
			},
			"Purchase Invoice Item": {
				"doctype": "Purchase Receipt Item",
				"field_map": {
					"name": "purchase_invoice_item",
					"parent": "purchase_invoice",
					"bom": "bom",
					"purchase_order": "purchase_order",
					"po_detail": "purchase_order_item",
					"material_request": "material_request",
					"material_request_item": "material_request_item",
					"wip_composite_asset": "wip_composite_asset",
				},
				"postprocess": update_item,
				"condition": lambda doc: abs(received_and_mapped_qty(doc)) < abs(doc.qty)
				and select_item(doc),
			},
			"Purchase Taxes and Charges": {
				"doctype": "Purchase Taxes and Charges",
				"reset_value": not (args and args.get("merge_taxes")),
				"ignore": args.get("merge_taxes") if args else 0,
			},
		},
		target_doc,
		post_parent_process,
	)

	return doc
