# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
import frappe.share
from frappe import _
from frappe.contacts.doctype.address.address import get_default_address
from frappe.utils import cint, flt, get_time, now_datetime

from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import get_dimensions
from erpnext.accounts.doctype.pricing_rule.pricing_rule import (
	get_mixed_rule_updates,
	reset_pricing_rule_details,
	set_transaction_type,
	validate_pricing_context,
)
from erpnext.accounts.doctype.pricing_rule.utils import get_applied_pricing_rules
from erpnext.accounts.party import complete_contact_details, get_default_contact, render_address
from erpnext.controllers.status_updater import StatusUpdater
from erpnext.manufacturing.doctype.blanket_order.blanket_order_pricing import get_effective_base_rate
from erpnext.setup.doctype.uom.uom import validate_uoms_are_enabled
from erpnext.stock.get_item_details import (
	NOT_APPLICABLE_TAX,
	_get_item_details,
	has_source_doc_permission,
)
from erpnext.stock.utils import _get_incoming_rate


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
		self.copy_changed_default_field(default_field, child_table, child_table_field)
		child_table_values = set()

		for row in self.get(child_table):
			if default_field == "set_warehouse" and row.get("delivered_by_supplier"):
				continue

			child_table_values.add(row.get(child_table_field))

		if len(child_table_values) > 1:
			self.set(default_field, None)

	def set_values_not_sent(self, values: dict) -> None:
		for fieldname, value in values.items():
			if self.meta.has_field(fieldname) and not self.is_value_sent(fieldname):
				self.set(fieldname, value)

	def is_value_sent(self, fieldname: str) -> bool:
		"""On insert a value other than the default, on save a changed one."""
		before_save = self.get_doc_before_save()
		if before_save:
			return self.get(fieldname) != before_save.get(fieldname)

		value = self.get(fieldname)
		return bool(value) and value != frappe.new_doc(self.doctype, as_dict=True).get(fieldname)

	def set_customer_details(self) -> None:
		"""Fetch the customer's name, groups, address and contact, as the form does."""
		if self.customer and self.has_value_changed("customer"):
			self.set_values_not_sent(
				frappe.get_cached_value(
					"Customer", self.customer, ["customer_name", "territory", "customer_group"], as_dict=True
				)
			)

		self.set_party_address_and_contact("Customer", "customer")

	def set_party_address_and_contact(self, party_type: str, party_field: str) -> None:
		"""Default the party's address and contact, then fill their details, as the form does."""
		party = self.get(party_field)
		party_changed = party and self.has_value_changed(party_field)
		if party_changed:
			self.set_values_not_sent(
				{
					"customer_address": self.get_readable_default_address(party_type, party),
					"contact_person": get_default_contact(party_type, party),
				}
			)

		address_changed = party_changed or self.has_value_changed("customer_address")
		if address_changed and not self.is_value_sent("address_display"):
			address = self.get("customer_address")
			self.address_display = address and render_address(
				address, check_permissions=not self.flags.ignore_permissions
			)

		self.set_contact_details()

	def get_readable_default_address(self, party_type: str, party: str) -> str | None:
		"""The party's default address, skipped when the user may not read it."""
		address = get_default_address(party_type, party)
		if self.flags.ignore_permissions or frappe.has_permission("Address", "read", address):
			return address

	def set_contact_details(self) -> None:
		"""Contact fields follow the contact person, as the form does."""
		if not self.has_value_changed("contact_person"):
			return

		details = frappe._dict(contact_person=self.get("contact_person"))
		complete_contact_details(details)
		self.set_values_not_sent(details)

	def copy_changed_default_field(self, default_field: str, child_table: str, child_table_field: str):
		"""Copy a "Set default X" field changed since the last save to the saved rows, as the form does.
		If the same update changed any row, the rows are kept as sent."""
		before = self.get_doc_before_save()
		value = self.get(default_field)
		if not before or not value or before.get(default_field) == value:
			return

		# packed rows only take the source: a target there is kept even on a non-internal transfer
		tables = (child_table, "packed_items") if default_field == "set_warehouse" else (child_table,)
		saved_values = {
			row.name: row.get(child_table_field) for table in tables for row in before.get(table) or []
		}
		saved_rows = [row for table in tables for row in self.get(table) or [] if row.name in saved_values]
		if any(row.get(child_table_field) != saved_values[row.name] for row in saved_rows):
			return

		for row in saved_rows:
			if default_field != "set_warehouse" or not row.get("delivered_by_supplier"):
				row.set(child_table_field, value)

		# the save checked User Permissions on the rows before this copy
		self.check_permission("write")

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

	def fetch_item_details(self, item: dict) -> dict:
		return _get_item_details(self.get_item_details_context(item), self)

	def get_item_details_context(self, item: dict) -> frappe._dict:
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
		# the doc may be client-built, so check the parties and price list it names
		validate_pricing_context(ctx)
		return ctx

	@frappe.whitelist()
	def process_item_selection(
		self,
		item_idx: int,
		reset_item_details: bool = False,
		parentfield: str = "items",
		previous_item_code: str | None = None,
	):
		# Server side 'item' doc. Update this to reflect in UI
		item_obj = self.get_selected_item_row(parentfield, item_idx)

		if not item_obj or not item_obj.item_code:
			return

		previous_pricing_rules = item_obj.get("pricing_rules")
		previous_selected_code = item_obj.item_code
		if cint(reset_item_details):
			previous_selected_code = previous_item_code or previous_selected_code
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

		# 'item_details' has latest item related values
		ctx = self.get_item_details_context(item_obj)
		ctx.previous_pricing_rules = previous_pricing_rules
		if cint(reset_item_details):
			ctx.update(previous_item_code=previous_item_code, parentfield=parentfield)
		item_details = _get_item_details(ctx, self)

		self.set_fetched_values(item_obj, item_details)

		if self.doctype == "Request for Quotation":
			return

		self.set_item_rate_and_discounts(item_obj, item_details)
		self.add_taxes_from_item_template(item_obj, item_details)
		self.add_free_item(item_obj, item_details)
		uses_valuation_rate = self.should_fetch_internal_valuation_rate()
		self.handle_internal_parties(item_obj, item_details)
		self.conversion_factor(item_obj, item_details)
		repriced_siblings = []
		if parentfield == "items":
			previous_item_rules = {
				(rule, previous_selected_code) for rule in get_applied_pricing_rules(previous_pricing_rules)
			}
			set_transaction_type(ctx)
			ctx.transaction_date = self.get("transaction_date") or self.get("posting_date")
			selected = {"name": item_obj.name, "previous_pricing_rules": previous_pricing_rules}
			for details in get_mixed_rule_updates(
				ctx,
				[selected],
				[item_details],
				self,
				reprice_applied_mixed_rules=cint(reset_item_details),
			):
				row = self.get("items", {"name": details.name})[0]
				previous_item_rules.update(
					(rule, row.item_code) for rule in get_applied_pricing_rules(row.get("pricing_rules"))
				)
				valuation_rate = row.rate
				details.setdefault("price_list_rate", row.price_list_rate)
				self.set_fetched_values(row, details)
				self.set_item_rate_and_discounts(row, details)
				self.add_free_item(row, details)
				if uses_valuation_rate:
					# Repricing a sibling has no effect on its stock valuation inputs.
					row.rate = valuation_rate
				repriced_siblings.append(row)
			if previous_item_rules:
				active_item_rules = {
					(rule, row.item_code)
					for row in self.items
					if not row.get("is_free_item")
					for rule in get_applied_pricing_rules(row.get("pricing_rules"))
				}
				removed_rules = {rule for rule, _ in previous_item_rules} - {
					rule for rule, _ in active_item_rules
				}
				self.remove_free_items_for_rules(removed_rules, previous_item_rules - active_item_rules)
		self.calculate_taxes_and_totals(preserve_item_rates=uses_valuation_rate)
		self.set_item_selection_derived_fields(item_obj, repriced_siblings)

	def set_item_selection_derived_fields(self, selected_item, repriced_siblings):
		for row in repriced_siblings:
			self.calculate_stock_uom_rate(row)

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

	def should_fetch_internal_valuation_rate(self) -> bool:
		return bool(
			(self.get("is_internal_customer") or self.get("is_internal_supplier"))
			and cint(
				frappe.get_single_value("Accounts Settings", "fetch_valuation_rate_for_internal_transaction")
			)
		)

	def handle_internal_parties(self, item_obj: object, item_details: dict) -> None:
		if self.should_fetch_internal_valuation_rate():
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
		obsolete_gifts = item_details.get("obsolete_gifts", {})
		existing_free_items = []
		for row in [row for row in self.get(parentfield) if row.is_free_item]:
			if row.item_code in obsolete_gifts.get(row.pricing_rules, ()):
				self.remove(row)
			else:
				existing_free_items.append(row)
		for free_item in free_items:
			_matches = [
				x
				for x in existing_free_items
				if x.item_code == free_item.get("item_code")
				and x.pricing_rules == free_item.get("pricing_rules")
			]
			if _matches:
				row_to_modify = _matches[0]
			elif free_item.get("pricing_rules") in item_details.get("retained_optional_gift_rules", ()):
				continue
			else:
				row_to_modify = self.append(parentfield)

			keep_qty = _matches and free_item.get("pricing_rules") in item_details.get(
				"optional_gift_rules", ()
			)
			for field, value in free_item.items():
				if field != "qty" or not keep_qty:
					setattr(row_to_modify, field, value)

			self.copy_from_first_row(row_to_modify, ["expense_account", "income_account"])

	def remove_free_items_for_rules(
		self, rules: set[str], item_rules: set[tuple[str, str]] | None = None
	) -> None:
		if not rules and not item_rules:
			return

		gifts = [
			row
			for row in self.items
			if row.get("is_free_item")
			and (row.pricing_rules in rules or (row.pricing_rules, row.item_code) in (item_rules or ()))
		]
		if not gifts:
			return

		rule_details = {
			rule.name: rule
			for rule in frappe.get_all(
				"Pricing Rule",
				filters={"name": ("in", {row.pricing_rules for row in gifts})},
				fields=[
					"name",
					"same_item",
					"apply_on",
					"price_or_product_discount",
					"dont_enforce_free_item_qty",
				],
			)
		}
		for row in gifts:
			rule = rule_details.get(row.pricing_rules, {})
			if rule.get("dont_enforce_free_item_qty"):
				continue
			if row.pricing_rules in rules or (
				rule.get("price_or_product_discount") == "Product"
				and rule.get("same_item")
				and rule.get("apply_on") != "Transaction"
			):
				self.remove(row)

	def conversion_factor(self, item_obj: object, item_details: dict) -> None:
		if frappe.get_meta(item_obj.doctype).has_field("stock_qty"):
			item_obj.stock_qty = flt(
				item_obj.qty * item_obj.conversion_factor, item_obj.precision("stock_qty")
			)

			if self.doctype != "Material Request":
				item_obj.total_weight = flt(item_obj.stock_qty * item_obj.weight_per_unit)
				self.calculate_net_weight()

			# TODO: for handling customization not to fetch price list rate
			if frappe.flags.dont_fetch_price_list_rate:
				return

			self.calculate_stock_uom_rate(item_obj)

	def calculate_stock_uom_rate(self, item_obj: object) -> None:
		if item_obj.rate is not None:
			item_obj.stock_uom_rate = flt(item_obj.rate) / (flt(item_obj.conversion_factor) or 1)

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
				(item_obj.rate_with_margin) - (item_obj.discount_amount), item_obj.precision("rate")
			)

		item_obj.rate = item_rate

	def calculate_net_weight(self):
		self.total_net_weight = sum([x.get("total_weight") or 0 for x in self.items])
		self.apply_shipping_rule()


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
