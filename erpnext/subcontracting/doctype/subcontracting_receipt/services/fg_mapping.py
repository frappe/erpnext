import frappe
from frappe.query_builder.functions import Coalesce

from erpnext.stock.doctype.stock_entry.services.serial_batch import (
	get_own_bundle_condition,
	group_fg_values,
)


def get_receipt_fg_values(receipt):
	"""Finished good serial / batch nos of each row, accepted before rejected, grouped by the row."""
	items = frappe.get_all(
		"Subcontracting Receipt Item",
		# only a secondary item refers to its finished good row
		filters={"parent": receipt, "reference_name": ("is", "not set")},
		fields=["name", "item_code", "serial_and_batch_bundle", "rejected_serial_and_batch_bundle"],
		order_by="idx",
	)
	item_by_bundle = {
		bundle: item
		for item in items
		for bundle in (item.serial_and_batch_bundle, item.rejected_serial_and_batch_bundle)
		if bundle
	}
	if not item_by_bundle:
		return []

	bundles = list(item_by_bundle)
	fg_entries = get_bundle_entries(bundles, receipt)
	for entry in fg_entries:
		item = item_by_bundle[entry.bundle]
		entry.update({"detail_name": item.name, "group": item.name, "item_code": item.item_code})

	return group_fg_values(sorted(fg_entries, key=lambda entry: bundles.index(entry.bundle)))


def get_bundle_entries(bundles, receipt):
	"""Entries of the receipt's bundles. A join on either bundle field of the row would scan every entry."""
	sabb = frappe.qb.DocType("Serial and Batch Bundle")
	sabe = frappe.qb.DocType("Serial and Batch Entry")
	serial_no = frappe.qb.DocType("Serial No")
	batch = frappe.qb.DocType("Batch")

	return (
		frappe.qb.from_(sabb)
		.inner_join(sabe)
		.on(sabb.name == sabe.parent)
		.left_join(serial_no)
		.on(sabe.serial_no == serial_no.name)
		.left_join(batch)
		.on(sabe.batch_no == batch.name)
		.select(
			sabb.name.as_("bundle"),
			sabe.serial_no,
			sabe.batch_no,
			serial_no.serial_no.as_("serial_no_label"),
			batch.batch_id.as_("batch_no_label"),
		)
		.where(sabb.name.isin(bundles) & get_own_bundle_condition(sabb, "Subcontracting Receipt", receipt))
		.orderby(sabe.idx)
	).run(as_dict=True)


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
