from collections import defaultdict
from functools import cached_property
from math import floor

import frappe
from frappe import _
from frappe.query_builder.functions import IfNull, Min, NullIf, Sum
from frappe.utils import cint, flt, format_datetime, get_link_to_form
from pypika.terms import Case

import erpnext
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.serial_batch_bundle import SerialBatchCreation
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.utils import get_combine_datetime

from .carried_cost import CONSUMPTION
from .manufacturing import (
	get_bom_items,
	get_production_item_details,
	get_secondary_item_qty,
	get_secondary_items,
)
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


class DisassembleStockEntry(BaseStockEntry):
	@cached_property
	def consumption_entries(self) -> list[str]:
		"""Entries that consumed raw materials of the Work Order apart from its Manufacture entries.
		With semi-finished goods they belong to an operation, not to the finished good."""
		if not self.doc.work_order or frappe.get_cached_value(
			"Work Order", self.doc.work_order, "track_semi_finished_goods"
		):
			return []

		return self.get_submitted_entries(CONSUMPTION)

	@cached_property
	def source_entries(self) -> list[str]:
		"""Entries whose rows this disassembly reverses one by one."""
		return [name for name in (self.doc.source_stock_entry, *self.consumption_entries) if name]

	def validate(self):
		self.set_work_order_from_source()
		self.require_access(self.consumption_entries)
		self.set_source_entry_of_rows()
		self.validate_warehouse()

	def set_work_order_from_source(self):
		"""Without its Work Order, a disassembly would be missed by the order's disassembled qty. That qty
		counts the final item only, so entries of orders with semi-finished goods are left as they are."""
		if not self.doc.source_stock_entry or self.doc.work_order:
			return

		work_order = frappe.db.get_value("Stock Entry", self.doc.source_stock_entry, "work_order")
		if work_order and not frappe.get_cached_value("Work Order", work_order, "track_semi_finished_goods"):
			self.doc.work_order = work_order

	def set_source_entry_of_rows(self):
		"""Progress and the cancellation of the source entry both rely on this link."""
		linked_rows = [row for row in self.doc.items if row.ste_detail]
		if not linked_rows:
			return

		source_entries = dict(
			frappe.get_all(
				"Stock Entry Detail",
				filters={"name": ("in", [row.ste_detail for row in linked_rows])},
				fields=["name", "parent"],
				as_list=True,
			)
		)
		for row in linked_rows:
			row.against_stock_entry = source_entries.get(row.ste_detail)

	def validate_warehouse(self):
		for row in self.doc.items:
			if not row.s_warehouse and not row.t_warehouse:
				frappe.throw(_("Source or Target Warehouse is required for item {0}").format(row.item_code))

	def validate_posting_datetime_with_source_entry(self):
		"""The components take the rates of the source entries, so it cannot be posted before them."""
		linked_entries = {self.doc.source_stock_entry, *(row.against_stock_entry for row in self.doc.items)}
		source_entries = [name for name in self.source_entries if name in linked_entries]
		if not source_entries:
			return

		sources = frappe.get_all(
			"Stock Entry",
			filters={"name": ("in", source_entries)},
			fields=["name", "purpose", "posting_date", "posting_time"],
		)
		for source in sources:
			source.posting_datetime = get_combine_datetime(source.posting_date, source.posting_time)
		source = max(sources, key=lambda source: source.posting_datetime)
		posting_datetime = get_combine_datetime(self.doc.posting_date, self.doc.posting_time)
		if posting_datetime >= source.posting_datetime:
			return

		if source.purpose == CONSUMPTION:
			message = _(
				"Posting Date and Time {0} cannot be before {1}, when Stock Entry {2} consumed the raw materials."
			)
		else:
			message = _(
				"Posting Date and Time {0} cannot be before {1}, when Stock Entry {2} manufactured this finished good."
			)
		frappe.throw(
			message.format(
				frappe.bold(format_datetime(posting_datetime)),
				frappe.bold(format_datetime(source.posting_datetime)),
				get_link_to_form("Stock Entry", source.name),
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
		"""Every row must reverse one source row: same item, opposite direction, and for materials the
		stock qty derived from the source."""
		source_fg_qty = self.get_source_fg_qty()
		if not source_fg_qty:
			return self.validate_materials_against_bom()

		progress = self.get_disassembly_progress(source_fg_qty)
		expected_rows = [
			(source_row, self.get_component_qty(source_row, progress) * flt(source_row.conversion_factor))
			for source_row in self.get_items_from_manufacture_stock_entry()
		]
		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		self.validate_no_missing_components(expected_rows, precision, _qty_tolerance(precision))

		expected_by_name, expected_by_item = {}, {}
		for source_row, qty in expected_rows:
			if source_row.get("name"):
				expected_by_name[source_row.name] = (source_row, qty)
			if source_row.is_finished_item or not source_row.get("name"):
				expected_by_item[source_row.item_code] = (source_row, qty)

		reversed_rows = set()
		for row in self.doc.items:
			source_row, expected_qty = (
				expected_by_name.get(row.ste_detail)
				if row.ste_detail
				else expected_by_item.get(row.item_code)
			) or (None, 0)
			self.validate_row_against_source(row, source_row)
			if row.is_finished_item:
				continue  # qty is covered by validate_finished_good_consumption

			key = row.ste_detail or row.item_code
			if key in reversed_rows:
				frappe.throw(
					_("Row #{0}: Item {1} is already returned by another row of this disassembly.").format(
						row.idx, frappe.bold(row.item_code)
					),
					title=_("Duplicate Disassembly Item"),
				)
			reversed_rows.add(key)
			self.validate_row_qty(row, source_row, expected_qty)

	def validate_row_against_source(self, row, source_row):
		if (
			not source_row
			or source_row.item_code != row.item_code
			or cint(source_row.is_finished_item) != cint(row.is_finished_item)
		):
			frappe.throw(
				_(
					"Row #{0}: Item {1} is not part of the source manufacture entry and cannot be "
					"added to this disassembly."
				).format(row.idx, frappe.bold(row.item_code)),
				title=_("Invalid Disassembly Item"),
			)

		if source_row.s_warehouse and (row.s_warehouse or not row.t_warehouse):
			frappe.throw(
				_("Row #{0}: Item {1} must only have a Target Warehouse, as it returns to stock.").format(
					row.idx, frappe.bold(row.item_code)
				),
				title=_("Invalid Disassembly Warehouse"),
			)
		if not source_row.s_warehouse and (row.t_warehouse or not row.s_warehouse):
			frappe.throw(
				_("Row #{0}: Item {1} must only have a Source Warehouse, as it leaves the stock.").format(
					row.idx, frappe.bold(row.item_code)
				),
				title=_("Invalid Disassembly Warehouse"),
			)

	def validate_row_qty(self, row, source_row, expected_qty):
		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		if abs(flt(row.transfer_qty, precision) - flt(expected_qty, precision)) > _qty_tolerance(precision):
			frappe.throw(
				_(
					"Row #{0}: Item {1} quantity ({2} in stock UOM) does not match the quantity "
					"derived from the source ({3}). Do not change the UOM, conversion factor or "
					"quantity of disassembly rows."
				).format(
					row.idx,
					frappe.bold(row.item_code),
					flt(row.transfer_qty, precision),
					flt(expected_qty, precision),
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
		if not self.doc.source_stock_entry:
			# rows of consumption entries are linked to their source, all others are matched by item
			key = (
				Case()
				.when(SED.against_stock_entry.isin(self.consumption_entries or [""]), SED.ste_detail)
				.else_(SED.item_code)
			)
			return self.get_progress(SE.work_order == self.doc.work_order, key, source_fg_qty)

		return self.get_progress(
			SE.source_stock_entry == self.doc.source_stock_entry, SED.ste_detail, source_fg_qty
		)

	@cached_property
	def consumption_return_qty(self) -> dict[str, float]:
		"""Stock qty that this disassembly returns, by consumption row. Those entries serve every
		Manufacture entry of the Work Order, so each material is shared over its produced qty."""
		SE = frappe.qb.DocType("Stock Entry")
		SED = frappe.qb.DocType("Stock Entry Detail")
		work_order = frappe.db.get_value(
			"Work Order", self.doc.work_order, ["qty", "produced_qty", "process_loss_qty"], as_dict=True
		)
		progress = self.get_progress(
			SE.work_order == self.doc.work_order, SED.ste_detail, flt(work_order.produced_qty)
		)
		received = Case().when(SED.t_warehouse != "", SED.item_code)
		returned_qty = self.get_progress(
			SE.work_order == self.doc.work_order, received, flt(work_order.produced_qty)
		).moved_qty
		manufacture_return_qty = self.get_manufacture_return_qty()

		materials = defaultdict(lambda: frappe._dict(rows=[], own_rows=[]))
		for row in self.get_consumed_rows():
			row.rest = max(flt(row.transfer_qty) - progress.moved_qty.get(row.name, 0), 0)
			material = materials[row.item_code]
			(material.rows if row.purpose == CONSUMPTION else material.own_rows).append(row)

		self.validate_no_material_consumed_ahead(materials.values(), work_order)
		return_qty = {}
		for item_code, material in materials.items():
			used_qty = sum(flt(row.transfer_qty) for row in material.rows)
			used_qty *= self.get_used_share(material.rows, work_order)
			used_qty += sum(flt(row.transfer_qty) for row in material.own_rows)
			due_qty = used_qty * progress.share_to_date - returned_qty.get(item_code, 0)
			return_qty.update(
				self.share_over_rows(due_qty - manufacture_return_qty[item_code], material.rows)
			)
		return return_qty

	def get_manufacture_return_qty(self) -> dict[str, float]:
		"""Stock qty that this disassembly returns from the rows of Manufacture entries, by item."""
		progress = self.get_disassembly_progress(self.get_source_fg_qty())
		return_qty = defaultdict(float)
		for row in self.get_items_from_manufacture_stock_entry():
			if row.s_warehouse and row.parent not in self.consumption_entries:
				return_qty[row.item_code] += self.get_component_stock_qty(row, progress)
		return return_qty

	def get_consumed_rows(self) -> list[frappe._dict]:
		"""Raw material rows of the consumption and Manufacture entries of the Work Order."""
		SE = frappe.qb.DocType("Stock Entry")
		SED = frappe.qb.DocType("Stock Entry Detail")
		return (
			frappe.qb.from_(SED)
			.join(SE)
			.on(SED.parent == SE.name)
			.select(
				SED.name,
				SED.parent,
				SED.item_code,
				SED.original_item,
				SED.uom,
				SED.qty,
				SED.stock_uom,
				SED.conversion_factor,
				SED.transfer_qty,
				SE.purpose,
				SE.fg_completed_qty,
			)
			.where(
				(SE.work_order == self.doc.work_order)
				& (SE.docstatus == 1)
				& SE.purpose.isin([CONSUMPTION, "Manufacture"])
				& (SED.s_warehouse != "")
			)
			.orderby(SE.creation, SE.name, SED.idx)
			.run(as_dict=True)
		)

	def validate_no_material_consumed_ahead(self, materials, work_order):
		"""With a planned item on both kinds of entry, nothing tells which of them the finished goods made so
		far used. That only matters when more was consumed than they need."""
		processed_qty = flt(work_order.produced_qty) + flt(work_order.process_loss_qty)
		if processed_qty >= flt(work_order.qty):
			return

		required_qty = defaultdict(float)
		for row in frappe.get_all(
			"Work Order Item", filters={"parent": self.doc.work_order}, fields=["item_code", "required_qty"]
		):
			required_qty[row.item_code] += flt(row.required_qty) * processed_qty / work_order.qty

		used_qty = defaultdict(lambda: defaultdict(float))
		for material in materials:
			used_share = self.get_used_share(material.rows, work_order)
			for row in material.rows + material.own_rows:
				share = used_share if row.purpose == CONSUMPTION else 1
				used_qty[row.original_item or row.item_code][row.purpose] += flt(row.transfer_qty) * share

		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		for item_code, qty_by_purpose in used_qty.items():
			if len(qty_by_purpose) < 2 or not required_qty.get(item_code):
				continue
			if flt(sum(qty_by_purpose.values()), precision) > flt(required_qty[item_code], precision):
				self.throw_material_consumed_ahead(item_code)

	def throw_material_consumed_ahead(self, item_code):
		frappe.throw(
			_(
				"Item {0} was consumed in both Manufacture and Material Consumption entries of Work Order {1}, "
				"and more than the finished goods made so far need. Manufacture the remaining quantity first, "
				"or cancel the Material Consumption entries that were not used yet."
			).format(frappe.bold(item_code), get_link_to_form("Work Order", self.doc.work_order)),
			title=_("Material Consumed Ahead"),
		)

	def get_used_share(self, rows, work_order) -> float:
		"""Share of a consumed material that the finished goods made so far used. The rest was consumed
		ahead, unless the finished goods take their cost from these entries and so carry all of it."""
		if self.doc.is_rm_cost_from_consumption_entries():
			return 1

		processed_qty = flt(work_order.produced_qty) + flt(work_order.process_loss_qty)
		return processed_qty / max(processed_qty, self.get_covered_qty(rows, flt(work_order.qty)))

	def get_covered_qty(self, rows, planned_qty) -> float:
		"""Finished goods the consumption entries were made for, overproduction included. Entries made once
		the planned qty is covered add material to it."""
		precision = frappe.get_precision("Work Order", "qty")
		covered_qty = 0.0
		for fg_qty in {row.parent: flt(row.fg_completed_qty) for row in rows}.values():
			if covered_qty < planned_qty:
				covered_qty = flt(covered_qty + fg_qty, precision)

		allowance = frappe.db.get_single_value(
			"Manufacturing Settings", "overproduction_percentage_for_work_order"
		)
		return min(covered_qty, planned_qty * (1 + flt(allowance) / 100))

	def share_over_rows(self, due_qty, rows) -> dict[str, float]:
		"""Share a qty over the rows by what each still holds. What a row cannot return because of
		rounding goes to the next one, so whole units are not lost per row."""
		rest = sum(row.rest for row in rows)
		share = min(max(due_qty / rest, 0), 1) if rest else 0
		return_qty, due = {}, 0.0
		for row in rows:
			due += row.rest * share
			return_qty[row.name] = max(min(self.round_to_row_units(due, row), row.rest), 0)
			due -= return_qty[row.name]
		return return_qty

	def round_to_row_units(self, stock_qty, row) -> float:
		if whole_number_units := get_whole_number_units(row):
			step = whole_number_units[1]
			precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
			return floor(flt(stock_qty / step, precision)) * step

		precision = frappe.get_precision("Stock Entry Detail", "qty")
		return flt(stock_qty / flt(row.conversion_factor), precision) * flt(row.conversion_factor)

	def get_progress(self, source_filter, key, source_fg_qty) -> frappe._dict:
		SE = frappe.qb.DocType("Stock Entry")
		SED = frappe.qb.DocType("Stock Entry Detail")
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

	def get_component_qty(self, source_row, progress) -> float:
		"""Qty in the UOM of the source row, as it is entered on the disassembly."""
		stock_qty = self.get_component_stock_qty(source_row, progress)
		return flt(
			stock_qty / flt(source_row.conversion_factor), frappe.get_precision("Stock Entry Detail", "qty")
		)

	def get_component_stock_qty(self, source_row, progress) -> float:
		"""Stock qty of a source row this disassembly moves, taken off the running total so the
		disassembly that completes the source takes the remainder. Whole-number rows are rounded down."""
		if source_row.parent in self.consumption_entries:
			return self.consumption_return_qty.get(source_row.name, 0)

		precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
		whole_number_units = get_whole_number_units(source_row)
		moved_qty = progress.moved_qty.get(source_row.get("name") or source_row.item_code, 0)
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

		self.set_work_order_from_source()

		# Auto-set source_stock_entry if WO has exactly one manufacture entry
		if not self.doc.get("source_stock_entry") and self.doc.work_order:
			manufacture_entries = self.get_submitted_entries("Manufacture")
			self.require_access(manufacture_entries)
			if len(manufacture_entries) == 1:
				self.doc.source_stock_entry = manufacture_entries[0]

		if self.doc.work_order:
			erpnext.require_permission("Work Order", self.doc.work_order)
		self.require_access(self.consumption_entries)

		if self.doc.get("source_stock_entry"):
			return self._add_items_for_disassembly_from_stock_entry()

		if self.doc.work_order:
			return self._add_items_for_disassembly_from_work_order()

		return self._add_items_for_disassembly_from_bom()

	def get_submitted_entries(self, purpose) -> list[str]:
		return frappe.get_all(
			"Stock Entry",
			filters={"work_order": self.doc.work_order, "purpose": purpose, "docstatus": 1},
			pluck="name",
		)

	def require_access(self, entries):
		for name in entries:
			erpnext.require_permission("Stock Entry", name)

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

		qty = self.get_component_qty(source_row, progress)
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
			# a material consumed at zero value returns at zero value, not at the rate of its warehouse
			"allow_zero_valuation_rate": 1 if t_warehouse and not flt(source_row.basic_rate) else 0,
		}

	def _append_disassembly_item(self, source_row, progress):
		qty, s_warehouse, t_warehouse = self._get_disassembly_warehouses(source_row, progress)
		if not qty:
			return
		item = self._build_disassembly_item_dict(source_row, qty, s_warehouse, t_warehouse)
		if source_row.get("name"):
			item.update({"against_stock_entry": source_row.parent, "ste_detail": source_row.name})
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

		source_rows = []
		if self.source_entries:
			source_rows = (
				query.select(SED.name, SED.parent, SED.qty, SED.transfer_qty, *common_fields)
				.where(SE.name.isin(self.source_entries))
				.orderby(SE.creation, SE.name, SED.idx)
				.run(as_dict=True)
			)
		if self.doc.source_stock_entry:
			return source_rows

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

		return source_rows + rows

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
		if self.source_entries:
			self._set_serial_batch_for_disassembly_from_stock_entry()
		if not self.doc.source_stock_entry:
			self._set_serial_batch_for_disassembly_from_available_materials()

	def _set_serial_batch_for_disassembly_from_stock_entry(self):
		from erpnext.stock.serial_batch_bundle.bundle_entries import get_voucher_wise_serial_batch_from_bundle

		bundle_data = get_voucher_wise_serial_batch_from_bundle(voucher_no=self.source_entries)
		source_rows_by_name = {r.name: r for r in self.get_items_from_manufacture_stock_entry()}
		own_by_row = self.get_serial_batches_by_source_row()
		used = self.get_serial_batches_used_by_earlier_disassemblies()
		for row in self.doc.items:
			if not row.ste_detail:
				continue
			source_row = source_rows_by_name.get(row.ste_detail)
			if source_row:
				self._apply_bundle_to_disassembly_row(
					row, source_row, bundle_data, used, own_by_row[source_row.name]
				)

	def get_serial_batches_by_source_row(self) -> dict[str, set]:
		from erpnext.stock.serial_batch_bundle.bundle_entries import get_ledgers_from_serial_batch_bundle

		by_row = defaultdict(set)
		for entry in get_ledgers_from_serial_batch_bundle(voucher_no=self.source_entries):
			by_row[entry.voucher_detail_no].update((entry.serial_no, entry.batch_no))
		return by_row

	def get_serial_batches_used_by_earlier_disassemblies(self) -> frappe._dict:
		"""Serial nos by source entry, and batch qty by source entry and warehouse, that submitted
		disassemblies already moved."""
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
				source.parent.as_("voucher_no"),
				IfNull(NullIf(source.s_warehouse, ""), source.t_warehouse).as_("warehouse"),
				SBE.serial_no,
				SBE.batch_no,
				SBE.qty,
			)
			.where(
				source.parent.isin(self.source_entries) & (SE.purpose == "Disassemble") & (SE.docstatus == 1)
			)
			.run(as_dict=True)
		)

		used = frappe._dict(serial_nos=defaultdict(set), batch_qty=defaultdict(lambda: defaultdict(float)))
		for row in rows:
			if row.serial_no:
				used.serial_nos[row.voucher_no].add(row.serial_no)
			if row.batch_no:
				used.batch_qty[(row.voucher_no, row.warehouse)][row.batch_no] += abs(flt(row.qty))
		return used

	def _apply_bundle_to_disassembly_row(self, row, source_row, bundle_data, used, own):
		source_warehouse = source_row.s_warehouse or source_row.t_warehouse
		key = (source_row.item_code, source_warehouse, source_row.parent)
		source_bundle = self.put_own_first(bundle_data.get(key, {}), own)
		used_batch_qty = used.batch_qty[(source_row.parent, source_warehouse)]
		used_serial_nos = used.serial_nos[source_row.parent]
		batches = self._extract_batches(source_row, source_bundle, row, used_batch_qty)
		serial_nos = self._extract_serial_nos(source_row, source_bundle, row, used_serial_nos)
		self._set_serial_batch_bundle_for_disassembly_row(row, serial_nos, batches)

		used_serial_nos.update(serial_nos)
		for batch_no, qty in batches.items():
			used_batch_qty[batch_no] += qty

	@staticmethod
	def put_own_first(source_bundle, own) -> dict:
		"""Rows of the same item and warehouse share the bundle, so each takes what it moved itself first."""
		return {
			"serial_nos": sorted(source_bundle.get("serial_nos") or [], key=lambda name: name not in own),
			"batch_nos": dict(
				sorted((source_bundle.get("batch_nos") or {}).items(), key=lambda batch: batch[0] not in own)
			),
		}

	def _extract_batches(self, source_row, source_bundle, row, used_batch_qty):
		"""Fill the row from the source batches in order, skipping qty earlier disassemblies moved."""
		if source_bundle.get("batch_nos"):
			precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")
			remaining = {
				batch_no: flt(abs(flt(qty)) - used_batch_qty[batch_no], precision)
				for batch_no, qty in source_bundle["batch_nos"].items()
			}
			return self._collect_available_batches(
				{batch_no: qty for batch_no, qty in remaining.items() if qty > 0}, row.transfer_qty
			)
		if source_row.batch_no:
			return {source_row.batch_no: row.transfer_qty}
		return {}

	def _extract_serial_nos(self, source_row, source_bundle, row, used_serial_nos):
		if source_bundle.get("serial_nos"):
			serial_nos = get_serial_nos(source_bundle["serial_nos"])
		elif source_row.serial_no:
			serial_nos = SerialBatchIdentity("Serial No").resolve(
				source_row.item_code, get_serial_nos(source_row.serial_no), ignore_permissions=True
			)
		else:
			return []

		return [serial_no for serial_no in serial_nos if serial_no not in used_serial_nos][
			: int(row.transfer_qty)
		]

	def _set_serial_batch_for_disassembly_from_available_materials(self):
		available_materials = get_available_materials(self.doc.work_order, self.doc)
		for row in self.doc.items:
			if row.ste_detail:
				continue
			key = row.item_code if row.t_warehouse else (row.item_code, row.s_warehouse)
			materials = available_materials.get(key)
			if materials:
				self._apply_available_material_bundle(row, materials)

	def _apply_available_material_bundle(self, row, materials):
		batches = self._collect_available_batches(materials.batch_details, row.transfer_qty)
		serial_nos = materials.serial_nos[: int(row.transfer_qty)] if materials.serial_nos else []
		self._set_serial_batch_bundle_for_disassembly_row(row, serial_nos, batches)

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


def get_available_materials(work_order, stock_entry_doc=None) -> dict:
	data = get_stock_entry_data(work_order, stock_entry_doc=stock_entry_doc)
	available_materials = {}
	for row in data:
		key = _get_material_key(row, stock_entry_doc)
		if key not in available_materials:
			available_materials[key] = frappe._dict(
				{"item_details": row, "batch_details": defaultdict(float), "qty": 0, "serial_nos": []}
			)
		_update_material_qty(available_materials[key], row, stock_entry_doc)
	sort_serial_nos_by_number(available_materials)
	return available_materials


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
	item_data.serial_nos.extend(serial_no for serial_no in row.serial_nos or [] if serial_no not in known)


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
		if serial_no in item_data.serial_nos:
			item_data.serial_nos.remove(serial_no)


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
			sed.qty,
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
		)
		.where((se.name == sed.parent) & (se.work_order == work_order) & (se.docstatus == 1))
		.orderby(se.creation, sed.item_code, sed.idx)
	)


def _apply_stock_entry_purpose_filter(query, se, sed, stock_entry_doc):
	if stock_entry_doc and stock_entry_doc.purpose == "Disassemble":
		query = query.where(se.purpose.isin(["Disassemble", "Manufacture"]))
		# rows returned from consumption entries take their serial nos and batches from those entries
		consumption = frappe.qb.DocType("Stock Entry").as_("consumption")
		consumption_entries = (
			frappe.qb.from_(consumption)
			.select(consumption.name)
			.where(
				(consumption.work_order == stock_entry_doc.work_order) & (consumption.purpose == CONSUMPTION)
			)
		)
		query = query.where(IfNull(sed.against_stock_entry, "").notin(consumption_entries))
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
