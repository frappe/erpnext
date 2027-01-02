# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from functools import cached_property

import frappe
from frappe import _
from frappe.query_builder.functions import CombineDatetime, IfNull, Sum
from frappe.utils import cint, flt, get_datetime

import erpnext
from erpnext.accounts.default_accounts import (
	ASSET_RECEIVED_BUT_NOT_BILLED,
	COST_OF_GOODS_SOLD,
	EXCHANGE_GAIN_LOSS,
	STOCK_RECEIVED_BUT_NOT_BILLED,
	get_default_account,
)
from erpnext.accounts.general_ledger import process_gl_map
from erpnext.accounts.utils import get_account_currency
from erpnext.stock import get_warehouse_account
from erpnext.stock.services.base_stock_gl_composer import BaseStockGLComposer
from erpnext.stock.utils import get_combine_datetime


class PurchaseReceiptGLComposer(BaseStockGLComposer):
	"""GL composer for Purchase Receipt.

	Builds GL entries for stock/asset inward, taxes, purchase expense, and
	regional adjustments. Does not delegate to the base stock GL loop —
	PR has its own per-item logic (provisional accounting, fixed assets, LCV,
	sub-contracting, divisional loss).
	"""

	def compose(
		self,
		inventory_account_map: dict | None = None,
		via_landed_cost_voucher: bool = False,
	) -> list:
		gl_entries = []
		self._make_item_gl_entries(gl_entries, inventory_account_map)
		self._make_tax_gl_entries(gl_entries, via_landed_cost_voucher)
		self.doc.set_gl_entry_for_purchase_expense(gl_entries)

		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import update_regional_gl_entries

		update_regional_gl_entries(gl_entries, self.doc)

		return process_gl_map(gl_entries, from_repost=frappe.flags.through_repost_item_valuation)

	def _make_item_gl_entries(self, gl_entries: list, inventory_account_map: dict | None) -> None:
		from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import (
			get_purchase_document_details,
		)
		from erpnext.stock.doctype.landed_cost_voucher.landed_cost_voucher import (
			get_custom_dimension_overrides,
		)
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import get_stock_value_differences

		doc = self.doc
		provisional_accounting_for_non_stock_items = cint(
			frappe.db.get_value("Company", doc.company, "enable_provisional_accounting_for_non_stock_items")
		)

		exchange_rate_map, net_rate_map = get_purchase_document_details(doc)
		stock_value_differences = get_stock_value_differences(doc.name)
		rows_at_invoice_rate = get_rows_at_invoice_rate(doc, net_rate_map)
		stock_items = doc.get_stock_items()
		perpetual_inventory = erpnext.is_perpetual_inventory_enabled(doc.company)
		warehouse_with_no_account = []
		landed_cost_entries = doc.get_item_account_wise_lcv_entries()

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
				doc.get("is_return")
				and item.return_qty_from_rejected_warehouse
				and not doc.is_internal_transfer()
				and not frappe.db.get_single_value(
					"Buying Settings", "set_valuation_rate_for_rejected_materials"
				)
			):
				return 0.0

			account = stock_asset_rbnb
			if item.from_warehouse:
				_inv_dict = doc.get_inventory_account_dict(item, inventory_account_map, "from_warehouse")
				account = _inv_dict["account"]

			account_currency = get_account_currency(account)

			credit_amount = (
				flt(item.base_net_amount, item.precision("base_net_amount"))
				if account_currency == doc.company_currency
				else flt(item.net_amount, item.precision("net_amount"))
			)

			outgoing_amount = item.base_net_amount
			if doc.is_internal_transfer() and item.valuation_rate:
				outgoing_amount = -1 * flt(stock_value_differences.get((item.name, item.from_warehouse)))
				credit_amount = outgoing_amount
			elif (
				doc.get("is_return")
				and item.return_qty_from_rejected_warehouse
				and not doc.is_internal_transfer()
				and item.purchase_receipt_item
				and flt(frappe.db.get_value("Purchase Receipt Item", item.purchase_receipt_item, "qty"))
			):
				# A receipt with accepted qty credited its rejected stock qty at the net rate, without charges.
				outgoing_amount = flt(item.stock_qty) * flt(item.base_net_rate) / flt(item.conversion_factor)
				credit_amount = outgoing_amount

			if (
				item.get("rejected_qty")
				and item.item_code in stock_items
				and not doc.is_internal_transfer()
				and frappe.db.get_single_value("Buying Settings", "set_valuation_rate_for_rejected_materials")
			):
				outgoing_amount += flt(stock_value_differences.get((item.name, item.rejected_warehouse)))
				if not flt(item.qty):
					# Valuation charges are in the rejected stock value; the tax accounts are credited for them.
					outgoing_amount -= flt(item.item_tax_amount)
				credit_amount = outgoing_amount

			if item.is_fixed_asset:
				outgoing_amount = self.get_asset_cost_to_book(item)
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

				if d.get("purchase_invoice"):
					if (
						exchange_rate_map[item.purchase_invoice]
						and doc.conversion_rate != exchange_rate_map[item.purchase_invoice]
						and item.name in rows_at_invoice_rate
					):
						discrepancy_caused_by_exchange_rate_difference = flt(
							item.qty
							* item.net_rate
							* (exchange_rate_map[item.purchase_invoice] - doc.conversion_rate),
							item.precision("base_net_amount"),
						)

						self.add_gl_entry(
							gl_entries=gl_entries,
							account=account,
							cost_center=item.cost_center,
							debit=0.0,
							credit=discrepancy_caused_by_exchange_rate_difference,
							remarks=remarks,
							against_account=doc.supplier,
							account_currency=account_currency,
							project=item.project,
							item=item,
						)

						self.add_gl_entry(
							gl_entries=gl_entries,
							account=get_default_account(doc.company, EXCHANGE_GAIN_LOSS, required=True),
							cost_center=d.cost_center,
							debit=discrepancy_caused_by_exchange_rate_difference,
							credit=0.0,
							remarks=remarks,
							against_account=doc.supplier,
							account_currency=account_currency,
							project=item.project,
							item=item,
						)

			return outgoing_amount

		def make_landed_cost_gl_entries(item):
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
					if (entry.base_amount or account_currency != doc.company_currency)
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
					"Company", doc.company, "cost_center"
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

		for d in doc.get("items"):
			remarks = doc.get("remarks") or _("Accounting Entry for {0}").format(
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
				doc.add_provisional_gl_entry(
					d, gl_entries, doc.posting_date, d.get("provisional_expense_account")
				)
			elif flt(d.qty) and (flt(d.valuation_rate) or flt(stock_value_diff) or doc.is_return):
				if not (
					(perpetual_inventory and d.item_code in stock_items)
					or (
						d.is_fixed_asset
						and (
							self.asset_share_to_book[d.name]
							or flt(d.item_tax_amount)
							or flt(d.landed_cost_voucher_amount)
						)
					)
				):
					continue

				stock_asset_rbnb = (
					get_default_account(doc.company, ASSET_RECEIVED_BUT_NOT_BILLED, required=True)
					if d.is_fixed_asset
					else get_default_account(doc.company, STOCK_RECEIVED_BUT_NOT_BILLED, required=True)
				)
				if d.is_fixed_asset:
					stock_asset_account_name = d.expense_account
					stock_value_diff = (
						self.get_asset_cost_to_book(d)
						+ flt(d.item_tax_amount)
						+ flt(d.landed_cost_voucher_amount)
					)
				elif inventory_account := doc.get_inventory_account_dict(d, inventory_account_map):
					stock_asset_account_name = inventory_account["account"]

					supplier_warehouse_account = None
					supplier_warehouse_account_currency = None
					if doc.supplier_warehouse:
						supplier_warehouse_account = get_warehouse_account(
							frappe.get_cached_doc("Warehouse", doc.supplier_warehouse),
							raise_error=bool(flt(d.rm_supp_cost)),
						)
						if supplier_warehouse_account:
							supplier_warehouse_account_currency = get_account_currency(
								supplier_warehouse_account
							)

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

			# a non-stock item puts no rejected qty in stock
			if d.item_code in stock_items and self.has_booked_rejected_material(d):
				stock_asset_rbnb = (
					get_default_account(doc.company, ASSET_RECEIVED_BUT_NOT_BILLED, required=True)
					if d.is_fixed_asset
					else get_default_account(doc.company, STOCK_RECEIVED_BUT_NOT_BILLED, required=True)
				)

				stock_value_diff = flt(stock_value_differences.get((d.name, d.rejected_warehouse)))
				_inv_dict = doc.get_inventory_account_dict(d, inventory_account_map, "rejected_warehouse")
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

	@cached_property
	def asset_share_to_book(self) -> dict:
		return get_asset_share_to_book(self.doc)

	def get_asset_cost_to_book(self, item) -> float:
		return flt(
			flt(item.base_net_amount) * self.asset_share_to_book[item.name], item.precision("base_net_amount")
		)

	def is_rejected_material_valued(self) -> bool:
		"""Rejected material carries stock value when Buying Settings asks for it, and always on an
		internal transfer, where that value is credited out of the in-transit warehouse."""
		if self.doc.is_internal_transfer():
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

	def get_divisional_loss_account(self, item, stock_asset_rbnb):
		"""Account that absorbs the difference between the document value and the value actually
		booked into stock. For a Standard Cost item this difference is a purchase price variance
		(receipt rate vs standard rate), so it goes to the Purchase Price Variance account; for all
		other items it keeps the existing behaviour (default expense account, or the item's expense
		account on a return)."""
		from erpnext.stock.utils import get_valuation_method

		doc = self.doc
		if item.item_code and get_valuation_method(item.item_code, doc.company) == "Standard Cost":
			from erpnext.stock.doctype.item_standard_cost.item_standard_cost import (
				get_purchase_price_variance_account,
			)

			return get_purchase_price_variance_account(item.item_code, doc.company)

		loss_account = get_default_account(doc.company, COST_OF_GOODS_SOLD) or stock_asset_rbnb
		if doc.is_return and item.expense_account and item.expense_account != stock_asset_rbnb:
			loss_account = item.expense_account

		return loss_account

	def _make_tax_gl_entries(self, gl_entries: list, via_landed_cost_voucher: bool = False) -> None:
		doc = self.doc
		negative_expense_to_be_booked = sum([flt(d.item_tax_amount) for d in doc.get("items")])

		# Amount of each valuation charge actually capitalized into stock/asset valuation, keyed by
		# tax row name. This is what must be credited to each tax account - a non-stock item's share
		# of a spread-across-all-items charge is not capitalized, so it is excluded here.
		capitalized_valuation_tax = doc.get_capitalized_valuation_tax()

		valuation_tax = {}
		for tax in doc.get("taxes"):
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
			against_accounts = ", ".join([d.account for d in gl_entries if flt(d.debit) > 0])
			total_valuation_amount = sum(valuation_tax.values())
			amount_including_divisional_loss = negative_expense_to_be_booked
			i = 1
			for tax in doc.get("taxes"):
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
						remarks=doc.remarks or _("Accounting Entry for Stock"),
						against_account=against_accounts,
						item=tax,
					)

					i += 1


def get_asset_share_to_book(doc) -> dict:
	share = {row.name: 0 if row.purchase_invoice else 1 for row in doc.items if row.is_fixed_asset}
	rows = [row for row in doc.items if row.name in share and row.purchase_order_item and flt(row.stock_qty)]
	order_items = list({row.purchase_order_item for row in rows})
	invoiced_qty = get_asset_qty_invoiced_before_receipt(doc.company, order_items)
	if not invoiced_qty:
		return share

	received_qty = get_qty_received_before(doc, order_items)
	for row in rows:
		invoiced = flt(invoiced_qty.get(row.purchase_order_item))
		received = flt(received_qty.get(row.purchase_order_item))
		received_qty[row.purchase_order_item] = received + flt(row.stock_qty)
		if not row.purchase_invoice:
			qty_to_book = max(received + flt(row.stock_qty) - invoiced, 0) - max(received - invoiced, 0)
			share[row.name] = qty_to_book / flt(row.stock_qty)

	return share


def get_asset_qty_invoiced_before_receipt(company: str, order_items: list) -> dict:
	if not order_items:
		return {}

	invoice = frappe.qb.DocType("Purchase Invoice")
	invoice_item = frappe.qb.DocType("Purchase Invoice Item")
	return dict(
		frappe.qb.from_(invoice_item)
		.join(invoice)
		.on(invoice.name == invoice_item.parent)
		.select(invoice_item.po_detail, Sum(invoice_item.stock_qty))
		.where(invoice_item.po_detail.isin(order_items))
		.where(
			invoice_item.expense_account
			!= (get_default_account(company, ASSET_RECEIVED_BUT_NOT_BILLED) or "")
		)
		.where((invoice.is_return == 0) | (IfNull(invoice_item.pr_detail, "") == ""))
		.where((invoice.docstatus == 1) & (invoice.update_stock == 0))
		.groupby(invoice_item.po_detail)
		.run()
	)


def get_qty_received_before(doc, order_items: list) -> dict:
	receipt = frappe.qb.DocType("Purchase Receipt")
	receipt_item = frappe.qb.DocType("Purchase Receipt Item")
	return dict(
		frappe.qb.from_(receipt_item)
		.join(receipt)
		.on(receipt.name == receipt_item.parent)
		.select(receipt_item.purchase_order_item, Sum(receipt_item.stock_qty))
		.where(receipt_item.purchase_order_item.isin(order_items))
		.where((receipt.docstatus == 1) & is_posted_before(receipt, doc))
		.groupby(receipt_item.purchase_order_item)
		.run()
	)


def is_posted_before(receipt, doc):
	posted_on = CombineDatetime(receipt.posting_date, receipt.posting_time)
	doc_posted_on = get_combine_datetime(doc.posting_date, doc.posting_time)
	return (posted_on < doc_posted_on) | (
		(posted_on == doc_posted_on) & (receipt.creation < get_datetime(doc.creation))
	)


def rebook_later_asset_receipts(doc) -> None:
	order_items = [d.purchase_order_item for d in doc.items if d.is_fixed_asset and d.purchase_order_item]
	if invoiced_qty := get_asset_qty_invoiced_before_receipt(doc.company, order_items):
		rebook_asset_receipts(list(invoiced_qty), posted_after=doc)


def rebook_asset_receipts(order_items: list, posted_after=None) -> None:
	if not order_items:
		return

	receipt = frappe.qb.DocType("Purchase Receipt")
	receipt_item = frappe.qb.DocType("Purchase Receipt Item")
	query = (
		frappe.qb.from_(receipt_item)
		.join(receipt)
		.on(receipt.name == receipt_item.parent)
		.select(receipt.name)
		.distinct()
		.where(receipt_item.purchase_order_item.isin(order_items))
		.where(receipt.docstatus == 1)
	)
	if posted_after:
		query = query.where(receipt.name != posted_after.name).where(
			is_posted_before(receipt, posted_after).negate()
		)

	for name in query.run(pluck=True):
		receipt_doc = frappe.get_doc("Purchase Receipt", name)
		receipt_doc.docstatus = 2
		receipt_doc.make_gl_entries_on_cancel(from_repost=True)
		receipt_doc.docstatus = 1
		receipt_doc.make_gl_entries(from_repost=True)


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
