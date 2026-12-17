# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


from collections import defaultdict

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, get_link_to_form, nowdate

from erpnext.accounts.doctype.payment_entry.payment_entry import get_term_based_allocation_vouchers
from erpnext.accounts.doctype.payment_request.payment_request import (
	get_payment_request_status,
	get_payment_requests_with_total_requested,
	get_unpaid_terms,
	has_distinct_payment_terms,
	is_fully_allocated,
	split_by_payment_terms,
	update_payment_requests_as_per_pe_references,
)


class PaymentOrder(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.payment_order_reference.payment_order_reference import (
			PaymentOrderReference,
		)

		account: DF.Data | None
		amended_from: DF.Link | None
		company: DF.Link
		company_bank: DF.Link | None
		company_bank_account: DF.Link
		naming_series: DF.Literal["PMO-"]
		payment_order_type: DF.Literal["", "Payment Request", "Payment Entry"]
		posting_date: DF.Date | None
		references: DF.Table[PaymentOrderReference]
		status: DF.Literal["Draft", "Pending", "Partially Paid", "Completed", "Cancelled"]
	# end: auto-generated types

	def validate(self):
		self.validate_reference_type()
		self.validate_company_bank_account()
		self.validate_references()
		self.validate_references_not_in_other_orders()

	@property
	def reference_field(self):
		return "payment_request" if self.payment_order_type == "Payment Request" else "reference_name"

	def get_reference_names(self):
		return list({d.get(self.reference_field) for d in self.references if d.get(self.reference_field)})

	def before_mapping(self, source_doc, table_maps):
		self.validate_reference_type(source_doc.doctype)

	def validate_reference_type(self, payment_order_type=None):
		payment_order_type = payment_order_type or self.payment_order_type
		if not payment_order_type:
			return

		for row in self.references:
			if payment_order_type == "Payment Request" and row.payment_request:
				continue
			if (
				payment_order_type == "Payment Entry"
				and row.reference_doctype == "Payment Entry"
				and not row.payment_request
			):
				continue

			frappe.throw(
				_("Row #{0}: Only {1} references are allowed in this Payment Order.").format(
					row.idx, _(payment_order_type)
				)
			)

	def validate_references(self):
		references = self.get_reference_names()
		if not self.payment_order_type or not references:
			return

		order_status_field = (
			"status" if self.payment_order_type == "Payment Request" else "payment_order_status"
		)
		reference_details = {
			reference.name: reference
			for reference in frappe.qb.get_query(
				self.payment_order_type,
				fields=["name", "company", "docstatus", "status", f"{order_status_field} as order_status"],
				filters={"name": ["in", references]},
				for_update=self.docstatus == 1,
			).run(as_dict=True)
		}
		for d in self.references:
			self.validate_reference(d, reference_details.get(d.get(self.reference_field)))

	def validate_reference(self, row, reference):
		reference_name = row.get(self.reference_field)
		if not reference or reference.docstatus != 1:
			frappe.throw(
				_("Row #{0}: {1} {2} must be submitted").format(
					row.idx, _(self.payment_order_type), reference_name
				)
			)

		if reference.company and reference.company != self.company:
			frappe.throw(
				_("Row #{0}: {1} {2} belongs to Company {3}, not {4}").format(
					row.idx, _(self.payment_order_type), reference_name, reference.company, self.company
				)
			)

		if reference.status == "Paid":
			frappe.throw(
				_("Row #{0}: {1} {2} is already paid").format(
					row.idx, _(self.payment_order_type), reference_name
				)
			)

		if self.docstatus == 1 and reference.order_status == "Payment Ordered":
			frappe.throw(
				_("Row #{0}: {1} {2} is already in another Payment Order").format(
					row.idx, _(self.payment_order_type), reference_name
				)
			)

	def validate_references_not_in_other_orders(self):
		references = self.get_reference_names()
		if not self.payment_order_type or not references:
			return

		order = frappe.qb.DocType("Payment Order")
		order_reference = frappe.qb.DocType("Payment Order Reference")
		reference_column = order_reference[self.reference_field]
		other_order = (
			frappe.qb.from_(order_reference)
			.join(order)
			.on(order.name == order_reference.parent)
			.select(reference_column, order.name)
			.where(order.docstatus == 1)
			.where(order.payment_order_type == self.payment_order_type)
			.where(order.name != (self.name or ""))
			.where(reference_column.isin(references))
			.limit(1)
			.run()
		)
		if other_order:
			frappe.throw(
				_("{0} {1} is already in Payment Order {2}").format(
					_(self.payment_order_type), other_order[0][0], other_order[0][1]
				)
			)

	def validate_company_bank_account(self):
		if not self.company_bank_account:
			return

		bank_account = frappe.get_cached_value(
			"Bank Account",
			self.company_bank_account,
			["is_company_account", "company", "disabled", "bank", "account"],
			as_dict=True,
		)
		if not bank_account or bank_account.disabled:
			frappe.throw(_("Bank Account {0} is missing or disabled").format(self.company_bank_account))

		if not bank_account.is_company_account or bank_account.company != self.company:
			frappe.throw(
				_("Bank Account {0} must be a company account belonging to {1}").format(
					self.company_bank_account, self.company
				)
			)

		self.company_bank = bank_account.bank
		self.account = bank_account.account

	def on_submit(self):
		self.update_payment_status()
		self.db_set("status", get_payment_order_status(self.name, self.payment_order_type))

	def on_cancel(self):
		self.update_payment_status(cancel=True)
		self.db_set("status", "Cancelled")

	def on_discard(self):
		self.db_set("status", "Cancelled")

	def update_payment_status(self, cancel=False):
		if self.payment_order_type == "Payment Request":
			if cancel:
				self.reset_payment_request_status()
			else:
				set_payment_requests_as_ordered(self.get_reference_names())
			return

		if reference_names := self.get_reference_names():
			frappe.db.set_value(
				self.payment_order_type,
				{"name": ["in", reference_names]},
				"payment_order_status",
				"Initiated" if cancel else "Payment Ordered",
			)

	def reset_payment_request_status(self):
		precision = frappe.get_precision("Payment Request", "outstanding_amount")
		payment_requests = get_payment_requests_with_total_requested(self.get_reference_names())

		status_updates = {
			payment_request.name: {
				"status": get_payment_request_status(
					payment_request,
					payment_request.outstanding_amount,
					payment_request.total_requested,
					precision,
				)
			}
			for payment_request in payment_requests
		}
		frappe.db.bulk_update("Payment Request", status_updates)


def update_payment_order_status(payment_order: str | None):
	order = payment_order and frappe.db.get_value(
		"Payment Order", payment_order, ["docstatus", "payment_order_type"], as_dict=True
	)
	if order and order.docstatus == 1:
		status = get_payment_order_status(payment_order, order.payment_order_type)
		frappe.db.set_value("Payment Order", payment_order, "status", status)


def get_payment_order_status(payment_order: str, payment_order_type: str) -> str:
	# these orders are made from payments that are already submitted
	if payment_order_type == "Payment Entry":
		return "Completed"

	rows = frappe.get_all(
		"Payment Order Reference",
		filters={"parent": payment_order, "parenttype": "Payment Order"},
		fields=["payment_request", "payment_reference"],
	)
	# a request tracks every payment made on it, from the order or not
	request_status = dict(
		frappe.get_all(
			"Payment Request",
			filters={"name": ["in", [row.payment_request for row in rows]]},
			fields=["name", "status"],
			as_list=True,
		)
	)
	submitted_payments = get_submitted_payments(
		[row.payment_reference for row in rows if row.payment_reference]
	)

	def is_paid(row):
		status = request_status.get(row.payment_request)
		# older Journal Entries of an order did not always update the request
		return status in ("Paid", "Cancelled") or (
			status == "Payment Ordered" and row.payment_reference in submitted_payments
		)

	paid_rows = [is_paid(row) for row in rows]
	if all(paid_rows):
		return "Completed"

	if any(paid_rows) or "Partially Paid" in request_status.values():
		return "Partially Paid"

	return "Pending"


def get_submitted_payments(payments: list[str]) -> set[str]:
	return {
		name
		for doctype in ("Payment Entry", "Journal Entry")
		for name in frappe.get_all(doctype, filters={"name": ["in", payments], "docstatus": 1}, pluck="name")
	}


def update_payment_orders_of_requests(payment_requests: list[str]):
	for payment_order in frappe.get_all(
		"Payment Order Reference",
		filters={"parenttype": "Payment Order", "payment_request": ["in", payment_requests]},
		pluck="parent",
		distinct=True,
	):
		update_payment_order_status(payment_order)


def set_payment_requests_as_ordered(payment_requests: list[str]):
	if payment_requests:
		frappe.db.set_value(
			"Payment Request", {"name": ["in", payment_requests]}, "status", "Payment Ordered"
		)


def _readable_payment_order(filters: dict) -> str | None:
	"""Authorise the parent before reading its rows.

	A child table carries no permissions of its own, so a read of it has to be authorised on the
	Payment Order the rows belong to.
	"""
	parent = filters.get("parent")
	if not parent or not frappe.db.exists("Payment Order", parent):
		return None

	ptype = "select" if frappe.only_has_select_perm("Payment Order") else "read"
	frappe.has_permission("Payment Order", ptype, doc=parent, throw=True)
	return parent


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_mop_query(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	if not _readable_payment_order(filters):
		return []

	return frappe.get_all(
		"Payment Order Reference",
		filters={"parent": filters.get("parent"), "mode_of_payment": ["like", f"%{txt}%"]},
		fields=["mode_of_payment"],
		limit_start=start,
		limit_page_length=page_len,
		order_by="",  # match the original query (no ORDER BY); avoid get_all's default sort
		as_list=True,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_supplier_query(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	if not _readable_payment_order(filters):
		return []

	rows = frappe.get_all(
		"Payment Order Reference",
		filters={"parent": filters.get("parent"), "supplier": ["like", f"%{txt}%"]},
		fields=["supplier", "payment_request"],
	)
	owing = get_requests_still_owed([row.payment_request for row in rows])
	suppliers = sorted({row.supplier for row in rows if row.payment_request in owing})
	return [(supplier,) for supplier in suppliers[start : start + page_len]]


@frappe.whitelist(methods=["POST"])
def make_payment_records(name: str, supplier: str, mode_of_payment: str | None = None):
	doc = frappe.get_doc("Payment Order", name)
	doc.check_permission()
	make_payment_entry(doc, supplier, mode_of_payment)


def make_payment_entry(doc, supplier, mode_of_payment=None):
	"""Make one draft Payment Entry that pays the supplier's requests in the order."""
	rows = get_unpaid_rows(doc, supplier, mode_of_payment)
	# the supplier's account chosen on the requests, left for the user to pick when they differ
	party_bank_accounts = {d.bank_account for d in rows}

	pe = frappe.new_doc("Payment Entry")
	pe.update(
		{
			"payment_type": "Pay",
			"company": doc.company,
			"posting_date": nowdate(),
			"mode_of_payment": mode_of_payment,
			"party_type": "Supplier",
			"party": supplier,
			"paid_from": doc.account,
			"bank_account": doc.company_bank_account,
			"party_bank_account": party_bank_accounts.pop() if len(party_bank_accounts) == 1 else None,
			"payment_order": doc.name,
			# keeps it out of a second order, which would pay the supplier twice
			"payment_order_status": "Payment Ordered",
			# a bank payment needs a reference, and the order is the instruction sent to the bank
			"reference_no": doc.name,
			"reference_date": nowdate(),
		}
	)
	pe.setup_party_account_field()
	pe.set_missing_values()
	pe.set_exchange_rate()

	for reference in get_payment_entry_references(rows, pe.party_account_currency):
		pe.append("references", reference)
	pe.set_missing_ref_details()

	# the order holds each request's outstanding in the supplier's account currency
	pe.received_amount = sum(flt(d.amount) for d in rows)
	pe.paid_amount = pe.received_amount
	if pe.paid_from_account_currency != pe.paid_to_account_currency:
		pe.paid_amount = flt(
			pe.received_amount * pe.target_exchange_rate / pe.source_exchange_rate,
			pe.precision("paid_amount"),
		)
	pe.set_amounts()

	pe.insert()
	set_payment_reference([d.name for d in rows], pe.name)
	frappe.msgprint(_("{0} {1} created").format(_(pe.doctype), get_link_to_form(pe.doctype, pe.name)))


# a row per request, or per payment term when the request or the document's template names the terms
def get_payment_entry_references(rows, party_account_currency):
	term_based_vouchers = get_term_based_allocation_vouchers(
		{(d.reference_doctype, d.reference_name) for d in rows}
	)
	requested_terms = get_requested_terms([d.payment_request for d in rows])

	references = []
	documents = {}
	unpaid_terms = {}
	for d in rows:
		voucher = (d.reference_doctype, d.reference_name)
		reference = {
			"reference_doctype": d.reference_doctype,
			"reference_name": d.reference_name,
			"allocated_amount": d.amount,
			"payment_request": d.payment_request,
		}
		is_term_based = voucher in term_based_vouchers
		terms = requested_terms[d.payment_request]
		if not is_term_based and not terms:
			references.append(reference)
			continue

		if voucher not in documents:
			documents[voucher] = frappe.get_doc(*voucher)
			unpaid_terms[voucher] = get_unpaid_terms(documents[voucher], party_account_currency)

		term_references = []
		if is_term_based or has_distinct_payment_terms(documents[voucher]):
			term_references = split_by_payment_terms(reference, unpaid_terms[voucher], terms)
			if not is_term_based and not is_fully_allocated(term_references, flt(d.amount)):
				term_references = []

		references.extend(term_references or [reference])

	return references


def get_requested_terms(payment_requests):
	requested_terms = defaultdict(set)
	for term in frappe.get_all(
		"Payment Reference",
		filters={"parenttype": "Payment Request", "parent": ["in", payment_requests]},
		fields=["parent", "payment_term"],
	):
		requested_terms[term.parent].add(term.payment_term)

	return requested_terms


def get_unpaid_rows(doc, supplier, mode_of_payment=None):
	rows = [
		d
		for d in doc.references
		if d.supplier == supplier and (not mode_of_payment or mode_of_payment == d.mode_of_payment)
	]
	# locked, so two users can't both make a payment for the same request
	owing = get_requests_still_owed([d.payment_request for d in rows], for_update=True)
	in_draft = get_requests_in_draft_payments(list(owing))
	# an older order's draft Journal Entry still holds its rows
	draft_journals = set(
		frappe.get_all(
			"Journal Entry",
			filters={
				"name": ["in", [d.payment_reference for d in rows if d.payment_reference] or [""]],
				"docstatus": 0,
			},
			pluck="name",
		)
	)

	# a request partly paid elsewhere is paid for what is left
	rows = [
		frappe._dict(d.as_dict(), amount=owing[d.payment_request])
		for d in rows
		if d.payment_request in owing
		and d.payment_request not in in_draft
		and d.payment_reference not in draft_journals
	]
	if not rows:
		frappe.throw(_("Payments are already created for Supplier {0}").format(supplier))

	return rows


def get_requests_in_draft_payments(payment_requests: list[str]) -> set[str]:
	# a discarded payment keeps its rows at docstatus 0, so the payment itself is checked
	payment = frappe.qb.DocType("Payment Entry")
	reference = frappe.qb.DocType("Payment Entry Reference")
	return {
		row[0]
		for row in frappe.qb.from_(reference)
		.join(payment)
		.on(payment.name == reference.parent)
		.select(reference.payment_request)
		.where(reference.payment_request.isin(payment_requests or [""]))
		.where(payment.docstatus == 0)
		.for_update()
		.run()
	}


def get_requests_still_owed(payment_requests: list[str], for_update=False) -> dict[str, float]:
	# what is left to pay on each request that is not paid yet
	return dict(
		frappe.qb.get_query(
			"Payment Request",
			fields=["name", "outstanding_amount"],
			filters={
				"name": ["in", list(set(payment_requests)) or [""]],
				"status": ["not in", ("Paid", "Cancelled")],
				"outstanding_amount": [">", 0],
			},
			for_update=for_update,
		).run()
	)


def set_payment_reference(rows: list[str], voucher_no: str | None):
	order_reference = frappe.qb.DocType("Payment Order Reference")
	frappe.qb.update(order_reference).set(order_reference.payment_reference, voucher_no).where(
		order_reference.name.isin(rows)
	).run()


def clear_payment_reference(voucher):
	"""Free the order's rows paid by a Journal Entry or Payment Entry, so they can be paid again."""
	if not voucher.payment_order:
		return

	order_reference = frappe.qb.DocType("Payment Order Reference")
	frappe.qb.update(order_reference).set(order_reference.payment_reference, None).where(
		order_reference.parent == voucher.payment_order
	).where(order_reference.payment_reference == voucher.name).run()


def reset_payment_order_requests(payment_entry):
	# a cancelled payment of an order leaves its unpaid requests ordered, to be paid again from the order
	if not payment_entry.payment_order:
		return

	ordered_requests = frappe.get_all(
		"Payment Order Reference",
		filters={
			"parent": payment_entry.payment_order,
			"parenttype": "Payment Order",
			"payment_request": ["in", [row.payment_request for row in payment_entry.references]],
		},
		pluck="payment_request",
	)
	set_payment_requests_as_ordered(
		frappe.get_all(
			"Payment Request", filters={"name": ["in", ordered_requests], "status": "Initiated"}, pluck="name"
		)
		if ordered_requests
		else []
	)
	clear_payment_reference(payment_entry)
	update_payment_order_status(payment_entry.payment_order)


def update_payment_requests_from_journal_entry(journal_entry, cancel=False):
	if not journal_entry.payment_order:
		return

	references = get_payment_request_allocations(journal_entry)
	update_payment_requests_as_per_pe_references(references, cancel=cancel)

	if cancel:
		set_payment_requests_as_ordered([row.payment_request for row in references])
		clear_payment_reference(journal_entry)

	update_payment_order_status(journal_entry.payment_order)


def get_payment_request_allocations(journal_entry):
	paid_amounts = defaultdict(float)
	for row in journal_entry.accounts:
		if row.reference_type and row.reference_name:
			paid_amounts[(row.reference_type, row.reference_name)] += flt(row.debit_in_account_currency)

	allocations = []
	for row in frappe.get_all(
		"Payment Order Reference",
		filters={
			"parent": journal_entry.payment_order,
			"parenttype": "Payment Order",
			"payment_reference": journal_entry.name,
			"payment_request": ["is", "set"],
		},
		fields=["payment_request", "amount", "reference_doctype", "reference_name"],
		order_by="idx",
	):
		key = (row.reference_doctype, row.reference_name)
		allocated_amount = min(flt(row.amount), paid_amounts[key])
		paid_amounts[key] -= allocated_amount
		if allocated_amount > 0:
			allocations.append(
				frappe._dict(payment_request=row.payment_request, allocated_amount=allocated_amount)
			)

	return allocations
