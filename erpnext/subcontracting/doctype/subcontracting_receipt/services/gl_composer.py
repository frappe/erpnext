# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe import _
from frappe.utils import flt

from erpnext.accounts.default_accounts import STOCK_ADJUSTMENT, get_default_account
from erpnext.accounts.general_ledger import process_gl_map
from erpnext.accounts.utils import get_account_currency
from erpnext.stock.services.base_stock_gl_composer import BaseStockGLComposer


class SubcontractingReceiptGLComposer(BaseStockGLComposer):
	"""GL composer for Subcontracting Receipt.

	Builds GL entries for accepted stock, service cost, supplier warehouse
	(raw materials), additional costs, LCV, and divisional loss.
	"""

	def compose(self, inventory_account_map: dict | None = None) -> list:
		import erpnext

		doc = self.doc
		if not erpnext.is_perpetual_inventory_enabled(doc.company):
			return []

		gl_entries = []
		self._make_item_gl_entries(gl_entries, inventory_account_map)
		self._make_item_gl_entries_for_lcv(gl_entries, inventory_account_map)

		return process_gl_map(gl_entries, from_repost=frappe.flags.through_repost_item_valuation)

	def _make_item_gl_entries(self, gl_entries: list, inventory_account_map: dict | None) -> None:
		doc = self.doc
		warehouse_with_no_account = []

		remarks = doc.get("remarks") or _("Accounting Entry for Stock")
		supplied_items_details = frappe._dict()
		for item in doc.supplied_items:
			supplied_items_details.setdefault(item.reference_name, []).append(
				frappe._dict(
					{
						"item_code": item.rm_item_code,
						"amount": item.amount,
						"expense_account": item.expense_account,
						"cost_center": item.cost_center,
					}
				)
			)

		received_qty_ratios = doc.get_received_qty_ratios_for_return(doc.get_rejected_return_rows())
		invoice_differences = doc.get_invoice_differences() or doc.get_returned_invoice_differences()
		co_product_share = doc.get_returned_allocated_per() if doc.is_return and invoice_differences else {}
		stock_value_diffs = self._get_stock_value_differences()
		for item in doc.items:
			if flt(item.rate) and flt(item.qty):
				_inv_dict = doc.get_inventory_account_dict(item, inventory_account_map)

				if _inv_dict.get("account"):
					stock_value_diff = stock_value_diffs.get((item.name, item.warehouse))

					self.add_gl_entry(
						gl_entries=gl_entries,
						account=_inv_dict["account"],
						cost_center=item.cost_center,
						debit=stock_value_diff,
						credit=0.0,
						remarks=remarks,
						against_account=item.expense_account,
						account_currency=_inv_dict["account_currency"],
						project=item.project,
						item=item,
					)

					# the stock value holds the service cost of rejected and lost units too
					if item.name in received_qty_ratios:
						service_qty = flt(item.qty) * received_qty_ratios[item.name]
					else:
						service_qty = doc.get_qty_for_costing(item)

					# the service's difference with its Purchase Invoice moves from the service account into stock
					invoice_difference = flt(invoice_differences.get(item.name))
					service_cost = flt(
						flt(item.service_cost_per_qty) * service_qty + invoice_difference,
						item.precision("amount"),
					)

					self.add_gl_entry(
						gl_entries=gl_entries,
						account=item.expense_account,
						cost_center=item.cost_center,
						debit=0.0,
						credit=flt(stock_value_diff) - service_cost,
						remarks=remarks,
						against_account=_inv_dict["account"],
						account_currency=get_account_currency(item.expense_account),
						project=item.project,
						item=item,
					)

					service_account = item.service_expense_account or item.expense_account
					self.add_gl_entry(
						gl_entries=gl_entries,
						account=service_account,
						cost_center=item.cost_center,
						debit=0.0,
						credit=service_cost,
						remarks=remarks,
						against_account=_inv_dict["account"],
						account_currency=get_account_currency(service_account),
						project=item.project,
						item=item,
					)

					receipt_amount = flt(item.amount)
					if doc.is_return:
						# the amount leaves out the invoice difference, and the co-products hold their share of it
						receipt_amount += (
							invoice_difference * (100 - flt(co_product_share.get(item.name))) / 100
						)
					if divisional_loss := flt(receipt_amount - stock_value_diff, item.precision("amount")):
						loss_account = get_default_account(doc.company, STOCK_ADJUSTMENT)

						# the receipt amount the ledger did not take into stock is a loss
						self.add_gl_entry(
							gl_entries=gl_entries,
							account=loss_account,
							cost_center=item.cost_center,
							debit=divisional_loss,
							credit=0.0,
							remarks=remarks,
							against_account=item.expense_account,
							account_currency=get_account_currency(loss_account),
							project=item.project,
							item=item,
						)
						self.add_gl_entry(
							gl_entries=gl_entries,
							account=item.expense_account,
							cost_center=item.cost_center,
							debit=0.0,
							credit=divisional_loss,
							remarks=remarks,
							against_account=loss_account,
							account_currency=get_account_currency(item.expense_account),
							project=item.project,
							item=item,
						)
				elif (
					item.warehouse not in warehouse_with_no_account
					or item.rejected_warehouse not in warehouse_with_no_account
				):
					warehouse_with_no_account.append(item.warehouse)

			self._make_supplied_items_gl_entries(
				gl_entries, item, supplied_items_details.get(item.name, []), inventory_account_map, remarks
			)

			if item.additional_cost_per_qty:
				self.add_gl_entry(
					gl_entries=gl_entries,
					account=item.expense_account,
					cost_center=doc.cost_center or doc.get_company_default("cost_center"),
					debit=flt(item.received_qty) * item.additional_cost_per_qty,
					credit=0.0,
					remarks=remarks,
					against_account=None,
					account_currency=get_account_currency(item.expense_account),
				)

		for row in doc.additional_costs:
			credit_amount = (
				flt(row.base_amount)
				if (row.base_amount or row.account_currency != doc.company_currency)
				else flt(row.amount)
			)

			self.add_gl_entry(
				gl_entries=gl_entries,
				account=row.expense_account,
				cost_center=doc.cost_center or doc.get_company_default("cost_center"),
				debit=0.0,
				credit=credit_amount,
				remarks=remarks,
				against_account=None,
				account_currency=get_account_currency(row.expense_account),
			)

		if warehouse_with_no_account:
			frappe.msgprint(
				_("No accounting entries for the following warehouses")
				+ ": \n"
				+ "\n".join(warehouse_with_no_account)
			)

	def _get_stock_value_differences(self) -> dict:
		"""Stock value difference of the receipt's SLEs keyed by (voucher_detail_no, warehouse)."""
		stock_value_diffs = {}
		for sle in frappe.get_all(
			"Stock Ledger Entry",
			filters={
				"voucher_type": "Subcontracting Receipt",
				"voucher_no": self.doc.name,
				"is_cancelled": 0,
			},
			fields=["voucher_detail_no", "warehouse", "stock_value_difference"],
		):
			stock_value_diffs.setdefault((sle.voucher_detail_no, sle.warehouse), sle.stock_value_difference)
		return stock_value_diffs

	def _make_supplied_items_gl_entries(
		self, gl_entries: list, item, supplied_items: list, inventory_account_map: dict | None, remarks: str
	) -> None:
		"""Credit the supplier warehouse for consumed raw materials, also when the row has no accepted qty."""
		for rm_item in supplied_items:
			if not flt(rm_item.amount):
				continue

			_inv_dict = self.doc.get_inventory_account_dict(
				rm_item, inventory_account_map, "supplier_warehouse"
			)
			expense_account = rm_item.expense_account or item.expense_account

			self.add_gl_entry(
				gl_entries=gl_entries,
				account=_inv_dict.get("account"),
				cost_center=rm_item.cost_center or item.cost_center,
				debit=0.0,
				credit=flt(rm_item.amount),
				remarks=remarks,
				against_account=expense_account,
				account_currency=_inv_dict.get("account_currency"),
				project=item.project,
				item=item,
			)
			self.add_gl_entry(
				gl_entries=gl_entries,
				account=expense_account,
				cost_center=rm_item.cost_center or item.cost_center,
				debit=flt(rm_item.amount),
				credit=0.0,
				remarks=remarks,
				against_account=_inv_dict.get("account"),
				account_currency=get_account_currency(item.expense_account),
				project=item.project,
				item=item,
			)

	def _make_item_gl_entries_for_lcv(self, gl_entries: list, inventory_account_map: dict | None) -> None:
		from erpnext.stock.doctype.landed_cost_voucher.landed_cost_voucher import (
			get_custom_dimension_overrides,
		)

		doc = self.doc
		landed_cost_entries = doc.get_item_account_wise_lcv_entries()

		if not landed_cost_entries:
			return

		for item in doc.items:
			item_entries = landed_cost_entries.get((item.item_code, item.name), [])

			if item.landed_cost_voucher_amount and item_entries:
				remarks = _("Accounting Entry for Landed Cost Voucher for SCR {0}").format(doc.name)
				_inv_dict = doc.get_inventory_account_dict(item, inventory_account_map)

				for entry in item_entries:
					if not (entry.amount or entry.base_amount):
						continue

					account_currency = get_account_currency(entry.expense_account)
					credit_amount = (
						flt(entry.base_amount)
						if (entry.base_amount or account_currency != doc.company_currency)
						else flt(entry.amount)
					)

					self.add_gl_entry(
						gl_entries=gl_entries,
						account=entry.expense_account,
						cost_center=entry.dimensions.cost_center or item.cost_center,
						debit=0.0,
						credit=credit_amount,
						remarks=remarks,
						against_account=_inv_dict["account"],
						credit_in_account_currency=flt(entry.amount),
						account_currency=account_currency,
						project=entry.dimensions.project or item.project,
						item=item,
						dimensions=get_custom_dimension_overrides(entry),
					)

					# Reclass leg: keeps the item's dimensions so it nets against the base item
					# entry posted to the same expense account.
					account_currency = get_account_currency(item.expense_account)

					self.add_gl_entry(
						gl_entries=gl_entries,
						account=item.expense_account,
						cost_center=item.cost_center,
						debit=0.0,
						credit=credit_amount * -1,
						remarks=remarks,
						against_account=_inv_dict["account"],
						debit_in_account_currency=flt(entry.amount),
						account_currency=account_currency,
						project=item.project,
						item=item,
					)
