# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe import _
from frappe.contacts.doctype.address.address import get_address_display
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.model.utils import get_fetch_values
from frappe.utils import flt, get_link_to_form, getdate

from erpnext.accounts.doctype.dunning.dunning import (
	get_invoice_outstanding,
	get_payment_schedule_outstanding,
)
from erpnext.accounts.doctype.sales_invoice.services.inter_company import get_inter_company_counterpart
from erpnext.accounts.party import CROSS_PARTY_FIELD_NO_MAP, _get_party_details
from erpnext.setup.doctype.terms_and_conditions.terms_and_conditions import clear_inapplicable_terms
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import set_transit_dimensions


@frappe.whitelist()
def make_maintenance_schedule(source_name: str, target_doc: str | dict | Document | None = None):
	doclist = get_mapped_doc(
		"Sales Invoice",
		source_name,
		{
			"Sales Invoice": {"doctype": "Maintenance Schedule", "validation": {"docstatus": ["=", 1]}},
			"Sales Invoice Item": {
				"doctype": "Maintenance Schedule Item",
			},
		},
		target_doc,
	)

	return doclist


@frappe.whitelist()
def make_delivery_note(source_name: str, target_doc: str | dict | Document | None = None):
	def set_missing_values(source, target):
		target.run_method("set_missing_values")
		target.run_method("set_po_nos")
		target.run_method("calculate_taxes_and_totals")

	def update_item(source_doc, target_doc, source_parent):
		target_doc.qty = flt(source_doc.qty) - flt(source_doc.delivered_qty)
		target_doc.stock_qty = target_doc.qty * flt(source_doc.conversion_factor)

		target_doc.base_amount = target_doc.qty * flt(source_doc.base_rate)
		target_doc.amount = target_doc.qty * flt(source_doc.rate)

	doclist = get_mapped_doc(
		"Sales Invoice",
		source_name,
		{
			"Sales Invoice": {
				"doctype": "Delivery Note",
				"validation": {"docstatus": ["=", 1], "is_debit_note": ["=", 0]},
			},
			"Sales Invoice Item": {
				"doctype": "Delivery Note Item",
				"field_map": {
					"name": "si_detail",
					"parent": "against_sales_invoice",
					"serial_no": "serial_no",
					"sales_order": "against_sales_order",
					"so_detail": "so_detail",
					"cost_center": "cost_center",
				},
				"postprocess": update_item,
				"condition": lambda doc: doc.delivered_by_supplier != 1
				and not doc.scio_detail
				and not doc.dn_detail
				and doc.qty - doc.delivered_qty > 0,
			},
			"Sales Taxes and Charges": {"doctype": "Sales Taxes and Charges", "reset_value": True},
			"Sales Team": {
				"doctype": "Sales Team",
				"field_map": {"incentives": "incentives"},
				"add_if_empty": True,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


@frappe.whitelist()
def make_sales_return(source_name: str, target_doc: str | dict | Document | None = None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("Sales Invoice", source_name, target_doc)


def get_inter_company_details(doc, doctype):
	if doctype in ["Sales Invoice", "Sales Order", "Delivery Note"]:
		parties = frappe.db.get_all(
			"Supplier",
			fields=["name"],
			filters={"disabled": 0, "is_internal_supplier": 1, "represents_company": doc.company},
		)
		company = frappe.get_cached_value("Customer", doc.customer, "represents_company")

		if not parties:
			frappe.throw(
				_("No Supplier found for Inter Company Transactions which represents company {0}").format(
					frappe.bold(doc.company)
				)
			)

		party = get_internal_party(parties, "Supplier", doc)
	else:
		parties = frappe.db.get_all(
			"Customer",
			fields=["name"],
			filters={"disabled": 0, "is_internal_customer": 1, "represents_company": doc.company},
		)
		company = frappe.get_cached_value("Supplier", doc.supplier, "represents_company")

		if not parties:
			frappe.throw(
				_("No Customer found for Inter Company Transactions which represents company {0}").format(
					frappe.bold(doc.company)
				)
			)

		party = get_internal_party(parties, "Customer", doc)

	return {"party": party, "company": company}


def get_internal_party(parties, link_doctype, doc):
	if len(parties) == 1:
		party = parties[0].name
	else:
		# If more than one Internal Supplier/Customer, get supplier/customer on basis of address
		if doc.get("company_address") or doc.get("shipping_address"):
			party = frappe.db.get_value(
				"Dynamic Link",
				{
					"parent": doc.get("company_address") or doc.get("shipping_address"),
					"parenttype": "Address",
					"link_doctype": link_doctype,
				},
				"link_name",
			)

			if not party:
				party = parties[0].name
		else:
			party = parties[0].name

	return party


def validate_inter_company_transaction(doc, doctype):
	details = get_inter_company_details(doc, doctype)
	price_list = (
		doc.selling_price_list
		if doctype in ["Sales Invoice", "Sales Order", "Delivery Note"]
		else doc.buying_price_list
	)
	valid_price_list = frappe.db.get_value("Price List", {"name": price_list, "buying": 1, "selling": 1})
	if not valid_price_list and not doc.is_internal_transfer():
		frappe.throw(_("Selected Price List should have buying and selling fields checked."))

	party = details.get("party")
	if not party:
		partytype = "Supplier" if doctype in ["Sales Invoice", "Sales Order"] else "Customer"
		frappe.throw(_("No {0} found for Inter Company Transactions.").format(partytype))


def validate_no_counterpart_sales_invoice(purchase_invoice):
	"""Purchase Invoice rows link no Sales Invoice rows, so its header link marks it as already invoiced."""
	if sales_invoice := purchase_invoice.inter_company_invoice_reference:
		frappe.throw(
			_(
				"Cannot create Intercompany Sales Invoice. Purchase Invoice {0} already has Sales Invoice {1}."
			).format(purchase_invoice.name, get_link_to_form("Sales Invoice", sales_invoice))
		)


@frappe.whitelist()
def make_inter_company_purchase_invoice(source_name: str, target_doc: str | dict | Document | None = None):
	return make_inter_company_transaction("Sales Invoice", source_name, target_doc)


def make_inter_company_transaction(doctype, source_name, target_doc=None):
	if doctype in ["Sales Invoice", "Sales Order"]:
		source_doc = frappe.get_doc(doctype, source_name)
		target_doctype = "Purchase Invoice" if doctype == "Sales Invoice" else "Purchase Order"
		target_detail_field = "sales_invoice_item" if doctype == "Sales Invoice" else "sales_order_item"
		source_document_warehouse_field = "target_warehouse"
		target_document_warehouse_field = "from_warehouse"
		received_items = get_received_items(source_name, target_doctype, target_detail_field)
	else:
		source_doc = frappe.get_doc(doctype, source_name)
		target_doctype = "Sales Invoice" if doctype == "Purchase Invoice" else "Sales Order"
		source_document_warehouse_field = "from_warehouse"
		target_document_warehouse_field = "target_warehouse"
		received_items = (
			get_received_items(source_name, "Sales Order", "purchase_order_item")
			if doctype == "Purchase Order"
			else {}
		)

	if doctype != "Purchase Invoice":
		validate_not_made_from_counterpart(source_doc, target_doctype, received_items)

	validate_inter_company_transaction(source_doc, doctype)
	details = get_inter_company_details(source_doc, doctype)

	def set_missing_values(source, target):
		target.conversion_rate = target.plc_conversion_rate = 0
		target.run_method("set_missing_values")
		set_purchase_references(target)

	def update_details(source_doc, target_doc, source_parent):
		_, reference_field = get_inter_company_counterpart(target_doc.doctype)
		target_doc.set(reference_field, source_doc.name)
		if target_doc.doctype in ["Purchase Invoice", "Purchase Order"]:
			_apply_purchase_party_details(target_doc, source_doc, details)
		else:
			_apply_sales_party_details(target_doc, source_doc, details)
		clear_inapplicable_terms(target_doc)

	def get_pending_qty(row):
		received_stock_qty = received_items.get(row.name, 0.0)
		if not received_stock_qty:
			return flt(row.qty)

		pending_stock_qty = flt(flt(row.stock_qty) - received_stock_qty, row.precision("stock_qty"))
		return flt(max(pending_stock_qty, 0) / (flt(row.conversion_factor) or 1), row.precision("qty"))

	def update_item(source, target, source_parent):
		target.qty = get_pending_qty(source)
		if source.doctype == "Purchase Order Item" and target.doctype == "Sales Order Item":
			target.purchase_order = source.parent
			target.purchase_order_item = source.name
			target.material_request = source.material_request
			target.material_request_item = source.material_request_item

		if (
			source.get("purchase_order")
			and source.get("purchase_order_item")
			and target.doctype == "Purchase Invoice Item"
		):
			target.purchase_order = source.purchase_order
			target.po_detail = source.purchase_order_item

		if (source.get("serial_no") or source.get("batch_no")) and not source.get("serial_and_batch_bundle"):
			target.use_serial_batch_fields = 1

		if source_doc.get("update_stock"):
			set_transit_dimensions(source, target)

		clear_item_tax_template_of_other_company(target, details.get("company"))

	item_field_map = {
		"doctype": target_doctype + " Item",
		"field_no_map": ["income_account", "expense_account", "cost_center", "warehouse"],
		"field_map": {
			"rate": "rate",
		},
		"postprocess": update_item,
		"condition": lambda doc: not doc.get("closed") and get_pending_qty(doc) > 0,
	}

	if doctype in ["Sales Invoice", "Sales Order"]:
		item_field_map["field_map"].update(
			{
				"name": target_detail_field,
			}
		)

	if source_doc.get("update_stock"):
		item_field_map["field_map"].update(
			{
				source_document_warehouse_field: target_document_warehouse_field,
				"batch_no": "batch_no",
				"serial_no": "serial_no",
			}
		)
	elif target_doctype == "Sales Order":
		item_field_map["field_map"].update(
			{
				source_document_warehouse_field: "warehouse",
			}
		)

	doclist = get_mapped_doc(
		doctype,
		source_name,
		{
			doctype: {
				"doctype": target_doctype,
				"validation": {"docstatus": ["=", 1]},
				"postprocess": update_details,
				"set_target_warehouse": "set_from_warehouse",
				"field_no_map": [*CROSS_PARTY_FIELD_NO_MAP, "set_warehouse", "cost_center"],
			},
			doctype + " Item": item_field_map,
		},
		target_doc,
		set_missing_values,
	)
	if doctype == "Purchase Invoice":
		validate_no_counterpart_sales_invoice(source_doc)

	if not doclist.get("items"):
		if target_doctype in ("Sales Invoice", "Purchase Invoice"):
			message = _(
				"Cannot create Intercompany {0}. All items in the source {1} have already been fully invoiced. "
				"Please check the existing linked {2}s."
			)
		else:
			message = _(
				"Cannot create Intercompany {0}. All items in the source {1} have already been fully ordered. "
				"Please check the existing linked {2}s."
			)
		frappe.throw(message.format(target_doctype, doctype, target_doctype))

	return doclist


def validate_not_made_from_counterpart(source_doc, target_doctype, received_items):
	"""A document made from its counterpart links it, but the counterpart rows link none of its rows back."""
	reference_field = get_inter_company_counterpart(source_doc.doctype)[1]
	reference = source_doc.get(reference_field)
	if reference and not any(row.name in received_items for row in source_doc.items):
		frappe.throw(
			_("Cannot create Intercompany {0}. {1} {2} was created from {0} {3}.").format(
				target_doctype,
				source_doc.doctype,
				source_doc.name,
				get_link_to_form(target_doctype, reference),
			)
		)


def clear_item_tax_template_of_other_company(item, company):
	if (
		item.get("item_tax_template")
		and frappe.get_cached_value("Item Tax Template", item.item_tax_template, "company") != company
	):
		item.item_tax_template = None


def _get_linked_address(address, link_doctype, link_name):
	return frappe.db.get_value(
		"Dynamic Link",
		{
			"parent": address,
			"parenttype": "Address",
			"link_doctype": link_doctype,
			"link_name": link_name,
		},
		"parent",
	)


def _apply_purchase_party_details(target_doc, source_doc, details):
	target_doc.company = details.get("company")
	target_doc.supplier = details.get("party")
	target_doc.is_internal_supplier = 1
	target_doc.ignore_pricing_rule = 1
	target_doc.buying_price_list = source_doc.selling_price_list

	# Invert Addresses
	if source_doc.company_address and _get_linked_address(
		source_doc.company_address, "Supplier", details.get("party")
	):
		update_address(target_doc, "supplier_address", "address_display", source_doc.company_address)
	if source_doc.dispatch_address_name and _get_linked_address(
		source_doc.dispatch_address_name, "Company", details.get("company")
	):
		update_address(
			target_doc, "dispatch_address", "dispatch_address_display", source_doc.dispatch_address_name
		)
	if source_doc.shipping_address_name and _get_linked_address(
		source_doc.shipping_address_name, "Company", details.get("company")
	):
		update_address(
			target_doc, "shipping_address", "shipping_address_display", source_doc.shipping_address_name
		)
	if source_doc.customer_address and _get_linked_address(
		source_doc.customer_address, "Company", details.get("company")
	):
		update_address(target_doc, "billing_address", "billing_address_display", source_doc.customer_address)

	update_taxes(
		target_doc,
		party=target_doc.supplier,
		party_type="Supplier",
		company=target_doc.company,
		doctype=target_doc.doctype,
		party_address=target_doc.supplier_address,
		company_address=target_doc.shipping_address,
	)


def _apply_sales_party_details(target_doc, source_doc, details):
	target_doc.company = details.get("company")
	target_doc.customer = details.get("party")
	target_doc.selling_price_list = source_doc.buying_price_list

	if source_doc.supplier_address and _get_linked_address(
		source_doc.supplier_address, "Company", details.get("company")
	):
		update_address(target_doc, "company_address", "company_address_display", source_doc.supplier_address)
	if source_doc.shipping_address and _get_linked_address(
		source_doc.shipping_address, "Customer", details.get("party")
	):
		update_address(target_doc, "shipping_address_name", "shipping_address", source_doc.shipping_address)
	if source_doc.shipping_address and _get_linked_address(
		source_doc.shipping_address, "Customer", details.get("party")
	):
		update_address(target_doc, "customer_address", "address_display", source_doc.shipping_address)

	update_taxes(
		target_doc,
		party=target_doc.customer,
		party_type="Customer",
		company=target_doc.company,
		doctype=target_doc.doctype,
		party_address=target_doc.customer_address,
		company_address=target_doc.company_address,
		shipping_address_name=target_doc.shipping_address_name,
	)


@frappe.whitelist()
def get_received_items(reference_name: str, doctype: str, reference_fieldname: str):
	# The targets this resolves a reference field for. Stating them rejects a caller
	# supplied doctype that would otherwise be filtered on a column it does not have.
	reference_fields = {
		"Purchase Invoice": ("inter_company_invoice_reference", "Sales Invoice", "sales_invoice_item"),
		"Purchase Order": ("inter_company_order_reference", "Sales Order", "sales_order_item"),
		"Sales Order": ("inter_company_order_reference", "Purchase Order", "purchase_order_item"),
	}
	if doctype not in reference_fields:
		frappe.throw(_("Invalid doctype {0}").format(doctype), frappe.PermissionError)

	reference_field, source_doctype, item_reference_field = reference_fields[doctype]

	# `reference_name` is the caller's own document. The targets belong to the counterpart company
	# and the caller legitimately may not be able to read them, so the source is what decides
	# access here rather than the doctype being counted. doc= brings User Permissions in.
	frappe.has_permission(source_doctype, doc=reference_name, throw=True)

	# `reference_fieldname` is selected as a column below and its value becomes the result key,
	# so an unchecked one returns any field of the item table to the caller.
	if reference_fieldname != item_reference_field:
		frappe.throw(_("Invalid field {0}").format(reference_fieldname), frappe.PermissionError)

	received_items_map = {}
	for item in get_inter_company_items(
		doctype, {reference_field: reference_name}, reference_fieldname, ["stock_qty"]
	):
		key = item.get(reference_fieldname)
		if key:
			received_items_map[key] = received_items_map.get(key, 0.0) + flt(item.stock_qty)

	return received_items_map


def get_inter_company_items(doctype, filters, reference_fieldname, fields):
	"""Items of the submitted documents matching `filters`, and of their returns for Purchase Invoices.
	A return row links only the invoice row it returns, so it gets that row's `reference_fieldname`."""
	parents = frappe.get_all(doctype, filters={**filters, "docstatus": 1}, pluck="name")
	if not parents:
		return []

	fields = ["name", reference_fieldname, *fields]
	if doctype == "Purchase Invoice":
		parents += frappe.get_all(
			doctype, filters={"return_against": ("in", parents), "docstatus": 1}, pluck="name"
		)
		fields.append("purchase_invoice_item")

	items = frappe.get_all(doctype + " Item", filters={"parent": ("in", parents)}, fields=fields)
	reference_by_row = {item.name: item.get(reference_fieldname) for item in items}
	for item in items:
		item[reference_fieldname] = reference_by_row[item.name] or reference_by_row.get(
			item.get("purchase_invoice_item")
		)

	return items


def set_purchase_references(doc):
	# add internal PO or PR links if any

	if doc.is_internal_transfer():
		if doc.doctype == "Purchase Receipt":
			so_item_map = get_delivery_note_details(doc.inter_company_invoice_reference)

			if so_item_map:
				pd_item_map, parent_child_map, warehouse_map = get_pd_details(
					"Purchase Order Item", so_item_map, "sales_order_item"
				)

				update_pr_items(doc, so_item_map, pd_item_map, parent_child_map, warehouse_map)

		elif doc.doctype == "Purchase Invoice":
			dn_item_map, so_item_map = get_sales_invoice_details(doc.inter_company_invoice_reference)
			# First check for Purchase receipt
			if list(dn_item_map.values()):
				pd_item_map, parent_child_map, warehouse_map = get_pd_details(
					"Purchase Receipt Item", dn_item_map, "delivery_note_item"
				)

				update_pi_items(
					doc,
					"pr_detail",
					"purchase_receipt",
					dn_item_map,
					pd_item_map,
					parent_child_map,
					warehouse_map,
				)


def update_pi_items(
	doc,
	detail_field,
	parent_field,
	sales_item_map,
	purchase_item_map,
	parent_child_map,
	warehouse_map,
):
	po_item_warehouses = get_po_item_warehouses(doc) if doc.update_stock else {}
	for item in doc.get("items"):
		item.set(detail_field, purchase_item_map.get(sales_item_map.get(item.sales_invoice_item)))
		item.set(parent_field, parent_child_map.get(sales_item_map.get(item.sales_invoice_item)))
		if doc.update_stock:
			item.warehouse = warehouse_map.get(sales_item_map.get(item.sales_invoice_item))
			if not item.warehouse and item.get("purchase_order") and item.get("purchase_order_item"):
				item.warehouse = po_item_warehouses.get(item.purchase_order_item)


def update_pr_items(doc, sales_item_map, purchase_item_map, parent_child_map, warehouse_map):
	po_item_warehouses = get_po_item_warehouses(doc)
	for item in doc.get("items"):
		item.warehouse = warehouse_map.get(sales_item_map.get(item.delivery_note_item))
		if not item.warehouse and item.get("purchase_order") and item.get("purchase_order_item"):
			item.warehouse = po_item_warehouses.get(item.purchase_order_item)


def get_po_item_warehouses(doc):
	po_items = [
		d.purchase_order_item
		for d in doc.get("items")
		if d.get("purchase_order") and d.get("purchase_order_item")
	]
	if not po_items:
		return {}

	return dict(
		frappe.get_all(
			"Purchase Order Item",
			filters={"name": ["in", po_items]},
			fields=["name", "warehouse"],
			as_list=True,
		)
	)


def get_delivery_note_details(internal_reference):
	si_item_details = frappe.get_all(
		"Delivery Note Item", fields=["name", "so_detail"], filters={"parent": internal_reference}
	)

	return {d.name: d.so_detail for d in si_item_details if d.so_detail}


def get_sales_invoice_details(internal_reference):
	dn_item_map = {}
	so_item_map = {}

	si_item_details = frappe.get_all(
		"Sales Invoice Item",
		fields=["name", "so_detail", "dn_detail"],
		filters={"parent": internal_reference},
	)

	for d in si_item_details:
		if d.dn_detail:
			dn_item_map.setdefault(d.name, d.dn_detail)
		if d.so_detail:
			so_item_map.setdefault(d.name, d.so_detail)

	return dn_item_map, so_item_map


def get_pd_details(doctype, sd_detail_map, sd_detail_field):
	pd_item_map = {}
	accepted_warehouse_map = {}
	parent_child_map = {}

	pd_item_details = frappe.get_all(
		doctype,
		fields=[sd_detail_field, "name", "warehouse", "parent"],
		filters={sd_detail_field: ("in", list(sd_detail_map.values()))},
	)

	for d in pd_item_details:
		pd_item_map.setdefault(d.get(sd_detail_field), d.name)
		parent_child_map.setdefault(d.get(sd_detail_field), d.parent)
		accepted_warehouse_map.setdefault(d.get(sd_detail_field), d.warehouse)

	return pd_item_map, parent_child_map, accepted_warehouse_map


def update_taxes(
	doc,
	party=None,
	party_type=None,
	company=None,
	doctype=None,
	party_address=None,
	company_address=None,
	shipping_address_name=None,
	master_doctype=None,
):
	# Update Party Details
	party_details = _get_party_details(
		party=party,
		party_type=party_type,
		company=company,
		doctype=doctype,
		party_address=party_address,
		company_address=company_address,
		shipping_address=shipping_address_name,
	)

	# Update taxes and charges if any
	doc.taxes_and_charges = party_details.get("taxes_and_charges")
	doc.set("taxes", party_details.get("taxes"))


def update_address(doc, address_field, address_display_field, address_name):
	doc.set(address_field, address_name)
	fetch_values = get_fetch_values(doc.doctype, address_field, address_name)

	for key, value in fetch_values.items():
		doc.set(key, value)

	doc.set(address_display_field, get_address_display(doc.get(address_field)))


@frappe.whitelist()
def create_invoice_discounting(source_name: str, target_doc: str | dict | Document | None = None):
	frappe.has_permission("Sales Invoice", doc=source_name, throw=True)
	frappe.has_permission("Invoice Discounting", ptype="create", throw=True)

	invoice = frappe.get_doc("Sales Invoice", source_name)
	invoice_discounting = frappe.new_doc("Invoice Discounting")
	invoice_discounting.company = invoice.company
	invoice_discounting.append(
		"invoices",
		{
			"sales_invoice": source_name,
			"customer": invoice.customer,
			"posting_date": invoice.posting_date,
			"outstanding_amount": invoice.outstanding_amount,
		},
	)

	return invoice_discounting


@frappe.whitelist()
def create_dunning(
	source_name: str,
	target_doc: str | dict | Document | None = None,
	args: str | dict | bool | None = None,
	ignore_permissions: bool = False,
):
	if isinstance(args, bool):
		ignore_permissions = args
		args = None

	args = frappe.parse_json(args) or {}

	def postprocess_dunning(source, target):
		dunning_type = frappe.db.exists("Dunning Type", {"is_default": 1, "company": source.company})
		if dunning_type:
			dunning_type = frappe.get_doc("Dunning Type", dunning_type)
			target.dunning_type = dunning_type.name
			target.rate_of_interest = dunning_type.rate_of_interest
			target.dunning_fee = flt(dunning_type.dunning_fee) / target.conversion_rate
			target.income_account = dunning_type.income_account
			target.cost_center = dunning_type.cost_center
			target.language = source.language

		if source.payment_schedule:
			outstanding = get_payment_schedule_outstanding(source, source.payment_schedule)
			for row in target.overdue_payments[:]:
				if row.sales_invoice == source.name and row.payment_schedule in outstanding:
					row.outstanding = outstanding[row.payment_schedule]
					if flt(row.outstanding, row.precision("outstanding")) <= 0:
						target.remove(row)

		if (
			source.is_opening == "Yes"
			and not source.payment_schedule
			and source.due_date
			and getdate(source.due_date) < getdate(target.posting_date)
			and flt(source.outstanding_amount) > 0
		):
			target.append(
				"overdue_payments",
				{
					"sales_invoice": source.name,
					"due_date": source.due_date,
					"outstanding": get_invoice_outstanding(source),
				},
			)

		if not target.overdue_payments:
			frappe.throw(_("There are no overdue payments to include in this Dunning."))
		target.validate()
		if dunning_type:
			target.get_dunning_letter_text()

	return get_mapped_doc(
		from_doctype="Sales Invoice",
		from_docname=source_name,
		target_doc=target_doc,
		table_maps={
			"Sales Invoice": {
				"doctype": "Dunning",
				"field_map": {"customer_address": "customer_address", "parent": "sales_invoice"},
			},
			"Payment Schedule": {
				"doctype": "Overdue Payment",
				"field_map": {"name": "payment_schedule", "parent": "sales_invoice"},
				"condition": lambda doc: (
					doc.outstanding > 0
					and getdate(doc.due_date) < getdate()
					and (not args.get("filtered_children") or doc.name in args["filtered_children"])
				),
			},
		},
		postprocess=postprocess_dunning,
		ignore_permissions=ignore_permissions,
	)
