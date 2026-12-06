# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe import _
from frappe.utils import flt

import erpnext
from erpnext.accounts.default_accounts import COST_OF_GOODS_SOLD, get_default_account
from erpnext.assets.doctype.asset.depreciation import get_gl_entries_on_asset_disposal
from erpnext.stock.services.base_stock_gl_composer import BaseStockGLComposer


class AssetCapitalizationGLComposer(BaseStockGLComposer):
	"""GL composer for Asset Capitalization.

	Builds GL entries for consumed stock items, consumed asset items, consumed
	service items, and the target asset debit.
	"""

	def compose(
		self,
		inventory_account_map: dict | None = None,
		default_expense_account: str | None = None,
		default_cost_center: str | None = None,
	) -> list:
		doc = self.doc
		gl_entries = []

		self.inventory_account_map = inventory_account_map or doc.get_inventory_account_map()
		self.precision = self.get_debit_field_precision()
		self.sle_map = doc.get_stock_ledger_details()

		target_account = doc.get_target_account()
		target_against: set = set()

		self._get_gl_entries_for_consumed_stock_items(gl_entries, target_account, target_against)
		self._get_gl_entries_for_consumed_asset_items(gl_entries, target_account, target_against)
		self._get_gl_entries_for_consumed_service_items(gl_entries, target_account, target_against)

		self._get_gl_entries_for_target_item(gl_entries, target_account, target_against)

		return gl_entries

	def _get_gl_entries_for_consumed_stock_items(
		self, gl_entries: list, target_account: str, target_against: set
	) -> None:
		doc = self.doc
		for item_row in doc.stock_items:
			sle_list = self.sle_map.get(item_row.name)
			if sle_list:
				for sle in sle_list:
					stock_value_difference = flt(sle.stock_value_difference, self.precision)

					if erpnext.is_perpetual_inventory_enabled(doc.company):
						_inv_dict = doc.get_inventory_account_dict(item_row, self.inventory_account_map)
						account = _inv_dict["account"]
						account_currency = _inv_dict["account_currency"]
					else:
						account = get_default_account(doc.company, COST_OF_GOODS_SOLD, required=True)
						account_currency = None

					target_against.add(account)
					gl_entries.append(
						self.get_gl_dict(
							{
								"account": account,
								"against": target_account,
								"cost_center": item_row.cost_center,
								"project": item_row.get("project") or doc.get("project"),
								"remarks": doc.get("remarks") or "Accounting Entry for Stock",
								"credit": -1 * stock_value_difference,
							},
							account_currency,
							item=item_row,
						)
					)

	def _get_gl_entries_for_consumed_asset_items(
		self, gl_entries: list, target_account: str, target_against: set
	) -> None:
		doc = self.doc
		for item in doc.asset_items:
			asset = frappe.get_doc("Asset", item.asset)
			if asset.asset_type == "Composite Component":
				self._get_gl_entries_for_composite_component(
					gl_entries, item, asset, target_account, target_against
				)
				continue

			fixed_asset_gl_entries = get_gl_entries_on_asset_disposal(
				asset,
				item.asset_value,
				item.get("finance_book") or doc.get("finance_book"),
				doc.get("doctype"),
				doc.get("name"),
				doc.get("posting_date"),
			)

			for gle in fixed_asset_gl_entries:
				gle["against"] = target_account
				gl_entries.append(self.get_gl_dict(gle, item=item))
				target_against.add(gle["account"])

	def _get_gl_entries_for_composite_component(
		self, gl_entries: list, item, asset, target_account: str, target_against: set
	) -> None:
		# a component's value stays in the account its purchase booked until it is capitalized
		account = get_composite_component_account(asset)
		target_against.add(account)
		gl_entries.append(
			self.get_gl_dict(
				{
					"account": account,
					"against": target_account,
					"cost_center": item.cost_center,
					"project": item.get("project") or self.doc.get("project"),
					"remarks": self.doc.get("remarks") or _("Accounting Entry for Asset"),
					"credit": flt(item.asset_value, self.precision),
				},
				item=item,
			)
		)

	def _get_gl_entries_for_consumed_service_items(
		self, gl_entries: list, target_account: str, target_against: set
	) -> None:
		doc = self.doc
		for item_row in doc.service_items:
			expense_amount = flt(item_row.amount, self.precision)
			target_against.add(item_row.expense_account)

			gl_entries.append(
				self.get_gl_dict(
					{
						"account": item_row.expense_account,
						"against": target_account,
						"cost_center": item_row.cost_center,
						"project": item_row.get("project") or doc.get("project"),
						"remarks": doc.get("remarks") or "Accounting Entry for Stock",
						"credit": expense_amount,
					},
					item=item_row,
				)
			)

	def _get_gl_entries_for_target_item(
		self, gl_entries: list, target_account: str, target_against: set
	) -> None:
		"""Debit the target with the net of the consumed credits, which follow the stock ledger on repost."""
		doc = self.doc
		total_value = flt(sum(flt(gle.credit) - flt(gle.debit) for gle in gl_entries), self.precision)
		if total_value:
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": target_account,
						"against": ", ".join(target_against),
						"remarks": doc.get("remarks") or _("Accounting Entry for Asset"),
						"debit": total_value,
						"cost_center": doc.get("cost_center"),
					},
					item=doc,
				)
			)


def get_composite_component_account(asset) -> str:
	if not asset.booked_fixed_asset and asset.validate_make_gl_entry():
		return asset.get_cwip_account()
	return asset.get_fixed_asset_account()
