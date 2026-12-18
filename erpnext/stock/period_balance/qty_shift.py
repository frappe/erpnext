import frappe
from frappe.utils import flt

from erpnext.stock.period_balance import (
	get_next_period_start,
	get_period_datetime,
	get_period_start,
	is_period_balance_used,
)
from erpnext.stock.period_balance.item_balance import (
	get_first_reconciliation,
	get_later_periods,
	get_next_reconciliation_period,
)
from erpnext.stock.stock_ledger import FUTURE_SHIFT_FIELDS, FutureQtyShift
from erpnext.stock.utils import get_combine_datetime


def is_period_lookup_used(item_code):
	return is_period_balance_used() and not frappe.get_cached_value("Item", item_code, "has_batch_no")


def is_period_shift_used(args):
	return (
		not args.get("is_cancelled")
		and args.get("voucher_type") != "Stock Reconciliation"
		and not (args.get("has_batch_no") or args.get("batch_no"))
		and is_period_lookup_used(args.get("item_code"))
	)


class PeriodQtyShift(FutureQtyShift):
	def __init__(self, args, qty_shift):
		super().__init__(args, qty_shift)
		self.period_start = get_period_start(self.posting_datetime)
		self.to_datetime = get_period_datetime(get_next_period_start(self.period_start))

	def run(self, update_query):
		super().run(update_query)
		if self.reco:
			return

		later_start = self.to_datetime
		if not self.check_later_periods():
			return

		sle = frappe.qb.DocType("Stock Ledger Entry")
		condition = (
			(sle.item_code == self.args.get("item_code"))
			& (sle.warehouse == self.args.get("warehouse"))
			& (sle.posting_datetime >= later_start)
		)
		if self.reco:
			condition &= get_before_entry_condition(sle, self.reco)

		update_query.where(condition).run()

	def check_later_periods(self):
		item_code, warehouse = self.args.get("item_code"), self.args.get("warehouse")
		periods = get_later_periods(item_code, warehouse, self.period_start)
		for period in periods:
			self.has_later_entries = True
			min_qty = period.min_qty
			if period.first_reconciliation_datetime:
				min_qty = period.min_qty_before_reconciliation
				self.reco = get_first_reconciliation(
					item_code, warehouse, period.first_reconciliation_datetime, FUTURE_SHIFT_FIELDS
				)

			if not self.first_negative and flt(flt(min_qty) + self.qty_shift, 9) < 0:
				self.first_negative = self.find_negative_in_period(period.period_start)

			if self.reco:
				break

		return bool(periods)

	def find_negative_in_period(self, period_start):
		scan = FutureQtyShift(self.args, self.qty_shift)
		scan.from_datetime = get_period_datetime(period_start)
		scan.to_datetime = get_period_datetime(get_next_period_start(period_start))
		for page in scan.get_pages():
			reached_reco = scan.read_page(page)[1]
			if scan.first_negative or reached_reco:
				break

		return scan.first_negative


def get_before_entry_condition(table, entry):
	return (table.posting_datetime < entry.posting_datetime) | (
		(table.posting_datetime == entry.posting_datetime)
		& (
			(table.creation < entry.creation)
			| ((table.creation == entry.creation) & (table.name < entry.name))
		)
	)


def get_next_stock_reco_from_periods(query, sle, kwargs):
	period_start = get_period_start(
		get_combine_datetime(kwargs.get("posting_date"), kwargs.get("posting_time"))
	)
	next_period = get_period_datetime(get_next_period_start(period_start))
	if next_reco := query.where(sle.posting_datetime < next_period).run(as_dict=True):
		return next_reco

	reconciliation_datetime = get_next_reconciliation_period(
		kwargs.get("item_code"), kwargs.get("warehouse"), period_start
	)
	if not reconciliation_datetime:
		return []

	return query.where(sle.posting_datetime >= reconciliation_datetime).run(as_dict=True)
