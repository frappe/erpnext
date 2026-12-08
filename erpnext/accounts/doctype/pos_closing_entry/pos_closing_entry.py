# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


from datetime import datetime

import frappe
from frappe import _
from frappe.query_builder import DocType
from frappe.query_builder import functions as fn
from frappe.query_builder.custom import ConstantColumn
from frappe.utils import cint, flt, get_user_display_id

from erpnext.accounts.doctype.pos_invoice_merge_log.pos_invoice_merge_log import (
	consolidate_pos_invoices,
	is_merge_job_running,
	unconsolidate_pos_invoices,
)
from erpnext.controllers.status_updater import StatusUpdater


class POSClosingEntry(StatusUpdater):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.pos_closing_entry_detail.pos_closing_entry_detail import (
			POSClosingEntryDetail,
		)
		from erpnext.accounts.doctype.pos_closing_entry_taxes.pos_closing_entry_taxes import (
			POSClosingEntryTaxes,
		)
		from erpnext.accounts.doctype.pos_invoice_reference.pos_invoice_reference import POSInvoiceReference
		from erpnext.accounts.doctype.sales_invoice_reference.sales_invoice_reference import (
			SalesInvoiceReference,
		)

		amended_from: DF.Link | None
		company: DF.Link
		error_message: DF.SmallText | None
		grand_total: DF.Currency
		loyalty_amount: DF.Currency
		loyalty_points: DF.Int
		net_total: DF.Currency
		payment_reconciliation: DF.Table[POSClosingEntryDetail]
		period_end_date: DF.Datetime
		period_start_date: DF.Datetime
		pos_invoices: DF.Table[POSInvoiceReference]
		pos_opening_entry: DF.Link
		pos_profile: DF.Link
		posting_date: DF.Date
		posting_time: DF.Time
		sales_invoices: DF.Table[SalesInvoiceReference]
		status: DF.Literal["Draft", "Submitted", "Queued", "Failed", "Cancelled"]
		taxes: DF.Table[POSClosingEntryTaxes]
		total_quantity: DF.Float
		total_taxes_and_charges: DF.Currency
		user: DF.Link
	# end: auto-generated types

	def validate(self):
		self.set_posting_date_and_time()
		self.fetch_invoice_type()
		self.validate_pos_opening_entry()
		self.validate_invoice_mode()
		self.set_loyalty_totals()

	def set_loyalty_totals(self):
		invoices = [frappe._dict(doctype="POS Invoice", name=d.pos_invoice) for d in self.pos_invoices]
		invoices += [frappe._dict(doctype="Sales Invoice", name=d.sales_invoice) for d in self.sales_invoices]
		self.update(get_loyalty_totals(invoices))

	def set_posting_date_and_time(self):
		if not self.posting_date:
			self.posting_date = frappe.utils.nowdate()
		if self.posting_time in (None, ""):
			self.posting_time = frappe.utils.nowtime()

	def fetch_invoice_type(self):
		self.invoice_type = frappe.db.get_single_value("POS Settings", "invoice_type")

	def validate_pos_opening_entry(self):
		if frappe.db.get_value("POS Opening Entry", self.pos_opening_entry, "status") != "Open":
			frappe.throw(_("Selected POS Opening Entry should be open."), title=_("Invalid Opening Entry"))

	def validate_invoice_mode(self):
		if self.invoice_type == "POS Invoice":
			self.validate_duplicate_pos_invoices()
			self.validate_pos_invoices()

		if self.invoice_type == "Sales Invoice":
			if len(self.pos_invoices) != 0:
				frappe.throw(_("POS Invoices can't be added when Sales Invoice is enabled"))

		self.validate_duplicate_sales_invoices()
		self.validate_sales_invoices()

	def validate_duplicate_pos_invoices(self):
		pos_occurences = {}
		for idx, inv in enumerate(self.pos_invoices, 1):
			pos_occurences.setdefault(inv.pos_invoice, []).append(idx)

		error_list = []
		for key, value in pos_occurences.items():
			if len(value) > 1:
				error_list.append(
					_("{0} is added multiple times on rows: {1}").format(frappe.bold(key), frappe.bold(value))
				)

		if error_list:
			frappe.throw(error_list, title=_("Duplicate POS Invoices found"), as_list=True)

	def validate_pos_invoices(self):
		invalid_rows = []
		pos_invoices = get_invoice_details(
			"POS Invoice",
			[d.pos_invoice for d in self.pos_invoices],
			["consolidated_invoice", "pos_profile", "docstatus", "owner"],
		)
		for d in self.pos_invoices:
			invalid_row = {"idx": d.idx}
			pos_invoice = pos_invoices[d.pos_invoice]
			if pos_invoice.consolidated_invoice:
				invalid_row.setdefault("msg", []).append(_("POS Invoice is already consolidated"))
				invalid_rows.append(invalid_row)
				continue
			if pos_invoice.pos_profile != self.pos_profile:
				invalid_row.setdefault("msg", []).append(
					_("POS Profile doesn't match {0}").format(frappe.bold(self.pos_profile))
				)
			if pos_invoice.docstatus != 1:
				invalid_row.setdefault("msg", []).append(_("POS Invoice is not submitted"))
			if pos_invoice.owner != self.user:
				invalid_row.setdefault("msg", []).append(
					_("POS Invoice isn't created by user {0}").format(
						frappe.bold(get_user_display_id(self.user))
					)
				)

			if invalid_row.get("msg"):
				invalid_rows.append(invalid_row)

		if not invalid_rows:
			return

		error_list = []
		for row in invalid_rows:
			for msg in row.get("msg"):
				error_list.append(_("Row #{0}: {1}").format(row.get("idx"), msg))

		frappe.throw(error_list, title=_("Invalid POS Invoices"), as_list=True)

	def validate_duplicate_sales_invoices(self):
		sales_invoice_occurrences = {}
		for idx, inv in enumerate(self.sales_invoices, 1):
			sales_invoice_occurrences.setdefault(inv.sales_invoice, []).append(idx)

		error_list = []
		for key, value in sales_invoice_occurrences.items():
			if len(value) > 1:
				error_list.append(
					_("{0} is added multiple times on rows: {1}").format(frappe.bold(key), frappe.bold(value))
				)

		if error_list:
			frappe.throw(error_list, title=_("Duplicate Sales Invoices found"), as_list=True)

	def validate_sales_invoices(self):
		invalid_rows = []
		sales_invoices = get_invoice_details(
			"Sales Invoice",
			[d.sales_invoice for d in self.sales_invoices],
			[
				"pos_profile",
				"docstatus",
				"is_pos",
				"owner",
				"is_created_using_pos",
				"is_consolidated",
				"pos_closing_entry",
			],
		)
		for d in self.sales_invoices:
			invalid_row = {"idx": d.idx}
			sales_invoice = sales_invoices[d.sales_invoice]
			if sales_invoice.pos_closing_entry:
				invalid_row.setdefault("msg", []).append(_("Sales Invoice is already consolidated"))
				invalid_rows.append(invalid_row)
				continue
			if sales_invoice.is_pos == 0:
				invalid_row.setdefault("msg", []).append(_("Sales Invoice does not have Payments"))
			if sales_invoice.is_created_using_pos == 0:
				invalid_row.setdefault("msg", []).append(_("Sales Invoice is not created using POS"))
			if sales_invoice.pos_profile != self.pos_profile:
				invalid_row.setdefault("msg", []).append(
					_("POS Profile doesn't match {0}").format(frappe.bold(self.pos_profile))
				)
			if sales_invoice.docstatus != 1:
				invalid_row.setdefault("msg", []).append(_("Sales Invoice is not submitted"))
			if sales_invoice.owner != self.user:
				invalid_row.setdefault("msg", []).append(
					_("Sales Invoice isn't created by user {0}").format(
						frappe.bold(get_user_display_id(self.user))
					)
				)

			if invalid_row.get("msg"):
				invalid_rows.append(invalid_row)

		if not invalid_rows:
			return

		error_list = []
		for row in invalid_rows:
			for msg in row.get("msg"):
				error_list.append(_("Row #{0}: {1}").format(row.get("idx"), msg))

		frappe.throw(error_list, title=_("Invalid Sales Invoices"), as_list=True)

	def before_submit(self):
		self.validate_session_invoices_are_included()

	def validate_session_invoices_are_included(self):
		included_invoices = {d.pos_invoice for d in self.pos_invoices} | {
			d.sales_invoice for d in self.sales_invoices
		}
		session_invoices = get_session_invoices(
			self.period_start_date, frappe.utils.now_datetime(), self.pos_profile, self.user
		)
		missing_invoices = [d.name for d in session_invoices if d.name not in included_invoices]
		if not missing_invoices:
			return

		invoice_list = ", ".join(frappe.bold(name) for name in missing_invoices[:10])
		if len(missing_invoices) > 10:
			invoice_list += " " + _("and {0} more").format(len(missing_invoices) - 10)

		frappe.throw(
			_(
				"Invoices {0} of this POS session are not in this POS Closing Entry. Create the POS Closing Entry again to include them."
			).format(invoice_list),
			title=_("Missing Invoices"),
		)

	def on_submit(self):
		consolidate_pos_invoices(closing_entry=self)
		# only the cashier's POS page listens for this event
		frappe.publish_realtime(
			f"poe_{self.pos_opening_entry}",
			message={"operation": "Closed", "creation": self.creation},
			user=frappe.db.get_value("POS Opening Entry", self.pos_opening_entry, "user"),
		)

		self.update_sales_invoices_closing_entry()

	def onload(self):
		self.set_onload("is_stuck_in_queue", self.is_stuck_in_queue())

	def before_cancel(self):
		if not self.can_retry():
			self.check_pce_is_cancellable()

	def on_cancel(self):
		unconsolidate_pos_invoices(closing_entry=self)

		self.update_sales_invoices_closing_entry(cancel=True)

	@frappe.whitelist(methods=["POST"])
	def retry(self):
		self.load_from_db()
		if self.docstatus == 0 or not self.can_retry():
			frappe.throw(
				_("Only a POS Closing Entry that is Failed, or Queued with no running job, can be retried")
			)

		if self.docstatus == 2:
			self.check_permission("cancel")
			self.check_pce_is_cancellable()
			unconsolidate_pos_invoices(closing_entry=self)
		else:
			self.check_permission("submit")
			self.validate_session_invoices_are_included()
			consolidate_pos_invoices(closing_entry=self)

	def can_retry(self):
		if self.status == "Failed":
			return True
		# Locking read: the merge job may have finished after this entry was loaded.
		return (
			self.is_stuck_in_queue()
			and frappe.db.get_value("POS Closing Entry", self.name, "status", for_update=True) == "Queued"
		)

	def is_stuck_in_queue(self):
		# A killed worker skips the job's except block, so the status stays Queued with no job behind it.
		return self.status == "Queued" and not is_merge_job_running(self.name)

	def update_opening_entry(self, for_cancel=False):
		opening_entry = frappe.get_doc("POS Opening Entry", self.pos_opening_entry)
		opening_entry.pos_closing_entry = self.name if not for_cancel else None
		opening_entry.set_status()
		opening_entry.save()

	def update_sales_invoices_closing_entry(self, cancel=False):
		if not self.sales_invoices:
			return

		frappe.db.set_value(
			"Sales Invoice",
			{"name": ["in", [d.sales_invoice for d in self.sales_invoices]]},
			"pos_closing_entry",
			self.name if not cancel else None,
		)

	def check_pce_is_cancellable(self):
		if frappe.db.exists("POS Opening Entry", {"pos_profile": self.pos_profile, "status": "Open"}):
			frappe.throw(
				title=_("Cannot cancel POS Closing Entry"),
				msg=_(
					"POS Profile - {0} is currently open. Please close the POS or cancel the existing POS Opening Entry before cancelling this POS Closing Entry."
				).format(frappe.bold(self.pos_profile)),
			)


def get_invoice_details(doctype, names, fields):
	if not names:
		return {}

	return {
		d.name: d for d in frappe.get_all(doctype, filters={"name": ["in", names]}, fields=["name", *fields])
	}


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_cashiers(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	pos_profile = filters.get("parent")
	if not pos_profile or not frappe.db.exists("POS Profile", pos_profile):
		return []

	ptype = "select" if frappe.only_has_select_perm("POS Profile") else "read"
	frappe.has_permission("POS Profile", ptype, doc=pos_profile, throw=True)

	cashiers_list = frappe.get_all("POS Profile User", filters=filters, fields=["user"], as_list=1)
	return [c for c in cashiers_list]


@frappe.whitelist()
def get_invoices(start: str | datetime, end: str | datetime, pos_profile: str, user: str):
	frappe.has_permission("POS Profile", doc=pos_profile, throw=True)
	frappe.has_permission("Sales Invoice", throw=True)
	if frappe.db.get_single_value("POS Settings", "invoice_type") == "POS Invoice":
		frappe.has_permission("POS Invoice", throw=True)

	invoices = get_session_invoices(start, end, pos_profile, user)

	return {
		"invoices": invoices,
		"payments": get_payments(invoices),
		"taxes": get_taxes(invoices),
		"loyalty": get_loyalty_totals(invoices),
	}


def get_session_invoices(start, end, pos_profile, user):
	query = build_invoice_query("Sales Invoice", user, pos_profile, start, end)
	if frappe.db.get_single_value("POS Settings", "invoice_type") == "POS Invoice":
		query = query + build_invoice_query("POS Invoice", user, pos_profile, start, end)

	query = query.orderby(query.timestamp)
	return query.run(as_dict=1)


def get_loyalty_totals(invoices):
	"""Points are not a mode of payment, so they have no row in the payment reconciliation."""
	totals = {"loyalty_amount": 0, "loyalty_points": 0}
	for doctype in ("POS Invoice", "Sales Invoice"):
		names = [d.name for d in invoices if d.doctype == doctype]
		if not names:
			continue

		invoice = DocType(doctype)
		amount, points = (
			frappe.qb.from_(invoice)
			.select(fn.Sum(invoice.loyalty_amount), fn.Sum(invoice.loyalty_points))
			.where(invoice.name.isin(names) & (invoice.redeem_loyalty_points == 1))
		).run()[0]
		totals["loyalty_amount"] += flt(amount)
		totals["loyalty_points"] += cint(points)

	return totals


def get_payments(invoices):
	if not len(invoices):
		return []

	rows_by_invoice = get_payment_rows_by_invoice(invoices)
	for invoice in invoices:
		if not flt(invoice.change_amount):
			continue

		rows = rows_by_invoice.get((invoice.doctype, invoice.name), [])
		if row := get_change_payment_row(rows, invoice.account_for_change_amount):
			row.amount = flt(row.amount) - flt(invoice.change_amount)

	amount_by_mode = {}
	for rows in rows_by_invoice.values():
		for row in rows:
			amount_by_mode[row.mode_of_payment] = amount_by_mode.get(row.mode_of_payment, 0) + flt(row.amount)

	return [frappe._dict(mode_of_payment=mode, amount=amount) for mode, amount in amount_by_mode.items()]


def get_payment_rows_by_invoice(invoices):
	SalesInvoicePayment = DocType("Sales Invoice Payment")
	rows = (
		frappe.qb.from_(SalesInvoicePayment)
		.select(
			SalesInvoicePayment.parenttype,
			SalesInvoicePayment.parent,
			SalesInvoicePayment.mode_of_payment,
			SalesInvoicePayment.account,
			SalesInvoicePayment.type,
			SalesInvoicePayment.amount,
		)
		.where(
			(SalesInvoicePayment.parenttype.isin(["Sales Invoice", "POS Invoice"]))
			& (SalesInvoicePayment.parent.isin([d.name for d in invoices]))
		)
		.orderby(SalesInvoicePayment.idx)
		.run(as_dict=True)
	)

	rows_by_invoice = {}
	for row in rows:
		rows_by_invoice.setdefault((row.parenttype, row.parent), []).append(row)

	return rows_by_invoice


def get_change_payment_row(rows, change_account):
	"""The row the change was paid from: a Cash row on the change account, any row on the change
	account, then any Cash row."""
	change_account_rows = [row for row in rows if row.account == change_account]
	return (
		next((row for row in change_account_rows if row.type == "Cash"), None)
		or next(iter(change_account_rows), None)
		or next((row for row in rows if row.type == "Cash"), None)
	)


def get_taxes(invoices):
	if not len(invoices):
		return []

	invoices_name = [d.name for d in invoices]

	SalesInvoiceTaxesCharges = DocType("Sales Taxes and Charges")
	query = (
		frappe.qb.from_(SalesInvoiceTaxesCharges)
		.where(
			(SalesInvoiceTaxesCharges.parenttype.isin(["Sales Invoice", "POS Invoice"]))
			& (SalesInvoiceTaxesCharges.parent.isin(invoices_name))
		)
		.groupby(SalesInvoiceTaxesCharges.account_head)
		.select(
			SalesInvoiceTaxesCharges.account_head,
			fn.Sum(SalesInvoiceTaxesCharges.tax_amount_after_discount_amount).as_("tax_amount"),
		)
	)
	data = query.run(as_dict=1)

	return data


def make_closing_entry_from_opening(opening_entry):
	closing_entry = frappe.new_doc("POS Closing Entry")
	closing_entry.pos_opening_entry = opening_entry.name
	closing_entry.period_start_date = opening_entry.period_start_date
	closing_entry.period_end_date = frappe.utils.get_datetime()
	closing_entry.pos_profile = opening_entry.pos_profile
	closing_entry.user = opening_entry.user
	closing_entry.company = opening_entry.company
	closing_entry.grand_total = 0
	closing_entry.net_total = 0
	closing_entry.total_quantity = 0
	closing_entry.total_taxes_and_charges = 0

	data = get_invoices(
		closing_entry.period_start_date,
		closing_entry.period_end_date,
		closing_entry.pos_profile,
		closing_entry.user,
	)

	pos_invoices = []
	sales_invoices = []
	taxes = [
		frappe._dict({"account_head": tx.account_head, "amount": tx.tax_amount}) for tx in data.get("taxes")
	]
	payments = [
		frappe._dict(
			{
				"mode_of_payment": p.mode_of_payment,
				"opening_amount": 0,
				"expected_amount": p.amount,
			}
		)
		for p in data.get("payments")
	]

	for d in data.get("invoices"):
		invoice = "pos_invoice" if d.doctype == "POS Invoice" else "sales_invoice"
		invoice_data = frappe._dict(
			{
				invoice: d.name,
				"posting_date": d.posting_date,
				"grand_total": d.grand_total,
				"customer": d.customer,
				"is_return": d.is_return,
				"return_against": d.return_against,
			}
		)
		if d.doctype == "POS Invoice":
			pos_invoices.append(invoice_data)
		else:
			sales_invoices.append(invoice_data)

		closing_entry.grand_total += flt(d.grand_total)
		closing_entry.net_total += flt(d.net_total)
		closing_entry.total_quantity += flt(d.total_qty)
		closing_entry.total_taxes_and_charges += flt(d.total_taxes_and_charges)

	closing_entry.set("pos_invoices", pos_invoices)
	closing_entry.set("sales_invoices", sales_invoices)
	closing_entry.set("payment_reconciliation", payments)
	closing_entry.set("taxes", taxes)

	return closing_entry


def build_invoice_query(invoice_doctype, user, pos_profile, start, end):
	InvoiceDocType = DocType(invoice_doctype)
	query = (
		frappe.qb.from_(InvoiceDocType)
		.select(
			InvoiceDocType.name,
			InvoiceDocType.customer,
			InvoiceDocType.posting_date,
			InvoiceDocType.grand_total,
			InvoiceDocType.net_total,
			InvoiceDocType.total_qty,
			InvoiceDocType.total_taxes_and_charges,
			InvoiceDocType.change_amount,
			InvoiceDocType.account_for_change_amount,
			InvoiceDocType.is_return,
			InvoiceDocType.return_against,
			fn.CombineDatetime(InvoiceDocType.posting_date, InvoiceDocType.posting_time).as_("timestamp"),
			ConstantColumn(invoice_doctype).as_("doctype"),
		)
		.where(
			(InvoiceDocType.owner == user)
			& (InvoiceDocType.docstatus == 1)
			& (InvoiceDocType.is_pos == 1)
			& (InvoiceDocType.pos_profile == pos_profile)
			& (
				(fn.CombineDatetime(InvoiceDocType.posting_date, InvoiceDocType.posting_time) >= start)
				& (fn.CombineDatetime(InvoiceDocType.posting_date, InvoiceDocType.posting_time) <= end)
			)
		)
	)

	if invoice_doctype == "POS Invoice":
		query = query.where(fn.IfNull(InvoiceDocType.consolidated_invoice, "").eq(""))
	else:
		query = query.where(
			(InvoiceDocType.is_created_using_pos == 1)
			& fn.IfNull(InvoiceDocType.pos_closing_entry, "").eq("")
		)

	return query
