# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from collections import defaultdict
from datetime import timedelta

import frappe
from frappe import _, bold, json, msgprint
from frappe.model.docstatus import DocStatus
from frappe.permissions import get_allowed_docs_for_doctype, get_user_permissions
from frappe.query_builder import Criterion
from frappe.query_builder.functions import Coalesce, IfNull, Sum
from frappe.utils import add_to_date, cint, cstr, flt, get_link_to_form, now
from frappe.utils.data import DateTimeLikeObject

import erpnext
from erpnext import _refuse
from erpnext.accounts.default_accounts import STOCK_ADJUSTMENT, get_default_account
from erpnext.controllers.stock_controller import StockController
from erpnext.stock.doctype.batch.batch import get_available_batches
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import (
	get_document_wise_inventory_dimensions,
	get_inventory_dimensions,
)
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.doctype.stock_reconciliation_item.stock_reconciliation_item import StockReconciliationItem
from erpnext.stock.get_item_details import get_conversion_factor
from erpnext.stock.serial_batch_bundle.availability.batches import get_batch_qty_for_stock
from erpnext.stock.serial_batch_bundle.availability.serial_nos import (
	get_available_serial_nos,
	get_serial_nos_based_on_posting_date,
)
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.utils import (
	_get_incoming_rate,
	_get_stock_balance,
	check_company,
	check_warehouse_company,
	get_combine_datetime,
	get_valuation_method,
)
from erpnext.stock.valuation_adjustment import ADJUSTMENT_ENTRY, AdjustmentEntry


class OpeningEntryAccountError(frappe.ValidationError):
	pass


class EmptyStockReconciliationItemsError(frappe.ValidationError):
	pass


class StockReconciliation(StockController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.stock_reconciliation_item.stock_reconciliation_item import (
			StockReconciliationItem,
		)

		amended_from: DF.Link | None
		company: DF.Link
		cost_center: DF.Link | None
		difference_amount: DF.Currency
		expense_account: DF.Link | None
		is_made_from_valuation_comparison: DF.Check
		items: DF.Table[StockReconciliationItem]
		naming_series: DF.Literal["MAT-RECO-.YYYY.-"]
		posting_date: DF.Date
		posting_time: DF.Time
		purpose: DF.Literal["", "Opening Stock", "Stock Reconciliation", "Adjustment Entry"]
		scan_barcode: DF.Data | None
		scan_mode: DF.Check
		set_posting_time: DF.Check
		set_warehouse: DF.Link | None
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.head_row = ["Item Code", "Warehouse", "Quantity", "Valuation Rate"]

	def validate(self):
		from erpnext.stock.doctype.putaway_rule.putaway_rule import validate_putaway_capacity
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService
		from erpnext.stock.services.serial_batch_validation_service import SerialBatchValidationService

		if self.purpose == ADJUSTMENT_ENTRY:
			self.validate_adjustment_entry()
			return

		self.validate_standard_cost_items()
		self.validate_items_exist()
		if not self.expense_account:
			self.expense_account = get_default_account(self.company, STOCK_ADJUSTMENT)
		if not self.cost_center:
			self.cost_center = frappe.get_cached_value("Company", self.company, "cost_center")
		self.validate_posting_time()
		self.round_row_qty()
		self.set_current_serial_and_batch_bundle()
		self.set_new_serial_and_batch_bundle()
		SerialBatchValidationService(self).validate_duplicate_serial_and_batch_bundle("items")
		self.remove_items_with_no_change()
		self.validate_serial_and_batch_bundle()
		self.validate_data()
		self.change_row_indexes()
		self.validate_batches_counted_once()
		self.validate_expense_account()
		self.validate_opening_stock()
		self.validate_customer_provided_item()
		self.set_zero_value_for_customer_provided_items()
		SerialBatchBundleService(self).clean_serial_nos()
		self.set_total_qty_and_amount()
		validate_putaway_capacity(self)
		self.validate_inventory_dimension()
		self.validate_zero_count_with_dimension()
		self.validate_stock_with_inventory_dimension()
		# validate() does not call super(), so the shared check runs here
		self.validate_inventory_dimension_mandatory()
		self.validate_uom_is_integer("stock_uom", "qty")

		if self._action == "submit":
			self.validate_reserved_stock()

	def validate_adjustment_entry(self):
		"""An Adjustment Entry resets each item-warehouse to its rows (erpnext.stock.valuation_adjustment),
		so none of the counting a reconciliation does applies to it."""
		AdjustmentEntry(self).validate_made_from_report()

		if not self.expense_account:
			self.expense_account = get_default_account(self.company, STOCK_ADJUSTMENT)
		if not self.cost_center:
			self.cost_center = frappe.get_cached_value("Company", self.company, "cost_center")

		self.validate_posting_time()
		self.validate_expense_account()
		AdjustmentEntry(self).validate()

		if self._action == "submit":
			self.validate_reserved_stock()

	def on_update(self):
		super().on_update()
		self.set_serial_and_batch_bundle(ignore_validate=True)

	def validate_stock_with_inventory_dimension(self):
		"""Refuse a count that would change the total, but not the qty of the dimension the stock has."""
		# the qty of a dimension is known only when every stock document records it
		dimensions = [d for d in get_inventory_dimensions() if d.apply_to_all_doctypes]
		# an Item Standard Cost changes only the rate of the stock
		if not dimensions or self.flags.via_item_standard_cost:
			return

		rows = [row for row in self.items if self.may_count_stock_with_dimension(row)]
		if not rows:
			return

		counted_stock = self.get_counted_stock(rows)
		values_by_stock = self.get_dimension_values(rows, [d.fieldname for d in dimensions])
		for dimension in dimensions:
			refused, other_values = [], []
			for row, stocks in zip(rows, counted_stock, strict=True):
				values = set().union(*(values_by_stock[stock, dimension.fieldname] for stock in stocks))
				# the ledger holds an autoincrement name as text
				if selected := cstr(row.get(dimension.source_fieldname)):
					if values - {selected}:
						other_values.append(str(row.idx))
				elif values - {""}:
					value = cstr(self.get_dimension_of_batch_from_parent(row, dimension))
					if values != {value}:
						refused.append(str(row.idx))
					elif self.docstatus == 1:
						row.set(dimension.source_fieldname, value)

			if refused:
				frappe.throw(
					_(
						"Rows {0}: the items have stock with the inventory dimension {1} in these warehouses, so Stock Reconciliation cannot change it. Use a Material Receipt or Material Issue with the dimension instead."
					).format(", ".join(refused), bold(dimension.dimension_name)),
					title=_("Stock with Inventory Dimension"),
				)

			if other_values:
				frappe.throw(
					_(
						"Rows {0}: the batches have stock without the selected inventory dimension {1}. Clear the dimension if none of the stock has one. Otherwise, use a Material Receipt or Material Issue with the dimension."
					).format(", ".join(other_values), bold(dimension.dimension_name)),
					title=_("Stock with Inventory Dimension"),
				)

	@staticmethod
	def may_count_stock_with_dimension(row) -> bool:
		has_serial_no, has_batch_no = frappe.get_cached_value(
			"Item", row.item_code, ["has_serial_no", "has_batch_no"]
		)
		# the ledger checks the dimension of each serial number itself
		if has_serial_no:
			return False

		if row.current_qty:
			return True

		# a total of zero can hide stock with a dimension, if an entry without it took the stock out
		if has_batch_no:
			has_batch = row.serial_and_batch_bundle or (row.use_serial_batch_fields and row.batch_no)
			return bool(row.qty and has_batch)

		has_dimension = any(row.get(d.source_fieldname) for d in get_inventory_dimensions())
		return bool(row.qty and not has_dimension)

	def get_dimension_of_batch_from_parent(self, row, dimension) -> str | None:
		from erpnext.stock.services.stock_ledger_service import StockLedgerService

		if dimension.fetch_from_parent and frappe.get_cached_value("Item", row.item_code, "has_batch_no"):
			return StockLedgerService(self).get_dimension_from_parent(dimension)

	def get_counted_stock(
		self, rows, bundle_fields=("current_serial_and_batch_bundle", "serial_and_batch_bundle")
	) -> list[set[tuple[str, str, str | None]]]:
		"""Return the (item, warehouse, batch) each row counts, in the order of the rows.
		The batch is None for a row that selects no batch."""
		# a batch with a qty of zero is only in the new bundle
		bundles = [row.get(field) for row in rows for field in bundle_fields]
		bundle_batches = defaultdict(set)
		for entry in frappe.get_all(
			"Serial and Batch Entry",
			fields=["parent", "batch_no"],
			filters={"parent": ("in", [bundle for bundle in bundles if bundle]), "batch_no": ("is", "set")},
		):
			bundle_batches[entry.parent].add(entry.batch_no)

		counted_stock = []
		for row in rows:
			batches = set().union(*(bundle_batches[row.get(field)] for field in bundle_fields))
			# otherwise the batch is a leftover that the entries do not use
			if row.use_serial_batch_fields and row.batch_no:
				batches = batches | {row.batch_no}
			counted_stock.append({(row.item_code, row.warehouse, batch_no) for batch_no in batches or {None}})

		return counted_stock

	def get_dimension_values(self, rows, fieldnames) -> dict[tuple[tuple, str], set[str]]:
		"""Return the values that hold a qty of each (item, warehouse, batch), by stock and dimension.
		The value is "" for stock without the dimension, the batch is None for the stock of all batches."""
		# by all dimensions together, because opposite quantities can cancel out in the total of one
		qty_by_stock = defaultdict(float)
		for entry in self.get_qty_by_dimensions(rows, fieldnames):
			combination = tuple(entry[fieldname] for fieldname in fieldnames)
			for batch in {entry.batch_no or None, None}:
				qty_by_stock[(entry.item_code, entry.warehouse, batch), combination] += entry.qty

		qty_by_value = defaultdict(float)
		for (stock, combination), qty in qty_by_stock.items():
			for fieldname, value in zip(fieldnames, combination, strict=True):
				qty_by_value[(stock, fieldname), value] += abs(qty)

		values = defaultdict(set)
		precision = rows[0].precision("qty")
		for (stock_dimension, value), qty in qty_by_value.items():
			if flt(qty, precision):
				values[stock_dimension].add(value)

		return values

	def get_qty_by_dimensions(self, rows, fieldnames) -> list[dict]:
		sle = frappe.qb.DocType("Stock Ledger Entry")
		entry = frappe.qb.DocType("Serial and Batch Entry")
		# entries older than the bundles hold the batch themselves
		batch_no = Coalesce(entry.batch_no, sle.batch_no)
		values = [IfNull(sle[fieldname], "") for fieldname in fieldnames]
		return (
			frappe.qb.from_(sle)
			.left_join(entry)
			.on(entry.parent == sle.serial_and_batch_bundle)
			.select(
				sle.item_code,
				sle.warehouse,
				batch_no.as_("batch_no"),
				*[value.as_(fieldname) for fieldname, value in zip(fieldnames, values, strict=True)],
				Sum(Coalesce(entry.qty, sle.actual_qty)).as_("qty"),
			)
			.where(
				sle.item_code.isin({row.item_code for row in rows})
				& sle.warehouse.isin({row.warehouse for row in rows})
				& (sle.is_cancelled == 0)
				& (sle.posting_datetime <= get_combine_datetime(self.posting_date, self.posting_time))
			)
			.groupby(sle.item_code, sle.warehouse, batch_no, *values)
			.run(as_dict=True)
		)

	def get_rows_needing_dimension(self, rows, dimension) -> list:
		"""Existing stock may be counted without the dimension: the row is refused already if it has one."""
		rows = super().get_rows_needing_dimension(rows, dimension)
		if not dimension.apply_to_all_doctypes:
			return rows

		return self.get_rows_with_new_stock([row for row in rows if not row.get(dimension.source_fieldname)])

	def get_rows_with_new_stock(self, rows) -> list:
		"""Return the rows that count stock where there was none, or that add a serial or batch number."""
		bundle_fields = ("serial_and_batch_bundle", "current_serial_and_batch_bundle")
		bundles = [row.get(field) for row in rows for field in bundle_fields if row.get(field)]
		numbers = defaultdict(set)
		for entry in frappe.get_all(
			"Serial and Batch Entry",
			fields=["parent", "serial_no", "batch_no"],
			filters={"parent": ("in", bundles)},
		):
			numbers[entry.parent].add(entry.serial_no or entry.batch_no)

		rows_with_new_stock = []
		for row in rows:
			counted, current = (numbers[row.get(field)] for field in bundle_fields)
			if row.use_serial_batch_fields and not row.serial_and_batch_bundle:
				# a serial number can be typed in another case
				counted, current = (
					set(get_serial_nos(cstr(row.get(field)).lower()))
					for field in ("serial_no", "current_serial_no")
				)

			if not row.current_qty or counted - current:
				rows_with_new_stock.append(row)

		return rows_with_new_stock

	@staticmethod
	def get_dimensions_of_rows() -> list[dict]:
		"""Leave out the dimensions of other documents, a row can have a standard field with their name."""
		names = {d.name for d in get_document_wise_inventory_dimensions("Stock Reconciliation Item")}
		return [d for d in get_inventory_dimensions() if d.dimension_name in names]

	def validate_inventory_dimension(self):
		dimensions = self.get_dimensions_of_rows()
		rows_with_hidden_stock = self.get_rows_with_hidden_stock(dimensions)
		for dimension in dimensions:
			for row in self.items:
				# the dimension of these batches is checked against the ledger
				if dimension.apply_to_all_doctypes and self.has_only_batch_no(row):
					continue

				has_stock = row.current_qty or row.idx in rows_with_hidden_stock
				if not row.batch_no and has_stock and row.get(dimension.get("source_fieldname")):
					frappe.throw(
						_(
							"Row #{0}: You cannot use the inventory dimension '{1}' in Stock Reconciliation to modify the quantity or valuation rate. Stock reconciliation with inventory dimensions is intended solely for performing opening entries."
						).format(row.idx, bold(dimension.get("doctype")))
					)

	def validate_zero_count_with_dimension(self):
		"""The entry would count the stock of the whole warehouse as 0, not that of the dimension."""
		# another dimension can share its fieldname with a standard field of the row
		dimensions = get_document_wise_inventory_dimensions("Stock Reconciliation Item")
		for row in self.items:
			# a row without a rate writes off the value left without stock
			if row.qty or row.current_qty or not row.valuation_rate:
				continue

			if not any(row.get(d.source_fieldname) for d in dimensions):
				continue

			has_serial_or_batch = any(
				frappe.get_cached_value("Item", row.item_code, ["has_serial_no", "has_batch_no"])
			)
			if not has_serial_or_batch:
				frappe.throw(
					_(
						"Row #{0}: Item {1} has no stock with the selected inventory dimension to count as 0. Remove the row, or clear the dimension to count the stock without it."
					).format(row.idx, bold(row.item_code))
				)

	def get_rows_with_hidden_stock(self, dimensions) -> set[int]:
		"""Return the indexes of the rows whose dimensions have stock although their current qty is zero.
		The current qty is the total of the warehouse after the last entry with these dimensions."""
		# the qty of a dimension is known only when every stock document records it
		fieldnames = [d.fieldname for d in dimensions if d.apply_to_all_doctypes]
		selected = {}
		for row in self.items:
			row_dimensions = [d for d in dimensions if row.get(d.source_fieldname)]
			has_serial_no, has_batch_no = frappe.get_cached_value(
				"Item", row.item_code, ["has_serial_no", "has_batch_no"]
			)
			if row.current_qty or has_serial_no or has_batch_no or not row_dimensions:
				continue

			if all(d.apply_to_all_doctypes for d in row_dimensions):
				# the ledger holds an autoincrement name as text
				selected[row] = {d.fieldname: cstr(row.get(d.source_fieldname)) for d in row_dimensions}

		if not selected:
			return set()

		entries = self.get_qty_by_dimensions(selected, fieldnames)
		rows_with_stock = set()
		for row, values in selected.items():
			key = {"item_code": row.item_code, "warehouse": row.warehouse, **values}
			# without the sign, because opposite quantities of another dimension can cancel out
			qty = sum(abs(entry.qty) for entry in entries if key.items() <= entry.items())
			if flt(qty, row.precision("qty")):
				rows_with_stock.add(row.idx)

		return rows_with_stock

	def on_submit(self):
		if self.purpose == ADJUSTMENT_ENTRY:
			AdjustmentEntry(self).post()
			self.make_gl_entries()
			self.repost_future_sle_and_gle()
			return

		self.set_standard_cost_from_reconciliation()
		self.make_bundle_for_current_qty()
		self.make_bundle_using_old_serial_batch_fields()
		self.update_stock_ledger()
		self.validate_future_batch_quantity()
		self.make_gl_entries()
		self.repost_future_sle_and_gle()

	def validate_future_batch_quantity(self):
		"""Block a batch this reconciliation lowers from going negative in later entries."""
		for row in self.items:
			if row.current_serial_and_batch_bundle:
				frappe.get_doc(
					"Serial and Batch Bundle", row.current_serial_and_batch_bundle
				).validate_future_batch_quantity()

	def set_standard_cost_from_reconciliation(self):
		if self.flags.via_item_standard_cost:
			return

		from erpnext.stock.doctype.item_standard_cost.item_standard_cost import (
			get_item_standard_rate,
			has_item_standard_cost,
		)

		created = set()
		for item in self.items:
			if not item.item_code or item.item_code in created:
				continue
			if not is_standard_cost_item(item.item_code, self.company) or not flt(item.valuation_rate):
				continue

			if has_item_standard_cost(item.item_code, self.company):
				standard_rate = get_item_standard_rate(item.item_code, self.company, self.posting_date)
				precision = item.precision("valuation_rate")
				if flt(item.valuation_rate, precision) == flt(standard_rate, precision):
					# Rate unchanged: a plain quantity adjustment, valued at the existing standard rate.
					continue

			isc = frappe.new_doc("Item Standard Cost")
			isc.item_code = item.item_code
			isc.company = self.company
			isc.effective_date = self.posting_date
			isc.standard_rate = item.valuation_rate
			isc.revaluation_entry = self.name
			isc.insert()
			isc.submit()
			created.add(item.item_code)

	def cancel_created_item_standard_cost(self):
		if self.flags.via_item_standard_cost:
			return

		records = frappe.get_all(
			"Item Standard Cost",
			filters={
				"revaluation_entry": self.name,
				"docstatus": 1,
				"creation": [">", self.creation],
			},
			fields=["name", "item_code", "company"],
		)
		for record in records:
			isc = frappe.get_doc("Item Standard Cost", record.name)

			# This runs after make_sle_on_cancel has already marked this reco's SLEs is_cancelled=1, so
			# the only remaining activity on/after the effective date is genuine later stock (receipts,
			# issues) valued at this standard rate. Skip those — cancelling would corrupt their valuation.
			# Checking on-hand Bin qty instead would falsely skip a plain rate change, whose on-hand qty
			# reverts on cancellation, silently leaving the standard rate out of sync with every SLE.
			if isc.has_stock_activity_on_or_after_effective_date():
				continue

			isc.flags.from_source_reconciliation = True
			isc.cancel()

	def on_cancel(self):
		self.ignore_linked_doctypes = (
			"GL Entry",
			"Stock Ledger Entry",
			"Repost Item Valuation",
			"Serial and Batch Bundle",
			"Item Standard Cost",
		)

		if self.purpose == ADJUSTMENT_ENTRY:
			self.validate_reserved_stock()
			AdjustmentEntry(self).cancel()
			self.make_gl_entries_on_cancel()
			self.repost_future_sle_and_gle()
			return

		self.validate_reserved_stock()

		self.make_sle_on_cancel()
		self.make_gl_entries_on_cancel()
		self.repost_future_sle_and_gle()
		self.delete_auto_created_batches()
		self.cancel_created_item_standard_cost()

	def make_bundle_for_current_qty(self):
		from erpnext.stock.serial_batch_bundle import SerialBatchCreation

		for row in self.items:
			if not row.use_serial_batch_fields:
				continue

			if row.current_serial_and_batch_bundle:
				continue

			if row.current_qty and (row.current_serial_no or row.batch_no):
				sn_doc = SerialBatchCreation(
					{
						"item_code": row.item_code,
						"warehouse": row.warehouse,
						"posting_datetime": get_combine_datetime(self.posting_date, self.posting_time),
						"voucher_type": self.doctype,
						"voucher_no": self.name,
						"voucher_detail_no": row.name,
						"qty": row.current_qty * -1,
						"type_of_transaction": "Outward" if row.current_qty > 0 else "Inward",
						"company": self.company,
						"is_rejected": 0,
						"serial_nos": SerialBatchIdentity("Serial No").resolve(
							row.item_code, get_serial_nos(row.current_serial_no), ignore_permissions=True
						)
						if row.current_serial_no
						else None,
						"batches": frappe._dict({row.batch_no: row.current_qty}) if row.batch_no else None,
						"batch_no": row.batch_no,
						"do_not_submit": True,
					}
				).make_serial_and_batch_bundle()

				row.current_serial_and_batch_bundle = sn_doc.name
				row.db_set(
					{
						"current_serial_and_batch_bundle": sn_doc.name,
						"current_serial_no": "",
					}
				)

	def validate_standard_cost_items(self):
		"""Validate the Standard Cost rows of the reconciliation.

		For a Standard Cost item the valuation rate is owned by Item Standard Cost, so a reconciliation
		is primarily a quantity adjustment (the value difference is booked to Stock Adjustment at the
		standard rate). Two things it may do with the rate, handled on submit:
		- opening entry (no Item Standard Cost yet): the entered rate sets the item's standard cost
		  (set_standard_cost_for_opening_items);
		- rate change (rate differs from the current standard): a new Item Standard Cost is created,
		  which revalues on-hand stock (apply_standard_cost_rate_changes).

		Here we only guard the inputs: an opening row needs a positive rate, and because a standard cost
		is company-wide, all rows for the same item must carry the same rate."""
		if self.flags.via_item_standard_cost:
			return

		from erpnext.stock.doctype.item_standard_cost.item_standard_cost import has_item_standard_cost

		rates = {}
		for item in self.items:
			if not item.item_code or not is_standard_cost_item(item.item_code, self.company):
				continue

			if not has_item_standard_cost(item.item_code, self.company) and flt(item.valuation_rate) <= 0:
				# Opening entry with no standard cost yet: there is no rate to value the stock at.
				frappe.throw(
					_(
						"Row #{0}: Enter a Valuation Rate for Item {1} to set up its opening Standard Cost."
					).format(item.idx, get_link_to_form("Item", item.item_code))
				)

			if flt(item.valuation_rate):
				rate = flt(item.valuation_rate, item.precision("valuation_rate"))
				if rates.setdefault(item.item_code, rate) != rate:
					frappe.throw(
						_(
							"Row #{0}: Valuation Rate for Item {1} must be the same across all rows, as it is the item's company-wide Standard Cost."
						).format(item.idx, get_link_to_form("Item", item.item_code))
					)

		for item_code, rate in rates.items():
			self.validate_rate_change_covers_stocked_warehouses(item_code, rate)

	def validate_rate_change_covers_stocked_warehouses(self, item_code, rate):
		from erpnext.stock.doctype.item_standard_cost.item_standard_cost import (
			get_item_standard_rate,
			has_item_standard_cost,
		)

		if not has_item_standard_cost(item_code, self.company):
			return

		standard_rate = get_item_standard_rate(item_code, self.company, self.posting_date)
		if flt(rate) == flt(standard_rate):
			return

		reco_warehouses = {row.warehouse for row in self.items if row.item_code == item_code}
		missing = [wh for wh in get_stocked_warehouses(item_code, self.company) if wh not in reco_warehouses]
		if missing:
			frappe.throw(
				_(
					"The Standard Cost of Item {0} applies to the whole company. Add rows for warehouses {1} that hold its stock, or change the rate through Item Standard Cost."
				).format(get_link_to_form("Item", item_code), ", ".join(frappe.bold(wh) for wh in missing))
			)

	def set_current_serial_and_batch_bundle(self, voucher_detail_no=None, save=False) -> None:
		"""Set Serial and Batch Bundle for each item"""
		for item in self.items:
			if voucher_detail_no and voucher_detail_no != item.name:
				continue

			if not item.item_code:
				continue

			item_details = frappe.get_cached_value(
				"Item", item.item_code, ["has_serial_no", "has_batch_no"], as_dict=1
			)

			if not (item_details.has_serial_no or item_details.has_batch_no):
				continue

			if (
				not item.use_serial_batch_fields
				and not item.reconcile_all_serial_batch
				and not item.serial_and_batch_bundle
			):
				if item.batch_no or item.serial_no:
					item.use_serial_batch_fields = 1
				elif flt(item.qty) or (
					# without a batch, remove_items_with_no_change reads the row as zero stock
					item_details.has_batch_no
					and (
						not item.warehouse
						or flt(self.get_balance_before_reconciliation(item).get("qty_after_transaction"))
					)
				):
					self.throw_missing_serial_and_batch_bundle(item)
				else:
					# validate_serial_and_batch_bundle checks it once unchanged rows are removed
					continue

			if not item.reconcile_all_serial_batch and item.serial_and_batch_bundle:
				bundle = self.get_bundle_for_specific_serial_batch(item)
				if not bundle:
					continue

				item.current_serial_and_batch_bundle = bundle.name
				item.current_valuation_rate = abs(bundle.avg_rate)

				if bundle.total_qty:
					item.current_qty = abs(bundle.total_qty)

				if save:
					if not item.current_qty:
						frappe.throw(
							_("Row # {0}: Please enter quantity for Item {1} as it is not zero.").format(
								item.idx, item.item_code
							)
						)

					if (
						self.docstatus == 1
						and item.current_serial_and_batch_bundle
						and frappe.db.get_value(
							"Serial and Batch Bundle", item.current_serial_and_batch_bundle, "docstatus"
						)
						== 0
					):
						sabb_doc = frappe.get_doc(
							"Serial and Batch Bundle", item.current_serial_and_batch_bundle
						)
						sabb_doc.voucher_no = self.name
						sabb_doc.submit()

					item.db_set(
						{
							"current_serial_and_batch_bundle": item.current_serial_and_batch_bundle,
							"current_qty": item.current_qty,
							"current_valuation_rate": item.current_valuation_rate,
						}
					)

				# the form fills a zero rate for batch items, so keep zero only when it is allowed
				keep_zero_rate = item.valuation_rate == 0 and item.allow_zero_valuation_rate
				if not item.valuation_rate and not keep_zero_rate:
					item.valuation_rate = item.current_valuation_rate
				continue

			if not save and item.use_serial_batch_fields:
				continue

			if not item.current_serial_and_batch_bundle:
				serial_and_batch_bundle = frappe.get_doc(
					{
						"doctype": "Serial and Batch Bundle",
						"company": self.company,
						"item_code": item.item_code,
						"warehouse": item.warehouse,
						"posting_datetime": get_combine_datetime(self.posting_date, self.posting_time),
						"voucher_type": self.doctype,
						"type_of_transaction": "Outward",
					}
				)
			else:
				serial_and_batch_bundle = frappe.get_doc(
					"Serial and Batch Bundle", item.current_serial_and_batch_bundle
				)

				serial_and_batch_bundle.set("entries", [])

			if item_details.has_serial_no:
				serial_nos_details = get_available_serial_nos(
					frappe._dict(
						{
							"item_code": item.item_code,
							"warehouse": item.warehouse,
							"posting_datetime": get_combine_datetime(self.posting_date, self.posting_time),
							"ignore_warehouse": 1,
							"ignore_reserved_stock": True,
						}
					)
				)

				for serial_no_row in serial_nos_details:
					serial_and_batch_bundle.append(
						"entries",
						{
							"serial_no": serial_no_row.serial_no,
							"qty": -1,
							"warehouse": serial_no_row.warehouse,
							"batch_no": serial_no_row.batch_no,
						},
					)

			elif item_details.has_batch_no:
				batch_nos_details = get_available_batches(
					frappe._dict(
						{
							"item_code": item.item_code,
							"warehouse": item.warehouse,
							"posting_date": self.posting_date,
							"posting_time": self.posting_time,
							"for_stock_levels": True,
							"ignore_reserved_stock": True,
							"ignore_voucher_nos": [self.name],
						}
					)
				)

				for batch_no, qty in batch_nos_details.items():
					serial_and_batch_bundle.append(
						"entries",
						{
							"batch_no": batch_no,
							"qty": qty * -1,
							"warehouse": item.warehouse,
						},
					)

			if not serial_and_batch_bundle.entries:
				if voucher_detail_no:
					return

				continue

			serial_and_batch_bundle.save()
			item.current_serial_and_batch_bundle = serial_and_batch_bundle.name
			item.current_qty = abs(serial_and_batch_bundle.total_qty)
			item.current_valuation_rate = abs(serial_and_batch_bundle.avg_rate)
			if save:
				sle_creation = frappe.db.get_value(
					"Serial and Batch Bundle", item.serial_and_batch_bundle, "creation"
				)
				creation = add_to_date(sle_creation, seconds=-1)
				item.db_set(
					{
						"current_serial_and_batch_bundle": item.current_serial_and_batch_bundle,
						"current_qty": item.current_qty,
						"current_valuation_rate": item.current_valuation_rate,
						"creation": creation,
					}
				)

				serial_and_batch_bundle.db_set(
					{
						"creation": creation,
						"voucher_no": self.name,
						"voucher_detail_no": voucher_detail_no,
					}
				)

	def validate_serial_and_batch_bundle(self):
		for item in self.items:
			if (
				item.use_serial_batch_fields
				or item.reconcile_all_serial_batch
				or item.serial_and_batch_bundle
			):
				continue

			has_serial_no, has_batch_no = frappe.get_cached_value(
				"Item", item.item_code, ["has_serial_no", "has_batch_no"]
			)
			if has_serial_no or has_batch_no:
				self.throw_missing_serial_and_batch_bundle(item)

	def throw_missing_serial_and_batch_bundle(self, item):
		frappe.throw(
			_("Row # {0}: Please add Serial and Batch Bundle for Item {1}").format(
				item.idx, frappe.bold(item.item_code)
			)
		)

	def get_bundle_for_specific_serial_batch(self, row) -> str:
		from erpnext.stock.serial_batch_bundle import SerialBatchCreation

		if row.current_serial_and_batch_bundle and not self.has_change_in_serial_batch(row):
			return frappe._dict(
				{
					"name": row.current_serial_and_batch_bundle,
					"avg_rate": row.current_valuation_rate,
				}
			)

		cls_obj = SerialBatchCreation(
			{
				"type_of_transaction": "Outward",
				"serial_and_batch_bundle": row.serial_and_batch_bundle,
				"item_code": row.get("item_code"),
				"warehouse": row.get("warehouse"),
				"posting_date": self.posting_date,
				"posting_time": self.posting_time,
				"do_not_save": True,
			}
		)

		reco_obj = cls_obj.duplicate_package()

		total_current_qty = 0.0
		entries_in_stock = []
		serial_nos_in_stock = self.get_serial_nos_in_stock(row, reco_obj.entries)

		for entry in reco_obj.entries:
			if not entry.batch_no or entry.serial_no:
				if entry.serial_no not in serial_nos_in_stock:
					continue

				current_qty = entry.qty
			else:
				current_qty = get_batch_qty_for_stock(
					entry.batch_no,
					row.warehouse,
					item_code=row.item_code,
					ignore_voucher_nos=[self.name],
					posting_date=self.posting_date,
					posting_time=self.posting_time,
					for_stock_levels=True,
					ignore_reserved_stock=True,
					consider_negative_batches=True,
					do_not_check_future_batches=True,
				)

				if not current_qty:
					continue

			total_current_qty += current_qty
			entry.qty = current_qty * -1
			entries_in_stock.append(entry)

		if total_current_qty:
			reco_obj.set("entries", entries_in_stock)
			reco_obj.save()

			row.current_qty = total_current_qty

			return reco_obj

	def get_serial_nos_in_stock(self, row, entries) -> set:
		"""Serial nos of the row that hold stock in the warehouse as of the posting datetime."""
		serial_nos = [entry.serial_no for entry in entries if entry.serial_no]
		if not serial_nos:
			return set()

		in_stock = get_serial_nos_based_on_posting_date(
			frappe._dict(
				{
					"item_code": row.item_code,
					"warehouse": row.warehouse,
					"posting_datetime": get_combine_datetime(self.posting_date, self.posting_time),
					"serial_nos": serial_nos,
					"check_serial_nos": True,
					"voucher_no": self.name,
				}
			),
			[],
		)

		return set(in_stock)

	def has_change_in_serial_batch(self, row) -> bool:
		bundles = {row.serial_and_batch_bundle: [], row.current_serial_and_batch_bundle: []}

		data = frappe.get_all(
			"Serial and Batch Entry",
			fields=["serial_no", "batch_no", "parent"],
			filters={"parent": ("in", [row.serial_and_batch_bundle, row.current_serial_and_batch_bundle])},
			order_by="idx",
		)

		for d in data:
			bundles[d.parent].append(d.serial_no or d.batch_no)

		diff = set(bundles[row.serial_and_batch_bundle]) - set(bundles[row.current_serial_and_batch_bundle])

		if diff:
			bundle = row.current_serial_and_batch_bundle
			row.current_serial_and_batch_bundle = None
			frappe.delete_doc("Serial and Batch Bundle", bundle)

			return True

		return False

	def round_row_qty(self):
		"""Leave a blank qty (the current qty) blank, and a negative one unrounded for validate_data to reject."""
		for item in self.items:
			if item.qty in ("", None):
				continue

			item.qty = flt(item.qty)
			if item.qty > 0:
				item.qty = flt(item.qty, item.precision("qty"))

	def set_new_bundle_from_current(self, item):
		current_doc = frappe.get_doc("Serial and Batch Bundle", item.current_serial_and_batch_bundle)
		if item.qty in ("", None):
			item.qty = abs(current_doc.total_qty)
		elif flt(item.qty) != abs(current_doc.total_qty):
			frappe.throw(
				_("Row #{0}: select the serial and batch numbers for the new quantity of Item {1}").format(
					item.idx, frappe.bold(item.item_code)
				)
			)

		rate_entered = item.valuation_rate not in ("", None)
		if not rate_entered:
			item.valuation_rate = abs(current_doc.avg_rate)

		bundle_doc = frappe.copy_doc(current_doc)
		bundle_doc.warehouse = item.warehouse
		bundle_doc.type_of_transaction = "Inward"
		for row in bundle_doc.entries:
			row.qty = abs(row.qty)
			row.incoming_rate = flt(item.valuation_rate) if rate_entered else abs(flt(row.incoming_rate))
			row.is_outward = 0

		bundle_doc.calculate_qty_and_amount()
		bundle_doc.flags.ignore_permissions = True
		bundle_doc.save()
		item.serial_and_batch_bundle = bundle_doc.name

	def set_new_serial_and_batch_bundle(self):
		for item in self.items:
			if not item.item_code:
				continue

			if item.use_serial_batch_fields:
				continue

			if item.current_serial_and_batch_bundle and not item.serial_and_batch_bundle and item.qty != 0:
				self.set_new_bundle_from_current(item)
				continue

			if not item.qty:
				continue

			if item.serial_and_batch_bundle and not item.qty and not item.valuation_rate:
				bundle_doc = frappe.get_doc("Serial and Batch Bundle", item.serial_and_batch_bundle)

				item.qty = bundle_doc.total_qty
				item.valuation_rate = bundle_doc.avg_rate

			elif item.serial_and_batch_bundle and item.qty:
				self.update_existing_serial_and_batch_bundle(item)

	def update_existing_serial_and_batch_bundle(self, item):
		batch_details = frappe.get_all(
			"Serial and Batch Entry",
			fields=["batch_no", "qty", "name"],
			filters={"parent": item.serial_and_batch_bundle, "batch_no": ("is", "set")},
		)

		if batch_details and len(batch_details) == 1:
			batch = batch_details[0]
			if abs(batch.qty) == abs(item.qty):
				return

			update_values = {
				"qty": item.qty,
				"stock_value_difference": flt(item.valuation_rate) * flt(item.qty),
			}

			frappe.db.set_value("Serial and Batch Entry", batch.name, update_values)

	def remove_items_with_no_change(self):
		"""Remove items if qty or rate is not changed"""
		self.difference_amount = 0.0

		def _changed(item):
			if item.current_serial_and_batch_bundle:
				bundle_data = frappe.get_all(
					"Serial and Batch Bundle",
					filters={"name": item.current_serial_and_batch_bundle},
					fields=["total_qty as qty", "avg_rate as rate"],
				)[0]

				bundle_data.qty = abs(bundle_data.qty)
				self.calculate_difference_amount(item, bundle_data)

				return True

			if item.serial_and_batch_bundle and not item.reconcile_all_serial_batch:
				# none of the selected serial and batch nos are in stock
				item.current_qty = item.current_valuation_rate = 0.0
				self.calculate_difference_amount(item, {"qty": 0.0, "rate": 0.0})
				return True

			inventory_dimensions_dict = {}
			if not item.batch_no and not item.serial_no:
				for dimension in self.get_dimensions_of_rows():
					if item.get(dimension.get("fieldname")):
						inventory_dimensions_dict[dimension.get("fieldname")] = item.get(
							dimension.get("fieldname")
						)

			item_dict = _get_stock_balance_for(
				item.item_code,
				item.warehouse,
				self.posting_date,
				self.posting_time,
				batch_no=item.batch_no,
				inventory_dimensions_dict=inventory_dimensions_dict,
				row=item,
				company=self.company,
			)

			if not item_dict.get("qty") and not item.qty and not item.valuation_rate and not item.current_qty:
				previous_sle = self.get_balance_before_reconciliation(item)
				if abs(self.get_stranded_stock_value(item, previous_sle=previous_sle)) > 0:
					return True
				if not previous_sle and is_standard_cost_item(item.item_code, self.company):
					return False

			rate_precision = item.precision("valuation_rate")
			rate = flt(item_dict.get("rate"), rate_precision)
			# an unset rate means "keep the current one", an explicit zero is a real revaluation
			valuation_rate = (
				flt(item.valuation_rate, rate_precision) if item.valuation_rate not in ("", None) else None
			)
			if (
				(item.qty is None or item.qty == item_dict.get("qty"))
				and (valuation_rate is None or valuation_rate == rate)
				and (not item.serial_no or (item.serial_no == item_dict.get("serial_nos")))
			):
				return False
			else:
				# set default as current rates
				if item.qty is None:
					item.qty = item_dict.get("qty")

				if item.valuation_rate is None and (item_dict.get("rate") or item_dict.get("qty")):
					item.valuation_rate = item_dict.get("rate")

				if item_dict.get("serial_nos"):
					item.current_serial_no = item_dict.get("serial_nos")
					if self.purpose == "Stock Reconciliation" and not item.serial_no and item.qty:
						item.serial_no = item.current_serial_no

				item.current_qty = item_dict.get("qty")
				item.current_valuation_rate = item_dict.get("rate")
				self.calculate_difference_amount(item, item_dict)
				return True

		items = list(filter(lambda d: _changed(d), self.items))

		if not items:
			frappe.throw(
				_("None of the items have any change in quantity or value."),
				EmptyStockReconciliationItemsError,
			)

		elif len(items) != len(self.items):
			self.items = items
			self.change_idx = True
			frappe.msgprint(_("Removed items with no change in quantity or value."))

	def calculate_difference_amount(self, item, item_dict):
		qty_precision = item.precision("qty")
		amount_precision = item.precision("amount")

		new_qty = flt(item.qty, qty_precision)
		# an explicitly set zero rate is a real revaluation, don't fall back to the current rate
		new_valuation_rate = flt(
			item.valuation_rate if item.valuation_rate not in ("", None) else item_dict.get("rate")
		)

		current_qty = flt(item_dict.get("qty"), qty_precision)
		current_valuation_rate = flt(item_dict.get("rate"))

		new_amount = flt(new_qty * new_valuation_rate, amount_precision)
		current_amount = flt(current_qty * current_valuation_rate, amount_precision)

		item.flags.difference_valuation_rate = new_valuation_rate
		self.difference_amount += new_amount - current_amount

	def validate_data(self):
		def _get_msg(row_num, msg):
			return _("Row #{0}:").format(row_num) + " " + msg

		self.validation_messages = []
		item_warehouse_combinations = []

		default_currency = frappe.db.get_default("currency")

		for row in self.items:
			# find duplicates
			key = [row.item_code, row.warehouse]
			for field in ["serial_no", "batch_no"]:
				if row.get(field):
					key.append(row.get(field))

			# a batch with stock can be counted only once, whatever its dimension
			if not (row.batch_no and row.current_qty):
				for dimension in get_inventory_dimensions():
					if row.get(dimension.get("fieldname")):
						key.append(row.get(dimension.get("fieldname")))

			if key in item_warehouse_combinations:
				self.validation_messages.append(
					_get_msg(row.idx, _("Same item and warehouse combination already entered."))
				)
			else:
				item_warehouse_combinations.append(key)

			self.validate_item(row.item_code, row)

			if row.serial_no and not row.qty:
				self.validation_messages.append(
					_get_msg(
						row.idx,
						f"Quantity should not be zero for the {bold(row.item_code)} since serial nos are specified",
					)
				)

			# if both not specified
			if row.qty in ["", None] and row.valuation_rate in ["", None]:
				self.validation_messages.append(
					_get_msg(row.idx, _("Please specify either Quantity or Valuation Rate or both"))
				)

			# do not allow negative quantity
			if flt(row.qty) < 0:
				self.validation_messages.append(_get_msg(row.idx, _("Negative Quantity is not allowed")))

			# do not allow negative valuation
			if flt(row.valuation_rate) < 0:
				self.validation_messages.append(
					_get_msg(row.idx, _("Negative Valuation Rate is not allowed"))
				)

			if row.qty and row.valuation_rate in ["", None]:
				row.valuation_rate = _get_stock_balance(
					row.item_code,
					row.warehouse,
					self.posting_date,
					self.posting_time,
					with_valuation_rate=True,
				)[1]
				if not row.valuation_rate:
					# try if there is a buying price list in default currency
					buying_price = frappe.db.get_value(
						"Item Price",
						{"item_code": row.item_code, "buying": 1, "currency": default_currency},
						["price_list_rate", "uom"],
						as_dict=True,
					)
					if buying_price and buying_price.price_list_rate:
						# the price is per its own UOM, the valuation rate per stock UOM
						conversion_factor = get_conversion_factor(row.item_code, buying_price.uom)
						row.valuation_rate = (
							buying_price.price_list_rate / conversion_factor["conversion_factor"]
						)

					else:
						# get valuation rate from Item
						row.valuation_rate = frappe.get_value("Item", row.item_code, "valuation_rate")

				self.difference_amount += flt(
					flt(row.qty) * (flt(row.valuation_rate) - flt(row.flags.difference_valuation_rate)),
					row.precision("amount"),
				)

		# throw all validation messages
		if self.validation_messages:
			for msg in self.validation_messages:
				msgprint(msg)

			raise frappe.ValidationError(self.validation_messages)

	def validate_batches_counted_once(self):
		"""Refuse a batch with stock in two rows, also when only one of them has it in a bundle."""
		rows = [row for row in self.items if self.has_only_batch_no(row)]
		if len(rows) < 2:
			return

		rows_with_stock = [row for row in rows if row.current_qty]
		current_stock = self.get_counted_stock(rows_with_stock, ("current_serial_and_batch_bundle",))
		stock_on_hand = set().union(*current_stock)
		counted_stock = self.get_counted_stock(rows)
		already_counted = set()
		for row, stocks in zip(rows, counted_stock, strict=True):
			if repeated := stocks & stock_on_hand & already_counted:
				batch_no = repeated.pop()[-1]
				frappe.throw(
					_("Row #{0}: Batch No {1} is already entered in another row.").format(
						row.idx, bold(SerialBatchIdentity("Batch").get_label(batch_no))
					)
				)
			already_counted |= stocks

	@staticmethod
	def has_only_batch_no(row) -> bool:
		has_serial_no, has_batch_no = frappe.get_cached_value(
			"Item", row.item_code, ["has_serial_no", "has_batch_no"]
		)
		return bool(has_batch_no and not has_serial_no)

	def change_row_indexes(self):
		if getattr(self, "change_idx", False):
			for i, item in enumerate(self.items):
				item.idx = i + 1

	def validate_item(self, item_code, row):
		from erpnext.stock.doctype.item.item import (
			validate_cancelled_item,
			validate_end_of_life,
			validate_is_stock_item,
		)

		def validate_serial_batch_items():
			has_batch_no, has_serial_no = frappe.get_value(
				"Item", item_code, ["has_batch_no", "has_serial_no"]
			)
			if row.use_serial_batch_fields and self.purpose == "Stock Reconciliation":
				if has_batch_no and not row.batch_no:
					raise frappe.ValidationError(_("Please enter Batch No"))
				if has_serial_no and not row.serial_no:
					raise frappe.ValidationError(_("Please enter Serial No"))

		# using try except to catch all validation msgs and display together

		try:
			item = frappe.get_cached_doc("Item", item_code)

			# end of life and stock item
			validate_end_of_life(item_code, item.end_of_life, item.disabled)
			validate_is_stock_item(item_code, item.is_stock_item)
			validate_serial_batch_items()

			# docstatus should be < 2
			validate_cancelled_item(item_code, item.docstatus)

		except Exception as e:
			self.validation_messages.append(_("Row #") + ("%d: " % (row.idx)) + cstr(e))

	def validate_reserved_stock(self) -> None:
		"""Raises an exception if there is any reserved stock for the items in the Stock Reconciliation."""

		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_sre_reserved_qty_for_items_and_warehouses as get_sre_reserved_qty_details,
		)

		item_code_list, warehouse_list = [], []
		for item_code, warehouse in self.get_item_warehouses_changing_qty():
			item_code_list.append(item_code)
			warehouse_list.append(warehouse)

		sre_reserved_qty_details = get_sre_reserved_qty_details(item_code_list, warehouse_list)

		if sre_reserved_qty_details:
			data = []
			for (item_code, warehouse), reserved_qty in sre_reserved_qty_details.items():
				data.append([item_code, warehouse, reserved_qty])

			msg = ""
			if len(data) == 1:
				msg = _(
					"{0} units are reserved for Item {1} in Warehouse {2}, please un-reserve the same to {3} the Stock Reconciliation."
				).format(bold(data[0][2]), bold(data[0][0]), bold(data[0][1]), self._action)
			else:
				items_html = ""
				for d in data:
					items_html += "<li>{} units of Item {} in Warehouse {}</li>".format(
						bold(d[2]), bold(d[0]), bold(d[1])
					)

				msg = _(
					"The stock has been reserved for the following Items and Warehouses, un-reserve the same to {0} the Stock Reconciliation: <br /><br /> {1}"
				).format(self._action, items_html)

			frappe.throw(
				msg,
				title=_("Stock Reservation"),
			)

	def get_item_warehouses_changing_qty(self) -> list[tuple[str, str]]:
		if self.purpose != ADJUSTMENT_ENTRY:
			return [(item.item_code, item.warehouse) for item in self.items if item.qty != item.current_qty]

		# an Adjustment Entry spreads an item-warehouse over several rows, with the qty the ledger
		# held on the first one
		qty_change = defaultdict(float)
		for item in self.items:
			qty_change[(item.item_code, item.warehouse)] += flt(item.qty) - flt(item.current_qty)

		return [key for key, change in qty_change.items() if abs(change) > 1e-9]

	def get_stock_movements(self) -> list[tuple]:
		"""(item, warehouse, stock qty) each row adds, negative when it lowers the stock."""
		return [(row.item_code, row.warehouse, flt(row.qty) - flt(row.current_qty)) for row in self.items]

	def update_stock_ledger(self, allow_negative_stock=False):
		"""find difference between current and expected entries
		and create stock ledger entries based on the difference"""
		from erpnext.stock.stock_ledger import get_previous_sle

		if self.purpose == ADJUSTMENT_ENTRY:
			if self.docstatus == 2:
				AdjustmentEntry(self).cancel()
			else:
				AdjustmentEntry(self).post()
			return

		if self.docstatus == 2:
			# recreating the entries needs them after they are cancelled
			self.load_posted_dimensions()
			self.load_posted_qty()
			self.load_adjustment_rows()
			self.make_sle_on_cancel(allow_negative_stock)
			return

		sl_entries = []
		for row in self.items:
			if self.is_write_off(row):
				self.make_adjustment_entry(row, sl_entries)
				continue

			item = frappe.get_cached_value(
				"Item", row.item_code, ["has_serial_no", "has_batch_no"], as_dict=1
			)

			if item.has_serial_no or item.has_batch_no:
				self.get_sle_for_serialized_items(row, sl_entries)
			else:
				if row.serial_and_batch_bundle:
					frappe.throw(
						_(
							"Row #{0}: Item {1} is not a Serialized/Batched Item. It cannot have a Serial No/Batch No against it."
						).format(row.idx, frappe.bold(row.item_code))
					)

				previous_sle = get_previous_sle(
					{
						"item_code": row.item_code,
						"warehouse": row.warehouse,
						"posting_date": self.posting_date,
						"posting_time": self.posting_time,
					}
				)

				if previous_sle:
					if row.qty in ("", None):
						row.qty = previous_sle.get("qty_after_transaction", 0)

					if row.valuation_rate in ("", None):
						row.valuation_rate = previous_sle.get("valuation_rate", 0)

				if row.qty and not row.valuation_rate and not row.allow_zero_valuation_rate:
					frappe.throw(
						_("Valuation Rate required for Item {0} at row {1}").format(row.item_code, row.idx)
					)

				if (
					previous_sle
					and not self.adds_qty_of_dimension(row)
					and row.qty == previous_sle.get("qty_after_transaction")
					and (row.valuation_rate == previous_sle.get("valuation_rate") or row.qty == 0)
				) or (not previous_sle and not row.qty):
					continue

				sl_entries.append(self.get_sle_for_items(row))

		if sl_entries:
			if not allow_negative_stock:
				allow_negative_stock = cint(
					frappe.db.get_single_value("Stock Settings", "allow_negative_stock")
				)

			# an entry that sets the balance would overwrite the qty added before it
			sl_entries.sort(key=lambda entry: bool(entry.actual_qty or entry.is_adjustment_entry))
			self.make_sl_entries(sl_entries, allow_negative_stock=allow_negative_stock)
		elif self.docstatus == 1:
			frappe.throw(
				_(
					"No stock ledger entries were created. Please set the quantity or valuation rate for the items properly and try again."
				)
			)

	def get_balance_before_reconciliation(self, row) -> dict:
		from erpnext.stock.stock_ledger import get_previous_sle

		return get_previous_sle(
			{
				"item_code": row.item_code,
				"warehouse": row.warehouse,
				"posting_date": self.posting_date,
				"posting_time": self.posting_time,
			}
		)

	def get_earlier_entries(self, row, for_update=False) -> list[tuple]:
		"""All of them, because a back-dated entry may not be the last one."""
		return frappe.db.get_values(
			"Stock Ledger Entry",
			{
				"item_code": row.item_code,
				"warehouse": row.warehouse,
				"is_cancelled": 0,
				"posting_datetime": ("<=", get_combine_datetime(self.posting_date, self.posting_time)),
			},
			["name", "qty_after_transaction"],
			order_by="name",
			for_update=for_update,
		)

	def get_stranded_stock_value(self, row, previous_sle=None) -> float:
		"""Stock value the ledger still carries for an item-warehouse that has no quantity on hand.

		This is what an adjustment entry writes off. The write-off is measured at item-warehouse
		level, so it is only stranded value when nothing is left in that warehouse. ``current_qty``
		alone does not say so: on a batch row it is the qty of the selected batch, so a row pointing
		at an already empty batch while other batches of the same item still hold stock would
		otherwise write off the valuation of the stock that remains.
		"""
		from erpnext.stock.stock_ledger import get_stock_value_difference

		if previous_sle is None:
			previous_sle = self.get_balance_before_reconciliation(row)

		if flt(previous_sle.get("qty_after_transaction")):
			return 0.0

		return get_stock_value_difference(
			row.item_code, row.warehouse, self.posting_date, self.posting_time, self.name
		)

	def is_write_off(self, row) -> bool:
		"""Whether the row only clears the value left without stock.
		The current qty of a recreated row can be the stock that another row has counted."""
		if row.qty or row.valuation_rate:
			return False

		return not row.current_qty or bool(
			frappe.flags.recreating_stock_ledger and self.is_adjustment_row(row)
		)

	def make_adjustment_entry(self, row, sl_entries):
		previous_sle = self.get_balance_before_reconciliation(row)
		difference_amount = self.get_stranded_stock_value(row, previous_sle=previous_sle)

		# rounded, so float dust does not post an entry whose GL counterpart rounds away to zero
		if not flt(difference_amount, self.precision("difference_amount")):
			return

		args = self.get_sle_for_items(row)
		args.update(
			{
				"stock_value_difference": -1 * difference_amount,
				# the row carries no rate, so carry the running one forward rather than stamp a zero
				# that later rate lookups would read back as the last known valuation
				"valuation_rate": flt(previous_sle.get("valuation_rate")),
				"is_adjustment_entry": 1,
			}
		)

		sl_entries.append(args)

	def get_sle_for_serialized_items(self, row, sl_entries):
		if row.current_serial_and_batch_bundle:
			args = self.get_sle_for_items(row)
			args.update(
				{
					"actual_qty": -1 * row.current_qty,
					"serial_and_batch_bundle": row.current_serial_and_batch_bundle,
					"valuation_rate": row.current_valuation_rate,
				}
			)

			sl_entries.append(args)

		if row.qty != 0:
			args = self.get_sle_for_items(row)
			args.update(
				{
					"actual_qty": row.qty,
					"incoming_rate": row.valuation_rate,
					"serial_and_batch_bundle": row.serial_and_batch_bundle,
				}
			)

			sl_entries.append(args)

	def get_sle_for_items(self, row, serial_nos=None, current_bundle=True):
		"""Insert Stock Ledger Entries"""

		if not serial_nos and row.serial_no:
			serial_nos = get_serial_nos(row.serial_no)

		data = frappe._dict(
			{
				"doctype": "Stock Ledger Entry",
				"item_code": row.item_code,
				"warehouse": row.warehouse,
				"posting_date": self.posting_date,
				"posting_time": self.posting_time,
				"voucher_type": self.doctype,
				"voucher_no": self.name,
				"voucher_detail_no": row.name,
				"actual_qty": 0,
				"company": self.company,
				"stock_uom": frappe.get_cached_value("Item", row.item_code, "stock_uom"),
				"is_cancelled": 1 if self.docstatus == 2 else 0,
				"valuation_rate": flt(row.valuation_rate),
			}
		)

		if not row.batch_no:
			data.qty_after_transaction = flt(row.qty, row.precision("qty"))

		dimensions = self.get_dimensions_of_row(row)
		has_dimensions = bool(dimensions)

		if self.docstatus == 2:
			if self.is_adjustment_row(row):
				# Reversing a value-only entry must not shift any quantity, so mirror the balance the
				# ledger carried across it and let get_stock_reco_qty_shift resolve to zero.
				data.actual_qty = 0.0
				data.qty_after_transaction = flt(row.current_qty)
				data.previous_qty_after_transaction = flt(row.current_qty)
				data.valuation_rate = flt(row.current_valuation_rate)
				data.stock_value = flt(row.current_amount)
				data.stock_value_difference = -1 * flt(row.amount_difference)
			# an older repost has set the current qty of a count that added its qty
			elif row.current_qty and current_bundle and not self.has_added_qty(row):
				data.actual_qty = -1 * row.current_qty
				data.qty_after_transaction = flt(row.current_qty)
				data.previous_qty_after_transaction = flt(row.qty)
				data.valuation_rate = flt(row.current_valuation_rate)
				data.serial_and_batch_bundle = row.current_serial_and_batch_bundle
				data.stock_value = data.qty_after_transaction * data.valuation_rate
				data.stock_value_difference = -1 * flt(row.amount_difference)
			else:
				data.actual_qty = row.qty
				data.qty_after_transaction = 0.0
				data.serial_and_batch_bundle = row.serial_and_batch_bundle
				data.valuation_rate = flt(row.valuation_rate)
				data.stock_value_difference = -1 * flt(row.amount_difference)

		adds_qty = self.docstatus == 1 and has_dimensions and not self.is_recreated_without_qty(row)
		if adds_qty:
			self.set_qty_of_dimension(row, data)

		from erpnext.stock.services.stock_ledger_service import StockLedgerService

		StockLedgerService(self).update_inventory_dimensions(row, data)
		if adds_qty:
			self.validate_dimensions_of_entry(row, data, dimensions)

		# new stock can take its dimension from the parent, and the ledger checks the dimensions of all documents
		if (
			self.docstatus == 1
			and not has_dimensions
			and not row.current_qty
			and any(data.get(dimension.fieldname) for dimension in get_inventory_dimensions())
		):
			self.validate_no_new_stock_entry(row)
			self.set_qty_of_dimension(row, data)

		return data

	@staticmethod
	def get_dimensions_of_row(row) -> list[dict]:
		"""Return only the dimensions that apply to the row, because its entry cannot get the others."""
		return [d for d in get_document_wise_inventory_dimensions(row.doctype) if row.get(d.source_fieldname)]

	def adds_qty_of_dimension(self, row) -> bool:
		"""Whether the row adds its qty, even if it equals the total.
		A recreated row that had posted nothing is still skipped if it equals the total."""
		if not row.qty or not self.get_dimensions_of_row(row):
			return False

		return not frappe.flags.recreating_stock_ledger or bool(self.get_posted_qty(row))

	def validate_no_new_stock_entry(self, row):
		"""Stock posted since the row was validated would be added to the count."""
		# a bundle counts only its own batches and serial numbers
		if row.serial_and_batch_bundle:
			return

		# a plain read sees the ledger as the validation did, a locking read sees it as it is now
		if self.get_earlier_entries(row) != self.get_earlier_entries(row, for_update=True):
			frappe.throw(
				_(
					"Row #{0}: stock of Item {1} was posted in {2} in the meantime. Submit the Stock Reconciliation again."
				).format(row.idx, bold(row.item_code), bold(row.warehouse))
			)

	def is_recreated_without_qty(self, row) -> bool:
		"""Whether the entry to recreate added no qty, although its row has a dimension."""
		return bool(
			frappe.flags.recreating_stock_ledger and row.current_qty and self.get_posted_qty(row) == 0
		)

	def get_posted_qty(self, row) -> float | None:
		"""Return the qty the entry of a row without a batch or serial number moved."""
		if self.flags.posted_qty is None:
			self.load_posted_qty()

		return self.flags.posted_qty.get(row.name)

	def load_posted_qty(self):
		"""Read the posted qty of all rows once for the voucher."""
		self.flags.posted_qty = dict(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={
					"voucher_type": self.doctype,
					"voucher_no": self.name,
					"is_cancelled": 0,
					"serial_and_batch_bundle": ("is", "not set"),
					"batch_no": ("is", "not set"),
				},
				fields=["voucher_detail_no", "actual_qty"],
				as_list=True,
			)
		)

	def validate_dimensions_of_entry(self, row, data, dimensions):
		"""The row was validated with all its dimensions, so the entry must have them too."""
		# dimensions can share a field, and one of them in the entry is enough to add the qty
		reached = {d.source_fieldname for d in dimensions if data.get(d.target_fieldname)}
		missing = [d for d in dimensions if d.source_fieldname not in reached]
		# an older version could post a count without one of its dimensions
		if reached and frappe.flags.recreating_stock_ledger:
			missing = [d for d in dimensions if self.is_posted_value_changed(row, data, d.target_fieldname)]

		if missing:
			frappe.throw(
				_(
					"Row #{0}: {1} cannot be used for this row, because of the condition or the transaction type of the Inventory Dimension. Clear it to count the stock without it, or change the Inventory Dimension."
				).format(row.idx, frappe.bold(", ".join(_(d.name) for d in missing)))
			)

	def is_posted_value_changed(self, row, data, fieldname) -> bool:
		posted_value = (self.flags.posted_dimensions or {}).get((row.name, fieldname))
		return bool(posted_value) and posted_value != cstr(data.get(fieldname))

	def load_posted_dimensions(self):
		"""Read the dimensions in the entries of all rows once for the voucher."""
		fieldnames = {
			d.target_fieldname for d in get_document_wise_inventory_dimensions("Stock Reconciliation Item")
		}
		entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": self.doctype, "voucher_no": self.name, "is_cancelled": 0},
			fields=["voucher_detail_no", *fieldnames],
		)
		self.flags.posted_dimensions = {
			(entry.voucher_detail_no, fieldname): entry[fieldname]
			for entry in entries
			for fieldname in fieldnames
			if entry[fieldname]
		}

	@staticmethod
	def set_qty_of_dimension(row, data):
		"""An entry with a dimension adds its qty, it does not set the balance of the warehouse."""
		if row.batch_no and row.serial_and_batch_bundle:
			return

		data.actual_qty = row.qty
		data.qty_after_transaction = 0.0
		data.incoming_rate = flt(row.valuation_rate)

	def make_sle_on_cancel(self, allow_negative_stock=False):
		sl_entries = []

		has_serial_no = False
		for row in self.items:
			sl_entries.append(self.get_sle_for_items(row))
			if row.serial_and_batch_bundle and row.current_serial_and_batch_bundle:
				sl_entries.append(self.get_sle_for_items(row, current_bundle=False))

		if sl_entries:
			if has_serial_no:
				sl_entries = self.merge_similar_item_serial_nos(sl_entries)

			sl_entries.reverse()
			allow_negative_stock = allow_negative_stock or cint(
				frappe.db.get_single_value("Stock Settings", "allow_negative_stock")
			)
			self.make_sl_entries(sl_entries, allow_negative_stock=allow_negative_stock)

	def merge_similar_item_serial_nos(self, sl_entries):
		# If user has put the same item in multiple row with different serial no
		new_sl_entries = []
		merge_similar_entries = {}

		for d in sl_entries:
			if not d.serial_no or flt(d.get("actual_qty")) < 0:
				new_sl_entries.append(d)
				continue

			key = (d.item_code, d.warehouse)
			if key not in merge_similar_entries:
				d.total_amount = flt(d.actual_qty) * d.valuation_rate
				merge_similar_entries[key] = d
			elif d.serial_no:
				data = merge_similar_entries[key]
				data.actual_qty += d.actual_qty
				data.qty_after_transaction += d.qty_after_transaction

				data.total_amount += d.actual_qty * d.valuation_rate
				data.valuation_rate = (data.total_amount) / data.actual_qty
				data.serial_no += "\n" + d.serial_no

				data.incoming_rate = (data.total_amount) / data.actual_qty

		new_sl_entries.extend(merge_similar_entries.values())
		return new_sl_entries

	def get_gl_entries(self, inventory_account_map=None):
		from erpnext.stock.doctype.stock_reconciliation.services.gl_composer import (
			StockReconciliationGLComposer,
		)

		return StockReconciliationGLComposer(self).compose(inventory_account_map)

	def validate_expense_account(self):
		if not cint(erpnext.is_perpetual_inventory_enabled(self.company)):
			return

		if not self.expense_account:
			frappe.throw(_("Please enter Expense Account"))
		elif frappe.get_cached_value("Account", self.expense_account, "account_type") == "Stock":
			frappe.throw(
				_("Difference Account {0} cannot be a Stock account").format(
					frappe.bold(self.expense_account)
				)
			)
		elif self.purpose == "Opening Stock" or not frappe.db.get_all(
			"Stock Ledger Entry", filters={"company": self.company, "is_cancelled": 0}, limit=1
		):
			if frappe.db.get_value("Account", self.expense_account, "report_type") == "Profit and Loss":
				frappe.throw(
					_(
						"Difference Account must be an Asset/Liability type account, since this Stock Reconciliation is an Opening Entry"
					),
					OpeningEntryAccountError,
				)

	def validate_opening_stock(self):
		if self.purpose != "Opening Stock" or not self.items:
			return

		dimensions = [dimension.get("fieldname") for dimension in get_inventory_dimensions()]
		entries = {}
		for entry in self.get_existing_ledger_entries(dimensions):
			entries.setdefault((entry.item_code, entry.warehouse), []).append(entry)

		rows = [
			str(row.idx)
			for row in self.items
			if any(
				all(entry.get(field) == row.get(field) for field in dimensions if row.get(field))
				for entry in entries.get((row.item_code, row.warehouse), [])
			)
		]
		if rows:
			frappe.throw(
				_(
					"Rows {0}: the items already have stock transactions in these warehouses, use the purpose Stock Reconciliation instead of Opening Stock"
				).format(", ".join(rows))
			)

	def get_existing_ledger_entries(self, dimensions):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		opening_entry = frappe.qb.DocType("Stock Reconciliation")
		has_dimension = Criterion.any(IfNull(sle[field], "") != "" for field in dimensions)
		return (
			frappe.qb.from_(sle)
			.left_join(opening_entry)
			.on(
				(opening_entry.name == sle.voucher_no)
				& (sle.voucher_type == "Stock Reconciliation")
				& (opening_entry.purpose == "Opening Stock")
			)
			.select(sle.item_code, sle.warehouse, *[sle[field] for field in dimensions])
			.distinct()
			.where(
				sle.item_code.isin({d.item_code for d in self.items})
				& sle.warehouse.isin({d.warehouse for d in self.items})
				& (sle.is_cancelled == 0)
				& (sle.voucher_no != self.name)
				& (sle.posting_datetime <= get_combine_datetime(self.posting_date, self.posting_time))
				& (opening_entry.name.isnull() | has_dimension)
			)
			.run(as_dict=True)
		)

	def set_zero_value_for_customer_provided_items(self):
		changed_any_values = False

		for d in self.get("items"):
			is_customer_item = frappe.get_cached_value("Item", d.item_code, "is_customer_provided_item")
			if is_customer_item and d.valuation_rate:
				d.valuation_rate = 0.0
				d.allow_zero_valuation_rate = 1
				changed_any_values = True

		if changed_any_values:
			msgprint(
				_("Valuation rate for customer provided items has been set to zero."),
				title=_("Note"),
				indicator="blue",
			)

	def set_total_qty_and_amount(self):
		for d in self.get("items"):
			d.amount = flt(flt(d.qty) * flt(d.valuation_rate), d.precision("amount"))
			d.current_amount = flt(
				flt(d.current_qty) * flt(d.current_valuation_rate), d.precision("current_amount")
			)

			d.quantity_difference = flt(flt(d.qty) - flt(d.current_qty), d.precision("qty"))
			d.amount_difference = flt(flt(d.amount) - flt(d.current_amount), d.precision("amount_difference"))

	def recalculate_difference_amount_from_ledger(self, voucher_detail_no: str | None = None):
		"""Sync the displayed current qty/rate and difference amount with the (reposted) ledger.

		Submitted reconciliations freeze ``difference_amount`` and the per-row current values at
		submit time, but reposting/backdated transactions recompute the reconciliation's Stock Ledger
		Entries and rebuild the GL from them. Without this sync the document keeps showing stale figures
		that no longer match the GL entries. Anchoring ``amount_difference`` to the row's summed
		``stock_value_difference`` keeps the document and the GL consistent by construction.

		With ``voucher_detail_no``, only that row is refreshed and the total is summed from all rows.
		"""
		if self.purpose == ADJUSTMENT_ENTRY:
			AdjustmentEntry(self).set_difference_amount_from_ledger()
			return

		for row in self.items:
			if voucher_detail_no in (None, row.name):
				self.set_row_values_from_ledger(row)

		difference_amount = sum(flt(row.amount_difference) for row in self.items)
		self.db_set(
			"difference_amount",
			flt(difference_amount, self.precision("difference_amount")),
			update_modified=False,
		)

	def set_row_values_from_ledger(self, row: StockReconciliationItem):
		stock_value_difference = flt(get_row_stock_value_difference(self.doctype, self.name, row.name))
		amount_difference = flt(stock_value_difference, row.precision("amount_difference"))

		if self.is_adjustment_row(row):
			self.set_adjustment_row_values(row, amount_difference)
			return

		amount = flt(flt(row.qty) * flt(row.valuation_rate), row.precision("amount"))
		current_amount = flt(amount - amount_difference, row.precision("current_amount"))

		current_qty = self.get_current_qty_from_ledger(row)
		current_valuation_rate = (
			flt(current_amount / current_qty, row.precision("current_valuation_rate")) if current_qty else 0.0
		)

		row.db_set(
			{
				"amount": amount,
				"current_qty": current_qty,
				"current_valuation_rate": current_valuation_rate,
				"current_amount": current_amount,
				"quantity_difference": flt(flt(row.qty) - current_qty, row.precision("qty")),
				"amount_difference": amount_difference,
			},
			update_modified=False,
		)

	def is_adjustment_row(self, row: StockReconciliationItem) -> bool:
		if self.flags.adjustment_rows is None:
			self.load_adjustment_rows()

		return row.name in self.flags.adjustment_rows

	def load_adjustment_rows(self):
		# Read once for the whole voucher: the callers run per row, and a reconciliation
		# submits and cancels synchronously for up to 100 of them.
		self.flags.adjustment_rows = set(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={
					"voucher_type": self.doctype,
					"voucher_no": self.name,
					"is_adjustment_entry": 1,
					"is_cancelled": 0,
				},
				pluck="voucher_detail_no",
			)
		)

	def set_adjustment_row_values(self, row: StockReconciliationItem, amount_difference: float):
		"""Refresh a value-only row: it moves no stock, so both sides carry the ledger's own figures
		and ``amount_difference`` is the write-off booked to the GL, not a change in what is on hand.
		"""
		previous_sle = self.get_previous_ledger_entry(row) or frappe._dict()

		current_qty = flt(previous_sle.get("qty_after_transaction"), row.precision("current_qty"))
		current_valuation_rate = flt(
			previous_sle.get("valuation_rate"), row.precision("current_valuation_rate")
		)
		# from the ledger's stock value, since rounding the rate first loses money on large qtys
		current_amount = flt(previous_sle.get("stock_value"), row.precision("current_amount"))

		row.db_set(
			{
				"amount": current_amount,
				"current_qty": current_qty,
				"current_valuation_rate": current_valuation_rate,
				"current_amount": current_amount,
				"quantity_difference": 0.0,
				"amount_difference": amount_difference,
			},
			update_modified=False,
		)

	def get_current_qty_from_ledger(self, row: StockReconciliationItem):
		"""Current (pre-reconciliation) qty for a row, recomputed from the ledger after reposting.

		Serial/batch rows cannot have backdated qty changes inserted before a future reconciliation
		(blocked by ``check_future_entries_exists``), so their current qty is frozen and read straight
		from the current bundle. Non-serial rows can float, so read the ledger balance just before the
		reconciliation, excluding the reconciliation's own entries.
		"""
		if row.current_serial_and_batch_bundle:
			total_qty = frappe.db.get_value(
				"Serial and Batch Bundle", row.current_serial_and_batch_bundle, "total_qty"
			)
			return abs(flt(total_qty, row.precision("current_qty")))

		if row.serial_and_batch_bundle and not row.reconcile_all_serial_batch:
			# none of the selected serial and batch nos were in stock
			return 0.0

		if self.has_added_qty(row):
			return 0.0

		previous_sle = self.get_previous_ledger_entry(row)
		if previous_sle is None:
			return flt(row.current_qty, row.precision("current_qty"))

		return flt(previous_sle.get("qty_after_transaction"), row.precision("current_qty"))

	def has_added_qty(self, row: StockReconciliationItem) -> bool:
		"""Whether the posted entry of the row added its qty under a dimension."""
		has_dimension = any(row.get(dimension.source_fieldname) for dimension in get_inventory_dimensions())
		return bool(has_dimension and self.get_posted_qty(row))

	def get_previous_ledger_entry(self, row: StockReconciliationItem):
		"""Balance, rate and value carried just before this row's own entries, or None if it has none."""
		reco_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": self.doctype,
				"voucher_no": self.name,
				"voucher_detail_no": row.name,
				"is_cancelled": 0,
			},
			["posting_datetime", "creation"],
			as_dict=True,
		)
		if not reco_sle:
			return None

		sle = frappe.qb.DocType("Stock Ledger Entry")
		previous_sle = (
			frappe.qb.from_(sle)
			.select(sle.qty_after_transaction, sle.valuation_rate, sle.stock_value)
			.where(
				(sle.item_code == row.item_code)
				& (sle.warehouse == row.warehouse)
				& (sle.is_cancelled == 0)
				& (
					(sle.posting_datetime < reco_sle.posting_datetime)
					| (
						(sle.posting_datetime == reco_sle.posting_datetime)
						& (sle.creation < reco_sle.creation)
					)
				)
			)
			.orderby(sle.posting_datetime, order=frappe.qb.desc)
			.orderby(sle.creation, order=frappe.qb.desc)
			.limit(1)
		).run(as_dict=True)

		return previous_sle[0] if previous_sle else frappe._dict()

	def submit(self):
		if len(self.items) > 100:
			# the background job loads the document from the database, so save the current version
			self.check_permission("submit")
			self.docstatus = DocStatus.draft()
			self.save()
			msgprint(
				_(
					"The task has been enqueued as a background job. In case there is any issue on processing in background, the system will add a comment about the error on this Stock Reconciliation and revert to the Draft stage"
				)
			)
			self.queue_action("submit", timeout=4600)
		else:
			self._submit()

	def cancel(self):
		if len(self.items) > 100:
			msgprint(
				_(
					"The task has been enqueued as a background job. In case there is any issue on processing in background, the system will add a comment about the error on this Stock Reconciliation and revert to the Submitted stage"
				)
			)
			self.queue_action("cancel", timeout=2000)
		else:
			self._cancel()


def get_stocked_warehouses(item_code, company):
	bin_table = frappe.qb.DocType("Bin")
	warehouse = frappe.qb.DocType("Warehouse")
	return (
		frappe.qb.from_(bin_table)
		.inner_join(warehouse)
		.on(bin_table.warehouse == warehouse.name)
		.select(bin_table.warehouse)
		.where(
			(bin_table.item_code == item_code) & (warehouse.company == company) & (bin_table.actual_qty != 0)
		)
		.run(pluck=True)
	)


def is_standard_cost_item(item_code, company):
	return get_valuation_method(item_code, company) == "Standard Cost"


@frappe.whitelist()
def get_items(
	warehouse: str,
	posting_date: DateTimeLikeObject,
	posting_time: DateTimeLikeObject,
	company: str,
	item_code: str | None = None,
	ignore_empty_stock: bool | str | int = False,
):
	frappe.has_permission("Stock Reconciliation", "write", throw=True)
	frappe.has_permission("Item", "read", throw=True)
	frappe.has_permission("Warehouse", "read", doc=warehouse, throw=True)
	_require_reconciliation_permission("Warehouse", warehouse)
	if frappe.db.get_value("Warehouse", warehouse, "is_group"):
		for child_warehouse in frappe.db.get_descendants("Warehouse", warehouse):
			frappe.has_permission("Warehouse", "read", doc=child_warehouse, throw=True)
			_require_reconciliation_permission("Warehouse", child_warehouse)
	if item_code:
		frappe.has_permission("Item", "read", doc=item_code, throw=True)
		_require_reconciliation_permission("Item", item_code)

	ignore_empty_stock = cint(ignore_empty_stock)
	items = []
	if item_code and warehouse:
		items = get_item_and_warehouses(item_code, warehouse)

	if not item_code:
		items = get_items_for_stock_reco(warehouse, company)

	res = []
	itemwise_batch_data = get_itemwise_batch(warehouse, posting_date, company, item_code, posting_time)

	for d in items:
		if (d.item_code, d.warehouse) in itemwise_batch_data:
			for row in itemwise_batch_data.get((d.item_code, d.warehouse)):
				if ignore_empty_stock and not row.qty:
					continue

				args = get_item_data(row, row.qty, row.valuation_rate)
				res.append(args)
		else:
			stock_bal = _get_stock_balance(
				d.item_code,
				d.warehouse,
				posting_date,
				posting_time,
				with_valuation_rate=True,
				with_serial_no=cint(d.has_serial_no),
			)
			qty, valuation_rate, serial_no = (
				stock_bal[0],
				stock_bal[1],
				stock_bal[2] if cint(d.has_serial_no) else "",
			)

			if ignore_empty_stock and not stock_bal[0]:
				continue

			if not qty and d.has_batch_no:
				valuation_rate = 0

			args = get_item_data(d, qty, valuation_rate, serial_no)

			res.append(args)

	item_codes = set()
	for row in res:
		item_codes.add(row["item_code"])
	if not item_codes:
		return res

	readable_items = set(
		frappe.get_list("Item", filters={"name": ["in", list(item_codes)]}, pluck="name", limit_page_length=0)
	)
	allowed_items = set(_reconciliation_allowed_docs("Item"))
	permitted = []
	for row in res:
		if row["item_code"] in readable_items and (not allowed_items or row["item_code"] in allowed_items):
			permitted.append(row)

	return permitted


def get_item_and_warehouses(item_code, warehouse):
	from frappe.utils.nestedset import get_descendants_of

	items = []
	stock_uom, has_serial_no, has_batch_no = frappe.get_cached_value(
		"Item", item_code, ["stock_uom", "has_serial_no", "has_batch_no"]
	)
	if frappe.get_cached_value("Warehouse", warehouse, "is_group"):
		childrens = get_descendants_of("Warehouse", warehouse, ignore_permissions=True, order_by="lft")
		for ch_warehouse in childrens:
			items.append(
				frappe._dict(
					{
						"item_code": item_code,
						"warehouse": ch_warehouse,
						"stock_uom": stock_uom,
						"has_serial_no": has_serial_no,
						"has_batch_no": has_batch_no,
					}
				)
			)
	else:
		items = [
			frappe._dict(
				{
					"item_code": item_code,
					"warehouse": warehouse,
					"stock_uom": stock_uom,
					"has_serial_no": has_serial_no,
					"has_batch_no": has_batch_no,
				}
			)
		]

	return items


def get_items_for_stock_reco(warehouse, company):
	lft, rgt = frappe.db.get_value("Warehouse", warehouse, ["lft", "rgt"])

	item = frappe.qb.DocType("Item")
	bin_dt = frappe.qb.DocType("Bin")
	wh = frappe.qb.DocType("Warehouse")
	item_default = frappe.qb.DocType("Item Default")

	warehouses_in_tree = (
		frappe.qb.from_(wh).select(wh.name).where((wh.lft >= lft) & (wh.rgt <= rgt) & (wh.is_group == 0))
	)

	items = (
		frappe.qb.from_(bin_dt)
		.inner_join(item)
		.on(item.name == bin_dt.item_code)
		.select(
			item.name.as_("item_code"),
			item.item_name,
			bin_dt.warehouse.as_("warehouse"),
			item.has_serial_no,
			item.has_batch_no,
			item.stock_uom,
		)
		.where(
			((item.disabled == 0) | item.disabled.isnull())
			& (item.is_stock_item == 1)
			& (item.has_variants == 0)
			& bin_dt.warehouse.isin(warehouses_in_tree)
		)
		.run(as_dict=1)
	)

	# Item Default holds at most one row per (item, company) -- enforced at the app layer by
	# Item.validate_item_defaults ("Cannot set multiple Item Defaults for a company"), though not by a
	# DB-level unique constraint -- so the company filter already yields one row per item and the
	# original `group by i.name` (an arbitrary-row collapse) is a no-op for valid data.
	items += (
		frappe.qb.from_(item)
		.inner_join(item_default)
		.on(item.name == item_default.parent)
		.select(
			item.name.as_("item_code"),
			item.item_name,
			item_default.default_warehouse.as_("warehouse"),
			item.has_serial_no,
			item.has_batch_no,
			item.stock_uom,
		)
		.where(
			item_default.default_warehouse.isin(warehouses_in_tree)
			& (item.is_stock_item == 1)
			& (item.has_variants == 0)
			& ((item.disabled == 0) | item.disabled.isnull())
			& (item_default.company == company)
		)
		.run(as_dict=1)
	)

	# remove duplicates
	# check if item-warehouse key extracted from each entry exists in set iw_keys
	# and update iw_keys
	iw_keys = set()
	items = [
		item
		for item in items
		if [
			(item.item_code, item.warehouse) not in iw_keys,
			iw_keys.add((item.item_code, item.warehouse)),
		][0]
	]

	return items


def get_item_data(row, qty, valuation_rate, serial_no=None):
	return {
		"item_code": row.item_code,
		"warehouse": row.warehouse,
		"qty": qty,
		"item_name": row.item_name,
		"valuation_rate": valuation_rate,
		"current_qty": qty,
		"current_valuation_rate": valuation_rate,
		"current_serial_no": serial_no,
		"serial_no": serial_no,
		"batch_no": row.get("batch_no"),
		"stock_uom": row.get("stock_uom"),
	}


def get_itemwise_batch(warehouse, posting_date, company, item_code=None, posting_time=None):
	from erpnext.stock.report.batch_wise_balance_history.batch_wise_balance_history import get_data

	itemwise_batch_data = {}

	filters = frappe._dict(
		{"warehouse": warehouse, "from_date": posting_date, "to_date": posting_date, "company": company}
	)
	if posting_time:
		filters.to_datetime = get_combine_datetime(posting_date, posting_time)

	if item_code:
		filters.item_code = item_code

	data = get_data(filters)

	for row in data:
		itemwise_batch_data.setdefault((row[0], row[3]), []).append(
			frappe._dict(
				{
					"item_code": row[0],
					"warehouse": row[3],
					"qty": row[8],
					"valuation_rate": row[9],
					"item_name": row[1],
					"batch_no": row[4],
					"stock_uom": row[11],
				}
			)
		)

	return itemwise_batch_data


def get_row_stock_value_difference(voucher_type: str, voucher_no: str, voucher_detail_no: str):
	"""Net stock value change posted to the GL by a reconciliation row (sum of its SLEs)."""
	sle = frappe.qb.DocType("Stock Ledger Entry")
	result = (
		frappe.qb.from_(sle)
		.select(Sum(sle.stock_value_difference))
		.where(
			(sle.voucher_type == voucher_type)
			& (sle.voucher_no == voucher_no)
			& (sle.voucher_detail_no == voucher_detail_no)
			& (sle.is_cancelled == 0)
		)
	).run()

	return flt(result[0][0]) if result and result[0][0] else 0.0


@frappe.whitelist()
def get_stock_balance_for(
	item_code: str,
	warehouse: str,
	posting_date: DateTimeLikeObject,
	posting_time: DateTimeLikeObject | timedelta,
	batch_no: str | None = None,
	with_valuation_rate: bool = True,
	inventory_dimensions_dict: dict | None = None,
	row: StockReconciliationItem | str | dict | None = None,
	company: str | None = None,
):
	frappe.has_permission("Stock Reconciliation", "write", throw=True)
	frappe.has_permission("Item", "read", doc=item_code, throw=True)
	frappe.has_permission("Warehouse", "read", doc=warehouse, throw=True)
	_require_reconciliation_permission("Item", item_code)
	_require_reconciliation_permission("Warehouse", warehouse)
	check_warehouse_company(warehouse)
	check_company(company)

	return _get_stock_balance_for(
		item_code,
		warehouse,
		posting_date,
		posting_time,
		batch_no,
		with_valuation_rate,
		inventory_dimensions_dict,
		row,
		company,
	)


def _get_stock_balance_for(
	item_code,
	warehouse,
	posting_date,
	posting_time,
	batch_no=None,
	with_valuation_rate=True,
	inventory_dimensions_dict=None,
	row=None,
	company=None,
):
	item_dict = frappe.get_cached_value("Item", item_code, ["has_serial_no", "has_batch_no"], as_dict=1)

	row = frappe.parse_json(row)

	if isinstance(row, dict):
		row = frappe._dict(row)

	if not item_dict:
		# In cases of data upload to Items table
		msg = _("Item {0} does not exist.").format(item_code)
		frappe.throw(msg, title=_("Missing"))

	serial_nos = None
	has_serial_no = bool(item_dict.get("has_serial_no"))
	has_batch_no = bool(item_dict.get("has_batch_no"))

	use_serial_batch_fields = frappe.db.get_single_value("Stock Settings", "use_serial_batch_fields")

	if not batch_no and has_batch_no:
		# Not enough information to fetch data
		return {
			"qty": 0,
			"rate": 0,
			"serial_nos": None,
			"use_serial_batch_fields": row.use_serial_batch_fields if row else use_serial_batch_fields,
		}

	data = _get_stock_balance(
		item_code,
		warehouse,
		posting_date,
		posting_time,
		with_valuation_rate=True,
		with_serial_no=has_serial_no and not has_batch_no,
		inventory_dimensions_dict=inventory_dimensions_dict,
	)

	if has_serial_no and not has_batch_no:
		qty, rate, serial_nos = data
	else:
		qty, rate = data

	if item_dict.get("has_batch_no"):
		qty = (
			get_batch_qty_for_stock(
				batch_no,
				warehouse,
				posting_date=posting_date,
				posting_time=posting_time,
				for_stock_levels=True,
				consider_negative_batches=True,
				do_not_check_future_batches=True,
			)
			or 0
		)

		if has_serial_no:
			serial_no_details = get_available_serial_nos(
				frappe._dict(
					{
						"item_code": item_code,
						"warehouse": warehouse,
						"posting_datetime": get_combine_datetime(posting_date, posting_time),
						"ignore_warehouse": 1,
						"has_batch_no": 1,
						"ignore_reserved_stock": True,
					}
				)
			)
			serial_nos = "\n".join(
				SerialBatchIdentity("Serial No").get_numbers(
					item_code, [d.serial_no for d in serial_no_details if d.batch_no == batch_no]
				)
			)

		if row and row.use_serial_batch_fields and row.batch_no and (qty or row.current_qty):
			# inherited from get_incoming_rate before the split; scoped here rather than at the top
			# of the function so the guard covers exactly the path it covered before
			check_warehouse_company(row.warehouse)
			rate = _get_incoming_rate(
				frappe._dict(
					{
						"item_code": row.item_code,
						"warehouse": row.warehouse,
						"qty": flt(qty or row.current_qty) * -1,
						"batch_no": row.batch_no,
						"company": company,
						"posting_date": posting_date,
						"posting_time": posting_time,
						"creation": row.get("creation") if row and row.get("creation") else now(),
					}
				)
			)

	# For a Standard Cost item with no on-hand stock to derive a rate from (an opening entry, or an
	# empty warehouse), default the rate to the standard rate effective on the posting date so the form
	# shows it. When stock already exists, the balance rate is already the standard rate, so it is left
	# alone - overriding it with the (possibly just-changed) standard rate would hide a real value change
	# from remove_items_with_no_change.
	if not rate and company and is_standard_cost_item(item_code, company):
		from erpnext.stock.doctype.item_standard_cost.item_standard_cost import get_item_standard_rate

		standard_rate = get_item_standard_rate(item_code, company, posting_date)
		if standard_rate is not None:
			rate = standard_rate

	return {
		"qty": qty,
		"rate": rate if cint(with_valuation_rate) else 0,
		"serial_nos": serial_nos,
		"use_serial_batch_fields": row.use_serial_batch_fields if row else use_serial_batch_fields,
	}


def _reconciliation_allowed_docs(doctype):
	return get_allowed_docs_for_doctype(
		get_user_permissions(frappe.session.user).get(doctype, []), "Stock Reconciliation"
	)


def _require_reconciliation_permission(doctype, name):
	allowed_docs = _reconciliation_allowed_docs(doctype)
	if allowed_docs and name not in allowed_docs:
		_refuse()


@frappe.whitelist()
def get_difference_account(purpose: str, company: str):
	frappe.has_permission("Stock Reconciliation", "read", throw=True)
	frappe.has_permission("Company", "select", doc=company, throw=True)
	_require_reconciliation_permission("Company", company)

	if purpose in ("Stock Reconciliation", ADJUSTMENT_ENTRY):
		account = get_default_account(company, STOCK_ADJUSTMENT, required=True)
	else:
		account = frappe.db.get_value(
			"Account", {"is_group": 0, "company": company, "account_type": "Temporary"}, "name"
		)

	return account


def on_doctype_update():
	# Adjustment Entries are few among many reconciliations, and every stock ledger entry looks for
	# a later one of its item (erpnext.stock.valuation_adjustment.validate_no_later_adjustment_entry)
	frappe.db.add_index("Stock Reconciliation", ["purpose", "posting_date"])
