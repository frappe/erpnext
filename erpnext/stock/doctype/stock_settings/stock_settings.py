# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

# For license information, please see license.txt


import frappe
from frappe import _
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.model.document import Document
from frappe.utils.html_utils import clean_html

from erpnext.stock.serial_batch_bundle.tracking_indexes import enqueue_missing_indexes
from erpnext.stock.utils import check_pending_reposting

BOOT_FIELDS = (
	"disable_serial_no_and_batch_selector",
	"use_inline_serial_batch_editor",
	"pick_serial_and_batch_based_on",
)


class StockSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		action_if_quality_inspection_is_not_submitted: DF.Literal["Stop", "Warn"]
		action_if_quality_inspection_is_rejected: DF.Literal["Stop", "Warn"]
		allow_existing_serial_no: DF.Check
		allow_internal_transfer_at_arms_length_price: DF.Check
		allow_negative_stock: DF.Check
		allow_negative_stock_for_batch: DF.Check
		allow_partial_reservation: DF.Check
		allow_to_edit_stock_uom_qty_for_purchase: DF.Check
		allow_to_edit_stock_uom_qty_for_sales: DF.Check
		allow_to_edit_stock_uom_qty_for_stock_entry: DF.Check
		allow_to_make_quality_inspection_after_purchase_or_delivery: DF.Check
		allow_uom_with_conversion_rate_defined_in_item: DF.Check
		auto_create_serial_and_batch_bundle_for_outward: DF.Check
		auto_indent: DF.Check
		auto_insert_price_list_rate_if_missing: DF.Check
		auto_map_raw_materials_to_finished_goods: DF.Check
		auto_reserve_serial_and_batch: DF.Check
		auto_reserve_stock: DF.Check
		auto_reserve_stock_for_sales_order_on_purchase: DF.Check
		clean_description_html: DF.Check
		disable_serial_no_and_batch_selector: DF.Check
		do_not_update_serial_batch_on_creation_of_auto_bundle: DF.Check
		do_not_use_batchwise_valuation: DF.Check
		enable_batch: DF.Check
		enable_inventory_dimensions: DF.Check
		enable_rack_and_bin: DF.Check
		enable_serial_no: DF.Check
		enable_stock_reservation: DF.Check
		item_group: DF.Link | None
		item_naming_by: DF.Literal["Item Code", "Naming Series"]
		mr_qty_allowance: DF.Float
		naming_series_prefix: DF.Data | None
		over_delivery_receipt_allowance: DF.Float
		over_picking_allowance: DF.Percent
		pick_serial_and_batch_based_on: DF.Literal["FIFO", "LIFO", "Expiry"]
		reorder_email_notify: DF.Check
		role_allowed_to_create_edit_back_dated_transactions: DF.Link | None
		role_allowed_to_over_deliver_receive: DF.Link | None
		set_serial_and_batch_bundle_naming_based_on_naming_series: DF.Check
		show_barcode_field: DF.Check
		stock_auth_role: DF.Link | None
		stock_frozen_upto: DF.Date | None
		stock_frozen_upto_days: DF.Int
		stock_uom: DF.Link | None
		update_existing_price_list_rate: DF.Check
		update_price_list_based_on: DF.Literal["Rate", "Price List Rate"]
		use_inline_serial_batch_editor: DF.Check
		use_naming_series: DF.Check
		use_serial_batch_fields: DF.Check
		validate_material_transfer_warehouses: DF.Check
		valuation_method: DF.Literal["FIFO", "Moving Average", "LIFO", "Standard Cost"]
	# end: auto-generated types

	def validate(self):
		for key in [
			"item_naming_by",
			"item_group",
			"stock_uom",
			"allow_negative_stock",
			"use_serial_batch_fields",
			"enable_serial_no",
			"enable_batch",
			"enable_rack_and_bin",
			"enable_inventory_dimensions",
			"set_serial_and_batch_bundle_naming_based_on_naming_series",
		]:
			value = self.get(key)
			frappe.db.set_default(key, "" if value is None else value)

		self.update_item_naming_settings()
		self.update_barcode_field_visibility()

		self.validate_serial_and_batch_no_settings()
		self.validate_rack_and_bin_setting()
		self.validate_inventory_dimensions_setting()
		self.cant_change_valuation_method()
		self.validate_clean_description_html()
		self.validate_pending_reposts()
		self.validate_stock_reservation()
		self.validate_auto_insert_price_list_rate_if_missing()
		self.change_precision_for_for_sales()
		self.change_precision_for_purchase()
		self.change_precision_for_stock_entry()
		self.validate_do_not_use_batchwise_valuation()

	def on_update(self):
		self.clear_boot_cache()
		enqueue_missing_indexes(self)

	def clear_boot_cache(self):
		"""Boot sends `BOOT_FIELDS` in sysdefaults."""
		if any(self.has_value_changed(field) for field in BOOT_FIELDS):
			frappe.cache.delete_key("bootinfo")
			# Requests before commit can cache the old boot again.
			frappe.db.after_commit.add(lambda: frappe.cache.delete_key("bootinfo"))

	def update_item_naming_settings(self):
		if not self.has_value_changed("item_naming_by"):
			return

		from erpnext.utilities.naming import set_by_naming_series

		set_by_naming_series(
			"Item",
			"item_code",
			self.get("item_naming_by") == "Naming Series",
			hide_name_field=True,
			make_mandatory=0,
		)

	def update_barcode_field_visibility(self):
		if not self.has_value_changed("show_barcode_field"):
			return

		for doctype, fieldname in get_transaction_barcode_fields():
			frappe.make_property_setter(
				{
					"doctype": doctype,
					"fieldname": fieldname,
					"property": "hidden",
					"value": 0 if self.show_barcode_field else 1,
				},
				validate_fields_for_doctype=False,
			)

	def validate_do_not_use_batchwise_valuation(self):
		doc_before_save = self.get_doc_before_save()
		if not doc_before_save:
			return

		if not frappe.db.exists("Inventory Bundle", {"docstatus": 1}):
			return

		if doc_before_save.do_not_use_batchwise_valuation and not self.do_not_use_batchwise_valuation:
			frappe.throw(
				_("Cannot disable {0} as it may lead to incorrect stock valuation.").format(
					frappe.bold(_("Do Not Use Batchwise Valuation"))
				)
			)

	def validate_serial_and_batch_no_settings(self):
		self.validate_tracking_is_unused("enable_serial_no", "has_serial_no")
		self.validate_tracking_is_unused("enable_batch", "has_batch_no")

	def validate_rack_and_bin_setting(self):
		if self.enable_rack_and_bin or not self.has_value_changed("enable_rack_and_bin"):
			return

		if frappe.db.exists(
			"Inventory Bundle Entry",
			{"inventory_location": ("is", "set"), "docstatus": 1, "is_cancelled": 0},
		):
			frappe.throw(
				_(
					"Cannot disable {0}, as there are submitted transactions with an Inventory Location."
				).format(frappe.bold(self.meta.get_label("enable_rack_and_bin")))
			)

	def validate_inventory_dimensions_setting(self):
		if self.enable_inventory_dimensions or not self.has_value_changed("enable_inventory_dimensions"):
			return

		if frappe.get_all("Inventory Dimension", limit=1):
			frappe.throw(
				_("Cannot disable {0}, as there are Inventory Dimensions. Delete them first.").format(
					frappe.bold(self.meta.get_label("enable_inventory_dimensions"))
				)
			)

	def validate_tracking_is_unused(self, setting, item_field):
		doc_before_save = self.get_doc_before_save()
		if not doc_before_save or not doc_before_save.get(setting) or self.get(setting):
			return

		label = frappe.bold(self.meta.get_label(setting))
		if frappe.db.exists("Inventory Bundle", {"docstatus": 1, item_field: 1}):
			frappe.throw(
				_("Cannot disable {0}, as there are submitted Inventory Bundles that use it.").format(label)
			)

		# settings hidden by this flag still apply to items that track serial / batch
		if frappe.db.exists("Item", {item_field: 1}):
			frappe.throw(_("Cannot disable {0}, as there are items that use it.").format(label))

	def cant_change_valuation_method(self):
		doc_before_save = self.get_doc_before_save()
		if not doc_before_save:
			return

		previous_valuation_method = doc_before_save.get("valuation_method")

		if previous_valuation_method and previous_valuation_method != self.valuation_method:
			# check if there are any stock ledger entries against items
			# which does not have it's own valuation method
			sle_dt = frappe.qb.DocType("Stock Ledger Entry")
			item = frappe.qb.DocType("Item")
			sle = (
				frappe.qb.from_(sle_dt)
				.select(sle_dt.name)
				.where(
					sle_dt.item_code.isin(
						frappe.qb.from_(item)
						.select(item.name)
						.where(item.valuation_method.isnull() | (item.valuation_method == ""))
					)
				)
				.where(sle_dt.is_cancelled == 0)
				.limit(1)
				.run()
			)

			if sle:
				frappe.throw(
					_(
						"Can't change the valuation method, as there are transactions against some items which do not have their own valuation method"
					)
				)

	def validate_clean_description_html(self):
		if int(self.clean_description_html or 0) and not int(self.db_get("clean_description_html") or 0):
			# changed to text
			frappe.enqueue(
				"erpnext.stock.doctype.stock_settings.stock_settings.clean_all_descriptions",
				now=frappe.in_test,
				enqueue_after_commit=True,
			)

	def validate_pending_reposts(self):
		if self.stock_frozen_upto:
			check_pending_reposting(self.stock_frozen_upto)

	def validate_stock_reservation(self):
		"""Raises an exception if the user tries to enable/disable `Stock Reservation` with `Negative Stock` or `Open Stock Reservation Entries`."""

		if not self.enable_stock_reservation and self.auto_reserve_stock:
			self.auto_reserve_stock = 0

		# Skip validation for tests
		if frappe.in_test:
			return

		# Change in value of `Allow Negative Stock`
		if self.has_value_changed("allow_negative_stock"):
			# Disable -> Enable: Don't allow if `Stock Reservation` is enabled
			if self.allow_negative_stock and self.enable_stock_reservation:
				frappe.throw(
					_("As {0} is enabled, you can not enable {1}.").format(
						frappe.bold(_("Stock Reservation")), frappe.bold(_("Allow Negative Stock"))
					)
				)

		# Change in value of `Enable Stock Reservation`
		if self.has_value_changed("enable_stock_reservation"):
			# Disable -> Enable
			if self.enable_stock_reservation:
				# Don't allow if `Allow Negative Stock` is enabled
				if self.allow_negative_stock:
					frappe.throw(
						_("As {0} is enabled, you can not enable {1}.").format(
							frappe.bold(_("Allow Negative Stock")), frappe.bold(_("Stock Reservation"))
						)
					)

			# Enable -> Disable
			else:
				# Don't allow if there are open Stock Reservation Entries
				has_reserved_stock = has_open_stock_reservation()

				if has_reserved_stock:
					frappe.throw(
						_("As there is reserved stock, you cannot disable {0}.").format(
							frappe.bold(_("Stock Reservation"))
						)
					)

	def validate_auto_insert_price_list_rate_if_missing(self):
		if (
			self.auto_insert_price_list_rate_if_missing
			and self.has_value_changed("auto_insert_price_list_rate_if_missing")
			and frappe.get_single_value("Selling Settings", "fallback_to_default_price_list")
		):
			selling_meta = frappe.get_meta("Selling Settings")
			frappe.msgprint(
				_(
					"You have enabled {0} and {1} in {2}. This can lead to prices from the default price list being inserted in the transaction price list."
				).format(
					"<i>{}</i>".format(
						self.meta.get_translated_label("auto_insert_price_list_rate_if_missing")
					),
					"<i>{}</i>".format(selling_meta.get_translated_label("fallback_to_default_price_list")),
					frappe.bold(_("Selling Settings")),
				)
			)

	def change_precision_for_for_sales(self):
		doc_before_save = self.get_doc_before_save()
		if doc_before_save and (
			doc_before_save.allow_to_edit_stock_uom_qty_for_sales
			== self.allow_to_edit_stock_uom_qty_for_sales
		):
			return

		if self.allow_to_edit_stock_uom_qty_for_sales:
			doctypes = ["Sales Order Item", "Sales Invoice Item", "Delivery Note Item", "Quotation Item"]
			self.make_property_setter_for_precision(doctypes)

	def change_precision_for_purchase(self):
		doc_before_save = self.get_doc_before_save()
		if doc_before_save and (
			doc_before_save.allow_to_edit_stock_uom_qty_for_purchase
			== self.allow_to_edit_stock_uom_qty_for_purchase
		):
			return

		if self.allow_to_edit_stock_uom_qty_for_purchase:
			doctypes = [
				"Purchase Order Item",
				"Purchase Receipt Item",
				"Purchase Invoice Item",
				"Request for Quotation Item",
				"Supplier Quotation Item",
				"Material Request Item",
			]
			self.make_property_setter_for_precision(doctypes)

	def change_precision_for_stock_entry(self):
		doc_before_save = self.get_doc_before_save()
		if doc_before_save and (
			doc_before_save.allow_to_edit_stock_uom_qty_for_stock_entry
			== self.allow_to_edit_stock_uom_qty_for_stock_entry
		):
			return

		if self.allow_to_edit_stock_uom_qty_for_stock_entry:
			doctypes = ["Stock Entry Detail"]
			self.make_property_setter_for_precision(doctypes)

	@staticmethod
	def make_property_setter_for_precision(doctypes):
		for doctype in doctypes:
			make_property_setter(
				doctype,
				"conversion_factor",
				"precision",
				9,
				"Float",
				validate_fields_for_doctype=False,
			)


def clean_all_descriptions():
	for item in frappe.get_all("Item", ["name", "description"]):
		if item.description:
			clean_description = clean_html(item.description)
			if item.description != clean_description:
				frappe.db.set_value("Item", item.name, "description", clean_description)


@frappe.whitelist()
def get_enable_stock_uom_editing():
	return frappe.get_single_value(
		"Stock Settings",
		[
			"allow_to_edit_stock_uom_qty_for_sales",
			"allow_to_edit_stock_uom_qty_for_purchase",
			"allow_to_edit_stock_uom_qty_for_stock_entry",
		],
		as_dict=1,
	)


def get_transaction_barcode_fields():
	fields = []
	for doctype in frappe.get_all("DocField", filters={"fieldname": "scan_barcode"}, pluck="parent"):
		fields.append((doctype, "scan_barcode"))
		for table_field in frappe.get_meta(doctype).get_table_fields():
			if frappe.get_meta(table_field.options).has_field("barcode"):
				fields.append((table_field.options, "barcode"))

	return fields


def has_open_stock_reservation() -> bool:
	sre = frappe.qb.DocType("Stock Reservation Entry")
	return bool(
		frappe.qb.from_(sre)
		.select(sre.name)
		.where(
			(sre.docstatus == 1)
			& (sre.reserved_qty - sre.delivered_qty - sre.transferred_qty - sre.consumed_qty > 0)
		)
		.limit(1)
		.run()
	)
