# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""Quantity per rack and bin in Inventory Bundle Entry.

A bin holds quantity only, so nothing here changes a Stock Ledger Entry or a valuation. The entries of
serial and batch bundles take the bin of their voucher row, and the rack of that bin. An item without
serial and batch nos gets a bundle of its own, linked to the voucher only.
"""

from collections import defaultdict

import frappe
from frappe import _, bold
from frappe.utils import create_batch, flt

from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.services.rack_and_bin_balance import (
	ENTRY,
	BinBalance,
	BinError,
	get_bins_of_serial_nos,
)
from erpnext.stock.services.rack_and_bin_bundles import (
	BIN_MOVE,
	cancel_plain_bundles,
	delete_bundle_rows,
	get_plain_bundle,
	get_plain_bundles,
	get_racks,
	insert_bundles,
)
from erpnext.stock.utils import get_combine_datetime, lock_bins


def is_rack_and_bin_enabled():
	return bool(frappe.get_single_value("Stock Settings", "enable_rack_and_bin"))


def get_row_bin(doctype, row, sle):
	"""Location of the voucher row for the warehouse of one of its ledger entries."""
	row = row.get("item_row") or row
	if doctype == "Stock Entry":
		return row.get("bin" if flt(sle.actual_qty) < 0 else "to_bin")

	return row.get("bin") if row.get("warehouse") in (None, sle.warehouse) else None


def is_bin_move(row):
	return bool(
		row.s_warehouse
		and row.s_warehouse == row.t_warehouse
		and (row.get("bin") or row.get("to_bin"))
		and is_rack_and_bin_enabled()
		and not has_dimension_change(row)
	)


def has_dimension_change(row):
	"""Such a row posts ledger entries, because the reports show the balance per dimension."""
	for dimension in get_inventory_dimensions():
		source = dimension.source_fieldname
		target = source if source.startswith("to_") else f"to_{source}"
		if row.get(target) and row.get(source) != row.get(target):
			return True

	return False


def cancel_untracked_bundles(voucher_type, voucher_no):
	"""Cancel the bundles that the cancelled ledger entries of a voucher do not cancel."""
	if is_rack_and_bin_enabled() or get_inventory_dimensions():
		cancel_plain_bundles(voucher_type, voucher_no)


def post_bins(sles, cancelled=False, skip_validation=False):
	"""Write the bins of the posted ledger entries of one voucher, and check the balance per bin."""
	if not sles or not is_rack_and_bin_enabled():
		return

	if not cancelled:
		BinPosting(sles).post()

	if skip_validation or frappe.flags.recreating_stock_ledger:
		return

	reduced = {
		(sle.item_code, sle.warehouse)
		for sle in sles
		if cancelled
		or sle.get("bin")
		or flt(sle.actual_qty) < 0
		or sle.voucher_type == "Stock Reconciliation"
	}
	bundles = [sle.inventory_bundle for sle in sles if sle.inventory_bundle]
	bundles += get_plain_bundles(sles[0].voucher_type, sles[0].voucher_no)
	BinBalance(reduced, bundles, get_posting_datetime(sles[0])).validate()


class BinPosting:
	def __init__(self, sles):
		self.sles = sles

	def post(self):
		serial_batch_sles, plain_sles = [], []
		for sle in self.sles:
			if is_serial_batch_item(sle.item_code):
				if sle.inventory_bundle:
					serial_batch_sles.append(sle)
			elif sle.get("bin"):
				plain_sles.append(sle)

		validate_bins(
			[
				(sle.bin, sle.warehouse, flt(sle.actual_qty) > 0)
				for sle in serial_batch_sles + plain_sles
				if sle.get("bin")
			]
		)
		self.set_bins_in_bundles(serial_batch_sles)
		# an entry with dimensions has a bundle already, with its bin
		dimensions = get_inventory_dimensions()
		insert_bundles(
			[
				get_plain_bundle(sle)
				for sle in plain_sles
				if not any(sle.get(dimension.fieldname) for dimension in dimensions)
			]
		)

	def set_bins_in_bundles(self, sles):
		bundles_by_bin = defaultdict(list)
		outward, counted = [], []
		for sle in sles:
			if sle.get("bin"):
				bundles_by_bin[sle.bin].append(sle.inventory_bundle)
			elif frappe.get_cached_value("Item", sle.item_code, "has_serial_no"):
				if flt(sle.actual_qty) < 0:
					outward.append(sle.inventory_bundle)
				elif sle.voucher_type == "Stock Reconciliation":
					counted.append(sle.inventory_bundle)

		racks = get_racks(bundles_by_bin)
		for bin_name, bundles in bundles_by_bin.items():
			set_bin({"parent": ("in", bundles)}, bin_name, racks.get(bin_name))

		self.keep_bins_of_serial_nos(outward, counted)
		for sle in sles:
			frappe.clear_document_cache("Inventory Bundle", sle.inventory_bundle)

	def keep_bins_of_serial_nos(self, outward, counted):
		"""A serial no leaves the bin it is in. A reconciliation counts it back into the same bin."""
		if not outward:
			return

		entries = frappe.get_all(
			ENTRY, filters={"parent": ("in", outward + counted)}, fields=["name", "serial_no"]
		)
		bins = get_bins_of_serial_nos([row.serial_no for row in entries])
		entries_by_bin = defaultdict(list)
		for row in entries:
			if bin_name := bins.get(row.serial_no):
				entries_by_bin[bin_name].append(row.name)

		racks = get_racks(entries_by_bin)
		for bin_name, names in entries_by_bin.items():
			for batch in create_batch(names, 1000):
				set_bin({"name": ("in", batch)}, bin_name, racks.get(bin_name))


class BinMoves:
	"""Stock Entry rows that move stock between bins of one warehouse. They post no ledger entry."""

	def __init__(self, doc):
		self.doc = doc
		self.rows = [row for row in doc.items if is_bin_move(row)]

	@property
	def item_warehouses(self):
		return {(row.item_code, row.s_warehouse) for row in self.rows}

	def post(self):
		if not self.rows:
			return

		lock_bins(self.item_warehouses)
		validate_bins(
			[
				(bin_name, row.s_warehouse, is_target)
				for row in self.rows
				for bin_name, is_target in (
					(row.bin, False),
					(row.to_bin, True),
				)
				if bin_name
			]
		)
		for row in self.rows:
			self.post_row(row)

		BinBalance(self.item_warehouses, self.get_bundles(), get_posting_datetime(self.doc)).validate()

	def post_row(self, row):
		bundle = get_plain_bundle(
			frappe._dict(
				item_code=row.item_code,
				warehouse=row.s_warehouse,
				company=self.doc.company,
				voucher_type=self.doc.doctype,
				voucher_no=self.doc.name,
				voucher_detail_no=row.name,
				actual_qty=0,
				posting_datetime=get_posting_datetime(self.doc),
			)
		)
		selected = self.get_selected_entries(row)
		sources = self.get_source_bins(row, selected)
		bundle.update(type_of_transaction=BIN_MOVE)
		bundle.entries = [
			frappe._dict(
				serial_no=entry.serial_no,
				batch_no=entry.batch_no,
				qty=sign * abs(entry.qty),
				bin=bin_name,
			)
			for entry in selected
			for sign, bin_name in (
				(-1, sources.get(entry.serial_no) or row.bin),
				(1, row.to_bin),
			)
		]
		if row.inventory_bundle:
			bundle.name = row.inventory_bundle
			delete_bundle_rows(row.inventory_bundle)

		insert_bundles([bundle])

	def get_selected_entries(self, row):
		if not is_serial_batch_item(row.item_code):
			return [frappe._dict(qty=row.transfer_qty)]

		entries = []
		if row.inventory_bundle:
			entries = frappe.get_all(
				ENTRY,
				filters={"parent": row.inventory_bundle, "qty": ("<", 0)},
				fields=["serial_no", "batch_no", "qty"],
				order_by="idx",
			)

		precision = frappe.get_precision(ENTRY, "qty")
		selected_qty = flt(sum(abs(entry.qty) for entry in entries), precision)
		if selected_qty != flt(row.transfer_qty, precision):
			frappe.throw(
				_("Row #{0}: Select serial or batch nos of Item {1} for a quantity of {2}.").format(
					row.idx, bold(row.item_code), bold(flt(row.transfer_qty, precision))
				),
				BinError,
			)

		return entries

	def get_source_bins(self, row, entries):
		if row.bin:
			return {}

		return get_bins_of_serial_nos([entry.serial_no for entry in entries if entry.serial_no])

	def get_bundles(self):
		return frappe.get_all(
			"Inventory Bundle",
			filters={
				"voucher_type": self.doc.doctype,
				"voucher_no": self.doc.name,
				"type_of_transaction": BIN_MOVE,
			},
			pluck="name",
		)

	def cancel(self):
		if not self.rows:
			return

		lock_bins(self.item_warehouses)
		cancel_plain_bundles(self.doc.doctype, self.doc.name)
		if not frappe.flags.recreating_stock_ledger:
			BinBalance(self.item_warehouses, self.get_bundles(), get_posting_datetime(self.doc)).validate()


def get_posting_datetime(doc):
	return get_combine_datetime(doc.posting_date, doc.posting_time)


def is_serial_batch_item(item_code):
	item = frappe.get_cached_value("Item", item_code, ["has_serial_no", "has_batch_no"], as_dict=True)
	return bool(item.has_serial_no or item.has_batch_no)


def validate_bins(bins):
	"""Check (bin, warehouse, is_inward) of each row."""
	if not bins:
		return

	details = {
		row.name: row
		for row in frappe.get_all(
			"Bin",
			filters={"name": ("in", list({bin_name for bin_name, *_rest in bins}))},
			fields=["name", "warehouse", "disabled", "rack"],
		)
	}
	racks = {row.rack for row in details.values() if row.rack}
	disabled_racks = (
		frappe.get_all("Rack", filters={"name": ("in", list(racks)), "disabled": 1}, pluck="name")
		if racks
		else []
	)
	for bin_name, warehouse, is_inward in bins:
		row = details.get(bin_name)
		if not row or row.warehouse != warehouse:
			frappe.throw(
				_("Bin {0} does not belong to Warehouse {1}.").format(bold(bin_name), bold(warehouse)),
				BinError,
			)
		if is_inward and row.disabled:
			frappe.throw(_("Bin {0} is disabled.").format(bold(bin_name)), BinError)
		if is_inward and row.rack in disabled_racks:
			frappe.throw(_("Rack {0} is disabled.").format(bold(row.rack)), BinError)


def set_bin(filters, bin_name, rack):
	frappe.db.set_value(ENTRY, filters, {"rack": rack, "bin": bin_name}, update_modified=False)
