# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json
from collections import defaultdict
from itertools import groupby

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.mapper import map_child_doc
from frappe.utils import cint, cstr, flt, get_link_to_form

from erpnext.selling.doctype.sales_order.mapper import (
	make_delivery_note as create_delivery_note_from_sales_order,
)
from erpnext.selling.doctype.sales_order.mapper import (
	make_sales_invoice as create_sales_invoice_from_sales_order,
)
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.serial_batch_identity import SerialBatchIdentity


def validate_item_locations(pick_list):
	if not pick_list.locations:
		frappe.throw(_("Add items in the Item Locations table"))


@frappe.whitelist()
def create_delivery_note(source_name: str, target_doc: str | dict | Document | None = None):
	return create_delivery(source_name, target_doc, "Delivery Note")


@frappe.whitelist()
def create_delivery(
	source_name: str, target_doc: str | dict | Document | None = None, target: str | None = None
):
	pick_list = frappe.get_doc("Pick List", source_name, check_permission=True)
	target = target or (frappe.flags.args or {}).get("target") or "Delivery Note"
	validate_item_locations(pick_list)
	sales_dict = dict()
	documents = []
	sales_orders = get_sales_order_headers({location.sales_order for location in pick_list.locations})

	for key, rows in groupby(sorted(sales_orders, key=get_header_key), key=get_header_key):
		sales_dict[key] = {row.sales_order for row in rows}

	if sales_dict:
		documents.extend(create_delivery_with_so(sales_dict, pick_list, target))

	if any(
		not row.sales_order and flt(row.picked_qty) > flt(row.delivered_qty) for row in pick_list.locations
	):
		documents.append(create_delivery_wo_so(pick_list, target, target_doc).save())

	if not documents:
		frappe.throw(_("Nothing picked in this Pick List is left to deliver."))

	if len(documents) == 1:
		return documents[0]
	else:
		from frappe.utils import comma_and

		doc_list = [get_link_to_form(target, p.name) for p in documents]
		frappe.msgprint(_("{0} created").format(comma_and(doc_list)))


SALES_ORDER_HEADER_FIELDS = (
	"customer",
	"company_address",
	"dispatch_address_name",
	"shipping_address_name",
	"customer_address",
	"currency",
	"selling_price_list",
	"taxes_and_charges",
	"apply_discount_on",
	"additional_discount_percentage",
	"discount_amount",
	"tc_name",
	"terms",
	"payment_terms_template",
)

SALES_ORDER_TAX_KEY_FIELDS = (
	"charge_type",
	"account_head",
	"rate",
	"row_id",
	"included_in_print_rate",
	"cost_center",
)


def get_header_key(sales_order):
	key = tuple(cstr(sales_order.get(field)) for field in SALES_ORDER_HEADER_FIELDS)
	key += (
		tuple(
			tuple(cstr(tax.get(field)) for field in SALES_ORDER_TAX_KEY_FIELDS) for tax in sales_order.taxes
		),
	)
	if has_order_specific_amounts(sales_order):
		key += (sales_order.sales_order,)

	return key


def has_order_specific_amounts(sales_order):
	if flt(sales_order.discount_amount) and not flt(sales_order.additional_discount_percentage):
		return True

	return any(tax.charge_type == "Actual" for tax in sales_order.taxes)


def get_sales_order_headers(sales_orders):
	sales_orders = [so for so in sales_orders if so]
	if not sales_orders:
		return []

	headers = frappe.get_all(
		"Sales Order",
		filters={"name": ("in", sales_orders)},
		fields=["name as sales_order", *SALES_ORDER_HEADER_FIELDS],
	)
	taxes = get_sales_order_taxes(sales_orders)
	for header in headers:
		header.taxes = taxes.get(header.sales_order, [])

	return headers


def get_sales_order_taxes(sales_orders):
	tax = frappe.qb.DocType("Sales Taxes and Charges")
	rows = (
		frappe.qb.from_(tax)
		.select(tax.parent, *[tax[field] for field in SALES_ORDER_TAX_KEY_FIELDS])
		.where((tax.parenttype == "Sales Order") & (tax.parent.isin(sales_orders)))
		.orderby(tax.parent)
		.orderby(tax.idx)
	).run(as_dict=True)

	taxes = {}
	for row in rows:
		taxes.setdefault(row.parent, []).append(row)

	return taxes


def create_dn_wo_so(pick_list, delivery_note=None):
	return create_delivery_wo_so(pick_list, "Delivery Note", delivery_note).save()


def create_delivery_wo_so(pick_list, target, target_doc=None, selected_locations=None):
	if not target_doc:
		# currency comes from the customer or company, not the global default
		target_doc = frappe.new_doc(target, currency=None)

	target_doc.company = pick_list.company

	if not target_doc.customer:
		target_doc.customer = pick_list.customer

	item_table_mapper_without_so = {
		"doctype": f"{target} Item",
		"field_map": {
			"rate": "rate",
			"name": "name",
			"parent": "",
		},
	}
	map_pl_locations(
		pick_list, item_table_mapper_without_so, target_doc, selected_locations=selected_locations
	)
	target_doc.flags.ignore_mandatory = True
	if target == "Sales Invoice":
		target_doc.update_stock = 1

	return target_doc


@frappe.whitelist()
def create_dn_for_pick_lists(
	source_name: str, target_doc: str | dict | Document | None = None, kwargs: dict | str | None = None
):
	"""Get Items from Multiple Pick Lists and create a Delivery Note for filtered customer"""
	if kwargs is None:
		kwargs = {}
	kwargs = frappe.parse_json(kwargs)

	pick_list = frappe.get_doc("Pick List", source_name, check_permission=True)
	validate_item_locations(pick_list)

	sales_order_arg = kwargs.get("sales_order")
	customer_arg = kwargs.get("customer")

	if sales_order_arg:
		sales_orders = {sales_order_arg}
	else:
		sales_orders = {row.sales_order for row in pick_list.locations if row.sales_order}

		if customer_arg:
			sales_orders = frappe.get_all(
				"Sales Order",
				filters={"customer": customer_arg, "name": ["in", list(sales_orders)]},
				pluck="name",
			)

	delivery_note = create_delivery_from_so(
		pick_list, sales_orders, "Delivery Note", target_doc=target_doc, kwargs=kwargs
	)

	# rows without a Sales Order belong to the Pick List's own customer, if it has one
	is_other_customer = customer_arg and pick_list.customer and customer_arg != pick_list.customer
	if (
		not sales_order_arg
		and not is_other_customer
		and not all(item.sales_order for item in pick_list.locations)
	):
		if isinstance(delivery_note, str | dict):
			delivery_note = frappe.get_doc(frappe.parse_json(delivery_note))

		delivery_note = create_delivery_wo_so(
			pick_list, "Delivery Note", delivery_note, set(kwargs.get("filtered_children") or [])
		)

	return delivery_note


def create_dn_with_so(sales_dict, pick_list):
	return create_delivery_with_so(sales_dict, pick_list, "Delivery Note")


def create_delivery_with_so(sales_dict, pick_list, target):
	"""Create target document for each customer (based on SO) in a Pick List."""
	documents = []

	for key in sales_dict:
		document = create_delivery_from_so(pick_list, sales_dict[key], target)
		# e.g. less than one product bundle is picked
		if document and document.get("items"):
			document.flags.ignore_mandatory = True
			# updates packed_items on save
			# save as multiple customers are possible
			if target == "Sales Invoice":
				document.update_stock = 1
			document.save()
			documents.append(document)

	return documents


def create_dn_from_so(pick_list, sales_order_list, delivery_note=None, kwargs=None):
	return create_delivery_from_so(
		pick_list, sales_order_list, "Delivery Note", target_doc=delivery_note, kwargs=kwargs
	)


def create_delivery_from_so(pick_list, sales_order_list, target, target_doc=None, kwargs=None):
	if not sales_order_list:
		return target_doc

	if kwargs is None:
		kwargs = {}

	item_table_mapper = {
		"doctype": f"{target} Item",
		"field_map": {
			"rate": "rate",
			"name": "so_detail",
			"parent": "against_sales_order" if target == "Delivery Note" else "sales_order",
		},
		"condition": lambda doc: abs(doc.delivered_qty) < abs(doc.qty) and doc.delivered_by_supplier != 1,
	}
	selected_locations = set(kwargs.get("filtered_children") or [])

	mapper_kwargs = {"skip_item_mapping": True, "ignore_pricing_rule": pick_list.ignore_pricing_rule}

	target_doc = (
		create_delivery_note_from_sales_order(next(iter(sales_order_list)), target_doc, kwargs=mapper_kwargs)
		if target == "Delivery Note"
		else create_sales_invoice_from_sales_order(
			next(iter(sales_order_list)), target_doc, args=mapper_kwargs
		)
	)

	if not target_doc:
		return

	for so in sales_order_list:
		map_pl_locations(pick_list, item_table_mapper, target_doc, so, selected_locations)

	return target_doc


def map_pl_locations(pick_list, item_mapper, target_doc, sales_order=None, selected_locations=None):
	sales_order_items = (
		{d.name: d for d in frappe.get_doc("Sales Order", sales_order).items} if sales_order else {}
	)
	condition = item_mapper.get("condition")
	# an emptied Sales Order link is stored as ""
	locations = [row for row in pick_list.locations if (row.sales_order or None) == sales_order]
	moved_serial_nos = get_moved_serial_nos(locations)
	cost_centers = get_cost_centers(
		[sales_order_items.get(row.sales_order_item) or row for row in locations], target_doc
	)

	for location in locations:
		if location.product_bundle_item:
			continue

		if selected_locations and location.name not in selected_locations:
			continue

		sales_order_item = sales_order_items.get(location.sales_order_item)
		if sales_order_item and condition and not condition(sales_order_item):
			continue

		source_doc = sales_order_item or location

		child_item = map_child_doc(source_doc, target_doc, item_mapper)

		if child_item:
			child_item.against_pick_list = pick_list.name
			child_item.pick_list_item = location.name
			child_item.warehouse = location.warehouse
			child_item.qty = flt(location.picked_qty - location.delivered_qty) / (
				flt(child_item.conversion_factor) or 1
			)
			child_item.batch_no = location.batch_no
			child_item.serial_no = get_pending_serial_nos(location, moved_serial_nos)
			child_item.use_serial_batch_fields = location.use_serial_batch_fields

			if not child_item.qty:
				target_doc.items.remove(child_item)
				continue

			update_child_item(source_doc, child_item, target_doc, cost_centers)

	if sales_order:
		add_product_bundles_to_target(pick_list, target_doc, item_mapper, sales_order, selected_locations)

	set_target_missing_values(target_doc)

	target_doc.company = pick_list.company
	if sales_order:
		target_doc.customer = frappe.get_value("Sales Order", sales_order, "customer")


def get_moved_serial_nos(locations, moved_qty_field="delivered_qty"):
	"""Return the lower-cased serial nos that earlier deliveries or transfers of the partly moved rows took."""
	moved = get_moved_entries([row.name for row in locations if row.serial_no and row.get(moved_qty_field)])
	numbers = SerialBatchIdentity("Serial No").get_number_map(
		[entry.serial_no for entries in moved.values() for entry in entries if entry.serial_no]
	)
	return {
		row: {numbers[entry.serial_no].lower() for entry in entries if entry.serial_no in numbers}
		for row, entries in moved.items()
	}


def get_pending_serial_nos(location, moved_serial_nos, moved_qty_field="delivered_qty"):
	"""Return the serial nos a partly moved row still has to move, capped at its pending qty."""
	if not location.get(moved_qty_field):
		return location.serial_no

	moved = moved_serial_nos.get(location.name, set())
	pending_serial_nos = [
		number for number in get_serial_nos(location.serial_no) if number.lower() not in moved
	]
	pending_qty = max(cint(flt(location.picked_qty) - flt(location.get(moved_qty_field))), 0)
	return "\n".join(pending_serial_nos[:pending_qty])


def get_moved_entries(pick_list_items):
	"""Return the serial and batch entries that submitted vouchers of the pick list rows took, by row."""
	if not pick_list_items:
		return {}

	pick_list_item_by_voucher_detail = {}
	for doctype in ("Delivery Note Item", "Sales Invoice Item", "Stock Entry Detail"):
		pick_list_item_by_voucher_detail.update(
			frappe.get_all(
				doctype,
				filters={"pick_list_item": ("in", pick_list_items), "docstatus": 1},
				fields=["name", "pick_list_item"],
				as_list=True,
			)
		)
	if not pick_list_item_by_voucher_detail:
		return {}

	bundle = frappe.qb.DocType("Serial and Batch Bundle")
	entry = frappe.qb.DocType("Serial and Batch Entry")
	entries = (
		frappe.qb.from_(entry)
		.join(bundle)
		.on(entry.parent == bundle.name)
		.select(bundle.voucher_detail_no, entry.serial_no, entry.batch_no, entry.qty)
		.where(
			bundle.voucher_detail_no.isin(list(pick_list_item_by_voucher_detail))
			& (bundle.type_of_transaction == "Outward")
			& (bundle.docstatus == 1)
			& (bundle.is_cancelled == 0)
		)
	).run(as_dict=True)

	moved = defaultdict(list)
	for row in entries:
		moved[pick_list_item_by_voucher_detail[row.voucher_detail_no]].append(row)

	return moved


def add_product_bundles_to_delivery_note(pick_list, delivery_note, item_mapper, sales_order=None) -> None:
	return add_product_bundles_to_target(pick_list, delivery_note, item_mapper, sales_order)


def add_product_bundles_to_target(
	pick_list, target_doc, item_mapper, sales_order=None, selected_locations=None
) -> None:
	"""Add product bundles found in pick list to target document.

	When mapping pick list items, the bundle item itself isn't part of the
	locations. Dynamically fetch and add parent bundle item into target document."""
	product_bundles = pick_list._get_product_bundles()
	if selected_locations:
		selected_bundles = {
			row.sales_order_item
			for row in pick_list.locations
			if row.product_bundle_item and row.name in selected_locations
		}
		product_bundles = [so_row for so_row in product_bundles if so_row in selected_bundles]

	product_bundle_qty_map = pick_list._get_product_bundle_qty_map(product_bundles)

	for so_row in product_bundles:
		sales_order_item = frappe.get_doc("Sales Order Item", so_row)
		if sales_order and sales_order_item.parent != sales_order:
			continue

		bundle_items = product_bundle_qty_map.get(so_row)
		if not bundle_items:
			frappe.throw(
				_("Row #{0}: cannot resolve the Product Bundle version for Item {1}.").format(
					sales_order_item.idx, frappe.bold(sales_order_item.item_code)
				)
			)

		pending_qty = pick_list._compute_picked_qty_for_bundle(so_row, bundle_items, pending_only=True)
		if not pending_qty:
			continue

		target_bundle_item = map_child_doc(sales_order_item, target_doc, item_mapper)
		target_bundle_item.qty = flt(
			pending_qty / (flt(target_bundle_item.conversion_factor) or 1),
			target_bundle_item.precision("qty"),
		)
		target_bundle_item.against_pick_list = pick_list.name
		update_child_item(sales_order_item, target_bundle_item, target_doc)


@frappe.whitelist()
def create_stock_entry(pick_list: str | dict):
	pick_list = frappe.get_doc(frappe.parse_json(pick_list))
	pick_list.check_permission("read")
	validate_item_locations(pick_list)

	stock_entry = frappe.new_doc("Stock Entry")
	stock_entry.pick_list = pick_list.get("name")
	stock_entry.purpose = pick_list.get("purpose")
	stock_entry.company = pick_list.get("company")

	job_card = pick_list.get("material_request") and frappe.db.get_value(
		"Material Request", pick_list.get("material_request"), "job_card"
	)

	if job_card:
		stock_entry = update_stock_entry_based_on_job_card(pick_list, stock_entry, job_card)
	elif pick_list.get("work_order"):
		stock_entry = update_stock_entry_based_on_work_order(pick_list, stock_entry)
	elif pick_list.get("material_request"):
		stock_entry = update_stock_entry_based_on_material_request(pick_list, stock_entry)
	else:
		stock_entry = update_stock_entry_items_with_no_reference(pick_list, stock_entry)

	stock_entry.set_stock_entry_type()

	if not stock_entry.get("items"):
		return frappe.msgprint(_("All picked items have already been transferred against this Pick List"))

	stock_entry.set_missing_values()

	return stock_entry.as_dict()


def update_delivery_note_item(source, target, delivery_note):
	return update_child_item(source, target, delivery_note)


def update_child_item(source, target, target_doc, cost_centers=None):
	"""``cost_centers``: from get_cost_centers, to skip the per row queries."""
	if cost_centers is None:
		cost_centers = get_cost_centers([source], target_doc)

	target.cost_center = cost_centers.get((source.item_code, source.item_group))


def get_cost_centers(sources, target_doc):
	"""Cost Center per (item_code, item_group) of `sources`: the Project's, else the Item's,
	else the Item Group's."""
	keys = {(source.item_code, source.item_group) for source in sources}
	if cost_center := frappe.db.get_value("Project", target_doc.project, "cost_center"):
		return dict.fromkeys(keys, cost_center)

	item_cost_centers = get_cost_center({item for item, _group in keys}, "Item", target_doc.company)
	groups = {group for item, group in keys if not item_cost_centers.get(item)}
	group_cost_centers = get_cost_center(groups, "Item Group", target_doc.company)

	return {
		(item, group): item_cost_centers.get(item) or group_cost_centers.get(group) for item, group in keys
	}


def get_cost_center(for_items, from_doctype, company):
	"""Returns Cost Center for each Item or Item Group"""
	for_items = [item for item in for_items if item]
	if not for_items:
		return {}

	return dict(
		frappe.get_all(
			"Item Default",
			filters={"parent": ("in", for_items), "parenttype": from_doctype, "company": company},
			fields=["parent", "buying_cost_center"],
			as_list=True,
		)
	)


def set_delivery_note_missing_values(target):
	return set_target_missing_values(target)


def set_target_missing_values(target):
	target.run_method("set_missing_values")
	target.run_method("set_po_nos")
	target.run_method("calculate_taxes_and_totals")


def stock_entry_exists(pick_list_name):
	return frappe.db.exists("Stock Entry", {"pick_list": pick_list_name})


def update_stock_entry_based_on_job_card(pick_list, stock_entry, job_card):
	job_card = frappe.db.get_value(
		"Job Card",
		job_card,
		[
			"name",
			"work_order",
			"bom_no",
			"semi_fg_bom",
			"for_quantity",
			"transferred_qty",
			"wip_warehouse",
			"project",
		],
		as_dict=True,
	)

	stock_entry.purpose = "Material Transfer for Manufacture"
	stock_entry.job_card = job_card.name
	stock_entry.work_order = job_card.work_order
	stock_entry.from_bom = 1
	stock_entry.bom_no = job_card.semi_fg_bom or job_card.bom_no
	stock_entry.fg_completed_qty = max(flt(job_card.for_quantity) - flt(job_card.transferred_qty), 0)
	stock_entry.to_warehouse = job_card.wip_warehouse
	stock_entry.project = job_card.project

	job_card_items = get_job_card_items_by_material_request_item(pick_list)

	moved_serial_nos = get_moved_serial_nos(pick_list.locations, "transferred_qty")
	for location in pick_list.locations:
		if get_pending_transfer_stock_qty(location) <= 0:
			continue
		item = frappe._dict()
		update_common_item_properties(item, location, moved_serial_nos)
		item.t_warehouse = job_card.wip_warehouse
		item.job_card_item = job_card_items.get(location.material_request_item)
		stock_entry.append("items", item)

	return stock_entry


def get_job_card_items_by_material_request_item(pick_list):
	material_request_items = [
		location.material_request_item for location in pick_list.locations if location.material_request_item
	]
	if not material_request_items:
		return {}

	return dict(
		frappe.get_all(
			"Material Request Item",
			filters={"name": ["in", material_request_items]},
			fields=["name", "job_card_item"],
			as_list=True,
		)
	)


def update_stock_entry_based_on_work_order(pick_list, stock_entry):
	work_order = frappe.get_doc("Work Order", pick_list.get("work_order"))

	stock_entry.purpose = "Material Transfer for Manufacture"
	stock_entry.work_order = work_order.name
	stock_entry.company = work_order.company
	stock_entry.from_bom = 1
	stock_entry.bom_no = work_order.bom_no
	stock_entry.use_multi_level_bom = work_order.use_multi_level_bom
	stock_entry.fg_completed_qty = 0
	if work_order.bom_no:
		stock_entry.inspection_required = frappe.db.get_value("BOM", work_order.bom_no, "inspection_required")

	is_wip_warehouse_group = frappe.db.get_value("Warehouse", work_order.wip_warehouse, "is_group")
	if not (is_wip_warehouse_group and work_order.skip_transfer):
		wip_warehouse = work_order.wip_warehouse
	else:
		wip_warehouse = None
	stock_entry.to_warehouse = wip_warehouse

	stock_entry.project = work_order.project

	moved_serial_nos = get_moved_serial_nos(pick_list.locations, "transferred_qty")
	for location in pick_list.locations:
		if get_pending_transfer_stock_qty(location) <= 0:
			continue
		item = frappe._dict()
		update_common_item_properties(item, location, moved_serial_nos)
		item.t_warehouse = wip_warehouse

		stock_entry.append("items", item)

	return stock_entry


def update_stock_entry_based_on_material_request(pick_list, stock_entry):
	moved_serial_nos = get_moved_serial_nos(pick_list.locations, "transferred_qty")
	for location in pick_list.locations:
		if get_pending_transfer_stock_qty(location) <= 0:
			continue
		target_warehouse = None
		if location.material_request_item:
			target_warehouse = frappe.get_value(
				"Material Request Item", location.material_request_item, "warehouse"
			)
		item = frappe._dict()
		update_common_item_properties(item, location, moved_serial_nos)
		item.t_warehouse = target_warehouse
		stock_entry.append("items", item)

	return stock_entry


def update_stock_entry_items_with_no_reference(pick_list, stock_entry):
	moved_serial_nos = get_moved_serial_nos(pick_list.locations, "transferred_qty")
	for location in pick_list.locations:
		if get_pending_transfer_stock_qty(location) <= 0:
			continue
		item = frappe._dict()
		update_common_item_properties(item, location, moved_serial_nos)

		stock_entry.append("items", item)

	return stock_entry


def get_pending_transfer_stock_qty(location):
	"""Stock qty of this pick list row still to be moved into a Stock Entry."""
	return flt(location.picked_qty) - flt(location.transferred_qty)


def update_common_item_properties(item, location, moved_serial_nos):
	pending_stock_qty = get_pending_transfer_stock_qty(location)
	item.item_code = location.item_code
	item.item_name = location.item_name
	item.s_warehouse = location.warehouse
	item.transfer_qty = pending_stock_qty
	item.qty = flt(pending_stock_qty / (location.conversion_factor or 1), location.precision("qty"))
	item.uom = location.uom
	item.conversion_factor = location.conversion_factor
	item.stock_uom = location.stock_uom
	item.material_request = location.material_request
	item.serial_no = get_pending_serial_nos(location, moved_serial_nos, "transferred_qty")
	item.batch_no = location.batch_no
	item.use_serial_batch_fields = location.use_serial_batch_fields
	item.material_request_item = location.material_request_item
	item.pick_list_item = location.name
