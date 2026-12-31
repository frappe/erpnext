# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import flt, now

from erpnext.stock.serial_batch_bundle.entry_valuation import delete_valuation

ENTRY = "Inventory Bundle Entry"
BIN_MOVE = "Bin Move"
BUNDLE_FIELDS = (
	"name",
	"company",
	"item_code",
	"item_name",
	"item_group",
	"has_serial_no",
	"has_batch_no",
	"warehouse",
	"type_of_transaction",
	"total_qty",
	"voucher_type",
	"voucher_no",
	"voucher_detail_no",
	"posting_datetime",
)
# an entry takes these from its bundle
SHARED_FIELDS = (
	"item_code",
	"warehouse",
	"type_of_transaction",
	"voucher_type",
	"voucher_no",
	"voucher_detail_no",
	"posting_datetime",
)
ENTRY_FIELDS = ("serial_no", "batch_no", "qty", "rack", "bin")


def get_plain_bundle(sle):
	item = frappe.get_cached_value(
		"Item", sle.item_code, ["item_name", "item_group", "has_serial_no", "has_batch_no"], as_dict=True
	)
	return frappe._dict(
		name=sle.name or frappe.generate_hash(length=20),
		company=sle.company,
		item_code=sle.item_code,
		warehouse=sle.warehouse,
		type_of_transaction="Inward" if flt(sle.actual_qty) > 0 else "Outward",
		total_qty=flt(sle.actual_qty),
		voucher_type=sle.voucher_type,
		voucher_no=sle.voucher_no,
		voucher_detail_no=sle.voucher_detail_no,
		posting_datetime=sle.posting_datetime,
		entries=[frappe._dict(qty=sle.actual_qty, bin=sle.get("bin"))],
		**item,
	)


def insert_bundles(bundles, extra_fields=()):
	"""Insert submitted bundles that hold bins and dimensions only. The voucher has checked the stock already."""
	if not bundles:
		return

	set_racks([entry for bundle in bundles for entry in bundle.entries])
	timestamp, user = now(), frappe.session.user
	audit_fields = ("creation", "modified", "owner", "modified_by", "docstatus")
	audit_values = (timestamp, timestamp, user, user, 1)
	frappe.db.bulk_insert(
		"Inventory Bundle",
		[*audit_fields, *BUNDLE_FIELDS],
		[(*audit_values, *(bundle.get(field) for field in BUNDLE_FIELDS)) for bundle in bundles],
	)
	frappe.db.bulk_insert(
		ENTRY,
		[
			*audit_fields,
			"name",
			"parent",
			"parenttype",
			"parentfield",
			"idx",
			"is_outward",
			*SHARED_FIELDS,
			*ENTRY_FIELDS,
			*extra_fields,
		],
		[
			(
				*audit_values,
				frappe.generate_hash(length=10),
				bundle.name,
				"Inventory Bundle",
				"entries",
				idx,
				int(entry.qty < 0),
				*(bundle.get(field) for field in SHARED_FIELDS),
				*(entry.get(field) for field in (*ENTRY_FIELDS, *extra_fields)),
			)
			for bundle in bundles
			for idx, entry in enumerate(bundle.entries, start=1)
		],
	)


def set_racks(entries):
	racks = get_racks({entry.bin for entry in entries if entry.get("bin")})
	for entry in entries:
		entry.rack = racks.get(entry.get("bin"))


def get_racks(bins):
	if not bins:
		return {}

	return dict(
		frappe.get_all("Bin", filters={"name": ("in", list(bins))}, fields=["name", "rack"], as_list=True)
	)


def delete_bundle_rows(bundle):
	"""A move row replaces its selection of serial and batch nos by the move itself."""
	frappe.db.delete(ENTRY, {"parent": bundle})
	frappe.db.delete("Inventory Bundle", {"name": bundle})
	delete_valuation([bundle])
	frappe.clear_document_cache("Inventory Bundle", bundle)


def get_plain_bundles(voucher_type, voucher_no):
	"""The bundles that no Stock Ledger Entry links: items without serial and batch nos, and moves."""
	bundle = frappe.qb.DocType("Inventory Bundle")
	return (
		frappe.qb.from_(bundle)
		.select(bundle.name)
		.where((bundle.voucher_type == voucher_type) & (bundle.voucher_no == voucher_no))
		.where(
			(bundle.type_of_transaction == BIN_MOVE)
			| ((bundle.has_serial_no == 0) & (bundle.has_batch_no == 0))
		)
	).run(pluck=True)


def cancel_plain_bundles(voucher_type, voucher_no):
	bundles = get_plain_bundles(voucher_type, voucher_no)
	if not bundles:
		return

	values = {"docstatus": 2, "is_cancelled": 1}
	frappe.db.set_value("Inventory Bundle", {"name": ("in", bundles)}, values)
	frappe.db.set_value(ENTRY, {"parent": ("in", bundles)}, values)
