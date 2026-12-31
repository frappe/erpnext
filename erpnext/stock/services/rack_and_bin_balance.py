# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _, bold
from frappe.query_builder import Criterion, Order
from frappe.query_builder.functions import Max, Sum
from frappe.utils import create_batch, flt, get_link_to_form
from pypika.analytics import Sum as RunningSum

from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos
from erpnext.stock.serial_batch_bundle.tracking_indexes import get_item_bin_index
from erpnext.stock.serial_batch_identity import SerialBatchIdentity

ENTRY = "Inventory Bundle Entry"
KEY_FIELDS = ("item_code", "warehouse", "bin", "batch_no")


class BinError(frappe.ValidationError):
	pass


class BinBalance:
	"""Checks the current stock in bins against the stock of the warehouse."""

	def __init__(self, item_warehouses, bundles, posting_datetime):
		self.item_warehouses = item_warehouses
		self.bundles = bundles
		self.posting_datetime = posting_datetime
		self.precision = frappe.get_precision(ENTRY, "qty")

	def validate(self):
		if not self.item_warehouses:
			return

		rows = self.get_balances()
		for row in rows:
			if row.qty < 0:
				self.throw_not_in_bin(row)

		if rows:
			self.validate_warehouse_qty(rows)
			self.validate_batch_qty(rows)
			self.validate_serial_nos()
			self.validate_later_balances(rows)
			validate_mixed_stock({row.bin for row in rows if row.qty})

	def get_balances(self):
		entry = frappe.qb.DocType(ENTRY)
		items, warehouses = map(set, zip(*self.item_warehouses, strict=True))
		fields = ["item_code", "warehouse", "bin"]
		if any(frappe.get_cached_value("Item", item_code, "has_batch_no") for item_code in items):
			fields.append("batch_no")

		query = get_bin_qty_query(*fields).where(
			entry.item_code.isin(sorted(items)) & entry.warehouse.isin(sorted(warehouses))
		)
		# the optimizer can prefer the batch index, which is far slower for an item with many movements
		if frappe.db.db_type == "mariadb" and (index_name := get_item_bin_index()):
			query = query.force_index(index_name)

		rows = run_with_lock(query)
		for row in rows:
			row.qty = flt(row.qty, self.precision)

		return [row for row in rows if (row.item_code, row.warehouse) in self.item_warehouses]

	def validate_later_balances(self, rows):
		"""A backdated voucher must not make the qty of a bin negative on a later date."""
		current_qty = {get_bin_key(row): row.qty for row in rows}
		for keys in create_batch(self.get_changed_keys(), 100):
			condition = Criterion.any([get_key_condition(key) for key in keys])
			for row in get_highest_later_qty(
				KEY_FIELDS, condition, self.posting_datetime, get_item_bin_index()
			):
				qty = flt(current_qty.get(get_bin_key(row), 0) - row.later_qty, self.precision)
				if qty < 0:
					self.throw_not_in_bin(row.update(qty=qty), is_backdated=True)

	def get_changed_keys(self):
		if not self.bundles:
			return []

		entries = frappe.get_all(
			ENTRY,
			filters={"parent": ("in", self.bundles), "bin": ("is", "set")},
			fields=list(KEY_FIELDS),
			distinct=True,
		)
		return [row for row in entries if (row.item_code, row.warehouse) in self.item_warehouses]

	def throw_not_in_bin(self, row, is_backdated=False):
		batch = f" ({SerialBatchIdentity('Batch').get_label(row.batch_no)})" if row.batch_no else ""
		message = _("{0} more of Item {1} is needed in Bin {2} to complete this transaction.")
		if is_backdated:
			message = _(
				"{0} more of Item {1} is needed in Bin {2} on the posting date, or on a later date, to complete this transaction."
			)

		frappe.throw(
			message.format(
				bold(-row.qty),
				bold(row.item_code) + batch,
				get_link_to_form("Bin", row.bin),
			),
			BinError,
			title=_("Insufficient Stock in Bin"),
		)

	def validate_warehouse_qty(self, rows):
		qty_in_bins = defaultdict(float)
		for row in rows:
			qty_in_bins[(row.item_code, row.warehouse)] += row.qty

		stock = {
			(row.item_code, row.warehouse): row.actual_qty
			for row in frappe.get_all(
				"Inventory Level",
				filters={
					"item_code": ("in", [item for item, _warehouse in qty_in_bins]),
					"warehouse": ("in", [warehouse for _item, warehouse in qty_in_bins]),
				},
				fields=["item_code", "warehouse", "actual_qty"],
			)
		}
		for (item_code, warehouse), qty in qty_in_bins.items():
			self.validate_total(qty, stock.get((item_code, warehouse)), item_code, warehouse)

	def validate_batch_qty(self, rows):
		"""Serial nos are checked one by one, so only items without them need this."""
		qty_in_bins = defaultdict(lambda: defaultdict(float))
		for row in rows:
			if row.batch_no and not frappe.get_cached_value("Item", row.item_code, "has_serial_no"):
				qty_in_bins[(row.item_code, row.warehouse)][row.batch_no] += row.qty

		for (item_code, warehouse), batches in qty_in_bins.items():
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

	def validate_total(self, qty_in_bins, stock_qty, item_code, warehouse, batch_no=None):
		qty, stock_qty = flt(qty_in_bins, self.precision), flt(stock_qty, self.precision)
		if qty <= 0 or qty <= stock_qty:
			return

		batch = f" ({SerialBatchIdentity('Batch').get_label(batch_no)})" if batch_no else ""
		frappe.throw(
			_(
				"Bins of Warehouse {0} hold {1} of Item {2}, but only {3} would be left in the warehouse. Select the Bin to take the stock from."
			).format(bold(warehouse), bold(qty), bold(item_code) + batch, bold(stock_qty)),
			BinError,
			title=_("Bin Required"),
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
			self.validate_serial_no_bins(batch)

	def validate_serial_no_bins(self, serial_nos):
		bins = defaultdict(list)
		balances = get_serial_no_balances(serial_nos)
		self.validate_later_serial_no_balances(serial_nos, balances)
		for row in balances:
			if row.qty < 0:
				self.throw_serial_no(row, _("Serial No {0} is not in Bin {1}."))
			if row.qty > 0:
				bins[row.serial_no].append(row)

		if not bins:
			return

		warehouses = dict(
			frappe.get_all(
				"Serial No",
				filters={"name": ("in", list(bins))},
				fields=["name", "warehouse"],
				as_list=True,
			)
		)
		for serial_no, rows in bins.items():
			if len(rows) > 1 or rows[0].qty > 1 or rows[0].warehouse != warehouses.get(serial_no):
				self.throw_serial_no(rows[0], _("Serial No {0} is already in Bin {1}."))

	def validate_later_serial_no_balances(self, serial_nos, balances):
		current_qty = {(row.serial_no, row.bin): row.qty for row in balances}
		condition = frappe.qb.DocType(ENTRY).serial_no.isin(serial_nos)
		for row in get_highest_later_qty(("serial_no", "bin"), condition, self.posting_datetime):
			if flt(current_qty.get((row.serial_no, row.bin), 0) - row.later_qty, self.precision) < 0:
				self.throw_serial_no(row, _("Serial No {0} is not in Bin {1} on the posting date."))

	def throw_serial_no(self, row, message):
		frappe.throw(
			message.format(
				bold(SerialBatchIdentity("Serial No").get_label(row.serial_no)),
				get_link_to_form("Bin", row.bin),
			),
			BinError,
		)


def validate_mixed_stock(bins):
	if not bins:
		return

	table = frappe.qb.DocType("Bin")
	# locked, because vouchers of different items can fill one bin at the same time
	rules = (
		frappe.qb.from_(table)
		.select(table.name, table.allow_mixed_items, table.allow_mixed_batches)
		.where(table.name.isin(sorted(bins)))
		.where((table.allow_mixed_items == 0) | (table.allow_mixed_batches == 0))
		.orderby(table.name)
		.for_update()
	).run(as_dict=True)
	if not rules:
		return

	items, batches = defaultdict(set), defaultdict(set)
	entry = frappe.qb.DocType(ENTRY)
	fields = ["bin", "item_code"]
	if any(not rule.allow_mixed_batches for rule in rules):
		fields.append("batch_no")

	query = get_bin_qty_query(*fields).where(entry.bin.isin([rule.name for rule in rules]))
	precision = frappe.get_precision(ENTRY, "qty")
	for row in run_with_lock(query):
		if flt(row.qty, precision) > 0:
			items[row.bin].add(row.item_code)
			batches[row.bin].add((row.item_code, row.batch_no))

	for rule in rules:
		if not rule.allow_mixed_items and len(items[rule.name]) > 1:
			frappe.throw(
				_("Bin {0} can hold only one item, but it would hold {1}.").format(
					get_link_to_form("Bin", rule.name),
					bold(", ".join(sorted(items[rule.name]))),
				),
				BinError,
			)
		if not rule.allow_mixed_batches and len(batches[rule.name]) > len(items[rule.name]):
			frappe.throw(
				_("Bin {0} can hold only one batch of an item.").format(get_link_to_form("Bin", rule.name)),
				BinError,
			)


def get_bin_key(row):
	return row.item_code, row.warehouse, row.bin, row.batch_no or ""


def get_highest_later_qty(fields, condition, posting_datetime, index_name=None):
	"""Highest qty that the entries after `posting_datetime` add up to, counted back from the last one.

	The current qty less this is the lowest qty that the bin has had since then."""
	entry = frappe.qb.DocType(ENTRY)
	later = (
		get_bin_qty_query(*fields, "posting_datetime")
		.where(entry.posting_datetime > posting_datetime)
		.where(condition)
	)
	if frappe.db.db_type == "mariadb":
		later = later.for_update()
		if index_name:
			later = later.force_index(index_name)

	keys = [later[field] for field in fields]
	later_qty = RunningSum(later.qty).over(*keys).orderby(later.posting_datetime, order=Order.desc)
	running = frappe.qb.from_(later).select(*keys, later_qty.as_("qty"))
	keys = [running[field] for field in fields]
	return (frappe.qb.from_(running).select(*keys, Max(running.qty).as_("later_qty")).groupby(*keys)).run(
		as_dict=True
	)


def get_key_condition(key):
	entry = frappe.qb.DocType(ENTRY)
	return Criterion.all(
		[
			entry.item_code == key.item_code,
			entry.warehouse == key.warehouse,
			entry.bin == key.bin,
			entry.batch_no == key.batch_no if key.batch_no else entry.batch_no.isnull(),
		]
	)


def has_stock_in_bin(bin_name):
	entry = frappe.qb.DocType(ENTRY)
	rows = get_bin_qty_query("bin", "item_code").where(entry.bin == bin_name).run(as_dict=True)
	precision = frappe.get_precision(ENTRY, "qty")
	return any(flt(row.qty, precision) for row in rows)


def get_bin_qty_query(*group_by):
	"""Group in the order of an index, then the database does not have to sort the entries."""
	entry = frappe.qb.DocType(ENTRY)
	return (
		frappe.qb.from_(entry)
		.select(*(entry[field] for field in group_by), Sum(entry.qty).as_("qty"))
		.where(entry.bin.isnotnull() & (entry.docstatus == 1) & (entry.is_cancelled == 0))
		.groupby(*(entry[field] for field in group_by))
	)


def get_serial_no_balances(serial_nos):
	entry = frappe.qb.DocType(ENTRY)
	return (get_bin_qty_query("serial_no", "bin", "warehouse").where(entry.serial_no.isin(serial_nos))).run(
		as_dict=True
	)


def get_bins_of_serial_nos(serial_nos):
	return {
		row.serial_no: row.bin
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
