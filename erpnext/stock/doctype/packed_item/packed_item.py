# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# MIT License. See license.txt

# For license information, please see license.txt


import json
<<<<<<< HEAD
from collections import Counter
=======
from collections import defaultdict
>>>>>>> b03a267 (fix(manufacturing): work order reservation fails for product bundle items)

import frappe
import frappe.defaults
from frappe.model.document import Document
from frappe.query_builder.functions import Abs, Sum
from frappe.utils import cint, flt

from erpnext.stock.get_item_details import (
	ItemDetailsCtx,
	get_conversion_factor,
	get_item_details,
	get_price_list_rate,
)
from erpnext.stock.utils import is_serial_no_wise_valuation_disabled


class PackedItem(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		actual_batch_qty: DF.Float
		actual_qty: DF.Float
		batch_no: DF.Link | None
		conversion_factor: DF.Float
		delivered_by_supplier: DF.Check
		description: DF.TextEditor | None
		incoming_rate: DF.Currency
		item_code: DF.Link | None
		item_name: DF.Data | None
		ordered_qty: DF.Float
		packed_qty: DF.Float
		page_break: DF.Check
		parent: DF.Data
		parent_detail_docname: DF.Data | None
		parent_item: DF.Link | None
		parentfield: DF.Data
		parenttype: DF.Data
		picked_qty: DF.Float
		prevdoc_doctype: DF.Data | None
		projected_qty: DF.Float
		qty: DF.Float
		rate: DF.Currency
		received_qty: DF.Float
		requested_qty: DF.Float
		reserve_stock: DF.Check
		return_against_packed_item: DF.Data | None
		sales_order_packed_item: DF.Data | None
		serial_and_batch_bundle: DF.Link | None
		serial_no: DF.Text | None
		target_warehouse: DF.Link | None
		uom: DF.Link | None
		use_serial_batch_fields: DF.Check
		warehouse: DF.Link | None
	# end: auto-generated types

	def set_actual_and_projected_qty(self):
		"Set actual and projected qty based on warehouse and item_code"
		_bin = frappe.db.get_value(
			"Bin",
			{"item_code": self.item_code, "warehouse": self.warehouse},
			["actual_qty", "projected_qty"],
			as_dict=True,
		)
		self.actual_qty = _bin.actual_qty if _bin else 0
		self.projected_qty = _bin.projected_qty if _bin else 0


def make_packing_list(doc, order_packed_items=None):
	"""Make/Update packing list for Product Bundle Item.

	order_packed_items: a Sales Order's own packed rows by order row, to keep their qty on Update Items."""

	if doc.get("is_subcontracted"):
		return

	if doc.get("_action") and doc._action == "update_after_submit":
		return

	parent_items_price, reset = {}, False
	# a return keeps its original's rates
	set_price_from_children = not doc.get("return_against") and frappe.get_single_value(
		"Selling Settings", "editable_bundle_item_rates"
	)

	stale_packed_items_table = get_indexed_packed_items_table(doc)
	if order_packed_items is None:
		order_packed_items = get_order_packed_items(doc)
	returned_packed_qty = get_returned_packed_qty(order_packed_items) if doc.get("is_return") else {}

	reset = reset_packing_list(doc)

	for item_row in doc.get("items"):
		if is_product_bundle(item_row.item_code):
			component_rows = get_bundle_components(doc, item_row, order_packed_items)
			return_qty = get_return_qty(doc, item_row, component_rows, returned_packed_qty)
			for bundle_item, so_packed_item in component_rows:
				item_data = get_packed_item_details(bundle_item.item_code, doc.company)
				# a component picked from several locations gets a packed row per location
				locations = get_pick_list_locations(
					doc, item_row, bundle_item, item_data, so_packed_item, stale_packed_items_table
				)
				for location in locations or [None]:
					pi_row = add_packed_item_row(
						doc=doc,
						packing_item=bundle_item,
						main_item_row=item_row,
						packed_items_table=stale_packed_items_table,
						reset=reset,
						linked_packed_item=get_linked_packed_item(doc, so_packed_item),
						location=location,
					)
					update_packed_item_basic_data(item_row, pi_row, bundle_item, item_data, so_packed_item)
					if so_packed_item and so_packed_item.name in return_qty:
						pi_row.qty = return_qty[so_packed_item.name]
					update_packed_item_stock_data(
						item_row, pi_row, bundle_item, item_data, doc, so_packed_item
					)
					update_packed_item_price_data(pi_row, item_data, doc)

					if location:
						update_packed_item_with_pick_list_info(item_row, pi_row, location)

					# a zero qty row has no component amount to price it from
					if set_price_from_children and item_row.qty:
						update_product_bundle_rate(parent_items_price, pi_row, item_row)

	if not reset:
		remove_unused_pick_list_rows(doc, stale_packed_items_table)

	if parent_items_price:
		set_product_bundle_rate_amount(doc, parent_items_price)  # set price in bundle item


def get_bundle_components(doc, item_row, order_packed_items):
	"""Components of ``item_row``'s bundle, each with the order's packed row it delivers."""
	order_row = item_row.name if doc.doctype == "Sales Order" else get_order_row(doc, item_row)
	so_packed_items = list(order_packed_items.get(order_row, []))
	return get_component_order_rows(
		doc, item_row.item_code, get_product_bundle_items(item_row.item_code), so_packed_items
	)


def get_kept_packed_items(doc):
	"""Yield (packed row, bundle row, stock qty per bundle unit) for each packed row of the last
	build that make_packing_list keeps for the bundle rows as they are now."""
	packed_items_table = get_indexed_packed_items_table(doc)
	order_packed_items = get_order_packed_items(doc)
	# only a bundle row that has packed rows can keep one
	parent_items = {row.parent_item for row in doc.get("packed_items")}
	for item_row in doc.get("items"):
		if item_row.item_code not in parent_items:
			continue

		for bundle_item, so_packed_item in get_bundle_components(doc, item_row, order_packed_items):
			stale_rows = get_stale_packed_rows(
				doc,
				item_row,
				bundle_item,
				packed_items_table,
				get_linked_packed_item(doc, so_packed_item),
			)
			if stale_rows:
				packed_row = stale_rows.pop(0)
				yield (
					packed_row,
					item_row,
					get_component_stock_qty_per_unit(bundle_item, packed_row.uom, so_packed_item),
				)


def is_product_bundle(item_code: str) -> bool:
	return bool(frappe.db.exists("Product Bundle", {"new_item_code": item_code, "disabled": 0}))


def get_indexed_packed_items_table(doc):
	"""
	Create dict from stale packed items table like:
	{(Parent Item 1, Bundle Item 1, ae4b5678): [{...}], (key): [{value}]}

	Use: to quickly retrieve/check if row existed in table instead of looping n times.
	A component repeated on a bundle shares one key, so rows are kept as a list and
	consumed per occurrence rather than collapsed onto a single row.

	A new doc (e.g. mapped) has no link to its item rows yet, so its packed rows are
	consumed in order per parent item and component. This is only safe if the item rows
	need exactly these rows, e.g. no item row was removed after mapping. Rows made from a
	Sales Order are matched by that order's packed row instead.
	"""
	link_field = get_packed_item_link_field(doc)
	indexed_table = {}
	for packed_item in doc.get("packed_items"):
		parent_row = None if doc.is_new() else packed_item.parent_detail_docname
		if doc.is_new() and packed_item.get(link_field):
			parent_row = packed_item.get(link_field)

		key = (packed_item.parent_item, packed_item.item_code, parent_row)

		indexed_table.setdefault(key, []).append(packed_item)

	if doc.is_new():
		needed_counts = Counter(
			(item_row.item_code, bundle_item.item_code, None)
			for item_row in doc.get("items")
			for bundle_item in get_product_bundle_items(item_row.item_code)
		)
		indexed_table = {
			key: rows for key, rows in indexed_table.items() if key[2] or len(rows) == needed_counts[key]
		}

	return indexed_table


def reset_packing_list(doc):
	"Conditionally reset the table and return if it was reset or not."
	reset_table = False
	doc_before_save = doc.get_doc_before_save()

	if doc_before_save:
		# reset table if:
		# 1. items were deleted
		# 2. if bundle item replaced by another item (same no. of items but different items)
		# we maintain list to track recurring item rows as well
		items_before_save = [(item.name, item.item_code) for item in doc_before_save.get("items")]
		items_after_save = [(item.name, item.item_code) for item in doc.get("items")]
		reset_table = items_before_save != items_after_save
	else:
		# reset: if via Update Items OR
		# if new mapped doc with packed items set (SO -> DN)
		# (cannot determine action)
		reset_table = True

	if reset_table:
		doc.set("packed_items", [])
	return reset_table


def get_product_bundle_items(item_code):
	product_bundle = frappe.qb.DocType("Product Bundle")
	product_bundle_item = frappe.qb.DocType("Product Bundle Item")

	query = (
		frappe.qb.from_(product_bundle_item)
		.join(product_bundle)
		.on(product_bundle_item.parent == product_bundle.name)
		.select(
			product_bundle_item.item_code,
			product_bundle_item.qty,
			product_bundle_item.uom,
			product_bundle_item.description,
		)
		.where((product_bundle.new_item_code == item_code) & (product_bundle.disabled == 0))
		.orderby(product_bundle_item.idx)
	)
	return query.run(as_dict=True)


def add_packed_item_row(
	doc, packing_item, main_item_row, packed_items_table, reset, linked_packed_item=None, location=None
):
	"""Add and return packed item row.
	doc: Transaction document
	packing_item (dict): Packed Item details
	main_item_row (dict): Items table row corresponding to packed item
	packed_items_table (dict): Packed Items table before save (indexed)
	reset (bool): State if table is reset or preserved as is
	linked_packed_item (str): the Sales Order's packed row this row delivers, or the packed row it returns
	location (dict): Pick List row the packed row is packed from
	"""
	exists, pi_row = False, {}

	# a component repeated on the bundle shares one key; consume stale rows in order so
	# each occurrence keeps its own packed row instead of overwriting a single one
	if stale_rows := get_stale_packed_rows(
		doc, main_item_row, packing_item, packed_items_table, linked_packed_item
	):
		pi_row, exists = stale_rows.pop(get_stale_row_idx(stale_rows, location)), True

	if not exists:
		pi_row = doc.append("packed_items", {})
	elif reset:  # add row if row exists but table is reset
		pi_row.idx = None
		if doc.is_new():
			pi_row.name = None
		pi_row = doc.append("packed_items", pi_row)

	pi_row.set(get_packed_item_link_field(doc), linked_packed_item)

	# a component added to a saved order (later save or Update Items) is reserved like a new order's
	if doc.get("reserve_stock") and (doc.is_new() or not exists):
		pi_row.reserve_stock = 1

	return pi_row


def get_stale_packed_rows(doc, main_item_row, packing_item, packed_items_table, linked_packed_item):
	"""Rows of the packed items table before save that ``main_item_row``'s component can reuse."""
	key = get_packed_item_key(
		doc, main_item_row, packing_item.item_code, packed_items_table, linked_packed_item
	)
	return packed_items_table.get(key)


def get_packed_item_key(doc, main_item_row, item_code, packed_items_table, linked_packed_item=None):
	# an unsaved row made from a Sales Order or a return is found by the packed row it links to,
	# so it keeps its own packed row when a row above it is deleted
	order_key = (main_item_row.item_code, item_code, linked_packed_item)
	if doc.is_new() and linked_packed_item and packed_items_table.get(order_key):
		return order_key

	return (main_item_row.item_code, item_code, None if doc.is_new() else main_item_row.name)


def get_stale_row_idx(stale_rows, location=None):
	"""Index of the stale row packed from the Pick List row ``location``, else of the first one."""
	if not location:
		return 0
	return next((idx for idx, row in enumerate(stale_rows) if is_packed_from(row, location)), 0)


def set_incoming_rate_from_bundle(row, bundle):
	"""Rate of the serial or batch nos picked on submit; validate looked it up before they were picked."""
	# serial nos valued as one pool carry no rate of their own
	if not is_serial_no_wise_valuation_disabled(row.item_code):
		row.db_set("incoming_rate", flt(bundle.avg_rate, row.precision("incoming_rate")))


def get_location_filters(row) -> dict:
	"""Filters that tell apart a component's packed rows of one bundle row, or their ledger entries."""
	if row.serial_and_batch_bundle:
		return {"serial_and_batch_bundle": row.serial_and_batch_bundle}
	return {"warehouse": row.warehouse}


def is_packed_from(pi_row, location):
	"""Whether a packed row holds serial nos of the Pick List row ``location``, or its warehouse and batch."""
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	serial_nos = {number.lower() for number in get_serial_nos(pi_row.serial_no)}
	if serial_nos & {number.lower() for number in get_serial_nos(location.serial_no)}:
		return True
	return (pi_row.warehouse, pi_row.batch_no or "") == (location.warehouse, location.batch_no or "")


def remove_unused_pick_list_rows(doc, packed_items_table):
	"""Drop packed rows a re-save no longer packs from the Pick List, e.g. after the bundle qty is lowered."""
	pick_list_rows = {item.name for item in doc.get("items") if item.get("against_pick_list")}
	for rows in packed_items_table.values():
		for row in rows:
			if row.parent_detail_docname in pick_list_rows:
				doc.remove(row)


def get_packed_item_details(item_code, company):
	item = frappe.qb.DocType("Item")
	item_default = frappe.qb.DocType("Item Default")
	query = (
		frappe.qb.from_(item)
		.left_join(item_default)
		.on((item_default.parent == item.name) & (item_default.company == company))
		.select(
			item.item_name,
			item.is_stock_item,
			item.description,
			item.stock_uom,
			item.valuation_rate,
			item_default.default_warehouse,
		)
		.where(item.name == item_code)
	)
	return query.run(as_dict=True)[0]


def update_packed_item_basic_data(main_item_row, pi_row, packing_item, item_data, so_packed_item=None):
	pi_row.parent_item = main_item_row.item_code
	pi_row.parent_detail_docname = main_item_row.name or main_item_row.idx
	pi_row.item_code = packing_item.item_code
	pi_row.item_name = item_data.item_name
	pi_row.uom = item_data.stock_uom
	pi_row.qty = get_packed_qty(main_item_row, packing_item, item_data, so_packed_item)
	pi_row.conversion_factor = main_item_row.conversion_factor
	pi_row.delivered_by_supplier = main_item_row.get("delivered_by_supplier")

	if not pi_row.description:
		pi_row.description = packing_item.get("description")


def get_packed_qty(main_item_row, packing_item, item_data, so_packed_item=None):
	"""Component stock qty to pack for the bundle row."""
	return flt(
		get_component_stock_qty_per_unit(packing_item, item_data.stock_uom, so_packed_item)
		* flt(main_item_row.stock_qty),
		frappe.get_precision("Packed Item", "qty"),
	)


def get_component_stock_qty_per_unit(packing_item, stock_uom, so_packed_item=None):
	"""Component stock qty per bundle stock unit; a Sales Order's packed row keeps the qty it was ordered with."""
	# component qty is in the bundle row's UOM; convert to stock qty
	qty_per_unit = flt(packing_item.qty) * get_component_conversion_factor(packing_item, stock_uom)
	return get_ordered_qty_per_unit(qty_per_unit, so_packed_item)


def get_ordered_qty_per_unit(qty_per_unit, so_packed_item=None):
	"""``qty_per_unit``, or the order's own ratio if the conversion changed after the order was packed."""
	# the order's ratio comes from its rounded packed qty, so use it only once the conversion has changed
	if so_packed_item and so_packed_item.qty_per_unit:
		ordered_qty = flt(
			qty_per_unit * flt(so_packed_item.order_stock_qty), frappe.get_precision("Packed Item", "qty")
		)
		if ordered_qty != flt(so_packed_item.qty):
			return so_packed_item.qty_per_unit

	return qty_per_unit


def get_component_conversion_factor(packing_item, stock_uom):
	uom = packing_item.get("uom")
	if not uom or uom == stock_uom:
		return 1.0
	return flt(get_conversion_factor(packing_item.item_code, uom).get("conversion_factor")) or 1.0


def update_packed_item_stock_data(main_item_row, pi_row, packing_item, item_data, doc, so_packed_item=None):
	# TODO batch_no, actual_batch_qty, incoming_rate
	if so_packed_item and not doc.get("is_return"):
		# reserved stock must ship from the reserved warehouse; otherwise keep any edit on this row
		if so_packed_item.reserve_stock or not pi_row.warehouse:
			pi_row.warehouse = so_packed_item.warehouse

	reserved = so_packed_item and so_packed_item.reserve_stock and not doc.get("is_return")
	if not reserved and is_on_old_row_warehouse(main_item_row, pi_row):
		pi_row.warehouse = main_item_row.warehouse

	if not pi_row.warehouse:
		fetch_warehouse = doc.get("is_pos") or item_data.is_stock_item or not item_data.default_warehouse
		pi_row.warehouse = (
			main_item_row.warehouse
			if (fetch_warehouse and main_item_row.warehouse)
			else item_data.default_warehouse
		)

	if not pi_row.target_warehouse:
		pi_row.target_warehouse = main_item_row.get("target_warehouse")

	if not item_data.is_stock_item:
		pi_row.reserve_stock = 0

	bin = get_packed_item_bin_qty(packing_item.item_code, pi_row.warehouse)
	pi_row.actual_qty = flt(bin.get("actual_qty"))
	pi_row.projected_qty = flt(bin.get("projected_qty"))
	pi_row.use_serial_batch_fields = frappe.get_single_value("Stock Settings", "use_serial_batch_fields")


def is_on_old_row_warehouse(main_item_row, pi_row) -> bool:
	"""The bundle row's warehouse changed since the last save and this packed row still has the old one."""
	saved_row = main_item_row.get_doc_before_save()
	if not saved_row:
		return False

	return saved_row.warehouse != main_item_row.warehouse and pi_row.warehouse == saved_row.warehouse


def get_order_packed_items(doc) -> dict:
	"""Packed rows of the rows this document is made from, by that row in idx order:
	the returned document's for a return, else the Sales Order's."""
	return get_packed_items_of_order_rows(
		{row for item in doc.get("items") if (row := get_order_row(doc, item))},
		doc.doctype if doc.get("is_return") else "Sales Order",
	)


def get_linked_packed_item(doc, so_packed_item):
	"""Name of the Sales Order packed row a row delivers, or of the packed row a return row reverses."""
	if so_packed_item and doc.doctype != "Sales Order":
		return so_packed_item.name


def get_packed_item_link_field(doc):
	return "return_against_packed_item" if doc.get("is_return") else "sales_order_packed_item"


def get_order_row(doc, item_row):
	"""Row whose packed rows ``item_row`` keeps the qty of."""
	if not doc.get("is_return"):
		return item_row.get("so_detail")
	return item_row.get(
		"dn_detail" if doc.doctype == "Delivery Note" else frappe.scrub(doc.doctype) + "_item"
	)


def get_packed_items_of_order_rows(order_rows, doctype="Sales Order") -> dict:
	"""Packed rows of the given rows of ``doctype``, by row in idx order."""
	if not order_rows:
		return {}

	packed_item = frappe.qb.DocType("Packed Item")
	order_item = frappe.qb.DocType(f"{doctype} Item")
	rows = (
		frappe.qb.from_(packed_item)
		.join(order_item)
		.on(order_item.name == packed_item.parent_detail_docname)
		.select(
			packed_item.name,
			packed_item.parent_detail_docname,
			packed_item.parent_item,
			packed_item.item_code,
			packed_item.warehouse,
			packed_item.reserve_stock,
			packed_item.qty,
			packed_item.picked_qty,
			packed_item.sales_order_packed_item,
			order_item.stock_qty.as_("order_stock_qty"),
		)
		.where((packed_item.parenttype == doctype) & packed_item.parent_detail_docname.isin(list(order_rows)))
		.orderby(packed_item.idx)
		.run(as_dict=True)
	)

	order_packed_items = {}
	for row in rows:
		row.qty_per_unit = flt(row.qty) / flt(row.order_stock_qty) if flt(row.order_stock_qty) else 0
		order_packed_items.setdefault(row.parent_detail_docname, []).append(row)

	return order_packed_items


def pop_order_packed_item(so_packed_items, parent_item, item_code):
	"""Take the order's packed row of a component; a component repeated in the bundle takes the next one."""
	for idx, row in enumerate(so_packed_items):
		if row.parent_item == parent_item and row.item_code == item_code:
			return so_packed_items.pop(idx)


def get_component_order_rows(doc, parent_item, components, so_packed_items) -> list[tuple]:
	"""Each component of a bundle row with the order's packed row it packs.

	A return packs every delivered row of a component, e.g. one per warehouse it was delivered from."""
	if not doc.get("is_return"):
		return [
			(component, pop_order_packed_item(so_packed_items, parent_item, component.item_code))
			for component in components
		]

	# rows delivered from several warehouses share the Sales Order packed row of their occurrence
	delivered_rows = {}
	for row in so_packed_items:
		delivered_rows.setdefault(row.sales_order_packed_item or row.name, []).append(row)

	first_rows = [rows[0] for rows in delivered_rows.values()]
	component_rows = []
	for component in components:
		first_row = pop_order_packed_item(first_rows, parent_item, component.item_code)
		rows = delivered_rows[first_row.sales_order_packed_item or first_row.name] if first_row else [None]
		component_rows.extend((component, row) for row in rows)

	return component_rows


def get_order_packed_item_pairs(doc) -> list[tuple]:
	"""Pair each packed row of a document made from a Sales Order with the order's packed row it delivers."""
	order_packed_items = get_order_packed_items(doc)
	link_field = get_packed_item_link_field(doc)
	pairs = []
	for item in doc.get("items"):
		so_packed_items = list(order_packed_items.get(get_order_row(doc, item), []))
		so_packed_items_by_name = {row.name: row for row in so_packed_items}
		for packed_item in doc.get("packed_items"):
			if packed_item.parent_detail_docname != (item.name or item.idx):
				continue

			# rows packed from several Pick List locations all deliver the order row they link to
			if so_packed_item := so_packed_items_by_name.get(
				packed_item.get(link_field)
			) or pop_order_packed_item(so_packed_items, packed_item.parent_item, packed_item.item_code):
				pairs.append((packed_item, so_packed_item))

	return pairs


def get_pick_list_locations(doc, main_item_row, packing_item, item_data, so_packed_item, packed_items_table):
	"""Pick List rows to pack a component from, each with its ``pack_qty``."""
	if not main_item_row.get("against_pick_list"):
		return []

	filters = {
		"item_code": packing_item.item_code,
		"sales_order_item": main_item_row.get("so_detail"),
		"parent": main_item_row.against_pick_list,
	}
	# a component repeated on the bundle has a pick list row per packed row
	if so_packed_item:
		filters["product_bundle_item"] = so_packed_item.name

	pl_rows = frappe.get_all(
		"Pick List Item",
		filters,
		["name", "item_code", "warehouse", "batch_no", "serial_no", "picked_qty", "delivered_qty"],
		order_by="qty desc",
	)
	if not pl_rows:
		return []

	# a re-save keeps packing from the rows it packed from before
	key = get_packed_item_key(
		doc,
		main_item_row,
		packing_item.item_code,
		packed_items_table,
		get_linked_packed_item(doc, so_packed_item),
	)
	stale_rows = packed_items_table.get(key, [])
	pl_rows.sort(key=lambda row: not any(is_packed_from(stale_row, row) for stale_row in stale_rows))
	qty = get_packed_qty(main_item_row, packing_item, item_data, so_packed_item)
	return allocate_picked_qty(pl_rows, qty)


def allocate_picked_qty(pl_rows, qty):
	"""Pick List rows that pack ``qty``, each up to its undelivered picked qty."""
	precision = frappe.get_precision("Pick List Item", "delivered_qty")
	return allocate_qty(pl_rows, qty, lambda row: flt(row.picked_qty - row.delivered_qty, precision))


def allocate_qty(rows, qty, get_available_qty):
	"""Rows that take ``qty`` as their ``pack_qty``, each up to its available qty; the rest goes on the last one."""
	qty_precision = frappe.get_precision("Packed Item", "qty")
	locations = []
	for row in rows:
		row.pack_qty = min(get_available_qty(row), qty)
		if row.pack_qty > 0:
			locations.append(row)
			qty = flt(qty - row.pack_qty, qty_precision)

	if not locations:
		rows[0].pack_qty = 0
		locations = rows[:1]

	locations[-1].pack_qty += qty
	return locations


def get_returned_packed_qty(order_packed_items) -> dict:
	"""Qty returned so far against each of the given packed rows, by row."""
	names = [row.name for rows in order_packed_items.values() for row in rows]
	if not names:
		return {}

	packed_item = frappe.qb.DocType("Packed Item")
	return dict(
		frappe.qb.from_(packed_item)
		.select(packed_item.return_against_packed_item, Abs(Sum(packed_item.qty)))
		.where(packed_item.return_against_packed_item.isin(names) & (packed_item.docstatus == 1))
		.groupby(packed_item.return_against_packed_item)
		.run()
	)


def get_return_qty(doc, item_row, component_rows, returned_packed_qty) -> dict:
	"""Qty a return row takes back on each packed row of a component delivered as several rows,
	each up to what is left to return on it; ``returned_packed_qty`` takes what this row takes back."""
	if not doc.get("is_return"):
		return {}

	# rows split from one component share it; a component repeated on the bundle is its own
	delivered_rows = {}
	for component, so_packed_item in component_rows:
		if so_packed_item:
			delivered_rows.setdefault(id(component), []).append(so_packed_item)

	precision = frappe.get_precision("Packed Item", "qty")
	return_qty = {}
	for rows in delivered_rows.values():
		if len(rows) < 2:
			continue

		qty = flt(-sum(row.qty_per_unit for row in rows) * flt(item_row.stock_qty), precision)
		locations = allocate_qty(
			rows, qty, lambda row: flt(row.qty - flt(returned_packed_qty.get(row.name)), precision)
		)
		return_qty.update({row.name: 0 for row in rows})
		for row in locations:
			return_qty[row.name] = -flt(row.pack_qty, precision)
			# another return row of the same bundle row takes back what is left after this one
			returned_packed_qty[row.name] = flt(returned_packed_qty.get(row.name)) + row.pack_qty

	return return_qty


def update_packed_item_with_pick_list_info(main_item_row, pi_row, location):
	# serial nos kept from another location are not in this one
	if not is_packed_from(pi_row, location):
		pi_row.serial_no = None

	pi_row.qty = flt(location.pack_qty, pi_row.precision("qty"))
	pi_row.warehouse = location.warehouse
	pi_row.batch_no = location.batch_no
	pi_row.serial_no = get_packed_serial_nos(main_item_row, pi_row, location)


def get_packed_serial_nos(main_item_row, pi_row, pl_row):
	"""Serial nos kept on the packed row, topped up from the pick list row, up to the packed qty."""
	from erpnext.stock.doctype.pick_list.pick_list import get_pending_serial_nos
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	serial_nos = get_serial_nos(pi_row.serial_no)
	qty = cint(pi_row.qty)
	if len(serial_nos) < qty and pl_row.serial_no:
		delivered = (
			get_delivered_component_serial_nos(main_item_row, pl_row) if pl_row.delivered_qty else set()
		)
		kept = {number.lower() for number in serial_nos}
		pending = get_serial_nos(get_pending_serial_nos(pl_row, {pl_row.name: delivered}))
		serial_nos += [number for number in pending if number.lower() not in kept]

	return "\n".join(serial_nos[:qty])


def get_delivered_component_serial_nos(main_item_row, pl_row):
	"""Lower-cased serial nos that submitted deliveries of the pick list took from a component location."""
	from erpnext.stock.doctype.pick_list.pick_list import get_delivered_bundle_component_qty

	so_detail = main_item_row.get("so_detail")
	delivered_serial_nos = get_delivered_bundle_component_qty(main_item_row.against_pick_list, {so_detail})[1]
	return delivered_serial_nos[(so_detail, pl_row.item_code, pl_row.warehouse, pl_row.batch_no or "")]


def update_packed_item_price_data(pi_row, item_data, doc):
	"Set price as per price list or from the Item master."
	if pi_row.rate:
		return

	item_doc = frappe.get_cached_doc("Item", pi_row.item_code)
	ctx = ItemDetailsCtx(pi_row.as_dict().copy())
	ctx.update(
		{
			"company": doc.get("company"),
			"price_list": doc.get("selling_price_list"),
			"currency": doc.get("currency"),
			"conversion_rate": doc.get("conversion_rate"),
		}
	)
	if not ctx.transaction_date:
		ctx.update({"transaction_date": doc.get("transaction_date")})

	rate = get_price_list_rate(ctx, item_doc).get("price_list_rate")

	pi_row.rate = rate or item_data.get("valuation_rate") or 0.0


def get_packed_item_bin_qty(item, warehouse):
	bin_data = frappe.db.get_values(
		"Bin",
		fieldname=["actual_qty", "projected_qty"],
		filters={"item_code": item, "warehouse": warehouse},
		as_dict=True,
	)

	return bin_data[0] if bin_data else {}


def update_product_bundle_rate(parent_items_price, pi_row, item_row):
	"""
	Update the price dict of Product Bundles based on the rates of the Items in the bundle.

	Structure:
	{(Bundle Item 1, ae56fgji): 150.0, (Bundle Item 2, bc78fkjo): 200.0}
	"""
	key = (pi_row.parent_item, pi_row.parent_detail_docname)
	rate = parent_items_price.get(key)
	if not rate:
		parent_items_price[key] = 0.0

	# the row's rate is per its own UOM, so divide by its qty, not its stock qty
	parent_items_price[key] += flt((pi_row.rate * pi_row.qty) / item_row.qty)


def set_product_bundle_rate_amount(doc, parent_items_price):
	"Set cumulative rate and amount in bundle item."
	rate_updated = False
	for item in doc.get("items"):
		bundle_rate = parent_items_price.get((item.item_code, item.name))
		if bundle_rate and bundle_rate != item.rate:
			item.rate = bundle_rate
			item.amount = flt(bundle_rate * item.qty)
			item.margin_rate_or_amount = 0
			item.discount_percentage = 0
			item.discount_amount = 0
			rate_updated = True
	if rate_updated:
		doc.calculate_taxes_and_totals()
		doc.set_total_in_words()


def on_doctype_update():
	frappe.db.add_index("Packed Item", ["item_code", "warehouse"])


@frappe.whitelist()
def get_items_from_product_bundle(row):
	row, items = ItemDetailsCtx(json.loads(row)), []

	bundled_items = get_product_bundle_items(row["item_code"])
	for item in bundled_items:
		row.update(
			{
				"item_code": item.item_code,
				# convert the component's bundle-row UOM to stock qty, as packing does
				"qty": flt(row["quantity"]) * flt(item.qty) * get_component_conversion_factor(item, None),
				"conversion_rate": 1,
				"currency": frappe.defaults.get_defaults().currency,
			}
		)
		items.append(get_item_details(row))

	return items


def get_delivered_qty_of_packed_items(packed_items: list[str]) -> dict[str, float]:
	"""Delivered qty per Sales Order Packed Item, net of returns.
	Rows made before ``sales_order_packed_item`` existed are matched by bundle row and component."""
	bundle_rows = frappe.get_all(
		"Packed Item", filters={"name": ("in", packed_items)}, pluck="parent_detail_docname", distinct=True
	)
	if not bundle_rows:
		return dict.fromkeys(packed_items, 0.0)

	bundle_packed_items = frappe.get_all(
		"Packed Item",
		filters={"parenttype": "Sales Order", "parent_detail_docname": ("in", bundle_rows)},
		fields=["name", "item_code", "parent_detail_docname"],
		order_by="idx",
	)
	delivered_qty = _get_delivered_qty(bundle_rows, bundle_packed_items)
	precision = frappe.get_precision("Packed Item", "qty")
	return {name: flt(delivered_qty.get(name), precision) for name in packed_items}


def _get_delivered_qty(bundle_rows: list[str], so_packed_items: list) -> dict[str, float]:
	so_packed_items_of_component = {}
	for d in so_packed_items:
		so_packed_items_of_component.setdefault((d.parent_detail_docname, d.item_code), []).append(d.name)

	delivered_qty = defaultdict(float)
	for doctype in ("Delivery Note", "Sales Invoice"):
		delivered_against = {}
		component_position = defaultdict(int)
		for row in sorted(_delivered_packed_rows(doctype, bundle_rows), key=lambda d: d.is_return):
			if row.is_return and row.return_against_packed_item:
				so_packed_item = delivered_against.get(row.return_against_packed_item)
			elif row.sales_order_packed_item:
				so_packed_item = row.sales_order_packed_item
			else:
				names = so_packed_items_of_component.get((row.so_detail, row.item_code))
				position = component_position[(row.parent_detail_docname, row.item_code)]
				component_position[(row.parent_detail_docname, row.item_code)] += 1
				so_packed_item = names[min(position, len(names) - 1)] if names else None

			if not so_packed_item:
				continue

			delivered_against[row.name] = so_packed_item
			delivered_qty[so_packed_item] += -abs(flt(row.qty)) if row.is_return else flt(row.qty)

	return delivered_qty


def _delivered_packed_rows(doctype, bundle_rows):
	packed_item = frappe.qb.DocType("Packed Item")
	item = frappe.qb.DocType(f"{doctype} Item")
	parent = frappe.qb.DocType(doctype)
	query = (
		frappe.qb.from_(item)
		.join(packed_item)
		.on(packed_item.parent_detail_docname == item.name)
		.join(parent)
		.on(parent.name == item.parent)
		.select(
			packed_item.name,
			packed_item.item_code,
			packed_item.qty,
			packed_item.parent_detail_docname,
			packed_item.sales_order_packed_item,
			packed_item.return_against_packed_item,
			item.so_detail,
			parent.is_return,
		)
		.where(
			item.so_detail.isin(bundle_rows) & (packed_item.parenttype == doctype) & (parent.docstatus == 1)
		)
		.orderby(packed_item.idx)
	)
	if doctype == "Sales Invoice":
		query = query.where(parent.update_stock == 1)
	return query.run(as_dict=True)
