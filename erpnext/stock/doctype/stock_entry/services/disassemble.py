from collections import defaultdict
from math import floor

import frappe
from frappe import _
from frappe.query_builder.functions import CombineDatetime, IfNull, Min, NullIf, Sum
from frappe.utils import cint, flt, format_datetime, get_link_to_form

import erpnext
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.serial_batch_bundle import SerialBatchCreation
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.utils import get_combine_datetime

from .manufacturing import (
	get_bom_items,
	get_production_item_details,
	get_secondary_item_qty,
	get_secondary_items,
)
from .serial_batch import get_entry_target, split_bundle_entries
from .stock_entry_base import BaseStockEntry


def _qty_tolerance(precision: int) -> float:
	"""One unit at the column's precision -- absorbs float rounding without letting a real
	(whole-unit) quantity divergence slip through."""
	return 1.0 / (10**precision)


def get_whole_number_units(row) -> tuple[float, float] | None:
	"""Row qty in its coarser whole-number UOM and the stock qty of one such unit, or None when any
	qty is allowed. Rounding in the finer unit can leave a fraction of the coarser one."""
	uom_is_whole = cint(frappe.get_cached_value("UOM", row.uom, "must_be_whole_number"))
	stock_uom_is_whole = cint(frappe.get_cached_value("UOM", row.stock_uom, "must_be_whole_number"))
	if stock_uom_is_whole and (not uom_is_whole or flt(row.conversion_factor) < 1):
		return flt(row.transfer_qty), 1.0
	if uom_is_whole:
		return flt(row.qty), flt(row.conversion_factor)
	return None


def _manufacture_line_order(line):
	return (line.parent_creation, line.parent_name.casefold(), line.parent_name, line.idx)


def get_source_balances(source, work_order, exclude=None):
	"""Cap each source identity by what the entire Work Order still has after all disassemblies."""
	if not work_order:
		return {}

	se = frappe.qb.DocType("Stock Entry")
	detail = frappe.qb.DocType("Stock Entry Detail")
	entry = frappe.qb.DocType("Serial and Batch Entry")
	rows = (
		frappe.qb.from_(se)
		.join(detail)
		.on(detail.parent == se.name)
		.join(entry)
		.on(entry.parent == detail.serial_and_batch_bundle)
		.select(
			se.name,
			se.purpose,
			se.source_stock_entry,
			detail.is_finished_item,
			entry.serial_no,
			entry.batch_no,
			entry.qty,
		)
		.where(
			(se.docstatus == 1)
			& (se.name != (exclude or ""))
			& (se.purpose.isin(["Manufacture", "Disassemble"]))
			& (
				(se.work_order == work_order)
				| ((se.purpose == "Disassemble") & (se.source_stock_entry == source))
			)
			& (entry.docstatus == 1)
		)
	).run(as_dict=True)

	order_qty, source_qty, source_keys = defaultdict(float), defaultdict(float), set()
	for row in rows:
		key = (row.is_finished_item, row.serial_no, row.batch_no)
		# a Disassemble entry reverses both what was consumed and what was made
		qty = abs(flt(row.qty)) * (1 if row.purpose == "Manufacture" else -1)
		order_qty[key] += qty
		if row.name == source or row.source_stock_entry == source:
			source_qty[key] += qty
		if row.name == source:
			source_keys.add(key)

	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	return {key: max(flt(min(source_qty[key], order_qty[key]), precision), 0) for key in source_keys}


class DisassembleStockEntry(BaseStockEntry):
	def validate(self):
		self.validate_warehouse()

	def validate_warehouse(self):
		for row in self.doc.items:
			if not row.s_warehouse and not row.t_warehouse:
				frappe.throw(_("Source or Target Warehouse is required for item {0}").format(row.item_code))

	def validate_posting_datetime_with_source_entry(self):
		"""The components take the rates of the source manufacture entry, so it cannot be posted before it."""
		if not self.doc.source_stock_entry:
			return

		source = frappe.db.get_value(
			"Stock Entry", self.doc.source_stock_entry, ["posting_date", "posting_time"], as_dict=True
		)
		source_datetime = get_combine_datetime(source.posting_date, source.posting_time)
		posting_datetime = get_combine_datetime(self.doc.posting_date, self.doc.posting_time)
		if posting_datetime >= source_datetime:
			return

		frappe.throw(
			_(
				"Posting Date and Time {0} cannot be before {1}, when Stock Entry {2} manufactured this finished good."
			).format(
				frappe.bold(format_datetime(posting_datetime)),
				frappe.bold(format_datetime(source_datetime)),
				get_link_to_form("Stock Entry", self.doc.source_stock_entry),
			),
			title=_("Invalid Posting Date and Time"),
		)

	def validate_fg_completed_qty(self):
		if not self.doc.source_stock_entry:
			return

		from erpnext.manufacturing.doctype.work_order.work_order import get_disassembly_available_qty

		available_qty = get_disassembly_available_qty(self.doc.source_stock_entry, self.doc.name)

		if flt(self.doc.fg_completed_qty) > available_qty:
			frappe.throw(
				_(
					"Cannot disassemble {0} qty against Stock Entry {1}. Only {2} qty available to disassemble."
				).format(
					self.doc.fg_completed_qty,
					self.doc.source_stock_entry,
					available_qty,
				),
				title=_("Excess Disassembly"),
			)

	def validate_disassembly_quantities(self):
		self.validate_fg_completed_qty()
		self.validate_finished_good_consumption()
		self.validate_materials_against_source()

	def validate_finished_good_consumption(self):
		"""The finished good consumed (in stock UOM) must equal the quantity to disassemble."""
		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		tolerance = _qty_tolerance(precision)

		fg_stock_qty = sum(flt(row.transfer_qty) for row in self.doc.items if row.is_finished_item)
		fg_completed_qty = flt(self.doc.fg_completed_qty)

		if abs(flt(fg_stock_qty, precision) - flt(fg_completed_qty, precision)) > tolerance:
			frappe.throw(
				_(
					"Finished good quantity being consumed ({0} in stock UOM) must equal the quantity "
					"to disassemble ({1}). Do not change the UOM, conversion factor or quantity of the "
					"finished good row."
				).format(flt(fg_stock_qty, precision), flt(fg_completed_qty, precision)),
				title=_("Invalid Disassembly Quantity"),
			)

	def validate_materials_against_source(self):
		"""Every non-finished-good row's posted stock qty must equal the qty derived from the source."""
		source_fg_qty = self.get_source_fg_qty()
		if not source_fg_qty:
			return self.validate_materials_against_bom()

		progress = self.get_disassembly_progress(source_fg_qty)
		expected_rows = [
			(source_row, self.get_component_stock_qty(source_row, progress))
			for source_row in self.get_items_from_manufacture_stock_entry()
		]
		expected_by_name, expected_by_item = {}, defaultdict(float)
		for source_row, qty in expected_rows:
			if source_row.get("name"):
				expected_by_name[source_row.name] = (qty, flt(source_row.conversion_factor))
			expected_by_item[source_row.item_code] += qty

		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		tolerance = _qty_tolerance(precision)
		qty_precision = frappe.get_precision("Stock Entry Detail", "qty")
		self.validate_no_missing_components(expected_rows, precision, tolerance)

		for row in self.doc.items:
			if row.is_finished_item:
				continue  # covered by validate_finished_good_consumption

			if row.ste_detail and row.ste_detail in expected_by_name:
				expected, conversion_factor = expected_by_name[row.ste_detail]
			elif row.item_code in expected_by_item:
				expected, conversion_factor = expected_by_item[row.item_code], 1
			else:
				frappe.throw(
					_(
						"Row #{0}: Item {1} is not part of the source manufacture entry and cannot be "
						"added to this disassembly."
					).format(row.idx, frappe.bold(row.item_code)),
					title=_("Invalid Disassembly Item"),
				)

			# rows are populated with qty rounded in the source UOM, so expect the same rounding
			expected = flt(expected / conversion_factor, qty_precision) * conversion_factor
			if abs(flt(row.transfer_qty, precision) - flt(expected, precision)) > tolerance:
				frappe.throw(
					_(
						"Row #{0}: Item {1} quantity ({2} in stock UOM) does not match the quantity "
						"derived from the source ({3}). Do not change the UOM, conversion factor or "
						"quantity of disassembly rows."
					).format(
						row.idx,
						frappe.bold(row.item_code),
						flt(row.transfer_qty, precision),
						flt(expected, precision),
					),
					title=_("Invalid Disassembly Quantity"),
				)

	def validate_materials_against_bom(self):
		if not self.doc.bom_no:
			return

		expected_qty = {
			row.item_code: flt(row.qty) * flt(self.doc.fg_completed_qty)
			for row in get_bom_items(self.doc.bom_no, self.doc.use_multi_level_bom)
		}
		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		for item_code, qty in self.get_received_component_qty().items():
			if item_code not in expected_qty:
				frappe.throw(
					_("Item {0} is not part of the BOM {1} and cannot be added to this disassembly.").format(
						frappe.bold(item_code), frappe.bold(self.doc.bom_no)
					),
					title=_("Invalid Disassembly Item"),
				)

			if abs(flt(qty, precision) - flt(expected_qty[item_code], precision)) > _qty_tolerance(precision):
				frappe.throw(
					_("Item {0} quantity ({1} in stock UOM) does not match the BOM quantity {2}.").format(
						frappe.bold(item_code), flt(qty, precision), flt(expected_qty[item_code], precision)
					),
					title=_("Invalid Disassembly Quantity"),
				)

	def validate_no_missing_components(self, expected_rows, precision, tolerance):
		"""A draft made before another disassembly was submitted can lack a component it now owes."""
		present = {row.ste_detail or row.item_code for row in self.doc.items}
		for source_row, qty in expected_rows:
			key = source_row.get("name") or source_row.item_code
			if not source_row.is_finished_item and flt(qty, precision) > tolerance and key not in present:
				frappe.throw(
					_("Item {0} is missing from this disassembly. Get the items again.").format(
						frappe.bold(source_row.item_code)
					),
					title=_("Missing Disassembly Item"),
				)

	def get_received_component_qty(self) -> dict:
		received_qty = defaultdict(float)
		for row in self.doc.items:
			if row.t_warehouse and not row.is_finished_item:
				received_qty[row.item_code] += flt(row.transfer_qty)

		return received_qty

	def get_source_fg_qty(self) -> float:
		if self.doc.source_stock_entry:
			# the finished good the entry put in stock, as produced qty does for a Work Order
			fg_completed_qty, process_loss_qty = frappe.db.get_value(
				"Stock Entry", self.doc.source_stock_entry, ["fg_completed_qty", "process_loss_qty"]
			)
			return flt(fg_completed_qty) - flt(process_loss_qty)
		if self.doc.work_order:
			return flt(frappe.db.get_value("Work Order", self.doc.work_order, "produced_qty"))
		return 0.0

	def get_disassembly_progress(self, source_fg_qty) -> frappe._dict:
		"""Share of the source disassembled up to this entry, and component stock qty that submitted
		disassemblies of the same source already moved."""
		SE = frappe.qb.DocType("Stock Entry")
		SED = frappe.qb.DocType("Stock Entry Detail")
		if self.doc.source_stock_entry:
			source_filter, key = SE.source_stock_entry == self.doc.source_stock_entry, SED.ste_detail
		else:
			source_filter, key = SE.work_order == self.doc.work_order, SED.item_code

		earlier = source_filter & (SE.purpose == "Disassemble") & (SE.docstatus == 1)
		earlier_fg_qty = frappe.qb.from_(SE).select(Sum(SE.fg_completed_qty)).where(earlier).run()[0][0]
		moved = (
			frappe.qb.from_(SED)
			.join(SE)
			.on(SED.parent == SE.name)
			.select(key.as_("key"), Sum(SED.transfer_qty).as_("qty"))
			.where(earlier & (SED.is_finished_item == 0))
			.groupby(key)
			.run(as_dict=True)
		)

		return frappe._dict(
			share_to_date=(flt(earlier_fg_qty) + flt(self.doc.fg_completed_qty)) / source_fg_qty,
			moved_qty={row.key: flt(row.qty) for row in moved},
		)

	def get_component_stock_qty(self, source_row, progress) -> float:
		"""Stock qty of a source row this disassembly moves, taken off the running total so the
		disassembly that completes the source takes the remainder. Whole-number rows are rounded down."""
		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		moved_qty = progress.moved_qty.get(source_row.get("name") or source_row.item_code, 0)
		whole_number_units = get_whole_number_units(source_row)
		if not whole_number_units:
			return flt(max(flt(source_row.transfer_qty) * progress.share_to_date - moved_qty, 0), precision)

		units, step = whole_number_units
		units_to_date = floor(flt(units * progress.share_to_date, precision))
		return max(units_to_date - round(moved_qty / step), 0) * step

	def add_items(self):
		"""
		Priority:
		1. From a specific Manufacture Stock Entry (exact reversal)
		2. From Work Order Manufacture Stock Entries (averaged reversal)
		3. From BOM (standalone disassembly)
		"""

		# Auto-set source_stock_entry if WO has exactly one manufacture entry
		if not self.doc.get("source_stock_entry") and self.doc.work_order:
			manufacture_entries = self.get_manufacture_entries()
			if len(manufacture_entries) == 1:
				self.doc.source_stock_entry = manufacture_entries[0]

		if self.doc.get("source_stock_entry"):
			return self._add_items_for_disassembly_from_stock_entry()

		if self.doc.work_order:
			return self._add_items_for_disassembly_from_work_order()

		return self._add_items_for_disassembly_from_bom()

	def get_manufacture_entries(self) -> list[str]:
		manufacture_entries = frappe.get_all(
			"Stock Entry",
			filters={"work_order": self.doc.work_order, "purpose": "Manufacture", "docstatus": 1},
			pluck="name",
		)
		for name in manufacture_entries:
			erpnext.require_permission("Stock Entry", name)
		return manufacture_entries

	def _add_items_for_disassembly_from_stock_entry(self):
		source_fg_qty = self.get_source_fg_qty()
		if not source_fg_qty:
			frappe.throw(
				_("Source Stock Entry {0} has no finished goods quantity").format(self.doc.source_stock_entry)
			)

		self._append_disassembly_row_from_source(source_fg_qty)

	def _add_items_for_disassembly_from_work_order(self):
		wo_produced_qty = self.get_source_fg_qty()
		if wo_produced_qty <= 0:
			frappe.throw(_("Work Order {0} has no produced qty").format(self.doc.work_order))

		if flt(self.doc.fg_completed_qty) <= 0:
			frappe.throw(_("Disassemble Qty cannot be less than or equal to 0."))

		self._append_disassembly_row_from_source(wo_produced_qty)

	def _append_disassembly_row_from_source(self, source_fg_qty):
		progress = self.get_disassembly_progress(source_fg_qty)
		for source_row in self.get_items_from_manufacture_stock_entry():
			self._append_disassembly_item(source_row, progress)

	def _get_disassembly_warehouses(self, source_row, progress):
		if source_row.is_finished_item:
			return flt(self.doc.fg_completed_qty), self.doc.from_warehouse or source_row.t_warehouse, ""

		qty = flt(
			self.get_component_stock_qty(source_row, progress) / source_row.conversion_factor,
			frappe.get_precision("Stock Entry Detail", "qty"),
		)
		if source_row.s_warehouse:
			return qty, "", self.doc.to_warehouse or source_row.s_warehouse
		return qty, source_row.t_warehouse, ""

	def _build_disassembly_item_dict(self, source_row, qty, s_warehouse, t_warehouse):
		return {
			"item_code": source_row.item_code,
			"item_name": source_row.item_name,
			"description": source_row.description,
			"stock_uom": source_row.stock_uom,
			"uom": source_row.uom,
			"conversion_factor": source_row.conversion_factor,
			"basic_rate": source_row.basic_rate,
			"qty": qty,
			"s_warehouse": s_warehouse,
			"t_warehouse": t_warehouse,
			"is_finished_item": source_row.is_finished_item,
			"secondary_item_type": source_row.secondary_item_type,
			"valuation_type": source_row.valuation_type,
			"bom_secondary_item": source_row.bom_secondary_item,
			"bom_no": source_row.bom_no,
			"use_serial_batch_fields": 1 if (source_row.batch_no or source_row.serial_no) else 0,
		}

	def _append_disassembly_item(self, source_row, progress):
		qty, s_warehouse, t_warehouse = self._get_disassembly_warehouses(source_row, progress)
		if not qty:
			return
		item = self._build_disassembly_item_dict(source_row, qty, s_warehouse, t_warehouse)
		if self.doc.source_stock_entry:
			item.update({"against_stock_entry": self.doc.source_stock_entry, "ste_detail": source_row.name})
		self.doc.append("items", item)

	def _add_items_for_disassembly_from_bom(self):
		if not self.doc.bom_no or not self.doc.fg_completed_qty:
			frappe.throw(_("BOM and Finished Good Quantity is mandatory for Disassembly"))

		self.add_raw_materials()
		self.add_secondary_items()
		self.add_finished_goods()

	def add_raw_materials(self):
		# Raw materials will be available after disassembly in target warehouse
		items = get_bom_items(self.doc.bom_no, self.doc.use_multi_level_bom)

		for row in items:
			row["t_warehouse"] = self.doc.to_warehouse
			row["from_warehouse"] = ""
			row["is_finished_item"] = 0
			row["qty"] = flt(row["qty"]) * flt(self.doc.fg_completed_qty)
			row["uom"] = row.get("uom") or row.get("stock_uom")
			self.doc.append("items", row)

	def add_secondary_items(self):
		# Secondary items will be removed from source warehouse

		secondary_items = get_secondary_items(self.doc.bom_no, self.doc.work_order)
		for row in secondary_items:
			item_args = {}
			fields = [
				"item_code",
				"item_name",
				"uom",
				"stock_uom",
				"conversion_factor",
				"item_group",
				"description",
				"secondary_item_type",
			]
			for field in fields:
				item_args[field] = row.get(field)

			item_args["valuation_type"] = row.get("valuation_type")
			item_args["s_warehouse"] = self.doc.from_warehouse
			item_args["uom"] = item_args.get("uom") or item_args.get("stock_uom")
			item_args["bom_secondary_item"] = row.get("name")

			item_args["qty"] = get_secondary_item_qty(row, self.doc.fg_completed_qty)
			if item_args["qty"]:
				self.doc.append("items", item_args)

	def add_finished_goods(self):
		item_details = get_production_item_details(self.doc.work_order, self.doc.bom_no)

		item_details.update(
			{
				"conversion_factor": 1,
				"uom": item_details.stock_uom,
				"qty": self.doc.fg_completed_qty,
				"t_warehouse": None,
				"s_warehouse": self.doc.from_warehouse,
				"is_finished_item": 1,
			}
		)

		item_details["item_code"] = item_details["name"]
		del item_details["name"]

		self.doc.append("items", item_details)

	def get_items_from_manufacture_stock_entry(self):
		SE = frappe.qb.DocType("Stock Entry")
		SED = frappe.qb.DocType("Stock Entry Detail")
		query = frappe.qb.from_(SED).join(SE).on(SED.parent == SE.name).where(SE.docstatus == 1)

		common_fields = [
			SED.item_code,
			SED.item_name,
			SED.description,
			SED.stock_uom,
			SED.uom,
			SED.basic_rate,
			SED.conversion_factor,
			SED.is_finished_item,
			SED.secondary_item_type,
			SED.valuation_type,
			SED.bom_secondary_item,
			SED.batch_no,
			SED.serial_no,
			SED.use_serial_batch_fields,
			SED.s_warehouse,
			SED.t_warehouse,
			SED.bom_no,
		]

		if self.doc.source_stock_entry:
			return (
				query.select(SED.name, SED.qty, SED.transfer_qty, *common_fields)
				.where(SE.name == self.doc.source_stock_entry)
				.orderby(SED.idx)
				.run(as_dict=True)
			)

		# Aggregate in stock UOM: qty is expressed in each row's selected UOM and cannot be added
		# when manufacture entries use different UOMs for the same item. basic_rate is also per
		# stock UOM, so weight it by transfer_qty. Manufacture rows always carry positive stock
		# qty, so NullIf only guards a theoretical /0.
		rows = (
			query.select(
				SED.item_code,
				Sum(SED.transfer_qty).as_("qty"),
				Sum(SED.transfer_qty).as_("transfer_qty"),
				(Sum(SED.basic_rate * SED.transfer_qty) / NullIf(Sum(SED.transfer_qty), 0)).as_("basic_rate"),
			)
			.where(SE.purpose == "Manufacture")
			.where(SE.work_order == self.doc.work_order)
			.groupby(SED.item_code)
			.orderby(Min(SED.idx))
			.run(as_dict=True)
		)

		representative = self.get_representative_manufacture_rows()
		for row in rows:
			row.update(representative.get(row.item_code) or {})
			row.uom = row.stock_uom
			row.conversion_factor = 1

		return rows

	def get_representative_manufacture_rows(self):
		"""Earliest posted line per item across the work order's Manufacture entries.

		The disassembly wants one row per item, but some descriptive columns describe a line, not
		an item: batch_no and serial_no only mean something beside their warehouse, and
		is_finished_item decides whether the row is the output or an input. Aggregating each column
		on its own can pair values from different lines into a row that was never posted, so take
		the columns from a single real line instead. UOM is normalized separately to stock UOM.

		Ordered in Python rather than SQL, keeping the original (entry creation, entry name, line idx)
		precedence. casefold reproduces MariaDB's case-insensitive collation without depending on the
		database's, which PostgreSQL resolves by byte value.
		"""
		SE = frappe.qb.DocType("Stock Entry")
		SED = frappe.qb.DocType("Stock Entry Detail")

		lines = (
			frappe.qb.from_(SED)
			.join(SE)
			.on(SED.parent == SE.name)
			.select(
				SE.creation.as_("parent_creation"),
				SE.name.as_("parent_name"),
				SED.idx,
				SED.item_code,
				SED.item_name,
				SED.description,
				SED.stock_uom,
				SED.is_finished_item,
				SED.secondary_item_type,
				SED.valuation_type,
				SED.bom_secondary_item,
				SED.batch_no,
				SED.serial_no,
				SED.use_serial_batch_fields,
				SED.s_warehouse,
				SED.t_warehouse,
				SED.bom_no,
			)
			.where(
				(SE.docstatus == 1) & (SE.purpose == "Manufacture") & (SE.work_order == self.doc.work_order)
			)
			.run(as_dict=True)
		)
		lines.sort(key=_manufacture_line_order)

		representative = {}
		for line in lines:
			line.pop("parent_creation")
			line.pop("parent_name")
			representative.setdefault(line.item_code, line)

		return representative

	def before_submit(self):
		self.set_serial_batch_for_disassembly()

	def on_submit(self):
		self.update_disassembled_order()

	def on_cancel(self):
		self.update_disassembled_order()

	def set_serial_batch_for_disassembly(self):
		if self.doc.get("source_stock_entry"):
			self._set_serial_batch_for_disassembly_from_stock_entry()
		elif self.doc.work_order:
			self._set_serial_batch_for_disassembly_from_available_materials()

	def _set_serial_batch_for_disassembly_from_stock_entry(self):
		from erpnext.stock.serial_batch_bundle.bundle_entries import get_voucher_wise_serial_batch_from_bundle

		bundle_data = get_voucher_wise_serial_batch_from_bundle(voucher_no=[self.doc.source_stock_entry])
		source_rows_by_name = {r.name: r for r in self.get_items_from_manufacture_stock_entry()}
		used = self.get_serial_batches_used_by_earlier_disassemblies()
		rows = [
			(row, source_rows_by_name[row.ste_detail])
			for row in self.get_rows_picked_first()
			if row.ste_detail in source_rows_by_name
		]
		sources = defaultdict(float)
		# finished goods first: their components come back from what the source entry mapped to them
		for row, source_row in rows:
			if row.is_finished_item:
				serial_nos, batches = self._apply_bundle_to_disassembly_row(
					row, source_row, bundle_data, used
				)
				for target, qty in get_fg_targets(serial_nos, batches).items():
					sources[(self.doc.source_stock_entry, target)] += qty

		mapped = get_mapped_materials([self.doc.source_stock_entry])
		made = get_fg_targets_made([self.doc.source_stock_entry])
		for row, source_row in rows:
			if not row.is_finished_item:
				self._apply_bundle_to_disassembly_row(
					row, source_row, bundle_data, used, sources, mapped, made
				)

	def get_serial_batches_used_by_earlier_disassemblies(self) -> frappe._dict:
		"""Serial nos and batch qty by source warehouse that submitted disassemblies of the source entry
		already moved."""
		SE = frappe.qb.DocType("Stock Entry")
		SED = frappe.qb.DocType("Stock Entry Detail")
		SBE = frappe.qb.DocType("Serial and Batch Entry")
		source = frappe.qb.DocType("Stock Entry Detail").as_("source")
		rows = (
			frappe.qb.from_(SED)
			.join(SE)
			.on(SED.parent == SE.name)
			.join(source)
			.on(SED.ste_detail == source.name)
			.join(SBE)
			.on(SBE.parent == SED.serial_and_batch_bundle)
			.select(
				IfNull(NullIf(source.s_warehouse, ""), source.t_warehouse).as_("warehouse"),
				SBE.serial_no,
				SBE.batch_no,
				SBE.qty,
			)
			.where(
				(SE.source_stock_entry == self.doc.source_stock_entry)
				& (SE.purpose == "Disassemble")
				& (SE.docstatus == 1)
			)
			.run(as_dict=True)
		)

		used = frappe._dict(serial_nos=set(), batch_qty=defaultdict(lambda: defaultdict(float)))
		for row in rows:
			if row.serial_no:
				used.serial_nos.add(row.serial_no)
			if row.batch_no:
				used.batch_qty[row.warehouse][row.batch_no] += abs(flt(row.qty))
		work_order = frappe.db.get_value("Stock Entry", self.doc.source_stock_entry, "work_order")
		balances = get_source_balances(self.doc.source_stock_entry, work_order, self.doc.name)
		used.batch_limits = defaultdict(float)
		for (finished, serial, batch), qty in balances.items():
			if serial and not qty:
				used.serial_nos.add(serial)
			if batch:
				used.batch_limits[finished, batch] += qty
		return used

	def _apply_bundle_to_disassembly_row(
		self, row, source_row, bundle_data, used, sources=None, mapped=None, made=None
	):
		source_warehouse = source_row.s_warehouse or source_row.t_warehouse
		key = (source_row.item_code, source_warehouse, self.doc.source_stock_entry)
		source_bundle = bundle_data.get(key, {})
		used_batch_qty = used.batch_qty[source_warehouse]
		for batch, qty in source_bundle.get("batch_nos", {}).items():
			key = (row.is_finished_item, batch)
			if key in used.batch_limits:
				used_batch_qty[batch] = max(used_batch_qty[batch], abs(qty) - used.batch_limits[key])
		available = frappe._dict(
			batch_nos=self._get_source_batches(source_row, source_bundle, row, used_batch_qty),
			serial_nos=self._get_source_serial_nos(source_row, source_bundle, used.serial_nos),
		)
		if row.t_warehouse and sources:
			if source_bundle:
				self.validate_has_serial_batch_left(row, available.serial_nos, available.batch_nos)
			consumed = {self.doc.source_stock_entry: available}
			pools = get_component_pools(row.item_code, sources, mapped, consumed, made, self.doc.name)
			serial_nos, batches = self.give_back_components(row, sources, pools, available)
		else:
			serial_nos, batches = self.pick_serial_batch(row, available.batch_nos, available.serial_nos)
			if source_bundle:
				self.validate_has_serial_batch_left(row, serial_nos, batches)
			self._set_serial_batch_bundle_for_disassembly_row(row, serial_nos, batches)

		# rows of the same item and warehouse share the source bundle
		used.serial_nos.update(serial_nos)
		for batch_no, qty in batches.items():
			used_batch_qty[batch_no] += qty
			key = (row.is_finished_item, batch_no)
			if key in used.batch_limits:
				used.batch_limits[key] -= qty

		return serial_nos, batches

	def validate_has_serial_batch_left(self, row, serial_nos, batches):
		if not (serial_nos or batches):
			frappe.throw(
				_("Row #{0}: no serial / batch nos of {1} in {2} are left to take apart").format(
					row.idx,
					frappe.bold(row.item_code),
					get_link_to_form("Stock Entry", self.doc.source_stock_entry),
				)
			)

	def _get_source_batches(self, source_row, source_bundle, row, used_batch_qty):
		"""Source batches in order, without the qty earlier disassemblies moved."""
		if source_bundle.get("batch_nos"):
			precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
			remaining = {
				batch_no: flt(abs(flt(qty)) - used_batch_qty[batch_no], precision)
				for batch_no, qty in source_bundle["batch_nos"].items()
			}
			return {batch_no: qty for batch_no, qty in remaining.items() if qty > 0}
		if source_row.batch_no:
			return {source_row.batch_no: row.transfer_qty}
		return {}

	def _get_source_serial_nos(self, source_row, source_bundle, used_serial_nos):
		if source_bundle.get("serial_nos"):
			serial_nos = get_serial_nos(source_bundle["serial_nos"])
		elif source_row.serial_no:
			serial_nos = SerialBatchIdentity("Serial No").resolve(
				source_row.item_code, get_serial_nos(source_row.serial_no), ignore_permissions=True
			)
		else:
			return []

		return [serial_no for serial_no in serial_nos if serial_no not in used_serial_nos]

	def get_rows_picked_first(self) -> list:
		"""The finished goods the user picked, then the others, which take what those leave, then the rest."""

		def order(row):
			if not row.is_finished_item:
				return 2
			return 0 if self.get_picked_serial_batch(row) else 1

		return sorted(self.doc.items, key=order)

	def pick_serial_batch(self, row, batch_details, serial_nos):
		return self.get_finished_good_pick(row, batch_details, serial_nos) or self.get_oldest_serial_batch(
			row, batch_details, serial_nos
		)

	def get_finished_good_pick(self, row, batch_details, serial_nos):
		"""The finished goods the user picked, once checked against what is left to take apart."""
		if not row.is_finished_item or not (picked := self.get_picked_serial_batch(row)):
			return None

		picked_serial_nos, picked_batches = picked
		if not picked_serial_nos and frappe.get_cached_value("Item", row.item_code, "has_serial_no"):
			posted_on = get_combine_datetime(self.doc.posting_date, self.doc.posting_time)
			serial_nos_in_batches = get_serial_nos_in_batches(serial_nos, picked_batches, row, posted_on)
			picked = serial_nos_in_batches, picked_batches

		self.validate_picked_serial_batch(row, picked, batch_details, serial_nos)
		return picked

	def get_oldest_serial_batch(self, row, batch_details, serial_nos):
		return serial_nos[: int(row.transfer_qty)], self._collect_available_batches(
			batch_details, row.transfer_qty
		)

	def get_picked_serial_batch(self, row):
		"""Serial and batch nos the user entered on the row, or picked in its bundle before submit."""
		if row.use_serial_batch_fields and (row.serial_no or row.batch_no):
			serial_nos = []
			if row.serial_no:
				serial_nos = SerialBatchIdentity("Serial No").resolve(
					row.item_code, get_serial_nos(row.serial_no), ignore_permissions=True
				)
			return serial_nos, ({row.batch_no: flt(row.transfer_qty)} if row.batch_no else {})

		# the bundle made on submit picks the oldest in stock: only one saved in draft is the user's
		before_save = self.doc.get_doc_before_save()
		saved_row = before_save and next((d for d in before_save.items if d.name == row.name), None)
		if not saved_row or not saved_row.serial_and_batch_bundle:
			return None

		return get_bundle_serial_batch(saved_row.serial_and_batch_bundle)

	def get_picked_qty(self, row, picked):
		serial_nos, batches = picked
		if frappe.get_cached_value("Item", row.item_code, "has_serial_no"):
			return len(serial_nos)
		return sum(batches.values())

	def covers_row(self, row, picked):
		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		return bool(picked) and flt(self.get_picked_qty(row, picked), precision) >= flt(
			row.transfer_qty, precision
		)

	def validate_picked_serial_batch(self, row, picked, batch_details, serial_nos):
		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		picked_serial_nos, picked_batches = picked
		picked_qty = self.get_picked_qty(row, picked)
		if flt(picked_qty, precision) != flt(row.transfer_qty, precision):
			frappe.throw(
				_("Row #{0}: the serial / batch nos picked for {1} add up to {2}, not {3}").format(
					row.idx, frappe.bold(row.item_code), picked_qty, row.transfer_qty
				)
			)

		source = get_link_to_form(
			*(
				("Stock Entry", self.doc.source_stock_entry)
				if self.doc.source_stock_entry
				else ("Work Order", self.doc.work_order)
			)
		)
		for serial_no in picked_serial_nos:
			if serial_no not in serial_nos:
				frappe.throw(
					_("Row #{0}: Serial No {1} was not made by {2}, or was already taken apart").format(
						row.idx, frappe.bold(SerialBatchIdentity("Serial No").get_label(serial_no)), source
					)
				)

		if picked_serial_nos:
			return  # each serial no is in one batch only

		for batch_no, qty in picked_batches.items():
			if flt(qty, precision) > flt(batch_details.get(batch_no), precision):
				frappe.throw(
					_("Row #{0}: only {1} of Batch {2} made by {3} is left to take apart").format(
						row.idx,
						flt(batch_details.get(batch_no), precision),
						frappe.bold(SerialBatchIdentity("Batch").get_label(batch_no)),
						source,
					)
				)

	def _set_serial_batch_for_disassembly_from_available_materials(self):
		data = get_stock_entry_data(self.doc.work_order, stock_entry_doc=self.doc)
		available_materials = get_available_materials(self.doc.work_order, self.doc, data)
		finished_goods_left = {}
		sources = defaultdict(float)
		posted_on = get_combine_datetime(self.doc.posting_date, self.doc.posting_time)
		# finished goods first: their components come back from the Manufacture entries that made them
		for row in self.get_rows_picked_first():
			if row.is_finished_item:
				if row.item_code not in finished_goods_left:
					finished_goods_left[row.item_code] = get_finished_goods_left(row.item_code, data)
				serial_nos, batches = self._apply_finished_good_bundle(
					row, available_materials, finished_goods_left[row.item_code]
				)
				for source, qty in get_manufacture_sources(
					row.item_code, serial_nos, batches, data, posted_on
				).items():
					sources[source] += qty

		entries = {entry for entry, _target in sources}
		mapped, made = get_mapped_materials(entries), get_fg_targets_made(entries)
		for row in self.doc.items:
			if row.is_finished_item:
				continue

			key = row.item_code if row.t_warehouse else (row.item_code, row.s_warehouse)
			if not (materials := available_materials.get(key)):
				continue

			if row.t_warehouse and sources:
				available = frappe._dict(batch_nos=materials.batch_details, serial_nos=materials.serial_nos)
				consumed = {entry: get_consumed_material(entry, row.item_code, data) for entry in entries}
				pools = get_component_pools(row.item_code, sources, mapped, consumed, made, self.doc.name)
				self.give_back_components(row, sources, pools, available)
			else:
				self._set_serial_batch_bundle_for_disassembly_row(
					row, *self.get_oldest_serial_batch(row, materials.batch_details, materials.serial_nos)
				)

	def _apply_finished_good_bundle(self, row, available_materials, left):
		"""Take apart the finished goods picked, if the work order made them in any warehouse, else the
		oldest left in the row's warehouse."""
		key = (row.item_code, row.s_warehouse)
		picked = self.get_finished_good_pick(row, left.batch_details, left.serial_nos)
		if not picked and key in available_materials:
			# the oldest in the warehouse, up to what the work order has left
			materials = available_materials[key]
			left_serial_nos = set(left.serial_nos)
			picked = self.get_oldest_serial_batch(
				row,
				{
					batch_no: min(qty, left.batch_details[batch_no])
					for batch_no, qty in materials.batch_details.items()
				},
				[serial_no for serial_no in materials.serial_nos if serial_no in left_serial_nos],
			)

		if not self.covers_row(row, picked) and has_serial_or_batch(row.item_code):
			# too few left here: the bundle made on submit took the oldest in stock, whoever made it
			picked = get_bundle_serial_batch(row.serial_and_batch_bundle)
			self.validate_picked_serial_batch(row, picked, left.batch_details, left.serial_nos)

		if not picked:
			return [], {}

		materials = available_materials.setdefault(key, get_empty_material(row))
		serial_nos, batches = picked
		self._set_serial_batch_bundle_for_disassembly_row(row, serial_nos, batches)

		# other rows of the finished good take apart the rest
		taken = frappe._dict(qty=row.transfer_qty, batch_nos=batches, serial_nos=serial_nos)
		_deduct_consumed_material_qty(materials, taken)
		_deduct_consumed_material_qty(left, taken)
		return serial_nos, batches

	def give_back_components(self, row, sources, pools, available):
		"""For each finished good taken apart, give back its share of the row: the raw materials its Manufacture
		entry mapped to it, then the ones the entry left unmapped; then the oldest available for the rest.

		A part is mapped to the finished good it came out of when that is known: the Manufacture entry mapped
		it or made only that finished good, or only one finished good is taken apart.
		"""
		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		left = frappe._dict(batch_nos=dict(available.batch_nos), serial_nos=set(available.serial_nos))
		targets = {target for _entry, target in sources}
		known_target = next(iter(targets)) if len(targets) == 1 else None
		batch_parts, serial_parts = [], []
		fg_qty, shared_fg_qty, shared_qty = sum(sources.values()), 0, 0
		for (entry, target), entry_fg_qty in sources.items():
			# shares of a running total, so they add up to the row
			shared_fg_qty += entry_fg_qty
			qty = flt(get_running_share(row, shared_fg_qty / fg_qty) - shared_qty, precision)
			shared_qty = flt(shared_qty + qty, precision)
			serial_qty = round(int(row.transfer_qty) * shared_fg_qty / fg_qty) - len(serial_parts)

			for material, part_target in (
				(pools.mapped.get((entry, target)), target),
				(pools.unmapped.get(entry), pools.unmapped_targets.get(entry) or known_target),
			):
				if not material:
					continue

				batches, serial_nos = self.take_material(material, left, qty, serial_qty)
				batch_parts += [(batch_no, batch_qty, part_target) for batch_no, batch_qty in batches.items()]
				serial_parts += [(serial_no, part_target) for serial_no in serial_nos]
				qty = flt(qty - sum(batches.values()), precision)
				serial_qty -= len(serial_nos)

		left_qty = flt(
			row.transfer_qty - sum(batch_qty for _batch_no, batch_qty, _target in batch_parts), precision
		)
		for batch_no, batch_qty in self._collect_available_batches(left.batch_nos, left_qty).items():
			batch_parts.append((batch_no, batch_qty, known_target))

		left_serial_nos = [serial_no for serial_no in available.serial_nos if serial_no in left.serial_nos]
		serial_parts += [
			(serial_no, known_target)
			for serial_no in left_serial_nos[: int(row.transfer_qty) - len(serial_parts)]
		]

		serial_nos = [serial_no for serial_no, _target in serial_parts]
		batches = defaultdict(float)
		for batch_no, batch_qty, _target in batch_parts:
			batches[batch_no] = flt(batches[batch_no] + batch_qty, precision)

		self._set_serial_batch_bundle_for_disassembly_row(row, serial_nos, batches)
		map_parts_to_finished_goods(row.serial_and_batch_bundle, batch_parts, serial_parts)
		return serial_nos, batches

	def take_material(self, material, left, qty, serial_qty):
		"""Take up to the qty and serial qty from the material, as far as it is still available."""
		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		batches = self._collect_available_batches(
			{
				batch_no: min(batch_qty, left.batch_nos.get(batch_no, 0))
				for batch_no, batch_qty in material.batch_nos.items()
			},
			qty,
		)
		for batch_no, batch_qty in batches.items():
			left.batch_nos[batch_no] = flt(left.batch_nos[batch_no] - batch_qty, precision)
			material.batch_nos[batch_no] = flt(material.batch_nos[batch_no] - batch_qty, precision)

		serial_nos = [serial_no for serial_no in material.serial_nos if serial_no in left.serial_nos]
		serial_nos = serial_nos[: max(serial_qty, 0)]
		left.serial_nos.difference_update(serial_nos)
		return batches, serial_nos

	def _collect_available_batches(self, batch_details, transfer_qty):
		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		batches, qty = defaultdict(float), transfer_qty
		for batch_no, batch_qty in batch_details.items():
			if qty <= 0:
				break
			batch_qty = flt(batch_qty, precision)
			if batch_qty <= 0:
				continue
			if batch_qty <= qty:
				batches[batch_no], qty = batch_qty, flt(qty - batch_qty, precision)
			else:
				batches[batch_no], qty = qty, 0
		return batches

	def _set_serial_batch_bundle_for_disassembly_row(self, row, serial_nos, batches):
		if not serial_nos and not batches:
			return

		warehouse = row.s_warehouse or row.t_warehouse
		bundle_doc = SerialBatchCreation(
			{
				"item_code": row.item_code,
				"warehouse": warehouse,
				"posting_datetime": get_combine_datetime(self.doc.posting_date, self.doc.posting_time),
				"voucher_type": self.doc.doctype,
				"voucher_no": self.doc.name,
				"voucher_detail_no": row.name,
				"qty": row.transfer_qty,
				"type_of_transaction": "Inward" if row.t_warehouse else "Outward",
				"company": self.doc.company,
				"do_not_submit": True,
			}
		).make_serial_and_batch_bundle(serial_nos=serial_nos, batch_nos=batches)

		row.serial_and_batch_bundle = bundle_doc.name
		row.use_serial_batch_fields = 0

	def update_disassembled_order(self):
		if not self.doc.work_order:
			return

		if self.doc.fg_completed_qty:
			pro_doc = frappe.get_doc("Work Order", self.doc.work_order)
			pro_doc.run_method(
				"update_disassembled_qty", self.doc.fg_completed_qty, self.doc._action == "cancel"
			)


def get_available_materials(work_order, stock_entry_doc=None, data=None) -> dict:
	if data is None:
		data = get_stock_entry_data(work_order, stock_entry_doc=stock_entry_doc)

	available_materials = {}
	for row in data:
		key = _get_material_key(row, stock_entry_doc)
		if key not in available_materials:
			available_materials[key] = get_empty_material(row)
		_update_material_qty(available_materials[key], row, stock_entry_doc)
	sort_serial_nos_by_number(available_materials)
	return available_materials


def get_empty_material(row) -> frappe._dict:
	return frappe._dict(
		{
			"item_details": row,
			"batch_details": defaultdict(float),
			"qty": 0,
			"serial_nos": [],
			"last_moves": {},
		}
	)


def get_running_share(row, ratio) -> float:
	"""The ratio of the row's qty, in whole units when its UOM takes whole numbers only."""
	qty = flt(row.transfer_qty) * ratio
	if whole_number_units := get_whole_number_units(row):
		unit = whole_number_units[1]
		return round(qty / unit) * unit
	return qty


def has_serial_or_batch(item_code) -> bool:
	return any(frappe.get_cached_value("Item", item_code, ["has_serial_no", "has_batch_no"]))


def get_bundle_serial_batch(bundle) -> tuple[list, dict]:
	"""Serial nos and batch qty of a bundle, in order."""
	serial_nos, batches = [], defaultdict(float)
	if not bundle:
		return serial_nos, batches

	for entry in frappe.get_all(
		"Serial and Batch Entry",
		filters={"parent": bundle},
		fields=["serial_no", "batch_no", "qty"],
		order_by="idx",
	):
		if entry.serial_no:
			serial_nos.append(entry.serial_no)
		if entry.batch_no:
			batches[entry.batch_no] += abs(flt(entry.qty))

	return serial_nos, batches


def get_finished_goods_left(item_code, data) -> frappe._dict:
	"""Batch qty and serial nos of a finished good that the work order made and has not taken apart, in
	any warehouse."""
	left = frappe._dict(qty=0, batch_details=defaultdict(float), serial_nos=[], last_moves={})
	for row in get_rows_once(data):
		if row.item_code != item_code:
			continue
		if row.purpose == "Manufacture" and not row.s_warehouse:
			_add_inward_material_qty(left, row)
		elif row.purpose == "Disassemble" and row.s_warehouse:
			_deduct_consumed_material_qty(left, row)

	sort_serial_nos_by_number({item_code: left})
	return left


def get_serial_nos_in_batches(serial_nos, batches, row, posted_on) -> list:
	"""Serial nos in the row's warehouse, now and when posted, in order, for the qty picked of each batch."""
	from erpnext.stock.serial_batch_bundle.availability.serial_nos import get_serial_nos_based_on_posting_date

	if not serial_nos:
		return []

	in_stock = get_serial_nos_based_on_posting_date(
		frappe._dict(
			item_code=row.item_code,
			warehouse=row.s_warehouse,
			posting_datetime=posted_on,
			serial_nos=serial_nos,
			check_serial_nos=True,
		),
		ignore_serial_nos=[],
	)
	if not in_stock:
		return []

	batch_of_serial_no = dict(
		frappe.get_all(
			"Serial No",
			filters={
				"name": ("in", in_stock),
				"batch_no": ("in", list(batches)),
				"warehouse": row.s_warehouse,
			},
			fields=["name", "batch_no"],
			as_list=True,
		)
	)
	picked, picked_qty = [], defaultdict(int)
	for serial_no in serial_nos:
		batch_no = batch_of_serial_no.get(serial_no)
		if batch_no and picked_qty[batch_no] < int(batches[batch_no]):
			picked.append(serial_no)
			picked_qty[batch_no] += 1

	return picked


def get_manufacture_sources(item_code, serial_nos, batches, data, posted_on) -> dict:
	"""Qty of each finished good taken apart, by the Manufacture entry of the work order that made it."""
	made = [
		row
		for row in data
		if row.purpose == "Manufacture" and row.item_code == item_code and not row.s_warehouse
	]
	made = sorted(get_rows_once(made), key=lambda row: row.posted_on)
	posted = {row.name: row.posted_on for row in made}
	sources = defaultdict(float)
	if serial_nos:
		# in the order they were made
		taken_apart = set(serial_nos)
		made_by = {serial_no: row.name for row in made for serial_no in row.serial_nos or []}
		for row in made:
			for serial_no in row.serial_nos or []:
				if serial_no in taken_apart and made_by[serial_no] == row.name:
					sources[(row.name, ("fg_serial_no", serial_no))] += 1
	else:
		for batch_no, qty in batches.items():
			made_qty = get_made_batch_qty(item_code, batch_no, data)
			# entries posted after a backdated disassembly only cover what the earlier ones cannot
			for is_later in (False, True):
				shared_by = {
					entry: entry_qty
					for entry, entry_qty in made_qty.items()
					if (posted[entry] > posted_on) == is_later
				}
				if total := sum(shared_by.values()):
					covered = min(qty, total)
					qty -= covered
					for entry, entry_qty in shared_by.items():
						sources[(entry, ("fg_batch_no", batch_no))] += covered * entry_qty / total

	return {source: qty for source, qty in sources.items() if qty}


def get_fg_targets(serial_nos, batches) -> dict:
	"""Qty of each finished good serial no, or batch no when it has none, taken apart."""
	if serial_nos:
		return {("fg_serial_no", serial_no): 1 for serial_no in serial_nos}
	return {("fg_batch_no", batch_no): qty for batch_no, qty in batches.items()}


def get_mapped_materials(entries) -> dict:
	"""Raw material serial / batch nos that Manufacture entries mapped to their finished goods, by entry and
	item, then by finished good."""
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
		.select(
			sed.parent,
			sed.item_code,
			sabe.serial_no,
			sabe.batch_no,
			sabe.qty,
			sabe.fg_serial_no,
			sabe.fg_batch_no,
		)
		.where(
			sed.parent.isin(list(entries))
			& (sed.is_finished_item == 0)
			& (IfNull(sed.s_warehouse, "") != "")
			& (IfNull(sed.t_warehouse, "") == "")
			& (sabb.docstatus == 1)
			& ((IfNull(sabe.fg_serial_no, "") != "") | (IfNull(sabe.fg_batch_no, "") != ""))
		)
		.orderby(sed.idx)
		.orderby(sabe.idx)
	).run(as_dict=True)

	mapped = defaultdict(dict)
	for row in rows:
		material = mapped[(row.parent, row.item_code)].setdefault(get_entry_target(row), get_empty_part())
		add_part(material, row.batch_no, abs(flt(row.qty)), row.serial_no)

	return mapped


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


def get_component_pools(item_code, sources, mapped, consumed, made, disassembly) -> frappe._dict:
	"""The item's raw materials that each Manufacture entry mapped to a finished good taken apart, less
	what other disassemblies gave back for it, and the ones it left unmapped, which all went into its
	finished good when it made only one."""
	given_back = get_parts_given_back(item_code, {target for _entry, target in sources}, disassembly)
	pools = frappe._dict(mapped={}, unmapped={}, unmapped_targets={})
	for entry, target in sources:
		by_target = mapped.get((entry, item_code), {})
		if target in by_target:
			pools.mapped[(entry, target)] = take_out_part(
				copy_part(by_target[target]), given_back.get(target)
			)

		if entry not in pools.unmapped:
			unmapped = copy_part(consumed.get(entry) or get_empty_part())
			for material in by_target.values():
				for batch_no, qty in material.batch_nos.items():
					unmapped.batch_nos[batch_no] = unmapped.batch_nos.get(batch_no, 0) - qty
				unmapped.serial_nos = [
					serial_no for serial_no in unmapped.serial_nos if serial_no not in material.serial_nos
				]
			pools.unmapped[entry] = unmapped
			if len(made.get(entry, ())) == 1:
				pools.unmapped_targets[entry] = target

	return pools


def get_parts_given_back(item_code, targets, disassembly) -> dict:
	"""Serial / batch nos of the item that other submitted disassemblies gave back, by the finished good
	they came out of."""
	values = defaultdict(list)
	for fg_field, value in targets:
		values[fg_field].append(value)

	sed = frappe.qb.DocType("Stock Entry Detail")
	se = frappe.qb.DocType("Stock Entry")
	sabe = frappe.qb.DocType("Serial and Batch Entry")
	rows = (
		frappe.qb.from_(sed)
		.inner_join(se)
		.on(se.name == sed.parent)
		.inner_join(sabe)
		.on(sabe.parent == sed.serial_and_batch_bundle)
		.select(sabe.serial_no, sabe.batch_no, sabe.qty, sabe.fg_serial_no, sabe.fg_batch_no)
		.where(
			(se.purpose == "Disassemble")
			& (se.docstatus == 1)
			& (se.name != disassembly)
			& (sed.item_code == item_code)
			& (IfNull(sed.t_warehouse, "") != "")
			& (
				sabe.fg_serial_no.isin(values["fg_serial_no"] or [""])
				| sabe.fg_batch_no.isin(values["fg_batch_no"] or [""])
			)
		)
	).run(as_dict=True)

	given_back = defaultdict(get_empty_part)
	for row in rows:
		add_part(given_back[get_entry_target(row)], row.batch_no, abs(flt(row.qty)), row.serial_no)

	return given_back


def take_out_part(material, part):
	"""The material without the part."""
	if part:
		for batch_no, qty in part.batch_nos.items():
			material.batch_nos[batch_no] = max(material.batch_nos.get(batch_no, 0) - qty, 0)
		material.serial_nos = [
			serial_no for serial_no in material.serial_nos if serial_no not in part.serial_nos
		]

	return material


def get_empty_part() -> frappe._dict:
	return frappe._dict(batch_nos=defaultdict(float), serial_nos=[])


def copy_part(material) -> frappe._dict:
	return frappe._dict(
		batch_nos=defaultdict(float, material.batch_nos), serial_nos=list(material.serial_nos)
	)


def add_part(material, batch_no, qty, serial_no=None):
	if batch_no:
		material.batch_nos[batch_no] += qty
	if serial_no:
		material.serial_nos.append(serial_no)


def map_parts_to_finished_goods(bundle_name, batch_parts, serial_parts):
	"""Map the entries of a component bundle to the finished goods its parts came out of."""
	if not bundle_name or not any(part[-1] for part in batch_parts + serial_parts):
		return

	serial_targets = dict(serial_parts)
	batch_targets = defaultdict(lambda: defaultdict(float))
	for batch_no, qty, target in batch_parts:
		batch_targets[batch_no][target or (None, None)] += qty

	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	parts_by_entry = {}
	for entry in frappe.get_all(
		"Serial and Batch Entry", filters={"parent": bundle_name}, fields=["name", "serial_no", "batch_no"]
	):
		if entry.serial_no:
			parts_by_entry[entry.name] = [(serial_targets.get(entry.serial_no) or (None, None), 1)]
		elif entry.batch_no in batch_targets:
			parts_by_entry[entry.name] = [
				(target, flt(qty, precision)) for target, qty in batch_targets[entry.batch_no].items()
			]

	split_bundle_entries(bundle_name, parts_by_entry)


def get_made_batch_qty(item_code, batch_no, data) -> dict:
	"""Qty of the batch that each Manufacture entry made, less what disassemblies of that entry took apart."""
	made_qty = defaultdict(float)
	for row in get_rows_once(data):
		if row.item_code != item_code:
			continue
		if row.purpose == "Manufacture" and not row.s_warehouse:
			made_qty[row.name] += get_batch_qty_of_row(row, batch_no)
		elif row.purpose == "Disassemble" and row.s_warehouse and row.source_stock_entry:
			made_qty[row.source_stock_entry] -= get_batch_qty_of_row(row, batch_no)

	precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
	return {entry: qty for entry, qty in made_qty.items() if flt(qty, precision) > 0}


def get_consumed_material(entry, item_code, data) -> frappe._dict:
	"""Qty of each batch, and the serial nos, of a component that a Manufacture entry consumed."""
	consumed = frappe._dict(batch_nos=defaultdict(float), serial_nos=[])
	for row in get_rows_once(data):
		if row.name == entry and row.item_code == item_code and row.s_warehouse:
			for batch_no in row.batch_nos or ([row.batch_no] if row.batch_no else []):
				consumed.batch_nos[batch_no] += get_batch_qty_of_row(row, batch_no)
			consumed.serial_nos += [
				serial_no for serial_no in row.serial_nos or [] if serial_no not in consumed.serial_nos
			]

	return consumed


def get_rows_once(data):
	"""The rows, but one of the rows of an entry, item and warehouse with a bundle: each of them has the
	serial and batch nos of all of them, so the batch no entered on one of them does not count."""
	seen = set()
	for row in data:
		if row.serial_and_batch_bundle:
			key = (row.name, row.item_code, row.s_warehouse or row.warehouse)
			if key in seen:
				continue
			seen.add(key)
			row = frappe._dict(row, batch_no=None)
		yield row


def get_batch_qty_of_row(row, batch_no) -> float:
	if row.batch_nos:
		return abs(flt(row.batch_nos.get(batch_no)))
	return flt(row.qty) if row.batch_no == batch_no else 0.0


def sort_serial_nos_by_number(available_materials):
	serial_nos = [serial_no for material in available_materials.values() for serial_no in material.serial_nos]
	numbers = SerialBatchIdentity("Serial No").get_number_map(serial_nos)
	for material in available_materials.values():
		material.serial_nos.sort(key=lambda name: numbers.get(name, name))


def _get_material_key(row, stock_entry_doc):
	if stock_entry_doc and stock_entry_doc.purpose == "Disassemble":
		return _get_disassembly_material_key(row)
	if row.purpose != "Material Transfer for Manufacture":
		return (row.item_code, row.s_warehouse)
	return (row.item_code, row.warehouse)


def _get_disassembly_material_key(row):
	"""Components can return to a warehouse other than the one they were consumed from, so they
	match by item. Finished and secondary items match by the warehouse they are in."""
	if row.purpose == "Manufacture":
		is_component = bool(row.s_warehouse)
	else:
		is_component = not row.s_warehouse

	if is_component:
		return row.item_code
	return (row.item_code, row.s_warehouse or row.warehouse)


def _update_material_qty(item_data, row, stock_entry_doc):
	is_inward = row.purpose == "Material Transfer for Manufacture" or (
		stock_entry_doc and stock_entry_doc.purpose == "Disassemble" and row.purpose == "Manufacture"
	)
	if is_inward:
		_add_inward_material_qty(item_data, row)
	else:
		_deduct_consumed_material_qty(item_data, row)


def _add_inward_material_qty(item_data, row):
	item_data.qty += row.qty
	if row.batch_no:
		item_data.batch_details[row.batch_no] += row.qty
	elif row.batch_nos:
		for batch_no, qty in row.batch_nos.items():
			item_data.batch_details[batch_no] += abs(qty)
	_extend_serial_nos_from_row(item_data, row)


def _extend_serial_nos_from_row(item_data, row):
	known = set(item_data.serial_nos)
	item_data.serial_nos.extend(
		serial_no
		for serial_no in row.serial_nos or []
		if record_last_move(item_data, row, serial_no) and serial_no not in known
	)


def _deduct_consumed_material_qty(item_data, row):
	item_data.qty -= row.qty
	if row.batch_no:
		item_data.batch_details[row.batch_no] -= row.qty
	elif row.batch_nos:
		for batch_no, qty in row.batch_nos.items():
			item_data.batch_details[batch_no] -= abs(qty)
	_remove_serial_nos_from_available(item_data, row)


def _remove_serial_nos_from_available(item_data, row):
	for serial_no in row.serial_nos or []:
		if record_last_move(item_data, row, serial_no) and serial_no in item_data.serial_nos:
			item_data.serial_nos.remove(serial_no)


def record_last_move(item_data, row, serial_no) -> bool:
	"""False when a row read before was posted later, as that one decides: a serial no taken apart can be
	made again by an entry saved earlier. The rows of the current entry have no posting time and always count."""
	last_move = item_data.last_moves.get(serial_no)
	if row.posted_on and last_move and last_move > row.posted_on:
		return False

	item_data.last_moves[serial_no] = row.posted_on or last_move
	return True


def get_stock_entry_data(work_order, stock_entry_doc=None):
	data = _run_stock_entry_query(work_order, stock_entry_doc)
	if not data:
		return []
	_enrich_with_bundle_data(data, stock_entry_doc)
	for row in data:
		if row.serial_no and not row.serial_nos:
			row.serial_nos = SerialBatchIdentity("Serial No").resolve(
				row.item_code, get_serial_nos(row.serial_no), ignore_permissions=True
			)
	return data


def _run_stock_entry_query(work_order, stock_entry_doc):
	se = frappe.qb.DocType("Stock Entry")
	sed = frappe.qb.DocType("Stock Entry Detail")
	query = _build_stock_entry_base_query(se, sed, work_order)
	query = _apply_stock_entry_purpose_filter(query, se, sed, stock_entry_doc)
	return query.run(as_dict=1)


def _build_stock_entry_base_query(se, sed, work_order):
	return (
		frappe.qb.from_(se)
		.from_(sed)
		.select(
			sed.item_name,
			sed.original_item,
			sed.item_code,
			sed.transfer_qty.as_("qty"),
			sed.t_warehouse.as_("warehouse"),
			sed.s_warehouse.as_("s_warehouse"),
			sed.description,
			sed.stock_uom,
			sed.expense_account,
			sed.cost_center,
			sed.serial_and_batch_bundle,
			sed.batch_no,
			sed.serial_no,
			se.purpose,
			se.name,
			se.source_stock_entry,
			CombineDatetime(se.posting_date, se.posting_time).as_("posted_on"),
		)
		.where((se.name == sed.parent) & (se.work_order == work_order) & (se.docstatus == 1))
		.orderby(se.creation, sed.item_code, sed.idx)
	)


def _apply_stock_entry_purpose_filter(query, se, sed, stock_entry_doc):
	if stock_entry_doc and stock_entry_doc.purpose == "Disassemble":
		query = query.where(se.purpose.isin(["Disassemble", "Manufacture"]))
		return query.where(se.name != stock_entry_doc.name)
	query = query.where(
		se.purpose.isin(
			["Manufacture", "Material Consumption for Manufacture", "Material Transfer for Manufacture"]
		)
	)
	return query.where(IfNull(sed.s_warehouse, "") != "")


def _enrich_with_bundle_data(data, stock_entry_doc):
	from erpnext.stock.serial_batch_bundle.bundle_entries import get_voucher_wise_serial_batch_from_bundle

	voucher_nos = [row.get("name") for row in data if row.get("name")]
	if not voucher_nos:
		return
	bundle_data = get_voucher_wise_serial_batch_from_bundle(voucher_no=voucher_nos)
	for row in data:
		key = _get_bundle_key(row, stock_entry_doc)
		if bundle_data.get(key):
			row.update(bundle_data.get(key))


def _get_bundle_key(row, stock_entry_doc):
	if stock_entry_doc and stock_entry_doc.purpose == "Disassemble":
		return (row.item_code, row.s_warehouse or row.warehouse, row.name)
	if row.purpose != "Material Transfer for Manufacture":
		return (row.item_code, row.s_warehouse, row.name)
	return (row.item_code, row.warehouse, row.name)
