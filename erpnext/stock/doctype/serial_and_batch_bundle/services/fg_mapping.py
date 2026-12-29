from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt

from erpnext.stock.serial_batch_identity import SerialBatchIdentity


def keep_fg_mapping(doc):
	"""Give the entries that replace a draft bundle's entries the finished good mapping of the ones they replace.

	The bundle is rebuilt when the row qty changes or the serial / batch selector saves it.
	"""
	doc_before_save = doc.get_doc_before_save()
	if doc.docstatus != 0 or not doc_before_save:
		return

	kept = {row.name for row in doc.entries if not row.is_new()}
	replaced = [row for row in doc_before_save.entries if row.name not in kept]
	if not any(is_mapped(row) for row in replaced):
		return

	serial_nos = {row.serial_no: row for row in replaced if row.serial_no}
	batches = defaultdict(list)
	for row in replaced:
		if not row.serial_no:
			batches[row.batch_no].append(row)

	new_batch_rows = defaultdict(list)
	for row in doc.entries:
		if not row.is_new() or is_mapped(row):
			continue

		if row.serial_no in serial_nos:
			copy_fg_mapping(row, serial_nos[row.serial_no])
		elif not row.serial_no and row.batch_no in batches:
			new_batch_rows[row.batch_no].append(row)

	for batch_no, rows in new_batch_rows.items():
		keep_batch_fg_mapping(doc, batch_no, rows, batches[batch_no])


def keep_batch_fg_mapping(doc, batch_no, rows, replaced):
	"""Map the whole batch as before when all of it went into one finished good, else each part by its qty."""
	if len({get_fg_target(row) for row in replaced}) == 1:
		for row in rows:
			copy_fg_mapping(row, replaced[0])
		return

	parts = {}
	for row in replaced:
		parts.setdefault(get_part_qty(row), []).append(row)

	if sorted(get_part_qty(row) for row in rows) != sorted(get_part_qty(row) for row in replaced):
		# a rebuild gives the batch one entry: split it as before when its qty did not change
		if len(rows) == 1 and get_total_qty(rows) == get_total_qty(replaced):
			split_batch_row(doc, rows[0], replaced)
			return

		merge_batch_rows(doc, rows)
		frappe.msgprint(
			_(
				"Batch {0} was split between finished goods and its quantities changed, so split and map it again"
			).format(frappe.bold(SerialBatchIdentity("Batch").get_label(batch_no))),
			alert=True,
		)
		return

	for row in rows:
		copy_fg_mapping(row, parts[get_part_qty(row)].pop())


def merge_batch_rows(doc, rows):
	"""Keep one unmapped entry for the batch, as its parts no longer match the finished goods."""
	first, *rest = rows
	sign = 1 if doc.type_of_transaction == "Inward" else -1
	first.qty = flt(sign * sum(abs(flt(row.qty)) for row in rows), first.precision("qty"))
	for row in rest:
		doc.remove(row)


def split_batch_row(doc, first, replaced):
	"""Split the batch entry into the parts the batch had."""
	sign = 1 if doc.type_of_transaction == "Inward" else -1
	position = doc.entries.index(first)
	for idx, part in enumerate(replaced):
		row = first
		if idx:
			# parts follow the entry they were split from: entries are valued in order
			row = doc.append("entries", first.as_dict(no_default_fields=True))
			doc.entries.insert(position + idx, doc.entries.pop())
		row.qty = sign * abs(get_part_qty(part))
		copy_fg_mapping(row, part)

	for idx, row in enumerate(doc.entries, 1):
		row.idx = idx


def get_total_qty(rows):
	return flt(sum(abs(get_part_qty(row)) for row in rows), rows[0].precision("qty"))


def get_part_qty(row):
	return flt(row.qty, row.precision("qty"))


def copy_fg_mapping(row, replaced_row):
	row.fg_serial_no, row.fg_batch_no = get_fg_target(replaced_row)


def get_fg_target(row):
	return row.fg_serial_no, row.fg_batch_no


def is_mapped(row):
	return bool(row.fg_serial_no or row.fg_batch_no)
