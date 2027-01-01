from collections import defaultdict
from math import ceil

import frappe
from frappe import _
from frappe.query_builder.functions import Coalesce
from frappe.utils import cint, cstr, escape_html, flt, nowdate

from erpnext.manufacturing.doctype.bom.bom import get_backflush_based_on
from erpnext.stock.serial_batch_bundle import (
	SerialBatchCreation,
	add_picked_batches,
	get_serial_batch_list_from_item,
	get_serial_or_batch_items,
)
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.utils import get_combine_datetime

from .stock_entry_base import BaseStockEntry


class StockEntrySABB(BaseStockEntry):
	def make_serial_and_batch_bundle_for_outward(self):
		serial_or_batch_items = get_serial_or_batch_items(self.doc.items)
		if not serial_or_batch_items:
			return

		serial_nos, batch_nos = self.get_serial_batch_fields_for_subcontracting_inward()
		already_picked_serial_nos = []
		already_picked_batches = frappe._dict()

		for row in self.doc.items:
			if row.use_serial_batch_fields or not row.s_warehouse:
				continue
			if row.item_code not in serial_or_batch_items:
				continue

			bundle_doc = self._create_or_update_bundle_for_row(
				row, serial_nos, batch_nos, already_picked_serial_nos, already_picked_batches
			)
			if not bundle_doc:
				continue

			self.add_picked_entries(bundle_doc, already_picked_serial_nos, already_picked_batches)
			row.serial_and_batch_bundle = bundle_doc.name

	def add_picked_entries(self, bundle_doc, already_picked_serial_nos, already_picked_batches):
		already_picked_serial_nos.extend(entry.serial_no for entry in bundle_doc.entries if entry.serial_no)
		add_picked_batches(already_picked_batches, bundle_doc.entries)

	def _create_or_update_bundle_for_row(
		self, row, serial_nos, batch_nos, already_picked_serial_nos, already_picked_batches
	):
		if is_bundle_resized(row):
			return SerialBatchCreation(
				{
					"item_code": row.item_code,
					"warehouse": row.s_warehouse,
					"serial_and_batch_bundle": row.serial_and_batch_bundle,
					"type_of_transaction": "Outward",
					"ignore_serial_nos": already_picked_serial_nos,
					"already_picked_batches": already_picked_batches,
					"qty": row.transfer_qty * -1,
				}
			).update_serial_and_batch_entries(
				serial_nos=serial_nos.get(row.name), batch_nos=batch_nos.get(row.name)
			)

		if not row.serial_and_batch_bundle and frappe.get_single_value(
			"Stock Settings", "auto_create_serial_and_batch_bundle_for_outward"
		):
			return SerialBatchCreation(
				{
					"item_code": row.item_code,
					"warehouse": row.s_warehouse,
					"posting_datetime": get_combine_datetime(self.doc.posting_date, self.doc.posting_time),
					"voucher_type": self.doc.doctype,
					"voucher_detail_no": row.name,
					"qty": row.transfer_qty * -1,
					"ignore_serial_nos": already_picked_serial_nos,
					"already_picked_batches": already_picked_batches,
					"type_of_transaction": "Outward",
					"company": self.doc.company,
					"do_not_submit": True,
				}
			).make_serial_and_batch_bundle(
				serial_nos=serial_nos.get(row.name), batch_nos=batch_nos.get(row.name)
			)

		return None

	def get_serial_batch_fields_for_subcontracting_inward(self):
		serial_nos, batch_nos = frappe._dict(), frappe._dict()
		if self.doc.purpose not in [
			"Return Raw Material to Customer",
			"Subcontracting Delivery",
			"Subcontracting Return",
		]:
			return serial_nos, batch_nos

		reserved = self.get_reserved_entries_by_scio_detail()
		self.take_bundled_entries(reserved)
		# a resized bundle is picked again, so its row takes from reserved like a row without one
		rows = [
			(row, get_entered_serial_nos_and_batch(row))
			for row in self.doc.items
			if not row.serial_and_batch_bundle or is_bundle_resized(row)
		]
		# rows with serial nos entered take first, then rows with a batch, so other rows do not take those
		for row, entered in sorted(rows, key=lambda pair: (not pair[1][0], not pair[1][1])):
			serial_nos_list, batch_nos_list = take_reserved_entries(
				reserved[row.scio_detail], row.transfer_qty, *entered
			)

			if len(batch_nos_list) > 1:
				row.use_serial_batch_fields = 0

			if row.use_serial_batch_fields:
				if serial_nos_list and not row.serial_no:
					row.serial_no = "\n".join(
						SerialBatchIdentity("Serial No").get_numbers(row.item_code, serial_nos_list)
					)
				if batch_nos_list and not row.batch_no:
					row.batch_no = next(iter(batch_nos_list.keys()))

			serial_nos[row.name], batch_nos[row.name] = serial_nos_list, batch_nos_list

		return serial_nos, batch_nos

	def get_reserved_entries_by_scio_detail(self):
		"""Reserved serial and batch entries of the inward order rows, with the qty each can still give."""
		reserved = defaultdict(list)
		scio_details = list({row.scio_detail for row in self.doc.items if row.scio_detail})
		if not scio_details:
			return reserved

		table = frappe.qb.DocType("Stock Reservation Entry")
		child_table = frappe.qb.DocType("Serial and Batch Entry")
		only_pending = self.doc.purpose != "Subcontracting Return"
		available = child_table.qty - child_table.delivered_qty if only_pending else child_table.delivered_qty
		query = (
			frappe.qb.from_(table)
			.join(child_table)
			.on(table.name == child_table.parent)
			.select(
				table.voucher_detail_no,
				child_table.serial_no,
				child_table.batch_no,
				available.as_("available"),
			)
			.where((table.docstatus == 1) & table.voucher_detail_no.isin(scio_details) & (available > 0))
			.orderby(table.creation)
			.orderby(child_table.idx)
		)

		for entry in query.run(as_dict=True):
			reserved[entry.voucher_detail_no].append(entry)

		return reserved

	def take_bundled_entries(self, reserved):
		"""Take from reserved what rows with a bundle of the row qty already hold."""
		rows = {
			row.serial_and_batch_bundle: row
			for row in self.doc.items
			if row.serial_and_batch_bundle and not is_bundle_resized(row)
		}
		if not rows:
			return

		for entry in frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": ["in", list(rows)]},
			fields=["parent", "serial_no", "batch_no", "qty"],
			order_by="idx",
		):
			take_reserved_entries(
				reserved[rows[entry.parent].scio_detail],
				abs(entry.qty),
				[entry.serial_no] if entry.serial_no else None,
				entry.batch_no,
			)

	def get_available_reserved_materials(self):
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_reserved_materials,
		)

		voucher_no = self.doc.work_order or self.doc.subcontracting_order
		reserved_entries = get_reserved_materials(voucher_no)
		if not reserved_entries:
			return {}

		itemwise_serial_batch_qty = frappe._dict()

		for d in reserved_entries:
			key = (d.item_code, d.warehouse)
			if key not in itemwise_serial_batch_qty:
				itemwise_serial_batch_qty[key] = frappe._dict(
					{
						"serial_no": [],
						"batch_no": defaultdict(float),
						"batchwise_sn": defaultdict(list),
					}
				)

			details = itemwise_serial_batch_qty[key]
			if d.batch_no:
				details.batch_no[d.batch_no] += d.qty
				if d.serial_no:
					details.batchwise_sn[d.batch_no].append(d.serial_number)
			elif d.serial_no:
				details.serial_no.append(d.serial_number)

		return itemwise_serial_batch_qty

	def set_serial_batch_based_on_reservation(self):
		if self.doc.work_order and frappe.get_cached_value(
			"Work Order", self.doc.work_order, "reserve_stock"
		):
			skip_transfer = frappe.get_cached_value("Work Order", self.doc.work_order, "skip_transfer")
			backflush_based_on = get_backflush_based_on(self.doc.bom_no)

			if (
				self.doc.purpose not in ["Material Transfer for Manufacture"]
				and backflush_based_on != "BOM"
				and not skip_transfer
			):
				return

		reservation_entries = self.get_available_reserved_materials()
		if not reservation_entries:
			return

		new_items_to_add = []
		for d in self.doc.items:
			if d.serial_and_batch_bundle or d.serial_no or d.batch_no:
				continue

			key = (d.item_code, d.s_warehouse)
			if details := reservation_entries.get(key):
				self._apply_batch_reservation_to_item(d, details, new_items_to_add)
				d.use_serial_batch_fields = 1

		for new_row in new_items_to_add:
			self.doc.append("items", new_row)

		self._sort_and_reindex_items()

	def _apply_batch_reservation_to_item(self, d, details, new_items_to_add):
		original_qty = d.qty
		if batches := details.get("batch_no"):
			original_qty = self._distribute_batches_to_item(
				d, batches, details, new_items_to_add, original_qty
			)
			if original_qty > 0 and d.batch_no:
				self._make_unreserved_row(d, new_items_to_add, original_qty)
		if details.get("serial_no"):
			d.serial_no = "\n".join(details.get("serial_no")[: cint(d.qty)])

	def _distribute_batches_to_item(self, d, batches, details, new_items_to_add, original_qty):
		for batch_no, qty in batches.items():
			if original_qty <= 0:
				break
			if qty <= 0:
				continue
			qty = min(qty, original_qty)
			if d.batch_no:
				self._make_overflow_batch_row(d, batches, details, new_items_to_add, batch_no, qty)
			else:
				self._assign_batch_to_item(d, batches, details, batch_no, qty)
			original_qty -= qty
		return original_qty

	def _make_overflow_batch_row(self, d, batches, details, new_items_to_add, batch_no, qty):
		new_row = frappe.copy_doc(d)
		new_row.update({"name": None, "use_serial_batch_fields": 1})
		self._assign_batch_to_item(new_row, batches, details, batch_no, qty)
		new_items_to_add.append(new_row)

	def _make_unreserved_row(self, d, new_items_to_add, qty):
		new_row = frappe.copy_doc(d)
		new_row.update({"name": None, "batch_no": None, "serial_no": None, "qty": qty})
		new_items_to_add.append(new_row)

	def _assign_batch_to_item(self, d, batches, details, batch_no, qty):
		d.batch_no = batch_no
		d.qty = qty
		batches[batch_no] -= qty
		if details.get("batchwise_sn"):
			d.serial_no = "\n".join(details.get("batchwise_sn")[batch_no][: cint(qty)])

	def _sort_and_reindex_items(self):
		sorted_items = sorted(self.doc.items, key=lambda x: x.item_code)
		if self.doc.purpose == "Manufacture":
			# ensure finished item at last
			sorted_items = sorted(sorted_items, key=lambda x: cstr(x.t_warehouse))

		for idx, row in enumerate(sorted_items, start=1):
			row.idx = idx

		self.doc.set("items", sorted_items)


def is_bundle_resized(row):
	"""The row has a bundle whose total qty is not the row qty."""
	return bool(row.serial_and_batch_bundle) and abs(row.transfer_qty) != abs(
		frappe.get_cached_value("Serial and Batch Bundle", row.serial_and_batch_bundle, "total_qty")
	)


def get_entered_serial_nos_and_batch(row):
	"""Serial nos and batch entered on a row that uses the serial and batch fields."""
	if not row.use_serial_batch_fields:
		return None, None

	serial_nos, batches = get_serial_batch_list_from_item(row)
	return serial_nos or None, batches[0] if batches else None


def take_reserved_entries(entries, qty, serial_nos=None, batch_no=None):
	"""Take serial nos and batch qty up to qty from reserved entries, only of serial_nos / batch_no if given."""
	taken_serial_nos, taken_batches = [], frappe._dict()
	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	for entry in entries:
		if flt(qty, precision) <= 0:
			break
		if flt(entry.available, precision) <= 0 or entry.serial_no in taken_serial_nos:
			continue
		if (serial_nos and entry.serial_no not in serial_nos) or (batch_no and entry.batch_no != batch_no):
			continue

		entry_qty = min(entry.available, qty)
		entry.available -= entry_qty
		qty -= entry_qty
		if entry.serial_no:
			taken_serial_nos.append(entry.serial_no)
		if entry.batch_no:
			taken_batches[entry.batch_no] = taken_batches.get(entry.batch_no, 0) + entry_qty

	return taken_serial_nos, taken_batches


def create_serial_and_batch_bundle(parent_doc, row, child, type_of_transaction=None):
	item_details = frappe.get_cached_value(
		"Item", child.item_code, ["has_serial_no", "has_batch_no"], as_dict=1
	)
	if not (item_details.has_serial_no or item_details.has_batch_no):
		return
	doc = _make_bundle_doc(parent_doc, child, type_of_transaction or "Inward")
	_populate_bundle_entries(doc, row, child)
	if not doc.entries:
		return None
	return doc.insert(ignore_permissions=True).name


def _make_bundle_doc(parent_doc, child, type_of_transaction):
	return frappe.get_doc(
		{
			"doctype": "Serial and Batch Bundle",
			"voucher_type": "Stock Entry",
			"company": parent_doc.company,
			"item_code": child.item_code,
			"warehouse": child.warehouse,
			"type_of_transaction": type_of_transaction,
			"posting_date": parent_doc.posting_date,
			"posting_time": parent_doc.posting_time,
		}
	)


def _populate_bundle_entries(doc, row, child):
	precision = frappe.get_precision("Stock Entry Detail", "qty")
	if row.serial_nos and row.batches_to_be_consume:
		_append_serial_batch_entries(doc, row, child, precision)
	elif row.serial_nos:
		doc.has_serial_no = 1
		for serial_no in row.serial_nos:
			doc.append("entries", {"serial_no": serial_no, "warehouse": row.warehouse, "qty": -1})
	elif row.batches_to_be_consume:
		_append_batch_entries(doc, row)


def _append_serial_batch_entries(doc, row, child, precision):
	doc.has_serial_no = 1
	doc.has_batch_no = 1
	batchwise_serial_nos = get_batchwise_serial_nos(child.item_code, row)
	for batch_no, qty in row.batches_to_be_consume.items():
		while flt(qty, precision) > 0:
			qty -= 1
			doc.append(
				"entries",
				{
					"batch_no": batch_no,
					"serial_no": batchwise_serial_nos.get(batch_no).pop(0),
					"warehouse": row.warehouse,
					"qty": -1,
				},
			)


def _append_batch_entries(doc, row):
	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	doc.has_batch_no = 1
	for batch_no, qty in row.batches_to_be_consume.items():
		if flt(qty, precision) > 0:
			doc.append(
				"entries", {"batch_no": batch_no, "warehouse": row.warehouse, "qty": flt(qty, precision) * -1}
			)


def get_batchwise_serial_nos(item_code, row):
	batchwise_serial_nos = {}

	for batch_no in row.batches_to_be_consume:
		serial_nos = frappe.get_all(
			"Serial No",
			filters={"item_code": item_code, "batch_no": batch_no, "name": ("in", row.serial_nos)},
			fields=["name", "serial_no"],
		)

		if serial_nos:
			serial_nos = sorted(serial_nos, key=lambda serial: serial.serial_no)
			batchwise_serial_nos[batch_no] = [serial.name for serial in serial_nos]

	return batchwise_serial_nos


@frappe.whitelist()
def get_expired_batch_items():
	frappe.has_permission("Batch", "read", throw=True)
	expired_batches = get_expired_batches()
	if not expired_batches:
		return []

	rows = _enrich_expired_batches_with_stock(expired_batches)
	permitted_warehouses = set(
		frappe.get_list(
			"Warehouse", filters={"name": ("in", list({row.warehouse for row in rows}))}, pluck="name"
		)
	)
	return [row for row in rows if row.warehouse in permitted_warehouses]


def _enrich_expired_batches_with_stock(expired_batches):
	from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos

	expired_batches_stock = get_auto_batch_nos(
		frappe._dict({"batch_no": list(expired_batches.keys()), "for_stock_levels": True})
	)
	for row in expired_batches_stock:
		row.update(expired_batches.get(row.batch_no))
	return expired_batches_stock


def get_expired_batches():
	data = frappe.get_list(
		"Batch",
		filters=[["expiry_date", "<", nowdate()], ["expiry_date", "is", "set"], ["disabled", "=", 0]],
		fields=["item", "name as batch_no", "stock_uom"],
		limit_page_length=0,
	)

	if not data:
		return []

	expired_batches = frappe._dict()
	for row in data:
		expired_batches[row.batch_no] = row

	return expired_batches


FG_MAPPING_VOUCHERS = ("Stock Entry", "Subcontracting Receipt")


@frappe.whitelist()
def get_fg_mapping(stock_entry: str):
	return get_voucher_fg_mapping("Stock Entry", stock_entry)


@frappe.whitelist()
def set_fg_mapping(stock_entry: str, mapping: str | dict):
	set_voucher_fg_mapping("Stock Entry", stock_entry, mapping)


@frappe.whitelist(methods=["GET"])
def get_voucher_fg_mapping(voucher_type: str, voucher_no: str):
	doc = get_voucher_for_fg_mapping(voucher_type, voucher_no, "read")

	return {
		"fg_values": get_voucher_fg_values(doc),
		"raw_materials": get_voucher_raw_materials(doc),
	}


@frappe.whitelist(methods=["POST"])
def set_voucher_fg_mapping(voucher_type: str, voucher_no: str, mapping: str | dict):
	"""Link raw material serial / batch entries to the finished good serial / batch they went into.

	mapping: {raw material Serial and Batch Entry name: target}, where target is
	{"fg_field": "fg_serial_no" / "fg_batch_no", "value": ...}, or just the value when it is unambiguous
	A "qty" in the target is the entry qty the caller saw, to refuse a batch split meanwhile.
	"""
	# locked, so that a submit meanwhile does not get its mapping overwritten
	doc = get_voucher_for_fg_mapping(voucher_type, voucher_no, "write", for_update=True)
	mapping = frappe.parse_json(mapping) or {}
	if not isinstance(mapping, dict):
		frappe.throw(_("Mapping must be a dictionary of raw material entries to finished goods"))

	fg_values = get_voucher_fg_values(doc)
	fg_targets = get_fg_targets_by_group(fg_values)
	labels = {row.value: row.label for row in fg_values}
	if not fg_targets:
		frappe.throw(_("{0} has no serial / batch tracked finished good").format(doc.name))

	# only bundle rows that belong to this entry can be changed: draft rows before submit, and after submit
	# only the rows left unmapped, as auto created bundles get their raw material rows on submit
	# rows are locked after submit, so a mapping saved meanwhile by someone else is seen and reported
	is_submitted = doc.docstatus == 1
	raw_materials = {
		row.name: row
		for row in get_voucher_raw_materials(doc, draft_only=not is_submitted, for_update=is_submitted)
	}

	entries_by_fg_target = defaultdict(list)
	splits = {}
	for entry_name, target in mapping.items():
		row = raw_materials.get(entry_name)
		if not row:
			frappe.throw(
				_("Row {0} is not a raw material serial / batch entry of {1}").format(
					frappe.bold(escape_html(cstr(entry_name))), doc.name
				)
			)

		if isinstance(target, list):
			splits[entry_name] = target
			continue

		validate_entry_qty(row, target)
		# a supplied material of a subcontracting receipt goes into the finished goods of its own row
		fg_target = get_fg_target(target, fg_targets.get(row.group, ()), doc.name, labels)
		if is_submitted:
			if row.fg_serial_no or row.fg_batch_no:
				frappe.throw(
					_(
						"Raw material {0} is already mapped and can't be changed after {1} is submitted"
					).format(frappe.bold(row.serial_no or row.batch_no), doc.name)
				)

			if not fg_target[1]:
				continue

		entries_by_fg_target[fg_target].append(entry_name)

	validate_split_batches(raw_materials.values(), entries_by_fg_target, skip=splits)

	sabe = frappe.qb.DocType("Serial and Batch Entry")
	for (fg_field, fg_value), entry_names in entries_by_fg_target.items():
		query = (
			frappe.qb.update(sabe)
			.set(sabe.fg_serial_no, fg_value if fg_field == "fg_serial_no" else None)
			.set(sabe.fg_batch_no, fg_value if fg_field == "fg_batch_no" else None)
			.where(sabe.name.isin(entry_names))
		)

		if is_submitted:
			query = query.set(sabe.fg_mapped_after_submit, 1).where(
				(Coalesce(sabe.fg_serial_no, "") == "") & (Coalesce(sabe.fg_batch_no, "") == "")
			)

		query.run()

	# split after the other entries are remapped, as saving a bundle checks the parts against them
	parts_by_bundle = defaultdict(dict)
	for entry_name, target in splits.items():
		row = raw_materials[entry_name]
		parts_by_bundle[row.parent][entry_name] = get_split_parts(
			doc, row, target, fg_targets.get(row.group, ()), is_submitted, labels
		)

	for bundle_name, parts_by_entry in parts_by_bundle.items():
		split_bundle_entries(bundle_name, parts_by_entry)


def set_fg_mapping_on_submit(doc):
	"""Check the draft mapping and map the remaining raw materials to finished goods, in order.

	Serialized raw materials are shared by the qty of each finished good serial / batch. A batch raw material
	is only mapped when there is a single finished good, otherwise it stays linked to all of them. The order
	based mapping can be turned off in Stock Settings; the mapping entered in draft is always kept.
	"""
	if doc.doctype == "Stock Entry" and doc.purpose not in ("Manufacture", "Repack"):
		return

	if doc.get("is_return"):
		return

	fg_targets_by_group = get_fg_targets_by_group(get_voucher_fg_values(doc))
	raw_materials = get_voucher_raw_materials(doc)
	if not raw_materials:
		return

	rows_by_item = defaultdict(list)
	for row in raw_materials:
		fg_targets = fg_targets_by_group.get(row.group, {})
		target = ("fg_serial_no", row.fg_serial_no) if row.fg_serial_no else ("fg_batch_no", row.fg_batch_no)
		if target[1] and target not in fg_targets:
			frappe.throw(
				_(
					"Raw material {0} is mapped to {1}, which is not a finished good of this entry. Map it again, or remove the raw material row and add it again."
				).format(
					get_serial_batch_label(row.serial_no, row.batch_no),
					get_serial_batch_label(row.fg_serial_no, row.fg_batch_no),
				)
			)

		row.fg_target = target if target[1] else None
		rows_by_item[(row.group, row.item_code)].append(row)

	if not frappe.get_single_value("Stock Settings", "auto_map_raw_materials_to_finished_goods"):
		return

	entries_by_fg_target = defaultdict(list)
	for (group, _item_code), rows in rows_by_item.items():
		fg_targets = fg_targets_by_group.get(group)
		if not fg_targets:
			continue

		shares = get_fg_shares(fg_targets, len(rows))
		mapped_count = defaultdict(int)
		mapped_batches = set()
		for row in rows:
			if row.fg_target:
				mapped_count[row.fg_target] += 1
				if not row.serial_no:
					mapped_batches.add((row.parent, row.batch_no))

		for row in rows:
			# A split can have one blank part. Do not duplicate its sibling's target.
			if row.fg_target or (
				not row.serial_no and (len(fg_targets) > 1 or (row.parent, row.batch_no) in mapped_batches)
			):
				continue

			target = next((t for t in fg_targets if mapped_count[t] < shares[t]), None)
			if target:
				mapped_count[target] += 1
				entries_by_fg_target[target].append(row.name)

	sabe = frappe.qb.DocType("Serial and Batch Entry")
	for (fg_field, fg_value), entry_names in entries_by_fg_target.items():
		(frappe.qb.update(sabe).set(sabe[fg_field], fg_value).where(sabe.name.isin(entry_names))).run()


def get_serial_batch_label(serial_no, batch_no):
	"""Physical serial no, or batch no without one, for messages."""
	return frappe.bold(
		SerialBatchIdentity("Serial No").get_label(serial_no)
		or SerialBatchIdentity("Batch").get_label(batch_no)
	)


def get_fg_target(target, fg_targets, stock_entry, labels=None):
	"""Resolve a mapping target to (fg_field, value); (None, None) clears the mapping.

	labels: serial / batch numbers of the voucher's finished goods, to name one of another row
	"""
	if isinstance(target, dict):
		fg_field, value = target.get("fg_field"), target.get("value")
	else:
		fg_field, value = None, target

	if not value:
		return None, None

	matches = [(field, val) for field, val in fg_targets if val == value and fg_field in (None, field)]
	if not matches:
		number = (labels or {}).get(cstr(value), value)
		frappe.throw(
			_("{0} is not a finished good serial / batch this raw material can be mapped to in {1}").format(
				frappe.bold(escape_html(cstr(number))), stock_entry
			)
		)

	if len(matches) > 1:
		frappe.throw(
			_("{0} is both a finished good serial no and batch no in {1}, please specify which one").format(
				frappe.bold(escape_html(cstr(value))), stock_entry
			)
		)

	return matches[0]


def get_fg_shares(fg_targets, count):
	"""How many of count serial nos each finished good can take: its share by qty, rounded up so that every
	serial no gets one. Auto Assign in fg_mapping_dialog.js follows the same rule."""
	total_qty = sum(fg_targets.values())
	# rounded to 9 decimals first, so that a float error does not add a serial no
	return {target: ceil(flt(count * qty / total_qty, 9)) for target, qty in fg_targets.items()}


def validate_entry_qty(row, target):
	if not isinstance(target, dict) or "qty" not in target:
		return

	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	if flt(target["qty"], precision) != flt(abs(row.qty), precision):
		frappe.throw(
			_("The quantity of batch {0} has changed. Open the mapping again.").format(
				frappe.bold(SerialBatchIdentity("Batch").get_label(row.batch_no))
			)
		)


def validate_split_batches(raw_materials, entries_by_fg_target, skip=()):
	"""Each part of a batch split between finished goods must go into a different finished good.

	Entries in skip are split again, and the bundle checks their parts when it is saved.
	"""
	new_targets = {name: target for target, names in entries_by_fg_target.items() for name in names}
	seen = set()
	for row in raw_materials:
		if row.serial_no or not row.batch_no or row.name in skip:
			continue

		target = new_targets.get(row.name) or get_entry_target(row)
		key = (row.parent, row.batch_no, target if target[1] else None)
		if key in seen:
			frappe.throw(
				_("Batch {0} is split between finished goods, so map each part to a different one").format(
					frappe.bold(SerialBatchIdentity("Batch").get_label(row.batch_no))
				)
			)

		seen.add(key)


def get_entry_target(row):
	return ("fg_serial_no", row.fg_serial_no) if row.fg_serial_no else ("fg_batch_no", row.fg_batch_no)


def get_split_parts(doc, row, splits, fg_targets, is_submitted, labels=None):
	"""(fg target, qty) of each part a draft batch entry is split into, one part per finished good.

	splits: [{"target": target as in set_voucher_fg_mapping, "qty": qty}]
	"""
	if is_submitted or row.serial_no or not row.batch_no:
		frappe.throw(_("Only a batch of a draft entry can be split between finished goods"))

	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	splits = [
		(
			get_fg_target(split.get("target"), fg_targets, doc.name, labels),
			flt(split.get("qty"), precision),
		)
		for split in splits
	]
	entry_qty, total_qty = abs(flt(row.qty)), sum(qty for _target, qty in splits)
	if any(qty <= 0 for _target, qty in splits) or flt(total_qty, precision) != flt(entry_qty, precision):
		frappe.throw(
			_("The split quantities of batch {0} must add up to {1}").format(
				frappe.bold(SerialBatchIdentity("Batch").get_label(row.batch_no)), entry_qty
			)
		)

	# digits of the entry beyond the precision stay in the last part, so that the bundle keeps its quantity
	fg_target, qty = splits[-1]
	splits[-1] = (fg_target, flt(qty + entry_qty - total_qty, 9))
	return splits


def split_bundle_entries(bundle_name, parts_by_entry):
	"""Replace each split batch entry of the bundle with one entry per part, and save the bundle once."""
	bundle = frappe.get_doc("Serial and Batch Bundle", bundle_name)
	entries = []
	for entry in list(bundle.entries):
		entries.append(entry)
		sign = -1 if flt(entry.qty) < 0 else 1
		for idx, ((fg_field, fg_value), qty) in enumerate(parts_by_entry.get(entry.name, ())):
			part = entry if idx == 0 else bundle.append("entries", entry.as_dict(no_default_fields=True))
			if idx:
				entries.append(part)
			part.update(
				{
					"qty": sign * qty,
					"fg_serial_no": fg_value if fg_field == "fg_serial_no" else None,
					"fg_batch_no": fg_value if fg_field == "fg_batch_no" else None,
				}
			)

	# parts follow the entry they were split from: entries are valued in order
	bundle.entries = entries
	for idx, entry in enumerate(entries, 1):
		entry.idx = idx

	bundle.save()


def get_fg_targets_by_group(fg_values):
	"""Finished good targets with their qty, in order, per group: a subcontracting receipt row, or the whole
	stock entry."""
	fg_targets = defaultdict(dict)
	for row in fg_values:
		fg_targets[row.group][(row.fg_field, row.value)] = row.qty

	return fg_targets


def get_voucher_fg_values(doc):
	if doc.doctype == "Subcontracting Receipt":
		from erpnext.subcontracting.doctype.subcontracting_receipt.services.fg_mapping import (
			get_receipt_fg_values,
		)

		return get_receipt_fg_values(doc.name)

	return get_fg_values(doc.name, is_disassembly_entry(doc))


def get_voucher_raw_materials(doc, draft_only=False, for_update=False):
	if doc.doctype == "Subcontracting Receipt":
		from erpnext.subcontracting.doctype.subcontracting_receipt.services.fg_mapping import (
			get_supplied_material_entries,
		)

		entries = get_supplied_material_entries(doc.name, draft_only, for_update)
	else:
		entries = get_raw_material_entries(doc.name, draft_only, for_update, is_disassembly_entry(doc))

	# two rows can use one bundle, so an entry can come twice
	return list({row.name: row for row in entries}.values())


def is_disassembly_entry(doc):
	return doc.doctype == "Stock Entry" and doc.purpose == "Disassemble"


def get_voucher_for_fg_mapping(voucher_type, voucher_no, permission_type, for_update=False):
	if voucher_type not in FG_MAPPING_VOUCHERS:
		frappe.throw(_("Finished good mapping is not supported for {0}").format(_(voucher_type)))

	doc = frappe.get_doc(voucher_type, voucher_no, for_update=for_update)
	doc.check_permission(permission_type)

	if voucher_type == "Stock Entry" and doc.purpose not in ("Manufacture", "Repack", "Disassemble"):
		frappe.throw(
			_("Finished good mapping is only allowed for Manufacture, Repack and Disassemble entries")
		)

	# a disassembly makes the bundles of its parts on submit
	if is_disassembly_entry(doc) and doc.docstatus == 0:
		frappe.throw(_("Map the parts of a disassembly to its finished goods once it is submitted"))

	if doc.get("is_return"):
		frappe.throw(_("Finished good mapping is not allowed for a return"))

	# mapped on draft, then fixed on submit; raw materials left unmapped can still be mapped after submit
	if doc.docstatus == 2:
		frappe.throw(_("Finished good mapping can't be changed for a cancelled entry"))

	return doc


def get_fg_values(stock_entry, is_disassembly=False):
	"""Serial nos of serialized finished goods and batch nos of the other batch tracked finished goods: the
	ones made, or taken apart by a disassembly."""
	sed = frappe.qb.DocType("Stock Entry Detail")
	sabb = frappe.qb.DocType("Serial and Batch Bundle")
	sabe = frappe.qb.DocType("Serial and Batch Entry")
	serial_no = frappe.qb.DocType("Serial No")
	batch = frappe.qb.DocType("Batch")

	fg_entries = (
		frappe.qb.from_(sed)
		.inner_join(sabb)
		.on(sed.serial_and_batch_bundle == sabb.name)
		.inner_join(sabe)
		.on(sabb.name == sabe.parent)
		.left_join(serial_no)
		.on(sabe.serial_no == serial_no.name)
		.left_join(batch)
		.on(sabe.batch_no == batch.name)
		.select(
			sed.name.as_("detail_name"),
			sed.item_code,
			sed.stock_uom,
			sabe.serial_no,
			sabe.batch_no,
			sabe.qty,
			serial_no.serial_no.as_("serial_no_label"),
			batch.batch_id.as_("batch_no_label"),
		)
		.where(
			(sed.parent == stock_entry)
			& (sed.is_finished_item == 1)
			& (Coalesce(sed.s_warehouse if is_disassembly else sed.t_warehouse, "") != "")
			& get_own_bundle_condition(sabb, "Stock Entry", stock_entry)
		)
		.orderby(sed.idx)
		.orderby(sabe.idx)
	).run(as_dict=True)

	fg_values = group_fg_values(fg_entries)
	# quantities in different stock UOMs can't be compared, so every finished good gets the same share
	if len({row.stock_uom for row in fg_entries}) > 1:
		for row in fg_values:
			row.qty = 1

	return fg_values


def group_fg_values(fg_entries):
	"""One target per finished good serial no, or batch no of a finished good without serial nos."""
	serialized_rows = {row.detail_name for row in fg_entries if row.serial_no}

	fg_values = {}
	for row in fg_entries:
		if row.detail_name in serialized_rows:
			value, label, fg_field = row.serial_no, row.serial_no_label, "fg_serial_no"
		else:
			value, label, fg_field = row.batch_no, row.batch_no_label, "fg_batch_no"

		# a serial no and a batch no can share a name, so keep them apart
		# the label is the physical serial / batch number, the name can be a hash
		key = (fg_field, value, row.group)
		if value and key not in fg_values:
			fg_values[key] = frappe._dict(
				value=value,
				label=label or value,
				fg_field=fg_field,
				item_code=row.item_code,
				serial_no=row.serial_no,
				batch_no=row.batch_no,
				group=row.group,
				qty=0,
			)
		if value:
			fg_values[key].qty += abs(flt(row.qty))

	return list(fg_values.values())


def get_raw_material_entries(stock_entry, draft_only=False, for_update=False, is_disassembly=False):
	"""Serial and batch entries of the raw materials consumed, or the parts a disassembly gives back."""
	sed = frappe.qb.DocType("Stock Entry Detail")
	# raw materials go out of a warehouse, the parts a disassembly gives back come into one
	warehouse, other_warehouse = sed.s_warehouse, sed.t_warehouse
	if is_disassembly:
		warehouse, other_warehouse = other_warehouse, warehouse
	sabb = frappe.qb.DocType("Serial and Batch Bundle")
	sabe = frappe.qb.DocType("Serial and Batch Entry")

	query = (
		frappe.qb.from_(sed)
		.inner_join(sabb)
		.on(sed.serial_and_batch_bundle == sabb.name)
		.inner_join(sabe)
		.on(sabb.name == sabe.parent)
		.select(
			sabe.name,
			sabe.parent,
			sed.item_code,
			sed.item_name,
			sabe.serial_no,
			sabe.batch_no,
			sabe.qty,
			sabe.fg_serial_no,
			sabe.fg_batch_no,
		)
		.where(
			(sed.parent == stock_entry)
			& (sed.is_finished_item == 0)
			& (Coalesce(warehouse, "") != "")
			& (Coalesce(other_warehouse, "") == "")
			& get_own_bundle_condition(sabb, "Stock Entry", stock_entry)
		)
		.orderby(sed.idx)
		.orderby(sabe.idx)
	)

	if draft_only:
		query = query.where((sabb.docstatus == 0) & (sabe.docstatus == 0))

	if for_update:
		query = query.for_update()

	return query.run(as_dict=True)


def get_own_bundle_condition(sabb, voucher_type, voucher_no):
	"""Bundles of this voucher; a draft bundle is linked to its voucher only when the voucher is saved."""
	return (sabb.voucher_type == voucher_type) & (Coalesce(sabb.voucher_no, "").isin(["", voucher_no]))
