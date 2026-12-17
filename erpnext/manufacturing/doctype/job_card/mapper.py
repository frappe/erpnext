# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder import Case
from frappe.query_builder.functions import Sum
from frappe.utils import flt

from erpnext.manufacturing.doctype.bom.bom import get_backflush_based_on
from erpnext.subcontracting.doctype.subcontracting_bom.subcontracting_bom import (
	get_subcontracting_boms_for_finished_goods,
)


@frappe.whitelist()
def make_subcontracting_po(source_name: str, target_doc: str | dict | Document | None = None):
	def set_missing_values(source, target):
		_item_details = get_subcontracting_boms_for_finished_goods(source.finished_good)

		pending_qty = flt(
			source.for_quantity - source.manufactured_qty - get_qty_to_receive(source.name),
			frappe.get_precision("Purchase Order Item", "fg_item_qty"),
		)
		if pending_qty <= 0:
			frappe.throw(_("Purchase Orders already cover the full qty of Job Card {0}").format(source.name))
		service_item_qty = flt(_item_details.service_item_qty) or 1.0
		fg_item_qty = flt(_item_details.finished_good_qty) or 1.0

		target.is_subcontracted = 1
		target.supplier_warehouse = source.wip_warehouse
		target.append(
			"items",
			{
				"item_code": _item_details.service_item,
				"fg_item": source.finished_good,
				"uom": _item_details.service_item_uom,
				"stock_uom": _item_details.service_item_uom,
				"conversion_factor": _item_details.conversion_factor or 1,
				"item_name": _item_details.service_item,
				"qty": pending_qty * service_item_qty / fg_item_qty,
				"fg_item_qty": pending_qty,
				"job_card": source.name,
				"bom": source.semi_fg_bom,
				"warehouse": source.target_warehouse,
			},
		)

	doclist = get_mapped_doc(
		"Job Card",
		source_name,
		{
			"Job Card": {"doctype": "Purchase Order"},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


def get_qty_to_receive(job_card):
	"""Finished good qty still to be received on the open purchase orders of the job card."""
	return get_qty_to_receive_by_job_card([job_card]).get(job_card, 0)


def get_qty_to_receive_by_job_card(job_cards):
	po = frappe.qb.DocType("Purchase Order")
	po_item = frappe.qb.DocType("Purchase Order Item")
	rows = (
		frappe.qb.from_(po_item)
		.inner_join(po)
		.on(po.name == po_item.parent)
		.select(po_item.name, po_item.job_card, po_item.fg_item_qty)
		.where(
			(po_item.job_card.isin(job_cards))
			& (po.docstatus < 2)
			& (po.status != "Closed")
			& (po_item.closed == 0)
		)
	).run(as_dict=True)
	return get_qty_still_to_come(rows)


def get_qty_still_to_come(po_items):
	"""Finished good qty the given purchase order rows have still to deliver, per job card."""
	qty_by_job_card = defaultdict(float)
	if not po_items:
		return qty_by_job_card

	sco = frappe.qb.DocType("Subcontracting Order")
	sco_item = frappe.qb.DocType("Subcontracting Order Item")
	# a closed subcontracting order delivers no more than it has received
	settled = dict(
		frappe.qb.from_(sco_item)
		.inner_join(sco)
		.on(sco.name == sco_item.parent)
		.select(
			sco_item.purchase_order_item,
			Sum(Case().when(sco.status == "Closed", sco_item.qty).else_(sco_item.received_qty)),
		)
		.where((sco_item.purchase_order_item.isin([d.name for d in po_items])) & (sco.docstatus == 1))
		.groupby(sco_item.purchase_order_item)
		.run()
	)
	for d in po_items:
		qty_by_job_card[d.job_card] += max(flt(d.fg_item_qty) - flt(settled.get(d.name)), 0)

	return qty_by_job_card


def validate_reopen_of_purchase_order_rows(po_items):
	"""Refuse reopening purchase order rows that would order more than their job card's qty."""
	validate_reopen_against_job_cards(get_qty_still_to_come([d for d in po_items if d.get("job_card")]))


def validate_reopen_against_job_cards(qty_by_job_card):
	"""Refuse a reopen that puts more than a job card's qty on order."""
	precision = frappe.get_precision("Purchase Order Item", "fg_item_qty")
	qty_by_job_card = {jc: qty for jc, qty in qty_by_job_card.items() if flt(qty, precision) > 0}
	if not qty_by_job_card:
		return

	job_cards = frappe.get_all(
		"Job Card",
		filters={"name": ["in", list(qty_by_job_card)]},
		fields=["name", "for_quantity", "manufactured_qty"],
	)
	qty_to_receive = get_qty_to_receive_by_job_card(list(qty_by_job_card))
	for jc in job_cards:
		on_order = jc.manufactured_qty + qty_to_receive.get(jc.name, 0) + qty_by_job_card[jc.name]
		if flt(on_order - jc.for_quantity, precision) > 0:
			frappe.throw(
				_(
					"Reopening orders more than the qty of Job Card {0}, as other Purchase Orders already cover it"
				).format(frappe.bold(jc.name))
			)


@frappe.whitelist()
def make_material_request(source_name: str, target_doc: str | dict | Document | None = None):
	shortages = get_shortages_to_request(source_name)
	pending = get_pending_qty_to_request(source_name)
	allow_excess_transfer = frappe.db.get_single_value("Manufacturing Settings", "job_card_excess_transfer")

	def update_item(obj, target, source_parent):
		target.warehouse = source_parent.wip_warehouse
		if shortages is not None:
			target.qty = shortages[obj.name]
		if pending[obj.name] > 0:
			target.qty = min(flt(target.qty), pending[obj.name])

	def can_request(row):
		if shortages is not None and row.name not in shortages:
			return False
		return allow_excess_transfer or pending[row.name] > 0

	def set_missing_values(source, target):
		target.material_request_type = "Material Transfer"

	doclist = get_mapped_doc(
		"Job Card",
		source_name,
		{
			"Job Card": {
				"doctype": "Material Request",
				"field_map": {
					"name": "job_card",
				},
			},
			"Job Card Item": {
				"doctype": "Material Request Item",
				"field_map": {"required_qty": "qty", "uom": "stock_uom", "name": "job_card_item"},
				"postprocess": update_item,
				"condition": can_request,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


def get_pending_qty_to_request(job_card):
	"""Qty per item still open to request."""
	doc = frappe.get_doc("Job Card", job_card)
	requested = doc.get_requested_qty_by_item()
	return {
		item.name: flt(flt(item.required_qty) - flt(requested.get(item.name)), item.precision("required_qty"))
		for item in doc.items
	}


def get_shortages_to_request(job_card):
	if not (frappe.flags.args or {}).get("only_shortage"):
		return None

	shortages = frappe.get_doc("Job Card", job_card).get_material_shortages()
	return {row["name"]: row["shortage_qty"] for row in shortages}


@frappe.whitelist()
def make_stock_entry(source_name: str, target_doc: str | dict | Document | None = None):
	from erpnext.stock.doctype.stock_entry.services.manufacturing import (
		set_previous_operation_serial_batch,
	)

	def update_item(source, target, source_parent):
		target.t_warehouse = source_parent.wip_warehouse

		if not target.conversion_factor:
			target.conversion_factor = 1

		pending_rm_qty = flt(source.required_qty) - flt(source.transferred_qty)
		target.qty = pending_rm_qty if pending_rm_qty > 0 else flt(source.required_qty)

	def set_missing_values(source, target):
		if not source.items:
			frappe.throw(_("This Job Card has no raw materials to transfer."))

		if source.finished_good and not source.target_warehouse:
			frappe.throw(_("Please set the Target Warehouse in the Job Card"))

		if not source.skip_material_transfer or source.backflush_from_wip_warehouse:
			if not source.wip_warehouse:
				frappe.throw(_("Please set the WIP Warehouse in the Job Card"))

		target.purpose = "Material Transfer for Manufacture"
		target.from_bom = 1

		if source.semi_fg_bom:
			target.bom_no = source.semi_fg_bom

		# avoid negative 'For Quantity'
		pending_fg_qty = flt(source.get("for_quantity", 0)) - flt(source.get("transferred_qty", 0))
		target.fg_completed_qty = pending_fg_qty if pending_fg_qty > 0 else 0

		target.set_missing_values()
		target.set_stock_entry_type()

		wo_allows_alternate_item = frappe.db.get_value(
			"Work Order", target.work_order, "allow_alternative_item"
		)
		for item in target.items:
			item.allow_alternative_item = int(
				wo_allows_alternate_item
				and frappe.get_cached_value("Item", item.item_code, "allow_alternative_item")
			)
			set_previous_operation_serial_batch(target, item)

	allow_excess_transfer = frappe.db.get_single_value("Manufacturing Settings", "job_card_excess_transfer")
	doclist = get_mapped_doc(
		"Job Card",
		source_name,
		{
			"Job Card": {
				"doctype": "Stock Entry",
				"field_map": {"name": "job_card", "for_quantity": "fg_completed_qty"},
				"field_no_map": ["naming_series", "posting_date"],
			},
			"Job Card Item": {
				"doctype": "Stock Entry Detail",
				"field_map": {
					"source_warehouse": "s_warehouse",
					"required_qty": "qty",
					"name": "job_card_item",
				},
				"postprocess": update_item,
				"condition": lambda doc: flt(doc.required_qty) > 0
				and (allow_excess_transfer or flt(doc.required_qty) > flt(doc.transferred_qty)),
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


@frappe.whitelist()
def make_stock_return_entry(job_card: str):
	from erpnext.stock.doctype.stock_entry.services.manufacturing import ManufactureStockEntry

	frappe.has_permission("Stock Entry", "create", throw=True)
	job_card_doc = frappe.get_doc("Job Card", job_card, check_permission="read")

	stock_entry = frappe.new_doc("Stock Entry")
	stock_entry.from_bom = 1
	stock_entry.is_return = 1
	stock_entry.work_order = job_card_doc.work_order
	stock_entry.job_card = job_card_doc.name
	stock_entry.company = job_card_doc.company
	stock_entry.purpose = "Material Transfer for Manufacture"
	stock_entry.bom_no = job_card_doc.semi_fg_bom or job_card_doc.bom_no
	stock_entry.fg_completed_qty = job_card_doc.transferred_qty
	stock_entry.set_stock_entry_type()

	ste_cls = ManufactureStockEntry(stock_entry)
	ste_cls.add_raw_materials_based_on_transfer()
	ste_cls.return_available_materials_in_source_wh()

	job_card_items = {row.item_code: row.name for row in job_card_doc.items}
	for row in stock_entry.items:
		row.job_card_item = job_card_items.get(row.original_item or row.item_code)

	return stock_entry


@frappe.whitelist()
def make_corrective_job_card(
	source_name: str,
	operation: str | None = None,
	for_operation: str | None = None,
	target_doc: str | dict | Document | None = None,
):
	if not operation:
		frappe.throw(_("Corrective Operation is required"))

	if not for_operation:
		frappe.throw(_("For Operation is required"))

	def set_missing_values(source, target):
		if source.track_semi_finished_goods:
			frappe.throw(
				_("Corrective Job Cards cannot be created for Work Orders that track semi-finished goods")
			)

		target.is_corrective_job_card = 1
		target.operation = operation
		target.for_operation = for_operation
		target.total_completed_qty = 0
		target.process_loss_qty = 0
		target.pending_qty = 0

		target.set("time_logs", [])
		target.set("employee", [])
		target.set("items", [])
		target.set("sub_operations", [])
		target.set_sub_operations()
		target.set_onload("backflush_raw_materials_based_on", get_backflush_based_on(target.bom_no))
		target.set_onload(
			"transfer_material_against",
			frappe.get_cached_value("Work Order", target.work_order, "transfer_material_against"),
		)

	doclist = get_mapped_doc(
		"Job Card",
		source_name,
		{
			"Job Card": {
				"doctype": "Job Card",
				"field_map": {
					"name": "for_job_card",
				},
			}
		},
		target_doc,
		set_missing_values,
	)

	return doclist
