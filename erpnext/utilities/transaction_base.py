# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
import frappe.share
from frappe import _
from frappe.model import no_value_fields, numeric_fieldtypes
from frappe.utils import cint, cstr, flt, get_time, now_datetime

from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import get_dimensions
from erpnext.accounts.doctype.pricing_rule.pricing_rule import (
	reset_pricing_rule_details,
	validate_pricing_context,
)
from erpnext.accounts.doctype.pricing_rule.utils import get_applied_pricing_rules
from erpnext.controllers.status_updater import StatusUpdater
from erpnext.manufacturing.doctype.blanket_order.blanket_order_pricing import get_effective_base_rate
from erpnext.setup.doctype.uom.uom import validate_uoms_are_enabled
from erpnext.stock.get_item_details import (
	NOT_APPLICABLE_TAX,
	_get_item_details,
	has_source_doc_permission,
)
from erpnext.stock.utils import _get_incoming_rate

# a row's rate and the amounts it is worked out from, with its margin type
PRICE_FIELDS = ("rate", "price_list_rate", "margin_rate_or_amount", "discount_percentage", "discount_amount")

# links to the row a row was mapped from, see the form's `is_a_mapped_document`
MAPPED_ROW_FIELDS = {
	"Delivery Note": ("si_detail", "so_detail", "dn_detail"),
	"Sales Invoice": ("dn_detail", "so_detail", "sales_invoice_item"),
	"Purchase Receipt": ("purchase_order_item", "purchase_invoice_item", "purchase_receipt_item"),
	"Purchase Invoice": ("purchase_order_item", "pr_detail", "po_detail", "purchase_invoice_item"),
	"Sales Order": ("prevdoc_docname", "quotation_item"),
	"Purchase Order": ("supplier_quotation_item",),
}


class UOMMustBeIntegerError(frappe.ValidationError):
	pass


class TransactionBase(StatusUpdater):
	def on_change(self):
		# `on_change` also fires for `db_set()`, so only run during an actual insert/save.
		is_real_save = self.flags.in_insert or (self.doctype, self.name) in frappe.flags.currently_saving
		if not is_real_save:
			return

		self.copy_terms_and_conditions_attachments()

	def validate_posting_time(self):
		# set Edit Posting Date and Time to 1 while data import and restore
		if (frappe.flags.in_import or self.flags.from_restore) and self.posting_date:
			self.set_posting_time = 1

		if not getattr(self, "set_posting_time", None):
			now = now_datetime()
			self.posting_date = now.strftime("%Y-%m-%d")
			self.posting_time = now.strftime("%H:%M:%S.%f")
		elif self.posting_time:
			try:
				get_time(self.posting_time)
			except ValueError:
				frappe.throw(_("Invalid Posting Time"))

	def validate_uom_is_integer(self, uom_field, qty_fields, child_dt=None):
		validate_uom_is_integer(self, uom_field, qty_fields, child_dt)

	def validate_item_stock_uom_is_integer(self, item_field, qty_fields, child_dt, row_filter=None):
		validate_item_stock_uom_is_integer(self, item_field, qty_fields, child_dt, row_filter)

	def copy_terms_and_conditions_attachments(self):
		if (
			not self.name
			or not self.meta.has_field("tc_name")
			or not self.tc_name
			or not self.has_value_changed("tc_name")
		):
			return

		copy_attachments_to_transaction = frappe.db.get_value(
			"Terms and Conditions", self.tc_name, "copy_attachments_to_transaction"
		)
		if not cint(copy_attachments_to_transaction):
			return

		source_attachments = frappe.get_all(
			"File",
			filters={
				"attached_to_doctype": "Terms and Conditions",
				"attached_to_name": self.tc_name,
			},
			fields=["name", "file_url"],
		)
		if not source_attachments:
			return

		existing_file_urls = {
			attachment.file_url
			for attachment in frappe.get_all(
				"File",
				filters={
					"attached_to_doctype": self.doctype,
					"attached_to_name": self.name,
				},
				fields=["file_url"],
			)
			if attachment.file_url
		}

		for source_attachment in source_attachments:
			if not source_attachment.file_url or source_attachment.file_url in existing_file_urls:
				continue

			# Reuse the existing file metadata so the same on-disk blob is shared.
			new_attachment = frappe.get_doc("File", source_attachment.name).create_attachment_copy(
				attached_to_doctype=self.doctype,
				attached_to_name=self.name,
			)
			existing_file_urls.add(new_attachment.file_url)

	def validate_with_previous_doc(self, ref):
		self.exclude_fields = ["conversion_factor", "uom"] if self.get("is_return") else []

		for key, val in ref.items():
			is_child = val.get("is_child_table")
			ref_doc = {}
			item_ref_dn = []
			child_rows = []
			for d in self.get_all_children(self.doctype + " Item"):
				ref_dn = d.get(val["ref_dn_field"])
				if ref_dn:
					if is_child:
						child_rows.append((ref_dn, d))
						if ref_dn not in item_ref_dn:
							item_ref_dn.append(ref_dn)
						elif not val.get("allow_duplicate_prev_row_id"):
							frappe.throw(_("Duplicate row {0} with same {1}").format(d.idx, key))
					elif ref_dn:
						ref_doc.setdefault(key, [])
						if ref_dn not in ref_doc[key]:
							ref_doc[key].append(ref_dn)
			if child_rows:
				prev_doc_detail_map = self.get_prev_doc_reference_details(
					item_ref_dn, key, val["compare_fields"]
				)
				for ref_dn, d in child_rows:
					self.compare_prev_doc_values(prev_doc_detail_map, key, ref_dn, val["compare_fields"], d)
			if ref_doc:
				self.compare_values(ref_doc, val["compare_fields"])

	def compare_values(self, ref_doc, fields, doc=None):
		for reference_doctype, ref_dn_list in ref_doc.items():
			prev_doc_detail_map = self.get_prev_doc_reference_details(ref_dn_list, reference_doctype, fields)
			for reference_name in ref_dn_list:
				self.compare_prev_doc_values(
					prev_doc_detail_map, reference_doctype, reference_name, fields, doc
				)

	def compare_prev_doc_values(
		self, prev_doc_detail_map, reference_doctype, reference_name, fields, doc=None
	):
		prevdoc_values = prev_doc_detail_map.get(reference_name)
		if not prevdoc_values:
			frappe.throw(_("Invalid reference {0} {1}").format(reference_doctype, reference_name))

		for field, condition in fields:
			if prevdoc_values[field] not in [None, ""] and field not in self.exclude_fields:
				self.validate_value(field, condition, prevdoc_values[field], doc)

	def get_prev_doc_reference_details(self, reference_names, reference_doctype, fields):
		prev_doc_detail_map = {}
		details = frappe.get_all(
			reference_doctype,
			filters={"name": ("in", reference_names)},
			fields=["name"] + [d[0] for d in fields],
		)

		for d in details:
			prev_doc_detail_map.setdefault(d.name, d)

		return prev_doc_detail_map

	def validate_rate_with_reference_doc(self, ref_details):
		# a Quotation's rate binds the Sales Order even for an internal transfer
		if self.doctype != "Sales Order" and self.is_internal_transfer():
			return

		buying_doctypes = ["Purchase Order", "Purchase Invoice", "Purchase Receipt"]

		if self.doctype in buying_doctypes:
			action, role_allowed_to_override = frappe.get_cached_value(
				"Buying Settings",
				"Buying Settings",
				["maintain_same_rate_action", "role_to_override_stop_action"],
			)
		else:
			action, role_allowed_to_override = frappe.get_cached_value(
				"Selling Settings",
				"Selling Settings",
				["maintain_same_rate_action", "role_to_override_stop_action"],
			)

		stop_actions = []
		for ref_dt, ref_dn_field, ref_link_field in ref_details:
			reference_names = [d.get(ref_link_field) for d in self.get("items") if d.get(ref_link_field)]
			reference_rows = self.get_reference_rows(reference_names, ref_dt + " Item")
			for d in self.get("items"):
				if d.get(ref_link_field):
					ref_row = reference_rows.get(d.get(ref_link_field))

					if abs(flt(d.rate - ref_row.rate, d.precision("rate"))) >= 0.01:
						if action == "Stop":
							if role_allowed_to_override not in frappe.get_roles():
								stop_actions.append(
									self.get_rate_mismatch_message(d, ref_dt, d.get(ref_dn_field), ref_row)
								)
						else:
							frappe.msgprint(
								self.get_rate_mismatch_message(d, ref_dt, d.get(ref_dn_field), ref_row),
								title=_("Warning"),
								indicator="orange",
							)
		if stop_actions:
			frappe.throw(stop_actions, as_list=True)

	def get_rate_mismatch_message(self, row, ref_dt, ref_dn, ref_row):
		# the rate comes from ref_row, so check the document that holds it
		if has_source_doc_permission(ref_dt, ref_row.parent, frappe.session.user):
			return _("Row #{0}: Rate must be same as {1}: {2} ({3} / {4})").format(
				row.idx, ref_dt, ref_dn, row.rate, ref_row.rate
			)
		return _("Row #{0}: Rate must be same as {1}: {2}").format(row.idx, ref_dt, ref_dn)

	def get_reference_rows(self, reference_names, reference_doctype):
		rows = frappe.get_all(
			reference_doctype,
			filters={"name": ("in", reference_names)},
			fields=["name", "rate", "parent"],
		)
		return {row.name: row for row in rows}

	def get_reference_details(self, reference_names, reference_doctype):
		return frappe._dict(
			frappe.get_all(
				reference_doctype,
				filters={"name": ("in", reference_names)},
				fields=["name", "rate"],
				as_list=1,
			)
		)

	def get_link_filters(self, for_doctype):
		if hasattr(self, "prev_link_mapper") and self.prev_link_mapper.get(for_doctype):
			fieldname = self.prev_link_mapper[for_doctype]["fieldname"]

			values = filter(None, tuple(item.as_dict()[fieldname] for item in self.items))

			if values:
				ret = {for_doctype: {"filters": [[for_doctype, "name", "in", values]]}}
			else:
				ret = None
		else:
			ret = None

		return ret

	def reset_default_field_value(self, default_field: str, child_table: str, child_table_field: str):
		"""Reset "Set default X" fields on forms to avoid confusion.

		example:
		        doc = {
		                "set_from_warehouse": "Warehouse A",
		                "items": [{"from_warehouse": "warehouse B"}, {"from_warehouse": "warehouse A"}],
		        }
		        Since this has dissimilar values in child table, the default field will be erased.

		        doc.reset_default_field_value("set_from_warehouse", "items", "from_warehouse")
		"""
		child_table_values = set()

		for row in self.get(child_table):
			if default_field == "set_warehouse" and row.get("delivered_by_supplier"):
				continue

			child_table_values.add(row.get(child_table_field))

		if len(child_table_values) > 1:
			self.set(default_field, None)

	def validate_currency_for_receivable_payable_and_advance_account(self):
		if self.doctype in ["Customer", "Supplier"]:
			account_type = "Receivable" if self.doctype == "Customer" else "Payable"
			for x in self.accounts:
				company_default_currency = frappe.get_cached_value("Company", x.company, "default_currency")
				receivable_payable_account_currency = None
				advance_account_currency = None

				if x.account:
					receivable_payable_account_currency = frappe.get_cached_value(
						"Account", x.account, "account_currency"
					)

				if x.advance_account:
					advance_account_currency = frappe.get_cached_value(
						"Account", x.advance_account, "account_currency"
					)
				if receivable_payable_account_currency and (
					receivable_payable_account_currency != self.default_currency
					and receivable_payable_account_currency != company_default_currency
				):
					frappe.throw(
						_(
							"{0} Account: {1} ({2}) must be in either customer billing currency: {3} or Company default currency: {4}"
						).format(
							account_type,
							frappe.bold(x.account),
							frappe.bold(receivable_payable_account_currency),
							frappe.bold(self.default_currency),
							frappe.bold(company_default_currency),
						)
					)

				if advance_account_currency and (
					advance_account_currency != self.default_currency
					and advance_account_currency != company_default_currency
				):
					frappe.throw(
						_(
							"Advance Account: {0} must be in either customer billing currency: {1} or Company default currency: {2}"
						).format(
							frappe.bold(x.advance_account),
							frappe.bold(self.default_currency),
							frappe.bold(company_default_currency),
						)
					)

				if (
					receivable_payable_account_currency
					and advance_account_currency
					and receivable_payable_account_currency != advance_account_currency
				):
					frappe.throw(
						_(
							"Both {0} Account: {1} and Advance Account: {2} must be of same currency for company: {3}"
						).format(
							account_type,
							frappe.bold(x.account),
							frappe.bold(x.advance_account),
							frappe.bold(x.company),
						)
					)

	def fetch_item_details(self, item: dict, from_client: bool = True) -> dict:
		ctx = frappe._dict(
			{
				"item_code": item.get("item_code"),
				"barcode": item.get("barcode"),
				"serial_no": item.get("serial_no"),
				"batch_no": item.get("batch_no"),
				"set_warehouse": self.get("set_warehouse"),
				"warehouse": item.get("warehouse"),
				"customer": self.get("customer") or self.get("party_name"),
				"quotation_to": self.get("quotation_to"),
				"supplier": self.get("supplier"),
				"currency": self.get("currency"),
				"is_internal_supplier": self.get("is_internal_supplier"),
				"is_internal_customer": self.get("is_internal_customer"),
				"update_stock": self.update_stock
				if self.doctype in ["Purchase Invoice", "Sales Invoice"]
				else False,
				"conversion_rate": self.get("conversion_rate"),
				"price_list": self.get("selling_price_list") or self.get("buying_price_list"),
				"price_list_currency": self.get("price_list_currency"),
				"plc_conversion_rate": self.get("plc_conversion_rate"),
				"company": self.get("company"),
				"order_type": self.get("order_type"),
				"is_pos": cint(self.get("is_pos")),
				"is_return": cint(self.get("is_return")),
				"is_subcontracted": self.get("is_subcontracted"),
				"ignore_pricing_rule": self.get("ignore_pricing_rule"),
				"coupon_code": self.get("coupon_code"),
				"sales_partner": self.get("sales_partner"),
				"campaign": self.get("utm_campaign"),
				"return_against": self.get("return_against"),
				"doctype": self.get("doctype"),
				"name": self.get("name"),
				"project": item.get("project") or self.get("project"),
				"qty": item.get("qty") or 1,
				"net_rate": item.get("rate"),
				"base_net_rate": item.get("base_net_rate"),
				"stock_qty": item.get("stock_qty"),
				"conversion_factor": item.get("conversion_factor"),
				"weight_per_unit": item.get("weight_per_unit"),
				"uom": item.get("uom"),
				"weight_uom": item.get("weight_uom"),
				"manufacturer": item.get("manufacturer"),
				"stock_uom": item.get("stock_uom"),
				"pos_profile": self.get("pos_profile") if cint(self.get("is_pos")) else "",
				"cost_center": item.get("cost_center"),
				"tax_category": self.get("tax_category"),
				"item_tax_template": item.get("item_tax_template"),
				"child_doctype": item.get("doctype"),
				"child_docname": item.get("name"),
				"use_serial_batch_fields": item.get("use_serial_batch_fields"),
				"against_blanket_order": item.get("against_blanket_order"),
				"blanket_order": item.get("blanket_order"),
			}
		)
		if from_client:
			# the doc may be client-built, so check the parties and price list it names
			validate_pricing_context(ctx)
		return _get_item_details(ctx, self)

	@frappe.whitelist()
	def process_item_selection(
		self, item_idx: int, reset_item_details: bool = False, parentfield: str = "items"
	):
		# Server side 'item' doc. Update this to reflect in UI
		item_obj = self.get_selected_item_row(parentfield, item_idx)

		if not item_obj or not item_obj.item_code:
			return

		self.refresh_item_details(item_obj, reset_item_details)
		if self.doctype != "Request for Quotation":
			self.calculate_taxes_and_totals()

	def clear_details_of_changed_party(self, party_field: str, fieldnames: tuple) -> None:
		"""Clear what the previous party filled, so the new party's defaults are fetched.
		Values sent with the party change are kept."""
		before = self.get_doc_before_save()
		if not before or before.get(party_field) == self.get(party_field):
			return

		for fieldname in fieldnames:
			if self.meta.has_field(fieldname) and cstr(self.get(fieldname)) == cstr(before.get(fieldname)):
				self.set(fieldname, None)

	def refresh_changed_items(self):
		"""Rows whose item, UOM or price inputs changed since the last save are refreshed, as the form does."""
		before = self.get_doc_before_save()
		# Material Request's form fetches item details its own way
		if not before or self.doctype == "Material Request":
			return

		previous_rows = {row.name: row for row in before.get("items")}
		price_list_field = "selling_price_list" if self.get("selling_price_list") else "buying_price_list"
		price_list = self.get(price_list_field)
		price_list_changed = before.get(price_list_field) != price_list
		repriced_by_qty = self.get_rows_repriced_by_qty(price_list, previous_rows)
		for item_obj in self.get("items"):
			previous = previous_rows.get(item_obj.name)
			if not item_obj.item_code or not previous:
				continue

			if previous.item_code != item_obj.item_code:
				self.refresh_changed_item_code(item_obj, previous)
			elif item_obj.uom and previous.uom != item_obj.uom:
				sent_values = get_values_to_keep(item_obj, previous)
				self.refresh_uom_details(item_obj, keep_conversion_factor="conversion_factor" in sent_values)
				item_obj.update(sent_values)
			elif (
				price_list_changed
				or previous.get("batch_no") != item_obj.get("batch_no")
				or item_obj.name in repriced_by_qty
			):
				# first, so the price refresh keeps the rate worked out from the pricing the caller sent
				self.refresh_item_rate(item_obj, previous)
				sent_values = get_values_to_keep(item_obj, previous)
				self.refresh_item_price(item_obj)
				item_obj.update(sent_values)
			else:
				self.refresh_item_rate(item_obj, previous)

	def refresh_changed_item_code(self, item_obj: object, previous: object) -> None:
		"""Fetch the new item's details, keeping the values the caller sent with it."""
		# a new item name means the caller already fetched the new item's details, as the form does
		if previous.item_name != item_obj.item_name:
			return

		# a zero quantity stays zero
		sent_values = get_values_to_keep(item_obj, previous) | {"qty": item_obj.qty}
		self.refresh_item_details(
			item_obj, reset_item_details=True, from_client=False, sent_values=sent_values
		)
		# the validation pass drops the previous rules and any the refresh applied that no longer
		# hold, along with their free items
		rules = get_applied_pricing_rules(previous.pricing_rules) + get_applied_pricing_rules(
			item_obj.pricing_rules
		)
		item_obj.update(sent_values | {"pricing_rules": frappe.as_json(list(dict.fromkeys(rules)))})

	def get_rows_repriced_by_qty(self, price_list: str | None, previous_rows: dict) -> set:
		"""Rows whose qty changed and whose item has a price for whole packs only, so their price depends on qty.
		Rows mapped from another document keep its price, as in the form."""
		rows = [
			row
			for row in self.get("items")
			if row.name in previous_rows
			and is_pack_qty_changed(row, previous_rows[row.name])
			and not is_mapped_row(row)
		]
		if not (price_list and rows):
			return set()

		item_codes = {row.item_code for row in rows}
		# a variant without its own price takes its template's
		templates = dict(
			frappe.get_all(
				"Item",
				filters={"name": ["in", list(item_codes)], "variant_of": ["is", "set"]},
				fields=["name", "variant_of"],
				as_list=True,
			)
		)
		prices = frappe.get_all(
			"Item Price",
			filters={
				"price_list": price_list,
				"item_code": ["in", list(item_codes | set(templates.values()))],
			},
			fields=["item_code", "packing_unit"],
		)
		priced_items = {price.item_code for price in prices}
		pack_priced_items = {price.item_code for price in prices if price.packing_unit}
		return {
			row.name
			for row in rows
			if row.item_code in pack_priced_items
			or (row.item_code not in priced_items and templates.get(row.item_code) in pack_priced_items)
		}

	def refresh_uom_details(self, item_obj: object, keep_conversion_factor: bool = False) -> None:
		"""Fetch the conversion factor and price of the row's UOM, keeping its margin and discount."""
		if not keep_conversion_factor:
			item_obj.conversion_factor = None

		item_details = self.fetch_item_details(item_obj, from_client=False)
		item_obj.conversion_factor = item_details.conversion_factor
		item_obj.price_list_rate = item_details.price_list_rate
		# a row without a price keeps its rate, as in the form
		if get_effective_base_rate(item_obj, item_obj.price_list_rate):
			self.set_item_rate_and_discounts(item_obj, item_details)
		self.conversion_factor(item_obj, item_details)

	def refresh_item_price(self, item_obj: object) -> None:
		"""Fetch the row's price again, keeping its margin and discount. A row with no price is left alone."""
		item_details = self.fetch_item_details(item_obj, from_client=False)
		price_list_rate = flt(item_details.price_list_rate, item_obj.precision("price_list_rate"))
		if not price_list_rate or price_list_rate == flt(item_obj.price_list_rate):
			return

		item_obj.price_list_rate = item_details.price_list_rate = price_list_rate
		self.set_item_rate_and_discounts(item_obj, item_details)

	def refresh_item_rate(self, item_obj: object, previous: object) -> None:
		"""Work the rate out again when the row's price, margin or discount changed but its rate did not,
		as the form does. Pricing rules set the rate themselves."""
		from erpnext.controllers.taxes_and_totals import apply_margin_and_discount

		changed = get_fields_changed_since(item_obj, previous, (*PRICE_FIELDS, "margin_type"))
		if not changed or "rate" in changed or get_applied_pricing_rules(item_obj.pricing_rules):
			return

		# work it out on the values the totals round to
		self.round_floats_in(item_obj, PRICE_FIELDS)

		# as in the form, a discount sent one way replaces the one set the other way
		sent_discount = changed & {"discount_percentage", "discount_amount"}
		if sent_discount == {"discount_percentage"}:
			item_obj.discount_amount = 0
		elif sent_discount == {"discount_amount"}:
			item_obj.discount_percentage = 0

		if not item_obj.margin_type:
			item_obj.margin_rate_or_amount = 0

		# a row without a price keeps its rate, as in the totals
		if base_rate := get_effective_base_rate(item_obj, item_obj.price_list_rate):
			item_obj.rate = apply_margin_and_discount(item_obj, base_rate)

	def refresh_item_details(
		self,
		item_obj: object,
		reset_item_details: bool = False,
		from_client: bool = True,
		sent_values: dict | None = None,
	) -> None:
		if cint(reset_item_details):
			self.reset_pricing_rule_values(item_obj)
			# Do not carry item-specific values from the previously selected item.
			for fieldname in (
				"weight_per_unit",
				"weight_uom",
				"uom",
				"conversion_factor",
				"barcode",
				"pricing_rules",
			):
				item_obj.set(fieldname, None)

			if item_obj.get("mapped_additional_discount_amount"):
				self.drop_mapped_discount(item_obj)

		# fetch the details for the values the caller sent with the item, such as its UOM
		item_obj.update(sent_values or {})

		# 'item_details' has latest item related values
		item_details = self.fetch_item_details(item_obj, from_client)

		self.set_fetched_values(item_obj, item_details)

		if self.doctype == "Request for Quotation":
			return

		self.set_item_rate_and_discounts(item_obj, item_details)
		self.add_taxes_from_item_template(item_obj, item_details)
		self.add_free_item(item_obj, item_details)
		self.handle_internal_parties(item_obj, item_details)
		self.conversion_factor(item_obj, item_details)

	def reset_pricing_rule_values(self, item_obj: object) -> None:
		"""Clear the margin that the previous item's pricing rules set. Item details reset the discount."""
		if not item_obj.pricing_rules:
			return

		reset_values = reset_pricing_rule_details(item_obj.pricing_rules, frappe._dict())
		for fieldname in ("margin_type", "margin_rate_or_amount"):
			if fieldname in reset_values:
				item_obj.set(fieldname, reset_values[fieldname])

	def get_selected_item_row(self, parentfield: str, item_idx: int):
		if not self.get_table_field_doctype(parentfield):
			frappe.throw(_("{0} is not a child table of {1}").format(parentfield, self.doctype))

		rows = self.get(parentfield, {"idx": item_idx})
		return rows[0] if rows else None

	def set_fetched_values(self, item_obj: object, item_details: dict) -> None:
		for k, v in item_details.items():
			if hasattr(item_obj, k):
				setattr(item_obj, k, v)

	def handle_internal_parties(self, item_obj: object, item_details: dict) -> None:
		fetch_valuation_rate_for_internal_transaction = cint(
			frappe.get_single_value("Accounts Settings", "fetch_valuation_rate_for_internal_transaction")
		)
		if (
			self.get("is_internal_customer") or self.get("is_internal_supplier")
		) and fetch_valuation_rate_for_internal_transaction:
			stock_qty = item_obj.qty * item_obj.conversion_factor
			# a delivery takes the stock out, so ask for its outgoing rate as set_incoming_rate does
			is_outgoing = self.get("is_internal_customer") and not self.get("is_return")

			args = frappe._dict(
				{
					"item_code": item_obj.item_code,
					"warehouse": item_obj.from_warehouse
					if self.doctype in ["Purchase Receipt", "Purchase Invoice"]
					else item_obj.warehouse,
					"qty": -stock_qty if is_outgoing else stock_qty,
					"voucher_type": self.doctype,
					"company": self.company,
				}
			)

			if self.doctype in ["Purchase Order", "Sales Order"]:
				args.update(
					{
						"posting_date": self.transaction_date,
						"posting_time": self.transaction_time,
					}
				)
			else:
				args.update(
					{
						"posting_date": self.posting_date,
						"posting_time": self.posting_time,
						"serial_no": item_obj.serial_no,
						"batch_no": item_obj.batch_no,
						"allow_zero_valuation_rate": item_obj.allow_zero_valuation_rate,
					}
				)

			rate = _get_incoming_rate(args=args)
			item_obj.rate = rate * item_obj.conversion_factor
		else:
			self.set_rate_based_on_price_list(item_obj, item_details)

	def add_taxes_from_item_template(self, item_obj: object, item_details: dict) -> None:
		if item_details.item_tax_rate and frappe.get_single_value(
			"Accounts Settings", "add_taxes_from_item_tax_template"
		):
			item_tax_template = frappe.json.loads(item_details.item_tax_rate)
			for tax_head, _rate in item_tax_template.items():
				if _rate == NOT_APPLICABLE_TAX:
					continue

				found = [x for x in self.taxes if x.account_head == tax_head]
				if not found:
					child_doctype = self.get_table_field_doctype("taxes")
					child = frappe.new_doc(child_doctype, parent_doc=self, parentfield="taxes")
					child.charge_type = "On Net Total"
					child.account_head = tax_head
					child.description = frappe.get_cached_value("Account", tax_head, "account_name")
					child.rate = 0
					self.append("taxes", child)

	def set_rate_based_on_price_list(self, item_obj: object, item_details: dict) -> None:
		if item_obj.price_list_rate and item_obj.discount_percentage:
			item_obj.rate = flt(
				item_obj.price_list_rate * (1 - item_obj.discount_percentage / 100.0),
				item_obj.precision("rate"),
			)

	def copy_from_first_row(self, row, fields):
		sibling_rows = self.get(row.parentfield) if row else None
		if sibling_rows:
			fields.extend([x.get("fieldname") for x in get_dimensions(True)[0]])
			first_row = sibling_rows[0]
			[setattr(row, k, first_row.get(k)) for k in fields if hasattr(first_row, k)]

	def add_free_item(self, item_obj: object, item_details: dict) -> None:
		free_items = item_details.get("free_item_data")
		if not free_items:
			return

		parentfield = item_obj.parentfield
		existing_free_items = [x for x in self.get(parentfield) if x.is_free_item]
		for free_item in free_items:
			_matches = [
				x
				for x in existing_free_items
				if x.item_code == free_item.get("item_code")
				and x.pricing_rules == free_item.get("pricing_rules")
			]
			if _matches:
				row_to_modify = _matches[0]
			else:
				row_to_modify = self.append(parentfield)

			for k, _v in free_item.items():
				setattr(row_to_modify, k, free_item.get(k))

			self.copy_from_first_row(row_to_modify, ["expense_account", "income_account"])

	def conversion_factor(self, item_obj: object, item_details: dict) -> None:
		if frappe.get_meta(item_obj.doctype).has_field("stock_qty"):
			item_obj.stock_qty = flt(
				item_obj.qty * item_obj.conversion_factor, item_obj.precision("stock_qty")
			)

			if self.doctype != "Material Request":
				item_obj.total_weight = flt(item_obj.stock_qty * flt(item_obj.weight_per_unit))
				self.calculate_net_weight()

			# TODO: for handling customization not to fetch price list rate
			if frappe.flags.dont_fetch_price_list_rate:
				return

			if not frappe.flags.dont_fetch_price_list_rate and frappe.get_meta(self.doctype).has_field(
				"price_list_currency"
			):
				self._apply_price_list(item_obj, True)
			self.calculate_stock_uom_rate(item_obj)

	def calculate_stock_uom_rate(self, item_obj: object) -> None:
		if item_obj.rate:
			item_obj.stock_uom_rate = flt(item_obj.rate) / flt(item_obj.conversion_factor)

	def set_item_rate_and_discounts(self, item_obj: object, item_details: dict) -> None:
		# Field order precedance
		# blanket_order_rate -> margin_type -> discount_percentage -> discount_amount
		effective_item_rate = get_effective_base_rate(item_obj, item_details.price_list_rate)

		if item_obj.margin_type == "Percentage":
			item_obj.rate_with_margin = flt(effective_item_rate) + flt(effective_item_rate) * (
				flt(item_obj.margin_rate_or_amount) / 100
			)
		else:
			item_obj.rate_with_margin = flt(effective_item_rate) + flt(item_obj.margin_rate_or_amount)

		item_obj.base_rate_with_margin = flt(item_obj.rate_with_margin) * flt(self.conversion_rate)
		item_rate = flt(item_obj.rate_with_margin, item_obj.precision("rate"))

		if item_obj.discount_percentage:
			item_obj.discount_amount = (
				flt(item_obj.rate_with_margin) * flt(item_obj.discount_percentage) / 100
			)

		if item_obj.discount_amount:
			item_rate = flt(
				flt(item_obj.rate_with_margin) - flt(item_obj.discount_amount), item_obj.precision("rate")
			)

		item_obj.rate = item_rate

	def calculate_net_weight(self):
		self.total_net_weight = sum([x.get("total_weight") or 0 for x in self.items])
		self.apply_shipping_rule()

	def _apply_price_list(self, item_obj: object, reset_plc_conversion: bool) -> None:
		if self.doctype == "Material Request":
			return

		if not reset_plc_conversion:
			self.plc_conversion_rate = ""

		if not self.items or not (item_obj.get("selling_price_list") or item_obj.get("buying_price_list")):
			return

		if self.get("in_apply_price_list"):
			return

		self.in_apply_price_list = True

		from erpnext.stock.get_item_details import _apply_price_list

		args = {
			# pass child_docname so the maintain-same-rate lock in apply_price_list can
			# match each row, consistent with the desk (JS) callers
			"items": [{**x.as_dict(), "child_docname": x.name} for x in self.items],
			"customer": self.customer or self.party_name,
			"quotation_to": self.quotation_to,
			"customer_group": self.customer_group,
			"territory": self.territory,
			"supplier": self.supplier,
			"supplier_group": self.supplier_group,
			"currency": self.currency,
			"conversion_rate": self.conversion_rate,
			"price_list": self.selling_price_list or self.buying_price_list,
			"price_list_currency": self.price_list_currency,
			"plc_conversion_rate": self.plc_conversion_rate,
			"company": self.company,
			"transaction_date": self.transaction_date or self.posting_date,
			"campaign": self.get("utm_campaign"),
			"sales_partner": self.sales_partner,
			"ignore_pricing_rule": self.ignore_pricing_rule,
			"doctype": self.doctype,
			"name": self.name,
			"is_return": self.is_return,
			"update_stock": self.update_stock if self.doctype in ["Sales Invoice", "Purchase Invoice"] else 0,
			"conversion_factor": self.conversion_factor,
			"pos_profile": self.pos_profile if self.doctype == "Sales Invoice" else "",
			"coupon_code": self.coupon_code,
			"is_internal_supplier": self.is_internal_supplier,
			"is_internal_customer": self.is_internal_customer,
		}
		# TODO: test method call impact on document
		_apply_price_list(ctx=args, as_doc=True, doc=self)


def get_values_to_keep(row, previous) -> dict:
	"""Values the caller changed since `previous` was saved. If it changed any of the row's pricing, or the row
	is a free item, all of its pricing is kept, so a refresh only fetches the other details."""
	values = get_values_changed_since(row, previous)
	pricing_fields = (*PRICE_FIELDS, "margin_type")
	if row.get("is_free_item") or values.keys() & set(pricing_fields):
		values |= {fieldname: row.get(fieldname) for fieldname in pricing_fields}

	return values


def is_pack_qty_changed(row, previous) -> bool:
	"""The row's qty changed to one that may fit a pack. A zero qty fits none."""
	precision = row.precision("qty")
	qty = flt(row.qty, precision)
	return bool(qty) and qty != flt(previous.qty, precision)


def is_mapped_row(row) -> bool:
	return any(row.get(fieldname) for fieldname in MAPPED_ROW_FIELDS.get(row.parenttype, ()))


def get_values_changed_since(row, previous) -> dict:
	"""Values the caller set on `row` since `previous` was saved, other than its item code."""
	changed = {}
	for df in row.meta.get("fields"):
		value = row.get(df.fieldname)
		if df.fieldname == "item_code" or df.fieldtype in no_value_fields or value is None:
			continue

		if is_value_changed(df, value, previous.get(df.fieldname)):
			changed[df.fieldname] = value

	return changed


def get_fields_changed_since(row, previous, fieldnames: tuple) -> set:
	"""Which of `fieldnames` changed on `row` since `previous` was saved, at field precision,
	including values cleared."""
	return {
		df.fieldname
		for df in row.meta.get("fields", {"fieldname": ("in", fieldnames)})
		if is_value_changed(
			df, row.get(df.fieldname), previous.get(df.fieldname), row.precision(df.fieldname)
		)
	}


def is_value_changed(df, value, old_value, precision: int | None = None) -> bool:
	if df.fieldtype in numeric_fieldtypes:
		return flt(value, precision) != flt(old_value, precision)
	return cstr(value) != cstr(old_value)


def delete_events(ref_type, ref_name):
	event = frappe.qb.DocType("Event")
	participant = frappe.qb.DocType("Event Participants")
	events = (
		frappe.qb.from_(event)
		.inner_join(participant)
		.on(event.name == participant.parent)
		.select(event.name)
		.distinct()
		.where((participant.reference_doctype == ref_type) & (participant.reference_docname == ref_name))
		.run(pluck="name")
		or []
	)

	if events:
		frappe.delete_doc("Event", events, for_reload=True)


def get_whole_number_uoms(uoms):
	distinct_uoms = tuple(sorted(set(uom for uom in uoms if uom)))
	cache = frappe.db.value_cache["UOM"]
	cache_key = ("whole_number_uoms", distinct_uoms)
	if cache_key not in cache:
		cache[cache_key] = frappe.db.get_values(
			"UOM", (("name", "in", distinct_uoms), ("must_be_whole_number", "=", 1))
		)
	return {d[0] for d in cache[cache_key]}


def validate_uom_is_integer(doc, uom_field, qty_fields, child_dt=None):
	if isinstance(qty_fields, str):
		qty_fields = [qty_fields]

	uoms = {d.get(uom_field) for d in doc.get_all_children()}
	validate_uoms_are_enabled(uoms)
	integer_uoms = get_whole_number_uoms(uoms)

	if not integer_uoms:
		return

	for d in doc.get_all_children(parenttype=child_dt):
		if d.get(uom_field) in integer_uoms:
			for f in qty_fields:
				validate_qty_is_integer(d.get(f), d.get(uom_field), d.precision(f), d.idx)


def validate_item_stock_uom_is_integer(doc, item_field, qty_fields, child_dt, row_filter=None):
	if isinstance(qty_fields, str):
		qty_fields = [qty_fields]

	rows = doc.get_all_children(parenttype=child_dt)
	if row_filter:
		rows = [d for d in rows if row_filter(d)]

	item_codes = {d.get(item_field) for d in rows if d.get(item_field)}
	if not item_codes:
		return

	item_stock_uoms = dict(
		frappe.get_all(
			"Item", filters={"name": ["in", item_codes]}, fields=["name", "stock_uom"], as_list=True
		)
	)
	validate_uoms_are_enabled(item_stock_uoms.values())
	integer_uoms = get_whole_number_uoms(item_stock_uoms.values())

	for d in rows:
		if stock_uom := item_stock_uoms.get(d.get(item_field)):
			if stock_uom in integer_uoms:
				for f in qty_fields:
					validate_qty_is_integer(d.get(f), stock_uom, d.precision(f), d.idx)


def validate_qty_is_integer(qty, uom, precision, row_idx):
	if not qty:
		return

	qty = flt(qty, precision)
	if qty != cint(qty):
		frappe.throw(
			_(
				"Row {1}: Quantity ({0}) cannot be a fraction. To allow this, disable '{2}' in UOM {3}."
			).format(
				qty,
				row_idx,
				frappe.bold(_("Must be Whole Number")),
				frappe.bold(uom),
			),
			UOMMustBeIntegerError,
		)
