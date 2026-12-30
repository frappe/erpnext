# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""Quantity per rack and bin (Inventory Location) in Inventory Bundle Entry.

A location holds quantity only, so nothing here changes a Stock Ledger Entry or a valuation. The entries
of serial and batch bundles take the location of their voucher row. An item without serial and batch
nos gets a bundle of its own, linked to the voucher only. Stock without a location is not in a bin.
"""

from collections import defaultdict

import frappe
from frappe import _, bold
from frappe.utils import create_batch, flt

from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.services.inventory_location_balance import (
	ENTRY,
	InventoryLocationError,
	LocationBalance,
	get_locations_of_serial_nos,
)
from erpnext.stock.services.inventory_location_bundles import (
	LOCATION_MOVE,
	cancel_plain_bundles,
	delete_bundle_rows,
	get_plain_bundle,
	insert_bundles,
)
from erpnext.stock.utils import get_combine_datetime, lock_bins


def is_rack_and_bin_enabled():
	return bool(frappe.get_single_value("Stock Settings", "enable_rack_and_bin"))


def get_row_location(doctype, row, sle):
	"""Location of the voucher row for the warehouse of one of its ledger entries."""
	row = row.get("item_row") or row
	if doctype == "Stock Entry":
		return row.get("inventory_location" if flt(sle.actual_qty) < 0 else "to_inventory_location")

	return row.get("inventory_location") if row.get("warehouse") in (None, sle.warehouse) else None


def is_location_move(row):
	return bool(
		row.s_warehouse
		and row.s_warehouse == row.t_warehouse
		and (row.get("inventory_location") or row.get("to_inventory_location"))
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


def post_locations(sles, cancelled=False, skip_validation=False):
	"""Write the locations of the posted ledger entries of one voucher, and check the balance per location."""
	if not sles or not is_rack_and_bin_enabled():
		return

	if not cancelled:
		LocationPosting(sles).post()

	if skip_validation or frappe.flags.recreating_stock_ledger:
		return

	reduced = {
		(sle.item_code, sle.warehouse)
		for sle in sles
		if cancelled
		or sle.get("inventory_location")
		or flt(sle.actual_qty) < 0
		or sle.voucher_type == "Stock Reconciliation"
	}
	bundles = [sle.inventory_bundle for sle in sles if sle.inventory_bundle]
	LocationBalance(reduced, bundles).validate()


class LocationPosting:
	def __init__(self, sles):
		self.sles = sles

	def post(self):
		serial_batch_sles, plain_sles = [], []
		for sle in self.sles:
			if is_serial_batch_item(sle.item_code):
				if sle.inventory_bundle:
					serial_batch_sles.append(sle)
			elif sle.get("inventory_location"):
				plain_sles.append(sle)

		validate_locations(
			[
				(sle.inventory_location, sle.warehouse, flt(sle.actual_qty) > 0)
				for sle in serial_batch_sles + plain_sles
				if sle.get("inventory_location")
			]
		)
		self.set_locations_in_bundles(serial_batch_sles)
		# an entry with dimensions has a bundle already, with its location
		dimensions = get_inventory_dimensions()
		insert_bundles(
			[
				get_plain_bundle(sle)
				for sle in plain_sles
				if not any(sle.get(dimension.fieldname) for dimension in dimensions)
			]
		)

	def set_locations_in_bundles(self, sles):
		bundles_by_location = defaultdict(list)
		outward, counted = [], []
		for sle in sles:
			if sle.get("inventory_location"):
				bundles_by_location[sle.inventory_location].append(sle.inventory_bundle)
			elif frappe.get_cached_value("Item", sle.item_code, "has_serial_no"):
				if flt(sle.actual_qty) < 0:
					outward.append(sle.inventory_bundle)
				elif sle.voucher_type == "Stock Reconciliation":
					counted.append(sle.inventory_bundle)

		for location, bundles in bundles_by_location.items():
			set_location({"parent": ("in", bundles)}, location)

		self.keep_locations_of_serial_nos(outward, counted)
		for sle in sles:
			frappe.clear_document_cache("Inventory Bundle", sle.inventory_bundle)

	def keep_locations_of_serial_nos(self, outward, counted):
		"""A serial no leaves the bin it is in. A reconciliation counts it back into the same bin."""
		if not outward:
			return

		entries = frappe.get_all(
			ENTRY, filters={"parent": ("in", outward + counted)}, fields=["name", "serial_no"]
		)
		locations = get_locations_of_serial_nos([row.serial_no for row in entries])
		entries_by_location = defaultdict(list)
		for row in entries:
			if location := locations.get(row.serial_no):
				entries_by_location[location].append(row.name)

		for location, names in entries_by_location.items():
			for batch in create_batch(names, 1000):
				set_location({"name": ("in", batch)}, location)


class LocationMoves:
	"""Stock Entry rows that move stock between locations of one warehouse. They post no ledger entry."""

	def __init__(self, doc):
		self.doc = doc
		self.rows = [row for row in doc.items if is_location_move(row)]

	@property
	def item_warehouses(self):
		return {(row.item_code, row.s_warehouse) for row in self.rows}

	def post(self):
		if not self.rows:
			return

		lock_bins(self.item_warehouses)
		validate_locations(
			[
				(location, row.s_warehouse, is_target)
				for row in self.rows
				for location, is_target in (
					(row.inventory_location, False),
					(row.to_inventory_location, True),
				)
				if location
			]
		)
		for row in self.rows:
			self.post_row(row)

		LocationBalance(self.item_warehouses, self.get_bundles()).validate()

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
				posting_datetime=get_combine_datetime(self.doc.posting_date, self.doc.posting_time),
			)
		)
		selected = self.get_selected_entries(row)
		sources = self.get_source_locations(row, selected)
		bundle.update(type_of_transaction=LOCATION_MOVE)
		bundle.entries = [
			frappe._dict(
				serial_no=entry.serial_no,
				batch_no=entry.batch_no,
				qty=sign * abs(entry.qty),
				inventory_location=location,
			)
			for entry in selected
			for sign, location in (
				(-1, sources.get(entry.serial_no) or row.inventory_location),
				(1, row.to_inventory_location),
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
				InventoryLocationError,
			)

		return entries

	def get_source_locations(self, row, entries):
		if row.inventory_location:
			return {}

		return get_locations_of_serial_nos([entry.serial_no for entry in entries if entry.serial_no])

	def get_bundles(self):
		return frappe.get_all(
			"Inventory Bundle",
			filters={
				"voucher_type": self.doc.doctype,
				"voucher_no": self.doc.name,
				"type_of_transaction": LOCATION_MOVE,
			},
			pluck="name",
		)

	def cancel(self):
		if not self.rows:
			return

		lock_bins(self.item_warehouses)
		cancel_plain_bundles(self.doc.doctype, self.doc.name)
		if not frappe.flags.recreating_stock_ledger:
			LocationBalance(self.item_warehouses, self.get_bundles()).validate()


def is_serial_batch_item(item_code):
	item = frappe.get_cached_value("Item", item_code, ["has_serial_no", "has_batch_no"], as_dict=True)
	return bool(item.has_serial_no or item.has_batch_no)


def validate_locations(locations):
	"""Check (location, warehouse, is_inward) of each row."""
	if not locations:
		return

	details = {
		row.name: row
		for row in frappe.get_all(
			"Inventory Location",
			filters={"name": ("in", list({location for location, *_rest in locations}))},
			fields=["name", "warehouse", "disabled"],
		)
	}
	for location, warehouse, is_inward in locations:
		row = details.get(location)
		if not row or row.warehouse != warehouse:
			frappe.throw(
				_("Inventory Location {0} does not belong to Warehouse {1}.").format(
					bold(location), bold(warehouse)
				),
				InventoryLocationError,
			)
		if is_inward and row.disabled:
			frappe.throw(
				_("Inventory Location {0} is disabled.").format(bold(location)), InventoryLocationError
			)


def set_location(filters, location):
	frappe.db.set_value(ENTRY, filters, "inventory_location", location, update_modified=False)
