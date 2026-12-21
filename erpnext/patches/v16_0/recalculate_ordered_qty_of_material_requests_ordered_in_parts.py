import frappe
from frappe.query_builder import Case
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import flt


def execute():
	if not is_stock_qty_editable():
		return

	recalculate_ordered_qty(get_ordered_rows())


def recalculate_ordered_qty(rows):
	# as the status updater does, round the total only when it adds up qty * conversion factor
	precision = None
	if is_stock_qty_editable():
		precision = frappe.get_precision("Material Request Item", "ordered_qty")

	updates, requests = {}, {}
	for row in rows:
		ordered_qty = flt(row.qty, precision)
		if ordered_qty != flt(row.ordered_qty):
			updates[row.name] = {"ordered_qty": ordered_qty}
			requests.setdefault(row.parent, []).append(row.name)

	frappe.db.bulk_update("Material Request Item", updates, update_modified=False)
	for name, request_rows in requests.items():
		request = frappe.get_doc("Material Request", name)
		request.update_per_ordered(update_modified=False)
		request.reload()
		request.set_status(update=True, update_modified=False)
		request.update_requested_qty(request_rows)


def get_ordered_rows(request_items=None):
	"""Rows of submitted Material Requests, with the qty their submitted Purchase Orders add up to."""
	request = frappe.qb.DocType("Material Request")
	request_item = frappe.qb.DocType("Material Request Item")
	order = frappe.qb.DocType("Purchase Order")
	order_item = frappe.qb.DocType("Purchase Order Item")
	# as the status updater does: stock qty, or qty * conversion factor when stock qty can be edited
	stock_qty = order_item.stock_qty
	if is_stock_qty_editable():
		stock_qty = order_item.qty * order_item.conversion_factor

	# subcontracted rows with a finished good add up its qty, as the status updater does
	ordered_qty = (
		Case()
		.when((order.is_subcontracted == 1) & (IfNull(order_item.fg_item, "") != ""), order_item.fg_item_qty)
		.else_(stock_qty)
	)

	query = (
		frappe.qb.from_(request_item)
		.join(request)
		.on(request.name == request_item.parent)
		.join(order_item)
		.on(order_item.material_request_item == request_item.name)
		.join(order)
		.on(order.name == order_item.parent)
		.select(
			request_item.name,
			request_item.parent,
			request_item.ordered_qty,
			Sum(ordered_qty).as_("qty"),
		)
		.where((request.docstatus == 1) & (order.docstatus == 1))
		.groupby(request_item.name, request_item.parent, request_item.ordered_qty)
	)
	if request_items is not None:
		query = query.where(request_item.name.isin(request_items))

	return query.run(as_dict=True)


def is_stock_qty_editable():
	return frappe.get_single_value("Stock Settings", "allow_to_edit_stock_uom_qty_for_purchase")
