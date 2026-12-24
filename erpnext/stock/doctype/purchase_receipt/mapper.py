# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
from collections import defaultdict

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder.functions import Sum
from frappe.utils import flt

from erpnext.controllers.accounts_controller import merge_taxes
from erpnext.controllers.mapper import get_qty_already_mapped
from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_transaction
from erpnext.stock.doctype.purchase_receipt.services.billing_status import (
	get_item_wise_returned_qty,
	get_qty_in_source_uom,
)
from erpnext.stock.serial_batch_bundle import (
	SerialBatchCreation,
	get_batches_from_bundle,
	get_serial_nos_from_bundle,
)
from erpnext.stock.serial_batch_identity import SerialBatchIdentity


def get_invoiced_qty_map(purchase_receipt: str) -> dict:
	"""returns a map: {pr_detail: invoiced_qty}, leaving out returns that do not touch the receipt"""
	pi = frappe.qb.DocType("Purchase Invoice")
	pi_item = frappe.qb.DocType("Purchase Invoice Item")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")
	query = (
		frappe.qb.from_(pi_item)
		.inner_join(pi)
		.on(pi.name == pi_item.parent)
		.inner_join(pr_item)
		.on(pr_item.name == pi_item.pr_detail)
		.select(pi_item.pr_detail, Sum(get_qty_in_source_uom(pi_item, pr_item.conversion_factor)).as_("qty"))
		.where(
			(pi_item.purchase_receipt == purchase_receipt)
			& (pi_item.docstatus == 1)
			& ((pi.is_return == 0) | (pi.update_billed_amount_in_purchase_receipt == 1))
		)
		.groupby(pi_item.pr_detail)
	).run(as_list=1)

	return frappe._dict(query) if query else frappe._dict()


@frappe.whitelist()
def make_purchase_invoice(
	source_name: str | None, target_doc: str | dict | Document | None = None, args: dict | str | None = None
):
	if args is None:
		args = {}
	args = frappe.parse_json(args)

	from erpnext.accounts.party import get_payment_terms_template

	doc = frappe.get_doc("Purchase Receipt", source_name)
	if doc.status == "Closed":
		frappe.throw(_("Purchase Receipt {0} is closed and cannot be invoiced").format(frappe.bold(doc.name)))

	returned_qty_map = get_item_wise_returned_qty([d.name for d in doc.items])
	invoiced_qty_map = get_invoiced_qty_map(source_name)
	for ref, qty in get_qty_already_mapped(target_doc, "pr_detail").items():
		invoiced_qty_map[ref] = invoiced_qty_map.get(ref, 0) + qty

	def set_missing_values(source, target):
		if len(target.get("items")) == 0:
			frappe.throw(_("All items have already been Invoiced/Returned"))

		set_internal_sales_invoice_references(source, target)
		doc = frappe.get_doc(target)
		doc.payment_terms_template = get_payment_terms_template(source.supplier, "Supplier", source.company)
		doc.run_method("onload")
		doc.run_method("set_missing_values")

		if args and args.get("merge_taxes"):
			merge_taxes(source, doc)

		doc.run_method("calculate_taxes_and_totals")
		from erpnext.accounts.services.payment_schedule import PaymentScheduleService

		PaymentScheduleService(doc).set_payment_schedule()

	def update_item(source_doc, target_doc, source_parent):
		target_doc.qty, returned_qty = get_pending_qty(source_doc)
		target_doc.rejected_qty = 0
		target_doc.stock_qty = flt(target_doc.qty) * flt(
			target_doc.conversion_factor, target_doc.precision("conversion_factor")
		)
		returned_qty_map[source_doc.name] = returned_qty
		target_doc._old_name = source_doc.name

	def get_pending_qty(item_row):
		qty = item_row.qty
		if frappe.db.get_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"):
			qty = item_row.received_qty

		pending_qty = qty - invoiced_qty_map.get(item_row.name, 0)

		if frappe.db.get_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"):
			return pending_qty, 0

		returned_qty = flt(returned_qty_map.get(item_row.name, 0))
		if returned_qty:
			if returned_qty >= pending_qty:
				pending_qty = 0
				returned_qty -= pending_qty
			else:
				pending_qty -= returned_qty
				returned_qty = 0

		return pending_qty, returned_qty

	def select_item(d):
		filtered_items = args.get("filtered_children", [])
		child_filter = d.name in filtered_items if filtered_items else True
		return child_filter and not d.closed

	doclist = get_mapped_doc(
		"Purchase Receipt",
		source_name,
		{
			"Purchase Receipt": {
				"doctype": "Purchase Invoice",
				"field_map": {
					"supplier_warehouse": "supplier_warehouse",
					"is_return": "is_return",
					"bill_date": "bill_date",
				},
				"validation": {
					"docstatus": ["=", 1],
				},
			},
			"Purchase Receipt Item": {
				"doctype": "Purchase Invoice Item",
				"field_map": {
					"name": "pr_detail",
					"parent": "purchase_receipt",
					"qty": "received_qty",
					"purchase_order_item": "po_detail",
					"purchase_order": "purchase_order",
					"is_fixed_asset": "is_fixed_asset",
					"asset_location": "asset_location",
					"asset_category": "asset_category",
					"wip_composite_asset": "wip_composite_asset",
				},
				"postprocess": update_item,
				"filter": lambda d: (
					get_pending_qty(d)[0] <= 0 if not doc.get("is_return") else get_pending_qty(d)[0] >= 0
				),
				"condition": select_item,
			},
			"Purchase Taxes and Charges": {
				"doctype": "Purchase Taxes and Charges",
				"reset_value": not (args and args.get("merge_taxes")),
				"ignore": args.get("merge_taxes") if args else 0,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


def set_internal_sales_invoice_references(purchase_receipt, purchase_invoice):
	"""Link an internal transfer's rows to the Sales Invoice rows that bill their Delivery Note rows."""
	if purchase_receipt.is_return or not purchase_receipt.is_internal_transfer():
		return

	dn_detail_by_pr_detail = {row.name: row.delivery_note_item for row in purchase_receipt.items}
	sales_invoice_items = get_sales_invoice_items(list(filter(None, dn_detail_by_pr_detail.values())))
	sales_invoices = set()
	for row in purchase_invoice.items:
		if sales_invoice_item := sales_invoice_items.get(dn_detail_by_pr_detail.get(row.pr_detail)):
			row.sales_invoice_item = sales_invoice_item.name
			sales_invoices.add(sales_invoice_item.parent)

	# with items from several receipts, all must belong to one Sales Invoice
	if purchase_invoice.inter_company_invoice_reference:
		sales_invoices.add(purchase_invoice.inter_company_invoice_reference)
	purchase_invoice.inter_company_invoice_reference = (
		sales_invoices.pop() if len(sales_invoices) == 1 else None
	)


def get_sales_invoice_items(delivery_note_items: list) -> dict:
	"""Submitted Sales Invoice row of each Delivery Note row billed by exactly one."""
	if not delivery_note_items:
		return {}

	dn_details_by_si_detail = defaultdict(list)
	for si_detail, dn_detail in frappe.get_all(
		"Delivery Note Item",
		filters={"name": ["in", delivery_note_items], "si_detail": ["is", "set"]},
		fields=["si_detail", "name"],
		as_list=True,
	):
		dn_details_by_si_detail[si_detail].append(dn_detail)

	items_by_dn_detail = defaultdict(list)
	for item in frappe.get_all(
		"Sales Invoice Item",
		filters={"docstatus": 1, "qty": [">", 0]},
		or_filters={"dn_detail": ["in", delivery_note_items], "name": ["in", list(dn_details_by_si_detail)]},
		fields=["name", "parent", "dn_detail"],
	):
		for dn_detail in [item.dn_detail] if item.dn_detail else dn_details_by_si_detail[item.name]:
			items_by_dn_detail[dn_detail].append(item)

	return {dn_detail: items[0] for dn_detail, items in items_by_dn_detail.items() if len(items) == 1}


@frappe.whitelist()
def make_purchase_return_against_rejected_warehouse(source_name: str):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("Purchase Receipt", source_name, return_against_rejected_qty=True)


@frappe.whitelist()
def make_purchase_return(source_name: str, target_doc: str | dict | Document | None = None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("Purchase Receipt", source_name, target_doc)


@frappe.whitelist()
def make_stock_entry(source_name: str, target_doc: str | dict | Document | None = None):
	def set_missing_values(source, target):
		target.stock_entry_type = "Material Transfer"
		target.purpose = "Material Transfer"
		target.set_missing_values()

	def update_item(source_doc, target_doc, source_parent):
		if source_doc.serial_and_batch_bundle:
			serial_nos = get_serial_nos_from_bundle(source_doc.serial_and_batch_bundle)
			if serial_nos:
				serial_nos = "\n".join(
					SerialBatchIdentity("Serial No").get_numbers(source_doc.item_code, serial_nos)
				)

			batches = get_batches_from_bundle(source_doc.serial_and_batch_bundle)
			if batches:
				if len(batches) == 1:
					target_doc.use_serial_batch_fields = 1
					target_doc.batch_no = next(iter(batches))
				elif not serial_nos:
					cls_obj = SerialBatchCreation(
						{
							"type_of_transaction": "Outward",
							"serial_and_batch_bundle": source_doc.serial_and_batch_bundle,
							"item_code": source_doc.item_code,
							"warehouse": source_doc.warehouse,
						}
					)

					cls_obj.duplicate_package()

					target_doc.serial_and_batch_bundle = cls_obj.serial_and_batch_bundle

			if serial_nos:
				target_doc.use_serial_batch_fields = 1
				target_doc.serial_no = serial_nos

	doclist = get_mapped_doc(
		"Purchase Receipt",
		source_name,
		{
			"Purchase Receipt": {
				"doctype": "Stock Entry",
			},
			"Purchase Receipt Item": {
				"doctype": "Stock Entry Detail",
				"field_map": {
					"warehouse": "s_warehouse",
					"parent": "reference_purchase_receipt",
					"batch_no": "batch_no",
				},
				"postprocess": update_item,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


@frappe.whitelist()
def make_inter_company_delivery_note(source_name: str, target_doc: str | dict | Document | None = None):
	return make_inter_company_transaction("Purchase Receipt", source_name, target_doc)
