import frappe
from frappe.query_builder.functions import Coalesce

from erpnext.stock.doctype.stock_entry.services.serial_batch import (
	get_own_bundle_condition,
	group_fg_values,
)


def get_receipt_fg_values(receipt):
	"""Finished good serial / batch nos of each row, accepted and rejected, grouped by the row."""
	item = frappe.qb.DocType("Subcontracting Receipt Item")
	sabb = frappe.qb.DocType("Serial and Batch Bundle")
	sabe = frappe.qb.DocType("Serial and Batch Entry")
	serial_no = frappe.qb.DocType("Serial No")
	batch = frappe.qb.DocType("Batch")

	fg_entries = (
		frappe.qb.from_(item)
		.inner_join(sabb)
		.on(
			(sabb.name == item.serial_and_batch_bundle) | (sabb.name == item.rejected_serial_and_batch_bundle)
		)
		.inner_join(sabe)
		.on(sabb.name == sabe.parent)
		.left_join(serial_no)
		.on(sabe.serial_no == serial_no.name)
		.left_join(batch)
		.on(sabe.batch_no == batch.name)
		.select(
			item.name.as_("detail_name"),
			item.name.as_("group"),
			item.item_code,
			sabe.serial_no,
			sabe.batch_no,
			serial_no.serial_no.as_("serial_no_label"),
			batch.batch_id.as_("batch_no_label"),
		)
		.where(
			(item.parent == receipt)
			# only a secondary item refers to its finished good row
			& (Coalesce(item.reference_name, "") == "")
			& get_own_bundle_condition(sabb, "Subcontracting Receipt", receipt)
		)
		.orderby(item.idx)
		.orderby(sabe.idx)
	).run(as_dict=True)

	return group_fg_values(fg_entries)


def get_supplied_material_entries(receipt, draft_only=False, for_update=False):
	"""Serial / batch entries of the supplied items, grouped by the row they were supplied for."""
	supplied_item = frappe.qb.DocType("Subcontracting Receipt Supplied Item")
	sabb = frappe.qb.DocType("Serial and Batch Bundle")
	sabe = frappe.qb.DocType("Serial and Batch Entry")

	query = (
		frappe.qb.from_(supplied_item)
		.inner_join(sabb)
		.on(supplied_item.serial_and_batch_bundle == sabb.name)
		.inner_join(sabe)
		.on(sabb.name == sabe.parent)
		.select(
			sabe.name,
			supplied_item.rm_item_code.as_("item_code"),
			supplied_item.item_name,
			supplied_item.reference_name.as_("group"),
			supplied_item.main_item_code.as_("fg_item_code"),
			sabe.serial_no,
			sabe.batch_no,
			sabe.qty,
			sabe.fg_serial_no,
			sabe.fg_batch_no,
		)
		.where(
			(supplied_item.parent == receipt)
			& get_own_bundle_condition(sabb, "Subcontracting Receipt", receipt)
		)
		.orderby(supplied_item.idx)
		.orderby(sabe.idx)
	)

	if draft_only:
		query = query.where((sabb.docstatus == 0) & (sabe.docstatus == 0))

	if for_update:
		query = query.for_update()

	return query.run(as_dict=True)
