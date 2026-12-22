# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Fixed asset lifecycle helpers for Sales Invoice."""

import frappe
from frappe import _
from frappe.utils import flt, get_link_to_form, getdate

from erpnext.assets.doctype.asset.depreciation import (
	depreciate_asset,
	get_asset_disposal_values,
	get_last_depreciation_date,
	reset_depreciation_schedule,
	reverse_depreciation_entry_made_on_disposal,
)
from erpnext.assets.doctype.asset.mapper import split_asset
from erpnext.assets.doctype.asset_activity.asset_activity import add_asset_activity


class FixedAssetService:
	def __init__(self, doc):
		self.doc = doc

	def validate_fixed_asset(self) -> None:
		doc = self.doc
		if doc.doctype != "Sales Invoice":
			return

		seen_assets = set()
		for item in doc.get("items"):
			if item.is_fixed_asset:
				if not doc.is_return and item.asset:
					if item.asset in seen_assets:
						frappe.throw(
							_("Row #{0}: Asset {1} is already added in another row").format(
								item.idx, item.asset
							)
						)
					seen_assets.add(item.asset)
				self._validate_fixed_asset_item(item)

	def _validate_fixed_asset_item(self, item) -> None:
		doc = self.doc
		if not item.asset:
			frappe.throw(
				_("Row #{0}: You must select an Asset for Item {1}.").format(item.idx, item.item_code),
				title=_("Missing Asset"),
			)

		if doc.is_return:
			if not doc.return_against:
				frappe.throw(_("Row #{0}: Return Against is required for returning asset").format(item.idx))
			return

		if doc.update_stock:
			frappe.throw(_("'Update Stock' cannot be checked for fixed asset sale"))

		asset_status, asset_docstatus, asset_item, asset_company = frappe.db.get_value(
			"Asset", item.asset, ["status", "docstatus", "item_code", "company"]
		)
		if asset_item != item.item_code or asset_company != doc.company:
			frappe.throw(
				_("Row #{0}: Asset {1} is not an asset of Item {2} in Company {3}").format(
					item.idx, item.asset, item.item_code, doc.company
				)
			)
		if asset_docstatus == 0:
			frappe.throw(_("Row #{0}: Asset {1} must be submitted").format(item.idx, item.asset))
		if asset_status in ("Scrapped", "Cancelled", "Capitalized"):
			frappe.throw(
				_("Row #{0}: Asset {1} cannot be sold, it is already {2}").format(
					item.idx, item.asset, asset_status
				)
			)
		if asset_status == "Sold":
			frappe.throw(_("Row #{0}: Asset {1} is already sold").format(item.idx, item.asset))

		self._validate_sale_date(item)

	def _validate_sale_date(self, item) -> None:
		last_depreciation_date = get_last_depreciation_date(item.asset)
		if last_depreciation_date and getdate(self.doc.posting_date) < last_depreciation_date:
			frappe.throw(
				_("Row #{0}: Asset {1} cannot be sold before its last depreciation entry dated {2}").format(
					item.idx, item.asset, frappe.format(last_depreciation_date, "Date")
				)
			)

	def validate_return_cancellation(self) -> None:
		"""Cancelling a return sells the asset again on the sale date, so no depreciation may be booked after it."""
		doc = self.doc
		if not doc.is_return or doc.is_internal_transfer():
			return

		sale_date = getdate(self.get_disposal_date())
		for item in doc.get("items"):
			if not item.is_fixed_asset or not item.asset:
				continue

			last_depreciation_date = get_last_depreciation_date(item.asset)
			if last_depreciation_date and getdate(last_depreciation_date) > sale_date:
				frappe.throw(
					_(
						"Row #{0}: Asset {1} has a depreciation entry dated {2}, after its sale date {3}. Cancel the depreciation entries made after the sale before you cancel this return."
					).format(
						item.idx,
						get_link_to_form("Asset", item.asset),
						frappe.format(last_depreciation_date, "Date"),
						frappe.format(sale_date, "Date"),
					),
					title=_("Depreciation After Sale"),
				)

	def set_income_account_for_fixed_assets(self) -> None:
		for item in self.doc.items:
			item.set_income_account_for_fixed_asset(self.doc.company)

	def process_asset_depreciation(self) -> None:
		doc = self.doc
		if doc.is_internal_transfer():
			return

		if (doc.is_return and doc.docstatus == 2) or (not doc.is_return and doc.docstatus == 1):
			self._depreciate_asset_on_sale()
		else:
			self._restore_asset()

		self._update_asset()

	def set_asset_disposal_values(self) -> None:
		"""Store the asset values the sale or return entries are built from, so a repost reproduces them."""
		if self.doc.is_internal_transfer():
			return

		for item in self.doc.get("items"):
			if item.is_fixed_asset and item.asset:
				asset = frappe.get_doc("Asset", item.asset)
				values = get_asset_disposal_values(asset, item.finance_book)
				item.db_set(
					{
						"asset_value_after_depreciation": values["value_after_depreciation"],
						"asset_gross_value": values["gross_asset_value"],
					}
				)

	def split_asset_based_on_sale_qty(self) -> None:
		asset_qty_map = self._get_asset_qty()
		for asset, qty in asset_qty_map.items():
			if qty["actual_qty"] < qty["sale_qty"]:
				frappe.throw(
					_(
						"Sell quantity cannot exceed the asset quantity. Asset {0} has only {1} item(s)."
					).format(asset, qty["actual_qty"])
				)

			remaining_qty = qty["actual_qty"] - qty["sale_qty"]
			if remaining_qty > 0:
				split_asset(asset, remaining_qty)

	def get_disposal_date(self) -> str:
		doc = self.doc
		if doc.is_return:
			return frappe.db.get_value("Sales Invoice", doc.return_against, "posting_date")
		return doc.posting_date

	def _depreciate_asset_on_sale(self) -> None:
		disposal_date = self.get_disposal_date()
		for d in self.doc.get("items"):
			if d.asset:
				asset = frappe.get_doc("Asset", d.asset)
				if asset.calculate_depreciation and asset.status != "Fully Depreciated":
					depreciate_asset(asset, disposal_date, self._get_note_for_asset_sale(asset))

	def _restore_asset(self) -> None:
		for d in self.doc.get("items"):
			if d.asset:
				asset = frappe.get_cached_doc("Asset", d.asset)
				if asset.calculate_depreciation:
					reverse_depreciation_entry_made_on_disposal(asset)
					reset_depreciation_schedule(asset, self._get_note_for_asset_return(asset))

	def _update_asset(self) -> None:
		doc = self.doc
		disposal_date = self.get_disposal_date()

		for d in doc.get("items"):
			if not d.asset:
				continue

			asset = frappe.get_cached_doc("Asset", d.asset)

			if (doc.is_return and doc.docstatus == 1) or (not doc.is_return and doc.docstatus == 2):
				note = _("Asset returned") if doc.is_return else _("Asset sold")
				asset_status, disposal_date = None, None
			else:
				note = _("Asset sold") if not doc.is_return else _("Return invoice of asset cancelled")
				asset_status = "Sold"

			asset.db_set("disposal_date", disposal_date)
			add_asset_activity(asset.name, note)
			asset.set_status(asset_status)

	def _get_asset_qty(self) -> dict:
		doc = self.doc
		asset_qty_map = {}

		assets = {row.asset for row in doc.items if row.is_fixed_asset and row.asset}
		if not assets or doc.is_return:
			return asset_qty_map

		asset_actual_qty = dict(
			frappe.db.get_all(
				"Asset",
				{"name": ["in", list(assets)]},
				["name", "asset_quantity"],
				as_list=True,
			)
		)
		for row in doc.items:
			if row.is_fixed_asset and row.asset:
				actual_qty = asset_actual_qty.get(row.asset)
				if row.asset in asset_qty_map:
					asset_qty_map[row.asset]["sale_qty"] += flt(row.qty)
				else:
					asset_qty_map[row.asset] = {
						"sale_qty": flt(row.qty),
						"actual_qty": flt(actual_qty),
					}

		return asset_qty_map

	def _get_note_for_asset_sale(self, asset) -> str:
		doc = self.doc
		return _("This schedule was created when Asset {0} was {1} through Sales Invoice {2}.").format(
			get_link_to_form(asset.doctype, asset.name),
			_("returned") if doc.is_return else _("sold"),
			get_link_to_form(doc.doctype, doc.get("name")),
		)

	def _get_note_for_asset_return(self, asset) -> str:
		doc = self.doc
		asset_link = get_link_to_form(asset.doctype, asset.name)
		invoice_link = get_link_to_form(doc.doctype, doc.get("name"))
		if doc.is_return:
			return _(
				"This schedule was created when Asset {0} was returned through Sales Invoice {1}."
			).format(asset_link, invoice_link)
		return _(
			"This schedule was created when Asset {0} was restored due to Sales Invoice {1} cancellation."
		).format(asset_link, invoice_link)
