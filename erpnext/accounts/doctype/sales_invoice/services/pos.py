# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""POS helpers for Sales Invoice."""

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, get_datetime, get_link_to_form, getdate, strip_html

from erpnext.accounts.default_accounts import CASH, get_default_account
from erpnext.accounts.doctype.mode_of_payment.mode_of_payment import validate_enabled_mode_of_payment


class PartialPaymentValidationError(frappe.ValidationError):
	pass


class POSService:
	def __init__(self, doc) -> None:
		self.doc = doc

	def set_pos_fields(self, for_validate: bool = False) -> frappe.Document | dict | None:
		"""Populate POS-profile fields on the invoice; return the profile, {} or None."""
		doc = self.doc
		if cint(doc.is_pos) != 1:
			return None

		self._set_default_change_amount_account()

		if not self._ensure_pos_profile():
			return None

		pos = frappe.get_doc("POS Profile", doc.pos_profile) if doc.pos_profile else {}
		if pos:
			self._apply_pos_profile(pos, for_validate)

		return pos

	def _set_default_change_amount_account(self) -> None:
		doc = self.doc
		if not doc.account_for_change_amount:
			doc.account_for_change_amount = get_default_account(doc.company, CASH)

	def _ensure_pos_profile(self) -> bool:
		"""Auto-pick a POS Profile for the company; return False if none could be found."""
		doc = self.doc
		if doc.pos_profile or doc.flags.ignore_pos_profile:
			return True

		from erpnext.stock.get_item_details import get_pos_profile

		pos_profile = get_pos_profile(doc.company) or {}
		if not pos_profile:
			return False

		doc.pos_profile = pos_profile.get("name")
		return True

	def _apply_pos_profile(self, pos, for_validate: bool) -> None:
		doc = self.doc
		if not for_validate:
			self._apply_editable_pos_defaults(pos)

		if pos.get("account_for_change_amount"):
			doc.account_for_change_amount = pos.get("account_for_change_amount")

		self._copy_pos_profile_fields(pos, for_validate)

		if pos.get("company_address"):
			doc.company_address = pos.get("company_address")

		self._set_selling_price_list(pos)

		if not for_validate:
			self._set_update_stock_from_profile(pos)
		elif doc.update_stock and not doc.is_return and self._is_sales_order_qty_delivered():
			doc.update_stock = 0
			frappe.msgprint(
				_("Update Stock was turned off, as the Sales Order items were already delivered."),
				alert=True,
			)

		self._apply_pos_item_defaults(pos, for_validate)
		self._set_terms_and_taxes(pos)

	def _apply_editable_pos_defaults(self, pos) -> None:
		"""Profile defaults the user may override; only applied outside validation."""
		doc = self.doc
		update_multi_mode_option(doc, pos)
		doc.tax_category = pos.get("tax_category")
		if not doc.customer:
			doc.customer = pos.customer
		doc.ignore_pricing_rule = pos.ignore_pricing_rule

	def _copy_pos_profile_fields(self, pos, for_validate: bool) -> None:
		doc = self.doc
		previous_currency = doc.currency
		for fieldname in (
			"currency",
			"letter_head",
			"tc_name",
			"company",
			"select_print_heading",
			"write_off_account",
			"change_adjustment_account",
			"taxes_and_charges",
			"write_off_cost_center",
			"apply_discount_on",
			"cost_center",
		):
			if fieldname == "taxes_and_charges" and doc.flags.is_consolidated:
				continue
			if (not for_validate) or (for_validate and not doc.get(fieldname)):
				doc.set(fieldname, pos.get(fieldname))
		if doc.currency != previous_currency:
			doc.conversion_rate = 0

	def _set_selling_price_list(self, pos) -> None:
		doc = self.doc
		if doc.customer:
			customer_price_list, customer_group = frappe.get_value(
				"Customer", doc.customer, ["default_price_list", "customer_group"]
			)
			customer_group_price_list = frappe.get_value(
				"Customer Group", customer_group, "default_price_list"
			)
			selling_price_list = (
				customer_price_list or customer_group_price_list or pos.get("selling_price_list")
			)
		else:
			selling_price_list = pos.get("selling_price_list")

		if selling_price_list:
			doc.set("selling_price_list", selling_price_list)

	def _set_update_stock_from_profile(self, pos) -> None:
		doc = self.doc
		dn_flag = any(d.get("dn_detail") for d in doc.get("items"))
		doc.update_stock = 0 if dn_flag else cint(pos.get("update_stock"))

	def _is_sales_order_qty_delivered(self) -> bool:
		"""Every row asks for more of a Sales Order item than is left to deliver. A mixed invoice
		keeps Update Stock, so its delivered rows fail the over-delivery check and it gets split."""
		rows = self.doc.get("items")
		if not rows or not all(d.get("so_detail") for d in rows):
			return False

		undelivered_stock_qty = {
			d.name: (flt(d.qty) - flt(d.delivered_qty)) * flt(d.conversion_factor)
			for d in frappe.get_all(
				"Sales Order Item",
				filters={"name": ["in", list({d.so_detail for d in rows})]},
				fields=["name", "qty", "delivered_qty", "conversion_factor"],
			)
		}
		stock_qty = {}
		for d in rows:
			stock_qty[d.so_detail] = stock_qty.get(d.so_detail, 0) + flt(d.qty) * flt(d.conversion_factor)

		precision = rows[0].precision("stock_qty")
		return all(
			flt(qty - undelivered_stock_qty.get(so_detail, 0), precision) > 0
			for so_detail, qty in stock_qty.items()
		)

	def _apply_pos_item_defaults(self, pos, for_validate: bool) -> None:
		from erpnext.stock.get_item_details import get_pos_profile_item_details_

		for item in self.doc.get("items"):
			if not item.get("item_code"):
				continue
			profile_details = get_pos_profile_item_details_(
				frappe._dict(item.as_dict()), pos, pos, update_data=True
			)
			for fname, val in profile_details.items():
				if (not for_validate) or (for_validate and not item.get(fname)):
					item.set(fname, val)

	def _set_terms_and_taxes(self, pos) -> None:
		doc = self.doc
		if doc.tc_name and not doc.terms:
			doc.terms = frappe.db.get_value("Terms and Conditions", doc.tc_name, "terms")

		if not doc.flags.is_consolidated and doc.taxes_and_charges and not len(doc.get("taxes")):
			from erpnext.accounts.services.taxes import TaxService

			TaxService(doc).set_taxes()

	def update_paid_amount(self) -> None:
		doc = self.doc
		paid_amount = 0.0
		base_paid_amount = 0.0

		if not cint(doc.is_pos) and doc.is_return:
			doc.set("payments", [])
			doc.paid_amount = paid_amount
			doc.base_paid_amount = base_paid_amount
			return

		for data in doc.payments:
			data.base_amount = flt(data.amount * doc.conversion_rate, doc.precision("base_paid_amount"))
			paid_amount += data.amount
			base_paid_amount += data.base_amount

		if doc.redeem_loyalty_points and doc.loyalty_amount:
			base_paid_amount += flt(doc.loyalty_amount)
			paid_amount += flt(doc.loyalty_amount) / flt(doc.conversion_rate)

		doc.paid_amount = flt(paid_amount, doc.precision("paid_amount"))
		doc.base_paid_amount = flt(base_paid_amount, doc.precision("base_paid_amount"))

	def set_account_for_mode_of_payment(self) -> None:
		for payment in self.doc.payments:
			payment.account = get_bank_cash_account(payment.mode_of_payment, self.doc.company).get("account")

	def reset_mode_of_payments(self) -> None:
		doc = self.doc
		if doc.pos_profile:
			pos_profile = frappe.get_cached_doc("POS Profile", doc.pos_profile)
			update_multi_mode_option(doc, pos_profile)
			doc.paid_amount = 0

	def validate_pos_return(self) -> None:
		"""Ensure POS return payments are not less than the (negative) invoice total."""
		doc = self.doc
		if doc.is_consolidated:
			return

		if doc.is_pos and doc.is_return:
			total_amount_in_payments = sum(payment.amount for payment in doc.payments)
			invoice_total = doc.rounded_total or doc.grand_total
			if total_amount_in_payments < invoice_total:
				frappe.throw(_("Total payments amount can't be greater than {0}").format(-invoice_total))

	def validate_pos_paid_amount(self) -> None:
		doc = self.doc
		if len(doc.payments) == 0 and doc.is_pos and flt(doc.grand_total) > 0:
			frappe.throw(_("At least one mode of payment is required for POS invoice."))

	def validate_pos(self) -> None:
		"""Validate payment modes and the amount paid on POS returns."""
		doc = self.doc
		# Consolidation posts payments already accepted on submitted POS invoices.
		if not doc.flags.is_consolidated:
			for payment in doc.get("payments") or []:
				validate_enabled_mode_of_payment(payment.mode_of_payment)

		if doc.is_return:
			invoice_total = doc.rounded_total or doc.grand_total
			if abs(flt(doc.paid_amount)) + abs(flt(doc.write_off_amount)) - abs(flt(invoice_total)) > 1.0 / (
				10.0 ** (doc.precision("grand_total") + 1.0)
			):
				frappe.throw(_("Paid amount + Write Off Amount can not be greater than Grand Total"))

	def validate_mandatory_pos_fields(self) -> None:
		doc = self.doc
		if frappe.db.get_single_value("POS Settings", "invoice_type") != doc.doctype or (
			doc.doctype == "Sales Invoice" and doc.flags.is_consolidated
		):
			return

		mandatory_fields = frappe.get_all(
			"POS Field",
			filters={"parent": "POS Settings", "parenttype": "POS Settings", "reqd": 1},
			fields=["fieldname", "label", "fieldtype"],
		)
		missing_fields = []
		for field in mandatory_fields:
			if field.fieldtype == "Check" or not doc.meta.has_field(field.fieldname):
				continue

			value = doc.get(field.fieldname)
			value = "" if value in (None, []) else cstr(value)
			if field.fieldtype == "Text Editor" and "<img" in value:
				continue

			if not strip_html(value).strip():
				missing_fields.append(_(field.label))
		if not missing_fields:
			return

		message = _("{0} is mandatory in POS Settings")
		if len(missing_fields) > 1:
			message = _("{0} are mandatory in POS Settings")

		frappe.throw(
			message.format(", ".join(map(frappe.bold, missing_fields))),
			frappe.MandatoryError,
			title=_("Missing POS Fields"),
		)

	def validate_created_using_pos(self) -> None:
		doc = self.doc
		if doc.is_created_using_pos and not doc.pos_profile:
			frappe.throw(_("POS Profile is mandatory to mark this invoice as POS Transaction."))

		doc.invoice_type_in_pos = frappe.db.get_single_value("POS Settings", "invoice_type")
		if doc.invoice_type_in_pos == "POS Invoice" and not doc.is_return:
			frappe.throw(_("Transactions using Sales Invoice in POS are disabled."))

		self.validate_pos_opening_entry()

	def validate_full_payment(self) -> None:
		"""Block partial payment on a submitted POS invoice unless the profile allows it."""
		doc = self.doc
		allow_partial_payment = frappe.db.get_value("POS Profile", doc.pos_profile, "allow_partial_payment")
		invoice_total = flt(doc.rounded_total) or flt(doc.grand_total)

		if (
			doc.docstatus == 1
			and not doc.is_return
			and not allow_partial_payment
			and flt(flt(doc.paid_amount) + flt(doc.write_off_amount), doc.precision("grand_total"))
			< invoice_total
		):
			frappe.throw(
				msg=_("Partial Payment in POS Transactions are not allowed."),
				exc=PartialPaymentValidationError,
			)

	def validate_pos_opening_entry(self) -> None:
		"""Require an open session matching the invoice's posting date."""
		doc = self.doc
		opening_entries = frappe.get_all(
			"POS Opening Entry",
			fields=["name", "period_start_date"],
			filters={"pos_profile": doc.pos_profile, "status": "Open"},
			order_by="period_start_date desc",
		)
		if not opening_entries:
			frappe.throw(
				title=_("POS Opening Entry Missing"),
				msg=_("No open POS Opening Entry found for POS Profile {0}.").format(
					frappe.bold(doc.pos_profile)
				),
			)
		if len(opening_entries) > 1:
			frappe.throw(
				title=_("Multiple POS Opening Entry"),
				msg=_(
					"POS Profile - {0} has multiple open POS Opening Entries. Please close or cancel the existing entries before proceeding."
				).format(doc.pos_profile),
			)
		opening_entry = opening_entries[0]
		if doc.set_posting_time:
			posting_datetime = get_datetime(f"{doc.posting_date} {doc.posting_time or '00:00:00'}")
			if getdate(posting_datetime) != getdate(opening_entry.period_start_date) or (
				posting_datetime < get_datetime(opening_entry.period_start_date)
			):
				frappe.throw(
					_(
						"Posting date and time must be on the same day as, and at or after, the start of POS Opening Entry {0}: {1}."
					).format(opening_entry.name, opening_entry.period_start_date)
				)
			if getdate(posting_datetime) < getdate():
				return

		if getdate(opening_entry.period_start_date) != getdate():
			frappe.throw(
				title=_("Outdated POS Opening Entry"),
				msg=_(
					"POS Opening Entry - {0} is outdated. Please close the POS and create a new POS Opening Entry."
				).format(opening_entries[0].get("name")),
			)

	def check_if_consolidated_invoice(self) -> None:
		doc = self.doc
		if doc.doctype == "Sales Invoice" and doc.is_consolidated:
			pos_closing_entry = self.get_pos_closing_entry_of_consolidated_invoice()
			if pos_closing_entry:
				msg = _("To cancel a {0} you need to cancel the POS Closing Entry {1}.").format(
					frappe.bold(_("Consolidated Sales Invoice")),
					get_link_to_form("POS Closing Entry", pos_closing_entry),
				)
				frappe.throw(msg, title=_("Not Allowed"))

	def get_pos_closing_entry_of_consolidated_invoice(self) -> str | None:
		merge_log = frappe.qb.DocType("POS Invoice Merge Log")
		query = frappe.qb.from_(merge_log).select(merge_log.pos_closing_entry).limit(1)

		if self.doc.is_return:
			merge_log_item = frappe.qb.DocType("POS Invoice Reference")
			pos_invoice = frappe.qb.DocType("POS Invoice")
			query = (
				query.join(merge_log_item)
				.on(merge_log_item.parent == merge_log.name)
				.join(pos_invoice)
				.on(pos_invoice.name == merge_log_item.pos_invoice)
				.where(pos_invoice.consolidated_invoice == self.doc.name)
			)
		else:
			query = query.where(merge_log.consolidated_invoice == self.doc.name)

		result = query.where(
			merge_log.pos_closing_entry.isnotnull() & (merge_log.pos_closing_entry != "")
		).run()
		return result[0][0] if result else None

	def check_if_created_using_pos_and_pos_closing_entry_generated(self) -> None:
		doc = self.doc
		if doc.doctype == "Sales Invoice" and doc.is_created_using_pos and doc.pos_closing_entry:
			pos_closing_entry_docstatus = frappe.db.get_value(
				"POS Closing Entry", doc.pos_closing_entry, "docstatus"
			)
			if pos_closing_entry_docstatus == 1:
				frappe.throw(
					msg=_(
						"To cancel this Sales Invoice you need to cancel the POS Closing Entry {0}."
					).format(get_link_to_form("POS Closing Entry", doc.pos_closing_entry)),
					title=_("Not Allowed"),
				)

	def cancel_pos_invoice_credit_note_generated_during_sales_invoice_mode(self) -> None:
		pos_invoices = frappe.get_all(
			"POS Invoice", filters={"consolidated_invoice": self.doc.name}, pluck="name"
		)
		for pos_invoice in pos_invoices:
			frappe.get_doc("POS Invoice", pos_invoice).cancel()

	def clear_unallocated_mode_of_payments(self) -> None:
		doc = self.doc
		doc.set("payments", doc.get("payments", {"amount": ["not in", [0, None, ""]]}))
		frappe.db.delete("Sales Invoice Payment", filters={"parent": doc.name, "amount": 0})

	def allow_write_off_only_on_pos(self) -> None:
		if not self.doc.is_pos and self.doc.write_off_account:
			self.doc.write_off_account = None

	def verify_payment_amount_is_positive(self) -> None:
		for entry in self.doc.payments:
			if entry.amount < 0:
				frappe.throw(_("Row #{0} (Payment Table): Amount must be positive").format(entry.idx))

	def verify_payment_amount_is_negative(self) -> None:
		for entry in self.doc.payments:
			if entry.amount > 0:
				frappe.throw(_("Row #{0} (Payment Table): Amount must be negative").format(entry.idx))


def check_mode_of_payment_permission(mode_of_payment: str) -> None:
	if not frappe.get_list("Mode of Payment", filters={"name": mode_of_payment}, pluck="name", limit=1):
		frappe.throw(
			_("You do not have permission to select Mode of Payment {0}").format(
				frappe.bold(mode_of_payment)
			),
			frappe.PermissionError,
		)


def get_bank_cash_account(mode_of_payment: str, company: str) -> dict:
	account = frappe.db.get_value(
		"Mode of Payment Account",
		{"parent": mode_of_payment, "company": company},
		"default_account",
	)
	if not account:
		frappe.throw(
			_("Please set default Cash or Bank account in Mode of Payment {0}").format(
				get_link_to_form("Mode of Payment", mode_of_payment)
			),
			title=_("Missing Account"),
		)
	return {"account": account}


def update_multi_mode_option(doc, pos_profile) -> None:
	def append_payment(payment_mode):
		payment = doc.append("payments", {})
		payment.default = payment_mode.default
		payment.mode_of_payment = payment_mode.mop
		payment.account = payment_mode.default_account
		payment.type = payment_mode.type

	# is_created_using_pos exists on Sales Invoice but not POS Invoice; use get() so this
	# shared helper doesn't raise AttributeError when called on a POS Invoice
	mop_refetched = bool(doc.payments) and not doc.get("is_created_using_pos")

	doc.set("payments", [])
	invalid_modes = []
	mode_of_payments = [d.mode_of_payment for d in pos_profile.get("payments")]
	mode_of_payments_info = get_mode_of_payments_info(mode_of_payments, doc.company)

	for row in pos_profile.get("payments"):
		payment_mode = mode_of_payments_info.get(row.mode_of_payment)
		if not payment_mode:
			invalid_modes.append(get_link_to_form("Mode of Payment", row.mode_of_payment))
			continue

		payment_mode.default = row.default
		append_payment(payment_mode)

	if invalid_modes:
		if invalid_modes == 1:
			msg = _("Please set default Cash or Bank account in Mode of Payment {0}")
		else:
			msg = _("Please set default Cash or Bank account in Mode of Payments {0}")
		frappe.throw(msg.format(", ".join(invalid_modes)), title=_("Missing Account"))

	if mop_refetched:
		frappe.toast(
			_("Payment methods refreshed. Please review before proceeding."),
			indicator="orange",
		)


def get_all_mode_of_payments(doc) -> list:
	"""All enabled modes of payment with their default accounts for the doc's company."""
	query, mopa, mop = _enabled_mode_of_payment_query(doc.company)
	return query.select(mopa.default_account, mopa.parent, mop.type.as_("type")).run(as_dict=1)


def get_mode_of_payments_info(mode_of_payments: list, company: str) -> dict:
	"""Map each of the named modes of payment to its account info for the company."""
	query, mopa, mop = _enabled_mode_of_payment_query(company)
	data = (
		query.select(mopa.default_account, mopa.parent.as_("mop"), mop.type.as_("type"))
		.where(mop.name.isin(mode_of_payments))
		# group by all selected columns so postgres accepts it (one row per mode of payment)
		.groupby(mopa.default_account, mopa.parent, mop.type)
		.run(as_dict=1)
	)
	return {row.get("mop"): row for row in data}


def get_mode_of_payment_info(mode_of_payment: str, company: str) -> list:
	"""Account info for a single mode of payment in the company."""
	query, mopa, mop = _enabled_mode_of_payment_query(company)
	return (
		query.select(mopa.default_account, mopa.parent, mop.type.as_("type"))
		.where(mop.name == mode_of_payment)
		.run(as_dict=1)
	)


def _enabled_mode_of_payment_query(company: str):
	"""Base query joining enabled modes of payment to their accounts for a company."""
	mopa = frappe.qb.DocType("Mode of Payment Account")
	mop = frappe.qb.DocType("Mode of Payment")
	query = (
		frappe.qb.from_(mopa)
		.join(mop)
		.on(mopa.parent == mop.name)
		.where(mopa.company == company)
		.where(mop.enabled == 1)
	)
	return query, mopa, mop
