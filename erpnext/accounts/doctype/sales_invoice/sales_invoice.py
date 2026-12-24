# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from collections import defaultdict

import frappe
import frappe.utils
from frappe import _, msgprint, throw
from frappe.contacts.doctype.address.address import get_address_display
from frappe.model.mapper import get_mapped_doc
from frappe.model.utils import get_fetch_values
from frappe.query_builder import Case
from frappe.utils import (
	add_days,
	cint,
	cstr,
	flt,
	formatdate,
	get_datetime,
	get_link_to_form,
	getdate,
	nowdate,
	strip_html,
)
from frappe.utils.data import comma_and

import erpnext
from erpnext.accounts.deferred_revenue import (
	get_already_booked_amounts,
	validate_deferred_revenue_return_cancellation,
	validate_service_stop_date,
)
from erpnext.accounts.doctype.dunning.dunning import (
	get_invoice_outstanding,
	get_payment_schedule_outstanding,
)
from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
	get_loyalty_amount,
	get_loyalty_program,
	get_loyalty_program_details_with_points,
	validate_loyalty_points,
)
from erpnext.accounts.doctype.mode_of_payment.mode_of_payment import validate_enabled_mode_of_payment
from erpnext.accounts.doctype.pricing_rule.utils import (
	update_coupon_code_count,
	validate_coupon_code,
)
from erpnext.accounts.doctype.repost_accounting_ledger.repost_accounting_ledger import (
	validate_docs_for_deferred_accounting,
	validate_docs_for_voucher_types,
)
from erpnext.accounts.doctype.tax_withholding_entry.tax_withholding_entry import SalesTaxWithholding
from erpnext.accounts.general_ledger import get_round_off_account_and_cost_center
from erpnext.accounts.party import (
	CROSS_PARTY_FIELD_NO_MAP,
	get_due_date,
	get_party_account,
	get_party_details,
)
from erpnext.accounts.utils import (
	get_account_currency,
	refresh_subscription_status,
	update_voucher_outstanding,
)
from erpnext.assets.doctype.asset.asset import split_asset
from erpnext.assets.doctype.asset.depreciation import (
	depreciate_asset,
	get_asset_disposal_values,
	get_gl_entries_on_asset_disposal,
	get_gl_entries_on_asset_regain,
	get_last_depreciation_date,
	reset_depreciation_schedule,
	reverse_depreciation_entry_made_on_disposal,
)
from erpnext.assets.doctype.asset_activity.asset_activity import add_asset_activity
from erpnext.controllers.accounts_controller import (
	validate_account_head,
	validate_account_is_not_party_account,
)
from erpnext.controllers.selling_controller import SellingController
from erpnext.projects.doctype.timesheet.timesheet import get_projectwise_timesheet_data
from erpnext.setup.doctype.company.company import update_company_current_month_sales
from erpnext.setup.doctype.terms_and_conditions.terms_and_conditions import clear_inapplicable_terms
from erpnext.setup.utils import get_exchange_rate
from erpnext.stock.doctype.delivery_note.delivery_note import (
	update_billed_amount_based_on_so,
	update_billing_percentage_of_returns,
	validate_credit_of_returns,
)
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import set_transit_dimensions
from erpnext.stock.utils import get_bin_qty_map

form_grid_templates = {"items": "templates/form_grid/item_grid.html"}

NO_EXPIRY_DATE = "9999-12-31"


class PartialPaymentValidationError(frappe.ValidationError):
	pass


class SalesInvoice(SellingController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.item_wise_tax_detail.item_wise_tax_detail import ItemWiseTaxDetail
		from erpnext.accounts.doctype.payment_schedule.payment_schedule import PaymentSchedule
		from erpnext.accounts.doctype.pricing_rule_detail.pricing_rule_detail import PricingRuleDetail
		from erpnext.accounts.doctype.sales_invoice_advance.sales_invoice_advance import SalesInvoiceAdvance
		from erpnext.accounts.doctype.sales_invoice_item.sales_invoice_item import SalesInvoiceItem
		from erpnext.accounts.doctype.sales_invoice_payment.sales_invoice_payment import SalesInvoicePayment
		from erpnext.accounts.doctype.sales_invoice_timesheet.sales_invoice_timesheet import (
			SalesInvoiceTimesheet,
		)
		from erpnext.accounts.doctype.sales_taxes_and_charges.sales_taxes_and_charges import (
			SalesTaxesandCharges,
		)
		from erpnext.accounts.doctype.tax_withholding_entry.tax_withholding_entry import TaxWithholdingEntry
		from erpnext.selling.doctype.sales_team.sales_team import SalesTeam
		from erpnext.stock.doctype.packed_item.packed_item import PackedItem

		account_for_change_amount: DF.Link | None
		additional_discount_account: DF.Link | None
		additional_discount_percentage: DF.Float
		address_display: DF.TextEditor | None
		advances: DF.Table[SalesInvoiceAdvance]
		against_income_account: DF.SmallText | None
		allocate_advances_automatically: DF.Check
		amended_from: DF.Link | None
		amount_eligible_for_commission: DF.Currency
		apply_discount_on: DF.Literal["", "Grand Total", "Net Total"]
		apply_tds: DF.Check
		auto_repeat: DF.Link | None
		base_change_amount: DF.Currency
		base_discount_amount: DF.Currency
		base_grand_total: DF.Currency
		base_in_words: DF.SmallText | None
		base_net_total: DF.Currency
		base_paid_amount: DF.Currency
		base_rounded_total: DF.Currency
		base_rounding_adjustment: DF.Currency
		base_total: DF.Currency
		base_total_taxes_and_charges: DF.Currency
		base_write_off_amount: DF.Currency
		cash_bank_account: DF.Link | None
		change_amount: DF.Currency
		commission_rate: DF.Float
		company: DF.Link
		company_address: DF.Link | None
		company_address_display: DF.TextEditor | None
		company_contact_person: DF.Link | None
		company_tax_id: DF.Data | None
		contact_display: DF.SmallText | None
		contact_email: DF.Data | None
		contact_mobile: DF.SmallText | None
		contact_person: DF.Link | None
		conversion_rate: DF.Float
		cost_center: DF.Link | None
		coupon_code: DF.Link | None
		currency: DF.Link
		customer: DF.Link
		customer_address: DF.Link | None
		customer_group: DF.Link | None
		customer_name: DF.SmallText | None
		debit_to: DF.Link
		disable_rounded_total: DF.Check
		discount_amount: DF.Currency
		dispatch_address: DF.TextEditor | None
		dispatch_address_name: DF.Link | None
		dont_create_loyalty_points: DF.Check
		due_date: DF.Date | None
		from_date: DF.Date | None
		grand_total: DF.Currency
		group_same_items: DF.Check
		has_subcontracted: DF.Check
		ignore_default_payment_terms_template: DF.Check
		ignore_pricing_rule: DF.Check
		ignore_tax_withholding_threshold: DF.Check
		in_words: DF.SmallText | None
		incoterm: DF.Link | None
		inter_company_invoice_reference: DF.Link | None
		is_cash_or_non_trade_discount: DF.Check
		is_consolidated: DF.Check
		is_created_using_pos: DF.Check
		is_debit_note: DF.Check
		is_discounted: DF.Check
		is_internal_customer: DF.Check
		is_opening: DF.Literal["No", "Yes"]
		is_pos: DF.Check
		is_return: DF.Check
		item_wise_tax_details: DF.Table[ItemWiseTaxDetail]
		items: DF.Table[SalesInvoiceItem]
		language: DF.Link | None
		letter_head: DF.Link | None
		loyalty_amount: DF.Currency
		loyalty_points: DF.Int
		loyalty_program: DF.Link | None
		loyalty_redemption_account: DF.Link | None
		loyalty_redemption_cost_center: DF.Link | None
		named_place: DF.Data | None
		naming_series: DF.Literal["ACC-SINV-.YYYY.-", "ACC-SINV-RET-.YYYY.-"]
		net_total: DF.Currency
		only_include_allocated_payments: DF.Check
		other_charges_calculation: DF.TextEditor | None
		outstanding_amount: DF.Currency
		override_tax_withholding_entries: DF.Check
		packed_items: DF.Table[PackedItem]
		paid_amount: DF.Currency
		party_account_currency: DF.Link | None
		payment_schedule: DF.Table[PaymentSchedule]
		payment_terms_template: DF.Link | None
		payments: DF.Table[SalesInvoicePayment]
		plc_conversion_rate: DF.Float
		po_date: DF.Date | None
		po_no: DF.Data | None
		pos_closing_entry: DF.Link | None
		pos_profile: DF.Link | None
		posting_date: DF.Date
		posting_time: DF.Time | None
		price_list_currency: DF.Link
		pricing_rules: DF.Table[PricingRuleDetail]
		project: DF.Link | None
		redeem_loyalty_points: DF.Check
		remarks: DF.SmallText | None
		represents_company: DF.Link | None
		return_against: DF.Link | None
		rounded_total: DF.Currency
		rounding_adjustment: DF.Currency
		sales_partner: DF.Link | None
		sales_team: DF.Table[SalesTeam]
		scan_barcode: DF.Data | None
		select_print_heading: DF.Link | None
		selling_price_list: DF.Link
		set_posting_time: DF.Check
		set_target_warehouse: DF.Link | None
		set_warehouse: DF.Link | None
		shipping_address: DF.TextEditor | None
		shipping_address_name: DF.Link | None
		shipping_rule: DF.Link | None
		status: DF.Literal[
			"",
			"Draft",
			"Return",
			"Credit Note Issued",
			"Submitted",
			"Paid",
			"Partly Paid",
			"Unpaid",
			"Unpaid and Discounted",
			"Partly Paid and Discounted",
			"Overdue and Discounted",
			"Overdue",
			"Cancelled",
			"Internal Transfer",
		]
		subscription: DF.Link | None
		tax_category: DF.Link | None
		tax_id: DF.Data | None
		tax_withholding_entries: DF.Table[TaxWithholdingEntry]
		tax_withholding_group: DF.Link | None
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
		total_billing_hours: DF.Float
		total_commission: DF.Currency
		total_net_weight: DF.Float
		total_qty: DF.Float
		total_taxes_and_charges: DF.Currency
		unrealized_profit_loss_account: DF.Link | None
		update_billed_amount_in_delivery_note: DF.Check
		update_billed_amount_in_sales_order: DF.Check
		update_outstanding_for_self: DF.Check
		update_stock: DF.Check
		use_company_roundoff_cost_center: DF.Check
		utm_campaign: DF.Link | None
		utm_content: DF.Data | None
		utm_medium: DF.Link | None
		utm_source: DF.Link | None
		write_off_account: DF.Link | None
		write_off_amount: DF.Currency
		write_off_cost_center: DF.Link | None
		write_off_outstanding_amount_automatically: DF.Check
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.status_updater = [
			{
				"source_dt": "Sales Invoice Item",
				"target_field": "billed_amt",
				"target_ref_field": "amount",
				"target_dt": "Sales Order Item",
				"join_field": "so_detail",
				"target_parent_dt": "Sales Order",
				"target_parent_field": "per_billed",
				"source_field": "amount",
				"percent_join_field": "sales_order",
				"status_field": "billing_status",
				"keyword": "Billed",
				"overflow_type": "billing",
				"billing_flag": "update_billed_amount_in_sales_order",
				"extra_cond": """ and exists(select name from `tabSales Invoice`
				where name=`tabSales Invoice Item`.parent and (is_return=0 or update_billed_amount_in_sales_order=1))""",
			}
		]

	def set_indicator(self):
		"""Set indicator for portal"""
		if self.outstanding_amount < 0:
			self.indicator_title = _("Credit Note Issued")
			self.indicator_color = "gray"
		elif self.outstanding_amount > 0 and getdate(self.due_date) >= getdate(nowdate()):
			self.indicator_color = "orange"
			self.indicator_title = _("Unpaid")
		elif self.outstanding_amount > 0 and getdate(self.due_date) < getdate(nowdate()):
			self.indicator_color = "red"
			self.indicator_title = _("Overdue")
		elif cint(self.is_return) == 1:
			self.indicator_title = _("Return")
			self.indicator_color = "gray"
		else:
			self.indicator_color = "green"
			self.indicator_title = _("Paid")

	def onload(self):
		super().onload()
		if self.customer:
			tax_withholding_category, tax_withholding_group = frappe.get_cached_value(
				"Customer", self.customer, ["tax_withholding_category", "tax_withholding_group"]
			)
			self.set_onload("apply_tds", tax_withholding_category or tax_withholding_group)

	def validate(self):
		# Only POS consolidation may mark an invoice as consolidated.
		if not self.flags.is_consolidated:
			self.is_consolidated = 0

		self.validate_auto_set_posting_time()
		self.unlink_rate_adjustment_from_orders()
		self.clear_stale_cash_discount()
		self.set_loyalty_amount()
		super().validate()

		self.is_subcontracted()

		if not (self.is_pos or self.is_debit_note):
			self.so_dn_required()

		SalesTaxWithholding(self).on_validate()

		self.validate_proj_cust()
		self.validate_pos_return()
		self.validate_with_previous_doc()
		self.validate_uom_is_integer("stock_uom", "stock_qty")
		self.validate_uom_is_integer("uom", "qty")
		self.check_sales_order_on_hold_or_close("sales_order")
		self.validate_debit_to_acc()
		self.clear_unallocated_advances("Sales Invoice Advance", "advances")
		self.validate_fixed_asset()
		self.set_income_account_for_fixed_assets()
		self.validate_item_cost_centers()
		self.check_conversion_rate()
		self.validate_accounts()

		validate_inter_company_party(
			self.doctype, self.customer, self.company, self.inter_company_invoice_reference
		)

		if self.coupon_code and self.counts_coupon_use():
			validate_coupon_code(self.coupon_code, self.customer)

		if cint(self.is_pos):
			self.validate_pos()

		if cint(self.is_created_using_pos):
			self.validate_created_using_pos()
			self.validate_full_payment()

		self.validate_dropship_item()

		if cint(self.update_stock):
			self.validate_warehouse()
			self.update_current_stock()

		self.validate_delivery_note()

		is_deferred_invoice = any(d.get("enable_deferred_revenue") for d in self.get("items"))

		# validate service stop date to lie in between start and end date
		if is_deferred_invoice:
			validate_service_stop_date(self)

		if not self.is_opening:
			self.is_opening = "No"

		self.set_against_income_account()

		if self.is_return and not self.return_against and self.timesheets:
			frappe.throw(_("Direct return is not allowed for Timesheet."))

		if not self.is_return:
			self.validate_time_sheets_are_submitted()

		self.validate_delivery_note_rows_billed_by_invoice()
		self.validate_closed_delivery_notes()
		self.validate_multiple_billing("Delivery Note", "dn_detail", "amount")

		if self.is_return and self.return_against:
			for row in self.timesheets:
				if row.billing_hours:
					row.billing_hours = -abs(row.billing_hours)
				if row.billing_amount:
					row.billing_amount = -abs(row.billing_amount)

		self.validate_update_stock_for_pick_list_reference()
		self.validate_against_pick_list_items()
		self.set_serial_and_batch_bundle_from_pick_list()
		self.update_packing_list()
		# a consolidated invoice posts returns the POS already took back
		if self.update_stock and not self.is_consolidated:
			self.validate_putaway_capacity()
		self.set_billing_hours_and_amount()
		self.update_timesheet_billing_for_project()
		self.set_status()
		if self.is_pos and not self.is_return:
			self.verify_payment_amount_is_positive()

		# validate amount in mode of payments for returned invoices for pos must be negative
		if self.is_pos and self.is_return:
			self.verify_payment_amount_is_negative()

		if self.redeem_loyalty_points and self.loyalty_points and not self.is_consolidated:
			validate_loyalty_points(self, self.loyalty_points)

		self.allow_write_off_only_on_pos()
		self.reset_default_field_value("set_warehouse", "items", "warehouse")
		self.reset_default_field_value("set_target_warehouse", "items", "target_warehouse")
		self.validate_subcontracted_sales_order()
		self.validate_scio_self_rm_qty()

	def set_loyalty_amount(self):
		# the totals count the loyalty amount as paid, so it must be set before they run
		if not (self.redeem_loyalty_points and self.loyalty_points) or self.is_consolidated:
			return

		if loyalty_program := get_loyalty_program(self):
			self.loyalty_amount = get_loyalty_amount(loyalty_program, self.loyalty_points)

	def validate_update_stock_for_pick_list_reference(self):
		if self.update_stock or self.is_return:
			return

		for row in self.items:
			if row.get("against_pick_list"):
				frappe.throw(
					_(
						"Row {0}: Update Stock must be checked for item {1} because it is against Pick List {2}."
					).format(row.idx, frappe.bold(row.item_code), frappe.bold(row.against_pick_list))
				)

	def validate_accounts(self):
		self.validate_write_off_account()
		self.validate_account_for_change_amount()
		self.validate_income_account()

	def validate_for_repost(self):
		self.validate_write_off_account()
		self.validate_account_for_change_amount()
		self.validate_income_account()
		validate_docs_for_voucher_types(["Sales Invoice"])
		validate_docs_for_deferred_accounting([self.name], [])

	def validate_fixed_asset(self):
		if self.doctype != "Sales Invoice":
			return

		seen_assets = set()
		for d in self.get("items"):
			if d.is_fixed_asset:
				if d.asset and not self.is_return:
					if d.asset in seen_assets:
						frappe.throw(
							_("Row #{0}: Asset {1} is already added in another row").format(d.idx, d.asset)
						)
					seen_assets.add(d.asset)
				if d.asset:
					if not self.is_return:
						asset_status, asset_docstatus, asset_item, asset_company = frappe.db.get_value(
							"Asset", d.asset, ["status", "docstatus", "item_code", "company"]
						)
						if self.update_stock:
							frappe.throw(_("'Update Stock' cannot be checked for fixed asset sale"))
						elif asset_item != d.item_code or asset_company != self.company:
							frappe.throw(
								_("Row #{0}: Asset {1} is not an asset of Item {2} in Company {3}").format(
									d.idx, d.asset, d.item_code, self.company
								)
							)
						elif asset_docstatus == 0:
							frappe.throw(_("Row #{0}: Asset {1} must be submitted").format(d.idx, d.asset))
						elif asset_status in ("Scrapped", "Cancelled", "Capitalized"):
							frappe.throw(
								_("Row #{0}: Asset {1} cannot be sold, it is already {2}").format(
									d.idx, d.asset, asset_status
								)
							)
						elif asset_status == "Sold" and not self.is_return:
							frappe.throw(_("Row #{0}: Asset {1} is already sold").format(d.idx, d.asset))

						self.validate_asset_sale_date(d)
					elif not self.return_against:
						frappe.throw(
							_("Row #{0}: Return Against is required for returning asset").format(d.idx)
						)
				else:
					frappe.throw(
						_("Row #{0}: You must select an Asset for Item {1}.").format(d.idx, d.item_code),
						title=_("Missing Asset"),
					)

	def validate_asset_sale_date(self, item) -> None:
		last_depreciation_date = get_last_depreciation_date(item.asset)
		if last_depreciation_date and getdate(self.posting_date) < last_depreciation_date:
			frappe.throw(
				_("Row #{0}: Asset {1} cannot be sold before its last depreciation entry dated {2}").format(
					item.idx, item.asset, frappe.format(last_depreciation_date, "Date")
				)
			)

	def validate_item_cost_centers(self):
		for item in self.items:
			item.validate_cost_center(self.company)

	def validate_income_account(self):
		for item in self.get("items"):
			validate_account_head(item.idx, item.income_account, self.company, _("Income"))
			validate_account_is_not_party_account(item.idx, item.income_account, _("Income"))

	def before_save(self):
		self.set_paid_amount()
		self.set_account_for_mode_of_payment()

	def before_submit(self):
		self.add_remarks()
		if self.is_return:
			validate_credit_of_returns(self)
		if cint(self.is_created_using_pos):
			self.validate_mandatory_pos_fields()

	def on_submit(self):
		self.validate_pos_paid_amount()

		frappe.get_cached_doc("Authorization Control").validate_approving_authority(
			self.doctype, self.company, self.base_grand_total, self
		)

		self.check_prev_docstatus()

		if self.is_return and not self.update_billed_amount_in_sales_order:
			# NOTE status updating bypassed for is_return
			self.status_updater = []

		SalesTaxWithholding(self).on_submit()

		self.update_status_updater_args()
		self.update_prevdoc_status()

		self.update_billing_status_in_dn()
		self.clear_unallocated_mode_of_payments()

		# Updating stock ledger should always be called after updating prevdoc status,
		# because updating reserved qty in bin depends upon updated delivered qty in SO
		if self.update_stock == 1:
			for table_name in ["items", "packed_items"]:
				if not self.get(table_name):
					continue

				self.make_bundle_for_sales_purchase_return(table_name)
				self.make_bundle_using_old_serial_batch_fields(table_name)

			self.validate_standalone_serial_nos_customer()
			# reservations read the delivered serial and batch nos from the bundles
			self.make_packed_item_bundles()
			self.update_stock_reservation_entries()
			self.update_stock_ledger()
			self.validate_produced_serial_nos_against_reservation()

		self.split_asset_based_on_sale_qty()

		if not self.is_return:
			self.process_asset_depreciation()
		self.set_asset_disposal_values()

		# this sequence because outstanding may get -ve
		self.make_gl_entries()

		if self.is_return:
			# the regain entries need the asset value before the disposal depreciation is reversed
			self.process_asset_depreciation()

		if self.update_stock == 1:
			self.repost_future_sle_and_gle()
			self.update_pick_list_status()
			self.update_project_consumed_material_cost()

		if not self.is_return:
			self.update_billing_status_for_zero_amount_refdoc("Delivery Note")
			self.update_billing_status_for_zero_amount_refdoc("Sales Order")
			if self.is_opening != "Yes":
				self.check_credit_limit()
				self.check_overdue_billing_threshold()

		if cint(self.is_pos) != 1 and not self.is_return:
			self.update_against_document_in_jv()

		self.update_time_sheet(None if (self.is_return and self.return_against) else self.name)

		if frappe.get_single_value("Selling Settings", "sales_update_frequency") == "Each Transaction":
			update_company_current_month_sales(self.company)
			self.update_project()
		update_linked_doc(self.doctype, self.name, self.inter_company_invoice_reference)

		if self.coupon_code and self.counts_coupon_use():
			update_coupon_code_count(self.coupon_code, "used")

		# create the loyalty point ledger entry if the customer is enrolled in any loyalty program
		if (
			not self.is_return
			and not self.is_consolidated
			and self.loyalty_program
			and not self.dont_create_loyalty_points
		):
			self.make_loyalty_point_entry()
		elif self.is_return and self.return_against and not self.is_consolidated and self.loyalty_program:
			against_si_doc = frappe.get_doc("Sales Invoice", self.return_against)
			against_si_doc.delete_loyalty_point_entry()
			against_si_doc.make_loyalty_point_entry()
		if self.redeem_loyalty_points and not self.is_consolidated and self.loyalty_points:
			self.apply_loyalty_points()

		self.process_common_party_accounting()
		self.update_billed_qty_in_scio()

		if self.is_return and self.return_against:
			frappe.get_doc(self.doctype, self.return_against).set_status(update=True)

	def validate_pos_return(self):
		if self.is_consolidated:
			# pos return is already validated in pos invoice
			return

		if self.is_pos and self.is_return:
			total_amount_in_payments = 0
			for payment in self.payments:
				total_amount_in_payments += payment.amount
			invoice_total = self.rounded_total or self.grand_total
			if total_amount_in_payments < invoice_total:
				frappe.throw(_("Total payments amount can't be greater than {}").format(-invoice_total))

	def validate_pos_paid_amount(self):
		if len(self.payments) == 0 and self.is_pos and flt(self.grand_total) > 0:
			frappe.throw(_("At least one mode of payment is required for POS invoice."))

	def check_if_consolidated_invoice(self):
		# since POS Invoice extends Sales Invoice, we explicitly check if doctype is Sales Invoice
		if self.doctype == "Sales Invoice" and self.is_consolidated:
			pos_closing_entry = self.get_pos_closing_entry_of_consolidated_invoice()
			if pos_closing_entry:
				msg = _("To cancel a {} you need to cancel the POS Closing Entry {}.").format(
					frappe.bold(_("Consolidated Sales Invoice")),
					get_link_to_form("POS Closing Entry", pos_closing_entry),
				)
				frappe.throw(msg, title=_("Not Allowed"))

	def get_pos_closing_entry_of_consolidated_invoice(self):
		merge_log = frappe.qb.DocType("POS Invoice Merge Log")
		query = frappe.qb.from_(merge_log).select(merge_log.pos_closing_entry).limit(1)

		if self.is_return:
			merge_log_item = frappe.qb.DocType("POS Invoice Reference")
			pos_invoice = frappe.qb.DocType("POS Invoice")
			query = (
				query.join(merge_log_item)
				.on(merge_log_item.parent == merge_log.name)
				.join(pos_invoice)
				.on(pos_invoice.name == merge_log_item.pos_invoice)
				.where(pos_invoice.consolidated_invoice == self.name)
			)
		else:
			query = query.where(merge_log.consolidated_invoice == self.name)

		result = query.where(
			merge_log.pos_closing_entry.isnotnull() & (merge_log.pos_closing_entry != "")
		).run()
		return result[0][0] if result else None

	def check_if_created_using_pos_and_pos_closing_entry_generated(self):
		if self.doctype == "Sales Invoice" and self.is_created_using_pos and self.pos_closing_entry:
			pos_closing_entry_docstatus = frappe.db.get_value(
				"POS Closing Entry", self.pos_closing_entry, "docstatus"
			)
			if pos_closing_entry_docstatus == 1:
				frappe.throw(
					msg=_("To cancel this Sales Invoice you need to cancel the POS Closing Entry {}.").format(
						get_link_to_form("POS Closing Entry", self.pos_closing_entry)
					),
					title=_("Not Allowed"),
				)

	def before_cancel(self):
		validate_deferred_revenue_return_cancellation(self)
		# check if generated via POS and already included in POS Closing Entry
		self.check_if_created_using_pos_and_pos_closing_entry_generated()
		self.check_if_consolidated_invoice()

		super().before_cancel()
		self.update_time_sheet(self.return_against if (self.is_return and self.return_against) else None)

	def on_cancel(self):
		check_if_return_invoice_linked_with_payment_entry(self)

		super().on_cancel()

		self.check_sales_order_on_hold_or_close("sales_order")

		if self.is_return and not self.update_billed_amount_in_sales_order:
			# NOTE status updating bypassed for is_return
			self.status_updater = []

		self.update_status_updater_args()
		self.update_prevdoc_status()
		self.update_billing_status_in_dn()

		if not self.is_return:
			self.update_billing_status_for_zero_amount_refdoc("Delivery Note")
			self.update_billing_status_for_zero_amount_refdoc("Sales Order")

		# Updating stock ledger should always be called after updating prevdoc status,
		# because updating reserved qty in bin depends upon updated delivered qty in SO
		SalesTaxWithholding(self).on_cancel()
		if self.update_stock == 1:
			self.update_stock_ledger()

		self.process_asset_depreciation()

		self.make_gl_entries_on_cancel()

		if self.update_stock == 1:
			self.update_stock_reservation_entries()
			self.repost_future_sle_and_gle()
			self.update_pick_list_status()
			self.update_project_consumed_material_cost()

		self.db_set("status", "Cancelled")

		if self.coupon_code and self.counts_coupon_use():
			update_coupon_code_count(self.coupon_code, "cancelled")

		if frappe.get_single_value("Selling Settings", "sales_update_frequency") == "Each Transaction":
			update_company_current_month_sales(self.company)
			self.update_project()
		if not self.is_return and not self.is_consolidated and self.loyalty_program:
			self.delete_loyalty_point_entry()
		elif self.is_return and self.return_against and not self.is_consolidated and self.loyalty_program:
			against_si_doc = frappe.get_doc("Sales Invoice", self.return_against)
			against_si_doc.delete_loyalty_point_entry()
			against_si_doc.make_loyalty_point_entry()

		unlink_inter_company_doc(self.doctype, self.name, self.inter_company_invoice_reference)

		self.unlink_sales_invoice_from_timesheets()
		self.ignore_linked_doctypes = (
			"GL Entry",
			"Stock Ledger Entry",
			"Repost Item Valuation",
			"Repost Payment Ledger",
			"Repost Payment Ledger Items",
			"Repost Accounting Ledger",
			"Repost Accounting Ledger Items",
			"Unreconcile Payment",
			"Unreconcile Payment Entries",
			"Payment Ledger Entry",
			"Serial and Batch Bundle",
			"Quality Inspection",
			"Tax Withholding Entry",
		)

		self.delete_auto_created_batches()

		if (
			self.doctype == "Sales Invoice"
			and self.is_pos
			and self.is_return
			and self.is_created_using_pos
			and not self.pos_closing_entry
		):
			self.cancel_pos_invoice_credit_note_generated_during_sales_invoice_mode()

		self.update_billed_qty_in_scio()

		if self.is_return and self.return_against:
			frappe.get_doc(self.doctype, self.return_against).set_status(update=True)

	def update_status_updater_args(self):
		if not cint(self.update_stock):
			return

		self.status_updater.extend(
			[
				{
					"source_dt": "Sales Invoice Item",
					"target_dt": "Sales Order Item",
					"target_parent_dt": "Sales Order",
					"target_parent_field": "per_delivered",
					"target_field": "delivered_qty",
					"target_ref_field": "qty",
					"source_field": "qty * conversion_factor",
					"target_conversion_factor": "conversion_factor",
					"join_field": "so_detail",
					"percent_join_field": "sales_order",
					"status_field": "delivery_status",
					"keyword": "Delivered",
					"second_source_dt": "Delivery Note Item",
					"second_source_field": "qty * conversion_factor",
					"second_join_field": "so_detail",
					"overflow_type": "delivery",
					"extra_cond": """ and exists(select name from `tabSales Invoice`
					where name=`tabSales Invoice Item`.parent and update_stock = 1)""",
				},
				{
					"source_dt": "Sales Invoice Item",
					"target_dt": "Pick List Item",
					"join_field": "pick_list_item",
					"target_field": "delivered_qty",
					"target_parent_dt": "Pick List",
					"target_parent_field": "per_delivered",
					"target_ref_field": "picked_qty",
					"source_field": "stock_qty",
					"percent_join_field": "against_pick_list",
					"status_field": "delivery_status",
					"keyword": "Delivered",
					"second_source_dt": "Delivery Note Item",
					"second_source_field": "stock_qty",
					"second_join_field": "pick_list_item",
					"extra_cond": """ and exists(select name from `tabSales Invoice`
					where name=`tabSales Invoice Item`.parent and update_stock = 1)""",
				},
			]
		)

		if not cint(self.is_return):
			return

		self.status_updater.append(
			{
				"source_dt": "Sales Invoice Item",
				"target_dt": "Sales Order Item",
				"join_field": "so_detail",
				"target_field": "returned_qty",
				"target_parent_dt": "Sales Order",
				"source_field": "-1 * qty * conversion_factor",
				"target_conversion_factor": "conversion_factor",
				"second_source_dt": "Delivery Note Item",
				"second_source_field": "-1 * qty * conversion_factor",
				"second_join_field": "so_detail",
				"extra_cond": """ and exists (select name from `tabSales Invoice` where name=`tabSales Invoice Item`.parent and update_stock=1 and is_return=1)""",
				"second_source_extra_cond": """ and exists (select name from `tabDelivery Note` where name=`tabDelivery Note Item`.parent and is_return=1)""",
			}
		)

	def check_credit_limit(self):
		from erpnext.selling.doctype.customer.customer import (
			check_credit_limit,
			is_sales_order_credit_check_bypassed,
		)

		validate_against_credit_limit = False
		bypass_credit_limit_check_at_sales_order = is_sales_order_credit_check_bypassed(
			self.customer, self.company
		)

		if bypass_credit_limit_check_at_sales_order:
			validate_against_credit_limit = True

		for d in self.get("items"):
			if not (d.sales_order or d.delivery_note):
				validate_against_credit_limit = True
				break
		if validate_against_credit_limit:
			check_credit_limit(self.customer, self.company, bypass_credit_limit_check_at_sales_order)

	def unlink_sales_invoice_from_timesheets(self):
		for row in self.timesheets:
			timesheet = frappe.get_doc("Timesheet", row.time_sheet)
			timesheet.unlink_sales_invoice(self.name)
			timesheet.flags.ignore_validate_update_after_submit = True
			timesheet.db_update_all()

	def cancel_pos_invoice_credit_note_generated_during_sales_invoice_mode(self):
		pos_invoices = frappe.get_all(
			"POS Invoice", filters={"consolidated_invoice": self.name}, pluck="name"
		)
		if pos_invoices:
			for pos_invoice in pos_invoices:
				pos_invoice_doc = frappe.get_doc("POS Invoice", pos_invoice)
				pos_invoice_doc.cancel()

	def check_overdue_billing_threshold(self):
		from erpnext.selling.doctype.customer.customer import check_overdue_billing_threshold

		check_overdue_billing_threshold(self.customer, self.company)

	@frappe.whitelist()
	def set_missing_values(self, for_validate=False):
		pos = self.set_pos_fields(for_validate)

		if not self.debit_to:
			self.debit_to = get_party_account("Customer", self.customer, self.company)
			self.party_account_currency = frappe.db.get_value(
				"Account", self.debit_to, "account_currency", cache=True
			)
		if not self.due_date and self.customer:
			self.due_date = get_due_date(
				self.posting_date,
				"Customer",
				self.customer,
				self.company,
				template_name=self.payment_terms_template,
			)

		super().set_missing_values(for_validate)

		print_format = pos.get("print_format") if pos else None
		if not print_format and not cint(frappe.db.get_value("Print Format", "POS Invoice", "disabled")):
			print_format = "POS Invoice"

		if pos:
			return {
				"print_format": print_format,
				"allow_edit_rate": pos.get("allow_user_to_edit_rate"),
				"allow_edit_discount": pos.get("allow_user_to_edit_discount"),
				"utm_source": pos.get("utm_source"),
				"utm_campaign": pos.get("utm_campaign"),
				"utm_medium": pos.get("utm_medium"),
				"allow_print_before_pay": pos.get("allow_print_before_pay"),
				"set_default_payment": pos.get("set_grand_total_to_default_mop", 1),
			}

	def refresh_subscription_status(self):
		if self.get("subscription"):
			refresh_subscription_status(self.subscription)

	@frappe.whitelist()
	def reset_mode_of_payments(self):
		if self.pos_profile:
			pos_profile = frappe.get_cached_doc("POS Profile", self.pos_profile)
			update_multi_mode_option(self, pos_profile)
			self.paid_amount = 0

	def update_time_sheet(self, sales_invoice):
		for d in self.timesheets:
			if d.time_sheet:
				timesheet = frappe.get_doc("Timesheet", d.time_sheet)
				self.update_time_sheet_detail(timesheet, d, sales_invoice)
				timesheet.calculate_total_amounts()
				timesheet.calculate_percentage_billed()
				timesheet.flags.ignore_validate_update_after_submit = True
				timesheet.set_status()
				timesheet.db_update_all()

	def update_billed_qty_in_scio(self):
		table = frappe.qb.DocType("Subcontracting Inward Order Received Item")
		sign = 1 if self._action == "submit" else -1
		data = {name: sign * qty for name, qty in self.get_scio_self_rm_stock_qty().items()}

		if data:
			case_expr = Case()
			for name, qty in data.items():
				case_expr = case_expr.when(table.name == name, table.billed_qty + qty)
			frappe.qb.update(table).set(table.billed_qty, case_expr).where(
				(table.name.isin(list(data.keys()))) & (table.docstatus == 1)
			).run()

	def get_scio_self_rm_stock_qty(self):
		stock_qty = defaultdict(float)
		for item in self.items:
			if item.scio_detail:
				stock_qty[item.scio_detail] += flt(item.stock_qty)
		return stock_qty

	def update_time_sheet_detail(self, timesheet, args, sales_invoice):
		for data in timesheet.time_logs:
			if (
				(self.project and args.timesheet_detail == data.name)
				or (not self.project and not data.sales_invoice and args.timesheet_detail == data.name)
				or (
					not sales_invoice
					and data.sales_invoice == self.name
					and args.timesheet_detail == data.name
				)
				or (
					self.is_return
					and self.return_against
					and data.sales_invoice
					and data.sales_invoice == self.return_against
					and not sales_invoice
					and args.timesheet_detail == data.name
				)
			):
				data.sales_invoice = sales_invoice

	def on_update_after_submit(self):
		fields_to_check = [
			"additional_discount_account",
			"cash_bank_account",
			"account_for_change_amount",
			"write_off_account",
			"loyalty_redemption_account",
			"unrealized_profit_loss_account",
			"is_opening",
		]
		child_tables = {
			"items": ("income_account", "expense_account", "discount_account"),
			"taxes": ("account_head",),
		}
		needs_repost = self.check_if_fields_updated(fields_to_check, child_tables)
		if needs_repost:
			self.validate_for_repost()
			self.repost_accounting_entries()

	def set_paid_amount(self):
		paid_amount = 0.0
		base_paid_amount = 0.0

		if not cint(self.is_pos) and self.is_return:
			self.set("payments", [])
			self.paid_amount = paid_amount
			self.base_paid_amount = base_paid_amount
			return

		for data in self.payments:
			data.base_amount = flt(data.amount * self.conversion_rate, self.precision("base_paid_amount"))
			paid_amount += data.amount
			base_paid_amount += data.base_amount

		if self.redeem_loyalty_points and self.loyalty_amount:
			base_paid_amount += flt(self.loyalty_amount)
			paid_amount += flt(self.loyalty_amount) / flt(self.conversion_rate)

		self.paid_amount = flt(paid_amount, self.precision("paid_amount"))
		self.base_paid_amount = flt(base_paid_amount, self.precision("base_paid_amount"))

	@frappe.whitelist()
	def set_account_for_mode_of_payment(self):
		for payment in self.payments:
			payment.account = get_mode_of_payment_account(payment.mode_of_payment, self.company).get(
				"account"
			)

	def validate_time_sheets_are_submitted(self):
		# Note: This validation is skipped for return invoices
		# to allow returns to reference already-billed timesheet details
		listed = set()
		for data in self.timesheets:
			if data.timesheet_detail in listed:
				frappe.throw(
					_("Row {0}: The same time log of Timesheet {1} is added more than once").format(
						data.idx, frappe.bold(data.time_sheet)
					)
				)

			# Handle invoice duplication
			if data.time_sheet and data.timesheet_detail:
				listed.add(data.timesheet_detail)
				if sales_invoice := frappe.db.get_value(
					"Timesheet Detail", data.timesheet_detail, "sales_invoice"
				):
					frappe.throw(
						_("Row {0}: Sales Invoice {1} is already created for {2}").format(
							data.idx, frappe.bold(sales_invoice), frappe.bold(data.time_sheet)
						)
					)

			if data.time_sheet:
				status, customer = frappe.db.get_value("Timesheet", data.time_sheet, ["status", "customer"])
				if status not in ["Submitted", "Payslip", "Partially Billed", "Billed"]:
					frappe.throw(
						_("Timesheet {0} cannot be invoiced in its current state").format(data.time_sheet)
					)
				if customer and customer != self.customer:
					frappe.throw(
						_("Row {0}: Timesheet {1} belongs to Customer {2}").format(
							data.idx, frappe.bold(data.time_sheet), frappe.bold(customer)
						)
					)

	def set_pos_fields(self, for_validate=False):
		"""Set retail related fields from POS Profiles"""
		if cint(self.is_pos) != 1:
			return

		if not self.account_for_change_amount:
			self.account_for_change_amount = frappe.get_cached_value(
				"Company", self.company, "default_cash_account"
			)

		from erpnext.stock.get_item_details import (
			ItemDetailsCtx,
			get_pos_profile,
			get_pos_profile_item_details_,
		)

		if not self.pos_profile and not self.flags.ignore_pos_profile:
			pos_profile = get_pos_profile(self.company) or {}
			if not pos_profile:
				return
			self.pos_profile = pos_profile.get("name")

		pos = {}
		if self.pos_profile:
			pos = frappe.get_doc("POS Profile", self.pos_profile)

		if pos:
			if not for_validate:
				update_multi_mode_option(self, pos)
				self.tax_category = pos.get("tax_category")

			if not for_validate and not self.customer:
				self.customer = pos.customer

			if not for_validate:
				self.ignore_pricing_rule = pos.ignore_pricing_rule

			if pos.get("account_for_change_amount"):
				self.account_for_change_amount = pos.get("account_for_change_amount")

			previous_currency = self.currency
			for fieldname in (
				"currency",
				"letter_head",
				"tc_name",
				"company",
				"select_print_heading",
				"write_off_account",
				"taxes_and_charges",
				"write_off_cost_center",
				"apply_discount_on",
				"cost_center",
			):
				if (not for_validate) or (for_validate and not self.get(fieldname)):
					self.set(fieldname, pos.get(fieldname))
			if self.currency != previous_currency:
				self.conversion_rate = 0

			if pos.get("company_address"):
				self.company_address = pos.get("company_address")

			if self.customer:
				customer_price_list, customer_group = frappe.get_value(
					"Customer", self.customer, ["default_price_list", "customer_group"]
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
				self.set("selling_price_list", selling_price_list)

			# set pos values in items
			for item in self.get("items"):
				if item.get("item_code"):
					profile_details = get_pos_profile_item_details_(
						ItemDetailsCtx(item.as_dict()), pos, pos, update_data=True
					)
					for fname, val in profile_details.items():
						if (not for_validate) or (for_validate and not item.get(fname)):
							item.set(fname, val)

			if not for_validate:
				dn_flag = any(d.get("dn_detail") for d in self.get("items"))
				self.update_stock = 0 if dn_flag else cint(pos.get("update_stock"))

			# fetch terms
			if self.tc_name and not self.terms:
				self.terms = frappe.db.get_value("Terms and Conditions", self.tc_name, "terms")

			# fetch charges
			if self.taxes_and_charges and not len(self.get("taxes")):
				self.set_taxes()

		return pos

	def get_company_abbr(self):
		return frappe.db.sql("select abbr from tabCompany where name=%s", self.company)[0][0]

	def validate_debit_to_acc(self):
		if not self.debit_to:
			self.debit_to = get_party_account("Customer", self.customer, self.company)
			if not self.debit_to:
				self.raise_missing_debit_credit_account_error("Customer", self.customer)

		account = frappe.get_cached_value(
			"Account", self.debit_to, ["account_type", "report_type", "account_currency"], as_dict=True
		)

		if not account:
			frappe.throw(_("Debit To is required"), title=_("Account Missing"))

		if account.report_type != "Balance Sheet":
			msg = (
				_("Please ensure {} account is a Balance Sheet account.").format(frappe.bold(_("Debit To")))
				+ " "
			)
			msg += _(
				"You can change the parent account to a Balance Sheet account or select a different account."
			)
			frappe.throw(msg, title=_("Invalid Account"))

		if self.customer and account.account_type != "Receivable":
			msg = (
				_("Please ensure {} account {} is a Receivable account.").format(
					frappe.bold(_("Debit To")), frappe.bold(self.debit_to)
				)
				+ " "
			)
			msg += _("Change the account type to Receivable or select a different account.")
			frappe.throw(msg, title=_("Invalid Account"))

		self.party_account_currency = account.account_currency

	def clear_unallocated_mode_of_payments(self):
		self.set("payments", self.get("payments", {"amount": ["not in", [0, None, ""]]}))

		frappe.db.sql(
			"""delete from `tabSales Invoice Payment` where parent = %s
			and amount = 0""",
			self.name,
		)

	def validate_with_previous_doc(self):
		super().validate_with_previous_doc(
			{
				"Sales Order": {
					"ref_dn_field": "sales_order",
					"compare_fields": [
						["customer", "="],
						["company", "="],
						["project", "="],
						["currency", "="],
					],
				},
				"Sales Order Item": {
					"ref_dn_field": "so_detail",
					"compare_fields": [["item_code", "="], ["uom", "="], ["conversion_factor", "="]],
					"is_child_table": True,
					"allow_duplicate_prev_row_id": True,
				},
				"Delivery Note": {
					"ref_dn_field": "delivery_note",
					"compare_fields": [
						["customer", "="],
						["company", "="],
						["project", "="],
						["currency", "="],
					],
				},
				"Delivery Note Item": {
					"ref_dn_field": "dn_detail",
					"compare_fields": [["item_code", "="], ["uom", "="], ["conversion_factor", "="]],
					"is_child_table": True,
					"allow_duplicate_prev_row_id": True,
				},
			}
		)

		if (
			cint(frappe.get_single_value("Selling Settings", "maintain_same_sales_rate"))
			and not self.is_return
		):
			self.validate_rate_with_reference_doc(
				[["Sales Order", "sales_order", "so_detail"], ["Delivery Note", "delivery_note", "dn_detail"]]
			)

	def clear_stale_cash_discount(self):
		# the form only hides this flag when the discount moves off Grand Total
		if self.apply_discount_on != "Grand Total":
			self.is_cash_or_non_trade_discount = 0

	def unlink_rate_adjustment_from_orders(self):
		"""A rate adjustment re-prices billed rows, so it must not bill their orders or delivery notes again."""
		if not self.is_debit_note or self.is_return:
			return

		self.set_po_nos(for_validate=True)
		self.has_subcontracted = 0
		for d in self.items:
			d.sales_order = d.so_detail = d.delivery_note = d.dn_detail = d.scio_detail = None

	def validate_closed_delivery_notes(self):
		delivery_notes = {d.delivery_note for d in self.items if d.delivery_note}
		if self.is_return or not delivery_notes:
			return

		if closed := frappe.get_all(
			"Delivery Note", filters={"name": ("in", list(delivery_notes)), "status": "Closed"}, pluck="name"
		):
			frappe.throw(
				_("Delivery Note {0} is closed and cannot be invoiced").format(
					", ".join(frappe.bold(name) for name in closed)
				)
			)

	def validate_delivery_note_rows_billed_by_invoice(self):
		dn_details = [d.dn_detail for d in self.items if d.dn_detail]
		if self.is_return or not dn_details:
			return

		billing_invoices = frappe._dict(
			frappe.get_all(
				"Delivery Note Item",
				filters={"name": ("in", dn_details), "against_sales_invoice": ("is", "set")},
				fields=["name", "against_sales_invoice"],
				as_list=True,
			)
		)
		for d in self.items:
			invoice = billing_invoices.get(d.dn_detail)
			if invoice and invoice != self.name:
				frappe.throw(
					_(
						"Row #{0}: Delivery Note {1} was created from Sales Invoice {2}, which already bills it"
					).format(d.idx, frappe.bold(d.delivery_note), get_link_to_form("Sales Invoice", invoice))
				)

	def set_against_income_account(self):
		"""Set against account for debit to account"""
		against_acc = []
		for d in self.get("items"):
			if d.income_account and d.income_account not in against_acc:
				against_acc.append(d.income_account)
		self.against_income_account = ",".join(against_acc)

	def force_set_against_income_account(self):
		self.set_against_income_account()
		frappe.db.set_value(self.doctype, self.name, "against_income_account", self.against_income_account)

	def add_remarks(self):
		if not self.remarks:
			if self.po_no:
				self.remarks = _("Against Customer Order {0}").format(self.po_no)
				if self.po_date:
					self.remarks += " " + _("dated {0}").format(formatdate(self.po_date))

	def validate_auto_set_posting_time(self):
		# Don't auto set the posting date and time if invoice is amended
		if self.is_new() and self.amended_from:
			self.set_posting_time = 1

		self.validate_posting_time()

	def so_dn_required(self):
		"""check in manage account if sales order / delivery note required or not."""
		if self.is_return:
			return

		prev_doc_field_map = {
			"Sales Order": ["so_required", "is_pos"],
			"Delivery Note": ["dn_required", "update_stock"],
		}
		for key, value in prev_doc_field_map.items():
			if frappe.get_single_value("Selling Settings", value[0]) == "Yes":
				if frappe.get_value("Customer", self.customer, value[0]):
					continue

				no_dn_rows = self.get_rows_without_delivery_note() if key == "Delivery Note" else set()

				for d in self.get("items"):
					if d.so_detail in no_dn_rows:
						continue
					if d.item_code and not d.get(key.lower().replace(" ", "_")) and not self.get(value[1]):
						msgprint(
							_("{0} is mandatory for Item {1}").format(key, d.item_code), raise_exception=1
						)

	def get_rows_without_delivery_note(self):
		"""Sales Order rows that never reach a Delivery Note: drop-ship rows."""
		so_details = [d.so_detail for d in self.get("items") if d.so_detail]
		if not so_details:
			return set()
		return set(
			frappe.get_all(
				"Sales Order Item",
				filters={"name": ("in", so_details), "delivered_by_supplier": 1},
				pluck="name",
			)
		)

	def validate_proj_cust(self):
		"""check for does customer belong to same project as entered.."""
		if self.project and self.customer:
			res = frappe.db.sql(
				"""select name from `tabProject`
				where name = %s and (customer = %s or customer is null or customer = '')""",
				(self.project, self.customer),
			)
			if not res:
				throw(_("Customer {0} does not belong to project {1}").format(self.customer, self.project))

	def validate_pos(self):
		# Consolidation posts payments already accepted on submitted POS invoices.
		if not self.flags.is_consolidated:
			for payment in self.get("payments") or []:
				validate_enabled_mode_of_payment(payment.mode_of_payment)

		if self.is_return:
			invoice_total = self.rounded_total or self.grand_total
			if abs(flt(self.paid_amount)) + abs(flt(self.write_off_amount)) - abs(
				flt(invoice_total)
			) > 1.0 / (10.0 ** (self.precision("grand_total") + 1.0)):
				frappe.throw(_("Paid amount + Write Off Amount can not be greater than Grand Total"))

	def validate_mandatory_pos_fields(self):
		if frappe.db.get_single_value("POS Settings", "invoice_type") != self.doctype or (
			self.doctype == "Sales Invoice" and self.flags.is_consolidated
		):
			return

		mandatory_fields = frappe.get_all(
			"POS Field",
			filters={"parent": "POS Settings", "parenttype": "POS Settings", "reqd": 1},
			fields=["fieldname", "label", "fieldtype"],
		)
		missing_fields = []
		for field in mandatory_fields:
			if field.fieldtype == "Check" or not self.meta.has_field(field.fieldname):
				continue

			value = self.get(field.fieldname)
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

	def validate_created_using_pos(self):
		if self.is_created_using_pos and not self.pos_profile:
			frappe.throw(_("POS Profile is mandatory to mark this invoice as POS Transaction."))

		self.invoice_type_in_pos = frappe.db.get_single_value("POS Settings", "invoice_type")
		if self.invoice_type_in_pos == "POS Invoice" and not self.is_return:
			frappe.throw(_("Transactions using Sales Invoice in POS are disabled."))

		self.validate_pos_opening_entry()

	def validate_full_payment(self):
		allow_partial_payment = frappe.db.get_value("POS Profile", self.pos_profile, "allow_partial_payment")
		invoice_total = flt(self.rounded_total) or flt(self.grand_total)

		if (
			self.docstatus == 1
			and not self.is_return
			and not allow_partial_payment
			and flt(flt(self.paid_amount) + flt(self.write_off_amount), self.precision("grand_total"))
			< invoice_total
		):
			frappe.throw(
				msg=_("Partial Payment in POS Transactions are not allowed."),
				exc=PartialPaymentValidationError,
			)

	def validate_pos_opening_entry(self):
		"""Require an open session matching the invoice's posting date."""
		opening_entries = frappe.get_all(
			"POS Opening Entry",
			fields=["name", "period_start_date"],
			filters={"pos_profile": self.pos_profile, "status": "Open"},
			order_by="period_start_date desc",
		)
		if not opening_entries:
			frappe.throw(
				title=_("POS Opening Entry Missing"),
				msg=_("No open POS Opening Entry found for POS Profile {0}.").format(
					frappe.bold(self.pos_profile)
				),
			)
		if len(opening_entries) > 1:
			frappe.throw(
				title=_("Multiple POS Opening Entry"),
				msg=_(
					"POS Profile - {0} has multiple open POS Opening Entries. Please close or cancel the existing entries before proceeding."
				).format(self.pos_profile),
			)
		opening_entry = opening_entries[0]
		if self.set_posting_time:
			posting_datetime = get_datetime(f"{self.posting_date} {self.posting_time or '00:00:00'}")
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

	def validate_warehouse(self):
		super().validate_warehouse()

		for d in self.get_item_list():
			if (
				not d.warehouse
				and d.item_code
				and frappe.get_cached_value("Item", d.item_code, "is_stock_item")
			):
				frappe.throw(_("Warehouse required for stock Item {0}").format(d.item_code))

	def validate_delivery_note(self):
		"""If items are linked with a delivery note, stock cannot be updated again."""
		if not cint(self.update_stock):
			return

		notes = [item.delivery_note for item in self.items if item.delivery_note]
		if notes:
			frappe.throw(
				_("Stock cannot be updated against the following Delivery Notes: {0}").format(
					comma_and(notes)
				),
			)

	def allow_write_off_only_on_pos(self):
		if not self.is_pos and self.write_off_account:
			self.write_off_account = None

	def validate_subcontracted_sales_order(self):
		if self.has_subcontracted:
			if [item for item in self.items if not item.sales_order and not item.scio_detail]:
				frappe.throw(
					_(
						"All items must be linked to a Sales Order or Subcontracting Inward Order for this Sales Invoice."
					)
				)
			if not all(
				frappe.get_all(
					"Sales Order",
					{"name": ["in", [item.sales_order for item in self.items if item.sales_order]]},
					pluck="is_subcontracted",
				)
			):
				frappe.throw(_("All linked Sales Orders must be subcontracted."))

	def validate_scio_self_rm_qty(self):
		self_rms = [item for item in self.items if item.scio_detail]
		if self_rms:
			stock_qty = self.get_scio_self_rm_stock_qty()
			table = frappe.qb.DocType("Subcontracting Inward Order Received Item")
			query = (
				frappe.qb.from_(table)
				.select(table.required_qty, table.consumed_qty, table.billed_qty, table.name)
				.where((table.docstatus == 1) & (table.name.isin(list(stock_qty))))
			)
			result = query.run(as_dict=True)
			data = {item.name: item for item in result}
			for item in self_rms:
				row = data.get(item.scio_detail)
				max_qty = max(row.required_qty, row.consumed_qty) - row.billed_qty
				if stock_qty[item.scio_detail] > max_qty:
					frappe.throw(
						_("Row #{0}: Stock quantity {1} ({2}) for item {3} cannot exceed {4}").format(
							item.idx,
							stock_qty[item.scio_detail],
							item.stock_uom,
							get_link_to_form("Item", item.item_code),
							frappe.bold(max_qty),
						)
					)

	def validate_write_off_account(self):
		if flt(self.write_off_amount) and not self.write_off_account:
			self.write_off_account = frappe.get_cached_value("Company", self.company, "write_off_account")

		if flt(self.write_off_amount) and not self.write_off_account:
			msgprint(_("Please enter Write Off Account"), raise_exception=1)

	def validate_account_for_change_amount(self):
		if flt(self.change_amount) and not self.account_for_change_amount:
			msgprint(_("Please enter Account for Change Amount"), raise_exception=1)

	def validate_dropship_item(self):
		"""If items are drop shipped, stock cannot be updated."""
		if not cint(self.update_stock):
			return

		if any(item.delivered_by_supplier for item in self.items):
			frappe.throw(
				_(
					"Stock cannot be updated because the invoice contains a drop shipping item. Please disable 'Update Stock' or remove the drop shipping item."
				),
			)

	def update_current_stock(self):
		bin_qty_map = get_bin_qty_map(self.items + self.packed_items)

		for item in self.items:
			if item.item_code and item.warehouse:
				bin_data = bin_qty_map.get((item.item_code, item.warehouse))
				item.actual_qty = bin_data.actual_qty if bin_data else 0

		for packed_item in self.packed_items:
			bin_data = bin_qty_map.get((packed_item.item_code, packed_item.warehouse))
			packed_item.actual_qty = bin_data.actual_qty if bin_data else 0
			packed_item.projected_qty = bin_data.projected_qty if bin_data else 0

	def update_packing_list(self):
		if cint(self.update_stock) == 1:
			from erpnext.stock.doctype.packed_item.packed_item import make_packing_list

			make_packing_list(self)
		else:
			self.set("packed_items", [])

	def set_billing_hours_and_amount(self):
		"""Fill rows from their time logs; a row without one gets its timesheet's unbilled logs."""
		if self.is_return:
			return

		pending = [
			row
			for row in self.timesheets
			if row.time_sheet and not (row.timesheet_detail and row.billing_hours and row.billing_amount)
		]
		unbilled_logs = {
			name: get_projectwise_timesheet_data(self.project, name)
			for name in {row.time_sheet for row in pending}
		}
		exchange_rates = {}
		for row in pending:
			if row.timesheet_detail:
				self.fill_from_time_log(row, unbilled_logs[row.time_sheet], exchange_rates)
			else:
				self.replace_with_time_logs(row, unbilled_logs[row.time_sheet], exchange_rates)

	def fill_from_time_log(self, row, time_logs: list, exchange_rates: dict):
		if log := next((log for log in time_logs if log.name == row.timesheet_detail), None):
			row.billing_hours = row.billing_hours or log.billing_hours
			row.billing_amount = row.billing_amount or self.get_billing_amount(log, exchange_rates)

	def replace_with_time_logs(self, row, time_logs: list, exchange_rates: dict):
		listed = {d.timesheet_detail for d in self.timesheets}
		time_logs = [log for log in time_logs if log.name not in listed]
		if not time_logs:
			frappe.throw(
				_("Row {0}: Timesheet {1} has no unbilled billable time logs").format(
					row.idx, frappe.bold(row.time_sheet)
				)
			)

		if row.billing_amount:
			self.link_time_log(row, time_logs)
			return

		self.remove(row)
		for log in time_logs:
			self.append("timesheets", self.get_timesheet_row(log, exchange_rates))

	def link_time_log(self, row, time_logs: list):
		"""Bill a row's own amount against the only unbilled log of its timesheet."""
		if len(time_logs) > 1:
			frappe.throw(
				_("Row {0}: Select the time log of Timesheet {1} that this amount bills").format(
					row.idx, frappe.bold(row.time_sheet)
				)
			)

		row.timesheet_detail = time_logs[0].name
		row.billing_hours = row.billing_hours or time_logs[0].billing_hours

	def update_timesheet_billing_for_project(self):
		if (
			not self.is_return
			and not self.timesheets
			and self.project
			and self.has_value_changed("project")
			and self.is_auto_fetch_timesheet_enabled()
		):
			self.add_timesheet_data()
		else:
			self.calculate_billing_amount_for_timesheet()

	@frappe.whitelist()
	def is_auto_fetch_timesheet_enabled(self):
		return frappe.db.get_single_value("Projects Settings", "fetch_timesheet_in_sales_invoice")

	@frappe.whitelist()
	def add_timesheet_data(self):
		self.set("timesheets", [])
		if self.project:
			exchange_rates = {}
			for data in get_projectwise_timesheet_data(self.project, customer=self.customer):
				self.append("timesheets", self.get_timesheet_row(data, exchange_rates))

			self.calculate_billing_amount_for_timesheet()

	def get_timesheet_row(self, time_log, exchange_rates: dict) -> dict:
		return {
			"time_sheet": time_log.time_sheet,
			"billing_hours": time_log.billing_hours,
			"billing_amount": self.get_billing_amount(time_log, exchange_rates),
			"timesheet_detail": time_log.name,
			"activity_type": time_log.activity_type,
			"description": time_log.description,
			"from_time": time_log.from_time,
			"to_time": time_log.to_time,
			"project_name": time_log.project_name,
		}

	def get_billing_amount(self, time_log, exchange_rates: dict) -> float:
		"""Time log billing amount in the invoice currency; `exchange_rates` keeps each rate for the pass."""
		if not time_log.currency or time_log.currency == self.currency:
			return time_log.billing_amount

		if time_log.currency not in exchange_rates:
			exchange_rate = get_exchange_rate(time_log.currency, self.currency, self.posting_date)
			if not exchange_rate:
				frappe.throw(
					_(
						"Unable to find exchange rate for {0} to {1} for key date {2}. Please create a Currency Exchange record manually."
					).format(time_log.currency, self.currency, self.posting_date)
				)
			exchange_rates[time_log.currency] = exchange_rate

		return flt(time_log.billing_amount) * exchange_rates[time_log.currency]

	def calculate_billing_amount_for_timesheet(self):
		def timesheet_sum(field):
			return sum((ts.get(field) or 0.0) for ts in self.timesheets)

		self.total_billing_amount = timesheet_sum("billing_amount")
		self.total_billing_hours = timesheet_sum("billing_hours")

	def get_warehouse(self):
		user_pos_profile = frappe.db.sql(
			"""select name, warehouse from `tabPOS Profile`
			where ifnull(user,'') = %s and company = %s""",
			(frappe.session["user"], self.company),
		)
		warehouse = user_pos_profile[0][1] if user_pos_profile else None

		if not warehouse:
			global_pos_profile = frappe.db.sql(
				"""select name, warehouse from `tabPOS Profile`
				where (user is null or user = '') and company = %s""",
				self.company,
			)

			if global_pos_profile:
				warehouse = global_pos_profile[0][1]
			elif not user_pos_profile:
				msgprint(_("POS Profile required to make POS Entry"), raise_exception=True)

		return warehouse

	def set_income_account_for_fixed_assets(self):
		for item in self.items:
			item.set_income_account_for_fixed_asset(self.company)

	def check_prev_docstatus(self):
		for d in self.get("items"):
			if (
				d.sales_order
				and frappe.db.get_value("Sales Order", d.sales_order, "docstatus", cache=True) != 1
			):
				frappe.throw(_("Sales Order {0} is not submitted").format(d.sales_order))

			if (
				d.delivery_note
				and frappe.db.get_value("Delivery Note", d.delivery_note, "docstatus", cache=True) != 1
			):
				throw(_("Delivery Note {0} is not submitted").format(d.delivery_note))

	def split_asset_based_on_sale_qty(self):
		asset_qty_map = self.get_asset_qty()
		for asset, qty in asset_qty_map.items():
			if qty["actual_qty"] < qty["sale_qty"]:
				frappe.throw(
					_(
						"Sell quantity cannot exceed the asset quantity. Asset {0} has only {1} item(s)."
					).format(asset, qty["actual_qty"])
				)

			remaining_qty = qty["actual_qty"] - qty["sale_qty"]
			if remaining_qty > 0:
				split_asset(asset, remaining_qty)

	def get_asset_qty(self):
		asset_qty_map = {}

		assets = {row.asset for row in self.items if row.is_fixed_asset and row.asset}
		if not assets or self.is_return:
			return asset_qty_map

		asset_actual_qty = dict(
			frappe.db.get_all(
				"Asset",
				{"name": ["in", list(assets)]},
				["name", "asset_quantity"],
				as_list=True,
			)
		)
		for row in self.items:
			if row.is_fixed_asset and row.asset:
				actual_qty = asset_actual_qty.get(row.asset)
				if row.asset in asset_qty_map.keys():
					asset_qty_map[row.asset]["sale_qty"] += flt(row.qty)
				else:
					asset_qty_map.setdefault(
						row.asset,
						{
							"sale_qty": flt(row.qty),
							"actual_qty": flt(actual_qty),
						},
					)

		return asset_qty_map

	def process_asset_depreciation(self):
		if self.is_internal_transfer():
			return

		if (self.is_return and self.docstatus == 2) or (not self.is_return and self.docstatus == 1):
			self.depreciate_asset_on_sale()
		else:
			self.restore_asset()

		self.update_asset()

	def set_asset_disposal_values(self) -> None:
		"""Store the asset values the sale or return entries are built from, so a repost reproduces them."""
		if self.is_internal_transfer():
			return

		for item in self.get("items"):
			if item.is_fixed_asset and item.asset:
				asset = frappe.get_doc("Asset", item.asset)
				values = get_asset_disposal_values(asset, item.finance_book)
				item.db_set(
					{
						"asset_value_after_depreciation": values["value_after_depreciation"],
						"asset_gross_value": values["gross_asset_value"],
					}
				)

	def depreciate_asset_on_sale(self):
		"""
		Depreciate asset on sale or cancellation of return sales invoice
		"""
		disposal_date = self.get_disposal_date()
		for d in self.get("items"):
			if d.asset:
				asset = frappe.get_doc("Asset", d.asset)
				if asset.calculate_depreciation and asset.status != "Fully Depreciated":
					depreciate_asset(asset, disposal_date, self.get_note_for_asset_sale(asset))

	def get_note_for_asset_sale(self, asset):
		return _("This schedule was created when Asset {0} was {1} through Sales Invoice {2}.").format(
			get_link_to_form(asset.doctype, asset.name),
			_("returned") if self.is_return else _("sold"),
			get_link_to_form(self.doctype, self.get("name")),
		)

	def restore_asset(self):
		"""
		Restore asset on return or cancellation of original sales invoice
		"""

		for d in self.get("items"):
			if d.asset:
				asset = frappe.get_cached_doc("Asset", d.asset)
				if asset.calculate_depreciation:
					reverse_depreciation_entry_made_on_disposal(asset)

					note = self.get_note_for_asset_return(asset)
					reset_depreciation_schedule(asset, note)

	def get_note_for_asset_return(self, asset):
		asset_link = get_link_to_form(asset.doctype, asset.name)
		invoice_link = get_link_to_form(self.doctype, self.get("name"))
		if self.is_return:
			return _(
				"This schedule was created when Asset {0} was returned through Sales Invoice {1}."
			).format(asset_link, invoice_link)
		else:
			return _(
				"This schedule was created when Asset {0} was restored due to Sales Invoice {1} cancellation."
			).format(asset_link, invoice_link)

	def update_asset(self):
		"""
		Update asset status, disposal date and asset activity on sale or return sales invoice
		"""

		def _update_asset(asset, disposal_date, note, asset_status=None):
			asset.db_set("disposal_date", disposal_date)
			add_asset_activity(asset.name, note)
			asset.set_status(asset_status)

		disposal_date = self.get_disposal_date()
		for d in self.get("items"):
			if d.asset:
				asset = frappe.get_cached_doc("Asset", d.asset)

				if (self.is_return and self.docstatus == 1) or (not self.is_return and self.docstatus == 2):
					note = _("Asset returned") if self.is_return else _("Asset sold")
					asset_status, disposal_date = None, None
				else:
					note = _("Asset sold") if not self.is_return else _("Return invoice of asset cancelled")
					asset_status = "Sold"

				_update_asset(asset, disposal_date, note, asset_status)

	def get_disposal_date(self):
		if self.is_return:
			disposal_date = frappe.db.get_value("Sales Invoice", self.return_against, "posting_date")
		else:
			disposal_date = self.posting_date

		return disposal_date

	def make_gl_entries(self, gl_entries=None, from_repost=False):
		from erpnext.accounts.general_ledger import make_gl_entries, make_reverse_gl_entries

		auto_accounting_for_stock = erpnext.is_perpetual_inventory_enabled(self.company)
		if not gl_entries:
			gl_entries = self.get_gl_entries()

		if gl_entries:
			# if POS and amount is written off, updating outstanding amt after posting all gl entries
			update_outstanding = (
				"No"
				if (cint(self.is_pos) or self.write_off_account or cint(self.redeem_loyalty_points))
				else "Yes"
			)

			if self.docstatus == 1:
				make_gl_entries(
					gl_entries,
					update_outstanding=update_outstanding,
					merge_entries=False,
					from_repost=from_repost,
				)

				self.make_exchange_gain_loss_journal()
			elif self.docstatus == 2:
				make_reverse_gl_entries(voucher_type=self.doctype, voucher_no=self.name)

			if update_outstanding == "No":
				update_voucher_outstanding(
					voucher_type=self.doctype,
					voucher_no=self.return_against
					if cint(self.is_return) and self.return_against
					else self.name,
					account=self.debit_to,
					party_type="Customer",
					party=self.customer,
				)

		elif self.docstatus == 2 and cint(self.update_stock) and cint(auto_accounting_for_stock):
			make_reverse_gl_entries(voucher_type=self.doctype, voucher_no=self.name)

	def get_gl_entries(self, inventory_account_map=None):
		from erpnext.accounts.general_ledger import merge_similar_entries

		gl_entries = []
		deferred_return_items = self.get_deferred_return_items()

		self.make_customer_gl_entry(gl_entries)

		self.make_tax_gl_entries(gl_entries)
		self.make_internal_transfer_gl_entries(gl_entries)

		self.make_item_gl_entries(gl_entries, deferred_return_items)
		self.make_precision_loss_gl_entry(gl_entries)
		self.make_discount_gl_entries(gl_entries, deferred_return_items)

		gl_entries = make_regional_gl_entries(gl_entries, self)

		# merge gl entries before adding pos entries
		gl_entries = merge_similar_entries(gl_entries)

		self.make_loyalty_point_redemption_gle(gl_entries)
		self.make_pos_gl_entries(gl_entries)

		self.make_write_off_gl_entry(gl_entries)
		self.make_gle_for_rounding_adjustment(gl_entries)

		self.set_transaction_currency_and_rate_in_gl_map(gl_entries)
		return gl_entries

	def make_customer_gl_entry(self, gl_entries):
		# Checked both rounding_adjustment and rounded_total
		# because rounded_total had value even before introduction of posting GLE based on rounded total
		grand_total = (
			self.rounded_total if (self.rounding_adjustment and self.rounded_total) else self.grand_total
		)
		base_grand_total = flt(
			self.base_rounded_total
			if (self.base_rounding_adjustment and self.base_rounded_total)
			else self.base_grand_total,
			self.precision("base_grand_total"),
		)

		if grand_total and not self.is_internal_transfer():
			against_voucher = self.name
			if self.is_return and self.return_against and not self.update_outstanding_for_self:
				against_voucher = self.return_against

			# Did not use base_grand_total to book rounding loss gle
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": self.debit_to,
						"party_type": "Customer",
						"party": self.customer,
						"due_date": self.due_date,
						"against": self.against_income_account,
						"debit": base_grand_total,
						"debit_in_account_currency": base_grand_total
						if self.party_account_currency == self.company_currency
						else grand_total,
						"debit_in_transaction_currency": grand_total,
						"against_voucher": against_voucher,
						"against_voucher_type": self.doctype,
						"cost_center": self.cost_center,
						"project": self.project,
					},
					self.party_account_currency,
					item=self,
				)
			)

	def make_tax_gl_entries(self, gl_entries):
		enable_discount_accounting = cint(
			frappe.get_single_value("Selling Settings", "enable_discount_accounting")
		)

		for tax in self.get("taxes"):
			amount, base_amount = self.get_tax_amounts(tax, enable_discount_accounting)

			if flt(tax.base_tax_amount_after_discount_amount):
				account_currency = get_account_currency(tax.account_head)
				gl_entries.append(
					self.get_gl_dict(
						{
							"account": tax.account_head,
							"against": self.customer,
							"credit": flt(base_amount, tax.precision("tax_amount_after_discount_amount")),
							"credit_in_account_currency": (
								flt(base_amount, tax.precision("base_tax_amount_after_discount_amount"))
								if account_currency == self.company_currency
								else flt(amount, tax.precision("tax_amount_after_discount_amount"))
							),
							"credit_in_transaction_currency": flt(
								amount, tax.precision("tax_amount_after_discount_amount")
							),
							"cost_center": tax.cost_center,
						},
						account_currency,
						item=tax,
					)
				)

	def make_internal_transfer_gl_entries(self, gl_entries):
		if self.is_internal_transfer() and flt(self.base_total_taxes_and_charges):
			account_currency = get_account_currency(self.unrealized_profit_loss_account)
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": self.unrealized_profit_loss_account,
						"against": self.customer,
						"debit": flt(self.total_taxes_and_charges),
						"debit_in_account_currency": flt(self.base_total_taxes_and_charges),
						"debit_in_transaction_currency": flt(self.total_taxes_and_charges),
						"cost_center": self.cost_center,
					},
					account_currency,
					item=self,
				)
			)

	def make_item_gl_entries(self, gl_entries, deferred_return_items=None):
		# income account gl entries
		enable_discount_accounting = cint(
			frappe.get_single_value("Selling Settings", "enable_discount_accounting")
		)

		for item in self.get("items"):
			if (
				flt(item.base_net_amount, item.precision("base_net_amount"))
				or item.is_fixed_asset
				or enable_discount_accounting
			):
				# Do not book income for transfer within same company
				if self.is_internal_transfer():
					continue

				if item.is_fixed_asset and item.asset:
					self.get_gl_entries_for_fixed_asset(item, gl_entries)
				else:
					income_account = self.get_item_income_account(item, deferred_return_items)

					amount, base_amount = self.get_amount_and_base_amount(item, enable_discount_accounting)

					entries = [(income_account, amount, base_amount)]
					if (
						item.enable_deferred_revenue
						and income_account == item.deferred_revenue_account
						and flt(base_amount) != flt(item.base_net_amount)
						and not self.reverses_discount_in_deferred_revenue(item, deferred_return_items)
					):
						# Deferred revenue recognises only the net amount; the discount added back is income
						entries = [
							(income_account, item.net_amount, item.base_net_amount),
							(
								item.income_account,
								amount - item.net_amount,
								base_amount - item.base_net_amount,
							),
						]

					for account, amount, base_amount in entries:
						account_currency = get_account_currency(account)
						gl_entries.append(
							self.get_gl_dict(
								{
									"account": account,
									"voucher_detail_no": item.name
									if self.is_return and item.enable_deferred_revenue
									else None,
									"against": self.customer,
									"credit": flt(base_amount, item.precision("base_net_amount")),
									"credit_in_account_currency": (
										flt(base_amount, item.precision("base_net_amount"))
										if account_currency == self.company_currency
										else flt(amount, item.precision("net_amount"))
									),
									"credit_in_transaction_currency": flt(
										amount, item.precision("net_amount")
									),
									"cost_center": item.cost_center,
									"project": item.project or self.project,
								},
								account_currency,
								item=item,
							)
						)

		# expense account gl entries
		if cint(self.update_stock) and erpnext.is_perpetual_inventory_enabled(self.company):
			gl_entries += super().get_gl_entries()

	def get_item_income_account(self, item, deferred_return_items=None):
		if not item.enable_deferred_revenue:
			return item.income_account
		if not self.is_return:
			return item.deferred_revenue_account
		if not self.return_against or not item.sales_invoice_item:
			return item.income_account

		if deferred_return_items is None:
			deferred_return_items = self.get_deferred_return_items()
		if item.name in deferred_return_items:
			return item.deferred_revenue_account
		return item.income_account

	def reverses_discount_in_deferred_revenue(self, item, deferred_return_items=None) -> bool:
		"""A return reverses the discount on the deferred revenue account when its original invoice
		booked the discount there, as invoices did before the discount went to the income account."""
		return bool(
			self.is_return
			and self.get_item_income_account(item, deferred_return_items) == item.deferred_revenue_account
			and item.deferred_revenue_account in self.get_deferred_accounts_with_discount()
		)

	def get_deferred_accounts_with_discount(self):
		"""Deferred revenue accounts the original invoice credited with more than its net amounts."""
		if hasattr(self, "_deferred_accounts_with_discount"):
			return self._deferred_accounts_with_discount

		self._deferred_accounts_with_discount = set()
		invoice = frappe.get_cached_doc("Sales Invoice", self.return_against)
		net_amounts = {}
		for item in invoice.items:
			if item.enable_deferred_revenue:
				account = item.deferred_revenue_account
				net_amounts[account] = net_amounts.get(account, 0) + flt(item.base_net_amount)
		if not net_amounts:
			return self._deferred_accounts_with_discount

		from frappe.query_builder.functions import Sum

		gle = frappe.qb.DocType("GL Entry")
		credits = (
			frappe.qb.from_(gle)
			.select(gle.account, Sum(gle.credit - gle.debit))
			.where(
				(gle.voucher_type == "Sales Invoice")
				& (gle.voucher_no == invoice.name)
				& (gle.is_cancelled == 0)
				& (gle.account.isin(list(net_amounts)))
			)
			.groupby(gle.account)
			.run()
		)
		precision = invoice.items[0].precision("base_net_amount")
		self._deferred_accounts_with_discount = {
			account for account, credit in credits if flt(credit - net_amounts[account], precision) > 0
		}
		return self._deferred_accounts_with_discount

	def get_deferred_return_items(self):
		if not self.is_return or not self.return_against:
			return set()

		items = [item for item in self.items if item.enable_deferred_revenue and item.sales_invoice_item]
		if not items:
			return set()

		frappe.db.get_value("Sales Invoice", self.return_against, "name", for_update=True)
		# Stock reposting composes entries before replacing the existing ledger.
		entries = {
			(entry.voucher_detail_no, entry.account)
			for entry in frappe.get_all(
				"GL Entry",
				filters={"voucher_type": "Sales Invoice", "voucher_no": self.name, "is_cancelled": 0},
				fields=["voucher_detail_no", "account"],
			)
		}
		deferred_items = {
			item.name for item in items if (item.name, item.deferred_revenue_account) in entries
		}
		items = [item for item in items if item.name not in deferred_items]
		if not items:
			return deferred_items

		invoice = frappe.get_cached_doc("Sales Invoice", self.return_against)
		original_names = {item.sales_invoice_item for item in items}
		original_items = {
			item.name: item
			for item in invoice.items
			if item.name in original_names and item.enable_deferred_revenue
		}
		booked_amounts = get_already_booked_amounts(invoice, list(original_items.values()))
		# Keep the existing treatment once recognition has started, including draft journals.
		for item in items:
			original_item = original_items.get(item.sales_invoice_item)
			if (
				original_item
				and original_item.deferred_revenue_account == item.deferred_revenue_account
				and not any(booked_amounts[original_item.name])
			):
				deferred_items.add(item.name)

		return deferred_items

	def get_gl_entries_for_fixed_asset(self, item, gl_entries):
		asset = frappe.get_cached_doc("Asset", item.asset)
		disposal_values = get_stored_asset_disposal_values(item)

		if self.is_return:
			fixed_asset_gl_entries = get_gl_entries_on_asset_regain(
				asset,
				item.base_net_amount,
				item.finance_book,
				self.get("doctype"),
				self.get("name"),
				self.get("posting_date"),
				disposal_values,
			)
		else:
			fixed_asset_gl_entries = get_gl_entries_on_asset_disposal(
				asset,
				item.base_net_amount,
				item.finance_book,
				self.get("doctype"),
				self.get("name"),
				self.get("posting_date"),
				disposal_values,
			)

		for gle in fixed_asset_gl_entries:
			gle["against"] = self.customer
			gl_entries.append(self.get_gl_dict(gle, item=item))

	@property
	def enable_discount_accounting(self):
		if not hasattr(self, "_enable_discount_accounting"):
			self._enable_discount_accounting = cint(
				frappe.get_single_value("Selling Settings", "enable_discount_accounting")
			)

		return self._enable_discount_accounting

	def make_loyalty_point_redemption_gle(self, gl_entries):
		if cint(self.redeem_loyalty_points and self.loyalty_points):
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": self.debit_to,
						"party_type": "Customer",
						"party": self.customer,
						"against": "Expense account - "
						+ cstr(self.loyalty_redemption_account)
						+ " for the Loyalty Program",
						"credit": self.loyalty_amount,
						"credit_in_transaction_currency": self.loyalty_amount,
						"against_voucher": self.return_against if cint(self.is_return) else self.name,
						"against_voucher_type": self.doctype,
						"cost_center": self.cost_center,
					},
					item=self,
				)
			)
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": self.loyalty_redemption_account,
						"cost_center": self.cost_center or self.loyalty_redemption_cost_center,
						"against": self.customer,
						"debit": self.loyalty_amount,
						"debit_in_transaction_currency": self.loyalty_amount,
						"remark": "Loyalty Points redeemed by the customer",
					},
					item=self,
				)
			)

	def make_pos_gl_entries(self, gl_entries):
		if cint(self.is_pos):
			change_payment = self.get_payment_to_net_change_from()

			for payment_mode in self.payments:
				base_amount = payment_mode.base_amount
				if payment_mode is change_payment:
					base_amount -= flt(self.base_change_amount)

				against_voucher = self.name
				if self.is_return and self.return_against and not self.update_outstanding_for_self:
					against_voucher = self.return_against

				if base_amount:
					# POS, make payment entries
					gl_entries.append(
						self.get_gl_dict(
							{
								"account": self.debit_to,
								"party_type": "Customer",
								"party": self.customer,
								"against": payment_mode.account,
								"credit": base_amount,
								"credit_in_account_currency": base_amount
								if self.party_account_currency == self.company_currency
								else payment_mode.amount,
								"credit_in_transaction_currency": payment_mode.amount,
								"against_voucher": against_voucher,
								"against_voucher_type": self.doctype,
								"cost_center": self.cost_center,
							},
							self.party_account_currency,
							item=self,
						)
					)

					payment_mode_account_currency = get_account_currency(payment_mode.account)
					gl_entries.append(
						self.get_gl_dict(
							{
								"account": payment_mode.account,
								"against": self.customer,
								"debit": base_amount,
								"debit_in_account_currency": base_amount
								if payment_mode_account_currency == self.company_currency
								else payment_mode.amount,
								"debit_in_transaction_currency": payment_mode.amount,
								"cost_center": self.cost_center,
							},
							payment_mode_account_currency,
							item=self,
						)
					)

			if not change_payment:
				gl_entries.extend(self.get_gle_for_change_amount())

	def get_payment_to_net_change_from(self):
		if cint(frappe.get_single_value("POS Settings", "post_change_gl_entries")):
			return None

		return next(
			(payment for payment in self.payments if payment.account == self.account_for_change_amount),
			None,
		)

	def get_gle_for_change_amount(self) -> list[dict]:
		if not self.change_amount:
			return []

		if not self.account_for_change_amount:
			frappe.throw(_("Please set Account for Change Amount"), title=_("Mandatory Field"))

		return [
			self.get_gl_dict(
				{
					"account": self.debit_to,
					"party_type": "Customer",
					"party": self.customer,
					"against": self.account_for_change_amount,
					"debit": flt(self.base_change_amount),
					"debit_in_account_currency": flt(self.base_change_amount)
					if self.party_account_currency == self.company_currency
					else flt(self.change_amount),
					"debit_in_transaction_currency": flt(self.change_amount),
					"against_voucher": self.return_against
					if cint(self.is_return) and self.return_against
					else self.name,
					"against_voucher_type": self.doctype,
					"cost_center": self.cost_center,
					"project": self.project,
				},
				self.party_account_currency,
				item=self,
			),
			self.get_gl_dict(
				{
					"account": self.account_for_change_amount,
					"against": self.customer,
					"credit": self.base_change_amount,
					"credit_in_transaction_currency": self.change_amount,
					"cost_center": self.cost_center,
				},
				item=self,
			),
		]

	def make_write_off_gl_entry(self, gl_entries):
		# write off entries, applicable if only pos
		if (
			self.is_pos
			and self.write_off_account
			and flt(self.write_off_amount, self.precision("write_off_amount"))
		):
			write_off_account_currency = get_account_currency(self.write_off_account)
			default_cost_center = frappe.get_cached_value("Company", self.company, "cost_center")

			gl_entries.append(
				self.get_gl_dict(
					{
						"account": self.debit_to,
						"party_type": "Customer",
						"party": self.customer,
						"against": self.write_off_account,
						"credit": flt(self.base_write_off_amount, self.precision("base_write_off_amount")),
						"credit_in_account_currency": (
							flt(self.base_write_off_amount, self.precision("base_write_off_amount"))
							if self.party_account_currency == self.company_currency
							else flt(self.write_off_amount, self.precision("write_off_amount"))
						),
						"credit_in_transaction_currency": flt(
							self.write_off_amount, self.precision("write_off_amount")
						),
						"against_voucher": self.return_against if cint(self.is_return) else self.name,
						"against_voucher_type": self.doctype,
						"cost_center": self.cost_center,
						"project": self.project,
					},
					self.party_account_currency,
					item=self,
				)
			)
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": self.write_off_account,
						"against": self.customer,
						"debit": flt(self.base_write_off_amount, self.precision("base_write_off_amount")),
						"debit_in_account_currency": (
							flt(self.base_write_off_amount, self.precision("base_write_off_amount"))
							if write_off_account_currency == self.company_currency
							else flt(self.write_off_amount, self.precision("write_off_amount"))
						),
						"debit_in_transaction_currency": flt(
							self.write_off_amount, self.precision("write_off_amount")
						),
						"cost_center": self.cost_center or self.write_off_cost_center or default_cost_center,
					},
					write_off_account_currency,
					item=self,
				)
			)

	def make_gle_for_rounding_adjustment(self, gl_entries):
		if (
			flt(self.rounding_adjustment, self.precision("rounding_adjustment"))
			and self.base_rounding_adjustment
			and not self.is_internal_transfer()
		):
			(
				round_off_account,
				round_off_cost_center,
				round_off_for_opening,
			) = get_round_off_account_and_cost_center(
				self.company, "Sales Invoice", self.name, self.use_company_roundoff_cost_center
			)

			if self.is_opening == "Yes" and self.rounding_adjustment:
				if not round_off_for_opening:
					frappe.throw(
						_(
							"Opening Invoice has rounding adjustment of {0}.<br><br> '{1}' account is required to post these values. Please set it in Company: {2}.<br><br> Or, '{3}' can be enabled to not post any rounding adjustment."
						).format(
							frappe.bold(self.rounding_adjustment),
							frappe.bold("Round Off for Opening"),
							get_link_to_form("Company", self.company),
							frappe.bold("Disable Rounded Total"),
						)
					)
				else:
					round_off_account = round_off_for_opening

			rounding_adjustment = flt(self.rounding_adjustment, self.precision("rounding_adjustment"))
			base_rounding_adjustment = flt(
				self.base_rounding_adjustment, self.precision("base_rounding_adjustment")
			)
			round_off_account_currency = get_account_currency(round_off_account)
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": round_off_account,
						"against": self.customer,
						"credit_in_account_currency": base_rounding_adjustment
						if round_off_account_currency == self.company_currency
						else rounding_adjustment,
						"credit_in_transaction_currency": rounding_adjustment,
						"credit": base_rounding_adjustment,
						"cost_center": round_off_cost_center
						if self.use_company_roundoff_cost_center
						else (self.cost_center or round_off_cost_center),
					},
					round_off_account_currency,
					item=self,
				)
			)

	def update_billing_status_in_dn(self, update_modified=True):
		if self.is_return and not self.update_billed_amount_in_delivery_note:
			return

		updated_delivery_notes = []

		SalesInvoiceItem = frappe.qb.DocType("Sales Invoice Item")
		from frappe.query_builder.functions import Coalesce, Sum

		for d in self.get("items"):
			if d.dn_detail:
				query = (
					frappe.qb.from_(SalesInvoiceItem)
					.select(Coalesce(Sum(SalesInvoiceItem.amount), 0))
					.where(SalesInvoiceItem.dn_detail == d.dn_detail)
					.where(SalesInvoiceItem.docstatus == 1)
				)

				res = query.run()
				billed_amt = res[0][0] if res else 0

				frappe.db.set_value(
					"Delivery Note Item",
					d.dn_detail,
					"billed_amt",
					billed_amt,
					update_modified=update_modified,
				)
				updated_delivery_notes.append(d.delivery_note)
			elif d.so_detail:
				updated_delivery_notes += update_billed_amount_based_on_so(d.so_detail, update_modified)

		updated_delivery_notes = set(updated_delivery_notes)
		for dn in updated_delivery_notes:
			frappe.get_doc("Delivery Note", dn).update_billing_percentage(
				update_modified=update_modified, reuse_doc=True
			)

		# Returns of all deliveries of a Sales Order row share the row's over-billed qty.
		so_details = [d.so_detail for d in self.items if d.so_detail]
		sibling_delivery_notes = frappe.get_all(
			"Delivery Note Item",
			filters={"so_detail": ("in", so_details), "docstatus": 1},
			pluck="parent",
			distinct=True,
		)
		update_billing_percentage_of_returns(
			updated_delivery_notes.union(sibling_delivery_notes), already_updated=updated_delivery_notes
		)

	def on_recurring(self, reference_doc, auto_repeat_doc):
		super().on_recurring(reference_doc, auto_repeat_doc)
		self.set("write_off_amount", reference_doc.get("write_off_amount"))
		self.po_no = reference_doc.po_no
		# The payment schedule is rebuilt from the template, relative to the new posting date.
		self.payment_terms_template = reference_doc.payment_terms_template
		self.due_date = None
		self.shift_service_dates(reference_doc, auto_repeat_doc)

	def update_project(self):
		unique_projects = list(set([d.project for d in self.get("items") if d.project]))
		if self.project and self.project not in unique_projects:
			unique_projects.append(self.project)

		for p in unique_projects:
			project = frappe.get_doc("Project", p)
			project.update_billed_amount()
			project.calculate_gross_margin()
			project.db_update()

	def verify_payment_amount_is_positive(self):
		for entry in self.payments:
			if entry.amount < 0:
				frappe.throw(_("Row #{0} (Payment Table): Amount must be positive").format(entry.idx))

	def verify_payment_amount_is_negative(self):
		for entry in self.payments:
			if entry.amount > 0:
				frappe.throw(_("Row #{0} (Payment Table): Amount must be negative").format(entry.idx))

	# collection of the loyalty points, create the ledger entry for that.
	def make_loyalty_point_entry(self):
		returned_amount = self.get_returned_amount()
		current_amount = flt(self.grand_total) - cint(self.loyalty_amount)
		eligible_amount = current_amount - returned_amount
		lp_details = get_loyalty_program_details_with_points(
			self.customer,
			company=self.company,
			current_transaction_amount=current_amount,
			loyalty_program=self.loyalty_program,
			expiry_date=self.posting_date,
			include_expired_entry=True,
		)
		if (
			lp_details
			and getdate(lp_details.from_date) <= getdate(self.posting_date)
			and (not lp_details.to_date or getdate(lp_details.to_date) >= getdate(self.posting_date))
		):
			collection_factor = lp_details.collection_factor if lp_details.collection_factor else 1.0
			points_earned = cint(eligible_amount / collection_factor)

			doc = frappe.get_doc(
				{
					"doctype": "Loyalty Point Entry",
					"company": self.company,
					"loyalty_program": lp_details.loyalty_program,
					"loyalty_program_tier": lp_details.tier_name,
					"customer": self.customer,
					"invoice_type": self.doctype,
					"invoice": self.name,
					"loyalty_points": points_earned,
					"purchase_amount": eligible_amount,
					"expiry_date": add_days(self.posting_date, lp_details.expiry_duration)
					if lp_details.expiry_duration
					else NO_EXPIRY_DATE,
					"posting_date": self.posting_date,
				}
			)
			doc.flags.ignore_permissions = 1
			doc.save()
			self.set_loyalty_program_tier()

	# valdite the redemption and then delete the loyalty points earned on cancel of the invoice
	def delete_loyalty_point_entry(self):
		lp_entry = frappe.db.sql(
			"select name from `tabLoyalty Point Entry` where invoice=%s", (self.name), as_dict=1
		)

		if not lp_entry:
			return
		against_lp_entry = frappe.db.sql(
			"""select name, invoice from `tabLoyalty Point Entry`
			where redeem_against=%s""",
			(lp_entry[0].name),
			as_dict=1,
		)
		if against_lp_entry:
			invoice_list = ", ".join([d.invoice for d in against_lp_entry])
			frappe.throw(
				_(
					"""{} can't be cancelled since the Loyalty Points earned has been redeemed. First cancel the {} No {}"""
				).format(self.doctype, self.doctype, invoice_list)
			)
		else:
			frappe.db.sql("""delete from `tabLoyalty Point Entry` where invoice=%s""", (self.name))
			# Set loyalty program
			self.set_loyalty_program_tier()

	def set_loyalty_program_tier(self):
		lp_details = get_loyalty_program_details_with_points(
			self.customer,
			company=self.company,
			loyalty_program=self.loyalty_program,
			include_expired_entry=True,
		)
		customer = frappe.get_doc("Customer", self.customer)
		customer.db_set("loyalty_program_tier", lp_details.tier_name)

	def get_returned_amount(self):
		from frappe.query_builder.functions import Sum

		doc = frappe.qb.DocType(self.doctype)
		returned_amount = (
			frappe.qb.from_(doc)
			.select(Sum(doc.grand_total))
			.where((doc.docstatus == 1) & (doc.is_return == 1) & (doc.return_against == self.name))
		).run()

		return abs(returned_amount[0][0]) if returned_amount[0][0] else 0

	# redeem the loyalty points.
	def apply_loyalty_points(self):
		from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
			get_loyalty_point_entries,
			get_redemption_details,
		)

		loyalty_point_entries = get_loyalty_point_entries(
			self.customer, self.loyalty_program, self.company, self.posting_date
		)
		redemption_details = get_redemption_details(self.customer, self.loyalty_program, self.company)

		points_to_redeem = self.loyalty_points
		for lp_entry in loyalty_point_entries:
			if lp_entry.invoice == self.name:
				continue
			available_points = lp_entry.loyalty_points - flt(redemption_details.get(lp_entry.name))
			if available_points > points_to_redeem:
				redeemed_points = points_to_redeem
			else:
				redeemed_points = available_points
			doc = frappe.get_doc(
				{
					"doctype": "Loyalty Point Entry",
					"company": self.company,
					"loyalty_program": self.loyalty_program,
					"loyalty_program_tier": lp_entry.loyalty_program_tier,
					"customer": self.customer,
					"invoice_type": self.doctype,
					"invoice": self.name,
					"redeem_against": lp_entry.name,
					"loyalty_points": -1 * redeemed_points,
					"purchase_amount": self.grand_total,
					"expiry_date": lp_entry.expiry_date,
					"posting_date": self.posting_date,
				}
			)
			doc.flags.ignore_permissions = 1
			doc.save()
			points_to_redeem -= redeemed_points
			if points_to_redeem < 1:  # since points_to_redeem is integer
				break

	def counts_coupon_use(self):
		# Returns, rate adjustments and POS consolidation do not redeem the coupon again.
		if (
			self.is_return
			or self.get("is_debit_note")
			or (self.doctype == "Sales Invoice" and self.is_consolidated)
		):
			return False

		if not self.items or any(
			not item.get("sales_order") or not item.get("so_detail") for item in self.items
		):
			return True

		# Match each detail to the order that already consumed this coupon.
		order = frappe.qb.DocType("Sales Order")
		order_item = frappe.qb.DocType("Sales Order Item")
		coupon_order_items = dict(
			frappe.qb.from_(order_item)
			.join(order)
			.on(order.name == order_item.parent)
			.select(order_item.name, order_item.parent)
			.where(
				(order_item.name.isin([item.so_detail for item in self.items]))
				& (order.coupon_code == self.coupon_code)
				& (order.customer == self.customer)
				& (order.company == self.company)
				& (order.docstatus == 1)
			)
			.run()
		)
		return any(coupon_order_items.get(item.so_detail) != item.sales_order for item in self.items)

	def set_status(self, update=False, status=None, update_modified=True):
		if self.is_new():
			if self.get("amended_from"):
				self.status = "Draft"
			return

		outstanding_amount = flt(self.outstanding_amount, self.precision("outstanding_amount"))
		total = get_total_in_party_account_currency(self)

		if not status:
			if self.docstatus == 2:
				status = "Cancelled"
			elif self.docstatus == 1:
				if self.is_internal_transfer():
					self.status = "Internal Transfer"
				elif is_overdue(self, total):
					self.status = "Overdue"
				elif 0 < outstanding_amount < total:
					self.status = "Partly Paid"
				elif outstanding_amount > 0 and getdate(self.due_date) >= getdate():
					self.status = "Unpaid"
				# Check if outstanding amount is 0 due to credit note issued against invoice
				elif self.is_return == 0 and frappe.db.get_value(
					"Sales Invoice", {"is_return": 1, "return_against": self.name, "docstatus": 1}
				):
					self.status = "Credit Note Issued"
				elif self.is_return == 1:
					self.status = "Return"
				elif outstanding_amount <= 0:
					self.status = "Paid"
				else:
					self.status = "Submitted"

				if (
					self.status in ("Unpaid", "Partly Paid", "Overdue")
					and self.is_discounted
					and get_discounting_status(self.name) == "Disbursed"
				):
					self.status += " and Discounted"

			else:
				self.status = "Draft"

		if update:
			self.db_set("status", self.status, update_modified=update_modified)

	@frappe.whitelist()
	def is_subcontracted(self):
		sales_orders = [item.sales_order for item in self.items if item.sales_order]
		if not self.has_subcontracted and sales_orders:
			self.has_subcontracted = bool(
				frappe.db.exists("Sales Order", {"name": ["in", sales_orders], "is_subcontracted": 1})
			)
		if self.has_subcontracted:
			self.update_stock = 0
		return self.has_subcontracted


def get_total_in_party_account_currency(doc):
	total_fieldname = "grand_total" if doc.disable_rounded_total else "rounded_total"
	if doc.party_account_currency != doc.currency:
		total_fieldname = "base_" + total_fieldname

	return flt(doc.get(total_fieldname), doc.precision(total_fieldname))


def is_overdue(doc, total):
	outstanding_amount = flt(doc.outstanding_amount, doc.precision("outstanding_amount"))
	if outstanding_amount <= 0:
		return

	today = getdate()
	if doc.get("is_pos") or not doc.get("payment_schedule"):
		return getdate(doc.due_date) < today

	# calculate payable amount till date
	payment_amount_field = (
		"base_payment_amount" if doc.party_account_currency != doc.currency else "payment_amount"
	)

	payable_amount = flt(
		sum(
			payment.get(payment_amount_field)
			for payment in doc.payment_schedule
			if getdate(payment.due_date) < today
		),
		doc.precision("outstanding_amount"),
	)

	return flt(total - outstanding_amount, doc.precision("outstanding_amount")) < payable_amount


def get_discounting_status(sales_invoice):
	status = None

	invoice_discounting_list = frappe.db.sql(
		"""
		select status
		from `tabInvoice Discounting` id, `tabDiscounted Invoice` d
		where
			id.name = d.parent
			and d.sales_invoice=%s
			and id.docstatus=1
			and status in ('Disbursed', 'Settled')
	""",
		sales_invoice,
	)

	for d in invoice_discounting_list:
		status = d[0]
		if status == "Disbursed":
			break

	return status


def validate_inter_company_party(doctype, party, company, inter_company_reference):
	if not party:
		return

	if doctype in ["Sales Invoice", "Sales Order"]:
		partytype, ref_partytype, internal = "Customer", "Supplier", "is_internal_customer"

		if doctype == "Sales Invoice":
			ref_doc = "Purchase Invoice"
		else:
			ref_doc = "Purchase Order"
	else:
		partytype, ref_partytype, internal = "Supplier", "Customer", "is_internal_supplier"

		if doctype == "Purchase Invoice":
			ref_doc = "Sales Invoice"
		else:
			ref_doc = "Sales Order"

	if inter_company_reference:
		doc = frappe.get_doc(ref_doc, inter_company_reference)
		ref_party = doc.supplier if doctype in ["Sales Invoice", "Sales Order"] else doc.customer
		if (
			frappe.db.get_value(partytype, {"represents_company": doc.company, "disabled": 0}, "name")
			!= party
		):
			frappe.throw(_("Invalid {0} for Inter Company Transaction.").format(_(partytype)))
		if frappe.get_cached_value(ref_partytype, ref_party, "represents_company") != company:
			frappe.throw(_("Invalid Company for Inter Company Transaction."))

	elif frappe.db.get_value(partytype, {"name": party, internal: 1}, "name") == party:
		companies = frappe.get_all(
			"Allowed To Transact With",
			fields=["company"],
			filters={"parenttype": partytype, "parent": party},
		)
		companies = [d.company for d in companies]
		if company not in companies:
			frappe.throw(
				_(
					"{0} not allowed to transact with {1}. Please change the Company or add the Company in the 'Allowed To Transact With'-Section in the Customer record."
				).format(_(partytype), company)
			)


def get_inter_company_counterpart(doctype: str) -> tuple[str, str]:
	"""Return the counterpart doctype and the field both documents use to reference each other."""
	if doctype in ["Sales Invoice", "Purchase Invoice"]:
		ref_doc = "Purchase Invoice" if doctype == "Sales Invoice" else "Sales Invoice"
		return ref_doc, "inter_company_invoice_reference"

	ref_doc = "Purchase Order" if doctype == "Sales Order" else "Sales Order"
	return ref_doc, "inter_company_order_reference"


def update_linked_doc(doctype, name, inter_company_reference):
	ref_doc, ref_field = get_inter_company_counterpart(doctype)
	if inter_company_reference:
		frappe.db.set_value(ref_doc, inter_company_reference, ref_field, name)


def unlink_inter_company_doc(doctype, name, inter_company_reference):
	ref_doc, ref_field = get_inter_company_counterpart(doctype)
	# Amendments of cancelled counterparts cannot link this cancelled document.
	frappe.db.set_value(ref_doc, {ref_field: name, "docstatus": 2}, ref_field, "")
	if not inter_company_reference:
		return

	# The cancelled document keeps its own reference, so its amendment stays linked.
	if frappe.db.get_value(ref_doc, inter_company_reference, ref_field) != name:
		return

	remaining_counterpart = frappe.db.get_value(doctype, {ref_field: inter_company_reference, "docstatus": 1})
	frappe.db.set_value(ref_doc, inter_company_reference, ref_field, remaining_counterpart or "")


def get_list_context(context=None):
	from erpnext.controllers.website_list_for_contact import get_list_context

	list_context = get_list_context(context)
	list_context.update(
		{
			"show_sidebar": True,
			"show_search": True,
			"no_breadcrumbs": True,
			"title": _("Invoices"),
			"list_template": "templates/includes/list/list.html",
		}
	)
	return list_context


@frappe.whitelist()
def get_bank_cash_account(mode_of_payment, company):
	frappe.has_permission("Company", "select", company, throw=True)
	check_mode_of_payment_permission(mode_of_payment)
	result = get_mode_of_payment_account(mode_of_payment, company)
	frappe.has_permission("Account", "select", result["account"], throw=True)
	return result


def check_mode_of_payment_permission(mode_of_payment: str) -> None:
	if not frappe.get_list("Mode of Payment", filters={"name": mode_of_payment}, pluck="name", limit=1):
		frappe.throw(
			_("You do not have permission to select Mode of Payment {0}").format(
				frappe.bold(mode_of_payment)
			),
			frappe.PermissionError,
		)


def get_mode_of_payment_account(mode_of_payment, company):
	account = frappe.db.get_value(
		"Mode of Payment Account", {"parent": mode_of_payment, "company": company}, "default_account"
	)
	if not account:
		frappe.throw(
			_("Please set default Cash or Bank account in Mode of Payment {0}").format(
				get_link_to_form("Mode of Payment", mode_of_payment)
			),
			title=_("Missing Account"),
		)
	return {"account": account}


@frappe.whitelist()
def make_maintenance_schedule(source_name, target_doc=None):
	doclist = get_mapped_doc(
		"Sales Invoice",
		source_name,
		{
			"Sales Invoice": {"doctype": "Maintenance Schedule", "validation": {"docstatus": ["=", 1]}},
			"Sales Invoice Item": {
				"doctype": "Maintenance Schedule Item",
			},
		},
		target_doc,
	)

	return doclist


@frappe.whitelist()
def make_delivery_note(source_name, target_doc=None):
	def set_missing_values(source, target):
		target.run_method("set_missing_values")
		target.run_method("set_po_nos")
		target.run_method("calculate_taxes_and_totals")

	def update_item(source_doc, target_doc, source_parent):
		target_doc.qty = flt(source_doc.qty) - flt(source_doc.delivered_qty)
		target_doc.stock_qty = target_doc.qty * flt(source_doc.conversion_factor)

		target_doc.base_amount = target_doc.qty * flt(source_doc.base_rate)
		target_doc.amount = target_doc.qty * flt(source_doc.rate)

	doclist = get_mapped_doc(
		"Sales Invoice",
		source_name,
		{
			"Sales Invoice": {
				"doctype": "Delivery Note",
				"validation": {"docstatus": ["=", 1], "is_debit_note": ["=", 0]},
			},
			"Sales Invoice Item": {
				"doctype": "Delivery Note Item",
				"field_map": {
					"name": "si_detail",
					"parent": "against_sales_invoice",
					"serial_no": "serial_no",
					"sales_order": "against_sales_order",
					"so_detail": "so_detail",
					"cost_center": "cost_center",
				},
				"postprocess": update_item,
				"condition": lambda doc: doc.delivered_by_supplier != 1
				and not doc.scio_detail
				and not doc.dn_detail
				and doc.qty - doc.delivered_qty > 0,
			},
			"Sales Taxes and Charges": {"doctype": "Sales Taxes and Charges", "reset_value": True},
			"Sales Team": {
				"doctype": "Sales Team",
				"field_map": {"incentives": "incentives"},
				"add_if_empty": True,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


@frappe.whitelist()
def make_sales_return(source_name, target_doc=None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("Sales Invoice", source_name, target_doc)


def get_inter_company_details(doc, doctype):
	if doctype in ["Sales Invoice", "Sales Order", "Delivery Note"]:
		parties = frappe.db.get_all(
			"Supplier",
			fields=["name"],
			filters={"disabled": 0, "is_internal_supplier": 1, "represents_company": doc.company},
		)
		company = frappe.get_cached_value("Customer", doc.customer, "represents_company")

		if not parties:
			frappe.throw(
				_("No Supplier found for Inter Company Transactions which represents company {0}").format(
					frappe.bold(doc.company)
				)
			)

		party = get_internal_party(parties, "Supplier", doc)
	else:
		parties = frappe.db.get_all(
			"Customer",
			fields=["name"],
			filters={"disabled": 0, "is_internal_customer": 1, "represents_company": doc.company},
		)
		company = frappe.get_cached_value("Supplier", doc.supplier, "represents_company")

		if not parties:
			frappe.throw(
				_("No Customer found for Inter Company Transactions which represents company {0}").format(
					frappe.bold(doc.company)
				)
			)

		party = get_internal_party(parties, "Customer", doc)

	return {"party": party, "company": company}


def get_internal_party(parties, link_doctype, doc):
	if len(parties) == 1:
		party = parties[0].name
	else:
		# If more than one Internal Supplier/Customer, get supplier/customer on basis of address
		if doc.get("company_address") or doc.get("shipping_address"):
			party = frappe.db.get_value(
				"Dynamic Link",
				{
					"parent": doc.get("company_address") or doc.get("shipping_address"),
					"parenttype": "Address",
					"link_doctype": link_doctype,
				},
				"link_name",
			)

			if not party:
				party = parties[0].name
		else:
			party = parties[0].name

	return party


def validate_inter_company_transaction(doc, doctype):
	details = get_inter_company_details(doc, doctype)
	price_list = (
		doc.selling_price_list
		if doctype in ["Sales Invoice", "Sales Order", "Delivery Note"]
		else doc.buying_price_list
	)
	valid_price_list = frappe.db.get_value("Price List", {"name": price_list, "buying": 1, "selling": 1})
	if not valid_price_list and not doc.is_internal_transfer():
		frappe.throw(_("Selected Price List should have buying and selling fields checked."))

	party = details.get("party")
	if not party:
		partytype = "Supplier" if doctype in ["Sales Invoice", "Sales Order"] else "Customer"
		frappe.throw(_("No {0} found for Inter Company Transactions.").format(partytype))


def validate_no_counterpart_sales_invoice(purchase_invoice):
	"""Purchase Invoice rows link no Sales Invoice rows, so its header link marks it as already invoiced."""
	if sales_invoice := purchase_invoice.inter_company_invoice_reference:
		frappe.throw(
			_(
				"Cannot create Intercompany Sales Invoice. Purchase Invoice {0} already has Sales Invoice {1}."
			).format(purchase_invoice.name, get_link_to_form("Sales Invoice", sales_invoice))
		)


@frappe.whitelist()
def make_inter_company_purchase_invoice(source_name, target_doc=None):
	return make_inter_company_transaction("Sales Invoice", source_name, target_doc)


@erpnext.allow_regional
def make_regional_gl_entries(gl_entries, doc):
	return gl_entries


def make_inter_company_transaction(doctype, source_name, target_doc=None):
	if doctype in ["Sales Invoice", "Sales Order"]:
		source_doc = frappe.get_doc(doctype, source_name)
		target_doctype = "Purchase Invoice" if doctype == "Sales Invoice" else "Purchase Order"
		target_detail_field = "sales_invoice_item" if doctype == "Sales Invoice" else "sales_order_item"
		source_document_warehouse_field = "target_warehouse"
		target_document_warehouse_field = "from_warehouse"
		received_items = get_received_items(source_name, target_doctype, target_detail_field)
	else:
		source_doc = frappe.get_doc(doctype, source_name)
		target_doctype = "Sales Invoice" if doctype == "Purchase Invoice" else "Sales Order"
		source_document_warehouse_field = "from_warehouse"
		target_document_warehouse_field = "target_warehouse"
		received_items = (
			get_received_items(source_name, "Sales Order", "purchase_order_item")
			if doctype == "Purchase Order"
			else {}
		)

	if doctype != "Purchase Invoice":
		validate_not_made_from_counterpart(source_doc, target_doctype, received_items)

	validate_inter_company_transaction(source_doc, doctype)
	details = get_inter_company_details(source_doc, doctype)

	def set_missing_values(source, target):
		target.conversion_rate = target.plc_conversion_rate = 0
		target.run_method("set_missing_values")
		set_purchase_references(target)

	def update_details(source_doc, target_doc, source_parent):
		def _validate_address_link(address, link_doctype, link_name):
			return frappe.db.get_value(
				"Dynamic Link",
				{
					"parent": address,
					"parenttype": "Address",
					"link_doctype": link_doctype,
					"link_name": link_name,
				},
				"parent",
			)

		_, reference_field = get_inter_company_counterpart(target_doc.doctype)
		target_doc.set(reference_field, source_doc.name)
		clear_inapplicable_terms(target_doc)
		if target_doc.doctype in ["Purchase Invoice", "Purchase Order"]:
			target_doc.company = details.get("company")
			target_doc.supplier = details.get("party")
			target_doc.is_internal_supplier = 1
			target_doc.ignore_pricing_rule = 1
			target_doc.buying_price_list = source_doc.selling_price_list

			# Invert Addresses
			if source_doc.company_address and _validate_address_link(
				source_doc.company_address, "Supplier", details.get("party")
			):
				update_address(target_doc, "supplier_address", "address_display", source_doc.company_address)
			if source_doc.dispatch_address_name and _validate_address_link(
				source_doc.dispatch_address_name, "Company", details.get("company")
			):
				update_address(
					target_doc,
					"dispatch_address",
					"dispatch_address_display",
					source_doc.dispatch_address_name,
				)
			if source_doc.shipping_address_name and _validate_address_link(
				source_doc.shipping_address_name, "Company", details.get("company")
			):
				update_address(
					target_doc,
					"shipping_address",
					"shipping_address_display",
					source_doc.shipping_address_name,
				)
			if source_doc.customer_address and _validate_address_link(
				source_doc.customer_address, "Company", details.get("company")
			):
				update_address(
					target_doc, "billing_address", "billing_address_display", source_doc.customer_address
				)

			update_taxes(
				target_doc,
				party=target_doc.supplier,
				party_type="Supplier",
				company=target_doc.company,
				doctype=target_doc.doctype,
				party_address=target_doc.supplier_address,
				company_address=target_doc.shipping_address,
			)

		else:
			target_doc.company = details.get("company")
			target_doc.customer = details.get("party")
			target_doc.selling_price_list = source_doc.buying_price_list

			if source_doc.supplier_address and _validate_address_link(
				source_doc.supplier_address, "Company", details.get("company")
			):
				update_address(
					target_doc, "company_address", "company_address_display", source_doc.supplier_address
				)
			if source_doc.shipping_address and _validate_address_link(
				source_doc.shipping_address, "Customer", details.get("party")
			):
				update_address(
					target_doc, "shipping_address_name", "shipping_address", source_doc.shipping_address
				)
			if source_doc.shipping_address and _validate_address_link(
				source_doc.shipping_address, "Customer", details.get("party")
			):
				update_address(target_doc, "customer_address", "address_display", source_doc.shipping_address)

			update_taxes(
				target_doc,
				party=target_doc.customer,
				party_type="Customer",
				company=target_doc.company,
				doctype=target_doc.doctype,
				party_address=target_doc.customer_address,
				company_address=target_doc.company_address,
				shipping_address_name=target_doc.shipping_address_name,
			)

	def get_pending_qty(row):
		received_stock_qty = received_items.get(row.name, 0.0)
		if not received_stock_qty:
			return flt(row.qty)

		pending_stock_qty = flt(flt(row.stock_qty) - received_stock_qty, row.precision("stock_qty"))
		return flt(max(pending_stock_qty, 0) / (flt(row.conversion_factor) or 1), row.precision("qty"))

	def update_item(source, target, source_parent):
		target.qty = get_pending_qty(source)
		if source.doctype == "Purchase Order Item" and target.doctype == "Sales Order Item":
			target.purchase_order = source.parent
			target.purchase_order_item = source.name
			target.material_request = source.material_request
			target.material_request_item = source.material_request_item

		if (
			source.get("purchase_order")
			and source.get("purchase_order_item")
			and target.doctype == "Purchase Invoice Item"
		):
			target.purchase_order = source.purchase_order
			target.po_detail = source.purchase_order_item

		if (source.get("serial_no") or source.get("batch_no")) and not source.get("serial_and_batch_bundle"):
			target.use_serial_batch_fields = 1

		if source_doc.get("update_stock"):
			set_transit_dimensions(source, target)

		clear_item_tax_template_of_other_company(target, details.get("company"))

	item_field_map = {
		"doctype": target_doctype + " Item",
		"field_no_map": ["income_account", "expense_account", "cost_center", "warehouse"],
		"field_map": {
			"rate": "rate",
		},
		"postprocess": update_item,
		"condition": lambda doc: get_pending_qty(doc) > 0,
	}

	if doctype in ["Sales Invoice", "Sales Order"]:
		item_field_map["field_map"].update(
			{
				"name": target_detail_field,
			}
		)

	if source_doc.get("update_stock"):
		item_field_map["field_map"].update(
			{
				source_document_warehouse_field: target_document_warehouse_field,
				"batch_no": "batch_no",
				"serial_no": "serial_no",
			}
		)
	elif target_doctype == "Sales Order":
		item_field_map["field_map"].update(
			{
				source_document_warehouse_field: "warehouse",
			}
		)

	doclist = get_mapped_doc(
		doctype,
		source_name,
		{
			doctype: {
				"doctype": target_doctype,
				"validation": {"docstatus": ["=", 1]},
				"postprocess": update_details,
				"set_target_warehouse": "set_from_warehouse",
				"field_no_map": [*CROSS_PARTY_FIELD_NO_MAP, "set_warehouse", "cost_center"],
			},
			doctype + " Item": item_field_map,
		},
		target_doc,
		set_missing_values,
	)
	if doctype == "Purchase Invoice":
		validate_no_counterpart_sales_invoice(source_doc)

	if not doclist.get("items"):
		if target_doctype in ("Sales Invoice", "Purchase Invoice"):
			message = _(
				"Cannot create Intercompany {0}. All items in the source {1} have already been fully invoiced. "
				"Please check the existing linked {2}s."
			)
		else:
			message = _(
				"Cannot create Intercompany {0}. All items in the source {1} have already been fully ordered. "
				"Please check the existing linked {2}s."
			)
		frappe.throw(message.format(target_doctype, doctype, target_doctype))

	return doclist


def validate_not_made_from_counterpart(source_doc, target_doctype, received_items):
	"""A document made from its counterpart links it, but the counterpart rows link none of its rows back."""
	reference_field = get_inter_company_counterpart(source_doc.doctype)[1]
	reference = source_doc.get(reference_field)
	if reference and not any(row.name in received_items for row in source_doc.items):
		frappe.throw(
			_("Cannot create Intercompany {0}. {1} {2} was created from {0} {3}.").format(
				target_doctype,
				source_doc.doctype,
				source_doc.name,
				get_link_to_form(target_doctype, reference),
			)
		)


def clear_item_tax_template_of_other_company(item, company):
	if (
		item.get("item_tax_template")
		and frappe.get_cached_value("Item Tax Template", item.item_tax_template, "company") != company
	):
		item.item_tax_template = None


@frappe.whitelist()
def get_received_items(reference_name: str, doctype: str, reference_fieldname: str):
	# The targets and reference fields the callers use. Stating them rejects a caller-supplied
	# doctype that would otherwise be filtered on a column it does not have.
	reference_fields = {
		"Purchase Invoice": ("inter_company_invoice_reference", "Sales Invoice", "sales_invoice_item"),
		"Purchase Order": ("inter_company_order_reference", "Sales Order", "sales_order_item"),
		"Sales Order": ("inter_company_order_reference", "Purchase Order", "purchase_order_item"),
	}
	if doctype not in reference_fields:
		frappe.throw(_("Invalid doctype {0}").format(doctype), frappe.PermissionError)

	reference_field, source_doctype, expected_fieldname = reference_fields[doctype]

	# The targets belong to the counterpart company and the caller may legitimately not read them, so
	# the source document decides access. doc= brings User Permissions in.
	frappe.has_permission(source_doctype, doc=reference_name, throw=True)

	# `reference_fieldname` becomes a selected column and the result key, so it has to be this target's
	# own reference field: any other item-table column would be returned from unauthorised rows.
	if reference_fieldname != expected_fieldname:
		frappe.throw(
			_("{0} is not a valid reference field for {1}").format(reference_fieldname, doctype),
			frappe.ValidationError,
		)

	received_items_map = {}
	for item in get_inter_company_items(
		doctype, {reference_field: reference_name}, reference_fieldname, ["stock_qty"]
	):
		key = item.get(reference_fieldname)
		if key:
			received_items_map[key] = received_items_map.get(key, 0.0) + flt(item.stock_qty)

	return received_items_map


def get_inter_company_items(doctype, filters, reference_fieldname, fields):
	"""Items of the submitted documents matching `filters`, and of their returns for Purchase Invoices.
	A return row links only the invoice row it returns, so it gets that row's `reference_fieldname`."""
	parents = frappe.get_all(doctype, filters={**filters, "docstatus": 1}, pluck="name")
	if not parents:
		return []

	fields = ["name", reference_fieldname, *fields]
	if doctype == "Purchase Invoice":
		parents += frappe.get_all(
			doctype, filters={"return_against": ("in", parents), "docstatus": 1}, pluck="name"
		)
		fields.append("purchase_invoice_item")

	items = frappe.get_all(doctype + " Item", filters={"parent": ("in", parents)}, fields=fields)
	reference_by_row = {item.name: item.get(reference_fieldname) for item in items}
	for item in items:
		item[reference_fieldname] = reference_by_row[item.name] or reference_by_row.get(
			item.get("purchase_invoice_item")
		)

	return items


def set_purchase_references(doc):
	# add internal PO or PR links if any

	if doc.is_internal_transfer():
		if doc.doctype == "Purchase Receipt":
			so_item_map = get_delivery_note_details(doc.inter_company_invoice_reference)

			if so_item_map:
				pd_item_map, parent_child_map, warehouse_map = get_pd_details(
					"Purchase Order Item", so_item_map, "sales_order_item"
				)

				update_pr_items(doc, so_item_map, pd_item_map, parent_child_map, warehouse_map)

		elif doc.doctype == "Purchase Invoice":
			dn_item_map, so_item_map = get_sales_invoice_details(doc.inter_company_invoice_reference)
			# First check for Purchase receipt
			if list(dn_item_map.values()):
				pd_item_map, parent_child_map, warehouse_map = get_pd_details(
					"Purchase Receipt Item", dn_item_map, "delivery_note_item"
				)

				update_pi_items(
					doc,
					"pr_detail",
					"purchase_receipt",
					dn_item_map,
					pd_item_map,
					parent_child_map,
					warehouse_map,
				)


def update_pi_items(
	doc,
	detail_field,
	parent_field,
	sales_item_map,
	purchase_item_map,
	parent_child_map,
	warehouse_map,
):
	for item in doc.get("items"):
		item.set(detail_field, purchase_item_map.get(sales_item_map.get(item.sales_invoice_item)))
		item.set(parent_field, parent_child_map.get(sales_item_map.get(item.sales_invoice_item)))
		if doc.update_stock:
			item.warehouse = warehouse_map.get(sales_item_map.get(item.sales_invoice_item))
			if not item.warehouse and item.get("purchase_order") and item.get("purchase_order_item"):
				item.warehouse = frappe.db.get_value(
					"Purchase Order Item", item.purchase_order_item, "warehouse"
				)


def update_pr_items(doc, sales_item_map, purchase_item_map, parent_child_map, warehouse_map):
	for item in doc.get("items"):
		item.warehouse = warehouse_map.get(sales_item_map.get(item.delivery_note_item))
		if not item.warehouse and item.get("purchase_order") and item.get("purchase_order_item"):
			item.warehouse = frappe.db.get_value("Purchase Order Item", item.purchase_order_item, "warehouse")


def get_delivery_note_details(internal_reference):
	si_item_details = frappe.get_all(
		"Delivery Note Item", fields=["name", "so_detail"], filters={"parent": internal_reference}
	)

	return {d.name: d.so_detail for d in si_item_details if d.so_detail}


def get_sales_invoice_details(internal_reference):
	dn_item_map = {}
	so_item_map = {}

	si_item_details = frappe.get_all(
		"Sales Invoice Item",
		fields=["name", "so_detail", "dn_detail"],
		filters={"parent": internal_reference},
	)

	for d in si_item_details:
		if d.dn_detail:
			dn_item_map.setdefault(d.name, d.dn_detail)
		if d.so_detail:
			so_item_map.setdefault(d.name, d.so_detail)

	return dn_item_map, so_item_map


def get_pd_details(doctype, sd_detail_map, sd_detail_field):
	pd_item_map = {}
	accepted_warehouse_map = {}
	parent_child_map = {}

	pd_item_details = frappe.get_all(
		doctype,
		fields=[sd_detail_field, "name", "warehouse", "parent"],
		filters={sd_detail_field: ("in", list(sd_detail_map.values()))},
	)

	for d in pd_item_details:
		pd_item_map.setdefault(d.get(sd_detail_field), d.name)
		parent_child_map.setdefault(d.get(sd_detail_field), d.parent)
		accepted_warehouse_map.setdefault(d.get(sd_detail_field), d.warehouse)

	return pd_item_map, parent_child_map, accepted_warehouse_map


def update_taxes(
	doc,
	party=None,
	party_type=None,
	company=None,
	doctype=None,
	party_address=None,
	company_address=None,
	shipping_address_name=None,
	master_doctype=None,
):
	# Update Party Details
	party_details = get_party_details(
		party=party,
		party_type=party_type,
		company=company,
		doctype=doctype,
		party_address=party_address,
		company_address=company_address,
		shipping_address=shipping_address_name,
	)

	# Update taxes and charges if any
	doc.taxes_and_charges = party_details.get("taxes_and_charges")
	doc.set("taxes", party_details.get("taxes"))


def update_address(doc, address_field, address_display_field, address_name):
	doc.set(address_field, address_name)
	fetch_values = get_fetch_values(doc.doctype, address_field, address_name)

	for key, value in fetch_values.items():
		doc.set(key, value)

	doc.set(address_display_field, get_address_display(doc.get(address_field)))


@frappe.whitelist()
def get_loyalty_programs(customer: str):
	"""Return applicable loyalty programs for the customer."""
	from erpnext.selling.doctype.customer.customer import get_loyalty_programs

	frappe.has_permission("Customer", "read", customer, throw=True)
	customer_doc = frappe.get_doc("Customer", customer)
	if customer_doc.loyalty_program:
		return [customer_doc.loyalty_program]

	return get_loyalty_programs(customer_doc)


@frappe.whitelist(methods=["POST"])
def set_loyalty_program(customer: str, loyalty_program: str) -> None:
	if frappe.has_permission("Customer", "write", customer):
		customer_doc = frappe.get_doc("Customer", customer)
		customer_doc.loyalty_program = loyalty_program
		customer_doc.save()


@frappe.whitelist()
def create_invoice_discounting(source_name, target_doc=None):
	frappe.has_permission("Sales Invoice", doc=source_name, throw=True)
	frappe.has_permission("Invoice Discounting", ptype="create", throw=True)

	invoice = frappe.get_doc("Sales Invoice", source_name)
	invoice_discounting = frappe.new_doc("Invoice Discounting")
	invoice_discounting.company = invoice.company
	invoice_discounting.append(
		"invoices",
		{
			"sales_invoice": source_name,
			"customer": invoice.customer,
			"posting_date": invoice.posting_date,
			"outstanding_amount": invoice.outstanding_amount,
		},
	)

	return invoice_discounting


def update_multi_mode_option(doc, pos_profile):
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
			msg = _("Please set default Cash or Bank account in Mode of Payment {}")
		else:
			msg = _("Please set default Cash or Bank account in Mode of Payments {}")
		frappe.throw(msg.format(", ".join(invalid_modes)), title=_("Missing Account"))

	if mop_refetched:
		frappe.toast(
			_("Payment methods refreshed. Please review before proceeding."),
			indicator="orange",
		)


def get_all_mode_of_payments(doc):
	ModeOfPaymentAccount = frappe.qb.DocType("Mode of Payment Account")
	ModeOfPayment = frappe.qb.DocType("Mode of Payment")

	query = (
		frappe.qb.from_(ModeOfPaymentAccount)
		.join(ModeOfPayment)
		.on(ModeOfPaymentAccount.parent == ModeOfPayment.name)
		.select(
			ModeOfPaymentAccount.default_account, ModeOfPaymentAccount.parent, ModeOfPayment.type.as_("type")
		)
		.where(ModeOfPaymentAccount.company == doc.company)
		.where(ModeOfPayment.enabled == 1)
	)

	return query.run(as_dict=1)


def get_mode_of_payments_info(mode_of_payments, company):
	data = frappe.db.sql(
		"""
		select
			mpa.default_account, mpa.parent as mop, mp.type as type
		from
			`tabMode of Payment Account` mpa,`tabMode of Payment` mp
		where
			mpa.parent = mp.name and
			mpa.company = %s and
			mp.enabled = 1 and
			mp.name in %s
		group by
			mp.name
		""",
		(company, mode_of_payments),
		as_dict=1,
	)

	return {row.get("mop"): row for row in data}


def get_mode_of_payment_info(mode_of_payment, company):
	return frappe.db.sql(
		"""
		select mpa.default_account, mpa.parent, mp.type as type
		from `tabMode of Payment Account` mpa,`tabMode of Payment` mp
		where mpa.parent = mp.name and mpa.company = %s and mp.enabled = 1 and mp.name = %s""",
		(company, mode_of_payment),
		as_dict=1,
	)


@frappe.whitelist()
def create_dunning(source_name, target_doc=None, args=None, ignore_permissions=False):
	if isinstance(args, bool):
		ignore_permissions = args
		args = None

	args = frappe.parse_json(args) or {}

	from frappe.model.mapper import get_mapped_doc

	def postprocess_dunning(source, target):
		dunning_type = frappe.db.exists("Dunning Type", {"is_default": 1, "company": source.company})
		if dunning_type:
			dunning_type = frappe.get_doc("Dunning Type", dunning_type)
			target.dunning_type = dunning_type.name
			target.rate_of_interest = dunning_type.rate_of_interest
			target.dunning_fee = flt(dunning_type.dunning_fee) / target.conversion_rate
			target.income_account = dunning_type.income_account
			target.cost_center = dunning_type.cost_center
			target.language = source.language

		if source.payment_schedule:
			outstanding = get_payment_schedule_outstanding(source, source.payment_schedule)
			for row in target.overdue_payments[:]:
				if row.sales_invoice == source.name and row.payment_schedule in outstanding:
					row.outstanding = outstanding[row.payment_schedule]
					if flt(row.outstanding, row.precision("outstanding")) <= 0:
						target.remove(row)

		if (
			source.is_opening == "Yes"
			and not source.payment_schedule
			and source.due_date
			and getdate(source.due_date) < getdate(target.posting_date)
			and flt(source.outstanding_amount) > 0
		):
			target.append(
				"overdue_payments",
				{
					"sales_invoice": source.name,
					"due_date": source.due_date,
					"outstanding": get_invoice_outstanding(source),
				},
			)

		if not target.overdue_payments:
			frappe.throw(_("There are no overdue payments to include in this Dunning."))
		target.validate()
		if dunning_type:
			target.get_dunning_letter_text()

	return get_mapped_doc(
		from_doctype="Sales Invoice",
		from_docname=source_name,
		target_doc=target_doc,
		table_maps={
			"Sales Invoice": {
				"doctype": "Dunning",
				"field_map": {"customer_address": "customer_address", "parent": "sales_invoice"},
			},
			"Payment Schedule": {
				"doctype": "Overdue Payment",
				"field_map": {"name": "payment_schedule", "parent": "sales_invoice"},
				"condition": lambda doc: (
					doc.outstanding > 0
					and getdate(doc.due_date) < getdate()
					and (not args.get("filtered_children") or doc.name in args["filtered_children"])
				),
			},
		},
		postprocess=postprocess_dunning,
		ignore_permissions=ignore_permissions,
	)


def check_if_return_invoice_linked_with_payment_entry(self):
	# If a Return invoice is linked with payment entry along with other invoices,
	# the cancellation of the Return causes allocated amount to be greater than paid

	if not frappe.get_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice"):
		return

	payment_entries = []
	if self.is_return and self.return_against:
		invoice = self.return_against
	else:
		invoice = self.name

	payment_entries = frappe.db.sql_list(
		"""
		SELECT
			t1.name
		FROM
			`tabPayment Entry` t1, `tabPayment Entry Reference` t2
		WHERE
			t1.name = t2.parent
			and t1.docstatus = 1
			and t2.reference_name = %s
			and t2.allocated_amount < 0
		""",
		invoice,
	)

	links_to_pe = []
	if payment_entries:
		for payment in payment_entries:
			payment_entry = frappe.get_doc("Payment Entry", payment)
			if len(payment_entry.references) > 1:
				links_to_pe.append(payment_entry.name)
		if links_to_pe:
			payment_entries_link = [
				get_link_to_form("Payment Entry", name, label=name) for name in links_to_pe
			]
			message = _("Please cancel and amend the Payment Entry")
			message += " " + ", ".join(payment_entries_link) + " "
			message += _("to unallocate the amount of this Return Invoice before cancelling it.")
			frappe.throw(message)


def get_stored_asset_disposal_values(item) -> dict | None:
	"""Asset values stored on the row at submit, so a repost does not pick up later changes to the asset."""
	if not flt(item.asset_gross_value):
		return None

	return {
		"value_after_depreciation": item.asset_value_after_depreciation,
		"gross_asset_value": item.asset_gross_value,
	}
