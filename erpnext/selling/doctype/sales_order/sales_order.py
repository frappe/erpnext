# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json
from collections import defaultdict
from typing import Literal

import frappe
import frappe.utils
from frappe import _, qb
from frappe.contacts.doctype.address.address import get_company_address
from frappe.desk.notifications import clear_doctype_notifications
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.model.utils import get_fetch_values
from frappe.query_builder import Case, Criterion
from frappe.query_builder.functions import Abs, IfNull, Round, Sum
from frappe.utils import add_days, cint, cstr, flt, get_link_to_form, getdate, nowdate, strip_html
from pypika import Order

from erpnext.accounts.doctype.pricing_rule.utils import validate_coupon_code
from erpnext.accounts.doctype.sales_invoice.sales_invoice import (
	unlink_inter_company_doc,
	update_linked_doc,
	validate_inter_company_party,
)
from erpnext.accounts.party import CROSS_PARTY_FIELD_NO_MAP, get_party_account
from erpnext.accounts.utils import build_qb_match_conditions
from erpnext.buying.utils import get_qty_to_order
from erpnext.controllers.mapper import get_qty_already_mapped
from erpnext.controllers.selling_controller import SellingController
from erpnext.manufacturing.doctype.blanket_order.blanket_order import (
	clear_unticked_blanket_orders,
	validate_against_blanket_order,
)
from erpnext.manufacturing.doctype.production_plan.production_plan import (
	get_items_for_material_requests,
)
from erpnext.selling.doctype.customer.customer import (
	check_credit_limit,
	is_sales_order_credit_check_bypassed,
)
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.stock.doctype.item.item import get_item_defaults
from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
	clear_reserve_stock_if_disabled,
	get_sre_reserved_qty_details_for_voucher,
	has_reserved_stock,
)
from erpnext.stock.get_item_details import _get_bin_details, get_default_bom, get_price_list_rate
from erpnext.stock.stock_balance import get_reserved_qty, update_bin_qty

form_grid_templates = {"items": "templates/form_grid/item_grid.html"}

LINK_SEARCH_FIELDTYPES = {
	"Autocomplete",
	"Data",
	"Link",
	"Long Text",
	"Read Only",
	"Select",
	"Small Text",
	"Text",
	"Text Editor",
}


class WarehouseRequired(frappe.ValidationError):
	pass


class SalesOrder(SellingController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.payment_schedule.payment_schedule import PaymentSchedule
		from erpnext.accounts.doctype.pricing_rule_detail.pricing_rule_detail import PricingRuleDetail
		from erpnext.accounts.doctype.sales_taxes_and_charges.sales_taxes_and_charges import (
			SalesTaxesandCharges,
		)
		from erpnext.selling.doctype.sales_order_item.sales_order_item import SalesOrderItem
		from erpnext.selling.doctype.sales_team.sales_team import SalesTeam
		from erpnext.stock.doctype.packed_item.packed_item import PackedItem

		additional_discount_percentage: DF.Float
		address_display: DF.SmallText | None
		advance_paid: DF.Currency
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
		billing_status: DF.Literal["Not Billed", "Fully Billed", "Partly Billed", "Closed"]
		campaign: DF.Link | None
		commission_rate: DF.Float
		company: DF.Link
		company_address: DF.Link | None
		company_address_display: DF.SmallText | None
		company_contact_person: DF.Link | None
		contact_display: DF.SmallText | None
		contact_email: DF.Data | None
		contact_mobile: DF.SmallText | None
		contact_person: DF.Link | None
		contact_phone: DF.Data | None
		conversion_rate: DF.Float
		cost_center: DF.Link | None
		coupon_code: DF.Link | None
		currency: DF.Link
		customer: DF.Link
		customer_address: DF.Link | None
		customer_group: DF.Link | None
		customer_name: DF.Data | None
		delivery_date: DF.Date | None
		delivery_status: DF.Literal[
			"Not Delivered", "Fully Delivered", "Partly Delivered", "Closed", "Not Applicable"
		]
		disable_rounded_total: DF.Check
		discount_amount: DF.Currency
		dispatch_address: DF.SmallText | None
		dispatch_address_name: DF.Link | None
		from_date: DF.Date | None
		grand_total: DF.Currency
		group_same_items: DF.Check
		has_unit_price_items: DF.Check
		ignore_default_payment_terms_template: DF.Check
		ignore_pricing_rule: DF.Check
		in_words: DF.Data | None
		incoterm: DF.Link | None
		inter_company_order_reference: DF.Link | None
		is_internal_customer: DF.Check
		items: DF.Table[SalesOrderItem]
		language: DF.Data | None
		letter_head: DF.Link | None
		loyalty_amount: DF.Currency
		loyalty_points: DF.Int
		named_place: DF.Data | None
		naming_series: DF.Literal["SAL-ORD-.YYYY.-"]
		net_total: DF.Currency
		order_type: DF.Literal["", "Sales", "Maintenance", "Shopping Cart"]
		other_charges_calculation: DF.TextEditor | None
		packed_items: DF.Table[PackedItem]
		party_account_currency: DF.Link | None
		payment_schedule: DF.Table[PaymentSchedule]
		payment_terms_template: DF.Link | None
		per_billed: DF.Percent
		per_delivered: DF.Percent
		per_picked: DF.Percent
		plc_conversion_rate: DF.Float
		po_date: DF.Date | None
		po_no: DF.Data | None
		price_list_currency: DF.Link
		pricing_rules: DF.Table[PricingRuleDetail]
		project: DF.Link | None
		represents_company: DF.Link | None
		reserve_stock: DF.Check
		rounded_total: DF.Currency
		rounding_adjustment: DF.Currency
		sales_partner: DF.Link | None
		sales_team: DF.Table[SalesTeam]
		scan_barcode: DF.Data | None
		select_print_heading: DF.Link | None
		selling_price_list: DF.Link
		set_warehouse: DF.Link | None
		shipping_address: DF.SmallText | None
		shipping_address_name: DF.Link | None
		shipping_rule: DF.Link | None
		skip_delivery_note: DF.Check
		source: DF.Link | None
		status: DF.Literal[
			"",
			"Draft",
			"On Hold",
			"To Deliver and Bill",
			"To Bill",
			"To Deliver",
			"Completed",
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
		to_date: DF.Date | None
		total: DF.Currency
		total_commission: DF.Currency
		total_net_weight: DF.Float
		total_qty: DF.Float
		total_taxes_and_charges: DF.Currency
		transaction_date: DF.Date
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.status_updater = [
			{
				"source_dt": "Sales Order Item",
				"target_dt": "Quotation Item",
				"join_field": "quotation_item",
				"target_field": "ordered_qty",
				"target_ref_field": "stock_qty",
				"source_field": "stock_qty",
				# a quotation is a price offer, so the customer may order more than quoted
				"validate_overflow": False,
				"warn_on_overflow": True,
			}
		]

	def onload(self) -> None:
		super().onload()

		if frappe.db.get_single_value("Stock Settings", "enable_stock_reservation"):
			if self.has_unreserved_stock():
				self.set_onload("has_unreserved_stock", True)

		if has_reserved_stock(self.doctype, self.name):
			self.set_onload("has_reserved_stock", True)

		if self.docstatus == 1 and self.status not in {"Closed", "On Hold"}:
			self.set_onload(
				"has_potentially_billable_items",
				has_potentially_billable_items(self.name),
			)

	def before_validate(self):
		self.set_has_unit_price_items()
		self.flags.allow_zero_qty = self.has_unit_price_items
		clear_unticked_blanket_orders(self)

	def validate(self):
		super().validate()
		self.reset_skip_delivery_note()
		self.validate_delivery_date()
		self.validate_proj_cust()
		self.validate_po()
		self.validate_uom_is_integer("stock_uom", "stock_qty")
		self.validate_uom_is_integer("uom", "qty")
		self.validate_for_items()
		self.validate_warehouse()
		self.validate_drop_ship()
		self.validate_reserved_stock()
		self.validate_serial_no_based_delivery()
		validate_against_blanket_order(self)
		if self.docstatus.is_draft():
			self.warn_about_overflow()
		validate_inter_company_party(
			self.doctype, self.customer, self.company, self.inter_company_order_reference
		)

		if self.coupon_code:
			validate_coupon_code(self.coupon_code, self.customer)

		from erpnext.stock.doctype.packed_item.packed_item import make_packing_list

		make_packing_list(self)

		self.validate_with_previous_doc()
		self.set_status()

		if not self.billing_status:
			self.billing_status = "Not Billed"
		if not self.delivery_status:
			self.delivery_status = "Not Delivered"

		self.reset_default_field_value("set_warehouse", "items", "warehouse")

	def reset_skip_delivery_note(self):
		"""Clear the flag carried over when the order type changes from Maintenance."""
		previous = self.get_doc_before_save()
		if (
			previous
			and previous.skip_delivery_note
			and previous.order_type == "Maintenance"
			and self.order_type != "Maintenance"
		):
			self.skip_delivery_note = 0

	def set_has_unit_price_items(self):
		"""
		If permitted in settings and any item has 0 qty, the SO has unit price items.
		"""
		if not frappe.db.get_single_value("Selling Settings", "allow_zero_qty_in_sales_order"):
			return

		self.has_unit_price_items = any(
			not row.qty for row in self.get("items") if (row.item_code and not row.qty)
		)

	def validate_po(self):
		# validate p.o date v/s delivery date
		if self.po_date and not self.skip_delivery_note:
			for d in self.get("items"):
				if d.delivery_date and getdate(self.po_date) > getdate(d.delivery_date):
					frappe.throw(
						_("Row #{0}: Expected Delivery Date cannot be before Purchase Order Date").format(
							d.idx
						)
					)

		if self.po_no and self.customer and not self.skip_delivery_note:
			so = frappe.db.sql(
				"select name from `tabSales Order` \
				where ifnull(po_no, '') = %s and name != %s and docstatus < 2\
				and customer = %s",
				(self.po_no, self.name, self.customer),
			)
			if so and so[0][0]:
				if cint(
					frappe.db.get_single_value("Selling Settings", "allow_against_multiple_purchase_orders")
				):
					frappe.msgprint(
						_(
							"Warning: Sales Order {0} already exists against Customer's Purchase Order {1}"
						).format(frappe.bold(so[0][0]), frappe.bold(self.po_no)),
						alert=True,
					)
				else:
					frappe.throw(
						_(
							"Sales Order {0} already exists against Customer's Purchase Order {1}. To allow multiple Sales Orders, Enable {2} in {3}"
						).format(
							frappe.bold(so[0][0]),
							frappe.bold(self.po_no),
							frappe.bold(
								_("'Allow Multiple Sales Orders Against a Customer's Purchase Order'")
							),
							get_link_to_form("Selling Settings", "Selling Settings", _("Selling Settings")),
						)
					)

	def validate_for_items(self):
		for d in self.get("items"):
			# used for production plan
			d.transaction_date = self.transaction_date

			tot_avail_qty = frappe.db.sql(
				"select projected_qty from `tabBin` \
				where item_code = %s and warehouse = %s",
				(d.item_code, d.warehouse),
			)
			d.projected_qty = tot_avail_qty and flt(tot_avail_qty[0][0]) or 0

	def product_bundle_has_stock_item(self, product_bundle):
		"""Returns true if product bundle has stock item"""
		ret = len(
			frappe.db.sql(
				"""select i.name from tabItem i, `tabProduct Bundle Item` pbi
			where pbi.parent = %s and pbi.item_code = i.name and i.is_stock_item = 1""",
				product_bundle,
			)
		)
		return ret

	def validate_sales_mntc_quotation(self):
		for d in self.get("items"):
			if d.prevdoc_docname:
				res = frappe.db.sql(
					"select name from `tabQuotation` where name=%s and order_type = %s",
					(d.prevdoc_docname, self.order_type),
				)
				if not res:
					frappe.msgprint(
						_("Quotation {0} not of type {1}").format(d.prevdoc_docname, self.order_type)
					)

	def validate_delivery_date(self):
		if self.order_type == "Sales" and not self.skip_delivery_note:
			delivery_date_list = [d.delivery_date for d in self.get("items") if d.delivery_date]
			max_delivery_date = max(delivery_date_list) if delivery_date_list else None
			if (max_delivery_date and not self.delivery_date) or (
				max_delivery_date and getdate(self.delivery_date) != getdate(max_delivery_date)
			):
				self.delivery_date = max_delivery_date
			if self.delivery_date:
				for d in self.get("items"):
					if not d.delivery_date:
						d.delivery_date = self.delivery_date
					if getdate(self.transaction_date) > getdate(d.delivery_date):
						frappe.msgprint(
							_("Expected Delivery Date should be after Sales Order Date"),
							indicator="orange",
							title=_("Invalid Delivery Date"),
							raise_exception=True,
						)
			else:
				frappe.throw(_("Please enter Delivery Date"))

		self.validate_sales_mntc_quotation()

	def validate_proj_cust(self):
		if self.project and self.customer_name:
			res = frappe.db.sql(
				"""select name from `tabProject` where name = %s
				and (customer = %s or ifnull(customer,'')='')""",
				(self.project, self.customer),
			)
			if not res:
				frappe.throw(
					_("Customer {0} does not belong to project {1}").format(self.customer, self.project)
				)

	def validate_warehouse(self):
		super().validate_warehouse()

		for d in self.get("items"):
			if (
				(
					frappe.get_cached_value("Item", d.item_code, "is_stock_item") == 1
					or (
						self.has_product_bundle(d.item_code)
						and self.product_bundle_has_stock_item(d.item_code)
					)
				)
				and not d.warehouse
				and not cint(d.delivered_by_supplier)
			):
				frappe.throw(
					_("Source warehouse required for stock item {0}").format(d.item_code), WarehouseRequired
				)

	def validate_with_previous_doc(self):
		super().validate_with_previous_doc(
			{
				"Quotation": {"ref_dn_field": "prevdoc_docname", "compare_fields": [["company", "="]]},
				"Quotation Item": {
					"ref_dn_field": "quotation_item",
					"compare_fields": [["item_code", "="], ["uom", "="], ["conversion_factor", "="]],
					"is_child_table": True,
					"allow_duplicate_prev_row_id": True,
				},
			}
		)

		self.validate_maintain_same_rate()

	def validate_maintain_same_rate(self):
		if cint(frappe.db.get_single_value("Selling Settings", "maintain_same_sales_rate")):
			self.validate_rate_with_reference_doc([["Quotation", "prevdoc_docname", "quotation_item"]])

	def update_enquiry_status(self, prevdoc, flag):
		enq = frappe.db.sql(
			"select t2.prevdoc_docname from `tabQuotation` t1, `tabQuotation Item` t2 where t2.parent = t1.name and t1.name=%s",
			prevdoc,
		)
		if enq:
			frappe.db.sql("update `tabOpportunity` set status = %s where name=%s", (flag, enq[0][0]))

	def update_prevdoc_status(self, flag=None):
		for quotation in set(d.prevdoc_docname for d in self.get("items")):
			if quotation:
				doc = frappe.get_doc("Quotation", quotation)
				if doc.docstatus.is_cancelled():
					frappe.throw(_("Quotation {0} is cancelled").format(quotation))

				doc.set_status(update=True)
				doc.update_opportunity("Converted" if flag == "submit" else "Quotation")

	def validate_drop_ship(self):
		for d in self.get("items"):
			if d.delivered_by_supplier and not d.supplier:
				frappe.throw(_("Row #{0}: Set Supplier for item {1}").format(d.idx, d.item_code))

	def on_submit(self):
		super().update_prevdoc_status()
		self.check_credit_limit()
		self.update_reserved_qty()

		frappe.get_doc("Authorization Control").validate_approving_authority(
			self.doctype, self.company, self.base_grand_total, self
		)
		self.update_project()
		self.update_prevdoc_status("submit")

		self.update_blanket_order()

		update_linked_doc(self.doctype, self.name, self.inter_company_order_reference)
		if self.coupon_code:
			from erpnext.accounts.doctype.pricing_rule.utils import update_coupon_code_count

			update_coupon_code_count(self.coupon_code, "used")

		if self.get("reserve_stock"):
			self.create_stock_reservation_entries()

	def on_cancel(self):
		self.ignore_linked_doctypes = (
			"GL Entry",
			"Stock Ledger Entry",
			"Payment Ledger Entry",
			"Advance Payment Ledger Entry",
			"Unreconcile Payment",
			"Unreconcile Payment Entries",
		)
		# Cannot cancel closed SO
		if self.status == "Closed":
			frappe.throw(_("Closed order cannot be cancelled. Unclose to cancel."))

		super().on_cancel()
		super().update_prevdoc_status()

		self.check_nextdoc_docstatus()
		self.update_reserved_qty()
		self.update_project()
		self.update_prevdoc_status("cancel")

		self.db_set("status", "Cancelled")

		self.update_blanket_order()
		SalesOrderStockReservation(self).cancel_stock_reservation_entries()

		unlink_inter_company_doc(self.doctype, self.name, self.inter_company_order_reference)
		if self.coupon_code:
			from erpnext.accounts.doctype.pricing_rule.utils import update_coupon_code_count

			update_coupon_code_count(self.coupon_code, "cancelled")

	def update_project(self, previous_projects: set[str] | None = None):
		"""Refresh the sales amount of every project the order names, and of `previous_projects`: the
		ones it named before an update after submit."""
		if frappe.db.get_single_value("Selling Settings", "sales_update_frequency") != "Each Transaction":
			return

		for name in self.get_projects() | (previous_projects or set()):
			project = frappe.get_doc("Project", name)
			project.update_sales_amount()
			project.db_update()

	def get_projects(self) -> set[str]:
		"""The order's project and the projects its rows name."""
		return {project for project in (self.project, *(row.project for row in self.items)) if project}

	def check_credit_limit(self):
		if not is_sales_order_credit_check_bypassed(self.customer, self.company):
			check_credit_limit(self.customer, self.company)

	def check_nextdoc_docstatus(self):
		linked_invoices = frappe.db.sql_list(
			"""select distinct t1.name
			from `tabSales Invoice` t1,`tabSales Invoice Item` t2
			where t1.name = t2.parent and t2.sales_order = %s and t1.docstatus = 0""",
			self.name,
		)

		if linked_invoices:
			linked_invoices = [get_link_to_form("Sales Invoice", si) for si in linked_invoices]
			frappe.throw(
				_("Sales Invoice {0} must be deleted before cancelling this Sales Order").format(
					", ".join(linked_invoices)
				)
			)

	def check_modified_date(self):
		mod_db = frappe.db.get_value("Sales Order", self.name, "modified")
		date_diff = frappe.db.sql(f"select TIMEDIFF('{mod_db}', '{cstr(self.modified)}')")
		if date_diff and date_diff[0][0]:
			frappe.throw(_("{0} {1} has been modified. Please refresh.").format(self.doctype, self.name))

	def update_status(self, status):
		from erpnext.manufacturing.doctype.blanket_order.blanket_order import (
			validate_reopen_against_blanket_order,
		)

		self.check_modified_date()
		if status != "Closed" and self.status == "Closed":
			validate_reopen_against_blanket_order(self)

		if status == "Closed":
			self.validate_no_reserved_stock()

		self.set_status(update=True, status=status)
		# Upon Sales Order Re-open, check for credit limit.
		# Limit should be checked after the 'Hold/Closed' status is reset.
		if status == "Draft" and self.docstatus == 1:
			self.check_credit_limit()
		self.update_reserved_qty()
		self.notify_update()
		clear_doctype_notifications(self)
		self.update_blanket_order()

	def validate_no_reserved_stock(self):
		"""Closing must not strand reserved stock; the user unreserves it deliberately (like row close)."""
		if has_reserved_stock(self.doctype, self.name):
			frappe.throw(
				_("Sales Order {0} has reserved stock. Unreserve it before closing.").format(
					frappe.bold(self.name)
				)
			)

	def update_reserved_qty(self, so_item_rows=None):
		"""update requested qty (before ordered_qty is updated)"""
		item_wh_list = []

		def _valid_for_reserve(item_code, warehouse):
			if (
				item_code
				and warehouse
				and [item_code, warehouse] not in item_wh_list
				and frappe.get_cached_value("Item", item_code, "is_stock_item")
			):
				item_wh_list.append([item_code, warehouse])

		for d in self.get("items"):
			if (not so_item_rows or d.name in so_item_rows) and not d.delivered_by_supplier:
				# the order's own packed rows, as the bundle may since be disabled
				packed_items = [p for p in self.get("packed_items") if p.parent_detail_docname == d.name]
				for p in packed_items:
					_valid_for_reserve(p.item_code, p.warehouse)
				if not packed_items:
					_valid_for_reserve(d.item_code, d.warehouse)

		for item_code, warehouse in item_wh_list:
			update_bin_qty(item_code, warehouse, {"reserved_qty": get_reserved_qty(item_code, warehouse)})

	def on_update(self):
		pass

	def on_update_after_submit(self):
		self.check_credit_limit()
		# a row's project can change after submit
		doc_before_save = self.get_doc_before_save()
		self.update_project(doc_before_save.get_projects() if doc_before_save else None)

	def before_update_after_submit(self):
		super().before_update_after_submit()
		self.validate_po()
		self.validate_drop_ship()
		self.validate_supplier_after_submit()
		self.validate_delivery_date()

	def validate_supplier_after_submit(self):
		"""Check that supplier is the same after submit if PO is already made"""
		exc_list = []

		for item in self.items:
			if item.supplier:
				supplier = frappe.db.get_value(
					"Sales Order Item", {"parent": self.name, "item_code": item.item_code}, "supplier"
				)
				if item.ordered_qty > 0.0 and item.supplier != supplier:
					exc_list.append(
						_("Row #{0}: Not allowed to change Supplier as Purchase Order already exists").format(
							item.idx
						)
					)

		if exc_list:
			frappe.throw("\n".join(exc_list))

	def update_delivery_status(self):
		"""Update delivery status from Purchase Order for drop shipping"""
		tot_qty, delivered_qty = 0.0, 0.0

		for item in self.items:
			if item.delivered_by_supplier:
				item.db_set("delivered_qty", self.get_drop_ship_delivered_qty(item), update_modified=False)

			delivered_qty += min(item.delivered_qty, item.qty)
			tot_qty += item.qty

		if tot_qty != 0:
			self.db_set("per_delivered", flt(delivered_qty / tot_qty) * 100, update_modified=False)

	def get_drop_ship_delivered_qty(self, item) -> float:
		"""Qty of the delivered drop-ship Purchase Orders of `item`, in the Sales Order UOM."""
		po = frappe.qb.DocType("Purchase Order")
		po_item = frappe.qb.DocType("Purchase Order Item")
		delivered_stock_qty = (
			frappe.qb.from_(po_item)
			.join(po)
			.on(po_item.parent == po.name)
			.select(Sum(po_item.qty * po_item.conversion_factor))
			.where(
				(po_item.sales_order_item == item.name)
				& (po_item.item_code == item.item_code)
				& (po.docstatus == 1)
				& (po.status == "Delivered")
			)
		).run()[0][0]
		return flt(
			flt(delivered_stock_qty) / flt(item.conversion_factor or 1), item.precision("delivered_qty")
		)

	def update_picking_status(self):
		total_picked_qty = 0.0
		total_qty = 0.0
		per_picked = 0.0

		for so_item in self.items:
			if cint(
				frappe.get_cached_value("Item", so_item.item_code, "is_stock_item")
			) or self.has_product_bundle(so_item.item_code):
				total_picked_qty += flt(so_item.picked_qty)
				total_qty += flt(so_item.stock_qty)

		if total_picked_qty and total_qty:
			per_picked = total_picked_qty / total_qty * 100

			pick_percentage = frappe.db.get_single_value("Stock Settings", "over_picking_allowance")
			if pick_percentage:
				total_qty += flt(total_qty) * (pick_percentage / 100)

			if total_picked_qty > total_qty:
				frappe.throw(
					_(
						"Total Picked Quantity {0} is more than ordered qty {1}. You can set the Over Picking Allowance in Stock Settings."
					).format(total_picked_qty, total_qty)
				)

		self.db_set("per_picked", flt(per_picked), update_modified=False)

	def update_billing_percentage(self, update_modified=True):
		self._update_percent_field(
			{
				"target_dt": "Sales Order Item",
				"target_parent_dt": "Sales Order",
				"target_parent_field": "per_billed",
				"target_ref_field": "amount",
				"target_field": "billed_amt",
				"status_field": "billing_status",
				"keyword": "Billed",
				"name": self.name,
			},
			update_modified,
		)

	def set_indicator(self):
		"""Set indicator for portal"""
		self.indicator_color = {
			"Draft": "red",
			"On Hold": "orange",
			"To Deliver and Bill": "orange",
			"To Bill": "orange",
			"To Deliver": "orange",
			"Completed": "green",
			"Cancelled": "red",
		}.get(self.status, "blue")

		self.indicator_title = _(self.status)

	def on_recurring(self, reference_doc, auto_repeat_doc):
		def _get_delivery_date(ref_doc_delivery_date, red_doc_transaction_date, transaction_date):
			delivery_date = auto_repeat_doc.get_next_schedule_date(schedule_date=ref_doc_delivery_date)

			if delivery_date <= transaction_date:
				delivery_date_diff = frappe.utils.date_diff(ref_doc_delivery_date, red_doc_transaction_date)
				delivery_date = frappe.utils.add_days(transaction_date, delivery_date_diff)

			return delivery_date

		self.set(
			"delivery_date",
			_get_delivery_date(
				reference_doc.delivery_date, reference_doc.transaction_date, self.transaction_date
			),
		)

		for d in self.get("items"):
			reference_delivery_date = frappe.db.get_value(
				"Sales Order Item",
				{"parent": reference_doc.name, "item_code": d.item_code, "idx": d.idx},
				"delivery_date",
			)

			d.set(
				"delivery_date",
				_get_delivery_date(
					reference_delivery_date, reference_doc.transaction_date, self.transaction_date
				),
			)

	def validate_serial_no_based_delivery(self):
		reserved_items = []
		normal_items = []
		for item in self.items:
			if item.ensure_delivery_based_on_produced_serial_no:
				if item.item_code in normal_items:
					frappe.throw(
						_(
							"Cannot ensure delivery by Serial No as Item {0} is added with and without Ensure Delivery by Serial No."
						).format(item.item_code)
					)
				if item.item_code not in reserved_items:
					if not frappe.get_cached_value("Item", item.item_code, "has_serial_no"):
						frappe.throw(
							_(
								"Item {0} has no Serial No. Only serilialized items can have delivery based on Serial No"
							).format(item.item_code)
						)
					if not frappe.db.exists("BOM", {"item": item.item_code, "is_active": 1}):
						frappe.throw(
							_(
								"No active BOM found for item {0}. Delivery by Serial No cannot be ensured"
							).format(item.item_code)
						)
				reserved_items.append(item.item_code)
			else:
				normal_items.append(item.item_code)

			if not item.ensure_delivery_based_on_produced_serial_no and item.item_code in reserved_items:
				frappe.throw(
					_(
						"Cannot ensure delivery by Serial No as Item {0} is added with and without Ensure Delivery by Serial No."
					).format(item.item_code)
				)

	def validate_reserved_stock(self):
		"""Uncheck Reserve Stock when stock reservation is disabled, and on non-stock items."""

		clear_reserve_stock_if_disabled(self)
		enable_stock_reservation = frappe.db.get_single_value("Stock Settings", "enable_stock_reservation")

		for item in self.items:
			if item.reserve_stock and (not enable_stock_reservation or not cint(item.is_stock_item)):
				item.reserve_stock = 0

			if item.ensure_delivery_based_on_produced_serial_no and not enable_stock_reservation:
				item.ensure_delivery_based_on_produced_serial_no = 0

	def has_unreserved_stock(self) -> bool:
		"""Returns True if there is any unreserved item in the Sales Order."""

		reserved_qty_details = get_sre_reserved_qty_details_for_voucher("Sales Order", self.name)

		for item in self.get("items"):
			if not item.get("reserve_stock"):
				continue

			unreserved_qty = get_unreserved_qty(item, reserved_qty_details)
			if unreserved_qty > 0:
				return True

		return False

	@frappe.whitelist()
	def create_stock_reservation_entries(
		self,
		items_details: list[dict] | None = None,
		from_voucher_type: Literal["Pick List", "Purchase Receipt"] = None,
		notify=True,
	) -> None:
		"""Whitelisted entry point: authorise the caller, then reserve."""
		self.check_permission("write")
		self._create_stock_reservation_entries(items_details, from_voucher_type, notify)

	def _create_stock_reservation_entries(
		self,
		items_details: list[dict] | None = None,
		from_voucher_type: Literal["Pick List", "Purchase Receipt"] = None,
		notify=True,
	) -> None:
		"""Creates Stock Reservation Entries for Sales Order Items.

		Internal: no permission check. Pick List and Purchase Receipt reserve against someone
		else's Sales Order, and no role that creates either holds Sales Order write.
		"""
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			create_stock_reservation_entries_for_so_items as create_stock_reservation_entries,
		)

		create_stock_reservation_entries(
			sales_order=self,
			items_details=items_details,
			from_voucher_type=from_voucher_type,
			notify=notify,
		)

	@frappe.whitelist()
	def cancel_stock_reservation_entries(self, sre_list=None, notify=True) -> None:
		"""Cancel Stock Reservation Entries for Sales Order Items."""
<<<<<<< HEAD
		# same guard as the sibling method on Pick List; run_doc_method only gates on `read`
		self.check_permission("write")

		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			cancel_stock_reservation_entries,
		)

		cancel_stock_reservation_entries(
			voucher_type=self.doctype, voucher_no=self.name, sre_list=sre_list, notify=notify
		)
=======
		self.check_permission("write")
		SalesOrderStockReservation(self).cancel_stock_reservation_entries(sre_list, notify)
>>>>>>> 4b2dea8 (fix(selling): check Sales Order write before cancelling stock reservations)

	def set_missing_values(self, for_validate=False):
		super().set_missing_values(for_validate)

		if self.delivery_date:
			for item in self.items:
				if not item.delivery_date:
					item.delivery_date = self.delivery_date


def get_unreserved_qty(item: object, reserved_qty_details: dict) -> float:
	"""Returns the unreserved quantity for the Sales Order Item."""

	existing_reserved_qty = reserved_qty_details.get(item.name, 0)
	unreserved_qty = (
		item.stock_qty - flt(item.delivered_qty) * item.get("conversion_factor", 1) - existing_reserved_qty
	)

	# a residue below stock qty precision, as a fractional conversion factor leaves, is not unreserved
	return unreserved_qty if flt(unreserved_qty, item.precision("stock_qty")) > 0 else 0


def get_list_context(context=None):
	from erpnext.controllers.website_list_for_contact import get_list_context

	list_context = get_list_context(context)
	list_context.update(
		{
			"show_sidebar": True,
			"show_search": True,
			"no_breadcrumbs": True,
			"title": _("Orders"),
		}
	)

	return list_context


@frappe.whitelist(methods=["POST"])
def close_or_unclose_sales_orders(names, status):
	frappe.has_permission("Sales Order", "write", throw=True)

	names = json.loads(names)
	for name in names:
		if not isinstance(name, str):
			frappe.throw(_("Invalid name"), frappe.PermissionError)

		# the check above is doctype level and never consults User Permissions, so on its own it lets
		# a caller restricted to one company close another company's orders
		so = frappe.get_doc("Sales Order", name)
		so.check_permission("submit")
		if so.docstatus == 1:
			if status == "Closed":
				if so.status not in ("Cancelled", "Closed") and (
					so.per_delivered < 100 or so.per_billed < 100
				):
					so.update_status(status)
			else:
				if so.status == "Closed":
					so.update_status("Draft")
			so.update_blanket_order()

	frappe.local.message_log = []


def get_requested_item_qty(sales_order):
	result = {}
	for d in frappe.db.get_all(
		"Material Request Item",
		filters={"docstatus": 1, "sales_order": sales_order},
		fields=["sales_order_item", "sum(qty) as qty", "sum(received_qty) as received_qty"],
		group_by="sales_order_item",
	):
		result[d.sales_order_item] = frappe._dict({"qty": d.qty, "received_qty": d.received_qty})

	return result


@frappe.whitelist()
def make_material_request(source_name: str, target_doc: str | dict | Document | None = None):
	requested_item_qty = get_requested_item_qty(source_name)

	def postprocess(source, target):
		if source.tc_name and frappe.db.get_value("Terms and Conditions", source.tc_name, "buying") != 1:
			target.tc_name = None
			target.terms = None

	def get_remaining_qty(so_item):
		return flt(
			flt(so_item.qty)
			- flt(requested_item_qty.get(so_item.name, {}).get("qty"))
			- max(
				flt(so_item.get("delivered_qty"))
				- flt(requested_item_qty.get(so_item.name, {}).get("received_qty")),
				0,
			)
		)

	def update_item(source, target, source_parent):
		# qty is for packed items, because packed items don't have stock_qty field
		target.project = source_parent.project
		target.qty = get_remaining_qty(source)
		target.stock_qty = flt(target.qty) * flt(target.conversion_factor)
		target.actual_qty = _get_bin_details(
			target.item_code, target.warehouse, source_parent.company, True
		).get("actual_qty", 0)

		args = target.as_dict().copy()
		args.update(
			{
				"company": source_parent.get("company"),
				"price_list": frappe.db.get_single_value("Buying Settings", "buying_price_list"),
				"currency": source_parent.get("currency"),
				"conversion_rate": source_parent.get("conversion_rate"),
			}
		)

		target.rate = flt(
			get_price_list_rate(args=args, item_doc=frappe.get_cached_doc("Item", target.item_code)).get(
				"price_list_rate"
			)
		)
		target.amount = target.qty * target.rate

	doc = get_mapped_doc(
		"Sales Order",
		source_name,
		{
			"Sales Order": {"doctype": "Material Request", "validation": {"docstatus": ["=", 1]}},
			"Packed Item": {
				"doctype": "Material Request Item",
				"field_map": {"parent": "sales_order", "uom": "stock_uom"},
				"postprocess": update_item,
			},
			"Sales Order Item": {
				"doctype": "Material Request Item",
				"field_map": {
					"name": "sales_order_item",
					"parent": "sales_order",
					"delivery_date": "schedule_date",
					"bom_no": "bom_no",
				},
				"condition": lambda item: not frappe.db.exists(
					"Product Bundle", {"name": item.item_code, "disabled": 0}
				)
				and get_remaining_qty(item) > 0,
				"postprocess": update_item,
			},
		},
		target_doc,
		postprocess,
	)

	return doc


@frappe.whitelist()
def make_project(source_name, target_doc=None):
	def postprocess(source, doc):
		if frappe.db.exists("Project Type", "External"):
			doc.project_type = "External"
		doc.project_name = source.name

	doc = get_mapped_doc(
		"Sales Order",
		source_name,
		{
			"Sales Order": {
				"doctype": "Project",
				"validation": {"docstatus": ["=", 1]},
				"field_map": {
					"name": "sales_order",
					"base_grand_total": "estimated_costing",
					"net_total": "total_sales_amount",
				},
			},
		},
		target_doc,
		postprocess,
	)

	return doc


@frappe.whitelist()
def make_delivery_note(source_name, target_doc=None, kwargs=None):
	from erpnext.stock.doctype.packed_item.packed_item import make_packing_list
	from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
		get_sre_details_for_voucher,
		get_sre_reserved_qty_details_for_voucher,
		get_ssb_bundle_for_voucher,
	)

	if not kwargs:
		kwargs = {
			"for_reserved_stock": frappe.flags.args and frappe.flags.args.for_reserved_stock,
			"skip_item_mapping": frappe.flags.args and frappe.flags.args.skip_item_mapping,
		}

	kwargs = frappe._dict(kwargs)

	sre_details = {}
	if kwargs.for_reserved_stock:
		sre_details = get_sre_reserved_qty_details_for_voucher("Sales Order", source_name)

	mapped_qty_by_item = get_qty_already_mapped(target_doc, "so_detail")

	mapper = {
		"Sales Order": {"doctype": "Delivery Note", "validation": {"docstatus": ["=", 1]}},
		"Sales Taxes and Charges": {"doctype": "Sales Taxes and Charges", "reset_value": True},
		"Sales Team": {"doctype": "Sales Team", "add_if_empty": True},
	}

	# 0 qty is accepted, as the qty is uncertain for some items
	has_unit_price_items = frappe.db.get_value("Sales Order", source_name, "has_unit_price_items")

	def is_unit_price_row(source):
		return has_unit_price_items and source.qty == 0

	def select_item(d):
		filtered_items = kwargs.get("filtered_children", [])
		child_filter = d.name in filtered_items if filtered_items else True
		return child_filter

	def set_missing_values(source, target):
		if kwargs.get("ignore_pricing_rule"):
			# Skip pricing rule when the dn is creating from the pick list
			target.ignore_pricing_rule = 1

		target.run_method("set_missing_values")
		target.run_method("set_po_nos")
		target.run_method("calculate_taxes_and_totals")
		target.run_method("set_use_serial_batch_fields")

		if source.company_address:
			target.update({"company_address": source.company_address})
		else:
			# set company address
			target.update(get_company_address(target.company))

		if target.company_address:
			target.update(get_fetch_values("Delivery Note", "company_address", target.company_address))

		# if invoked in bulk creation, validations are ignored and thus this method is nerver invoked
		if frappe.flags.bulk_transaction:
			# set target items names to ensure proper linking with packed_items
			target.set_new_name()

		make_packing_list(target)

	def condition(doc):
		if doc.name in sre_details:
			del sre_details[doc.name]
			return False

		# make_mapped_doc sets js `args` into `frappe.flags.args`
		if frappe.flags.args and frappe.flags.args.delivery_dates:
			if cstr(doc.delivery_date) not in frappe.flags.args.delivery_dates:
				return False

		return (
			(abs(doc.delivered_qty) + abs(mapped_qty_by_item.get(doc.name, 0)) < abs(doc.qty))
			or (is_unit_price_row(doc) and doc.name not in mapped_qty_by_item)
		) and doc.delivered_by_supplier != 1

	def remaining_qty(source):
		return flt(source.qty) - flt(source.delivered_qty) - flt(mapped_qty_by_item.get(source.name, 0))

	def update_item(source, target, source_parent):
		target.base_amount = remaining_qty(source) * flt(source.base_rate)
		target.amount = remaining_qty(source) * flt(source.rate)
		target.qty = flt(source.qty) if is_unit_price_row(source) else remaining_qty(source)

		item = get_item_defaults(target.item_code, source_parent.company)
		item_group = get_item_group_defaults(target.item_code, source_parent.company)

		if item:
			target.cost_center = (
				frappe.db.get_value("Project", source_parent.project, "cost_center")
				or item.get("buying_cost_center")
				or item_group.get("buying_cost_center")
			)

	if not kwargs.skip_item_mapping:
		mapper["Sales Order Item"] = {
			"doctype": "Delivery Note Item",
			"field_map": {
				"rate": "rate",
				"name": "so_detail",
				"parent": "against_sales_order",
			},
			"condition": lambda d: condition(d) and select_item(d),
			"postprocess": update_item,
		}

	so = frappe.get_doc("Sales Order", source_name)
	target_doc = get_mapped_doc("Sales Order", so.name, mapper, target_doc)

	if not kwargs.skip_item_mapping and kwargs.for_reserved_stock:
		sre_list = get_sre_details_for_voucher("Sales Order", source_name)

		if sre_list:

			def update_dn_item(source, target, source_parent):
				update_item(source, target, so)

			so_items = {d.name: d for d in so.items if d.stock_reserved_qty}

			for sre in sre_list:
				if not condition(so_items[sre.voucher_detail_no]):
					continue

				dn_item = get_mapped_doc(
					"Sales Order Item",
					sre.voucher_detail_no,
					{
						"Sales Order Item": {
							"doctype": "Delivery Note Item",
							"field_map": {
								"rate": "rate",
								"name": "so_detail",
								"parent": "against_sales_order",
							},
							"postprocess": update_dn_item,
						}
					},
					ignore_permissions=True,
				)

				dn_item.qty = flt(sre.reserved_qty) / flt(dn_item.get("conversion_factor", 1))

				if sre.reservation_based_on == "Serial and Batch" and (sre.has_serial_no or sre.has_batch_no):
					dn_item.serial_and_batch_bundle = get_ssb_bundle_for_voucher(sre)

				target_doc.append("items", dn_item)
			else:
				# Correct rows index.
				for idx, item in enumerate(target_doc.items):
					item.idx = idx + 1

	# Should be called after mapping items.
	set_missing_values(so, target_doc)

	return target_doc


def get_qty_net_of_returns(so_item, credit_note_returned_qty: float = 0) -> float:
	"""Return the ordered quantity billable after returns and re-deliveries."""
	qty = flt(so_item.qty)
	returned_qty = flt(so_item.returned_qty) - flt(credit_note_returned_qty)

	return min(qty, max(qty - returned_qty, flt(so_item.delivered_qty)))


@frappe.whitelist()
def make_sales_invoice(
	source_name: str,
	target_doc: str | dict | Document | None = None,
	args: str | dict | None = None,
	ignore_permissions: bool = False,
):
	if args is None:
		args = {}
	if isinstance(args, str):
		args = json.loads(args)

	# 0 qty is accepted, as the qty is uncertain for some items
	has_unit_price_items = frappe.db.get_value("Sales Order", source_name, "has_unit_price_items")
	invoiced_qty_by_item = None
	pending_qty_by_item = {}
	amount_allowance_by_item = {}
	mapped_qty_by_item = get_qty_already_mapped(target_doc, "so_detail")

	def is_unit_price_row(source):
		return has_unit_price_items and source.qty == 0

	def is_amount_billable(source):
		from erpnext.controllers.status_updater import get_allowance_for

		if source.item_code not in amount_allowance_by_item:
			amount_allowance_by_item[source.item_code] = flt(
				get_allowance_for(source.item_code, qty_or_amount="amount")[0]
			)

		allowance = amount_allowance_by_item[source.item_code]
		return abs(flt(source.billed_amt)) < abs(flt(source.amount)) * (1 + allowance / 100)

	def get_invoiced_qty_by_item():
		nonlocal invoiced_qty_by_item

		if invoiced_qty_by_item is None:
			invoice = frappe.qb.DocType("Sales Invoice")
			invoice_item = frappe.qb.DocType("Sales Invoice Item")
			sales_order_item = frappe.qb.DocType("Sales Order Item")
			qty_in_stock_uom = invoice_item.qty * invoice_item.conversion_factor
			credit_note_qty = (
				Case().when(get_credit_note_return_criterion(invoice), -qty_in_stock_uom).else_(0)
			)
			rows = (
				frappe.qb.from_(invoice_item)
				.inner_join(sales_order_item)
				.on(invoice_item.so_detail == sales_order_item.name)
				.inner_join(invoice)
				.on(invoice.name == invoice_item.parent)
				.select(
					sales_order_item.name.as_("so_detail"),
					(Sum(qty_in_stock_uom) / sales_order_item.conversion_factor).as_("billed_qty"),
					(Sum(credit_note_qty) / sales_order_item.conversion_factor).as_(
						"credit_note_returned_qty"
					),
				)
				.where((invoice_item.docstatus == 1) & (sales_order_item.parent == source_name))
				.groupby(sales_order_item.name)
			).run(as_dict=True)
			invoiced_qty_by_item = {row.so_detail: row for row in rows}

		return invoiced_qty_by_item

	def get_pending_qty(source):
		if source.name not in pending_qty_by_item:
			invoiced = get_invoiced_qty_by_item().get(source.name, frappe._dict())
			billable_qty = get_qty_net_of_returns(source, invoiced.credit_note_returned_qty)
			billable_qty -= flt(invoiced.billed_qty)
			billable_qty -= mapped_qty_by_item.get(source.name, 0)
			pending_qty_by_item[source.name] = max(flt(billable_qty, source.precision("qty")), 0)

		return pending_qty_by_item[source.name]

	def is_qty_billed_below_amount(source):
		invoiced = get_invoiced_qty_by_item().get(source.name, frappe._dict())
		return (
			source.name not in mapped_qty_by_item
			and flt(flt(source.qty) - flt(invoiced.billed_qty), source.precision("qty")) <= 0
			and abs(flt(source.billed_amt)) < abs(flt(source.amount))
		)

	def postprocess(source, target):
		set_missing_values(source, target)
		# Get the advance paid Journal Entries in Sales Invoice Advance
		if target.get("allocate_advances_automatically"):
			target._set_advances()

	def set_missing_values(source, target):
		target.flags.ignore_permissions = ignore_permissions
		target.run_method("set_missing_values")
		target.run_method("set_po_nos")
		target.run_method("calculate_taxes_and_totals")
		target.run_method("set_use_serial_batch_fields")

		if source.company_address:
			target.update({"company_address": source.company_address})
		else:
			# set company address
			target.update(get_company_address(target.company))

		if target.company_address:
			target.update(get_fetch_values("Sales Invoice", "company_address", target.company_address))

		# set the redeem loyalty points if provided via shopping cart
		if source.loyalty_points and source.order_type == "Shopping Cart":
			target.redeem_loyalty_points = 1

		target.debit_to = get_party_account("Customer", source.customer, source.company)

	def update_item(source, target, source_parent):
		if source_parent.has_unit_price_items:
			# 0 Amount rows (as seen in Unit Price Items) should be mapped as it is
			pending_amount = flt(source.amount) - flt(source.billed_amt)
			target.amount = pending_amount if flt(source.amount) else 0
		else:
			target.amount = flt(source.amount) - flt(source.billed_amt)

		target.base_amount = target.amount * flt(source_parent.conversion_rate)
		target.qty = source.qty if is_unit_price_row(source) else get_pending_qty(source)

		if source_parent.project:
			target.cost_center = frappe.db.get_value("Project", source_parent.project, "cost_center")
		if target.item_code:
			target.enable_deferred_revenue = frappe.get_cached_value(
				"Item", target.item_code, "enable_deferred_revenue"
			)
			item = get_item_defaults(target.item_code, source_parent.company)
			item_group = get_item_group_defaults(target.item_code, source_parent.company)
			cost_center = item.get("selling_cost_center") or item_group.get("selling_cost_center")

			if cost_center:
				target.cost_center = cost_center

	def select_item(d):
		filtered_items = args.get("filtered_children", [])
		child_filter = d.name in filtered_items if filtered_items else True
		return child_filter

	doclist = get_mapped_doc(
		"Sales Order",
		source_name,
		{
			"Sales Order": {
				"doctype": "Sales Invoice",
				"field_map": {
					"party_account_currency": "party_account_currency",
				},
				"field_no_map": ["payment_terms_template"],
				"validation": {"docstatus": ["=", 1]},
			},
			"Sales Order Item": {
				"doctype": "Sales Invoice Item",
				"field_map": {
					"name": "so_detail",
					"parent": "sales_order",
				},
				"postprocess": update_item,
				"condition": lambda doc: select_item(doc)
				and (
					doc.name not in mapped_qty_by_item
					if is_unit_price_row(doc)
					else (
						doc.qty
						and (
							((doc.base_amount == 0 or is_amount_billable(doc)) and get_pending_qty(doc) > 0)
							or is_qty_billed_below_amount(doc)
						)
					)
				),
			},
			"Sales Taxes and Charges": {
				"doctype": "Sales Taxes and Charges",
				"reset_value": True,
			},
			"Sales Team": {"doctype": "Sales Team", "add_if_empty": True},
		},
		target_doc,
		postprocess,
		ignore_permissions=ignore_permissions,
	)

	automatically_fetch_payment_terms = cint(
		frappe.db.get_single_value("Accounts Settings", "automatically_fetch_payment_terms")
	)
	if automatically_fetch_payment_terms:
		doclist.set_payment_schedule()

	return doclist


@frappe.whitelist()
def make_maintenance_schedule(source_name, target_doc=None):
	maint_schedule = frappe.db.sql(
		"""select t1.name
		from `tabMaintenance Schedule` t1, `tabMaintenance Schedule Item` t2
		where t2.parent=t1.name and t2.sales_order=%s and t1.docstatus=1""",
		source_name,
	)

	if not maint_schedule:
		doclist = get_mapped_doc(
			"Sales Order",
			source_name,
			{
				"Sales Order": {"doctype": "Maintenance Schedule", "validation": {"docstatus": ["=", 1]}},
				"Sales Order Item": {
					"doctype": "Maintenance Schedule Item",
					"field_map": {"parent": "sales_order"},
				},
			},
			target_doc,
		)

		return doclist


@frappe.whitelist()
def make_maintenance_visit(source_name, target_doc=None):
	visit = frappe.db.sql(
		"""select t1.name
		from `tabMaintenance Visit` t1, `tabMaintenance Visit Purpose` t2
		where t2.parent=t1.name and t2.prevdoc_docname=%s
		and t1.docstatus=1 and t1.completion_status='Fully Completed'""",
		source_name,
	)

	if not visit:
		doclist = get_mapped_doc(
			"Sales Order",
			source_name,
			{
				"Sales Order": {"doctype": "Maintenance Visit", "validation": {"docstatus": ["=", 1]}},
				"Sales Order Item": {
					"doctype": "Maintenance Visit Purpose",
					"field_map": {"parent": "prevdoc_docname", "parenttype": "prevdoc_doctype"},
				},
			},
			target_doc,
		)

		return doclist


@frappe.whitelist()
def get_events(start, end, filters=None):
	"""Returns events for Gantt / Calendar view rendering.

	:param start: Start date-time.
	:param end: End date-time.
	:param filters: Filters (JSON).
	"""
	from frappe.desk.calendar import get_event_conditions
	from frappe.desk.reportview import get_match_cond

	if frappe.only_has_select_perm("Sales Order"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	conditions = get_event_conditions("Sales Order", filters)
	match_conditions = get_match_cond("Sales Order")

	data = frappe.db.sql(
		f"""
		select
			distinct `tabSales Order`.name, `tabSales Order`.customer_name, `tabSales Order`.status,
			`tabSales Order`.delivery_status, `tabSales Order`.billing_status,
			`tabSales Order Item`.delivery_date
		from
			`tabSales Order`, `tabSales Order Item`
		where `tabSales Order`.name = `tabSales Order Item`.parent
			and `tabSales Order`.skip_delivery_note = 0
			and (ifnull(`tabSales Order Item`.delivery_date, '0000-00-00')!= '0000-00-00') \
			and (`tabSales Order Item`.delivery_date between %(start)s and %(end)s)
			and `tabSales Order`.docstatus < 2
			{conditions}
			{match_conditions}
		""",
		{"start": start, "end": end},
		as_dict=True,
		update={
			"allDay": 0,
			"convertToUserTz": 0,
		},
	)
	return data


@frappe.whitelist()
def make_purchase_order_for_default_supplier(
	source_name: str, selected_items: str | list | None = None, target_doc: str | Document | None = None
):
	"""Creates Purchase Order for each Supplier. Returns a list of doc objects."""

	from erpnext.setup.utils import get_exchange_rate

	if not selected_items:
		return

	if isinstance(selected_items, str):
		selected_items = json.loads(selected_items)

	def set_missing_values(source, target):
		target.supplier = supplier
		target.currency = frappe.db.get_value(
			"Supplier", filters={"name": supplier}, fieldname=["default_currency"]
		)
		company_currency = frappe.db.get_value(
			"Company", filters={"name": target.company}, fieldname=["default_currency"]
		)

		target.conversion_rate = get_exchange_rate(target.currency, company_currency, args="for_buying")

		target.apply_discount_on = ""
		target.additional_discount_percentage = 0.0
		target.discount_amount = 0.0
		target.shipping_rule = ""
		target.tc_name = ""
		target.terms = ""
		target.payment_schedule = []

		default_price_list = frappe.get_value("Supplier", supplier, "default_price_list")
		if default_price_list:
			target.buying_price_list = default_price_list

		default_payment_terms = frappe.get_value("Supplier", supplier, "payment_terms")
		if default_payment_terms:
			target.payment_terms_template = default_payment_terms

		if any(item.delivered_by_supplier == 1 for item in source.items):
			if source.shipping_address_name:
				target.shipping_address = source.shipping_address_name
				target.shipping_address_display = source.shipping_address
			else:
				target.shipping_address = source.customer_address
				target.shipping_address_display = source.address_display

			target.customer_contact_person = source.contact_person
			target.customer_contact_display = source.contact_display
			target.customer_contact_mobile = source.contact_mobile
			target.customer_contact_email = source.contact_email

		else:
			target.customer = ""
			target.customer_name = ""

		target.run_method("set_missing_values")
		target.run_method("calculate_taxes_and_totals")

	def update_item(source, target, source_parent):
		target.schedule_date = max(getdate(source.delivery_date or nowdate()), getdate(nowdate()))
		target.qty = qty_to_order[source.name]
		target.stock_qty = target.qty * flt(source.conversion_factor)
		target.project = source_parent.project

	def update_item_for_packed_item(source, target, source_parent):
		target.qty = flt(source.qty) - flt(source.ordered_qty)

	suppliers = [item.get("supplier") for item in selected_items if item.get("supplier")]
	suppliers = list(dict.fromkeys(suppliers))  # remove duplicates while preserving order

	items_to_map = get_purchase_order_item_map(source_name, selected_items)
	qty_to_order = get_qty_to_order(frappe.get_doc("Sales Order", source_name).items, "sales_order_item")

	if not suppliers:
		frappe.throw(_("Please set a Supplier against the Items to be considered in the Purchase Order."))

	purchase_orders = []
	for supplier in suppliers:
		doc = get_mapped_doc(
			"Sales Order",
			source_name,
			{
				"Sales Order": {
					"doctype": "Purchase Order",
					"field_no_map": [*CROSS_PARTY_FIELD_NO_MAP],
					"validation": {"docstatus": ["=", 1]},
				},
				"Sales Order Item": {
					"doctype": "Purchase Order Item",
					"field_map": [
						["name", "sales_order_item"],
						["parent", "sales_order"],
						["stock_uom", "stock_uom"],
						["uom", "uom"],
						["conversion_factor", "conversion_factor"],
						["delivery_date", "schedule_date"],
					],
					"field_no_map": [
						"rate",
						"price_list_rate",
						"item_tax_template",
						"discount_percentage",
						"discount_amount",
						"mapped_additional_discount_amount",
						"pricing_rules",
						"margin_type",
						"margin_rate_or_amount",
					],
					"postprocess": update_item,
					"condition": lambda doc: qty_to_order[doc.name] > 0
					and doc.supplier == supplier
					and doc.name in items_to_map
					and not is_product_bundle(doc.item_code),
				},
				"Packed Item": {
					"doctype": "Purchase Order Item",
					"field_map": [
						["name", "sales_order_packed_item"],
						["parent", "sales_order"],
						["uom", "uom"],
						["conversion_factor", "conversion_factor"],
						["parent_item", "product_bundle"],
						["rate", "rate"],
					],
					"field_no_map": [
						"price_list_rate",
						"item_tax_template",
						"discount_percentage",
						"discount_amount",
						"supplier",
						"pricing_rules",
					],
					"postprocess": update_item_for_packed_item,
					"condition": lambda doc, s=supplier: doc.parent_detail_docname in items_to_map
					and items_to_map[doc.parent_detail_docname] == s
					and flt(doc.ordered_qty) < flt(doc.qty),
				},
			},
			target_doc,
			set_missing_values,
		)

		set_delivery_date(doc.items, source_name)
		doc.insert()
		purchase_orders.append(doc)

	return purchase_orders


@frappe.whitelist()
def make_purchase_order(
	source_name: str, selected_items: str | list | None = None, target_doc: str | Document | None = None
):
	if not selected_items:
		return

	if isinstance(selected_items, str):
		selected_items = json.loads(selected_items)

	items_to_map = get_purchase_order_item_map(source_name, selected_items)
	qty_to_order = get_qty_to_order(frappe.get_doc("Sales Order", source_name).items, "sales_order_item")

	def is_drop_ship_order(target):
		drop_ship = True
		for item in target.items:
			if not item.delivered_by_supplier:
				drop_ship = False
				break

		return drop_ship

	def set_missing_values(source, target):
		target.supplier = ""
		target.apply_discount_on = ""
		target.additional_discount_percentage = 0.0
		target.discount_amount = 0.0
		target.inter_company_order_reference = ""
		target.shipping_rule = ""
		target.tc_name = ""
		target.terms = ""
		target.incoterm = ""
		target.named_place = ""
		target.payment_schedule = []

		if is_drop_ship_order(target):
			if source.shipping_address_name:
				target.shipping_address = source.shipping_address_name
				target.shipping_address_display = source.shipping_address
			else:
				target.shipping_address = source.customer_address
				target.shipping_address_display = source.address_display

			target.customer_contact_person = source.contact_person
			target.customer_contact_display = source.contact_display
			target.customer_contact_mobile = source.contact_mobile
			target.customer_contact_email = source.contact_email
		else:
			target.customer = target.customer_name = target.shipping_address = None

		target.run_method("set_missing_values")
		if not target.taxes:
			target.append_taxes_from_item_tax_template()
		target.run_method("calculate_taxes_and_totals")

	def update_item(source, target, source_parent):
		target.schedule_date = max(getdate(source.delivery_date or nowdate()), getdate(nowdate()))
		target.qty = qty_to_order[source.name]
		target.stock_qty = target.qty * flt(source.conversion_factor)
		target.project = source_parent.project

	def update_item_for_packed_item(source, target, source_parent):
		target.qty = flt(source.qty) - flt(source.ordered_qty)

	# po = frappe.get_list("Purchase Order", filters={"sales_order":source_name, "supplier":supplier, "docstatus": ("<", "2")})
	doc = get_mapped_doc(
		"Sales Order",
		source_name,
		{
			"Sales Order": {
				"doctype": "Purchase Order",
				"field_no_map": [*CROSS_PARTY_FIELD_NO_MAP],
				"validation": {"docstatus": ["=", 1]},
			},
			"Sales Order Item": {
				"doctype": "Purchase Order Item",
				"field_map": [
					["name", "sales_order_item"],
					["parent", "sales_order"],
					["stock_uom", "stock_uom"],
					["uom", "uom"],
					["conversion_factor", "conversion_factor"],
					["delivery_date", "schedule_date"],
				],
				"field_no_map": [
					"rate",
					"price_list_rate",
					"item_tax_template",
					"discount_percentage",
					"discount_amount",
					"mapped_additional_discount_amount",
					"supplier",
					"pricing_rules",
				],
				"postprocess": update_item,
				"condition": lambda doc: qty_to_order[doc.name] > 0
				and doc.name in items_to_map
				and not is_product_bundle(doc.item_code),
			},
			"Packed Item": {
				"doctype": "Purchase Order Item",
				"field_map": [
					["name", "sales_order_packed_item"],
					["parent", "sales_order"],
					["uom", "uom"],
					["conversion_factor", "conversion_factor"],
					["parent_item", "product_bundle"],
					["rate", "rate"],
				],
				"field_no_map": [
					"price_list_rate",
					"item_tax_template",
					"discount_percentage",
					"discount_amount",
					"supplier",
					"pricing_rules",
				],
				"postprocess": update_item_for_packed_item,
				"condition": lambda doc: doc.parent_detail_docname in items_to_map
				and flt(doc.ordered_qty) < flt(doc.qty),
			},
		},
		target_doc,
		set_missing_values,
	)

	set_delivery_date(doc.items, source_name)
	doc.set_onload("load_after_mapping", False)

	return doc


def get_purchase_order_item_map(source_name, selected_items):
	sales_order = frappe.get_doc("Sales Order", source_name)
	sales_order.check_permission("read")
	items_to_map = {}
	for item in selected_items:
		filters = {"name": item.get("name")} if item.get("name") else {"item_code": item.get("item_code")}
		rows = sales_order.get("items", filters)
		if len(rows) != 1:
			frappe.throw(
				_("Select a valid Sales Order row for Item {0}.").format(
					frappe.bold(item.get("item_code") or item.get("name"))
				),
				title=_("Invalid Item Selection"),
			)
		items_to_map[rows[0].name] = item.get("supplier")

	return items_to_map


def set_delivery_date(items, sales_order):
	delivery_dates = frappe.get_all(
		"Sales Order Item", filters={"parent": sales_order}, fields=["delivery_date", "item_code"]
	)

	delivery_by_item = frappe._dict()
	for date in delivery_dates:
		delivery_by_item[date.item_code] = date.delivery_date

	for item in items:
		if item.product_bundle:
			item.schedule_date = max(
				getdate(delivery_by_item.get(item.product_bundle) or nowdate()), getdate(nowdate())
			)


def is_product_bundle(item_code):
	return frappe.db.exists("Product Bundle", {"name": item_code, "disabled": 0})


@frappe.whitelist(methods=["POST"])
def make_work_orders(items: str, sales_order: str, company: str, project: str | None = None):
	"""Make Work Orders against the given Sales Order for the given `items`"""
	frappe.has_permission("Sales Order", "read", sales_order, throw=True)

	items = json.loads(items).get("items")
	out = []

	for i in items:
		if not i.get("bom"):
			frappe.throw(_("Please select BOM against item {0}").format(i.get("item_code")))
		if not i.get("pending_qty"):
			frappe.throw(_("Please select Qty against item {0}").format(i.get("item_code")))

		work_order = frappe.get_doc(
			dict(
				doctype="Work Order",
				production_item=i["item_code"],
				bom_no=i.get("bom"),
				qty=i["pending_qty"],
				company=company,
				sales_order=sales_order,
				sales_order_item=i["sales_order_item"],
				project=project,
				fg_warehouse=i["warehouse"],
				description=i["description"],
			)
		).insert()
		work_order.set_work_order_operations()
		work_order.flags.ignore_mandatory = True
		work_order.save()
		out.append(work_order)

	return [p.name for p in out]


@frappe.whitelist()
def update_status(status, name):
	if status not in ("Draft", "On Hold", "Closed"):
		frappe.throw(_("Sales Order status cannot be set to {0}").format(status))

	frappe.has_permission("Sales Order", "submit", name, throw=True)

	so = frappe.get_doc("Sales Order", name)
	if so.docstatus != 1:
		frappe.throw(_("Only a submitted Sales Order can be put On Hold, Closed or re-opened"))

	so.update_status(status)


@frappe.whitelist()
def make_raw_material_request(items, company, sales_order, project=None):
	if not frappe.has_permission("Sales Order", "write"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	if isinstance(items, str):
		items = frappe._dict(json.loads(items))

	for item in items.get("items"):
		item["include_exploded_items"] = items.get("include_exploded_items")
		item["ignore_existing_ordered_qty"] = items.get("ignore_existing_ordered_qty")
		item["include_raw_materials_from_sales_order"] = items.get("include_raw_materials_from_sales_order")

	items.update({"company": company, "sales_order": sales_order})

	item_wh = {}
	for item in items.get("items"):
		if item.get("warehouse"):
			item_wh[item.get("item_code")] = item.get("warehouse")

	raw_materials = get_items_for_material_requests(items)
	if not raw_materials:
		frappe.msgprint(_("Material Request not created, as quantity for Raw Materials already available."))
		return

	material_request = frappe.new_doc("Material Request")
	material_request.update(
		dict(
			doctype="Material Request",
			transaction_date=nowdate(),
			company=company,
			material_request_type="Purchase",
		)
	)
	for item in raw_materials:
		item_doc = frappe.get_cached_doc("Item", item.get("item_code"))

		schedule_date = add_days(nowdate(), cint(item_doc.lead_time_days))
		row = material_request.append(
			"items",
			{
				"item_code": item.get("item_code"),
				"qty": item.get("quantity"),
				"uom": item.get("uom"),
				"schedule_date": schedule_date,
				"warehouse": item_wh.get(item.get("main_bom_item")) or item.get("warehouse"),
				"sales_order": sales_order,
				"project": project,
			},
		)

		if not (strip_html(item.get("description")) and strip_html(item_doc.description)):
			row.description = item_doc.item_name or item.get("item_code")

	material_request.insert()
	material_request.flags.ignore_permissions = 1
	material_request.run_method("set_missing_values")
	material_request.submit()
	return material_request


@frappe.whitelist()
def make_inter_company_purchase_order(source_name, target_doc=None):
	from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_inter_company_transaction

	return make_inter_company_transaction("Sales Order", source_name, target_doc)


@frappe.whitelist()
def create_pick_list(source_name: str, target_doc: str | dict | Document | None = None):
	from erpnext.stock.doctype.packed_item.packed_item import is_product_bundle

	source_doc = frappe.get_doc("Sales Order", source_name)
	qty_delivered_by_pick_lists = get_qty_delivered_by_pick_lists(source_name)
	component_rows = defaultdict(list)
	for packed_item in source_doc.packed_items:
		component_rows[(packed_item.parent_detail_docname, packed_item.item_code)].append(packed_item)

	precision = frappe.get_precision("Pick List Item", "stock_qty")

	def get_qty_to_pick(stock_qty, picked_qty, delivered_without_pick_list) -> float:
		# a pick list's delivery is in its picked qty already, so only a delivery without one is added
		return flt(stock_qty - flt(picked_qty) - max(delivered_without_pick_list, 0), precision)

	def validate_sales_order():
		so = frappe.get_doc("Sales Order", source_name)
		for item in so.items:
			if item.stock_reserved_qty > 0:
				frappe.throw(
					_(
						"Cannot create a pick list for Sales Order {0} because it has reserved stock. Please unreserve the stock in order to create a pick list."
					).format(frappe.bold(source_name))
				)

	def get_item_stock_qty_to_pick(item) -> float:
		delivered_qty = flt(item.delivered_qty) * flt(item.conversion_factor)
		delivered_by_pick_lists = qty_delivered_by_pick_lists.get(item.name, 0)
		return get_qty_to_pick(flt(item.stock_qty), item.picked_qty, delivered_qty - delivered_by_pick_lists)

	def update_item_quantity(source, target, source_parent) -> None:
		# worked out in stock UOM, as a remainder rounded in the order's UOM may not convert to whole units
		target.stock_qty = get_item_stock_qty_to_pick(source)
		target.qty = target.stock_qty / (flt(source.conversion_factor) or 1)

		# update available qty
		bin_details = _get_bin_details(source.item_code, source.warehouse, source_parent.company)
		target.actual_qty = bin_details.get("actual_qty")
		target.company_total_stock = bin_details.get("company_total_stock")

	def get_packed_qty_to_pick(packed_item, parent) -> float:
		# rows of a repeated component picked or delivered beyond their qty cover its other rows, in order
		rows = component_rows[(parent.name, packed_item.item_code)]
		balances = [get_packed_row_balance(row, parent) for row in rows]
		surplus = -sum(min(balance, 0) for balance in balances)
		for row, balance in zip(rows, balances, strict=True):
			qty_to_pick = max(balance, 0) - surplus
			if row.name == packed_item.name:
				return flt(qty_to_pick, precision)
			surplus = max(-qty_to_pick, 0)

	def get_packed_row_balance(packed_item, parent) -> float:
		"""Qty left to pick on a component row, below zero if picked or delivered beyond its qty."""
		# a pick list credits a repeated component's delivery to its rows in order, so a row's
		# delivery without a pick list is below zero when its pick list rows took another row's share
		delivered_qty = flt(packed_item.qty) * flt(parent.delivered_qty) / flt(parent.qty)
		delivered_without_pick_list = delivered_qty - qty_delivered_by_pick_lists.get(packed_item.name, 0)
		return flt(packed_item.qty) - flt(packed_item.picked_qty) - delivered_without_pick_list

	def update_packed_item_qty(source, target, source_parent) -> None:
		parent = source_parent.get("items", {"name": source.parent_detail_docname})[0]
		target.qty = target.stock_qty = get_packed_qty_to_pick(source, parent)
		target.conversion_factor = 1

	def should_pick_order_item(item) -> bool:
		return (
			abs(item.delivered_qty) < abs(item.qty)
			and item.delivered_by_supplier != 1
			and not is_product_bundle(item.item_code)
			and get_item_stock_qty_to_pick(item) > 0
		)

	# Don't allow a Pick List to be created against a Sales Order that has reserved stock.
	validate_sales_order()

	doc = get_mapped_doc(
		"Sales Order",
		source_name,
		{
			"Sales Order": {
				"doctype": "Pick List",
				"field_map": {"set_warehouse": "parent_warehouse"},
				"validation": {"docstatus": ["=", 1]},
			},
			"Sales Order Item": {
				"doctype": "Pick List Item",
				"field_map": {"parent": "sales_order", "name": "sales_order_item"},
				"postprocess": update_item_quantity,
				"condition": should_pick_order_item,
			},
			"Packed Item": {
				"doctype": "Pick List Item",
				"field_map": {
					"parent": "sales_order",
					"parent_detail_docname": "sales_order_item",
					"name": "product_bundle_item",
				},
				"field_no_map": ["picked_qty"],
				"postprocess": update_packed_item_qty,
			},
		},
		target_doc,
	)

	doc.purpose = "Delivery"

	# Only auto-assign serial numbers if not picking manually
	if not doc.pick_manually:
		doc.set_item_locations()

	return doc


def get_qty_delivered_by_pick_lists(sales_order: str) -> dict:
	"""Stock qty delivered from what submitted pick lists picked, by order row or bundle component row."""
	delivered_qty = defaultdict(float)
	for row in frappe.get_all(
		"Pick List Item",
		filters={"sales_order": sales_order, "docstatus": 1, "delivered_qty": (">", 0)},
		fields=["sales_order_item", "product_bundle_item", "picked_qty", "delivered_qty"],
	):
		# a delivery beyond the pick, allowed by over delivery allowance, was not picked
		delivered_qty[row.product_bundle_item or row.sales_order_item] += min(
			flt(row.delivered_qty), flt(row.picked_qty)
		)

	return delivered_qty


def update_produced_qty_in_so_item(sales_order, sales_order_item):
	# for multiple work orders against same sales order item
	linked_wo_with_so_item = frappe.db.get_all(
		"Work Order",
		["produced_qty"],
		{"sales_order_item": sales_order_item, "sales_order": sales_order, "docstatus": 1},
	)

	total_produced_qty = 0
	for wo in linked_wo_with_so_item:
		total_produced_qty += flt(wo.get("produced_qty"))

	if not total_produced_qty and frappe.flags.in_patch:
		return

	frappe.db.set_value("Sales Order Item", sales_order_item, "produced_qty", total_produced_qty)


@frappe.whitelist()
def get_work_order_items(sales_order, for_raw_material_request=0):
	"""Returns items with BOM that already do not have a linked work order"""
	from erpnext.manufacturing.doctype.work_order.work_order import qty_against_sales_order

	if sales_order:
		so = frappe.get_doc("Sales Order", sales_order)
		so.check_permission("read")

		wo = qb.DocType("Work Order")

		items = []
		item_codes = [i.item_code for i in so.items]
		product_bundle_parents = [
			pb.new_item_code
			for pb in frappe.get_all(
				"Product Bundle", {"new_item_code": ["in", item_codes], "disabled": 0}, ["new_item_code"]
			)
		]

		overproduction_percentage_for_sales_order = (
			frappe.get_single_value("Manufacturing Settings", "overproduction_percentage_for_sales_order")
			/ 100
		)
		for table in [so.items, so.packed_items]:
			for i in table:
				bom = get_default_bom(i.item_code)
				stock_qty = i.qty if i.doctype == "Packed Item" else i.stock_qty

				if not for_raw_material_request:
					total_work_order_qty = flt(
						qb.from_(wo)
						.select(Sum(qty_against_sales_order(wo, wo.qty - wo.process_loss_qty)))
						.where(
							(wo.production_item == i.item_code)
							& (wo.sales_order == so.name)
							& (wo.sales_order_item == i.name)
							& (wo.docstatus == 1)
						)
						.run()[0][0]
					)
					pending_qty = stock_qty - total_work_order_qty
				else:
					pending_qty = stock_qty

				if not pending_qty:
					pending_qty = stock_qty * overproduction_percentage_for_sales_order

				if pending_qty > 0 and i.item_code not in product_bundle_parents:
					items.append(
						dict(
							name=i.name,
							item_code=i.item_code,
							description=i.description,
							bom=bom or "",
							warehouse=i.warehouse,
							pending_qty=pending_qty,
							required_qty=pending_qty if for_raw_material_request else 0,
							sales_order_item=i.name,
						)
					)

		return items


@frappe.whitelist()
def get_stock_reservation_status():
	return frappe.db.get_single_value("Stock Settings", "enable_stock_reservation")


def get_credit_note_return_criterion(invoice):
	"""Match return invoices that reverse both the delivery and the billing of Sales Order rows."""
	return (
		(invoice.is_return == 1)
		& (invoice.update_stock == 1)
		& (invoice.update_billed_amount_in_sales_order == 1)
	)


def get_billed_qty_query(sales_order_item):
	"""Return the qty billed against a Sales Order Item by submitted Sales Invoices."""
	invoice_item = qb.DocType("Sales Invoice Item")
	return (
		qb.from_(invoice_item)
		.select(
			IfNull(Sum(invoice_item.qty * invoice_item.conversion_factor), 0)
			/ sales_order_item.conversion_factor
		)
		.where((invoice_item.docstatus == 1) & (invoice_item.so_detail == sales_order_item.name))
	)


def get_pending_qty_criterion(sales_order_item, billed_qty):
	"""Mirror the mapper's pending quantity check."""
	invoice = qb.DocType("Sales Invoice")
	invoice_item = qb.DocType("Sales Invoice Item")
	credit_note_returned_qty = (
		qb.from_(invoice_item)
		.inner_join(invoice)
		.on(invoice.name == invoice_item.parent)
		.select(
			IfNull(Sum(-invoice_item.qty * invoice_item.conversion_factor), 0)
			/ sales_order_item.conversion_factor
		)
		.where(
			(invoice_item.docstatus == 1)
			& (invoice_item.so_detail == sales_order_item.name)
			& get_credit_note_return_criterion(invoice)
		)
	)
	returned_qty = sales_order_item.returned_qty - credit_note_returned_qty

	qty_precision = frappe.get_precision("Sales Order Item", "qty")
	has_unbilled_ordered_qty = Round(sales_order_item.qty - billed_qty, qty_precision) > 0
	has_unbilled_delivered_qty = (
		Round(sales_order_item.qty - returned_qty - billed_qty, qty_precision) > 0
	) | (Round(sales_order_item.delivered_qty - billed_qty, qty_precision) > 0)

	return has_unbilled_ordered_qty & has_unbilled_delivered_qty


def get_qty_billed_below_amount_criterion(sales_order_item, billed_qty):
	"""Mirror the mapper's check for a fully billed qty that is billed below the row amount."""
	qty_precision = frappe.get_precision("Sales Order Item", "qty")
	return (Round(sales_order_item.qty - billed_qty, qty_precision) <= 0) & (
		Abs(sales_order_item.billed_amt) < Abs(sales_order_item.amount)
	)


def get_potentially_billable_item_criterion(sales_order, sales_order_item, item):
	"""Return the row level checks the Sales Invoice mapper applies."""
	global_allowance = flt(frappe.get_cached_value("Accounts Settings", None, "over_billing_allowance"))
	allowance = (
		Case().when(item.over_billing_allowance != 0, item.over_billing_allowance).else_(global_allowance)
	)

	has_amount_headroom = (sales_order_item.base_amount == 0) | (
		Abs(sales_order_item.billed_amt) < Abs(sales_order_item.amount) * (1 + allowance / 100)
	)
	is_unit_price_row = (sales_order.has_unit_price_items == 1) & (sales_order_item.qty == 0)
	billed_qty = get_billed_qty_query(sales_order_item)
	is_billable_row = (sales_order_item.qty != 0) & (
		(has_amount_headroom & get_pending_qty_criterion(sales_order_item, billed_qty))
		| get_qty_billed_below_amount_criterion(sales_order_item, billed_qty)
	)

	return is_unit_price_row | is_billable_row


def has_potentially_billable_items(sales_order: str) -> bool:
	"""Return whether a Sales Order has an item with billing amount headroom."""
	so = qb.DocType("Sales Order")
	so_item = qb.DocType("Sales Order Item")
	item = qb.DocType("Item")

	return bool(
		qb.from_(so_item)
		.inner_join(so)
		.on(so.name == so_item.parent)
		.left_join(item)
		.on(item.name == so_item.item_code)
		.select(so_item.name)
		.where((so_item.parent == sales_order) & get_potentially_billable_item_criterion(so, so_item, item))
		.limit(1)
		.run()
	)


def get_text_search_criterion(sales_order, txt: str):
	"""Match the search text the way the Sales Order link search does."""
	meta = frappe.get_meta("Sales Order")
	conditions = []

	for fieldname in dict.fromkeys(["name", meta.title_field, *meta.get_search_fields()]):
		if not fieldname:
			continue

		field = meta.get_field(fieldname)
		if fieldname == "name" or (field and field.fieldtype in LINK_SEARCH_FIELDTYPES):
			conditions.append(sales_order[fieldname].like(f"%{txt}%"))

	return Criterion.any(conditions)


@frappe.whitelist(methods=["GET"])
@frappe.validate_and_sanitize_search_inputs
def get_potentially_billable_sales_orders(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict
):
	"""Return Sales Orders that have an item with billing amount headroom."""
	permission_type = "select" if frappe.only_has_select_perm("Sales Order") else "read"
	frappe.has_permission("Sales Order", permission_type, throw=True)

	so = qb.DocType("Sales Order")
	so_item = qb.DocType("Sales Order Item")
	item = qb.DocType("Item")

	query = frappe.qb.get_query(
		"Sales Order", fields=["name", "customer", "transaction_date", "creation"], filters=filters
	)
	if txt:
		query = query.where(get_text_search_criterion(so, txt))

	if not query.is_joined(so_item):
		query = query.inner_join(so_item).on(so_item.parent == so.name)

	return (
		query.left_join(item)
		.on(item.name == so_item.item_code)
		.where(get_potentially_billable_item_criterion(so, so_item, item))
		.where(Criterion.all(build_qb_match_conditions("Sales Order")))
		.distinct()
		.orderby(so.transaction_date, order=Order.asc)
		.orderby(so.creation, order=Order.asc)
		.limit(cint(page_len))
		.offset(cint(start))
		.run(as_dict=True)
	)
