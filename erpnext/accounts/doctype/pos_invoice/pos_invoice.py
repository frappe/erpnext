# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors and contributors
# For license information, please see license.txt


from collections import defaultdict

import frappe
from frappe import _, bold
from frappe.model.document import Document
from frappe.model.mapper import map_child_doc, map_doc
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import cint, cstr, escape_html, flt, get_link_to_form, getdate, nowdate
from frappe.utils.nestedset import get_descendants_of

from erpnext import _refuse
from erpnext.accounts.default_accounts import CASH, get_default_account
from erpnext.accounts.doctype.loyalty_program.loyalty_program import validate_loyalty_points
from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request
from erpnext.accounts.doctype.pos_invoice_merge_log.pos_invoice_merge_log import get_reversed_rows
from erpnext.accounts.doctype.pricing_rule.utils import validate_coupon_code
from erpnext.accounts.doctype.sales_invoice.sales_invoice import (
	SalesInvoice,
	get_mode_of_payment_info,
	update_multi_mode_option,
)
from erpnext.accounts.doctype.sales_invoice.services.loyalty import LoyaltyService
from erpnext.accounts.doctype.sales_invoice.services.pos import POSService
from erpnext.accounts.doctype.sales_invoice.services.status import get_discounting_status
from erpnext.accounts.party import get_due_date, get_party_account
from erpnext.controllers.queries import item_query as _item_query
from erpnext.selling.doctype.product_bundle.product_bundle import get_active_product_bundle
from erpnext.stock.serial_batch_bundle import get_serial_batch_list_from_item
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.stock_ledger import is_negative_stock_allowed
from erpnext.stock.utils import get_bin_qty_map
from erpnext.utilities import payment_app_import_guard


class ProductBundleStockValidationError(frappe.ValidationError):
	pass


class POSInvoice(SalesInvoice):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.item_wise_tax_detail.item_wise_tax_detail import ItemWiseTaxDetail
		from erpnext.accounts.doctype.payment_schedule.payment_schedule import PaymentSchedule
		from erpnext.accounts.doctype.pos_invoice_item.pos_invoice_item import POSInvoiceItem
		from erpnext.accounts.doctype.pricing_rule_detail.pricing_rule_detail import PricingRuleDetail
		from erpnext.accounts.doctype.sales_invoice_advance.sales_invoice_advance import SalesInvoiceAdvance
		from erpnext.accounts.doctype.sales_invoice_payment.sales_invoice_payment import SalesInvoicePayment
		from erpnext.accounts.doctype.sales_invoice_timesheet.sales_invoice_timesheet import (
			SalesInvoiceTimesheet,
		)
		from erpnext.accounts.doctype.sales_taxes_and_charges.sales_taxes_and_charges import (
			SalesTaxesandCharges,
		)
		from erpnext.selling.doctype.sales_team.sales_team import SalesTeam
		from erpnext.stock.doctype.packed_item.packed_item import PackedItem

		account_for_change_amount: DF.Link | None
		additional_discount_percentage: DF.Float
		address_display: DF.TextEditor | None
		advances: DF.Table[SalesInvoiceAdvance]
		against_income_account: DF.SmallText | None
		allocate_advances_automatically: DF.Check
		amended_from: DF.Link | None
		amount_eligible_for_commission: DF.Currency
		apply_discount_on: DF.Literal["", "Grand Total", "Net Total"]
		auto_repeat: DF.Link | None
		base_change_adjustment: DF.Currency
		base_change_amount: DF.Currency
		base_discount_amount: DF.Currency
		base_grand_total: DF.Currency
		base_in_words: DF.Data | None
		base_net_total: DF.Currency
		base_paid_amount: DF.Currency
		base_rounded_total: DF.Currency
		base_rounding_adjustment: DF.Currency
		base_total: DF.Currency
		base_total_taxes_and_charges: DF.Currency
		base_write_off_amount: DF.Currency
		cash_bank_account: DF.Link | None
		change_adjustment: DF.Currency
		change_adjustment_account: DF.Link | None
		change_amount: DF.Currency
		commission_rate: DF.Float
		company: DF.Link
		company_address: DF.Link | None
		company_address_display: DF.TextEditor | None
		company_contact_person: DF.Link | None
		consolidated_invoice: DF.Link | None
		contact_display: DF.SmallText | None
		contact_email: DF.Data | None
		contact_mobile: DF.Data | None
		contact_person: DF.Link | None
		conversion_rate: DF.Float
		cost_center: DF.Link | None
		coupon_code: DF.Link | None
		currency: DF.Link
		customer: DF.Link | None
		customer_address: DF.Link | None
		customer_group: DF.Link | None
		customer_name: DF.Data | None
		debit_to: DF.Link
		discount_amount: DF.Currency
		due_date: DF.Date | None
		from_date: DF.Date | None
		grand_total: DF.Currency
		group_same_items: DF.Check
		ignore_pricing_rule: DF.Check
		in_words: DF.Data | None
		inter_company_invoice_reference: DF.Link | None
		is_discounted: DF.Check
		is_opening: DF.Literal["No", "Yes"]
		is_pos: DF.Check
		is_return: DF.Check
		item_wise_tax_details: DF.Table[ItemWiseTaxDetail]
		items: DF.Table[POSInvoiceItem]
		language: DF.Data | None
		letter_head: DF.Link | None
		loyalty_amount: DF.Currency
		loyalty_points: DF.Int
		loyalty_program: DF.Link | None
		loyalty_redemption_account: DF.Link | None
		loyalty_redemption_cost_center: DF.Link | None
		naming_series: DF.Literal["ACC-PSINV-.YYYY.-"]
		net_total: DF.Currency
		other_charges_calculation: DF.TextEditor | None
		outstanding_amount: DF.Currency
		packed_items: DF.Table[PackedItem]
		paid_amount: DF.Currency
		party_account_currency: DF.Link | None
		payment_schedule: DF.Table[PaymentSchedule]
		payment_terms_template: DF.Link | None
		payments: DF.Table[SalesInvoicePayment]
		plc_conversion_rate: DF.Float
		po_date: DF.Date | None
		po_no: DF.Data | None
		pos_profile: DF.Link | None
		posting_date: DF.Date
		posting_time: DF.Time | None
		price_list_currency: DF.Link
		pricing_rules: DF.Table[PricingRuleDetail]
		project: DF.Link | None
		redeem_loyalty_points: DF.Check
		remarks: DF.SmallText | None
		return_against: DF.Link | None
		rounded_total: DF.Currency
		rounding_adjustment: DF.Currency
		sales_partner: DF.Link | None
		sales_team: DF.Table[SalesTeam]
		scan_barcode: DF.Data | None
		select_print_heading: DF.Link | None
		selling_price_list: DF.Link
		set_posting_time: DF.Check
		set_warehouse: DF.Link | None
		shipping_address: DF.TextEditor | None
		shipping_address_name: DF.Link | None
		shipping_rule: DF.Link | None
		status: DF.Literal[
			"",
			"Draft",
			"Return",
			"Credit Note Issued",
			"Consolidated",
			"Submitted",
			"Paid",
			"Partly Paid",
			"Unpaid",
			"Partly Paid and Discounted",
			"Unpaid and Discounted",
			"Overdue and Discounted",
			"Overdue",
			"Cancelled",
		]
		tax_category: DF.Link | None
		tax_id: DF.Data | None
		taxes: DF.Table[SalesTaxesandCharges]
		taxes_and_charges: DF.Link | None
		tc_name: DF.Link | None
		terms: DF.TextEditor | None
		territory: DF.Link | None
		timesheets: DF.Table[SalesInvoiceTimesheet]
		title: DF.Data | None
		to_date: DF.Date | None
		total: DF.Currency
		total_advance: DF.Currency
		total_billing_amount: DF.Currency
		total_commission: DF.Currency
		total_net_weight: DF.Float
		total_qty: DF.Float
		total_taxes_and_charges: DF.Currency
		update_billed_amount_in_delivery_note: DF.Check
		update_billed_amount_in_sales_order: DF.Check
		update_stock: DF.Check
		utm_campaign: DF.Link | None
		utm_medium: DF.Link | None
		utm_source: DF.Link | None
		write_off_account: DF.Link | None
		write_off_amount: DF.Currency
		write_off_cost_center: DF.Link | None
		write_off_outstanding_amount_automatically: DF.Check
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)

	def validate(self):
		if not self.customer:
			frappe.throw(_("Please select Customer first"))

		if not cint(self.is_pos):
			frappe.throw(
				_("POS Invoice should have the field {0} checked.").format(frappe.bold(_("Include Payment")))
			)

		# run on validate method of selling controller
		super(SalesInvoice, self).validate()
		self.validate_auto_set_posting_time()
		self.validate_pos_opening_entry()
		self.validate_is_pos_using_sales_invoice()
		self.validate_mode_of_payment()
		self.validate_uom_is_integer("stock_uom", "stock_qty")
		self.validate_uom_is_integer("uom", "qty")
		self.validate_debit_to_acc()
		self.validate_write_off_account()
		self.validate_loyalty_transaction()
		self.set_paid_amount()
		self.validate_change_amount()
		self.validate_change_adjustment()
		self.validate_change_account()
		self.validate_item_cost_centers()
		self.validate_warehouse()
		self.validate_sales_order_links()
		self.validate_dropship_item()
		self.validate_serialised_or_batched_item()
		self.validate_stock_availablility()
		self.validate_return_items_qty()
		self.set_status()
		self.validate_pos()
		self.validate_payment_amount()
		self.validate_company_with_pos_company()
		self.validate_full_payment()
		self.update_packing_list()
		if self.coupon_code and self.counts_coupon_use():
			validate_coupon_code(self.coupon_code, self.customer)

	def validate_sales_order_links(self):
		"""The consolidated Sales Invoice delivers and bills the linked order rows, so check the sale
		against them now instead of failing at POS closing."""
		if not any(d.so_detail for d in self.items):
			return

		self.validate_sales_order_rows()
		self.validate_sales_order_not_subcontracted()
		self.check_prev_docstatus()
		self.check_sales_order_on_hold_or_close("sales_order")
		self.validate_with_previous_doc()
		if cint(self.update_stock):
			self.validate_against_stock_reservation_entries()
		if self.docstatus == 1 and not self.is_return:
			self.validate_sales_order_limits()

	def validate_sales_order_rows(self):
		rows = [d for d in self.items if d.so_detail]
		order_rows = {
			d.name: d
			for d in frappe.get_all(
				"Sales Order Item",
				filters={"name": ["in", list({d.so_detail for d in rows})]},
				fields=["name", "parent", "closed"],
			)
		}
		for d in rows:
			order_row = order_rows.get(d.so_detail)
			if not order_row or order_row.parent != d.sales_order:
				frappe.throw(
					_("Row #{0}: Sales Order Item {1} does not belong to Sales Order {2}.").format(
						d.idx, bold(d.so_detail), bold(d.sales_order)
					),
					title=_("Invalid Sales Order Reference"),
				)
			# returns are allowed against a closed row, as on the Sales Invoice
			if order_row.closed and self.docstatus == 1 and not self.is_return:
				frappe.throw(
					_("Row #{0}: Item {1} is closed in Sales Order {2}.").format(
						d.idx, bold(d.item_code), bold(d.sales_order)
					),
					title=_("Closed Sales Order Item"),
				)

	def validate_sales_order_not_subcontracted(self):
		"""A subcontracted order makes the consolidated invoice refuse every unlinked row in the batch."""
		sales_orders = list({d.sales_order for d in self.items if d.so_detail})
		if not self.is_return and frappe.db.exists(
			"Sales Order", {"name": ["in", sales_orders], "is_subcontracted": 1}
		):
			frappe.throw(_("A POS Invoice cannot be linked to a subcontracted Sales Order."))

	def validate_sales_order_limits(self):
		so_details = list({d.so_detail for d in self.items if d.so_detail})
		order_rows = frappe.get_all(
			"Sales Order Item",
			filters={"name": ["in", so_details]},
			fields=["name", "item_code", "qty", "delivered_qty", "amount", "billed_amt"],
		)
		pending = self.get_unconsolidated_sales_order_totals(so_details)

		for row in self.items:
			if row.so_detail:
				pending[row.so_detail].qty += flt(row.qty)
				pending[row.so_detail].amount += flt(row.net_amount)

		self.item_allowance, self.global_qty_allowance, self.global_amount_allowance = {}, None, None
		for order_row in order_rows:
			totals = pending[order_row.name]
			item = frappe._dict(order_row)
			# the merge applies one update stock flag to all rows, so check delivery either way
			if flt(order_row.qty):
				item.delivered_qty = flt(order_row.delivered_qty) + totals.qty
				item.target_ref_field = "qty"
				self.check_overflow_with_allowance(
					item,
					{
						"target_dt": "Sales Order Item",
						"target_field": "delivered_qty",
						"target_ref_field": "qty",
						"overflow_type": "delivery",
					},
				)
			if flt(order_row.amount):
				item.billed_amt = flt(order_row.billed_amt) + totals.amount
				item.target_ref_field = "amount"
				self.check_overflow_with_allowance(
					item,
					{
						"target_dt": "Sales Order Item",
						"target_field": "billed_amt",
						"target_ref_field": "amount",
						"overflow_type": "billing",
					},
				)

	def get_unconsolidated_sales_order_totals(self, so_details):
		"""Qty and amount of other submitted POS sales not yet consolidated into the order rows.
		Pending returns are left out: they free the order row only once their closing posts them."""
		pos_inv = frappe.qb.DocType("POS Invoice")
		pos_item = frappe.qb.DocType("POS Invoice Item")
		rows = (
			frappe.qb.from_(pos_item)
			.join(pos_inv)
			.on(pos_inv.name == pos_item.parent)
			.select(pos_item.so_detail, pos_item.qty, pos_item.net_amount)
			.where(
				(pos_item.so_detail.isin(so_details))
				& (pos_inv.docstatus == 1)
				& (pos_inv.is_return == 0)
				& (IfNull(pos_inv.consolidated_invoice, "") == "")
				& (pos_inv.name != self.name)
			)
		).run(as_dict=True)

		totals = defaultdict(lambda: frappe._dict(qty=0.0, amount=0.0))
		for row in rows:
			totals[row.so_detail].qty += flt(row.qty)
			totals[row.so_detail].amount += flt(row.net_amount)

		return totals

	def before_submit(self):
		POSService(self).validate_mandatory_pos_fields()
		self.set_outstanding_amount()

	def on_submit(self):
		# create the loyalty point ledger entry if the customer is enrolled in any loyalty program
		if not self.is_return and self.loyalty_program:
			LoyaltyService(self).make_loyalty_point_entry()
		elif self.is_return and self.return_against and self.loyalty_program:
			against_psi_doc = frappe.get_doc("POS Invoice", self.return_against)
			LoyaltyService(against_psi_doc).delete_loyalty_point_entry()
			LoyaltyService(against_psi_doc).make_loyalty_point_entry()
		if self.redeem_loyalty_points and self.loyalty_points:
			LoyaltyService(self).apply_loyalty_points()
		self.check_phone_payments()
		self.set_status(update=True)
		self.update_status_of_return_against()
		self.make_bundle_for_sales_purchase_return()
		for table_name in ["items", "packed_items"]:
			self.make_bundle_using_old_serial_batch_fields(table_name)

		self.make_packed_item_bundles()
		for table_name in ["items", "packed_items"]:
			self.submit_serial_batch_bundle(table_name)

		if self.coupon_code and self.counts_coupon_use():
			from erpnext.accounts.doctype.pricing_rule.utils import update_coupon_code_count

			update_coupon_code_count(self.coupon_code, "used")
		self.clear_unallocated_mode_of_payments()

		if self.is_return and self.invoice_type_in_pos == "Sales Invoice":
			self.create_and_add_consolidated_sales_invoice()

	def before_cancel(self):
		if (
			self.consolidated_invoice
			and frappe.db.get_value("Sales Invoice", self.consolidated_invoice, "docstatus") == 1
		):
			pos_closing_entry = frappe.get_all(
				"POS Invoice Reference",
				ignore_permissions=True,
				filters={"pos_invoice": self.name},
				pluck="parent",
				limit=1,
			)
			if pos_closing_entry:
				msg = _(
					"You need to cancel POS Closing Entry {0} to be able to cancel this document."
				).format(get_link_to_form("POS Closing Entry", pos_closing_entry[0]))
			else:
				msg = _("You need to cancel Sales Invoice {0} to be able to cancel this document.").format(
					get_link_to_form("Sales Invoice", self.consolidated_invoice)
				)

			frappe.throw(msg, title=_("Not Allowed"))

	def on_cancel(self):
		self.ignore_linked_doctypes = ["Payment Ledger Entry", "Serial and Batch Bundle"]
		# run on cancel method of selling controller
		super(SalesInvoice, self).on_cancel()
		if not self.is_return and self.loyalty_program:
			LoyaltyService(self).delete_loyalty_point_entry()
		elif self.is_return and self.return_against and self.loyalty_program:
			against_psi_doc = frappe.get_doc("POS Invoice", self.return_against)
			LoyaltyService(against_psi_doc).delete_loyalty_point_entry()
			LoyaltyService(against_psi_doc).make_loyalty_point_entry()

		self.db_set("status", "Cancelled")
		self.update_status_of_return_against()

		if self.coupon_code and self.counts_coupon_use():
			from erpnext.accounts.doctype.pricing_rule.utils import update_coupon_code_count

			update_coupon_code_count(self.coupon_code, "cancelled")

		self.delink_serial_and_batch_bundle()

	def update_status_of_return_against(self):
		if self.is_return and self.return_against:
			frappe.get_doc("POS Invoice", self.return_against).set_status(update=True)

	def clear_unallocated_mode_of_payments(self):
		self.set("payments", self.get("payments", {"amount": ["not in", [0, None, ""]]}))

		sip = frappe.qb.DocType("Sales Invoice Payment")
		frappe.qb.from_(sip).delete().where(sip.parent == self.name).where(sip.amount == 0).run()

	def create_and_add_consolidated_sales_invoice(self):
		sales_inv = self.create_return_sales_invoice()
		self.db_set("consolidated_invoice", sales_inv.name)
		self.set_status(update=True)

	def create_return_sales_invoice(self):
		return_sales_invoice = frappe.new_doc("Sales Invoice")
		return_sales_invoice.is_pos = 1
		return_sales_invoice.is_return = 1
		map_doc(self, return_sales_invoice, table_map={"doctype": return_sales_invoice.doctype})
		return_sales_invoice.is_created_using_pos = 1
		return_sales_invoice.is_consolidated = 1
		return_sales_invoice.flags.is_consolidated = True
		return_sales_invoice.return_against = frappe.db.get_value(
			"POS Invoice", self.return_against, "consolidated_invoice"
		)
		items, taxes, payments = [], [], []
		reversed_rows = get_reversed_rows([self.return_against])
		for d in self.items:
			si_item = map_child_doc(d, return_sales_invoice, {"doctype": "Sales Invoice Item"})
			si_item.pos_invoice = self.name
			si_item.pos_invoice_item = d.name
			reversed_row = reversed_rows.get(d.pos_invoice_item) or frappe._dict()
			si_item.sales_invoice_item = reversed_row.get("name")
			# reverse only what the sale posted to the Sales Order
			si_item.sales_order = reversed_row.get("sales_order")
			si_item.so_detail = reversed_row.get("so_detail")
			items.append(si_item)

		for d in self.get("taxes"):
			tax = map_child_doc(d, return_sales_invoice, {"doctype": "Sales Taxes and Charges"})
			taxes.append(tax)

		for d in self.get("payments"):
			payment = map_child_doc(d, return_sales_invoice, {"doctype": "Sales Invoice Payment"})
			payments.append(payment)

		return_sales_invoice.set("items", items)
		return_sales_invoice.set("taxes", taxes)
		return_sales_invoice.set("payments", payments)
		return_sales_invoice.save()
		return_sales_invoice.submit()

		return return_sales_invoice

	def delink_serial_and_batch_bundle(self):
		for row in self.items:
			if row.serial_and_batch_bundle:
				if not self.consolidated_invoice:
					frappe.db.set_value(
						"Serial and Batch Bundle",
						row.serial_and_batch_bundle,
						{"is_cancelled": 1, "voucher_no": ""},
					)

				frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle).cancel()
				row.db_set("serial_and_batch_bundle", None)

	def submit_serial_batch_bundle(self, table_name):
		for item in self.get(table_name):
			if item.serial_and_batch_bundle:
				doc = frappe.get_doc("Serial and Batch Bundle", item.serial_and_batch_bundle)

				if doc.docstatus == 0:
					doc.flags.ignore_voucher_validation = True
					doc.submit()

	def check_phone_payments(self):
		for pay in self.payments:
			if pay.type == "Phone" and pay.amount >= 0:
				paid_amt = frappe.db.get_value(
					"Payment Request",
					filters=dict(
						reference_doctype="POS Invoice",
						reference_name=self.name,
						mode_of_payment=pay.mode_of_payment,
						status="Paid",
					),
					fieldname="grand_total",
				)

				if paid_amt and pay.amount != paid_amt:
					return frappe.throw(
						_("Payment related to {0} is not completed").format(pay.mode_of_payment)
					)

	def validate_stock_availablility(self):
		if self.is_return or frappe.get_cached_doc("Stock Settings").allow_negative_stock:
			return

		if self.docstatus.is_draft() and not frappe.db.get_value(
			"POS Profile", self.pos_profile, "validate_stock_on_save"
		):
			return

		rows = [d for d in self.get("items") if d.item_code and not d.serial_and_batch_bundle]
		if not rows:
			return

		bundle_items = get_active_bundle_items({d.item_code for d in rows})
		required_qty = get_required_stock_qty(rows, bundle_items)
		linked_rows = [d for d in rows if d.so_detail and d.item_code not in bundle_items]
		available_qty, reserved_stock_keys = get_available_stock_qty(required_qty, linked_rows)
		items = get_stock_item_details({item_code for item_code, warehouse in required_qty})
		keys_to_check = {
			key
			for key in required_qty
			if is_stock_check_needed(items.get(key[0]), key in reserved_stock_keys)
		}

		for d in rows:
			if d.item_code in bundle_items:
				self.validate_bundle_stock(
					d, bundle_items[d.item_code], required_qty, available_qty, keys_to_check
				)
			elif (d.item_code, d.warehouse) in keys_to_check:
				self.validate_item_stock(d, required_qty, available_qty)

	def validate_item_stock(self, row, required_qty, available_qty):
		key = (row.item_code, row.warehouse)
		item_code, warehouse = frappe.bold(row.item_code), frappe.bold(row.warehouse)
		if available_qty[key] <= 0:
			frappe.throw(
				_("Row #{0}: Item {1} has no stock in warehouse {2}.").format(row.idx, item_code, warehouse),
				title=_("Item Out of Stock"),
			)
		elif available_qty[key] < required_qty[key]:
			frappe.throw(
				_("Row #{0}: Item {1} in warehouse {2}: Available {3}, Needed {4}.").format(
					row.idx,
					item_code,
					warehouse,
					frappe.bold(flt(available_qty[key], 2)),
					frappe.bold(flt(required_qty[key], 2)),
				),
				title=_("Insufficient Stock"),
			)

	def validate_bundle_stock(self, row, components, required_qty, available_qty, keys_to_check):
		error_msgs = []
		for component in components:
			key = (component.item_code, row.warehouse)
			if key in keys_to_check and available_qty[key] < required_qty[key]:
				error_msgs.append(
					_("<li>Packed Item {0}: Required {1}, Available {2}</li>").format(
						frappe.bold(component.item_code),
						frappe.bold(flt(required_qty[key], 2)),
						frappe.bold(flt(available_qty[key], 2)),
					)
				)

		if error_msgs:
			frappe.throw(
				_(
					"<b>Row #{0}:</b> Bundle {1} in warehouse {2} has insufficient packed items:<br><div style='margin-top: 15px;'><ul style='line-height: 0.8;'>{3}</ul></div>"
				).format(
					row.idx, frappe.bold(row.item_code), frappe.bold(row.warehouse), "<br>".join(error_msgs)
				),
				title=_("Insufficient Stock for Product Bundle Items"),
				exc=ProductBundleStockValidationError,
			)

	def validate_is_pos_using_sales_invoice(self):
		self.invoice_type_in_pos = frappe.db.get_single_value("POS Settings", "invoice_type")
		if self.invoice_type_in_pos == "Sales Invoice" and not self.is_return:
			frappe.throw(_("Sales Invoice mode is activated in POS. Please create Sales Invoice instead."))

	def validate_serialised_or_batched_item(self):
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService

		auto_picks_serial_nos = SerialBatchBundleService(self).auto_picks_outward_serial_batch()
		error_msg = []
		for d in self.get("items"):
			error_msg = ""
			serial_no_missing = not d.serial_no and not (auto_picks_serial_nos and d.get("has_batch_no"))
			if d.get("has_serial_no") and (
				(not d.use_serial_batch_fields and not d.serial_and_batch_bundle)
				or (d.use_serial_batch_fields and serial_no_missing)
			):
				error_msg = f"Row #{d.idx}: Please select Serial No. for item {bold(d.item_code)}"

			elif d.get("has_batch_no") and (
				(not d.use_serial_batch_fields and not d.serial_and_batch_bundle)
				or (d.use_serial_batch_fields and not d.batch_no)
			):
				error_msg = f"Row #{d.idx}: Please select Batch No. for item {bold(d.item_code)}"

		if error_msg:
			frappe.throw(error_msg, title=_("Serial / Batch Bundle Missing"), as_list=True)

	def validate_return_items_qty(self):
		if not self.get("is_return"):
			return

		original_items = {}
		for row in frappe.get_all(
			"POS Invoice Item",
			filters={"parent": self.return_against},
			fields=["item_code", "serial_no", "batch_no", "serial_and_batch_bundle"],
		):
			original_items.setdefault(row.item_code, []).append(row)

		for d in self.get("items"):
			if d.get("qty") > 0:
				frappe.throw(
					_(
						"Row #{0}: You cannot add positive quantities in a return invoice. Please remove item {1} to complete the return."
					).format(d.idx, frappe.bold(d.item_code)),
					title=_("Invalid Item"),
				)
			self.validate_return_serial_nos(d, original_items.get(d.item_code, []))

	def validate_return_serial_nos(self, item, original_items):
		serial_ids = get_serial_batch_list_from_item(item)[0]
		if not serial_ids:
			return
		original_serials = set()
		for row in original_items:
			original_serials.update(get_serial_batch_list_from_item(row)[0])

		invalid_serials = [name for name in serial_ids if name not in original_serials]
		for number in SerialBatchIdentity("Serial No").get_numbers(item.item_code, invalid_serials):
			frappe.throw(
				_(
					"Row #{0}: Serial No {1} cannot be returned since it was not transacted in original invoice {2}"
				).format(item.idx, bold(escape_html(number)), bold(escape_html(self.return_against)))
			)

	def validate_mode_of_payment(self):
		if len(self.payments) == 0:
			frappe.throw(_("At least one mode of payment is required for POS invoice."))

	def validate_change_account(self):
		if (
			self.change_amount
			and self.account_for_change_amount
			and frappe.get_cached_value("Account", self.account_for_change_amount, "company") != self.company
		):
			frappe.throw(
				_("The selected change account {0} does not belong to Company {1}.").format(
					self.account_for_change_amount, self.company
				)
			)

	def set_paid_amount(self):
		POSService(self).update_paid_amount()
		if self.redeem_loyalty_points and self.loyalty_amount:
			self.base_paid_amount += flt(self.loyalty_amount)
			self.paid_amount += flt(self.loyalty_amount) / flt(self.conversion_rate)

		self.paid_amount = flt(self.paid_amount, self.precision("paid_amount"))
		self.base_paid_amount = flt(self.base_paid_amount, self.precision("base_paid_amount"))

	def get_change_before_adjustment(self) -> float:
		# a POS Invoice gives change out of the write-off as well
		return flt(
			super().get_change_before_adjustment() + flt(self.write_off_amount),
			self.precision("change_amount"),
		)

	def validate_change_amount(self):
		grand_total = flt(self.rounded_total) or flt(self.grand_total)
		self.change_amount = self.base_change_amount = 0
		self.change_adjustment = flt(self.change_adjustment, self.precision("change_adjustment"))
		self.base_change_adjustment = flt(
			self.change_adjustment * flt(self.conversion_rate), self.precision("base_change_adjustment")
		)
		if grand_total < flt(
			flt(self.paid_amount) + flt(self.write_off_amount), self.precision("grand_total")
		):
			self.change_amount = flt(
				self.paid_amount - grand_total + flt(self.write_off_amount) - self.change_adjustment,
				self.precision("change_amount"),
			)
			self.base_change_amount = flt(
				self.change_amount * flt(self.conversion_rate), self.precision("base_change_amount")
			)

		if flt(self.change_amount) and not self.account_for_change_amount:
			frappe.msgprint(_("Please enter Account for Change Amount"), raise_exception=1)

	def validate_payment_amount(self):
		total_amount_in_payments = 0
		for entry in self.payments:
			total_amount_in_payments += entry.amount
			if not self.is_return and entry.amount < 0:
				frappe.throw(_("Row #{0} (Payment Table): Amount must be positive").format(entry.idx))
			if self.is_return and entry.amount > 0:
				frappe.throw(_("Row #{0} (Payment Table): Amount must be negative").format(entry.idx))

		if self.is_return and self.docstatus != 0:
			invoice_total = self.rounded_total or self.grand_total
			total_amount_in_payments = flt(total_amount_in_payments, self.precision("grand_total"))
			if total_amount_in_payments and total_amount_in_payments < invoice_total:
				frappe.throw(_("Total payments amount can't be greater than {0}").format(-invoice_total))

	def validate_company_with_pos_company(self):
		if self.company != frappe.db.get_value("POS Profile", self.pos_profile, "company"):
			frappe.throw(
				_("Company {0} does not match with POS Profile Company {1}").format(
					self.company, frappe.db.get_value("POS Profile", self.pos_profile, "company")
				)
			)

	def set_outstanding_amount(self):
		precision = self.precision("outstanding_amount")
		total = flt(
			(flt(self.rounded_total) or flt(self.grand_total)) - flt(self.write_off_amount), precision
		)
		paid_amount = flt(self.paid_amount, precision)
		self.outstanding_amount = flt(total - paid_amount, precision) if total > paid_amount else 0

	def validate_loyalty_transaction(self):
		if self.redeem_loyalty_points and (
			not self.loyalty_redemption_account or not self.loyalty_redemption_cost_center
		):
			expense_account, cost_center = frappe.db.get_value(
				"Loyalty Program", self.loyalty_program, ["expense_account", "cost_center"]
			)
			if not self.loyalty_redemption_account:
				self.loyalty_redemption_account = expense_account
			if not self.loyalty_redemption_cost_center:
				self.loyalty_redemption_cost_center = cost_center

		if self.redeem_loyalty_points and self.loyalty_program and self.loyalty_points:
			validate_loyalty_points(self, self.loyalty_points)

	def set_status(self, update=False, status=None, update_modified=True):
		if self.is_new():
			if self.get("amended_from"):
				self.status = "Draft"
			return

		total = flt(self.rounded_total) or flt(self.grand_total)

		if not status:
			if self.docstatus == 2:
				status = "Cancelled"
			elif self.docstatus == 1:
				if self.consolidated_invoice:
					self.status = "Consolidated"
				elif (
					flt(self.outstanding_amount) > 0
					and getdate(self.due_date) < getdate(nowdate())
					and self.is_discounted
					and get_discounting_status(self.name) == "Disbursed"
				):
					self.status = "Overdue and Discounted"
				elif flt(self.outstanding_amount) > 0 and getdate(self.due_date) < getdate(nowdate()):
					self.status = "Overdue"
				elif (
					0 < flt(self.outstanding_amount) < total
					and self.is_discounted
					and get_discounting_status(self.name) == "Disbursed"
				):
					self.status = "Partly Paid and Discounted"
				elif 0 < flt(self.outstanding_amount) < total:
					self.status = "Partly Paid"
				elif (
					flt(self.outstanding_amount) > 0
					and getdate(self.due_date) >= getdate(nowdate())
					and self.is_discounted
					and get_discounting_status(self.name) == "Disbursed"
				):
					self.status = "Unpaid and Discounted"
				elif flt(self.outstanding_amount) > 0 and getdate(self.due_date) >= getdate(nowdate()):
					self.status = "Unpaid"
				elif (
					flt(self.outstanding_amount) <= 0
					and self.is_return == 0
					and frappe.db.get_value(
						"POS Invoice", {"is_return": 1, "return_against": self.name, "docstatus": 1}
					)
				):
					self.status = "Credit Note Issued"
				elif self.is_return == 1:
					self.status = "Return"
				elif flt(self.outstanding_amount) <= 0:
					self.status = "Paid"
				else:
					self.status = "Submitted"
			else:
				self.status = "Draft"

		if update:
			self.db_set("status", self.status, update_modified=update_modified)

	def set_pos_fields(self, for_validate=False):
		"""Set retail related fields from POS Profiles"""
		from erpnext.stock.get_item_details import (
			get_pos_profile,
			get_pos_profile_item_details_,
		)

		if not self.pos_profile:
			pos_profile = get_pos_profile(self.company) or {}
			if not pos_profile:
				frappe.throw(_("No POS Profile found. Please create a New POS Profile first"))
			self.pos_profile = pos_profile.get("name")

		profile = {}
		if self.pos_profile:
			profile = frappe.get_doc("POS Profile", self.pos_profile)
			self.company = profile.get("company")

		if not self.get("payments") and not for_validate:
			update_multi_mode_option(self, profile)

		if self.is_return and not for_validate:
			add_return_modes(self, profile)

		if profile:
			if not for_validate and not self.customer:
				self.customer = profile.customer

			self.account_for_change_amount = (
				profile.get("account_for_change_amount") or self.account_for_change_amount
			)
			self.set_warehouse = profile.get("warehouse") or self.set_warehouse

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
				"tax_category",
				"ignore_pricing_rule",
				"company_address",
				"update_stock",
			):
				if not for_validate:
					self.set(fieldname, profile.get(fieldname))

			if self.customer:
				customer_price_list, customer_group, customer_currency = frappe.db.get_value(
					"Customer", self.customer, ["default_price_list", "customer_group", "default_currency"]
				)
				customer_group_price_list = frappe.get_cached_value(
					"Customer Group", customer_group, "default_price_list"
				)
				selling_price_list = (
					customer_price_list or customer_group_price_list or profile.get("selling_price_list")
				)
				if customer_currency and customer_currency != profile.get("currency"):
					self.set("currency", customer_currency)

			else:
				selling_price_list = profile.get("selling_price_list")

			if selling_price_list:
				self.set("selling_price_list", selling_price_list)

			# set pos values in items
			for item in self.get("items"):
				if item.get("item_code"):
					profile_details = get_pos_profile_item_details_(
						frappe._dict(item.as_dict()), profile.get("company"), profile
					)
					for fname, val in profile_details.items():
						if (not for_validate) or (for_validate and not item.get(fname)):
							item.set(fname, val)

			# fetch terms
			if self.tc_name and not self.terms:
				self.terms = frappe.db.get_value("Terms and Conditions", self.tc_name, "terms")

			# fetch charges
			if self.taxes_and_charges and not len(self.get("taxes")):
				from erpnext.accounts.services.taxes import TaxService

				TaxService(self).set_taxes()

		if not self.account_for_change_amount:
			self.account_for_change_amount = get_default_account(self.company, CASH)

		return profile

	@frappe.whitelist()
	def set_missing_values(self, for_validate: bool | None = False):
		profile = self.set_pos_fields(for_validate)

		if not self.debit_to:
			self.debit_to = get_party_account("Customer", self.customer, self.company)
			self.party_account_currency = frappe.get_cached_value(
				"Account", self.debit_to, "account_currency"
			)
		if not self.due_date and self.customer:
			self.due_date = get_due_date(
				self.posting_date,
				"Customer",
				self.customer,
				self.company,
				template_name=self.payment_terms_template,
			)

		super(SalesInvoice, self).set_missing_values(for_validate)

		print_format = profile.get("print_format") if profile else None
		if not print_format and not cint(frappe.db.get_value("Print Format", "POS Invoice", "disabled")):
			print_format = "POS Invoice"

		if profile:
			return {
				"print_format": print_format,
				"utm_source": profile.get("utm_source"),
				"utm_campaign": profile.get("utm_campaign"),
				"utm_medium": profile.get("utm_medium"),
				"allow_print_before_pay": profile.get("allow_print_before_pay"),
				"set_default_payment": profile.get("set_grand_total_to_default_mop"),
			}

	@frappe.whitelist()
	def reset_mode_of_payments(self):
		if self.pos_profile:
			pos_profile = frappe.get_cached_doc("POS Profile", self.pos_profile)
			update_multi_mode_option(self, pos_profile)
			self.paid_amount = 0

	@frappe.whitelist(methods=["POST"])
	def create_payment_request(self):
		for pay in self.payments:
			if pay.type == "Phone":
				if pay.amount <= 0:
					frappe.throw(_("Payment amount cannot be less than or equal to 0"))

				if not self.contact_mobile:
					frappe.throw(_("Please enter the phone number first"))

				with payment_app_import_guard():
					pay_req = self.get_existing_payment_request(pay)

				if not pay_req:
					pay_req = self.get_new_payment_request(pay)
					pay_req.submit()
				else:
					pay_req.check_permission("email")
					pay_req.request_phone_payment()

				return pay_req

	def validate_payments_to_collect(self, payments):
		allowed_modes = frappe.get_all(
			"POS Payment Method", filters={"parent": self.pos_profile}, pluck="mode_of_payment"
		)
		for payment in payments:
			payment = frappe._dict(payment)
			if flt(payment.amount) <= 0:
				frappe.throw(_("Payment amount must be greater than 0."))

			if payment.mode_of_payment not in allowed_modes:
				frappe.throw(
					_("Mode of Payment {0} is not allowed in POS Profile {1}.").format(
						bold(payment.mode_of_payment), bold(self.pos_profile)
					)
				)

	def get_new_payment_request(self, mop):
		payment_gateway_details = frappe.db.get_value(
			"Payment Gateway Account",
			{
				"payment_account": mop.account,
			},
			["parent", "payment_account"],
			as_dict=1,
		)

		if not payment_gateway_details:
			frappe.throw(_("No Payment Gateway Account is configured for account {0}").format(mop.account))

		args = {
			"dt": "POS Invoice",
			"dn": self.name,
			"recipient_id": self.contact_email,
			"phone_number": self.contact_mobile,
			"mode_of_payment": mop.mode_of_payment,
			"payment_gateway": payment_gateway_details.parent,
			"payment_account": payment_gateway_details.payment_account,
			"payment_request_type": "Inward",
			"party_type": "Customer",
			"party": self.customer,
			"return_doc": True,
		}
		return make_payment_request(**args)

	def get_existing_payment_request(self, pay):
		filters = {
			"reference_doctype": "POS Invoice",
			"reference_name": self.name,
			"payment_account": pay.account,
		}
		# requests made before the phone number field was used carry the number in email_to
		pr = frappe.db.get_value(
			"Payment Request", filters={**filters, "phone_number": self.contact_mobile}
		) or frappe.db.get_value("Payment Request", filters={**filters, "email_to": self.contact_mobile})
		if pr:
			return frappe.get_doc("Payment Request", pr)

	@frappe.whitelist(methods=["POST"])
	def update_payments(self, payments: list):
		if self.status == "Consolidated":
			frappe.throw(_("Create Payment Entry for Consolidated POS Invoices."))

		self.validate_payments_to_collect(payments)

		paid_amount = flt(self.paid_amount, self.precision("paid_amount"))
		total = flt(
			(flt(self.rounded_total) or flt(self.grand_total)) - flt(self.write_off_amount),
			self.precision("grand_total"),
		)

		if paid_amount >= total:
			frappe.throw(title=_("Invoice Paid"), msg=_("This invoice has already been paid."))

		idx = self.payments[-1].idx if self.payments else -1

		self.reload()
		self.flags.ignore_validate_update_after_submit = True

		for d in payments:
			idx += 1
			payment = create_payments_on_invoice(self, idx, frappe._dict(d))
			paid_amount += flt(payment.amount)
			self.append("payments", payment)

		self.save()

		paid_amount = flt(flt(paid_amount), self.precision("paid_amount"))
		base_paid_amount = flt(flt(paid_amount * self.conversion_rate), self.precision("base_paid_amount"))
		outstanding_amount = (
			flt(flt(total - paid_amount), self.precision("outstanding_amount")) if total > paid_amount else 0
		)
		change_amount = (
			flt(flt(paid_amount - total), self.precision("change_amount")) if paid_amount > total else 0
		)
		base_change_amount = flt(change_amount * self.conversion_rate, self.precision("base_change_amount"))

		pi = frappe.qb.DocType("POS Invoice")
		query = (
			frappe.qb.update(pi)
			.set(pi.paid_amount, paid_amount)
			.set(pi.base_paid_amount, base_paid_amount)
			.set(pi.outstanding_amount, outstanding_amount)
			.set(pi.change_amount, change_amount)
			.set(pi.base_change_amount, base_change_amount)
			.where(pi.name == self.name)
		)
		query.run()
		self.reload()

		self.set_status(update=True)


@frappe.whitelist()
def get_stock_availability(item_code: str | None, warehouse: str):
	# The POS Profile is what entitles a caller to POS stock figures, and it is the only boundary
	# that fits: `Item` read and `Bin` read both exclude Accounts Manager, `Item` select is granted
	# to every desk user by `Desk User`, and `POS Invoice` read is granted to `All`.
	frappe.has_permission("POS Profile", throw=True)

	# and keep a company-restricted caller inside their own companies, which costs nobody who has
	# no Company User Permission
	from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_companies

	allowed_companies = get_allowed_companies(frappe.session.user, "POS Profile")
	if allowed_companies:
		company = frappe.db.get_value("Warehouse", warehouse, "company")
		if company and company not in allowed_companies:
			frappe.throw(_("Not permitted for {0}").format(company), frappe.PermissionError)

	# the caller picks the warehouse when allow_warehouse_change is set, and the company check above
	# does not narrow within a company; costs nobody who has no Warehouse User Permission
	from frappe.permissions import get_allowed_docs_for_doctype, get_user_permissions

	if warehouse_permissions := get_user_permissions(frappe.session.user).get("Warehouse"):
		allowed_warehouses = get_allowed_docs_for_doctype(warehouse_permissions, "POS Invoice")
		if allowed_warehouses and warehouse not in allowed_warehouses:
			frappe.throw(_("Not permitted for {0}").format(warehouse), frappe.PermissionError)

	if frappe.db.get_value("Item", item_code, "is_stock_item"):
		is_stock_item = True
		bin_data = get_bin_data(item_code, warehouse)
		bin_qty = flt(bin_data.actual_qty) - flt(bin_data.reserved_stock)
		pos_sales_qty = get_pos_reserved_qty(item_code, warehouse)
		order_credit = get_sales_order_reservation_credit({item_code}, {warehouse}, [])

		return (
			flt(
				bin_qty - pos_sales_qty + order_credit[(item_code, warehouse)],
				frappe.get_precision("POS Invoice Item", "stock_qty"),
			),
			is_stock_item,
			is_negative_stock_allowed_in_pos(item_code, bin_data.reserved_stock),
		)
	else:
		is_stock_item = True
		if get_active_product_bundle(item_code):
			return get_bundle_availability(item_code, warehouse), is_stock_item, False
		else:
			is_stock_item = False
			# Is a service item or non_stock item
			return 0, is_stock_item, False


def get_bundle_availability(bundle_item_code, warehouse):
	product_bundle = frappe.get_doc("Product Bundle", get_active_product_bundle(bundle_item_code))

	bundle_bin_qty = 1000000
	for item in product_bundle.items:
		item_bin_qty = get_bin_qty(item.item_code, warehouse)

		max_available_bundles = item_bin_qty / item.qty
		if bundle_bin_qty > max_available_bundles and frappe.get_value(
			"Item", item.item_code, "is_stock_item"
		):
			bundle_bin_qty = max_available_bundles

	pos_sales_qty = get_pos_reserved_qty(bundle_item_code, warehouse)
	return bundle_bin_qty - pos_sales_qty


def get_bin_qty(item_code, warehouse):
	bin_data = get_bin_data(item_code, warehouse)
	return flt(bin_data.actual_qty) - flt(bin_data.reserved_stock)


def get_bin_data(item_code, warehouse):
	return (
		frappe.db.get_value(
			"Bin",
			{"item_code": item_code, "warehouse": warehouse},
			["actual_qty", "reserved_stock"],
			as_dict=True,
		)
		or frappe._dict()
	)


def is_negative_stock_allowed_in_pos(item_code, reserved_stock):
	if frappe.get_cached_doc("Stock Settings").allow_negative_stock:
		return True

	return flt(reserved_stock) <= 0 and is_negative_stock_allowed(item_code=item_code)


def get_pos_reserved_qty(item_code, warehouse):
	return get_pos_reserved_qty_map({item_code}, {warehouse}).get((item_code, warehouse), 0.0)


def get_pos_reserved_qty_map(item_codes, warehouses):
	reserved_qty = defaultdict(float)
	for child_table, qty_column in (("POS Invoice Item", "stock_qty"), ("Packed Item", "qty")):
		for row in get_pos_reserved_qty_from_table(child_table, qty_column, item_codes, warehouses):
			reserved_qty[(row.item_code, row.warehouse)] += flt(row.qty)

	return reserved_qty


def get_pos_reserved_qty_from_table(child_table, qty_column, item_codes, warehouses):
	p_inv = frappe.qb.DocType("POS Invoice")
	p_item = frappe.qb.DocType(child_table)

	return (
		frappe.qb.from_(p_inv)
		.from_(p_item)
		.select(p_item.item_code, p_item.warehouse, Sum(p_item[qty_column]).as_("qty"))
		.where(
			(p_inv.name == p_item.parent)
			& (IfNull(p_inv.consolidated_invoice, "") == "")
			& (p_item.docstatus == 1)
			& (p_item.item_code.isin(list(item_codes)))
			& (p_item.warehouse.isin(list(warehouses)))
		)
		.groupby(p_item.item_code, p_item.warehouse)
	).run(as_dict=True)


def get_active_bundle_items(item_codes):
	bundle = frappe.qb.DocType("Product Bundle")
	bundle_item = frappe.qb.DocType("Product Bundle Item")
	rows = (
		frappe.qb.from_(bundle)
		.join(bundle_item)
		.on(bundle_item.parent == bundle.name)
		.select(bundle.new_item_code, bundle_item.item_code, bundle_item.qty)
		.where(
			bundle.new_item_code.isin(list(item_codes))
			& (bundle.is_active == 1)
			& (bundle.docstatus == 1)
			& (bundle.disabled == 0)
		)
	).run(as_dict=True)

	bundle_items = defaultdict(list)
	for row in rows:
		bundle_items[row.new_item_code].append(row)

	return bundle_items


def get_required_stock_qty(rows, bundle_items):
	required_qty = defaultdict(float)
	for row in rows:
		for component in bundle_items.get(row.item_code) or [frappe._dict(item_code=row.item_code, qty=1)]:
			required_qty[(component.item_code, row.warehouse)] += flt(component.qty) * flt(row.stock_qty)

	precision = frappe.get_precision("POS Invoice Item", "stock_qty")
	for key, qty in required_qty.items():
		required_qty[key] = flt(qty, precision)

	return required_qty


def get_available_stock_qty(required_qty, linked_rows=None):
	keys = [frappe._dict(item_code=item_code, warehouse=warehouse) for item_code, warehouse in required_qty]
	item_codes, warehouses = {d.item_code for d in keys}, {d.warehouse for d in keys}
	bin_qty = get_bin_qty_map(keys)
	reserved_qty = get_pos_reserved_qty_map(item_codes, warehouses)
	order_credit = get_sales_order_reservation_credit(item_codes, warehouses, linked_rows or [])

	precision = frappe.get_precision("POS Invoice Item", "stock_qty")
	available_qty, reserved_stock_keys = {}, set()
	for key in required_qty:
		bin_data = bin_qty.get(key) or frappe._dict()
		available_qty[key] = flt(
			flt(bin_data.actual_qty) - flt(bin_data.reserved_stock) - reserved_qty[key] + order_credit[key],
			precision,
		)
		if flt(bin_data.reserved_stock) > 0:
			reserved_stock_keys.add(key)

	return available_qty, reserved_stock_keys


def get_sales_order_reservation_credit(item_codes, warehouses, linked_rows):
	"""Reserved stock that Bin and unconsolidated POS Invoices both subtract, plus what this invoice's
	Sales Order rows may still deliver from their reservation."""
	pending_qty = get_pending_pos_qty_by_sales_order_row(item_codes, warehouses)
	demand = defaultdict(float)
	for row in linked_rows:
		demand[(row.so_detail, row.item_code, row.warehouse)] += flt(row.stock_qty)

	credit = defaultdict(float)
	if not pending_qty and not demand:
		return credit

	open_qty = get_open_reserved_qty_by_sales_order_row({key[0] for key in (*pending_qty, *demand)})
	for (so_detail, item_code, warehouse), qty in pending_qty.items():
		credit[(item_code, warehouse)] += min(qty, open_qty.get((so_detail, item_code, warehouse), 0))

	for key, qty in demand.items():
		free_qty = open_qty.get(key, 0) - pending_qty.get(key, 0)
		credit[(key[1], key[2])] += min(qty, max(free_qty, 0))

	return credit


def get_pending_pos_qty_by_sales_order_row(item_codes, warehouses):
	p_inv = frappe.qb.DocType("POS Invoice")
	p_item = frappe.qb.DocType("POS Invoice Item")
	so_item = frappe.qb.DocType("Sales Order Item")
	sale = frappe.qb.DocType("POS Invoice").as_("sale")
	data = (
		frappe.qb.from_(p_inv)
		.inner_join(p_item)
		.on(p_inv.name == p_item.parent)
		.inner_join(so_item)
		.on((so_item.name == p_item.so_detail) & (so_item.parent == p_item.sales_order))
		.left_join(sale)
		.on(sale.name == p_inv.return_against)
		.select(p_item.so_detail, p_item.item_code, p_item.warehouse, Sum(p_item.stock_qty))
		.where(
			(IfNull(p_inv.consolidated_invoice, "") == "")
			# a return of a consolidated sale no longer offsets anything held
			& ((p_inv.is_return == 0) | (IfNull(sale.consolidated_invoice, "") == ""))
			& (p_item.docstatus == 1)
			& (IfNull(p_item.so_detail, "") != "")
			& (p_item.item_code.isin(list(item_codes)))
			& (p_item.warehouse.isin(list(warehouses)))
		)
		.groupby(p_item.so_detail, p_item.item_code, p_item.warehouse)
	).run()

	# a pending return nets off its pending sale
	return {
		(so_detail, item_code, warehouse): flt(qty)
		for so_detail, item_code, warehouse, qty in data
		if flt(qty) > 0
	}


def get_open_reserved_qty_by_sales_order_row(so_details):
	sre = frappe.qb.DocType("Stock Reservation Entry")
	data = (
		frappe.qb.from_(sre)
		.select(
			sre.voucher_detail_no,
			sre.item_code,
			sre.warehouse,
			Sum(sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty),
		)
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == "Sales Order")
			& sre.voucher_detail_no.isin(list(so_details))
			& (sre.delivered_qty < sre.reserved_qty)
		)
		.groupby(sre.voucher_detail_no, sre.item_code, sre.warehouse)
	).run()

	return {(so_detail, item_code, warehouse): flt(qty) for so_detail, item_code, warehouse, qty in data}


def get_stock_item_details(item_codes):
	items = frappe.get_all(
		"Item",
		filters={"name": ["in", list(item_codes)]},
		fields=["name", "is_stock_item", "allow_negative_stock"],
	)
	return {item.name: item for item in items}


def is_stock_check_needed(item, has_reserved_stock):
	return bool(item and item.is_stock_item and (has_reserved_stock or not item.allow_negative_stock))


@frappe.whitelist()
def make_sales_return(source_name: str, target_doc: str | dict | Document | None = None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("POS Invoice", source_name, target_doc)


@frappe.whitelist()
def make_merge_log(invoices: str | list):
	import json

	invoices = frappe.parse_json(invoices)

	if len(invoices) == 0:
		frappe.throw(_("At least one invoice has to be selected."))

	for inv in invoices:
		inv["name"] = cstr(inv.get("name"))
		if not inv["name"] or not frappe.has_permission("POS Invoice", "read", doc=inv["name"]):
			_refuse()

	invoice_data = {
		d.name: d
		for d in frappe.get_all(
			"POS Invoice",
			filters={"name": ["in", [inv["name"] for inv in invoices]]},
			fields=["name", "customer", "posting_date", "grand_total"],
		)
	}

	merge_log = frappe.new_doc("POS Invoice Merge Log")
	merge_log.posting_date = getdate(nowdate())
	for inv in invoices:
		inv_data = invoice_data[inv.get("name")]
		merge_log.customer = inv_data.customer
		merge_log.append(
			"pos_invoices",
			{
				"pos_invoice": inv.get("name"),
				"customer": inv_data.customer,
				"posting_date": inv_data.posting_date,
				"grand_total": inv_data.grand_total,
			},
		)

	if merge_log.get("pos_invoices"):
		return merge_log.as_dict()


def add_return_modes(doc, pos_profile):
	def append_payment(payment_mode):
		payment = doc.append("payments", {})
		payment.default = payment_mode.default
		payment.mode_of_payment = payment_mode.parent
		payment.account = payment_mode.default_account
		payment.type = payment_mode.type

	for pos_payment_method in pos_profile.get("payments"):
		pos_payment_method = pos_payment_method.as_dict()
		mode_of_payment = pos_payment_method.mode_of_payment
		if pos_payment_method.allow_in_returns and not [
			d for d in doc.get("payments") if d.mode_of_payment == mode_of_payment
		]:
			payment_mode = get_mode_of_payment_info(mode_of_payment, doc.company)
			append_payment(payment_mode[0])


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def item_query(
	doctype: str,
	txt: str,
	searchfield: str,
	start: int,
	page_len: int,
	filters: dict,
	as_dict: bool = False,
):
	if pos_profile := get_permitted_pos_profile(filters.pop("pos_profile", None)):
		if item_groups := get_item_group(pos_profile):
			filters["item_group"] = ["in", tuple(item_groups)]

	return _item_query(doctype, txt, searchfield, start, page_len, filters, as_dict)


def get_permitted_pos_profile(condition):
	if not condition or not condition[1]:
		return

	pos_profile = condition[1]
	# doctype check first, so an unentitled caller can't tell missing names from existing ones
	if not (
		isinstance(pos_profile, str)
		and frappe.has_permission("POS Profile", "select")
		and frappe.has_permission("POS Profile", "select", doc=pos_profile)
	):
		_refuse()

	return frappe.get_cached_doc("POS Profile", pos_profile)


def get_item_group(pos_profile):
	item_groups = []
	if pos_profile.get("item_groups"):
		# Get items based on the item groups defined in the POS profile
		for row in pos_profile.get("item_groups"):
			item_groups.append(row.item_group)
			item_groups.extend(get_descendants_of("Item Group", row.item_group))

	return list(set(item_groups))


def create_payments_on_invoice(doc, idx, payment_details):
	from erpnext.accounts.doctype.sales_invoice.services.pos import get_bank_cash_account

	payment = frappe.new_doc("Sales Invoice Payment")
	payment.idx = idx
	payment.mode_of_payment = payment_details.mode_of_payment
	payment.amount = payment_details.amount
	payment.base_amount = payment.amount * doc.conversion_rate
	payment.parent = doc.name
	payment.parentfield = "payments"
	payment.parenttype = doc.doctype
	payment.account = get_bank_cash_account(payment.mode_of_payment, doc.company).get("account")

	return payment
