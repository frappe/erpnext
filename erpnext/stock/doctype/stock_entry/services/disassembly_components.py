from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt
from pypika import Case

from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.serial_batch_identity import SerialBatchIdentity

from .serial_batch import get_entry_target


def get_remaining_components(doc, sources):
	"""Consumed parts of each item less those of previous recoveries, and the finished goods each entry made."""
	if not sources:
		return {}, {}

	entries = get_production_entries(doc, sources)
	rows = [part for row in get_component_rows(entries) for part in get_parts(row)]
	made, gone = get_finished_goods(entries)
	return remaining_by_item(rows, doc.source_stock_entry, made, gone), made


def get_production_entries(doc, sources) -> list:
	"""The Manufacture entries, those of the same work order and the other disassemblies of them."""
	entries = {entry for entry, _target in sources}
	others = {"docstatus": 1, "name": ("!=", doc.name)}
	recoveries = {**others, "purpose": "Disassemble", "source_stock_entry": ("in", list(entries))}
	entries.update(frappe.get_all("Stock Entry", filters=recoveries, pluck="name"))
	if doc.work_order:
		same_order = {
			**others,
			"purpose": ("in", ["Manufacture", "Disassemble"]),
			"work_order": doc.work_order,
		}
		entries.update(frappe.get_all("Stock Entry", filters=same_order, pluck="name"))

	return list(entries)


def get_component_rows(entries) -> list:
	"""Serial / batch tracked parts that Manufacture entries consumed and Disassemble entries gave back."""
	se = frappe.qb.DocType("Stock Entry")
	item = frappe.qb.DocType("Stock Entry Detail")
	part = frappe.qb.DocType("Serial and Batch Entry")
	product = frappe.qb.DocType("Item")
	ledger = frappe.qb.DocType("Stock Ledger Entry")
	return (
		frappe.qb.from_(se)
		.join(item)
		.on(item.parent == se.name)
		.join(product)
		.on(product.name == item.item_code)
		.join(ledger)
		.on(
			(ledger.voucher_type == "Stock Entry")
			& (ledger.voucher_no == se.name)
			& (ledger.voucher_detail_no == item.name)
			& (ledger.is_cancelled == 0)
		)
		.left_join(part)
		.on(part.parent == item.serial_and_batch_bundle)
		.select(
			se.name,
			se.purpose,
			ledger.posting_datetime,
			ledger.creation,
			se.source_stock_entry,
			item.name.as_("row_name"),
			item.ste_detail.as_("source_row"),
			item.item_code,
			item.s_warehouse,
			item.serial_no.as_("row_serial_nos"),
			item.batch_no.as_("row_batch_no"),
			item.transfer_qty,
			item.basic_rate,
			part.name.as_("part"),
			part.serial_no,
			part.batch_no,
			part.qty,
			part.fg_serial_no,
			part.fg_batch_no,
			# negative for a recovery, whose additional costs are not part of the value consumed
			(item.additional_cost + item.landed_cost_voucher_amount - ledger.stock_value_difference).as_(
				"value_consumed"
			),
			Case()
			.when(
				(product.has_serial_no == 1) & (product.use_serial_no_wise_valuation == 0),
				item.basic_rate,
			)
			.else_(part.incoming_rate)
			.as_("incoming_rate"),
		)
		.where(
			se.name.isin(entries)
			& (item.is_finished_item == 0)
			& ((product.has_serial_no == 1) | (product.has_batch_no == 1))
			& (
				((se.purpose == "Manufacture") & (ledger.actual_qty < 0))
				| ((se.purpose == "Disassemble") & (ledger.actual_qty > 0))
			)
		)
		# Match the order used to allocate whole units in get_stock_entry_data.
		.orderby(se.creation)
		.orderby(item.idx)
		.orderby(part.idx)
	).run(as_dict=True)


def get_parts(row) -> list:
	"""The part of the row, or the ones in its serial / batch fields: rows posted before v15 have no bundle."""
	if row.part:
		return [row]

	part = frappe._dict(row, batch_no=row.row_batch_no, qty=row.transfer_qty, incoming_rate=row.basic_rate)
	serial_nos = SerialBatchIdentity("Serial No").resolve(
		row.item_code, get_serial_nos(row.row_serial_nos), ignore_permissions=True
	)
	return [frappe._dict(part, serial_no=serial_no, qty=1) for serial_no in serial_nos] or [part]


def remaining_by_item(rows, selected_source, made, gone=()):
	consumed = defaultdict(list)
	recoveries = defaultdict(list)
	returned = defaultdict(lambda: defaultdict(list))
	for row in rows:
		row.target = get_entry_target(row) if row.fg_serial_no or row.fg_batch_no else None
		row.qty = abs(flt(row.qty))
		if row.purpose == "Manufacture":
			consumed[row.item_code].append(row)
		else:
			row.taken_from = set()
			recoveries[row.item_code].append(row)
			returned[(row.serial_no, row.batch_no)][row.target].append(row)

	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	for item_code, parts in consumed.items():
		if selected_source:
			# A recovery without a source may have used an identical part from a different run.
			# Reserve the selected run until the other runs' matching parts are exhausted.
			parts.sort(key=lambda part: part.name == selected_source)
			consumed[item_code] = [part for part in parts if part.name == selected_source]
		# the row it was given back for, then any run before it, then one posted later but entered before
		for matches in (is_same_row, is_posted_before, is_entered_before):
			for part in parts:
				deduct_recoveries(part, returned, [part.target], precision, matches)
			# an unmapped part was mapped when it was given back, to a finished good its entry made
			for part in parts:
				if not part.target:
					deduct_recoveries(part, returned, made.get(part.name, ()), precision, matches)
		# or to one of another entry, whose own parts did not cover it. What is left after that was taken from a
		# part since deducted for a later recovery, so any identical part stands in for it
		for matches in (is_same_row, is_posted_before, is_entered_before, None):
			for part in parts:
				targets = [part.target] if part.target else None
				deduct_recoveries(part, returned, targets, precision, matches)
		# a part mapped only after it was given back, for another finished good or an unknown one
		for part in parts:
			deduct_recoveries(part, returned, None, precision)
		value_remaining_parts(parts, recoveries[item_code])
		# no finished good is left to give these back with
		for part in parts:
			if (part.name, part.target) in gone:
				part.target = None

	return {item: parts for item, parts in consumed.items() if parts}


def get_finished_goods(entries) -> tuple[dict, set]:
	"""Finished good serial nos, or batch nos when they have none, that each entry made, and the
	(entry, target) of those that disassemblies took apart in full."""
	sed = frappe.qb.DocType("Stock Entry Detail")
	sabb = frappe.qb.DocType("Serial and Batch Bundle")
	sabe = frappe.qb.DocType("Serial and Batch Entry")
	rows = (
		frappe.qb.from_(sed)
		.inner_join(sabb)
		.on(sed.serial_and_batch_bundle == sabb.name)
		.inner_join(sabe)
		.on(sabb.name == sabe.parent)
		.select(sed.parent, sabe.serial_no, sabe.batch_no, sabe.qty)
		.where(sed.parent.isin(entries) & (sed.is_finished_item == 1) & (sabb.docstatus == 1))
		.orderby(sabb.posting_datetime)
		.orderby(sabb.creation)
	).run(as_dict=True)

	made, left, made_last = defaultdict(set), defaultdict(float), {}
	for row in rows:
		target = ("fg_serial_no", row.serial_no) if row.serial_no else ("fg_batch_no", row.batch_no)
		left[target] += row.qty
		if row.qty > 0:
			made[row.parent].add(target)
			made_last[target] = row.parent

	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	gone = {
		(entry, target)
		for entry, targets in made.items()
		for target in targets
		# a serial no made again was taken apart before
		if flt(left[target], precision) <= 0 or (target[0] == "fg_serial_no" and made_last[target] != entry)
	}
	return made, gone


def is_same_row(part, recovery) -> bool:
	return bool(recovery.source_row) and recovery.source_row == part.row_name


def is_posted_before(part, recovery) -> bool:
	return is_entered_before(part, recovery) and part.posting_datetime <= recovery.posting_datetime


def is_entered_before(part, recovery) -> bool:
	"""A Work Order reversal cannot have returned a part consumed by a later run."""
	return part.creation <= recovery.creation


def value_remaining_parts(parts, recoveries):
	"""Set the balance of each part: the value its consumed row posted, less what was given back of it."""
	taken_from = defaultdict(set)
	for recovery in recoveries:
		taken_from[recovery.row_name] |= recovery.taken_from
	# a recovery by Work Order does not record the row it was given back from: the rows then share a balance
	by_row = all(recovery.source_row and not recovery.qty for recovery in recoveries) and all(
		len(rows) == 1 for rows in taken_from.values()
	)

	posted = {part.row_name: (part.row_name, part.value_consumed) for part in parts}
	posted.update(
		{row.row_name: (next(iter(taken_from[row.row_name]), None), row.value_consumed) for row in recoveries}
	)
	balances = defaultdict(lambda: frappe._dict(parts=[], value=0))
	for row_name, value in posted.values():
		balances[row_name if by_row else None].value += flt(value)
	for part in parts:
		part.balance = balances[part.row_name if by_row else None]
		part.balance.parts.append(part)

	unmatched = sum(recovery.qty for recovery in recoveries)
	for balance in balances.values():
		set_rates_left(balance, unmatched)


def set_rates_left(balance, unmatched):
	"""Keep the consumed rates, unless parts were given back at other rates than they were consumed at."""
	balance.value = max(balance.value, 0)
	quantity = sum(part.qty for part in balance.parts) - unmatched
	if flt(quantity, frappe.get_precision("Serial and Batch Entry", "qty")) <= 0:
		return

	expected = sum(part.qty * flt(part.incoming_rate) for part in balance.parts)
	# a smaller difference comes from the rounding of the posted values
	currency_unit = 10 ** -frappe.get_precision("Stock Entry Detail", "amount")
	if unmatched or not expected:
		# a recovery that matched no part leaves too many: any of them can be the ones left, so at one rate
		for part in balance.parts:
			part.incoming_rate = balance.value / quantity
	elif abs(balance.value - expected) > currency_unit:
		for part in balance.parts:
			part.incoming_rate = flt(part.incoming_rate) * balance.value / expected


def take_value(selected) -> float:
	"""Value of the parts at their rates, up to their balance. The parts that empty it take what is left."""
	precision = frappe.get_precision("Stock Entry Detail", "amount")
	amounts = defaultdict(float)
	for part, qty, _target in selected:
		amounts[id(part.balance)] += flt(part.incoming_rate) * qty

	total = 0
	for balance in get_balances(selected):
		amount = amounts[id(balance)]
		if amount > balance.value or not any(part.qty for part in balance.parts):
			amount = balance.value
		balance.value -= flt(amount, precision)
		total += amount
	return total


def get_balances(selected) -> list:
	return list({id(part.balance): part.balance for part, _qty, _target in selected}.values())


def deduct_recoveries(part, returned, targets, precision, matches=None):
	"""Take off what was given back of the same serial / batch no, for the targets only, if any are given."""
	by_target = returned.get((part.serial_no, part.batch_no), {})
	targets = by_target if targets is None else sorted(by_target.keys() & targets)
	recoveries = [recovery for target in targets for recovery in by_target[target]]
	for source in (part.name, None):
		for recovery in recoveries:
			if not part.qty:
				return
			if (recovery.source_stock_entry or None) != source or (matches and not matches(part, recovery)):
				continue
			recovered = min(recovery.qty, part.qty)
			part.qty = flt(part.qty - recovered, precision)
			recovery.qty = flt(recovery.qty - recovered, precision)
			recovery.taken_from.add(part.row_name)
			if not recovery.qty:
				by_target[recovery.target].remove(recovery)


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

	def get_target(entry):
		"""An unmapped part went into the only finished good its entry made."""
		targets = made.get(entry, ())
		return next(iter(targets)) if len(targets) == 1 else only_target

	by_source = defaultdict(list)
	# the parts of the row's own source row first, which have its rate
	for part in sorted(parts, key=lambda part: part.row_name != row.ste_detail):
		if part.qty and (not warehouse or part.s_warehouse == warehouse):
			by_source[(part.name, part.target)].append(part)

	# First give each selected identity its share. Then cover unequal assignments
	# before using any unassigned material.
	shares = get_component_shares(row, sources, unit)
	# A finished serial is taken apart in full: its parts come before the shares of the others.
	for key in sources:
		if key[1] and key[1][0] == "fg_serial_no":
			start = remaining
			for part in by_source[key]:
				take(part, part.qty, part.target)
			shares[key] = max(flt(shares[key] - (start - remaining), precision), 0)

	for key, share in shares.items():
		start = remaining
		for part in by_source[key]:
			take(part, flt(share - (start - remaining), precision), part.target)
		shares[key] = max(flt(share - (start - remaining), precision), 0)

	# within an entry, so that its mapped parts do not take the place of another entry's parts
	for key, share in shares.items():
		for other in sources:
			if share <= 0:
				break
			if other[0] != key[0]:
				continue
			for part in by_source[other]:
				start = remaining
				take(part, share, part.target)
				share = flt(share - (start - remaining), precision)
		shares[key] = share

	for (entry, _target), share in shares.items():
		for part in by_source[entry, None]:
			if share <= 0:
				break
			if not part.qty:
				continue
			start = remaining
			take(part, share, get_target(entry))
			share = flt(share - (start - remaining), precision)

	# a share that rounded to none, or that its entry can not cover, comes from the other entries selected:
	# those posted after a backdated disassembly have no share and come last
	for is_later in (False, True):
		keys = [key for key, qty in sources.items() if (not qty) == is_later]
		for key in keys:
			for part in by_source[key]:
				take(part, remaining, part.target)
		for entry in dict.fromkeys(entry for entry, _target in keys):
			for part in by_source[entry, None]:
				take(part, remaining, get_target(entry))
	for (_entry, target), candidates in by_source.items():
		if target is None:
			for part in candidates:
				take(part, remaining, only_target)

	if remaining:
		frappe.throw(
			_(
				"Cannot return {0} of {1}: the parts left are mapped to another finished good, or were already given back. Check the mapping or take the finished goods apart together."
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
