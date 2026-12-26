# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json
from datetime import timedelta

import frappe
from frappe import _
from frappe.exceptions import QueryDeadlockError, QueryTimeoutError
from frappe.model.document import Document
from frappe.query_builder import DocType, Tuple
from frappe.query_builder.functions import CombineDatetime, IfNull, Max
from frappe.utils import (
	add_days,
	cint,
	formatdate,
	get_datetime,
	get_email_addresses,
	get_link_to_form,
	get_weekday,
	getdate,
	now,
	nowtime,
	to_timedelta,
)
from frappe.utils.user import get_users_with_role
from rq.timeouts import JobTimeoutException

import erpnext
from erpnext.accounts.doctype.accounting_period.accounting_period import ClosedAccountingPeriod
from erpnext.accounts.services.gl_validator import validate_accounting_period
from erpnext.accounts.utils import get_future_stock_vouchers, repost_gle_for_stock_vouchers
from erpnext.projects.doctype.project.project import update_consumed_material_cost_for_vouchers
from erpnext.stock.doctype.stock_closing_entry.stock_closing_entry import (
	get_closing_entry_for_closed_period,
	mark_closing_entries_outdated,
)
from erpnext.stock.doctype.stock_ledger_entry.stock_ledger_entry import check_stock_frozen_date
from erpnext.stock.expected_valuation import ADJUSTMENT_ENTRY
from erpnext.stock.stock_ledger import (
	get_affected_transactions,
	get_item_wh_first_reposted_from_reposting_data,
	get_item_wh_reposted_till_from_reposting_data,
	get_items_to_be_repost,
	get_reposted_till_condition,
	get_reposting_data,
	is_covered_till,
	repost_future_sle,
)
from erpnext.stock.utils import get_combine_datetime
from erpnext.utilities import clear_logs_with_references

RecoverableErrors = (JobTimeoutException, QueryDeadlockError, QueryTimeoutError)

MERGED_REPOST_LIMIT = 500


class RepostItemValuation(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		allow_negative_stock: DF.Check
		allow_zero_rate: DF.Check
		amended_from: DF.Link | None
		based_on: DF.Literal["Transaction", "Item and Warehouse"]
		company: DF.Link | None
		created_by_scheduler: DF.Check
		current_index: DF.Int
		error_log: DF.LongText | None
		gl_reposting_index: DF.Int
		item_code: DF.Link | None
		items_to_be_repost: DF.Code | None
		posting_date: DF.Date
		posting_time: DF.Time | None
		recalculate_valuation_rate: DF.Check
		recreate_stock_ledgers: DF.Check
		repost_only_accounting_ledgers: DF.Check
		reposting_data_file: DF.Attach | None
		reposting_reference: DF.Data | None
		skip_unchanged_entries: DF.Check
		status: DF.Literal["Queued", "In Progress", "Completed", "Skipped", "Failed", "Cancelled"]
		total_reposting_count: DF.Int
		total_vouchers: DF.Int
		via_landed_cost_voucher: DF.Check
		voucher_no: DF.DynamicLink | None
		voucher_type: DF.Link | None
		vouchers_posted: DF.Int
		warehouse: DF.Link | None
	# end: auto-generated types

	@staticmethod
	def clear_old_logs(days=None):
		days = days or 90
		clear_logs_with_references(
			"Repost Item Valuation",
			{
				"creation": ("<", add_days(now(), -days)),
				"status": ("in", ["Completed", "Skipped"]),
			},
		)

	def on_discard(self):
		self.db_set("status", "Cancelled")

	def repost_now(self):
		repost(self)

	def validate(self):
		self.set_default_posting_time()
		self.reset_repost_only_accounting_ledgers()
		self.validate_repost_only_accounting_ledgers()
		self.set_company()
		self.validate_update_stock()
		self.validate_recalculate_valuation_rate()
		self.validate_period_closing_voucher()
		self.validate_later_vouchers_in_closed_period()
		self.set_status(write=False)
		self.reset_field_values()
		self.validate_accounts_freeze()
		self.validate_stock_freeze()
		self.reset_recreate_stock_ledgers()
		self.validate_recreate_stock_ledgers()

	def set_default_posting_time(self):
		if self.posting_time is None:
			self.posting_time = nowtime()

		if not self.posting_date:
			frappe.throw(_("Posting date is required"))

	def reset_repost_only_accounting_ledgers(self):
		# the balances of recreated entries need a repost of the stock ledger
		if self.based_on != "Transaction" or self.recreate_stock_ledgers:
			self.repost_only_accounting_ledgers = 0

	def validate_repost_only_accounting_ledgers(self):
		if not self.repost_only_accounting_ledgers:
			return

		# A GL Entry is not a stock transaction, so there are no stock ledger entries to rebuild its
		# accounting ledgers from; reposting it would only delete the entries it already has.
		if self.voucher_type == "GL Entry":
			frappe.throw(
				_("GL reposting is not allowed against the voucher type {0}.").format(
					frappe.bold(_("GL Entry"))
				)
			)

	def validate_update_stock(self):
		if (
			self.voucher_type in ["Sales Invoice", "Purchase Invoice"]
			and not self.repost_only_accounting_ledgers
		):
			update_stock = frappe.get_value(self.voucher_type, self.voucher_no, "update_stock")
			if not update_stock:
				msg = _(
					"Since {0} has 'Update Stock' disabled, you cannot create repost item valuation against it"
				).format(get_link_to_form(self.voucher_type, self.voucher_no))
				frappe.throw(msg)

	def validate_recalculate_valuation_rate(self):
		if self.recalculate_valuation_rate and not self.can_recalculate_valuation_rate():
			frappe.throw(
				_(
					"Recalculate Valuation Rate is only allowed for a Purchase Receipt or a Purchase Invoice with Update Stock"
				)
			)

	def can_recalculate_valuation_rate(self):
		if self.based_on != "Transaction":
			return False

		if self.voucher_type == "Purchase Receipt":
			return True

		if self.voucher_type == "Purchase Invoice":
			return bool(frappe.db.get_value("Purchase Invoice", self.voucher_no, "update_stock"))

		return False

	def validate_recreate_stock_ledgers(self):
		if not self.recreate_stock_ledgers:
			return

		items = []
		if self.based_on == "Item and Warehouse":
			items.append(self.item_code)
		else:
			items = [d.item_code for d in get_items_to_be_repost(self.voucher_type, self.voucher_no)]
			# the voucher's stock ledger entries may be the ones to recreate, so they can be missing
			items += frappe.get_all(
				"Serial and Batch Bundle",
				filters={
					"voucher_type": self.voucher_type,
					"voucher_no": self.voucher_no,
					"docstatus": 1,
					"is_cancelled": 0,
				},
				pluck="item_code",
			)
			items = list(set(items))

		if serial_batch_items := frappe.get_all(
			"Item", or_filters={"has_serial_no": 1, "has_batch_no": 1}, filters={"name": ("in", items)}
		):
			item_list = ", ".join([d.name for d in serial_batch_items])
			msg = _(
				"Since {0} are Serial No/Batch No items, you cannot enable 'Recreate Stock Ledgers' in Repost Item Valuation."
			).format(item_list)
			frappe.throw(msg)

	def validate_period_closing_voucher(self):
		# Period Closing Voucher
		year_end_date = self.get_max_period_closing_date(self.company)
		if year_end_date and getdate(self.posting_date) <= getdate(year_end_date):
			date = frappe.format(year_end_date, "Date")
			msg = _("Due to period closing, you cannot repost item valuation before {0}").format(date)
			frappe.throw(msg)

		# Accounting Period
		if self.voucher_type:
			validate_accounting_period(
				[
					frappe._dict(
						{
							"posting_date": self.posting_date,
							"company": self.company,
							"voucher_type": self.voucher_type,
						}
					)
				]
			)

		# Stock Closing Balance
		closing_stock = self.get_closing_stock_balance()
		if closing_stock and closing_stock[0].name:
			name = get_link_to_form("Stock Closing Entry", closing_stock[0].name)
			to_date = frappe.format(closing_stock[0].posting_date, "Date")
			frappe.throw(
				_("Due to stock closing entry {0}, you cannot repost item valuation before {1}").format(
					name, to_date
				)
			)

	def validate_later_vouchers_in_closed_period(self):
		if self.repost_only_accounting_ledgers or not cint(
			erpnext.is_perpetual_inventory_enabled(self.company)
		):
			return

		item_warehouses = self.get_item_warehouses_to_repost()
		if not item_warehouses:
			return

		if voucher := self.get_later_voucher_in_closed_period(item_warehouses):
			frappe.throw(
				_(
					"Cannot repost item valuation from {0} because {1} {2} falls in the closed Accounting Period {3}"
				).format(
					frappe.bold(frappe.format(self.posting_date, "Date")),
					voucher.voucher_type,
					get_link_to_form(voucher.voucher_type, voucher.voucher_no),
					frappe.bold(voucher.accounting_period),
				),
				ClosedAccountingPeriod,
			)

	def get_item_warehouses_to_repost(self):
		if self.based_on == "Transaction":
			rows = get_items_to_be_repost(self.voucher_type, self.voucher_no)
			return list({(row.item_code, row.warehouse) for row in rows})

		if self.item_code and self.warehouse:
			return [(self.item_code, self.warehouse)]

		return []

	def get_later_voucher_in_closed_period(self, item_warehouses):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		period = frappe.qb.DocType("Accounting Period")
		closed_document = frappe.qb.DocType("Closed Document")

		query = (
			frappe.qb.from_(sle)
			.inner_join(period)
			.on(
				(period.company == sle.company)
				& (sle.posting_date.between(period.start_date, period.end_date))
			)
			.inner_join(closed_document)
			.on((closed_document.parent == period.name) & (closed_document.document_type == sle.voucher_type))
			.select(sle.voucher_type, sle.voucher_no, period.name.as_("accounting_period"))
			.where(
				(sle.is_cancelled == 0)
				& (sle.company == self.company)
				& (sle.posting_datetime >= get_combine_datetime(self.posting_date, self.posting_time))
				& (Tuple(sle.item_code, sle.warehouse).isin(item_warehouses))
				& (period.disabled == 0)
				& (closed_document.closed == 1)
				& (IfNull(period.exempted_role, "").notin(frappe.get_roles()))
			)
			.limit(1)
		)

		if self.voucher_no:
			query = query.where(sle.voucher_no != self.voucher_no)

		result = query.run(as_dict=True)
		return result[0] if result else None

	def reset_recreate_stock_ledgers(self):
		if self.recreate_stock_ledgers and self.based_on != "Transaction":
			self.recreate_stock_ledgers = 0

	def get_closing_stock_balance(self):
		closing_entry = get_closing_entry_for_closed_period(self.company)
		if not closing_entry or getdate(self.posting_date) > getdate(closing_entry.to_date):
			return []

		return [frappe._dict(name=closing_entry.name, posting_date=closing_entry.to_date)]

	@staticmethod
	def get_max_period_closing_date(company):
		table = frappe.qb.DocType("Period Closing Voucher")

		query = (
			frappe.qb.from_(table)
			.select(Max(table.period_end_date))
			.where((table.company == company) & (table.docstatus == 1))
		).run()

		return query[0][0] if query and query[0][0] else None

	def validate_accounts_freeze(self):
		acc_frozen_till_date = frappe.db.get_value("Company", self.company, "accounts_frozen_till_date")
		frozen_accounts_modifier = frappe.db.get_value(
			"Company", self.company, "role_allowed_for_frozen_entries"
		)
		if not acc_frozen_till_date:
			return
		if getdate(self.posting_date) <= getdate(acc_frozen_till_date):
			if frozen_accounts_modifier and frappe.session.user in get_users_with_role(
				frozen_accounts_modifier
			):
				frappe.msgprint(_("Caution: This might alter frozen accounts."))
				return
			frappe.throw(
				_(
					"You cannot repost item valuation on or before {0} because {1} in Company {2} is set to this date. Change the date, or ask a user with the role set in {3} to repost."
				).format(
					frappe.bold(formatdate(acc_frozen_till_date)),
					frappe.bold(_("Accounts Frozen Till Date")),
					get_link_to_form("Company", self.company),
					frappe.bold(_("Roles Allowed to Set and Edit Frozen Account Entries")),
				),
				title=_("Accounts Frozen"),
			)

	def validate_stock_freeze(self):
		check_stock_frozen_date(self.posting_date)

	def reset_field_values(self):
		if self.based_on == "Transaction":
			self.item_code = None
			self.warehouse = None

		self.allow_negative_stock = 1

	def on_cancel(self):
		self.clear_attachment()

	def on_trash(self):
		self.clear_attachment()

	@frappe.whitelist()
	def set_company(self):
		self.check_permission("write")

		if self.based_on == "Transaction":
			self.company = frappe.get_cached_value(self.voucher_type, self.voucher_no, "company")
		elif self.warehouse:
			self.company = frappe.get_cached_value("Warehouse", self.warehouse, "company")

	def set_status(self, status=None, write=True):
		status = status or self.status
		if not status:
			self.status = "Queued"
		else:
			self.status = status
		if write:
			self.db_set("status", self.status)

	def clear_attachment(self):
		for file_name in get_reposting_data_file_names(self.name):
			frappe.delete_doc("File", file_name, ignore_permissions=True, force=True)

		if self.reposting_data_file:
			self.db_set("reposting_data_file", None)

	def on_submit(self):
		"""During tests reposts are executed immediately.

		Exceptions:
		        1. "Repost Item Valuation" document has self.flags.dont_run_in_test
		        2. global flag frappe.flags.dont_execute_stock_reposts is set

		        These flags are useful for asserting real time behaviour like quantity updates.
		"""

		mark_closing_entries_outdated(self.company, self.posting_date)

		if not frappe.in_test:
			return
		if self.flags.dont_run_in_test or frappe.flags.dont_execute_stock_reposts:
			return

		repost(self)

	def before_cancel(self):
		self.check_pending_repost_against_cancelled_transaction()

	def check_pending_repost_against_cancelled_transaction(self):
		if self.status not in ("Queued", "In Progress"):
			return

		msg = _("Cannot cancel as processing of cancelled documents is pending.")
		msg += "<br>" + _("Please try again in an hour.")
		frappe.throw(msg, title=_("Pending processing"))

	@frappe.whitelist(methods=["POST"])
	def restart_reposting(self):
		self.load_from_db()
		self.check_permission("write")
		if self.docstatus != 1 or self.status != "Failed":
			frappe.throw(_("Only a submitted Repost Item Valuation with status Failed can be restarted"))

		self.set_status("Queued", write=False)
		self.current_index = 0
		self.distinct_item_and_warehouse = None
		self.items_to_be_repost = None
		self.gl_reposting_index = 0
		self.total_reposting_count = 0
		self.total_vouchers = 0
		self.vouchers_posted = 0
		self.clear_attachment()
		self.db_update()

	def skipped_similar_reposts(self):
		repost_entries = frappe.get_all(
			"Repost Item Valuation",
			filters={
				"based_on": "Transaction",
				"voucher_type": self.voucher_type,
				"voucher_no": self.voucher_no,
				"docstatus": 1,
				"repost_only_accounting_ledgers": 1,
				"status": "Queued",
				"reposting_reference": ("is", "set"),
			},
			fields=["name", "reposting_reference"],
		)

		for entry in repost_entries:
			if (
				frappe.db.get_value("Repost Item Valuation", entry.reposting_reference, "status")
				== "Completed"
			):
				frappe.db.set_value("Repost Item Valuation", entry.name, "status", "Skipped")

	def deduplicate_similar_repost(self):
		"""Deduplicate similar reposts based on item-warehouse-posting combination."""

		if self.repost_only_accounting_ledgers:
			# If against same voucher there are multiple RIVs for accounting ledgers only, skip them
			self.skipped_similar_reposts()
			return

		if self.based_on != "Item and Warehouse":
			return

		riv = frappe.qb.DocType("Repost Item Valuation")
		query = (
			frappe.qb.update(riv)
			.set(riv.status, "Skipped")
			.where(
				(riv.item_code == self.item_code)
				& (riv.warehouse == self.warehouse)
				& (riv.name != self.name)
				# CombineDatetime on the column is portable (TIMESTAMP() is MySQL-only) and keeps the
				# original NULL semantics (rows with NULL posting_time stay excluded); the RHS is this
				# doc's own (always-set) posting datetime, computed in Python.
				& (
					CombineDatetime(riv.posting_date, riv.posting_time)
					> get_combine_datetime(self.posting_date, self.posting_time)
				)
				& (riv.docstatus == 1)
				& (riv.status == "Queued")
				& (riv.based_on == "Item and Warehouse")
				& (riv.creation <= self.get_repost_started_at())
			)
		)

		if reposted_till := self.get_item_wh_reposted_till().get((self.item_code, self.warehouse)):
			query = query.where(get_reposted_till_condition(riv, reposted_till))

		query.run()

	def get_item_wh_reposted_till(self):
		return self.flags.item_wh_reposted_till or {}

	def get_repost_started_at(self):
		return self.flags.repost_started_at or now()

	def get_saved_repost_started_at(self):
		if self.reposting_data_file:
			return get_reposting_data(self.reposting_data_file).get("repost_started_at")

	def merge_queued_item_reposts(self):
		"""Carry later queued Item and Warehouse reposts of the company in this repost's walk.

		Reposts that start from different items often walk the same dependants, so one pass
		reposts each shared entry once instead of once per repost.
		"""
		if not self.can_merge_queued_item_reposts():
			return

		merged = get_mergeable_item_reposts(self)
		if not merged:
			return

		items = [get_repost_item(row) for row in [self, *merged]]
		self.db_set("items_to_be_repost", frappe.as_json(items))

	def can_merge_queued_item_reposts(self):
		return (
			self.based_on == "Item and Warehouse"
			and not self.items_to_be_repost
			and not self.reposting_data_file
			and not self.via_landed_cost_voucher
			and not self.repost_only_accounting_ledgers
			and not frappe.db.get_single_value("Stock Reposting Settings", "enable_parallel_reposting")
			and not has_failed_merged_repost(self.company)
		)

	def get_item_reposts(self):
		"""This repost's item-warehouse, followed by those of the reposts merged into it."""
		items = json.loads(self.items_to_be_repost or "[]")
		if len(items) > 1:
			return [frappe._dict(row) for row in items]

		return [get_repost_item(self)]

	def skip_merged_reposts(self):
		merged = [row.repost_item_valuation for row in self.get_item_reposts()[1:]]
		if self.based_on != "Item and Warehouse" or not merged:
			return

		riv = frappe.qb.DocType("Repost Item Valuation")
		(
			frappe.qb.update(riv)
			.set(riv.status, "Skipped")
			.where(riv.name.isin(merged) & (riv.status == "Queued"))
		).run()

	def skip_reposts_covered_by_dependents(self):
		if self.repost_only_accounting_ledgers:
			return

		coverage = get_item_wh_first_reposted_from_reposting_data(self)
		if not coverage:
			return

		source_datetime = get_combine_datetime(self.posting_date, self.posting_time)
		reposted_till = self.get_item_wh_reposted_till()
		mark_covered_item_reposts(
			self.name, coverage, source_datetime, self.get_repost_started_at(), reposted_till
		)

		affected = get_affected_transactions(self)
		if affected:
			mark_covered_transaction_reposts(
				self, coverage, affected, self.get_repost_started_at(), reposted_till
			)

	def _recalculate_valuation_rate(self):
		doc = frappe.get_doc(self.voucher_type, self.voucher_no)
		if doc.get("is_internal_supplier"):
			doc.set_sales_incoming_rate_for_internal_transfer()

		doc.update_valuation_rate()
		for item in doc.items:
			item.db_set("valuation_rate", item.valuation_rate)

	def recreate_stock_ledger_entries(self):
		"""Recreate Stock Ledger Entries for the transaction."""
		# a resumed repost has recreated them already
		if self.based_on == "Transaction" and self.recreate_stock_ledgers and not self.reposting_data_file:
			doc = frappe.get_doc(self.voucher_type, self.voucher_no)
			old_entries = self.get_stock_ledger_entries()
			frappe.flags.recreating_stock_ledger = True
			try:
				doc.db_set("docstatus", 2)
				doc.update_stock_ledger(allow_negative_stock=True)

				doc.db_set("docstatus", 1)
				doc.update_stock_ledger(allow_negative_stock=True)
			finally:
				frappe.flags.recreating_stock_ledger = False

			# an older request may not repost the stock ledger, which the moved entries need
			if self.repost_only_accounting_ledgers:
				return

			# an Adjustment Entry counts out the balance that includes the other entries of that time
			if doc.get("purpose") != ADJUSTMENT_ENTRY:
				self.keep_creation_of_entries(old_entries)

	def get_stock_ledger_entries(self) -> list[dict]:
		return frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": self.voucher_type, "voucher_no": self.voucher_no, "is_cancelled": 0},
			fields=["name", "creation"],
			order_by="creation",
		)

	def keep_creation_of_entries(self, old_entries):
		"""The creation orders entries with the same posting time, so a new one would move behind them."""
		if not old_entries:
			return

		new_entries = self.get_stock_ledger_entries()
		for idx, entry in enumerate(new_entries):
			extra = max(idx - len(old_entries) + 1, 0)
			creation = old_entries[idx - extra].creation + timedelta(microseconds=extra)
			frappe.db.set_value("Stock Ledger Entry", entry.name, "creation", creation, update_modified=False)

		# Valuation Rate Breakdown would count both entries as entered at that time
		for old, new in zip(old_entries, new_entries, strict=False):
			frappe.db.set_value(
				"Stock Ledger Entry", old.name, "creation", new.creation, update_modified=False
			)


@frappe.whitelist(methods=["POST"])
def bulk_restart_reposting(names: str | list):
	# restart_reposting() below checks write per document and lets the error propagate, so the
	# authorisation is already correct — but it only fires after each document has been loaded and
	# its status read. Gate first; this denies exactly who the per-document check would.
	frappe.has_permission("Repost Item Valuation", "write", throw=True)

	names = frappe.parse_json(names)
	for name in names:
		doc = frappe.get_doc("Repost Item Valuation", name)
		if doc.status != "Failed":
			continue

		doc.restart_reposting()

	frappe.msgprint(_("Repost Item Valuation restarted for selected failed records."))


def repost_coverage_cache_key(name):
	return f"riv_dependent_coverage::{name}"


def has_failed_merged_repost(company):
	failed = frappe.get_all(
		"Repost Item Valuation",
		filters={
			"company": company,
			"based_on": "Item and Warehouse",
			"status": "Failed",
			"docstatus": 1,
			"items_to_be_repost": ("is", "set"),
		},
		pluck="items_to_be_repost",
	)
	return any(len(json.loads(items)) > 1 for items in failed)


def get_mergeable_item_reposts(doc):
	riv = frappe.qb.DocType("Repost Item Valuation")
	return (
		frappe.qb.from_(riv)
		.select(riv.name, riv.item_code, riv.warehouse, riv.posting_date, riv.posting_time)
		.where(
			(riv.name != doc.name)
			# the walk starts this item-warehouse at doc's date, so an earlier repost of it would be lost
			& ((riv.item_code != doc.item_code) | (riv.warehouse != doc.warehouse))
			& (riv.based_on == "Item and Warehouse")
			& (riv.status == "Queued")
			& (riv.docstatus == 1)
			& (riv.company == doc.company)
			& (riv.creation <= doc.get_repost_started_at())
			& (riv.allow_negative_stock == doc.allow_negative_stock)
			& (riv.allow_zero_rate == doc.allow_zero_rate)
			& (riv.skip_unchanged_entries == doc.skip_unchanged_entries)
			& (riv.via_landed_cost_voucher == 0)
			& (riv.recalculate_valuation_rate == 0)
			& (riv.recreate_stock_ledgers == 0)
			& (riv.repost_only_accounting_ledgers == 0)
		)
		.orderby(CombineDatetime(riv.posting_date, riv.posting_time))
		.orderby(riv.creation)
		.limit(MERGED_REPOST_LIMIT)
	).run(as_dict=True)


def get_repost_item(row):
	return frappe._dict(
		item_code=row.item_code,
		warehouse=row.warehouse,
		posting_date=row.posting_date,
		posting_time=row.posting_time,
		posting_datetime=get_combine_datetime(row.posting_date, row.posting_time),
		repost_item_valuation=row.name,
	)


def get_queued_item_reposts(source_name, item_codes, started_at=None):
	return frappe.get_all(
		"Repost Item Valuation",
		filters={
			"creation": ("<=", started_at or now()),
			"name": ("!=", source_name),
			"based_on": "Item and Warehouse",
			"status": "Queued",
			"docstatus": 1,
			"recalculate_valuation_rate": 0,
			"recreate_stock_ledgers": 0,
			"via_landed_cost_voucher": 0,
			"item_code": ("in", item_codes),
		},
		fields=["name", "item_code", "warehouse", "posting_date", "posting_time", "skip_unchanged_entries"],
	)


def mark_covered_item_reposts(source_name, coverage, source_datetime, started_at=None, reposted_till=None):
	item_codes = {item_code for item_code, _ in coverage}
	skipped = []

	for row in get_queued_item_reposts(source_name, list(item_codes), started_at):
		from_datetime = coverage.get((row.item_code, row.warehouse))
		if not from_datetime:
			continue

		row_datetime = get_combine_datetime(row.posting_date, row.posting_time)
		if get_datetime(row_datetime) < get_datetime(source_datetime):
			continue

		if get_datetime(from_datetime) <= get_datetime(row_datetime) and is_covered_till(
			row, row_datetime, (reposted_till or {}).get((row.item_code, row.warehouse))
		):
			skipped.append(row.name)

	mark_reposts_skipped(skipped)


def mark_reposts_skipped(names):
	if names:
		frappe.db.set_value("Repost Item Valuation", {"name": ("in", names)}, "status", "Skipped")


def get_queued_transaction_reposts(source_name, voucher_nos, started_at=None):
	return frappe.get_all(
		"Repost Item Valuation",
		filters={
			"creation": ("<=", started_at or now()),
			"name": ("!=", source_name),
			"based_on": "Transaction",
			"status": "Queued",
			"docstatus": 1,
			"repost_only_accounting_ledgers": 0,
			"recalculate_valuation_rate": 0,
			"recreate_stock_ledgers": 0,
			"via_landed_cost_voucher": 0,
			"voucher_no": ("in", list(voucher_nos)),
		},
		fields=[
			"name",
			"voucher_type",
			"voucher_no",
			"posting_date",
			"posting_time",
			"skip_unchanged_entries",
		],
	)


def accumulate_repost_coverage(row_name, coverage, row_datetime):
	cache_key = repost_coverage_cache_key(row_name)
	acc = frappe.cache().get_value(cache_key) or {}

	for key, from_datetime in coverage.items():
		if get_datetime(from_datetime) > get_datetime(row_datetime):
			continue

		existing = acc.get(key)
		if not existing or get_datetime(from_datetime) < get_datetime(existing):
			acc[key] = from_datetime

	frappe.cache().set_value(cache_key, acc, expires_in_sec=86400)
	return acc


def get_repost_items_by_voucher(rows):
	voucher_nos = {row.voucher_no for row in rows}
	if not voucher_nos:
		return {}

	items_by_voucher = {}
	for sle in frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_no": ("in", list(voucher_nos))},
		fields=["voucher_type", "voucher_no", "item_code", "warehouse"],
		distinct=True,
	):
		items_by_voucher.setdefault((sle.voucher_type, sle.voucher_no), set()).add(
			(sle.item_code, sle.warehouse)
		)

	return items_by_voucher


def is_transaction_repost_covered(items, acc, row_datetime):
	if not items:
		return False

	for key in items:
		covered = acc.get(key)
		if not covered or get_datetime(covered) > get_datetime(row_datetime):
			return False

	return True


def mark_covered_transaction_reposts(source, coverage, affected, started_at=None, reposted_till=None):
	source_datetime = get_combine_datetime(source.posting_date, source.posting_time)
	voucher_nos = {voucher_no for _, voucher_no in affected}

	rows = get_queued_transaction_reposts(source.name, voucher_nos, started_at)
	items_by_voucher = get_repost_items_by_voucher(rows)
	skipped = []

	for row in rows:
		if (row.voucher_type, row.voucher_no) not in affected:
			continue

		row_datetime = get_combine_datetime(row.posting_date, row.posting_time)
		if get_datetime(row_datetime) < get_datetime(source_datetime):
			continue

		covered = {
			key: from_datetime
			for key, from_datetime in coverage.items()
			if is_covered_till(row, row_datetime, (reposted_till or {}).get(key))
		}
		acc = accumulate_repost_coverage(row.name, covered, row_datetime)
		items = items_by_voucher.get((row.voucher_type, row.voucher_no))
		if is_transaction_repost_covered(items, acc, row_datetime):
			skipped.append(row.name)

	mark_reposts_skipped(skipped)
	frappe.cache().delete_value([repost_coverage_cache_key(name) for name in skipped])


def on_doctype_update():
	frappe.db.add_index("Repost Item Valuation", ["warehouse", "item_code"], "item_warehouse")
	frappe.db.add_index("Repost Item Valuation", ["voucher_no", "voucher_type", "status"], "voucher_status")

	if frappe.db.db_type == "postgres":
		frappe.db.add_index(
			"Repost Item Valuation",
			["company", "posting_date"],
			index_name="riv_open",
			where="docstatus = 1 and status in ('Queued', 'In Progress')",
		)


def repost(doc):
	try:
		frappe.flags.through_repost_item_valuation = True
		if not frappe.db.exists("Repost Item Valuation", doc.name):
			return

		# This is to avoid TooManyWritesError in case of large reposts
		frappe.db.MAX_WRITES_PER_TRANSACTION *= 4

		doc.flags.repost_started_at = doc.get_saved_repost_started_at() or now()
		doc.set_status("In Progress")
		doc.merge_queued_item_reposts()
		mark_closing_entries_outdated(doc.company, doc.posting_date)
		if not frappe.in_test:
			# nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- background job saves progress or failure status
			frappe.db.commit()

		if doc.voucher_type in ["Purchase Receipt", "Purchase Invoice"] and doc.recalculate_valuation_rate:
			doc._recalculate_valuation_rate()

		if doc.recreate_stock_ledgers:
			doc.recreate_stock_ledger_entries()

		if doc.repost_only_accounting_ledgers:
			repost_gl_entries(doc)
		else:
			repost_sl_entries(doc)
			doc.flags.item_wh_reposted_till = get_item_wh_reposted_till_from_reposting_data(doc)
			vouchers = get_reposted_vouchers(doc)
			repost_gl_entries(doc, vouchers)
			update_consumed_material_cost_for_vouchers(vouchers)

		doc.skip_merged_reposts()
		doc.skip_reposts_covered_by_dependents()

		doc.set_status("Completed")
		doc.db_set("reposting_data_file", None)
		remove_attached_file(doc.name)

	except Exception as e:
		if frappe.in_test:
			# Don't silently fail in tests,
			# there is no reason for reposts to fail in CI
			raise

		frappe.db.rollback()
		traceback = frappe.get_traceback()
		doc.log_error("Unable to repost item valuation")

		message = frappe.message_log.pop() if frappe.message_log else ""
		if isinstance(message, dict):
			message = message.get("message")

		# Recoverable errors (deadlock, lock/query timeout, job timeout) re-queue as In Progress.
		# Classify by type: the old traceback string-match only knew MariaDB's "Deadlock found" and
		# missed Postgres deadlocks ("deadlock detected"), failing them permanently.
		status = "In Progress" if isinstance(e, RecoverableErrors) else "Failed"

		if traceback:
			message += "<br><br>" + "<b>Traceback:</b> <br>" + traceback

		frappe.db.set_value(
			doc.doctype,
			doc.name,
			{
				"error_log": message,
				"status": status,
			},
		)

		if isinstance(e, JobTimeoutException):
			# Job's time is up; stop the caller from starting the next entry
			raise

		if status == "Failed":
			outgoing_email_account = frappe.get_cached_value(
				"Email Account", {"default_outgoing": 1, "enable_outgoing": 1}, "name"
			)

			# status == "Failed" already implies e is not recoverable, so no need to re-check here.
			if outgoing_email_account:
				notify_error_to_stock_managers(doc, message)
				doc.set_status("Failed")
	finally:
		if not frappe.in_test:
			# nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- background job saves progress or failure status
			frappe.db.commit()


def remove_attached_file(docname):
	for file_name in get_reposting_data_file_names(docname):
		frappe.delete_doc("File", file_name, ignore_permissions=True, delete_permanently=True, force=True)


def get_reposting_data_file_names(docname):
	return frappe.get_all(
		"File",
		filters={
			"attached_to_doctype": "Repost Item Valuation",
			"attached_to_name": docname,
			"attached_to_field": "reposting_data_file",
		},
		pluck="name",
	)


def repost_sl_entries(doc):
	if doc.based_on == "Transaction":
		repost_future_sle(
			voucher_type=doc.voucher_type,
			voucher_no=doc.voucher_no,
			allow_negative_stock=doc.allow_negative_stock,
			via_landed_cost_voucher=doc.via_landed_cost_voucher,
			doc=doc,
			allow_zero_rate=doc.allow_zero_rate,
		)
	else:
		repost_future_sle(
			items_to_be_repost=doc.get_item_reposts(),
			allow_negative_stock=doc.allow_negative_stock,
			via_landed_cost_voucher=doc.via_landed_cost_voucher,
			doc=doc,
			allow_zero_rate=doc.allow_zero_rate,
		)


def repost_gl_entries(doc, transactions: list | None = None):
	if not cint(erpnext.is_perpetual_inventory_enabled(doc.company)):
		return

	if doc.repost_only_accounting_ledgers and doc.based_on == "Transaction":
		transactions = [(doc.voucher_type, doc.voucher_no)]
		repost_gle_for_stock_vouchers(
			transactions,
			doc.posting_date,
			doc.company,
			repost_doc=doc,
		)
		return

	if transactions is None:
		transactions = get_reposted_vouchers(doc)

	# handle stock delivered but not billed ledger entries
	if frappe.get_cached_value("Company", doc.company, "enable_stock_delivered_but_not_billed"):
		_update_post_delivery_billed_vouchers(transactions)

	enable_separate_reposting_for_gl = frappe.db.get_single_value(
		"Stock Reposting Settings", "enable_separate_reposting_for_gl"
	)

	if (
		enable_separate_reposting_for_gl
		and doc.based_on == "Item and Warehouse"
		and not doc.repost_only_accounting_ledgers
	):
		make_reposting_for_accounting_ledgers(
			transactions,
			doc.company,
			repost_doc=doc,
		)
	else:
		repost_gle_for_stock_vouchers(
			transactions,
			doc.posting_date,
			doc.company,
			repost_doc=doc,
		)


def get_reposted_vouchers(doc):
	return _get_directly_dependent_vouchers(doc) + list(get_affected_transactions(doc))


def _get_directly_dependent_vouchers(doc):
	"""Get stock vouchers that are directly affected by reposting
	i.e. any one item-warehouse is present in the stock transaction"""

	items = set()
	warehouses = set()

	if doc.based_on == "Transaction":
		ref_doc = frappe.get_lazy_doc(doc.voucher_type, doc.voucher_no)
		doc_items, doc_warehouses = ref_doc.get_items_and_warehouses()
		items.update(doc_items)
		warehouses.update(doc_warehouses)

		repost_items = get_items_to_be_repost(doc.voucher_type, doc.voucher_no)
	else:
		repost_items = doc.get_item_reposts()

	items.update(row.item_code for row in repost_items)
	warehouses.update(row.warehouse for row in repost_items)

	affected_vouchers = get_future_stock_vouchers(
		posting_date=doc.posting_date,
		posting_time=doc.posting_time,
		for_warehouses=list(warehouses),
		for_items=list(items),
		company=doc.company,
		to_datetime=get_reposted_till(doc, repost_items),
	)
	return affected_vouchers


def get_reposted_till(doc, repost_items):
	if not cint(erpnext.is_perpetual_inventory_enabled(doc.company)):
		return

	reposted_till = [
		doc.get_item_wh_reposted_till().get((row.item_code, row.warehouse)) for row in repost_items
	]
	if reposted_till and all(reposted_till):
		return max(get_datetime(till) for till in reposted_till)


def _update_post_delivery_billed_vouchers(transactions: list) -> None:
	"""
	Fetch the delivery notes from dependant transactions,
	and repost the Sales Invoice vouchers created post delivery note.
	To match the Stock Delivered But Not Billed ledger entries.
	"""
	dn_vouchers = set()

	for voucher_type, voucher_no in transactions:
		if voucher_type == "Delivery Note":
			dn_vouchers.add(voucher_no)

	if not dn_vouchers:
		return

	sii = DocType("Sales Invoice Item")
	si = DocType("Sales Invoice")
	dni = DocType("Delivery Note Item")

	invoice_items = (
		frappe.qb.from_(sii)
		.inner_join(si)
		.on(si.name == sii.parent)
		.select(sii.parenttype, sii.parent)
		.where(si.docstatus == 1)
	)

	# UNION, not OR, so each side can use its own index
	billed_against_note = invoice_items.where(sii.delivery_note.isin(dn_vouchers))
	billed_against_note_item = (
		invoice_items.inner_join(dni).on(dni.name == sii.dn_detail).where(dni.parent.isin(dn_vouchers))
	)

	result = billed_against_note.union(billed_against_note_item).run(as_dict=True)

	si_vouchers = {(d.parenttype, d.parent) for d in result}
	existing = set(transactions)

	transactions.extend(list(si_vouchers - existing))


def notify_error_to_stock_managers(doc, traceback):
	recipients = get_recipients()

	subject = _("Error while reposting item valuation")
	message = (
		_("Hi,")
		+ "<br>"
		+ _("An error has been appeared while reposting item valuation via {0}").format(
			get_link_to_form(doc.doctype, doc.name)
		)
		+ "<br>"
		+ _(
			"Please check the error message and take necessary actions to fix the error and then restart the reposting again."
		)
	)
	frappe.sendmail(recipients=get_email_addresses(recipients), subject=subject, message=message)


def get_recipients():
	role = (
		frappe.db.get_single_value("Stock Reposting Settings", "notify_reposting_error_to_role")
		or "Stock Manager"
	)

	recipients = get_users_with_role(role)

	return recipients


REPOSTING_JOB_ID_PREFIX = "repost_item_valuation_entry_"


def run_parallel_reposting():
	# This function is called every 15 minutes via hooks.py as a recovery net;
	# each reposting job re-triggers it on completion to pick the next queued
	# entry, so the queue drains continuously without waiting for the cron

	if not frappe.db.get_single_value("Stock Reposting Settings", "enable_parallel_reposting"):
		return

	if not in_configured_timeslot():
		return

	no_of_parallel_reposting = (
		frappe.db.get_single_value("Stock Reposting Settings", "no_of_parallel_reposting") or 4
	)

	riv_entries = get_repost_item_valuation_entries(limit=no_of_parallel_reposting * 100)
	entries_in_progress = get_entries_with_active_jobs()
	items = get_items_with_active_reposting(entries_in_progress)

	for row in riv_entries:
		if row.name in entries_in_progress:
			continue

		if row.based_on != "Item and Warehouse" or row.repost_only_accounting_ledgers:
			execute_reposting_entry(row.name)
			continue

		if row.item_code in items:
			continue

		items.add(row.item_code)
		if len(items) > no_of_parallel_reposting:
			break

		enqueue_reposting_entry(row.name)


def enqueue_reposting_entry(name):
	frappe.enqueue(
		execute_reposting_entry,
		name=name,
		continue_reposting=True,
		queue="long",
		timeout=1800,
		job_id=f"{REPOSTING_JOB_ID_PREFIX}{name}",
		deduplicate=True,
	)


def enqueue_parallel_reposting():
	frappe.enqueue(
		run_parallel_reposting,
		queue="long",
		timeout=1800,
		job_id="run_parallel_reposting",
		deduplicate=True,
	)


def get_entries_with_active_jobs() -> set:
	from frappe.utils.background_jobs import get_queue

	queue = get_queue("long")
	job_ids = list(queue.get_job_ids()) + list(queue.started_job_registry.get_job_ids())

	prefix = f"{frappe.local.site}||{REPOSTING_JOB_ID_PREFIX}"
	return {job_id[len(prefix) :] for job_id in job_ids if job_id.startswith(prefix)}


def get_items_with_active_reposting(entries_in_progress) -> set:
	if not entries_in_progress:
		return set()

	items = frappe.get_all(
		"Repost Item Valuation",
		filters={"name": ("in", list(entries_in_progress))},
		pluck="item_code",
	)

	return {item_code for item_code in items if item_code}


def repost_entries():
	# This function is called every hour via hooks.py

	if frappe.db.get_single_value("Stock Reposting Settings", "enable_parallel_reposting"):
		return

	if not in_configured_timeslot():
		return

	riv_entries = get_repost_item_valuation_entries()

	for row in riv_entries:
		execute_reposting_entry(row.name)


def execute_reposting_entry(name, continue_reposting=False):
	try:
		_execute_reposting_entry(name)
	finally:
		if continue_reposting:
			enqueue_parallel_reposting()


def _execute_reposting_entry(name):
	doc = frappe.get_doc("Repost Item Valuation", name)
	if (
		doc.repost_only_accounting_ledgers
		and doc.reposting_reference
		and frappe.db.get_value("Repost Item Valuation", doc.reposting_reference, "status")
		not in ["Completed", "Skipped"]
	):
		return

	if doc.status in ("Queued", "In Progress"):
		repost(doc)
		if doc.status == "Completed":
			doc.deduplicate_similar_repost()


def get_repost_item_valuation_entries(limit=None):
	doctype = frappe.qb.DocType("Repost Item Valuation")

	query = (
		frappe.qb.from_(doctype)
		.select(doctype.name, doctype.based_on, doctype.item_code, doctype.repost_only_accounting_ledgers)
		.where(
			(doctype.status.isin(["Queued", "In Progress"]))
			& (doctype.creation <= now())
			& (doctype.docstatus == 1)
		)
		.orderby(CombineDatetime(doctype.posting_date, doctype.posting_time), order=frappe.qb.asc)
		.orderby(doctype.creation, order=frappe.qb.asc)
		.orderby(doctype.status, order=frappe.qb.asc)
	)

	if limit:
		query = query.limit(cint(limit))

	return query.run(as_dict=True)


def in_configured_timeslot(repost_settings=None, current_time=None):
	"""Check if current time is in configured timeslot for reposting."""

	if repost_settings is None:
		repost_settings = frappe.get_cached_doc("Stock Reposting Settings")

	if not repost_settings.limit_reposting_timeslot:
		return True

	if get_weekday() == repost_settings.limits_dont_apply_on:
		return True

	start_time = to_timedelta(repost_settings.start_time)
	end_time = to_timedelta(repost_settings.end_time)

	now_time = to_timedelta(current_time or nowtime())

	if start_time < end_time:
		return end_time >= now_time >= start_time
	else:
		return now_time >= start_time or now_time <= end_time


@frappe.whitelist(methods=["POST"])
def execute_repost_item_valuation():
	"""Execute repost item valuation via scheduler."""
	# Force-enqueues the site-wide reposting job, so it needs the same right as restarting one.
	frappe.has_permission("Repost Item Valuation", "write", throw=True)

	if not in_configured_timeslot():
		frappe.msgprint(
			_("Reposting will start within the timeslot configured in {0}").format(
				get_link_to_form("Stock Reposting Settings", "Stock Reposting Settings")
			)
		)
		return False

	method = "erpnext.stock.doctype.repost_item_valuation.repost_item_valuation.repost_entries"
	if frappe.db.get_single_value("Stock Reposting Settings", "enable_parallel_reposting"):
		method = "erpnext.stock.doctype.repost_item_valuation.repost_item_valuation.run_parallel_reposting"

	if name := frappe.db.get_value(
		"Scheduled Job Type",
		{"method": method},
		"name",
	):
		frappe.get_doc("Scheduled Job Type", name).enqueue(force=True)

	return True


def make_reposting_for_accounting_ledgers(transactions, company, repost_doc):
	reposting_map = get_existing_reposting_only_gl_entries(repost_doc.name)
	failed_vouchers = []

	for voucher_type, voucher_no in transactions:
		if reposting_map.get((voucher_type, voucher_no)):
			continue

		frappe.db.savepoint("repost_accounting_ledger")
		try:
			new_repost_doc = frappe.new_doc("Repost Item Valuation")
			new_repost_doc.company = company
			new_repost_doc.voucher_type = voucher_type
			new_repost_doc.voucher_no = voucher_no
			new_repost_doc.repost_only_accounting_ledgers = 1
			new_repost_doc.reposting_reference = repost_doc.name
			new_repost_doc.flags.ignore_permissions = True
			new_repost_doc.submit()
		except Exception as e:
			frappe.db.rollback(save_point="repost_accounting_ledger")
			failed_vouchers.append(f"{voucher_type} {voucher_no}: {e}")

	if failed_vouchers:
		repost_doc.log_error("Unable to queue accounting ledger reposts", "\n".join(failed_vouchers))


def get_existing_reposting_only_gl_entries(reposting_reference):
	existing_reposting = frappe.get_all(
		"Repost Item Valuation",
		filters={
			"reposting_reference": reposting_reference,
			"docstatus": 1,
			"status": "Queued",
			"repost_only_accounting_ledgers": 1,
		},
		fields=["reposting_reference", "voucher_type", "voucher_no"],
	)

	if not existing_reposting:
		return frappe._dict()

	reposting_map = {}
	for d in existing_reposting:
		key = (d.voucher_type, d.voucher_no)
		reposting_map[key] = d.reposting_reference

	return reposting_map
