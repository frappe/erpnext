# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import collections
import csv
import json
import re
from collections import Counter, defaultdict

import frappe
import frappe.query_builder
from frappe import _, _dict, bold
from frappe.model.document import Document
from frappe.model.naming import make_autoname
from frappe.permissions import get_user_permissions
from frappe.query_builder import Criterion
from frappe.query_builder.functions import Abs, Coalesce, Concat_ws, Sum
from frappe.utils import (
	cint,
	create_batch,
	cstr,
	flt,
	format_datetime,
	get_datetime,
	get_link_to_form,
	getdate,
	now,
	nowtime,
	parse_json,
	today,
)
from frappe.utils.csvutils import build_csv_response

from erpnext import _is_within_user_permissions, _refuse, require_permission
from erpnext.buying.doctype.buying_settings.buying_settings import (
	is_material_from_in_transit_warehouse,
	is_rejected_material_valued,
)
from erpnext.stock.doctype.purchase_receipt_item.purchase_receipt_item import PurchaseReceiptItem
from erpnext.stock.doctype.serial_and_batch_bundle.entry_update import BundleEntryUpdate
from erpnext.stock.serial_batch_bundle import (
	BatchNoValuation,
	SerialNoValuation,
	get_batch_nos,
	get_batches_from_bundle,
)
from erpnext.stock.serial_batch_bundle import get_serial_nos as get_serial_nos_from_bundle
from erpnext.stock.valuation import FIFOValuation, LIFOValuation

MIN_PAGE_LENGTH = 500


class SerialNoExistsInFutureTransactionError(frappe.ValidationError):
	pass


class BatchNegativeStockError(frappe.ValidationError):
	pass


class SerialNoDuplicateError(frappe.ValidationError):
	pass


class SerialNoWarehouseError(frappe.ValidationError):
	pass


class SerialandBatchBundle(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.serial_and_batch_entry.serial_and_batch_entry import SerialandBatchEntry

		amended_from: DF.Link | None
		avg_rate: DF.Float
		company: DF.Link
		entries: DF.Table[SerialandBatchEntry]
		has_batch_no: DF.Check
		has_serial_no: DF.Check
		is_cancelled: DF.Check
		is_packed: DF.Check
		is_rejected: DF.Check
		item_code: DF.Link
		item_group: DF.Link | None
		item_name: DF.Data | None
		naming_series: DF.Literal["", "SABB-.########"]
		posting_datetime: DF.Datetime | None
		returned_against: DF.Data | None
		total_amount: DF.Float
		total_qty: DF.Float
		type_of_transaction: DF.Literal["", "Inward", "Outward", "Maintenance", "Asset Repair"]
		voucher_detail_no: DF.Data | None
		voucher_no: DF.DynamicLink | None
		voucher_type: DF.Link
		warehouse: DF.Link | None
	# end: auto-generated types

	def autoname(self):
		if frappe.get_single_value(
			"Stock Settings", "set_serial_and_batch_bundle_naming_based_on_naming_series"
		):
			if not self.naming_series:
				frappe.throw(_("Naming Series is mandatory"))

			naming_series = self.naming_series
			if "#" not in naming_series:
				naming_series += ".#####"

			self.name = make_autoname(self.naming_series)
		else:
			try:
				self.name = frappe.generate_hash(length=20)
			except frappe.DuplicateEntryError:
				self.autoname()

	def validate(self):
		self.validate_allow_to_set_serial_batch()
		if self.docstatus == 1 and self.voucher_detail_no:
			self.validate_voucher_detail_no()

		self.reset_serial_batch_bundle()
		self.set_batch_no()
		self.validate_serial_and_batch_no()
		self.validate_duplicate_serial_and_batch_no()
		self.validate_voucher_no()

		if self.type_of_transaction == "Maintenance":
			return

		self.allow_existing_serial_nos()
		if self.docstatus == 1:
			if not self.flags.ignore_validate_serial_batch or frappe.in_test:
				self.validate_serial_nos_duplicate()

			self.check_future_entries_exists()
		elif (
			self.has_serial_no
			and self.type_of_transaction == "Outward"
			and self.voucher_type != "Stock Reconciliation"
			and self.voucher_no
		):
			self.validate_serial_no_status()

		self.set_is_outward()
		self.calculate_total_qty(save=False)
		self.set_warehouse()

		if self.voucher_type != "Stock Entry" or not self.voucher_no or self.docstatus == 1:
			self.set_incoming_rate()

		self.calculate_qty_and_amount()
		self.set_child_details()

	def validate_allow_to_set_serial_batch(self):
		if not frappe.db.get_single_value("Stock Settings", "enable_serial_and_batch_no_for_item"):
			frappe.throw(
				_(
					"Please check the 'Activate Serial and Batch No for Item' checkbox in the {0} to make Serial and Batch Bundle for the item."
				).format(get_link_to_form("Stock Settings", "Stock Settings")),
				title=_("Serial and Batch No for Item Disabled"),
			)

	def validate_serial_no_status(self):
		serial_nos = [d.serial_no for d in self.entries if d.serial_no]
		invalid_serial_nos = frappe.get_all(
			"Serial No",
			filters={
				"name": ("in", serial_nos),
				"warehouse": ("!=", self.warehouse),
			},
			pluck="name",
		)

		if invalid_serial_nos:
			msg = _(
				"You cannot outward following {0} as either they are Delivered, Inactive or located in a different warehouse."
			).format(_("Serial Nos") if len(invalid_serial_nos) > 1 else _("Serial No"))
			msg += "<hr>"
			msg += ", ".join(sn for sn in invalid_serial_nos)
			frappe.throw(msg)

	def validate_voucher_detail_no(self):
		if self.type_of_transaction not in ["Inward", "Outward"] or self.voucher_type in [
			"Installation Note",
			"Job Card",
			"Maintenance Schedule",
			"Pick List",
		]:
			return

		if self.voucher_type == "POS Invoice":
			if not frappe.db.exists("POS Invoice Item", self.voucher_detail_no):
				frappe.throw(
					_("The serial and batch bundle {0} not linked to {1} {2}").format(
						bold(self.name), self.voucher_type, bold(self.voucher_no)
					)
				)

		elif not frappe.db.exists("Stock Ledger Entry", {"voucher_detail_no": self.voucher_detail_no}):
			if self.voucher_type in ["Delivery Note", "Sales Invoice"] and frappe.db.exists(
				"Packed Item", self.voucher_detail_no
			):
				return

			frappe.throw(
				_("The serial and batch bundle {0} not linked to {1} {2}").format(
					bold(self.name), self.voucher_type, bold(self.voucher_no)
				)
			)

	def allow_existing_serial_nos(self):
		if self.type_of_transaction == "Outward" or not self.has_serial_no:
			return

		if frappe.get_single_value("Stock Settings", "allow_existing_serial_no"):
			return

		if self.voucher_type not in ["Purchase Receipt", "Purchase Invoice", "Stock Entry"]:
			return

		if self.voucher_type == "Stock Entry" and frappe.get_cached_value(
			"Stock Entry", self.voucher_no, "purpose"
		) in ["Material Transfer", "Send to Subcontractor", "Material Transfer for Manufacture"]:
			return

		serial_nos = [d.serial_no for d in self.entries if d.serial_no]
		if not serial_nos:
			return

		entry = frappe.qb.DocType("Serial and Batch Entry")
		bundle = frappe.qb.DocType("Serial and Batch Bundle")
		query = (
			frappe.qb.from_(entry)
			.join(bundle)
			.on(bundle.name == entry.parent)
			.select(entry.serial_no, entry.parent, bundle.voucher_type, bundle.voucher_no)
			.where((entry.serial_no.isin(serial_nos)) & (entry.docstatus == 1) & (entry.qty < 0))
		)
		if self.docstatus == 0:
			# a serial no still in stock may be moving (e.g. a batch split), so check it on submit
			serial_no = frappe.qb.DocType("Serial No")
			query = (
				query.join(serial_no)
				.on(serial_no.name == entry.serial_no)
				.where(Coalesce(serial_no.warehouse, "") == "")
			)

		data = query.run(as_dict=True)

		# a serial no issued by this same voucher is moved within it, not received again
		moved = {
			row.serial_no
			for row in data
			if row.voucher_type == self.voucher_type and row.voucher_no == self.voucher_no
		}
		data = [row for row in data if row.serial_no not in moved]

		note = "<br><br> <b>Note</b>:<br>"
		for row in data:
			frappe.throw(
				_(
					"You can't process the serial number {0} as it has already been used in the SABB {1}. {2} if you want to inward same serial number multiple times then enabled 'Allow existing Serial No to be Manufactured/Received again' in the {3}"
				).format(
					row.serial_no,
					get_link_to_form("Serial and Batch Bundle", row.parent),
					note,
					get_link_to_form("Stock Settings", "Stock Settings"),
				)
			)

	def reset_serial_batch_bundle(self):
		if self.is_new() and self.amended_from:
			for field in ["is_cancelled", "is_rejected"]:
				if self.get(field):
					self.set(field, 0)

			if self.voucher_detail_no:
				self.voucher_detail_no = None

	def set_batch_no(self):
		if self.has_serial_no and self.has_batch_no:
			serial_nos = [d.serial_no for d in self.entries if d.serial_no]
			has_no_batch = any(not d.batch_no for d in self.entries)
			if not has_no_batch:
				return

			serial_no_batch = frappe._dict(
				frappe.get_all(
					"Serial No",
					filters={"name": ("in", serial_nos)},
					fields=["name", "batch_no"],
					as_list=True,
				)
			)

			for row in self.entries:
				if not row.batch_no:
					row.batch_no = serial_no_batch.get(row.serial_no)

	def validate_serial_nos_inventory(self):
		if not (self.has_serial_no and self.type_of_transaction == "Outward"):
			return

		if self.voucher_type == "Stock Reconciliation":
			serial_nos, batches = self.get_serial_nos_for_validate()
		else:
			serial_nos = [d.serial_no for d in self.entries if d.serial_no]

		if not serial_nos:
			return

		kwargs = {
			"item_code": self.item_code,
			"warehouse": self.warehouse,
			"check_serial_nos": True,
			"serial_nos": serial_nos,
			"sabb_voucher_type": self.voucher_type,
			"sabb_voucher_no": self.voucher_no,
			"sabb_voucher_detail_no": self.voucher_detail_no,
		}

		if self.voucher_type == "POS Invoice":
			kwargs["ignore_voucher_nos"] = [self.voucher_no]

		if self.voucher_type == "Stock Reconciliation":
			kwargs.update(
				{
					"voucher_no": self.voucher_no,
					"posting_datetime": self.posting_datetime,
				}
			)

		available_serial_nos = get_available_serial_nos(frappe._dict(kwargs))

		serial_no_warehouse = {}
		for data in available_serial_nos:
			if data.serial_no not in serial_nos:
				continue

			serial_no_warehouse[data.serial_no] = data.warehouse

		for serial_no in serial_nos:
			if not serial_no_warehouse.get(serial_no) or serial_no_warehouse.get(serial_no) != self.warehouse:
				reservation = get_serial_no_reservation(self.item_code, serial_no, self.warehouse)
				if reservation:
					self.throw_error_message(
						_(
							"Serial No {0} is in warehouse {1} but is reserved for {2} {3} via {4}. Please use an unreserved serial number or cancel the reservation."
						).format(
							bold(serial_no),
							bold(self.warehouse),
							reservation.voucher_type,
							bold(reservation.voucher_no),
							get_link_to_form("Stock Reservation Entry", reservation.name),
						),
						SerialNoWarehouseError,
					)
				else:
					self.throw_error_message(
						_("Serial No {0} is not present in the warehouse {1}.").format(
							bold(serial_no), bold(self.warehouse)
						),
						SerialNoWarehouseError,
					)

	def validate_serial_nos_duplicate(self):
		# Don't inward same serial number multiple times
		if self.voucher_type in ["POS Invoice", "Pick List"]:
			return

		if not self.warehouse:
			return

		if self.voucher_type in ["Stock Reconciliation", "Stock Entry"] and self.docstatus != 1:
			return

		if not (self.has_serial_no and self.type_of_transaction == "Inward"):
			return

		serial_nos = [d.serial_no for d in self.entries if d.serial_no]
		kwargs = frappe._dict(
			{
				"item_code": self.item_code,
				"posting_datetime": self.posting_datetime,
				"serial_nos": serial_nos,
				"check_serial_nos": True,
				"for_stock_levels": True,
				"ignore_reserved_stock": True,
			}
		)

		if self.docstatus == 1:
			kwargs["ignore_voucher_detail_no"] = self.voucher_detail_no
			kwargs["voucher_no"] = self.voucher_no

		available_serial_nos = get_available_serial_nos(kwargs)
		for data in available_serial_nos:
			if data.serial_no in serial_nos:
				self.throw_duplicate_serial_no(data.serial_no, data.warehouse)

		if self.docstatus == 1:
			self.validate_serial_nos_in_same_row(serial_nos)

		if (
			self.voucher_type == "Stock Entry"
			and self.type_of_transaction == "Inward"
			and frappe.get_cached_value("Stock Entry", self.voucher_no, "purpose")
			in ["Manufacture", "Repack"]
		):
			serial_nos = frappe.get_all(
				"Serial No", filters={"name": ("in", serial_nos), "status": "Delivered"}, pluck="name"
			)

			if serial_nos:
				if len(serial_nos) == 1:
					frappe.throw(
						_(
							"Serial No {0} is already Delivered. You cannot use them again in Manufacture / Repack entry."
						).format(bold(serial_nos[0]))
					)
				else:
					frappe.throw(
						_(
							"Serial Nos {0} are already Delivered. You cannot use them again in Manufacture / Repack entry."
						).format(bold(", ".join(serial_nos)))
					)

	def validate_serial_nos_in_same_row(self, serial_nos):
		"""Check the row's other inward bundles (e.g. accepted and rejected), which the ledger check skips."""
		if not serial_nos:
			return

		bundle = frappe.qb.DocType("Serial and Batch Bundle")
		entry = frappe.qb.DocType("Serial and Batch Entry")
		data = (
			frappe.qb.from_(entry)
			.inner_join(bundle)
			.on(entry.parent == bundle.name)
			.select(entry.serial_no, bundle.warehouse)
			.where(
				(bundle.voucher_type == self.voucher_type)
				& (bundle.voucher_no == self.voucher_no)
				& (bundle.voucher_detail_no == self.voucher_detail_no)
				& (bundle.name != self.name)
				& (bundle.type_of_transaction == "Inward")
				& (bundle.docstatus == 1)
				& (bundle.is_cancelled == 0)
				& (entry.serial_no.isin(serial_nos))
			)
			.limit(1)
			.run(as_dict=True)
		)

		if data:
			self.throw_duplicate_serial_no(data[0].serial_no, data[0].warehouse)

	def throw_duplicate_serial_no(self, serial_no, warehouse):
		self.throw_error_message(
			_("Serial No {0} is already present in the warehouse {1}.").format(
				bold(serial_no), bold(warehouse)
			),
			SerialNoDuplicateError,
		)

	def throw_error_message(self, message, exception=frappe.ValidationError):
		frappe.throw(message, exception, title=_("Error"))

	def set_incoming_rate(self, parent=None, row=None, save=False, allow_negative_stock=False, prev_sle=None):
		if self.type_of_transaction not in ["Inward", "Outward"] or self.voucher_type in [
			"Installation Note",
			"Job Card",
			"Maintenance Schedule",
			"Pick List",
		]:
			return

		if return_against := self.get_return_against(parent=parent):
			self.set_valuation_rate_for_return_entry(return_against, row, save, prev_sle=prev_sle)
		elif self.type_of_transaction == "Outward":
			self.set_incoming_rate_for_outward_transaction(
				row, save, allow_negative_stock=allow_negative_stock
			)
		else:
			self.set_incoming_rate_for_inward_transaction(row, save, prev_sle=prev_sle)

	def set_valuation_rate_for_return_entry(self, return_against, row, save=False, prev_sle=None):
		if valuation_details := self.get_valuation_rate_for_return_entry(return_against):
			from erpnext.stock.utils import get_valuation_method, is_serial_no_wise_valuation_disabled

			skip_rate_update = is_serial_no_wise_valuation_disabled(self.item_code)
			valuation_method = get_valuation_method(self.item_code, self.company)

			# An outward return must go out at the batch's current average rate for a
			# batchwise valuation batch. The original receipt rate is only correct while
			# the batch still holds stock at that rate; once other receipts have changed
			# the average, removing at the original rate strands a residue in the batch
			# value (negative when returning the costlier receipt).
			batchwise_avg_rates = self.get_batchwise_return_avg_rates()

			stock_queue = []
			non_batchwise_batches = []
			if not self.has_serial_no and valuation_method in ("FIFO", "LIFO"):
				non_batchwise_batches = frappe.get_all(
					"Batch",
					filters={
						"name": ("in", [d.batch_no for d in self.entries if d.batch_no]),
						"use_batchwise_valuation": 0,
					},
					pluck="name",
				)

				if non_batchwise_batches and prev_sle and prev_sle.stock_queue:
					stock_queue = parse_json(prev_sle.stock_queue)

			for row in self.entries:
				if valuation_details:
					self.validate_returned_serial_batch_no(return_against, row, valuation_details)

				if skip_rate_update:
					continue

				if row.serial_no:
					valuation_rate = valuation_details["serial_nos"].get(row.serial_no)
				else:
					valuation_rate = valuation_details["batches"].get(row.batch_no)

				if frappe.flags.through_repost_item_valuation and valuation_rate is None:
					# if different serial nos / batches are returned
					if row.serial_no:
						serial_nos = sorted(list(valuation_details["serial_nos"].keys()))
						valuation_rate = valuation_details["serial_nos"].get(serial_nos[cint(row.idx) - 1])
					else:
						batches = sorted(list(valuation_details["batches"].keys()))
						valuation_rate = valuation_details["batches"].get(batches[cint(row.idx) - 1])

				# a batch with an available balance goes out at its current average rate (a
				# valid 0.0 included); the original receipt rate applies only when there is
				# no balance to average
				if not row.serial_no and row.batch_no in batchwise_avg_rates:
					valuation_rate = batchwise_avg_rates[row.batch_no]

				row.incoming_rate = flt(valuation_rate)
				row.stock_value_difference = flt(row.qty) * flt(row.incoming_rate)

				if (
					non_batchwise_batches
					and row.batch_no in non_batchwise_batches
					and row.incoming_rate is not None
				):
					if flt(row.qty) > 0:
						stock_queue.append([row.qty, row.incoming_rate])
					elif flt(row.qty) < 0:
						queue_class = LIFOValuation if valuation_method == "LIFO" else FIFOValuation
						stock_queue = queue_class(stock_queue)
						stock_queue.remove_stock(
							qty=abs(row.qty), outgoing_rate=row.incoming_rate, is_return_purchase_entry=True
						)
						stock_queue = stock_queue.state
					row.stock_queue = json.dumps(stock_queue)

				if save:
					row.db_set(
						{
							"incoming_rate": row.incoming_rate,
							"stock_value_difference": row.stock_value_difference,
							"stock_queue": row.get("stock_queue"),
						}
					)

		elif self.type_of_transaction == "Inward":
			self.set_incoming_rate_for_inward_transaction(row, save, prev_sle=prev_sle)

	def get_batchwise_return_avg_rates(self):
		from erpnext.stock.utils import get_valuation_method

		if self.type_of_transaction != "Outward" or self.has_serial_no:
			return {}

		batch_nos = [d.batch_no for d in self.entries if d.batch_no]
		if not batch_nos:
			return {}

		if get_valuation_method(
			self.item_code, self.company
		) == "Moving Average" and frappe.db.get_single_value(
			"Stock Settings", "do_not_use_batchwise_valuation"
		):
			return {}

		batchwise_batches = frappe.get_all(
			"Batch",
			filters={"name": ("in", batch_nos), "use_batchwise_valuation": 1},
			pluck="name",
		)
		if not batchwise_batches:
			return {}

		# scoped to batchwise batches only, so BatchNoValuation's non-batchwise
		# machinery never runs for them
		sle = self.get_sle_for_outward_transaction()
		sle.batch_nos = {batch_no: sle.batch_nos[batch_no] for batch_no in batchwise_batches}
		sle.batchwise_valuation_batches = batchwise_batches
		sn_obj = BatchNoValuation(sle=sle, item_code=self.item_code, warehouse=self.warehouse)
		return {
			batch_no: abs(flt(sn_obj.batch_avg_rate.get(batch_no)))
			for batch_no in batchwise_batches
			if flt(sn_obj.available_qty.get(batch_no))
		}

	def validate_returned_serial_batch_no(self, return_against, row, original_inv_details):
		if frappe.flags.through_repost_item_valuation and not frappe.in_test:
			return

		if row.serial_no and row.serial_no not in original_inv_details["serial_nos"]:
			self.throw_error_message(
				_(
					"Serial No {0} is not present in the {1} {2}, hence you can't return it against the {1} {2}"
				).format(bold(row.serial_no), self.voucher_type, bold(return_against))
			)

		if row.batch_no and row.batch_no not in original_inv_details["batches"]:
			self.throw_error_message(
				_(
					"Batch No {0} is not present in the original {1} {2}, hence you can't return it against the {1} {2}"
				).format(bold(row.batch_no), self.voucher_type, bold(return_against))
			)

	def get_valuation_rate_for_return_entry(self, return_against):
		from erpnext.controllers.sales_and_purchase_return import get_warehouses_for_return

		if not self.voucher_detail_no:
			return {}

		field = {
			"Sales Invoice": "sales_invoice_item",
			"Purchase Invoice": "purchase_invoice_item",
			"Delivery Note": "dn_detail",
			"Purchase Receipt": "purchase_receipt_item",
			"Subcontracting Receipt": "subcontracting_receipt_item",
		}.get(self.voucher_type)

		return_against_voucher_detail_no = frappe.db.get_value(
			self.child_table, self.voucher_detail_no, field
		)

		if not return_against_voucher_detail_no and self.voucher_type in ("Delivery Note", "Sales Invoice"):
			# Bundles built via the use_serial_batch_fields / SLE-driven path keep the Packed Item
			# as voucher_detail_no (not remapped to the DN/SI Item), so the lookup above misses.
			return_against_voucher_detail_no = self.get_return_against_packed_item(field)

		if not return_against_voucher_detail_no and self.voucher_type == "Subcontracting Receipt":
			return self.get_valuation_rate_for_returned_supplied_item(return_against)

		filters = [
			["Serial and Batch Bundle", "voucher_no", "=", return_against],
			["Serial and Batch Entry", "docstatus", "=", 1],
			["Serial and Batch Bundle", "is_cancelled", "=", 0],
			["Serial and Batch Bundle", "item_code", "=", self.item_code],
			["Serial and Batch Bundle", "voucher_detail_no", "=", return_against_voucher_detail_no],
		]

		# Added to handle rejected warehouse case
		return_warehouse = None
		if self.voucher_type in ["Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"]:
			warehouses = get_warehouses_for_return(self.voucher_type, return_against_voucher_detail_no)
			if self.warehouse in warehouses:
				return_warehouse = self.warehouse
				filters.append(["Serial and Batch Entry", "warehouse", "=", return_warehouse])

		bundle_data = frappe.get_all(
			"Serial and Batch Bundle",
			fields=[
				"name",
				"`tabSerial and Batch Entry`.`serial_no`",
				"`tabSerial and Batch Entry`.`batch_no`",
				"`tabSerial and Batch Entry`.`qty`",
				"`tabSerial and Batch Entry`.`incoming_rate`",
			],
			filters=filters,
			order_by="`tabSerial and Batch Bundle`.`creation`, `tabSerial and Batch Entry`.`idx`",
		)
		if delivered_bundle := self.get_delivered_packed_item_bundle():
			# the delivered packed row's own rate wins for a batch other packed rows delivered too
			bundle_data.sort(key=lambda row: row.name == delivered_bundle)

		if not bundle_data:
			bundle_data = self.get_legacy_valuation_rate_for_return_entry(
				return_against, return_against_voucher_detail_no, return_warehouse
			)

		return self.get_valuation_details(bundle_data)

	def get_valuation_rate_for_returned_supplied_item(self, return_against):
		"""Rates of the serial nos and batches the returned receipt consumed for this raw material row."""
		returned = frappe.qb.DocType("Subcontracting Receipt Supplied Item")
		consumed = frappe.qb.DocType("Subcontracting Receipt Supplied Item").as_("consumed")
		item = frappe.qb.DocType("Subcontracting Receipt Item")
		original = frappe.qb.DocType("Subcontracting Receipt Item").as_("original")
		entry = frappe.qb.DocType("Serial and Batch Entry")

		bundle_data = (
			frappe.qb.from_(returned)
			.join(item)
			.on(item.name == returned.reference_name)
			.join(original)
			.on(original.name == item.subcontracting_receipt_item)
			.join(consumed)
			.on((consumed.reference_name == original.name) & (consumed.rm_item_code == returned.rm_item_code))
			.join(entry)
			.on(entry.parent == consumed.serial_and_batch_bundle)
			.select(entry.parent.as_("name"), entry.serial_no, entry.batch_no, entry.qty, entry.incoming_rate)
			.where(
				(returned.name == self.voucher_detail_no)
				& (consumed.parent == return_against)
				& (entry.docstatus == 1)
				# returned rejected goods bring raw materials back at the row rate, see get_rejected_return_rows
				& (item.warehouse != Coalesce(original.rejected_warehouse, ""))
			)
			.orderby(consumed.idx)
			.orderby(entry.idx)
		).run(as_dict=True)

		return self.get_valuation_details(bundle_data)

	@staticmethod
	def get_valuation_details(bundle_data):
		if not bundle_data:
			return {}

		valuation_details = frappe._dict(
			{
				"serial_nos": defaultdict(float),
				"batches": defaultdict(float),
			}
		)
		batch_entries = defaultdict(list)
		# the last bundle of a batch sets its rate, see get_delivered_packed_item_bundle
		last_bundle = {}
		for row in bundle_data:
			if row.serial_no:
				valuation_details["serial_nos"][row.serial_no] = row.incoming_rate
			if row.batch_no:
				batch_entries[(row.name, row.batch_no)].append(row)
				last_bundle[row.batch_no] = row.name

		for batch_no, bundle in last_bundle.items():
			valuation_details["batches"][batch_no] = get_average_rate(batch_entries[(bundle, batch_no)])

		return valuation_details

	def get_delivered_packed_item_bundle(self):
		"""Bundle of the delivered packed row that the return's packed row of this bundle reverses."""
		if self.voucher_type not in ("Delivery Note", "Sales Invoice"):
			return

		returned = frappe.qb.DocType("Packed Item")
		delivered = frappe.qb.DocType("Packed Item").as_("delivered")
		bundles = (
			frappe.qb.from_(returned)
			.join(delivered)
			.on(delivered.name == returned.return_against_packed_item)
			.select(delivered.serial_and_batch_bundle)
			# a packed row's bundle points to the packed row, or to its bundle row once posted
			.where(
				(returned.name == self.voucher_detail_no)
				| (
					(returned.parent_detail_docname == self.voucher_detail_no)
					& (returned.serial_and_batch_bundle == self.name)
				)
			)
			.limit(1)
			.run()
		)
		return bundles[0][0] if bundles else None

	def get_return_against_packed_item(self, field):
		"""Resolve the original DN/SI Item when a return bundle's voucher_detail_no is the Packed Item."""
		parent_detail_docname = frappe.db.get_value(
			"Packed Item", self.voucher_detail_no, "parent_detail_docname"
		)
		if not parent_detail_docname:
			return

		return frappe.db.get_value(self.child_table, parent_detail_docname, field)

	def get_legacy_valuation_rate_for_return_entry(
		self, return_against, return_against_voucher_detail_no, return_warehouse=None
	):
		"""Return the original line's rate per serial no / batch from the SLE, for legacy entries with no bundle."""
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		if not (self.has_serial_no or self.has_batch_no):
			return []

		sle = frappe.qb.DocType("Stock Ledger Entry")
		query = (
			frappe.qb.from_(sle)
			.select(
				sle.serial_no, sle.batch_no, sle.incoming_rate, sle.actual_qty, sle.stock_value_difference
			)
			.where(
				(sle.voucher_no == return_against)
				& (sle.voucher_detail_no == return_against_voucher_detail_no)
				& (sle.item_code == self.item_code)
				& (sle.is_cancelled == 0)
				& (sle.serial_and_batch_bundle.isnull())
			)
		)

		if return_warehouse:
			query = query.where(sle.warehouse == return_warehouse)

		data = []
		for d in query.run(as_dict=True):
			incoming_rate = d.incoming_rate
			if d.actual_qty < 0:
				# An outgoing entry (e.g. a delivery) has no incoming rate, use its outgoing value
				incoming_rate = abs(d.stock_value_difference / d.actual_qty)

			if d.serial_no:
				for serial_no in get_serial_nos(d.serial_no):
					data.append(
						frappe._dict(
							{"serial_no": serial_no, "batch_no": d.batch_no, "incoming_rate": incoming_rate}
						)
					)
			elif d.batch_no:
				data.append(
					frappe._dict({"serial_no": None, "batch_no": d.batch_no, "incoming_rate": incoming_rate})
				)

		return data

	def calculate_total_qty(self, save=True):
		self.total_qty = 0.0
		for d in self.entries:
			d.qty = 1 if self.has_serial_no and abs(d.qty) > 1 else abs(d.qty) if d.qty else 0
			d.stock_value_difference = abs(d.stock_value_difference) if d.stock_value_difference else 0
			if self.type_of_transaction == "Outward":
				d.qty *= -1
				d.stock_value_difference *= -1

			self.total_qty += flt(d.qty)

		if save:
			self.db_set("total_qty", self.total_qty)

	def get_serial_nos(self):
		return [d.serial_no for d in self.entries if d.serial_no]

	def update_valuation_rate(self, valuation_rate=None, save=False):
		for row in self.entries:
			row.incoming_rate = valuation_rate
			row.stock_value_difference = flt(row.qty) * flt(valuation_rate)

			if save:
				row.db_set(
					{"incoming_rate": row.incoming_rate, "stock_value_difference": row.stock_value_difference}
				)

	def set_incoming_rate_for_outward_transaction(self, row=None, save=False, allow_negative_stock=False):
		from erpnext.stock.utils import get_valuation_method, is_serial_no_wise_valuation_disabled

		if is_serial_no_wise_valuation_disabled(self.item_code):
			return

		sle = self.get_sle_for_outward_transaction()

		if self.has_serial_no:
			sn_obj = SerialNoValuation(
				sle=sle,
				item_code=self.item_code,
				warehouse=self.warehouse,
			)

		else:
			sn_obj = BatchNoValuation(
				sle=sle,
				item_code=self.item_code,
				warehouse=self.warehouse,
			)

		stock_queue = []
		if hasattr(sn_obj, "stock_queue") and sn_obj.stock_queue:
			stock_queue = parse_json(sn_obj.stock_queue)

		val_method = get_valuation_method(self.item_code, self.company)

		changed_entries = []
		for d in self.entries:
			available_qty = 0

			if self.has_serial_no:
				d.incoming_rate = abs(sn_obj.serial_no_incoming_rate.get(d.serial_no, 0.0))
			else:
				actual_qty = d.qty
				if (
					stock_queue
					and val_method in ("FIFO", "LIFO")
					and d.batch_no in sn_obj.non_batchwise_valuation_batches
				):
					if actual_qty < 0:
						queue_class = LIFOValuation if val_method == "LIFO" else FIFOValuation
						stock_queue = queue_class(stock_queue)
						_prev_qty, prev_stock_value = stock_queue.get_total_stock_and_value()

						stock_queue.remove_stock(qty=abs(actual_qty))
						_qty, stock_value = stock_queue.get_total_stock_and_value()

						stock_value_difference = stock_value - prev_stock_value
						d.incoming_rate = abs(flt(stock_value_difference) / abs(flt(actual_qty)))
						stock_queue = stock_queue.state
					else:
						d.incoming_rate = abs(flt(sn_obj.batch_avg_rate.get(d.batch_no)))
						stock_queue.append([d.qty, d.incoming_rate])
					d.stock_queue = json.dumps(stock_queue)
				else:
					d.incoming_rate = abs(flt(sn_obj.batch_avg_rate.get(d.batch_no)))

				precision = d.precision("qty")
				available_qty = flt(sn_obj.available_qty.get(d.batch_no), precision)
				if self.docstatus == 1:
					available_qty += flt(d.qty, precision)

				if not allow_negative_stock:
					self.validate_negative_batch(d.batch_no, available_qty)

			d.stock_value_difference = flt(d.qty) * flt(d.incoming_rate)

			if save:
				changed_entries.append(d)

		save_entry_rates(changed_entries)

	def validate_negative_batch(self, batch_no, available_qty):
		if available_qty < 0 and not self.is_stock_reco_for_valuation_adjustment(available_qty):
			msg = f"""Batch No {bold(batch_no)} of an Item {bold(self.item_code)}
				has negative stock
				of quantity {bold(available_qty)} in the
				warehouse {self.warehouse}"""

			frappe.throw(_(msg), BatchNegativeStockError)

	def is_stock_reco_for_valuation_adjustment(self, available_qty):
		if (
			self.voucher_type == "Stock Reconciliation"
			and self.type_of_transaction == "Outward"
			and self.voucher_detail_no
			and (
				abs(frappe.db.get_value("Stock Reconciliation Item", self.voucher_detail_no, "qty"))
				== abs(available_qty)
			)
		):
			return True

		return False

	def get_sle_for_outward_transaction(self):
		sle = frappe._dict(
			{
				"posting_datetime": self.posting_datetime,
				"item_code": self.item_code,
				"warehouse": self.warehouse,
				"serial_and_batch_bundle": self.name,
				"company": self.company,
				"serial_nos": [row.serial_no for row in self.entries if row.serial_no],
				"batch_nos": {row.batch_no: row for row in self.entries if row.batch_no},
				"voucher_type": self.voucher_type,
				"voucher_detail_no": self.voucher_detail_no,
				"creation": self.creation,
			}
		)

		if self.docstatus == 1:
			sle["voucher_no"] = self.voucher_no

		if not sle.actual_qty:
			self.calculate_total_qty()
			sle.actual_qty = self.total_qty

		return sle

	def get_return_against(self, parent=None):
		return_against = None

		if parent and parent.get("is_return") and parent.get("return_against"):
			return parent.get("return_against")

		if (
			self.voucher_type
			in [
				"Delivery Note",
				"Sales Invoice",
				"Purchase Invoice",
				"Purchase Receipt",
				"POS Invoice",
				"Subcontracting Receipt",
			]
			and self.voucher_type
			and self.voucher_no
		):
			voucher_details = frappe.db.get_value(
				self.voucher_type, self.voucher_no, ["is_return", "return_against"], as_dict=True
			)
			if voucher_details and voucher_details.get("is_return") and voucher_details.get("return_against"):
				return voucher_details.get("return_against")

		return return_against

	def set_incoming_rate_for_inward_transaction(self, row=None, save=False, prev_sle=None):
		from erpnext.stock.utils import get_valuation_method

		valuation_method = get_valuation_method(self.item_code, self.company)

		valuation_field = "valuation_rate"
		if self.voucher_type in ["Sales Invoice", "Delivery Note", "Quotation"]:
			valuation_field = "incoming_rate"

		if self.voucher_type == "POS Invoice":
			valuation_field = "rate"

		rate = row.get(valuation_field) if row else 0.0
		child_table = self.child_table

		if self.voucher_type == "Subcontracting Receipt":
			if not self.voucher_detail_no:
				return
			elif frappe.db.exists("Subcontracting Receipt Supplied Item", self.voucher_detail_no):
				valuation_field = "rate"
				child_table = "Subcontracting Receipt Supplied Item"
			else:
				valuation_field = "rate"
				child_table = "Subcontracting Receipt Item"

		if not rate and self.voucher_detail_no and self.voucher_no:
			rate = frappe.db.get_value(child_table, self.voucher_detail_no, valuation_field)

		is_packed_item = False
		if rate is None and child_table in ["Delivery Note Item", "Sales Invoice Item"]:
			rate = frappe.db.get_value(
				"Packed Item",
				{"parent_detail_docname": self.voucher_detail_no, "item_code": self.item_code},
				"incoming_rate",
			)

			if rate is None:
				rate = frappe.db.get_value("Packed Item", self.voucher_detail_no, "incoming_rate")

			if rate is not None:
				is_packed_item = True

		stock_queue = []
		batch_nos = {d.batch_no for d in self.entries if d.batch_no}
		batches = []
		if batch_nos and valuation_method in ("FIFO", "LIFO"):
			batches = frappe.get_all(
				"Batch",
				filters={"name": ("in", list(batch_nos)), "use_batchwise_valuation": 0},
				pluck="name",
			)

		if prev_sle and prev_sle.stock_queue and parse_json(prev_sle.stock_queue):
			if batches and valuation_method in ("FIFO", "LIFO"):
				stock_queue = parse_json(prev_sle.stock_queue)

		# a Subcontracting Receipt books the whole cost on the accepted qty, so its rejected material has none
		values_rejected_material = (
			self.voucher_type != "Subcontracting Receipt"
			and is_rejected_material_valued(self.voucher_type, self.voucher_detail_no)
		)

		if self.is_rejected and is_material_from_in_transit_warehouse(
			self.voucher_type, self.voucher_detail_no
		):
			# Rejected material of a transfer keeps the value it had in transit. A charge spread
			# over the accepted quantity does not belong to it.
			rate = flt(self.get_transit_rate(row)) or rate

		entry_rates = self.get_transfer_rates() or self.get_subcontracting_return_rates()
		precision = frappe.get_precision("Serial and Batch Entry", "incoming_rate")
		changed_entries = []
		for d in self.entries:
			is_queue_valued = valuation_method in ("FIFO", "LIFO") and d.batch_no in batches

			entry_rate = entry_rates.get((d.serial_no, d.batch_no), rate)

			if self.is_rejected and not values_rejected_material:
				entry_rate = 0.0
			elif (
				(flt(d.incoming_rate, precision) == flt(entry_rate, precision))
				and not stock_queue
				and not is_queue_valued
				and d.qty
				and d.stock_value_difference
			):
				continue

			if is_packed_item and d.incoming_rate:
				entry_rate = d.incoming_rate

			d.incoming_rate = flt(entry_rate)
			if d.qty:
				d.stock_value_difference = flt(d.qty) * d.incoming_rate

			if is_queue_valued and d.incoming_rate is not None:
				stock_queue.append([d.qty, d.incoming_rate])
				d.stock_queue = json.dumps(stock_queue)

			if save:
				changed_entries.append(d)

		save_entry_rates(changed_entries)

	def set_serial_and_batch_values(self, parent, row, qty_field=None):
		self.validate_not_linked_to_another_draft(parent, row)

		values_to_set = {"is_cancelled": 0}
		if not self.voucher_no or self.voucher_no != row.parent:
			values_to_set["voucher_no"] = row.parent

		if self.voucher_type != parent.doctype:
			values_to_set["voucher_type"] = parent.doctype

		if not self.voucher_detail_no or self.voucher_detail_no != row.name:
			values_to_set["voucher_detail_no"] = row.name

		if row.get("doctype") == "Packed Item" and row.get("parent_detail_docname"):
			values_to_set["voucher_detail_no"] = row.get("parent_detail_docname")

		if parent.get("posting_date") and parent.get("posting_time"):
			posting_datetime = combine_datetime(parent.posting_date, parent.posting_time)
			if not self.posting_datetime or self.posting_datetime != posting_datetime:
				values_to_set["posting_datetime"] = posting_datetime

		if parent.doctype in [
			"Delivery Note",
			"Purchase Receipt",
			"Purchase Invoice",
			"Sales Invoice",
		] and parent.get("is_return"):
			return_ref_field = frappe.scrub(parent.doctype) + "_item"
			if parent.doctype == "Delivery Note":
				return_ref_field = "dn_detail"

			if row.get(return_ref_field):
				values_to_set["returned_against"] = row.get(return_ref_field)

		self.db_set(values_to_set)
		values_to_set.pop("returned_against", None)
		frappe.db.set_value(
			"Serial and Batch Entry", {"parent": self.name}, values_to_set, update_modified=False
		)

		self.calculate_total_qty(save=True)

		# If user has changed the rate in the child table
		if self.docstatus == 0 and self.type_of_transaction == "Inward":
			self.set_incoming_rate(parent=parent, row=row, save=True)

		if self.docstatus == 0 and parent.get("is_return") and parent.is_new():
			self.reset_qty(row, qty_field=qty_field)

		self.calculate_qty_and_amount(save=True)
		self.validate_quantity(row, qty_field=qty_field)

	def validate_not_linked_to_another_draft(self, parent, row):
		"""A draft voucher can't take over the bundle of another draft voucher."""
		if not (self.voucher_type and self.voucher_no):
			return

		if self.voucher_type == parent.doctype and self.voucher_no == row.parent:
			return

		if frappe.db.get_value(self.voucher_type, self.voucher_no, "docstatus") != 0:
			return

		frappe.throw(
			_(
				"Row #{0}: Serial and Batch Bundle {1} belongs to {2} {3}. Select or create another bundle."
			).format(
				row.idx,
				bold(self.name),
				self.voucher_type,
				get_link_to_form(self.voucher_type, self.voucher_no),
			)
		)

	def validate_voucher_no(self):
		if not (self.voucher_type and self.voucher_no):
			return

		if (
			self.docstatus == 1
			and self.voucher_no
			and not frappe.db.exists(self.voucher_type, self.voucher_no)
		):
			self.throw_error_message(
				_("The {0} # {1} does not exist").format(self.voucher_type, self.voucher_no)
			)

		if self.flags.ignore_voucher_validation:
			return

		if (
			self.docstatus == 1
			and frappe.get_cached_value(self.voucher_type, self.voucher_no, "docstatus") != 1
		):
			self.throw_error_message(
				_("The {0} # {1} should be submitted first.").format(self.voucher_type, self.voucher_no)
			)

	def get_future_reconciliation_entries(self, future_entries):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		bundles = (
			frappe.qb.from_(sle)
			.select(sle.serial_and_batch_bundle)
			.where(
				(sle.item_code == self.item_code)
				& (sle.warehouse == self.warehouse)
				& (sle.posting_datetime > self.posting_datetime)
				& (sle.voucher_type == "Stock Reconciliation")
				& (sle.is_cancelled == 0)
				& (sle.serial_and_batch_bundle.isnotnull())
			)
			.run(pluck=True)
		)
		if not bundles:
			return []

		child = frappe.qb.DocType("Serial and Batch Entry")
		return future_entries.where(
			(child.parent.isin(bundles))
			& (child.warehouse == self.warehouse)
			& (child.voucher_type == "Stock Reconciliation")
		).run(as_dict=True)

	def check_future_entries_exists(self, is_cancelled=False):
		from erpnext.stock.valuation_adjustment import is_adjustment_voucher

		if self.flags and self.flags.via_landed_cost_voucher:
			return

		# an Adjustment Entry counts out and back in the same serial and batch nos, so what moves
		# them later is untouched by it, and backdated entries before it are blocked
		if is_adjustment_voucher(self.voucher_type, self.voucher_no):
			return

		serial_nos = []
		batches = []

		if self.voucher_type == "Stock Reconciliation":
			serial_nos, batches = self.get_serial_nos_for_validate(is_cancelled=is_cancelled)
		else:
			batches = [d.batch_no for d in self.entries if d.batch_no]

		if (
			self.voucher_type != "Stock Reconciliation"
			and not self.flags.ignore_validate_serial_batch
			and self.has_serial_no
		):
			serial_nos = [d.serial_no for d in self.entries if d.serial_no]

		if self.has_batch_no and not self.has_serial_no and not batches:
			return

		child = frappe.qb.DocType("Serial and Batch Entry")

		timestamp_condition = child.posting_datetime > self.posting_datetime

		future_entries = (
			frappe.qb.from_(child)
			.select(
				child.serial_no,
				child.batch_no,
				child.voucher_type,
				child.voucher_no,
			)
			.distinct()
			.where(
				(child.parent != self.name)
				& (child.item_code == self.item_code)
				& (child.docstatus == 1)
				& (child.is_cancelled == 0)
				& (child.type_of_transaction.isin(["Inward", "Outward"]))
			)
			.where(timestamp_condition)
		)

		if self.has_batch_no and not self.has_serial_no:
			future_entries = future_entries.where(child.voucher_type == "Stock Reconciliation")

		if serial_nos:
			future_reconciliation_entries = self.get_future_reconciliation_entries(future_entries)
			future_entries = future_entries.where(child.serial_no.isin(serial_nos)).run(as_dict=True)
			future_entries.extend(future_reconciliation_entries)
		elif self.has_serial_no:
			future_entries = self.get_future_reconciliation_entries(future_entries)
		elif batches:
			future_entries = future_entries.where(
				(child.batch_no.isin(batches)) & (child.warehouse == self.warehouse)
			).run(as_dict=True)
		else:
			future_entries = future_entries.run(as_dict=True)

		if future_entries:
			if self.has_serial_no:
				title = _("Serial No Exists In Future Transaction(s)")
			else:
				title = _("Batches Exists In Future Transaction(s)")

			frappe.throw(
				self.get_future_entries_message(future_entries, is_cancelled),
				title=title,
				exc=SerialNoExistsInFutureTransactionError,
			)

	def get_future_entries_message(self, future_entries, is_cancelled=False):
		label = _("Serial Nos") if self.has_serial_no else _("Batches")
		if all(d.voucher_type == "Stock Reconciliation" for d in future_entries):
			msg = _(
				"Since the stock reconciliation exists for future dates, cancel it first. For Serial/Batch, if you want to make a backdated transaction, avoid using stock reconciliation. For more details about the transaction, please refer to the list below."
			)
		elif is_cancelled:
			msg = _(
				"You cannot cancel this transaction because the {0} below are used in later transactions. Cancel those transactions first."
			).format(label)
		else:
			msg = _(
				"You cannot post this backdated transaction because the {0} below are used in later transactions. Cancel those transactions first, or post this transaction after them."
			).format(label)

		msg += "<br><br><ul>"
		for d in future_entries:
			number = d.serial_no if self.has_serial_no else d.batch_no
			link = get_link_to_form(d.voucher_type, d.voucher_no)
			msg += "<li>" + _("{0} in {1}").format(number, link) + "</li>"

		return msg + "</ul>"

	def get_serial_nos_for_validate(self, is_cancelled=False):
		serial_nos = [d.serial_no for d in self.entries if d.serial_no]
		batches = [d.batch_no for d in self.entries if d.batch_no]

		skip_serial_nos, skip_batches = self.get_skip_serial_nos_for_stock_reconciliation(
			is_cancelled=is_cancelled
		)

		serial_nos = list(set(sorted(serial_nos)) - set(sorted(skip_serial_nos)))
		batch_nos = list(set(sorted(batches)) - set(sorted(skip_batches)))

		return serial_nos, batch_nos

	def get_skip_serial_nos_for_stock_reconciliation(self, is_cancelled=False):
		data = get_stock_reco_details(self.voucher_detail_no)

		if not data:
			return [], []

		current_serial_nos = set()
		serial_nos = set()
		current_batches = set()
		batches = set()

		if data.current_serial_no:
			current_serial_nos = set(parse_serial_nos(data.current_serial_no))
			serial_nos = set(parse_serial_nos(data.serial_no)) if data.serial_no else set([])
			return list(serial_nos.intersection(current_serial_nos)), []

		elif data.batch_no and data.current_qty == data.qty:
			if self.has_serial_no and data.current_serial_and_batch_bundle and data.serial_and_batch_bundle:
				current_serial_nos = set(get_serial_nos_from_bundle(data.current_serial_and_batch_bundle))
				serial_nos = set(get_serial_nos_from_bundle(data.serial_and_batch_bundle))

			return list(serial_nos.intersection(current_serial_nos)), [data.batch_no]

		elif data.current_serial_and_batch_bundle:
			if self.has_serial_no:
				current_serial_nos = set(get_serial_nos_from_bundle(data.current_serial_and_batch_bundle))
			else:
				current_batches = set(get_batches_from_bundle(data.current_serial_and_batch_bundle))

			if self.has_serial_no and data.serial_and_batch_bundle:
				serial_nos = set(get_serial_nos_from_bundle(data.serial_and_batch_bundle))

			if is_cancelled:
				return list(serial_nos.intersection(current_serial_nos)), list(current_batches)

			if not self.has_serial_no and self.has_batch_no and data.serial_and_batch_bundle:
				batches = set(get_batches_from_bundle(data.serial_and_batch_bundle))

			return list(serial_nos.intersection(current_serial_nos)), list(
				batches.intersection(current_batches)
			)

		return [], []

	def reset_qty(self, row, qty_field=None):
		qty_field = self.get_qty_field(row, qty_field=qty_field)
		qty = abs(flt(self.get_row_qty(row, qty_field), self.precision("total_qty")))

		idx = None
		while qty > 0:
			for d in self.entries:
				row_qty = abs(flt(d.qty, d.precision("qty")))
				if row_qty >= qty:
					d.db_set("qty", qty if self.type_of_transaction == "Inward" else qty * -1)
					qty = 0
					idx = d.idx
					break
				else:
					qty = flt(qty - row_qty, d.precision("qty"))
					idx = d.idx

		if idx and len(self.entries) > idx:
			remove_rows = []
			for d in self.entries:
				if d.idx > idx:
					remove_rows.append(d)

			for d in remove_rows:
				self.entries.remove(d)

			self.flags.ignore_links = True
			self.save()

	def get_row_qty(self, row, qty_field) -> float:
		"""What the row holds in the units a package counts in."""
		if qty_field == "qty" and row.get("stock_qty"):
			return flt(row.get("stock_qty"))

		if qty_field == "rejected_qty":
			return flt(row.get(qty_field)) * flt(row.get("conversion_factor") or 1)

		return flt(row.get(qty_field))

	def validate_quantity(self, row, qty_field=None):
		qty_field = self.get_qty_field(row, qty_field=qty_field)
		qty = self.get_row_qty(row, qty_field)

		precision = row.precision(qty_field)
		if abs(abs(flt(self.total_qty, precision)) - abs(flt(qty, precision))) > 0.01:
			total_qty = frappe.format_value(abs(flt(self.total_qty)), "Float", row)
			set_qty = frappe.format_value(abs(flt(qty)), "Float", row)
			self.throw_error_message(
				_(
					"Total quantity {0} in the Serial and Batch Bundle {1} does not match with the quantity {2} for the Item {3} in the {4} # {5}"
				).format(
					total_qty,
					bold(self.name),
					set_qty,
					bold(self.item_code),
					self.voucher_type,
					self.voucher_no,
				)
			)

	def get_transfer_rates(self) -> dict:
		"""Rate of each serial/batch where the same transfer row took it out, plus the row's added cost."""
		from erpnext.stock.utils import is_serial_no_wise_valuation_disabled

		if not self.voucher_detail_no or is_serial_no_wise_valuation_disabled(self.item_code):
			return {}

		outward_bundles = frappe.get_all(
			"Serial and Batch Bundle",
			filters={
				"voucher_type": self.voucher_type,
				"voucher_detail_no": self.voucher_detail_no,
				"item_code": self.item_code,
				"type_of_transaction": "Outward",
				"is_cancelled": 0,
			},
			fields=["name", "docstatus"],
		)
		if not outward_bundles:
			return {}

		# the row may have left an unused draft behind, so drafts count only until one is submitted
		submitted_bundles = [d.name for d in outward_bundles if d.docstatus == 1]
		outward_bundles = submitted_bundles or [d.name for d in outward_bundles]

		added_cost_per_unit = self.get_transfer_added_cost_per_unit()
		if added_cost_per_unit is None:
			return {}

		return {
			(d.serial_no, d.batch_no): flt(d.incoming_rate) + added_cost_per_unit
			for d in frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": ("in", outward_bundles)},
				fields=["serial_no", "batch_no", "incoming_rate"],
			)
		}

	def get_transfer_added_cost_per_unit(self) -> float | None:
		"""Cost a transfer row adds to each stock unit it moves, None when the row is no transfer."""
		if self.voucher_type == "Stock Entry":
			source_warehouse, additional_cost, transfer_qty = frappe.db.get_value(
				"Stock Entry Detail",
				self.voucher_detail_no,
				["s_warehouse", "additional_cost", "transfer_qty"],
			)
			if not source_warehouse:
				return None

			return flt(additional_cost) / flt(transfer_qty)

		if self.voucher_type in ("Delivery Note", "Sales Invoice"):
			target_warehouse = frappe.db.get_value(
				self.child_table, self.voucher_detail_no, "target_warehouse"
			)
			return 0.0 if target_warehouse else None

		if self.voucher_type not in ("Purchase Receipt", "Purchase Invoice"):
			return None

		row = frappe.db.get_value(
			self.child_table,
			self.voucher_detail_no,
			["from_warehouse", "landed_cost_voucher_amount", "stock_qty"],
			as_dict=True,
		)
		if not (row and row.from_warehouse):
			return None

		# the landed cost belongs to the accepted stock only
		if self.is_rejected or not flt(row.stock_qty):
			return 0.0

		return flt(row.landed_cost_voucher_amount) / flt(row.stock_qty)

	def get_subcontracting_return_rates(self) -> dict:
		"""Rate the returned Subcontracting Receipt consumed each serial/batch of a supplied item at."""
		from erpnext.stock.utils import get_valuation_method

		if self.voucher_type != "Subcontracting Receipt" or not self.voucher_detail_no:
			return {}

		row = frappe.db.get_value(
			"Subcontracting Receipt Supplied Item",
			self.voucher_detail_no,
			["parent", "reference_name", "rm_item_code"],
			as_dict=True,
		)
		if not row:
			return {}

		receipt = frappe.get_doc("Subcontracting Receipt", row.parent)
		# rejected returns and Standard Cost items keep the row rate
		if (
			not receipt.is_return
			or row.reference_name in receipt.get_rejected_return_rows()
			or get_valuation_method(self.item_code, self.company) == "Standard Cost"
		):
			return {}

		receipt_item = receipt.get("items", {"name": row.reference_name})[0].subcontracting_receipt_item
		consumed = receipt.get_consumed_serial_batches().get((receipt_item, row.rm_item_code), {})
		return {key: identity.rate for key, identity in consumed.items()}

	def get_transit_rate(self, row) -> float:
		"""What one stock unit of the material was worth on its way into the in-transit warehouse."""
		if not (row and row.get("sales_incoming_rate")):
			if not (self.voucher_detail_no and self.voucher_no):
				return 0.0

			row = (
				frappe.db.get_value(
					self.child_table,
					self.voucher_detail_no,
					["sales_incoming_rate", "conversion_factor"],
					as_dict=True,
				)
				or {}
			)

		# sales_incoming_rate is per purchase UOM, but the entries of the bundle hold stock UOM qty
		return flt(row.get("sales_incoming_rate")) / (flt(row.get("conversion_factor")) or 1.0)

	def get_qty_field(self, row, qty_field=None) -> str:
		if not qty_field:
			qty_field = "qty"

		if row.get("doctype") == "Subcontracting Receipt Supplied Item":
			qty_field = "consumed_qty"
		elif row.get("doctype") == "Stock Entry Detail":
			qty_field = "transfer_qty"
		elif row.get("doctype") in ["Sales Invoice Item", "Purchase Invoice Item"] and qty_field == "qty":
			qty_field = "stock_qty"

		return qty_field

	def set_is_outward(self):
		for row in self.entries:
			if self.type_of_transaction == "Outward" and row.qty > 0:
				row.qty *= -1
			elif self.type_of_transaction == "Inward" and row.qty < 0:
				row.qty *= -1

			row.is_outward = 1 if self.type_of_transaction == "Outward" else 0

	@frappe.whitelist()
	def set_warehouse(self):
		for row in self.entries:
			if row.warehouse != self.warehouse:
				row.warehouse = self.warehouse

	def calculate_qty_and_amount(self, save=False):
		self.total_amount = 0.0
		self.total_qty = 0.0
		self.avg_rate = 0.0

		for row in self.entries:
			rate = flt(row.incoming_rate)
			row.stock_value_difference = flt(row.qty) * rate
			self.total_amount += flt(row.qty) * rate
			self.total_qty += flt(row.qty)

		if self.total_qty:
			self.avg_rate = flt(self.total_amount) / flt(self.total_qty)

		if save:
			frappe.db.set_value(
				self.doctype,
				self.name,
				{
					"total_qty": self.total_qty,
					"avg_rate": self.avg_rate,
					"total_amount": self.total_amount,
				},
				update_modified=False,
			)

	def calculate_outgoing_rate(self):
		if not (self.has_serial_no and self.entries):
			return

		if not (self.voucher_type and self.voucher_no):
			return False

		if self.voucher_type in ["Purchase Receipt", "Purchase Invoice"]:
			return frappe.get_cached_value(self.voucher_type, self.voucher_no, "is_return")
		elif self.voucher_type in ["Sales Invoice", "Delivery Note"]:
			return not frappe.get_cached_value(self.voucher_type, self.voucher_no, "is_return")
		elif self.voucher_type == "Stock Entry":
			return frappe.get_cached_value(self.voucher_type, self.voucher_no, "purpose") in [
				"Material Receipt"
			]

	def validate_serial_and_batch_no(self):
		if self.item_code and not self.has_serial_no and not self.has_batch_no:
			msg = f"The Item {self.item_code} does not have Serial No or Batch No"
			frappe.throw(_(msg))

		serial_nos = []
		batch_nos = set()

		serial_batches = {}
		for row in self.entries:
			if not row.qty and row.batch_no and not row.serial_no:
				if self.voucher_type == "Stock Reconciliation" and self.type_of_transaction == "Inward":
					continue

				frappe.throw(
					_("At row {0}: Qty is mandatory for the batch {1}").format(
						bold(row.idx), bold(row.batch_no)
					)
				)

			if self.has_serial_no and not row.serial_no:
				frappe.throw(
					_("At row {0}: Serial No is mandatory for Item {1}").format(
						bold(row.idx), bold(self.item_code)
					),
					title=_("Serial No is mandatory"),
				)

			if self.has_batch_no and not row.batch_no:
				frappe.throw(
					_("At row {0}: Batch No is mandatory for Item {1}").format(
						bold(row.idx), bold(self.item_code)
					),
					title=_("Batch No is mandatory"),
				)

			if row.serial_no:
				serial_nos.append(row.serial_no)

			if row.batch_no:
				batch_nos.add(row.batch_no)

			if row.serial_no and row.batch_no and self.type_of_transaction == "Outward":
				serial_batches.setdefault(row.serial_no, row.batch_no)

		if serial_nos:
			self.validate_incorrect_serial_nos(serial_nos)

		if batch_nos:
			self.validate_incorrect_batch_nos(list(batch_nos))

		if serial_batches:
			self.validate_serial_batch_no(serial_batches)

	def validate_serial_batch_no(self, serial_batches):
		correct_batches = frappe._dict(
			frappe.get_all(
				"Serial No",
				filters={"name": ("in", list(serial_batches.keys()))},
				fields=["name", "batch_no"],
				as_list=True,
			)
		)

		for serial_no, batch_no in serial_batches.items():
			if correct_batches.get(serial_no) and correct_batches.get(serial_no) != batch_no:
				self.throw_error_message(
					_("Serial No {0} does not belong to Batch No {1}").format(bold(serial_no), bold(batch_no))
				)

	def validate_incorrect_serial_nos(self, serial_nos):
		incorrect_serial_nos = frappe.get_all(
			"Serial No",
			filters={"name": ("in", serial_nos), "item_code": ("!=", self.item_code)},
			fields=["name"],
		)

		if incorrect_serial_nos:
			incorrect_serial_nos = ", ".join([d.name for d in incorrect_serial_nos])
			self.throw_error_message(
				_("Serial Nos {0} does not belong to Item {1}").format(
					bold(incorrect_serial_nos), bold(self.item_code)
				)
			)

	def validate_incorrect_batch_nos(self, batch_nos):
		incorrect_batch_nos = frappe.get_all(
			"Batch", filters={"name": ("in", batch_nos), "item": ("!=", self.item_code)}, fields=["name"]
		)

		if incorrect_batch_nos:
			incorrect_batch_nos = ", ".join([d.name for d in incorrect_batch_nos])
			self.throw_error_message(
				_("Batch Nos {0} does not belong to Item {1}").format(
					bold(incorrect_batch_nos), bold(self.item_code)
				)
			)

	def validate_serial_and_batch_no_for_returned(self):
		if not self.returned_against:
			return

		if self.voucher_type not in [
			"Purchase Receipt",
			"Purchase Invoice",
			"Sales Invoice",
			"Delivery Note",
		]:
			return

		data = self.get_orignal_document_data()
		if not data:
			return

		serial_nos, batches = [], []
		current_serial_nos = [d.serial_no for d in self.entries if d.serial_no]
		current_batches = [d.batch_no for d in self.entries if d.batch_no]

		for d in data:
			if self.has_serial_no:
				if d.serial_and_batch_bundle:
					serial_nos = get_serial_nos_from_bundle(d.serial_and_batch_bundle)
				else:
					serial_nos = parse_serial_nos(d.serial_no)

			elif self.has_batch_no:
				if d.serial_and_batch_bundle:
					batches = get_batches_from_bundle(d.serial_and_batch_bundle)
				else:
					batches = frappe._dict({d.batch_no: d.stock_qty})

				if batches:
					batches = [d for d in batches if batches[d] > 0]

			if serial_nos:
				if not set(current_serial_nos).issubset(set(serial_nos)):
					self.throw_error_message(
						f"Serial Nos {bold(', '.join(serial_nos))} are not part of the original document."
					)

			if batches:
				if not set(current_batches).issubset(set(batches)):
					self.throw_error_message(
						f"Batch Nos {bold(', '.join(batches))} are not part of the original document."
					)

	def validate_returned_batch_qty(self):
		reference_field = {"Delivery Note": "dn_detail", "Sales Invoice": "sales_invoice_item"}.get(
			self.voucher_type
		)
		if (
			self.type_of_transaction != "Inward"
			or not reference_field
			or not self.has_batch_no
			or self.has_serial_no
		):
			return

		child_doctype = self.voucher_type + " Item"
		original_row = frappe.db.get_value(child_doctype, self.voucher_detail_no, reference_field)
		available = original_row and self.get_batch_qty_left_to_return(
			child_doctype, reference_field, original_row
		)
		if not available:
			return

		precision = self.precision("total_qty")
		for row in self.entries:
			remaining = flt(available.get(row.batch_no), precision)
			if row.batch_no and flt(abs(row.qty), precision) > remaining:
				self.throw_error_message(
					_(
						"Row #{0}: Cannot return {1} of Batch {2}, only {3} was delivered and not returned yet."
					).format(
						row.idx,
						abs(row.qty),
						bold(row.batch_no),
						max(remaining, 0),
					)
				)

	def get_batch_qty_left_to_return(self, child_doctype, reference_field, original_row):
		original = frappe.db.get_value(
			child_doctype, original_row, ["serial_and_batch_bundle", "batch_no", "stock_qty"], as_dict=True
		)
		if not original:
			return {}

		# a bundle can hold a batch in more than one entry
		delivered = {
			batch_no: row.qty for batch_no, row in get_batch_nos(original.serial_and_batch_bundle).items()
		} or {original.batch_no: original.stock_qty}
		available = {batch_no: abs(flt(qty)) for batch_no, qty in delivered.items() if batch_no}
		if not available:
			return available

		for batch_no, qty in self.get_returned_batch_qty(child_doctype, reference_field, original_row):
			available[batch_no] = flt(available.get(batch_no)) - flt(qty)
		return available

	def get_returned_batch_qty(self, child_doctype, reference_field, original_row):
		child = frappe.qb.DocType(child_doctype)
		parent = frappe.qb.DocType(self.voucher_type)
		entry = frappe.qb.DocType("Serial and Batch Entry")
		return (
			frappe.qb.from_(entry)
			.join(child)
			.on(entry.parent == child.serial_and_batch_bundle)
			.join(parent)
			.on(child.parent == parent.name)
			.select(entry.batch_no, Sum(Abs(entry.qty)))
			.where(
				(child[reference_field] == original_row)
				& (child.name != self.voucher_detail_no)
				& (entry.docstatus == 1)
				& (parent.docstatus == 1)
				& (parent.is_return == 1)
			)
			.groupby(entry.batch_no)
		).run()

	def get_orignal_document_data(self):
		fields = ["serial_and_batch_bundle", "stock_qty"]
		if self.has_serial_no:
			fields.append("serial_no")

		elif self.has_batch_no:
			fields.append("batch_no")

		child_doc = self.voucher_type + " Item"
		return frappe.get_all(child_doc, fields=fields, filters={"name": self.returned_against})

	def validate_duplicate_serial_and_batch_no(self):
		serial_nos = []
		batch_nos = []

		for row in self.entries:
			if row.serial_no:
				serial_nos.append(row.serial_no)

			if row.batch_no and not row.serial_no:
				batch_nos.append(row.batch_no)

		if serial_nos:
			for key, value in collections.Counter(serial_nos).items():
				if value > 1:
					self.throw_error_message(f"Duplicate Serial No {key} found")

		if batch_nos:
			for key, value in collections.Counter(batch_nos).items():
				if value > 1:
					self.throw_error_message(f"Duplicate Batch No {key} found")

	def update_child_table(self, fieldname, df=None):
		if fieldname == "entries" and BundleEntryUpdate(self).update_changed_entries():
			return

		super().update_child_table(fieldname, df)

	def before_cancel(self):
		self.delink_serial_and_batch_bundle()

	def delink_serial_and_batch_bundle(self):
		sles = frappe.get_all("Stock Ledger Entry", filters={"serial_and_batch_bundle": self.name})

		for sle in sles:
			frappe.db.set_value("Stock Ledger Entry", sle.name, "serial_and_batch_bundle", None)

	@property
	def child_table(self):
		if self.voucher_type == "Job Card":
			return

		parent_child_map = {
			"Asset Capitalization": "Asset Capitalization Stock Item",
			"Asset Repair": "Asset Repair Consumed Item",
			"Quotation": "Packed Item",
			"Stock Entry": "Stock Entry Detail",
		}

		return (
			parent_child_map[self.voucher_type]
			if self.voucher_type in parent_child_map
			else f"{self.voucher_type} Item"
		)

	def delink_refernce_from_voucher(self):
		or_filters = {"serial_and_batch_bundle": self.name}

		fields = ["name", "serial_and_batch_bundle"]
		if self.voucher_type == "Stock Reconciliation":
			fields = ["name", "current_serial_and_batch_bundle", "serial_and_batch_bundle"]
			or_filters["current_serial_and_batch_bundle"] = self.name

		elif self.voucher_type == "Purchase Receipt":
			fields = ["name", "rejected_serial_and_batch_bundle", "serial_and_batch_bundle"]
			or_filters["rejected_serial_and_batch_bundle"] = self.name

		if (
			self.voucher_type == "Subcontracting Receipt"
			and self.voucher_detail_no
			and not frappe.db.exists("Subcontracting Receipt Item", self.voucher_detail_no)
		):
			self.voucher_type = "Subcontracting Receipt Supplied"

		vouchers = frappe.get_all(
			self.child_table,
			fields=fields,
			filters={"docstatus": 0},
			or_filters=or_filters,
		)

		if not vouchers and self.voucher_type == "Delivery Note":
			if frappe.db.exists("Packed Item", self.voucher_detail_no):
				frappe.db.set_value("Packed Item", self.voucher_detail_no, "serial_and_batch_bundle", None)
			else:
				packed_items = frappe.get_all(
					"Packed Item",
					filters={
						"parent_detail_docname": self.voucher_detail_no,
						"serial_and_batch_bundle": self.name,
					},
					pluck="name",
				)

				for packed_item in packed_items:
					frappe.db.set_value("Packed Item", packed_item, "serial_and_batch_bundle", None)

			return

		for voucher in vouchers:
			if voucher.get("current_serial_and_batch_bundle"):
				frappe.db.set_value(self.child_table, voucher.name, "current_serial_and_batch_bundle", None)
			elif voucher.get("rejected_serial_and_batch_bundle"):
				frappe.db.set_value(self.child_table, voucher.name, "rejected_serial_and_batch_bundle", None)

			frappe.db.set_value(self.child_table, voucher.name, "serial_and_batch_bundle", None)

	def delink_reference_from_batch(self):
		batches = frappe.get_all(
			"Batch",
			fields=["name"],
			filters={"reference_name": self.name, "reference_doctype": "Serial and Batch Bundle"},
		)

		for batch in batches:
			frappe.db.set_value("Batch", batch.name, {"reference_name": None, "reference_doctype": None})

	def validate_serial_and_batch_data(self):
		if not self.voucher_no:
			frappe.throw(_("Voucher No is mandatory"))

	def before_submit(self):
		self.validate_submitted_with_its_voucher()
		self.validate_serial_and_batch_data()
		self.validate_serial_and_batch_no_for_returned()
		self.validate_returned_batch_qty()
		self.set_child_details()
		self.set_source_document_no()

	def validate_submitted_with_its_voucher(self):
		if self.flags.ignore_voucher_validation or self.type_of_transaction not in ("Inward", "Outward"):
			return

		if not self.voucher_no or self.voucher_type in (
			"Installation Note",
			"Job Card",
			"Maintenance Schedule",
			"Pick List",
			"POS Invoice",
		):
			return

		if frappe.db.get_value(self.voucher_type, self.voucher_no, "docstatus") != 1:
			return

		if not frappe.db.exists(
			"Stock Ledger Entry",
			{"serial_and_batch_bundle": self.name, "voucher_no": self.voucher_no, "is_cancelled": 0},
		):
			frappe.throw(
				_(
					"Serial and Batch Bundle {0} is not posted by {1} {2}. A bundle is submitted with the transaction it belongs to."
				).format(bold(self.name), self.voucher_type, bold(self.voucher_no))
			)

	def on_submit(self):
		self.validate_docstatus()
		self.validate_serial_nos_inventory()
		self.validate_batch_quantity()

	def validate_docstatus(self):
		for row in self.entries:
			if row.docstatus != 1:
				frappe.throw(
					_("At Row {0}: In Serial and Batch Bundle {1} must have docstatus as 1 and not 0").format(
						bold(row.idx), bold(self.name)
					)
				)

	def set_child_details(self):
		for row in self.entries:
			for field in [
				"warehouse",
				"posting_datetime",
				"voucher_type",
				"voucher_no",
				"voucher_detail_no",
				"type_of_transaction",
				"item_code",
			]:
				if not row.get(field) or row.get(field) != self.get(field):
					row.set(field, self.get(field))

	def set_source_document_no(self):
		if self.flags.ignore_validate_serial_batch:
			return

		if not self.has_serial_no and not self.has_batch_no:
			return

		if self.total_qty <= 0:
			return

		if self.has_serial_no:
			serial_nos = [d.serial_no for d in self.entries if d.serial_no]
			sn_table = frappe.qb.DocType("Serial No")
			(
				frappe.qb.update(sn_table)
				.set(sn_table.reference_doctype, self.voucher_type)
				.set(sn_table.reference_name, self.voucher_no)
				.set(sn_table.posting_date, getdate(self.posting_datetime))
				.where((sn_table.name.isin(serial_nos)) & (sn_table.reference_name.isnull()))
			).run()

		if self.has_batch_no:
			batch_nos = [d.batch_no for d in self.entries if d.batch_no]
			batch_table = frappe.qb.DocType("Batch")
			(
				frappe.qb.update(batch_table)
				.set(batch_table.reference_doctype, self.voucher_type)
				.set(batch_table.reference_name, self.voucher_no)
				.where((batch_table.name.isin(batch_nos)) & (batch_table.reference_name.isnull()))
			).run()

	def validate_serial_and_batch_inventory(self):
		self.check_future_entries_exists(is_cancelled=True)
		self.validate_batch_inventory()

		# removing a backdated inward entry can leave later entries negative
		if self.type_of_transaction == "Inward":
			self.validate_future_batch_quantity()

	def validate_batch_inventory(self):
		if not self.has_batch_no:
			return

		batches = [d.batch_no for d in self.entries if d.batch_no]
		if not batches:
			return

		available_batches = get_auto_batch_nos(
			frappe._dict(
				{
					"item_code": self.item_code,
					"warehouse": self.warehouse,
					"batch_no": batches,
					"consider_negative_batches": True,
				}
			)
		)

		if not available_batches:
			return

		available_batches = get_available_batches_qty(available_batches)
		for batch_no in batches:
			if batch_no in available_batches and available_batches[batch_no] < 0:
				if flt(available_batches.get(batch_no)) < 0:
					self.validate_negative_batch(batch_no, available_batches[batch_no])

				self.throw_error_message(
					_("Batch {0} is not available in the selected warehouse {1}").format(
						bold(batch_no), self.warehouse
					)
				)

	def on_cancel(self):
		self.validate_voucher_no_docstatus()
		self.validate_batch_quantity()
		self.remove_source_document_no()

	def validate_batch_quantity(self):
		if self.type_of_transaction != "Outward" or self.is_checked_by_voucher():
			return

		self.validate_future_batch_quantity()

	def is_checked_by_voucher(self):
		"""A reconciliation, or a stock entry on submit, checks its outward bundles after its inward ones."""
		if self.voucher_type == "Stock Reconciliation":
			return True

		return self.voucher_type == "Stock Entry" and self.docstatus == 1

	def validate_future_batch_quantity(self):
		if not self.has_batch_no:
			return

		batch_wise_available_qty = self.get_batchwise_available_qty()
		precision = frappe.get_precision("Serial and Batch Entry", "qty")

		for d in self.entries:
			available_qty = batch_wise_available_qty.get(d.batch_no, 0)
			if flt(available_qty, precision) < 0:
				self.throw_negative_batch(d.batch_no, available_qty, precision)

	def remove_source_document_no(self):
		if not self.has_serial_no and not self.has_batch_no:
			return

		if self.total_qty <= 0:
			return

		if self.has_serial_no:
			serial_nos = [d.serial_no for d in self.entries if d.serial_no]
			sn_table = frappe.qb.DocType("Serial No")
			(
				frappe.qb.update(sn_table)
				.set(sn_table.reference_doctype, None)
				.set(sn_table.reference_name, None)
				.set(sn_table.posting_date, None)
				.where(
					(sn_table.name.isin(serial_nos))
					& (sn_table.reference_doctype == self.voucher_type)
					& (sn_table.reference_name == self.voucher_no)
					& (sn_table.posting_date == getdate(self.posting_datetime))
				)
			).run()

		if self.has_batch_no:
			batch_nos = [d.batch_no for d in self.entries if d.batch_no]
			batch_table = frappe.qb.DocType("Batch")
			(
				frappe.qb.update(batch_table)
				.set(batch_table.reference_doctype, None)
				.set(batch_table.reference_name, None)
				.where(
					(batch_table.name.isin(batch_nos))
					& (batch_table.reference_doctype == self.voucher_type)
					& (batch_table.reference_name == self.voucher_no)
				)
			).run()

	def throw_negative_batch(self, batch_no, available_qty, precision, posting_datetime=None):
		from erpnext.stock.stock_ledger import NegativeStockError

		if allow_negative_stock_for_batch(batch_no):
			return

		date_msg = ""
		if posting_datetime:
			date_msg = " " + _("as of {0}").format(format_datetime(posting_datetime))

		msg = _(
			"""
			The Batch {0} of an item {1} has negative stock in the warehouse {2}{3}.
			Please add a stock quantity of {4} to proceed with this entry.
			If it is not possible to make an adjustment entry, please enable 'Allow Negative Stock for Batch' in the batch {0} or in the Stock Settings to proceed.
			However, enabling this setting may lead to negative stock in the system.
			So please ensure the stock levels are adjusted as soon as possible to maintain the correct valuation rate."""
		).format(
			bold(batch_no),
			bold(self.item_code),
			bold(self.warehouse),
			date_msg,
			bold(abs(flt(available_qty, precision))),
		)

		frappe.throw(
			msg,
			title=_("Negative Stock Error"),
			exc=NegativeStockError,
		)

	def get_batchwise_available_qty(self):
		posting_datetime = get_datetime(self.posting_datetime) if self.posting_datetime else None
		available_qty = self.get_batchwise_qty_before(posting_datetime)
		batchwise_entries = self.get_available_qty_from_sabb(posting_datetime)
		batchwise_entries.extend(self.get_available_qty_from_stock_ledger(posting_datetime))

		batchwise_entries = sorted(
			batchwise_entries,
			key=lambda x: (get_datetime(x.get("posting_datetime")), get_datetime(x.get("creation"))),
		)

		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		for row in batchwise_entries:
			available_qty[row.batch_no] = available_qty.get(row.batch_no, 0) + flt(row.qty)

			if flt(available_qty[row.batch_no], precision) < 0 and (
				not posting_datetime or get_datetime(row.posting_datetime) >= posting_datetime
			):
				self.throw_negative_batch(
					row.batch_no, available_qty[row.batch_no], precision, row.posting_datetime
				)

		return available_qty

	def get_batchwise_qty_before(self, posting_datetime):
		available_qty = frappe._dict()
		if not posting_datetime:
			return available_qty

		child = frappe.qb.DocType("Serial and Batch Entry")
		sle = frappe.qb.DocType("Stock Ledger Entry")
		queries = [
			self.get_sabb_batch_query(for_update=frappe.db.db_type == "mariadb")
			.select(child.batch_no, Sum(child.qty).as_("qty"))
			.where(child.posting_datetime < posting_datetime)
			.groupby(child.batch_no),
			self.get_stock_ledger_batch_query(for_update=frappe.db.db_type == "mariadb")
			.select(sle.batch_no, Sum(sle.actual_qty).as_("qty"))
			.where(sle.posting_datetime < posting_datetime)
			.groupby(sle.batch_no),
		]

		for query in queries:
			for row in query.run(as_dict=True):
				available_qty[row.batch_no] = available_qty.get(row.batch_no, 0) + flt(row.qty)

		return available_qty

	def get_available_qty_from_stock_ledger(self, posting_datetime=None):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		query = self.get_stock_ledger_batch_query().select(
			sle.batch_no,
			sle.actual_qty.as_("qty"),
			sle.posting_datetime,
			sle.creation,
		)
		if posting_datetime:
			query = query.where(sle.posting_datetime >= posting_datetime)

		return query.run(as_dict=True)

	def get_stock_ledger_batch_query(self, for_update=True):
		batches = self.get_unique_batch_nos()
		sle = frappe.qb.DocType("Stock Ledger Entry")

		query = frappe.qb.from_(sle).where(
			(sle.item_code == self.item_code)
			& (sle.warehouse == self.warehouse)
			& (sle.is_cancelled == 0)
			& (sle.batch_no.isin(batches))
			& (sle.docstatus == 1)
			& (sle.serial_and_batch_bundle.isnull())
			& (sle.batch_no.isnotnull())
		)

		return query.for_update() if for_update else query

	def get_available_qty_from_sabb(self, posting_datetime=None):
		child = frappe.qb.DocType("Serial and Batch Entry")
		query = self.get_sabb_batch_query().select(
			child.batch_no,
			child.qty,
			child.posting_datetime,
			child.creation,
			child.parent,
		)
		if posting_datetime:
			query = query.where(child.posting_datetime >= posting_datetime)

		entries = query.run(as_dict=True)
		self.set_ledger_creation(entries)
		return entries

	def set_ledger_creation(self, entries):
		"""Order bundle rows as the ledger does: a bundle saved in draft predates its ledger entry."""
		if not entries:
			return

		sle = frappe.qb.DocType("Stock Ledger Entry")
		ledger_creation = dict(
			frappe.qb.from_(sle)
			.select(sle.serial_and_batch_bundle, sle.creation)
			.where(
				sle.serial_and_batch_bundle.isin(list({d.parent for d in entries})) & (sle.is_cancelled == 0)
			)
			.for_update()
			.run()
		)
		for d in entries:
			d.creation = ledger_creation.get(d.parent, d.creation)

	def get_sabb_batch_query(self, for_update=True):
		batches = self.get_unique_batch_nos()
		child = frappe.qb.DocType("Serial and Batch Entry")

		query = frappe.qb.from_(child).where(
			(child.item_code == self.item_code)
			& (child.warehouse == self.warehouse)
			& (child.is_cancelled == 0)
			& (child.batch_no.isin(batches))
			& (child.docstatus == 1)
			& (child.type_of_transaction.isin(["Inward", "Outward"]))
			& (child.voucher_type != "Pick List")
		)

		return query.for_update() if for_update else query

	def get_unique_batch_nos(self):
		return list({d.batch_no for d in self.entries if d.batch_no})

	def validate_voucher_no_docstatus(self):
		if self.is_cancelled:
			return

		if self.voucher_type == "POS Invoice":
			return

		child_doctype = self.voucher_type + " Item"
		mapper = {
			"Asset Capitalization": "Asset Capitalization Stock Item",
			"Asset Repair": "Asset Repair Consumed Item",
			"Stock Entry": "Stock Entry Detail",
		}.get(self.voucher_type)

		if mapper:
			child_doctype = mapper

		if self.voucher_type == "Delivery Note" and not frappe.db.exists(
			"Delivery Note Item", self.voucher_detail_no
		):
			child_doctype = "Packed Item"

		elif self.voucher_type == "Sales Invoice" and not frappe.db.exists(
			"Sales Invoice Item", self.voucher_detail_no
		):
			child_doctype = "Packed Item"

		elif self.voucher_type == "Subcontracting Receipt" and not frappe.db.exists(
			"Subcontracting Receipt Item", self.voucher_detail_no
		):
			child_doctype = "Subcontracting Receipt Supplied Item"

		if (
			frappe.db.get_value(self.voucher_type, self.voucher_no, "docstatus") == 1
			and self.voucher_detail_no
			and frappe.db.exists(child_doctype, self.voucher_detail_no)
		):
			msg = f"""The {self.voucher_type} {bold(self.voucher_no)}
				is in submitted state, please cancel it first"""
			frappe.throw(_(msg))

	def on_trash(self):
		self.validate_voucher_no_docstatus()
		self.delink_refernce_from_voucher()
		self.delink_reference_from_batch()

	@frappe.whitelist()
	def add_serial_batch(self, data):
		serial_nos, batch_nos = [], []
		if isinstance(data, str):
			data = parse_json(data)

		if data.get("csv_file"):
			serial_nos, batch_nos = get_serial_batch_from_csv(self.item_code, data.get("csv_file"))
		else:
			serial_nos, batch_nos = get_serial_batch_from_data(self.item_code, data)

		if not serial_nos and not batch_nos:
			return

		if serial_nos:
			self.set("entries", serial_nos)
		elif batch_nos:
			self.set("entries", batch_nos)

	def delete_serial_batch_entries(self):
		SBBE = frappe.qb.DocType("Serial and Batch Entry")

		frappe.qb.from_(SBBE).delete().where(SBBE.parent == self.name).run()

		self.set("entries", [])


@frappe.whitelist()
def download_blank_csv_template(content):
	csv_data = []
	if isinstance(content, str):
		content = parse_json(content)

	csv_data.append(content)
	csv_data.append([])
	csv_data.append([])

	filename = "serial_and_batch_bundle"
	build_csv_response(csv_data, filename)


@frappe.whitelist()
def upload_csv_file(item_code, file_path):
	frappe.has_permission("Item", ptype="select", throw=True)

	serial_nos, batch_nos = [], []
	serial_nos, batch_nos = get_serial_batch_from_csv(item_code, file_path)

	return {
		"serial_nos": serial_nos,
		"batch_nos": batch_nos,
	}


def get_serial_batch_from_csv(item_code, file_path):
	from frappe.utils.csvutils import read_csv_content

	serial_nos = []
	batch_nos = []

	if not file_path:
		return serial_nos, batch_nos

	from frappe.core.doctype.file.utils import find_file_by_url

	# look the file up through find_file_by_url, which returns it only when the caller may download it
	file = find_file_by_url(file_path)
	if not file:
		frappe.msgprint(
			_("File '{0}' not found").format(frappe.bold(file_path)),
			alert=True,
			indicator="red",
			raise_exception=FileNotFoundError,
		)

	if file.file_type != "CSV":
		frappe.msgprint(
			_("{0} is not a CSV file.").format(frappe.bold(file.file_name)),
			alert=True,
			indicator="red",
			raise_exception=frappe.ValidationError,
		)

	csv_data = read_csv_content(file.get_content())
	serial_nos, batch_nos = parse_csv_file_to_get_serial_batch(csv_data)

	if serial_nos:
		make_serial_nos(item_code, serial_nos)

	if batch_nos:
		make_batch_nos(item_code, batch_nos)

	return serial_nos, batch_nos


def parse_csv_file_to_get_serial_batch(reader):
	has_serial_no, has_batch_no = False, False
	serial_nos = []
	batch_nos = []

	for index, row in enumerate(reader):
		if index == 0:
			has_serial_no = row[0] == "Serial No"
			has_batch_no = row[0] == "Batch No"
			if not has_batch_no and len(row) > 1:
				has_batch_no = row[1] == "Batch No"

			continue

		if not row[0]:
			continue

		if has_serial_no or (has_serial_no and has_batch_no):
			_dict = {"serial_no": row[0].strip(), "qty": 1}

			if has_batch_no:
				_dict.update(
					{
						"batch_no": row[1].strip(),
						"qty": row[2],
					}
				)

				batch_nos.append(
					{
						"batch_no": row[1].strip(),
						"qty": row[2],
					}
				)

			serial_nos.append(_dict)
		elif has_batch_no:
			batch_nos.append(
				{
					"batch_no": row[0].strip(),
					"qty": row[1],
				}
			)

	return serial_nos, batch_nos


def get_serial_batch_from_data(item_code, kwargs):
	serial_nos = []
	batch_nos = []
	if kwargs.get("serial_nos"):
		data = parse_serial_nos(kwargs.get("serial_nos"))
		for serial_no in data:
			if not serial_no:
				continue
			serial_nos.append({"serial_no": serial_no, "qty": 1})

		make_serial_nos(item_code, serial_nos)

	if kwargs.get("_has_serial_nos"):
		return serial_nos

	return serial_nos, batch_nos


@frappe.whitelist()
def create_serial_nos(item_code, serial_nos):
	frappe.has_permission("Item", ptype="select", throw=True)

	serial_nos = get_serial_batch_from_data(
		item_code,
		{
			"serial_nos": serial_nos,
			"_has_serial_nos": True,
		},
	)

	return serial_nos


def make_serial_nos(item_code, serial_nos):
	item = frappe.get_cached_value(
		"Item", item_code, ["description", "item_code", "item_name", "warranty_period"], as_dict=1
	)

	serial_nos = [d.get("serial_no").strip() for d in serial_nos if d.get("serial_no")]
	existing_serial_nos = frappe.get_all("Serial No", filters={"name": ("in", serial_nos)})

	existing_serial_nos = [d.get("name") for d in existing_serial_nos if d.get("name")]
	serial_nos = list(set(serial_nos) - set(existing_serial_nos))

	if not serial_nos:
		return

	frappe.has_permission("Serial and Batch Bundle", "create", throw=True)

	serial_nos_details = []
	user = frappe.session.user
	for serial_no in serial_nos:
		serial_nos_details.append(
			(
				serial_no,
				serial_no,
				now(),
				now(),
				user,
				user,
				item.item_code,
				item.item_name,
				item.description,
				item.warranty_period or 0,
				"Inactive",
			)
		)

	fields = [
		"name",
		"serial_no",
		"creation",
		"modified",
		"owner",
		"modified_by",
		"item_code",
		"item_name",
		"description",
		"warranty_period",
		"status",
	]

	frappe.db.bulk_insert("Serial No", fields=fields, values=set(serial_nos_details))

	frappe.msgprint(_("Serial Nos are created successfully"), alert=True)


def make_batch_nos(item_code, batch_nos):
	item = frappe.get_cached_value(
		"Item", item_code, ["description", "item_code", "item_name", "stock_uom"], as_dict=1
	)
	batch_nos = [d.get("batch_no") for d in batch_nos if d.get("batch_no")]

	existing_batches = frappe.get_all("Batch", filters={"name": ("in", batch_nos)})

	existing_batches = [d.get("name") for d in existing_batches if d.get("name")]

	batch_nos = list(set(batch_nos) - set(existing_batches))
	if not batch_nos:
		return

	frappe.has_permission("Serial and Batch Bundle", "create", throw=True)

	batch_nos_details = []
	user = frappe.session.user
	for batch_no in batch_nos:
		if frappe.db.exists("Batch", batch_no):
			continue

		batch_nos_details.append(
			(
				batch_no,
				batch_no,
				now(),
				now(),
				user,
				user,
				item.item_code,
				item.item_name,
				item.description,
				item.stock_uom,
				1,
			)
		)

	fields = [
		"name",
		"batch_id",
		"creation",
		"modified",
		"owner",
		"modified_by",
		"item",
		"item_name",
		"description",
		"stock_uom",
		"use_batchwise_valuation",
	]

	frappe.db.bulk_insert("Batch", fields=fields, values=set(batch_nos_details))

	frappe.msgprint(_("Batch Nos are created successfully"), alert=True)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def item_query(doctype, txt, searchfield, start, page_len, filters, as_dict=False):
	item_filters = {"disabled": 0}
	if txt:
		item_filters["name"] = ("like", f"%{txt}%")

	# get_list, not get_all, so Item permissions apply; `select` is what keeps the roles that work bundles usable
	return frappe.get_list(
		"Item",
		filters=item_filters,
		or_filters={"has_serial_no": 1, "has_batch_no": 1},
		fields=["name", "item_name"],
		as_list=1,
	)


@frappe.whitelist()
def get_serial_batch_ledgers(
	item_code: str | None = None,
	docstatus: str | list | int | None = None,
	voucher_no: str | None = None,
	name: str | list | None = None,
	child_row: str | _dict | dict | None = None,
):
	if isinstance(child_row, dict):
		child_row = _dict(child_row)

	if not frappe.has_permission("Serial and Batch Bundle", "select"):
		_refuse()

	filters = get_filters_for_bundle(
		item_code=item_code, docstatus=docstatus, voucher_no=voucher_no, name=name, child_row=child_row
	)
	parent_filters = []
	for condition in filters:
		if condition[0] == "Serial and Batch Entry" and condition[1] == "parent":
			condition = ["Serial and Batch Bundle", "name", condition[2], condition[3]]
		parent_filters.append(condition)

	permitted = frappe.get_list("Serial and Batch Bundle", filters=parent_filters, pluck="name")
	if not permitted:
		return []

	ledgers = _get_serial_batch_ledgers(name=permitted, child_row=child_row)
	if not get_user_permissions(frappe.session.user):
		return ledgers

	visible = []
	for ledger in ledgers:
		if ledger.batch_no and not _is_within_user_permissions("Batch", ledger.batch_no):
			continue
		if ledger.serial_no and not _is_within_user_permissions("Serial No", ledger.serial_no):
			continue
		visible.append(ledger)

	return visible


def _get_serial_batch_ledgers(item_code=None, docstatus=None, voucher_no=None, name=None, child_row=None):
	filters = get_filters_for_bundle(
		item_code=item_code, docstatus=docstatus, voucher_no=voucher_no, name=name, child_row=child_row
	)

	fields = [
		"`tabSerial and Batch Bundle`.`item_code`",
		"`tabSerial and Batch Entry`.`qty`",
		"`tabSerial and Batch Entry`.`warehouse`",
		"`tabSerial and Batch Entry`.`batch_no`",
		"`tabSerial and Batch Entry`.`serial_no`",
		"`tabSerial and Batch Entry`.`name` as `child_row`",
	]

	if not child_row:
		fields.append("`tabSerial and Batch Bundle`.`name`")

	return frappe.get_all(
		"Serial and Batch Bundle",
		fields=fields,
		filters=filters,
		order_by="`tabSerial and Batch Entry`.`idx`",
	)


def get_filters_for_bundle(item_code=None, docstatus=None, voucher_no=None, name=None, child_row=None):
	filters = [
		["Serial and Batch Bundle", "is_cancelled", "=", 0],
	]

	if child_row and isinstance(child_row, str):
		child_row = parse_json(child_row)

	if not name and child_row:
		bundle = get_reference_serial_and_batch_bundle(child_row)
		if bundle:
			voucher_no = None
			filters.append(["Serial and Batch Bundle", "name", "=", bundle])

	if item_code:
		filters.append(["Serial and Batch Bundle", "item_code", "=", item_code])

	if not docstatus:
		docstatus = [0, 1]

	if isinstance(docstatus, list):
		filters.append(["Serial and Batch Bundle", "docstatus", "in", docstatus])
	else:
		filters.append(["Serial and Batch Bundle", "docstatus", "=", docstatus])

	if voucher_no:
		filters.append(["Serial and Batch Bundle", "voucher_no", "=", voucher_no])

	if name:
		if isinstance(name, list):
			filters.append(["Serial and Batch Entry", "parent", "in", name])
		else:
			filters.append(["Serial and Batch Entry", "parent", "=", name])

	return filters


def get_reference_serial_and_batch_bundle(child_row):
	if flt(child_row.get("rejected_qty" if child_row.get("is_rejected") else "qty")) >= 0:
		return

	doctype = child_row.get("doctype")
	field = {
		"Sales Invoice Item": "sales_invoice_item",
		"Delivery Note Item": "dn_detail",
		"Purchase Receipt Item": "purchase_receipt_item",
		"Purchase Invoice Item": "purchase_invoice_item",
		"POS Invoice Item": "pos_invoice_item",
		"Subcontracting Receipt Item": "subcontracting_receipt_item",
	}.get(doctype)

	if field:
		from_rejected = child_row.get("is_rejected") or child_row.get("return_qty_from_rejected_warehouse")
		bundle_field = "rejected_serial_and_batch_bundle" if from_rejected else "serial_and_batch_bundle"
		return frappe.get_cached_value(doctype, child_row.get(field), bundle_field)


@frappe.whitelist()
def add_serial_batch_ledgers(
	entries: list | str,
	child_row: PurchaseReceiptItem | dict | str,
	doc: Document | dict | str,
	warehouse: str | None = None,
	do_not_save: bool = False,
):
	child_row = parse_json(child_row)

	if isinstance(entries, str):
		entries = parse_json(entries)

	parent_doc = doc
	if parent_doc and isinstance(parent_doc, str):
		parent_doc = parse_json(parent_doc)

	if do_not_save:
		child_row.doctype = cstr(child_row.doctype)
		child_row.name = cstr(child_row.name)
		meta = frappe.get_meta(child_row.doctype)
		if not meta.istable or not meta.has_field("serial_and_batch_bundle"):
			frappe.throw(
				_("{0} does not hold a Serial and Batch Bundle").format(child_row.doctype),
				frappe.PermissionError,
			)
		fields = ["parenttype", "parent", "serial_and_batch_bundle"]
		if meta.has_field("rejected_serial_and_batch_bundle"):
			fields.append("rejected_serial_and_batch_bundle")
		row = frappe._dict()
		if child_row.name:
			row = frappe.db.get_value(child_row.doctype, child_row.name, fields, as_dict=True)
		row = row or frappe._dict()
		require_permission(row.parenttype, row.parent, "write")
		bundle_source = row
	else:
		bundle_source = child_row

	bundle_field = "serial_and_batch_bundle"
	if child_row.get("is_rejected"):
		bundle_field = "rejected_serial_and_batch_bundle"
	bundle = cstr(bundle_source.get(bundle_field))

	if frappe.db.exists("Serial and Batch Bundle", bundle):
		if do_not_save:
			require_permission("Serial and Batch Bundle", bundle, "write")
		elif not frappe.has_permission("Serial and Batch Bundle", "write", doc=bundle):
			_refuse()
		sb_doc = update_serial_batch_no_ledgers(bundle, entries, child_row, parent_doc, warehouse)
	else:
		sb_doc = create_serial_batch_no_ledgers(
			entries, child_row, parent_doc, warehouse, do_not_save=do_not_save
		)

	return sb_doc


def create_serial_batch_no_ledgers(
	entries, child_row, parent_doc, warehouse=None, do_not_save=False
) -> object:
	warehouse = warehouse or (child_row.rejected_warehouse if child_row.is_rejected else child_row.warehouse)

	type_of_transaction = get_type_of_transaction(parent_doc, child_row)
	if parent_doc.get("doctype") == "Stock Entry":
		warehouse = warehouse or child_row.s_warehouse or child_row.t_warehouse

	posting_datetime = combine_datetime(
		parent_doc.get("posting_date") or today(), parent_doc.get("posting_time") or nowtime()
	)

	doc = frappe.get_doc(
		{
			"doctype": "Serial and Batch Bundle",
			"voucher_type": child_row.parenttype,
			"item_code": child_row.item_code,
			"warehouse": warehouse,
			"is_rejected": child_row.is_rejected,
			"type_of_transaction": type_of_transaction,
			"posting_datetime": posting_datetime,
			"company": parent_doc.get("company"),
		}
	)

	batch_no = None

	if (
		not entries[0].get("batch_no")
		and entries[0].get("serial_no")
		and frappe.get_cached_value("Item", child_row.item_code, "has_batch_no")
	):
		batch_no = get_batch(child_row.item_code)

	for row in entries:
		row = frappe._dict(row)
		doc.append(
			"entries",
			{
				"qty": (flt(row.qty) or 1.0) * (1 if type_of_transaction == "Inward" else -1),
				"warehouse": warehouse,
				"batch_no": row.batch_no or batch_no,
				"serial_no": row.serial_no,
			},
		)

	doc.save()

	if do_not_save:
		frappe.db.set_value(child_row.doctype, child_row.name, "serial_and_batch_bundle", doc.name)

	frappe.msgprint(_("Serial and Batch Bundle created"), alert=True)

	return doc


def combine_datetime(date, time=None):
	from erpnext.stock.utils import get_combine_datetime

	return get_combine_datetime(date, time)


def allow_negative_stock_for_batch(batch_no):
	"""Return whether negative stock is allowed for the given batch.

	The batch-level setting takes priority: if `allow_negative_stock_for_batch`
	is enabled on the Batch, negative stock is allowed regardless of Stock Settings.
	Otherwise, fall back to the `allow_negative_stock_for_batch` Stock Setting.
	"""
	if batch_no and frappe.db.get_value("Batch", batch_no, "allow_negative_stock_for_batch"):
		return True

	return bool(frappe.db.get_single_value("Stock Settings", "allow_negative_stock_for_batch"))


def get_batch(item_code):
	from erpnext.stock.doctype.batch.batch import make_batch

	return make_batch(
		frappe._dict(
			{
				"item": item_code,
			}
		)
	)


def get_type_of_transaction(parent_doc, child_row):
	type_of_transaction = child_row.get("type_of_transaction")
	if parent_doc.get("doctype") == "Stock Entry":
		type_of_transaction = "Outward" if child_row.s_warehouse else "Inward"

	if not type_of_transaction:
		type_of_transaction = "Outward"
		if parent_doc.get("doctype") in ["Purchase Receipt", "Purchase Invoice"]:
			type_of_transaction = "Inward"

	if parent_doc.get("doctype") == "Subcontracting Receipt":
		type_of_transaction = "Outward"
		if child_row.get("doctype") == "Subcontracting Receipt Item":
			type_of_transaction = "Inward"
	elif parent_doc.get("doctype") == "Stock Reconciliation":
		type_of_transaction = "Inward"

	if parent_doc.get("is_return") and parent_doc.get("doctype") != "Stock Entry":
		type_of_transaction = "Inward"
		if (
			parent_doc.get("doctype") in ["Purchase Receipt", "Purchase Invoice"]
			or child_row.get("doctype") == "Subcontracting Receipt Item"
		):
			type_of_transaction = "Outward"

	return type_of_transaction


def update_serial_batch_no_ledgers(bundle, entries, child_row, parent_doc, warehouse=None) -> object:
	frappe.has_permission("Serial and Batch Bundle", "write", throw=True)
	doc = frappe.get_doc("Serial and Batch Bundle", bundle)

	if doc.docstatus == 1:
		doc.throw_error_message(
			_("Serial and Batch Bundle {0} is submitted and its entries cannot be modified.").format(
				frappe.bold(bundle)
			)
		)

	doc.voucher_detail_no = child_row.name
	doc.posting_datetime = combine_datetime(
		parent_doc.get("posting_date") or today(), parent_doc.get("posting_time") or nowtime()
	)

	doc.warehouse = warehouse or doc.warehouse
	doc.set("entries", [])

	for d in entries:
		doc.append(
			"entries",
			{
				"qty": (flt(d.get("qty")) or 1.0) * (1 if doc.type_of_transaction == "Inward" else -1),
				"warehouse": warehouse or d.get("warehouse"),
				"batch_no": d.get("batch_no"),
				"serial_no": d.get("serial_no"),
			},
		)

	doc.save(ignore_permissions=True)

	frappe.msgprint(_("Serial and Batch Bundle updated"), alert=True)

	return doc


def get_serial_and_batch_ledger(**kwargs):
	kwargs = frappe._dict(kwargs)

	sle_table = frappe.qb.DocType("Stock Ledger Entry")
	serial_batch_table = frappe.qb.DocType("Serial and Batch Entry")

	query = (
		frappe.qb.from_(sle_table)
		.inner_join(serial_batch_table)
		.on(sle_table.serial_and_batch_bundle == serial_batch_table.parent)
		.select(
			serial_batch_table.serial_no,
			serial_batch_table.warehouse,
			serial_batch_table.batch_no,
			serial_batch_table.qty,
			serial_batch_table.incoming_rate,
			serial_batch_table.voucher_detail_no,
		)
		.where(
			(sle_table.item_code == kwargs.item_code)
			& (sle_table.warehouse == kwargs.warehouse)
			& (serial_batch_table.is_outward == 0)
		)
	)

	if kwargs.serial_nos:
		query = query.where(serial_batch_table.serial_no.isin(kwargs.serial_nos))

	if kwargs.batch_nos:
		query = query.where(serial_batch_table.batch_no.isin(kwargs.batch_nos))

	if kwargs.fetch_incoming_rate:
		query = query.where(sle_table.actual_qty > 0)

	return query.run(as_dict=True)


@frappe.whitelist()
def get_auto_data(**kwargs):
	kwargs = frappe._dict(kwargs)
	frappe.has_permission("Item", "select", doc=kwargs.item_code, throw=True)
	if kwargs.warehouse:
		require_permission("Warehouse", kwargs.warehouse, "select")

	warehouses = frappe.get_list("Warehouse", pluck="name", limit=0)
	if len(warehouses) == frappe.db.count("Warehouse"):
		return get_auto_data_rows(kwargs)

	return get_auto_data_rows_in_warehouses(kwargs, set(warehouses))


def get_auto_data_rows(kwargs):
	if cint(kwargs.has_serial_no):
		return get_serial_nos_from_sre(kwargs) if kwargs.scio_detail else get_available_serial_nos(kwargs)
	elif cint(kwargs.has_batch_no):
		return get_batch_nos_from_sre(kwargs) if kwargs.scio_detail else get_auto_batch_nos(kwargs)


def get_auto_data_rows_in_warehouses(kwargs, warehouses):
	if not warehouses:
		return []

	if cint(kwargs.has_serial_no) and not kwargs.scio_detail:
		kwargs.warehouse = kwargs.warehouse or list(warehouses)
		return [row for row in get_available_serial_nos(kwargs) if row.warehouse in warehouses]

	qty = flt(kwargs.qty)
	kwargs.qty = 0
	rows = [row for row in get_auto_data_rows(kwargs) or [] if row.warehouse in warehouses]
	if not qty:
		return rows

	if cint(kwargs.has_serial_no):
		return rows[: cint(qty)]

	return get_qty_based_available_batches(rows, qty)


def get_available_batches_qty(available_batches):
	available_batches_qty = defaultdict(float)
	for batch in available_batches:
		available_batches_qty[batch.batch_no] += batch.qty

	return available_batches_qty


def get_available_serial_nos(kwargs):
	fields = ["name as serial_no", "warehouse"]
	if kwargs.has_batch_no:
		fields.append("batch_no")

	order_by = "creation"
	if kwargs.based_on == "LIFO":
		order_by = "creation"
	elif kwargs.based_on == "Expiry":
		order_by = "amc_expiry_date"

	if not kwargs.get("posting_datetime") and kwargs.get("posting_date"):
		kwargs["posting_datetime"] = combine_datetime(kwargs.get("posting_date"), kwargs.get("posting_time"))

	filters = {"item_code": kwargs.item_code}

	# ignore_warehouse is used for backdated stock transactions
	# There might be chances that the serial no not exists in the warehouse during backdated stock transactions
	if not kwargs.get("ignore_warehouse"):
		filters["warehouse"] = ("is", "set")
		if isinstance(kwargs.warehouse, list):
			filters["warehouse"] = ("in", kwargs.warehouse)
		elif kwargs.warehouse:
			filters["warehouse"] = kwargs.warehouse

	reserved_entries = [] if kwargs.get("ignore_reserved_stock") else get_reserved_serial_nos_for_sre(kwargs)

	ignore_serial_nos = []
	if reserved_entries:
		if kwargs.get("sabb_voucher_type") in ("Delivery Note", "Sales Invoice") and kwargs.get(
			"sales_order_item"
		):
			reserved_voucher_details = [kwargs.get("sales_order_item")]
		else:
			reserved_voucher_details = get_reserved_voucher_details(kwargs)

		# Check if serial nos are reserved for the current voucher then fetch those serial nos first
		if reserved_serial_nos := get_reserved_serial_nos_for_voucher(
			kwargs, reserved_entries, reserved_voucher_details
		):
			picked = get_reserved_serial_nos_in_stock(filters, fields, order_by, kwargs, reserved_serial_nos)
			pending_qty = cint(kwargs.qty) - len(picked)
			if pending_qty <= 0:
				return picked

			# the rest of the qty comes from unreserved stock
			skip_serial_nos = [*(kwargs.get("ignore_serial_nos") or []), *reserved_serial_nos]
			return picked + get_available_serial_nos(
				frappe._dict(
					kwargs, qty=pending_qty, ignore_serial_nos=skip_serial_nos, pick_reserved_items=False
				)
			)

		# Check if serial nos are reserved for other vouchers then ignore those serial nos
		elif ignore_reserved_serial_nos := get_other_doc_reserved_serials(
			kwargs, reserved_entries, reserved_voucher_details
		):
			ignore_serial_nos.extend(ignore_reserved_serial_nos)

	if not kwargs.get("for_stock_levels"):
		ignore_serial_nos.extend(get_reserved_serial_nos_for_pos(kwargs))

	# To ignore serial nos in the same record for the draft state
	if kwargs.get("ignore_serial_nos"):
		ignore_serial_nos.extend(kwargs.get("ignore_serial_nos"))

	ignore_serial_nos = list(set(ignore_serial_nos))
	if not set_batch_filter(filters, kwargs):
		return []

	if kwargs.get("posting_datetime") and cint(kwargs.qty) and not has_serial_no_filter(kwargs):
		return get_serial_nos_in_stock_on(filters, fields, order_by, kwargs, ignore_serial_nos)

	if kwargs.get("posting_datetime"):
		time_based_serial_nos = get_serial_nos_based_on_posting_date(kwargs, ignore_serial_nos)

		if not time_based_serial_nos:
			return []

		for sn in ignore_serial_nos:
			if sn in time_based_serial_nos:
				time_based_serial_nos.remove(sn)

		filters["name"] = ("in", time_based_serial_nos)
	elif kwargs.get("check_serial_nos") and kwargs.get("serial_nos"):
		ignore = set(ignore_serial_nos)
		serial_nos = [sn for sn in kwargs.get("serial_nos") if sn not in ignore]
		if not serial_nos:
			return []

		filters["name"] = ("in", serial_nos)
	elif ignore_serial_nos:
		filters["name"] = ("not in", ignore_serial_nos)
	elif kwargs.get("serial_nos"):
		filters["name"] = ("in", kwargs.get("serial_nos"))

	return get_serial_nos_based_on_filters(filters, fields, order_by, kwargs)


def has_serial_no_filter(kwargs) -> bool:
	return bool(kwargs.get("serial_nos") or kwargs.get("serial_no"))


def get_serial_nos_in_stock_on(filters, fields, order_by, kwargs, ignore_serial_nos) -> list:
	"""First `qty` serial nos in `order_by` order that were in stock at `posting_datetime`."""
	qty = cint(kwargs.qty)
	ledgers = get_stock_ledgers_for_serial_nos(kwargs)
	if not ledgers:
		return []

	picked, start, page_length = [], 0, max(qty, MIN_PAGE_LENGTH)
	while len(picked) < qty:
		page = get_serial_nos_based_on_filters(
			filters, fields, order_by, frappe._dict(kwargs, qty=page_length), start=start
		)
		if not page:
			break

		page_kwargs = frappe._dict(kwargs, serial_nos=[d.serial_no for d in page], check_serial_nos=True)
		in_stock = set(get_in_stock_serial_nos(ledgers, page_kwargs, ignore_serial_nos))
		picked.extend(d for d in page if d.serial_no in in_stock)
		start += page_length
		page_length *= 2

	return picked[:qty]


def get_reserved_serial_nos_in_stock(filters, fields, order_by, kwargs, reserved_serial_nos) -> list:
	"""Reserved serial nos available in the asked warehouse and batches."""
	ignore = set(kwargs.get("ignore_serial_nos") or [])
	reserved_serial_nos = [sn for sn in reserved_serial_nos if sn not in ignore]
	if not reserved_serial_nos or not set_batch_filter(filters, kwargs):
		return []

	return get_serial_nos_based_on_filters(
		{**filters, "name": ("in", reserved_serial_nos)}, fields, order_by, kwargs
	)


def set_batch_filter(filters, kwargs):
	batches = kwargs.get("batches")
	if not batches:
		return True

	if not kwargs.get("include_expired_batches"):
		batches = get_non_expired_batches(batches, get_expiry_from(kwargs))
		if not batches:
			return False

	filters["batch_no"] = ("in", batches)
	return True


def get_batch_expiry_date_column(serial_no):
	batch = frappe.qb.DocType("Batch")
	return frappe.qb.from_(batch).select(batch.expiry_date).where(batch.name == serial_no.batch_no)


def get_serial_nos_based_on_filters(filters, fields, order_by, kwargs, start=0):
	doctype = frappe.qb.DocType("Serial No")

	order_by_column = getattr(doctype, order_by)
	query = frappe.qb.from_(doctype).limit(cint(kwargs.qty) or 10000000).offset(start).for_update()

	if kwargs.based_on == "LIFO":
		query = query.orderby(order_by_column, doctype.name, order=frappe.query_builder.Order.desc)
	elif kwargs.based_on == "Expiry":
		expiry_date = Coalesce(get_batch_expiry_date_column(doctype), doctype.amc_expiry_date, "9999-12-31")
		query = query.orderby(expiry_date).orderby(doctype.creation).orderby(doctype.name)
	else:
		query = query.orderby(order_by_column).orderby(doctype.name)

	if kwargs.get("exclude_expired_batches"):
		expiry_date = Coalesce(get_batch_expiry_date_column(doctype), "9999-12-31")
		query = query.where(expiry_date >= get_expiry_from(kwargs))

	for key, value in filters.items():
		column = getattr(doctype, key)

		if isinstance(value, tuple):
			operator = value[0]

			if operator == "between":
				query = query.where(column.between(value[1], value[2]))

			elif operator == "in":
				query = query.where(column.isin(value[1]))

			elif operator == "not in":
				query = query.where(column.notin(value[1]))

			elif operator == "is":
				if value[1] == "set":
					query = query.where(column.isnotnull())
				elif value[1] == "not set":
					query = query.where(column.isnull())
		else:
			query = query.where(column == value)

	for field in fields:
		if " as " in field.lower():
			# Split field and alias
			field_name, alias = field.split(" as ", 1)
			query = query.select(getattr(doctype, field_name).as_(alias))
		else:
			query = query.select(getattr(doctype, field))

	return query.run(as_dict=True)


def get_serial_nos_from_sre(kwargs):
	table = frappe.qb.DocType("Stock Reservation Entry")
	child_table = frappe.qb.DocType("Serial and Batch Entry")
	query = (
		frappe.qb.from_(table)
		.join(child_table)
		.on(table.name == child_table.parent)
		.select(child_table.serial_no, child_table.batch_no, child_table.warehouse)
		.where(
			(table.docstatus == 1)
			& (table.voucher_detail_no == kwargs.scio_detail)
			& (child_table.qty != child_table.delivered_qty)
		)
		.limit(cint(kwargs.qty) or 10000000)
	)
	if kwargs.based_on == "LIFO":
		query = query.orderby(child_table.creation, order=frappe.query_builder.Order.desc)
	else:
		query = query.orderby(child_table.creation)
	return query.run(as_dict=True)


def get_non_expired_batches(batches, expiry_from):
	filters = {}
	if isinstance(batches, list):
		filters["name"] = ("in", batches)
	else:
		filters["name"] = batches

	data = frappe.get_all(
		"Batch",
		filters=filters,
		or_filters=[["expiry_date", ">=", expiry_from], ["expiry_date", "is", "not set"]],
		fields=["name"],
	)

	return [d.name for d in data] if data else []


def get_serial_nos_based_on_posting_date(kwargs, ignore_serial_nos):
	return get_in_stock_serial_nos(get_stock_ledgers_for_serial_nos(kwargs), kwargs, ignore_serial_nos)


def get_in_stock_serial_nos(data, kwargs, ignore_serial_nos):
	serial_nos = Counter()
	bundle_wise_serial_nos = get_bundle_wise_serial_nos(data, kwargs)
	for d in data:
		if d.serial_and_batch_bundle:
			sns = bundle_wise_serial_nos.get(d.serial_and_batch_bundle, [])
		elif d.serial_no:
			sns = parse_serial_nos(d.serial_no)
		else:
			continue

		if d.actual_qty > 0:
			serial_nos.update(sns)
		else:
			# Keep outward balances when the inward entry has a later posting time.
			serial_nos.subtract(sns)

	ignore_serial_nos = set(ignore_serial_nos)
	return [
		serial_no for serial_no, qty in serial_nos.items() if qty > 0 and serial_no not in ignore_serial_nos
	]


def get_bundle_wise_serial_nos(data, kwargs):
	bundle_wise_serial_nos = defaultdict(list)
	bundles = list({d.serial_and_batch_bundle for d in data if d.serial_and_batch_bundle})
	if not bundles:
		return bundle_wise_serial_nos

	sabe = frappe.qb.DocType("Serial and Batch Entry")
	query = (
		frappe.qb.from_(sabe)
		.select(sabe.serial_no, sabe.parent)
		.where(sabe.parent.isin(bundles))
		.where(sabe.docstatus == 1)
		.where(sabe.serial_no.isnotnull())
		.where(sabe.serial_no != "")
	)

	if kwargs.get("check_serial_nos") and kwargs.get("serial_nos"):
		query = query.where(sabe.serial_no.isin(kwargs.get("serial_nos")))

	for d in query.run(as_dict=True):
		if d.parent:
			bundle_wise_serial_nos[d.parent].append(d.serial_no)

	return bundle_wise_serial_nos


def get_reserved_voucher_details(kwargs):
	reserved_voucher_details = []

	field_mapper = {
		"Delivery Note": [["Delivery Note Item", "so_detail"]],
		"Sales Invoice": [["Sales Invoice Item", "so_detail"]],
		"Stock Entry": [["Stock Entry", "work_order"], ["Stock Entry", "subcontracting_inward_order"]],
		"Work Order": [["Work Order", "production_plan"], ["Work Order", "subcontracting_inward_order"]],
		"Pick List": [["Pick List", "work_order"]],
	}.get(kwargs.get("sabb_voucher_type"))

	if not field_mapper or not kwargs.get("sabb_voucher_no"):
		return reserved_voucher_details

	voucher_item_filters = {
		"name": kwargs.get("sabb_voucher_detail_no"),
		"parent": kwargs.get("sabb_voucher_no"),
		"docstatus": ("<", 2),
	}
	voucher_based_filters = {
		"Delivery Note": voucher_item_filters,
		"Sales Invoice": voucher_item_filters,
		"Stock Entry": {
			"name": kwargs.get("sabb_voucher_no"),
			"docstatus": ("<", 2),
		},
		"Work Order": {
			"name": kwargs.get("sabb_voucher_no"),
			"docstatus": ("<", 2),
		},
		"Pick List": {
			"name": kwargs.get("sabb_voucher_no"),
			"docstatus": ("<", 2),
		},
	}.get(kwargs.get("sabb_voucher_type"))

	reserved_voucher_details = []
	for row in field_mapper:
		reserved_voucher_details.extend(
			frappe.get_all(
				row[0],
				pluck=row[1],
				filters=voucher_based_filters,
			)
		)

	if kwargs.get("sabb_voucher_type") in ("Delivery Note", "Sales Invoice") and any(
		reserved_voucher_details
	):
		# bundle components are reserved against the Sales Order's packed item rows
		reserved_voucher_details.extend(
			frappe.get_all(
				"Packed Item",
				filters={
					"parenttype": "Sales Order",
					"parent_detail_docname": ("in", reserved_voucher_details),
					"item_code": kwargs.get("item_code"),
				},
				pluck="name",
			)
		)

	return reserved_voucher_details


def get_reserved_serial_nos_for_pos(kwargs):
	pos_invoices = get_unconsolidated_pos_invoice_items(kwargs)
	serial_nos_by_row = get_pos_serial_nos_by_row(kwargs.item_code, pos_invoices)
	if not serial_nos_by_row:
		return []

	if kwargs.get("check_serial_nos") and kwargs.get("serial_nos"):
		serial_nos_by_row = filter_rows_by_serial_nos(serial_nos_by_row, kwargs.get("serial_nos"))
		pos_invoices = [row for row in pos_invoices if row.child_docname in serial_nos_by_row]

	reserved_serial_nos = Counter(
		sn for row_serial_nos in serial_nos_by_row.values() for sn in row_serial_nos
	)
	returned_serial_nos = Counter(get_pos_returned_serial_nos(pos_invoices, kwargs))

	return list(reserved_serial_nos - returned_serial_nos)


def get_unconsolidated_pos_invoice_items(kwargs):
	return frappe.get_all(
		"POS Invoice",
		fields=[
			"`tabPOS Invoice Item`.serial_no",
			"`tabPOS Invoice`.is_return",
			"`tabPOS Invoice Item`.name as child_docname",
			"`tabPOS Invoice`.name as parent_docname",
			"`tabPOS Invoice Item`.serial_and_batch_bundle",
		],
		filters=[
			["POS Invoice", "consolidated_invoice", "is", "not set"],
			["POS Invoice", "docstatus", "=", 1],
			["POS Invoice", "is_return", "=", 0],
			["POS Invoice Item", "item_code", "=", kwargs.item_code],
			["POS Invoice", "name", "not in", kwargs.ignore_voucher_nos],
		],
	)


def get_pos_serial_nos_by_row(item_code, pos_invoices):
	serial_nos_by_row = defaultdict(list)
	rows_by_bundle = defaultdict(list)
	for row in pos_invoices:
		if row.serial_and_batch_bundle:
			rows_by_bundle[row.serial_and_batch_bundle].append(row.child_docname)

	if not rows_by_bundle:
		return serial_nos_by_row

	for d in _get_serial_batch_ledgers(item_code, docstatus=1, name=list(rows_by_bundle)):
		for child_docname in rows_by_bundle[d.name]:
			serial_nos_by_row[child_docname].append(d.serial_no)

	for row in pos_invoices:
		if row.serial_no:
			serial_nos_by_row[row.child_docname].extend(parse_serial_nos(row.serial_no))

	return serial_nos_by_row


def filter_rows_by_serial_nos(serial_nos_by_row, serial_nos):
	serial_nos = set(serial_nos)
	filtered_rows = {}
	for child_docname, row_serial_nos in serial_nos_by_row.items():
		if matched := [sn for sn in row_serial_nos if sn in serial_nos]:
			filtered_rows[child_docname] = matched

	return filtered_rows


def get_pos_returned_serial_nos(pos_invoices, kwargs):
	from erpnext.controllers.sales_and_purchase_return import get_returned_serial_nos

	returned_serial_nos = []
	for row in pos_invoices:
		returned_serial_nos.extend(
			get_returned_serial_nos(
				_dict({"doctype": "POS Invoice Item", "name": row.child_docname}),
				_dict({"doctype": "POS Invoice", "name": row.parent_docname}),
				ignore_voucher_detail_no=kwargs.get("ignore_voucher_detail_no"),
			)
		)

	return returned_serial_nos


def get_reserved_serial_nos_for_voucher(kwargs, reserved_entries, reserved_voucher_details):
	serial_nos = []
	if not kwargs.get("pick_reserved_items"):
		return serial_nos

	for entry in reserved_entries:
		if is_reserved_for_voucher(entry, reserved_voucher_details):
			serial_nos.append(entry.serial_no)
			continue

		if kwargs.get("serial_nos") and entry.serial_no in kwargs.get("serial_nos"):
			frappe.throw(
				_(
					"The Serial No {0} is reserved against the {1} {2} and cannot be used for any other transaction."
				).format(bold(entry.serial_no), entry.voucher_type, bold(entry.voucher_no)),
				title=_("Serial No Reserved"),
			)

	return serial_nos


def get_other_doc_reserved_serials(kwargs, reserved_entries, reserved_voucher_details):
	serial_nos = []
	for entry in reserved_entries:
		if is_reserved_for_voucher(entry, reserved_voucher_details):
			continue

		serial_nos.append(entry.serial_no)

	return serial_nos


def is_reserved_for_voucher(entry, reserved_voucher_details) -> bool:
	"""Sales vouchers match the reserved Sales Order row, other vouchers the reserved voucher."""
	return entry.voucher_no in reserved_voucher_details or entry.voucher_detail_no in reserved_voucher_details


def get_reserved_serial_nos_for_sre(kwargs) -> list:
	"""Returns a list of `Serial No` reserved in Stock Reservation Entry."""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	sb_entry = frappe.qb.DocType("Serial and Batch Entry")
	query = (
		frappe.qb.from_(sre)
		.inner_join(sb_entry)
		.on(sre.name == sb_entry.parent)
		.select(
			sb_entry.serial_no,
			sre.voucher_no,
			sre.voucher_type,
			sre.voucher_detail_no,
		)
		.where(
			(sre.docstatus == 1)
			& (sre.item_code == kwargs.item_code)
			& (sre.status != "Closed")
			& (sre.delivered_qty < sre.reserved_qty)
			& (sb_entry.delivered_qty < sb_entry.qty)
			& (sre.reservation_based_on == "Serial and Batch")
		)
		.orderby(sb_entry.idx)
	)

	if isinstance(kwargs.warehouse, list):
		query = query.where(sre.warehouse.isin(kwargs.warehouse))
	elif kwargs.warehouse:
		query = query.where(sre.warehouse == kwargs.warehouse)

	if kwargs.ignore_voucher_nos:
		query = query.where(sre.name.notin(kwargs.ignore_voucher_nos))

	return query.run(as_dict=True)


def get_serial_no_reservation(item_code: str, serial_no: str, warehouse: str) -> _dict | None:
	"""Returns the Stock Reservation Entry that has reserved the given serial number, if any."""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	sb_entry = frappe.qb.DocType("Serial and Batch Entry")
	result = (
		frappe.qb.from_(sre)
		.inner_join(sb_entry)
		.on(sre.name == sb_entry.parent)
		.select(sre.name, sre.voucher_type, sre.voucher_no)
		.where(
			(sre.docstatus == 1)
			& (sre.item_code == item_code)
			& (sre.warehouse == warehouse)
			& (sre.status.notin(["Delivered", "Cancelled", "Closed"]))
			& (sre.reservation_based_on == "Serial and Batch")
			& (sb_entry.serial_no == serial_no)
			& (sb_entry.qty != sb_entry.delivered_qty)
		)
		.limit(1)
		.run(as_dict=True)
	)

	return result[0] if result else None


def get_reserved_batches_for_pos(kwargs) -> dict:
	"""Returns a dict of `Batch No` followed by the `Qty` reserved in POS Invoices."""

	pos_batches = frappe._dict()
	POS_Invoice = frappe.qb.DocType("POS Invoice")
	POS_Invoice_Item = frappe.qb.DocType("POS Invoice Item")

	pos_invoices = (
		frappe.qb.from_(POS_Invoice)
		.inner_join(POS_Invoice_Item)
		.on(POS_Invoice.name == POS_Invoice_Item.parent)
		.select(
			POS_Invoice_Item.batch_no,
			POS_Invoice_Item.stock_qty,
			POS_Invoice.is_return,
			POS_Invoice_Item.warehouse,
			POS_Invoice_Item.name.as_("child_docname"),
			POS_Invoice.name.as_("parent_docname"),
			POS_Invoice_Item.serial_and_batch_bundle,
		)
		.where(
			(Coalesce(POS_Invoice.consolidated_invoice, "") == "")
			& (POS_Invoice.docstatus == 1)
			& (POS_Invoice_Item.item_code == kwargs.item_code)
		)
	)

	if kwargs.get("company"):
		pos_invoices = pos_invoices.where(POS_Invoice.company == kwargs.get("company"))

	if kwargs.get("ignore_voucher_nos"):
		pos_invoices = pos_invoices.where(POS_Invoice.name.notin(kwargs.get("ignore_voucher_nos")))

	if kwargs.get("warehouse"):
		warehouses = kwargs.warehouse if isinstance(kwargs.warehouse, list) else [kwargs.warehouse]
		pos_invoices = pos_invoices.where(POS_Invoice_Item.warehouse.isin(warehouses))

	pos_invoices = pos_invoices.run(as_dict=True)

	batch_nos = kwargs.get("batch_no") or []
	if isinstance(batch_nos, str):
		batch_nos = [batch_nos]

	ids = [
		pos_invoice.serial_and_batch_bundle
		for pos_invoice in pos_invoices
		if pos_invoice.serial_and_batch_bundle
	]

	if ids:
		for d in _get_serial_batch_ledgers(kwargs.item_code, docstatus=1, name=ids):
			if batch_nos and d.batch_no not in batch_nos:
				continue

			key = (d.batch_no, d.warehouse)
			if key not in pos_batches:
				pos_batches[key] = frappe._dict(
					{
						"qty": d.qty,
						"warehouse": d.warehouse,
					}
				)
			else:
				pos_batches[key].qty += d.qty

	# POS invoices having batch without bundle (to handle old POS invoices)
	for row in pos_invoices:
		if not row.batch_no or row.serial_and_batch_bundle:
			continue

		if batch_nos and row.batch_no not in batch_nos:
			continue

		key = (row.batch_no, row.warehouse)
		if key in pos_batches:
			pos_batches[key]["qty"] += row.stock_qty * -1
		else:
			pos_batches[key] = frappe._dict(
				{
					"qty": row.stock_qty * -1,
					"warehouse": row.warehouse,
				}
			)

	return pos_batches


def get_reserved_batches_for_sre(kwargs) -> dict:
	"""Returns a dict of `Batch No` followed by the `Qty` reserved in Stock Reservation Entry."""

	sre = frappe.qb.DocType("Stock Reservation Entry")
	sb_entry = frappe.qb.DocType("Serial and Batch Entry")
	query = (
		frappe.qb.from_(sre)
		.inner_join(sb_entry)
		.on(sre.name == sb_entry.parent)
		.select(
			sb_entry.batch_no, sre.warehouse, (-1 * Sum(sb_entry.qty - sb_entry.delivered_qty)).as_("qty")
		)
		.where(
			(sre.docstatus == 1)
			& (sre.item_code == kwargs.item_code)
			& (sre.delivered_qty < sre.reserved_qty)
			& (sre.reservation_based_on == "Serial and Batch")
		)
		.groupby(sb_entry.batch_no, sre.warehouse)
	)

	if kwargs.get("company"):
		query = query.where(sre.company == kwargs.get("company"))

	if kwargs.batch_no:
		if isinstance(kwargs.batch_no, list):
			query = query.where(sb_entry.batch_no.isin(kwargs.batch_no))
		else:
			query = query.where(sb_entry.batch_no == kwargs.batch_no)

	if kwargs.warehouse:
		if isinstance(kwargs.warehouse, list):
			query = query.where(sre.warehouse.isin(kwargs.warehouse))
		else:
			query = query.where(sre.warehouse == kwargs.warehouse)

	if kwargs.ignore_voucher_nos:
		query = query.where(sre.name.notin(kwargs.ignore_voucher_nos))

	data = query.run(as_dict=True)

	reserved_batches_details = frappe._dict()
	if data:
		reserved_batches_details = frappe._dict(
			{(d.batch_no, d.warehouse): frappe._dict({"warehouse": d.warehouse, "qty": d.qty}) for d in data}
		)

	return reserved_batches_details


def get_batch_qty_for_stock(batch_no=None, warehouse=None, posting_date=None, posting_time=None, **kwargs):
	"""Internal stock calculations must include quantities in all relevant warehouses."""
	kwargs = frappe._dict(kwargs)
	kwargs.update(
		batch_no=batch_no,
		warehouse=warehouse,
		based_on=frappe.get_single_value("Stock Settings", "pick_serial_and_batch_based_on"),
	)
	if not kwargs.posting_datetime and posting_date:
		kwargs.posting_datetime = combine_datetime(posting_date, posting_time)

	batches = get_auto_batch_nos(kwargs)
	if batch_no and warehouse:
		return sum(row.qty for row in batches if row.batch_no == batch_no)

	return batches


def get_auto_batch_nos(kwargs):
	if kwargs.against_sales_order and (
		only_consider_batches := get_batches_to_be_considered(kwargs.against_sales_order)
	):
		batches, warehouses = [], []
		for item in only_consider_batches:
			batches.append(item.batch_no)
			warehouses.append(item.warehouse)

		if batches:
			kwargs.batch_no = batches
			kwargs.warehouse = warehouses

	if not kwargs.get("posting_datetime") and kwargs.get("posting_date"):
		kwargs["posting_datetime"] = combine_datetime(kwargs.get("posting_date"), kwargs.get("posting_time"))

	available_batches = get_available_batches(kwargs)
	stock_ledgers_batches = get_stock_ledgers_batches(kwargs)

	pos_invoice_batches = frappe._dict()
	if not kwargs.for_stock_levels:
		pos_invoice_batches = get_reserved_batches_for_pos(kwargs)

	sre_reserved_batches = frappe._dict()
	if not kwargs.ignore_reserved_stock:
		sre_reserved_batches = get_reserved_batches_for_sre(kwargs)

	if kwargs.against_sales_order and only_consider_batches:
		kwargs.batch_no = kwargs.warehouse = None

	picked_batches = frappe._dict()
	if kwargs.get("is_pick_list"):
		picked_batches = get_picked_batches(kwargs)

	update_available_batches(available_batches, stock_ledgers_batches)
	# a reservation of a batch that is not available (e.g. expired) has nothing to reduce
	update_available_batches(
		available_batches,
		pos_invoice_batches,
		sre_reserved_batches,
		picked_batches,
		kwargs.get("already_picked_batches"),
		add_missing=False,
	)

	if kwargs.based_on == "Expiry":
		available_batches = sorted(available_batches, key=lambda x: x.expiry_date or getdate("9999-12-31"))

	# stock levels read the ledger as of the posting date, without the later entries
	if (
		not kwargs.get("do_not_check_future_batches")
		and not kwargs.for_stock_levels
		and available_batches
		and kwargs.get("posting_datetime")
	):
		filter_zero_near_batches(available_batches, kwargs)

	if not kwargs.consider_negative_batches:
		precision = frappe.get_precision("Stock Ledger Entry", "actual_qty")
		available_batches = [d for d in available_batches if flt(d.qty, precision) > 0]

	qty = flt(kwargs.qty)

	if not qty:
		return available_batches

	return get_qty_based_available_batches(available_batches, qty)


def get_batch_nos_from_sre(kwargs):
	from frappe.query_builder.functions import Sum

	table = frappe.qb.DocType("Stock Reservation Entry")
	child_table = frappe.qb.DocType("Serial and Batch Entry")

	query = (
		frappe.qb.from_(table)
		.join(child_table)
		.on(table.name == child_table.parent)
		.select(
			child_table.batch_no,
			child_table.warehouse,
			Sum(child_table.qty - child_table.delivered_qty).as_("qty"),
		)
		.where(
			(table.docstatus == 1)
			& (table.voucher_detail_no == kwargs.scio_detail)
			& (child_table.qty != child_table.delivered_qty)
		)
		.groupby(child_table.batch_no, child_table.warehouse)
		.orderby(child_table.batch_no, order=frappe.query_builder.Order.asc)
	)

	result = query.run(as_dict=True)
	return get_qty_based_available_batches(result, flt(kwargs.qty)) if flt(kwargs.qty) else result


def get_batches_to_be_considered(sales_order_name):
	parent = frappe.qb.DocType("Stock Reservation Entry")
	child = frappe.qb.DocType("Serial and Batch Entry")

	query = (
		frappe.qb.from_(parent)
		.join(child)
		.on(parent.name == child.parent)
		.select(child.batch_no, child.warehouse)
		.distinct()
		.where(
			(parent.docstatus == 1)
			& (parent.voucher_no == sales_order_name)
			& (child.delivered_qty < child.qty)
		)
	)
	return query.run(as_dict=True)


def filter_zero_near_batches(available_batches, kwargs):
	kwargs.batch_no = [d.batch_no for d in available_batches]

	expiry_from = get_expiry_from(kwargs)
	del kwargs["posting_datetime"]

	kwargs.do_not_check_future_batches = 1
	# all batches, also those used up later, with their expiry as of the posting date
	future_qty = {
		(d.batch_no, d.warehouse): d.qty
		for d in get_auto_batch_nos(
			# without posting_date too, or the lookup rebuilds the posting timestamp from it
			frappe._dict(
				kwargs, expiry_from=expiry_from, consider_negative_batches=1, qty=0, posting_date=None
			)
		)
	}
	for batch in available_batches:
		key = (batch.batch_no, batch.warehouse)
		if batch.qty > 0 and key in future_qty:
			# a batch can give only what is left in it after the later entries
			batch.qty = max(min(batch.qty, future_qty[key]), 0)


def get_qty_based_available_batches(available_batches, qty):
	precision = frappe.get_precision("Stock Ledger Entry", "actual_qty")
	batches = []
	for batch in available_batches:
		if flt(qty, precision) <= 0:
			break

		batch_qty = flt(batch.qty)
		if qty > batch_qty:
			batches.append(
				frappe._dict(
					{
						"batch_no": batch.batch_no,
						"qty": batch_qty,
						"warehouse": batch.warehouse,
					}
				)
			)
			qty -= batch_qty
		else:
			batches.append(
				frappe._dict(
					{
						"batch_no": batch.batch_no,
						"qty": qty,
						"warehouse": batch.warehouse,
					}
				)
			)
			qty = 0

	return batches


def update_available_batches(available_batches, *reserved_batches, add_missing=True) -> None:
	"""Add each batch's qty to its available row; with add_missing, a batch with no row is appended."""
	precision = frappe.get_precision("Stock Ledger Entry", "actual_qty")
	for batches in reserved_batches:
		if batches:
			for key, data in batches.items():
				batch_no, warehouse = key
				batch_not_exists = True
				for batch in available_batches:
					if batch.batch_no == batch_no and batch.warehouse == warehouse:
						batch.qty = flt(batch.qty + data.qty, precision)
						batch_not_exists = False

				if batch_not_exists and add_missing:
					available_batches.append(data)


def get_available_batches(kwargs):
	stock_ledger_entry = frappe.qb.DocType("Stock Ledger Entry")
	batch_ledger = frappe.qb.DocType("Serial and Batch Entry")
	batch_table = frappe.qb.DocType("Batch")

	query = (
		frappe.qb.from_(stock_ledger_entry)
		.inner_join(batch_ledger)
		.on(stock_ledger_entry.serial_and_batch_bundle == batch_ledger.parent)
		.inner_join(batch_table)
		.on(batch_ledger.batch_no == batch_table.name)
		.select(
			batch_ledger.batch_no,
			batch_ledger.warehouse,
			Sum(batch_ledger.qty).as_("qty"),
			batch_table.expiry_date,
		)
		.where(stock_ledger_entry.is_cancelled == 0)
		.groupby(batch_ledger.batch_no, batch_ledger.warehouse)
	)

	if kwargs.get("company"):
		query = query.where(stock_ledger_entry.company == kwargs.get("company"))

	if not kwargs.get("for_stock_levels"):
		query = query.where(batch_table.disabled == 0)
		expiry_from = get_expiry_from(kwargs)
		query = query.where((batch_table.expiry_date >= expiry_from) | (batch_table.expiry_date.isnull()))

	if kwargs.get("posting_datetime"):
		timestamp_condition = stock_ledger_entry.posting_datetime <= kwargs.posting_datetime

		if kwargs.get("creation"):
			timestamp_condition = stock_ledger_entry.posting_datetime < kwargs.posting_datetime

			timestamp_condition |= (stock_ledger_entry.posting_datetime == kwargs.posting_datetime) & (
				stock_ledger_entry.creation < kwargs.creation
			)

		query = query.where(timestamp_condition)

	for field in ["warehouse", "item_code"]:
		if not kwargs.get(field):
			continue

		if isinstance(kwargs.get(field), list):
			query = query.where(stock_ledger_entry[field].isin(kwargs.get(field)))
		else:
			query = query.where(stock_ledger_entry[field] == kwargs.get(field))

	if kwargs.get("batch_no"):
		if isinstance(kwargs.batch_no, list):
			query = query.where(batch_ledger.batch_no.isin(kwargs.batch_no))
		else:
			query = query.where(batch_ledger.batch_no == kwargs.batch_no)

	if kwargs.based_on == "LIFO":
		query = query.orderby(batch_table.creation, order=frappe.qb.desc)
	elif kwargs.based_on == "Expiry":
		query = query.orderby(batch_table.expiry_date)
	else:
		query = query.orderby(batch_table.creation)

	if kwargs.get("ignore_voucher_nos"):
		query = query.where(stock_ledger_entry.voucher_no.notin(kwargs.get("ignore_voucher_nos")))

	data = query.run(as_dict=True)

	return data


# For work order and subcontracting
def get_voucher_wise_serial_batch_from_bundle(**kwargs) -> dict[str, dict]:
	data = get_ledgers_from_serial_batch_bundle(**kwargs)
	if not data:
		return {}

	group_by_voucher = {}

	for row in data:
		key = (row.item_code, row.warehouse, row.voucher_no)
		if kwargs.get("get_subcontracted_item"):
			# get_subcontracted_item = ("doctype", "field_name")
			doctype, field_name = kwargs.get("get_subcontracted_item")

			subcontracted_item_code = frappe.get_cached_value(doctype, row.voucher_detail_no, field_name)
			key = (row.item_code, subcontracted_item_code, row.warehouse, row.voucher_no)

		if key not in group_by_voucher:
			group_by_voucher.setdefault(
				key,
				frappe._dict({"serial_nos": [], "batch_nos": defaultdict(float), "item_row": row}),
			)

		child_row = group_by_voucher[key]
		if row.serial_no:
			child_row["serial_nos"].append(row.serial_no)
			child_row["item_row"].qty = len(child_row["serial_nos"]) * (
				-1 if row.type_of_transaction == "Outward" else 1
			)

		if row.batch_no:
			child_row["batch_nos"][row.batch_no] += row.qty

	return group_by_voucher


def get_picked_batches(kwargs) -> dict[str, dict]:
	picked_batches = frappe._dict()

	child_table = frappe.qb.DocType("Serial and Batch Entry")
	pick_list_table = frappe.qb.DocType("Pick List")

	query = (
		frappe.qb.from_(child_table)
		.inner_join(pick_list_table)
		.on(child_table.voucher_no == pick_list_table.name)
		.select(
			child_table.batch_no,
			child_table.warehouse,
			Sum(child_table.qty).as_("qty"),
		)
		.where(
			(child_table.docstatus != 2)
			& (pick_list_table.status != "Completed")
			& (child_table.type_of_transaction == "Outward")
			& (child_table.is_cancelled == 0)
			& (child_table.voucher_type == "Pick List")
			& (child_table.voucher_no.isnotnull())
		)
		.groupby(child_table.batch_no, child_table.warehouse)
	)

	if kwargs.get("company"):
		query = query.where(pick_list_table.company == kwargs.get("company"))

	if kwargs.get("item_code"):
		query = query.where(child_table.item_code == kwargs.get("item_code"))

	if kwargs.get("warehouse"):
		if isinstance(kwargs.warehouse, list):
			query = query.where(child_table.warehouse.isin(kwargs.warehouse))
		else:
			query = query.where(child_table.warehouse == kwargs.get("warehouse"))

	data = query.run(as_dict=True)
	for row in data:
		if not row.qty:
			continue

		key = (row.batch_no, row.warehouse)
		if key not in picked_batches:
			picked_batches[key] = frappe._dict(
				{
					"qty": row.qty,
					"warehouse": row.warehouse,
				}
			)
		else:
			picked_batches[key].qty += row.qty

	return picked_batches


def get_picked_serial_nos(item_code, warehouse=None) -> list[str]:
	child_table = frappe.qb.DocType("Serial and Batch Entry")
	pick_list_table = frappe.qb.DocType("Pick List")

	query = (
		frappe.qb.from_(child_table)
		.inner_join(pick_list_table)
		.on(child_table.voucher_no == pick_list_table.name)
		.select(
			child_table.serial_no,
		)
		.where(
			(child_table.docstatus != 2)
			& (pick_list_table.status != "Completed")
			& (child_table.type_of_transaction == "Outward")
			& (child_table.is_cancelled == 0)
			& (child_table.voucher_type == "Pick List")
			& (child_table.voucher_no.isnotnull())
		)
	)

	if item_code:
		query = query.where(child_table.item_code == item_code)

	if warehouse:
		if isinstance(warehouse, list):
			query = query.where(child_table.warehouse.isin(warehouse))
		else:
			query = query.where(child_table.warehouse == warehouse)

	data = query.run(as_dict=True)
	if not data:
		return []

	return [row.serial_no for row in data if row.serial_no]


def get_ledgers_from_serial_batch_bundle(**kwargs) -> list[frappe._dict]:
	bundle_table = frappe.qb.DocType("Serial and Batch Bundle")
	serial_batch_table = frappe.qb.DocType("Serial and Batch Entry")

	query = (
		frappe.qb.from_(bundle_table)
		.inner_join(serial_batch_table)
		.on(bundle_table.name == serial_batch_table.parent)
		.select(
			serial_batch_table.serial_no,
			bundle_table.warehouse,
			bundle_table.item_code,
			serial_batch_table.batch_no,
			serial_batch_table.qty,
			serial_batch_table.incoming_rate,
			bundle_table.voucher_detail_no,
			bundle_table.voucher_no,
			bundle_table.posting_datetime,
			bundle_table.type_of_transaction,
		)
		.where(
			(bundle_table.docstatus == 1)
			& (bundle_table.is_cancelled == 0)
			& (bundle_table.type_of_transaction.isin(["Inward", "Outward"]))
		)
		.orderby(bundle_table.posting_datetime)
	)

	for key, val in kwargs.items():
		if val is None:
			continue

		if not val and isinstance(val, list):
			return []

		if key == "get_subcontracted_item":
			continue

		if key in ["name", "item_code", "warehouse", "voucher_no", "company", "voucher_detail_no"]:
			if isinstance(val, list):
				query = query.where(bundle_table[key].isin(val))
			else:
				query = query.where(bundle_table[key] == val)
		elif key in ["posting_datetime"]:
			query = query.where(bundle_table[key] >= val)
		else:
			if isinstance(val, list):
				query = query.where(serial_batch_table[key].isin(val))
			else:
				query = query.where(serial_batch_table[key] == val)

	return query.run(as_dict=True)


def get_stock_ledgers_for_serial_nos(kwargs):
	"""
	Fetch stock ledger entries based on various filters.
	:param kwargs: Filters including posting_datetime, creation, warehouse, item_code, serial_nos, ignore_voucher_detail_no, voucher_no. Joins with Serial and Batch Entry table to filter based on serial numbers.
	:return: List of stock ledger entries as dictionaries.
	:rtype: list[dict]
	"""

	stock_ledger_entry = frappe.qb.DocType("Stock Ledger Entry")
	serial_batch_entry = frappe.qb.DocType("Serial and Batch Entry")

	query = (
		frappe.qb.from_(stock_ledger_entry)
		.select(
			stock_ledger_entry.posting_datetime,
			stock_ledger_entry.actual_qty,
			stock_ledger_entry.serial_no,
			stock_ledger_entry.serial_and_batch_bundle,
		)
		.where(stock_ledger_entry.is_cancelled == 0)
		.orderby(stock_ledger_entry.posting_datetime)
		.orderby(stock_ledger_entry.creation)
	)

	if kwargs.get("posting_datetime"):
		timestamp_condition = stock_ledger_entry.posting_datetime <= kwargs.posting_datetime

		if kwargs.get("creation"):
			timestamp_condition = stock_ledger_entry.posting_datetime < kwargs.posting_datetime

			timestamp_condition |= (stock_ledger_entry.posting_datetime == kwargs.posting_datetime) & (
				stock_ledger_entry.creation < kwargs.creation
			)

		query = query.where(timestamp_condition)

	for field in ["warehouse", "item_code"]:
		if not kwargs.get(field):
			continue

		if isinstance(kwargs.get(field), list):
			query = query.where(stock_ledger_entry[field].isin(kwargs.get(field)))
		else:
			query = query.where(stock_ledger_entry[field] == kwargs.get(field))

	serial_nos = kwargs.get("serial_nos") or kwargs.get("serial_no")
	if serial_nos and not isinstance(serial_nos, list):
		serial_nos = [serial_nos]

	if serial_nos:
		serial_nos = [sn for sn in serial_nos if sn]
		if not serial_nos:
			return []

		query = (
			query.left_join(serial_batch_entry)
			.on(stock_ledger_entry.serial_and_batch_bundle == serial_batch_entry.parent)
			.where(
				serial_batch_entry.serial_no.isin(serial_nos)
				| get_legacy_serial_no_condition(stock_ledger_entry, serial_nos)
			)
			.distinct()
		)

	if kwargs.ignore_voucher_detail_no:
		query = query.where(stock_ledger_entry.voucher_detail_no != kwargs.ignore_voucher_detail_no)

	elif kwargs.voucher_no:
		query = query.where(stock_ledger_entry.voucher_no != kwargs.voucher_no)

	return query.run(as_dict=True)


def get_legacy_serial_no_condition(stock_ledger_entry, serial_nos, pattern=r"\n({})\n"):
	"""Match the legacy serial_no text, split into regexes under the database's ~30 KB pattern limit."""
	serial_no_text = Concat_ws("", "\n", stock_ledger_entry.serial_no, "\n")
	return (stock_ledger_entry.serial_no != "") & Criterion.any(
		serial_no_text.regexp(pattern.format("|".join(batch))) for batch in get_regex_batches(serial_nos)
	)


def get_regex_batches(serial_nos):
	batch, batch_bytes = [], 0
	for serial_no in serial_nos:
		escaped = re.escape(serial_no)
		if batch and batch_bytes + len(escaped.encode()) > 10_000:
			yield batch
			batch, batch_bytes = [], 0

		batch.append(escaped)
		batch_bytes += len(escaped.encode()) + 1

	yield batch


def get_stock_ledgers_batches(kwargs):
	stock_ledger_entry = frappe.qb.DocType("Stock Ledger Entry")
	batch_table = frappe.qb.DocType("Batch")

	query = (
		frappe.qb.from_(stock_ledger_entry)
		.inner_join(batch_table)
		.on(stock_ledger_entry.batch_no == batch_table.name)
		.select(
			stock_ledger_entry.warehouse,
			stock_ledger_entry.item_code,
			Sum(stock_ledger_entry.actual_qty).as_("qty"),
			stock_ledger_entry.batch_no,
			batch_table.expiry_date,
		)
		.where((stock_ledger_entry.is_cancelled == 0) & (stock_ledger_entry.batch_no.isnotnull()))
		.groupby(stock_ledger_entry.batch_no, stock_ledger_entry.warehouse)
	)

	if kwargs.get("company"):
		query = query.where(stock_ledger_entry.company == kwargs.get("company"))

	for field in ["warehouse", "item_code", "batch_no"]:
		if not kwargs.get(field):
			continue

		if isinstance(kwargs.get(field), list):
			query = query.where(stock_ledger_entry[field].isin(kwargs.get(field)))
		else:
			query = query.where(stock_ledger_entry[field] == kwargs.get(field))

	if not kwargs.get("for_stock_levels"):
		expiry_from = get_expiry_from(kwargs)
		query = query.where((batch_table.expiry_date >= expiry_from) | (batch_table.expiry_date.isnull()))

	if kwargs.get("posting_datetime"):
		timestamp_condition = stock_ledger_entry.posting_datetime <= kwargs.posting_datetime

		if kwargs.get("creation"):
			timestamp_condition = stock_ledger_entry.posting_datetime < kwargs.posting_datetime

			timestamp_condition |= (stock_ledger_entry.posting_datetime == kwargs.posting_datetime) & (
				stock_ledger_entry.creation < kwargs.creation
			)

		query = query.where(timestamp_condition)

	if kwargs.get("ignore_voucher_nos"):
		query = query.where(stock_ledger_entry.voucher_no.notin(kwargs.get("ignore_voucher_nos")))

	if kwargs.based_on == "LIFO":
		query = query.orderby(batch_table.creation, order=frappe.qb.desc)
	elif kwargs.based_on == "Expiry":
		query = query.orderby(batch_table.expiry_date)
	else:
		query = query.orderby(batch_table.creation)

	data = query.run(as_dict=True)
	batches = {}
	for d in data:
		key = (d.batch_no, d.warehouse)
		if key not in batches:
			batches[key] = d
		else:
			batches[key].qty += d.qty

	return batches


@frappe.whitelist()
def get_batch_no_from_serial_no(serial_no):
	return frappe.get_cached_value("Serial No", serial_no, "batch_no")


@frappe.whitelist()
def is_serial_batch_no_exists(item_code, type_of_transaction, serial_no=None, batch_no=None):
	frappe.has_permission("Item", ptype="select", throw=True)

	if serial_no and not frappe.db.exists("Serial No", serial_no):
		if type_of_transaction != "Inward":
			frappe.throw(_("Serial No {0} does not exists").format(serial_no))

		frappe.has_permission("Serial and Batch Bundle", "create", throw=True)
		make_serial_no(serial_no, item_code)

	if batch_no and not frappe.db.exists("Batch", batch_no):
		if type_of_transaction != "Inward":
			frappe.throw(_("Batch No {0} does not exists").format(batch_no))

		frappe.has_permission("Serial and Batch Bundle", "create", throw=True)
		make_batch_no(batch_no, item_code)


def make_serial_no(serial_no, item_code):
	serial_no_doc = frappe.new_doc("Serial No")
	serial_no_doc.serial_no = serial_no
	serial_no_doc.item_code = item_code
	serial_no_doc.save(ignore_permissions=True)


def make_batch_no(batch_no, item_code):
	batch_doc = frappe.new_doc("Batch")
	batch_doc.batch_id = batch_no
	batch_doc.item = item_code
	batch_doc.save(ignore_permissions=True)


@frappe.whitelist()
def is_duplicate_serial_no(bundle_id, serial_no):
	return frappe.db.exists("Serial and Batch Entry", {"parent": bundle_id, "serial_no": serial_no})


def parse_serial_nos(serial_no):
	if isinstance(serial_no, list):
		return serial_no

	return [s.strip() for s in cstr(serial_no).strip().replace(",", "\n").split("\n") if s.strip()]


@frappe.request_cache
def get_stock_reco_details(voucher_detail_no):
	data = frappe.db.get_value(
		"Stock Reconciliation Item",
		voucher_detail_no,
		[
			"current_serial_no",
			"serial_no",
			"serial_and_batch_bundle",
			"current_serial_and_batch_bundle",
			"batch_no",
			"qty",
			"current_qty",
		],
		as_dict=True,
	)

	if data and data.current_serial_and_batch_bundle and not data.serial_and_batch_bundle:
		data.serial_and_batch_bundle = frappe.db.get_value(
			"Serial and Batch Bundle",
			{
				"voucher_type": "Stock Reconciliation",
				"voucher_detail_no": voucher_detail_no,
				"type_of_transaction": "Inward",
				"docstatus": ("!=", 0),
			},
			"name",
		)

	return data


def save_entry_rates(entries):
	entry = frappe.qb.DocType("Serial and Batch Entry")
	modified, modified_by = now(), frappe.session.user

	for (incoming_rate, stock_value_difference, stock_queue), names in group_by_rate(entries).items():
		for batch in create_batch(names, 1000):
			(
				frappe.qb.update(entry)
				.set(entry.incoming_rate, incoming_rate)
				.set(entry.stock_value_difference, stock_value_difference)
				.set(entry.stock_queue, stock_queue)
				.set(entry.modified, modified)
				.set(entry.modified_by, modified_by)
				.where(entry.name.isin(batch))
			).run()

	for d in entries:
		d.modified, d.modified_by = modified, modified_by


def group_by_rate(entries):
	groups = defaultdict(list)
	for d in entries:
		if d.name:
			groups[(d.incoming_rate, d.stock_value_difference, d.get("stock_queue"))].append(d.name)

	return groups


def get_average_rate(entries):
	"""Qty-weighted rate of the entries a bundle holds for one batch."""
	qty = sum(flt(d.qty) for d in entries)
	# legacy SLE rows carry no qty
	if len(entries) == 1 or not qty:
		return entries[-1].incoming_rate

	return sum(flt(d.qty) * flt(d.incoming_rate) for d in entries) / qty


def on_doctype_update():
	frappe.db.add_index("Serial and Batch Bundle", ["voucher_no", "voucher_type"])


def get_expiry_from(kwargs):
	"""A batch can be picked until its expiry date, as of the posting date (today without one)."""
	return getdate(kwargs.get("expiry_from") or kwargs.get("posting_datetime"))
