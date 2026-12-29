# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.meta import get_field_precision
from frappe.query_builder.custom import ConstantColumn
from frappe.utils import cint, flt

import erpnext
from erpnext import is_perpetual_inventory_enabled
from erpnext.controllers.buying_controller import get_asset_purchase_amounts
from erpnext.controllers.taxes_and_totals import init_landed_taxes_and_totals
from erpnext.projects.doctype.project.project import update_purchase_cost
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos


class IncorrectCompanyValidationError(frappe.ValidationError):
	pass


RECEIPT_DOCUMENT_TYPES = ("Purchase Invoice", "Purchase Receipt")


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

		amended_from: DF.Link | None
		company: DF.Link
		distribute_charges_based_on: DF.Literal["Qty", "Amount", "Distribute Manually"]
		items: DF.Table[LandedCostItem]
		naming_series: DF.Literal["MAT-LCV-.YYYY.-"]
		posting_date: DF.Date
		purchase_receipts: DF.Table[LandedCostPurchaseReceipt]
		taxes: DF.Table[LandedCostTaxesandCharges]
		total_taxes_and_charges: DF.Currency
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
					item.purchase_receipt_item = d.name
					item.is_fixed_asset = d.is_fixed_asset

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

	def validate_line_items(self):
		for d in self.get("items"):
			if (
				d.docstatus == 0
				and d.purchase_receipt_item
				and not frappe.db.exists(
					d.receipt_document_type + " Item",
					{"name": d.purchase_receipt_item, "parent": d.receipt_document},
				)
			):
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
				msg = f"Row {d.idx}: {d.receipt_document_type} {frappe.bold(d.receipt_document)} must be submitted"
				frappe.throw(_(msg), title=_("Invalid Document"))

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
		if self.distribute_charges_based_on == "Distribute Manually" and len(self.taxes) > 1:
			frappe.throw(
				_(
					"Please keep one Applicable Charges, when 'Distribute Charges Based On' is 'Distribute Manually'. For more charges, please create another Landed Cost Voucher."
				)
			)

		based_on = self.distribute_charges_based_on.lower()

		if based_on != "distribute manually":
			total = sum(flt(d.get(based_on)) for d in self.get("items"))
		else:
			# consider for proportion while distributing manually
			total = sum(flt(d.get("applicable_charges")) for d in self.get("items"))

		if not total:
			frappe.throw(
				_(
					"Total {0} for all items is zero, may be you should change 'Distribute Charges Based On'"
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

	def on_submit(self):
		self.validate_applicable_charges_for_item()
		self.update_landed_cost()
		self.update_project_purchase_cost()

	def on_cancel(self):
		self.update_landed_cost()
		self.update_project_purchase_cost()

	def update_project_purchase_cost(self):
		if frappe.db.get_single_value("Buying Settings", "project_update_frequency") != "Each Transaction":
			return

		projects = set()
		for receipt_type in {item.receipt_document_type for item in self.get("items")}:
			receipt_items = [
				item.purchase_receipt_item
				for item in self.get("items")
				if item.receipt_document_type == receipt_type
			]
			projects.update(
				frappe.get_all(
					f"{receipt_type} Item", filters={"name": ("in", receipt_items)}, pluck="project"
				)
			)
		update_purchase_cost(projects - {None, ""})

	def update_landed_cost(self):
		for d in self.get("purchase_receipts"):
			doc = frappe.get_doc(d.receipt_document_type, d.receipt_document)
			# check if there are {qty} assets created and linked to this receipt document
			if self.docstatus != 2:
				self.validate_asset_qty_and_status(d.receipt_document_type, doc)

			# set landed cost voucher amount in pr item
			doc.set_landed_cost_voucher_amount()

			# set valuation amount in pr item
			doc.update_valuation_rate(reset_outgoing_rate=False)

			# db_update will update and save landed_cost_voucher_amount and voucher_amount in PR
			for item in doc.get("items"):
				item.db_update()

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

	def validate_asset_qty_and_status(self, receipt_document_type, receipt_document):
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
							"For item <b>{0}</b>, only <b>{1}</b> asset have been created or linked to <b>{2}</b>. "
							"Please create or link <b>{3}</b> more asset with the respective document."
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
				serial_nos = get_serial_nos(item.serial_no)
				if serial_nos:
					frappe.db.sql(
						"update `tabSerial No` set purchase_rate=%s where name in ({})".format(
							", ".join(["%s"] * len(serial_nos))
						),
						tuple([item.valuation_rate, *serial_nos]),
					)


def check_receipt_document_access(receipt_document_type, receipt_document):
	if receipt_document_type not in RECEIPT_DOCUMENT_TYPES:
		frappe.throw(_("Receipt Document Type {0} is not supported").format(receipt_document_type))

	frappe.has_permission(receipt_document_type, "select", receipt_document, throw=True)


def get_pr_items(purchase_receipt):
	item = frappe.qb.DocType("Item")
	pr_item = frappe.qb.DocType(purchase_receipt.receipt_document_type + " Item")
	return (
		frappe.qb.from_(pr_item)
		.inner_join(item)
		.on(item.name == pr_item.item_code)
		.select(
			pr_item.item_code,
			pr_item.description,
			pr_item.qty,
			pr_item.base_net_rate.as_("base_rate"),
			pr_item.base_net_amount.as_("base_amount"),
			pr_item.name,
			pr_item.cost_center,
			pr_item.is_fixed_asset,
			ConstantColumn(purchase_receipt.receipt_document_type).as_("receipt_document_type"),
			ConstantColumn(purchase_receipt.receipt_document).as_("receipt_document"),
		)
		.where(
			(pr_item.parent == purchase_receipt.receipt_document)
			& ((item.is_stock_item == 1) | (item.is_fixed_asset == 1))
		)
		.orderby(pr_item.idx)
		.run(as_dict=True)
	)


def absorb_rounding_difference(items, diff, precision, total):
	sign = -1 if flt(total) < 0 else 1
	for item in reversed(items):
		if not diff:
			break

		share = flt(item.applicable_charges) * sign
		adjustment = diff if diff * sign > 0 else sign * max(diff * sign, -share)
		item.applicable_charges = flt(flt(item.applicable_charges) + adjustment, precision)
		diff = flt(diff - adjustment, precision)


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
		frappe.db.set_value("Asset", asset.name, {"gross_purchase_amount": amount, "purchase_amount": amount})
