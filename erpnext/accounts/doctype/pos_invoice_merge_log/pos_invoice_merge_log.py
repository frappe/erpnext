# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import hashlib
import json
from itertools import groupby

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.mapper import map_child_doc, map_doc
from frappe.query_builder import DocType
from frappe.utils import cint, flt, get_time, getdate, nowdate, nowtime
from frappe.utils.background_jobs import enqueue, is_job_enqueued
from frappe.utils.nestedset import get_descendants_of
from frappe.utils.scheduler import is_scheduler_inactive

from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_checks_for_pl_and_bs_accounts,
)


class POSInvoiceMergeLog(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.pos_invoice_reference.pos_invoice_reference import POSInvoiceReference

		amended_from: DF.Link | None
		company: DF.Link
		consolidated_credit_note: DF.Link | None
		consolidated_invoice: DF.Link | None
		customer: DF.Link
		customer_group: DF.Link | None
		merge_invoices_based_on: DF.Literal["Customer", "Customer Group"]
		pos_closing_entry: DF.Link | None
		pos_invoices: DF.Table[POSInvoiceReference]
		posting_date: DF.Date
		posting_time: DF.Time
	# end: auto-generated types

	def validate(self):
		self.validate_customer()
		self.validate_pos_invoice_status()
		self.validate_duplicate_pos_invoices()
		self.validate_change_adjustment_account()

	def validate_change_adjustment_account(self):
		"""The consolidated invoice posts all change adjustments to a single account."""
		if accounts := get_change_adjustment_accounts([d.pos_invoice for d in self.pos_invoices]):
			if len(accounts) > 1:
				frappe.throw(
					_(
						"POS Invoices with Change Adjustments posted to different accounts ({0}) cannot be merged together."
					).format(", ".join(frappe.bold(account) for account in accounts))
				)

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

	def validate_customer(self):
		if self.merge_invoices_based_on == "Customer Group":
			self.validate_customer_group()
			return

		for d in self.pos_invoices:
			if d.customer != self.customer:
				frappe.throw(
					_("Row #{0}: POS Invoice {1} is not against customer {2}").format(
						d.idx, d.pos_invoice, self.customer
					)
				)

	def validate_customer_group(self):
		if not self.customer_group:
			frappe.throw(_("Customer Group is mandatory to merge invoices based on Customer Group"))

		customer_groups = [self.customer_group, *get_descendants_of("Customer Group", self.customer_group)]
		customers_outside_group = frappe.get_all(
			"Customer",
			filters={
				"name": ["in", list({d.customer for d in self.pos_invoices})],
				"customer_group": ["not in", customer_groups],
			},
			pluck="name",
		)
		for d in self.pos_invoices:
			if d.customer in customers_outside_group:
				frappe.throw(
					_("Row #{0}: Customer {1} of POS Invoice {2} is not in Customer Group {3}").format(
						d.idx,
						frappe.bold(d.customer),
						frappe.bold(d.pos_invoice),
						frappe.bold(self.customer_group),
					)
				)

		# the merged invoice bills one customer, which cannot deliver another customer's Sales Order
		other_customer_invoices = [d.pos_invoice for d in self.pos_invoices if d.customer != self.customer]
		linked_invoices = set(
			frappe.get_all(
				"POS Invoice Item",
				filters={"parent": ["in", other_customer_invoices], "so_detail": ["is", "set"]},
				pluck="parent",
			)
			if other_customer_invoices
			else []
		)
		for d in self.pos_invoices:
			if d.pos_invoice in linked_invoices:
				frappe.throw(
					_(
						"Row #{0}: POS Invoice {1} delivers a Sales Order of Customer {2}. Merge it based on Customer."
					).format(d.idx, frappe.bold(d.pos_invoice), frappe.bold(d.customer))
				)

	def validate_pos_invoice_status(self):
		pos_invoice_names = [d.pos_invoice for d in self.pos_invoices]
		invoices = get_pos_invoice_values(
			pos_invoice_names, ["status", "docstatus", "is_return", "return_against"]
		)
		return_against_invoices = get_pos_invoice_values(
			[d.return_against for d in invoices.values() if d.is_return and d.return_against], ["status"]
		)

		for d in self.pos_invoices:
			invoice = invoices[d.pos_invoice]
			status, docstatus, is_return, return_against = (
				invoice.status,
				invoice.docstatus,
				invoice.is_return,
				invoice.return_against,
			)

			bold_pos_invoice = frappe.bold(d.pos_invoice)
			bold_status = frappe.bold(status)
			if docstatus != 1:
				frappe.throw(
					_("Row #{0}: POS Invoice {1} is not submitted yet").format(d.idx, bold_pos_invoice)
				)
			if status == "Consolidated":
				frappe.throw(
					_("Row #{0}: POS Invoice {1} has been {2}").format(d.idx, bold_pos_invoice, bold_status)
				)
			if is_return and return_against and return_against not in pos_invoice_names:
				bold_return_against = frappe.bold(return_against)
				if return_against_invoices.get(return_against, {}).get("status") != "Consolidated":
					# if return entry is not getting merged in the current pos closing and if it is not consolidated
					msg = _(
						"Row #{0}: The original Invoice {1} of return invoice {2} is not consolidated."
					).format(d.idx, bold_return_against, bold_pos_invoice)
					msg += " "
					msg += _(
						"The original invoice should be consolidated before or along with the return invoice."
					)
					msg += "<br><br>"
					msg += _("You can add the original invoice {0} manually to proceed.").format(
						bold_return_against
					)
					frappe.throw(msg)

	def on_submit(self):
		pos_invoice_docs = [frappe.get_cached_doc("POS Invoice", d.pos_invoice) for d in self.pos_invoices]

		returns = [d for d in pos_invoice_docs if d.get("is_return") == 1]
		sales = [d for d in pos_invoice_docs if d.get("is_return") == 0]

		sales_invoice, credit_notes = "", {}
		sales_invoice_doc = None
		if sales:
			sales_invoice_doc = self.process_merging_into_sales_invoice(sales)
			sales_invoice = sales_invoice_doc.name

		if returns:
			distinguished_returns = self.distinguish_return_pos_invoices(returns, sales_invoice_doc)
			credit_notes = self.process_merging_into_credit_notes(distinguished_returns)

		self.save()  # save consolidated_sales_invoice & consolidated_credit_note ref in merge log
		self.update_pos_invoices(pos_invoice_docs, sales_invoice, credit_notes)

	def on_cancel(self):
		pos_invoice_docs = [frappe.get_cached_doc("POS Invoice", d.pos_invoice) for d in self.pos_invoices]
		credit_notes = self.get_consolidated_credit_notes()

		self.update_pos_invoices(pos_invoice_docs)
		self.cancel_linked_invoices(credit_notes)
		self.serial_and_batch_bundle_reference_for_pos_invoice()
		self.delink_serial_and_batch_bundle()

	def process_merging_into_sales_invoice(self, data):
		sales_invoice = self.get_new_sales_invoice()
		sales_invoice = self.merge_pos_invoice_into(sales_invoice, data)

		sales_invoice.is_consolidated = 1
		sales_invoice.flags.is_consolidated = True
		sales_invoice.set_posting_time = 1

		if not sales_invoice.posting_date:
			sales_invoice.posting_date = getdate(self.posting_date)

		if not sales_invoice.posting_time:
			sales_invoice.posting_time = get_time(self.posting_time)

		sales_invoice.save()
		sales_invoice.submit()
		self.consolidated_invoice = sales_invoice.name

		return sales_invoice

	def process_merging_into_credit_notes(self, data):
		credit_notes = {}
		for key, returns in data.items():
			# a credit note applies one billed amount flag to all its rows, so keep each choice apart
			for flag in sorted({cint(d.update_billed_amount_in_sales_order) for d in returns}):
				value = [d for d in returns if cint(d.update_billed_amount_in_sales_order) == flag]
				credit_note = self.get_new_sales_invoice()
				credit_note.is_return = 1

				credit_note = self.merge_pos_invoice_into(credit_note, value)
				credit_note.return_against = key

				credit_note.is_consolidated = 1
				credit_note.flags.is_consolidated = True
				credit_note.set_posting_time = 1
				# TODO: return could be against multiple sales invoice which could also have been consolidated?
				# credit_note.return_against = self.consolidated_invoice
				credit_note.save()
				credit_note.submit()

				self.consolidated_credit_note = credit_note.name
				credit_notes[credit_note.name] = [d.name for d in value]

		return credit_notes

	def distinguish_return_pos_invoices(self, data, sales_invoice_doc=None):
		return_invoices = {}

		return_invoices[sales_invoice_doc.name if sales_invoice_doc else None] = []

		return_against_invoices = get_pos_invoice_values(
			[doc.return_against for doc in data if doc.return_against], ["consolidated_invoice"]
		)
		for doc in data:
			sales_invoices_of_return_against = return_against_invoices.get(doc.return_against, {}).get(
				"consolidated_invoice"
			)
			if sales_invoices_of_return_against:
				if sales_invoices_of_return_against in return_invoices:
					return_invoices[sales_invoices_of_return_against].append(doc)
				else:
					return_invoices[sales_invoices_of_return_against] = [doc]
			else:
				return_invoices[sales_invoice_doc.name if sales_invoice_doc else None].append(doc)

		return return_invoices

	def merge_pos_invoice_into(self, invoice, data):
		items, payments, taxes, item_tax_details = [], [], [], []

		loyalty_amount_sum, loyalty_points_sum, idx = 0, 0, 1

		reversed_rows = get_reversed_rows([doc.return_against for doc in data if doc.is_return])

		for doc in data:
			old_new_item_map = frappe._dict()
			old_new_tax_map = frappe._dict()
			map_doc(doc, invoice, table_map={"doctype": invoice.doctype})

			if doc.get("posting_date"):
				invoice.posting_date = getdate(doc.posting_date)
				invoice.posting_time = get_time(doc.posting_time)

			if doc.redeem_loyalty_points:
				invoice.loyalty_redemption_account = doc.loyalty_redemption_account
				invoice.loyalty_redemption_cost_center = doc.loyalty_redemption_cost_center
				loyalty_points_sum += doc.loyalty_points
				loyalty_amount_sum += doc.loyalty_amount

			for item in doc.get("items"):
				item.rate = item.net_rate
				item.amount = item.net_amount
				item.base_amount = item.base_net_amount
				item.price_list_rate = 0
				si_item = map_child_doc(
					item,
					invoice,
					{
						"doctype": "Sales Invoice Item",
						# no_copy fields: the consolidated invoice delivers and bills the order rows
						"field_map": {
							"incoming_rate": "incoming_rate",
							"sales_order": "sales_order",
							"so_detail": "so_detail",
						},
					},
				)
				si_item.pos_invoice = doc.name
				si_item.pos_invoice_item = item.name
				# an order link without its row was never checked, so it must not skip the credit limit check
				if not si_item.so_detail:
					si_item.sales_order = None
				if doc.is_return:
					reversed_row = reversed_rows.get(item.pos_invoice_item) or frappe._dict()
					si_item.sales_invoice_item = reversed_row.get("name")
					# quote the rate of the row being reversed: rounding an invoice-level discount
					# can leave a return's net rate a minor unit above the sale's, and
					# validate_returned_items refuses a return priced above its original
					if si_item.sales_invoice_item:
						si_item.rate = reversed_row.rate
				if item.serial_and_batch_bundle:
					si_item.serial_and_batch_bundle = item.serial_and_batch_bundle
				items.append(si_item)
				old_new_item_map[item.name] = si_item

			for tax in doc.get("taxes"):
				found = False
				for t in taxes:
					if t.account_head == tax.account_head and t.cost_center == tax.cost_center:
						t.tax_amount = flt(t.tax_amount) + flt(tax.tax_amount_after_discount_amount)
						t.base_tax_amount = flt(t.base_tax_amount) + flt(
							tax.base_tax_amount_after_discount_amount
						)
						old_new_tax_map[tax.name] = t
						found = True
				if not found:
					tax.charge_type = "Actual"
					tax.idx = idx
					tax.row_id = None
					idx += 1
					tax.included_in_print_rate = 0
					tax.tax_amount = tax.tax_amount_after_discount_amount
					tax.base_tax_amount = tax.base_tax_amount_after_discount_amount
					tax.dont_recompute_tax = 1
					taxes.append(tax)
					old_new_tax_map[tax.name] = tax

			for payment in doc.get("payments"):
				found = False
				for pay in payments:
					if pay.account == payment.account and pay.mode_of_payment == payment.mode_of_payment:
						pay.amount = flt(pay.amount) + flt(payment.amount)
						pay.base_amount = flt(pay.base_amount) + flt(payment.base_amount)
						found = True
				if not found:
					payments.append(payment)

			for d in doc.get("item_wise_tax_details") or []:
				row = frappe._dict(
					item=old_new_item_map[d.item_row],
					tax=old_new_tax_map[d.tax_row],
					amount=d.amount,
					rate=d.rate,
					taxable_amount=d.taxable_amount,
				)
				item_tax_details.append(row)

		if loyalty_points_sum:
			invoice.redeem_loyalty_points = 1
			invoice.loyalty_points = loyalty_points_sum
			invoice.loyalty_amount = loyalty_amount_sum

		invoice.set("items", items)
		invoice.set("payments", payments)
		invoice.set("taxes", taxes)
		set_summed_amounts(
			invoice,
			data,
			[
				"rounding_adjustment",
				"base_rounding_adjustment",
				"rounded_total",
				"base_rounded_total",
				"change_amount",
				"base_change_amount",
				"change_adjustment",
				"base_change_adjustment",
				"write_off_amount",
				"base_write_off_amount",
			],
		)
		invoice.flags.keep_change_amount = True
		# map_doc leaves the account of the last invoice, which may have had no adjustment
		if accounts := get_change_adjustment_accounts([doc.name for doc in data]):
			invoice.change_adjustment_account = accounts[0]
		# the write-offs of the POS invoices are summed above, the flag of the last one mapped
		# would write off the unpaid balance of all of them
		invoice.write_off_outstanding_amount_automatically = 0
		invoice.additional_discount_percentage = 0
		invoice.discount_amount = 0.0
		invoice.taxes_and_charges = None
		invoice.ignore_pricing_rule = 1
		invoice.customer = self.customer
		invoice.disable_rounded_total = cint(
			frappe.db.get_value("POS Profile", invoice.pos_profile, "disable_rounded_total")
		)
		accounting_dimensions = get_checks_for_pl_and_bs_accounts()
		accounting_dimensions_fields = [d.fieldname for d in accounting_dimensions]
		dimension_values = frappe.db.get_value(
			"POS Profile",
			{"name": invoice.pos_profile},
			[*accounting_dimensions_fields, "cost_center", "project"],
			as_dict=1,
		)
		for dimension in accounting_dimensions:
			dimension_value = (
				data[0].get(dimension.fieldname)
				if data[0].get(dimension.fieldname)
				else dimension_values.get(dimension.fieldname)
			)

			if not dimension_value and (dimension.mandatory_for_pl or dimension.mandatory_for_bs):
				frappe.throw(
					_("Please set Accounting Dimension {0} in {1}").format(
						frappe.bold(dimension.label),
						frappe.get_desk_link("POS Profile", invoice.pos_profile),
					)
				)

			invoice.set(dimension.fieldname, dimension_value)

		invoice.set(
			"cost_center",
			data[0].get("cost_center") if data[0].get("cost_center") else dimension_values.get("cost_center"),
		)
		invoice.set(
			"project", data[0].get("project") if data[0].get("project") else dimension_values.get("project")
		)

		if self.merge_invoices_based_on == "Customer Group":
			invoice.flags.ignore_pos_profile = True
			invoice.pos_profile = ""

		# Unset Commission Section
		invoice.set("sales_partner", None)
		invoice.set("commission_rate", 0)
		invoice.set("total_commission", 0)
		invoice._item_wise_tax_details = item_tax_details

		return invoice

	def get_new_sales_invoice(self):
		sales_invoice = frappe.new_doc("Sales Invoice")
		sales_invoice.flags.ignore_permissions = self.flags.ignore_permissions
		sales_invoice.customer = self.customer
		sales_invoice.is_pos = 1
		sales_invoice.posting_date = None
		sales_invoice.posting_time = None

		return sales_invoice

	def update_pos_invoices(self, invoice_docs, sales_invoice="", credit_notes=None):
		for doc in invoice_docs:
			doc.load_from_db()
			inv = sales_invoice
			if doc.is_return and credit_notes:
				for key, value in credit_notes.items():
					if doc.name in value:
						inv = key
						break
			doc.update({"consolidated_invoice": None if self.docstatus == 2 else inv})
			doc.set_status(update=True)
			doc.save()

	def serial_and_batch_bundle_reference_for_pos_invoice(self):
		for d in self.pos_invoices:
			pos_invoice = frappe.get_doc("POS Invoice", d.pos_invoice)
			for table_name in ["items", "packed_items"]:
				pos_invoice.set_serial_and_batch_bundle(table_name)

	def delink_serial_and_batch_bundle(self):
		bundles = self.get_serial_and_batch_bundles()
		if not bundles:
			return

		sle_table = frappe.qb.DocType("Stock Ledger Entry")
		query = (
			frappe.qb.update(sle_table)
			.set(sle_table.serial_and_batch_bundle, None)
			.where(sle_table.serial_and_batch_bundle.isin(bundles) & sle_table.is_cancelled == 1)
		)

		query.run()

	def get_serial_and_batch_bundles(self):
		pos_invoices = []
		for d in self.pos_invoices:
			pos_invoices.append(d.pos_invoice)

		if pos_invoices:
			return frappe.get_all(
				"POS Invoice Item",
				filters={
					"docstatus": 1,
					"parent": ["in", pos_invoices],
					"serial_and_batch_bundle": ["is", "set"],
				},
				pluck="serial_and_batch_bundle",
			)

		return []

	def get_consolidated_credit_notes(self):
		return frappe.get_all(
			"POS Invoice",
			filters={
				"name": ["in", [d.pos_invoice for d in self.pos_invoices]],
				"is_return": 1,
				"consolidated_invoice": ["is", "set"],
			},
			pluck="consolidated_invoice",
			distinct=True,
		)

	def cancel_linked_invoices(self, credit_notes):
		for si_name in [*credit_notes, self.consolidated_invoice]:
			if not si_name:
				continue
			si = frappe.get_doc("Sales Invoice", si_name)
			if self.is_made_by_this_log(si):
				si.flags.ignore_permissions = self.flags.ignore_permissions
			si.flags.ignore_validate = True
			si.cancel()

	def is_made_by_this_log(self, sales_invoice):
		if not sales_invoice.is_consolidated:
			return False
		return bool(
			frappe.db.exists(
				"Sales Invoice Item",
				{
					"parent": sales_invoice.name,
					"pos_invoice": ["in", [d.pos_invoice for d in self.pos_invoices]],
				},
			)
		)


def get_change_adjustment_accounts(pos_invoices: list[str]) -> list[str]:
	if not pos_invoices:
		return []

	accounts = frappe.get_all(
		"POS Invoice",
		filters={"name": ["in", pos_invoices], "change_adjustment": ["!=", 0]},
		pluck="change_adjustment_account",
		distinct=True,
	)
	return sorted(accounts, key=str.casefold)


def set_summed_amounts(invoice, data, fieldnames):
	for fieldname in fieldnames:
		invoice.set(fieldname, sum(flt(doc.get(fieldname)) for doc in data))


def get_reversed_rows(return_against):
	"""Rows of the consolidated sales these returns reverse, keyed by the POS invoice row."""
	if not return_against:
		return {}

	sales_invoice = DocType("Sales Invoice")
	sales_invoice_item = DocType("Sales Invoice Item")

	rows = (
		frappe.qb.from_(sales_invoice)
		.from_(sales_invoice_item)
		.select(sales_invoice_item.name, sales_invoice_item.rate, sales_invoice_item.pos_invoice_item)
		.where(
			(sales_invoice.name == sales_invoice_item.parent)
			& (sales_invoice.is_return == 0)
			& (sales_invoice_item.pos_invoice.isin(return_against))
		)
	).run(as_dict=True)

	return {row.pos_invoice_item: row for row in rows}


def get_all_unconsolidated_invoices():
	filters = {
		"consolidated_invoice": ["in", ["", None]],
		"status": ["not in", ["Consolidated"]],
		"docstatus": 1,
	}
	pos_invoices = frappe.db.get_all(
		"POS Invoice",
		filters=filters,
		fields=[
			"name as pos_invoice",
			"posting_date",
			"grand_total",
			"customer",
			"is_return",
			"return_against",
		],
	)

	return pos_invoices


def get_pos_invoice_values(names, fields):
	if not names:
		return {}

	return {
		d.name: d
		for d in frappe.get_all("POS Invoice", filters={"name": ["in", names]}, fields=["name", *fields])
	}


def get_invoice_customer_map(pos_invoices):
	# pos_invoice_customer_map = { 'Customer 1': [{}, {}, {}], 'Customer 2' : [{}] }
	pos_invoice_customer_map = {}
	for invoice in pos_invoices:
		customer = invoice.get("customer")
		pos_invoice_customer_map.setdefault(customer, [])
		pos_invoice_customer_map[customer].append(invoice)

	for customer, invoices in pos_invoice_customer_map.items():
		pos_invoice_customer_map[customer] = split_invoices_by_accounting_dimension(invoices)

	return pos_invoice_customer_map


def split_invoices_by_accounting_dimension(pos_invoices):
	# pos_invoices = {
	# 	{'dim_field1': 'dim_field1_value1', 'dim_field2': 'dim_field2_value1'}: [],
	# 	{'dim_field1': 'dim_field1_value2', 'dim_field2': 'dim_field2_value1'}: []
	# }
	pos_invoice_accounting_dimensions_map = {}
	dimension_fields = [d.fieldname for d in get_checks_for_pl_and_bs_accounts()]
	# invoices posting change adjustments to different accounts are consolidated separately
	dimension_fields += ["cost_center", "project", "change_adjustment_account"]
	invoice_dimensions = get_pos_invoice_values([d.pos_invoice for d in pos_invoices], dimension_fields)
	for invoice in pos_invoices:
		dimensions = invoice_dimensions[invoice.pos_invoice]
		accounting_dimensions = {field: dimensions[field] for field in dimension_fields}

		accounting_dimensions_dic_hash = hashlib.sha256(
			json.dumps(accounting_dimensions).encode()
		).hexdigest()

		pos_invoice_accounting_dimensions_map.setdefault(accounting_dimensions_dic_hash, [])
		pos_invoice_accounting_dimensions_map[accounting_dimensions_dic_hash].append(invoice)

	return pos_invoice_accounting_dimensions_map


def consolidate_pos_invoices(pos_invoices=None, closing_entry=None):
	invoices = pos_invoices or (closing_entry and closing_entry.get("pos_invoices"))
	if frappe.in_test and not invoices:
		invoices = get_all_unconsolidated_invoices()

	invoice_by_customer = get_invoice_customer_map(invoices)

	if len(invoices) >= 10 and closing_entry:
		closing_entry.set_status(update=True, status="Queued")
		enqueue_job(create_merge_logs, invoice_by_customer=invoice_by_customer, closing_entry=closing_entry)
	else:
		create_merge_logs(invoice_by_customer, closing_entry)


def unconsolidate_pos_invoices(closing_entry):
	merge_logs = frappe.get_all(
		"POS Invoice Merge Log", filters={"pos_closing_entry": closing_entry.name}, pluck="name"
	)

	if len(closing_entry.pos_invoices) >= 10:
		closing_entry.ignore_linked_doctypes = ("POS Invoice Merge Log", "Sales Invoice")
		closing_entry.set_status(update=True, status="Queued")
		enqueue_job(cancel_merge_logs, merge_logs=merge_logs, closing_entry=closing_entry)
	else:
		cancel_merge_logs(merge_logs, closing_entry)


def split_invoices(invoices):
	"""Keep returns before later sales that can consume the returned stock."""
	invoice_rows = {invoice.pos_invoice: invoice for invoice in invoices}
	ordered_invoices = frappe.get_all(
		"POS Invoice",
		filters={"name": ["in", list(invoice_rows)]},
		fields=["name", "is_return"],
		order_by="posting_date, posting_time, creation, name",
	)
	return [
		[invoice_rows[invoice.name] for invoice in group]
		for is_return, group in groupby(ordered_invoices, key=lambda invoice: invoice.is_return)
	]


def create_merge_logs(invoice_by_customer, closing_entry=None):
	def merge_and_close():
		invoice_groups = {
			invoice.pos_invoice: (customer, dimension)
			for customer, dimensions in invoice_by_customer.items()
			for dimension, invoices in dimensions.items()
			for invoice in invoices
		}
		invoices = [
			invoice
			for dimensions in invoice_by_customer.values()
			for invoices in dimensions.values()
			for invoice in invoices
		]
		for batch in split_invoices(invoices):
			grouped_invoices = {}
			for invoice in batch:
				grouped_invoices.setdefault(invoice_groups[invoice.pos_invoice], []).append(invoice)

			for group, invoices in grouped_invoices.items():
				merge_log = frappe.new_doc("POS Invoice Merge Log")
				merge_log.posting_date = (
					getdate(closing_entry.get("posting_date")) if closing_entry else nowdate()
				)
				merge_log.posting_time = (
					get_time(closing_entry.get("posting_time")) if closing_entry else nowtime()
				)
				merge_log.company = closing_entry.get("company") if closing_entry else None
				merge_log.customer = group[0]
				merge_log.pos_closing_entry = closing_entry.get("name") if closing_entry else None
				merge_log.set("pos_invoices", [{"pos_invoice": invoice.pos_invoice} for invoice in invoices])
				merge_log.save(ignore_permissions=True)
				merge_log.submit()
		if closing_entry:
			closing_entry.set_status(update=True, status="Submitted")
			closing_entry.db_set("error_message", "")
			closing_entry.update_opening_entry()

	if frappe.in_test:
		merge_and_close()
	else:
		try:
			merge_and_close()
		except Exception as e:
			frappe.db.rollback()
			message_log = frappe.message_log.pop() if frappe.message_log else str(e)
			error_message = get_error_message(message_log)

			if closing_entry:
				set_closing_entry_status_after_failure(closing_entry, "Failed", error_message)
			raise

		finally:
			# nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- background job saves progress or failure status
			frappe.db.commit()
			frappe.publish_realtime("closing_process_complete", user=frappe.session.user)


def cancel_merge_logs(merge_logs, closing_entry=None):
	# Undo later resales before their stock returns and the original sales.
	merge_logs = frappe.get_all(
		"POS Invoice Merge Log",
		filters={"name": ["in", merge_logs]},
		order_by="creation desc, name desc",
		pluck="name",
	)

	def merge_cancel_and_close():
		for log in merge_logs:
			merge_log = frappe.get_doc("POS Invoice Merge Log", log)
			if merge_log.docstatus == 2:
				continue

			merge_log.flags.ignore_permissions = True
			merge_log.cancel()

		if closing_entry:
			closing_entry.set_status(update=True, status="Cancelled")
			closing_entry.db_set("error_message", "")
			closing_entry.update_opening_entry(for_cancel=True)

	if frappe.flags.in_test:
		merge_cancel_and_close()
	else:
		try:
			merge_cancel_and_close()
		except Exception as e:
			frappe.db.rollback()
			message_log = frappe.message_log.pop() if frappe.message_log else str(e)
			error_message = get_error_message(message_log)

			if closing_entry:
				set_closing_entry_status_after_failure(closing_entry, "Submitted", error_message)
			raise

		finally:
			# nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- background job saves progress or failure status
			frappe.db.commit()
			frappe.publish_realtime("closing_process_complete", user=frappe.session.user)


def set_closing_entry_status_after_failure(closing_entry, status, error_message):
	docstatus = frappe.db.get_value("POS Closing Entry", closing_entry.name, "docstatus")
	if not docstatus:
		return

	if isinstance(error_message, list):
		error_message = json.dumps(error_message)

	closing_entry.db_set({"status": "Failed" if docstatus == 2 else status, "error_message": error_message})


def enqueue_job(job, **kwargs):
	check_scheduler_status()

	closing_entry = kwargs.get("closing_entry") or {}

	job_id = get_merge_job_id(closing_entry.get("name"))
	if not is_job_enqueued(job_id):
		enqueue(
			job,
			**kwargs,
			queue="long",
			timeout=10000,
			event="processing_merge_logs",
			job_id=job_id,
			now=frappe.conf.developer_mode or frappe.in_test,
			enqueue_after_commit=True,
		)

		if job == create_merge_logs:
			msg = _("POS Invoices will be consolidated in a background process")
		else:
			msg = _("POS Invoices will be unconsolidated in a background process")

		frappe.msgprint(msg, alert=1)


def is_merge_job_running(closing_entry_name):
	return is_job_enqueued(get_merge_job_id(closing_entry_name))


def get_merge_job_id(closing_entry_name):
	return "pos_invoice_merge::" + str(closing_entry_name)


def check_scheduler_status():
	if is_scheduler_inactive() and not frappe.in_test:
		frappe.throw(_("Scheduler is inactive. Cannot enqueue job."), title=_("Scheduler Inactive"))


def get_error_message(message) -> str:
	try:
		return message["message"]
	except Exception:
		return str(message)
