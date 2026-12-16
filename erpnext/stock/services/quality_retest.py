# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Periodic re-test of stored batches.

Industries like pharmaceuticals re-inspect stored stock on an interval. A
Periodic Quality Check declares the interval; this scheduler watches each
batch's next_quality_inspection_date and, when it arrives, auto-transfers the
batch into the Quality Control warehouse. From there the standard quarantine
machinery applies: a Quality Control Lot is minted, the stock is locked, and a
Quality Inspection decision releases or rejects it. The inspection decision
schedules the next re-test.
"""

import frappe
from frappe.utils import add_days, flt, getdate, today
from frappe.utils.nestedset import get_descendants_of

from erpnext.stock.services.quality_scope import inspection_template_for, records_for_item
from erpnext.stock.services.quality_tracking import get_row_batch_nos
from erpnext.stock.services.quality_warehouse import (
	get_quality_warehouse,
	is_quality_warehouse,
	is_transit_warehouse,
)


def get_periodic_check(item_code):
	check = next(iter(records_for_item("Periodic Quality Check", item_code)), None)
	if not check:
		return None
	return frappe._dict(
		name=check.name,
		inspection_template=inspection_template_for(check, item_code),
		inspection_basis="Sample",
		sample_size=check.sample_size,
		sample_size_is_percentage=check.sample_size_is_percentage,
		retest_interval_days=check.retest_interval_days,
	)


def clear_manual_retest_fields(doc):
	if not doc.flags.get("periodic_retest_transfer"):
		doc.is_periodic_retest_transfer = 0
		doc.periodic_quality_check = None


def is_due_retest_transfer(doc, row):
	"""Whether a row is the scheduler's transfer of due batches into their store's Quality Control Warehouse.

	Only the scheduler sets the re-test fields: validate clears them on any other save."""
	if doc.doctype != "Stock Entry" or not doc.get("is_periodic_retest_transfer"):
		return False
	if doc.purpose != "Material Transfer" or row.get("t_warehouse") != get_quality_warehouse(
		row.get("s_warehouse")
	):
		return False

	check = get_periodic_check(row.get("item_code"))
	if not check or check.name != doc.get("periodic_quality_check"):
		return False

	batches = get_row_batch_nos(row)
	if not batches:
		return False

	due_filters = {"name": ("in", list(batches)), "next_quality_inspection_date": ("<=", today())}
	return frappe.db.count("Batch", due_filters) == len(batches)


def items_with_periodic_checks():
	checks = frappe.get_all(
		"Periodic Quality Check",
		filters={"enabled": 1},
		fields=["apply_on", "item_code", "item_group"],
	)

	items = {check.item_code for check in checks if check.apply_on == "Item" and check.item_code}
	groups = {check.item_group for check in checks if check.apply_on == "Item Group" and check.item_group}
	for group in list(groups):
		groups.update(get_descendants_of("Item Group", group))

	if groups:
		items.update(frappe.get_all("Item", filters={"item_group": ("in", list(groups))}, pluck="name"))

	if not items:
		return set()

	return set(
		frappe.get_all(
			"Item",
			filters={"name": ("in", list(items)), "has_batch_no": 1, "disabled": 0},
			pluck="name",
		)
	)


def process_periodic_retests():
	"""Daily: initialise re-test dates and quarantine batches that are due."""
	current_date = getdate(today())

	for item_code in items_with_periodic_checks():
		check = get_periodic_check(item_code)
		if not check or not check.retest_interval_days:
			continue

		batches = frappe.get_all(
			"Batch",
			filters={"item": item_code, "disabled": 0},
			fields=["name", "manufacturing_date", "next_quality_inspection_date", "expiry_date", "creation"],
		)

		for batch in batches:
			if batch.expiry_date and getdate(batch.expiry_date) < current_date:
				continue

			if not batch.next_quality_inspection_date:
				base = batch.manufacturing_date or getdate(batch.creation)
				batch.next_quality_inspection_date = add_days(base, check.retest_interval_days)
				frappe.db.set_value(
					"Batch",
					batch.name,
					"next_quality_inspection_date",
					batch.next_quality_inspection_date,
					update_modified=False,
				)
				# no skip: a batch already past its computed date is due right now

			if getdate(batch.next_quality_inspection_date) <= current_date:
				quarantine_batch_for_retest(item_code, batch.name)


def quarantine_batch_for_retest(item_code, batch_no):
	"""Transfer a due batch into the Quality Control warehouse for re-inspection.

	The transfer mints the Quality Control Lot via the standard quarantine hook.
	The re-test date is cleared while the batch is under inspection — the
	inspection decision schedules the next one.
	"""
	from erpnext.stock.doctype.batch.batch import get_batch_qty
	from erpnext.stock.services.quality_quarantine import stamp_tracking_on_outward_row

	check = get_periodic_check(item_code)
	transferred = False
	for held in get_batch_qty(batch_no=batch_no) or []:
		warehouse, qty = held.get("warehouse"), flt(held.get("qty"))
		if qty <= 0 or is_quality_warehouse(warehouse) or is_transit_warehouse(warehouse):
			continue

		quality_warehouse = get_quality_warehouse(warehouse)
		if not quality_warehouse:
			continue  # not configured for this store; retried on the next run

		company = frappe.get_cached_value("Warehouse", warehouse, "company")
		transfer = frappe.new_doc("Stock Entry")
		transfer.purpose = "Material Transfer"
		transfer.stock_entry_type = "Material Transfer"
		transfer.company = company
		transfer.periodic_quality_check = check.name if check else None
		transfer.is_periodic_retest_transfer = 1
		transfer.flags.periodic_retest_transfer = True
		transfer_row = {
			"item_code": item_code,
			"qty": qty,
			"s_warehouse": warehouse,
			"t_warehouse": quality_warehouse,
		}
		stamp_tracking_on_outward_row(
			transfer_row,
			item_code=item_code,
			warehouse=warehouse,
			qty=qty,
			company=company,
			batch_no=batch_no,
		)
		transfer.append("items", transfer_row)
		transfer.flags.ignore_permissions = True
		transfer.insert()
		transfer.submit()
		transferred = True

	if transferred:
		frappe.db.set_value("Batch", batch_no, "next_quality_inspection_date", None, update_modified=False)

	return transferred


def schedule_next_retest(item_code, batch_no):
	"""Called when an inspection decision lands on a batch-carrying lot."""
	check = get_periodic_check(item_code)
	if check and check.retest_interval_days:
		frappe.db.set_value(
			"Batch",
			batch_no,
			"next_quality_inspection_date",
			add_days(today(), check.retest_interval_days),
			update_modified=False,
		)
