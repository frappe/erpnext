from functools import cached_property

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import cint, flt, get_link_to_form, now_datetime

from erpnext.stock.utils import get_combine_datetime

CONSUMPTION = "Material Consumption for Manufacture"


class CarriedCost:
	def __init__(self, doc):
		self.doc = doc

	@property
	def has_carried_cost(self):
		return bool(
			self.doc.purpose == "Manufacture"
			and self.doc.work_order
			and frappe.get_cached_value("Work Order", self.doc.work_order, "skip_semi_finished_goods")
		)

	@property
	def posting_datetime(self):
		return get_combine_datetime(self.doc.posting_date, self.doc.posting_time)

	def set_rows(self):
		if not self.has_carried_cost:
			return

		rows = {
			(row.operation_id, row.expense_account): row
			for row in self.doc.additional_costs
			if row.has_carried_cost
		}
		amounts = self.get_amounts()
		for key, row in rows.items():
			if key not in amounts:
				self.doc.remove(row)

		descriptions = self.get_descriptions()
		for (operation_id, expense_account), amount in amounts.items():
			row = rows.get((operation_id, expense_account)) or self.doc.append(
				"additional_costs",
				{
					"has_carried_cost": 1,
					"operation_id": operation_id,
					"expense_account": expense_account,
					"description": descriptions.get(operation_id),
				},
			)
			row.amount = amount

	def get_amounts(self):
		consumed = self.get_consumed_values()
		if not consumed:
			return {}

		consumed_qty = self.get_consumed_qty()
		carried, carried_qty = self.get_earlier_carried_costs()
		precision = frappe.get_precision("Landed Cost Taxes and Charges", "amount")
		amounts = {}
		for (operation_id, expense_account), value in consumed.items():
			remaining_qty = (
				flt(consumed_qty.get(operation_id)) - self.get_later_loss(operation_id) - carried_qty
			)
			share = min(flt(self.doc.fg_completed_qty) / remaining_qty, 1) if remaining_qty > 0 else 1
			amount = flt((value - flt(carried.get((operation_id, expense_account)))) * share, precision)
			if amount:
				amounts[(operation_id, expense_account)] = amount

		return amounts

	@cached_property
	def consumption_entries(self):
		entries = frappe.get_all(
			"Stock Entry",
			filters={
				"work_order": self.doc.work_order,
				"purpose": CONSUMPTION,
				"docstatus": 1,
				"job_card": ("is", "set"),
			},
			fields=[
				"name",
				"job_card",
				"posting_date",
				"posting_time",
				"fg_completed_qty",
				"process_loss_qty",
			],
		)
		entries = [
			entry
			for entry in entries
			if get_combine_datetime(entry.posting_date, entry.posting_time) <= self.posting_datetime
		]
		if entries:
			self.set_operation_ids(entries)

		return entries

	@staticmethod
	def set_operation_ids(entries):
		operation_ids = dict(
			frappe.get_all(
				"Job Card",
				filters={"name": ("in", list({entry.job_card for entry in entries}))},
				fields=["name", "operation_id"],
				as_list=True,
			)
		)
		for entry in entries:
			entry.operation_id = operation_ids.get(entry.job_card)

	def get_consumed_values(self):
		if not self.consumption_entries:
			return {}

		sle = frappe.qb.DocType("Stock Ledger Entry")
		detail = frappe.qb.DocType("Stock Entry Detail")
		rows = (
			frappe.qb.from_(sle)
			.inner_join(detail)
			.on(detail.name == sle.voucher_detail_no)
			.select(sle.voucher_no, detail.expense_account, Sum(sle.stock_value_difference).as_("value"))
			.where(
				(sle.voucher_type == "Stock Entry")
				& (sle.voucher_no.isin([entry.name for entry in self.consumption_entries]))
				& (sle.is_cancelled == 0)
			)
			.groupby(sle.voucher_no, detail.expense_account)
		).run(as_dict=True)

		operation_ids = {entry.name: entry.operation_id for entry in self.consumption_entries}
		values = {}
		for row in rows:
			key = (operation_ids[row.voucher_no], row.expense_account)
			values[key] = values.get(key, 0) - flt(row.value)

		return values

	def get_consumed_qty(self):
		qty = {}
		for entry in self.consumption_entries:
			qty[entry.operation_id] = (
				qty.get(entry.operation_id, 0) + flt(entry.fg_completed_qty) - flt(entry.process_loss_qty)
			)

		return qty

	def get_earlier_carried_costs(self):
		entries = self.get_earlier_entries()
		if not entries:
			return {}, 0

		charges = frappe.qb.DocType("Landed Cost Taxes and Charges")
		rows = (
			frappe.qb.from_(charges)
			.select(charges.operation_id, charges.expense_account, Sum(charges.amount).as_("amount"))
			.where(
				(charges.parenttype == "Stock Entry")
				& (charges.parent.isin([entry.name for entry in entries]))
				& (charges.has_carried_cost == 1)
			)
			.groupby(charges.operation_id, charges.expense_account)
		).run(as_dict=True)

		carried = {(row.operation_id, row.expense_account): flt(row.amount) for row in rows}
		return carried, sum(flt(entry.fg_completed_qty) for entry in entries)

	def get_earlier_entries(self):
		entries = frappe.get_all(
			"Stock Entry",
			filters={
				"work_order": self.doc.work_order,
				"purpose": "Manufacture",
				"docstatus": 1,
				"name": ("!=", self.doc.name or ""),
			},
			fields=["name", "posting_date", "posting_time", "creation", "fg_completed_qty"],
		)
		position = (self.posting_datetime, self.doc.creation or now_datetime())
		return [
			entry
			for entry in entries
			if (get_combine_datetime(entry.posting_date, entry.posting_time), entry.creation) < position
		]

	@cached_property
	def operations(self):
		return frappe.get_all(
			"Work Order Operation",
			filters={"parent": self.doc.work_order, "parenttype": "Work Order"},
			fields=["name", "operation", "idx", "sequence_id", "finished_good"],
		)

	@cached_property
	def losses(self):
		job_card = frappe.qb.DocType("Job Card")
		return dict(
			(
				frappe.qb.from_(job_card)
				.select(job_card.operation_id, Sum(job_card.process_loss_qty))
				.where(
					(job_card.work_order == self.doc.work_order)
					& (job_card.docstatus == 1)
					& (job_card.is_corrective_job_card == 0)
				)
				.groupby(job_card.operation_id)
			).run()
		)

	def get_later_loss(self, operation_id):
		sequence = {row.name: cint(row.sequence_id) or row.idx for row in self.operations}
		return sum(
			flt(self.losses.get(row.name))
			for row in self.operations
			if not row.finished_good and sequence[row.name] > sequence.get(operation_id, 0)
		)

	def get_descriptions(self):
		return {row.name: _("Cost carried from {0}").format(row.operation) for row in self.operations}


def is_skipped_step_consumption(entry):
	return bool(
		entry.purpose == CONSUMPTION
		and entry.job_card
		and entry.work_order
		and frappe.get_cached_value("Work Order", entry.work_order, "skip_semi_finished_goods")
	)


def get_carrying_entries(consumption_entry):
	entry = frappe.db.get_value(
		"Stock Entry",
		consumption_entry,
		["work_order", "purpose", "job_card", "posting_date", "posting_time"],
		as_dict=True,
	)
	if not (entry and is_skipped_step_consumption(entry)):
		return []

	posting = get_combine_datetime(entry.posting_date, entry.posting_time)
	entries = frappe.get_all(
		"Stock Entry",
		filters={"work_order": entry.work_order, "purpose": "Manufacture", "docstatus": 1},
		fields=["name", "posting_date", "posting_time"],
	)
	return [
		row.name for row in entries if get_combine_datetime(row.posting_date, row.posting_time) >= posting
	]


def validate_consumption_cancel(doc):
	if carrying_entries := get_carrying_entries(doc.name):
		frappe.throw(
			_("Cancel {0} first. They carry the cost of {1} into the finished good.").format(
				", ".join(get_link_to_form("Stock Entry", name) for name in carrying_entries),
				doc.name,
			),
			title=_("Cost Carried Forward"),
		)
