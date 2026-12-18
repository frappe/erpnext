# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_to_date, get_datetime, time_diff_in_hours


class StockRepostingSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		bin_state_filled_on: DF.Datetime | None
		compare_bin_state_with_ledger: DF.Check
		do_not_fetch_incoming_rate_from_serial_no: DF.Check
		enable_parallel_reposting: DF.Check
		enable_separate_reposting_for_gl: DF.Check
		end_time: DF.Time | None
		item_based_reposting: DF.Check
		limit_reposting_timeslot: DF.Check
		limits_dont_apply_on: DF.Literal[
			"", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"
		]
		no_of_parallel_reposting: DF.Int
		notify_reposting_error_to_role: DF.Link | None
		period_balance_fill_cursor: DF.Data | None
		period_balance_fill_started_on: DF.Datetime | None
		period_balance_filled_on: DF.Datetime | None
		repost_incorrect_valuation_entries: DF.Check
		repost_quiet_period_minutes: DF.Int
		start_time: DF.Time | None
		use_bin_repost_queue: DF.Check
		use_bin_state_for_posting: DF.Check
		use_period_balance: DF.Check
	# end: auto-generated types

	def validate(self):
		self.set_minimum_reposting_time_slot()
		self.validate_bin_state_filled()
		self.validate_period_balance_filled()

	def before_save(self):
		self.reset_parallel_reposting_settings()

	def on_update(self):
		if self.has_value_changed("use_bin_repost_queue") and not self.use_bin_repost_queue:
			frappe.enqueue(
				"erpnext.stock.bin_repost_queue.create_reposts_from_bins",
				queue="long",
				enqueue_after_commit=True,
				now=frappe.in_test,
			)

	def validate_bin_state_filled(self):
		if self.use_bin_state_for_posting and not self.bin_state_filled_on:
			frappe.throw(
				_("Fill the Bin state before you turn on {0}.").format(
					frappe.bold(_("Use Bin State for Posting"))
				),
				title=_("Bin State Not Filled"),
			)

	def validate_period_balance_filled(self):
		if self.has_value_changed("use_period_balance") and not self.use_period_balance:
			self.period_balance_filled_on = None
			self.period_balance_fill_started_on = None
			self.period_balance_fill_cursor = None

		if self.use_period_balance and not self.period_balance_filled_on:
			frappe.throw(
				_("Fill the period balances before you turn on {0}.").format(
					frappe.bold(_("Use Period Balance"))
				),
				title=_("Period Balances Not Filled"),
			)

	@frappe.whitelist(methods=["POST"])
	def fill_period_balances(self):
		self.check_permission("write")
		frappe.enqueue(
			"erpnext.stock.period_balance.fill.fill_period_balances",
			queue="long",
			job_id="fill_period_balances",
			deduplicate=True,
			enqueue_after_commit=True,
		)
		frappe.msgprint(_("Period balance fill has been queued."))

	@frappe.whitelist(methods=["POST"])
	def fill_bin_state(self):
		self.check_permission("write")
		frappe.enqueue(
			"erpnext.stock.bin_state.fill_bin_state",
			queue="long",
			job_id="fill_bin_state",
			deduplicate=True,
			enqueue_after_commit=True,
		)
		frappe.msgprint(_("Bin state fill has been queued."))

	def reset_parallel_reposting_settings(self):
		if not self.item_based_reposting and self.enable_parallel_reposting:
			self.enable_parallel_reposting = 0

		if self.enable_parallel_reposting and not self.no_of_parallel_reposting:
			self.no_of_parallel_reposting = 4

	def set_minimum_reposting_time_slot(self):
		"""Ensure that timeslot for reposting is at least 12 hours."""
		if not self.limit_reposting_timeslot:
			return

		start_time = get_datetime(self.start_time)
		end_time = get_datetime(self.end_time)

		if start_time > end_time:
			end_time = add_to_date(end_time, days=1, as_datetime=True)

		diff = time_diff_in_hours(end_time, start_time)

		if diff < 10:
			self.end_time = add_to_date(start_time, hours=10).strftime("%H:%M:%S")

	@frappe.whitelist(methods=["POST"])
	def convert_to_item_wh_reposting(self):
		"""Convert Transaction reposting to Item Warehouse based reposting if Item Based Reposting has enabled."""

		self.check_permission("write")

		reposting_data = get_reposting_entries()

		vouchers = [d.voucher_no for d in reposting_data]

		item_warehouses = {}

		for ledger in get_stock_ledgers(vouchers):
			key = (ledger.item_code, ledger.warehouse)
			if key not in item_warehouses:
				item_warehouses[key] = ledger.posting_date
			elif frappe.utils.getdate(item_warehouses.get(key)) > frappe.utils.getdate(ledger.posting_date):
				item_warehouses[key] = ledger.posting_date

		for key, posting_date in item_warehouses.items():
			item_code, warehouse = key
			create_repost_item_valuation(item_code, warehouse, posting_date)

		for row in reposting_data:
			frappe.db.set_value("Repost Item Valuation", row.name, "status", "Skipped")

		self.db_set("item_based_reposting", 1)
		frappe.msgprint(_("Item Warehouse based reposting has been enabled."))


def get_reposting_entries():
	return frappe.get_all(
		"Repost Item Valuation",
		fields=["voucher_no", "name"],
		filters={"status": ("in", ["Queued", "In Progress"]), "docstatus": 1, "based_on": "Transaction"},
	)


def get_stock_ledgers(vouchers):
	return frappe.get_all(
		"Stock Ledger Entry",
		fields=["item_code", "warehouse", "posting_date", "posting_time", "posting_datetime"],
		filters={"voucher_no": ("in", vouchers)},
	)


def create_repost_item_valuation(item_code, warehouse, posting_date):
	frappe.get_doc(
		{
			"doctype": "Repost Item Valuation",
			"company": frappe.get_cached_value("Warehouse", warehouse, "company"),
			"posting_date": posting_date,
			"based_on": "Item and Warehouse",
			"posting_time": "00:00:01",
			"item_code": item_code,
			"warehouse": warehouse,
			"allow_negative_stock": True,
			"status": "Queued",
		}
	).submit()
