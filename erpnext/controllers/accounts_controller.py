# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json
from collections import defaultdict
from contextlib import contextmanager

import frappe
from frappe import _, bold, qb, throw
from frappe.contacts.doctype.address.address import get_address_display
from frappe.query_builder import DocType
from frappe.query_builder.functions import Sum
from frappe.utils import (
	add_days,
	add_months,
	cint,
	comma_and,
	date_diff,
	flt,
	get_last_day,
	get_link_to_form,
	getdate,
	today,
)

import erpnext
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
	get_dimensions,
)
from erpnext.accounts.doctype.pricing_rule.pricing_rule import get_rate_by_pricing_rule
from erpnext.accounts.doctype.pricing_rule.utils import (
	apply_pricing_rule_for_free_items,
	apply_pricing_rule_on_transaction,
	get_applied_pricing_rules,
)
from erpnext.accounts.doctype.shipping_rule.shipping_rule import validate_untaxed_shipping_charge
from erpnext.accounts.general_ledger import get_round_off_account_and_cost_center
from erpnext.accounts.party import (
	PURCHASE_TRANSACTION_TYPES,
	SALES_TRANSACTION_TYPES,
)
from erpnext.accounts.utils import (
	get_advance_payment_doctypes as _get_advance_payment_doctypes,
)
from erpnext.accounts.utils import get_fiscal_year, validate_fiscal_year
from erpnext.buying.doctype.buying_settings.buying_settings import (
	bills_rejected_quantity,
	get_billed_stock_qty,
)
from erpnext.controllers.item_close import clear_closed_rows_on_amend
from erpnext.controllers.print_settings import (
	set_print_templates_for_item_table,
	set_print_templates_for_taxes,
)
from erpnext.controllers.sales_and_purchase_return import validate_return
from erpnext.setup.utils import get_exchange_rate
from erpnext.stock.doctype.item.item import get_uom_conv_factor
from erpnext.stock.get_item_details import _get_item_details
from erpnext.utilities.regional import temporary_flag
from erpnext.utilities.transaction_base import TransactionBase


class AccountMissingError(frappe.ValidationError):
	pass


class InvalidQtyError(frappe.ValidationError):
	pass


force_item_fields = (
	"item_group",
	"brand",
	"stock_uom",
	"is_fixed_asset",
	"pricing_rules",
	"weight_per_unit",
	"weight_uom",
	"total_weight",
	"valuation_rate",
)


ADDITIONAL_DISCOUNT_FIELDS = ("apply_discount_on", "additional_discount_percentage", "discount_amount")


class AccountsController(TransactionBase):
	def get_print_settings(self):
		print_setting_fields = []
		items_field = self.meta.get_field("items")

		if items_field and items_field.fieldtype == "Table":
			print_setting_fields += ["compact_item_print", "print_uom_after_quantity"]

		taxes_field = self.meta.get_field("taxes")
		if taxes_field and taxes_field.fieldtype == "Table":
			print_setting_fields += ["print_taxes_with_zero_amount"]

		return print_setting_fields

	@property
	def company_currency(self):
		if not hasattr(self, "__company_currency"):
			self.__company_currency = erpnext.get_company_currency(self.company)

		return self.__company_currency

	def onload(self):
		self.set_onload(
			"make_payment_via_journal_entry",
			frappe.client_cache.get_doc("Accounts Settings").make_payment_via_journal_entry,
		)

		if self.is_new():
			relevant_docs = (
				"Quotation",
				"Purchase Order",
				"Sales Order",
				"Purchase Invoice",
				"Sales Invoice",
			)
			if self.doctype in relevant_docs:
				from erpnext.accounts.services.payment_schedule import PaymentScheduleService

				PaymentScheduleService(self).set_payment_schedule()

	def before_insert(self):
		self.clear_clearance_date_on_amend()

	def clear_clearance_date_on_amend(self):
		"""Drop the bank reconciliation clearance date copied over while amending.

		The framework copies `no_copy` fields when amending, so a reconciled
		voucher would carry a stale clearance date into its amendment even though
		the linked bank transaction gets unreconciled on cancellation.
		"""
		if not self.get("amended_from"):
			return

		if self.meta.has_field("clearance_date"):
			self.clearance_date = None

		for payment in self.get("payments") or []:
			if payment.meta.has_field("clearance_date"):
				payment.clearance_date = None

	def on_update(self):
		from erpnext.controllers.taxes_and_totals import process_item_wise_tax_details

		process_item_wise_tax_details(self)

	def remove_bundle_for_non_stock_invoices(self):
		has_sabb = False
		if self.doctype in ("Sales Invoice", "Purchase Invoice") and not self.update_stock:
			for item in self.get("items"):
				if item.serial_and_batch_bundle:
					item.serial_and_batch_bundle = None
					has_sabb = True

		if has_sabb:
			self.remove_serial_and_batch_bundle()

	def ensure_supplier_is_not_blocked(self):
		if self.meta.has_field("is_return") and self.is_return:
			return

		hold_type, suppliers = self.get_supplier_hold_scope()
		for supplier in {supplier for supplier in suppliers if supplier}:
			if frappe.get_lazy_doc("Supplier", supplier).is_blocked_for(hold_type):
				frappe.msgprint(
					_("{0} is blocked so this transaction cannot proceed").format(supplier),
					raise_exception=1,
				)

	def get_supplier_hold_scope(self) -> tuple[str | None, list[str]]:
		"""Return the Hold Type that blocks this document and the suppliers it applies to."""
		if self.doctype in ("Purchase Order", "Purchase Invoice"):
			return "Invoices", [self.supplier]
		if self.doctype in ("Purchase Receipt", "Supplier Quotation"):
			return "All", [self.supplier]
		if self.doctype == "Request for Quotation":
			return "All", [row.supplier for row in self.suppliers]
		if self.doctype == "Payment Entry" and self.party_type == "Supplier":
			return "Payments", [self.party]
		if self.doctype == "Journal Entry" and any(
			flt(row.credit_in_account_currency) - flt(row.debit_in_account_currency) > 0
			and frappe.get_cached_value("Account", row.account, "account_type") in ("Bank", "Cash")
			for row in self.accounts
		):
			return "Payments", [
				row.party
				for row in self.accounts
				if row.party_type == "Supplier"
				and flt(row.debit_in_account_currency) - flt(row.credit_in_account_currency) > 0
			]
		return None, []

	def validate_against_voucher_outstanding(self):
		from frappe.model.meta import get_meta

		if not get_meta(self.doctype).has_field("outstanding_amount"):
			return

		if self.get("is_return") and self.return_against and not (self.get("is_pos") or self.get("is_paid")):
			against_voucher_outstanding = frappe.get_value(
				self.doctype, self.return_against, "outstanding_amount"
			)
			document_type = "Credit Note" if self.doctype == "Sales Invoice" else "Debit Note"

			msg = ""
			if self.get("update_outstanding_for_self"):
				msg = _(
					"We can see {0} is made against {1}. If you want {1}'s outstanding to be updated, uncheck the '{2}' checkbox."
				).format(
					frappe.bold(document_type),
					get_link_to_form(self.doctype, self.get("return_against")),
					frappe.bold(_("Update Outstanding for Self")),
				)

			elif not self.update_outstanding_for_self and (
				abs(flt(self.rounded_total) or flt(self.grand_total)) > flt(against_voucher_outstanding)
			):
				self.update_outstanding_for_self = 1
				msg = _(
					"The outstanding amount {0} in {1} is lesser than {2}. Updating the outstanding to this invoice."
				).format(
					against_voucher_outstanding,
					get_link_to_form(self.doctype, self.get("return_against")),
					flt(abs(self.outstanding_amount)),
				)

			if msg:
				msg += "<br><br>" + _("You can use {0} to reconcile against {1} later.").format(
					get_link_to_form("Payment Reconciliation"),
					get_link_to_form(self.doctype, self.get("return_against")),
				)
				frappe.msgprint(msg)

	def is_negative_grand_total_allowed(self) -> bool:
		"""Return True if this document may save with a negative grand total.

		Sales Order and Purchase Order never post to the GL, so a negative
		total is safe there whenever the user has explicitly opted into
		negative rates via Selling/Buying Settings. Every other
		AccountsController doctype (invoices, delivery notes, receipts,
		quotations, ...) keeps relying on the `is_return` escape hatch only.
		"""
		if self.doctype == "Sales Order":
			return bool(frappe.get_single_value("Selling Settings", "allow_negative_rates_for_items"))

		if self.doctype == "Purchase Order":
			return bool(frappe.get_single_value("Buying Settings", "allow_negative_rates_for_items"))

		return False

	def is_item_closable(self, item):
		"""A row can be closed while anything is still pending on it.

		Billing is the axis every closable document shares; the order doctypes
		extend this with their own fulfilment axis.

		Amounts are compared as magnitudes so that return rows stay closable.
		That is deliberate: writing off a credit note that will never be issued
		is a real decision, and closing a whole return document is already
		allowed. Leaving it to the sign of the amount would decide it by
		accident.
		"""
		return abs(flt(item.billed_amt)) < abs(flt(item.amount))

	def validate(self):
		clear_closed_rows_on_amend(self)
		self.sync_mapped_discount_with_header()

		if not self.get("is_return") and not self.get("is_debit_note"):
			self.validate_qty_is_not_zero()

		if (
			self.doctype in ["Sales Invoice", "Purchase Invoice", "POS Invoice"]
			and self.get("is_return")
			and self.get("update_stock")
		):
			self.validate_zero_qty_for_return_invoices_with_stock()

		self.flag_zero_rates_entered()
		if self.get("_action") and self._action != "update_after_submit":
			self.set_missing_values(for_validate=True)

		self.validate_price_list()

		if self.get("_action") == "submit":
			self.remove_bundle_for_non_stock_invoices()

		self.ensure_supplier_is_not_blocked()

		self.validate_date_with_fiscal_year()
		if self.doctype in ["Sales Invoice", "Purchase Invoice"]:
			if self.is_return:
				self.validate_qty()
			else:
				from erpnext.accounts.services.deferred_accounting import DeferredAccountingService

				deferred_service = DeferredAccountingService(self)
				deferred_service.clear_stale_deferred_fields()
				deferred_service.validate_start_and_end_date()

		from erpnext.accounts.services.internal_transfer import InternalTransferService

		InternalTransferService(self).validate()
		self.set_incoming_rate()
		self.init_internal_values()
		self.validate_against_voucher_outstanding()

		# Need to set taxes based on taxes_and_charges template
		# before calculating taxes and totals
		from erpnext.accounts.services.taxes import TaxService

		tax_service = TaxService(self)
		if self.meta.get_field("taxes_and_charges"):
			tax_service.validate_enabled_taxes_and_charges()
			tax_service.validate_tax_account_company()

		tax_service.set_taxes_and_charges()

		if self.meta.get_field("currency"):
			self.calculate_taxes_and_totals_with_advances()
			if self.get("_action") in ("save", "submit"):
				self.validate_applied_pricing_rules()
				if self.get("shipping_rule"):
					validate_untaxed_shipping_charge(self)

			if not self.meta.get_field("is_return") or not self.is_return:
				if not self.is_negative_grand_total_allowed():
					self.validate_value("base_grand_total", ">=", 0)

			validate_return(self)

		from erpnext.accounts.services.payment_schedule import PaymentScheduleService

		PaymentScheduleService(self).validate_all_documents_schedule()

		from erpnext.accounts.services.party_validation import PartyValidator

		PartyValidator(self).validate()
		self.validate_return_against_account()

		if self.doctype in ["Purchase Invoice", "Sales Invoice"]:
			if invalid_advances := [x for x in self.advances if not x.reference_type or not x.reference_name]:
				frappe.throw(
					_(
						"Rows: {0} in {1} section are invalid. Reference Name should point to a valid Payment Entry or Journal Entry."
					).format(
						frappe.bold(comma_and([x.idx for x in invalid_advances])),
						frappe.bold(_("Advance Payments")),
					)
				)

			self.set_advance_gain_or_loss()

			from erpnext.accounts.services.deferred_accounting import DeferredAccountingService

			DeferredAccountingService(self).validate_income_expense_account()
			InternalTransferService(self).set_account()

		if self.doctype == "Purchase Invoice":
			self.calculate_paid_amount()

		with temporary_flag("company", self.company):
			validate_regional(self)
			validate_einvoice_fields(self)

		if self.doctype != "Material Request" and not self.ignore_pricing_rule:
			apply_pricing_rule_on_transaction(self)

		self.set_total_in_words()
		self.set_default_letter_head()
		self.validate_company_in_accounting_dimension()

	def validate_price_list(self):
		if self.get("selling_price_list"):
			price_list_field, transaction_side = "selling_price_list", "selling"
		else:
			price_list_field, transaction_side = "buying_price_list", "buying"

		price_list = self.get(price_list_field)
		if not price_list:
			return

		details = (
			frappe.db.get_value("Price List", price_list, ["enabled", transaction_side], as_dict=True)
			or frappe._dict()
		)

		# An internal transfer carries the price list of the outward document into the inward one.
		fits_transaction = details.get(transaction_side) or self.is_internal_transfer()
		if details.enabled and fits_transaction:
			return

		# Returns retain a submitted voucher's pricing even if its price list no longer fits.
		if (
			self.get("is_return")
			and self.get("return_against")
			and price_list
			== frappe.db.get_value(
				self.doctype, {"name": self.return_against, "docstatus": 1}, price_list_field
			)
		):
			return

		if not details.enabled:
			frappe.throw(
				_("Price List {0} is disabled").format(get_link_to_form("Price List", price_list)),
				title=_("Disabled Price List"),
			)

		if transaction_side == "selling":
			message = _("Price List {0} cannot be used on a selling transaction")
		else:
			message = _("Price List {0} cannot be used on a buying transaction")

		frappe.throw(
			message.format(get_link_to_form("Price List", price_list)),
			title=_("Invalid Price List"),
		)

	def set_default_letter_head(self):
		if hasattr(self, "letter_head") and not self.letter_head:
			self.letter_head = frappe.db.get_value("Company", self.company, "default_letter_head")

	def init_internal_values(self):
		# init all the internal values as 0 on sa
		if self.docstatus.is_draft():
			# TODO: Add all such pending values here
			fields = ["billed_amt", "delivered_qty"]
			for item in self.get("items"):
				for field in fields:
					if hasattr(item, field):
						item.set(field, 0)

	def before_cancel(self):
		validate_einvoice_fields(self)

	def _remove_references_in_unreconcile(self):
		upe = frappe.qb.DocType("Unreconcile Payment Entries")
		rows = (
			frappe.qb.from_(upe)
			.select(upe.name, upe.parent)
			.where((upe.reference_doctype == self.doctype) & (upe.reference_name == self.name))
			.run(as_dict=True)
		)

		if rows:
			references_map = frappe._dict()
			for x in rows:
				references_map.setdefault(x.parent, []).append(x.name)

			for doc, rows in references_map.items():
				unreconcile_doc = frappe.get_doc("Unreconcile Payment", doc)
				for row in rows:
					unreconcile_doc.remove(unreconcile_doc.get("allocations", {"name": row})[0])

				unreconcile_doc.flags.ignore_validate_update_after_submit = True
				unreconcile_doc.flags.ignore_links = True
				unreconcile_doc.save(ignore_permissions=True)

		# delete docs upon parent doc deletion
		unreconcile_docs = frappe.db.get_all("Unreconcile Payment", filters={"voucher_no": self.name})
		for x in unreconcile_docs:
			_doc = frappe.get_doc("Unreconcile Payment", x.name)
			if _doc.docstatus == 1:
				_doc.cancel()
			_doc.delete()

	def _remove_references_in_repost_doctypes(self):
		repost_doctypes = ["Repost Payment Ledger Items", "Repost Accounting Ledger Items"]

		for _doctype in repost_doctypes:
			dt = frappe.qb.DocType(_doctype)

			cancelled_entries = (
				frappe.qb.from_(dt)
				.select(dt.parent, dt.parenttype)
				.where((dt.voucher_type == self.doctype) & (dt.voucher_no == self.name) & (dt.docstatus == 2))
				.run(as_dict=True)
			)

			if cancelled_entries:
				entries = "<br>".join([get_link_to_form(d.parenttype, d.parent) for d in cancelled_entries])

				frappe.throw(
					_(
						"The following cancelled repost entries exist for <b>{0}</b>:<br><br>{1}<br><br>"
						"Kindly delete these entries before continuing."
					).format(self.name, entries)
				)

			rows = (
				frappe.qb.from_(dt)
				.select(dt.name, dt.parent, dt.parenttype)
				.where((dt.voucher_type == self.doctype) & (dt.voucher_no == self.name))
				.run(as_dict=True)
			)

			if rows:
				references_map = frappe._dict()
				for x in rows:
					references_map.setdefault((x.parenttype, x.parent), []).append(x.name)

				for doc, rows in references_map.items():
					repost_doc = frappe.get_doc(doc[0], doc[1])

					for row in rows:
						if _doctype == "Repost Payment Ledger Items":
							repost_doc.remove(repost_doc.get("repost_vouchers", {"name": row})[0])
						else:
							repost_doc.remove(repost_doc.get("vouchers", {"name": row})[0])

					repost_doc.flags.ignore_validate_update_after_submit = True
					repost_doc.flags.ignore_links = True
					repost_doc.save(ignore_permissions=True)

	def _remove_advance_payment_ledger_entries(self):
		adv = qb.DocType("Advance Payment Ledger Entry")
		qb.from_(adv).delete().where(adv.voucher_type.eq(self.doctype) & adv.voucher_no.eq(self.name)).run()

		if self.doctype in self.get_advance_payment_doctypes():
			qb.from_(adv).delete().where(
				adv.against_voucher_type.eq(self.doctype) & adv.against_voucher_no.eq(self.name)
			).run()

	def on_trash(self):
		from erpnext.accounts.utils import delete_exchange_gain_loss_journal, is_immutable_ledger_enabled

		if self.docstatus == 2 and is_immutable_ledger_enabled():
			frappe.throw(
				_("Cancelled transactions cannot be deleted when Immutable Ledger is enabled."),
				title=_("Immutable Ledger Enabled"),
			)

		delete_ledger_entries = frappe.get_single_value("Accounts Settings", "delete_linked_ledger_entries")
		if not delete_ledger_entries:
			self.validate_no_ledger_entries()

		self._remove_references_in_repost_doctypes()
		self._remove_references_in_unreconcile()
		self.remove_serial_and_batch_bundle()

		# delete sl and gl entries on deletion of transaction
		if delete_ledger_entries:
			# delete linked exchange gain/loss journal
			delete_exchange_gain_loss_journal(self)

			ple = frappe.qb.DocType("Payment Ledger Entry")
			frappe.qb.from_(ple).delete().where(
				(ple.voucher_type == self.doctype) & (ple.voucher_no == self.name)
				| (
					(ple.against_voucher_type == self.doctype)
					& (ple.against_voucher_no == self.name)
					& ple.delinked
					== 1
				)
			).run()
			gle = frappe.qb.DocType("GL Entry")
			frappe.qb.from_(gle).delete().where(
				(gle.voucher_type == self.doctype) & (gle.voucher_no == self.name)
			).run()
			sle = frappe.qb.DocType("Stock Ledger Entry")
			frappe.qb.from_(sle).delete().where(
				(sle.voucher_type == self.doctype) & (sle.voucher_no == self.name)
			).run()

			self._remove_advance_payment_ledger_entries()

	def validate_no_ledger_entries(self):
		from erpnext.accounts.utils import get_vouchers_with_ledger_entries

		if not get_vouchers_with_ledger_entries(self.doctype, [self.name]):
			return

		frappe.throw(
			_(
				"Cannot delete {0} {1} because it is linked to ledger entries. To delete it, enable 'Delete Accounting and Stock Ledger entries on deletion of transaction' in {2}."
			).format(
				_(self.doctype),
				frappe.bold(self.name),
				get_link_to_form("Accounts Settings", "Accounts Settings", _("Accounts Settings")),
			)
		)

	def remove_serial_and_batch_bundle(self):
		bundles = frappe.get_all(
			"Serial and Batch Bundle",
			filters={"voucher_type": self.doctype, "voucher_no": self.name, "docstatus": ("!=", 1)},
		)

		for bundle in bundles:
			frappe.delete_doc("Serial and Batch Bundle", bundle.name)

		batches = frappe.get_all(
			"Batch", filters={"reference_doctype": self.doctype, "reference_name": self.name}
		)
		for row in batches:
			frappe.delete_doc("Batch", row.name)

	def validate_company_in_accounting_dimension(self):
		doc_field = DocType("DocField")
		accounting_dimension = DocType("Accounting Dimension")
		dimension_list = (
			frappe.qb.from_(accounting_dimension)
			.select(accounting_dimension.document_type)
			.join(doc_field)
			.on(doc_field.parent == accounting_dimension.document_type)
			.where(doc_field.fieldname == "company")
		).run(as_list=True)

		dimension_list = sum(dimension_list, ["Project", "Cost Center"])
		self.validate_company(dimension_list)

		for child in self.get_all_children() or []:
			self.validate_company(dimension_list, child)

	def validate_company(self, dimension_list, child=None):
		for dimension in dimension_list:
			if not child:
				dimension_value = self.get(frappe.scrub(dimension))
			else:
				dimension_value = child.get(frappe.scrub(dimension))

			if dimension_value:
				company = frappe.get_cached_value(dimension, dimension_value, "company")
				if company and company != self.company:
					frappe.throw(
						_("{0}: {1} does not belong to the Company: {2}").format(
							dimension, frappe.bold(dimension_value), self.company
						)
					)

	def validate_return_against_account(self):
		if self.doctype in ["Sales Invoice", "Purchase Invoice"] and self.is_return and self.return_against:
			cr_dr_account_field = "debit_to" if self.doctype == "Sales Invoice" else "credit_to"
			original_account = frappe.get_value(self.doctype, self.return_against, cr_dr_account_field)
			if original_account != self.get(cr_dr_account_field):
				frappe.throw(
					_(
						"Please set {0} to {1}, the same account that was used in the original invoice {2}."
					).format(
						frappe.bold(self.meta.get_translated_label(cr_dr_account_field)),
						frappe.bold(original_account),
						frappe.bold(self.return_against),
					)
				)

	def validate_auto_repeat_subscription_dates(self):
		if self.get("from_date") and self.get("to_date") and getdate(self.from_date) > getdate(self.to_date):
			frappe.throw(_("To Date cannot be before From Date"), title=_("Invalid Auto Repeat Date"))

	def shift_service_dates(self, reference_doc, auto_repeat_doc):
		"""Move item service dates into the new invoice period (used by Auto Repeat)."""
		from frappe.automation.doctype.auto_repeat.auto_repeat import month_map

		if not (self.from_date and self.to_date and reference_doc.from_date and reference_doc.to_date):
			return

		from_date = getdate(self.from_date)
		reference_from_date = getdate(reference_doc.from_date)
		months = (
			(from_date.year - reference_from_date.year) * 12 + from_date.month - reference_from_date.month
		)
		days = date_diff(from_date, reference_from_date)
		shift_by_months = auto_repeat_doc.frequency in month_map

		reference_to_date = getdate(reference_doc.to_date)
		to_date = getdate(self.to_date)

		def shift(date):
			# Keep the period end aligned, e.g. 1-28 Feb becomes 1-31 Mar.
			if getdate(date) == reference_to_date:
				return to_date
			if not shift_by_months:
				return add_days(date, days)
			# Whole months never reverse a period, e.g. 29-31 Jan becomes 28-28 Feb.
			shifted_date = getdate(add_months(date, months))
			# Month ends stay month ends, e.g. 1-28 Feb becomes 1-31 Mar.
			if getdate(date) == get_last_day(date):
				shifted_date = get_last_day(shifted_date)
			# Dates inside the reference period stay inside the new period, which can end earlier in the month.
			if getdate(date) < reference_to_date:
				return min(shifted_date, to_date)
			return shifted_date

		for item, reference_item in zip(self.items, reference_doc.items, strict=True):
			if reference_item.service_start_date:
				item.service_start_date = shift(reference_item.service_start_date)
			if reference_item.service_end_date:
				item.service_end_date = shift(reference_item.service_end_date)
			# The new period can end later in the month, e.g. 30 Jan-26 Feb becomes 27 Feb-29 Mar.
			# A start date moved to the period end can then pass the end date, so move the end date after it.
			if (
				item.service_start_date
				and item.service_end_date
				and getdate(item.service_end_date) < getdate(item.service_start_date)
			):
				item.service_end_date = add_days(to_date, 1)

	def before_print(self, settings=None):
		if self.docstatus.is_draft():
			self.set_missing_terms_for_display()

		if self.doctype in [
			"Purchase Order",
			"Sales Order",
			"Sales Invoice",
			"Purchase Invoice",
			"Supplier Quotation",
			"Purchase Receipt",
			"Delivery Note",
			"Quotation",
		]:
			if self.get("group_same_items"):
				self.group_similar_items()

			df = self.meta.get_field("discount_amount")
			if self.get("discount_amount") and hasattr(self, "taxes") and not len(self.taxes):
				df.set("print_hide", 0)
				self.discount_amount = -self.discount_amount
			else:
				df.set("print_hide", 1)

		set_print_templates_for_item_table(self, settings)
		set_print_templates_for_taxes(self, settings)

	def set_missing_terms(self, raise_exception=True):
		if not self.get("tc_name") or self.get("terms"):
			return

		from jinja2 import TemplateError

		from erpnext.setup.doctype.terms_and_conditions.terms_and_conditions import (
			get_terms_and_conditions,
		)

		try:
			self.terms = get_terms_and_conditions(self.tc_name, self.as_dict())
		except (TemplateError, TypeError) as e:
			# TypeError: a helper called with arguments the terms sandbox does not take
			message = _("Terms and Conditions {0} could not be rendered: {1}").format(
				frappe.bold(self.tc_name), e
			)
			if raise_exception:
				frappe.throw(message)
			# loading or printing a draft must not fail on a template it cannot render
			frappe.msgprint(message, indicator="orange", alert=True)

	def set_missing_terms_for_display(self):
		"""Render missing terms to show or print, leaving them empty if they cannot be rendered."""
		message_count = len(frappe.message_log)
		try:
			self.set_missing_terms(raise_exception=False)
		except frappe.PermissionError:
			# a check on the template's last editor fails without logging a message
			del frappe.message_log[message_count:]
			frappe.msgprint(
				_("Terms and Conditions {0} could not be rendered due to missing permissions.").format(
					bold(self.tc_name)
				),
				alert=True,
			)

	def calculate_paid_amount(self):
		if hasattr(self, "is_pos") or hasattr(self, "is_paid"):
			is_paid = self.get("is_pos") or self.get("is_paid")

			if is_paid:
				if not self.cash_bank_account:
					# show message that the amount is not paid
					frappe.throw(
						_(
							"Note: Payment Entry will not be created since 'Cash or Bank Account' was not specified"
						)
					)

				if cint(self.is_return) and self.grand_total > self.paid_amount:
					self.paid_amount = flt(flt(self.grand_total), self.precision("paid_amount"))

				elif not flt(self.paid_amount) and flt(self.outstanding_amount):
					self.set_default_paid_amount()

				self.base_paid_amount = flt(
					self.paid_amount * self.conversion_rate, self.precision("base_paid_amount")
				)
			else:
				self.paid_amount = 0
				self.base_paid_amount = 0

	def set_default_paid_amount(self):
		"""Pay the whole outstanding. It is in party account currency, paid amount in invoice currency."""
		in_invoice_currency = self.party_account_currency == self.currency
		paid_amount = (
			self.outstanding_amount
			if in_invoice_currency
			else (self.outstanding_amount / flt(self.conversion_rate))
		)
		self.paid_amount = flt(paid_amount, self.precision("paid_amount"))

		paid_in_party_currency = (
			self.paid_amount
			if in_invoice_currency
			else flt(self.paid_amount * self.conversion_rate, self.precision("base_paid_amount"))
		)
		self.outstanding_amount = flt(
			self.outstanding_amount - paid_in_party_currency, self.precision("outstanding_amount")
		)

	def flag_zero_rates_entered(self):
		# set_missing_values fills a left-out rate with 0, so a 0 entered with no discount or margin is told apart here
		for item in self.get("items") or []:
			item.flags.keep_zero_rate = (
				item.get("rate") is not None
				and not item.flags.rate_left_out
				and not flt(item.rate)
				and not any(
					flt(item.get(field))
					for field in ("discount_percentage", "discount_amount", "margin_rate_or_amount")
				)
			)

	def set_missing_values(self, for_validate=False):
		if frappe.in_test:
			for fieldname in ["posting_date", "transaction_date"]:
				if self.meta.get_field(fieldname) and not self.get(fieldname):
					self.set(fieldname, today())
					break

	def calculate_taxes_and_totals_with_advances(self):
		if not self.should_allocate_advances():
			self.calculate_taxes_and_totals()
			return

		from erpnext.accounts.services.advances import set_advances

		# rows of the previous save may be used up elsewhere; allocation needs fresh totals and vice versa
		self.set("advances", [])
		self.calculate_taxes_and_totals()
		set_advances(self)
		if self.advances:
			self.calculate_taxes_and_totals()

	def should_allocate_advances(self) -> bool:
		if self.doctype not in ("Sales Invoice", "Purchase Invoice"):
			return False

		pos_check_field = "is_pos" if self.doctype == "Sales Invoice" else "is_paid"
		return bool(cint(self.allocate_advances_automatically) and not cint(self.get(pos_check_field)))

	def calculate_taxes_and_totals(self):
		from erpnext.controllers.taxes_and_totals import calculate_taxes_and_totals

		calculate_taxes_and_totals(self)

		if self.doctype in (
			"Sales Order",
			"Delivery Note",
			"Sales Invoice",
			"POS Invoice",
		):
			self.calculate_commission()
			self.calculate_contribution()

	def validate_date_with_fiscal_year(self):
		date_field = None
		if self.meta.get_field("posting_date"):
			date_field = "posting_date"
		elif self.meta.get_field("transaction_date"):
			date_field = "transaction_date"

		if not date_field or not self.get(date_field):
			return

		if self.meta.get_field("fiscal_year"):
			validate_fiscal_year(
				self.get(date_field),
				self.fiscal_year,
				self.company,
				self.meta.get_label(date_field),
				self,
			)
		else:
			get_fiscal_year(
				self.get(date_field),
				company=self.company,
				label=self.meta.get_label(date_field),
			)

	def validate_due_date(self):
		if self.get("is_pos") or self.doctype not in ["Sales Invoice", "Purchase Invoice"]:
			return

		from erpnext.accounts.party import validate_due_date

		posting_date = (
			self.posting_date if self.doctype == "Sales Invoice" else (self.bill_date or self.posting_date)
		)

		# skip due date validation for records via Data Import
		if frappe.flags.in_import and getdate(self.due_date) < getdate(posting_date):
			self.due_date = posting_date

		elif self.doctype in ["Sales Invoice", "Purchase Invoice"]:
			bill_date = self.bill_date if self.doctype == "Purchase Invoice" else None

			validate_due_date(
				posting_date=posting_date,
				due_date=self.due_date,
				bill_date=bill_date,
				template_name=self.payment_terms_template,
				doctype=self.doctype,
			)

	def set_price_list_currency(self, buying_or_selling):
		if self.meta.get_field("posting_date"):
			transaction_date = self.posting_date
		else:
			transaction_date = self.transaction_date

		if self.meta.get_field("currency"):
			# price list part
			if buying_or_selling.lower() == "selling":
				fieldname = "selling_price_list"
				args = "for_selling"
			else:
				fieldname = "buying_price_list"
				args = "for_buying"

			if self.meta.get_field(fieldname) and self.get(fieldname):
				previous_price_list_currency = self.price_list_currency
				self.price_list_currency = frappe.db.get_value("Price List", self.get(fieldname), "currency")

				if self.price_list_currency == self.company_currency:
					self.plc_conversion_rate = 1.0

				elif self.price_list_currency != self.currency and (
					not self.plc_conversion_rate
					or (
						previous_price_list_currency
						and previous_price_list_currency != self.price_list_currency
					)
				):
					self.plc_conversion_rate = get_exchange_rate(
						self.price_list_currency, self.company_currency, transaction_date, args
					)

			# currency
			if not self.currency:
				self.currency = self.price_list_currency
				self.conversion_rate = self.plc_conversion_rate
			elif self.currency == self.company_currency:
				self.conversion_rate = 1.0
			elif not self.conversion_rate:
				self.conversion_rate = get_exchange_rate(
					self.currency, self.company_currency, transaction_date, args
				)

			if self.price_list_currency == self.currency:
				self.plc_conversion_rate = self.conversion_rate

	def on_recurring(self, reference_doc, auto_repeat_doc):
		self.refresh_exchange_rates()

	def refresh_exchange_rates(self):
		if not self.meta.get_field("conversion_rate"):
			return

		transaction_date = self.get("posting_date") or self.get("transaction_date")
		args = "for_buying" if self.meta.get_field("buying_price_list") else "for_selling"

		for currency_field, rate_field in (
			("currency", "conversion_rate"),
			("price_list_currency", "plc_conversion_rate"),
		):
			currency = self.get(currency_field)
			if not currency or currency == self.company_currency:
				continue

			exchange_rate = get_exchange_rate(currency, self.company_currency, transaction_date, args)
			if not exchange_rate:
				frappe.throw(
					_(
						"Cannot create recurring document: no exchange rate found for {0} to {1} on {2}. Please create a Currency Exchange record."
					).format(currency, self.company_currency, transaction_date),
					title=_("Exchange Rate Not Found"),
				)
			self.set(rate_field, exchange_rate)

	def set_missing_item_details(self, for_validate=False):
		"""set missing item values"""
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		if hasattr(self, "items"):
			parent_dict = {}
			for fieldname in self.meta.get_valid_columns():
				parent_dict[fieldname] = self.get(fieldname)

			if self.doctype in ["Quotation", "Sales Order", "Delivery Note", "Sales Invoice"]:
				document_type = f"{self.doctype} Item"
				parent_dict.update({"document_type": document_type})

			# party_name field used for customer in quotation
			if (
				self.doctype == "Quotation"
				and self.quotation_to == "Customer"
				and parent_dict.get("party_name")
			):
				parent_dict.update({"customer": parent_dict.get("party_name")})

			self.pricing_rules = []
			removed_pricing_rules = set()

			for item in self.get("items"):
				if item.get("item_code"):
					ctx: frappe._dict = frappe._dict(parent_dict.copy())
					ctx.update(item.as_dict())

					ctx.update(
						{
							"doctype": self.doctype,
							"name": self.name,
							"child_doctype": item.doctype,
							"child_docname": item.name,
							"ignore_pricing_rule": (
								self.ignore_pricing_rule if hasattr(self, "ignore_pricing_rule") else 0
							),
						}
					)

					if not ctx.transaction_date:
						ctx.transaction_date = ctx.posting_date

					if self.get("is_subcontracted"):
						ctx.is_subcontracted = self.is_subcontracted

					ret = _get_item_details(ctx, self, for_validate=for_validate, overwrite_warehouse=False)
					if ret.get("pricing_rule_removed"):
						removed_pricing_rules.update(
							set(get_applied_pricing_rules(ctx.get("pricing_rules")))
							- set(get_applied_pricing_rules(ret.get("pricing_rules")))
						)
					if item.get("rate") is None:
						item.flags.rate_left_out = True
					for fieldname, value in ret.items():
						if item.meta.get_field(fieldname) and value is not None:
							if (
								item.get(fieldname) is None
								or fieldname in force_item_fields
								or (
									fieldname in ["serial_no", "batch_no"]
									and item.get("use_serial_batch_fields")
								)
							):
								item.set(fieldname, value)

								if fieldname == "batch_no" and item.batch_no and not item.is_free_item:
									if ret.get("rate"):
										item.set("rate", ret.get("rate"))

									if not item.get("price_list_rate") and ret.get("price_list_rate"):
										item.set("price_list_rate", ret.get("price_list_rate"))

							elif fieldname in ["cost_center", "conversion_factor"] and not item.get(
								fieldname
							):
								item.set(fieldname, value)
							elif fieldname == "item_tax_rate" and not (
								self.get("is_return") and self.get("return_against")
							):
								item.set(fieldname, value)
							elif fieldname == "serial_no":
								# Ensure that serial numbers are matched against Stock UOM
								item_conversion_factor = item.get("conversion_factor") or 1.0
								item_qty = abs(item.get("qty")) * item_conversion_factor

								if item_qty != len(get_serial_nos(item.get("serial_no"))):
									item.set(fieldname, value)

							elif (
								ret.get("pricing_rule_removed")
								and value is not None
								and fieldname
								in [
									"price_list_rate",
									"discount_percentage",
									"discount_amount",
									"rate",
									"margin_rate_or_amount",
									"margin_type",
									"remove_free_item",
								]
							):
								# reset pricing rule fields if pricing_rule_removed
								item.set(fieldname, value)

							elif fieldname == "expense_account" and not item.get("expense_account"):
								item.expense_account = value

					if self.doctype in ["Purchase Invoice", "Sales Invoice"] and item.meta.get_field(
						"is_fixed_asset"
					):
						item.set("is_fixed_asset", ret.get("is_fixed_asset", 0))

					if self.doctype in ["Purchase Invoice", "Sales Invoice"] and item.meta.get_field(
						"tax_withholding_category",
					):
						if not item.get("tax_withholding_category") and ret.get("tax_withholding_category"):
							item.set("tax_withholding_category", ret.get("tax_withholding_category"))

					# Double check for cost center
					# Items add via promotional scheme may not have cost center set
					if hasattr(item, "cost_center") and not item.get("cost_center"):
						item.set(
							"cost_center",
							self.get("cost_center") or erpnext.get_default_cost_center(self.company),
						)

					if ret.get("pricing_rules"):
						self.apply_pricing_rule_on_items(item, ret)
						self.set_pricing_rule_details(item, ret)
				else:
					# Transactions line item without item code

					uom = item.get("uom")
					stock_uom = item.get("stock_uom")
					if bool(uom) != bool(stock_uom):  # xor
						item.stock_uom = item.uom = uom or stock_uom

					# UOM cannot be zero so substitute as 1
					item.conversion_factor = (
						get_uom_conv_factor(item.get("uom"), item.get("stock_uom"))
						or item.get("conversion_factor")
						or 1
					)

			if removed_pricing_rules:
				# Keep free items when the same rule still applies to another row.
				removed_pricing_rules.difference_update(row.pricing_rule for row in self.pricing_rules)
				for item in self.items[:]:
					if (
						item.get("is_free_item")
						and item.get("pricing_rules") in removed_pricing_rules
						and not frappe.get_cached_value(
							"Pricing Rule", item.pricing_rules, "dont_enforce_free_item_qty"
						)
					):
						self.remove(item)

			if self.doctype == "Purchase Invoice":
				self.set_expense_account(for_validate)

	def apply_pricing_rule_on_items(self, item, pricing_rule_args):
		if not pricing_rule_args.get("validate_applied_rule", 0):
			# if user changed the discount percentage then set user's discount percentage ?
			if pricing_rule_args.get("price_or_product_discount") == "Price":
				item.set("pricing_rules", pricing_rule_args.get("pricing_rules"))
				if pricing_rule_args.get("apply_rule_on_other_items"):
					other_items = json.loads(pricing_rule_args.get("apply_rule_on_other_items"))
					if other_items and item.item_code not in other_items:
						return

				item.set("discount_percentage", pricing_rule_args.get("discount_percentage"))
				item.set("discount_amount", pricing_rule_args.get("discount_amount"))
				if (
					pricing_rule_args.get("has_pricing_rule_for_rate")
					or pricing_rule_args.get("pricing_rule_for") == "Rate"
				):
					item.set("price_list_rate", pricing_rule_args.get("price_list_rate"))

				if item.get("price_list_rate"):
					item.rate = flt(
						item.price_list_rate * (1.0 - (flt(item.discount_percentage) / 100.0)),
						item.precision("rate"),
					)

					if item.get("discount_amount"):
						item.rate = item.price_list_rate - item.discount_amount

				if item.get("apply_discount_on_discounted_rate") and pricing_rule_args.get("rate"):
					item.rate = pricing_rule_args.get("rate")

			elif pricing_rule_args.get("free_item_data"):
				apply_pricing_rule_for_free_items(self, pricing_rule_args.get("free_item_data"))

	def validate_applied_pricing_rules(self):
		if self.get("ignore_pricing_rule"):
			return

		for item in self.get("items"):
			for pricing_rule in get_applied_pricing_rules(item.get("pricing_rules")):
				pricing_rule_doc = frappe.get_cached_doc("Pricing Rule", pricing_rule)
				if pricing_rule_doc.validate_applied_rule and not is_pricing_rule_given(
					item, pricing_rule_doc, self.currency
				):
					frappe.msgprint(
						_("Row {0}: user has not applied the rule {1} on the item {2}").format(
							item.idx,
							frappe.bold(get_link_to_form("Pricing Rule", pricing_rule)),
							frappe.bold(item.item_code),
						)
					)

	def set_pricing_rule_details(self, item_row, args):
		pricing_rules = get_applied_pricing_rules(args.get("pricing_rules"))
		if not pricing_rules:
			return

		for pricing_rule in pricing_rules:
			self.append(
				"pricing_rules",
				{
					"pricing_rule": pricing_rule,
					"item_code": item_row.item_code,
					"child_docname": item_row.name,
					"rule_applied": True,
				},
			)

	def get_gl_dict(self, args, account_currency=None, item=None):
		from erpnext.accounts.services.base_gl_composer import get_gl_dict

		return get_gl_dict(self, args, account_currency, item)

	def get_voucher_subtype(self):
		from erpnext.accounts.services.base_gl_composer import get_voucher_subtype

		return get_voucher_subtype(self)

	def get_value_in_transaction_currency(self, account_currency, gl_dict, field):
		from erpnext.accounts.services.base_gl_composer import get_value_in_transaction_currency

		return get_value_in_transaction_currency(self, account_currency, gl_dict, field)

	def validate_zero_qty_for_return_invoices_with_stock(self):
		rows = []
		for item in self.items:
			if not (flt(item.qty) or flt(item.get("rejected_qty"))):
				rows.append(item)
		if rows:
			frappe.throw(
				_(
					"For Return Invoices with Stock effect, '0' qty Items are not allowed. Following rows are affected: {0}"
				).format(frappe.bold(comma_and(["#" + str(x.idx) for x in rows])))
			)

	def is_stock_receipt(self) -> bool:
		"""Whether this document receives material into a warehouse."""
		return self.doctype == "Purchase Receipt" or (
			self.doctype == "Purchase Invoice" and self.update_stock
		)

	def validate_qty_is_not_zero(self):
		if self.flags.allow_zero_qty:
			return

		for item in self.items:
			if self.is_stock_receipt() and item.get("rejected_qty"):
				continue

			if not flt(item.qty):
				frappe.throw(
					msg=_("Row #{0}: Quantity for Item {1} cannot be zero.").format(
						item.idx, frappe.bold(item.item_code)
					),
					title=_("Invalid Quantity"),
					exc=InvalidQtyError,
				)

	def validate_account_currency(self, account, account_currency=None):
		from erpnext.accounts.services.base_gl_composer import validate_account_currency

		return validate_account_currency(self, account, account_currency)

	def clear_unallocated_advances(self, childtype, parentfield):
		self.set(parentfield, self.get(parentfield, {"allocated_amount": ["not in", [0, None, ""]]}))

		doctype = frappe.qb.DocType(childtype)
		frappe.qb.from_(doctype).delete().where(
			(doctype.parentfield == parentfield)
			& (doctype.parent == self.name)
			& (doctype.allocated_amount == 0)
		).run()

	@frappe.whitelist()
	def apply_shipping_rule(self):
		if self.shipping_rule:
			shipping_rule = frappe.get_doc("Shipping Rule", self.shipping_rule)
			shipping_rule.apply(self)

		if self.shipping_rule or self.get("taxes", {"set_by_shipping_rule": 1}):
			self.calculate_taxes_and_totals()

	def get_shipping_address(self):
		"""Returns Address object from shipping address fields if present"""

		# shipping address fields can be `shipping_address_name` or `shipping_address`
		# try getting value from both

		for fieldname in ("shipping_address_name", "shipping_address"):
			shipping_field = self.meta.get_field(fieldname)
			if shipping_field and shipping_field.fieldtype == "Link":
				if self.get(fieldname):
					return frappe.get_doc("Address", self.get(fieldname))

		return {}

	@frappe.whitelist()
	def set_advances(self):
		from erpnext.accounts.services.advances import set_advances

		# Advance rows show voucher amounts and remarks. Saving the invoice fills them without this check.
		if not self.flags.ignore_permissions and not (
			frappe.has_permission("Payment Entry", "read") and frappe.has_permission("Journal Entry", "read")
		):
			frappe.throw(
				_("You need read permission on {0} and {1} to get advances.").format(
					_("Payment Entry"), _("Journal Entry")
				),
				frappe.PermissionError,
				title=_("Not Permitted"),
			)

		set_advances(self)

	def get_advance_entries(self, include_unallocated=True):
		from erpnext.accounts.services.advances import get_advance_entries

		return get_advance_entries(self, include_unallocated)

	def is_inclusive_tax(self):
		is_inclusive = cint(frappe.get_single_value("Accounts Settings", "show_inclusive_tax_in_print"))

		if is_inclusive:
			is_inclusive = 0
			if self.get("taxes", filters={"included_in_print_rate": 1}):
				is_inclusive = 1

		return is_inclusive

	def should_show_taxes_as_table_in_print(self):
		return cint(frappe.get_single_value("Accounts Settings", "show_taxes_as_table_in_print"))

	def validate_advance_entries(self):
		from erpnext.accounts.services.advances import validate_advance_entries

		validate_advance_entries(self)

	def set_advance_gain_or_loss(self):
		from erpnext.accounts.services.advances import set_advance_gain_or_loss

		set_advance_gain_or_loss(self)

	def gain_loss_journal_already_booked(
		self, gain_loss_account, exc_gain_loss, ref2_dt, ref2_dn, ref2_detail_no
	) -> bool:
		from erpnext.accounts.services.exchange_gain_loss import gain_loss_journal_already_booked

		return gain_loss_journal_already_booked(
			gain_loss_account, exc_gain_loss, ref2_dt, ref2_dn, ref2_detail_no
		)

	def make_exchange_gain_loss_journal(
		self, args: dict | None = None, dimensions_dict: dict | None = None
	) -> None:
		from erpnext.accounts.services.exchange_gain_loss import make_exchange_gain_loss_journal

		make_exchange_gain_loss_journal(self, args, dimensions_dict)

	def is_payable_account(self, reference_doctype, account):
		from erpnext.accounts.services.exchange_gain_loss import is_payable_account

		return is_payable_account(reference_doctype, account)

	def update_against_document_in_jv(self):
		"""
		Links invoice and advance voucher:
		        1. cancel advance voucher
		        2. split into multiple rows if partially adjusted, assign against voucher
		        3. submit advance voucher
		"""

		if self.doctype == "Sales Invoice":
			party_type = "Customer"
			party = self.customer
			party_account = self.debit_to
			dr_or_cr = "credit_in_account_currency"
		else:
			party_type = "Supplier"
			party = self.supplier
			party_account = self.credit_to
			dr_or_cr = "debit_in_account_currency"

		from erpnext.accounts.services.exchange_gain_loss import get_exchange_gain_loss_account

		lst = []
		for d in self.get("advances"):
			if flt(d.allocated_amount) > 0:
				is_gain = (
					flt(d.get("exchange_gain_loss")) > 0
					if party_type == "Customer"
					else flt(d.get("exchange_gain_loss")) < 0
				)
				args = frappe._dict(
					{
						"voucher_type": d.reference_type,
						"voucher_no": d.reference_name,
						"voucher_detail_no": d.reference_row,
						"against_voucher_type": self.doctype,
						"against_voucher": self.name,
						"account": party_account,
						"party_type": party_type,
						"party": party,
						"is_advance": "Yes",
						"dr_or_cr": dr_or_cr,
						"unadjusted_amount": flt(d.advance_amount),
						"allocated_amount": flt(d.allocated_amount),
						"precision": d.precision("advance_amount"),
						"exchange_rate": (
							self.conversion_rate
							if self.party_account_currency != self.company_currency
							else 1
						),
						"grand_total": (
							self.base_grand_total
							if self.party_account_currency == self.company_currency
							else self.grand_total
						),
						"outstanding_amount": self.outstanding_amount,
						"difference_account": get_exchange_gain_loss_account(self.company, is_gain),
						"exchange_gain_loss": flt(d.get("exchange_gain_loss")),
						"difference_posting_date": d.get("difference_posting_date"),
					}
				)
				lst.append(args)

		if lst:
			from erpnext.accounts.utils import reconcile_against_document

			# pass dimension values to utility method
			active_dimensions = get_dimensions()[0]
			for x in lst:
				for dim in active_dimensions:
					if self.get(dim.fieldname):
						x.update({dim.fieldname: self.get(dim.fieldname)})
			reconcile_against_document(lst, active_dimensions=active_dimensions)

	def cancel_system_generated_credit_debit_notes(self):
		# Cancel 'Credit/Debit' Note Journal Entries, if found.
		if self.doctype in ["Sales Invoice", "Purchase Invoice"]:
			voucher_type = "Credit Note" if self.doctype == "Sales Invoice" else "Debit Note"
			journals = frappe.db.get_all(
				"Journal Entry",
				filters={
					"is_system_generated": 1,
					"reference_type": self.doctype,
					"reference_name": self.name,
					"voucher_type": voucher_type,
					"docstatus": 1,
				},
				pluck="name",
			)
			for x in journals:
				frappe.get_doc("Journal Entry", x).cancel()

	def on_cancel(self):
		from erpnext.accounts.doctype.bank_transaction.bank_transaction import (
			remove_from_bank_transaction,
		)
		from erpnext.accounts.utils import (
			cancel_common_party_journal,
			cancel_exchange_gain_loss_journal,
			unlink_ref_doc_from_payment_entries,
		)

		remove_from_bank_transaction(self.doctype, self.name)

		if self.doctype in ["Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry"]:
			self.cancel_system_generated_credit_debit_notes()

			# Cancel Exchange Gain/Loss Journal before unlinking
			cancel_exchange_gain_loss_journal(self)
			cancel_common_party_journal(self)

			if frappe.get_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice"):
				unlink_ref_doc_from_payment_entries(self)

		elif self.doctype in ["Sales Order", "Purchase Order"]:
			if frappe.get_single_value("Accounts Settings", "unlink_advance_payment_on_cancelation_of_order"):
				unlink_ref_doc_from_payment_entries(self)
				self.set_total_advance_paid()

			if self.doctype == "Sales Order":
				self.unlink_ref_doc_from_po()

	def unlink_ref_doc_from_po(self):
		so_items = [item.name for item in self.items]
		filters = {
			"sales_order": self.name,
			"sales_order_item": ["in", so_items],
			"docstatus": ["<", 2],
		}

		linked_po_items = frappe.get_all(
			"Purchase Order Item", filters=filters, fields=["parent", "sales_order_item"]
		)
		if not linked_po_items:
			return

		frappe.db.set_value("Purchase Order Item", filters, {"sales_order": None, "sales_order_item": None})
		self.update_ordered_qty_in_items({item.sales_order_item for item in linked_po_items})

		linked_po = sorted({item.parent for item in linked_po_items})
		frappe.msgprint(_("Purchase Orders {0} are unlinked").format("\n".join(linked_po)))

	def update_ordered_qty_in_items(self, so_items: set[str]):
		purchase_order_item = frappe.qb.DocType("Purchase Order Item")
		ordered_qty = dict(
			frappe.qb.from_(purchase_order_item)
			.select(purchase_order_item.sales_order_item, Sum(purchase_order_item.stock_qty))
			.where(
				purchase_order_item.sales_order_item.isin(list(so_items))
				& (purchase_order_item.docstatus == 1)
			)
			.groupby(purchase_order_item.sales_order_item)
			.run()
		)

		items_by_ordered_qty = defaultdict(list)
		for so_item in so_items:
			items_by_ordered_qty[flt(ordered_qty.get(so_item))].append(so_item)

		for qty, items in items_by_ordered_qty.items():
			frappe.db.set_value("Sales Order Item", {"name": ["in", items]}, "ordered_qty", qty)

	def get_company_default(self, fieldname, ignore_validation=False):
		from erpnext.accounts.utils import _get_company_default

		return _get_company_default(self.company, fieldname, ignore_validation=ignore_validation)

	def get_stock_items(self):
		stock_items = []
		item_codes = list(set(item.item_code for item in self.get("items")))
		if item_codes:
			stock_items = frappe.db.get_values(
				"Item", {"name": ["in", item_codes], "is_stock_item": 1}, pluck="name", cache=True
			)

		return stock_items

	def get_asset_items(self):
		asset_items = []
		item_codes = list(set(item.item_code for item in self.get("items")))
		if item_codes:
			asset_items = frappe.db.get_values(
				"Item", {"name": ["in", item_codes], "is_fixed_asset": 1}, pluck="name", cache=True
			)

		return asset_items

	def calculate_total_advance_from_ledger(self):
		from erpnext.accounts.services.advances import calculate_total_advance_from_ledger

		return calculate_total_advance_from_ledger(self)

	def set_total_advance_paid(self):
		from erpnext.accounts.services.advances import set_total_advance_paid

		set_total_advance_paid(self)

	def set_advance_payment_status(self):
		from erpnext.accounts.services.advances import set_advance_payment_status

		set_advance_payment_status(self)

	@property
	def company_abbr(self):
		if not hasattr(self, "_abbr"):
			self._abbr = frappe.get_cached_value("Company", self.company, "abbr")

		return self._abbr

	def raise_missing_debit_credit_account_error(self, party_type, party):
		"""Raise an error if debit to/credit to account does not exist."""
		db_or_cr = (
			frappe.bold(_("Debit To")) if self.doctype == "Sales Invoice" else frappe.bold(_("Credit To"))
		)
		rec_or_pay = "Receivable" if self.doctype == "Sales Invoice" else "Payable"

		link_to_party = frappe.utils.get_link_to_form(party_type, party)
		link_to_company = frappe.utils.get_link_to_form("Company", self.company)

		message = _("{0} Account not found against Customer {1}.").format(db_or_cr, frappe.bold(party) or "")
		message += "<br>" + _("Please set one of the following:") + "<br>"
		message += (
			"<br><ul><li>"
			+ _("'Account' in the Accounting section of Customer {0}").format(link_to_party)
			+ "</li>"
		)
		message += (
			"<li>"
			+ _("'Default {0} Account' in Company {1}").format(rec_or_pay, link_to_company)
			+ "</li></ul>"
		)

		frappe.throw(message, title=_("Account Missing"), exc=AccountMissingError)

	def get_party(self) -> tuple[str | None, str | None]:
		from erpnext.accounts.services.party_validation import PartyValidator

		return PartyValidator(self).get_party()

	def delink_advance_entries(self, linked_doc_name):
		from erpnext.accounts.services.advances import delink_advance_entries

		delink_advance_entries(self, linked_doc_name)

	def group_similar_items(self):
		grouped_items = {}
		# to update serial number in print
		count = 0

		fields_to_group = frappe.get_hooks("fields_for_group_similar_items")
		fields_to_group = set(fields_to_group)

		for item in self.items:
			item_values = grouped_items.setdefault(item.item_code, defaultdict(int))

			for field in fields_to_group:
				item_values[field] += item.get(field, 0)

		duplicate_list = []
		for item in self.items:
			if item.item_code in grouped_items:
				count += 1

				for field in fields_to_group:
					item.set(field, grouped_items[item.item_code][field])

				if item.qty:
					item.rate = flt(flt(item.amount) / flt(item.qty), item.precision("rate"))
				else:
					item.rate = 0

				item.idx = count
				del grouped_items[item.item_code]
			else:
				duplicate_list.append(item)
		for item in duplicate_list:
			self.remove(item)

	def is_rounded_total_disabled(self):
		if self.meta.get_field("disable_rounded_total"):
			return self.disable_rounded_total
		else:
			return frappe.db.get_single_value("Global Defaults", "disable_rounded_total")

	def is_internal_transfer(self) -> bool:
		from erpnext.accounts.services.internal_transfer import InternalTransferService

		return InternalTransferService(self).is_internal_transfer()

	def process_common_party_accounting(self) -> None:
		from erpnext.accounts.services.internal_transfer import InternalTransferService

		InternalTransferService(self).process_common_party_accounting()

	def get_common_party_link(self) -> frappe._dict | None:
		from erpnext.accounts.services.internal_transfer import InternalTransferService

		return InternalTransferService(self).get_common_party_link()

	def create_advance_and_reconcile(self, party_link):
		from erpnext.accounts.services.advances import create_advance_and_reconcile

		create_advance_and_reconcile(self, party_link)

	def check_conversion_rate(self):
		default_currency = erpnext.get_company_currency(self.company)
		if not default_currency:
			throw(_("Please enter default currency in Company Master"))

		if not self.conversion_rate:
			throw(_("Conversion rate cannot be 0"))

		if self.currency == default_currency and flt(self.conversion_rate) != 1.00:
			throw(_("Conversion rate must be 1.00 if document currency is same as company currency"))

		if self.currency != default_currency and flt(self.conversion_rate) == 1.00:
			frappe.msgprint(
				_("Conversion rate is 1.00, but document currency is different from company currency")
			)

	def check_finance_books(self, item, asset):
		if (
			len(asset.finance_books) > 1
			and not item.get("finance_book")
			and not self.get("finance_book")
			and asset.finance_books[0].finance_book
		):
			frappe.throw(
				_("Select finance book for the item {0} at row {1}").format(item.item_code, item.idx)
			)

	def check_if_fields_updated(self, fields_to_check, child_tables):
		from erpnext.accounts.services.child_item_update import check_if_child_table_updated

		doc_before_update = self.get_doc_before_save()
		accounting_dimensions = [*get_accounting_dimensions(), "cost_center", "project"]

		fields_to_check += accounting_dimensions
		for field in fields_to_check:
			if doc_before_update.get(field) != self.get(field):
				return True

		for table in child_tables:
			if check_if_child_table_updated(
				doc_before_update.get(table), self.get(table), child_tables[table]
			):
				return True

		return False

	def repost_accounting_entries(self):
		repost_ledger = frappe.new_doc("Repost Accounting Ledger")
		repost_ledger.company = self.company
		repost_ledger.append("vouchers", {"voucher_type": self.doctype, "voucher_no": self.name})
		repost_ledger.flags.ignore_permissions = True
		repost_ledger.insert()
		repost_ledger.submit()

	def get_advance_payment_doctypes(self, payment_type=None) -> list:
		return _get_advance_payment_doctypes(payment_type=payment_type)

	def set_transaction_currency_and_rate_in_gl_map(self, gl_entries: list) -> None:
		from erpnext.accounts.services.exchange_gain_loss import set_transaction_currency_and_rate_in_gl_map

		set_transaction_currency_and_rate_in_gl_map(self, gl_entries)

	@property
	def has_mapped_discount(self):
		return any(item.get("mapped_additional_discount_amount") for item in self.get("items"))

	@property
	def has_cash_discount(self):
		return bool(self.get("is_cash_or_non_trade_discount") and self.get("discount_amount"))

	def drop_mapped_discount(self, item):
		item.mapped_additional_discount_amount = 0
		self.clear_stale_mapped_discount_total()

	def clear_stale_mapped_discount_total(self):
		if not self.has_mapped_discount:
			self.discount_amount = 0

	@property
	def is_discount_header_derived(self):
		precision = self.precision("discount_amount")
		return (
			self.get("apply_discount_on") == "Net Total"
			and not flt(self.get("additional_discount_percentage"))
			and flt(self.get("discount_amount"), precision)
			== flt(sum(flt(item.distributed_discount_amount) for item in self.items), precision)
		)

	def sync_mapped_discount_with_header(self):
		previous = self.get_doc_before_save()
		if not previous:
			return

		header_changed = any(self.has_value_changed(field) for field in ADDITIONAL_DISCOUNT_FIELDS)
		if self.has_mapped_discount and header_changed and not self.is_discount_header_derived:
			for item in self.items:
				item.mapped_additional_discount_amount = 0
		elif previous.has_mapped_discount and not header_changed:
			self.clear_stale_mapped_discount_total()

	def is_same_transaction_side(self, source_doc):
		return any(
			self.doctype in transaction_types and source_doc.doctype in transaction_types
			for transaction_types in (PURCHASE_TRANSACTION_TYPES, SALES_TRANSACTION_TYPES)
		)

	def before_mapping(self, source_doc, table_maps):
		if not self.get("items") or not self.is_same_transaction_side(source_doc):
			return

		if self.has_cash_discount:
			self.keep_cash_discount(source_doc)
		elif self.has_different_discount(source_doc):
			self.calculate_taxes_and_totals()
			self.move_additional_discount_to_items()
			self.flags.mapped_discount_item_count = len(self.items)

	def after_mapping(self, source_doc):
		cash_discount = self.flags.pop("mapped_cash_discount", None)
		existing_item_count = self.flags.pop("mapped_discount_item_count", None)
		if cash_discount:
			self.update(cash_discount)
			self.calculate_taxes_and_totals()
		elif existing_item_count is None:
			self.set_discount_amount_after_mapping(source_doc)
		else:
			self.apply_source_discount_to_mapped_items(source_doc, existing_item_count)

	def keep_cash_discount(self, source_doc):
		if source_doc.get("discount_amount") or source_doc.has_mapped_discount:
			frappe.throw(
				_("The cash or non-trade discount cannot be combined with the discount of {0}.").format(
					get_link_to_form(source_doc.doctype, source_doc.name)
				),
				title=_("Discounts Cannot Be Combined"),
			)

		self.flags.mapped_cash_discount = {field: self.get(field) for field in ADDITIONAL_DISCOUNT_FIELDS}

	def has_different_discount(self, source_doc):
		if not flt(self.get("discount_amount")) and not flt(source_doc.get("discount_amount")):
			return False

		discount_percentage = flt(self.get("additional_discount_percentage"))
		return not (
			discount_percentage
			and discount_percentage == flt(source_doc.get("additional_discount_percentage"))
			and self.get("apply_discount_on") == source_doc.get("apply_discount_on")
		)

	def apply_source_discount_to_mapped_items(self, source_doc, existing_item_count):
		if len(self.items) == existing_item_count:
			self.update({"additional_discount_percentage": 0, "discount_amount": 0})
		else:
			with self.mapped_items_only(existing_item_count):
				self.update({field: source_doc.get(field) for field in ADDITIONAL_DISCOUNT_FIELDS})
				self.set_discount_amount_after_mapping(source_doc)
				self.calculate_taxes_and_totals()
				self.move_additional_discount_to_items()

		self.calculate_taxes_and_totals()

	@contextmanager
	def mapped_items_only(self, existing_item_count):
		existing_items = self.items[:existing_item_count]
		self.set("items", self.items[existing_item_count:])
		try:
			yield
		finally:
			self.set("items", existing_items + self.items)

	def move_additional_discount_to_items(self):
		if not self.discount_amount or self.has_mapped_discount:
			return

		for item in self.items:
			billed_stock_qty = get_billed_stock_qty(self, item)
			if billed_stock_qty:
				item.mapped_additional_discount_amount = flt(
					flt(item.distributed_discount_amount) / billed_stock_qty,
					item.precision("mapped_additional_discount_amount"),
				)

	def set_discount_amount_after_mapping(self, source_doc):
		"""
		Ensures that Additional Discount Amount is not copied repeatedly
		for multiple mappings of a single source transaction.
		"""

		if not self.is_same_transaction_side(source_doc):
			return

		# ensure both doctypes have discount_amount field
		if not self.meta.get_field("discount_amount") or not source_doc.meta.get_field("discount_amount"):
			return

		# ensure discount_amount is set in source doc
		if not source_doc.discount_amount:
			return

		if source_doc.has_mapped_discount:
			self.clear_stale_mapped_discount_total()
			self.calculate_taxes_and_totals()
			return

		# ensure additional_discount_percentage is not set in the source doc
		if source_doc.get("additional_discount_percentage"):
			return

		item_doctype = self.meta.get_field("items").options
		doctype_table = frappe.qb.DocType(self.doctype)
		item_table = frappe.qb.DocType(item_doctype)

		is_same_doctype = self.doctype == source_doc.doctype
		is_return = self.get("is_return") and is_same_doctype

		if is_same_doctype and not is_return:
			# should never happen
			# you don't map to the same doctype without it being a return
			return

		query = (
			frappe.qb.from_(doctype_table)
			.where(doctype_table.docstatus == 1)
			.where(doctype_table.discount_amount != 0)
			.select(Sum(doctype_table.discount_amount))
		)

		if is_return:
			query = query.where(doctype_table.is_return == 1).where(
				doctype_table.return_against == source_doc.name
			)

		else:
			item_meta = frappe.get_meta(item_doctype)
			reference_fieldname = next(
				(
					row.fieldname
					for row in item_meta.fields
					if row.fieldtype == "Link"
					and row.options == source_doc.doctype
					and not row.get("is_custom_field")
				),
				None,
			)

			if not reference_fieldname:
				return

			linked_documents = (
				frappe.qb.from_(item_table)
				.select(item_table.parent)
				.where(item_table[reference_fieldname] == source_doc.name)
				.distinct()
			)
			documents_with_mapped_discount = (
				frappe.qb.from_(item_table)
				.select(item_table.parent)
				.where(item_table.parent.isin(linked_documents))
				.where(item_table.mapped_additional_discount_amount != 0)
			)
			query = query.where(doctype_table.name.isin(linked_documents)).where(
				doctype_table.name.notin(documents_with_mapped_discount)
			)

		result = query.run()
		if not result:
			return

		discount_already_applied = flt(result[0][0])
		if not is_return:
			discount_already_applied += self.get_mapped_discount_applied(source_doc, reference_fieldname)
		if not discount_already_applied:
			return

		if is_return:
			# returns have negative discount
			discount_already_applied *= -1

		discount_amount = max(source_doc.discount_amount - discount_already_applied, 0)
		if discount_amount and is_return:
			discount_amount *= -1

		self.discount_amount = flt(discount_amount, self.precision("discount_amount"))

		self.calculate_taxes_and_totals()

	def get_mapped_discount_applied(self, source_doc, reference_fieldname):
		item_table = frappe.qb.DocType(self.meta.get_field("items").options)
		linked_rows = (
			frappe.qb.from_(item_table)
			.where(item_table.docstatus == 1)
			.where(item_table[reference_fieldname] == source_doc.name)
			.where(item_table.mapped_additional_discount_amount != 0)
		)
		applied = flt(
			linked_rows.select(
				Sum(
					item_table.mapped_additional_discount_amount
					* item_table.qty
					* item_table.conversion_factor
				)
			).run()[0][0]
		)
		if self.doctype == "Purchase Invoice":
			applied += self.get_mapped_discount_on_billed_rejected_qty(linked_rows, item_table)

		distributed_discount = sum(flt(item.distributed_discount_amount) for item in source_doc.items)
		if not distributed_discount:
			return applied

		return applied * source_doc.discount_amount / distributed_discount

	def get_mapped_discount_on_billed_rejected_qty(self, linked_rows, item_table):
		invoice = frappe.qb.DocType(self.doctype)
		invoice_fields = (
			invoice.update_stock,
			invoice.is_internal_supplier,
			invoice.represents_company,
			invoice.company,
		)
		invoices = (
			linked_rows.join(invoice)
			.on(invoice.name == item_table.parent)
			.where(item_table.rejected_qty != 0)
			.select(
				*invoice_fields,
				Sum(
					item_table.mapped_additional_discount_amount
					* item_table.rejected_qty
					* item_table.conversion_factor
				).as_("discount"),
			)
			.groupby(invoice.name, *invoice_fields)
		).run(as_dict=True)

		return sum(
			flt(row.discount)
			for row in invoices
			if bills_rejected_quantity(frappe._dict(row, doctype=self.doctype))
		)


from erpnext.accounts.services.advances import (
	get_advance_journal_entries,
	get_advance_payment_entries,
	get_advance_payment_entries_for_regional,
	get_common_query,
)
from erpnext.accounts.services.taxes import (
	add_taxes_from_tax_template,
	get_default_taxes_and_charges,
	get_tax_rate,
	get_taxes_and_charges,
	merge_taxes,
	set_balance_in_account_currency,
	set_child_tax_template_and_map,
	validate_account_head,
	validate_conversion_rate,
	validate_cost_center,
	validate_inclusive_tax,
	validate_taxes_and_charges,
)


def update_invoice_status():
	"""Updates status as Overdue for applicable invoices. Runs daily."""
	today = getdate()
	payment_schedule = frappe.qb.DocType("Payment Schedule")
	for doctype in ("Sales Invoice", "Purchase Invoice"):
		invoice = frappe.qb.DocType(doctype)

		consider_base_amount = invoice.party_account_currency != invoice.currency
		payment_amount = (
			frappe.qb.terms.Case()
			.when(consider_base_amount, payment_schedule.base_payment_amount)
			.else_(payment_schedule.payment_amount)
		)

		payable_amount = (
			frappe.qb.from_(payment_schedule)
			.select(Sum(payment_amount))
			.where((payment_schedule.parent == invoice.name) & (payment_schedule.due_date < today))
		)

		total = (
			frappe.qb.terms.Case()
			.when(invoice.disable_rounded_total == 1, invoice.grand_total)
			.else_(invoice.rounded_total)
		)

		base_total = (
			frappe.qb.terms.Case()
			.when(invoice.disable_rounded_total == 1, invoice.base_grand_total)
			.else_(invoice.base_rounded_total)
		)

		total_amount = frappe.qb.terms.Case().when(consider_base_amount, base_total).else_(total)

		is_overdue = total_amount - invoice.outstanding_amount < payable_amount

		conditions = (
			(invoice.docstatus == 1)
			& (invoice.outstanding_amount > 0)
			& (invoice.status.like("Unpaid%") | invoice.status.like("Partly Paid%"))
			& (
				(((invoice.is_pos == 1) & (invoice.due_date < today)) | is_overdue)
				if doctype == "Sales Invoice"
				else is_overdue
			)
		)

		status = (
			frappe.qb.terms.Case()
			.when(invoice.status.like("%Discounted"), "Overdue and Discounted")
			.else_("Overdue")
		)

		frappe.qb.update(invoice).set("status", status).where(conditions).run()


from erpnext.accounts.services.payment_schedule import (
	get_discount_date,
	get_due_date,
	get_payment_term_details,
	get_payment_terms,
)


def is_pricing_rule_given(item, pricing_rule, currency):
	args = frappe._dict(
		currency=currency,
		price_list_rate=flt(item.price_list_rate),
		conversion_factor=flt(item.conversion_factor) or 1,
		uom=item.get("uom"),
		item_code=item.item_code,
		item_group=item.get("item_group"),
		brand=item.get("brand"),
	)
	rule_rate = get_rate_by_pricing_rule(pricing_rule, args)
	# a lower rate is better for the party, so only a rate above the rule's misses it
	return rule_rate is None or flt(item.rate) <= flt(rule_rate, item.precision("rate"))


def get_supplier_block_status(party_name):
	"""
	Returns a dict containing the values of `on_hold`, `release_date` and `hold_type` of
	a `Supplier`
	"""
	supplier = frappe.get_doc("Supplier", party_name)
	info = {
		"on_hold": supplier.on_hold,
		"release_date": supplier.release_date,
		"hold_type": supplier.hold_type,
	}
	return info


from erpnext.accounts.services.child_item_update import update_child_qty_rate


@erpnext.allow_regional
def validate_regional(doc):
	pass


@erpnext.allow_regional
def validate_einvoice_fields(doc):
	pass


from erpnext.accounts.services.base_gl_composer import (
	update_gl_dict_with_app_based_fields,
	update_gl_dict_with_regional_fields,
)


@frappe.whitelist()
def get_missing_company_details(doctype: str, docname: str):
	from frappe.contacts.doctype.address.address import get_address_display_list

	company = frappe.db.get_value(doctype, docname, "company")
	if doctype in ["Purchase Order", "Purchase Invoice", "Request for Quotation"]:
		company_address = frappe.db.get_value(doctype, docname, "billing_address")
	else:
		company_address = frappe.db.get_value(doctype, docname, "company_address")

	company_details = frappe.get_value(
		"Company", company, ["company_logo", "website", "phone_no", "email"], as_dict=True
	)

	required_fields = [
		company_details.get("phone_no"),
		company_details.get("email"),
	]

	if not all(required_fields) and not frappe.has_permission("Company", "write", throw=False):
		frappe.msgprint(
			_(
				"Some required Company details are missing. You don't have permission to update them. Please contact your System Manager."
			)
		)
		return

	if not company_address and not frappe.has_permission(doctype, "write", throw=False):
		frappe.msgprint(
			_(
				"Company Address is missing. You don't have permission to update it. Please contact your System Manager."
			)
		)
		return

	address_display_list = get_address_display_list("Company", company)
	address_line = address_display_list[0].get("address_line1") if address_display_list else ""
	needs_new_company_address = not address_line

	if needs_new_company_address and not frappe.has_permission("Address", "create", throw=False):
		frappe.msgprint(
			_(
				"Company Address is missing. You don't have permission to create an Address. Please contact your System Manager."
			)
		)
		return

	required_fields.append(company_address)
	required_fields.append(address_line)

	if all(required_fields) and not needs_optional_company_details(company, company_details):
		return False
	return {
		"company_logo": company_details.get("company_logo"),
		"website": company_details.get("website"),
		"phone_no": company_details.get("phone_no"),
		"email": company_details.get("email"),
		"address_line": address_line,
		"company": company,
		"company_address": company_address,
		"name": docname,
	}


def needs_optional_company_details(company, company_details):
	from frappe.model.utils.user_settings import get_user_settings

	if company_details.get("company_logo") and company_details.get("website"):
		return False

	if not frappe.has_permission("Company", "write", doc=company, throw=False):
		return False

	skipped = frappe.parse_json(get_user_settings("Company")).get("skipped_print_details") or []
	return company not in skipped


@frappe.whitelist(methods=["POST"])
def update_company_master_and_address(current_doctype: str, name: str, company: str, details: dict | str):
	from frappe.utils import validate_email_address

	if not frappe.has_permission(current_doctype, "write", doc=name, throw=False):
		frappe.throw(
			_("You don't have permission to update this document. Please contact your System Manager."),
			title=_("Insufficient Permissions"),
		)

	if not frappe.has_permission("Company", "write", doc=company, throw=False):
		frappe.throw(
			_("You don't have permission to update Company details. Please contact your System Manager."),
			title=_("Insufficient Permissions"),
		)

	if isinstance(details, str):
		details = frappe.parse_json(details)

	if details.get("email"):
		validate_email_address(details.get("email"), throw=True)

	company_fields = ["company_logo", "website", "phone_no", "email"]
	company_fields_to_update = {field: details.get(field) for field in company_fields if details.get(field)}

	if company_fields_to_update:
		frappe.db.set_value("Company", company, company_fields_to_update)

	company_address = details.get("company_address")
	if details.get("address_line1"):
		if not frappe.has_permission("Address", "create", throw=False):
			frappe.throw(
				_(
					"You don't have permission to create a Company Address. Please contact your System Manager."
				),
				title=_("Insufficient Permissions"),
			)
		address_doc = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": details.get("address_title"),
				"address_type": details.get("address_type"),
				"address_line1": details.get("address_line1"),
				"address_line2": details.get("address_line2"),
				"city": details.get("city"),
				"state": details.get("state"),
				"pincode": details.get("pincode"),
				"country": details.get("country"),
				"is_your_company_address": 1,
				"links": [{"link_doctype": "Company", "link_name": company}],
			}
		)
		address_doc.insert()
		company_address = address_doc.name

	update_doc_company_address(current_doctype, name, company_address, details)


def update_doc_company_address(current_doctype, docname, company_address, details):
	if not company_address:
		return

	address_field_map = {
		"Purchase Order": ("billing_address", "billing_address_display"),
		"Purchase Invoice": ("billing_address", "billing_address_display"),
		"Sales Order": ("company_address", "company_address_display"),
		"Sales Invoice": ("company_address", "company_address_display"),
		"Delivery Note": ("company_address", "company_address_display"),
		"POS Invoice": ("company_address", "company_address_display"),
		"Quotation": ("company_address", "company_address_display"),
		"Request for Quotation": ("billing_address", "billing_address_display"),
	}

	address_field, display_field = address_field_map.get(
		current_doctype, ("company_address", "company_address_display")
	)

	current_display = frappe.db.get_value(current_doctype, docname, display_field)

	if current_display and not details.get("address_line1"):
		return

	from frappe.query_builder import DocType

	DocType = DocType(current_doctype)

	(
		frappe.qb.update(DocType)
		.set(getattr(DocType, address_field), company_address)
		.set(getattr(DocType, display_field), get_address_display(company_address))
		.where(DocType.name == docname)
	).run()
