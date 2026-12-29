from collections import defaultdict

import frappe
from frappe import _
from frappe.query_builder.functions import IfNull
from frappe.utils import flt
from pypika import Case

from .serial_batch import get_entry_target


def get_remaining_components(doc, sources):
	"""Load consumed parts once and deduct previous recoveries against their manufacture or work order."""
	if not sources:
		return {}

	se = frappe.qb.DocType("Stock Entry")
	item = frappe.qb.DocType("Stock Entry Detail")
	part = frappe.qb.DocType("Serial and Batch Entry")
	product = frappe.qb.DocType("Item")
	ledger = frappe.qb.DocType("Stock Ledger Entry")
	entries = list({entry for entry, _target in sources})
	manufacture = se.name.isin(entries)
	recovery = se.source_stock_entry.isin(entries)
	if doc.work_order:
		manufacture |= se.work_order == doc.work_order
		recovery |= se.work_order == doc.work_order

	rows = (
		frappe.qb.from_(se)
		.join(item)
		.on(item.parent == se.name)
		.join(product)
		.on(product.name == item.item_code)
		.join(ledger)
		.on((ledger.serial_and_batch_bundle == item.serial_and_batch_bundle) & (ledger.is_cancelled == 0))
		.join(part)
		.on(part.parent == item.serial_and_batch_bundle)
		.select(
			se.name,
			se.purpose,
			ledger.posting_datetime,
			ledger.creation,
			se.source_stock_entry,
			item.name.as_("row_name"),
			item.item_code,
			item.s_warehouse,
			part.serial_no,
			part.batch_no,
			part.qty,
			part.fg_serial_no,
			part.fg_batch_no,
			Case()
			.when((product.has_serial_no == 1) & (product.use_serial_no_wise_valuation == 0), item.basic_rate)
			.else_(part.incoming_rate)
			.as_("incoming_rate"),
		)
		.where(
			(se.docstatus == 1)
			& (se.name != doc.name)
			& (item.is_finished_item == 0)
			& (part.docstatus == 1)
			& (
				((se.purpose == "Manufacture") & manufacture & (IfNull(item.s_warehouse, "") != ""))
				| ((se.purpose == "Disassemble") & recovery & (IfNull(item.t_warehouse, "") != ""))
			)
		)
		# Match the order used to allocate whole units in get_stock_entry_data.
		.orderby(se.creation)
		.orderby(item.idx)
		.orderby(part.idx)
	).run(as_dict=True)

	made = get_fg_targets_made({row.name for row in rows if row.purpose == "Manufacture"})
	return remaining_by_item(rows, doc.source_stock_entry, made)


def remaining_by_item(rows, selected_source, made):
	consumed = defaultdict(list)
	returned = defaultdict(list)
	for row in rows:
		row.target = get_entry_target(row) if row.fg_serial_no or row.fg_batch_no else None
		row.qty = abs(flt(row.qty))
		if row.purpose == "Manufacture":
			consumed[row.item_code].append(row)
		else:
			key = (row.source_stock_entry or None, row.serial_no, row.batch_no, row.target)
			returned[key].append(row)

	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	for item_code, parts in consumed.items():
		if selected_source:
			# A recovery without a source may have used an identical part from a different run.
			# Reserve the selected run until the other runs' matching parts are exhausted.
			parts.sort(key=lambda part: part.name == selected_source)
			consumed[item_code] = [part for part in parts if part.name == selected_source]
		for part in parts:
			deduct_recoveries(part, returned, [part.target], precision)
		# an unmapped part was mapped when it was given back, to a finished good its entry made
		for part in parts:
			if not part.target:
				deduct_recoveries(part, returned, made.get(part.name, ()), precision)

	return {item: parts for item, parts in consumed.items() if parts}


def get_fg_targets_made(entries) -> dict:
	"""Finished good serial nos, or batch nos when they have none, that each Manufacture entry made."""
	if not entries:
		return {}

	sed = frappe.qb.DocType("Stock Entry Detail")
	sabb = frappe.qb.DocType("Serial and Batch Bundle")
	sabe = frappe.qb.DocType("Serial and Batch Entry")
	rows = (
		frappe.qb.from_(sed)
		.inner_join(sabb)
		.on(sed.serial_and_batch_bundle == sabb.name)
		.inner_join(sabe)
		.on(sabb.name == sabe.parent)
		.select(sed.parent, sabe.serial_no, sabe.batch_no)
		.where(
			sed.parent.isin(list(entries))
			& (sed.is_finished_item == 1)
			& (IfNull(sed.t_warehouse, "") != "")
			& (sabb.docstatus == 1)
		)
	).run(as_dict=True)

	made = defaultdict(set)
	for row in rows:
		target = ("fg_serial_no", row.serial_no) if row.serial_no else ("fg_batch_no", row.batch_no)
		made[row.parent].add(target)

	return made


def deduct_recoveries(part, returned, targets, precision):
	for target in targets:
		for source in (part.name, None):
			for recovery in returned.get((source, part.serial_no, part.batch_no, target), ()):
				if not part.qty:
					return
				# A Work Order reversal cannot have returned a part consumed by a later run.
				if recovery.creation < part.creation or recovery.posting_datetime < part.posting_datetime:
					continue
				recovered = min(recovery.qty, part.qty)
				part.qty = flt(part.qty - recovered, precision)
				recovery.qty = flt(recovery.qty - recovered, precision)


def allocate_components(row, parts, sources, made, available, warehouse, unit):
	"""Prefer recorded assignments, then unassigned parts from the selected production runs."""
	precision = row.precision("transfer_qty")
	remaining = flt(row.transfer_qty, precision)
	batches = dict(available.batch_nos)
	serials = set(available.serial_nos)
	targets = {target for _entry, target in sources}
	only_target = next(iter(targets)) if len(targets) == 1 else None
	selected = []

	def take(part, qty, target):
		nonlocal remaining
		if remaining <= 0 or part.qty <= 0 or qty <= 0:
			return
		if part.serial_no:
			if part.serial_no not in serials or qty < 1:
				return
			serials.remove(part.serial_no)
		elif part.batch_no:
			qty = min(qty, batches.get(part.batch_no, 0))

		qty = flt(min(qty, part.qty, remaining), precision)
		if qty <= 0:
			return

		if part.batch_no:
			batches[part.batch_no] = flt(batches.get(part.batch_no, 0) - qty, precision)
		selected.append((part, qty, target))
		part.qty = flt(part.qty - qty, precision)
		remaining = flt(remaining - qty, precision)

	by_source = defaultdict(list)
	# the parts of the row's own source row first, which have its rate
	for part in sorted(parts, key=lambda part: part.row_name != row.ste_detail):
		if part.qty and (not warehouse or part.s_warehouse == warehouse):
			by_source[(part.name, part.target)].append(part)

	# First give each selected identity its share. Then cover unequal assignments
	# before using any unassigned material.
	shares = get_component_shares(row, sources, unit)
	for key, share in shares.items():
		start = remaining
		for part in by_source[key]:
			take(part, flt(share - (start - remaining), precision), part.target)
		shares[key] = max(flt(share - (start - remaining), precision), 0)

	# within an entry, so that its mapped parts do not take the place of another entry's parts
	for key, share in shares.items():
		for other in sources:
			if other[0] != key[0]:
				continue
			for part in by_source[other]:
				start = remaining
				take(part, share, part.target)
				share = flt(share - (start - remaining), precision)
		shares[key] = share

	for (entry, target), share in shares.items():
		for part in by_source[entry, None]:
			start = remaining
			take(part, share, target if len(made.get(entry, ())) == 1 else only_target)
			share = flt(share - (start - remaining), precision)

	# a share that rounded to none, or that its entry can not cover, comes from the other entries selected
	for key in sources:
		for part in by_source[key]:
			take(part, remaining, part.target)
	for entry in {entry: None for entry, _target in [*sources, *by_source]}:
		for part in by_source[entry, None]:
			take(part, remaining, only_target)

	if remaining:
		frappe.throw(
			_(
				"Cannot return {0} of {1} without using parts mapped to another finished good. Check the mapping or take the finished goods apart together."
			).format(remaining, frappe.bold(row.item_code))
		)

	return selected


def get_component_shares(row, sources, unit):
	"""Round cumulative shares so that the last one includes the remainder."""
	total = sum(sources.values())
	shared = allocated = 0
	shares = {}
	for key, qty in sources.items():
		shared += qty
		to_date = row.transfer_qty * shared / total
		if unit:
			to_date = round(to_date / unit) * unit
		shares[key] = flt(to_date - allocated, row.precision("transfer_qty"))
		allocated = to_date
	return shares
