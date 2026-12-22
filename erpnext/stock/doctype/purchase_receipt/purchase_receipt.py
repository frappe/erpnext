# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json
from collections import defaultdict

import frappe
from frappe import _, throw
from frappe.desk.notifications import clear_doctype_notifications
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder import Case
from frappe.query_builder.functions import Abs, CombineDatetime, IfNull, Sum
from frappe.utils import cint, flt, get_datetime, getdate, nowdate
from pypika import functions as fn

import erpnext
from erpnext.accounts.utils import get_account_currency
from erpnext.assets.doctype.asset.asset import get_asset_account, is_cwip_accounting_enabled
from erpnext.controllers.accounts_controller import merge_taxes
from erpnext.controllers.buying_controller import (
	BuyingController,
	get_received_stock_qty_status_args,
	get_returned_stock_qty_status_args,
)
from erpnext.controllers.mapper import get_qty_already_mapped
from erpnext.stock import get_warehouse_account
from erpnext.stock.doctype.delivery_note.delivery_note import make_inter_company_transaction
from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import StockReservation
from erpnext.stock.serial_batch_bundle import (
	SerialBatchCreation,
	get_batches_from_bundle,
	get_serial_nos_from_bundle,
)
from erpnext.subcontracting.doctype.subcontracting_receipt.subcontracting_receipt import (
	validate_single_purchase_receipt,
)

form_grid_templates = {"items": "templates/form_grid/item_grid.html"}


class PurchaseReceipt(BuyingController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.item_wise_tax_detail.item_wise_tax_detail import ItemWiseTaxDetail
		from erpnext.accounts.doctype.pricing_rule_detail.pricing_rule_detail import PricingRuleDetail
		from erpnext.accounts.doctype.purchase_taxes_and_charges.purchase_taxes_and_charges import (
			PurchaseTaxesandCharges,
		)
		from erpnext.buying.doctype.purchase_receipt_item_supplied.purchase_receipt_item_supplied import (
			PurchaseReceiptItemSupplied,
		)
		from erpnext.stock.doctype.purchase_receipt_item.purchase_receipt_item import PurchaseReceiptItem

		additional_discount_percentage: DF.Float
		address_display: DF.TextEditor | None
		amended_from: DF.Link | None
		apply_discount_on: DF.Literal["", "Grand Total", "Net Total"]
		apply_putaway_rule: DF.Check
		auto_repeat: DF.Link | None
		base_discount_amount: DF.Currency
		base_grand_total: DF.Currency
		base_in_words: DF.Data | None
		base_net_total: DF.Currency
		base_rounded_total: DF.Currency
		base_rounding_adjustment: DF.Currency
		base_taxes_and_charges_added: DF.Currency
		base_taxes_and_charges_deducted: DF.Currency
		base_total: DF.Currency
		base_total_taxes_and_charges: DF.Currency
		billing_address: DF.Link | None
		billing_address_display: DF.TextEditor | None
		buying_price_list: DF.Link | None
		company: DF.Link
		contact_display: DF.SmallText | None
		contact_email: DF.SmallText | None
		contact_mobile: DF.SmallText | None
		contact_person: DF.Link | None
		conversion_rate: DF.Float
		cost_center: DF.Link | None
		currency: DF.Link
		disable_rounded_total: DF.Check
		discount_amount: DF.Currency
		dispatch_address: DF.Link | None
		dispatch_address_display: DF.TextEditor | None
		grand_total: DF.Currency
		group_same_items: DF.Check
		ignore_pricing_rule: DF.Check
		in_words: DF.Data | None
		incoterm: DF.Link | None
		instructions: DF.SmallText | None
		inter_company_reference: DF.Link | None
		is_internal_supplier: DF.Check
		is_old_subcontracting_flow: DF.Check
		is_return: DF.Check
		is_subcontracted: DF.Check
		item_wise_tax_details: DF.Table[ItemWiseTaxDetail]
		items: DF.Table[PurchaseReceiptItem]
		language: DF.Data | None
		letter_head: DF.Link | None
		lr_date: DF.Date | None
		lr_no: DF.Data | None
		named_place: DF.Data | None
		naming_series: DF.Literal["MAT-PRE-.YYYY.-", "MAT-PR-RET-.YYYY.-"]
		net_total: DF.Currency
		other_charges_calculation: DF.TextEditor | None
		per_billed: DF.Percent
		per_returned: DF.Percent
		plc_conversion_rate: DF.Float
		posting_date: DF.Date
		posting_time: DF.Time
		price_list_currency: DF.Link | None
		pricing_rules: DF.Table[PricingRuleDetail]
		project: DF.Link | None
		range: DF.Data | None
		rejected_warehouse: DF.Link | None
		remarks: DF.SmallText | None
		represents_company: DF.Link | None
		return_against: DF.Link | None
		rounded_total: DF.Currency
		rounding_adjustment: DF.Currency
		scan_barcode: DF.Data | None
		select_print_heading: DF.Link | None
		set_from_warehouse: DF.Link | None
		set_posting_time: DF.Check
		set_warehouse: DF.Link | None
		shipping_address: DF.Link | None
		shipping_address_display: DF.TextEditor | None
		shipping_rule: DF.Link | None
		status: DF.Literal[
			"",
			"Draft",
			"Partly Billed",
			"To Bill",
			"Completed",
			"Return",
			"Return Issued",
			"Cancelled",
			"Closed",
		]
		subcontracting_receipt: DF.Link | None
		supplied_items: DF.Table[PurchaseReceiptItemSupplied]
		supplier: DF.Link
		supplier_address: DF.Link | None
		supplier_delivery_note: DF.Data | None
		supplier_name: DF.Data | None
		supplier_warehouse: DF.Link | None
		tax_category: DF.Link | None
		taxes: DF.Table[PurchaseTaxesandCharges]
		taxes_and_charges: DF.Link | None
		taxes_and_charges_added: DF.Currency
		taxes_and_charges_deducted: DF.Currency
		tc_name: DF.Link | None
		terms: DF.TextEditor | None
		title: DF.Data | None
		total: DF.Currency
		total_net_weight: DF.Float
		total_qty: DF.Float
		total_taxes_and_charges: DF.Currency
		transporter_name: DF.Data | None
		use_transaction_date_exchange_rate: DF.Check
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.status_updater = [
			{
				"target_dt": "Purchase Order Item",
				"join_field": "purchase_order_item",
				"target_field": "received_qty",
				"target_parent_dt": "Purchase Order",
				"target_parent_field": "per_received",
				"target_ref_field": "qty",
				"source_dt": "Purchase Receipt Item",
				"source_field": "received_qty * conversion_factor",
				"target_conversion_factor": "conversion_factor",
				"second_source_dt": "Purchase Invoice Item",
				"second_source_field": "received_qty * conversion_factor",
				"second_join_field": "po_detail",
				"percent_join_field": "purchase_order",
				"overflow_type": "receipt",
				"second_source_extra_cond": """ and exists(select name from `tabPurchase Invoice`
				where name=`tabPurchase Invoice Item`.parent and update_stock = 1)""",
			},
			{
				"source_dt": "Purchase Receipt Item",
				"target_dt": "Material Request Item",
				"join_field": "material_request_item",
				"target_field": "received_qty",
				"target_parent_dt": "Material Request",
				"target_parent_field": "per_received",
				"target_ref_field": "stock_qty",
				**get_received_stock_qty_status_args(),
				"second_source_dt": "Purchase Invoice Item",
				"second_source_field": "qty * conversion_factor",
				"second_join_field": "material_request_item",
				"second_source_extra_cond": """ and exists(select name from `tabPurchase Invoice`
				where name=`tabPurchase Invoice Item`.parent and update_stock = 1)""",
				"percent_join_field": "material_request",
				"validate_overflow": False,
			},
			{
				"source_dt": "Purchase Receipt Item",
				"target_dt": "Purchase Invoice Item",
				"join_field": "purchase_invoice_item",
				"target_field": "received_qty",
				"target_parent_dt": "Purchase Invoice",
				"target_parent_field": "per_received",
				"target_ref_field": "qty",
				"source_field": "received_qty",
				"percent_join_field": "purchase_invoice",
				"overflow_type": "receipt",
			},
			{
				"source_dt": "Purchase Receipt Item",
				"target_dt": "Delivery Note Item",
				"join_field": "delivery_note_item",
				"source_field": "received_qty",
				"target_field": "received_qty",
				"target_parent_dt": "Delivery Note",
				"target_ref_field": "qty",
				"overflow_type": "receipt",
			},
			{
				"source_dt": "Purchase Receipt Item",
				"target_dt": "Packed Item",
				"join_field": "delivery_note_packed_item",
				"source_field": "received_qty",
				"target_field": "received_qty",
				"target_parent_dt": "Delivery Note",
				"target_ref_field": "qty",
				"overflow_type": "receipt",
			},
		]

	def update_prevdoc_status(self):
		if cint(self.is_return):
			self.status_updater.extend(self.get_return_status_updaters())

		super().update_prevdoc_status()

	def get_return_status_updaters(self):
		return [
			{
				"source_dt": "Purchase Receipt Item",
				"target_dt": "Purchase Order Item",
				"join_field": "purchase_order_item",
				"target_field": "returned_qty",
				"source_field": "-1 * qty * conversion_factor",
				"target_conversion_factor": "conversion_factor",
				"second_source_dt": "Purchase Invoice Item",
				"second_source_field": "-1 * qty * conversion_factor",
				"second_join_field": "po_detail",
				"extra_cond": """ and exists (select name from `tabPurchase Receipt`
				where name=`tabPurchase Receipt Item`.parent and is_return=1)""",
				"second_source_extra_cond": """ and exists (select name from `tabPurchase Invoice`
				where name=`tabPurchase Invoice Item`.parent and is_return=1 and update_stock=1)""",
			},
			{
				"source_dt": "Purchase Receipt Item",
				"target_dt": "Purchase Receipt Item",
				"join_field": "purchase_receipt_item",
				"target_field": "returned_qty",
				"target_parent_dt": "Purchase Receipt",
				"target_parent_field": "per_returned",
				"target_ref_field": "received_stock_qty",
				**get_returned_stock_qty_status_args(),
				"percent_join_field_parent": "return_against",
			},
		]

	def before_validate(self):
		from erpnext.stock.doctype.putaway_rule.putaway_rule import _apply_putaway_rule

		if self.get("items") and self.apply_putaway_rule and not self.get("is_return"):
<<<<<<< HEAD
			_apply_putaway_rule(self.doctype, self.get("items"), self.company)
=======
			if items := _apply_putaway_rule(
				self.doctype, self.get("items"), self.company, on_submit=self._action == "submit"
			):
				self.items = items
>>>>>>> f80c4f8 (fix: refuse submit when putaway rules no longer fit the saved qty (#72408))

	def validate(self):
		self.validate_posting_time()
		self.validate_posting_date_with_po()
		super().validate()

		if self._action != "submit":
			self.set_status()

		self.po_required()
		self.validate_items_quality_inspection()
		self.validate_with_previous_doc()
		self.validate_uom_is_integer()
		self.validate_cwip_accounts()
		self.validate_provisional_expense_account()

		self.check_purchase_order_on_hold_or_close("purchase_order")

		if self.subcontracting_receipt and not self.is_return:
			validate_single_purchase_receipt(self.subcontracting_receipt, self.name)

		if getdate(self.posting_date) > getdate(nowdate()):
			throw(_("Posting Date cannot be future date"))

		self.get_current_stock()
		self.reset_default_field_value("set_warehouse", "items", "warehouse")
		self.reset_default_field_value("rejected_warehouse", "items", "rejected_warehouse")
		self.reset_default_field_value("set_from_warehouse", "items", "from_warehouse")

	def validate_uom_is_integer(self):
		super().validate_uom_is_integer("uom", ["qty", "received_qty"], "Purchase Receipt Item")
		super().validate_uom_is_integer("stock_uom", "stock_qty", "Purchase Receipt Item")

	def validate_cwip_accounts(self):
		for item in self.get("items"):
			if item.is_fixed_asset and is_cwip_accounting_enabled(item.asset_category):
				# check cwip accounts before making auto assets
				# Improves UX by not giving messages of "Assets Created" before throwing error of not finding arbnb account
				self.get_company_default("asset_received_but_not_billed")
				get_asset_account(
					"capital_work_in_progress_account",
					asset_category=item.asset_category,
					company=self.company,
				)
				break

	def validate_provisional_expense_account(self):
		provisional_accounting_for_non_stock_items = cint(
			frappe.db.get_value("Company", self.company, "enable_provisional_accounting_for_non_stock_items")
		)

		if not provisional_accounting_for_non_stock_items:
			return

		default_provisional_account = self.get_company_default("default_provisional_account")
		for item in self.get("items"):
			if not item.get("provisional_expense_account"):
				item.provisional_expense_account = default_provisional_account

	def validate_with_previous_doc(self):
		super().validate_with_previous_doc(
			{
				"Purchase Order": {
					"ref_dn_field": "purchase_order",
					"compare_fields": [["supplier", "="], ["company", "="], ["currency", "="]],
				},
				"Purchase Order Item": {
					"ref_dn_field": "purchase_order_item",
					"compare_fields": [["project", "="], ["uom", "="], ["item_code", "="]],
					"is_child_table": True,
					"allow_duplicate_prev_row_id": True,
				},
			}
		)

		if cint(frappe.db.get_single_value("Buying Settings", "maintain_same_rate")) and not self.is_return:
			self.validate_rate_with_reference_doc(
				[["Purchase Order", "purchase_order", "purchase_order_item"]]
			)

	def po_required(self):
		if (
			frappe.db.get_single_value("Buying Settings", "po_required") == "Yes"
			and not self.is_return
			and not self.is_internal_transfer()
		):
			for d in self.get("items"):
				if not d.purchase_order:
					frappe.throw(_("Purchase Order number required for Item {0}").format(d.item_code))

	def validate_items_quality_inspection(self):
		from erpnext.stock.doctype.quality_inspection.quality_inspection import validate_qi_reference

		for item in self.get("items"):
			validate_qi_reference(self, item)

	def get_already_received_qty(self, po, po_detail):
		qty = frappe.db.sql(
			"""select sum(qty) from `tabPurchase Receipt Item`
			where purchase_order_item = %s and docstatus = 1
			and purchase_order=%s
			and parent != %s""",
			(po_detail, po, self.name),
		)
		return qty and flt(qty[0][0]) or 0.0

	def get_po_qty_and_warehouse(self, po_detail):
		po_qty, po_warehouse = frappe.db.get_value("Purchase Order Item", po_detail, ["qty", "warehouse"])
		return po_qty, po_warehouse

	# on submit
	def on_submit(self):
		super().on_submit()

		# Check for Approving Authority
		frappe.get_cached_doc("Authorization Control").validate_approving_authority(
			self.doctype, self.company, self.base_grand_total
		)

		self.update_prevdoc_status()
		if flt(self.per_billed) < 100:
			self.update_billing_status()
		else:
			self.db_set("status", "Completed")

		self.make_bundle_for_sales_purchase_return()
		self.make_bundle_using_old_serial_batch_fields()
		# Updating stock ledger should always be called after updating prevdoc status,
		# because updating ordered qty, reserved_qty_for_subcontract in bin
		# depends upon updated ordered qty in PO
		self.update_stock_ledger()
		self.make_gl_entries()
		self.repost_future_sle_and_gle()
		self.set_consumed_qty_in_subcontract_order()
		self.reserve_stock()

	def on_cancel(self):
		super().on_cancel()

		self.check_purchase_order_on_hold_or_close("purchase_order")

		self.update_prevdoc_status()
		self.update_billing_status()

		# Updating stock ledger should always be called after updating prevdoc status,
		# because updating ordered qty in bin depends upon updated ordered qty in PO
		self.update_stock_ledger()
		self.make_gl_entries_on_cancel()
		self.repost_future_sle_and_gle()
		self.ignore_linked_doctypes = (
			"GL Entry",
			"Stock Ledger Entry",
			"Repost Item Valuation",
			"Serial and Batch Bundle",
			"Quality Inspection",
		)
		self.delete_auto_created_batches()
		self.set_consumed_qty_in_subcontract_order()

	def before_cancel(self):
		super().before_cancel()
		self.remove_amount_difference_with_purchase_invoice()
		self.cancel_stock_reservations_made_by_receipt()

	def cancel_stock_reservations_made_by_receipt(self):
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			cancel_stock_reservation_entries,
		)

		cancel_stock_reservation_entries(
			from_voucher_type="Purchase Receipt", from_voucher_no=self.name, notify=False
		)

	def remove_amount_difference_with_purchase_invoice(self):
		for item in self.items:
			item.amount_difference_with_purchase_invoice = 0

	def get_gl_entries(self, inventory_account_map=None, via_landed_cost_voucher=False):
		from erpnext.accounts.general_ledger import process_gl_map

		gl_entries = []

		self.make_item_gl_entries(gl_entries, inventory_account_map=inventory_account_map)
		self.make_tax_gl_entries(gl_entries, via_landed_cost_voucher)
		self.set_gl_entry_for_purchase_expense(gl_entries)
		update_regional_gl_entries(gl_entries, self)

		return process_gl_map(gl_entries, from_repost=frappe.flags.through_repost_item_valuation)

	def is_rejected_material_valued(self) -> bool:
		if self.is_internal_transfer():
			return True

		return bool(
			frappe.db.get_single_value("Buying Settings", "set_valuation_rate_for_rejected_materials")
		)

	def has_booked_rejected_material(self, item) -> bool:
		"""Rejected material gets its own stock entry when it is valued and leaves the in-transit
		warehouse. Rejected material that stays in transit did not move."""
		if not (flt(item.rejected_qty) and self.is_rejected_material_valued()):
			return False

		return not (item.from_warehouse and item.rejected_warehouse == item.from_warehouse)

	def make_item_gl_entries(self, gl_entries, inventory_account_map=None):
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import (
			get_purchase_document_details,
		)
		from erpnext.stock.doctype.landed_cost_voucher.landed_cost_voucher import (
			get_custom_dimension_overrides,
		)

		provisional_accounting_for_non_stock_items = cint(
			frappe.db.get_value("Company", self.company, "enable_provisional_accounting_for_non_stock_items")
		)

		exchange_rate_map, net_rate_map = get_purchase_document_details(self)
		stock_value_differences = get_stock_value_differences(self.name)
		rows_at_invoice_rate = get_rows_at_invoice_rate(self, net_rate_map)

		def validate_account(account_type):
			frappe.throw(_("{0} account not found while submitting purchase receipt").format(account_type))

		def make_item_asset_inward_gl_entry(item, stock_value_diff, stock_asset_account_name):
			account_currency = get_account_currency(stock_asset_account_name)

			if not stock_asset_account_name:
				validate_account("Asset or warehouse account")

			self.add_gl_entry(
				gl_entries=gl_entries,
				account=stock_asset_account_name,
				cost_center=d.cost_center,
				debit=stock_value_diff,
				credit=0.0,
				remarks=remarks,
				against_account=stock_asset_rbnb,
				account_currency=account_currency,
				project=item.project,
				item=item,
			)

		def make_stock_received_but_not_billed_entry(item):
			if (
				self.get("is_return")
				and item.return_qty_from_rejected_warehouse
				and not self.is_internal_transfer()
				and not frappe.db.get_single_value(
					"Buying Settings", "set_valuation_rate_for_rejected_materials"
				)
			):
				return 0.0

			account = stock_asset_rbnb
			if item.from_warehouse:
				_inv_dict = self.get_inventory_account_dict(item, inventory_account_map, "from_warehouse")
				account = _inv_dict["account"]

			account_currency = get_account_currency(account)

			# GL Entry for from warehouse or Stock Received but not billed
			# Intentionally passed negative debit amount to avoid incorrect GL Entry validation
			credit_amount = (
				flt(item.base_net_amount, item.precision("base_net_amount"))
				if account_currency == self.company_currency
				else flt(item.net_amount, item.precision("net_amount"))
			)

			outgoing_amount = item.base_net_amount
			if self.is_internal_transfer() and item.valuation_rate:
				outgoing_amount = -1 * flt(stock_value_differences.get((item.name, item.from_warehouse)))
				credit_amount = outgoing_amount
			elif (
				self.get("is_return")
				and item.return_qty_from_rejected_warehouse
				and not self.is_internal_transfer()
				and item.purchase_receipt_item
				and flt(frappe.db.get_value("Purchase Receipt Item", item.purchase_receipt_item, "qty"))
			):
				# A receipt with accepted qty credited its rejected stock qty at the net rate, without charges.
				outgoing_amount = flt(item.stock_qty) * flt(item.base_net_rate) / flt(item.conversion_factor)
				credit_amount = outgoing_amount

			if (
				item.get("rejected_qty")
				and item.item_code in stock_items
				and not self.is_internal_transfer()
				and frappe.db.get_single_value("Buying Settings", "set_valuation_rate_for_rejected_materials")
			):
				outgoing_amount += flt(stock_value_differences.get((item.name, item.rejected_warehouse)))
				if not flt(item.qty):
					# Valuation charges are in the rejected stock value; the tax accounts are credited for them.
					outgoing_amount -= flt(item.item_tax_amount)
				credit_amount = outgoing_amount

			if credit_amount:
				if not account:
					validate_account("Stock or Asset Received But Not Billed")

				self.add_gl_entry(
					gl_entries=gl_entries,
					account=account,
					cost_center=item.cost_center,
					debit=-1 * flt(outgoing_amount, item.precision("base_net_amount")),
					credit=0.0,
					remarks=remarks,
					against_account=stock_asset_account_name,
					debit_in_account_currency=-1 * flt(outgoing_amount, item.precision("base_net_amount")),
					account_currency=account_currency,
					project=item.project,
					item=item,
				)

				# check if the exchange rate has changed
				if d.get("purchase_invoice"):
					if (
						exchange_rate_map[item.purchase_invoice]
						and self.conversion_rate != exchange_rate_map[item.purchase_invoice]
						and item.name in rows_at_invoice_rate
					):
						discrepancy_caused_by_exchange_rate_difference = flt(
							item.qty
							* item.net_rate
							* (exchange_rate_map[item.purchase_invoice] - self.conversion_rate),
							item.precision("base_net_amount"),
						)

						self.add_gl_entry(
							gl_entries=gl_entries,
							account=account,
							cost_center=item.cost_center,
							debit=0.0,
							credit=discrepancy_caused_by_exchange_rate_difference,
							remarks=remarks,
							against_account=self.supplier,
							account_currency=account_currency,
							project=item.project,
							item=item,
						)

						self.add_gl_entry(
							gl_entries=gl_entries,
							account=self.get_company_default("exchange_gain_loss_account"),
							cost_center=d.cost_center,
							debit=discrepancy_caused_by_exchange_rate_difference,
							credit=0.0,
							remarks=remarks,
							against_account=self.supplier,
							account_currency=account_currency,
							project=item.project,
							item=item,
						)

			return outgoing_amount

		def make_landed_cost_gl_entries(item):
			# Amount added through landed-cost-voucher
			if not (item.landed_cost_voucher_amount and landed_cost_entries):
				return

			for entry in landed_cost_entries.get((item.item_code, item.name), []):
				if not (entry.amount or entry.base_amount):
					continue

				account = entry.expense_account
				if not account:
					validate_account("Landed Cost Account")

				account_currency = get_account_currency(account)
				credit_amount = (
					flt(entry.base_amount)
					if (entry.base_amount or account_currency != self.company_currency)
					else flt(entry.amount)
				)

				self.add_gl_entry(
					gl_entries=gl_entries,
					account=account,
					cost_center=entry.dimensions.cost_center or item.cost_center,
					debit=0.0,
					credit=credit_amount,
					remarks=remarks,
					against_account=stock_asset_account_name,
					credit_in_account_currency=flt(entry.amount),
					account_currency=account_currency,
					project=entry.dimensions.project or item.project,
					item=item,
					dimensions=get_custom_dimension_overrides(entry),
				)

		def make_expenses_added_to_stock_entries(item):
			if not self.book_stock_expense_enabled():
				return

			amount = flt(item.landed_cost_voucher_amount, item.precision("base_net_amount"))
			if amount and not item.is_fixed_asset:
				self.append_expenses_added_to_stock_pair(gl_entries, item.item_code, amount, item)

		def make_amount_difference_entry(item):
			if item.amount_difference_with_purchase_invoice and stock_asset_rbnb:
				account_currency = get_account_currency(stock_asset_rbnb)
				self.add_gl_entry(
					gl_entries=gl_entries,
					account=stock_asset_rbnb,
					cost_center=item.cost_center,
					debit=0.0,
					credit=flt(item.amount_difference_with_purchase_invoice),
					remarks=_("Adjustment based on Purchase Invoice rate"),
					against_account=stock_asset_account_name,
					account_currency=account_currency,
					project=item.project,
					item=item,
				)

		def make_sub_contracting_gl_entries(item):
			# sub-contracting warehouse
			if flt(item.rm_supp_cost) and supplier_warehouse_account:
				self.add_gl_entry(
					gl_entries=gl_entries,
					account=supplier_warehouse_account,
					cost_center=item.cost_center,
					debit=0.0,
					credit=flt(item.rm_supp_cost),
					remarks=remarks,
					against_account=stock_asset_account_name,
					account_currency=supplier_warehouse_account_currency,
					project=item.project,
					item=item,
				)

		def make_divisional_loss_gl_entry(item, outgoing_amount):
			if item.is_fixed_asset:
				return

			# divisional loss adjustment
			valuation_amount_as_per_doc = (
				flt(outgoing_amount, d.precision("base_net_amount"))
				+ flt(item.landed_cost_voucher_amount)
				+ flt(item.rm_supp_cost)
				+ flt(item.item_tax_amount)
				+ flt(item.amount_difference_with_purchase_invoice)
			)

			divisional_loss = flt(
				valuation_amount_as_per_doc - flt(stock_value_diff), item.precision("base_net_amount")
			)

			if self.has_booked_rejected_material(item):
				rejected_item_cost = flt(stock_value_differences.get((item.name, item.rejected_warehouse)))
				divisional_loss -= rejected_item_cost

			if divisional_loss:
				loss_account = self.get_divisional_loss_account(item, stock_asset_rbnb)

				cost_center = item.cost_center or frappe.get_cached_value(
					"Company", self.company, "cost_center"
				)
				account_currency = get_account_currency(loss_account)
				self.add_gl_entry(
					gl_entries=gl_entries,
					account=loss_account,
					cost_center=cost_center,
					debit=divisional_loss,
					credit=0.0,
					remarks=remarks,
					against_account=stock_asset_account_name,
					account_currency=account_currency,
					project=item.project,
					item=item,
				)

		stock_items = self.get_stock_items()
		perpetual_inventory = erpnext.is_perpetual_inventory_enabled(self.company)
		warehouse_with_no_account = []

		for d in self.get("items"):
			remarks = self.get("remarks") or _("Accounting Entry for {0}").format(
				"Asset" if d.is_fixed_asset else "Stock"
			)
			stock_value_diff = 0
			if perpetual_inventory and d.item_code in stock_items and flt(d.qty):
				stock_value_diff = flt(stock_value_differences.get((d.name, d.warehouse)))

			if (
				provisional_accounting_for_non_stock_items
				and d.item_code not in stock_items
				and flt(d.qty)
				and d.get("provisional_expense_account")
				and not d.is_fixed_asset
			):
				self.add_provisional_gl_entry(
					d, gl_entries, self.posting_date, d.get("provisional_expense_account")
				)
			elif flt(d.qty) and (flt(d.valuation_rate) or flt(stock_value_diff) or self.is_return):
				if not (
					(perpetual_inventory and d.item_code in stock_items)
					or (d.is_fixed_asset and not d.purchase_invoice)
				):
					continue

				stock_asset_rbnb = (
					self.get_company_default("asset_received_but_not_billed")
					if d.is_fixed_asset
					else self.get_company_default("stock_received_but_not_billed")
				)
				landed_cost_entries = self.get_item_account_wise_lcv_entries()
				if d.is_fixed_asset:
					stock_asset_account_name = d.expense_account
					stock_value_diff = (
						flt(d.base_net_amount) + flt(d.item_tax_amount) + flt(d.landed_cost_voucher_amount)
					)
				elif inventory_account := self.get_inventory_account_dict(d, inventory_account_map):
					stock_asset_account_name = inventory_account["account"]

					supplier_warehouse_account = None
					supplier_warehouse_account_currency = None
					if self.supplier_warehouse:
						supplier_warehouse_account = get_warehouse_account(
							frappe.get_cached_doc("Warehouse", self.supplier_warehouse),
							raise_error=bool(flt(d.rm_supp_cost)),
						)
						if supplier_warehouse_account:
							supplier_warehouse_account_currency = get_account_currency(
								supplier_warehouse_account
							)

					# If PR is sub-contracted and fg item rate is zero
					# in that case if account for source and target warehouse are same,
					# then GL entries should not be posted
					if (
						flt(stock_value_diff) == flt(d.rm_supp_cost)
						and supplier_warehouse_account
						and stock_asset_account_name == supplier_warehouse_account
					):
						continue

				make_item_asset_inward_gl_entry(d, stock_value_diff, stock_asset_account_name)
				outgoing_amount = make_stock_received_but_not_billed_entry(d)
				make_landed_cost_gl_entries(d)
				make_expenses_added_to_stock_entries(d)
				make_amount_difference_entry(d)
				make_sub_contracting_gl_entries(d)
				make_divisional_loss_gl_entry(d, outgoing_amount)
			elif (d.warehouse and d.qty and d.warehouse not in warehouse_with_no_account) or (
				not self.is_rejected_material_valued()
				and d.rejected_warehouse
				and d.rejected_warehouse not in warehouse_with_no_account
			):
				warehouse_with_no_account.append(d.warehouse or d.rejected_warehouse)

			if d.is_fixed_asset and d.landed_cost_voucher_amount:
				self.update_assets(d, d.valuation_rate)

			# a non-stock item puts no rejected qty in stock
			if d.item_code in stock_items and self.has_booked_rejected_material(d):
				stock_asset_rbnb = (
					self.get_company_default("asset_received_but_not_billed")
					if d.is_fixed_asset
					else self.get_company_default("stock_received_but_not_billed")
				)

				stock_value_diff = flt(stock_value_differences.get((d.name, d.rejected_warehouse)))
				_inv_dict = self.get_inventory_account_dict(d, inventory_account_map, "rejected_warehouse")

				stock_asset_account_name = _inv_dict["account"]

				make_item_asset_inward_gl_entry(d, stock_value_diff, stock_asset_account_name)
				if not d.qty:
					make_stock_received_but_not_billed_entry(d)

		if warehouse_with_no_account:
			frappe.msgprint(
				_("No accounting entries for the following warehouses")
				+ ": \n"
				+ "\n".join(warehouse_with_no_account)
			)

	def get_divisional_loss_account(self, item, stock_asset_rbnb):
		"""Account that absorbs the difference between the document value and the value actually
		booked into stock. For a Standard Cost item this difference is a purchase price variance
		(receipt rate vs standard rate), so it goes to the Purchase Price Variance account; for all
		other items it keeps the existing behaviour (default expense account, or the item's expense
		account on a return)."""
		from erpnext.stock.utils import get_valuation_method

		if item.item_code and get_valuation_method(item.item_code, self.company) == "Standard Cost":
			from erpnext.stock.doctype.item_standard_cost.item_standard_cost import (
				get_purchase_price_variance_account,
			)

			return get_purchase_price_variance_account(item.item_code, self.company)

		loss_account = (
			self.get_company_default("default_expense_account", ignore_validation=True) or stock_asset_rbnb
		)
		if self.is_return and item.expense_account and item.expense_account != stock_asset_rbnb:
			loss_account = item.expense_account

		return loss_account

	def add_provisional_gl_entry(
		self, item, gl_entries, posting_date, provisional_account, reverse=0, item_amount=None
	):
		post_provisional_gl_entry(
			self, item, gl_entries, posting_date, provisional_account, reverse, item_amount
		)

	def is_landed_cost_booked_for_any_item(self) -> bool:
		for x in self.items:
			if x.landed_cost_voucher_amount != 0:
				return True

		return False

	def make_tax_gl_entries(self, gl_entries, via_landed_cost_voucher=False):
		negative_expense_to_be_booked = sum([flt(d.item_tax_amount) for d in self.get("items")])

		# Amount of each valuation charge actually capitalized into stock/asset valuation, keyed by
		# tax row name. This is what must be credited to each tax account - a non-stock item's share
		# of a spread-across-all-items charge is not capitalized, so it is excluded here.
		capitalized_valuation_tax = self.get_capitalized_valuation_tax()

		# Cost center-wise amount breakup for other charges included for valuation
		valuation_tax = {}
		for tax in self.get("taxes"):
			if tax.category in ("Valuation", "Valuation and Total") and flt(
				tax.base_tax_amount_after_discount_amount
			):
				if not tax.cost_center:
					frappe.throw(
						_("Cost Center is required in row {0} in Taxes table for type {1}").format(
							tax.idx, _(tax.category)
						)
					)

				valuation_tax[tax.name] = capitalized_valuation_tax.get(tax.name, 0.0)

		if negative_expense_to_be_booked and valuation_tax:
			# Backward compatibility:
			# and charges added via Landed Cost Voucher,
			# post valuation related charges on "Stock Received But Not Billed"
			against_accounts = ", ".join([d.account for d in gl_entries if flt(d.debit) > 0])
			total_valuation_amount = sum(valuation_tax.values())
			amount_including_divisional_loss = negative_expense_to_be_booked
			i = 1
			for tax in self.get("taxes"):
				if valuation_tax.get(tax.name):
					account = tax.account_head
					if i == len(valuation_tax):
						applicable_amount = amount_including_divisional_loss
					else:
						applicable_amount = negative_expense_to_be_booked * (
							valuation_tax[tax.name] / total_valuation_amount
						)
						amount_including_divisional_loss -= applicable_amount

					self.add_gl_entry(
						gl_entries=gl_entries,
						account=account,
						cost_center=tax.cost_center,
						debit=0.0,
						credit=applicable_amount,
						remarks=self.remarks or _("Accounting Entry for Stock"),
						against_account=against_accounts,
						item=tax,
					)

					i += 1

	def update_assets(self, item, valuation_rate):
		assets = frappe.db.get_all(
			"Asset",
			filters={
				"purchase_receipt": self.name,
				"item_code": item.item_code,
				"purchase_receipt_item": ("in", [item.name, ""]),
			},
			fields=["name", "asset_quantity"],
		)

		for asset in assets:
			purchase_amount = flt(valuation_rate) * flt(item.conversion_factor or 1) * asset.asset_quantity
			frappe.db.set_value(
				"Asset",
				asset.name,
				{
					"net_purchase_amount": purchase_amount,
					"purchase_amount": purchase_amount,
				},
			)

	def update_status(self, status):
		self.set_status(update=True, status=status)
		self.notify_update()
		clear_doctype_notifications(self)

	def update_billing_status(self, update_modified=True):
		updated_pr = [self.name]
		po_details = []
		for d in self.get("items"):
			if d.get("purchase_invoice") and d.get("purchase_invoice_item"):
				d.db_set("billed_amt", d.amount, update_modified=update_modified)
			elif d.purchase_order_item:
				po_details.append(d.purchase_order_item)

		if po_details:
			updated_pr += update_billed_amount_based_on_po(po_details, update_modified, self)

		for pr in set(updated_pr):
			pr_doc = self if (pr == self.name) else frappe.get_lazy_doc("Purchase Receipt", pr)
			update_billing_percentage(pr_doc, update_modified=update_modified)

		if self.is_return:
			update_landed_cost_of_returned_receipts([self.name], update_modified)

	def reserve_stock(self):
		self.reserve_stock_for_sales_order()
		self.reserve_stock_for_production_plan()

	def reserve_stock_for_sales_order(self):
		if (
			self.is_return
			or not frappe.get_single_value("Stock Settings", "enable_stock_reservation")
			or not frappe.get_single_value("Stock Settings", "auto_reserve_stock_for_sales_order_on_purchase")
		):
			return

		self.reload()  # reload to get the Serial and Batch Bundle Details

		so_items_details_map = {}
		for item in self.items:
			if item.sales_order and item.sales_order_item:
				item_details = {
					"sales_order_item": item.sales_order_item,
					"item_code": item.item_code,
					"warehouse": item.warehouse,
					"qty_to_reserve": item.stock_qty,
					"from_voucher_no": item.parent,
					"from_voucher_detail_no": item.name,
					"serial_and_batch_bundle": item.serial_and_batch_bundle,
				}
				so_items_details_map.setdefault(item.sales_order, []).append(item_details)

		if so_items_details_map:
			if get_datetime(f"{self.posting_date} {self.posting_time}") > get_datetime():
				return frappe.msgprint(
					_("Cannot create Stock Reservation Entries for future dated Purchase Receipts.")
				)

			for so, items_details in so_items_details_map.items():
				so_doc = frappe.get_lazy_doc("Sales Order", so)
				so_doc._create_stock_reservation_entries(
					items_details=items_details,
					from_voucher_type="Purchase Receipt",
					notify=True,
				)

	def reserve_stock_for_production_plan(self):
		if self.is_return or not frappe.get_single_value("Stock Settings", "enable_stock_reservation"):
			return

		production_plan_references = self.get_production_plan_references()
		if not production_plan_references:
			return

		reservable_plans = self.get_reservable_production_plans(production_plan_references)
		if not reservable_plans:
			return

		production_plan_items = []
		self.reload()

		unreserved_qty = self.get_unreserved_qty_for_production_plans(reservable_plans)
		docnames = []
		for row in self.items:
			if row.material_request_item and row.material_request_item in production_plan_references:
				_ref = production_plan_references[row.material_request_item]
				if _ref.production_plan not in reservable_plans:
					continue

				key = (_ref.production_plan, row.item_code)
				qty_to_reserve = flt(min(row.stock_qty, unreserved_qty[key]), row.precision("stock_qty"))
				if qty_to_reserve <= 0:
					continue

				unreserved_qty[key] -= qty_to_reserve
				docnames.append(_ref.production_plan)
				item = row.as_dict()
				item.update(
					{
						"stock_qty": qty_to_reserve,
						"voucher_type": "Production Plan",
						"voucher_no": _ref.production_plan,
						"voucher_detail_no": _ref.material_request_plan_item,
						"from_voucher_no": self.name,
						"from_voucher_detail_no": row.name,
						"from_voucher_type": self.doctype,
						"serial_and_batch_bundles": [row.serial_and_batch_bundle],
					}
				)

				production_plan_items.append(item)

		if not production_plan_items:
			return

		sre = StockReservation(doc=self, items=production_plan_items)
		sre.make_stock_reservation_entries()
		if docnames:
			sre.transfer_reservation_entries_to(
				docnames, from_doctype="Production Plan", to_doctype="Work Order"
			)

	def get_unreserved_qty_for_production_plans(self, plans: set) -> defaultdict:
		unreserved_qty = defaultdict(float)

		mr_item = frappe.qb.DocType("Material Request Plan Item")
		required = (
			frappe.qb.from_(mr_item)
			.select(mr_item.parent, mr_item.item_code, Sum(mr_item.required_bom_qty))
			.where(mr_item.parent.isin(list(plans)))
			.groupby(mr_item.parent, mr_item.item_code)
		).run()
		for plan, item_code, qty in required:
			unreserved_qty[(plan, item_code)] += flt(qty)

		sre = frappe.qb.DocType("Stock Reservation Entry")
		reserved = (
			frappe.qb.from_(sre)
			.select(sre.voucher_no, sre.item_code, Sum(sre.reserved_qty))
			.where(
				(sre.docstatus == 1)
				& (sre.voucher_type == "Production Plan")
				& sre.voucher_no.isin(list(plans))
				& (
					sre.voucher_detail_no.isin(
						frappe.qb.from_(mr_item).select(mr_item.name).where(mr_item.parent.isin(list(plans)))
					)
					| (sre.from_voucher_type == "Purchase Receipt")
				)
			)
			.groupby(sre.voucher_no, sre.item_code)
		).run()
		for plan, item_code, qty in reserved:
			unreserved_qty[(plan, item_code)] -= flt(qty)

		return unreserved_qty

	def get_reservable_production_plans(self, production_plan_references) -> set:
		"""Production Plans that opted into stock reservation (``reserve_stock``).

		A Production Plan only gets this flag set if "Auto Reserve Stock" was enabled in
		Stock Settings when it was created, or the user ticked "Reserve Stock" manually.
		Without this check, a Purchase Receipt would auto-reserve stock for every
		Production Plan whenever "Enable Stock Reservation" is on, ignoring both of those.
		"""
		plan_names = {ref.production_plan for ref in production_plan_references.values()}
		return {
			p.name
			for p in frappe.get_all(
				"Production Plan",
				filters={"name": ["in", list(plan_names)]},
				fields=["name", "reserve_stock"],
			)
			if p.reserve_stock
		}

	def get_production_plan_references(self):
		production_plan_references = frappe._dict()
		material_request_items = []

		for row in self.items:
			if row.material_request_item:
				material_request_items.append(row.material_request_item)

		if not material_request_items:
			return frappe._dict()

		items = frappe.get_all(
			"Material Request Item",
			fields=["material_request_plan_item", "production_plan", "name"],
			filters={"name": ["in", material_request_items], "docstatus": 1},
		)

		for item in items:
			if not item.production_plan:
				continue

			production_plan_references.setdefault(item.name, item)

		return production_plan_references

	def enable_recalculate_rate_in_sles(self):
		rejected_warehouses = frappe.get_all(
			"Purchase Receipt Item", filters={"parent": self.name}, pluck="rejected_warehouse"
		)

		sle_table = frappe.qb.DocType("Stock Ledger Entry")
		(
			frappe.qb.update(sle_table)
			.set(sle_table.recalculate_rate, 1)
			.where(sle_table.voucher_no == self.name)
			.where(sle_table.voucher_type == "Purchase Receipt")
			.where(sle_table.warehouse.notin(rejected_warehouses))
		).run()


def get_rows_at_invoice_rate(doc, net_rate_map: dict) -> set:
	"""Rows received at the Purchase Invoice net rate; a return row follows its original row."""
	if not doc.is_return:
		return {row.name for row in doc.items if row.net_rate == net_rate_map.get(row.purchase_invoice_item)}

	receipt_item = frappe.qb.DocType("Purchase Receipt Item")
	invoice_item = frappe.qb.DocType("Purchase Invoice Item")
	original_rows = (
		frappe.qb.from_(receipt_item)
		.join(invoice_item)
		.on(invoice_item.name == receipt_item.purchase_invoice_item)
		.select(receipt_item.name)
		.where(receipt_item.name.isin([row.purchase_receipt_item for row in doc.items]))
		.where(receipt_item.net_rate == invoice_item.net_rate)
		.run(pluck=True)
	)
	return {row.name for row in doc.items if row.purchase_receipt_item in original_rows}


def get_stock_value_differences(voucher_no):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	rows = (
		frappe.qb.from_(sle)
		.select(sle.voucher_detail_no, sle.warehouse, Sum(sle.stock_value_difference))
		.where(
			(sle.voucher_type == "Purchase Receipt")
			& (sle.voucher_no == voucher_no)
			& (sle.is_cancelled == 0)
		)
		.groupby(sle.voucher_detail_no, sle.warehouse)
		.run()
	)
	return {(voucher_detail_no, warehouse): value for voucher_detail_no, warehouse, value in rows}


def get_stock_value_difference(voucher_no, voucher_detail_no, warehouse):
	"""Stock value the row moved in the warehouse, 0 when it posts nothing there. A row can have
	two entries in the in-transit warehouse, when its rejected material stays there."""
	return flt(
		frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Purchase Receipt",
				"voucher_no": voucher_no,
				"voucher_detail_no": voucher_detail_no,
				"warehouse": warehouse,
				"is_cancelled": 0,
			},
			[{"SUM": "stock_value_difference"}],
		)
	)


def update_billed_amount_based_on_po(po_details, update_modified=True, pr_doc=None):
	po_billed_amt_details = get_billed_amount_against_po(po_details)

	# Get all Purchase Receipt Item rows against the Purchase Order Items
	pr_details = get_purchase_receipts_against_po_details(po_details)

	pr_items = [pr_detail.name for pr_detail in pr_details]
	pr_items_billed_amount = get_billed_amount_against_pr(pr_items)
	set_qty_and_amount_net_of_returns(pr_details)

	updated_pr = []
	for pr_item in pr_details:
		billed_amt_against_po, billed_qty_against_po = 0, 0
		if billed_details := po_billed_amt_details.get(pr_item.purchase_order_item):
			billed_amt_against_po = flt(billed_details["billed_amt"])
			billed_qty_against_po = flt(billed_details["billed_qty"])

		# Get billed amount directly against Purchase Receipt
		billed_amt_against_pr = flt(pr_items_billed_amount.get(pr_item.name, 0))

		# Distribute billed amount directly against PO between PRs based on FIFO
		if billed_amt_against_po and billed_amt_against_pr < pr_item.net_amount:
			if (
				not billed_amt_against_pr
				and billed_qty_against_po
				and billed_qty_against_po > pr_item.net_qty
			):
				billed_amt_against_pr = flt(flt(billed_amt_against_po) * flt(pr_item.net_qty)) / flt(
					billed_qty_against_po
				)

				# Deduct the amount and qty consumed by this PR so that the next PR
				# against the same PO Item does not get billed for the same amount again.
				po_billed_amt_details[pr_item.purchase_order_item]["billed_amt"] = (
					billed_amt_against_po - billed_amt_against_pr
				)
				po_billed_amt_details[pr_item.purchase_order_item]["billed_qty"] = (
					billed_qty_against_po - pr_item.net_qty
				)
			else:
				pending_to_bill = flt(pr_item.net_amount) - billed_amt_against_pr
				consumed_amt_against_po = min(pending_to_bill, billed_amt_against_po)
				billed_amt_against_pr += consumed_amt_against_po

				po_billed_amt_details[pr_item.purchase_order_item]["billed_amt"] = (
					billed_amt_against_po - consumed_amt_against_po
				)
				po_billed_amt_details[pr_item.purchase_order_item]["billed_qty"] = billed_qty_against_po * (
					1 - consumed_amt_against_po / billed_amt_against_po
				)

		if pr_item.billed_amt != billed_amt_against_pr:
			# update existing doc if possible
			if pr_doc and pr_item.parent == pr_doc.name:
				pr_item = next((item for item in pr_doc.items if item.name == pr_item.name), None)
				pr_item.db_set("billed_amt", billed_amt_against_pr, update_modified=update_modified)

			else:
				frappe.db.set_value(
					"Purchase Receipt Item",
					pr_item.name,
					"billed_amt",
					billed_amt_against_pr,
					update_modified=update_modified,
				)

			updated_pr.append(pr_item.parent)

	return updated_pr


def set_qty_and_amount_net_of_returns(pr_details):
	returned_qty_map = {}
	if not frappe.db.get_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"):
		returned_qty_map = get_returned_qty_of_rows([pr_detail.name for pr_detail in pr_details])

	for pr_detail in pr_details:
		returned_qty = flt(returned_qty_map.get(pr_detail.name))
		pr_detail.net_qty = flt(pr_detail.qty) - returned_qty
		pr_detail.net_amount = flt(pr_detail.amount) - returned_qty * flt(pr_detail.rate)


def get_purchase_receipts_against_po_details(po_details):
	# Get Purchase Receipts against Purchase Order Items

	purchase_receipt = frappe.qb.DocType("Purchase Receipt")
	purchase_receipt_item = frappe.qb.DocType("Purchase Receipt Item")

	query = (
		frappe.qb.from_(purchase_receipt)
		.inner_join(purchase_receipt_item)
		.on(purchase_receipt.name == purchase_receipt_item.parent)
		.select(
			purchase_receipt_item.name,
			purchase_receipt_item.qty,
			purchase_receipt_item.rejected_qty,
			purchase_receipt_item.parent,
			purchase_receipt_item.amount,
			purchase_receipt_item.rate,
			purchase_receipt_item.billed_amt,
			purchase_receipt_item.purchase_order_item,
		)
		.where(
			(purchase_receipt_item.purchase_order_item.isin(po_details))
			& (purchase_receipt.docstatus == 1)
			& (purchase_receipt.is_return == 0)
		)
		.orderby(CombineDatetime(purchase_receipt.posting_date, purchase_receipt.posting_time))
		.orderby(purchase_receipt.name)
		.orderby(purchase_receipt_item.idx)
	)

	return query.run(as_dict=True)


def get_billed_amount_against_pr(pr_items):
	"""Billed amount directly against Purchase Receipt; debit notes that do not update the receipt are left out."""
	if not pr_items:
		return {}

	purchase_invoice = frappe.qb.DocType("Purchase Invoice")
	purchase_invoice_item = frappe.qb.DocType("Purchase Invoice Item")

	query = (
		frappe.qb.from_(purchase_invoice_item)
		.inner_join(purchase_invoice)
		.on(purchase_invoice_item.parent == purchase_invoice.name)
		.select(fn.Sum(purchase_invoice_item.amount).as_("billed_amt"), purchase_invoice_item.pr_detail)
		.where(
			(purchase_invoice_item.pr_detail.isin(pr_items))
			& (purchase_invoice.docstatus == 1)
			& updates_receipt_billing(purchase_invoice)
		)
		.groupby(purchase_invoice_item.pr_detail)
	).run(as_dict=1)

	return {d.pr_detail: flt(d.billed_amt) for d in query}


def get_billed_amount_against_po(po_items):
	"""Billed amount directly against Purchase Order; debit notes that do not update the receipt are left out."""
	if not po_items:
		return {}

	purchase_invoice = frappe.qb.DocType("Purchase Invoice")
	purchase_invoice_item = frappe.qb.DocType("Purchase Invoice Item")

	query = (
		frappe.qb.from_(purchase_invoice_item)
		.inner_join(purchase_invoice)
		.on(purchase_invoice_item.parent == purchase_invoice.name)
		.select(
			fn.Sum(purchase_invoice_item.amount).as_("billed_amt"),
			fn.Sum(purchase_invoice_item.qty).as_("qty"),
			purchase_invoice_item.po_detail,
		)
		.where(
			(purchase_invoice_item.po_detail.isin(po_items))
			& (purchase_invoice.docstatus == 1)
			& (purchase_invoice_item.pr_detail.isnull())
			& (purchase_invoice.update_stock == 0)
			& updates_receipt_billing(purchase_invoice)
		)
		.groupby(purchase_invoice_item.po_detail)
	).run(as_dict=1)

	return {d.po_detail: {"billed_amt": flt(d.billed_amt), "billed_qty": flt(d.qty)} for d in query}


def update_billing_percentage(
	pr_doc, update_modified=True, adjust_incoming_rate=False, validate_over_billing: bool = True
):
	"""Repair patches turn off `validate_over_billing`, so receipts billed over their allowance do not stop them."""
	items = pr_doc.items
	percent_billed = get_percent_billed(pr_doc, validate_over_billing)
	pr_doc.db_set("per_billed", percent_billed)

	if update_modified:
		pr_doc.set_status(update=True)
		pr_doc.notify_update()

	if adjust_incoming_rate:
		set_amount_difference_with_purchase_invoice(pr_doc, items)
		adjust_incoming_rate_for_pr(pr_doc)


def get_percent_billed(pr_doc, validate_over_billing: bool = True) -> float:
	buying_settings = frappe.get_single("Buying Settings")
	bill_for_rejected = buying_settings.bill_for_rejected_quantity_in_purchase_invoice
	if buying_settings.set_landed_cost_based_on_purchase_invoice_rate:
		return get_percent_billed_by_qty(pr_doc, pr_doc.items, bill_for_rejected)

	return get_percent_billed_by_amount(pr_doc, pr_doc.items, bill_for_rejected, validate_over_billing)


def get_percent_billed_by_amount(
	pr_doc, items: list, bill_for_rejected: bool, validate_over_billing: bool
) -> float:
	over_billing_allowance, role_allowed_to_over_bill = frappe.get_single_value(
		"Accounts Settings", ["over_billing_allowance", "role_allowed_to_over_bill"]
	)

	total_amount, total_billed_amount = 0, 0
	item_wise_returned_qty = get_item_wise_returned_qty(pr_doc)

	for item in items:
		returned_qty = flt(item_wise_returned_qty.get(item.name))
		returned_amount = flt(returned_qty) * flt(item.rate)
		pending_amount = flt(item.amount) - returned_amount

		# When rejected qty is billable, its value is part of the billable base too
		rejected_amount = 0.0
		if bill_for_rejected:
			rejected_amount = flt(item.rejected_qty * item.rate, item.precision("amount"))
			pending_amount = flt(item.amount) + rejected_amount

		total_billable_amount = abs(flt(item.amount) + rejected_amount)
		if pending_amount > 0:
			total_billable_amount = pending_amount if item.billed_amt <= pending_amount else item.billed_amt

		total_amount += total_billable_amount
		total_billed_amount += abs(flt(item.billed_amt))

		if pr_doc.get("is_return") and not total_amount and total_billed_amount:
			total_amount = total_billed_amount

		amount = flt(item.amount) + rejected_amount

		if validate_over_billing and amount and item.billed_amt > amount:
			per_over_billed = flt(item.billed_amt / amount * 100 - 100, 2)
			if (
				per_over_billed > over_billing_allowance
				and role_allowed_to_over_bill not in frappe.get_roles()
			):
				frappe.throw(
					_("Over Billing Allowance exceeded for Purchase Receipt Item {0} ({1}) by {2}%").format(
						item.name,
						frappe.bold(item.item_code),
						flt(per_over_billed - over_billing_allowance, 2),
					)
				)

	return round(100 * (total_billed_amount / (total_amount or 1)), 6)


def get_percent_billed_by_qty(pr_doc, items: list, bill_for_rejected: bool) -> float:
	"""Share of each row's qty that is invoiced, weighted by the row's value, or by qty when no row has one."""
	billable_qty = get_billable_qty_by_row(pr_doc, items, bill_for_rejected)
	invoiced_qty = get_receipt_invoiced_qty(pr_doc, bill_for_rejected)
	weigh_by_value = any(flt(item.rate) for item in items if billable_qty[item.name])

	total_weight, billed_weight = 0.0, 0.0
	for item in items:
		qty = billable_qty[item.name]
		if not qty:
			continue

		weight = abs(qty * flt(item.rate)) if weigh_by_value else abs(qty)
		total_weight += weight
		billed_weight += weight * min(flt(invoiced_qty.get(item.name)) / qty, 1)

	return round(100 * (billed_weight / (total_weight or 1)), 6)


def get_billable_qty_by_row(pr_doc, items: list, bill_for_rejected: bool) -> dict:
	"""Qty left to bill per row; a receipt returned in full is measured against what it received."""
	returned_qty = get_item_wise_returned_qty(pr_doc)
	billable_qty = {
		item.name: get_billable_qty(item, returned_qty.get(item.name), bill_for_rejected) for item in items
	}
	if any(qty > 0 for qty in billable_qty.values()):
		return billable_qty

	return {item.name: get_billable_qty(item, 0, bill_for_rejected) for item in items}


def get_billable_qty(item, returned_qty: float | None, bill_for_rejected: bool) -> float:
	if bill_for_rejected:
		return flt(item.qty) + flt(item.rejected_qty)

	return flt(item.qty) - flt(returned_qty)


def get_receipt_invoiced_qty(pr_doc, bill_for_rejected: bool) -> dict:
	"""Invoiced qty per Purchase Receipt Item, with Purchase Order invoices spread across receipts."""
	billed = get_billed_qty_amount_against_purchase_receipt(
		[item.name for item in pr_doc.items], billing_only=True
	)
	invoiced_qty = {pr_detail: row["qty"] for pr_detail, row in billed.items()}

	po_details = [item.purchase_order_item for item in pr_doc.items if item.purchase_order_item]
	if po_details:
		invoiced_qty.update(get_invoiced_qty_based_on_po(po_details, bill_for_rejected))

	for item in pr_doc.items:
		if item.purchase_invoice_item:
			invoiced_qty[item.name] = flt(item.qty)

	return invoiced_qty


def get_invoiced_qty_based_on_po(po_details: list, bill_for_rejected: bool) -> dict:
	"""Fill receipts FIFO with the qty invoiced directly against the Purchase Order."""
	pending_po_qty = get_qty_invoiced_against_po_for_receipts(po_details)

	pr_items = get_purchase_receipts_against_po_details(po_details)
	pr_item_names = [pr_item.name for pr_item in pr_items]
	billed_against_pr = get_billed_qty_amount_against_purchase_receipt(pr_item_names, billing_only=True)
	returned_qty = get_returned_qty_of_rows(pr_item_names)

	invoiced_qty = {}
	for pr_item in pr_items:
		direct_qty = flt(billed_against_pr.get(pr_item.name, {}).get("qty"))
		billable_qty = get_billable_qty(pr_item, returned_qty.get(pr_item.name), bill_for_rejected)
		available_qty = flt(pending_po_qty.get(pr_item.purchase_order_item))
		qty_from_po = max(min(billable_qty - direct_qty, available_qty), 0)

		pending_po_qty[pr_item.purchase_order_item] = available_qty - qty_from_po
		invoiced_qty[pr_item.name] = direct_qty + qty_from_po

	return invoiced_qty


def get_qty_invoiced_against_po_for_receipts(po_details: list) -> dict:
	"""Qty invoiced against the Purchase Order itself, leaving out debit notes that do not touch receipts."""
	purchase_invoice = frappe.qb.DocType("Purchase Invoice")
	purchase_invoice_item = frappe.qb.DocType("Purchase Invoice Item")

	query = (
		frappe.qb.from_(purchase_invoice_item)
		.inner_join(purchase_invoice)
		.on(purchase_invoice_item.parent == purchase_invoice.name)
		.select(purchase_invoice_item.po_detail, fn.Sum(purchase_invoice_item.qty))
		.where(
			(purchase_invoice_item.po_detail.isin(po_details))
			& ((purchase_invoice_item.pr_detail.isnull()) | (purchase_invoice_item.pr_detail == ""))
			& (purchase_invoice.docstatus == 1)
			& (purchase_invoice.update_stock == 0)
			& updates_receipt_billing(purchase_invoice)
		)
		.groupby(purchase_invoice_item.po_detail)
	)

	return frappe._dict(query.run())


def set_amount_difference_with_purchase_invoice(pr_doc, items: list) -> None:
	billed_qty_amt = get_billed_qty_amount_against_purchase_receipt([item.name for item in pr_doc.items])
	billed_qty_amt_based_on_po = get_billed_qty_amount_against_purchase_order(pr_doc)

	for item in items:
		adjusted_amt = 0.0

		if (
			item.billed_amt is not None
			and item.amount is not None
			and (billed_qty_amt.get(item.name) or billed_qty_amt_based_on_po.get(item.purchase_order_item))
		):
			qty = None
			if billed_qty_amt.get(item.name):
				qty = billed_qty_amt.get(item.name).get("qty")

			if not qty and billed_qty_amt_based_on_po.get(item.purchase_order_item):
				if item.qty < billed_qty_amt_based_on_po.get(item.purchase_order_item)["qty"]:
					qty = item.qty
				else:
					qty = billed_qty_amt_based_on_po.get(item.purchase_order_item)["qty"]

				billed_qty_amt_based_on_po[item.purchase_order_item]["qty"] -= qty

			billed_amt = item.billed_amt
			if billed_qty_amt.get(item.name):
				billed_amt = flt(billed_qty_amt.get(item.name).get("amount"))
			elif billed_qty_amt_based_on_po.get(item.purchase_order_item):
				total_billed_qty = billed_qty_amt_based_on_po.get(item.purchase_order_item).get("qty") + qty

				if total_billed_qty:
					billed_amt = flt(
						flt(billed_qty_amt_based_on_po.get(item.purchase_order_item).get("amount"))
						* (qty / total_billed_qty)
					)
				else:
					billed_amt = 0.0

				# Reduce billed amount based on PO for next iterations
				billed_qty_amt_based_on_po[item.purchase_order_item]["amount"] -= billed_amt

			if qty:
				adjusted_amt = flt(billed_amt / qty) * item.qty - flt(item.base_net_amount)

		adjusted_amt = flt(adjusted_amt, item.precision("amount"))
		item.db_set("amount_difference_with_purchase_invoice", adjusted_amt, update_modified=False)


def get_billed_qty_amount_against_purchase_receipt(pr_names: list, billing_only: bool = False) -> dict:
	"""`billing_only` leaves out debit notes that do not update the receipt's billing."""
	if not pr_names:
		return frappe._dict()

	parent_table = frappe.qb.DocType("Purchase Invoice")
	table = frappe.qb.DocType("Purchase Invoice Item")
	is_debit_note = is_invoice_debit_note(parent_table, table)
	query = (
		frappe.qb.from_(parent_table)
		.inner_join(table)
		.on(parent_table.name == table.parent)
		.select(
			table.pr_detail,
			fn.Sum(table.base_net_amount).as_("amount"),
			fn.Sum(Case().when(is_debit_note, 0).else_(table.qty)).as_("qty"),
			fn.Sum(Case().when(is_debit_note, -table.qty).else_(0)).as_("debit_note_qty"),
		)
		.where((table.pr_detail.isin(pr_names)) & (table.docstatus == 1))
		.groupby(table.pr_detail)
	)
	if billing_only:
		query = query.where(updates_receipt_billing(parent_table))
	invoice_data = query.run(as_dict=1)

	billed_qty_amt = frappe._dict(
		(row.pr_detail, {"amount": flt(row.amount), "qty": flt(row.qty)}) for row in invoice_data
	)
	debit_note_qty = {row.pr_detail: flt(row.debit_note_qty) for row in invoice_data if row.debit_note_qty}
	if debit_note_qty:
		returned_qty = get_returned_qty_left_for_invoice_debit_notes(list(debit_note_qty))
		for pr_detail, qty in debit_note_qty.items():
			billed = billed_qty_amt[pr_detail]
			billed["qty"] -= min(qty, flt(returned_qty.get(pr_detail)))
			# drop float residue, keep every other qty exact
			if not flt(billed["qty"], 9):
				billed["qty"] = 0

	return billed_qty_amt


def updates_receipt_billing(invoice):
	"""Invoices that count as billing of a receipt: debit notes count only with Update Billed Amount in Purchase Receipt."""
	return (invoice.is_return == 0) | (invoice.update_billed_amount_in_purchase_receipt == 1)


def is_invoice_debit_note(invoice, invoice_item):
	return (
		(invoice.is_return == 1)
		& (invoice.update_stock == 0)
		& invoice_item.purchase_invoice_item.isnotnull()
		& (invoice_item.purchase_invoice_item != "")
	)


def get_returned_qty_left_for_invoice_debit_notes(pr_names):
	receipt = frappe.qb.DocType("Purchase Receipt")
	return_item = frappe.qb.DocType("Purchase Receipt Item")
	receipt_item = frappe.qb.DocType("Purchase Receipt Item").as_("receipt_item")
	invoice_item = frappe.qb.DocType("Purchase Invoice Item")
	billed_on_returns = frappe._dict(
		frappe.qb.from_(invoice_item)
		.inner_join(return_item)
		.on(return_item.name == invoice_item.pr_detail)
		.inner_join(receipt)
		.on(receipt.name == return_item.parent)
		.inner_join(receipt_item)
		.on(receipt_item.name == return_item.purchase_receipt_item)
		.select(
			return_item.purchase_receipt_item,
			fn.Sum(fn.Abs(invoice_item.qty) * invoice_item.conversion_factor)
			/ receipt_item.conversion_factor,
		)
		.where(
			(return_item.purchase_receipt_item.isin(pr_names))
			& (receipt.is_return == 1)
			& (receipt.docstatus == 1)
			& (return_item.return_qty_from_rejected_warehouse == 0)
			& (invoice_item.docstatus == 1)
		)
		.groupby(return_item.purchase_receipt_item, receipt_item.conversion_factor)
		.run()
	)

	return {
		pr_detail: max(flt(qty) - flt(billed_on_returns.get(pr_detail)), 0)
		for pr_detail, qty in get_returned_qty_of_rows(pr_names).items()
	}


def update_landed_cost_of_returned_receipts(return_receipts, update_modified=True):
	if not frappe.db.get_single_value("Buying Settings", "set_landed_cost_based_on_purchase_invoice_rate"):
		return

	for pr in get_returned_receipts_with_invoice_debit_notes(return_receipts):
		update_billing_percentage(
			frappe.get_lazy_doc("Purchase Receipt", pr),
			update_modified=update_modified,
			adjust_incoming_rate=True,
		)


def get_returned_receipts_with_invoice_debit_notes(return_receipts):
	if not return_receipts:
		return []

	receipt = frappe.qb.DocType("Purchase Receipt")
	return_item = frappe.qb.DocType("Purchase Receipt Item")
	invoice = frappe.qb.DocType("Purchase Invoice")
	invoice_item = frappe.qb.DocType("Purchase Invoice Item")
	return (
		frappe.qb.from_(receipt)
		.inner_join(return_item)
		.on(return_item.parent == receipt.name)
		.inner_join(invoice_item)
		.on(invoice_item.pr_detail == return_item.purchase_receipt_item)
		.inner_join(invoice)
		.on(invoice.name == invoice_item.parent)
		.select(receipt.return_against)
		.distinct()
		.where(
			(receipt.name.isin(list(return_receipts)))
			& (receipt.is_return == 1)
			& (return_item.purchase_receipt_item != "")
			& (invoice_item.docstatus == 1)
			& is_invoice_debit_note(invoice, invoice_item)
		)
		.run(pluck=True)
	)


def get_billed_qty_amount_against_purchase_order(pr_doc):
	po_names = list(
		set(
			[
				d.purchase_order_item
				for d in pr_doc.items
				if d.purchase_order_item and not d.purchase_invoice_item
			]
		)
	)

	invoice_data_po_based = frappe._dict()
	if po_names:
		parent_table = frappe.qb.DocType("Purchase Invoice")
		table = frappe.qb.DocType("Purchase Invoice Item")

		query = (
			frappe.qb.from_(parent_table)
			.inner_join(table)
			.on(parent_table.name == table.parent)
			.select(
				table.po_detail,
				fn.Sum(table.qty).as_("qty"),
				fn.Sum(table.base_net_amount).as_("amount"),
			)
			.where((table.po_detail.isin(po_names)) & (table.docstatus == 1) & (table.pr_detail.isnull()))
			.groupby(table.po_detail)
		)

		invoice_data = query.run(as_dict=1)
		if not invoice_data:
			return frappe._dict()

		for row in invoice_data:
			if row.po_detail not in invoice_data_po_based:
				invoice_data_po_based[row.po_detail] = {"amount": 0, "qty": 0}

			invoice_data_po_based[row.po_detail]["amount"] += flt(row.amount)
			invoice_data_po_based[row.po_detail]["qty"] += flt(row.qty)

	return invoice_data_po_based


def adjust_incoming_rate_for_pr(doc):
	doc.update_valuation_rate(reset_outgoing_rate=False)

	for item in doc.get("items"):
		item.db_update()

	if doc.doctype == "Purchase Receipt":
		doc.enable_recalculate_rate_in_sles()

	doc.repost_future_sle_and_gle(force=True)


def get_item_wise_returned_qty(pr_doc):
	return get_returned_qty_of_rows([d.name for d in pr_doc.items])


def get_returned_qty_of_rows(items):
	"""Qty returned per Purchase Receipt Item, in the receipt row's UOM."""
	if not items:
		return frappe._dict()

	receipt = frappe.qb.DocType("Purchase Receipt")
	return_item = frappe.qb.DocType("Purchase Receipt Item")
	receipt_item = frappe.qb.DocType("Purchase Receipt Item").as_("receipt_item")

	return frappe._dict(
		frappe.qb.from_(return_item)
		.inner_join(receipt)
		.on(receipt.name == return_item.parent)
		.inner_join(receipt_item)
		.on(receipt_item.name == return_item.purchase_receipt_item)
		.select(
			return_item.purchase_receipt_item,
			fn.Sum(fn.Abs(return_item.qty) * return_item.conversion_factor) / receipt_item.conversion_factor,
		)
		.where(
			(receipt.docstatus == 1)
			& (receipt.is_return == 1)
			& (return_item.purchase_receipt_item.isin(items))
			& (return_item.return_qty_from_rejected_warehouse == 0)
		)
		.groupby(return_item.purchase_receipt_item, receipt_item.conversion_factor)
		.run()
	)


@frappe.whitelist()
def make_purchase_invoice(
	source_name: str | None, target_doc: str | dict | Document | None = None, args: dict | str | None = None
):
	if args is None:
		args = {}
	if isinstance(args, str):
		args = json.loads(args)

	from erpnext.accounts.party import get_payment_terms_template

	doc = frappe.get_doc("Purchase Receipt", source_name)
	if doc.status == "Closed":
		frappe.throw(_("Purchase Receipt {0} is closed and cannot be invoiced").format(frappe.bold(doc.name)))

	returned_qty_map = get_item_wise_returned_qty(doc)
	invoiced_qty_map = get_invoiced_qty_map(source_name)
	for ref, qty in get_qty_already_mapped(target_doc, "pr_detail").items():
		invoiced_qty_map[ref] = invoiced_qty_map.get(ref, 0) + qty

	def set_missing_values(source, target):
		if len(target.get("items")) == 0:
			frappe.throw(_("All items have already been Invoiced/Returned"))

		set_internal_sales_invoice_references(source, target)
		doc = frappe.get_doc(target)
		doc.payment_terms_template = get_payment_terms_template(source.supplier, "Supplier", source.company)
		doc.run_method("onload")
		doc.run_method("set_missing_values")

		if args and args.get("merge_taxes"):
			merge_taxes(source, doc)

		doc.run_method("calculate_taxes_and_totals")
		doc.set_payment_schedule()

	def update_item(source_doc, target_doc, source_parent):
		target_doc.qty, returned_qty = get_pending_qty(source_doc)
		target_doc.rejected_qty = 0
		target_doc.stock_qty = flt(target_doc.qty) * flt(
			target_doc.conversion_factor, target_doc.precision("conversion_factor")
		)
		returned_qty_map[source_doc.name] = returned_qty
		target_doc._old_name = source_doc.name

	def get_pending_qty(item_row):
		qty = item_row.qty
		if frappe.db.get_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"):
			qty = item_row.received_qty

		pending_qty = qty - invoiced_qty_map.get(item_row.name, 0)

		if frappe.db.get_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice"):
			return pending_qty, 0

		returned_qty = flt(returned_qty_map.get(item_row.name, 0))
		if returned_qty:
			if returned_qty >= pending_qty:
				pending_qty = 0
				returned_qty -= pending_qty
			else:
				pending_qty -= returned_qty
				returned_qty = 0

		return pending_qty, returned_qty

	def select_item(d):
		filtered_items = args.get("filtered_children", [])
		child_filter = d.name in filtered_items if filtered_items else True
		return child_filter

	doclist = get_mapped_doc(
		"Purchase Receipt",
		source_name,
		{
			"Purchase Receipt": {
				"doctype": "Purchase Invoice",
				"field_map": {
					"supplier_warehouse": "supplier_warehouse",
					"is_return": "is_return",
					"bill_date": "bill_date",
				},
				"validation": {
					"docstatus": ["=", 1],
				},
			},
			"Purchase Receipt Item": {
				"doctype": "Purchase Invoice Item",
				"field_map": {
					"name": "pr_detail",
					"parent": "purchase_receipt",
					"qty": "received_qty",
					"purchase_order_item": "po_detail",
					"purchase_order": "purchase_order",
					"is_fixed_asset": "is_fixed_asset",
					"asset_location": "asset_location",
					"asset_category": "asset_category",
					"wip_composite_asset": "wip_composite_asset",
				},
				"postprocess": update_item,
				"filter": lambda d: (
					get_pending_qty(d)[0] <= 0 if not doc.get("is_return") else get_pending_qty(d)[0] >= 0
				),
				"condition": select_item,
			},
			"Purchase Taxes and Charges": {
				"doctype": "Purchase Taxes and Charges",
				"reset_value": not (args and args.get("merge_taxes")),
				"ignore": args.get("merge_taxes") if args else 0,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


def set_internal_sales_invoice_references(purchase_receipt, purchase_invoice):
	"""Link an internal transfer's rows to the Sales Invoice rows that bill their Delivery Note rows."""
	if purchase_receipt.is_return or not purchase_receipt.is_internal_transfer():
		return

	dn_detail_by_pr_detail = {row.name: row.delivery_note_item for row in purchase_receipt.items}
	sales_invoice_items = get_sales_invoice_items(list(filter(None, dn_detail_by_pr_detail.values())))
	sales_invoices = set()
	for row in purchase_invoice.items:
		if sales_invoice_item := sales_invoice_items.get(dn_detail_by_pr_detail.get(row.pr_detail)):
			row.sales_invoice_item = sales_invoice_item.name
			sales_invoices.add(sales_invoice_item.parent)

	# with items from several receipts, all must belong to one Sales Invoice
	if purchase_invoice.inter_company_invoice_reference:
		sales_invoices.add(purchase_invoice.inter_company_invoice_reference)
	purchase_invoice.inter_company_invoice_reference = (
		sales_invoices.pop() if len(sales_invoices) == 1 else None
	)


def get_sales_invoice_items(delivery_note_items: list) -> dict:
	"""Submitted Sales Invoice row of each Delivery Note row billed by exactly one."""
	if not delivery_note_items:
		return {}

	dn_details_by_si_detail = defaultdict(list)
	for si_detail, dn_detail in frappe.get_all(
		"Delivery Note Item",
		filters={"name": ["in", delivery_note_items], "si_detail": ["is", "set"]},
		fields=["si_detail", "name"],
		as_list=True,
	):
		dn_details_by_si_detail[si_detail].append(dn_detail)

	items_by_dn_detail = defaultdict(list)
	for item in frappe.get_all(
		"Sales Invoice Item",
		filters={"docstatus": 1, "qty": [">", 0]},
		or_filters={"dn_detail": ["in", delivery_note_items], "name": ["in", list(dn_details_by_si_detail)]},
		fields=["name", "parent", "dn_detail"],
	):
		for dn_detail in [item.dn_detail] if item.dn_detail else dn_details_by_si_detail[item.name]:
			items_by_dn_detail[dn_detail].append(item)

	return {dn_detail: items[0] for dn_detail, items in items_by_dn_detail.items() if len(items) == 1}


def get_invoiced_qty_map(purchase_receipt):
	"""returns a map: {pr_detail: invoiced_qty}, leaving out returns that do not touch the receipt"""
	invoiced_qty_map = {}

	for pr_detail, qty in frappe.db.sql(
		"""select pi_item.pr_detail, pi_item.qty from `tabPurchase Invoice Item` pi_item
		inner join `tabPurchase Invoice` pi on pi.name = pi_item.parent
		where pi_item.purchase_receipt=%s and pi_item.docstatus=1
		and (pi.is_return = 0 or pi.update_billed_amount_in_purchase_receipt = 1)""",
		purchase_receipt,
	):
		if not invoiced_qty_map.get(pr_detail):
			invoiced_qty_map[pr_detail] = 0
		invoiced_qty_map[pr_detail] += qty

	return invoiced_qty_map


@frappe.whitelist()
def make_purchase_return_against_rejected_warehouse(source_name):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("Purchase Receipt", source_name, return_against_rejected_qty=True)


@frappe.whitelist()
def make_purchase_return(source_name, target_doc=None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("Purchase Receipt", source_name, target_doc)


@frappe.whitelist()
def update_purchase_receipt_status(docname: str, status: str):
	pr = frappe.get_lazy_doc("Purchase Receipt", docname, check_permission="submit")
	if pr.docstatus != 1:
		frappe.throw(_("Only a submitted Purchase Receipt can be closed or reopened"))

	pr.update_status(status)


@frappe.whitelist()
def make_stock_entry(source_name, target_doc=None):
	def set_missing_values(source, target):
		target.stock_entry_type = "Material Transfer"
		target.purpose = "Material Transfer"
		target.set_missing_values()

	def update_item(source_doc, target_doc, source_parent):
		if source_doc.serial_and_batch_bundle:
			serial_nos = get_serial_nos_from_bundle(source_doc.serial_and_batch_bundle)
			if serial_nos:
				serial_nos = "\n".join(serial_nos)

			batches = get_batches_from_bundle(source_doc.serial_and_batch_bundle)
			if batches:
				if len(batches) == 1:
					target_doc.use_serial_batch_fields = 1
					target_doc.batch_no = next(iter(batches))
				elif not serial_nos:
					cls_obj = SerialBatchCreation(
						{
							"type_of_transaction": "Outward",
							"serial_and_batch_bundle": source_doc.serial_and_batch_bundle,
							"item_code": source_doc.item_code,
							"warehouse": source_doc.warehouse,
						}
					)

					cls_obj.duplicate_package()

					target_doc.serial_and_batch_bundle = cls_obj.serial_and_batch_bundle

			if serial_nos:
				target_doc.use_serial_batch_fields = 1
				target_doc.serial_no = serial_nos

	doclist = get_mapped_doc(
		"Purchase Receipt",
		source_name,
		{
			"Purchase Receipt": {
				"doctype": "Stock Entry",
			},
			"Purchase Receipt Item": {
				"doctype": "Stock Entry Detail",
				"field_map": {
					"warehouse": "s_warehouse",
					"parent": "reference_purchase_receipt",
					"batch_no": "batch_no",
				},
				"postprocess": update_item,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


@frappe.whitelist()
def make_inter_company_delivery_note(source_name, target_doc=None):
	return make_inter_company_transaction("Purchase Receipt", source_name, target_doc)


@erpnext.allow_regional
def update_regional_gl_entries(gl_list, doc):
	return


@frappe.whitelist()
def make_lcv(doctype, docname):
	# `doctype` is caller-supplied and reaches get_value() as the doctype; only these two carry the fields read below
	if doctype not in ("Purchase Receipt", "Purchase Invoice"):
		frappe.throw(_("Invalid document type"), frappe.PermissionError)

	# Authorise the source document, not the Landed Cost Voucher: LCV create is Stock Manager alone,
	# while the roles pressing this button are those who can read the receipt or invoice.
	frappe.has_permission(doctype, doc=docname, throw=True)

	landed_cost_voucher = frappe.new_doc("Landed Cost Voucher")

	details = frappe.db.get_value(doctype, docname, ["supplier", "company", "base_grand_total"], as_dict=1)

	landed_cost_voucher.company = details.company

	landed_cost_voucher.append(
		"purchase_receipts",
		{
			"receipt_document_type": doctype,
			"receipt_document": docname,
			"grand_total": details.base_grand_total,
			"supplier": details.supplier,
		},
	)

	landed_cost_voucher.get_items_from_purchase_receipts()

	return landed_cost_voucher.as_dict()


def post_provisional_gl_entry(
	doc, item, gl_entries, posting_date, provisional_account, reverse=0, item_amount=None, pr_detail=None
):
	credit_currency = get_account_currency(provisional_account)
	expense_account = item.expense_account
	debit_currency = get_account_currency(item.expense_account)
	remarks = doc.get("remarks") or _("Accounting Entry for Service")
	multiplication_factor = 1
	amount = item.base_amount

	if reverse:
		multiplication_factor = -1
		# Post reverse entry for previously posted amount
		amount = item_amount
		expense_account = frappe.db.get_value(
			"Purchase Receipt Item", {"name": pr_detail or item.get("pr_detail")}, ["expense_account"]
		)

	doc.add_gl_entry(
		gl_entries=gl_entries,
		account=provisional_account,
		cost_center=item.cost_center,
		debit=0.0,
		credit=multiplication_factor * amount,
		remarks=remarks,
		against_account=expense_account,
		account_currency=credit_currency,
		project=item.project,
		voucher_detail_no=item.name,
		item=item,
		posting_date=posting_date,
	)

	doc.add_gl_entry(
		gl_entries=gl_entries,
		account=expense_account,
		cost_center=item.cost_center,
		debit=multiplication_factor * amount,
		credit=0.0,
		remarks=remarks,
		against_account=provisional_account,
		account_currency=debit_currency,
		project=item.project,
		voucher_detail_no=item.name,
		item=item,
		posting_date=posting_date,
	)


def get_order_billing_provisional_reversals(invoice) -> dict:
	items = [d for d in invoice.items if d.po_detail and not d.pr_detail]
	if not items:
		return {}

	receipt_rows = get_provisional_receipt_rows(invoice.company, {d.po_detail for d in items})
	if not receipt_rows:
		return {}

	unreversed_qty = get_unreversed_receipt_qty(receipt_rows, invoice)
	posted = get_posted_provision(receipt_rows, invoice)
	factors = get_posted_to_replayed_factors(receipt_rows, unreversed_qty, posted)
	reversals = {}
	for item in items:
		rows = receipt_rows.get(item.po_detail)
		if not rows:
			continue

		if flt(item.qty) < 0:
			allocations = release_receipt_rows(rows, unreversed_qty, -flt(item.qty))
			factor = get_restore_factor(item, allocations, posted, factors[item.po_detail])
		else:
			allocations = allocate_receipt_rows(rows, unreversed_qty, flt(item.qty))
			factor = factors[item.po_detail].open

		reversals[item.name] = [(row, qty * factor) for row, qty in allocations if flt(qty * factor, 9)]

	return reversals


def get_posted_to_replayed_factors(receipt_rows, unreversed_qty, posted) -> dict:
	factors = {}
	for po_detail, rows in receipt_rows.items():
		replayed_open = sum(max(unreversed_qty[row.name], 0) * get_unit_amount(row) for row in rows)
		replayed_reversal = sum(
			(flt(row.kept_qty) - unreversed_qty[row.name]) * get_unit_amount(row) for row in rows
		)
		reversed_amount = flt(posted.reversed.get(po_detail))
		factors[po_detail] = frappe._dict(
			open=get_ratio(flt(posted.booked.get(po_detail)) - reversed_amount, replayed_open),
			reversed=get_ratio(reversed_amount, replayed_reversal),
		)

	return factors


def get_restore_factor(item, allocations, posted, factors) -> float:
	original = posted.invoice_rows.get(item.purchase_invoice_item)
	if not original or not flt(original.qty):
		return factors.reversed

	returned_share = min(1, -flt(item.qty) / flt(original.qty))
	return get_ratio(original.reversed * returned_share, -get_reversal_amount(allocations))


def get_ratio(posted_amount, replayed_amount) -> float:
	if flt(posted_amount, 9) <= 0 or flt(replayed_amount, 9) <= 0:
		return 0.0

	return flt(posted_amount / replayed_amount, 9)


def get_unit_amount(row) -> float:
	return flt(row.rate) * flt(row.conversion_rate)


def get_reversal_amount(allocations) -> float:
	return sum(flt(qty) * get_unit_amount(row) for row, qty in allocations)


def get_posted_provision(receipt_rows, invoice) -> frappe._dict:
	booking_rows = {row.name: po_detail for po_detail, rows in receipt_rows.items() for row in rows}
	booking_rows.update(get_receipt_return_rows(booking_rows))
	other_rows = get_other_invoice_rows(booking_rows, invoice)
	booking_rows.update({name: row.po_detail for name, row in other_rows.items() if row.pr_detail})
	invoice_rows = {name: row for name, row in other_rows.items() if not row.pr_detail}

	accounts = {row.provisional_expense_account for rows in receipt_rows.values() for row in rows}
	balances = get_provisional_balances([*booking_rows, *invoice_rows], accounts, invoice)
	posted = frappe._dict(booked={}, reversed={}, invoice_rows=invoice_rows)
	for name, po_detail in booking_rows.items():
		posted.booked[po_detail] = flt(posted.booked.get(po_detail)) + flt(balances.get(name))

	for po_detail, amount in get_own_receipt_row_reversals(invoice, receipt_rows).items():
		posted.booked[po_detail] = flt(posted.booked.get(po_detail)) - amount

	for name, row in invoice_rows.items():
		row.reversed = -flt(balances.get(name))
		posted.reversed[row.po_detail] = flt(posted.reversed.get(row.po_detail)) + row.reversed

	return posted


def get_own_receipt_row_reversals(invoice, receipt_rows) -> dict:
	if cint(invoice.docstatus) != 1:
		return {}

	rows = {row.name: (po_detail, row) for po_detail, po_rows in receipt_rows.items() for row in po_rows}
	reversals = {}
	for item in invoice.items:
		if item.pr_detail not in rows:
			continue

		po_detail, row = rows[item.pr_detail]
		amount = min(flt(item.qty), flt(row.qty)) * get_unit_amount(row)
		reversals[po_detail] = flt(reversals.get(po_detail)) + amount

	return reversals


def get_receipt_return_rows(booking_rows) -> dict:
	return_rows = frappe.get_all(
		"Purchase Receipt Item",
		filters={"purchase_receipt_item": ("in", list(booking_rows)), "docstatus": 1},
		fields=["name", "purchase_receipt_item"],
	)
	return {row.name: booking_rows[row.purchase_receipt_item] for row in return_rows}


def get_other_invoice_rows(booking_rows, invoice) -> dict:
	pi = frappe.qb.DocType("Purchase Invoice")
	pi_item = frappe.qb.DocType("Purchase Invoice Item")
	rows = (
		frappe.qb.from_(pi_item)
		.join(pi)
		.on(pi.name == pi_item.parent)
		.select(pi_item.name, pi_item.qty, pi_item.pr_detail, pi_item.po_detail)
		.where(
			(pi.docstatus == 1)
			& (pi.name != invoice.name)
			& (
				(pi_item.pr_detail.isin(list(booking_rows)))
				| (pi_item.po_detail.isin(set(booking_rows.values())))
			)
		)
	).run(as_dict=True)

	for row in rows:
		row.po_detail = booking_rows.get(row.pr_detail) or row.po_detail

	return {row.name: row for row in rows}


def get_provisional_balances(names, accounts, invoice) -> dict:
	gle = frappe.qb.DocType("GL Entry")
	return frappe._dict(
		frappe.qb.from_(gle)
		.select(gle.voucher_detail_no, Sum(gle.credit - gle.debit))
		.where(
			(gle.voucher_detail_no.isin(names))
			& (gle.account.isin(accounts))
			& (gle.is_cancelled == 0)
			& (gle.voucher_no != invoice.name)
		)
		.groupby(gle.voucher_detail_no)
		.run()
	)


def get_provisional_receipt_rows(company, po_details) -> dict:
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")
	rows = (
		frappe.qb.from_(pr_item)
		.join(pr)
		.on(pr.name == pr_item.parent)
		.select(
			pr_item.name,
			pr_item.purchase_order_item,
			pr_item.qty,
			pr_item.rate,
			pr_item.provisional_expense_account,
			pr.conversion_rate,
		)
		.where((pr_item.purchase_order_item.isin(po_details)) & (pr.docstatus == 1) & (pr.is_return == 0))
		.orderby(pr.posting_date)
		.orderby(pr.posting_time)
		.orderby(pr.creation)
	).run(as_dict=True)

	default_account = frappe.get_cached_value("Company", company, "default_provisional_account")
	for row in rows:
		row.provisional_expense_account = row.provisional_expense_account or default_account

	return group_rows_with_provisional_entries(rows)


def group_rows_with_provisional_entries(rows) -> dict:
	if not rows:
		return {}

	gle = frappe.qb.DocType("GL Entry")
	rows_with_entries = set(
		(
			frappe.qb.from_(gle)
			.select(gle.voucher_detail_no)
			.distinct()
			.where(
				(gle.voucher_type == "Purchase Receipt")
				& (gle.voucher_detail_no.isin([d.name for d in rows]))
				& (gle.account.isin({d.provisional_expense_account for d in rows}))
				& (gle.is_cancelled == 0)
			)
		).run(pluck=True)
	)

	grouped = {}
	for row in rows:
		if row.name in rows_with_entries:
			grouped.setdefault(row.purchase_order_item, []).append(row)

	return grouped


def get_unreversed_receipt_qty(receipt_rows, invoice) -> dict:
	rows = [row for po_rows in receipt_rows.values() for row in po_rows]
	names = [d.name for d in rows]
	billed_qty = get_invoiced_qty("pr_detail", names)
	returned_qty = get_returned_receipt_qty(names)
	for d in rows:
		d.kept_qty = flt(d.qty) + flt(returned_qty.get(d.name)) - flt(billed_qty.get(d.name))

	unreversed_qty = {d.name: d.kept_qty for d in rows}
	order_billed_qty = get_invoiced_qty("po_detail", list(receipt_rows), invoice)
	for po_detail, po_rows in receipt_rows.items():
		allocate_receipt_rows(po_rows, unreversed_qty, flt(order_billed_qty.get(po_detail)))

	return unreversed_qty


def get_returned_receipt_qty(names) -> dict:
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")
	return frappe._dict(
		frappe.qb.from_(pr_item)
		.join(pr)
		.on(pr.name == pr_item.parent)
		.select(pr_item.purchase_receipt_item, Sum(pr_item.qty))
		.where((pr_item.purchase_receipt_item.isin(names)) & (pr.docstatus == 1) & (pr.is_return == 1))
		.groupby(pr_item.purchase_receipt_item)
		.run()
	)


def get_invoiced_qty(fieldname, names, invoice=None) -> dict:
	pi = frappe.qb.DocType("Purchase Invoice")
	pi_item = frappe.qb.DocType("Purchase Invoice Item")
	query = (
		frappe.qb.from_(pi_item)
		.join(pi)
		.on(pi.name == pi_item.parent)
		.select(pi_item[fieldname], Sum(pi_item.qty))
		.where((pi_item[fieldname].isin(names)) & (pi.docstatus == 1))
		.groupby(pi_item[fieldname])
	)

	if invoice:
		query = query.where((IfNull(pi_item.pr_detail, "") == "") & (pi.name != invoice.name))

	return frappe._dict(query.run())


def allocate_receipt_rows(rows, unreversed_qty, qty) -> list:
	allocations = []
	for row in rows:
		if qty <= 0:
			break

		allocated_qty = min(qty, unreversed_qty[row.name])
		if allocated_qty > 0:
			allocations.append((row, allocated_qty))
			unreversed_qty[row.name] -= allocated_qty
			qty -= allocated_qty

	return allocations


def release_receipt_rows(rows, unreversed_qty, qty) -> list:
	allocations = []
	for row in reversed(rows):
		if qty <= 0:
			break

		released_qty = min(qty, flt(row.kept_qty) - unreversed_qty[row.name])
		if released_qty > 0:
			allocations.append((row, -released_qty))
			unreversed_qty[row.name] += released_qty
			qty -= released_qty

	return allocations
