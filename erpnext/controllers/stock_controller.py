# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
from collections import defaultdict
from itertools import chain

import frappe
from frappe import _, bold
from frappe.model.utils.mask import mask_dict_results
from frappe.query_builder import Case, Criterion, Order, Tuple
from frappe.query_builder.functions import Count, Max, Min, Sum
from frappe.query_builder.terms import ParameterizedValueWrapper
from frappe.utils import (
	cint,
	cstr,
	flt,
	format_datetime,
	get_datetime,
	get_link_to_form,
	getdate,
	now_datetime,
)

import erpnext
from erpnext.accounts.general_ledger import (
	make_gl_entries,
	make_reverse_gl_entries,
	process_gl_map,
)
from erpnext.accounts.utils import cancel_exchange_gain_loss_journal, get_fiscal_year
from erpnext.controllers.accounts_controller import AccountsController
from erpnext.controllers.sales_and_purchase_return import (
	available_serial_batch_for_return,
	filter_serial_batches,
	get_return_reference_field,
	make_serial_batch_bundle_for_return,
	remove_picked_serial_batches,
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
	get_evaluated_inventory_dimension,
	get_mandatory_dimension_fields,
	get_mandatory_inventory_dimensions,
)
from erpnext.stock.doctype.item.item import get_item_defaults
from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
	combine_datetime,
	get_batch_qty_for_stock,
	get_type_of_transaction,
)
from erpnext.stock.stock_ledger import get_items_to_be_repost, get_next_stock_reco

# Purposes whose inward (t_warehouse) row is inspected.
QI_INCOMING_PURPOSES = (
	"Material Receipt",
	"Repack",
	"Receive from Customer",
	"Subcontracting Return",
)

# Purposes whose outgoing (s_warehouse) row is inspected. This is an explicit
# allow-list rather than "everything that isn't incoming" so a new purpose can't
# silently start requiring a QI. Material Consumption for Manufacture is left out
# on purpose: an inspection_required BOM inspects the manufactured output (handled
# by the "Manufacture" finished-good rule), not each consumed raw material.
# Keep this in sync with erpnext.stock.qi_* helpers in transaction.js.
QI_OUTGOING_PURPOSES = (
	"Material Issue",
	"Material Transfer",
	"Material Transfer for Manufacture",
	"Send to Subcontractor",
	"Subcontracting Delivery",
	"Disassemble",
)


SECONDARY_ITEM_PURPOSES = ("Manufacture", "Repack", "Disassemble")


def is_inspection_exempt_secondary_row(doc, row) -> bool:
	"""Whether the row is a secondary item on a document that produces secondary items."""
	if not (row.get("secondary_item_type") or row.get("valuation_type")):
		return False

	if doc.doctype == "Stock Entry":
		return doc.purpose in SECONDARY_ITEM_PURPOSES

	return doc.doctype == "Subcontracting Receipt"


def stock_entry_row_requires_inspection(purpose, row):
	"""Check if this Stock Entry row need a Quality Inspection."""
	if purpose in SECONDARY_ITEM_PURPOSES and (row.get("secondary_item_type") or row.get("valuation_type")):
		return False
	if purpose == "Manufacture":
		return bool(row.is_finished_item)
	if purpose in QI_INCOMING_PURPOSES:
		return bool(row.t_warehouse)
	if purpose in QI_OUTGOING_PURPOSES:
		return bool(row.s_warehouse and row.s_warehouse != row.t_warehouse)
	return False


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
	#: Vouchers whose stock value change should also be booked to the Expenses Added To Stock
	#: account pair (Stock Entry, Stock Reconciliation). Purchase Receipt books its own, against
	#: the landed cost amount rather than the stock value difference.
	book_expenses_added_to_stock = False

	def validate(self):
<<<<<<< HEAD
=======
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService
		from erpnext.stock.services.serial_batch_validation_service import SerialBatchValidationService

		validation = SerialBatchValidationService(self)

>>>>>>> 4ce10f2 (fix(stock): check putaway capacity on every voucher that receives stock (#72546))
		super().validate()

		if self.docstatus == 0:
			for table_name in ["items", "packed_items", "supplied_items"]:
				self.validate_duplicate_serial_and_batch_bundle(table_name)

		if not self.get("is_return"):
			self.validate_inspection()

		self.validate_warehouse_of_sabb()
		self.validate_serialized_batch()
		self.clean_serial_nos()
		self.validate_customer_provided_item()
		# before the stock UOM rate, which divides by the factor
		self.reset_conversion_factor()
		self.set_rate_of_stock_uom()
<<<<<<< HEAD
		self.validate_internal_transfer()
		self.validate_putaway_capacity()
=======
		StockInternalTransferService(self).validate_internal_transfer()
>>>>>>> 4ce10f2 (fix(stock): check putaway capacity on every voucher that receives stock (#72546))
		self.validate_inventory_dimension_mandatory()

	def on_update(self):
		super().on_update()
		self.check_zero_rate()

	def validate_warehouse_of_sabb(self):
		is_internal_transfer = self.is_internal_transfer()
		doc_before_save = self.get_doc_before_save()
		bundle_details = {}

		for row in self.items:
			for fieldname in ("serial_and_batch_bundle", "rejected_serial_and_batch_bundle"):
				bundle = row.get(fieldname)
				if not bundle:
					continue

				if bundle not in bundle_details:
					bundle_details[bundle] = frappe.db.get_value(
						"Serial and Batch Bundle",
						bundle,
						["company", "type_of_transaction", "warehouse", "has_serial_no"],
						as_dict=True,
					)

				sabb_details = bundle_details[bundle]
				if sabb_details and sabb_details.company != self.company:
					frappe.throw(
						_(
							"Row #{0}: Company {1} does not match with the company {2} in Serial and Batch Bundle {3}."
						).format(row.idx, self.company, sabb_details.company, bundle)
					)

			sabb_details = bundle_details.get(row.get("serial_and_batch_bundle"))
			if not sabb_details:
				continue

			if is_internal_transfer or sabb_details.type_of_transaction != "Outward":
				continue

			warehouse = row.get("warehouse") or row.get("s_warehouse")
			if sabb_details.warehouse != warehouse:
				frappe.throw(
					_(
						"Row #{0}: Warehouse {1} does not match with the warehouse {2} in Serial and Batch Bundle {3}."
					).format(row.idx, warehouse, sabb_details.warehouse, row.serial_and_batch_bundle)
				)

			if self.doctype == "Stock Reconciliation":
				continue

			if sabb_details.has_serial_no and doc_before_save and doc_before_save.get("items"):
				prev_row = doc_before_save.get("items", {"idx": row.idx})
				if prev_row and prev_row[0].serial_and_batch_bundle != row.serial_and_batch_bundle:
					sabb_doc = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
					sabb_doc.validate_serial_no_status()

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
							item.meta.get_label("allow_zero_valuation_rate"),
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

	def validate_duplicate_serial_and_batch_bundle(self, table_name):
		if not self.get(table_name):
			return

		sbb_list = []
		for item in self.get(table_name):
			if item.get("serial_and_batch_bundle"):
				sbb_list.append(item.get("serial_and_batch_bundle"))

			if item.get("rejected_serial_and_batch_bundle"):
				sbb_list.append(item.get("rejected_serial_and_batch_bundle"))

		if sbb_list:
			SLE = frappe.qb.DocType("Stock Ledger Entry")
			data = (
				frappe.qb.from_(SLE)
				.select(SLE.voucher_type, SLE.voucher_no, SLE.serial_and_batch_bundle)
				.where(
					(SLE.docstatus == 1)
					& (SLE.serial_and_batch_bundle.notnull())
					& (SLE.serial_and_batch_bundle.isin(sbb_list))
				)
				.limit(1)
			).run(as_dict=True)

			if data:
				data = data[0]
				frappe.throw(
					_("Serial and Batch Bundle {0} is already used in {1} {2}.").format(
						frappe.bold(data.serial_and_batch_bundle), data.voucher_type, data.voucher_no
					)
				)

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

	def validate_serialized_batch(self):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		is_material_issue = False
		if self.doctype == "Stock Entry" and self.purpose in ["Material Issue", "Material Transfer"]:
			is_material_issue = True

		check_batches = self.is_batch_check_needed()
		# packed rows on batch fields get their bundle only at submit
		for d in self.get("items") + self.get_current_packed_rows():
			if hasattr(d, "serial_no") and hasattr(d, "batch_no") and d.serial_no and d.batch_no:
				serial_nos = frappe.get_all(
					"Serial No",
					fields=["batch_no", "name", "warehouse"],
					filters={"name": ("in", get_serial_nos(d.serial_no))},
				)

				for row in serial_nos:
					if row.warehouse and row.batch_no != d.batch_no:
						frappe.throw(
							_("Row #{0}: Serial No {1} does not belong to Batch {2}").format(
								d.idx, row.name, d.batch_no
							)
						)

			if (
				check_batches
				and flt(d.qty) > 0.0
				and d.get("batch_no")
				and self.get("posting_date")
				and self.docstatus < 2
			):
				expiry_date, disabled = frappe.get_cached_value(
					"Batch", d.get("batch_no"), ["expiry_date", "disabled"]
				)
				self.validate_batch_is_usable(
					d.idx, d.batch_no, None if is_material_issue else expiry_date, disabled
				)

		if check_batches:
			self.validate_outward_bundle_batches(check_expiry=not is_material_issue)

	def is_batch_check_needed(self) -> bool:
		"""An invoice without Update Stock moves no stock, so its batches were checked when they moved.
		A consolidated invoice repeats POS Invoices whose batches were checked when sold."""
		if self.flags.is_consolidated:
			return False

		is_invoice = self.doctype in ("Sales Invoice", "Purchase Invoice")
		return not is_invoice or bool(self.get("update_stock"))

	def validate_batch_is_usable(self, idx, batch_no, expiry_date, disabled):
		if disabled:
			frappe.throw(
				_("Row #{0}: The batch {1} is disabled.").format(idx, get_link_to_form("Batch", batch_no))
			)

		if expiry_date and getdate(expiry_date) < getdate(self.posting_date):
			frappe.throw(
				_("Row #{0}: The batch {1} has already expired.").format(
					idx, get_link_to_form("Batch", batch_no)
				),
				BatchExpiredError,
			)

	def validate_outward_bundle_batches(self, check_expiry=True, rows=None, qty_field="qty"):
		if self.get("is_return") or not self.get("posting_date") or self.docstatus == 2:
			return

		if rows is None:
			rows = (self.get("items") or []) + (self.get("packed_items") or [])

		row_idx_by_bundle = {
			d.serial_and_batch_bundle: d.idx
			for d in rows
			if d.get("serial_and_batch_bundle") and flt(d.get(qty_field)) > 0
		}
		if not row_idx_by_bundle:
			return

		posting_date = self.posting_date if check_expiry else None
		for row in get_unusable_outward_bundle_batches(list(row_idx_by_bundle), posting_date):
			self.validate_batch_is_usable(
				row_idx_by_bundle[row.bundle],
				row.batch_no,
				row.expiry_date if check_expiry else None,
				row.disabled,
			)

	def clean_serial_nos(self):
		from erpnext.stock.doctype.serial_no.serial_no import clean_serial_no_string

		for row in self.get("items"):
			if hasattr(row, "serial_no") and row.serial_no:
				# remove extra whitespace and store one serial no on each line
				row.serial_no = clean_serial_no_string(row.serial_no)

		for row in self.get("packed_items") or []:
			if hasattr(row, "serial_no") and row.serial_no:
				# remove extra whitespace and store one serial no on each line
				row.serial_no = clean_serial_no_string(row.serial_no)

	def make_bundle_using_old_serial_batch_fields(self, table_name=None, via_landed_cost_voucher=False):
		if self.get("_action") == "update_after_submit":
			return

		# To handle test cases
		if frappe.in_test and frappe.flags.use_serial_and_batch_fields:
			return

		if not table_name:
			table_name = "items"

		if self.doctype == "Asset Capitalization":
			table_name = "stock_items"

		parent_details = frappe._dict()
		if table_name == "packed_items":
			parent_details = self.get_parent_details_for_packed_items()

		auto_pick_outward = self.auto_picks_outward_serial_batch()
		picked_serial_nos = picked_batches = None
		if auto_pick_outward:
			picked_serial_nos = self.get_serial_nos_used_in_rows()
			picked_batches = self.get_batches_used_in_rows()

		for row in self.get(table_name):
			item_code = row.get("rm_item_code") or row.get("item_code")
			if not item_code or not self.is_serial_batch_item(item_code):
				continue

			if (
				not via_landed_cost_voucher
				and row.serial_and_batch_bundle
				and (row.serial_no or row.batch_no)
			):
				self.validate_serial_nos_and_batches_with_bundle(row)

			if not row.serial_no and not row.batch_no and not row.get("rejected_serial_no"):
				if not (auto_pick_outward and row.get("use_serial_batch_fields") and flt(row.get("qty")) > 0):
					continue

			if not row.use_serial_batch_fields and (
				row.serial_no or row.batch_no or row.get("rejected_serial_no")
			):
				row.use_serial_batch_fields = 1

			if row.use_serial_batch_fields and (
				not row.serial_and_batch_bundle and not row.get("rejected_serial_and_batch_bundle")
			):
				bundle_details = {
					"item_code": row.get("rm_item_code") or row.item_code,
					"posting_datetime": combine_datetime(self.posting_date, self.posting_time),
					"voucher_type": self.doctype,
					"voucher_no": self.name,
					"voucher_detail_no": row.name,
					"company": self.company,
					"is_rejected": 1 if row.get("rejected_warehouse") else 0,
					"use_serial_batch_fields": row.use_serial_batch_fields,
					"via_landed_cost_voucher": via_landed_cost_voucher,
					"do_not_submit": True if not via_landed_cost_voucher else False,
				}

				if self.is_internal_transfer() and row.get("from_warehouse") and not self.is_return:
					self.update_bundle_details(bundle_details, table_name, row)
					bundle_details["type_of_transaction"] = "Outward"
					bundle_details["warehouse"] = row.get("from_warehouse")
					bundle_details["qty"] = row.get("stock_qty") or row.get("qty")
					self.create_serial_batch_bundle(bundle_details, row)
					continue

				if row.get("qty") or row.get("consumed_qty") or row.get("stock_qty"):
					self.update_bundle_details(bundle_details, table_name, row, parent_details=parent_details)
					self.create_auto_picked_bundle(bundle_details, row, picked_serial_nos, picked_batches)

				if self.get_rejected_stock_qty(row):
					self.update_bundle_details(bundle_details, table_name, row, is_rejected=True)
					self.create_serial_batch_bundle(bundle_details, row)

	def get_serial_nos_used_in_rows(self):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		picked_serial_nos = defaultdict(list)
		bundle_items = {}
		for row in self.get("items") + self.get_current_packed_rows():
			item_code = row.get("rm_item_code") or row.item_code
			if row.get("serial_no"):
				picked_serial_nos[item_code].extend(get_serial_nos(row.serial_no))
			elif row.get("serial_and_batch_bundle"):
				bundle_items[row.serial_and_batch_bundle] = item_code

		if bundle_items:
			for entry in frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": ("in", list(bundle_items)), "serial_no": ("is", "set")},
				fields=["parent", "serial_no"],
			):
				picked_serial_nos[bundle_items[entry.parent]].append(entry.serial_no)

		return picked_serial_nos

	def get_batches_used_in_rows(self):
		"""Batch qty the rows already take, by (batch_no, warehouse)."""
		entries, bundles = [], []
		# the row's bundle takes the qty rounded to this precision
		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		for row in self.get("items") + self.get_current_packed_rows():
			if row.get("serial_and_batch_bundle"):
				bundles.append(row.serial_and_batch_bundle)
			elif row.get("batch_no"):
				qty = row.qty if row.doctype == "Packed Item" else row.stock_qty
				entries.append(
					frappe._dict(batch_no=row.batch_no, warehouse=row.warehouse, qty=-flt(qty, precision))
				)

		if bundles:
			entries += frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": ("in", bundles), "batch_no": ("is", "set")},
				fields=["batch_no", "warehouse", "qty"],
			)

		picked_batches = frappe._dict()
		add_picked_batches(picked_batches, entries)
		return picked_batches

	def get_current_packed_rows(self):
		"""Packed rows of the current item rows; rows of removed items stay until the packing list is rebuilt."""
		item_rows = {(row.name, row.item_code) for row in self.get("items")}
		return [
			row
			for row in self.get("packed_items") or []
			if (row.parent_detail_docname, row.parent_item) in item_rows
		]

	def create_auto_picked_bundle(self, bundle_details, row, picked_serial_nos, picked_batches):
		if picked_serial_nos is None or row.serial_no:
			self.create_serial_batch_bundle(bundle_details, row)
			return

		item_code = bundle_details["item_code"]
		bundle_details["ignore_serial_nos"] = list(picked_serial_nos[item_code])
		bundle_details["already_picked_batches"] = picked_batches
		sn_doc = self.create_serial_batch_bundle(bundle_details, row)
		if row.doctype == "Packed Item":
			from erpnext.stock.doctype.packed_item.packed_item import set_incoming_rate_from_bundle

			set_incoming_rate_from_bundle(row, sn_doc)
		entries = sn_doc.get("entries") or []
		picked_serial_nos[item_code].extend(d.serial_no for d in entries if d.serial_no)
		# a row's own batch no is already counted in picked_batches
		if not row.batch_no:
			add_picked_batches(picked_batches, entries)

	def auto_picks_outward_serial_batch(self):
		if self.doctype not in ("Delivery Note", "Sales Invoice", "POS Invoice") or self.get("is_return"):
			return False

		return bool(
			frappe.get_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward")
		)

	def get_parent_details_for_packed_items(self):
		parent_details = frappe._dict()
		for row in self.get("items"):
			parent_details[row.name] = row

		return parent_details

	def make_bundle_for_sales_purchase_return(self, table_name=None):
		if not self.get("is_return"):
			return

		if not table_name:
			table_name = "items"

		self.make_bundle_for_non_rejected_qty(table_name)

		if self.doctype in ["Purchase Invoice", "Purchase Receipt", "Subcontracting Receipt"]:
			self.make_bundle_for_rejected_qty(table_name)

	def make_bundle_for_rejected_qty(self, table_name=None):
		field, reference_ids = self.get_reference_ids(
			table_name, "rejected_qty", "rejected_serial_and_batch_bundle"
		)

		if not reference_ids:
			return

		child_doctype = self.doctype + " Item"
		available_dict = available_serial_batch_for_return(
			field, child_doctype, reference_ids, is_rejected=True
		)

		for row in self.get(table_name):
			if not self.needs_rejected_bundle(row):
				continue

			if data := available_dict.get(row.get(field)):
				qty_field = "rejected_qty"
				warehouse_field = "rejected_warehouse"
				if row.get("return_qty_from_rejected_warehouse"):
					qty_field = "stock_qty"
					warehouse_field = "warehouse"

				if not data.get("qty"):
					frappe.throw(
						_("For the {0}, no stock is available for the return in the warehouse {1}.").format(
							frappe.bold(row.item_code), row.get(warehouse_field)
						)
					)

				picked = filter_serial_batches(
					self, data, row, warehouse_field=warehouse_field, qty_field=qty_field
				)
				bundle = make_serial_batch_bundle_for_return(picked, row, self, warehouse_field, qty_field)
				remove_picked_serial_batches(data, picked, self)
				if row.get("return_qty_from_rejected_warehouse"):
					row.db_set(
						{
							"serial_and_batch_bundle": bundle,
							"batch_no": "",
							"serial_no": "",
						}
					)
				else:
					row.db_set(
						{
							"rejected_serial_and_batch_bundle": bundle,
							"batch_no": "",
							"rejected_serial_no": "",
						}
					)

	def make_bundle_for_non_rejected_qty(self, table_name):
		field, reference_ids = self.get_reference_ids(table_name)
		if not reference_ids:
			return

		reference_field = field
		child_doctype = self.doctype + " Item"
		if table_name == "packed_items":
			field = "parent_detail_docname"
			child_doctype = "Packed Item"

		available_dict = available_serial_batch_for_return(field, child_doctype, reference_ids)

		for row in self.get(table_name):
			if row.get("return_qty_from_rejected_warehouse") or not row.get("qty"):
				continue

			value = row.get(field)
			if table_name == "packed_items" and row.get("parent_detail_docname"):
				value = self.get_value_for_packed_item(row, reference_field)
				if not value:
					continue

			if data := available_dict.get(value):
				picked = filter_serial_batches(self, data, row)
				bundle = make_serial_batch_bundle_for_return(picked, row, self)
				remove_picked_serial_batches(data, picked, self)
				row.db_set(
					{
						"serial_and_batch_bundle": bundle,
						"batch_no": "",
						"serial_no": "",
					}
				)

				if self.doctype in ["Sales Invoice", "Delivery Note"]:
					row.db_set(
						"incoming_rate", frappe.db.get_value("Serial and Batch Bundle", bundle, "avg_rate")
					)

	def needs_rejected_bundle(self, row) -> bool:
		"""Return row takes rejected qty and has no bundle for it yet."""
		if row.get("return_qty_from_rejected_warehouse"):
			return not row.get("serial_and_batch_bundle")

		return bool(
			row.get("rejected_warehouse")
			and self.get_rejected_stock_qty(row)
			and not row.get("rejected_serial_and_batch_bundle")
		)

	def get_rejected_stock_qty(self, row) -> float:
		"""Rejected qty of a row in the stock UOM, rounded as its bundle holds it."""
		return flt(
			flt(row.get("rejected_qty")) * flt(row.get("conversion_factor", 1.0)),
			frappe.get_precision("Serial and Batch Entry", "qty"),
		)

	def get_value_for_packed_item(self, row, reference_field):
		parent_items = self.get("items", {"name": row.parent_detail_docname})
		if parent_items:
			return (row.item_code, parent_items[0].get(reference_field))

		return None

	def get_reference_ids(self, table_name, qty_field=None, bundle_field=None) -> tuple[str, list[str]]:
		field = {
			"Sales Invoice": "sales_invoice_item",
			"Delivery Note": "dn_detail",
			"Purchase Receipt": "purchase_receipt_item",
			"Purchase Invoice": "purchase_invoice_item",
			"POS Invoice": "pos_invoice_item",
			"Subcontracting Receipt": "subcontracting_receipt_item",
		}.get(self.doctype)

		if not bundle_field:
			bundle_field = "serial_and_batch_bundle"

		if not qty_field:
			qty_field = "qty"

		reference_ids = []

		for row in self.get(table_name):
			if not self.is_serial_batch_item(row.item_code):
				continue

			needs_bundle = (
				self.needs_rejected_bundle(row)
				if qty_field == "rejected_qty"
				else row.get("qty")
				and not row.get("return_qty_from_rejected_warehouse")
				and not row.get(bundle_field)
			)
			if row.get(field) and needs_bundle and not row.get("use_serial_batch_fields"):
				reference_ids.append(row.get(field))

			if table_name == "packed_items" and row.get("parent_detail_docname"):
				parent_rows = self.get("items", {"name": row.parent_detail_docname}) or []
				for d in parent_rows:
					if (
						d.get(field)
						and not d.get(bundle_field)
						and not self.is_legacy_packed_item(row, d.get(field))
					):
						reference_ids.append(d.get(field))

		return field, reference_ids

	def is_legacy_packed_item(self, row, source_parent_detail_docname):
		"""Packed items delivered before v15 have serial / batch fields, but no bundle to return
		against. make_bundle_using_old_serial_batch_fields handles them."""
		if not (row.serial_no or row.batch_no):
			return False

		return not frappe.db.exists(
			"Packed Item",
			{
				"parent_detail_docname": source_parent_detail_docname,
				"item_code": row.item_code,
				"serial_and_batch_bundle": ("is", "set"),
			},
		)

	@frappe.request_cache
	def is_serial_batch_item(self, item_code) -> bool:
		if not frappe.db.exists("Item", item_code):
			frappe.throw(_("Item {0} does not exist.").format(bold(item_code)))

		item_details = frappe.db.get_value("Item", item_code, ["has_serial_no", "has_batch_no"], as_dict=1)

		if item_details.has_serial_no or item_details.has_batch_no:
			return True

		return False

	def update_bundle_details(self, bundle_details, table_name, row, is_rejected=False, parent_details=None):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		# Since qty field is different for different doctypes
		qty = row.get("qty")
		warehouse = row.get("warehouse")

		if table_name == "packed_items":
			type_of_transaction = "Inward"
			if not self.is_return:
				type_of_transaction = "Outward"
		elif table_name == "supplied_items":
			qty = row.consumed_qty
			warehouse = self.supplier_warehouse
			type_of_transaction = "Outward"
			if self.is_return:
				type_of_transaction = "Inward"
		else:
			type_of_transaction = get_type_of_transaction(self, row)

		if hasattr(row, "stock_qty"):
			qty = row.stock_qty

		if self.doctype == "Stock Entry":
			qty = row.transfer_qty
			warehouse = row.s_warehouse or row.t_warehouse

		serial_nos = row.serial_no
		if is_rejected:
			serial_nos = row.get("rejected_serial_no")
			type_of_transaction = "Inward" if not self.is_return else "Outward"
			qty = self.get_rejected_stock_qty(row)
			warehouse = row.get("rejected_warehouse")

		if (
			self.is_internal_transfer()
			and self.doctype in ["Sales Invoice", "Delivery Note"]
			and self.is_return
		):
			warehouse = row.get("target_warehouse") or row.get("warehouse")
			type_of_transaction = "Outward"

		if table_name == "packed_items":
			if not warehouse:
				warehouse = parent_details[row.parent_detail_docname].warehouse
			bundle_details["voucher_detail_no"] = parent_details[row.parent_detail_docname].name

		bundle_details.update(
			{
				"qty": qty,
				"is_rejected": is_rejected,
				"type_of_transaction": type_of_transaction,
				"warehouse": warehouse,
				"batches": frappe._dict({row.batch_no: qty}) if row.batch_no else None,
				"serial_nos": get_serial_nos(serial_nos) if serial_nos else None,
				"batch_no": row.batch_no,
			}
		)

	def create_serial_batch_bundle(self, bundle_details, row):
		from erpnext.stock.serial_batch_bundle import SerialBatchCreation

		sn_doc = SerialBatchCreation(bundle_details).make_serial_and_batch_bundle()

		field = "serial_and_batch_bundle"
		if bundle_details.get("is_rejected"):
			field = "rejected_serial_and_batch_bundle"

		row.set(field, sn_doc.name)
		row.db_set({field: sn_doc.name})

		return sn_doc

	def validate_serial_nos_and_batches_with_bundle(self, row):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		throw_error = False
		if row.serial_no:
			serial_nos = frappe.get_all(
				"Serial and Batch Entry",
				fields=["serial_no"],
				filters={"parent": row.serial_and_batch_bundle},
			)
			serial_nos = sorted([cstr(d.serial_no) for d in serial_nos])
			parsed_serial_nos = get_serial_nos(row.serial_no)

			if len(serial_nos) != len(parsed_serial_nos):
				throw_error = True
			elif serial_nos != parsed_serial_nos:
				for serial_no in serial_nos:
					if serial_no not in parsed_serial_nos:
						throw_error = True
						break

		elif row.batch_no:
			batches = sorted(
				frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					pluck="batch_no",
					distinct=True,
				)
			)

			if batches != [row.batch_no]:
				throw_error = True

		if throw_error:
			frappe.throw(
				_(
					"At row {0}: Serial and Batch Bundle {1} has already created. Please remove the values from the serial no or batch no fields."
				).format(row.idx, row.serial_and_batch_bundle)
			)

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
		if frappe.get_single_value("Stock Settings", "use_serial_batch_fields"):
			for row in self.items:
				row.use_serial_batch_fields = 1

	def get_gl_entries(
		self, inventory_account_map=None, default_expense_account=None, default_cost_center=None
	):
		if not inventory_account_map:
			inventory_account_map = self.get_inventory_account_map()

		sle_map = self.get_stock_ledger_details()
		voucher_details = self.get_voucher_details(default_expense_account, default_cost_center, sle_map)

		gl_list = []
		warehouse_with_no_account = []
		precision = self.get_debit_field_precision()
		for item_row in voucher_details:
			sle_list = sle_map.get(item_row.name)
			sle_rounding_diff = 0.0
			if sle_list:
				for sle in sle_list:
					_inv_dict = self.get_inventory_account_dict(sle, inventory_account_map)

					if _inv_dict.get("account"):
						# from warehouse account

						sle_rounding_diff += flt(sle.stock_value_difference)

						self.check_expense_account(item_row)

						# expense account/ target_warehouse / source_warehouse
						if item_row.get("target_warehouse"):
							_target_wh_inv_dict = self.get_inventory_account_dict(
								item_row, inventory_account_map, warehouse_field="target_warehouse"
							)
							expense_account = _target_wh_inv_dict["account"]
						else:
							expense_account = item_row.expense_account

						gl_list.append(
							self.get_gl_dict(
								{
									"account": _inv_dict["account"],
									"against": expense_account,
									"cost_center": item_row.cost_center,
									"project": sle.get("project") or item_row.project or self.get("project"),
									"remarks": self.get("remarks") or _("Accounting Entry for Stock"),
									"debit": flt(sle.stock_value_difference, precision),
									"is_opening": item_row.get("is_opening")
									or self.get("is_opening")
									or "No",
								},
								_inv_dict["account_currency"],
								item=item_row,
							)
						)

						gl_list.append(
							self.get_gl_dict(
								{
									"account": expense_account,
									"against": _inv_dict["account"],
									"cost_center": item_row.cost_center,
									"remarks": self.get("remarks") or _("Accounting Entry for Stock"),
									"debit": -1 * flt(sle.stock_value_difference, precision),
									"project": sle.get("project")
									or item_row.get("project")
									or self.get("project"),
									"is_opening": item_row.get("is_opening")
									or self.get("is_opening")
									or "No",
								},
								item=item_row,
							)
						)
					elif sle.warehouse not in warehouse_with_no_account:
						warehouse_with_no_account.append(sle.warehouse)

			if abs(sle_rounding_diff) > (1.0 / (10**precision)) and self.is_internal_transfer():
				warehouse_asset_account = ""
				if self.get("is_internal_customer"):
					_inv_dict = self.get_inventory_account_dict(
						item_row, inventory_account_map, warehouse_field="target_warehouse"
					)

					warehouse_asset_account = _inv_dict.get("account") if _inv_dict else None
				elif self.get("is_internal_supplier"):
					_inv_dict = self.get_inventory_account_dict(item_row, inventory_account_map)

					warehouse_asset_account = _inv_dict.get("account") if _inv_dict else None

				expense_account = frappe.get_cached_value("Company", self.company, "default_expense_account")
				if not expense_account:
					frappe.throw(
						_(
							"Please set default cost of goods sold account in company {0} for booking rounding gain and loss during stock transfer"
						).format(frappe.bold(self.company))
					)

				gl_list.append(
					self.get_gl_dict(
						{
							"account": expense_account,
							"against": warehouse_asset_account,
							"cost_center": item_row.cost_center,
							"project": item_row.project or self.get("project"),
							"remarks": _("Rounding gain/loss Entry for Stock Transfer"),
							"debit": sle_rounding_diff,
							"is_opening": item_row.get("is_opening") or self.get("is_opening") or "No",
						},
						_inv_dict["account_currency"],
						item=item_row,
					)
				)

				gl_list.append(
					self.get_gl_dict(
						{
							"account": warehouse_asset_account,
							"against": expense_account,
							"cost_center": item_row.cost_center,
							"remarks": _("Rounding gain/loss Entry for Stock Transfer"),
							"credit": sle_rounding_diff,
							"project": item_row.get("project") or self.get("project"),
							"is_opening": item_row.get("is_opening") or self.get("is_opening") or "No",
						},
						item=item_row,
					)
				)

		if warehouse_with_no_account:
			for wh in warehouse_with_no_account:
				if frappe.get_cached_value("Warehouse", wh, "company"):
					frappe.throw(
						_(
							"Warehouse {0} is not linked to any account, please mention the account in the warehouse record or set default inventory account in company {1}."
						).format(wh, self.company)
					)

		if self.book_expenses_added_to_stock:
			self.append_expenses_added_to_stock_entries(gl_list, voucher_details, sle_map)

		return process_gl_map(
			gl_list, precision=precision, from_repost=frappe.flags.through_repost_item_valuation
		)

	def book_stock_expense_enabled(self):
		if not hasattr(self, "_book_stock_expense_enabled"):
			self._book_stock_expense_enabled = cint(
				frappe.db.get_single_value("Accounts Settings", "book_stock_expense_gl_entries")
			)

		return self._book_stock_expense_enabled

	def append_expenses_added_to_stock_entries(self, gl_list, voucher_details, sle_map):
		if not self.book_stock_expense_enabled():
			return

		precision = self.get_debit_field_precision()

		for item_row in voucher_details:
			# opening stock was not bought in this period, so it adds no expense to stock
			if (item_row.get("is_opening") or self.get("is_opening")) == "Yes":
				continue

			sle_list = sle_map.get(item_row.name)
			if not sle_list:
				continue

			amount = flt(sum(flt(sle.stock_value_difference) for sle in sle_list), precision)
			if not amount:
				continue

			item_code = item_row.get("item_code") or sle_list[0].item_code
			self.append_expenses_added_to_stock_pair(gl_list, item_code, amount, item_row)

	def append_expenses_added_to_stock_pair(self, gl_list, item_code, amount, item_row):
		# A service item holds no stock value, so there is nothing to book against it - and it must
		# not make the expense accounts mandatory either. A zero pair would be rejected by GL Entry
		# anyway, which needs a debit or a credit on every row.
		if not amount or not frappe.get_cached_value("Item", item_code, "is_stock_item"):
			return

		fields = ("expenses_added_to_stock_account", "expenses_added_to_stock_contra_account")
		details = get_expenses_added_to_stock_accounts(item_code, self.company)

		for field in fields:
			if not details.get(field):
				frappe.throw(
					_("Please set {0} in Company {1} or in the Item Defaults of Item {2}").format(
						frappe.bold(_(frappe.unscrub(field))), self.company, item_code
					)
				)

		cost_center = item_row.get("cost_center") or frappe.get_cached_value(
			"Company", self.company, "cost_center"
		)
		remarks = _("Expenses Added To Stock for Item {0}").format(item_code)
		common_args = {
			"cost_center": cost_center,
			"project": item_row.get("project") or self.get("project"),
			"remarks": remarks,
		}

		gl_list.append(
			self.get_gl_dict(
				{
					"account": details.expenses_added_to_stock_account,
					"against": details.expenses_added_to_stock_contra_account,
					"debit": amount,
					**common_args,
				},
				item=item_row,
			)
		)
		gl_list.append(
			self.get_gl_dict(
				{
					"account": details.expenses_added_to_stock_contra_account,
					"against": details.expenses_added_to_stock_account,
					"debit": -1 * amount,
					**common_args,
				},
				item=item_row,
			)
		)

	def get_debit_field_precision(self):
		if not frappe.flags.debit_field_precision:
			frappe.flags.debit_field_precision = frappe.get_precision("GL Entry", "debit_in_account_currency")

		return frappe.flags.debit_field_precision

	def get_voucher_details(self, default_expense_account, default_cost_center, sle_map):
		if self.doctype == "Stock Reconciliation":
			reconciliation_purpose = frappe.db.get_value(self.doctype, self.name, "purpose")
			is_opening = "Yes" if reconciliation_purpose == "Opening Stock" else "No"
			details = []
			for voucher_detail_no in sle_map:
				details.append(
					frappe._dict(
						{
							"name": voucher_detail_no,
							"expense_account": default_expense_account,
							"cost_center": default_cost_center,
							"is_opening": is_opening,
						}
					)
				)
			return details
		else:
			details = self.get("items")

			if default_expense_account or default_cost_center:
				for d in details:
					if default_expense_account and not d.get("expense_account"):
						d.expense_account = default_expense_account
					if default_cost_center and not d.get("cost_center"):
						d.cost_center = default_cost_center

			return details

	def get_items_and_warehouses(self) -> tuple[list[str], list[str]]:
		"""Get list of items and warehouses affected by a transaction"""

		if not (hasattr(self, "items") or hasattr(self, "packed_items")):
			return [], []

		item_rows = (self.get("items") or []) + (self.get("packed_items") or [])

		items = {d.item_code for d in item_rows if d.item_code}

		warehouses = set()
		for d in item_rows:
			if d.get("warehouse"):
				warehouses.add(d.warehouse)

			if self.doctype == "Stock Entry":
				if d.get("s_warehouse"):
					warehouses.add(d.s_warehouse)
				if d.get("t_warehouse"):
					warehouses.add(d.t_warehouse)

		return list(items), list(warehouses)

	def get_stock_ledger_details(self):
		stock_ledger = {}

		table = frappe.qb.DocType("Stock Ledger Entry")

		stock_ledger_entries = (
			frappe.qb.from_(table)
			.select(
				table.name,
				table.warehouse,
				table.stock_value_difference,
				table.valuation_rate,
				table.voucher_detail_no,
				table.item_code,
				table.posting_date,
				table.posting_time,
				table.actual_qty,
				table.qty_after_transaction,
				table.project,
			)
			.where(
				(table.voucher_type == self.doctype)
				& (table.voucher_no == self.name)
				& (table.is_cancelled == 0)
			)
		).run(as_dict=True)

		for sle in stock_ledger_entries:
			stock_ledger.setdefault(sle.voucher_detail_no, []).append(sle)

		return stock_ledger

	def check_expense_account(self, item):
		if not item.get("expense_account"):
			msg = _("Please set an Expense Account in the Items table")
			frappe.throw(
				_("Row #{0}: Expense Account not set for the Item {1}. {2}").format(
					item.idx, frappe.bold(item.item_code), msg
				),
				title=_("Expense Account Missing"),
			)

		else:
			is_expense_account = (
				frappe.get_cached_value("Account", item.get("expense_account"), "report_type")
				== "Profit and Loss"
			)
			if (
				self.doctype
				not in (
					"Purchase Receipt",
					"Purchase Invoice",
					"Stock Reconciliation",
					"Stock Entry",
					"Subcontracting Receipt",
				)
				and not is_expense_account
			):
				frappe.throw(
					_("Expense / Difference account ({0}) must be a 'Profit or Loss' account").format(
						item.get("expense_account")
					)
				)
			if is_expense_account and not item.get("cost_center"):
				frappe.throw(
					_("{0} {1}: Cost Center is mandatory for Item {2}").format(
						_(self.doctype), self.name, item.get("item_code")
					)
				)

	def delete_auto_created_batches(self):
		for table_name in ["items", "packed_items", "supplied_items"]:
			if not self.get(table_name):
				continue

			for row in self.get(table_name):
				update_values = {}
				if row.get("batch_no"):
					update_values["batch_no"] = None

				if row.get("serial_and_batch_bundle"):
					update_values["serial_and_batch_bundle"] = None
					frappe.db.set_value(
						"Serial and Batch Bundle", row.serial_and_batch_bundle, {"is_cancelled": 1}
					)

					frappe.db.set_value(
						"Serial and Batch Entry", {"parent": row.serial_and_batch_bundle}, {"is_cancelled": 1}
					)

				if update_values:
					row.db_set(update_values)

				if table_name == "items" and row.get("rejected_serial_and_batch_bundle"):
					frappe.db.set_value(
						"Serial and Batch Bundle", row.rejected_serial_and_batch_bundle, {"is_cancelled": 1}
					)

					frappe.db.set_value(
						"Serial and Batch Entry",
						{"parent": row.rejected_serial_and_batch_bundle},
						{"is_cancelled": 1},
					)

					row.db_set("rejected_serial_and_batch_bundle", None)

				if row.get("current_serial_and_batch_bundle"):
					row.db_set("current_serial_and_batch_bundle", None)

	def set_serial_and_batch_bundle(self, table_name=None, ignore_validate=False):
		if not table_name:
			table_name = "items"

		QTY_FIELD = {
			"serial_and_batch_bundle": "qty",
			"current_serial_and_batch_bundle": "current_qty",
			"rejected_serial_and_batch_bundle": "rejected_qty",
		}

		for row in self.get(table_name):
			for field in QTY_FIELD.keys():
				if row.get(field):
					frappe.get_doc("Serial and Batch Bundle", row.get(field)).set_serial_and_batch_values(
						self, row, qty_field=QTY_FIELD[field]
					)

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
		return make_bundle_for_material_transfer(
			is_new=self.is_new(),
			docstatus=self.docstatus,
			voucher_type=self.doctype,
			voucher_no=self.name,
			company=self.company,
			serial_and_batch_bundle=serial_and_batch_bundle,
			warehouse=warehouse,
			type_of_transaction=type_of_transaction,
			do_not_submit=do_not_submit,
			qty=qty,
			include_bundle=include_bundle,
			exclude_serial_nos=exclude_serial_nos,
			total_qty=total_qty,
			exclude_batch_qty=exclude_batch_qty,
			from_last_entry=from_last_entry,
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
		sl_dict = frappe._dict(
			{
				"item_code": d.get("item_code", None),
				"warehouse": d.get("warehouse", None),
				"serial_and_batch_bundle": d.get("serial_and_batch_bundle"),
				"posting_date": self.posting_date,
				"posting_time": self.posting_time,
				"fiscal_year": get_fiscal_year(self.posting_date, company=self.company)[0],
				"voucher_type": self.doctype,
				"voucher_no": self.name,
				"voucher_detail_no": d.name,
				"actual_qty": (self.docstatus == 1 and 1 or -1) * flt(d.get("stock_qty")),
				"stock_uom": frappe.get_cached_value(
					"Item", args.get("item_code") or d.get("item_code"), "stock_uom"
				),
				"incoming_rate": 0,
				"company": self.company,
				"project": d.get("project") or self.get("project"),
				"is_cancelled": 1 if self.docstatus == 2 else 0,
			}
		)

		sl_dict.update(args)
		self.update_inventory_dimensions(d, sl_dict)

		if self.docstatus == 2:
			from erpnext.deprecation_dumpster import deprecation_warning

			deprecation_warning("unknown", "v16", "No instructions.")
			# To handle denormalized serial no records, will br deprecated in v16
			for field in ["serial_no", "batch_no"]:
				if d.get(field):
					sl_dict[field] = d.get(field)

		return sl_dict

	def set_landed_cost_voucher_amount(self):
		landed_costs = self.get_landed_cost_by_receipt_row()
		for d in self.get("items"):
			amount, cost_center = landed_costs.get(d.name, (0.0, None))
			d.landed_cost_voucher_amount = amount
			if not d.cost_center and cost_center:
				d.db_set("cost_center", cost_center)

	def get_landed_cost_by_receipt_row(self):
		lcv_item = frappe.qb.DocType("Landed Cost Item")
		receipt_row = (
			lcv_item.stock_entry_item if self.doctype == "Stock Entry" else lcv_item.purchase_receipt_item
		)

		rows = (
			frappe.qb.from_(lcv_item)
			.select(receipt_row, Sum(lcv_item.applicable_charges), Max(lcv_item.cost_center))
			.where((lcv_item.docstatus == 1) & (lcv_item.receipt_document == self.name))
			.groupby(receipt_row)
		).run(as_list=True)

		return {row: (amount, cost_center) for row, amount, cost_center in rows}

	def has_landed_cost_amount(self):
		for row in self.items:
			if row.get("landed_cost_voucher_amount"):
				return True

		return False

	def get_item_account_wise_lcv_entries(self):
		if not self.has_landed_cost_amount():
			return

		landed_cost_vouchers = frappe.get_all(
			"Landed Cost Purchase Receipt",
			fields=["parent"],
			filters={"receipt_document": self.name, "docstatus": 1},
		)

		if not landed_cost_vouchers:
			return

		from erpnext.stock.doctype.landed_cost_voucher.landed_cost_voucher import (
			get_lcv_dimension_fields,
			get_row_dimensions,
		)

		item_account_wise_cost = {}
		dimension_fields = get_lcv_dimension_fields()

		row_fieldname = "purchase_receipt_item"
		if self.doctype == "Stock Entry":
			row_fieldname = "stock_entry_item"

		for lcv in landed_cost_vouchers:
			landed_cost_voucher_doc = frappe.get_doc("Landed Cost Voucher", lcv.parent)

			based_on_field = "applicable_charges"
			# Use amount field for total item cost for manually cost distributed LCVs
			if landed_cost_voucher_doc.distribute_charges_based_on != "Distribute Manually":
				based_on_field = frappe.scrub(landed_cost_voucher_doc.distribute_charges_based_on)

			total_item_cost = 0

			if based_on_field:
				for item in landed_cost_voucher_doc.items:
					total_item_cost += item.get(based_on_field)

			for item in landed_cost_voucher_doc.items:
				if item.receipt_document == self.name:
					charges = item_account_wise_cost.setdefault((item.item_code, item.get(row_fieldname)), {})

					for account in landed_cost_voucher_doc.taxes:
						exchange_rate = account.exchange_rate or 1
						dimensions = get_row_dimensions(account, item, dimension_fields)
						group_key = (
							account.expense_account,
							tuple(dimensions.get(field) for field in dimension_fields),
						)

						item_row = charges.get(group_key)
						if item_row is None:
							item_row = charges[group_key] = frappe._dict(
								expense_account=account.expense_account,
								amount=0.0,
								base_amount=0.0,
								dimensions=dimensions,
							)

						if total_item_cost > 0:
							item_row.amount += account.amount * item.get(based_on_field) / total_item_cost

							item_row.base_amount += (
								account.base_amount * item.get(based_on_field) / total_item_cost
							)
						else:
							item_row.amount += item.applicable_charges / exchange_rate
							item_row.base_amount += item.applicable_charges

		return {key: list(charges.values()) for key, charges in item_account_wise_cost.items()}

	def validate_inventory_dimension_mandatory(self):
		# Done here instead of field-level `reqd`, to skip service rows and never block a cancel.
		# An invoice without Update Stock moves no stock, so dimensions do not apply to it.
		if self.docstatus >= 2 or (
			self.doctype in ("Sales Invoice", "Purchase Invoice") and not self.update_stock
		):
			return

		for table_field in ["items", "packed_items", "supplied_items"]:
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

	def update_inventory_dimensions(self, row, sl_dict) -> None:
		# To handle delivery note and sales invoice
		if row.get("item_row"):
			row = row.get("item_row")

		dimensions = get_evaluated_inventory_dimension(row, sl_dict, parent_doc=self)
		for dimension in dimensions:
			if not dimension:
				continue

			if (
				self.doctype in ["Purchase Invoice", "Purchase Receipt"]
				and row.get("rejected_warehouse")
				and sl_dict.get("warehouse") == row.get("rejected_warehouse")
			):
				fieldname = f"rejected_{dimension.source_fieldname}"
				sl_dict[dimension.target_fieldname] = row.get(fieldname)
				continue

			if self.doctype in [
				"Purchase Invoice",
				"Purchase Receipt",
				"Sales Invoice",
				"Delivery Note",
				"Stock Entry",
			]:
				if (
					(
						sl_dict.actual_qty > 0
						and not self.get("is_return")
						or sl_dict.actual_qty < 0
						and self.get("is_return")
					)
					and self.doctype in ["Purchase Invoice", "Purchase Receipt", "Stock Entry"]
				) or (
					(
						sl_dict.actual_qty < 0
						and not self.get("is_return")
						or sl_dict.actual_qty > 0
						and self.get("is_return")
					)
					and self.doctype in ["Sales Invoice", "Delivery Note", "Stock Entry"]
				):
					if self.doctype == "Stock Entry":
						if row.get("t_warehouse") == sl_dict.warehouse and sl_dict.get("actual_qty") > 0:
							fieldname = f"to_{dimension.source_fieldname}"
							if dimension.source_fieldname.startswith("to_"):
								fieldname = f"{dimension.source_fieldname}"

							sl_dict[dimension.target_fieldname] = row.get(fieldname)
							continue

					sl_dict[dimension.target_fieldname] = row.get(dimension.source_fieldname)
				else:
					fieldname_start_with = "to"
					if self.doctype in ["Purchase Invoice", "Purchase Receipt"]:
						fieldname_start_with = "from"

					fieldname = f"{fieldname_start_with}_{dimension.source_fieldname}"
					sl_dict[dimension.target_fieldname] = row.get(fieldname)

					if not sl_dict.get(dimension.target_fieldname):
						sl_dict[dimension.target_fieldname] = row.get(dimension.source_fieldname)

			elif row.get(dimension.source_fieldname):
				sl_dict[dimension.target_fieldname] = row.get(dimension.source_fieldname)

			if not sl_dict.get(dimension.target_fieldname) and dimension.fetch_from_parent:
				sl_dict[dimension.target_fieldname] = self.get(dimension.fetch_from_parent)

				# Get value based on doctype name
				if not sl_dict.get(dimension.target_fieldname):
					fieldname = next(
						(
							field.fieldname
							for field in frappe.get_meta(self.doctype).fields
							if field.options == dimension.fetch_from_parent
						),
						None,
					)

					if fieldname and self.get(fieldname):
						sl_dict[dimension.target_fieldname] = self.get(fieldname)

				if sl_dict[dimension.target_fieldname] and self.docstatus == 1:
					row.db_set(dimension.source_fieldname, sl_dict[dimension.target_fieldname])

	def make_sl_entries(self, sl_entries, allow_negative_stock=False, via_landed_cost_voucher=False):
		from erpnext.stock.serial_batch_bundle import update_batch_qty
		from erpnext.stock.stock_ledger import make_sl_entries

		make_sl_entries(sl_entries, allow_negative_stock, via_landed_cost_voucher)
		update_batch_qty(
			self.doctype, self.name, self.docstatus, via_landed_cost_voucher=via_landed_cost_voucher
		)

		self.validate_reserved_batches()

	def validate_reserved_batches(self):
		from erpnext.stock.utils import get_combine_datetime

		if not frappe.db.get_single_value("Stock Settings", "enable_stock_reservation"):
			return

		if self.doctype not in [
			"Delivery Note",
			"Sales Invoice",
			"Stock Entry",
			"Stock Reconciliation",
			"Purchase Receipt",
			"Purchase Invoice",
		]:
			return

		outward_rows = self.get_outward_batch_rows()
		if not outward_rows:
			return

		own_vouchers = self.get_own_vouchers(outward_rows)

		outstanding_qty = defaultdict(float)
		reservations = defaultdict(list)
		for row in self.get_reserved_batches([batch_no for batch_no, warehouse in outward_rows]):
			key = (row.batch_no, row.warehouse)
			if key not in outward_rows or row.voucher_no in own_vouchers[key]:
				continue

			outstanding = flt(row.qty) - flt(row.delivered_qty)
			outstanding_qty[key] += outstanding
			if outstanding > 0:
				reservations[key].append(row)

		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		# Reservations are current, so check from now, or from the voucher's time if it is later.
		from_datetime = max(get_combine_datetime(self.posting_date, self.posting_time), now_datetime())
		for (batch_no, warehouse), reserved_qty in outstanding_qty.items():
			if flt(reserved_qty, precision) <= 0:
				continue

			batch_qty = get_lowest_batch_qty_after(batch_no, warehouse, from_datetime)

			if flt(batch_qty, precision) >= flt(reserved_qty, precision):
				continue

			vouchers = ", ".join(
				f"{frappe.bold(voucher_type)} {frappe.bold(voucher_no)}"
				for voucher_type, voucher_no in dict.fromkeys(
					(row.voucher_type, row.voucher_no) for row in reservations[(batch_no, warehouse)]
				)
			)
			frappe.throw(
				_(
					"The batch {0} is reserved for {1} in the warehouse {2} and the remaining quantity is not enough to cover the reservations. So, cannot proceed with the {3} {4}."
				).format(
					frappe.bold(batch_no),
					vouchers,
					frappe.bold(warehouse),
					frappe.bold(self.doctype),
					frappe.bold(self.name),
				),
				title=_("Reserved Batch Conflict"),
			)

	def get_own_vouchers(self, outward_rows):
		"""Per (batch, warehouse) pair, the orders every row taking it belongs to: their reservations are the voucher's own."""
		reference_fields = {
			"Sales Invoice": ["sales_order"],
			"Delivery Note": ["against_sales_order"],
			"Stock Entry": ["work_order", "subcontracting_inward_order"],
		}.get(self.doctype, [])

		if self.doctype == "Stock Entry":
			doc_vouchers = {self.get(field) for field in reference_fields if self.get(field)}
			return dict.fromkeys(outward_rows, doc_vouchers)

		row_vouchers = {
			item.name: {item.get(field) for field in reference_fields if item.get(field)}
			for item in self.items
		}
		for packed_item in self.get("packed_items") or []:
			row_vouchers[packed_item.name] = row_vouchers.get(packed_item.parent_detail_docname, set())

		return {
			key: set.intersection(*(row_vouchers.get(row_name, set()) for row_name in row_names))
			for key, row_names in outward_rows.items()
		}

	def get_outward_batch_rows(self):
		"""Rows taking each (batch, warehouse) pair the voucher reduces, net of its inward entries."""
		# Through the bundle: Serial and Batch Entry has no index on voucher_no.
		bundle = frappe.qb.DocType("Serial and Batch Bundle")
		entry = frappe.qb.DocType("Serial and Batch Entry")

		entries = (
			frappe.qb.from_(bundle)
			.join(entry)
			.on((entry.parent == bundle.name) & (entry.parenttype == "Serial and Batch Bundle"))
			.select(entry.batch_no, entry.warehouse, bundle.voucher_detail_no, Sum(entry.qty).as_("qty"))
			.where(
				(bundle.voucher_type == self.doctype)
				& (bundle.voucher_no == self.name)
				& (bundle.docstatus == 1)
				& (entry.batch_no != "")
			)
			.groupby(entry.batch_no, entry.warehouse, bundle.voucher_detail_no)
		).run(as_dict=True)

		net_qty = defaultdict(float)
		outward_rows = defaultdict(set)
		for row in entries:
			key = (row.batch_no, row.warehouse)
			net_qty[key] += flt(row.qty)
			if flt(row.qty) < 0:
				outward_rows[key].add(row.voucher_detail_no)

		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		return {key: outward_rows[key] for key, qty in net_qty.items() if flt(qty, precision) < 0}

	def get_reserved_batches(self, batches):
		doctype = frappe.qb.DocType("Stock Reservation Entry")
		child_doc = frappe.qb.DocType("Serial and Batch Entry")

		return (
			frappe.qb.from_(doctype)
			.join(child_doc)
			.on(doctype.name == child_doc.parent)
			.select(
				child_doc.batch_no,
				child_doc.qty,
				child_doc.delivered_qty,
				doctype.voucher_type,
				doctype.voucher_no,
				doctype.warehouse,
			)
			.where((doctype.docstatus == 1) & (child_doc.batch_no.isin(batches)))
		).run(as_dict=True)

	def make_gl_entries_on_cancel(self, from_repost=False):
		if not from_repost:
			cancel_exchange_gain_loss_journal(frappe._dict(doctype=self.doctype, name=self.name))
		if frappe.db.sql(
			"""select name from `tabGL Entry` where voucher_type=%s
			and voucher_no=%s""",
			(self.doctype, self.name),
		):
			self.make_gl_entries()

	def get_serialized_items(self):
		serialized_items = []
		item_codes = list(set(d.item_code for d in self.get("items")))
		if item_codes:
			serialized_items = frappe.db.sql_list(
				"""select name from `tabItem`
				where has_serial_no=1 and name in ({})""".format(", ".join(["%s"] * len(item_codes))),
				tuple(item_codes),
			)

		return serialized_items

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
		target_ref_field = "amount"
		billing_percentage = None
		if self.doctype == "Delivery Note":
			total_amount = total_returned = 0
			for item in self.items:
				total_amount += flt(item.amount)
				# returned_qty is in stock UOM; bring it to the row's UOM
				returned_qty = flt(
					flt(item.returned_qty) / (flt(item.conversion_factor) or 1), item.precision("qty")
				)
				total_returned += returned_qty * flt(item.rate)

			if total_returned < total_amount:
				target_ref_field = {
					"SUB": ["amount", {"MUL": [{"DIV": ["returned_qty", "conversion_factor"]}, "rate"]}],
					"as": "ref_amount",
				}

			# A return deducted on the original's invoice counts as credited.
			if self.is_return and self.return_against:
				from erpnext.stock.doctype.delivery_note.delivery_note import get_return_billing_percentage

				billing_percentage = get_return_billing_percentage(self, settled_return_qty)

		self._update_percent_field(
			{
				"target_dt": self.doctype + " Item",
				"target_parent_dt": self.doctype,
				"target_parent_field": "per_billed",
				"target_ref_field": target_ref_field,
				"target_field": "billed_amt",
				"name": self.name,
				"billing_percentage": billing_percentage,
			},
			update_modified,
			target=self if reuse_doc else None,
		)

	def validate_inspection(self):
		"""Checks if quality inspection is set/ is valid for Items that require inspection."""
		inspection_fieldname_map = {
			"Purchase Receipt": "inspection_required_before_purchase",
			"Purchase Invoice": "inspection_required_before_purchase",
			"Subcontracting Receipt": "inspection_required_before_purchase",
			"Sales Invoice": "inspection_required_before_delivery",
			"Delivery Note": "inspection_required_before_delivery",
		}
		inspection_required_fieldname = inspection_fieldname_map.get(self.doctype)

		# return if inspection is not required on document level
		if (
			(not inspection_required_fieldname and self.doctype != "Stock Entry")
			or (self.doctype == "Stock Entry" and not self.inspection_required)
			or (self.doctype in ["Sales Invoice", "Purchase Invoice"] and not self.update_stock)
		):
			return

		from erpnext.stock.doctype.quality_inspection.quality_inspection import validate_qi_reference

		for row in self.get("items"):
			validate_qi_reference(self, row)
			qi_required = False
			if inspection_required_fieldname and frappe.get_cached_value(
				"Item", row.item_code, inspection_required_fieldname
			):
				qi_required = True
			elif self.doctype == "Stock Entry":
				qi_required = stock_entry_row_requires_inspection(self.purpose, row)

			if is_inspection_exempt_secondary_row(self, row):
				continue

			if qi_required:  # validate row only if inspection is required on item level
				if self.doctype in [
					"Purchase Receipt",
					"Purchase Invoice",
					"Sales Invoice",
					"Delivery Note",
					"Subcontracting Receipt",
				] and frappe.get_single_value(
					"Stock Settings", "allow_to_make_quality_inspection_after_purchase_or_delivery"
				):
					continue

				self.validate_qi_presence(row)
				if self.docstatus == 1:
					self.validate_qi_submission(row)
					self.validate_qi_rejection(row)

	def validate_qi_presence(self, row):
		"""Check if QI is present on row level. Warn on save and stop on submit if missing."""
		if not row.quality_inspection:
			msg = _("Row #{0}: Quality Inspection is required for Item {1}").format(
				row.idx, frappe.bold(row.item_code)
			)
			if self.docstatus == 1:
				frappe.throw(msg, title=_("Inspection Required"), exc=QualityInspectionRequiredError)
			else:
				frappe.msgprint(msg, title=_("Inspection Required"), indicator="blue")

	def validate_qi_submission(self, row):
		"""Check if QI is submitted on row level, during submission"""
		action = frappe.get_single_value("Stock Settings", "action_if_quality_inspection_is_not_submitted")
		qa_docstatus = frappe.db.get_value("Quality Inspection", row.quality_inspection, "docstatus")

		if qa_docstatus != 1:
			link = frappe.utils.get_link_to_form("Quality Inspection", row.quality_inspection)
			msg = _("Row #{0}: Quality Inspection {1} is not submitted for the item: {2}").format(
				row.idx, link, row.item_code
			)
			if action == "Stop":
				frappe.throw(msg, title=_("Inspection Submission"), exc=QualityInspectionNotSubmittedError)
			else:
				frappe.msgprint(msg, alert=True, indicator="orange")

	def validate_qi_rejection(self, row):
		"""Check if QI is rejected on row level, during submission"""
		action = frappe.get_single_value("Stock Settings", "action_if_quality_inspection_is_rejected")
		qa_status = frappe.db.get_value("Quality Inspection", row.quality_inspection, "status")

		if qa_status != "Accepted":
			link = frappe.utils.get_link_to_form("Quality Inspection", row.quality_inspection)
			msg = _("Row #{0}: Quality Inspection {1} was rejected for item {2}").format(
				row.idx, link, row.item_code
			)
			if action == "Stop":
				frappe.throw(msg, title=_("Inspection Rejected"), exc=QualityInspectionRejectedError)
			else:
				frappe.msgprint(msg, alert=True, indicator="orange")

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

	def validate_internal_transfer(self):
		if self.doctype in ("Sales Invoice", "Delivery Note", "Purchase Invoice", "Purchase Receipt"):
			if self.is_internal_transfer():
				self.validate_in_transit_warehouses()
				self.validate_multi_currency()
				self.validate_packed_items()
				self.validate_internal_transfer_posting_datetime()

				if self.get("is_internal_supplier") and self.docstatus == 1 and not self.get("is_return"):
					self.validate_internal_transfer_qty()
			else:
				self.validate_internal_transfer_warehouse()

	def validate_internal_transfer_warehouse(self):
		for row in self.items:
			if row.get("target_warehouse"):
				row.target_warehouse = None

			if row.get("from_warehouse"):
				row.from_warehouse = None

	def validate_in_transit_warehouses(self):
		# a draft saved with ignore_mandatory (e.g. mapped from a Pick List) gets its warehouses before submit
		if self.docstatus == 0 and self.flags.ignore_mandatory:
			return

		if (self.doctype == "Sales Invoice" and self.get("update_stock")) or self.doctype == "Delivery Note":
			for item in self.get("items"):
				if not item.target_warehouse:
					frappe.throw(
						_("Row {0}: Target Warehouse is mandatory for internal transfers").format(item.idx)
					)

		if (
			self.doctype == "Purchase Invoice" and self.get("update_stock")
		) or self.doctype == "Purchase Receipt":
			for item in self.get("items"):
				if not item.from_warehouse:
					frappe.throw(
						_("Row {0}: From Warehouse is mandatory for internal transfers").format(item.idx)
					)

	def validate_multi_currency(self):
		if self.currency != self.company_currency:
			frappe.throw(_("Internal transfers can only be done in company's default currency"))

	def validate_packed_items(self):
		if self.doctype == "Sales Invoice" and self.get("packed_items"):
			frappe.throw(_("Packed Items cannot be transferred internally"))

	def validate_internal_transfer_posting_datetime(self):
		"""The receipt takes the cost of the delivery, so it cannot be posted before the delivery."""
		from erpnext.stock.utils import get_combine_datetime

		if self.get("is_return") or not self.is_stock_receipt():
			return

		source_doctype, reference_field = {
			"Purchase Receipt": ("Delivery Note", "inter_company_reference"),
			"Purchase Invoice": ("Sales Invoice", "inter_company_invoice_reference"),
		}[self.doctype]
		source_name = self.get(reference_field)
		if not source_name:
			return

		source_datetime = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": source_doctype, "voucher_no": source_name, "is_cancelled": 0},
			"posting_datetime",
		)
		posting_datetime = get_combine_datetime(self.posting_date, self.posting_time)
		if not source_datetime or posting_datetime >= get_datetime(source_datetime):
			return

		frappe.throw(
			_("Posting Date and Time {0} cannot be before {1}, when {2} {3} sent this material.").format(
				bold(format_datetime(posting_datetime)),
				bold(format_datetime(source_datetime)),
				source_doctype,
				get_link_to_form(source_doctype, source_name),
			),
			title=_("Invalid Posting Date and Time"),
		)

	def validate_internal_transfer_qty(self):
		if self.doctype not in ["Purchase Invoice", "Purchase Receipt"]:
			return

		self.__inter_company_reference = self.get_inter_company_reference()

		item_wise_transfer_qty = self.get_item_wise_inter_transfer_qty()
		if not item_wise_transfer_qty:
			return

		item_wise_received_qty = self.get_item_wise_inter_received_qty()
		precision = frappe.get_precision(self.doctype + " Item", "qty")

		over_receipt_allowance = frappe.get_single_value("Stock Settings", "over_delivery_receipt_allowance")

		parent_doctype = {
			"Purchase Receipt": "Delivery Note",
			"Purchase Invoice": "Sales Invoice",
		}.get(self.doctype)

		for key, transferred_qty in item_wise_transfer_qty.items():
			recevied_qty = flt(item_wise_received_qty.get(key), precision)
			if over_receipt_allowance:
				transferred_qty = transferred_qty + flt(
					transferred_qty * over_receipt_allowance / 100, precision
				)

			if recevied_qty > flt(transferred_qty, precision):
				from erpnext.controllers.status_updater import OverAllowanceError

				frappe.throw(
					_("For Item {0} cannot be received more than {1} qty against the {2} {3}").format(
						bold(key[1]),
						bold(flt(transferred_qty, precision)),
						bold(parent_doctype),
						get_link_to_form(parent_doctype, self.__inter_company_reference),
					),
					OverAllowanceError,
				)

	def get_inter_company_reference(self):
		if self.doctype == "Purchase Receipt":
			return self.get("inter_company_reference")

		if self.get("is_return"):
			return frappe.db.get_value(
				"Purchase Invoice", self.return_against, "inter_company_invoice_reference"
			)

		return self.get("inter_company_invoice_reference")

	def get_item_wise_inter_transfer_qty(self):
		parent_doctype = {
			"Purchase Receipt": "Delivery Note",
			"Purchase Invoice": "Sales Invoice",
		}.get(self.doctype)

		child_doctype = parent_doctype + " Item"

		parent_tab = frappe.qb.DocType(parent_doctype)
		child_tab = frappe.qb.DocType(child_doctype)

		query = (
			frappe.qb.from_(parent_doctype)
			.inner_join(child_tab)
			.on(child_tab.parent == parent_tab.name)
			.select(
				child_tab.name,
				child_tab.item_code,
				child_tab.qty,
			)
			.where((parent_tab.name == self.__inter_company_reference) & (parent_tab.docstatus == 1))
		)
		if parent_doctype == "Delivery Note":
			query = query.select(child_tab.returned_qty, child_tab.stock_qty, child_tab.conversion_factor)

		data = query.run(as_dict=True)
		item_wise_transfer_qty = defaultdict(float)
		for row in data:
			returned_qty = flt(row.get("returned_qty")) / (flt(row.get("conversion_factor")) or 1)
			item_wise_transfer_qty[(row.name, row.item_code)] += flt(row.qty) - returned_qty

		if parent_doctype == "Delivery Note":
			self.add_component_transfer_qty(item_wise_transfer_qty, self.__inter_company_reference, data)

		return item_wise_transfer_qty

	def add_component_transfer_qty(self, item_wise_transfer_qty, delivery_note, bundle_rows):
		from erpnext.stock.doctype.delivery_note.delivery_note import get_pending_component_qty

		bundle_rows = {row.name: row for row in bundle_rows}
		for packed in frappe.get_all(
			"Packed Item",
			filters={"parent": delivery_note, "parenttype": "Delivery Note"},
			fields=["name", "item_code", "qty", "parent_detail_docname"],
		):
			if bundle_row := bundle_rows.get(packed.parent_detail_docname):
				item_wise_transfer_qty.pop((bundle_row.name, bundle_row.item_code), None)
				item_wise_transfer_qty[(packed.name, packed.item_code)] += get_pending_component_qty(
					packed, bundle_row
				)

	def get_item_wise_inter_received_qty(self):
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_inter_company_items

		if self.doctype == "Purchase Invoice":
			reference_field, item_reference_field = "inter_company_invoice_reference", "sales_invoice_item"
			fields = ["item_code", "qty"]
		else:
			reference_field, item_reference_field = "inter_company_reference", "delivery_note_item"
			fields = ["item_code", "qty", "delivery_note_packed_item"]

		other_items = get_inter_company_items(
			self.doctype,
			{reference_field: self.__inter_company_reference, "name": ("!=", self.name)},
			item_reference_field,
			fields,
		)

		# a cancelled document no longer counts
		own_items = self.items if self.docstatus == 1 else []
		item_wise_received_qty = defaultdict(float)
		for row in [*other_items, *own_items]:
			reference = row.get("delivery_note_packed_item") or row.get(item_reference_field)
			item_wise_received_qty[(reference, row.item_code)] += flt(row.qty)

		return item_wise_received_qty

	def validate_putaway_capacity(self):
		# if over receipt is attempted while 'apply putaway rule' is disabled
		# and if rule was applied on the transaction, validate it.
		from erpnext.stock.doctype.putaway_rule.putaway_rule import _get_available_putaway_capacity

		valid_doctype = self.doctype in (
			"Purchase Receipt",
			"Stock Entry",
			"Purchase Invoice",
			"Stock Reconciliation",
		)

		if not frappe.get_all("Putaway Rule", limit=1):
			return

		if self.doctype == "Purchase Invoice" and self.get("update_stock") == 0:
			valid_doctype = False

		if valid_doctype:
			rule_map = defaultdict(dict)
			for item in self.get("items"):
				warehouse_field = "t_warehouse" if self.doctype == "Stock Entry" else "warehouse"
				rule = frappe.db.get_value(
					"Putaway Rule",
					{"item_code": item.get("item_code"), "warehouse": item.get(warehouse_field)},
					["stock_capacity", "name", "disable"],
					as_dict=True,
				)
				if rule:
					if rule.get("disabled"):
						continue  # dont validate for disabled rule

					if self.doctype == "Stock Reconciliation":
						stock_qty = flt(item.qty)
					else:
						stock_qty = (
							flt(item.transfer_qty) if self.doctype == "Stock Entry" else flt(item.stock_qty)
						)

					rule_name = rule.get("name")
					if not rule_map[rule_name]:
						rule_map[rule_name]["warehouse"] = item.get(warehouse_field)
						rule_map[rule_name]["item"] = item.get("item_code")
						rule_map[rule_name]["qty_put"] = 0
						rule_map[rule_name]["capacity"] = (
							rule.stock_capacity
							if self.doctype == "Stock Reconciliation"
							else _get_available_putaway_capacity(rule_name)
						)
					rule_map[rule_name]["qty_put"] += flt(stock_qty)

			for rule, values in rule_map.items():
				if flt(values["qty_put"]) > flt(values["capacity"]):
					message = self.prepare_over_receipt_message(rule, values)
					frappe.throw(msg=message, title=_("Over Receipt"))

	def prepare_over_receipt_message(self, rule, values):
		message = _("{0} qty of Item {1} is being received into Warehouse {2} with capacity {3}.").format(
			frappe.bold(values["qty_put"]),
			frappe.bold(values["item"]),
			frappe.bold(values["warehouse"]),
			frappe.bold(values["capacity"]),
		)
		message += "<br><br>"
		rule_link = frappe.utils.get_link_to_form("Putaway Rule", rule)
		message += _("Please adjust the qty or edit {0} to proceed.").format(rule_link)
		return message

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
		args = frappe._dict(
			{
				"posting_date": self.posting_date,
				"posting_time": self.posting_time,
				"voucher_type": self.doctype,
				"voucher_no": self.name,
				"company": self.company,
				"via_landed_cost_voucher": via_landed_cost_voucher,
				"skip_unchanged_entries": 1,
			}
		)

		if self.docstatus == 2:
			# nothing to repost when the cancelled voucher never touched the stock ledger
			if not frappe.db.exists(
				"Stock Ledger Entry", {"voucher_type": self.doctype, "voucher_no": self.name}
			):
				return
			force = True

		if force or future_sle_exists(args, for_update=True) or repost_required_for_queue(self):
			item_based_reposting = frappe.get_single_value("Stock Reposting Settings", "item_based_reposting")
			if item_based_reposting:
				repost_entries = create_item_wise_repost_entries(
					voucher_type=self.doctype,
					voucher_no=self.name,
					via_landed_cost_voucher=via_landed_cost_voucher,
					skip_unchanged_entries=True,
				)
				if force and not repost_entries and self.docstatus == 1:
					create_accounting_repost_entry(self.doctype, self.name)
			else:
				create_repost_item_valuation_entry(args)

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
		gl_entry = {
			"account": account,
			"cost_center": cost_center,
			"debit": debit,
			"credit": credit,
			"against": against_account,
			"remarks": remarks,
		}

		if project:
			gl_entry.update({"project": project})

		if voucher_detail_no:
			gl_entry.update({"voucher_detail_no": voucher_detail_no})

		if debit_in_account_currency:
			gl_entry.update({"debit_in_account_currency": debit_in_account_currency})

		if credit_in_account_currency:
			gl_entry.update({"credit_in_account_currency": credit_in_account_currency})

		if posting_date:
			gl_entry.update({"posting_date": posting_date})

		if dimensions:
			gl_entry.update(dimensions)

		gl_entries.append(self.get_gl_dict(gl_entry, item=item))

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
	filters = frappe._dict(company=company, include_dimensions=1)
	doc = frappe.get_lazy_doc(doctype, docname)
	doc.check_permission("read")
	frappe.has_permission("GL Entry", "read", throw=True)
	doc.run_method("before_gl_preview")

	gl_columns, gl_data = get_accounting_ledger_preview(doc, filters)

	frappe.db.rollback()

	return {"gl_columns": gl_columns, "gl_data": gl_data}


@frappe.whitelist()
def show_stock_ledger_preview(company: str, doctype: str, docname: str):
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


def get_accounting_ledger_preview(doc, filters):
	from erpnext.accounts.report.general_ledger.general_ledger import get_columns as get_gl_columns

	gl_columns, gl_data = [], []
	fields = [
		"posting_date",
		"account",
		"debit",
		"credit",
		"against",
		"party_type",
		"party",
		"cost_center",
		"against_voucher_type",
		"against_voucher",
	]

	doc.docstatus = 1

	if doc.get("update_stock") or doc.doctype in ("Purchase Receipt", "Delivery Note", "Stock Entry"):
		make_serial_and_batch_bundles_for_preview(doc)
		doc.update_stock_ledger()

	doc.make_gl_entries()
	columns = get_gl_columns(filters)
	masked_fields = frappe.get_meta("GL Entry").get_masked_fields()
	gl_entries = mask_dict_results(get_gl_entries_for_preview(doc.doctype, doc.name, fields), masked_fields)

	gl_columns = get_columns(columns, fields, erpnext.get_company_currency(filters.company), masked_fields)
	gl_data = get_data(fields, gl_entries)

	return gl_columns, gl_data


def get_stock_ledger_preview(doc, filters):
	from erpnext.stock.report.stock_ledger.stock_ledger import get_columns as get_sl_columns

	sl_columns, sl_data = [], []
	fields = [
		"item_code",
		"stock_uom",
		"actual_qty",
		"qty_after_transaction",
		"warehouse",
		"incoming_rate",
		"valuation_rate",
		"stock_value",
		"stock_value_difference",
	]
	columns_fields = [
		"item_code",
		"stock_uom",
		"in_qty",
		"out_qty",
		"qty_after_transaction",
		"warehouse",
		"incoming_rate",
		"in_out_rate",
		"stock_value",
		"stock_value_difference",
	]

	if doc.get("update_stock") or doc.doctype in ("Purchase Receipt", "Delivery Note", "Stock Entry"):
		doc.docstatus = 1
		make_serial_and_batch_bundles_for_preview(doc)
		doc.update_stock_ledger()

		columns = get_sl_columns(filters)
		masked_fields = frappe.get_meta("Stock Ledger Entry").get_masked_fields()
		sl_entries = mask_dict_results(
			get_sl_entries_for_preview(doc.doctype, doc.name, fields), masked_fields
		)

		sl_columns = get_columns(
			columns, columns_fields, erpnext.get_company_currency(filters.company), masked_fields
		)
		sl_data = get_data(columns_fields, sl_entries)

	return sl_columns, sl_data


def make_serial_and_batch_bundles_for_preview(doc):
	for table_name in ("items", "packed_items"):
		if doc.get(table_name):
			# a return takes back the serial / batch nos of the original voucher, as on submit
			doc.make_bundle_for_sales_purchase_return(table_name)
			doc.make_bundle_using_old_serial_batch_fields(table_name)


def get_sl_entries_for_preview(doctype, docname, fields):
	sl_entries = frappe.get_all(
		"Stock Ledger Entry", filters={"voucher_type": doctype, "voucher_no": docname}, fields=fields
	)

	for entry in sl_entries:
		if entry.actual_qty > 0:
			entry["in_qty"] = entry.actual_qty
			entry["out_qty"] = 0
		else:
			entry["out_qty"] = abs(entry.actual_qty)
			entry["in_qty"] = 0

		if entry.actual_qty < 0:
			entry["in_out_rate"] = entry.stock_value_difference / entry.actual_qty

	return sl_entries


def get_gl_entries_for_preview(doctype, docname, fields):
	return frappe.get_all("GL Entry", filters={"voucher_type": doctype, "voucher_no": docname}, fields=fields)


def get_columns(raw_columns, fields, currency, masked_fields):
	masked_fieldnames = {df.fieldname for df in masked_fields}
	columns = []
	for source_column in raw_columns:
		fieldname = source_column.get("fieldname")
		if source_column.get("hidden") or fieldname not in fields:
			continue

		column = {
			"name": source_column.get("label"),
			"editable": False,
			"width": 110,
			# masked values are placeholder text, not numbers
			"fieldtype": "Data" if fieldname in masked_fieldnames else source_column.get("fieldtype"),
		}
		if column["fieldtype"] == "Currency":
			column["options"] = currency
		columns.append(column)

	return columns


def get_data(raw_columns, raw_data):
	datatable_data = []
	for row in raw_data:
		data_row = []
		for column in raw_columns:
			data_row.append(row.get(column) or "")

		datatable_data.append(data_row)

	return datatable_data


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
def check_item_quality_inspection(doctype: str, docstatus: str | int, items: str | list[dict]):
	if isinstance(items, str):
		items = json.loads(items)

	inspection_fieldname_map = {
		"Purchase Receipt": "inspection_required_before_purchase",
		"Purchase Invoice": "inspection_required_before_purchase",
		"Subcontracting Receipt": "inspection_required_before_purchase",
		"Sales Invoice": "inspection_required_before_delivery",
		"Delivery Note": "inspection_required_before_delivery",
	}

	inspection_fieldname = inspection_fieldname_map.get(doctype)
	if inspection_fieldname is None:
		return items if doctype == "Stock Entry" else []

	allow_after_transaction = cint(docstatus) == 1 and frappe.get_single_value(
		"Stock Settings", "allow_to_make_quality_inspection_after_purchase_or_delivery"
	)

	if allow_after_transaction:
		return items

	item_codes = list({item.get("item_code") for item in items})

	Item = frappe.qb.DocType("Item")
	results = (
		frappe.qb.from_(Item)
		.select(Item.name)
		.where((Item.name.isin(item_codes)) & (Item[inspection_fieldname] == 1))
		.run(as_dict=True)
	)

	inspection_required_items = {row.name for row in results}

	return [item for item in items if item.get("item_code") in inspection_required_items]


@frappe.whitelist(methods=["POST"])
def make_quality_inspections(
	company: str, doctype: str, docname: str, items: str | list, inspection_type: str
):
	if isinstance(items, str):
		items = json.loads(items)

	inspections = []
	for item in items:
		if flt(item.get("sample_size")) > flt(item.get("qty")):
			frappe.throw(
				_(
					"{item_name}'s Sample Size ({sample_size}) cannot be greater than the Accepted Quantity ({accepted_quantity})"
				).format(
					item_name=item.get("item_name"),
					sample_size=item.get("sample_size"),
					accepted_quantity=item.get("qty"),
				)
			)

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
				"sample_size": flt(item.get("sample_size")),
				"item_serial_no": item.get("serial_no").split("\n")[0] if item.get("serial_no") else None,
				"batch_no": item.get("batch_no"),
				"child_row_reference": item.get("child_row_reference"),
			}
		)
		quality_inspection.save()
		inspections.append(quality_inspection.name)

	return inspections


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


@frappe.request_cache
def get_expenses_added_to_stock_accounts(item_code, company):
	"""Resolves the Expenses Added To Stock account pair for an item, falling back through
	Item Defaults -> Item Group -> Brand -> Company."""
	from erpnext.setup.doctype.brand.brand import get_brand_defaults
	from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
	from erpnext.stock.doctype.item.item import get_item_defaults

	fields = ["expenses_added_to_stock_account", "expenses_added_to_stock_contra_account"]
	defaults = get_item_defaults(item_code, company)

	details = frappe._dict({field: defaults.get(field) for field in fields})

	if not details.expenses_added_to_stock_account:
		details = get_item_group_defaults(item_code, company)

	if not details.expenses_added_to_stock_account:
		details = get_brand_defaults(item_code, company)

	details = frappe._dict({field: details.get(field) for field in fields})
	for field in fields:
		if not details.get(field):
			details[field] = frappe.get_cached_value("Company", company, field)

	return details


def get_lowest_batch_qty_after(batch_no, warehouse, from_datetime):
	"""Lowest qty of the batch at `from_datetime` and after each later voucher."""
	qty = lowest_qty = get_batch_qty_for_stock(
		batch_no,
		warehouse,
		posting_datetime=from_datetime,
		consider_negative_batches=True,
		do_not_check_future_batches=True,
	)

	sle = frappe.qb.DocType("Stock Ledger Entry")
	entry = frappe.qb.DocType("Serial and Batch Entry")
	future_qtys = (
		frappe.qb.from_(sle)
		.join(entry)
		.on(sle.serial_and_batch_bundle == entry.parent)
		.select(Sum(entry.qty))
		.where(
			(sle.is_cancelled == 0)
			& (sle.posting_datetime > from_datetime)
			& (sle.warehouse == warehouse)
			& (entry.batch_no == batch_no)
		)
		.groupby(sle.posting_datetime, sle.voucher_type, sle.voucher_no)
		.orderby(sle.posting_datetime)
		.orderby(Min(sle.creation))
	).run(pluck=True)

	for future_qty in future_qtys:
		qty += future_qty
		lowest_qty = min(lowest_qty, qty)

	return lowest_qty


def get_unusable_outward_bundle_batches(bundles, posting_date):
	bundle = frappe.qb.DocType("Serial and Batch Bundle")
	entry = frappe.qb.DocType("Serial and Batch Entry")
	batch = frappe.qb.DocType("Batch")

	return (
		frappe.qb.from_(entry)
		.join(bundle)
		.on(entry.parent == bundle.name)
		.join(batch)
		.on(entry.batch_no == batch.name)
		.select(bundle.name.as_("bundle"), entry.batch_no, batch.expiry_date, batch.disabled)
		.where(
			bundle.name.isin(bundles)
			& (bundle.type_of_transaction == "Outward")
			& (unusable_batch_condition(batch, posting_date))
		)
		.run(as_dict=True)
	)


def unusable_batch_condition(batch, posting_date):
	if not posting_date:
		return batch.disabled == 1

	return (batch.expiry_date < getdate(posting_date)) | (batch.disabled == 1)


def add_picked_batches(picked_batches, entries):
	for entry in entries:
		if entry.batch_no:
			picked = picked_batches.setdefault(
				(entry.batch_no, entry.warehouse),
				frappe._dict(batch_no=entry.batch_no, warehouse=entry.warehouse, qty=0),
			)
			picked.qty += entry.qty
