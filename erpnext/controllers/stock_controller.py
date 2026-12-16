# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
from collections import defaultdict
from itertools import chain

import frappe
from frappe import _, bold
from frappe.query_builder import Case, Criterion, Order, Tuple
from frappe.query_builder.functions import Count, Max, Min
from frappe.query_builder.terms import ParameterizedValueWrapper
from frappe.utils import cint, cstr, flt, get_datetime, get_link_to_form, getdate

import erpnext
from erpnext.accounts.general_ledger import (
	make_gl_entries,
	make_reverse_gl_entries,
)
from erpnext.accounts.utils import cancel_exchange_gain_loss_journal
from erpnext.controllers.accounts_controller import AccountsController
from erpnext.controllers.sales_and_purchase_return import (
	available_serial_batch_for_return,
	filter_serial_batches,
	get_return_reference_field,
	make_serial_batch_bundle_for_return,
)

# Re-exported for backward compatibility; canonical home is erpnext.exceptions.
from erpnext.exceptions import (
	BatchExpiredError,
	QualityInspectionNotSubmittedError,
	QualityInspectionRejectedError,
	QualityInspectionRequiredError,
)
from erpnext.setup.doctype.brand.brand import get_brand_defaults
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.stock import get_warehouse_account, get_warehouse_account_map
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import (
	get_mandatory_dimension_fields,
	get_mandatory_inventory_dimensions,
)
from erpnext.stock.doctype.item.item import get_item_defaults
from erpnext.stock.doctype.purchase_receipt.services.billing_status import is_billed_by_qty
from erpnext.stock.services.internal_transfer import StockInternalTransferService
from erpnext.stock.stock_ledger import get_items_to_be_repost, get_next_stock_reco

STOCK_ITEM_TABLES = ("items", "packed_items", "supplied_items", "stock_items")
STOCK_WAREHOUSE_FIELDS = (
	"warehouse",
	"s_warehouse",
	"t_warehouse",
	"rejected_warehouse",
	"target_warehouse",
	"from_warehouse",
)
PARENT_WAREHOUSE_FIELDS = (
	"set_warehouse",
	"set_target_warehouse",
	"set_from_warehouse",
	"rejected_warehouse",
	"supplier_warehouse",
	"from_warehouse",
	"to_warehouse",
)


class StockController(AccountsController):
	def validate(self):
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService
		from erpnext.stock.services.serial_batch_validation_service import SerialBatchValidationService

		validation = SerialBatchValidationService(self)

		super().validate()

		if self.docstatus == 0:
			for table_name in ["items", "packed_items", "supplied_items"]:
				validation.validate_duplicate_serial_and_batch_bundle(table_name)

		# returns are inspectable too: a sales return brings stock back in and can
		# carry its own (Inbound) quality triggers
		self.validate_inspection()

		validation.validate_warehouse_of_sabb()
		validation.validate_serialized_batch()
		SerialBatchBundleService(self).clean_serial_nos()
		self.validate_customer_provided_item()
		# before the stock UOM rate, which divides by the factor
		self.reset_conversion_factor()
		self.set_rate_of_stock_uom()
		StockInternalTransferService(self).validate_internal_transfer()
		self.validate_inventory_dimension_mandatory()

	def validate_inventory_dimension_mandatory(self):
		# Done here instead of field-level `reqd`, to skip service rows and never block a cancel.
		# An invoice without Update Stock moves no stock, so dimensions do not apply to it.
		if self.docstatus >= 2 or (
			self.doctype in ("Sales Invoice", "Purchase Invoice") and not self.update_stock
		):
			return

		# a draft saved with ignore_mandatory (e.g. mapped from a Pick List) gets its dimensions before submit
		if self.docstatus == 0 and self.flags.ignore_mandatory:
			return

		for table_field in STOCK_ITEM_TABLES:
			if rows := self.get(table_field):
				self.validate_mandatory_dimensions_in_table(rows)

	def validate_mandatory_dimensions_in_table(self, rows):
		child_doctype = rows[0].doctype
		dimensions = get_mandatory_inventory_dimensions(child_doctype)
		if not dimensions:
			return

		child_meta = frappe.get_meta(child_doctype)
		for dimension in dimensions:
			mandatory_fields = get_mandatory_dimension_fields(child_doctype, dimension)
			for row in rows:
				if not self.is_service_item_row(row):
					self.validate_mandatory_dimension_row(row, dimension, mandatory_fields, child_meta)

	def is_service_item_row(self, row) -> bool:
		item_code = row.get("item_code")
		return bool(item_code) and not frappe.get_cached_value("Item", item_code, "is_stock_item")

	def validate_mandatory_dimension_row(self, row, dimension, mandatory_fields, child_meta):
		for fieldname, condition in mandatory_fields:
			if not child_meta.has_field(fieldname) or row.get(fieldname):
				continue

			if condition and not frappe.safe_eval(condition, {"doc": row, "parent": self}):
				continue

			frappe.throw(
				_("Row #{0}: {1} is mandatory for the Inventory Dimension {2}.").format(
					row.idx,
					bold(_(child_meta.get_label(fieldname))),
					bold(dimension.name),
				)
			)

	def on_update(self):
		super().on_update()
		self.check_zero_rate()

	def reset_conversion_factor(self):
		for row in self.get("items"):
			if row.uom != row.stock_uom:
				continue

			if row.conversion_factor != 1.0:
				row.conversion_factor = 1.0
				frappe.msgprint(
					_(
						"Conversion factor for item {0} has been reset to 1.0 as the uom {1} is same as stock uom {2}."
					).format(bold(row.item_code), bold(row.uom), bold(row.stock_uom)),
					alert=True,
				)

	def check_zero_rate(self):
		if self.doctype in [
			"Purchase Invoice",
			"Sales Invoice",
			"Delivery Note",
			"Purchase Receipt",
			"Stock Entry",
			"Stock Reconciliation",
		]:
			for item in self.get("items"):
				if (
					(
						item.get("valuation_rate") == 0
						or (item.get("incoming_rate") == 0 and self.get("update_stock", 1))
					)
					and item.get("allow_zero_valuation_rate") == 0
					and frappe.get_cached_value("Item", item.item_code, "is_stock_item")
				):
					frappe.toast(
						_("Row #{0}: Item {1} has zero rate but '{2}' is not enabled.").format(
							item.idx,
							frappe.bold(item.item_code),
							item.meta.get_translated_label("allow_zero_valuation_rate"),
						),
						indicator="orange",
					)

	def validate_items_exist(self):
		if not self.get("items"):
			return

		items = [d.item_code for d in self.get("items")]

		exists_items = frappe.get_all("Item", filters={"name": ("in", items)}, pluck="name")
		non_exists_items = set(items) - set(exists_items)

		if non_exists_items:
			frappe.throw(_("Items {0} do not exist in the Item master.").format(", ".join(non_exists_items)))

	def get_item_wise_inventory_account_map(self):
		inventory_account_map = frappe._dict()
		for table in ["items", "packed_items", "supplied_items", "stock_items"]:
			if not self.get(table):
				continue

			_map = get_item_wise_inventory_account_map(self.get(table), self.company)
			inventory_account_map.update(_map)

		return inventory_account_map

	@property
	def use_item_inventory_account(self):
		return frappe.get_cached_value("Company", self.company, "enable_item_wise_inventory_account")

	@property
	def first_sle_creation(self):
		"""Creation of this entry's earliest ledger entry, if it has posted any yet."""
		return frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": self.name, "voucher_type": self.doctype, "is_cancelled": 0},
			"creation",
			order_by="creation asc",
		)

	def get_inventory_account_dict(
		self, row, inventory_account_map, warehouse_field=None, *, raise_error=True
	):
		account_dict = frappe._dict()

		if isinstance(row, dict):
			row = frappe._dict(row)

		if self.use_item_inventory_account:
			item_code = (
				row.rm_item_code if hasattr(row, "rm_item_code") and row.rm_item_code else row.item_code
			)

			account_dict = inventory_account_map.get(item_code)

			if not account_dict:
				frappe.throw(
					_(
						"Please set default inventory account for item {0}, or their item group or brand."
					).format(bold(item_code))
				)

			return account_dict

		if not warehouse_field:
			warehouse_field = "warehouse"

		warehouse = row.get(warehouse_field)
		if not warehouse:
			warehouse = self.get(warehouse_field)

		if warehouse:
			account_dict = inventory_account_map.get(warehouse)
			if not account_dict and raise_error:
				account = get_warehouse_account(frappe.get_cached_doc("Warehouse", warehouse))
				account_dict = frappe._dict(
					account=account,
					account_currency=frappe.get_cached_value("Account", account, "account_currency"),
				)
				inventory_account_map[warehouse] = account_dict

		return account_dict

	def get_inventory_account_map(self):
		if self.use_item_inventory_account:
			return self.get_item_wise_inventory_account_map()

		return get_warehouse_account_map(self.company)

	def make_gl_entries(self, gl_entries=None, from_repost=False, via_landed_cost_voucher=False):
		if self.docstatus == 2:
			make_reverse_gl_entries(voucher_type=self.doctype, voucher_no=self.name)

		provisional_accounting_for_non_stock_items = cint(
			frappe.get_cached_value(
				"Company", self.company, "enable_provisional_accounting_for_non_stock_items"
			)
		)

		is_asset_pr = any(d.get("is_fixed_asset") for d in self.get("items"))
		need_inventory_map = (self.get_stock_items() or self.get("packed_items")) and (
			cint(erpnext.is_perpetual_inventory_enabled(self.company))
		)

		inventory_account_map = frappe._dict()
		if need_inventory_map:
			inventory_account_map = self.get_inventory_account_map()

		if need_inventory_map or provisional_accounting_for_non_stock_items or is_asset_pr:
			if self.docstatus == 1:
				if not gl_entries:
					gl_entries = (
						self.get_gl_entries(inventory_account_map, via_landed_cost_voucher)
						if self.doctype == "Purchase Receipt"
						else self.get_gl_entries(inventory_account_map)
					)
				make_gl_entries(gl_entries, from_repost=from_repost)

	def make_bundle_using_old_serial_batch_fields(self, table_name=None, via_landed_cost_voucher=False):
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService

		return SerialBatchBundleService(self).make_bundle_using_old_serial_batch_fields(
			table_name, via_landed_cost_voucher
		)

	def make_bundle_for_sales_purchase_return(self, table_name=None):
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService

		return SerialBatchBundleService(self).make_bundle_for_sales_purchase_return(table_name)

	def validate_future_batch_quantity(self):
		"""Block a batch taken out from going negative later. Call once the voucher's ledger is posted."""
		bundles = frappe.get_all(
			"Serial and Batch Bundle",
			filters={
				"voucher_type": self.doctype,
				"voucher_no": self.name,
				"type_of_transaction": "Outward",
				"has_batch_no": 1,
				"docstatus": 1,
				"is_cancelled": 0,
			},
			pluck="name",
		)
		for bundle in bundles:
			frappe.get_doc("Serial and Batch Bundle", bundle).validate_future_batch_quantity()

	def set_use_serial_batch_fields(self):
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService

		return SerialBatchBundleService(self).set_use_serial_batch_fields()

	def get_gl_entries(
		self, inventory_account_map=None, default_expense_account=None, default_cost_center=None
	):
		from erpnext.stock.services.base_stock_gl_composer import BaseStockGLComposer

		return BaseStockGLComposer(self).compose(
			inventory_account_map, default_expense_account, default_cost_center
		)

	def get_items_and_warehouses(self) -> tuple[list[str], list[str]]:
		from erpnext.stock.services.stock_ledger_service import StockLedgerService

		return StockLedgerService(self).get_items_and_warehouses()

	def get_stock_ledger_details(self):
		from erpnext.stock.services.stock_ledger_service import StockLedgerService

		return StockLedgerService(self).get_stock_ledger_details()

	def delete_auto_created_batches(self):
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService

		return SerialBatchBundleService(self).delete_auto_created_batches()

	def set_serial_and_batch_bundle(self, table_name=None, ignore_validate=False):
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService

		return SerialBatchBundleService(self).set_serial_and_batch_bundle(table_name, ignore_validate)

	def make_package_for_transfer(
		self,
		serial_and_batch_bundle,
		warehouse,
		type_of_transaction=None,
		do_not_submit=None,
		qty=0,
		include_bundle=None,
		exclude_serial_nos=None,
		total_qty=0,
		exclude_batch_qty=None,
		from_last_entry=False,
	):
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService

		return SerialBatchBundleService(self).make_package_for_transfer(
			serial_and_batch_bundle,
			warehouse,
			type_of_transaction,
			do_not_submit,
			qty,
			include_bundle,
			exclude_serial_nos,
			total_qty,
			exclude_batch_qty,
			from_last_entry,
		)

	def get_return_stock_qty(self, row, qty, warehouse) -> float:
		"""Stock qty a return row moves, signed as its qty: no more than its original row moved in the
		warehouse, less the row's other returns, and all that is left once it returns the rest of the
		row's qty."""
		from erpnext.controllers.buying_controller import get_stock_qty

		if self.docstatus == 2:
			return self.get_posted_return_qty(row, warehouse)

		left = self.get_row_left_to_return(row, warehouse)
		if left is None:
			return get_stock_qty(row, qty)

		return self.take_from_row_left_to_return(left, row, qty)

	def take_from_row_left_to_return(self, left, row, qty) -> float:
		"""Stock qty a return row takes from what is left of its original row, signed as its qty, taken off
		what is left: no more than is left, and all of it once the row returns the rest of the qty."""
		from erpnext.controllers.buying_controller import get_stock_qty

		precision = row.precision("stock_qty")
		left.unrounded_stock_qty += flt(qty) * flt(row.conversion_factor)
		if flt(left.unrounded_stock_qty, precision) <= 0:
			taken = -left.stock_qty
		else:
			taken = max(get_stock_qty(row, qty), -left.stock_qty)

		left.stock_qty = flt(left.stock_qty + taken, precision)
		return taken

	def get_row_left_to_return(self, row, warehouse) -> frappe._dict | None:
		"""Unrounded and posted stock qty the returned original row moved in the warehouse that its other
		returns and the earlier rows of this return have not moved back, or None if it moved no stock
		there. A delivery counts every warehouse its rows used, as a return can put its stock back in
		another one."""
		from erpnext.controllers.buying_controller import get_posted_stock_qty_by_row

		reference_field = get_return_reference_field(self.doctype)
		original_row = row.get(reference_field)
		if not original_row:
			return None

		item = frappe.qb.DocType(row.doctype)
		fields = [item.name, item.qty, item.conversion_factor, item.warehouse]
		if frappe.get_meta(row.doctype).has_field("rejected_warehouse"):
			fields += [item.rejected_qty, item.rejected_warehouse]

		query = (
			frappe.qb.from_(item)
			.select(*fields)
			.where(
				(item.docstatus == 1)
				& (
					(item.name == original_row)
					| ((item[reference_field] == original_row) & (item.parent != self.name))
				)
			)
		)
		if self.meta.has_field("update_stock"):
			parent = frappe.qb.DocType(self.doctype)
			query = query.inner_join(parent).on(parent.name == item.parent).select(parent.update_stock)

		rows = query.run(as_dict=True)
		earlier_rows = [d for d in self.items if d.get(reference_field) == original_row and d.idx < row.idx]
		warehouses = (
			[warehouse] if self.is_stock_receipt() else list({d.warehouse for d in rows + earlier_rows})
		)
		posted_qty = get_posted_stock_qty_by_row([d.name for d in rows], warehouses)
		if original_row not in posted_qty:
			return None

		left = frappe._dict(
			unrounded_stock_qty=0.0, stock_qty=sum(posted_qty.values()) * self.get_stock_qty_sign()
		)
		for d in rows:
			if not d.get("update_stock", 1):
				continue  # a return without Update Stock moves no stock
			if d.warehouse in warehouses:
				left.unrounded_stock_qty += flt(d.qty) * flt(d.conversion_factor)
			if d.get("rejected_warehouse") in warehouses:
				left.unrounded_stock_qty += flt(d.rejected_qty) * flt(d.conversion_factor)

		left.stock_qty = max(flt(left.stock_qty, row.precision("stock_qty")), 0)

		# the earlier rows of this return post their entries first
		for d in earlier_rows:
			if d.warehouse not in warehouses:
				continue
			if self.posts_stock_ledger_entry(d.item_code, d.stock_qty):
				self.take_from_row_left_to_return(left, d, d.qty)
			else:  # takes nothing, and counts like a return that took nothing
				left.unrounded_stock_qty += flt(d.qty) * flt(d.conversion_factor)

		return left

	def get_posted_return_qty(self, row, warehouse):
		"""Qty the return row's entry moved in the warehouse, signed as its qty."""
		sign = self.get_stock_qty_sign()
		actual_qty = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_detail_no": row.name,
				"warehouse": warehouse,
				"is_cancelled": 0,
				"actual_qty": ("<", 0) if sign > 0 else (">", 0),
			},
			"actual_qty",
		)
		return flt(actual_qty) * sign

	def posts_stock_ledger_entry(self, item_code, stock_qty) -> bool:
		"""Whether a row of a stock item posts its stock ledger entries."""
		return True

	def get_stock_qty_sign(self) -> int:
		"""1 where a row's stock qty goes into the warehouse, as on a receipt, -1 where it goes out."""
		return 1 if self.is_stock_receipt() else -1

	def get_sl_entries(self, d, args):
		from erpnext.stock.services.stock_ledger_service import StockLedgerService

		return StockLedgerService(self).get_sl_entries(d, args)

	def get_item_account_wise_lcv_entries(self):
		from erpnext.stock.doctype.landed_cost_voucher.landed_cost_voucher import (
			get_item_account_wise_lcv_entries,
		)

		return get_item_account_wise_lcv_entries(self)

	def make_sl_entries(self, sl_entries, allow_negative_stock=False, via_landed_cost_voucher=False):
		from erpnext.stock.services.stock_ledger_service import StockLedgerService

		return StockLedgerService(self).make_sl_entries(
			sl_entries, allow_negative_stock, via_landed_cost_voucher
		)

	def make_gl_entries_on_cancel(self, from_repost=False):
		if not from_repost:
			cancel_exchange_gain_loss_journal(frappe._dict(doctype=self.doctype, name=self.name))
		if frappe.db.exists("GL Entry", {"voucher_type": self.doctype, "voucher_no": self.name}):
			self.make_gl_entries()

	def validate_warehouse(self):
		from erpnext.stock.utils import (
			is_group_warehouse,
			validate_disabled_warehouse,
			validate_warehouse_company,
		)

		rows = self.get("items") + (self.get("packed_items") or [])
		warehouses = {
			row.get(fieldname)
			for row in rows
			for fieldname in ("warehouse", "target_warehouse", "from_warehouse")
			if row.get(fieldname)
		}

		for w in warehouses:
			validate_disabled_warehouse(w)
			validate_warehouse_company(w, self.company)
			is_group_warehouse(w)

	def update_billing_percentage(self, update_modified=True, settled_return_qty=None, *, reuse_doc=False):
		"""Set reuse_doc only when self was freshly loaded for this update."""
		args = {
			"target_dt": self.doctype + " Item",
			"target_parent_dt": self.doctype,
			"target_parent_field": "per_billed",
			"target_ref_field": "amount",
			"target_field": "billed_amt",
			"name": self.name,
		}

		if self.doctype == "Delivery Note":
			# Bill by amount, falling back to qty when the invoiced amount is short (e.g. rate drop).
			args["billing_percentage"] = self.get_delivery_note_billing_percentage(settled_return_qty)
		elif self.doctype == "Purchase Order" and is_billed_by_qty():
			from erpnext.buying.doctype.purchase_order.services.status import StatusService

			args["billing_percentage"] = StatusService(self).get_percent_billed_by_qty()

		self._update_percent_field(args, update_modified, target=self if reuse_doc else None)

	def get_delivery_note_billing_percentage(self, settled_return_qty=None):
		from erpnext.stock.doctype.delivery_note.services.billing_status import get_returned_qty_in_row_uom

		invoiced_qty_map = self.get_invoiced_qty_map(settled_return_qty)

		# Read fresh values; billed_amt is set on the rows just before this runs.
		items = frappe.get_all(
			"Delivery Note Item",
			filters={"parent": self.name, "parenttype": "Delivery Note"},
			fields=[
				"name",
				"qty",
				"returned_qty",
				"conversion_factor",
				"rate",
				"amount",
				"billed_amt",
				"closed",
			],
		)
		# A written off row leaves the basis. Once every row is written off there is
		# nothing left to measure against, so fall back to the whole table.
		items = [item for item in items if not item.closed] or items
		for item in items:
			item.returned_qty = get_returned_qty_in_row_uom(item)

		# A zero-amount Delivery Note has no amount to bill against, so bill it by qty.
		if not any(flt(item.amount) for item in items):
			for item in items:
				item.rate, item.amount, item.billed_amt = 1, item.qty, 0

		total_amount = sum(flt(item.amount) for item in items)
		total_returned = sum(flt(item.returned_qty) * flt(item.rate) for item in items)
		# Preserve the original amount basis once the entire Delivery Note is returned.
		use_original_amount = total_returned >= total_amount

		total_ref = total_billed = 0.0
		for item in items:
			net_amount = abs(
				flt(item.amount)
				if use_original_amount
				else flt(item.amount) - flt(item.returned_qty) * flt(item.rate)
			)
			if not net_amount:
				continue

			# Amount basis, capped at the delivery amount (mirrors _update_percent_field).
			amount_billed = min(abs(flt(item.billed_amt)), net_amount)

			# Qty basis: raises billing when the invoiced amount is short or zero.
			net_qty = flt(item.qty) - flt(item.returned_qty)
			invoiced_qty = flt(invoiced_qty_map.get(item.name, 0))
			qty_billed = net_amount * min(invoiced_qty / net_qty, 1) if net_qty else 0

			total_ref += net_amount
			total_billed += max(amount_billed, qty_billed)

		return round(total_billed / total_ref * 100, 6) if total_ref else 0

	def get_invoiced_qty_map(self, settled_return_qty=None):
		"""Pass `settled_return_qty` from `get_settled_return_qty` to reuse it between returns."""
		from erpnext.stock.doctype.delivery_note.services.billing_status import (
			get_invoiced_qty_of_rows,
			get_settled_return_qty,
		)

		# Billing against the Sales Order goes to delivery rows, never to return rows.
		so_details = set() if self.is_return else {item.so_detail for item in self.items if item.so_detail}
		qty_map = get_invoiced_qty_of_rows(self.name, so_details)

		# A row delivered against a Sales Invoice is invoiced in full.
		for item in self.items:
			if item.si_detail:
				qty_map.setdefault(item.name, flt(item.qty))

		# A return deducted on the original's invoice counts as credited.
		if self.is_return and self.return_against:
			if settled_return_qty is None:
				settled_return_qty = get_settled_return_qty(self.return_against)
			# The map can hold the return rows of sibling deliveries: look up only our own rows.
			for item in self.items:
				if item.name in settled_return_qty:
					qty_map[item.name] = qty_map.get(item.name, 0) - settled_return_qty[item.name]

		return qty_map

	def before_submit(self):
		from erpnext.stock.services.inspection_plan import get_inspection_plan
		from erpnext.stock.services.quality_quarantine import apply_quarantine_routing

		# routing a release would quarantine the released stock again
		if not self.is_quality_control_release():
			apply_quarantine_routing(self, get_inspection_plan(self))

	def is_quality_control_release(self):
		return self.doctype == "Stock Entry" and self.get("purpose") == "Quality Control Release"

	def validate_inspection(self):
		from erpnext.stock.services.inspection_plan import make_inspection_plan
		from erpnext.stock.services.quality_enforcement import (
			enforce_inspection_points,
			validate_inspection_references,
		)
		from erpnext.stock.services.quality_quarantine import (
			announce_quarantine,
			validate_quality_warehouse_usage,
		)
		from erpnext.stock.services.quality_tracking import validate_inspected_serial_consistency

		validate_inspection_references(self)

		# a Quality Control Release is the outcome of an inspection: gating it
		# would contradict the recorded decision
		if self.is_quality_control_release():
			return

		# an amended draft gets its store back first, so the plan sees it
		validate_quality_warehouse_usage(self)
		# validate runs before routing, so the plan sees the entered warehouses;
		# routing and lot creation in this request read the same plan
		plan = make_inspection_plan(self)
		announce_quarantine(self, plan)
		enforce_inspection_points(self, plan)
		validate_inspected_serial_consistency(self)

	def process_quality_control(self):
		"""On submit: inspected serials must agree with the rows, then inbound
		movements into Quality warehouses mint their Quality Control Lots."""
		from erpnext.stock.services.inspection_plan import get_inspection_plan
		from erpnext.stock.services.quality_quarantine import create_quality_control_lots
		from erpnext.stock.services.quality_tracking import validate_inspected_serial_consistency

		validate_inspected_serial_consistency(self)
		create_quality_control_lots(self, get_inspection_plan(self))

	def validate_quality_control_cancel(self):
		"""Before cancel: a lot that already released or rejected stock refuses
		the cancellation before the stock ledger reversal can go negative."""
		from erpnext.stock.services.quality_quarantine import block_cancel_when_lot_decided

		block_cancel_when_lot_decided(self)

	def cancel_quality_control(self):
		"""On cancel: untouched lots leave with the reversed stock."""
		from erpnext.stock.services.quality_quarantine import handle_source_document_cancel

		handle_source_document_cancel(self)

	def validate_quality_receipt_flows(self):
		"""Before a receiving document submits: check it against outstanding
		Goods Inward Note custody and validate the quality side-ledger moves."""
		from erpnext.stock.services.goods_inward import validate_custody_claims

		validate_custody_claims(self)
		self.update_quality_receipt_flows("before_submit")

	def update_quality_receipt_flows(self, event="on_submit"):
		"""Purchase-return allocations against Quality Control Lots and custody
		claims on Goods Inward Notes follow the receiving document: validated
		before submit, booked on submit, reversed on cancel."""
		from erpnext.stock.services.goods_inward import update_goods_inward_note_on_receipt
		from erpnext.stock.services.quality_returns import update_lots_for_purchase_return

		update_lots_for_purchase_return(self, event)
		update_goods_inward_note_on_receipt(self, event)

	def update_blanket_order(self, extra_blanket_orders=()):
		"""Refresh ordered qty of the blanket orders on the items and of `extra_blanket_orders`."""
		blanket_orders = {d.blanket_order for d in self.items if d.blanket_order}
		for blanket_order in sorted(blanket_orders.union(extra_blanket_orders)):
			frappe.get_doc("Blanket Order", blanket_order, for_update=True).update_ordered_qty()

	def validate_customer_provided_item(self):
		for d in self.get("items"):
			# Customer Provided parts will have zero valuation rate
			if frappe.get_cached_value("Item", d.item_code, "is_customer_provided_item"):
				d.allow_zero_valuation_rate = 1

	def set_rate_of_stock_uom(self):
		if self.doctype in [
			"Purchase Receipt",
			"Purchase Invoice",
			"Purchase Order",
			"Sales Invoice",
			"Sales Order",
			"Delivery Note",
			"Quotation",
		]:
			for d in self.get("items"):
				d.stock_uom_rate = d.rate / (d.conversion_factor or 1)

	def run_before_save_methods(self):
		from erpnext.stock.utils import lock_bins

		if self._action in ("submit", "cancel") and self.has_stock_update:
			lock_bins(self.get_item_warehouses())

		super().run_before_save_methods()

	@property
	def has_stock_update(self):
		if self.doctype == "POS Invoice":
			return False

		return not self.meta.has_field("update_stock") or bool(self.update_stock)

	def get_item_warehouses(self):
		parent_warehouses = {self.get(fieldname) for fieldname in PARENT_WAREHOUSE_FIELDS}
		item_warehouses = set()
		for table_name in STOCK_ITEM_TABLES:
			for row in self.get(table_name) or []:
				item_code = row.get("rm_item_code") or row.get("item_code")
				warehouses = parent_warehouses | {row.get(fieldname) for fieldname in STOCK_WAREHOUSE_FIELDS}
				item_warehouses.update(
					(item_code, warehouse) for warehouse in warehouses if item_code and warehouse
				)

		return item_warehouses

	def repost_future_sle_and_gle(self, force=False, via_landed_cost_voucher=False):
		from erpnext.stock.services.stock_ledger_service import StockLedgerService

		return StockLedgerService(self).repost_future_sle_and_gle(force, via_landed_cost_voucher)

	def update_project_consumed_material_cost(self):
		from erpnext.projects.doctype.project.project import update_consumed_material_cost

		projects = {self.get("project"), *(d.get("project") for d in self.get("items"))}
		update_consumed_material_cost(projects - {None, ""})

	def add_gl_entry(
		self,
		gl_entries,
		account,
		cost_center,
		debit,
		credit,
		remarks,
		against_account,
		debit_in_account_currency=None,
		credit_in_account_currency=None,
		account_currency=None,
		project=None,
		voucher_detail_no=None,
		item=None,
		posting_date=None,
		dimensions=None,
	):
		from erpnext.accounts.services.base_gl_composer import add_gl_entry

		add_gl_entry(
			self,
			gl_entries,
			account,
			cost_center,
			debit,
			credit,
			remarks,
			against_account,
			debit_in_account_currency,
			credit_in_account_currency,
			account_currency,
			project,
			voucher_detail_no,
			item,
			posting_date,
			dimensions,
		)

	def update_stock_reservation_entries(self):
		from erpnext.controllers.selling_controller import get_delivered_serial_batch_for_reservation

		def get_sre_list(item):
			table = frappe.qb.DocType("Stock Reservation Entry")
			query = (
				frappe.qb.from_(table)
				.select(table.name)
				.where(
					(table.docstatus == 1)
					& (table.voucher_type == data_map[purpose or self.doctype]["voucher_type"])
					& (
						table.voucher_no
						== data_map[purpose or self.doctype].get(
							"voucher_no", item.get("subcontracting_order")
						)
					)
				)
				# serial and batch reservations first, so a qty one only takes what they did not match
				.orderby(table.reservation_based_on, order=Order.desc)
				.orderby(table.creation)
			)
			if purpose == "Return of Components" and self._action == "cancel":
				# the cancel replays the receipts too, which use any supplier warehouse reservation of the item
				query = query.where(
					(table.item_code == item.item_code) & (table.warehouse == item.s_warehouse)
				)
			elif reference_field := data_map[purpose or self.doctype].get("voucher_detail_no_field"):
				query = query.where(table.voucher_detail_no == item.get(reference_field))
				# supplier warehouse reservations are used by the receipt, not the transfer
				if warehouse_field := data_map[purpose or self.doctype].get("exclude_warehouse_field"):
					query = query.where(table.warehouse != item.get(warehouse_field))
				# a return takes back from the supplier warehouse reservations
				if warehouse_field := data_map[purpose or self.doctype].get("warehouse_field"):
					query = query.where(table.warehouse == item.get(warehouse_field))
			else:
				query = query.where(
					(table.item_code == item.rm_item_code) & (table.warehouse == self.supplier_warehouse)
				)

			return query.run(pluck="name")

		def get_row_key(item):
			# receipts and returns share the order's supplier warehouse reservations of an item
			if purpose == "Return of Components":
				return (self.subcontracting_order, item.item_code, item.s_warehouse)
			if reference_field := data_map[purpose or self.doctype].get("voucher_detail_no_field"):
				return item.get(reference_field)
			if item.get("subcontracting_order"):
				return (item.subcontracting_order, item.rm_item_code, self.supplier_warehouse)

		def get_data_map():
			return {
				"Subcontracting Delivery": {
					"table_name": "items",
					"voucher_type": "Subcontracting Inward Order",
					"voucher_no": self.get("subcontracting_inward_order"),
					"voucher_detail_no_field": "scio_detail",
					"field": "delivered_qty",
				},
				"Send to Subcontractor": {
					"table_name": "items",
					"voucher_type": "Subcontracting Order",
					"voucher_no": self.get("subcontracting_order"),
					"voucher_detail_no_field": "sco_rm_detail",
					"exclude_warehouse_field": "t_warehouse",
					"field": "transferred_qty",
				},
				"Return of Components": {
					"table_name": "items",
					"voucher_type": "Subcontracting Order",
					"voucher_no": self.get("subcontracting_order"),
					"voucher_detail_no_field": "sco_rm_detail",
					"warehouse_field": "s_warehouse",
					"field": "transferred_qty",
				},
				"Subcontracting Receipt": {
					"table_name": "supplied_items",
					"voucher_type": "Subcontracting Order",
					"field": "consumed_qty",
				},
			}

		is_components_return = self.doctype == "Stock Entry" and self.is_reserved_components_return
		purpose = "Return of Components" if is_components_return else self.get("purpose")
		if (
			purpose in ("Subcontracting Delivery", "Return of Components")
			or (
				purpose == "Send to Subcontractor"
				and frappe.get_value("Subcontracting Order", self.subcontracting_order, "reserve_stock")
			)
			or (self.doctype == "Subcontracting Receipt" and self.has_reserved_stock() and not self.is_return)
		):
			data_map = get_data_map()

			field = data_map[purpose or self.doctype]["field"]
			if self._action == "cancel":
				rows = {
					get_row_key(item): item
					for item in self.get(data_map[purpose or self.doctype]["table_name"])
				}
				rows.pop(None, None)
				self.rebuild_reservation_usage(field, {key: get_sre_list(item) for key, item in rows.items()})
				return

			for item in self.get(data_map[purpose or self.doctype]["table_name"]):
				sre_list = get_sre_list(item)

				if not sre_list:
					continue

				qty = item.get("transfer_qty", item.get("consumed_qty"))
				# shared by the row's reservations, so none counts a serial / batch qty twice
				serial_nos, batch_qty = get_delivered_serial_batch_for_reservation(item)
				for sre in sre_list:
					if qty <= 0:
						break

					sre_doc = frappe.get_doc("Stock Reservation Entry", sre)

					working_qty = 0
					if sre_doc.reservation_based_on == "Serial and Batch":
						if sre_doc.has_serial_no:
							for entry in sre_doc.sb_entries:
								is_open = (
									entry.qty > entry.delivered_qty
									if self._action == "submit"
									else entry.delivered_qty
								)
								if entry.serial_no in serial_nos and is_open:
									entry.delivered_qty = 1 if self._action == "submit" else 0
									entry.db_update()
									working_qty += 1
									serial_nos.remove(entry.serial_no)
						else:
							for entry in sre_doc.sb_entries:
								if entry.batch_no in batch_qty:
									delivered_qty = min(
										(entry.qty - entry.delivered_qty)
										if self._action == "submit"
										else entry.delivered_qty,
										batch_qty[entry.batch_no],
									)
									entry.delivered_qty = flt(
										entry.delivered_qty
										+ (
											delivered_qty
											if self._action == "submit"
											else (-1 * delivered_qty)
										),
										entry.precision("delivered_qty"),
									)
									entry.db_update()
									working_qty += delivered_qty
									batch_qty[entry.batch_no] -= delivered_qty
					else:
						working_qty = min(
							get_reservation_open_qty(sre_doc)
							if self._action == "submit"
							else sre_doc.get(field),
							qty,
						)

					sre_doc.set(
						field,
						flt(
							sre_doc.get(field)
							+ (working_qty if self._action == "submit" else (-1 * working_qty)),
							sre_doc.precision(field),
						),
					)
					sre_doc.db_update()
					sre_doc.update_reserved_qty_in_voucher()
					sre_doc.update_status()
					sre_doc.update_reserved_stock_in_bin()

					qty -= working_qty

	def rebuild_reservation_usage(self, field: str, sre_lists: dict):
		"""Replay all usage as it happened, this cancelled voucher's too, then take off only its share."""
		usages = group_reservation_usage(self.get_reservation_usage(list(sre_lists)))
		self.set_own_serial_batch_usage(usages)
		self.set_cancelled_serial_batch_usage(usages)
		for key, sre_list in sre_lists.items():
			sre_docs = [frappe.get_doc("Stock Reservation Entry", sre) for sre in sre_list]
			fields = {field, *(usage.field for usage in usages.get(key, []))}
			for sre_doc in sre_docs:
				for usage_field in fields:
					sre_doc.set(usage_field, 0)
				for entry in sre_doc.sb_entries:
					entry.delivered_qty = 0

			# the cancelled share stays in place during the replay, so later usage lands where it did on submit
			for usage in replay_reservation_usage(sre_docs, usages.get(key, []), self.name):
				give_back_reservation_usage(usage)

			for sre_doc in sre_docs:
				for entry in sre_doc.sb_entries:
					entry.db_update()
				sre_doc.db_update()
				sre_doc.update_reserved_qty_in_voucher()
				sre_doc.update_status()
				sre_doc.update_reserved_stock_in_bin()

	def set_own_serial_batch_usage(self, usages: dict) -> None:
		"""Read this voucher's serial and batch nos from its rows, as the ledger cancel unlinks its bundles."""
		from erpnext.controllers.selling_controller import get_delivered_serial_batch_for_reservation

		table_name = "supplied_items" if self.doctype == "Subcontracting Receipt" else "items"
		rows = {row.name: row for row in self.get(table_name)}
		for usage in chain.from_iterable(usages.values()):
			if usage.voucher == self.name:
				serial_nos, batch_qty = get_delivered_serial_batch_for_reservation(rows[usage.row])
				usage.serial_nos, usage.batch_qty = set(serial_nos), defaultdict(float, batch_qty)

	def set_cancelled_serial_batch_usage(self, usages: dict) -> None:
		"""Read the serial and batch nos of earlier cancelled vouchers from their cancelled bundles."""
		cancelled = {
			usage.row: usage
			for usage in chain.from_iterable(usages.values())
			if usage.cancelled_at and usage.voucher != self.name
		}
		if not cancelled:
			return

		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={
				"voucher_detail_no": ("in", list(cancelled)),
				"docstatus": 2,
				# a transfer's inward bundle shares its row
				"type_of_transaction": "Outward",
			},
			fields=["voucher_detail_no", "serial_no", "batch_no", "qty"],
		)
		for entry in entries:
			add_serial_batch_to_usage(
				cancelled[entry.voucher_detail_no], entry.serial_no, entry.batch_no, entry.qty
			)

	def get_reservation_usage(self, keys: list) -> list[dict]:
		"""Rows of the submitted and cancelled vouchers that used the reservations, oldest first."""
		if self.doctype == "Subcontracting Receipt" or self.is_reserved_components_return:
			# receipts consume and returns take back the same supplier warehouse reservations
			rows = self.get_receipt_consumption(keys) + self.get_components_return_usage(keys)
			return sorted(rows, key=lambda row: row.submitted_at)

		return self.get_stock_entry_usage(keys)

	def get_stock_entry_usage(self, details: list[str]) -> list[dict]:
		order_field, detail_field, field = (
			("subcontracting_inward_order", "scio_detail", "delivered_qty")
			if self.purpose == "Subcontracting Delivery"
			else ("subcontracting_order", "sco_rm_detail", "transferred_qty")
		)
		stock_entry = frappe.qb.DocType("Stock Entry")
		detail = frappe.qb.DocType("Stock Entry Detail")
		return (
			self.get_usage_query(stock_entry, detail, "transfer_qty", field)
			.select(detail[detail_field].as_("key"))
			.where(
				(stock_entry.purpose == self.purpose)
				& (stock_entry[order_field] == self.get(order_field))
				& detail[detail_field].isin(details)
			)
		).run(as_dict=True)

	def get_receipt_consumption(self, keys: list[tuple[str, str, str]]) -> list[dict]:
		receipt = frappe.qb.DocType("Subcontracting Receipt")
		supplied = frappe.qb.DocType("Subcontracting Receipt Supplied Item")
		rows = (
			self.get_usage_query(receipt, supplied, "consumed_qty", "consumed_qty")
			.select(supplied.subcontracting_order, supplied.rm_item_code, receipt.supplier_warehouse)
			.where(
				(receipt.is_return == 0)
				& (supplied.consumed_qty > 0)
				& Tuple(
					supplied.subcontracting_order, supplied.rm_item_code, receipt.supplier_warehouse
				).isin(keys)
			)
		).run(as_dict=True)

		for row in rows:
			row.key = (row.subcontracting_order, row.rm_item_code, row.supplier_warehouse)
		return rows

	def get_components_return_usage(self, keys: list[tuple[str, str, str]]) -> list[dict]:
		"""Returns of Components, each limited to its own supplied item's reservations as on submit."""
		stock_entry = frappe.qb.DocType("Stock Entry")
		detail = frappe.qb.DocType("Stock Entry Detail")
		rows = (
			self.get_usage_query(stock_entry, detail, "transfer_qty", "transferred_qty")
			.select(
				stock_entry.subcontracting_order,
				detail.item_code,
				detail.s_warehouse,
				detail.sco_rm_detail.as_("voucher_detail_no"),
			)
			.where(
				(stock_entry.purpose == "Material Transfer")
				& (stock_entry.is_return == 1)
				& (detail.sco_rm_detail != "")
				& Tuple(stock_entry.subcontracting_order, detail.item_code, detail.s_warehouse).isin(keys)
			)
		).run(as_dict=True)

		for row in rows:
			row.key = (row.subcontracting_order, row.item_code, row.s_warehouse)

		# returns submitted before the upgrade left the reservations alone
		cutoff = frappe.db.get_default("reserved_components_return_cutoff")
		return [row for row in rows if not cutoff or row.submitted_at > get_datetime(cutoff)]

	def get_usage_query(self, parent, child, qty_field: str, field: str):
		"""Rows of the submitted and cancelled `parent` vouchers, with their bundle entries, oldest first.
		Each row counts on the reservation's `field`."""
		bundle_entry = frappe.qb.DocType("Serial and Batch Entry")
		submitted_at, cancelled_at = get_ledger_entry_times(child.name, parent.docstatus)
		return (
			frappe.qb.from_(child)
			.join(parent)
			.on(parent.name == child.parent)
			.left_join(bundle_entry)
			.on(bundle_entry.parent == child.serial_and_batch_bundle)
			.select(
				child.name,
				child.parent.as_("voucher"),
				child[qty_field].as_("qty"),
				ParameterizedValueWrapper(field).as_("field"),
				submitted_at,
				cancelled_at,
				bundle_entry.serial_no,
				bundle_entry.batch_no,
				bundle_entry.qty.as_("bundle_qty"),
			)
			.where(parent.docstatus > 0)
			.orderby(submitted_at)
		)

	def check_for_on_hold_or_closed_status(
		self, ref_doctype: str, ref_fieldname: str, exclude_if_field: str | None = None
	) -> None:
		def _include(d):
			return d.get(ref_fieldname) and not (exclude_if_field and d.get(exclude_if_field))

		included = [(d, d.get(ref_fieldname)) for d in self.get("items") if _include(d)]
		if not included:
			return

		status_map = {
			r.name: r.status
			for r in frappe.get_all(
				ref_doctype,
				filters={"name": ["in", {name for _, name in included}]},
				fields=["name", "status"],
			)
		}

		errors = []
		seen = set()
		for _d, ref_name in included:
			if ref_name in seen:
				continue
			seen.add(ref_name)
			if (status := status_map.get(ref_name)) in ("Closed", "On Hold"):
				errors.append(
					_("{ref_doctype} {ref_name} status is {status}.").format(
						ref_doctype=frappe.bold(_(ref_doctype)),
						ref_name=frappe.bold(ref_name),
						status=frappe.bold(_(status)),
					)
				)

		if errors:
			frappe.throw("<br>".join(errors), frappe.InvalidStatusError)


@frappe.whitelist()
def show_accounting_ledger_preview(company: str, doctype: str, docname: str):
	from erpnext.controllers.ledger_preview import get_accounting_ledger_preview

	filters = frappe._dict(company=company, include_dimensions=1)
	doc = frappe.get_lazy_doc(doctype, docname)
	doc.check_permission("read")
	frappe.has_permission("GL Entry", "read", throw=True)
	doc.run_method("before_gl_preview")

	gl_columns, gl_data = get_accounting_ledger_preview(doc, filters)

	frappe.db.rollback()

	return {"gl_columns": gl_columns, "gl_data": gl_data}


@frappe.whitelist()
def show_payment_ledger_preview(company: str, doctype: str, docname: str):
	from erpnext.controllers.ledger_preview import get_payment_ledger_preview

	filters = frappe._dict(company=company)
	doc = frappe.get_lazy_doc(doctype, docname)
	doc.check_permission("read")
	frappe.has_permission("Payment Ledger Entry", "read", throw=True)
	doc.run_method("before_gl_preview")

	pl_columns, pl_data = get_payment_ledger_preview(doc, filters)

	frappe.db.rollback()

	return {"pl_columns": pl_columns, "pl_data": pl_data}


@frappe.whitelist()
def show_stock_ledger_preview(company: str, doctype: str, docname: str):
	from erpnext.controllers.ledger_preview import get_stock_ledger_preview

	filters = frappe._dict(company=company, valuation_field_type="Currency")
	doc = frappe.get_lazy_doc(doctype, docname)
	doc.check_permission("read")
	frappe.has_permission("Stock Ledger Entry", "read", throw=True)
	doc.run_method("before_sl_preview")

	sl_columns, sl_data = get_stock_ledger_preview(doc, filters)

	frappe.db.rollback()

	return {
		"sl_columns": sl_columns,
		"sl_data": sl_data,
	}


def repost_required_for_queue(doc: StockController) -> bool:
	"""check if stock document contains repeated item-warehouse with queue based valuation.

	if queue exists for repeated items then SLEs need to reprocessed in background again.
	"""

	consuming_sles = frappe.db.get_all(
		"Stock Ledger Entry",
		filters={
			"voucher_type": doc.doctype,
			"voucher_no": doc.name,
			"actual_qty": ("<", 0),
			"is_cancelled": 0,
		},
		fields=["item_code", "warehouse", "stock_queue"],
	)
	item_warehouses = [(sle.item_code, sle.warehouse) for sle in consuming_sles]

	unique_item_warehouses = set(item_warehouses)

	if len(unique_item_warehouses) == len(item_warehouses):
		return False

	for sle in consuming_sles:
		if sle.stock_queue != "[]":  # using FIFO/LIFO valuation
			return True
	return False


@frappe.whitelist()
def check_item_quality_inspection(
	doctype: str, docstatus: str | int, items: str | list[dict], docname: str | None = None
):
	"""Annotate a document's items for the inspection dialog.

	Every item is offered — inspection can be created ad hoc for items without a
	trigger. inspection_required marks the rows a Block or Warn point demands on
	the saved document. A Quarantine row is inspected on its lot after submit.
	"""
	from erpnext.stock.services.inspection_plan import get_reference_point
	from erpnext.stock.services.quality_tracking import get_row_doctypes

	items = frappe.parse_json(items)
	reference = _saved_reference(
		doctype, docname or next((i.get("parent") for i in items if i.get("parent")), None)
	)
	row_doctypes = get_row_doctypes(doctype)
	custody = {}
	if doctype == "Goods Inward Note" and reference:
		from erpnext.stock.doctype.goods_inward_note.goods_inward_note import get_custody_split

		custody = get_custody_split([row.name for row in reference.items])
	for item in items:
		# returns carry negative quantities; inspection thinks in physical units
		item["qty"] = abs(flt(item.get("qty")))
		if doctype == "Goods Inward Note":
			# only stock units still undecided in custody can be inspected; an
			# unsaved row holds all it arrived with
			split = custody.get(item.get("name"))
			conversion = flt(item.get("conversion_factor")) or 1
			item["qty"] = (
				split.undecided_in_custody
				if split
				else abs(flt(item.get("stock_qty"))) or item["qty"] * conversion
			)
		point = get_reference_point(reference, item.get("name")) if reference else None
		item["inspection_required"] = bool(point and point.action in ("Block", "Warn"))
		item["inspected_on_lot"] = bool(point and point.action == "Quarantine")
		item["inspection_basis"] = point.inspection_basis if point else "Sample"
		# the trigger's sample size (fixed or percentage of the quantity) pre-fills
		# the dialog; without one the core sample_quantity default stands
		computed_sample = point.sample_size(item.get("qty")) if point else None
		if computed_sample is not None:
			item["sample_quantity"] = computed_sample
		# the browser may hold a stale row (e.g. its inspection was cancelled since
		# the form was loaded) — the database decides whether a link still exists
		if item.get("name") and doctype != "Goods Inward Note":
			# an item row or a bundle component, never another table
			row_doctype = item.get("doctype") if item.get("doctype") in row_doctypes else row_doctypes[0]
			item["quality_inspection"] = frappe.db.get_value(
				row_doctype, item.get("name"), "quality_inspection"
			)
		if doctype == "Goods Inward Note":
			# a custody row carries no inspection link — it may be inspected in
			# batches, so it stays offered while undecided units remain; the
			# sentinel only tells the dialog to skip fully decided rows
			item["quality_inspection"] = None if item["qty"] > 0 else "fully decided"

	return items


@frappe.whitelist(methods=["POST"])
def make_quality_inspections(
	company: str, doctype: str, docname: str, items: str | list, inspection_type: str
):
	from erpnext.stock.services.inspection_plan import get_reference_point

	items = frappe.parse_json(items)
	reference = _saved_reference(doctype, docname)

	inspections = []
	for item in items:
		row_name = item.get("child_row_reference") or item.get("name")
		point = get_reference_point(reference, row_name) if reference else None
		# Each Quantity inspections record per-unit readings in a bundle; a sample
		# size does not apply to them (resolved server-side, not trusted from the dialog)
		each_quantity = bool(point and point.inspection_basis == "Each Quantity")

		if not each_quantity and flt(item.get("sample_size")) > abs(flt(item.get("qty"))):
			frappe.throw(
				_(
					"{item_name}'s Sample Size ({sample_size}) cannot be greater than the Accepted Quantity ({accepted_quantity})"
				).format(
					item_name=item.get("item_name"),
					sample_size=item.get("sample_size"),
					accepted_quantity=item.get("qty"),
				)
			)

		tranche = {}
		if doctype == "Goods Inward Note" and flt(item.get("qty")):
			# custody rows are decided in tranches: the dialog's quantity is
			# how much this inspection decides (bounded by the inspection's
			# own undecided-remainder validation)
			field = "unit_quantity" if each_quantity else "decided_quantity"
			tranche[field] = flt(item.get("qty"))

		quality_inspection = frappe.get_doc(
			{
				"company": company,
				"doctype": "Quality Inspection",
				"inspection_type": inspection_type,
				"inspected_by": frappe.session.user,
				"reference_type": doctype,
				"reference_name": docname,
				"item_code": item.get("item_code"),
				"description": item.get("description"),
				"sample_size": 0 if each_quantity else flt(item.get("sample_size")),
				"serial_no": item.get("serial_no"),
				"batch_no": item.get("batch_no"),
				"child_row_reference": item.get("child_row_reference"),
				"quality_trigger": point.quality_trigger if point else None,
				**tranche,
			}
		)
		quality_inspection.save()
		inspections.append(quality_inspection.name)

	return inspections


def _saved_reference(doctype, docname):
	if not docname or not frappe.db.exists(doctype, docname):
		return None
	reference = frappe.get_doc(doctype, docname)
	reference.check_permission("read")
	return reference


def is_reposting_pending():
	return frappe.db.exists(
		"Repost Item Valuation", {"docstatus": 1, "status": ["in", ["Queued", "In Progress"]]}
	)


def invalidate_future_sle_cache(voucher_type, voucher_no):
	if hasattr(frappe.local, "future_sle"):
		frappe.local.future_sle.pop((voucher_type, voucher_no), None)


def future_sle_exists(args, sl_entries=None, for_update=False):
	from erpnext.stock.utils import get_combine_datetime

	key = (args.voucher_type, args.voucher_no)
	if not hasattr(frappe.local, "future_sle"):
		frappe.local.future_sle = {}

	# The locking read neither uses nor fills the cache: a cached result may come from a plain
	# read that predates a concurrent later-posted SLE.
	if not for_update:
		if validate_future_sle_not_exists(args, key, sl_entries):
			return False
		elif get_cached_data(args, key):
			return True

	if not sl_entries:
		sl_entries = get_sle_entries_against_voucher(args)
		if not sl_entries:
			return

	or_conditions = get_conditions_to_validate_future_sle(sl_entries)

	posting_datetime = get_combine_datetime(args["posting_date"], args["posting_time"])
	args["posting_datetime"] = posting_datetime

	sle = frappe.qb.DocType("Stock Ledger Entry")
	# same-time entries sort by creation, so only those created after this voucher's come later
	is_later = sle.posting_datetime > posting_datetime
	if creation := get_voucher_sle_creation(args):
		is_later |= (sle.posting_datetime == posting_datetime) & (sle.creation > creation)

	query = (
		frappe.qb.from_(sle)
		.select(sle.item_code, sle.warehouse, Count(sle.name).as_("total_row"))
		.where(
			Criterion.any(or_conditions)
			& is_later
			& (sle.voucher_no != args["voucher_no"])
			& (sle.is_cancelled == 0)
		)
		.groupby(sle.item_code, sle.warehouse)
	)

	if for_update and frappe.db.db_type == "mariadb":
		query = query.force_index("item_code_warehouse_posting_datetime_creation_index").for_update()

	data = query.run(as_dict=1)

	if not for_update:
		for d in data:
			frappe.local.future_sle[key][(d.item_code, d.warehouse)] = d.total_row

	return len(data)


def validate_future_sle_not_exists(args, key, sl_entries=None):
	item_key = ""
	if args.get("item_code"):
		item_key = (args.get("item_code"), args.get("warehouse"))

	if not sl_entries and hasattr(frappe.local, "future_sle"):
		if key not in frappe.local.future_sle:
			return False

		if not frappe.local.future_sle.get(key) or (
			item_key and item_key not in frappe.local.future_sle.get(key)
		):
			return True


def get_cached_data(args, key):
	if key not in frappe.local.future_sle:
		frappe.local.future_sle[key] = frappe._dict({})

	if args.get("item_code"):
		item_key = (args.get("item_code"), args.get("warehouse"))
		count = frappe.local.future_sle[key].get(item_key)

		return True if (count or count == 0) else False
	else:
		return frappe.local.future_sle[key]


def get_voucher_sle_creation(args):
	"""Creation of the voucher's first SLE, cancelled ones included."""
	return frappe.db.get_value(
		"Stock Ledger Entry",
		{"voucher_type": args.voucher_type, "voucher_no": args.voucher_no},
		"creation",
		order_by="creation asc",
	)


def get_sle_entries_against_voucher(args):
	return frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_type": args.voucher_type, "voucher_no": args.voucher_no},
		fields=["item_code", "warehouse"],
		order_by="creation asc",
	)


def get_conditions_to_validate_future_sle(sl_entries):
	warehouse_items_map = {}
	for entry in sl_entries:
		if entry.warehouse not in warehouse_items_map:
			warehouse_items_map[entry.warehouse] = set()

		warehouse_items_map[entry.warehouse].add(entry.item_code)

	sle = frappe.qb.DocType("Stock Ledger Entry")
	or_conditions = []
	for warehouse, items in warehouse_items_map.items():
		or_conditions.append((sle.warehouse == warehouse) & sle.item_code.isin(list(items)))

	return or_conditions


def create_repost_item_valuation_entry(args):
	args = frappe._dict(args)
	repost_entry = frappe.new_doc("Repost Item Valuation")
	repost_entry.based_on = args.based_on
	if not args.based_on:
		repost_entry.based_on = "Transaction" if args.voucher_no else "Item and Warehouse"
	repost_entry.voucher_type = args.voucher_type
	repost_entry.voucher_no = args.voucher_no
	repost_entry.item_code = args.item_code
	repost_entry.warehouse = args.warehouse
	repost_entry.posting_date = args.posting_date
	repost_entry.posting_time = args.posting_time
	repost_entry.company = args.company
	repost_entry.allow_zero_rate = args.allow_zero_rate
	repost_entry.flags.ignore_links = True
	repost_entry.flags.ignore_permissions = True
	repost_entry.via_landed_cost_voucher = args.via_landed_cost_voucher
	repost_entry.skip_unchanged_entries = args.skip_unchanged_entries
	repost_entry.save()
	repost_entry.submit()


def create_item_wise_repost_entries(
	voucher_type,
	voucher_no,
	allow_zero_rate=False,
	via_landed_cost_voucher=False,
	skip_unchanged_entries=False,
):
	"""Using a voucher create repost item valuation records for all item-warehouse pairs."""

	from erpnext.stock.utils import get_valuation_method

	stock_ledger_entries = get_items_to_be_repost(voucher_type, voucher_no)
	company, docstatus = frappe.db.get_value(voucher_type, voucher_no, ["company", "docstatus"])

	distinct_item_warehouses = set()
	repost_entries = []

	for sle in stock_ledger_entries:
		item_wh = (sle.item_code, sle.warehouse)
		if item_wh in distinct_item_warehouses:
			continue
		distinct_item_warehouses.add(item_wh)

		# Standard Cost items don't need a full repost: a backdated entry only shifts future balances
		# (qty and value at the standard rate), which is done in place by update_qty_in_future_sle.
		# A later Stock Reconciliation keeps its counted balance, so its stock value difference and
		# GL depend on the shifted balance before it; only the repost recomputes those.
		if get_valuation_method(sle.item_code, company) == "Standard Cost" and not get_next_stock_reco(
			frappe._dict(sle, voucher_no=voucher_no, is_cancelled=docstatus == 2)
		):
			continue

		repost_entry = frappe.new_doc("Repost Item Valuation")
		repost_entry.based_on = "Item and Warehouse"

		repost_entry.item_code = sle.item_code
		repost_entry.warehouse = sle.warehouse
		repost_entry.posting_date = sle.posting_date
		repost_entry.posting_time = sle.posting_time
		repost_entry.allow_zero_rate = allow_zero_rate
		repost_entry.flags.ignore_links = True
		repost_entry.flags.ignore_permissions = True
		repost_entry.via_landed_cost_voucher = via_landed_cost_voucher
		repost_entry.skip_unchanged_entries = skip_unchanged_entries
		repost_entry.submit()
		repost_entries.append(repost_entry)

	return repost_entries


def create_accounting_repost_entry(voucher_type, voucher_no):
	repost_entry = frappe.new_doc("Repost Item Valuation")
	repost_entry.based_on = "Transaction"
	repost_entry.voucher_type = voucher_type
	repost_entry.voucher_no = voucher_no
	repost_entry.update(
		frappe.db.get_value(
			voucher_type, voucher_no, ["company", "posting_date", "posting_time"], as_dict=True
		)
	)
	repost_entry.repost_only_accounting_ledgers = 1
	repost_entry.flags.ignore_links = True
	repost_entry.flags.ignore_permissions = True
	repost_entry.submit()
	return repost_entry


def make_bundle_for_material_transfer(**kwargs):
	if isinstance(kwargs, dict):
		kwargs = frappe._dict(kwargs)

	bundle_doc = frappe.get_doc("Serial and Batch Bundle", kwargs.serial_and_batch_bundle)

	if not kwargs.type_of_transaction:
		kwargs.type_of_transaction = "Inward"

	bundle_doc = frappe.copy_doc(bundle_doc)
	bundle_doc.docstatus = 0
	bundle_doc.company = kwargs.company or bundle_doc.company
	bundle_doc.warehouse = kwargs.warehouse
	bundle_doc.type_of_transaction = kwargs.type_of_transaction
	if bundle_doc.voucher_type != kwargs.voucher_type:
		bundle_doc.voucher_detail_no = None

	bundle_doc.voucher_type = kwargs.voucher_type
	bundle_doc.voucher_no = "" if kwargs.is_new or kwargs.docstatus == 2 else kwargs.voucher_no
	bundle_doc.is_cancelled = 0

	if kwargs.include_bundle:
		for entry in frappe.get_doc("Serial and Batch Bundle", kwargs.include_bundle).entries:
			bundle_doc.append("entries", entry.as_dict(no_default_fields=True))

	if kwargs.exclude_serial_nos:
		exclude_serial_nos = set(kwargs.exclude_serial_nos)
		bundle_doc.entries = [row for row in bundle_doc.entries if row.serial_no not in exclude_serial_nos]

	if kwargs.exclude_batch_qty:
		remove_batch_qty(bundle_doc, kwargs.exclude_batch_qty)

	if kwargs.qty and not bundle_doc.has_serial_no:
		keep_entries_up_to_qty(bundle_doc, kwargs.qty, kwargs.from_last_entry)

	for idx, row in enumerate(bundle_doc.entries, start=1):
		row.idx = idx

	if kwargs.total_qty and not bundle_doc.has_serial_no:
		set_entries_total_qty(bundle_doc.entries, kwargs.total_qty)

	for row in bundle_doc.entries:
		row.is_outward = 0
		row.qty = abs(flt(row.qty))
		row.stock_value_difference = abs(row.stock_value_difference)
		if kwargs.type_of_transaction == "Outward":
			row.qty *= -1
			row.stock_value_difference *= -1
			row.is_outward = 1

		row.warehouse = kwargs.warehouse
		row.posting_datetime = bundle_doc.posting_datetime
		row.voucher_type = bundle_doc.voucher_type
		row.voucher_no = bundle_doc.voucher_no
		row.voucher_detail_no = bundle_doc.voucher_detail_no
		row.type_of_transaction = bundle_doc.type_of_transaction
		row.item_code = bundle_doc.item_code

	bundle_doc.set_incoming_rate()
	bundle_doc.calculate_qty_and_amount()
	bundle_doc.flags.ignore_permissions = True
	bundle_doc.flags.ignore_validate = True
	if kwargs.do_not_submit:
		bundle_doc.save(ignore_permissions=True)
	else:
		bundle_doc.submit()
		if kwargs.docstatus != 2:
			bundle_doc.check_future_entries_exists()

	return bundle_doc.name


def remove_batch_qty(bundle_doc, batch_qty):
	"""Take the given qty of each batch off the bundle entries, dropping the entries used up."""
	batch_qty = defaultdict(float, batch_qty)
	precision = frappe.get_precision("Serial and Batch Entry", "qty")

	keep = []
	for row in bundle_doc.entries:
		qty = abs(flt(row.qty))
		used = min(qty, batch_qty[row.batch_no])
		batch_qty[row.batch_no] -= used
		row.qty = flt(qty - used, precision)
		if row.qty > 0:
			keep.append(row)

	bundle_doc.entries = keep


def keep_entries_up_to_qty(bundle_doc, qty, from_last_entry=False):
	"""Keep the first, or last, entries that add up to the qty, so the package moves only that part."""
	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	qty_left = abs(flt(qty))
	entries = reversed(bundle_doc.entries) if from_last_entry else bundle_doc.entries

	keep = []
	for row in entries:
		if qty_left <= 0:
			break

		row.qty = min(abs(flt(row.qty)), qty_left)
		qty_left = flt(qty_left - row.qty, precision)
		keep.append(row)

	bundle_doc.entries = keep[::-1] if from_last_entry else keep


def get_ledger_entry_times(voucher_detail_no, docstatus):
	"""When a voucher row was submitted and, if cancelled, cancelled: its first and last stock ledger entries.

	Recreating a row's ledgers does not move the first, and the cancel's reverse entries are the last."""
	ledger_entry = frappe.qb.DocType("Stock Ledger Entry")

	def get_entry_time(aggregate):
		return (
			frappe.qb.from_(ledger_entry)
			.select(aggregate(ledger_entry.creation))
			.where(ledger_entry.voucher_detail_no == voucher_detail_no)
		)

	return (
		get_entry_time(Min).as_("submitted_at"),
		Case().when(docstatus == 2, get_entry_time(Max)).as_("cancelled_at"),
	)


def group_reservation_usage(rows: list[dict]) -> dict[str, list]:
	"""Usage of each reservation key, one per voucher row, in the order of `rows`."""
	usages = defaultdict(dict)
	for row in rows:
		usage = usages[row.key].get(row.name)
		if not usage:
			usage = usages[row.key][row.name] = frappe._dict(
				qty=flt(row.qty),
				field=row.field,
				voucher_detail_no=row.get("voucher_detail_no"),
				row=row.name,
				voucher=row.voucher,
				submitted_at=row.submitted_at,
				cancelled_at=row.cancelled_at,
				serial_nos=set(),
				batch_qty=defaultdict(float),
				shares=[],
			)
		add_serial_batch_to_usage(usage, row.serial_no, row.batch_no, row.bundle_qty)

	return {key: list(row_usages.values()) for key, row_usages in usages.items()}


def add_serial_batch_to_usage(usage, serial_no, batch_no, qty) -> None:
	if serial_no:
		usage.serial_nos.add(serial_no)
	if batch_no:
		usage.batch_qty[batch_no] += abs(flt(qty))


def replay_reservation_usage(sre_docs, usages, cancelled_voucher: str) -> list:
	"""Replay submits and earlier cancels in the order they happened; return the usage of `cancelled_voucher`.

	Each usage takes what was free at its submit and gives it back at its cancel."""
	submits = [(usage.submitted_at, False, usage) for usage in usages]
	cancels = [
		(usage.cancelled_at, True, usage)
		for usage in usages
		if usage.cancelled_at and usage.voucher != cancelled_voucher
	]
	for _time, is_cancel, usage in sorted(submits + cancels, key=lambda event: event[:2]):
		if is_cancel:
			give_back_reservation_usage(usage)
		else:
			take_reservation_usage(sre_docs, usage)

	return [usage for usage in usages if usage.voucher == cancelled_voucher]


def take_reservation_usage(sre_docs, usage) -> None:
	"""Count `usage` on the reservations made before it."""
	for sre_doc in sre_docs:
		# a return uses only its own supplied item's reservations
		if usage.voucher_detail_no not in (None, sre_doc.voucher_detail_no):
			continue
		if sre_doc.creation < usage.submitted_at:
			share = take_reservation_share(sre_doc, usage)
			apply_reservation_share(sre_doc, share)
			usage.shares.append((sre_doc, share))


def give_back_reservation_usage(usage) -> None:
	for sre_doc, share in usage.shares:
		apply_reservation_share(sre_doc, share, sign=-1)


def take_reservation_share(sre_doc, usage) -> frappe._dict:
	"""The part of `usage` that `sre_doc` has room for, taken off `usage`."""
	share = frappe._dict(qty=0, field=usage.field, entries={})
	if sre_doc.reservation_based_on != "Serial and Batch":
		share.qty = min(get_reservation_open_qty(sre_doc), usage.qty)
	else:
		for entry in sre_doc.sb_entries:
			if sre_doc.has_serial_no:
				entry_qty = 0
				if not flt(entry.delivered_qty) and entry.serial_no in usage.serial_nos:
					entry_qty = 1
					usage.serial_nos.discard(entry.serial_no)
			else:
				entry_qty = min(flt(entry.qty) - flt(entry.delivered_qty), usage.batch_qty[entry.batch_no])
				usage.batch_qty[entry.batch_no] -= entry_qty

			share.entries[entry.name] = entry_qty
			share.qty += entry_qty

	usage.qty -= share.qty
	return share


def apply_reservation_share(sre_doc, share, sign: int = 1) -> None:
	for entry in sre_doc.sb_entries:
		entry_qty = sign * share.entries.get(entry.name, 0)
		entry.delivered_qty = flt(flt(entry.delivered_qty) + entry_qty, entry.precision("delivered_qty"))

	sre_doc.set(
		share.field, flt(flt(sre_doc.get(share.field)) + sign * share.qty, sre_doc.precision(share.field))
	)


def get_reservation_open_qty(sre_doc) -> float:
	"""Reserved qty not yet delivered, transferred or consumed."""
	return (
		flt(sre_doc.reserved_qty)
		- flt(sre_doc.delivered_qty)
		- flt(sre_doc.transferred_qty)
		- flt(sre_doc.consumed_qty)
	)


def set_entries_total_qty(entries, total_qty):
	"""Let the last entry take the difference, so the entries add up to the stock qty the voucher posts."""
	entries[-1].qty = abs(flt(total_qty)) - sum(abs(flt(row.qty)) for row in entries[:-1])


def get_item_wise_inventory_account_map(rows, company):
	# returns dict of item_code and its inventory account details
	# Example: {"ITEM-001": {"account": "Stock - ABC", "account_currency": "INR"}, ...}

	inventory_map = frappe._dict()

	for row in rows:
		item_code = row.rm_item_code if hasattr(row, "rm_item_code") and row.rm_item_code else row.item_code
		if not item_code:
			continue

		if inventory_map.get(item_code):
			continue

		item_defaults = get_item_defaults(item_code, company)
		if item_defaults.default_inventory_account:
			inventory_map[item_code] = frappe._dict(
				{
					"account": item_defaults.default_inventory_account,
					"account_currency": item_defaults.inventory_account_currency,
				}
			)

		if not inventory_map.get(item_code):
			item_group_defaults = get_item_group_defaults(item_code, company)
			if item_group_defaults.default_inventory_account:
				inventory_map[item_code] = frappe._dict(
					{
						"account": item_group_defaults.default_inventory_account,
						"account_currency": item_group_defaults.inventory_account_currency,
					}
				)

		if not inventory_map.get(item_code):
			brand_defaults = get_brand_defaults(item_code, company)
			if brand_defaults.default_inventory_account:
				inventory_map[item_code] = frappe._dict(
					{
						"account": brand_defaults.default_inventory_account,
						"account_currency": brand_defaults.inventory_account_currency,
					}
				)

	return inventory_map
