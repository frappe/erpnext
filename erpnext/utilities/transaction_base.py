# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
import frappe.share
from frappe import _
from frappe.contacts.doctype.address.address import get_default_address
from frappe.utils import cint, flt, get_time, now_datetime

<<<<<<< HEAD
=======
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import get_dimensions
from erpnext.accounts.doctype.pricing_rule.pricing_rule import (
	reset_pricing_rule_details,
	validate_pricing_context,
)
<<<<<<< HEAD
from erpnext.accounts.party import complete_contact_details
>>>>>>> a834045 (fix: keep contact details in step with the contact person on save)
=======
from erpnext.accounts.party import complete_contact_details, get_default_contact, render_address
>>>>>>> c1f8692 (fix: fetch the customer details of installation notes, warranty claims and maintenance docs on save)
from erpnext.controllers.status_updater import StatusUpdater
from erpnext.setup.doctype.uom.uom import validate_uoms_are_enabled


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
		# set Edit Posting Date and Time to 1 while data import
		if frappe.flags.in_import and self.posting_date:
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
		from erpnext.stock.get_item_details import has_source_doc_permission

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


def delete_events(ref_type, ref_name):
	events = (
		frappe.db.sql_list(
			""" SELECT
			distinct `tabEvent`.name
		from
			`tabEvent`, `tabEvent Participants`
		where
			`tabEvent`.name = `tabEvent Participants`.parent
			and `tabEvent Participants`.reference_doctype = %s
			and `tabEvent Participants`.reference_docname = %s
		""",
			(ref_type, ref_name),
		)
		or []
	)

	if events:
		frappe.delete_doc("Event", events, for_reload=True)


def get_whole_number_uoms(uoms):
	distinct_uoms = tuple(set(uom for uom in uoms if uom))
	return set(
		d[0]
		for d in frappe.db.get_values(
			"UOM", (("name", "in", distinct_uoms), ("must_be_whole_number", "=", 1)), cache=True
		)
	)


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
