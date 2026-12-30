# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _, bold
from frappe.query_builder.functions import Sum
from frappe.utils import create_batch, flt, get_link_to_form

from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos
from erpnext.stock.serial_batch_bundle.tracking_indexes import get_item_location_index
from erpnext.stock.serial_batch_identity import SerialBatchIdentity

ENTRY = "Inventory Bundle Entry"


class InventoryLocationError(frappe.ValidationError):
	pass


class LocationBalance:
	"""Checks the current stock in locations against the stock of the warehouse."""

	def __init__(self, item_warehouses, bundles):
		self.item_warehouses = item_warehouses
		self.bundles = bundles
		self.precision = frappe.get_precision(ENTRY, "qty")

	def validate(self):
		if not self.item_warehouses:
			return

		rows = self.get_balances()
		for row in rows:
			if row.qty < 0:
				self.throw_not_in_location(row)

		if rows:
			self.validate_warehouse_qty(rows)
			self.validate_batch_qty(rows)
			self.validate_serial_nos()
			validate_mixed_stock({row.inventory_location for row in rows if row.qty})

	def get_balances(self):
		entry = frappe.qb.DocType(ENTRY)
		items, warehouses = map(set, zip(*self.item_warehouses, strict=True))
		fields = ["item_code", "warehouse", "inventory_location"]
		if any(frappe.get_cached_value("Item", item_code, "has_batch_no") for item_code in items):
			fields.append("batch_no")

		query = get_location_qty_query(*fields).where(
			entry.item_code.isin(sorted(items)) & entry.warehouse.isin(sorted(warehouses))
		)
		# the optimizer can prefer the batch index, which is far slower for an item with many movements
		if frappe.db.db_type == "mariadb" and (index_name := get_item_location_index()):
			query = query.force_index(index_name)

		rows = run_with_lock(query)
		for row in rows:
			row.qty = flt(row.qty, self.precision)

		return [row for row in rows if (row.item_code, row.warehouse) in self.item_warehouses]

	def throw_not_in_location(self, row):
		batch = f" ({SerialBatchIdentity('Batch').get_label(row.batch_no)})" if row.batch_no else ""
		frappe.throw(
			_(
				"{0} more of Item {1} is needed in Inventory Location {2} to complete this transaction."
			).format(
				bold(-row.qty),
				bold(row.item_code) + batch,
				get_link_to_form("Inventory Location", row.inventory_location),
			),
			InventoryLocationError,
			title=_("Insufficient Stock in Inventory Location"),
		)

	def validate_warehouse_qty(self, rows):
		qty_in_locations = defaultdict(float)
		for row in rows:
			qty_in_locations[(row.item_code, row.warehouse)] += row.qty

		stock = {
			(row.item_code, row.warehouse): row.actual_qty
			for row in frappe.get_all(
				"Inventory Level",
				filters={
					"item_code": ("in", [item for item, _warehouse in qty_in_locations]),
					"warehouse": ("in", [warehouse for _item, warehouse in qty_in_locations]),
				},
				fields=["item_code", "warehouse", "actual_qty"],
			)
		}
		for (item_code, warehouse), qty in qty_in_locations.items():
			self.validate_total(qty, stock.get((item_code, warehouse)), item_code, warehouse)

	def validate_batch_qty(self, rows):
		"""Serial nos are checked one by one, so only items without them need this."""
		qty_in_locations = defaultdict(lambda: defaultdict(float))
		for row in rows:
			if row.batch_no and not frappe.get_cached_value("Item", row.item_code, "has_serial_no"):
				qty_in_locations[(row.item_code, row.warehouse)][row.batch_no] += row.qty

		for (item_code, warehouse), batches in qty_in_locations.items():
			batches = {batch_no: qty for batch_no, qty in batches.items() if flt(qty, self.precision) > 0}
			if not batches:
				continue

			stock = defaultdict(float)
			for row in get_auto_batch_nos(
				frappe._dict(
					item_code=item_code,
					warehouse=warehouse,
					batch_no=list(batches),
					for_stock_levels=True,
					ignore_reserved_stock=True,
					consider_negative_batches=True,
				)
			):
				stock[row.batch_no] += flt(row.qty)

			for batch_no, qty in batches.items():
				self.validate_total(qty, stock[batch_no], item_code, warehouse, batch_no)

	def validate_total(self, qty_in_locations, stock_qty, item_code, warehouse, batch_no=None):
		qty, stock_qty = flt(qty_in_locations, self.precision), flt(stock_qty, self.precision)
		if qty <= 0 or qty <= stock_qty:
			return

		batch = f" ({SerialBatchIdentity('Batch').get_label(batch_no)})" if batch_no else ""
		frappe.throw(
			_(
				"Inventory Locations of Warehouse {0} hold {1} of Item {2}, but only {3} would be left in the warehouse. Select the Inventory Location to take the stock from."
			).format(bold(warehouse), bold(qty), bold(item_code) + batch, bold(stock_qty)),
			InventoryLocationError,
			title=_("Inventory Location Required"),
		)

	def validate_serial_nos(self):
		if not self.bundles:
			return

		serial_nos = frappe.get_all(
			ENTRY,
			filters={"parent": ("in", self.bundles), "serial_no": ("is", "set")},
			pluck="serial_no",
			distinct=True,
		)
		for batch in create_batch(serial_nos, 1000):
			self.validate_serial_no_locations(batch)

	def validate_serial_no_locations(self, serial_nos):
		locations = defaultdict(list)
		for row in get_serial_no_balances(serial_nos):
			if row.qty < 0:
				self.throw_serial_no(row, _("Serial No {0} is not in Inventory Location {1}."))
			if row.qty > 0:
				locations[row.serial_no].append(row)

		if not locations:
			return

		warehouses = dict(
			frappe.get_all(
				"Serial No",
				filters={"name": ("in", list(locations))},
				fields=["name", "warehouse"],
				as_list=True,
			)
		)
		for serial_no, rows in locations.items():
			if len(rows) > 1 or rows[0].qty > 1 or rows[0].warehouse != warehouses.get(serial_no):
				self.throw_serial_no(rows[0], _("Serial No {0} is already in Inventory Location {1}."))

	def throw_serial_no(self, row, message):
		frappe.throw(
			message.format(
				bold(SerialBatchIdentity("Serial No").get_label(row.serial_no)),
				get_link_to_form("Inventory Location", row.inventory_location),
			),
			InventoryLocationError,
		)


def validate_mixed_stock(locations):
	if not locations:
		return

	table = frappe.qb.DocType("Inventory Location")
	# locked, because vouchers of different items can fill one location at the same time
	rules = (
		frappe.qb.from_(table)
		.select(table.name, table.allow_mixed_items, table.allow_mixed_batches)
		.where(table.name.isin(sorted(locations)))
		.where((table.allow_mixed_items == 0) | (table.allow_mixed_batches == 0))
		.orderby(table.name)
		.for_update()
	).run(as_dict=True)
	if not rules:
		return

	items, batches = defaultdict(set), defaultdict(set)
	entry = frappe.qb.DocType(ENTRY)
	fields = ["inventory_location", "item_code"]
	if any(not rule.allow_mixed_batches for rule in rules):
		fields.append("batch_no")

	query = get_location_qty_query(*fields).where(
		entry.inventory_location.isin([rule.name for rule in rules])
	)
	precision = frappe.get_precision(ENTRY, "qty")
	for row in run_with_lock(query):
		if flt(row.qty, precision) > 0:
			items[row.inventory_location].add(row.item_code)
			batches[row.inventory_location].add((row.item_code, row.batch_no))

	for rule in rules:
		if not rule.allow_mixed_items and len(items[rule.name]) > 1:
			frappe.throw(
				_("Inventory Location {0} can hold only one item, but it would hold {1}.").format(
					get_link_to_form("Inventory Location", rule.name),
					bold(", ".join(sorted(items[rule.name]))),
				),
				InventoryLocationError,
			)
		if not rule.allow_mixed_batches and len(batches[rule.name]) > len(items[rule.name]):
			frappe.throw(
				_("Inventory Location {0} can hold only one batch of an item.").format(
					get_link_to_form("Inventory Location", rule.name)
				),
				InventoryLocationError,
			)


def get_location_qty_query(*group_by):
	"""Group in the order of an index, then the database does not have to sort the entries."""
	entry = frappe.qb.DocType(ENTRY)
	return (
		frappe.qb.from_(entry)
		.select(*(entry[field] for field in group_by), Sum(entry.qty).as_("qty"))
		.where(entry.inventory_location.isnotnull() & (entry.docstatus == 1) & (entry.is_cancelled == 0))
		.groupby(*(entry[field] for field in group_by))
	)


def get_serial_no_balances(serial_nos):
	entry = frappe.qb.DocType(ENTRY)
	return (
		get_location_qty_query("serial_no", "inventory_location", "warehouse").where(
			entry.serial_no.isin(serial_nos)
		)
	).run(as_dict=True)


def get_locations_of_serial_nos(serial_nos):
	return {
		row.serial_no: row.inventory_location
		for batch in create_batch(serial_nos, 1000)
		for row in get_serial_no_balances(batch)
		if row.qty > 0
	}


def run_with_lock(query):
	"""Read the latest entries, a snapshot of the transaction can be older than its row locks.
	Postgres stops such a transaction, and cannot lock grouped rows."""
	if frappe.db.db_type != "mariadb":
		return query.run(as_dict=True)

	sql, params = query.walk()
	return frappe.db.sql(f"{sql} LOCK IN SHARE MODE", params, as_dict=True)
