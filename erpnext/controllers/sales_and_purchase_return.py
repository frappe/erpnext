# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
from collections import defaultdict
from math import floor

import frappe
from frappe import _, bold
from frappe.model.meta import get_field_precision
from frappe.query_builder import Case, DocType
from frappe.query_builder.functions import Abs, IfNull, NullIf, Sum
from frappe.utils import cint, flt, fmt_money, format_datetime, get_datetime, get_link_to_form

import erpnext
from erpnext.stock.serial_batch_bundle import get_batches_from_bundle
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.utils import _get_incoming_rate, get_combine_datetime, get_valuation_method, getdate
from erpnext.stock.valuation import round_rate


class StockOverReturnError(frappe.ValidationError):
	pass


# return rows of these doctypes refer to the original row through `<doctype>_item`
ROW_REFERENCE_DOCTYPES = (
	"Purchase Receipt",
	"Purchase Invoice",
	"Sales Invoice",
	"POS Invoice",
	"Subcontracting Receipt",
)

# return rows of these doctypes can take qty back out of the rejected warehouse
REJECTED_WAREHOUSE_RETURN_DOCTYPES = ("Purchase Receipt", "Subcontracting Receipt")


def validate_return(doc):
	if not doc.meta.get_field("is_return") or not doc.is_return:
		return

	if doc.return_against:
		validate_return_against(doc)

		validate_returned_items(doc)
		validate_return_warehouse_stock(doc)


def validate_return_warehouse_stock(doc):
	"""Refuse a purchase return from a warehouse the receipt row did not stock
	unless that warehouse holds the returned qty at the receipt rate."""
	if doc.docstatus != 1 or doc.doctype not in ("Purchase Receipt", "Purchase Invoice"):
		return

	if doc.doctype == "Purchase Invoice" and not doc.update_stock:
		return

	moved_rows = get_moved_rows(doc)
	qty_left = {}
	for row in get_rows_taking_moved_stock(doc, moved_rows):
		rate = round_rate(
			get_rate_for_return(doc.doctype, doc.name, row.item_code, doc.return_against, item_row=row)
		)
		key = (row.item_code, row.warehouse, rate)
		if key not in qty_left:
			qty_left[key] = get_qty_held_at_rate(doc, row, rate)

		# stock_qty and the factor reset to 1 for the stock UOM come later in validate
		conversion_factor = 1 if row.uom == row.stock_uom else flt(row.conversion_factor) or 1
		qty_left[key] -= abs(flt(flt(row.qty) * conversion_factor, row.precision("stock_qty")))
		if row.idx in moved_rows and flt(qty_left[key], row.precision("stock_qty")) < 0:
			frappe.throw(
				_(
					"Row #{0}: {1} does not hold enough of item {2} at the rate of {3}, at which {4} received it. Move the goods back to {5} and return them from there."
				).format(
					row.idx,
					bold(row.warehouse),
					bold(row.item_code),
					bold(fmt_money(rate, currency=erpnext.get_company_currency(doc.company))),
					get_link_to_form(doc.doctype, doc.return_against),
					bold(moved_rows[row.idx][0]),
				),
				title=_("Return Warehouse"),
			)


def get_moved_rows(doc) -> dict:
	"""Receipt warehouses of each return row, by idx, that takes FIFO or LIFO stock from another warehouse."""
	receipt_rows = frappe.get_all(
		f"{doc.doctype} Item",
		filters={"parent": doc.return_against},
		fields=["name", "item_code", "warehouse", "rejected_warehouse", "quarantined_from_warehouse"],
		limit_page_length=0,
	)
	moved_rows = {}
	for row in doc.items:
		if receipt_warehouses := get_receipt_warehouses_if_moved(doc, row, receipt_rows):
			moved_rows[row.idx] = receipt_warehouses

	return moved_rows


def get_rows_taking_moved_stock(doc, moved_rows) -> list:
	"""Return rows that take stock of a moved row's item and warehouse, moved rows last."""
	moved_stock = {(row.item_code, row.warehouse) for row in doc.items if row.idx in moved_rows}
	rows = [row for row in doc.items if flt(row.qty) < 0 and (row.item_code, row.warehouse) in moved_stock]
	# a row returned from its receipt warehouse takes the receipt lot first
	return sorted(rows, key=lambda row: row.idx in moved_rows)


def get_receipt_warehouses_if_moved(doc, row, receipt_rows) -> list:
	"""Warehouses of the receipt row, if the return row takes FIFO or LIFO stock from another one."""
	if flt(row.qty) >= 0 or not (row.item_code and row.warehouse):
		return []

	# serial and batch items go back at their own rate
	item = frappe.get_cached_value(
		"Item", row.item_code, ["is_stock_item", "has_serial_no", "has_batch_no"], as_dict=True
	)
	if (
		not item.is_stock_item
		or item.has_serial_no
		or item.has_batch_no
		or get_valuation_method(row.item_code, doc.company) not in ("FIFO", "LIFO")
	):
		return []

	# a row added by hand has no reference and goes back against any receipt row of its item
	reference = row.get(get_return_against_item_fields(doc.doctype))
	receipt_warehouses = [
		warehouse
		for receipt_row in receipt_rows
		if receipt_row.name == reference or (not reference and receipt_row.item_code == row.item_code)
		# a row routed into quarantine was received into the warehouse it was quarantined from
		for warehouse in (
			receipt_row.warehouse,
			receipt_row.rejected_warehouse,
			receipt_row.quarantined_from_warehouse,
		)
		if warehouse
	]
	if not receipt_warehouses or row.warehouse in receipt_warehouses:
		return []

	return receipt_warehouses


def get_qty_held_at_rate(doc, row, rate) -> float:
	"""Qty in the row's warehouse queue at the given rate, matched as the ledger matches a purchase return."""
	from erpnext.stock.stock_ledger import get_previous_sle

	previous_sle = get_previous_sle(
		{
			"item_code": row.item_code,
			"warehouse": row.warehouse,
			"posting_datetime": get_combine_datetime(doc.posting_date, doc.posting_time),
		}
	)
	queue = json.loads(previous_sle.get("stock_queue") or "[]")
	return sum(flt(qty) for qty, bin_rate in queue if round_rate(bin_rate) == rate)


def validate_return_against(doc):
	if not frappe.db.exists(doc.doctype, doc.return_against):
		frappe.throw(
			_("Invalid {0}: {1}").format(doc.meta.get_translated_label("return_against"), doc.return_against)
		)
	else:
		ref_doc = frappe.get_doc(doc.doctype, doc.return_against)

		party_type = "customer" if doc.doctype in ("Sales Invoice", "Delivery Note") else "supplier"

		if ref_doc.get(party_type) != doc.get(party_type):
			frappe.throw(
				_("The {0} {1} does not match with the {0} {2} in the {3} {4}").format(
					doc.meta.get_translated_label(party_type),
					bold(doc.get(party_type)),
					bold(ref_doc.get(party_type)),
					ref_doc.doctype,
					ref_doc.name,
				),
				title=_("Party Mismatch"),
			)

		if (
			ref_doc.company == doc.company
			and ref_doc.get(party_type) == doc.get(party_type)
			and ref_doc.docstatus.is_submitted()
		):
			# validate posting date time
			return_posting_datetime = "{} {}".format(doc.posting_date, doc.get("posting_time") or "00:00:00")
			ref_posting_datetime = "{} {}".format(
				ref_doc.posting_date,
				ref_doc.get("posting_time") or "00:00:00",
			)

			if get_datetime(return_posting_datetime) < get_datetime(ref_posting_datetime):
				frappe.throw(
					_("Posting timestamp must be after {0}").format(format_datetime(ref_posting_datetime))
				)

			if doc.get("currency") != ref_doc.get("currency"):
				frappe.throw(
					_("Currency must be same as {0} {1} ({2})").format(
						doc.doctype, doc.return_against, ref_doc.currency
					)
				)

			# validate same exchange rate
			if doc.get("conversion_rate") != ref_doc.get("conversion_rate"):
				frappe.throw(
					_("Exchange Rate must be same as {0} {1} ({2})").format(
						doc.doctype, doc.return_against, ref_doc.conversion_rate
					)
				)

			# validate update stock
			if doc.doctype == "Sales Invoice" and doc.update_stock and not ref_doc.update_stock:
				frappe.throw(
					_("'Update Stock' cannot be checked because items are not delivered via {0}").format(
						doc.return_against
					)
				)


def validate_returned_items(doc):
	valid_items = frappe._dict()

	select_fields = ["item_code", "qty", "rate", "parenttype", "conversion_factor", "name"]
	if doc.doctype != "Purchase Invoice":
		select_fields += ["serial_no", "batch_no"]

	if doc.doctype in ["Purchase Invoice", "Purchase Receipt", "Subcontracting Receipt"]:
		select_fields += ["rejected_qty", "received_qty"]

	for d in frappe.get_all(
		f"{doc.doctype} Item",
		filters={"parent": doc.return_against},
		fields=select_fields,
		limit_page_length=0,  # all item rows of the reference document are needed (no default 20 cap)
	):
		d.stock_qty = flt(d.qty) * flt(d.conversion_factor or 1)
		valid_items = get_ref_item_dict(valid_items, d)
		if doc.doctype == "Delivery Note":
			valid_items = get_ref_item_dict(valid_items, frappe._dict(d, name=None))

	if doc.doctype in ("Delivery Note", "Sales Invoice"):
		for d in frappe.get_all(
			"Packed Item",
			filters={"parent": doc.return_against},
			fields=["item_code", "qty", "serial_no", "batch_no"],
			limit_page_length=0,  # all packed-item rows are needed (no default 20 cap)
		):
			valid_items = get_ref_item_dict(valid_items, frappe._dict(d, stock_qty=d.qty))

	already_returned_items = get_already_returned_items(doc)

	# ( not mandatory when it is Purchase Invoice or a Sales Invoice without Update Stock )
	warehouse_mandatory = not (
		(doc.doctype == "Purchase Invoice" or doc.doctype == "Sales Invoice") and not doc.update_stock
	)

	items_returned = False
	for d in doc.get("items"):
		key = d.item_code
		raise_exception = False
		if doc.doctype in ROW_REFERENCE_DOCTYPES:
			field = frappe.scrub(doc.doctype) + "_item"
			if d.get(field):
				key = (d.item_code, d.get(field))
				raise_exception = True
		elif doc.doctype == "Delivery Note":
			key = (d.item_code, d.dn_detail) if d.get("dn_detail") else d.item_code
			raise_exception = True

		if d.item_code and (flt(d.qty) <= 0 or flt(d.get("received_qty")) <= 0):
			if key not in valid_items:
				frappe.msgprint(
					_("Row # {0}: Returned Item {1} does not exist in {2} {3}").format(
						d.idx, d.item_code, doc.doctype, doc.return_against
					),
					raise_exception=raise_exception,
				)
			else:
				ref = valid_items.get(key, frappe._dict())
				validate_quantity(doc, key, d, ref, valid_items, already_returned_items)
				if doc.doctype == "Delivery Note":
					validate_delivery_note_item_qty(doc, key, d, valid_items, already_returned_items)
				add_returned_row(doc, key, d, already_returned_items)

				# the return row may be in another UOM than the original
				rate_precision = d.precision("rate")
				if (
					ref.stock_uom_rate
					and flt(d.rate, rate_precision)
					> flt(ref.stock_uom_rate * flt(d.conversion_factor or 1), rate_precision)
					and doc.doctype in ("Delivery Note", "Sales Invoice")
					and get_valuation_method(d.item_code, doc.company) != "Moving Average"
				):
					frappe.throw(
						_("Row # {0}: Rate cannot be greater than the rate used in {1} {2}").format(
							d.idx, doc.doctype, doc.return_against
						)
					)

				if (
					warehouse_mandatory
					and not d.get("warehouse")
					and frappe.db.get_value("Item", d.item_code, "is_stock_item")
				):
					frappe.throw(_("Warehouse is mandatory"))

			if doc.doctype in (
				"Purchase Invoice",
				"Purchase Receipt",
				"Subcontracting Receipt",
				"Sales Invoice",
				"Delivery Note",
				"POS Invoice",
			):
				if flt(d.qty) < 0 or flt(d.get("received_qty")) < 0 or flt(d.get("rejected_qty")) < 0:
					items_returned = True
			else:
				items_returned = True

		elif d.item_name:
			if doc.doctype in ("Purchase Invoice", "Purchase Receipt", "Subcontracting Receipt"):
				# No item_code here means no linked Item, so there's no accepted/rejected
				# split to speak of - received_qty isn't a meaningful independent signal.
				# Only a negative qty (i.e. a real negative billing amount) counts.
				if flt(d.qty) < 0:
					items_returned = True
			else:
				items_returned = True

	if not items_returned:
		frappe.throw(_("At least one item should be entered with negative quantity in return document"))

	if doc.doctype == "Delivery Note":
		validate_returned_bundle_components(doc, valid_items, already_returned_items)


def validate_returned_bundle_components(doc, valid_items, already_returned_items):
	"""Hold the components of returned bundles to what is left of each delivered component."""
	from erpnext.stock.doctype.packed_item.packed_item import (
		get_bundle_version_for_row,
		get_component_order_rows,
		get_component_stock_qty_per_unit,
		get_order_packed_items,
		get_order_row,
		get_product_bundle_items_by_name,
	)

	returned_rows = [row for row in doc.get("items") if row.item_code and flt(row.qty) < 0]
	bundle_items = set(
		frappe.get_all(
			"Product Bundle",
			filters={"new_item_code": ["in", {row.item_code for row in returned_rows}], "docstatus": 1},
			pluck="new_item_code",
		)
	)
	order_packed_items = get_order_packed_items(doc)
	bundles, components = {}, {}
	for row in returned_rows:
		if row.item_code not in bundle_items:
			continue

		bundle_key = (row.item_code, row.get("product_bundle"))
		if bundle_key not in bundles:
			bundles[bundle_key] = get_bundle_version_for_row(row, doc)
		bundle = bundles[bundle_key]
		if not bundle:
			continue

		if bundle not in components:
			components[bundle] = get_product_bundle_items_by_name(bundle)

		bundle_stock_qty = get_stored_stock_qty(row)
		so_packed_items = list(order_packed_items.get(get_order_row(doc, row), []))
		for component, so_packed_item in get_component_order_rows(
			doc, row.item_code, components[bundle], so_packed_items
		):
			ref = valid_items.get(component.item_code)
			if not ref:
				continue

			returned = already_returned_items.setdefault(
				component.item_code, frappe._dict(qty=0, stock_qty=0)
			)
			remaining = flt(ref.stock_qty) - flt(returned.stock_qty)
			component_stock_qty = get_component_stock_qty_per_unit(component, None, so_packed_item)
			returned.stock_qty = flt(returned.stock_qty) + bundle_stock_qty * component_stock_qty
			if flt(returned.stock_qty, row.precision("stock_qty")) > flt(
				ref.stock_qty, row.precision("stock_qty")
			):
				frappe.throw(
					_(
						"Row # {0}: Cannot return {1}, only {2} {3} of its component {4} is left to return"
					).format(
						row.idx,
						frappe.bold(row.item_code),
						flt(remaining, row.precision("stock_qty")),
						frappe.get_cached_value("Item", component.item_code, "stock_uom"),
						frappe.bold(component.item_code),
					),
					StockOverReturnError,
				)


def validate_quantity(doc, key, args, ref, valid_items, already_returned_items):
	# stock qty, so that a return in another UOM is held to what was billed or moved
	fields = ["stock_qty"]

	tracks_accepted_rejected_split = doc.doctype in (
		"Purchase Receipt",
		"Subcontracting Receipt",
	) or (doc.doctype == "Purchase Invoice" and doc.update_stock)

	if tracks_accepted_rejected_split:
		if not args.get("return_qty_from_rejected_warehouse"):
			fields.extend(["received_qty", "rejected_qty"])
		else:
			fields.extend(["received_qty"])

	already_returned_data = already_returned_items.get(key) or {}
	returns_nothing = not (flt(args.get("qty")) or flt(args.get("rejected_qty")))

	# an invoice without Update Stock bills in the row's UOM, so its qty is checked in that UOM
	bills_in_row_uom = doc.doctype in ("Purchase Invoice", "Sales Invoice") and not doc.update_stock
	uom_factor = get_return_check_uom_factor(doc, key, args, bills_in_row_uom)

	company_currency = erpnext.get_company_currency(doc.company)
	field_precision = get_field_precision(
		frappe.get_meta(doc.doctype + " Item").get_field(
			"stock_qty" if doc.get("update_stock") and uom_factor == 1 else "qty"
		),
		currency=company_currency,
	)

	for column in fields:
		returned_column = column
		if (
			args.get("return_qty_from_rejected_warehouse")
			and doc.doctype in REJECTED_WAREHOUSE_RETURN_DOCTYPES
		):
			returned_column = "rejected_qty"

		returned_qty = flt(already_returned_data.get(returned_column, 0))

		if column == "stock_qty" and not args.get("return_qty_from_rejected_warehouse"):
			reference_qty = ref.get(column)
			current_stock_qty = flt(args.get("qty")) * flt(args.get("conversion_factor") or 1)
			if current_stock_qty < 0:
				current_stock_qty = -get_counted_stock_qty(doc, args)
		elif args.get("return_qty_from_rejected_warehouse"):
			reference_qty = ref.get("rejected_qty") * ref.get("conversion_factor", 1.0)
			current_stock_qty = (
				args.get(column) * args.get("conversion_factor", 1.0)
				if column != "stock_qty"
				else flt(args.get("qty")) * flt(args.get("conversion_factor") or 1)
			)
		else:
			reference_qty = ref.get(column) * ref.get("conversion_factor", 1.0)
			current_stock_qty = flt(args.get(column)) * args.get("conversion_factor", 1.0)

		reference_qty, returned_qty, current_stock_qty = (
			flt(qty) / uom_factor for qty in (reference_qty, returned_qty, current_stock_qty)
		)
		# billed qty converted to the row's UOM is rounded down, so a return never exceeds it
		billed_qty = (
			round_down(reference_qty, field_precision)
			if bills_in_row_uom
			else flt(reference_qty, field_precision)
		)
		max_returnable_qty = flt(billed_qty - returned_qty, field_precision)
		label = column.replace("_", " ").title()

		if reference_qty or flt(current_stock_qty):
			if flt(current_stock_qty) > 0:
				frappe.throw(_("{0} must be negative in return document").format(label))
			elif flt(returned_qty, field_precision) >= billed_qty and returns_nothing:
				frappe.throw(
					_("Item {0} has already been returned").format(args.item_code), StockOverReturnError
				)
			elif flt(returned_qty + abs(flt(current_stock_qty)), field_precision) > billed_qty:
				frappe.throw(
					_("Row # {0}: Cannot return more than {1} for Item {2}").format(
						args.idx, max_returnable_qty, args.item_code
					),
					StockOverReturnError,
				)


def get_return_check_uom_factor(doc, key, row, bills_in_row_uom) -> float:
	"""Factor from stock UOM to the UOM a return row's qty is checked in."""
	conversion_factor = flt(row.get("conversion_factor")) or 1
	if bills_in_row_uom:
		return conversion_factor

	# a Delivery Note's item total counts unlinked rows at their stored stock qty, which may be rounded
	if doc.doctype == "Delivery Note" and key == row.item_code:
		return 1

	# the finer of the row and stock UOMs, so that neither precision rounds a return away
	return min(conversion_factor, 1)


def round_down(value: float, precision: int) -> float:
	"""Round down to the precision, ignoring float noise so that 9.9999999 stays 10."""
	factor = 10 ** cint(precision)
	return floor(flt(flt(value) * factor, 6)) / factor


def validate_delivery_note_item_qty(doc, key, row, valid_items, already_returned_items):
	"""Hold all returns of an item, with or without dn_detail, to its total delivered qty."""
	if key != row.item_code:
		ref = valid_items[row.item_code]
		validate_quantity(doc, row.item_code, row, ref, valid_items, already_returned_items)
		add_returned_row(doc, row.item_code, row, already_returned_items)


def add_returned_row(doc, key, row, already_returned_items):
	"""Count a validated row so that the next rows of the same return see it."""
	conversion_factor = flt(row.conversion_factor or 1)
	stock_qty = get_counted_stock_qty(doc, row)
	rejected_qty = abs(flt(row.get("rejected_qty"))) * conversion_factor
	if doc.doctype in REJECTED_WAREHOUSE_RETURN_DOCTYPES and row.get("return_qty_from_rejected_warehouse"):
		rejected_qty += stock_qty
		stock_qty = 0

	returned = already_returned_items.setdefault(key, frappe._dict())
	returned.qty = flt(returned.qty) + abs(flt(row.qty))
	returned.stock_qty = flt(returned.stock_qty) + stock_qty
	returned.received_qty = flt(returned.received_qty) + abs(flt(row.get("received_qty"))) * conversion_factor
	returned.rejected_qty = flt(returned.rejected_qty) + rejected_qty


def get_counted_stock_qty(doc, row):
	"""Stock qty a return row counts at. A Delivery Note row without dn_detail counts at the stock qty
	it stores, as no delivered row caps what it posts."""
	if doc.doctype == "Delivery Note" and not row.get("dn_detail"):
		return get_stored_stock_qty(row)
	return get_returned_stock_qty(row)


def get_returned_stock_qty(row):
	"""Stock qty of a return row as qty * conversion factor. Returns add it up unrounded, as each row rounds
	its stock qty on its own."""
	return abs(flt(row.qty) * flt(row.conversion_factor or 1))


def get_stored_stock_qty(row):
	"""Stock qty of a sales return row as it stores it, rounded when the row rounds its stock qty."""
	stock_qty = get_returned_stock_qty(row)
	if frappe.get_single_value("Stock Settings", "allow_to_edit_stock_uom_qty_for_sales"):
		stock_qty = flt(stock_qty, row.precision("stock_qty"))
	return stock_qty


def get_ref_item_dict(valid_items, ref_item_row):
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	key = ref_item_row.item_code
	if ref_item_row.get("name"):
		key = (ref_item_row.item_code, ref_item_row.name)

	valid_items.setdefault(
		key,
		frappe._dict(
			{
				"qty": 0,
				"stock_uom_rate": 0,
				"stock_qty": 0,
				"rejected_qty": 0,
				"received_qty": 0,
				"serial_no": [],
				"conversion_factor": ref_item_row.get("conversion_factor", 1),
				"batch_no": [],
			}
		),
	)
	item_dict = valid_items[key]
	item_dict["qty"] += ref_item_row.qty
	item_dict["stock_qty"] += ref_item_row.get("stock_qty", 0)
	stock_uom_rate = flt(ref_item_row.get("rate")) / flt(ref_item_row.get("conversion_factor") or 1)
	item_dict["stock_uom_rate"] = max(item_dict["stock_uom_rate"], stock_uom_rate)

	if ref_item_row.parenttype in ["Purchase Invoice", "Purchase Receipt", "Subcontracting Receipt"]:
		item_dict["received_qty"] += ref_item_row.received_qty
		item_dict["rejected_qty"] += ref_item_row.rejected_qty

	if ref_item_row.get("serial_no"):
		item_dict["serial_no"] += get_serial_nos(ref_item_row.serial_no)

	if ref_item_row.get("batch_no"):
		item_dict["batch_no"].append(ref_item_row.batch_no)

	return valid_items


def get_return_reference_field(doctype: str) -> str:
	"""Field through which a return row of the doctype refers to its original row."""
	return frappe.scrub(doctype) + "_item" if doctype in ROW_REFERENCE_DOCTYPES else "dn_detail"


def get_already_returned_items(doc):
	child = DocType(f"{doc.doctype} Item")
	par = DocType(doc.doctype)

	field = get_return_reference_field(doc.doctype)

	stock_qty = Abs(child.qty) * child.conversion_factor
	if doc.doctype == "Delivery Note":
		# as in add_returned_row, a row without dn_detail counts at its stored stock qty
		stock_qty = Case().when(IfNull(child.dn_detail, "") == "", Abs(child.stock_qty)).else_(stock_qty)

	rejected_qty = Abs(child.rejected_qty) * child.conversion_factor
	if doc.doctype in REJECTED_WAREHOUSE_RETURN_DOCTYPES:
		from_rejected_warehouse = child.return_qty_from_rejected_warehouse == 1
		rejected_qty += Case().when(from_rejected_warehouse, stock_qty).else_(0)
		stock_qty = Case().when(from_rejected_warehouse, 0).else_(stock_qty)

	query = (
		frappe.qb.from_(child)
		.inner_join(par)
		.on(child.parent == par.name)
		.select(
			child.item_code,
			Sum(Abs(child.qty)).as_("qty"),
			Sum(stock_qty).as_("stock_qty"),
			child[field],
		)
		.where((par.docstatus == 1) & (par.is_return == 1) & (par.return_against == doc.return_against))
		.groupby(child.item_code, child[field])
	)
	if doc.doctype in ["Purchase Invoice", "Purchase Receipt", "Subcontracting Receipt"]:
		query = query.select(
			Sum(rejected_qty).as_("rejected_qty"),
			Sum(Abs(child.received_qty) * child.conversion_factor).as_("received_qty"),
		)

	data = query.run(as_dict=1)

	items = {}
	if doc.doctype == "Delivery Note":
		for d in data + get_returned_packed_items(doc.return_against):
			item_total = items.setdefault(d.item_code, frappe._dict(qty=0, stock_qty=0))
			item_total.qty += flt(d.qty)
			item_total.stock_qty += flt(d.stock_qty)

	for d in data:
		items.setdefault(
			(d.item_code, d.get(field)),
			frappe._dict(
				{
					"qty": d.get("qty"),
					"stock_qty": d.get("stock_qty"),
					"received_qty": d.get("received_qty"),
					"rejected_qty": d.get("rejected_qty"),
				}
			),
		)

	return items


def get_returned_packed_items(delivery_note: str) -> list[dict]:
	packed_item = DocType("Packed Item")
	parent = DocType("Delivery Note")
	return (
		frappe.qb.from_(packed_item)
		.inner_join(parent)
		.on(packed_item.parent == parent.name)
		.select(
			packed_item.item_code,
			Sum(Abs(packed_item.qty)).as_("qty"),
			Sum(Abs(packed_item.qty)).as_("stock_qty"),
		)
		.where(
			(packed_item.parenttype == "Delivery Note")
			& (parent.docstatus == 1)
			& (parent.is_return == 1)
			& (parent.return_against == delivery_note)
		)
		.groupby(packed_item.item_code)
		.run(as_dict=True)
	)


def get_returned_qty_of_row_warehouses(returned_qty_map, source_row):
	"""Returned qty of a receipt row's warehouse and of the warehouse it was quarantined from."""
	returned = frappe._dict(qty=0, stock_qty=0, qty_in_stock_uom=0)
	for warehouse in {source_row.warehouse, source_row.get("quarantined_from_warehouse")}:
		for fieldname, qty in (returned_qty_map.get(warehouse) or {}).items():
			returned[fieldname] += qty
	return returned


def get_returned_qty_map_for_purchase_flow(return_against, supplier, row_name, doctype):
	# return map of warehouses with qty and stock qty
	# Example: {'_Test Rejected Warehouse - _TC': {'qty': 5.0, 'stock_qty': 5.0}, '_Test Warehouse - _TC': {'qty': 8.0, 'stock_qty': 8.0}}

	parent_doc = frappe.qb.DocType(doctype)
	child_doc = frappe.qb.DocType(doctype + " Item")

	query = (
		frappe.qb.from_(parent_doc)
		.inner_join(child_doc)
		.on(child_doc.parent == parent_doc.name)
		.select(
			child_doc.qty,
			child_doc.rejected_qty,
			child_doc.warehouse,
			child_doc.rejected_warehouse,
			child_doc.conversion_factor,
		)
		.where(
			(parent_doc.return_against == return_against)
			& (parent_doc.supplier == supplier)
			& (parent_doc.docstatus == 1)
			& (parent_doc.is_return == 1)
		)
	)

	if doctype != "Subcontracting Receipt":
		query = query.select(child_doc.stock_qty)

	doctype_field_map = {
		"Purchase Receipt": child_doc.purchase_receipt_item,
		"Subcontracting Receipt": child_doc.subcontracting_receipt_item,
	}

	field = doctype_field_map.get(doctype)
	if field:
		query = query.where(field == row_name)

	data = query.run(as_dict=True)

	_return_map = frappe._dict({})

	for row in data:
		for warehouse in (row.warehouse, row.rejected_warehouse):
			if warehouse and warehouse not in _return_map:
				_return_map[warehouse] = frappe._dict({"qty": 0, "stock_qty": 0, "qty_in_stock_uom": 0})

		if row.warehouse:
			qty_map = _return_map.get(row.warehouse)
			qty_map.qty += abs(flt(row.qty))
			qty_map.stock_qty += abs(flt(row.stock_qty))
			qty_map.qty_in_stock_uom += abs(flt(row.qty)) * flt(row.conversion_factor)

		if row.rejected_warehouse:
			rejected_qty_map = _return_map.get(row.rejected_warehouse)
			rejected_qty_map.qty += abs(flt(row.rejected_qty))
			rejected_qty_map.stock_qty += abs(flt(row.rejected_qty) * flt(row.conversion_factor))
			rejected_qty_map.qty_in_stock_uom += abs(flt(row.rejected_qty)) * flt(row.conversion_factor)

	return _return_map


def get_returned_qty_map_for_row(return_against, party, row_name, doctype):
	child_doctype = doctype + " Item"
	reference_field = "dn_detail" if doctype == "Delivery Note" else frappe.scrub(child_doctype)

	if doctype in ("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"):
		party_type = "supplier"
	else:
		party_type = "customer"

	def sum_in_stock_uom(column):
		table = f"`tab{child_doctype}`"
		return {
			"SUM": [{"MUL": [{"ABS": f"{table}.{column}"}, f"{table}.conversion_factor"]}],
			"as": f"{column}_in_stock_uom",
		}

	fields = [
		{"SUM": [{"ABS": f"`tab{child_doctype}`.qty"}], "as": "qty"},
		sum_in_stock_uom("qty"),
	]

	if doctype != "Subcontracting Receipt":
		fields += [
			{"SUM": [{"ABS": f"`tab{child_doctype}`.stock_qty"}], "as": "stock_qty"},
		]

	if doctype in ("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"):
		fields += [
			{"SUM": [{"ABS": f"`tab{child_doctype}`.rejected_qty"}], "as": "rejected_qty"},
			sum_in_stock_uom("rejected_qty"),
		]

		if doctype == "Purchase Receipt":
			fields += [
				{"SUM": [{"ABS": f"`tab{child_doctype}`.received_stock_qty"}], "as": "received_stock_qty"}
			]

	# Used retrun against and supplier and is_retrun because there is an index added for it
	data = frappe.get_all(
		doctype,
		fields=fields,
		filters=[
			[doctype, "return_against", "=", return_against],
			[doctype, party_type, "=", party],
			[doctype, "docstatus", "=", 1],
			[doctype, "is_return", "=", 1],
			[child_doctype, reference_field, "=", row_name],
		],
	)

	return data[0]


def get_stock_qty_left_to_return(source_row, returned_qty_in_stock_uom, fieldname="qty") -> float:
	"""Stock qty of the source row left to return; earlier returns may be in another UOM."""
	stock_qty = flt(source_row.get(fieldname)) * flt(source_row.conversion_factor or 1)
	return stock_qty - flt(returned_qty_in_stock_uom)


def set_qty_left_to_return(row, stock_qty_left: dict):
	"""Set the return row's qtys from what is left, in its UOM if that UOM holds it exactly, else in stock UOM."""
	if not all(fits_in_uom(row, stock_qty) for stock_qty in stock_qty_left.values()):
		map_in_stock_uom(row)

	conversion_factor = flt(row.conversion_factor) or 1
	for fieldname, stock_qty in stock_qty_left.items():
		row.set(fieldname, -flt(stock_qty / conversion_factor, row.precision(fieldname)))


def fits_in_uom(row, stock_qty) -> bool:
	"""Whether the row's UOM holds the stock qty exactly. A Subcontracting Receipt row has no UOM field."""
	if not row.get("uom") or row.uom == row.stock_uom:
		return True

	conversion_factor = flt(row.conversion_factor) or 1

	qty = flt(stock_qty / conversion_factor, row.precision("qty"))
	if frappe.get_cached_value("UOM", row.uom, "must_be_whole_number") and qty != cint(qty):
		return False

	precision = row.precision("stock_qty")
	return flt(qty * conversion_factor, precision) == flt(stock_qty, precision)


def map_in_stock_uom(row):
	"""Move the return row to its stock UOM, with its per unit prices."""
	fieldnames = ["rate", "price_list_rate", "discount_amount", "rate_with_margin"]
	if row.margin_type == "Amount":
		fieldnames.append("margin_rate_or_amount")

	for fieldname in fieldnames:
		row.set(fieldname, flt(flt(row.get(fieldname)) / row.conversion_factor, row.precision(fieldname)))

	row.uom = row.stock_uom
	row.conversion_factor = 1


def make_return_doc(doctype: str, source_name: str, target_doc=None, return_against_rejected_qty=False):
	from frappe.model.mapper import get_mapped_doc

	company = frappe.db.get_value(doctype, source_name, "company")
	default_warehouse_for_sales_return = frappe.get_cached_value(
		"Company", company, "default_warehouse_for_sales_return"
	)

	if doctype == "Sales Invoice":
		inv_is_consolidated, inv_is_pos = frappe.db.get_value(
			"Sales Invoice", source_name, ["is_consolidated", "is_pos"]
		)
		if inv_is_consolidated and inv_is_pos:
			frappe.throw(
				_("Cannot create return for consolidated invoice {0}.").format(source_name),
				title=_("Cannot Create Return"),
			)

	def set_missing_values(source, target):
		doc = frappe.get_doc(target)
		doc.is_return = 1
		doc.ignore_pricing_rule = 1
		doc.pricing_rules = []
		doc.return_against = source.name
		doc.set_warehouse = ""
		if doctype == "Sales Invoice":
			doc.is_debit_note = 0
		if doctype == "Sales Invoice" or doctype == "POS Invoice":
			doc.is_pos = source.is_pos

			# look for Print Heading "Credit Note"
			if not doc.select_print_heading:
				doc.select_print_heading = frappe.get_cached_value("Print Heading", "Credit Note")

		elif doctype == "Purchase Invoice":
			# look for Print Heading "Debit Note"
			doc.select_print_heading = frappe.get_cached_value("Print Heading", "Debit Note")
		elif doctype == "Delivery Note":
			# manual additions to the return should hit the return warehous, too
			doc.set_warehouse = default_warehouse_for_sales_return

		if doc.doctype in ["Sales Invoice", "Purchase Invoice"]:
			doc.tax_withholding_group = source.tax_withholding_group
			doc.ignore_tax_withholding_threshold = source.ignore_tax_withholding_threshold

		if doc.doctype in ["Sales Invoice", "POS Invoice", "Purchase Invoice"]:
			# Keep the original invoice's advances out of the return.
			doc.set("advances", [])
			doc.allocate_advances_automatically = 0

		for tax in doc.get("taxes") or []:
			if tax.charge_type == "Actual":
				tax.tax_amount = -1 * tax.tax_amount

		if doc.get("is_return"):
			if doc.doctype == "Sales Invoice" or doc.doctype == "POS Invoice":
				doc.consolidated_invoice = ""
				if doc.doctype == "Sales Invoice":
					doc.pos_closing_entry = ""
				# no copy enabled for party_account_currency
				doc.party_account_currency = source.party_account_currency
				doc.set("payments", [])
				doc.update_billed_amount_in_delivery_note = True
				# the change was already handed back, so it isn't refunded
				change_by_row = get_change_by_payment_row(source)
				for data in source.payments:
					paid_amount = flt(data.amount - change_by_row[data.idx], data.precision("amount"))
					base_paid_amount = flt(
						paid_amount * source.conversion_rate, source.precision("base_paid_amount")
					)
					doc.append(
						"payments",
						{
							"mode_of_payment": data.mode_of_payment,
							"type": data.type,
							"amount": -1 * paid_amount,
							"base_amount": -1 * base_paid_amount,
							"account": data.account,
							"default": data.default,
						},
					)
				if doc.is_pos:
					doc.paid_amount = flt(
						flt(source.change_amount) + flt(source.get("change_adjustment")) - source.paid_amount,
						doc.precision("paid_amount"),
					)
			elif doc.doctype == "Purchase Invoice":
				doc.paid_amount = -1 * source.paid_amount
				doc.base_paid_amount = -1 * source.base_paid_amount
				doc.payment_terms_template = ""
				doc.payment_schedule = []

		if doc.get("is_return") and hasattr(doc, "packed_items"):
			update_packed_items(doc)

		if doc.get("discount_amount"):
			doc.discount_amount = -1 * source.discount_amount

		if doctype == "Subcontracting Receipt":
			doc.set_warehouse = source.set_warehouse
			doc.supplier_warehouse = source.supplier_warehouse
		else:
			doc.run_method("calculate_taxes_and_totals")

	def update_packed_items(doc):
		# key each packed row to its bundle row by idx, as packing does on a new document,
		# so packing keeps the row (and its warehouse) instead of rebuilding it
		ref_field = "dn_detail" if doctype == "Delivery Note" else frappe.scrub(doctype) + "_item"
		item_idx = {item.get(ref_field): item.idx for item in doc.get("items")}
		for d in doc.get("packed_items"):
			d.qty = d.qty * -1
			d.parent_detail_docname = item_idx.get(d.parent_detail_docname)
			if default_warehouse_for_sales_return:
				d.warehouse = default_warehouse_for_sales_return

	def update_item(source_doc, target_doc, source_parent):
		target_doc.qty = -1 * source_doc.qty
		target_doc.pricing_rules = None

		if doctype in ["Purchase Receipt", "Subcontracting Receipt"]:
			returned_qty_map = get_returned_qty_map_for_purchase_flow(
				source_parent.name, source_parent.supplier, source_doc.name, doctype
			)

			wh_map = get_returned_qty_of_row_warehouses(returned_qty_map, source_doc)
			rejected_wh_map = returned_qty_map.get(source_doc.rejected_warehouse) or frappe._dict()

			stock_qty_left = {"qty": get_stock_qty_left_to_return(source_doc, wh_map.qty_in_stock_uom)}
			rejected_stock_qty_left = get_stock_qty_left_to_return(
				source_doc, rejected_wh_map.qty_in_stock_uom, "rejected_qty"
			)
			if doctype == "Subcontracting Receipt":
				target_doc.received_qty = -1 * flt(source_doc.qty)
			else:
				stock_qty_left["rejected_qty"] = rejected_stock_qty_left

			if not return_against_rejected_qty:
				set_qty_left_to_return(target_doc, stock_qty_left)

			if hasattr(target_doc, "stock_qty") and not return_against_rejected_qty:
				target_doc.stock_qty = -1 * flt(source_doc.stock_qty - (flt(wh_map.stock_qty) or 0))

			if doctype == "Subcontracting Receipt":
				target_doc.process_loss_qty = 0
				target_doc.subcontracting_order = source_doc.subcontracting_order
				target_doc.subcontracting_order_item = source_doc.subcontracting_order_item
				target_doc.rejected_warehouse = source_doc.rejected_warehouse
				target_doc.subcontracting_receipt_item = source_doc.name
				if return_against_rejected_qty:
					set_qty_left_to_return(target_doc, {"qty": rejected_stock_qty_left})
					target_doc.rejected_qty = 0.0
					target_doc.rejected_warehouse = ""
					target_doc.warehouse = source_doc.rejected_warehouse
					target_doc.received_qty = target_doc.qty
					target_doc.return_qty_from_rejected_warehouse = 1
			else:
				target_doc.purchase_order = source_doc.purchase_order
				target_doc.purchase_order_item = source_doc.purchase_order_item
				target_doc.rejected_warehouse = source_doc.rejected_warehouse
				target_doc.purchase_receipt_item = source_doc.name
				target_doc.delivery_note_item = source_doc.delivery_note_item
				target_doc.delivery_note_packed_item = source_doc.delivery_note_packed_item

			if doctype == "Purchase Receipt" and return_against_rejected_qty:
				set_qty_left_to_return(target_doc, {"qty": rejected_stock_qty_left})
				target_doc.rejected_qty = 0.0
				target_doc.rejected_warehouse = ""
				target_doc.warehouse = source_doc.rejected_warehouse
				target_doc.received_qty = target_doc.qty
				target_doc.return_qty_from_rejected_warehouse = 1

		elif doctype == "Purchase Invoice":
			returned_qty_map = get_returned_qty_map_for_row(
				source_parent.name, source_parent.supplier, source_doc.name, doctype
			)
			set_qty_left_to_return(
				target_doc,
				{
					"qty": get_stock_qty_left_to_return(source_doc, returned_qty_map.get("qty_in_stock_uom")),
					"rejected_qty": get_stock_qty_left_to_return(
						source_doc, returned_qty_map.get("rejected_qty_in_stock_uom"), "rejected_qty"
					),
				},
			)
			# debit notes without Update Stock store no received qty, so derive it
			target_doc.received_qty = flt(
				target_doc.qty + target_doc.rejected_qty, target_doc.precision("received_qty")
			)

			target_doc.stock_qty = -1 * flt(source_doc.stock_qty - (returned_qty_map.get("stock_qty") or 0))
			target_doc.purchase_order = source_doc.purchase_order
			target_doc.purchase_receipt = source_doc.purchase_receipt
			target_doc.rejected_warehouse = source_doc.rejected_warehouse
			target_doc.po_detail = source_doc.po_detail
			target_doc.pr_detail = source_doc.pr_detail
			target_doc.purchase_invoice_item = source_doc.name
			target_doc.tax_withholding_category = source_doc.tax_withholding_category
			target_doc.apply_tds = source_doc.apply_tds

		elif doctype == "Delivery Note":
			returned_qty_map = get_returned_qty_map_for_row(
				source_parent.name, source_parent.customer, source_doc.name, doctype
			)
			set_qty_left_to_return(
				target_doc,
				{"qty": get_stock_qty_left_to_return(source_doc, returned_qty_map.get("qty_in_stock_uom"))},
			)
			target_doc.stock_qty = -1 * flt(source_doc.stock_qty - (returned_qty_map.get("stock_qty") or 0))

			target_doc.against_sales_order = source_doc.against_sales_order
			target_doc.against_sales_invoice = source_doc.against_sales_invoice
			target_doc.so_detail = source_doc.so_detail
			target_doc.expense_account = source_doc.expense_account
			target_doc.dn_detail = source_doc.name
			target_doc.cost_center = source_doc.cost_center
			target_doc.target_warehouse = source_doc.target_warehouse
			if default_warehouse_for_sales_return:
				target_doc.warehouse = default_warehouse_for_sales_return
		elif doctype == "Sales Invoice" or doctype == "POS Invoice":
			returned_qty_map = get_returned_qty_map_for_row(
				source_parent.name, source_parent.customer, source_doc.name, doctype
			)
			set_qty_left_to_return(
				target_doc,
				{"qty": get_stock_qty_left_to_return(source_doc, returned_qty_map.get("qty_in_stock_uom"))},
			)
			target_doc.stock_qty = -1 * flt(source_doc.stock_qty - (returned_qty_map.get("stock_qty") or 0))

			target_doc.sales_order = source_doc.sales_order
			target_doc.delivery_note = source_doc.delivery_note
			target_doc.so_detail = source_doc.so_detail
			target_doc.dn_detail = source_doc.dn_detail
			target_doc.expense_account = source_doc.expense_account

			if doctype == "Sales Invoice":
				target_doc.sales_invoice_item = source_doc.name
				target_doc.tax_withholding_category = source_doc.tax_withholding_category
				target_doc.apply_tds = source_doc.apply_tds
			else:
				target_doc.pos_invoice_item = source_doc.name

			if default_warehouse_for_sales_return:
				target_doc.warehouse = default_warehouse_for_sales_return

		if not source_doc.use_serial_batch_fields and source_doc.serial_and_batch_bundle:
			target_doc.serial_no = None
			target_doc.batch_no = None

		if (
			(source_doc.serial_no or source_doc.batch_no)
			and not source_doc.serial_and_batch_bundle
			and not source_doc.use_serial_batch_fields
		):
			target_doc.set("use_serial_batch_fields", 1)

		if (
			source_doc.serial_and_batch_bundle
			and source_doc.use_serial_batch_fields
			and not has_complete_serial_batch_fields(source_doc)
		):
			target_doc.set("use_serial_batch_fields", 0)
			target_doc.serial_no = None
			target_doc.batch_no = None

		if source_doc.item_code and target_doc.get("use_serial_batch_fields"):
			item_details = frappe.get_cached_value(
				"Item", source_doc.item_code, ["has_batch_no", "has_serial_no"], as_dict=1
			)

			if not item_details.has_batch_no and not item_details.has_serial_no:
				return

			update_non_bundled_serial_nos(source_doc, target_doc, source_parent)

	def has_complete_serial_batch_fields(source_doc):
		if source_doc.serial_no:
			return True

		if not source_doc.batch_no:
			return False

		return not frappe.get_cached_value("Item", source_doc.item_code, "has_serial_no")

	def update_non_bundled_serial_nos(source_doc, target_doc, source_parent):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		if source_doc.serial_no:
			returned_serial_nos = get_returned_non_bundled_serial_nos(source_doc, source_parent)
			serial_nos = list(set(get_serial_nos(source_doc.serial_no)) - set(returned_serial_nos))
			if serial_nos:
				target_doc.serial_no = "\n".join(serial_nos)

		if source_doc.get("rejected_serial_no"):
			returned_serial_nos = get_returned_non_bundled_serial_nos(
				source_doc, source_parent, serial_no_field="rejected_serial_no"
			)
			rejected_serial_nos = list(
				set(get_serial_nos(source_doc.rejected_serial_no)) - set(returned_serial_nos)
			)
			if rejected_serial_nos:
				target_doc.rejected_serial_no = "\n".join(rejected_serial_nos)

	def get_returned_non_bundled_serial_nos(child_doc, parent_doc, serial_no_field="serial_no"):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		return_ref_field = frappe.scrub(child_doc.doctype)
		if child_doc.doctype == "Delivery Note Item":
			return_ref_field = "dn_detail"

		serial_nos = []

		fields = [f"`{'tab' + child_doc.doctype}`.`{serial_no_field}`"]

		filters = [
			[parent_doc.doctype, "return_against", "=", parent_doc.name],
			[parent_doc.doctype, "is_return", "=", 1],
			[child_doc.doctype, return_ref_field, "=", child_doc.name],
			[parent_doc.doctype, "docstatus", "=", 1],
		]

		for row in frappe.get_all(parent_doc.doctype, fields=fields, filters=filters):
			serial_nos.extend(get_serial_nos(row.get(serial_no_field)))

		return serial_nos

	def update_terms(source_doc, target_doc, source_parent):
		target_doc.payment_amount = -source_doc.payment_amount

	def item_condition(doc):
		if return_against_rejected_qty:
			return doc.rejected_qty

		return doc.qty or doc.get("rejected_qty")

	doclist = get_mapped_doc(
		doctype,
		source_name,
		{
			doctype: {
				"doctype": doctype,
				"validation": {
					"docstatus": ["=", 1],
				},
			},
			doctype + " Item": {
				"doctype": doctype + " Item",
				"field_map": {
					"serial_no": "serial_no",
					"batch_no": "batch_no",
					"bom": "bom",
					"allow_zero_valuation_rate": "allow_zero_valuation_rate",
				},
				"postprocess": update_item,
				"condition": item_condition,
			},
			"Payment Schedule": {"doctype": "Payment Schedule", "postprocess": update_terms},
			"Packed Item": {
				"doctype": "Packed Item",
				"field_map": {
					"parent_detail_docname": "parent_detail_docname",
					"name": "return_against_packed_item",
				},
			},
		},
		target_doc,
		set_missing_values,
	)

	if (
		doctype in ("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt")
		and not return_against_rejected_qty
	):
		from erpnext.stock.services.quality_returns import trim_return_to_rejected_outstanding

		trim_return_to_rejected_outstanding(doclist)
	if return_against_rejected_qty:
		# rows whose rejected qty is all returned already
		for row in [row for row in doclist.items if not flt(row.qty, row.precision("qty"))]:
			doclist.remove(row)

		if not doclist.items:
			frappe.throw(
				_("All rejected qty of {0} {1} is already returned.").format(_(doctype), source_name)
			)

	return doclist


def get_rate_for_return(
	voucher_type,
	voucher_no,
	item_code,
	return_against=None,
	item_row=None,
	voucher_detail_no=None,
	sle=None,
):
	if not return_against:
		return_against = frappe.get_cached_value(voucher_type, voucher_no, "return_against")

	return_against_item_field = get_return_against_item_fields(voucher_type)

	filters = get_filters(
		voucher_type,
		voucher_no,
		voucher_detail_no,
		return_against,
		item_code,
		return_against_item_field,
		item_row,
		warehouse=sle.get("warehouse") if sle else None,
	)

	if voucher_type in ("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"):
		select_field = "incoming_rate"
	else:
		StockLedgerEntry = frappe.qb.DocType("Stock Ledger Entry")
		select_field = Abs(StockLedgerEntry.stock_value_difference / NullIf(StockLedgerEntry.actual_qty, 0))

	item_details = frappe.get_cached_value("Item", item_code, ["has_batch_no", "has_expiry_date"], as_dict=1)
	set_zero_rate_for_expired_batch = frappe.db.get_single_value(
		"Selling Settings", "set_zero_rate_for_expired_batch"
	)

	if (
		set_zero_rate_for_expired_batch
		and item_details.has_batch_no
		and item_details.has_expiry_date
		and not return_against
		and voucher_type in ["Sales Invoice", "Delivery Note"]
	):
		# set incoming_rate zero explicitly for standalone credit note with expired batch
		batch_no = frappe.db.get_value(f"{voucher_type} Item", voucher_detail_no, "batch_no")
		if batch_no and is_batch_expired(batch_no, sle.get("posting_date")):
			frappe.db.set_value(
				voucher_type + " Item",
				voucher_detail_no,
				"incoming_rate",
				0,
			)
			return 0

	rate = get_rate_for_returned_packed_item(voucher_type, return_against, item_row, sle)
	if rate is None:
		rate = flt(frappe.db.get_value("Stock Ledger Entry", filters, select_field))
	if not (rate and return_against) and voucher_type in ["Sales Invoice", "Delivery Note"]:
		rate = get_incoming_rate_of_return_row(voucher_type, voucher_detail_no, sle, return_against)

		if rate is None and sle:
			rate = _get_incoming_rate(
				{
					"item_code": sle.item_code,
					"warehouse": sle.warehouse,
					"posting_date": sle.get("posting_date"),
					"posting_time": sle.get("posting_time"),
					"qty": sle.actual_qty,
					"serial_and_batch_bundle": sle.get("serial_and_batch_bundle"),
					"company": sle.company,
					"voucher_type": sle.voucher_type,
					"voucher_no": sle.voucher_no,
				},
				raise_error_if_no_rate=False,
			)

	return rate


def get_incoming_rate_of_return_row(voucher_type, voucher_detail_no, sle=None, return_against=None):
	"""Incoming rate entered on a return's row; for a stand-alone return's bundle component, on its packed rows."""
	from erpnext.stock.doctype.packed_item.packed_item import get_location_filters

	row = frappe.db.get_value(
		f"{voucher_type} Item", voucher_detail_no, ["item_code", "incoming_rate"], as_dict=True
	)
	if row and sle and not return_against and row.item_code != sle.item_code:
		filters = {"parent_detail_docname": voucher_detail_no, "item_code": sle.item_code}
		packed_rows = frappe.get_all(
			"Packed Item", filters=filters | get_location_filters(sle), fields=["qty", "incoming_rate"]
		)
		if not packed_rows:
			return None

		# by qty, as a component listed twice in the bundle has a ledger entry per packed row
		qty = sum(flt(d.qty) for d in packed_rows)
		return sum(flt(d.qty) * flt(d.incoming_rate) for d in packed_rows) / qty

	return row.incoming_rate if row else None


def get_rate_for_returned_packed_item(voucher_type, return_against, item_row=None, sle=None):
	"""Rate of the delivered packed rows a return's packed row reverses, None for a row without them;
	by qty when its ledger entry matches several returned rows, e.g. all returned to one warehouse."""
	if not return_against or voucher_type not in ("Delivery Note", "Sales Invoice"):
		return None

	returned_qty = get_returned_qty_by_delivered_packed_item(item_row, sle)
	if not returned_qty:
		return None

	rates = get_delivered_packed_item_rates(voucher_type, return_against, list(returned_qty))
	if not rates:
		return None

	return sum(flt(rates.get(name)) * qty for name, qty in returned_qty.items()) / sum(returned_qty.values())


def get_returned_qty_by_delivered_packed_item(item_row=None, sle=None) -> dict:
	"""Qty of the return's packed row, or of the ones its ledger entry is for, by the delivered row it reverses."""
	from erpnext.stock.doctype.packed_item.packed_item import get_location_filters

	if item_row:
		returned_rows = [item_row] if item_row.get("doctype") == "Packed Item" else []
	else:
		filters = {
			"parent_detail_docname": sle.voucher_detail_no,
			"item_code": sle.item_code,
			"qty": ("!=", 0),
		}
		returned_rows = frappe.get_all(
			"Packed Item",
			filters=filters | get_location_filters(sle),
			fields=["qty", "return_against_packed_item"],
		)

	return {
		row.return_against_packed_item: abs(flt(row.qty)) or 1
		for row in returned_rows
		if row.get("return_against_packed_item")
	}


def get_delivered_packed_item_rates(voucher_type, voucher_no, packed_items) -> dict:
	"""Rate each of the given packed rows of a delivery left the warehouse at, by row."""
	packed_item = DocType("Packed Item")
	sle = DocType("Stock Ledger Entry")
	# a component's packed rows of one bundle row differ by bundle, else by warehouse
	same_location = (sle.serial_and_batch_bundle == packed_item.serial_and_batch_bundle) | (
		(IfNull(packed_item.serial_and_batch_bundle, "") == "") & (sle.warehouse == packed_item.warehouse)
	)
	rates = (
		frappe.qb.from_(packed_item)
		.join(sle)
		.on(
			(sle.voucher_no == packed_item.parent)
			& (sle.voucher_detail_no == packed_item.parent_detail_docname)
			& (sle.item_code == packed_item.item_code)
			& same_location
		)
		.select(packed_item.name, Abs(sle.stock_value_difference / NullIf(sle.actual_qty, 0)))
		.where(
			packed_item.name.isin(packed_items)
			& (sle.voucher_type == voucher_type)
			& (sle.voucher_no == voucher_no)
			& (sle.is_cancelled == 0)
		)
		.run()
	)
	return dict(rates)


def get_return_against_item_fields(voucher_type):
	return_against_item_fields = {
		"Purchase Receipt": "purchase_receipt_item",
		"Purchase Invoice": "purchase_invoice_item",
		"Delivery Note": "dn_detail",
		"Sales Invoice": "sales_invoice_item",
		"Subcontracting Receipt": "subcontracting_receipt_item",
		"POS Invoice": "sales_invoice_item",
	}
	return return_against_item_fields[voucher_type]


def get_filters(
	voucher_type,
	voucher_no,
	voucher_detail_no,
	return_against,
	item_code,
	return_against_item_field,
	item_row,
	warehouse=None,
):
	filters = {"voucher_type": voucher_type, "voucher_no": return_against, "item_code": item_code}

	if item_row:
		reference_voucher_detail_no = item_row.get(return_against_item_field)
	else:
		reference_voucher_detail_no = frappe.db.get_value(
			voucher_type + " Item", voucher_detail_no, return_against_item_field
		)

	if reference_voucher_detail_no:
		filters["voucher_detail_no"] = reference_voucher_detail_no

	warehouses = []
	if voucher_type in ["Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"] and (
		item_row or warehouse
	):
		if reference_voucher_detail_no:
			warehouses = get_warehouses_for_return(voucher_type, reference_voucher_detail_no)

		if item_row:
			# A row that accepted nothing goes back at the rate the rejected warehouse received it at.
			warehouse_field = "warehouse"
			if not flt(item_row.get("qty")) and flt(item_row.get("rejected_qty")):
				warehouse_field = "rejected_warehouse"
			warehouse = item_row.get(warehouse_field)

		if warehouse and warehouse in warehouses:
			filters["warehouse"] = warehouse

	if voucher_type == "Subcontracting Receipt" and reference_voucher_detail_no:
		return_row = item_row or frappe.db.get_value(
			"Subcontracting Receipt Item",
			voucher_detail_no,
			["warehouse", "return_qty_from_rejected_warehouse"],
			as_dict=True,
		)
		# the return row's rejected qty has its own entry in its rejected warehouse
		if return_row and warehouse == return_row.warehouse:
			filters["warehouse"] = get_subcontracting_return_warehouse(
				reference_voucher_detail_no, return_row
			)

	return filters


def get_subcontracting_return_warehouse(original_row_name, return_row):
	"""Warehouse of the original entry that a return row's accepted qty goes back at."""
	original = frappe.db.get_value(
		"Subcontracting Receipt Item", original_row_name, ["warehouse", "rejected_warehouse"], as_dict=True
	)
	if is_rejected_subcontracting_return(return_row, original.rejected_warehouse):
		return original.rejected_warehouse

	return original.warehouse


def is_rejected_subcontracting_return(return_row, original_rejected_warehouse) -> bool:
	"""A Subcontracting Receipt return row sends back rejected qty while it is flagged and in the rejected warehouse."""
	return bool(
		return_row.return_qty_from_rejected_warehouse
		and return_row.warehouse
		and return_row.warehouse == original_rejected_warehouse
	)


def get_warehouses_for_return(voucher_type, name):
	warehouses = []
	warehouse_details = frappe.get_all(
		voucher_type + " Item",
		filters={"name": name, "docstatus": 1},
		fields=["warehouse", "rejected_warehouse"],
	)

	for d in warehouse_details:
		if d.warehouse:
			warehouses.append(d.warehouse)
		if d.rejected_warehouse:
			warehouses.append(d.rejected_warehouse)

	return warehouses


def get_returned_serial_nos(child_doc, parent_doc, serial_no_field=None, ignore_voucher_detail_no=None):
	from erpnext.stock.doctype.serial_no.serial_no import (
		get_serial_nos as get_serial_nos_from_serial_no,
	)
	from erpnext.stock.serial_batch_bundle import get_serial_nos

	if not serial_no_field:
		serial_no_field = "serial_and_batch_bundle"

	old_field = "serial_no"
	if serial_no_field == "rejected_serial_and_batch_bundle":
		old_field = "rejected_serial_no"

	return_ref_field = frappe.scrub(child_doc.doctype)
	if child_doc.doctype == "Delivery Note Item":
		return_ref_field = "dn_detail"

	serial_nos = []

	fields = [
		f"`{'tab' + child_doc.doctype}`.`{serial_no_field}`",
		f"`{'tab' + child_doc.doctype}`.`{old_field}`",
		f"`{'tab' + child_doc.doctype}`.`item_code`",
	]

	filters = [
		[parent_doc.doctype, "return_against", "=", parent_doc.name],
		[parent_doc.doctype, "is_return", "=", 1],
		[child_doc.doctype, return_ref_field, "=", child_doc.name],
		[parent_doc.doctype, "docstatus", "=", 1],
	]

	if serial_no_field == "rejected_serial_and_batch_bundle":
		filters.append([child_doc.doctype, "rejected_qty", ">", 0])

	# Required for POS Invoice
	if ignore_voucher_detail_no:
		filters.append([child_doc.doctype, "name", "!=", ignore_voucher_detail_no])

	ids = []
	for row in frappe.get_all(parent_doc.doctype, fields=fields, filters=filters):
		if bundle := row.get(serial_no_field):
			ids.append(bundle)
		elif row.get(old_field):
			serial_nos.extend(
				SerialBatchIdentity("Serial No").resolve(
					row.item_code,
					get_serial_nos_from_serial_no(row.get(old_field)),
					ignore_permissions=True,
				)
			)

	if ids:
		serial_nos.extend(get_serial_nos(ids))

	return serial_nos


def get_returned_batches(child_doc, parent_doc, batch_no_field=None, ignore_voucher_detail_no=None):
	batches = frappe._dict()

	old_field = "batch_no"
	if not batch_no_field:
		batch_no_field = "serial_and_batch_bundle"

	return_ref_field = frappe.scrub(child_doc.doctype)
	if child_doc.doctype == "Delivery Note Item":
		return_ref_field = "dn_detail"

	fields = [
		f"`{'tab' + child_doc.doctype}`.`{batch_no_field}`",
		f"`{'tab' + child_doc.doctype}`.`batch_no`",
		f"`{'tab' + child_doc.doctype}`.`stock_qty`",
	]

	filters = [
		[parent_doc.doctype, "return_against", "=", parent_doc.name],
		[parent_doc.doctype, "is_return", "=", 1],
		[child_doc.doctype, return_ref_field, "=", child_doc.name],
		[parent_doc.doctype, "docstatus", "=", 1],
	]

	if batch_no_field == "rejected_serial_and_batch_bundle":
		filters.append([child_doc.doctype, "rejected_qty", ">", 0])

	# Required for POS Invoice
	if ignore_voucher_detail_no:
		filters.append([child_doc.doctype, "name", "!=", ignore_voucher_detail_no])

	ids = []
	for row in frappe.get_all(parent_doc.doctype, fields=fields, filters=filters):
		ids.append(row.get("serial_and_batch_bundle"))
		if row.get(old_field) and not row.get(batch_no_field):
			batches.setdefault(row.get(old_field), row.get("stock_qty"))

	if ids:
		batches.update(get_batches_from_bundle(ids))

	return batches


def available_serial_batch_for_return(field, doctype, reference_ids, is_rejected=False):
	available_dict = get_available_serial_batches(field, doctype, reference_ids, is_rejected=is_rejected)
	if not available_dict:
		frappe.throw(_("No Serial / Batches are available for return"))

	return available_dict


def get_available_serial_batches(field, doctype, reference_ids, is_rejected=False):
	_bundle_ids = get_serial_and_batch_bundle(field, doctype, reference_ids, is_rejected=is_rejected)

	if not _bundle_ids:
		return frappe._dict({})

	return get_serial_batches_based_on_bundle(doctype, field, _bundle_ids)


def get_serial_batches_based_on_bundle(doctype, field, _bundle_ids):
	available_dict = frappe._dict({})
	batch_serial_nos = frappe.get_all(
		"Serial and Batch Bundle",
		fields=[
			"`tabSerial and Batch Entry`.`serial_no`",
			"`tabSerial and Batch Entry`.`batch_no`",
			"`tabSerial and Batch Entry`.`qty`",
			"`tabSerial and Batch Entry`.`incoming_rate`",
			"`tabSerial and Batch Bundle`.`voucher_detail_no`",
			"`tabSerial and Batch Bundle`.`voucher_type`",
			"`tabSerial and Batch Bundle`.`voucher_no`",
			"`tabSerial and Batch Bundle`.`item_code`",
		],
		filters=[
			["Serial and Batch Bundle", "name", "in", _bundle_ids],
			["Serial and Batch Entry", "docstatus", "=", 1],
		],
		order_by="`tabSerial and Batch Bundle`.`creation`, `tabSerial and Batch Entry`.`idx`",
	)

	for row in batch_serial_nos:
		key = row.voucher_detail_no
		if frappe.get_cached_value(row.voucher_type, row.voucher_no, "is_return"):
			key = frappe.get_cached_value(row.voucher_type + " Item", row.voucher_detail_no, field)

		if doctype == "Packed Item":
			if key is None:
				key = frappe.get_cached_value(
					"Packed Item",
					{"parent_detail_docname": row.voucher_detail_no, "item_code": row.item_code},
					field,
				)
				if key is None:
					key = frappe.get_cached_value("Packed Item", row.voucher_detail_no, field)

				if row.voucher_type == "Delivery Note":
					key = frappe.get_cached_value("Delivery Note Item", key, "dn_detail")
				elif row.voucher_type == "Sales Invoice":
					key = frappe.get_cached_value("Sales Invoice Item", key, "sales_invoice_item")

			key = (row.item_code, key)

		if row.voucher_type in ["Sales Invoice", "Delivery Note"]:
			row.qty = -1 * row.qty

		if key not in available_dict:
			available_dict[key] = frappe._dict(
				{
					"qty": 0.0,
					"serial_nos": defaultdict(float),
					"batches": defaultdict(float),
					"serial_nos_valuation": defaultdict(float),
					"batches_valuation": defaultdict(float),
				}
			)

		available_dict[key]["qty"] += row.qty

		if row.serial_no:
			available_dict[key]["serial_nos"][row.serial_no] += row.qty
			available_dict[key]["serial_nos_valuation"][row.serial_no] = row.incoming_rate
		elif row.batch_no:
			available_dict[key]["batches"][row.batch_no] += row.qty
			available_dict[key]["batches_valuation"][row.batch_no] = row.incoming_rate

	return available_dict


def get_serial_and_batch_bundle(field, doctype, reference_ids, is_rejected=False):
	filters = {"docstatus": 1, "name": ("in", reference_ids), "serial_and_batch_bundle": ("is", "set")}
	if doctype == "Packed Item":
		filters = get_filters_for_packed_item(field, reference_ids)

	pluck_field = "serial_and_batch_bundle"
	if is_rejected:
		del filters["serial_and_batch_bundle"]
		filters["rejected_serial_and_batch_bundle"] = ("is", "set")
		pluck_field = "rejected_serial_and_batch_bundle"

	_bundle_ids = frappe.get_all(
		doctype,
		filters=filters,
		pluck=pluck_field,
	)

	if _bundle_ids and doctype == "Packed Item":
		return _bundle_ids

	if not _bundle_ids:
		return {}

	if "name" in filters:
		del filters["name"]

	filters[field] = ("in", reference_ids)

	if not is_rejected:
		_bundle_ids.extend(
			frappe.get_all(
				doctype,
				filters=filters,
				pluck="serial_and_batch_bundle",
			)
		)
	else:
		fields = ["serial_and_batch_bundle"]

		if is_rejected:
			fields.append("rejected_serial_and_batch_bundle")

			if doctype == "Purchase Receipt Item":
				fields.append("return_qty_from_rejected_warehouse")

		del filters["rejected_serial_and_batch_bundle"]
		data = frappe.get_all(
			doctype,
			fields=fields,
			filters=filters,
		)

		for d in data:
			if not d.get("serial_and_batch_bundle") and not d.get("rejected_serial_and_batch_bundle"):
				continue

			if is_rejected:
				if d.get("return_qty_from_rejected_warehouse"):
					_bundle_ids.append(d.get("serial_and_batch_bundle"))
				else:
					_bundle_ids.append(d.get("rejected_serial_and_batch_bundle"))
			else:
				_bundle_ids.append(d.get("serial_and_batch_bundle"))

	return _bundle_ids


def get_filters_for_packed_item(field, reference_ids):
	names = []
	filters = {"docstatus": 1, "dn_detail": ("in", reference_ids)}
	if dns := frappe.get_all("Delivery Note Item", filters=filters, pluck="name"):
		names.extend(dns)

	filters = {"docstatus": 1, "sales_invoice_item": ("in", reference_ids)}
	if sis := frappe.get_all("Sales Invoice Item", filters=filters, pluck="name"):
		names.extend(sis)

	if names:
		reference_ids.extend(names)

	return {"docstatus": 1, field: ("in", reference_ids), "serial_and_batch_bundle": ("is", "set")}


def filter_serial_batches(parent_doc, data, row, warehouse_field=None, qty_field=None):
	if not qty_field:
		qty_field = "stock_qty"

	if not hasattr(row, qty_field):
		qty_field = "qty"

	if not warehouse_field:
		warehouse_field = "warehouse"

	warehouse = row.get(warehouse_field)
	qty = abs(get_return_bundle_qty(row, qty_field))

	filterd_serial_batch = frappe._dict(
		{
			"serial_nos": [],
			"batches": defaultdict(float),
			"serial_nos_valuation": data.get("serial_nos_valuation"),
			"batches_valuation": data.get("batches_valuation"),
		}
	)

	if data.serial_nos:
		available_serial_nos = []
		for serial_no, sn_qty in data.serial_nos.items():
			if sn_qty != 0:
				available_serial_nos.append(serial_no)

		if available_serial_nos:
			if parent_doc.doctype in ["Purchase Invoice", "Purchase Receipt", "Subcontracting Receipt"]:
				available_serial_nos = get_available_serial_nos(available_serial_nos, warehouse)

			if len(available_serial_nos) > qty:
				filterd_serial_batch["serial_nos"] = sorted(available_serial_nos[0 : cint(qty)])
			else:
				filterd_serial_batch["serial_nos"] = available_serial_nos

	elif data.batches:
		unavailable_batch = None
		for batch_no, batch_qty in data.batches.items():
			if qty <= 0:
				break

			if parent_doc.get("is_internal_customer"):
				batch_qty = batch_qty * -1

			if batch_qty <= 0:
				continue

			if parent_doc.doctype in ["Purchase Invoice", "Purchase Receipt", "Subcontracting Receipt"]:
				batch_qty = min(batch_qty, get_available_batch_qty(parent_doc, batch_no, warehouse))

				if batch_qty <= 0:
					unavailable_batch = batch_no
					continue

			if batch_qty > qty:
				filterd_serial_batch["batches"][batch_no] = qty
				qty = 0
			else:
				filterd_serial_batch["batches"][batch_no] += batch_qty
				qty -= batch_qty

		if unavailable_batch and not filterd_serial_batch["batches"]:
			frappe.throw(
				_("Batch {0} is not available in warehouse {1}").format(
					SerialBatchIdentity("Batch").get_label(unavailable_batch), warehouse
				),
				title=_("Batch Not Available for Return"),
			)

	return filterd_serial_batch


def remove_picked_serial_batches(data, picked, parent_doc):
	"""Drop what a return row picked so later rows against the same row do not pick it again."""
	for serial_no in picked.serial_nos:
		data.serial_nos.pop(serial_no, None)

	sign = -1 if parent_doc.get("is_internal_customer") else 1
	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	for batch_no, qty in picked.batches.items():
		data.batches[batch_no] = flt(data.batches[batch_no] - sign * qty, precision)


def get_available_batch_qty(parent_doc, batch_no, warehouse):
	from erpnext.stock.serial_batch_bundle.availability.batches import get_batch_qty_for_stock

	return get_batch_qty_for_stock(
		batch_no,
		warehouse,
		posting_date=parent_doc.posting_date,
		posting_time=parent_doc.posting_time,
		for_stock_levels=True,
	)


def make_serial_batch_bundle_for_return(data, child_doc, parent_doc, warehouse_field=None, qty_field=None):
	from erpnext.stock.serial_batch_bundle import SerialBatchCreation

	type_of_transaction = "Outward"
	if parent_doc.doctype in ["Sales Invoice", "Delivery Note", "POS Invoice"]:
		type_of_transaction = "Inward"

	if not warehouse_field:
		warehouse_field = "warehouse"

	if not qty_field:
		qty_field = "stock_qty"

	if not hasattr(child_doc, qty_field):
		qty_field = "qty"

	warehouse = child_doc.get(warehouse_field)
	if parent_doc.get("is_internal_customer"):
		warehouse = child_doc.get("target_warehouse")
		type_of_transaction = "Outward"

	if not child_doc.get(qty_field):
		frappe.throw(
			_("For the {0}, the quantity is required to make the return entry").format(
				frappe.bold(child_doc.item_code)
			)
		)

	cls_obj = SerialBatchCreation(
		{
			"type_of_transaction": type_of_transaction,
			"item_code": child_doc.item_code,
			"warehouse": warehouse,
			"serial_nos": data.get("serial_nos"),
			"batches": data.get("batches"),
			"serial_nos_valuation": data.get("serial_nos_valuation"),
			"batches_valuation": data.get("batches_valuation"),
			"posting_datetime": get_combine_datetime(parent_doc.posting_date, parent_doc.posting_time),
			"voucher_type": parent_doc.doctype,
			"voucher_no": parent_doc.name,
			"voucher_detail_no": child_doc.name,
			"qty": get_return_bundle_qty(child_doc, qty_field),
			"company": parent_doc.company,
			"do_not_submit": True,
		}
	).make_serial_and_batch_bundle()

	return cls_obj.name


def get_return_bundle_qty(row, qty_field):
	"""Rejected qty is in the transaction UOM, a bundle in the stock UOM."""
	from erpnext.controllers.buying_controller import get_stock_qty

	if qty_field == "rejected_qty":
		return get_stock_qty(row, row.rejected_qty)

	return row.get(qty_field)


def get_available_serial_nos(serial_nos, warehouse):
	return frappe.get_all(
		"Serial No", filters={"warehouse": warehouse, "name": ("in", serial_nos)}, pluck="name"
	)


# the only doctypes these endpoints are called for; both reach get_value()/get_all() as the doctype itself
RETURNABLE_INVOICE_DOCTYPES = ("Sales Invoice", "POS Invoice")


@frappe.whitelist()
def get_payment_data(invoice: str):
	# `invoice` may be either a Sales Invoice or a POS Invoice — both share the Sales Invoice
	# Payment child table — so resolve which one it is before authorising rather than guessing.
	parenttype = frappe.db.get_value("Sales Invoice Payment", {"parent": invoice}, "parenttype")
	if not parenttype:
		return []

	if parenttype not in RETURNABLE_INVOICE_DOCTYPES:
		frappe.throw(_("Invalid document type"), frappe.PermissionError)

	frappe.has_permission(parenttype, doc=invoice, throw=True)

	payment = frappe.db.get_all("Sales Invoice Payment", {"parent": invoice}, ["mode_of_payment", "amount"])
	return payment


def validate_returnable_invoice(doctype: str, invoice: str) -> None:
	if doctype not in RETURNABLE_INVOICE_DOCTYPES:
		frappe.throw(_("Invalid document type"), frappe.PermissionError)

	frappe.has_permission(doctype, doc=invoice, throw=True)


@frappe.whitelist()
def get_invoice_item_returned_qty(doctype: str, invoice: str, customer: str, item_row_name: str):
	validate_returnable_invoice(doctype, invoice)

	is_return, docstatus = frappe.db.get_value(doctype, invoice, ["is_return", "docstatus"])
	if not is_return and docstatus == 1:
		return get_returned_qty_map_for_row(invoice, customer, item_row_name, doctype)


@frappe.whitelist()
def is_invoice_returnable(doctype: str, invoice: str):
	validate_returnable_invoice(doctype, invoice)

	is_return, docstatus, customer = frappe.db.get_value(
		doctype, invoice, ["is_return", "docstatus", "customer"]
	)
	if is_return or docstatus == 0:
		return False

	invoice_item_qty = frappe.db.get_all(f"{doctype} Item", {"parent": invoice}, ["name", "qty"])
	returned_qty = get_returned_qty_by_row(doctype, invoice, customer)

	already_full_returned = 0
	for d in invoice_item_qty:
		if returned_qty.get(d.name) == d.qty:
			already_full_returned += 1

	return len(invoice_item_qty) != already_full_returned


def get_returned_qty_by_row(doctype, invoice, customer) -> dict:
	"""Map each invoice row to the qty returned against it."""
	parent = DocType(doctype)
	child = DocType(f"{doctype} Item")
	reference_field = child[frappe.scrub(f"{doctype} Item")]

	return dict(
		frappe.qb.from_(parent)
		.join(child)
		.on(child.parent == parent.name)
		.select(reference_field, Sum(Abs(child.qty)))
		.where(
			(parent.return_against == invoice)
			& (parent.customer == customer)
			& (parent.docstatus == 1)
			& (parent.is_return == 1)
		)
		.groupby(reference_field)
		.run()
	)


def get_sales_invoice_item_from_consolidated_invoice(return_against_pos_invoice, pos_invoice_item):
	try:
		SalesInvoice = DocType("Sales Invoice")
		SalesInvoiceItem = DocType("Sales Invoice Item")

		query = (
			frappe.qb.from_(SalesInvoice)
			.from_(SalesInvoiceItem)
			.select(SalesInvoiceItem.name)
			.where(
				(SalesInvoice.name == SalesInvoiceItem.parent)
				& (SalesInvoice.is_return == 0)
				& (SalesInvoiceItem.pos_invoice == return_against_pos_invoice)
				& (SalesInvoiceItem.pos_invoice_item == pos_invoice_item)
			)
		)

		result = query.run(as_dict=True)
		return result[0].name if result else None
	except Exception:
		return None


def is_batch_expired(batch_no, posting_date):
	"""
	To check whether the batch is expired or not based on the posting date.
	"""
	expiry_date = frappe.db.get_value("Batch", batch_no, "expiry_date")
	if not expiry_date:
		return

	if getdate(posting_date) > getdate(expiry_date):
		return True

	return False


def get_change_by_payment_row(invoice):
	from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import get_change_payment_row

	change_row = get_change_payment_row(invoice.payments, invoice.account_for_change_amount)
	# take the change off its own row first, a smaller row spills over to the rest
	rows = sorted(invoice.payments, key=lambda row: row is not change_row)

	# the change handed back and the change the store kept are not refunded
	change_left = flt(invoice.change_amount) + flt(invoice.get("change_adjustment"))
	change_by_row = {}
	for row in rows:
		change_by_row[row.idx] = min(change_left, flt(row.amount))
		change_left -= change_by_row[row.idx]

	return change_by_row
