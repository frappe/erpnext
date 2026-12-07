import frappe
from frappe.query_builder.functions import IfNull

from erpnext.patches.v16_0.recalculate_ordered_qty_of_material_requests_ordered_in_parts import (
	get_ordered_rows_of_open_requests,
	recalculate_ordered_qty,
)


def execute():
	"""Old subcontracting flow orders were added up by their unused finished good qty, which defaults to 1."""
	order = frappe.qb.DocType("Purchase Order")
	order_item = frappe.qb.DocType("Purchase Order Item")
	request_items = (
		frappe.qb.from_(order_item)
		.join(order)
		.on(order.name == order_item.parent)
		.select(order_item.material_request_item)
		.where(
			(order.docstatus == 1)
			& (order.is_subcontracted == 1)
			& (IfNull(order_item.fg_item, "") == "")
			& (IfNull(order_item.material_request_item, "") != "")
		)
	)

	recalculate_ordered_qty(get_ordered_rows_of_open_requests(request_items))
