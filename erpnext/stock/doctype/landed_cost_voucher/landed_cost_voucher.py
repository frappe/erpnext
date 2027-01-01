# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# For license information, please see license.txt


from typing import Any

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.meta import get_field_precision
from frappe.query_builder.custom import ConstantColumn
from frappe.query_builder.functions import Coalesce, IfNull, Max, NullIf, Sum
from frappe.utils import cint, flt

import erpnext
from erpnext import is_perpetual_inventory_enabled
from erpnext.controllers.buying_controller import get_asset_purchase_amounts
from erpnext.controllers.taxes_and_totals import init_landed_taxes_and_totals
from erpnext.projects.doctype.project.project import update_purchase_cost
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.utilities.query import get_match_conditions_qb


class IncorrectCompanyValidationError(frappe.ValidationError):
	pass


RECEIPT_DOCUMENT_TYPES = ("Purchase Invoice", "Purchase Receipt", "Subcontracting Receipt", "Stock Entry")


class LandedCostVoucher(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.landed_cost_item.landed_cost_item import LandedCostItem
		from erpnext.stock.doctype.landed_cost_purchase_receipt.landed_cost_purchase_receipt import (
			LandedCostPurchaseReceipt,
		)
		from erpnext.stock.doctype.landed_cost_taxes_and_charges.landed_cost_taxes_and_charges import (
			LandedCostTaxesandCharges,
		)
		from erpnext.stock.doctype.landed_cost_vendor_invoice.landed_cost_vendor_invoice import (
			LandedCostVendorInvoice,
		)

		amended_from: DF.Link | None
		company: DF.Link
		distribute_charges_based_on: DF.Literal["Qty", "Amount", "Distribute Manually"]
		items: DF.Table[LandedCostItem]
		naming_series: DF.Literal["MAT-LCV-.YYYY.-"]
		posting_date: DF.Date
		purchase_receipts: DF.Table[LandedCostPurchaseReceipt]
		taxes: DF.Table[LandedCostTaxesandCharges]
		total_taxes_and_charges: DF.Currency
		total_vendor_invoices_cost: DF.Currency
		vendor_invoices: DF.Table[LandedCostVendorInvoice]
	# end: auto-generated types

	@frappe.whitelist()
	def get_items_from_purchase_receipts(self):
		self.set("items", [])
		for pr in self.get("purchase_receipts"):
			if pr.receipt_document_type and pr.receipt_document:
				check_receipt_document_access(pr.receipt_document_type, pr.receipt_document)
				pr_items = get_pr_items(pr)

				for d in pr_items:
					item = self.append("items")
					item.item_code = d.item_code
					item.description = d.description
					item.qty = d.qty
					item.rate = d.base_rate
					item.cost_center = d.cost_center or erpnext.get_default_cost_center(self.company)
					item.amount = d.base_amount
					item.receipt_document_type = pr.receipt_document_type
					item.receipt_document = pr.receipt_document
					item.is_fixed_asset = d.is_fixed_asset

					if pr.receipt_document_type == "Stock Entry":
						item.stock_entry_item = d.name
					else:
						item.purchase_receipt_item = d.name

	def validate(self):
		self.check_mandatory()
		self.validate_receipt_documents()
		self.validate_line_items()
		self.validate_expense_accounts()
		init_landed_taxes_and_totals(self)
		self.set_total_taxes_and_charges()
		if not self.get("items"):
			self.get_items_from_purchase_receipts()

		self.set_applicable_charges_on_item()
		self.set_vendor_invoice_amounts()
		self.set_total_vendor_invoices_cost()
		self.validate_vendor_invoice_claims()
		# Runs last: needs the items table populated by get_items_from_purchase_receipts
		self.validate_mandatory_dimensions()

	def set_vendor_invoice_amounts(self):
		"""Claim what is left on the invoice when the amount is blank or kept from a changed invoice."""
		before = self.get_doc_before_save()
		saved_rows = {row.name: row for row in before.vendor_invoices} if before else {}
		for row in self.vendor_invoices:
			saved = saved_rows.get(row.name)
			is_stale = (
				saved and saved.vendor_invoice != row.vendor_invoice and flt(saved.amount) == flt(row.amount)
			)
			if row.vendor_invoice and (not flt(row.amount) or is_stale):
				frappe.has_permission("Purchase Invoice", "read", row.vendor_invoice, throw=True)
				row.amount = get_unclaimed_amount(row.vendor_invoice, self.company)

	def set_total_vendor_invoices_cost(self):
		self.total_vendor_invoices_cost = 0.0
		for row in self.vendor_invoices:
			self.total_vendor_invoices_cost += flt(row.amount)

	def validate_line_items(self):
		rows = [d for d in self.get("items") if d.docstatus == 0 and d.purchase_receipt_item]
		existing_rows = get_existing_receipt_rows(rows)
		for d in rows:
			if (d.receipt_document_type, d.purchase_receipt_item, d.receipt_document) not in existing_rows:
				frappe.throw(
					_("Row {0}: {2} Item {1} does not exist in {2} {3}").format(
						d.idx,
						frappe.bold(d.purchase_receipt_item),
						d.receipt_document_type,
						frappe.bold(d.receipt_document),
					),
					title=_("Incorrect Reference Document (Purchase Receipt Item)"),
				)

	def check_mandatory(self):
		if not self.get("purchase_receipts"):
			frappe.throw(_("Please enter Receipt Document"))

	def validate_receipt_documents(self):
		receipt_documents = []

		for d in self.get("purchase_receipts"):
			docstatus, company = frappe.get_cached_value(
				d.receipt_document_type, d.receipt_document, ["docstatus", "company"]
			)
			if docstatus != 1:
				msg = _("Row {0}: {1} {2} must be submitted").format(
					d.idx, d.receipt_document_type, frappe.bold(d.receipt_document)
				)
				frappe.throw(msg, title=_("Invalid Document"))

			if company != self.company:
				frappe.throw(
					_(
						"Row {0}: {1} {2} is linked to company {3}. Please select a document belonging to company {4}."
					).format(
						d.idx,
						d.receipt_document_type,
						frappe.bold(d.receipt_document),
						frappe.bold(company),
						frappe.bold(self.company),
					),
					title=_("Incorrect Company"),
					exc=IncorrectCompanyValidationError,
				)

			if d.receipt_document_type == "Purchase Invoice":
				update_stock = frappe.db.get_value(
					d.receipt_document_type, d.receipt_document, "update_stock"
				)
				if not update_stock:
					msg = _("Row {0}: Purchase Invoice {1} has no stock impact.").format(
						d.idx, frappe.bold(d.receipt_document)
					)
					msg += "<br>" + _(
						"Please create Landed Cost Vouchers against Invoices that have 'Update Stock' enabled."
					)
					frappe.throw(msg, title=_("Incorrect Invoice"))

			if d.receipt_document_type == "Stock Entry":
				purpose = frappe.get_cached_value(d.receipt_document_type, d.receipt_document, "purpose")
				if purpose not in ("Manufacture", "Repack"):
					frappe.throw(
						_(
							"Row {0}: Landed Cost Voucher can only be made against a Manufacture or Repack Stock Entry. Stock Entry {1} is a {2}."
						).format(d.idx, frappe.bold(d.receipt_document), _(purpose)),
						title=_("Incorrect Stock Entry"),
					)

			receipt_documents.append(d.receipt_document)

		for item in self.get("items"):
			if not item.receipt_document:
				frappe.throw(_("Item must be added using 'Get Items from Purchase Receipts' button"))

			elif item.receipt_document not in receipt_documents:
				frappe.throw(
					_("Item Row {0}: {1} {2} does not exist in above '{1}' table").format(
						item.idx, item.receipt_document_type, item.receipt_document
					)
				)

			if not item.cost_center:
				frappe.throw(
					_("Row {0}: Cost center is required for an item {1}").format(item.idx, item.item_code)
				)

	def validate_expense_accounts(self):
		self.validate_charge_account_types()
		if not is_perpetual_inventory_enabled(self.company):
			return

		for t in self.taxes:
			company = frappe.get_cached_value("Account", t.expense_account, "company")

			if company != self.company:
				frappe.throw(
					_(
						"Row {0}: Expense Account {1} is linked to company {2}. Please select an account belonging to company {3}."
					).format(
						t.idx,
						frappe.bold(t.expense_account),
						frappe.bold(company),
						frappe.bold(self.company),
					),
					title=_("Incorrect Account"),
					exc=IncorrectCompanyValidationError,
				)

	def validate_charge_account_types(self):
		for row in self.taxes:
			if not row.expense_account:
				continue

			account_type, is_group = frappe.get_cached_value(
				"Account", row.expense_account, ["account_type", "is_group"]
			)
			if account_type in ("Stock", "Receivable", "Payable") or is_group:
				frappe.throw(
					_("Row {0}: Account {1} cannot be used for landed cost charges").format(
						row.idx, frappe.bold(row.expense_account)
					),
					title=_("Incorrect Account"),
				)

	def validate_mandatory_dimensions(self):
		"""Flag missing mandatory dimensions on the charge row that causes them.

		The landed cost charges are posted as part of the *receipt document's* ledger, so
		without this the user sees a GL Entry error raised from the middle of
		`update_landed_cost`, naming an account but not the voucher row responsible.
		"""
		from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
			get_accounting_dimensions,
			get_checks_for_pl_and_bs_accounts,
		)
		from erpnext.accounts.doctype.accounting_dimension_filter.accounting_dimension_filter import (
			get_dimension_filter_map,
		)

		if not is_perpetual_inventory_enabled(self.company):
			return

		company_checks = [
			check
			for check in get_checks_for_pl_and_bs_accounts()
			if check.company == self.company and (check.mandatory_for_pl or check.mandatory_for_bs)
		]
		dimension_filter_map = get_dimension_filter_map()

		if not company_checks and not dimension_filter_map:
			return

		labels = {d.fieldname: d.label for d in get_accounting_dimensions(as_list=False)}
		receipts = {}

		for tax in self.get("taxes"):
			if not tax.expense_account:
				continue

			report_type = frappe.get_cached_value("Account", tax.expense_account, "report_type")

			mandatory = {}
			for check in company_checks:
				is_mandatory = (
					check.mandatory_for_pl if report_type == "Profit and Loss" else check.mandatory_for_bs
				)
				if is_mandatory:
					mandatory[check.fieldname] = check.label

			for (fieldname, account), dimension_filter in dimension_filter_map.items():
				if account == tax.expense_account and dimension_filter.get("is_mandatory"):
					mandatory.setdefault(fieldname, labels.get(fieldname) or frappe.unscrub(fieldname))

			for fieldname, label in mandatory.items():
				if tax.get(fieldname):
					continue

				for item in self.get("items"):
					if self.get_receipt_dimension(receipts, item, fieldname):
						continue

					frappe.throw(
						_(
							"Row {0}: Accounting Dimension {1} is mandatory for account {2}."
							" Set it on this Taxes and Charges row, or on Item Row {3} ({4})."
						).format(
							tax.idx,
							frappe.bold(label),
							frappe.bold(tax.expense_account),
							item.idx,
							frappe.bold(item.item_code),
						),
						title=_("Missing Accounting Dimension"),
					)

	def get_receipt_dimension(self, receipts, item, fieldname):
		"""Resolve a dimension the way the GL composers do, minus the charge row itself.

		Mirrors the composer fallback chain: LCV item row, then the receipt item row, then
		the receipt document. Keep the two in step - if they disagree, this either blocks a
		voucher that would have posted fine or lets one through that still fails downstream.
		"""
		if item.get(fieldname):
			return item.get(fieldname)

		key = (item.receipt_document_type, item.receipt_document)
		if key not in receipts:
			receipts[key] = frappe.get_doc(*key) if item.receipt_document else None

		receipt = receipts[key]
		if not receipt:
			return None

		row_fieldname = "stock_entry_item" if receipt.doctype == "Stock Entry" else "purchase_receipt_item"
		receipt_row_name = item.get(row_fieldname)

		for row in receipt.get("items") or []:
			if row.name == receipt_row_name and row.get(fieldname):
				return row.get(fieldname)

		return receipt.get(fieldname)

	def set_total_taxes_and_charges(self):
		self.total_taxes_and_charges = sum(flt(d.base_amount) for d in self.get("taxes"))

	def set_applicable_charges_on_item(self):
		if self.get("taxes") and self.distribute_charges_based_on != "Distribute Manually":
			items = self.get("items")
			based_on_field = frappe.scrub(self.distribute_charges_based_on)

			total_item_cost = sum(flt(item.get(based_on_field)) for item in items)
			if items:
				total_item_cost = flt(total_item_cost, items[0].precision(based_on_field))

			if not total_item_cost:
				frappe.throw(
					_("Total {0} of all items is zero. Set 'Distribute Charges Based On' to {1}.").format(
						self.distribute_charges_based_on,
						_("Qty") if based_on_field == "amount" else _("Amount"),
					)
				)

			self.distribute_charges(items, based_on_field, total_item_cost)

	def distribute_charges(self, items, based_on_field, total_item_cost):
		precision = items[0].precision("applicable_charges")
		charges_per_unit = flt(self.total_taxes_and_charges) / flt(total_item_cost)
		for item in items:
			item.applicable_charges = flt(flt(item.get(based_on_field)) * charges_per_unit, precision)

		diff = flt(self.total_taxes_and_charges) - sum(flt(item.applicable_charges) for item in items)
		absorb_rounding_difference(
			self.get_rows_following_the_basis_total(),
			flt(diff, precision),
			precision,
			self.total_taxes_and_charges,
		)

	def validate_applicable_charges_for_item(self):
		based_on = self.distribute_charges_based_on.lower()

		if based_on != "distribute manually":
			total = sum(flt(d.get(based_on)) for d in self.get("items"))
		else:
			# consider for proportion while distributing manually
			total = sum(flt(d.get("applicable_charges")) for d in self.get("items"))

		if not total:
			frappe.throw(
				_(
					"Total {0} for all items is zero, maybe you should change 'Distribute Charges Based On'"
				).format(based_on)
			)

		total_applicable_charges = sum(flt(d.applicable_charges) for d in self.get("items"))

		precision = get_field_precision(
			frappe.get_meta("Landed Cost Item").get_field("applicable_charges"),
			currency=frappe.get_cached_value("Company", self.company, "default_currency"),
		)

		diff = flt(self.total_taxes_and_charges) - flt(total_applicable_charges)
		diff = flt(diff, precision)

		if abs(diff) >= (2.0 / (10**precision)):
			frappe.throw(
				_(
					"Total Applicable Charges in Purchase Receipt Items table must be same as Total Taxes and Charges"
				)
			)

		absorb_rounding_difference(
			self.get_rows_following_the_basis_total(), diff, precision, self.total_taxes_and_charges
		)
		self.validate_charges_follow_total_sign()

	def get_charge_sign_basis(self):
		based_on = frappe.scrub(self.distribute_charges_based_on)
		if based_on == "distribute_manually":
			based_on = "amount"

		basis_sign = -1 if sum(flt(row.get(based_on)) for row in self.get("items")) < 0 else 1
		return based_on, basis_sign

	def get_rows_following_the_basis_total(self):
		based_on, basis_sign = self.get_charge_sign_basis()
		return [row for row in self.get("items") if flt(row.get(based_on)) * basis_sign >= 0]

	def validate_charges_follow_total_sign(self):
		total_sign = -1 if flt(self.total_taxes_and_charges) < 0 else 1
		based_on, basis_sign = self.get_charge_sign_basis()
		for row in self.get("items"):
			expected_sign = total_sign * (-1 if flt(row.get(based_on)) * basis_sign < 0 else 1)
			if flt(row.applicable_charges) * expected_sign >= 0:
				continue

			message = (
				_("Row {0}: Applicable Charges for Item {1} cannot be negative")
				if expected_sign > 0
				else _("Row {0}: Applicable Charges for Item {1} cannot be positive")
			)
			frappe.throw(message.format(row.idx, frappe.bold(row.item_code)))

	@frappe.whitelist()
	def get_receipt_document_details(self, receipt_document_type: str, receipt_document: str):
		check_receipt_document_access(receipt_document_type, receipt_document)
		if receipt_document_type in [
			"Purchase Invoice",
			"Purchase Receipt",
			"Subcontracting Receipt",
		]:
			fields = ["supplier", "posting_date"]
			if receipt_document_type == "Subcontracting Receipt":
				fields.append("total as grand_total")
			else:
				fields.append("base_grand_total as grand_total")
		elif receipt_document_type == "Stock Entry":
			fields = ["total_incoming_value as grand_total"]

		return frappe.db.get_value(
			receipt_document_type,
			receipt_document,
			fields,
			as_dict=True,
		)

	def on_submit(self):
		self.validate_applicable_charges_for_item()
		self.update_landed_cost()
		self.update_claimed_landed_cost()
		self.update_project_purchase_cost()

	def on_cancel(self):
		self.update_landed_cost()
		self.update_claimed_landed_cost()
		self.update_project_purchase_cost()

	def update_project_purchase_cost(self):
		if not self.vendor_invoices:
			return
		if frappe.db.get_single_value("Buying Settings", "project_update_frequency") != "Each Transaction":
			return

		invoices = {row.vendor_invoice for row in self.vendor_invoices}
		invoice = frappe.qb.DocType("Purchase Invoice")
		item = frappe.qb.DocType("Purchase Invoice Item")
		projects = (
			frappe.qb.from_(item)
			.join(invoice)
			.on(invoice.name == item.parent)
			.select(Coalesce(NullIf(item.project, ""), invoice.project))
			# A return takes the claim of the invoice it returns, so its project changes too.
			.where(invoice.name.isin(invoices) | invoice.return_against.isin(invoices))
			.distinct()
			.run(pluck=True)
		)
		update_purchase_cost(set(projects) - {None, ""})

	def update_claimed_landed_cost(self):
		for vendor_invoice in {row.vendor_invoice for row in self.vendor_invoices}:
			frappe.db.set_value(
				"Purchase Invoice",
				vendor_invoice,
				"claimed_landed_cost_amount",
				get_claimed_landed_cost(vendor_invoice),
			)

	def validate_vendor_invoice_claims(self):
		claimed_by_invoice = {}
		for row in self.vendor_invoices:
			claimed_by_invoice[row.vendor_invoice] = claimed_by_invoice.get(row.vendor_invoice, 0) + flt(
				row.amount
			)

		for vendor_invoice, amount in claimed_by_invoice.items():
			invoice_total = frappe.db.get_value(
				"Purchase Invoice", vendor_invoice, "base_total", for_update=True
			)
			unclaimed_amount = flt(invoice_total) - flt(
				get_claimed_landed_cost(vendor_invoice, exclude_voucher=self.name, for_update=True)
			)
			if flt(amount, 2) > flt(unclaimed_amount, 2):
				frappe.throw(
					_("Claimed amount {0} for Vendor Invoice {1} exceeds its unclaimed amount {2}").format(
						frappe.bold(amount), frappe.bold(vendor_invoice), frappe.bold(unclaimed_amount)
					)
				)

	def update_landed_cost(self):
		# check if there are {qty} assets created and linked to the receipt documents
		if self.docstatus != 2 and self.get("purchase_receipts"):
			self.validate_asset_qty_and_status()

		for d in self.get("purchase_receipts"):
			doc = frappe.get_doc(d.receipt_document_type, d.receipt_document)

			# set landed cost voucher amount in pr item
			set_landed_cost_voucher_amount(doc)

			if d.receipt_document_type == "Subcontracting Receipt":
				doc.calculate_items_qty_and_amount()
			else:
				# set valuation amount in pr item
				doc.update_valuation_rate(reset_outgoing_rate=False)

			# db_update will update and save landed_cost_voucher_amount and voucher_amount in PR
			for item in doc.get("items"):
				item.db_update()

			if d.receipt_document_type in ["Stock Entry", "Subcontracting Receipt"]:
				continue

			self.update_draft_assets(doc)

			# update latest valuation rate in serial no
			self.update_rate_in_serial_no_for_non_asset_items(doc)

		for d in self.get("purchase_receipts"):
			doc = frappe.get_doc(d.receipt_document_type, d.receipt_document)
			# update stock & gl entries for cancelled state of PR
			doc.docstatus = 2
			doc.update_stock_ledger(allow_negative_stock=True, via_landed_cost_voucher=True)
			doc.make_gl_entries_on_cancel(from_repost=True)

			# update stock & gl entries for submit state of PR
			doc.docstatus = 1
			doc.make_bundle_using_old_serial_batch_fields(via_landed_cost_voucher=True)
			doc.update_stock_ledger(allow_negative_stock=True, via_landed_cost_voucher=True)
			if d.receipt_document_type == "Purchase Receipt":
				doc.make_gl_entries(via_landed_cost_voucher=True)
			else:
				doc.make_gl_entries()
			doc.repost_future_sle_and_gle(via_landed_cost_voucher=True)

	def validate_asset_qty_and_status(self):
		for item in self.get("items"):
			if item.is_fixed_asset:
				receipt_document_type = (
					"purchase_invoice"
					if item.receipt_document_type == "Purchase Invoice"
					else "purchase_receipt"
				)
				docs = frappe.db.get_all(
					"Asset",
					filters={
						receipt_document_type: item.receipt_document,
						"item_code": item.item_code,
						"docstatus": ["!=", 2],
					},
					fields=["name", "docstatus", "asset_quantity"],
				)

				total_asset_qty = sum((cint(d.asset_quantity)) for d in docs)

				if not docs or total_asset_qty < item.qty:
					frappe.throw(
						_(
							"For item <b>{0}</b>, only <b>{1}</b> assets have been created or linked to <b>{2}</b>. "
							"Please create or link <b>{3}</b> more assets with the respective document."
						).format(
							item.item_code, total_asset_qty, item.receipt_document, item.qty - total_asset_qty
						)
					)
				if docs:
					for d in docs:
						if d.docstatus == 1:
							frappe.throw(
								_(
									"{0} <b>{1}</b> has submitted Assets. Remove Item <b>{2}</b> from table to continue."
								).format(item.receipt_document_type, item.receipt_document, item.item_code)
							)

	def update_draft_assets(self, receipt_document):
		voucher_rows = {row.purchase_receipt_item for row in self.get("items")}
		for item in receipt_document.get("items"):
			if item.is_fixed_asset and item.name in voucher_rows:
				update_draft_asset_amounts(receipt_document, item)

	def update_rate_in_serial_no_for_non_asset_items(self, receipt_document):
		for item in receipt_document.get("items"):
			if not item.is_fixed_asset and item.serial_no:
				serial_nos = SerialBatchIdentity("Serial No").resolve(
					item.item_code, get_serial_nos(item.serial_no), ignore_permissions=True
				)
				if serial_nos:
					serial_no = frappe.qb.DocType("Serial No")
					(
						frappe.qb.update(serial_no)
						.set(serial_no.purchase_rate, item.valuation_rate)
						.where(serial_no.name.isin(serial_nos))
					).run()

	@frappe.whitelist()
	def get_vendor_invoice_amount(self, vendor_invoice: str):
		frappe.has_permission("Purchase Invoice", "read", vendor_invoice, throw=True)
		return {"amount": get_unclaimed_amount(vendor_invoice, self.company)}


def get_existing_receipt_rows(rows) -> set:
	"""(receipt doctype, item row, receipt) of the receipt rows in `rows` that exist."""
	existing_rows = set()
	for doctype in {d.receipt_document_type for d in rows}:
		names = [d.purchase_receipt_item for d in rows if d.receipt_document_type == doctype]
		found = frappe.get_all(
			doctype + " Item", filters={"name": ("in", names)}, fields=["name", "parent"], as_list=True
		)
		existing_rows.update((doctype, name, parent) for name, parent in found)

	return existing_rows


def check_receipt_document_access(receipt_document_type, receipt_document):
	if receipt_document_type not in RECEIPT_DOCUMENT_TYPES:
		frappe.throw(_("Receipt Document Type {0} is not supported").format(receipt_document_type))

	frappe.has_permission(receipt_document_type, "select", receipt_document, throw=True)


def get_pr_items(purchase_receipt):
	item = frappe.qb.DocType("Item")

	if purchase_receipt.receipt_document_type == "Stock Entry":
		pr_item = frappe.qb.DocType("Stock Entry Detail")
	else:
		pr_item = frappe.qb.DocType(purchase_receipt.receipt_document_type + " Item")

	query = (
		frappe.qb.from_(pr_item)
		.inner_join(item)
		.on(item.name == pr_item.item_code)
		.select(
			pr_item.item_code,
			pr_item.description,
			pr_item.qty,
			pr_item.name,
			pr_item.cost_center,
			ConstantColumn(purchase_receipt.receipt_document_type).as_("receipt_document_type"),
			ConstantColumn(purchase_receipt.receipt_document).as_("receipt_document"),
		)
		.where(
			(pr_item.parent == purchase_receipt.receipt_document)
			& ((item.is_stock_item == 1) | (item.is_fixed_asset == 1))
		)
		.orderby(pr_item.idx)
	)

	if purchase_receipt.receipt_document_type == "Subcontracting Receipt":
		query = query.select(
			pr_item.rate.as_("base_rate"),
			pr_item.amount.as_("base_amount"),
		)

		# secondary items take their share of the cost from the finished good
		query = query.where(IfNull(pr_item.secondary_item_type, "") == "")
		query = query.where(IfNull(pr_item.valuation_type, "") == "")

	elif purchase_receipt.receipt_document_type == "Stock Entry":
		query = query.select(
			pr_item.basic_rate.as_("base_rate"),
			pr_item.basic_amount.as_("base_amount"),
		)

		query = query.where(pr_item.is_finished_item == 1)
	else:
		query = query.select(
			pr_item.base_net_rate.as_("base_rate"),
			pr_item.base_net_amount.as_("base_amount"),
			pr_item.is_fixed_asset,
		)

	return query.run(as_dict=True)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_vendor_invoices(
	doctype: str, txt: str | None, searchfield: Any, start: int, page_len: int, filters: dict
):
	if not frappe.has_permission("Purchase Invoice", "read"):
		return []

	if txt and txt.lower().startswith(("select", "delete", "update")):
		frappe.throw(_("Invalid search query"), title=_("Invalid Query"))

	query = get_vendor_invoice_query(filters)
	for condition in get_match_conditions_qb("Purchase Invoice"):
		query = query.where(condition)

	if txt:
		query = query.where(frappe.qb.DocType(doctype).name.like(f"%{txt}%"))

	if start:
		query = query.limit(page_len).offset(start)

	return query.run(as_list=True)


def absorb_rounding_difference(items, diff, precision, total):
	sign = -1 if flt(total) < 0 else 1
	for item in reversed(items):
		if not diff:
			break

		share = flt(item.applicable_charges) * sign
		adjustment = diff if diff * sign > 0 else sign * max(diff * sign, -share)
		item.applicable_charges = flt(flt(item.applicable_charges) + adjustment, precision)
		diff = flt(diff - adjustment, precision)


def get_claimed_landed_cost(vendor_invoice, exclude_voucher=None, for_update=False):
	vendor_invoice_row = frappe.qb.DocType("Landed Cost Vendor Invoice")
	query = (
		frappe.qb.from_(vendor_invoice_row)
		.select(vendor_invoice_row.amount)
		.where((vendor_invoice_row.vendor_invoice == vendor_invoice) & (vendor_invoice_row.docstatus == 1))
	)
	if exclude_voucher:
		query = query.where(vendor_invoice_row.parent != exclude_voucher)

	if for_update:
		query = query.for_update()

	return sum(flt(amount) for amount in query.run(pluck=True))


def get_unclaimed_amount(vendor_invoice, company):
	result = get_vendor_invoice_query({"name": vendor_invoice, "company": company}).run(as_dict=True)
	return result[0].unclaimed_amount if result else 0.0


def get_vendor_invoice_query(filters):
	doctype = frappe.qb.DocType("Purchase Invoice")
	child_doctype = frappe.qb.DocType("Purchase Invoice Item")
	item = frappe.qb.DocType("Item")

	query = (
		frappe.qb.from_(doctype)
		.inner_join(child_doctype)
		.on(child_doctype.parent == doctype.name)
		.inner_join(item)
		.on(item.name == child_doctype.item_code)
		.select(
			doctype.name,
			(doctype.base_total - doctype.claimed_landed_cost_amount).as_("unclaimed_amount"),
		)
		.where(
			(doctype.docstatus == 1)
			& (doctype.is_subcontracted == 0)
			& (doctype.is_return == 0)
			& (doctype.update_stock == 0)
			& (doctype.company == filters.get("company"))
			& (item.is_stock_item == 0)
			# WHERE not HAVING: no GROUP BY here, and Postgres rejects HAVING on a SELECT alias
			& ((doctype.base_total - doctype.claimed_landed_cost_amount) > 0)
		)
	)

	if filters.get("name"):
		query = query.where(doctype.name == filters.get("name"))

	return query


def set_landed_cost_voucher_amount(doc):
	"""Set landed_cost_voucher_amount on the receipt document's items from submitted LCVs."""
	landed_costs = get_landed_cost_by_receipt_row(doc)
	for d in doc.get("items"):
		amount, cost_center = landed_costs.get(d.name, (0.0, None))
		d.landed_cost_voucher_amount = amount
		if not d.cost_center and cost_center:
			d.db_set("cost_center", cost_center)


def get_landed_cost_by_receipt_row(doc):
	lcv_item = frappe.qb.DocType("Landed Cost Item")
	receipt_row = (
		lcv_item.stock_entry_item if doc.doctype == "Stock Entry" else lcv_item.purchase_receipt_item
	)

	rows = (
		frappe.qb.from_(lcv_item)
		.select(receipt_row, Sum(lcv_item.applicable_charges), Max(lcv_item.cost_center))
		.where((lcv_item.docstatus == 1) & (lcv_item.receipt_document == doc.name))
		.groupby(receipt_row)
	).run(as_list=True)

	return {row: (amount, cost_center) for row, amount, cost_center in rows}


def has_landed_cost_amount(doc):
	for row in doc.items:
		if row.get("landed_cost_voucher_amount"):
			return True

	return False


def get_lcv_dimension_fields():
	"""Every field whose value should travel from an LCV row onto the landed cost GL entry.

	`get_accounting_dimensions()` covers custom dimensions only, so cost center and project
	are prepended explicitly.
	"""
	from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
		get_accounting_dimensions,
	)

	return ["cost_center", "project", *get_accounting_dimensions()]


def get_row_dimensions(tax_row, lcv_item, dimension_fields):
	"""Resolve the dimensions of a landed cost charge: tax row first, then the LCV item row.

	Blanks are left blank on purpose - the GL composers fall back to the receipt item and
	then the receipt document from there.
	"""
	return frappe._dict(
		{field: (tax_row.get(field) or lcv_item.get(field) or None) for field in dimension_fields}
	)


def update_draft_asset_amounts(receipt_document, item):
	link_field = frappe.scrub(receipt_document.doctype)
	assets = frappe.get_all(
		"Asset",
		filters={
			link_field: receipt_document.name,
			"item_code": item.item_code,
			f"{link_field}_item": ("in", [item.name, ""]),
			"docstatus": 0,
		},
		fields=["name", "asset_quantity"],
	)
	unit_amount = flt(item.valuation_rate) * flt(item.conversion_factor or 1)
	amounts = get_asset_purchase_amounts(unit_amount, [asset.asset_quantity for asset in assets])
	for asset, amount in zip(assets, amounts, strict=True):
		frappe.db.set_value("Asset", asset.name, {"net_purchase_amount": amount, "purchase_amount": amount})


def get_custom_dimension_overrides(entry):
	"""Custom dimension overrides for a landed cost GL entry.

	Cost center and project are excluded because the composers pass them as explicit
	arguments. Only truthy values are returned: `get_gl_dict` applies `args` last, so a
	`None` here would wipe out the receipt item fallback instead of deferring to it.
	"""
	return {
		dimension: value
		for dimension, value in (entry.dimensions or {}).items()
		if value and dimension not in ("cost_center", "project")
	}


def get_item_account_wise_lcv_entries(doc):
	"""Landed cost charges for a receipt document, consumed by the GL composers.

	Returns `{(item_code, receipt_row_name): [entry, ...]}` where each entry is a
	`frappe._dict(expense_account, amount, base_amount, dimensions)`.

	Charges are grouped by *(expense account, dimension values)* rather than by expense
	account alone, so two tax rows - whether in one voucher or across vouchers - that post
	to the same account with different dimensions stay separate GL entries instead of
	silently collapsing into the first row's dimensions.
	"""
	if not has_landed_cost_amount(doc):
		return

	landed_cost_vouchers = frappe.get_all(
		"Landed Cost Purchase Receipt",
		fields=["parent"],
		filters={"receipt_document": doc.name, "docstatus": 1},
	)

	if not landed_cost_vouchers:
		return

	item_account_wise_cost = {}
	dimension_fields = get_lcv_dimension_fields()

	row_fieldname = "purchase_receipt_item"
	if doc.doctype == "Stock Entry":
		row_fieldname = "stock_entry_item"

	for lcv in landed_cost_vouchers:
		landed_cost_voucher_doc = frappe.get_doc("Landed Cost Voucher", lcv.parent)

		based_on_field = "applicable_charges"
		# Use amount field for total item cost for manually cost distributed LCVs
		if landed_cost_voucher_doc.distribute_charges_based_on != "Distribute Manually":
			based_on_field = frappe.scrub(landed_cost_voucher_doc.distribute_charges_based_on)

		total_item_cost = 0

		if based_on_field:
			for item in landed_cost_voucher_doc.items:
				total_item_cost += item.get(based_on_field)

		for item in landed_cost_voucher_doc.items:
			if item.receipt_document == doc.name:
				charges = item_account_wise_cost.setdefault((item.item_code, item.get(row_fieldname)), {})

				for account in landed_cost_voucher_doc.taxes:
					exchange_rate = account.exchange_rate or 1
					dimensions = get_row_dimensions(account, item, dimension_fields)
					group_key = (
						account.expense_account,
						tuple(dimensions.get(field) for field in dimension_fields),
					)

					item_row = charges.get(group_key)
					if item_row is None:
						item_row = charges[group_key] = frappe._dict(
							expense_account=account.expense_account,
							amount=0.0,
							base_amount=0.0,
							dimensions=dimensions,
						)

					if total_item_cost > 0:
						item_row.amount += account.amount * item.get(based_on_field) / total_item_cost

						item_row.base_amount += (
							account.base_amount * item.get(based_on_field) / total_item_cost
						)
					else:
						# Pre-existing behaviour: this adds the item's full applicable charges once
						# per tax row. Unreachable for submitted vouchers, since
						# validate_applicable_charges_for_item rejects a zero total.
						item_row.amount += item.applicable_charges / exchange_rate
						item_row.base_amount += item.applicable_charges

	return {key: list(charges.values()) for key, charges in item_account_wise_cost.items()}


def get_returned_lcv_entries(doc) -> dict:
	"""Landed cost charges a purchase return sends back, shaped like `get_item_account_wise_lcv_entries`.

	Each return row gets the charges its original row carried, scaled by the stock qty it moved
	out of its accepted warehouse, so they are negative. The returned stock leaves at a rate that
	includes them. Empty when the return has landed cost of its own.
	"""
	from erpnext.controllers.sales_and_purchase_return import get_return_against_item_fields

	if not (doc.is_return and doc.return_against) or has_landed_cost_amount(doc):
		return {}

	original = frappe.get_doc(doc.doctype, doc.return_against)
	original_entries = get_item_account_wise_lcv_entries(original)
	if not original_entries:
		return {}

	original_rows = {row.name: row for row in original.items}
	row_field = get_return_against_item_fields(doc.doctype)
	returned_qty = get_returned_stock_qty(doc)
	returned_entries = {}
	for item in doc.items:
		row = original_rows.get(item.get(row_field))
		entries = row and original_entries.get((row.item_code, row.name))
		valued_qty = row and original.get_valued_stock_qty(row)
		# stock returned from the rejected warehouse carried no landed cost
		if not (entries and valued_qty) or item.get("return_qty_from_rejected_warehouse"):
			continue

		# an asset row posts no stock
		qty = doc.get_valued_stock_qty(item) if item.is_fixed_asset else returned_qty.get(item.name)
		returned_share = flt(qty) / valued_qty
		precision = item.precision("base_net_amount")
		returned_entries[(item.item_code, item.name)] = [
			frappe._dict(
				entry,
				amount=flt(entry.amount * returned_share, precision),
				base_amount=flt(entry.base_amount * returned_share, precision),
			)
			for entry in entries
		]

	return returned_entries


def get_returned_stock_qty(doc) -> dict:
	"""Stock qty each return row moved out of its accepted warehouse, whose entry takes the landed cost."""
	accepted_warehouses = {(item.name, item.warehouse) for item in doc.items}

	returned_qty = {}
	for entry in frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_type": doc.doctype, "voucher_no": doc.name, "is_cancelled": 0},
		fields=["voucher_detail_no", "warehouse", "actual_qty"],
	):
		if (entry.voucher_detail_no, entry.warehouse) in accepted_warehouses:
			returned_qty[entry.voucher_detail_no] = (
				returned_qty.get(entry.voucher_detail_no, 0) + entry.actual_qty
			)

	return returned_qty


def get_row_landed_cost(lcv_entries: dict, item) -> float:
	"""Total landed cost the entries put on this row, in company currency."""
	return sum(flt(entry.base_amount) for entry in lcv_entries.get((item.item_code, item.name), []))
