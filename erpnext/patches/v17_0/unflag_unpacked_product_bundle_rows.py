import frappe
from frappe.utils import create_batch


def execute():
	# submit_existing_product_bundles flagged rows by item code, also rows sold before the item was a bundle
	for doctype in ("Sales Order Item", "Delivery Note Item"):
		rows = frappe.get_all(
			doctype,
			filters={"is_product_bundle": 1, "docstatus": ["!=", 0]},
			fields=["name", "parent"],
		)
		packed = set()
		for parents in create_batch(list({row.parent for row in rows}), 1000):
			packed.update(
				frappe.get_all(
					"Packed Item",
					filters={"parenttype": doctype.removesuffix(" Item"), "parent": ["in", parents]},
					pluck="parent_detail_docname",
				)
			)

		unpacked = {
			row.name: {"is_product_bundle": 0, "product_bundle": None}
			for row in rows
			if row.name not in packed
		}
		if unpacked:
			frappe.db.bulk_update(doctype, unpacked, update_modified=False)
