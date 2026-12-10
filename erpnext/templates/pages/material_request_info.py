# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt

DOCTYPE = "Material Request"


def get_context(context):
	context.no_cache = 1
	context.show_sidebar = True
	context.doc = get_permitted_doc(frappe.form_dict.name)
	if hasattr(context.doc, "set_indicator"):
		context.doc.set_indicator()

	context.parents = frappe.form_dict.parents
	context.title = frappe.form_dict.name

	default_print_format = frappe.db.get_value(
		"Property Setter",
		dict(property="default_print_format", doc_type=DOCTYPE),
		"value",
	)
	if default_print_format:
		context.print_format = default_print_format
	else:
		context.print_format = "Standard"
	context.doc.items = get_more_items_info(context.doc.items, context.doc.name)


def get_permitted_doc(name):
	# same refusal for a missing and an unreadable record, so the page does not reveal which names exist
	# a JSON body can send a dict, which db.exists and get_doc would read as filters
	if not (name and isinstance(name, str) and frappe.db.exists(DOCTYPE, name)):
		frappe.throw(_("Not Permitted"), frappe.PermissionError)

	doc = frappe.get_doc(DOCTYPE, name)
	if not (doc.has_permission("read") or frappe.has_website_permission(doc)):
		frappe.throw(_("Not Permitted"), frappe.PermissionError)

	return doc


def get_more_items_info(items, material_request):
	item_codes = list({item.item_code for item in items})
	if not item_codes:
		return items

	customer_provided = dict(
		frappe.get_all(
			"Item",
			filters={"name": ("in", item_codes)},
			fields=["name", "is_customer_provided_item"],
			as_list=True,
		)
	)
	work_orders = get_open_work_orders(item_codes)
	transferred_qty = get_transferred_qty(material_request, item_codes)
	for item in items:
		item.customer_provided = customer_provided.get(item.item_code)
		item.work_orders = work_orders[item.item_code]
		item.delivered_qty = flt(transferred_qty.get(item.item_code))
	return items


def get_open_work_orders(item_codes):
	"""Open Work Orders that have not consumed each item yet, keyed by item code."""
	wo = frappe.qb.DocType("Work Order")
	wo_item = frappe.qb.DocType("Work Order Item")
	rows = (
		frappe.qb.from_(wo_item)
		.inner_join(wo)
		.on(wo_item.parent == wo.name)
		.select(wo_item.item_code, wo.name, wo.status, wo_item.consumed_qty)
		.where(
			(wo_item.item_code.isin(item_codes))
			& (wo_item.consumed_qty == 0)
			& (wo.status.notin(["Completed", "Cancelled", "Stopped"]))
		)
		.orderby(wo.name)
		.run(as_dict=1)
	)

	work_orders = defaultdict(list)
	for row in rows:
		work_orders[row.pop("item_code")].append(row)
	return work_orders


def get_transferred_qty(material_request, item_codes):
	return dict(
		frappe.get_all(
			"Stock Entry Detail",
			filters={
				"material_request": material_request,
				"item_code": ("in", item_codes),
				"docstatus": 1,
			},
			fields=["item_code", {"SUM": "transfer_qty", "as": "transfer_qty"}],
			group_by="item_code",
			as_list=True,
		)
	)
