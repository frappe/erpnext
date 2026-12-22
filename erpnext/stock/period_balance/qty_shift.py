import frappe
from frappe.query_builder.functions import Coalesce
from frappe.utils import flt, get_datetime

from erpnext.stock.period_balance import (
	get_next_period_start,
	get_period_datetime,
	get_period_start,
	is_before,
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
		and is_period_balance_used()
	)


class PeriodQtyShift(FutureQtyShift):
	def __init__(self, args, qty_shift):
		super().__init__(args, qty_shift)
		self.period_start = get_period_start(self.posting_datetime)
		self.to_datetime = get_period_datetime(get_next_period_start(self.period_start))

	def run(self):
		super().run()
		if not self.reco:
			self.check_later_periods()

	def check_later_periods(self):
		item_code, warehouse = self.args.get("item_code"), self.args.get("warehouse")
		periods = get_later_periods(item_code, warehouse, self.period_start)
		batch_reco = self.get_next_batch_reco() if periods else None
		for period in periods:
			self.has_later_entries = True
			min_qty = period.min_qty
			if period.first_reconciliation_datetime:
				min_qty = period.min_qty_before_reconciliation
				self.reco = get_first_reconciliation(
					item_code, warehouse, period.first_reconciliation_datetime, FUTURE_SHIFT_FIELDS
				)

			if is_in_period(batch_reco, period) and not (self.reco and is_before(self.reco, batch_reco)):
				self.reco = batch_reco

			if not self.first_negative and flt(flt(min_qty) + self.qty_shift, 9) < 0:
				self.first_negative = self.find_negative_in_period(period.period_start)

			if self.reco:
				break

		return bool(periods)

	def find_negative_in_period(self, period_start):
		scan = FutureQtyShift(self.args, self.qty_shift)
		scan.start_qty_shift = self.qty_shift
		scan.from_datetime = get_period_datetime(period_start)
		scan.to_datetime = get_period_datetime(get_next_period_start(period_start))
		for page in scan.get_pages():
			reached_reco = scan.read_page(page)
			if scan.first_negative or reached_reco:
				break

		return scan.first_negative

	def get_next_batch_reco(self):
		"""The first later Stock Reconciliation that sets the balance of this entry's batches. Period
		balances record only reconciliations without batches."""
		batches = self.get_batches()
		if not batches:
			return None

		sle = frappe.qb.DocType("Stock Ledger Entry")
		query = get_batch_reco_query(sle, self.args, self.to_datetime)
		bundles = get_batch_reco_bundles(self.args.get("warehouse"), batches, self.to_datetime)
		recos = run_forcing_index(query.where(sle.batch_no.isin(batches)), "batch_no")
		if bundles:
			recos += run_forcing_index(
				query.where(sle.serial_and_batch_bundle.isin(bundles)), "serial_and_batch_bundle"
			)

		return min(recos, key=get_sort_key) if recos else None


def is_in_period(entry, period):
	return bool(entry) and get_period_start(entry.posting_datetime) == period.period_start


def get_sort_key(entry):
	return get_datetime(entry.posting_datetime), get_datetime(entry.creation), entry.name


def get_batch_reco_query(sle, args, from_datetime):
	return (
		frappe.qb.from_(sle)
		.select(*FUTURE_SHIFT_FIELDS)
		.where(
			(sle.item_code == args.get("item_code"))
			& (sle.warehouse == args.get("warehouse"))
			& (sle.voucher_type == "Stock Reconciliation")
			& (sle.voucher_no != args.get("voucher_no"))
			& (sle.is_cancelled == 0)
			& sle.correction_of.isnull()
			& (sle.posting_datetime >= from_datetime)
			& ((sle.has_batch_no == 1) | (Coalesce(sle.batch_no, "") != ""))
		)
		.orderby(sle.posting_datetime)
		.orderby(sle.creation)
		.orderby(sle.name)
		.limit(1)
	)


def get_batch_reco_bundles(warehouse, batches, from_datetime):
	entry = frappe.qb.DocType("Serial and Batch Entry")
	return (
		frappe.qb.from_(entry)
		.select(entry.parent)
		.distinct()
		.where(
			(entry.warehouse == warehouse)
			& entry.batch_no.isin(batches)
			& (entry.voucher_type == "Stock Reconciliation")
			& (entry.posting_datetime >= from_datetime)
		)
		.run(pluck=True)
	)


def run_forcing_index(query, index):
	if frappe.db.db_type == "mariadb":
		query = query.force_index(index)

	return query.run(as_dict=True)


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
