# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe import _
from frappe.utils import cint, flt, get_link_to_form

from erpnext.accounts.default_accounts import (
	COST_OF_GOODS_SOLD,
	STOCK_DELIVERED_BUT_NOT_BILLED,
	get_default_account,
)
from erpnext.accounts.utils import pre_submit_validation
from erpnext.controllers.selling_controller import SellingController
from erpnext.stock.doctype.delivery_note.services.billing_status import (
	BillingStatusService,
	get_rate_adjustment_debit_notes,
)
from erpnext.stock.doctype.delivery_note.services.packing import PackingService
from erpnext.stock.doctype.packed_item.packed_item import make_packing_list
from erpnext.stock.utils import get_bin_qty_map

form_grid_templates = {"items": "templates/form_grid/item_grid.html"}


class DeliveryNote(SellingController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.item_wise_tax_detail.item_wise_tax_detail import ItemWiseTaxDetail
		from erpnext.accounts.doctype.pricing_rule_detail.pricing_rule_detail import PricingRuleDetail
		from erpnext.accounts.doctype.sales_taxes_and_charges.sales_taxes_and_charges import (
			SalesTaxesandCharges,
		)
		from erpnext.selling.doctype.sales_team.sales_team import SalesTeam
		from erpnext.stock.doctype.delivery_note_item.delivery_note_item import DeliveryNoteItem
		from erpnext.stock.doctype.packed_item.packed_item import PackedItem

		additional_discount_percentage: DF.Float
		address_display: DF.TextEditor | None
		amended_from: DF.Link | None
		amount_eligible_for_commission: DF.Currency
		apply_discount_on: DF.Literal["", "Grand Total", "Net Total"]
		auto_repeat: DF.Link | None
		base_discount_amount: DF.Currency
		base_grand_total: DF.Currency
		base_in_words: DF.Data | None
		base_net_total: DF.Currency
		base_rounded_total: DF.Currency
		base_rounding_adjustment: DF.Currency
		base_total: DF.Currency
		base_total_taxes_and_charges: DF.Currency
		commission_rate: DF.Float
		company: DF.Link
		company_address: DF.Link | None
		company_address_display: DF.TextEditor | None
		company_contact_person: DF.Link | None
		contact_display: DF.SmallText | None
		contact_email: DF.Data | None
		contact_mobile: DF.SmallText | None
		contact_person: DF.Link | None
		conversion_rate: DF.Float
		cost_center: DF.Link | None
		currency: DF.Link
		customer: DF.Link
		customer_address: DF.Link | None
		customer_group: DF.Link | None
		customer_name: DF.Data | None
		delivery_trip: DF.Link | None
		disable_rounded_total: DF.Check
		discount_amount: DF.Currency
		dispatch_address: DF.TextEditor | None
		dispatch_address_name: DF.Link | None
		driver: DF.Link | None
		driver_name: DF.Data | None
		excise_page: DF.Data | None
		grand_total: DF.Currency
		group_same_items: DF.Check
		ignore_pricing_rule: DF.Check
		in_words: DF.Data | None
		incoterm: DF.Link | None
		installation_status: DF.Literal[None]
		instructions: DF.Text | None
		inter_company_reference: DF.Link | None
		is_internal_customer: DF.Check
		is_return: DF.Check
		issue_credit_note: DF.Check
		item_wise_tax_details: DF.Table[ItemWiseTaxDetail]
		items: DF.Table[DeliveryNoteItem]
		language: DF.Link | None
		letter_head: DF.Link | None
		lr_date: DF.Date | None
		lr_no: DF.Data | None
		named_place: DF.Data | None
		naming_series: DF.Literal["MAT-DN-.YYYY.-", "MAT-DN-RET-.YYYY.-"]
		net_total: DF.Currency
		other_charges_calculation: DF.TextEditor | None
		packed_items: DF.Table[PackedItem]
		per_billed: DF.Percent
		per_installed: DF.Percent
		per_returned: DF.Percent
		plc_conversion_rate: DF.Float
		po_date: DF.Date | None
		po_no: DF.SmallText | None
		posting_date: DF.Date
		posting_time: DF.Time
		price_list_currency: DF.Link
		pricing_rules: DF.Table[PricingRuleDetail]
		print_without_amount: DF.Check
		project: DF.Link | None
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
		shipping_contact_display: DF.SmallText | None
		shipping_contact_email: DF.Data | None
		shipping_contact_mobile: DF.SmallText | None
		shipping_contact_person: DF.Link | None
		shipping_rule: DF.Link | None
		status: DF.Literal[
			"",
			"Draft",
			"To Bill",
			"Partially Billed",
			"Completed",
			"Return",
			"Return Issued",
			"Cancelled",
			"Closed",
		]
		tax_category: DF.Link | None
		tax_id: DF.Data | None
		taxes: DF.Table[SalesTaxesandCharges]
		taxes_and_charges: DF.Link | None
		tc_name: DF.Link | None
		terms: DF.TextEditor | None
		territory: DF.Link | None
		title: DF.Data | None
		total: DF.Currency
		total_commission: DF.Currency
		total_net_weight: DF.Float
		total_qty: DF.Float
		total_taxes_and_charges: DF.Currency
		transporter: DF.Link | None
		transporter_name: DF.Data | None
		utm_campaign: DF.Link | None
		utm_content: DF.Data | None
		utm_medium: DF.Link | None
		utm_source: DF.Link | None
		vehicle_no: DF.Data | None
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.status_updater = [
			{
				"source_dt": "Delivery Note Item",
				"target_dt": "Sales Order Item",
				"join_field": "so_detail",
				"target_field": "delivered_qty",
				"target_parent_dt": "Sales Order",
				"target_parent_field": "per_delivered",
				"target_ref_field": "qty",
				"source_field": "qty * conversion_factor",
				"target_conversion_factor": "conversion_factor",
				"percent_join_field": "against_sales_order",
				"status_field": "delivery_status",
				"keyword": "Delivered",
				"exclude_field": "skip_delivery",
				"second_source_dt": "Sales Invoice Item",
				"second_source_field": "qty * conversion_factor",
				"second_join_field": "so_detail",
				"overflow_type": "delivery",
				"second_source_extra_cond": """ and exists(select name from `tabSales Invoice`
				where name=`tabSales Invoice Item`.parent and update_stock = 1)""",
			},
			{
				"source_dt": "Delivery Note Item",
				"target_dt": "Sales Invoice Item",
				"join_field": "si_detail",
				"target_field": "delivered_qty",
				"target_parent_dt": "Sales Invoice",
				"target_ref_field": "qty",
				"source_field": "qty",
				"percent_join_field": "against_sales_invoice",
				"overflow_type": "delivery",
				"no_allowance": 1,
			},
			{
				"source_dt": "Delivery Note Item",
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
				"second_source_dt": "Sales Invoice Item",
				"second_source_field": "stock_qty",
				"second_join_field": "pick_list_item",
				"second_source_extra_cond": """ and exists(select name from `tabSales Invoice`
				where name=`tabSales Invoice Item`.parent and update_stock = 1)""",
			},
		]

	def update_status_updater_args(self):
		"""Attach return updaters at submit/cancel, since `make_return_doc` sets `is_return` after `__init__`."""
		# guard against a second append when one object is submitted and then cancelled
		if not cint(self.is_return) or self.flags.get("return_updaters_added"):
			return

		self.flags.return_updaters_added = True
		self.status_updater.extend(
			[
				{
					"source_dt": "Delivery Note Item",
					"target_dt": "Sales Order Item",
					"join_field": "so_detail",
					"target_field": "returned_qty",
					"target_parent_dt": "Sales Order",
					"source_field": "-1 * qty * conversion_factor",
					"target_conversion_factor": "conversion_factor",
					"second_source_dt": "Sales Invoice Item",
					"second_source_field": "-1 * qty * conversion_factor",
					"second_join_field": "so_detail",
					"extra_cond": """ and exists (select name from `tabDelivery Note`
				where name=`tabDelivery Note Item`.parent and is_return=1)""",
					"second_source_extra_cond": """ and exists (select name from `tabSales Invoice`
				where name=`tabSales Invoice Item`.parent and is_return=1 and update_stock=1)""",
				},
				{
					"source_dt": "Delivery Note Item",
					"target_dt": "Delivery Note Item",
					"join_field": "dn_detail",
					"target_field": "returned_qty",
					"target_parent_dt": "Delivery Note",
					"target_parent_field": "per_returned",
					"target_ref_field": "stock_qty",
					"source_field": "-1 * qty * conversion_factor",
					"round_to_target_precision": frappe.get_single_value(
						"Stock Settings", "allow_to_edit_stock_uom_qty_for_sales"
					),
					"percent_join_field_parent": "return_against",
				},
			]
		)

	def onload(self):
		super().onload()

		if self.docstatus == 0:
			self.set_onload("has_unpacked_items", self.has_unpacked_items())

	def before_print(self, settings=None):
		def toggle_print_hide(meta, fieldname):
			df = meta.get_field(fieldname)
			if self.get("print_without_amount"):
				df.set("__print_hide", 1)
			else:
				df.delete_key("__print_hide")

		item_meta = frappe.get_meta("Delivery Note Item")
		print_hide_fields = {
			"parent": ["grand_total", "rounded_total", "in_words", "currency", "total", "taxes"],
			"items": ["rate", "amount", "discount_amount", "price_list_rate", "discount_percentage"],
		}

		for key, fieldname in print_hide_fields.items():
			for f in fieldname:
				toggle_print_hide(self.meta if key == "parent" else item_meta, f)

		super().before_print(settings)

	def so_required(self):
		"""check in manage account if sales order required or not"""
		if self.is_return:
			return

		if frappe.get_single_value("Selling Settings", "so_required") == "Yes":
			for d in self.get("items"):
				if not d.against_sales_order:
					frappe.throw(_("Sales Order required for Item {0}").format(d.item_code))

	def before_insert(self):
		if self.amended_from:
			self.delivery_trip = None

	def validate(self):
		self.validate_posting_time()
		self.set_internal_return_target_warehouse()
		super().validate()
		self.validate_references()
		self.validate_expense_account()
		self.set_status()
		self.so_required()
		self.validate_proj_cust()
		self.check_sales_order_on_hold_or_close("against_sales_order")
		self.validate_warehouse()
		self.validate_uom_is_integer("stock_uom", "stock_qty")
		self.validate_uom_is_integer("uom", "qty")
		self.validate_with_previous_doc()
		self.validate_against_pick_list_items()
		self.set_serial_and_batch_bundle_from_pick_list()
		make_packing_list(self)
		self.update_current_stock()

		if not self.installation_status:
			self.installation_status = "Not Installed"

		self.validate_against_stock_reservation_entries()
		self.reset_default_field_value("set_warehouse", "items", "warehouse")
		self.reset_default_field_value("set_target_warehouse", "items", "target_warehouse")
		pre_submit_validation(self, check_credit_limit=True, check_packed_qty=True)

	def get_unbilled_original_rows(self) -> set:
		"""Original rows the return comes from that were never billed: their cost still sits in SDBNB."""
		original_rows = [d.dn_detail for d in self.items if d.dn_detail]
		if not original_rows:
			return set()

		return set(
			frappe.get_all(
				"Delivery Note Item",
				filters={"name": ("in", original_rows), "billed_amt": 0},
				pluck="name",
			)
		)

	def set_internal_return_target_warehouse(self):
		"""An internal return brings material back from the warehouse the delivery put it in."""
		original_rows = [d.dn_detail for d in self.items if d.dn_detail]
		if not (self.is_return and self.return_against and self.is_internal_customer and original_rows):
			return

		target_warehouses = frappe._dict(
			frappe.get_all(
				"Delivery Note Item",
				filters={"name": ("in", original_rows)},
				fields=["name", "target_warehouse"],
				as_list=True,
			)
		)
		for row in self.items:
			expected = target_warehouses.get(row.dn_detail)
			if not expected:
				continue

			if not row.target_warehouse:
				row.target_warehouse = expected
			elif row.target_warehouse != expected:
				frappe.throw(
					_("Row #{0}: Target Warehouse must be {1}, as on Delivery Note {2}").format(
						row.idx, frappe.bold(expected), frappe.bold(self.return_against)
					)
				)

	def validate_with_previous_doc(self):
		super().validate_with_previous_doc(
			{
				"Sales Order": {
					"ref_dn_field": "against_sales_order",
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
				"Sales Invoice": {
					"ref_dn_field": "against_sales_invoice",
					"compare_fields": [
						["customer", "="],
						["company", "="],
						["project", "="],
						["currency", "="],
					],
				},
				"Sales Invoice Item": {
					"ref_dn_field": "si_detail",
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
				[
					["Sales Order", "against_sales_order", "so_detail"],
					["Sales Invoice", "against_sales_invoice", "si_detail"],
				]
			)

	def validate_references(self):
		self.validate_sales_order_references()
		self.validate_sales_invoice_references()
		self.validate_rate_adjustment_references()

	def validate_sales_order_references(self):
		self._validate_dependent_item_fields(
			"against_sales_order", "so_detail", _("References to Sales Orders are Incomplete")
		)

	def validate_sales_invoice_references(self):
		if self.is_return:
			return

		self._validate_dependent_item_fields(
			"against_sales_invoice", "si_detail", _("References to Sales Invoices are Incomplete")
		)

	def validate_rate_adjustment_references(self):
		"""A rate adjustment debit note moves no goods, so nothing is delivered against it."""
		invoices = {d.against_sales_invoice for d in self.items if d.against_sales_invoice}
		if self.is_return or not invoices:
			return

		rate_adjustments = get_rate_adjustment_debit_notes(invoices)
		for d in self.items:
			if d.against_sales_invoice in rate_adjustments:
				frappe.throw(
					_("Row #{0}: Cannot make a Delivery Note against rate adjustment debit note {1}").format(
						d.idx, get_link_to_form("Sales Invoice", d.against_sales_invoice)
					)
				)

	def _validate_dependent_item_fields(self, field_a: str, field_b: str, error_title: str):
		errors = []
		for item in self.items:
			missing_label = None
			if item.get(field_a) and not item.get(field_b):
				missing_label = item.meta.get_label(field_b)
			elif item.get(field_b) and not item.get(field_a):
				missing_label = item.meta.get_label(field_a)

			if missing_label and missing_label != "No Label":
				errors.append(
					_("The field {0} in row {1} is not set").format(
						frappe.bold(_(missing_label, context=item.doctype)), frappe.bold(item.idx)
					)
				)

		if errors:
			frappe.throw("<br>".join(errors), title=error_title)

	def validate_proj_cust(self):
		"""check for does customer belong to same project as entered.."""
		if self.project and self.customer:
			res = frappe.get_all(
				"Project",
				filters={"name": self.project},
				or_filters=[["customer", "=", self.customer], ["customer", "is", "not set"]],
			)
			if not res:
				frappe.throw(
					_("Customer {0} does not belong to project {1}").format(self.customer, self.project)
				)

	def validate_warehouse(self):
		super().validate_warehouse()

		for d in self.get_item_list():
			if not d["warehouse"] and frappe.get_cached_value("Item", d["item_code"], "is_stock_item") == 1:
				frappe.throw(_("Warehouse required for stock Item {0}").format(d["item_code"]))

	def update_current_stock(self):
		if not (self.get("_action") and self._action != "update_after_submit"):
			return

		bin_qty_map = get_bin_qty_map(self.get("items") + self.get("packed_items"))

		for d in self.get("items"):
			bin_data = bin_qty_map.get((d.item_code, d.warehouse))
			d.actual_qty = bin_data.actual_qty if bin_data else None

		for d in self.get("packed_items"):
			bin_data = bin_qty_map.get((d.item_code, d.warehouse))
			if bin_data:
				d.actual_qty = flt(bin_data.actual_qty)
				d.projected_qty = flt(bin_data.projected_qty)

	def get_gl_entries(self, inventory_account_map=None):
		from erpnext.stock.doctype.delivery_note.services.gl_composer import DeliveryNoteGLComposer

		return DeliveryNoteGLComposer(self).compose(inventory_account_map)

	def validate_expense_account(self):
		company_values = frappe.get_cached_value(
			"Company",
			self.company,
			["disable_sdbnb_in_sr", "enable_stock_delivered_but_not_billed"],
			as_dict=True,
		)

		sdbnb_account = get_default_account(self.company, STOCK_DELIVERED_BUT_NOT_BILLED)
		disable_sdbnb_in_sr = company_values.disable_sdbnb_in_sr
		default_expense_account = get_default_account(self.company, COST_OF_GOODS_SOLD)
		is_enabled_sdbnb = company_values.enable_stock_delivered_but_not_billed
		unbilled_rows = (
			self.get_unbilled_original_rows()
			if self.is_return and disable_sdbnb_in_sr and sdbnb_account and is_enabled_sdbnb
			else set()
		)
		for item in self.items:
			if item.get("against_sales_invoice"):
				if sdbnb_account and item.expense_account == sdbnb_account:
					frappe.throw(
						_(
							"Row #{0}: Stock Delivered But Not Billed account cannot be used for items linked to a Sales Invoice"
						).format(item.idx)
					)
			else:
				is_stock_item = frappe.get_cached_value("Item", item.item_code, "is_stock_item")
				# Only stock items
				if is_stock_item and not item.get("is_fixed_asset") and not item.get("is_subcontracted"):
					# Sales Return handling
					if (
						self.is_return
						and disable_sdbnb_in_sr
						and sdbnb_account
						and is_enabled_sdbnb
						and item.dn_detail not in unbilled_rows
					):
						if default_expense_account and (
							not item.expense_account or item.expense_account == sdbnb_account
						):
							item.expense_account = default_expense_account

					elif sdbnb_account and is_enabled_sdbnb:
						item.expense_account = sdbnb_account
					elif sdbnb_account and item.expense_account == sdbnb_account:
						item.expense_account = default_expense_account
			if not item.expense_account and default_expense_account:
				item.expense_account = default_expense_account

	def on_submit(self):
		self.validate_packed_qty()

		# Check for Approving Authority
		frappe.get_cached_doc("Authorization Control").validate_approving_authority(
			self.doctype, self.company, self.base_grand_total, self
		)

		# update delivered qty in sales order
		self.update_status_updater_args()
		self.update_prevdoc_status()
		self.update_pick_list_status()
		self.update_billing_status()

		if not self.is_return:
			self.check_credit_limit()
		elif self.issue_credit_note:
			BillingStatusService(self).make_return_invoice()

		for table_name in ["items", "packed_items"]:
			if not self.get(table_name):
				continue

			self.make_bundle_for_sales_purchase_return(table_name)
			self.make_bundle_using_old_serial_batch_fields(table_name)

		self.validate_standalone_serial_nos_customer()
		# reservations read the delivered serial and batch nos from the bundles
		self.make_packed_item_bundles()
		self.update_stock_reservation_entries()

		# Updating stock ledger should always be called after updating prevdoc status,
		# because updating reserved qty in bin depends upon updated delivered qty in SO
		self.update_stock_ledger()
		self.make_gl_entries()
		self.repost_future_sle_and_gle()
		self.update_project_consumed_material_cost()

	def on_cancel(self):
		super().on_cancel()

		self.check_sales_order_on_hold_or_close("against_sales_order")
		self.check_next_docstatus()

		self.update_status_updater_args()
		self.update_prevdoc_status()
		self.update_billing_status()

		self.update_stock_reservation_entries()

		# Updating stock ledger should always be called after updating prevdoc status,
		# because updating reserved qty in bin depends upon updated delivered qty in SO
		self.update_stock_ledger()

		PackingService(self).cancel_packing_slips()
		self.update_pick_list_status()

		self.make_gl_entries_on_cancel()
		self.repost_future_sle_and_gle()
		self.update_project_consumed_material_cost()
		self.ignore_linked_doctypes = (
			"GL Entry",
			"Stock Ledger Entry",
			"Repost Item Valuation",
			"Serial and Batch Bundle",
			"Quality Inspection",
		)

		self.delete_auto_created_batches()

	def check_credit_limit(self):
		from erpnext.selling.doctype.customer.customer import (
			check_credit_limit,
			is_sales_order_credit_check_bypassed,
		)

		if self.per_billed == 100:
			return

		extra_amount = 0
		validate_against_credit_limit = False
		bypass_credit_limit_check_at_sales_order = is_sales_order_credit_check_bypassed(
			self.customer, self.company
		)

		if bypass_credit_limit_check_at_sales_order:
			for d in self.get("items"):
				if not d.against_sales_invoice:
					validate_against_credit_limit = True
					# Submitted rows are already in customer outstanding, directly or via the Sales Order.
					if self.docstatus == 0 and self.base_net_total:
						extra_amount += d.base_net_amount / self.base_net_total * self.base_grand_total
			if validate_against_credit_limit and not self.base_net_total:
				# Customer outstanding excludes zero-net deliveries, including their freight charges.
				extra_amount = self.base_grand_total
		else:
			for d in self.get("items"):
				if not (d.against_sales_order or d.against_sales_invoice):
					validate_against_credit_limit = True
					break

		if validate_against_credit_limit:
			check_credit_limit(
				self.customer, self.company, bypass_credit_limit_check_at_sales_order, extra_amount
			)

	def validate_packed_qty(self):
		"""Validate that if packed qty exists, it should be equal to qty"""
		PackingService(self).validate_packed_qty()

	def check_next_docstatus(self):
		submit_rv = frappe.get_all(
			"Sales Invoice Item",
			filters={"delivery_note": self.name, "docstatus": 1},
			fields=["parent"],
			as_list=True,
		)
		if submit_rv:
			frappe.throw(_("Sales Invoice {0} has already been submitted").format(submit_rv[0][0]))

		submit_in = frappe.get_all(
			"Installation Note Item",
			filters={"prevdoc_docname": self.name, "docstatus": 1},
			fields=["parent"],
			as_list=True,
		)
		if submit_in:
			frappe.throw(_("Installation Note {0} has already been submitted").format(submit_in[0][0]))

	def update_status(self, status):
		BillingStatusService(self).update_status(status)

	def on_item_close_status_change(self):
		self.update_billing_percentage()

	def update_billing_status(self, update_modified=True):
		BillingStatusService(self).update_billing_status(update_modified)

	def has_unpacked_items(self):
		return PackingService(self).has_unpacked_items()


def get_list_context(context=None):
	from erpnext.controllers.website_list_for_contact import get_list_context

	list_context = get_list_context(context)
	list_context.update(
		{
			"show_sidebar": True,
			"show_search": True,
			"no_breadcrumbs": True,
			"title": _("Shipments"),
			"list_template": "templates/includes/list/list.html",
		}
	)
	return list_context


@frappe.whitelist()
def update_delivery_note_status(docname: str, status: str):
	dn = frappe.get_lazy_doc("Delivery Note", docname)
	dn.check_permission("submit")
	if dn.docstatus != 1:
		frappe.throw(_("Only a submitted Delivery Note can be closed or reopened"))

	dn.update_status(status)
