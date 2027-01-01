# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
from frappe import _
from frappe.contacts.doctype.address.address import get_company_address
from frappe.contacts.doctype.contact.contact import get_default_contact
from frappe.desk.notifications import clear_doctype_notifications
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.model.utils import get_fetch_values
from frappe.query_builder import Case, DocType
from frappe.query_builder.functions import Abs, IfNull, Sum
from frappe.utils import cint, flt, get_link_to_form

from erpnext.accounts.party import CROSS_PARTY_FIELD_NO_MAP, get_due_date
from erpnext.controllers.accounts_controller import _get_taxes_and_charges, merge_taxes
from erpnext.controllers.mapper import get_qty_already_mapped
from erpnext.controllers.selling_controller import SellingController
from erpnext.setup.doctype.terms_and_conditions.terms_and_conditions import clear_inapplicable_terms
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import set_transit_dimensions
from erpnext.stock.doctype.packed_item.packed_item import make_packing_list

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

	def set_actual_qty(self):
		for d in self.get("items"):
			if d.item_code and d.warehouse:
				actual_qty = frappe.db.sql(
					"""select actual_qty from `tabBin`
					where item_code = %s and warehouse = %s""",
					(d.item_code, d.warehouse),
				)
				d.actual_qty = actual_qty and flt(actual_qty[0][0]) or 0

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
		self.validate_putaway_capacity()
		self.update_current_stock()

		if not self.installation_status:
			self.installation_status = "Not Installed"

		self.validate_against_stock_reservation_entries()
		self.reset_default_field_value("set_warehouse", "items", "warehouse")
		self.reset_default_field_value("set_target_warehouse", "items", "target_warehouse")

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
						frappe.bold(_(missing_label)), frappe.bold(item.idx)
					)
				)

		if errors:
			frappe.throw("<br>".join(errors), title=error_title)

	def validate_proj_cust(self):
		"""check for does customer belong to same project as entered.."""
		if self.project and self.customer:
			res = frappe.db.sql(
				"""select name from `tabProject`
				where name = %s and (customer = %s or
					ifnull(customer,'')='')""",
				(self.project, self.customer),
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

		warehouse_item_codes = {}
		for d in self.get("items") + self.get("packed_items"):
			warehouse_item_codes.setdefault(d.warehouse, set()).add(d.item_code)

		if not warehouse_item_codes:
			return

		bin_map = {}
		for warehouse, item_codes in warehouse_item_codes.items():
			for b in frappe.get_all(
				"Bin",
				filters={"item_code": ["in", item_codes], "warehouse": warehouse},
				fields=["item_code", "actual_qty", "projected_qty"],
			):
				bin_map[(b.item_code, warehouse)] = b

		for d in self.get("items"):
			bin_data = bin_map.get((d.item_code, d.warehouse))
			d.actual_qty = bin_data.actual_qty if bin_data else None

		for d in self.get("packed_items"):
			bin_data = bin_map.get((d.item_code, d.warehouse))
			if bin_data:
				d.actual_qty = flt(bin_data.actual_qty)
				d.projected_qty = flt(bin_data.projected_qty)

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
			self.make_return_invoice()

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
		self.validate_produced_serial_nos_against_reservation()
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

		self.cancel_packing_slips()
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

		if frappe.db.exists("Packing Slip", {"docstatus": 1, "delivery_note": self.name}):
			product_bundle_list = self.get_product_bundle_list()
			for item in self.items + self.packed_items:
				if (
					item.item_code not in product_bundle_list
					and flt(item.packed_qty)
					and flt(item.packed_qty) != flt(item.qty)
				):
					frappe.throw(
						_("Row {0}: Packed Qty must be equal to {1} Qty.").format(
							item.idx, frappe.bold(item.doctype)
						)
					)

	def check_next_docstatus(self):
		submit_rv = frappe.db.sql(
			"""select t1.name
			from `tabSales Invoice` t1,`tabSales Invoice Item` t2
			where t1.name = t2.parent and t2.delivery_note = %s and t1.docstatus = 1""",
			(self.name),
		)
		if submit_rv:
			frappe.throw(_("Sales Invoice {0} has already been submitted").format(submit_rv[0][0]))

		submit_in = frappe.db.sql(
			"""select t1.name
			from `tabInstallation Note` t1, `tabInstallation Note Item` t2
			where t1.name = t2.parent and t2.prevdoc_docname = %s and t1.docstatus = 1""",
			(self.name),
		)
		if submit_in:
			frappe.throw(_("Installation Note {0} has already been submitted").format(submit_in[0][0]))

	def cancel_packing_slips(self):
		"""
		Cancel submitted packing slips related to this delivery note
		"""
		res = frappe.db.sql(
			"""SELECT name FROM `tabPacking Slip` WHERE delivery_note = %s
			AND docstatus = 1""",
			self.name,
		)

		if res:
			for r in res:
				ps = frappe.get_doc("Packing Slip", r[0])
				ps.flags.cancelled_by_delivery_note = True
				ps.cancel()
			frappe.msgprint(_("Packing Slip(s) cancelled"))

	def update_status(self, status):
		self.set_status(update=True, status=status)
		self.notify_update()
		clear_doctype_notifications(self)

	def update_billing_status(self, update_modified=True):
		updated_delivery_notes = [self.name]
		if self.is_return and self.return_against:
			updated_delivery_notes.append(self.return_against)

		for d in self.get("items"):
			if d.si_detail and not d.so_detail:
				d.db_set("billed_amt", d.amount, update_modified=update_modified)
			elif d.so_detail:
				updated_delivery_notes += update_billed_amount_based_on_so(d.so_detail, update_modified)

		updated_delivery_notes = set(updated_delivery_notes)
		for dn in updated_delivery_notes:
			dn_doc = self if (dn == self.name) else frappe.get_lazy_doc("Delivery Note", dn)
			update_dn_modified = update_modified and dn != self.return_against
			dn_doc.update_billing_percentage(update_modified=update_dn_modified, reuse_doc=dn_doc is not self)

		# Deliveries and returns of the same Sales Order row can shift which returns are settled.
		update_billing_percentage_of_returns(updated_delivery_notes, already_updated=updated_delivery_notes)

		self.load_from_db()

	def make_return_invoice(self):
		creditable_qty = get_creditable_qty(self)
		if not any(creditable_qty.values()):
			frappe.msgprint(_("No Credit Note was created because the returned items were not invoiced"))
			return

		try:
			return_invoice = make_sales_invoice(self.name)
			return_invoice.is_return = True
			limit_to_creditable_qty(return_invoice, creditable_qty)
			return_invoice.save()
			return_invoice.submit()

			credit_note_link = frappe.utils.get_link_to_form("Sales Invoice", return_invoice.name)

			frappe.msgprint(_("Credit Note {0} has been created automatically").format(credit_note_link))
		except Exception:
			frappe.throw(
				_(
					"Could not create Credit Note automatically, please uncheck 'Issue Credit Note' and submit again"
				)
			)

	def has_unpacked_items(self):
		product_bundle_list = self.get_product_bundle_list()

		for item in self.items + self.packed_items:
			if item.item_code not in product_bundle_list and flt(item.packed_qty) < flt(item.qty):
				return True

		return False

	def get_product_bundle_list(self):
		items_list = [item.item_code for item in self.items]
		return frappe.db.get_all(
			"Product Bundle",
			filters={"new_item_code": ["in", items_list], "disabled": 0},
			pluck="name",
		)


def get_creditable_qty(return_doc, target_doc=None) -> dict:
	stock_qty = get_creditable_stock_qty(return_doc, target_doc)
	return {
		row.name: flt(stock_qty.get(row.name, 0) / (flt(row.conversion_factor) or 1), row.precision("qty"))
		for row in return_doc.items
	}


def get_creditable_stock_qty(return_doc, target_doc=None) -> dict:
	if isinstance(target_doc, str):
		target_doc = frappe.parse_json(target_doc)
	mapped = {}
	for row in (target_doc and target_doc.get("items")) or []:
		if (ref := row.get("dn_detail")) and flt(row.get("qty")) < 0:
			mapped[ref] = mapped.get(ref, 0) + abs(flt(row.get("qty"))) * (
				flt(row.get("conversion_factor")) or 1
			)
	return get_creditable_quantities(
		{return_doc.name: return_doc.return_against}, return_doc.items, mapped=mapped
	)


def get_creditable_quantities(originals: dict, rows: list, *, mapped=None, requested=None) -> dict:
	"""Load billing and settlement once for all returns on a Credit Note."""
	deliveries = list(set(originals.values()))
	original_rows = frappe.get_all(
		"Delivery Note Item",
		filters={"parent": ("in", deliveries)},
		fields=["name", "parent", "item_code", "idx"],
		order_by="idx",
	)
	if not original_rows:
		return {}

	billed = get_billed_stock_qty({row.name for row in original_rows})
	apply_earlier_credits(billed, original_rows, deliveries)
	settled_qty = get_settled_return_qty(deliveries)
	credited_stock_qty = get_credited_stock_qty([row.name for row in rows])
	creditable_qty = {}
	if mapped:
		# Reserve the stock already on the draft, including rows from other returns.
		dn = frappe.qb.DocType("Delivery Note")
		item = frappe.qb.DocType("Delivery Note Item")
		mapped_rows = (
			frappe.qb.from_(item)
			.join(dn)
			.on(dn.name == item.parent)
			.select(item.name, item.dn_detail, item.item_code)
			.where(item.name.isin(list(mapped)) & dn.return_against.isin(deliveries) & (dn.is_return == 1))
			.orderby(item.idx)
			.run(as_dict=True)
		)
		for previous in mapped_rows:
			sources = (
				[previous.dn_detail]
				if previous.dn_detail
				else [d.name for d in original_rows if d.item_code == previous.item_code]
			)
			take_credit(billed, sources, mapped[previous.name])
			credited_stock_qty[previous.name] = (
				credited_stock_qty.get(previous.name, 0) + mapped[previous.name]
			)

	for row in sorted(rows, key=lambda row: not row.dn_detail):
		sources = (
			[row.dn_detail]
			if row.dn_detail
			else [
				d.name
				for d in original_rows
				if d.parent == originals[row.parent] and d.item_code == row.item_code
			]
		)
		factor = flt(row.conversion_factor) or 1
		returned = abs(flt(row.stock_qty) or flt(row.qty) * factor)
		settled = flt(settled_qty.get(row.name)) * factor
		needed = max(returned - settled - flt(credited_stock_qty.get(row.name)), 0)
		if requested is not None:
			needed = min(needed, requested.get(row.name, 0))
		creditable_qty[row.name] = take_credit(billed, sources, needed)

	return creditable_qty


def validate_credit_of_returns(credit_note) -> None:
	"""Reject a credit note that credits more of a return Delivery Note than is still creditable.

	After a draft credit note was made, an invoice can deduct the same return or another credit
	note can credit it. Check again against the submitted documents.
	"""
	credit_rows = [row for row in credit_note.items if row.dn_detail and flt(row.qty) < 0]
	if not credit_rows:
		return

	originals = dict(
		frappe.get_all(
			"Delivery Note",
			filters={
				"name": ("in", list({row.delivery_note for row in credit_rows})),
				"is_return": 1,
				"return_against": ("is", "set"),
			},
			fields=["name", "return_against"],
			as_list=True,
		)
	)
	if not originals:
		return

	return_rows = frappe.get_all(
		"Delivery Note Item",
		filters={"parent": ("in", list(originals))},
		fields=[
			"name",
			"parent",
			"dn_detail",
			"item_code",
			"qty",
			"stock_qty",
			"stock_uom",
			"conversion_factor",
		],
		order_by="idx",
	)
	requested = {}
	first_row = {}
	for row in credit_rows:
		requested[row.dn_detail] = requested.get(row.dn_detail, 0) + abs(flt(row.stock_qty))
		first_row.setdefault(row.dn_detail, row.idx)
	creditable_qty = get_creditable_quantities(originals, return_rows, requested=requested)
	precision = frappe.get_precision("Sales Invoice Item", "stock_qty")
	for return_row in return_rows:
		credited = requested.get(return_row.name, 0)
		creditable = flt(creditable_qty.get(return_row.name))
		if flt(credited - creditable, precision) > 0:
			frappe.throw(
				_(
					"Row #{0}: Only {1} {2} of {3} returned in {4} can still be credited. Invoices or credit notes of {5} already cover the rest."
				).format(
					first_row[return_row.name],
					flt(creditable, precision),
					return_row.stock_uom,
					frappe.bold(return_row.item_code),
					get_link_to_form("Delivery Note", return_row.parent),
					get_link_to_form("Delivery Note", originals[return_row.parent]),
				)
			)


def take_credit(available: dict, sources: list, needed: float) -> float:
	taken = 0.0
	for source in sources:
		take = min(needed - taken, max(flt(available.get(source)), 0))
		available[source] = flt(available.get(source)) - take
		taken += take

	return taken


def apply_earlier_credits(available: dict, original_rows: list, deliveries: list) -> None:
	earlier_credits = get_earlier_credits(original_rows, deliveries)
	for earlier in earlier_credits:
		if earlier.dn_detail in available:
			take_credit(available, [earlier.dn_detail], earlier.stock_qty)

	for earlier in earlier_credits:
		if not earlier.dn_detail:
			sources = [
				d.name
				for d in original_rows
				if d.parent == earlier.return_against and d.item_code == earlier.item_code
			]
			take_credit(available, sources, earlier.stock_qty)


def get_billed_stock_qty(original_rows: set) -> dict:
	si = frappe.qb.DocType("Sales Invoice")
	sii = frappe.qb.DocType("Sales Invoice Item")
	invoiced = {
		row.dn_detail: row
		for row in (
			frappe.qb.from_(sii)
			.join(si)
			.on(si.name == sii.parent)
			.select(sii.dn_detail, Sum(sii.stock_qty).as_("stock_qty"), Sum(sii.amount).as_("amount"))
			.where(
				sii.dn_detail.isin(list(original_rows))
				& (sii.docstatus == 1)
				& ((si.is_return == 0) | (si.update_billed_amount_in_delivery_note == 1))
			)
			.groupby(sii.dn_detail)
		).run(as_dict=True)
	}

	billed_qty = {}
	for row in frappe.get_all(
		"Delivery Note Item",
		filters={"name": ("in", list(original_rows))},
		fields=["name", "billed_amt", "rate", "amount", "qty", "conversion_factor"],
	):
		factor = flt(row.conversion_factor) or 1
		billed_qty[row.name] = get_row_billed_qty(row, invoiced.get(row.name)) * factor

	return billed_qty


def get_row_billed_qty(row, invoiced) -> float:
	direct_qty = flt(invoiced.stock_qty) / (flt(row.conversion_factor) or 1) if invoiced else 0.0
	if not flt(row.rate):
		return direct_qty if invoiced else flt(row.qty)

	direct_amount = flt(invoiced.amount) if invoiced else 0.0
	order_billed_amount = max(flt(row.billed_amt) - direct_amount, 0.0)
	amount_left_for_order = flt(row.amount) - direct_amount
	if 0 < amount_left_for_order <= order_billed_amount:
		# The amount is rounded, so amount / rate can be less than the qty of a fully billed row.
		return max(flt(row.qty), direct_qty)

	return direct_qty + flt(order_billed_amount / flt(row.rate), 6)


def get_earlier_credits(original_rows: list, deliveries: list) -> list:
	"""Credits made from the returns of `original_rows`."""
	dn = frappe.qb.DocType("Delivery Note")
	dni = frappe.qb.DocType("Delivery Note Item")
	sii = frappe.qb.DocType("Sales Invoice Item")
	credits = (
		frappe.qb.from_(sii)
		.join(dni)
		.on(dni.name == sii.dn_detail)
		.join(dn)
		.on(dn.name == dni.parent)
		.select(
			dni.name,
			dn.return_against,
			dni.dn_detail,
			dni.item_code,
			Abs(Sum(sii.stock_qty)).as_("stock_qty"),
		)
		.where((dn.docstatus == 1) & (dn.is_return == 1) & (sii.docstatus == 1) & (sii.qty < 0))
		.groupby(dn.return_against, dni.name, dni.dn_detail, dni.item_code)
	)
	# An OR across both tables can cause a full table scan.
	# UNION lets each branch use its own index and removes overlapping matches.
	linked_to_rows = credits.where(dni.dn_detail.isin([row.name for row in original_rows]))
	against_deliveries = credits.where(dn.return_against.isin(deliveries))
	return linked_to_rows.union(against_deliveries).run(as_dict=True)


def get_settled_return_qty(delivery_note: str | list) -> dict[str, float]:
	"""Qty of each return row against `delivery_note` that its invoices already deducted.

	An invoice made from a Delivery Note or its Sales Order leaves out the returned qty. Once the
	original row is invoiced up to its net qty, these returns are settled and need no credit note.
	Earlier returns are settled first.
	"""
	deliveries = [delivery_note] if isinstance(delivery_note, str) else delivery_note
	dn = frappe.qb.DocType("Delivery Note")
	dn_item = frappe.qb.DocType("Delivery Note Item")
	return_rows = (
		frappe.qb.from_(dn_item)
		.join(dn)
		.on(dn.name == dn_item.parent)
		.select(dn_item.name, dn_item.dn_detail, dn_item.qty, dn_item.conversion_factor)
		.where(
			dn.return_against.isin(deliveries)
			& (dn.is_return == 1)
			& (dn.docstatus == 1)
			& (IfNull(dn_item.dn_detail, "") != "")
		)
		.orderby(dn.posting_date, dn.posting_time, dn.name)
		.run(as_dict=True)
	)
	if not return_rows:
		return {}

	original_rows = {
		row.name: row
		for row in frappe.get_all(
			"Delivery Note Item",
			filters={"parent": ("in", deliveries), "parenttype": "Delivery Note"},
			fields=["name", "qty", "conversion_factor", "so_detail", "si_detail"],
		)
	}
	so_details = {row.so_detail for row in original_rows.values() if row.so_detail}
	invoice_credits = {}
	invoiced_qty = get_invoiced_qty_against_dn(dn_details=list(original_rows))
	if so_details:
		invoiced_qty.update(get_invoiced_qty_based_on_so(so_details, invoice_credits))
	overbilled_qty = get_overbilled_qty_of_delivery_rows(so_details)
	credited_stock_qty = get_credited_stock_qty([row.name for row in return_rows])
	# A return row can use another UOM than its original row: compare qty in the original's UOM.
	# Credited qty needs no deduction, so only the rest of each return can be settled.
	for row in return_rows:
		original_factor = flt(original_rows[row.dn_detail].conversion_factor) or 1
		row.to_original_uom = (flt(row.conversion_factor) or 1) / original_factor
		returned = abs(flt(row.qty)) * row.to_original_uom
		credited = flt(credited_stock_qty.get(row.name)) / original_factor
		row.original_qty = max(returned - credited, 0)

	returned_qty = {}
	for row in return_rows:
		returned_qty[row.dn_detail] = flt(returned_qty.get(row.dn_detail)) + row.original_qty

	qty_precision = frappe.get_precision("Delivery Note Item", "qty")
	settleable_qty = {}
	for original, returned in returned_qty.items():
		returned = flt(returned, qty_precision)
		net_invoiced = flt(invoiced_qty.get(original))
		uninvoiced = flt(flt(original_rows[original].qty) - net_invoiced, qty_precision)
		# Until the net qty is fully invoiced, the next invoice still deducts the returns.
		if original_rows[original].si_detail:
			# Only a credit against the linked invoice can settle this return.
			factor = flt(original_rows[original].conversion_factor) or 1
			settleable_qty[original] = flt(invoice_credits.get(original, 0) / factor, qty_precision)
			continue
		fully_invoiced = returned >= uninvoiced
		settleable = max(min(returned, uninvoiced), 0) if fully_invoiced else 0
		# Billing of the Sales Order row above its net delivered qty covers returned qty.
		overbilled = flt(overbilled_qty.get(original))
		settleable_qty[original] = max(settleable - overbilled, 0)

	settled_qty = {}
	for row in return_rows:
		settled = min(row.original_qty, settleable_qty[row.dn_detail])
		settleable_qty[row.dn_detail] -= settled
		settled_qty[row.name] = flt(settled / row.to_original_uom, qty_precision)

	return settled_qty


def get_overbilled_qty_of_delivery_rows(so_details: set) -> dict[str, float]:
	"""Share the over-billed qty of each Sales Order row between its Delivery Note rows.

	Like billing against the Sales Order, it goes to the earliest deliveries first. Each row takes
	up to its returned qty that its own invoices did not bill.
	"""
	so_overbilled_stock_qty = get_so_overbilled_stock_qty(so_details)
	if not any(so_overbilled_stock_qty.values()):
		return {}

	dn = frappe.qb.DocType("Delivery Note")
	dn_item = frappe.qb.DocType("Delivery Note Item")
	delivery_rows = (
		frappe.qb.from_(dn_item)
		.join(dn)
		.on(dn.name == dn_item.parent)
		.select(dn_item.name, dn_item.parent, dn_item.so_detail, dn_item.qty, dn_item.conversion_factor)
		.where(dn_item.so_detail.isin(list(so_details)) & (dn.docstatus == 1) & (dn.is_return == 0))
		.orderby(dn.posting_date, dn.posting_time, dn.name, dn_item.idx)
		.run(as_dict=True)
	)
	# Return rows have a negative qty. Credited returns are not left to settle.
	return_rows = (
		frappe.qb.from_(dn_item)
		.select(dn_item.name, dn_item.dn_detail, dn_item.stock_qty)
		.where(dn_item.dn_detail.isin([row.name for row in delivery_rows]) & (dn_item.docstatus == 1))
		.run(as_dict=True)
	)
	credited_stock_qty = get_credited_stock_qty([row.name for row in return_rows])
	returned_stock_qty = {}
	for row in return_rows:
		uncredited = abs(flt(row.stock_qty)) - flt(credited_stock_qty.get(row.name))
		returned_stock_qty[row.dn_detail] = flt(returned_stock_qty.get(row.dn_detail)) + max(uncredited, 0)
	invoiced_qty = get_invoiced_qty_against_dn(dn_details=[row.name for row in delivery_rows])

	# Rows, returns and invoices can use different UOMs: share in stock qty.
	qty_precision = frappe.get_precision("Delivery Note Item", "qty")
	overbilled_qty = {}
	for row in delivery_rows:
		factor = flt(row.conversion_factor) or 1
		returned = flt(returned_stock_qty.get(row.name))
		uninvoiced = (flt(row.qty) - flt(invoiced_qty.get(row.name))) * factor
		uninvoiced_returned = max(min(returned, uninvoiced), 0)
		share = min(uninvoiced_returned, so_overbilled_stock_qty[row.so_detail])
		so_overbilled_stock_qty[row.so_detail] -= share
		overbilled_qty[row.name] = flt(share / factor, qty_precision)

	return overbilled_qty


def get_so_overbilled_stock_qty(so_details: set) -> dict[str, float]:
	"""Stock qty of each Sales Order row invoiced above its net delivered stock qty (deliveries
	less returns), limited to the stock qty invoiced directly against the Sales Order."""
	if not so_details:
		return {}

	si = frappe.qb.DocType("Sales Invoice")
	si_item = frappe.qb.DocType("Sales Invoice Item")
	billed = (
		frappe.qb.from_(si_item)
		.join(si)
		.on(si.name == si_item.parent)
		.select(
			si_item.so_detail,
			Sum(si_item.stock_qty),
			Sum(Case().when(IfNull(si_item.dn_detail, "") == "", si_item.stock_qty).else_(0)),
		)
		.where(
			si_item.so_detail.isin(list(so_details))
			& (si_item.docstatus == 1)
			# Credits that update the Sales Order billing reduce the billed qty.
			& ((si.is_return == 0) | (si.update_billed_amount_in_sales_order == 1))
			& (si.update_stock == 0)
		)
		.groupby(si_item.so_detail)
		.run()
	)
	billed_qty = {so_detail: qty for so_detail, qty, _so_qty in billed}
	# Invoices made from a Delivery Note leave out its returns, so they do not cover them.
	billed_against_so_qty = {so_detail: so_qty for so_detail, _qty, so_qty in billed}

	# Return rows have a negative qty, so the sum is the net delivered qty.
	dn_item = frappe.qb.DocType("Delivery Note Item")
	delivered_qty = dict(
		frappe.qb.from_(dn_item)
		.select(dn_item.so_detail, Sum(dn_item.stock_qty))
		.where(dn_item.so_detail.isin(list(so_details)) & (dn_item.docstatus == 1))
		.groupby(dn_item.so_detail)
		.run()
	)

	qty_precision = frappe.get_precision("Delivery Note Item", "stock_qty")
	overbilled_qty = {}
	for so_detail in so_details:
		overbilled = flt(flt(billed_qty.get(so_detail)) - flt(delivered_qty.get(so_detail)), qty_precision)
		overbilled_qty[so_detail] = max(min(overbilled, flt(billed_against_so_qty.get(so_detail))), 0)

	return overbilled_qty


def get_credited_stock_qty(return_rows: list[str]) -> dict[str, float]:
	"""Stock qty that credit notes credited on each return row."""
	if not return_rows:
		return {}

	si_item = frappe.qb.DocType("Sales Invoice Item")
	credits = (
		frappe.qb.from_(si_item)
		.select(si_item.dn_detail, Sum(si_item.stock_qty))
		.where(si_item.dn_detail.isin(return_rows) & (si_item.docstatus == 1))
		.groupby(si_item.dn_detail)
		.run()
	)
	return {return_row: abs(flt(stock_qty)) for return_row, stock_qty in credits}


def update_billing_percentage_of_returns(delivery_notes: set, already_updated: set) -> None:
	"""Update the returns against `delivery_notes`, except the ones in `already_updated`."""
	if not delivery_notes:
		return

	returns = [
		sales_return
		for sales_return in frappe.get_all(
			"Delivery Note",
			filters={"return_against": ("in", list(delivery_notes)), "is_return": 1, "docstatus": 1},
			fields=["name", "return_against"],
		)
		if sales_return.name not in already_updated
	]
	if not returns:
		return

	# Settlement is per original row, so one read for all originals gives the same qty per return row.
	originals = list({sales_return.return_against for sales_return in returns})
	settled_return_qty = get_settled_return_qty(originals)
	# Side effect on other documents, like for `return_against`: keep their modified timestamp.
	for sales_return in returns:
		frappe.get_lazy_doc("Delivery Note", sales_return.name).update_billing_percentage(
			update_modified=False, settled_return_qty=settled_return_qty, reuse_doc=True
		)


def get_return_billing_percentage(return_doc, settled_qty=None) -> float:
	"""Billed percentage of a return, counting returns deducted on the original's invoice as credited."""
	if settled_qty is None:
		settled_qty = get_settled_return_qty(return_doc.return_against)

	# Read fresh values; billed_amt is set on the rows just before this runs.
	items = frappe.get_all(
		"Delivery Note Item",
		filters={"parent": return_doc.name, "parenttype": "Delivery Note"},
		fields=["name", "qty", "amount", "billed_amt"],
	)
	# A zero-value return has no amount to bill against, so bill it by qty.
	if not any(flt(item.amount) for item in items):
		credited_qty = get_invoiced_qty_against_dn(dn_details=[item.name for item in items])
		for item in items:
			item.amount, item.billed_amt = item.qty, credited_qty.get(item.name, 0)

	total_amount = total_billed = 0.0
	for item in items:
		amount = abs(flt(item.amount))
		settled_amount = amount * flt(settled_qty.get(item.name)) / abs(flt(item.qty)) if item.qty else 0
		total_amount += amount
		total_billed += min(abs(flt(item.billed_amt)) + settled_amount, amount)

	return round(total_billed / total_amount * 100, 6) if total_amount else 0


def get_zero_amount_billing_percentage(delivery_note) -> float:
	"""Billed percentage of a zero-amount Delivery Note, by invoiced qty."""
	invoiced_qty = get_invoiced_qty_against_dn(delivery_note=delivery_note.name)
	if so_details := {item.so_detail for item in delivery_note.items if item.so_detail}:
		invoiced_qty.update(get_invoiced_qty_based_on_so(so_details))

	total_qty = total_billed = 0.0
	for item in delivery_note.items:
		# returned_qty is in stock UOM; bring it to the row's UOM
		returned_qty = flt(item.returned_qty) / (flt(item.conversion_factor) or 1)
		net_qty = flt(flt(item.qty) - returned_qty, item.precision("qty"))
		if not net_qty:
			continue

		# A row delivered against a Sales Invoice is invoiced in full.
		row_invoiced_qty = invoiced_qty.get(item.name, flt(item.qty) if item.si_detail else 0)
		total_qty += abs(net_qty)
		# UOM rounding can leave a fully returned row slightly over-returned: never bill below zero.
		total_billed += abs(net_qty) * max(min(flt(row_invoiced_qty) / net_qty, 1), 0)

	return round(total_billed / total_qty * 100, 6) if total_qty else 0


def limit_to_creditable_qty(return_invoice, creditable_qty: dict) -> None:
	rows = []
	for row in return_invoice.items:
		qty = flt(creditable_qty.get(row.dn_detail))
		if qty:
			row.qty = -min(abs(flt(row.qty)), qty)
			rows.append(row)

	return_invoice.set("items", rows)


def update_billed_amount_based_on_so(so_detail, update_modified=True):
	so_details = [so_detail]
	dn_details = get_delivery_rows_against_so(so_details)
	billed_against_so, credits = get_billed_against_so_for_fifo(so_details, dn_details, "amount")
	billed_against_dns = get_billed_amount_against_dn([dnd.name for dnd in dn_details if not dnd.si_detail])

	precision = frappe.get_precision("Delivery Note Item", "billed_amt")
	updated_dn = []
	for dnd in dn_details:
		pending_against_so = billed_against_so.get(dnd.so_detail) or 0

		# If delivered against Sales Invoice
		if dnd.si_detail:
			billed_amt_against_dn = flt(dnd.amount) - credits.get(dnd.name, 0)
		else:
			# Get billed amount directly against Delivery Note
			billed_amt_against_dn = billed_against_dns.get(dnd.name) or 0

		# Distribute billed amount directly against SO between DNs based on FIFO
		if not dnd.si_detail and pending_against_so > 0 and billed_amt_against_dn < dnd.amount:
			pending_to_bill = flt(dnd.amount) - billed_amt_against_dn
			if pending_to_bill <= pending_against_so:
				billed_amt_against_dn += pending_to_bill
				pending_against_so -= pending_to_bill
			else:
				billed_amt_against_dn += pending_against_so
				pending_against_so = 0

		billed_against_so[dnd.so_detail] = pending_against_so
		frappe.db.set_value(
			"Delivery Note Item",
			dnd.name,
			"billed_amt",
			flt(billed_amt_against_dn, precision),
			update_modified=update_modified,
		)

		updated_dn.append(dnd.parent)

	return updated_dn


def get_invoice_credits(rows: list, field: str, as_on_date=None) -> dict:
	"""Allocate each invoice item's credits once, even if it made several deliveries."""
	invoice_items = {row.si_detail for row in rows if row.si_detail}
	if not invoice_items:
		return {}

	si = frappe.qb.DocType("Sales Invoice")
	item = frappe.qb.DocType("Sales Invoice Item")
	query = (
		frappe.qb.from_(item)
		.join(si)
		.on(si.name == item.parent)
		.select(item.sales_invoice_item, Sum(item[field]))
		.where(
			item.sales_invoice_item.isin(list(invoice_items))
			& (si.docstatus == 1)
			& (si.is_return == 1)
			& (si.update_stock == 0)
			& (si.update_billed_amount_in_delivery_note == 1)
			& (si.update_billed_amount_in_sales_order == 1)
			& (IfNull(item.dn_detail, "") == "")
		)
		.groupby(item.sales_invoice_item)
	)
	if as_on_date:
		query = query.where(si.posting_date <= as_on_date)

	remaining = {name: -flt(value) for name, value in query.run()}
	credits = {}
	for row in rows:
		if remaining.get(row.si_detail, 0) > 0:
			credit = min(flt(row[field]), remaining[row.si_detail])
			credits[row.name] = credit
			remaining[row.si_detail] -= credit
	return credits


def get_billed_against_so_for_fifo(so_details, dn_details: list, field: str) -> tuple[dict, dict]:
	"""Reserve only the net billing of invoice-linked deliveries before FIFO."""
	billed = get_billed_against_so(so_details, field)
	credits = get_invoice_credits(dn_details, field)
	for row in dn_details:
		if row.si_detail:
			net = flt(row[field]) - credits.get(row.name, 0)
			billed[row.so_detail] = flt(billed.get(row.so_detail)) - net

	return {detail: max(flt(value), 0) for detail, value in billed.items()}, credits


def get_billed_against_so(so_details, field: str) -> dict:
	"""Sum of `field` per Sales Order row, invoiced directly against the Sales Order."""
	si = frappe.qb.DocType("Sales Invoice").as_("si")
	si_item = frappe.qb.DocType("Sales Invoice Item").as_("si_item")

	return dict(
		frappe.qb.from_(si_item)
		.join(si)
		.on(si.name == si_item.parent)
		.select(si_item.so_detail, Sum(si_item[field]))
		.where(
			(si_item.so_detail.isin(list(so_details)))
			& ((si_item.dn_detail.isnull()) | (si_item.dn_detail == ""))
			& (si_item.docstatus == 1)
			& (si.update_stock == 0)
		)
		.groupby(si_item.so_detail)
		.run()
	)


def get_delivery_rows_against_so(so_details) -> list:
	"""Submitted Delivery Note rows (not returns) against the Sales Order rows, oldest first."""
	dn = frappe.qb.DocType("Delivery Note").as_("dn")
	dn_item = frappe.qb.DocType("Delivery Note Item").as_("dn_item")

	return (
		frappe.qb.from_(dn)
		.from_(dn_item)
		.select(
			dn_item.name,
			dn_item.parent,
			dn_item.so_detail,
			dn_item.si_detail,
			dn_item.amount,
			dn_item.qty,
			dn_item.stock_qty,
			dn_item.returned_qty,
			dn_item.conversion_factor,
		)
		.where(
			(dn.name == dn_item.parent)
			& (dn_item.so_detail.isin(list(so_details)))
			& (dn.docstatus == 1)
			& (dn.is_return == 0)
		)
		.orderby(dn.posting_date, dn.posting_time, dn.name, dn_item.idx)
		.run(as_dict=True)
	)


def get_billed_amount_against_dn(dn_details: list[str]) -> dict:
	if not dn_details:
		return {}

	si_item = frappe.qb.DocType("Sales Invoice Item")
	return dict(
		frappe.qb.from_(si_item)
		.select(si_item.dn_detail, Sum(si_item.amount))
		.where(si_item.dn_detail.isin(dn_details) & (si_item.docstatus == 1))
		.groupby(si_item.dn_detail)
		.run()
	)


def get_invoiced_qty_against_dn(
	*, delivery_note: str | None = None, dn_details: list[str] | None = None
) -> dict[str, float]:
	"""Return directly invoiced qty in the UOM of the Delivery Note row, excluding returns that do
	not update DN billing."""
	si = frappe.qb.DocType("Sales Invoice").as_("si")
	si_item = frappe.qb.DocType("Sales Invoice Item").as_("si_item")
	dn_item = frappe.qb.DocType("Delivery Note Item").as_("dn_item")

	# Invoices and credits can use another UOM than the Delivery Note row.
	query = (
		frappe.qb.from_(si_item)
		.join(si)
		.on(si.name == si_item.parent)
		.join(dn_item)
		.on(dn_item.name == si_item.dn_detail)
		.select(si_item.dn_detail, (Sum(si_item.stock_qty) / dn_item.conversion_factor).as_("qty"))
		.where(
			(si_item.docstatus == 1) & ((si.is_return == 0) | (si.update_billed_amount_in_delivery_note == 1))
		)
		.groupby(si_item.dn_detail, dn_item.conversion_factor)
	)

	if delivery_note:
		query = query.where(si_item.delivery_note == delivery_note)
	if dn_details is not None:
		query = query.where(si_item.dn_detail.isin(dn_details))

	return {row.dn_detail: flt(row.qty) for row in query.run(as_dict=True)}


def get_invoiced_qty_based_on_so(so_details: set, invoice_credits: dict | None = None) -> dict[str, float]:
	"""Invoiced qty per Delivery Note Item, distributed FIFO like the amount side."""
	dn_details = get_delivery_rows_against_so(so_details)
	# The returns of a delivery made from an invoice stay with that invoice: credit or deduct
	# them there.
	billed_stock_qty_against_so, credits = get_billed_against_so_for_fifo(so_details, dn_details, "stock_qty")
	if invoice_credits is not None:
		invoice_credits.update(credits)

	billed_qty_against_dns = {}
	if dn_details_without_si := [dnd.name for dnd in dn_details if not dnd.si_detail]:
		billed_qty_against_dns = get_invoiced_qty_against_dn(dn_details=dn_details_without_si)

	qty_map = {}
	for dnd in dn_details:
		pending_against_so = billed_stock_qty_against_so.get(dnd.so_detail) or 0
		# Cap FIFO capacity at net delivered qty so returns free qty for later DNs.
		# Returned qty is in stock UOM: distribute in stock qty.
		factor = flt(dnd.conversion_factor) or 1
		net_stock_qty = flt(dnd.stock_qty) - flt(dnd.returned_qty)

		if dnd.si_detail:
			billed_stock_qty = min(net_stock_qty, flt(dnd.stock_qty) - credits.get(dnd.name, 0))
		else:
			billed_stock_qty = flt(billed_qty_against_dns.get(dnd.name)) * factor

		# Distribute qty billed directly against SO between DNs based on FIFO
		pending_to_bill = net_stock_qty - billed_stock_qty
		if not dnd.si_detail and pending_against_so > 0 and pending_to_bill > 0:
			share = min(pending_to_bill, pending_against_so)
			billed_stock_qty += share
			billed_stock_qty_against_so[dnd.so_detail] = pending_against_so - share

		qty_map[dnd.name] = flt(billed_stock_qty / factor)

	return qty_map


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


def get_invoiced_qty_map(delivery_note):
	"""returns a map: {dn_detail: invoiced_qty}"""
	sii = DocType("Sales Invoice Item")
	dni = DocType("Delivery Note Item")

	invoiced_qty_map = frappe._dict(
		(
			frappe.qb.from_(sii)
			.join(dni)
			.on(dni.name == sii.dn_detail)
			.select(dni.name, (Sum(sii.qty * sii.conversion_factor) / dni.conversion_factor).as_("qty"))
			.where((sii.delivery_note == delivery_note) & (sii.docstatus == 1))
			.groupby(dni.name)
		).run()
	)

	return invoiced_qty_map


def get_returned_qty_map(delivery_note):
	"""returns a map: {so_detail: returned_qty}"""
	dn = DocType("Delivery Note")
	dni = DocType("Delivery Note Item")
	returned_against = DocType("Delivery Note Item").as_("returned_against")

	returned_qty_map = frappe._dict(
		(
			frappe.qb.from_(dni)
			.join(dn)
			.on(dn.name == dni.parent)
			.join(returned_against)
			.on(returned_against.name == dni.dn_detail)
			.select(
				returned_against.name,
				(Sum(Abs(dni.qty) * dni.conversion_factor) / returned_against.conversion_factor).as_("qty"),
			)
			.where(
				(dn.docstatus == 1)
				& (dn.is_return == 1)
				& (dn.return_against == delivery_note)
				& (dni.qty <= 0)
			)
			.groupby(returned_against.name)
		).run()
	)

	return returned_qty_map


@frappe.whitelist()
def make_sales_invoice(
	source_name: str, target_doc: Document | str | None = None, args: dict | str | None = None
):
	if args is None:
		args = {}
	if isinstance(args, str):
		args = json.loads(args)

	doc = frappe.get_doc("Delivery Note", source_name)
	if doc.status == "Closed":
		frappe.throw(_("Delivery Note {0} is closed and cannot be invoiced").format(frappe.bold(doc.name)))

	to_make_invoice_qty_map = {}
	returned_qty_map = get_returned_qty_map(source_name)
	invoiced_qty_map = get_invoiced_qty_map(source_name)
	if doc.is_return and doc.return_against:
		# Credit only what the original's invoices billed and did not already deduct or credit.
		creditable_qty = get_creditable_qty(doc, target_doc)
		invoiced_qty_map = {row.name: row.qty + flt(creditable_qty.get(row.name)) for row in doc.items}
	else:
		for ref, qty in get_qty_already_mapped(target_doc, "dn_detail").items():
			invoiced_qty_map[ref] = invoiced_qty_map.get(ref, 0) + qty

	def set_missing_values(source, target):
		target.update_stock = 0
		target.run_method("set_missing_values")
		target.run_method("set_po_nos")

		if len(target.get("items")) == 0:
			frappe.throw(_("All these items have already been Invoiced/Returned"))

		if args and args.get("merge_taxes"):
			merge_taxes(source, target)

		target.run_method("calculate_taxes_and_totals")

		# set company address
		if source.company_address:
			target.update({"company_address": source.company_address})
		else:
			# set company address
			target.update(get_company_address(target.company))

		if target.company_address:
			target.update(get_fetch_values("Sales Invoice", "company_address", target.company_address))

	def update_item(source_doc, target_doc, source_parent):
		target_doc.qty = to_make_invoice_qty_map[source_doc.name]
		target_doc._old_name = source_doc.name

	def get_pending_qty(item_row):
		pending_qty = item_row.qty - invoiced_qty_map.get(item_row.name, 0)

		returned_qty = 0
		if returned_qty_map.get(item_row.name, 0) > 0:
			returned_qty = flt(returned_qty_map.get(item_row.name, 0))
			returned_qty_map[item_row.name] -= pending_qty

		if returned_qty:
			if returned_qty >= pending_qty:
				pending_qty = 0
				returned_qty -= pending_qty
			else:
				pending_qty -= returned_qty
				returned_qty = 0

		to_make_invoice_qty_map[item_row.name] = pending_qty

		return pending_qty

	def select_item(d):
		filtered_items = args.get("filtered_children", [])
		child_filter = d.name in filtered_items if filtered_items else True
		return child_filter and not d.si_detail

	doc = get_mapped_doc(
		"Delivery Note",
		source_name,
		{
			"Delivery Note": {
				"doctype": "Sales Invoice",
				"field_map": {"is_return": "is_return"},
				"validation": {"docstatus": ["=", 1]},
			},
			"Delivery Note Item": {
				"doctype": "Sales Invoice Item",
				"field_map": {
					"name": "dn_detail",
					"parent": "delivery_note",
					"so_detail": "so_detail",
					"against_sales_order": "sales_order",
					"cost_center": "cost_center",
				},
				"postprocess": update_item,
				"filter": lambda d: get_pending_qty(d) <= 0
				if not doc.get("is_return")
				else get_pending_qty(d) >= 0,
				"condition": select_item,
			},
			"Sales Taxes and Charges": {
				"doctype": "Sales Taxes and Charges",
				"reset_value": not (args and args.get("merge_taxes")),
				"ignore": args.get("merge_taxes") if args else 0,
			},
			"Sales Team": {
				"doctype": "Sales Team",
				"field_map": {"incentives": "incentives"},
				"add_if_empty": True,
			},
		},
		target_doc,
		set_missing_values,
	)

	automatically_fetch_payment_terms = cint(
		frappe.get_single_value("Accounts Settings", "automatically_fetch_payment_terms")
	)

	if doc.is_return:
		# A credit note made from a return Delivery Note should roll back the billed
		# amount on the linked Sales Order too, so that per_billed stays consistent with
		# per_delivered (which the return already reset).
		doc.update_billed_amount_in_sales_order = True
	else:
		so, doctype, fieldname = doc.get_order_details()
		if (
			doc.linked_order_has_payment_terms(so, fieldname, doctype)
			and not automatically_fetch_payment_terms
		):
			payment_terms_template = frappe.db.get_value(doctype, so, "payment_terms_template")
			doc.payment_terms_template = payment_terms_template
			doc.due_date = get_due_date(
				doc.posting_date,
				"Customer",
				doc.customer,
				doc.company,
				template_name=doc.payment_terms_template,
			)

		elif automatically_fetch_payment_terms:
			doc.set_payment_schedule()

	return doc


@frappe.whitelist()
def make_delivery_trip(
	source_name: str, target_doc: str | dict | Document | None = None, kwargs: dict | None = None
):
	docstatus, company = frappe.db.get_value("Delivery Note", source_name, ["docstatus", "company"])
	if docstatus == 2:
		frappe.throw(_("Delivery Note {0} is cancelled").format(source_name))

	if not target_doc:
		target_doc = frappe.new_doc("Delivery Trip")
		target_doc.company = company

	def update_address(source_doc, target_doc, source_parent):
		target_doc.address = source_doc.shipping_address_name or source_doc.customer_address
		target_doc.customer_address = source_doc.shipping_address or source_doc.address_display

	doclist = get_mapped_doc(
		"Delivery Note",
		source_name,
		{
			"Delivery Note": {
				"doctype": "Delivery Stop",
				"on_parent": target_doc,
				"field_map": {
					"name": "delivery_note",
					"contact_person": "contact",
					"contact_display": "customer_contact",
				},
				"postprocess": update_address,
			},
		},
		ignore_child_tables=True,
	)

	return doclist


@frappe.whitelist()
def make_installation_note(
	source_name: str, target_doc: str | dict | Document | None = None, kwargs: dict | None = None
):
	from erpnext.controllers.sales_and_purchase_return import get_returned_serial_nos
	from erpnext.stock.utils import get_valid_serial_nos

	# returned_qty_map is keyed by DN Item row and already in the row's sales UOM
	returned_qty_map = get_returned_qty_map(source_name)

	def update_item(obj, target, source_parent):
		target.qty = flt(obj.qty) - flt(returned_qty_map.get(obj.name, 0)) - flt(obj.installed_qty)

		if obj.serial_no:
			returned = set(get_returned_serial_nos(obj, source_parent))
			target.serial_no = "\n".join(s for s in get_valid_serial_nos(obj.serial_no) if s not in returned)
		else:
			target.serial_no = obj.serial_no

	doclist = get_mapped_doc(
		"Delivery Note",
		source_name,
		{
			"Delivery Note": {"doctype": "Installation Note", "validation": {"docstatus": ["=", 1]}},
			"Delivery Note Item": {
				"doctype": "Installation Note Item",
				"field_map": {
					"name": "prevdoc_detail_docname",
					"parent": "prevdoc_docname",
					"parenttype": "prevdoc_doctype",
				},
				"postprocess": update_item,
				"condition": lambda doc: doc.installed_qty
				< flt(doc.qty) - flt(returned_qty_map.get(doc.name, 0)),
			},
		},
		target_doc,
	)

	return doclist


@frappe.whitelist()
def make_packing_slip(source_name, target_doc=None):
	def set_missing_values(source, target):
		target.run_method("set_missing_values")

	def update_item(obj, target, source_parent):
		target.qty = flt(obj.qty) - flt(obj.packed_qty)

	doclist = get_mapped_doc(
		"Delivery Note",
		source_name,
		{
			"Delivery Note": {
				"doctype": "Packing Slip",
				"field_map": {"name": "delivery_note", "letter_head": "letter_head"},
				"validation": {"docstatus": ["=", 0]},
			},
			"Delivery Note Item": {
				"doctype": "Packing Slip Item",
				"field_map": {
					"item_code": "item_code",
					"item_name": "item_name",
					"batch_no": "batch_no",
					"description": "description",
					"qty": "qty",
					"uom": "stock_uom",
					"name": "dn_detail",
				},
				"postprocess": update_item,
				"condition": lambda item: (
					not frappe.db.exists("Product Bundle", {"new_item_code": item.item_code, "disabled": 0})
					and flt(item.packed_qty) < flt(item.qty)
				),
			},
			"Packed Item": {
				"doctype": "Packing Slip Item",
				"field_map": {
					"item_code": "item_code",
					"item_name": "item_name",
					"batch_no": "batch_no",
					"description": "description",
					"qty": "qty",
					"name": "pi_detail",
				},
				"postprocess": update_item,
				"condition": lambda item: (flt(item.packed_qty) < flt(item.qty)),
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


@frappe.whitelist()
def make_shipment(source_name: str, target_doc: str | dict | Document | None = None):
	def postprocess(source, target):
		target.append(
			"shipment_delivery_note", {"delivery_note": source.name, "grand_total": source.base_grand_total}
		)

		user = frappe.db.get_value(
			"User", frappe.session.user, ["email", "full_name", "phone", "mobile_no"], as_dict=1
		)
		target.pickup_contact_email = user.email
		pickup_contact_display = f"{user.full_name}"
		if user:
			if user.email:
				pickup_contact_display += "<br>" + user.email
			if user.phone:
				pickup_contact_display += "<br>" + user.phone
			if user.mobile_no and not user.phone:
				pickup_contact_display += "<br>" + user.mobile_no
		target.pickup_contact = pickup_contact_display

		# As we are using session user details in the pickup_contact then pickup_contact_person will be session user
		target.pickup_contact_person = frappe.session.user

		contact_person = source.contact_person or get_default_contact("Customer", source.customer)
		if contact_person:
			contact = frappe.db.get_value(
				"Contact", contact_person, ["email_id", "phone", "mobile_no"], as_dict=1
			)

			delivery_contact_display = source.contact_display or contact_person or ""
			if contact and not source.contact_display:
				if contact.email_id:
					delivery_contact_display += "<br>" + contact.email_id
				if contact.phone:
					delivery_contact_display += "<br>" + contact.phone
				if contact.mobile_no and not contact.phone:
					delivery_contact_display += "<br>" + contact.mobile_no

			target.delivery_contact_name = contact_person
			if contact and contact.email_id and not target.delivery_contact_email:
				target.delivery_contact_email = contact.email_id
			target.delivery_contact = delivery_contact_display

		if source.shipping_address_name:
			target.delivery_address_name = source.shipping_address_name
			target.delivery_address = source.shipping_address
		elif source.customer_address:
			target.delivery_address_name = source.customer_address
			target.delivery_address = source.address_display

	doclist = get_mapped_doc(
		"Delivery Note",
		source_name,
		{
			"Delivery Note": {
				"doctype": "Shipment",
				"field_map": {
					"base_grand_total": "value_of_goods",
					"company": "pickup_company",
					"company_address": "pickup_address_name",
					"company_address_display": "pickup_address",
					"customer": "delivery_customer",
					"contact_person": "delivery_contact_name",
					"contact_email": "delivery_contact_email",
				},
				"validation": {"docstatus": ["=", 1], "is_return": ["=", 0]},
			},
		},
		target_doc,
		postprocess,
	)

	return doclist


@frappe.whitelist()
def make_sales_return(source_name, target_doc=None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("Delivery Note", source_name, target_doc)


@frappe.whitelist()
def update_delivery_note_status(docname: str, status: str):
	dn = frappe.get_lazy_doc("Delivery Note", docname)
	dn.check_permission("submit")
	if dn.docstatus != 1:
		frappe.throw(_("Only a submitted Delivery Note can be closed or reopened"))

	dn.update_status(status)


@frappe.whitelist()
def make_inter_company_purchase_receipt(source_name, target_doc=None):
	return make_inter_company_transaction("Delivery Note", source_name, target_doc)


def make_inter_company_transaction(doctype, source_name, target_doc=None):
	from erpnext.accounts.doctype.sales_invoice.sales_invoice import (
		clear_item_tax_template_of_other_company,
		get_inter_company_details,
		set_purchase_references,
		update_address,
		update_taxes,
		validate_inter_company_transaction,
	)

	if doctype == "Delivery Note":
		source_doc = frappe.get_doc(doctype, source_name)
		target_doctype = "Purchase Receipt"
		source_document_warehouse_field = "target_warehouse"
		target_document_warehouse_field = "from_warehouse"
	else:
		source_doc = frappe.get_doc(doctype, source_name)
		target_doctype = "Delivery Note"
		source_document_warehouse_field = "from_warehouse"
		target_document_warehouse_field = "target_warehouse"

	validate_inter_company_transaction(source_doc, doctype)
	details = get_inter_company_details(source_doc, doctype)
	accepted_returns = get_accepted_returned_qty(source_doc) if doctype == "Purchase Receipt" else {}

	def set_missing_values(source, target):
		target.conversion_rate = target.plc_conversion_rate = 0
		target.run_method("set_missing_values")
		set_purchase_references(target)

		if target.doctype == "Purchase Receipt":
			master_doctype = "Purchase Taxes and Charges Template"
		else:
			master_doctype = "Sales Taxes and Charges Template"

		if not target.get("taxes") and target.get("taxes_and_charges"):
			for tax in _get_taxes_and_charges(master_doctype, target.get("taxes_and_charges")):
				target.append("taxes", tax)

		if not target.get("items"):
			if target.doctype == "Delivery Note":
				frappe.throw(_("All items have already been delivered"))

			frappe.throw(_("All items have already been received"))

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

		target_doc.inter_company_invoice_reference = source_doc.name
		clear_inapplicable_terms(target_doc)
		if target_doc.doctype == "Purchase Receipt":
			target_doc.company = details.get("company")
			target_doc.supplier = details.get("party")
			target_doc.buying_price_list = source_doc.selling_price_list
			target_doc.is_internal_supplier = 1
			target_doc.inter_company_reference = source_doc.name

			# Invert the address on target doc creation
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
			target_doc.company_address = source_doc.supplier_address
			target_doc.selling_price_list = source_doc.buying_price_list
			target_doc.is_internal_customer = 1
			target_doc.inter_company_reference = source_doc.name

			# Invert the address on target doc creation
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

	def update_item(source, target, source_parent):
		if source_parent.doctype == "Delivery Note":
			target.qty = get_pending_receipt_qty(source)

		if source_parent.doctype == "Purchase Receipt":
			target.qty = flt(source.qty) - flt(accepted_returns.get(source.name))

		if source.get("use_serial_batch_fields"):
			target.set("use_serial_batch_fields", 1)

		if (source.get("serial_no") or source.get("batch_no")) and not source.get("serial_and_batch_bundle"):
			target.set("use_serial_batch_fields", 1)

		set_transit_dimensions(source, target)
		clear_item_tax_template_of_other_company(target, details.get("company"))

	bundle_rows = {d.parent_detail_docname: d for d in source_doc.get("packed_items") or []}
	bundle_rows = {d.name: d for d in source_doc.items if d.name in bundle_rows}
	table_maps = {
		doctype: {
			"doctype": target_doctype,
			"validation": {"docstatus": ["=", 1]},
			"postprocess": update_details,
			"field_no_map": [*CROSS_PARTY_FIELD_NO_MAP, "set_warehouse"],
		},
		doctype + " Item": {
			"doctype": target_doctype + " Item",
			"field_map": {
				source_document_warehouse_field: target_document_warehouse_field,
				"name": "delivery_note_item",
				"purchase_order": "purchase_order",
				"purchase_order_item": "purchase_order_item",
				"material_request": "material_request",
				"Material_request_item": "material_request_item",
			},
			"field_no_map": ["warehouse"],
			"condition": lambda item: has_pending_inter_company_qty(item, doctype, accepted_returns)
			and item.name not in bundle_rows,
			"postprocess": update_item,
		},
	}
	if doctype == "Delivery Note" and bundle_rows:
		table_maps["Packed Item"] = get_component_receipt_map(bundle_rows)

	return get_mapped_doc(doctype, source_name, table_maps, target_doc, set_missing_values)


def has_pending_inter_company_qty(item, doctype: str, accepted_returns: dict | None = None) -> bool:
	if doctype == "Purchase Receipt":
		return flt(item.qty) - flt((accepted_returns or {}).get(item.name)) > 0

	return get_pending_receipt_qty(item) > 0


def get_accepted_returned_qty(receipt) -> dict:
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import get_returned_qty_of_rows

	return get_returned_qty_of_rows([d.name for d in receipt.items])


def get_pending_receipt_qty(item) -> float:
	returned_qty = flt(item.get("returned_qty")) / (flt(item.get("conversion_factor")) or 1)
	return flt(item.qty) - returned_qty - flt(item.get("received_qty"))


def get_component_receipt_map(bundle_rows: dict) -> dict:
	def update_component(source, target, source_parent):
		target.qty = get_pending_component_qty(source, bundle_rows[source.parent_detail_docname])
		target.rate = flt(source.incoming_rate)
		if source.get("use_serial_batch_fields") or source.get("serial_no") or source.get("batch_no"):
			target.set("use_serial_batch_fields", 1)

		set_transit_dimensions(source, target)

	return {
		"doctype": "Purchase Receipt Item",
		"field_map": {"target_warehouse": "from_warehouse", "name": "delivery_note_packed_item"},
		"field_no_map": ["warehouse"],
		"condition": lambda packed: packed.parent_detail_docname in bundle_rows
		and get_pending_component_qty(packed, bundle_rows[packed.parent_detail_docname]) > 0,
		"postprocess": update_component,
	}


def get_pending_component_qty(packed_item, bundle_row) -> float:
	bundle_qty = flt(bundle_row.stock_qty or bundle_row.qty)
	if not bundle_qty:
		return 0.0

	kept_share = 1 - flt(bundle_row.returned_qty) / bundle_qty
	return flt(packed_item.qty) * kept_share - flt(packed_item.get("received_qty"))
